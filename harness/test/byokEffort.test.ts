import { selectionProposal as fixedSelection } from "../src/agent/archicadRecipes.js";
import { taskReference } from "../src/agent/operationReference.js";
import { GridPoints, orientedRing } from "../src/agent/geometryPreview.js";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import pieces from "../src/vendor/mushy-author/registry/pieces-registry.json" with { type: "json" };
import { describe, expect, it } from "vitest";
import { z } from "zod";
import { ProviderSpend, ceiling, rates } from "../src/ports/impl/providerSpend.js";
import { gatewayPolicy } from "../src/ports/impl/gatewayModelPolicy.js";
import { resolveGateway } from "../src/ports/impl/gatewayProvider.js";
import { directStep } from "../src/ports/impl/chatCompletionsTransport.js";

import { SpineTurnAdapter } from "../src/agent/spineTurnAdapter.js";
import { byokEffortOptions } from "../src/agent/byokEffort.js";
import { validateConverseTurnInput } from "../src/server.js";
import { studioDirectPrompt } from "../src/agent/spineSystemPrompt.js";
import { OpenAiConverseRunner } from "../src/ports/impl/openaiConverseRunner.js";
import { ConverseLoop, explicitTakeoff, namedHeightRequest, runNamedHeight, storeyEdit, pendingHeightNotice, withCatalogSearchBudget, CATALOG_SEARCH_BUDGET_SPENT } from "../src/agent/converseLoop.js";
import { SPINE_TOOL_NAMES } from "../src/ports/index.js";
import { ConverseSdkRunner } from "../src/ports/impl/converseSdkRunner.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import type { AgentGrant, ConverseRunInput, HarnessTurnEvent } from "../src/ports/index.js";

const BASE = { tenant_id: "acme", session_id: "s1", turn_id: "t1", drawing_id: "d1", text: "hi" };
const OWN_KEY = { kind: "api_key", api_key: "sk-ant-api03-test-key-value-0000" };

describe("BYOK wire allowlist", () => {
  it("keeps the direct request reservation on missing usage and enforces cumulative cost", async () => {
    const env = { LEAF_STUDIO_PROVIDER_MAX_USD: "2", LEAF_TURN_BUDGET_MAX_USD: "1" };
    for (const pin of gatewayPolicy.authors) {
      const gateway = await resolveGateway("acme", { preset: "openrouter", model: pin.id }, {
        ...env, LEAF_STANDARD_SERVICES_ENV: "staging", LEAF_STUDIO_GATEWAY: "1",
        LEAF_STUDIO_GATEWAY_AUTHOR: "1", STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: "test",
      }, true, async () => Response.json({ data: [{ id: pin.id, supported_parameters: ["tools"],
        context_length: pin.context === 200000 ? 1000000 : pin.context,
        pricing: { prompt: pin.prompt / 1e6, completion: pin.completion / 1e6,
          input_cache_write: 3.75e-6, web_search: 0.01,
          overrides: pin.id.startsWith("google/") ? [{ min_prompt_tokens: 200000, prompt: 4e-6,
            completion: 18e-6, input_cache_write: 5e-6, web_search: 0.01 }] : [] },
      }] }));
      expect(gateway.rate).toMatchObject({ window: pin.context,
        reservePrice: { prompt: pin.prompt, completion: pin.completion } });
      const ledger = new ProviderSpend({ provider: "gateway", model: pin.id }, gateway.rate, ceiling(env));
      await expect(directStep({ gateway, spend: ledger, apiKey: "test" }, "x".repeat(pin.context),
        [], [], new AbortController().signal, () => {})).rejects.toThrow("provider_context_exceeded");
      expect(ledger.reserve()).toBe(pin.output);
      expect((pin.context * pin.prompt + pin.output * pin.completion) / 1e6).toBeLessThanOrEqual(1);
    }
    const identity = { provider: "openai" as const, model: "gpt-5" };
    expect(() => ceiling({})).toThrow("Provider spend cap not configured.");
    const priced = new ProviderSpend({ provider: "gateway", model: "vendor/chat" },
      { input: 0.3, cached: 0.1, output: 1, window: 100000,
        tiers: [{ minPrompt: 200, input: 0.33, cached: 0.1, output: 1.1 }], reservePrice: { prompt: 0.33, completion: 1.1 } },
      ceiling(env, 0.0341));
    expect(priced.reserve()).toBe(1000);
    expect(priced.settle({ input_tokens: 100, output_tokens: 50, cost: 0 }).total_cost_usd).toBe(0.00008);
    priced.reserve();
    expect(priced.settle({ input_tokens: 200, output_tokens: 50 }).total_cost_usd).toBe(0.000121);
    const gateway = new ProviderSpend({ provider: "gateway", model: "gpt-5" }, rates["gpt-5"], ceiling(env));
    gateway.reserve();
    expect(gateway.settle({ input_tokens: 1000, output_tokens: 100, cost: 0.0001 }))
      .toMatchObject({ total_cost_usd: 0.00225, cost_source: "estimated" });
    gateway.reserve();
    expect(gateway.settle({ input_tokens: 10, output_tokens: 2, cost: 0,
      cost_details: { upstream_inference_cost: 0.003 } }).total_cost_usd).toBe(0.003);
    const spend = new ProviderSpend(identity, rates["gpt-5"], ceiling(env, 0.51));
    expect(spend.reserve()).toBe(1000);
    spend.settle({ input_tokens: 1000, output_tokens: 100, input_tokens_details: { cached_tokens: 200 } });
    expect(spend.summary().total_cost_usd).toBe(0.002025);
    expect(spend.reserve()).toBe(797);
    expect(() => spend.settle()).toThrow("provider_cost_unknown");
    expect(spend.summary()).toMatchObject({ usage_incomplete: true, total_cost_usd: 0.002025 });
    expect(() => spend.reserve()).toThrow("provider_cost_unknown");
    const excess = new ProviderSpend(identity, rates["gpt-5"], ceiling(env));
    excess.reserve();
    excess.settle({ input_tokens: 10, output_tokens: 2, cost: 1.01 });
    expect(excess.summary().total_cost_usd).toBe(1.01);
    expect(() => excess.check()).toThrow("provider_cost_unknown");
    expect(() => excess.reserve()).toThrow("provider_cost_unknown");
  });

  it("accepts effort and the BYOK-only model only with an api_key credential_grant", () => {
    const ok = validateConverseTurnInput({
      ...BASE, credential_grant: OWN_KEY, model: "claude-opus-5-5", effort: "xhigh",
    });
    expect(ok.ok).toBe(true);
    if (ok.ok) expect((ok.input as { effort?: string }).effort).toBe("xhigh");

    for (const effort of ["low", "medium", "high", "xhigh", "max"]) {
      expect(validateConverseTurnInput({ ...BASE, credential_grant: OWN_KEY, effort }).ok).toBe(true);
    }
    expect(validateConverseTurnInput({ ...BASE, effort: "high" }).ok).toBe(false);
    expect(validateConverseTurnInput({ ...BASE, model: "claude-opus-5-5" }).ok).toBe(false);
    expect(validateConverseTurnInput({
      ...BASE, model: "claude-opus-5-5", credential_grant: { kind: "oauth", oauth_token: "tok" },
    }).ok).toBe(false);
    for (const effort of ["ultra", "HIGH", "", 5, null, { budgetTokens: 9000 }]) {
      expect(validateConverseTurnInput({ ...BASE, credential_grant: OWN_KEY, effort }).ok).toBe(false);
    }
    expect(validateConverseTurnInput({ ...BASE, model: "claude-sonnet-5-5" }).ok).toBe(true);
  });

  it("produces adaptive thinking plus effort and never a token budget", () => {
    const options = byokEffortOptions("max");
    expect(options).toEqual({ effort: "max", thinking: { type: "adaptive" } });
    expect(JSON.stringify(options)).not.toMatch(/budget/i);
  });
});

describe("BYOK turns through the adapter and the SDK runner", () => {
  const adapterWith = (grant: AgentGrant, seen: ConverseRunInput[]) => new SpineTurnAdapter({
    oauth: { async getGrant() { return grant; } },
    appRun: new FakeAppRunClient(),
    gate: new FakeGateClient(),
    store: new FakeSessionStore(),
    runnerFor: () => ({
      async *run(input: ConverseRunInput) {
        seen.push(input);
        yield { type: "usage", usage: { cost_tokens: 9, models: ["claude-opus-5-5", "claude-haiku-5-5"] } };
        yield { type: "done", stopReason: "end_turn", sdkSessionId: "sdk-1" };
      },
    }),
  });
  const drain = async (adapter: SpineTurnAdapter, extra: Record<string, unknown>) => {
    const events: HarnessTurnEvent[] = [];
    for await (const ev of adapter.runTurn({ ...BASE, messages: [], ...extra } as never)) events.push(ev);
    return events;
  };

  it("hands effort to the runner and records effort and model on turn_usage", async () => {
    const seen: ConverseRunInput[] = [];
    const events = await drain(
      adapterWith({ kind: "api_key", apiKey: "sk-ant-own" }, seen),
      { model: "claude-opus-5-5", effort: "xhigh" },
    );
    expect((seen[0] as { effort?: string }).effort).toBe("xhigh");
    expect(seen[0]!.model).toBe("claude-opus-5-5");
    expect(events.find(e => e.type === "turn_usage")?.data).toMatchObject({
      effort: "xhigh", model: "claude-opus-5-5", provider: "anthropic",
      models: ["claude-opus-5-5", "claude-haiku-5-5"],
    });
  });

  it("refuses effort on a turn that is not on the org's own key, and leaves other turns untouched", async () => {
    const seen: ConverseRunInput[] = [];
    await expect(drain(adapterWith({ kind: "oauth", oauthToken: "leaf" }, seen), { effort: "high" }))
      .rejects.toThrow("converse_turn_effort_invalid");
    expect(seen).toEqual([]);
    await expect(drain(adapterWith({ kind: "api_key", apiKey: "k" }, seen), { effort: "ultra" }))
      .rejects.toThrow("converse_turn_effort_invalid");

    const plain = await drain(adapterWith({ kind: "oauth", oauthToken: "leaf" }, seen), {});
    expect("effort" in seen[0]!).toBe(false);
    expect(plain.find(e => e.type === "turn_usage")?.data).not.toHaveProperty("effort");
  });

  it("sends exactly effort and adaptive thinking to sdk.query, and nothing when no effort is set", async () => {
    const queries: Array<{ options: Record<string, unknown> }> = [];
    const fakeSdk = {
      tool: () => ({}),
      createSdkMcpServer: () => ({ type: "sdk", name: "spine", instance: {} }),
      query(args: { options: Record<string, unknown> }) {
        queries.push(args);
        return (async function* () {
          yield { type: "result", subtype: "success", result: "ok", num_turns: 1, usage: {}, modelUsage: {} };
        })();
      },
    };
    const run = async (effort: string | undefined) => {
      const runner = new ConverseSdkRunner({
        grant: { kind: "api_key", apiKey: "sk-ant-own" },
        sdkImport: async () => fakeSdk,
        zodImport: async () => ({ z }),
      });
      const input = {
        systemPrompt: "s", userMessage: "u", model: "claude-opus-5-5",
        tools: { list: () => [], execute: async () => ({ content: "" }) },
        canUseTool: async () => ({ behavior: "deny", message: "no" }),
        ...(effort ? { effort } : {}),
      } as unknown as ConverseRunInput;
      for await (const _ of runner.run(input)) { /* drain */ }
    };
    await run("max");
    expect(queries[0]!.options).toMatchObject({ model: "claude-opus-5-5", effort: "max", thinking: { type: "adaptive" } });
    expect(queries[0]!.options).not.toHaveProperty("maxThinkingTokens");
    await run(undefined);
    expect(queries[1]!.options).not.toHaveProperty("effort");
    expect(queries[1]!.options).not.toHaveProperty("thinking");
  });
});

it("keeps grid order and normalizes simple rings at large drawing offsets", () => {
  const grid = new GridPoints({ origin: { x: 5, y: 6, z: 2 }, rows: 2, cols: 3, dx: -2, dy: 4 });
  expect(Array.from({ length: grid.count }, (_, i) => grid.at(i))).toEqual(
    [[5, 6], [3, 6], [1, 6], [5, 10], [3, 10], [1, 10]].map(([x, y]) => ({ x, y, z: 2 })));
  const [a, b, c, d] = [[0, 0], [6, 0], [6, 4], [0, 4]].map(([x, y]) => ({ x: 1e10 + x, y: 1e10 + y }));
  const ring = (points: typeof a[]) => orientedRing({ points, closed: true });
  expect(ring([a, d, c, b, a])).toEqual({ area: 24, points: [a, b, c, d] });
  expect(ring([a, b, c, d])).toEqual({ area: 24, points: [a, b, c, d] });
  expect(ring([a, c, b, d]).error).toMatch(/intersect/);
  expect(ring([a, b, a, d]).error).toMatch(/overlap/);
  expect(ring([a, a, b, c]).error).toMatch(/zero-length/);
  expect(orientedRing({ points: [a, b, c], closed: false }).error).toMatch(/closed/);
});

it("adds a bounded static hint before the user message", () => {
  function turn(target: string, text: string) {
    return { tenantId: "t", sessionId: "s", text, contextPacket: {
      classifier_hint: { target }, inline_authoring: { studio_direct: true },
    } };
  }
  const loop = (promptBudgetChars?: number) => new ConverseLoop({
    runner: { promptBudgetChars },
  } as unknown as ConstructorParameters<typeof ConverseLoop>[0]);
  for (const [target, text, reference] of [
    ["archicad", "I need a staggered tile layout with spare pieces", "sdk:recipe:archicad:grid-takeoff"],
    ["archicad", "Measure a path with markers and stock cuts", "sdk:recipe:archicad:route-takeoff"],
    ["archicad", "In Archicad I need to cluster neighbouring objects even if a narrow gap separates them. What should I look up?", "sdk:groups:"],
    ["revit", "Which operation gives me the area inside a polygon in Revit?", "sdk:revit:geom.area"],
    ["branch", "Find a way to check for overlapping bounding boxes in AutoCAD.", "sdk:clashes:"],
  ]) {
    const input = turn(target, text + " PRIVATE_893");
    const output = loop()["buildTurnPrompt"](input, null);
    expect(output).toContain(reference);
    expect(output.split("PRIVATE_893")).toHaveLength(2);
    expect(output.endsWith("=== USER MESSAGE ===\n" + input.text)).toBe(true);
    const plain = loop(1)["buildTurnPrompt"](input, null);
    expect(plain).not.toContain(reference);
    expect(Buffer.byteLength(output) - Buffer.byteLength(plain)).toBeLessThanOrEqual(256);
    expect(output).not.toMatch(/example_args|example_query|"boxes"|"polyline"/);
    expect(output).toContain("advisory only");
    expect(output).toContain("catalog_search " + reference);
    const priorMessages = [{ role: "user" as const, text: "Retain this prior question" }];
    const withHistory = loop(plain.length + 125)["buildPromptWithinBudget"]({ ...input, priorMessages }, null, input.contextPacket, null);
    expect(withHistory).toContain(priorMessages[0].text);
    expect(withHistory).not.toContain(reference);
  }
  for (const [text, id] of [
    ["Shrink a parcel by a setback and keep holes", "geometry.inset-boundary"],
    ["Cluster nearby elements in my saved selection", "geometry.adjacent-selection"],
    ["Export quantities as a CSV file", "data.quantity-csv"],
  ] as const) {
    const input = turn("studio", text + " PRIVATE_893");
    const plain = loop(1)["buildTurnPrompt"](input, null);
    const output = loop()["buildTurnPrompt"](input, null);
    expect(output).toContain('catalog_search library:inspect:{"ref":"leaf.' + id + '@');
    expect(output.split("PRIVATE_893")).toHaveLength(2);
    expect(Buffer.byteLength(output) - Buffer.byteLength(plain)).toBeLessThanOrEqual(256);
    expect(plain).not.toContain("STUDIO LIBRARY");
    expect(loop()["buildTurnPrompt"]({...input,answerLines:["answer"]},null)).not.toContain("STUDIO LIBRARY");
  }
  for (const request of ["CSV", "export CSV and import", "import rows or export CSV", "Revit export CSV", "render trees"])
    expect(loop()["buildTurnPrompt"](turn("studio",request),null)).not.toContain("STUDIO LIBRARY");
  const base = turn("archicad", "Group adjacent elements");
  for (const input of [
    turn("archicad", "Count selected elements by type."), turn("branch", "Check adjacent boxes in Revit"),
    turn("archicad", "Group elements " + "x".repeat(256)), turn("studio", "Group elements"),
    turn("revit", "Render a landscape"), { ...base, classifierHint: { target: "branch" } },
    { ...base, contextPacket: { ...base.contextPacket, active_plugin: { name: "current" } } },
    { ...base, contextPacket: { ...base.contextPacket, inline_authoring: { studio_direct: true, plan_mode: true } } },
    { ...base, answerLines: ["Group elements"] },
  ]) expect(loop()["buildTurnPrompt"](input, null)).not.toContain("CAD REFERENCE");
});

it("finds public host references and previews", async () => {
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  async function search(query: string) {
    const result = await loop["dispatchAllowed"]("catalog_search", { query }, {
      session: { tenant_id: "fixture" }, catalogFor: async () => { throw Error("unexpected catalog lookup"); },
    } as never);
    return JSON.parse(result.content);
  }
  for (const [host, task, target] of [
    ["archicad", "group adjacent elements by gap", "sdk:groups:"],
    ["revit", "find overlapping boxes", "sdk:clashes:"],
    ["autocad", "label each panel", "draw.text"],
    ["archicad", "read current selection", "select.picked"],
    ["revit", "duplicate selected objects by a vector", "entity.move"],
    ["autocad", "array with rows and columns", "geom.grid"],
    ["revit", "calculate enclosed area", "geom.area"],
    ["autocad", "filter by layer", "select.by_layer"],
  ]) {
    const answer = await search("sdk:find:" + host + ":" + task);
    expect(answer.reference_only).toBe(true);
    expect(answer.results.length).toBeLessThanOrEqual(5);
    const top = answer.results[0];
    if (target.startsWith("sdk:")) {
      expect(top.example_query.startsWith(target)).toBe(true);
      expect(await search(top.example_query)).toMatchObject({ preview_only: true, valid: true });
    } else {
      expect(top.query).toBe("sdk:" + host + ":" + target);
      expect(await search(top.query)).toMatchObject({ reference_only: true, host, name: target });
    }
  }
  for (const host of ["autocad", "archicad", "revit"] as const) {
    for (const v of pieces.verbs.filter(v => v.hosts[host]?.status === "implemented")) {
      const answer = await search("sdk:find:" + host + ":" + v.name);
      const hint = taskReference(host, v.name);
      expect(hint).toContain("catalog_search sdk:" + host + ":" + v.name);
      expect(hint).toContain(v.summary);
      expect(Buffer.byteLength(hint)).toBeLessThanOrEqual(256);
      expect(answer.results[0].query).toBe("sdk:" + host + ":" + v.name);
    }
  }
  for (const [task, name, output] of [
    ["staggered grid with exclusions", "grid-takeoff", "area_m2"],
    ["solar panels with aisle and setbacks", "solar-field", "capacity_kw_dc"],
    ["route markers and stock", "route-takeoff", "stock_lengths"],
  ]) {
    const page = await search("sdk:find:archicad:" + task + " PRIVATE_893");
    expect(JSON.stringify(page)).not.toContain("PRIVATE_893");
    const query = "sdk:recipe:archicad:" + name;
    expect(page.results[0]).toMatchObject({ kind: "recipe", query });
    const card = await search(query);
    expect(card).toMatchObject({ reference_only: true, host: "archicad", version: name === "solar-field" ? "1.0.0" : "1.0.2" });
    expect(card.guidance[0]).toContain("Build an Archicad plugin");
    expect(card.ports.outputs.some((port: {name:string}) => port.name === output)).toBe(true);
    expect(JSON.stringify(card)).not.toMatch(/selected elements|type counts only|main_csx|sources/);
    expect(Buffer.byteLength(JSON.stringify(card))).toBeLessThan(3072);
    expect(taskReference("revit", task)).not.toContain("sdk:recipe:");
    const h=taskReference("archicad","Draw "+task);
    expect(h).toContain("only previews");
    expect(h).not.toContain("sdk:");
    expect((await search(query + ":extra")).error).toBeTruthy();
  }
  expect((await search("sdk:find:revit:render photorealistically")).results).toEqual([]);
  expect((await search("sdk:find:autocad:arc")).results).toEqual([]);
  expect((await search("sdk:find:archicad:render photorealistically")).results).toEqual([]);
  expect((await search("sdk:find:unknown:move")).error).toBeTruthy();
  expect((await search("sdk:find:archicad:" + "x".repeat(257))).error).toBeTruthy();
});

it("groups touching and nearby bounds transitively with stable IDs and bounded pages", async () => {
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  async function search(boxes: unknown[], gap = 0, offset = 0) {
    const query = "sdk:groups:" + JSON.stringify({ version: 1, units: "drawing", boxes, gap, offset });
    const result = await loop["dispatchAllowed"]("catalog_search", { query }, { session: { tenant_id: "fixture" } } as never);
    return JSON.parse(result.content);
  }
  const box = (id: string, x: number, y = 0) => ({ id, min: [x, y], max: [x + 1, y + 1] });
  const boxes = [box("Z", 0), box("B", 1), box("A", 2.25), box("D", 3.5, 1.25)];
  expect((await search(boxes)).groups).toBe(3);
  const report = await search(boxes, 0.25);
  expect(report).toMatchObject({ valid: true, preview_only: true, groups: 2, next_offset: null,
    members: [{ id: "A", group: "A", size: 3 }, { id: "B", group: "A", size: 3 },
      { id: "Z", group: "A", size: 3 }, { id: "D", group: "D", size: 1 }] });
  expect(await search([...boxes].reverse(), 0.25)).toEqual(report);
  expect((await search(boxes, 0.36)).groups).toBe(1);
  const many = Array.from({ length: 37 }, (_, i) => box("E" + i, i));
  const ids: string[] = [];
  let offset = 0;
  for (;;) {
    const page = await search(many.reverse(), 0, offset);
    expect(page.groups).toBe(1);
    expect(page.members.length).toBeLessThanOrEqual(16);
    for (const m of page.members) { expect(m.size).toBe(37); ids.push(m.id); }
    if (page.next_offset === null) break;
    expect(page.next_offset).toBeGreaterThan(offset);
    offset = page.next_offset;
  }
  expect(ids).toEqual(many.map(b => b.id).sort());
  const a = { id: "a", min: [0,0,0], max: [1,1,1] };
  const b = { id: "b", min: [0,0,2], max: [1,1,3] };
  expect((await search([a,b], 0.99)).groups).toBe(2);
  expect((await search([a,b], 1)).groups).toBe(1);
  for (const invalid of [await search([a,a]), await search([a,boxes[0]]), await search([a], -1),
    await search([a], 0, 2), await search([{ ...a, max: a.min }])]) expect(invalid.valid).toBe(false);
});

it("indexes supplied bounds through read-only search and reconciles pages with exhaustive checks", async () => {
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  async function search(boxes: unknown[], offset = 0) {
    const query = "sdk:clashes:" + JSON.stringify({ version: 1, units: "drawing", boxes, offset });
    const result = await loop["dispatchAllowed"]("catalog_search", { query }, { session: { tenant_id: "fixture" } } as never);
    return JSON.parse(result.content);
  }
  for (const dimensions of [2, 3]) {
    const boxes = Array.from({ length: 32 }, (_, i) => {
      const min = [i % 5 - 2, i % 7, i % 3].slice(0, dimensions);
      return { id: "E" + i, min, max: min.map(x => x + 2) };
    });
    const expected = boxes.flatMap((a, i) => boxes.slice(i + 1).filter(b =>
      a.min.every((lo, d) => Math.max(lo, b.min[d]) < Math.min(a.max[d], b.max[d])))
      .map(b => [a.id, b.id].sort().join("/")));
    const seen: string[] = [];
    do {
      const page = await search(boxes, seen.length);
      expect(page).toMatchObject({ valid: true, preview_only: true, total: expected.length, dimensions });
      expect(page).toEqual(await search([...boxes].reverse(), seen.length));
      expect(page.pairs.length).toBe(Math.min(16, expected.length - seen.length));
      seen.push(...page.pairs.map((pair: string[]) => pair.join("/")));
      expect(page.next_offset).toBe(seen.length < expected.length ? seen.length : null);
    } while (seen.length < expected.length);
    expect(seen.sort()).toEqual(expected.sort());
  }
  const a = { id: "A", min: [0, 0], max: [2, 2] };
  expect(await search([a, { id: "B", min: [2, 0], max: [4, 2] }])).toMatchObject({ total: 0, pairs: [] });
  for (const invalid of [a, { ...a, id: "B", max: [0, 1] }, { id: "B", min: [0,0,0], max: [2,2,2] },
    { ...a, id: "B", properties: "private" }]) {
    const result = await search([a, invalid]);
    expect(result.valid).toBe(false);
    expect(JSON.stringify(result)).not.toContain("private");
  }
});

it("checks operation proposals through read-only search before any CAD action", async () => {
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  const grid = { id: "grid", op: "geom.grid", args: { origin: { x: 0, y: 0 }, rows: 2, cols: 3, dx: 5, dy: 4 } };
  const center = { id: "center", op: "geom.center", args: { points: { from: "grid.points" } } };
  const circle = { id: "circle", op: "draw.circle", args: { center: { from: "center.center" }, radius: 1 } };
  const area = { id: "area", op: "geom.area", args: { polyline: { closed: true,
    points: [{ x: 0, y: 0 }, { x: 3, y: 0 }, { x: 0, y: 4 }] } } };
  async function plan(nodes: unknown[], permissions = ["drawing.write"], units = "drawing") {
    const query = "sdk:compose:" + JSON.stringify({ version: 1, host: "archicad", units, permissions, nodes });
    const result = await loop["dispatchAllowed"]("catalog_search", { query }, { session: { tenant_id: "fixture" } } as never);
    return JSON.parse(result.content);
  }
  const overflow = await loop["dispatchAllowed"]("catalog_search", {
    query: 'sdk:compose:{"version":1,"host":"archicad","units":"drawing","permissions":[],"nodes":' +
      JSON.stringify([grid]).replace('"dx":5', '"dx":1e500') + '}',
  }, { session: { tenant_id: "fixture" } } as never);
  expect(JSON.parse(overflow.content)).toMatchObject({ valid: false, path: "graph" });
  expect(await plan([circle, center, grid])).toMatchObject({ proposal_only: true, valid: true,
    order: ["grid", "center", "circle"], required_permissions: ["drawing.write"],
    validate_after_resolution: ["circle.center", "center.points"] });
  expect((await plan([center, grid, area], [])).preview).toEqual([
    { id: "grid", count: 6, first: { x: 0, y: 0, z: 0 }, last: { x: 10, y: 4, z: 0 } },
    { id: "center", center: { x: 5, y: 2, z: 0 } },
    { id: "area", area: 6, units: "drawing^2" },
  ]);
  const large = { ...grid, args: { ...grid.args, rows: 1000, cols: 1000 } };
  expect((await plan([large], [])).preview[0].count).toBe(1_000_000);
  async function invalidAt(path: string, ...args: Parameters<typeof plan>) {
    expect(await plan(...args)).toMatchObject({ valid: false, path });
  }
  await invalidAt("center.points", [large, center], []);
  await invalidAt("grid", [{ ...grid, args: { ...grid.args, dx: 1e308 } }], []);
  const region = { id: "region", op: "draw.region", args: { outline: { from: "grid.points" } } };
  expect(await plan([grid, region])).toMatchObject({ valid: false, path: "region", error: expect.stringContaining("perimeter") });
  const crossed = [{ x: 0, y: 0 }, { x: 4, y: 3 }, { x: 0, y: 3 }, { x: 4, y: 0 }];
  await invalidAt("region", [{ ...region, args: { outline: crossed } }]);
  await invalidAt("region.outline", [{ ...grid, args: { ...grid.args, rows: 1, cols: 2 } }, region]);
  expect(await plan([center, { ...grid, args: { ...grid.args, origin: { from: "center.center" } } }]))
    .toMatchObject({ valid: false, error: expect.stringContaining("Cycle") });
  expect(await plan([circle, center, grid], [])).toMatchObject({ valid: false, error: expect.stringContaining("drawing.write") });
  expect(await plan([area, { ...circle, args: { center: { x: 0, y: 0 }, radius: { from: "area.area" } } }]))
    .toMatchObject({ valid: false, path: "circle.radius", error: expect.stringContaining("units") });
  await invalidAt("units", [grid], [], "ft");
  await invalidAt("grid", [grid, grid]);
  await invalidAt("center.points", [center]);
  await invalidAt("grid.rows", [{ ...grid, args: { ...grid.args, rows: 0 } }]);
  await invalidAt("grid", [{ ...grid, op: "archicad.slab.create" }]);
});

it("returns versioned, host-filtered operation references without running tenant tools", async () => {
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  const source = readFileSync(new URL("../src/vendor/mushy-author/registry/pieces-registry.json", import.meta.url), "utf8");
  const digest = createHash("sha256").update(source.replace(/\r\n/g, "\n")).digest("hex");
  async function reference(query: string) {
    const result = await loop["dispatchAllowed"]("catalog_search", { query }, {
      session: { tenant_id: "fixture" },
      catalogFor: async () => { throw new Error("unexpected tenant lookup"); },
    } as never);
    return JSON.parse(result.content);
  }
  const found = await reference('library:find:{"host":"studio","goal":"group nearby elements"}');
  expect(found.results[0].ref).toBe("leaf.geometry.adjacent-selection@1.0.0");
  expect(await reference("library:inspect:"+JSON.stringify({ref:found.results[0].ref})))
    .toMatchObject({reference_only:true,ports:{outputs:expect.any(Array)}});
  expect(await reference('library:find:{"tenantId":"other","goal":"nearby"}')).toMatchObject({error:"invalid_input"});
  expect(await reference('library:inspect:{"scope":{"tenantId":"other"},"ref":"leaf.geometry.adjacent-selection"}'))
    .toMatchObject({error:"scope_not_allowed"});
  expect(await reference("library:inspect:{")).toMatchObject({error:"invalid_input"});
  expect(await reference("library:find:"+"a".repeat(8192))).toMatchObject({error:"invalid_input"});
  const plan = {version:1,host:"archicad",nodes:[{id:"pick",ref:"leaf.pieces.select.picked",params:{}}],connections:[]};
  expect(await reference("library:compose:"+JSON.stringify({...plan,permissions:[]})))
    .toMatchObject({valid:false,missing_permissions:["drawing.read"]});
  expect(await reference("library:compose:"+JSON.stringify({...plan,permissions:["drawing.read"]})))
    .toMatchObject({valid:true,proposal_only:true,order:["pick"]});
  const storeys = (lower_height: unknown, extra: string[] = []) => reference("library:compose:" + JSON.stringify({
    ...plan, host:"revit", permissions:["drawing.read","drawing.write",...extra],
    nodes:[{id:"floor",ref:"leaf.recipe.revit.footprint-storeys",params:{lower_height}}],
  }));
  expect(await storeys(3.5)).toMatchObject({valid:true,proposal_only:true});
  for (const height of [null,false,"3.5"]) {
    expect(await storeys(height)).toMatchObject({valid:false,path:"floor.inputs.lower_height"});
  }
  expect(await storeys(3.5,["unknown"])).toMatchObject({error:"invalid_input"});
  const recipe = "leaf.recipe.archicad.selection-schedule";
  const schedule = {id:"report",ref:recipe};
  const check = (more:Record<string,unknown>) => reference("library:compose:"+JSON.stringify({
    ...plan, nodes:[schedule], permissions:["drawing.read"], ...more,
  }));
  expect(await check({})).toMatchObject({valid:false,missing_permissions:["file.read","file.write"]});
  expect(await check({required_only:"true"})).toMatchObject({error:"invalid_input"});
  expect(await check({required_only:true,permissions:[]})).toMatchObject({valid:false,missing_permissions:["drawing.read"]});
  const minimal=await check({required_only:true});
  expect(minimal).toMatchObject({valid:true,proposal_only:true,required_permissions:["drawing.read"]});
  expect(Object.keys(minimal.lock_proposal.entries)).toEqual([recipe]);
  expect(await check({required_only:true,nodes:[schedule,{id:"table",ref:"leaf.ui.quantity-schedule"}]}))
    .toMatchObject({valid:false,missing_permissions:["file.read","file.write"]});
  for (const host of ["autocad", "archicad", "revit"] as const) {
    const index = await reference("sdk:" + host);
    const available = pieces.verbs.filter(v => v.hosts[host]?.status === "implemented");
    expect(index.operations).toEqual(available.map(v => v.name));
    for (const verb of available) {
      const card = await reference("sdk:" + host + ":" + verb.name);
      expect(card).toMatchObject({ reference_only: true, host, sha256: digest,
        registryVersion: pieces.registryVersion, name: verb.name, binding: verb.hosts[host],
        args: verb.args, returns: verb.returns });
      const proposal = { version: pieces.registryVersion, host, units: "drawing",
        permissions: ["drawing.read", "drawing.write"], nodes: [{ id: "example", op: verb.name, args: card.example_args }] };
      expect(await reference("sdk:compose:" + JSON.stringify(proposal))).toMatchObject({ valid: true, order: ["example"] });
      expect(card.binding.impl).toBeTruthy();
      expect(Object.keys(card.example_args)).toEqual(expect.arrayContaining(verb.args.required));
      for (const [, name] of JSON.stringify(card).matchAll(/"#\/types\/(\w+)"/g)) {
        expect(card.types[name!]).toBeDefined();
      }
    }
  }
  for (const query of ["sdk:constructor", "sdk:archicad:archicad.slab.create", "sdk:autocad:draw.arc",
    "sdk:revit:draw.line:extra", "sdk:revit:__proto__"]) {
    expect(await reference(query)).toEqual(expect.objectContaining({ reference_only: true, error: expect.any(String) }));
  }
});

it("finds catalog operations by task vocabulary while keeping exact names and tenant scope", async () => {
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  // Task vocabulary from server/catalog_tools.json, with competing single-term names.
  const entries = [
    ...Array.from({ length: 7 }, (_, i) => ({ name: "panel-" + i, description: "Panel labels" })),
    { name: "autofill-string-targets", description: "Derive string targets from the drawing's panel polylines" },
    { name: "list-drawing-entities", description: "List bounded drawing entity handles, layers and bounds for precise edits." },
  ].map(entry => ({ ...entry, capabilities: ["drawing.read"], params_schema: { type: "object" } }));
  async function search(query: string, catalog = entries) {
    const result = await loop["dispatchAllowed"]("catalog_search", { query }, {
      session: { tenant_id: "fixture" }, catalogFor: async () => catalog,
    } as never);
    return JSON.parse(result.content).matches as { name: string; params_schema?: unknown }[];
  }
  const matches = await search("Find a tool for panel polylines");
  expect(matches).toHaveLength(5);
  expect(matches[0]).toEqual(expect.objectContaining({ name: "autofill-string-targets", params_schema: { type: "object" } }));
  expect(matches.slice(1).every(m => !m.params_schema)).toBe(true);
  expect((await search("entity handles"))[0]?.name).toBe("list-drawing-entities");
  expect((await search("panel-6"))[0]?.name).toBe("panel-6");
  expect(await search("Find a tool for thermography")).toEqual([]);
  expect(await search("entity handles", entries.slice(0, 7))).toEqual([]);
  expect(await search("drawing.read")).toHaveLength(5);
  expect(await search("drawing.write", [...entries, { ...entries[0]!, name: "drawing.write" }])).toEqual([]);
});

it("routes library requests through the model tool and compacts past references without losing a denial", async () => {
  const find = 'library:find:{"host":"studio","goal":"group nearby elements"}';
  const inspect = 'library:inspect:{"ref":"leaf.geometry.adjacent-selection"}';
  const queries = [find,"denied",inspect,inspect,inspect,inspect];
  const sent:string[][] = [];
  const runner = new OpenAiConverseRunner({
    grant:{kind:"api_key",apiKey:"fixture"},apiKey:"fixture",model:"fixture",
    identity:{provider:"openai_compatible"},promptBudgetChars:3000,
    fetchImpl:async(_,init)=>{
      const body=JSON.parse(String(init?.body));
      expect(body.tools.some((t:{name:string})=>t.name==="catalog_search")).toBe(true);
      sent.push(body.input.filter((i:{type:string})=>i.type==="function_call_output").map((i:{output:string})=>i.output));
      const query=queries.shift();
      return Response.json({status:"completed",output:query ?
        [{type:"function_call",name:"catalog_search",call_id:String(sent.length),arguments:JSON.stringify({query})}] :
        [{type:"message",content:[{type:"output_text",text:"done"}]}]});
    },
  });
  const loop = new ConverseLoop({gate:new FakeGateClient(),appRun:new FakeAppRunClient(),store:new FakeSessionStore(),runner});
  const tools = loop["buildExecutor"]({tenant_id:"demo",session_id:"session"} as never,
    "turn",{} as never,async()=>{}, {studioDirect:true,planMode:false,planApproved:false,
      projectWithoutDrawing:false,selectionBuild:false});
  const input={directStudio:true,userMessage:"Group nearby elements",systemPrompt:"Use the catalog",tools,
    canUseTool:async(_:string,args:{query:string})=>args.query==="denied" ?
      {behavior:"deny",message:"denied by policy"} : {behavior:"allow",updatedInput:args}} as unknown as ConverseRunInput;
  for await(const _ of runner.run(input)) { /* drain */ }
  const ref="leaf.geometry.adjacent-selection@1.0.0";
  expect(sent[1]![0]).not.toContain("tool error:");
  expect(JSON.parse(sent[1]![0]!).results[0].ref).toBe(ref);
  const last=sent.at(-1)!;
  expect(JSON.parse(last[0]!)).toMatchObject({ranked_refs:expect.arrayContaining([ref]),reference_only:true});
  expect(last[1]).toBe("denied by policy");
  expect(JSON.parse(last.at(-1)!)).toMatchObject({ref,ports:{inputs:expect.any(Array)}});
});

it("retains current parallel catalog results and only compacts earlier successful searches", async () => {
  const outputs: string[][] = [];
  const page = (name: string) => JSON.stringify({ matches: [{ name, description: "detail".repeat(1600) }] });
  const batches = [["one", "two"], ["denied", "three"], ["one"]];
  const executed: string[] = [];
  const runner = new OpenAiConverseRunner({
    grant: { kind: "api_key", apiKey: "fixture" }, apiKey: "fixture", model: "fixture",
    identity: { provider: "openai_compatible" }, promptBudgetChars: 16000,
    fetchImpl: async (_, init) => {
      const items = JSON.parse(String(init?.body)).input as {type: string; output: string}[];
      outputs.push(items.filter(i => i.type === "function_call_output").map(i => i.output));
      const batch = batches.shift();
      return Response.json({ status: "completed", output: batch
        ? batch.map(query => ({ type: "function_call", name: "catalog_search",
            call_id: query + outputs.length, arguments: JSON.stringify({ query }) }))
        : [{ type: "message", content: [{ type: "output_text", text: "done" }] }] });
    },
  });
  const input = {
    directStudio: true, userMessage: "Find a panel", systemPrompt: "Use the catalog",
    tools: { list: () => ["catalog_search"], execute: async (_: string, { query }: {query: string}) => {
      executed.push(query);
      return { content: page(query) };
    } },
    canUseTool: async (_: string, args: {query: string}) => args.query === "denied"
      ? { behavior: "deny", message: page("denied") } : { behavior: "allow", updatedInput: args },
  } as unknown as ConverseRunInput;
  for await (const _ of runner.run(input)) { /* drain */ }
  expect(executed).toEqual(["one", "two", "three", "one"]);
  expect(outputs[1]).toEqual([page("one"), page("two")]);
  expect(outputs[2]!.slice(2)).toEqual([page("denied"), page("three")]);
  expect(outputs[3]![2]).toEqual(page("denied"));
  expect(outputs[3]![4]).toEqual(page("one"));
  for (const index of [0, 1, 3]) {
    const summary = JSON.parse(outputs[3]![index]!);
    expect(summary.ranked_names).toEqual([["one", "two", "", "three"][index]]);
    expect(summary.omitted).toContain("catalog_search");
  }
});

it("sends exactly the tools available to this Studio turn to a compatible model", async () => {
  const requests: Array<{ tools: Array<{name:string}> }> = [];
  const runner = new OpenAiConverseRunner({
    grant:{kind:"api_key",apiKey:"fixture"}, apiKey:"fixture", model:"fixture",
    identity:{provider:"openai_compatible"}, promptBudgetChars:16000,
    fetchImpl:async (_url, init)=>{
      requests.push(JSON.parse(String(init?.body)));
      return Response.json({status:"completed",output:[{type:"message",content:[{type:"output_text",text:"done"}]}]});
    },
  });
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  for (const [studioDirect,planMode,planApproved] of [
    [true,false,false],[true,true,false],[true,true,true],[false,false,false],
  ] as const) {
    const tools=loop["buildExecutor"]({tenant_id:"demo",session_id:"session"} as never,
      "turn",{} as never,async()=>{}, {studioDirect,planMode,planApproved,projectWithoutDrawing:false});
    const expected=SPINE_TOOL_NAMES.filter(name=>{
      if (name==="customize_platform") return !studioDirect;
      if (name==="propose_plan") return planMode;
      if (name==="finish_project" || name==="integration_import_original") return !planMode || planApproved;
      return true;
    });
    const input = {directStudio:studioDirect,systemPrompt:"Test",userMessage:"Build a counter",tools,
      canUseTool:async()=>({behavior:"deny",message:"no"})} as unknown as ConverseRunInput;
    for await(const _ of runner.run(input)) { /* drain */ }
    expect(requests.at(-1)?.tools.map(t=>t.name).sort()).toEqual(expected.sort());
  }
  expect(requests).toHaveLength(4);
});

it("loads the mounted build schema upfront only for direct Studio authoring", async () => {
  const options: Record<string, unknown>[] = [];
  const servers: string[][] = [];
  const sdk = {
    tool: (name: string) => ({ name }),
    createSdkMcpServer: ({ tools }: { tools: { name: string }[] }) => {
      servers.push(tools.map(tool => tool.name));
      return { type: "sdk", name: "spine", instance: {} };
    },
    query(args: { options: Record<string, unknown> }) {
      options.push(args.options);
      return (async function* () {
        yield { type: "result", subtype: "success", result: "ok", num_turns: 1, usage: {}, modelUsage: {} };
      })();
    },
  };
  const runner = new ConverseSdkRunner({
    grant: { kind: "api_key", apiKey: "test-only" },
    sdkImport: async () => sdk,
    zodImport: async () => ({ z }),
  });
  for (const [directStudio, mounted] of [[true, true], [false, true], [true, false]] as const) {
    const input = {
      directStudio,
      systemPrompt: studioDirectPrompt({ inline_authoring: { studio_direct: directStudio } }),
      userMessage: "Build a panel counter",
      tools: {
        list: () => mounted ? ["author_tool"] : [],
        execute: async () => { throw new Error("No actual tool call"); },
      },
      canUseTool: async () => ({ behavior: "deny", message: "no" }),
    } as unknown as ConverseRunInput;
    for await (const _ of runner.run(input)) { /* drain */ }
  }
  expect(servers).toEqual([["author_tool"], ["author_tool"], []]);
  expect(options).toHaveLength(3);
  const [direct, other, absent] = options;
  expect(direct!.systemPrompt).not.toEqual(other!.systemPrompt);
  const prompt = String(direct!.systemPrompt);
  expect(prompt).toContain("Import plugin");
  expect(prompt).toContain("If you see Compare saved revisions 3 and 2 in Full Studio");
  expect(prompt).toContain("Use the requested numbers in order");
  expect(prompt).toContain("Never ask for uploads, pasted code or another import");
  expect(prompt).toContain("Only describe actual differences supported by shared excerpts or tool results");
  expect(String(other!.systemPrompt)).not.toContain("Compare saved revisions");
  expect(String(absent!.systemPrompt)).toContain("Compare saved revisions");
  expect(prompt).toContain("Import to this project");
  expect(prompt).toContain("project_material_context.imported_plugin_revision");
  expect(prompt).toContain("do not infer that nothing was imported");
  expect(prompt).toContain("Project reference materials, drawing uploads and CAD sync do not import plugin source");
  expect(prompt).toContain("Draft a question with connections and source");
  expect(prompt).toContain("A compiled DLL alone cannot be edited");
  expect(String(other!.systemPrompt)).not.toContain("Import to this project");
  expect(direct!.env).toEqual({ ...(other!.env as object), ENABLE_TOOL_SEARCH: "false" });
  expect(other!.env).not.toHaveProperty("ENABLE_TOOL_SEARCH");
  expect(absent!.env).not.toHaveProperty("ENABLE_TOOL_SEARCH");
  expect(direct!.tools).toEqual([]);
  const check = direct!.canUseTool as (name: string, args: object) => Promise<unknown>;
  expect(await check("mcp__spine__author_tool", {})).toMatchObject({ behavior: "deny" });
});

it("reports linked grant kind without lease, account or secret material", async () => {
  const grant: AgentGrant = { kind: "api_key", apiKey: "private-secret" };
  const adapter = new SpineTurnAdapter({
    oauth: {
      async getGrant() { return grant; },
      async acquireGrant() { return { grant, lease_id: "private-lease", account_id: "private-account" }; },
    },
    appRun: new FakeAppRunClient(),
    gate: new FakeGateClient(),
    store: new FakeSessionStore(),
    runnerFor: () => ({
      async *run() {
        yield { type: "usage", usage: { cost_tokens: 9, input_tokens: 9 } };
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    }),
  });
  let usage;
  for await (const ev of adapter.runTurn({ ...BASE, messages: [] } as never)) {
    if (ev.type === "turn_usage") usage = ev.data;
  }
  expect(usage).toMatchObject({
    resolved_grant_source: "tenant_linked", resolved_grant_kind: "api_key", input_tokens: 9,
  });
  expect(JSON.stringify(usage)).not.toContain("private-");
});

it.each([
  ["revit", "Build a Revit plugin to report XY bounding box overlaps between selected closed footprints."],
  ["archicad", "Count selected elements by type."],
  ["archicad", "Build a read-only Archicad path tool. Markers every 70 cm. From (1,2) via (3,2) to (4,6) in metres."],
])("binds standalone %s recipes before permission and rejects invented fields", async (target,description) => {
  const checked: unknown[] = [];
  const requests: any[] = [];
  const runner = new OpenAiConverseRunner({
    grant:{kind:"api_key",apiKey:"fixture"}, apiKey:"fixture", model:"fixture",
    identity:{provider:"openai_compatible"},
    fetchImpl:async (_, init)=>{
      requests.push(JSON.parse(String(init?.body)));
      return Response.json({status:"completed",output:requests.length===1
        ? [{confirmation_id:"invented"},{target:"archicad"},{target_tool_name:"edit"},{}].map((args,i)=>({
          type:"function_call",name:"author_tool",call_id:String(i),arguments:JSON.stringify(args)}))
        : [{type:"message",content:[{type:"output_text",text:"done"}]}]});
    },
  });
  const loop = new ConverseLoop({runner} as unknown as ConstructorParameters<typeof ConverseLoop>[0]);
  const turn={tenantId:"demo",sessionId:"session",text:description,contextPacket:{
    classifier_hint:{target},inline_authoring:{studio_direct:true},
  }};
  const prompt=loop["buildTurnPrompt"](turn,null);
  expect(prompt).toContain("Call author_tool with {}");
  expect(prompt).not.toContain("author_tool.description");
  expect(prompt.split(description)).toHaveLength(2);
  const full = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  expect(full["buildTurnPrompt"](turn,null)).toContain("author_tool.description");
  expect(loop["buildTurnPrompt"]({...turn,contextPacket:{...turn.contextPacket,
    inline_authoring:{studio_direct:true,plan_mode:true}}},null)).not.toContain("Call author_tool with {}");
  for(const selectionBuild of [true,false]){
    const tools=loop["buildExecutor"]({tenant_id:"demo",session_id:"session"} as never,
      "turn",{} as never,async()=>{}, {studioDirect:true,planMode:false,planApproved:false,
        projectWithoutDrawing:false,selectionBuild,selectionRequest:description,
        revitRecipeRequest:target==="revit"?description:undefined});
    const input={directStudio:true,systemPrompt:"Test",userMessage:selectionBuild?prompt:description,tools,
      canUseTool:async(_:string,args:unknown)=>{checked.push(args);return {behavior:"deny",message:"no"};}} as unknown as ConverseRunInput;
    for await(const _ of runner.run(input)) { /* drain */ }
  }
  expect(checked).toEqual([{description,target,mode:"build"}]);
  const props=(i:number)=>requests[i].tools.find((t:{name:string})=>t.name==="author_tool").parameters.properties;
  expect(props(0)).toEqual({});
  expect(props(requests.length-1)).toHaveProperty("description");
});

it("keeps the full tool list but binds an exact Revit building request before permission", async () => {
  const description = "Build me a plugin that turns a selected footprint into two storeys of floors and exterior walls with configurable floor heights.";
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  const tools = loop["buildExecutor"]({ tenant_id: "demo", session_id: "session" } as never,
    "turn", {} as never, async () => {}, {
      studioDirect: true, planMode: false, planApproved: false, projectWithoutDrawing: false,
      selectionBuild: false, revitRecipeRequest: description,
    });
  expect(tools.list()).toContain("catalog_search");
  const checked: unknown[] = [];
  let turn = 0;
  const runner = new OpenAiConverseRunner({
    grant: { kind: "api_key", apiKey: "fixture" }, apiKey: "fixture", model: "fixture",
    identity: { provider: "openai_compatible" },
    fetchImpl: async () => Response.json({ status: "completed", output: turn++ === 0
      ? [{ target_tool_name: "footprint-building", description: "add windows", target: "revit" }, {}]
        .map((args, i) => ({ type: "function_call", name: "author_tool", call_id: String(i), arguments: JSON.stringify(args) }))
      : [{ type: "message", content: [{ type: "output_text", text: "done" }] }] }),
  });
  const input = { directStudio: true, systemPrompt: "Test", userMessage: description, tools,
    canUseTool: async (_: string, args: unknown) => {
      checked.push(args);
      return { behavior: "deny", message: "no" };
    } } as unknown as ConverseRunInput;
  for await (const _ of runner.run(input)) { /* drain */ }
  expect(checked).toEqual([{ description, target: "revit", mode: "build" }]);
});

it("runs a bound recipe once after success across parallel and later calls, independently per turn", async () => {
  const description = "Count selected elements by type.";
  const requests: any[] = [];
  const runner = new OpenAiConverseRunner({
    grant: { kind: "api_key", apiKey: "fixture" }, apiKey: "fixture", model: "fixture",
    identity: { provider: "openai_compatible" },
    fetchImpl: async (_, init) => {
      const step = requests.length % 3;
      requests.push(JSON.parse(String(init?.body)));
      const calls = step === 0 ? ["denied", "failed", "accepted", "parallel"] : ["later"];
      return Response.json({ status: "completed", output: step === 2
        ? [{ type: "message", content: [{ type: "output_text", text: "done" }] }]
        : calls.map(call_id => ({ type: "function_call", name: "author_tool", call_id, arguments: "{}" })) });
    },
  });
  const boundRecipe = { target: "archicad", description };
  const tools = { boundRecipe, list: () => ["author_tool"], execute: async () => {
    executions++;
    return executions === 1 ? { content: "failed", isError: true } : { content: "staged" };
  } };
  let executions = 0;
  for (let turn = 0; turn < 2; turn++) {
    executions = 0;
    let checks = 0;
    const input = { directStudio: true, systemPrompt: "Test", userMessage: description, tools,
      canUseTool: async (_: string, args: unknown) => ++checks === 1
        ? { behavior: "deny", message: "denied" } : { behavior: "allow", updatedInput: args },
    } as unknown as ConverseRunInput;
    for await (const _ of runner.run(input)) { /* drain */ }
    expect(executions).toBe(2);
    const results = requests.at(-1).input.filter((r: any) => r.type === "function_call_output");
    expect(results.map((r: any) => r.call_id)).toEqual(["denied", "failed", "accepted", "parallel", "later"]);
    expect(results.slice(0, 3).map((r: any) => r.output)).toEqual(["denied", "failed", "staged"]);
    for (const r of results.slice(3)) expect(r.output).toContain("No additional build");
  }
});

it("bounds oversized current catalog batches without truncating a retained schema or replaying calls", async () => {
  const schema = { type:"object", properties:{ height:{ type:"number", minimum:0.1 } } };
  const library_reference = "Reference only: leaf.ui.grid-selection@1.0.0";
  const pages = [
    {library_reference,matches:[{name:"slab",params_schema:schema,description:"first"}, {name:"wall",description:"壁".repeat(85000)}]},
    {matches:[{name:"roof",params_schema:{description:"x".repeat(90000)}}]},
    {matches:[{name:"beam",description:"b".repeat(11500),capabilities:["drawing.read"],params_schema:schema}]},
    {matches:[{name:"column",description:"c".repeat(11500)}]},
    {matches:[{name:"level",description:"d".repeat(11500)}]},
  ];
  let turn=0;
  const results: string[] = [];
  const runner = new OpenAiConverseRunner({
    grant:{kind:"api_key",apiKey:"fixture"}, apiKey:"fixture", model:"fixture",
    identity:{provider:"openai_compatible"},promptBudgetChars:16000,
    fetchImpl:async (_,init)=>{
      if (!turn++) return Response.json({status:"completed",output:pages.map((_,i)=>({
        type:"function_call",name:"catalog_search",call_id:String(i),arguments:JSON.stringify({query:String(i)})}))});
      for(const item of JSON.parse(String(init?.body)).input)
        if(item.type==="function_call_output") results.push(item.output);
      return Response.json({status:"completed",output:[{type:"message",content:[{type:"output_text",text:"done"}]}]});
    },
  });
  let calls=0;
  const input={
    directStudio:true,userMessage:"Find matching building tools",systemPrompt:"Search only",
    tools:{list:()=>["catalog_search"],execute:async (_:string,{query}:{query:string})=>{
      calls++;
      return {content:JSON.stringify(pages[Number(query)])};
    }},
    canUseTool:async (_:string,args:unknown)=>({behavior:"allow",updatedInput:args}),
  } as unknown as ConverseRunInput;
  for await (const _ of runner.run(input)) { /* drain */ }
  expect(calls).toBe(pages.length);
  expect(results).toHaveLength(pages.length);
  expect(results.reduce((n,s)=>n+Buffer.byteLength(JSON.stringify(s)),0)).toBeLessThanOrEqual(16000);
  const parsed=results.map(s=>JSON.parse(s));
  expect(parsed[0].library_reference).toBe(library_reference);
  expect(parsed[0].matches).toEqual([pages[0]!.matches[0]]);
  expect(parsed[0].ranked_names).toEqual(["slab","wall"]);
  expect(parsed[1].matches).toEqual([]);
  expect(parsed[1].omitted).toContain("Do not guess");
  expect(parsed[2].matches).toEqual([{name:"beam",capabilities:["drawing.read"],params_schema:schema}]);
  expect(parsed.map(p=>p.ranked_names[0])).toEqual(["slab","roof","beam","column","level"]);
});

it.each(["context_length_exceeded", "local", "invalid_request", "persistent", "denied"])(
  "shrinks only confirmed context rejections once after catalog reads (%s)", async kind => {
    let calls = 0;
    const bodies: string[] = [];
    const runner = new OpenAiConverseRunner({
      grant: { kind: "api_key", apiKey: "fixture" }, apiKey: "fixture", model: "fixture",
      identity: { provider: "openai_compatible" }, promptBudgetChars: 16000,
      fetchImpl: async (_, init) => {
        bodies.push(String(init?.body));
        if (bodies.length === 1) return Response.json({ status: "completed", output: [{
          type: "function_call", name: "catalog_search", call_id: "a", arguments: '{"query":"wall"}',
        }, ...(kind === "denied" ? [{ type: "function_call", name: "catalog_search", call_id: "b", arguments: JSON.stringify({ query: "deny" }) }] : [])] });
        if (bodies.length === 2 || kind === "persistent") return Response.json({ error: kind === "local"
          ? { message: "request (85547 tokens) exceeds the available context size (81920 tokens), try increasing it" }
          : { code: kind === "persistent" || kind === "denied" ? "context_length_exceeded" : kind } }, { status: 400 });
        return Response.json({ status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "done" }] }] });
      },
    });
    const input = {
      directStudio: true, userMessage: "Find walls", systemPrompt: "Search only",
      tools: { list: () => ["catalog_search"], execute: async () => {
        calls++;
        return { content: JSON.stringify({ matches: [{ name: "wall", description: "x".repeat(8000) }] }) };
      } },
      canUseTool: async (_: string, args: { query: string }) => args.query === "deny"
        ? { behavior: "deny", message: "Denied" } : { behavior: "allow", updatedInput: args },
    } as unknown as ConverseRunInput;
    const drain = async () => { for await (const _ of runner.run(input)) { /* drain */ } };
    if (kind === "persistent" || (kind === "invalid_request" || kind === "denied")) {
      await drain().catch(() => undefined);
    } else await drain();
    expect(calls).toBe(1);
    expect(bodies).toHaveLength((kind === "invalid_request" || kind === "denied") ? 2 : 3);
    if (bodies.length === 3) {
      const original = JSON.parse(bodies[1]!);
      const retry = JSON.parse(bodies[2]!);
      expect(bodies[2]!.length).toBeLessThan(bodies[1]!.length);
      const last = retry.input.at(-1);
      expect(last.call_id).toBe("a");
      expect(JSON.parse(last.output).ranked_names).toEqual(["wall"]);
      original.input.at(-1).output = last.output;
      expect(retry).toEqual(original);
    }
  });

it("keeps direct Revit height edits on the active tool with the exact requested dimension", async () => {
  const text = "Change the lower storey height to 3.8 m.";
  const hint = { target: "revit", mode: "revise", target_tool_name: "footprint-building" };
  const contextPacket = { inline_authoring: { studio_direct: true }, classifier_hint: hint };
  const turn = { sessionId: "s", tenantId: "t", text, contextPacket };
  const edit = storeyEdit(turn);
  expect(edit).toEqual({ name: hint.target_tool_name, description: text });
  expect(storeyEdit({ ...turn, text: "Set the upper floor to 4 m." })).toBeDefined();
  expect(storeyEdit({ ...turn, text: text + " Add doors." })).toBeUndefined();
  expect(storeyEdit({ ...turn, contextPacket: { ...contextPacket, classifier_hint: { target: "revit" } } })).toBeUndefined();
  expect(storeyEdit({ ...turn, contextPacket: { ...contextPacket, inline_authoring: { studio_direct: true, plan_mode: true } } })).toBeUndefined();
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  const calls: unknown[] = [];
  const tools = loop["buildExecutor"]({ tenant_id: "t", session_id: "s" } as never,
    "turn", {} as never, async (type, data) => {
      if (type === "tool_call") { calls.push(data); throw new Error("stop before gate"); }
    }, { studioDirect: true, planMode: false, planApproved: false, projectWithoutDrawing: false,
      selectionBuild: false, storeyEdit: edit });
  const args = { target: "revit", target_tool_name: hint.target_tool_name, description: text };
  for (const change of [{ target_tool_name: undefined }, { target_tool_name: "other" },
    { target: "branch" }, { mode: "one_off" }, { description: "Change the lower storey height to 4 m." }]) {
    expect(await tools.execute("author_tool", { ...args, ...change })).toMatchObject({ isError: true });
  }
  expect(calls).toHaveLength(0);
  await expect(tools.execute("author_tool", args)).rejects.toThrow("stop before gate");
  expect(calls).toHaveLength(1);
});

it("reports a queued storey edit without claiming a finished or launchable revision", () => {
  const edit = { name: "footprint-building", description: "Change the lower storey height to 3.8 m." };
  const job = { target: "revit" as const, toolName: edit.name, changeSetId: "queued-id" };
  const notice = pendingHeightNotice(edit, job);
  expect(notice).toContain("queued a request to set the lower storey height to 3.8 m in footprint-building");
  expect(notice).not.toMatch(/revised|launch|success|finished/i);
  expect(pendingHeightNotice({ ...edit, description: "Set upper floor to 4 m" }, job)).toContain("upper storey height to 4 m");
  expect(pendingHeightNotice(edit, null)).toBeUndefined();
  expect(pendingHeightNotice(undefined, job)).toBeUndefined();
  expect(pendingHeightNotice(edit, { ...job, target: "branch" })).toBeUndefined();
  expect(pendingHeightNotice(edit, { ...job, toolName: "different" })).toBeUndefined();
});

it("carries the original Revit height through permission once, only for an explicit matching named call", async () => {
  const description = "Change the lower storey height to 3.8 m.";
  const named = { target: "revit", target_tool_name: "footprint-building" };
  const edit = storeyEdit({ sessionId: "s", tenantId: "t", text: description, contextPacket: {
    inline_authoring: { studio_direct: true }, classifier_hint: { ...named, mode: "revise" },
  } });
  const loop = new ConverseLoop({} as ConstructorParameters<typeof ConverseLoop>[0]);
  const executor = loop["buildExecutor"]({ tenant_id: "t", session_id: "s" } as never,
    "turn", {} as never, async () => {}, { studioDirect: true, planMode: false, planApproved: false,
      projectWithoutDrawing: false, selectionBuild: false, storeyEdit: edit });
  const requests: any[] = [];
  const calls = [{}, { target: "revit" }, { ...named, target: "branch" }, { ...named, target_tool_name: "other" },
    { ...named, confirmation_id: "invented" }, { ...named, description: "Set the upper floor to 4 m." }, named, named, named];
  const runner = new OpenAiConverseRunner({
    grant: { kind: "api_key", apiKey: "fixture" }, apiKey: "fixture", model: "fixture",
    identity: { provider: "openai_compatible" },
    fetchImpl: async (_, init) => {
      requests.push(JSON.parse(String(init?.body)));
      return Response.json({ status: "completed", output: requests.length === 1
        ? calls.map((args, i) => ({ type: "function_call", name: "author_tool", call_id: String(i), arguments: JSON.stringify(args) }))
        : [{ type: "message", content: [{ type: "output_text", text: "done" }] }] });
    },
  });
  const checked: unknown[] = [], ran: unknown[] = [];
  const input = { directStudio: true, systemPrompt: "Test", userMessage: description,
    tools: { ...executor, execute: async (_: string, args: unknown) => { ran.push(args); return { content: "queued" }; } },
    canUseTool: async (_: string, args: unknown) => {
      checked.push(args);
      return checked.length === 1 ? { behavior: "deny", message: "denied" } : { behavior: "allow", updatedInput: args };
    } } as unknown as ConverseRunInput;
  for await (const _ of runner.run(input)) { /* drain */ }
  const shape = requests[0].tools.find((t: { name: string }) => t.name === "author_tool").parameters;
  expect(Object.keys(shape.properties).sort()).toEqual(["target", "target_tool_name"]);
  const exact = { ...named, mode: "build", description };
  expect(checked).toEqual([exact, exact]);
  expect(ran).toEqual([exact]);
});

it("requires a named Revit edit and routes it once through permission and the executor", async () => {
  const hint = { target: "revit", mode: "revise", target_tool_name: "footprint-building" };
  const description = "Change the lower storey height to 3.8 m.";
  const text = "For Revit plugin footprint-building, " + description;
  const turn = { sessionId: "s", tenantId: "t", text,
    contextPacket: { inline_authoring: { studio_direct: true }, classifier_hint: hint } };
  const command = namedHeightRequest(turn)!;
  expect(namedHeightRequest({ ...turn, text: text.replace("For ", "For  \t") })).toEqual(command);
  expect(namedHeightRequest({ ...turn, text: text.replace("For ", "For\\s") })).toBeUndefined();
  expect(command.edit).toEqual({ name: hint.target_tool_name, description });
  for (const other of [description, text + " Add doors.", text.replace("Revit", "Archicad")])
    expect(namedHeightRequest({ ...turn, text: other })).toBeUndefined();
  expect(namedHeightRequest({ ...turn, contextPacket: { ...turn.contextPacket,
    inline_authoring: { studio_direct: true, plan_mode: true } } })).toBeUndefined();
  const calls: unknown[] = [], checks: unknown[] = [];
  async function run(request: typeof command, allow: boolean) {
    const events = [];
    for await (const ev of runNamedHeight(request, {
      canUseTool: async (name, args) => {
        checks.push([name, args]);
        return allow ? { behavior: "allow", updatedInput: args } : { behavior: "deny", message: "no" };
      },
      tools: { list: () => ["author_tool"], execute: async (name, args) => {
        calls.push([name, args]); return { content: "queued" };
      } },
    }, null, () => "pending")) events.push(ev);
    return events;
  }
  for (const wrong of [text.replace("footprint-building", "another"), text.replace("3.8", "1.2")]) {
    expect((await run(namedHeightRequest({ ...turn, text: wrong })!, true))[0].type).toBe("text_delta");
  }
  expect(checks).toHaveLength(0);
  expect((await run(command, false))[0].type).toBe("text_delta");
  expect(calls).toHaveLength(0);
  expect((await run(command, true)).map(e => e.type)).toEqual(["usage", "done"]);
  const args = { target: "revit", target_tool_name: hint.target_tool_name, mode: "build", description };
  expect(checks).toEqual([["mcp__spine__author_tool", args], ["mcp__spine__author_tool", args]]);
  expect(calls).toEqual([["author_tool", args]]);
});

it("limits direct takeoffs to complete standalone Archicad requests",()=>{
  const text="Make an Archicad route tool. From (1,2) to (3,5) in metres. Markers every 75 cm.";
  const hint={target:"archicad"};
  const packet={inline_authoring:{studio_direct:true},classifier_hint:hint};
  const turn={sessionId:"s",tenantId:"t",text,contextPacket:packet};
  const solar="Build an Archicad plugin to preview a solar panel layout on a 20 m by 12 m site with 1 m setbacks, 1 m by 2 m panels rated at 450 W, 50 mm column gaps and 500 mm row gaps, and a 2 m wide full-depth aisle starting at X=9 m.";
  expect(taskReference("archicad","solar panel layout")).toContain("sdk:recipe:archicad:solar-field");
  for (const invalid of [solar+" Draw them.",solar.replace("450 W","450"),solar.replace("X=9 m","X=19 m"),"Do not "+solar])
    expect(explicitTakeoff({...turn,text:invalid})).toBeUndefined();
  expect(explicitTakeoff(turn)).toEqual({description:text});
  for(const change of [
    {text:"Check selected elements for possible clashes using 3D bounding boxes."},
    {text:"Group selected glass panels by mark and actual size."},
    {text:"Build an Archicad tool to compare selected sleeves and risers and preview review clouds."},
    {text:"Create an Archicad tool to count selected elements by type?"},
    {text:"Do not build an Archicad tool to count selected elements by type."},
    {text:"Build an Archicad plugin to group selected glass panels by mark and actual size. Delete duplicates."},
    {text:"Quantity schedule of selected elements by type."},
    {text:"Create a quantity schedule of selected elements by type?"},
    {text:"Create a quantity schedule of selected elements by type. Include owner names."},
    {text:"Do not create a quantity schedule of selected elements by type."},
    {text:"Create a quantity schedule of selected elements by type.",images:[{}]},
    {text:text+" Draw the route."}, {text:text.replace("75 cm","75")}, {text:"Count selected elements by type."},
    {images:[{}]}, {answers:{}}, {confirm:{}}, {standardServicesContext:{}}, {instantAssignment:{}},
    {projectExecution:"canonical-read"}, {classifierHint:{...hint,mode:"revise"}},
    {classifierHint:{...hint,target_tool_name:"old"}}, {contextPacket:{...packet,active_plugin:{name:"old"}}},
    {contextPacket:{...packet,classifier_hint:{...hint,mode:"revise"}}},
    {contextPacket:{...packet,classifier_hint:{target:"revit"}}},
    {contextPacket:{...packet,inline_authoring:{studio_direct:true,plan_mode:true}}},
    {contextPacket:{...packet,inline_authoring:{studio_direct:false}}},
  ]) expect(explicitTakeoff({...turn,...change} as never)).toBeUndefined();
});

it.each([
  "Build an editable Archicad solar preview. Fixed even-odd inset rings in mm [[[1000,1000],[19000,1000],[19000,11000],[1000,11000]],[[4000,3000],[4000,7000],[9000,7000],[9000,3000]]]. Panel width, depth, column gap, row gap in mm, watts and counterclockwise millidegrees [1000,2000,50,500,450,37000]. Fit whole panels from the rotated lower left. Read only.",
  "Build an Archicad plugin to preview a solar panel layout on a 20 m by 12 m site with 1 m setbacks, 1 m by 2 m panels rated at 450 W, 50 mm column gaps and 500 mm row gaps, and a 2 m wide full-depth aisle starting at X=9 m.",
  "Build an editable Archicad solar panel layout tool using Studio R06 v1. Metres, origin at lower left. Site 8 by 6, all edge setbacks 1. Panel footprint 1 by 2, clear gaps X 0 and Y 0, 425 W DC each. Start at the inset lower left. Fill rows in increasing Y, then columns in increasing X. Keep full panels inside the inset. Skip positive-area overlap with any [left,bottom,right,top] exclusion [[2,0,3,6],[2,1,4,3],[3.1,1.1,3.2,1.2]]. Allow edge contact. Check 9 panels, 3 skipped, 3.825 kW DC. Preview only. Do not change the drawing.",
  "Create a read-only Archicad plugin to count selected elements by type.",
  "Build an Archicad tool to check selected elements for possible clashes using 3D bounding boxes.",
  "Make me an Archicad plugin to group selected glass panels by mark and actual size.",
  "Create a quantity schedule of selected elements by type.",
  "Build a read-only Archicad validated quantity schedule for the current selection by element type.",
  "Make an Archicad route tool. From (1,2) to (3,5) in metres. Markers every 75 cm.",
  "Build an Archicad plugin to preview a 5 m by 4 m grid with 1 m by 1 m tiles, 0 mm margins, 20 mm gaps.",
])("routes a complete takeoff through the actual turn gate without model-generated arguments: %s", async text => {
  for (const decision of ["allow", "deny", "awaiting_approval"]) {
    const events: Array<[string, Record<string, unknown>]> = [];
    const gated: unknown[] = [], submitted: unknown[] = [];
    let model = false;
    const loop = new ConverseLoop({
      store: { updateSession: async () => {}, appendUsage: async () => {}, endTurn: async () => {},
        putConfirmation: async () => {},
        appendEvent: async (_s: string, _t: string, type: string, data: Record<string, unknown>) => {
          events.push([type, data]); return { seq: events.length };
        } },
      gate: { check: async (...args: unknown[]) => {
        gated.push(args); return { decision, confirmation_id: "confirm" };
      } },
      runner: { run() { model = true; throw Error("unexpected model"); } },
      appRun: { authorTool: async (...args: unknown[]) => {
        submitted.push(args);
        return { contract: "leaf.customization-stage-job.v1", change_set_id: "job", status: "queued",
          target: "archicad", target_tool_name: "takeoff" };
      } },
    } as unknown as ConstructorParameters<typeof ConverseLoop>[0]);
    await loop["runTurn"]({ session_id: "s", tenant_id: "t" } as never, "turn", {
      sessionId: "s", tenantId: "t", text,
      contextPacket: { inline_authoring: { studio_direct: true },
        classifier_hint: { target: "archicad", mode: "build" } },
    }, "prompt", null);
    expect(model).toBe(false);
    expect(gated).toHaveLength(1);
    expect(JSON.stringify(gated)).toContain(text);
    if(decision==="allow") expect(JSON.stringify(submitted)).toContain(text);
    expect(submitted).toHaveLength(decision === "allow" ? 1 : 0);
    expect(events.at(-1)).toEqual(["turn_complete", { stop_reason: decision === "awaiting_approval" ? "awaiting_approval" : "end_turn" }]);
    expect(events.filter(([type]) => type === "text_delta").map(([, d]) => d.text).join(" ")).toContain(
      decision === "allow" ? "Studio is building and checking this Archicad tool" : decision === "deny" ? "not allowed" : "before approving");
  }
});

it("sends a named edit through the actual turn gate without a conversation call", async () => {
  for (const decision of ["allow", "deny", "awaiting_approval"]) {
    const events: Array<[string, Record<string, unknown>]> = [];
    const gated: unknown[] = [], submitted: unknown[] = [];
    let model = false;
    const loop = new ConverseLoop({
      store: { updateSession: async () => {}, appendUsage: async () => {}, endTurn: async () => {},
        putConfirmation: async () => {},
        appendEvent: async (_s: string, _t: string, type: string, data: Record<string, unknown>) => {
          events.push([type, data]); return { seq: events.length };
        } },
      gate: { check: async (...args: unknown[]) => {
        gated.push(args); return { decision, confirmation_id: "confirm" };
      } },
      runner: { run() { model = true; throw Error("unexpected model"); } },
      appRun: { authorTool: async (...args: unknown[]) => {
        submitted.push(args);
        return { contract: "leaf.customization-stage-job.v1", change_set_id: "job", status: "queued",
          target: "revit", target_tool_name: "footprint-building" };
      } },
    } as unknown as ConstructorParameters<typeof ConverseLoop>[0]);
    await loop["runTurn"]({ session_id: "s", tenant_id: "t" } as never, "turn", {
      sessionId: "s", tenantId: "t", text: "In Revit plugin footprint-building, set upper floor to 4 m.",
      contextPacket: { inline_authoring: { studio_direct: true },
        classifier_hint: { target: "revit", mode: "revise", target_tool_name: "footprint-building" } },
    }, "prompt", null);
    expect(model).toBe(false);
    expect(gated).toHaveLength(1);
    expect(submitted).toHaveLength(decision === "allow" ? 1 : 0);
    expect(events.at(-1)).toEqual(["turn_complete", { stop_reason: decision === "awaiting_approval" ? "awaiting_approval" : "end_turn" }]);
    expect(events.filter(([type]) => type === "text_delta").map(([, d]) => d.text).join(" ")).toContain(
      decision === "allow" ? "queued a request" : decision === "deny" ? "not allowed" : "before approving");
  }
});

it("bounds accumulated ranked names while preserving the latest catalog result and call IDs", async () => {
  const page = JSON.stringify({ matches: Array.from({length: 10}, (_, i) => ({
    name: String(i) + "group".repeat(32), description: "details".repeat(50),
  })) });
  let turns = 0, calls = 0;
  const history: {output:string; call_id:string}[][] = [];
  const runner = new OpenAiConverseRunner({
    grant: { kind: "api_key", apiKey: "fixture" }, apiKey: "fixture", model: "fixture",
    identity: { provider: "openai_compatible" }, promptBudgetChars: 16000,
    fetchImpl: async (_, init) => {
      const items = JSON.parse(String(init?.body)).input as {type:string; output:string; call_id:string}[];
      const outputs = items.filter(i => i.type === "function_call_output");
      history.push(outputs);
      if (turns === 12) {
        return Response.json({status:"completed",output:[{type:"message",content:[{type:"output_text",text:"done"}]}]});
      }
      return Response.json({status:"completed",output:[{type:"function_call",name:"catalog_search",
        call_id:String(turns++),arguments:JSON.stringify({query:"group"+turns})}]});
    },
  });
  for await (const _ of runner.run({
    directStudio:true,userMessage:"Find groups",systemPrompt:"Search",
    tools:{list:()=>["catalog_search"],execute:async () => { calls++; return {content:page}; }},
    canUseTool:async (_:string,args:unknown)=>({behavior:"allow",updatedInput:args}),
  } as unknown as ConverseRunInput)) { /* drain */ }
  expect(calls).toBe(12);
  expect(history).toHaveLength(13);
  history.forEach((outputs,index) => {
      expect(outputs.map(o => o.call_id)).toEqual(Array.from({length: index}, (_,i) => String(i)));
      if (index) expect(outputs.at(-1)?.output).toEqual(page);
      expect(outputs.reduce((n,o) => n + Buffer.byteLength(JSON.stringify(o.output)), 0)).toBeLessThanOrEqual(16000);
  });
  expect(JSON.parse(history[12]![0]!.output).omitted).toContain("catalog_search");
});


it("keeps explicit read-only selection builds identical to their fixed packages",()=>{
  for(const body of ["count selected elements by type.","check selected elements for possible clashes using 3D bounding boxes.",
    "group selected glass panels by mark and actual size."]){
    const proposal=fixedSelection("Build an Archicad tool to "+body);
    expect(proposal?.capabilities).toEqual(["drawing.read"]);
    expect(proposal).toEqual(fixedSelection(body));
  }
});

import { stagedPins } from "../src/agent/library/stagedPins.js";
import { prepareBranchPackage } from "../src/vendor/mushy-author/registry/branchPackageSchema.js";
import { branchPackageDigest } from "../src/vendor/mushy-author/agent/tools/submitBranchToolProposal.js";

it.each([
  ["Count selected elements by type.","selection-count"],
  ["Create a quantity schedule of selected elements by type.","selection-schedule"],
  ["Check selected elements for possible clashes using 3D bounding boxes.","clash-report"],
  ["Group selected glass panels by mark and actual size.","glass-schedule"],
])("pins only the exact public package for %s",(description,suffix)=>{
  const {manifest,files}=prepareBranchPackage(fixedSelection(description,"custom-name"),"private-session",new Date(0),"archicad");
  const digest=branchPackageDigest(files);
  const trailers=stagedPins("customer",{manifest,contents:files,package_digest:digest});
  expect(trailers).toContain("Studio-Package-SHA256: "+digest);
  expect(trailers).not.toMatch(/private-session|custom-name|customer/);
  const {entries}=JSON.parse(trailers.split("Studio-Library-Lock: ")[1]!);
  const id="leaf.recipe.archicad."+suffix;
  expect(Object.keys(entries)).toEqual([id]);
  expect(entries[id]).toEqual({version:expect.stringMatching(/^\d+\.\d+\.\d+$/),digest:expect.stringMatching(/^sha256:[a-f0-9]{64}$/),visibility:"public"});
  expect(branchPackageDigest(files)).toBe(digest);
  expect(stagedPins("customer",{manifest,contents:files,package_digest:"0".repeat(64)})).toBe("");
  for(const contents of [{...files,"main.csx":files["main.csx"]+"\n"},{...files,"tool.json":files["tool.json"]+" "},{...files,"lib/extra.csx":"// custom"}]){
    expect(stagedPins("customer",{manifest,contents,package_digest:branchPackageDigest(contents)})).toBe("");
  }
});

it("caps catalog searches at three per turn and serves repeats from the turn cache", async () => {
  const ran: string[] = [];
  const execute = withCatalogSearchBudget(async (_tool, args) => {
    ran.push(String(args.query));
    return { content: "hits:" + String(args.query) };
  }, async () => {});
  for (const query of ["sdk:autocad", "check Studio library references", "  CHECK studio  library references ", "circle radius"]) {
    await execute("mcp__spine__catalog_search", { query });
  }
  expect((await execute("catalog_search", { query: "sdk:autocad" })).content).toBe("hits:sdk:autocad");
  expect(await execute("catalog_search", { query: "sdk:autocad:draw.circle" })).toEqual({ content: CATALOG_SEARCH_BUDGET_SPENT });
  expect(ran).toEqual(["sdk:autocad", "check Studio library references", "circle radius"]);
});

import { revitTargetPrompt } from "../src/vendor/mushy-author/agent/revitTargetPrompt.js";
import { operationReference } from "../src/agent/operationReference.js";
import { composeOperations } from "../src/agent/composeOperations.js";
import { revitSessionContext } from "../src/agent/converseLoop.js";

describe("Giga Gap 3 (Revit session scope) and Gap 4 (Electrical API prompt & registry)", () => {
  it("documents Leaf.Revit.Electrical in revitTargetPrompt and exposes Revit electrical verbs", () => {
    const prompt = revitTargetPrompt();
    for (const symbol of [
      "Leaf.Revit.Electrical",
      "Electrical.RollUp",
      "Electrical.CheckSingleFailure",
      "Electrical.FaultCurrentKa",
      "Electrical.KvaToAmps3Ph",
      "Electrical.KwToAmps3Ph",
    ]) {
      expect(prompt).toContain(symbol);
    }
    for (const verb of [
      "electrical.roll_up",
      "electrical.check_single_failure",
      "electrical.fault_current_ka",
      "electrical.kva_to_amps",
      "electrical.kw_to_amps",
    ]) {
      const ref = operationReference("sdk:revit:" + verb) as Record<string, unknown>;
      expect(ref.name).toBe(verb);
      expect(ref.host).toBe("revit");
      expect((ref.binding as Record<string, unknown>).status).toBe("implemented");
    }
  });

  it("defaults sdk:find and sdk:compose to revit when active host is revit and surfaces Revit scope in drawing_state", async () => {
    const found = operationReference("sdk:find:fault current", "revit") as Record<string, unknown>;
    expect(found.host).toBe("revit");
    expect(JSON.stringify(found.results)).toContain("sdk:revit:electrical.fault_current_ka");

    const composed = composeOperations(JSON.stringify({
      version: 1,
      units: "drawing",
      permissions: [],
      nodes: [{
        id: "fc",
        op: "electrical.fault_current_ka",
        args: { kva: 3600, secondary_volts: 415, impedance_pct: 5.75 },
      }],
    }), "revit") as Record<string, unknown>;
    expect(composed.valid).toBe(true);
    expect(composed.host).toBe("revit");
    expect(composed.required_permissions).toEqual([]);

    const store = new FakeSessionStore();
    const gate = new FakeGateClient();
    const appRun = new FakeAppRunClient();
    let drawingStateCalled = false;
    appRun.getDrawingState = async () => { drawingStateCalled = true; return { drawing: "rooftop_demo" }; };
    const loop = new ConverseLoop({ store, gate, appRun, runner: {} as never });
    const revitContext = revitSessionContext({
      target: "revit",
      revit_context: {
        target: "revit",
        model_digest: { model_id: "giga-dc-01", equipment_count: 14 },
        spec_table: { columns: ["SpecId", "kVA"], rows: [["XFMR-3600", 3600]] },
        spec_mapper_state: { mapped: 12, unmapped: 2 },
      },
    });
    const tools = loop["buildExecutor"](
      { tenant_id: "tenant-revit", session_id: "sess-revit", drawing_id: "revit:giga-dc-01" } as never,
      "turn-1", {} as never, async () => {},
      { planMode: false, planApproved: false, projectWithoutDrawing: false, revitContext },
    );
    const ds = await tools.execute("drawing_state", {});
    const cs = await tools.execute("catalog_search", { query: "sdk:find:fault current" });
    expect(drawingStateCalled).toBe(false);
    const parsedState = JSON.parse(ds.content);
    expect(parsedState.target).toBe("revit");
    expect(parsedState.model_digest.model_id).toBe("giga-dc-01");
    expect(parsedState.spec_table.rows[0][0]).toBe("XFMR-3600");
    expect(parsedState.spec_mapper_state.unmapped).toBe(2);
    const parsedSearch = JSON.parse(cs.content);
    expect(parsedSearch.host).toBe("revit");
    expect(JSON.stringify(parsedSearch.results)).toContain("sdk:revit:electrical.fault_current_ka");
  });
});
