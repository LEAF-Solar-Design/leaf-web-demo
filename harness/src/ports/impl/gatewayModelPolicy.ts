// Reviewed USD per million text tokens. First eligible author is the picker default.
// OpenRouter /api/v1/models/{author}/{slug}/endpoints, 2026-12-12 (input/output):
// Azure GPT-5 $1.25/$10, mini $0.25/$2 and DeepInfra Turbo Qwen $0.30/$1 are flat.
// Anthropic Sonnet 4.5 ($3/$15) and Google AI Studio Gemini 3.1 Pro ($2/$12)
// use only the <=200k tier. A pin never exempts a row from catalog fee checks.
export const gatewayPolicy = {
  version: "studio-gateway-2026-12-12.2",
  chat: { prompt: 10, completion: 40, margin: 1.1, output: 16384 },
  routing: { require_parameters: true, allow_fallbacks: false, data_collection: "deny" },
  authors: [
    { id: "openai/gpt-5", order: ["azure"], prompt: 1.25, completion: 10, context: 400000, output: 16384 },
    { id: "openai/gpt-5-mini", order: ["azure"], prompt: 0.25, completion: 2, context: 400000, output: 16384 },
    { id: "anthropic/claude-sonnet-4.5", order: ["amazon-bedrock"], prompt: 3, completion: 15, context: 200000, output: 16384 },
    { id: "google/gemini-3.1-pro-preview", order: ["google-ai-studio"], prompt: 2, completion: 12, context: 200000, output: 16384 },
    { id: "qwen/qwen3-coder", order: ["deepinfra/turbo"], prompt: 0.3, completion: 1, context: 262144, output: 8192 },
  ],
  reasoning: ["openai/gpt-5", "openai/gpt-5-mini"],
} as const;
