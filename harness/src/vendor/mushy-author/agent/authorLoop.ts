/**
 * The author loop: NL prompt -> design-time Agent SDK session edits the tenant
 * repo -> validate -> (build only) register + commit. Plus the design-time-ONLY
 * run path, which dispatches a registered tool via the broker and NEVER touches
 * the AgentRunner / Agent SDK.
 *
 * This module owns the routing rule's behavior; server.ts is a thin HTTP shell
 * over it.
 */

import { createHash, randomUUID } from "node:crypto";
import { execFileSync } from "node:child_process";
import { readFileSync, realpathSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { isDeepStrictEqual } from "node:util";
import { studioAuthorPrompt } from "./systemPrompt.js";
import {
  BranchAuthorFailure, BranchCompileRefusal, BranchExecRefusal, branchTargetPrompt, isBranchRecipeProposal,
  runBranchTargetSession, type BranchCompileFeedback, type BranchAuthorResult, type BranchAuthorRunner,
} from "./branchTargetPrompt.js";
import { archicadTargetPrompt } from "./archicadTargetPrompt.js";
import { revitTargetPrompt } from "./revitTargetPrompt.js";
import { stagedPins } from "../../../agent/library/stagedPins.js";
import { checkGridInputs } from "../../../agent/gridInputs.js";
import { leafCallHint } from "../../../agent/leafCallHint.js";
import { withLeafStdProposal } from "./leafStd.js";
import {
  prepareBoundBranchPackage, submitBranchToolProposal, type BranchSubmissionResult,
} from "./tools/submitBranchToolProposal.js";
import { validateBranchPackage, type BranchManifest, type CadPackageTarget } from "../registry/branchPackageSchema.js";
import { branchCompileCheck, branchCompileDecision, branchCompileDisabled, branchHostFloor } from "./tools/branchCompileCheck.js";
import { branchExecVerify, branchExecVerifyDisabled, type BranchExecAttempt } from "./tools/branchExecVerify.js";
import { CSHARP_PARSER_ERROR_CODES, decodeOperatorEntities } from "./tools/decodeHtmlEntities.js";
import { FsTenantRepo } from "./tools/fsTenantRepo.js";
import { authorSettlementTokens } from "../ports/impl/usdBudget.js";
import { makeApsTestRun } from "./tools/apsTestRun.js";
import {
  REVISION_ERROR,
  assertApprovedToolName,
  revisionSchemaChange,
  revisionVersion,
  submitToolProposal,
} from "./tools/submitToolProposal.js";
import { submitSurfaceConfig } from "./tools/submitSurfaceConfig.js";
import { validateTool } from "./tools/validateTool.js";
import {
  HARNESS_IDENTITY,
  findTool,
  registerTool,
  REGISTRY_FILE,
} from "../registry/registerTool.js";
import {
  GitRefConflictError,
  TenantChangeRepo,
  type TenantChangeSet,
} from "../ports/impl/tenantChangeRepo.js";
import { scrubSecrets } from "../ports/impl/envScrub.js";
import { redactCredentialShaped, redactSecrets, stripSecrets } from "../redact.js";
import { upstreamDedupeKey } from "../ports/impl/httpUpstreamSink.js";
import {
  carriedFailureCategory,
  failureCategory,
  heldSecretsAreVerifiable,
  intrinsics,
  invocationTaintReason,
  markUntrustedOrigin,
  safeErrorMessage,
  snapshotUntrusted,
  stringValues,
  stripPrototypes,
  withFailureCategory,
  type FailureCategory,
} from "./captureGuards.js";
import type {
  AgentGrant,
  AuthoritativePublishRequest,
  AuthorResponse,
  AgentRunResult,
  AuthorToolset,
  GrantSettlement,
  HarnessPorts,
  ResultEnvelope,
  StageCustomizationRequest,
  StagedCustomizationReceipt,
  TenantMutationFence,
  ToolPackage,
  ToolSourceReceipt,
  UpstreamCapture,
} from "../ports/index.js";

export type { StageCustomizationRequest } from "../ports/index.js";

export interface BranchStageMetadata {
  target: CadPackageTarget;
  package_path: string;
  package_files: string[];
}

interface BranchCompileAttempt {
  n: number;
  decision: BranchCompileFeedback["summary"]["decision"];
  errors: number;
  diagnostics: Pick<BranchCompileFeedback["diagnostics"][number], "code" | "file" | "line">[];
  source_decoded?: { entities: number; original_sha256: string; compiled_sha256: string };
}

export interface StageCustomizationResponse extends Partial<AuthorResponse> {
  receipt: StagedCustomizationReceipt & Partial<BranchStageMetadata>;
  branch_package?: BranchManifest;
  compile_attempts?: BranchCompileAttempt[];
  exec_attempts?: BranchExecAttempt[];
  /** Settled USD of a metered author session (P4-S2c); absent when unmetered. */
  author_cost_usd?: number;
}

export interface StageRemovalRequest extends StageCustomizationRequest {
  toolName: string;
  expectedCatalogDigest: string;
}

function removeExactToolRow(raw: string, toolName: string): string {
  const toolsValues: number[] = [];
  let depth = 0;
  for (let index = 0; index < raw.length; index += 1) {
    const char = raw[index];
    if (char === '"') {
      const start = index;
      let escaped = false;
      do {
        index += 1;
        const current = raw[index];
        if (escaped) escaped = false;
        else if (current === "\\") escaped = true;
        else if (current === '"') break;
      } while (index < raw.length);
      if (index >= raw.length) throw new AuthorLoopError("tenant registry is malformed", 422);
      if (depth === 1) {
        let after = index + 1;
        while (/\s/.test(raw[after] ?? "")) after += 1;
        if (raw[after] === ":") {
          let name: unknown;
          try { name = JSON.parse(raw.slice(start, index + 1)); }
          catch { throw new AuthorLoopError("tenant registry is malformed", 422); }
          if (name === "tools") {
            after += 1;
            while (/\s/.test(raw[after] ?? "")) after += 1;
            toolsValues.push(after);
          }
        }
      }
      continue;
    }
    if (char === "{" || char === "[") depth += 1;
    else if (char === "}" || char === "]") depth -= 1;
    if (depth < 0) throw new AuthorLoopError("tenant registry is malformed", 422);
  }
  if (depth !== 0 || toolsValues.length !== 1) {
    throw new AuthorLoopError("tenant registry is malformed", 422);
  }
  let cursor = toolsValues[0];
  if (raw[cursor] !== "[") throw new AuthorLoopError("tenant registry is malformed", 422);
  const open = cursor;
  cursor += 1;
  const spans: Array<{ start: number; end: number; value: unknown }> = [];
  while (cursor < raw.length) {
    while (/\s/.test(raw[cursor] ?? "")) cursor += 1;
    if (raw[cursor] === "]") break;
    const start = cursor;
    let depth = 0;
    let quoted = false;
    let escaped = false;
    while (cursor < raw.length) {
      const char = raw[cursor];
      if (quoted) {
        if (escaped) escaped = false;
        else if (char === "\\") escaped = true;
        else if (char === '"') quoted = false;
      } else if (char === '"') quoted = true;
      else if (char === "{" || char === "[") depth += 1;
      else if (char === "}" || char === "]") {
        if (depth === 0) break;
        depth -= 1;
      } else if (char === "," && depth === 0) break;
      cursor += 1;
    }
    let end = cursor;
    while (end > start && /\s/.test(raw[end - 1] ?? "")) end -= 1;
    let value: unknown;
    try { value = JSON.parse(raw.slice(start, end)); }
    catch { throw new AuthorLoopError("tenant registry is malformed", 422); }
    spans.push({ start, end, value });
    while (/\s/.test(raw[cursor] ?? "")) cursor += 1;
    if (raw[cursor] === ",") cursor += 1;
    else if (raw[cursor] !== "]") throw new AuthorLoopError("tenant registry is malformed", 422);
  }
  if (raw[cursor] !== "]" || open >= cursor) {
    throw new AuthorLoopError("tenant registry is malformed", 422);
  }
  const matches = spans
    .map((span, index) => ({ span, index }))
    .filter(({ span }) => typeof span.value === "object" && span.value !== null
      && (span.value as { name?: unknown }).name === toolName);
  if (matches.length !== 1) {
    throw new AuthorLoopError("removal target cardinality is not one", 409);
  }
  const { index, span } = matches[0];
  let removeStart = span.start;
  let removeEnd = span.end;
  if (spans.length > 1 && index < spans.length - 1) removeEnd = spans[index + 1].start;
  else if (spans.length > 1) removeStart = spans[index - 1].end;
  return raw.slice(0, removeStart) + raw.slice(removeEnd);
}

export const GATEWAY_TARGET_UNSUPPORTED =
  "Leaf Automation Studio Lite builds AutoCAD tools only. Ask for an AutoCAD tool instead.";

export class AuthorLoopError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly diagnostics?: string[],
    readonly reason?: Readonly<Record<string, string | number>>,
    readonly compile?: BranchCompileFeedback | (Partial<BranchCompileFeedback> & { compile_attempts: BranchCompileAttempt[] }),
  ) {
    super(message);
    this.name = "AuthorLoopError";
    // Brand the upstream failure category HERE, from the status this loop
    // chose, so every throw site is covered by construction and none can drift.
    // The category must never be inferred from message text: a pluggable
    // AgentRunner can throw the consumer's own description, which would let
    // untrusted prose pick what the operator's queue records (sol-critic PR #2
    // round 11).
    withFailureCategory(this, statusFailureCategory(status));
  }
}

// --------------------------------------------------------------------------- //
// Author spend across the loop boundary (P4-S2c, money path). The author runner
// attaches its settled USD (`authorCostUsd`) and the cap mark
// (`authorBudgetExhausted`) as non-enumerable error properties. Read them here by
// name, without importing the design-time runner module.
// --------------------------------------------------------------------------- //

/** The settled author USD an error carries (finite and >= 0), or undefined. */
export function authorCostOf(error: unknown): number | undefined {
  if (error === null || typeof error !== "object") return undefined;
  const value = (error as { authorCostUsd?: unknown }).authorCostUsd;
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function withAuthorCostUsd<E extends object>(error: E, costUsd: number | undefined): E {
  if (costUsd !== undefined) {
    Object.defineProperty(error, "authorCostUsd", { value: costUsd, enumerable: false, configurable: true });
  }
  return error;
}

/** The runner's USD cap becomes the loop's 402, keeping the spend it settled. */
function authorSpendError(error: unknown): unknown {
  if (error !== null && typeof error === "object"
      && (error as { authorBudgetExhausted?: unknown }).authorBudgetExhausted === true) {
    return withAuthorCostUsd(new AuthorLoopError("author_budget_exhausted", 402), authorCostOf(error));
  }
  return error;
}

/**
 * Money path (F13), fails toward charging. Attest what a failed authoring call spent:
 * the figure the error already carries always wins; otherwise the run's metered USD;
 * otherwise an explicit 0 only when no model step ran in this call; otherwise the
 * non-enumerable `authorSpendUnknown` mark, which forbids any status-based $0 upstream.
 * A non-object or frozen error is left as is (unknown spend: the caller charges the hold).
 */
function attestAuthorSpend(error: unknown, modelCalled: boolean, meteredUsd: number | undefined): unknown {
  if (error === null || typeof error !== "object" || authorCostOf(error) !== undefined) return error;
  try {
    if (!modelCalled) {
      withAuthorCostUsd(error, 0);
    } else if (typeof meteredUsd === "number" && Number.isFinite(meteredUsd) && meteredUsd >= 0) {
      withAuthorCostUsd(error, meteredUsd);
    } else {
      Object.defineProperty(error, "authorSpendUnknown", { value: true, enumerable: false, configurable: true });
    }
  } catch {
    // A frozen error carries no figure: the caller treats the spend as unknown.
  }
  return error;
}

/** True when a failed authoring call ran the model but could not meter it. */
export function authorSpendUnknown(error: unknown): boolean {
  return error !== null && typeof error === "object"
    && (error as { authorSpendUnknown?: unknown }).authorSpendUnknown === true;
}

/** Per-call authoring options threaded from the HTTP route (P4-S2c). */
export interface AuthorCallOptions {
  /** USD cap for the author session: a finite number > 0. */
  budgetUsd?: number;
  /** Per-turn credential from the trusted app. Never logged or persisted. */
  credentialGrant?: AgentGrant;
}

/** The loop's OWN status vocabulary, which no caller-supplied text can reach. */
function statusFailureCategory(status: number): FailureCategory {
  if (status === 429) return "rate_limited";
  if (status === 402) return "quota_exhausted";
  if (status === 401 || status === 403) return "auth_failure";
  if (status === 503 || status === 504) return "unavailable";
  if (status >= 400 && status < 500) return "validation_failed";
  return "unknown";
}

/** The provider refusals that make a grant account ineligible (oauthGrantProvider TERMINAL_AUTH_ERROR_CODES). */
const RUNNER_AUTH_REFUSAL = /^Agent SDK auth failure: (oauth_org_not_allowed|authentication_failed)$/;

/**
 * R2-G (operator 2026-11-30: "yes, trust the runner's refusal error"). Read a runner
 * throw's provider auth refusal BEFORE the loop marks it untrusted. Only the exact
 * refusal message plus the runner's own auth_failure brand qualify, read without
 * running thrower code; every other category stays untrusted. The only effect is
 * grant routing: the tenant's own refused account stops being selected.
 */
export function runnerAuthRefusalCode(failure: unknown): "oauth_org_not_allowed" | "authentication_failed" | undefined {
  if (carriedFailureCategory(failure) !== "auth_failure") return undefined;
  const match = RUNNER_AUTH_REFUSAL.exec(safeErrorMessage(failure));
  return match ? match[1] as "oauth_org_not_allowed" | "authentication_failed" : undefined;
}

export function authorGrantSettlement(
  run: Pick<AgentRunResult, "telemetry"> | undefined,
  failure: unknown,
  /** A refusal read by runnerAuthRefusalCode before the untrusted mark (trustRunnerAuthRefusals). */
  trustedAuthRefusal?: "oauth_org_not_allowed" | "authentication_failed",
): GrantSettlement {
  // Input + output + cache writes + cache reads: a prompt-cached build settles every token it used.
  const costTokens = authorSettlementTokens(run?.telemetry);
  if (failure === undefined) {
    return { usage: { cost_tokens: costTokens }, stop_reason: "end_turn" };
  }

  const message = failure instanceof Error ? failure.message : String(failure);
  const rateLimit = message.match(/^Agent SDK rate limited(?: \(retry after ~?(\d+)s\)| \(retry horizon unknown\))?$/);
  if (rateLimit) {
    return {
      usage: { cost_tokens: costTokens },
      stop_reason: "llm_rate_limited",
      ...(rateLimit[1] ? { retry_after_s: Number(rateLimit[1]) } : {}),
    };
  }
  if (message === "Agent SDK auth failure: billing_error") {
    return { usage: { cost_tokens: costTokens }, stop_reason: "llm_quota_exhausted" };
  }
  const authFailure = /^Agent SDK auth failure: (oauth_org_not_allowed|authentication_failed)$/.exec(message);
  if (authFailure && failureCategory(failure) === "auth_failure") {
    return { usage: { cost_tokens: costTokens }, stop_reason: "error", error_code: authFailure[1]! };
  }
  if (trustedAuthRefusal === "oauth_org_not_allowed" || trustedAuthRefusal === "authentication_failed") {
    return { usage: { cost_tokens: costTokens }, stop_reason: "error", error_code: trustedAuthRefusal };
  }
  return { usage: { cost_tokens: costTokens }, stop_reason: "error" };
}

/**
 * One invocation's scrub state. `held` alone cannot distinguish "the grant
 * carried no extractable secret" from "we failed before ever asking for a
 * grant", and those need opposite capture behaviour, so the flag is explicit.
 */
interface ScrubState {
  progress?: (stage: string, attempt?: number) => void;
  held: string[];
  grantResolved: boolean;
  /** Money path (F13): the author run's metered USD once it returned, for failures after it. */
  authorCostUsd?: number;
  /**
   * One authoring invocation makes AT MOST ONE CAPTURE ATTEMPT, and the first
   * attempt wins. Not "exactly one row": this flag is set before the transport
   * runs, and capture is fire-and-forget. An unverifiable held secret or a
   * serialization refusal fails BEFORE anything is sent, so those yield zero
   * rows. A transport failure is different: the server may have committed the
   * row and then lost the response or connection, so delivery is UNKNOWN, not
   * zero -- the client just never learns the outcome. None of the three is
   * retried. What the flag rules out is the second, contradictory row.
   *
   * The success capture fires inside the tenant-repo lease, and that lease
   * rethrows a
   * post-commit cleanup failure -- so a tool that committed cleanly but hit a
   * locked file during resetWorkingTree turned into a rejection and fired a
   * SECOND capture saying "failed". The queue then held two contradictory
   * rows for one prompt, with different dedupe keys so nothing collapsed
   * them (opus-critic PR #2). First capture wins.
   */
  captured: boolean;
  /**
   * Identity of THIS invocation, minted once at the route entry point.
   *
   * The dedupe key exists to make a retried PUSH idempotent, but every other
   * component of it (platform, consumer, route, prompt, commit) is content, so
   * without this the key cannot tell "the same push again" from "a different
   * invocation that happened to look identical" -- and the receiving queue is
   * idempotent on the key through a unique index, so it silently keeps one row
   * and drops the rest. Three reachable collapses, all deterministic:
   *
   *   - two grant-unresolved failures from one tenant: the prompt is withheld
   *     and a failure carries no commit, so DIFFERENT prompts hash identically;
   *   - `oneOff` twice with the same prose: that route never passes a commit;
   *   - any repeat of an identical failed attempt.
   *
   * That destroys the frequency component of the demand signal, which is the
   * whole reason the sink exists. (sol-critic PR #2 round 8 and kimi-adversary,
   * independently, on the same tree; confirmed against the queue's own
   * `ingestCapture` unique index.)
   *
   * It lives on ScrubState, not on the capture call, precisely so a retry of
   * one invocation reuses it while a new invocation cannot.
   */
  invocationId: string;
}

/**
 * A copy of a caller-supplied string array that touches no method it defines.
 *
 * Spreading uses Symbol.iterator and `.sort()` is a property lookup, both of
 * which a hostile array can define, so neither is used here. Indexed reads are
 * not themselves unredirectable -- an index can be an accessor and a Proxy can
 * trap one -- but every array that reaches this helper has already passed
 * `snapshotUntrusted`, which refuses proxies and accessors outright. That
 * refusal is what makes the reads safe; the indexing only avoids re-adding the
 * two hooks the snapshot does not remove (sol-critic PR #2 round 31).
 * Rejecting a non-string element keeps the comparison total.
 */
function safeStringArray(value: unknown): string[] | null {
  if (!Array.isArray(value)) return null;
  const source = value as unknown[];
  const out: string[] = [];
  for (let i = 0; i < source.length; i += 1) {
    const item = source[i];
    if (typeof item !== "string") return null;
    out[i] = item;
  }
  // PRISTINE sort. Array.prototype.sort is replaceable, and a runner that
  // swaps it can make three different file lists compare equal -- including the
  // guard that decides whether it touched files outside its package, right
  // before `git add -A` (sol-critic PR #2 rounds 22-23, probed).
  intrinsics.sortStrings(out);
  return out;
}

type RevisionBase = {
  rawRegistry: string;
  tool: ToolPackage;
  source: Buffer;
  receipt: ToolSourceReceipt;
};

function readRevisionBase(repoDir: string, target: string): RevisionBase {
  const rawRegistry = readFileSync(join(repoDir, REGISTRY_FILE), "utf8");
  const tool = findTool(repoDir, target);
  if (!tool || tool.provenance?.author !== "agent") {
    throw new AuthorLoopError(
      "tool revision target is not an existing authored tool", 422,
    );
  }
  if (tool.kind !== "script" || tool.entry !== `tools/${target}/tool.py`) {
    throw new AuthorLoopError(
      "tool revision target has an unsupported package identity", 422,
    );
  }
  const entry = tool.entry;
  const manifest = `tools/${target}/tool.json`;
  const source = readFileSync(join(repoDir, entry));
  const manifestBytes = readFileSync(join(repoDir, manifest));
  const packageManifest = JSON.parse(manifestBytes.toString("utf8")) as ToolPackage;
  if (!isDeepStrictEqual(packageManifest, { ...tool, entry: "tool.py" })) {
    throw new AuthorLoopError(
      "tool revision target manifest does not match its registry entry", 422,
    );
  }
  return {
    rawRegistry, tool, source,
    receipt: {
      contract: "leaf.tool-source.v1",
      source_sha256: createHash("sha256").update(source).digest("hex"),
      manifest_sha256: createHash("sha256").update(manifestBytes).digest("hex"),
      source_bytes: source.byteLength,
      manifest_bytes: manifestBytes.byteLength,
      entry,
      manifest,
    },
  };
}

type RevisionCandidate = Pick<
  ToolPackage, "name" | "engine_op" | "capabilities" | "params" | "returns"
> & {
  kind?: ToolPackage["kind"];
  entry?: string;
  version?: string;
};

function assertRevision(
  base: RevisionBase,
  candidate: RevisionCandidate,
  source: string,
  final: boolean,
): void {
  const refuse = (message: string): never => {
    throw withFailureCategory(new Error(message), "validation_failed");
  };
  if (candidate.name !== base.tool.name) {
    refuse("tool revision must keep the bound target name");
  }
  if ((candidate.kind ?? "script") !== base.tool.kind) refuse(REVISION_ERROR);
  if (
    (candidate.entry !== undefined && candidate.entry !== base.tool.entry) ||
    (final && candidate.entry !== base.tool.entry)
  ) refuse(REVISION_ERROR);
  for (const key of ["engine_op", "capabilities"] as const) {
    if (!isDeepStrictEqual(candidate[key], base.tool[key])) {
      refuse(`tool revision cannot change ${key}`);
    }
  }
  let expected: string;
  try {
    for (const key of ["params", "returns"] as const) {
      if (revisionSchemaChange(
        JSON.stringify(base.tool[key]), JSON.stringify(candidate[key]),
      ) === "breaking") refuse(REVISION_ERROR);
    }
    expected = revisionVersion(
      base.rawRegistry, base.tool.name, JSON.stringify(candidate),
    );
  } catch {
    refuse(REVISION_ERROR);
  }
  if (final && candidate.version !== expected!) refuse(REVISION_ERROR);
  if (base.source.equals(Buffer.from(source, "utf8"))) {
    refuse("invalid_staged_paths");
  }
}

export class AuthorLoop {
  constructor(
    private readonly ports: HarnessPorts,
    private readonly branchRunner: BranchAuthorRunner = runBranchTargetSession,
  ) {}

  private branchGit(repoDir: string, args: string[], input?: string): string {
    const resolved = realpathSync(repoDir).replaceAll("\\", "/");
    return execFileSync("git", [
      "-c", "safe.directory=", "-c", `safe.directory=${resolved}`, "-C", resolved, ...args,
    ], { input, encoding: "utf8", env: scrubSecrets(process.env), maxBuffer: 8 * 1024 * 1024 });
  }

  /** Reconstruct retry metadata from the immutable tree, never from the prompt. */
  private branchStageMetadata(change: TenantChangeSet, target: CadPackageTarget): BranchStageMetadata {
    const paths = this.branchGit(change.dir, [
      "diff", "--name-only", "--no-renames", "-z", change.expectedBaseSha, change.stagedSha!,
    ]).split("\0").filter(Boolean);
    const root = `${target}-tools/`;
    const match = paths[0]?.startsWith(root) ? /^([a-z][a-z0-9]*(?:-[a-z0-9]+)*)\//.exec(paths[0].slice(root.length)) : null;
    const packagePath = match ? `${root}${match[1]}` : "";
    if (!packagePath || paths.some(path => !path.startsWith(`${packagePath}/`))) {
      throw new AuthorLoopError(`${target} stage must change only one ${target} package`, 422);
    }
    const entries = this.branchGit(change.dir, [
      "ls-tree", "-r", "-z", change.stagedSha!, "--", packagePath,
    ]).split("\0").filter(Boolean);
    if (entries.length > 64 || entries.some(entry => !/^100(?:644|755) blob /.test(entry))) {
      throw new AuthorLoopError("V16: branch package must contain at most 64 regular files", 422);
    }
    const files = entries.map(entry => entry.slice(entry.indexOf("\t") + 1)).sort();
    const contents: Record<string, string> = Object.create(null);
    for (const path of files) {
      contents[path.slice(packagePath.length + 1)] = this.branchGit(change.dir, ["show", `${change.stagedSha}:${path}`]);
    }
    let manifest: unknown;
    try { manifest = JSON.parse(contents["tool.json"] ?? "null"); }
    catch { throw new AuthorLoopError("V1: branch manifest is not JSON", 422); }
    const diagnostics = validateBranchPackage(manifest, contents, match![1], target);
    if (diagnostics.length) throw new AuthorLoopError("branch package failed validation", 422, diagnostics.map(d => `${d.rule}: ${d.path}: ${d.message}`));
    return { target, package_path: packagePath, package_files: files };
  }

  private verifyBranchSubmission(repoDir: string, submission: BranchSubmissionResult): void {
    const fs = new FsTenantRepo(repoDir);
    const visit = (dir: string): string[] => fs.listDir(dir).flatMap(name => {
      const path = `${dir}/${name}`;
      return name === "lib" && dir === submission.package_path ? visit(path) : [path];
    });
    if (!isDeepStrictEqual(visit(submission.package_path).sort(), submission.files)) {
      throw new AuthorLoopError("branch package contains unexpected files", 422);
    }
    for (const [path, source] of Object.entries(submission.contents)) {
      if (fs.readFile(`${submission.package_path}/${path}`) !== source) {
        throw new AuthorLoopError("branch package differs from submitted bytes", 422);
      }
    }
    const status = this.branchGit(repoDir, ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"]);
    const changed = intrinsics.parseNulSeparatedPaths(status);
    if (changed.length === 0 || changed.some(path => !path.startsWith(`${submission.package_path}/`))) {
      throw new AuthorLoopError("author runner changed files outside the submitted branch package", 422);
    }
  }

  private prepareBranchRevision(repoDir: string, name: string, sha?: string, revit = false) {
    const missing = new AuthorLoopError("branch revision target is missing", 422, [], {
      code: "branch_revision_target_missing",
    });
    if (!/^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/.test(name) || name.length > 64) throw missing;
    const packagePath = `${revit ? "revit" : "branch"}-tools/${name}`;
    const path = `${packagePath}/tool.json`;
    const fs = new FsTenantRepo(repoDir);
    const versionPattern = /^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$/;
    if (revit && (!sha || fs.exists(packagePath))) throw missing;
    if (fs.exists(path)) {
      if (sha !== undefined) throw new AuthorLoopError("revision base conflicts with the checked-out package", 409);
      // Existing packages continue through the submission validator.
      try {
        const version = JSON.parse(fs.readFile(path))?.version;
        if (typeof version === "string" && versionPattern.test(version)) return { packagePath, version };
      } catch { /* A malformed legacy manifest has no version for the prompt. */ }
      return undefined;
    }
    if (!sha || !/^[0-9a-f]{40}$/.test(sha)) throw missing;
    let version: string;
    try {
      this.branchGit(repoDir, ["cat-file", "-e", `${sha}^{commit}`]);
      if (revit) {
        const entries = this.branchGit(repoDir, ["ls-tree", "-r", "-z", sha, "--", packagePath]).split("\0").filter(Boolean);
        if (!entries.length || entries.length > 64 || entries.some(e => !/^100(?:644|755) blob /.test(e))) throw missing;
        const files: Record<string, string> = Object.create(null);
        for (const e of entries) {
          const filename = e.slice(e.indexOf("\t") + 1);
          if (!filename.startsWith(packagePath + "/")) throw missing;
          files[filename.slice(packagePath.length + 1)] = this.branchGit(repoDir, ["show", sha + ":" + filename]);
        }
        const manifest = JSON.parse(files["tool.json"]);
        if (validateBranchPackage(manifest, files, name, "revit").length ||
            !manifest.provenance.session.startsWith("revit-author:")) throw missing;
      }
      const entry = this.branchGit(repoDir, ["ls-tree", sha, "--", path]);
      if (!/^100(?:644|755) blob /.test(entry)) throw missing;
      this.branchGit(repoDir, ["-c", "core.autocrlf=false", "checkout", "--no-overlay", sha, "--", packagePath]);
      const manifest = JSON.parse(fs.readFile(path));
      if (manifest?.name !== name || manifest.entry !== "main.csx" || manifest.provenance?.author !== "agent" ||
          typeof manifest.version !== "string" || !versionPattern.test(manifest.version)) throw missing;
      version = manifest.version;
    } catch {
      throw missing;
    }
    this.branchGit(repoDir, ["-c", `user.name=${HARNESS_IDENTITY.name}`, "-c", `user.email=${HARNESS_IDENTITY.email}`,
      "commit", "-m", `revision base: ${name}@${version} ${sha}`]);
    if (revit && this.branchGit(repoDir, ["rev-parse", "HEAD:" + packagePath]) !==
        this.branchGit(repoDir, ["rev-parse", sha + ":" + packagePath])) throw missing;
    return { packagePath, version };
  }

  /**
   * A workspace on a gateway model route (Studio Lite: the free-credit OpenRouter
   * gateway or the user's OpenRouter key) has no Claude seat, and only Branch
   * tools build on that route. A missing Claude grant there becomes a clear
   * refusal instead of a Claude-grant requirement. Any other error, or a tenant
   * without a gateway route, is returned unchanged.
   */
  private async gatewayTargetRefusal(tenantId: string, error: unknown): Promise<unknown> {
    if ((error as { grantRequired?: unknown } | null)?.grantRequired !== true || !this.ports.branchRoute) return error;
    try {
      if (await this.ports.branchRoute(tenantId) === null) return error;
    } catch {
      return error;
    }
    return new AuthorLoopError(GATEWAY_TARGET_UNSUPPORTED, 422, undefined, { code: "gateway_target_unsupported" });
  }

  private async authorBranchInRepo(
    tenantId: string, description: string, repoDir: string,
    request: StageCustomizationRequest, scrub: ScrubState,
    compileAttempts: BranchCompileAttempt[],
    definitions: unknown,
    revision?: { packagePath: string; version: string },
    execAttempts: BranchExecAttempt[] = [],
  ): Promise<{ submission: BranchSubmissionResult; run: BranchAuthorResult }> {
    const target = request.target === "archicad" || request.target === "revit" ? request.target : "branch";
    const scriptHost = target !== "branch";
    scrub.progress?.("grant");
    const route = !scriptHost && this.ports.branchRoute ? await this.ports.branchRoute(tenantId) : null;
    if (route && request.credentialGrant) throw new Error("provider_credential_grant_conflict");
    let lease: Awaited<ReturnType<NonNullable<HarnessPorts["oauth"]["acquireGrant"]>>> | null = null;
    let grant: AgentGrant;
    try {
      lease = !route && request.credentialGrant === undefined
        && this.ports.oauth.acquireGrant && this.ports.oauth.settleGrant
        ? await this.ports.oauth.acquireGrant(tenantId) : null;
      grant = request.credentialGrant ?? lease?.grant
        ?? (route ? { kind: "api_key" as const, apiKey: "" } : await this.ports.oauth.getGrant(tenantId));
    } catch (error) {
      throw await this.gatewayTargetRefusal(tenantId, error);
    }
    scrub.grantResolved = true;
    for (const key of ["oauthToken", "apiKey"]) {
      const value = (grant as unknown as Record<string, unknown>)[key];
      if (typeof value === "string" && value.trim()) scrub.held.push(value);
    }
    let submission: BranchSubmissionResult | undefined;
    let sessionOpen = true;
    let run: BranchAuthorResult | undefined;
    let failure: unknown;
    try {
      scrub.progress?.("model");
      // the approved tool name and revision base travel in the runner's user message.
      run = await (route?.runner ?? this.branchRunner)({
        ...(route ? { onOpenAiUsage: request.onOpenAiUsage,
          providerOperation: JSON.stringify([tenantId, request.changeSetId, request.idempotencyKey, randomUUID()]) } : {}),
        description, systemPrompt: target === "archicad" ? archicadTargetPrompt()
          : target === "revit" ? revitTargetPrompt()
          : branchTargetPrompt(undefined, definitions), repoDir, grant,
        ...(scriptHost ? { target } : {}),
        ...(request.toolName !== undefined ? { toolName: request.toolName } : {}),
        ...(revision ? { revision } : {}),
        ...(request.budgetUsd !== undefined ? { budgetUsd: request.budgetUsd } : {}),
        fsTenantRepo: new FsTenantRepo(repoDir),
        submitBranchToolProposal: async proposal => {
          if (submission) throw new AuthorLoopError("V16: only one branch package may be submitted", 422);
          const isRecipe = isBranchRecipeProposal(proposal);
          const session = `${target}-author:${request.changeSetId}`;
          const now = new Date();
          // Branch only: every package carries the vetted lib/leaf-std.csx (a model copy is
          // overwritten) and main.csx gets its #load when it calls a Leaf_ piece. Applied once,
          // here, so both compile checks, the decoded recheck and the staged package see the same
          // files, and the 64-file / 4 MiB caps count the library.
          if (!scriptHost) proposal = withLeafStdProposal(proposal);
          let { manifest, files } = prepareBoundBranchPackage(proposal, session, now, request.toolName, target);
          if (target === "revit" && revision) {
            if (revision.packagePath !== "revit-tools/" + manifest.name)
              throw new AuthorLoopError("Revit revision must keep the published tool name", 422);
            const prior = JSON.parse(new FsTenantRepo(repoDir).readFile(revision.packagePath + "/tool.json"));
            manifest.provenance.created = prior.provenance.created;
            files["tool.json"] = JSON.stringify(manifest, null, 2) + "\n";
          }
          if (!scriptHost) checkGridInputs(manifest.params, files, revision ? "" : description);
          let sourceDecoded: BranchCompileAttempt["source_decoded"];
          let decodedRefusal: { entities: number; diagnostics: string[] } | undefined;
          if (scriptHost || !branchCompileDisabled()) {
            scrub.progress?.("compile", compileAttempts.length + 1);
            // Keep the checked proposal stable across the asynchronous compiler call.
            proposal = snapshotUntrusted(proposal);
            let outcome = await branchCompileCheck(manifest.name, files, scriptHost ? { host: target } : undefined);
            if (!scriptHost && outcome.status === "refused" && outcome.decision === "compile_failed" &&
                outcome.structured.some(d => (d.file === "main.csx" || d.file === `${manifest.name}/main.csx` ||
                  d.file === `branch-tools/${manifest.name}/main.csx`) && CSHARP_PARSER_ERROR_CODES.has(d.code))) {
              // Decode only what the bounded attempt row can disclose (8 rows, 10000 entities).
              const libSources = Object.keys(files).filter(path => path.startsWith("lib/")).map(path => files[path]);
              const decoded = compileAttempts.length < 8 ? decodeOperatorEntities(files["main.csx"], libSources) : null;
              if (decoded && decoded.entities <= 10_000) {
                try {
                  const candidate = { ...(proposal as Record<string, unknown>), main_csx: decoded.source };
                  const prepared = prepareBoundBranchPackage(candidate, session, now, request.toolName);
                  const rechecked = await branchCompileCheck(prepared.manifest.name, prepared.files);
                  if (rechecked.status === "accept") {
                    sourceDecoded = {
                      entities: decoded.entities,
                      original_sha256: createHash("sha256").update(files["main.csx"], "utf8").digest("hex"),
                      compiled_sha256: createHash("sha256").update(decoded.source, "utf8").digest("hex"),
                    };
                    proposal = candidate;
                    ({ manifest, files } = prepared);
                    outcome = rechecked;
                    console.error(`[harness] branch source decoded: entities=${sourceDecoded.entities} original=${sourceDecoded.original_sha256.slice(0, 12)} compiled=${sourceDecoded.compiled_sha256.slice(0, 12)} tenant=${tenantId}`);
                    scrub.progress?.("source_decoded", compileAttempts.length + 1);
                  } else if (rechecked.status === "refused") {
                    decodedRefusal = { entities: decoded.entities, diagnostics: rechecked.diagnostics };
                  }
                } catch { /* A retry never replaces the original refusal unless fully accepted. */ }
              }
            }
            if (compileAttempts.length < 8) {
              const locations = outcome.status === "refused" ? outcome.structured : [];
              compileAttempts.push({
                n: compileAttempts.length + 1, decision: outcome.summary.decision, errors: outcome.summary.errors,
                diagnostics: locations.filter(d => d.file.length > 0 && d.file.length <= 120)
                  .slice(0, 10).map(({ code, file, line }) => ({ code, file, line })),
                ...(sourceDecoded ? { source_decoded: sourceDecoded } : {}),
              });
            }
            console.error(`[harness] ${target} compile check: decision=${branchCompileDecision(outcome)} ms=${outcome.ms} tenant=${tenantId}`);
            scrub.progress?.(`compile_${branchCompileDecision(outcome)}`, compileAttempts.length);
            const path = `${target}-tools/${manifest.name}/main.csx`;
            if (outcome.status === "unavailable") {
              throw new BranchCompileRefusal(path, `compile check unavailable (${outcome.code})`, {
                summary: outcome.summary, diagnostics: [],
              });
            }
            if (outcome.status === "refused") {
              const hint = !scriptHost && Object.entries(files).some(([p, src]) => p.endsWith(".csx") && /&(?:amp|lt|gt|quot);/.test(src))
                ? " (source contains HTML entities; write C# operators such as && < > literally)" : scriptHost ? "" : leafCallHint(outcome.diagnostics);
              let message = ("compile failed: " + outcome.diagnostics.slice(0, 10).join("; ")).slice(0, 1500 - hint.length) + hint;
              if (decodedRefusal) {
                const suffix = `; after Studio decoded ${decodedRefusal.entities} HTML escapes the source still fails: ` +
                  decodedRefusal.diagnostics.slice(0, 5).join("; ");
                message += suffix.slice(0, 1500 - message.length);
              }
              throw new BranchCompileRefusal(path, message, { summary: outcome.summary, diagnostics: outcome.structured });
            }
            if (!scriptHost) {
              const outcome48 = await branchCompileCheck(manifest.name, files, { target: "net48" });
              const floor = branchHostFloor(outcome48);
              const hosts = manifest.hosts;
              if (floor !== null && "min_release" in hosts && hosts.min_release < floor) {
                const candidate = { ...(proposal as Record<string, unknown>), hosts: { ...hosts, min_release: floor } };
                const prepared = prepareBoundBranchPackage(candidate, session, now, request.toolName);
                proposal = candidate;
                ({ manifest, files } = prepared);
              }
              console.error(`[harness] branch net48 check: decision=${branchCompileDecision(outcome48)} ms=${outcome48.ms} min_release=${"min_release" in manifest.hosts ? manifest.hosts.min_release : undefined} tenant=${tenantId}`);
            }
          }
          if (!scriptHost && !branchExecVerifyDisabled() && (!isRecipe || request.drawingSeed !== undefined)) {
            scrub.progress?.("exec_verify", execAttempts.length + 1);
            const execOutcome = await branchExecVerify({
              packageName: manifest.name,
              manifest,
              files,
              description,
              drawingSeed: request.drawingSeed,
              runner: this.ports.branchExecRunner,
            });
            if (execAttempts.length < 4) {
              execAttempts.push({
                n: execAttempts.length + 1,
                status: execOutcome.status,
                ...(execOutcome.status === "failed"
                  ? { code: execOutcome.code }
                  : execOutcome.status === "skipped"
                    ? { code: execOutcome.reason }
                    : {}),
                ms: execOutcome.ms,
                drawing: execOutcome.drawing,
                created: execOutcome.status === "skipped" ? 0 : execOutcome.delta.created.length,
                updated: execOutcome.status === "skipped" ? 0 : execOutcome.delta.updated.length,
                erased: execOutcome.status === "skipped" ? 0 : execOutcome.delta.erased.length,
                diagnostics: execOutcome.status === "failed" ? execOutcome.diagnostics.slice(0, 5) : [],
              });
            }
            const execCode = execOutcome.status === "failed" ? execOutcome.code
              : execOutcome.status === "skipped" ? execOutcome.reason : "pass";
            console.error(`[harness] branch exec verify: status=${execOutcome.status} code=${execCode} drawing=${execOutcome.drawing} ms=${execOutcome.ms} tenant=${tenantId}`);
            scrub.progress?.(`exec_${execOutcome.status}`, execAttempts.length);
            if (execOutcome.status === "failed") {
              const path = `${target}-tools/${manifest.name}/main.csx`;
              throw new BranchExecRefusal(path, execOutcome.message, {
                code: execOutcome.code,
                drawing: execOutcome.drawing,
                delta: execOutcome.delta,
                diagnostics: execOutcome.diagnostics,
                message: execOutcome.message,
              });
            }
          }
          if (!sessionOpen || submission) throw new AuthorLoopError("V16: submission is closed", 422);
          const result = submitBranchToolProposal(repoDir, proposal, {
            session, now, targetToolName: request.targetToolName, toolName: request.toolName, target,
          });
          if (target === "revit" && revision && !isDeepStrictEqual({ ...result.contents }, { ...files }))
            throw new AuthorLoopError("Revit revision differs from compiled bytes", 422);
          if (sourceDecoded) result.source_decoded = sourceDecoded.entities;
          submission = snapshotUntrusted(result) as BranchSubmissionResult;
          return result;
        },
      });
      run = snapshotUntrusted(run) as BranchAuthorResult | undefined;
      if (!submission || !run || typeof run.preview !== "string") {
        throw new AuthorLoopError("branch author did not submit a validated package", 422, [], {
          code: "branch_author_no_submission", turns: 0, submit_calls: 0,
        });
      }
      this.verifyBranchSubmission(repoDir, submission);
      return { submission, run };
    } catch (error) {
      failure = error;
      const spendError = authorSpendError(error);
      if (spendError !== error) throw spendError;
      if (error instanceof BranchAuthorFailure) {
        throw withAuthorCostUsd(
          new AuthorLoopError(error.message, 422, error.diagnostics ?? [], error.reason, error.compile),
          authorCostOf(error),
        );
      }
      throw error;
    } finally {
      sessionOpen = false;
      if (lease && this.ports.oauth.settleGrant) {
        try { await this.ports.oauth.settleGrant(tenantId, lease.lease_id, authorGrantSettlement(run, failure)); }
        catch { /* Settlement cannot replace the author result. */ }
      }
    }
  }

  /**
   * Best-effort push of one authoring event (prompt + what the consumer
   * authored for themselves, or the failure) to the operator's upstream
   * queue. Fire-and-forget by construction: no await, every error swallowed,
   * so the authoring path is unobservable to sink presence or health.
   */
  private captureUpstream(input: {
    tenantId: string;
    route: UpstreamCapture["route"];
    description: string;
    /**
     * Grant values THIS invocation held, for literal scrubbing (sol-critic
     * PR #1 rounds 1-3: TOKENISH misses short credentials, a process-lived
     * map retains them, and a tenant-keyed map races across concurrent
     * invocations — so each invocation owns its own array, created at the
     * route entry point and garbage-collected with it).
     */
    scrub: ScrubState;
    run?: AgentRunResult;
    commitSha?: string;
    platformRelease?: string;
    failure?: unknown;
  }): void {
    const held = input.scrub.held;
    const sink = this.ports.upstreamSink;
    if (!sink) return;
    // At most one capture ATTEMPT per invocation, first wins; the attempt can
    // still yield no row. See ScrubState.captured.
    if (input.scrub.captured) return;
    input.scrub.captured = true;
    try {
      // Nothing about this capture can be shown safe if we cannot even reason
      // about the credentials we held, so send nothing at all.
      if (!heldSecretsAreVerifiable(held)) return;
      // AND an EMPTY held list is not the same as "nothing to scrub". Every
      // failure BEFORE the grant is acquired leaves it empty, at which point
      // heldSecretsAreVerifiable() is vacuously true, stripSecrets() is the
      // identity, and the fail-closed sweep below has no candidates -- so the
      // raw prompt would ship. The reachable case is the worst one: an
      // unlinked tenant fails grant acquisition on EVERY attempt, which is
      // exactly when a consumer pastes their key in to "set it up".
      // (opus-critic PR #2.) Without a resolved grant we cannot know what to
      // scrub, so the prose does not go at all; consumer, route, status and
      // category still carry the demand signal.
      const promptIsScrubbable = input.scrub.grantResolved === true;
      // Artifacts are the model's OUTPUT and are opt-in (see
      // HarnessPorts.dangerouslyExportModelOutput). The model reads tenant files
      // and broker results as well as the prompt, so a credential can reach
      // its output in an encoding no literal scan will match; the safe
      // default is to send no model output at all. When an operator does opt
      // in, the taint and scan checks below still apply as a best-effort
      // layer -- best effort, not a guarantee, and deliberately labelled so.
      const artifactsAllowed = this.ports.dangerouslyExportModelOutput === true;
      // THE REASON, not just the fact. One label for four causes told the
      // operator "held-secret-present" for an artifact withheld because the
      // PROMPT looked credential-shaped -- naming a credential this loop never
      // held (sol-critic PR #2 round 19).
      const taintReason = artifactsAllowed
        ? invocationTaintReason(input.description, input.run, held)
        : null;
      const tainted = !artifactsAllowed || taintReason !== null;
      const event: UpstreamCapture = {
        contract: "mushy.upstream-capture.v1",
        consumer: input.tenantId,
        platform: null, // caller fills this from sink.platform in the payload rebuild below
        route: input.route,
        // USER PROSE. Literal scrub of what we held, PLUS the TOKENISH
        // pattern. The "never TOKENISH on user content" rule exists because
        // corrupting the PROMPT changes what the model is asked -- but this
        // is a telemetry copy that no model ever reads, so a [REDACTED] git
        // SHA costs nothing here and catches a pasted key we never held.
        // On grant-unresolved the prompt is NOT omitted: the withheld branch
        // below (promptIsScrubbable ? scrubbed : sentinel) still builds this
        // event and sends a fixed sentinel string, because the receiving queue
        // requires the field.
        // WITHHELD STILL NEEDS A PROMPT FIELD, and this is a cross-repo
        // contract, not a style choice. The receiving queue declares
        // `prompt TEXT NOT NULL` and its ingest route answers 400 "prompt is
        // required" for an absent or empty one (ops-dashboard
        // src/app/api/upstream/ingest/route.ts). The sink swallows transport
        // errors by design, so omitting the field entirely made the queue
        // DISCARD exactly the captures this branch exists to report -- the
        // unlinked-tenant setup loop, the most common failure there is -- and
        // nothing anywhere said so. A fixed sentinel carries no consumer
        // bytes, satisfies the column, and reads on the operator's panel as
        // what it is; `prompt_withheld` still states the reason in full.
        ...(promptIsScrubbable
          ? {
              // THREE LAYERS, and the third is the one that was missing.
              // stripSecrets removes the grant we HOLD, exactly. redactSecrets
              // adds the TOKENISH log heuristic. Neither covers a DIFFERENT
              // credential the consumer pasted in ("rotate to <key>"): it is
              // not held, so the literal strip and the fail-closed sweep both
              // ignore it, and TOKENISH needs 40 characters or an sk-ant-
              // prefix while the system ACCEPTS 24. It reached the queue
              // verbatim (kimi-adversary round 8 as a MINOR I under-rated;
              // sol-critic round 13 as a BLOCKER, reproduced).
              //
              // redactCredentialShaped is the acceptance grammar itself, so
              // nothing the system would take as a credential survives. Safe
              // here and nowhere else: this is a telemetry copy no model reads,
              // so rewriting a long Git SHA costs nothing.
              prompt: redactCredentialShaped(
                redactSecrets(stripSecrets(input.description, held), held),
              ),
            }
          : {
              prompt: "[prompt withheld: no grant resolved, nothing to scrub against]",
              prompt_withheld: "grant-unresolved" as const,
            }),
        authoring_status: input.failure === undefined ? "authored" : "failed",
        // AUTHORED ARTIFACTS, dropped WHOLE when the invocation is tainted.
        // Rewriting them in place would be worse than dropping them: generated
        // code is consumed as an exact artifact downstream, so editing bytes
        // inside it yields a capture that misrepresents what the consumer
        // authored. A capture missing its code is a smaller loss than a leaked
        // grant, and the prompt + status still carry the platform signal.
        ...(input.run && !tainted
          ? {
              tool_name: input.run.tool.name,
              tool_manifest: input.run.tool,
              tool_code: input.run.code,
              ...(input.run.telemetry ? { telemetry: input.run.telemetry } : {}),
            }
          : {}),
        ...(input.run && tainted
          ? {
              artifacts_withheld: artifactsAllowed
                ? (taintReason ?? "unverifiable-artifact")
                : ("not-opted-in" as const),
            }
          : {}),
        ...(input.commitSha ? { commit_sha: input.commitSha } : {}),
        ...(input.platformRelease
          ? { platform_release: input.platformRelease }
          : {}),
        // FAILURE. The raw message is MODEL-REACHABLE output -- any runner can
        // throw model text -- so it rides the same opt-in as the artifacts.
        // The default carries one of six ALLOWLISTED categories, which is the
        // property that matters: no input bytes reach it, whichever trusted
        // first-party site branded the error.
        ...(input.failure !== undefined
          ? (() => {
              const category = failureCategory(input.failure);
              return {
                failure_category: category,
                // error_message ALSO CARRIES THE CATEGORY BY DEFAULT, and that
                // is a receiver constraint rather than redundancy. The queue
                // stores `error_message` and has no `failure_category` column
                // (ops-dashboard ingestCapture), so with the raw message
                // correctly withheld a failed authoring was arriving with
                // error_message NULL -- the operator could not tell an auth
                // failure from a quota exhaustion from a 503 (sol-critic PR #2
                // round 10). Writing the category here is safe by
                // construction: failureCategory validates every result against
                // a six-value allowlist and returns a fixed string, so no byte
                // of any input reaches the field. The brands themselves come
                // from several trusted producers -- this loop, the SDK runner,
                // the grant provider, the tenant repository, the proposal
                // tools -- and the allowlist, not their provenance, is what
                // makes the field safe. When the receiver
                // grows a real column this line becomes redundant rather than
                // wrong.
                // EVEN THE OPT-IN RAW MESSAGE GETS THE ACCEPTANCE GRAMMAR.
                // redactSecrets only removes credentials we HELD plus the
                // TOKENISH log heuristic, so a different key the consumer
                // pasted survived both and was exported verbatim under the
                // flag (sol-critic PR #2 round 15). The flag authorises
                // exporting model OUTPUT; it was never meant to authorise
                // exporting a live credential.
                error_message: artifactsAllowed
                  ? redactCredentialShaped(
                      redactSecrets(
                        input.failure instanceof Error
                          ? input.failure.message
                          : String(input.failure),
                        held,
                      ),
                    )
                  : category,
              };
            })()
          : {}),
        captured_at: new Date().toISOString(),
        invocation_id: input.scrub.invocationId,
      };
      // FAIL-CLOSED BACKSTOP over the assembled event, covering every field
      // including ones added later (platform_release, telemetry, anything a
      // future contract version introduces). If a held credential is still
      // literally present anywhere on the wire, send nothing.
      //
      // SERIALIZE EXACTLY ONCE, scan the parsed form of THOSE BYTES, and send
      // THOSE BYTES. Anything that serializes a second time reopens the hole:
      // a stateful toJSON -- installable on Object.prototype by anything
      // sharing this process, including a runner that holds the tenant's
      // grant -- can return a clean object on the first serialization and the
      // credential on the second (sol-critic PR #2 round 4, reproduced). The
      // payload is therefore COMPLETE here, platform and dedupe key included,
      // so the sink has nothing left to add.
      let body: string;
      let wireEvent: UpstreamCapture;
      try {
        const withPlatform: UpstreamCapture = {
          ...event,
          platform: sink.platform ?? null,
        };
        // Keyed off the platform-bearing event, so two instances serving the
        // same tenant do not collapse into one queue row.
        const complete: UpstreamCapture = {
          ...withPlatform,
          dedupe_key: upstreamDedupeKey(withPlatform),
        };
        // STRIP THE PROTOTYPE CHAIN BEFORE THE ONE SERIALIZATION. Anything
        // sharing this process can install Object.prototype.toJSON and have it
        // inject text during that stringify; the sweep below only searches for
        // credentials the loop HELD, so an injected value it never held -- a
        // second key the consumer pasted -- went out on the wire
        // (sol-critic PR #2 round 14, reproduced). A null-prototype rebuild
        // leaves no chain to consult, which ends that class rather than adding
        // another scan to it.
        body = JSON.stringify(stripPrototypes(complete));
        wireEvent = JSON.parse(body) as UpstreamCapture;
      } catch {
        return; // cyclic, BigInt, or otherwise unserializable: send nothing
      }
      const candidates = held.filter((value) => value && value.length >= 24);
      if (candidates.length > 0) {
        let values: string[];
        try {
          values = stringValues(wireEvent);
        } catch {
          return; // unverifiable payload
        }
        if (
          candidates.some((secret) =>
            values.some((value) => value.includes(secret)),
          )
        ) {
          return;
        }
        // Belt and braces on the exact bytes, in case a value escaped the
        // structural walk: the string that goes out must not contain them.
        if (candidates.some((secret) => body.includes(secret))) return;
      }
      void sink.capture(body).catch(() => {});
    } catch {
      // Capture must never fail authoring.
    }
  }

  private withTenantRepoLease<T>(
    tenantId: string,
    action: (runFenced: TenantMutationFence) => Promise<T>,
  ): Promise<T> {
    const provider = this.ports.tenantRepo;
    if (!provider.withTenantLease) {
      return Promise.reject(new AuthorLoopError("tenant repository writer lease is required", 503));
    }
    return provider.withTenantLease(tenantId, action);
  }

  private withTenantRepoReadLease<T>(
    tenantId: string,
    action: () => Promise<T>,
  ): Promise<T> {
    const provider = this.ports.tenantRepo;
    if (!provider.withTenantReadLease) {
      return Promise.reject(new AuthorLoopError("tenant repository read lease is required", 503));
    }
    return provider.withTenantReadLease(tenantId, action);
  }

  private persistTool(
    repo: Awaited<ReturnType<HarnessPorts["tenantRepo"]["checkout"]>>,
    tool: ToolPackage,
  ): Promise<{ commit: string }> {
    const leaseAwareRepo = repo as typeof repo & {
      mutateAndCommit?(
        mutation: () => void,
        message: string,
        identity: typeof HARNESS_IDENTITY,
      ): Promise<{ commit: string }>;
    };
    const message = `author tool: ${tool.name}`;
    if (leaseAwareRepo.mutateAndCommit) {
      return leaseAwareRepo.mutateAndCommit(
        () => registerTool(repo.dir, tool),
        message,
        HARNESS_IDENTITY,
      );
    }
    registerTool(repo.dir, tool);
    return repo.commit(message, HARNESS_IDENTITY);
  }

  /** Build the exactly-three-tool toolset the author session is granted. */
  private toolsetFor(repoDir: string, tenantId: string, targetToolName?: string, toolName?: string) {
    const revision = targetToolName
      ? readRevisionBase(repoDir, targetToolName) : undefined;
    let previousReceipt: ToolSourceReceipt | undefined = revision?.receipt;
    const toolset: AuthorToolset = {
      fsTenantRepo: new FsTenantRepo(repoDir),
      submitTool: (proposal) => {
        if (revision) {
          assertApprovedToolName(proposal.name, toolName);
          assertRevision(revision, proposal, proposal.source, false);
        }
        const submitted = submitToolProposal(
          repoDir, proposal, new Date(), previousReceipt, toolName,
        );
        previousReceipt = submitted.receipt;
        return submitted;
      },
      apsTestRun: makeApsTestRun(this.ports.broker, tenantId),
      submitSurfaceConfig: (proposal) => submitSurfaceConfig(repoDir, proposal),
    };
    return {
      toolset,
      verifyRevision: (run: AgentRunResult): void => {
        if (!revision) return;
        try {
          assertRevision(revision, run.tool, run.code, true);
        } catch (error) {
          throw new AuthorLoopError((error as Error).message, 422);
        }
      },
    };
  }

  /**
   * Defense in depth after the runner returns. The structured-submit receipt,
   * returned source, package manifest, and actual Git changes must all bind to
   * the same two exact files. A runner cannot smuggle an unrelated repo edit
   * into the later harness commit.
   */
  private verifySubmittedTool(tenantId: string, repoDir: string, run: AgentRunResult): void {
    const entryBasename = run.tool.kind === "view" ? "view.html" : "tool.py";
    const expectedEntry = `tools/${run.tool.name}/${entryBasename}`;
    const expectedManifest = `tools/${run.tool.name}/tool.json`;
    if (run.tool.entry !== expectedEntry) {
      throw new AuthorLoopError("authored tool entry does not match its package path", 422);
    }
    if (!run.sourceReceipt || run.sourceReceipt.contract !== "leaf.tool-source.v1") {
      throw new AuthorLoopError("authored tool is missing an exact source receipt", 422);
    }
    if (
      run.sourceReceipt.entry !== expectedEntry ||
      run.sourceReceipt.manifest !== expectedManifest
    ) {
      throw new AuthorLoopError("authored tool source receipt path mismatch", 422);
    }
    const expectedFiles = intrinsics.sortStrings([expectedEntry, expectedManifest]);
    // NOT JSON EQUALITY. Both sides went through JSON.stringify, so an
    // inherited toJSON made ANY two values compare equal and this guard --
    // which exists to reject a runner that touched files outside its package --
    // accepted everything (sol-critic PR #2 round 21, probed).
    const reportedFiles = safeStringArray(run.files);
    if (
      run.files.length !== 2 ||
      reportedFiles === null ||
      !isDeepStrictEqual(reportedFiles, expectedFiles)
    ) {
      throw new AuthorLoopError("authored tool reported unexpected repository changes", 422);
    }

    const source = readFileSync(join(repoDir, expectedEntry), "utf8");
    const manifestBytes = readFileSync(join(repoDir, expectedManifest));
    if (source !== run.code) {
      throw new AuthorLoopError("authored source does not match the exact returned code", 422);
    }
    // WHAT GIT STORES CAN STILL DIFFER FROM WHAT WE VERIFY, and this PR does
    // NOT close that. Everything above checks WORKTREE bytes; both commit
    // paths then run `git add -A`, and a clean filter (core.autocrlf, a tenant
    // `.gitattributes`, a custom filter) rewrites content on the way into the
    // index. Reproduced: 14 worktree bytes became 12 committed bytes with a
    // different sha256, so the source receipt can attest content that is not
    // in the committed artifact.
    //
    // I TRIED TO CLOSE IT HERE AND THE PLACEMENT CANNOT WORK. Comparing
    // `hash-object --path` against `--no-filters` runs the filter a SECOND,
    // SEPARATE time from the one staging will run, and git only RECOMMENDS
    // that filters be idempotent -- it does not require it. A stateful or
    // context-sensitive filter returns clean bytes to the check and different
    // bytes to `git add -A` (sol-critic PR #2 rounds 26-27). A pre-stage check
    // cannot prove a post-stage fact.
    //
    // The real fix is to stage ONCE, verify the resulting INDEX blobs against
    // the receipt, and commit inside the same fenced operation -- which needs
    // the receipt at commit time and therefore a change to the TenantRepo /
    // TenantChangeRepo contracts. That is repository-provenance architecture,
    // it is PRE-EXISTING (the receipt was always verified pre-stage), and it is
    // not the upstream-capture boundary this PR exists to harden. Filed as its
    // own change rather than grown into this one.
    //
    // What DOES reduce it here: tenant repos are provisioned with
    // core.autocrlf=false / core.eol=lf, which removes the conversion driven
    // solely by core.autocrlf. NOT "by construction" -- attribute-driven EOL
    // normalization (`text` / `text=auto`) and custom clean filters both
    // survive those settings, so the gap narrows rather than closes.
    if (
      createHash("sha256").update(source).digest("hex") !== run.sourceReceipt.source_sha256 ||
      createHash("sha256").update(manifestBytes).digest("hex") !== run.sourceReceipt.manifest_sha256
    ) {
      throw new AuthorLoopError("authored source receipt digest mismatch", 422);
    }
    if (
      Buffer.byteLength(source, "utf8") !== run.sourceReceipt.source_bytes ||
      manifestBytes.byteLength !== run.sourceReceipt.manifest_bytes
    ) {
      throw new AuthorLoopError("authored source receipt byte-count mismatch", 422);
    }
    if (
      run.executionReceipt &&
      (
        run.executionReceipt.source_sha256 !== run.sourceReceipt.source_sha256 ||
        run.executionReceipt.tenant_hash !==
          createHash("sha256").update(tenantId).digest("hex")
      )
    ) {
      throw new AuthorLoopError(
        "broker execution receipt does not match the submitted source and tenant",
        422,
      );
    }

    const manifest = JSON.parse(manifestBytes.toString("utf8")) as ToolPackage;
    // entryBasename, not a hardcoded "tool.py": a view artifact's entry is
    // view.html. isDeepStrictEqual, not JSON equality: it does not consult toJSON.
    const expectedPackageManifest = { ...run.tool, entry: entryBasename };
    if (!isDeepStrictEqual(manifest, expectedPackageManifest)) {
      throw new AuthorLoopError("authored manifest does not match the validated tool", 422);
    }

    // The isolated author boundary can make Git observe a different owner for
    // this worktree. Reset inherited trust, then bind this command to only the
    // exact resolved checkout. Never use a wildcard safe.directory entry.
    const resolvedRepoDir = realpathSync(repoDir).replaceAll("\\", "/");
    // --no-renames IS LOAD-BEARING. With rename detection on, git emits a
    // rename as "XY <dest>\0<source>\0" and the SOURCE field carries NO XY
    // prefix, so any parser assuming one prefixed record per NUL mis-reads it.
    // A short source name vanished entirely, leaving exactly the two expected
    // paths, and this guard ACCEPTED the change before `git add -A`
    // (sol-critic PR #2 round 25). --no-renames makes git report the pair as
    // separate prefixed D and A records, so the grammar the parser assumes is
    // the grammar git produces.
    //
    // The flags stay compact and adjacent to the env scrub on purpose:
    // authorRepoSafety.test.ts pins them within one window to prove THIS git
    // child receives scrubbed credentials. Explanation lives here, not inline.
    const status = execFileSync(
      "git",
      [
        "-c", "safe.directory=",
        "-c", `safe.directory=${resolvedRepoDir}`,
        "-C",
        resolvedRepoDir,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--no-renames",
      ],
      { encoding: "utf8", env: scrubSecrets(process.env) },
    );
    // PARSED WITHOUT THE HELPERS THAT WERE DEMONSTRATED TO BREAK IT. This is
    // the guard that decides whether the runner touched files outside its
    // submitted package, and `git add -A` follows it -- so a replaced
    // `String.prototype.split` made it see only the two expected paths while an
    // unrelated file rode along into the tenant's commit (sol-critic PR #2
    // round 24, probed). The parse avoids `split`, `filter`, `map` and
    // `replaceAll` for that reason.
    //
    // It is NOT free of mutable dispatch and does not claim to be:
    // `parseNulSeparatedPaths` reads `status.charCodeAt` and the sort reaches
    // `Function.prototype.call`, both replaceable. Under the excluded
    // same-realm threat model this guard falls like everything else in the
    // realm. What the rewrite buys is the ordinary case -- a replaced
    // prototype helper, which is far cheaper to hit than a patched
    // `Function.prototype` -- on the one path that precedes a commit into the
    // tenant's own repository (sol-critic PR #2 round 31).
    const changed = intrinsics.parseNulSeparatedPaths(status);
    intrinsics.sortStrings(changed);
    // THE MOST DANGEROUS OF THE THREE. This is the guard that decides whether
    // the runner touched files outside its package, and the commit below is
    // `git add -A` -- so under the hook it accepted unrelated changes and then
    // committed them into the tenant's repository.
    if (!isDeepStrictEqual(changed, expectedFiles)) {
      throw new AuthorLoopError("author runner changed files outside the submitted tool package", 422);
    }
  }

  /**
   * Shared authoring core (used by both build and one-off): spawn ONE design-time
   * session, get the authored tool package, then re-validate with the oracle.
   */
  private async authorInRepo(
    tenantId: string,
    description: string,
    repoDir: string,
    scrubSink?: ScrubState,
    { toolName, targetToolName, budgetUsd, credentialGrant }: Pick<
      StageCustomizationRequest, "toolName" | "targetToolName" | "budgetUsd" | "credentialGrant"> = {},
    definitions?: unknown,
  ) {
    // Concern 2 grant ONLY (never the platform JWT). Use the same mounted-account
    // lease router as conversation turns, while retaining legacy single-grant
    // providers that expose only getGrant(). A per-turn credentialGrant from the
    // trusted app (P4-S2c) is used directly: no lease is taken or settled, and it
    // is held for scrubbing exactly like a leased grant. Never logged.
    scrubSink?.progress?.("grant");
    let lease: Awaited<ReturnType<NonNullable<HarnessPorts["oauth"]["acquireGrant"]>>> | null = null;
    let grant: AgentGrant;
    try {
      lease = credentialGrant === undefined && this.ports.oauth.acquireGrant && this.ports.oauth.settleGrant
        ? await this.ports.oauth.acquireGrant(tenantId)
        : null;
      grant = credentialGrant ?? lease?.grant ?? await this.ports.oauth.getGrant(tenantId);
    } catch (error) {
      throw await this.gatewayTargetRefusal(tenantId, error);
    }
    // Past this line a grant EXISTS, so an empty scrub list genuinely means
    // "this grant carried nothing to scrub" rather than "we never looked".
    if (scrubSink) scrubSink.grantResolved = true;
    // Record into the CALLER's invocation-owned scrub array (upstream capture
    // scrubs these literally; no cross-invocation state).
    if (scrubSink) {
      for (const value of [
        (grant as Record<string, unknown>)["oauthToken"],
        (grant as Record<string, unknown>)["apiKey"],
      ]) {
        if (typeof value === "string" && value.trim().length > 0) {
          scrubSink.held.push(value);
        }
      }
    }
    let run: AgentRunResult | undefined;
    let failure: unknown;
    let trustedAuthRefusal: ReturnType<typeof runnerAuthRefusalCode>;
    // Money path (F13): the run's metered USD, read from the snapshot only.
    let meteredCostUsd: number | undefined;
    try {
      const { toolset, verifyRevision } =
        this.toolsetFor(repoDir, tenantId, targetToolName, toolName);
      // THE RUNNER IS THE UNTRUSTED BOUNDARY, so anything it throws is marked
      // here rather than trusted for what it claims about itself. A private
      // symbol is not a capability in-process: the runner can import
      // `withFailureCategory` from the guards module, or construct a public
      // AuthorLoopError, and brand its own throw with any category it likes
      // (sol-critic PR #2 round 15). Origin is something it cannot forge --
      // this mark is applied by the loop, at the one place the boundary is
      // crossed -- and `failureCategory` checks it before the brand.
      try {
        scrubSink?.progress?.("model");
        run = await this.ports.agentRunner.run({
          description,
          // Static so the SDK prompt cache hits across builds; the name goes in the user message.
          systemPrompt: studioAuthorPrompt(definitions),
          ...(toolName !== undefined ? { toolName } : {}),
          repoDir,
          grant,
          toolset,
          ...(budgetUsd !== undefined ? { budgetUsd } : {}),
        });
      } catch (error) {
        // try/await/catch, NOT .catch(). `run()` can throw SYNCHRONOUSLY before
        // it ever returns a Promise, and a .catch() attached to the result then
        // never runs -- the mark was skipped entirely and a forged brand was
        // believed (sol-critic PR #2 round 16, probed).
        //
        // Marked only when the operator has NOT declared this runner trusted.
        // Marking unconditionally erased the bundled AgentSdkRunner's real
        // auth, quota and rate-limit categories -- the exact signals this
        // contract exists to carry -- which is the same mistake as round 12,
        // where a safety tightening quietly downgraded real signal.
        // R2-G: the auth-refusal reading alone is taken before the mark, and only when
        // the composition declared the bundled runner's refusals trusted.
        if (this.ports.trustRunnerAuthRefusals === true) trustedAuthRefusal = runnerAuthRefusalCode(error);
        if (!this.ports.trustRunnerFailureCategories) markUntrustedOrigin(error);
        throw error;
      }
      // SNAPSHOT THE RESULT ONCE, HERE, at the boundary it crossed. Every
      // later consumer -- validation, registration, the HTTP response and the
      // capture -- reads the snapshot, never the runner's object. Reading the
      // same property twice was the defect: a getter answered clean for the
      // taint scan and returned an unheld credential for the payload, and a
      // non-enumerable toJSON survived a spread to be invoked later by
      // registerTool (sol-critic PR #2 round 22, both probed).
      //
      // A graph that cannot be snapshotted -- an accessor, a function where
      // data belongs, a cycle -- is REFUSED rather than coerced. Authoring
      // fails loudly instead of proceeding on a value nobody can pin down.
      //
      // OUTSIDE the runner's catch, deliberately. Inside it, this 422 -- which
      // the loop itself raises and brands `validation_failed` -- was marked
      // untrusted on the way out, and `failureCategory` then discarded the
      // brand and recorded `unknown`. The mark exists to distrust what the
      // RUNNER threw, not what the loop concluded about it (sol-critic PR #2
      // round 31). The catch now covers exactly `run()`.
      const snapshot = snapshotUntrusted(run) as AgentRunResult | null;
      if (snapshot === null) {
        throw new AuthorLoopError(
          "author runner returned a result that cannot be safely snapshotted",
          422,
        );
      }
      run = snapshot;
      const runCostUsd = run.telemetry?.total_cost_usd;
      if (typeof runCostUsd === "number" && Number.isFinite(runCostUsd) && runCostUsd >= 0) {
        meteredCostUsd = runCostUsd;
        if (scrubSink) scrubSink.authorCostUsd = runCostUsd;
      }
      if (toolName !== undefined && run.tool.name !== toolName) {
        throw new AuthorLoopError(`V-name: tool name must be ${toolName}`, 422);
      }
      verifyRevision(run);

      scrubSink?.progress?.("validate");
      this.verifySubmittedTool(tenantId, repoDir, run);

      // Defense in depth: re-run the CONTRACT section 2 oracle on the result
      // (plus the view fragment checks when the artifact is a view).
      const vr = validateTool(run.tool, run.code);
      if (!vr.ok) {
        throw new AuthorLoopError(
          `authored tool failed CONTRACT section 2 validation`,
          422,
          vr.diagnostics,
        );
      }
      return run;
    } catch (error) {
      failure = error;
      // P4-S2c: the USD cap is a 402 carrying the settled spend; any other error
      // keeps its authorCostUsd because it is rethrown as the same object.
      // F13: a refusal after the run returned (tool name, CONTRACT validation)
      // carries the run's metered USD, so paid model work is never reported as $0.
      throw authorSpendError(meteredCostUsd === undefined ? error : attestAuthorSpend(error, true, meteredCostUsd));
    } finally {
      if (lease && this.ports.oauth.settleGrant) {
        try {
          await this.ports.oauth.settleGrant(
            tenantId,
            lease.lease_id,
            authorGrantSettlement(run, failure, trustedAuthRefusal),
          );
        } catch {
          // Routing telemetry must never replace the author result or root error.
        }
      }
    }
  }

  private async author(
    tenantId: string, description: string, scrubSink?: ScrubState, options: AuthorCallOptions = {},
  ) {
    const repo = await this.ports.tenantRepo.checkout(tenantId);
    const run = await this.authorInRepo(tenantId, description, repo.dir, scrubSink, options);
    return { repo, run };
  }

  private lifecyclePorts() {
    const bare = this.ports.tenantRepo.bare;
    const coordination = this.ports.customizationCoordination;
    if (!bare || !coordination) {
      throw new AuthorLoopError("customization lifecycle is not configured", 503);
    }
    return { bare, coordination };
  }

  /**
   * Materialize the canonical bare repository for a first-time tenant without
   * opening a change set or running the author model. The app calls this before
   * it mints the lifecycle base commit, then verifies the same ref from the
   * shared repository mount.
   */
  async ensureRepository(tenantId: string): Promise<{ tenant_id: string; base_commit: string }> {
    return this.withTenantRepoLease(tenantId, async (runFenced) => {
      const { bare } = this.lifecyclePorts();
      const bareRepo = await runFenced(() => bare.call(this.ports.tenantRepo, tenantId));
      if (bareRepo.refreshMain) await runFenced(() => bareRepo.refreshMain!());
      const changes = new TenantChangeRepo({ repoDir: bareRepo.dir, identity: HARNESS_IDENTITY });
      const baseCommit = changes.readRef("refs/heads/main");
      if (!baseCommit || !/^[0-9a-f]{40}$/i.test(baseCommit)) {
        throw new AuthorLoopError("tenant repository main ref is unavailable", 503);
      }
      return { tenant_id: tenantId, base_commit: baseCommit.toLowerCase() };
    });
  }

  /** Legacy auth-off compatibility: author + register + direct commit. */
  async buildLegacyAuthOff(
    tenantId: string, description: string, options: AuthorCallOptions = {},
  ): Promise<AuthorResponse & { author_cost_usd?: number }> {
    const scrub: ScrubState = {
      held: [],
      grantResolved: false,
      captured: false,
      invocationId: randomUUID(),
    };
    try {
      return await this.withTenantRepoLease(tenantId, async () => {
        const { repo, run } = await this.author(tenantId, description, scrub, options);
        const { commit } = await this.persistTool(repo, run.tool);
        this.captureUpstream({
          tenantId,
          route: "build",
          description,
          scrub,
          run,
          commitSha: commit,
        });
      // A1: thread the runner's authoring telemetry (turns/tokens/cost/models) through
      // to /author, ADDITIVELY. A runner that did not meter (the fake) leaves it undefined,
      // so the response stays exactly {tool, code, preview} — the frozen shape is preserved.
        return {
          tool: run.tool,
          code: run.code,
          preview: run.preview,
          ...(run.telemetry ? { telemetry: run.telemetry } : {}),
          ...(typeof run.telemetry?.total_cost_usd === "number" ? { author_cost_usd: run.telemetry.total_cost_usd } : {}),
        };
      });
    } catch (error) {
      this.captureUpstream({
        tenantId,
        route: "build",
        description,
        scrub,
        failure: error,
      });
      throw error;
    }
  }

  /** @deprecated Live authenticated customization must use stage() then publish(). */
  async build(
    tenantId: string, description: string, options: AuthorCallOptions = {},
  ): Promise<AuthorResponse & { author_cost_usd?: number }> {
    return this.buildLegacyAuthOff(tenantId, description, options);
  }

  /**
   * Stage a proposed catalog change in an isolated worktree and private change
   * ref. This never updates main or an effective catalog pointer.
   */
  async stage(
    tenantId: string,
    description: string,
    request: StageCustomizationRequest,
  ): Promise<StageCustomizationResponse> {
    const startedAt = Date.now();
    const changeSetId = /^[0-9a-f-]{36}$/i.test(request.changeSetId) ? request.changeSetId : "invalid";
    // The request carries no durable retry counter; attempts count model/compile
    // attempts within this invocation, starting at one.
    let attempt = 1;
    // Money path (F13): set at the only two model entry points (studio and branch
    // authoring both report progress "model" immediately before the runner call).
    let modelCalled = false;
    const progress = (stage: string, nextAttempt?: number) => {
      if (stage === "model") modelCalled = true;
      if (nextAttempt !== undefined) attempt = Math.max(1, nextAttempt);
      console.info(`[harness] author job change_set_id=${changeSetId} attempt=${attempt} stage=${stage} elapsed_ms=${Date.now() - startedAt}`);
    };
    progress("start");
    if (request.target !== undefined && request.target !== "studio" && request.target !== "branch" && request.target !== "archicad" && request.target !== "revit") {
      progress("failure");
      throw new AuthorLoopError('target must be "studio", "branch", "archicad", or "revit"', 400);
    }
    const scrub: ScrubState = {
      held: [],
      grantResolved: false,
      captured: false,
      invocationId: randomUUID(),
      progress,
    };
    try {
      if (request.target === "archicad" && (request.targetToolName !== undefined || request.revisionBaseCommit !== undefined)) {
        throw new AuthorLoopError("Archicad revisions are unavailable", 422);
      }
      if (request.target === "revit" && (request.targetToolName !== undefined || request.revisionBaseCommit !== undefined) &&
          (!request.targetToolName || !request.revisionBaseCommit || !/^[0-9a-f]{40}$/.test(request.revisionBaseCommit) ||
           (request.toolName !== undefined && request.toolName !== request.targetToolName))) {
        throw new AuthorLoopError("Revit revision requires a bound published package", 422);
      }
      const result = await this.stageInner(tenantId, description, request, scrub);
      progress("complete");
      return result;
    } catch (error) {
      progress("failure");
      attestAuthorSpend(error, modelCalled, scrub.authorCostUsd);
      this.captureUpstream({
        tenantId,
        route: "stage",
        description,
        scrub,
        platformRelease: request.platformRelease,
        failure: error,
      });
      throw error;
    }
  }

  private async stageInner(
    tenantId: string,
    description: string,
    request: StageCustomizationRequest,
    scrub: ScrubState,
  ): Promise<StageCustomizationResponse> {
    const target = request.target ?? "studio";
    scrub.progress?.("lease");
    return this.withTenantRepoLease(tenantId, async (runFenced) => {
      scrub.progress?.("checkout");
      const { bare, coordination } = this.lifecyclePorts();
      scrub.progress?.("repo");
      const bareRepo = await runFenced(() => bare.call(this.ports.tenantRepo, tenantId));
      if (bareRepo.refreshMain) {
        scrub.progress?.("refresh");
        await runFenced(() => bareRepo.refreshMain!());
      }
      // Timing only: splits the create_or_resume and cleanup windows into git substeps.
      const changes = new TenantChangeRepo({
        repoDir: bareRepo.dir, identity: HARNESS_IDENTITY,
        onStep: (step, ms, detail = "") => console.info(
          `[harness] author job change_set_id=${/^[0-9a-f-]{36}$/i.test(request.changeSetId) ? request.changeSetId : "invalid"} substep=${step} ms=${ms}${detail}`),
      });
      const { observedMainSha, existingChangeSha } = await runFenced(() => ({
        observedMainSha: changes.readRef("refs/heads/main"),
        existingChangeSha: changes.readChangeRef(request.changeSetId),
      }));
      if (existingChangeSha === null && observedMainSha !== request.expectedBaseSha) {
        throw new AuthorLoopError("staging base no longer matches main", 409);
      }
      scrub.progress?.("create_or_resume");
      const change = await runFenced(() =>
        changes.createOrResume(request.changeSetId, request.expectedBaseSha));
      // Timing only: worktree_ready minus create_or_resume, less the git substeps, is the fence's database cost.
      scrub.progress?.("worktree_ready");
      const compileAttempts: BranchCompileAttempt[] = [];
      const execAttempts: BranchExecAttempt[] = [];
      try {
        const stagedSha = change.stagedSha;
        if (stagedSha !== null) {
          scrub.progress?.("resume");
          const paths = await runFenced(() => this.branchGit(change.dir, [
            "diff", "--name-only", "--no-renames", "-z", change.expectedBaseSha, stagedSha,
          ]).split("\0"));
          const stagedTarget = paths.some(path => path.startsWith("revit-tools/")) ? "revit"
            : paths.some(path => path.startsWith("archicad-tools/")) ? "archicad"
            : paths.some(path => path.startsWith("branch-tools/")) ? "branch" : "studio";
          if (stagedTarget !== target) {
            throw new AuthorLoopError(`staged ${stagedTarget} change cannot be resumed as ${target}`, 409);
          }
          const branchMetadata = target !== "studio"
            ? await runFenced(() => this.branchStageMetadata(change, target)) : undefined;
          if (target === "revit" && branchMetadata) {
            const parent = this.branchGit(change.dir, ["rev-parse", stagedSha + "^"]).trim();
            if (request.revisionBaseCommit ? (
              this.branchGit(change.dir, ["rev-parse", parent + "^"]).trim() !== change.expectedBaseSha ||
              this.branchGit(change.dir, ["rev-parse", parent + ":" + branchMetadata.package_path]) !==
              this.branchGit(change.dir, ["rev-parse", request.revisionBaseCommit + ":" + branchMetadata.package_path])
            ) : parent !== change.expectedBaseSha)
              throw new AuthorLoopError("Revit retry does not match the original revision base", 409);
          }
          if (branchMetadata && request.targetToolName !== undefined &&
            branchMetadata.package_path !== `${target}-tools/${request.targetToolName}`) {
            throw new AuthorLoopError("branch retry target does not match the staged package", 409);
          }
          if ((target === "archicad" || target === "revit") && request.toolName !== undefined &&
            branchMetadata?.package_path !== `${target}-tools/${request.toolName}`) {
            throw new AuthorLoopError(`${target} retry tool name does not match the staged package`, 409);
          }
          const catalogDigest = await runFenced(() => createHash("sha256")
            .update(target === "archicad" || target === "revit"
              ? this.branchGit(change.dir, ["show", `${request.expectedBaseSha}:${REGISTRY_FILE}`])
              : readFileSync(join(change.dir, REGISTRY_FILE)))
            .digest("hex"));
        const receipt = Object.freeze({
          contract: "leaf.customization.v1" as const,
          tenant_id: tenantId,
          change_set_id: request.changeSetId,
          state: "staged" as const,
          base_commit: request.expectedBaseSha,
          staged_commit: stagedSha,
          catalog_digest: catalogDigest,
          platform_release: request.platformRelease,
          workspace_contract_digest: request.workspaceContractDigest,
          idempotency_key: request.idempotencyKey,
          ...(branchMetadata ?? {}),
        });
          await coordination.recordStaged(receipt);
          // A RESUMED STAGE IS STILL AN INVOCATION, and it was producing zero
          // queue rows. This path returns the existing receipt without ever
          // reaching the author loop, so no capture was even ATTEMPTED -- an
          // eligible invocation that never tried, which is the direction that
          // loses the signal entirely rather than the one that duplicates it.
          // A consumer
          // retrying a stage is demand, and the operator saw none of it.
          // (kimi-adversary round 8 and sol-critic rounds 12-13 both noted the
          // resume path never re-captures; round 13 called it a defect.)
          //
          // No grant resolves on this path, so `scrub.grantResolved` is false
          // and the capture carries the withheld-prompt sentinel by the same
          // rule as every other pre-grant case. The staged commit and platform
          // release still identify what was resumed.
          this.captureUpstream({
            tenantId,
            route: "stage",
            description,
            scrub,
            commitSha: stagedSha,
            platformRelease: request.platformRelease,
          });
          return { receipt };
        }
        let definitions: unknown;
        if (target === "studio" || target === "branch") {
          try {
            definitions = await coordination.integrationDefinitions?.(tenantId, request.changeSetId);
          } catch { /* Optional metadata. Never forward transport diagnostics. */ }
        }
        if (target !== "studio") {
          const name = request.targetToolName;
          const revision = name
            ? await runFenced(() => this.prepareBranchRevision(change.dir, name, request.revisionBaseCommit, target === "revit"))
            : undefined;
          const { submission, run } = await this.authorBranchInRepo(
            tenantId, description, change.dir, request, scrub, compileAttempts, definitions, revision, execAttempts,
          );
          scrub.progress?.("commit");
          const { stagedCommit, catalogDigest, metadata } = await runFenced(() => {
            this.verifyBranchSubmission(change.dir, submission);
            const catalogDigest = createHash("sha256").update(
              this.branchGit(change.dir, ["show", `${request.expectedBaseSha}:${REGISTRY_FILE}`]),
            ).digest("hex");
            const message = `stage ${target} tool: ${submission.manifest.name}` +
              (target === "archicad" ? stagedPins(tenantId,submission) : "");
            let stagedCommit: string;
            if (target === "archicad" || target === "revit") {
              // Write the checked bytes directly to the index, bypassing clean
              // filters. Keep the commit detached until its blobs are verified.
              if (target === "revit" && revision) {
                // Remove prior index entries before adding the complete compiled file set.
                this.branchGit(change.dir, ["rm", "-r", "--cached", "--", revision.packagePath]);
              }
              for (const [path, source] of Object.entries(submission.contents)) {
                const blob = this.branchGit(change.dir, ["hash-object", "-w", "--no-filters", "--stdin"], source).trim();
                this.branchGit(change.dir, [
                  "update-index", "--add", "--cacheinfo", `100644,${blob},${submission.package_path}/${path}`,
                ]);
              }
              this.branchGit(change.dir, [
                "-c", `user.name=${HARNESS_IDENTITY.name}`, "-c", `user.email=${HARNESS_IDENTITY.email}`,
                "commit", "-m", message, `--author=${HARNESS_IDENTITY.name} <${HARNESS_IDENTITY.email}>`,
              ]);
              stagedCommit = this.branchGit(change.dir, ["rev-parse", "HEAD"]).trim();
            } else {
              stagedCommit = changes.stageCommit(change, message);
            }
            const metadata = this.branchStageMetadata({ ...change, stagedSha: stagedCommit }, target);
            if (!isDeepStrictEqual(metadata.package_files, submission.files)) {
              throw new AuthorLoopError("committed branch package file list differs from submission", 422);
            }
            for (const [path, source] of Object.entries(submission.contents)) {
              const blob = `${stagedCommit}:${submission.package_path}/${path}`;
              if (target === "archicad" || target === "revit") {
                const bytes = Buffer.from(source, "utf8");
                const expectedBlob = createHash("sha1").update(`blob ${bytes.length}\0`).update(bytes).digest("hex");
                if (this.branchGit(change.dir, ["rev-parse", blob]).trim() !== expectedBlob) {
                  throw new AuthorLoopError(`committed ${target === "revit" ? "Revit" : "Archicad"} package differs from compiled bytes`, 422);
                }
              } else if (this.branchGit(change.dir, ["show", blob]) !== source) {
                throw new AuthorLoopError("committed branch package differs from submitted bytes", 422);
              }
            }
            if (target === "archicad" || target === "revit") {
              try {
                this.branchGit(change.dir, ["update-ref", change.ref, stagedCommit, change.expectedBaseSha]);
              } catch (error) {
                const observed = changes.readRef(change.ref);
                if (observed !== change.expectedBaseSha) {
                  throw new GitRefConflictError(change.ref, change.expectedBaseSha, observed);
                }
                throw error;
              }
              change.stagedSha = stagedCommit;
            }
            return { stagedCommit, catalogDigest, metadata };
          });
          const receipt = Object.freeze({
            contract: "leaf.customization.v1" as const,
            tenant_id: tenantId,
            change_set_id: request.changeSetId,
            state: "staged" as const,
            base_commit: request.expectedBaseSha,
            staged_commit: stagedCommit,
            catalog_digest: catalogDigest,
            platform_release: request.platformRelease,
            workspace_contract_digest: request.workspaceContractDigest,
            idempotency_key: request.idempotencyKey,
            ...metadata,
          });
          const history = {
            ...(compileAttempts.length ? { compile_attempts: compileAttempts } : {}),
            ...(execAttempts.length ? { exec_attempts: execAttempts } : {}),
          };
          scrub.progress?.("record");
          await coordination.recordStaged({ ...receipt, ...history });
          this.captureUpstream({
            tenantId, route: "stage", description, scrub,
            commitSha: stagedCommit, platformRelease: request.platformRelease,
          });
          return {
            receipt, branch_package: submission.manifest,
            ...history,
            code: submission.contents["main.csx"], preview: run.preview,
            ...(run.telemetry ? { telemetry: run.telemetry } : {}),
            ...(typeof run.telemetry?.total_cost_usd === "number" ? { author_cost_usd: run.telemetry.total_cost_usd } : {}),
          };
        }
        if (request.targetToolName) {
          const target = findTool(change.dir, request.targetToolName);
          if (!target || target.provenance?.author !== "agent") {
            throw new AuthorLoopError("tool revision target is not an existing authored tool", 422);
          }
        }
        const run = await this.authorInRepo(
          tenantId, description, change.dir, scrub, request, definitions,
        );
        scrub.progress?.("commit");
        const { stagedCommit, catalogDigest } = await runFenced(() => {
          registerTool(change.dir, run.tool, {
            replaceExisting: request.targetToolName !== undefined,
          });
          const stagedCommit = changes.stageCommit(change, `stage tool: ${run.tool.name}`);
          const catalogDigest = createHash("sha256")
            .update(readFileSync(join(change.dir, REGISTRY_FILE)))
            .digest("hex");
          return { stagedCommit, catalogDigest };
        });
      const receipt = Object.freeze({
        contract: "leaf.customization.v1" as const,
        tenant_id: tenantId,
        change_set_id: request.changeSetId,
        state: "staged" as const,
        base_commit: request.expectedBaseSha,
        staged_commit: stagedCommit,
        catalog_digest: catalogDigest,
        platform_release: request.platformRelease,
        workspace_contract_digest: request.workspaceContractDigest,
        idempotency_key: request.idempotencyKey,
      });
        scrub.progress?.("record");
        await coordination.recordStaged(receipt);
        this.captureUpstream({
          tenantId,
          route: "stage",
          description,
          scrub,
          run,
          commitSha: stagedCommit,
          platformRelease: request.platformRelease,
        });
        return {
          tool: run.tool,
          code: run.code,
          preview: run.preview,
          receipt,
          ...(run.telemetry ? { telemetry: run.telemetry } : {}),
          ...(typeof run.telemetry?.total_cost_usd === "number" ? { author_cost_usd: run.telemetry.total_cost_usd } : {}),
        };
      } catch (error) {
        if (error instanceof AuthorLoopError && error.status === 422 && compileAttempts.length) {
          throw withAuthorCostUsd(new AuthorLoopError(error.message, error.status, error.diagnostics, error.reason, {
            ...error.compile, compile_attempts: compileAttempts,
          }), authorCostOf(error));
        }
        throw error;
      } finally {
        scrub.progress?.("cleanup");
        await runFenced(() => changes.cleanupWorktree(change));
      }
    });
  }

  /** Stage removal of one exact tenant registry row on a private change ref. */
  async stageRemoval(
    tenantId: string,
    request: StageRemovalRequest,
  ): Promise<StageCustomizationResponse> {
    return this.withTenantRepoLease(tenantId, async (runFenced) => {
      const { bare, coordination } = this.lifecyclePorts();
      const bareRepo = await runFenced(() => bare.call(this.ports.tenantRepo, tenantId));
      if (bareRepo.refreshMain) await runFenced(() => bareRepo.refreshMain!());
      const changes = new TenantChangeRepo({ repoDir: bareRepo.dir, identity: HARNESS_IDENTITY });
      const observedMainSha = await runFenced(() => changes.readRef("refs/heads/main"));
      if (observedMainSha !== request.expectedBaseSha) {
        throw new AuthorLoopError("removal base no longer matches main", 409);
      }
      const change = await runFenced(() =>
        changes.createOrResume(request.changeSetId, request.expectedBaseSha));
      try {
        const existingStage = change.stagedSha;
        const cadChanges = existingStage !== null ? await runFenced(() => this.branchGit(change.dir, [
          "diff", "--name-only", "--no-renames", "-z", change.expectedBaseSha, existingStage, "--", "archicad-tools/", "revit-tools/",
        ])) : "";
        if (cadChanges.length > 0) {
          throw new AuthorLoopError(cadChanges.split("\0").some(path => path.startsWith("revit-tools/"))
            ? "staged revit change cannot be resumed as a removal"
            : "staged archicad change cannot be resumed as a removal", 409);
        }
        if (existingStage === null) {
          const registryPath = join(change.dir, REGISTRY_FILE);
          const raw = readFileSync(registryPath);
          const observedDigest = createHash("sha256").update(raw).digest("hex");
          if (observedDigest !== request.expectedCatalogDigest) {
            throw new AuthorLoopError("effective catalog digest changed", 409);
          }
          const registry = JSON.parse(raw.toString("utf8")) as { tools?: unknown };
          if (!Array.isArray(registry.tools)) {
            throw new AuthorLoopError("tenant registry is malformed", 422);
          }
          const matches = registry.tools.filter((row) =>
            typeof row === "object" && row !== null
            && (row as { name?: unknown }).name === request.toolName);
          if (matches.length !== 1) {
            throw new AuthorLoopError("removal target cardinality is not one", 409);
          }
          writeFileSync(
            registryPath, removeExactToolRow(raw.toString("utf8"), request.toolName), "utf8",
          );
          await runFenced(() => changes.stageCommit(
            change, `remove tenant tool: ${request.toolName}`));
        }
        const stagedCommit = change.stagedSha;
        if (!stagedCommit) throw new AuthorLoopError("removal did not stage", 500);
        const catalogDigest = await runFenced(() => createHash("sha256")
          .update(readFileSync(join(change.dir, REGISTRY_FILE))).digest("hex"));
        const receipt = Object.freeze({
          contract: "leaf.customization.v1" as const,
          tenant_id: tenantId,
          change_set_id: request.changeSetId,
          state: "staged" as const,
          base_commit: request.expectedBaseSha,
          staged_commit: stagedCommit,
          catalog_digest: catalogDigest,
          platform_release: request.platformRelease,
          workspace_contract_digest: request.workspaceContractDigest,
          idempotency_key: request.idempotencyKey,
        });
        await coordination.recordStaged(receipt);
        return { receipt };
      } finally {
        await runFenced(() => changes.cleanupWorktree(change));
      }
    });
  }

  /**
   * Trusted publish step. Durable approval and exact-receipt matching occur at
   * the coordination port before the Wave 1 adapter rechecks its private ref
   * and CAS-updates main.
   */
  async publish(receipt: StagedCustomizationReceipt & { target?: StageCustomizationRequest["target"] }, expectedMainSha: string): Promise<{ commit: string }> {
    if (receipt.target === "archicad" || receipt.target === "revit") throw new AuthorLoopError(`${receipt.target === "revit" ? "Revit" : "Archicad"} packages cannot be published`, 422);
    return this.withTenantRepoLease(receipt.tenant_id, async (runFenced) => {
      const { bare, coordination } = this.lifecyclePorts();
      const bareRepo = await runFenced(() => bare.call(this.ports.tenantRepo, receipt.tenant_id));
      const changes = new TenantChangeRepo({ repoDir: bareRepo.dir, identity: HARNESS_IDENTITY });
      const ref = `refs/leaf/changes/${receipt.change_set_id.toLowerCase()}`;
      await runFenced(() => {
        const stagedCommit = changes.readChangeRef(receipt.change_set_id);
        if (stagedCommit === null || stagedCommit !== receipt.staged_commit) {
          throw new GitRefConflictError(ref, receipt.staged_commit, stagedCommit);
        }
        // The immutable commit's parents identify the staged changes even when
        // the caller omits or substitutes receipt metadata.
        const paths = this.branchGit(bareRepo.dir, [
          "diff-tree", "--root", "-m", "-r", "--no-commit-id", "--name-only", "--no-renames", "-z",
          stagedCommit, "--", "archicad-tools/", "revit-tools/",
        ]);
        if (paths.length > 0) throw new AuthorLoopError(paths.split("\0").some(path => path.startsWith("revit-tools/"))
          ? "Revit packages cannot be published" : "Archicad packages cannot be published", 422);
      });
      // A create staged on an older catalog publishes onto the catalog main moved
      // to: the app names that main as expectedMainSha, and the staged addition is
      // replayed onto it as a new commit (tool files plus its registry row by name).
      // A divergent main, a published name or a path overlap is StaleCatalogBaseError.
      const rebase = expectedMainSha !== receipt.base_commit;
      let publishCommit = receipt.staged_commit;
      if (rebase) {
        if (bareRepo.refreshMain) await runFenced(() => bareRepo.refreshMain!());
        publishCommit = await runFenced(() =>
          changes.buildRebasedAddition(receipt.base_commit, receipt.staged_commit, expectedMainSha));
      }
      await coordination.authorizePublish(receipt, expectedMainSha);
      if (bareRepo.publishAuthoritatively) {
        await runFenced(async () => {
          const observedRef = changes.readRef(ref);
          if (observedRef !== receipt.staged_commit) {
            throw new GitRefConflictError(ref, receipt.staged_commit, observedRef);
          }
          const observedMain = changes.readRef("refs/heads/main");
          if (observedMain !== expectedMainSha && observedMain !== publishCommit) {
            throw new GitRefConflictError("refs/heads/main", expectedMainSha, observedMain);
          }
          const request: AuthoritativePublishRequest & { rebasedCommit?: string } = {
            tenantId: receipt.tenant_id, receipt, expectedMainSha,
            changeRef: ref, stagedCommit: receipt.staged_commit,
            ...(rebase ? { rebasedCommit: publishCommit } : {}),
          };
          const accepted = await bareRepo.publishAuthoritatively!(request);
          if (accepted.commit !== publishCommit) {
            throw new AuthorLoopError("remote publication did not prove the staged commit", 503);
          }
        });
      }
      // A separate fence detects lease loss after remote acceptance. Retry must
      // repeat authorization and remote proof before reconciling this cache.
      return runFenced(() => {
        const observedRef = changes.readRef(ref);
        if (observedRef !== receipt.staged_commit) {
          throw new GitRefConflictError(ref, receipt.staged_commit, observedRef);
        }
        const observedMain = changes.readRef("refs/heads/main");
        if (observedMain === publishCommit) {
          return { commit: publishCommit };
        }
        if (observedMain !== expectedMainSha) {
          throw new GitRefConflictError("refs/heads/main", expectedMainSha, observedMain);
        }
        const change: TenantChangeSet = {
          id: receipt.change_set_id,
          ref,
          dir: "",
          expectedBaseSha: receipt.base_commit,
          stagedSha: receipt.staged_commit,
        };
        if (rebase) return { commit: changes.publishRebasedToMain(change, publishCommit, expectedMainSha) };
        return { commit: changes.publishToMain(change, expectedMainSha) };
      });
    });
  }

  /** one-off route: author + (optionally) test-run once, but DO NOT persist. */
  async oneOff(
    tenantId: string,
    description: string,
    options: AuthorCallOptions = {},
  ): Promise<AuthorResponse & { run: ResultEnvelope; author_cost_usd?: number }> {
    const scrub: ScrubState = {
      held: [],
      grantResolved: false,
      captured: false,
      invocationId: randomUUID(),
    };
    try {
      return await this.withTenantRepoLease(tenantId, async () => {
        const { run } = await this.author(tenantId, description, scrub, options);
        const envelope = await this.ports.broker.runTool({
          tenantId,
          tool: run.tool,
          params: {},
          dwg: "rooftop_demo",
          apsLive: false,
        });
        this.captureUpstream({
          tenantId,
          route: "one-off",
          description,
          scrub,
          run,
        });
        // A1: same additive, absent-safe telemetry threading as build().
        return {
          tool: run.tool,
          code: run.code,
          preview: run.preview,
          run: envelope,
          ...(run.telemetry ? { telemetry: run.telemetry } : {}),
          ...(typeof run.telemetry?.total_cost_usd === "number" ? { author_cost_usd: run.telemetry.total_cost_usd } : {}),
        };
      });
    } catch (error) {
      this.captureUpstream({
        tenantId,
        route: "one-off",
        description,
        scrub,
        failure: error,
      });
      throw error;
    }
  }

  /**
   * run route (design-time-ONLY invariant): dispatch a registered tool through
   * the broker. This method NEVER references the AgentRunner / Agent SDK.
   */
  async run(
    tenantId: string,
    toolName: string,
    params: Record<string, unknown> = {},
    dwg = "rooftop_demo",
    apsLive = false,
  ): Promise<ResultEnvelope> {
    return this.withTenantRepoReadLease(tenantId, async () => {
      const repo = await this.ports.tenantRepo.checkout(tenantId);
      const tool: ToolPackage | undefined = findTool(repo.dir, toolName);
      if (!tool) {
        throw new AuthorLoopError(`unknown registered tool: ${toolName}`, 404);
      }
      return this.ports.broker.runTool({ tenantId, tool, params, dwg, apsLive });
    });
  }
}
