import { AsyncLocalStorage } from "node:async_hooks";
import { createHash } from "node:crypto";
import { z } from "zod";
import { isStagingDeployment, tenantBase } from "./tenantProviderStore.js";
import { ProviderError, ceiling } from "./providerSpend.js";
import { gatewayPolicy } from "./gatewayModelPolicy.js";

const presets = Object.freeze({
  openrouter: Object.freeze({ label: "OpenRouter", models: "https://openrouter.ai/api/v1/models",
    endpoint: "https://openrouter.ai/api/v1/chat/completions" }),
});
export const preset = z.enum(["openrouter"]);
type Preset = z.infer<typeof preset>;
export const selection = z.strictObject({ choice: z.literal("gateway"), preset: preset.default("openrouter"),
  model: z.string().min(1).max(128), effort: z.enum(["low", "medium", "high"]).optional() });
const record = selection.omit({ choice: true }).extend({ preset, provider: z.literal("gateway"), updated_at: z.iso.datetime() });
export type GatewayRecord = z.infer<typeof record>;
export function gatewayRecord(raw: unknown) {
  const route = raw as { provider?: unknown; preset?: unknown } | null;
  if (route?.provider !== "gateway") return null;
  if (!preset.safeParse(route.preset).success) {
    throw new ProviderError("invalid_gateway_preset", 409);
  }
  const result = record.safeParse(raw);
  if (!result.success) throw new ProviderError("invalid_gateway_route", 400);
  return result.data;
}

export { ProviderError } from "./providerSpend.js";
export async function upstreamError(response: Response) {
  const body = await response.json().catch(() => null) as { error?: { code?: unknown; type?: unknown } } | null;
  const code = body?.error?.code ?? body?.error?.type;
  throw responseError(code, response.status, response.headers.get("retry-after"));
}
export function responseError(code: unknown, status: number, retry?: string | null) {
  const seconds = retry && /^\d{1,6}$/.test(retry) ? Number(retry) : undefined;
  if ([401, 403].includes(status)) return new ProviderError("provider_auth_unavailable");
  if (code === "context_length_exceeded") return new ProviderError("provider_context_exceeded");
  const quota = status === 402 || ["insufficient_quota", "insufficient_balance",
    "billing_hard_limit_reached", "quota_exceeded"].includes(String(code));
  if (quota || status === 429 || code === "rate_limit_exceeded") {
    return new ProviderError(quota ? "llm_quota_exhausted" : "llm_rate_limited", 429, seconds);
  }
  return new ProviderError("provider_temporarily_unavailable", 503);
}
export const UNAVAILABLE_GATEWAY_KEY = "sk-or-unavailable";
const gatewayKeyStore = new AsyncLocalStorage<string | undefined>();

export function withGatewayKey<T>(key: string | undefined, fn: () => Promise<T>): Promise<T> {
  const trimmed = typeof key === "string" ? key.trim() : "";
  if (!trimmed) return fn();
  return gatewayKeyStore.run(trimmed, fn);
}

/** True when the current call carries a usable per-turn gateway key (X-Leaf-Gateway-Key). */
export function hasRequestGatewayKey(): boolean {
  const key = gatewayKeyStore.getStore();
  return !!key && key !== UNAVAILABLE_GATEWAY_KEY;
}

function binding(tenant: string, id: Preset, env: NodeJS.ProcessEnv) {
  if (!preset.safeParse(id).success) return;
  const override = gatewayKeyStore.getStore();
  if (id === "openrouter" && override === UNAVAILABLE_GATEWAY_KEY) return;
  if (id === "openrouter" && override) return override;
  if (!isStagingDeployment(env) || env.LEAF_STUDIO_GATEWAY !== "1") return;
  const suffix = Buffer.from(tenantBase(tenant)).toString("hex").toUpperCase();
  return env["STUDIO_GATEWAY_" + id.toUpperCase() + "_KEY_" + suffix]?.trim();
}
export function gatewayOptions(tenant: string, env: NodeJS.ProcessEnv) {
  return preset.options.map(id => ({ id, label: presets[id].label, available: !!binding(tenant, id, env) }));
}
const amount = z.union([z.number(), z.string().regex(/^\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$/).transform(Number)])
  .pipe(z.number().nonnegative());
const positive = z.number().int().positive();
const flatPrices = z.strictObject({
  prompt: amount.optional(), completion: amount.optional(), input_cache_read: amount.optional(),
  internal_reasoning: amount.optional(), request: amount.optional(),
  input_cache_write: amount.optional(), web_search: amount.optional(),
});
const textPrices = flatPrices.catchall(amount);
const utcTime = z.number().int().min(0).max(2359).refine(t => t % 100 < 60);
const override = textPrices.extend({
  min_prompt_tokens: positive.optional(), utc_start: utcTime.optional(), utc_end: utcTime.optional(),
  utc_days: z.array(z.enum(["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"])).optional(),
});
const metadata = z.object({
  id: z.string().regex(/^[a-zA-Z0-9._:/-]{1,128}$/), supported_parameters: z.array(z.string()).optional(),
  output_modalities: z.array(z.string()).optional(),
  architecture: z.object({ output_modalities: z.array(z.string()) }).optional(),
  context_length: positive.optional(),
  top_provider: z.object({ max_completion_tokens: positive.nullish() }).optional(),
  pricing: textPrices.extend({ overrides: z.array(override).optional() }).optional(),
});

export function onlineModel(id: string) {
  return /:online(?:$|:)/i.test(id);
}

function normalize(raw: unknown) {
  const m = metadata.safeParse(raw).data;
  if (!m || onlineModel(m.id) || /(?:^|[:-])free(?:$|:)/i.test(m.id)) return;
  const tools = m.supported_parameters?.some(p => p === "tools" || p === "functions");
  const output = m.architecture?.output_modalities ?? m.output_modalities;
  if (output && !output.includes("text")) return;
  if (!tools) return;
  const prices = m.pricing;
  // The gateway transport disables search and cache writes for every tier.
  if (!prices?.prompt || !prices.completion || prices.request) return;
  const scale = 1e6;
  // Price the actual prompt at settlement, but reserve for the highest possible tier.
  const tiers = [];
  for (const tier of m.pricing?.overrides ?? []) {
    if (!tier.prompt || !tier.completion || tier.request) return;
    if ((tier.utc_start === undefined) !== (tier.utc_end === undefined) ||
        !(tier.min_prompt_tokens || tier.utc_days?.length || tier.utc_start !== undefined)) return;
    tiers.push({ minPrompt: tier.min_prompt_tokens ?? 0, start: tier.utc_start, end: tier.utc_end,
      days: tier.utc_days, input: tier.prompt * scale,
      cached: (tier.input_cache_read ?? tier.prompt) * scale,
      output: Math.max(tier.completion, tier.internal_reasoning ?? prices.internal_reasoning ?? 0) * scale });
  }
  tiers.sort((a, b) => b.minPrompt - a.minPrompt);
  const base = { input: prices.prompt * scale, cached: (prices.input_cache_read ?? prices.prompt) * scale,
    output: Math.max(prices.completion, prices.internal_reasoning ?? 0) * scale };
  const { chat, authors } = gatewayPolicy;
  const all = [base, ...tiers];
  if (all.some(t => t.input > chat.prompt || t.output > chat.completion || t.cached > t.input)) return;
  const input = Math.max(...all.map(t => t.input));
  const completion = Math.max(...all.map(t => t.output));
  const entry = authors.find(a => a.id === m.id);
  const window = m.context_length ?? entry?.context;
  if (!window) return;
  // A reviewed row stays author-eligible when the catalog headline price drifts. That headline is whichever
  // provider OpenRouter lists first (2026-12-16: Wafer at $0.05/$0.48 for DeepSeek V4.1 Flash), not the pinned
  // provider, and it silently disabled every build. Builds stay bounded without it: resolveGateway pins the reviewed
  // provider order with allow_fallbacks false and max_price at the reviewed price, so OpenRouter refuses the call
  // (fails closed) if the pinned provider ever charges more, and authorInputLimit keeps prompts below entry.context.
  // The chat ceiling and tier-shape checks above still drop malformed or over-ceiling rows entirely.
  const author = entry;
  return { id: m.id, label: m.id, supports_tools: true, author_supported: !!author, author,
    efforts: gatewayPolicy.reasoning.some(name => name === m.id) &&
      m.supported_parameters?.includes("reasoning") ? ["low","medium","high"] : [],
    context_length: window, rate: { ...base, tiers, window, reservePrice: { prompt: input, completion },
      // Provider ceiling only; resolveGateway applies the chat clamp or a build's reviewed author output.
      maxOutput: Math.min(m.top_provider?.max_completion_tokens ?? window, window) } };
}
type Model = NonNullable<ReturnType<typeof normalize>>;
const cache = new Map<string, { expires: number; hash: string; models: Model[] }>();
export function invalidate(tenant: string) {
  for (const id of preset.options) cache.delete(id + ":" + tenantBase(tenant));
}
export async function catalog(tenant: string, id: Preset, env: NodeJS.ProcessEnv, request = fetch, fresh = false) {
  const key = binding(tenant, id, env);
  if (!key) { invalidate(tenant); throw new ProviderError("provider_auth_unavailable"); }
  ceiling(env);
  const hash = createHash("sha256").update(key).digest("hex");
  const slot = id + ":" + tenantBase(tenant);
  const hit = cache.get(slot);
  if (!fresh && hit && hit.hash === hash && hit.expires > Date.now()) return hit.models;
  cache.delete(slot);
  try {
    const response = await request(presets[id].models, { redirect: "error", signal: AbortSignal.timeout(15000),
      headers: { Authorization: "Bearer " + key } });
    if (!response.ok) await upstreamError(response);
    const list = z.object({ data: z.array(z.unknown()).max(10000) }).parse(await response.json());
    const models = list.data.map(normalize).filter((item): item is Model => !!item);
    models.sort((a, b) => (a.author ? gatewayPolicy.authors.indexOf(a.author) : gatewayPolicy.authors.length)
      - (b.author ? gatewayPolicy.authors.indexOf(b.author) : gatewayPolicy.authors.length));
    if (cache.size >= 128) cache.delete(cache.keys().next().value!);
    cache.set(slot, { hash, expires: Date.now() + 300000, models });
    return models;
  } catch (error) {
    if (error instanceof ProviderError) throw error;
    throw new ProviderError("provider_temporarily_unavailable", 503);
  }
}
export async function resolveGateway(tenant: string, route: Pick<GatewayRecord,"preset"|"model"|"effort">,
    env: NodeJS.ProcessEnv, author = false, request = fetch) {
  const id = route.preset;
  const key = binding(tenant, id, env);
  if (!key) throw new ProviderError("provider_auth_unavailable");
  if (author && env.LEAF_STUDIO_GATEWAY_AUTHOR !== "1") throw new ProviderError("provider_model_author_unsupported");
  const model = (await catalog(tenant, id, env, request, true)).find(m => m.id === route.model);
  if (!model) throw new ProviderError("provider_model_tools_required");
  if (author && !model.author_supported) throw new ProviderError("provider_model_author_unsupported");
  if (route.effort && !model.efforts.includes(route.effort)) throw new ProviderError("invalid_effort", 400);
  if (binding(tenant, id, env) !== key) throw new ProviderError("provider_auth_unavailable");
  const pin = author ? model.author : undefined;
  const { rate } = model;
  const { chat, routing, version } = gatewayPolicy;
  // A reviewed model (policy row, looked up by id so catalog price drift cannot drop it) pins chat and builds alike
  // to its reviewed providers and prices: privacy (data_collection deny) fails closed, never to unnamed providers.
  const reviewed = pin ?? gatewayPolicy.authors.find(a => a.id === model.id);
  const max_price = {
    prompt: reviewed?.prompt ?? Math.min(chat.prompt, rate.reservePrice.prompt * chat.margin),
    completion: reviewed?.completion ?? Math.min(chat.completion, rate.reservePrice.completion * chat.margin),
    request: 0,
  };
  const provider = { ...routing, ...(reviewed ? { order: reviewed.order } : {}), max_price };
  const window = Math.min(rate.window, pin?.context ?? rate.window);
  // Chat keeps the full catalog window, so it reserves at least the catalog's top-tier price: a reviewed price that
  // only holds up to the policy context must never under-reserve a long-context chat turn. Builds keep the pin.
  const reservePrice = pin ? max_price : {
    prompt: Math.max(max_price.prompt, Math.min(chat.prompt, rate.reservePrice.prompt * chat.margin)),
    completion: Math.max(max_price.completion, Math.min(chat.completion, rate.reservePrice.completion * chat.margin)),
    request: 0,
  };
  return { apiKey: key, endpoint: presets[id].endpoint, preset: id, effort: route.effort, provider,
    authorInputLimit: pin ? window : undefined,
    rate: { ...rate, window, version, reservePrice,
      maxOutput: pin ? Math.min(rate.maxOutput, pin.output)
        : Math.min(rate.maxOutput, chat.output, reviewed?.output ?? chat.output) }, invalidate: () => invalidate(tenant) };
}
export type Gateway = Awaited<ReturnType<typeof resolveGateway>>;
