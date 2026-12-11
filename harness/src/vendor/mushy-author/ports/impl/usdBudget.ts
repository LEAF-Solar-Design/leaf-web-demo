// --------------------------------------------------------------------------- //
// Shared per-turn USD meter (P4-S2c, money path). One integer implementation for
// the conversation runner, the author runner and the conversation loop, so a turn's
// own steps and its author_tool sub-calls are summed against ONE budget.
//
// All arithmetic is in INTEGER units of 1e-8 USD (BigInt): list prices are whole USD
// per million tokens, so 1 USD/MTok is exactly 100 units per token and the cache
// multipliers (1.25x write, 0.1x read) stay whole. No float ever accumulates.
// Fail closed: budgets are floored, costs are ceiled, unknown or absent models price
// at the most expensive family, and an unparseable figure throws.
// --------------------------------------------------------------------------- //

import { MODEL_USD_PER_MTOK } from "./agentSdkTurnRunner.js";

const USD_UNIT_DIGITS = 8;

/** A JSON-carried USD figure to units via its shortest decimal form (never the float's binary expansion). */
export function usdToUnits(usd: number, mode: "floor" | "ceil"): bigint {
  const m = Number.isFinite(usd) && usd >= 0 ? /^(\d+)(?:\.(\d+))?(?:e([+-]\d+))?$/.exec(String(usd)) : null;
  if (!m) throw new Error("converse_turn_budget_invalid");
  const frac = m[2] ?? "";
  const mantissa = BigInt(m[1] + frac);
  const shift = Number(m[3] ?? 0) + USD_UNIT_DIGITS - frac.length;
  if (shift >= 0) return mantissa * 10n ** BigInt(shift);
  const div = 10n ** BigInt(-shift);
  const q = mantissa / div;
  return mode === "ceil" && q * div !== mantissa ? q + 1n : q;
}

/** Units to a wire USD number, rounded UP to the whole micro-dollar. */
export function unitsToUsd(units: bigint): number {
  const micro = (units + 99n) / 100n;
  return Number(micro) / 1_000_000;
}

/** One assistant step's list-price cost in units. Unknown or absent model prices at opus. */
export function stepUnits(usage: Record<string, unknown>, model: string | undefined): bigint {
  const price = typeof model === "string" && model.includes("haiku") ? MODEL_USD_PER_MTOK.haiku
    : typeof model === "string" && model.includes("sonnet") ? MODEL_USD_PER_MTOK.sonnet
      : MODEL_USD_PER_MTOK.opus;
  if (!Number.isSafeInteger(price.input) || !Number.isSafeInteger(price.output)) {
    throw new Error("converse_turn_budget_price_invalid");
  }
  const n = (key: string): bigint => {
    const v = usage[key];
    return typeof v === "number" && Number.isFinite(v) && v > 0 ? BigInt(Math.ceil(v)) : 0n;
  };
  const input = BigInt(price.input);
  return n("input_tokens") * input * 100n
    + n("output_tokens") * BigInt(price.output) * 100n
    + n("cache_creation_input_tokens") * input * 125n
    + n("cache_read_input_tokens") * input * 10n;
}

/** A usage counter as a non-negative whole number; anything else reads as 0. */
function tokenCount(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.trunc(value) : 0;
}

/**
 * The raw token count an author run settles against its grant account (GrantSettlement
 * cost_tokens). Input + output + cache writes + cache reads, each counted ONCE at face
 * value: a raw count cannot carry the 1.25x / 0.1x price weights, and counting cache
 * tokens in full means a cached build never settles fewer tokens than it consumed.
 */
export function authorSettlementTokens(telemetry: {
  input_tokens?: number; output_tokens?: number;
  cache_creation_input_tokens?: number; cache_read_input_tokens?: number;
} | undefined): number {
  const total = tokenCount(telemetry?.input_tokens) + tokenCount(telemetry?.output_tokens)
    + tokenCount(telemetry?.cache_creation_input_tokens) + tokenCount(telemetry?.cache_read_input_tokens);
  return Number.isSafeInteger(total) ? total : Number.MAX_SAFE_INTEGER;
}

/**
 * List-price USD for a set of assistant steps with the same pricing as stepUnits
 * (cache writes 1.25x input, reads 0.1x), ceiled to the micro-dollar. The fallback
 * charge when the SDK reported no total_cost_usd, so a run is never charged nothing.
 */
export function estimateStepsUsd(steps: Iterable<{ usage: Record<string, unknown>; model: string | undefined }>): number {
  let units = 0n;
  for (const step of steps) units += stepUnits(step.usage, step.model);
  return unitsToUsd(units);
}

/**
 * One run's running USD total against its budget. Per-run, never instance state.
 * Three independent counters: `estimated` (summed SDK assistant steps), `reported`
 * (max SDK-reported cumulative total_cost_usd) and `external` (summed sub-call spend,
 * e.g. author_tool). The runner's own spend is max(estimated, reported); external is
 * ADDED, so an SDK result figure can never overwrite or lose author spend.
 */
export class UsdBudgetMeter {
  private estimated = 0n;
  private reported = 0n;
  private external = 0n;
  private costTokenCount = 0;
  // True once any assistant step, positive SDK cost figure or external spend was
  // metered: a turn that spent something always settles with a metered USD figure.
  private observed = false;
  hit = false;
  private readonly limit: bigint;
  // Per message.id: the largest step cost and cost-token count already metered.
  private readonly seenMessages = new Map<string, { units: bigint; tokens: number }>();

  constructor(budgetUsd: number, private readonly model: string | undefined) {
    this.limit = usdToUnits(budgetUsd, "floor");
  }

  get observedAny(): boolean {
    return this.observed;
  }

  get costTokens(): number {
    return this.costTokenCount;
  }

  private get converseSpent(): bigint {
    return this.estimated > this.reported ? this.estimated : this.reported;
  }

  private get totalSpent(): bigint {
    return this.converseSpent + this.external;
  }

  /** Meter one SDK message; true once the running total has reached the budget. */
  observe(raw: unknown): boolean {
    const msg = (raw ?? {}) as Record<string, unknown>;
    // The terminal result is metered too: its total_cost_usd is the authoritative
    // cumulative figure, so a run whose result reaches the budget settles as capped.
    if (msg.type === "assistant") {
      this.observed = true;
      const message = (msg.message ?? {}) as Record<string, unknown>;
      const usage = (message.usage ?? {}) as Record<string, unknown>;
      const units = stepUnits(usage, typeof message.model === "string" ? message.model : this.model);
      let tokens = 0;
      for (const key of ["input_tokens", "output_tokens", "cache_creation_input_tokens"]) {
        const v = usage[key];
        if (typeof v === "number" && Number.isSafeInteger(v) && v > 0) tokens += v;
      }
      // One API response with several content blocks arrives as several assistant
      // frames sharing message.id and usage: count it once, adding only monotonic
      // positive deltas when a later frame of the same message reports more usage.
      const messageId = typeof message.id === "string" && message.id.length > 0 ? message.id : null;
      if (messageId !== null) {
        const prev = this.seenMessages.get(messageId);
        if (prev === undefined) {
          this.seenMessages.set(messageId, { units, tokens });
          this.estimated += units;
          this.costTokenCount += tokens;
        } else {
          if (units > prev.units) {
            this.estimated += units - prev.units;
            prev.units = units;
          }
          if (tokens > prev.tokens) {
            this.costTokenCount += tokens - prev.tokens;
            prev.tokens = tokens;
          }
        }
      } else {
        this.estimated += units;
        this.costTokenCount += tokens;
      }
    }
    // Prefer the SDK's own running figure whenever a message carries one.
    if (typeof msg.total_cost_usd === "number" && Number.isFinite(msg.total_cost_usd) && msg.total_cost_usd > 0) {
      this.observed = true;
      const reported = usdToUnits(msg.total_cost_usd, "ceil");
      if (reported > this.reported) this.reported = reported;
    }
    if (this.totalSpent >= this.limit) this.hit = true;
    return this.hit;
  }

  /** Charge spend made outside this runner's own stream (an author_tool sub-call). */
  addExternalUsd(usd: number): void {
    if (typeof usd !== "number" || !Number.isFinite(usd) || usd < 0) {
      throw new Error("converse_turn_budget_invalid");
    }
    this.external += usdToUnits(usd, "ceil");
    this.observed = true;
    if (this.totalSpent >= this.limit) this.hit = true;
  }

  /** What is left, FLOORED to the whole micro-dollar so a sub-budget never widens. */
  remainingUsd(): number {
    const spent = this.totalSpent;
    if (spent >= this.limit) return 0;
    return Number((this.limit - spent) / 100n) / 1_000_000;
  }

  /** True once any spend-bearing message or external charge was metered this run. */
  hasObservedSpend(): boolean {
    return this.observed;
  }

  /** The settled USD: max(estimated, reported, sdk result) + external, ceiled to micro-USD. */
  settleUsd(sdkResultUsd?: number): number {
    const sdkUnits = typeof sdkResultUsd === "number" && Number.isFinite(sdkResultUsd) && sdkResultUsd >= 0
      ? usdToUnits(sdkResultUsd, "ceil") : 0n;
    const own = sdkUnits > this.converseSpent ? sdkUnits : this.converseSpent;
    return unitsToUsd(own + this.external);
  }
}
