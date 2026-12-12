// Per-turn model and effort for a turn that runs on the org's OWN Anthropic key (BYOK).
// Sources of truth for what may reach `sdk.query`: the app validates the stored setting and
// forwards `effort` only with the stored key's credential_grant; this module is the harness's
// second, independent allowlist. Keep in lockstep with server/turn_runner.py BYOK_EFFORTS and
// BYOK_ONLY_MODELS, and platform/studio_byok.py.
//
// SDK facts (@anthropic-ai/claude-agent-sdk 0.3.218 and 0.3.280, sdk.d.ts): `Options.effort` is
// 'low'|'medium'|'high'|'xhigh'|'max' (line 1645) and `Options.thinking` accepts
// {type:'adaptive'} (line 1632). On these models adaptive thinking replaces a token budget,
// so this module never produces budgetTokens or maxThinkingTokens.

export const BYOK_EFFORTS = ["low", "medium", "high", "xhigh", "max"] as const;
export type ByokEffort = (typeof BYOK_EFFORTS)[number];

/** Models only a linked key may select; refused on the wire without an api_key grant. */
export const BYOK_ONLY_MODELS: readonly string[] = ["claude-opus-5-5"];

export function isByokEffort(value: unknown): value is ByokEffort {
  return typeof value === "string" && (BYOK_EFFORTS as readonly string[]).includes(value);
}

/** The only SDK options a BYOK effort produces: the level plus adaptive thinking. */
export function byokEffortOptions(effort: ByokEffort): { effort: ByokEffort; thinking: { type: "adaptive" } } {
  return { effort, thinking: { type: "adaptive" } };
}
