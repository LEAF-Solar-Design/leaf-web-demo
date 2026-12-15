import { gatewayRecord, resolveGateway, ProviderError } from "./gatewayProvider.js";
import { ProviderSpend, rates, ceiling } from "./providerSpend.js";
// The one per-tenant runner factory both harness entrypoints (src/server.ts startReal and the
// container entrypoint scripts/serve.ts) hand to SpineTurnAdapter as `tenantRunnerFor`.
//
// Default off: a tenant with no `<grantsDir>/<tenant>.provider.json` record resolves to null and
// keeps the entrypoint's normal runner. A record that cannot be honoured (host not allowlisted,
// key variable missing, malformed) throws a value-free error so the turn fails closed and never
// silently falls back to another provider. See tenantProviderStore.ts for the record contract.
import type { StandardServicesResolver } from "../../vendor/mushy-author/index.js";
import { projectLibrary } from "./projectLibrary.js";
import type { AppRunClient, AgentGrant, SpineConverseRunner } from "../index.js";
import { OpenAiConverseRunner } from "./openaiConverseRunner.js";
import { FileTenantProviderStore, isOpenAiChat, openAiChatKey, TenantProviderConfigError, resolveTenantProvider } from "./tenantProviderStore.js";

/**
 * Self-hosted tenant models run small context windows (the Mac mini's llama-server: 16,384
 * tokens, of which the system prompt and tool schemas take about 8k). Prior conversation is
 * trimmed oldest-first so the turn prompt stays within this many characters (~4-5k tokens).
 * Measured Nov 20 2026: an untrimmed Claude-era session sent 18,474 tokens and was refused.
 */
export const TENANT_PROVIDER_PROMPT_BUDGET_CHARS = 16_000;

type ChatRoute = { runner: SpineConverseRunner; secrets: string[] };
export interface TenantRunnerFor {
  (tenantId: string, grant: AgentGrant): Promise<ChatRoute | null>;
  directChat?: (tenantId: string, conflict?: boolean, budget?: number, operation?: string) => Promise<(ChatRoute & { spend: ProviderSpend }) | null>;
}

export interface TenantRunnerForOptions {
  /** The grant directory; provider records live beside the tenant's grant files. */
  grantsDir?: string;
  libraryApp?: AppRunClient;
  /** Injectable store (tests); defaults to the file store under grantsDir. */
  store?: Pick<FileTenantProviderStore, "get">;
  env?: NodeJS.ProcessEnv;
  standardServicesResolver?: StandardServicesResolver;
}

export function createTenantRunnerFor(options: TenantRunnerForOptions): TenantRunnerFor {
  const store = options.store ?? new FileTenantProviderStore(options.grantsDir ?? "");
  if (!options.store && !options.grantsDir) throw new Error("tenant runner factory needs a grants dir");
  const env = options.env ?? process.env;
  const { standardServicesResolver } = options;
  const compatible: TenantRunnerFor = async (tenantId, grant) => {
    const record = await store.get(tenantId);
    const resolved = await resolveTenantProvider({ get: async () => record }, tenantId, env);
    if (!resolved || resolved.override.provider !== "openai_compatible") return null;
    const { override, apiKey } = resolved;
    const library = options.libraryApp && options.grantsDir
      ? await projectLibrary(options.grantsDir, tenantId, options.libraryApp, record, async () =>
          JSON.stringify(await store.get(tenantId)) === JSON.stringify(record) &&
          env[override.api_key_env]?.trim() === apiKey)
      : undefined;
    const runner = new OpenAiConverseRunner({
      ...(library ? { fetchImpl: library.fetchImpl } : {}),
      grant, apiKey, model: override.model, baseUrl: override.base_url,
      identity: { provider: "openai_compatible", label: override.label },
      promptBudgetChars: TENANT_PROVIDER_PROMPT_BUDGET_CHARS,
      ...(override.turn_timeout_s !== undefined ? { turnTimeoutS: override.turn_timeout_s } : {}),
      ...(standardServicesResolver ? { standardServicesResolver } : {}),
    });
    if (library) Object.assign(runner, { resolveStudioLibrary: library.resolveStudioLibrary });
    return { secrets: [apiKey], runner };
  };
  compatible.directChat = async (tenantId, conflict, budget, operation) => {
    const raw = await store.get(tenantId);
    const route = gatewayRecord(raw);
    if (!route && !isOpenAiChat(raw)) return null;
    if (conflict) throw new ProviderError("provider_credential_grant_conflict");
    const gateway = route ? await resolveGateway(tenantId, route, env) : undefined;
    const apiKey = gateway?.apiKey ?? openAiChatKey(tenantId, env);
    if (!apiKey) throw new TenantProviderConfigError("OpenAI chat unavailable");
    const spend = new ProviderSpend(route
      ? { provider: "gateway", gateway_preset: route.preset, model: route.model }
      : { provider: "openai", model: "gpt-5" }, gateway?.rate ?? rates["gpt-5"], ceiling(env, budget), operation);
    return {
      spend, secrets: [apiKey],
      runner: new OpenAiConverseRunner({
        grant: { kind: "api_key", apiKey: "" },
        apiKey, model: spend.identity.model, direct: { apiKey, spend, gateway },
        ...(standardServicesResolver ? { standardServicesResolver } : {}),
      }),
    };
  };
  return compatible;
}
