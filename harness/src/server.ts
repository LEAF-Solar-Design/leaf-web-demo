import {privatePreviewAsset} from "./projectBuild/privatePreviewAsset.js";
import { isDraining } from "./shutdown.js";
import type {PrivatePreviewReader} from "./projectBuild/privatePreviewAsset.js";
import type {PrivateBuildLifecycle} from "./projectBuild/privateBuildLifecycle.js";
import type {DurablePrivateNextViews} from "./projectBuild/durablePrivateNextViews.js";
/**
 * Harness HTTP server - a thin shell over AuthorLoop. Ports are INJECTED, so the
 * hermetic tests wire fakes and the operator-gated `startReal()` wires the real
 * impls. See harness/contract/HARNESS-CONTRACT.md for the full API.
 *
 * Routes:
 *   GET  /health          -> { ok: true }
 *   GET  /ready           -> 200 { ok: true, ready: true, service, stores } when every required
 *                            store (grant store; session store when constructed) is usable,
 *                            else 503 { ok: false, ready: false, service, stores }. Kinds,
 *                            states and required flags only (storeReadiness.ts). Unwired -> 404.
 *   POST /author          -> author route (build | one-off). Body {description, mode?}.
 *                            build:   200 { tool, code, preview, telemetry? } (CONTRACT section 4)
 *                            one-off: 200 { tool, code, preview, run, telemetry? }
 *                            `telemetry` (A1) is ADDITIVE + OPTIONAL — a provenance chip source:
 *                            { turns?, input_tokens?, output_tokens?, total_cost_usd?, models?[] }.
 *                            It is present ONLY when the runner metered the build (the real Agent
 *                            SDK runner); absent-safe, so a non-metering runner keeps the frozen
 *                            {tool, code, preview} shape. Forwarded verbatim from AuthorLoop.
 *   POST /run-registered  -> run route (design-time-ONLY invariant). Body
 *                            {tool, params?, dwg?, aps_live?}. 200 section-3 envelope.
 *                            NEVER constructs the Agent SDK / touches AgentRunner.
 *   POST /turn             -> converse-turn route (sessions wire, leaf-backend-gaps.md
 *                            §2.1; ports/converse.ts, FROZEN). Body = ConverseTurnInput.
 *                            200 application/x-ndjson, one HarnessTurnEvent per line,
 *                            always terminated by turn_complete or error. A grant error
 *                            resolved on/before the first event -> non-stream 401
 *                            {grant_required:true,...} (never a half-open stream). No
 *                            converseRunner wired -> 501. Bad body -> 400.
 *
 * Tenant id comes from the X-Tenant-Id header stub (default "demo-tenant"),
 * matching the backbone. Concern 1 (Auth0 platform identity) is resolved upstream
 * and is NOT this harness's job; Concern 2 (Claude grant) is the OAuthGrantProvider.
 *
 * CALLER AUTH (F5): the HTTP surface is NOT public. When the gate is enabled
 * (LEAF_HARNESS_AUTH truthy in the live serve path), EVERY route except GET /health
 * and GET /ready requires a shared secret on the `X-Harness-Secret` header, constant-time compared
 * against LEAF_HARNESS_SECRET; a wrong/absent secret is 401. The gate is DEFAULT-OFF
 * so the hermetic/local path (and `npm test`) is unchanged. On a reachable harness the
 * ONLY legitimate caller is the app (server/routers/author.py, server/routers/tenant.py),
 * which forwards the secret from the same env; the per-request tenant identity therefore
 * comes from the AUTHENTICATED app, never from an anonymous request body. The secret is
 * env-only: never logged, never echoed, never mingled with any grant token.
 */

import { createHash, timingSafeEqual } from "node:crypto";
import { localRelayBroker, LocalRelayError, MAX_LINE, MAX_STREAM } from "./localRelay/localRelayBroker.js";
import { createServer as createHttpServer } from "node:http";
import type { IncomingMessage, Server, ServerResponse } from "node:http";
import { AuthorLoop, AuthorLoopError, authorCostOf, authorSpendUnknown } from "./agent/authorLoop.js";
import { PortfolioProposalError, PortfolioProposalService, type PortfolioProposalRequest } from "./agent/portfolioProposal.js";
import { CAMPAIGN_SOURCE_BODY_LIMIT, dispatchCampaignSource, type CampaignSourceService } from "./agent/campaignSourceIntegration.js";
import { ProjectRepositoryEditCoordinator, ProjectRepositoryEditSettlementUnavailable } from "./agent/projectRepositoryEditCoordinator.js";
import { authorProjectSource, type ProjectSourceAuthorDependencies } from "./agent/projectSourceAuthoring.js";
import { SdkProjectVideoInspector } from "./agent/projectVideoInspection.js";
import { SdkRepoEditor } from "./vendor/mushy-author/ports/impl/repoEditRunner.js";
import { redactRequestError, redactTokens } from "./redact.js";
import { createFileStoreProbe, createReadinessCheck } from "./storeReadiness.js";
import type { StoreReadiness } from "./storeReadiness.js";
import { GrantPoolUnavailableError, GrantRequiredError } from "./ports/impl/oauthGrantProvider.js";
import { carriedFailureCategory } from "./vendor/mushy-author/agent/captureGuards.js";
import { ProviderError, withGatewayKey } from "./ports/impl/gatewayProvider.js";
import { createBranchRoute, BranchRouteError } from "./ports/impl/openaiBranchRunner.js";
import { LocalModelNotAvailableError, TenantProviderUnavailableError, type SubjectModelRouteAdmin } from "./ports/impl/tenantProviderStore.js";
import { LocalDeviceRouteError } from "./ports/impl/localDeviceRoute.js";
import { BranchTokenLimitError } from "./vendor/mushy-author/agent/branchTargetPrompt.js";
import { GitRefConflictError, StaleCatalogBaseError } from "./ports/impl/tenantChangeRepo.js";
import { ForgePublicationError } from "./vendor/mushy-author/ports/impl/forgeRemoteAuthority.js";
import { LAB_GENERATION_CAPABILITY, type LabDocumentPort } from "./vendor/mushy-author/ports/labDocumentPort.js";
import { handleLabCommit, LAB_COMMIT_MAX_BODY_BYTES } from "./lab/labCommit.js";
import { handleLabInspect, LAB_INSPECT_MAX_BODY_BYTES } from "./lab/labInspect.js";
import { handleLabPublish, LAB_PUBLISH_MAX_BODY_BYTES } from "./lab/labPublish.js";
import { handleLabGeneration, handleLabFence, LAB_GENERATION_MAX_BODY_BYTES, LAB_FENCE_MAX_BODY_BYTES } from "./lab/labGeneration.js";
import { handleLabOps, handleLabChanges, LAB_OPS_MAX_BODY_BYTES, LAB_CHANGES_MAX_BODY_BYTES } from "./lab/labHistory.js";
import { classifyRoute } from "./routing.js";
import {
  HOST_RUN_MAX_BODY_BYTES, HOST_RUN_MAX_SEED_BYTES, HOST_RUN_PATH, runArchicadHostRun, closeHostRunWorkers, type HostRunOptions,
} from "./hostRun/archicadHostRun.js";
import {
  DEFAULT_TENANT,
  PROJECT_REPOSITORY_INVERSE_PRODUCER_CONTRACT,
  PROJECT_REPOSITORY_SOURCE_WITNESS_CONTRACT,
  PROJECT_REPOSITORY_SOURCE_INITIALIZER_CONTRACT,
  PROJECT_REPOSITORY_SOURCE_BUNDLE_CONTRACT,
  ProjectRepositorySourceUnavailable,
} from "./ports/index.js";
import type { AgentGrant, ConverseRunner, ConverseTurnInput, HarnessPorts, HarnessTurnEvent,
  InstantDrawingContext, InstantSessionAssignment, ProjectRepositoryAuthority,
  ProjectRepositoryInversePreparationRequest, TenantRepoProvider,
  ProjectRepositorySourceVerificationRequest } from "./ports/index.js";
import { ALLOWED_MODELS, isAllowedModel } from "./ports/modelAllowlist.js";
import { BYOK_EFFORTS, BYOK_ONLY_MODELS, isByokEffort } from "./agent/byokEffort.js";
import { parseWireGrant, wireGrantToAgentGrant } from "./ports/wireGrant.js";
import { PlanToolName, TurnAnswers } from "./agent/buildPlan.js";
import { BadMessageError, ConfirmationInvalidError } from "./agent/converseLoop.js";
import { authoredExecutionEnabled } from "./runtimeSafety.js";
import {
  withAuthorStandardServicesAuthority,
  withoutAuthorStandardServices,
  type HumanApprovalHostInput,
  type LeafStandardServicesHumanApprovalHost,
} from "./ports/impl/leafStandardServicesResolver.js";
import {
  startOperatorWorkerJob,
  OperatorWorkerDispatchError,
  type OperatorWorkerDispatchRequest,
} from "./operatorWorker/operatorWorkerDispatch.js";
import type { OperatorWorkerManager } from "./operatorWorker/workerManager.js";
import {
  GlugMushyAuthorError,
  type GlugMushyAuthor,
} from "./glugMushyAuthor.js";

export { DEFAULT_TENANT };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function tenantOf(req: IncomingMessage): string {
  const h = req.headers["x-tenant-id"];
  const v = Array.isArray(h) ? h[0] : h;
  return v && v.trim() ? v.trim() : DEFAULT_TENANT;
}

/** Resolve the request tenant: body `tenant_id` wins, else the X-Tenant-Id header,
 *  else DEFAULT_TENANT. Lets the app forward the RESOLVED tenant per request.
 *
 *  SECURITY NOTE (F5): the body `tenant_id` is TRUSTED only because a reachable harness
 *  is gated by the shared secret (see harnessAuthDenial) — the sole caller that can reach
 *  this code is the AUTHENTICATED app, which forwards the tenant it already resolved from
 *  the platform JWT. This is NOT anonymous self-assertion of identity: without the secret
 *  the request never reaches tenant resolution. Do not expose this harness unauthenticated. */
function tenantForRequest(req: IncomingMessage, body: Record<string, unknown>): string {
  const t = body.tenant_id;
  if (typeof t === "string" && t.trim()) return t.trim();
  return tenantOf(req);
}

function authorityHeader(req: IncomingMessage, name: string): string | undefined {
  const raw = req.headers[name];
  const value = Array.isArray(raw) ? raw[0] : raw;
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

const CANONICAL_UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const SHA40 = /^[a-f0-9]{40}$/;
const MAX_STAGED_SOURCE_BYTES = 256 * 1024;

function projectSourceRequest(
  req: IncomingMessage,
  body: Record<string, unknown>,
): { authority: ProjectRepositoryAuthority; request: ProjectRepositorySourceVerificationRequest; digest: string } {
  const requireUuid = (name: string): string => {
    const value = body[name];
    if (typeof value !== "string" || !CANONICAL_UUID.test(value)) throw new Error("invalid project source request");
    return value;
  };
  const tenantId = requireUuid("tenant_id");
  const headerTenant = authorityHeader(req, "x-tenant-id");
  if (!headerTenant || headerTenant !== tenantId) throw new Error("invalid project source request");
  const authority: ProjectRepositoryAuthority = Object.freeze({
    tenantId,
    organizationId: requireUuid("organization_id"),
    projectId: requireUuid("project_id"),
    repoKey: requireUuid("repo_key"),
  });
  const relation = body.relation;
  const sha = (name: string): string => {
    const value = body[name];
    if (typeof value !== "string" || !SHA40.test(value)) throw new Error("invalid project source request");
    return value;
  };
  const expected = relation === "preview"
    ? ["base_commit", "base_tree", "candidate_commit", "candidate_tree", "organization_id", "project_id", "relation", "repo_key", "tenant_id"]
    : relation === "inverse"
      ? ["inverse_commit", "inverse_tree", "organization_id", "original_commit", "original_tree", "project_id", "relation", "repo_key", "target_commit", "target_tree", "tenant_id"]
      : [];
  const actual = Object.keys(body).sort();
  if (!expected.length || actual.length !== expected.length || actual.some((key, index) => key !== expected[index])) {
    throw new Error("invalid project source request");
  }
  let request: ProjectRepositorySourceVerificationRequest;
  let canonical: Record<string, string>;
  if (relation === "preview") {
    request = Object.freeze({ relation: "preview", baseCommit: sha("base_commit"), baseTree: sha("base_tree"), candidateCommit: sha("candidate_commit"), candidateTree: sha("candidate_tree") });
    canonical = { relation, tenant_id: authority.tenantId, organization_id: authority.organizationId, project_id: authority.projectId, repo_key: authority.repoKey, base_commit: request.baseCommit, base_tree: request.baseTree, candidate_commit: request.candidateCommit, candidate_tree: request.candidateTree };
  } else {
    request = Object.freeze({ relation: "inverse", originalCommit: sha("original_commit"), originalTree: sha("original_tree"), targetCommit: sha("target_commit"), targetTree: sha("target_tree"), inverseCommit: sha("inverse_commit"), inverseTree: sha("inverse_tree") });
    canonical = { relation: "inverse", tenant_id: authority.tenantId, organization_id: authority.organizationId, project_id: authority.projectId, repo_key: authority.repoKey, original_commit: request.originalCommit, original_tree: request.originalTree, target_commit: request.targetCommit, target_tree: request.targetTree, inverse_commit: request.inverseCommit, inverse_tree: request.inverseTree };
  }
  return {
    authority,
    request,
    digest: createHash("sha256").update(canonicalJson(canonical)).digest("hex"),
  };
}

function projectInversePreparationRequest(
  req: IncomingMessage,
  body: Record<string, unknown>,
): { authority: ProjectRepositoryAuthority; request: ProjectRepositoryInversePreparationRequest; digest: string } {
  const uuid = (name: string): string => {
    const value = body[name];
    if (typeof value !== "string" || !CANONICAL_UUID.test(value)) {
      throw new Error("invalid project inverse request");
    }
    return value;
  };
  const sha = (name: string): string => {
    const value = body[name];
    if (typeof value !== "string" || !SHA40.test(value)) {
      throw new Error("invalid project inverse request");
    }
    return value;
  };
  const expected = [
    "organization_id", "original_commit", "original_tree", "project_id", "repo_key",
    "source_batch_id", "target_commit", "target_tree", "tenant_id",
  ];
  const actual = Object.keys(body).sort();
  if (actual.length !== expected.length || actual.some((key, index) => key !== expected[index])) {
    throw new Error("invalid project inverse request");
  }
  const tenantId = uuid("tenant_id");
  if (authorityHeader(req, "x-tenant-id") !== tenantId) {
    throw new Error("invalid project inverse request");
  }
  const authority: ProjectRepositoryAuthority = Object.freeze({
    tenantId,
    organizationId: uuid("organization_id"),
    projectId: uuid("project_id"),
    repoKey: uuid("repo_key"),
  });
  const request: ProjectRepositoryInversePreparationRequest = Object.freeze({
    sourceBatchId: uuid("source_batch_id"),
    originalCommit: sha("original_commit"),
    originalTree: sha("original_tree"),
    targetCommit: sha("target_commit"),
    targetTree: sha("target_tree"),
  });
  const canonical = {
    tenant_id: authority.tenantId,
    organization_id: authority.organizationId,
    project_id: authority.projectId,
    repo_key: authority.repoKey,
    source_batch_id: request.sourceBatchId,
    original_commit: request.originalCommit,
    original_tree: request.originalTree,
    target_commit: request.targetCommit,
    target_tree: request.targetTree,
  };
  return {
    authority,
    request,
    digest: createHash("sha256").update(canonicalJson(canonical)).digest("hex"),
  };
}

/** Flat, lexicographically sorted JSON keeps the digest reproducible by the
 * later Python caller without relying on JavaScript object insertion order. */
function canonicalJson(value: Record<string, string>): string {
  return `{${Object.keys(value).sort().map((key) =>
    `${JSON.stringify(key)}:${JSON.stringify(value[key])}`).join(",")}}`;
}

/** True when the tenant's turns run on a per-tenant model route (e.g. the Mac mini). Such a tenant
 *  has no subscription mount, so authoring runs without standard services, like a per-turn key. */
async function tenantOnProviderRoute(ports: { modelRoute?: { get(t: string): Promise<{ choice: string }> } }, tenant: string): Promise<boolean> {
  try {
    return ports.modelRoute ? (await ports.modelRoute.get(tenant)).choice !== "claude" : false;
  } catch {
    return false;
  }
}

function authorAuthorityForRequest(
  req: IncomingMessage,
  tenantId: string,
): Omit<import("./ports/impl/leafStandardServicesResolver.js").AuthorAuthority, "subscription_mount_id"> | undefined {
  const authoritySessionId = authorityHeader(req, "x-authority-session-id");
  const authorityTurnId = authorityHeader(req, "x-authority-turn-id");
  const required = Boolean((process.env.LEAF_TENANT_MCP_BROKER_URL ?? "").trim());
  if (Boolean(authoritySessionId) !== Boolean(authorityTurnId) || (required && !authoritySessionId)) {
    throw new AuthorLoopError("active author authority headers are required", 409);
  }
  if (!authoritySessionId || !authorityTurnId) return undefined;
  return {
    tenant_id: tenantId,
    session_id: authoritySessionId,
    authority_session_id: authoritySessionId,
    authority_turn_id: authorityTurnId,
  };
}

// --------------------------------------------------------------------------- //
// F5 caller auth — shared-secret gate on the harness HTTP surface.
// --------------------------------------------------------------------------- //

/** Shared-secret gate config. DEFAULT-OFF (enabled=false) keeps the hermetic/local path
 *  and `npm test` unchanged; the live serve path turns it on via env (LEAF_HARNESS_AUTH). */
export interface HarnessAuthConfig {
  /** When false, every route is served as before (no secret required). */
  enabled: boolean;
  /** Expected shared secret (from LEAF_HARNESS_SECRET). Never logged, never echoed. */
  secret: string;
}

const AUTH_ENV_FLAG = "LEAF_HARNESS_AUTH";
const AUTH_ENV_SECRET = "LEAF_HARNESS_SECRET";

/** Env truthiness matching the app's flag pattern: "1"/"true"/"yes"/"on" (case-insensitive). */
function envFlagOn(v: string | undefined): boolean {
  const s = (v ?? "").trim().toLowerCase();
  return s === "1" || s === "true" || s === "yes" || s === "on";
}

/**
 * Resolve the auth gate from the environment (the live serve path uses this per request,
 * so setting LEAF_HARNESS_AUTH + LEAF_HARNESS_SECRET is all the wiring serve.ts needs).
 * LIVE FAIL-CLOSED: when the gate is ON but LEAF_HARNESS_SECRET is unset/empty, `secret`
 * is "" and harnessAuthDenial rejects EVERYTHING (an anonymous harness is never open).
 */
export function resolveHarnessAuth(env: NodeJS.ProcessEnv = process.env): HarnessAuthConfig {
  return { enabled: envFlagOn(env[AUTH_ENV_FLAG]), secret: (env[AUTH_ENV_SECRET] ?? "").trim() };
}

/**
 * Constant-time secret compare. Both sides are hashed to a fixed-length SHA-256 digest so
 * the comparison is length-independent (timingSafeEqual requires equal-length buffers) and
 * leaks neither the secret's length nor its bytes via timing.
 */
function secretsEqual(provided: string, expected: string): boolean {
  const a = createHash("sha256").update(provided, "utf8").digest();
  const b = createHash("sha256").update(expected, "utf8").digest();
  return timingSafeEqual(a, b);
}

/**
 * Auth decision for one request. Returns a 401 error body when the request MUST be
 * rejected, or null when it is authorized (or the gate is off). GET /health is exempt at
 * the call site. The secret is NEVER included in the returned body.
 */
function harnessAuthDenial(
  req: IncomingMessage,
  auth: HarnessAuthConfig,
): { error: { message: string; code: string } } | null {
  if (!auth.enabled) return null; // default-off: hermetic/local path unchanged
  // Fail-closed: an enabled gate with no configured secret authenticates NOTHING. This is
  // the guard that stops an empty provided secret from matching an empty expected secret.
  if (!auth.secret) {
    return { error: { message: "harness auth required", code: "harness_auth_required" } };
  }
  const h = req.headers["x-harness-secret"];
  const provided = Array.isArray(h) ? h[0] : h;
  if (typeof provided !== "string" || provided.length === 0 || !secretsEqual(provided, auth.secret)) {
    return { error: { message: "harness auth required", code: "harness_auth_required" } };
  }
  return null;
}

/**
 * Body ceilings. A size check that runs AFTER the body is buffered is not a
 * size check at all: the memory is already spent, and a chunked request
 * declares no length to check up front. So the ceiling is enforced per chunk.
 *
 * Two values because the routes are not alike.
 *
 * `/turn` is sized against what the APP can legitimately forward, which is more
 * than what the app accepts from the browser:
 *
 * comfortably above the app's own 1,500,000-byte inbound cap, with room for the
 * prior context, ids, credential grant and framing the app adds afterwards.
 *
 * The app MEASURES its encoded body against this same number
 * (turn_runner.MAX_FORWARD_BYTES) and trims prior context until it fits, so
 * this is an upper bound on what the app sends rather than a figure arrived at
 * by arithmetic. That matters because arithmetic over decoded text kept being
 * wrong in ways that only showed up on real input: prior context was
 * count-bounded rather than byte-bounded; `requests`' default encoder escapes
 * non-ASCII to \uXXXX and turned one emoji into 12 bytes; and even after
 * byte-bounding, JSON escapes `"` to two bytes and a control character to six,
 * so a budget over decoded text is not a budget over the wire. Change this
 * number and change MAX_FORWARD_BYTES with it.
 *
 * Every other route gets a generous default, because a customization publish
 * carries a staged receipt and a registered run carries arbitrary tool params:
 * bounding those to the IMAGE budget would refuse legitimate payloads that have
 * nothing to do with images.
 */
const MAX_TURN_BODY_BYTES = 2_000_000;
const MAX_BODY_BYTES = 8 * 1024 * 1024;
/** How long one peer may hold a socket while sending (node's default is 300s). */
const REQUEST_TIMEOUT_MS = 120_000;

function readJsonBody(
  req: IncomingMessage,
  maxBytes: number = MAX_BODY_BYTES,
  strictUtf8: boolean = false,
  uniqueFlatStringKeys: boolean = false,
  uniqueNestedKeys: boolean = false,
): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let seen = 0;
    let refused = false;
    const tooLarge = (): AuthorLoopError =>
      new AuthorLoopError("request body exceeds the harness cap", 413);

    // Over the cap: STOP BUFFERING, keep reading, and answer at `end`.
    //
    // Memory is what the ceiling defends, and discarding costs none of it. The
    // reason to keep reading at all is that WHEN the 413 is written decides
    // whether the client ever reads it: the response carries
    // `connection: close`, node half-closes as soon as it is written, and a
    // peer still uploading gets a broken pipe and reports a network failure
    // instead of the envelope. That reset is not cosmetic — the app maps a
    // dropped connection to BROKER_UNREACHABLE, so the caller is told the
    // harness is down when it actually answered "your payload is too big".
    //
    // Two smarter-looking versions of this were both worse. Destroying the
    // socket at a byte allowance reset every oversized DECLARED request on the
    // 8 MiB routes, because refusal there happens before the first byte and the
    // whole body counts against the allowance. Answering early and pausing
    // deadlocked: node will not finish a response whose request nobody is
    // reading, so the socket never closed at all.
    //
    // What bounds this is not a byte budget but `requestTimeout` on the server
    // (see `listen`), which is the honest control for "a peer is holding a
    // socket too long" and applies to every request, not just refused ones.
    const refuse = (): void => {
      if (refused) return;
      refused = true;
      chunks.length = 0;
    };

    const declared = Number(req.headers["content-length"]);
    if (Number.isFinite(declared) && declared > maxBytes) refuse();

    req.on("data", (c: Buffer) => {
      if (refused) return;                 // read and drop; nothing accumulates
      seen += c.length;
      // Measured as it arrives, not afterwards: a chunked body declares no
      // length, so buffering first and checking later defeats the point.
      if (seen > maxBytes) return refuse();
      chunks.push(c);
    });
    req.on("end", () => {
      // The body has finished arriving, so closing the connection now cannot
      // break the peer's write side — this is the point at which a 413 is
      // actually readable by the client that caused it.
      if (refused) return reject(tooLarge());
      const bytes = Buffer.concat(chunks);
      const decoded = bytes.toString("utf8");
      if (strictUtf8 && !Buffer.from(decoded, "utf8").equals(bytes)) {
        return reject(new AuthorLoopError("invalid UTF-8 body", 400));
      }
      const raw = decoded.trim();
      if (!raw) return resolve({});
      try {
        const body: unknown = JSON.parse(raw);
        if (uniqueFlatStringKeys && (!isRecord(body) || Object.values(body).some(value => typeof value !== "string"))) {
          throw new Error("expected a flat string object");
        }
        if (uniqueNestedKeys || uniqueFlatStringKeys) {
          // JSON.parse already checked syntax. Walk each token once, skipping
          // string values without decoding them (material can be many MiB).
          const stack: (Set<string> | null)[] = [];
          for (let i = 0; i < raw.length; i++) {
            const value = raw[i];
            if (value === "{") stack.push(new Set());
            else if (value === "[") stack.push(null);
            else if (value === "}" || value === "]") stack.pop();
            else if (value === '"') {
              const start = i++;
              while (i < raw.length && raw[i] !== '"') {
                if (raw[i] === "\\") i++;
                i++;
              }
              const end = i + 1;
              let next = end;
              while (raw[next] === " " || raw[next] === "\t" || raw[next] === "\r" || raw[next] === "\n") next++;
              if (raw[next] === ":") {
                const keys = stack[stack.length - 1];
                const key = JSON.parse(raw.slice(start, end)) as string;
                if (!keys || keys.has(key)) throw new Error("duplicate JSON key");
                keys.add(key);
              }
              i = next - 1;
            }
          }
        }
        resolve(body as Record<string, unknown>);
      } catch (e) {
        reject(new AuthorLoopError(`invalid JSON body: ${(e as Error).message}`, 400));
      }
    });
    req.on("error", reject);
  });
}

function requiredText(body: Record<string, unknown>, field: string): string {
  const value = body[field];
  if (typeof value !== "string" || !value.trim()) {
    throw new AuthorLoopError(`${field} is required`, 400);
  }
  return value.trim();
}

function send(res: ServerResponse, status: number, body: unknown): void {
  const payload = JSON.stringify(body);
  const headers: Record<string, string> = { "content-type": "application/json" };
  // 413 always closes. The request that caused it was read but never used, and
  // a refused request is not a good candidate for connection reuse. readJsonBody
  // reads it through to `end` precisely so that closing here cannot break a peer
  // that is still writing.
  if (status === 413) headers.connection = "close";
  res.writeHead(status, headers);
  res.end(payload);
}

// Keep line endings (including empty SSE separators) and decode only complete
// lines, so a split UTF-8 sequence cannot change the relayed bytes.
async function* relayLines(req: IncomingMessage): AsyncGenerator<string> {
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  let total = 0;
  let size = 0;
  let parts: Buffer[] = [];
  for await (const block of req.iterator({ destroyOnReturn: false })) {
    const bytes: Buffer = block;
    total += bytes.length;
    if (total > MAX_STREAM) throw new LocalRelayError("too_large");
    let start = 0;
    while (start < bytes.length) {
      const newline = bytes.indexOf(10, start);
      const end = newline < 0 ? bytes.length : newline + 1;
      size += end - start;
      if (size > MAX_LINE) throw new LocalRelayError("too_large");
      parts.push(bytes.subarray(start, end));
      if (newline >= 0) {
        yield decoder.decode(Buffer.concat(parts, size));
        size = 0;
        parts = [];
      }
      start = end;
    }
  }
  if (size) yield decoder.decode(Buffer.concat(parts, size));
}

export type PublishErrorCode =
  "publish_conflict" | "publish_not_accepted" | "publish_refused" | "publish_outcome_unknown"
  | "publish_stale_base";

/**
 * Closed mapping of a /author/publish failure to the status the app keys its
 * state machine on. 409 means this publish lost for good (the app ends the change
 * terminally), 403 means the remote refused the credential, 503 means the outcome
 * is unknown and stays recoverable. The body is a fixed code only: a conflict
 * message names refs and SHAs the app never needs. Null leaves the error to the
 * shared catch-all, so every existing mapping is unchanged. publish_stale_base is
 * a create that cannot be replayed onto the moved catalog (name or path conflict).
 */
export function publishErrorResponse(
  err: unknown,
): { status: 409 | 403 | 503; body: { error: PublishErrorCode } } | null {
  if (err instanceof StaleCatalogBaseError) {
    return { status: 409, body: { error: "publish_stale_base" } };
  }
  if (err instanceof GitRefConflictError) {
    return { status: 409, body: { error: "publish_conflict" } };
  }
  if (err instanceof ForgePublicationError) {
    if (err.state === "not-published") return { status: 409, body: { error: "publish_not_accepted" } };
    if (err.state === "refused") return { status: 403, body: { error: "publish_refused" } };
    if (err.state === "unknown") return { status: 503, body: { error: "publish_outcome_unknown" } };
  }
  return null;
}

// --------------------------------------------------------------------------- //
// POST /turn - converse-turn route (sessions wire, leaf-backend-gaps.md §2.1).
// --------------------------------------------------------------------------- //

type ConverseTurnValidation = {
  ok: true;
  input: ConverseTurnInput;
  instantAssignment?: InstantSessionAssignment;
  instantDrawingContext?: InstantDrawingContext;
} | { ok: false; message: string };

const IMAGE_MEDIA_TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
const MAX_IMAGES_PER_MESSAGE = 3;
const MAX_IMAGE_BYTES = 1024 * 1024;
const MAX_IMAGES_BYTES = 1024 * 1024;

/**
 * Signatures matched in FULL, and matched the same way the app matches them
 * (server/routers/sessions.py `_image_magic_matches`). Two independent checks
 * are the point — the harness does not trust that the app validated — but if
 * they disagree the app accepts a request the harness then rejects, which the
 * user experiences as an unexplained failure after a successful upload.
 */
function imageMagicMatches(mediaType: string, bytes: Buffer): boolean {
  if (mediaType === "image/png") {
    return bytes.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]));
  }
  if (mediaType === "image/jpeg") {
    // SOI plus the first marker, and that is the whole signature. JPEG has no
    // fixed tail — real encoders emit bytes after EOI and decoders read them
    // fine — so requiring EOI last turns away genuine photos.
    return bytes.subarray(0, 3).equals(Buffer.from([0xff, 0xd8, 0xff]));
  }
  if (mediaType === "image/gif") {
    const header = bytes.subarray(0, 6).toString("ascii");
    return header === "GIF87a" || header === "GIF89a";
  }
  if (bytes.length < 12) return false;
  return bytes.subarray(0, 4).toString("ascii") === "RIFF"
    && bytes.subarray(8, 12).toString("ascii") === "WEBP"
    && bytes.readUInt32LE(4) === bytes.length - 8;
}

function validateImages(value: unknown): { ok: true; images: NonNullable<ConverseTurnInput["images"]> } | { ok: false; message: string } {
  if (!Array.isArray(value)) return { ok: false, message: "images must be an array" };
  if (value.length > MAX_IMAGES_PER_MESSAGE) return { ok: false, message: `at most ${MAX_IMAGES_PER_MESSAGE} images are allowed per message` };
  let total = 0;
  const images: NonNullable<ConverseTurnInput["images"]> = [];
  for (const [offset, raw] of value.entries()) {
    const index = offset + 1;
    if (!isRecord(raw) || !IMAGE_MEDIA_TYPES.has(raw.media_type as string)) {
      return { ok: false, message: `image ${index} media_type must be png, jpeg, webp, or gif` };
    }
    if (typeof raw.data !== "string" || !raw.data) return { ok: false, message: `image ${index} data must be non-empty base64` };
    if (!/^[A-Za-z0-9+/]*={0,2}$/.test(raw.data) || raw.data.length % 4 !== 0) {
      return { ok: false, message: `image ${index} data must be valid base64` };
    }
    const bytes = Buffer.from(raw.data, "base64");
    if (!bytes.length) return { ok: false, message: `image ${index} data must be non-empty base64` };
    if (bytes.length > MAX_IMAGE_BYTES) return { ok: false, message: "each image must be at most 1MB decoded" };
    total += bytes.length;
    if (total > MAX_IMAGES_BYTES) return { ok: false, message: "images must total at most 1MB decoded" };
    const media_type = raw.media_type as string;
    if (!imageMagicMatches(media_type, bytes)) return { ok: false, message: `image ${index} media_type does not match its bytes` };
    images.push({ media_type, data: raw.data });
  }
  return { ok: true, images };
}

/**
 * Minimal validation of ConverseTurnInput: the four required id fields, and
 * one of a text/image message, a confirmation, or a structured answer card.
 * Deliberately does not validate deeper into `confirm.proposal` — that is the
 * runner's job. `messages`
 * defaults to [] when absent/malformed (the turn engine always sends it, but a
 * missing array here should not be a reason to reject the whole request).
 */
const MAX_CONTEXT_PACKET_CHARS = 16_384;
const MAX_CONTEXT_PACKET_DEPTH = 32;

/**
 * P4-S2c: the optional per-call spend fields on POST /author and /author/stage.
 * budget_usd is a finite number > 0 and only studio authoring can enforce it (the
 * branch/archicad runners do not meter USD, so a budget there fails closed with 422).
 * credential_grant follows the /turn contract. The grant is never logged.
 */
export function parseAuthorSpendFields(body: Record<string, unknown>, parseOptions?: { allowCadTargetBudget?: boolean }):
  | { ok: true; options: { budgetUsd?: number; credentialGrant?: AgentGrant } }
  | { ok: false; status: 400 | 422; message: string } {
  const options: { budgetUsd?: number; credentialGrant?: AgentGrant } = {};
  if (body.budget_usd !== undefined) {
    const budget = body.budget_usd;
    if (typeof budget !== "number" || !Number.isFinite(budget) || budget <= 0) {
      return { ok: false, status: 400, message: "budget_usd must be a finite number > 0" };
    }
    if (!parseOptions?.allowCadTargetBudget && body.target !== undefined && body.target !== "studio") {
      return { ok: false, status: 422, message: "budget_usd is only supported for studio authoring" };
    }
    options.budgetUsd = budget;
  }
  if (body.credential_grant !== undefined) {
    const grant = parseWireGrant(body.credential_grant);
    if (!grant) {
      return {
        ok: false,
        status: 400,
        message: "credential_grant must be {kind:'api_key',api_key} or {kind:'oauth',oauth_token}",
      };
    }
    options.credentialGrant = wireGrantToAgentGrant(grant);
  }
  return { ok: true, options };
}

export function validateConverseTurnInput(body: Record<string, unknown>): ConverseTurnValidation {
  const tenant_id = typeof body.tenant_id === "string" ? body.tenant_id.trim() : "";
  const session_id = typeof body.session_id === "string" ? body.session_id.trim() : "";
  const turn_id = typeof body.turn_id === "string" ? body.turn_id.trim() : "";
  const drawing_id = typeof body.drawing_id === "string" ? body.drawing_id.trim() : "";
  if (!tenant_id) return { ok: false, message: "tenant_id is required" };
  if (!session_id) return { ok: false, message: "session_id is required" };
  if (!turn_id) return { ok: false, message: "turn_id is required" };
  if (!drawing_id) return { ok: false, message: "drawing_id is required" };

  const hasText = typeof body.text === "string" && body.text.length > 0;
  const rawConfirm = body.confirm;
  const hasConfirm = typeof rawConfirm === "object" && rawConfirm !== null;
  let images: NonNullable<ConverseTurnInput["images"]> | undefined;
  if (body.images !== undefined) {
    const validated = validateImages(body.images);
    if (!validated.ok) return validated;
    images = validated.images;
  }
  // A turn is a user message (text and/or images) OR a confirmation, never both
  // and never neither — the same rule ConverseLoop enforces. Both halves have to
  // be checked HERE, at the boundary, because the adapter acquires a grant and
  // writes the confirmation mirror before the loop ever sees the body: leaving
  // `text + confirm` to the loop turned a boundary 400 into a post-side-effect
  // 500. Refusing images-with-confirm but not text-with-confirm was the gap.
  const hasAnswers = body.answers !== undefined;
  if (hasAnswers && (body.text !== undefined || body.images !== undefined || body.confirm !== undefined)) {
    return { ok: false, message: "answers must be the only input on a turn" };
  }
  if (!hasText && !hasConfirm && !images?.length && !hasAnswers) {
    return { ok: false, message: "one of text, images, confirm, or answers is required" };
  }
  if (hasConfirm && (hasText || images?.length)) {
    return { ok: false, message: "a turn carries either text/images or confirm, not both" };
  }

  const messages = Array.isArray(body.messages)
    ? (body.messages as ConverseTurnInput["messages"])
    : [];

  const input: ConverseTurnInput = { tenant_id, session_id, turn_id, drawing_id, messages };
  if (hasAnswers) {
    const parsed = TurnAnswers.safeParse(body.answers);
    if (!parsed.success) return { ok: false, message: "invalid answers" };
    input.answers = parsed.data;
  }
  if (body.context_packet !== undefined) {
    if (!isRecord(body.context_packet)) {
      return { ok: false, message: "context_packet must be an object of at most 16384 serialized chars" };
    }
    try {
      if (JSON.stringify(body.context_packet).length > MAX_CONTEXT_PACKET_CHARS) {
        return { ok: false, message: "context_packet must be an object of at most 16384 serialized chars" };
      }
    } catch {
      return { ok: false, message: "context_packet must be an object of at most 16384 serialized chars" };
    }
    const pending: Array<{ value: unknown; depth: number }> = [{ value: body.context_packet, depth: 1 }];
    while (pending.length) {
      const { value, depth } = pending.pop()!;
      if (value === null || typeof value !== "object") continue;
      if (depth > MAX_CONTEXT_PACKET_DEPTH) {
        return { ok: false, message: "context_packet must be an object of at most 16384 serialized chars" };
      }
      for (const child of Object.values(value)) pending.push({ value: child, depth: depth + 1 });
    }
    input.context_packet = body.context_packet;
  }
  if (hasText) input.text = body.text as string;
  if (images?.length) input.images = images;
  if (hasConfirm) input.confirm = rawConfirm as ConverseTurnInput["confirm"];

  // Per-session "mount your LLM" fields — OPTIONAL and additive. Validated here
  // as defense in depth (the app already validates); an unknown model or a
  // malformed credential grant is a 400, never a silent pass-through to sdk.query.
  if (body.model !== undefined) {
    if (!isAllowedModel(body.model)) {
      return { ok: false, message: `model must be one of: ${ALLOWED_MODELS.join(", ")}` };
    }
    input.model = body.model;
  }
  if (body.credential_grant !== undefined) {
    const grant = parseWireGrant(body.credential_grant);
    if (!grant) {
      return {
        ok: false,
        message:
          "credential_grant must be {kind:'api_key',api_key} or {kind:'oauth',oauth_token}",
      };
    }
    input.credential_grant = grant;
  }
  // BYOK model and effort ride only with an api_key grant (the org's own key): a turn on Leaf's
  // credential can neither pick the BYOK-only model nor set an effort level.
  const ownKey = input.credential_grant?.kind === "api_key";
  if (!ownKey && typeof body.model === "string" && BYOK_ONLY_MODELS.includes(body.model)) {
    return { ok: false, message: "model requires an api_key credential_grant" };
  }
  if (body.effort !== undefined) {
    if (!isByokEffort(body.effort)) {
      return { ok: false, message: `effort must be one of: ${BYOK_EFFORTS.join(", ")}` };
    }
    if (!ownKey) return { ok: false, message: "effort requires an api_key credential_grant" };
    (input as ConverseTurnInput & { effort?: string }).effort = body.effort;
  }
  // OPTIONAL per-turn USD budget (P4-S2), same body path as credential_grant. The app
  // clamps it to LEAF_TURN_BUDGET_MAX_USD; here it is only shape-checked. Absent keeps
  // the turn byte-identical to before.
  if (body.budget_usd !== undefined) {
    if (typeof body.budget_usd !== "number" || !Number.isFinite(body.budget_usd) || body.budget_usd <= 0) {
      return { ok: false, message: "budget_usd must be a finite number greater than 0" };
    }
    (input as ConverseTurnInput & { budget_usd?: number }).budget_usd = body.budget_usd;
  }
  // The server's one local/hosted billing decision (LocalLink S5). The adapter refuses a turn
  // whose resolved route contradicts it (route_mismatch); absent keeps the turn unmarked.
  const routeKind = body.route_kind;
  if (routeKind !== undefined) {
    if (routeKind !== "local_device" && routeKind !== "hosted") {
      return { ok: false, message: "converse_turn_route_kind_invalid" };
    }
    (input as ConverseTurnInput & { route_kind?: string }).route_kind = routeKind;
  }
  return { ok: true, input };
}

/** The plan-first sidecar (x-leaf-approval-policy). Unlike the instant
 * assignment — DATA that must be trusted, hence its authentication throw —
 * this header can only NARROW: present and equal to "plan_first", the runner
 * empties its per-turn auto-approval; absent, malformed or anything else is
 * today's behavior. Ignoring rather than throwing keeps auth-off local demos
 * working, and an attacker who can set harness headers gains nothing (absence
 * is already the widest state). */
export function planFirstOption(req: IncomingMessage): { planFirst?: boolean } {
  return req.headers["x-leaf-approval-policy"] === "plan_first"
    ? { planFirst: true }
    : {};
}

function projectExecutionOption(req: IncomingMessage, authenticated: boolean): { projectExecution?: "canonical-read" } {
  const name = "x-leaf-project-execution";
  const value = req.headers[name];
  const count = req.rawHeaders.filter((header, index) => index % 2 === 0 && header.toLowerCase() === name).length;
  if (value === undefined && count === 0) return {};
  if (!authenticated || count !== 1 || value !== "canonical-read") {
    throw new AuthorLoopError("project execution marker is invalid", 400);
  }
  return { projectExecution: "canonical-read" };
}

function instantTurnOptions(req: IncomingMessage, authenticated: boolean): Pick<Extract<ConverseTurnValidation, { ok: true }>, "instantAssignment" | "instantDrawingContext"> {
  const encoded = req.headers["x-leaf-instant-assignment"];
  if (typeof encoded !== "string" || !encoded) return {};
  if (!authenticated) throw new AuthorLoopError("instant assignment requires harness caller authentication", 400);
  if (encoded.length > 16_384) throw new AuthorLoopError("instant assignment header is too large", 400);
  let value: unknown;
  try {
    value = JSON.parse(Buffer.from(encoded, "base64url").toString("utf8"));
  } catch {
    throw new AuthorLoopError("instant assignment header is malformed", 400);
  }
  if (!isRecord(value) || !isRecord(value.drawing_context)) {
    throw new AuthorLoopError("instant assignment header is invalid", 400);
  }
  const instantAssignment = value as unknown as InstantSessionAssignment;
  return { instantAssignment, instantDrawingContext: instantAssignment.drawing_context };
}

/**
 * Drive one converse turn to completion, streaming `application/x-ndjson`.
 *
 * Ordering is the load-bearing part: the FIRST event is pulled BEFORE
 * `res.writeHead` is called. If the runner rejects synchronously or on that
 * first yield — e.g. `GrantRequiredError` (missing per-tenant Claude grant) —
 * the rejection propagates out of this function (it is NOT caught here) so the
 * caller's outer try/catch renders the same non-stream 401 `{grant_required:true}`
 * shape /author uses (server.ts:258-263). The caller therefore never observes a
 * half-open 200 stream for a turn that never started.
 *
 * Once streaming has begun, a mid-stream throw from the runner is caught here
 * (headers are already committed) and rendered as an in-band `error` event
 * followed by a `turn_complete{stop_reason:'error'}` event, matching the FROZEN
 * invariant that every stream ends with one of those two event types.
 *
 * A client disconnect (`res` 'close' - the response socket, see below) does TWO
 * things, in order: (1) fires the AbortSignal handed to `runTurn` — because
 * `iterator.return()` alone merely QUEUES behind a pending `next()` per the
 * async-generator spec, so a hung/expensive first SDK call would keep running
 * until it settled on its own; the signal preempts that pull by aborting the
 * runner's underlying work (the SDK's AbortController) immediately — and then
 * (2) calls `iterator.return()` so the generator unwinds through `finally` and
 * no further chunks are written.
 */
async function streamTurn(
  _req: IncomingMessage,
  res: ServerResponse,
  runner: ConverseRunner,
  input: ConverseTurnInput,
  instant?: Pick<Extract<ConverseTurnValidation, { ok: true }>, "instantAssignment" | "instantDrawingContext"> & { planFirst?: boolean; projectExecution?: "canonical-read"; subject?: string },
): Promise<void> {
  const turnAbort = new AbortController();
  const iterator = runner.runTurn(input, { signal: turnAbort.signal, ...instant })[Symbol.asyncIterator]();

  let closed = false;
  const onClose = (): void => {
    closed = true;
    turnAbort.abort();
    const ret = iterator.return?.(undefined);
    if (ret && typeof (ret as Promise<unknown>).catch === "function") {
      void (ret as Promise<unknown>).catch(() => {});
    }
  };
  // Installed on the RESPONSE socket, and BEFORE the first pull. `req` has already been
  // fully drained by readJsonBody() by the time we get here, so a 'close' listener on it
  // can miss an early disconnect; and a disconnect that happens WHILE we are still
  // awaiting the runner's FIRST event (e.g. mid an LLM call, before any response bytes
  // have gone out) must be observed the moment it fires - EventEmitter drops events
  // emitted before a listener is attached, so registering this after that first pull (as
  // before) silently misses exactly that case.
  res.on("close", onClose);
  // A write/writeHead issued after the peer has already closed the connection must not
  // surface as an unhandled 'error' event (process crash) - onClose above already stops
  // both writing and pulling; this just keeps the EventEmitter contract safe either way.
  res.on("error", () => {});

  // Pull the first event BEFORE writing the response head (see doc comment above).
  let step: IteratorResult<HarnessTurnEvent>;
  try {
    step = await iterator.next();
  } catch (err) {
    res.off("close", onClose);
    if (closed) {
      // Our own disconnect-triggered abort surfaced as a rejection (e.g. the SDK's
      // AbortError). The peer is gone — there is no response left to shape.
      res.end();
      return;
    }
    // Genuine pre-stream failure (GrantRequiredError etc.): propagate so the caller
    // renders the non-stream 401/error shape, exactly as before.
    throw err;
  }

  res.writeHead(200, { "content-type": "application/x-ndjson" });

  try {
    while (!step.done) {
      if (closed) break;
      const ev = step.value as HarnessTurnEvent;
      res.write(`${JSON.stringify(ev)}\n`);
      step = await iterator.next();
    }
  } catch (err) {
    if (!closed) {
      const message = err instanceof Error ? err.message : String(err);
      res.write(`${JSON.stringify({ type: "error", data: { message } })}\n`);
      res.write(`${JSON.stringify({ type: "turn_complete", data: { stop_reason: "error" } })}\n`);
    }
  } finally {
    res.off("close", onClose);
    res.end();
  }
}

export interface Harness {
  handler: (req: IncomingMessage, res: ServerResponse) => Promise<void>;
  listen(port?: number, host?: string): Server;
  loop: AuthorLoop;
}

/**
 * Create the harness. `opts.auth` explicitly pins the F5 caller-auth gate (used by tests
 * to stay hermetic); when omitted the gate resolves per-request from the environment via
 * resolveHarnessAuth() — so the live serve path needs no code change, only the env vars.
 */
export function createHarness(ports: HarnessPorts, opts?: {
  libraryGrantsDir?: string;
  auth?: HarnessAuthConfig;
  projectRepositoryEdits?: CampaignSourceService;
  projectSourceAuthoring?: ProjectSourceAuthorDependencies;
  projectStaticPreviews?: PrivatePreviewReader;
  projectStaticBuilds?: Pick<PrivateBuildLifecycle,"submit"|"observe">;
  projectStaticViews?: Pick<DurablePrivateNextViews,"observe"|"asset">;
  portfolioProposals?: Pick<PortfolioProposalService, "propose">;
  standardServicesApproval?: {
    dispatchSecret: string;
    host: LeafStandardServicesHumanApprovalHost;
  };
  /** Lane D (O2/O3): the isolated operator worker. Absent -> the dispatch route
   * ships dark (501). The manager itself still fails closed on a non-isolating
   * substrate, so wiring this grants no broad-execution capability by itself. */
  operatorWorker?: { manager: OperatorWorkerManager };
  /** Glug maintenance runs in this grant-owning sidecar. Git publication and
   * provider credentials remain in the calling control plane. */
  glugMushyAuthor?: GlugMushyAuthor;
  /** absent -> POST /lab/commit ships dark (501) */
  labDocuments?: LabDocumentPort;
  /** GET /ready: the harness's own session and grant store readiness, built from
   * the stores the composition root already constructed (createReadinessCheck
   * coalesces and caches). Absent -> /ready answers 404, which the app's harness
   * dependency reads as "older harness" and falls back to /health. */
  readiness?: () => Promise<StoreReadiness>;
  /** POST /internal/host-run spawn overrides (tests). The binary defaults to
   * LEAF_ARCHICAD_COMPILE_BIN; unset -> 503 host_emulator_unavailable. */
  hostRun?: Omit<HostRunOptions, "signal">;
}): Harness {
  const loop = new AuthorLoop(ports);
  const explicitAuth = opts?.auth ?? null;

  const handler = async (req: IncomingMessage, res: ServerResponse): Promise<void> => {
    const authorTurns: Array<{ input_tokens: number; output_tokens: number }> = [];
    const usageFields = () => {
      if (!authorTurns.length) return {};
      const gateway = authorTurns.some(row => "provider" in row && row.provider === "gateway");
      return gateway ? { provider_author_turns: authorTurns } : { openai_author_turns: authorTurns };
    };
    const requestUrl = new URL(req.url ?? "/", "http://leaf-harness.internal");
    const path = requestUrl.pathname;
    const method = req.method ?? "GET";
    if (path.startsWith("/lab/")) {
      res.setHeader("x-leaf-lab-capability", LAB_GENERATION_CAPABILITY);
      res.setHeader("cache-control", "no-store");
    }
    try {
      if (method === "GET" && path === "/health") {
        return send(res, 200, { ok: true, service: "leaf-tenant-author-harness" });
      }

      if (method === "GET" && path === "/ready") {
        const readiness = opts?.readiness;
        if (!readiness) {
          return send(res, 404, { error: { code: "not_found", message: "route not found" } });
        }
        // Kinds, states and required flags only: never a path, URL, tenant or error text.
        let stores: StoreReadiness["stores"] | undefined;
        let ready = false;
        try {
          const result = await readiness();
          stores = result.stores;
          ready = result.ready === true;
        } catch {
          ready = false;
        }
        res.setHeader("cache-control", "no-store");
        return send(res, ready ? 200 : 503, {
          ok: ready,
          ready,
          service: "leaf-tenant-author-harness",
          ...(stores ? { stores } : {}),
        });
      }

      if (method === "POST" && path.startsWith("/internal/standard-services/approvals/")) {
        const configured = opts?.standardServicesApproval;
        const provided = authorityHeader(req, "x-dispatch-secret") ?? "";
        if (
          !configured?.dispatchSecret
          || !provided
          || !secretsEqual(provided, configured.dispatchSecret)
        ) {
          return send(res, 401, { error: { code: "approval_host_unauthorized", message: "approval host authority is required" } });
        }
        res.setHeader("cache-control", "no-store");
        res.setHeader("pragma", "no-cache");
        const body = await readJsonBody(req, 64 * 1024);
        if (path === "/internal/standard-services/approvals/review") {
          try {
            const reviewed = await configured.host.review({
              approval_id: requiredText(body, "approval_id"),
              argument_digest: requiredText(body, "argument_digest"),
              tenant_id: requiredText(body, "tenant_id"),
              subject_id: requiredText(body, "subject_id"),
            });
            if (!reviewed) {
              return send(res, 404, { error: { code: "approval_unavailable", message: "approval is unavailable" } });
            }
            const identity = {
              tenant_id: reviewed.identity.tenant_id,
              subject_id: reviewed.identity.subject_id,
              session_id: reviewed.identity.session_id,
              authority_turn_id: reviewed.identity.authority_turn_id,
              subscription_mount_id: reviewed.identity.subscription_mount_id,
              runner_profile_id: reviewed.identity.runner_profile_id,
            };
            if (reviewed.status === "completed") {
              if (typeof reviewed.receipt_id !== "string" || !/^[a-f0-9]{64}$/.test(reviewed.receipt_id)) {
                throw new Error("invalid approval receipt");
              }
              return send(res, 200, {
                status: "completed",
                identity,
                receipt_id: reviewed.receipt_id,
                ...(reviewed.artifact_ids?.length ? { artifact_ids: [...reviewed.artifact_ids] } : {}),
              });
            }
            return send(res, 200, { status: reviewed.status, identity,
              ...(reviewed.integration ? { integration: reviewed.integration } : {}) });
          } catch {
            return send(res, 409, { error: { code: "approval_unavailable", message: "approval is unavailable" } });
          }
        }
        if (path === "/internal/standard-services/approvals/execute") {
          try {
            const receipt = await configured.host.execute(body as unknown as HumanApprovalHostInput);
            if (receipt.status === "uncertain") return send(res, 200, { status: "uncertain" });
            if (typeof receipt.receipt_id !== "string" || !/^[a-f0-9]{64}$/.test(receipt.receipt_id)) {
              throw new Error("invalid approval receipt");
            }
            return send(res, 200, {
              status: "completed",
              receipt_id: receipt.receipt_id,
              ...(receipt.artifact_ids?.length ? { artifact_ids: [...receipt.artifact_ids] } : {}),
            });
          } catch {
            return send(res, 409, { error: { code: "approval_unavailable", message: "approval is unavailable" } });
          }
        }
        return send(res, 404, { error: { code: "not_found", message: "route not found" } });
      }

      const auth = explicitAuth ?? resolveHarnessAuth();
      if (method === "POST" && path === "/internal/studio-library") {
        res.setHeader("cache-control", "private, no-store");
        const denial = harnessAuthDenial(req, { ...auth, enabled: true });
        if (denial) return send(res, 401, denial);
        const tenant = authorityHeader(req, "x-tenant-id");
        if (!opts?.libraryGrantsDir) return send(res, 503, { error: "unavailable" });
        try {
          const { administerLibrary } = await import("./ports/impl/libraryAdmin.js");
          const { z } = await import("zod");
          const body = z.strictObject({
            command: z.enum(["review", "publish", "status", "withdraw"]),
            expected: z.string().regex(/^[a-f0-9]{64}$/).optional(),
            draft: z.record(z.string(), z.unknown()).optional(),
          }).parse(await readJsonBody(req, 2 * 1024 * 1024, true, false, true));
          const owner = z.string().uuid().parse(tenant);
          const needsPack = body.command === "review" || body.command === "publish";
          if (needsPack !== !!body.draft || (body.draft &&
              (body.draft.tenant_id !== owner || body.draft.organization_id !== owner)))
            return send(res, 400, { error: "invalid_scope" });
          const result = await administerLibrary(opts.libraryGrantsDir, owner, body.command, body.expected, body.draft);
          return send(res, 200, result);
        } catch {
          return send(res, 409, { error: "library_request_refused" });
        }
      }
      if (method === "POST" && path === "/internal/portfolio/proposals") {
        res.setHeader("cache-control", "private, no-store");
        const requiredAuth = harnessAuthDenial(req, { ...auth, enabled: true });
        if (requiredAuth) return send(res, 401, requiredAuth);
        const tenant = authorityHeader(req, "x-tenant-id");
        if (!tenant?.trim()) return send(res, 400, { error: { code: "invalid_request" } });
        const service = opts?.portfolioProposals;
        if (!service) return send(res, 503, { error: { code: "unavailable" } });
        const abort = new AbortController();
        const onAbort = (): void => { abort.abort(); };
        const onClose = (): void => { if (!res.writableEnded) abort.abort(); };
        req.on("aborted", onAbort);
        res.on("close", onClose);
        try {
          let body: unknown;
          try {
            body = await readJsonBody(req, 256 * 1024, true, false, true);
          } catch {
            if (!res.destroyed) return send(res, abort.signal.aborted ? 499 : 400,
              { error: { code: abort.signal.aborted ? "aborted" : "invalid_request" } });
            return;
          }
          if (!isRecord(body) || body.tenant_id !== tenant) {
            return send(res, 400, { error: { code: "invalid_request" } });
          }
          if (req.aborted || res.destroyed) abort.abort();
          const result = await service.propose(body as unknown as PortfolioProposalRequest, abort.signal);
          if (!res.destroyed) return send(res, 200, result);
        } catch (error) {
          if (res.destroyed) return;
          if (error instanceof PortfolioProposalError) {
            const code = error.code === "grant_unavailable" || error.code === "sdk_failure" || error.code === "settlement_failure"
              ? "unavailable" : error.code;
            const status = { invalid_request: 400, invalid_output: 502, unavailable: 503, rate_limit: 429, timeout: 504, aborted: 499 }[code];
            return send(res, status, { error: { code } });
          }
          return send(res, 500, { error: { code: "internal_error" } });
        } finally {
          req.off("aborted", onAbort);
          res.off("close", onClose);
        }
        return;
      }

      if (path === HOST_RUN_PATH) {
        // leaf.host-run/v1: run an authored package in the host emulator. Secret always required.
        res.setHeader("cache-control", "private, no-store");
        res.setHeader("x-content-type-options", "nosniff");
        const requiredAuth = harnessAuthDenial(req, { ...auth, enabled: true });
        if (requiredAuth) return send(res, 401, requiredAuth);
        if (method !== "POST") return send(res, 405, { error: { code: "invalid_request" } });
        let body: Record<string, unknown>;
        try {
          if (requestUrl.search) throw new Error();
          body = await readJsonBody(req, HOST_RUN_MAX_BODY_BYTES, true, false, true);
        } catch (error) {
          if (res.destroyed) return;
          return send(res, error instanceof AuthorLoopError && error.status === 413 ? 413 : 400,
            { error: { code: "invalid_request" } });
        }
        const abort = new AbortController();
        const onClose = (): void => { if (!res.writableEnded) abort.abort(); };
        res.on("close", onClose);
        try {
          const outcome = await runArchicadHostRun(body, { ...opts?.hostRun, signal: abort.signal });
          if (res.destroyed) return;
          if (outcome.status === 200) {
            res.writeHead(200, { "content-type": "application/json" });
            res.end(outcome.body);
            return;
          }
          return send(res, outcome.status, { error: { code: outcome.code } });
        } finally {
          res.off("close", onClose);
        }
      }

      if (path === "/internal/author/staged-source") {
        res.setHeader("cache-control", "private, no-store");
        res.setHeader("x-content-type-options", "nosniff");
        const requiredAuth = harnessAuthDenial(req, { ...auth, enabled: true });
        if (requiredAuth) return send(res, 401, requiredAuth);
        if (method !== "POST") return send(res, 405, { error: { code: "invalid_request" } });
        let tenantId: string;
        let changeSetId: string;
        let stagedCommit: string;
        let slug: string;
        try {
          if (requestUrl.search) throw new Error();
          const body = await readJsonBody(req, 1024, true, true);
          if (!isRecord(body) || Object.keys(body).sort().join(",") !==
              "changeSetId,slug,stagedCommit,tenant_id" ||
              typeof body.tenant_id !== "string" || !/^[a-z0-9][a-z0-9_-]{0,62}$/.test(body.tenant_id) ||
              req.headers["x-tenant-id"] !== body.tenant_id ||
              typeof body.changeSetId !== "string" || body.changeSetId.length !== 36 || !CANONICAL_UUID.test(body.changeSetId) ||
              typeof body.stagedCommit !== "string" || body.stagedCommit.length !== 40 || !SHA40.test(body.stagedCommit) ||
              typeof body.slug !== "string" || body.slug !== body.slug.trim() ||
              !/^[a-z0-9][a-z0-9-]{0,63}$/.test(body.slug)) throw new Error();
          tenantId = body.tenant_id;
          changeSetId = body.changeSetId;
          stagedCommit = body.stagedCommit;
          slug = body.slug;
        } catch (error) {
          return send(res, error instanceof AuthorLoopError && error.status === 413 ? 413 : 400,
            { error: { code: "invalid_request" } });
        }
        const provider = ports.tenantRepo;
        if (typeof provider.readStagedToolSource !== "function") {
          return send(res, 503, { error: { code: "stage_source_unavailable" } });
        }
        try {
          const source = await provider.readStagedToolSource(tenantId, { changeSetId, stagedCommit, slug });
          if (!source || !(source.bytes instanceof Uint8Array) || source.bytes.length > MAX_STAGED_SOURCE_BYTES ||
              source.commit !== stagedCommit || typeof source.blob !== "string" || source.blob.length !== 40 || !SHA40.test(source.blob) ||
              typeof source.sha256 !== "string" || source.sha256.length !== 64 || !/^[a-f0-9]{64}$/.test(source.sha256) ||
              createHash("sha256").update(source.bytes).digest("hex") !== source.sha256 ||
              createHash("sha1").update(`blob ${source.bytes.length}\0`).update(source.bytes).digest("hex") !== source.blob) {
            throw new Error();
          }
          res.writeHead(200, {
            "Content-Type": "application/octet-stream", "Content-Length": source.bytes.length,
            "X-Leaf-Source-Commit": source.commit, "X-Leaf-Source-Blob": source.blob,
            "X-Leaf-Source-Sha256": source.sha256, "X-Leaf-Tool-Slug": slug,
          });
          res.end(source.bytes);
          return;
        } catch {
          return send(res, 503, { error: { code: "stage_source_unavailable" } });
        }
      }

      // F5 caller-auth gate: every non-health route requires the shared secret when the
      // gate is enabled. Rejected BEFORE any body read, tenant resolution, or store touch,
      // so an unauthed caller can neither author, run, nor read/overwrite/delete a grant.
      const relay = path.startsWith("/internal/local-llm/relay/");
      const denial = harnessAuthDenial(req, relay ? { ...auth, enabled: true } : auth);
      if (denial) return send(res, 401, denial);

      if (relay && method === "POST") {
        res.setHeader("cache-control", "no-store");
        try {
          if (path === "/internal/local-llm/relay/claim") {
            const controller = new AbortController();
            // IncomingMessage also closes on normal body completion. After
            // that point the response tracks disconnects during the poll.
            req.once("close", () => { if (!req.complete) controller.abort(); });
            res.once("close", () => controller.abort());
            const { tenantId, subject, deviceId, waitMs } = await readJsonBody(req, 16 * 1024, true);
            if (typeof tenantId !== "string" || typeof subject !== "string" || typeof deviceId !== "string" ||
                typeof waitMs !== "number" || !Number.isFinite(waitMs)) throw new LocalRelayError("refused");
            const claim = await localRelayBroker.claim({ tenantId, subject, deviceId }, { waitMs, signal: controller.signal });
            if (claim) return send(res, 200, claim);
          } else {
            const match = /^\/internal\/local-llm\/relay\/requests\/([^/]+)\/response$/.exec(path);
            const token = req.headers["x-relay-lease"];
            const tenantId = requestUrl.searchParams.get("tenantId");
            const subject = requestUrl.searchParams.get("subject");
            const deviceId = requestUrl.searchParams.get("deviceId");
            if (!match || !tenantId || !subject || !deviceId || typeof token !== "string") throw new LocalRelayError("refused");
            await localRelayBroker.respond({ tenantId, subject, deviceId }, match[1], token, relayLines(req));
          }
          res.writeHead(204).end();
        } catch {
          res.writeHead(409, { connection: "close" }).end();
        }
        return;
      }

      const labRoutes: Record<string, { operation: string; cap: number; handle: typeof handleLabGeneration | typeof handleLabFence | typeof handleLabOps | typeof handleLabChanges }> = {
        "/lab/generation": { operation: "generation", cap: LAB_GENERATION_MAX_BODY_BYTES, handle: handleLabGeneration },
        "/lab/fence": { operation: "fence", cap: LAB_FENCE_MAX_BODY_BYTES, handle: handleLabFence },
        "/lab/ops": { operation: "ops", cap: LAB_OPS_MAX_BODY_BYTES, handle: handleLabOps },
        "/lab/changes": { operation: "changes", cap: LAB_CHANGES_MAX_BODY_BYTES, handle: handleLabChanges },
      };
      const labRoute = Object.hasOwn(labRoutes, path) ? labRoutes[path] : undefined;
      if (method === "POST" && labRoute) {
        const { operation, cap, handle } = labRoute;
        if (!opts?.labDocuments) {
          return send(res, 501, { error: { code: `lab_${operation}_unavailable`, message: `Lab ${operation} is unavailable` } });
        }
        let body: unknown;
        try {
          body = await readJsonBody(req, cap, true, false, true);
        } catch (error) {
          if (error instanceof AuthorLoopError && error.status === 413) {
            return send(res, 413, { error: { code: "lab_body_too_large" } });
          }
          return send(res, 422, { error: { code: `lab_${operation}_invalid`, pointer: "", message: "Invalid JSON body" } });
        }
        const result = await handle(opts.labDocuments, authorityHeader(req, "x-tenant-id"), body);
        return send(res, result.status, result.body);
      }

      if (method === "POST" && path === "/lab/inspect") {
        res.setHeader("cache-control", "no-store");
        if (!opts?.labDocuments) {
          return send(res, 501, {
            error: { code: "lab_inspect_unavailable", message: "Lab inspect is unavailable" },
          });
        }
        let body: unknown;
        try {
          body = await readJsonBody(req, LAB_INSPECT_MAX_BODY_BYTES, true, false, true);
        } catch (error) {
          if (error instanceof AuthorLoopError && error.status === 413) {
            return send(res, 413, { error: { code: "lab_body_too_large" } });
          }
          return send(res, 422, { error: { code: "lab_inspect_invalid", pointer: "", message: "Invalid JSON body" } });
        }
        const result = await handleLabInspect(opts.labDocuments, authorityHeader(req, "x-tenant-id"), body);
        return send(res, result.status, result.body);
      }

      if (method === "POST" && path === "/lab/publish") {
        res.setHeader("cache-control", "no-store");
        if (!opts?.labDocuments) {
          return send(res, 501, {
            error: { code: "lab_publish_unavailable", message: "Lab publish is unavailable" },
          });
        }
        let body: unknown;
        try {
          body = await readJsonBody(req, LAB_PUBLISH_MAX_BODY_BYTES, true, false, true);
        } catch (error) {
          if (error instanceof AuthorLoopError && error.status === 413) {
            return send(res, 413, { error: { code: "lab_body_too_large" } });
          }
          return send(res, 422, { error: { code: "lab_publish_invalid", pointer: "", message: "Invalid JSON body" } });
        }
        const result = await handleLabPublish(opts.labDocuments, authorityHeader(req, "x-tenant-id"), body);
        return send(res, result.status, result.body);
      }

      if (method === "POST" && path === "/lab/commit") {
        res.setHeader("cache-control", "no-store");
        if (!opts?.labDocuments) {
          return send(res, 501, {
            error: { code: "lab_commit_unavailable", message: "Lab commit is unavailable" },
          });
        }
        let body: unknown;
        try {
          body = await readJsonBody(req, LAB_COMMIT_MAX_BODY_BYTES, true, false, true);
        } catch (error) {
          if (error instanceof AuthorLoopError && error.status === 413) {
            return send(res, 413, { error: { code: "lab_body_too_large" } });
          }
          return send(res, 422, { error: { code: "lab_commit_invalid", pointer: "", message: "Invalid JSON body" } });
        }
        const result = await handleLabCommit(opts.labDocuments, authorityHeader(req, "x-tenant-id"), body);
        return send(res, result.status, result.body);
      }

      if (method === "POST" && path === "/internal/glug/mushy/author") {
        if (!opts?.glugMushyAuthor) {
          return send(res, 501, {
            error: { code: "glug_mushy_author_unavailable", message: "Glug Mushy author is unavailable" },
          });
        }
        res.setHeader("cache-control", "no-store");
        res.setHeader("pragma", "no-cache");
        const sourceCommit = authorityHeader(req, "x-glug-mushy-source-commit") ?? "";
        const timeoutValue = authorityHeader(req, "x-glug-mushy-author-timeout-seconds") ?? "";
        const authorTimeoutSeconds = Number(timeoutValue);
        if (!SHA40.test(sourceCommit) || !Number.isSafeInteger(authorTimeoutSeconds)) {
          return send(res, 422, {
            error: { code: "glug_mushy_request_invalid", message: "Glug Mushy author request is invalid" },
          });
        }
        try {
          const authorBody = await readJsonBody(req, 24 * 1024);
          if (!isRecord(authorBody)) {
            return send(res, 422, {
              error: { code: "glug_mushy_request_invalid", message: "Glug Mushy author request is invalid" },
            });
          }
          const result = await opts.glugMushyAuthor.run(
            authorBody,
            sourceCommit,
            authorTimeoutSeconds,
          );
          return send(res, 200, result);
        } catch (error) {
          if (error instanceof GlugMushyAuthorError) {
            return send(res, error.status, {
              error: { code: error.code, message: "Glug Mushy author refused the request" },
            });
          }
          throw error;
        }
      }


      // Operator worker dispatch (contract/OPERATOR.md Lane D, O2/O3 wiring): the
      // app's capability-only handler forwards a BOUNDED job over this same
      // secret-gated hop; the job runs ONLY in the isolated disposable worker.
      // Ships dark: 501 until a manager (with a real isolating substrate) is wired.
      if (method === "POST" && path === "/operator/worker/dispatch") {
        if (!opts?.operatorWorker) {
          return send(res, 501, {
            error: { message: "operator worker not configured", code: "not_implemented" },
          });
        }
        const body = await readJsonBody(req);
        const request: OperatorWorkerDispatchRequest = {
          commands: Array.isArray(body.commands)
            ? (body.commands as unknown[]).filter((c): c is string => typeof c === "string")
            : [],
          repo: typeof body.repo === "string" ? body.repo : undefined,
          idempotencyKey: typeof body.idempotencyKey === "string" ? body.idempotencyKey : "",
          principalSubject: typeof body.principalSubject === "string" ? body.principalSubject : "",
          tenantId: typeof body.tenantId === "string" ? body.tenantId : "",
          roleRevision: typeof body.roleRevision === "number" ? body.roleRevision : Number.NaN,
          sessionId: typeof body.sessionId === "string" ? body.sessionId : "",
          timeoutMs: typeof body.timeoutMs === "number" ? body.timeoutMs : undefined,
        };
        try {
          const active = startOperatorWorkerJob(opts.operatorWorker.manager, request);
          return send(res, 200, active);
        } catch (err) {
          const reason = err instanceof Error ? err.message : String(err);
          if (reason === "substrate_not_isolating") {
            // Isolation refusal is a service posture, not a caller error: the
            // worker exists but will not run broad work un-jailed.
            return send(res, 503, {
              error: { code: reason, message: "operator worker refused: substrate not isolating" },
            });
          }
          if (err instanceof OperatorWorkerDispatchError
            || reason === "workspace_invalid" || reason === "commands_invalid"
            || reason === "idempotency_key_required" || reason === "principal_required") {
            return send(res, 400, {
              error: { code: reason, message: "operator worker dispatch rejected" },
            });
          }
          throw err;
        }
      }

      // Control plane routes share the same F5 caller-auth gate as dispatch.
      // The app supplies only its authenticated subject, tenant, and role
      // revision, never browser-provided ownership claims.
      if (method === "POST" && (path === "/operator/worker/resolve" || path === "/operator/worker/cancel")) {
        if (!opts?.operatorWorker) {
          return send(res, 501, { error: { code: "not_implemented", message: "operator worker not configured" } });
        }
        const body = await readJsonBody(req);
        const workerId = typeof body.workerId === "string" ? body.workerId : "";
        const runId = typeof body.runId === "string" ? body.runId : "";
        const subject = typeof body.principalSubject === "string" ? body.principalSubject : "";
        const tenantId = typeof body.tenantId === "string" ? body.tenantId : "";
        const roleRevision = typeof body.roleRevision === "number" ? body.roleRevision : Number.NaN;
        const manager = opts.operatorWorker.manager;
        if (path === "/operator/worker/resolve") {
          const binding = manager.resolve(workerId, runId, subject, tenantId, roleRevision);
          if (!binding) return send(res, 404, { error: { code: "worker_run_not_found", message: "worker run not found" } });
          return send(res, 200, binding);
        }
        const binding = await manager.cancelExact(workerId, runId, subject, tenantId, roleRevision);
        if (!binding) return send(res, 404, { error: { code: "worker_run_not_found", message: "worker run not found" } });
        if (binding.status !== "cancelled") {
          return send(res, 409, { error: { code: "worker_run_not_active", message: "worker run not active" } });
        }
        return send(res, 200, binding);
      }

      if (method === "POST" && path === "/internal/project-repository-source/author") {
        const requiredAuth = harnessAuthDenial(req, { ...auth, enabled: true });
        if (requiredAuth) return send(res, 401, requiredAuth);
        res.setHeader("cache-control", "no-store");
        if (!authoredExecutionEnabled() || !opts?.projectRepositoryEdits || !opts.projectSourceAuthoring) {
          const attempt = req.headers["x-source-author-attempt"];
          const digest = req.headers["x-source-author-wire-sha256"];
          if (typeof attempt === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(attempt)
              && typeof digest === "string" && /^[0-9a-f]{64}$/.test(digest)) {
            // Echo caller correlation only. This gate has not read the body.
            // Capturing this disposition never authorizes another dispatch.
            return send(res, 503, { error: { code: "source_unavailable", message: "source is unavailable" },
              disposition: { schema: "leaf.project-source-author-disposition.v1", attempt_id: attempt,
                wire_sha256: digest, outcome: "not_started", stage: "author_dependency_gate" } });
          }
          return send(res, 503, { error: { code: "source_unavailable", message: "source is unavailable" } });
        }
        const controller = new AbortController();
        const abort = () => { if (!res.writableEnded) controller.abort(); };
        req.once("aborted", abort);
        res.once("close", abort);
        const timer = setTimeout(() => controller.abort(), 240000);
        try {
          const body = await readJsonBody(req, 12 * 1024 * 1024, true, false, true);
          const staged = await authorProjectSource(opts.projectRepositoryEdits, opts.projectSourceAuthoring,
            body, authorityHeader(req, "x-tenant-id"), controller.signal);
          return send(res, 200, staged);
        } catch {
          return send(res, 409, { error: { code: "source_conflict", message: "source transaction failed" } });
        } finally {
          clearTimeout(timer);
          req.removeListener("aborted", abort);
          res.removeListener("close", abort);
        }
      }

      if (method === "POST" && ["stage", "publish", "recover"].some(action =>
          path === `/internal/project-repository-source/${action}`)) {
        const requiredAuth = harnessAuthDenial(req, { ...auth, enabled: true });
        if (requiredAuth) return send(res, 401, requiredAuth);
        const service = opts?.projectRepositoryEdits;
        if (!service) return send(res, 503, { error: { code: "source_unavailable", message: "source is unavailable" } });
        res.setHeader("cache-control", "no-store");
        let body: unknown;
        try {
          body = await readJsonBody(req, CAMPAIGN_SOURCE_BODY_LIMIT, true, false, true);
        } catch {
          return send(res, 400, { error: { code: "invalid_request", message: "invalid source request" } });
        }
        try {
          const action = path.slice(path.lastIndexOf("/") + 1) as "stage" | "publish" | "recover";
          return send(res, 200, await dispatchCampaignSource(service, action, body, authorityHeader(req, "x-tenant-id")));
        } catch (error) {
          if (error instanceof ProjectRepositoryEditSettlementUnavailable) {
            return send(res, 503, { error: { code: "settlement_unavailable", message: "source settlement is unavailable" },
              observation: error.observation, settleRequest: error.settleRequest });
          }
          return send(res, 409, { error: { code: "source_conflict", message: "source transaction failed" } });
        }
      }

      if (method === "POST" && path === "/internal/project-repository-source/initialize") {
        const requiredAuth = harnessAuthDenial(req, { ...auth, enabled: true });
        if (requiredAuth) return send(res, 401, requiredAuth);
        const provider = ports.tenantRepo as TenantRepoProvider;
        if (!provider.initializeProjectSource) {
          return send(res, 503, { error: { code: "source_unavailable", message: "source is unavailable" } });
        }
        let authority: ProjectRepositoryAuthority;
        let seedDocument: string;
        let seedDigest: string;
        let digest: string;
        try {
          const body = await readJsonBody(req, 256 * 1024, true);
          if (!isRecord(body) || Object.keys(body).sort().join(",") !==
              "organization_id,project_id,repo_key,seed_digest,seed_document,tenant_id") throw new Error();
          for (const key of ["tenant_id", "organization_id", "project_id", "repo_key"]) {
            if (typeof body[key] !== "string" || !CANONICAL_UUID.test(body[key] as string)) throw new Error();
          }
          if (authorityHeader(req, "x-tenant-id") !== body.tenant_id) throw new Error();
          if (typeof body.seed_document !== "string" || !body.seed_document.length ||
              [...body.seed_document].length > 32768 || Buffer.byteLength(body.seed_document, "utf8") > 131072 ||
              body.seed_document.includes("\0") || Buffer.from(body.seed_document, "utf8").toString("utf8") !== body.seed_document ||
              typeof body.seed_digest !== "string" || !/^[a-f0-9]{64}$/.test(body.seed_digest) ||
              createHash("sha256").update(body.seed_document, "utf8").digest("hex") !== body.seed_digest) throw new Error();
          seedDocument = body.seed_document;
          seedDigest = body.seed_digest;
          authority = Object.freeze({ tenantId: body.tenant_id as string, organizationId: body.organization_id as string,
            projectId: body.project_id as string, repoKey: body.repo_key as string });
          digest = createHash("sha256").update(canonicalJson({
            contract: PROJECT_REPOSITORY_SOURCE_INITIALIZER_CONTRACT,
            tenant_id: authority.tenantId, organization_id: authority.organizationId,
            project_id: authority.projectId, repo_key: authority.repoKey, seed_digest: seedDigest,
          })).digest("hex");
        } catch {
          return send(res, 400, { error: { code: "invalid_request", message: "invalid source request" } });
        }
        try {
          const source = await provider.initializeProjectSource(authority, { seedDocument, seedDigest });
          if (typeof source.sourceCommit !== "string" || !SHA40.test(source.sourceCommit) ||
              typeof source.sourceTree !== "string" || !SHA40.test(source.sourceTree) ||
              typeof source.seedDigest !== "string" || !/^[a-f0-9]{64}$/.test(source.seedDigest) || typeof source.replayed !== "boolean" ||
              typeof source.writerLeaseId !== "string" || !CANONICAL_UUID.test(source.writerLeaseId) ||
              typeof source.writerLeaseGeneration !== "string" || !/^[1-9][0-9]*$/.test(source.writerLeaseGeneration) ||
              (!source.replayed && source.seedDigest !== seedDigest)) throw new Error();
          return send(res, 200, {
            contract: PROJECT_REPOSITORY_SOURCE_INITIALIZER_CONTRACT, request_digest: digest,
            source_commit: source.sourceCommit, source_tree: source.sourceTree, seed_digest: source.seedDigest,
            replayed: source.replayed, writer_lease_id: source.writerLeaseId,
            writer_lease_generation: source.writerLeaseGeneration,
          });
        } catch (error) {
          if (error instanceof ProjectRepositorySourceUnavailable) {
            return send(res, 503, { error: { code: "source_unavailable", message: "source is unavailable" } });
          }
          return send(res, 409, { error: { code: "source_conflict", message: "source initialization failed" } });
        }
      }

      if (method === "POST" && ["/internal/project-static-preview/build", "/internal/project-static-preview/status"].includes(path)) {
        const denied = harnessAuthDenial(req, { ...auth, enabled: true });
        if (denied) return send(res, 401, denied);
        const builds=opts?.projectStaticBuilds, views=opts?.projectStaticViews;
        if (!builds && !(views && path.endsWith("/status"))) return send(res,503,{error:{code:"preview_unavailable"}});
        try {
          const b = await readJsonBody(req, 16 * 1024, true, false, true);
          const keys = "job_id,organization_id,project_id,receipt_digest,repo_key,source_commit,source_request_id,source_tree,tenant_id,version";
          if (!isRecord(b) || Object.keys(b).sort().join(",") !== keys) throw new Error();
          for (const k of ["tenant_id","organization_id","project_id","repo_key","job_id","source_request_id"])
            if (typeof b[k] !== "string" || !CANONICAL_UUID.test(b[k] as string)) throw new Error();
          if (authorityHeader(req,"x-tenant-id") !== b.tenant_id ||
              !Number.isSafeInteger(b.version) || (b.version as number) < 1 ||
              typeof b.source_commit !== "string" || !SHA40.test(b.source_commit) ||
              typeof b.source_tree !== "string" || !SHA40.test(b.source_tree) ||
              typeof b.receipt_digest !== "string" || !/^[0-9a-f]{64}$/.test(b.receipt_digest)) throw new Error();
          const authority = {tenantId:b.tenant_id as string,organizationId:b.organization_id as string,projectId:b.project_id as string,repoKey:b.repo_key as string};
          const witness = {jobId:b.job_id as string,sourceRequestId:b.source_request_id as string,version:b.version as number,receiptDigest:b.receipt_digest,sourceCommit:b.source_commit,sourceTree:b.source_tree};
          if (path.endsWith("/build") && !authoredExecutionEnabled()) return send(res,503,{error:{code:"authored_execution_disabled"}});
          let result;
          if (path.endsWith("/build")) {
            result = await builds!.submit(authority, witness, views?.observe.bind(views));
          } else if (views) {
            result = await views.observe(authority, witness);
            if (result.status === "unknown" && builds) {
              const live = await builds.observe(authority, witness, true);
              if (live.status === "building" || live.status === "failed") result = live;
            }
          } else {
            result = await builds!.observe(authority, witness);
          }
          res.setHeader("Cache-Control","private, no-store");
          return send(res,200,result);
        } catch { return send(res,409,{error:{code:"preview_unavailable"}}); }
      }

      if (method === "POST" && path === "/internal/project-static-preview/asset") {
        const denied = harnessAuthDenial(req, { ...auth, enabled: true });
        if (denied) return send(res, 401, denied);
        const views=opts?.projectStaticViews, legacy=opts?.projectStaticPreviews;
        if (!views && !legacy) return send(res,503,{error:{code:"preview_unavailable"}});
        try {
          const b = await readJsonBody(req, 16 * 1024, true, false, true);
          const keys = "artifact_id,job_id,manifest_sha256,organization_id,path,project_id,receipt_digest,repo_key,source_commit,source_request_id,source_tree,tenant_id,version";
          if (!isRecord(b) || Object.keys(b).sort().join(",") !== keys) throw new Error();
          for (const k of ["tenant_id","organization_id","project_id","repo_key","job_id","source_request_id"])
            if (typeof b[k] !== "string" || !CANONICAL_UUID.test(b[k] as string)) throw new Error();
          if (typeof b.artifact_id !== "string" || !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(b.artifact_id) ||
              authorityHeader(req,"x-tenant-id") !== b.tenant_id ||
              !Number.isSafeInteger(b.version) || (b.version as number) < 1 ||
              typeof b.receipt_digest !== "string" || !/^[0-9a-f]{64}$/.test(b.receipt_digest) ||
              typeof b.source_commit !== "string" || !SHA40.test(b.source_commit) ||
              typeof b.source_tree !== "string" || !SHA40.test(b.source_tree) ||
              typeof b.manifest_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(b.manifest_sha256) ||
              typeof b.path !== "string" || b.path.length > 2048) throw new Error();
          const authority={tenantId:b.tenant_id as string,organizationId:b.organization_id as string,projectId:b.project_id as string,repoKey:b.repo_key as string};
          const request={jobId:b.job_id as string,sourceRequestId:b.source_request_id as string,version:b.version as number,receiptDigest:b.receipt_digest,sourceCommit:b.source_commit,sourceTree:b.source_tree};
          const witness={artifactId:b.artifact_id,manifestSha256:b.manifest_sha256,path:b.path};
          // Once durable views are supplied, an absent receipt must not fall
          // back to legacy process-local ready state.
          const asset=views ? await views.asset(authority,request,witness) : await privatePreviewAsset(legacy!,authority,
            {jobId:request.jobId,sourceCommit:request.sourceCommit,sourceTree:request.sourceTree,...witness});
          res.setHeader("Cache-Control","private, no-store");res.setHeader("X-Content-Type-Options","nosniff");
          return send(res,200,asset);
        } catch { return send(res,409,{error:{code:"preview_unavailable"}}); }
      }

      if (method === "POST" && path === "/internal/project-repository-source/export") {
        const requiredAuth = harnessAuthDenial(req, { ...auth, enabled: true });
        if (requiredAuth) return send(res, 401, requiredAuth);
        const provider = ports.tenantRepo as TenantRepoProvider;
        if (!provider.exportProjectSourceBundle) {
          return send(res, 503, { error: { code: "source_unavailable", message: "source is unavailable" } });
        }
        let authority: ProjectRepositoryAuthority;
        let sourceCommit: string;
        let sourceTree: string;
        let digest: string;
        try {
          const body = await readJsonBody(req, 256 * 1024, true, true);
          if (!isRecord(body) || Object.keys(body).sort().join(",") !==
              "organization_id,project_id,repo_key,source_commit,source_tree,tenant_id") throw new Error();
          for (const key of ["tenant_id", "organization_id", "project_id", "repo_key"]) {
            if (typeof body[key] !== "string" || !CANONICAL_UUID.test(body[key] as string)) throw new Error();
          }
          if (authorityHeader(req, "x-tenant-id") !== body.tenant_id ||
              typeof body.source_commit !== "string" || !SHA40.test(body.source_commit) ||
              typeof body.source_tree !== "string" || !SHA40.test(body.source_tree)) throw new Error();
          sourceCommit = body.source_commit;
          sourceTree = body.source_tree;
          authority = Object.freeze({ tenantId: body.tenant_id as string, organizationId: body.organization_id as string,
            projectId: body.project_id as string, repoKey: body.repo_key as string });
          digest = createHash("sha256").update(canonicalJson({
            tenant_id: authority.tenantId, organization_id: authority.organizationId,
            project_id: authority.projectId, repo_key: authority.repoKey,
            source_commit: sourceCommit, source_tree: sourceTree,
            contract: PROJECT_REPOSITORY_SOURCE_BUNDLE_CONTRACT })).digest("hex");
        } catch {
          return send(res, 400, { error: { code: "invalid_request", message: "invalid source request" } });
        }
        try {
          const source = await provider.exportProjectSourceBundle(authority, { sourceCommit, sourceTree });
          if (source.sourceCommit !== sourceCommit || source.sourceTree !== sourceTree ||
              !Buffer.isBuffer(source.bundle) || source.bundle.length < 1 || source.bundle.length > 67108864 ||
              source.sizeBytes !== source.bundle.length ||
              createHash("sha256").update(source.bundle).digest("hex") !== source.bundleSha256 ||
              typeof source.leaseId !== "string" || !CANONICAL_UUID.test(source.leaseId) ||
              typeof source.leaseGeneration !== "string" || !/^[1-9][0-9]*$/.test(source.leaseGeneration)) throw new Error();
          res.writeHead(200, {
            "Content-Type": "application/octet-stream", "Content-Length": source.sizeBytes,
            "X-Leaf-Source-Contract": PROJECT_REPOSITORY_SOURCE_BUNDLE_CONTRACT,
            "X-Leaf-Request-Digest": digest, "X-Leaf-Source-Commit": sourceCommit,
            "X-Leaf-Source-Tree": sourceTree, "X-Leaf-Bundle-Sha256": source.bundleSha256,
            "X-Leaf-Lease-Id": source.leaseId, "X-Leaf-Lease-Generation": source.leaseGeneration,
          });
          res.end(source.bundle);
          return;
        } catch (error) {
          if (error instanceof ProjectRepositorySourceUnavailable) {
            return send(res, 503, { error: { code: "source_unavailable", message: "source is unavailable" } });
          }
          return send(res, 409, { error: { code: "source_conflict", message: "source export failed" } });
        }
      }

      if (method === "POST" && path === "/internal/project-repository-source/verify") {
        const projectSourceProvider = ports.tenantRepo as TenantRepoProvider;
        if (!projectSourceProvider.verifyProjectSource) {
          return send(res, 501, { error: { code: "source_verification_unavailable", message: "source verification is unavailable" } });
        }
        try {
          const parsed = projectSourceRequest(req, await readJsonBody(req, 16 * 1024));
          await projectSourceProvider.verifyProjectSource(parsed.authority, parsed.request);
          return send(res, 200, {
            contract: PROJECT_REPOSITORY_SOURCE_WITNESS_CONTRACT,
            request_digest: parsed.digest,
          });
        } catch {
          return send(res, 409, { error: { code: "source_verification_failed", message: "source verification failed" } });
        }
      }

      if (method === "POST" && path === "/internal/project-repository-source/inverse") {
        const projectSourceProvider = ports.tenantRepo as TenantRepoProvider;
        if (!projectSourceProvider.prepareProjectInverse) {
          return send(res, 501, { error: { code: "inverse_preparation_unavailable", message: "inverse preparation is unavailable" } });
        }
        try {
          const parsed = projectInversePreparationRequest(req, await readJsonBody(req, 16 * 1024));
          const inverse = await projectSourceProvider.prepareProjectInverse(
            parsed.authority,
            parsed.request,
          );
          return send(res, 200, {
            contract: PROJECT_REPOSITORY_INVERSE_PRODUCER_CONTRACT,
            request_digest: parsed.digest,
            inverse_commit: inverse.inverseCommit,
            inverse_tree: inverse.inverseTree,
            payload_digest: inverse.payloadDigest,
            writer_lease_id: inverse.writerLeaseId,
            writer_lease_generation: inverse.writerLeaseGeneration,
          });
        } catch {
          return send(res, 409, { error: { code: "inverse_preparation_failed", message: "inverse preparation failed" } });
        }
      }

      // Per-tenant grant admin (wave 4 + §17): PUT/GET/DELETE /grants/{tenantId}. Backs
      // the app's /api/tenant/claude-grant proxy. Returns ONLY {linked, linked_at, kind}
      // — never the token. PUT body may carry an optional `kind` (else auto-detected).
      // 501 when no grantAdmin store is wired (the hermetic author tests).
      if (path.startsWith("/grants/")) {
        const grantSuffix = path.slice("/grants/".length);
        const diagnosticRequest = grantSuffix.endsWith("/diagnostic");
        const encodedTenant = diagnosticRequest
          ? grantSuffix.slice(0, -"/diagnostic".length)
          : grantSuffix;
        const tenantId = decodeURIComponent(encodedTenant);
        if (!tenantId) return send(res, 400, { error: { message: "tenant id required" } });
        if (!ports.grantAdmin) {
          return send(res, 501, { error: { message: "grant admin store not configured" } });
        }
        try {
          if (diagnosticRequest) {
            if (method !== "GET") {
              return send(res, 405, { error: { message: `method ${method} not allowed on ${path}` } });
            }
            if (!ports.grantAdmin.diagnostic) {
              return send(res, 501, { error: { message: "grant diagnostics not configured" } });
            }
            return send(res, 200, await ports.grantAdmin.diagnostic(tenantId));
          }
          if (method === "PUT") {
            const gbody = await readJsonBody(req);
            const token = typeof gbody.token === "string" ? gbody.token : "";
            if (!token.trim()) return send(res, 400, { error: { message: "token is required" } });
            // Optional explicit kind; when absent/invalid the store AUTO-DETECTS from the
            // token prefix (§17). Only the two valid literals are forwarded.
            const rawKind = typeof gbody.kind === "string" ? gbody.kind.trim() : "";
            const kind = rawKind === "oauth" || rawKind === "api_key" ? rawKind : undefined;
            const label = typeof gbody.label === "string" ? gbody.label : undefined;
            const rawPlan = typeof gbody.plan === "string" ? gbody.plan.trim().toLowerCase() : "";
            const plan = rawPlan === "pro" || rawPlan === "max" ||
              rawPlan === "team" || rawPlan === "enterprise" ? rawPlan : undefined;
            const st = await ports.grantAdmin.put(tenantId, token, kind, label, plan);
            return send(res, 200, st); // {linked, linked_at, kind} — token never echoed
          }
          if (method === "PATCH") {
            const gbody = await readJsonBody(req);
            const accountId = typeof gbody.account_id === "string" ? gbody.account_id.trim() : "";
            if (!accountId) return send(res, 400, { error: { message: "account_id is required" } });
            return send(res, 200, await ports.grantAdmin.activate(tenantId, accountId));
          }
          if (method === "GET") {
            return send(res, 200, await ports.grantAdmin.status(tenantId));
          }
          if (method === "DELETE") {
            const accountId = requestUrl.searchParams.get("account_id")?.trim() || undefined;
            await ports.grantAdmin.remove(tenantId, accountId);
            // Honest post-remove state (sol-critic F2): the demo tenant's documented
            // §16 env/file fallback can still be active after the per-tenant files are
            // gone — report the store's actual status, never a hardcoded linked:false.
            return send(res, 200, await ports.grantAdmin.status(tenantId));
          }
        } catch (e) {
          // e.g. a malformed/traversal tenant id — a client error, never a token leak.
          return send(res, 400, { error: { message: (e as Error).message } });
        }
        return send(res, 405, { error: { message: `method ${method} not allowed on ${path}` } });
      }

      const rawGatewayKey = req.headers["x-leaf-gateway-key"];
      const reqGatewayKey = typeof rawGatewayKey === "string" && rawGatewayKey.trim().startsWith("sk-or-") && rawGatewayKey.trim().length <= 512
        ? rawGatewayKey.trim()
        : undefined;

      if (path.startsWith("/model-route/")) {
        const models = path.endsWith("/models");
        let tenantId: string;
        try {
          tenantId = decodeURIComponent(path.slice("/model-route/".length, models ? -7 : undefined));
        } catch {
          return send(res, 400, { error: { message: "invalid tenant id" } });
        }
        if (!tenantId) return send(res, 400, { error: { message: "tenant id required" } });
        if (!ports.modelRoute) {
          return send(res, 501, { error: { message: "model route store not configured" } });
        }
        // The authenticated app forwards the request user's verified subject (trusted only behind
        // the harness secret, like X-Tenant-Id). It scopes the per-user local_device route.
        const routeSubject = authorityHeader(req, "x-leaf-subject");
        const route = ports.modelRoute as SubjectModelRouteAdmin;
        try {
          return await withGatewayKey(reqGatewayKey, async () => {
            if (method === "GET") {
              if (models && ports.modelRoute!.models) {
                const id = new URL(req.url!, "http://localhost").searchParams.get("preset") ?? "openrouter";
                return send(res, 200, await ports.modelRoute!.models(tenantId, id));
              }
              return send(res, 200, await route.get(tenantId, routeSubject));
            }
            if (method === "PUT") {
              const mbody = await readJsonBody(req, 16 * 1024);
              if (models || !isRecord(mbody) || typeof mbody.choice !== "string") {
                return send(res, 400, { error: { message: "invalid JSON body" } });
              }
              const choice = mbody.choice === "gateway" ? mbody
                : mbody.choice === "local_device" ? { provider: "local_device", device_id: mbody.device_id,
                  model: mbody.model, label: mbody.label, offline_policy: mbody.offline_policy }
                : mbody.choice;
              return send(res, 200, await route.set(tenantId, choice, routeSubject));
            }
            return send(res, 405, { error: { message: `method ${method} not allowed on ${path}` } });
          });
        } catch (e) {
          if (e instanceof AuthorLoopError && e.status === 413) throw e;
          if (e instanceof ProviderError) {
            if (e.retry !== undefined) res.setHeader("Retry-After", String(e.retry));
            return send(res, e.status, { error: { code: e.code } });
          }
          if (e instanceof LocalModelNotAvailableError) {
            return send(res, 409, { error: { code: "local_model_not_available" } });
          }
          if (e instanceof LocalDeviceRouteError) {
            return send(res, e.status, { error: { code: e.code } });
          }
          if ((e as Error)?.name === "TenantProviderConfigError") {
            return send(res, 400, { error: { message: (e as Error).message } });
          }
          console.error("[harness] model-route store error:", (e as Error)?.name ?? "Error");
          return send(res, 500, { error: { message: "model route store error" } });
        }
        return send(res, 405, { error: { message: `method ${method} not allowed on ${path}` } });
      }

      if (method === "POST" && path === "/author") {
        if (!authoredExecutionEnabled()) {
          return send(res, 403, {
            error: { message: "tenant-authored execution is disabled" },
          });
        }
        const body = await readJsonBody(req);
        if (body.target === "archicad" || body.target === "revit") {
          return send(res, 422, { error: { message: `${body.target === "revit" ? "Revit" : "Archicad"} authoring requires /author/stage` } });
        }
        const spend = parseAuthorSpendFields(body);
        if (!spend.ok) return send(res, spend.status, { error: { message: spend.message } });
        const tenant = tenantForRequest(req, body);
        const description = typeof body.description === "string" ? body.description : "";
        if (!description.trim()) {
          return send(res, 400, { error: { message: "description is required" } });
        }
        // A live lifecycle has an isolated stage/publish path. Never let the
        // compatibility route move main when that path is wired.
        if (auth.enabled && ports.customizationCoordination) {
          return send(res, 410, {
            error: { message: "live authoring requires /author/stage then /author/publish" },
          });
        }
        const route = classifyRoute({ path, body });
        const runAuthor = async () => route === "one-off"
          ? loop.oneOff(tenant, description, spend.options)
          : loop.build(tenant, description, spend.options);
        const out = (spend.options.credentialGrant !== undefined || await tenantOnProviderRoute(ports, tenant))
          ? await withoutAuthorStandardServices(runAuthor)
          : await runAuthor();
        return send(res, 200, out);
      }

      if (method === "POST" && path === "/author/stage") {
        if (!authoredExecutionEnabled()) {
          return send(res, 403, {
            error: { message: "tenant-authored execution is disabled" },
          });
        }
        const body = await readJsonBody(req);
        const target = body.target;
        if (target !== undefined && target !== "studio" && target !== "branch" && target !== "archicad" && target !== "revit") {
          return send(res, 400, { error: { message: 'target must be "studio", "branch", "archicad", or "revit"' } });
        }
        const spend = parseAuthorSpendFields(body, { allowCadTargetBudget: true });
        if (!spend.ok) return send(res, spend.status, { error: { message: spend.message } });
        const toolName = PlanToolName.optional().safeParse(body.toolName);
        if (!toolName.success) {
          return send(res, 400, { error: { message: "toolName must be a lowercase kebab-case name of at most 64 characters" } });
        }
        const revisionBaseCommit = body.revisionBaseCommit;
        if (revisionBaseCommit !== undefined &&
            (typeof revisionBaseCommit !== "string" || !/^[0-9a-f]{40}$/.test(revisionBaseCommit))) {
          return send(res, 400, { error: { message: "revisionBaseCommit must be a 40-hex commit" } });
        }
        const rawDrawingSeed = body.drawingSeed ?? body.drawing_seed;
        let drawingSeed: Record<string, unknown> | undefined;
        if (rawDrawingSeed !== undefined && rawDrawingSeed !== null) {
          if (typeof rawDrawingSeed !== "object" || Array.isArray(rawDrawingSeed)) {
            return send(res, 400, { error: { message: "drawingSeed must be a JSON object" } });
          }
          if (Buffer.byteLength(JSON.stringify(rawDrawingSeed), "utf8") > HOST_RUN_MAX_SEED_BYTES) {
            return send(res, 413, { error: { message: "drawingSeed exceeds size limit" } });
          }
          drawingSeed = rawDrawingSeed as Record<string, unknown>;
        }
        const tenant = tenantForRequest(req, body);
        const description = requiredText(body, "description");
        const services = req.headers["x-author-services"];
        const noServices = services === "none" && (target === "branch" || target === "archicad" || target === "revit")
          && !Object.keys(req.headers).some((name) => name.startsWith("x-authority-"));
        if (services !== undefined && !noServices) {
          return send(res, 400, { error: { message: "invalid author services selection" } });
        }
        const routed = await tenantOnProviderRoute(ports, tenant);
        const authority = noServices ? undefined : authorAuthorityForRequest(req, tenant);
        // These names deliberately match AuthorLoop.stage's request exactly.
        const stage = () => loop.stage(tenant, description, {
            onOpenAiUsage: usage => authorTurns.push(usage),
            changeSetId: requiredText(body, "changeSetId"),
            expectedBaseSha: requiredText(body, "expectedBaseSha"),
            platformRelease: requiredText(body, "platformRelease"),
            workspaceContractDigest: requiredText(body, "workspaceContractDigest"),
            idempotencyKey: requiredText(body, "idempotencyKey"),
            ...(target === "branch" || target === "archicad" || target === "revit" ? { target } : {}),
            ...(revisionBaseCommit === undefined ? {} : { revisionBaseCommit }),
            ...(toolName.data === undefined ? {} : { toolName: toolName.data }),
            ...(body.targetToolName === undefined
              ? {}
              : { targetToolName: requiredText(body, "targetToolName") }),
            ...(spend.options.budgetUsd === undefined ? {} : { budgetUsd: spend.options.budgetUsd }),
            ...(spend.options.credentialGrant === undefined
              ? {} : { credentialGrant: spend.options.credentialGrant }),
            ...(drawingSeed === undefined ? {} : { drawingSeed }),
          });
        const out = await withGatewayKey(reqGatewayKey, () =>
          (noServices || routed || spend.options.credentialGrant !== undefined)
            ? withoutAuthorStandardServices(stage)
            : authority
            ? withAuthorStandardServicesAuthority(authority, stage)
            : stage(),
        );
        return send(res, 200, { ...out, ...usageFields() });
      }

      if (method === "POST" && path === "/author/repository") {
        if (!authoredExecutionEnabled()) {
          return send(res, 403, {
            error: { message: "tenant-authored execution is disabled" },
          });
        }
        const body = await readJsonBody(req);
        const tenant = tenantForRequest(req, body);
        return send(res, 200, await loop.ensureRepository(tenant));
      }

      if (method === "POST" && path === "/author/remove") {
        if (!authoredExecutionEnabled()) {
          return send(res, 403, {
            error: { message: "tenant-authored execution is disabled" },
          });
        }
        const body = await readJsonBody(req);
        const tenant = tenantForRequest(req, body);
        const out = await loop.stageRemoval(tenant, {
          toolName: requiredText(body, "toolName"),
          expectedCatalogDigest: requiredText(body, "expectedCatalogDigest"),
          changeSetId: requiredText(body, "changeSetId"),
          expectedBaseSha: requiredText(body, "expectedBaseSha"),
          platformRelease: requiredText(body, "platformRelease"),
          workspaceContractDigest: requiredText(body, "workspaceContractDigest"),
          idempotencyKey: requiredText(body, "idempotencyKey"),
        });
        return send(res, 200, out);
      }

      if (method === "POST" && path === "/author/publish") {
        if (!authoredExecutionEnabled()) {
          return send(res, 403, {
            error: { message: "tenant-authored execution is disabled" },
          });
        }
        const body = await readJsonBody(req);
        const receipt = body.receipt;
        if (!receipt || typeof receipt !== "object" || Array.isArray(receipt)) {
          return send(res, 400, { error: { message: "receipt is required" } });
        }
        // Do not reconstitute receipt fields. The exact staged receipt is the
        // publish authority and AuthorLoop verifies its private ref again.
        const expectedMainSha = requiredText(body, "expectedMainSha");
        let out: { commit: string };
        try {
          out = await loop.publish(
            receipt as import("./ports/index.js").StagedCustomizationReceipt,
            expectedMainSha,
          );
        } catch (err) {
          const mapped = publishErrorResponse(err);
          if (!mapped) throw err;
          console.error("[harness] publish refused:", mapped.body.error,
            redactTokens((err as Error).message ?? String(err)));
          return send(res, mapped.status, mapped.body);
        }
        return send(res, 200, out);
      }

      if (method === "POST" && path === "/turn") {
        if (isDraining()) {
          // Refused before the body is read or the runner entered: nothing ran, so the app may retry at once.
          res.writeHead(503, { "content-type": "application/json", "retry-after": "1", connection: "close" });
          res.end(JSON.stringify({ errorCode: "harness_draining", error: { message: "harness is shutting down" } }));
          return;
        }
        const body = await readJsonBody(req, MAX_TURN_BODY_BYTES);
        const validated = validateConverseTurnInput(body);
        if (!validated.ok) {
          return send(res, 400, { error: { message: validated.message } });
        }
        if (!ports.converseRunner) {
          return send(res, 501, {
            error: { message: "converse runner not configured", code: "not_implemented" },
          });
        }
        // Awaited (not `return`ed bare) so a rejection — e.g. GrantRequiredError on the
        // first event — is caught by THIS function's own try/catch below, not silently
        // dropped: async-function `return somePromise` does not route through a local
        // catch, only `await` does.
        // The authenticated app forwards the turn user's verified subject (trusted only behind the
        // harness secret, as on /model-route); it keys the per-user local_device route.
        const turnSubject = authorityHeader(req, "x-leaf-subject");
        await withGatewayKey(reqGatewayKey, () =>
          streamTurn(req, res, ports.converseRunner!, validated.input,
            { ...instantTurnOptions(req, auth.enabled), ...planFirstOption(req), ...projectExecutionOption(req, auth.enabled),
              ...(turnSubject ? { subject: turnSubject } : {}) }),
        );
        return;
      }

      if (method === "POST" && path === "/run-registered") {
        const body = await readJsonBody(req);
        const tenant = tenantForRequest(req, body);
        const toolName = typeof body.tool === "string" ? body.tool : "";
        if (!toolName) {
          return send(res, 400, { error: { message: "tool (registered tool name) is required" } });
        }
        const params = (body.params as Record<string, unknown>) ?? {};
        const dwg = typeof body.dwg === "string" ? body.dwg : "rooftop_demo";
        const apsLive = body.aps_live === true;
        const envelope = await loop.run(tenant, toolName, params, dwg, apsLive);
        return send(res, 200, envelope);
      }

      return send(res, 404, { error: { message: `no route for ${method} ${path}` } });
    } catch (err) {
      // Log only the fixed code for resolver failures, scrub other stacks as usual.
      console.error("[harness] request error:", redactRequestError(err));
      // Missing per-tenant grant -> a clean 401 with a machine-detectable marker the app
      // proxy maps to GRANT_REQUIRED (frontend prompts "sign in with Claude"). No token.
      if (err instanceof BadMessageError) return send(res, 400, { error: { message: err.message } });
      // A confirm the loop refused before acting on it (unknown, already decided
      // or expired). Nothing was redeemed, so this is a caller-visible conflict,
      // never the catch-all 500 the app reads as "broker unreachable".
      if (err instanceof ConfirmationInvalidError) {
        return send(res, err.reason === "expired" ? 410 : 409, {
          error: { message: err.message, code: "confirmation_invalid", reason: err.reason },
        });
      }
      if (err instanceof GrantRequiredError) {
        return send(res, 401, {
          grant_required: true,
          error: { message: err.message, code: "grant_required" },
        });
      }
      if (err instanceof GrantPoolUnavailableError) {
        return send(res, 429, {
          errorCode: "llm_quota_exhausted",
          message: err.message,
          retry_after_s: err.retryAfterS,
        });
      }
      // P4-S2c: a metered author session that failed still reports what it spent,
      // so the app can charge it against the turn's budget.
      // F13: a call that ran the model but could not meter it says so, so the app
      // never reads its status as a pre-model refusal worth $0.
      const authorCost = authorCostOf(err);
      const spent = { ...usageFields(), ...(authorCost !== undefined ? { author_cost_usd: authorCost }
        : authorSpendUnknown(err) ? { author_spend_unknown: true } : {}) };
      if (err instanceof ProviderError || (err as Error)?.message === "provider_credential_grant_conflict") {
        const error = err instanceof ProviderError ? err : new ProviderError("provider_credential_grant_conflict");
        const message = error.code === "provider_credential_grant_conflict"
          ? "This workspace uses a separate model provider. Disconnect the Claude key for this session or switch the workspace back to Claude."
          : error.code === "provider_model_author_unsupported"
            ? 'This model cannot build Branch tools. Choose a model marked "Chat + builds" in workspace settings.'
            : error.message;
        return send(res, error.status, { errorCode: error.code, message, retry_after_s: error.retry, ...spent });
      }
      const category = carriedFailureCategory(err);
      if (path === "/author/stage" && err instanceof TenantProviderUnavailableError) {
        return send(res, 503, {
          errorCode: "local_model_unavailable", message: "The local model is offline.", ...spent,
        });
      }
      if (path === "/author/stage" && err instanceof BranchRouteError) {
        return send(res, 400, { error: { message: err.message }, ...spent });
      }
      if (path === "/author/stage" && err instanceof BranchTokenLimitError) {
        return send(res, 422, { error: { code: "author_token_limit_exceeded", message: err.message }, ...spent });
      }
      if (path === "/author/stage" && !(err instanceof AuthorLoopError) &&
          (category === "rate_limited" || category === "quota_exhausted")) {
        const limited = category === "rate_limited";
        const delay = /retry after ~(\d{1,6})s/.exec((err as Error).message)?.[1];
        return send(res, 429, {
          errorCode: limited ? "llm_rate_limited" : "llm_quota_exhausted",
          message: limited ? "The model rate limit was reached. Try again shortly." : "The model quota is exhausted.",
          ...(delay ? { retry_after_s: Number(delay) } : {}), ...spent,
        });
      }
      // Another job holds this tenant's repository lease. The lease is taken before
      // any model step, so this is contention that spent nothing: a typed 409 the app
      // defers (worker) or reports as "busy, try again" (live turn), never the
      // catch-all 500 the app files as a terminal authoring failure.
      if ((err as Error)?.name === "TenantRepoLeaseHeldError") {
        return send(res, 409, {
          error: { message: "tenant repository busy", code: "tenant_repo_busy" },
          author_cost_usd: authorCost ?? 0,
        });
      }
      if (err instanceof AuthorLoopError) {
        // The author USD cap carries no reason, so the app reads its message directly.
        const capped = err.status === 402 && err.message === "author_budget_exhausted";
        return send(res, err.status, {
          error: { message: err.message, diagnostics: err.diagnostics ?? [],
            ...(err.reason === undefined || capped ? {} : { reason: err.reason }),
            ...(err.compile === undefined ? {} : { compile: err.compile }) },
          ...spent,
        });
      }
      // Class name only for the unclassified catch-all: an arbitrary error's
      // message can carry paths or internal state. The full stack already
      // went to stderr (redacted) above; typed errors returned their own
      // curated messages before reaching here.
      return send(res, 500, { error: { message: `internal error: ${(err as Error)?.constructor?.name ?? "Error"}` }, ...spent });
    }
  };

  return {
    handler,
    loop,
    listen(port = 0, host?: string): Server {
      const server = createHttpServer((req, res) => {
        void handler(req, res);
      });
      // How long any one peer may hold a socket while sending. This is the
      // bound on an over-cap body being read and discarded, and on a slow
      // writer generally — node's default is 300s, which is a long time to
      // occupy a connection for a request already known to be refused. 8 MiB
      // in 120s is 70 KB/s, far below anything a real client does.
      server.requestTimeout = REQUEST_TIMEOUT_MS;
      server.once("close", () => { closeHostRunWorkers(); });
      if (host === undefined) server.listen(port);
      else server.listen(port, host);
      return server;
    },
  };
}

/**
 * OPERATOR-GATED real wiring. Not auto-run and not exercised by the hermetic gate.
 * It only COMPILES here to prove the real ports slot in unchanged. To run live the
 * operator must: register the app for "sign in with Claude", install
 * @anthropic-ai/claude-agent-sdk, run the broker (BROKER_URL), and provide the
 * per-tenant grant store + repo locator. See HARNESS-CONTRACT.md.
 */
type ProductionInstantExecutorClientOptions = {
  requireTls: true;
  caFile: string;
  clientCertificateFile: string;
  clientPrivateKeyFile: string;
  tlsServerName: string;
};

type ProductionInstantExecutorClientFactory<T> = (options: ProductionInstantExecutorClientOptions) => T;

const DIRECT_EXECUTOR_FILE_ENV = [
  "LEAF_INSTANT_EXECUTOR_CA_FILE",
  "LEAF_INSTANT_EXECUTOR_CERT_FILE",
  "LEAF_INSTANT_EXECUTOR_KEY_FILE",
] as const;

const RAW_EXECUTOR_CREDENTIAL_ENV = [
  "LEAF_INSTANT_EXECUTOR_CA",
  "LEAF_INSTANT_EXECUTOR_CERT",
  "LEAF_INSTANT_EXECUTOR_KEY",
  "LEAF_INSTANT_EXECUTOR_CA_PEM",
  "LEAF_INSTANT_EXECUTOR_CLIENT_CERT_PEM",
  "LEAF_INSTANT_EXECUTOR_CLIENT_KEY_PEM",
] as const;

const EXECUTOR_PROXY_ENV = [
  "LEAF_INSTANT_EXECUTOR_PROXY_URL",
  "LEAF_INSTANT_EXECUTOR_PROXY_SECRET",
  "LEAF_INSTANT_EXECUTOR_PROXY_SECRET_FILE",
] as const;

const EXPECTED_EXECUTOR_TLS_SERVER_NAME = "executor.instant.internal";

function requiredEnvironmentFile(env: NodeJS.ProcessEnv, name: string): string {
  const path = env[name]?.trim();
  if (!path) throw new Error(`${name} is required and must be a mounted file path`);
  return path;
}

/**
 * Production uses the executor endpoint in the opaque assignment directly. The
 * TLS material stays in the reusable HTTPS agent constructed by this client.
 * Do not accept raw PEM, or a proxy hop, in the harness process.
 */
export function createProductionInstantExecutorClient<T>(
  factory: ProductionInstantExecutorClientFactory<T>,
  env: NodeJS.ProcessEnv = process.env,
): T {
  const rawCredential = RAW_EXECUTOR_CREDENTIAL_ENV.find((name) => env[name] !== undefined);
  if (rawCredential) {
    throw new Error(`${rawCredential} is not allowed; use mounted executor credential files`);
  }
  const proxySetting = EXECUTOR_PROXY_ENV.find((name) => env[name] !== undefined);
  if (proxySetting) {
    throw new Error(`${proxySetting} is not allowed; the harness connects to the assigned executor directly`);
  }

  const [caFile, clientCertificateFile, clientPrivateKeyFile] = DIRECT_EXECUTOR_FILE_ENV.map(
    (name) => requiredEnvironmentFile(env, name),
  );
  const tlsServerName = requiredEnvironmentFile(env, "LEAF_INSTANT_EXECUTOR_TLS_SERVER_NAME");
  if (tlsServerName !== EXPECTED_EXECUTOR_TLS_SERVER_NAME) {
    throw new Error(
      `LEAF_INSTANT_EXECUTOR_TLS_SERVER_NAME must be ${EXPECTED_EXECUTOR_TLS_SERVER_NAME}`,
    );
  }
  return factory({
    requireTls: true,
    caFile,
    clientCertificateFile,
    clientPrivateKeyFile,
    tlsServerName,
  });
}

export function createEnabledProductionInstantExecutorClient<T>(
  factory: ProductionInstantExecutorClientFactory<T>,
  env: NodeJS.ProcessEnv = process.env,
): T | undefined {
  return envFlagOn(env.LEAF_INSTANT_EXECUTION_ENABLED)
    ? createProductionInstantExecutorClient(factory, env)
    : undefined;
}

export async function startReal(port = 8130): Promise<Server> {
  const { AgentSdkRunner } = await import("./ports/impl/agentSdkRunner.js");
  const { BrokerApsClientHttp } = await import("./ports/impl/brokerApsClient.js");
  const { createTenantGrantStore, OAuthGrantProviderImpl, resolveGrantsDir, resolveGrantStoreBackend } = await import("./ports/impl/oauthGrantProvider.js");
  const { TenantAnthropicGrantProvider } = await import("./ports/impl/tenantAnthropicGrant.js");
  const { grantKeyProviderFromEnv } = await import("./security/grantEnvelope/fromEnv.js");
  const { TenantRepoProviderImpl } = await import("./ports/impl/tenantRepoProvider.js");
  const { CustomizationCoordinationClient } = await import("./ports/impl/customizationCoordinationClient.js");
  const { ProjectRepositoryEditCoordinationClient } = await import("./ports/impl/projectRepositoryEditCoordinationClient.js");
  const { SpineTurnAdapter } = await import("./agent/spineTurnAdapter.js");
  const { HttpAppRunClient } = await import("./ports/impl/appRunClient.js");
  const { HttpGateClient } = await import("./ports/impl/gateClient.js");
  const { ConverseSdkRunner } = await import("./ports/impl/converseSdkRunner.js");
  const { OpenAiConverseRunner, converseProviderFromEnv } = await import("./ports/impl/openaiConverseRunner.js");
  const converseProvider = converseProviderFromEnv(process.env);
  if (converseProvider.provider === "openai") {
    console.log(`converse_provider=openai model=${converseProvider.model}`);
  }
  const { HaikuIntentSynthesizer } = await import(
    "./ports/impl/haikuIntentSynthesizer.js"
  );
  const { createProbedSessionStore } = await import("./ports/impl/sessionStoreFactory.js");
  const { HttpInstantExecutorClient } = await import("./ports/impl/instantExecutorClient.js");
  const { upstreamSinkFromEnv } = await import("./ports/impl/httpUpstreamSink.js");
  const {
    AuthorStandardServicesRunner,
    StandardServicesOAuthGrantProvider,
    standardServicesResolverFromEnv,
  } = await import("./ports/impl/leafStandardServicesResolver.js");

  const tenantsDir = process.env.LEAF_TENANTS_DIR ?? "C:/tmp/leaf-tenants";
  const tenantGitDir = process.env.LEAF_TENANT_GIT_DIR ?? `${tenantsDir}/tenant-git`;
  const appUrl = (process.env.LEAF_APP_URL ?? "").trim();
  const dispatchSecret = (process.env.LEAF_APP_DISPATCH_SECRET ?? "").trim();
  const instantExecutor = createEnabledProductionInstantExecutorClient(
    (options) => new HttpInstantExecutorClient(options),
  );
  // F18 seam: per-tenant grant + admin (one store); vault requires a KMS key provider.
  // The grant directory is resolved once and handed to both the store and its
  // readiness probe, so the two can never name different directories.
  const grantsDir = resolveGrantsDir();
  // Build the provider first so a bad LEAF_GRANT_STORE fails with the value-free error.
  const grantKeyProvider = grantKeyProviderFromEnv(process.env);
  const grantBackend = resolveGrantStoreBackend();
  const grantStore = createTenantGrantStore({ dir: grantsDir, keyProvider: grantKeyProvider });
  console.log(`grant_store_backend=${grantBackend}`);
  const standardServicesResolver = standardServicesResolverFromEnv();
  // Inert in production: no provider records or LEAF_TENANT_PROVIDER_HOSTS are provisioned there.
  const oauth = new TenantAnthropicGrantProvider(new StandardServicesOAuthGrantProvider(
    new OAuthGrantProviderImpl({ store: grantStore }),
  ), grantsDir, process.env);
  const sessionStore = appUrl && dispatchSecret ? createProbedSessionStore() : null;
  // GET /ready probes exactly the stores built above; nothing is constructed per request.
  // File and vault records share the grant directory, so both use its directory probe.
  const readiness = createReadinessCheck({
    session: sessionStore ? sessionStore.readiness : null,
    grants: { kind: grantBackend, probe: createFileStoreProbe(grantsDir) },
  });
  // Per-tenant provider override (default off): a record beside the tenant's grant files routes
  // only that tenant's turns to an allowlisted OpenAI-compatible server. See tenantProviderStore.ts.
  const { allowedProviderHosts, createModelRouteAdmin } = await import("./ports/impl/tenantProviderStore.js");
  const { createTenantRunnerFor } = await import("./ports/impl/tenantRunnerFor.js");
  console.log(`tenant_provider_hosts=${allowedProviderHosts(process.env).size}`);
  const converseRunner = sessionStore
    ? new SpineTurnAdapter({
        oauth,
        appRun: new HttpAppRunClient({ baseUrl: appUrl, dispatchSecret }),
        gate: new HttpGateClient({ appBaseUrl: appUrl, dispatchSecret }),
        store: sessionStore.store,
        runnerFor: (grant) => converseProvider.provider === "openai"
          ? new OpenAiConverseRunner({
              grant, apiKey: converseProvider.apiKey, model: converseProvider.model,
              ...(converseProvider.baseUrl ? { baseUrl: converseProvider.baseUrl } : {}),
              ...(converseProvider.turnTimeoutS !== undefined ? { turnTimeoutS: converseProvider.turnTimeoutS } : {}),
              ...(standardServicesResolver ? { standardServicesResolver } : {}),
            })
          : new ConverseSdkRunner({
              grant,
              ...(standardServicesResolver ? { standardServicesResolver } : {}),
            }),
        tenantRunnerFor: createTenantRunnerFor({
          libraryApp: new HttpAppRunClient({ baseUrl: appUrl, dispatchSecret }),
          grantsDir, env: process.env,
          ...(standardServicesResolver ? { standardServicesResolver } : {}),
        }),
        ...(standardServicesResolver ? { standardServicesResolver } : {}),
        // Classify the turn's surface (drawing vs the product) with a small
        // fast model instead of matching vocabulary in the prompt. Advisory
        // and fail-open: see HaikuIntentSynthesizer.
        ...(converseProvider.provider === "anthropic" ? {
          intentFor: (grant: AgentGrant) => new HaikuIntentSynthesizer({ grant }),
        } : {}),
        instantExecutor,
      })
    : undefined;

  // OPTIONAL platform-improvement capture. Constructed only when
  // UPSTREAM_SINK_URL and UPSTREAM_SINK_TOKEN are BOTH set (see
  // upstreamSinkFromEnv), so with the env absent the port stays unwired and
  // this ports object is byte-identical to what it was before. The sink is
  // fire-and-forget by vendored contract: authoring behavior is unchanged
  // when the queue is slow, down, or unconfigured.
  const upstreamSink = upstreamSinkFromEnv();

  const basePorts = {
    // R2-G: trust only the bundled runner's provider auth refusals for grant routing.
    trustRunnerAuthRefusals: true,
    agentRunner: new AuthorStandardServicesRunner(
      new AgentSdkRunner({
        ...(standardServicesResolver ? { standardServicesResolver } : {}),
      }),
      Boolean(standardServicesResolver),
    ),
    broker: new BrokerApsClientHttp(),
    oauth,
    grantAdmin: grantStore,
    branchRoute: createBranchRoute(grantsDir),
    modelRoute: createModelRouteAdmin({ grantsDir, env: process.env }),
    tenantRepo: new TenantRepoProviderImpl({
      locator: { async repoRef(t) { return `${tenantsDir}/${t}`; } },
      inPlace: true,
      bareBase: tenantGitDir,
    }),
    ...(appUrl && dispatchSecret
      ? { customizationCoordination: new CustomizationCoordinationClient({ baseUrl: appUrl, dispatchSecret }) }
      : {}),
    ...(converseRunner ? { converseRunner } : {}),
  };

  // Opting into the sink REQUIRES declaring the model-output posture: the
  // vendored type makes those three inseparable so nobody enables capture and
  // silently inherits an export default they never chose. Both stay FALSE.
  // dangerouslyExportModelOutput=false keeps generated code and raw error text
  // out of the queue (prompt, status and an allowlisted failure category still
  // ship). trustRunnerFailureCategories=false re-derives a runner-supplied
  // category rather than believing it, because any runner can throw model text.
  //
  // Branched rather than spread on purpose: HarnessPorts is a discriminated
  // union, and a conditional spread produces OPTIONAL properties that satisfy
  // neither arm. Two concrete objects type-check; one object with maybe-absent
  // keys does not.
  const ports: HarnessPorts = upstreamSink
    ? {
        ...basePorts,
        upstreamSink,
        dangerouslyExportModelOutput: false,
        trustRunnerFailureCategories: false,
      }
    : basePorts;
  const projectRepositoryEdits = appUrl && dispatchSecret ? new ProjectRepositoryEditCoordinator({
    leases: basePorts.tenantRepo,
    changeRepo: authority => basePorts.tenantRepo.projectChangeRepo(authority),
    coordination: new ProjectRepositoryEditCoordinationClient({ baseUrl: appUrl, dispatchSecret }),
  }) : undefined;
  const server = createHarness(ports, {
    libraryGrantsDir: grantsDir,
    ...(projectRepositoryEdits ? { projectRepositoryEdits,
      projectSourceAuthoring: { oauth, editor: new SdkRepoEditor({ maxTurns: 24, maxWallTimeMs: 240000 }),
        videoInspector: new SdkProjectVideoInspector() } } : {}),
    portfolioProposals: new PortfolioProposalService({ oauth }),
    readiness,
  }).listen(port);
  if (sessionStore) {
    server.once("close", () => { void sessionStore.close(); });
  }
  if (instantExecutor) {
    server.once("close", () => { instantExecutor.close(); });
  }
  return server;
}
