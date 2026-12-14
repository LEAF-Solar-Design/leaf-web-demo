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
import { AuthorStageStatusInput, ViewControlInput, CreateBlankDrawingInput, SPINE_TOOL_NAMES, ProjectPhotoAssignmentRequest, PHOTO_ASSIGNMENT_FAILURE, PHOTO_ASSIGNMENT_SUMMARY } from "../index.js";
import { ProjectPhotoInspectionShape, photoRequest, projectPhotoResult, PHOTO_FAILURE, type PhotoContent } from "../../agent/projectPhotoInspection.js";
import { DEVICE_TOOL_INPUTS, DEVICE_TOOL_OPERATIONS } from "../../agent/deviceTools.js";
import type { DeviceToolName } from "../../agent/deviceTools.js";
import { IntegrationInspectOriginalInput, IntegrationImportOriginalInput } from "../index.js";
import type { ConverseTurnUsage, ToolUseStartObserver } from "../index.js";
import { UsdBudgetMeter } from "../../vendor/mushy-author/ports/impl/usdBudget.js";
import { byokEffortOptions, isByokEffort } from "../../agent/byokEffort.js";

// --------------------------------------------------------------------------- //
// Per-turn USD budget on the live conversation runner (P4-S2 part 2, money path).
// The integer 1e-8 USD meter lives in the shared vendor module (P4-S2c), so this
// runner, the author runner and ConverseLoop's author_tool accounting share one
// implementation. usdToUnits is re-exported here so existing imports stay unchanged.
// --------------------------------------------------------------------------- //
export { usdToUnits } from "../../vendor/mushy-author/ports/impl/usdBudget.js";

/** The capped turn's usage: never settle a capped turn without cost_tokens and USD. */
function settleUsage(meter: UsdBudgetMeter, usage: ConverseTurnUsage): ConverseTurnUsage & { reported_cost_usd?: number } {
  const filled = new Set(["total_cost_usd", ...(typeof usage.cost_tokens === "number" ? [] : ["cost_tokens"])]);
  const { unmetered, ...rest } = usage;
  const left = (unmetered ?? []).filter(name => !filled.has(name));
  return {
    ...rest,
    cost_tokens: typeof usage.cost_tokens === "number" ? usage.cost_tokens : meter.costTokens,
    // Preserve the provider figure separately. The cap also counts estimates.
    ...(typeof usage.total_cost_usd === "number" && Number.isFinite(usage.total_cost_usd)
      && usage.total_cost_usd >= 0 ? { reported_cost_usd: usage.total_cost_usd } : {}),
    total_cost_usd: meter.settleUsd(typeof usage.total_cost_usd === "number" ? usage.total_cost_usd : undefined),
    ...(left.length ? { unmetered: left } : {}),
  };
}

/**
 * Relays every SDK message unchanged and in order, reporting each tool_use block's name once at
 * its content_block_start (timing only). An observer fault is swallowed so it never touches the
 * stream; early close propagates to the SDK stream through for-await.
 */
async function* observeToolUseStarts(
  stream: AsyncIterable<unknown>,
  observe: (toolName: string) => void,
): AsyncGenerator<unknown> {
  for await (const message of stream) {
    const m = message as { type?: unknown; event?: { type?: unknown; content_block?: { type?: unknown; name?: unknown } } } | null;
    const block = m?.type === "stream_event" && m.event?.type === "content_block_start" ? m.event.content_block : undefined;
    if (block?.type === "tool_use" && typeof block.name === "string") {
      try { observe(block.name); } catch { /* timing must never fail a turn */ }
    }
    yield message;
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

  async *run(input: ConverseRunInput & { directStudio?: boolean }): AsyncIterable<ConverseRunnerEvent> {
    const names = input.tools.list();
    if (new Set(names).size !== names.length || typeof input.tools.execute !== "function" ||
        names.some(name => name.endsWith("__inspect_project_photo") || name.endsWith("__propose_project_photo_assignments"))) throw new Error("Invalid private tool catalog");
    const sdkImport = this.options.sdkImport ??
      (() => import(["@anthropic-ai", "claude-agent-sdk"].join("/")));
    const zodImport = this.options.zodImport ?? (() => import(["zod"].join("/")));
    const budgetUsd = turnBudgetOf(input);
    // BYOK effort: the SDK's own `effort` plus adaptive thinking, nothing else (no token budget).
    const rawEffort = (input as ConverseRunInput & { effort?: unknown }).effort;
    if (rawEffort !== undefined && !isByokEffort(rawEffort)) throw new Error("converse_turn_effort_invalid");
    const effortOptions = isByokEffort(rawEffort) ? byokEffortOptions(rawEffort) : {};
    const onToolUseStart = (input as ConverseRunInput & ToolUseStartObserver).onToolUseStart;
    // P4-S2c: reuse the loop's turn meter so author_tool spend charged by ConverseLoop
    // counts against the same budget as this runner's own steps.
    const meter: UsdBudgetMeter | null = input.budgetMeter
      ?? (budgetUsd === undefined ? null : new UsdBudgetMeter(budgetUsd, input.model ?? this.options.model));
    // The live SDK stream's abort controller, captured when the query starts.
    let streamAbort: AbortController | undefined;
    // Budgeted: once a tool call (author_tool) pushes the shared meter to its budget,
    // abort the SDK stream at once so no further model step runs.
    const runInput: ConverseRunInput = meter === null ? input : {
      ...input,
      tools: {
        list: () => input.tools.list(),
        execute: async (name: string, args: Record<string, unknown>) => {
          try {
            return await input.tools.execute(name, args);
          } finally {
            if (meter.hit) streamAbort?.abort();
          }
        },
      },
    };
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
                ...effortOptions,
                // This runner exposes no built-in tools. Give direct Studio turns the
                // mounted schemas up front instead of relying on tool discovery.
                // Keep the SDK's scrubbed child environment and all permission checks.
                ...(input.directStudio && names.includes("author_tool")
                  ? { env: { ...(query.options.env as Record<string, string>), ENABLE_TOOL_SEARCH: "false" } }
                  : {}),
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
                  if (name === "create_blank_drawing" || name.endsWith("__create_blank_drawing")) {
                    if (name !== "mcp__spine__create_blank_drawing" || !CreateBlankDrawingInput.safeParse(args).success) {
                      return { behavior: "deny", message: "Blank drawing request invalid." };
                    }
                  }
                  return prior(name, args);
                },
              } });
              const source: AsyncIterable<unknown> = onToolUseStart
                ? observeToolUseStarts(stream as AsyncIterable<unknown>, onToolUseStart)
                : stream as AsyncIterable<unknown>;
              if (!meter) return source;
              // Budgeted: relay each message, then stop the SDK stream at the step that
              // reaches the budget. The vendor runner sees a clean end and reports usage;
              // run() below turns that terminal into cap_hit.
              const abort = query.options.abortController as AbortController | undefined;
              streamAbort = abort;
              return (async function* () {
                let stopped = false;
                try {
                  for await (const message of source) {
                    if (meter.hit) {
                      // Reached externally (author_tool spend): relay nothing further.
                      stopped = true;
                      abort?.abort();
                      return;
                    }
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
              if (tools.some(tool => tool?.name === "create_blank_drawing")) {
                throw new Error("Duplicate blank drawing tool");
              }
              if (input.tools.list().includes("create_blank_drawing")) tools.push(target.tool(
                "create_blank_drawing",
                "Create a clean blank DXF in the current project or a new project. The current project's previous drawing version remains restorable.",
                CreateBlankDrawingInput.shape,
                async args => {
                  const parsed = CreateBlankDrawingInput.safeParse(args);
                  const failure: TextResult = { content: [{ type: "text", text: "Blank drawing request invalid." }], isError: true };
                  if (!parsed.success) return failure;
                  try {
                    const result = await input.tools.execute("create_blank_drawing", parsed.data);
                    return { content: [{ type: "text", text: result.content }],
                      ...(result.isError !== undefined ? { isError: result.isError } : {}) };
                  } catch { return failure; }
                },
              ));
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
              // The vendor builds its base catalog before applying Studio's per-turn
              // restrictions. Keep the executor and permission checks authoritative.
              const advertised = tools.filter(tool => names.includes(tool.name));
              return target.createSdkMcpServer({ ...options, tools: advertised });
            };
            const value: unknown = Reflect.get(target, property);
            return typeof value === "function" ? value.bind(target) : value;
          },
        });
      },
    });
    for await (const ev of runner.run(runInput)) {
      if (meter !== null && ev.type === "usage") {
        // S2b-1: a budgeted turn that spent anything settles with a metered USD figure on
        // EVERY terminal path (timeout, rate limit, cancel, stream fault), not only on the
        // cap. Nothing observed and no SDK figure: leave total_cost_usd unmetered for review.
        const sdkCost = ev.usage.total_cost_usd;
        const sdkFigure = typeof sdkCost === "number" && Number.isFinite(sdkCost) && sdkCost >= 0;
        yield meter.hit || meter.hasObservedSpend() || sdkFigure
          ? { type: "usage", usage: settleUsage(meter, ev.usage) }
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
