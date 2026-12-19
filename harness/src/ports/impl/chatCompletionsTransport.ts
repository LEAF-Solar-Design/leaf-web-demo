import { onlineModel, ProviderError, responseError, upstreamError, type Gateway } from "./gatewayProvider.js";
import { ProviderSpend } from "./providerSpend.js";
import { readResponseStream } from "./openaiConverseRunner.js";
import { nextCaptureStep } from "./turnCapture.js";

type Item = Record<string, unknown>;
type Step = Awaited<ReturnType<typeof readResponseStream>>;
type Call = { type: "function_call"; call_id: string; name: string; arguments: string };
type Chunk = {
  error?: { code?: number };
  choices?: Array<{ index?: number; finish_reason?: string; delta?: Delta; message?: Delta }>;
  usage?: { prompt_tokens: number; completion_tokens: number; prompt_tokens_details?: { cached_tokens?: number };
    cost?: number; cost_details?: { estimated?: boolean } };
};
type Delta = { content?: string; refusal?: string; tool_calls?: Array<{ index?: number; id?: string;
  function?: { name?: string; arguments?: string } }> };

function messages(system: unknown, input: Item[]) {
  const result: Item[] = [{ role: "system", content: system }];
  for (const item of input) {
    if (item.type === "function_call_output") {
      result.push({ role: "tool", tool_call_id: item.call_id, content: item.output });
    } else if (item.type === "function_call") {
      const prev = result.at(-1);
      const assistant = prev?.role === "assistant" ? prev : { role: "assistant", content: null };
      if (assistant !== prev) result.push(assistant);
      const calls = (assistant.tool_calls ??= []) as Item[];
      calls.push({ id: item.call_id, type: "function", function: { name: item.name, arguments: item.arguments } });
    } else {
      const content = Array.isArray(item.content) ? item.content.map((part: Item) => {
        if (part.type === "input_image") throw new ProviderError("provider_cost_unknown");
        return part.text;
      }).join("\n") : item.content;
      result.push({ role: item.type === "message" ? "assistant" : "user", content });
    }
  }
  return result;
}

export const DEFAULT_STREAM_IDLE_TIMEOUT_MS = 90_000;

async function decode(response: Response, text: (fragment: string) => void,
    failedUsage: (usage: Step["usage"]) => void, signal: AbortSignal,
    idleTimeoutMs: number = DEFAULT_STREAM_IDLE_TIMEOUT_MS): Promise<Step> {
  const calls = new Map<number, Call>();
  let content = "", finish = "", usage: Chunk["usage"], done = false, repeated = false;
  const invalid = () => new ProviderError("provider_response_incomplete");
  function consume(chunk: Chunk) {
    if (chunk.usage && !(finish && repeated)) usage = chunk.usage;
    if (done || chunk.error || !Array.isArray(chunk.choices) || chunk.choices.length > 1) throw invalid();
    const choice = chunk.choices[0];
    if (!choice) return;
    if ((choice.index ?? 0) !== 0) throw invalid();
    const delta = choice.delta ?? choice.message;
    if (finish) {
      // OpenRouter repeats the finish with an empty delta to carry usage; accept only that, nothing new.
      const late = delta?.tool_calls;
      if (delta?.content || delta?.refusal || (late != null && !(Array.isArray(late) && late.length === 0))
        || (choice.finish_reason != null && choice.finish_reason !== finish) || repeated) throw invalid();
      repeated = true;
      return;
    }
    if (delta?.refusal) throw invalid();
    if (delta?.content) {
      if (typeof delta.content !== "string") throw invalid();
      content += delta.content;
      text(delta.content);
    }
    for (const [n, part] of (delta?.tool_calls ?? []).entries()) {
      const index = part.index ?? (choice.message ? n : -1);
      if (!Number.isSafeInteger(index) || index < 0 || index > 127) throw invalid();
      const call: Call = calls.get(index) ?? { type: "function_call", call_id: "", name: "", arguments: "" };
      if (part.id && call.call_id && part.id !== call.call_id) throw invalid();
      call.call_id ||= part.id ?? "";
      call.name += part.function?.name ?? "";
      call.arguments += part.function?.arguments ?? "";
      calls.set(index, call);
    }
    finish = choice.finish_reason ?? "";
  }
  const normalized = () => usage && { input_tokens: usage.prompt_tokens, output_tokens: usage.completion_tokens,
    input_tokens_details: usage.prompt_tokens_details, cost: usage.cost, cost_details: usage.cost_details };
  try {
    if (response.headers.get("content-type")?.includes("text/event-stream")) {
      if (!response.body) throw invalid();
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      const effectiveIdleMs = Number.isFinite(idleTimeoutMs) && idleTimeoutMs > 0
        ? idleTimeoutMs : DEFAULT_STREAM_IDLE_TIMEOUT_MS;
      let buffer = "", size = 0;
      let deadlineAt = Date.now() + effectiveIdleMs;
      const readChunk = async () => {
        signal.throwIfAborted();
        const remaining = Math.max(0, deadlineAt - Date.now());
        let timer: ReturnType<typeof setTimeout> | undefined;
        let timedOut = false;
        let onAbort: (() => void) | undefined;
        const raced = new Promise<never>((_resolve, reject) => {
          onAbort = () => {
            void reader.cancel().catch(() => {});
            reject(signal.reason ?? new Error("aborted"));
          };
          signal.addEventListener("abort", onAbort, { once: true });
          timer = setTimeout(() => {
            timedOut = true;
            void reader.cancel().catch(() => {});
            reject(new ProviderError("provider_temporarily_unavailable", 503));
          }, remaining);
        });
        try {
          const part = await Promise.race([reader.read(), raced]);
          if (timedOut) throw new ProviderError("provider_temporarily_unavailable", 503);
          return part;
        } finally {
          clearTimeout(timer);
          if (onAbort) signal.removeEventListener("abort", onAbort);
        }
      };
      try {
        while (!done) {
          const part = await readChunk();
          if (part.done || (size += part.value.length) > 32 * 1024 * 1024) throw invalid();
          if (part.value.length > 0) deadlineAt = Date.now() + effectiveIdleMs;
          buffer += decoder.decode(part.value, { stream: true });
          const lines = buffer.split(/\r?\n/);
          buffer = lines.pop()!;
          for (const line of lines) {
            if (!line.startsWith("data:")) continue;
            const data = line.slice(5).trim();
            if (data === "[DONE]") { done = true; break; }
            consume(JSON.parse(data));
          }
        }
      } finally { void reader.cancel().catch(() => {}); }
    } else consume(await response.json() as Chunk);
    if (finish !== (calls.size ? "tool_calls" : "stop")) {
      // "length" means the output cap was hit; log the reason so a truncated build is diagnosable.
      console.error(`[harness] provider stream ended finish_reason=${JSON.stringify(finish.slice(0, 32))} calls=${calls.size}`);
      if (finish === "length" && calls.size === 0) throw new ProviderError("provider_response_truncated", 502);
      throw invalid();
    }
    const output: Step["output"] = [];
    if (content) output.push({ type: "message", content: [{ type: "output_text", text: content }] });
    for (let i = 0; i < calls.size; i++) {
      const call = calls.get(i);
      if (!call?.call_id || !call.name) throw invalid();
      output.push(call);
    }
    return { output, usage: normalized() };
  } catch (error) {
    failedUsage(normalized());
    throw error;
  }
}

// Apply at serialization so nested message blocks cannot opt into unreserved fees.
function gatewayField(key: string, value: unknown) {
  return /^(plugins|web_search(?:_.*)?|cache_control)$/i.test(key) ? undefined : value;
}

function captureGatewayRequest(model: string, serialized: string) {
  const env = process.env.LEAF_STANDARD_SERVICES_ENV?.trim().toLowerCase();
  if ((env !== "staging" && env !== "local") || process.env.LEAF_GATEWAY_CAPTURE === "0") return;
  try {
    const capture = nextCaptureStep();
    const metadata = {
      turn_id: capture?.turnId ?? null, step: capture?.step ?? null, model, captured_at: new Date().toISOString(),
    };
    const line = "[gateway-capture] " + JSON.stringify({ ...metadata, body: JSON.parse(serialized) });
    const bytes = Buffer.byteLength(line);
    console.log(bytes > 240000
      ? "[gateway-capture] " + JSON.stringify({ ...metadata, skipped: "too large", bytes })
      : line);
  } catch {
    // A broken log sink must never fail a turn.
  }
}

export type Direct = { failure?: ProviderError; spend: ProviderSpend; gateway?: Gateway; apiKey: string };
export async function directStep({ spend, gateway, apiKey }: Direct, instructions: unknown,
    input: Item[], tools: Item[], signal: AbortSignal, onText: (text: string) => void,
    observe?: (row: ReturnType<ProviderSpend["summary"]>) => void,
    idleTimeoutMs: number = DEFAULT_STREAM_IDLE_TIMEOUT_MS): Promise<Step> {
  signal.throwIfAborted();
  const model = spend.identity.model;
  if (gateway && onlineModel(model)) throw new ProviderError("provider_cost_unknown");
  const chat = gateway && {
    model, messages: messages(instructions, input), stream: true, stream_options: { include_usage: true },
    tools: tools.map(({ name, description, parameters }) => ({ type: "function", function: { name, description, parameters } })),
    provider: gateway.provider,
    ...(gateway.effort ? { reasoning: { effort: gateway.effort } } : {}),
  };
  if (chat && gateway?.authorInputLimit) {
    // No shared tokenizer. Budget one token per UTF-8 byte including tool
    // schemas, plus template framing. Refuse before reserving or sending.
    const framing = 1024 + 32 * (chat.messages.length + chat.tools.length);
    if (Buffer.byteLength(JSON.stringify(chat)) + framing >= gateway.authorInputLimit)
      throw new ProviderError("provider_context_exceeded");
  }
  const body = chat ? { ...chat, max_completion_tokens: spend.reserve() }
    : { model, instructions, input, tools, parallel_tool_calls: false, store: false, stream: true,
    include: ["reasoning.encrypted_content"], max_output_tokens: spend.reserve() };
  try {
    const serialized = JSON.stringify(body, gateway ? gatewayField : undefined);
    if (chat) captureGatewayRequest(model, serialized);
    const response = await fetch(gateway?.endpoint ?? "https://api.openai.com/v1/responses", {
      method: "POST", redirect: "error", signal, body: serialized,
      headers: { Authorization: "Bearer " + apiKey, "Content-Type": "application/json", Accept: "text/event-stream" },
    });
    if (!response.ok) {
      if ([401,403].includes(response.status)) gateway?.invalidate();
      // An HTTP error before any stream generated nothing: release uncharged.
      spend.release();
      await upstreamError(response);
    }
    const recordFailure = (usage: Step["usage"]) => {
      if (usage) {
        const row = spend.settle(usage);
        observe?.(row);
      }
    };
    const step = gateway ? await decode(response, onText, recordFailure, signal, idleTimeoutMs)
      : !response.headers.get("content-type")?.includes("application/json")
        ? await readResponseStream(response.body!, onText, (code, usage) => {
            recordFailure(usage);
            throw responseError(code, response.status);
          }) : await response.json() as Step;
    const row = spend.settle(step.usage);
    observe?.(row);
    spend.check();
    if (!Array.isArray(step.output) || step.status && step.status !== "completed")
      throw new ProviderError("provider_response_incomplete");
    signal.throwIfAborted();
    return step;
  } catch (error) {
    if (spend.summary().usage_incomplete) observe?.(spend.missingStep());
    if (error instanceof ProviderError || error instanceof Error && error.message === "provider_cost_unknown") throw error;
    throw new ProviderError("provider_temporarily_unavailable", 503);
  }
}
