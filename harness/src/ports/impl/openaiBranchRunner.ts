import { markAuthorBudgetExhausted, withAuthorCost } from "../../vendor/mushy-author/ports/impl/agentSdkRunner.js";
import { z } from "zod";
import type { HarnessPorts } from "../index.js";
import { runBranchTargetSession, type BranchAuthorSdk } from "../../vendor/mushy-author/agent/branchTargetPrompt.js";
import { withFailureCategory } from "../../vendor/mushy-author/agent/captureGuards.js";
import { FileTenantProviderStore, isOpenAiChat, isStagingDeployment, openAiChatKey, TenantProviderConfigError } from "./tenantProviderStore.js";
import { gatewayRecord, hasRequestGatewayKey, resolveGateway, ProviderError } from "./gatewayProvider.js";
import { ProviderSpend, rates, ceiling } from "./providerSpend.js";
import { DEFAULT_STREAM_IDLE_TIMEOUT_MS, directStep, type Direct } from "./chatCompletionsTransport.js";
import { functionsFor, executeCalls, type ToolCatalog } from "./openAiToolContract.js";

/** Per-step wall-clock ceiling for branch-author LLM turns (bounded by the turn abort controller and SSE idle watchdog). */
export const BRANCH_AUTHOR_STEP_TIMEOUT_MS = 300_000;

type Args = Record<string, unknown>;
type Permission = (name: string, args: Args) => Promise<{ behavior: string; updatedInput?: Args }>;
type Usage = { input_tokens: number; output_tokens: number };

export class BranchRouteError extends TenantProviderConfigError {}

export function createBranchRoute(grantsDir: string,
  env: NodeJS.ProcessEnv = process.env,
  routeOptions?: { stepTimeoutMs?: number; streamIdleTimeoutMs?: number }): NonNullable<HarnessPorts["branchRoute"]> {
  const stepTimeoutMs = routeOptions?.stepTimeoutMs !== undefined
    && Number.isFinite(routeOptions.stepTimeoutMs) && routeOptions.stepTimeoutMs > 0
    ? routeOptions.stepTimeoutMs : BRANCH_AUTHOR_STEP_TIMEOUT_MS;
  const streamIdleTimeoutMs = routeOptions?.streamIdleTimeoutMs ?? DEFAULT_STREAM_IDLE_TIMEOUT_MS;
  const store = new FileTenantProviderStore(grantsDir);
  return async tenantId => {
    const raw = await store.get(tenantId);
    const route = gatewayRecord(raw);
    if (!route && !isOpenAiChat(raw)) return null;
    const checkRoute = () => {
      // Outside staging only a gateway route with a per-turn key (the app's
      // X-Leaf-Gateway-Key) and the explicit author flag may build tools.
      const perTurnGateway = !!route && hasRequestGatewayKey() && env.LEAF_STUDIO_GATEWAY_AUTHOR === "1";
      if (!isStagingDeployment(env) && !perTurnGateway) throw new BranchRouteError(route
        ? "Gateway tool building is staging-only" : "OpenAI tool building is staging-only");
      if (!route && !openAiChatKey(tenantId, env))
        throw new BranchRouteError("OpenAI tool building is unavailable for this workspace");
    };
    checkRoute();
    return {
      runner: async input => {
        if (input.target && input.target !== "branch") throw new Error("Unsupported author target");
        checkRoute();
        let cap: number;
        try { cap = ceiling(env, input.budgetUsd); }
        catch (error) {
          if (error instanceof ProviderError) throw withAuthorCost(error, 0);
          throw error;
        }
        const gateway = route ? await resolveGateway(tenantId, route, env, true) : undefined;
        const apiKey = gateway?.apiKey ?? openAiChatKey(tenantId, env);
        if (!apiKey) throw new ProviderError("provider_auth_unavailable");
        const spend = new ProviderSpend(route
          ? { provider: "gateway", model: route.model, gateway_preset: route.preset }
          : { provider: "openai", model: "gpt-5" }, gateway?.rate ?? rates["gpt-5"], cap, input.providerOperation);
        const direct: Direct = { apiKey, gateway, spend };
        try {
          return await runBranchTargetSession(input, {
            responses: responsesSdk(direct, input.onOpenAiUsage, stepTimeoutMs, streamIdleTimeoutMs),
          });
        } catch (error) {
          const summary = spend.summary();
          const refused = direct.failure ?? error;
          if (error instanceof Error && error.message === "converse_turn_budget_exhausted") {
            throw markAuthorBudgetExhausted(withAuthorCost(error, summary.total_cost_usd ?? 0));
          }
          throw summary.usage_incomplete || summary.total_cost_usd === null
            ? refused : withAuthorCost(refused, summary.total_cost_usd);
        }
      },
    };
  };
}

function responsesSdk(
  direct: Direct,
  observe?: (usage: Usage) => void,
  stepTimeoutMs: number = BRANCH_AUTHOR_STEP_TIMEOUT_MS,
  streamIdleTimeoutMs: number = DEFAULT_STREAM_IDLE_TIMEOUT_MS,
): BranchAuthorSdk {
  const tools: ToolCatalog = new Map();
  return {
    tool(name, description, shape, handler) {
      const schema = shape instanceof z.ZodObject ? shape : z.strictObject(shape as z.ZodRawShape);
      tools.set(name, { schema, handler, description, qualified: "mcp__branch_author__" + name });
      return name;
    },
    createSdkMcpServer: server => server,
    query({ prompt, options }) {
      const controller = options.abortController as AbortController;
      const approve = options.canUseTool as Permission;
      const functions = functionsFor(tools);
      const input: Args[] = [{ role: "user", content: prompt }];
      const seen = new Set<string>();
      const total = { input_tokens: 0, output_tokens: 0 };
      return {
        close: () => controller.abort(),
        async *[Symbol.asyncIterator]() {
          let truncationRetries = 0;
          for (let turn = 1; turn <= Number(options.maxTurns); turn++) {
            const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(stepTimeoutMs)]);
            signal.throwIfAborted();
            const beforeSpend = direct.spend.summary();
            let data: Awaited<ReturnType<typeof directStep>>;
            try {
              data = await directStep(direct, options.systemPrompt, input, functions, signal, () => {}, observe, streamIdleTimeoutMs);
            } catch (error) {
              if (error instanceof ProviderError
                && error.code === "provider_response_truncated"
                && truncationRetries < 1
                && !direct.spend.summary().usage_incomplete) {
                const afterSpend = direct.spend.summary();
                total.input_tokens += Math.max(0, afterSpend.input_tokens - beforeSpend.input_tokens);
                total.output_tokens += Math.max(0, afterSpend.output_tokens - beforeSpend.output_tokens);
                truncationRetries++;
                direct.failure = undefined;
                input.push(
                  { type: "message", role: "assistant", content: "(previous response reached output length limit before calling a tool)" },
                  {
                    role: "user",
                    content: "Your previous response hit the output length limit before calling a tool. Keep your reasoning brief and immediately call stageBranchLib for one small helper module (50-120 lines) or submitBranchToolProposal.",
                  },
                );
                turn--;
                continue;
              }
              if (error instanceof ProviderError) direct.failure = error;
              if (error instanceof ProviderError && error.status === 429)
                throw withFailureCategory(error, error.code === "llm_quota_exhausted" ? "quota_exhausted" : "rate_limited");
              throw error;
            }
            const usage = { input_tokens: data.usage!.input_tokens!, output_tokens: data.usage!.output_tokens! };
            const { input_tokens, output_tokens } = usage;
            total.input_tokens += input_tokens;
            total.output_tokens += output_tokens;
            // Yield before dispatch so the shared turn and spend checks run before any mutation.
            yield { type: "assistant", message: { model: direct.spend.identity.model, usage } };
            const calls = data.output.filter(item => item.type === "function_call");
            input.push(...data.output);
            const accepted = await executeCalls(calls, tools, approve, seen, signal, input, true);
            if (accepted || !calls.length || turn === options.maxTurns) {
              yield { type: "result", subtype: "success", usage: total, total_cost_usd: direct.spend.summary().total_cost_usd, num_turns: turn };
              return;
            }
          }
        },
      };
    },
  };
}
