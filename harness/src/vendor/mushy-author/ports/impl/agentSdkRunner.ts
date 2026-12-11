/**
 * REAL AgentRunner - the ONLY Anthropic egress in the whole harness, behind the
 * AgentRunner port. This is the LIVE Agent SDK author loop: a real Claude session
 * (authorized by ONE tenant's own OAuth grant) authors a deterministic CAD tool by
 * driving exactly three in-process MCP tools (read-only fs_tenant_repo / validate_tool /
 * aps_test_run) and nothing else, then the tool runs later with ZERO LLM.
 *
 * Shape shipped (documented in the receipt): FULL in-process tool-loop.
 *   - The model PROPOSES the tool's Python `run(intake, params)` source itself
 *     through `validate_tool` (genuine authoring, never a template).
 *   - `validate_tool` validates the source and metadata, then the trusted harness
 *     atomically writes only tool.py and tool.json. The model has no write tool.
 *   - `aps_test_run` executes the just-authored tool against the REAL intake through
 *     the REAL broker (mock path, aps_live=false) so the model can sanity-check the
 *     numbers while authoring.
 *
 * Env discipline (mirrors C:/tmp/hosted-oauth-spike): a SCRUBBED child env with the
 * grant injected EXPLICITLY via the SDK's `env` option - never inherited ambient,
 * never logged, never mingled with the Auth0 platform JWT. The grant value is only
 * ever read from AgentGrant and passed to the SDK; this file never prints it.
 *
 * Design-time only: constructed ONLY on the author/one-off/build path and torn down
 * after. The run path never reaches this file (enforced by test/designTimeOnly).
 *
 * The Agent SDK and zod are loaded through NON-LITERAL dynamic import specifiers so
 * `tsc --noEmit` over src/ compiles this file WITHOUT their (heavy) type graphs; the
 * live path requires `npm i @anthropic-ai/claude-agent-sdk` (which also brings zod).
 */

import type {
  AgentGrant,
  AgentRunInput,
  AgentRunResult,
  AgentRunner,
  AuthorTelemetry,
  ResultEnvelope,
  ToolExecutionReceipt,
  ToolPackage,
  ToolSubmissionResult,
} from "../index.js";
import { carriedFailureCategory, safeErrorMessage, withFailureCategory } from "../../agent/captureGuards.js";
import { acceptBrokerTestResult } from "../../agent/tools/toolExecutionReceipt.js";
import { validateToolPackage } from "../../registry/toolPackageSchema.js";
import { grantSecrets, redactSecrets } from "../../redact.js";
import { scrubSecrets } from "./envScrub.js";
import { composeRunnerCapabilities } from "./runnerCapabilities.js";
import { createStandardServicesFacade } from "./standardServicesFacade.js";
import {
  resolveStandardServicesSession,
  snapshotTrustedStandardServicesContext,
} from "./standardServicesRuntime.js";
import type { StandardServicesResolver } from "./standardServicesRuntime.js";
import { UsdBudgetMeter, estimateStepsUsd } from "./usdBudget.js";

// --------------------------------------------------------------------------- //
// Author spend on errors (P4-S2c, money path). A budgeted author session that
// spent money and then failed must still report what it spent, so the caller can
// charge it. Carried as NON-ENUMERABLE properties so no serializer picks them up.
// --------------------------------------------------------------------------- //

/** The author-cap failure message and AuthorLoopError code. */
export const AUTHOR_BUDGET_EXHAUSTED = "author_budget_exhausted";

function isUsdFigure(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

/** Attach the settled author USD to an error (a no-op for an invalid figure). */
export function withAuthorCost<E>(error: E, costUsd: number): E {
  if (isUsdFigure(costUsd) && error !== null && typeof error === "object") {
    Object.defineProperty(error, "authorCostUsd", { value: costUsd, enumerable: false, configurable: true });
  }
  return error;
}

/** The settled author USD an error carries, or undefined. */
/** Mark an error as the author session's USD cap. */
export function markAuthorBudgetExhausted<E>(error: E): E {
  if (error !== null && typeof error === "object") {
    Object.defineProperty(error, "authorBudgetExhausted", { value: true, enumerable: false, configurable: true });
  }
  return error;
}

/** True when an error is the author session's USD cap. */
export function isAuthorBudgetExhausted(error: unknown): boolean {
  return error !== null && typeof error === "object"
    && (error as { authorBudgetExhausted?: unknown }).authorBudgetExhausted === true;
}

// --------------------------------------------------------------------------- //
// Minimal local views of the SDK / zod surfaces we rely on (documented, not
// exhaustive). Kept local so the gate never typechecks against their .d.ts.
// --------------------------------------------------------------------------- //
type CallToolResult = { content: Array<{ type: "text"; text: string }>; isError?: boolean };
export interface AuthorSdkQuery extends AsyncIterable<unknown> {
  close(): void;
}
interface SdkModule {
  query(args: { prompt: string; options: Record<string, unknown> }): AuthorSdkQuery;
  createSdkMcpServer(opts: Record<string, unknown>): unknown;
  tool(
    name: string,
    description: string,
    inputSchema: Record<string, unknown>,
    handler: (args: Record<string, unknown>, extra: unknown) => Promise<CallToolResult>,
  ): unknown;
}
interface ZodModule {
  z: {
    string(): unknown;
    enum(v: string[]): unknown;
    array(inner: unknown): unknown;
    record(inner: unknown): unknown;
    unknown(): unknown;
    [k: string]: unknown;
  };
}

/** Non-literal dynamic import so tsc treats the module as `any` (compiles w/o it). */
function dynImport(parts: string[]): Promise<unknown> {
  return import(parts.join("/"));
}

// --------------------------------------------------------------------------- //
// Secret discipline
// --------------------------------------------------------------------------- //
/** Build a scrubbed env with EXACTLY this tenant's grant injected (nothing else).
 *  Scrubbing = envScrub.ts's two-layer discipline (known ambient identities +
 *  wholesale secret-like key-name sweep, sol-critic F3/R3); the ONE selected
 *  credential variable is injected AFTER the sweep. */
export function buildScrubbedEnv(grant: AgentGrant, base: NodeJS.ProcessEnv): NodeJS.ProcessEnv {
  const env = scrubSecrets(base);
  // Ambient routing must never redirect an ordinary tenant's credential.
  for (const key of Object.keys(env)) {
    if (["ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"].includes(key.toUpperCase())) {
      delete env[key];
    }
  }
  if (grant.kind === "oauth") {
    env.CLAUDE_CODE_OAUTH_TOKEN = grant.oauthToken;
  } else {
    env.ANTHROPIC_API_KEY = grant.apiKey;
    if (grant.baseUrl !== undefined) env.ANTHROPIC_BASE_URL = grant.baseUrl;
    if (grant.baseUrl !== undefined) {
      try {
        const hostname = new URL(grant.baseUrl).hostname.toLowerCase();
        if (["127.0.0.1", "localhost", "[::1]", "::1"].includes(hostname)) {
          env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = "1";
          env.DISABLE_AUTOUPDATER = "1";
        }
      } catch {
        // Invalid base URLs retain the existing SDK error path.
      }
    }
    if (grant.model !== undefined) {
      env.ANTHROPIC_MODEL = grant.model;
      env.ANTHROPIC_SMALL_FAST_MODEL = grant.model;
    }
  }
  return env;
}

// --------------------------------------------------------------------------- //
// Usage self-metering (research/agentsdk-usage-visibility.md: there is NO balance
// API - meter from each response's usage). Exposed on the runner instance so a
// driver can read it out of band (the frozen {tool,code,preview} response can't
// carry it).
// --------------------------------------------------------------------------- //
export interface TurnUsage {
  turn: number;
  model?: string;
  input_tokens: number;
  output_tokens: number;
  cache_creation_input_tokens: number;
  cache_read_input_tokens: number;
}
export interface RunUsageSummary {
  turns: number;
  usage_totals: {
    input_tokens: number;
    output_tokens: number;
    cache_creation_input_tokens: number;
    cache_read_input_tokens: number;
    total_tokens: number;
  };
  total_cost_usd: number | null;
  models: string[];
  session_id: string | null;
  per_turn: TurnUsage[];
  result_subtype: string | null;
}

export interface AgentSdkRunnerOptions {
  /** undefined => LEAF_SPINE_MODEL, then claude-sonnet-5-5. */
  model?: string;
  /** Spend cap: abort the author loop past this many SDK turns (contract: <= 40). */
  maxTurns?: number;
  /** Spend cap: abort past this many total tokens (contract: ~500k). */
  maxTotalTokens?: number;
  /** Wall-clock cap for one author session. Defaults to LEAF_AUTHOR_TIMEOUT_S. */
  maxWallTimeMs?: number;
  /** Bounded reasoning effort for authoring. Defaults to LEAF_AUTHOR_EFFORT, then low. */
  effort?: AuthorEffort;
  /** Product-wide resolver. A complete trusted run context mounts services automatically. */
  standardServicesResolver?: StandardServicesResolver;
}

export type AuthorEffort = "low" | "medium" | "high" | "xhigh" | "max";

export interface AuthorBrokerTestState {
  attempted: boolean;
  ok: boolean;
  receipt: ToolExecutionReceipt | null;
  failureReason: string | null;
  errorCode: string | null;
}

function emptyBrokerTestState(): AuthorBrokerTestState {
  return {
    attempted: false,
    ok: false,
    receipt: null,
    failureReason: null,
    errorCode: null,
  };
}

function brokerTestState(envelope: ResultEnvelope): AuthorBrokerTestState {
  const accepted = acceptBrokerTestResult(envelope);
  const rawCode = envelope.error?.error_code;
  return {
    attempted: true,
    ok: accepted.ok,
    receipt: accepted.receipt,
    failureReason: accepted.ok ? null : (accepted.reason ?? "broker test was not accepted"),
    errorCode: typeof rawCode === "string" && /^[A-Z0-9_]{1,100}$/.test(rawCode)
      ? rawCode
      : null,
  };
}

const AUTHOR_TOOL_NAMES = [
  "mcp__author__fs_tenant_repo",
  "mcp__author__validate_tool",
  "mcp__author__aps_test_run",
];

// --------------------------------------------------------------------------- //
// Optional read-only registry attachment
// --------------------------------------------------------------------------- //
/**
 * Attach the tenant's tool-registry MCP face (leaf-tool-registry,
 * https://studio.leafdesign.ai/api/mcp) to the author session -- READ-ONLY
 * consultation so the model version-bumps an existing tool instead of
 * authoring a duplicate. OFF unless all three env vars are set on the harness
 * process:
 *
 *   LEAF_REGISTRY_MCP_URL     the face's URL
 *   LEAF_REGISTRY_MCP_TOKEN   the face's edge bearer (CW_STUDIO_PUBLIC_TOKEN)
 *   LEAF_REGISTRY_MCP_TENANT  the studio deployment UUID for this tenant
 *
 * Secret discipline mirrors the grant: the bearer rides ONLY the per-server
 * headers option (never childEnv, never logged). The face exposes only query
 * tools (registry_list / registry_get), so the mutating surface of the author
 * session is unchanged: still exactly the three author tools. Per-tenant
 * mapping (platform tenant -> studio deployment) is a follow-up; this v1
 * serves the single-tenant/demo wiring.
 */
export type RegistryMcpAttachment = {
  serverConfig: { type: "http"; url: string; headers: Record<string, string> };
  toolNames: string[];
};

export const REGISTRY_TOOL_NAMES = [
  "mcp__registry__registry_list",
  "mcp__registry__registry_get",
];

export function registryMcpAttachment(env: NodeJS.ProcessEnv = process.env): RegistryMcpAttachment | null {
  const url = env.LEAF_REGISTRY_MCP_URL?.trim();
  const token = env.LEAF_REGISTRY_MCP_TOKEN?.trim();
  const tenant = env.LEAF_REGISTRY_MCP_TENANT?.trim();
  if (!url || !token || !tenant) return null;
  return {
    serverConfig: {
      type: "http",
      url,
      headers: { Authorization: `Bearer ${token}`, Cookie: `tenant_id=${tenant}` },
    },
    toolNames: [...REGISTRY_TOOL_NAMES],
  };
}

/** Consultation guide appended to the prompt only when the registry is attached. */
const REVISION_GUIDE = `For a revision of the explicitly bound existing tool, change its implementation while preserving its name, kind, entry, engine operation, and capabilities. You may only add top-level optional properties to its input or output schema; preserve every existing property, required list, and other schema field. The harness assigns the next minor version with patch zero for these additions, or the next patch version when both schemas are unchanged. The entry source must change.`;

const REGISTRY_GUIDE = `
=== Registry (read-only) ===
Before authoring, call registry_list to see this tenant's already-registered
tools. Use registry_get(pack) for its recorded versions.
${REVISION_GUIDE}
`;
export const AUTHOR_FS_ACTIONS = ["read", "list", "exists"] as const;

/**
 * Runner-specific authoring guide appended to the shared system prompt. Names the
 * three real tools, the tool.py contract, and the platform Intake JSON shape so the
 * model writes correct field access. It describes the DATA, never the algorithm -
 * the model authors the logic.
 */
export const AUTHOR_RUNNER_GUIDE = `
=== How to author (drive these three tools, nothing else) ===
${REVISION_GUIDE}
1. Choose a kebab-case tool NAME and a snake_case ENGINE_OP.
2. Choose kind "script" for CAD computation or kind "view" for an inline
   visualization. Write the entry source in your validate_tool call. Do not write repo files.
   Contract of the submitted source (runs later with ZERO LLM):
     def run(intake, params):
         # pure standard-library Python; deterministic; no I/O, no network.
         # return (result, overlay)  where result is a JSON object (dict) and
         # overlay is None (or a small dict of highlights).
         return (result_dict, None)
3. Call validate_tool with source plus your metadata (name, description, engine_op,
   params_schema_json, returns_schema_json, capabilities). The trusted harness
   validates and writes exactly tools/<name>/tool.py and tool.json. Fix any
   diagnostics and resubmit until it says VALID.
4. For scripts, call aps_test_run (optionally with params_json) to run your tool on the REAL
   drawing intake through the broker and inspect the computed result. Confirm the
   numbers look sane; fix tool.py + re-validate if not.
   Views stop after validate_tool says VALID; they never call aps_test_run.
5. Stop once the required validation is green. Do not write anything outside tools/<name>/.
Be efficient: you do NOT need to read the repo or other tools first. Submit once
(fix and resubmit only if it reports diagnostics), call aps_test_run
once to confirm the numbers, then stop. Avoid unnecessary exploration.

=== Platform Intake JSON shape (what your tool.py receives as "intake") ===
A dict extracted from the drawing:
  intake["layers"]    -> list[str] of layer names, e.g. ["0","Panels","Panel Groups","Defpoints"].
  intake["polylines"] -> list of {"layer": str, "closed": bool,
                          "pts": [[x, y, z], ...],   # vertices; use pt[0]=x, pt[1]=y
                          "handle": str}. Coordinates are floats (can be large, e.g. ~14000..21000).
  intake["inserts"]   -> list of {"layer": str, ...} (block references; may be empty).
  intake["faces3d"]   -> list of {"layer": str, ...} (3D faces; may be empty).
"params" is a dict of optional caller inputs matching your params JSON Schema.

=== Capability and drawing-write contract ===
Choose capabilities from the request:
- Read-only analysis: ["drawing.read"].
- A tool that changes panel positions or drawing geometry: ["drawing.write"].

For drawing.write, tool.py stays pure. It does not write files or versions. Return
the proposed edit in result["mutations"].

To add geometry, use result["mutations"]["added"] with one or more intake-shaped
closed polylines. Each added entity must contain a deterministic unique handle,
a layer, closed:true, and at least three [x, y, z] points. Represent requested
3D forms as faceted closed planar polylines. Every entity's points must be
coplanar, but separate entities may use different planes and Z coordinates. For
example, drape a panel array over a sphere by replacing each source panel with a
tilted planar panel tangent to the sphere at that panel's target center. Compute
placement from the existing intake bounds. For example:
  {"added": [
    {"handle": "LEAF-AUTHORED-1", "layer": "LEAF_AUTHORED",
     "closed": true, "pts": [[0,0,0], [10,0,0], [10,10,0], [0,10,0]]}
  ]}

To replace or move existing panels, put their real AutoCAD handles in
result["mutations"]["removed"] and put the replacement planar polylines in
result["mutations"]["added"]. Do not emit result["mutations"]["transforms"] for
a live drawing write. Live transforms and non-planar individual polylines are not
supported yet and will fail before any paid CAD work starts.

To move existing entities to another layer, use result["mutations"]["set_layer"]
with one {"handle": <real handle>, "layer": <layer name>} row per entity and no
other keys, for example {"set_layer": [{"handle": "454E7", "layer": "OVER"}]}.
Recolouring uses result["mutations"]["set_color"] rows {"handle", "aci"}. Never
return an edit under any other result key (such as "edits" or "changes"): the
platform applies only result["mutations"], and a drawing.write result without a
result["mutations"] object is refused.

Do not add text, labels, notes or MTEXT entities to the drawing;
text entities are not supported in a live drawing write and fail at run time.
When the user asks for a note, count or label, return it in the result table and
summary instead, and add geometry only when geometry is requested.

Every drawing.write params schema must include:
  "drawing_id": string, default "cat-workbench"
  "dry_run": boolean, default false
When dry_run is true, compute and return the same proposed mutations and preview;
the platform will not apply them or create a version. aps_test_run automatically
forces dry_run=true for drawing.write candidates, so it is safe. A normal approved
runtime call applies the mutations and the platform creates immutable vN+1.

For a panel sculpture, derive target centers and local tangent planes
deterministically, sort source panels by stable handle, and return one removal and
one planar replacement per panel. Do not invent a special engine_op
implementation. The persisted tool.py is the implementation and may use any
descriptive snake_case engine_op.`;


/**
 * The author session's SDK system prompt: static per (systemPrompt, registry) pair, so the
 * SDK's ephemeral cache breakpoint on the system block turns repeat builds into cache reads.
 * Per-request text (approved name, description) belongs in authorUserPrompt, never here.
 */
export function authorSystemPrompt(systemPrompt: string, registryAttached: boolean): string {
  return `${systemPrompt}\n${AUTHOR_RUNNER_GUIDE}${registryAttached ? REGISTRY_GUIDE : ""}`;
}

/** The author session's user message: the trusted approved-name line first, then the untrusted description. */
export function authorUserPrompt(description: string, toolName?: string): string {
  const name = toolName === undefined ? ""
    : `The approved tool name is ${toolName}. Submit the package with exactly that name.\n\n`;
  return `${name}Author a tool for this request:\n${description}`;
}

// --------------------------------------------------------------------------- //
// The runner
// --------------------------------------------------------------------------- //
/**
 * Rate-limit state of the most recent run() (B3 hardening, ADDITIVE). Exposed so a
 * driver can read the retry-after horizon out of band; `retry_after_s` is derived
 * from the SDK's `rate_limit_event` resetsAt (subscription lane) or the last
 * `api_retry` delay, and is null when the SDK reported no horizon.
 */
export interface RateLimitState {
  /** The SDK assistant error that tripped the abort (always "rate_limit"). */
  error: string;
  /** Seconds until the limit resets, when the SDK reported one. */
  retry_after_s: number | null;
}

export function resolveAuthorModel(
  explicit: string | undefined,
  env: NodeJS.ProcessEnv = process.env,
): string {
  return explicit ?? env.LEAF_SPINE_MODEL ?? "claude-sonnet-5-5";
}

export function resolveAuthorTimeoutMs(
  explicit: number | undefined,
  env: NodeJS.ProcessEnv = process.env,
): number {
  if (explicit !== undefined && Number.isFinite(explicit) && explicit >= 5_000 && explicit <= 900_000) {
    return explicit;
  }
  const seconds = Number(env.LEAF_AUTHOR_TIMEOUT_S ?? "300");
  return Number.isFinite(seconds) && seconds >= 5 && seconds <= 900
    ? seconds * 1_000
    : 300_000;
}

export function resolveAuthorFirstResponseTimeoutMs(env: NodeJS.ProcessEnv = process.env): number {
  const seconds = Number(env.LEAF_AUTHOR_FIRST_RESPONSE_TIMEOUT_S ?? "90");
  return Number.isFinite(seconds) && seconds >= 10 && seconds <= 600 ? seconds * 1000 : 90_000;
}

export class ProviderUnreachableError extends Error {
  readonly code = "provider_unreachable";
  constructor(host: string) {
    super(`provider_unreachable host=${host}`);
    this.name = "ProviderUnreachableError";
    withFailureCategory(this, "unavailable");
  }
}

/** SDK startup and retry messages do not prove that the model has responded. */
export function withFirstAuthorResponseDeadline(
  query: AuthorSdkQuery,
  abort: AbortController,
  grant: AgentGrant,
  timeoutMs = resolveAuthorFirstResponseTimeoutMs(),
): AuthorSdkQuery {
  let host = "api.anthropic.com";
  if (grant.kind === "api_key" && grant.baseUrl !== undefined) {
    try { host = new URL(grant.baseUrl).hostname; } catch { host = "unknown"; }
  }
  return {
    close: () => query.close(),
    async *[Symbol.asyncIterator]() {
      const iterator = query[Symbol.asyncIterator]();
      let responded = false;
      let failure: ProviderUnreachableError | undefined;
      let rejectDeadline!: (error: Error) => void;
      const deadline = new Promise<never>((_resolve, reject) => { rejectDeadline = reject; });
      const timer = setTimeout(() => {
        failure = new ProviderUnreachableError(host);
        rejectDeadline(failure);
        try { query.close(); } catch { /* Keep the closed error authoritative. */ }
        abort.abort();
      }, timeoutMs);
      try {
        while (true) {
          const next = await (responded ? iterator.next() : Promise.race([iterator.next(), deadline]));
          if (failure) throw failure;
          if (next.done) return;
          const message = next.value as { type?: string } | null;
          if (message?.type === "assistant" || message?.type === "result") {
            responded = true;
            clearTimeout(timer);
          }
          yield next.value;
        }
      } finally {
        clearTimeout(timer);
        // Do not await iterator.return(): a dead SDK iterator may never settle.
        try { query.close(); } catch { /* Cleanup cannot replace the result. */ }
      }
    },
  };
}

export function resolveAuthorEffort(
  explicit: AuthorEffort | undefined,
  env: NodeJS.ProcessEnv = process.env,
): AuthorEffort | undefined {
  if (explicit) return explicit;
  const configured = env.LEAF_AUTHOR_EFFORT;
  return configured === "low" || configured === "medium" || configured === "high" ||
    configured === "xhigh" || configured === "max"
    ? configured
    : undefined;
}

export async function runAuthorQueryWithDeadline(
  query: AuthorSdkQuery,
  abort: AbortController,
  timeoutMs: number,
  drain: () => Promise<void>,
): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let timedOut = false;
  const timeoutError = () => new Error(
    `Agent SDK author session exceeded the ${Math.round(timeoutMs / 1000)}s wall-clock limit.`,
  );
  timer = setTimeout(() => {
    timedOut = true;
    try {
      query.close();
    } catch {
      // The typed timeout below remains authoritative even if SDK cleanup fails.
    }
    abort.abort();
  }, timeoutMs);
  try {
    await drain();
  } catch (error) {
    if (timedOut) throw timeoutError();
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
    try {
      query.close();
    } catch {
      // Cleanup cannot replace the author result or its bounded failure.
    }
  }
  if (timedOut) throw timeoutError();
}

export async function runWithinRemainingAuthorDeadline<T>(
  abort: AbortController,
  startedAtMs: number,
  timeoutMs: number,
  operation: () => Promise<T>,
): Promise<T> {
  const remainingMs = Math.max(0, startedAtMs + timeoutMs - Date.now());
  if (remainingMs === 0) {
    abort.abort();
    throw new Error(`Agent SDK author session exceeded the ${Math.round(timeoutMs / 1000)}s wall-clock limit.`);
  }
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    abort.abort();
  }, remainingMs);
  try {
    const result = await operation();
    if (timedOut) {
      throw new Error(`Agent SDK author session exceeded the ${Math.round(timeoutMs / 1000)}s wall-clock limit.`);
    }
    return result;
  } catch (error) {
    if (timedOut) {
      throw new Error(`Agent SDK author session exceeded the ${Math.round(timeoutMs / 1000)}s wall-clock limit.`);
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

export class AgentSdkRunner implements AgentRunner {
  /** Per-turn usage from the most recent run() (self-metered). */
  usageLog: TurnUsage[] = [];
  /** Summary of the most recent run() (read out of band by a driver). */
  lastRun: RunUsageSummary | null = null;
  /** Rate-limit info from the most recent run(), or null (B3, additive). */
  lastRateLimit: RateLimitState | null = null;

  constructor(private readonly opts: AgentSdkRunnerOptions = {}) {}

  /**
   * Scrub the grant out of anything that escapes. See the twin wrapper on
   * SdkRepoEditor.edit for the full rationale: this runner injects the tenant's
   * grant into the SDK's child env, SDK faults quote the offending value, and
   * the shell's author lane persists whatever escapes into the durable
   * conversation log that later models read back. (sol-critic PR #4, finding 1.)
   *
   * CARRY THE FAILURE BRAND ACROSS THE REWRAP. `runInner` brands its terminal
   * throws with `withFailureCategory(err, "auth_failure" | "quota_exhausted" |
   * "rate_limited")`, and that brand is a non-enumerable symbol property on THAT
   * ERROR OBJECT. `new Error(scrubbed)` is a different object, so redacting used
   * to silently drop every category and land the capture on "unknown". Nothing
   * downstream could recover it: classification-by-message was removed on purpose
   * as a side channel (see `failureCategory`), and this wrapper redacts the
   * message anyway. The loss is worse under `trustRunnerFailureCategories`, which
   * `examples/webapp/server.mjs` sets in live mode: that flag declares this runner
   * first-party and trusted to brand its own failures, so stripping the brands
   * produced trusted-but-unbranded -- exactly the "unknown" the flag exists to
   * prevent.
   *
   * Read with `carriedFailureCategory`, NOT `failureCategory`: the latter returns
   * "unknown" for an unbranded error, and `withFailureCategory` defines the
   * property `configurable: false`, so branding unconditionally would pin
   * "unknown" onto errors that carried nothing and make a later brand impossible.
   */
  async run(input: AgentRunInput): Promise<AgentRunResult> {
    // Per-call (never instance) record of the settled author USD, so a concurrent
    // run on the same instance can never attach its cost to this run's error.
    const spend: { costUsd?: number } = {};
    try {
      return await this.runInner(input, spend);
    } catch (e) {
      const scrubbed = redactSecrets(
        safeErrorMessage(e),
        grantSecrets(input.grant),
      );
      const wrapped = new Error(scrubbed);
      // Drop the original stack: it can quote the offending value too.
      wrapped.stack = `${wrapped.name}: ${scrubbed}`;
      const carried = carriedFailureCategory(e);
      // P4-S2c: carry the cap mark and the settled spend across the rewrap too.
      if (isAuthorBudgetExhausted(e)) markAuthorBudgetExhausted(wrapped);
      if (spend.costUsd !== undefined) withAuthorCost(wrapped, spend.costUsd);
      throw carried ? withFailureCategory(wrapped, carried) : wrapped;
    }
  }

  private async runInner(input: AgentRunInput, spend: { costUsd?: number } = {}): Promise<AgentRunResult> {
    // P4-S2c: a malformed budget fails closed before any SDK load or query.
    const budgetUsd = input.budgetUsd;
    if (budgetUsd !== undefined
        && (typeof budgetUsd !== "number" || !Number.isFinite(budgetUsd) || budgetUsd <= 0)) {
      throw new Error("agent_sdk_author_budget_invalid");
    }
    const standardServicesContext = input.standardServicesContext === undefined
      ? undefined
      : snapshotTrustedStandardServicesContext(input.standardServicesContext);
    const authorStartedAt = Date.now();
    const maxTurns = this.opts.maxTurns ?? 24;
    const maxTotalTokens = this.opts.maxTotalTokens ?? 500_000;
    const maxWallTimeMs = resolveAuthorTimeoutMs(this.opts.maxWallTimeMs);
    const effort = resolveAuthorEffort(this.opts.effort);
    this.usageLog = [];
    this.lastRun = null;
    this.lastRateLimit = null;

    // 1) Scrub env + inject THIS tenant's grant explicitly (never logged).
    const childEnv = buildScrubbedEnv(input.grant, process.env);

    // 2) Load the SDK + zod (operator-gated; dynamic so the stub compiles w/o them).
    const sdk = (await dynImport(["@anthropic-ai", "claude-agent-sdk"])) as unknown as SdkModule;
    const { z } = (await dynImport(["zod"])) as unknown as ZodModule;

    // 3) The three author tools, bound to the harness toolset. The model can inspect
    //    its tenant repo but cannot write a path. Source and metadata cross one
    //    structured submit boundary owned by the harness.
    let candidate: ToolPackage | null = null;
    let candidateSubmission: ReturnType<AgentRunInput["toolset"]["submitTool"]> | null = null;
    let candidateTest = emptyBrokerTestState();
    const fs = input.toolset.fsTenantRepo;
    const ok = (text: string): CallToolResult => ({ content: [{ type: "text", text }] });
    const bad = (text: string): CallToolResult => ({ content: [{ type: "text", text }], isError: true });

    const fsTool = sdk.tool(
      "fs_tenant_repo",
      "Read-only inspection scoped to the tenant repo. action is read, list, or exists. Paths are repo-relative; escapes are rejected. This tool cannot write.",
      {
        action: z.enum([...AUTHOR_FS_ACTIONS]),
        path: z.string(),
      },
      async (args): Promise<CallToolResult> => {
        const action = String(args.action);
        const path = String(args.path ?? "");
        try {
          if (action === "read") return ok(fs.readFile(path));
          if (action === "list") return ok(JSON.stringify(fs.listDir(path || ".")));
          if (action === "exists") return ok(String(fs.exists(path)));
          return bad(`unknown action ${action}`);
        } catch (e) {
          return bad(`fs error: ${(e as Error).message}`);
        }
      },
    );

    const validateTool = sdk.tool(
      "validate_tool",
      "Submit script or view source and manifest metadata. The trusted harness validates them and atomically writes only tools/<name>/tool.py or view.html plus tool.json. Returns VALID plus exact-byte hashes or diagnostics.",
      {
        name: z.string(),
        description: z.string(),
        kind: (z.enum(["script", "view"]) as { optional(): unknown }).optional(),
        engine_op: z.string(),
        source: z.string(),
        params_schema_json: z.string(),
        returns_schema_json: z.string(),
        capabilities: z.array(z.string()),
      },
      async (a): Promise<CallToolResult> => {
        try {
          const name = String(a.name);
          const params = JSON.parse(String(a.params_schema_json));
          const returns = JSON.parse(String(a.returns_schema_json));
          const caps = Array.isArray(a.capabilities) ? (a.capabilities as unknown[]).map(String) : [];
          const kind = a.kind === "view" ? "view" : "script";
          const submitted = input.toolset.submitTool({
            name,
            description: String(a.description),
            engine_op: String(a.engine_op),
            params,
            returns,
            capabilities: caps as ToolPackage["capabilities"],
            source: String(a.source),
            session: "agent-sdk",
            kind,
          });
          candidate = submitted.tool;
          candidateSubmission = submitted;
          candidateTest = emptyBrokerTestState();
          return ok(JSON.stringify({
            status: "VALID",
            tool: submitted.tool,
            source_receipt: submitted.receipt,
            next: kind === "view"
              ? "View validation is complete. Do not call aps_test_run."
              : "Call aps_test_run. The author result is refused until that broker test passes.",
          }));
        } catch (e) {
          return bad(`validate error: ${(e as Error).message}`);
        }
      },
    );

    const apsTestRun = sdk.tool(
      "aps_test_run",
      "Run the current validated candidate tool on the real drawing intake through the broker (mock path, aps_live=false) and return the section-3 result envelope. Call validate_tool first.",
      { params_json: (z.string() as { optional(): unknown }).optional() },
      async (a): Promise<CallToolResult> => {
        try {
          if (!candidate) return bad("no validated candidate yet - call validate_tool first.");
          if (candidate.kind === "view") return bad("views do not execute on the CAD engine; validation is complete.");
          const params = typeof a.params_json === "string" && a.params_json.trim()
            ? JSON.parse(a.params_json)
            : {};
          candidateTest = { ...candidateTest, attempted: true };
          const env = await input.toolset.apsTestRun(
            candidate,
            params,
            candidateSubmission?.code,
            abort.signal,
          );
          candidateTest = brokerTestState(env);
          const accepted = acceptBrokerTestResult(env);
          const text = JSON.stringify(env, null, 2);
          return accepted.ok
            ? ok(text)
            : bad(JSON.stringify({ ...env, receipt_error: accepted.reason }, null, 2));
        } catch (e) {
          return bad(`test-run error: ${(e as Error).message}`);
        }
      },
    );

    const server = sdk.createSdkMcpServer({
      name: "author",
      version: "1.0.0",
      tools: [fsTool, validateTool, apsTestRun],
    });

    // 4) One design-time session restricted to EXACTLY the three author tools,
    //    plus (when configured) the READ-ONLY registry consultation pair.
    const abort = new AbortController();
    const registry = registryMcpAttachment();
    const allowedNames = registry ? [...AUTHOR_TOOL_NAMES, ...registry.toolNames] : AUTHOR_TOOL_NAMES;
    let services: ReturnType<typeof createStandardServicesFacade> | undefined;
    if (this.opts.standardServicesResolver && standardServicesContext) {
      try {
        services = createStandardServicesFacade({
          sdk,
          z,
          ...(await resolveStandardServicesSession(
            this.opts.standardServicesResolver,
            standardServicesContext,
            "author",
          )),
          profile: "author",
        });
      } catch (error) {
        // The thrown message is a protocol constant (exact-matched by
        // runnerDiagnosticCode and isStableRunnerError) and must not carry
        // the cause; the cause goes to the harness log instead, stripped
        // to a safe charset and bounded so an arbitrary provider message
        // can never carry a credential-shaped value into the log line.
        const cause = error instanceof Error ? error.message : String(error);
        console.error(
          "[runner] standard services resolver setup failed:",
          cause.replace(/[^A-Za-z0-9 _:.\/-]/g, " ").slice(0, 200),
        );
        throw new Error("standard_services_resolver_setup_failed");
      }
    }
    const composition = composeRunnerCapabilities({
      profile: "author",
      private_mcp_servers: registry
        ? { author: server, registry: registry.serverConfig }
        : { author: server },
      private_allowed_tools: allowedNames,
      ...(services ? { services } : {}),
    });
    const allowed = new Set(composition.allowedTools ?? []);
    const effectiveModel = input.grant.kind === "api_key" && input.grant.model !== undefined
      ? input.grant.model : resolveAuthorModel(this.opts.model);
    // P4-S2c: the author session's USD cap, metered in integer units like the turn.
    const meter = budgetUsd === undefined ? null : new UsdBudgetMeter(budgetUsd, effectiveModel);
    const q = withFirstAuthorResponseDeadline(sdk.query({
      prompt: authorUserPrompt(input.description, input.toolName),
      options: {
        systemPrompt: authorSystemPrompt(input.systemPrompt, registry !== null),
        env: childEnv,
        model: effectiveModel,
        ...(effort ? { effort } : {}),
        maxTurns,
        settingSources: [],
        permissionMode: "default",
        cwd: input.repoDir,
        abortController: abort,
        tools: [], // no built-in tools (S-1): the author MCP servers are the whole surface
        mcpServers: composition.mcpServers,
        allowedTools: composition.allowedTools,
        canUseTool: async (toolName: string, inp: Record<string, unknown>) => {
          if (allowed.has(toolName)) return { behavior: "allow", updatedInput: inp };
          return {
            behavior: "deny",
            message: `tool ${toolName} is not permitted in the design-time author session (only fs_tenant_repo, validate_tool, aps_test_run${registry ? ", and read-only registry_list/registry_get" : ""}).`,
          };
        },
      },
    }), abort, input.grant);

    // 5) Drain the session; self-meter per turn; enforce the spend cap.
    //    Cost-relevant tokens = input + output + cache_creation. cache_read is the
    //    (cheap) replayed conversation context and is EXCLUDED from the cap so a
    //    normal multi-turn cached session does not trip a false "500k" ceiling; it
    //    is still recorded per turn for full transparency.
    let turn = 0;
    const usageLog: TurnUsage[] = [];
    let cumulative = 0;
    let result: Record<string, unknown> | null = null;
    let authFailure: string | null = null;
    let capHit: string | null = null;
    // B3 (ADDITIVE): rate-limit horizon sources. resetsAt arrives on
    // rate_limit_event (subscription lane, epoch seconds or ms); api_retry
    // carries the SDK's own backoff delay. Neither alters the existing flow.
    let rateLimitHit = false;
    let rateResetsAtS: number | null = null;
    let retryDelayMs: number | null = null;
    let loopError: unknown = null;
    try {
      await runAuthorQueryWithDeadline(q, abort, maxWallTimeMs, async () => {
        for await (const raw of q) {
        const msg = raw as Record<string, unknown>;
        // P4-S2c: meter EVERY message (assistant usage and any total_cost_usd,
        // including the terminal result) before the existing handling below.
        const budgetReached = meter?.observe(msg) ?? false;
        if (msg.type === "rate_limit_event") {
          const info = (msg.rate_limit_info ?? {}) as Record<string, unknown>;
          if (typeof info.resetsAt === "number") {
            rateResetsAtS = info.resetsAt > 1e12 ? info.resetsAt / 1000 : info.resetsAt;
          }
        } else if (msg.type === "system" && msg.subtype === "api_retry") {
          if (typeof msg.retry_delay_ms === "number") retryDelayMs = msg.retry_delay_ms;
        }
        if (msg.type === "assistant") {
          turn += 1;
          const message = (msg.message ?? {}) as Record<string, unknown>;
          const u = (message.usage ?? {}) as Record<string, number>;
          const rec: TurnUsage = {
            turn,
            model: typeof message.model === "string" ? message.model : undefined,
            input_tokens: u.input_tokens ?? 0,
            output_tokens: u.output_tokens ?? 0,
            cache_creation_input_tokens: u.cache_creation_input_tokens ?? 0,
            cache_read_input_tokens: u.cache_read_input_tokens ?? 0,
          };
          usageLog.push(rec);
          cumulative += rec.input_tokens + rec.output_tokens + rec.cache_creation_input_tokens;
          const err = msg.error;
          if (typeof err === "string" && ["authentication_failed", "oauth_org_not_allowed", "billing_error"].includes(err)) {
            authFailure = err;
            abort.abort();
            break;
          }
        // B3 (ADDITIVE): "rate_limit" joined SDKAssistantMessageError in SDK
        // 0.3.214 — treat it as terminal too (previously it fell through as a
        // generic session failure). Existing kinds above are untouched.
          if (err === "rate_limit") {
            rateLimitHit = true;
            abort.abort();
            break;
          }
          if (turn > maxTurns || cumulative > maxTotalTokens) {
            capHit = `Agent SDK spend cap exceeded (turns=${turn} > ${maxTurns} or cost-tokens=${cumulative} > ${maxTotalTokens})`;
            abort.abort();
            break;
          }
        } else if (msg.type === "result") {
          result = msg;
        }
        if (budgetReached) {
          capHit = AUTHOR_BUDGET_EXHAUSTED;
          abort.abort();
          break;
        }
        }
      });
    } catch (error) {
      loopError = error;
    }

    // 6) Summarize usage (authoritative totals from the result message when present).
    // The drain callback mutates this binding, which TypeScript cannot prove
    // across the async function boundary.
    const finalResult = result as Record<string, unknown> | null;
    const rUsage = (finalResult?.usage ?? {}) as Record<string, number>;
    const summed = usageLog.reduce(
      (acc, r) => {
        acc.input_tokens += r.input_tokens;
        acc.output_tokens += r.output_tokens;
        acc.cache_creation_input_tokens += r.cache_creation_input_tokens;
        acc.cache_read_input_tokens += r.cache_read_input_tokens;
        return acc;
      },
      { input_tokens: 0, output_tokens: 0, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 },
    );
    const totals = {
      input_tokens: rUsage.input_tokens ?? summed.input_tokens,
      output_tokens: rUsage.output_tokens ?? summed.output_tokens,
      cache_creation_input_tokens: rUsage.cache_creation_input_tokens ?? summed.cache_creation_input_tokens,
      cache_read_input_tokens: rUsage.cache_read_input_tokens ?? summed.cache_read_input_tokens,
    };
    const modelUsage = (finalResult?.modelUsage ?? {}) as Record<string, unknown>;
    const models = Object.keys(modelUsage).length
      ? Object.keys(modelUsage)
      : [...new Set(usageLog.map((r) => r.model).filter((m): m is string => !!m))];
    this.usageLog = usageLog;
    this.lastRun = {
      turns: typeof finalResult?.num_turns === "number" ? (finalResult.num_turns as number) : turn,
      usage_totals: {
        ...totals,
        total_tokens:
          totals.input_tokens + totals.output_tokens + totals.cache_creation_input_tokens + totals.cache_read_input_tokens,
      },
      total_cost_usd: meter !== null
        // A budgeted run never settles null: metered spend, or 0 when nothing was spent.
        ? (meter.hasObservedSpend() || typeof finalResult?.total_cost_usd === "number"
          ? meter.settleUsd(typeof finalResult?.total_cost_usd === "number"
            ? (finalResult.total_cost_usd as number) : undefined)
          : 0)
        : typeof finalResult?.total_cost_usd === "number" ? (finalResult.total_cost_usd as number) : null,
      models,
      session_id: typeof finalResult?.session_id === "string" ? (finalResult.session_id as string) : null,
      per_turn: usageLog,
      result_subtype: typeof finalResult?.subtype === "string" ? (finalResult.subtype as string) : null,
    };
    // Prompt-cache observability: counts only, one line per author session.
    console.info(`[harness] author usage turns=${this.lastRun.turns} input_tokens=${totals.input_tokens}`
      + ` cache_creation_input_tokens=${totals.cache_creation_input_tokens}`
      + ` cache_read_input_tokens=${totals.cache_read_input_tokens} output_tokens=${totals.output_tokens}`);
    // P4-S2c: every error from here on carries the settled spend (see run()).
    if (isUsdFigure(this.lastRun.total_cost_usd)) spend.costUsd = this.lastRun.total_cost_usd;

    // 6b) Surface a terminal auth / spend-cap failure (usage is now captured above).
    if (loopError) throw loopError;
    if (authFailure)
      throw withFailureCategory(
        new Error(`Agent SDK auth failure: ${authFailure}`),
        authFailure === "billing_error" ? "quota_exhausted" : "auth_failure",
      );
    // The drain callback assigns capHit, which TypeScript cannot see across the closure.
    if ((capHit as string | null) === AUTHOR_BUDGET_EXHAUSTED) {
      throw withAuthorCost(
        markAuthorBudgetExhausted(withFailureCategory(new Error(AUTHOR_BUDGET_EXHAUSTED), "quota_exhausted")),
        this.lastRun.total_cost_usd ?? 0,
      );
    }
    if (capHit) throw withFailureCategory(new Error(capHit), "quota_exhausted");
    // B3 (ADDITIVE): rate-limit terminal, with the retry-after horizon exposed on
    // the instance (lastRateLimit) and named in the thrown error.
    if (rateLimitHit) {
      const retryAfterS =
        rateResetsAtS !== null
          ? Math.max(0, Math.round(rateResetsAtS - Date.now() / 1000))
          : retryDelayMs !== null
            ? Math.round(retryDelayMs / 1000)
            : null;
      this.lastRateLimit = { error: "rate_limit", retry_after_s: retryAfterS };
      throw withFailureCategory(
        new Error(
          `Agent SDK rate limited` +
            (retryAfterS !== null ? ` (retry after ~${retryAfterS}s)` : " (retry horizon unknown)"),
        ),
        "rate_limited",
      );
    }

    // 7) The candidate must be a validated package (defense in depth: re-validate).
    const finalSubmission = candidateSubmission as ToolSubmissionResult | null;
    if (!candidate || !finalSubmission) {
      throw new Error(
        `author session ended without a validated tool (result subtype=${this.lastRun.result_subtype ?? "n/a"}, turns=${turn}).`,
      );
    }
    const finalPkg: ToolPackage = candidate;
    const candidateExecutionReceipt = await runWithinRemainingAuthorDeadline(
      abort,
      authorStartedAt,
      maxWallTimeMs,
      () => completeRequiredBrokerTest(
        finalPkg,
        input.toolset.apsTestRun,
        candidateTest,
        finalSubmission.code,
        abort.signal,
      ),
    );
    const diagnostics = validateToolPackage(finalPkg);
    if (diagnostics.length > 0) {
      throw new Error(`authored tool failed re-validation: ${diagnostics.join("; ")}`);
    }
    return {
      tool: finalPkg,
      code: finalSubmission.code,
      preview: `${finalPkg.kind === "view" ? "View" : "Tool"} "${finalPkg.name}" authored via the Agent SDK (engine_op=${finalPkg.engine_op}); runs zero-LLM at runtime.`,
      files: finalSubmission.files,
      sourceReceipt: finalSubmission.receipt,
      ...(candidateExecutionReceipt
        ? { executionReceipt: candidateExecutionReceipt }
        : {}),
      // A1: surface the REAL self-metered authoring telemetry (turns/tokens/cost/models)
      // from the run just completed, so /author can carry a provenance/telemetry chip.
      // `lastRun` is unconditionally assigned in step 6 above before we reach here.
      telemetry: telemetryFromSummary(this.lastRun!),
    };
  }
}

/**
 * Enforce the broker test as a trusted harness gate even when the model stops
 * after source validation. The model-facing tool remains useful for iterative
 * feedback, but correctness no longer depends on the model choosing to call it.
 */
export async function completeRequiredBrokerTest(
  candidate: ToolPackage,
  apsTestRun: AgentRunInput["toolset"]["apsTestRun"],
  state: AuthorBrokerTestState = emptyBrokerTestState(),
  testSource?: string,
  signal?: AbortSignal,
): Promise<ToolExecutionReceipt | null> {
  if (candidate.kind === "view") return null;
  const finalState = state.attempted
    ? state
    : brokerTestState(await apsTestRun(
        candidate,
        sampleBrokerTestParams(candidate.params),
        testSource,
        signal,
      ));
  if (!finalState.ok) {
    throw new Error(
      `authored tool failed required broker test${finalState.errorCode ? ` (${finalState.errorCode})` : ""}: ${finalState.failureReason ?? "broker test was not accepted"}.`,
    );
  }
  return finalState.receipt;
}

/** Build one small deterministic input that satisfies ordinary authored JSON schemas.
 * The fallback runs only when the model omitted its own broker test, so required
 * fields cannot be left as `{}`. Keep the synthesis bounded and fail closed on
 * exotic schemas instead of guessing an unbounded payload. */
export function sampleBrokerTestParams(schema: unknown): Record<string, unknown> {
  const value = sampleSchemaValue(schema, 0);
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("authored tool params schema must describe an object");
  }
  return value as Record<string, unknown>;
}

function sampleSchemaValue(schema: unknown, depth: number): unknown {
  if (depth > 4 || !schema || typeof schema !== "object" || Array.isArray(schema)) {
    throw new Error("authored tool params schema is not safely sampleable");
  }
  const node = schema as Record<string, unknown>;
  for (const keyword of ["allOf", "anyOf", "oneOf", "not", "if", "then", "else", "$ref", "pattern", "multipleOf"]) {
    if (node[keyword] !== undefined) {
      throw new Error(`authored tool params schema uses unsupported keyword ${keyword}`);
    }
  }
  if (node.const !== undefined && isSampleScalar(node.const)) return node.const;
  if (Array.isArray(node.enum) && node.enum.length > 0 && isSampleScalar(node.enum[0])) {
    return node.enum[0];
  }
  if (Array.isArray(node.examples) && node.examples.length > 0 && isSampleScalar(node.examples[0])) {
    return node.examples[0];
  }
  if (node.default !== undefined && isSampleScalar(node.default)) return node.default;

  const type = typeof node.type === "string" ? node.type : undefined;
  if (type === "object" || node.properties !== undefined) {
    const properties = node.properties;
    if (!properties || typeof properties !== "object" || Array.isArray(properties)) return {};
    if (node.required !== undefined && !Array.isArray(node.required)) {
      throw new Error("authored tool params schema required must be an array");
    }
    const required = (node.required ?? []) as unknown[];
    if (required.some((name) => typeof name !== "string")) {
      throw new Error("authored tool params schema required names must be strings");
    }
    if (required.length > 32) throw new Error("authored tool params schema requires too many fields");
    const result: Record<string, unknown> = Object.create(null) as Record<string, unknown>;
    const requiredNames = new Set(required as string[]);
    for (const name of requiredNames) {
      if (name === "__proto__" || name === "prototype" || name === "constructor") {
        throw new Error("authored tool params schema contains an unsafe required field");
      }
      if (!Object.prototype.hasOwnProperty.call(properties, name)) {
        throw new Error(`authored tool params schema omits required field ${name}`);
      }
      result[name] = sampleSchemaValue((properties as Record<string, unknown>)[name], depth + 1);
    }
    for (const [name, child] of Object.entries(properties)) {
      if (requiredNames.has(name)) continue;
      if (name === "__proto__" || name === "prototype" || name === "constructor") continue;
      if (name === "dry_run") {
        const childNode = schemaNode(child);
        if (childNode.type !== "boolean") {
          throw new Error("authored tool dry_run param must be boolean");
        }
        result[name] = true;
      } else if (schemaNode(child).default !== undefined) {
        result[name] = sampleSchemaValue(child, depth + 1);
      }
    }
    return result;
  }
  if (type === "string") {
    const min = schemaCount(node.minLength, 0, 64, "minLength");
    const max = schemaCount(node.maxLength, 64, 64, "maxLength");
    if (max < min) throw new Error("authored tool params schema has no valid string sample");
    return "sample".padEnd(min, "x").slice(0, max);
  }
  if (type === "integer" || type === "number") {
    return sampleNumber(node, type === "integer");
  }
  if (type === "boolean") return true;
  if (type === "array") {
    const count = schemaCount(node.minItems, 0, 3, "minItems");
    const maxItems = schemaCount(node.maxItems, 3, 3, "maxItems");
    if (maxItems < count) throw new Error("authored tool params schema has no valid array sample");
    if (node.uniqueItems === true && count > 1) {
      throw new Error("authored tool params schema uses unsupported uniqueItems");
    }
    if (count === 0) return [];
    return Array.from({ length: count }, () => sampleSchemaValue(node.items, depth + 1));
  }
  if (type === "null") return null;
  throw new Error("authored tool params schema contains an unsupported required value");
}

function isSampleScalar(value: unknown): value is string | number | boolean | null {
  return value === null
    || typeof value === "string"
    || typeof value === "boolean"
    || (typeof value === "number" && Number.isFinite(value));
}

function schemaNode(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("authored tool params schema is not safely sampleable");
  }
  return value as Record<string, unknown>;
}

function schemaCount(value: unknown, fallback: number, cap: number, keyword: string): number {
  if (value === undefined) return fallback;
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || value > cap) {
    throw new Error(`authored tool params schema ${keyword} is outside the safe bound`);
  }
  return value;
}

function sampleNumber(node: Record<string, unknown>, integer: boolean): number {
  for (const keyword of ["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"]) {
    const value = node[keyword];
    if (value !== undefined && (typeof value !== "number" || !Number.isFinite(value))) {
      throw new Error(`authored tool params schema ${keyword} must be finite`);
    }
  }
  const minimum = node.minimum as number | undefined;
  const maximum = node.maximum as number | undefined;
  const exclusiveMinimum = node.exclusiveMinimum as number | undefined;
  const exclusiveMaximum = node.exclusiveMaximum as number | undefined;
  if (integer) {
    const lower = Math.max(
      minimum === undefined ? Number.MIN_SAFE_INTEGER : Math.ceil(minimum),
      exclusiveMinimum === undefined ? Number.MIN_SAFE_INTEGER : Math.floor(exclusiveMinimum) + 1,
    );
    const upper = Math.min(
      maximum === undefined ? Number.MAX_SAFE_INTEGER : Math.floor(maximum),
      exclusiveMaximum === undefined ? Number.MAX_SAFE_INTEGER : Math.ceil(exclusiveMaximum) - 1,
    );
    const value = Math.max(lower, Math.min(1, upper));
    if (!Number.isSafeInteger(value) || lower > upper) {
      throw new Error("authored tool params schema has no safe integer sample");
    }
    return value;
  }
  const candidates = [
    1,
    minimum,
    exclusiveMinimum === undefined ? undefined : exclusiveMinimum + Math.max(1, Math.abs(exclusiveMinimum) * 0.01),
    maximum,
    exclusiveMaximum === undefined ? undefined : exclusiveMaximum - Math.max(1, Math.abs(exclusiveMaximum) * 0.01),
  ].filter((value): value is number => typeof value === "number" && Number.isFinite(value));
  const value = candidates.find((candidate) =>
    (minimum === undefined || candidate >= minimum)
    && (maximum === undefined || candidate <= maximum)
    && (exclusiveMinimum === undefined || candidate > exclusiveMinimum)
    && (exclusiveMaximum === undefined || candidate < exclusiveMaximum));
  if (value === undefined) throw new Error("authored tool params schema has no finite numeric sample");
  return value;
}

/**
 * Project the runner's self-metered {@link RunUsageSummary} into the additive
 * {@link AuthorTelemetry} surfaced on the /author response. Absent-safe: a dimension
 * the SDK did not report is OMITTED (never a fabricated 0/null) — `total_cost_usd` is
 * dropped when the SDK gave no cost, and `models` is dropped when empty.
 */
function telemetryFromSummary(summary: RunUsageSummary): AuthorTelemetry {
  const t: AuthorTelemetry = {
    turns: summary.turns,
    input_tokens: summary.usage_totals.input_tokens,
    output_tokens: summary.usage_totals.output_tokens,
    // Settled by authorGrantSettlement: cache tokens must reach the grant charge.
    cache_creation_input_tokens: summary.usage_totals.cache_creation_input_tokens,
    cache_read_input_tokens: summary.usage_totals.cache_read_input_tokens,
  };
  if (typeof summary.total_cost_usd === "number") t.total_cost_usd = summary.total_cost_usd;
  // Money path: with no SDK or metered figure, charge the stepUnits list-price estimate
  // (cache writes 1.25x, reads 0.1x input) so a run with usage is never charged nothing.
  else if (summary.per_turn.length > 0) {
    t.total_cost_usd = estimateStepsUsd(summary.per_turn.map((step) => ({
      usage: step as unknown as Record<string, unknown>, model: step.model,
    })));
  }
  if (summary.models.length > 0) t.models = summary.models;
  return t;
}
