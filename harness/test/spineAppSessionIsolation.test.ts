import { mkdtemp, rm } from "node:fs/promises";
import type { IncomingMessage, ServerResponse } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { FileTenantBrokerApprovalStore } from "../src/ports/impl/tenantBrokerApprovalStore.js";
import { TenantBrokerStandardServiceProvider } from "../src/vendor/mushy-author/ports/impl/tenantBrokerStandardServiceProvider.js";
import { createStandardServicesFacade } from "../src/vendor/mushy-author/ports/impl/standardServicesFacade.js";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocalRelayBroker, localRelayBroker, MAX_LINE } from "../src/localRelay/localRelayBroker.js";
import { createHarness } from "../src/server.js";
import type { HarnessPorts } from "../src/ports/index.js";
import { BuildPlan } from "../src/agent/buildPlan.js";
import { validateBranchPackage } from "../src/vendor/mushy-author/registry/branchPackageSchema.js";
import { validateToolPackage } from "../src/vendor/mushy-author/registry/toolPackageSchema.js";
import { studioAuthorPrompt } from "../src/vendor/mushy-author/agent/systemPrompt.js";
import { branchTargetPrompt } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import { SpineTurnAdapter } from "../src/agent/spineTurnAdapter.js";
import { ConverseLoop, type ConversePorts } from "../src/agent/converseLoop.js";
import { ConverseSdkRunner } from "../src/ports/impl/converseSdkRunner.js";
import { usdToUnits, UsdBudgetMeter } from "../src/vendor/mushy-author/ports/impl/usdBudget.js";
import { archicadTargetPrompt } from "../src/vendor/mushy-author/agent/archicadTargetPrompt.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeConverseRunner } from "../src/ports/fakes/fakeConverseRunner.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeOAuthGrantProvider } from "../src/ports/fakes/fakeOAuthGrant.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import { PIECES_MCP_TOOLS } from "../src/vendor/mushy-author/registry/pieces.generated.js";
import { Ajv2020 } from "ajv/dist/2020.js";
import librarySchema from "../library/schema/library-entry.v1.schema.json" with { type: "json" };
import { LIBRARY_INDEX } from "../src/agent/library/index.generated.js";
import {
  canonicalDigest, forScope, LibraryScopeError, type LibraryAdmissionCounts,
} from "../src/agent/library/registry.js";
import { composeLibrary } from "../src/agent/library/compose.js";
import { composeOperations } from "../src/agent/composeOperations.js";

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

describe("per-turn USD budget", () => {
  const model = "claude-sonnet-5-5";
  const turn = (budget_usd: unknown) => ({
    tenant_id: "demo-tenant", session_id: "app-budget", turn_id: "turn-budget",
    drawing_id: "rooftop_demo", text: "Hello", messages: [], model, budget_usd,
  });
  const ports = () => ({
    oauth: new FakeOAuthGrantProvider(), appRun: new FakeAppRunClient(),
    gate: new FakeGateClient(), store: new FakeSessionStore(),
  });
  const input = (budgetUsd: number) => ({
    systemPrompt: "Test", userMessage: "Hello", model, budgetUsd,
    tools: { list: () => [], execute: vi.fn() }, canUseTool: vi.fn(),
  });
  const assistant = (input_tokens: number, output_tokens = 0) => ({
    type: "assistant", session_id: "sdk-budget",
    message: { content: [{ type: "text", text: "Hello" }], usage: { input_tokens, output_tokens } },
  });
  const RESULT = { type: "result", subtype: "success", num_turns: 1, total_cost_usd: 0.001 };
  const fakeSdk = async () => ({
    async *query({ options }: { options: { abortController: AbortController } }) {
      for (const message of [assistant(10_000, 2_000), assistant(1), RESULT]) {
        if (options.abortController.signal.aborted) return;
        yield message;
      }
    },
    tool: (name: string) => ({ name }),
    createSdkMcpServer: () => ({}),
  });
  async function collect<T>(stream: AsyncIterable<T>) {
    const events: T[] = [];
    for await (const event of stream) events.push(event);
    return events;
  }

  it("settles the first over-budget step before reporting cap_hit", async () => {
    const grant = await new FakeOAuthGrantProvider().getGrant("demo-tenant");
    const runner = new ConverseSdkRunner({ grant, sdkImport: fakeSdk });
    const events = await collect(runner.run(input(0.05)));
    expect(events.slice(-2)).toMatchObject([
      { type: "usage", usage: { cost_tokens: 12_000, total_cost_usd: 0.06 } },
      { type: "done", stopReason: "cap_hit", error: { error_code: "cap_hit" } },
    ]);
    const adapter = new SpineTurnAdapter({ ...ports(), runnerFor: () => runner }, { model });
    const wire = await collect(adapter.runTurn(turn(0.05)));
    expect(wire.slice(-3)).toMatchObject([
      { type: "turn_usage", data: { total_cost_usd: 0.06 } },
      { type: "error", data: { error: { error_code: "cap_hit" } } },
      { type: "turn_complete", data: { stop_reason: "cap_hit" } },
    ]);
  });

  it("rejects malformed budgets before importing the SDK or starting a turn", async () => {
    const sdkImport = vi.fn(fakeSdk);
    const grant = await new FakeOAuthGrantProvider().getGrant("demo-tenant");
    const runner = new ConverseSdkRunner({ grant, sdkImport });
    const runnerFor = vi.fn(() => runner);
    const adapter = new SpineTurnAdapter({ ...ports(), runnerFor });
    for (const value of [NaN, 0, -1, "5"]) {
      await expect(collect(runner.run(input(value as number)))).rejects.toThrow("converse_turn_budget_invalid");
      await expect(adapter.runTurn(turn(value)).next()).rejects.toThrow("converse_turn_budget_invalid");
    }
    expect(sdkImport).not.toHaveBeenCalled();
    expect(runnerFor).not.toHaveBeenCalled();
  });

  it("rounds costs up and the budget down in integer units across sub-cent steps", () => {
    expect(usdToUnits(0.1 + 0.2, "ceil")).toBe(30_000_001n);
    expect(usdToUnits(0.000800009, "floor")).toBe(80_000n);
    expect(usdToUnits(0.000000001, "ceil")).toBe(1n);
    // A floating-point sum of 0.0003 and 0.0005 falls just below 0.0008.
    const meter = new UsdBudgetMeter(0.000800009, "claude-haiku-5-5");
    expect(meter.observe(assistant(300))).toBe(false);
    expect(meter.remainingUsd()).toBe(0.0005);
    expect(meter.observe(assistant(500))).toBe(true);
    expect(meter.remainingUsd()).toBe(0);
    expect(meter.settleUsd()).toBe(0.0008);
  });

  it("dispatches an approved plan's fallback author_tool only on normal completion", async () => {
    for (const stopReason of ["cap_hit", "end_turn"] as const) {
      const { store, appRun } = ports();
      const authorToolFromPlan = vi.fn(async () => ({
        contract: "leaf.customization-stage-job.v1", status: "queued", tool_target: "archicad",
        change_set_id: "e37919b5-5ccc-4731-8a1c-7f381d5d0954",
      }));
      Object.assign(appRun, { authorToolFromPlan });
      const check: ConversePorts["gate"]["check"] = async action => action === "propose_build_plan"
        ? { decision: "awaiting_approval", confirmation_id: "budget-plan" } : { decision: "allow" };
      let proposing = true;
      const runner: ConversePorts["runner"] = {
        async *run(request) {
          if (proposing) {
            await request.tools.execute("propose_plan", { plan: {
              schema: "leaf.build-plan.v1", target: "archicad", change_kind: "create", tool_name: "test-archicad",
              title: "Archicad tally", summary: "Count the current selection", behavior: ["Read the current selection"],
              inputs: [], output: "Element count", capabilities: ["drawing.read"], undo: "",
              assumptions: [], acceptance: [], answers: {},
            } });
          }
          yield { type: "done", stopReason: proposing ? "end_turn" : stopReason, sdkSessionId: null };
        },
      };
      const loop = new ConverseLoop({ store, appRun, runner, gate: { check } });
      const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
      const base = { sessionId: session.session_id, tenantId: "demo-tenant", authoritySessionId: "app-budget",
        contextPacket: { inline_authoring: { plan_mode: true } } };
      await (await loop.handleMessage({ ...base, text: "Build a tally", authorityTurnId: "proposal" })).done;
      proposing = false;
      // Leave funds available so the meter cannot mask a missing stopReason guard.
      const confirm = await loop.handleMessage({ ...base, authorityTurnId: "confirmation",
        ...(stopReason === "cap_hit" ? { budgetUsd: 0.05 } : {}),
        confirm: { confirmationId: "budget-plan", approved: true } });
      await confirm.done;
      const events = (await store.eventsAfter(session.session_id, 0)).filter(e => e.turn_id === confirm.turnId);
      expect(events.find(e => e.type === "turn_complete")?.data).toMatchObject({ stop_reason: stopReason });
      expect(authorToolFromPlan).toHaveBeenCalledTimes(stopReason === "cap_hit" ? 0 : 1);
    }
  });

  it("refuses unmetered tenant providers before the first event or runner call", async () => {
    const run = vi.fn();
    const adapter = new SpineTurnAdapter({ ...ports(), runnerFor: () => ({ run }),
      tenantRunnerFor: async () => ({ runner: { run }, secrets: [] }) });
    await expect(adapter.runTurn(turn(0.25)).next()).rejects.toThrow("converse_turn_budget_unsupported_provider");
    expect(run).not.toHaveBeenCalled();
  });
});

describe("library registry scope", () => {
  const P1 = "0b5f6e2a-1c3d-4e5f-8a9b-0c1d2e3f4a5b";
  const template = LIBRARY_INDEX.entries[0]!;
  const fixture = (id: string, visibility: string, title: string, aliases: string[]) => {
    const base = JSON.parse(JSON.stringify(template)) as Record<string, unknown>;
    const files = (base.sources as { files: unknown }[])[0]!.files;
    const entry: Record<string, unknown> = { ...base, id, visibility, title, aliases,
      purpose: `${title} for one fixture tenant.`, owner: "team:fixture",
      sources: [{ repo: "tenant", revision: "0".repeat(40), target: "studio", files }] };
    entry.digest = canonicalDigest(entry);
    return entry;
  };
  const P = template;
  const A = fixture("acme-a.quokka-planner", "firm:a", "Zephyrine Quokka Planner", ["quokka-zephyr-plan"]);
  const B = fixture("acme-b.heron-layout", "firm:b", "Borealis Heron Layout", ["heron-borealis"]);
  const X = fixture("acme-a.project-ledger", `project:${P1}`, "Xanthic Project Ledger", ["xanthic-ledger"]);
  const batch = [1, 2, 3, 4, 5, 6].map(n => fixture(`acme-a.batch-${n}`, "firm:a", `Zephyrine Batch ${n}`, []));
  // Each tenant gets only the private set the server loaded for it.
  const setA = { ownerTenantId: "a", entries: [A, X, ...batch] };
  const setB = { ownerTenantId: "b", entries: [B] };
  const tenantA = forScope({ tenantId: "a", projectIds: [] }, setA);
  const tenantB = forScope({ tenantId: "b", projectIds: [] }, setB);
  const counted = (scope: { tenantId: string; projectIds: string[] }, set: { ownerTenantId: string; entries: unknown[] }) => {
    const audit: { counts?: LibraryAdmissionCounts } = {};
    const handle = forScope(scope, set, value => { audit.counts = value; });
    return { handle, counts: audit.counts! };
  };
  const refOf = (entry: Record<string, unknown> | typeof P) => `${String(entry.id)}@${String(entry.version)}`;
  type Page = { readonly results: readonly { readonly ref: string }[]; readonly total: number; readonly next_cursor?: string };
  const top = (result: unknown) => (result as Page).results?.[0]?.ref;
  const UNAVAILABLE = '{"error":"unavailable","message":"No accessible library entry matches that reference."}';

  it("resolves each pinned CAD contract and checks its example against the generated tool schema", () => {
    const validator = new Ajv2020({ strict:false, allErrors:true });
    const entries = LIBRARY_INDEX.entries.filter(e=>e.lowers_to);
    expect(entries.map(e=>e.lowers_to!.replaceAll(".", "_")).sort())
      .toEqual(PIECES_MCP_TOOLS.map(t=>t.name).sort());
    for (const entry of entries) {
      const ref = refOf(entry);
      const tool = PIECES_MCP_TOOLS.find(t=>t.name===entry.lowers_to!.replaceAll(".", "_"))!;
      const card = tenantA.inspect({ref, fields:["example","ports","lowers_to"]});
      expect(card).toMatchObject({ref, digest:entry.digest, reference_only:true,
        lowers_to:entry.lowers_to, ports:entry.ports, example:{args:expect.any(Object)}});
      if (!("example" in card)) throw Error(ref);
      const example = card.example as {args:Record<string,unknown>;note?:string};
      const validate = validator.compile(tool.inputSchema);
      expect(validate(example.args), ref+" "+validator.errorsText(validate.errors)).toBe(true);
      if (entry.hosts.every(h=>h.status==="planned")) expect(example.note).toContain("Planned only");
    }
  });

  it("returns the required operations in the first five suggestions for known design tasks", () => {
    for (const [host,goal,ids] of [
      ["studio","group nearby elements in a saved selection",["geometry.adjacent-selection"]],
      ["studio","inset a polygon with holes and fit angled panels",["geometry.inset-boundary","geometry.angled-panels"]],
      ["studio","edit a quantity schedule and export CSV",["ui.quantity-schedule","data.quantity-csv"]],
      ["archicad","group selection by type and check possible clashes",["recipe.archicad.selection-count","recipe.archicad.clash-report"]],
      ["archicad","irregular solar layout with rotated panels",["recipe.archicad.angled-solar"]],
      ["autocad","place blocks from a CSV file",["recipe.autocad.csv-placement"]],
      ["revit","build storeys from a footprint and check clashes",["recipe.revit.footprint-storeys","recipe.revit.footprint-clashes"]],
    ] as const) {
      const page = tenantA.find({host,goal}) as Page;
      const found = page.results.slice(0,5).map(hit=>hit.ref.split("@")[0]);
      for(const id of ids) expect(found,goal).toContain("leaf."+id);
    }
    const query = {goal:"group adjacent elements",output:{type:"ElementGroup[]"}};
    expect(top(tenantA.find({...query,host:"studio"}))).toBe("leaf.geometry.adjacent-selection@1.0.0");
    expect(JSON.stringify(tenantA.find({...query,host:"archicad"}))).not.toContain("leaf.geometry.adjacent-selection");
  });

  it("finds the schedule reader, editable table and CSV formatter as separate references", () => {
    for (const [host, goal, id, permissions] of [
      ["archicad", "validated selection schedule by type", "leaf.recipe.archicad.selection-schedule", ["drawing.read"]],
      ["studio", "editable quantity schedule table", "leaf.ui.quantity-schedule", ["file.read","file.write"]],
      ["studio", "export quantities as CSV", "leaf.data.quantity-csv", []],
    ] as const) {
      const result = tenantA.find({host, goal});
      expect(top(result)).toBe(id + (id === "leaf.recipe.archicad.selection-schedule" ? "@1.0.2" : "@1.0.0"));
      expect(result).toMatchObject({reference_only:true});
      expect(LIBRARY_INDEX.entries.find(e => e.id === id)?.permissions).toEqual(permissions);
    }
  });

  it("distinguishes local transforms and irregular panel previews from Archicad recipes", () => {
    const regions = LIBRARY_INDEX.entries.find(e => e.id === "leaf.geometry.inset-boundary")!
      .ports.outputs.find(p => p.name === "regions")!;
    const inputs = [{type:regions.type, unit:regions.unit}];
    expect(top(tenantA.find({goal:"rotate survey coordinates around local origin",host:"studio",
      output:{type:"LocalFrame"}}))).toBe("leaf.geometry.local-frame@1.0.0");
    expect(top(tenantA.find({goal:"angled solar panels across irregular regions",host:"studio",
      inputs, output:{type:"Number",unit:"kW"}}))).toBe("leaf.geometry.angled-panels@1.0.0");
    expect(JSON.stringify(tenantA.find({goal:"angled solar panels",host:"archicad",inputs})))
      .not.toContain("leaf.geometry.angled-panels");
    const angled = {goal:"angled solar panels on irregular site", host:"archicad" as const,
      inputs:[{type:"Integer",unit:"mdeg"}],output:{type:"Ring[]",unit:"m"}};
    expect(top(tenantA.find(angled))).toBe("leaf.recipe.archicad.angled-solar@1.0.0");
    expect(JSON.stringify(tenantA.find({...angled,host:"revit"}))).not.toContain("leaf.recipe.archicad.angled-solar");
    expect(tenantA.find(angled)).toMatchObject({results:expect.arrayContaining([expect.objectContaining({
      ref:"leaf.recipe.archicad.angled-solar@1.0.0", why:expect.arrayContaining(["inputs and output match"]),
      missing_inputs:expect.not.arrayContaining(["angle_mdeg"])
    })])});
    const degrees = tenantA.find({...angled,inputs:[{type:"Integer",unit:"deg"}]});
    expect(degrees).toMatchObject({results:expect.arrayContaining([expect.objectContaining({
      ref:"leaf.recipe.archicad.angled-solar@1.0.0", why:expect.not.arrayContaining(["inputs and output match"]),
      missing_inputs:expect.arrayContaining(["angle_mdeg"])
    })])});
  });

  it("finds the inset operation when a polygon must preserve holes and split regions", () => {
    const result = tenantB.find({host:"studio", goal:"inset a polygon boundary with holes",
      inputs:[{type:"Point[]", unit:"m"},{type:"Ring[]", unit:"m"}], output:{type:"Region[]", unit:"m"}});
    expect(top(result)).toBe("leaf.geometry.inset-boundary@1.0.0");
    expect(result).toMatchObject({reference_only:true});
  });

  it("finds a pure exterior validator for polygon points in metres", () => {
    const result = tenantA.find({host:"studio", goal:"validate polygon winding and area",
      inputs:[{type:"Point[]", unit:"m"}], output:{type:"Number", unit:"m2"}});
    expect(top(result)).toBe("leaf.geometry.simple-polygon@1.0.0");
    expect(result).toMatchObject({reference_only:true});
  });

  it("finds D01 for material takeoffs in either scope with the grid output port", () => {
    const grid = LIBRARY_INDEX.entries.find(e => e.id === "leaf.geometry.rect-grid")!;
    const {type, unit} = grid.ports.outputs.find(port => port.name === "boxes")!;
    for (const registry of [tenantA, tenantB]) {
      const result = registry.find({ goal: "count rectangles and total material area", host: "studio",
        inputs: [{type, unit}], output: {type: "Number", unit: "m2"} });
      expect(top(result)).toBe("leaf.data.rectangle-totals@1.0.0");
    }
  });

  it("(a) never shows another firm's id, title or aliases in Find", () => {
    const secrets = [A.id, A.title, ...(A.aliases as string[])].map(value => String(value).toLowerCase());
    for (const goal of [String(A.title), "quokka-zephyr-plan", String(A.id)]) {
      const serialized = JSON.stringify(tenantB.find({ goal })).toLowerCase();
      for (const secret of secrets) expect(serialized).not.toContain(secret);
      expect(serialized).not.toContain("acme-a");
    }
    expect(top(tenantA.find({ goal: "quokka-zephyr-plan" }))).toBe(refOf(A));
    expect(JSON.stringify(tenantA.find({ goal: String(B.title) }))).not.toContain("acme-b");
    expect(top(tenantA.find({ goal: String(P.id) }))).toBe(refOf(P));
    expect(top(tenantB.find({ goal: String(P.id) }))).toBe(refOf(P));
    expect(tenantA.find({ goal: "zephyrine", tenant: "a" })).toMatchObject({ error: "scope_not_allowed" });
    expect(tenantA.inspect({ ref: String(A.id), scope: { tenantId: "b" } })).toMatchObject({ error: "scope_not_allowed" });
    expect(Object.keys(tenantA.stats)).toEqual(["visible"]);
  });

  it("refuses a private set owned by another tenant and drops a foreign firm entry from a tenant's own set", () => {
    expect(() => forScope({ tenantId: "a", projectIds: [] }, setB)).toThrow(LibraryScopeError);
    expect(() => forScope({ tenantId: "a", projectIds: [] }, setB)).toThrow("library_owner_mismatch");
    const smuggled = counted({ tenantId: "a", projectIds: [] }, { ownerTenantId: "a", entries: [A, B] });
    expect(smuggled.counts).toEqual({ excluded_integrity: 0, excluded_scope: 1 });
    expect(JSON.stringify(smuggled.handle.inspect({ ref: String(B.id) }))).toBe(UNAVAILABLE);
    expect(JSON.stringify(smuggled.handle.find({ goal: String(B.title) }))).not.toContain("acme-b");
    expect(smuggled.handle.inspect({ ref: String(A.id) })).toMatchObject({ ref: refOf(A) });
  });

  it("(b) answers another firm's id with the same bytes as an unknown id", () => {
    const foreign = JSON.stringify(tenantB.inspect({ ref: String(A.id) }));
    expect(foreign).toBe(JSON.stringify(tenantB.inspect({ ref: "nobody.invented-this" })));
    expect(foreign).toBe(UNAVAILABLE);
    expect(JSON.stringify(tenantB.inspect({ ref: refOf(A) }))).toBe(UNAVAILABLE);
    expect(tenantA.inspect({ ref: String(A.id) })).toMatchObject({ ref: refOf(A), digest: A.digest });
  });

  it("(c) rejects a cursor minted for another scope", () => {
    const first = tenantA.find({ goal: "zephyrine" }) as Page;
    expect(first.results).toHaveLength(5);
    expect(first.total).toBe(7);
    const cursor = first.next_cursor!;
    expect(typeof cursor).toBe("string");
    expect(tenantA.find({ goal: "zephyrine", cursor })).toMatchObject({ total: 7, results: [{}, {}] });
    expect(tenantB.find({ goal: "zephyrine", cursor })).toMatchObject({ error: "stale_cursor" });
    expect(tenantA.find({ goal: "zephyrine batch", cursor })).toMatchObject({ error: "stale_cursor" });
    // Same tenant, same set, one unused project grant: the visible sets are identical, only the scope digest differs.
    const wider = forScope({ tenantId: "a", projectIds: ["7d3c2b1a-0f9e-4d8c-b7a6-5f4e3d2c1b0a"] }, setA);
    expect(wider.stats).toEqual(tenantA.stats);
    const widerFirst = wider.find({ goal: "zephyrine" }) as Page;
    expect(widerFirst.results).toEqual(first.results);
    expect(widerFirst.total).toBe(first.total);
    expect(wider.find({ goal: "zephyrine", cursor })).toMatchObject({ error: "stale_cursor" });
  });

  it("(d) matches the Python digest and validates every index record against the schema", () => {
    const validate = new Ajv2020({ strict: false, allErrors: true }).compile(librarySchema);
    expect(LIBRARY_INDEX.entries.length).toBeGreaterThan(0);
    for (const entry of LIBRARY_INDEX.entries) {
      expect(canonicalDigest(entry)).toBe(entry.digest);
      expect(validate(entry), JSON.stringify(validate.errors)).toBe(true);
    }
    expect(counted({ tenantId: "a", projectIds: [] }, setA).counts).toEqual({ excluded_integrity: 0, excluded_scope: 1 });
  });

  it("(e) excludes a private entry tampered after its digest was computed", () => {
    const target = fixture("acme-a.tamper-target", "firm:a", "Tamper Target", []);
    const tampered = { ...target, title: "Tamper Targes" };
    const clean = forScope({ tenantId: "a", projectIds: [] }, { ownerTenantId: "a", entries: [target] });
    expect(clean.inspect({ ref: String(target.id) })).toMatchObject({ ref: refOf(target) });
    const dirty = counted({ tenantId: "a", projectIds: [] }, { ownerTenantId: "a", entries: [tampered] });
    expect(dirty.counts).toEqual({ excluded_integrity: 1, excluded_scope: 0 });
    expect(JSON.stringify(dirty.handle.inspect({ ref: String(target.id) }))).toBe(UNAVAILABLE);
    // Digest-valid but out of schema bounds: a 50,000-char host status, or a semver longer than 32 characters.
    const hosts = (target.hosts as Record<string, unknown>[]).map(host => ({ ...host }));
    hosts[0]!.status = "x".repeat(50_000);
    const longStatus: Record<string, unknown> = { ...target, hosts };
    longStatus.digest = canonicalDigest(longStatus);
    const longVersion: Record<string, unknown> = { ...target, version: `1.0.${"1".repeat(40)}` };
    longVersion.digest = canonicalDigest(longVersion);
    const bounded = counted({ tenantId: "a", projectIds: [] }, { ownerTenantId: "a", entries: [longStatus, longVersion] });
    expect(bounded.counts).toEqual({ excluded_integrity: 2, excluded_scope: 0 });
    expect(JSON.stringify(bounded.handle.inspect({ ref: String(target.id) }))).toBe(UNAVAILABLE);
  });

  it("(f) shows a project entry only when its project is granted", () => {
    expect(JSON.stringify(tenantA.inspect({ ref: String(X.id) }))).toBe(UNAVAILABLE);
    expect(JSON.stringify(tenantA.find({ goal: "xanthic-ledger" }))).not.toContain("acme-a.project-ledger");
    const granted = forScope({ tenantId: "a", projectIds: [P1] }, setA);
    expect(granted.inspect({ ref: String(X.id) })).toMatchObject({ ref: refOf(X) });
    expect(top(granted.find({ goal: "xanthic-ledger" }))).toBe(refOf(X));
    expect(JSON.stringify(forScope({ tenantId: "b", projectIds: [P1] }, setB).inspect({ ref: String(X.id) })))
      .toBe(UNAVAILABLE);
  });
});

describe("library compose", () => {
  const template = LIBRARY_INDEX.entries[0]!;
  type PortSpec = [name: string, type: string, unit: string, frame?: string];
  const ports = (list: PortSpec[]) => list.map(([name, type, unit, frame = "none"]) => ({ name, type, unit, frame }));
  const entry = (id: string, spec: {
    visibility?: string; inputs?: PortSpec[]; outputs?: PortSpec[]; permissions?: string[];
    undo?: [string, string]; drawing?: string; files?: string; dependencies?: { id: string; range: string }[];
  }) => {
    const base = JSON.parse(JSON.stringify(template)) as Record<string, unknown>;
    const files = (base.sources as { files: unknown }[])[0]!.files;
    const record: Record<string, unknown> = { ...base, id, title: `Fixture ${id}`, aliases: [],
      purpose: "Compose fixture.", owner: "team:fixture", visibility: spec.visibility ?? "firm:a",
      sources: [{ repo: "tenant", revision: "0".repeat(40), target: "studio", files }],
      ports: { inputs: ports(spec.inputs ?? []), outputs: ports(spec.outputs ?? []) },
      hosts: ["autocad", "archicad", "revit"].map(host => ({ host, status: "implemented" })),
      permissions: spec.permissions ?? [],
      undo: { mode: spec.undo?.[0] ?? "not-needed", verified_on: spec.undo?.[1] ?? "none" },
      side_effects: { drawing: spec.drawing ?? "none", files: spec.files ?? "none", network: "none" },
      ...(spec.dependencies ? { dependencies: spec.dependencies } : {}) };
    record.digest = canonicalDigest(record);
    return record;
  };
  const setA = { ownerTenantId: "a", entries: [
    entry("acme-a.mm-source", { outputs: [["length", "Number", "mm"]] }),
    entry("acme-a.m-sink", { inputs: [["length", "Number", "m"]] }),
    entry("acme-a.world-source", { outputs: [["at", "Point", "m", "world"]] }),
    entry("acme-a.site-sink", { inputs: [["at", "Point", "m", "site-lower-left"]] }),
    entry("acme-a.drawing-source", { outputs: [["at", "Point", "drawing", "world"]] }),
    entry("acme-a.metric-sink", { inputs: [["at", "Point", "m", "world"]] }),
    entry("acme-a.needs-hidden", { dependencies: [{ id: "acme-b.heron-layout", range: "^1.0.0" }] }),
    entry("acme-a.needs-visible", { dependencies: [{ id: "acme-a.mm-source", range: "^1.0.0" }] }),
    entry("acme-a.reader", { outputs: [["ids", "Id[]", "none"]], permissions: ["drawing.read"], drawing: "read" }),
    entry("acme-a.writer", { inputs: [["ids", "Id[]", "none"]], outputs: [["ids", "Id[]", "none"]],
      permissions: ["drawing.write"], undo: ["host-transaction", "emulator"], drawing: "modify" }),
    entry("acme-a.filer", { inputs: [["ids", "Id[]", "none"]], permissions: ["drawing.write", "file.read"],
      undo: ["compensating", "unit"], drawing: "add", files: "read-local" }),
  ] };
  const tenantA = forScope({ tenantId: "a", projectIds: [] }, setA);
  const tenantB = forScope({ tenantId: "b", projectIds: [] },
    { ownerTenantId: "b", entries: [entry("acme-b.heron-layout", { visibility: "firm:b" })] });
  const UNAVAILABLE = '{"error":"unavailable","message":"No accessible library entry matches that reference."}';
  const pair = (host: string, from: string, to: string, link: [string, string]) => ({ version: 1, host,
    nodes: [{ id: "src", ref: from }, { id: "dst", ref: to }], connections: [{ from: link[0], to: link[1] }] });

  it("(a) rejects a mm -> m connection at its exact input port", () => {
    const proposal = pair("archicad", "acme-a.mm-source", "acme-a.m-sink", ["src.length", "dst.length"]);
    const rejected = { valid: false, path: "dst.inputs.length", error: "unit mismatch: src.length mm -> dst.length m" };
    expect(composeLibrary(tenantA, proposal)).toMatchObject(rejected);
    expect(composeLibrary(tenantA, JSON.stringify(proposal))).toMatchObject(rejected);
  });

  it("(b) rejects a world -> site-lower-left frame mismatch", () => {
    expect(composeLibrary(tenantA, pair("revit", "acme-a.world-source", "acme-a.site-sink", ["src.at", "dst.at"])))
      .toMatchObject({ valid: false, path: "dst.inputs.at",
        error: "frame mismatch: src.at world -> dst.at site-lower-left" });
  });

  it("(c) returns a drawing_units decision for a drawing <-> m link on AutoCAD only", () => {
    const link: [string, string] = ["src.at", "dst.at"];
    expect(composeLibrary(tenantA, pair("autocad", "acme-a.drawing-source", "acme-a.metric-sink", link)))
      .toMatchObject({ valid: true, missing: [{ path: "dst.inputs.at", decision: "drawing_units" }],
        proposal_only: true });
    expect(composeLibrary(tenantA, pair("archicad", "acme-a.drawing-source", "acme-a.metric-sink", link)))
      .toMatchObject({ valid: true, missing: [] });
  });

  it("(d) answers another tenant's firm entry with the uniform unavailable bytes", () => {
    const single = (ref: string) => ({ version: 1, host: "archicad", nodes: [{ id: "n", ref }], connections: [] });
    for (const ref of ["acme-a.mm-source", "acme-a.mm-source@1.0.0", "nobody.invented-this"]) {
      expect(JSON.stringify(composeLibrary(tenantB, single(ref)))).toBe(UNAVAILABLE);
    }
    expect(JSON.stringify(composeLibrary(tenantA, single("acme-b.heron-layout")))).toBe(UNAVAILABLE);
    expect(composeLibrary(tenantA, { ...single("acme-a.mm-source"), tenant: "b" }))
      .toMatchObject({ error: "scope_not_allowed" });
  });

  it("(e) fails a dependency on an invisible entry without naming it", () => {
    const hidden = JSON.stringify(composeLibrary(tenantA,
      { version: 1, host: "archicad", nodes: [{ id: "n", ref: "acme-a.needs-hidden" }], connections: [] }));
    expect(hidden).toBe(UNAVAILABLE);
    expect(hidden).not.toContain("heron");
    expect(composeLibrary(tenantA,
      { version: 1, host: "archicad", nodes: [{ id: "n", ref: "acme-a.needs-visible" }], connections: [] }))
      .toMatchObject({ valid: true, lock_proposal: { entries: {
        "acme-a.mm-source": { version: "1.0.0", visibility: "private" },
        "acme-a.needs-visible": { version: "1.0.0", visibility: "private" } } } });
  });

  it("(f) produces the same order and checks as sdk:compose for a pieces-only graph", () => {
    const grid = (rows: number) => ({ origin: { x: 0, y: 0 }, rows, cols: 3, dx: 1, dy: 1 });
    const library = (rows: number) => composeLibrary(tenantA, { version: 1, host: "autocad", nodes: [
      { id: "circle", ref: "leaf.pieces.draw.circle", params: { radius: 0.5 } },
      { id: "center", ref: "leaf.pieces.geom.center" },
      { id: "grid", ref: "leaf.pieces.geom.grid", params: grid(rows) },
    ], connections: [{ from: "grid.points", to: "center.points" }, { from: "center.center", to: "circle.center" }] });
    const sdk = (rows: number) => composeOperations(JSON.stringify({ version: 1, host: "autocad", units: "drawing",
      permissions: ["drawing.write"], nodes: [
        { id: "circle", op: "draw.circle", args: { radius: 0.5, center: { from: "center.center" } } },
        { id: "center", op: "geom.center", args: { points: { from: "grid.points" } } },
        { id: "grid", op: "geom.grid", args: grid(rows) },
      ] }));
    const good = sdk(2);
    if (!good.valid) throw new Error(good.error);
    expect(good.order).toEqual(["grid", "center", "circle"]);
    expect(library(2)).toMatchObject({ valid: true, order: good.order, lowered: good.order, preview: good.preview,
      required_permissions: good.required_permissions, missing: [] });
    const bad = sdk(0);
    if (bad.valid) throw new Error("rows 0 must fail");
    expect(library(0)).toMatchObject({ valid: false, path: "grid.inputs.rows", error: bad.error, check: "sdk:compose" });
  });

  it("(g) unions permissions and takes the strongest side effects and the weakest undo", () => {
    expect(composeLibrary(tenantA, { version: 1, host: "archicad", nodes: [
      { id: "read", ref: "acme-a.reader" }, { id: "write", ref: "acme-a.writer" }, { id: "file", ref: "acme-a.filer" },
    ], connections: [{ from: "read.ids", to: "write.ids" }, { from: "write.ids", to: "file.ids" }] }))
      .toMatchObject({ valid: true, order: ["read", "write", "file"],
        required_permissions: ["drawing.read", "drawing.write", "file.read"],
        side_effects: { drawing: "modify", files: "read-local", network: "none" },
        undo: { mode: "compensating", verified_on: "unit" }, missing: [] });
  });
});

describe("local relay ownership and resource limits", () => {
  const deviceB = "00000000-0000-4000-8000-0000000000b2";
  const owner = { tenantId: "T", subject: "A", deviceId: "00000000-0000-4000-8000-0000000000a1" };
  async function* lines(...values: string[]) { yield* values; }

  describe("broker with simulated timers", () => {
    let broker: LocalRelayBroker;
    beforeEach(() => {
      vi.useFakeTimers();
      broker = new LocalRelayBroker();
    });
    afterEach(() => { vi.useRealTimers(); });

    it("skips an aborted poll and prefers the newest live connection", async () => {
      const controller = new AbortController();
      const dead = broker.claim(owner, { signal: controller.signal });
      controller.abort();
      await expect(dead).rejects.toMatchObject({ code: "cancelled" });
      const older = broker.claim(owner);
      const newest = broker.claim(owner);
      broker.enqueue(owner, { sequence: 1 });
      broker.enqueue(owner, { sequence: 2 });
      expect((await newest)?.body).toEqual({ sequence: 1 });
      expect((await older)?.body).toEqual({ sequence: 2 });
    });

    it("isolates unclaimed work and consumes its token before reading the first line", async () => {
      const output = broker.enqueue(owner, { prompt: "private" })[Symbol.asyncIterator]();
      const others = [{ ...owner, subject: "B" }, { ...owner, tenantId: "T2" }];
      for (const other of others) {
        expect(await broker.claim(other, { waitMs: 0 })).toBeNull();
      }
      const claim = (await broker.claim(owner, { waitMs: 0 }))!;
      expect(claim.body).toEqual({ prompt: "private" });
      const { requestId, leaseToken } = claim;
      expect(Buffer.from(leaseToken, "base64url")).toHaveLength(32);
      const read = vi.fn();
      async function* forbidden() { read(); yield "wrong"; }
      for (const other of others) {
        await expect(broker.respond(other, requestId, leaseToken, forbidden())).rejects.toMatchObject({ code: "refused" });
      }
      await expect(broker.respond(owner, requestId, "bad", forbidden())).rejects.toMatchObject({ code: "refused" });
      const upload = broker.respond(owner, requestId, leaseToken, lines("one", "two"));
      await expect(broker.respond(owner, requestId, leaseToken, forbidden())).rejects.toMatchObject({ code: "refused" });
      expect(read).not.toHaveBeenCalled();
      expect((await output.next()).value).toBe("one");
      expect((await output.next()).value).toBe("two");
      expect((await output.next()).done).toBe(true);
      await upload;
    });

    it.each([false, true])("expires unclaimed or unanswered work (claimed=%s)", async claimed => {
      const stream = broker.enqueue(owner, {});
      const lease = claimed ? await broker.claim(owner) : null;
      vi.advanceTimersByTime(5000);
      await expect(stream[Symbol.asyncIterator]().next()).rejects.toMatchObject({ code: "local_model_unavailable" });
      if (lease) {
        await expect(broker.respond(owner, lease.requestId, lease.leaseToken, lines("late")))
          .rejects.toMatchObject({ code: "refused" });
      }
    });

    it.each(["first_token_timeout", "idle_timeout"])("terminates stalled uploads with %s", async code => {
      const stream = broker.enqueue(owner, {})[Symbol.asyncIterator]();
      const lease = (await broker.claim(owner))!;
      vi.advanceTimersByTime(1000);
      async function* stalled() {
        if (code === "idle_timeout") yield "data: first";
        await new Promise<void>(() => {});
      }
      const upload = broker.respond(owner, lease.requestId, lease.leaseToken, stalled());
      if (code === "idle_timeout") expect((await stream.next()).value).toBe("data: first");
      vi.advanceTimersByTime(code === "idle_timeout" ? 30_000 : 59_000);
      await expect(stream.next()).rejects.toMatchObject({ code });
      await expect(upload).rejects.toMatchObject({ code });
    });

    it.each(["first_token_timeout", "idle_timeout"])("forwards heartbeats without delaying %s", async code => {
      const stream = broker.enqueue(owner, {})[Symbol.asyncIterator]();
      const lease = (await broker.claim(owner))!;
      const idle = code === "idle_timeout";
      const heartbeat = [": ping\n", "\n", "event: ping\n", "id: 1\n", "retry: 1000\n", "data:  \r\n", "other\n"];
      async function* heartbeats() {
        if (idle) yield "data: first\n";
        while (true) {
          await new Promise<void>(resolve => setTimeout(resolve, 10_000));
          yield* heartbeat;
        }
      }
      const upload = broker.respond(owner, lease.requestId, lease.leaseToken, heartbeats());
      if (idle) expect((await stream.next()).value).toBe("data: first\n");
      for (let i = 0; i < (idle ? 2 : 5); i++) {
        await vi.advanceTimersByTimeAsync(10_000);
        for (const line of heartbeat) expect((await stream.next()).value).toBe(line);
      }
      vi.advanceTimersByTime(10_000);
      await expect(stream.next()).rejects.toMatchObject({ code });
      await expect(upload).rejects.toMatchObject({ code });
    });

    it("caps steady model output at 15 minutes from enqueue", async () => {
      const stream = broker.enqueue(owner, {})[Symbol.asyncIterator]();
      vi.advanceTimersByTime(1000);
      const lease = (await broker.claim(owner))!;
      async function* steady() {
        while (true) {
          yield "data: token\n";
          await new Promise<void>(resolve => setTimeout(resolve, 10_000));
        }
      }
      const upload = broker.respond(owner, lease.requestId, lease.leaseToken, steady());
      await vi.advanceTimersByTimeAsync(15 * 60_000 - 1001);
      expect((await stream.next()).value).toBe("data: token\n");
      vi.advanceTimersByTime(1);
      await expect(stream.next()).rejects.toMatchObject({ code: "total_timeout" });
      await expect(upload).rejects.toMatchObject({ code: "total_timeout" });
    });

    it("forwards [DONE] and completes without waiting for upload EOF", async () => {
      const stream = broker.enqueue(owner, {})[Symbol.asyncIterator]();
      const lease = (await broker.claim(owner))!;
      async function* complete() {
        yield "data: token\n";
        yield "data: [DONE]\r\n";
        await new Promise<void>(() => {});
      }
      await broker.respond(owner, lease.requestId, lease.leaseToken, complete());
      expect((await stream.next()).value).toBe("data: token\n");
      expect((await stream.next()).value).toBe("data: [DONE]\r\n");
      expect((await stream.next()).done).toBe(true);
    });

    it("frees a cancelled slot and invalidates the lease immediately", async () => {
      const controller = new AbortController();
      const stream = broker.enqueue(owner, {}, { signal: controller.signal });
      const lease = (await broker.claim(owner))!;
      for (let i = 0; i < 3; i++) broker.enqueue(owner, {});
      expect(() => broker.enqueue(owner, {})).toThrow("local_model_unavailable");
      controller.abort();
      broker.enqueue(owner, {});
      await expect(stream[Symbol.asyncIterator]().next()).rejects.toMatchObject({ code: "cancelled" });
      await expect(broker.respond(owner, lease.requestId, lease.leaseToken, lines("late")))
        .rejects.toMatchObject({ code: "refused" });
    });

    it("cancels both sides while the uploader is waiting for the model", async () => {
      const controller = new AbortController();
      const stream = broker.enqueue(owner, {}, { signal: controller.signal })[Symbol.asyncIterator]();
      const lease = (await broker.claim(owner))!;
      async function* stalled() {
        yield "first";
        await new Promise<void>(() => {});
      }
      const upload = broker.respond(owner, lease.requestId, lease.leaseToken, stalled());
      expect((await stream.next()).value).toBe("first");
      controller.abort();
      await expect(upload).rejects.toMatchObject({ code: "cancelled" });
      await expect(stream.next()).rejects.toMatchObject({ code: "cancelled" });
    });

    it("limits parked claimers and caps the long poll", async () => {
      const waiting = [broker.claim(owner), broker.claim(owner, { waitMs: 100_000 })];
      await expect(broker.claim(owner)).rejects.toMatchObject({ code: "refused" });
      vi.advanceTimersByTime(25_000);
      expect(await Promise.all(waiting)).toEqual([null, null]);
    });

    it("counts encoded bytes per request, line and stream", async () => {
      expect(() => broker.enqueue(owner, "é".repeat(1_000_000))).toThrow("too_large");
      const full = "a".repeat(MAX_LINE);
      for (const chunks of [lines(full + "a"), lines(...Array(32).fill(full), "x")]) {
        const stream = broker.enqueue(owner, {});
        const lease = (await broker.claim(owner))!;
        await expect(broker.respond(owner, lease.requestId, lease.leaseToken, chunks))
          .rejects.toMatchObject({ code: "too_large" });
        await expect(stream[Symbol.asyncIterator]().next()).rejects.toMatchObject({ code: "too_large" });
      }
    });

    it("binds work to one device of one user and refuses malformed device ids", async () => {
      broker.enqueue(owner, { prompt: "device A" });
      // Same user on device B, and user V presenting the same device id.
      for (const other of [{ ...owner, deviceId: deviceB }, { ...owner, subject: "V" }]) {
        expect(await broker.claim(other, { waitMs: 0 })).toBeNull();
      }
      expect((await broker.claim(owner, { waitMs: 0 }))?.body).toEqual({ prompt: "device A" });
      for (const deviceId of ["", "device-a", owner.deviceId.toUpperCase()]) {
        expect(() => broker.enqueue({ ...owner, deviceId }, {})).toThrow("refused");
      }
    });

    it("bounds firstTokenMs to 1..180000 and applies it after claim", async () => {
      for (const firstTokenMs of [0, 180_001]) {
        expect(() => broker.enqueue(owner, {}, { firstTokenMs })).toThrow("refused");
      }
      const stream = broker.enqueue(owner, {}, { firstTokenMs: 180_000 })[Symbol.asyncIterator]();
      const lease = (await broker.claim(owner))!;
      const upload = broker.respond(owner, lease.requestId, lease.leaseToken, (async function* () {
        await new Promise<void>(() => {});
      })());
      const next = stream.next();
      const failed = vi.fn();
      next.catch(failed);
      await vi.advanceTimersByTimeAsync(179_999);
      expect(failed).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      await expect(next).rejects.toMatchObject({ code: "first_token_timeout" });
      await expect(upload).rejects.toMatchObject({ code: "first_token_timeout" });
    });
  });

  it("binds an authenticated response to both query fields before reading the upload", async () => {
    const harness = createHarness({} as HarnessPorts, { auth: { enabled: false, secret: "expected" } });
    const output = localRelayBroker.enqueue(owner, {})[Symbol.asyncIterator]();
    const lease = (await localRelayBroker.claim(owner, { waitMs: 0 }))!;
    const iterator = vi.fn(async function* () { yield Buffer.from("ok\n"); });
    async function upload(query: string) {
      const req = {
        url: `/internal/local-llm/relay/requests/${lease.requestId}/response?${query}`,
        method: "POST", iterator,
        headers: { "x-harness-secret": "expected", "x-relay-lease": lease.leaseToken },
      } as unknown as IncomingMessage;
      const writeHead = vi.fn().mockReturnThis();
      const res = { writeHead, end: vi.fn(), setHeader: vi.fn() } as unknown as ServerResponse;
      await harness.handler(req, res);
      return writeHead.mock.calls[0][0];
    }
    const device = "&deviceId=" + owner.deviceId;
    expect(await upload("tenantId=T&subject=B" + device)).toBe(409);
    expect(await upload("tenantId=T2&subject=A" + device)).toBe(409);
    expect(await upload("tenantId=T&subject=A&deviceId=" + deviceB)).toBe(409);
    expect(await upload("tenantId=T&subject=A")).toBe(409);
    expect(iterator).not.toHaveBeenCalled();
    expect(await upload("tenantId=T&subject=A" + device)).toBe(204);
    expect((await output.next()).value).toBe("ok\n");
    expect((await output.next()).done).toBe(true);
  });

  it("requires the internal secret before either route reads a body even with general auth off", async () => {
    const harness = createHarness({} as HarnessPorts, { auth: { enabled: false, secret: "expected" } });
    for (const path of ["claim", "requests/abc/response"]) {
      for (const provided of [undefined, "wrong"]) {
        const read = vi.fn();
        const req = {
          url: "/internal/local-llm/relay/" + path, method: "POST",
          headers: { "x-harness-secret": provided }, on: read, iterator: read,
        } as unknown as IncomingMessage;
        const writeHead = vi.fn();
        const res = { writeHead, end: vi.fn(), setHeader: vi.fn() } as unknown as ServerResponse;
        await harness.handler(req, res);
        expect(writeHead.mock.calls[0][0]).toBe(401);
        expect(read).not.toHaveBeenCalled();
      }
    }
  });
});

describe("live-turn author back-edge never outlives the edge proxy (2026-12-16 524)", () => {
  const TENANT_ID = "1b60bef6-0000-4000-8000-000000000001";
  const CHANGE = "a8bd2e57-0000-4000-8000-000000000002";
  const AUTHORITY = { sessionId: "sess-live", turnId: "turn-live" };
  const job = (status: "running" | "queued", extra: Record<string, unknown> = {}) => Response.json({
    contract: "leaf.customization-stage-job.v1", change_set_id: CHANGE, status,
    poll_url: `/api/author/stages/${CHANGE}`, ...extra,
  }, { status: 202 });

  async function client(replies: Array<() => Response>) {
    const { HttpAppRunClient } = await import("../src/ports/impl/appRunClient.js");
    const sent: Array<Record<string, string>> = [];
    const fetchImpl = (async (_url: string, init: RequestInit) => {
      sent.push(init.headers as Record<string, string>);
      const next = replies.shift();
      if (!next) throw new Error("unexpected request");
      return next();
    }) as unknown as typeof fetch;
    return { app: new HttpAppRunClient({ baseUrl: "http://app.invalid", dispatchSecret: "s", fetchImpl }), sent };
  }

  afterEach(() => { vi.useRealTimers(); });

  it("starts with 202, polls through an edge 524, and returns the exact receipt and spend", async () => {
    vi.useFakeTimers();
    const { app, sent } = await client([
      () => job("running"),
      () => new Response("<html>524</html>", { status: 524, headers: { "content-type": "text/html" } }),
      () => job("running"),
      () => Response.json({ receipt: { change_set_id: CHANGE }, author_cost_usd: 0.12 }),
    ]);
    const done = app.authorTool(TENANT_ID, "a box tool", "build", "author:k", AUTHORITY, undefined, undefined, 0.5);
    await vi.advanceTimersByTimeAsync(10_000);
    await expect(done).resolves.toEqual({ receipt: { change_set_id: CHANGE }, author_cost_usd: 0.12 });
    expect(sent.map(h => h["x-author-async"])).toEqual(["1", "1", "1", "1"]);
    expect(sent.map(h => h["x-author-poll-change-set"])).toEqual([undefined, CHANGE, CHANGE, CHANGE]);
    expect(new Set(sent.map(h => h["idempotency-key"]))).toEqual(new Set(["author:k"]));
  });

  it("waits on this turn's running attempt instead of failing, and keeps the failure's spend", async () => {
    vi.useFakeTimers();
    const { AppRunClientError } = await import("../src/ports/impl/appRunClient.js");
    const { app, sent } = await client([
      () => Response.json({ reason_code: "customization_stage_previous_attempt", harness_not_called: true,
        author_cost_usd: 0, change_set_id: CHANGE, poll_url: `/api/author/stages/${CHANGE}` }, { status: 409 }),
      () => Response.json({ reason_code: "customization_author_job_failed", author_cost_usd: 0.07,
        error: { message: "Build failed" } }, { status: 502 }),
    ]);
    const done = app.authorTool(TENANT_ID, "a box tool", "build", "author:k", AUTHORITY, undefined, undefined, 0.5);
    const settled = done.catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(5_000);
    const error = await settled;
    expect(error).toBeInstanceOf(AppRunClientError);
    expect([(error as InstanceType<typeof AppRunClientError>).errorCode,
      (error as InstanceType<typeof AppRunClientError>).authorCostUsd]).toEqual(["customization_author_job_failed", 0.07]);
    expect(sent[1]["x-author-poll-change-set"]).toBe(CHANGE);
  });

  it("ends the wait on abort and keeps unbudgeted calls to one request", async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const { app } = await client([() => job("running")]);
    const done = app.authorTool(TENANT_ID, "a box tool", "build", "author:k", AUTHORITY, undefined, undefined, 0.5,
      controller.signal).catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(500);
    controller.abort();
    await vi.advanceTimersByTimeAsync(0);
    expect(((await done) as { status: number }).status).toBe(499);

    vi.useRealTimers();
    const unbudgeted = await client([() => job("queued")]);
    await expect(unbudgeted.app.authorTool(TENANT_ID, "a box tool", "build", "author:k", AUTHORITY))
      .resolves.toMatchObject({ status: "queued" });
    expect(unbudgeted.sent).toHaveLength(1);
    expect(unbudgeted.sent[0]["x-author-async"]).toBe("1");

    const noAuthority = await client([() => job("queued")]);
    await expect(noAuthority.app.authorTool(TENANT_ID, "a box tool", "build", "author:k"))
      .resolves.toMatchObject({ status: "queued" });
    expect(noAuthority.sent).toHaveLength(1);
    expect(noAuthority.sent[0]["x-author-async"]).toBeUndefined();
  });

  it("polls server-budgeted (free-credit) live-turn builds with budgetUsd omitted when 202 carries live_turn_async", async () => {
    vi.useFakeTimers();
    const { app, sent } = await client([
      () => job("running", { live_turn_async: true }),
      () => new Response("<html>524</html>", { status: 524, headers: { "content-type": "text/html" } }),
      () => job("running", { live_turn_async: true }),
      () => Response.json({ receipt: { change_set_id: CHANGE }, author_cost_usd: 0.09 }),
    ]);
    const done = app.authorTool(TENANT_ID, "a box tool", "build", "author:free", AUTHORITY);
    await vi.advanceTimersByTimeAsync(10_000);
    await expect(done).resolves.toEqual({ receipt: { change_set_id: CHANGE }, author_cost_usd: 0.09 });
    expect(sent.map(h => h["x-author-async"])).toEqual(["1", "1", "1", "1"]);
    expect(sent.map(h => h["x-author-poll-change-set"])).toEqual([undefined, CHANGE, CHANGE, CHANGE]);
  });

  it("routes project-bound drawing_state(what=inspect) through /internal/integrations/project-drawing-inspect", async () => {
    const { HttpAppRunClient } = await import("../src/ports/impl/appRunClient.js");
    const orgId = "11111111-1111-4111-8111-111111111111";
    const projectId = "22222222-2222-4222-8222-222222222222";
    const drawingId = "33333333-3333-4333-8333-333333333333";
    const versionId = "44444444-4444-4444-8444-444444444444";
    const calls: Array<{ url: string; body?: string }> = [];
    const fetchImpl = (async (url: string, init: RequestInit) => {
      calls.push({ url, body: typeof init.body === "string" ? init.body : undefined });
      if (url.endsWith("/internal/integrations/project-drawing-state")) {
        return Response.json({
          binding: {
            schema: "leaf.project-execution-context.v1",
            organization_id: orgId,
            project_id: projectId,
            drawing_id: drawingId,
            input_version_id: versionId,
            intake_sha256: "a".repeat(64),
          },
          revision: 1,
          graph_revision: null,
          head_version_id: versionId,
          is_head: true,
          summary: { entity_total: 17 },
        });
      }
      if (url.endsWith("/internal/integrations/project-drawing-inspect")) {
        return Response.json({ op: "layers", drawing_id: drawingId, version: 1, version_id: versionId, items: [{ name: "A-ANNO", count: 7 }] });
      }
      throw new Error(`unexpected request: ${url}`);
    }) as unknown as typeof fetch;

    const app = new HttpAppRunClient({ baseUrl: "http://app.invalid", dispatchSecret: "s", fetchImpl });
    const scoped = app.forTurn({ tenantId: orgId, sessionId: "sess-tpl", turnId: "turn-tpl" });
    const result = await scoped.inspectDrawing!(orgId, drawingId, { op: "layers", limit: 25 });
    expect(result).toMatchObject({ op: "layers", drawing_id: drawingId, version: 1, version_id: versionId });
    expect(calls.map((c) => new URL(c.url).pathname)).toEqual([
      "/internal/integrations/project-drawing-state",
      "/internal/integrations/project-drawing-inspect",
    ]);
    expect(JSON.parse(calls[1].body || "{}")).toMatchObject({
      tenant_id: orgId, session_id: "sess-tpl", turn_id: "turn-tpl", op: "layers", limit: 25,
    });
    await expect(scoped.inspectDrawing!(orgId, "99999999-9999-4999-8999-999999999999", { op: "layers" }))
      .rejects.toThrow("Project drawing mismatch.");
  });
});
