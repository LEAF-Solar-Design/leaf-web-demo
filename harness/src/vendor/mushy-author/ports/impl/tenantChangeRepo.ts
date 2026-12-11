/**
 * Isolated Git change-set adapter. A change set always has its own detached
 * worktree and private ref. The tenant checkout is never used as a worktree.
 */

import { execFileSync } from "node:child_process";
import { withFailureCategory } from "../../agent/captureGuards.js";
import { mkdirSync, mkdtempSync, readdirSync, realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { scrubSecrets } from "./envScrub.js";
import type { HarnessIdentity } from "../index.js";

const ZERO_SHA = "0".repeat(40);
const CHANGE_SET_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const SHA_RE = /^[0-9a-f]{40}$/i;

export interface TenantChangeRepoOptions {
  /** Absolute path to the tenant repository's bare Git directory. */
  repoDir: string;
  /** Parent directory for isolated change-set worktrees. Defaults to the OS temp dir. */
  workBase?: string;
  /** Identity used for staged commits. */
  identity: HarnessIdentity;
  /**
   * Timing only: called after each ref and worktree substep with its duration in ms.
   * The worktree_add detail carries the registration count under `<repo>/worktrees`,
   * because `git worktree add` and `remove` read every registered entry.
   */
  onStep?: (step: string, ms: number, detail?: string) => void;
}

export interface TenantChangeSet {
  readonly id: string;
  readonly ref: string;
  readonly dir: string;
  readonly expectedBaseSha: string;
  /** The last commit successfully stored on this change set's ref. */
  stagedSha: string | null;
}

/** Exact immutable stage witness: commit-to-tree binding plus the deterministic private ref. */
export interface TenantStageWitness {
  readonly base_commit: string;
  readonly staged_head_commit: string;
  readonly staged_tree: string;
  readonly private_ref: string;
}

/** Exact observations around the one main compare-and-swap (or an exact read-only retry). */
export interface TenantPublishObservation {
  readonly private_ref: string;
  readonly private_ref_commit: string;
  readonly before_main_commit: string;
  readonly after_main_commit: string;
  readonly after_main_tree: string;
  /** False only for an exact already-published retry, which performs no mutation. */
  readonly compare_and_swap: boolean;
}

/** Observation-only Git matrix used by recovery. Nothing here mutates any ref. */
export interface TenantGitMatrix {
  readonly private_ref_commit: string | null;
  readonly main_commit: string | null;
  readonly main_tree: string | null;
}

/** A failed Git compare-and-swap. Callers can use the SHAs to mark a change conflicted. */
export class GitRefConflictError extends Error {
  override readonly name = "GitRefConflictError";

  constructor(
    readonly ref: string,
    readonly expectedSha: string | null,
    readonly observedSha: string | null,
  ) {
    super(`Git ref conflict for ${ref}: expected ${expectedSha ?? "absent"}, observed ${observedSha ?? "absent"}`);
    // A deterministic conflict on caller-supplied state, not an unknown fault.
    // Branded at the class so every throw site is covered (sol-critic round 13).
    withFailureCategory(this, "validation_failed");
  }
}

/**
 * A create change that cannot be replayed onto the catalog main moved to: the
 * main no longer descends from its base, its tool name is already published, or
 * a commit since its base touched its tool paths. Deterministic, never retryable.
 */
export class StaleCatalogBaseError extends Error {
  override readonly name = "StaleCatalogBaseError";

  constructor(readonly reason: string) {
    super(`stale catalog base: ${reason}`);
    withFailureCategory(this, "validation_failed");
  }
}

const REGISTRY_PATH = "registry.json";
const ADDITION_ROOTS = new Set(["tools", "branch-tools", "archicad-tools", "revit-tools"]);
/** Bound on the files one replayed addition may carry. Fails closed above it. */
const MAX_ADDITION_PATHS = 512;
/** Read bound for one registry.json blob (execFileSync's 1 MiB default is too small for a large catalog). */
const REGISTRY_MAX_BYTES = 64 * 1024 * 1024;

interface AdditionShape {
  readonly root: string;
  readonly paths: readonly string[];
  readonly name: string;
  readonly entry: unknown;
}

type Registry = { tools: unknown[] } & Record<string, unknown>;

function parseRegistry(raw: string): Registry {
  let parsed: unknown;
  try { parsed = JSON.parse(raw); } catch { throw new StaleCatalogBaseError("registry is malformed"); }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)
    || !Array.isArray((parsed as { tools?: unknown }).tools)) {
    throw new StaleCatalogBaseError("registry is malformed");
  }
  return parsed as Registry;
}

function registryRows(registry: Registry): Map<string, unknown> {
  const rows = new Map<string, unknown>();
  for (const row of registry.tools) {
    const name = row && typeof row === "object" && !Array.isArray(row) ? (row as { name?: unknown }).name : undefined;
    if (typeof name !== "string" || rows.has(name)) throw new StaleCatalogBaseError("registry rows are invalid");
    rows.set(name, row);
  }
  return rows;
}

/** Order-insensitive structural equality for parsed JSON values. */
function sameJson(left: unknown, right: unknown): boolean {
  if (left === right) return true;
  if (typeof left !== "object" || typeof right !== "object" || left === null || right === null) return false;
  if (Array.isArray(left) !== Array.isArray(right)) return false;
  if (Array.isArray(left)) {
    const other = right as unknown[];
    return left.length === other.length && left.every((value, index) => sameJson(value, other[index]));
  }
  const leftKeys = Object.keys(left).sort();
  const rightKeys = Object.keys(right).sort();
  return leftKeys.length === rightKeys.length
    && leftKeys.every((key, index) => key === rightKeys[index]
      && sameJson((left as Record<string, unknown>)[key], (right as Record<string, unknown>)[key]));
}

function sameRegistryHeader(left: Registry, right: Registry): boolean {
  const strip = (registry: Registry) => Object.fromEntries(Object.entries(registry).filter(([key]) => key !== "tools"));
  return sameJson(strip(left), strip(right));
}

function assertSha(sha: string, label: string): void {
  if (!SHA_RE.test(sha)) throw withFailureCategory(new Error(`${label} must be a 40-character Git SHA`), "validation_failed");
}

function changeRef(changeSetId: string): string {
  if (!CHANGE_SET_ID_RE.test(changeSetId)) throw withFailureCategory(new Error("changeSetId must be a UUID"), "validation_failed");
  return `refs/leaf/changes/${changeSetId.toLowerCase()}`;
}

/**
 * A Git adapter for one tenant repository. All updates use `git update-ref`
 * with an expected old SHA, so neither change refs nor main can be overwritten.
 */
export class TenantChangeRepo {
  constructor(private readonly opts: TenantChangeRepoOptions) {
    const bare = this.git(["rev-parse", "--is-bare-repository"]).trim();
    if (bare !== "true") {
      throw withFailureCategory(new Error("TenantChangeRepo requires a bare repository"), "unavailable");
    }
  }

  private git(
    args: string[], cwd = this.opts.repoDir,
    extra?: { input?: string; env?: Record<string, string>; maxBuffer?: number },
  ): string {
    try {
      const safeDirectories = new Set([cwd, this.opts.repoDir].map((dir) =>
        realpathSync(dir).replaceAll("\\", "/")));
      const safeConfig = ["-c", "safe.directory="];
      for (const dir of safeDirectories) safeConfig.push("-c", `safe.directory=${dir}`);
      return execFileSync("git", [...safeConfig, ...args], {
        cwd,
        encoding: "utf8",
        env: { ...scrubSecrets(process.env), ...(extra?.env ?? {}) },
        ...(extra?.input !== undefined ? { input: extra.input } : {}),
        ...(extra?.maxBuffer !== undefined ? { maxBuffer: extra.maxBuffer } : {}),
      });
    } catch (error) {
      const err = error as { status?: number; stderr?: string; stdout?: string };
      // gitStatus lets a caller tell a predicate's "no" (exit 1) from a failure to run.
      throw Object.assign(
        new Error(`git ${args[0]} failed: status=${err.status} stderr=${err.stderr ?? ""} stdout=${err.stdout ?? ""}`),
        { gitStatus: typeof err.status === "number" ? err.status : null },
      );
    }
  }

  /** Read a ref without treating an absent ref as an error. */
  readRef(ref: string): string | null {
    try {
      return this.git(["rev-parse", "--verify", "--quiet", ref]).trim() || null;
    } catch {
      return null;
    }
  }

  readChangeRef(changeSetId: string): string | null {
    return this.readRef(changeRef(changeSetId));
  }

  private updateRef(ref: string, newSha: string, expectedOldSha: string | null): void {
    assertSha(newSha, "new SHA");
    if (expectedOldSha) assertSha(expectedOldSha, "expected SHA");
    try {
      this.git(["update-ref", ref, newSha, expectedOldSha ?? ZERO_SHA]);
    } catch (error) {
      const observedSha = this.readRef(ref);
      if (observedSha !== expectedOldSha) {
        throw new GitRefConflictError(ref, expectedOldSha, observedSha);
      }
      throw error;
    }
  }

  private step(step: string, startedAtMs: number, detail = "", finishedAtMs = Date.now()): void {
    try { this.opts.onStep?.(step, finishedAtMs - startedAtMs, detail); } catch { /* timing never fails a stage */ }
  }

  /**
   * Add one detached change-set worktree. Never prunes: the app's long-lived effective
   * catalog worktrees share this registry and may live on another host's filesystem.
   */
  private addWorktree(dir: string, commitSha: string): void {
    const addStartedAt = Date.now();
    this.git(["-c", "core.autocrlf=false", "worktree", "add", "--detach", dir, commitSha]);
    const addFinishedAt = Date.now();
    if (!this.opts.onStep) return;
    let registered = -1;
    try {
      registered = readdirSync(join(this.opts.repoDir, "worktrees")).length;
    } catch {
      registered = -1; // unreadable: timing only, never a failure
    }
    this.step("worktree_add", addStartedAt, ` registered_worktrees=${registered}`, addFinishedAt);
  }

  /**
   * Reserve a deterministic change ref at the expected base and add a detached,
   * isolated worktree. The source tenant checkout is never modified.
   */
  create(changeSetId: string, expectedBaseSha: string): TenantChangeSet {
    assertSha(expectedBaseSha, "expected base SHA");
    const ref = changeRef(changeSetId);
    const reserveStartedAt = Date.now();
    this.updateRef(ref, expectedBaseSha, null);
    this.step("ref_reserve", reserveStartedAt);
    const workBase = this.opts.workBase ?? tmpdir();
    mkdirSync(workBase, { recursive: true });
    const dir = mkdtempSync(join(workBase, `leaf-change-${changeSetId}-`));
    try {
      this.addWorktree(dir, expectedBaseSha);
    } catch (error) {
      // Delete only the ref reserved by this call, and only if it still names the base.
      try {
        this.git(["update-ref", "-d", ref, expectedBaseSha]);
      } catch {
        // Preserve the original error. A surviving ref is recoverable by its owner.
      }
      throw error;
    }
    return { id: changeSetId, ref, dir, expectedBaseSha, stagedSha: null };
  }

  /**
   * Resume the deterministic ref left by an interrupted stage, or reserve it
   * when this is the first attempt. A surviving ref must descend from the
   * original base, so another writer cannot substitute unrelated content.
   */
  createOrResume(changeSetId: string, expectedBaseSha: string): TenantChangeSet {
    assertSha(expectedBaseSha, "expected base SHA");
    const ref = changeRef(changeSetId);
    const readStartedAt = Date.now();
    const observed = this.readRef(ref);
    this.step("ref_read", readStartedAt);
    if (observed === null) return this.create(changeSetId, expectedBaseSha);
    assertSha(observed, "observed change SHA");
    const mergeBase = this.git(["merge-base", expectedBaseSha, observed]).trim();
    if (mergeBase !== expectedBaseSha) {
      throw new GitRefConflictError(ref, expectedBaseSha, observed);
    }
    const workBase = this.opts.workBase ?? tmpdir();
    mkdirSync(workBase, { recursive: true });
    const dir = mkdtempSync(join(workBase, `leaf-change-${changeSetId}-`));
    this.addWorktree(dir, observed);
    return {
      id: changeSetId,
      ref,
      dir,
      expectedBaseSha,
      stagedSha: observed === expectedBaseSha ? null : observed,
    };
  }

  /** Commit the isolated worktree and advance only its private change ref. */
  stageCommit(change: TenantChangeSet, message: string): string {
    this.git(["add", "-A"], change.dir);
    this.git([
      "-c", `user.name=${this.opts.identity.name}`,
      "-c", `user.email=${this.opts.identity.email}`,
      "commit", "-m", message,
      `--author=${this.opts.identity.name} <${this.opts.identity.email}>`,
    ], change.dir);
    const commit = this.git(["rev-parse", "HEAD"], change.dir).trim();
    const expected = change.stagedSha ?? change.expectedBaseSha;
    this.updateRef(change.ref, commit, expected);
    change.stagedSha = commit;
    return commit;
  }

  /**
   * Atomically select this exact staged commit as main, if main still equals the
   * caller's expected SHA. This is a local compare-and-swap, never a force push.
   */
  publishToMain(change: TenantChangeSet, expectedMainSha: string): string {
    assertSha(expectedMainSha, "expected main SHA");
    if (!change.stagedSha) throw new Error("change set has no staged commit");
    const refSha = this.readRef(change.ref);
    if (refSha !== change.stagedSha) {
      throw new GitRefConflictError(change.ref, change.stagedSha, refSha);
    }
    this.updateRef("refs/heads/main", change.stagedSha, expectedMainSha);
    return change.stagedSha;
  }

  /**
   * merge-base --is-ancestor: false only for git's determinate "no" (exit 1).
   * Any other git failure (missing object, I/O, timeout) is rethrown, so a
   * transient error never becomes a terminal StaleCatalogBaseError.
   */
  private isAncestor(ancestor: string, descendant: string): boolean {
    try {
      this.git(["merge-base", "--is-ancestor", ancestor, descendant]);
      return true;
    } catch (error) {
      if ((error as { gitStatus?: unknown }).gitStatus === 1) return false;
      throw error;
    }
  }

  /**
   * The parsed registry at one commit. A commit with no registry file is stale
   * (a determinate shape); any other read failure is rethrown, never stale.
   */
  private registryAt(commitSha: string): Registry {
    const listed = this.git(["ls-tree", "-z", commitSha, "--", REGISTRY_PATH]);
    if (listed === "") throw new StaleCatalogBaseError("registry is missing");
    const raw = this.git(["show", `${commitSha}:${REGISTRY_PATH}`], undefined, { maxBuffer: REGISTRY_MAX_BYTES });
    return parseRegistry(raw);
  }

  /** Non-recursive `ls-tree -z` entries of one tree-ish, as raw "mode type sha\tname" records. */
  private treeEntries(treeish: string): string[] {
    return this.git(["ls-tree", "-z", treeish]).split("\0").filter(Boolean);
  }

  private mktree(entries: string[]): string {
    return this.git(["mktree", "-z"], undefined, { input: entries.map((entry) => `${entry}\0`).join("") }).trim();
  }

  /**
   * The create policy for `from..to`: files added under exactly one tool root plus
   * a registry.json edit that adds exactly that one row by name and changes nothing
   * else. Anything else is not a replayable addition.
   */
  private additionShape(fromSha: string, toSha: string): AdditionShape {
    const fields = this.git([
      "diff-tree", "-r", "--no-commit-id", "--no-renames", "--name-status", "-z", fromSha, toSha,
    ]).split("\0");
    if (fields.pop() !== "" || fields.length % 2 !== 0 || fields.length < 4
      || fields.length > 2 * MAX_ADDITION_PATHS) {
      throw new StaleCatalogBaseError("change is not a single tool addition");
    }
    const roots = new Set<string>();
    const paths: string[] = [];
    let registryEdited = false;
    for (let index = 0; index < fields.length; index += 2) {
      const status = fields[index];
      const path = fields[index + 1]!;
      if (path === REGISTRY_PATH) {
        if (status !== "M") throw new StaleCatalogBaseError("registry edit is not a modification");
        registryEdited = true;
        continue;
      }
      const parts = path.split("/");
      if (status !== "A" || parts.length < 3 || !ADDITION_ROOTS.has(parts[0]!) || !parts[1]) {
        throw new StaleCatalogBaseError("change touches files outside one added tool");
      }
      roots.add(`${parts[0]}/${parts[1]}/`);
      paths.push(path);
    }
    if (!registryEdited || roots.size !== 1) {
      throw new StaleCatalogBaseError("change is not a single tool addition");
    }
    const before = this.registryAt(fromSha);
    const after = this.registryAt(toSha);
    const beforeRows = registryRows(before);
    const afterRows = registryRows(after);
    if (!sameRegistryHeader(before, after) || afterRows.size !== beforeRows.size + 1) {
      throw new StaleCatalogBaseError("registry edit is not one added row");
    }
    let added: [string, unknown] | null = null;
    for (const [name, row] of afterRows) {
      if (!beforeRows.has(name)) {
        if (added) throw new StaleCatalogBaseError("registry edit is not one added row");
        added = [name, row];
      } else if (!sameJson(beforeRows.get(name), row)) {
        throw new StaleCatalogBaseError("registry edit changes an existing row");
      }
    }
    if (!added) throw new StaleCatalogBaseError("registry edit is not one added row");
    return { root: [...roots][0]!, paths: paths.sort(), name: added[0], entry: added[1] };
  }

  /**
   * Replay one staged create (`base..staged`) onto `onto`, a later catalog main that
   * descends from base. The new commit's only parent is `onto`; its tree is onto's
   * tree plus the staged tool's subtree, and onto's registry plus the staged row by
   * name (row content identical). Object writes only: no ref, index or worktree is
   * touched. Deterministic (the staged commit's identity, dates and message), so a
   * retry rebuilds the same SHA. Throws StaleCatalogBaseError for a divergent main,
   * a name already published, a path overlap, or a change that is not one addition.
   */
  buildRebasedAddition(baseSha: string, stagedSha: string, ontoSha: string): string {
    assertSha(baseSha, "base SHA");
    assertSha(stagedSha, "staged SHA");
    assertSha(ontoSha, "catalog main SHA");
    if (!this.isAncestor(baseSha, stagedSha) || !this.isAncestor(baseSha, ontoSha)) {
      throw new StaleCatalogBaseError("catalog main does not descend from the change base");
    }
    const shape = this.additionShape(baseSha, stagedSha);
    const onto = this.registryAt(ontoSha);
    if (registryRows(onto).has(shape.name)) {
      throw new StaleCatalogBaseError(`a tool named ${shape.name} was published since this change was built`);
    }
    const rootPath = shape.root.slice(0, -1);
    if (this.git(["diff", "--name-only", "--no-renames", "-z", baseSha, ontoSha, "--", rootPath]) !== "") {
      throw new StaleCatalogBaseError(`files under ${rootPath} changed since this change was built`);
    }
    const [top, toolDir] = rootPath.split("/") as [string, string];
    const toolTree = this.git(["rev-parse", `${stagedSha}:${rootPath}`]).trim();
    assertSha(toolTree, "tool tree SHA");
    const rootEntries = this.treeEntries(ontoSha);
    const entryName = (entry: string) => entry.slice(entry.indexOf("\t") + 1);
    const topEntry = rootEntries.find((entry) => entryName(entry) === top);
    if (topEntry !== undefined && !topEntry.startsWith("040000 tree ")) {
      throw new StaleCatalogBaseError(`${top} is not a directory on catalog main`);
    }
    const topEntries = topEntry === undefined ? [] : this.treeEntries(`${ontoSha}:${top}`);
    const newTop = this.mktree([
      ...topEntries.filter((entry) => entryName(entry) !== toolDir),
      `040000 tree ${toolTree}\t${toolDir}`,
    ]);
    const registryEntry = rootEntries.find((entry) => entryName(entry) === REGISTRY_PATH);
    const registryMode = registryEntry?.split(" ")[0];
    if (!registryEntry || !registryEntry.includes(" blob ") || (registryMode !== "100644" && registryMode !== "100755")) {
      throw new StaleCatalogBaseError("registry is not a file on catalog main");
    }
    const registryText = JSON.stringify({ ...onto, tools: [...onto.tools, shape.entry] }, null, 2) + "\n";
    const registryBlob = this.git(["hash-object", "-w", "--stdin"], undefined, { input: registryText }).trim();
    const tree = this.mktree([
      ...rootEntries.filter((entry) => entryName(entry) !== top && entryName(entry) !== REGISTRY_PATH),
      `040000 tree ${newTop}\t${top}`,
      `${registryMode} blob ${registryBlob}\t${REGISTRY_PATH}`,
    ]);
    const ident = this.git([
      "show", "-s", "--date=raw", "--format=%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%cd", stagedSha,
    ]).replace(/\r?\n$/, "").split("\0");
    if (ident.length !== 6) throw new Error("staged commit identity is unreadable");
    const message = this.git(["show", "-s", "--format=%B", stagedSha]);
    const commit = this.git(["commit-tree", tree, "-p", ontoSha], undefined, {
      input: message,
      env: {
        GIT_AUTHOR_NAME: ident[0]!, GIT_AUTHOR_EMAIL: ident[1]!, GIT_AUTHOR_DATE: ident[2]!,
        GIT_COMMITTER_NAME: ident[3]!, GIT_COMMITTER_EMAIL: ident[4]!, GIT_COMMITTER_DATE: ident[5]!,
      },
    }).trim();
    assertSha(commit, "rebased commit SHA");
    // The stage-time create policy again, on the commit that will become main.
    const replayed = this.additionShape(ontoSha, commit);
    if (replayed.root !== shape.root || replayed.name !== shape.name
      || replayed.paths.join("\0") !== shape.paths.join("\0") || !sameJson(replayed.entry, shape.entry)) {
      throw new StaleCatalogBaseError("rebased commit does not replay the staged addition");
    }
    return commit;
  }

  /**
   * Select a rebased addition (built by buildRebasedAddition) as main with the
   * same local compare-and-swap as publishToMain. The private ref must still name
   * the staged commit and the rebased commit's only parent must be the expected main.
   */
  publishRebasedToMain(change: TenantChangeSet, rebasedSha: string, expectedMainSha: string): string {
    assertSha(rebasedSha, "rebased SHA");
    assertSha(expectedMainSha, "expected main SHA");
    if (!change.stagedSha) throw new Error("change set has no staged commit");
    const refSha = this.readRef(change.ref);
    if (refSha !== change.stagedSha) {
      throw new GitRefConflictError(change.ref, change.stagedSha, refSha);
    }
    if (this.git(["rev-parse", `${rebasedSha}^@`]).trim() !== expectedMainSha) {
      throw new StaleCatalogBaseError("rebased commit is not built on the expected main");
    }
    this.updateRef("refs/heads/main", rebasedSha, expectedMainSha);
    return rebasedSha;
  }

  /** Remove the isolated worktree. Its immutable change ref remains for recovery. */
  cleanupWorktree(change: TenantChangeSet): void {
    const startedAt = Date.now();
    this.git(["worktree", "remove", "--force", change.dir]);
    this.step("worktree_remove", startedAt);
  }

  /** Resolve the exact tree of one committed object. Callers can never supply it. */
  resolveCommitTree(commitSha: string): string {
    assertSha(commitSha, "commit SHA");
    const tree = this.git(["rev-parse", `${commitSha}^{tree}`]).trim();
    if (!/^[0-9a-f]{40}$/.test(tree)) {
      throw withFailureCategory(new Error("resolved tree is not a lowercase Git SHA"), "validation_failed");
    }
    return tree;
  }

  /**
   * Commit the isolated worktree, advance only the private change ref, and then
   * resolve the staged tree from the committed object. The private ref is
   * re-read after its compare-and-swap and must name the exact staged commit.
   */
  stageCommitWitness(change: TenantChangeSet, message: string): TenantStageWitness {
    const commit = this.stageCommit(change, message);
    const stagedTree = this.resolveCommitTree(commit);
    const observed = this.readRef(change.ref);
    if (observed !== commit) {
      throw new GitRefConflictError(change.ref, commit, observed);
    }
    return Object.freeze({
      base_commit: change.expectedBaseSha,
      staged_head_commit: commit,
      staged_tree: stagedTree,
      private_ref: change.ref,
    });
  }

  /**
   * Atomically select this exact staged commit as main and return the full
   * observation matrix. `git update-ref refs/heads/main <staged> <expected>`
   * remains the only mutation. An exact already-published retry (private ref
   * and main both name the staged commit) is read-only; every other relation
   * is a typed conflict. Presence alone never proves publication.
   */
  publishToMainObserved(change: TenantChangeSet, expectedMainSha: string): TenantPublishObservation {
    assertSha(expectedMainSha, "expected main SHA");
    if (!change.stagedSha) {
      throw withFailureCategory(new Error("change set has no staged commit"), "validation_failed");
    }
    const refSha = this.readRef(change.ref);
    if (refSha !== change.stagedSha) {
      throw new GitRefConflictError(change.ref, change.stagedSha, refSha);
    }
    const beforeMain = this.readRef("refs/heads/main");
    if (beforeMain === change.stagedSha) {
      const retryTree = this.resolveCommitTree(beforeMain);
      if (retryTree !== this.resolveCommitTree(change.stagedSha)) {
        throw new GitRefConflictError("refs/heads/main", change.stagedSha, beforeMain);
      }
      return Object.freeze({
        private_ref: change.ref,
        private_ref_commit: refSha,
        before_main_commit: beforeMain,
        after_main_commit: beforeMain,
        after_main_tree: retryTree,
        compare_and_swap: false,
      });
    }
    if (beforeMain !== expectedMainSha) {
      throw new GitRefConflictError("refs/heads/main", expectedMainSha, beforeMain);
    }
    this.updateRef("refs/heads/main", change.stagedSha, expectedMainSha);
    const afterMain = this.readRef("refs/heads/main");
    if (afterMain !== change.stagedSha) {
      throw new GitRefConflictError("refs/heads/main", change.stagedSha, afterMain);
    }
    return Object.freeze({
      private_ref: change.ref,
      private_ref_commit: refSha,
      before_main_commit: beforeMain,
      after_main_commit: afterMain,
      after_main_tree: this.resolveCommitTree(afterMain),
      compare_and_swap: true,
    });
  }

  /** Read the private ref, main commit, and main tree without any mutation. */
  observeGitMatrix(change: TenantChangeSet): TenantGitMatrix {
    const refSha = this.readRef(change.ref);
    const main = this.readRef("refs/heads/main");
    return Object.freeze({
      private_ref_commit: refSha,
      main_commit: main,
      main_tree: main === null ? null : this.resolveCommitTree(main),
    });
  }
}
