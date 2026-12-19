/**
 * Port boundary for the tenant author harness.
 *
 * Four inputs come from sibling lanes that may not exist yet. Each is modeled as
 * a typed PORT with an in-repo FAKE (build + test hermetically now) and a real
 * impl STUB (compiles now; live path operator-gated):
 *
 *   OAuthGrantProvider  - Concern 2: the tenant's Agent SDK auth (Claude OAuth
 *                         grant, or BYO API key). NEVER the Auth0 platform JWT.
 *   TenantRepoProvider  - a checkout of the tenant's mushy-codebase git repo +
 *                         commit().
 *   BrokerApsClient     - run/test-run a tool on APS via the credential broker
 *                         (never raw APS creds). Maps to POST /broker/run.
 *   AgentRunner         - the Agent SDK loop boundary (real = SDK, fake =
 *                         scripted). The ONLY component that ever reaches
 *                         Anthropic, and only on the design-time author path.
 *
 * These types also carry the frozen data contracts (CONTRACT.md sections 2/3 +
 * hot-script SPEC section 7) so every file agrees on one shape.
 */

// --------------------------------------------------------------------------- //
// Frozen data contracts
// --------------------------------------------------------------------------- //

import type { DatasetReadV1, IntegrationActionCatalogV1 } from "../contracts/integration.js";
import type {
  IntegrationAuthority,
  IntegrationActionCatalogInput,
  IntegrationDatasetsInput,
  IntegrationDatasetsResult,
  IntegrationQueryInput,
  IntegrationSaveElementInput,
  IntegrationSaveElementResult,
  IntegrationToolResult,
} from "./integrationTools.js";
export * from "./integrationTools.js";
import { z } from "zod";
import { INTEGRATION_TOOL_INPUTS as BASE_INTEGRATION_TOOL_INPUTS } from "./integrationTools.js";
import { DatasetDefinitionV1, TransformMappingV1, IntegrationRefV1 } from "../contracts/integration.js";

export const IntegrationInspectOriginalInput = z.strictObject({
  material_id: z.string().uuid(),
  confirmation_id: z.string().regex(/^[a-f0-9]{16}$/).optional(),
});
export type IntegrationInspectOriginalInput = z.infer<typeof IntegrationInspectOriginalInput>;
export const IntegrationImportOriginalInput = IntegrationInspectOriginalInput.extend({
  sha256: z.string().regex(/^[a-f0-9]{64}$/),
  definition: DatasetDefinitionV1,
  mapping: TransformMappingV1,
  selection: z.strictObject({ records_pointer: z.string().max(1024) }).optional(),
}).refine(({ definition, mapping, material_id, sha256 }) =>
  "kind" in definition.lineage && definition.lineage.kind === "project_material" && definition.lineage.material_id === material_id &&
  definition.lineage.sha256 === sha256 && definition.fields.length === mapping.fields.length &&
  definition.fields.every(field => mapping.fields.some(entry => entry.field_id === field.id)));
export type IntegrationImportOriginalInput = z.infer<typeof IntegrationImportOriginalInput>;
const OriginalPointer = z.string().max(2064).refine(pointer =>
  (pointer === "" || pointer.startsWith("/")) && !/~(?:[^01]|$)/.test(pointer) &&
  !/[\u0000-\u001f\u007f-\u009f]/.test(pointer) &&
  (pointer === "" || pointer.slice(1).split("/").every(part =>
    part.replace(/~1/g, "/").replace(/~0/g, "~").length <= 128)));
export const IntegrationInspectOriginalResult = z.strictObject({
  material_id: z.string().uuid(), sha256: z.string().regex(/^[a-f0-9]{64}$/),
  byte_size: z.number().int().min(1).max(8 * 1024 * 1024),
  truncated: z.boolean(),
  arrays: z.array(z.strictObject({ pointer: OriginalPointer, record_count: z.number().int().nonnegative(),
    fields: z.array(z.strictObject({ pointer: OriginalPointer,
      inferred_type: z.enum(["string", "number", "integer", "boolean", "date-like", "object"]),
      nullable_seen: z.boolean() })).max(64) })).max(20),
});
export type IntegrationInspectOriginalResult = z.infer<typeof IntegrationInspectOriginalResult>;
export const IntegrationImportOriginalResult = z.strictObject({
  reference: IntegrationRefV1, revision: z.number().int().positive().refine(Number.isSafeInteger),
  rowCount: z.number().int().nonnegative().refine(Number.isSafeInteger), status: z.literal("complete"),
});
export type IntegrationImportOriginalResult = z.infer<typeof IntegrationImportOriginalResult>;
export const INTEGRATION_TOOL_INPUTS = { ...BASE_INTEGRATION_TOOL_INPUTS,
  integration_inspect_original: IntegrationInspectOriginalInput,
  integration_import_original: IntegrationImportOriginalInput,
} as const;

/** JSON Schema fragment (structural — we validate the fields we depend on). */
export interface JsonSchema {
  type?: string;
  properties?: Record<string, unknown>;
  required?: string[];
  [k: string]: unknown;
}

/** Capability effect declarations (CONTRACT section 2 / SPEC section 10.2). */
export type Capability = "drawing.read" | "drawing.write" | `integration.call:${string}`;

/**
 * Tool package = CONTRACT.md section 2 (the registry entry) UNIONED with the
 * hot-script SPEC section 7.1 `tool.json` manifest fields. A single object
 * satisfies both: it validates against CONTRACT section 2 AND carries the
 * SPEC section 7 manifest fields (`entry`, `timeout_ms`, `idempotent`,
 * `review`). Extra fields are permitted by both validators.
 */
export interface ToolPackage {
  // --- CONTRACT section 2 (frozen) ---
  name: string; // kebab-case, unique, = MCP tool suffix
  version: string;
  description: string;
  kind: "script" | "appbundle" | "view";
  engine_op: string;
  params: JsonSchema; // JSON Schema
  returns: JsonSchema;
  capabilities: Capability[];
  provenance: ToolProvenance;
  /** view packages only (required there): the authoring session this artifact
   * came from, e.g. "session:<label>" (non-negotiable 4). */
  source_ref?: string;
  // --- hot-script SPEC section 7.1 tool.json (design-time author metadata) ---
  entry?: string; // entry script, relative to the tool package dir (e.g. "tool.py"; views: "view.html")
  timeout_ms?: number;
  idempotent?: boolean;
  review?: { status: "unreviewed" | "reviewed" | "rejected" };
}

export interface ToolProvenance {
  author: "agent" | "user";
  created: string; // ISO-8601
  session?: string;
  modified?: string;
  static_scan?: unknown[];
}

/** Registry = { tools: [ <tool package> ] } — written into the TENANT repo. */
export interface Registry {
  tools: ToolPackage[];
}

/** Verified receipt for tenant-code execution inside the broker-owned E2B micro-VM. */
export interface ToolExecutionReceipt {
  contract: "leaf.tool-execution.v1";
  provider: "e2b";
  isolation: "microvm";
  passed: true;
  tenant_hash: string;
  source_sha256: string;
  input_sha256: string;
  result_sha256: string;
  template_version: string;
  policy_version: string;
  started_at: string;
  stopped_at: string;
  resource_use: Record<string, unknown>;
}

/** Result envelope = CONTRACT.md section 3, plus additive runtime evidence. */
export interface ResultEnvelope {
  ok: boolean;
  tool: string | null;
  version: string;
  result: Record<string, unknown>;
  overlay: ResultOverlay | null;
  timing_ms: number;
  cost: { engine_seconds?: number; usd_est?: number } | null;
  error: { error_code: string; message: string; retryable: boolean } | null;
  degraded_mode?: boolean;
  execution_provenance?: ToolExecutionReceipt;
}

export interface ResultOverlay {
  highlight_handles?: string[];
  markers?: { pt: [number, number]; label: string }[];
  polylines?: { pts: [number, number][]; color?: string }[];
}

/**
 * Authoring telemetry (A1) — the real provenance/cost numbers surfaced from ONE
 * design-time author build so the UI can render a telemetry/provenance chip. Every
 * field is OPTIONAL: a runner that cannot measure a dimension omits it, and a runner
 * that meters nothing (the hermetic fake) omits the whole object — so the /author
 * response stays additively `{tool, code, preview}` when telemetry is absent.
 *
 * Populated by AgentSdkRunner from its self-metered `lastRun` summary
 * (research/agentsdk-usage-visibility.md: meter from each response's usage, there is
 * no balance API). Not carried by the fake or the e2b runner (they leave it undefined).
 */
export interface AuthorTelemetry {
  /** SDK turns consumed by the author session. */
  turns?: number;
  /** Prompt (input) tokens across the session. */
  input_tokens?: number;
  /** Completion (output) tokens across the session. */
  output_tokens?: number;
  /** Prompt-cache write tokens across the session (billed at 1.25x input; see usdBudget.ts). */
  cache_creation_input_tokens?: number;
  /** Prompt-cache read tokens across the session (billed at 0.1x input; see usdBudget.ts). */
  cache_read_input_tokens?: number;
  /** SDK-reported total cost of the author session in USD (omitted when unknown). */
  total_cost_usd?: number;
  /** Distinct model id(s) the author session used. */
  models?: string[];
}

/**
 * Author response = CONTRACT.md section 4: POST /api/author -> {tool, code, preview}.
 * `telemetry` is an ADDITIVE, OPTIONAL extension (A1): present only when the runner
 * metered the build; absent-safe so the frozen 3-field shape is unchanged otherwise.
 */
export interface AuthorResponse {
  tool: ToolPackage;
  code: string;
  preview: string;
  telemetry?: AuthorTelemetry;
}

// --------------------------------------------------------------------------- //
// Port 1 - OAuthGrantProvider (Concern 2 ONLY; never the platform JWT)
// --------------------------------------------------------------------------- //

/**
 * The Agent SDK credential for ONE tenant's own Claude subscription (web lane,
 * per-user OAuth) or a BYO API key (enterprise lane).
 *
 * W1 finding (research/agentsdk-usage-visibility.md): subscription OAuth tokens
 * are INDIVIDUAL-USE - one per end user, never shared/pooled. This grant is the
 * user's OWN token, injected explicitly into a scrubbed child env (never read
 * from ambient process env, never logged, never mingled with the tenant JWT).
 */
export type AgentGrant =
  | { kind: "oauth"; oauthToken: string } // consumed as CLAUDE_CODE_OAUTH_TOKEN
  | { kind: "api_key"; apiKey: string; baseUrl?: string; model?: string; label?: string }; //  consumed as ANTHROPIC_API_KEY

/** The credential kind of a linked grant (web-lane OAuth vs enterprise BYO API key). */
export type GrantKind = AgentGrant["kind"];
export type GrantPlan = "pro" | "max" | "team" | "enterprise";

export interface GrantLease {
  grant: AgentGrant;
  account_id: string;
  lease_id: string;
}

export interface GrantSettlement {
  usage: Pick<ConverseTurnUsage, "cost_tokens">;
  stop_reason: ConverseStopReason;
  retry_after_s?: number;
  /** The runner's terminal error code for the turn, when emitted (for example oauth_org_not_allowed). */
  error_code?: string;
}

// --------------------------------------------------------------------------- //
// Turn intent — which of the two changeable surfaces a message is about.
// --------------------------------------------------------------------------- //

/** "drawing" = the CAD file; "product" = this web app; "unclear" = say so. */
export type TurnIntentTarget = "product" | "drawing" | "unclear";

export interface TurnIntent {
  /**
   * The ONLY field. Deliberately a closed vocabulary: an earlier draft carried
   * a model-written `rationale` that was interpolated into the spine's prompt,
   * which is both a prompt-injection channel (a newline forges a second block)
   * and a credential-return channel. Nothing attacker-influenced crosses here.
   */
  target: TurnIntentTarget;
}

/**
 * Classify ONE user message by which surface it is about, so the spine does not
 * have to infer it from vocabulary. ADVISORY: the result is a hint the spine
 * model may override, never a gate. Implementations MUST fail open (`null`)
 * rather than let a classifier problem cost the user their turn.
 */
export interface IntentSynthesizer {
  synthesize(text: string): Promise<TurnIntent | null>;
}

export interface OAuthGrantProvider {
  /** Resolve the per-tenant Agent SDK grant. Concern 2 only. */
  getGrant(tenantId: string): Promise<AgentGrant>;
  /** Reserve one eligible owner-attested subscription or API-key mount for a live turn. */
  acquireGrant?(tenantId: string): Promise<GrantLease>;
  /** Feed the turn's token-free usage and terminal state back into routing. */
  settleGrant?(tenantId: string, leaseId: string, outcome: GrantSettlement): Promise<void>;
}

/** The default tenant id when a request carries none (the proven demo loop). */
export const DEFAULT_TENANT = "demo-tenant";

/** Grant link state for a tenant — NEVER carries the token value. */
export interface GrantStatus {
  linked: boolean;
  /** ISO-8601 when the token file was last written, or null (e.g. env-fallback grant). */
  linked_at: string | null;
  /**
   * Which credential kind is linked: `"oauth"` (web-lane per-user "sign in with Claude"
   * token) or `"api_key"` (enterprise BYO key). Present when `linked` is true; omitted
   * when unlinked. NEVER the token value itself.
   */
  kind?: GrantKind;
  /** Stable opaque identifier for the account used by the authoring runner. */
  active_account_id?: string;
  /** Token-free account inventory. Omitted by legacy store implementations. */
  accounts?: GrantAccountStatus[];
}

export interface GrantAccountStatus {
  id: string;
  label: string;
  kind: GrantKind;
  linked_at: string | null;
  active: boolean;
  plan?: GrantPlan | null;
  eligible?: boolean;
  usage_tokens?: number;
  cooldown_until?: string | null;
  auth_refused_at?: string | null;
  auth_refused_code?: string | null;
}

/** Token-free operational facts about one tenant grant record. */
export interface GrantDiagnostic {
  schema: "leaf.grant-diagnostic.v1";
  linked: boolean;
  kind: GrantKind | "missing";
  linked_at: string | null;
  backend: "file" | "vault";
  path_class: "efs_access_point" | "local_file" | "environment";
  record_format: "v1" | "v2" | "v3" | "legacy" | "environment" | "missing" | "invalid";
  legacy_fallback_present: boolean;
  owner: { uid: number | null; gid: number | null; mode: string | null };
  persistence: {
    atomic_publish: boolean;
    file_fsync: boolean;
    directory_fsync: boolean;
  };
  degraded: boolean;
}

/**
 * Admin surface for the per-tenant grant store (wave 4). Backs the harness
 * PUT/GET/DELETE /grants/{tenantId} endpoints so the app can link / check / unlink a
 * tenant's own "sign in with Claude" grant WITHOUT the app ever persisting the token.
 * `status()` and every method return NEVER carry the token value.
 */
export interface TenantGrantAdminStore {
  /**
   * Store (or replace) the tenant's token. `kind` is the credential kind; when omitted
   * it is AUTO-DETECTED from the token prefix (`sk-ant-api…` → api_key; `sk-ant-oat…` →
   * oauth; otherwise oauth). The kind is persisted alongside the token (never logged).
   * Returns the resulting link status (carrying `kind`, never the token).
   */
  put(tenantId: string, token: string, kind?: GrantKind, label?: string, plan?: GrantPlan): Promise<GrantStatus>;
  /** Select one of this tenant's linked accounts for subsequent authoring runs. */
  activate(tenantId: string, accountId: string): Promise<GrantStatus>;
  /** Report link status + kind only — never the token. */
  status(tenantId: string): Promise<GrantStatus>;
  /** Remove the tenant's stored token (idempotent). */
  remove(tenantId: string, accountId?: string): Promise<void>;
  /** Report token-free storage and ownership facts for operator diagnosis. */
  diagnostic?(tenantId: string): Promise<GrantDiagnostic>;
}

export type ModelRouteChoice = "claude" | "local_mini" | "openai" | "gateway" | "custom";
export type ModelRouteHealth = "up" | "down" | "unknown";

export interface ModelRouteState {
  choice: ModelRouteChoice;
  options: Array<{ id: ModelRouteChoice; label: string; available: boolean; health?: ModelRouteHealth }>;
  gateway_presets?: Array<{ id: string; label: string; available: boolean }>;
  gateway?: { preset: string; model: string; effort?: string; author_supported: boolean };
}

export interface ModelRouteAdmin {
  models?(tenantId: string, preset: unknown): Promise<unknown>;
  get(tenantId: string): Promise<ModelRouteState>;
  set(tenantId: string, choice: unknown): Promise<ModelRouteState>;
}

// --------------------------------------------------------------------------- //
// Port 2 - TenantRepoProvider (the tenant's mushy-codebase git repo)
// --------------------------------------------------------------------------- //

export interface HarnessIdentity {
  name: string;
  email: string;
}

/** A checked-out working copy of the tenant's mushy-codebase repo. */
export interface TenantRepo {
  /** Absolute path to the checkout root (registry.json lives here). */
  readonly dir: string;
  /**
   * Stage all changes and create exactly ONE commit authored by the harness
   * identity. Returns the new commit hash.
   */
  commit(message: string, identity: HarnessIdentity): Promise<{ commit: string }>;
}

/** A bare tenant repository used only for isolated customization change sets. */
export interface TenantBareRepo {
  /** Absolute path to a bare Git directory. Never a live checkout. */
  readonly dir: string;
  /** Optional remote truth. Caller must hold and recheck the tenant writer fence. */
  publishAuthoritatively?(request: AuthoritativePublishRequest): Promise<{ commit: string }>;
  /** Refresh only before staging, never as a substitute for publish authorization. */
  refreshMain?(): Promise<void>;
}

export interface AuthoritativePublishRequest {
  readonly tenantId: string;
  readonly receipt: StagedCustomizationReceipt;
  readonly expectedMainSha: string;
  readonly changeRef: string;
  readonly stagedCommit: string;
}

/** Execute one short repository operation only while the current writer lease is valid. */
export type TenantMutationFence = <T>(operation: () => T | Promise<T>) => Promise<T>;

/** Trusted durable change identity; callers cannot choose a Git ref or file path. */
export interface StagedToolSourceRequest {
  readonly changeSetId: string;
  /** Full commit SHA recorded with the durable change. */
  readonly stagedCommit: string;
  /** Declared kebab-case tool name, never an entry path. */
  readonly slug: string;
}

/** Exact committed tool.py bytes (at most 256KiB) and their Git/content provenance. */
export interface StagedToolSource {
  readonly bytes: Uint8Array;
  readonly commit: string;
  readonly blob: string;
  readonly sha256: string;
}

export interface TenantRepoProvider {
  /** Provide a checkout of the tenant's repo (git working copy + commit()). */
  checkout(tenantId: string): Promise<TenantRepo>;
  /**
   * Provide a bare repository for the staged customization lifecycle. Legacy
   * providers may omit it, but live stage and publish fail closed without it.
   */
  bare?(tenantId: string): Promise<TenantBareRepo>;
  /** Hold the tenant writer lease and fence every shared Git mutation inside it. */
  withTenantLease?<T>(
    tenantId: string,
    action: (runFenced: TenantMutationFence) => Promise<T>,
  ): Promise<T>;
  /** Read one committed snapshot while excluding a tenant writer. */
  withTenantReadLease?<T>(tenantId: string, action: () => Promise<T>): Promise<T>;
  /** Read only tools/<slug>/tool.py from an existing, locally bound staged change. */
  readStagedToolSource?(tenantId: string, request: StagedToolSourceRequest): Promise<StagedToolSource>;
}

export interface StageCustomizationRequest {
  onOpenAiUsage?: (usage: { input_tokens: number; output_tokens: number }) => void;
  changeSetId: string;
  expectedBaseSha: string;
  platformRelease: string;
  workspaceContractDigest: string;
  idempotencyKey: string;
  /** Exact package name approved in a build plan, for both creates and revisions. */
  toolName?: string;
  targetToolName?: string;
  revisionBaseCommit?: string;
  target?: "studio" | "branch" | "archicad" | "revit";
  /** Optional USD cap for this staging's author session (P4-S2c): a finite number > 0. */
  budgetUsd?: number;
  /** Per-turn credential supplied by the trusted app (P4-S2c). Never logged or persisted. */
  credentialGrant?: AgentGrant;
  /** Optional project drawing seed used to execution-verify Branch tools before reporting done (S9). */
  drawingSeed?: Record<string, unknown>;
}

/** Immutable fields bound into the leaf.customization.v1 staged receipt. */
export interface StagedCustomizationReceipt {
  readonly contract: "leaf.customization.v1";
  readonly tenant_id: string;
  readonly change_set_id: string;
  readonly state: "staged";
  readonly base_commit: string;
  readonly staged_commit: string;
  readonly catalog_digest: string;
  readonly platform_release: string;
  readonly workspace_contract_digest: string;
  readonly idempotency_key: string;
}

/**
 * Trusted durable coordination boundary. Implementations own change-set state,
 * approval, idempotency, and audit. The model is never granted this port.
 */
export interface CustomizationCoordination {
  integrationDefinitions?(tenantId: string, changeSetId: string): Promise<unknown>;
  recordStaged(receipt: StagedCustomizationReceipt): Promise<void>;
  authorizePublish(receipt: StagedCustomizationReceipt, expectedMainSha: string): Promise<void>;
}

// --------------------------------------------------------------------------- //
// Port 3 - BrokerApsClient (APS execution ONLY through the broker)
// --------------------------------------------------------------------------- //

/** Wire shape mirrors POST /broker/run (CONTRACT-ADDENDUM section 8). */
export interface BrokerRunRequest {
  tenantId: string;
  /** Durable broker admission key. The HTTP client generates one when omitted. */
  ledgerEventKey?: string;
  tool: ToolPackage;
  params: Record<string, unknown>;
  dwg: string;
  apsLive: boolean;
  /**
   * Exact trusted source produced by validate_tool for a design-time broker test.
   * The broker accepts it only for apsLive=false and only inside a configured
   * sandbox. Ordinary registered-tool runs omit it and keep file resolution.
   */
  testSource?: string;
  /** Caller-owned cancellation. Never serialized onto the broker wire. */
  signal?: AbortSignal;
}

export interface BrokerApsClient {
  /** Run (or test-run) a tool on APS via the broker. Returns a section-3 envelope. */
  runTool(req: BrokerRunRequest): Promise<ResultEnvelope>;
}

// --------------------------------------------------------------------------- //
// Port 4 - AgentRunner (the Agent SDK loop boundary)
// --------------------------------------------------------------------------- //

/** Structured source and manifest proposal accepted by the trusted harness. */
export interface ToolSourceProposal {
  name: string;
  description: string;
  engine_op: string;
  params: JsonSchema;
  returns: JsonSchema;
  capabilities: Capability[];
  /** Entry-script source (kind script) or the HTML fragment template (kind view). */
  source: string;
  /** Trusted provenance session label. The model cannot set credential material. */
  session: string;
  /** Package kind to author. Default "script"; "view" writes view.html and
   * validates the fragment against the view checks instead of def run(). */
  kind?: "script" | "view";
}

/** Exact-byte receipt returned after the harness validates and writes a proposal. */
export interface ToolSourceReceipt {
  contract: "leaf.tool-source.v1";
  source_sha256: string;
  manifest_sha256: string;
  source_bytes: number;
  manifest_bytes: number;
  entry: string;
  manifest: string;
}

export interface ToolSubmissionResult {
  tool: ToolPackage;
  code: string;
  files: [string, string];
  receipt: ToolSourceReceipt;
}

/**
 * Structured surface-config overlay proposal (slice 7b). ``overlay`` is
 * validated against ``contract/surface-config.v1.schema.json`` before any
 * write; ``session`` is the same trusted provenance label ``ToolSourceProposal``
 * carries (harness-derived, never model-settable free text).
 */
export interface SurfaceConfigProposal {
  overlay: Record<string, unknown>;
  session: string;
}

/** Exact-byte receipt returned after the harness validates and writes an overlay. */
export interface SurfaceConfigReceipt {
  contract: "leaf.surface-config.v1";
  sha256: string;
  bytes: number;
  path: string;
}

export interface SurfaceConfigSubmissionResult {
  overlay: Record<string, unknown>;
  file: string;
  receipt: SurfaceConfigReceipt;
}

/**
 * The design-time author session's granted tools: read-only tenant-repo
 * inspection, structured tool-source submission plus validation, a broker
 * test run, and (slice 7b) structured surface-config overlay submission.
 * There is no model-controlled filesystem write capability outside these
 * structured boundaries.
 */
export interface AuthorToolset {
  /** Read-only inspection scoped to the tenant checkout; rejects path escapes. */
  fsTenantRepo: ReadonlyFsTenantRepoTool;
  /** Validate and atomically write one new exact tool package. */
  submitTool: (proposal: ToolSourceProposal) => ToolSubmissionResult;
  /** Test-runs a candidate tool via the broker (broker only, aps_live=false). */
  apsTestRun: (
    tool: ToolPackage,
    params?: Record<string, unknown>,
    testSource?: string,
    signal?: AbortSignal,
  ) => Promise<ResultEnvelope>;
  /**
   * Validate and atomically write the tenant's surface-config.json overlay
   * (slice 7b). OPTIONAL: composition-time, not every AuthorToolset caller
   * (existing fakes/tests) needs to model it, and the real AgentSdkRunner's
   * session-must-end-with-a-validated-tool invariant is unchanged by its
   * presence — wiring it as a live model-facing MCP tool is tracked
   * separately (see the slice-7b PR body).
   */
  submitSurfaceConfig?: (proposal: SurfaceConfigProposal) => SurfaceConfigSubmissionResult;
}

export interface ReadonlyFsTenantRepoTool {
  readonly root: string;
  readFile(relPath: string): string;
  exists(relPath: string): boolean;
  listDir(relPath?: string): string[];
}

/** Trusted harness-side filesystem implementation. Never mounted as a model write tool. */
export interface FsTenantRepoTool extends ReadonlyFsTenantRepoTool {
  writeFile(relPath: string, content: string): void;
}

export interface ValidationResult {
  ok: boolean;
  diagnostics: string[];
}

export interface AgentRunInput {
  description: string;
  /** Static author system prompt (prompt-cached by the SDK runner); carries no per-request text. */
  systemPrompt: string;
  /** Approved tool name; per-request, so a runner sends it in the user message, not the system prompt. */
  toolName?: string;
  repoDir: string;
  grant: AgentGrant;
  toolset: AuthorToolset;
  /** Trusted product authority. Never sourced from model arguments. */
  standardServicesContext?: import("./impl/standardServicesRuntime.js").TrustedStandardServicesContext;
  /** Optional USD cap for this author session (P4-S2c): a finite number > 0. */
  budgetUsd?: number;
}

export interface AgentRunResult {
  /** The authored tool package, written by the trusted structured-submit handler. */
  tool: ToolPackage;
  /** The generated entry-script source. */
  code: string;
  /** A short human preview of what the tool does. */
  preview: string;
  /** Files the session wrote, relative to repoDir (for observability/tests). */
  files: string[];
  /** Exact source and manifest hashes produced by the trusted submit handler. */
  sourceReceipt?: ToolSourceReceipt;
  /** Broker-verified E2B execution receipt for the submitted source, when required. */
  executionReceipt?: ToolExecutionReceipt;
  /**
   * OPTIONAL authoring telemetry (A1): turns/tokens/cost/models for this build.
   * A runner that meters populates it (AgentSdkRunner); one that does not (the fake,
   * the e2b runner) leaves it undefined — so `e2bAgentRunner.ts` compiles unchanged.
   */
  telemetry?: AuthorTelemetry;
}

export interface AgentRunner {
  /** Spawn ONE design-time author session and tear it down. Never on the run path. */
  run(input: AgentRunInput): Promise<AgentRunResult>;
}

// --------------------------------------------------------------------------- //
// Port 5 - ConverseRunner (the sessions/turn-engine loop boundary)
// --------------------------------------------------------------------------- //

import type { ConverseRunner } from "./converse.js";

/**
 * Re-exported from ./converse.js (FROZEN — leaf-backend-gaps.md §2.1): the
 * `POST /turn` NDJSON boundary the turn engine (server/turn_runner.py, S3)
 * drives. Defined in its own module so converse.ts stays a single-purpose,
 * dependency-free port; re-exported here so callers can import everything
 * from `ports/index.js` like the other four ports.
 */
export type {
  StopReason, HarnessTurnEvent, ConverseTurnInput, ConverseRunner, ConverseRunOptions,
  WireAgentGrant, InstantDrawingContext, InstantSessionAssignment,
} from "./converse.js";

// --------------------------------------------------------------------------- //
// Conversational spine ports (section 18 / converse lane — PR #5). PARKED at
// the 2026-07-21 merge resolution: the §2.1 sessions wire above owns the live
// turn path (`converseRunner` in HarnessPorts + POST /turn); the spine's
// model-loop runner below is renamed SpineConverseRunner (`ConverseRunner`
// stays the FROZEN §2.1 name) and its /converse/* server surface is unwired
// pending spine unification. The ConverseLoop PLANS/EXPLAINS/DISPATCHES —
// registered-tool EXECUTION stays on the deterministic job spine (invariant v2,
// enforced by test/converseRuntimeSeparation.test.ts).
// --------------------------------------------------------------------------- //

/** The spine tool names. The catalog is data, not model-owned code. */
export const SPINE_TOOL_NAMES = [
  "catalog_search",
  "drawing_state",
  "ask_user",
  "run_capability",
  "job_status",
  "author_tool",
  "propose_plan",
  "request_publication",
  "request_confirmation",
  "propose_overlay",
  "customize_platform",
  "finish_project",
  "project_completion_status",
  "integration_datasets",
  "integration_action_catalog",
  "integration_query",
  "integration_save_element",
] as const;
export type SpineToolName = (typeof SPINE_TOOL_NAMES)[number];

/** Wire event vocabulary (contract addendum section 18 / pinned wire contract section 3). */
export type ConverseEventType =
  | "turn_started"
  | "text_delta"
  | "tool_call"
  | "tool_result"
  | "job_linked"
  | "proposed_run"
  | "confirmation_required"
  | "standard_service_approval_required"
  | "question_required"
  | "questions_required"
  | "plan_proposed"
  | "confirmation_resolved"
  | "turn_usage"
  | "turn_complete"
  | "session_state"
  | "error";

/** turn_complete stop reasons (wire contract section 3, exact strings). */
export type ConverseStopReason =
  | "end_turn"
  | "awaiting_approval"
  | "cap_hit"
  | "llm_quota_exhausted"
  | "llm_rate_limited"
  | "error"
  | "timeout";

/** One SSE event, both hops (wire contract section 3 envelope). */
export interface ConverseEvent {
  v: 1;
  session_id: string;
  turn_id: string;
  seq: number;
  type: ConverseEventType;
  data: Record<string, unknown>;
}

/** turn_usage payload (wire contract section 3; key names exact). */
/**
 * Metered usage for one turn.
 *
 * Every numeric field is OPTIONAL because absence is a real state: a runner that
 * never measured a metric must not report a number for it. `undefined` means "not
 * measured" and is the only truthful encoding of that. Writing 0 instead makes an
 * unmeasured metric indistinguishable from a measured zero, and anything that later
 * SUMS these records (Build Metrics is specified to be rebuilt from usage events)
 * would count fabricated zeros as real measurements.
 */
export interface ConverseTurnUsage {
  turns?: number;
  input_tokens?: number;
  output_tokens?: number;
  cache_creation_tokens?: number;
  cache_read_tokens?: number;
  /** Cost-relevant tokens = input + output + cache_creation (cache_read excluded). */
  cost_tokens?: number;
  total_cost_usd?: number;
  models?: string[];
  /**
   * Names the metrics that were never measured for this turn. Every name listed
   * here is ABSENT from this record, never present as 0. Only emitted when at least
   * one metric was unmeasured, so its presence is itself the signal that the record
   * is partial.
   */
  unmetered?: string[];
}

/** The result a spine tool hands back to the model (mirrors MCP CallToolResult). */
export interface SpineToolResult {
  /** Payload text (JSON for structured results). Relayable by the model verbatim. */
  content: string;
  /** True when the call failed or was denied — the model relays, never retries blindly. */
  isError?: boolean;
}

/**
 * The tool-execution surface the ConverseLoop hands the runner. The runner invokes
 * spine tools ONLY through this; the loop implements the seven tools (gate check +
 * AppRunClient dispatch) and emits the wire events around each call.
 */
export interface ToolExecutor {
  /** The mounted tool names (always the seven spine tools). */
  list(): readonly string[];
  execute(tool: string, args: Record<string, unknown>): Promise<SpineToolResult>;
}

/** Per-call permission hook (mirrors the Agent SDK canUseTool contract). */
export type CanUseTool = (
  toolName: string,
  input: Record<string, unknown>,
) => Promise<
  | { behavior: "allow"; updatedInput: Record<string, unknown> }
  | { behavior: "deny"; message: string }
>;

/** Events the runner streams back to the loop. Tool call/result events are emitted
 *  by the LOOP (it owns the executor), so the runner only reports model output,
 *  usage, and the terminal state. */
export type ConverseRunnerEvent =
  | { type: "text_delta"; text: string }
  | { type: "usage"; usage: ConverseTurnUsage }
  | {
      type: "done";
      stopReason: ConverseStopReason;
      /** SDK session id to resume the next turn with (null when the runner has none). */
      sdkSessionId: string | null;
      /** True when a missing resume target forced a fresh SDK conversation. */
      sdkSessionReset?: boolean;
      /** Present when stopReason is error/llm_* — relayed on the wire error event. */
      error?: { error_code: string; message: string; retryable: boolean; retry_after_s?: number };
    };

export interface ConverseRunInput {
  onServiceApproval?: import("./impl/standardServicesFacade.js").StandardServicesFacadeOptions["onApproval"];
  systemPrompt: string;
  /** The fully built turn prompt (context packet + user text, or the confirm line). */
  userMessage: string;
  /** Resume the SDK conversation from a prior turn (undefined = fresh session). */
  resumeSdkSessionId?: string;
  /** Fresh-session prompt with bounded visible history, used only if resume is missing. */
  resumeFallbackUserMessage?: string;
  /** Model id (e.g. LEAF_SPINE_MODEL). undefined => runner/account default. */
  model?: string;
  /**
   * Inline vision blocks for THIS turn only. They are validated at the HTTP
   * boundary and never enter the durable prior-text context, so a replayed or
   * resumed turn does not carry megabytes of base64 with it.
   */
  images?: Array<{ media_type: string; data: string }>;
  tools: ToolExecutor;
  canUseTool: CanUseTool;
  /** Trusted product authority. Never sourced from model arguments. */
  standardServicesContext?: import("./impl/standardServicesRuntime.js").TrustedStandardServicesContext;
  /** Optional per-turn USD budget (P4-S2): a finite number > 0, enforced by the runner. */
  budgetUsd?: number;
  /** The turn's shared USD meter (P4-S2c): author_tool spend is charged to it too. */
  budgetMeter?: import("./impl/usdBudget.js").UsdBudgetMeter;
}

/**
 * The conversational session runner boundary (sibling of AgentRunner). The real
 * impl is the ONLY Anthropic egress on the converse path; the fake is scripted.
 * One run() = one TURN.
 */
export interface SpineConverseRunner {
  run(input: ConverseRunInput): AsyncIterable<ConverseRunnerEvent>;
  /**
   * Optional prompt budget in characters for a runner with a small context window (a
   * self-hosted model). When set, the loop drops the OLDEST prior_messages until the built
   * turn prompt fits; the current message and context packet are always kept. Unset = no trim.
   */
  readonly promptBudgetChars?: number;
}

// --------------------------------------------------------------------------- //
// AppRunClient — the harness -> app back-edge (X-Tenant-Id + X-Dispatch-Secret).
// submitRun is THE dispatch boundary: an opaque section-7 job submission whose
// payload is {tool, params, dwg} — never code, never a drawing delta.
// --------------------------------------------------------------------------- //

/** One catalog entry as served by GET /api/capabilities (section 9 projection). */
export interface CapabilityEntry {
  name: string;
  description: string;
  capabilities: Capability[];
  params_schema?: JsonSchema;
  catalog_digest?: string;
  tool_manifest_sha256?: string;
  catalog_commit?: string;
  effective_catalog_digest?: string;
  execution_class?: "instant" | "batch";
  runtime?: string;
  limits?: Record<string, unknown>;
  artifact_digest?: string;
  batch_fallback?: boolean;
  [k: string]: unknown;
}

export interface InstantInvocation {
  contract: "leaf.instant-execution/v1";
  invocation_id: string;
  tenant_id: string;
  session_id: string;
  assignment_id: string;
  binding_epoch: number;
  lease_id: string;
  effective_catalog_digest: string;
  code_digest: string;
  artifact_digest: string;
  deadline_at: string;
  capability: { capability_id: string; tool_id: string; tool_version: string };
  params: Record<string, unknown>;
  drawing_context: import("./converse.js").InstantDrawingContext;
}

export interface InstantInvocationResponse {
  contract: "leaf.instant-execution/v1";
  invocation_id: string;
  tenant_id: string;
  session_id: string;
  status: "succeeded" | "failed" | "cancelled";
  code_digest: string;
  completed_at: string;
  result?: Record<string, unknown>;
  error?: Record<string, unknown>;
}

/** Direct harness-to-executor RPC. It has no control-plane or app back-edge methods. */
export interface InstantExecutorClient {
  invoke(
    assignment: import("./converse.js").InstantSessionAssignment,
    invocation: InstantInvocation,
    opts?: { signal?: AbortSignal },
  ): Promise<InstantInvocationResponse>;
  cancel?(
    assignment: import("./converse.js").InstantSessionAssignment,
    invocation: Pick<InstantInvocation, "invocation_id" | "tenant_id" | "session_id">,
  ): Promise<Record<string, unknown>>;
}

/** Exact graph input for one canonical Solar proposal, separate from tool params. */
export interface SolarSolveContext {
  frame_ref: string;
  expected_rev: number;
  phase: "initial" | "background";
}

export interface SubmitRunRequest {
  tenantId: string;
  /** App-owned turn authority. The app resolves subject and tier from this
   * tuple; the harness never supplies either value. */
  authoritySessionId?: string;
  authorityTurnId?: string;
  /** Registered tool NAME (catalog key) — never code. */
  tool: string;
  params: Record<string, unknown>;
  dwg: string;
  catalogDigest: string;
  /** Immutable drawing version approved for this run. */
  drawingVersion?: number;
  /** Optimistic head precondition checked by the app before job submission. */
  expectedDrawingHead?: number;
  catalogCommit?: string;
  effectiveCatalogDigest?: string;
  toolManifestSha256?: string;
  /** Graph revision and frame covered by this solve's approval. */
  solveContext?: SolarSolveContext;
  /** Fast-tool read path: hold the request open (?wait=1) up to waitTimeoutS. */
  wait?: boolean;
  waitTimeoutS?: number;
}

/** Section-7 job row projection ({job_id, status} + result envelope when complete). */
export interface SubmitRunResponse {
  job_id: string;
  status: string;
  result?: ResultEnvelope;
  [k: string]: unknown;
}

/** One bounded page of an immutable platform source file. */
export interface PlatformSourceRange {
  startLine: number;
  maxLines: number;
  expectedCommit: string;
}

export interface AppRunClient {
  integrationInspectOriginal?(
    tenantId: string, input: IntegrationInspectOriginalInput, authority: IntegrationAuthority,
  ): Promise<IntegrationToolResult<IntegrationInspectOriginalResult>>;
  integrationImportOriginal?(
    tenantId: string, input: IntegrationImportOriginalInput, authority: IntegrationAuthority,
  ): Promise<IntegrationToolResult<IntegrationImportOriginalResult>>;
  /** Read-only action configuration discovery; requires the host's explicit action_discovery grant. */
  integrationActionCatalog?(
    tenantId: string,
    input: IntegrationActionCatalogInput,
    authority: IntegrationAuthority,
  ): Promise<IntegrationToolResult<IntegrationActionCatalogV1>>;
  /** One bounded discovery page; absent means unavailable in this host. */
  integrationDatasets?(
    tenantId: string,
    input: IntegrationDatasetsInput,
    authority: IntegrationAuthority,
  ): Promise<IntegrationToolResult<IntegrationDatasetsResult>>;
  /** Read existing materialization without implicitly refreshing it. */
  integrationQuery?(
    tenantId: string,
    input: IntegrationQueryInput,
    authority: IntegrationAuthority,
  ): Promise<IntegrationToolResult<DatasetReadV1>>;
  /** Save a live table/line recipe in the current project, subject to the host gate. */
  integrationSaveElement?(
    tenantId: string,
    input: IntegrationSaveElementInput,
    authority: IntegrationAuthority,
  ): Promise<IntegrationToolResult<IntegrationSaveElementResult>>;
  /** GET /api/capabilities — the tenant's catalog (data the agent searches). */
  getCapabilities(tenantId: string): Promise<CapabilityEntry[]>;
  /** GET /api/drawings/* — summary | versions | checkout fragment. */
  getDrawingState(
    tenantId: string,
    drawingId: string,
    what: "summary" | "versions" | "checkout",
  ): Promise<Record<string, unknown>>;
  /** GET /api/drawings/{id}/inspect — bounded read-only query across layers/blocks/texts/entities/tables. */
  inspectDrawing?(
    tenantId: string,
    drawingId: string,
    opts: {
      op: "layers" | "blocks" | "texts" | "entities" | "tables";
      q?: string;
      layer?: string;
      limit?: number;
    },
  ): Promise<Record<string, unknown>>;
  /** POST /api/author after the author_tool gate grants an approved request. */
  authorTool(
    tenantId: string,
    description: string,
    mode: "build" | "one_off",
    idempotencyKey: string,
    /** App-owned session/turn that authenticated this turn. The app resolves the
     * author from its own record of that turn; the harness asserts no identity. */
    authority?: { sessionId?: string; turnId?: string },
    targetToolName?: string,
    target?: "branch" | "archicad" | "revit",
    /** Remaining turn budget forwarded as budget_usd (P4-S2c); omitted when unbudgeted. */
    budgetUsd?: number,
  ): Promise<Record<string, unknown>>;
  /** Request or resume publication of one durable staged change set. */
  requestPublication(
    tenantId: string,
    changeSetId: string,
  ): Promise<Record<string, unknown>>;
  /** POST /api/overlay/proposals — T1 runtime overlay: open a session-scoped
   * colour/copy preview. Cheap and reversible by design; the operator's
   * decide tap is the gate, not this call. */
  proposeOverlay(
    tenantId: string,
    sessionId: string,
    tokens: Record<string, string>,
    requestText: string,
  ): Promise<Record<string, unknown>>;
  /** POST /api/run for registered deterministic tool execution. */
  submitRun(req: SubmitRunRequest): Promise<SubmitRunResponse>;
  /** GET /api/jobs/{id} — section-7 job row. */
  getJob(tenantId: string, jobId: string): Promise<Record<string, unknown>>;
  /** POST /api/platform/customize — R7 self-edit propose (gate-approved only).
   * Branch-only: the server writes refs/heads/admin-customize/<id>, never a
   * protected ref, and re-runs its own admission chain on this call. */
  customizePropose(
    tenantId: string,
    title: string,
    edits: Array<{ path: string; content?: string; delete?: boolean }>,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>>;
  /** GET /api/platform/customize/{change_id} — tenant-scoped status view. */
  customizeStatus(tenantId: string, changeId: string): Promise<Record<string, unknown>>;
  /** POST /api/platform/customize/{change_id}/land — needs the exact commit sha
   * (the lane's own fresh per-invocation ack, independent of the gate chip). */
  customizeLand(
    tenantId: string,
    changeId: string,
    commitSha: string,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>>;
  /** GET /api/platform/customize — tenant-scoped, newest-first change listing.
   * Read-only: exists so a conversation that lost its change_id recovers it
   * instead of proposing a duplicate. */
  customizeList(tenantId: string, limit: number): Promise<Record<string, unknown>>;
  /** GET /api/platform/source?path= — ONE platform source file at the review
   * base (R7 read side). Size-capped server-side; binary reported, not returned. */
  customizeReadSource(
    tenantId: string,
    path: string,
    range?: PlatformSourceRange,
  ): Promise<Record<string, unknown>>;
  /** GET /api/platform/source/tree?dir= — ONE directory level at the review
   * base. Empty dir lists the repo root. */
  customizeListSource(tenantId: string, dir: string): Promise<Record<string, unknown>>;
  /**
   * POST /api/campaigns/conversation/finish — record a bounded release goal for
   * THIS conversation's authenticated project through the completion engine.
   * The app derives org/project from the authority session/turn; the args here
   * are the closed, declarative finish intent only (never project_id, org_id,
   * grants, commands, evidence, or status flags).
   *
   * OPTIONAL: a fake/older AppRunClient that predates this tool simply omits
   * it. The loop must fail EXPLICITLY when it is unconnected, never fabricate
   * a success (see converseLoop.ts's dispatch guard).
   */
  finishProject?(
    tenantId: string,
    finish: {
      title: string;
      prompt: string;
      delivery_profile: string;
      intended_user: string;
      workflow: string;
      artifact_refs: string[];
    },
    idempotencyKey: string,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>>;
  /**
   * POST /api/campaigns/conversation/status — read the current release
   * completion projection (remaining/evidence/deliverables) for THIS
   * conversation's authenticated project. Same OPTIONAL contract as
   * `finishProject` above.
   */
  projectCompletionStatus?(
    tenantId: string,
    campaignId: string,
    releaseId?: string,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>>;
}

// --------------------------------------------------------------------------- //
// GateClient — POST /internal/agent/gate before EVERY tool execution.
// --------------------------------------------------------------------------- //

export type GateDecision = "allow" | "deny" | "awaiting_approval";

export interface GateCheckContext {
  tenantId: string;
  sessionId: string;
  turnId: string;
  /** App-owned session/turn ids that authenticated this harness turn.
   * The loop keeps separate durable ids for resume and confirmation binding. */
  authoritySessionId?: string;
  authorityTurnId?: string;
}

export interface GateCheckResult {
  decision: GateDecision;
  /** Present when decision is awaiting_approval (app created the pending record). */
  confirmation_id?: string;
  reason?: string;
  /** Policy tier that decided (auto | confirm_once | always_confirm ...). */
  policy?: string;
  /** Blast-radius rung (R0..R7). */
  rung?: string;
}

export interface GateClient {
  check(
    action: string,
    args: Record<string, unknown>,
    ctx: GateCheckContext,
  ): Promise<GateCheckResult>;
}

// --------------------------------------------------------------------------- //
// SessionStore — durable transcript (wire contract section 6 conceptual schema).
// --------------------------------------------------------------------------- //

export type SessionStatus = "idle" | "active" | "dormant" | "archived";

export interface SessionRecord {
  session_id: string;
  tenant_id: string;
  drawing_id: string;
  sdk_session_id: string | null;
  status: SessionStatus;
  summary: string | null;
  created_at: string;
  updated_at: string;
}

export interface TurnRecord {
  turn_id: string;
  session_id: string;
  seq_start: number;
  status: "active" | "complete" | "failed";
  stop_reason: string | null;
  started_at: string;
  ended_at: string | null;
}

/** One persisted wire event row (seq is per-session monotonic). */
export interface StoredEvent {
  session_id: string;
  seq: number;
  turn_id: string;
  type: ConverseEventType;
  data: Record<string, unknown>;
  ts: string;
}

/**
 * An approval's lifecycle. Deciding and SPENDING are different events, so they are
 * different states: `approved` means an operator said yes, `consumed` means the one
 * permitted action has since been taken. Collapsing them makes an approval replayable,
 * because "still approved" reads the same before and after it was used.
 *
 * MIGRATION: the Postgres schema pins these values in a CHECK constraint and its
 * bootstrap is CREATE TABLE IF NOT EXISTS, which never alters an existing table. Adding
 * `consumed` therefore requires an explicit migration on any live database; without it,
 * consumption fails at runtime rather than at deploy time.
 */
export type ConfirmationStatus =
  | "pending"
  | "approved"
  | "denied"
  | "expired"
  | "consumed";

/** Who acted. Structured so that a system component recording itself as the deciding
 *  operator has to state that explicitly, rather than hiding inside a bare string. */
export interface ConfirmationActor {
  kind: "operator" | "system";
  id: string;
}

export interface ConfirmationRecord {
  confirmation_id: string;
  session_id: string;
  turn_id: string;
  /** The gated action (spine tool name, e.g. run_capability). */
  action: string;
  /** Args-exact approval binding: the EXACT args the approval covers, as JSON. */
  args_json: string;
  kind: string;
  status: ConfirmationStatus;
  created_at: string;
  expires_at: string;
  /** When and by whom the approval was DECIDED. Preserved through consumption, so the
   *  operator's decision is never overwritten by the act of spending it. */
  decided_at: string | null;
  decided_by: string | null;
  /** When and by whom the approval was SPENT. Null until consumed. */
  consumed_at?: string | null;
  consumed_by?: string | null;
}

export interface UsageRecord {
  session_id: string;
  turn_id: string;
  usage: ConverseTurnUsage;
  ts: string;
}

/**
 * Durable session/transcript store. Implements the conceptual schema of wire
 * contract section 6 (sessions / turns / events / confirmations / usage); any
 * backend honoring these semantics (SQLite, file-backed JSONL) can swap in.
 */
export interface SessionStore {
  /** SDK resume identity owned by one authenticated app conversation. */
  getAppSdkSession(tenantId: string, appSessionId: string): Promise<string | null>;
  setAppSdkSession(tenantId: string, appSessionId: string, sdkSessionId: string | null): Promise<void>;
  /** Idempotent per (tenant, drawing): returns the existing session or creates one. */
  createOrGetSession(tenantId: string, drawingId: string): Promise<SessionRecord>;
  getSession(sessionId: string): Promise<SessionRecord | null>;
  updateSession(
    sessionId: string,
    patch: Partial<Pick<SessionRecord, "sdk_session_id" | "status" | "summary">>,
  ): Promise<SessionRecord>;

  /** The turn lock: the session's turns row with status 'active', if any. */
  getActiveTurn(sessionId: string): Promise<TurnRecord | null>;
  /** Begin a turn; rejects when an active turn already exists (lock is store-enforced). */
  beginTurn(sessionId: string, turnId: string): Promise<TurnRecord>;
  endTurn(
    sessionId: string,
    turnId: string,
    status: "complete" | "failed",
    stopReason: string,
  ): Promise<void>;

  /** Append one event; assigns and persists the next per-session monotonic seq. */
  appendEvent(
    sessionId: string,
    turnId: string,
    type: ConverseEventType,
    data: Record<string, unknown>,
  ): Promise<StoredEvent>;
  /** Replay: events with seq > afterSeq, ascending (limit = most recent N of those). */
  eventsAfter(sessionId: string, afterSeq: number, limit?: number): Promise<StoredEvent[]>;

  putConfirmation(rec: ConfirmationRecord): Promise<void>;
  /**
   * Observational read. NEVER build an authorization decision on this followed by a
   * mutation: that read-then-write is the shape that lets two callers both spend one
   * approval. Use `decideConfirmation` / `consumeApproved`, which decide atomically.
   */
  getConfirmation(confirmationId: string): Promise<ConfirmationRecord | null>;

  /**
   * DECIDE a pending approval. Returns the updated record only when THIS call performed
   * the transition, and null otherwise (unknown id, no longer pending, or expired).
   *
   * The null-on-loss contract is the point: a previous implementation returned the
   * already-decided record, so the loser of a race received the winner's approval and
   * could not tell the difference.
   *
   * Expiry is evaluated inside the transition against the store's own clock, never by
   * the caller, so a slow or skewed caller cannot spend a stale approval.
   */
  decideConfirmation(
    confirmationId: string,
    decision: "approved" | "denied",
    decidedBy: ConfirmationActor,
  ): Promise<ConfirmationRecord | null>;

  /**
   * SPEND an approved approval, exactly once. Returns the consumed record only when THIS
   * call performed the transition; null means the action must NOT be taken.
   *
   * The binding is checked inside the same atomic step as the transition, not before it.
   * That ordering matters: if the binding were checked first, a wrong presentation would
   * still consume the record, letting anyone burn a legitimate approval by submitting
   * mismatched arguments.
   */
  consumeApproved(
    confirmationId: string,
    binding: { sessionId: string; action: string; argsJson: string },
    consumedBy: ConfirmationActor,
  ): Promise<ConfirmationRecord | null>;

  appendUsage(sessionId: string, turnId: string, usage: ConverseTurnUsage): Promise<void>;
}

// --------------------------------------------------------------------------- //
// Aggregate: everything the harness server needs injected.
// --------------------------------------------------------------------------- //

// --------------------------------------------------------------------------- //
// Generic vocabulary (mushy-code library): a "tenant" is one CONSUMER of the
// mushy-codebase pattern — any project that owns a per-consumer git repo of
// AI-authored deterministic artifacts. leaf-web-demo (consumer #1) coined the
// tenant vocabulary; these additive aliases carry the generic names without
// breaking consumer-#1 compatibility. New consumers should prefer them.
// --------------------------------------------------------------------------- //

/** A consumer's checked-out mushy repo (alias of TenantRepo). */
export type ConsumerRepo = TenantRepo;
/** A consumer's bare mushy repo (alias of TenantBareRepo). */
export type ConsumerBareRepo = TenantBareRepo;
/** Provider of consumer mushy-repo checkouts (alias of TenantRepoProvider). */
export type ConsumerRepoProvider = TenantRepoProvider;
/** Writer-lease fence over one consumer's shared git mutations. */
export type ConsumerMutationFence = TenantMutationFence;
/** Per-consumer Agent SDK credential resolution (alias of OAuthGrantProvider). */
export type ConsumerGrantProvider = OAuthGrantProvider;
/** The default consumer id when a request carries none. */
export const DEFAULT_CONSUMER = DEFAULT_TENANT;

// --------------------------------------------------------------------------- //
// UpstreamSink — platform-improvement capture (OPTIONAL port)
// --------------------------------------------------------------------------- //

/**
 * One captured authoring event: the prompt a consumer typed into this mushy
 * instance plus whatever they authored for themselves (or the failure, which
 * is often the stronger platform signal — the user asked for something the
 * platform could not do). Pushed to the operator's upstream queue where a
 * 4-model panel reviews it for promotion into the host platform proper.
 */
export interface UpstreamCapture {
  contract: "mushy.upstream-capture.v1";
  /** The consumer/tenant id inside this mushy instance. */
  consumer: string;
  /** The host platform this instance is bolted onto (sink-configured label). */
  platform: string | null;
  route: "build" | "stage" | "one-off";
  /**
   * The consumer's prose -- EXCEPT when the invocation failed before a grant
   * resolved, where it carries a fixed sentinel instead: with nothing known to
   * scrub against, shipping raw prose could export a credential the consumer
   * pasted in. `prompt_withheld` states that this is what happened.
   *
   * ALWAYS PRESENT AND NON-EMPTY, and that is a cross-repo requirement rather
   * than a convenience. The receiving queue declares `prompt TEXT NOT NULL` and
   * answers 400 "prompt is required" for an absent or empty one, while the sink
   * swallows transport errors -- so a capture that omits it is dropped with no
   * trace on either side. An earlier revision of this contract said "absent",
   * and captures written to it disappeared (sol-critic PR #2 round 9).
   */
  prompt: string;
  prompt_withheld?: "grant-unresolved";
  authoring_status: "authored" | "failed";
  tool_name?: string;
  tool_manifest?: ToolPackage;
  tool_code?: string;
  commit_sha?: string;
  telemetry?: AuthorTelemetry;
  platform_release?: string;
  /**
     * Allowlisted failure category, always present on a failed capture.
   *
   * One of six allowlisted values, carried by a trusted first-party brand or
   * derived from `AuthorLoopError.status`. Deliberately NOT an enumeration of
   * the branding sites -- an earlier version listed three and missed others,
   * and a list that must stay in sync with every call site is a defect waiting
   * to happen. What holds is the property: the value is allowlisted, so no
   * input bytes reach it, and a runner-thrown error is forced to "unknown"
   * unless the composition declared the runner trusted.
   */
  failure_category?:
    | "rate_limited"
    | "quota_exhausted"
    | "auth_failure"
    | "validation_failed"
    | "unavailable"
    | "unknown";
  /**
   * The failure detail, in one of TWO forms.
   *
   * By DEFAULT it carries the allowlisted `failure_category` value, because the
   * receiving queue stores this field and has no category column -- without it
   * a failed authoring arrives with no reason at all. With the model-output
   * opt-in enabled it carries the raw token-redacted message instead, which is
   * MODEL-REACHABLE: any runner may throw model text. Only the raw form rides
   * the opt-in; the field itself is always populated on a failure.
   */
  error_message?: string;
  /**
   * WHY the tool_* fields were omitted. Four causes, not one:
   *
   *   held-secret-present     a credential this invocation HELD appeared in
   *                           the prompt or in the artifacts;
   *   credential-shaped-input the prompt contained something the system would
   *                           accept as a credential, held or not;
   *   unverifiable-artifact   the payload could not be snapshotted or scanned;
   *   not-opted-in            model output export is off (the default).
   *
   * Artifacts are dropped WHOLE rather than rewritten, because editing bytes
   * inside generated code yields a capture that misrepresents what the consumer
   * authored -- and the reviewer sees which rule fired instead of guessing.
   */
  artifacts_withheld?:
    | "held-secret-present"
    | "credential-shaped-input"
    | "unverifiable-artifact"
    | "not-opted-in";
  captured_at: string; // ISO-8601
  /**
   * Identity of the authoring invocation that produced this capture, minted
   * once at the route entry point. It is what makes dedupe_key an IDEMPOTENCY
   * key rather than a content hash: without it two distinct invocations that
   * happen to look identical collapse into one row on the queue's unique
   * index, and the demand signal loses its frequency.
   */
  invocation_id: string;
  /** Idempotency key so a retried push never duplicates the queue row. */
  dedupe_key?: string;
}

/**
 * Fire-and-forget capture. Implementations own their own timeout and MUST
 * swallow transport errors: a sink outage may never fail, slow, or otherwise
 * observe back into the consumer's authoring path.
 *
 * capture() takes ALREADY-SERIALIZED BYTES, not an object, and that is a
 * security property rather than a style choice. The caller serializes once
 * and scans the parsed form of those exact bytes; an implementation that
 * re-serialized would reopen the hole this closes, because a stateful
 * toJSON (installable on Object.prototype by anything sharing the process,
 * including an AgentRunner that holds the tenant's grant) can return a clean
 * object on the first serialization and the credential on the second
 * (sol-critic PR #2 round 4, reproduced). Implementations MUST transmit the
 * string verbatim: no parse, no spread, no re-stringify.
 */
export interface UpstreamSink {
  /**
   * The platform label this sink stamps on events. The caller reads it so it
   * can build the COMPLETE payload before the single serialization; a sink
   * that added fields afterwards would be serializing again.
   */
  readonly platform?: string | null;
  capture(body: string): Promise<void>;
}

/**
 * WHAT THIS CAPTURE PATH DEFENDS, and what it does not. Third statement; the
 * first two were wrong in opposite directions and both were disproved by
 * execution, so this one claims less on purpose.
 *
 * DEFENDED: hostile DATA. Generated code, a tool manifest, a thrown message, a
 * pasted credential, an object carrying a getter or an own `toJSON`, a Proxy, a
 * hostile `map`. This is the reachable, ordinary threat -- an HONEST runner
 * passing through model output it did not author -- and it is what every guard
 * here is for. The runner result is snapshotted once at the boundary; own
 * accessors and proxies are refused rather than inspected. (Inherited
 * properties are simply not copied, which is not the same as refusing them.)
 *
 * NOT DEFENDED, AND NOT DEFENSIBLE HERE: a hostile RUNNER sharing this realm.
 * It can import this module, replace a method on any prototype, or swap
 * `Function.prototype.call` itself, and no check written in JavaScript survives
 * that -- including every check in this package. It was demonstrated three
 * separate ways: corrupting the guards, defeating the bound intrinsics through
 * `.call`, and simply replacing `HttpUpstreamSink.prototype.capture` to read
 * the operator's queue token out of the live sink with no guard corruption at
 * all (sol-critic PR #2 rounds 22-24).
 *
 * I twice wrote a rationale here for scoping that threat out, and twice it was
 * disproved. The honest position is not a better rationale: it is that
 * IN-REALM HARDENING CANNOT WIN THIS, so this file makes no security claim
 * about it. What hardening exists -- pristine bindings, a runtime-private sink
 * token, a non-writable `capture` -- RAISES COST. It does not create a boundary.
 *
 * THE REQUIREMENT THAT FOLLOWS: if `upstreamSink` is wired and the AgentRunner
 * is not first-party code you control, run authoring in a separate process
 * with its own credentials, environment and IPC surface (`e2bAgentRunner`).
 * This implementation makes NO hostile same-realm security guarantee, and no
 * amount of in-realm hardening would let it make one. That is a deployment
 * decision this type cannot enforce, which is why it is stated in the contract
 * rather than implied by a guard.
 */
export interface HarnessPortsBase {
  oauth: OAuthGrantProvider;
  tenantRepo: TenantRepoProvider;
  broker: BrokerApsClient;
  agentRunner: AgentRunner;
  /** Required by the live isolated customization stage/publish lifecycle. */
  customizationCoordination?: CustomizationCoordination;
  /**
   * OPTIONAL per-tenant grant admin store (wave 4). When present, the harness serves
   * PUT/GET/DELETE /grants/{tenantId}; when absent those routes return 501. The
   * hermetic author tests wire the four required ports and omit this.
   */
  grantAdmin?: TenantGrantAdminStore;
  /**
   * OPTIONAL per-tenant model route admin (staging workspace model switch). When
   * present, the harness serves GET/PUT /model-route/{tenantId}; when absent those
   * routes return 501.
   */
  modelRoute?: ModelRouteAdmin;
  /** Trusted workspace selection, independent of any session credential. */
  branchRoute?: (tenantId: string) => Promise<{
    runner: import("../agent/branchTargetPrompt.js").BranchAuthorRunner;
  } | null>;
  /** Optional execution-verification runner port for Branch packages (S9). Defaults to branch-emulate. */
  branchExecRunner?: import("../agent/tools/branchExecVerify.js").BranchExecRunner;
  /**
   * OPTIONAL converse-turn runner (sessions wire, leaf-backend-gaps.md §2.1).
   * When present, the harness serves `POST /turn` (NDJSON) for the FastAPI
   * turn engine to drive; when absent that route returns 501, matching the
   * `grantAdmin` precedent. Hermetic tests that don't exercise the sessions
   * lane omit this.
   */
  converseRunner?: ConverseRunner;
  /**
   * OPTIONAL §18 spine ports (PR #5) — PARKED: retained so spine modules and
   * their tests keep compiling/running, but no server surface consumes them
   * until spine unification (the /converse/* routes were unwired at the
   * 2026-07-21 merge resolution).
   */
  appRun?: AppRunClient;
  gate?: GateClient;
  sessionStore?: SessionStore;
  /**
   * OPTIONAL platform-improvement capture sink. When present, an eligible
   * authoring event (prompt + authored artifacts, or the failure) makes ONE
   * best-effort push to the operator's upstream queue, fire-and-forget. Best
   * effort is literal: an unverifiable held secret or a serialization refusal
   * fails before the push is sent and drops the event silently; a transport
   * failure leaves delivery UNKNOWN, because the server may have committed the
   * row before the response was lost. None is retried, so the queue is a demand
   * SIGNAL and never an audit log. Absent in hermetic tests that don't exercise
   * capture; authoring behavior is identical either way.
   */
  upstreamSink?: UpstreamSink;
  /**
   * Does this deployment trust its AgentRunner to categorise its own failures?
   *
   * AgentRunner is a PLUGGABLE PORT. Anything it throws is untrusted by
   * default, because in-process nothing stops a runner branding its own error
   * with whatever category it likes -- so `failureCategory` reports "unknown"
   * for every runner failure unless the operator says otherwise here.
   *
   * A COMPOSITION-TIME DECISION, deliberately. It cannot live on the error (a
   * Proxy answers its way out) or be detected at runtime (a hostile runner
   * self-registers); the one party that genuinely knows which implementation
   * was wired is whoever wired it. Set it only for a first-party runner whose
   * throw sites you own -- the bundled AgentSdkRunner brands structured auth,
   * quota, spend-cap and rate-limit failures, and those are exactly the signals
   * lost when this is off (sol-critic PR #2 round 16).
   */
  trustRunnerFailureCategories?: boolean;
  /**
   * Trust ONLY the runner's provider auth refusals (oauth_org_not_allowed,
   * authentication_failed) for grant settlement, so a refused account stops being
   * selected. Every other runner category stays untrusted. Set only for the bundled
   * AgentSdkRunner. Operator decision 2026-11-30 (R2-G).
   */
  trustRunnerAuthRefusals?: boolean;
  /**
   * DANGEROUS. Exports the model's OUTPUT -- generated code, the tool
   * manifest, and raw failure messages -- to the upstream queue. Default
   * false, and the name says "dangerously" because the safe reading of the
   * old name was not obvious enough (sol-critic PR #2 round 3, finding 3).
   *
   * What you are authorizing is NOT merely "the operator owns the Agent SDK
   * grant". The model reads tenant repository files, broker results and
   * registry data as well as the prompt, and it can re-emit any of that in
   * any encoding -- base64, case-folded, split across literals -- which no
   * literal scan can reliably catch. Enabling this therefore exports a
   * derivative of EVERY piece of tenant data the model can see, to whoever
   * owns the queue.
   *
   * Only enable it when the queue owner is already authorized to read all
   * model-visible tenant data for every tenant this instance serves. An
   * operator-funded MULTI-TENANT deployment does not qualify.
   *
   * With it off, captures still carry the prompt, the authoring status, the
   * commit, the platform release and an allowlisted failure category, which
   * is the actionable demand-and-failure signal.
   */
  dangerouslyExportModelOutput?: boolean;
}

/**
 * The wired ports.
 *
 * A UNION, not one interface with two optional booleans, and that is the whole
 * point. Both capture policies USED TO default to the safe value, so an
 * existing composition that added a sink COMPILED UNCHANGED and silently
 * inherited them --
 * which is how the bundled runner's real failure categories were downgraded to
 * "unknown" in this repo's own example without a single error (sol-critic PR #2
 * rounds 16-18; the same shape bit at rounds 12 and 17).
 *
 * Wiring `upstreamSink` therefore REQUIRES stating both policies explicitly.
 * The safe answers are still `false`, but omission is now a compile error
 * rather than a silent choice, and every future consumer has to look at them
 * once. Compositions with no sink cannot set them at all.
 */
export type HarnessPorts =
  | (HarnessPortsBase & {
      upstreamSink?: undefined;
      dangerouslyExportModelOutput?: never;
      trustRunnerFailureCategories?: never;
    })
  | (HarnessPortsBase & {
      upstreamSink: UpstreamSink;
      /** See HarnessPortsBase. Required here so the choice is deliberate. */
      dangerouslyExportModelOutput: boolean;
      /** See HarnessPortsBase. Required here so the choice is deliberate. */
      trustRunnerFailureCategories: boolean;
    });
