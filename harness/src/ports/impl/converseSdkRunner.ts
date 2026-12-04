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
              return actualQuery.call(target, { ...query, options: { ...query.options,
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
    yield* runner.run(input);
  }
}
