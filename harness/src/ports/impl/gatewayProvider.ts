import { createHash } from "node:crypto";
import { z } from "zod";
import { isStagingDeployment, tenantBase } from "./tenantProviderStore.js";
import { ceiling, rates, type RatedModel } from "./providerSpend.js";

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

export class ProviderError extends Error {
  constructor(readonly code: string, readonly status = 409, readonly retry?: number) {
    super(code);
  }
}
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
const metadata = z.object({
  id: z.string(), supported_parameters: z.array(z.string()).optional(),
  architecture: z.object({ output_modalities: z.array(z.string()) }).optional(),
  capabilities: z.object({ tools: z.object({ supported: z.boolean() }),
    output: z.object({ text: z.boolean() }).optional() }).optional(),
  api: z.object({ type: z.string() }).optional(), api_family: z.string().optional(),
  output_modalities: z.array(z.string()).optional(), context_length: z.number().int().positive().optional(),
  pricing: z.record(z.string(), z.union([z.string(), z.number()])).optional(),
});
function normalize(raw: unknown, id: Preset) {
  const m = metadata.safeParse(raw).data;
  if (!m) return;
  const router = id === "openrouter";
  const name = router ? m.id.replace(/^openai\//, "") : m.id;
  if ((router && m.id !== "openai/" + name) || !Object.hasOwn(rates, name)) return;
  const rate = rates[name as RatedModel];
  if ((m.context_length ?? rate.window) > rate.window) return;
  if (router) {
    if (!m.supported_parameters?.includes("tools") || !m.architecture?.output_modalities.includes("text")) return;
    if (!m.pricing?.prompt || !m.pricing.completion) return;
  } else if (!m.capabilities?.tools.supported || !(m.capabilities.output?.text || m.output_modalities?.includes("text")) ||
      !["chat_completions", "openai-chat", "openai-compatible"].includes(m.api_family ?? m.api?.type ?? "")) return;
  if (m.pricing && !Object.entries(m.pricing).every(([key, value]) => {
      const limit = key === "prompt" ? rate.input : key === "input_cache_read" ? rate.cached :
        key === "completion" ? rate.output : 0;
      return Number(value) >= 0 && Number(value) * 1e6 <= limit;
    })) return;
  return { id: m.id, label: m.id, supports_tools: true, author_supported: name === "gpt-5",
    efforts: name === "gpt-5" && router && m.supported_parameters?.includes("reasoning") ? ["low","medium","high"] : [],
    context_length: m.context_length ?? rate.window };
}
type Model = NonNullable<ReturnType<typeof normalize>>;
const cache = new Map<string, { expires: number; hash: string; models: Model[] }>();
export function invalidate(tenant: string) {
  for (const id of preset.options) cache.delete(id + ":" + tenantBase(tenant));
}
export async function catalog(tenant: string, id: Preset, env: NodeJS.ProcessEnv, request = fetch, fresh = false) {
  const key = binding(tenant, id, env);
  if (!key) { invalidate(tenant); throw new ProviderError("provider_auth_unavailable"); }
  try { ceiling(env); } catch { throw new ProviderError("provider_cost_unknown"); }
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
  return { apiKey: key, endpoint: presets[id].endpoint, preset: id, effort: route.effort,
    rate: rates[model.id.replace(/^openai\//, "") as RatedModel], invalidate: () => invalidate(tenant) };
}
export type Gateway = Awaited<ReturnType<typeof resolveGateway>>;
