/**
 * Fake AppRunClient - an in-memory stand-in for the harness -> app back-edge.
 * NO network. Serves a small catalog (reads + write tools, one live-APS), completes
 * dispatched jobs instantly with schema-valid section-3 envelopes, and records
 * EVERY call (method log + submit payloads) so tests can prove:
 *   - submitRun is the only side-effecting surface,
 *   - its payload is {tool, params, dwg} (a tool NAME - never code),
 *   - reads waited inline and writes did not.
 */

import type {
  AppRunClient,
  IntegrationAuthority,
  IntegrationInspectOriginalInput,
  IntegrationInspectOriginalResult,
  IntegrationImportOriginalInput,
  IntegrationImportOriginalResult,
  IntegrationToolResult,
  CapabilityEntry,
  ResultEnvelope,
  SubmitRunRequest,
  SubmitRunResponse,
  ProjectPageProposalInput,
} from "../index.js";
import { CanonicalChangeSetId } from "../index.js";
import { AppRunClientError, projectAuthorStageStatus } from "../impl/appRunClient.js";
import type { ProjectPhotoInspectionInput } from "../../agent/projectPhotoInspection.js";
import type { DeviceOperation, DeviceToolResult } from "../../agent/deviceTools.js";

export const FAKE_CATALOG: CapabilityEntry[] = [
  {
    name: "count-by-layer",
    catalog_digest: `sha256:${"1".repeat(64)}`,
    description: "Count entities per layer of the drawing.",
    capabilities: ["drawing.read"],
    params_schema: {
      type: "object",
      properties: { layer: { type: "string", description: "optional layer filter" } },
      required: [],
    },
  },
  {
    name: "list-layers",
    catalog_digest: `sha256:${"2".repeat(64)}`,
    description: "List the drawing's layer names.",
    capabilities: ["drawing.read"],
  },
  {
    name: "add-panel",
    catalog_digest: `sha256:${"3".repeat(64)}`,
    tool_manifest_sha256: `sha256:${"3".repeat(64)}`,
    catalog_commit: "a".repeat(40),
    effective_catalog_digest: "b".repeat(64),
    description: "Add a solar panel block to the drawing (writes a new version).",
    capabilities: ["drawing.read", "drawing.write"],
  },
  {
    // Mirrors the server catalog's aps_live projection so tests can exercise
    // the submit_live_solve (R4, real-USD) gate rung.
    name: "solve-live",
    catalog_digest: `sha256:${"4".repeat(64)}`,
    tool_manifest_sha256: `sha256:${"4".repeat(64)}`,
    catalog_commit: "a".repeat(40),
    effective_catalog_digest: "b".repeat(64),
    description: "Run the live APS solve on the drawing (real-USD compute).",
    capabilities: ["drawing.read", "drawing.write"],
    aps_live: true,
  },
];

function envelopeFor(tool: string): ResultEnvelope {
  return {
    ok: true,
    tool,
    version: "1.0.0",
    result: tool === "count-by-layer" ? { counts: { Panels: 3, "0": 1 }, total: 4 } : { note: `mock run of ${tool}` },
    overlay: null,
    timing_ms: 5,
    cost: null,
    error: null,
    degraded_mode: false,
  };
}

export class FakeAppRunClient implements AppRunClient {
  readonly originalCalls: Array<{ operation: string; tenantId: string; input: unknown; authority: IntegrationAuthority }> = [];
  originalInspectResult: IntegrationToolResult<IntegrationInspectOriginalResult> = { gate: { decision: "deny" } };
  originalImportResult: IntegrationToolResult<IntegrationImportOriginalResult> = { gate: { decision: "deny" } };
  async integrationInspectOriginal(tenantId: string, input: IntegrationInspectOriginalInput, authority: IntegrationAuthority) {
    this.methodLog.push("integrationInspectOriginal");
    this.originalCalls.push({ operation: "inspect", tenantId, input, authority });
    return structuredClone(this.originalInspectResult);
  }
  async integrationImportOriginal(tenantId: string, input: IntegrationImportOriginalInput, authority: IntegrationAuthority) {
    this.methodLog.push("integrationImportOriginal");
    this.originalCalls.push({ operation: "import", tenantId, input, authority });
    return structuredClone(this.originalImportResult);
  }
  readonly photoInspectionCalls: Array<{ tenantId: string; sessionId: string;
    body: ProjectPhotoInspectionInput;
    authority: { sessionId: string; turnId: string } }> = [];
  photoInspectionResult: Record<string, unknown> = {};
  async inspectProjectPhoto(
    tenantId: string, sessionId: string,
    body: ProjectPhotoInspectionInput,
    authority: { sessionId: string; turnId: string },
  ): Promise<Record<string, unknown>> {
    this.methodLog.push("inspectProjectPhoto");
    this.photoInspectionCalls.push({ tenantId, sessionId, body, authority });
    return structuredClone(this.photoInspectionResult);
  }
  readonly authorStageStatusCalls: Array<{ tenantId: string; changeSetId: string }> = [];
  /** Explicit tenant-scoped producer fixtures; a missing row never invents success. */
  readonly authorStages = new Map<string, Map<string, Record<string, unknown>>>();

  async getAuthorStageStatus(tenantId: string, changeSetId: string): Promise<Record<string, unknown>> {
    if (!CanonicalChangeSetId.safeParse(changeSetId).success) {
      throw new AppRunClientError("Author stage status unavailable.", 400);
    }
    this.methodLog.push("getAuthorStageStatus");
    this.authorStageStatusCalls.push({ tenantId, changeSetId });
    const row = this.authorStages.get(tenantId)?.get(changeSetId);
    if (!row) throw new AppRunClientError("Author stage status unavailable.", 404);
    return projectAuthorStageStatus(changeSetId, row);
  }
  readonly deviceToolCalls: Array<{
    tenantId: string; operation: DeviceOperation; body: Record<string, unknown>;
    authority: { sessionId: string; turnId: string };
  }> = [];
  deviceToolResult: DeviceToolResult = { ok: true, result: {} };

  async deviceTool(
    tenantId: string, operation: DeviceOperation, body: Record<string, unknown>,
    authority: { sessionId: string; turnId: string },
  ): Promise<DeviceToolResult> {
    this.methodLog.push("deviceTool");
    this.deviceToolCalls.push({ tenantId, operation, body, authority });
    return this.deviceToolResult;
  }
  readonly pageProposalCalls: Array<{
    tenantId: string; sessionId: string; body: ProjectPageProposalInput;
    authority: { sessionId: string; turnId: string };
  }> = [];
  pageProposalResult: Record<string, unknown> = {};

  async proposeProjectPage(
    tenantId: string, sessionId: string, body: ProjectPageProposalInput,
    authority: { sessionId: string; turnId: string },
  ): Promise<Record<string, unknown>> {
    this.methodLog.push("proposeProjectPage");
    this.pageProposalCalls.push({ tenantId, sessionId, body, authority });
    return this.pageProposalResult;
  }
  /** Every submitRun payload, verbatim (the invariant spy inspects these). */
  readonly submitCalls: SubmitRunRequest[] = [];
  readonly authorCalls: Array<{
    tenantId: string;
    description: string;
    mode: "build" | "one_off";
    idempotencyKey: string;
    target?: "branch" | "archicad" | "revit";
    /** The forwarded remaining turn budget (P4-S2c); absent when unbudgeted. */
    budgetUsd?: number;
  }> = [];
  /**
   * Optional scripted /api/author outcome (P4-S2c tests): return a body (for example
   * one carrying author_cost_usd) or throw an AppRunClientError carrying
   * authorCostUsd. Unset keeps the default authored-tool body.
   */
  authorResponder?: (call: { description: string; budgetUsd?: number }) =>
    Promise<Record<string, unknown>> | Record<string, unknown>;
  readonly publicationCalls: Array<{ tenantId: string; changeSetId: string }> = [];
  /** Ordered method-name log: proof of which surfaces were touched, and when. */
  readonly methodLog: string[] = [];
  catalog: CapabilityEntry[] = [...FAKE_CATALOG];
  drawingHead = 3;
  private readonly jobs = new Map<string, Record<string, unknown>>();
  private counter = 0;

  async getCapabilities(_tenantId: string): Promise<CapabilityEntry[]> {
    this.methodLog.push("getCapabilities");
    return this.catalog;
  }

  async getDrawingState(
    _tenantId: string,
    drawingId: string,
    what: "summary" | "versions" | "checkout",
  ): Promise<Record<string, unknown>> {
    this.methodLog.push("getDrawingState");
    if (what === "summary") {
      return { drawing_id: drawingId, layers: ["Panels", "0"], entity_total: 4 };
    }
    if (what === "versions") {
      return {
        drawing_id: drawingId,
        head: this.drawingHead,
        latest: this.drawingHead,
        versions: [{ v: this.drawingHead, tool: "add-panel", created: "2026-07-20T00:00:00Z" }],
        checkout: null,
      };
    }
    return { drawing_id: drawingId, checkout: null };
  }

  async submitRun(req: SubmitRunRequest): Promise<SubmitRunResponse> {
    this.methodLog.push("submitRun");
    this.submitCalls.push(req);
    const jobId = `job-${++this.counter}`;
    const envelope = envelopeFor(req.tool);
    this.jobs.set(jobId, {
      job_id: jobId,
      tenant_id: req.tenantId,
      tool: req.tool,
      status: "complete",
      result: envelope,
    });
    if (req.wait) {
      return { job_id: jobId, status: "complete", result: envelope };
    }
    return { job_id: jobId, status: "submitted" };
  }

  async authorTool(
    tenantId: string,
    description: string,
    mode: "build" | "one_off",
    idempotencyKey: string,
    _authority?: { sessionId?: string; turnId?: string },
    _targetToolName?: string,
    target?: "branch" | "archicad" | "revit",
    budgetUsd?: number,
  ): Promise<Record<string, unknown>> {
    this.methodLog.push("authorTool");
    this.authorCalls.push({
      tenantId, description, mode, idempotencyKey,
      ...(target !== undefined ? { target } : {}),
      ...(budgetUsd !== undefined ? { budgetUsd } : {}),
    });
    if (this.authorResponder) {
      return this.authorResponder({ description, ...(budgetUsd !== undefined ? { budgetUsd } : {}) });
    }
    return {
      tool: { name: "panel-gap-checker", capabilities: ["drawing.read"] },
      preview: "Created panel-gap-checker.",
      source: "harness",
    };
  }

  async getJob(_tenantId: string, jobId: string): Promise<Record<string, unknown>> {
    this.methodLog.push("getJob");
    const row = this.jobs.get(jobId);
    if (!row) return { job_id: jobId, status: "unknown" };
    return row;
  }

  proposeOverlayCalls: Array<{
    tenantId: string;
    sessionId: string;
    tokens: Record<string, string>;
    requestText: string;
    authority?: { sessionId?: string; turnId?: string };
  }> = [];

  async proposeOverlay(
    tenantId: string,
    sessionId: string,
    tokens: Record<string, string>,
    requestText: string,
    authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>> {
    this.proposeOverlayCalls.push({ tenantId, sessionId, tokens, requestText, authority });
    return {
      proposal_id: "fake-overlay-proposal",
      tokens,
      document_version: 0,
      expires_at: "2026-01-01T00:00:00Z",
      error: null,
    };
  }

  async requestPublication(
    tenantId: string,
    changeSetId: string,
  ): Promise<Record<string, unknown>> {
    this.methodLog.push("requestPublication");
    this.publicationCalls.push({ tenantId, changeSetId });
    return { change_set_id: changeSetId, status: "awaiting_approval" };
  }

  /** R7 self-edit calls, recorded verbatim for assertions. */
  customizeCalls: Array<{
    op: "propose" | "status" | "land" | "list" | "read_source" | "list_source";
    tenantId: string;
    title?: string;
    edits?: Array<{ path: string; content?: string; delete?: boolean }>;
    changeId?: string;
    commitSha?: string;
    limit?: number;
    path?: string;
    dir?: string;
  }> = [];

  async customizePropose(
    tenantId: string,
    title: string,
    edits: Array<{ path: string; content?: string; delete?: boolean }>,
    _authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>> {
    this.methodLog.push("customizePropose");
    this.customizeCalls.push({ op: "propose", tenantId, title, edits });
    return {
      change_id: "chg-fake-1",
      state: "Approved",
      commit_sha: "f".repeat(40),
      branch: "admin-customize/chg-fake-1",
    };
  }

  async customizeStatus(tenantId: string, changeId: string): Promise<Record<string, unknown>> {
    this.methodLog.push("customizeStatus");
    this.customizeCalls.push({ op: "status", tenantId, changeId });
    return { change_id: changeId, state: "Approved", commit_sha: "f".repeat(40) };
  }

  async customizeLand(
    tenantId: string,
    changeId: string,
    commitSha: string,
    _authority?: { sessionId?: string; turnId?: string },
  ): Promise<Record<string, unknown>> {
    this.methodLog.push("customizeLand");
    this.customizeCalls.push({ op: "land", tenantId, changeId, commitSha });
    return { change_id: changeId, state: "Landed", branch: `admin-customize/${changeId}` };
  }

  async customizeList(tenantId: string, limit: number): Promise<Record<string, unknown>> {
    this.methodLog.push("customizeList");
    this.customizeCalls.push({ op: "list", tenantId, limit });
    return {
      changes: [{ change_id: "chg-fake-1", title: "fake change", state: "Approved" }],
      count: 1,
      truncated: false,
    };
  }

  async customizeReadSource(tenantId: string, path: string): Promise<Record<string, unknown>> {
    this.methodLog.push("customizeReadSource");
    this.customizeCalls.push({ op: "read_source", tenantId, path });
    return { path, size: 12, binary: false, content: "fake-source\n" };
  }

  async customizeListSource(tenantId: string, dir: string): Promise<Record<string, unknown>> {
    this.methodLog.push("customizeListSource");
    this.customizeCalls.push({ op: "list_source", tenantId, dir });
    return {
      dir,
      entries: [{ name: "README.md", type: "file", size: 6 }],
      truncated: false,
    };
  }
}
