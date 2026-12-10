/**
 * REAL ConverseRunner - the Agent SDK loop boundary for the sessions/turn-engine wire
 * (leaf-backend-gaps.md §2.1, ports/converse.ts FROZEN). This is the riskiest lane in
 * the sessions build: everything else (turn engine, store, approvals router) runs
 * against a scripted fake; this file is what eventually talks to the real SDK.
 * Standard services mount only through trusted product authority and the contained
 * facade. Raw remote MCP configuration is never accepted by this runner.
 *
 * === SDK reality, read from node_modules/@anthropic-ai/claude-agent-sdk/*.d.ts
 * (v0.3.214) before writing a line of mapping code below - not assumed ===
 *
 *  - `query({prompt, options}): Query` where `Query extends AsyncGenerator<SDKMessage,
 *    void>` - a big discriminated union. The subset this runner cares about:
 *
 *      SDKAssistantMessage  { type:'assistant', message: BetaMessage, error?:
 *        SDKAssistantMessageError }
 *        `message.content: BetaContentBlock[]` - the two block kinds we act on:
 *          BetaTextBlock    { type:'text', text: string }
 *          BetaToolUseBlock { type:'tool_use', id: string, name: string, input: unknown }
 *        `message.usage` carries the per-turn token counts (same shape AgentSdkRunner
 *        already meters from).
 *
 *      SDKUserMessage { type:'user', message: MessageParam }
 *        This is how a tool's result comes back through the SAME async iterable (the
 *        SDK internally appends it as a "user" turn before continuing). Its
 *        `message.content` MAY be an array containing a tool_result block:
 *          BetaToolResultBlockParam { type:'tool_result', tool_use_id: string,
 *            content?: string | Array<{type:'text', text:string, ...}>, is_error?: bool }
 *        Crucially the block carries `tool_use_id`, never the tool NAME - the name has
 *        to be correlated back to the earlier `tool_use` block's `id`. Hence
 *        `mapSdkMessage`'s second (mutable, caller-owned) `toolUseNames` argument.
 *
 *      SDKResultMessage = SDKResultSuccess | SDKResultError
 *        Both variants carry `subtype`, `usage: NonNullableUsage`, `total_cost_usd:
 *        number`, `stop_reason: string | null`; the error variant adds `errors:
 *        string[]`. `subtype` is one of 'success' | 'error_max_turns' |
 *        'error_max_budget_usd' | 'error_during_execution' |
 *        'error_max_structured_output_retries'. This is the ONE terminal message the
 *        SDK is documented to always eventually produce for a completed (non-aborted)
 *        turn - `stopReasonFromResult` below classifies it into our wire StopReason.
 *
 *      SDKPartialAssistantMessage { type:'stream_event', event: BetaRawMessageStreamEvent }
 *        Only emitted when `Options.includePartialMessages` is set. This runner does
 *        NOT set it (keeps the loop simple and matches AgentSdkRunner's precedent), so
 *        true token-level streaming is never surfaced here - `mapSdkMessage` therefore
 *        CHUNKS each finished assistant text block into synthetic `text_delta` events
 *        instead of relaying a single big block (a real client still gets a "typing"
 *        stream, just coarser-grained than true SDK streaming would give).
 *
 *  - `CanUseTool = (toolName, input, options) => Promise<PermissionResult | null>`,
 *    `PermissionResult = {behavior:'allow', updatedInput?, ...} | {behavior:'deny',
 *    message, interrupt?, ...}` - confirms the `{behavior:'allow'|'deny', ...}` shape
 *    AgentSdkRunner.ts:334-340 already uses. `toolName` for an SDK-MCP-server-defined
 *    tool arrives PREFIXED (`mcp__<server>__<tool>`); this runner strips that prefix
 *    before it ever reaches a wire event or the `approvalTools` allow-list.
 *
 * The SDK (and zod) are loaded via a NON-LITERAL dynamic import, same discipline as
 * AgentSdkRunner.ts, so `tsc --noEmit` over src/ never has to load their (huge) type
 * graphs and this file compiles without `npm i @anthropic-ai/claude-agent-sdk` too.
 *
 * === What is genuinely gated behind the live SDK (untested here by design) ===
 * `mapSdkMessage` (+ its small pure helpers) is the CORE, exhaustively fixture-tested
 * by test/turnMapping.test.ts - zero SDK/network calls. `AgentSdkTurnRunner.runTurn`
 * wires that pure mapper to a real `sdk.query()` session; per the lane brief ("you gate
 * only the final live smoke") it is exercised by a live smoke test elsewhere, never by
 * this hermetic suite - invoking it here would spend real LLM credit.
 */

import { randomUUID } from "node:crypto";
import type {
  AgentGrant,
  BrokerApsClient,
  ConverseRunner,
  ConverseRunOptions,
  ConverseTurnInput,
  HarnessTurnEvent,
  OAuthGrantProvider,
  ResultEnvelope,
  StopReason,
  TenantRepoProvider,
} from "../index.js";
import { buildScrubbedEnv } from "./agentSdkRunner.js";
import { composeRunnerCapabilities, type RunnerServicesAttachment } from "./runnerCapabilities.js";
import { RUNNER_CAPABILITY_PROFILES, type RunnerCapabilityProfile } from "./standardServices.js";
import { createStandardServicesFacade } from "./standardServicesFacade.js";
import {
  resolveStandardServicesSession,
  snapshotTrustedStandardServicesContext,
} from "./standardServicesRuntime.js";
import type {
  StandardServicesResolver,
  TrustedStandardServicesContext,
} from "./standardServicesRuntime.js";
import { findTool } from "../../registry/registerTool.js";
import { grantSecrets, redactSecrets } from "../../redact.js";
import { GrantRequiredError } from "./oauthGrantProvider.js";
import { reasoningOptions, type ReasoningId } from "../modelAllowlist.js";

// --------------------------------------------------------------------------- //
// Minimal local views of the SDK / zod surfaces this file relies on (documented above,
// not exhaustive). Kept local, same as AgentSdkRunner.ts, so tsc never typechecks
// against the real .d.ts graph.
// --------------------------------------------------------------------------- //
type CallToolResult = { content: Array<{ type: "text"; text: string }>; isError?: boolean };
interface SdkModule {
  query(args: { prompt: string | AsyncIterable<unknown>; options: Record<string, unknown> }): AsyncIterable<unknown>;
  createSdkMcpServer(opts: Record<string, unknown>): unknown;
  tool(
    name: string,
    description: string,
    inputSchema: Record<string, unknown>,
    handler: (args: Record<string, unknown>, extra: unknown) => Promise<CallToolResult>,
  ): unknown;
}
type Z = {
  optional(): Z;
  min(count: number): Z;
  max(count: number): Z;
};
interface ZodModule {
  z: {
    string(): Z;
    number(): Z;
    boolean(): Z;
    unknown(): Z;
    enum(values: readonly string[]): Z;
    record(inner: unknown): Z;
    array(schema: unknown): Z;
    object(shape: Record<string, unknown>): Z;
    [k: string]: unknown;
  };
}

/** Non-literal dynamic import so tsc treats the module as `any` (compiles w/o it). */
function dynImport(parts: string[]): Promise<unknown> {
  return import(parts.join("/"));
}

// =========================================================================== //
// PURE mapping: one raw SDK message -> zero or more wire HarnessTurnEvents.
//
// "Pure" here means: no I/O, no module-level mutable state, deterministic given its
// arguments. The one piece of cross-message state a converse turn genuinely needs -
// which tool NAME a later tool_result's `tool_use_id` belongs to - is threaded through
// explicitly as the second argument (a Map the CALLER owns for the lifetime of one
// turn) rather than hidden behind a closure, so every case is independently
// constructible and assertable in a test.
// =========================================================================== //

const TEXT_DELTA_CHUNK_CHARS = 48;
const ARGS_SUMMARY_MAX_CHARS = 300;
const RESULT_SUMMARY_MAX_CHARS = 500;

/** Assistant-turn error codes that map onto a specific wire StopReason instead of a
 *  generic `error` event (SDKAssistantMessageError, sdk.d.ts:2866). */
const RATE_LIMIT_ASSISTANT_ERRORS = new Set(["rate_limit", "overloaded"]);
const QUOTA_ASSISTANT_ERRORS = new Set(["billing_error"]);
const PUBLIC_ASSISTANT_ERRORS = new Set([
  "authentication_failed",
  "oauth_org_not_allowed",
  "invalid_request",
  "model_not_found",
  "server_error",
  "unknown",
  "max_output_tokens",
]);

/**
 * Split `text` into ordered chunks whose concatenation reconstructs it EXACTLY
 * (round-trips - see test/turnMapping.test.ts). Breaks on the last whitespace at or
 * before the chunk boundary when one exists, else hard-cuts, so a client rendering
 * each chunk as it arrives sees a natural word-at-a-time "typing" effect. Empty input
 * yields zero chunks (no empty `text_delta` is ever emitted).
 */
export function chunkText(text: string): string[] {
  if (!text) return [];
  const chunks: string[] = [];
  let rest = text;
  while (rest.length > TEXT_DELTA_CHUNK_CHARS) {
    let cut = rest.lastIndexOf(" ", TEXT_DELTA_CHUNK_CHARS);
    if (cut <= 0) cut = TEXT_DELTA_CHUNK_CHARS;
    chunks.push(rest.slice(0, cut));
    rest = rest.slice(cut);
  }
  if (rest.length) chunks.push(rest);
  return chunks;
}

/** Short, log/UI-friendly rendering of a tool_use block's `input` for `args_summary`. */
export function summarizeArgs(input: unknown): string {
  let text: string;
  try {
    text = JSON.stringify(input) ?? "null";
  } catch {
    text = String(input);
  }
  return text.length > ARGS_SUMMARY_MAX_CHARS
    ? `${text.slice(0, ARGS_SUMMARY_MAX_CHARS)}… (truncated)`
    : text;
}

/** Flatten a tool_result block's `content` (string, or array of {text} blocks per
 *  BetaToolResultBlockParam) into one short human-readable summary string. */
export function summarizeToolResultContent(content: unknown): string {
  let text: string;
  if (typeof content === "string") {
    text = content;
  } else if (Array.isArray(content)) {
    text = content
      .map((b) => {
        const block = b as Record<string, unknown>;
        return typeof block.text === "string" ? block.text : "";
      })
      .filter((s) => s.length > 0)
      .join("\n");
  } else {
    text = "";
  }
  return text.length > RESULT_SUMMARY_MAX_CHARS
    ? `${text.slice(0, RESULT_SUMMARY_MAX_CHARS)}… (truncated)`
    : text;
}

/** Classify a terminal SDKResultMessage into the wire StopReason enum. */
export function stopReasonFromResult(result: Record<string, unknown>): StopReason {
  const subtype = result.subtype;
  if (subtype === "success") return "end_turn";
  if (
    subtype === "error_max_turns" ||
    subtype === "error_max_budget_usd" ||
    subtype === "error_max_structured_output_retries"
  ) {
    return "cap_hit";
  }
  const errs = Array.isArray(result.errors) ? (result.errors as unknown[]).join(" ") : "";
  const stop = typeof result.stop_reason === "string" ? result.stop_reason : "";
  const haystack = `${errs} ${stop}`.toLowerCase();
  if (/rate.?limit|\b429\b|overloaded/.test(haystack)) return "llm_rate_limited";
  if (/quota|credit|billing/.test(haystack)) return "llm_quota_exhausted";
  return "error";
}

function mapAssistant(msg: Record<string, unknown>, toolUseNames: Map<string, string>): HarnessTurnEvent[] {
  const err = msg.error;
  if (err !== undefined) {
    if (typeof err === "string" && RATE_LIMIT_ASSISTANT_ERRORS.has(err)) {
      return [{ type: "turn_complete", data: { stop_reason: "llm_rate_limited" } }];
    }
    if (typeof err === "string" && QUOTA_ASSISTANT_ERRORS.has(err)) {
      return [{ type: "turn_complete", data: { stop_reason: "llm_quota_exhausted" } }];
    }
    const errorCode = typeof err === "string" && PUBLIC_ASSISTANT_ERRORS.has(err)
      ? err
      : "agent_sdk_turn_failed";
    return [
      { type: "error", data: { error: { error_code: errorCode, message: "Agent SDK turn failed." } } },
      { type: "turn_complete", data: { stop_reason: "error" } },
    ];
  }

  const message = (msg.message ?? {}) as Record<string, unknown>;
  const content = Array.isArray(message.content) ? (message.content as unknown[]) : [];
  const events: HarnessTurnEvent[] = [];
  for (const raw of content) {
    const block = raw as Record<string, unknown>;
    if (block.type === "text" && typeof block.text === "string") {
      for (const chunk of chunkText(block.text)) {
        events.push({ type: "text_delta", data: { text: chunk } });
      }
    } else if (block.type === "tool_use" && typeof block.id === "string" && typeof block.name === "string") {
      toolUseNames.set(block.id, block.name);
      events.push({ type: "tool_call", data: { tool: block.name, args_summary: summarizeArgs(block.input) } });
    }
    // Other block kinds (thinking, server_tool_use, ...) carry no event in the frozen
    // 9-type ConverseRunner set - intentionally dropped.
  }
  return events;
}

function mapUser(msg: Record<string, unknown>, toolUseNames: Map<string, string>): HarnessTurnEvent[] {
  const message = (msg.message ?? {}) as Record<string, unknown>;
  const content = message.content;
  if (!Array.isArray(content)) return [];
  const events: HarnessTurnEvent[] = [];
  for (const raw of content) {
    const block = raw as Record<string, unknown>;
    if (block.type !== "tool_result") continue;
    const toolUseId = typeof block.tool_use_id === "string" ? block.tool_use_id : "";
    const tool = toolUseNames.get(toolUseId) ?? "unknown";
    const ok = block.is_error !== true;
    events.push({ type: "tool_result", data: { tool, ok, summary: summarizeToolResultContent(block.content) } });
  }
  return events;
}

function mapResult(msg: Record<string, unknown>): HarnessTurnEvent[] {
  const usage = (msg.usage ?? {}) as Record<string, number>;
  // Cost-relevant tokens = input + output + cache_creation, EXCLUDING cache_read - same
  // arithmetic AgentSdkRunner.ts:354-384 uses for its spend-cap accounting.
  const cost_tokens =
    (usage.input_tokens ?? 0) + (usage.output_tokens ?? 0) + (usage.cache_creation_input_tokens ?? 0);
  const usageData: Record<string, unknown> = { cost_tokens };
  if (typeof msg.total_cost_usd === "number") usageData.total_cost_usd = msg.total_cost_usd;
  return [
    { type: "turn_usage", data: usageData },
    { type: "turn_complete", data: { stop_reason: stopReasonFromResult(msg) } },
  ];
}

// --------------------------------------------------------------------------- //
// Per-turn USD budget (P4-S2). The SDK reports total_cost_usd only on the terminal
// result message, so the running total inside a turn is ESTIMATED from each assistant
// step's usage x a list-price table. Unknown or absent models price at the most
// expensive family so the estimate over-counts (fails closed), never under-counts.
// --------------------------------------------------------------------------- //

/** USD per million tokens: input, output; cache writes 1.25x input, cache reads 0.1x. */
export const MODEL_USD_PER_MTOK: Readonly<Record<"haiku" | "sonnet" | "opus", { input: number; output: number }>> =
  Object.freeze({
    haiku: Object.freeze({ input: 1, output: 5 }),
    sonnet: Object.freeze({ input: 3, output: 15 }),
    opus: Object.freeze({ input: 15, output: 75 }),
  });

function modelPrice(model: string | undefined): { input: number; output: number } {
  if (typeof model === "string" && model.includes("haiku")) return MODEL_USD_PER_MTOK.haiku;
  if (typeof model === "string" && model.includes("sonnet")) return MODEL_USD_PER_MTOK.sonnet;
  return MODEL_USD_PER_MTOK.opus;
}

/** Estimated USD for one step's usage block. Non-finite or negative counts read as 0. */
export function estimateStepUsd(usage: Record<string, unknown>, model: string | undefined): number {
  const n = (key: string): number => {
    const v = usage[key];
    return typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0;
  };
  const price = modelPrice(model);
  return (
    n("input_tokens") * price.input
    + n("output_tokens") * price.output
    + n("cache_creation_input_tokens") * price.input * 1.25
    + n("cache_read_input_tokens") * price.input * 0.1
  ) / 1_000_000;
}

/** A valid per-turn budget is a finite number > 0; anything else is no budget. */
export function isTurnBudgetUsd(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

// Budget arithmetic in INTEGER units of 1e-8 USD (BigInt), so no float ever accumulates:
// whole-USD-per-MTok prices make 1 USD/MTok exactly 100 units per token. Budgets floor,
// costs ceil (fails closed); an unparseable figure throws.
const BUDGET_UNIT_DIGITS = 8;

/** A JSON-carried USD figure to units via its shortest decimal form (never the float's binary expansion). */
function usdToBudgetUnits(usd: number, mode: "floor" | "ceil"): bigint {
  const m = Number.isFinite(usd) && usd >= 0 ? /^(\d+)(?:\.(\d+))?(?:e([+-]\d+))?$/.exec(String(usd)) : null;
  if (!m) throw new Error("agent_sdk_turn_budget_invalid");
  const frac = m[2] ?? "";
  const mantissa = BigInt(m[1] + frac);
  const shift = Number(m[3] ?? 0) + BUDGET_UNIT_DIGITS - frac.length;
  if (shift >= 0) return mantissa * 10n ** BigInt(shift);
  const div = 10n ** BigInt(-shift);
  const q = mantissa / div;
  return mode === "ceil" && q * div !== mantissa ? q + 1n : q;
}

/** Units to a wire USD number, rounded UP to the whole micro-dollar. */
function budgetUnitsToUsd(units: bigint): number {
  return Number((units + 99n) / 100n) / 1_000_000;
}

/** estimateStepUsd in integer units; token counts ceil, so the estimate never under-counts. */
function estimateStepUnits(usage: Record<string, unknown>, model: string | undefined): bigint {
  const price = modelPrice(model);
  if (!Number.isSafeInteger(price.input) || !Number.isSafeInteger(price.output)) {
    throw new Error("agent_sdk_turn_budget_price_invalid");
  }
  const n = (key: string): bigint => {
    const v = usage[key];
    return typeof v === "number" && Number.isFinite(v) && v > 0 ? BigInt(Math.ceil(v)) : 0n;
  };
  const input = BigInt(price.input);
  return n("input_tokens") * input * 100n
    + n("output_tokens") * BigInt(price.output) * 100n
    + n("cache_creation_input_tokens") * input * 125n
    + n("cache_read_input_tokens") * input * 10n;
}

/**
 * Map ONE raw SDK message to zero or more wire events. `toolUseNames` is the running
 * tool_use_id -> tool_name correlation table for THIS turn; pass the SAME Map instance
 * across every message of one turn (a fresh Map per turn - never module-level state).
 * Unrecognized/irrelevant SDK message types (system/*, tool_progress, stream_event,
 * auth_status, ...) map to `[]` - a forward-compatible no-op, not an error.
 */
export function mapSdkMessage(raw: unknown, toolUseNames: Map<string, string> = new Map()): HarnessTurnEvent[] {
  const msg = raw as Record<string, unknown> | null | undefined;
  if (!msg || typeof msg !== "object") return [];
  switch (msg.type) {
    case "assistant":
      return mapAssistant(msg, toolUseNames);
    case "user":
      return mapUser(msg, toolUseNames);
    case "result":
      return mapResult(msg);
    default:
      return [];
  }
}

// =========================================================================== //
// The real runner. Hermetic SDK seams verify composition without LLM credit or
// network access; live SDK behavior remains covered by the separate smoke gate.
// =========================================================================== //

export const MCP_SERVER_NAME = "converse";
const MCP_TOOL_PREFIX = `mcp__${MCP_SERVER_NAME}__`;
const APS_TEST_RUN_TOOL = "aps_test_run";
const APS_TEST_RUN_MCP_NAME = `${MCP_TOOL_PREFIX}${APS_TEST_RUN_TOOL}`;
const ASK_USER_TOOL = "ask_user";
const ASK_USER_MCP_NAME = `${MCP_TOOL_PREFIX}${ASK_USER_TOOL}`;
// Exact local MCP tool names that may bypass the tenant read-only denial. The
// question tool only emits a transcript event, spends nothing, and mutates nothing.
const LOCAL_MCP_TOOL_ALLOWLIST = new Set([APS_TEST_RUN_MCP_NAME, ASK_USER_MCP_NAME]);
const LEGACY_CONVERSE_PROFILE: RunnerCapabilityProfile = {
  ...RUNNER_CAPABILITY_PROFILES.spine,
  private_mcp_servers: [MCP_SERVER_NAME],
};

/** Tools that mutate/spend real resources and therefore require operator approval
 *  before they run (leaf-backend-gaps.md §2.1: "aps_test_run / anything mutating"). */
const DEFAULT_APPROVAL_TOOLS = new Set<string>([APS_TEST_RUN_TOOL]);

function bareToolName(name: string): string {
  return name.startsWith(MCP_TOOL_PREFIX) ? name.slice(MCP_TOOL_PREFIX.length) : name;
}

/** Remote MCP tool names are never auto-approved. They follow the same
 * confirmation envelope as the existing write/spend wrapper. */
export function requiresToolConfirmation(toolName: string, approvalTools: Set<string>): boolean {
  return approvalTools.has(bareToolName(toolName))
    || (toolName.startsWith("mcp__") && toolName !== ASK_USER_MCP_NAME);
}

const TENANT_MCP_TOOL_DENIAL = "untrusted MCP tools are not permitted; use the contained standard-services facade";

/** Preserve the legacy exported guard while refusing every unknown MCP server. */
export function tenantMcpToolDenial(toolName: string): { behavior: "deny"; message: string } | null {
  return toolName.startsWith("mcp__") && !LOCAL_MCP_TOOL_ALLOWLIST.has(toolName)
    ? { behavior: "deny", message: TENANT_MCP_TOOL_DENIAL }
    : null;
}

/** Parse the wrapper's `params_json` field (see makeApsTestRun / apsTestRun.ts: the
 *  inner target tool's params travel inside `aps_test_run`'s call args as a JSON
 *  string, not as the wrapper's own params). Malformed/absent -> {}, never throws. */
function parseWrapperParams(paramsJson: unknown): Record<string, unknown> {
  if (typeof paramsJson !== "string" || !paramsJson.trim()) return {};
  try {
    return JSON.parse(paramsJson) as Record<string, unknown>;
  } catch {
    return {};
  }
}

/** Resolve the ACTUAL target tool + params from the `aps_test_run` wrapper's own call
 *  args (`inp: {tool, params_json}` - see apsTestRun.ts). Used both when the interception
 *  in `canUseTool` records the proposal (FINDING 2: the proposal must carry the target,
 *  not the wrapper, or resume looks up "aps_test_run" in the tenant registry and fails
 *  to find it) and by the `aps_test_run` handler itself. Exported standalone (pure, no
 *  SDK dependency) so the hermetic suite can assert the interception logic directly. */
export function resolveWrapperTarget(
  bareWrapperName: string,
  inp: Record<string, unknown>,
): { tool: string; params: Record<string, unknown> } {
  const targetTool = typeof inp.tool === "string" && inp.tool.trim() ? inp.tool : undefined;
  return { tool: targetTool ?? bareWrapperName, params: parseWrapperParams(inp.params_json) };
}

type AskUserOption = { label: string; description?: string };

const MAX_QUESTION_CHARS = 500;
const MAX_OPTION_LABEL_CHARS = 120;
const MAX_OPTION_DESCRIPTION_CHARS = 300;
const INVALID_QUESTION_MESSAGE = "Questions must have a non-empty prompt of at most 500 characters, with 2 to 6 unpadded labels of at most 120 characters and optional descriptions of at most 300 characters.";
const ONE_QUESTION_PER_TURN_MESSAGE = "one question per turn; end your turn and wait for the answer";

/** Validate the bounded, display-only payload before it reaches the transcript. */
export function askUserEvent(args: Record<string, unknown>, questionId: string = randomUUID()): HarnessTurnEvent | null {
  if (typeof args.question !== "string" || !args.question.trim() || args.question.length > MAX_QUESTION_CHARS || !Array.isArray(args.options)
    || args.options.length < 2 || args.options.length > 6) return null;
  const options: AskUserOption[] = [];
  for (const raw of args.options) {
    const option = raw as Record<string, unknown> | null;
    if (!option || typeof option.label !== "string" || !option.label.trim()
      || option.label !== option.label.trim() || option.label.length > MAX_OPTION_LABEL_CHARS
      || (option.description !== undefined && (typeof option.description !== "string"
        || option.description.length > MAX_OPTION_DESCRIPTION_CHARS))) return null;
    options.push({ label: option.label, ...(typeof option.description === "string" ? { description: option.description } : {}) });
  }
  return { type: "question_required", data: { question_id: questionId, question: args.question, options } };
}

/** Build the per-turn ask_user handler. Its closure keeps successful questions to one per turn. */
export function createAskUserHandler(
  pending: HarnessTurnEvent[],
  questionId: () => string = randomUUID,
): (args: Record<string, unknown>) => Promise<CallToolResult> {
  let asked = false;
  return async (args): Promise<CallToolResult> => {
    if (asked) {
      return { content: [{ type: "text", text: ONE_QUESTION_PER_TURN_MESSAGE }], isError: true };
    }
    const event = askUserEvent(args, questionId());
    if (!event) {
      return { content: [{ type: "text", text: INVALID_QUESTION_MESSAGE }], isError: true };
    }
    asked = true;
    pending.push(event);
    return { content: [{ type: "text", text: "The question was presented. End your turn. The user's choice arrives as their next message." }] };
  };
}

/** Rewrite an event's `data.tool` from the wire-prefixed MCP name to the bare tool
 *  name a client should render (mapSdkMessage itself stays server-name-agnostic). */
function debarify(ev: HarnessTurnEvent): HarnessTurnEvent {
  if ((ev.type === "tool_call" || ev.type === "tool_result") && typeof ev.data.tool === "string") {
    return { ...ev, data: { ...ev.data, tool: bareToolName(ev.data.tool) } };
  }
  return ev;
}

type ConfirmProposal = NonNullable<ConverseTurnInput["confirm"]>["proposal"];

export interface AgentSdkTurnRunnerPorts {
  oauth: OAuthGrantProvider;
  tenantRepo: TenantRepoProvider;
  broker: BrokerApsClient;
}

export interface AgentSdkTurnRunnerOptions {
  /** undefined => the SDK/account default model. */
  model?: string;
  /** Spend cap: abort past this many SDK-internal assistant turns within ONE converse turn. */
  maxTurns?: number;
  /** Spend cap: abort past this many cost-relevant tokens within ONE converse turn. */
  maxTotalTokens?: number;
  /** Bare tool names that require operator confirmation before they run. Defaults to
   *  {"aps_test_run"}. */
  approvalTools?: Set<string>;
  /** Product-wide trusted resolver. No environment or filesystem bridge is read. */
  standardServicesResolver?: StandardServicesResolver;
  /** Test seams. Production loads the installed Agent SDK and zod. */
  sdkImport?: () => Promise<unknown>;
  zodImport?: () => Promise<unknown>;
}

type CanUseTool = (
  toolName: string,
  input: Record<string, unknown>,
) => Promise<{ behavior: string; message?: string; interrupt?: boolean; updatedInput?: Record<string, unknown> }>;

export interface BuildTurnOptionsInput {
  childEnv: NodeJS.ProcessEnv;
  model: string | undefined;
  reasoning_id?: ReasoningId;
  maxTurns: number;
  abortController: AbortController;
  server: unknown;
  services?: RunnerServicesAttachment;
  canUseTool: CanUseTool;
  planFirst?: boolean;
}

/** Assemble SDK options in one testable place from private and contained servers. */
export function buildTurnOptions(input: BuildTurnOptionsInput): Record<string, unknown> {
  const selection = input.model === undefined && input.reasoning_id === undefined
    ? {} : reasoningOptions(input.model, input.reasoning_id);
  const composition = composeRunnerCapabilities({
    profile: LEGACY_CONVERSE_PROFILE,
    private_mcp_servers: { [MCP_SERVER_NAME]: input.server },
    ...(input.services ? { services: input.services } : {}),
  });
  return {
    env: input.childEnv,
    model: input.model,
    ...selection,
    maxTurns: input.maxTurns,
    settingSources: [],
    permissionMode: "default",
    abortController: input.abortController,
    mcpServers: composition.mcpServers,
    // Skills reach the model through the SDK's own `skills` option, which enables the
    // Skill tool itself. This allowlist remains the existing APS MCP tool only —
    // EXCEPT under plan_first, where it is EMPTY: the SDK auto-approves
    // allowlisted names before canUseTool runs, so emptying the list is the only
    // way the APS tool reaches the confirmation lifecycle. Safe because the
    // tenant-denial exemption (LOCAL_MCP_TOOL_ALLOWLIST) is derived from the
    // CONSTANTS, not this array — the APS tool confirms rather than being
    // denied. plan_first only ever narrows.
    allowedTools: input.planFirst ? [] : [APS_TEST_RUN_MCP_NAME],
    canUseTool: input.canUseTool,
  };
}

function summarizeEnvelope(envelope: ResultEnvelope): string {
  if (envelope.ok) {
    const text = JSON.stringify(envelope.result ?? {});
    return text.length > RESULT_SUMMARY_MAX_CHARS ? `${text.slice(0, RESULT_SUMMARY_MAX_CHARS)}… (truncated)` : text;
  }
  // The broker detail and error code are untrusted remote text. The legacy
  // transcript needs only the stable failure state, not a credential-bearing
  // backend diagnostic.
  return "the tool run failed.";
}

const STABLE_RUNNER_ERRORS = new Set([
  "agent_sdk_turn_broker_failed",
  "agent_sdk_turn_failed",
  "agent_sdk_turn_input_invalid",
  "agent_sdk_turn_oauth_failed",
  "agent_sdk_turn_query_failed",
  "agent_sdk_turn_sdk_setup_failed",
  "standard_services_attachment_expired",
  "standard_services_attachment_identity_mismatch",
  "standard_services_attachment_incomplete",
  "standard_services_context_invalid",
  "standard_services_context_required",
  "standard_services_context_turn_mismatch",
  "standard_services_resolver_setup_failed",
]);
const TRUSTED_CONTEXT_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$/;

function isStableRunnerError(message: string): boolean {
  return STABLE_RUNNER_ERRORS.has(message);
}

function safeErrorMessage(error: unknown): string | undefined {
  try {
    if (!(error instanceof Error)) return undefined;
    const descriptor = Object.getOwnPropertyDescriptor(error, "message");
    return descriptor && "value" in descriptor && typeof descriptor.value === "string"
      ? descriptor.value
      : undefined;
  } catch {
    return undefined;
  }
}

function cleanError(code: string): Error {
  const error = new Error(code);
  error.stack = `${error.name}: ${code}`;
  return error;
}

function stageError(error: unknown, fallback: string): Error {
  const message = safeErrorMessage(error);
  return new Error(message !== undefined && isStableRunnerError(message) ? message : fallback);
}

function publicRunnerError(error: unknown, grant: AgentGrant): Error {
  const raw = safeErrorMessage(error) ?? "";
  // Exact allowlisted codes are public protocol values. Check them before the
  // token-shaped fallback pass, which would otherwise redact a long underscore
  // code as if it were a credential.
  const scrubbed = redactSecrets(raw, grantSecrets(grant));
  const message = isStableRunnerError(raw)
    ? raw
    : isStableRunnerError(scrubbed) ? scrubbed : "agent_sdk_turn_failed";
  const wrapped = new Error(message);
  wrapped.stack = `${wrapped.name}: ${message}`;
  return wrapped;
}

function isRecognizedGrantRequired(error: unknown, tenantId: string): boolean {
  try {
    if (!(error instanceof GrantRequiredError)) return false;
    if (Object.getPrototypeOf(error) !== GrantRequiredError.prototype) return false;
    const tenant = Object.getOwnPropertyDescriptor(error, "tenantId");
    const marker = Object.getOwnPropertyDescriptor(error, "grantRequired");
    return tenant?.value === tenantId && marker?.value === true;
  } catch {
    return false;
  }
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function isJsonBinding(value: unknown, seen: Set<unknown> = new Set()): boolean {
  if (value === null || typeof value === "string" || typeof value === "boolean") return true;
  if (typeof value === "number") return Number.isFinite(value);
  if (typeof value !== "object" || seen.has(value)) return false;
  seen.add(value);
  const valid = Array.isArray(value)
    ? value.every((item) => isJsonBinding(item, seen))
    : isPlainRecord(value) && Object.values(value).every((item) => isJsonBinding(item, seen));
  seen.delete(value);
  return valid;
}

function deepFreeze<T>(value: T, seen: Set<unknown> = new Set()): T {
  if (!value || typeof value !== "object" || seen.has(value)) return value;
  seen.add(value);
  for (const nested of Object.values(value as Record<string, unknown>)) deepFreeze(nested, seen);
  return Object.freeze(value);
}

/** The optional per-turn USD budget rides the turn input as `budget_usd` (additive wire
 *  field, validated at the HTTP boundary and again in snapshotTurnInput). */
function turnBudgetOf(input: ConverseTurnInput): unknown {
  return (input as ConverseTurnInput & { budget_usd?: unknown }).budget_usd;
}

function snapshotTurnInput(input: ConverseTurnInput): ConverseTurnInput {
  let snapshot: ConverseTurnInput;
  try {
    snapshot = structuredClone(input);
  } catch {
    throw cleanError("agent_sdk_turn_input_invalid");
  }
  const ids = [snapshot.tenant_id, snapshot.session_id, snapshot.turn_id, snapshot.drawing_id];
  const messagesValid = Array.isArray(snapshot.messages) && snapshot.messages.every((message) => (
    isPlainRecord(message)
    && (message.role === "user" || message.role === "assistant")
    && typeof message.text === "string"
  ));
  const imagesValid = snapshot.images === undefined || (
    Array.isArray(snapshot.images)
    && snapshot.images.every((image) => isPlainRecord(image)
      && typeof image.media_type === "string"
      && typeof image.data === "string")
  );
  const confirm = snapshot.confirm;
  const confirmValid = confirm === undefined || (
    isPlainRecord(confirm)
    && TRUSTED_CONTEXT_ID.test(confirm.confirmation_id)
    && typeof confirm.approved === "boolean"
    && isPlainRecord(confirm.proposal)
    && TRUSTED_CONTEXT_ID.test(confirm.proposal.tool)
    && isPlainRecord(confirm.proposal.params)
    && isJsonBinding(confirm.proposal.params)
    && (confirm.proposal.dwg === undefined || TRUSTED_CONTEXT_ID.test(confirm.proposal.dwg))
    && (confirm.proposal.capability === undefined || typeof confirm.proposal.capability === "string")
  );
  const grant = snapshot.credential_grant;
  const grantValid = grant === undefined || (
    isPlainRecord(grant)
    && (grant.kind === "api_key" || grant.kind === "oauth")
    && (grant.kind === "api_key"
      ? typeof grant.api_key === "string"
      : typeof grant.oauth_token === "string")
  );
  if (
    ids.some((value) => typeof value !== "string" || !TRUSTED_CONTEXT_ID.test(value))
    || !messagesValid
    || (snapshot.text !== undefined && typeof snapshot.text !== "string")
    || !imagesValid
    || !confirmValid
    || (snapshot.model !== undefined && typeof snapshot.model !== "string")
    || !grantValid
    || (turnBudgetOf(snapshot) !== undefined && !isTurnBudgetUsd(turnBudgetOf(snapshot)))
  ) {
    throw cleanError("agent_sdk_turn_input_invalid");
  }
  return deepFreeze(snapshot);
}

function validateStandardServicesContext(
  input: ConverseTurnInput,
  context: TrustedStandardServicesContext | undefined,
  required: boolean,
): TrustedStandardServicesContext | undefined {
  if (!context) {
    if (required) throw new Error("standard_services_context_required");
    return undefined;
  }
  // Pin one plain snapshot before the first await. The caller cannot swap a
  // mount or authority id while OAuth resolves and thereby change what reaches
  // the resolver after this gate has passed.
  let trusted: TrustedStandardServicesContext;
  try {
    trusted = snapshotTrustedStandardServicesContext(context);
  } catch {
    throw new Error("standard_services_context_invalid");
  }
  const ids = [
    trusted.tenant_id,
    trusted.session_id,
    trusted.subscription_mount_id,
    trusted.authority_session_id,
    trusted.authority_turn_id,
  ];
  if (ids.some((value) => typeof value !== "string" || !TRUSTED_CONTEXT_ID.test(value))) {
    throw new Error("standard_services_context_invalid");
  }
  if (
    trusted.tenant_id !== input.tenant_id
    || trusted.session_id !== input.session_id
    || trusted.authority_turn_id !== input.turn_id
  ) {
    throw new Error("standard_services_context_turn_mismatch");
  }
  return trusted;
}

/**
 * `signal` is OUR OWN AbortController (canUseTool aborts it to interrupt a
 * pending tool-approval; driveSession also links external cancellation into
 * it). If the SDK reacts to that abort by rejecting/throwing from its async
 * generator rather than quietly ending the iterable, the throw must NOT
 * become a hard error here: driveSession's post-loop pending-flush exists
 * specifically to turn "the iterable ended after we aborted it" into
 * awaiting_approval, and that code only runs on a NORMAL loop exit. Ending
 * the generator quietly (instead of rethrowing) on our own abort lets that
 * flush run; a throw from any other cause is a genuine stream fault.
 */
async function* guardedQuery(
  query: AsyncIterable<unknown>,
  signal: AbortSignal,
): AsyncIterable<unknown> {
  try {
    yield* query;
  } catch (error) {
    if (signal.aborted) return;
    throw stageError(error, "agent_sdk_turn_query_failed");
  }
}

/** Best-effort job id extraction. ResultEnvelope (CONTRACT section 3) has no dedicated
 *  `job_id` field today, so `job_linked` is only emitted when the broker's result
 *  payload happens to carry one - forward-compatible, never fabricated. */
function extractJobId(envelope: ResultEnvelope): string | undefined {
  const result = envelope.result as Record<string, unknown> | undefined;
  const candidate = result?.job_id;
  return typeof candidate === "string" ? candidate : undefined;
}

export class AgentSdkTurnRunner implements ConverseRunner {
  constructor(
    private readonly ports: AgentSdkTurnRunnerPorts,
    private readonly opts: AgentSdkTurnRunnerOptions = {},
  ) {}

  async *runTurn(input: ConverseTurnInput, opts?: ConverseRunOptions): AsyncIterable<HarnessTurnEvent> {
    const snapshot = snapshotTurnInput(input);
    // Pin the effective selection before credentials or confirmation execution.
    // With no selection, retain the SDK/account default used by older callers.
    const model = snapshot.model === undefined
      ? (this.opts.model === undefined ? (snapshot.reasoning_id === undefined ? undefined : "claude-sonnet-5-5") : this.opts.model)
      : snapshot.model;
    try {
      if (model !== undefined || snapshot.reasoning_id !== undefined) reasoningOptions(model, snapshot.reasoning_id);
    } catch {
      throw cleanError("agent_sdk_turn_input_invalid");
    }
    const turnInput = deepFreeze({ ...snapshot, model });
    // Product authority must match the requested turn before any credential,
    // repository, broker, resolver, or SDK dependency is touched. In particular,
    // an approved confirmation is not permission to execute under swapped context.
    const standardServicesContext = validateStandardServicesContext(
      turnInput,
      opts?.standardServicesContext,
      this.opts.standardServicesResolver !== undefined,
    );

    // Resolve the tenant's Agent SDK grant FIRST, before any yield: a thrown
    // GrantRequiredError propagates un-caught out of this generator's first next()
    // call, so the HTTP shell (server.ts /turn route) sees it before any NDJSON output
    // has started and can answer with a clean non-stream 401 (converse.ts doc: "401
    // {grant_required:true,...}") - the SAME mechanism /author already relies on.
    let grant: AgentGrant;
    try {
      grant = await this.ports.oauth.getGrant(turnInput.tenant_id);
    } catch (error) {
      if (isRecognizedGrantRequired(error, turnInput.tenant_id)) {
        throw new GrantRequiredError(turnInput.tenant_id);
      }
      throw cleanError("agent_sdk_turn_oauth_failed");
    }
    try {
      if (turnInput.confirm) {
        yield* this.runConfirm(
          turnInput,
          grant,
          opts?.signal,
          opts?.planFirst === true,
          standardServicesContext,
        );
        return;
      }
      yield* this.driveSession(
        turnInput,
        grant,
        opts?.signal,
        opts?.planFirst === true,
        standardServicesContext,
      );
    } catch (error) {
      throw publicRunnerError(error, grant);
    }
  }

  private async *runConfirm(
    input: ConverseTurnInput,
    grant: AgentGrant,
    external?: AbortSignal,
    planFirst?: boolean,
    standardServicesContext?: TrustedStandardServicesContext,
  ): AsyncGenerator<HarnessTurnEvent> {
    const { approved, proposal } = input.confirm!;
    if (!approved) {
      yield { type: "text_delta", data: { text: "Okay, I won't run that." } };
      yield { type: "turn_complete", data: { stop_reason: "end_turn" } };
      return;
    }

    const outcome = await this.executeProposal(input, proposal);
    yield { type: "tool_result", data: { tool: proposal.tool, ok: outcome.ok, summary: outcome.summary } };
    if (outcome.jobId) {
      yield { type: "job_linked", data: { job_id: outcome.jobId, tool: proposal.tool } };
    }

    // Continue the conversation with the executed result folded into context so the
    // model can report on it / keep going - a FRESH sdk.query() session (the one that
    // halted on confirmation_required cannot be resumed in place; it was aborted).
    const continuationMessages = [
      ...input.messages,
      { role: "assistant" as const, text: `Ran "${proposal.tool}". Result: ${outcome.summary}` },
    ];
    yield* this.driveSession(
      { ...input, messages: continuationMessages },
      grant,
      external,
      planFirst,
      standardServicesContext,
    );
  }

  private async *driveSession(
    input: ConverseTurnInput,
    grant: AgentGrant,
    external?: AbortSignal,
    planFirst?: boolean,
    standardServicesContext?: TrustedStandardServicesContext,
  ): AsyncGenerator<HarnessTurnEvent> {
    const maxTurns = this.opts.maxTurns ?? 24;
    const maxTotalTokens = this.opts.maxTotalTokens ?? 500_000;
    const approvalTools = this.opts.approvalTools ?? DEFAULT_APPROVAL_TOOLS;

    const childEnv = buildScrubbedEnv(grant, process.env);
    let sdk: SdkModule;
    let z: ZodModule["z"];
    try {
      sdk = (await (this.opts.sdkImport?.() ?? dynImport(["@anthropic-ai", "claude-agent-sdk"]))) as SdkModule;
      ({ z } = (await (this.opts.zodImport?.() ?? dynImport(["zod"]))) as ZodModule);
    } catch (error) {
      throw stageError(error, "agent_sdk_turn_sdk_setup_failed");
    }

    const toolUseNames = new Map<string, string>();
    const pending: HarnessTurnEvent[] = [];
    const abort = new AbortController();
    // Link the caller's in-process cancellation (client disconnected mid-first-pull —
    // see ConverseRunOptions.signal) into THIS session's controller so the pending
    // sdk.query() pull is abandoned promptly instead of running to settlement.
    const onExternalAbort = (): void => abort.abort();
    if (external?.aborted) abort.abort();
    else external?.addEventListener("abort", onExternalAbort, { once: true });
    let awaitingApproval = false;

    const apsTestRunTool = sdk.tool(
      APS_TEST_RUN_TOOL,
      "Run a registered tool on the tenant's current drawing through the broker and return the section-3 result envelope. Requires operator approval before it executes.",
      {
        tool: z.string(),
        params_json: (z.string() as { optional(): unknown }).optional(),
      },
      async (a): Promise<CallToolResult> => {
        // Structurally unreachable while `aps_test_run` stays in `approvalTools`
        // (canUseTool below denies it before the SDK ever calls this handler); kept so
        // a future non-gated tool sharing this shape has a correct handler to reuse.
        const toolName = String(a.tool ?? "");
        const params = parseWrapperParams(a.params_json);
        const outcome = await this.executeProposal(input, { tool: toolName, params });
        return outcome.ok
          ? { content: [{ type: "text", text: outcome.summary }] }
          : { content: [{ type: "text", text: outcome.summary }], isError: true };
      },
    );

    const askUserTool = sdk.tool(
      ASK_USER_TOOL,
      "Present one bounded multiple-choice question to the user. It only records the question in the transcript. End your turn after calling it because the user's choice arrives as their next message.",
      {
        question: z.string(),
        options: z.array(z.object({
          label: z.string(),
          description: z.string().optional(),
        })).min(2).max(6),
      },
      createAskUserHandler(pending),
    );

    const server = sdk.createSdkMcpServer({ name: MCP_SERVER_NAME, version: "1.0.0", tools: [apsTestRunTool, askUserTool] });
    let services: ReturnType<typeof createStandardServicesFacade> | undefined;
    if (this.opts.standardServicesResolver && standardServicesContext) {
      try {
        services = createStandardServicesFacade({
          sdk,
          z,
          ...(await resolveStandardServicesSession(
            this.opts.standardServicesResolver,
            standardServicesContext,
            "spine",
          )),
          profile: "spine",
        });
      } catch (error) {
        throw stageError(error, "standard_services_resolver_setup_failed");
      }
    }
    const standardServiceTools = new Set(services?.allowed_tools ?? []);

    const canUseTool = async (
      toolName: string,
      inp: Record<string, unknown>,
    ): Promise<{ behavior: string; message?: string; interrupt?: boolean; updatedInput?: Record<string, unknown> }> => {
      if (standardServiceTools.has(toolName)) return { behavior: "allow", updatedInput: inp };
      const tenantMcpDenial = tenantMcpToolDenial(toolName);
      if (tenantMcpDenial) return tenantMcpDenial;
      const bare = bareToolName(toolName);
      if (!requiresToolConfirmation(toolName, approvalTools)) return { behavior: "allow", updatedInput: inp };

      // `inp` here is the WRAPPER's (aps_test_run) own call args - {tool, params_json}
      // - not the tool the user actually wants to run. The proposal (and therefore the
      // resume/confirm payload the caller echoes back on approval) must carry the
      // TARGET tool + its parsed params, or resume looks up "aps_test_run" itself in
      // the tenant registry instead of e.g. "count-by-layer" and fails to find it.
      const confirmationId = randomUUID();
      const { tool: proposalTool, params: targetParams } = resolveWrapperTarget(bare, inp);
      const capability = await this.capabilityFor(input.tenant_id, proposalTool === bare ? undefined : proposalTool);
      pending.push({
        type: "proposed_run",
        data: {
          confirmation_id: confirmationId,
          tool: proposalTool,
          params: targetParams,
          rationale: `The assistant wants to run "${proposalTool}" - this requires your approval.`,
          ...(capability ? { capability } : {}),
        },
      });
      pending.push({
        type: "confirmation_required",
        data: { confirmation_id: confirmationId, kind: "tool_run", payload: { tool: proposalTool, params: targetParams } },
      });
      awaitingApproval = true;
      abort.abort();
      return { behavior: "deny", message: `"${bare}" requires operator approval before it can run.`, interrupt: true };
    };

    // NO SKILL MOUNT HERE. This runner is not reachable from serve.ts (the live
    // converse path is SpineTurnAdapter -> ConverseLoop -> ConverseSdkRunner),
    // and it mounted the same bundle WITHOUT disableSkillShellExecution or
    // disableAllHooks — so a skill body's inline shell command would have run.
    // One guarded mount is the whole design; a second unguarded one is how the
    // guard gets lost. If this runner is ever revived, mount through the same
    // path ConverseSdkRunner uses, settings included.
    let q: AsyncIterable<unknown>;
    try {
      q = sdk.query({
        prompt: buildPrompt(input),
        options: buildTurnOptions({
          childEnv,
          model: input.model,
          reasoning_id: input.reasoning_id,
          maxTurns,
          abortController: abort,
          server,
          ...(services ? { services } : {}),
          planFirst: planFirst === true,
          // This list stays the APS tool only; the money-gated canUseTool
          // envelope below is unchanged.
          canUseTool,
        }),
      });
    } catch (error) {
      throw stageError(error, "agent_sdk_turn_query_failed");
    }

    // Per-turn USD budget: absent means no USD cap (the token and turn caps still hold).
    const rawBudget = turnBudgetOf(input);
    const budgetUsd = isTurnBudgetUsd(rawBudget) ? rawBudget : undefined;
    const budgetUnits = budgetUsd === undefined ? undefined : usdToBudgetUnits(budgetUsd, "floor");
    let turnCount = 0;
    let cumulativeTokens = 0;
    let cumulativeUnits = 0n;
    for await (const raw of guardedQuery(q, abort.signal)) {
      const msg = raw as Record<string, unknown>;
      if (msg.type === "assistant") {
        turnCount += 1;
        const message = (msg.message ?? {}) as Record<string, unknown>;
        const u = (message.usage ?? {}) as Record<string, number>;
        cumulativeTokens += (u.input_tokens ?? 0) + (u.output_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0);
        cumulativeUnits += estimateStepUnits(u, input.model);
      }
      // Prefer the SDK's own running figure whenever a message carries one.
      if (msg.type !== "result" && isTurnBudgetUsd(msg.total_cost_usd)) {
        const reported = usdToBudgetUnits(msg.total_cost_usd, "ceil");
        if (reported > cumulativeUnits) cumulativeUnits = reported;
      }

      const events = mapSdkMessage(raw, toolUseNames).map(debarify);
      let sawTerminal = false;
      for (const ev of events) {
        yield ev;
        if (ev.type === "turn_complete" || ev.type === "error") sawTerminal = true;
      }
      if (sawTerminal) return;

      if (pending.length) {
        for (const ev of pending.splice(0)) yield ev;
      }
      if (awaitingApproval) {
        yield { type: "turn_complete", data: { stop_reason: "awaiting_approval" } };
        return;
      }
      if (
        turnCount > maxTurns
        || cumulativeTokens > maxTotalTokens
        || (budgetUnits !== undefined && cumulativeUnits >= budgetUnits)
      ) {
        abort.abort();
        // Usage BEFORE the terminal event, so the app never settles a capped turn at
        // usd_est 0.0 (the cap path used to emit turn_complete alone).
        yield {
          type: "turn_usage",
          data: { cost_tokens: cumulativeTokens, total_cost_usd: budgetUnitsToUsd(cumulativeUnits) },
        };
        yield { type: "turn_complete", data: { stop_reason: "cap_hit" } };
        return;
      }
    }

    // The SDK's iterable ended (aborted or exhausted) without our loop body ever
    // getting another pull to notice a pending approval - e.g. canUseTool denies+
    // aborts while the generator is resolving the NEXT message, and the generator then
    // simply completes with nothing left to yield. Never leave the NDJSON stream
    // unterminated (converse.ts: every stream is "ALWAYS terminated by turn_complete or
    // error") - flush anything queued, then guarantee a terminal event either way.
    if (pending.length) {
      for (const ev of pending.splice(0)) yield ev;
    }
    yield { type: "turn_complete", data: { stop_reason: awaitingApproval ? "awaiting_approval" : "error" } };
  }

  private async capabilityFor(tenantId: string, targetTool: string | undefined): Promise<string | undefined> {
    if (!targetTool) return undefined;
    try {
      const repo = await this.ports.tenantRepo.checkout(tenantId);
      return findTool(repo.dir, targetTool)?.capabilities?.[0];
    } catch {
      return undefined;
    }
  }

  private async executeProposal(
    input: ConverseTurnInput,
    proposal: ConfirmProposal,
  ): Promise<{ ok: boolean; summary: string; jobId?: string }> {
    try {
      const repo = await this.ports.tenantRepo.checkout(input.tenant_id);
      const pkg = findTool(repo.dir, proposal.tool);
      if (!pkg) {
        return { ok: false, summary: `no registered tool named "${proposal.tool}" was found in this tenant's registry.` };
      }
      const envelope = await this.ports.broker.runTool({
        tenantId: input.tenant_id,
        tool: pkg,
        params: proposal.params ?? {},
        dwg: input.drawing_id,
        apsLive: false,
      });
      const jobId = extractJobId(envelope);
      return { ok: envelope.ok, summary: summarizeEnvelope(envelope), ...(jobId ? { jobId } : {}) };
    } catch (error) {
      throw stageError(error, "agent_sdk_turn_broker_failed");
    }
  }
}

/** Fold the turn engine's bounded prior-turn context + the new user text into one
 * prompt. Text-only turns remain byte-identical strings. Images use the SDK's
 * structured user-message stream so the vision content blocks reach the model. */
export function buildPrompt(input: ConverseTurnInput): string | AsyncIterable<unknown> {
  const history = input.messages.map((m) => `${m.role === "user" ? "User" : "Assistant"}: ${m.text}`).join("\n");
  const newTurn = input.text
    ? `User: ${input.text}`
    : "Continue from the result above and tell the user what happened.";
  const text = [history, newTurn].filter((s) => s.length > 0).join("\n");
  if (!input.images?.length) return text;
  const content = [
    ...input.images.map((image) => ({ type: "image", source: { type: "base64", media_type: image.media_type, data: image.data } })),
    { type: "text", text },
  ];
  return (async function* () {
    yield { type: "user", message: { role: "user", content }, parent_tool_use_id: null };
  })();
}
