import { z } from "zod";
import type { HarnessPorts } from "../index.js";
import { runBranchTargetSession, type BranchAuthorSdk } from "../../vendor/mushy-author/agent/branchTargetPrompt.js";
import { carriedFailureCategory, withFailureCategory } from "../../vendor/mushy-author/agent/captureGuards.js";
import { FileTenantProviderStore, isOpenAiChat, isStagingDeployment, openAiChatKey, TenantProviderConfigError } from "./tenantProviderStore.js";
import { readResponseStream, DEFAULT_OPENAI_REQUEST_TIMEOUT_MS } from "./openaiConverseRunner.js";

type Args = Record<string, unknown>;
type Permission = (name: string, args: Args) => Promise<{ behavior: string; updatedInput?: Args }>;
type Usage = { input_tokens: number; output_tokens: number };

export const OPENAI_STAGING_ONLY = "OpenAI tool building is staging-only";

export function createBranchRoute(grantsDir: string,
  env: NodeJS.ProcessEnv = process.env): NonNullable<HarnessPorts["branchRoute"]> {
  const store = new FileTenantProviderStore(grantsDir);
  return async tenantId => {
    if (!isOpenAiChat(await store.get(tenantId))) return null;
    const key = () => {
      if (!isStagingDeployment(env)) throw new TenantProviderConfigError(OPENAI_STAGING_ONLY);
      const value = openAiChatKey(tenantId, env);
      if (!value) throw new TenantProviderConfigError("OpenAI author unavailable");
      return value;
    };
    key();
    return {
      runner: input => {
        if (input.target && input.target !== "branch") throw new Error("Unsupported OpenAI author target");
        return runBranchTargetSession(input, { responses: responsesSdk(key, input.onOpenAiUsage) });
      },
    };
  };
}

function limit(code: unknown, status?: number, retry?: string | null): void {
  if (code === "insufficient_quota" || code === "billing_hard_limit_reached") {
    throw withFailureCategory(new Error("OpenAI project quota exhausted"), "quota_exhausted");
  }
  if (status === 429 || code === "rate_limit_exceeded") {
    const delay = retry && /^\d{1,6}$/.test(retry) ? ` (retry after ~${retry}s)` : "";
    throw withFailureCategory(new Error("OpenAI rate limited" + delay), "rate_limited");
  }
}

// Use the Branch registry itself. Only completed Responses items can invoke a handler.
// No provider resume state, transport retries or child process receives the bearer.
function responsesSdk(key: () => string, observe?: (usage: Usage) => void): BranchAuthorSdk {
  const tools = new Map<string, {
    schema: z.ZodObject; handler: Parameters<BranchAuthorSdk["tool"]>[3]; description: string;
  }>();
  return {
    tool(name, description, shape, handler) {
      const schema = shape instanceof z.ZodObject ? shape : z.strictObject(shape as z.ZodRawShape);
      tools.set(name, { schema, handler, description });
      return name;
    },
    createSdkMcpServer: server => server,
    query({ prompt, options }) {
      const controller = options.abortController as AbortController;
      const approve = options.canUseTool as Permission;
      const functions = [...tools].map(([name, tool]) => ({
        type: "function", name, description: tool.description, strict: false,
        parameters: z.toJSONSchema(tool.schema, { io: "input" }),
      }));
      const input: Args[] = [{ role: "user", content: prompt }];
      const seen = new Set<string>();
      const total = { input_tokens: 0, output_tokens: 0 };
      return {
        close: () => controller.abort(),
        async *[Symbol.asyncIterator]() {
          for (let turn = 1; turn <= Number(options.maxTurns); turn++) {
            const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(DEFAULT_OPENAI_REQUEST_TIMEOUT_MS)]);
            signal.throwIfAborted();
            const response = await fetch("https://api.openai.com/v1/responses", {
              method: "POST", redirect: "error", signal,
              headers: { Authorization: `Bearer ${key()}`, "Content-Type": "application/json", Accept: "text/event-stream" },
              body: JSON.stringify({ model: "gpt-5", instructions: options.systemPrompt, input,
                tools: functions, parallel_tool_calls: false, store: false, stream: true,
                include: ["reasoning.encrypted_content"] }),
            }).catch(() => { throw new Error("OpenAI author request failed"); });
            if (response.status === 429) {
              const body = await response.json().catch(() => null) as { error?: { code?: unknown } } | null;
              limit(body?.error?.code, 429, response.headers.get("retry-after"));
            }
            if (!response.ok || !response.body) throw new Error("OpenAI author request refused");
            // A failed terminal event can still carry billable usage. If the stream
            // cuts out, AuthorLoop's model progress leaves spend unknown (F13).
            const record = (raw?: Partial<Usage>) => {
              const { input_tokens, output_tokens } = raw ?? {};
              if (input_tokens === undefined || output_tokens === undefined ||
                  !Number.isSafeInteger(input_tokens) || !Number.isSafeInteger(output_tokens) ||
                  input_tokens < 0 || output_tokens < 0) return;
              const usage = { input_tokens, output_tokens };
              observe?.(usage);
              return usage;
            };
            const data = await readResponseStream(response.body, () => {}, (code, usage) => {
              record(usage);
              limit(code);
            }).catch(error => {
              if (carriedFailureCategory(error)) throw error;
              throw new Error("OpenAI author stream failed");
            });
            const usage = record(data.usage);
            if (!Array.isArray(data.output) || (data.status && data.status !== "completed")) {
              throw new Error("OpenAI author response incomplete");
            }
            if (!usage) throw new Error("OpenAI author usage unavailable");
            total.input_tokens += usage.input_tokens;
            total.output_tokens += usage.output_tokens;
            // Yield before dispatch so the shared turn and spend checks run before any mutation.
            yield { type: "assistant", message: { model: "gpt-5", usage } };
            const calls = data.output.filter(item => item.type === "function_call");
            input.push(...data.output);
            let accepted = false;
            for (const call of calls) {
              signal.throwIfAborted();
              if (typeof call.call_id !== "string" || !call.call_id || seen.has(call.call_id)) {
                throw new Error("Invalid OpenAI author call ID");
              }
              seen.add(call.call_id);
              let args: unknown;
              try { args = JSON.parse(call.arguments); } catch { args = null; }
              const tool = tools.get(call.name);
              const object = args && typeof args === "object" && !Array.isArray(args) ? args as Args : {};
              const permission = await approve(`mcp__branch_author__${call.name}`, object);
              if (!tool || permission.behavior !== "allow") throw new Error("Branch author tool denied");
              const parsed = tool.schema.safeParse(permission.updatedInput ?? args);
              let output = "Invalid tool arguments";
              if (parsed.success) {
                signal.throwIfAborted();
                const result = await tool.handler(parsed.data);
                if (!result.isError && call.name === "submitBranchToolProposal") {
                  accepted = true;
                  break;
                }
                output = result.content.map(block => block.text).join("\n");
              }
              input.push({ type: "function_call_output", call_id: call.call_id, output });
            }
            if (accepted || !calls.length || turn === options.maxTurns) {
              yield { type: "result", subtype: "success", usage: total, num_turns: turn };
              return;
            }
          }
        },
      };
    },
  };
}
