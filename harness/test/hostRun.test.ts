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
import type { HostRunOptions } from "../src/hostRun/archicadHostRun.js";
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
  for (const server of servers.splice(0)) server.close();
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
  vi.unstubAllEnvs();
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

  it("fails closed with 502 on malformed emulator output", async () => {
    const base = start(installFixture());
    for (const main of ["malformed", "two lines", "success with failing exit"]) {
      const r = await post(base, request(main));
      expect(r.status, main).toBe(502);
      expect(await errorCode(r)).toBe("host_run_bad_output");
    }
  });
});
