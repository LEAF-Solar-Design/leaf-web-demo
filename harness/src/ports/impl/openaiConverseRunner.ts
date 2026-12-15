import { ProviderError } from "./gatewayProvider.js";
import { directStep, type Direct } from "./chatCompletionsTransport.js";
import { executeCalls, functionsFor, type ToolCatalog } from "./openAiToolContract.js";
import { randomUUID } from "node:crypto";
import { z } from "zod";
import type { ConverseRunInput, SpineConverseRunner } from "../index.js";
import { ConverseSdkRunner, type ConverseSdkRunnerOptions } from "./converseSdkRunner.js";
import { isLoopbackHostname, loopbackLlmAllowed, miniHostPermitted } from "./tenantProviderStore.js";

interface OpenAiOptions {
  catalogHistoryBytes?: number;
  direct?: Direct;
  apiKey: string;
  model: string;
  fetchImpl?: typeof fetch;
  baseUrl?: string;
  /** Deadline for ONE model request, headers through the last streamed byte. Default 120 s. */
  requestTimeoutMs?: number;
}

/** Default per-request deadline; unchanged from the non-streaming runner. */
export const DEFAULT_OPENAI_REQUEST_TIMEOUT_MS = 120_000;
// Bounds on one streamed response. A server that exceeds them is treated as a failed request,
// so a misbehaving endpoint can never grow the harness heap without limit.
const MAX_SSE_EVENT_BYTES = 4 * 1024 * 1024;
const MAX_SSE_STREAM_BYTES = 32 * 1024 * 1024;
// Gateway timeouts before any response byte (Cloudflare 524, proxies 502/503/504) are retried
// once: nothing was yielded yet, and a self-hosted server keeps the prefix it already prefilled.
const RETRYABLE_GATEWAY_STATUSES = new Set([502, 503, 504, 524]);
const GATEWAY_RETRIES = 1;
// A transport failure before any response byte (reset, closed socket, tunnel hiccup) is retried
// once on the same deadline: nothing was yielded yet, and the server's prefix cache makes the
// retry cheap. Measured Nov 20 2026: a 43 s prefill behind a tunnel lost its connection at 34 s
// while the server completed the request.
const NETWORK_RETRIES = 1;

/**
 * A value-free description of a transport error for the operator log: error name, the undici
 * cause code and name, and elapsed time. Never the request body, headers or key; any occurrence
 * of the key in a message is masked.
 */
export function describeNetworkError(error: unknown, elapsedMs: number, apiKey: string): string {
  const err = error as { name?: unknown; message?: unknown; cause?: { code?: unknown; name?: unknown; message?: unknown } };
  const pick = (value: unknown) => typeof value === "string" ? value.slice(0, 160) : "";
  const parts = [pick(err?.name), pick(err?.cause?.code), pick(err?.cause?.name), pick(err?.cause?.message)]
    .filter(Boolean).join(" ");
  const masked = apiKey ? parts.split(apiKey).join("[redacted]") : parts;
  return `${masked || "unknown"} after ${Math.round(elapsedMs)} ms`;
}

// LEAF_OPENAI_TURN_TIMEOUT_S sets the OpenAI runner's turn deadline and, through it, the
// per-request deadline. Unset keeps both defaults exactly. Fails closed on anything but an
// integer from 10 to 1800 seconds.
export function openAiTurnTimeoutSFromEnv(raw: string | undefined): number | undefined {
  const value = raw?.trim();
  if (!value) return undefined;
  if (!/^[0-9]{1,4}$/.test(value)) throw new Error("Invalid LEAF_OPENAI_TURN_TIMEOUT_S");
  const seconds = Number(value);
  if (seconds < 10 || seconds > 1800) throw new Error("Invalid LEAF_OPENAI_TURN_TIMEOUT_S");
  return seconds;
}

// OPENAI_BASE_URL points the runner at any OpenAI Responses-compatible server (for example a
// self-hosted model behind a tunnel). Fails closed: only an absolute https URL with no
// credentials, query or fragment is accepted; trailing slashes are trimmed. Unset keeps api.openai.com.
function openAiBaseUrlFromEnv(raw: string | undefined, env: NodeJS.ProcessEnv): string | undefined {
  const value = raw?.trim();
  if (!value) return undefined;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error("Invalid OPENAI_BASE_URL");
  }
  const explicitPort = /^http:\/\/(?:\[[^\]]+\]|[^/?#:]+):[0-9]+(?:[/?#]|$)/i.test(value);
  const localHttp = loopbackLlmAllowed(env) && isLoopbackHostname(url.hostname) && explicitPort;
  if (!miniHostPermitted(url.hostname, env) ||
      (isLoopbackHostname(url.hostname) && !loopbackLlmAllowed(env)) ||
      (url.protocol !== "https:" && !(localHttp && url.protocol === "http:")) ||
      url.username || url.password || url.search || url.hash) {
    throw new Error("Invalid OPENAI_BASE_URL");
  }
  return url.href.replace(/\/+$/, "");
}

export function converseProviderFromEnv(env: NodeJS.ProcessEnv):
  { provider: "anthropic" } |
  { provider: "openai"; apiKey: string; model: string; baseUrl?: string; turnTimeoutS?: number } {
  switch (env.LEAF_CONVERSE_PROVIDER) {
    case undefined:
    case "":
    case "anthropic":
      return { provider: "anthropic" };
    case "openai": {
      const apiKey = env.OPENAI_API_KEY?.trim();
      if (!apiKey) throw new Error("LEAF_CONVERSE_PROVIDER=openai needs OPENAI_API_KEY");
      const baseUrl = openAiBaseUrlFromEnv(env.OPENAI_BASE_URL, env);
      const turnTimeoutS = openAiTurnTimeoutSFromEnv(env.LEAF_OPENAI_TURN_TIMEOUT_S);
      return {
        provider: "openai", apiKey, model: env.LEAF_OPENAI_MODEL?.trim() || "gpt-5",
        ...(baseUrl ? { baseUrl } : {}),
        ...(turnTimeoutS !== undefined ? { turnTimeoutS } : {}),
      };
    }
    default:
      throw new Error("Invalid LEAF_CONVERSE_PROVIDER");
  }
}

type Args = Record<string, unknown>;
type BoundRecipe = { target: "revit" | "archicad"; description: string; revisionName?: string };
const revisionInstructions = "For this height edit, call author_tool with only target revit and the exact active target_tool_name. Studio supplies the requested height and build mode.";
interface Tool {
  boundRecipe?: BoundRecipe;
  name: string;
  description: string;
  shape: z.ZodRawShape;
  handler(args: Args): Promise<{ isError?: boolean; content: { type: string; text?: string }[] }>;
}
interface Server {
  name: string;
  tools: Tool[];
}
interface QueryOptions {
  model?: string;
  systemPrompt?: string;
  mcpServers?: Record<string, Server>;
  canUseTool?: (name: string, args: Args) => Promise<
    { behavior: "allow"; updatedInput?: Args } | { behavior: "deny"; message: string }
  >;
  resume?: string;
  maxTurns?: number;
  abortController?: AbortController;
}
type PromptBlock = { type: "text"; text: string } |
  { type: "image"; source: { type: "base64"; media_type: string; data: string } };
type Prompt = string | AsyncIterable<{ message: { content: PromptBlock[] } }>;

async function promptItems(prompt: Prompt): Promise<Args[]> {
  if (typeof prompt === "string") return [{ role: "user", content: [{ type: "input_text", text: prompt }] }];
  const items: Args[] = [];
  for await (const { message } of prompt) {
    const content = message.content.map(block => block.type === "text"
      ? { type: "input_text", text: block.text }
      : { type: "input_image", image_url: `data:${block.source.media_type};base64,${block.source.data}` });
    items.push({ role: "user", content });
  }
  return items;
}

type FunctionCall = { type: "function_call"; name: string; arguments: string; call_id: string };
type MessageItem = { type: "message"; content: { type: string; text?: string }[] };
type Usage = { input_tokens?: number; output_tokens?: number };
interface ModelResponse {
  output: (FunctionCall | MessageItem | { type: "reasoning" })[];
  usage?: Usage;
  model?: string;
  status?: string;
}

type StreamEvent = { type?: unknown; delta?: unknown; response?: unknown };

// Reads one Responses API server-sent-event stream. Text deltas go to onText as they arrive;
// the terminal response.completed body is returned. Bounded: one event at most
// MAX_SSE_EVENT_BYTES, the whole stream at most MAX_SSE_STREAM_BYTES. Fails closed on a
// failed, incomplete, malformed or truncated stream. Errors never carry body text.
export async function readResponseStream(body: ReadableStream<Uint8Array>,
  onText: (text: string) => void, onFailure?: (code: unknown, usage?: Usage) => void): Promise<ModelResponse> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let total = 0;
  const fail = (): never => {
    void reader.cancel().catch(() => {});
    throw new Error("OpenAI request failed (stream)");
  };
  const handle = (block: string): ModelResponse | undefined => {
    const data = block.split("\n").filter(line => line.startsWith("data:"))
      .map(line => line.slice(5).replace(/^ /, "")).join("\n");
    if (!data || data === "[DONE]") return undefined;
    let event: StreamEvent;
    try {
      event = JSON.parse(data) as StreamEvent;
    } catch {
      return fail();
    }
    if (event?.type === "response.output_text.delta") {
      if (typeof event.delta === "string" && event.delta) onText(event.delta);
      return undefined;
    }
    if (event?.type === "response.completed") {
      const response = event.response as ModelResponse | undefined;
      if (!response || typeof response !== "object") return fail();
      return response;
    }
    if (event?.type === "error" || event?.type === "response.failed" || event?.type === "response.incomplete") {
      if (onFailure) {
        void reader.cancel().catch(() => {});
        onFailure((event.response as { error?: { code?: unknown } })?.error?.code ?? (event as { code?: unknown }).code,
          (event.response as ModelResponse | undefined)?.usage);
      }
      return fail();
    }
    return undefined;
  };
  for (;;) {
    const { done, value } = await reader.read();
    if (value) {
      total += value.byteLength;
      if (total > MAX_SSE_STREAM_BYTES) fail();
      buffer += decoder.decode(value, { stream: true });
    }
    if (done) buffer += decoder.decode() + "\n\n";
    buffer = buffer.replace(/\r\n?/g, "\n");
    let boundary: number;
    while ((boundary = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      const completed = handle(block);
      if (completed) {
        void reader.cancel().catch(() => {});
        return completed;
      }
    }
    if (buffer.length > MAX_SSE_EVENT_BYTES) fail();
    if (done) return fail();
  }
}

// Entries belong to one query. Never put this state on the shared recipe or tool.
type QueryEntry = { tool: Tool; qualified: string; recipeSucceeded?: boolean };

async function functionOutput(call: FunctionCall, catalog: Map<string, QueryEntry>,
  canUseTool: QueryOptions["canUseTool"]): Promise<{ output: string; catalogSearch?: boolean }> {
  const entry = catalog.get(call.name);
  if (!entry || !canUseTool) return { output: "Tool unavailable" };
  let args: Args;
  try {
    args = JSON.parse(call.arguments);
    if (!args || typeof args !== "object" || Array.isArray(args)) return { output: "Invalid tool arguments" };
  } catch {
    return { output: "Invalid tool arguments" };
  }
  if (entry.tool.boundRecipe) {
    const recipe = entry.tool.boundRecipe;
    // The hint restricts the requested edit. Never infer the named target from it.
    if (recipe.revisionName !== undefined) {
      if (recipe.target !== "revit" || args.target !== "revit" || args.target_tool_name !== recipe.revisionName ||
          Object.keys(args).length !== 2) return { output: revisionInstructions };
    } else if (Object.keys(args).length) {
      return { output: "This recipe takes no arguments. Call author_tool with {}." };
    }
    // Calls are awaited in order, even when a model returns a parallel batch.
    if (entry.recipeSucceeded) return { output: "No additional build started. Use the earlier author_tool result for this recipe." };
    args = { ...args, description: recipe.description, target: recipe.target, mode: "build" };
  }
  const permission = await canUseTool(entry.qualified, args);
  if (permission.behavior !== "allow") return { output: permission.message };
  const result = await entry.tool.handler(permission.updatedInput ?? args);
  if (entry.tool.boundRecipe && !result.isError) entry.recipeSucceeded = true;
  const text = result.content.filter(block => block.type === "text").map(block => block.text).join("\n");
  return { output: text, catalogSearch: !result.isError && entry.qualified === "mcp__spine__catalog_search" };
}

// Read only a small provider error envelope. Never log or replay its text.
async function contextRejection(response: Response): Promise<boolean> {
  if (response.status !== 400 || !response.body) return false;
  const reader = response.body.getReader();
  try {
    const decoder = new TextDecoder();
    let text = "", bytes = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > 16384) return false;
      text += decoder.decode(value, { stream: true });
    }
    const error = JSON.parse(text + decoder.decode())?.error;
    return error?.code === "context_length_exceeded" ||
      (typeof error?.message === "string" &&
        /^request \(\d+ tokens\) exceeds the available context size \(\d+ tokens\)(?:, try increasing it)?$/.test(error.message));
  } catch { return false; }
  finally { void reader.cancel().catch(() => {}); }
}

type CatalogPage = { library?: true; item: { output: string }; summary: string; bytes: number };

// Keep the original call and ranked names. Repeating it goes through authorization
// again. Never summarize errors, permission responses or unrelated tool outputs.
function catalogPage(item: { output: string }): CatalogPage | undefined {
  const bytes = Buffer.byteLength(JSON.stringify(item.output));
  try {
    const data = JSON.parse(item.output);
    // Keep the versioned references. Never replay partial schemas or trim a
    // failed lookup, permission decision, or graph proposal as a search hit.
    if (data?.reference_only === true && typeof data.library_index === "string" &&
        !("error" in data) && !("gap" in data) && !("proposal_only" in data)) {
      const refs = Array.isArray(data.results) ? data.results.map((hit: unknown) =>
        hit && typeof hit === "object" && "ref" in hit ? hit.ref : null) :
        typeof data.digest === "string" ? [data.ref] : [];
      if (!refs.length || !refs.every((ref: unknown) => typeof ref === "string")) return;
      const summary = JSON.stringify({ reference_only: true, ranked_refs: refs,
        omitted: "Repeat catalog_search with library:inspect: and a ref for the full contract." });
      return { library: true, item, bytes,
        summary: Buffer.byteLength(JSON.stringify(summary)) < bytes ? summary : item.output };
    }
    if (!Array.isArray(data?.matches) || Object.keys(data).some(k => k !== "matches" && k !== "library_reference") ||
        ("library_reference" in data && typeof data.library_reference !== "string") ||
        !data.matches.every((m: unknown) => m && typeof m === "object" && "name" in m && typeof m.name === "string")) return;
    const summary = JSON.stringify({
      library_reference: data.library_reference,
      ranked_names: data.matches.map((m: { name: string }) => m.name),
      omitted: "Repeat this catalog_search with the original arguments for current details and schema.",
    });
    return { item, summary: Buffer.byteLength(JSON.stringify(summary)) < bytes ? summary : item.output, bytes };
  } catch { /* Unknown response format. Preserve it verbatim. */ }
}

// History normally keeps a fresh parallel batch intact, including two ordinary
// pages. A single page over budget or a larger burst must not bypass compaction.
// Measure the escaped JSON string sent on the wire, not JS character counts.
function boundFreshCatalog(pages: CatalogPage[], budget: number) {
  if (!pages.some(p => p.bytes > budget) &&
      pages.reduce((n,p) => n + p.bytes, 0) <= 2 * budget) return;
  const share = Math.floor(budget / pages.length);
  const size = (value: string) => Buffer.byteLength(JSON.stringify(value));
  for (const page of pages) {
    if (page.bytes <= share) continue;
    if (page.library) {
      const marker = '{"reference_only":true,"omitted":"Narrow the library query or inspect fewer fields."}';
      page.item.output = page.summary = size(page.summary) <= share ? page.summary : marker;
      page.bytes = size(page.summary);
      continue;
    }
    // catalogPage has already checked the successful result shape. Keep only
    // whole entries, in ranked order. A partial schema is unsafe to use.
    const { matches, library_reference } = JSON.parse(page.item.output) as { library_reference?: string; matches: {name:string; params_schema?: unknown; capabilities?: unknown}[] };
    const ranked_names = matches.map(m => m.name);
    const omitted = "Details omitted. Do not guess parameters. Search one exact name with k=1. If still missing, ask the user.";
    const fit = (count: number) => JSON.stringify({ matches: matches.slice(0,count), library_reference, ranked_names, omitted });
    let output = fit(0);
    if (size(output) > share) {
      output = JSON.stringify({ matches: [], library_reference, omitted });
      if (size(output) > share) output = JSON.stringify({ matches: [], omitted });
    } else {
      const first = matches[0];
      if (first?.params_schema) {
        const { name, capabilities, params_schema } = first;
        const contract = JSON.stringify({ matches: [{ name, capabilities, params_schema }], library_reference, ranked_names, omitted });
        if (size(contract) <= share) output = contract;
      }
      for (let i = 1; i <= matches.length; i++) {
        const candidate = fit(i);
        if (size(candidate) > share) break;
        output = candidate;
      }
    }
    page.item.output = output;
    page.bytes = size(output);
    // Never expand a previously shortened page when the history rolls over.
    if (size(page.summary) >= page.bytes) page.summary = output;
  }
}

const LLAMA_SCHEMA_MAX_DEPTH = 64;
const SCHEMA_MAP_KEYS = ["properties", "$defs", "definitions", "patternProperties"] as const;
const SCHEMA_LIST_KEYS = ["prefixItems", "anyOf", "oneOf", "allOf"] as const;

function isSchemaObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function capMaxItems(out: Record<string, unknown>, limit: number): void {
  const existing = out.maxItems;
  out.maxItems = typeof existing === "number" && existing < limit ? existing : limit;
}

/**
 * llama.cpp's schema-to-grammar converter rejects any `items` that is not an object (a boolean or a draft-07
 * array), which zod emits for closed tuples. Contract: pure; never mutates input; only rewrites non-object items.
 * Recursion is bounded at 64 levels; deeper nodes are returned unchanged.
 */
export function llamaSafeToolSchema(schema: unknown): unknown {
  return sanitizeSchemaNode(schema, 0);
}

function sanitizeSchemaNode(node: unknown, depth: number): unknown {
  if (depth > LLAMA_SCHEMA_MAX_DEPTH || !isSchemaObject(node)) return node;
  const out: Record<string, unknown> = { ...node };
  const next = depth + 1;
  for (const key of SCHEMA_MAP_KEYS) {
    const map = node[key];
    if (!isSchemaObject(map)) continue;
    out[key] = Object.fromEntries(Object.entries(map).map(([name, child]) => [name, sanitizeSchemaNode(child, next)]));
  }
  for (const key of SCHEMA_LIST_KEYS) {
    const list = node[key];
    if (Array.isArray(list)) out[key] = list.map(child => sanitizeSchemaNode(child, next));
  }
  if (isSchemaObject(node.additionalProperties)) out.additionalProperties = sanitizeSchemaNode(node.additionalProperties, next);
  if (isSchemaObject(node.not)) out.not = sanitizeSchemaNode(node.not, next);

  const items = node.items;
  if (items === false) {
    delete out.items;
    capMaxItems(out, Array.isArray(node.prefixItems) ? node.prefixItems.length : 0);
  } else if (items === true) {
    delete out.items;
  } else if (Array.isArray(items)) {
    delete out.items;
    out.prefixItems = items.map(child => sanitizeSchemaNode(child, next));
    const extra = node.additionalItems;
    if (isSchemaObject(extra)) {
      out.items = sanitizeSchemaNode(extra, next);
      delete out.additionalItems;
    } else if (extra === undefined || extra === false) {
      capMaxItems(out, items.length);
    }
    if (typeof extra === "boolean") delete out.additionalItems;
  } else if (isSchemaObject(items)) {
    out.items = sanitizeSchemaNode(items, next);
  }
  return out;
}

export function createOpenAiSdkFacade(opts: OpenAiOptions, boundRecipe?: BoundRecipe, lookupOnly = false) {
  const endpoint = (opts.baseUrl ?? "https://api.openai.com/v1").replace(/\/$/, "") + "/responses";
  return {
    tool(name: string, description: string, shape: Tool["shape"], handler: Tool["handler"]): Tool {
      return { name, description, shape, handler };
    },
    createSdkMcpServer({ name, tools }: Server) {
      return { type: "sdk", name, tools };
    },
    async *query({ prompt, options }: { prompt: Prompt; options: QueryOptions }) {
      if (options.resume !== undefined) throw new Error("No conversation found with session ID: " + options.resume);
      const session_id = `openai-${randomUUID()}`;
      const catalog = new Map<string, QueryEntry>();
      for (const server of Object.values(options.mcpServers ?? {})) {
        for (const tool of server.tools) {
          if (!/^[A-Za-z0-9_-]{1,64}$/.test(tool.name)) continue;
          // Filter before both schema serialization and executable registry construction.
          if (lookupOnly && (server.name !== "spine" || tool.name !== "catalog_search")) continue;
          if (catalog.has(tool.name)) throw new Error("Duplicate OpenAI function name");
          const qualified = `mcp__${server.name}__${tool.name}`;
          const bind = boundRecipe && !opts.direct && qualified === "mcp__spine__author_tool";
          catalog.set(tool.name, { qualified, tool: bind ? {
            ...tool, boundRecipe,
            shape: boundRecipe.revisionName !== undefined ? { target: z.literal("revit"), target_tool_name: z.string() } : {},
            description: boundRecipe.revisionName !== undefined ? revisionInstructions
              : "Build the requested standalone recipe. Call with {}. Studio supplies the original request and host.",
          } : tool });
        }
      }
      const tools = Array.from(catalog.values(), ({ tool }) => ({
        type: "function", name: tool.name, description: tool.description, strict: false,
        parameters: llamaSafeToolSchema(z.toJSONSchema(z.object(tool.shape), { io: "input" })),
      }));
      const registry: ToolCatalog = new Map();
      for (const [name, { tool, qualified }] of catalog) {
        registry.set(name, { ...tool, schema: z.strictObject(tool.shape), qualified });
      }
      const seen = new Set<string>();
      const input = await promptItems(prompt);
      const pages: CatalogPage[] = [];
      let catalogOnly = true, retriedContext = false;
      const total: Usage = {};
      let turns = 0;
      const requestTimeoutMs = opts.requestTimeoutMs ?? DEFAULT_OPENAI_REQUEST_TIMEOUT_MS;
      const textEvent = (text: string) => ({ type: "stream_event", session_id,
        event: { type: "content_block_delta", delta: { type: "text_delta", text } } });
      while (turns < (options.maxTurns ?? 25)) {
        const deadline = AbortSignal.timeout(requestTimeoutMs);
        const signal = options.abortController
          ? AbortSignal.any([deadline, options.abortController.signal]) : deadline;
        let data: ModelResponse;
        let streamedText = false;
        if (opts.direct) {
          turns++;
          const pending: string[] = [];
          let wake: (() => void) | undefined;
          let finished = false;
          const reading = directStep(opts.direct, options.systemPrompt, input, functionsFor(registry), signal,
            text => { pending.push(text); wake?.(); })
            .then(value => ({ value }), error => ({ error }))
            .finally(() => { finished = true; wake?.(); });
          while (!finished || pending.length) {
            if (pending.length) {
              streamedText = true;
              yield textEvent(pending.shift()!);
            } else await new Promise<void>(resolve => { wake = resolve; });
          }
          const outcome = await reading;
          if ("error" in outcome) {
            const error = outcome.error;
            opts.direct.failure = error instanceof ProviderError ? error :
              new ProviderError(error instanceof Error && error.message === "converse_turn_budget_exhausted"
                ? "cap_hit" : "provider_cost_unknown");
            throw error;
          }
          data = outcome.value;
        } else {
          let response: Response;
          const requestStart = Date.now();
          for (let attempt = 0; ; attempt++) {
            try {
              response = await (opts.fetchImpl ?? fetch)(endpoint, {
                method: "POST", redirect: "manual", signal,
                headers: {
                  Authorization: `Bearer ${opts.apiKey}`, "Content-Type": "application/json",
                  Accept: "text/event-stream",
                },
                body: JSON.stringify({
                  model: opts.model, instructions: options.systemPrompt, tools, input, store: false,
                  include: ["reasoning.encrypted_content"], stream: true,
                }),
              });
            } catch (error) {
              console.error(`[openai] request transport failure (attempt ${attempt + 1}, aborted=${signal.aborted}): `
                + describeNetworkError(error, Date.now() - requestStart, opts.apiKey));
              if (attempt < NETWORK_RETRIES && !signal.aborted) continue;
              throw new Error("OpenAI request failed (network)");
            }
            if (attempt < GATEWAY_RETRIES && RETRYABLE_GATEWAY_STATUSES.has(response.status) && !signal.aborted) {
              void response.body?.cancel().catch(() => {});
              continue;
            }
            // Retry only the rejected inference, within the same deadline. Never
            // repeat a tool or retry after a potentially mutating operation.
            if (catalogOnly && !retriedContext && !signal.aborted &&
                pages.some(p => Buffer.byteLength(JSON.stringify(p.summary)) < p.bytes) &&
                await contextRejection(response) && !signal.aborted) {
              retriedContext = true;
              for (const page of pages) {
                const size = Buffer.byteLength(JSON.stringify(page.summary));
                if (size >= page.bytes) continue;
                page.item.output = page.summary;
                page.bytes = size;
              }
              continue;
            }
            break;
          }
          turns++;
          if (response.status === 429) {
            const header = response.headers.get("retry-after")?.trim();
            const seconds = header ? Number(header) : NaN;
            const retry_delay_ms = Number.isFinite(seconds) && seconds >= 0 ? seconds * 1000 : 60000;
            yield { type: "system", subtype: "api_retry", retry_delay_ms, session_id };
            yield { type: "assistant", error: "rate_limit", message: {}, session_id };
            yield { type: "result", subtype: "error_during_execution", session_id, num_turns: turns };
            return;
          }
          if (!response.ok) throw new Error(`OpenAI request failed (${response.status})`);
          const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
          if (contentType.includes("text/event-stream") && response.body) {
            // The reader runs ahead and queues deltas; this generator relays them as they land, so
            // a proxy with an idle limit (Cloudflare's 100 s) stays open while the model generates.
            const pending: string[] = [];
            const reading: {
              wake?: () => void;
              outcome?: { ok: true; value: ModelResponse } | { ok: false; error: unknown };
            } = {};
            void readResponseStream(response.body, text => {
              pending.push(text);
              reading.wake?.();
            }).then(value => { reading.outcome = { ok: true, value }; },
              error => { reading.outcome = { ok: false, error }; })
              .finally(() => reading.wake?.());
            let outcome: { ok: true; value: ModelResponse } | { ok: false; error: unknown };
            for (;;) {
              while (pending.length) {
                streamedText = true;
                yield textEvent(pending.shift()!);
              }
              if (reading.outcome) {
                outcome = reading.outcome;
                break;
              }
              await new Promise<void>(resolve => { reading.wake = resolve; });
              reading.wake = undefined;
            }
            if (!outcome.ok) {
              const error = outcome.error;
              console.error(`[openai] response stream failure (aborted=${signal.aborted}): `
                + describeNetworkError(error, Date.now() - requestStart, opts.apiKey));
              if (!signal.aborted && error instanceof Error && error.message === "OpenAI request failed (stream)") {
                throw error;
              }
              throw new Error("OpenAI request failed (network)");
            }
            data = outcome.value;
          } else {
            try {
              data = await response.json() as ModelResponse;
            } catch {
              throw new Error("OpenAI request failed (network)");
            }
          }
        }
        if (!Array.isArray(data?.output) || (data.status && data.status !== "completed")) {
          throw new Error("OpenAI request failed (incomplete)");
        }
        // A stream already relayed its text; a plain JSON body relays it here, once.
        const text = streamedText ? "" : data.output.flatMap(item => item.type === "message"
          ? item.content.filter(block => block.type === "output_text").map(block => block.text) : []).join("");
        if (text) yield textEvent(text);
        const usage: Usage = {};
        for (const key of ["input_tokens", "output_tokens"] as const) {
          const count = data.usage?.[key];
          if (typeof count === "number") {
            usage[key] = count;
            total[key] = (total[key] ?? 0) + count;
          }
        }
        yield { type: "assistant", session_id, message: { model: data.model ?? opts.model, usage } };
        const calls = data.output.filter((item): item is FunctionCall => item.type === "function_call");
        if (!calls.length) {
          yield { type: "result", subtype: "success", session_id, usage: total, num_turns: turns };
          return;
        }
        input.push(...data.output);
        if (opts.direct) {
          await executeCalls(calls, registry, options.canUseTool, seen, signal, input);
          continue;
        }
        const priorPages = pages.length;
        for (const call of calls) {
          if (signal.aborted) throw new Error("OpenAI request failed (network)");
          const { output, catalogSearch } = await functionOutput(call, catalog, options.canUseTool);
          const item = { type: "function_call_output" as const, call_id: call.call_id, output };
          if (!catalogSearch) catalogOnly = false;
          if (opts.catalogHistoryBytes && catalogSearch) {
            const page = catalogPage(item);
            if (page) pages.push(page);
          }
          input.push(item);
        }
        // Keep every call paired with a result, even for oversized fresh batches.
        if (opts.catalogHistoryBytes && pages.length > priorPages) {
          boundFreshCatalog(pages.slice(priorPages), opts.catalogHistoryBytes);
          let bytes = pages.reduce((sum, page) => sum + page.bytes, 0);
          for (let i = 0; i < priorPages && bytes > opts.catalogHistoryBytes; i++) {
            const page = pages[i]!;
            page.item.output = page.summary;
            const reduced = Buffer.byteLength(JSON.stringify(page.summary));
            bytes -= page.bytes - reduced;
            page.bytes = reduced;
          }
          // Ranked names can themselves exhaust the allowance over many turns.
          // Retire the oldest lists first, keeping the call and its result paired.
          const omitted = '{"omitted":"Repeat catalog_search for details."}';
          const markerBytes = Buffer.byteLength(JSON.stringify(omitted));
          for (let i = 0; i < priorPages && bytes > opts.catalogHistoryBytes; i++) {
            const page = pages[i]!;
            if (page.bytes <= markerBytes) continue;
            bytes -= page.bytes - markerBytes;
            page.item.output = page.summary = omitted;
            page.bytes = markerBytes;
          }
        }
      }
      yield { type: "result", subtype: "error_max_turns", session_id, usage: total, num_turns: turns };
    },
  };
}

/** Who answered, carried on every usage event so the UI can badge the turn from the real runner. */
export interface ConverseProviderIdentity {
  /** "openai" (api.openai.com via env) or "openai_compatible" (a tenant's self-hosted server). */
  provider: "openai" | "openai_compatible";
  /** Where the model runs, e.g. "local on Mac mini". Optional. */
  label?: string;
}

export class OpenAiConverseRunner implements SpineConverseRunner {
  constructor(private readonly options: OpenAiOptions & Omit<ConverseSdkRunnerOptions, "sdkImport">
    & { identity?: ConverseProviderIdentity; promptBudgetChars?: number }) {}

  /** The conversation hint must match the tool shape exposed by this adapter. */
  get bindsStudioRecipes(): boolean {
    return !this.options.direct && this.options.identity?.provider === "openai_compatible";
  }

  /** See SpineConverseRunner.promptBudgetChars: set for small-context self-hosted models. */
  get promptBudgetChars(): number | undefined {
    return this.options.promptBudgetChars;
  }

  async *run(input: ConverseRunInput) {
    // This runner cannot meter a per-turn USD budget: refuse before any model call (S2b-5).
    if ((input as ConverseRunInput & { budgetUsd?: unknown }).budgetUsd !== undefined) {
      throw new Error("converse_turn_budget_unsupported_provider");
    }
    const direct = this.options.direct;
    if (direct) {
      let emitted = false;
      const terminal = (failure: ProviderError) => {
        const code = failure.code;
        const stopReason = code === "llm_rate_limited" || code === "llm_quota_exhausted" || code === "cap_hit"
          ? code : "error";
        const messages: Record<string, string> = {
          llm_rate_limited: "The model rate limit was reached. Try again shortly.",
          llm_quota_exhausted: "The workspace provider quota is exhausted.",
          provider_cost_unknown: "Studio could not verify the provider charge. Further requests stopped.",
          cap_hit: "This request exceeds the remaining model budget.",
          provider_context_exceeded: "The conversation exceeds the selected model context window.",
          provider_auth_unavailable: "The workspace model credential is unavailable.",
        };
        return { type: "done" as const, stopReason: stopReason as import("../index.js").ConverseStopReason,
          sdkSessionId: null, error: { error_code: code, message: messages[code] ?? "The model request failed.",
            retryable: failure.status === 503 || code === "llm_rate_limited", retry_after_s: failure.retry } };
      };
      try {
        for await (const event of this.runInner(input)) {
          if (!emitted && (event.type === "usage" || event.type === "done")) {
            emitted = true;
            const { total_cost_usd, ...usage } = direct.spend.summary();
            yield { type: "usage" as const, usage: { ...usage,
              ...(total_cost_usd === null ? {} : { total_cost_usd }) } };
          }
          if (event.type === "done" && direct.failure) yield terminal(direct.failure);
          else if (event.type !== "usage") yield event;
        }
      } catch (error) {
        const { total_cost_usd, ...usage } = direct.spend.summary();
        if (!emitted) yield { type: "usage" as const, usage: { ...usage,
          ...(total_cost_usd === null ? {} : { total_cost_usd }) } };
        if (!direct.failure) throw error;
        yield terminal(direct.failure);
      }
      return;
    }
    const identity = this.options.identity ?? { provider: "openai" as const };
    for await (const event of this.runInner(input)) {
      yield event.type === "usage"
        ? { ...event, usage: { ...event.usage, provider: identity.provider,
            ...(identity.label ? { provider_label: identity.label } : {}) } }
        : event;
    }
  }

  private async *runInner(input: ConverseRunInput & { directStudio?: boolean; catalogLookup?: boolean }) {
    const { apiKey, model, fetchImpl, baseUrl, direct, requestTimeoutMs: explicitTimeoutMs, identity: _identity,
      promptBudgetChars: budget, ...hostOptions } = this.options;
    // A configured turn deadline also bounds each model request, so a long turn is never cut by
    // the shorter default request deadline. Unset keeps both defaults exactly.
    const requestTimeoutMs = explicitTimeoutMs
      ?? (hostOptions.turnTimeoutS !== undefined ? hostOptions.turnTimeoutS * 1000 : undefined);
    const binding = input.tools as typeof input.tools & { boundRecipe?: BoundRecipe };
    const request = input.directStudio && this.bindsStudioRecipes
      ? binding.boundRecipe : undefined;
    yield* new ConverseSdkRunner({
      ...hostOptions,
      // The vendor's schema factory uses the one-argument record(value) signature.
      zodImport: hostOptions.zodImport ?? (async () => ({
        z: { ...z, record: (value: z.ZodType) => z.record(z.string(), value) },
      })),
      sdkImport: async () => createOpenAiSdkFacade({
        apiKey, model, fetchImpl, baseUrl, direct,
        // Use the small-context history allowance as a conservative UTF-8 byte target for catalog replay.
        ...(budget ? { catalogHistoryBytes: budget } : {}),
        ...(requestTimeoutMs !== undefined ? { requestTimeoutMs } : {}),
      }, request, !!(budget && input.directStudio && input.catalogLookup && this.bindsStudioRecipes && !request)),
    }).run(request ? { ...input, systemPrompt: input.systemPrompt +
      (request.revisionName !== undefined ? "\n" + revisionInstructions
        : "\nFor this standalone recipe only, author_tool takes {}. Studio supplies all arguments, including the exact user message. Omit all fields.") } : input);
  }
}
