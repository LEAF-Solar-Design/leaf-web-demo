import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  isLoopbackHostname, loopbackLlmAllowed, parseTenantProviderOverride,
  resolveTenantProvider, TenantProviderConfigError,
} from "../src/ports/impl/tenantProviderStore.js";
import { TenantAnthropicGrantProvider } from "../src/ports/impl/tenantAnthropicGrant.js";
import { converseProviderFromEnv } from "../src/ports/impl/openaiConverseRunner.js";
import { buildScrubbedEnv } from "../src/ports/impl/agentSdkRunner.js";
import { assertAuthoredSandboxBoundary, localSubprocessSandboxAllowed } from "../src/runtimeSafety.js";

const record = (base_url: string, provider: "openai_compatible" | "anthropic_compatible" = "openai_compatible") => ({
  provider, base_url, model: "local-model", api_key_env: "LEAF_PROVIDER_KEY_LOCAL", label: "local",
});
const dirs: string[] = [];
afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe("local LLM opt-in", () => {
  it("accepts only exact loopback hosts with a port when enabled", () => {
    const empty = new Set<string>();
    expect(() => parseTenantProviderOverride(record("http://127.0.0.1:1234/v1"), empty)).toThrow(TenantProviderConfigError);
    for (const url of ["http://127.0.0.1:1234/v1", "http://localhost:11435", "http://[::1]:8080"]) {
      expect(parseTenantProviderOverride(record(url), empty, { allowLoopback: true }).base_url).toBe(url);
    }
    expect(parseTenantProviderOverride(record("http://localhost:80"), empty, { allowLoopback: true }).base_url)
      .toBe("http://localhost");
    for (const url of ["http://10.0.0.5:1234", "http://127.0.0.2:1234", "http://example.com:1234",
      "http://localhost", "http://localhost.evil.com:1234", "http://user:pass@localhost:1234"]) {
      expect(() => parseTenantProviderOverride(record(url), empty, { allowLoopback: true })).toThrow(TenantProviderConfigError);
    }
    expect(parseTenantProviderOverride(record("https://api.example.com"), new Set(["api.example.com"])).base_url)
      .toBe("https://api.example.com");
    expect(isLoopbackHostname("LOCALHOST")).toBe(true);
    expect(isLoopbackHostname("127.0.0.2")).toBe(false);
    expect(loopbackLlmAllowed({ LEAF_ALLOW_LOOPBACK_LLM: " 1 " })).toBe(true);
    expect(loopbackLlmAllowed({ LEAF_ALLOW_LOOPBACK_LLM: "true" })).toBe(false);
  });

  it("resolves a loopback tenant only with the flag and its named key", async () => {
    const store = { get: async () => record("http://127.0.0.1:1234/v1") };
    const env = { LEAF_ALLOW_LOOPBACK_LLM: "1", LEAF_PROVIDER_KEY_LOCAL: "secret" };
    expect((await resolveTenantProvider(store, "tenant", env))?.apiKey).toBe("secret");
    await expect(resolveTenantProvider(store, "tenant", { LEAF_PROVIDER_KEY_LOCAL: "secret" }))
      .rejects.toThrow(TenantProviderConfigError);
    await expect(resolveTenantProvider(store, "tenant", { LEAF_ALLOW_LOOPBACK_LLM: "1" }))
      .rejects.toThrow("provider key unavailable");
  });

  it("routes a loopback OpenAI record to an SDK grant without consulting Claude", async () => {
    const dir = mkdtempSync(join(tmpdir(), "leaf-local-grant-"));
    dirs.push(dir);
    writeFileSync(join(dir, "tenant.provider.json"), JSON.stringify(record("http://127.0.0.1:1234/v1")));
    const getGrant = vi.fn(async () => { throw new Error("Claude grant unavailable"); });
    const acquireGrant = vi.fn(async () => { throw new Error("Claude lease unavailable"); });
    const inner = { getGrant, acquireGrant };
    const local = new TenantAnthropicGrantProvider(inner, dir,
      { LEAF_ALLOW_LOOPBACK_LLM: "1", LEAF_PROVIDER_KEY_LOCAL: "secret" });
    expect(await local.getGrant("tenant")).toEqual({
      kind: "api_key", apiKey: "secret", baseUrl: "http://127.0.0.1:1234", model: "local-model",
    });
    expect((await local.acquireGrant!("tenant")).grant).toEqual({
      kind: "api_key", apiKey: "secret", baseUrl: "http://127.0.0.1:1234", model: "local-model",
    });
    expect(getGrant).not.toHaveBeenCalled();
    expect(acquireGrant).not.toHaveBeenCalled();
    const off = new TenantAnthropicGrantProvider(inner, dir, { LEAF_PROVIDER_KEY_LOCAL: "secret" });
    await expect(off.getGrant("tenant")).rejects.toThrow(TenantProviderConfigError);
    expect(getGrant).not.toHaveBeenCalled();
    expect(acquireGrant).not.toHaveBeenCalled();
    writeFileSync(join(dir, "tenant.provider.json"), JSON.stringify(record("https://api.example.com", "anthropic_compatible")));
    const normal = new TenantAnthropicGrantProvider(inner, dir,
      { LEAF_TENANT_PROVIDER_HOSTS: "api.example.com", LEAF_PROVIDER_KEY_LOCAL: "secret" });
    expect(await normal.getGrant("tenant")).toEqual({
      kind: "api_key", apiKey: "secret", baseUrl: "https://api.example.com", model: "local-model",
    });
  });

  it("gates the OpenAI converse base URL", () => {
    const env = { LEAF_CONVERSE_PROVIDER: "openai", OPENAI_API_KEY: "secret",
      OPENAI_BASE_URL: "http://127.0.0.1:1234/v1" };
    expect(() => converseProviderFromEnv(env)).toThrow("Invalid OPENAI_BASE_URL");
    expect(converseProviderFromEnv({ ...env, LEAF_ALLOW_LOOPBACK_LLM: "1" })).toMatchObject({
      provider: "openai", baseUrl: env.OPENAI_BASE_URL,
    });
  });

  it("disables SDK background traffic only for loopback API key grants", () => {
    const local = buildScrubbedEnv({ kind: "api_key", apiKey: "secret", baseUrl: "http://[::1]:8080" }, {});
    expect(local.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC).toBe("1");
    expect(local.DISABLE_AUTOUPDATER).toBe("1");
    for (const grant of [
      { kind: "api_key" as const, apiKey: "secret", baseUrl: "https://api.example.com" },
      { kind: "oauth" as const, oauthToken: "secret" },
    ]) {
      const env = buildScrubbedEnv(grant, {});
      expect(env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC).toBeUndefined();
      expect(env.DISABLE_AUTOUPDATER).toBeUndefined();
    }
  });

  it("permits local subprocess authoring only with both local flags", () => {
    const base = { LEAF_AUTHORED_EXECUTION: "1", LEAF_TOOL_SANDBOX_PROVIDER: "local-subprocess" };
    const allowed = { ...base, LEAF_OFFLINE_MODE: "1", LEAF_RUNTIME_ENV: "local" };
    expect(localSubprocessSandboxAllowed(allowed)).toBe(true);
    expect(() => assertAuthoredSandboxBoundary(allowed)).not.toThrow();
    for (const env of [base, { ...base, LEAF_OFFLINE_MODE: "1" },
      { ...base, LEAF_RUNTIME_ENV: "local" },
      { ...base, LEAF_OFFLINE_MODE: "1", LEAF_RUNTIME_ENV: "production" }]) {
      expect(localSubprocessSandboxAllowed(env)).toBe(false);
      expect(() => assertAuthoredSandboxBoundary(env))
        .toThrow("authored execution requires LEAF_TOOL_SANDBOX_PROVIDER=e2b");
    }
    expect(() => assertAuthoredSandboxBoundary({ ...base, LEAF_TOOL_SANDBOX_PROVIDER: "e2b" })).not.toThrow();
  });
});
