import { expect, it } from "vitest";
import { projectWithoutDrawing } from "../src/agent/converseLoop.js";
import { SpineTurnAdapter } from "../src/agent/spineTurnAdapter.js";
import { HttpAppRunClient } from "../src/ports/impl/appRunClient.js";
import { FAKE_CATALOG } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeOAuthGrantProvider } from "../src/ports/fakes/fakeOAuthGrant.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import type { CapabilityEntry, ConverseRunInput, ConverseRunnerEvent } from "../src/ports/index.js";

const drawing = "33333333-3333-4333-8333-333333333333";
const version = "44444444-4444-4444-8444-444444444444";
const state = { binding: { schema: "leaf.project-execution-context.v1",
  organization_id: "11111111-1111-4111-8111-111111111111",
  project_id: "22222222-2222-4222-8222-222222222222", drawing_id: drawing,
  input_version_id: version, intake_sha256: "a".repeat(64) },
  revision: 3, graph_revision: 17, head_version_id: version, is_head: true,
  summary: { entity_total: 12, layers: [{ name: "Panels", count: 12 }] } };
const noDrawingPacket = { drawing: null, project_drawing: "none", versions: [],
  checkout: { held_by: null, expires_at: null } };
const samplePacket = { drawing: { id: "rooftop_demo", head_version: 1, entity_total: 4,
  layers: [{ name: "Panels", count: 4 }] }, versions: [],
  checkout: { held_by: null, expires_at: null } };
const guardMessage = "This project has no drawing.";

async function setup(tool = "drawing_state", args: Record<string, unknown> = { what: "summary" },
  reply: unknown = { binding: null }, catalog: CapabilityEntry[] = FAKE_CATALOG) {
  const requests: string[] = [];
  const client = new HttpAppRunClient({ baseUrl: "http://app", dispatchSecret: "synthetic",
    fetchImpl: (async url => {
      const path = new URL(String(url)).pathname;
      requests.push(path);
      if (path === "/internal/integrations/project-drawing-state") return Response.json(reply);
      if (path === "/api/capabilities") return Response.json({ families: [{ capabilities: catalog }] });
      if (path === "/api/drawings/rooftop_demo/summary") {
        return Response.json({ drawing_id: "rooftop_demo", entity_total: 4, head: 1 });
      }
      throw new Error("Unexpected drawing or dispatch request: " + path);
    }) as typeof fetch });
  const gate = new FakeGateClient();
  const store = new FakeSessionStore();
  await store.createOrGetSession("tenant", "rooftop_demo");
  const runner = {
    async *run(input: ConverseRunInput): AsyncIterable<ConverseRunnerEvent> {
      const verdict = await input.canUseTool("mcp__spine__" + tool, args);
      if (verdict.behavior === "allow") {
        const result = await input.tools.execute(tool, verdict.updatedInput);
        yield { type: "text_delta", text: result.content };
        yield { type: "text_delta", text: `[isError:${result.isError === true}]` };
      }
      yield { type: "done", stopReason: "end_turn", sdkSessionId: "no-drawing-test" };
    },
  };
  const adapter = new SpineTurnAdapter({ appRun: client, gate, store,
    oauth: new FakeOAuthGrantProvider(), runnerFor: () => runner });
  const run = async (contextPacket: Record<string, unknown> = noDrawingPacket) => {
    const events = [];
    for await (const event of adapter.runTurn({ tenant_id: "tenant", session_id: "app-session",
      turn_id: "app-turn", drawing_id: "rooftop_demo", messages: [], text: "inspect project",
      context_packet: contextPacket })) events.push(event);
    const text = events.filter(event => event.type === "text_delta").map(event => event.data.text).join("");
    return { events, text };
  };
  return { run, requests, gate };
}

it.each([
  [{ project_drawing: "none", drawing_id: null }, true],
  [{ drawing_id: null }, false],
  [{ project_drawing: "none", drawing_id: "rooftop_demo" }, false],
  [{ project_drawing: "none" }, false],
  [{ project_drawing: "bound", drawing_id: null }, false],
  [{}, false],
] as Array<[Record<string, unknown>, boolean]>)("recognizes only an explicit no-drawing project packet: %j", (packet, expected) => {
  expect(projectWithoutDrawing(packet)).toBe(expected);
});

it("returns a non-error no-drawing result without a gate consult or drawing read", async () => {
  const { run, requests, gate } = await setup();
  const { events, text } = await run();
  expect(text).toContain(JSON.stringify({ project_drawing: "none", drawing: null,
    message: "This project has no drawing. Nothing was read. Use the project's materials and reference materials instead." }));
  expect(text).toContain("[isError:false]");
  expect(requests.some(path => path.startsWith("/api/drawings/"))).toBe(false);
  expect(gate.checks).toHaveLength(0);
  expect(events.filter(event => event.type === "tool_call")).toHaveLength(1);
  expect(events.find(event => event.type === "tool_result")?.data).toMatchObject({ tool: "drawing_state", ok: true });
});

it.each([
  { tool: "add-panel", params: {} },
  { tool: "add-panel", dwg: "rooftop_demo", params: {} },
  { tool: "add-panel", dwg: "foreign", params: { drawing_id: "foreign" } },
  { tool: "count-by-layer", params: {} },
  { tool: "solve-only", params: {} },
  { tool: "unknown-tool", params: {} },
])("refuses drawing-scoped capability before reads, gate or proposal: %j", async args => {
  const catalog: CapabilityEntry[] = [...FAKE_CATALOG,
    { ...FAKE_CATALOG[0]!, name: "solve-only", capabilities: ["solve"] as unknown as CapabilityEntry["capabilities"] }];
  const { run, requests, gate } = await setup("run_capability", args, { binding: null }, catalog);
  const { events, text } = await run();
  expect(text).toContain(JSON.stringify({ project_drawing: "none", error_code: "project_has_no_drawing",
    message: "This project has no drawing, so drawing tools cannot run. Nothing was read or changed." }));
  expect(text).toContain("[isError:true]");
  expect(events.some(event => event.type === "proposed_run" || event.type === "confirmation_required")).toBe(false);
  expect(requests.some(path => path.startsWith("/api/drawings/") || path === "/api/run")).toBe(false);
  expect(gate.checks).toHaveLength(0);
  expect(events.filter(event => event.type === "tool_call")).toHaveLength(1);
  expect(events.find(event => event.type === "tool_result")?.data).toMatchObject({ tool: "run_capability", ok: false });
});

it.each([{}, samplePacket, noDrawingPacket])("reads a project's bound drawing instead of guarding it: %j", async packet => {
  const { run, requests, gate } = await setup("drawing_state", { what: "summary" }, state);
  const { text } = await run(packet);
  expect(text).toContain(drawing);
  expect(text).toContain('"entity_total":12');
  expect(text).toContain("[isError:false]");
  expect(text).not.toContain(guardMessage);
  expect(requests.some(path => path.startsWith("/api/drawings/"))).toBe(false);
  expect(gate.checks.some(check => check.action === "read_platform_state")).toBe(true);
});

it("preserves the non-project sample drawing read", async () => {
  const { run, requests } = await setup();
  const { text } = await run(samplePacket);
  expect(requests).toContain("/api/drawings/rooftop_demo/summary");
  expect(text).toContain("rooftop_demo");
  expect(text).toContain("[isError:false]");
  expect(text).not.toContain(guardMessage);
});

it.each([
  { ...FAKE_CATALOG[2]!, name: "project-view", kind: "view" as const },
  { ...FAKE_CATALOG[0]!, name: "project-tool", capabilities: [] },
])("keeps non-drawing capabilities on their existing gate path: $name", async entry => {
  const { run, gate } = await setup("run_capability", { tool: entry.name, params: {} },
    { binding: null }, [entry]);
  gate.deny(entry.name, "test gate reached");
  const { text } = await run();
  expect(gate.checks.find(check => check.args.tool === entry.name)?.action).toBe("run_read_tool");
  expect(text).toContain("test gate reached");
  expect(text).not.toContain("project_has_no_drawing");
});
