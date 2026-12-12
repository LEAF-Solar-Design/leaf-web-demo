import { AsyncLocalStorage } from "node:async_hooks";
import { createHash } from "node:crypto";

import { validApprovalDigest } from "../../vendor/mushy-author/ports/impl/standardServices.js";

import type {
  AgentRunInput,
  AgentRunResult,
  AgentRunner,
  GrantLease,
  GrantSettlement,
  OAuthGrantProvider,
} from "../index.js";
import type {
  RunnerCapabilityProfileId,
  StandardServiceIdentity,
  StandardServicesResolver,
  StandardServicesSessionAttachment,
  TenantBrokerApprovalStore,
  TenantBrokerAuthorization,
  TenantBrokerCompletionReceipt,
  TenantBrokerPendingApprovalBinding,
  TrustedStandardServicesContext,
} from "../../vendor/mushy-author/index.js";
import { TenantBrokerStandardServiceProvider } from "../../vendor/mushy-author/index.js";
import {
  MAX_STANDARD_SERVICE_ARTIFACT_IDS,
  requiredStandardServiceArtifactId,
} from "./standardServiceArtifactContract.js";
import type { LeafTenantBrokerApprovalStore } from "./tenantBrokerApprovalStore.js";

const MAX_ATTACHMENT_BYTES = 64 * 1024;
const DEFAULT_TIMEOUT_MS = 5_000;
const ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$/;
const TOKEN = /^[A-Za-z0-9._~-]{16,8192}$/;
const CANONICAL_EXPIRY = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/;
const CANONICAL_BROKER_ORIGIN = {
  staging: "https://staging-api.leafdesign.ai",
  production: "https://api.leafdesign.ai",
} as const;
const BROKER_MCP_PATH = "/mcp";

type FetchLike = typeof fetch;

function canonicalExpiryMillis(value: unknown): number | null {
  if (typeof value !== "string" || value.length !== 24 || !CANONICAL_EXPIRY.test(value)) return null;
  const parsed = Date.parse(value);
  if (!Number.isSafeInteger(parsed)) return null;
  try {
    return new Date(parsed).toISOString() === value ? parsed : null;
  } catch {
    return null;
  }
}

interface AttachmentResponse {
  bearer_token: string;
  channel_secret: string;
  expires_at: string;
  identity: StandardServiceIdentity;
}

export interface AuthorAuthority {
  tenant_id: string;
  session_id: string;
  authority_session_id: string;
  authority_turn_id: string;
  subscription_mount_id?: string;
}

const authorAuthority = new AsyncLocalStorage<AuthorAuthority>();

// A tenant model lease has no linked subscription. Bind its exact grant to
// this invocation only, without treating the routing label as a mount.
const tenantModelGrants = new WeakMap<AuthorAuthority, GrantLease["grant"]>();

export function recordTenantModelGrant(tenantId: string, grant: GrantLease["grant"]): void {
  const current = authorAuthority.getStore();
  if (!current) return;
  if (current.tenant_id !== tenantId) throw new Error("standard_services_authority_tenant_mismatch");
  tenantModelGrants.set(current, grant);
}

function requiredId(name: string, value: unknown): string {
  if (typeof value !== "string" || !ID.test(value)) {
    throw new Error(`standard_services_exchange_invalid:${name}`);
  }
  return value;
}

function runnerProfile(value: unknown): RunnerCapabilityProfileId {
  const profile = requiredId("runner_profile_id", value);
  if (profile !== "author" && profile !== "spine") {
    throw new Error("standard_services_exchange_invalid:runner_profile_id");
  }
  return profile;
}

export function parseStandardServicesEnvironment(value: string | undefined): "local" | "staging" | "production" {
  const normalized = (value ?? "").trim().toLowerCase();
  if (normalized === "local" || normalized === "development" || normalized === "test") return "local";
  if (normalized === "staging" || normalized === "production") return normalized;
  throw new Error("LEAF_RUNTIME_ENV must be local, staging, or production for standard services");
}

export function standardServicesEnvironmentFromEnv(
  env: NodeJS.ProcessEnv = process.env,
): "local" | "staging" | "production" {
  const runtime = parseStandardServicesEnvironment(env.LEAF_RUNTIME_ENV);
  if (env.LEAF_STANDARD_SERVICES_ENV === undefined) return runtime;
  const selected = parseStandardServicesEnvironment(env.LEAF_STANDARD_SERVICES_ENV);
  const compatible = selected === runtime
    || (runtime === "production" && selected === "staging");
  if (!compatible) {
    throw new Error(
      "LEAF_STANDARD_SERVICES_ENV is incompatible with LEAF_RUNTIME_ENV",
    );
  }
  return selected;
}

function parseAppOrigin(value: string, environment: "local" | "staging" | "production"): URL {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error("LEAF_APP_URL must be an absolute origin");
  }
  if (
    !["http:", "https:"].includes(url.protocol)
    || !url.hostname
    || url.username
    || url.password
    || url.search
    || url.hash
    || !["", "/"].includes(url.pathname)
  ) {
    throw new Error("LEAF_APP_URL must be an HTTP(S) origin without credentials or a path");
  }
  const loopback = ["127.0.0.1", "localhost", "::1"].includes(url.hostname.toLowerCase());
  if (url.protocol !== "https:" && !(environment === "local" && url.protocol === "http:" && loopback)) {
    throw new Error("LEAF_APP_URL must use HTTPS outside local loopback");
  }
  return new URL(url.origin);
}

function parseBrokerEndpoint(value: string, environment: "local" | "staging" | "production"): URL {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error("LEAF_TENANT_MCP_BROKER_URL must be an absolute URL");
  }
  if (
    !url.hostname
    || url.username
    || url.password
    || url.search
    || url.hash
    || !["", "/"].includes(url.pathname)
  ) {
    throw new Error("LEAF_TENANT_MCP_BROKER_URL must not contain credentials, query, or fragment");
  }
  const loopback = ["127.0.0.1", "localhost", "::1"].includes(url.hostname.toLowerCase());
  if (environment === "local") {
    if (!loopback || !["http:", "https:"].includes(url.protocol)) {
      throw new Error("LEAF_TENANT_MCP_BROKER_URL must use an explicit local loopback origin in local mode");
    }
    return new URL(BROKER_MCP_PATH, url.origin);
  }
  const canonicalOrigin = CANONICAL_BROKER_ORIGIN[environment];
  if (url.protocol !== "https:" || url.origin !== canonicalOrigin) {
    throw new Error("LEAF_TENANT_MCP_BROKER_URL must match the canonical tenant broker origin");
  }
  return new URL(BROKER_MCP_PATH, canonicalOrigin);
}

async function boundedJson(response: Response): Promise<unknown> {
  const length = response.headers.get("content-length");
  if (length) {
    const declared = Number(length);
    if (!Number.isSafeInteger(declared) || declared < 0) {
      throw new Error("standard_services_exchange_response_invalid");
    }
    if (declared > MAX_ATTACHMENT_BYTES) {
      throw new Error("standard_services_exchange_response_too_large");
    }
  }
  if (!response.body) throw new Error("standard_services_exchange_response_missing");
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_ATTACHMENT_BYTES) {
      await reader.cancel();
      throw new Error("standard_services_exchange_response_too_large");
    }
    chunks.push(value);
  }
  const body = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    body.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return JSON.parse(new TextDecoder().decode(body));
  } catch {
    throw new Error("standard_services_exchange_response_invalid");
  }
}

function parseAttachment(value: unknown): AttachmentResponse {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("standard_services_exchange_response_invalid");
  }
  const body = value as Record<string, unknown>;
  const identityValue = body.identity;
  if (!identityValue || typeof identityValue !== "object" || Array.isArray(identityValue)) {
    throw new Error("standard_services_exchange_identity_invalid");
  }
  const identityRaw = identityValue as Record<string, unknown>;
  const identity: StandardServiceIdentity = {
    tenant_id: requiredId("tenant_id", identityRaw.tenant_id),
    subject_id: requiredId("subject_id", identityRaw.subject_id),
    session_id: requiredId("session_id", identityRaw.session_id),
    authority_turn_id: requiredId("authority_turn_id", identityRaw.authority_turn_id),
    subscription_mount_id: requiredId("subscription_mount_id", identityRaw.subscription_mount_id),
    runner_profile_id: runnerProfile(identityRaw.runner_profile_id),
  };
  if (typeof body.bearer_token !== "string" || !TOKEN.test(body.bearer_token)) {
    throw new Error("standard_services_exchange_bearer_invalid");
  }
  if (typeof body.channel_secret !== "string" || !TOKEN.test(body.channel_secret)) {
    throw new Error("standard_services_exchange_channel_invalid");
  }
  if (typeof body.expires_at !== "string" || canonicalExpiryMillis(body.expires_at) === null) {
    throw new Error("standard_services_exchange_expiry_invalid");
  }
  return {
    bearer_token: body.bearer_token,
    channel_secret: body.channel_secret,
    expires_at: body.expires_at,
    identity,
  };
}

export interface LeafStandardServicesResolverOptions {
  appOrigin: string;
  brokerEndpoint: string;
  dispatchSecret: string;
  environment: "local" | "staging" | "production";
  approvalStore: TenantBrokerApprovalStore;
  fetchImpl?: FetchLike;
  timeoutMs?: number;
  now?: () => number;
}

/** Leaf consumer adapter. It exchanges only app-owned turn authority for a broker facade. */
export class LeafStandardServicesResolver implements StandardServicesResolver {
  private readonly appOrigin: URL;
  private readonly brokerEndpoint: URL;
  private readonly dispatchSecret: string;
  private readonly fetchImpl: FetchLike;
  private readonly timeoutMs: number;
  private readonly now: () => number;

  constructor(private readonly options: LeafStandardServicesResolverOptions) {
    this.appOrigin = parseAppOrigin(options.appOrigin, options.environment);
    this.brokerEndpoint = parseBrokerEndpoint(options.brokerEndpoint, options.environment);
    this.dispatchSecret = options.dispatchSecret.trim();
    if (this.dispatchSecret.length < 16) throw new Error("LEAF_APP_DISPATCH_SECRET is invalid");
    this.fetchImpl = options.fetchImpl ?? fetch;
    this.timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.now = options.now ?? Date.now;
  }

  async resolve(
    context: TrustedStandardServicesContext,
    runnerProfileId: RunnerCapabilityProfileId,
  ): Promise<StandardServicesSessionAttachment> {
    if (runnerProfileId !== "author" && runnerProfileId !== "spine") {
      throw new Error("standard_services_runner_profile_denied");
    }
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    let response: Response;
    try {
      response = await this.fetchImpl(new URL("/internal/mcp/gateway/attachment", this.appOrigin), {
        method: "POST",
        redirect: "error",
        signal: controller.signal,
        headers: {
          "content-type": "application/json",
          "x-dispatch-secret": this.dispatchSecret,
          "x-tenant-id": context.tenant_id,
        },
        body: JSON.stringify({
          session_id: context.session_id,
          authority_session_id: context.authority_session_id,
          authority_turn_id: context.authority_turn_id,
          subscription_mount_id: context.subscription_mount_id,
          runner_profile_id: runnerProfileId,
        }),
      });
    } catch (error) {
      throw new Error(`standard_services_exchange_unavailable:${error instanceof Error ? error.name : "error"}`);
    } finally {
      clearTimeout(timer);
    }
    if (response.status !== 200) throw new Error(`standard_services_exchange_rejected:${response.status}`);
    const attachment = parseAttachment(await boundedJson(response));
    const expiresAt = canonicalExpiryMillis(attachment.expires_at);
    if (expiresAt === null) throw new Error("standard_services_exchange_expiry_invalid");
    if (expiresAt <= this.now()) throw new Error("standard_services_attachment_expired");
    const expected: Omit<StandardServiceIdentity, "subject_id"> = {
      tenant_id: context.tenant_id,
      session_id: context.session_id,
      authority_turn_id: context.authority_turn_id ?? "",
      subscription_mount_id: context.subscription_mount_id,
      runner_profile_id: runnerProfileId,
    };
    for (const [key, expectedValue] of Object.entries(expected)) {
      if (attachment.identity[key as keyof StandardServiceIdentity] !== expectedValue) {
        throw new Error(`standard_services_attachment_identity_mismatch:${key}`);
      }
    }
    const provider = new TenantBrokerStandardServiceProvider({
      endpoint: this.brokerEndpoint.toString(),
      approvalStore: this.options.approvalStore,
      authorization: async (identity) => {
        for (const key of [
          "tenant_id",
          "subject_id",
          "session_id",
          "authority_turn_id",
          "subscription_mount_id",
          "runner_profile_id",
        ] as const) {
          if (identity[key] !== attachment.identity[key]) {
            throw new Error("standard_services_authorization_identity_mismatch");
          }
        }
        const authorizationExpiry = canonicalExpiryMillis(attachment.expires_at);
        if (authorizationExpiry === null || authorizationExpiry <= this.now()) {
          throw new Error("standard_services_attachment_expired");
        }
        return {
          bearer_token: attachment.bearer_token,
          channel_secret: attachment.channel_secret,
          expires_at: attachment.expires_at,
        };
      },
      now: this.now,
    });
    return {
      identity: attachment.identity,
      provider,
      environment: this.options.environment,
      credential_expires_at: attachment.expires_at,
    };
  }
}

export function standardServicesResolverFromEnv(
  env: NodeJS.ProcessEnv = process.env,
  fetchImpl?: FetchLike,
  approvalStore?: TenantBrokerApprovalStore,
): LeafStandardServicesResolver | undefined {
  const appOrigin = (env.LEAF_APP_URL ?? "").trim();
  const brokerEndpoint = (env.LEAF_TENANT_MCP_BROKER_URL ?? "").trim();
  const dispatchSecret = (env.LEAF_APP_DISPATCH_SECRET ?? "").trim();
  const runtime = (env.LEAF_RUNTIME_ENV ?? "").trim().toLowerCase();
  // Intent is the SERVICE-SPECIFIC variable, exactly as serve.ts keys the
  // approval store: LEAF_TENANT_MCP_BROKER_URL set means standard services
  // are intended (and then EVERYTHING must be present — partial config stays
  // a hard error below). LEAF_APP_URL + LEAF_APP_DISPATCH_SECRET alone are
  // NOT intent: scripts/start-leaf.py has always set that pair for the
  // converse back-edge, and reading it as intent broke every local managed
  // proof ("standard services require ..." with no broker to point at —
  // the tenant MCP broker exists only in deployed environments, see
  // deploy/required-config.{app,harness}.json). Staging/production keep the
  // unconditional hard-require regardless of which variables are set.
  if (!brokerEndpoint) {
    if (env.LEAF_STANDARD_SERVICES_ENV !== undefined) {
      const environment = standardServicesEnvironmentFromEnv(env);
      if (environment === "staging" || environment === "production") {
        throw new Error("standard services are required in staging and production");
      }
      return undefined;
    }
    if (runtime) {
      // Non-empty LEAF_RUNTIME_ENV must parse cleanly even with no broker
      // configured — a garbage value (a typo'd "prod") must fail closed,
      // not silently read as "not staging/production" and fall through.
      const environment = parseStandardServicesEnvironment(env.LEAF_RUNTIME_ENV);
      if (environment === "staging" || environment === "production") {
        throw new Error("standard services are required in staging and production");
      }
      return undefined;
    }
    return undefined;
  }
  if (!appOrigin || !dispatchSecret) throw new Error("standard services require LEAF_APP_URL, LEAF_TENANT_MCP_BROKER_URL, and LEAF_APP_DISPATCH_SECRET");
  if (!approvalStore) throw new Error("standard services require a durable tenant broker approval store");
  return new LeafStandardServicesResolver({
    appOrigin,
    brokerEndpoint,
    dispatchSecret,
    environment: standardServicesEnvironmentFromEnv(env),
    approvalStore,
    ...(fetchImpl ? { fetchImpl } : {}),
  });
}

export interface HumanApprovalHostInput {
  approval_id: string;
  argument_digest: string;
  identity: StandardServiceIdentity;
  human_bearer: string;
  attachment: TenantBrokerAuthorization;
}

export interface HumanApprovalReceipt {
  status: "completed" | "uncertain";
  receipt_id?: string;
  artifact_ids?: string[];
}

interface HumanApprovalProvider {
  replayConfirm(identity: StandardServiceIdentity, binding: TenantBrokerPendingApprovalBinding): Promise<TenantBrokerCompletionReceipt>;
  recordHumanAuthenticatedApproval(
    identity: StandardServiceIdentity,
    approvalId: string,
    argumentDigest: string,
  ): Promise<void>;
  confirm(identity: StandardServiceIdentity, approvalId: string): Promise<{
    content: string;
    artifact_ids?: string[];
  }>;
}

function safeHumanApprovalReceipt(
  approvalId: string,
  argumentDigest: string,
  result: { content: string; artifact_ids?: string[] },
): HumanApprovalReceipt {
  const artifactIds = result.artifact_ids?.map(requiredStandardServiceArtifactId);
  if (artifactIds && artifactIds.length > MAX_STANDARD_SERVICE_ARTIFACT_IDS) {
    throw new Error("standard_services_human_approval_artifacts_invalid");
  }
  return {
    status: "completed",
    receipt_id: createHash("sha256")
      .update(`${approvalId}\0${argumentDigest}\0${result.content}`)
      .digest("hex"),
    ...(artifactIds?.length ? { artifact_ids: artifactIds } : {}),
  };
}

/** Human-only host adapter. It is never attached to an SDK MCP server. */
export class LeafStandardServicesHumanApprovalHost {
  private readonly endpoint: URL;
  private readonly fetchImpl: FetchLike;
  private readonly now: () => number;

  constructor(private readonly options: {
    brokerEndpoint: string;
    environment: "local" | "staging" | "production";
    approvalStore: LeafTenantBrokerApprovalStore;
    fetchImpl?: FetchLike;
    now?: () => number;
    /** Local-test seam. Deployed environments always construct the reviewed provider. */
    providerFactory?: (options: ConstructorParameters<typeof TenantBrokerStandardServiceProvider>[0]) => HumanApprovalProvider;
  }) {
    this.endpoint = parseBrokerEndpoint(options.brokerEndpoint, options.environment);
    this.fetchImpl = options.fetchImpl ?? fetch;
    this.now = options.now ?? Date.now;
    if (options.providerFactory && options.environment !== "local") {
      throw new Error("standard_services_human_approval_provider_override_forbidden");
    }
  }

  async review(input: {
    approval_id: string;
    argument_digest: string;
    tenant_id: string;
    subject_id: string;
  }): Promise<{
    status: "pending" | "approved" | "completed" | "uncertain";
    identity: StandardServiceIdentity;
    integration?: { service_id: string; tool_id: string; expires_at: number };
    receipt_id?: string;
    artifact_ids?: string[];
  } | null> {
    const reviewed = await this.options.approvalStore.review({
      approval_id: input.approval_id,
      argument_digest: input.argument_digest,
      tenant_id: input.tenant_id,
      subject_id: input.subject_id,
      now_ms: this.now(),
    });
    if (!reviewed) return null;
    const identity = structuredClone(reviewed.binding.identity);
    if (reviewed.state === "completed") {
      return { ...safeHumanApprovalReceipt(input.approval_id, input.argument_digest, reviewed.receipt), identity };
    }
    if (reviewed.state === "executing" || reviewed.state === "uncertain") {
      return { status: "uncertain", identity };
    }
    const { call, expires_at } = reviewed.binding;
    if (call.service_id.startsWith("int-")) {
      if (!validApprovalDigest(reviewed.binding)) return null;
      return { status: reviewed.state, identity, integration: {
        service_id: call.service_id, tool_id: call.tool_id, expires_at: Date.parse(expires_at) / 1000,
      } };
    }
    return { status: reviewed.state, identity };
  }

  async execute(input: HumanApprovalHostInput): Promise<HumanApprovalReceipt> {
    const approvalId = requiredId("approval_id", input.approval_id);
    if (!/^[A-Za-z0-9_-]{8,256}$/.test(approvalId) || !/^[a-f0-9]{64}$/.test(input.argument_digest)) {
      throw new Error("standard_services_human_approval_invalid");
    }
    const identity: StandardServiceIdentity = {
      tenant_id: requiredId("tenant_id", input.identity.tenant_id),
      subject_id: requiredId("subject_id", input.identity.subject_id),
      session_id: requiredId("session_id", input.identity.session_id),
      authority_turn_id: requiredId("authority_turn_id", input.identity.authority_turn_id),
      subscription_mount_id: requiredId("subscription_mount_id", input.identity.subscription_mount_id),
      runner_profile_id: runnerProfile(input.identity.runner_profile_id),
    };
    const reviewed = await this.options.approvalStore.review({
      approval_id: approvalId,
      argument_digest: input.argument_digest,
      tenant_id: identity.tenant_id,
      subject_id: identity.subject_id,
      now_ms: this.now(),
    });
    if (!reviewed || (reviewed.binding.call.service_id.startsWith("int-") && !validApprovalDigest(reviewed.binding))) {
      throw new Error("standard_services_human_approval_binding_invalid");
    }
    for (const key of [
      "tenant_id", "subject_id", "session_id", "authority_turn_id",
      "subscription_mount_id", "runner_profile_id",
    ] as const) {
      if (reviewed.binding.identity[key] !== identity[key]) {
        throw new Error("standard_services_human_approval_binding_invalid");
      }
    }
    if (reviewed.state === "completed") {
      return safeHumanApprovalReceipt(approvalId, input.argument_digest, reviewed.receipt);
    }
    if (reviewed.state === "executing") {
      return { status: "uncertain" };
    }
    const credentialExpiry = canonicalExpiryMillis(input.attachment.expires_at);
    const credentialsValid = typeof input.human_bearer === "string" && TOKEN.test(input.human_bearer)
      && typeof input.attachment.bearer_token === "string" && TOKEN.test(input.attachment.bearer_token)
      && typeof input.attachment.channel_secret === "string" && TOKEN.test(input.attachment.channel_secret)
      && credentialExpiry !== null
      && credentialExpiry > this.now();
    if (!credentialsValid) {
      if (reviewed.state === "uncertain") return { status: "uncertain" };
      throw new Error("standard_services_human_approval_credential_invalid");
    }
    const providerOptions: ConstructorParameters<typeof TenantBrokerStandardServiceProvider>[0] = {
      endpoint: this.endpoint.toString(),
      approvalStore: this.options.approvalStore,
      authorization: async (requested) => {
        for (const key of [
          "tenant_id", "subject_id", "session_id", "authority_turn_id",
          "subscription_mount_id", "runner_profile_id",
        ] as const) {
          if (requested[key] !== identity[key]) {
            throw new Error("standard_services_human_approval_identity_mismatch");
          }
        }
        return structuredClone(input.attachment);
      },
      now: this.now,
    };
    const provider = this.options.providerFactory
      ? this.options.providerFactory(providerOptions)
      : new TenantBrokerStandardServiceProvider(providerOptions);
    if (reviewed.state === "uncertain") {
      try {
        const replayed = await provider.replayConfirm(identity, structuredClone(reviewed.binding));
        const receipt = safeHumanApprovalReceipt(approvalId, input.argument_digest, replayed);
        const reconciled = await this.options.approvalStore.reconcile({
          approval_id: approvalId,
          identity,
          argument_digest: input.argument_digest,
          receipt: replayed,
        });
        if (reconciled) return receipt;
        const latest = await this.options.approvalStore.review({
          approval_id: approvalId,
          argument_digest: input.argument_digest,
          tenant_id: identity.tenant_id,
          subject_id: identity.subject_id,
          now_ms: this.now(),
        });
        if (latest?.state === "completed") {
          return safeHumanApprovalReceipt(approvalId, input.argument_digest, latest.receipt);
        }
      } catch {
        return { status: "uncertain" };
      }
      return { status: "uncertain" };
    }
    if (reviewed.state === "pending") {
      const approvalUrl = new URL(
        `/mcp/approvals/${encodeURIComponent(approvalId)}`,
        this.endpoint.origin,
      );
      const response = await this.fetchImpl(approvalUrl, {
        signal: AbortSignal.timeout(15_000),
        method: "POST",
        redirect: "error",
        headers: {
          authorization: `Bearer ${input.human_bearer}`,
          "content-type": "application/json",
        },
        body: JSON.stringify({ argument_digest: input.argument_digest }),
      });
      if (response.status !== 200) throw new Error("standard_services_human_approval_rejected");
      const approved = await boundedJson(response);
      if (
        !approved
        || typeof approved !== "object"
        || Array.isArray(approved)
        || Object.keys(approved).length !== 1
        || (approved as Record<string, unknown>).status !== "approved"
      ) {
        throw new Error("standard_services_human_approval_response_invalid");
      }
      await provider.recordHumanAuthenticatedApproval(identity, approvalId, input.argument_digest);
    }
    try {
      return safeHumanApprovalReceipt(approvalId, input.argument_digest, await provider.confirm(identity, approvalId));
    } catch (error) {
      const latest = await this.options.approvalStore.review({
        approval_id: approvalId,
        argument_digest: input.argument_digest,
        tenant_id: identity.tenant_id,
        subject_id: identity.subject_id,
        now_ms: this.now(),
      });
      if (latest?.state === "completed") {
        return safeHumanApprovalReceipt(approvalId, input.argument_digest, latest.receipt);
      }
      if (latest?.state === "executing" || latest?.state === "uncertain") {
        return { status: "uncertain" };
      }
      throw error;
    }
  }
}

const noAuthorStandardServices = new AsyncLocalStorage<boolean>();

export function withoutAuthorStandardServices<T>(action: () => Promise<T>): Promise<T> {
  return noAuthorStandardServices.run(true, action);
}

export function withAuthorStandardServicesAuthority<T>(
  authority: Omit<AuthorAuthority, "subscription_mount_id">,
  action: () => Promise<T>,
): Promise<T> {
  for (const [name, value] of Object.entries(authority)) requiredId(name, value);
  return authorAuthority.run({ ...authority }, action);
}

export class StandardServicesOAuthGrantProvider implements OAuthGrantProvider {
  constructor(private readonly inner: OAuthGrantProvider) {}

  getGrant(tenantId: string) {
    return this.inner.getGrant(tenantId);
  }

  async acquireGrant(tenantId: string): Promise<GrantLease> {
    if (!this.inner.acquireGrant) throw new Error("grant routing is not configured");
    const lease = await this.inner.acquireGrant(tenantId);
    const current = authorAuthority.getStore();
    if (current) {
      if (current.tenant_id !== tenantId) throw new Error("standard_services_authority_tenant_mismatch");
      current.subscription_mount_id = requiredId("subscription_mount_id", lease.account_id);
    }
    return lease;
  }

  settleGrant(tenantId: string, leaseId: string, outcome: GrantSettlement): Promise<void> {
    return this.inner.settleGrant?.(tenantId, leaseId, outcome) ?? Promise.resolve();
  }
}

export class AuthorStandardServicesRunner implements AgentRunner {
  constructor(
    private readonly inner: AgentRunner,
    private readonly enabled: boolean,
  ) {}

  run(input: AgentRunInput): Promise<AgentRunResult> {
    if (!this.enabled) return this.inner.run(input);
    if (noAuthorStandardServices.getStore() === true) return this.inner.run(input);
    const current = authorAuthority.getStore();
    if (current && tenantModelGrants.get(current) === input.grant && input.grant) {
      return this.inner.run({ ...input, standardServicesContext: undefined });
    }
    if (!current?.subscription_mount_id) {
      throw new Error("standard_services_author_authority_missing");
    }
    return this.inner.run({
      ...input,
      standardServicesContext: {
        tenant_id: current.tenant_id,
        session_id: current.session_id,
        subscription_mount_id: current.subscription_mount_id,
        authority_session_id: current.authority_session_id,
        authority_turn_id: current.authority_turn_id,
      },
    });
  }
}
