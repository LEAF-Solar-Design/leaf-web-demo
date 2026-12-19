/**
 * REAL AppRunClient — the harness -> app back-edge. Every request carries the
 * RESOLVED tenant on `X-Tenant-Id` plus the shared back-edge secret on
 * `X-Dispatch-Secret` (wire contract section 0: same trust model as the broker's
 * X-Broker-Secret — the app trusts the tenant header ONLY when the secret is
 * valid; with LEAF_APP_DISPATCH_SECRET unset the back-edge is disabled and the
 * app answers 401).
 *
 * Side effects are limited to registered tool dispatch and gate-approved
 * authoring. This client never accepts executable code or drawing deltas.
 *
 * Secret discipline: the dispatch secret is env-injected at construction, sent
 * only as a header, never logged, never echoed into results.
 */

import type {
  AppRunClient,
  PlanBuildRequest,
  ProjectDrawingState,
  CapabilityEntry,
  SubmitRunRequest,
  SubmitRunResponse,
  IntegrationAuthority,
  IntegrationInspectOriginalInput,
  IntegrationInspectOriginalResult,
  IntegrationImportOriginalInput,
  IntegrationImportOriginalResult,
  IntegrationActionCatalogInput,
  IntegrationDatasetsInput,
  IntegrationDatasetsResult,
  IntegrationQueryInput,
  IntegrationSaveElementInput,
  IntegrationSaveElementResult,
  IntegrationToolResult,
  ProjectPageProposalInput,
  PlatformSourceRange,
} from "../index.js";
import { CanonicalChangeSetId, INTEGRATION_TOOL_INPUTS, ProjectPhotoAssignmentRequest, PHOTO_ASSIGNMENT_FAILURE, type ProjectPhotoAssignmentInput } from "../index.js";
import { IntegrationInspectOriginalResult as InspectOriginalResult, IntegrationImportOriginalResult as ImportOriginalResult } from "../index.js";
import { z } from "zod";
import { photoRequest, PHOTO_FAILURE, PHOTO_MAX_RESPONSE, type PhotoReadFailureClass, type ProjectPhotoInspectionInput } from "../../agent/projectPhotoInspection.js";
import {
  DEVICE_TOOL_INPUTS, DEVICE_TOOL_OPERATIONS, DeviceToolResponse, deviceToolError,
} from "../../agent/deviceTools.js";
import type { DeviceOperation, DeviceToolName, DeviceToolResult } from "../../agent/deviceTools.js";
import {
  DatasetReadV1, IntegrationActionCatalogV1, IntegrationElementV1, IntegrationRefV1,
} from "../../vendor/mushy-author/contracts/integration.js";

export const ProjectPageProposalRequest = z.strictObject({
  instruction: z.string().refine(value => value.trim().length > 0 &&
    Array.from(value).length <= 4000 && !/[\p{Cs}]/u.test(value)),
  expected_revision: z.number().int().positive().refine(Number.isSafeInteger),
  expected_digest: z.string().regex(/^[0-9a-f]{64}(?![\s\S])/),
});

/** Mixed app/harness deployments must not turn an ignored range into a whole-file success. */
function validatePlatformSourceRange(result: Record<string, unknown>, path: string, requested: PlatformSourceRange): void {
  const invalid = () => { throw new AppRunClientError("Invalid platform source range response.", 502, "invalid_source_range_response"); };
  if (result.commit !== requested.expectedCommit || result.path !== path ||
      typeof result.ref !== "string" || !result.ref ||
      !Number.isSafeInteger(result.size) || Number(result.size) < 0 || Number(result.size) > 4194304 ||
      typeof result.binary !== "boolean") return invalid();
  if (result.binary) {
    if (Object.hasOwn(result, "content")) return invalid();
    return;
  }
  if (typeof result.content !== "string" || Buffer.byteLength(result.content, "utf8") > 32768 ||
      result.range === null || typeof result.range !== "object" || Array.isArray(result.range)) return invalid();
  const page = result.range as Record<string, unknown>;
  const { start_line: start, end_line: end, next_line: next, total_lines: total, eof } = page;
  if (start !== requested.startLine || !Number.isSafeInteger(end) || !Number.isSafeInteger(total) ||
      typeof eof !== "boolean") return invalid();
  if (total === 0) {
    if (start !== 1 || end !== 0 || next !== null || !eof || result.content !== "") return invalid();
    return;
  }
  if (Number(total) < 1 || Number(end) < Number(start) || Number(end) > Number(total) ||
      Number(end) - Number(start) + 1 > requested.maxLines ||
      eof !== (end === total) || (eof ? next !== null : next !== Number(end) + 1)) return invalid();
  const breaks = result.content.match(/\r\n|[\n\r\v\f\x1c-\x1e\u0085\u2028\u2029]/g)?.length ?? 0;
  const lines = breaks + (result.content && !/[\n\r\v\f\x1c-\x1e\u0085\u2028\u2029]$/.test(result.content) ? 1 : 0);
  if (lines !== Number(end) - Number(start) + 1) return invalid();
}

export type IntegrationTool = keyof typeof INTEGRATION_TOOL_INPUTS;
type IntegrationInputs = {
  integration_inspect_original: IntegrationInspectOriginalInput;
  integration_import_original: IntegrationImportOriginalInput;
  integration_action_catalog: IntegrationActionCatalogInput;
  integration_datasets: IntegrationDatasetsInput;
  integration_query: IntegrationQueryInput;
  integration_save_element: IntegrationSaveElementInput;
};
type IntegrationResults = {
  integration_inspect_original: IntegrationInspectOriginalResult;
  integration_import_original: IntegrationImportOriginalResult;
  integration_action_catalog: IntegrationActionCatalogV1;
  integration_datasets: IntegrationDatasetsResult;
  integration_query: DatasetReadV1;
  integration_save_element: IntegrationSaveElementResult;
};

const IntegrationErrorCode = z.enum([
  "invalid_input", "unauthenticated", "denied", "unavailable", "conflict",
  "invalid_response", "timeout", "response_too_large", "outcome_unknown", "not_found",
]);
type IntegrationErrorCode = z.infer<typeof IntegrationErrorCode>;
export function integrationErrorMessage(code: IntegrationErrorCode): string {
  const safeCode = IntegrationErrorCode.safeParse(code);
  if (!safeCode.success) return "Integration request failed: unavailable.";
  return safeCode.data === "outcome_unknown"
    ? "The save outcome is unknown. Inspect saved views before retrying."
    : `Integration request failed: ${safeCode.data}.`;
}

/** Fixed messages only; never retain a transport exception or response body. */
export class IntegrationClientError extends Error {
  constructor(readonly code: IntegrationErrorCode) {
    super(integrationErrorMessage(code));
    this.name = "IntegrationClientError";
  }
}

const DiscoveryResult = z.strictObject({
  datasets: z.array(z.strictObject({
    dataset_ref: IntegrationRefV1,
    title: z.string().min(1).max(120),
    fields: DatasetReadV1.shape.fields,
    freshness: DatasetReadV1.shape.freshness.nullable(),
    status: z.enum(["ready", "empty", "stale", "unavailable"]),
  })).max(50),
  next_cursor: z.string().min(1).max(1024).regex(/^[A-Za-z0-9_-]+(?![\s\S])/).nullable(),
});
const SaveResult = z.strictObject({
  element: IntegrationElementV1,
  revision: z.number().int().positive().refine(Number.isSafeInteger),
});
const HostEnvelope = z.strictObject({
  gate: z.strictObject({
    decision: z.enum(["allow", "deny", "awaiting_approval"]),
    confirmation_id: z.string().regex(/^[a-f0-9]{16}(?![\s\S])/).optional(),
    reason: z.string().max(512).optional(),
    policy: z.string().max(128).optional(),
    rung: z.union([z.number().int().min(0).max(7), z.string().regex(/^R[0-7](?![\s\S])/)]).optional(),
  }),
  result: z.unknown().optional(),
});

function sameJson(left: unknown, right: unknown): boolean {
  if (left === right) return true;
  if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
  if (Array.isArray(left) !== Array.isArray(right)) return false;
  const a = Object.keys(left), b = Object.keys(right);
  return a.length === b.length && a.every((key) => Object.hasOwn(right, key) &&
    sameJson((left as Record<string, unknown>)[key], (right as Record<string, unknown>)[key]));
}

/** Also used at the executor seam: injected clients must obey the same contract. */
export function validateIntegrationResponse<K extends IntegrationTool>(
  tool: K, input: IntegrationInputs[K], value: unknown, wire = false,
): IntegrationToolResult<IntegrationResults[K]> {
  const parsed = HostEnvelope.safeParse(value);
  if (!parsed.success) throw new IntegrationClientError("invalid_response");
  const { gate, result } = parsed.data;
  if ((wire && gate.rung !== undefined && typeof gate.rung !== "number") ||
      (gate.decision === "awaiting_approval") !== (gate.confirmation_id !== undefined) ||
      (gate.decision === "allow") !== Object.hasOwn(parsed.data, "result") ||
      (gate.decision === "allow" && result === undefined)) {
    throw new IntegrationClientError("invalid_response");
  }
  const { rung, ...metadata } = gate;
  const portGate = { ...metadata, ...(rung !== undefined ? { rung: typeof rung === "number" ? `R${rung}` : rung } : {}) };
  if (gate.decision !== "allow") return { gate: portGate };
  const schema = tool === "integration_inspect_original" ? InspectOriginalResult
    : tool === "integration_import_original" ? ImportOriginalResult
    : tool === "integration_action_catalog" ? IntegrationActionCatalogV1
    : tool === "integration_datasets" ? DiscoveryResult : tool === "integration_query" ? DatasetReadV1 : SaveResult;
  const checked = schema.safeParse(result);
  if (!checked.success) throw new IntegrationClientError("invalid_response");
  if (tool === "integration_inspect_original") {
    if ((checked.data as IntegrationInspectOriginalResult).material_id !== (input as IntegrationInspectOriginalInput).material_id) {
      throw new IntegrationClientError("invalid_response");
    }
  } else if (tool === "integration_import_original") {
    const reference = (checked.data as IntegrationImportOriginalResult).reference;
    const definition = (input as IntegrationImportOriginalInput).definition;
    if (reference.id !== definition.id || reference.version !== definition.version) {
      throw new IntegrationClientError("invalid_response");
    }
  } else if (tool === "integration_datasets") {
    if ((checked.data as IntegrationDatasetsResult).datasets.length > (input as IntegrationDatasetsInput).limit) {
      throw new IntegrationClientError("invalid_response");
    }
  } else if (tool === "integration_action_catalog") {
    if ((checked.data as IntegrationActionCatalogV1).actions.length > (input as IntegrationActionCatalogInput).limit) {
      throw new IntegrationClientError("invalid_response");
    }
  } else if (tool === "integration_query") {
    if (!sameJson((checked.data as DatasetReadV1).dataset_ref, (input as IntegrationQueryInput).dataset_ref)) {
      throw new IntegrationClientError("invalid_response");
    }
  } else if (!sameJson((checked.data as IntegrationSaveElementResult).element, (input as IntegrationSaveElementInput).recipe)) {
    throw new IntegrationClientError("invalid_response");
  }
  return { gate: portGate, result: checked.data as IntegrationResults[K] };
}

function reflectsSecret(value: unknown, secret: string): boolean {
  if (!secret) return false;
  const variants = [secret, encodeURIComponent(secret), Buffer.from(secret).toString("base64"),
    Buffer.from(secret).toString("base64url"), Buffer.from(secret).toString("hex"), Buffer.from(secret).toString("hex").toUpperCase(),
    [...secret].map((c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`).join("")];
  const visit = (item: unknown): boolean => {
    if (typeof item === "string") {
      let decoded = item;
      for (let i = 0; i < 3; i++) {
        if (variants.some((variant) => decoded.includes(variant))) return true;
        try { decoded = decodeURIComponent(decoded); } catch { /* inspect original below */ }
        decoded = decoded.replace(/&#(?:x([a-f0-9]+)|([0-9]+));/gi,
          (_match, hex: string, decimal: string) => {
            const point = parseInt(hex ?? decimal, hex ? 16 : 10);
            return point <= 0x10ffff ? String.fromCodePoint(point) : "";
          });
      }
      return false;
    }
    return !!item && typeof item === "object" && Object.entries(item).some(([key, nested]) => visit(key) || visit(nested));
  };
  return visit(value);
}

export interface HttpAppRunClientOptions {
  /** App base URL, e.g. http://127.0.0.1:8130 (from LEAF_APP_URL or equivalent). */
  baseUrl: string;
  /** LEAF_APP_DISPATCH_SECRET — the back-edge shared secret. */
  dispatchSecret: string;
  /** Injectable for tests; defaults to global fetch (Node >= 18). */
  fetchImpl?: typeof fetch;
}

export class AppRunClientError extends Error {
  /** Author USD the app reported spending on a failed /api/author (P4-S2c); finite and >= 0. */
  readonly authorCostUsd?: number;
  /** True only when the app stated it refused before calling the harness (no author spend). */
  readonly harnessNotCalled?: boolean;
  /** The running attempt a 409 stage refusal names, so the caller can wait on it. */
  pollChangeSetId?: string;
  /** The app released an abandoned attempt: re-sending the request now is admitted. */
  retryNow?: boolean;

  constructor(
    message: string,
    readonly status: number,
    readonly errorCode?: string,
    authorCostUsd?: number,
    harnessNotCalled?: boolean,
  ) {
    super(message);
    this.name = "AppRunClientError";
    if (typeof authorCostUsd === "number" && Number.isFinite(authorCostUsd) && authorCostUsd >= 0) {
      this.authorCostUsd = authorCostUsd;
    }
    if (harnessNotCalled === true) this.harnessNotCalled = true;
  }
}

/**
 * Live-turn author calls (2026-12-16 staging 524): the app answers 202 at once and
 * the same request is re-sent to collect the result, so no back-edge request stays
 * open for the author job. Each request is cut well under the edge proxy's limit.
 */
export const AUTHOR_POLL_INTERVAL_MS = 2_000;
export const AUTHOR_REQUEST_TIMEOUT_MS = 45_000;
const AUTHOR_STAGE_RUNNING_CODES = new Set([
  "customization_stage_previous_attempt", "customization_stage_in_progress",
]);

/** The total author wait: the app's harness stage timeout (LEAF_AUTHOR_TIMEOUT_S + 15 s) plus margin. */
export function authorPollBudgetMs(env: NodeJS.ProcessEnv = process.env): number {
  const seconds = Number(env.LEAF_AUTHOR_TIMEOUT_S ?? "300");
  const budget = Number.isFinite(seconds) && seconds >= 5 && seconds <= 900 ? seconds : 300;
  return (budget + 45) * 1_000;
}

function authorWaitAborted(): AppRunClientError {
  return new AppRunClientError("Author build wait was cancelled.", 499, "author_wait_aborted");
}

function waitMs(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(authorWaitAborted()); return; }
    const onAbort = () => { clearTimeout(timer); reject(authorWaitAborted()); };
    const timer = setTimeout(() => { signal?.removeEventListener("abort", onAbort); resolve(); }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/** The change set of a still-running live-turn stage job (a 202), else undefined. */
function runningStageJob(
  reply: { status: number; body: Record<string, unknown> },
  requireLiveTurnFlag = false,
): string | undefined {
  const { body } = reply;
  if (requireLiveTurnFlag && body.live_turn_async !== true) return undefined;
  return reply.status === 202 && body.contract === "leaf.customization-stage-job.v1"
    && typeof body.change_set_id === "string" && CanonicalChangeSetId.safeParse(body.change_set_id).success
    ? body.change_set_id : undefined;
}

/** Fixed, non-secret classification; retain the existing 502 caller contract. */
export class ProjectPhotoClientError extends AppRunClientError {
  constructor(readonly photoFailureClass: PhotoReadFailureClass) {
    super(PHOTO_FAILURE, 502, `photo_${photoFailureClass}`);
    this.name = "ProjectPhotoClientError";
  }
}

// ChangeSet.updated_at is TEXT (SQLite strftime; PostgreSQL serializes to text).
// Strip producer-only receipt/result/polling fields, including nested tool source.
const StageStatusMetadata = z.object({
  contract: z.literal("leaf.customization-stage-job.v1"),
  change_set_id: CanonicalChangeSetId,
  status: z.enum(["queued", "running", "staged", "failed"]),
  change_kind: z.enum(["create", "revise"]),
  attempt: z.number().int().nonnegative().refine(Number.isSafeInteger),
  phase: z.enum(["queued", "authoring", "staged", "failed"]),
  updated_at: z.string().min(1).max(64).refine(value =>
    /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/.test(value) &&
    Number.isFinite(Date.parse(value))),
  target_tool_name: z.string().min(1).max(64).optional(),
  error: z.object({
    reason_code: z.string().min(1).max(200),
    retryable: z.boolean(),
    message: z.string().min(1).max(500).optional(),
  }).optional(),
  // Only the publication state and its server-constant reason cross; digests and
  // timestamps are stripped. Without it a SUPERSEDED change set read as plain "staged".
  publication: z.object({
    state: z.string().regex(/^[a-z_]{1,40}$/),
    reason_code: z.string().regex(/^[a-z0-9_]{1,80}$/).optional(),
  }).optional(),
});

/**
 * R2-I: whether a stage is genuinely still building or publishing. A failed stage, or a
 * staged one whose publication is terminal (superseded, rolled back, published), is over
 * and must never stop the user's next build request.
 */
export function authorStageInFlight(result: { status: string; publication?: { state: string } }): boolean {
  if (result.status === "queued" || result.status === "running") return true;
  return result.status === "staged" && result.publication?.state === "publishing";
}

export function projectAuthorStageStatus(changeSetId: string, value: unknown): Record<string, unknown> {
  const parsed = StageStatusMetadata.safeParse(value);
  const fail = () => new AppRunClientError("Author stage status unavailable.", 502);
  if (!parsed.success || parsed.data.change_set_id !== changeSetId) throw fail();
  const result = parsed.data;
  const phases = { queued: "queued", running: "authoring", staged: "staged", failed: "failed" };
  if (result.phase !== phases[result.status] ||
      (result.status === "failed") !== (result.error !== undefined) ||
      /\bbearer\s+\S+|\b(?:api[_ -]?key|password|access[_ -]?token|secret)\s*[:=]\s*\S+|\bsk-[A-Za-z0-9_-]{16,}/i.test(JSON.stringify(result))) throw fail();
  return { ...result, in_flight: authorStageInFlight(result) };
}

export class HttpAppRunClient implements AppRunClient {
  private readonly baseUrl: string;
  private readonly secret: string;
  private readonly fetchImpl: typeof fetch;

  constructor(opts: HttpAppRunClientOptions) {
    this.baseUrl = opts.baseUrl.replace(/\/+$/, "");
    this.secret = opts.dispatchSecret;
    this.fetchImpl = opts.fetchImpl ?? fetch;
  }

  private headers(tenantId: string): Record<string, string> {
    return {
      "content-type": "application/json",
      "x-tenant-id": tenantId,
      "x-dispatch-secret": this.secret,
    };
  }

  async getAuthorStageStatus(tenantId: string, changeSetId: string): Promise<Record<string, unknown>> {
    const fail = () => new AppRunClientError("Author stage status unavailable.", 502);
    if (!CanonicalChangeSetId.safeParse(changeSetId).success || !tenantId || !this.secret) throw fail();
    const controller = new AbortController();
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const cancel = () => { controller.abort(); void reader?.cancel().catch(() => {}); };
    const deadline = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => { cancel(); reject(fail()); }, 15_000);
    });
    const work = async () => {
      const response = await this.fetchImpl(
        `${this.baseUrl}/api/author/stages/${encodeURIComponent(changeSetId)}`,
        { method: "GET", headers: this.headers(tenantId), redirect: "error", signal: controller.signal },
      );
      if (controller.signal.aborted) { void response.body?.cancel().catch(() => {}); throw fail(); }
      if (response.status !== 200 || response.redirected || !response.body ||
          !/^application\/json(?:\s*;.*)?$/i.test(response.headers.get("content-type") ?? "")) throw fail();
      reader = response.body.getReader();
      const chunks: Uint8Array[] = [];
      let size = 0;
      while (true) {
        const next = await reader.read();
        if (controller.signal.aborted) throw fail();
        if (next.done) break;
        size += next.value.byteLength;
        if (size > 1024 * 1024) throw fail();
        chunks.push(next.value);
      }
      const value: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)));
      const projected = projectAuthorStageStatus(changeSetId, value);
      if (reflectsSecret(projected, this.secret)) throw fail();
      return projected;
    };
    try { return await Promise.race([work(), deadline]); }
    catch { throw fail(); }
    finally {
      clearTimeout(timer);
      cancel();
      try { reader?.releaseLock(); } catch { /* pending read cancelled above */ }
    }
  }

  async inspectProjectPhoto(
    tenantId: string, sessionId: string, input: ProjectPhotoInspectionInput,
    authority: { sessionId: string; turnId: string },
  ): Promise<Record<string, unknown>> {
    const fail = (kind: PhotoReadFailureClass = "integrity") => new ProjectPhotoClientError(kind);
    let body: string;
    try { body = JSON.stringify(photoRequest(input)); } catch { throw fail(); }
    const validId = (value: unknown): value is string => typeof value === "string" &&
      value.length > 0 && value.length <= 200 && value.trim() === value && !/[\p{C}]/u.test(value);
    if (!this.secret || !validId(sessionId) || authority?.sessionId !== sessionId || !validId(authority?.turnId) ||
        !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(tenantId) ||
        tenantId === "00000000-0000-0000-0000-000000000000") throw fail("authorization");
    const url = `${this.baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/materials/inspect`;
    const controller = new AbortController();
    const readFailure = (error: unknown) => {
      const value = error as { code?: string; cause?: { code?: string } } | null;
      // Fetch also rejects for forbidden redirects, and streams can fail on
      // corrupt encodings. Retry recognized network failures only.
      const code = value?.code ?? value?.cause?.code ?? "";
      const transport = ["ECONNRESET", "ETIMEDOUT", "EAI_AGAIN", "ECONNREFUSED", "ENETUNREACH", "EHOSTUNREACH",
        "UND_ERR_CONNECT_TIMEOUT", "UND_ERR_HEADERS_TIMEOUT", "UND_ERR_BODY_TIMEOUT", "UND_ERR_SOCKET"].includes(code);
      return fail(transport || controller.signal.aborted ? "transport" : "integrity");
    };
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const cancel = () => { controller.abort(); void reader?.cancel().catch(() => {}); };
    const deadline = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => { cancel(); reject(fail("transport")); }, 45_000);
    });
    const work = async () => {
      let response: Response;
      try {
        response = await this.fetchImpl(url, {
          method: "POST", redirect: "error", signal: controller.signal,
          headers: { ...this.headers(tenantId), "x-authority-session-id": authority.sessionId,
            "x-authority-turn-id": authority.turnId }, body,
        });
      } catch (error) {
        throw readFailure(error);
      }
      if (controller.signal.aborted) { void response.body?.cancel().catch(() => {}); throw fail("transport"); }
      if (response.body) reader = response.body.getReader();
      const length = response.headers.get("content-length");
      if (response.redirected || (response.url && new URL(response.url).origin !== new URL(url).origin)) throw fail();
      if (response.status !== 200) {
        throw fail(response.status === 401 || response.status === 403 ? "authorization"
          : response.status === 409 ? "source_changed" : response.status === 404 ? "unavailable"
          : [408, 429, 503, 504].includes(response.status) ? "transport" : "integrity");
      }
      if (!reader ||
          !/^application\/json(?:\s*;\s*charset=utf-8)?$/i.test(response.headers.get("content-type") ?? "") ||
          (length !== null && (!/^[0-9]+$/.test(length) || Number(length) > PHOTO_MAX_RESPONSE))) throw fail();
      const chunks: Uint8Array[] = [];
      let size = 0;
      while (true) {
        const next = await reader.read().catch(error => { throw readFailure(error); });
        if (controller.signal.aborted) throw fail("transport");
        if (next.done) break;
        size += next.value.byteLength;
        if (size > PHOTO_MAX_RESPONSE) throw fail();
        chunks.push(next.value);
      }
      const result: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)));
      if (!result || typeof result !== "object" || Array.isArray(result) || reflectsSecret(result, this.secret)) throw fail();
      return result as Record<string, unknown>;
    };
    try { return await Promise.race([work(), deadline]); }
    catch (error) { throw error instanceof ProjectPhotoClientError ? error : fail(); }
    finally {
      clearTimeout(timer); cancel();
      try { reader?.releaseLock(); } catch { /* pending read cancelled */ }
    }
  }

  async proposeProjectPage(
    tenantId: string, sessionId: string, input: ProjectPageProposalInput,
    authority: { sessionId: string; turnId: string },
  ): Promise<Record<string, unknown>> {
    const parsed = ProjectPageProposalRequest.safeParse(input);
    if (!parsed.success) throw new AppRunClientError("Portfolio proposal request failed.", 502);
    return this.boundedPageProposal(tenantId, sessionId, parsed.data, authority, "proposals", "Portfolio proposal request failed.");
  }

  async proposeProjectPhotoAssignments(
    tenantId: string, sessionId: string, input: ProjectPhotoAssignmentInput,
    authority: { sessionId: string; turnId: string },
  ): Promise<Record<string, unknown>> {
    const parsed = ProjectPhotoAssignmentRequest.safeParse(input);
    const validAuthorityId = (value: unknown): value is string => typeof value === "string" &&
      value.length > 0 && value.length <= 200 && value.trim() === value && !/[\p{C}]/u.test(value);
    if (!parsed.success || !z.string().uuid().safeParse(tenantId).success ||
        tenantId !== tenantId.toLowerCase() || tenantId === "00000000-0000-0000-0000-000000000000" ||
        !validAuthorityId(sessionId) || authority?.sessionId !== sessionId || !validAuthorityId(authority?.turnId)) {
      throw new AppRunClientError(PHOTO_ASSIGNMENT_FAILURE, 502);
    }
    return this.boundedPageProposal(tenantId, sessionId, parsed.data, authority, "photo-assignment-proposals", PHOTO_ASSIGNMENT_FAILURE);
  }

  private async boundedPageProposal(
    tenantId: string, sessionId: string, input: Record<string, unknown>,
    authority: { sessionId: string; turnId: string },
    path: "proposals" | "photo-assignment-proposals", message: string,
  ): Promise<Record<string, unknown>> {
    const fail = () => new AppRunClientError(message, 502);
    const validId = (value: unknown): value is string => typeof value === "string" &&
      value.length > 0 && value.length <= 200 && value.trim() === value &&
      !/[\u0000-\u001f\u007f-\u009f]/.test(value);
    if (!this.secret || !validId(sessionId) ||
        authority?.sessionId !== sessionId || !validId(authority?.turnId)) throw fail();
    const url = `${this.baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/page/${path}`;
    const body = JSON.stringify(input);
    const controller = new AbortController();
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    const cancel = () => {
      controller.abort();
      void reader?.cancel().catch(() => {});
    };
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => { cancel(); reject(fail()); }, 45_000);
    });
    const work = async () => {
      const response = await this.fetchImpl(url, {
        method: "POST", redirect: "error", signal: controller.signal,
        headers: { ...this.headers(tenantId),
          "x-authority-session-id": authority.sessionId,
          "x-authority-turn-id": authority.turnId },
        body,
      });
      if (controller.signal.aborted) {
        void response.body?.cancel().catch(() => {});
        throw fail();
      }
      try {
        if (response.body) reader = response.body.getReader();
        const length = response.headers.get("content-length");
        if (response.status !== 200 || response.redirected || !reader ||
            (response.url && new URL(response.url).origin !== new URL(url).origin) ||
            !/^application\/json(?:\s*;\s*charset=utf-8)?$/i.test(response.headers.get("content-type") ?? "") ||
            (length !== null && (!/^[0-9]+$/.test(length) || Number(length) > 1024 * 1024))) throw fail();
        const chunks: Uint8Array[] = [];
        let size = 0;
        while (true) {
          const next = await reader.read();
          if (controller.signal.aborted) throw fail();
          if (next.done) break;
          size += next.value.byteLength;
          if (size > 1024 * 1024) throw fail();
          chunks.push(next.value);
        }
        const raw = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks));
        const result: unknown = JSON.parse(raw);
        if (!result || typeof result !== "object" || Array.isArray(result) ||
            reflectsSecret(result, this.secret)) throw fail();
        return result as Record<string, unknown>;
      } finally {
        void reader?.cancel().catch(() => {});
        try { reader?.releaseLock(); } catch { /* cancelled pending read */ }
      }
    };
    try {
      return await Promise.race([work(), deadline]);
    } catch {
      throw fail();
    } finally {
      clearTimeout(timer);
      cancel();
      try { reader?.releaseLock(); } catch { /* work disposes a pending read */ }
    }
  }

  integrationDatasets(tenantId: string, input: IntegrationDatasetsInput, authority: IntegrationAuthority) {
    return this.integrationRequest("integration_datasets", tenantId, input, authority);
  }

  /** Same total deadline and response cap as integrations; no implicit polling. */
  async deviceTool(
    tenantId: string, operation: DeviceOperation, input: Record<string, unknown>,
    authority: IntegrationAuthority,
  ): Promise<DeviceToolResult> {
    const validId = (id: unknown): id is string => typeof id === "string" &&
      id.length > 0 && id.length <= 200 && id.trim() === id && !/[\u0000-\u001f\u007f-\u009f]/.test(id);
    if (!this.secret || !validId(authority?.sessionId) || !validId(authority?.turnId)) {
      return deviceToolError("unavailable");
    }
    const tool = (Object.keys(DEVICE_TOOL_OPERATIONS) as DeviceToolName[])
      .find(name => DEVICE_TOOL_OPERATIONS[name] === operation);
    const normalized = tool ? DEVICE_TOOL_INPUTS[tool].safeParse(input) : undefined;
    if (!normalized?.success || !z.string().uuid().safeParse(tenantId).success ||
        tenantId === "00000000-0000-0000-0000-000000000000" || tenantId !== tenantId.toLowerCase()) {
      return deviceToolError("invalid_input");
    }
    let body: string;
    try { body = JSON.stringify(normalized.data); }
    catch { return deviceToolError("invalid_input"); }
    if (Buffer.byteLength(body, "utf8") > 16 * 1024) return deviceToolError("invalid_input");
    const controller = new AbortController();
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    const cancel = () => {
      controller.abort();
      void reader?.cancel().catch(() => {});
    };
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<DeviceToolResult>(resolve => {
      timer = setTimeout(() => { cancel(); resolve(deviceToolError("unavailable")); }, 15_000);
    });
    try {
      const work = async (): Promise<DeviceToolResult> => {
        const response = await this.fetchImpl(`${this.baseUrl}/internal/integrations/devices/${operation}`, {
          method: "POST", redirect: "error", signal: controller.signal,
          headers: { ...this.headers(tenantId),
            "x-authority-session-id": authority.sessionId,
            "x-authority-turn-id": authority.turnId },
          body,
        });
        if (controller.signal.aborted) {
          void response.body?.cancel().catch(() => {});
          return deviceToolError("unavailable");
        }
        if (!response.body || response.redirected) return deviceToolError("unavailable");
        reader = response.body.getReader();
        const chunks: Uint8Array[] = [];
        let size = 0;
        while (true) {
          const next = await reader.read();
          if (controller.signal.aborted) return deviceToolError("unavailable");
          if (next.done) break;
          size += next.value.byteLength;
          if (size > 256 * 1024) return deviceToolError("unavailable");
          chunks.push(next.value);
        }
        const raw = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks));
        const json: unknown = JSON.parse(raw);
        if (reflectsSecret(raw, this.secret) || reflectsSecret(json, this.secret)) return deviceToolError("unavailable");
        const parsed = DeviceToolResponse.safeParse(json);
        if (!parsed.success || response.ok !== parsed.data.ok) return deviceToolError("unavailable");
        return parsed.data;
      };
      return await Promise.race([work(), deadline]);
    } catch {
      return deviceToolError("unavailable");
    } finally {
      clearTimeout(timer);
      cancel();
      try { reader?.releaseLock(); } catch { /* cancelled pending read */ }
    }
  }

  integrationActionCatalog(tenantId: string, input: IntegrationActionCatalogInput, authority: IntegrationAuthority) {
    return this.integrationRequest("integration_action_catalog", tenantId, input, authority);
  }

  integrationQuery(tenantId: string, input: IntegrationQueryInput, authority: IntegrationAuthority) {
    return this.integrationRequest("integration_query", tenantId, input, authority);
  }

  integrationInspectOriginal(tenantId: string, input: IntegrationInspectOriginalInput, authority: IntegrationAuthority) {
    return this.integrationRequest("integration_inspect_original", tenantId, input, authority);
  }

  integrationImportOriginal(tenantId: string, input: IntegrationImportOriginalInput, authority: IntegrationAuthority) {
    return this.integrationRequest("integration_import_original", tenantId, input, authority);
  }

  integrationSaveElement(tenantId: string, input: IntegrationSaveElementInput, authority: IntegrationAuthority) {
    return this.integrationRequest("integration_save_element", tenantId, input, authority);
  }

  /** One request, one total deadline, bounded streaming body, and no redirects. */
  private async integrationRequest<K extends IntegrationTool>(
    tool: K, tenantId: string, input: IntegrationInputs[K], authority: IntegrationAuthority,
  ): Promise<IntegrationToolResult<IntegrationResults[K]>> {
    const normalized = INTEGRATION_TOOL_INPUTS[tool].safeParse(input);
    const validId = (id: unknown): id is string => typeof id === "string" &&
      id.length > 0 && id.length <= 200 && id.trim() === id && !/[\u0000-\u001f\u007f-\u009f]/.test(id);
    if (!z.string().uuid().safeParse(tenantId).success || tenantId === "00000000-0000-0000-0000-000000000000" || tenantId !== tenantId.toLowerCase() ||
        !normalized.success || !validId(authority?.sessionId) || !validId(authority?.turnId)) {
      throw new IntegrationClientError("invalid_input");
    }
    if (!this.secret) throw new IntegrationClientError("unavailable");
    const saving = tool === "integration_save_element" || tool === "integration_import_original";
    const paths = {
      integration_inspect_original: "/internal/integrations/original-inspect",
      integration_import_original: "/internal/integrations/original-import",
      integration_datasets: "/internal/integrations/datasets",
      integration_action_catalog: "/internal/integrations/action-catalog",
      integration_query: "/internal/integrations/query",
      integration_save_element: "/internal/integrations/elements",
    } as const;
    const body = JSON.stringify(normalized.data);
    if (Buffer.byteLength(body, "utf8") > 128 * 1024) throw new IntegrationClientError("invalid_input");
    const controller = new AbortController();
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    let timedOut = false;
    let failed = true;
    let definiteFailure = false;
    const cancel = () => {
      controller.abort();
      void reader?.cancel().catch(() => {});
    };
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => {
        timedOut = true;
        cancel();
        reject(new IntegrationClientError(saving ? "outcome_unknown" : "timeout"));
      }, 15_000);
    });
    try {
      const work = async () => {
        const response = await this.fetchImpl(`${this.baseUrl}${paths[tool]}`, {
          method: "POST", redirect: "error", signal: controller.signal,
          headers: {
            ...this.headers(tenantId),
            "x-authority-session-id": authority.sessionId,
            "x-authority-turn-id": authority.turnId,
          },
          body,
        });
        // A non-cooperating injected fetch must not leave a late body open.
        if (controller.signal.aborted) {
          void response.body?.cancel().catch(() => {});
          throw new IntegrationClientError("timeout");
        }
        if (!response.body) throw new IntegrationClientError("invalid_response");
        reader = response.body.getReader();
        const chunks: Uint8Array[] = [];
        let size = 0;
        while (true) {
          const next = await reader.read();
          if (next.done) break;
          size += next.value.byteLength;
          if (size > 256 * 1024) throw new IntegrationClientError("response_too_large");
          chunks.push(next.value);
        }
        let text: string;
        try { text = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)); }
        catch { throw new IntegrationClientError("invalid_response"); }
        if (reflectsSecret(text, this.secret)) throw new IntegrationClientError("invalid_response");
        let json: unknown;
        try { json = JSON.parse(text); } catch { throw new IntegrationClientError("invalid_response"); }
        if (reflectsSecret(json, this.secret)) throw new IntegrationClientError("invalid_response");
        if (!response.ok) {
          const failure = z.strictObject({ error: z.strictObject({
            code: IntegrationErrorCode, correlationId: z.string().uuid(),
          }) }).safeParse(json);
          if (!failure.success) throw new IntegrationClientError("invalid_response");
          definiteFailure = [400, 401, 403, 404, 409].includes(response.status);
          throw new IntegrationClientError(response.status === 409 ? "conflict" : failure.data.error.code);
        }
        return validateIntegrationResponse(tool, normalized.data as IntegrationInputs[K], json, true);
      };
      const result = await Promise.race([work(), deadline]);
      failed = false;
      return result;
    } catch (error) {
      if (timedOut) throw new IntegrationClientError(saving ? "outcome_unknown" : "timeout");
      // Once submitted, malformed or lost success cannot prove no save occurred.
      if (saving && !definiteFailure) {
        throw new IntegrationClientError("outcome_unknown");
      }
      if (error instanceof IntegrationClientError) throw error;
      throw new IntegrationClientError(saving ? "outcome_unknown" : "unavailable");
    } finally {
      clearTimeout(timer);
      if (failed) cancel();
      try { reader?.releaseLock(); } catch { /* pending reads are cancelled above */ }
    }
  }

  private async request(
    tenantId: string,
    method: "GET" | "POST",
    path: string,
    body?: Record<string, unknown>,
    extraHeaders?: Record<string, string>,
  ): Promise<Record<string, unknown>> {
    return (await this.requestWithStatus(tenantId, method, path, body, extraHeaders)).body;
  }

  private async requestWithStatus(
    tenantId: string,
    method: "GET" | "POST",
    path: string,
    body?: Record<string, unknown>,
    extraHeaders?: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<{ status: number; body: Record<string, unknown> }> {
    const res = await this.fetchImpl(`${this.baseUrl}${path}`, {
      method,
      headers: { ...this.headers(tenantId), ...extraHeaders },
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      ...(signal ? { signal } : {}),
    });
    const json = (await res.json().catch(() => ({}))) as Record<string, unknown>;
    // App error bodies are section-10 envelopes: {error: {error_code, message, ...}}.
    if (!res.ok && res.status !== 202) {
      const err = (json.error ?? {}) as Record<string, unknown>;
      const reasonCode = typeof json.reason_code === "string" ? json.reason_code : undefined;
      const authorCostUsd = typeof json.author_cost_usd === "number" && Number.isFinite(json.author_cost_usd)
        && json.author_cost_usd >= 0 ? json.author_cost_usd : undefined;
      const harnessNotCalled = json.harness_not_called === true ? true : undefined;
      const error = new AppRunClientError(
        typeof err.message === "string" ? err.message : `app back-edge ${res.status} on ${path}`,
        res.status,
        reasonCode ?? (typeof err.error_code === "string" ? err.error_code : undefined),
        authorCostUsd,
        harnessNotCalled,
      );
      if (typeof json.change_set_id === "string" && typeof json.poll_url === "string"
          && CanonicalChangeSetId.safeParse(json.change_set_id).success) {
        error.pollChangeSetId = json.change_set_id;
      }
      if (json.retry_now === true) error.retryNow = true;
      throw error;
    }
    return { status: res.status, body: json };
  }

  /** GET /api/capabilities → flatten the family grouping into one entry list. */
  async getCapabilities(tenantId: string): Promise<CapabilityEntry[]> {
    const body = await this.request(tenantId, "GET", "/api/capabilities");
    const families = Array.isArray(body.families) ? body.families : [];
    const out: CapabilityEntry[] = [];
    for (const fam of families as Record<string, unknown>[]) {
      const caps = Array.isArray(fam.capabilities) ? fam.capabilities : [];
      for (const entry of caps as CapabilityEntry[]) out.push(entry);
    }
    return out;
  }

  forTurn(authority: { tenantId: string; sessionId: string; turnId: string }): AppRunClient {
    // Copy before any await. A shared singleton never stores mutable turn authority.
    const { tenantId, sessionId, turnId } = authority;
    const client = this;
    const resolve = async (): Promise<ProjectDrawingState | null> => {
      const value = await client.request(tenantId, "POST", "/internal/integrations/project-drawing-state", {
        tenant_id: tenantId, session_id: sessionId, turn_id: turnId,
      });
      if (Object.keys(value).length === 1 && value.binding === null) return null;
      const uuid = z.string().uuid();
      const parsed = z.object({
        binding: z.strictObject({ schema: z.literal("leaf.project-execution-context.v1"),
          organization_id: uuid, project_id: uuid, drawing_id: uuid, input_version_id: uuid,
          intake_sha256: z.string().regex(/^[0-9a-f]{64}$/) }),
        revision: z.number().int().positive().refine(Number.isSafeInteger),
        graph_revision: z.number().int().nonnegative().refine(Number.isSafeInteger).nullable(),
        head_version_id: uuid, is_head: z.boolean(), summary: z.record(z.string(), z.unknown()),
      }).safeParse(value);
      if (!parsed.success) throw new AppRunClientError("Project drawing state unavailable.", 502);
      const state = parsed.data;
      if (state.is_head !== (state.head_version_id === state.binding.input_version_id)) {
        throw new AppRunClientError("Project drawing state unavailable.", 502);
      }
      return state;
    };
    return new Proxy(this, { get(target, key) {
      if (key === "getProjectDrawingState") return resolve;
      if (key === "getDrawingState") return async (tenant: string, drawing: string, what: string) => {
        if (tenant !== tenantId) throw new AppRunClientError("Project drawing tenant mismatch.", 403);
        const state = await resolve();
        if (!state) return client.getDrawingState(tenant, drawing, what as "summary" | "versions" | "checkout");
        if (drawing !== state.binding.drawing_id) throw new AppRunClientError("Project drawing mismatch.", 409);
        return { ...state.summary, ...state.binding, revision: state.revision,
          graph_revision: state.graph_revision, head_version_id: state.head_version_id, is_head: state.is_head, view: what };
      };
      if (key === "inspectDrawing") return async (
        tenant: string,
        drawing: string,
        opts: { op: "layers" | "blocks" | "texts" | "entities" | "tables"; q?: string; layer?: string; limit?: number },
      ) => {
        if (tenant !== tenantId) throw new AppRunClientError("Project drawing tenant mismatch.", 403);
        const state = await resolve();
        if (!state) return client.inspectDrawing(tenant, drawing, opts);
        if (drawing !== state.binding.drawing_id) throw new AppRunClientError("Project drawing mismatch.", 409);
        const result = await client.request(tenantId, "POST", "/internal/integrations/project-drawing-inspect", {
          tenant_id: tenantId,
          session_id: sessionId,
          turn_id: turnId,
          op: opts.op,
          ...(opts.q ? { q: opts.q } : {}),
          ...(opts.layer ? { layer: opts.layer } : {}),
          ...(typeof opts.limit === "number" ? { limit: opts.limit } : {}),
        });
        if (Object.keys(result).length === 1 && result.binding === null) {
          return client.inspectDrawing(tenant, drawing, opts);
        }
        return result;
      };
      const value = Reflect.get(target, key);
      return typeof value === "function" ? value.bind(target) : value;
    } });
  }

  async getDrawingState(
    tenantId: string,
    drawingId: string,
    what: "summary" | "versions" | "checkout",
  ): Promise<Record<string, unknown>> {
    const id = encodeURIComponent(drawingId);
    if (what === "summary") {
      // The bounded digest omits raw geometry (routers/drawings.py).
      return this.request(tenantId, "GET", `/api/drawings/${id}/summary`);
    }
    const versions = await this.request(tenantId, "GET", `/api/drawings/${id}/versions`);
    if (what === "versions") return versions;
    // checkout rides the versions view ({checkout: {...}|null}).
    return { drawing_id: drawingId, checkout: versions.checkout ?? null };
  }

  async inspectDrawing(
    tenantId: string,
    drawingId: string,
    opts: {
      op: "layers" | "blocks" | "texts" | "entities" | "tables";
      q?: string;
      layer?: string;
      limit?: number;
    },
  ): Promise<Record<string, unknown>> {
    const id = encodeURIComponent(drawingId);
    const params = new URLSearchParams({ op: opts.op });
    if (opts.q) params.set("q", opts.q);
    if (opts.layer) params.set("layer", opts.layer);
    if (typeof opts.limit === "number") params.set("limit", String(opts.limit));
    return this.request(tenantId, "GET", `/api/drawings/${id}/inspect?${params.toString()}`);
  }

  async authorTool(
    tenantId: string,
    description: string,
    mode: "build" | "one_off",
    idempotencyKey: string,
    authority?: { sessionId?: string; turnId?: string },
    targetToolName?: string,
    target?: "branch" | "archicad" | "revit",
    budgetUsd?: number,
    signal?: AbortSignal,
  ): Promise<Record<string, unknown>> {
    return this.postAuthor(tenantId, {
      description, mode,
      ...(targetToolName ? { target_tool_name: targetToolName } : {}),
      ...(target === "branch" || target === "archicad" || target === "revit" ? { target } : {}),
      // P4-S2c: the turn's remaining budget; omitted (byte-identical body) when unbudgeted.
      ...(budgetUsd !== undefined ? { budget_usd: budgetUsd } : {}),
    }, idempotencyKey, authority, signal);
  }

  async authorToolFromPlan(
    tenantId: string,
    { plan_confirmation_id, mode, retry_of_change_set_id }: PlanBuildRequest,
    idempotencyKey: string,
    authority: { sessionId?: string; turnId?: string },
    budgetUsd?: number,
    signal?: AbortSignal,
  ): Promise<Record<string, unknown>> {
    return this.postAuthor(tenantId, {
      plan_confirmation_id, mode,
      ...(retry_of_change_set_id ? { retry_of_change_set_id } : {}),
      ...(budgetUsd !== undefined ? { budget_usd: budgetUsd } : {}),
    }, idempotencyKey, authority, signal);
  }

  private async postAuthor(
    tenantId: string, body: Record<string, unknown>, idempotencyKey: string,
    authority?: { sessionId?: string; turnId?: string },
    signal?: AbortSignal,
  ): Promise<Record<string, unknown>> {
    // The back edge authenticates as a tenant and cannot assert a user. Naming
    // the app-owned session/turn that authenticated this turn lets the app read
    // the author from its OWN record — the same authority tuple the gate takes.
    const headers: Record<string, string> = {
      "idempotency-key": idempotencyKey,
      ...(authority?.sessionId
        ? { "x-authority-session-id": authority.sessionId }
        : {}),
      ...(authority?.turnId
        ? { "x-authority-turn-id": authority.turnId }
        : {}),
    };
    // Every live-turn call opts into X-Author-Async: 1 so server-budgeted turns
    // (such as Studio Lite free credit) also answer 202 and poll instead of hitting
    // the edge proxy timeout. Unbudgeted queued 202s omit live_turn_async and return at once.
    if (!authority?.sessionId || !authority?.turnId) {
      return this.request(tenantId, "POST", "/api/author", body, headers);
    }
    return this.liveTurnAuthor(tenantId, body, { ...headers, "x-author-async": "1" }, signal);
  }

  /**
   * Start a live-turn author job and wait for its result without holding any request
   * open: each POST is bounded by AUTHOR_REQUEST_TIMEOUT_MS, the wait polls every
   * AUTHOR_POLL_INTERVAL_MS up to authorPollBudgetMs(), and the caller's signal ends
   * it. The terminal reply is exactly what the synchronous call returned (receipt and
   * author_cost_usd, or the same error envelope).
   */
  private async liveTurnAuthor(
    tenantId: string, body: Record<string, unknown>, headers: Record<string, string>,
    signal?: AbortSignal,
  ): Promise<Record<string, unknown>> {
    const requireLiveTurnFlag = body.budget_usd === undefined;
    const deadline = Date.now() + authorPollBudgetMs();
    const send = async (extra: Record<string, string>) => {
      if (signal?.aborted) throw authorWaitAborted();
      const controller = new AbortController();
      const onAbort = () => controller.abort();
      signal?.addEventListener("abort", onAbort, { once: true });
      const timer = setTimeout(() => controller.abort(), Math.min(AUTHOR_REQUEST_TIMEOUT_MS,
        Math.max(1_000, deadline - Date.now())));
      try {
        return await this.requestWithStatus(
          tenantId, "POST", "/api/author", body, { ...headers, ...extra }, controller.signal);
      } catch (error) {
        if (signal?.aborted) throw authorWaitAborted();
        throw error;
      } finally {
        clearTimeout(timer);
        signal?.removeEventListener("abort", onAbort);
      }
    };
    let changeSetId: string | undefined;
    try {
      const first = await send({});
      changeSetId = runningStageJob(first, requireLiveTurnFlag);
      if (changeSetId === undefined) return first.body;
    } catch (error) {
      if (!(error instanceof AppRunClientError) || error.status !== 409) throw error;
      if (error.retryNow === true) {
        // An abandoned attempt was just released: this one is admitted at once.
        const retried = await send({});
        changeSetId = runningStageJob(retried, requireLiveTurnFlag);
        if (changeSetId === undefined) return retried.body;
      } else if (error.pollChangeSetId !== undefined && AUTHOR_STAGE_RUNNING_CODES.has(error.errorCode ?? "")) {
        // This turn's attempt is still running: wait on it instead of failing.
        changeSetId = error.pollChangeSetId;
      } else {
        throw error;
      }
    }
    while (true) {
      await waitMs(AUTHOR_POLL_INTERVAL_MS, signal);
      if (Date.now() >= deadline) {
        throw new AppRunClientError("Author build did not finish in time.", 504, "author_stage_timeout");
      }
      let reply: { status: number; body: Record<string, unknown> };
      try {
        reply = await send({ "x-author-poll-change-set": changeSetId });
      } catch (error) {
        if (error instanceof AppRunClientError) {
          // An edge or transport error (no app reason code) leaves the job running.
          if (error.errorCode === undefined && error.status >= 500) continue;
          if (error.status === 409 && AUTHOR_STAGE_RUNNING_CODES.has(error.errorCode ?? "")) continue;
          throw error;
        }
        continue;
      }
      // Once polling a confirmed live-turn job, any 202 job status keeps waiting
      // (including across a rolling deploy before every replica emits live_turn_async).
      const next = runningStageJob(reply);
      if (next === undefined) return reply.body;
      changeSetId = next;
    }
  }

  async customizePropose(
    tenantId: string,
    title: string,
    edits: Array<{ path: string; content?: string; delete?: boolean }>,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>> {
    return this.request(
      tenantId,
      "POST",
      "/api/platform/customize",
      { title, edits },
      {
        ...(authority?.sessionId
          ? { "x-authority-session-id": authority.sessionId }
          : {}),
        ...(authority?.turnId ? { "x-authority-turn-id": authority.turnId } : {}),
      },
    );
  }

  async customizeStatus(tenantId: string, changeId: string): Promise<Record<string, unknown>> {
    return this.request(
      tenantId,
      "GET",
      `/api/platform/customize/${encodeURIComponent(changeId)}`,
    );
  }

  async customizeLand(
    tenantId: string,
    changeId: string,
    commitSha: string,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>> {
    return this.request(
      tenantId,
      "POST",
      `/api/platform/customize/${encodeURIComponent(changeId)}/land`,
      { commit_sha: commitSha },
      {
        ...(authority?.sessionId
          ? { "x-authority-session-id": authority.sessionId }
          : {}),
        ...(authority?.turnId ? { "x-authority-turn-id": authority.turnId } : {}),
      },
    );
  }

  async customizeList(tenantId: string, limit: number): Promise<Record<string, unknown>> {
    return this.request(
      tenantId,
      "GET",
      `/api/platform/customize?limit=${encodeURIComponent(String(limit))}`,
    );
  }

  async customizeReadSource(tenantId: string, path: string, range?: PlatformSourceRange): Promise<Record<string, unknown>> {
    const query = range
      ? `&start_line=${encodeURIComponent(String(range.startLine))}` +
        `&max_lines=${encodeURIComponent(String(range.maxLines))}` +
        `&expected_commit=${encodeURIComponent(range.expectedCommit)}`
      : "";
    const result = await this.request(
      tenantId,
      "GET",
      `/api/platform/source?path=${encodeURIComponent(path)}${query}`,
    );
    if (range) validatePlatformSourceRange(result, path, range);
    return result;
  }

  async customizeListSource(tenantId: string, dir: string): Promise<Record<string, unknown>> {
    return this.request(
      tenantId,
      "GET",
      `/api/platform/source/tree${dir ? `?dir=${encodeURIComponent(dir)}` : ""}`,
    );
  }

  /**
   * POST /api/run → 202 {job_id, status}. With `wait`, then POLL GET /api/jobs/{id}
   * up to waitTimeoutS (default 15s) so a fast read returns its result inline. The
   * async-submit-then-poll shape (rather than ?wait=1, which blocks the app worker
   * up to the full job timeout) keeps the job_id in hand even when the budget runs
   * out — the caller gets {job_id, status} and the model can job_status later.
   */
  async submitRun(req: SubmitRunRequest & { idempotencyKey?: string }): Promise<SubmitRunResponse> {
    const response = await this.requestWithStatus(
      req.tenantId,
      "POST",
      `/api/run`,
      {
        tool: req.tool,
        params: req.params,
        dwg: req.dwg,
        catalog_digest: req.catalogDigest,
        ...(req.solveContext !== undefined ? { solve_context: req.solveContext } : {}),
        ...(req.drawingVersion !== undefined ? { dwg_version: req.drawingVersion } : {}),
        ...(req.expectedDrawingHead !== undefined
          ? { expected_drawing_head: req.expectedDrawingHead }
          : {}),
        ...(req.catalogCommit !== undefined ? { catalog_commit: req.catalogCommit } : {}),
        ...(req.effectiveCatalogDigest !== undefined
          ? { effective_catalog_digest: req.effectiveCatalogDigest }
          : {}),
        ...(req.toolManifestSha256 !== undefined
          ? { tool_manifest_sha256: req.toolManifestSha256 }
          : {}),
      },
      {
        ...(req.authoritySessionId
          ? { "x-authority-session-id": req.authoritySessionId }
          : {}),
        ...(req.authorityTurnId
          ? { "x-authority-turn-id": req.authorityTurnId }
          : {}),
        ...(typeof req.idempotencyKey === "string" && req.idempotencyKey.length > 0
          ? { "idempotency-key": req.idempotencyKey }
          : {}),
      },
    );
    if (response.status === 200 && response.body.ok === true && response.body.version) {
      const producer = response.body.producer as Record<string, unknown> | undefined;
      const version = response.body.version as Record<string, unknown>;
      return { job_id: String(producer?.request_id ?? version.version_id ?? "sync"),
        status: "complete", result: response.body.result as SubmitRunResponse["result"],
        version, drawing_mutated: true };
    }
    if (response.status !== 202) {
      throw new AppRunClientError("app run submission was not accepted", response.status);
    }
    const jobId = typeof response.body.job_id === "string"
      ? response.body.job_id.trim()
      : "";
    if (!jobId) {
      throw new AppRunClientError("app run submission omitted job identity", response.status);
    }
    let status = String(response.body.status ?? "submitted");
    if (!req.wait) return { job_id: jobId, status };

    const deadline = Date.now() + (req.waitTimeoutS ?? 15) * 1000;
    while (Date.now() < deadline) {
      const row = await this.getJob(req.tenantId, jobId);
      status = String(row.status ?? status);
      if (status === "complete" || status === "failed") {
        return {
          job_id: jobId,
          status,
          ...(row.result !== undefined
            ? { result: row.result as SubmitRunResponse["result"] }
            : {}),
        };
      }
      await new Promise((r) => setTimeout(r, 250));
    }
    return { job_id: jobId, status };
  }

  async createBlankDrawing(tenantId: string, body: import("../index.js").CreateBlankDrawingInput,
    authority: { sessionId: string; turnId: string }, idempotencyKey: string): Promise<Record<string, unknown>> {
    return (await this.requestWithStatus(tenantId, "POST", "/api/projects/blank-drawing", body,
      { "x-authority-session-id": authority.sessionId, "x-authority-turn-id": authority.turnId,
        "idempotency-key": idempotencyKey })).body;
  }

  async proposeOverlay(
    tenantId: string,
    sessionId: string,
    tokens: Record<string, string>,
    requestText: string,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>> {
    return this.request(tenantId, "POST", "/api/overlay/proposals", {
      session_id: sessionId,
      tokens,
      request_text: requestText,
    }, {
      ...(authority?.sessionId
        ? { "x-authority-session-id": authority.sessionId }
        : {}),
      ...(authority?.turnId
        ? { "x-authority-turn-id": authority.turnId }
        : {}),
    });
  }

  async requestPublication(
    tenantId: string,
    changeSetId: string,
  ): Promise<Record<string, unknown>> {
    return this.request(tenantId, "POST", "/api/author/publication-requests", {
      change_set_id: changeSetId,
    });
  }

  async getJob(tenantId: string, jobId: string): Promise<Record<string, unknown>> {
    return this.request(tenantId, "GET", `/api/jobs/${encodeURIComponent(jobId)}`);
  }

  /** POST /api/campaigns/conversation/finish. Same authority-header transport
   * as `authorTool`: the app resolves org/project from this session/turn's
   * OWN record, never from a request field. */
  async finishProject(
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
  ): Promise<Record<string, unknown>> {
    return this.request(
      tenantId,
      "POST",
      "/api/campaigns/conversation/finish",
      { ...finish },
      {
        "idempotency-key": idempotencyKey,
        ...(authority?.sessionId
          ? { "x-authority-session-id": authority.sessionId }
          : {}),
        ...(authority?.turnId
          ? { "x-authority-turn-id": authority.turnId }
          : {}),
      },
    );
  }

  /** POST /api/campaigns/conversation/status. */
  async projectCompletionStatus(
    tenantId: string,
    campaignId: string,
    releaseId?: string,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>> {
    return this.request(
      tenantId,
      "POST",
      "/api/campaigns/conversation/status",
      { campaign_id: campaignId, ...(releaseId ? { release_id: releaseId } : {}) },
      {
        ...(authority?.sessionId
          ? { "x-authority-session-id": authority.sessionId }
          : {}),
        ...(authority?.turnId
          ? { "x-authority-turn-id": authority.turnId }
          : {}),
      },
    );
  }
}
