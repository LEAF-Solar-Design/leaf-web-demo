import { afterEach, describe, expect, it, vi } from "vitest";
import { directStep } from "../src/ports/impl/chatCompletionsTransport.js";
import { resolveGateway, withGatewayKey } from "../src/ports/impl/gatewayProvider.js";
import { ceiling, ProviderSpend } from "../src/ports/impl/providerSpend.js";

const model = "vendor/chat";
const prefix = "[gateway-capture] ";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

async function send(servicesEnv: string | undefined, flag?: string, prompt = "hello") {
  vi.stubEnv("LEAF_STANDARD_SERVICES_ENV", servicesEnv);
  vi.stubEnv("LEAF_GATEWAY_CAPTURE", flag);
  const log = vi.spyOn(console, "log").mockImplementation(() => {});
  const request = vi.fn(async (_url: unknown, _init?: RequestInit) => Response.json({
    choices: [{ message: { content: "ok" }, finish_reason: "stop" }],
    usage: { prompt_tokens: 20, completion_tokens: 3, cost: 0.0001 },
  }));
  vi.stubGlobal("fetch", request);
  const env = { LEAF_STUDIO_PROVIDER_MAX_USD: "2", LEAF_TURN_BUDGET_MAX_USD: "1" };
  const gateway = await withGatewayKey("test-only-key", () => resolveGateway("acme",
    { preset: "openrouter", model }, env, false, async () => Response.json({ data: [
      { id: model, context_length: 128000, supported_parameters: ["tools"],
        pricing: { prompt: 1e-6, completion: 1e-5 } },
    ] })));
  const spend = new ProviderSpend({ provider: "gateway", model }, gateway.rate, ceiling(env));
  await directStep({ gateway, spend, apiKey: gateway.apiKey },
    [{ type: "text", text: prompt, cache_control: { type: "ephemeral" } }], [], [],
    new AbortController().signal, () => {});
  return { log, wire: String(request.mock.calls[0][1]?.body) };
}

describe("gateway request capture privacy", () => {
  it.each(["staging", " Local "])("captures only the filtered request body in %s", async servicesEnv => {
    const { log, wire } = await send(servicesEnv);
    expect(log).toHaveBeenCalledTimes(1);
    const [line] = log.mock.calls[0];
    expect(line.startsWith(prefix)).toBe(true);
    expect(line).not.toMatch(/test-only-key|Authorization|cache_control/);
    expect(JSON.parse(line.slice(prefix.length))).toEqual({
      turn_id: null, model, captured_at: expect.any(String), body: JSON.parse(wire),
    });
  });

  it.each(["production", "unknown", undefined])("fails closed in %s", async servicesEnv => {
    expect((await send(servicesEnv)).log).not.toHaveBeenCalled();
  });

  it("respects the staging opt-out", async () => {
    expect((await send("staging", "0")).log).not.toHaveBeenCalled();
  });

  it("skips oversized UTF-8 lines without logging prompt content", async () => {
    const { log } = await send("staging", undefined, "界".repeat(80000));
    expect(log).toHaveBeenCalledTimes(1);
    expect(log.mock.calls[0][0]).toMatch(/^\[gateway-capture\] skipped: too large turn_id=null bytes=\d+$/);
  });
});
