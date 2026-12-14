// Child-process isolation, environment scrubbing and the host-run input boundary.
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

import { closeHostRunWorkers, HOST_RUN_MAX_FILE_BYTES, parseHostRunRequest, runHostRun } from "../src/hostRun/archicadHostRun.js";
import { scrubSecrets } from "../src/vendor/mushy-author/ports/impl/envScrub.js";
import { buildScrubbedEnv } from "../src/ports/impl/agentSdkRunner.js";
import type { AgentGrant } from "../src/ports/index.js";

const databaseEnv = {
  STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: "synthetic-router",
  DATABASE_URL: "postgres://db.example.invalid/fake-db",
  LEAF_HARNESS_DATABASE_URL: "postgres://db.example.invalid/fake-harness",
  Database_Url: "postgres://db.example.invalid/fake-mixed",
  DATABASE_PRIVATE_URL: "postgres://db.example.invalid/fake-private",
  PGDATABASE: "fake-db",
  PGHOST: "db.example.invalid",
  PGPORT: "5432",
  PGUSER: "fake-user",
  PGPASSWORD: "fake-password",
  PGPASSFILE: "/fake/pgpass",
  PGSERVICEFILE: "/fake/pg-service",
  PGSSLMODE: "require",
  DB_URL: "postgres://db.example.invalid/fake-db",
  LEAF_DB_HOST: "db.example.invalid",
  MONGO_DB_URI: "mongodb://db.example.invalid/fake-db",
  REDIS_URL: "redis://cache.example.invalid/0",
  BROKER_URL: "https://broker.example.invalid",
  LEAF_TENANT_MCP_BROKER_URL: "https://broker.example.invalid/fake-tenant",
  MONGO_URI: "mongodb://db.example.invalid/fake-db",
  URL: "https://db.example.invalid",
  SQL_CONNECTION_STRING: "fake-connection-string",
  CONNSTR: "fake-connection-string",
  CONN_STR: "fake-connection-string",
  SENTRY_DSN: "https://sentry.example.invalid/fake-dsn",
  SMTP_PASS: "fake-password",
  DB_PASS: "fake-password",
};

const platformEnv = {
  PATH: "/usr/bin",
  HOME: "/fake/home",
  USERPROFILE: "C:\\fake\\home",
  APPDATA: "C:\\fake\\AppData\\Roaming",
  LOCALAPPDATA: "C:\\fake\\AppData\\Local",
  TEMP: "/fake/temp",
  TMPDIR: "/fake/tmp",
  SystemRoot: "C:\\Windows",
  ComSpec: "C:\\Windows\\System32\\cmd.exe",
  PATHEXT: ".COM;.EXE;.BAT;.CMD",
  LANG: "en_US.UTF-8",
  NODE_ENV: "test",
  NODE_EXTRA_CA_CERTS: "/fake/ca.pem",
  HTTPS_PROXY: "https://proxy.example.invalid",
  NO_PROXY: "localhost",
  CLAUDE_CONFIG_DIR: "/fake/claude",
  LEAF_DATA_PATH: "/fake/data",
  DBUS_SESSION_BUS_ADDRESS: "unix:path=/fake/bus",
  PROGRAMDATA: "C:\\ProgramData",
  COMPASS_HOME: "/fake/compass",
  GIT_TERMINAL_PROMPT: "0",
};

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("scrubSecrets", () => {
  it("removes database connection keys and existing credential classes", () => {
    const base = {
      ...databaseEnv,
      LEAF_HARNESS_SECRET: "fake-secret",
      PLATFORM_ADMIN_TOKEN: "fake-token",
      ANTHROPIC_API_KEY: "fake-api-key",
    };
    const env = scrubSecrets(base);

    for (const key of Object.keys(base)) {
      expect(env).not.toHaveProperty(key);
    }
  });

  it("preserves platform variables with their exact values", () => {
    expect(scrubSecrets(platformEnv)).toEqual(platformEnv);
  });

  it("does not mutate its input", () => {
    const base = { ...databaseEnv, ...platformEnv };
    const before = { ...base };

    scrubSecrets(base);

    expect(base).toEqual(before);
  });

  it("scrubs database URLs from process.env as used by git children", () => {
    vi.stubEnv("DATABASE_URL", databaseEnv.DATABASE_URL);
    vi.stubEnv("LEAF_HARNESS_DATABASE_URL", databaseEnv.LEAF_HARNESS_DATABASE_URL);

    const env = scrubSecrets(process.env);

    expect(env).not.toHaveProperty("DATABASE_URL");
    expect(env).not.toHaveProperty("LEAF_HARNESS_DATABASE_URL");
  });
});

describe("buildScrubbedEnv with database connection keys", () => {
  it("scrubs before injecting the API key grant and its routing", () => {
    const grant: AgentGrant = {
      kind: "api_key",
      apiKey: "fake-grant-api-key",
      baseUrl: "https://provider.example.invalid",
      model: "fake-model",
    };
    const env = buildScrubbedEnv(grant, { ...databaseEnv, PATH: platformEnv.PATH });

    for (const key of Object.keys(databaseEnv)) {
      expect(env).not.toHaveProperty(key);
    }
    expect(env.ANTHROPIC_API_KEY).toBe(grant.apiKey);
    expect(env.ANTHROPIC_BASE_URL).toBe(grant.baseUrl);
    expect(env.ANTHROPIC_MODEL).toBe(grant.model);
    expect(env.ANTHROPIC_SMALL_FAST_MODEL).toBe(grant.model);
    expect(env.PATH).toBe(platformEnv.PATH);
  });

  it("scrubs database keys and ambient routing before injecting OAuth", () => {
    const grant: AgentGrant = { kind: "oauth", oauthToken: "fake-grant-oauth-token" };
    const env = buildScrubbedEnv(grant, {
      ...databaseEnv,
      PATH: platformEnv.PATH,
      ANTHROPIC_BASE_URL: "https://ambient.example.invalid",
    });

    for (const key of Object.keys(databaseEnv)) {
      expect(env).not.toHaveProperty(key);
    }
    expect(env.CLAUDE_CODE_OAUTH_TOKEN).toBe(grant.oauthToken);
    expect(env).not.toHaveProperty("ANTHROPIC_BASE_URL");
    expect(env.PATH).toBe(platformEnv.PATH);
  });
});

describe("host-run boundary", () => {
  const files = { "tool.json": "{}", "main.csx": "return 1;" };
  const request = { target: "archicad", files, args: {} };
  let root: string | undefined;

  function emulator(source: string) {
    root = mkdtempSync(join(tmpdir(), "fake-emulator-"));
    const fake = join(root, "fake.mjs");
    const log = join(root, "pids");
    writeFileSync(fake, `
      import { appendFileSync, existsSync } from "node:fs";
      const log = ${JSON.stringify(log)};
      const first = !existsSync(log);
      appendFileSync(log, process.pid + "\\n");
      ${source}
    `);
    const options = { bin: fake, command: [process.execPath, fake], warm: false, timeoutMs: 750 };
    return { options, log, pids: () => readFileSync(log, "utf8").trim().split("\n").map(Number) };
  }

  afterEach(() => {
    closeHostRunWorkers();
    if (root) rmSync(root, { recursive: true, force: true });
    root = undefined;
  });

  it("rejects invalid tenant input before creating a package or spawning", async () => {
    const { options, log } = emulator('console.log("unexpected")');
    for (const key of ["TMPDIR", "TMP", "TEMP"]) vi.stubEnv(key, root!);
    const invalid = { status: 400, code: "invalid_request" };
    const extraFiles = [
      { "../a.csx": "" }, { "/a.csx": "" }, { "lib\\a.csx": "" }, { "a.csx": "", "A.CSX": "" },
      { "_args.json": "{}" }, { "a.csx": "x".repeat(HOST_RUN_MAX_FILE_BYTES) }, { "a.csx": "\ud800" },
    ];
    for (const body of [...extraFiles.map(extra => ({ ...request, files: { ...files, ...extra } })),
      { ...request, unknown: true }]) {
      expect(parseHostRunRequest(body)).toEqual({ ok: false, outcome: invalid });
      expect(await runHostRun(body, options)).toEqual(invalid);
    }
    expect(existsSync(log)).toBe(false);
    expect(readdirSync(tmpdir()).filter(name => name.startsWith("archicad-host-run-"))).toEqual([]);
  });

  it("kills the unresponsive child before returning a timeout", async () => {
    const { options, pids } = emulator("setInterval(() => {}, 1000)");
    expect(await runHostRun(request, options)).toEqual({ status: 504, code: "host_run_timeout" });
    const [pid] = pids();
    expect(pid).toBeGreaterThan(0);
    expect(() => process.kill(pid, 0)).toThrow();
  });

  it("rejects non-JSON child output", async () => {
    const { options } = emulator('console.log("invalid")');
    expect(await runHostRun(request, options)).toEqual({ status: 502, code: "host_run_bad_output" });
  });

  it("distinguishes an unavailable emulator from an unknown target", async () => {
    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", undefined);
    expect(await runHostRun(request)).toEqual({ status: 503, code: "host_emulator_unavailable" });
    expect(await runHostRun({ ...request, target: "unknown" })).toEqual({ status: 404, code: "unknown_target" });
  });

  it("evicts a timed-out warm worker before the next request", async () => {
    vi.stubEnv("LEAF_HOST_RUN_WARM", "1");
    const { options, pids } = emulator(`
      import { createInterface } from "node:readline";
      if (!process.argv.includes("--server")) process.exit(2);
      console.log(JSON.stringify({ ready: true, protocol: 1 }));
      createInterface({ input: process.stdin }).on("line", () => {
        if (!first) console.log(JSON.stringify({ ok: true, mode: "emulate" }));
      });
    `);
    options.warm = true;
    expect(await runHostRun(request, options)).toEqual({ status: 504, code: "host_run_timeout" });
    expect((await runHostRun(request, options)).status).toBe(200);
    const children = pids();
    expect(children).toHaveLength(2);
    expect(children[0]).not.toBe(children[1]);
  });
});
