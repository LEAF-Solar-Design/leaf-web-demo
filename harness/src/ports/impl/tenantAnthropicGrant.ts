import { gatewayRecord } from "./gatewayProvider.js";
import { randomUUID } from "node:crypto";
import type { AgentGrant, GrantLease, OAuthGrantProvider } from "../index.js";
import { recordTenantModelGrant } from "./leafStandardServicesResolver.js";
import {
  FileTenantProviderStore, isOpenAiChat, deploymentProviderOverride, isLoopbackHostname, loopbackLlmAllowed,
  LOCAL_MINI_PRESET, probeProviderHealth, TenantProviderConfigError,
  TenantProviderUnavailableError,
} from "./tenantProviderStore.js";

/** Per-tenant SDK routing; credentials are resolved only on the trusted harness host. */
export class TenantAnthropicGrantProvider implements OAuthGrantProvider {
  private readonly store: FileTenantProviderStore;
  private readonly probe: (baseUrl: string) => Promise<"up" | "down">;
  readonly acquireGrant?: OAuthGrantProvider["acquireGrant"];
  readonly settleGrant?: OAuthGrantProvider["settleGrant"];

  constructor(
    private readonly inner: OAuthGrantProvider,
    grantsDir: string,
    private readonly env: NodeJS.ProcessEnv = process.env,
    opts?: { probe?: (baseUrl: string) => Promise<"up" | "down"> },
  ) {
    this.store = new FileTenantProviderStore(grantsDir);
    this.probe = opts?.probe ?? ((baseUrl) => probeProviderHealth(baseUrl));
    // Chat turns take a lease (acquireGrant) when the inner provider pools grants; a tenant with an
    // anthropic_compatible record must get its own route on that path too, never a pooled grant.
    if (inner.acquireGrant) {
      this.acquireGrant = async (tenantId: string): Promise<GrantLease> => {
        const own = await this.routedGrant(tenantId);
        if (own) {
          recordTenantModelGrant(tenantId, own);
          return { grant: own, account_id: "tenant-provider", lease_id: `tenant-provider:${randomUUID()}` };
        }
        return inner.acquireGrant!(tenantId);
      };
    }
    if (inner.settleGrant) {
      this.settleGrant = async (tenantId, leaseId, outcome) => {
        if (leaseId.startsWith("tenant-provider:")) return;
        return inner.settleGrant!(tenantId, leaseId, outcome);
      };
    }
  }

  async getGrant(tenantId: string): Promise<AgentGrant> {
    return (await this.routedGrant(tenantId)) ?? this.inner.getGrant(tenantId);
  }

  /** The tenant's anthropic_compatible grant, or null when it has none (fails closed on a bad record). */
  private async routedGrant(tenantId: string): Promise<AgentGrant | null> {
    const raw = await this.store.get(tenantId);
    if (raw === null || gatewayRecord(raw) || isOpenAiChat(raw)) return null; // OpenAI inference resolves separately from mount authority.
    const override = deploymentProviderOverride(raw, this.env);
    const localOpenAi = override.provider === "openai_compatible" && loopbackLlmAllowed(this.env) &&
      isLoopbackHostname(new URL(override.base_url).hostname);
    if (override.provider === "openai_compatible" && !localOpenAi) return null;
    const apiKey = this.env[override.api_key_env]?.trim();
    if (!apiKey) throw new TenantProviderConfigError("provider key unavailable");
    // Only the fixed local preset is probed: other allowlisted endpoints may not serve /health.
    if (override.provider === "anthropic_compatible" && override.base_url === LOCAL_MINI_PRESET.base_url) {
      if (await this.probe(override.base_url) === "down") {
        throw new TenantProviderUnavailableError("local model provider is unavailable");
      }
    }
    const baseUrl = localOpenAi ? override.base_url.replace(/\/v1$/, "") : override.base_url;
    return { kind: "api_key", apiKey, baseUrl, model: override.model, label: override.label };
  }
}
