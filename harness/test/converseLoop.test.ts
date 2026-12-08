/**
 * ConverseLoop unit tests — hermetic (fakes only, zero network, zero Anthropic).
 * Covers the section-18 turn machinery: the ONE-active-turn lock, persisted
 * monotonic seq + replay, read auto-dispatch, write -> proposed_run split turns,
 * confirm-resume dispatch, gate-deny relay, and the wire event vocabulary.
 */

import { describe, expect, it, vi } from "vitest";
import { createHash } from "node:crypto";

import {
  BadMessageError,
  ConverseLoop,
  SessionNotFoundError,
  TurnInProgressError,
} from "../src/agent/converseLoop.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { AppRunClientError } from "../src/ports/impl/appRunClient.js";
import { SPINE_SYSTEM_PROMPT } from "../src/agent/spineSystemPrompt.js";
import { FakeConverseRunner } from "../src/ports/fakes/fakeConverseRunner.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { HttpGateClient } from "../src/ports/impl/gateClient.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import { ConverseSdkRunner } from "../src/ports/impl/converseSdkRunner.js";
import { SPINE_TOOL_NAMES } from "../src/ports/index.js";
import { z } from "zod";
import type {
  ConverseEvent,
  ConverseRunInput,
  GateCheckContext,
  GateCheckResult,
  SessionRecord,
  SpineConverseRunner,
  SpineToolResult,
  StoredEvent,
} from "../src/ports/index.js";

const PACKET = {
  catalog: [{ name: "count-by-layer", description: "Count entities per layer", capabilities: ["drawing.read"] }],
  drawing: { id: "rooftop_demo", head_version: 3 },
  grant: { kind: "oauth", degraded: false },
};

/** A confirmation id only the (fake) app gate can produce. */
const APP_MINTED_CID = "app-minted-confirmation-1";

describe("plan-first campaign dispatch", () => {
  it("mounts both original tools for the live SDK with validated inputs and the loop permission bridge", async () => {
    type Handler = (args: Record<string, unknown>) => Promise<unknown>;
    const mounted = new Map<string, { shape: z.ZodRawShape; handler: Handler }>();
    let permissionHook: ConverseRunInput["canUseTool"] | undefined;
    const permission = vi.fn<ConverseRunInput["canUseTool"]>().mockResolvedValue({ behavior: "deny", message: "plan approval required" });
    const execute = vi.fn(async () => ({ content: "import result", isError: true }));
    const runner = new ConverseSdkRunner({
      grant: { kind: "oauth", oauthToken: "fake-original-sdk-token" }, model: "claude-sonnet-5",
      zodImport: () => import("zod"),
      sdkImport: async () => ({
        tool: (name: string, _description: string, shape: z.ZodRawShape, handler: Handler) => ({ name, shape, handler }),
        createSdkMcpServer: (options: { name: string; tools: Array<{ name: string; shape: z.ZodRawShape; handler: Handler }> }) => {
          if (options.name === "spine") for (const tool of options.tools) mounted.set(tool.name, tool);
          return options;
        },
        async *query({ options }: { options: { canUseTool: ConverseRunInput["canUseTool"] } }) {
          permissionHook = options.canUseTool;
          yield { type: "result", subtype: "success", result: "done", session_id: "original-sdk-session",
            total_cost_usd: 0, usage: { input_tokens: 0, output_tokens: 0 } };
        },
      }),
    });
    for await (const _event of runner.run({ systemPrompt: "test", userMessage: "inspect original",
      tools: { list: () => SPINE_TOOL_NAMES, execute }, canUseTool: permission })) { /* drain */ }
    expect(new Set(SPINE_TOOL_NAMES).size).toBe(SPINE_TOOL_NAMES.length);
    const material_id = "33333333-3333-4333-8333-333333333333";
    const sha256 = "a".repeat(64);
    const importArgs = { material_id, sha256,
      definition: { schema_version: 1, id: "uploaded", version: 1, title: "Uploaded original",
        fields: [{ id: "id", label: "ID", type: { kind: "identifier" }, nullable: false, sensitivity: "internal" }],
        key_fields: ["id"], reporting_time_zone: "UTC", retention_days: 30,
        lineage: { kind: "project_material", material_id, sha256, byte_length: 123 } },
      mapping: { schema_version: 1, fields: [{ field_id: "id", pointer: "/id", conversion: "identity" }] } };
    for (const [name, args] of [
      ["integration_inspect_original", { material_id }], ["integration_import_original", importArgs],
    ] as const) {
      const tool = mounted.get(name)!;
      expect(tool).toBeDefined();
      expect(z.strictObject(tool.shape).parse(args)).toEqual(args);
      expect(await tool.handler({ material_id: "invalid" })).toMatchObject({ isError: true });
      expect(await tool.handler(args)).toEqual({ content: [{ type: "text", text: "import result" }], isError: true });
      expect(execute).toHaveBeenLastCalledWith(name, args);
      expect(await permissionHook!("mcp__spine__" + name, args)).toMatchObject({ behavior: "deny" });
      expect(permission).toHaveBeenLastCalledWith("mcp__spine__" + name, args);
    }
    expect(execute).toHaveBeenCalledTimes(2);
  });

  it("offers original discovery and import in Plan, carrying inspected lineage only after approval", async () => {
    const material = "33333333-3333-4333-8333-333333333333";
    const digest = "a".repeat(64);
    const appRun = new FakeAppRunClient();
    appRun.originalInspectResult = { gate: { decision: "allow" }, result: {
      material_id: material, sha256: digest, byte_size: 123, truncated: false,
      arrays: [{ pointer: "/data", record_count: 2,
        fields: [{ pointer: "/id", inferred_type: "string", nullable_seen: false }] }],
    } };
    appRun.originalImportResult = { gate: { decision: "allow" }, result: {
      reference: { id: "uploaded", version: 1, digest: "b".repeat(64) }, revision: 1, rowCount: 2, status: "complete",
    } };
    const gate = new FakeGateClient();
    vi.spyOn(gate, "check").mockImplementation(async action => action === "propose_build_plan"
      ? { decision: "awaiting_approval", confirmation_id: "original-plan" } : { decision: "allow" });
    let step: (input: ConverseRunInput) => Promise<void> = async () => {};
    const runner: SpineConverseRunner = { async *run(input) {
      await step(input);
      yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
    } };
    const loop = new ConverseLoop({ runner, appRun, gate, store: new FakeSessionStore() });
    const session = await loop.createOrGetSession("tenant", "drawing");
    const events: ConverseEvent[] = [];
    const results: SpineToolResult[] = [];
    let importArgs: Record<string, unknown> = {};
    const turn = async (run: typeof step, confirm?: { confirmationId: string; approved: boolean }) => {
      step = run;
      const started = await loop.handleMessage({ sessionId: session.session_id, tenantId: "tenant",
        contextPacket: { inline_authoring: { plan_mode: true } },
        authoritySessionId: "app-session", authorityTurnId: "app-turn",
        ...(confirm ? { confirm } : { text: "Import my original" }), onEvent: event => events.push(event) });
      await started.done;
    };
    const attemptImport = async (input: ConverseRunInput) => {
      expect(input.tools.list()).toContain("integration_inspect_original");
      expect(input.tools.list()).toContain("integration_import_original");
      results.push(await input.tools.execute("integration_import_original", importArgs));
    };
    await turn(async input => {
      expect(input.tools.list()).toContain("integration_inspect_original");
      expect(input.tools.list()).toContain("integration_import_original");
      const inspected = await input.tools.execute("integration_inspect_original", { material_id: material });
      expect(inspected.isError).not.toBe(true);
      const source = JSON.parse(inspected.content);
      expect(source.truncated).toBe(false);
      importArgs = { material_id: source.material_id, sha256: source.sha256,
        definition: { schema_version: 1, id: "uploaded", version: 1, title: "Uploaded original",
          fields: [{ id: "id", label: "ID", type: { kind: "identifier" }, nullable: false, sensitivity: "internal" }],
          key_fields: ["id"], reporting_time_zone: "UTC", retention_days: 30,
          lineage: { kind: "project_material", material_id: source.material_id,
            sha256: source.sha256, byte_length: source.byte_size } },
        mapping: { schema_version: 1, fields: [{ field_id: "id", pointer: source.arrays[0].fields[0].pointer, conversion: "identity" }] },
        selection: { records_pointer: source.arrays[0].pointer } };
      await attemptImport(input);
    });
    expect(appRun.originalCalls.map(call => call.operation)).toEqual(["inspect"]);
    await turn(async input => {
      await input.tools.execute("propose_plan", { plan: {
        schema: "leaf.build-plan.v1", target: "studio", change_kind: "create", tool_name: "project-report",
        title: "Import original", summary: "Import the uploaded original", behavior: ["Create dataset"],
        inputs: [], output: "dataset", capabilities: ["drawing.read"], undo: "", assumptions: [], acceptance: [], answers: {},
      } });
    });
    await turn(attemptImport);
    expect(appRun.originalCalls.map(call => call.operation)).toEqual(["inspect"]);
    await turn(attemptImport, { confirmationId: "original-plan", approved: true });
    expect(results.map(result => result.isError === true)).toEqual([true, true, false]);
    expect(appRun.originalCalls.map(call => call.operation)).toEqual(["inspect", "import"]);
    expect(appRun.originalCalls[1]).toEqual({ operation: "import", tenantId: "tenant", input: importArgs,
      authority: { sessionId: "app-session", turnId: "app-turn" } });
    expect(JSON.parse(results[2]!.content)).toMatchObject({ rowCount: 2, status: "complete" });
    expect(events.filter(event => event.type === "error")).toEqual([]);
    const summaries = events.filter(event => event.type === "tool_call").map(event => event.data.args_summary);
    expect(summaries).toContain("inspect project original");
    expect(summaries).toContain("import project original");
    expect(appRun.methodLog).not.toContain("authorTool");
    appRun.originalImportResult = { gate: { decision: "deny", reason: "plan_not_approved" } };
    await turn(attemptImport);
    expect(results.at(-1)?.isError).toBe(true);
  });

  it.each(["dashboard", "report", "workflow"])("requires approval before creating a %s, including retries", async kind => {
    for (const approved of [false, true]) {
      const store = new FakeSessionStore();
      const campaigns = new Map<string, Record<string, unknown>>();
      const finishProject = vi.fn(async (_tenant: string, finish: Record<string, unknown>, key: string) => {
        if (!campaigns.has(key)) campaigns.set(key, { campaign_id: "campaign-1", title: finish.title });
        return campaigns.get(key)!;
      });
      const appRun = Object.assign(new FakeAppRunClient(), { finishProject });
      const gate = new FakeGateClient();
      const check = vi.spyOn(gate, "check").mockImplementation(async action => action === "propose_build_plan"
        ? { decision: "awaiting_approval", confirmation_id: "campaign-plan" }
        : { decision: "allow" });
      let step: (input: ConverseRunInput) => Promise<void> = async () => {};
      const runner: SpineConverseRunner = { async *run(input) {
        await step(input);
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      } };
      const loop = new ConverseLoop({ runner, appRun, gate, store });
      const session = await loop.createOrGetSession("tenant", "drawing");
      const finish = { title: `Build a ${kind}`, prompt: `Create my ${kind}`, delivery_profile: kind,
        intended_user: "Project owner", workflow: `Open the ${kind}`, artifact_refs: [] };
      const plan = { schema: "leaf.build-plan.v1", target: "studio", change_kind: "create", tool_name: `project-${kind}`,
        title: finish.title, summary: finish.prompt, behavior: [`Show the ${kind}`], inputs: [], output: kind,
        capabilities: ["drawing.read"], undo: "", assumptions: [], acceptance: [], answers: {} };
      const results: SpineToolResult[] = [];
      const offers: boolean[] = [];
      const permissions: string[] = [];
      const attempt = async (input: ConverseRunInput) => {
        offers.push(input.tools.list().includes("finish_project"));
        permissions.push((await input.canUseTool("mcp__spine__finish_project", finish)).behavior);
        results.push(await input.tools.execute("finish_project", { ...finish, plan_turn: false }));
        results.push(await input.tools.execute("mcp__spine__finish_project", { ...finish, plan_turn: false }));
      };
      const events: ConverseEvent[] = [];
      const turn = async (run: typeof step, confirm?: { confirmationId: string; approved: boolean }, authoritySessionId = "app-session") => {
        step = run;
        const started = await loop.handleMessage({ sessionId: session.session_id, tenantId: "tenant",
          contextPacket: { inline_authoring: { plan_mode: true } }, authoritySessionId, authorityTurnId: "app-turn",
          ...(confirm ? { confirm } : { text: "Continue" }), onEvent: event => events.push(event) });
        await started.done;
        expect(events.filter(event => event.type === "error")).toEqual([]);
      };
      await turn(attempt);
      expect(campaigns.size).toBe(0);
      await turn(async input => { results.push(await input.tools.execute("propose_plan", { plan })); });
      expect(events.some(event => event.type === "plan_proposed")).toBe(true);
      await turn(attempt); // direct dispatch and retry with a pending card
      expect(campaigns.size).toBe(0);
      expect(finishProject).not.toHaveBeenCalled();
      expect(results.filter(result => result.isError)).toHaveLength(4);
      await turn(attempt, { confirmationId: "campaign-plan", approved });
      await turn(attempt); // retry after the decision
      expect(campaigns.size).toBe(approved ? 1 : 0);
      expect(finishProject).toHaveBeenCalledTimes(approved ? 4 : 0);
      expect(offers).toEqual([false, false, approved, approved]);
      expect(permissions).toEqual(["deny", "deny", approved ? "allow" : "deny", approved ? "allow" : "deny"]);
      if (approved) {
        expect(check).toHaveBeenCalledWith("finish_project", finish, expect.objectContaining({
          authoritySessionId: "app-session", authorityTurnId: "app-turn", plan_turn: true }));
        const calls = finishProject.mock.calls.length;
        await turn(attempt, undefined, "foreign-app-session");
        expect(finishProject).toHaveBeenCalledTimes(calls);
        check.mockResolvedValue({ decision: "deny", reason: "plan_not_approved" });
        await turn(attempt); // server remains authoritative despite the local approval
        expect(finishProject).toHaveBeenCalledTimes(calls);
      }
      expect(check.mock.calls.length).toBeGreaterThan(0);
      expect(check.mock.calls.every(([, , ctx]) => ctx.plan_turn === true)).toBe(true);
    }
  });

  it("preserves ordinary finish_project dispatch when plan mode is off", async () => {
    const finishProject = vi.fn(async () => ({ campaign_id: "ordinary-campaign" }));
    const gate = new FakeGateClient();
    const check = vi.spyOn(gate, "check").mockResolvedValue({ decision: "allow" });
    const results: SpineToolResult[] = [];
    const runner: SpineConverseRunner = { async *run(input) {
      results.push(await input.tools.execute("finish_project", { title: "Report", prompt: "Create a report",
        delivery_profile: "report", intended_user: "Owner", workflow: "Open report", artifact_refs: [], plan_turn: true }));
      yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
    } };
    const loop = new ConverseLoop({ runner, gate, appRun: Object.assign(new FakeAppRunClient(), { finishProject }),
      store: new FakeSessionStore() });
    const session = await loop.createOrGetSession("tenant", "drawing");
    const turn = await loop.handleMessage({ sessionId: session.session_id, tenantId: "tenant", text: "Finish",
      contextPacket: PACKET, onEvent: () => {} });
    await turn.done;
    expect(results).toHaveLength(1);
    expect(results[0]?.isError).not.toBe(true);
    expect(finishProject).toHaveBeenCalledTimes(1);
    expect(check).toHaveBeenCalledWith("finish_project", expect.any(Object), expect.not.objectContaining({ plan_turn: expect.anything() }));
    expect(check.mock.calls[0]![2]).not.toHaveProperty("plan_turn");
  });

  it.each([undefined, false, true])("sends only the trusted gate context plan_turn (%s)", async planTurn => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ decision: "allow" })));
    const gate = new HttpGateClient({ appBaseUrl: "http://app", dispatchSecret: "test-secret", fetchImpl });
    await gate.check("finish_project", { plan_turn: planTurn !== true }, {
      tenantId: "tenant", sessionId: "session", turnId: "turn", plan_turn: planTurn,
    });
    const body = JSON.parse(fetchImpl.mock.calls[0]![1]!.body as string);
    if (planTurn === true) expect(body).toHaveProperty("plan_turn", true);
    else expect(body).not.toHaveProperty("plan_turn");
    expect(body.args.plan_turn).toBe(planTurn !== true);
  });
});

describe("private project photo inspection", () => {
  const org = "11111111-1111-4111-8111-111111111111";
  const project = "22222222-2222-4222-8222-222222222222";
  const material = "33333333-3333-4333-8333-333333333333";
  const bytes = Buffer.from([255, 216, 255, ...Buffer.from("DISTINCTIVE_PRIVATE_PIXELS"), 255, 217]);
  const hash = createHash("sha256").update(bytes).digest("hex");
  const common = { org_id: org, project_id: project, session_id: "app-session", turn_id: "app-turn",
    source: { project_id: project, revision: 0, digest: null }, assignment_basis: "no_saved_page" };
  const previewArgs = { op: "preview", material_id: material, expected_preview_sha256: hash,
    expected_revision: 0, expected_digest: null };

  it.each(["success", "deny", "throw", "foreign", "alias", "authority"])(
    "keeps pixels and raw errors out of durable evidence (%s)", async mode => {
      const { projectPhotoResult, PHOTO_FAILURE } = await import("../src/agent/projectPhotoInspection.js");
      const appRun = new FakeAppRunClient();
      const callback = vi.spyOn(appRun, "inspectProjectPhoto").mockImplementation(async (_tenant, _session, body) => {
        if (mode === "throw") throw new Error(`RAW_BACKEND_ERROR ${bytes.toString("base64")}`);
        return body.op === "catalog" ? { ...common, schema: "leaf.project-material-catalog.v1", next_cursor: null, page_count: 1,
          materials: [{ material_id: material, name: "cake.jpg", media_type: "image/jpeg", byte_size: 100,
            sha256: "b".repeat(64), preview_sha256: hash, width: 10, height: 10,
            created_at: "2026-11-01T00:00:00Z", assignments: [] }] }
          : { ...common, project_id: mode === "foreign" ? org : project, schema: "leaf.project-material-image.v1",
            material_id: material, original_sha256: "b".repeat(64), preview_sha256: hash, sha256: hash,
            media_type: "image/jpeg", byte_size: bytes.length, data: bytes.toString("base64"), assignments: [] };
      });
      const gate = new FakeGateClient();
      const check = vi.spyOn(gate, "check").mockResolvedValue({ decision: mode === "deny" ? "deny" : "allow",
        reason: "RAW_BACKEND_ERROR" });
      const store = new FakeSessionStore();
      const results: SpineToolResult[] = [];
      const runner: SpineConverseRunner = { async *run(input) {
        expect(await input.canUseTool("mcp__services__inspect_project_photo", {})).toMatchObject({ behavior: "deny" });
        results.push(await input.tools.execute(mode === "alias" ? "mcp__services__inspect_project_photo" : "inspect_project_photo", { op: "catalog" }));
        results.push(await input.tools.execute("inspect_project_photo", previewArgs));
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      } };
      const loop = new ConverseLoop({ runner, appRun, gate, store });
      const session = await loop.createOrGetSession(org, "photos");
      const emitted: ConverseEvent[] = [];
      const turn = await loop.handleMessage({ sessionId: session.session_id, tenantId: org, text: "Inspect my photo",
        contextPacket: {}, ...(mode === "authority" ? {} : { authoritySessionId: "app-session", authorityTurnId: "app-turn" }),
        onEvent: event => emitted.push(event) });
      await turn.done;
      const durable = JSON.stringify([emitted, await store.eventsAfter(session.session_id, 0), results]);
      expect(durable).not.toContain(bytes.toString("base64"));
      expect(durable).not.toContain("RAW_BACKEND_ERROR");
      const projected = projectPhotoResult(results[1]!);
      if (mode === "success") {
        expect(projected.content.some(block => block.type === "image")).toBe(true);
        expect(check).toHaveBeenCalledWith("inspect_project_photo", previewArgs, expect.objectContaining({
          authoritySessionId: "app-session", authorityTurnId: "app-turn" }));
        expect(callback).toHaveBeenCalledTimes(2);
      } else {
        expect(projected).toEqual({ content: [{ type: "text", text: PHOTO_FAILURE }], isError: true });
        if (["deny", "alias", "authority"].includes(mode)) expect(callback).not.toHaveBeenCalled();
      }
    },
  );
});

describe("private portfolio proposal projection", () => {
  const org = "11111111-1111-4111-8111-111111111111";
  const project = "22222222-2222-4222-8222-222222222222";
  const body = { instruction: "Shorten the headline", expected_revision: 7, expected_digest: "a".repeat(64) };
  const proposal = () => ({
    source: { project_id: project, revision: 7, digest: body.expected_digest },
    proposed_document: {
      schema: "leaf.portfolio.v1", name: "Jessica", headline: "Cakes", introduction: "", about: "",
      contact: { email: "", location: "" }, resume: [], theme: "light",
      categories: [{ slug: "cakes", title: "Cakes", description: "", hero: 0,
        images: Array.from({ length: 94 }, (_, index) => ({
          material_id: `33333333-3333-4333-8333-${String(index).padStart(12, "0")}`,
          sha256: "b".repeat(64), preview_sha256: "c".repeat(64), title: "", alt: "Cake",
        })) }],
    },
    proposed_digest: "d".repeat(64), edits: [{ id: "f0002", value: "Cakes" }],
    model: "claude-haiku-5-5", usage: { input_tokens: 10 },
  });

  async function runProposal(options: {
    args?: Record<string, unknown>; value?: Record<string, unknown>;
    deny?: boolean; noContext?: boolean; noAuthority?: boolean; tool?: string;
  } = {}) {
    const appRun = new FakeAppRunClient();
    appRun.pageProposalResult = options.value ?? proposal();
    const gate = new FakeGateClient();
    const check = vi.spyOn(gate, "check").mockResolvedValue({ decision: options.deny ? "deny" : "allow" });
    const store = new FakeSessionStore();
    const results: SpineToolResult[] = [];
    const runner: SpineConverseRunner = {
      async *run(input) {
        expect(await input.canUseTool("mcp__spine__propose_project_page", body)).toMatchObject({ behavior: "allow" });
        if (options.tool === "mcp__services__propose_project_page") {
          expect(await input.canUseTool(options.tool, body)).toMatchObject({ behavior: "deny" });
        }
        results.push(await input.tools.execute(options.tool ?? "propose_project_page", options.args ?? body));
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession(org, "portfolio");
    const turn = await loop.handleMessage({
      sessionId: session.session_id, tenantId: org, text: "Shorten my portfolio headline",
      contextPacket: options.noContext ? PACKET : { ...PACKET, project_material_context: {
        schema: "leaf.project-material-context.v1", org_id: org, project_id: project,
        page: { revision: 7, digest: body.expected_digest },
      } }, ...(options.noAuthority ? {} : { authoritySessionId: "app-session", authorityTurnId: "app-turn" }),
    });
    await turn.done;
    return { appRun, check, results, events: await store.eventsAfter(session.session_id, 0) };
  }

  it("emits the complete 94-photo UI result and short model text after the normal gate", async () => {
    const { appRun, check, results, events } = await runProposal();
    expect(check).toHaveBeenCalledWith("propose_project_page", body, expect.objectContaining({
      authoritySessionId: "app-session", authorityTurnId: "app-turn",
    }));
    expect(appRun.pageProposalCalls).toEqual([{
      tenantId: org, sessionId: "app-session", body,
      authority: { sessionId: "app-session", turnId: "app-turn" },
    }]);
    expect(results[0]?.isError).toBeUndefined();
    expect(results[0]?.content.length).toBeLessThan(200);
    expect(results[0]?.content).toContain("revision 7");
    expect(results[0]?.content).not.toContain("material_id");
    expect(ofType(events, "tool_result")[0]?.data).toMatchObject({
      tool: "propose_project_page", ok: true, result: proposal(),
    });
  });

  it.each([
    { ...body, session_id: "model-selected" }, { ...body, expected_revision: true },
    { ...body, expected_revision: "7" }, { ...body, instruction: " " },
    { ...body, expected_digest: "A".repeat(64) }, { ...body, instruction: "x".repeat(4001) },
  ])("rejects closed typed args before policy or HTTP: %j", async args => {
    const { appRun, check, results, events } = await runProposal({ args });
    expect(check).not.toHaveBeenCalled();
    expect(appRun.pageProposalCalls).toHaveLength(0);
    expect(results[0]?.isError).toBe(true);
    expect(ofType(events, "tool_result")[0]?.data).not.toHaveProperty("result");
  });

  it.each(["deny", "context", "authority", "project", "revision", "digest", "extra", "document", "usage", "edits", "oversize"])(
    "never projects a failed or foreign proposal: %s", async failure => {
      const value: Record<string, unknown> = proposal();
      if (failure === "project") value.source = { ...proposal().source, project_id: org };
      if (failure === "revision") value.source = { ...proposal().source, revision: 8 };
      if (failure === "digest") value.source = { ...proposal().source, digest: "b".repeat(64) };
      if (failure === "extra") value.authority = "foreign";
      if (failure === "document") value.proposed_document = { schema: "leaf.portfolio.v1" };
      if (failure === "usage") value.usage = { input_tokens: -1 };
      if (failure === "edits") value.edits = [{ id: "f0002", value: "a" }, { id: "f0002", value: "b" }];
      if (failure === "oversize") value.proposed_document = { text: "x".repeat(1024 * 1024) };
      const { appRun, results, events } = await runProposal({
        value, deny: failure === "deny", noContext: failure === "context", noAuthority: failure === "authority",
      });
      expect(results[0]?.isError).toBe(true);
      expect(ofType(events, "tool_result")[0]?.data).not.toHaveProperty("result");
      if (["deny", "context", "authority"].includes(failure)) expect(appRun.pageProposalCalls).toHaveLength(0);
    },
  );

  it("never projects arbitrary other tool output", async () => {
    const { appRun, events } = await runProposal({ tool: "propose_overlay", args: { tokens: { surface: "dense" } } });
    expect(appRun.pageProposalCalls).toHaveLength(0);
    expect(ofType(events, "tool_result")[0]?.data).not.toHaveProperty("result");
  });

  it("refuses a proposal tool under another MCP server name before policy or HTTP", async () => {
    const { appRun, check, results, events } = await runProposal({ tool: "mcp__services__propose_project_page" });
    expect(check).not.toHaveBeenCalled();
    expect(appRun.pageProposalCalls).toHaveLength(0);
    expect(results[0]?.isError).toBe(true);
    expect(ofType(events, "tool_result")).toHaveLength(0);
  });

  it("dispatches the exact private MCP name through the normal gate", async () => {
    const { appRun, check, results, events } = await runProposal({ tool: "mcp__spine__propose_project_page" });
    expect(check).toHaveBeenCalledWith("propose_project_page", body, expect.any(Object));
    expect(appRun.pageProposalCalls).toHaveLength(1);
    expect(results[0]?.isError).toBeUndefined();
    expect(ofType(events, "tool_result")[0]?.data).toMatchObject({ tool: "propose_project_page", ok: true, result: proposal() });
  });
});

function makeLoop() {
  const runner = new FakeConverseRunner();
  const appRun = new FakeAppRunClient();
  const gate = new FakeGateClient();
  const store = new FakeSessionStore();
  const loop = new ConverseLoop(
    { runner, appRun, gate, store },
    { model: "claude-sonnet-5" },
  );
  return { loop, runner, appRun, gate, store };
}

function makeApprovalLoop() {
  const fixture = makeLoop();
  fixture.gate.approvalRequired.add("run_drawing_edit_tool");
  return fixture;
}

async function sendText(
  loop: ConverseLoop,
  session: SessionRecord,
  text: string,
  onEvent?: (ev: ConverseEvent) => void,
): Promise<string> {
  const { turnId, done } = await loop.handleMessage({
    sessionId: session.session_id,
    tenantId: session.tenant_id,
    text,
    contextPacket: PACKET,
    ...(onEvent ? { onEvent } : {}),
  });
  await done;
  return turnId;
}

function ofType(events: StoredEvent[], type: string): StoredEvent[] {
  return events.filter((e) => e.type === type);
}

/**
 * Model the app gate's request_confirmation policy (always-confirm, rung 0,
 * NOT tenant-tightenable): the verdict is awaiting_approval and the APP mints
 * the confirmation id — the harness never mints one (wire contract section 6).
 */
function gateAlwaysConfirms(gate: FakeGateClient, confirmationId: string): void {
  const origCheck = gate.check.bind(gate);
  gate.check = async (action: string, args: Record<string, unknown>, ctx: GateCheckContext) => {
    if (action !== "request_confirmation") return origCheck(action, args, ctx);
    const verdict: GateCheckResult = {
      decision: "awaiting_approval",
      confirmation_id: confirmationId,
      reason: "user confirmation required",
      policy: "always_confirm",
      rung: "R0",
    };
    gate.checks.push({ action, args, ctx, decision: verdict.decision });
    return verdict;
  };
}

describe("ConverseLoop — sessions", () => {
  it("createOrGetSession is idempotent per (tenant, drawing)", async () => {
    const { loop } = makeLoop();
    const a = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const b = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const c = await loop.createOrGetSession("demo-tenant", "other_drawing");
    expect(b.session_id).toBe(a.session_id);
    expect(c.session_id).not.toBe(a.session_id);
    expect(a.status).toBe("idle");
  });

  it("tenant mismatch answers session_not_found (no existence oracle)", async () => {
    const { loop } = makeLoop();
    const s = await loop.createOrGetSession("tenant-a", "rooftop_demo");
    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "tenant-b",
        text: "hello",
        contextPacket: PACKET,
      }),
    ).rejects.toBeInstanceOf(SessionNotFoundError);
  });

  it("treats images as a user message, and still refuses images on a confirm", async () => {
    // POST /turn accepts an image with no caption, so the loop has to as well —
    // otherwise the boundary says yes and the loop throws on a body it just
    // approved. What stays true is the real invariant: a turn is EITHER a user
    // message or a confirmation.
    const { loop } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const images = [{ media_type: "image/png", data: "iVBORw0KGgo=" }];
    const started = await loop.handleMessage({
      sessionId: s.session_id, tenantId: "demo-tenant", images, contextPacket: PACKET,
    });
    await started.done;
    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "demo-tenant",
        images,
        confirm: { confirmationId: "x", approved: true },
        contextPacket: PACKET,
      }),
    ).rejects.toBeInstanceOf(BadMessageError);
  });

  it("requires exactly one of text | confirm", async () => {
    const { loop } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await expect(
      loop.handleMessage({ sessionId: s.session_id, tenantId: "demo-tenant", contextPacket: PACKET }),
    ).rejects.toBeInstanceOf(BadMessageError);
    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "demo-tenant",
        text: "hi",
        confirm: { confirmationId: "x", approved: true },
        contextPacket: PACKET,
      }),
    ).rejects.toBeInstanceOf(BadMessageError);
  });

  it("clears a stale SDK resume id when the fresh recovery also fails", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const runner: SpineConverseRunner = {
      async *run() {
        yield {
          type: "done",
          stopReason: "error",
          sdkSessionId: null,
          sdkSessionReset: true,
          error: { error_code: "internal", message: "fresh query failed", retryable: false },
        };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await store.updateSession(session.session_id, { sdk_session_id: "stale-sdk-session" });

    await sendText(loop, session, "hello");

    expect((await store.getSession(session.session_id))!.sdk_session_id).toBeNull();
  });

  it("keeps a thrown runner exception out of the durable public error", async () => {
    const errorLog = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const runner: SpineConverseRunner = {
      async *run() {
        throw new Error(
          "mysql://operator:secret@db.internal/leaf?session=018f5f5d-7b1c-7000-8000-000000000001",
        );
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    await sendText(loop, session, "hello");

    const events = await store.eventsAfter(session.session_id, 0);
    const error = ofType(events, "error")[0]!;
    expect(error.data).toEqual({
      error: {
        error_code: "internal",
        message: "Agent conversation failed",
        retryable: false,
      },
      degraded_mode: false,
    });
    expect(JSON.stringify(events)).not.toContain("mysql://");
    expect(JSON.stringify(events)).not.toContain("018f5f5d");
    expect(errorLog).toHaveBeenCalledWith(
      "[leaf-harness] conversation runner failed code=unclassified",
    );
    expect(errorLog.mock.calls.flat().join(" ")).not.toContain("mysql://");
    errorLog.mockRestore();
  });

  it("logs an allowlisted runner stage without changing the public error", async () => {
    const errorLog = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const runner: SpineConverseRunner = {
      async *run() {
        throw new Error("agent_sdk_turn_query_failed");
      },
    };
    const store = new FakeSessionStore();
    const loop = new ConverseLoop({
      runner,
      appRun: new FakeAppRunClient(),
      gate: new FakeGateClient(),
      store,
    });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    await sendText(loop, session, "hello");

    expect(errorLog).toHaveBeenCalledWith(
      "[leaf-harness] conversation runner failed code=agent_sdk_turn_query_failed",
    );
    const events = await store.eventsAfter(session.session_id, 0);
    expect(ofType(events, "error")[0]!.data).toEqual({
      error: {
        error_code: "internal",
        message: "Agent conversation failed",
        retryable: false,
      },
      degraded_mode: false,
    });
    errorLog.mockRestore();
  });
});

describe("ConverseLoop — turn lock", () => {
  it("publishes terminal only after the private turn lock is released", async () => {
    const runner = new FakeConverseRunner();
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const realEndTurn = store.endTurn.bind(store);
    let enteredEndTurn!: () => void;
    const endTurnEntered = new Promise<void>((resolve) => { enteredEndTurn = resolve; });
    let releaseEndTurn!: () => void;
    const endTurnBarrier = new Promise<void>((resolve) => { releaseEndTurn = resolve; });
    store.endTurn = async (...args) => {
      enteredEndTurn();
      await endTurnBarrier;
      await realEndTurn(...args);
    };
    const terminalSnapshots: Array<{ activeTurnId: string | null; seq: number }> = [];
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const started = await loop.handleMessage({
      sessionId: session.session_id,
      tenantId: session.tenant_id,
      text: "hello",
      contextPacket: PACKET,
      onEvent: (event) => {
        if (event.type === "turn_complete") {
          void store.getActiveTurn(session.session_id).then((active) => {
            terminalSnapshots.push({ activeTurnId: active?.turn_id ?? null, seq: event.seq });
          });
        }
      },
    });

    await endTurnEntered;
    const persisted = await store.eventsAfter(session.session_id, 0);
    expect(ofType(persisted, "turn_complete")).toHaveLength(1);
    expect(terminalSnapshots).toHaveLength(0);

    releaseEndTurn();
    await started.done;
    await Promise.resolve();
    expect(terminalSnapshots).toEqual([{
      activeTurnId: null,
      seq: ofType(persisted, "turn_complete")[0]!.seq,
    }]);
  });

  it("does not publish terminal when private lock release fails", async () => {
    const runner = new FakeConverseRunner();
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    store.endTurn = async () => {
      throw new Error("injected durable release failure");
    };
    const live: ConverseEvent[] = [];
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const started = await loop.handleMessage({
      sessionId: session.session_id,
      tenantId: session.tenant_id,
      text: "hello",
      contextPacket: PACKET,
      onEvent: (event) => live.push(event),
    });
    await started.done;

    expect(ofType(await store.eventsAfter(session.session_id, 0), "turn_complete")).toHaveLength(1);
    expect(live.some((event) => event.type === "turn_complete")).toBe(false);
    expect((await store.getActiveTurn(session.session_id))?.turn_id).toBe(started.turnId);
  });

  it("a second message during an active turn -> TurnInProgressError carrying the active turnId", async () => {
    const { loop, runner, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    let release!: () => void;
    runner.slowGate = new Promise<void>((r) => {
      release = r;
    });

    const first = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      text: "SLOW think about it",
      contextPacket: PACKET,
    });

    const second = loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      text: "second message",
      contextPacket: PACKET,
    });
    await expect(second).rejects.toBeInstanceOf(TurnInProgressError);
    await expect(second).rejects.toMatchObject({ turnId: first.turnId });

    release();
    await first.done;

    // Lock released: the next message starts a fresh turn.
    const third = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      text: "hello again",
      contextPacket: PACKET,
    });
    await third.done;
    expect(third.turnId).not.toBe(first.turnId);
    expect((await store.getSession(s.session_id))?.status).toBe("idle");
  });

  it("a confirm during an active turn -> TurnInProgressError WITHOUT consuming the confirmation", async () => {
    const { loop, runner, appRun, gate, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    // Propose a write -> pending confirmation.
    await sendText(loop, s, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );

    // Occupy the turn lock with a slow-gated turn.
    let release!: () => void;
    runner.slowGate = new Promise<void>((r) => {
      release = r;
    });
    const slow = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      text: "SLOW hold the lock",
      contextPacket: PACKET,
    });

    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "demo-tenant",
        confirm: { confirmationId: cid, approved: true },
        contextPacket: PACKET,
      }),
    ).rejects.toBeInstanceOf(TurnInProgressError);
    // The 409 did NOT burn the approval: the record is still pending...
    expect((await store.getConfirmation(cid))!.status).toBe("pending");

    release();
    await slow.done;

    // ...so the client's retry after the active turn ends still dispatches.
    gate.grant(cid);
    const retry = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await retry.done;
    expect(appRun.submitCalls.some((c) => c.tool === "add-panel")).toBe(true);
    expect((await store.getConfirmation(cid))!.status).toBe("approved");
  });
});

describe("ConverseLoop — seq + replay", () => {
  it("seq is per-session monotonic and eventsAfter replays only seq > afterSeq", async () => {
    const { loop, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const live: ConverseEvent[] = [];
    await sendText(loop, s, "hello", (ev) => live.push(ev));
    await sendText(loop, s, "STATE:summary");

    const all = await store.eventsAfter(s.session_id, 0);
    expect(all.length).toBeGreaterThan(4);
    for (let i = 0; i < all.length; i++) expect(all[i]!.seq).toBe(i + 1);

    const after = await store.eventsAfter(s.session_id, 3);
    expect(after.every((e) => e.seq > 3)).toBe(true);
    expect(after.length).toBe(all.length - 3);

    // Live fan-out mirrors the persisted transcript (same seq, same envelope).
    expect(live.length).toBeGreaterThan(0);
    expect(live[0]).toMatchObject({ v: 1, session_id: s.session_id, seq: 1, type: "turn_started" });
    expect(live[0]!.data).toMatchObject({ model: "claude-sonnet-5" });
  });
});

describe("ConverseLoop — read auto-dispatch", () => {
  it("proposes an overlay for the app session using the current app turn authority", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    // This test isolates transport after the app gate permits the preview.
    vi.spyOn(gate, "check").mockResolvedValue({ decision: "allow" });
    const store = new FakeSessionStore();
    const results: SpineToolResult[] = [];
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        results.push(await input.tools.execute("propose_overlay", {
          tokens: { "color.border": "#123456" }, request_text: "preview",
          session_id: "caller-selected-session", subject: "caller-selected-subject", role: "owner",
        }));
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "overlay-sdk-session" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const turn = await loop.handleMessage({
      sessionId: session.session_id, tenantId: session.tenant_id,
      text: "Preview a border change", contextPacket: PACKET,
      authoritySessionId: "app-session-1", authorityTurnId: "app-turn-1",
    });
    await turn.done;
    expect(results[0]?.isError).toBeUndefined();
    expect(appRun.proposeOverlayCalls).toEqual([{
      tenantId: "demo-tenant", sessionId: "app-session-1",
      tokens: { "color.border": "#123456" }, requestText: "preview",
      authority: { sessionId: "app-session-1", turnId: "app-turn-1" },
    }]);
  });

  it("denies the SDK Skill tool through the live loop permission bridge", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    let verdict: Awaited<ReturnType<ConverseRunInput["canUseTool"]>> | undefined;
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        verdict = await input.canUseTool("Skill", { skill: "drawing-help" });
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "skill-sdk-session" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, session, "Use the drawing skill");

    expect(verdict).toMatchObject({ behavior: "deny" });
    expect(gate.checks).toHaveLength(0);
    expect(appRun.submitCalls).toHaveLength(0);
  });

  it("ask_user emits one bounded question, uses a read-only gate action, and never dispatches", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const results: Array<{ content: string; isError?: boolean }> = [];
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        const ask = async (args: Record<string, unknown>) => {
          const permission = await input.canUseTool("mcp__spine__ask_user", args);
          if (permission.behavior === "deny") throw new Error(permission.message);
          const result = await input.tools.execute("ask_user", permission.updatedInput);
          results.push(result);
        };
        await ask({
          question: "Which drawing should I inspect?",
          options: [
            { label: "Current drawing", description: "Use the open drawing" },
            { label: "Choose another", description: "Select a different drawing" },
          ],
        });
        await ask({
          question: "A second question",
          options: [{ label: "One" }, { label: "Two" }],
        });
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "ask-sdk-session" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, session, "I need a choice");

    const questions = ofType(await store.eventsAfter(session.session_id, 0), "question_required");
    expect(questions).toHaveLength(1);
    expect(questions[0]!.data).toMatchObject({
      question: "Which drawing should I inspect?",
      options: [
        { label: "Current drawing", description: "Use the open drawing" },
        { label: "Choose another", description: "Select a different drawing" },
      ],
    });
    expect(questions[0]!.data.question_id).toMatch(/^[0-9a-f-]{36}$/i);
    expect(results[0]!.isError).toBeUndefined();
    expect(results[1]).toMatchObject({ isError: true, content: expect.stringContaining("only one question") });
    expect(gate.checks.map((check) => ({ action: check.action, args: check.args }))).toEqual([
      { action: "read_platform_state", args: { what: "capabilities" } },
      { action: "read_platform_state", args: { what: "capabilities" } },
    ]);
    expect(appRun.submitCalls).toHaveLength(0);
  });

  it("ask_user rejects invalid bounds without emitting a question", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const results: Array<{ content: string; isError?: boolean }> = [];
    const invalidCalls = [
      { question: "Too few", options: [{ label: "Only" }] },
      { question: "x".repeat(501), options: [{ label: "One" }, { label: "Two" }] },
      { question: "Untrimmed", options: [{ label: " One" }, { label: "Two" }] },
      { question: "Long description", options: [{ label: "One", description: "x".repeat(301) }, { label: "Two" }] },
      // Review round 1: well-typed is not enough. An empty question renders a
      // card asking nothing; an empty label renders a blank disabled button in
      // the live web card. The pre-port implementation rejected both.
      { question: "   ", options: [{ label: "One" }, { label: "Two" }] },
      { question: "Blank label", options: [{ label: "" }, { label: "Two" }] },
    ];
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        for (const args of invalidCalls) results.push(await input.tools.execute("ask_user", args));
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "ask-invalid-sdk-session" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, session, "I need a choice");

    expect(results).toHaveLength(invalidCalls.length);
    for (const result of results) expect(result.isError).toBe(true);
    expect(ofType(await store.eventsAfter(session.session_id, 0), "question_required")).toHaveLength(0);
    expect(appRun.submitCalls).toHaveLength(0);
  });

  it.each(["success", "commit", "manifest", "effective", "digest", "session", "turn", "script"])(
    "authored_view carries pinned structured identity without execution (%s)", async mode => {
      const appRun = new FakeAppRunClient();
      const digest = `sha256:${"a".repeat(64)}`;
      appRun.catalog = [{ name: "arbitrary-view", kind: mode === "script" ? "script" : "view",
        description: "An authored view", capabilities: ["drawing.read"],
        execution_class: mode === "script" ? "batch" : "instant", batch_fallback: true,
        catalog_digest: mode === "digest" ? `sha256:${"b".repeat(64)}` : digest,
        catalog_commit: mode === "commit" ? undefined : "c".repeat(40),
        tool_manifest_sha256: mode === "manifest" ? "a".repeat(64) : digest,
        effective_catalog_digest: mode === "effective" ? `sha256:${"d".repeat(64)}` : "d".repeat(64) }];
      const results: SpineToolResult[] = [];
      const runner: SpineConverseRunner = { async *run(input) {
        results.push(await input.tools.execute("run_capability", { tool: "arbitrary-view", params: {} }));
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      } };
      const store = new FakeSessionStore(), gate = new FakeGateClient();
      const loop = new ConverseLoop({ runner, appRun, store, gate });
      const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
      const turn = await loop.handleMessage({ sessionId: session.session_id, tenantId: session.tenant_id,
        text: "Open my authored view", contextPacket: PACKET,
        ...(mode === "session" ? {} : { authoritySessionId: "app-view-session" }),
        ...(mode === "turn" ? {} : { authorityTurnId: "app-view-turn" }) });
      await turn.done;
      const events = await store.eventsAfter(session.session_id, 0);
      const result = ofType(events, "tool_result")[0]!.data;
      if (mode === "script") {
        expect(appRun.submitCalls).toHaveLength(1);
        expect(ofType(events, "job_linked")).toHaveLength(1);
        expect(result.result).toBeUndefined();
        return;
      }
      expect(appRun.submitCalls).toHaveLength(0);
      expect(ofType(events, "job_linked")).toHaveLength(0);
      if (mode !== "success") {
        expect(result.ok).toBe(false);
        expect(result.result).toBeUndefined();
        expect(results[0]!.isError).toBe(true);
      } else {
        const descriptor = { contract: "leaf.authored-view.v1", kind: "view", route: "view",
          tool: "arbitrary-view", tenant_id: "demo-tenant", session_id: "app-view-session", turn_id: "app-view-turn",
          catalog_commit: "c".repeat(40), effective_catalog_digest: "d".repeat(64),
          tool_manifest_sha256: digest, catalog_digest: digest };
        expect(result).toMatchObject({ tool: "run_capability", ok: true, result: descriptor });
        expect(JSON.parse(results[0]!.content)).toEqual(descriptor);
        expect(gate.checks.some(check => check.action === "run_read_tool")).toBe(true);
      }
    });

  it("run_capability on a READ tool dispatches inline via the wait path", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    appRun.drawingHead = 1;
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const turn = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: s.tenant_id,
      text: "RUN:count-by-layer",
      contextPacket: PACKET,
      authoritySessionId: "app-session-1",
      authorityTurnId: "app-turn-1",
    });
    await turn.done;

    // Dispatch returns only the accepted job identity; polling happens after the durable link.
    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).toMatchObject({
      tenantId: "demo-tenant",
      authoritySessionId: "app-session-1",
      authorityTurnId: "app-turn-1",
      tool: "count-by-layer",
      params: {},
      dwg: "rooftop_demo",
      drawingVersion: 1,
      wait: false,
    });

    // The gate ran before the execution — in the app policy catalog's vocabulary.
    expect(gate.checks.some((c) => c.action === "run_read_tool" && c.decision === "allow")).toBe(true);

    const events = await store.eventsAfter(s.session_id, 0);
    expect(ofType(events, "tool_call")[0]!.data).toMatchObject({
      tool: "run_capability",
      args_summary: "tool=count-by-layer",
    });
    expect(ofType(events, "job_linked")[0]!.data).toMatchObject({ tool: "count-by-layer" });
    expect(ofType(events, "tool_result")[0]!.data).toMatchObject({ tool: "run_capability", ok: true });
    expect(ofType(events, "turn_usage")[0]!.data).toMatchObject({ cost_tokens: 170 });
    expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "end_turn" });
  });

  it.each([
    ["ordinary", "pre_ack", 0, false],
    ["ordinary", "post_ack", 1, true],
    ["ordinary", "timeout", 1, true],
    ["ordinary", "success", 1, true],
    ["batch_fallback", "pre_ack", 0, false],
    ["batch_fallback", "post_ack", 1, true],
    ["batch_fallback", "timeout", 1, true],
    ["batch_fallback", "success", 1, true],
  ] as const)(
    "%s preserves acknowledgement cardinality for %s",
    async (route, outcome, expectedLinks, expectedOk) => {
      class BoundaryAppRunClient extends FakeAppRunClient {
        override async submitRun(
          req: Parameters<FakeAppRunClient["submitRun"]>[0],
        ): ReturnType<FakeAppRunClient["submitRun"]> {
          if (outcome === "pre_ack") throw new Error("private pre-ack detail");
          return super.submitRun(req);
        }

        override async getJob(
          tenantId: string,
          jobId: string,
        ): Promise<Record<string, unknown>> {
          if (outcome === "post_ack") throw new Error("private poll detail");
          return super.getJob(tenantId, jobId);
        }
      }

      const runner = new FakeConverseRunner();
      const appRun = new BoundaryAppRunClient();
      if (route === "batch_fallback") {
        appRun.catalog = appRun.catalog.map((entry) => entry.name === "count-by-layer"
          ? { ...entry, execution_class: "instant", batch_fallback: true }
          : entry);
      }
      const gate = new FakeGateClient();
      const store = new FakeSessionStore();
      const loop = new ConverseLoop(
        { runner, appRun, gate, store },
        { readWaitS: outcome === "timeout" ? 0 : 15 },
      );
      const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
      await sendText(loop, session, "RUN:count-by-layer");

      const events = await store.eventsAfter(session.session_id, 0);
      const links = ofType(events, "job_linked");
      expect(links).toHaveLength(expectedLinks);
      if (route === "batch_fallback" && expectedLinks === 1) {
        expect(links[0]!.data).toMatchObject({ route: "batch_fallback" });
      }
      const results = ofType(events, "tool_result");
      expect(results).toHaveLength(1);
      expect(results[0]!.data).toMatchObject({
        tool: "run_capability",
        ok: expectedOk,
      });
      if (!expectedOk) {
        expect(JSON.stringify(results[0]!.data)).not.toContain("private");
      }
      expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "end_turn" });
    },
  );

  it.each(["ordinary", "batch_fallback"] as const)(
    "%s resumes an accepted pending read through job_status without redispatch",
    async (route) => {
      const appRun = new FakeAppRunClient();
      if (route === "batch_fallback") {
        appRun.catalog = appRun.catalog.map((entry) => entry.name === "count-by-layer"
          ? { ...entry, execution_class: "instant", batch_fallback: true } : entry);
      }
      const results: SpineToolResult[] = [];
      let pending: Record<string, unknown> | undefined;
      const runner: SpineConverseRunner = {
        async *run(input) {
          const result = pending
            ? await input.tools.execute("job_status", { job_id: pending.job_id })
            : await input.tools.execute("run_capability", { tool: "count-by-layer", params: {} });
          results.push(result);
          pending = JSON.parse(result.content);
          yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
        },
      };
      const store = new FakeSessionStore();
      const loop = new ConverseLoop({ runner, appRun, gate: new FakeGateClient(), store }, { readWaitS: 0 });
      const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
      await sendText(loop, session, "Run the read");
      const accepted = JSON.parse(results[0]!.content);
      expect(results[0]!.isError).not.toBe(true);
      expect(accepted).toMatchObject({
        status: "submitted", pending: true, observation: "timeout",
        next_action: { tool: "job_status", args: { job_id: accepted.job_id } },
      });
      expect(accepted.job_id).toEqual(expect.any(String));
      expect(accepted.message).toContain("do not dispatch it again");
      await sendText(loop, session, "Follow the accepted job");
      expect(results[1]!.isError).not.toBe(true);
      expect(JSON.parse(results[1]!.content)).toMatchObject({ job_id: accepted.job_id, status: "complete" });
      expect(appRun.submitCalls).toHaveLength(1);
      expect(ofType(await store.eventsAfter(session.session_id, 0), "job_linked")).toHaveLength(1);
    },
  );

  it.each([
    ["ordinary", "unavailable"], ["batch_fallback", "unavailable"],
    ["ordinary", "failed"], ["batch_fallback", "failed"],
    ["ordinary", "invalid"], ["batch_fallback", "invalid"],
  ] as const)("%s preserves the accepted reference for %s observation", async (route, outcome) => {
    class ObservedAppRunClient extends FakeAppRunClient {
      reads = 0;
      override async getJob(_tenant: string, _job: string): Promise<Record<string, unknown>> {
        this.reads += 1;
        if (outcome === "unavailable") {
          if (this.reads === 1) return { status: "running" };
          throw new Error("private transport details");
        }
        return { status: outcome === "invalid" ? "unexpected" : "failed" };
      }
    }
    const appRun = new ObservedAppRunClient();
    if (route === "batch_fallback") {
      appRun.catalog = appRun.catalog.map((entry) => entry.name === "count-by-layer"
        ? { ...entry, execution_class: "instant", batch_fallback: true } : entry);
    }
    const results: SpineToolResult[] = [];
    const runner: SpineConverseRunner = {
      async *run(input) {
        results.push(await input.tools.execute("run_capability", { tool: "count-by-layer", params: {} }));
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    };
    const store = new FakeSessionStore();
    const loop = new ConverseLoop({ runner, appRun, gate: new FakeGateClient(), store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, session, "Run the read");
    const linked = ofType(await store.eventsAfter(session.session_id, 0), "job_linked")[0]!.data;
    const body = JSON.parse(results[0]!.content);
    expect(body.job_id).toBe(linked.job_id);
    expect(appRun.submitCalls).toHaveLength(1);
    expect(results[0]!.content).not.toContain("private");
    if (outcome === "unavailable") {
      expect(results[0]!.isError).not.toBe(true);
      expect(body).toMatchObject({ pending: true, status: "running", observation: "unavailable",
        next_action: { tool: "job_status", args: { job_id: linked.job_id } } });
    } else {
      expect(results[0]!.isError).toBe(true);
      expect(body).toMatchObject({ status: outcome });
      expect(body.pending).toBeUndefined();
    }
  });

  it("replaces a malformed model read pin with the current drawing head", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        await input.tools.execute("run_capability", {
          tool: "count-by-layer",
          params: {},
          dwg: "rooftop_demo",
          drawing_version: "3",
        });
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "malformed-pin-session" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    appRun.drawingHead = 3;
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    await sendText(loop, s, "Count layers");

    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).toMatchObject({
      tool: "count-by-layer",
      drawingVersion: 3,
      wait: false,
    });
  });

  it("drops a model integer pin for a private canonical read without consulting legacy versions", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        await input.tools.execute("run_capability", {
          tool: "count-by-layer", params: {}, dwg: "rooftop_demo", drawing_version: 123,
        });
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "canonical-read-session" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const turn = await loop.handleMessage({
      sessionId: session.session_id, tenantId: session.tenant_id,
      text: "Count the selected version", contextPacket: PACKET,
      projectExecution: "canonical-read", authoritySessionId: "app-session", authorityTurnId: "app-turn",
    });
    await turn.done;
    expect(appRun.methodLog).not.toContain("getDrawingState");
    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).not.toHaveProperty("drawingVersion");
    expect(appRun.submitCalls[0]).toMatchObject({ authoritySessionId: "app-session", authorityTurnId: "app-turn" });
    expect(gate.checks.find(c => c.action === "run_read_tool")?.args).not.toHaveProperty("drawing_version");
  });

  it("uses the current drawing head instead of a model-supplied read pin", async () => {
    const appRun = new FakeAppRunClient();
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        await input.tools.execute("run_capability", {
          tool: "count-by-layer",
          params: {},
          dwg: "rooftop_demo",
          drawing_version: 3,
        });
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "ordinary-read-pin-session" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    appRun.drawingHead = 4;
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    await sendText(loop, s, "Count layers");

    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).toMatchObject({
      tool: "count-by-layer",
      drawingVersion: 4,
      wait: false,
    });
  });

  it("a local write tool dry run uses the read rung and creates no write proposal", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, 'RUN:add-panel PARAMS:{"dry_run":true}');

    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).toMatchObject({
      tool: "add-panel",
      params: { dry_run: true },
      wait: false,
    });
    expect(gate.checks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          action: "run_read_tool",
          decision: "allow",
          args: expect.objectContaining({
            tool: "add-panel",
            params: { dry_run: true },
          }),
        }),
      ]),
    );
    expect(ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")).toHaveLength(0);
  });
});

it("instructs the assistant to act on reversible drawing edits", () => {
  expect(SPINE_SYSTEM_PROMPT).toContain("=== Default: do what the user asks ===");
  expect(SPINE_SYSTEM_PROMPT.replace(/\s+/g, " ")).toContain("Do not ask permission for a reversible edit");
  expect(SPINE_SYSTEM_PROMPT).not.toContain("NEVER dispatched directly");
  expect(SPINE_SYSTEM_PROMPT).not.toContain("Prefer one clarifying question over a wrong dispatch");
});

it("dispatches a registered standalone drawing edit with its version pins and no proposal", async () => {
  const { loop, appRun, gate, store } = makeLoop();
  const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
  await sendText(loop, session, "RUN:add-panel");
  expect(gate.checks.map(check => [check.action, check.decision])).toEqual([["run_drawing_edit_tool", "allow"]]);
  expect(appRun.submitCalls).toHaveLength(1);
  expect(appRun.submitCalls[0]).toMatchObject({
    tool: "add-panel", params: { drawing_id: "rooftop_demo" }, drawingVersion: 3, expectedDrawingHead: 3,
  });
  expect(ofType(await store.eventsAfter(session.session_id, 0), "proposed_run")).toHaveLength(0);
});

it("an assistant drawing edit carries harness-derived write identity pins", async () => {
  const { loop, appRun } = makeLoop();
  appRun.drawingHead = 7;
  const session = await loop.createOrGetSession("demo-tenant", "demo");
  await sendText(loop, session, "RUN:add-panel");
  expect(appRun.submitCalls).toHaveLength(1);
  expect(appRun.submitCalls[0]).toMatchObject({
    tool: "add-panel", dwg: "demo", params: { drawing_id: "demo" },
    drawingVersion: 7, expectedDrawingHead: 7,
    catalogCommit: "a".repeat(40),
    effectiveCatalogDigest: "b".repeat(64),
    toolManifestSha256: `sha256:${"3".repeat(64)}`,
  });
});

it("a refused assistant drawing edit relays the app's code and reason, not a bare dispatch error", async () => {
  const { loop, appRun, store } = makeLoop();
  appRun.submitRun = async () => {
    throw new AppRunClientError(
      "drawing is checked out by 'cad-edit-save'; release the edit lock (or wait for it to expire), then run the tool again",
      409, "checkout_held");
  };
  const session = await loop.createOrGetSession("demo-tenant", "demo");
  await sendText(loop, session, "RUN:add-panel");
  const result = ofType(await store.eventsAfter(session.session_id, 0), "tool_result")
    .find(event => event.data.tool === "run_capability");
  expect(result?.data).toMatchObject({ ok: false });
  const summary = String(result?.data.summary);
  expect(summary).not.toContain("job dispatch was not accepted");
  expect(summary).toContain("job_dispatch_refused");
  expect(summary).toContain("checkout_held");
});

it("rejects an unknown drawing tool before consulting the gate without a catalog digest", async () => {
  const { loop, appRun, gate, store } = makeLoop();
  const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
  await sendText(loop, session, "RUN:unregistered-tool");
  expect(gate.checks).toHaveLength(0);
  expect(appRun.submitCalls).toHaveLength(0);
  const result = ofType(await store.eventsAfter(session.session_id, 0), "tool_result")[0];
  expect(result?.data).toMatchObject({ ok: false });
  expect(result?.data.summary).toContain("requires a current server-issued catalog digest");
});

describe("ConverseLoop — write split turns (wire contract section 7)", () => {
  it("run_capability on a WRITE tool proposes and the turn ends awaiting_approval", async () => {
    const { loop, appRun, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, 'RUN:add-panel PARAMS:{"row":2}');

    // NOTHING dispatched.
    expect(appRun.submitCalls).toHaveLength(0);

    const events = await store.eventsAfter(s.session_id, 0);
    const proposed = ofType(events, "proposed_run");
    expect(proposed).toHaveLength(1);
    expect(proposed[0]!.data).toMatchObject({
      tool: "add-panel",
      params: { row: 2, drawing_id: "rooftop_demo" },
      // The chip renders the TARGET drawing (resolved exactly as dispatch will).
      dwg: "rooftop_demo",
      capability: "drawing.write",
    });
    expect(typeof proposed[0]!.data.confirmation_id).toBe("string");
    expect(typeof proposed[0]!.data.rationale).toBe("string");
    expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "awaiting_approval" });

    // The mirror confirmation record is pending + args-bound.
    const cid = String(proposed[0]!.data.confirmation_id);
    const rec = await store.getConfirmation(cid);
    expect(rec).toMatchObject({ status: "pending", action: "run_capability" });
    expect(JSON.parse(rec!.args_json)).toMatchObject({
      tool: "add-panel",
      params: { row: 2, drawing_id: "rooftop_demo" },
    });

    // The 300s TTL (wire contract section 7) is pinned at CREATION, not just
    // enforced at read time: expires_at = created_at + 300s, still in the future.
    expect(Date.parse(rec!.expires_at) - Date.parse(rec!.created_at)).toBe(300_000);
    const ttlMs = Date.parse(rec!.expires_at) - Date.now();
    expect(ttlMs).toBeGreaterThan(295_000);
    expect(ttlMs).toBeLessThanOrEqual(300_000);
  });

  it("an approved confirm message resumes and dispatches (gate grants on confirmation_id)", async () => {
    const { loop, appRun, gate, store, runner } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:add-panel");

    const events1 = await store.eventsAfter(s.session_id, 0);
    const cid = String(ofType(events1, "proposed_run")[0]!.data.confirmation_id);
    const lastSeq = events1[events1.length - 1]!.seq;

    // Section 7 step 3a: the app approves the pending record; then the client
    // posts the confirm message (step 3b) which starts the resume turn.
    gate.grant(cid);
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    const events2 = await store.eventsAfter(s.session_id, lastSeq);
    expect(ofType(events2, "confirmation_resolved")[0]!.data).toMatchObject({
      confirmation_id: cid,
      approved: true,
      by: "demo-tenant",
    });

    // The re-invoked run_capability carried the confirmation_id to the gate (as
    // the write-rung catalog action)...
    const confirmedCheck = gate.checks.find(
      (c) => c.action === "run_drawing_edit_tool" && c.args.confirmation_id === cid,
    );
    expect(confirmedCheck?.decision).toBe("allow");

    // ...and dispatch happened (write: async row, no inline wait).
    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).toMatchObject({
      tool: "add-panel",
      params: { drawing_id: "rooftop_demo" },
      dwg: "rooftop_demo",
      catalogDigest: expect.stringMatching(/^sha256:/),
      drawingVersion: 3,
      expectedDrawingHead: 3,
      catalogCommit: "a".repeat(40),
      effectiveCatalogDigest: "b".repeat(64),
      toolManifestSha256: `sha256:${"3".repeat(64)}`,
      wait: false,
    });
    expect(ofType(events2, "job_linked")).toHaveLength(1);
    expect(ofType(events2, "turn_complete")[0]!.data).toEqual({ stop_reason: "end_turn" });

    // The resume turn resumed the SDK session captured on turn 1.
    expect(runner.runs[1]!.resumeSdkSessionId).toBe("fake-sdk-session-1");
    expect(runner.runs[1]!.userMessage).toContain(`CONFIRMATION ${cid} APPROVED — dispatch it now.`);
  });

  it("rejects an approved write when the drawing head changed", async () => {
    const { loop, appRun, gate, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );

    gate.grant(cid);
    appRun.drawingHead = 4;
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: s.tenant_id,
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    expect(appRun.submitCalls).toHaveLength(0);
    expect(gate.checks).toContainEqual(expect.objectContaining({
      action: "run_drawing_edit_tool",
      args: expect.objectContaining({
        confirmation_id: cid,
        drawing_version: 4,
        expected_drawing_head: 4,
      }),
      decision: "deny",
    }));
  });

  it("a denied confirm message resumes without dispatching", async () => {
    const { loop, appRun, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );

    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      confirm: { confirmationId: cid, approved: false },
      contextPacket: PACKET,
    });
    await done;

    expect(appRun.submitCalls).toHaveLength(0);
    const events = await store.eventsAfter(s.session_id, 0);
    const resolved = ofType(events, "confirmation_resolved");
    expect(resolved[0]!.data).toMatchObject({ confirmation_id: cid, approved: false });
    expect((await store.getConfirmation(cid))!.status).toBe("denied");
  });

  it("a valid confirmation posted from ANOTHER session (another tenant) answers missing and is NOT consumed", async () => {
    const { loop, appRun, store } = makeApprovalLoop();
    const sA = await loop.createOrGetSession("tenant-a", "rooftop_demo");
    await sendText(loop, sA, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(sA.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );

    // Tenant B replays tenant A's pending confirmation via B's OWN session: the
    // answer is exactly like a nonexistent record (no cross-session oracle).
    const sB = await loop.createOrGetSession("tenant-b", "other_dwg");
    await expect(
      loop.handleMessage({
        sessionId: sB.session_id,
        tenantId: "tenant-b",
        confirm: { confirmationId: cid, approved: true },
        contextPacket: PACKET,
      }),
    ).rejects.toMatchObject({ name: "ConfirmationInvalidError", reason: "missing" });

    // The foreign attempt neither consumed the approval nor dispatched anything.
    expect((await store.getConfirmation(cid))!.status).toBe("pending");
    expect(appRun.submitCalls).toHaveLength(0);
    expect(await store.getActiveTurn(sB.session_id)).toBeNull();
  });

  it("a confirm for an unknown confirmation is rejected before burning a turn", async () => {
    const { loop, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "demo-tenant",
        confirm: { confirmationId: "nope", approved: true },
        contextPacket: PACKET,
      }),
    ).rejects.toMatchObject({ name: "ConfirmationInvalidError", reason: "missing" });
    expect(await store.getActiveTurn(s.session_id)).toBeNull();
  });

  it("a confirm past the TTL is rejected as expired, marked expired, and dispatches NOTHING", async () => {
    const { loop, appRun, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );

    // Backdate the stored record past its TTL (wire contract section 7: 300s).
    const rec = store.confirmations.get(cid)!;
    store.confirmations.set(cid, {
      ...rec,
      expires_at: new Date(Date.now() - 1000).toISOString(),
    });

    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "demo-tenant",
        confirm: { confirmationId: cid, approved: true },
        contextPacket: PACKET,
      }),
    ).rejects.toMatchObject({ name: "ConfirmationInvalidError", reason: "expired" });

    expect((await store.getConfirmation(cid))!.status).toBe("expired");
    expect(appRun.submitCalls).toHaveLength(0);
    expect(await store.getActiveTurn(s.session_id)).toBeNull();
  });

  it("a second confirm for an already-decided record is rejected as already_decided", async () => {
    const { loop, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );

    const first = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      confirm: { confirmationId: cid, approved: false },
      contextPacket: PACKET,
    });
    await first.done;
    expect((await store.getConfirmation(cid))!.status).toBe("denied");

    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "demo-tenant",
        confirm: { confirmationId: cid, approved: false },
        contextPacket: PACKET,
      }),
    ).rejects.toMatchObject({ name: "ConfirmationInvalidError", reason: "already_decided" });
    expect(await store.getActiveTurn(s.session_id)).toBeNull();
  });

  it("fails closed when confirmation resolution returns the opposite decision", async () => {
    const { loop, appRun, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );

    const decideConfirmation = store.decideConfirmation.bind(store);
    store.decideConfirmation = async (confirmationId, decision, actor) =>
      decideConfirmation(confirmationId, decision === "approved" ? "denied" : "approved", actor);

    await expect(
      loop.handleMessage({
        sessionId: s.session_id,
        tenantId: "demo-tenant",
        confirm: { confirmationId: cid, approved: true },
        contextPacket: PACKET,
      }),
    ).rejects.toMatchObject({ name: "ConfirmationInvalidError", reason: "already_decided" });

    expect((await store.getConfirmation(cid))!.status).toBe("denied");
    expect(appRun.submitCalls).toHaveLength(0);
    expect(await store.getActiveTurn(s.session_id)).toBeNull();
  });
});

describe("ConverseLoop — atomic confirmation race", () => {
  it("a confirm whose decide loses the race is already_decided and dispatches nothing", async () => {
    const { loop, appRun, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:add-panel");
    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );
    const decideConfirmation = store.decideConfirmation.bind(store);
    store.decideConfirmation = async (confirmationId, decision, actor) => {
      await decideConfirmation(confirmationId, decision === "approved" ? "denied" : "approved", actor);
      return decideConfirmation(confirmationId, decision, actor);
    };
    await expect(loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    })).rejects.toMatchObject({ name: "ConfirmationInvalidError", reason: "already_decided" });
    expect((await store.getConfirmation(cid))!.status).toBe("denied");
    expect(appRun.submitCalls).toHaveLength(0);
    expect(await store.getActiveTurn(s.session_id)).toBeNull();
  });
});

describe("ConverseLoop — live-APS split turns (submit_live_solve, R4)", () => {
  it("refuses a model-selected live drawing that differs from the session drawing", async () => {
    const appRun = new FakeAppRunClient();
    const read = appRun.catalog.find((entry) => entry.name === "count-by-layer")!;
    appRun.catalog = [{
      ...read,
      aps_live: true,
      tool_manifest_sha256: `sha256:${"5".repeat(64)}`,
      catalog_commit: "c".repeat(40),
      effective_catalog_digest: "d".repeat(64),
    }];
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const results: SpineToolResult[] = [];
    const runner: SpineConverseRunner = {
      async *run(input: ConverseRunInput) {
        results.push(await input.tools.execute("run_capability", {
          tool: "count-by-layer",
          params: {},
          dwg: "another-drawing",
        }));
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "live-drawing-mismatch" };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate, store });
    const session = await loop.createOrGetSession("demo-tenant", "uploaded-drawing");

    await sendText(loop, session, "Count layers in this upload");

    expect(results).toHaveLength(1);
    expect(results[0]).toMatchObject({
      isError: true,
      content: "tool error: live capability drawing must match the current session drawing",
    });
    expect(appRun.submitCalls).toHaveLength(0);
    expect(gate.checks).toHaveLength(0);
    expect(ofType(await store.eventsAfter(session.session_id, 0), "job_linked")).toHaveLength(0);
  });

  it("forwards the approved drawing head to a live read while keeping write-only generation pins out", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const read = appRun.catalog.find((entry) => entry.name === "count-by-layer")!;
    appRun.catalog = [{
      ...read,
      aps_live: true,
      tool_manifest_sha256: `sha256:${"5".repeat(64)}`,
      catalog_commit: "c".repeat(40),
      effective_catalog_digest: "d".repeat(64),
    }];
    appRun.drawingHead = 7;
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    await sendText(loop, s, "RUN:count-by-layer");
    expect(appRun.submitCalls).toHaveLength(0);
    expect(gate.checks.map((check) => check.action)).toEqual(["submit_live_solve"]);

    const firstEvents = await store.eventsAfter(s.session_id, 0);
    const cid = String(ofType(firstEvents, "proposed_run")[0]!.data.confirmation_id);
    const firstTerminalSeq = firstEvents[firstEvents.length - 1]!.seq;
    gate.grant(cid);
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: s.tenant_id,
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    expect(gate.checks[1]).toMatchObject({
      action: "submit_live_solve",
      decision: "allow",
      args: {
        tool: "count-by-layer",
        drawing_version: 7,
        expected_drawing_head: 7,
        confirmation_id: cid,
      },
    });
    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).toMatchObject({
      tool: "count-by-layer",
      dwg: "rooftop_demo",
      drawingVersion: 7,
      wait: false,
    });
    expect(appRun.submitCalls[0]).not.toHaveProperty("expectedDrawingHead");
    expect(appRun.submitCalls[0]).not.toHaveProperty("catalogCommit");
    expect(appRun.submitCalls[0]).not.toHaveProperty("effectiveCatalogDigest");
    expect(appRun.submitCalls[0]).not.toHaveProperty("toolManifestSha256");

    const resumed = await store.eventsAfter(s.session_id, firstTerminalSeq);
    const lifecycle = resumed.filter((event) =>
      event.type === "job_linked" ||
      event.type === "tool_result" ||
      event.type === "turn_complete"
    );
    expect(lifecycle.map((event) => event.type)).toEqual([
      "job_linked",
      "tool_result",
      "turn_complete",
    ]);
    expect(lifecycle[0]!.data).toMatchObject({ tool: "count-by-layer" });
    expect(lifecycle[1]!.data).toMatchObject({ tool: "run_capability", ok: true });
    expect(lifecycle[2]!.data).toEqual({ stop_reason: "end_turn" });
  });

  it("run_capability on an aps_live tool consults submit_live_solve — never a run_* rung — and dispatches only after approval", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:solve-live");

    // NOTHING dispatched; the consult rode the R4 real-USD action.
    expect(appRun.submitCalls).toHaveLength(0);
    expect(gate.checks.map((c) => c.action)).toEqual(["submit_live_solve"]);
    expect(gate.checks[0]!.decision).toBe("awaiting_approval");

    const cid = String(
      ofType(await store.eventsAfter(s.session_id, 0), "proposed_run")[0]!.data.confirmation_id,
    );
    gate.grant(cid);
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    // The confirmed re-invocation stayed on the live rung and dispatched async.
    const confirmed = gate.checks.find(
      (c) => c.action === "submit_live_solve" && c.args.confirmation_id === cid,
    );
    expect(confirmed?.decision).toBe("allow");
    expect(appRun.submitCalls).toHaveLength(1);
    expect(appRun.submitCalls[0]).toMatchObject({ tool: "solve-live", dwg: "rooftop_demo", wait: false });
  });
});

describe("ConverseLoop — gate action vocabulary (app policy catalog)", () => {
  it("consults the gate with rung actions + schema-shaped args, never raw spine tool names", async () => {
    const { loop, gate } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "SEARCH:layers");
    await sendText(loop, s, "STATE:versions");
    await sendText(loop, s, "JOB:job-1");
    await sendText(loop, s, "RUN:count-by-layer");
    await sendText(loop, s, "RUN:add-panel");

    // server/agent_policy.json defines ONLY these actions; a spine tool name on
    // the wire would come back deny "unknown_action".
    expect(gate.checks.map((c) => c.action)).toEqual([
      "read_platform_state",
      "read_platform_state",
      "read_platform_state",
      "run_read_tool",
      "run_drawing_edit_tool",
    ]);
    // read_platform_state args honor its {what} args_schema (additionalProperties: false).
    expect(gate.checks[0]!.args).toEqual({ what: "capabilities" });
    expect(gate.checks[1]!.args).toEqual({ what: "versions" });
    expect(gate.checks[2]!.args).toEqual({ what: "jobs" });
    // run_* args include the exact catalog and drawing target pins.
    expect(gate.checks[3]!.args).toEqual({
      tool: "count-by-layer",
      params: {},
      dwg: "rooftop_demo",
      catalog_digest: `sha256:${"1".repeat(64)}`,
      drawing_version: 3,
    });
  });
});

describe("ConverseLoop — gate deny + policy surface", () => {
  it("a gate deny becomes an isError tool result the model relays; the turn still ends cleanly", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    gate.deny("count-by-layer", "tenant is rate limited");
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "RUN:count-by-layer");

    expect(appRun.submitCalls).toHaveLength(0);
    const events = await store.eventsAfter(s.session_id, 0);
    const toolResult = ofType(events, "tool_result")[0]!;
    expect(toolResult.data).toMatchObject({ tool: "run_capability", ok: false });
    expect(String(toolResult.data.summary)).toContain("denied: tenant is rate limited");
    // The model RELAYED the deny as text (not a crash, not an error turn).
    const text = ofType(events, "text_delta").map((e) => String(e.data.text)).join("");
    expect(text).toContain("tenant is rate limited");
    expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "end_turn" });
  });

  it("non-spine tools are denied by canUseTool before any gate/executor contact", async () => {
    const { loop, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "FORBIDDEN_TOOL please");
    expect(gate.checks).toHaveLength(0);
    const events = await store.eventsAfter(s.session_id, 0);
    expect(ofType(events, "tool_call")).toHaveLength(0);
    const text = ofType(events, "text_delta").map((e) => String(e.data.text)).join("");
    expect(text).toContain("not permitted");
  });
});

describe("ConverseLoop — remaining spine tools", () => {
  it("catalog_search returns no match for SQL-shaped nonsense", async () => {
    const { loop, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "SEARCH:DROP_TABLE_drawings");
    const events = await store.eventsAfter(s.session_id, 0);
    expect(ofType(events, "tool_result")[0]!.data).toMatchObject({
      tool: "catalog_search",
      ok: true,
      summary: "0 matches",
    });
  });

  it("author_tool executes through the app back-edge after approval", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "AUTHOR:panel-gap-checker");
    const pending = await store.eventsAfter(s.session_id, 0);
    const cid = String(ofType(pending, "confirmation_required")[0]!.data.confirmation_id);
    expect(appRun.authorCalls).toHaveLength(0);

    gate.grant(cid);
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: s.tenant_id,
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    const idempotencyKey = `author:${createHash("sha256")
      .update(JSON.stringify({
        action: "author_tool",
        tenant_id: "demo-tenant",
        session_id: s.session_id,
        description: "panel-gap-checker",
      }))
      .digest("hex")}`;
    expect(appRun.authorCalls).toEqual([
      {
        tenantId: "demo-tenant",
        description: "panel-gap-checker",
        mode: "build",
        idempotencyKey,
      },
    ]);
    expect(gate.checks).toContainEqual(expect.objectContaining({
      action: "author_tool",
      args: expect.objectContaining({ confirmation_id: cid }),
      decision: "allow",
    }));
  });

  it("author_tool binds one-off mode into approval replay and request identity", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "AUTHOR_ONCE:sphere-drape");
    const pending = await store.eventsAfter(s.session_id, 0);
    const cid = String(ofType(pending, "confirmation_required")[0]!.data.confirmation_id);

    gate.grant(cid);
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: s.tenant_id,
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    const idempotencyKey = `author:${createHash("sha256")
      .update(JSON.stringify({
        action: "author_tool",
        tenant_id: "demo-tenant",
        session_id: s.session_id,
        description: "sphere-drape",
        mode: "one_off",
      }))
      .digest("hex")}`;
    expect(appRun.authorCalls).toEqual([{
      tenantId: "demo-tenant",
      description: "sphere-drape",
      mode: "one_off",
      idempotencyKey,
    }]);
    expect(gate.checks).toContainEqual(expect.objectContaining({
      action: "author_tool",
      args: expect.objectContaining({ mode: "one_off", confirmation_id: cid }),
      decision: "allow",
    }));
  });

  it("customize_platform proposes through the app back-edge only after approval", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(
      loop,
      s,
      'CUSTOMIZE:lightmode PARAMS:{"edits":[{"path":"console/App.jsx","content":"x"}]}',
    );
    const pending = await store.eventsAfter(s.session_id, 0);
    const cid = String(ofType(pending, "confirmation_required")[0]!.data.confirmation_id);
    expect(appRun.customizeCalls).toHaveLength(0);

    gate.grant(cid);
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: s.tenant_id,
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    expect(appRun.customizeCalls).toEqual([
      {
        op: "propose",
        tenantId: "demo-tenant",
        title: "lightmode",
        edits: [{ path: "console/App.jsx", content: "x" }],
      },
    ]);
    expect(gate.checks).toContainEqual(
      expect.objectContaining({
        action: "customize_platform",
        args: expect.objectContaining({ op: "propose", confirmation_id: cid }),
        decision: "allow",
      }),
    );
  });

  it("customize_platform chip carries every edit path so approval is informed", async () => {
    const { loop, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(
      loop,
      s,
      'CUSTOMIZE:lightmode PARAMS:{"edits":[{"path":"console/App.jsx","content":"abc"},' +
        '{"path":"web/src/auth.js","content":"evil"},{"path":"old.css","delete":true}]}',
    );
    const events = await store.eventsAfter(s.session_id, 0);
    const chip = ofType(events, "confirmation_required")[0]!.data;
    expect(chip.kind).toBe("customize_platform");
    const payload = chip.payload as Record<string, unknown>;
    // The exploit this pins: an edit to a file the user never mentioned must be
    // VISIBLE on the chip, not hidden inside a stringified object.
    expect(payload).toMatchObject({ op: "propose", title: "lightmode", edit_count: 3 });
    expect(payload.edits).toEqual([
      { path: "console/App.jsx", action: "write", bytes: 3 },
      { path: "web/src/auth.js", action: "write", bytes: 4 },
      { path: "old.css", action: "delete" },
    ]);
    // Never the raw file bytes.
    expect(JSON.stringify(payload)).not.toContain("evil");
  });

  it("customize_platform land takes its own fresh approval and names the exact commit", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const sha = "a".repeat(40);
    await sendText(loop, s, `CUSTOMIZE_LAND:chg-1 PARAMS:{"commit_sha":"${sha}"}`);
    const pending = await store.eventsAfter(s.session_id, 0);
    const cid = String(ofType(pending, "confirmation_required")[0]!.data.confirmation_id);
    expect(appRun.customizeCalls).toHaveLength(0);

    gate.grant(cid);
    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: s.tenant_id,
      confirm: { confirmationId: cid, approved: true },
      contextPacket: PACKET,
    });
    await done;

    expect(appRun.customizeCalls).toEqual([
      { op: "land", tenantId: "demo-tenant", changeId: "chg-1", commitSha: sha },
    ]);
  });

  it("customize_platform read ops ride the read rung: no chip, immediate dispatch", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "CUSTOMIZE_READ:web/src/theme.css");
    await sendText(loop, s, "CUSTOMIZE_TREE:web/src");
    await sendText(loop, s, "CUSTOMIZE_LIST:5");

    expect(appRun.customizeCalls).toEqual([
      { op: "read_source", tenantId: "demo-tenant", path: "web/src/theme.css" },
      { op: "list_source", tenantId: "demo-tenant", dir: "web/src" },
      { op: "list", tenantId: "demo-tenant", limit: 5 },
    ]);
    // Never a chip: a read proposes nothing, so nothing needed approval.
    const events = await store.eventsAfter(s.session_id, 0);
    expect(ofType(events, "confirmation_required")).toHaveLength(0);
    // And each consult rode the READ action, not the always-confirm one.
    for (const what of ["customize_read_source", "customize_list_source", "customize_list"]) {
      expect(gate.checks).toContainEqual(
        expect.objectContaining({
          action: "read_platform_state",
          args: { what },
          decision: "allow",
        }),
      );
    }
    expect(gate.checks.filter((c) => c.action === "customize_platform")).toHaveLength(0);
  });

  it("customize_platform list clamps its limit and tree defaults to the root", async () => {
    const { loop, appRun } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "CUSTOMIZE_LIST:99999");
    await sendText(loop, s, "CUSTOMIZE_TREE:.");
    expect(appRun.customizeCalls).toEqual([
      { op: "list", tenantId: "demo-tenant", limit: 50 },
      { op: "list_source", tenantId: "demo-tenant", dir: "" },
    ]);
  });

  it("request_publication sends only the durable change-set id", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const changeSetId = "7f3a51f0-9d9a-43be-8d29-cbdba31249c8";

    await sendText(loop, s, `PUBLISH:${changeSetId}`);

    expect(appRun.publicationCalls).toEqual([
      { tenantId: "demo-tenant", changeSetId },
    ]);
    expect(gate.checks).toContainEqual(expect.objectContaining({
      action: "request_publication",
      args: { change_set_id: changeSetId },
      decision: "allow",
    }));
    const result = ofType(await store.eventsAfter(s.session_id, 0), "tool_result")[0]!;
    expect(JSON.stringify(result.data)).not.toContain("confirmation_id");
  });

  it("request_publication relays entitlement denial without publishing", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const reason = "entitlement_required: tier lacks 'deploy'";
    gate.deny("request_publication", reason);
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const changeSetId = "7f3a51f0-9d9a-43be-8d29-cbdba31249c8";

    await sendText(loop, s, `PUBLISH:${changeSetId}`);

    expect(appRun.publicationCalls).toHaveLength(0);
    expect(gate.checks).toContainEqual(expect.objectContaining({
      action: "request_publication",
      args: { change_set_id: changeSetId },
      decision: "deny",
    }));
    const events = await store.eventsAfter(s.session_id, 0);
    const results = ofType(events, "tool_result");
    expect(results).toHaveLength(1);
    expect(results[0]!.data).toMatchObject({ tool: "request_publication", ok: false });
    expect(String(results[0]!.data.summary)).toContain(reason);
    expect(JSON.stringify(events)).not.toContain("published");
  });

  it("request_confirmation emits the chip carrying the id the GATE minted", async () => {
    const { loop, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    gateAlwaysConfirms(gate, APP_MINTED_CID);
    await sendText(loop, s, "CONFIRM_REQ:deploy");

    const events = await store.eventsAfter(s.session_id, 0);
    const required = ofType(events, "confirmation_required");
    expect(required).toHaveLength(1);
    expect(required[0]!.data).toMatchObject({
      confirmation_id: APP_MINTED_CID,
      kind: "request_confirmation",
      payload: { kind: "deploy" },
    });
    // The mirror row carries the APP's id — nothing was minted locally.
    expect([...store.confirmations.keys()]).toEqual([APP_MINTED_CID]);
    expect(ofType(events, "tool_result")[0]!.data).toMatchObject({
      tool: "request_confirmation",
      ok: true,
      summary: `pending (confirmation ${APP_MINTED_CID})`,
    });
    // The model was told to end the turn on a pending result (section 5).
    expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "awaiting_approval" });
  });

  it("request_confirmation on an ALLOW verdict (policy misconfigured) mints nothing", async () => {
    const { loop, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    // The stock fake still allows rung-0 actions: an allow means the app minted
    // NO pending record, so a chip here would 404 on approval.
    await sendText(loop, s, "CONFIRM_REQ:deploy");

    const events = await store.eventsAfter(s.session_id, 0);
    expect(ofType(events, "confirmation_required")).toHaveLength(0);
    expect(store.confirmations.size).toBe(0);
    expect(ofType(events, "tool_result")[0]!.data).toMatchObject({
      tool: "request_confirmation",
      ok: true,
    });
    expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "end_turn" });
  });

  it("a terminal LLM quota failure maps to the error event + stop_reason", async () => {
    const { loop, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "FAIL:llm_quota_exhausted");
    const events = await store.eventsAfter(s.session_id, 0);
    const error = ofType(events, "error")[0]!;
    expect(error.data).toMatchObject({ degraded_mode: true });
    expect((error.data.error as Record<string, unknown>).error_code).toBe("llm_quota_exhausted");
    expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "llm_quota_exhausted" });
  });
});

describe("ConverseLoop — approval ids are APP truth (wire contract section 6)", () => {
  it("every confirmation_id on the wire is one the gate returned — none is minted locally", async () => {
    const { loop, gate, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    // request_confirmation is always-confirm too, so BOTH chip shapes are covered.
    gateAlwaysConfirms(gate, APP_MINTED_CID);

    // Every id the gate handed back, across the whole scenario.
    const minted = new Set<string>();
    const origCheck = gate.check.bind(gate);
    gate.check = async (action: string, args: Record<string, unknown>, ctx: GateCheckContext) => {
      const verdict = await origCheck(action, args, ctx);
      if (verdict.confirmation_id) minted.add(verdict.confirmation_id);
      return verdict;
    };

    await sendText(loop, s, "RUN:add-panel");
    await sendText(loop, s, "CONFIRM_REQ:deploy");

    const events = await store.eventsAfter(s.session_id, 0);
    const onWire = events
      .map((e) => e.data.confirmation_id)
      .filter((id): id is string => typeof id === "string");
    expect(onWire.length).toBeGreaterThan(0);
    for (const id of onWire) expect(minted.has(id)).toBe(true);
    // The mirror rows are the same ids — no local minting behind the stream either.
    for (const id of store.confirmations.keys()) expect(minted.has(id)).toBe(true);
  });

  it("awaiting_approval WITHOUT a confirmation_id is malformed: denied, nothing proposed", async () => {
    const { loop, gate, appRun, store } = makeApprovalLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    // A gate that says "approval needed" but mints no record: the app would 404
    // the approval, so the harness must never render a chip for it.
    const origCheck = gate.check.bind(gate);
    gate.check = async (action: string, args: Record<string, unknown>, ctx: GateCheckContext) => {
      const verdict = await origCheck(action, args, ctx);
      return verdict.decision === "awaiting_approval"
        ? ({ decision: "awaiting_approval", reason: verdict.reason } as GateCheckResult)
        : verdict;
    };

    await sendText(loop, s, "RUN:add-panel");

    const events = await store.eventsAfter(s.session_id, 0);
    expect(ofType(events, "proposed_run")).toHaveLength(0);
    expect(ofType(events, "confirmation_required")).toHaveLength(0);
    expect(store.confirmations.size).toBe(0);
    expect(appRun.submitCalls).toHaveLength(0);
    const toolResult = ofType(events, "tool_result")[0]!;
    expect(toolResult.data).toMatchObject({ tool: "run_capability", ok: false });
    expect(String(toolResult.data.summary)).toContain(
      "gate_awaiting_approval_without_confirmation_id",
    );
    expect(ofType(events, "turn_complete")[0]!.data).toEqual({ stop_reason: "end_turn" });
  });
});

describe("FakeGateClient — approval records are bound and single-use", () => {
  const CTX: GateCheckContext = { tenantId: "demo-tenant", sessionId: "sess-1", turnId: "turn-1" };
  const ARGS = { tool: "add-panel", params: { row: 2 } };

  async function mint(gate: FakeGateClient): Promise<string> {
    const verdict = await gate.check("run_write_tool", ARGS, CTX);
    expect(verdict.decision).toBe("awaiting_approval");
    return verdict.confirmation_id!;
  }

  it("a granted approval allows exactly once, then reads as consumed", async () => {
    const gate = new FakeGateClient();
    const cid = await mint(gate);
    gate.grant(cid);
    const args = { ...ARGS, confirmation_id: cid };
    // A different turn of the same session still carries the approval.
    expect((await gate.check("run_write_tool", args, { ...CTX, turnId: "turn-2" })).decision).toBe("allow");
    expect(await gate.check("run_write_tool", args, { ...CTX, turnId: "turn-3" })).toMatchObject({
      decision: "deny",
      reason: "confirmation_already_consumed",
    });
  });

  it("drifted args are denied args_mismatch even though the id is granted", async () => {
    const gate = new FakeGateClient();
    const cid = await mint(gate);
    gate.grant(cid);
    const drifted = { tool: "add-panel", params: { row: 3 }, confirmation_id: cid };
    expect(await gate.check("run_write_tool", drifted, CTX)).toMatchObject({
      decision: "deny",
      reason: "args_mismatch",
    });
  });

  it("another tenant's session cannot spend the approval", async () => {
    const gate = new FakeGateClient();
    const cid = await mint(gate);
    gate.grant(cid);
    const foreign: GateCheckContext = { tenantId: "tenant-b", sessionId: "sess-2", turnId: "t" };
    expect(
      await gate.check("run_write_tool", { ...ARGS, confirmation_id: cid }, foreign),
    ).toMatchObject({ decision: "deny", reason: "confirmation_not_bound_to_session" });
  });

  it("an ungranted or unknown id never allows, and the rung cannot be swapped", async () => {
    const gate = new FakeGateClient();
    const cid = await mint(gate);
    expect(await gate.check("run_write_tool", { ...ARGS, confirmation_id: cid }, CTX)).toMatchObject({
      decision: "deny",
      reason: "confirmation_not_approved",
    });
    gate.grant(cid);
    // Approved for the R3 write — not for the R4 real-USD action.
    expect(
      await gate.check("submit_live_solve", { ...ARGS, confirmation_id: cid }, CTX),
    ).toMatchObject({ decision: "deny", reason: "action_mismatch" });
    expect(
      await gate.check("run_write_tool", { ...ARGS, confirmation_id: "made-up" }, CTX),
    ).toMatchObject({ decision: "deny", reason: "unknown_confirmation" });
    expect(() => gate.grant("made-up")).toThrow();
  });
});

describe("ConverseLoop — structured publication results", () => {
  const C = "leaf.customization.v1";
  const I = "7f3a51f0-9d9a-43be-8d29-cbdba31249c8";
  const H = "a".repeat(64);
  const P = { contract: C, change_set_id: I, status: "published", catalog_digest: H };
  const A = { contract: C, change_set_id: I, status: "awaiting_approval" };
  const D = { contract: C, change_set_id: I, status: "denied" };
  const G = { contract: C, change_set_id: I, status: "staging" };
  const T = (s: string, n: number) => s.length > n ? s.slice(0, n - 1) + "…" : s;
  const B = (response: unknown) => ({
    tool: "request_publication",
    ok: true,
    summary: T(JSON.stringify(response), 80),
  });
  const E = (response: unknown, projection: unknown) => ({ ...B(response), result: projection });

  async function publicationData(response: unknown): Promise<Record<string, unknown>> {
    const { loop, appRun, store } = makeLoop();
    // Deliberately exercise malformed service containers through real dispatch.
    appRun.requestPublication = async () => response as Record<string, unknown>;
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const live: ConverseEvent[] = [];
    await sendText(loop, s, `PUBLISH:${I}`, (event) => live.push(event));
    const results = ofType(await store.eventsAfter(s.session_id, 0), "tool_result");
    expect(results).toHaveLength(1);
    const data = results[0]!.data;
    expect(live.filter((event) => event.type === "tool_result").map((event) => event.data)).toEqual([data]);
    return data;
  }

  async function expectOmitted(response: unknown): Promise<void> {
    const data = await publicationData(response);
    expect(data).toEqual(B(response));
    expect(Object.prototype.hasOwnProperty.call(data, "result")).toBe(false);
  }

  function fieldVariants(field: string, values: unknown[]): Record<string, unknown>[] {
    const missing: Record<string, unknown> = { ...P };
    delete missing[field];
    return [missing, ...values.map((value) => ({ ...P, [field]: value }))];
  }

  it("C40-01 published carries all four fields", async () => {
    expect(await publicationData(P)).toEqual(E(P, P));
  });

  it("C40-02 awaiting approval carries three fields", async () => {
    const data = await publicationData(A);
    expect(data).toEqual(E(A, A));
    expect(Object.prototype.hasOwnProperty.call(data.result, "catalog_digest")).toBe(false);
  });

  it("C40-03 denied is a successful service response", async () => {
    expect(await publicationData(D)).toEqual(E(D, D));
  });

  it("C40-04 staging carries three fields", async () => {
    expect(await publicationData(G)).toEqual(E(G, G));
  });

  it("C40-05 malformed contract omits result", async () => {
    for (const response of fieldVariants("contract", [null, 7, "", "leaf.customization.v2"])) {
      await expectOmitted(response);
    }
  });

  it("C40-06 malformed change set id omits result", async () => {
    for (const response of fieldVariants("change_set_id", [null, 7, "", " ", " cs-1", "cs-1 ", "x".repeat(129)])) {
      await expectOmitted(response);
    }
  });

  it("C40-07 malformed status omits result", async () => {
    for (const response of fieldVariants("status", [null, 7, "", "publishing", "superseded", "Published"])) {
      await expectOmitted(response);
      // Without the published digest, only the status allowlist can refuse the response.
      const withoutDigest: Record<string, unknown> = { ...response };
      delete withoutDigest.catalog_digest;
      await expectOmitted(withoutDigest);
    }
  });

  it("C40-08 malformed published digest omits result", async () => {
    for (const response of fieldVariants("catalog_digest", [null, 7, "", " ", " digest", "digest ", "x".repeat(129)])) {
      await expectOmitted(response);
    }
  });

  it("C40-09 malformed response container omits result", async () => {
    for (const response of [{}, [], 7, "not-json"]) {
      await expectOmitted(response);
    }
  });

  it("C40-10 isError publication omits result", async () => {
    const { loop, appRun, store } = makeLoop();
    appRun.requestPublication = async () => { throw new Error("publication failed"); };
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, `PUBLISH:${I}`);
    const data = ofType(await store.eventsAfter(s.session_id, 0), "tool_result")[0]!.data;
    expect(data).toEqual({
      tool: "request_publication", ok: false, summary: "error: tool error: publication failed",
    });
    expect(Object.prototype.hasOwnProperty.call(data, "result")).toBe(false);
  });

  it("C40-11 non publication tool never gains result", async () => {
    const { loop, appRun, store } = makeLoop();
    appRun.getDrawingState = async () => ({ ...P });
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, "STATE:summary");
    const data = ofType(await store.eventsAfter(s.session_id, 0), "tool_result")[0]!.data;
    expect(data).toEqual({ tool: "drawing_state", ok: true, summary: "ok" });
    expect(Object.prototype.hasOwnProperty.call(data, "result")).toBe(false);
  });

  it("C40-12 confirmation material is excluded", async () => {
    const response = {
      ...P, confirmation_id: "must-not-copy", approval: { confirmation_id: "nested-must-not-copy" },
    };
    const data = await publicationData(response);
    expect(data).toEqual(E(response, P));
    expect(Object.keys(data.result as Record<string, unknown>)).toEqual([
      "contract", "change_set_id", "status", "catalog_digest",
    ]);
    expect(JSON.stringify(data)).not.toContain("confirmation_id");
    expect(JSON.stringify(data.result)).not.toContain("must-not-copy");
    expect(Object.prototype.hasOwnProperty.call(data.result, "approval")).toBe(false);
  });

  it("C40-13 digest on non published status is malformed", async () => {
    for (const base of [A, D, G]) {
      for (const catalog_digest of [H, null]) {
        await expectOmitted({ ...base, catalog_digest });
      }
    }
  });

  it("C40-14 string bounds are inclusive", async () => {
    for (const value of ["x", "x".repeat(128)]) {
      const response = { ...P, change_set_id: value, catalog_digest: value };
      expect(await publicationData(response)).toEqual(E(response, response));
    }
  });

  it("C40-15 valid strings are copied without normalization", async () => {
    const response = { ...P, change_set_id: "Case-Sensitive_Id", catalog_digest: "Case-Sensitive_Digest" };
    expect(await publicationData(response)).toEqual(E(response, response));
  });

  it("C40-16 unknown fields are not copied", async () => {
    const response = { ...P, tenant_id: "private-tenant", extra: { status: "denied" }, unexpected: true };
    expect(await publicationData(response)).toEqual(E(response, P));
  });

  it("C40-17 service identity is authoritative", async () => {
    const response = { ...P, change_set_id: "server-returned-id" };
    expect(await publicationData(response)).toEqual(E(response, response));
  });

  it("C40-18 shared fake response remains unchanged", async () => {
    const { loop, appRun, gate, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    await sendText(loop, s, `PUBLISH:${I}`);
    const response = { change_set_id: I, status: "awaiting_approval" };
    const data = ofType(await store.eventsAfter(s.session_id, 0), "tool_result")[0]!.data;
    expect(data).toEqual(B(response));
    expect(Object.prototype.hasOwnProperty.call(data, "result")).toBe(false);
    expect(appRun.publicationCalls).toEqual([{ tenantId: "demo-tenant", changeSetId: I }]);
    expect(gate.checks).toContainEqual(expect.objectContaining({
      action: "request_publication", args: { change_set_id: I }, decision: "allow",
    }));
  });
});

describe("ConverseLoop — finalization crash-safety", () => {
  it("a store append failure during finalization still releases the turn lock", async () => {
    const { loop, store } = makeLoop();
    const s = await loop.createOrGetSession("demo-tenant", "rooftop_demo");

    // Disk-error drill: the terminal transcript append throws.
    const origAppend = store.appendEvent.bind(store);
    store.appendEvent = async (sessionId, turnId, type, data) => {
      if (type === "turn_complete") throw new Error("disk full");
      return origAppend(sessionId, turnId, type, data);
    };

    const { done } = await loop.handleMessage({
      sessionId: s.session_id,
      tenantId: "demo-tenant",
      text: "hello",
      contextPacket: PACKET,
    });
    await done;

    // No eternal 409: the turns row is closed and the session is idle again...
    expect(await store.getActiveTurn(s.session_id)).toBeNull();
    expect((await store.getSession(s.session_id))?.status).toBe("idle");

    // ...and the next message starts a fresh turn normally.
    store.appendEvent = origAppend;
    await sendText(loop, s, "hello again");
    const events = await store.eventsAfter(s.session_id, 0);
    expect(ofType(events, "turn_complete")).toHaveLength(1);
  });
});

describe("ConverseLoop read run idempotency (RC-C02)", () => {
  type Outcome = "timeout" | "pre_ack" | "complete" | "failed" | "unavailable" | "invalid";
  type Route = "ordinary" | "batch_fallback";

  async function setup(options: {
    route?: Route;
    outcome?: Outcome;
    authority?: "both" | "none" | "session" | "turn";
    params?: Record<string, unknown>[];
    tool?: string;
  } = {}) {
    const outcome = options.outcome ?? "timeout";
    class RetryAppRunClient extends FakeAppRunClient {
      override async submitRun(
        req: Parameters<FakeAppRunClient["submitRun"]>[0],
      ): ReturnType<FakeAppRunClient["submitRun"]> {
        if (outcome === "pre_ack" && this.submitCalls.length === 0) {
          this.submitCalls.push(req);
          throw new Error("submission response lost");
        }
        return super.submitRun(req);
      }

      override async getJob(tenantId: string, jobId: string): Promise<Record<string, unknown>> {
        if (outcome === "unavailable") throw new Error("poll unavailable");
        if (outcome === "failed" || outcome === "invalid") {
          return { status: outcome === "failed" ? "failed" : "unexpected" };
        }
        return super.getJob(tenantId, jobId);
      }
    }
    const appRun = new RetryAppRunClient();
    if (options.route === "batch_fallback") {
      appRun.catalog = appRun.catalog.map(entry => entry.name === "count-by-layer"
        ? { ...entry, execution_class: "instant", batch_fallback: true } : entry);
    }
    if (options.tool === "solar-solve-proposal") {
      const write = appRun.catalog.find(entry => entry.name === "add-panel")!;
      appRun.catalog.push({ ...write, name: options.tool,
        capabilities: ["solve"] as unknown as typeof write.capabilities });
    }
    const results: SpineToolResult[] = [];
    const runner: SpineConverseRunner = {
      async *run(input) {
        for (const params of options.params ?? [{}, {}]) {
          results.push(await input.tools.execute("run_capability", {
            tool: options.tool ?? "count-by-layer", params,
            ...(options.tool === "solar-solve-proposal" ? {
              solve_context: { frame_ref: "frame-1", expected_rev: 0, phase: "initial" },
            } : {}),
          }));
        }
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    };
    const gate = new FakeGateClient();
    const store = new FakeSessionStore();
    const loop = new ConverseLoop({ runner, appRun, gate, store }, {
      readWaitS: outcome === "timeout" ? 0 : 15,
    });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const authority = options.authority ?? "both";
    const send = async (authorityTurnId = "app-turn-1") => {
      const turn = await loop.handleMessage({
        sessionId: session.session_id, tenantId: session.tenant_id,
        text: "Run the capability", contextPacket: PACKET,
        ...(authority === "both" || authority === "session" ? { authoritySessionId: "app-session" } : {}),
        ...(authority === "both" || authority === "turn" ? { authorityTurnId } : {}),
      });
      await turn.done;
    };
    const keys = () => appRun.submitCalls.map(call => (call as { idempotencyKey?: string }).idempotencyKey);
    return { appRun, gate, results, send, keys };
  }

  it.each(["ordinary", "batch_fallback"] as const)("%s read carries an authority-bound key", async route => {
    const fixture = await setup({ route, params: [{}] });
    await fixture.send();
    expect(fixture.appRun.submitCalls).toHaveLength(1);
    expect(fixture.keys()[0]).toMatch(/^run:[0-9a-f]{64}$/);
    expect(fixture.results[0]!.isError).not.toBe(true);
  });

  it.each(["none", "session", "turn"] as const)("omits the key with %s authority", async authority => {
    const fixture = await setup({ authority, params: [{}] });
    await fixture.send();
    expect(fixture.appRun.submitCalls).toHaveLength(1);
    expect(fixture.keys()[0]).toBeUndefined();
  });

  it.each(["add-panel", "solar-solve-proposal"])("omits the key for %s with authority", async tool => {
    const fixture = await setup({ tool, params: [{}] });
    vi.spyOn(fixture.gate, "check").mockResolvedValue({ decision: "allow", policy: "test-approved", rung: "R4" });
    await fixture.send();
    expect(fixture.appRun.submitCalls).toHaveLength(1);
    expect(fixture.appRun.submitCalls[0]!.tool).toBe(tool);
    expect(fixture.keys()[0]).toBeUndefined();
    expect(fixture.results[0]!.isError).not.toBe(true);
  });

  describe.each(["ordinary", "batch_fallback"] as const)("%s retries", route => {
    it.each(["timeout", "pre_ack", "unavailable", "invalid"] as const)(
      "keeps the same key after %s",
      async outcome => {
        const fixture = await setup({ route, outcome });
        await fixture.send();
        const keys = fixture.keys();
        expect(keys).toHaveLength(2);
        expect(keys[0]).toMatch(/^run:[0-9a-f]{64}$/);
        expect(keys[1]).toBe(keys[0]);
        if (outcome === "pre_ack" || outcome === "invalid") {
          expect(fixture.results[0]!.isError).toBe(true);
        } else {
          expect(JSON.parse(fixture.results[0]!.content)).toMatchObject({ pending: true, observation: outcome });
        }
      },
    );

    it.each(["complete", "failed"] as const)("uses a new key after terminal %s", async outcome => {
      const fixture = await setup({ route, outcome });
      await fixture.send();
      const keys = fixture.keys();
      expect(keys).toHaveLength(2);
      expect(keys[0]).toMatch(/^run:[0-9a-f]{64}$/);
      expect(keys[1]).toMatch(/^run:[0-9a-f]{64}$/);
      expect(keys[1]).not.toBe(keys[0]);
      expect(JSON.parse(fixture.results[0]!.content)).toMatchObject({ status: outcome });
    });
  });

  it("keeps a newer pending attempt open when an older overlapping read settles late", async () => {
    function deferred<T>() {
      let resolve!: (value: T) => void;
      let reject!: (reason: unknown) => void;
      const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
      return { promise, resolve, reject };
    }
    const polls = Array.from({ length: 5 }, () => ({
      started: deferred<void>(),
      result: deferred<Record<string, unknown>>(),
    }));
    class OverlapAppRunClient extends FakeAppRunClient {
      private pollIndex = 0;

      override async getJob(_tenantId: string, _jobId: string): Promise<Record<string, unknown>> {
        const poll = polls[this.pollIndex++]!;
        poll.started.resolve();
        return poll.result.promise;
      }
    }
    const appRun = new OverlapAppRunClient();
    const keys = () => appRun.submitCalls.map(call => (call as { idempotencyKey?: string }).idempotencyKey);
    let completed = false;
    const runner: SpineConverseRunner = {
      async *run(input) {
        const read = () => input.tools.execute("run_capability", { tool: "count-by-layer", params: {} });
        // A and B overlap on one unresolved attempt, so they share a key.
        const a = read();
        await polls[0]!.started.promise;
        const b = read();
        await polls[1]!.started.promise;
        const k0 = keys()[0];
        expect(k0).toMatch(/^run:[0-9a-f]{64}$/);
        expect(keys()[1]).toBe(k0);

        // A settles terminal, so C opens a new attempt with a new key.
        polls[0]!.result.resolve({ status: "complete" });
        expect(JSON.parse((await a).content)).toMatchObject({ status: "complete" });
        const c = read();
        await polls[2]!.started.promise;
        const k1 = keys()[2];
        expect(k1).toMatch(/^run:[0-9a-f]{64}$/);
        expect(k1).not.toBe(k0);

        // B settles late; it must not close C's attempt. C stays unresolved.
        polls[1]!.result.resolve({ status: "complete" });
        expect(JSON.parse((await b).content)).toMatchObject({ status: "complete" });
        polls[2]!.result.reject(new Error("poll unavailable"));
        expect(JSON.parse((await c).content)).toMatchObject({ pending: true, observation: "unavailable" });

        // C's retry reuses C's key.
        const d = read();
        await polls[3]!.started.promise;
        expect(keys()[3]).toBe(k1);
        expect(keys()).toHaveLength(4);
        expect(new Set(keys()).size).toBe(2);
        polls[3]!.result.resolve({ status: "complete" });
        expect(JSON.parse((await d).content)).toMatchObject({ status: "complete" });

        const next = read();
        await polls[4]!.started.promise;
        expect(keys()[4]).not.toBe(k1);
        expect(new Set(keys()).size).toBe(3);
        polls[4]!.result.resolve({ status: "complete" });
        expect(JSON.parse((await next).content)).toMatchObject({ status: "complete" });
        completed = true;
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    };
    const loop = new ConverseLoop({ runner, appRun, gate: new FakeGateClient(), store: new FakeSessionStore() });
    const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
    const turn = await loop.handleMessage({
      sessionId: session.session_id, tenantId: session.tenant_id,
      text: "Run the capability", contextPacket: PACKET,
      authoritySessionId: "app-session", authorityTurnId: "app-turn-1",
    });
    await turn.done;
    expect(appRun.submitCalls).toHaveLength(5);
    expect(completed).toBe(true);
  });

  it("distinguishes different params and canonicalizes nested object keys", async () => {
    const fixture = await setup({ params: [
      { layer: "Panels", filter: { a: 1, b: [{ x: 2, y: 3 }] } },
      { layer: "Other", filter: { a: 1, b: [{ x: 2, y: 3 }] } },
      { filter: { b: [{ y: 3, x: 2 }], a: 1 }, layer: "Panels" },
    ] });
    await fixture.send();
    const keys = fixture.keys();
    expect(keys).toHaveLength(3);
    expect(keys[0]).toMatch(/^run:[0-9a-f]{64}$/);
    expect(keys[1]).toMatch(/^run:[0-9a-f]{64}$/);
    expect(keys[1]).not.toBe(keys[0]);
    expect(keys[2]).toBe(keys[0]);
  });

  it("uses a different key for identical input on a later authority turn", async () => {
    const fixture = await setup({ params: [{}] });
    await fixture.send();
    await fixture.send("app-turn-2");
    const keys = fixture.keys();
    expect(keys).toHaveLength(2);
    expect(keys[0]).toMatch(/^run:[0-9a-f]{64}$/);
    expect(keys[1]).toMatch(/^run:[0-9a-f]{64}$/);
    expect(keys[1]).not.toBe(keys[0]);
  });
});
