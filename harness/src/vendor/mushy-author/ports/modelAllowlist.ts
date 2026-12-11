/**
 * The allowed per-session model ids for the "mount your LLM" lane.
 *
 * A session may choose its model (converse.ts ConverseTurnInput.model), but only
 * from this fixed Claude family — the runner is the Anthropic Claude Agent SDK
 * ONLY (no OpenAI/Gemini provider abstraction here; that is an explicit, separate
 * follow-up). Validation is enforced at the app entry (server/routers/sessions.py)
 * and DEFENSIVELY again on the wire (server.ts validateConverseTurnInput) so a
 * stray/unknown model id never reaches sdk.query().
 *
 * Keep in lockstep with server/turn_runner.py ALLOWED_MODELS.
 */
export const ALLOWED_MODELS = [
  "claude-sonnet-5-5",
  "claude-sonnet-5",
  "claude-opus-4-8",
  "claude-haiku-5-5",
  "claude-haiku-4-5",
  "claude-fable-5",
  "claude-opus-5-5",
] as const;

export type AllowedModel = (typeof ALLOWED_MODELS)[number];

/** True iff `m` is one of the allowed Claude family model ids. */
export function isAllowedModel(m: unknown): m is AllowedModel {
  return typeof m === "string" && (ALLOWED_MODELS as readonly string[]).includes(m);
}

/** Public selection metadata only. Keep the Presenter catalog in sync. */
export const REASONING_IDS = ["disabled", "low", "medium", "high", "max"] as const;
export type ReasoningId = (typeof REASONING_IDS)[number];
export const MODEL_REASONING_CATALOG = Object.freeze(ALLOWED_MODELS.map(id => Object.freeze({
  id,
  reasoning_ids: Object.freeze<ReasoningId[]>(id === "claude-haiku-4-5"
    ? ["disabled"]
    : id === "claude-sonnet-5-5" ? ["low", "medium", "high"]
    : id === "claude-opus-4-8" ? ["disabled", "low", "medium", "high", "max"] : ["disabled", "low", "medium", "high"]),
})));

export function isAllowedReasoning(model: unknown, reasoning_id: unknown): reasoning_id is ReasoningId | undefined {
  const entry = MODEL_REASONING_CATALOG.find(item => item.id === model);
  return !!entry && (reasoning_id === undefined || entry.reasoning_ids.some(id => id === reasoning_id));
}

/** Validate the effective model, including the host default, before calling the SDK. */
export function reasoningOptions(model: unknown, reasoning_id?: unknown): {
  thinking?: { type: "disabled" | "adaptive" };
  effort?: "low" | "medium" | "high" | "max";
} {
  if (!isAllowedReasoning(model, reasoning_id)) throw new Error("Invalid model or reasoning selection.");
  if (reasoning_id === undefined) return {};
  if (reasoning_id === "disabled") return { thinking: { type: "disabled" } };
  return { thinking: { type: "adaptive" }, effort: reasoning_id };
}
