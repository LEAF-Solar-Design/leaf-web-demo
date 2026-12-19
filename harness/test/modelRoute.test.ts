import { constructionGuide, withConstructionPieces } from "../src/agent/constructionPieces.js";
import { revitHeightRevision, revitProposal } from "../src/agent/revitRecipes.js";
import { FsTenantRepo } from "../src/vendor/mushy-author/agent/tools/fsTenantRepo.js";
import { Ajv } from "ajv";
import { GLASS_REQUEST, SLEEVE_REQUEST } from "../src/agent/archicadConstruction.js";
import { runHostRun } from "../src/hostRun/archicadHostRun.js";
import { selectionBuild, storeyBuild, clashBuild, compactRecipeBuild, ConverseLoop, type ConversePorts } from "../src/agent/converseLoop.js";
import { repositoryReader } from "../src/agent/repositoryReader.js";
import { archicadGuide, preserveSelectionRequest, selectionProposal } from "../src/agent/archicadRecipes.js";
import { prepareBoundBranchPackage, submitBranchToolProposal } from "../src/vendor/mushy-author/agent/tools/submitBranchToolProposal.js";
import { checkGridInputs } from "../src/agent/gridInputs.js";
import { catalog, gatewayOptions, hasRequestGatewayKey, invalidate, resolveGateway, UNAVAILABLE_GATEWAY_KEY, withGatewayKey } from "../src/ports/impl/gatewayProvider.js";
import { DEFAULT_STREAM_IDLE_TIMEOUT_MS, directStep, type Direct } from "../src/ports/impl/chatCompletionsTransport.js";
import { ceiling, ProviderSpend } from "../src/ports/impl/providerSpend.js";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import type { Server } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { markAuthorBudgetExhausted, withAuthorCost } from "../src/ports/impl/agentSdkRunner.js";
import { BRANCH_AUTHOR_STEP_TIMEOUT_MS, createBranchRoute } from "../src/ports/impl/openaiBranchRunner.js";
import { execFileSync } from "node:child_process";
import { AuthorLoop, GATEWAY_TARGET_UNSUPPORTED } from "../src/vendor/mushy-author/agent/authorLoop.js";
import * as compilePort from "../src/vendor/mushy-author/agent/tools/branchCompileCheck.js";
import { branchCompileCheck, branchMathEval, setBranchCompileCheckForTests, setBranchCompileNet48CheckForTests, setBranchMathEvalForTests } from "../src/vendor/mushy-author/agent/tools/branchCompileCheck.js";
import {
  branchExecVerify, setBranchExecRunnerForTests, STRESS_FIXTURE_DRAWING_SEED,
  type BranchExecRunner, type BranchExecRunRequest,
} from "../src/vendor/mushy-author/agent/tools/branchExecVerify.js";
import { carriedFailureCategory } from "../src/vendor/mushy-author/agent/captureGuards.js";
import { BranchCompileRefusal, branchTargetPrompt, runBranchTargetSession, type BranchAuthorInput, type BranchAuthorSdk } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import { LEAF_STD_CSX, LEAF_STD_SIGNATURES, withLeafStd, withLeafStdProposal } from "../src/vendor/mushy-author/agent/leafStd.js";
import { leafCallHint } from "../src/agent/leafCallHint.js";
import { prepareBranchPackage } from "../src/vendor/mushy-author/registry/branchPackageSchema.js";
import { SpineTurnAdapter } from "../src/agent/spineTurnAdapter.js";
import { createHarness } from "../src/server.js";
import { FakeAgentRunner } from "../src/ports/fakes/fakeAgentRunner.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeConverseRunner } from "../src/ports/fakes/fakeConverseRunner.js";
import { FakeBrokerApsClient } from "../src/ports/fakes/fakeBrokerApsClient.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeOAuthGrantProvider } from "../src/ports/fakes/fakeOAuthGrant.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import { FakeTenantRepoProvider } from "../src/ports/fakes/fakeTenantRepo.js";
import type { AgentGrant, GrantLease, HarnessTurnEvent, OAuthGrantProvider } from "../src/ports/index.js";
import { converseProviderFromEnv } from "../src/ports/impl/openaiConverseRunner.js";
import { createTenantRunnerFor } from "../src/ports/impl/tenantRunnerFor.js";
import { TenantAnthropicGrantProvider } from "../src/ports/impl/tenantAnthropicGrant.js";
import {
  AuthorStandardServicesRunner, StandardServicesOAuthGrantProvider, withAuthorStandardServicesAuthority,
} from "../src/ports/impl/leafStandardServicesResolver.js";
import {
  LOCAL_MINI_PRESET,
  TenantProviderConfigError,
  TenantProviderUnavailableError,
  createModelRouteAdmin,
  localMiniAvailable,
  loopbackLlmAllowed,
  probeProviderHealth,
  resetProviderHealthCache,
} from "../src/ports/impl/tenantProviderStore.js";
import { GrantPoolUnavailableError, GrantRequiredError } from "../src/ports/impl/oauthGrantProvider.js";
import { LocalDeviceForbiddenError, LocalDeviceRouteStore, LocalTurnBusyError, LocalTurnGate,
  resolveLocalDeviceTurn } from "../src/ports/impl/localDeviceRoute.js";
import { LocalRelayBroker, LocalRelayError } from "../src/localRelay/localRelayBroker.js";
import { createRelayFetch } from "../src/localRelay/relayFetch.js";
import { readdirSync } from "node:fs";
import { createHash } from "node:crypto";

const HERE = dirname(fileURLToPath(import.meta.url));
const FIXTURE = join(HERE, "fixtures", "tenant-repo");
const SECRET = "test-model-route-secret-123";

const AVAILABLE_ENV: NodeJS.ProcessEnv = {
  LEAF_RUNTIME_ENV: "production",
  LEAF_STANDARD_SERVICES_ENV: "staging",
  LEAF_TENANT_PROVIDER_HOSTS: "llm-mini.leafdesign.ai",
  LEAF_PROVIDER_KEY_MINI: "fake-mini-key-value",
};

function makeFetch(status: number, onCall?: (url: string, init?: RequestInit) => void): typeof fetch {
  return (async (input: string | URL | Request, init?: RequestInit) => {
    onCall?.(String(input), init);
    return { status } as Response;
  }) as typeof fetch;
}

function listenHarness(
  grantsDir: string,
  env: NodeJS.ProcessEnv,
  opts?: { fetchImpl?: typeof fetch; withModelRoute?: boolean; authEnabled?: boolean },
): { server: Server; baseUrl: string } {
  const modelRoute = opts?.withModelRoute === false
    ? undefined
    : createModelRouteAdmin({ grantsDir, env, fetchImpl: opts?.fetchImpl });
  const server = createHarness(
    {
      oauth: new FakeOAuthGrantProvider(),
      tenantRepo: new FakeTenantRepoProvider(FIXTURE),
      broker: new FakeBrokerApsClient(),
      agentRunner: new FakeAgentRunner(),
      ...(modelRoute ? { modelRoute } : {}),
    },
    opts?.authEnabled ? { auth: { enabled: true, secret: SECRET } } : undefined,
  ).listen(0);
  const addr = server.address() as AddressInfo;
  return { server, baseUrl: `http://127.0.0.1:${addr.port}` };
}

describe("model route & offline fallback", () => {
  let dir: string;
  const servers: Server[] = [];

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "leaf-model-route-"));
    resetProviderHealthCache();
  });

  afterEach(async () => {
    for (const s of servers.splice(0)) {
      await new Promise<void>((resolve) => s.close(() => resolve()));
    }
    rmSync(dir, { recursive: true, force: true });
    resetProviderHealthCache();
  });

  it("localMiniAvailable requires both allowlisted host and non-empty key without throwing", () => {
    expect(localMiniAvailable({})).toBe(false);
    expect(localMiniAvailable({ LEAF_TENANT_PROVIDER_HOSTS: "llm-mini.leafdesign.ai" })).toBe(false);
    expect(localMiniAvailable({ LEAF_TENANT_PROVIDER_HOSTS: "llm-mini.leafdesign.ai", LEAF_PROVIDER_KEY_MINI: "   " })).toBe(false);
    expect(localMiniAvailable({ LEAF_TENANT_PROVIDER_HOSTS: "bad host name!!", LEAF_PROVIDER_KEY_MINI: "k" })).toBe(false);
    expect(localMiniAvailable(AVAILABLE_ENV)).toBe(true);
  });

  it("probeProviderHealth sends User-Agent, caches for 10 s, and evicts oldest past 16 entries", async () => {
    let calls = 0;
    let seenHeaders: RequestInit["headers"];
    let now = 1000;
    const fetchImpl = makeFetch(200, (_url, init) => {
      calls++;
      seenHeaders = init?.headers;
    });

    expect(await probeProviderHealth("https://llm-mini.leafdesign.ai", { fetchImpl, nowMs: () => now })).toBe("up");
    expect(calls).toBe(1);
    expect((seenHeaders as Record<string, string>)["User-Agent"]).toBe("leaf-harness/1");

    now = 10_999;
    expect(await probeProviderHealth("https://llm-mini.leafdesign.ai", { fetchImpl, nowMs: () => now })).toBe("up");
    expect(calls).toBe(1);

    now = 11_000;
    const downFetch = makeFetch(503, () => { calls++; });
    expect(await probeProviderHealth("https://llm-mini.leafdesign.ai", { fetchImpl: downFetch, nowMs: () => now })).toBe("down");
    expect(calls).toBe(2);

    resetProviderHealthCache();
    let totalCalls = 0;
    const countFetch = makeFetch(200, () => { totalCalls++; });
    for (let i = 0; i < 17; i++) {
      await probeProviderHealth(`https://host-${i}.example`, { fetchImpl: countFetch, nowMs: () => 100 });
    }
    expect(totalCalls).toBe(17);
    // host-1 is still cached; host-0 was evicted.
    await probeProviderHealth("https://host-1.example", { fetchImpl: countFetch, nowMs: () => 200 });
    expect(totalCalls).toBe(17);
    await probeProviderHealth("https://host-0.example", { fetchImpl: countFetch, nowMs: () => 200 });
    expect(totalCalls).toBe(18);
  });

  it("GET with no record = claude, PUT local_mini writes preset file and GET says local_mini, PUT claude removes it", async () => {
    const fetchImpl = makeFetch(200);
    const { server, baseUrl } = listenHarness(dir, AVAILABLE_ENV, { fetchImpl });
    servers.push(server);

    const r1 = await fetch(`${baseUrl}/model-route/acme`);
    expect(r1.status).toBe(200);
    expect(await r1.json()).toEqual({
      choice: "claude",
      options: [
        { id: "claude", label: "Claude (API)", available: true },
        { id: "local_mini", label: "Local: Qwen4 on mini", available: true, health: "up" },
      ],
    });

    const r2 = await fetch(`${baseUrl}/model-route/acme`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        choice: "local_mini",
        base_url: "https://evil.example.com",
        model: "evil-model",
      }),
    });
    expect(r2.status).toBe(200);
    const body2 = await r2.json();
    expect(body2).toEqual({
      choice: "local_mini",
      options: [
        { id: "claude", label: "Claude (API)", available: true },
        { id: "local_mini", label: "Local: Qwen4 on mini", available: true, health: "up" },
      ],
    });

    const recordPath = join(dir, "acme.provider.json");
    expect(existsSync(recordPath)).toBe(true);
    const written = JSON.parse(readFileSync(recordPath, "utf8")) as Record<string, unknown>;
    expect(written).toMatchObject(LOCAL_MINI_PRESET);

    const r3 = await fetch(`${baseUrl}/model-route/acme`);
    expect(r3.status).toBe(200);
    expect((await r3.json() as { choice: string }).choice).toBe("local_mini");

    const r4 = await fetch(`${baseUrl}/model-route/acme`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ choice: "claude" }),
    });
    expect(r4.status).toBe(200);
    expect((await r4.json() as { choice: string }).choice).toBe("claude");
    expect(existsSync(recordPath)).toBe(false);
  });

  it("PUT local_mini when unavailable = 409; PUT unknown choice = 400; invalid tenant = 400; auth & 501 enforced", async () => {
    const { server, baseUrl } = listenHarness(dir, {}, { fetchImpl: makeFetch(200) });
    servers.push(server);

    const g1 = await fetch(`${baseUrl}/model-route/acme`);
    expect(g1.status).toBe(200);
    expect(await g1.json()).toEqual({
      choice: "claude",
      options: [
        { id: "claude", label: "Claude (API)", available: true },
        { id: "local_mini", label: "Local: Qwen4 on mini", available: false, health: "unknown" },
      ],
    });

    const pUnavail = await fetch(`${baseUrl}/model-route/acme`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ choice: "local_mini" }),
    });
    expect(pUnavail.status).toBe(409);
    expect(await pUnavail.json()).toEqual({ error: { code: "local_model_not_available" } });

    const pBad = await fetch(`${baseUrl}/model-route/acme`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ choice: "custom" }),
    });
    expect(pBad.status).toBe(400);

    const pBadTenant = await fetch(`${baseUrl}/model-route/BAD!TENANT`);
    expect(pBadTenant.status).toBe(400);

    const { server: s501, baseUrl: u501 } = listenHarness(dir, AVAILABLE_ENV, { withModelRoute: false });
    servers.push(s501);
    expect((await fetch(`${u501}/model-route/acme`)).status).toBe(501);

    const { server: sAuth, baseUrl: uAuth } = listenHarness(dir, AVAILABLE_ENV, {
      fetchImpl: makeFetch(200),
      authEnabled: true,
    });
    servers.push(sAuth);
    expect((await fetch(`${uAuth}/model-route/acme`)).status).toBe(401);
    expect((await fetch(`${uAuth}/model-route/acme`, { headers: { "x-harness-secret": SECRET } })).status).toBe(200);
  });

  it("preserves the USD refusal and accounts for failed Branch streams without a Claude seat", async () => {
    const env: NodeJS.ProcessEnv = { ...AVAILABLE_ENV, LEAF_STUDIO_PROVIDER_MAX_USD: "5", LEAF_STUDIO_OPENAI_CHAT: "1", STUDIO_OPENAI_KEY_61636D65: SECRET };
    vi.stubEnv("LEAF_AUTHORED_EXECUTION", "1");
    const tenantRepo = new FakeTenantRepoProvider(FIXTURE);
    const agentRunner = new FakeAgentRunner();
    vi.spyOn(agentRunner, "run").mockRejectedValue(markAuthorBudgetExhausted(withAuthorCost(new Error("cap"), 0.25)));
    const acquireGrant = vi.fn(async () => { throw new Error("empty Claude pool"); });
    const oauth = new FakeOAuthGrantProvider();
    const harness = createHarness({
      tenantRepo, agentRunner, broker: new FakeBrokerApsClient(), oauth,
      customizationCoordination: { recordStaged: vi.fn(), authorizePublish: vi.fn() },
      branchRoute: createBranchRoute(dir, env),
    });
    const server = harness.listen(0);
    servers.push(server);
    const post = globalThis.fetch;
    const { base_commit } = await harness.loop.ensureRepository("acme");
    const stage = (target: string, budget_usd?: number) => post(
      'http://127.0.0.1:' + (server.address() as AddressInfo).port + '/author/stage', {
        method: "POST", body: JSON.stringify({
          tenant_id: "acme", target, description: "draw", budget_usd,
          changeSetId: "12345678-1234-4123-8123-123456789abc", expectedBaseSha: base_commit,
          platformRelease: "r1", workspaceContractDigest: "d".repeat(64), idempotencyKey: "stage",
        }),
      });
    const request = vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("unexpected model call"));
    try {
      const offlineStage = vi.spyOn(harness.loop, "stage").mockRejectedValueOnce(
        new TenantProviderUnavailableError("private upstream details"),
      );
      const offline = await stage("studio");
      offlineStage.mockRestore();
      expect(offline.status).toBe(503);
      const failure = await offline.json();
      expect(failure).toMatchObject({ errorCode: "local_model_unavailable", message: "The local model is offline." });
      expect(JSON.stringify(failure)).not.toContain("private upstream details");
      const capped = await stage("studio", 0.25);
      expect(capped.status).toBe(402);
      expect(await capped.json()).toMatchObject({ error: { message: "author_budget_exhausted" }, author_cost_usd: 0.25 });
      await createModelRouteAdmin({ grantsDir: dir, env, fetchImpl: makeFetch(200) }).set("acme", "openai");
      Object.assign(oauth, { acquireGrant, settleGrant: vi.fn() });
      delete env.LEAF_STUDIO_PROVIDER_MAX_USD;
      const unconfigured = await stage("branch", 1);
      expect(unconfigured.status).toBe(409);
      expect(await unconfigured.json()).toMatchObject({
        errorCode: "provider_spend_cap_unconfigured", message: "Provider spend cap not configured.", author_cost_usd: 0,
      });
      env.LEAF_STUDIO_PROVIDER_MAX_USD = "5";
      const refused = await stage("branch", 0.01);
      expect(refused.status).toBe(402);
      expect(await refused.json()).toMatchObject({ error: { message: "author_budget_exhausted" }, author_cost_usd: 0 });
      expect(request).not.toHaveBeenCalled();
      request.mockResolvedValueOnce(new Response("data: " + JSON.stringify({
        type: "response.completed", response: { status: "completed", output: [],
          usage: { input_tokens: 500000, output_tokens: 1 } },
      }) + "\n\n"));
      const overLimit = await stage("branch");
      expect(overLimit.status).toBe(422);
      expect(await overLimit.json()).toMatchObject({
        error: { code: "author_token_limit_exceeded", message: "This build exceeded its token limit." },
      });
      const usage = { input_tokens: 11, output_tokens: 3 };
      for (const type of ["response.failed", "response.incomplete"]) {
        request.mockResolvedValueOnce(new Response("data: " + JSON.stringify({
          type, response: { usage, error: { code: "insufficient_quota" } },
        }) + "\n\n"));
        const failed = await stage("branch");
        expect(failed.status).toBe(429);
        expect(await failed.json()).toMatchObject({ errorCode: "llm_quota_exhausted", openai_author_turns: [usage] });
      }
      request.mockResolvedValueOnce(new Response('data: {"type":"response.created"}\n\n'));
      const cut = await stage("branch");
      expect(await cut.json()).toMatchObject({ author_spend_unknown: true });
      env.LEAF_STANDARD_SERVICES_ENV = "production";
      const denied = await stage("branch");
      expect(denied.status).toBe(400);
      expect(await denied.json()).toMatchObject({ error: { message: "OpenAI tool building is staging-only" } });
      expect(acquireGrant).not.toHaveBeenCalled();
    } finally {
      request.mockRestore();
      vi.unstubAllEnvs();
      rmSync(dirname((await tenantRepo.bare("acme")).dir), { recursive: true, force: true });
    }
  }, 60000);

  it("refuses a non-Branch build on a Lite gateway route instead of requiring a Claude grant", async () => {
    // Staging 12-16: a plan-bound Studio build on the free-credit OpenRouter route failed
    // with "no eligible Claude grant"; only Branch tools build on a gateway route.
    const env: NodeJS.ProcessEnv = { LEAF_STANDARD_SERVICES_ENV: "staging", LEAF_STUDIO_GATEWAY: "1",
      LEAF_STUDIO_GATEWAY_AUTHOR: "1", LEAF_STUDIO_PROVIDER_MAX_USD: "1" };
    writeFileSync(join(dir, "acme.provider.json"), JSON.stringify({ provider: "gateway", preset: "openrouter",
      model: "qwen/qwen3-coder", updated_at: new Date().toISOString() }));
    vi.stubEnv("LEAF_AUTHORED_EXECUTION", "1");
    const tenantRepo = new FakeTenantRepoProvider(FIXTURE);
    const agentRunner = new FakeAgentRunner();
    const run = vi.spyOn(agentRunner, "run");
    const oauth = Object.assign(new FakeOAuthGrantProvider(), {
      getGrant: async (tenant: string) => { throw new GrantRequiredError(tenant); } });
    const harness = createHarness({ tenantRepo, agentRunner, broker: new FakeBrokerApsClient(), oauth,
      customizationCoordination: { recordStaged: vi.fn(), authorizePublish: vi.fn() },
      branchRoute: createBranchRoute(dir, env) });
    const server = harness.listen(0);
    servers.push(server);
    try {
      const { base_commit } = await harness.loop.ensureRepository("acme");
      const response = await fetch("http://127.0.0.1:" + (server.address() as AddressInfo).port + "/author/stage", {
        method: "POST", body: JSON.stringify({ tenant_id: "acme", description: "a slider that sets a circle radius",
          changeSetId: "12345678-1234-4123-8123-123456789abc", expectedBaseSha: base_commit,
          platformRelease: "r1", workspaceContractDigest: "d".repeat(64), idempotencyKey: "lite-studio" }) });
      expect(response.status).toBe(422);
      const body = await response.json() as { error?: unknown };
      expect(body.error).toMatchObject({ message: GATEWAY_TARGET_UNSUPPORTED, reason: { code: "gateway_target_unsupported" } });
      expect(JSON.stringify(body)).not.toContain("Claude");
      expect(JSON.stringify(body)).not.toContain("OpenRouter");
      expect(JSON.stringify(body)).not.toContain("Branch");
      expect(run).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllEnvs();
      rmSync(dirname((await tenantRepo.bare("acme")).dir), { recursive: true, force: true });
    }
  }, 60000);

  it("refuses the platform gateway key when a stored OpenRouter key is unreadable", async () => {
    const env = { ...AVAILABLE_ENV, LEAF_STANDARD_SERVICES_ENV: "staging", LEAF_STUDIO_GATEWAY: "1",
      LEAF_STUDIO_PROVIDER_MAX_USD: "2", STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: SECRET };
    const request = vi.fn<typeof fetch>();
    await expect(withGatewayKey(UNAVAILABLE_GATEWAY_KEY, () => catalog("acme", "openrouter", env, request)))
      .rejects.toMatchObject({ code: "provider_auth_unavailable" });
    expect(request).not.toHaveBeenCalled();
  });

  it("isolates and settles openrouter workspace calls", async () => {
    const preset = "openrouter";
    const model = "vendor/chat";
    const key = "STUDIO_GATEWAY_" + preset.toUpperCase() + "_KEY_";
    const env: NodeJS.ProcessEnv = { LEAF_STANDARD_SERVICES_ENV: "staging", LEAF_STUDIO_GATEWAY: "1",
      LEAF_STUDIO_GATEWAY_AUTHOR: "1", LEAF_STUDIO_PROVIDER_MAX_USD: "2", [key + "61636D65"]: SECRET };
    const admin = createModelRouteAdmin({ grantsDir: dir, env });
    const resolve = createTenantRunnerFor({ grantsDir: dir, env }).directChat!;
    const selection = { choice: "gateway", preset, model };
    const request = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      expect(new Headers(init?.headers).get("authorization")).toBe("Bearer " + env[key + "61636D65"]);
      if (String(url).endsWith("/models")) {
        const row = { id: model, context_length: 128000,
          architecture: { output_modalities: ["text"] }, supported_parameters: ["tools"],
          pricing: { prompt: "0.00000125", completion: "0.00001" } };
        return Response.json({ data: [
          row, { ...row, id: "qwen/qwen3-coder", pricing: { prompt: 3e-7, completion: 1e-6 } },
          { ...row, id: "openai/gpt-5" }, { ...row, id: "vendor/chat:free" },
          { ...row, id: "missing", pricing: { prompt: 1e-6 } },
          { ...row, id: "zero", pricing: { prompt: 0, completion: 1e-6 } },
          { ...row, id: "expensive", pricing: { prompt: 1e-6, completion: 41e-6 } },
          { ...row, id: "unsupported", supported_parameters: [] },
          { ...row, id: model + ":online" },
        ] });
      }
      expect(url).toBe("https://openrouter.ai/api/v1/chat/completions");
      expect(String(init?.body)).not.toMatch(/"(?:plugins|web_search\w*|cache_control)"\s*:|:online/i);
      const body = JSON.parse(String(init?.body));
      expect(body.provider).toEqual({ require_parameters: true, allow_fallbacks: false,
        data_collection: "deny", max_price: { prompt: 1.375, completion: 11, request: 0 } });
      expect(body.model).toBe(model);
      const chunks = [{ choices: [{ delta: { content: "Hi" }, finish_reason: "stop" }] },
        { choices: [], usage: { prompt_tokens: 20, completion_tokens: 3, cost: 0.0001 } }];
      return new Response(chunks.map(c => "data: " + JSON.stringify(c) + "\n\n").join("") + "data: [DONE]\n\n",
        { headers: { "content-type": "text/event-stream" } });
    });
    try {
      await expect(admin.set("acme", { ...selection, base_url: "https://example.invalid" })).rejects.toThrow();
      await expect(admin.set("other", selection)).rejects.toThrow("provider_auth_unavailable");
      expect(request).not.toHaveBeenCalled();
      request.mockResolvedValueOnce(Response.json({ data: [{ id: model, supported_parameters: ["tools"],
        architecture: { output_modalities: ["text"] }, capabilities: { tools: { supported: true } },
        output_modalities: ["text"], api_family: "chat_completions" }] }));
      await expect(admin.set("acme", selection)).rejects.toThrow("provider_model_tools_required");
      expect((await admin.set("acme", selection)).choice).toBe("gateway");
      expect(await admin.models!("acme", preset)).toMatchObject({ models: [
        { id: "openai/gpt-5", author_supported: true },
        { id: "qwen/qwen3-coder", author_supported: true },
        { id: model, author_supported: false },
      ] });
      const route = { preset, model } as const;
      const gateway = await resolveGateway("acme", route, env);
      const send = (id: string) => directStep({ gateway, apiKey: gateway.apiKey,
        spend: new ProviderSpend({ provider: "gateway", model: id }, gateway.rate, ceiling(env)) },
        [{ type: "text", text: "hello", cache_control: { type: "ephemeral" } }], [],
        [{ name: "lookup", parameters: { type: "object", plugins: [{ id: "web" }],
          web_search: true, web_search_options: {} } }], new AbortController().signal, () => {});
      await expect(send(model + ":online")).rejects.toThrow("provider_cost_unknown");
      await send(model);
      await expect(resolveGateway("acme", route, env, true))
        .rejects.toThrow("provider_model_author_unsupported");
      await expect(admin.set("acme", { ...selection, effort: "high" })).rejects.toThrow("invalid_effort");
      request.mockClear();
      await expect(resolve("acme", true)).rejects.toThrow("provider_credential_grant_conflict");
      await expect(admin.set("acme", { ...selection, model: "unsupported" })).rejects.toThrow("provider_model_tools_required");
      expect((await admin.get("acme")).gateway?.model).toBe(model);
      request.mockClear();
      for (const value of ["production", "unknown", undefined]) {
        env.LEAF_STANDARD_SERVICES_ENV = value;
        await expect(resolve("acme")).rejects.toThrow();
      }
      expect(request).not.toHaveBeenCalled();
      env.LEAF_STANDARD_SERVICES_ENV = "staging";
      env[key + "61636D65"] = "rotated-synthetic";
      const adapter = new SpineTurnAdapter({
        oauth: { async getGrant() { throw new Error("unexpected grant"); } },
        appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
        runnerFor: () => { throw new Error("unexpected fallback"); }, tenantRunnerFor: createTenantRunnerFor({ grantsDir: dir, env }),
      });
      const events: HarnessTurnEvent[] = [];
      for await (const event of adapter.runTurn({ tenant_id: "acme", session_id: "sess-1", turn_id: "turn-1",
        drawing_id: "rooftop_demo", text: "hello", messages: [] })) events.push(event);
      expect(events.find(e => e.type === "turn_usage")?.data).toMatchObject({
        provider: "gateway", gateway_preset: preset, model, total_cost_usd: 0.0001, cost_source: "provider",
      });
      expect(JSON.stringify(events)).not.toContain("rotated-synthetic");
      delete env[key + "61636D65"];
      await expect(resolve("acme")).rejects.toThrow("provider_auth_unavailable");
    } finally { request.mockRestore(); }
  });

  it.each([false, true])("settles gateway reads and repair against one workspace cap (ignored input: %s)", async ignored => {
    const env = { LEAF_STANDARD_SERVICES_ENV: "staging", LEAF_STUDIO_GATEWAY: "1",
      LEAF_STUDIO_GATEWAY_AUTHOR: "1", LEAF_STUDIO_PROVIDER_MAX_USD: "1",
      STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: SECRET };
    const model = "qwen/qwen3-coder";
    const repo = join(dir, "repo");
    execFileSync("git", ["init", "-q", repo]);
    const proposal = { name: "count-blocks", version: "1.0.0", description: "Count drawing blocks.",
      params: { type: "object", properties: {}, required: [], additionalProperties: false },
      returns: { type: "object", properties: { count: { type: "integer" } }, required: ["count"] },
      capabilities: ["drawing.read"], hosts: { min_release: 2023, min_host_api: 1 },
      timeout_ms: 30000, idempotent: true, main_csx: "return new { count = 1 };", lib: {} };
    const loop = new AuthorLoop({ oauth: new FakeOAuthGrantProvider(), tenantRepo: new FakeTenantRepoProvider(FIXTURE),
      broker: new FakeBrokerApsClient(), agentRunner: new FakeAgentRunner(), branchRoute: createBranchRoute(dir, env) });
    let calls = 0, compiles = 0;
    let failFirst = true;
    const usage = vi.fn();
    const request = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      if (String(url).endsWith("/models")) return Response.json({ data: [{ id: model,
        supported_parameters: ["tools"], architecture: { output_modalities: ["text"] },
        pricing: { prompt: "0.0000003", completion: "0.000001" } }] });
      const { messages, provider, max_completion_tokens } = JSON.parse(String(init?.body));
      expect(provider).toEqual({ order: ["deepinfra/turbo"], allow_fallbacks: false, data_collection: "deny",
        require_parameters: true, max_price: { prompt: 0.3, completion: 1, request: 0 } });
      expect(max_completion_tokens).toBe(8192);
      calls++;
      if (failFirst) {
        failFirst = false;
        calls = 0;
        return Response.json({ choices: [{ message: { content: "No submission" }, finish_reason: "stop" }],
          usage: { prompt_tokens: 20, completion_tokens: 4, cost: 0.001 } });
      }
      if (calls > 1) expect(messages.at(-1).tool_call_id).toBe("call" + (calls - 1));
      if (calls === 3) expect(messages.at(-1).content).toContain(ignored ? 'Leaf_Int("rows", fallback)' : "repair required");
      const grid = { ...proposal, params: { ...proposal.params, properties: { rows: { type: "integer", default: 2 } } },
        main_csx: 'var n = ' + (calls === 2 ? '2' : 'Leaf_Int("rows", 2)') +
          '; return new { count = Leaf_Grid(0,0,n,1,1,1).Count };' };
      const args = JSON.stringify(calls === 1 ? { action: "list", path: "." }
        : ignored ? grid : { ...proposal, main_csx: calls === 2 ? "return broken;" : proposal.main_csx });
      const name = calls === 1 ? "fs_tenant_repo" : "submitBranchToolProposal";
      const chunks = [{ choices: [{ delta: { tool_calls: [{ index: 0, id: "call" + calls,
        function: { name, arguments: args.slice(0, 7) } }] } }] },
        { choices: [{ delta: { tool_calls: [{ index: 0, function: { arguments: args.slice(7) } }] },
          finish_reason: "tool_calls" }] }, { choices: [], usage: { prompt_tokens: 20, completion_tokens: 4, cost: 0.001 } }];
      return new Response(chunks.map(c => "data: " + JSON.stringify(c) + "\n\n").join("") + "data: [DONE]\n\n",
        { headers: { "content-type": "text/event-stream" } });
    });
    setBranchCompileCheckForTests(async () => ++compiles === 1 && !ignored
      ? { status: "refused", decision: "compile_failed", diagnostics: ["repair required"], structured: [], ms: 1,
          summary: { pass: false, decision: "compile_failed", errors: 1 } }
      : { status: "accept", ms: 1, allowlistSha256: "a".repeat(64), summary: { pass: true, decision: "accept", errors: 0 } });
    setBranchCompileNet48CheckForTests(async () => ({ status: "accept", ms: 1, allowlistSha256: "a".repeat(64),
      summary: { pass: true, decision: "accept", errors: 0 } }));
    try {
      await createModelRouteAdmin({ grantsDir: dir, env }).set("acme", { choice: "gateway", model });
      const attempt = () => loop["authorBranchInRepo"]("acme", "count blocks", repo,
        { target: "branch", toolName: proposal.name, changeSetId: "test", onOpenAiUsage: usage,
          expectedBaseSha: "a".repeat(40), platformRelease: "test", workspaceContractDigest: "b".repeat(64),
          idempotencyKey: "gateway-test" },
        { held: [], captured: false, grantResolved: false, invocationId: "test" }, [], []);
      await expect(attempt()).rejects.toThrow("without submitting a package");
      const failedStep = usage.mock.calls[0][0].provider_request_id;
      usage.mockClear();
      const result = await attempt();
      expect(failedStep).toMatch(/-1$/);
      expect(usage.mock.calls[0][0].provider_request_id).toMatch(/-1$/);
      expect(usage.mock.calls[0][0].provider_request_id).not.toBe(failedStep);
      expect(result.submission.package_path).toBe("branch-tools/count-blocks");
      expect(compiles).toBe(ignored ? 1 : 2);
      expect(calls).toBe(3);
      expect(usage).toHaveBeenCalledTimes(3);
      expect(usage).toHaveBeenLastCalledWith(expect.objectContaining({
        provider: "gateway", gateway_preset: "openrouter", model, total_cost_usd: 0.001, cost_source: "provider",
      }));
      expect(result.run.telemetry?.total_cost_usd).toBe(0.003);
    } finally {
      request.mockRestore();
      setBranchCompileCheckForTests(null);
      setBranchCompileNet48CheckForTests(null);
    }
  });

  it("enforces staging, tool authority and token limits before Branch mutations", async () => {
    const env = { ...AVAILABLE_ENV, LEAF_STUDIO_PROVIDER_MAX_USD: "5", LEAF_STUDIO_OPENAI_CHAT: "1", STUDIO_OPENAI_KEY_61636D65: SECRET };
    await createModelRouteAdmin({ grantsDir: dir, env }).set("acme", "openai");
    for (const runtime of ["production", "unknown", undefined]) {
      await expect(createBranchRoute(dir, { ...env, LEAF_STANDARD_SERVICES_ENV: runtime })("acme"))
        .rejects.toThrow(TenantProviderConfigError);
    }
    const resolve = createBranchRoute(dir, env);
    expect(await resolve("other")).toBeNull();
    const { runner } = (await resolve("acme"))!;
    const read = vi.fn(() => "repo");
    const submit = vi.fn<BranchAuthorInput["submitBranchToolProposal"]>();
    const observe = vi.fn();
    const input: BranchAuthorInput = {
      description: "draw", systemPrompt: "shared", repoDir: dir, onOpenAiUsage: observe,
      grant: { kind: "api_key", apiKey: "unused" },
      fsTenantRepo: { root: dir, readFile: read, exists: () => true, listDir: () => [] },
      submitBranchToolProposal: submit,
    };
    const request = vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error(SECRET));
    const stream = (name: string, args: unknown, id: string, tokens = 10) => {
      const response = { status: "completed", usage: { input_tokens: tokens, output_tokens: 2 },
        output: [{ type: "function_call", name, call_id: id, arguments: JSON.stringify(args) }] };
      request.mockResolvedValueOnce(new Response("data: " + JSON.stringify({ type: "response.completed", response }) + "\n\n",
        { headers: { "Content-Type": "text/event-stream" } }));
    };
    try {
      await expect(runner({ ...input, budgetUsd: 0.01 })).rejects.toThrow("converse_turn_budget_exhausted");
      expect(request).not.toHaveBeenCalled();
      const claude = runBranchTargetSession({ ...input, budgetUsd: 50 }, { sdkImport: async () => ({
        tool: name => name, createSdkMcpServer: options => options,
        query: () => ({ close() {}, async *[Symbol.asyncIterator]() {
          yield { type: "assistant", message: { model: "claude-sonnet-4-5", usage: { input_tokens: 500001, output_tokens: 2 } } };
        } }),
      }) });
      await expect(claude).rejects.toMatchObject({
        message: "This build exceeded its token limit.", authorCostUsd: 1.500033,
      });
      stream("Bash", {}, "bad");
      await expect(runner(input)).rejects.toThrow("tool denied");
      stream("fs_tenant_repo", { action: "read", path: "a" }, "expensive", 500001);
      await expect(runner(input)).rejects.toThrow("This build exceeded its token limit.");
      expect(observe).toHaveBeenLastCalledWith(expect.objectContaining({ input_tokens: 500001, output_tokens: 2 }));
      expect(read).not.toHaveBeenCalled();
      expect(submit).not.toHaveBeenCalled();
      submit.mockReturnValue({ manifest: {}, files: ["main.csx"], package_digest: "digest" } as
        Awaited<ReturnType<BranchAuthorInput["submitBranchToolProposal"]>>);
      stream("fs_tenant_repo", { action: "read", path: "a" }, "read", 11);
      stream("submitBranchToolProposal", {
        name: "draw", version: "1.0.0", description: "draw", params: {}, returns: {}, capabilities: [],
        hosts: { min_release: 2025, min_host_api: 1 }, timeout_ms: 1000, idempotent: true, main_csx: "return;", lib: {},
      }, "submit", 17);
      const result = await runner(input);
      expect(result.telemetry).toMatchObject({ turns: 2, input_tokens: 28, output_tokens: 4 });
      expect(submit).toHaveBeenCalledOnce();
      expect(JSON.parse(String(request.mock.lastCall?.[1]?.body)).input).toContainEqual({
        type: "function_call_output", call_id: "read", output: expect.stringContaining("repo"),
      });
      for (const [code, category] of [["rate_limit_exceeded", "rate_limited"], ["insufficient_quota", "quota_exhausted"]]) {
        request.mockResolvedValueOnce(Response.json({ error: { code, message: SECRET } }, { status: 429 }));
        const error = await runner(input).catch(e => e);
        expect(carriedFailureCategory(error)).toBe(category);
        expect(String(error)).not.toContain(SECRET);
      }
    } finally {
      request.mockRestore();
    }
  });

  it("isolates OpenAI from Claude grants and requires explicit staging for OpenAI, mini and loopback", async () => {
    const env = { ...AVAILABLE_ENV, LEAF_STUDIO_PROVIDER_MAX_USD: "5", LEAF_STUDIO_OPENAI_CHAT: "1", STUDIO_OPENAI_KEY_61636D65: SECRET };
    const admin = createModelRouteAdmin({ grantsDir: dir, env, fetchImpl: makeFetch(200) });
    await expect(admin.set("other", "openai")).rejects.toThrow(TenantProviderConfigError);
    const route = await admin.set("acme", "openai");
    expect(route.choice).toBe("openai");
    expect(JSON.stringify(route)).not.toContain(SECRET);
    expect(readFileSync(join(dir, "acme.provider.json"), "utf8")).not.toContain(SECRET);
    const tenantRunnerFor = createTenantRunnerFor({ grantsDir: dir, env });
    const adapter = new SpineTurnAdapter({
      oauth: { async getGrant() { throw new Error("unexpected Claude grant"); } },
      appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
      runnerFor: () => { throw new Error("unexpected Claude runner"); }, tenantRunnerFor,
    });
    const request = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({
      model: "gpt-5", status: "completed", usage: { input_tokens: 7, output_tokens: 2 },
      output: [{ type: "message", content: [{ type: "output_text", text: "Hello" }] }],
    }));
    try {
      const turn = {
        tenant_id: "acme", session_id: "sess-1", turn_id: "turn-1",
        drawing_id: "rooftop_demo", text: "hello", messages: [],
      };
      await expect(adapter.runTurn({
        ...turn, credential_grant: { kind: "api_key", api_key: "fake-claude-key" },
      }).next()).rejects.toMatchObject({ status: 409, message: "provider_credential_grant_conflict" });
      expect(request).not.toHaveBeenCalled();
      const events: HarnessTurnEvent[] = [];
      for await (const event of adapter.runTurn(turn)) events.push(event);
      expect(request).toHaveBeenCalledTimes(1);
      const [url, init] = request.mock.calls[0]!;
      expect(url).toBe("https://api.openai.com/v1/responses");
      expect(new Headers(init?.headers).get("authorization")).toBe(`Bearer ${SECRET}`);
      expect(JSON.stringify(events)).not.toContain(SECRET);
      expect(events).toContainEqual(expect.objectContaining({
        type: "turn_usage", data: expect.objectContaining({ provider: "openai", model: "gpt-5" }),
      }));
    } finally {
      request.mockRestore();
    }
    env.LEAF_STUDIO_OPENAI_CHAT = "0";
    await expect(tenantRunnerFor.directChat!("acme")).rejects.toThrow(TenantProviderConfigError);
    env.LEAF_STUDIO_OPENAI_CHAT = "1";
    await admin.set("mini", "local_mini");
    writeFileSync(join(dir, "alias.provider.json"), JSON.stringify({ ...LOCAL_MINI_PRESET, base_url: "https://alias.example" }));
    writeFileSync(join(dir, "loop.provider.json"), JSON.stringify({ ...LOCAL_MINI_PRESET, base_url: "https://127.0.0.1" }));
    for (const deployment of [undefined, "production", "unknown"]) {
      const denied = {
        ...env, LEAF_RUNTIME_ENV: "staging", LEAF_STANDARD_SERVICES_ENV: deployment,
        LEAF_TENANT_PROVIDER_HOSTS: AVAILABLE_ENV.LEAF_TENANT_PROVIDER_HOSTS + ",alias.example,127.0.0.1",
        LEAF_ALLOW_LOOPBACK_LLM: "1",
      };
      const runners = createTenantRunnerFor({ grantsDir: dir, env: denied });
      await expect(runners.directChat!("acme")).rejects.toThrow(TenantProviderConfigError);
      expect(localMiniAvailable(denied)).toBe(false);
      for (const baseUrl of [LOCAL_MINI_PRESET.base_url, "http://localhost:8080"]) {
        expect(() => converseProviderFromEnv({
          ...denied, LEAF_CONVERSE_PROVIDER: "openai", OPENAI_API_KEY: SECRET, OPENAI_BASE_URL: baseUrl,
        })).toThrow("Invalid OPENAI_BASE_URL");
      }
      const grants = new TenantAnthropicGrantProvider(new FakeOAuthGrantProvider(), dir, denied);
      await expect(grants.getGrant("mini")).rejects.toThrow(TenantProviderConfigError);
      await expect(grants.getGrant("alias")).rejects.toThrow("local mini requires staging");
      await expect(grants.getGrant("loop")).rejects.toThrow("loopback not allowed");
    }
    // scripts/start-local.py: LEAF_RUNTIME_ENV=local + explicit opt-in keeps its loopback model.
    expect(loopbackLlmAllowed({ LEAF_RUNTIME_ENV: "local", LEAF_ALLOW_LOOPBACK_LLM: "1" })).toBe(true);
    expect(loopbackLlmAllowed({ LEAF_RUNTIME_ENV: "local" })).toBe(false);
    expect(loopbackLlmAllowed({ LEAF_RUNTIME_ENV: "production", LEAF_ALLOW_LOOPBACK_LLM: "1" })).toBe(false);
  });

  it("probe down makes routedGrant throw TenantProviderUnavailableError; up returns labeled api_key grant", async () => {
    const admin = createModelRouteAdmin({ grantsDir: dir, env: AVAILABLE_ENV, fetchImpl: makeFetch(200) });
    await admin.set("acme", "local_mini");

    const inner: OAuthGrantProvider = {
      async getGrant() { return { kind: "oauth", oauthToken: "inner-oauth-token" }; },
      async acquireGrant() {
        return { grant: { kind: "oauth", oauthToken: "inner-oauth-token" }, account_id: "acct-1", lease_id: "lease-1" };
      },
      async settleGrant() {},
    };

    const downProvider = new TenantAnthropicGrantProvider(inner, dir, AVAILABLE_ENV, {
      probe: async () => "down",
    });
    await expect(downProvider.getGrant("acme")).rejects.toBeInstanceOf(TenantProviderUnavailableError);
    await expect(downProvider.acquireGrant!("acme")).rejects.toBeInstanceOf(TenantProviderUnavailableError);

    const upProvider = new TenantAnthropicGrantProvider(new StandardServicesOAuthGrantProvider(inner), dir, AVAILABLE_ENV, {
      probe: async () => "up",
    });
    expect(await upProvider.getGrant("acme")).toEqual({
      kind: "api_key",
      apiKey: "fake-mini-key-value",
      baseUrl: LOCAL_MINI_PRESET.base_url,
      model: LOCAL_MINI_PRESET.model,
      label: LOCAL_MINI_PRESET.label,
    });
    const lease = await withAuthorStandardServicesAuthority({
      tenant_id: "acme", session_id: "chat", authority_session_id: "chat", authority_turn_id: "live-turn",
    }, async () => {
      const routed = await upProvider.acquireGrant!("acme");
      const runner = new AuthorStandardServicesRunner({
        async run(input) {
          expect(input.standardServicesContext).toBeUndefined();
          throw new Error("reached model");
        },
      }, true);
      const input = {
        description: "Build the confirmed tool", systemPrompt: "", repoDir: dir, grant: routed.grant,
        toolset: {
          fsTenantRepo: { root: dir, readFile: () => "", exists: () => false, listDir: () => [] },
          submitTool(): never { throw new Error("unexpected submit"); },
          async apsTestRun(): Promise<never> { throw new Error("unexpected test"); },
        },
      };
      await expect(runner.run(input)).rejects.toThrow("reached model");
      expect(() => runner.run({ ...input, grant: { ...routed.grant } }))
        .toThrow("standard_services_author_authority_missing");
      return routed;
    });
    expect(lease.grant).toEqual({
      kind: "api_key",
      apiKey: "fake-mini-key-value",
      baseUrl: LOCAL_MINI_PRESET.base_url,
      model: LOCAL_MINI_PRESET.model,
      label: LOCAL_MINI_PRESET.label,
    });

    // Missing key still fails closed with TenantProviderConfigError before probing.
    let probed = false;
    const noKeyProvider = new TenantAnthropicGrantProvider(
      inner,
      dir,
      { LEAF_TENANT_PROVIDER_HOSTS: "llm-mini.leafdesign.ai" },
      { probe: async () => { probed = true; return "up"; } },
    );
    await expect(noKeyProvider.getGrant("acme")).rejects.toBeInstanceOf(TenantProviderConfigError);
    expect(probed).toBe(false);
  });

  it("SpineTurnAdapter yields local_model_unavailable error event and rethrows other grant errors", async () => {
    const adapter = new SpineTurnAdapter({
      oauth: {
        async getGrant() {
          throw new TenantProviderUnavailableError("offline");
        },
      },
      appRun: new FakeAppRunClient(),
      gate: new FakeGateClient(),
      store: new FakeSessionStore(),
      runnerFor: () => ({ async *run() { /* unused */ } }),
    });

    const events: HarnessTurnEvent[] = [];
    for await (const ev of adapter.runTurn({
      tenant_id: "acme",
      session_id: "sess-1",
      turn_id: "turn-1",
      drawing_id: "rooftop_demo",
      text: "hello",
      messages: [],
    })) {
      events.push(ev);
    }

    expect(events).toEqual([
      {
        type: "error",
        data: {
          error: {
            error_code: "local_model_unavailable",
            message: "The local model (Qwen4 on the Mac mini) is offline. Switch this workspace to Claude (API) to keep going.",
          },
          stop_reason: "error",
        },
      },
    ]);

    const rethrowAdapter = new SpineTurnAdapter({
      oauth: {
        async getGrant() {
          throw new Error("boom");
        },
      },
      appRun: new FakeAppRunClient(),
      gate: new FakeGateClient(),
      store: new FakeSessionStore(),
      runnerFor: () => ({ async *run() { /* unused */ } }),
    });

    await expect(async () => {
      for await (const _ev of rethrowAdapter.runTurn({
        tenant_id: "acme",
        session_id: "sess-2",
        turn_id: "turn-2",
        drawing_id: "rooftop_demo",
        text: "hello",
        messages: [],
      })) { /* drain */ }
    }).rejects.toThrow("boom");
  });

  it("stamps turn_usage: the tenant route is authoritative, default Claude only fills unset fields", async () => {
    const runWithGrant = async (
      grant: AgentGrant,
      usageData: Record<string, unknown>,
      withTenantRunner = false,
    ): Promise<HarnessTurnEvent[]> => {
      const adapter = new SpineTurnAdapter({
        oauth: {
          async getGrant() { return grant; },
          async acquireGrant(): Promise<GrantLease> {
            return { grant, account_id: "acct-1", lease_id: "lease-1" };
          },
          async settleGrant() {},
        },
        appRun: new FakeAppRunClient(),
        gate: new FakeGateClient(),
        store: new FakeSessionStore(),
        runnerFor: () => ({
          async *run() {
            yield { type: "usage", usage: usageData };
            yield { type: "done", stopReason: "end_turn", sdkSessionId: "sdk-1" };
          },
        }),
        ...(withTenantRunner
          ? {
              tenantRunnerFor: async () => ({
                secrets: [],
                runner: {
                  async *run() {
                    yield {
                      type: "usage",
                      usage: { cost_tokens: 15, provider: "openai_compatible", provider_label: "local openai" },
                    };
                    yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
                  },
                },
              }),
            }
          : {}),
      });

      const out: HarnessTurnEvent[] = [];
      for await (const ev of adapter.runTurn({
        tenant_id: "acme",
        session_id: "sess-stamp",
        turn_id: "turn-stamp",
        drawing_id: "rooftop_demo",
        text: "hello",
        messages: [],
      })) {
        out.push(ev);
      }
      return out;
    };

    const tenantEvents = await runWithGrant(
      {
        kind: "api_key",
        apiKey: "sk-local",
        baseUrl: LOCAL_MINI_PRESET.base_url,
        model: LOCAL_MINI_PRESET.model,
        label: LOCAL_MINI_PRESET.label,
      },
      { cost_tokens: 42, models: ["claude-sonnet-5-5"] },
    );
    expect(tenantEvents.find(e => e.type === "turn_usage")?.data).toEqual({
      cost_tokens: 42,
      provider: "anthropic_compatible",
      provider_label: "local on Mac mini",
      models: ["qwen4-35b-a3b"],
    });

    const claudeEvents = await runWithGrant(
      { kind: "oauth", oauthToken: "oauth-tok" },
      { cost_tokens: 20, models: ["claude-sonnet-4-5"] },
    );
    expect(claudeEvents.find(e => e.type === "turn_usage")?.data).toEqual({
      cost_tokens: 20,
      models: ["claude-sonnet-4-5"],
      provider: "anthropic",
      provider_label: "API",
      resolved_grant_kind: "oauth",
      resolved_grant_source: "tenant_linked",
    });

    const openaiEvents = await runWithGrant(
      { kind: "oauth", oauthToken: "oauth-tok" },
      {},
      true,
    );
    expect(openaiEvents.find(e => e.type === "turn_usage")?.data).toEqual({
      cost_tokens: 15,
      provider: "openai_compatible",
      provider_label: "local openai",
    });
  });
});

describe("compatible Branch authoring", () => {
  async function capture(description: string, baseUrl?: string, target?: BranchAuthorInput["target"]) {
    let prompt: unknown;
    const sdk: BranchAuthorSdk = {
      tool: name => name,
      createSdkMcpServer: options => options,
      query({ options }) {
        prompt = options.systemPrompt;
        throw new Error("capture only");
      },
    };
    await expect(runBranchTargetSession({
      description, target, systemPrompt: "shared prefix", repoDir: process.cwd(),
      grant: { kind: "api_key", apiKey: "fake-key", baseUrl, model: "arbitrary-model" },
      fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
      submitBranchToolProposal() { throw new Error("unexpected submission"); },
    }, { sdkImport: async () => sdk })).rejects.toThrow();
    expect(typeof prompt).toBe("string");
    return prompt as string;
  }

  it("returns setback area without drawing an unrequested label", async () => {
    const description = "Build a reusable AutoCAD C# tool. Find the single closed roof outline on ROOF and draw its inward setback on PV-SETBACK without changing the original. "
      + "Return total area. Use the vetted Leaf_Setback helper inside one transaction. Give me one editable numeric input named setback with default 5. "
      + "Let the helper validate the distance and geometry, including zero. Support concave roofs and split results.";
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw new Error("general route"); });
    const input: BranchAuthorInput = {
      description, toolName: "roof-inset", systemPrompt: "", repoDir: process.cwd(),
      grant: { kind: "api_key", apiKey: "fake-key" },
      fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"], submitBranchToolProposal: submit,
    };
    const result = await runBranchTargetSession(input, { sdkImport });
    expect(result.telemetry?.turns).toBe(0);
    expect(sdkImport).not.toHaveBeenCalled();
    const proposal = submit.mock.calls[0][0];
    expect(proposal.name).toBe("roof-inset");
    const unnamed = vi.fn();
    await runBranchTargetSession({ ...input, toolName: undefined, submitBranchToolProposal: unnamed }, { sdkImport });
    expect(unnamed.mock.calls[0][0].name).toBe("roof-setback-area");
    expect(proposal.params.properties.setback.default).toBe(5);
    expect(proposal.main_csx).toContain("Leaf_Setback(");
    expect(proposal.main_csx).not.toMatch(/Leaf_(Label|Add|Text)|DBText|MText/);
    expect(proposal.returns.required).toEqual(["area"]);
    for (const extra of [
      { description: description + " Label each piece." },
      { description: description.replace("PV-SETBACK", "OTHER") },
      { description: description.replace("default 5", "default 0") },
      { revision: { packagePath: "branch-tools/roof-inset", version: "1.0.0" } },
    ]) {
      await expect(runBranchTargetSession({ ...input, ...extra }, { sdkImport })).rejects.toThrow("general route");
    }
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("assembles fixed-size numbered roof panels before asking a model for code", async () => {
    const description = "Build a reusable AutoCAD C# tool. Place 4 by 2 solar modules in a rectangular rooftop array "
      + "inside the single closed axis-aligned ROOF outline. Leave a setback of 3 drawing units on every side. "
      + "Draw the modules on PV from the lower left in rows. Label each module in placement order starting at 1 "
      + "and report the count. Leave the source outline unchanged.";
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw new Error("general route"); });
    const input: BranchAuthorInput = {
      description, toolName: "pv-modules", systemPrompt: "", repoDir: process.cwd(),
      grant: { kind: "api_key", apiKey: "fake-key" },
      fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"], submitBranchToolProposal: submit,
    };
    const result = await runBranchTargetSession(input, { sdkImport });
    expect(result.telemetry?.turns).toBe(0);
    expect(sdkImport).not.toHaveBeenCalled();
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({
      name: "pv-modules", idempotent: false, main_csx: expect.stringContaining("Leaf_RectGrid("),
    }));
    const grid = submit.mock.calls[0][0];
    expect(grid.params.properties).toMatchObject({
      width: { default: 4, minimum: 0, exclusiveMinimum: 0 },
      height: { default: 2, minimum: 0, exclusiveMinimum: 0 },
      setback: { default: 3, minimum: 0 },
    });
    expect(grid.main_csx).toContain("i < cells.Count");
    expect(grid.params.properties).not.toHaveProperty("gap");
    for (const gap of [0, 0.5, 1]) {
      submit.mockClear();
      const spaced = await runBranchTargetSession({
        ...input, description: description.replace("4 by 2", "4\u00d72") + " Leave a uniform gap of " + gap + " drawing units between panels.",
      }, { sdkImport });
      expect(spaced.telemetry?.turns).toBe(0);
      const proposal = submit.mock.calls[0][0];
      const { files } = prepareBranchPackage(withLeafStdProposal(proposal), "test");
      const param = JSON.parse(files["tool.json"]).params.properties.gap;
      expect(param.minimum).toBe(0);
      expect(param).not.toHaveProperty("exclusiveMinimum");
      expect(param.default).toBe(Number.isInteger(gap) ? gap : undefined);
      expect(param.description).toBe(Number.isInteger(gap) ? undefined : `Leave blank to use ${gap}.`);
      expect(proposal.main_csx).toContain('Leaf_Num("gap", ' + gap + 'd)');
      expect(proposal.main_csx).toContain('inset, width, height, 1000, gap)');
      expect(proposal.main_csx).toContain("Leaf_Rect(p.X, p.Y, width, height)");
    }
    for (const extra of [
      { description: description + " Gap of 1. Gap of 2." },
      { description: description + " Gap of 1 between rows only." },
      { description: description + " Gap of -1." },
      { revision: { packagePath: "branch-tools/pv-modules", version: "1.0.0" } },
      { target: "revit" as const }, { description: description + " Avoid skylights." },
      { description: description.replace("4 by 2", "4 columns and 2 rows of") },
    ]) {
      await expect(runBranchTargetSession({ ...input, ...extra }, { sdkImport })).rejects.toThrow("general route");
    }
    expect(submit).toHaveBeenCalledTimes(1);

    // The manifest accepts only safe integers. Fractional defaults must reach Leaf_Num intact.
    for (const [width, height, setback, defaults] of [
      [2.5, 3, 0.75, { height: 3 }],
      [2, 3.5, 1, { width: 2, setback: 1 }],
      [4, 2, 0, { width: 4, height: 2, setback: 0 }],
      [1.25, 2.75, 0.5, {}],
    ] as const) {
      submit.mockClear();
      const request = description.replace("4 by 2", `${width} by ${height}`).replace("of 3", `of ${setback}`);
      await runBranchTargetSession({ ...input, description: request }, { sdkImport });
      expect(submit).toHaveBeenCalledTimes(1);
      const { files } = prepareBranchPackage(withLeafStdProposal(submit.mock.calls[0][0]), "test");
      const params = JSON.parse(files["tool.json"]).params;
      expect(params.required).toEqual([]);
      const visible: Record<string, unknown> = {};
      for (const [key, value] of Object.entries({ width, height, setback })) {
        const property = params.properties[key];
        expect(property.type).toBe("number");
        if ("default" in property) visible[key] = property.default;
        expect(files["main.csx"]).toContain(`Leaf_Num("${key}", ${value}d)`);
      }
      expect(visible).toEqual(defaults);
    }
  });

  it("selects a static boundary example without copying tenant content", async () => {
    const prompt = await capture("tenant-private Polyline2d", "https://llm-mini.leafdesign.ai");
    expect(prompt).toMatch(/^shared prefix\s+Branch submission checklist/);
    expect(prompt).toContain("LegacyLength");
    expect(prompt).not.toContain("two bulged arcs");
    expect(await capture("polyline area", "http://127.0.0.1:8080")).toContain("two bulged arcs");
    expect(prompt).not.toMatch(/tenant-private|fake-key/);
    expect(await capture("report legacy polylines", "http://127.0.0.1:8080")).toBe(prompt);
  });

  it("omits geometry for unrelated requests and leaves the default route alone", async () => {
    const prompt = await capture("count blocks", "http://127.0.0.1:8080");
    expect(prompt).toContain("Branch submission checklist");
    expect(prompt).not.toContain("LegacyLength");
    expect(await capture("legacy polylines")).toBe("shared prefix");
  });

  it("selects a grid reference only for rectangular roof layout requests", async () => {
    const url = "http://127.0.0.1:8080";
    const grid = await capture("Fit panels in a grid on one rectangular roof", url);
    expect(grid).toContain("Leaf_RectGrid");
    expect(grid).toContain("width, height, maxCells, gap");
    expect(grid).toContain("Module dimensions are not row and column counts");
    expect(grid).toContain("place every returned cell");
    expect(grid).not.toContain("LegacyLength");
    expect(await capture("Place solar modules in a rectangular rooftop array", url)).toContain("Leaf_RectGrid");
    expect(await capture("count panels on a roof", url)).not.toContain("Leaf_RectGrid");
    expect(await capture("read area of a rectangular roof", url)).not.toContain("Leaf_RectGrid");
    expect(await capture("fit panels on a rectangular roof")).toBe("shared prefix");
  });

  it.each(["archicad", "revit"] as const)("leaves %s alone", async target => {
    expect(await capture("polylines", "http://127.0.0.1:8080", target)).not.toContain("Branch submission checklist");
  });
});

it("checks literal grid inputs across libraries and leaves indirect access to runtime checks", () => {
  const params = { properties: { width: { type: "number" } } };
  const code = "var cells = Leaf_RectGrid(tr, ms, \"ROOF\", 3, 4, 2);";
  const check = (source: string) => checkGridInputs(params, withLeafStd({ "main.csx": code, "lib/settings.csx": source }));
  expect(() => check("var width = 4;")).toThrow('Leaf_Num("width", fallback)');
  for (const ignored of [
    '// Leaf_Num("width", 4)\nvar width = 4;',
    '/* Ctx.Args and Leaf_Num(name, 4) */ var width = 4;',
    'var note = "Use Ctx.Args"; var width = 4;',
    'var note = "Args"; var width = 4;',
    'var note = @"See // Leaf_Num(""width"", 4)";',
  ]) expect(() => check(ignored)).toThrow('Leaf_Num("width", fallback)');
  for (const valid of [
    'var url = "https://leafdesign.ai"; var width = Leaf_Num("width", 4);',
    'var width = Leaf_Num(/* setting */ "width", 4);',
    'var width = Leaf_Num(@"width", 4);',
    'var width = Leaf_Num("width", 4); // Ctx.Args',
  ]) expect(() => check(valid)).not.toThrow();
  for (const prose of ['// Leaf_Grid(1, 2)', 'return "Leaf_RectGrid(";'])
    expect(() => checkGridInputs(params, withLeafStd({ "main.csx": prose }))).not.toThrow();
  for (const read of ['Leaf_Num("width", 4)', 'Leaf_Num(name, 4)', 'Ctx.Args.Value<double>("width")', 'Read(Ctx)'])
    expect(() => check(read)).not.toThrow();
  expect(() => checkGridInputs(params, withLeafStd({ "main.csx": "return 4;" }))).not.toThrow();
});

it("returns the requested input names when a model changes the roof controls to snake case", () => {
  const fixture = { request: "Fill the single axis-aligned rectangular boundary on ROOF with complete solar modules. Expose moduleWidth, moduleHeight, gap and setback as inputs. Start at the lower-left usable corner and place as many complete rows and columns as fit. Draw closed outlines on PV-MODULES, preserve the roof, and return rows, cols and placed." };
  const fields = { module_width: { type: "number" }, module_height: { type: "number" } };
  const check = (text: string) => checkGridInputs({ properties: fields }, {}, text);
  expect(() => check(fixture.request)).toThrow(/moduleWidth.*moduleHeight/);
  const oldGrid = withLeafStd({ "main.csx": "Leaf_RectGrid(tr, ms, layer, inset, pitchX, pitchY, limit);" });
  const spaced = { properties: { ...fields, gap: { type: "number" } } };
  expect(() => checkGridInputs(spaced, oldGrid, fixture.request))
    .toThrow(/moduleWidth.*width, height, maxCells, gap.*moduleHeight/);
  expect(() => checkGridInputs(spaced, oldGrid, fixture.request.replace("gap and ", "")))
    .not.toThrow(/Check spacing/);
  expect(() => checkGridInputs(spaced, {}, fixture.request)).not.toThrow(/Check spacing/);
  expect(() => check("Expose module width and module height as inputs.")).not.toThrow();
  expect(() => check("Expose module_width and module_height as inputs.")).not.toThrow();
  expect(() => checkGridInputs({ properties: { moduleWidth: {}, moduleHeight: {} } }, {}, fixture.request)).not.toThrow();
});

describe("Archicad recipe selection", () => {
  const description = "Build an Archicad tool that counts selected elements by type.";
  const input: BranchAuthorInput = {
    target: "archicad", description, toolName: "selected-types", repoDir: process.cwd(), systemPrompt: "",
    grant: {kind:"api_key", apiKey:"unused"}, fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
    submitBranchToolProposal: vi.fn(),
  };

  it("uses the normal Archicad package validator and honors the approved name without calling a model", async () => {
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const r = await runBranchTargetSession({...input,submitBranchToolProposal:submit},{sdkImport});
    expect(submit).toHaveBeenCalledTimes(1);
    expect(sdkImport).not.toHaveBeenCalled();
    expect(r.telemetry).toMatchObject({turns:0,output_tokens:0,input_tokens:0});
    const p=prepareBoundBranchPackage(submit.mock.calls[0][0],"selection-test",new Date(),input.toolName,"archicad");
    expect(p.manifest.capabilities).toEqual(["drawing.read"]);
    expect(p.files["main.csx"]).toContain("Ctx.Ac.GetSelection()");
    expect(p.files["main.csx"]).not.toMatch(/Ctx\.Ac\.(Delete|Move|Create)/);
  });

  it("preserves the source path, not model-invented vertices or converted lengths", async () => {
    const description="Create an Archicad route plugin. Count 175 cm stock per segment. Markers every 25 cm. From (-3, 2) via (1, 2) then (1, 5) to (2, 5) in meters.";
    const original="Build an Archicad plugin to measure a route through [[-3,2],[1,2],[1,5],[2,5]] in metres with markers every 250 mm and count 1750 mm stock lengths per segment.";
    const args={target:"archicad",description:original.replace("[1,2]","[1,8]")};
    const turn={studioDirect:true,planMode:false,selectionRequest:description};
    expect(selectionBuild({sessionId:"s",tenantId:"t",text:description,
      contextPacket:{classifier_hint:{target:"archicad"},inline_authoring:{studio_direct:true}}})).toBe(true);
    const restored=preserveSelectionRequest(args,turn);
    expect(restored.description).toBe(description);
    expect(selectionProposal(String(restored.description))).toEqual(selectionProposal(original));
    const submit=vi.fn();
    const sdkImport=vi.fn(async ():Promise<BranchAuthorSdk>=>{throw Error("unexpected model call");});
    const result=await runBranchTargetSession({...input,description,submitBranchToolProposal:submit},{sdkImport});
    expect(result.telemetry).toMatchObject({output_tokens:0});
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg=prepareBoundBranchPackage(submit.mock.calls[0][0],"source-path",new Date(),input.toolName,"archicad");
    expect(pkg.files["main.csx"]).toEqual(selectionProposal(original)!.main_csx);
    expect(pkg.manifest.capabilities).toEqual([]);
    for(const bad of [description+" Draw markers.",description.replace("25 cm","0.1 mm"),
      description.replace(" in meters",""),description+" Markers every 3 m.",description.replace("via","except")]){
      expect(selectionProposal(bad)).toBeUndefined();
      expect(preserveSelectionRequest(args,{...turn,selectionRequest:bad})).toBe(args);
    }
  });

  it("validates explicit closed geometry before selecting a read-only recipe",()=>{
    const triangle="Make an Archicad path tool. Close a triangle from (0,0) through (2,0) and (2,3) back to the start. All coordinates in metres. Put markers at 50 cm intervals.";
    expect(selectionProposal(triangle)).toEqual(selectionProposal("Build an Archicad plugin to measure a route through [[0,0],[2,0],[2,3],[0,0]] in metres with markers every 500 mm."));
    for(const bad of [triangle.replace("(2,3)","(5,0)"),triangle.replace(" back to the start",""),
      triangle.replace("(2,3)","(2,3) then (0,1)")]) expect(selectionProposal(bad)).toBeUndefined();
  });

  it("checks all grid clauses including explicit units, margins and multiple exclusions",()=>{
    const grid="Create an Archicad grid preview. Site 10 m wide and 7 m deep. Gap 20 mm, edge margin 10 cm. Tile size 75 cm by 500 mm. Add 8% spare. Exclude a rectangle from (2, 1) to (3, 2) metres. Shift alternate rows by 25 cm. Exclude a rectangle from (6,2) to (7,3) metres.";
    const reference="Build an Archicad plugin to preview a 10 m by 7 m grid with 750 mm by 500 mm tiles, 100 mm margins, 20 mm gaps, stagger alternate rows by 250 mm, exclude [[2,1,3,2],[6,2,7,3]], add 8% spare.";
    expect(selectionProposal(reference)).toBeDefined();
    expect(selectionProposal(grid)).toEqual(selectionProposal(reference));
    for(const bad of [grid+" Draw them.",grid+" Add 9% spare.",grid.replace("25 cm","90 cm"),
      grid.replace("20 mm","0.01 cm"),grid.replace("20 mm","20"),grid.replace("10 cm","-1 cm"),
      grid.replace("7,3","11,3"),grid.replace("Gap 20 mm, ",""),grid.replace("10 m","10 ft")])
      expect(selectionProposal(bad)).toBeUndefined();
  });

  it("builds a read-only Archicad staggered grid from a complete request", async () => {
    const description = "Build an Archicad plugin to preview a 7 m by 5 m grid with 2 m by 1 m tiles, 0.5 m margins, 0 mm gaps, stagger alternate rows by 1 m, exclude [[0.5,0.5,1,1],[0.6,0.6,1,1]], add 10% spare.";
    expect(selectionBuild({ sessionId:"s", tenantId:"t", text:description,
      contextPacket:{ classifier_hint:{target:"archicad"}, inline_authoring:{studio_direct:true} } })).toBe(true);
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const turn = { studioDirect: true, planMode: false, selectionRequest: description };
    const args = { mode: "build", target: "archicad", description: "Summarize selection" };
    expect(preserveSelectionRequest(args, turn).description).toBe(description);
    const result = await runBranchTargetSession({ ...input, description, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "grid-test", new Date(), input.toolName, "archicad");
    expect(pkg.manifest.capabilities).toEqual([]);
    expect(pkg.files["main.csx"]).not.toContain("Ctx.Ac");
    expect(pkg.manifest.params).toMatchObject({ properties: {
      shift_mm: { default: 1000 }, spare_percent: { default: 10 },
    } });
    expect(preserveSelectionRequest(args, { ...turn, selectionRequest: description + " Draw walls." })).toBe(args);
    expect(preserveSelectionRequest(args, { ...turn, planMode: true })).toBe(args);
  });

  it("builds a read-only Archicad route takeoff from a complete request", async () => {
    const description = "Build an Archicad plugin to measure a route through [[1,2],[5,2],[5,5]] in metres with markers every 1.5 m and count 2 m stock lengths per segment.";
    expect(selectionBuild({ sessionId:"s", tenantId:"t", text:description,
      contextPacket:{ classifier_hint:{target:"archicad"}, inline_authoring:{studio_direct:true} } })).toBe(true);
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const turn = { studioDirect: true, planMode: false, selectionRequest: description };
    const args = { mode: "build", target: "archicad", description: "Summarize selection" };
    expect(preserveSelectionRequest(args, turn).description).toBe(description);
    const result = await runBranchTargetSession({ ...input, description, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "route-test", new Date(), input.toolName, "archicad");
    expect(pkg.manifest.capabilities).toEqual([]);
    expect(pkg.files["main.csx"]).not.toContain("Ctx.Ac");
    expect(pkg.manifest.params).toMatchObject({ properties: {
      step_mm: { default: 1500 }, stock_mm: { default: 2000 },
    } });
    expect(preserveSelectionRequest(args, { ...turn, selectionRequest: description + " Draw walls." })).toBe(args);
    expect(preserveSelectionRequest(args, { ...turn, planMode: true })).toBe(args);
  });

  it("builds an editable Archicad solar package only for the standalone request", async () => {
    const description = "Build an editable Archicad solar panel layout tool using Studio R06 v1. Metres, origin at lower left. Site 8 by 6, all edge setbacks 1. Panel footprint 1 by 2, clear gaps X 0 and Y 0, 425 W DC each. Start at the inset lower left. Fill rows in increasing Y, then columns in increasing X. Keep full panels inside the inset. Skip positive-area overlap with any [left,bottom,right,top] exclusion [[2,0,3,6],[2,1,4,3],[3.1,1.1,3.2,1.2]]. Allow edge contact. Check 9 panels, 3 skipped, 3.825 kW DC. Preview only. Do not change the drawing.";
    const natural = "Build an Archicad plugin to preview a solar panel layout on a 20 m by 12 m site with 1 m setbacks, 1 m by 2 m panels rated at 450 W, 50 mm column gaps and 500 mm row gaps.";
    expect(selectionBuild({ sessionId:"s", tenantId:"t", text:natural,
      contextPacket:{ classifier_hint:{target:"archicad"}, inline_authoring:{studio_direct:true} } })).toBe(true);
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const turn = { studioDirect: true, planMode: false, selectionRequest: description };
    const args = { mode: "build", target: "archicad", description: "Summarize selection" };
    expect(preserveSelectionRequest(args, turn).description).toBe(description);
    const result = await runBranchTargetSession({ ...input, description, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "solar-test", new Date(), input.toolName, "archicad");
    expect(pkg.manifest.capabilities).toEqual([]);
    expect(pkg.files["main.csx"]).not.toContain("Ctx.Ac");
    expect(pkg.manifest.params).toMatchObject({ properties: {
      panel_width_mm: { default: 1000 }, watts: { default: 425 },
    } });
    const plain = await runBranchTargetSession({ ...input, description:natural, submitBranchToolProposal:submit }, { sdkImport });
    expect(plain.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    expect(submit.mock.calls[1][0].params.properties.gap_x_mm.default).toBe(50);
    expect(preserveSelectionRequest(args, { ...turn, selectionRequest: description + " Add walls." })).toBe(args);
  });

  it("builds an editable Archicad wall package only for the standalone request", async () => {
    const description = "Build an editable Archicad wall run using Studio R04 v1. All dimensions are in metres. Open path. Leave the ends separate. Ordered XY points [[0,0],[3,0],[3,4],[0,4]]. Height 3, thickness 0.2. Preview 3 straight walls. Require explicit approval before calling CreateWalls on a review copy.";
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const turn = { studioDirect: true, planMode: false, selectionRequest: description };
    const args = { mode: "build", target: "archicad", description: "Summarize selection" };
    expect(preserveSelectionRequest(args, turn).description).toBe(description);
    const result = await runBranchTargetSession({ ...input, description, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "wall-test", new Date(), input.toolName, "archicad");
    expect(pkg.manifest.capabilities).toEqual(["drawing.read", "drawing.write"]);
    expect(pkg.files["main.csx"]).toContain("Ctx.Ac.CreateWalls");
    expect(pkg.manifest.params).toMatchObject({ properties: {
      height_mm: { default: 3000 }, thickness_mm: { default: 200 }, draw_on_review_copy: { default: false },
    } });
    expect(preserveSelectionRequest(args, { ...turn, selectionRequest: description + " Add walls." })).toBe(args);
  });

  it("builds an editable Archicad slab package only for the standalone request", async () => {
    const description = "Build an editable Archicad slab array tool using Studio R02 v1. All dimensions are in metres. Boundary from (0,0) to (12,8). Start each slab at its lower left, beginning at (1,1). Size 2 by 1, pitch X 3, pitch Y 2, thickness 0.2, level 0. Keep full footprints inside the boundary. Enumerate rows then columns in increasing Y then X. Skip positive-area overlap with opening [left,bottom,right,top] [4.5,3.25,5.5,3.75]. Edge contact is allowed. Check the defaults against 15 slabs, 1 skipped and 30 square metres before writing. Use Leaf.Archicad.Pt and CreateSlabs(outlines, level, thickness) with closed outlines. Preview first. Require approval before changes.";
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const turn = { studioDirect: true, planMode: false, selectionRequest: description };
    const args = { mode: "build", target: "archicad", description: "Summarize selection" };
    expect(preserveSelectionRequest(args, turn).description).toBe(description);
    const result = await runBranchTargetSession({ ...input, description, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "slab-test", new Date(), input.toolName, "archicad");
    expect(pkg.manifest.capabilities).toEqual(["drawing.read", "drawing.write"]);
    expect(pkg.files["main.csx"]).toContain("Ctx.Ac.CreateSlabs");
    expect(pkg.manifest.params).toMatchObject({ properties: {
      pitchX_mm: { default: 3000 }, thickness_mm: { default: 200 }, draw_on_review_copy: { default: false },
    } });
    expect(preserveSelectionRequest(args, { ...turn, selectionRequest: description + " Add walls." })).toBe(args);
  });

  it("builds a read-only Archicad clash package only for the standalone request", async () => {
    const description = "Check selected elements for possible clashes using 3D bounding boxes.";
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const turn = { studioDirect: true, planMode: false, selectionRequest: description };
    const args = { mode: "build", target: "archicad", description: "Summarize selection" };
    expect(preserveSelectionRequest(args, turn).description).toBe(description);
    const result = await runBranchTargetSession({ ...input, description, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "clash-test", new Date(), input.toolName, "archicad");
    expect(pkg.manifest.capabilities).toEqual(["drawing.read"]);
    const source = pkg.files["main.csx"];
    expect(source).toContain("Ctx.Ac.GetSelectionDetails(batch)");
    expect(source).not.toMatch(/Ctx[.]Ac[.](Delete|Move|Create)/);
    for (const other of ["Do not " + description, description + " Remove duplicates."]) {
      expect(selectionProposal(other)).toBeUndefined();
      expect(preserveSelectionRequest(args, { ...turn, selectionRequest: other })).toBe(args);
    }
  });

  it("R05 exposes only aggregate schedule fields and reconciles batches on the emulator host", () => {
    const proposal = selectionProposal("Create a quantity schedule of selected elements by type.")!;
    const {main_csx, lib, ...manifest} = proposal;
    expect(lib).toEqual({});
    expect(manifest.capabilities).toEqual(["drawing.read"]);
    expect(manifest.returns).toMatchObject({
      additionalProperties: false,
      required: ["selected", "skipped", "reported", "rows"],
      properties: { rows: { items: { additionalProperties: false,
        required: ["row_id", "element_type", "quantity"] } } },
    });
    expect(main_csx).toContain("return new { selected = ids.Length, skipped, reported, rows };");
    const compiler = process.env.LEAF_ARCHICAD_COMPILE_BIN;
    if (!compiler) return;
    const elements = Array.from({length: 103}, (_, i) => ({
      elementId: {guid: "aa123456-7890-4000-8000-" + String(i + 1).padStart(12, "0")},
      type: i % 2 ? "Slab" : "Wall", mark: "private mark", details: {owner: "private name"},
    }));
    const dir = mkdtempSync(join(tmpdir(), "studio-schedule-"));
    try {
      function put(name: string, data: unknown) {
        const path = join(dir, name);
        writeFileSync(path, typeof data === "string" ? data : JSON.stringify(data));
        return path;
      }
      put("main.csx", main_csx);
      put("tool.json", manifest);
      const seed = put("seed.json", {archicad: {version: 1, elements, coveredTypes: ["Slab","Wall"],
        selectedIds: elements.slice(0,101).map(e => e.elementId.guid).reverse()}});
      const result = JSON.parse(execFileSync(compiler,
        ["run", dir, put("args.json", {}), "--seed", seed, "--emulate"],
        {encoding:"utf8", windowsHide:true, timeout:30000}));
      expect(result).toMatchObject({ok:true, decision:"compiled", mode:"emulate", non_read_calls:0});
      expect(result.returned).toEqual({selected:101, reported:101, skipped:0, rows:[
        {row_id:"type:Slab", element_type:"Slab", quantity:50},
        {row_id:"type:Wall", element_type:"Wall", quantity:51},
      ]});
    } finally {
      rmSync(dir, {recursive:true, force:true});
    }
  }, 35000);

  it("builds a read-only schedule with reconciled totals and no raw properties", async () => {
    const description = "Create a quantity schedule of selected elements by type.";
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const turn = { studioDirect: true, planMode: false, selectionRequest: description };
    const args = { mode: "build", target: "archicad", description: "Summarize selection" };
    expect(preserveSelectionRequest(args, turn).description).toBe(description);
    const result = await runBranchTargetSession({ ...input, description, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ output_tokens: 0 });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "schedule-test", new Date(), input.toolName, "archicad");
    expect(pkg.manifest.capabilities).toEqual(["drawing.read"]);
    const source = pkg.files["main.csx"];
    expect(source).toContain("TryGetValue<string>");
    expect(source).toContain("reported + skipped != ids.Length");
    expect(source).toContain('row_id = "type:" + pair.Key');
    expect(source).not.toContain('row["type"]?.ToString()');
    expect(source).not.toContain('row["details"]');
    for (const other of [description + " Include owner names.", "Do not " + description, description.replace(".", "?")]) {
      expect(selectionProposal(other)).toBeUndefined();
      expect(preserveSelectionRequest(args, { ...turn, selectionRequest: other })).toBe(args);
    }
  });

  it("does not report completion when the compile gate rejects", async () => {
    await expect(runBranchTargetSession({...input,submitBranchToolProposal:()=>{throw Error("compile refused");}},{})).rejects.toThrow(/compile refused/);
  });

  it("leaves edits, unsupported hosts, extra requirements and questions to the normal author",async()=>{
    for(const extra of [{target:"branch" as const},{target:"revit" as const},{revision:{version:"1.0.0",packagePath:"old"}},
      {description:"Count selected elements by type and export CSV"},{description:"Can you count selected elements by type?"}]){
      const sdkImport=vi.fn(async ():Promise<BranchAuthorSdk>=>{throw Error("general route");});
      await expect(runBranchTargetSession({...input,...extra},{sdkImport})).rejects.toThrow();
      expect(sdkImport).toHaveBeenCalledOnce();
    }
    expect(selectionProposal("Do not count selected elements by type")).toBeUndefined();
  });

  it("preserves the Studio card through a paraphrased new build only",()=>{
    const turn = { studioDirect:true, planMode:false, selectionRequest:"Count selected elements by type." };
    const args = { target:"archicad", mode:"build", description:"Make an object summary" };
    const restored = preserveSelectionRequest(args,turn);
    expect(restored).toEqual({...args,description:turn.selectionRequest});
    expect(selectionProposal(String(restored.description))?.capabilities).toEqual(["drawing.read"]);
    for (const change of [{planMode:true},{studioDirect:false},{selectionRequest:turn.selectionRequest+" Export CSV."}])
      expect(preserveSelectionRequest(args,{...turn,...change})).toBe(args);
    for (const change of [{mode:"one_off"},{target:"branch"},{target:"revit"},{description:" "},
      {target_tool_name:"existing"},{plan_confirmation_id:"approved"}]) {
      const other = {...args,...change};
      expect(preserveSelectionRequest(other,turn)).toBe(other);
    }
  });

  it("retrieves slab readback fields without leaking request data or suggesting a second write",()=>{
    const guide=archicadGuide("Inspect slab thickness and area for PRIVATE_SITE");
    expect(guide).toContain('row["details"]?["polygonOutline"]');
    expect(guide).toContain("details.holes");
    expect(guide).toContain("details.zCoordinate");
    expect(guide).toContain("Do not repeat a write");
    expect(guide).not.toMatch(/PRIVATE_SITE|CreateSlabs/);
    for(const task of ["GetDetails", "element details", "report selected objects", "slab grid"]) {
      expect(archicadGuide(task)).toContain("Never return raw nodes");
    }
    expect(archicadGuide("Inspect wall elevation")).not.toContain("polygonOutline");
  });

  it("only retrieves relevant static guidance",()=>{
    expect(archicadGuide("Show walls on level 1")).toBe("");
    expect(archicadGuide("Count the selection grouped by layer MY_PRIVATE_LAYER")).not.toContain("MY_PRIVATE_LAYER");
    expect(archicadGuide("Count the selection grouped by layer")).toContain("GetDetails");
    expect(archicadGuide("Build a slab grid with a service opening")).toContain("full footprints");
  });
});

describe("bounded author repository tools",()=>{
  const repo={root:".",readFile:()=> "abc",listDir:()=>["one","two"],exists:()=>true};
  const bytes=(text:string)=>Buffer.byteLength(JSON.stringify(text));
  it("preserves small replies and pages escaped source without losing Unicode",()=>{
    const source='\u{1F333}"\\\n'.repeat(900);
    const read=repositoryReader({...repo,readFile:path=>path==="big"?source:"abc"},true);
    expect(read("read","a")).toBe("abc");
    expect(read("list",".")).toBe('["one","two"]');
    let cursor: string|null=null;
    let combined="";
    do {
      const text=read("read","big",cursor);
      expect(bytes(text)).toBeLessThanOrEqual(8192);
      const page=JSON.parse(text);
      expect(page.partial).toBe(true);
      expect(page.offset).toBe(combined.length);
      expect(page.data).not.toMatch(/[\uD800-\uDBFF]$/);
      combined+=page.data;
      cursor=page.next_cursor;
    } while(cursor!==null);
    expect(combined).toBe(source);
  });

  it("rejects changed, mismatched and unknown pages before returning data",()=>{
    const readFile=vi.fn(()=>"a".repeat(20000));
    const read=repositoryReader({...repo,readFile},true);
    const page=JSON.parse(read("read","a"));
    expect(()=>read("read","b",page.next_cursor)).toThrow(/Invalid repository page/);
    expect(()=>read("list","a",page.next_cursor)).toThrow(/Invalid repository page/);
    expect(()=>read("read","a","unknown")).toThrow(/Invalid repository page/);
    expect(readFile).toHaveBeenCalledOnce();
    readFile.mockReturnValue("private changed source");
    expect(()=>read("read","a",page.next_cursor)).toThrow(/changed source/);
  });

  it("shares a bounded budget across large listings and files within one session only",()=>{
    const names=Array.from({length:15000},(_,i)=>"file-"+i+".cs");
    const files={...repo,listDir:()=>names,readFile:()=>"x".repeat(100000)};
    const read=repositoryReader(files,true);
    const first=read("list",".");
    const page=JSON.parse(first);
    expect(page.data).toEqual(names.slice(0,page.data.length));
    const second=read("list",".",page.next_cursor);
    expect(JSON.parse(second).data[0]).toBe(names[page.data.length]);
    const third=read("read","script");
    expect(bytes(first)+bytes(second)+bytes(third)).toBeLessThanOrEqual(24576);
    expect(()=>read("read","script")).toThrow(/budget exhausted/);
    expect(repositoryReader(files,true)("list",".")).toBe(first);
  });

  it("finds a late directory entry and a literal source symbol without dumping other data",()=>{
    const names=Array.from({length:15000},(_,i)=>"file-"+i+".cs");
    const listDir=vi.fn(()=>names);
    const readFile=vi.fn(()=>"private line\r\n"+"x".repeat(50000)+"[Price.*]"+"y".repeat(50000)+"\nother");
    const inspect=repositoryReader({...repo,listDir,readFile},true);
    expect(inspect("list","src",undefined,"14999.CS")).toBe('["file-14999.cs"]');
    expect(listDir).toHaveBeenCalledWith("src");
    expect(readFile).not.toHaveBeenCalled();
    const reply=inspect("read","src/file-14999.cs",undefined,"[Price.*]");
    expect(JSON.parse(reply)).toEqual(["2: ..."+"x".repeat(96)+"[Price.*]"+"y".repeat(96)+"..."]);
    expect(inspect("read","src/file-14999.cs",undefined,"[price.*]")).toBe("[]");
    expect(readFile).toHaveBeenCalledWith("src/file-14999.cs");
    expect(bytes(reply)).toBeLessThan(256);
  });

  it("binds filtered pages to the entire source and the literal query",()=>{
    let source="item\n".repeat(400)+"unmatched";
    const inspect=repositoryReader({...repo,readFile:()=>source.replaceAll("item","item "+"a".repeat(40))},true);
    const page=JSON.parse(inspect("read","a",undefined,"item"));
    expect(page.total).toBe(400);
    expect(page.next_cursor).toBeTruthy();
    expect(()=>inspect("read","a",page.next_cursor,"ite")).toThrow(/Invalid repository/);
    expect(()=>inspect("read","a",page.next_cursor)).toThrow(/Invalid repository/);
    source+=" edited";
    expect(()=>inspect("read","a",page.next_cursor,"item")).toThrow(/changed source/);
  });

  it("rejects invalid or overly broad line filters explicitly",()=>{
    const readFile=vi.fn(()=>"abc\n".repeat(513));
    const inspect=repositoryReader({...repo,readFile},true);
    for(const bad of [true,"","  ","x\ny","x".repeat(129)])
      expect(()=>inspect("read","a",undefined,bad)).toThrow(/literal/);
    expect(readFile).not.toHaveBeenCalled();
    expect(()=>inspect("read","a",undefined,"abc")).toThrow(/more specific/);
  });

  it("mounts paged reads on the author SDK without broadening file access",async()=>{
    const results:string[]=[];
    let inspect:Parameters<BranchAuthorSdk["tool"]>[3];
    const sdk:BranchAuthorSdk={
      tool(name,_description,_shape,handler){if(name==="fs_tenant_repo") inspect=handler;return name;},
      createSdkMcpServer:options=>options,
      query:()=>({close(){},async *[Symbol.asyncIterator](){
        const args={action:"read",path:"test.cs"};
        const filtered=await inspect({action:"list",path:".",contains:"ONE"});
        results.push(filtered.content[0].text);
        const failure=await inspect({...args,path:"bad"});
        expect(failure.isError).toBe(true);
        expect(failure.content[0].text).toBe("Repository inspection failed. Check the relative path.");
        const first=(await inspect(args)).content[0].text;
        results.push(first);
        results.push((await inspect({...args,cursor:JSON.parse(first).next_cursor})).content[0].text);
        yield {type:"result",subtype:"success"};
      }}),
    };
    const submit=vi.fn();
    await expect(runBranchTargetSession({
      target:"archicad",description:"Inspect an existing sketch",repoDir:process.cwd(),systemPrompt:"",
      grant:{kind:"api_key",apiKey:"unused",baseUrl:"http://localhost:9999"},
      fsTenantRepo:{...repo,readFile:path=>{
        if(path==="bad") throw Error("x".repeat(100000));
        return "s".repeat(12000);
      }},submitBranchToolProposal:submit,
    },{sdkImport:async()=>sdk})).rejects.toThrow(/without submitting/);
    expect(results.shift()).toBe('["one"]');
    expect(results).toHaveLength(2);
    expect(results.map(t=>JSON.parse(t).data).join("")).toBe("s".repeat(12000));
    expect(submit).not.toHaveBeenCalled();
  });
});

it("narrows discovery only for explicit standalone Archicad selection builds", () => {
  const contextPacket = { classifier_hint: { target: "archicad" }, inline_authoring: { studio_direct: true } };
  const input = { sessionId: "s", tenantId: "t", text: "Create a quantity schedule of selected elements by type.", contextPacket };
  expect(selectionBuild(input)).toBe(true);
  expect(selectionBuild({ ...input, text: "Count selected elements by type." })).toBe(true);
  for (const change of [
    { text: input.text + " Also import a spreadsheet." },
    { classifierHint: { target: "revit" } },
    { images: [{ media_type: "image/png", data: "AA==" }] },
    { confirm: { confirmationId: "id", approved: true } },
    { answerLines: ["reply"] },
  ]) expect(selectionBuild({ ...input, ...change })).toBe(false);
  for (const change of [
    { classifier_hint: null }, { classifier_hint: { target: "branch" } },
    { active_plugin: { tool_name: "existing" } },
    { inline_authoring: { studio_direct: true, plan_mode: true } }, { inline_authoring: {} },
  ]) expect(selectionBuild({ ...input, contextPacket: { ...contextPacket, ...change } })).toBe(false);
});

describe("Revit footprint storeys recipe", () => {
  const description = "Build a Revit plugin that creates two storeys of floors and exterior walls from a selected footprint.";
  const input: BranchAuthorInput = {
    target: "revit", description, toolName: "perimeter-builder", repoDir: process.cwd(), systemPrompt: "",
    grant: { kind: "api_key", apiKey: "unused" }, fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
    submitBranchToolProposal: vi.fn(),
  };

  it("submits the exact tested script through the Revit validator with the approved name", async () => {
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
    const result = await runBranchTargetSession({ ...input, submitBranchToolProposal: submit }, { sdkImport });
    expect(result.telemetry).toMatchObject({ turns: 0, input_tokens: 0, output_tokens: 0 });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "storeys-test", new Date(), input.toolName, "revit");
    expect(pkg.manifest).toMatchObject({
      name: input.toolName, capabilities: ["drawing.read", "drawing.write"], hosts: { revit_min: 2025 },
      idempotent: false, params: { properties: { lowerHeight: { type: "number" }, upperHeight: { type: "number" } } },
    });
    expect(pkg.files["main.csx"]).toBe(readFileSync(new URL("../revit-compile/fixtures/footprint-storeys/main.csx", import.meta.url), "utf8").replace(/\r\n/g, "\n"));
  });

  it("binds just the requested building defaults and keeps extra requirements on the general route", async () => {
    const base = "Build me a plugin that turns a selected footprint into a two-story building with configurable floor heights, exterior walls, windows, floors and a roof.";
    const text = base + " Default the lower storey to 3.875 m and the upper storey to 4 m.";
    const contextPacket = { classifier_hint: { target: "revit" }, inline_authoring: { studio_direct: true } };
    const turn = { sessionId: "s", tenantId: "t", text, contextPacket };
    expect(storeyBuild(turn)).toBe(true);
    expect(storeyBuild({ ...turn, contextPacket: { ...contextPacket, active_plugin: { tool_name: "existing" } } })).toBe(false);
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("general route"); });
    await runBranchTargetSession({ ...input, description: text, submitBranchToolProposal: submit }, { sdkImport });
    expect(sdkImport).not.toHaveBeenCalled();
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "building-defaults", new Date(), input.toolName, "revit");
    const stock = readFileSync(new URL("../revit-compile/fixtures/footprint-building/main.csx", import.meta.url), "utf8").replace(/\r\n/g, "\n");
    expect(pkg.files["main.csx"]).toBe(stock.replace("?? 3.2,", "?? 3.875,").replace("?? 3.0 }", "?? 4.0 }"));
    expect(pkg.files["tool.json"]).toContain("Defaults to 3.875.");
    for (const other of [text + " Add doors.", text.replace("3.875", "2.399"), text.replace("4 m", "101 m"),
      text.replace("3.875 m", "12 ft"), text.replace("3.875", "3.1234"), text.replace("a roof", "a pitched roof")]) {
      expect(storeyBuild({ ...turn, text: other })).toBe(false);
      await expect(runBranchTargetSession({ ...input, description: other }, { sdkImport })).rejects.toThrow("general route");
    }
  });

  it("uses the full building script for the selected footprint request, without dropping extra instructions", async () => {
    const request = "Build me a plugin that turns a selected footprint into a two-story building with configurable floor heights, exterior walls, windows, floors and a roof.";
    const submit = vi.fn();
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("general route"); });
    const contextPacket = { classifier_hint: { target: "revit" }, inline_authoring: { studio_direct: true } };
    expect(storeyBuild({ sessionId: "s", tenantId: "t", text: request, contextPacket })).toBe(true);
    const connected = { sessionId: "s", tenantId: "t", text: request, contextPacket,
      standardServicesContext: { tenant_id: "t", session_id: "s", subscription_mount_id: "mount",
        authority_session_id: "chat", authority_turn_id: "turn" } };
    expect(storeyBuild(connected)).toBe(true);
    expect(compactRecipeBuild(connected)).toBe(false);
    expect(compactRecipeBuild({ ...connected, standardServicesContext: undefined })).toBe(true);
    const overlaps = { ...connected, text: "Report XY bounding box overlaps between selected closed footprints." };
    expect(clashBuild(overlaps)).toBe(true);
    expect(compactRecipeBuild(overlaps)).toBe(false);
    expect(compactRecipeBuild({ ...overlaps, standardServicesContext: undefined })).toBe(true);
    expect(compactRecipeBuild({ ...overlaps, standardServicesContext: undefined, text: overlaps.text + " Export a CSV." })).toBe(false);
    expect(storeyBuild({ ...connected, text: request + " Use my project schedule." })).toBe(false);
    expect(storeyBuild({ ...connected, contextPacket: { ...contextPacket, active_plugin: { tool_name: "previous" } } })).toBe(false);
    await runBranchTargetSession({ ...input, description: request, submitBranchToolProposal: submit }, { sdkImport });
    expect(sdkImport).not.toHaveBeenCalled();
    expect(submit).toHaveBeenCalledTimes(1);
    const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "building-test", new Date(), input.toolName, "revit");
    expect(pkg.files["main.csx"]).toBe(readFileSync(new URL("../revit-compile/fixtures/footprint-building/main.csx", import.meta.url), "utf8").replace(/\r\n/g, "\n"));
    for (const extra of ["a pitched roof", "doors and a roof", "a roof with skylights", "a roof at 9 m"]) {
      await expect(runBranchTargetSession({ ...input, description: request.replace("a roof", extra) }, { sdkImport }))
        .rejects.toThrow("general route");
    }
  });

  it("does not use the recipe when the requested target, scope or revision differs", async () => {
    const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("general route"); });
    for (const extra of [
      { target: "archicad" as const }, { target: "branch" as const },
      { revision: { version: "1.0.0", packagePath: "existing" } },
      { description: description + " Add windows and a roof." },
      { description: description.replace("two", "three") },
      { description: description.replace("selected", "imported") },
      { description: "Do not " + description },
    ]) {
      await expect(runBranchTargetSession({ ...input, ...extra }, { sdkImport })).rejects.toThrow("general route");
    }
  });

  it("restores standalone Revit wording only for unambiguous new Studio builds", () => {
    const contextPacket = { classifier_hint: { target: "revit" }, inline_authoring: { studio_direct: true } };
    const turn = { sessionId: "s", tenantId: "t", text: description, contextPacket };
    expect(storeyBuild(turn)).toBe(true);
    expect(storeyBuild({ ...turn, text: "Build me a plugin that turns a selected footprint into two storeys of floors and walls." })).toBe(true);
    expect(storeyBuild({ ...turn, text: "Create 2 stories of floors and walls from my selected footprint with adjustable floor heights" })).toBe(true);
    expect(storeyBuild({ ...turn, classifierHint: { target: "archicad" } })).toBe(false);
    expect(storeyBuild({ ...turn, images: [{ media_type: "image/png", data: "AA==" }] })).toBe(false);
    expect(storeyBuild({ ...turn, contextPacket: { ...contextPacket, active_plugin: { tool_name: "existing" } } })).toBe(false);
    expect(storeyBuild({ ...turn, contextPacket: { ...contextPacket, inline_authoring: { studio_direct: true, plan_mode: true } } })).toBe(false);
  });
});

it("builds a read-only Revit XY footprint candidate report without a generation call", async () => {
  const description = "Build a Revit plugin to report XY bounding box overlaps between selected closed footprints.";
  const contextPacket = { classifier_hint: { target: "revit" }, inline_authoring: { studio_direct: true } };
  const turn = { tenantId: "t", sessionId: "s", text: description, contextPacket };
  expect(clashBuild(turn)).toBe(true);
  expect(clashBuild({ ...turn, contextPacket: { ...contextPacket, active_plugin: { tool_name: "old" } } })).toBe(false);
  expect(clashBuild({ ...turn, classifierHint: { target: "archicad" } })).toBe(false);
  const submit = vi.fn();
  const input: BranchAuthorInput = {
    target: "revit", description, toolName: "footprint-pairs", repoDir: process.cwd(), systemPrompt: "",
    grant: { kind: "api_key", apiKey: "unused" }, fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
    submitBranchToolProposal: submit,
  };
  const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("general route"); });
  const result = await runBranchTargetSession(input, { sdkImport });
  expect(result.telemetry).toMatchObject({ turns: 0, input_tokens: 0, output_tokens: 0 });
  expect(sdkImport).not.toHaveBeenCalled();
  const pkg = prepareBoundBranchPackage(submit.mock.calls[0][0], "clashes", new Date(), input.toolName, "revit");
  expect(pkg.manifest).toMatchObject({ name: input.toolName, capabilities: ["drawing.read"], idempotent: true });
  expect(pkg.files["main.csx"]).toContain("Ctx.Leaf.Select.Picked()");
  for (const extra of [
    { target: "archicad" as const }, { target: "branch" as const },
    { revision: { version: "1.0.0", packagePath: "existing" } },
    { description: description + " Delete the overlaps." },
    { description: description.replace("XY bounding box", "solid") },
    { description: description.replace("selected", "all") },
  ]) {
    await expect(runBranchTargetSession({ ...input, ...extra }, { sdkImport })).rejects.toThrow("general route");
  }
  expect(submit).toHaveBeenCalledTimes(1);
});

it("runs the single-use Revit checker with the selected drawing even when workers are enabled", async () => {
  // revit-check rejects --server with a JSON usage message and exit code 2.
  const checker = `
    const [verb, dir, args, seedFlag, seed, emulate] = process.argv.slice(1);
    if (verb !== "run") {
      console.log(JSON.stringify({ok: false, error: "usage: check | run"}));
      process.exit(2);
    }
    const read = file => JSON.parse(require("node:fs").readFileSync(file, "utf8"));
    console.log(JSON.stringify({
      ok: seedFlag === "--seed" && emulate === "--emulate",
      mode: "emulate", height: read(args).lowerHeight, ids: read(seed).selectedIds
    }));
  `;
  vi.stubEnv("LEAF_HOST_RUN_WARM", "1");
  try {
    const result = await runHostRun({
      target: "revit", files: { "main.csx": "return 1;", "tool.json": "{}" },
      args: { lowerHeight: 3.8 }, drawing_seed: { selectedIds: ["A"] },
    }, { bin: process.execPath, command: [process.execPath, "-e", checker, "--"] });
    expect(result.status).toBe(200);
    if (result.status === 200) {
      expect(JSON.parse(result.body.toString())).toEqual({ ok: true, mode: "emulate", height: 3.8, ids: ["A"] });
    }
  } finally {
    vi.unstubAllEnvs();
  }
});

const constructionCases = [
  { description: GLASS_REQUEST, toolName: "selected-glass", capabilities: ["drawing.read"] },
  { description: SLEEVE_REQUEST, toolName: "review-sleeves", capabilities: ["drawing.read", "drawing.write"] },
];

it.each(constructionCases)("submits and validates $toolName through Studio without a model", async ({ description, toolName, capabilities }) => {
  const repoDir = mkdtempSync(join(tmpdir(), "archicad-author-"));
  try {
    const restored = preserveSelectionRequest(
      { mode: "build", target: "archicad", description: "Inspect selection" },
      { studioDirect: true, planMode: false, selectionRequest: description },
    );
    expect(restored.description).toBe(description);
    const sdkImport = vi.fn(async () => { throw new Error("Unexpected model request"); });
    const submit = vi.fn((proposal: unknown) => submitBranchToolProposal(repoDir, proposal, {
      target: "archicad", toolName, session: "construction-test",
    }));
    const result = await runBranchTargetSession({
      target: "archicad", description: String(restored.description), toolName, repoDir, systemPrompt: "",
      grant: { kind: "api_key", apiKey: "unused" }, fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
      submitBranchToolProposal: submit,
    }, { sdkImport });
    expect(sdkImport).not.toHaveBeenCalled();
    expect(result.telemetry).toMatchObject({ turns: 0, input_tokens: 0, output_tokens: 0 });
    expect(submit).toHaveBeenCalledTimes(1);
    const pkg = submit.mock.results[0].value;
    expect(pkg.manifest).toMatchObject({ name: toolName, capabilities, hosts: { archicad_min: 28 } });
    expect(pkg.package_path).toBe("archicad-tools/" + toolName);
    const ajv = new Ajv();
    expect(ajv.compile(pkg.manifest.params)({})).toBe(true);
    const validate = ajv.compile(pkg.manifest.returns);

    // CI with the Archicad host installed also compiles the actual submitted bytes
    // and checks that populated return values conform to the published schema.
    const bin = process.env.LEAF_ARCHICAD_COMPILE_BIN;
    if (!bin) return;
    const compiled = await branchCompileCheck(toolName, pkg.contents, { host: "archicad", bin, timeoutMs: 30000 });
    expect(compiled).toMatchObject({ status: "accept", host: "archicad", summary: { errors: 0 } });
    const item = (id: number, type: string, mark: string, x: number) => ({
      elementId: { guid: "a2123456-7890-4000-8000-" + String(id).padStart(12, "0") },
      type, mark, floorIndex: 0, details: {}, properties: { width: 1.5, height: 3.6 },
      bounds3D: { xMin: x, xMax: x + 0.1, yMin: 0, yMax: 0.1, zMin: 0, zMax: 1 },
    });
    const elements = [item(1, "Opening", "S-1", 0), item(2, "Object", "P-1", 0.45),
      item(3, "CurtainWallPanel", "GL-1", 3)];
    const seed = join(repoDir, "selection.json");
    writeFileSync(seed, JSON.stringify({ archicad: { version: 1, elements,
      selectedIds: elements.map(e => e.elementId.guid), coveredTypes: elements.map(e => e.type) } }));
    const response = JSON.parse(execFileSync(bin, ["run", join(repoDir, pkg.package_path), "--emulate", "--seed", seed],
      { encoding: "utf8", timeout: 30000, windowsHide: true }));
    expect(response).toMatchObject({ ok: true, mode: "emulate", non_read_calls: 0 });
    expect(response.returned.rows).toHaveLength(1);
    expect(validate(response.returned), JSON.stringify(validate.errors)).toBe(true);
  } finally {
    rmSync(repoDir, { recursive: true, force: true });
  }
}, 65000);

it("seeds a published Revit building from Git and preserves the other storey across edits", () => {
  const dir = mkdtempSync(join(tmpdir(), "revit-edit-"));
  const git = (...args: string[]) => execFileSync("git", args, { cwd: dir, encoding: "utf8" }).trim();
  try {
    git("init", "-q");
    git("config", "user.email", "test@example.com");
    git("config", "user.name", "test");
    git("config", "core.autocrlf", "false");
    git("commit", "--allow-empty", "-qm", "base");
    const base = git("rev-parse", "HEAD");
    const name = "test-building";
    const initial = revitProposal("Turn a selected footprint into a two-story building with floors, exterior walls, windows and a roof.", name);
    const options = { target: "revit" as const, session: "revit-author:test", now: new Date("2026-01-01T00:00:00Z") };
    submitBranchToolProposal(dir, initial, options);
    git("add", "revit-tools");
    git("commit", "-qm", "published");
    const sha = git("rev-parse", "HEAD");
    git("checkout", "-q", "--detach", base);
    const loop: AuthorLoop = Object.create(AuthorLoop.prototype);
    const revision = loop["prepareBranchRevision"](dir, name, sha, true)!;
    const input = { ...options, revision, fsTenantRepo: new FsTenantRepo(dir), description: "Change the lower storey height to 3.8 m." };
    const edit = revitHeightRevision(input)!;
    expect(edit.version).toBe("1.0.1");
    expect(edit.main_csx).toBe(initial!.main_csx.replace("?? 3.2,", "?? 3.8,"));
    const replace = { ...options, targetToolName: name, now: new Date("2026-01-02T00:00:00Z") };
    const result = submitBranchToolProposal(dir, edit, replace);
    expect(JSON.parse(result.contents["tool.json"]).provenance.created).toBe(options.now.toISOString());
    expect(() => submitBranchToolProposal(dir, edit, replace)).toThrow();
    const upper = { ...input, revision: { ...revision, version: edit.version }, description: "Set upper floor to 4 m" };
    expect(revitHeightRevision(upper)?.main_csx).toContain('?? 3.8, Ctx.Args.Value<double?>("upperHeight") ?? 4.0');
    expect(revitHeightRevision({ ...upper, description: "Set upper floor to 4 m and add doors" })).toBeUndefined();
    writeFileSync(join(dir, revision.packagePath, "main.csx"), edit.main_csx + "// custom");
    expect(revitHeightRevision(upper)).toBeUndefined();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

describe("free-form construction pieces", () => {
  const make = (main_csx: string, write = false) => ({
    name: "project-check", main_csx, lib: { "notes.csx": "// user logic" },
    capabilities: write ? ["drawing.read", "drawing.write"] : ["drawing.read"],
  });

  it("a free-form request alone cannot choose or replace an entry point", () => {
    expect(constructionGuide("branch", "Draft the ductwork with our fittings")).toContain("Leaf_DraftDucts");
    expect(constructionGuide("archicad", "Schedule glass panels")).toContain("Leaf_PanelFaces");
    expect(constructionGuide("archicad", "Check risers")).toContain("Leaf_RiserReview");
    expect(constructionGuide("revit", "Schedule glass panels")).toBe("");
    const ordinary = make("return 42;");
    expect(withConstructionPieces(ordinary, "branch")).toBe(ordinary);
    const foreign = make('return Leaf_PanelFaces("A");');
    expect(withConstructionPieces(foreign, "branch")).toBe(foreign);
  });

  it("link one reviewed library while retaining the model's code and unrelated libraries", () => {
    const src = 'return Leaf_PanelFaces("Clear").Count;';
    const p = make(src);
    const linked = withConstructionPieces(p, "archicad");
    expect(linked).toMatchObject({ ...p, main_csx: '#load "lib/leaf-panels.csx"\n' + src });
    expect(withConstructionPieces(linked, "archicad")).toEqual(linked);
    expect(Object.keys(linked.lib as object).sort()).toEqual(["leaf-panels.csx", "notes.csx"]);
  });

  it.each([
    ["branch", "Leaf_DraftDucts", "leaf-duct.csx"],
    ["archicad", "Leaf_RiserReview", "leaf-risers.csx"],
  ])("do not grant write access when linking %s functions", (host, name, file) => {
    const src = "return " + name + "();";
    expect(() => withConstructionPieces(make(src), host)).toThrow("drawing.write");
    const p = make(src, true);
    const linked = withConstructionPieces({ ...p, lib: { [file]: "// untrusted" } }, host);
    const body = (linked.lib as Record<string, string>)[file];
    expect(body).toContain("object " + name + "(");
    expect(body).toContain('["review_copy"]');
    expect(body).not.toContain("// untrusted");
    expect(linked.capabilities).toEqual(p.capabilities);
  });
});

describe("Revit ground-floor entrance", () => {
  const prompt = "Build me a Revit plugin that turns a selected footprint into a two-story building with configurable floor heights, exterior walls, windows, floors, a single ground-floor entry door and a roof.";
  const source = readFileSync(new URL("../revit-compile/fixtures/footprint-entry/main.csx", import.meta.url), "utf8").replace(/\r\n/g, "\n");

  it("uses the verified script only for the fixed entrance request", () => {
    expect(revitProposal(prompt)).toMatchObject({ name: "footprint-entry", main_csx: source });
    for (const other of ["doors", "two entry doors", "a single ground-floor entry door and a porch"]) {
      expect(revitProposal(prompt.replace("a single ground-floor entry door", other))).toBeUndefined();
    }
    expect(revitProposal(prompt.replace(" a single ground-floor entry door and", " and"))?.main_csx).not.toContain("CreateDoors");
  });

  it("preserves the door and lower default across a named upper-storey revision", () => {
    const { main_csx, lib, ...stock } = revitProposal(prompt + " Set the lower floor to 3.8 m and the upper floor to 3 m.")!;
    expect(main_csx).toBe(source.replace("?? 3.2,", "?? 3.8,"));
    const manifest = { ...stock, entry: "main.csx", review: { status: "unreviewed" }, provenance: { session: "revit-author:test" } };
    const revise = (script: string) => revitHeightRevision({
      target: "revit", toolName: stock.name, description: "Change the upper floor height to 4 m.",
      revision: { packagePath: "revit-tools/" + stock.name, version: stock.version },
      fsTenantRepo: { listDir: () => ["main.csx", "tool.json"], readFile: path => path.endsWith(".csx") ? script : JSON.stringify(manifest) },
    });
    expect(revise(main_csx)).toMatchObject({ version: "1.0.1", main_csx: main_csx.replace("?? 3.0 }", "?? 4.0 }") });
    expect(revise(main_csx.replace("0.9, 2.1", "1.0, 2.1"))).toBeUndefined();
  });
});


describe("Studio package repair bounds", () => {
  function session(lines: number[], parallel = false) {
    let send!: Parameters<BranchAuthorSdk["tool"]>[3];
    const close = vi.fn();
    const sdk: BranchAuthorSdk = {
      tool(name, _description, _shape, handler) {
        if (name === "submitBranchToolProposal") send = handler;
        return name;
      },
      createSdkMcpServer: options => options,
      query: () => ({
        close,
        async *[Symbol.asyncIterator]() {
          for (let i = 0; i < 5; i++) {
            const first = send({});
            if (parallel) await send({});
            const response = await first;
            if (!response.isError) break;
          }
          yield { type: "result", subtype: "success", usage: {} };
        },
      }),
    };
    const submit = vi.fn<BranchAuthorInput["submitBranchToolProposal"]>(async () => {
      const line = lines.shift();
      if (line) throw new BranchCompileRefusal("main.csx", "Invalid identifier", {
        summary: { pass: false, decision: "compile_failed", errors: 1 },
        diagnostics: [{ file: "main.csx", line, column: 4, code: "CS0103", message: "Unknown name" }],
      });
      return { manifest: {}, files: {}, package_digest: "ok" } as unknown as Awaited<ReturnType<BranchAuthorInput["submitBranchToolProposal"]>>;
    });
    const result = runBranchTargetSession({
      description: "Create a custom panel inspector", systemPrompt: "", repoDir: process.cwd(),
      grant: { kind: "api_key", apiKey: "unused" }, fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
      submitBranchToolProposal: submit,
    }, { sdkImport: async () => sdk });
    return { result, submit, close };
  }
  it.each([[7,7], [7,8,9]])("stops with the final compiler feedback for %s and %s", async (...lines) => {
    const count = lines.length, line = lines[count-1];
    const run = session(lines);
    await expect(run.result).rejects.toMatchObject({
      reason: { repair_stop: count === 2 ? "repeat" : "limit", submit_calls: count },
      compile: { diagnostics: [{ line }] },
    });
    expect(run.submit).toHaveBeenCalledTimes(count);
    expect(run.close).toHaveBeenCalledOnce();
  });
  it("allows a successful second repair without overlapping validation", async () => {
    const run = session([7,8], true);
    await expect(run.result).resolves.toBeDefined();
    expect(run.submit).toHaveBeenCalledTimes(3);
  });
});

// Money and authorization invariants for the platform-funded AI grant.
describe("free grant: unbilled upstream errors and per-turn gateway keys", () => {
  let dir: string;
  const model = "qwen/qwen3-coder";
  const turnKey = "sk-or-turn-synthetic";
  const modelsRow = { id: model, supported_parameters: ["tools"], architecture: { output_modalities: ["text"] },
    pricing: { prompt: "0.0000003", completion: "0.000001" } };
  const sse = (chunks: unknown[]) => new Response(chunks.map(c => "data: " + JSON.stringify(c) + "\n\n").join("")
    + "data: [DONE]\n\n", { headers: { "content-type": "text/event-stream" } });
  const gateway = { endpoint: "https://openrouter.ai/api/v1/chat/completions", provider: {},
    invalidate: () => {} } as unknown as NonNullable<Direct["gateway"]>;
  const ledger = () => new ProviderSpend({ provider: "gateway", gateway_preset: "openrouter", model },
    { input: 0.3, cached: 0.3, output: 1, window: 1000 }, ceiling({ LEAF_STUDIO_PROVIDER_MAX_USD: "1" }));
  const step = (spend: ProviderSpend, observe?: (row: unknown) => void) => directStep(
    { gateway, apiKey: "test", spend }, "system", [{ role: "user", content: "hi" }], [],
    new AbortController().signal, () => {}, observe);

  beforeEach(() => { dir = mkdtempSync(join(tmpdir(), "leaf-free-grant-")); });
  afterEach(() => { vi.restoreAllMocks(); rmSync(dir, { recursive: true, force: true }); });

  it("releases the reservation uncharged when the provider answers with an HTTP error", async () => {
    const request = vi.spyOn(globalThis, "fetch");
    for (const [status, code] of [[502, "provider_temporarily_unavailable"], [429, "llm_rate_limited"]] as const) {
      const spend = ledger();
      const observe = vi.fn();
      request.mockResolvedValueOnce(Response.json({ error: { code: "upstream" } }, { status }));
      await expect(step(spend, observe)).rejects.toMatchObject({ code });
      expect(spend.summary()).toMatchObject({ usage_incomplete: false, total_cost_usd: 0 });
      expect(observe).not.toHaveBeenCalled();
      spend.check();
    }
    const spend = ledger();
    request.mockResolvedValueOnce(sse([{ choices: [{ delta: { content: "Hi" }, finish_reason: "stop" }] },
      { choices: [], usage: { prompt_tokens: 20, completion_tokens: 3, cost: 0.0001 } }]));
    const rows: Array<{ total_cost_usd: number | null }> = [];
    await step(spend, row => rows.push(row as { total_cost_usd: number | null }));
    expect(rows[0].total_cost_usd).toBe(0.0001);
    request.mockResolvedValueOnce(Response.json({ error: {} }, { status: 503 }));
    await expect(step(spend)).rejects.toMatchObject({ code: "provider_temporarily_unavailable" });
    expect(spend.summary()).toMatchObject({ usage_incomplete: false, total_cost_usd: rows[0].total_cost_usd });
    const lost = ledger();
    request.mockResolvedValueOnce(sse([{ choices: [{ delta: { content: "Hi" }, finish_reason: "stop" }] }]));
    await expect(step(lost)).rejects.toThrow("provider_cost_unknown");
    expect(lost.summary()).toMatchObject({ usage_incomplete: true, total_cost_usd: null });
    const idle = ledger();
    idle.release();
    expect(idle.summary()).toMatchObject({ usage_incomplete: true, total_cost_usd: null });
  });

  it("binds the platform key in production only through the per-turn header", async () => {
    const env: NodeJS.ProcessEnv = { LEAF_STUDIO_GATEWAY: "1", LEAF_STUDIO_PROVIDER_MAX_USD: "1",
      STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: SECRET };
    const request = vi.fn<typeof fetch>();
    expect(hasRequestGatewayKey()).toBe(false);
    expect(gatewayOptions("acme", env)).toEqual([expect.objectContaining({ id: "openrouter", available: false })]);
    await expect(resolveGateway("acme", { preset: "openrouter", model }, env, false, request))
      .rejects.toMatchObject({ code: "provider_auth_unavailable" });
    expect(request).not.toHaveBeenCalled();
    const admin = createModelRouteAdmin({ grantsDir: dir, env, fetchImpl: makeFetch(200) });
    expect((await admin.get("acme")).options.map(o => o.id)).not.toContain("gateway");
    await withGatewayKey(UNAVAILABLE_GATEWAY_KEY, async () => {
      expect(hasRequestGatewayKey()).toBe(false);
      expect(gatewayOptions("acme", env)[0].available).toBe(false);
    });
    await withGatewayKey(turnKey, async () => {
      expect(hasRequestGatewayKey()).toBe(true);
      expect(gatewayOptions("acme", env)[0].available).toBe(true);
      expect((await admin.get("acme")).options).toContainEqual(expect.objectContaining({ id: "gateway", available: true }));
      request.mockResolvedValueOnce(Response.json({ data: [modelsRow] }));
      const chat = await resolveGateway("acme", { preset: "openrouter", model }, env, false, request);
      expect(chat.apiKey).toBe(turnKey);
      // A chat turn on a reviewed model is pinned to that model's reviewed providers, like a build.
      expect(chat.provider).toMatchObject({ order: ["deepinfra/turbo"], allow_fallbacks: false, data_collection: "deny",
        max_price: { prompt: 0.3, completion: 1 } });
      // Drift keeps chat and build pins.
      request.mockImplementation(async () => Response.json({ data: [{ ...modelsRow, pricing: { prompt: "0.000002", completion: "0.000004" } }] }));
      invalidate("acme");
      const drifted = await resolveGateway("acme", { preset: "openrouter", model }, env, false, request);
      expect(drifted.provider).toMatchObject({ order: ["deepinfra/turbo"], max_price: { prompt: 0.3, completion: 1 } });
      expect(drifted.rate.reservePrice.prompt).toBeGreaterThan(0.3);
      expect(drifted.rate.reservePrice.completion).toBeGreaterThan(1);
      expect(chat.rate.reservePrice.prompt).toBeGreaterThanOrEqual(0.3);
      expect(chat.rate.reservePrice.completion).toBeGreaterThanOrEqual(1);
      expect(drifted.rate.maxOutput).toBeLessThanOrEqual(8192);
      expect((await resolveGateway("acme", { preset: "openrouter", model }, { ...env, LEAF_STUDIO_GATEWAY_AUTHOR: "1" },
        true, request)).provider).toMatchObject({ max_price: { prompt: 0.3, completion: 1 } });
    });
    expect(new Headers(request.mock.calls[0][1]?.headers).get("authorization")).toBe("Bearer " + turnKey);
    expect(hasRequestGatewayKey()).toBe(false);
  });

  it("allows production gateway tool builds only with a per-turn key and the author flag", async () => {
    writeFileSync(join(dir, "acme.provider.json"), JSON.stringify({ provider: "gateway", preset: "openrouter", model,
      updated_at: new Date().toISOString() }));
    const production: NodeJS.ProcessEnv = { LEAF_STUDIO_GATEWAY_AUTHOR: "1", LEAF_STUDIO_PROVIDER_MAX_USD: "1",
      STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: SECRET };
    const refused = "Gateway tool building is staging-only";
    await expect(createBranchRoute(dir, production)("acme")).rejects.toThrow(refused);
    await expect(withGatewayKey(UNAVAILABLE_GATEWAY_KEY, () => createBranchRoute(dir, production)("acme")))
      .rejects.toThrow(refused);
    const unflagged = { ...production, LEAF_STUDIO_GATEWAY_AUTHOR: undefined };
    await expect(withGatewayKey(turnKey, () => createBranchRoute(dir, unflagged)("acme"))).rejects.toThrow(refused);
    for (const env of [{ ...unflagged, LEAF_STANDARD_SERVICES_ENV: "staging" },
      { ...production, LEAF_STANDARD_SERVICES_ENV: "staging" }]) {
      expect(await createBranchRoute(dir, env)("acme")).not.toBeNull();
    }
    const { runner } = (await withGatewayKey(turnKey, () => createBranchRoute(dir, production)("acme")))!;
    const input: BranchAuthorInput = {
      description: "draw", systemPrompt: "shared", repoDir: dir, grant: { kind: "api_key", apiKey: "unused" },
      fsTenantRepo: { root: dir, readFile: () => "repo", exists: () => true, listDir: () => [] },
      submitBranchToolProposal: vi.fn<BranchAuthorInput["submitBranchToolProposal"]>(),
    };
    // The runner re-checks per call: the key must still be bound for this turn.
    await expect(runner(input)).rejects.toThrow(refused);
    const auth: Array<string | null> = [];
    const request = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      auth.push(new Headers(init?.headers).get("authorization"));
      if (String(url).endsWith("/models")) return Response.json({ data: [modelsRow] });
      return Response.json({ error: { message: SECRET } }, { status: 502 });
    });
    const error = await withGatewayKey(turnKey, () => runner(input)).catch(e => e);
    // A turn whose only call failed upstream reports a measured $0, not unknown spend.
    expect(error).toMatchObject({ code: "provider_temporarily_unavailable", authorCostUsd: 0 });
    expect(String(error)).not.toContain(SECRET);
    expect(request).toHaveBeenCalledTimes(2);
    expect(auth).toEqual(["Bearer " + turnKey, "Bearer " + turnKey]);
  });

  // Captured from OpenRouter 12-14 (deepseek/deepseek-v4.1-flash, deepinfra/fp8, include_usage): the finish
  // repeats on a final empty-delta chunk that carries the usage, then [DONE].
  it("accepts OpenRouter's trailing usage chunk after finish and nothing new after it", async () => {
    const request = vi.spyOn(globalThis, "fetch");
    const usage = { prompt_tokens: 812, completion_tokens: 41, total_tokens: 853, cost: 0.0001,
      prompt_tokens_details: { cached_tokens: 0 }, completion_tokens_details: { reasoning_tokens: 12 } };
    const words = ["Hel", "lo", ",", " I", " can", " help", " with", " that", " roof", " layout", "."];
    const chunk = (delta: object, finish_reason: string | null = "stop", index = 0) => ({
      choices: [{ index, finish_reason, native_finish_reason: finish_reason, delta: { role: "assistant", content: "", ...delta } }]
    });
    const body = [...words.map(content => ({
      id: "gen-1", object: "chat.completion.chunk", model: "deepseek/deepseek-v4.1-flash", provider: "DeepInfra",
      ...chunk({ content, reasoning: null, reasoning_details: [] }, null)
    })), chunk({ reasoning: null })];
    const check = (last: object) => {
      const chunks = [...body, { ...last, usage }];
      expect(chunks).toHaveLength(13);
      request.mockResolvedValueOnce(sse(chunks));
      return step(ledger());
    };
    for (const last of [chunk({}), chunk({}, null), { choices: [] }]) {
      const result = await check(last);
      // A message without calls requires a stop finish.
      expect(result.output).toEqual([{ type: "message", content: [{ type: "output_text", text: words.join("") }] }]);
      expect(result.usage).toMatchObject({ input_tokens: 812, output_tokens: 41, cost: 0.0001,
        input_tokens_details: { cached_tokens: 0 } });
    }
    for (const last of [chunk({ content: " more" }), chunk({}, "length"), chunk({}, "tool_calls"),
      chunk({ tool_calls: [{ index: 0, id: "call-1", function: { name: "draw", arguments: "{}" } }] }),
      chunk({ refusal: "no" }), chunk({}, "stop", 1)]) {
      await expect(check(last)).rejects.toMatchObject({ code: "provider_response_incomplete" });
    }
    // Only one trailing repeat: a second one fails and never replaces the first usage.
    await expect(check(chunk({}))).resolves.toBeTruthy();
    request.mockResolvedValueOnce(sse([...body, { ...chunk({}), usage }, { ...chunk({}), usage }]));
    await expect(step(ledger())).rejects.toMatchObject({ code: "provider_response_incomplete" });
  });

  it("resets the SSE idle-chunk watchdog on every chunk and aborts a genuinely stalled stream", async () => {
    expect(DEFAULT_STREAM_IDLE_TIMEOUT_MS).toBe(90_000);
    expect(BRANCH_AUTHOR_STEP_TIMEOUT_MS).toBe(300_000);
    vi.useFakeTimers();
    const request = vi.spyOn(globalThis, "fetch");
    const encoder = new TextEncoder();
    const sseLine = (payload: unknown) => encoder.encode("data: " + JSON.stringify(payload) + "\n\n");
    try {
      // 1. Active stream exceeding 120s total (3 chunks spaced 50s apart = 150s) completes under 90s idle watchdog.
      const activeStream = new ReadableStream<Uint8Array>({
        start(controller) {
          setTimeout(() => controller.enqueue(sseLine({ choices: [{ delta: { content: "part1 " }, finish_reason: null }] })), 50_000);
          setTimeout(() => controller.enqueue(sseLine({ choices: [{ delta: { content: "part2" }, finish_reason: "stop" }] })), 100_000);
          setTimeout(() => {
            controller.enqueue(sseLine({ choices: [], usage: { prompt_tokens: 100, completion_tokens: 20, cost: 0.0002 } }));
            controller.enqueue(encoder.encode("data: [DONE]\n\n"));
            controller.close();
          }, 150_000);
        },
      });
      request.mockResolvedValueOnce(new Response(activeStream, { headers: { "content-type": "text/event-stream" } }));
      const activeSpend = ledger();
      const activePromise = directStep(
        { gateway, apiKey: "test", spend: activeSpend }, "system", [{ role: "user", content: "hi" }], [],
        new AbortController().signal, () => {}, undefined, DEFAULT_STREAM_IDLE_TIMEOUT_MS,
      );
      await vi.advanceTimersByTimeAsync(150_000);
      const activeResult = await activePromise;
      expect(activeResult.output).toEqual([{ type: "message", content: [{ type: "output_text", text: "part1 part2" }] }]);
      expect(activeSpend.summary()).toMatchObject({ usage_incomplete: false, total_cost_usd: 0.0002 });

      // 2. Genuinely stalled stream aborts cleanly after idle timeout and fails closed on spend.
      let cancelled = false;
      const stalledStream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(sseLine({ choices: [{ delta: { content: "start" }, finish_reason: null }] }));
          // Never emits another chunk or closes.
        },
        cancel() { cancelled = true; },
      });
      request.mockResolvedValueOnce(new Response(stalledStream, { headers: { "content-type": "text/event-stream" } }));
      const stalledSpend = ledger();
      const stalledPromise = directStep(
        { gateway, apiKey: "test", spend: stalledSpend }, "system", [{ role: "user", content: "hi" }], [],
        new AbortController().signal, () => {}, undefined, DEFAULT_STREAM_IDLE_TIMEOUT_MS,
      ).catch(error => error);
      await vi.advanceTimersByTimeAsync(89_999);
      expect(cancelled).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      const stalledError = await stalledPromise;
      expect(cancelled).toBe(true);
      expect(stalledError).toMatchObject({ code: "provider_temporarily_unavailable", status: 503 });
      expect(stalledSpend.summary()).toMatchObject({ usage_incomplete: true, total_cost_usd: null });
    } finally {
      vi.useRealTimers();
    }
  });

  it("lets a streaming branch-author step complete beyond the idle watchdog while aborting a stalled branch step", async () => {
    writeFileSync(join(dir, "acme.provider.json"), JSON.stringify({ provider: "gateway", preset: "openrouter", model,
      updated_at: new Date().toISOString() }));
    const staging: NodeJS.ProcessEnv = {
      LEAF_STANDARD_SERVICES_ENV: "staging", LEAF_STUDIO_GATEWAY: "1", LEAF_STUDIO_GATEWAY_AUTHOR: "1",
      LEAF_STUDIO_PROVIDER_MAX_USD: "1", STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: SECRET,
    };
    const encoder = new TextEncoder();
    const sseLine = (payload: unknown) => encoder.encode("data: " + JSON.stringify(payload) + "\n\n");
    const proposalArgs = JSON.stringify({
      name: "box-tool", version: "1.0.0", description: "Draw a box",
      params: { type: "object", properties: {} }, returns: { type: "object" },
      capabilities: ["drawing.read"], hosts: { min_release: 2025, min_host_api: 1 },
      timeout_ms: 5000, idempotent: true, main_csx: "return new { ok = true };", lib: {},
    });
    const makeInput = () => {
      const submit = vi.fn<BranchAuthorInput["submitBranchToolProposal"]>().mockResolvedValue({
        manifest: {
          name: "box-tool", version: "1.0.0", description: "Draw a box", entry: "main.csx",
          params: { type: "object", properties: {} }, returns: { type: "object" },
          capabilities: ["drawing.read"], hosts: { min_release: 2025, min_host_api: 1 },
          timeout_ms: 5000, idempotent: true, review: { status: "unreviewed" },
          provenance: { author: "agent", session: "test", created: "2026-12-19T00:00:00Z", modified: "2026-12-19T00:00:00Z" },
        },
        files: ["tool.json", "main.csx"],
        package_path: "branch/box-tool",
        package_digest: "sha256:abc",
        contents: { "tool.json": "{}", "main.csx": "return new { ok = true };" },
      });
      const input: BranchAuthorInput = {
        description: "draw a box", systemPrompt: "shared", repoDir: dir,
        grant: { kind: "api_key", apiKey: "unused" },
        fsTenantRepo: { root: dir, readFile: () => "repo", exists: () => true, listDir: () => [] },
        submitBranchToolProposal: submit,
      };
      return { input, submit };
    };

    // Active stream lasting 150ms (> 90ms idle watchdog, < 1000ms step ceiling) succeeds cleanly.
    const request = vi.spyOn(globalThis, "fetch").mockImplementation(async (url) => {
      if (String(url).endsWith("/models")) return Response.json({ data: [modelsRow] });
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const half = Math.floor(proposalArgs.length / 2);
          setTimeout(() => controller.enqueue(sseLine({
            choices: [{ index: 0, delta: { tool_calls: [{ index: 0, id: "call-1", function: { name: "submitBranchToolProposal", arguments: proposalArgs.slice(0, half) } }] }, finish_reason: null }],
          })), 50);
          setTimeout(() => controller.enqueue(sseLine({
            choices: [{ index: 0, delta: { tool_calls: [{ index: 0, function: { arguments: proposalArgs.slice(half) } }] }, finish_reason: "tool_calls" }],
          })), 100);
          setTimeout(() => {
            controller.enqueue(sseLine({ choices: [], usage: { prompt_tokens: 120, completion_tokens: 40, cost: 0.0003 } }));
            controller.enqueue(encoder.encode("data: [DONE]\n\n"));
            controller.close();
          }, 150);
        },
      });
      return new Response(stream, { headers: { "content-type": "text/event-stream" } });
    });
    const activeRoute = await createBranchRoute(dir, staging, { stepTimeoutMs: 1_000, streamIdleTimeoutMs: 90 })("acme");
    const active = makeInput();
    const out = await activeRoute!.runner(active.input);
    expect(active.submit).toHaveBeenCalledTimes(1);
    expect(out.telemetry?.total_cost_usd).toBe(0.0003);

    // Stalled stream aborts at the idle watchdog (~60ms) rather than waiting for the step ceiling.
    request.mockImplementation(async (url) => {
      if (String(url).endsWith("/models")) return Response.json({ data: [modelsRow] });
      const stalled = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(sseLine({ choices: [{ index: 0, delta: { content: "thinking" }, finish_reason: null }] }));
        },
      });
      return new Response(stalled, { headers: { "content-type": "text/event-stream" } });
    });
    const stalledRoute = await createBranchRoute(dir, staging, { stepTimeoutMs: 5_000, streamIdleTimeoutMs: 60 })("acme");
    const started = Date.now();
    const err = await stalledRoute!.runner(makeInput().input).catch(e => e);
    expect(Date.now() - started).toBeLessThan(1_500);
    expect(err).toMatchObject({ code: "provider_temporarily_unavailable", status: 503 });
  });
});

it("records a replayable public lock on the staged project revision without adding a package file",async()=>{
  const tenantRepo=new FakeTenantRepoProvider(FIXTURE);
  const {dir}=await tenantRepo.bare("pin-test");
  const loop=createHarness({
    tenantRepo, agentRunner:new FakeAgentRunner(), broker:new FakeBrokerApsClient(), oauth:new FakeOAuthGrantProvider(),
    customizationCoordination:{recordStaged:vi.fn(),authorizePublish:vi.fn()},
  }).loop;
  // Isolate the Git persistence contract from local CAD compiler availability.
  const compiler=vi.spyOn(compilePort,"branchCompileCheck").mockResolvedValue({status:"accept",host:"archicad",ms:1,
    summary:{pass:true,decision:"accept",errors:0}});
  try {
    const {base_commit}=await loop.ensureRepository("pin-test");
    const request={target:"archicad" as const,changeSetId:"12345678-1234-4123-8123-123456789abc",
      expectedBaseSha:base_commit,platformRelease:"r1",workspaceContractDigest:"d".repeat(64),idempotencyKey:"stage"};
    const description="Build a read-only Archicad plugin to count selected elements by type.";
    const {receipt}=await loop.stage("pin-test",description,request);
    const git=(...args:string[])=>execFileSync("git",["-C",dir,...args],{encoding:"utf8"}).trim();
    const sha=receipt.staged_commit;
    const lock=JSON.parse(git("show","-s","--format=%(trailers:key=Studio-Library-Lock,valueonly)",sha));
    expect(Object.keys(lock.entries)).toEqual(["leaf.recipe.archicad.selection-count"]);
    expect(git("show","-s","--format=%(trailers:key=Studio-Package-SHA256,valueonly)",sha)).toMatch(/^[a-f0-9]{64}$/);
    expect(git("diff","--name-only",base_commit,sha).split("\n").map(path=>path.split("/").at(-1)).sort())
      .toEqual(["main.csx","tool.json"]);
    expect((await loop.stage("pin-test",description,request)).receipt.staged_commit).toBe(sha);
  } finally {
    compiler.mockRestore();
    if(dir.startsWith(join(tmpdir(),"leaf-tenant-bare-pin-test-")) && dir.endsWith("tenant.git"))
      rmSync(dirname(dir),{recursive:true,force:true});
  }
},60000);

describe("gateway turns with a per-turn key", () => {
  const key = "sk-or-per-turn-test";
  function setup(withStandardServices = true, provider = "gateway") {
    type Ports = ConstructorParameters<typeof SpineTurnAdapter>[0];
    const acquireGrant = vi.fn(async (tenant: string): Promise<GrantLease> => {
      throw new GrantRequiredError(tenant);
    });
    const settleGrant = vi.fn(async () => {});
    const seen: unknown[] = [];
    const runner: ReturnType<Ports["runnerFor"]> = {
      async *run(input: unknown) {
        seen.push(input);
        yield { type: "usage", usage: { cost_tokens: 0 } };
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    };
    const directChat = async () => provider === "claude" ? null : ({ runner, secrets: [],
      spend: { identity: { provider, model: provider === "gateway" ? "vendor/chat" : "gpt-5" } } as unknown as ProviderSpend });
    const adapter = new SpineTurnAdapter({
      oauth: { async getGrant() { throw new Error("unexpected getGrant"); }, acquireGrant, settleGrant },
      appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
      runnerFor: () => { throw new Error("unexpected Claude runner"); },
      tenantRunnerFor: Object.assign(async () => null, { directChat }) as Ports["tenantRunnerFor"],
      ...(withStandardServices ? { standardServicesResolver: {} as never } : {}),
    });
    const run = (key: string | undefined) => withGatewayKey(key, async () => {
      const events: HarnessTurnEvent[] = [];
      for await (const event of adapter.runTurn({
        tenant_id: "acme", session_id: "sess-gw", turn_id: "turn-gw",
        drawing_id: "rooftop_demo", text: "hello", messages: [],
      })) events.push(event);
      return events;
    });
    return { acquireGrant, settleGrant, seen, run };
  }

  it("skips lease acquisition without a standard services resolver", async () => {
    const { acquireGrant, seen, run } = setup(false);
    await run(key);
    expect(acquireGrant).not.toHaveBeenCalled();
    expect(seen).toHaveLength(1);
  });

  it.each([
    ["an available lease", key, "lease"], ["no Claude grant", key, "none"],
    ["a cooled pool", key, "pool"], ["no request key", undefined, "none"],
    ["an unavailable key", UNAVAILABLE_GATEWAY_KEY, "none"],
  ] as const)("never leases Claude for a gateway turn with %s", async (_name, token, lease) => {
    const { acquireGrant, settleGrant, seen, run } = setup();
    if (lease === "lease") acquireGrant.mockResolvedValueOnce({
      grant: { kind: "oauth", oauthToken: "test-token" }, account_id: "acct-1", lease_id: "lease-1" });
    if (lease === "pool") acquireGrant.mockRejectedValueOnce(new GrantPoolUnavailableError(60));
    const events = await run(token);
    expect(acquireGrant).not.toHaveBeenCalled();
    expect(settleGrant).not.toHaveBeenCalled();
    expect(events.some(e => e.type === "error")).toBe(false);
    expect(seen).toHaveLength(1);
    expect(seen[0]).not.toHaveProperty("standardServicesContext");
    expect(events.find(e => e.type === "turn_usage")?.data).toMatchObject({ provider: "gateway", model: "vendor/chat" });
  });

  it("never falls back to Claude when the free gateway provider is busy or unavailable and reports $0 charge", async () => {
    type Ports = ConstructorParameters<typeof SpineTurnAdapter>[0];
    for (const [code, stopReason] of [["provider_temporarily_unavailable", "error"], ["llm_rate_limited", "llm_rate_limited"]] as const) {
      const acquireGrant = vi.fn(async (): Promise<GrantLease> => {
        throw new GrantPoolUnavailableError(60);
      });
      const claudeRunner = vi.fn(() => { throw new Error("unexpected Claude fallback"); });
      const runner: ReturnType<Ports["runnerFor"]> = {
        async *run() {
          yield {
            type: "usage",
            usage: {
              provider: "gateway", gateway_preset: "openrouter", model: "deepseek/deepseek-v4.1-flash",
              input_tokens: 0, output_tokens: 0, cost_tokens: 0,
              total_cost_usd: 0, usage_incomplete: false, cost_source: "provider",
            },
          };
          yield {
            type: "done", stopReason, sdkSessionId: null,
            error: { error_code: code, message: "provider busy", retryable: true },
          };
        },
      };
      const directChat = async () => ({
        runner, secrets: [],
        spend: { identity: { provider: "gateway", gateway_preset: "openrouter", model: "deepseek/deepseek-v4.1-flash" } } as unknown as ProviderSpend,
      });
      const adapter = new SpineTurnAdapter({
        oauth: { async getGrant() { throw new Error("unexpected getGrant"); }, acquireGrant },
        appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
        runnerFor: claudeRunner,
        tenantRunnerFor: Object.assign(async () => null, { directChat }) as Ports["tenantRunnerFor"],
        standardServicesResolver: {} as never,
      });
      const events: HarnessTurnEvent[] = [];
      await withGatewayKey(key, async () => {
        for await (const ev of adapter.runTurn({
          tenant_id: "acme", session_id: "sess-lite-err", turn_id: "turn-lite-err",
          drawing_id: "rooftop_demo", text: "hello", messages: [],
        })) events.push(ev);
      });
      expect(acquireGrant).not.toHaveBeenCalled();
      expect(claudeRunner).not.toHaveBeenCalled();
      expect(events.find(e => e.type === "error")?.data).toMatchObject({ error: { error_code: code } });
      expect(events.find(e => e.type === "turn_usage")?.data).toMatchObject({
        provider: "gateway", gateway_preset: "openrouter",
        model: "deepseek/deepseek-v4.1-flash", charge_usd: 0,
      });
    }
    // Defect #7: microdollar ROUND_CEILING parity (1e-7 -> 1e-6, 0.00029 stays exact, > MAX_USD omitted)
    // and whitespace-only local_device model falls back to models[0].
    const runUsage = async (usage: Record<string, unknown>, isLocal = false) => {
      const runner: ReturnType<Ports["runnerFor"]> = {
        async *run() {
          yield { type: "usage", usage };
          yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
        },
      };
      const tenantRunnerFor = Object.assign(async () => null, isLocal
        ? {
            localTurn: async () => ({
              runner, secrets: [],
              local: { label: "LocalLink", offline_policy: "ask" as const, release: () => {}, relayError: () => undefined },
            }),
          }
        : {
            directChat: async () => ({
              runner, secrets: [],
              spend: { identity: { provider: "gateway", gateway_preset: "openrouter", model: "deepseek/deepseek-v4.1-flash" } } as unknown as ProviderSpend,
            }),
          }) as Ports["tenantRunnerFor"];
      const adapter = new SpineTurnAdapter({
        oauth: { async getGrant() { throw new Error("unexpected getGrant"); } },
        appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
        runnerFor: () => { throw new Error("unexpected Claude runner"); },
        tenantRunnerFor,
      });
      const out: HarnessTurnEvent[] = [];
      for await (const ev of adapter.runTurn({
        tenant_id: "acme", session_id: "sess-ceil", turn_id: "turn-ceil",
        drawing_id: "rooftop_demo", text: "hi", messages: [],
      }, isLocal ? { subject: "user-a", routeKind: "local_device" } : undefined)) out.push(ev);
      return out.find(e => e.type === "turn_usage")?.data;
    };
    expect(await runUsage({ total_cost_usd: 1e-7, cost_source: "provider", usage_incomplete: false }))
      .toMatchObject({ charge_usd: 0.000001 });
    expect(await runUsage({ total_cost_usd: 0.00029, cost_source: "provider", usage_incomplete: false }))
      .toMatchObject({ charge_usd: 0.00029 });
    expect(await runUsage({ total_cost_usd: 999_999.999999, cost_source: "provider", usage_incomplete: false }))
      .toMatchObject({ charge_usd: 999_999.999999 });
    expect(await runUsage({ total_cost_usd: 1_000_000, cost_source: "provider", usage_incomplete: false }))
      .not.toHaveProperty("charge_usd");
    expect(await runUsage({ model: "   ", models: ["qwen3:8b"] }, true))
      .toMatchObject({ model: "qwen3:8b", payer: "local_device", charge_usd: 0 });
  });

  it.each([
    ["openai", key], ["claude", key],
  ])("requires a lease for %s with key %s", async (provider, token) => {
    const { run, acquireGrant, seen } = setup(true, provider);
    const rejection = expect(run(token)).rejects;
    if (provider === "claude") await rejection.toMatchObject({ name: "GrantRequiredError", grantRequired: true });
    else await rejection.toBeInstanceOf(GrantRequiredError);
    expect(acquireGrant).toHaveBeenCalledTimes(1);
    expect(seen).toHaveLength(0);
  });

  it("mounts the leased account and settles without charging Claude for OpenAI usage", async () => {
    const { acquireGrant, settleGrant, seen, run } = setup(true, "openai");
    acquireGrant.mockResolvedValueOnce({
      grant: { kind: "oauth", oauthToken: "test-token" }, account_id: "acct-1", lease_id: "lease-1",
    });
    await run(key);
    expect(acquireGrant).toHaveBeenCalledTimes(1);
    expect(acquireGrant).toHaveBeenCalledWith("acme");
    expect(seen[0]).toMatchObject({ standardServicesContext: { subscription_mount_id: "acct-1" } });
    expect(settleGrant).toHaveBeenCalledWith("acme", "lease-1", {
      usage: { cost_tokens: 0 }, stop_reason: "end_turn",
    });
  });

  it("propagates other lease failures before running OpenAI", async () => {
    const { acquireGrant, seen, run } = setup(true, "openai");
    const failure = new Error("grant store unavailable");
    acquireGrant.mockRejectedValueOnce(failure);
    await expect(run(key)).rejects.toBe(failure);
    expect(seen).toHaveLength(0);
  });
});

describe("local_device route per (tenant, subject)", () => {
  const DEV = "0f8fd2a4-5c1e-4a43-9d1e-2b0c7d6e9a11";
  const pick = { provider: "local_device", device_id: DEV, model: "qwen3-coder:30b" };
  let dir: string;
  let owned: Set<string>;
  const ownership = async (t: string, s: string, d: string) => owned.has(JSON.stringify([t, s, d]));
  const admin = (env: NodeJS.ProcessEnv = AVAILABLE_ENV) =>
    createModelRouteAdmin({ grantsDir: dir, env, fetchImpl: makeFetch(200), ownership });
  const close = (s: Server) => new Promise<void>(r => s.close(() => r()));
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "leaf-local-device-"));
    owned = new Set([JSON.stringify(["acme", "user-a", DEV])]);
    resetProviderHealthCache();
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  it("keeps subject A's route invisible to subject B, who keeps the tenant route", async () => {
    const a = admin();
    const store = new LocalDeviceRouteStore(dir);
    await a.set("acme", "local_mini");
    const mine = await a.set("acme", pick, "user-a");
    expect(mine.choice).toBe("local_device");
    expect(mine.local_device).toEqual({ device_id: DEV, model: "qwen3-coder:30b", label: "LocalLink", offline_policy: "ask" });
    expect(existsSync(join(dir, "acme.provider.json"))).toBe(true);
    const theirs = await a.get("acme", "user-b");
    expect(theirs.choice).toBe("local_mini");
    expect(theirs.local_device).toBeUndefined();
    expect(theirs.options).toContainEqual({ id: "local_device", label: "My computer (LocalLink)", available: true });
    expect((await a.get("acme")).options.map(o => o.id)).not.toContain("local_device");
    expect(await resolveLocalDeviceTurn("acme", "user-b", { store, ownership })).toBeNull();
    expect((await resolveLocalDeviceTurn("acme", "user-a", { store, ownership }))?.device_id).toBe(DEV);
    expect((await a.set("acme", "claude", "user-a")).choice).toBe("claude");
    expect(await store.get("acme", "user-a")).toBeNull();
  });

  it("refuses an unowned device with 404 device_not_found and writes nothing", async () => {
    await expect(admin().set("acme", pick, "user-b")).rejects.toMatchObject({ code: "device_not_found", status: 404 });
    // Default ownership (Postgres) with no database configured fails closed.
    const { server, baseUrl } = listenHarness(dir, AVAILABLE_ENV, { fetchImpl: makeFetch(200) });
    try {
      const r = await fetch(`${baseUrl}/model-route/acme`, { method: "PUT",
        headers: { "content-type": "application/json", "x-leaf-subject": "user-a" },
        body: JSON.stringify({ choice: "local_device", device_id: DEV, model: "qwen3-coder:30b" }) });
      expect(r.status).toBe(404);
      expect(await r.json()).toEqual({ error: { code: "device_not_found" } });
    } finally { await close(server); }
    expect(existsSync(join(dir, "local-device"))).toBe(false);
  });

  it("stores no base_url/api_key_env and never names the file after the subject", async () => {
    await admin().set("acme", { ...pick, label: "Work laptop", offline_policy: "credit_model" }, "user-a");
    const files = readdirSync(join(dir, "local-device", "acme"));
    expect(files).toEqual([createHash("sha256").update("user-a").digest("hex") + ".json"]);
    const text = readFileSync(join(dir, "local-device", "acme", files[0]!), "utf8");
    expect(text).not.toMatch(/base_url|api_key_env|user-a/);
    expect(Object.keys(JSON.parse(text)).sort())
      .toEqual(["device_id", "label", "model", "offline_policy", "provider", "updated_at"]);
    await expect(admin().set("acme", { ...pick, base_url: "https://evil.example" }, "user-a"))
      .rejects.toThrow(TenantProviderConfigError);
  });

  it("LocalTurnGate allows one local turn per (tenant, subject) and never queues", () => {
    const gate = new LocalTurnGate();
    const release = gate.acquire("acme", "user-a");
    expect(() => gate.acquire("acme", "user-a")).toThrow(LocalTurnBusyError);
    expect(new LocalTurnBusyError()).toMatchObject({ code: "local_turn_busy", status: 429 });
    const other = gate.acquire("acme", "user-b");
    release();
    const again = gate.acquire("acme", "user-a");
    release(); // idempotent: a stale release must not free the new turn
    expect(() => gate.acquire("acme", "user-a")).toThrow(LocalTurnBusyError);
    again();
    other();
    expect(gate.size).toBe(0);
  });

  it("throws local_device_forbidden once the device is revoked", async () => {
    await admin().set("acme", pick, "user-a");
    owned.clear();
    const turn = resolveLocalDeviceTurn("acme", "user-a", { store: new LocalDeviceRouteStore(dir), ownership });
    await expect(turn).rejects.toBeInstanceOf(LocalDeviceForbiddenError);
    await expect(turn).rejects.toMatchObject({ code: "local_device_forbidden", status: 404 });
  });

  it("lets a Lite-plan workspace choose local_device over HTTP (no plan refusal)", async () => {
    owned.add(JSON.stringify(["lite-ws", "user-a", DEV]));
    const server = createHarness({ oauth: new FakeOAuthGrantProvider(), tenantRepo: new FakeTenantRepoProvider(FIXTURE),
      broker: new FakeBrokerApsClient(), agentRunner: new FakeAgentRunner(), modelRoute: admin({}) }).listen(0);
    try {
      const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/model-route/lite-ws`;
      const headers = { "content-type": "application/json", "x-leaf-subject": "user-a" };
      const put = await fetch(url, { method: "PUT", headers,
        body: JSON.stringify({ choice: "local_device", device_id: DEV, model: "qwen3-coder:30b" }) });
      expect(put.status).toBe(200);
      expect(await put.json()).toMatchObject({ choice: "local_device", local_device: { device_id: DEV } });
      expect(await (await fetch(url)).json()).toMatchObject({ choice: "claude" });
      expect(await (await fetch(url, { headers })).json()).toMatchObject({ choice: "local_device" });
    } finally { await close(server); }
  });

  const pair = { tenantId: "acme", subject: "user-a", deviceId: DEV };
  const CHAT = "http://local-device.invalid/v1/chat/completions";

  it("relayFetch refuses anything but POST to a chat completions path", async () => {
    const relay = createRelayFetch(pair, { firstTokenMs: 180_000 }, new LocalRelayBroker());
    await expect(relay(CHAT)).rejects.toMatchObject({ code: "refused" });
    await expect(relay("http://local-device.invalid/v1/models", { method: "POST", body: "{}" }))
      .rejects.toMatchObject({ code: "refused" });
  });

  it("relayFetch streams the relayed lines and drops SSE comments", async () => {
    const broker = new LocalRelayBroker();
    const res = await createRelayFetch(pair, { firstTokenMs: 180_000 }, broker)(CHAT,
      { method: "POST", body: JSON.stringify({ model: "m", messages: [], stream: false }) });
    const claim = (await broker.claim(pair, { waitMs: 0 }))!;
    expect(claim.body).toMatchObject({ model: "m", stream: true });
    await broker.respond(pair, claim.requestId, claim.leaseToken,
      (async function* () { yield ": loading"; yield 'data: {"x":1}'; yield "data: [DONE]"; })());
    expect(res.status).toBe(200);
    expect(res.headers.get("content-type")).toBe("text/event-stream");
    expect(await res.text()).toBe('data: {"x":1}\ndata: [DONE]\n');
  });

  it("a second concurrent local turn fails local_turn_busy; a failed turn frees the gate", async () => {
    await new LocalDeviceRouteStore(dir).put("acme", "user-a",
      { provider: "local_device", device_id: DEV, model: "qwen3-coder:30b", offline_policy: "credit_model" });
    const runners = createTenantRunnerFor({ grantsDir: dir, env: AVAILABLE_ENV, localDevice: { ownership,
      gate: new LocalTurnGate(), broker: { enqueue: () => { throw new LocalRelayError("local_model_unavailable"); } } } });
    const adapter = new SpineTurnAdapter({
      oauth: { async getGrant() { throw new Error("unexpected Claude grant"); } },
      appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
      runnerFor: () => { throw new Error("unexpected Claude runner"); }, tenantRunnerFor: runners,
    });
    const turn = { tenant_id: "acme", session_id: "s1", turn_id: "t1", drawing_id: "rooftop_demo", text: "hi", messages: [] };
    const errorOf = async () => {
      const events: HarnessTurnEvent[] = [];
      for await (const event of adapter.runTurn(turn, { subject: "user-a" })) events.push(event);
      return events.find(e => e.type === "error")?.data.error;
    };
    const held = await runners.localTurn!("acme", "user-a");
    expect(held?.local).toMatchObject({ label: "LocalLink", offline_policy: "credit_model" });
    expect(await errorOf()).toEqual({ error_code: "local_turn_busy", fallback_offered: true,
      message: "Your computer is already answering another turn. Wait for it to finish." });
    held!.local.release();
    expect(await errorOf()).toMatchObject({ error_code: "local_model_unavailable", fallback_offered: true,
      message: expect.stringContaining("Is LocalLink running on LocalLink") });
    const again = await runners.localTurn!("acme", "user-a");
    expect(again).not.toBeNull();
    again!.local.release();
  });

  it("a user with no local record keeps the existing tenant provider resolution", async () => {
    const runners = createTenantRunnerFor({ grantsDir: dir, env: AVAILABLE_ENV, localDevice: { ownership } });
    const grant: AgentGrant = { kind: "api_key", apiKey: "" };
    expect(await runners.localTurn!("acme", "user-b")).toBeNull();
    expect(await runners("acme", grant, { subject: "user-b" })).toBeNull();
    expect(await runners("acme", grant)).toBeNull();
  });

  it("route_kind: a local_device turn runs only on the relay, a hosted turn never on it, and the gate still applies", async () => {
    await new LocalDeviceRouteStore(dir).put("acme", "user-a", { provider: "local_device", device_id: DEV, model: "qwen3-coder:30b" });
    const runners = createTenantRunnerFor({ grantsDir: dir, env: AVAILABLE_ENV, localDevice: { ownership,
      gate: new LocalTurnGate(), broker: { enqueue: () => { throw new LocalRelayError("local_model_unavailable"); } } } });
    const adapter = new SpineTurnAdapter({
      oauth: { async getGrant() { throw new Error("unexpected Claude grant"); } },
      appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
      runnerFor: () => { throw new Error("unexpected Claude runner"); }, tenantRunnerFor: runners,
    });
    type Opts = Parameters<typeof adapter.runTurn>[1];
    const turn = { tenant_id: "acme", session_id: "s1", turn_id: "t1", drawing_id: "rooftop_demo", text: "hi", messages: [] };
    const errorOf = async (opts: Record<string, unknown>, extra: Record<string, unknown> = {}) => {
      const events: HarnessTurnEvent[] = [];
      for await (const event of adapter.runTurn({ ...turn, ...extra } as typeof turn, opts as unknown as Opts)) events.push(event);
      return events.find(e => e.type === "error")?.data.error;
    };
    const mismatch = { error_code: "route_mismatch", message: expect.stringContaining("Send it again") };
    // Marked hosted while the user's route is local: refused before any model, and the slot is freed.
    expect(await errorOf({ subject: "user-a", routeKind: "hosted" })).toEqual(mismatch);
    expect(await errorOf({ subject: "user-a" }, { route_kind: "hosted" })).toEqual(mismatch);
    // Marked local without a local route (switched away, or no subject): never a hosted model.
    expect(await errorOf({ subject: "user-b", routeKind: "local_device" })).toEqual(mismatch);
    expect(await errorOf({ routeKind: "local_device" })).toEqual(mismatch);
    // Marked local on the local route: it reaches the relay, and its budget ceiling is moot ($0).
    expect(await errorOf({ subject: "user-a", routeKind: "local_device" }, { budget_usd: 0.5 }))
      .toMatchObject({ error_code: "local_model_unavailable" });
    // Unmarked turns keep the old refusal of a budget on a tenant runner.
    await expect(errorOf({ subject: "user-a" }, { budget_usd: 0.5 })).rejects.toThrow("converse_turn_budget_unsupported_provider");
    await expect(errorOf({ subject: "user-a", routeKind: "free" })).rejects.toThrow("converse_turn_route_kind_invalid");
    // The one-local-turn cap (S3) still applies to a turn marked local.
    const held = await runners.localTurn!("acme", "user-a");
    expect(await errorOf({ subject: "user-a", routeKind: "local_device" })).toMatchObject({ error_code: "local_turn_busy" });
    held!.local.release();
    const again = await runners.localTurn!("acme", "user-a");
    expect(again).not.toBeNull();
    again!.local.release();
  });

  it("route_kind reaches the adapter over POST /turn and fails closed on a mismatch", async () => {
    await new LocalDeviceRouteStore(dir).put("acme", "user-a", { provider: "local_device", device_id: DEV, model: "qwen3-coder:30b" });
    const enqueue = vi.fn(() => { throw new LocalRelayError("local_model_unavailable"); });
    const getGrant = vi.fn(async (): Promise<AgentGrant> => { throw new Error("unexpected Claude grant"); });
    const adapter = new SpineTurnAdapter({
      oauth: { getGrant }, appRun: new FakeAppRunClient(), gate: new FakeGateClient(), store: new FakeSessionStore(),
      runnerFor: () => { throw new Error("unexpected Claude runner"); },
      tenantRunnerFor: createTenantRunnerFor({ grantsDir: dir, env: AVAILABLE_ENV,
        localDevice: { ownership, gate: new LocalTurnGate(), broker: { enqueue } } }),
    });
    const server = createHarness({ oauth: new FakeOAuthGrantProvider(), tenantRepo: new FakeTenantRepoProvider(FIXTURE),
      broker: new FakeBrokerApsClient(), agentRunner: new FakeAgentRunner(), converseRunner: adapter }).listen(0);
    const turn = { tenant_id: "acme", session_id: "s1", turn_id: "t1", drawing_id: "rooftop_demo", text: "hi", messages: [] };
    const post = async (subject: string, extra: Record<string, unknown>) => fetch(
      `http://127.0.0.1:${(server.address() as AddressInfo).port}/turn`, { method: "POST",
        headers: { "content-type": "application/json", "x-leaf-subject": subject }, body: JSON.stringify({ ...turn, ...extra }) });
    const errorOf = async (subject: string, extra: Record<string, unknown>) => {
      const r = await post(subject, extra);
      expect(r.status).toBe(200);
      const events = (await r.text()).trim().split("\n").map(l => JSON.parse(l) as HarnessTurnEvent);
      return events.find(e => e.type === "error")?.data.error;
    };
    const mismatch = { error_code: "route_mismatch", message: expect.stringContaining("Send it again") };
    try {
      // Marked hosted (a hold was reserved) while the user's route is local: no relay call.
      expect(await errorOf("user-a", { route_kind: "hosted" })).toEqual(mismatch);
      // Marked local (no hold) while the user's route is hosted: no grant, no provider call.
      expect(await errorOf("user-b", { route_kind: "local_device" })).toEqual(mismatch);
      expect(enqueue).not.toHaveBeenCalled();
      expect(getGrant).not.toHaveBeenCalled();
      const bad = await post("user-a", { route_kind: "free" });
      expect(bad.status).toBe(400);
      expect(await bad.json()).toEqual({ error: { message: "converse_turn_route_kind_invalid" } });
      // A local turn reaches the relay; a stray budget_usd on it is moot, never budget_unsupported.
      expect(await errorOf("user-a", { route_kind: "local_device", budget_usd: 0.5 }))
        .toMatchObject({ error_code: "local_model_unavailable" });
      // The runner retries one transport failure, so count turns, not attempts.
      const afterLocal = enqueue.mock.calls.length;
      expect(afterLocal).toBeGreaterThan(0);
      // Unmarked (no hold was ever skipped): the local route still runs local.
      expect(await errorOf("user-a", {})).toMatchObject({ error_code: "local_model_unavailable" });
      expect(enqueue.mock.calls.length).toBeGreaterThan(afterLocal);
      expect(getGrant).not.toHaveBeenCalled();
    } finally { await close(server); }
  });

  it("S5d: a local_device turn's author_tool is refused over POST /turn and no author request is sent", async () => {
    await new LocalDeviceRouteStore(dir).put("acme", "user-a", { provider: "local_device", device_id: DEV, model: "qwen3-coder:30b" });
    const real = createTenantRunnerFor({ grantsDir: dir, env: AVAILABLE_ENV, localDevice: { ownership,
      gate: new LocalTurnGate(), broker: { enqueue: () => { throw new LocalRelayError("local_model_unavailable"); } } } });
    // The relay's model, scripted: it calls author_tool (AUTHOR:<description>).
    const model = new FakeConverseRunner();
    const runners = Object.assign((...args: Parameters<typeof real>) => real(...args), {
      localTurn: async (tenantId: string, subject: string, signal?: AbortSignal) => {
        const route = await real.localTurn!(tenantId, subject, signal);
        return route && { ...route, runner: model };
      },
    });
    const appRun = new FakeAppRunClient();
    const authorTool = vi.spyOn(appRun, "authorTool");
    const adapter = new SpineTurnAdapter({
      oauth: { async getGrant() { throw new Error("unexpected Claude grant"); } },
      appRun, gate: new FakeGateClient(), store: new FakeSessionStore(),
      runnerFor: () => { throw new Error("unexpected Claude runner"); }, tenantRunnerFor: runners,
    });
    const server = createHarness({ oauth: new FakeOAuthGrantProvider(), tenantRepo: new FakeTenantRepoProvider(FIXTURE),
      broker: new FakeBrokerApsClient(), agentRunner: new FakeAgentRunner(), converseRunner: adapter }).listen(0);
    const events = async (turnId: string, routeKind: string) => {
      const r = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/turn`, { method: "POST",
        headers: { "content-type": "application/json", "x-leaf-subject": "user-a" },
        body: JSON.stringify({ tenant_id: "acme", session_id: "s1", turn_id: turnId, drawing_id: "rooftop_demo",
          text: "AUTHOR:box", messages: [], route_kind: routeKind }) });
      expect(r.status).toBe(200);
      return (await r.text()).trim().split("\n").map(l => JSON.parse(l) as HarnessTurnEvent);
    };
    try {
      const local = await events("t1", "local_device");
      const text = local.filter(e => e.type === "text_delta").map(e => String(e.data.text)).join("");
      expect(text).toContain("local_turn_no_hosted_build");
      expect(text).toContain("Builds run on Leaf Automation's hosted models. Switch this turn to the credit model to build.");
      expect(model.runs).toHaveLength(1);
      expect(authorTool).not.toHaveBeenCalled();
      // The same user's subject on a hosted-marked turn: refused route_mismatch before any model or build.
      const hosted = await events("t2", "hosted");
      expect(hosted.find(e => e.type === "error")?.data.error).toMatchObject({ error_code: "route_mismatch" });
      expect(model.runs).toHaveLength(1);
      expect(authorTool).not.toHaveBeenCalled();
    } finally { await close(server); }
  });

  it("S5d: an approved build plan on a local turn never auto-calls author_tool", async () => {
    for (const localTurn of [true, false]) {
      const store = new FakeSessionStore();
      const appRun = new FakeAppRunClient();
      const authorToolFromPlan = vi.fn(async () => ({
        contract: "leaf.customization-stage-job.v1", status: "queued", tool_target: "archicad",
        change_set_id: "e37919b5-5ccc-4731-8a1c-7f381d5d0954",
      }));
      Object.assign(appRun, { authorToolFromPlan });
      const check: ConversePorts["gate"]["check"] = async action => action === "propose_build_plan"
        ? { decision: "awaiting_approval", confirmation_id: "local-plan" } : { decision: "allow" };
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
          yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
        },
      };
      // The adapter sets localTurn for every turn on the relay (local_device).
      const loop = new ConverseLoop({ store, appRun, runner, gate: { check }, ...(localTurn ? { localTurn } : {}) });
      const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
      const base = { sessionId: session.session_id, tenantId: "demo-tenant", authoritySessionId: "app-local",
        contextPacket: { inline_authoring: { plan_mode: true } } };
      await (await loop.handleMessage({ ...base, text: "Build a tally", authorityTurnId: "proposal" })).done;
      proposing = false;
      const confirm = await loop.handleMessage({ ...base, authorityTurnId: "confirmation",
        confirm: { confirmationId: "local-plan", approved: true } });
      await confirm.done;
      const events = (await store.eventsAfter(session.session_id, 0)).filter(e => e.turn_id === confirm.turnId);
      expect(authorToolFromPlan).toHaveBeenCalledTimes(localTurn ? 0 : 1);
      if (localTurn) {
        expect(events.find(e => e.type === "error")?.data).toMatchObject({ error: {
          error_code: "local_turn_no_hosted_build",
          message: "Builds run on Leaf Automation's hosted models. Switch this turn to the credit model to build." } });
        expect(events.find(e => e.type === "turn_complete")?.data).toMatchObject({ stop_reason: "error" });
      }
    }
  });

  it("S5e: a local turn over POST /turn refuses customize_platform and takes no Claude pool lease", async () => {
    await new LocalDeviceRouteStore(dir).put("acme", "user-a", { provider: "local_device", device_id: DEV, model: "qwen3-coder:30b" });
    const real = createTenantRunnerFor({ grantsDir: dir, env: AVAILABLE_ENV, localDevice: { ownership,
      gate: new LocalTurnGate(), broker: { enqueue: () => { throw new LocalRelayError("local_model_unavailable"); } } } });
    const model = new FakeConverseRunner();
    const runners = Object.assign((...args: Parameters<typeof real>) => real(...args), {
      localTurn: async (tenantId: string, subject: string, signal?: AbortSignal) => {
        const route = await real.localTurn!(tenantId, subject, signal);
        return route && { ...route, runner: model };
      },
    });
    const appRun = new FakeAppRunClient();
    // A full Claude pool: any lease attempt fails.
    const acquireGrant = vi.fn(async (): Promise<GrantLease> => { throw new Error("claude pool full"); });
    const settleGrant = vi.fn(async () => {});
    const adapter = new SpineTurnAdapter({
      oauth: { async getGrant() { throw new Error("unexpected Claude grant"); }, acquireGrant, settleGrant },
      appRun, gate: new FakeGateClient(), store: new FakeSessionStore(),
      runnerFor: () => { throw new Error("unexpected Claude runner"); }, tenantRunnerFor: runners,
      standardServicesResolver: {} as never,
    });
    const server = createHarness({ oauth: new FakeOAuthGrantProvider(), tenantRepo: new FakeTenantRepoProvider(FIXTURE),
      broker: new FakeBrokerApsClient(), agentRunner: new FakeAgentRunner(), converseRunner: adapter }).listen(0);
    const post = (subject: string, turnId: string, extra: Record<string, unknown>) => fetch(
      `http://127.0.0.1:${(server.address() as AddressInfo).port}/turn`, { method: "POST",
        headers: { "content-type": "application/json", "x-leaf-subject": subject },
        body: JSON.stringify({ tenant_id: "acme", session_id: "s1", turn_id: turnId, drawing_id: "rooftop_demo",
          text: "CUSTOMIZE_LIST:5", messages: [], ...extra }) });
    try {
      const r = await post("user-a", "t1", { route_kind: "local_device" });
      expect(r.status).toBe(200);
      const events = (await r.text()).trim().split("\n").map(l => JSON.parse(l) as HarnessTurnEvent);
      const text = events.filter(e => e.type === "text_delta").map(e => String(e.data.text)).join("");
      expect(text).toContain("local_turn_no_hosted_build");
      expect(model.runs).toHaveLength(1);
      expect(appRun.methodLog.filter(m => m.startsWith("customize"))).toEqual([]);
      // No lease taken or settled: a full pool never refuses a free local turn.
      expect(acquireGrant).not.toHaveBeenCalled();
      expect(settleGrant).not.toHaveBeenCalled();
      // Control: a hosted user's turn on the same adapter does ask the pool.
      await (await post("user-b", "t2", {})).text();
      expect(acquireGrant).toHaveBeenCalledTimes(1);
    } finally { await close(server); }
  });
});

describe("Revit pieces registry invariant", () => {
  it("represents every implemented public Ctx.Rv method with hosts.revit.status === implemented", () => {
    const here = dirname(fileURLToPath(import.meta.url));
    const sdk = readFileSync(join(here, "../revit-compile/Sdk/Revit.cs"), "utf8");
    const classStart = sdk.indexOf("public sealed class Revit :");
    expect(classStart).toBeGreaterThan(-1);
    const body = sdk.slice(classStart);
    const skip = new Set(["Revit", "Log", "Call", "Dispose"]);
    const methods = [...body.matchAll(/^\s*public\s+(?:[\w<>?,.()\[\]\s]+?)\s+([A-Z]\w*)\s*\(/gm)]
      .map(m => m[1]!)
      .filter(name => !skip.has(name));
    expect(methods.length).toBeGreaterThanOrEqual(21);
    const reg = JSON.parse(readFileSync(join(here, "../src/vendor/mushy-author/registry/pieces-registry.json"), "utf8")) as {
      verbs: Array<{ name: string; hosts: { revit: { status: string; impl: string } | null } }>;
    };
    const revitImplemented = reg.verbs.filter(v => v.hosts.revit?.status === "implemented");
    for (const method of methods) {
      expect(
        revitImplemented.some(v => v.hosts.revit!.impl === `Ctx.Rv.${method}`),
        `Missing implemented Revit verb for Ctx.Rv.${method}`,
      ).toBe(true);
    }
  });
});

describe("Branch authoring v3 infrastructure invariants", () => {
  afterEach(() => {
    setBranchCompileCheckForTests(null);
    setBranchMathEvalForTests(null);
  });

  it("keeps leaf-std.csx v3 net48/load-safe and keeps LEAF_STD_SIGNATURES synchronized with leafCallHint", () => {
    expect(LEAF_STD_CSX).not.toContain("${");
    expect(LEAF_STD_CSX).not.toContain("\\");
    expect(LEAF_STD_CSX).not.toContain("=>");
    expect(LEAF_STD_CSX).not.toContain("Math.Clamp");
    expect(LEAF_STD_CSX).not.toContain("double.IsFinite");
    expect(LEAF_STD_CSX).not.toMatch(/\.ConstantWidth\b/);
    const v3Helpers = [
      "Leaf_TryBounds", "Leaf_TryBox", "Leaf_LockedLayers", "Leaf_UnlockedEntities",
      "Leaf_DrawingBounds", "Leaf_Translate", "Leaf_Place", "Leaf_CopyEntity", "Leaf_CopyPlace",
      "Leaf_PointInPoly", "Leaf_RectInPoly", "Leaf_ConvexHull", "Leaf_OffsetConvex",
      "Leaf_ClipHalfPlane", "Leaf_FillConvexPoly", "Leaf_SamplePath", "Leaf_AllocateCounts",
      "Leaf_ShelfPack", "Leaf_DropGravity", "Leaf_OrderNearest", "Leaf_FitInTriangleScale",
    ];
    for (const helper of v3Helpers) {
      expect(LEAF_STD_CSX).toContain(`${helper}(`);
      const hint = leafCallHint([`main.csx(10,5): CS1501: No overload for method '${helper}' takes 0 arguments`]);
      expect(hint, `leafCallHint missed ${helper}`).toContain(helper);
    }
    const sigLines = LEAF_STD_SIGNATURES.split("\n").filter(Boolean);
    for (const line of sigLines) {
      const m = /^(.+? (Leaf_\w+)(?:<\w+>)?\([^)]*\))/.exec(line);
      expect(m, `Unparseable LEAF_STD_SIGNATURES line: ${line}`).not.toBeNull();
    }
    const prompt = branchTargetPrompt();
    expect(prompt).not.toContain('ent.Layer == "PANELS"');
    expect(prompt).not.toContain('ent.Layer == "AREA-MARKS"');

    // Addendum & L9: withLeafStd injects #load when only a lib/*.csx calls Leaf_*, and strips hostile leaf-std.csx
    const libOnly = withLeafStd({ "main.csx": "return Helper();", "lib/helper.csx": "double Helper() { return Leaf_FitInTriangleScale(10, 10, 20); }" });
    expect(libOnly["main.csx"]).toMatch(/^#load "lib\/leaf-std\.csx"\n/);
    const stripped = withLeafStdProposal({ main_csx: "return 1;", lib: { "leaf-std.csx": "// spoof", "../bad.csx": "// bad" } }) as { lib: Record<string, unknown> };
    expect(Object.hasOwn(stripped.lib, "leaf-std.csx")).toBe(false);
  });

  it("keeps DeepSeek thinking enabled by default and recovers once from a zero-call length truncation", async () => {
    const dir = mkdtempSync(join(tmpdir(), "branch-trunc-"));
    const prevEnv = { ...AVAILABLE_ENV, LEAF_STANDARD_SERVICES_ENV: "staging", LEAF_STUDIO_PROVIDER_MAX_USD: "5",
      LEAF_STUDIO_GATEWAY: "1", LEAF_STUDIO_GATEWAY_AUTHOR: "1",
      STUDIO_GATEWAY_OPENROUTER_KEY_61636D65: "sk-or-test-key" };
    const model = "deepseek/deepseek-v4.1-flash";
    const proposal = {
      name: "trunc-recover", version: "1.0.0", description: "Recover from length truncation.",
      params: { type: "object", properties: {}, required: [], additionalProperties: false },
      returns: { type: "object", properties: { ok: { type: "boolean" } }, required: ["ok"] },
      capabilities: ["drawing.read"], hosts: { min_release: 2023, min_host_api: 1 },
      timeout_ms: 10000, idempotent: true, main_csx: "return new { ok = true };", lib: {},
    };
    let stepCalls = 0;
    let alwaysTruncate = false;
    let seenNudge = false;
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      if (String(url).endsWith("/models")) {
        return Response.json({
          data: [{
            id: model,
            supported_parameters: ["tools", "reasoning"],
            architecture: { output_modalities: ["text"] },
            context_length: 262144,
            top_provider: { max_completion_tokens: 32768 },
            pricing: { prompt: "0.00000014", completion: "0.00000042" },
          }],
        });
      }
      const body = JSON.parse(String(init?.body)) as { messages: Array<{ role: string; content: string }>; reasoning?: unknown };
      expect(body.reasoning).toBeUndefined();
      stepCalls++;
      if (stepCalls === 1 || alwaysTruncate) {
        const chunks = [
          { choices: [{ index: 0, delta: { content: "" }, finish_reason: "length" }] },
          { choices: [], usage: { prompt_tokens: 100, completion_tokens: 32768, cost: 0.01 } },
        ];
        return new Response(chunks.map(c => "data: " + JSON.stringify(c) + "\n\n").join("") + "data: [DONE]\n\n",
          { headers: { "content-type": "text/event-stream" } });
      }
      seenNudge = body.messages.some(m => m.role === "user" && m.content.includes("hit the output length limit before calling a tool"));
      const args = JSON.stringify(proposal);
      const chunks = [
        { choices: [{ index: 0, delta: { tool_calls: [{ index: 0, id: "call-rec", function: { name: "submitBranchToolProposal", arguments: args } }] }, finish_reason: "tool_calls" }] },
        { choices: [], usage: { prompt_tokens: 120, completion_tokens: 80, cost: 0.001 } },
      ];
      return new Response(chunks.map(c => "data: " + JSON.stringify(c) + "\n\n").join("") + "data: [DONE]\n\n",
        { headers: { "content-type": "text/event-stream" } });
    });
    setBranchCompileCheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));
    setBranchCompileNet48CheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));
    try {
      const chatGw = await resolveGateway("acme", { preset: "openrouter", model }, prevEnv, false);
      const authorGw = await resolveGateway("acme", { preset: "openrouter", model }, prevEnv, true);
      expect(chatGw.effort).toBeUndefined();
      expect(authorGw.effort).toBeUndefined();

      await createModelRouteAdmin({ grantsDir: dir, env: prevEnv }).set("acme", { choice: "gateway", model });
      const route = await createBranchRoute(dir, prevEnv)("acme");
      expect(route).not.toBeNull();
      let submitted = false;
      const res = await route!.runner({
        description: "build tool", systemPrompt: branchTargetPrompt(), repoDir: dir,
        grant: { kind: "api_key", apiKey: "unused" },
        fsTenantRepo: { root: dir, readFile: () => "", exists: () => false, listDir: () => [] },
        submitBranchToolProposal: async () => {
          submitted = true;
          return {
            manifest: {} as never, package_path: "branch-tools/trunc-recover", files: ["main.csx"], contents: {}, package_digest: "d",
          };
        },
      });
      expect(submitted).toBe(true);
      expect(res.telemetry?.turns).toBe(1);
      // M-1: Settled tokens from the truncated attempt (100/32768) plus retry (120/80) match ProviderSpend.
      expect(res.telemetry?.input_tokens).toBe(220);
      expect(res.telemetry?.output_tokens).toBe(32848);
      expect(stepCalls).toBe(2);
      expect(seenNudge).toBe(true);

      // A second consecutive truncation fails cleanly with provider_response_truncated (never loops).
      stepCalls = 0;
      alwaysTruncate = true;
      await expect(route!.runner({
        description: "build tool 2", systemPrompt: branchTargetPrompt(), repoDir: dir,
        grant: { kind: "api_key", apiKey: "unused" },
        fsTenantRepo: { root: dir, readFile: () => "", exists: () => false, listDir: () => [] },
        submitBranchToolProposal: async () => ({
          manifest: {} as never, package_path: "branch-tools/trunc-recover", files: ["main.csx"], contents: {}, package_digest: "d",
        }),
      })).rejects.toMatchObject({ code: "provider_response_truncated" });
      expect(stepCalls).toBe(2);
    } finally {
      fetchSpy.mockRestore();
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("enforces stageBranchLib call and byte caps and reports crashed eval-math as failed not unavailable", async () => {
    const dir = mkdtempSync(join(tmpdir(), "branch-v3-caps-"));
    try {
      const registered = new Map<string, (args: Record<string, unknown>) => Promise<{ content: Array<{ type: "text"; text: string }>; isError?: boolean }>>();
      setBranchCompileCheckForTests(async () => ({
        status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 },
      }));
      await runBranchTargetSession({
        description: "cap check", systemPrompt: branchTargetPrompt(), repoDir: dir,
        grant: { kind: "api_key", apiKey: "unused" },
        fsTenantRepo: { root: dir, readFile: () => "", exists: () => false, listDir: () => [] },
        submitBranchToolProposal: async () => ({
          manifest: {} as never, package_path: "branch-tools/c", files: ["main.csx"], contents: {}, package_digest: "d",
        }),
      }, {
        responses: {
          tool(name, _d, _s, handler) { registered.set(name, handler); return name; },
          createSdkMcpServer: o => o,
          query: () => ({
            close() {},
            async *[Symbol.asyncIterator]() {
              const stage = registered.get("stageBranchLib")!;
              // L4: cumulative staged byte cap (400 KiB) blocks two 210 KiB modules
              expect((await stage({ filename: "a.csx", source: "// " + "a".repeat(210 * 1024) })).isError).toBeUndefined();
              const overBytes = await stage({ filename: "b.csx", source: "// " + "b".repeat(210 * 1024) });
              expect(overBytes.isError).toBe(true);
              expect(overBytes.content[0]!.text).toContain("400 KiB");
              // M6: 24-call cap per session
              for (let i = 1; i < 24; i++) {
                expect((await stage({ filename: "a.csx", source: `// v${i}` })).isError).toBeUndefined();
              }
              const call25 = await stage({ filename: "a.csx", source: "// v25" });
              expect(call25.isError).toBe(true);
              expect(call25.content[0]!.text).toContain("max 24");
              await registered.get("submitBranchToolProposal")!({
                name: "c", version: "1.0.0", description: "c", params: {}, returns: {},
                capabilities: ["drawing.read"], hosts: { min_release: 2023, min_host_api: 1 },
                timeout_ms: 1000, idempotent: true, main_csx: "return 1;", lib: {},
              });
              yield { type: "result", subtype: "success", usage: { input_tokens: 1, output_tokens: 1 }, num_turns: 1 };
            },
          }),
        },
        acceptedGraceMs: 10,
      });

      // M5 + H1: child process crash returns failed/crashed (never unavailable) and receives hard GC heap limit env
      const envProbe = await branchMathEval({ code: "", entry_expression: "1" }, {
        command: [process.execPath, "-e", 'console.log(JSON.stringify({schema:"leaf.eval-math.v1",ok:true,result:{heap:process.env.DOTNET_GCHeapHardLimit,diag:process.env.DOTNET_EnableDiagnostics},stdout:"",ms:1}))', "--"],
      });
      expect(envProbe).toMatchObject({ status: "ok", result: { heap: "0x10000000", diag: "0" } });
      const crashed = await branchMathEval({ code: "", entry_expression: "1" }, {
        command: [process.execPath, "-e", "process.exit(134)", "--"],
      });
      expect(crashed).toMatchObject({ status: "failed", decision: "crashed" });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("stages, pre-checks, merges lib modules and enforces testBranchMath caps and graceful fallback", async () => {
    const dir = mkdtempSync(join(tmpdir(), "branch-v3-"));
    try {
      const registered = new Map<string, (args: Record<string, unknown>) => Promise<{ content: Array<{ type: "text"; text: string }>; isError?: boolean }>>();
      let capturedProposal: Record<string, unknown> | undefined;
      let compilePreChecks = 0;
      setBranchCompileCheckForTests(async (_name, files) => {
        compilePreChecks++;
        if ((files["lib/bad.csx"] ?? "").includes("BROKEN")) {
          return {
            status: "refused", decision: "compile_failed",
            diagnostics: ["lib/bad.csx(1,1): V19-01: Case-sensitive AutoCAD layer comparison."],
            structured: [{ file: "lib/bad.csx", line: 1, column: 1, code: "V19-01", message: "Case-sensitive AutoCAD layer comparison." }],
            ms: 1, summary: { pass: false, decision: "compile_failed", errors: 1 },
          };
        }
        return { status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } };
      });
      setBranchMathEvalForTests(async req => {
        if (req.entry_expression === "unavailable") return { status: "unavailable", code: "not_configured", ms: 0 };
        return { status: "ok", result: { loaded: Object.keys(req.libs ?? {}).sort(), expr: req.entry_expression }, stdout: "", ms: 5 };
      });

      const sdk: BranchAuthorSdk = {
        tool(name, _desc, _shape, handler) { registered.set(name, handler); return name; },
        createSdkMcpServer: options => options,
        query: () => ({
          close() {},
          async *[Symbol.asyncIterator]() {
            const stage = registered.get("stageBranchLib")!;
            const math = registered.get("testBranchMath")!;
            const submit = registered.get("submitBranchToolProposal")!;
            expect(stage).toBeDefined();
            expect(math).toBeDefined();

            // Invalid name and leaf-std.csx refused
            expect((await stage({ filename: "leaf-std.csx", source: "// x" })).isError).toBe(true);
            expect((await stage({ filename: "../evil.csx", source: "// x" })).isError).toBe(true);
            expect((await stage({ filename: "r.csx", source: '#r "System.IO"' })).isError).toBe(true);

            // Failed pre-check does not store broken lib or consume submit attempts
            const bad = await stage({ filename: "bad.csx", source: "// BROKEN" });
            expect(bad.isError).toBe(true);
            expect(bad.content[0]!.text).toContain("V19-01");

            // Valid stage stores modules
            const ok1 = await stage({ filename: "geom.csx", source: "double Half(double x) { return x * 0.5; }" });
            expect(ok1.isError).toBeUndefined();
            expect(JSON.parse(ok1.content[0]!.text)).toMatchObject({ status: "STAGED", filename: "geom.csx", compile_checked: true });
            const ok2 = await stage({ filename: "override.csx", source: "int X() { return 1; }" });
            expect(ok2.isError).toBeUndefined();

            // testBranchMath receives staged libs, degrades gracefully on unavailable, and caps at 4 calls
            const m1 = await math({ code: "", entry_expression: "Half(10)" });
            expect(m1.isError).toBeUndefined();
            expect(JSON.parse(m1.content[0]!.text)).toMatchObject({
              status: "OK", result: { loaded: ["geom.csx", "override.csx"] }, remaining_calls: 3,
            });
            const m2 = await math({ code: "", entry_expression: "unavailable" });
            expect(m2.isError).toBeUndefined();
            expect(JSON.parse(m2.content[0]!.text)).toMatchObject({ status: "UNAVAILABLE", remaining_calls: 2 });
            await math({ code: "", entry_expression: "1+1" });
            await math({ code: "", entry_expression: "2+2" });
            const m5 = await math({ code: "", entry_expression: "3+3" });
            expect(m5.isError).toBe(true);
            expect(m5.content[0]!.text).toContain("max 4");

            // submitBranchToolProposal merges stagedLibs under explicit proposal.lib keys
            const sub = await submit({
              name: "v3-demo", version: "1.0.0", description: "demo",
              params: { type: "object", properties: {} }, returns: { type: "object" },
              capabilities: ["drawing.read"], hosts: { min_release: 2023, min_host_api: 1 },
              timeout_ms: 10000, idempotent: true, main_csx: "return new { ok = true };",
              lib: { "override.csx": "int X() { return 2; }" },
            });
            expect(sub.isError).toBeUndefined();
            yield { type: "result", subtype: "success", usage: { input_tokens: 10, output_tokens: 5 }, num_turns: 1 };
          },
        }),
      };

      await runBranchTargetSession({
        description: "v3 stage and math test", systemPrompt: branchTargetPrompt(), repoDir: dir,
        grant: { kind: "api_key", apiKey: "unused" },
        fsTenantRepo: { root: dir, readFile: () => "", exists: () => false, listDir: () => [] },
        submitBranchToolProposal: async proposal => {
          capturedProposal = proposal as Record<string, unknown>;
          return { manifest: {} as never, package_path: "branch-tools/v3-demo", files: ["main.csx"], contents: {}, package_digest: "d" };
        },
      }, { responses: sdk, acceptedGraceMs: 10 });

      expect(compilePreChecks).toBe(3);
      expect(capturedProposal?.lib).toEqual({
        "geom.csx": "double Half(double x) { return x * 0.5; }",
        "override.csx": "int X() { return 2; }",
      });

      // Unconfigured branchMathEval degrades cleanly without throwing
      setBranchMathEvalForTests(null);
      const prevBin = process.env.LEAF_BRANCH_COMPILE_BIN;
      delete process.env.LEAF_BRANCH_COMPILE_BIN;
      try {
        expect(await branchMathEval({ code: "", entry_expression: "1+1" })).toMatchObject({ status: "unavailable", code: "not_configured" });
      } finally {
        if (prevBin !== undefined) process.env.LEAF_BRANCH_COMPILE_BIN = prevBin;
      }

      // Archicad target does not register Branch-only stageBranchLib / testBranchMath tools
      const archicadTools = new Set<string>();
      await runBranchTargetSession({
        target: "archicad", description: "archicad check", systemPrompt: "unused", repoDir: dir,
        grant: { kind: "api_key", apiKey: "unused" },
        fsTenantRepo: { root: dir, readFile: () => "", exists: () => false, listDir: () => [] },
        submitBranchToolProposal: async () => ({
          manifest: {} as never, package_path: "archicad-tools/a", files: ["main.csx"], contents: {}, package_digest: "d",
        }),
      }, {
        responses: {
          tool(name, _d, _s, handler) {
            archicadTools.add(name);
            if (name === "submitBranchToolProposal") registered.set("ac_submit", handler);
            return name;
          },
          createSdkMcpServer: o => o,
          query: () => ({
            close() {},
            async *[Symbol.asyncIterator]() {
              await registered.get("ac_submit")!({
                name: "a", version: "1.0.0", description: "a", params: {}, returns: {},
                capabilities: [], hosts: { archicad_min: 28 }, timeout_ms: 1000, idempotent: true, main_csx: "return 1;", lib: {},
              });
              yield { type: "result", subtype: "success", usage: { input_tokens: 1, output_tokens: 1 }, num_turns: 1 };
            },
          }),
        },
        acceptedGraceMs: 10,
      });
      expect(archicadTools.has("stageBranchLib")).toBe(false);
      expect(archicadTools.has("testBranchMath")).toBe(false);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("Branch execution verification loop (S9 / V20)", () => {
  afterEach(() => {
    setBranchCompileCheckForTests(null);
    setBranchCompileNet48CheckForTests(null);
    setBranchExecRunnerForTests(null);
  });

  const baseProposal = (overrides: Record<string, unknown> = {}) => ({
    name: "exec-demo",
    version: "1.0.0",
    description: "Place markers inside the boundary.",
    params: { type: "object", properties: {}, required: [], additionalProperties: false },
    returns: { type: "object", properties: { placed: { type: "integer" } }, required: ["placed"] },
    capabilities: ["drawing.read", "drawing.write"],
    hosts: { min_release: 2023, min_host_api: 1 },
    timeout_ms: 15000,
    idempotent: false,
    main_csx: "return new { placed = 1 };",
    lib: {},
    ...overrides,
  });

  function makeAuthorLoopForExec(
    proposals: Array<Record<string, unknown>>,
    execRunner: BranchExecRunner,
    onToolReply?: (attempt: number, reply: { text: string; isError?: boolean }) => void,
  ) {
    const repo = new FakeTenantRepoProvider(FIXTURE);
    let submitIdx = 0;
    const branchRunner: BranchAuthorInput["submitBranchToolProposal"] extends never ? never : (input: BranchAuthorInput) => Promise<{ preview: string }> =
      input => runBranchTargetSession(input, {
        acceptedGraceMs: 10,
        responses: {
          tool(name, _d, _s, handler) {
            if (name === "submitBranchToolProposal") (this as unknown as { submit?: typeof handler }).submit = handler;
            return name;
          },
          createSdkMcpServer: o => o,
          query() {
            const self = this as unknown as { submit?: (args: Record<string, unknown>) => Promise<{ content: Array<{ type: "text"; text: string }>; isError?: boolean }> };
            return {
              close() {},
              async *[Symbol.asyncIterator]() {
                while (submitIdx < proposals.length) {
                  const idx = submitIdx++;
                  const reply = await self.submit!(proposals[idx]!);
                  onToolReply?.(idx + 1, { text: reply.content[0]?.text ?? "", isError: reply.isError });
                  if (!reply.isError) break;
                }
                yield { type: "result", subtype: "success", usage: { input_tokens: 10, output_tokens: 5 }, num_turns: submitIdx };
              },
            };
          },
        },
      });
    const loop = new AuthorLoop({
      oauth: new FakeOAuthGrantProvider(),
      tenantRepo: repo,
      broker: new FakeBrokerApsClient(),
      agentRunner: new FakeAgentRunner(),
      branchExecRunner: execRunner,
      customizationCoordination: {
        recordStaged: async () => {},
        authorizePublish: async () => {},
      },
    }, branchRunner);
    return { loop, repo };
  }

  async function stageExecTest(
    loop: AuthorLoop,
    description: string,
    drawingSeed?: Record<string, unknown>,
  ) {
    const { base_commit } = await loop.ensureRepository("tenant-s9");
    return loop.stage("tenant-s9", description, {
      changeSetId: "11111111-2222-4333-8444-555555555555",
      expectedBaseSha: base_commit,
      platformRelease: "test-s9",
      workspaceContractDigest: "a".repeat(64),
      idempotencyKey: "k-s9",
      target: "branch",
      ...(drawingSeed ? { drawingSeed } : {}),
    });
  }

  it("passes on 1st run (creation and geometric repositioning) and uses bundled stress fixture when no project drawing exists", async () => {
    setBranchCompileCheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));
    setBranchCompileNet48CheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));

    const seenReqs: BranchExecRunRequest[] = [];
    // Repositioning tool (like T01 Cat Mosaic): created=[], updated=["4D"] with real displacement.
    const { loop } = makeAuthorLoopForExec([baseProposal()], async req => {
      seenReqs.push(req);
      return {
        status: "ran",
        ms: 12,
        output: {
          ok: true,
          mode: "emulate",
          ms: 12,
          delta: { created: [], updated: ["4D"], erased: [] },
          elements: [{ handle: "4D", type: "Polyline", layer: "POLYS", points: [[4976, 2970], [4992, 2970], [4992, 2979], [4976, 2979]], closed: true }],
          returned: { moved: 1 },
        },
      };
    });

    const staged = await stageExecTest(loop, "Reposition objects into a cat silhouette.");
    expect(seenReqs).toHaveLength(1);
    expect(seenReqs[0]!.drawingSeed).toBe(STRESS_FIXTURE_DRAWING_SEED);
    expect(staged.exec_attempts).toEqual([
      expect.objectContaining({ n: 1, status: "pass", drawing: "fixture", created: 0, updated: 1, erased: 0 }),
    ]);
  });

  it("feeds runtime diagnostic back on failure and succeeds after 1 repair turn", async () => {
    setBranchCompileCheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));
    setBranchCompileNet48CheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));

    const replies: Array<{ attempt: number; text: string; isError?: boolean }> = [];
    let runs = 0;
    const { loop } = makeAuthorLoopForExec(
      [baseProposal({ main_csx: "// broken no-op\nreturn new { placed = 0 };" }), baseProposal({ main_csx: "// fixed\nreturn new { placed = 2 };" })],
      async () => {
        runs++;
        if (runs === 1) {
          return {
            status: "ran",
            ms: 8,
            output: { ok: true, mode: "emulate", ms: 8, delta: { created: [], updated: [], erased: [] }, elements: [], returned: { placed: 0 } },
          };
        }
        return {
          status: "ran",
          ms: 9,
          output: {
            ok: true,
            mode: "emulate",
            ms: 9,
            delta: { created: ["100"], updated: [], erased: [] },
            elements: [{ handle: "100", type: "Circle", layer: "MARKERS", center: [5000, 3000], radius: 4 }],
            returned: { placed: 2 },
          },
        };
      },
      (attempt, reply) => replies.push({ attempt, ...reply }),
    );

    const staged = await stageExecTest(loop, "Place markers inside the boundary.");
    expect(runs).toBe(2);
    expect(replies[0]).toMatchObject({ attempt: 1, isError: true });
    expect(replies[0]!.text).toContain("V20");
    expect(replies[0]!.text).toContain("no_effect");
    expect(replies[1]).toMatchObject({ attempt: 2, isError: undefined });
    expect(staged.exec_attempts).toHaveLength(2);
    expect(staged.exec_attempts![0]).toMatchObject({ n: 1, status: "failed", code: "no_effect" });
    expect(staged.exec_attempts![1]).toMatchObject({ n: 2, status: "pass", created: 1 });
  });

  it("stops after at most 1 repair turn and returns an honest failure when execution still fails", async () => {
    setBranchCompileCheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));
    setBranchCompileNet48CheckForTests(async () => ({ status: "accept", allowlistSha256: "a".repeat(64), ms: 1, summary: { pass: true, decision: "accept", errors: 0 } }));

    let runs = 0;
    const { loop } = makeAuthorLoopForExec(
      [baseProposal(), baseProposal(), baseProposal()],
      async () => {
        runs++;
        return {
          status: "ran",
          ms: 5,
          output: {
            ok: false,
            mode: "emulate",
            error: "script_error",
            log: [{ level: "error", message: `NullReferenceException on attempt ${runs}` }],
            delta: { created: [], updated: [], erased: [] },
            elements: [],
          },
        };
      },
    );

    await expect(stageExecTest(loop, "Place markers inside the boundary.")).rejects.toMatchObject({
      status: 422,
      message: expect.stringContaining("Tool execution verification failed after one repair attempt (runtime_error)"),
      reason: expect.objectContaining({
        code: "branch_author_exec_failed",
        rule: "V20",
        exec_code: "runtime_error",
        submit_calls: 2,
        repair_stop: "exec_limit",
      }),
    });
    expect(runs).toBe(2);
  });

  it("catches locked layer violations, zero-displacement no-ops, and boundary violations without false positives on legends or unconfigured runners", async () => {
    const manifest = prepareBranchPackage(baseProposal({
      params: {
        type: "object",
        properties: {
          boundary: { type: "string", "x-leaf-pick": { prompt: "Pick boundary", dxf: ["LWPOLYLINE"], closed: true } },
        },
        required: ["boundary"],
        additionalProperties: false,
      },
      hosts: { min_release: 2023, min_host_api: 2 },
    }), "branch-author:test").manifest;
    const files = { "main.csx": "return new { placed = 1 };", "tool.json": JSON.stringify(manifest) };

    // 1. Locked-layer mutation caught (handle 61 on LOCKED-REF)
    const lockedMut = await branchExecVerify({
      packageName: manifest.name,
      manifest,
      files,
      description: "Place tables inside the boundary",
      runner: async () => ({
        status: "ran",
        ms: 5,
        output: {
          ok: true,
          delta: { created: [], updated: ["61"], erased: [] },
          elements: [{ handle: "61", type: "Polyline", layer: "LOCKED-REF", points: [[5125, 2905], [5139, 2905], [5139, 2915], [5125, 2915]], closed: true }],
        },
      }),
    });
    expect(lockedMut).toMatchObject({ status: "failed", code: "locked_layer_violation" });

    // 2. Identity-transform no-op caught (handle 4D unchanged coordinates, including inherited layer color)
    const identityNoop = await branchExecVerify({
      packageName: manifest.name,
      manifest,
      files,
      description: "Move entities",
      runner: async () => ({
        status: "ran",
        ms: 5,
        output: {
          ok: true,
          delta: { created: [], updated: ["4D"], erased: [] },
          elements: [{ handle: "4D", type: "Polyline", layer: "POLYS", color: "#0000ff", points: [[4926, 2940], [4942, 2940], [4942, 2949], [4926, 2949]], closed: true }],
        },
      }),
    });
    expect(identityNoop).toMatchObject({ status: "failed", code: "no_effect" });

    // 3. Picked boundary synthesized (handle 42) + concave notch leak caught
    let pickedArg: unknown;
    const outOfBoundary = await branchExecVerify({
      packageName: manifest.name,
      manifest,
      files,
      description: "Pack tables inside the picked boundary",
      runner: async req => {
        pickedArg = req.args.boundary;
        return {
          status: "ran",
          ms: 5,
          output: {
            ok: true,
            delta: { created: ["200"], updated: [], erased: [] },
            // Placed inside the upper-left concave notch of BOUNDARY (4840..4960, 3045..3120)
            elements: [{ handle: "200", type: "Polyline", layer: "TABLES", points: [[4870, 3070], [4900, 3070], [4900, 3090], [4870, 3090]], closed: true }],
          },
        };
      },
    });
    expect(pickedArg).toBe("42");
    expect(outOfBoundary).toMatchObject({ status: "failed", code: "boundary_violation" });

    // 4. Inside boundary + external legend/schedule annotation passes cleanly (zero false positives)
    const withLegend = await branchExecVerify({
      packageName: manifest.name,
      manifest,
      files,
      description: "Pack tables inside the picked boundary with a legend",
      runner: async () => ({
        status: "ran",
        ms: 5,
        output: {
          ok: true,
          delta: { created: ["200", "201", "202"], updated: [], erased: [] },
          elements: [
            { handle: "200", type: "Polyline", layer: "TABLES", points: [[4980, 2960], [5020, 2960], [5020, 2990], [4980, 2990]], closed: true },
            { handle: "201", type: "MText", layer: "TABLES", position: [5250, 3150], text: "TOTAL: 1" },
            { handle: "202", type: "Polyline", layer: "SITE-LEGEND", points: [[5200, 3100], [5300, 3100], [5300, 3140], [5200, 3140]], closed: true },
          ],
        },
      }),
    });
    expect(withLegend).toMatchObject({ status: "pass" });

    // 5. Graceful skip when LEAF_BRANCH_EMULATE_BIN is not configured
    const prevBin = process.env.LEAF_BRANCH_EMULATE_BIN;
    delete process.env.LEAF_BRANCH_EMULATE_BIN;
    try {
      const skipped = await branchExecVerify({ packageName: manifest.name, manifest, files, description: "Place tables" });
      expect(skipped).toMatchObject({ status: "skipped", reason: "not_configured" });
    } finally {
      if (prevBin !== undefined) process.env.LEAF_BRANCH_EMULATE_BIN = prevBin;
    }
  });
});
