import { afterEach, expect, it, vi } from "vitest";
import { BuildPlan } from "../src/agent/buildPlan.js";
import { validateBranchPackage } from "../src/vendor/mushy-author/registry/branchPackageSchema.js";
import { validateToolPackage } from "../src/vendor/mushy-author/registry/toolPackageSchema.js";
import { studioAuthorPrompt } from "../src/vendor/mushy-author/agent/systemPrompt.js";
import { branchTargetPrompt } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import { CustomizationCoordinationClient } from "../src/ports/impl/customizationCoordinationClient.js";

const base = {
  name: "erp-lookup", version: "1.0.0", description: "Look up a record",
  params: { type: "object", properties: {} }, returns: {},
  provenance: { author: "agent", session: "test", created: "2026-12-11T00:00:00Z", modified: "2026-12-11T00:00:00Z" },
};
function branch(capabilities: string[], api: unknown = 3, target: "branch" | "archicad" | "revit" = "branch") {
  const hosts = target === "archicad" ? { archicad_min: 28 } : target === "revit" ? { revit_min: 2025 }
    : { min_release: 2025, min_host_api: api };
  const manifest = { ...base, capabilities, hosts, entry: "main.csx", timeout_ms: 500,
    idempotent: true, review: { status: "unreviewed" } };
  return validateBranchPackage(manifest, { "tool.json": JSON.stringify(manifest), "main.csx": "return 1;" }, base.name, target);
}
function plan(capabilities: string[], target = "studio") {
  return BuildPlan.safeParse({ schema: "leaf.build-plan.v1", target, change_kind: "create", tool_name: base.name,
    title: "Lookup", summary: "Lookup", behavior: ["Read"], inputs: [], output: "Spec", capabilities,
    undo: "", assumptions: [], acceptance: [], answers: {} }).success;
}

const cap = "integration.call:erp";
const six = Array.from({ length: 6 }, (_, i) => "integration.call:s" + i);
it("limits integration scope in plans and both package formats", () => {
  const studio = (capabilities: string[], kind = "script") =>
    validateToolPackage({ ...base, kind, engine_op: "lookup", source_ref: "test", capabilities });
  for (const caps of [[cap], ["drawing.read", "drawing.write", ...six], ["integration.call:" + "a".repeat(44)]]) {
    expect(plan(caps)).toBe(true);
    expect(studio(caps)).toEqual([]);
    expect(branch(caps)).toEqual([]);
  }
  for (const caps of [[...six, cap], [cap, cap], ...["", "a--b", "A", "a_b", "a-", "a\n", "*", "a".repeat(45)]
    .map(s => ["integration.call:" + s])]) {
    expect(plan(caps)).toBe(false);
    expect(studio(caps).length).toBeGreaterThan(0);
    expect(branch(caps).some(e => e.rule === "V8")).toBe(true);
  }
  expect(studio([cap], "view").length).toBeGreaterThan(0);
  expect(branch(["drawing.read"], 2)).toEqual([]);
  for (const api of [2, true, "3", 3.5, null]) expect(branch([cap], api).some(e => e.rule === "V10")).toBe(true);
  for (const target of ["archicad", "revit"] as const) {
    expect(plan([cap], target)).toBe(false);
    expect(branch([cap], 3, target).some(e => e.rule === "V8")).toBe(true);
  }
});

const tenant = "10000000-0000-4000-8000-000000000000";
const change = "20000000-0000-4000-8000-000000000000";
const client = new CustomizationCoordinationClient({ baseUrl: "https://app.invalid", dispatchSecret: "dispatch-canary" });
const tool = { tool_id: "get-module-spec", effect: "read", description: "Lookup",
  input_schema: { type: "object", properties: { sku: { type: "string" } } } };
const response = (extra: object) => ({ integrations: [{ slug: "erp", tools: [{ ...tool, ...extra }] }] });
afterEach(() => { vi.unstubAllGlobals(); });

it("passes only the change-bound definitions to both prompts", async () => {
  const fetch = vi.fn(async () => Response.json(response({})));
  vi.stubGlobal("fetch", fetch);
  const data = await client.integrationDefinitions(tenant, change);
  expect(fetch).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({
    body: JSON.stringify({ change_set_id: change }), redirect: "error",
    headers: expect.objectContaining({ "x-tenant-id": tenant }),
  }));
  for (const prompt of [studioAuthorPrompt(data), branchTargetPrompt(undefined, data)]) {
    expect(prompt).toContain("get-module-spec");
    expect(prompt).not.toMatch(/dispatch-canary|app\.invalid/);
  }
});

it("refuses unsafe definitions even from an injected coordination port", () => {
  for (const extra of [{ url: "https://bad.invalid" }, { description: "Authorization: Bearer canary" },
    { input_schema: { type: "object", properties: { nested: { type: "object",
      properties: { apiKey: { type: "string" } } } } } },
    { input_schema: { type: "object", properties: Object.fromEntries(Array.from({ length: 32 }, (_, i) =>
      ["field" + i + "a".repeat(30), { type: "array", items: { type: "string" } }])) } },
    { effect: "unknown" }, { tool_id: "catalog" }]) {
    const data = response(extra);
    expect(studioAuthorPrompt(data)).not.toContain('"slug":"erp"');
    expect(branchTargetPrompt(undefined, data)).not.toContain('"slug":"erp"');
  }
});

it("fails soft on timeout, redirects, malformed or oversized bodies and absent configuration", async () => {
  const fetch = vi.fn().mockRejectedValueOnce(new DOMException("canary", "TimeoutError"))
    .mockResolvedValueOnce(new Response(null, { status: 302 })).mockResolvedValueOnce(new Response("{"))
    .mockResolvedValueOnce(new Response(" ".repeat(65536) + JSON.stringify(response({}))));
  vi.stubGlobal("fetch", fetch);
  for (let i = 0; i < 4; i++) expect(await client.integrationDefinitions(tenant, change)).toBeUndefined();
  await new CustomizationCoordinationClient({ baseUrl: "", dispatchSecret: "" }).integrationDefinitions(tenant, change);
  expect(fetch).toHaveBeenCalledTimes(4);
});
