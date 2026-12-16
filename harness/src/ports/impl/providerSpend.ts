import { createHash, randomUUID } from "node:crypto";

// USD per million tokens. Only flat text rates, no paid extensions or priority tier.
// Reserve the full input window even on cache hits. Reasoning is part of output.
export const rates = {
  "gpt-5": { input: 1.25, cached: 0.125, output: 10, window: 400000 },
  "gpt-4.1": { input: 2, cached: 0.5, output: 8, window: 1047576 },
} as const;
export type RatedModel = keyof typeof rates;
export type Identity = { provider: "gateway" | "openai"; gateway_preset?: string; model: string };
type Tokens = {
  input_tokens?: number; output_tokens?: number; input_tokens_details?: { cached_tokens?: number };
  cost?: number; cost_details?: { upstream_inference_cost?: number | null; estimated?: boolean; is_estimated?: boolean };
};
export class ProviderError extends Error {
  constructor(readonly code: string, readonly status = 409, readonly retry?: number) {
    super(code === "provider_spend_cap_unconfigured" ? "Provider spend cap not configured."
      : code === "invalid_gateway_preset" ? "The saved gateway is unsupported. Choose a new workspace model." : code);
  }
}

const scale = 1e9;
// Provider totals may have finer precision than the nanodollar ledger.
function charge(value: number) {
  if (!Number.isFinite(value) || value < 0) throw new Error("provider_cost_unknown");
  return Math.ceil(value * scale);
}
function units(value: number) {
  const n = Math.round(value * scale);
  if (!Number.isSafeInteger(n) || n < 0 || Math.abs(n - value * scale) > 0.00001)
    throw new Error("provider_cost_unknown");
  return n;
}
export function ceiling(env: NodeJS.ProcessEnv, supplied?: number) {
  const cap = Number(env.LEAF_STUDIO_PROVIDER_MAX_USD);
  if (!Number.isFinite(cap) || cap <= 0) throw new ProviderError("provider_spend_cap_unconfigured");
  const values = [cap];
  if (env.LEAF_TURN_BUDGET_MAX_USD !== undefined) values.push(Number(env.LEAF_TURN_BUDGET_MAX_USD));
  if (supplied !== undefined) values.push(supplied);
  if (values.some(v => !Number.isFinite(v) || v <= 0)) throw new Error("provider_cost_unknown");
  return units(Math.min(...values));
}

type Rate = {
  input: number; cached: number; output: number; window: number;
  tiers?: { minPrompt: number; start?: number; end?: number; days?: string[];
    input: number; cached: number; output: number }[];
  maxOutput?: number; version?: string; reservePrice?: { prompt: number; completion: number };
};

export class ProviderSpend {
  private reserved = 0;
  private started = new Date();
  private spent = 0;
  private incoming = 0;
  private outgoing = 0;
  private cached = 0;
  private estimated = false;
  private failed = false;
  private request = "";
  private readonly operation: string;
  private sequence = 0;
  constructor(readonly identity: Identity, readonly rate: Rate,
    private readonly cap: number, operation?: string) {
    this.operation = operation ? createHash("sha256").update(operation).digest("hex") : randomUUID();
  }

  reserve() {
    if (this.reserved || this.failed) throw new Error("provider_cost_unknown");
    const price = this.rate.reservePrice;
    const input = Math.ceil((price?.prompt ?? this.rate.input) * 1000 * this.rate.window);
    const output = (price?.completion ?? this.rate.output) * 1000;
    // 65536 is the absolute ceiling; rate.maxOutput (chat clamp or a build's reviewed output) governs below it.
    const max = Math.min(65536, this.rate.maxOutput ?? 16384, Math.floor((this.cap - this.spent - input) / output));
    if (max < 1) throw new Error("converse_turn_budget_exhausted");
    this.started = new Date();
    this.reserved = input + Math.ceil(max * output);
    this.request = this.operation + "-" + ++this.sequence;
    return max;
  }

  settle(usage?: Tokens) {
    const input = usage?.input_tokens, output = usage?.output_tokens;
    const cached = usage?.input_tokens_details?.cached_tokens ?? 0;
    if (!this.reserved || this.failed || input === undefined || output === undefined ||
        ![input, output, cached].every(n => Number.isSafeInteger(n) && n >= 0) || cached > input)
      throw new Error("provider_cost_unknown");
    // Bind time-of-day prices to request start, including windows crossing midnight.
    const time = this.started.getUTCHours() * 100 + this.started.getUTCMinutes();
    const day = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"][this.started.getUTCDay()];
    const rate = this.rate.tiers?.find(({ minPrompt, days, start, end }) => {
      if (input < minPrompt || (days && !days.includes(day))) return false;
      if (start === undefined || end === undefined) return true;
      return start < end ? time >= start && time < end : time >= start || time < end;
    }) ?? this.rate;
    const catalog = Math.ceil(((input - cached) * rate.input + cached * rate.cached + output * rate.output) * 1000);
    const upstream = usage?.cost_details?.upstream_inference_cost;
    const reported = usage?.cost;
    if ((reported !== undefined && typeof reported !== "number") || (upstream != null && typeof upstream !== "number"))
      throw new Error("provider_cost_unknown");
    const billed = charge(reported ?? 0);
    const cost = Math.max(catalog, billed, charge(upstream ?? 0));
    const estimated = reported === undefined || cost > billed ||
      usage?.cost_details?.estimated === true || usage?.cost_details?.is_estimated === true;
    if (!Number.isSafeInteger(cost)) throw new Error("provider_cost_unknown");
    this.incoming += input;
    this.outgoing += output;
    this.cached += cached;
    this.spent += cost;
    this.estimated ||= estimated;
    this.failed = cost > this.reserved;
    this.reserved = 0;
    return { ...this.identity, provider_request_id: this.request, cost_tokens: input + output, input_tokens: input, output_tokens: output,
      cache_read_input_tokens: cached, total_cost_usd: cost / scale, usage_incomplete: false,
      cost_source: estimated ? "estimated" : "provider", pricing_version: this.rate.version ?? "studio-text-2026-12" };
  }

  // Only for an HTTP error answered before any stream: the provider generated
  // nothing, so drop the open reservation uncharged. Keeps every settled counter.
  release() {
    this.reserved = 0;
  }

  check() {
    if (this.failed || this.reserved) throw new Error("provider_cost_unknown");
  }

  // Never replay earlier settled steps when the last stream lost its usage.
  missingStep() {
    return { ...this.summary(), provider_request_id: this.request, total_cost_usd: null,
      input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0, cost_tokens: 0 };
  }

  summary() {
    return { ...this.identity, provider_request_id: this.operation, input_tokens: this.incoming,
      output_tokens: this.outgoing, cache_read_input_tokens: this.cached,
      cost_tokens: this.incoming + this.outgoing, usage_incomplete: !this.sequence || !!this.reserved,
      total_cost_usd: (!this.sequence || this.reserved) && !this.spent ? null : this.spent / scale,
      cost_source: !this.sequence || this.reserved ? "unknown" : this.estimated ? "estimated" : "provider" };
  }
}
