import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { FileTenantBrokerApprovalStore } from "../src/ports/impl/tenantBrokerApprovalStore.js";
import { TenantBrokerStandardServiceProvider } from "../src/vendor/mushy-author/ports/impl/tenantBrokerStandardServiceProvider.js";
import { createStandardServicesFacade } from "../src/vendor/mushy-author/ports/impl/standardServicesFacade.js";
import { describe, expect, it, vi } from "vitest";
import { BuildPlan } from "../src/agent/buildPlan.js";
import { validateBranchPackage } from "../src/vendor/mushy-author/registry/branchPackageSchema.js";
import { validateToolPackage } from "../src/vendor/mushy-author/registry/toolPackageSchema.js";
import { studioAuthorPrompt } from "../src/vendor/mushy-author/agent/systemPrompt.js";
import { branchTargetPrompt } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import { SpineTurnAdapter } from "../src/agent/spineTurnAdapter.js";
import { archicadTargetPrompt } from "../src/vendor/mushy-author/agent/archicadTargetPrompt.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeConverseRunner } from "../src/ports/fakes/fakeConverseRunner.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeOAuthGrantProvider } from "../src/ports/fakes/fakeOAuthGrant.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";

it("clears only the current app mapping when its SDK transcript is lost", async () => {
  const store = new FakeSessionStore();
  await store.setAppSdkSession("demo-tenant", "app-a", "expired-sdk");
  await store.setAppSdkSession("demo-tenant", "app-b", "other-sdk");
  const adapter = new SpineTurnAdapter({ oauth: new FakeOAuthGrantProvider(),
    appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store,
    runnerFor: () => ({ async *run(input) {
      expect(input.resumeSdkSessionId).toBe("expired-sdk");
      yield { type: "done" as const, stopReason: "end_turn" as const,
        sdkSessionId: null, sdkSessionReset: true };
    } }),
  });
  for await (const _event of adapter.runTurn({ tenant_id: "demo-tenant",
    session_id: "app-a", turn_id: "turn-a", drawing_id: "rooftop_demo",
    text: "Continue", messages: [] })) { /* Drain the turn. */ }
  expect(await store.getAppSdkSession("demo-tenant", "app-a")).toBeNull();
  expect(await store.getAppSdkSession("demo-tenant", "app-b")).toBe("other-sdk");
});

it("seeds a new app mapping from that app's history rather than an unowned legacy SDK transcript", async () => {
  const runner = new FakeConverseRunner();
  const store = new FakeSessionStore();
  const legacy = await store.createOrGetSession("demo-tenant", "rooftop_demo");
  await store.updateSession(legacy.session_id, { sdk_session_id: "legacy-drawing-sdk" });
  const appRun = new FakeAppRunClient();
  const adapter = new SpineTurnAdapter({ oauth: new FakeOAuthGrantProvider(), appRun,
    gate: new FakeGateClient(), store, runnerFor: () => runner });
  for await (const _event of adapter.runTurn({
    tenant_id: "demo-tenant", session_id: "recipe-app", turn_id: "recipe-turn",
    drawing_id: "rooftop_demo", text: "STATE:summary",
    messages: [{ role: "user", text: "My recipe project history" }],
  })) { /* Drain the turn. */ }
  expect(runner.runs[0].resumeSdkSessionId).toBeUndefined();
  expect(runner.runs[0].userMessage).toContain("My recipe project history");
  expect(appRun.methodLog).toContain("getDrawingState");
  expect((await store.getSession(legacy.session_id))?.sdk_session_id).toBe("legacy-drawing-sdk");
});

it("isolates app conversations sharing a drawing and preserves each conversation on resume", async () => {
  const runner = new FakeConverseRunner();
  const adapter = new SpineTurnAdapter({
    oauth: new FakeOAuthGrantProvider(),
    appRun: new FakeAppRunClient(),
    gate: new FakeGateClient(),
    store: new FakeSessionStore(),
    runnerFor: () => runner,
  });
  const run = async (session: string, turn: string, text: string) => {
    for await (const _event of adapter.runTurn({
      tenant_id: "demo-tenant", session_id: session, turn_id: turn,
      drawing_id: "rooftop_demo", messages: [], text,
    })) { /* Drain the real adapter's turn. */ }
  };

  await run("drawing-conversation", "turn-1", "Discuss this drawing.");
  await run("recipe-project-conversation", "turn-2", "Author my recipe project validator.");
  await run("drawing-conversation", "turn-3", "Continue discussing the drawing.");
  await run("recipe-project-conversation", "turn-4", "Continue my validator.");

  expect(runner.runs).toHaveLength(4);
  expect(runner.runs[0].resumeSdkSessionId).toBeUndefined();
  expect(runner.runs[1].resumeSdkSessionId).toBeUndefined();
  expect(runner.runs[2].resumeSdkSessionId).toBe("fake-sdk-session-1");
  expect(runner.runs[3].resumeSdkSessionId).toBe("fake-sdk-session-2");
});

describe("archicadTargetPrompt Tapir 2.2 parity", () => {
  it("uses the exact PolyLine element type for queries and details", () => {
    const prompt = archicadTargetPrompt();
    expect(prompt).toMatch(/Ac\.GetElements\(string elementType\).*"PolyLine"/);
    expect(prompt).toMatch(/Ac\.GetDetails\(IEnumerable<ElementId> ids\).*"PolyLine"/);
    expect(prompt).not.toMatch(/["']Polyline["']/);
  });

  it("documents the slab detail response fields and closed outline", () => {
    const prompt = archicadTargetPrompt();
    expect(prompt).toMatch(/Ac\.GetDetails\(IEnumerable<ElementId> ids\).*zCoordinate.*level 0.*polygonOutline.*closing point repeated/);
    expect(prompt).not.toContain("polygonCoordinates");
  });

  it("keeps the contract when an approved tool name is supplied", () => {
    const base = archicadTargetPrompt();
    const named = archicadTargetPrompt("slab-inspector");
    expect(named).toContain(base);
    expect(named).toContain("The approved tool name is slab-inspector. Submit the package with exactly that name.");
  });
});

it("rejects malformed or excessive integration grants in plans and packages", () => {
  const base = {
    name: "erp-lookup", version: "1.0.0", description: "Look up a record",
    params: { type: "object", properties: {} }, returns: {},
    provenance: { author: "agent", session: "test", created: "2026-12-11T00:00:00Z", modified: "2026-12-11T00:00:00Z" },
  };
  const branch = (capabilities: string[], min_host_api?: number) => {
    const manifest = { ...base, capabilities, hosts: { min_release: 2025, min_host_api },
      entry: "main.csx", timeout_ms: 500, idempotent: true, review: { status: "unreviewed" } };
    return validateBranchPackage(manifest, { "tool.json": JSON.stringify(manifest), "main.csx": "return 1;" }, base.name, "branch");
  };
  const studio = (capabilities: string[]) =>
    validateToolPackage({ ...base, kind: "script", engine_op: "lookup", source_ref: "test", capabilities });
  const plan = (capabilities: string[]) =>
    BuildPlan.safeParse({ schema: "leaf.build-plan.v1", target: "studio", change_kind: "create", tool_name: base.name,
      title: "Lookup", summary: "Lookup", behavior: ["Read"], inputs: [], output: "Spec", capabilities,
      undo: "", assumptions: [], acceptance: [], answers: {} }).success;
  const valid = ["integration.call:erp"];
  expect(plan(valid)).toBe(true);
  expect(studio(valid)).toEqual([]);
  expect(branch(valid, 3)).toEqual([]);
  for (const slugs of [["a--b"], ["a".repeat(45)], Array.from({ length: 7 }, (_, i) => "s" + i)]) {
    const caps = slugs.map(s => "integration.call:" + s);
    expect(plan(caps)).toBe(false);
    expect(studio(caps).length).toBeGreaterThan(0);
    expect(branch(caps, 3).some(e => e.rule === "V8")).toBe(true);
  }
  for (const api of [undefined, 2]) expect(branch(valid, api).some(e => e.rule === "V10")).toBe(true);
});

it("keeps private and oversized integration definitions out of author prompts", () => {
  const prompts = (data?: unknown) => [studioAuthorPrompt(data), branchTargetPrompt(undefined, data)];
  const definitions = (description: string, count = 1) => ({
    integrations: Array.from({ length: count }, (_, i) => ({ slug: "erp-" + i,
      tools: Array.from({ length: 50 }, (_, j) => ({ tool_id: "spec-" + j, effect: "read",
        description, input_schema: { type: "object" } })) })),
  });
  const empty = prompts();
  for (const prompt of prompts(definitions("Read specs"))) expect(prompt).toContain('"slug":"erp-0"');
  for (const value of ["https://erp.invalid", "X-API-Key: sentinel", "sk-testsecret"]) {
    expect(prompts(definitions(value))).toEqual(empty);
  }
  const large = definitions("Read ".repeat(70), 4);
  expect(Buffer.byteLength(JSON.stringify(large))).toBeGreaterThan(65536);
  expect(prompts(large)).toEqual(empty);
});

it("binds workspace approval to this turn, actor, exact effect and single execution", async () => {
  const directory = await mkdtemp(join(tmpdir(), "chat-approval-"));
  try {
    const identity = { tenant_id: "tenant", subject_id: "alice", session_id: "session",
      authority_turn_id: "turn", subscription_mount_id: "mount", runner_profile_id: "spine" as const };
    const call = { service_id: "int-erp", tool_id: "3d-bom", arguments: { parts: [{ name: "caf\u00e9", qty: 2 }] } };
    // Python json.dumps(sort_keys=True, separators=(",", ":")) with external_write.
    const ref = { approval_id: "approval_12345678",
      argument_digest: "64effe664afe06d65b51d72f67e26a987d38f7f67d80b75915987417638667df" };
    const provider = new TenantBrokerStandardServiceProvider({
      endpoint: "https://broker.example/mcp", approvalStore: new FileTenantBrokerApprovalStore(directory),
      authorization: async () => { throw new Error("unexpected network"); },
    });
    let effect = "external_read";
    let executions = 0;
    Object.assign(provider, { openClient: async () => ({
      close: async () => {},
      callTool: async (name: string) => {
        if (name === "services_catalog") return { structuredContent: { status: "completed", tools: [{
          service_id: call.service_id, tool_id: call.tool_id, description: "BOM", requires_approval: true,
          input_schema: { type: "object" }, effect,
        }] } };
        if (name === "services_request") return { structuredContent: { ...ref,
          status: "approval_required", expires_at: Math.floor(Date.now() / 1000) + 120 } };
        if (name !== "services_confirm") throw new Error("unexpected tool");
        executions++;
        return { structuredContent: { status: "completed", result: { ok: true } } };
      },
    }) });
    const onApproval = vi.fn(async () => {});
    const handlers = new Map<string, (input: Record<string, unknown>) => Promise<{ isError?: boolean }>>();
    createStandardServicesFacade({ identity, provider, environment: "production", onApproval,
      sdk: { tool: (name, _description, _schema, handler) => handlers.set(name, handler),
        createSdkMcpServer: () => ({}) },
      z: { string: vi.fn(), record: vi.fn(), enum: vi.fn(), unknown: vi.fn() },
    });
    const request = handlers.get("services_request")!;
    expect((await request(call)).isError).toBe(true);
    expect(onApproval).not.toHaveBeenCalled();
    effect = "external_write";
    await request(call);
    expect(onApproval).toHaveBeenCalledWith(ref);
    expect((await handlers.get("services_confirm")!(ref)).isError).toBe(true);
    await expect(provider.confirm({ ...identity, subject_id: "other" }, ref.approval_id)).rejects.toThrow();
    expect(executions).toBe(0);
    await provider.recordHumanAuthenticatedApproval(identity, ref.approval_id, ref.argument_digest);
    const first = await provider.confirm(identity, ref.approval_id);
    expect(await provider.confirm(identity, ref.approval_id)).toEqual(first);
    expect(executions).toBe(1);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});
