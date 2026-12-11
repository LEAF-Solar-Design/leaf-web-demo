/**
 * POST /internal/host-run (leaf.host-run/v1 section 2): the harness runs an
 * authored Archicad package in the ScriptHost emulator and returns its one JSON
 * line verbatim. A fake binary (fixtures/host-run/emulate.mjs) stands in for
 * `archicad-check run <dir> <dir>/_args.json --emulate`.
 */
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import type { Server } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createHarness } from "../src/server.js";
import { closeHostRunWorkers, type HostRunOptions } from "../src/hostRun/archicadHostRun.js";
import { FakeAgentRunner } from "../src/ports/fakes/fakeAgentRunner.js";
import { FakeBrokerApsClient } from "../src/ports/fakes/fakeBrokerApsClient.js";
import { FakeOAuthGrantProvider } from "../src/ports/fakes/fakeOAuthGrant.js";
import { FakeTenantRepoProvider } from "../src/ports/fakes/fakeTenantRepo.js";

const SECRET = "host-run-test-secret-not-real";
const FIXTURE = fileURLToPath(new URL("./fixtures/host-run/emulate.mjs", import.meta.url));
const TENANT_REPO = fileURLToPath(new URL("./fixtures/tenant-repo", import.meta.url));
const roots: string[] = [];
const servers: Server[] = [];

const toolJson = JSON.stringify({ name: "wall-run", version: "1.2.3", entry: "main.csx", hosts: { archicad_min: 28 } });

function installFixture(): Omit<HostRunOptions, "signal"> {
  const root = mkdtempSync(join(tmpdir(), "host-run-test-"));
  roots.push(root);
  const executable = join(root, "emulate.mjs");
  writeFileSync(executable, readFileSync(FIXTURE), { mode: 0o700 });
  vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", executable);
  // Windows cannot run an .mjs with shell:false; run it through this node.
  return process.platform === "win32" ? { command: [process.execPath, executable] } : {};
}

// Fake `branch-emulate run <dir> <dir>/_args.json [--seed <dir>/_seed.json] --emulate`: echoes argv, args and seed.
const BRANCH_FAKE = `#!/usr/bin/env node
import { readFileSync } from "node:fs";
import { join } from "node:path";
const argv = process.argv.slice(2);
const dir = argv[1];
const seeded = argv.length === 6;
if (argv[0] !== "run" || argv[2] !== join(dir, "_args.json") || argv[argv.length - 1] !== "--emulate"
    || (seeded && (argv[3] !== "--seed" || argv[4] !== join(dir, "_seed.json"))) || (!seeded && argv.length !== 4)) process.exit(2);
const manifest = JSON.parse(readFileSync(join(dir, "tool.json"), "utf8"));
console.log(JSON.stringify({
  ok: true, mode: "emulate", tool: manifest.name, version: manifest.version, decision: "compiled",
  diagnostics: [], ms: 3, elements: [{ handle: "2A", type: "Polyline", layer: "0", closed: true,
    points: [[100, 200], [110, 200], [110, 205], [100, 205]] }],
  delta: { created: [], updated: [], erased: [] }, plan_lines: [],
  fidelity: [{ code: "emulated_host", message: "Ran against the Studio AutoCAD emulator, not AutoCAD." }],
  returned: { argv: argv.length, args: JSON.parse(readFileSync(argv[2], "utf8")),
    seed: seeded ? JSON.parse(readFileSync(argv[4], "utf8")) : null },
  log: [],
}));
`;

function installBranchFake(): Omit<HostRunOptions, "signal"> {
  const root = mkdtempSync(join(tmpdir(), "host-run-branch-"));
  roots.push(root);
  const executable = join(root, "branch-emulate.mjs");
  writeFileSync(executable, BRANCH_FAKE, { mode: 0o700 });
  vi.stubEnv("LEAF_BRANCH_EMULATE_BIN", executable);
  return process.platform === "win32" ? { command: [process.execPath, executable] } : {};
}

function start(hostRun: Omit<HostRunOptions, "signal"> = {}): string {
  const server = createHarness({
    oauth: new FakeOAuthGrantProvider(),
    tenantRepo: new FakeTenantRepoProvider(TENANT_REPO),
    broker: new FakeBrokerApsClient(),
    agentRunner: new FakeAgentRunner(),
  }, { auth: { enabled: false, secret: SECRET }, hostRun }).listen(0);
  servers.push(server);
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
}

function post(base: string, body: unknown, secret: string | null = SECRET): Promise<Response> {
  return fetch(`${base}/internal/host-run`, {
    method: "POST",
    headers: { "content-type": "application/json", ...(secret === null ? {} : { "x-harness-secret": secret }) },
    body: JSON.stringify(body),
  });
}

function request(main: string, extra: Record<string, string> = {}, args: unknown = { length: 4 }) {
  return { target: "archicad", files: { "tool.json": toolJson, "main.csx": main, ...extra }, args };
}

async function errorCode(response: Response): Promise<string> {
  return ((await response.json()) as { error: { code: string } }).error.code;
}

afterEach(() => {
  closeHostRunWorkers();
  for (const server of servers.splice(0)) server.close();
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
  vi.unstubAllEnvs();
});

const WARM_BRANCH_FAKE = `#!/usr/bin/env node
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createInterface } from "node:readline";
let calls = 0;
function answer(dir, argsPath, seedPath) {
  const main = readFileSync(join(dir, "main.csx"), "utf8");
  if (main === "crash") process.exit(1);
  if (main === "malformed") { process.stdout.write("not json\\n"); return; }
  if (main === "two lines") { process.stdout.write('{}\\n{}\\n'); return; }
  if (main === "timeout") return;
  if (main === "cap") { process.stdout.write(JSON.stringify({ ok: false, error: "emulator_cap_exceeded" }) + "\\n"); return; }
  calls++;
  const write = () => {
    process.stdout.write(JSON.stringify({ ok: true, mode: "emulate", pid: process.pid, callCount: calls,
      server: process.argv[2] === "--server",
      returned: { args: JSON.parse(readFileSync(argsPath, "utf8")),
        seed: seedPath ? JSON.parse(readFileSync(seedPath, "utf8")) : null,
        env_keys: Object.keys(process.env) } }) + "\\n", () => {
      if (main === "exit-after-one") process.exit(0);
    });
  };
  if (main === "sleep") setTimeout(write, 150); else write();
}
if (process.argv[2] === "--server") {
  process.stdout.write('{"ready":true,"protocol":1}\\n');
  createInterface({ input: process.stdin }).on("line", line => {
    const req = JSON.parse(line);
    answer(req.dir, req.argsPath, req.seedPath);
  });
} else {
  const argv = process.argv.slice(2);
  if (argv[0] !== "run") process.exit(2);
  answer(argv[1], argv[2], argv[3] === "--seed" ? argv[4] : undefined);
}
`;

function installWarmFake(): Omit<HostRunOptions, "signal"> {
  const root = mkdtempSync(join(tmpdir(), "host-run-warm-"));
  roots.push(root);
  const executable = join(root, "warm.mjs");
  writeFileSync(executable, WARM_BRANCH_FAKE, { mode: 0o700 });
  vi.stubEnv("LEAF_BRANCH_EMULATE_BIN", executable);
  return { command: [process.execPath, executable] };
}

const warmRequest = (main: string, args: unknown = { point: 1 }, drawing_seed?: unknown) =>
  ({ ...request(main, {}, args), target: "branch", ...(drawing_seed ? { drawing_seed } : {}) });

describe("warm pooled --server worker", () => {
  it("reuses a child with fresh args and seed and a minimal environment", async () => {
    vi.stubEnv("LEAF_HOST_RUN_SENTINEL", "private");
    const base = start(installWarmFake());
    const docs = [];
    for (let i = 1; i <= 3; i++) {
      const response = await post(base, warmRequest("ok", { point: i }, { point: i }));
      expect(response.status).toBe(200);
      docs.push(await response.json() as { pid: number; callCount: number; returned: { args: unknown; seed: unknown; env_keys: string[] } });
    }
    expect(docs.map(d => d.pid)).toEqual([docs[0].pid, docs[0].pid, docs[0].pid]);
    expect(docs.map(d => d.callCount)).toEqual([1, 2, 3]);
    expect(docs.map(d => d.returned.args)).toEqual([{ point: 1 }, { point: 2 }, { point: 3 }]);
    expect(docs.map(d => d.returned.seed)).toEqual([{ point: 1 }, { point: 2 }, { point: 3 }]);
    expect(docs[0].returned.env_keys).not.toContain("LEAF_HOST_RUN_SENTINEL");
    expect(docs[0].returned.env_keys).not.toContain("LEAF_HARNESS_SECRET");
  });

  it("kills a timed out child and spawns another", async () => {
    const base = start({ ...installWarmFake(), timeoutMs: 1000 });
    const first = await (await post(base, warmRequest("ok"))).json() as { pid: number };
    const failed = await post(base, warmRequest("timeout"));
    expect(failed.status).toBe(504);
    expect(await errorCode(failed)).toBe("host_run_timeout");
    const next = await (await post(base, warmRequest("ok"))).json() as { pid: number };
    expect(next.pid).not.toBe(first.pid);
  });

  it.each(["crash", "malformed", "two lines"])("evicts after %s", async main => {
    const base = start(installWarmFake());
    const first = await (await post(base, warmRequest("ok"))).json() as { pid: number };
    const failed = await post(base, warmRequest(main));
    expect(failed.status).toBe(502);
    expect(await errorCode(failed)).toBe("host_run_bad_output");
    const next = await (await post(base, warmRequest("ok"))).json() as { pid: number };
    expect(next.pid).not.toBe(first.pid);
  });

  it("passes through a cap failure and evicts the child", async () => {
    const base = start(installWarmFake());
    const first = await (await post(base, warmRequest("ok"))).json() as { pid: number };
    const cap = await post(base, warmRequest("cap"));
    expect(cap.status).toBe(200);
    expect(await cap.json()).toEqual({ ok: false, error: "emulator_cap_exceeded" });
    const next = await (await post(base, warmRequest("ok"))).json() as { pid: number };
    expect(next.pid).not.toBe(first.pid);
  });

  it("starts a new child after a clean exit", async () => {
    const base = start(installWarmFake());
    const first = await (await post(base, warmRequest("exit-after-one"))).json() as { pid: number };
    const response = await post(base, warmRequest("ok"));
    expect(response.status).toBe(200);
    const next = await response.json() as { pid: number };
    expect(next.pid).not.toBe(first.pid);
  });

  it("starts at most one warm child for concurrent cold requests", async () => {
    const base = start(installWarmFake());
    const [a, b] = await Promise.all([
      post(base, warmRequest("sleep", { point: 1 })), post(base, warmRequest("ok", { point: 2 })),
    ]);
    expect(a.status).toBe(200);
    expect(b.status).toBe(200);
    const docs = [await a.json(), await b.json()] as Array<{
      pid: number; server: boolean; returned: { args: { point: number } };
    }>;
    expect(docs.map(d => d.returned.args.point).sort()).toEqual([1, 2]);
    expect(docs.filter(d => d.server)).toHaveLength(1);
    const third = await post(base, warmRequest("ok"));
    expect(third.status).toBe(200);
    expect((await third.json() as { pid: number }).pid).toBe(docs.find(d => d.server)!.pid);
  });
});

describe("POST /internal/host-run", () => {
  it("writes the package, runs the emulator and passes its JSON line through verbatim", async () => {
    vi.stubEnv("LEAF_HOST_RUN_SENTINEL", "must-not-reach-the-child");
    const base = start(installFixture());
    const r = await post(base, request("return 1;", { "lib/walls/x.csx": "int x = 1;\n" }, { length: 4, label: "é" }));
    expect(r.status).toBe(200);
    expect(r.headers.get("cache-control")).toBe("private, no-store");
    const text = await r.text();
    expect(text).not.toMatch(/\n/);
    const doc = JSON.parse(text);
    expect(doc).toMatchObject({ ok: true, mode: "emulate", tool: "wall-run", version: "1.2.3", decision: "compiled" });
    expect(doc.elements[0]).toMatchObject({ type: "Wall", thickness: 0.3 });
    expect(doc.returned.args).toEqual({ length: 4, label: "é" });
    expect(doc.returned.files).toMatchObject({
      "tool.json": toolJson, "main.csx": "return 1;", "lib/walls/x.csx": "int x = 1;\n",
    });
    expect(doc.returned.env_keys).not.toContain("LEAF_HOST_RUN_SENTINEL");
    expect(doc.returned.env_keys).not.toContain("LEAF_HARNESS_SECRET");
  });

  it("passes an emulator failure object through", async () => {
    const base = start(installFixture());
    const r = await post(base, request("cap"));
    expect(r.status).toBe(200);
    expect(await r.json()).toEqual({ ok: false, error: "emulator_cap_exceeded" });
  });

  it("requires the harness secret even when the general gate is off", async () => {
    const base = start(installFixture());
    expect((await post(base, request("return 1;"), null)).status).toBe(401);
    expect((await post(base, request("return 1;"), "wrong")).status).toBe(401);
  });

  it("refuses bad paths with 400", async () => {
    const base = start(installFixture());
    const bad: Array<Record<string, string>> = [
      { "../x.csx": "" }, { "/abs.csx": "" }, { "C:/x.csx": "" }, { "lib\\x.csx": "" },
      { "lib/../x.csx": "" }, { "./x.csx": "" }, { "lib//x.csx": "" }, { "_args.json": "" },
      { "con.csx": "" }, { "Main.csx": "" }, { "lib": "", "lib/x.csx": "" }, { "x.": "" },
    ];
    for (const extra of bad) {
      const r = await post(base, request("return 1;", extra));
      expect(r.status, JSON.stringify(extra)).toBe(400);
      expect(await errorCode(r)).toBe("invalid_request");
    }
  });

  it("refuses oversize and malformed requests with 400", async () => {
    const base = start(installFixture());
    const big = { "lib/big.csx": "a".repeat(1024 * 1024) };
    const many = Object.fromEntries(Array.from({ length: 63 }, (_, i) => [`lib/f${i}.csx`, ""]));
    const cases: unknown[] = [
      request("return 1;", big),
      request("return 1;", many),
      request("return 1;", {}, [1]),
      request("return 1;", {}, { blob: "b".repeat(64 * 1024) }),
      { ...request("return 1;"), extra: true },
      { ...request("return 1;"), target: 7 },
      { target: "archicad", files: {}, args: {} },
      { target: "archicad", files: { "main.csx": 1 }, args: {} },
      [],
    ];
    for (const body of cases) {
      const r = await post(base, body);
      expect(r.status).toBe(400);
      expect(await errorCode(r)).toBe("invalid_request");
    }
  });

  it("answers 404 for an unknown target", async () => {
    const base = start(installFixture());
    const r = await post(base, { ...request("return 1;"), target: "autocad" });
    expect(r.status).toBe(404);
    expect(await errorCode(r)).toBe("unknown_target");
  });

  it("answers 503 when LEAF_ARCHICAD_COMPILE_BIN is unset", async () => {
    const base = start(installFixture());
    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", undefined);
    const r = await post(base, request("return 1;"));
    expect(r.status).toBe(503);
    expect(await errorCode(r)).toBe("host_emulator_unavailable");
  });

  it("answers 504 and kills the emulator at the deadline", async () => {
    const base = start({ ...installFixture(), timeoutMs: 1000 });
    const started = performance.now();
    const r = await post(base, request("timeout"));
    expect(r.status).toBe(504);
    expect(await errorCode(r)).toBe("host_run_timeout");
    expect(performance.now() - started).toBeLessThan(15_000);
  });

  it("runs a branch (AutoCAD) package with LEAF_BRANCH_EMULATE_BIN and passes drawing_seed as --seed", async () => {
    const base = start(installBranchFake());
    const seed = { layers: [{ name: "WALLS", color: 1 }], polylines: [{ handle: "1F", layer: "WALLS", points: [[0, 0], [5, 0]] }] };
    const args = { width: 10, height: 5, point: [100, 200] };
    let r = await post(base, { ...request("return 1;", {}, args), target: "branch", drawing_seed: seed });
    expect(r.status).toBe(200);
    type BranchRunDoc = { returned: unknown; elements: Array<Record<string, unknown>> };
    let doc = (await r.json()) as BranchRunDoc;
    expect(doc).toMatchObject({ ok: true, mode: "emulate", tool: "wall-run", plan_lines: [] });
    expect(doc.returned).toEqual({ argv: 6, args, seed });
    expect(doc.elements[0]).toMatchObject({ type: "Polyline", closed: true });
    // No drawing_seed: the argv stays the four-argument archicad shape.
    r = await post(base, { ...request("return 1;", {}, args), target: "branch" });
    doc = (await r.json()) as BranchRunDoc;
    expect(doc.returned).toEqual({ argv: 4, args, seed: null });
  });

  it("runs a revit package with LEAF_REVIT_COMPILE_BIN and passes drawing_seed as --seed", async () => {
    const root = mkdtempSync(join(tmpdir(), "host-run-revit-"));
    roots.push(root);
    const executable = join(root, "revit-check.mjs");
    writeFileSync(executable, BRANCH_FAKE.replace('type: "Polyline"', 'type: "Floor"')
      .replace('  delta: {', '  revit_calls: 1, delta: {'), { mode: 0o700 });
    vi.stubEnv("LEAF_REVIT_COMPILE_BIN", executable);
    const base = start(process.platform === "win32" ? { command: [process.execPath, executable] } : {});
    const seed = { walls: [{ uniqueId: "W1", begin: [0, 0], end: [2, 0], height: 3, thickness: 0.2 }] };
    const args = { width: 5 };
    let r = await post(base, { ...request("return 1;", {}, args), target: "revit", drawing_seed: seed });
    expect(r.status).toBe(200);
    let doc = await r.json() as { returned: { argv: number; args: unknown; seed: unknown }; revit_calls: number; elements: Array<{ type: string }> };
    expect(doc).toMatchObject({ ok: true, mode: "emulate", revit_calls: 1 });
    expect(doc.returned).toEqual({ argv: 6, args, seed });
    expect(doc.elements[0].type).toBe("Floor");
    r = await post(base, { ...request("return 1;", {}, args), target: "revit" });
    doc = await r.json() as typeof doc;
    expect(doc.returned).toEqual({ argv: 4, args, seed: null });
  });

  it("answers 503 for a target whose emulator binary is unset", async () => {
    const base = start(installFixture());
    vi.stubEnv("LEAF_BRANCH_EMULATE_BIN", undefined);
    vi.stubEnv("LEAF_REVIT_COMPILE_BIN", undefined);
    for (const target of ["branch", "revit"]) {
      const r = await post(base, { ...request("return 1;"), target });
      expect(r.status, target).toBe(503);
      expect(await errorCode(r)).toBe("host_emulator_unavailable");
    }
  });

  it("refuses a malformed or oversize drawing_seed with 400", async () => {
    const base = start(installBranchFake());
    const cases: unknown[] = [
      { ...request("return 1;"), target: "branch", drawing_seed: [] },
      { ...request("return 1;"), target: "branch", drawing_seed: "x" },
      { ...request("return 1;"), target: "branch", drawing_seed: null },
      { ...request("return 1;"), target: "branch", drawing_seed: { blob: "s".repeat(1024 * 1024) } },
      { ...request("return 1;", { "_seed.json": "{}" }), target: "branch" },
    ];
    for (const body of cases) {
      const r = await post(base, body);
      expect(r.status).toBe(400);
      expect(await errorCode(r)).toBe("invalid_request");
    }
  });

  it("fails closed with 502 on malformed emulator output", async () => {
    const base = start(installFixture());
    for (const main of ["malformed", "two lines", "success with failing exit"]) {
      const r = await post(base, request(main));
      expect(r.status, main).toBe(502);
      expect(await errorCode(r)).toBe("host_run_bad_output");
    }
  });
});
