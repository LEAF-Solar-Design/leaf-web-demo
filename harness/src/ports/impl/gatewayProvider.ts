import { createHash } from "node:crypto";
import { z } from "zod";
import { isStagingDeployment, tenantBase } from "./tenantProviderStore.js";
import { ProviderError, ceiling } from "./providerSpend.js";
import { gatewayPolicy } from "./gatewayModelPolicy.js";

const presets = Object.freeze({
  openrouter: Object.freeze({ label: "OpenRouter", models: "https://openrouter.ai/api/v1/models",
    endpoint: "https://openrouter.ai/api/v1/chat/completions" }),
  opencode_zen: Object.freeze({ label: "OpenCode Zen", models: "https://opencode.ai/inference/v1/models",
    endpoint: "https://opencode.ai/inference/openai/v1/chat/completions" }),
});
export const preset = z.enum(["openrouter", "opencode_zen"]);
type Preset = z.infer<typeof preset>;
export const selection = z.strictObject({ choice: z.literal("gateway"), preset: preset.default("openrouter"),
  model: z.string().min(1).max(128), effort: z.enum(["low", "medium", "high"]).optional() });
const record = selection.omit({ choice: true }).extend({ preset, provider: z.literal("gateway"), updated_at: z.iso.datetime() });
export type GatewayRecord = z.infer<typeof record>;
export function gatewayRecord(raw: unknown) {
  if ((raw as { provider?: unknown } | null)?.provider !== "gateway") return null;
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
function binding(tenant: string, id: Preset, env: NodeJS.ProcessEnv) {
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
  architecture: z.object({ output_modalities: z.array(z.string()) }).optional(),
  capabilities: z.object({ tools: z.object({ supported: z.boolean() }),
    output: z.object({ text: z.boolean() }).optional() }).optional(),
  api: z.object({ type: z.string().optional(), "chat-completions": z.object({}).optional() }).optional(),
  api_family: z.string().optional(), output_modalities: z.array(z.string()).optional(),
  modalities: z.object({ output: z.array(z.string()) }).optional(),
  context_length: positive.optional(),
  top_provider: z.object({ max_completion_tokens: positive.nullish() }).optional(),
  limit: z.object({ context: positive, output: positive.optional() }).optional(),
  pricing: textPrices.extend({ overrides: z.array(override).optional() }).optional(),
  cost: z.strictObject({ text: z.strictObject({
    input: z.strictObject({ price: amount, cache: z.strictObject({ read: amount.optional() }).optional() }),
    output: z.strictObject({ price: amount }),
  }) }).optional(),
});

export function onlineModel(id: string) {
  return /:online(?:$|:)/i.test(id);
}

function normalize(raw: unknown, id: Preset) {
  const m = metadata.safeParse(raw).data;
  if (!m || onlineModel(m.id) || /(?:^|[:-])free(?:$|:)/i.test(m.id)) return;
  const router = id === "openrouter";
  const tools = m.supported_parameters?.some(p => p === "tools" || p === "functions");
  const output = m.architecture?.output_modalities ?? m.output_modalities ?? m.modalities?.output;
  if (output && !output.includes("text")) return;
  if (router ? !tools : !(tools ?? m.capabilities?.tools.supported) ||
      (!m.api?.["chat-completions"] &&
       !["chat_completions", "openai-chat", "openai-compatible"].includes(m.api_family ?? m.api?.type ?? ""))) return;

  // Zen native cost is already USD/Mtok. OpenRouter (and legacy Zen pricing) use USD/token.
  const zen = !router && m.cost?.text;
  // Only one flat price source is understood for Zen, including legacy rows.
  if (!router && m.pricing && (zen || !flatPrices.safeParse(m.pricing).success)) return;
  const prices: z.infer<typeof flatPrices> | undefined = zen ? { prompt: zen.input.price, completion: zen.output.price,
    input_cache_read: zen.input.cache?.read } : m.pricing;
  // The gateway transport disables search and cache writes for every tier.
  if (!prices?.prompt || !prices.completion || prices.request) return;
  const scale = zen ? 1 : 1e6;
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
  const entry = router ? authors.find(a => a.id === m.id) : undefined;
  const window = m.context_length ?? m.limit?.context ?? entry?.context;
  if (!window) return;
  // Chat keeps the full catalog. Author requests must stay below the first
  // long-context threshold, including catalogs that mark it at exactly 200k.
  const author = entry && [base, ...tiers.filter(t => t.minPrompt < entry.context)]
    .every(t => t.input <= entry.prompt && t.output <= entry.completion) ? entry : undefined;
  return { id: m.id, label: m.id, supports_tools: true, author_supported: !!author, author,
    efforts: router && gatewayPolicy.reasoning.some(name => name === m.id) &&
      m.supported_parameters?.includes("reasoning") ? ["low","medium","high"] : [],
    context_length: window, rate: { ...base, tiers, window, reservePrice: { prompt: input, completion },
      maxOutput: Math.min(chat.output, m.top_provider?.max_completion_tokens ?? m.limit?.output ?? window, window) } };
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
    const models = list.data.map(item => normalize(item, id)).filter((item): item is Model => !!item);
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
  const max_price = {
    prompt: pin?.prompt ?? Math.min(chat.prompt, rate.reservePrice.prompt * chat.margin),
    completion: pin?.completion ?? Math.min(chat.completion, rate.reservePrice.completion * chat.margin),
    request: 0,
  };
  const provider = id === "openrouter" ? { ...routing, ...(pin ? { order: pin.order } : {}), max_price } : undefined;
  const window = Math.min(rate.window, pin?.context ?? rate.window);
  return { apiKey: key, endpoint: presets[id].endpoint, preset: id, effort: route.effort, provider,
    authorInputLimit: pin ? window : undefined,
    rate: { ...rate, window, version, reservePrice: provider?.max_price ?? rate.reservePrice,
      maxOutput: Math.min(rate.maxOutput, pin?.output ?? chat.output) }, invalidate: () => invalidate(tenant) };
}
export type Gateway = Awaited<ReturnType<typeof resolveGateway>>;
