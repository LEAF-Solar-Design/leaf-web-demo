import { gatewayPolicy } from "./gatewayModelPolicy.js";
import { catalog, gatewayOptions, gatewayRecord, hasRequestGatewayKey, invalidate, preset, ProviderError,
  resolveGateway, selection, type GatewayRecord } from "./gatewayProvider.js";
// Per-tenant converse provider override (default OFF for every tenant).
//
// One small JSON record per tenant, beside that tenant's grant files in the grant directory
// (`<grantsDir>/<tenant>.provider.json`), routes ONLY that tenant's assistant turns to an
// OpenAI- or Anthropic-compatible server such as the Mac mini's local model. No record means the tenant is
// unchanged. The record never holds a credential: it names an environment variable
// (`LEAF_PROVIDER_KEY_*`) that the harness task receives from its secret store, and the value
// is resolved server-side per turn.
//
// Fails closed: a record that names a host outside LEAF_TENANT_PROVIDER_HOSTS, a key variable
// outside the LEAF_PROVIDER_KEY_ namespace, or a key that is not present ends the turn with an
// error instead of silently falling back to another provider. The host allowlist is what stops
// a record from pointing any harness credential at an arbitrary server.
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { randomUUID } from "node:crypto";
import type {
  ModelRouteAdmin,
  ModelRouteChoice,
  ModelRouteHealth,
  ModelRouteState,
} from "../index.js";
import { isLocalDeviceSelection, LocalDeviceRouteError, LocalDeviceRouteStore, LocalDeviceSelection,
  pgDeviceOwnership, type DeviceOwnershipCheck, type LocalDeviceRouteRecord } from "./localDeviceRoute.js";

/** `local_device` is a per-user choice layered over the vendored tenant route types. */
const LOCAL_DEVICE = "local_device" as string as ModelRouteChoice;

export interface ModelRouteStateWithDevice extends ModelRouteState {
  local_device?: Pick<LocalDeviceRouteRecord, "device_id" | "model" | "label" | "offline_policy">;
}

/** ModelRouteAdmin whose get/set also take the request's verified subject (per-user local_device route). */
export interface SubjectModelRouteAdmin extends ModelRouteAdmin {
  get(tenantId: string, subject?: string): Promise<ModelRouteStateWithDevice>;
  set(tenantId: string, choice: unknown, subject?: string): Promise<ModelRouteStateWithDevice>;
}

/** Same tenant-id rule as the grant store (server/tenant_id_validator.py). */
const TENANT_ID_RE = /^[a-z0-9][a-z0-9_-]{0,62}$/;
const KEY_ENV_RE = /^LEAF_PROVIDER_KEY_[A-Z0-9_]+$/;
const MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;
const LABEL_RE = /^[A-Za-z0-9][A-Za-z0-9 .,()'&/+-]{0,63}$/;
const HOST_RE = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$/;
const MAX_RECORD_BYTES = 4096;

export interface TenantProviderOverride {
  provider: "openai_compatible" | "anthropic_compatible";
  /** Absolute https base URL of a compatible server, no trailing slash. */
  base_url: string;
  model: string;
  /** Name (never value) of the harness environment variable holding the bearer key. */
  api_key_env: string;
  /** Human label for where the model runs, shown with the model badge (e.g. "local on Mac mini"). */
  label: string;
  /** Optional turn deadline for this tenant, 10..1800 s. */
  turn_timeout_s?: number;
}

export class TenantProviderConfigError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "TenantProviderConfigError";
  }
}

export class TenantProviderUnavailableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "TenantProviderUnavailableError";
  }
}

export class LocalModelNotAvailableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "LocalModelNotAvailableError";
  }
}

export const LOCAL_MINI_PRESET: TenantProviderOverride = {
  provider: "anthropic_compatible",
  base_url: "https://llm-mini.leafdesign.ai",
  model: "qwen4-35b-a3b",
  api_key_env: "LEAF_PROVIDER_KEY_MINI",
  label: "local on Mac mini",
  turn_timeout_s: 600,
};

const LOCAL_MINI_HOST = new URL(LOCAL_MINI_PRESET.base_url).hostname;

// Runtime posture is production on both deployed tracks. Require an explicit deployment.
export function isStagingDeployment(env: NodeJS.ProcessEnv): boolean {
  return env.LEAF_STANDARD_SERVICES_ENV === "staging";
}

export function miniHostPermitted(host: string, env: NodeJS.ProcessEnv): boolean {
  return host.toLowerCase().replace(/\.$/, "") !== LOCAL_MINI_HOST || isStagingDeployment(env);
}
const HEALTH_CACHE_TTL_MS = 10_000;
const HEALTH_CACHE_MAX_ENTRIES = 16;
const DEFAULT_HEALTH_TIMEOUT_MS = 2500;
const providerHealthCache = new Map<string, { status: "up" | "down"; expiresAt: number }>();
const providerHealthInFlight = new Map<string, Promise<"up" | "down">>();

/** True only when the preset host is allowlisted and its server-side key env is non-empty. Never throws. */
export function localMiniAvailable(env: NodeJS.ProcessEnv = process.env): boolean {
  try {
    return isStagingDeployment(env) && allowedProviderHosts(env).has(LOCAL_MINI_HOST) && Boolean(env.LEAF_PROVIDER_KEY_MINI?.trim());
  } catch {
    return false;
  }
}

export function resetProviderHealthCache(): void {
  providerHealthCache.clear();
  providerHealthInFlight.clear();
}

/**
 * Unauthenticated GET `${baseUrl}/health` with `User-Agent: leaf-harness/1` and an
 * AbortSignal timeout. Cached per baseUrl for 10 s (max 16 entries, drop oldest).
 */
export async function probeProviderHealth(
  baseUrl: string,
  opts?: { fetchImpl?: typeof fetch; timeoutMs?: number; nowMs?: () => number },
): Promise<"up" | "down"> {
  const key = baseUrl.replace(/\/+$/, "");
  const now = (opts?.nowMs ?? Date.now)();
  const cached = providerHealthCache.get(key);
  if (cached && now < cached.expiresAt) {
    return cached.status;
  }
  // One in-flight probe per base URL: concurrent cold callers share it.
  const pending = providerHealthInFlight.get(key);
  if (pending) return pending;
  const probe = runProviderHealthProbe(key, now, opts);
  providerHealthInFlight.set(key, probe);
  try {
    return await probe;
  } finally {
    providerHealthInFlight.delete(key);
  }
}

async function runProviderHealthProbe(
  key: string,
  now: number,
  opts?: { fetchImpl?: typeof fetch; timeoutMs?: number; nowMs?: () => number },
): Promise<"up" | "down"> {

  const timeoutMs = opts?.timeoutMs ?? DEFAULT_HEALTH_TIMEOUT_MS;
  const fetchImpl = opts?.fetchImpl ?? fetch;
  const ac = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let status: "up" | "down" = "down";
  try {
    const timeoutPromise = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        ac.abort();
        reject(new Error("provider health probe timeout"));
      }, timeoutMs);
    });
    const res = await Promise.race([
      fetchImpl(`${key}/health`, {
        method: "GET",
        headers: { "User-Agent": "leaf-harness/1" },
        signal: ac.signal,
      }),
      timeoutPromise,
    ]);
    status = res?.status === 200 ? "up" : "down";
    await res?.body?.cancel?.().catch(() => {});
  } catch {
    status = "down";
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }

  if (providerHealthCache.has(key)) {
    providerHealthCache.delete(key);
  } else if (providerHealthCache.size >= HEALTH_CACHE_MAX_ENTRIES) {
    const oldest = providerHealthCache.keys().next().value;
    if (oldest !== undefined) providerHealthCache.delete(oldest);
  }
  providerHealthCache.set(key, { status, expiresAt: now + HEALTH_CACHE_TTL_MS });
  return status;
}

export function tenantBase(tenantId: string): string {
  if (typeof tenantId !== "string" || !TENANT_ID_RE.test(tenantId)) {
    throw new TenantProviderConfigError("invalid tenant id");
  }
  return tenantId;
}

/** Exact hostnames from LEAF_TENANT_PROVIDER_HOSTS (comma separated). Empty = feature off. */
export function allowedProviderHosts(env: NodeJS.ProcessEnv): ReadonlySet<string> {
  const hosts = (env.LEAF_TENANT_PROVIDER_HOSTS ?? "").split(",")
    .map(host => host.trim().toLowerCase()).filter(Boolean);
  for (const host of hosts) {
    if (!HOST_RE.test(host)) throw new TenantProviderConfigError("invalid LEAF_TENANT_PROVIDER_HOSTS");
  }
  return new Set(hosts.filter(host => miniHostPermitted(host, env)));
}

// Loopback LLMs: staging deployments, or an explicit local/test/dev run such as
// scripts/start-local.py (LEAF_RUNTIME_ENV=local). Deployed images default to
// LEAF_RUNTIME_ENV=production, so a deployed task cannot reach the local branch.
const LOCAL_RUNTIME_ENVS = new Set(["local", "test", "development"]);
export function loopbackLlmAllowed(env: NodeJS.ProcessEnv): boolean {
  if (env.LEAF_ALLOW_LOOPBACK_LLM?.trim() !== "1") return false;
  return isStagingDeployment(env) || LOCAL_RUNTIME_ENVS.has(env.LEAF_RUNTIME_ENV ?? "");
}

export function isLoopbackHostname(hostname: string): boolean {
  const host = hostname.toLowerCase().replace(/\.$/, "");
  return /^127\.\d+\.\d+\.\d+$/.test(host) || ["localhost", "[::1]", "::1"].includes(host);
}

/** Validate an untrusted record. Returns a normalized copy or throws a value-free error. */
export function parseTenantProviderOverride(raw: unknown, allowedHosts: ReadonlySet<string>,
  options?: { allowLoopback?: boolean }): TenantProviderOverride {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new TenantProviderConfigError("invalid record");
  const record = raw as Record<string, unknown>;
  const known = new Set(["provider", "base_url", "model", "api_key_env", "label", "turn_timeout_s", "updated_at"]);
  if (Object.keys(record).some(key => !known.has(key))) throw new TenantProviderConfigError("unknown field");
  if (record.provider !== "openai_compatible" && record.provider !== "anthropic_compatible") {
    throw new TenantProviderConfigError("invalid provider");
  }
  if (typeof record.base_url !== "string" || record.base_url.length > 256) {
    throw new TenantProviderConfigError("invalid base_url");
  }
  let url: URL;
  try {
    url = new URL(record.base_url);
  } catch {
    throw new TenantProviderConfigError("invalid base_url");
  }
  const local = isLoopbackHostname(url.hostname);
  if (local && !options?.allowLoopback) throw new TenantProviderConfigError("loopback not allowed");
  const explicitPort = /^https?:\/\/(?:\[[^\]]+\]|[^/?#:]+):[0-9]+(?:[/?#]|$)/i.test(record.base_url);
  if ((local ? !["http:", "https:"].includes(url.protocol) || !explicitPort : url.protocol !== "https:" || !!url.port) ||
      url.username || url.password || url.search || url.hash) {
    throw new TenantProviderConfigError("invalid base_url");
  }
  if (!local && !allowedHosts.has(url.hostname.toLowerCase())) throw new TenantProviderConfigError("base_url host not allowed");
  if (typeof record.model !== "string" || !MODEL_RE.test(record.model)) throw new TenantProviderConfigError("invalid model");
  if (typeof record.api_key_env !== "string" || !KEY_ENV_RE.test(record.api_key_env)) {
    throw new TenantProviderConfigError("invalid api_key_env");
  }
  if (record.label !== undefined && (typeof record.label !== "string" || !LABEL_RE.test(record.label))) {
    throw new TenantProviderConfigError("invalid label");
  }
  const timeout = record.turn_timeout_s;
  if (timeout !== undefined && (typeof timeout !== "number" || !Number.isInteger(timeout) || timeout < 10 || timeout > 1800)) {
    throw new TenantProviderConfigError("invalid turn_timeout_s");
  }
  return {
    provider: record.provider,
    base_url: url.href.replace(/\/+$/, ""),
    model: record.model,
    api_key_env: record.api_key_env,
    label: record.label ?? "tenant model",
    ...(timeout !== undefined ? { turn_timeout_s: timeout as number } : {}),
  };
}

export function deploymentProviderOverride(raw: unknown, env: NodeJS.ProcessEnv): TenantProviderOverride {
  const override = parseTenantProviderOverride(raw, allowedProviderHosts(env), { allowLoopback: loopbackLlmAllowed(env) });
  // The preset's reserved credential identifies it even behind another allowlisted host.
  if (override.api_key_env === LOCAL_MINI_PRESET.api_key_env && !isStagingDeployment(env)) {
    throw new TenantProviderConfigError("local mini requires staging");
  }
  return override;
}

// The marker cannot name a key, model or endpoint. Keep this namespace outside
// KEY_ENV_RE so compatible-server records cannot borrow OpenAI credentials.
export function isOpenAiChat(raw: unknown): boolean {
  return !!raw && typeof raw === "object" && (raw as { provider?: unknown }).provider === "openai";
}

export function openAiChatKey(tenantId: string, env: NodeJS.ProcessEnv): string | undefined {
  if (!isStagingDeployment(env) || env.LEAF_STUDIO_OPENAI_CHAT !== "1") return;
  const suffix = Buffer.from(tenantBase(tenantId)).toString("hex").toUpperCase();
  return env[`STUDIO_OPENAI_KEY_${suffix}`]?.trim() || undefined;
}

/** File-backed store in the grant directory. Reads are uncached so an admin write applies on the next turn. */
export class FileTenantProviderStore {
  constructor(private readonly dir: string) {}

  private path(tenantId: string): string {
    return join(this.dir, `${tenantBase(tenantId)}.provider.json`);
  }

  /** The raw record, or null when the tenant has no override. */
  async get(tenantId: string): Promise<unknown | null> {
    let text: string;
    try {
      text = await readFile(this.path(tenantId), "utf8");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
      throw new TenantProviderConfigError("provider record unreadable");
    }
    if (Buffer.byteLength(text) > MAX_RECORD_BYTES) throw new TenantProviderConfigError("provider record too large");
    try {
      return JSON.parse(text);
    } catch {
      throw new TenantProviderConfigError("provider record unreadable");
    }
  }

  /** Validate and write atomically. Returns the stored record. */
  async put(tenantId: string, raw: unknown, allowedHosts: ReadonlySet<string>): Promise<TenantProviderOverride> {
    const record = parseTenantProviderOverride(raw, allowedHosts);
    await this.write(tenantId, record);
    return record;
  }

  async selectOpenAi(tenantId: string): Promise<void> {
    await this.write(tenantId, { provider: "openai" });
  }

  async selectGateway(tenantId: string, route: GatewayRecord) {
    await this.write(tenantId, gatewayRecord(route)!);
  }

  private async write(tenantId: string, record: TenantProviderOverride | GatewayRecord | { provider: "openai" }): Promise<void> {
    const target = this.path(tenantId);
    await mkdir(this.dir, { recursive: true });
    const temp = `${target}.${randomUUID()}.tmp`;
    await writeFile(temp, JSON.stringify({ ...record, updated_at: new Date().toISOString() }) + "\n",
      { encoding: "utf8", mode: 0o600 });
    await rename(temp, target);
  }

  async remove(tenantId: string): Promise<void> {
    await rm(this.path(tenantId), { force: true });
  }
}

export interface ResolvedTenantProvider {
  override: TenantProviderOverride;
  apiKey: string;
}

/**
 * Resolve one tenant's override for a turn: null when the tenant has none (the unchanged
 * path). Throws a value-free error when a record exists but cannot be honoured.
 */
export async function resolveTenantProvider(store: Pick<FileTenantProviderStore, "get">, tenantId: string,
  env: NodeJS.ProcessEnv): Promise<ResolvedTenantProvider | null> {
  const raw = await store.get(tenantId);
  if (raw === null) return null;
  const override = deploymentProviderOverride(raw, env);
  const apiKey = env[override.api_key_env]?.trim();
  if (!apiKey) throw new TenantProviderConfigError("provider key unavailable");
  return { override, apiKey };
}

export function createModelRouteAdmin(options: {
  grantsDir: string;
  env?: NodeJS.ProcessEnv;
  fetchImpl?: typeof fetch;
  /** Device ownership check for the local_device route; defaults to the Postgres link_devices registry. */
  ownership?: DeviceOwnershipCheck;
}): SubjectModelRouteAdmin {
  const store = new FileTenantProviderStore(options.grantsDir);
  const deviceStore = new LocalDeviceRouteStore(options.grantsDir);
  const env = options.env ?? process.env;
  const { fetchImpl } = options;
  const ownership = options.ownership ?? pgDeviceOwnership(env);

  const get = async (tenantId: string, subject?: string): Promise<ModelRouteStateWithDevice> => {
    const state: ModelRouteStateWithDevice = await getTenant(tenantId);
    if (!subject) return state;
    state.options.push({ id: LOCAL_DEVICE, label: "My computer (LocalLink)", available: true });
    const record = await deviceStore.get(tenantId, subject);
    if (record) {
      state.choice = LOCAL_DEVICE;
      const { device_id, model, label, offline_policy } = record;
      state.local_device = { device_id, model, label, offline_policy };
    }
    return state;
  };

  /** Choosing any tenant route with a subject drops that user's own local_device record. */
  const clearDevice = async (tenantId: string, subject?: string): Promise<ModelRouteStateWithDevice> => {
    if (subject) await deviceStore.remove(tenantId, subject);
    return get(tenantId, subject);
  };

  const getTenant = async (tenantId: string): Promise<ModelRouteState> => {
    const raw = await store.get(tenantId);
    let choice: ModelRouteChoice = "claude";
    const rec = raw && typeof raw === "object" && !Array.isArray(raw) ? (raw as Record<string, unknown>) : null;
    if (raw !== null) {
      if (rec?.provider === "gateway") {
        choice = "gateway";
      } else if (isOpenAiChat(rec)) {
        choice = "openai";
      } else if (rec && rec.provider === LOCAL_MINI_PRESET.provider && rec.base_url === LOCAL_MINI_PRESET.base_url &&
          rec.model === LOCAL_MINI_PRESET.model && rec.api_key_env === LOCAL_MINI_PRESET.api_key_env) {
        choice = "local_mini";
      } else {
        choice = "custom";
      }
    }
    const available = localMiniAvailable(env);
    const health: ModelRouteHealth = available
      ? await probeProviderHealth(LOCAL_MINI_PRESET.base_url, { fetchImpl })
      : "unknown";
    const state: ModelRouteState = {
      choice,
      options: [
        { id: "claude", label: "Claude (API)", available: true },
        { id: "local_mini", label: "Local: Qwen4 on mini", available, health },
      ],
    };
    const enabled = !!openAiChatKey(tenantId, env);
    if (enabled || choice === "openai") {
      state.options.push({ id: "openai", label: "OpenAI GPT-5 (chat and AutoCAD builds)", available: enabled });
    }
    const presets = gatewayOptions(tenantId, env);
    if (choice === "gateway" || isStagingDeployment(env) && env.LEAF_STUDIO_GATEWAY === "1" || hasRequestGatewayKey()) {
      state.gateway_presets = presets;
      state.options.push({ id: "gateway", label: "Model gateway", available: presets.some(p => p.available) });
      // Keep settings editable for retired presets. Execution still requires a valid gatewayRecord.
      const route = choice === "gateway" && preset.safeParse(rec?.preset).success
        ? gatewayRecord(raw) : null;
      if (route) {
        const { preset, model, effort } = route;
        state.gateway = { preset, model, ...(effort ? { effort } : {}),
          // Keyless reads (a free-credit tenant: the platform key rides only on its turns) report the
          // reviewed policy row; builds are still checked at the build call by resolveGateway.
          author_supported: env.LEAF_STUDIO_GATEWAY_AUTHOR === "1" &&
            (presets.some(p => p.id === preset && p.available) ? (await catalog(tenantId, preset, env, fetchImpl)
              .catch(() => [])).some(m => m.id === model && m.author_supported)
              : gatewayPolicy.authors.some(a => a.id === model)) };
      }
    }
    return state;
  };

  const set = async (tenantId: string, choice: unknown, subject?: string): Promise<ModelRouteStateWithDevice> => {
    tenantBase(tenantId);
    if (isLocalDeviceSelection(choice)) {
      // Per user, every plan (A1). Never touches the tenant-wide record.
      if (!subject) throw new TenantProviderConfigError("local_device route requires a user");
      const parsed = LocalDeviceSelection.safeParse(choice);
      if (!parsed.success) throw new TenantProviderConfigError("invalid local_device route");
      if (!await ownership(tenantId, subject, parsed.data.device_id)) {
        throw new LocalDeviceRouteError("device_not_found", 404);
      }
      await deviceStore.put(tenantId, subject, parsed.data);
      return get(tenantId, subject);
    }
    invalidate(tenantId);
    if (typeof choice === "object") {
      const parsed = selection.safeParse(choice);
      if (!parsed.success) throw new ProviderError("invalid_gateway_route", 400);
      const { preset, model, effort } = parsed.data;
      await resolveGateway(tenantId, parsed.data, env, false, fetchImpl);
      await store.selectGateway(tenantId, { provider: "gateway", preset, model,
        ...(effort ? { effort } : {}), updated_at: new Date().toISOString() });
      return clearDevice(tenantId, subject);
    }
    if (choice === "claude") {
      await store.remove(tenantId);
      return clearDevice(tenantId, subject);
    }
    if (choice === "openai") {
      if (!openAiChatKey(tenantId, env)) throw new TenantProviderConfigError("OpenAI chat unavailable");
      await store.selectOpenAi(tenantId);
      return clearDevice(tenantId, subject);
    }
    if (choice === "local_mini") {
      if (!localMiniAvailable(env)) {
        throw new LocalModelNotAvailableError("local model is not available");
      }
      await store.put(tenantId, LOCAL_MINI_PRESET, allowedProviderHosts(env));
      return clearDevice(tenantId, subject);
    }
    throw new TenantProviderConfigError("invalid model route choice");
  };

  return { get, set, async models(tenant, value) {
    const id = preset.safeParse(value);
    if (!id.success) throw new ProviderError("invalid_gateway_preset", 400);
    const models = await catalog(tenant, id.data, env, fetchImpl);
    return { models: models.map(({ rate, author, ...m }) => ({ ...m, author_supported: m.author_supported && env.LEAF_STUDIO_GATEWAY_AUTHOR === "1" })) };
  } };
}
