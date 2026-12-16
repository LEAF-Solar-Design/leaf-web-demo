// Relay-backed fetch for the `local_device` route (DESIGN 3.1, 3.3, 3.4). It never opens a socket:
// the only request it accepts, POST .../v1/chat/completions, becomes localRelayBroker.enqueue for
// the verified (tenant, subject, device), and the response body streams the device's SSE lines.
import { randomUUID } from "node:crypto";
import { localRelayBroker, LocalRelayError, type LocalRelayBroker, type RelayPair } from "./localRelayBroker.js";

const MAX_BODY_BYTES = 2_000_000;
type Item = Record<string, unknown>;

type FetchInput = Parameters<typeof fetch>[0];

function requestUrl(input: FetchInput): URL | null {
  try {
    return new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url);
  } catch {
    return null;
  }
}

function relayError(error: unknown): LocalRelayError {
  return error instanceof LocalRelayError ? error : new LocalRelayError("cancelled");
}

export function createRelayFetch(pair: RelayPair, opts: { firstTokenMs: number; signal?: AbortSignal },
  broker: Pick<LocalRelayBroker, "enqueue"> = localRelayBroker): typeof fetch {
  return (async (input: FetchInput, init?: RequestInit): Promise<Response> => {
    const method = (init?.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
    const url = requestUrl(input);
    if (method !== "POST" || !url?.pathname.endsWith("/v1/chat/completions")) throw new LocalRelayError("refused");
    const raw = init?.body ?? (input instanceof Request ? await input.text() : undefined);
    if (typeof raw !== "string") throw new LocalRelayError("refused");
    if (Buffer.byteLength(raw) > MAX_BODY_BYTES) throw new LocalRelayError("too_large");
    let body: unknown;
    try {
      body = JSON.parse(raw);
    } catch {
      throw new LocalRelayError("refused");
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) throw new LocalRelayError("refused");
    const signals = [opts.signal, init?.signal ?? undefined].filter((s): s is AbortSignal => !!s);
    const signal = signals.length > 1 ? AbortSignal.any(signals) : signals[0];
    let lines: AsyncIterator<string>;
    try {
      lines = broker.enqueue(pair, { ...(body as Item), stream: true },
        { firstTokenMs: opts.firstTokenMs, ...(signal ? { signal } : {}) })[Symbol.asyncIterator]();
    } catch (error) {
      throw relayError(error);
    }
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
      async pull(controller) {
        for (;;) {
          let next: IteratorResult<string>;
          try {
            next = await lines.next();
          } catch (error) {
            controller.error(relayError(error));
            return;
          }
          if (next.done) {
            controller.close();
            return;
          }
          // SSE comments (": loading") are progress for the device link only, never the adapter.
          if (next.value.startsWith(":")) continue;
          controller.enqueue(encoder.encode(next.value + "\n"));
          return;
        }
      },
      async cancel() {
        await lines.return?.();
      },
    });
    return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
  }) as typeof fetch;
}

function chatContent(content: unknown): unknown {
  if (!Array.isArray(content)) return content;
  const parts = (content as Item[]).map(part => part?.type === "input_image"
    ? { type: "image_url", image_url: { url: part.image_url } }
    : { type: "text", text: typeof part?.text === "string" ? part.text : "" });
  return parts.every(part => part.type === "text") ? parts.map(part => (part as { text: string }).text).join("\n") : parts;
}

function chatMessages(instructions: unknown, input: unknown[]): Item[] {
  const out: Item[] = typeof instructions === "string" && instructions ? [{ role: "system", content: instructions }] : [];
  for (const raw of input) {
    if (!raw || typeof raw !== "object") continue;
    const item = raw as Item;
    if (item.type === "function_call_output") {
      out.push({ role: "tool", tool_call_id: item.call_id,
        content: typeof item.output === "string" ? item.output : JSON.stringify(item.output) });
    } else if (item.type === "function_call") {
      const prev = out.at(-1);
      const assistant: Item = prev?.role === "assistant" ? prev : { role: "assistant", content: null };
      if (assistant !== prev) out.push(assistant);
      ((assistant.tool_calls ??= []) as Item[]).push({ id: item.call_id, type: "function",
        function: { name: item.name, arguments: item.arguments } });
    } else if (item.type === "message" || item.role === "assistant") {
      out.push({ role: "assistant", content: Array.isArray(item.content)
        ? (item.content as Item[]).map(part => typeof part?.text === "string" ? part.text : "").join("") : item.content });
    } else if (item.role === "user") {
      out.push({ role: "user", content: chatContent(item.content) });
    }
  }
  return out;
}

/**
 * The openai_compatible adapter speaks the Responses API (`<base>/responses`); local model servers
 * (Ollama, LM Studio, llama.cpp) are driven over chat completions. This maps one Responses request
 * onto `chatFetch` (the relay fetch) and the chat SSE back to the Responses events the adapter reads.
 * Relay failures are reported to onRelayError with the broker code before they propagate.
 */
export function responsesOverChat(chatFetch: typeof fetch, onRelayError?: (code: string) => void): typeof fetch {
  return (async (input: FetchInput, init?: RequestInit): Promise<Response> => {
    const url = requestUrl(input);
    if (!url?.pathname.endsWith("/responses") || typeof init?.body !== "string") return chatFetch(input, init);
    let request: Item;
    try {
      request = JSON.parse(init.body) as Item;
    } catch {
      throw new LocalRelayError("refused");
    }
    const tools = Array.isArray(request.tools) ? (request.tools as Item[]).map(tool => ({ type: "function",
      function: { name: tool.name, description: tool.description, parameters: tool.parameters } })) : [];
    url.pathname = url.pathname.replace(/\/responses$/, "/chat/completions");
    let response: Response;
    try {
      response = await chatFetch(url.href, { method: "POST", headers: { "content-type": "application/json" },
        ...(init.signal ? { signal: init.signal } : {}),
        body: JSON.stringify({ model: request.model, stream: true, stream_options: { include_usage: true },
          messages: chatMessages(request.instructions, Array.isArray(request.input) ? request.input : []),
          ...(tools.length ? { tools } : {}) }) });
    } catch (error) {
      if (error instanceof LocalRelayError) onRelayError?.(error.code);
      throw error;
    }
    const reader = response.body!.getReader();
    const decoder = new TextDecoder();
    const encoder = new TextEncoder();
    const event = (value: Item) => encoder.encode(`data: ${JSON.stringify(value)}\n\n`);
    const calls = new Map<number, { type: "function_call"; call_id: string; name: string; arguments: string }>();
    let buffer = "", text = "", finish = "", model: unknown = request.model, ended = false;
    let usage: { input_tokens?: number; output_tokens?: number } | undefined;
    const consume = (chunk: Item): Uint8Array | undefined => {
      if (chunk.error) throw new LocalRelayError("local_model_unavailable");
      if (typeof chunk.model === "string") model = chunk.model;
      const u = chunk.usage as { prompt_tokens?: unknown; completion_tokens?: unknown } | undefined;
      if (u && typeof u.prompt_tokens === "number" && typeof u.completion_tokens === "number") {
        usage = { input_tokens: u.prompt_tokens, output_tokens: u.completion_tokens };
      }
      const choice = Array.isArray(chunk.choices) ? chunk.choices[0] as Item | undefined : undefined;
      if (!choice) return undefined;
      if (typeof choice.finish_reason === "string") finish = choice.finish_reason;
      const delta = (choice.delta ?? choice.message) as Item | undefined;
      for (const [n, part] of ((delta?.tool_calls ?? []) as Item[]).entries()) {
        const { index, id } = part;
        const fn = (part.function ?? {}) as Item;
        const { name, arguments: args } = fn;
        const at = typeof index === "number" ? index : n;
        const call = calls.get(at) ?? { type: "function_call" as const, call_id: "", name: "", arguments: "" };
        if (typeof id === "string" && !call.call_id) call.call_id = id;
        if (typeof name === "string") call.name += name;
        if (typeof args === "string") call.arguments += args;
        else if (args && typeof args === "object") call.arguments += JSON.stringify(args);
        calls.set(at, call);
      }
      const content = delta?.content;
      if (typeof content !== "string" || !content) return undefined;
      text += content;
      return event({ type: "response.output_text.delta", delta: content });
    };
    const completed = () => {
      const output: Item[] = text ? [{ type: "message", role: "assistant", content: [{ type: "output_text", text }] }] : [];
      for (const index of [...calls.keys()].sort((a, b) => a - b)) {
        const call = calls.get(index)!;
        output.push({ ...call, call_id: call.call_id || `call_${randomUUID()}` });
      }
      return event({ type: "response.completed",
        response: { status: "completed", model, output, ...(usage ? { usage } : {}) } });
    };
    const stream = new ReadableStream<Uint8Array>({
      async pull(controller) {
        try {
          for (;;) {
            const part = await reader.read();
            buffer += part.done ? decoder.decode() + "\n" : decoder.decode(part.value, { stream: true });
            const lines = buffer.split(/\r?\n/);
            buffer = lines.pop()!;
            let emitted = false;
            for (const line of lines) {
              if (!line.startsWith("data:")) continue;
              const data = line.slice(5).trim();
              if (data === "[DONE]") {
                ended = true;
                break;
              }
              let chunk: Item;
              try {
                chunk = JSON.parse(data) as Item;
              } catch {
                throw new LocalRelayError("local_model_unavailable");
              }
              const out = consume(chunk);
              if (out) {
                controller.enqueue(out);
                emitted = true;
              }
            }
            if (ended || part.done) {
              // A stream that never reached a finish_reason is incomplete: close without
              // response.completed so the adapter fails the step closed.
              if (finish) controller.enqueue(completed());
              controller.close();
              void reader.cancel().catch(() => {});
              return;
            }
            if (emitted) return;
          }
        } catch (error) {
          if (error instanceof LocalRelayError) onRelayError?.(error.code);
          controller.error(error);
          void reader.cancel().catch(() => {});
        }
      },
      async cancel() {
        await reader.cancel().catch(() => {});
      },
    });
    return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
  }) as typeof fetch;
}
