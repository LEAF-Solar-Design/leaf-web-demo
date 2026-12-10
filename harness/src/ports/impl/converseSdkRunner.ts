// STRANGLER SHIM (mushy-code extraction, 2026-08-06): this module moved to the
// vendored mushy-code library. The path and every export stay stable for all
// in-repo importers; the implementation lives at the re-exported location and
// is synced by scripts/sync-mushy-code.py (pin: harness/src/vendor/VENDOR-PIN.json).
export * from "../../vendor/mushy-author/ports/impl/converseSdkRunner.js";

import {
  ConverseSdkRunner as VendorConverseSdkRunner,
} from "../../vendor/mushy-author/ports/impl/converseSdkRunner.js";
import type { ConverseSdkRunnerOptions } from "../../vendor/mushy-author/ports/impl/converseSdkRunner.js";
import type { ConverseRunInput, ConverseRunnerEvent } from "../index.js";
import { AuthorStageStatusInput, ViewControlInput, SPINE_TOOL_NAMES, ProjectPhotoAssignmentRequest, PHOTO_ASSIGNMENT_FAILURE, PHOTO_ASSIGNMENT_SUMMARY } from "../index.js";
import { ProjectPhotoInspectionShape, photoRequest, projectPhotoResult, PHOTO_FAILURE, type PhotoContent } from "../../agent/projectPhotoInspection.js";
import { DEVICE_TOOL_INPUTS, DEVICE_TOOL_OPERATIONS } from "../../agent/deviceTools.js";
import type { DeviceToolName } from "../../agent/deviceTools.js";
import { IntegrationInspectOriginalInput, IntegrationImportOriginalInput } from "../index.js";
import type { ConverseTurnUsage } from "../index.js";
import { MODEL_USD_PER_MTOK } from "../../vendor/mushy-author/ports/impl/agentSdkTurnRunner.js";

// --------------------------------------------------------------------------- //
// Per-turn USD budget on the live conversation runner (P4-S2 part 2, money path).
// All arithmetic is in INTEGER units of 1e-8 USD (BigInt): list prices are whole USD
// per million tokens, so 1 USD/MTok is exactly 100 units per token and the cache
// multipliers (1.25x write, 0.1x read) stay whole. No float ever accumulates.
// Fail closed: the budget is floored, reported costs are ceiled, unknown or absent
// models price at the most expensive family, and an unparseable figure throws.
// --------------------------------------------------------------------------- //

const USD_UNIT_DIGITS = 8;

/** A JSON-carried USD figure to units via its shortest decimal form (never the float's binary expansion). */
export function usdToUnits(usd: number, mode: "floor" | "ceil"): bigint {
  const m = Number.isFinite(usd) && usd >= 0 ? /^(\d+)(?:\.(\d+))?(?:e([+-]\d+))?$/.exec(String(usd)) : null;
  if (!m) throw new Error("converse_turn_budget_invalid");
  const frac = m[2] ?? "";
  const mantissa = BigInt(m[1] + frac);
  const shift = Number(m[3] ?? 0) + USD_UNIT_DIGITS - frac.length;
  if (shift >= 0) return mantissa * 10n ** BigInt(shift);
  const div = 10n ** BigInt(-shift);
  const q = mantissa / div;
  return mode === "ceil" && q * div !== mantissa ? q + 1n : q;
}

/** Units to a wire USD number, rounded UP to the whole micro-dollar. */
function unitsToUsd(units: bigint): number {
  const micro = (units + 99n) / 100n;
  return Number(micro) / 1_000_000;
}

function stepUnits(usage: Record<string, unknown>, model: string | undefined): bigint {
  const price = typeof model === "string" && model.includes("haiku") ? MODEL_USD_PER_MTOK.haiku
    : typeof model === "string" && model.includes("sonnet") ? MODEL_USD_PER_MTOK.sonnet
      : MODEL_USD_PER_MTOK.opus;
  if (!Number.isSafeInteger(price.input) || !Number.isSafeInteger(price.output)) {
    throw new Error("converse_turn_budget_price_invalid");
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

/** One run's running USD total against its budget. Per-run, never instance state. */
class TurnBudgetMeter {
  private estimated = 0n;
  private reported = 0n;
  private costTokens = 0;
  // True once any assistant step or positive SDK cost figure was metered: a turn that
  // spent something always settles with a metered total_cost_usd (S2b-1).
  private observedAny = false;
  hit = false;
  private readonly limit: bigint;

  constructor(budgetUsd: number, private readonly model: string | undefined) {
    this.limit = usdToUnits(budgetUsd, "floor");
  }

  private get spent(): bigint {
    return this.estimated > this.reported ? this.estimated : this.reported;
  }

  /** Meter one SDK message; true once the running total has reached the budget. */
  observe(raw: unknown): boolean {
    const msg = (raw ?? {}) as Record<string, unknown>;
    // The terminal result is metered too: its total_cost_usd is the authoritative
    // cumulative figure, so a turn whose result reaches the budget settles as cap_hit.
    if (msg.type === "assistant") {
      this.observedAny = true;
      const message = (msg.message ?? {}) as Record<string, unknown>;
      const usage = (message.usage ?? {}) as Record<string, unknown>;
      this.estimated += stepUnits(usage, typeof message.model === "string" ? message.model : this.model);
      for (const key of ["input_tokens", "output_tokens", "cache_creation_input_tokens"]) {
        const v = usage[key];
        if (typeof v === "number" && Number.isSafeInteger(v) && v > 0) this.costTokens += v;
      }
    }
    // Prefer the SDK's own running figure whenever a message carries one.
    if (typeof msg.total_cost_usd === "number" && Number.isFinite(msg.total_cost_usd) && msg.total_cost_usd > 0) {
      this.observedAny = true;
      const reported = usdToUnits(msg.total_cost_usd, "ceil");
      if (reported > this.reported) this.reported = reported;
    }
    if (this.spent >= this.limit) this.hit = true;
    return this.hit;
  }

  /** True once any spend-bearing SDK message was metered this run. */
  hasObservedSpend(): boolean {
    return this.observedAny;
  }

  /** The capped turn's usage: never settle a capped turn without cost_tokens and USD. */
  settle(usage: ConverseTurnUsage): ConverseTurnUsage {
    const sdkUnits = typeof usage.total_cost_usd === "number" && Number.isFinite(usage.total_cost_usd)
      && usage.total_cost_usd > 0 ? usdToUnits(usage.total_cost_usd, "ceil") : 0n;
    const filled = new Set(["total_cost_usd", ...(typeof usage.cost_tokens === "number" ? [] : ["cost_tokens"])]);
    const { unmetered, ...rest } = usage;
    const left = (unmetered ?? []).filter(name => !filled.has(name));
    return {
      ...rest,
      cost_tokens: typeof usage.cost_tokens === "number" ? usage.cost_tokens : this.costTokens,
      total_cost_usd: unitsToUsd(sdkUnits > this.spent ? sdkUnits : this.spent),
      ...(left.length ? { unmetered: left } : {}),
    };
  }
}

/** A valid per-turn budget is a finite number > 0. */
function turnBudgetOf(input: ConverseRunInput): number | undefined {
  const raw = (input as ConverseRunInput & { budgetUsd?: unknown }).budgetUsd;
  if (raw === undefined) return undefined;
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) throw new Error("converse_turn_budget_invalid");
  return raw;
}

const ORIGINAL_TOOLS = {
  integration_inspect_original: {
    schema: IntegrationInspectOriginalInput,
    description: "Inspect a current-project JSON original by material_id. Returns only array pointers, record counts and field types, plus sha256 and byte_size for import lineage. A truncated flag signals omitted structure. No raw values. Available before plan approval.",
  },
  integration_import_original: {
    schema: IntegrationImportOriginalInput,
    description: "Import a current-project JSON original into an Ops dataset. Use the inspected material_id and sha256, a dataset definition with project_material lineage (byte_length from byte_size), mapping, and optional records_pointer selection. Gated by import_project_original: requires an approved plan in Plan mode and explicit import confirmation. Does not create a build.",
  },
} as const;

export const SPINE_MCP_TOOL_NAMES = SPINE_TOOL_NAMES.map(name => `mcp__spine__${name}`);

type TextResult = { content: PhotoContent[]; isError?: boolean };
interface HostSdk {
  tool(name: string, description: string, shape: Record<string, unknown>,
    handler: (args: Record<string, unknown>) => Promise<TextResult>): unknown;
  createSdkMcpServer(options: Record<string, unknown>): unknown;
}

/** Each invocation owns its facade and captured executor, including overlapping runs. */
export class ConverseSdkRunner {
  constructor(private readonly options: ConverseSdkRunnerOptions) {}

  async *run(input: ConverseRunInput): AsyncIterable<ConverseRunnerEvent> {
    const names = input.tools.list();
    if (new Set(names).size !== names.length || typeof input.tools.execute !== "function" ||
        names.some(name => name.endsWith("__inspect_project_photo") || name.endsWith("__propose_project_photo_assignments"))) throw new Error("Invalid private tool catalog");
    const sdkImport = this.options.sdkImport ??
      (() => import(["@anthropic-ai", "claude-agent-sdk"].join("/")));
    const zodImport = this.options.zodImport ?? (() => import(["zod"].join("/")));
    const budgetUsd = turnBudgetOf(input);
    const meter = budgetUsd === undefined ? null : new TurnBudgetMeter(budgetUsd, input.model ?? this.options.model);
    const runner = new VendorConverseSdkRunner({
      ...this.options,
      zodImport,
      sdkImport: async () => {
        const sdk = await sdkImport() as HostSdk;
        const enabled = input.tools.list().includes("propose_project_page");
        const { z } = enabled ? await zodImport() as {
          z: { string(): unknown; number(): unknown };
        } : { z: undefined };
        return new Proxy({} as HostSdk, {
          get(_facade, property) {
            const target = sdk;
            if (property === "query") return (query: { options: Record<string, unknown> }) => {
              const prior = query.options.canUseTool as
                (name: string, args: Record<string, unknown>) => Promise<unknown>;
              const actualQuery = Reflect.get(target, "query") as (value: unknown) => unknown;
              const stream = actualQuery.call(target, { ...query, options: { ...query.options,
                canUseTool: async (name: string, args: Record<string, unknown>) => {
                  if (name === "propose_project_photo_assignments" || name.endsWith("__propose_project_photo_assignments")) {
                    if (name !== "mcp__spine__propose_project_photo_assignments" ||
                        !names.includes("propose_project_photo_assignments") ||
                        !ProjectPhotoAssignmentRequest.safeParse(args).success) {
                      return { behavior: "deny", message: PHOTO_ASSIGNMENT_FAILURE };
                    }
                  }
                  if (name === "inspect_project_photo" || name.endsWith("__inspect_project_photo")) {
                    try {
                      if (name !== "mcp__spine__inspect_project_photo") throw new Error();
                      photoRequest(args);
                    } catch { return { behavior: "deny", message: PHOTO_FAILURE }; }
                  }
                  if (name === "author_stage_status" || name.endsWith("__author_stage_status")) {
                    if (name !== "mcp__spine__author_stage_status" ||
                        !AuthorStageStatusInput.safeParse(args).success) {
                      return { behavior: "deny", message: "Author stage status unavailable." };
                    }
                  }
                  if (name === "view_control" || name.endsWith("__view_control")) {
                    if (name !== "mcp__spine__view_control" || !ViewControlInput.safeParse(args).success) {
                      return { behavior: "deny", message: "View control unavailable." };
                    }
                  }
                  return prior(name, args);
                },
              } });
              if (!meter) return stream;
              // Budgeted: relay each message, then stop the SDK stream at the step that
              // reaches the budget. The vendor runner sees a clean end and reports usage;
              // run() below turns that terminal into cap_hit.
              const abort = query.options.abortController as AbortController | undefined;
              return (async function* () {
                let stopped = false;
                try {
                  for await (const message of stream as AsyncIterable<unknown>) {
                    const reached = meter.observe(message);
                    yield message;
                    if (reached) {
                      stopped = true;
                      abort?.abort();
                      return;
                    }
                  }
                } catch (e) {
                  // Closing the SDK stream after our own budget abort can reject with an
                  // AbortError; that teardown is the cap, never a stream fault (S2b-3).
                  if (stopped || meter.hit) return;
                  throw e;
                }
              })();
            };
            if (property === "createSdkMcpServer") return (options: Record<string, unknown>) => {
              if (options.name !== "spine") return target.createSdkMcpServer(options);
              if (!Array.isArray(options.tools)) throw new Error("Invalid private tool catalog");
              const tools = [...options.tools];
              for (const name of Object.keys(ORIGINAL_TOOLS) as (keyof typeof ORIGINAL_TOOLS)[]) {
                if (tools.some(tool => tool?.name === name)) throw new Error("Duplicate project original tool");
                if (!names.includes(name)) continue;
                const { schema, description } = ORIGINAL_TOOLS[name];
                tools.push(target.tool(name, description, schema.shape, async args => {
                  const parsed = schema.safeParse(args);
                  if (!parsed.success) return { content: [{ type: "text", text: "Invalid integration tool input" }], isError: true };
                  const result = await input.tools.execute(name, parsed.data);
                  return { content: [{ type: "text", text: result.content }],
                    ...(result.isError !== undefined ? { isError: result.isError } : {}) };
                }));
              }
              if (tools.some(tool => tool?.name === "propose_project_photo_assignments")) throw new Error("Duplicate private photo assignment tool");
              if (names.includes("propose_project_photo_assignments")) tools.push(target.tool(
                "propose_project_photo_assignments",
                "Propose photo assignments for private review after actual pixel inspection and source catalog reads. Use saved page revision/digest and stable material digest witnesses. Never infer from filenames. Does not save or publish.",
                ProjectPhotoAssignmentRequest.shape,
                async args => {
                  const failure: TextResult = { content: [{ type: "text", text: PHOTO_ASSIGNMENT_FAILURE }], isError: true };
                  try {
                    const body = ProjectPhotoAssignmentRequest.parse(args);
                    const result = await input.tools.execute("propose_project_photo_assignments", body);
                    if (result.isError || result.content !== PHOTO_ASSIGNMENT_SUMMARY) return failure;
                    return { content: [{ type: "text", text: PHOTO_ASSIGNMENT_SUMMARY }] };
                  } catch { return failure; }
                },
              ));
              if (tools.some(tool => tool?.name === "inspect_project_photo")) throw new Error("Duplicate private photo tool");
              if (names.includes("inspect_project_photo")) tools.push(target.tool(
                "inspect_project_photo",
                "Read current-project photos for private review only. Start with catalog; follow next_cursor with the returned source revision/digest until null. Use stable material IDs and preview digests to request actual JPEG pixels. Catalog metadata is not visual inspection: never claim unseen photos were inspected. Report only saved assignments; do not edit, save or publish photos.",
                ProjectPhotoInspectionShape,
                async args => {
                  try {
                    const result = await input.tools.execute("inspect_project_photo", photoRequest(args));
                    return projectPhotoResult(result);
                  } catch { return { content: [{ type: "text", text: PHOTO_FAILURE }], isError: true }; }
                },
              ));
              if (tools.some(tool => tool?.name === "author_stage_status")) {
                throw new Error("Duplicate author stage status tool");
              }
              if (input.tools.list().includes("author_stage_status")) tools.push(target.tool(
                "author_stage_status",
                "Read existing authoring stage status by change_set_id. Does not build, retry, approve, publish or run a tool.",
                AuthorStageStatusInput.shape,
                async args => {
                  const parsed = AuthorStageStatusInput.safeParse(args);
                  const failure: TextResult = { content: [{ type: "text", text: "Author stage status unavailable." }], isError: true };
                  if (!parsed.success) return failure;
                  try {
                    const result = await input.tools.execute("author_stage_status", parsed.data);
                    return { content: [{ type: "text", text: result.content }],
                      ...(result.isError !== undefined ? { isError: result.isError } : {}) };
                  } catch { return failure; }
                },
              ));
              if (tools.some(tool => tool?.name === "view_control")) {
                throw new Error("Duplicate view control tool");
              }
              if (input.tools.list().includes("view_control")) tools.push(target.tool(
                "view_control",
                "Move the user's drawing view in the CAD workspace: fit the whole drawing, zoom in or out, or zoom to a named layer (the app computes the layer's extent). Use it when the user asks to open, show, find or zoom to something. It changes only the view, never the drawing. The app applies it; if the result says the view did not change, tell the user why.",
                ViewControlInput.shape,
                async args => {
                  const parsed = ViewControlInput.safeParse(args);
                  const failure: TextResult = { content: [{ type: "text", text: "View control unavailable." }], isError: true };
                  if (!parsed.success) return failure;
                  try {
                    const result = await input.tools.execute("view_control", parsed.data);
                    return { content: [{ type: "text", text: result.content }],
                      ...(result.isError !== undefined ? { isError: result.isError } : {}) };
                  } catch { return failure; }
                },
              ));
              if (tools.some(tool => tool?.name === "propose_project_page")) {
                throw new Error("Duplicate private proposal tool");
              }
              if (enabled && z) tools.push(target.tool(
                "propose_project_page",
                "Propose saved portfolio TEXT changes for private review. Use the current project context page revision and digest. Does not save or publish; unrelated to drawing overlays or customize_platform.",
                { instruction: z.string(), expected_revision: z.number(), expected_digest: z.string() },
                async args => {
                  const failure: TextResult = { content: [{ type: "text", text: "Portfolio proposal failed." }], isError: true };
                  try {
                    const result = await input.tools.execute("propose_project_page", args);
                    if (typeof result.content !== "string" || Buffer.byteLength(result.content, "utf8") > 4096 ||
                        (result.isError !== undefined && typeof result.isError !== "boolean")) return failure;
                    return { content: [{ type: "text", text: result.content }],
                      ...(result.isError !== undefined ? { isError: result.isError } : {}) };
                  } catch { return failure; }
                },
              ));
              for (const name of Object.keys(DEVICE_TOOL_INPUTS) as DeviceToolName[]) {
                if (tools.some(tool => tool?.name === name)) throw new Error("Duplicate private device tool");
                if (!input.tools.list().includes(name)) continue;
                tools.push(target.tool(
                  name, `Home device operation: ${DEVICE_TOOL_OPERATIONS[name]}. Commands are asynchronous; use device_command_status to poll.`,
                  DEVICE_TOOL_INPUTS[name].shape,
                  async args => {
                    try {
                      const result = await input.tools.execute(name, args);
                      if (typeof result.content !== "string" || Buffer.byteLength(result.content, "utf8") > 256 * 1024 ||
                          (result.isError !== undefined && typeof result.isError !== "boolean")) throw new Error("Invalid device result");
                      return { content: [{ type: "text", text: result.content }],
                        ...(result.isError !== undefined ? { isError: result.isError } : {}) };
                    } catch {
                      return { content: [{ type: "text", text: "Device tools are unavailable. Please try again later." }], isError: true };
                    }
                  },
                ));
              }
              return target.createSdkMcpServer({ ...options, tools });
            };
            const value: unknown = Reflect.get(target, property);
            return typeof value === "function" ? value.bind(target) : value;
          },
        });
      },
    });
    for await (const ev of runner.run(input)) {
      if (meter !== null && ev.type === "usage") {
        // S2b-1: a budgeted turn that spent anything settles with a metered USD figure on
        // EVERY terminal path (timeout, rate limit, cancel, stream fault), not only on the
        // cap. Nothing observed and no SDK figure: leave total_cost_usd unmetered (fail
        // closed; settlement falls back to the full hold, never $0.00).
        const sdkCost = ev.usage.total_cost_usd;
        const sdkFigure = typeof sdkCost === "number" && Number.isFinite(sdkCost) && sdkCost >= 0;
        yield meter.hit || meter.hasObservedSpend() || sdkFigure
          ? { type: "usage", usage: meter.settle(ev.usage) }
          : ev;
      } else if (!meter?.hit) yield ev;
      else if (ev.type === "done" && (ev.stopReason === "end_turn" || ev.stopReason === "cap_hit"
        || ev.error?.error_code === "agent_sdk_turn_failed" || ev.error?.error_code === "internal")) {
        yield { ...ev, stopReason: "cap_hit",
          error: { error_code: "cap_hit", message: "turn reached its budget_usd spend cap", retryable: false } };
      } else yield ev;
    }
  }
}
