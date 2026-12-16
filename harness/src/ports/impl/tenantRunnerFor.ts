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
import { LocalDeviceRouteStore, localTurnGate, pgDeviceOwnership, resolveLocalDeviceTurn,
  type DeviceOwnershipCheck, type LocalDeviceRouteRecord, type LocalTurnGate } from "./localDeviceRoute.js";
import { createRelayFetch, responsesOverChat } from "../../localRelay/relayFetch.js";
import type { LocalRelayBroker } from "../../localRelay/localRelayBroker.js";

/** Never dialed: the local_device runner's fetch is the relay, which opens no socket. */
export const LOCAL_DEVICE_BASE_URL = "http://local-device.invalid/v1";
/** DESIGN Q5: a cold 30B load on a laptop can take minutes. */
export const LOCAL_DEVICE_FIRST_TOKEN_MS = 180_000;
/** The broker's 15 min total bound; the runner's own deadlines must not cut a slow local load first. */
const LOCAL_DEVICE_TURN_TIMEOUT_S = 900;

/** A local_device turn's route facts the adapter needs for errors and the end-of-turn release. */
export interface LocalTurnRoute {
  label: string;
  offline_policy: LocalDeviceRouteRecord["offline_policy"];
  /** Idempotent; frees this user's one local turn slot. */
  release: () => void;
  /** The last relay error code seen in this turn, if any. */
  relayError: () => string | undefined;
}

/**
 * Self-hosted tenant models run small context windows (the Mac mini's llama-server: 16,384
 * tokens, of which the system prompt and tool schemas take about 8k). Prior conversation is
 * trimmed oldest-first so the turn prompt stays within this many characters (~4-5k tokens).
 * Measured Nov 20 2026: an untrimmed Claude-era session sent 18,474 tokens and was refused.
 */
export const TENANT_PROVIDER_PROMPT_BUDGET_CHARS = 16_000;

type ChatRoute = { runner: SpineConverseRunner; secrets: string[]; local?: LocalTurnRoute };
export interface TenantRunnerFor {
  (tenantId: string, grant: AgentGrant, turn?: { subject?: string; signal?: AbortSignal }): Promise<ChatRoute | null>;
  directChat?: (tenantId: string, conflict?: boolean, budget?: number, operation?: string) => Promise<(ChatRoute & { spend: ProviderSpend }) | null>;
  /**
   * The (tenant, subject) local_device route, or null when the user has none. Holds the user's one
   * local turn slot until `local.release()`. Throws local_device_forbidden or local_turn_busy
   * (LocalDeviceRouteError, carrying `localRoute` {label, offline_policy} when a record was read).
   */
  localTurn?: (tenantId: string, subject: string, signal?: AbortSignal) => Promise<(ChatRoute & { local: LocalTurnRoute }) | null>;
}

export interface TenantRunnerForOptions {
  /** The grant directory; provider records live beside the tenant's grant files. */
  grantsDir?: string;
  libraryApp?: AppRunClient;
  /** Injectable store (tests); defaults to the file store under grantsDir. */
  store?: Pick<FileTenantProviderStore, "get">;
  env?: NodeJS.ProcessEnv;
  standardServicesResolver?: StandardServicesResolver;
  /** Injectable local_device deps (tests). Defaults: the store under grantsDir, Postgres ownership,
   *  the process-wide gate and broker. Without a grantsDir or store, no turn is ever local. */
  localDevice?: {
    store?: Pick<LocalDeviceRouteStore, "get">;
    ownership?: DeviceOwnershipCheck;
    gate?: Pick<LocalTurnGate, "acquire">;
    broker?: Pick<LocalRelayBroker, "enqueue">;
  };
}

export function createTenantRunnerFor(options: TenantRunnerForOptions): TenantRunnerFor {
  const store = options.store ?? new FileTenantProviderStore(options.grantsDir ?? "");
  if (!options.store && !options.grantsDir) throw new Error("tenant runner factory needs a grants dir");
  const env = options.env ?? process.env;
  const { standardServicesResolver } = options;
  const deviceStore = options.localDevice?.store ?? (options.grantsDir ? new LocalDeviceRouteStore(options.grantsDir) : undefined);
  const ownership = options.localDevice?.ownership ?? pgDeviceOwnership(env);
  const gate = options.localDevice?.gate ?? localTurnGate;
  const localTurn: NonNullable<TenantRunnerFor["localTurn"]> = async (tenantId, subject, signal) => {
    if (!deviceStore) return null;
    let seen: LocalDeviceRouteRecord | null = null;
    let release: (() => void) | undefined;
    try {
      const record = await resolveLocalDeviceTurn(tenantId, subject, {
        store: { get: async (t, s) => (seen = await deviceStore.get(t, s)) }, ownership,
      });
      if (!record) return null;
      release = gate.acquire(tenantId, subject);
      let relayError: string | undefined;
      const relay = createRelayFetch({ tenantId, subject, deviceId: record.device_id },
        { firstTokenMs: LOCAL_DEVICE_FIRST_TOKEN_MS, ...(signal ? { signal } : {}) }, options.localDevice?.broker);
      const runner = new OpenAiConverseRunner({
        fetchImpl: responsesOverChat(relay, code => { relayError = code; }),
        grant: { kind: "api_key", apiKey: "" }, apiKey: "", model: record.model, baseUrl: LOCAL_DEVICE_BASE_URL,
        identity: { provider: "openai_compatible", label: record.label },
        promptBudgetChars: TENANT_PROVIDER_PROMPT_BUDGET_CHARS,
        turnTimeoutS: LOCAL_DEVICE_TURN_TIMEOUT_S,
        ...(standardServicesResolver ? { standardServicesResolver } : {}),
      });
      return { runner, secrets: [], local: { label: record.label, offline_policy: record.offline_policy,
        release, relayError: () => relayError } };
    } catch (error) {
      release?.();
      // A tenant id or subject the store cannot key can never hold a record: no local route.
      if (error instanceof Error && !release && (error.message === "invalid tenant id" || error.message === "invalid subject")) {
        return null;
      }
      const record = seen as LocalDeviceRouteRecord | null;
      if (record && error && typeof error === "object") {
        Object.assign(error, { localRoute: { label: record.label, offline_policy: record.offline_policy } });
      }
      throw error;
    }
  };
  const compatible: TenantRunnerFor = async (tenantId, grant, turn) => {
    if (turn?.subject) {
      const local = await localTurn(tenantId, turn.subject, turn.signal);
      if (local) return local;
    }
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
  compatible.localTurn = localTurn;
  return compatible;
}
