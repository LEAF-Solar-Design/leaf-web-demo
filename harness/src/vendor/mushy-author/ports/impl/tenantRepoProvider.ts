/**
 * REAL TenantRepoProvider - checks out the tenant's mushy-codebase git repo into
 * a per-session working dir and provides commit(). Live path is operator-gated
 * (needs the project-job-schema lane's tenant->repo mapping + real remotes). It
 * COMPILES now and models the real git flow.
 *
 * The mushy codebase is the per-tenant git repo of tool files the author session
 * edits; registry.json lives at its root.
 */

import { execFileSync } from "node:child_process";
import { withFailureCategory } from "../../agent/captureGuards.js";
import { AsyncLocalStorage } from "node:async_hooks";
import { createHash, randomUUID } from "node:crypto";
import { scrubSecrets } from "./envScrub.js";
import { gitWorkerAvailable, workerCommit } from "./gitWorker.js";
import { redactTokens } from "../../redact.js";
import { cpSync, existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { isAbsolute, join, relative, resolve, sep } from "node:path";
import { Pool } from "pg";
import type { PoolClient, PoolConfig } from "pg";
import { logPgPoolErrors, withHeldPgClient } from "./pgSessionStore.js";
import { HARNESS_IDENTITY } from "../../registry/registerTool.js";
import type { ForgeRemoteAuthority } from "./forgeRemoteAuthority.js";
import type {
  HarnessIdentity,
  StagedToolSource,
  StagedToolSourceRequest,
  TenantBareRepo,
  TenantMutationFence,
  TenantRepo,
  TenantRepoProvider,
} from "../index.js";

/** Resolves a tenant to its mushy-codebase git remote/worktree. */
export interface TenantRepoLocator {
  /** Return the git URL/path to clone for this tenant. */
  repoRef(tenantId: string): Promise<string>;
}

export interface TenantRepoProviderOptions {
  locator: TenantRepoLocator;
  /** Optional canonical Forgejo truth for staged artifact publication. */
  remoteAuthority?: ForgeRemoteAuthority;
  /** Trusted configuration may retain explicitly local tenants during migration. */
  isRemoteTenant?: (tenantId: string) => boolean;
  /** Authenticated durable app pointer, never remote main or a request-supplied SHA. */
  effectiveCatalog?: (tenantId: string) => Promise<{ catalogCommit: string; catalogDigest: string }>;
  /** Base dir for per-session checkouts (default: OS temp). */
  workBase?: string;
  /** Durable base directory for canonical bare tenant repositories. */
  bareBase?: string;
  /**
   * In-place mode: treat the locator's ref as a LOCAL working directory and operate
   * on it directly (no clone into a temp dir). This is the single-node demo model
   * where the tenant's mushy-repo is checked out on the app host at a known path, so
   * a `build` commit and a later `run` read the SAME registry.json + tool files.
   * The broker (whose cwd is that dir) then resolves the authored `entry` file.
   */
  inPlace?: boolean;
  /**
   * Wave 4 auto-provision (in-place only): when set, the FIRST checkout of a tenant
   * whose repo does not yet exist materializes it from this pristine fixture dir
   * (copy + ensure the __pycache__ .gitignore + `git init` + ONE seed commit). Later
   * checkouts backfill only absent entry files declared by the tenant's registry
   * from the fixture, without replacing tenant contents. This makes a brand
   * new tenant's first authoring "just work" with no manual repo setup.
   */
  autoProvisionFrom?: string;
  /** Git identity for the seed commit (default HARNESS_IDENTITY). */
  seedIdentity?: HarnessIdentity;
  /** PostgreSQL lease authority. False keeps the legacy single-process mode. */
  lease?: PgTenantRepoLeaseCoordinator | false;
  /** Explicit live authoring mode. Defaults to LEAF_HARNESS_AUTHORING_MODE, then disabled. */
  authoringMode?: "disabled" | "singleton" | "fleet";
}

export function resolveAuthoringMode(
  env: NodeJS.ProcessEnv = process.env,
): "disabled" | "singleton" | "fleet" {
  const mode = (env.LEAF_HARNESS_AUTHORING_MODE ?? "disabled").trim().toLowerCase();
  if (mode !== "disabled" && mode !== "singleton" && mode !== "fleet") {
    throw new Error("LEAF_HARNESS_AUTHORING_MODE must be disabled, singleton, or fleet");
  }
  return mode;
}

export function assertAuthoringModeSafe(
  mode: "disabled" | "singleton" | "fleet",
): void {
  if (mode === "disabled") {
    throw withFailureCategory(
      new Error(
        "build authoring is disabled; set LEAF_HARNESS_AUTHORING_MODE=singleton explicitly",
      ),
      "unavailable",
    );
  }
  if (mode === "fleet") {
    throw withFailureCategory(
      new Error(
        "multi-task build authoring is disabled until LEAF_GRANT_STORE=vault has a real Secrets Manager backend",
      ),
      "unavailable",
    );
  }
}

export class TenantRepoLeaseHeldError extends Error {
  constructor(readonly tenantId: string) {
    super(`tenant repo lease is held: ${tenantId}`);
    this.name = "TenantRepoLeaseHeldError";
    // Another worker owns this tenant row: contention, not a user error.
    withFailureCategory(this, "unavailable");
  }
}

export class TenantRepoLeaseLostError extends Error {
  readonly code = "tenant_repo_lease_lost";
  constructor(readonly tenantId: string) {
    super(`tenant repo lease was lost: ${tenantId}`);
    this.name = "TenantRepoLeaseLostError";
    // A stale worker lost its fence: infrastructure, not a user error.
    withFailureCategory(this, "unavailable");
  }
}

interface RepoLease {
  tenantId: string;
  ownerToken: string;
  generation: string;
  lost: boolean;
  timer?: NodeJS.Timeout;
  repoDirs: Set<string>;
}

export interface PgTenantRepoLeaseCoordinatorOptions {
  pool?: Pool;
  poolConfig?: PoolConfig;
  ttlMs?: number;
  tableName?: string;
}

function quoteIdentifier(value: string): string {
  if (!/^[a-z_][a-z0-9_]*$/i.test(value)) {
    throw new Error(`invalid PostgreSQL identifier: ${JSON.stringify(value)}`);
  }
  return `"${value}"`;
}

/**
 * Fleet-wide, per-tenant authoring lease. Advisory transaction locks serialize
 * transitions. Owner token plus generation fences stale workers.
 */
export class PgTenantRepoLeaseCoordinator {
  private readonly pool: Pool;
  private readonly ownsPool: boolean;
  private readonly ttlMs: number;
  private readonly table: string;
  private readonly fenceContext = new AsyncLocalStorage<{ lease: RepoLease; active: boolean }>();

  constructor(opts: PgTenantRepoLeaseCoordinatorOptions) {
    if (!opts.pool && !opts.poolConfig) {
      throw new Error("PgTenantRepoLeaseCoordinator requires an explicit pool or poolConfig");
    }
    this.pool = opts.pool ?? new Pool(opts.poolConfig);
    logPgPoolErrors(this.pool);
    this.ownsPool = !opts.pool;
    this.ttlMs = opts.ttlMs ?? 120_000;
    if (!Number.isFinite(this.ttlMs) || this.ttlMs < 250) {
      throw new Error("tenant repo lease ttlMs must be finite and at least 250");
    }
    this.table = quoteIdentifier(opts.tableName ?? "harness_tenant_repo_leases");
  }

  async close(): Promise<void> {
    if (this.ownsPool) await this.pool.end();
  }

  private async transaction<T>(
    tenantId: string,
    fn: (client: PoolClient, assertConnected: () => void) => Promise<T>,
  ): Promise<T> {
    return withHeldPgClient(this.pool, () => new TenantRepoLeaseLostError(tenantId), async (client, assertConnected) => {
      try {
        await client.query("BEGIN");
        assertConnected();
        await client.query("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", [tenantId]);
        assertConnected();
        const result = await fn(client, assertConnected);
        assertConnected();
        await client.query("COMMIT");
        assertConnected();
        return result;
      } catch (error) {
        assertConnected();
        await client.query("ROLLBACK").catch(() => undefined);
        throw error;
      }
    });
  }

  private async acquire(tenantId: string): Promise<RepoLease> {
    const ownerToken = randomUUID();
    const row = await this.transaction(tenantId, async (client) => {
      const result = await client.query<{ owner_token: string; generation: string }>(
        `INSERT INTO ${this.table}
           (tenant_id, owner_token, generation, acquired_at, heartbeat_at, expires_at)
         VALUES ($1, $2, 1, clock_timestamp(), clock_timestamp(),
                 clock_timestamp() + ($3 * interval '1 millisecond'))
         ON CONFLICT (tenant_id) DO UPDATE
           SET owner_token = EXCLUDED.owner_token,
               generation = ${this.table}.generation + 1,
               acquired_at = clock_timestamp(),
               heartbeat_at = clock_timestamp(),
               expires_at = clock_timestamp() + ($3 * interval '1 millisecond')
         WHERE ${this.table}.expires_at <= clock_timestamp()
         RETURNING owner_token, generation::text`,
        [tenantId, ownerToken, this.ttlMs],
      );
      return result.rows[0];
    });
    if (!row) throw new TenantRepoLeaseHeldError(tenantId);
    return {
      tenantId,
      ownerToken: row.owner_token,
      generation: row.generation,
      lost: false,
      repoDirs: new Set(),
    };
  }

  private async heartbeat(lease: RepoLease): Promise<void> {
    if (lease.lost) return;
    const result = await this.pool.query(
      `UPDATE ${this.table}
          SET heartbeat_at = clock_timestamp(),
              expires_at = clock_timestamp() + ($4 * interval '1 millisecond')
        WHERE tenant_id = $1 AND owner_token = $2 AND generation = $3
          AND expires_at > clock_timestamp()`,
      [lease.tenantId, lease.ownerToken, lease.generation, this.ttlMs],
    );
    if (result.rowCount !== 1) lease.lost = true;
  }

  async runFenced<T>(lease: RepoLease, action: () => Promise<T>): Promise<T> {
    if (lease.lost) throw new TenantRepoLeaseLostError(lease.tenantId);
    try {
      // re-entrant for the same lease in one async context; never takes the tenant lock twice
      const currentFence = this.fenceContext.getStore();
      if (currentFence?.active && (currentFence.lease === lease || (
        currentFence.lease.tenantId === lease.tenantId
        && currentFence.lease.ownerToken === lease.ownerToken
        && currentFence.lease.generation === lease.generation
      ))) {
        if (currentFence.lease.lost) throw new TenantRepoLeaseLostError(lease.tenantId);
        return await action();
      }
      return await this.transaction(lease.tenantId, async (client, assertConnected) => {
        const current = await client.query(
          `SELECT 1 FROM ${this.table}
          WHERE tenant_id = $1 AND owner_token = $2 AND generation = $3
            AND expires_at > clock_timestamp()
          FOR UPDATE`,
          [lease.tenantId, lease.ownerToken, lease.generation],
        );
        if (current.rowCount !== 1) {
          lease.lost = true;
          throw new TenantRepoLeaseLostError(lease.tenantId);
        }
        assertConnected();
        const fence = { lease, active: true };
        let result: T;
        try {
          result = await this.fenceContext.run(fence, action);
        } finally {
          fence.active = false;
        }
        assertConnected();
        if (lease.lost) throw new TenantRepoLeaseLostError(lease.tenantId);
        await client.query(
          `UPDATE ${this.table}
            SET heartbeat_at = clock_timestamp(),
                expires_at = clock_timestamp() + ($4 * interval '1 millisecond')
          WHERE tenant_id = $1 AND owner_token = $2 AND generation = $3`,
          [lease.tenantId, lease.ownerToken, lease.generation, this.ttlMs],
        );
        return result;
      });
    } catch (error) {
      if (error instanceof TenantRepoLeaseLostError) lease.lost = true;
      throw error;
    }
  }

  async withLease<T>(tenantId: string, action: (lease: RepoLease) => Promise<T>): Promise<T> {
    const lease = await this.acquire(tenantId);
    lease.timer = setInterval(() => {
      void this.heartbeat(lease).catch(() => {
        lease.lost = true;
      });
    }, Math.max(100, Math.floor(this.ttlMs / 3)));
    lease.timer.unref();
    try {
      return await action(lease);
    } finally {
      clearInterval(lease.timer);
      await this.transaction(tenantId, async (client) => {
        await client.query(
          `UPDATE ${this.table}
              SET heartbeat_at = clock_timestamp(), expires_at = clock_timestamp()
            WHERE tenant_id = $1 AND owner_token = $2 AND generation = $3`,
          [tenantId, lease.ownerToken, lease.generation],
        );
      }).catch(() => undefined);
    }
  }
}

const trustedGitDirectories = new Set<string>();

/**
 * Git accepts safe.directory only from protected configuration. Tenant repos
 * can be owned by the EFS access-point UID rather than the container UID, so
 * add only the exact resolved worktree and git-dir paths to this process's
 * command-scope config. Local transport children need the separate protected
 * file below because Git removes GIT_CONFIG_COUNT before upload-pack.
 * No wildcard trust or user-global mutation is permitted.
 */
function trustSharedRepo(dir: string): void {
  const root = (existsSync(dir) ? realpathSync(dir) : resolve(dir)).replaceAll("\\", "/");
  for (const candidate of [root, join(root, ".git")].map((path) => path.replaceAll("\\", "/"))) {
    trustedGitDirectories.add(candidate);
  }
}

/** @internal Exported only so the protected-config boundary can be tested directly. */
export function tenantGitEnvironment(): NodeJS.ProcessEnv {
  const env = scrubSecrets(process.env);
  for (const key of Object.keys(env)) {
    if (key === "GIT_CONFIG" || key.startsWith("GIT_CONFIG_")) delete env[key];
  }
  const trusted = [...trustedGitDirectories].sort();
  env.GIT_CONFIG_COUNT = String(trusted.length + 1);
  env.GIT_CONFIG_KEY_0 = "safe.directory";
  env.GIT_CONFIG_VALUE_0 = "";
  for (const [index, candidate] of trusted.entries()) {
    env[`GIT_CONFIG_KEY_${index + 1}`] = "safe.directory";
    env[`GIT_CONFIG_VALUE_${index + 1}`] = candidate;
  }
  return env;
}

/** @internal Scoped file survives Git's removal of command config in transport children. */
export function withLocalGitTrust<T>(sourceRef: string, action: (env: NodeJS.ProcessEnv) => T): T {
  const source = realpathSync(sourceRef).replaceAll("\\", "/");
  const paths = [source, join(source, ".git").replaceAll("\\", "/")];
  const quote = (value: string): string => {
    if (/[\0\r]/.test(value)) throw new Error("invalid local Git trust path");
    return `"${value.replaceAll("\\", "\\\\").replaceAll('"', '\\"').replaceAll("\n", "\\n").replaceAll("\t", "\\t")}"`;
  };
  const content = `[safe]\n\tdirectory =\n${paths.map(path => `\tdirectory = ${quote(path)}\n`).join("")}`;
  const dir = mkdtempSync(join(tmpdir(), "leaf-git-trust-"));
  try {
    const path = join(dir, "config");
    writeFileSync(path, content, { encoding: "utf8", mode: 0o600, flag: "wx" });
    const env = tenantGitEnvironment();
    env.GIT_CONFIG_NOSYSTEM = "1";
    env.GIT_CONFIG_GLOBAL = path;
    return action(env);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

function git(cwd: string, args: string[], identity?: HarnessIdentity, env = tenantGitEnvironment()): string {
  const cfg = identity
    ? ["-c", `user.name=${identity.name}`, "-c", `user.email=${identity.email}`]
    : [];
  try {
    // Scrubbed env (sol-critic R5, same rule as the git worker): git and anything
    // it runs (filters, hooks) must never inherit a credential or hop secret.
    return execFileSync("git", [...cfg, ...args], { cwd, encoding: "utf8", env });
  } catch (e) {
    const err = e as { status?: number; signal?: string; code?: string; stderr?: string; stdout?: string; message: string };
    throw new Error(
      `git ${args[0]} failed: status=${err.status} signal=${err.signal} code=${err.code} :: ` +
        `stderr=${err.stderr ?? ""} stdout=${err.stdout ?? ""}`,
    );
  }
}

function gitTransport(cwd: string, args: string[], sourceRef: string): string {
  if (!existsSync(sourceRef)) return git(cwd, args);
  return withLocalGitTrust(sourceRef, env => git(cwd, args, undefined, env));
}

const STAGED_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$(?![\s\S])/i;
const STAGED_SHA = /^[0-9a-f]{40}$(?![\s\S])/i;
const STAGED_SLUG = /^[a-z0-9]+(?:-[a-z0-9]+)*$(?![\s\S])/;
const STAGED_SOURCE_BYTES = 256 * 1024;

/** Object reads must not inherit Git redirection, credentials or lazy-fetch authority. */
function stagedGit(dir: string, args: string[]): Buffer {
  const env: NodeJS.ProcessEnv = {};
  for (const key of ["PATH", "SystemRoot", "WINDIR", "TEMP", "TMP"]) {
    const value = process.env[key];
    if (value !== undefined) env[key] = value;
  }
  Object.assign(env, {
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_CONFIG_GLOBAL: process.platform === "win32" ? "NUL" : "/dev/null",
    GIT_NO_REPLACE_OBJECTS: "1",
    GIT_NO_LAZY_FETCH: "1",
    GIT_OPTIONAL_LOCKS: "0",
    GIT_TERMINAL_PROMPT: "0",
  });
  try {
    return execFileSync("git", [
      "-c", "safe.directory=", "-c", `safe.directory=${dir.replaceAll("\\", "/")}`,
      "-c", `core.hooksPath=${process.platform === "win32" ? "NUL" : "/dev/null"}`,
      "-c", "core.fsmonitor=false", "-c", "protocol.allow=never",
      `--git-dir=${dir}`, ...args,
    ], { cwd: dir, env, maxBuffer: STAGED_SOURCE_BYTES + 1024, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
  } catch {
    throw new Error("staged tool Git read failed");
  }
}

class GitTenantRepo implements TenantRepo {
  constructor(
    readonly dir: string,
    private readonly fence?: <T>(action: () => Promise<T>) => Promise<T>,
  ) {}

  async commit(message: string, identity: HarnessIdentity): Promise<{ commit: string }> {
    if (this.fence) {
      return this.fence(() => this.commitUnfenced(message, identity));
    }
    return this.commitUnfenced(message, identity);
  }

  /** Keep the registry mutation and its Git commit in one fenced transaction. */
  async mutateAndCommit(
    mutation: () => void,
    message: string,
    identity: HarnessIdentity,
  ): Promise<{ commit: string }> {
    const action = async () => {
      mutation();
      return this.commitUnfenced(message, identity);
    };
    return this.fence ? this.fence(action) : action();
  }

  private async commitUnfenced(
    message: string,
    identity: HarnessIdentity,
  ): Promise<{ commit: string }> {
    // Preferred path: the boot-time git worker (clean spawn context, immune to the
    // 0xC0000142 spawn failures this process suffers after hosting an SDK tree).
    if (gitWorkerAvailable()) {
      const r = await workerCommit({
        dir: this.dir, message, name: identity.name, email: identity.email,
      });
      if (r.ok && r.commit) return { commit: r.commit };
      console.error('[harness] git worker commit failed, falling back in-process:',
        redactTokens(String(r.error ?? "")));
      // fall through to the in-process retry path on worker failure
    }
    // Windows spawn-pressure: the Agent SDK turn spawns a large `claude` process
    // tree; spawning `git.exe` immediately after can fail with 0xC0000142
    // (STATUS_DLL_INIT_FAILED) until that tree fully releases desktop-heap/handles.
    // Let it settle, then retry with generous exponential backoff (~30s worst case).
    // The whole sequence (add, commit, rev-parse) is covered by the retry, not just
    // `add`: the same spawn pressure that hits `add` can just as easily land on the
    // very next spawn a beat later. `add -A` is idempotent so it is safe to re-run
    // on retry; `commit` is NOT (a second commit attempt on an already-committed,
    // now-clean tree fails with "nothing to commit"), so once commit has actually
    // succeeded a retry only re-attempts the trailing `rev-parse`.
    await new Promise((r) => setTimeout(r, 800));
    let lastErr: unknown;
    let committed = false;
    for (let attempt = 0; attempt < 8; attempt++) {
      try {
        if (!committed) {
          git(this.dir, ["add", "-A"], identity);
          git(
            this.dir,
            ["commit", "-m", message, `--author=${identity.name} <${identity.email}>`],
            identity,
          );
          committed = true;
        }
        return { commit: git(this.dir, ["rev-parse", "HEAD"]).trim() };
      } catch (e) {
        lastErr = e;
        await new Promise((r) => setTimeout(r, Math.min(4000, 500 * 2 ** attempt)));
      }
    }
    throw lastErr;
  }
}

const GITIGNORE_PYCACHE = "__pycache__/\n*.pyc\n";

/** True iff `dir` already looks like a provisioned tenant repo (has registry.json). */
function repoExists(dir: string): boolean {
  return existsSync(join(dir, "registry.json"));
}

function repoHasMain(dir: string): boolean {
  if (!existsSync(join(dir, ".git"))) return false;
  try {
    return /^[0-9a-f]{40}$/i.test(
      git(dir, ["rev-parse", "--verify", "refs/heads/main"]).trim(),
    );
  } catch {
    return false;
  }
}

function repoHead(dir: string): string | null {
  if (!existsSync(join(dir, ".git"))) return null;
  try {
    const head = git(dir, ["rev-parse", "--verify", "HEAD"]).trim();
    return /^[0-9a-f]{40}$/i.test(head) ? head : null;
  } catch {
    return null;
  }
}

function bareRepoHasMain(dir: string): boolean {
  try {
    return /^[0-9a-f]{40}$/i.test(
      git(dir, ["rev-parse", "--verify", "refs/heads/main"]).trim(),
    );
  } catch {
    return false;
  }
}

/**
 * Bind one existing durable bare repo to its canonical tenant worktree.
 *
 * The app's older bootstrap path could leave `HEAD` in the shared bare
 * directory without configuring `origin`. Treating `HEAD` alone as a complete
 * clone made the first harness repair fail at `git fetch origin`. Adding the
 * missing origin preserves every private change ref already present. An
 * existing different origin is refused rather than silently rewritten.
 */
function ensureBareOrigin(dir: string, sourceRef: string): void {
  const readRemotes = () => git(dir, ["remote"])
      .split(/\r?\n/)
      .map((remote) => remote.trim())
      .filter(Boolean);
  const remotes = readRemotes();
  if (!remotes.includes("origin")) {
    try {
      git(dir, ["remote", "add", "origin", sourceRef]);
    } catch {
      // A concurrent first request may have added the same remote while Git
      // held config.lock. Re-read below and accept only the canonical value.
    }
  }
  const origin = git(dir, ["remote", "get-url", "origin"]).trim();
  const canonical = (value: string) => {
    const absolute = resolve(dir, value);
    return existsSync(absolute) ? realpathSync(absolute) : absolute;
  };
  if (canonical(origin) !== canonical(sourceRef)) {
    throw new Error("existing bare origin does not match the canonical tenant repository");
  }
}

function resetWorkingTree(dir: string): void {
  git(dir, ["reset", "--hard", "HEAD"]);
  git(dir, ["clean", "-fd"]);
}

/** Local object/worktree operations only: no transport or ambient credentials. */
function catalogGit(dir: string, args: string[]): Buffer {
  const env: NodeJS.ProcessEnv = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (/^(PATH|SYSTEMROOT|WINDIR|TEMP|TMP)$/i.test(key)) env[key] = value;
  }
  Object.assign(env, {
    GIT_CONFIG_NOSYSTEM: "1", GIT_CONFIG_GLOBAL: process.platform === "win32" ? "NUL" : "/dev/null",
    GIT_TERMINAL_PROMPT: "0", GIT_ALLOW_PROTOCOL: "", GIT_NO_REPLACE_OBJECTS: "1",
  });
  try {
    return execFileSync("git", ["-c", "safe.directory=", "-c", `safe.directory=${realpathSync(dir).replaceAll("\\", "/")}`,
      "-c", "core.hooksPath=" + (process.platform === "win32" ? "NUL" : "/dev/null"),
      "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false", ...args],
      { cwd: dir, env, timeout: 30_000, maxBuffer: 16 * 1024 * 1024, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
  } catch {
    throw new Error("effective catalog local Git verification failed");
  }
}

export class TenantRepoProviderImpl implements TenantRepoProvider {
  private readonly bareRepos = new Map<string, TenantBareRepo & { sourceRef?: string }>();
  private readonly lease?: PgTenantRepoLeaseCoordinator;
  private readonly leaseContext = new AsyncLocalStorage<RepoLease>();
  private readonly catalogWorktrees = new WeakMap<RepoLease, Map<string, { bare: string; parent: string }>>();
  private readonly authoringMode: "disabled" | "singleton" | "fleet";

  constructor(private readonly opts: TenantRepoProviderOptions) {
    this.authoringMode = opts.authoringMode ?? resolveAuthoringMode();
    if (opts.lease === false) return;
    if (opts.lease) {
      this.lease = opts.lease;
      return;
    }
    if (
      (process.env.LEAF_HARNESS_SESSION_STORE ?? "file").trim().toLowerCase() ===
      "postgres"
    ) {
      const connectionString = (
        process.env.LEAF_HARNESS_DATABASE_URL ??
        process.env.DATABASE_URL ??
        ""
      ).trim();
      if (!connectionString) {
        throw new Error(
          "PostgreSQL harness mode requires LEAF_HARNESS_DATABASE_URL or DATABASE_URL for tenant repo leases",
        );
      }
      this.lease = new PgTenantRepoLeaseCoordinator({
        poolConfig: {
          connectionString,
          max: 5,
          application_name: "leaf-platform-harness-repo-lease",
        },
      });
    }
  }

  /** Hold one tenant lease across checkout, Agent SDK edits, registry update, and commit. */
  async withTenantLease<T>(
    tenantId: string,
    action: (runFenced: TenantMutationFence) => Promise<T>,
  ): Promise<T> {
    assertAuthoringModeSafe(this.authoringMode);
    if (!this.lease) {
      throw withFailureCategory(
        new Error("PostgreSQL tenant repository writer lease is required"),
        "unavailable",
      );
    }
    return this.lease.withLease(tenantId, (lease) =>
      this.leaseContext.run(lease, async () => {
        const runFenced = <R>(operation: () => R | Promise<R>) =>
          this.lease!.runFenced(lease, async () => operation());
        let primaryError: unknown;
        try {
          return await action(runFenced);
        } catch (error) {
          primaryError = error;
          throw error;
        } finally {
          const cleanupErrors: unknown[] = [];
          try { await this.cleanupCatalogWorktrees(lease); }
          catch (error) { cleanupErrors.push(error); }
          for (const dir of lease.repoDirs) {
            try {
              await this.lease!.runFenced(lease, async () => resetWorkingTree(dir));
            } catch (error) {
              cleanupErrors.push(error);
            }
          }
          if (cleanupErrors.length > 0) {
            const cleanupError = cleanupErrors.length === 1
              ? cleanupErrors[0]
              : new AggregateError(cleanupErrors, "tenant repository teardown failed");
            if (primaryError === undefined) throw cleanupError;
            if (primaryError instanceof Error && primaryError.cause === undefined) {
              primaryError.cause = cleanupError;
            }
          }
        }
      }),
    );
  }

  /** Read a committed snapshot while excluding authoring for this tenant. */
  async withTenantReadLease<T>(tenantId: string, action: () => Promise<T>): Promise<T> {
    if (!this.lease) {
      if (this.authoringMode === "disabled") return action();
      throw withFailureCategory(
        new Error("PostgreSQL tenant repository read lease is required while authoring is enabled"),
        "unavailable",
      );
    }
    return this.lease.withLease(tenantId, (lease) =>
      this.leaseContext.run(lease, async () => {
        try { return await action(); }
        finally { await this.cleanupCatalogWorktrees(lease); }
      }),
    );
  }

  private async cleanupCatalogWorktrees(lease: RepoLease): Promise<void> {
    const owned = this.catalogWorktrees.get(lease);
    if (!owned) return;
    for (const [dir, { bare, parent }] of owned) {
      await this.lease!.runFenced(lease, async () => {
        if (existsSync(join(dir, ".git"))) {
          catalogGit(bare, ["worktree", "remove", "--force", dir]);
        }
        // parent is an exclusive mkdtemp directory, never the accepted app tree.
        rmSync(parent, { recursive: true, force: true });
        owned.delete(dir);
      });
    }
    this.catalogWorktrees.delete(lease);
  }

  async readStagedToolSource(tenantId: string, request: StagedToolSourceRequest): Promise<StagedToolSource> {
    const { changeSetId, stagedCommit, slug } = request ?? {};
    if (typeof tenantId !== "string" || !STAGED_UUID.test(tenantId)
      || typeof changeSetId !== "string" || !STAGED_UUID.test(changeSetId)
      || typeof stagedCommit !== "string" || !STAGED_SHA.test(stagedCommit)
      || typeof slug !== "string" || !STAGED_SLUG.test(slug)) {
      throw new Error("staged tool source requires tenant/change UUIDs, a full commit SHA and a safe tool slug");
    }
    const inherited = this.leaseContext.getStore();
    if (inherited && (inherited.tenantId !== tenantId || inherited.lost)) {
      throw new TenantRepoLeaseLostError(tenantId);
    }
    return this.withTenantReadLease(tenantId, async () => {
      const checkLease = () => {
        const lease = this.leaseContext.getStore();
        if ((this.lease && !lease) || (lease && (lease.tenantId !== tenantId || lease.lost))) {
          throw new TenantRepoLeaseLostError(tenantId);
        }
      };
      checkLease();
      // Deliberately do not call bare(): it can provision, bind an origin or fetch.
      if (!this.opts.bareBase || (this.opts.remoteAuthority && (this.opts.isRemoteTenant?.(tenantId) ?? true))) {
        throw new Error("staged tool source requires an existing local durable bare repository");
      }
      const sourceRef = await this.opts.locator.repoRef(tenantId);
      checkLease();
      if (!isAbsolute(sourceRef) || /^[/\\]{2}/.test(sourceRef)) {
        throw new Error("staged tool source requires a canonical local tenant origin");
      }
      const source = realpathSync(sourceRef);
      const base = realpathSync(this.opts.bareBase);
      const expectedDir = join(base, `${tenantId}.git`);
      const dir = realpathSync(expectedDir);
      if (dir !== expectedDir) throw new Error("staged tool bare repository must not alias another path");
      const read = (args: string[]) => stagedGit(dir, args).toString("utf8");
      if (read(["rev-parse", "--is-bare-repository"]) !== "true\n"
        || realpathSync(resolve(dir, read(["rev-parse", "--git-common-dir"]).trim())) !== dir) {
        throw new Error("staged tool source requires a bare tenant repository");
      }
      const origins = read(["config", "--local", "--includes", "--null", "--get-all", "remote.origin.url"]).split("\0");
      const origin = origins[0]!;
      if (origins.length !== 2 || origins[1] !== "" || !origin || /^[/\\]{2}/.test(origin)
        || (!isAbsolute(origin) && /[:\\]/.test(origin))
        || realpathSync(resolve(dir, origin)) !== source) {
        throw new Error("existing bare origin does not match the canonical local tenant repository");
      }
      // Refuse partial clones even on Git versions that predate GIT_NO_LAZY_FETCH.
      const config = read(["config", "--local", "--includes", "--name-only", "--null", "--list"]).split("\0");
      if (config.some(entry => /^(?:extensions\.partialclone|remote\..*\.promisor)(?:\n|$)/i.test(entry))) {
        throw new Error("staged tool source cannot read a promisor repository");
      }
      const commit = stagedCommit.toLowerCase();
      const ref = `refs/leaf/changes/${changeSetId.toLowerCase()}`;
      if (read(["for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)", ref]) !== `${ref}\t${commit}\t\n`
        || read(["cat-file", "-t", commit]) !== "commit\n") {
        throw new Error("staged change ref does not name the requested commit");
      }
      const path = `tools/${slug}/tool.py`;
      const entry = read(["ls-tree", "-z", "--full-tree", commit, "--", path]);
      const match = /^(?:100644|100755) blob ([0-9a-f]{40})\t([^\0]+)\0$(?![\s\S])/.exec(entry);
      if (!match || match[2] !== path) throw new Error("staged tool.py must be a regular Git blob");
      const blob = match[1]!;
      const rawSize = read(["cat-file", "-s", blob]);
      const size = Number(rawSize);
      if (!/^[0-9]+\n$(?![\s\S])/.test(rawSize) || !Number.isSafeInteger(size) || size > STAGED_SOURCE_BYTES) {
        throw new Error("staged tool source exceeds the 256KiB bound");
      }
      const bytes = stagedGit(dir, ["cat-file", "blob", blob]);
      if (bytes.length !== size) throw new Error("staged tool blob size changed");
      checkLease();
      return { bytes, commit, blob, sha256: createHash("sha256").update(bytes).digest("hex") };
    });
  }

  /**
   * Materialize a brand-new tenant repo, or finish a prior interrupted provision.
   * A failed Git command can leave registry.json and an empty .git directory on EFS,
   * so registry.json alone is not proof that refs/heads/main exists.
   */
  private provision(dir: string): void {
    const fixture = this.opts.autoProvisionFrom!;
    const identity = this.opts.seedIdentity ?? HARNESS_IDENTITY;
    mkdirSync(dir, { recursive: true });
    trustSharedRepo(dir);
    if (repoHasMain(dir)) return;

    const existingHead = repoHead(dir);
    if (existingHead) {
      git(dir, ["update-ref", "refs/heads/main", existingHead], identity);
      git(dir, ["symbolic-ref", "HEAD", "refs/heads/main"], identity);
      return;
    }

    if (!repoExists(dir)) {
      cpSync(fixture, dir, { recursive: true });
    }
    // ensure the __pycache__ .gitignore exists (keeps the tenant mushy repo pyc-free,
    // matching the broker's sys.dont_write_bytecode discipline).
    const gitignore = join(dir, ".gitignore");
    const current = existsSync(gitignore) ? readFileSync(gitignore, "utf8") : "";
    if (!current.split(/\r?\n/).some((l) => l.trim() === "__pycache__/")) {
      writeFileSync(gitignore, current + (current && !current.endsWith("\n") ? "\n" : "") + GITIGNORE_PYCACHE, "utf8");
    }
    if (!existsSync(join(dir, ".git"))) {
      git(dir, ["init", "-q", "-b", "main"], identity);
      // Disable the end-of-line conversion driven SOLELY by `core.autocrlf`,
      // for repositories this provider creates. On a host with
      // core.autocrlf=true that conversion rewrites content on the way into
      // the index, so a source receipt taken from the WORKTREE can attest
      // bytes the commit does not contain (reproduced: 14 bytes became 12,
      // different sha256).
      //
      // `core.eol=lf` selects the WORKTREE form for files already attributed
      // as text; it does not disable check-in normalization. Neither setting
      // touches a `text` or `text=auto` attribute, from the repository or a
      // global attributes file, and neither touches a custom clean filter.
      //
      // WHAT THIS DOES NOT DO, stated because an earlier version of this
      // comment claimed all three and none were true:
      //   - it does NOT make storage verbatim. Attribute-driven EOL
      //     normalization (`text` / `text=auto`, from the repository or a
      //     global attributes file) and custom clean filters both survive it;
      //   - it does NOT make the receipt true, only more often true;
      //   - there is NO remaining verifier that rejects such a transformation.
      //     The pre-stage guard that would have was REMOVED, because checking
      //     before `git add -A` runs the filter a second, separate time and
      //     cannot prove what staging will store.
      //
      // The real fix -- stage once, verify the resulting INDEX blobs against
      // the receipt, commit in the same fenced operation -- needs the receipt
      // at commit time and is filed as its own change. See the disclosure at
      // the verification site in authorLoop.ts.
      git(dir, ["config", "core.autocrlf", "false"], identity);
      git(dir, ["config", "core.eol", "lf"], identity);
    } else {
      git(dir, ["symbolic-ref", "HEAD", "refs/heads/main"], identity);
    }
    git(dir, ["add", "-A"], identity);
    git(
      dir,
      ["commit", "-q", "-m", "seed: provision tenant repo", `--author=${identity.name} <${identity.email}>`],
      identity,
    );
  }

  /** Add only absent registry-declared fixture entries; callers exclude Forge tenants. */
  private async backfillFixture(tenantId: string, dir: string, inPlace = false): Promise<void> {
    if (!this.opts.autoProvisionFrom || !existsSync(dir)) return;
    try {
      const action = async () => {
        if (inPlace && !existsSync(join(dir, ".git"))) return;
        let main: string;
        try {
          main = execFileSync("git", ["rev-parse", "--verify", "--quiet", "refs/heads/main"], {
            cwd: dir, env: tenantGitEnvironment(), encoding: "utf8", stdio: ["ignore", "pipe", "pipe"],
          }).trim();
        } catch (error) {
          // An unborn main has nothing to backfill.
          if ((error as { status?: number }).status === 1) return;
          throw error;
        }
        const entries = new Map(git(dir, ["ls-tree", "-r", "-t", "-z", main])
          .split("\0").filter(Boolean).map(entry => {
            const tab = entry.indexOf("\t");
            return [entry.slice(tab + 1), entry.slice(0, tab).split(" ")[1]] as const;
          }));
        const registry = JSON.parse(git(dir, ["show", `${main}:registry.json`])) as { tools?: unknown } | null;
        if (!registry || !Array.isArray(registry.tools)) {
          throw new Error("fixture backfill requires a tenant registry tools array");
        }
        const fixture = realpathSync(this.opts.autoProvisionFrom!);
        const missing: { path: string; source: string; mode: string }[] = [];
        const paths = new Set<string>();
        for (const row of registry.tools) {
          const path = row && typeof row === "object" ? (row as { entry?: unknown }).entry : undefined;
          if (typeof path !== "string" || !path || isAbsolute(path) || /^[A-Za-z]:/.test(path)
            || path.includes("\\") || path.includes("\0")
            || path.split("/").some(part => part === ".." || part === ".git" || part === "." || !part)
            || entries.has(path) || paths.has(path)) continue;
          paths.add(path);
          // A tenant blob or symlink ancestor must never be replaced by a tree.
          const parts = path.split("/");
          if (parts.some((_, index) => {
            const ancestor = parts.slice(0, index).join("/");
            return entries.has(ancestor) && entries.get(ancestor) !== "tree";
          })) continue;
          const file = join(fixture, path);
          let stat;
          try { stat = lstatSync(file); }
          catch (error) {
            if ((error as NodeJS.ErrnoException).code === "ENOENT") continue;
            throw error;
          }
          if (!stat.isFile()) continue;
          const contained = relative(fixture, realpathSync(file));
          if (isAbsolute(contained) || contained === ".." || contained.startsWith(`..${sep}`)) continue;
          missing.push({ path, source: file, mode: stat.mode & 0o111 ? "100755" : "100644" });
        }
        if (!missing.length) return;
        // A two-tree read-tree below preserves edits to unchanged tenant paths.
        // Never move a checkout that is currently authoring on another branch.
        if (inPlace && git(dir, ["symbolic-ref", "HEAD"]).trim() !== "refs/heads/main") {
          throw new Error("fixture backfill requires a main checkout");
        }
        // Git may overwrite ignored files during read-tree -u. Refuse those too,
        // including symlink ancestors, rather than replace tenant-authored bytes.
        if (inPlace) {
          for (const file of missing) {
            const parts = file.path.split("/");
            let candidate = dir;
            for (const [index, part] of parts.entries()) {
              candidate = join(candidate, part);
              let stat;
              try { stat = lstatSync(candidate); }
              catch (error) {
                if ((error as NodeJS.ErrnoException).code === "ENOENT") break;
                throw error;
              }
              if (index === parts.length - 1 || !stat.isDirectory()) {
                throw new Error("fixture backfill path already exists in checkout");
              }
            }
          }
        }
        const temporary = mkdtempSync(join(tmpdir(), "leaf-fixture-backfill-"));
        try {
          const identity = HARNESS_IDENTITY;
          const env = { ...tenantGitEnvironment(), GIT_INDEX_FILE: join(temporary, "index"),
            GIT_AUTHOR_NAME: identity.name, GIT_AUTHOR_EMAIL: identity.email,
            GIT_COMMITTER_NAME: identity.name, GIT_COMMITTER_EMAIL: identity.email };
          const run = (args: string[], input?: Buffer | string) => execFileSync("git", args, {
            cwd: dir, env, input, encoding: "utf8", stdio: ["pipe", "pipe", "pipe"],
          }).trim();
          run(["read-tree", main]);
          for (const file of missing) {
            const blob = run(["hash-object", "-w", "--stdin"], readFileSync(file.source));
            run(["update-index", "--add", "--cacheinfo", file.mode, blob, file.path]);
          }
          const tree = run(["write-tree"]);
          const commit = run(["-c", `user.name=${identity.name}`, "-c", `user.email=${identity.email}`,
            "commit-tree", tree, "-p", main],
          "fixture backfill: add missing tenant fixture files\n\nCatalog pins continue to read their pinned snapshot; this does not advance them.\n");
          if (inPlace) git(dir, ["read-tree", "-m", "-u", main, commit]);
          git(dir, ["update-ref", "refs/heads/main", commit, main]);
        } finally {
          rmSync(temporary, { recursive: true, force: true });
        }
      };
      const lease = this.leaseContext.getStore();
      if (this.lease) {
        if (!lease || lease.tenantId !== tenantId || lease.lost) throw new TenantRepoLeaseLostError(tenantId);
        await this.lease.runFenced(lease, action);
      } else {
        await action();
      }
    } catch (error) {
      console.error("[harness] tenant fixture backfill failed:", tenantId,
        redactTokens(error instanceof Error ? error.message : String(error)));
    }
  }

  async checkout(tenantId: string): Promise<TenantRepo> {
    if (!/^[A-Za-z0-9._-]+$/.test(tenantId)) {
      throw new Error("tenantId must be a single safe path component");
    }
    if (this.opts.remoteAuthority && (this.opts.isRemoteTenant?.(tenantId) ?? true)) {
      if (!this.opts.effectiveCatalog || !this.opts.bareBase) {
        throw new Error("Forge checkout requires a durable effective catalog resolver and shared bareBase");
      }
      const lease = this.leaseContext.getStore();
      if (!this.lease || !lease || lease.tenantId !== tenantId || lease.lost) {
        throw new TenantRepoLeaseLostError(tenantId);
      }
      if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(tenantId)) {
        throw new Error("effective catalog tenant refused");
      }
      const sourceRef = await this.opts.locator.repoRef(tenantId);
      await this.opts.remoteAuthority.canonicalRemote(tenantId, sourceRef);
      let pin: { catalogCommit: string; catalogDigest: string };
      try { pin = await this.opts.effectiveCatalog(tenantId); }
      catch { throw new Error("effective catalog unavailable"); }
      if (!pin || !/^[0-9a-f]{40}$/.test(pin.catalogCommit)
        || !/^[0-9a-f]{64}$/.test(pin.catalogDigest)) {
        throw new Error("effective catalog pin refused");
      }
      return this.lease.runFenced(lease, async () => {
        // Do not call bare(): initialization/refresh could fetch or select HEAD.
        const bare = join(realpathSync(this.opts.bareBase!), `${tenantId}.git`);
        if (!existsSync(bare) || realpathSync(bare) !== bare) {
          throw new Error("effective catalog tenant bare repository unavailable");
        }
        const local = (args: string[]) => catalogGit(bare, args);
        if (local(["rev-parse", "--is-bare-repository"]).toString().trim() !== "true"
          || local(["config", "--local", "--no-includes", "--get-all", "remote.origin.url"]).toString().trim() !== sourceRef
          || local(["cat-file", "-t", pin.catalogCommit]).toString().trim() !== "commit") {
          throw new Error("effective catalog bare binding refused");
        }
        const registry = local(["cat-file", "blob", `${pin.catalogCommit}:registry.json`]);
        if (createHash("sha256").update(registry).digest("hex") !== pin.catalogDigest) {
          throw new Error("effective catalog registry digest mismatch");
        }
        const base = this.opts.workBase ?? tmpdir();
        mkdirSync(base, { recursive: true });
        const parent = mkdtempSync(join(base, `leaf-effective-${tenantId}-`));
        const dir = join(parent, "checkout");
        const owned = this.catalogWorktrees.get(lease) ?? new Map<string, { bare: string; parent: string }>();
        this.catalogWorktrees.set(lease, owned);
        owned.set(dir, { bare, parent }); // Retain cleanup ownership on partial add.
        local(["worktree", "add", "--detach", dir, pin.catalogCommit]);
        if (catalogGit(dir, ["rev-parse", "HEAD"]).toString().trim() !== pin.catalogCommit
          || createHash("sha256").update(readFileSync(join(dir, "registry.json"))).digest("hex") !== pin.catalogDigest) {
          throw new Error("effective catalog worktree verification failed");
        }
        trustSharedRepo(dir);
        return new GitTenantRepo(dir, <T>(action: () => Promise<T>) => this.lease!.runFenced(lease, action));
      });
    }
    const lease = this.leaseContext.getStore();
    if (lease && lease.tenantId !== tenantId) {
      throw new TenantRepoLeaseLostError(tenantId);
    }
    const ref = await this.opts.locator.repoRef(tenantId);
    if (this.opts.inPlace) {
      // This also covers a partially provisioned repo left by a prior task.
      trustSharedRepo(ref);
      // ref IS the local working dir; operate on it directly (no temp clone).
      // Wave 4: auto-provision a brand-new tenant's repo from the fixture on first use.
      if (this.opts.autoProvisionFrom && !repoExists(ref)) {
        if (this.lease && lease) {
          await this.lease.runFenced(lease, async () => this.provision(ref));
        } else if (this.lease) {
          throw new TenantRepoLeaseLostError(tenantId);
        } else {
          this.provision(ref);
        }
      }
      if (this.lease && lease) {
        await this.lease.runFenced(lease, async () => resetWorkingTree(ref));
        lease.repoDirs.add(ref);
      }
      await this.backfillFixture(tenantId, ref, true);
      const fence =
        this.lease && lease
          ? <T>(action: () => Promise<T>) => this.lease!.runFenced(lease, action)
          : this.lease
            ? async <T>(_action: () => Promise<T>): Promise<T> => {
                throw new TenantRepoLeaseLostError(tenantId);
              }
          : undefined;
      return new GitTenantRepo(ref, fence);
    }
    const base = this.opts.workBase ?? tmpdir();
    const dir = mkdtempSync(join(base, `mushy-${tenantId}-`));
    trustSharedRepo(dir);
    if (existsSync(ref)) trustSharedRepo(ref);
    gitTransport(dir, ["clone", "--no-local", "--depth", "1", ref, "."], ref);
    if (this.lease && lease) lease.repoDirs.add(dir);
    const fence =
      this.lease && lease
        ? <T>(action: () => Promise<T>) => this.lease!.runFenced(lease, action)
        : this.lease
          ? async <T>(_action: () => Promise<T>): Promise<T> => {
              throw new TenantRepoLeaseLostError(tenantId);
            }
          : undefined;
    return new GitTenantRepo(dir, fence);
  }

  /**
   * The customization lifecycle always works through a fresh bare clone. It
   * never reuses a live checkout, which prevents a stale worktree from becoming
   * the source of a staged change or publish.
   */
  async bare(tenantId: string): Promise<TenantBareRepo> {
    if (this.opts.remoteAuthority && (this.opts.isRemoteTenant?.(tenantId) ?? true)) {
      const authority = this.opts.remoteAuthority;
      const lease = this.leaseContext.getStore();
      if (!this.lease || !lease || lease.tenantId !== tenantId || lease.lost) {
        throw new TenantRepoLeaseLostError(tenantId);
      }
      const sourceRef = await this.opts.locator.repoRef(tenantId);
      await authority.canonicalRemote(tenantId, sourceRef);
      const existing = this.bareRepos.get(tenantId);
      if (existing) {
        if (existing.sourceRef !== sourceRef) {
          throw new Error("canonical Forge tenant origin changed");
        }
        return existing;
      }
      const base = this.opts.bareBase ?? this.opts.workBase ?? tmpdir();
      mkdirSync(base, { recursive: true });
      const dir = this.opts.bareBase
        ? join(base, `${tenantId}.git`)
        : mkdtempSync(join(base, `mushy-bare-${tenantId}-`));
      trustSharedRepo(dir);
      if (!existsSync(join(dir, "HEAD"))) {
        await authority.initialize(tenantId, dir, sourceRef);
      }
      const bound = authority.bind(tenantId, dir, sourceRef);
      const requireLease = () => {
        const current = this.leaseContext.getStore();
        if (!current || current.tenantId !== tenantId || current.lost) {
          throw new TenantRepoLeaseLostError(tenantId);
        }
      };
      const repo: TenantBareRepo & { sourceRef: string } = {
        dir, sourceRef,
        publishAuthoritatively: async (request) => {
          requireLease();
          return bound.publishAuthoritatively!(request);
        },
        refreshMain: async () => {
          requireLease();
          await bound.refreshMain!();
        },
      };
      this.bareRepos.set(tenantId, repo);
      return repo;
    }
    const ref = await this.opts.locator.repoRef(tenantId);
    if (existsSync(ref)) trustSharedRepo(ref);
    // Refuse a stale or cross-tenant durable origin before auto-provisioning can
    // mutate the working repository. A missing origin is safe to bind now; the
    // fetch happens only after provisioning creates the source main branch.
    const durableBare = this.opts.bareBase && /^[A-Za-z0-9._-]+$/.test(tenantId)
      ? join(this.opts.bareBase, `${tenantId}.git`)
      : undefined;
    if (durableBare && existsSync(join(durableBare, "HEAD"))) {
      trustSharedRepo(durableBare);
      ensureBareOrigin(durableBare, ref);
    }
    if (this.opts.inPlace && this.opts.autoProvisionFrom && !repoHasMain(ref)) {
      this.provision(ref);
    }
    const existing = this.bareRepos.get(tenantId);
    if (existing) {
      // Once main exists, the durable bare repository is the lifecycle
      // authority. A force-fetch from the seed worktree here would rewind a
      // previously published main on the next stage request.
      trustSharedRepo(existing.dir);
      if (existing.sourceRef && existsSync(existing.sourceRef)) trustSharedRepo(existing.sourceRef);
      if (existing.sourceRef) ensureBareOrigin(existing.dir, existing.sourceRef);
      if (existsSync(ref)) await this.backfillFixture(tenantId, existing.dir);
      return existing;
    }
    if (!/^[A-Za-z0-9._-]+$/.test(tenantId)) {
      throw new Error("tenantId must be a single safe path component");
    }
    let dir: string;
    if (this.opts.bareBase) {
      mkdirSync(this.opts.bareBase, { recursive: true });
      dir = join(this.opts.bareBase, `${tenantId}.git`);
      trustSharedRepo(dir);
      const alreadyExists = existsSync(join(dir, "HEAD"));
      if (!alreadyExists) {
        gitTransport(this.opts.bareBase, ["clone", "--no-local", "--bare", ref, dir], ref);
      } else {
        ensureBareOrigin(dir, ref);
        // Fetch the source only to bootstrap a missing main. After that,
        // publishToMain owns the canonical branch and private refs remain local.
        if (!bareRepoHasMain(dir)) {
          gitTransport(dir, ["fetch", "--prune", "origin", "+refs/heads/*:refs/heads/*"], ref);
        }
        git(dir, ["symbolic-ref", "HEAD", "refs/heads/main"]);
      }
    } else {
      const base = this.opts.workBase ?? tmpdir();
      mkdirSync(base, { recursive: true });
      dir = mkdtempSync(join(base, `mushy-bare-${tenantId}-`));
      trustSharedRepo(dir);
      gitTransport(dir, ["clone", "--no-local", "--bare", ref, "."], ref);
    }
    const repo = { dir, sourceRef: ref };
    if (existsSync(ref)) await this.backfillFixture(tenantId, dir);
    this.bareRepos.set(tenantId, repo);
    return repo;
  }
}
