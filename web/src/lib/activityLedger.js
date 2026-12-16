// ---------------------------------------------------------------------------
// Project Activity Ledger (NOT-03 + VER-03).
//
// Merges existing server receipts for a project into one quiet, time-ordered
// list (newest first, bounded to 200 entries, deduped by stable record id,
// cursor-paged via existing endpoints for "Load older").
//
// VER-03: built strictly on server records (builds/jobs finished, versions
// saved, membership changes, integration changes, exports/imports, author
// stages, audit records). Never fabricates entries from client-side toasts or
// guesses timestamps when the server did not record one.
//
// NOT-03: persists ONLY a last-seen marker ({ lastSeenAt, lastSeenId }) per
// user and project in browser storage. Activity content is never written to
// storage.
// ---------------------------------------------------------------------------
import {
  authHeaders,
  config,
  getAuthorStage,
  getDrawingVersions,
  listIntegrations,
  listTenantMcpServers,
  noteUnauthorized,
  openProject,
} from '../api.js'
import {
  authorAccountScope,
  authorPointerValid,
  readInflightAuthor,
} from '../authorStagePointer.js'
import { readActiveScope } from '../auth/activeScope.js'
import { listEngineChanges } from '../engineChanges.js'
import {
  getProjectLifecycle,
  listProjectPhotos,
  listProjectReferences,
} from '../projects/api.js'
import { toEpochMs } from './buildQueue.js'
import { authorityStorage } from './serviceAuthSession.js'

export const MAX_ACTIVITY_ENTRIES = 200
export const LAST_SEEN_KEY_PREFIX = 'leaf.activity.lastSeen.v1:'

export const ACTIVITY_KINDS = Object.freeze([
  'build_finished',
  'version_saved',
  'member_changed',
  'integration_changed',
  'export_done',
  'import_done',
  'lifecycle',
  'audit',
])

const KIND_SET = new Set(ACTIVITY_KINDS)
const TONE_SET = new Set(['ok', 'warn', 'err', 'mut'])

const MAX_ID_LEN = 160
const MAX_SUMMARY_LEN = 160
const MAX_DETAIL_LEN = 120
const MAX_REF_LEN = 160
const AUDIT_FETCH_TIMEOUT_MS = 8000

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const JWT_RE = /\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b/
const BEARER_RE = /\bbearer\s+\S+/i
const SECRET_ASSIGN_RE = /\b(?:password|secret|token|api[_-]?key|client_secret|private_key)\s*[:=]\s*\S+/i

const TERMINAL_PROJECT_JOB_STATES = Object.freeze({
  succeeded: { verb: 'finished', tone: 'ok' },
  failed: { verb: 'failed', tone: 'err' },
  cancelled: { verb: 'cancelled', tone: 'mut' },
})

const TERMINAL_BROKER_JOB_STATES = Object.freeze({
  complete: { verb: 'finished', tone: 'ok' },
  failed: { verb: 'failed', tone: 'err' },
})

const TERMINAL_AUTHOR_STAGE_STATES = Object.freeze({
  staged: { verb: 'staged', tone: 'ok' },
  published: { verb: 'published', tone: 'ok' },
  failed: { verb: 'failed', tone: 'err' },
  withdrawn: { verb: 'withdrawn', tone: 'mut' },
  rejected: { verb: 'rejected', tone: 'warn' },
  rolled_back: { verb: 'rolled back', tone: 'warn' },
  cancelled: { verb: 'cancelled', tone: 'mut' },
})

const LIFECYCLE_ACTIONS = Object.freeze({
  member_invited: { kind: 'member_changed', summary: 'Member added or role updated', tone: 'ok' },
  member_revoked: { kind: 'member_changed', summary: 'Member removed', tone: 'mut' },
  project_exported: { kind: 'export_done', summary: 'Project exported', tone: 'ok' },
  project_cloned: { kind: 'export_done', summary: 'Project cloned', tone: 'ok' },
  file_put: { kind: 'import_done', summary: 'Project file saved', tone: 'ok' },
  file_deleted: { kind: 'lifecycle', summary: 'Project file deleted', tone: 'mut' },
  project_created: { kind: 'lifecycle', summary: 'Project created', tone: 'ok' },
  project_renamed: { kind: 'lifecycle', summary: 'Project renamed', tone: 'ok' },
  project_reset: { kind: 'lifecycle', summary: 'Project reset', tone: 'warn' },
  project_archived: { kind: 'lifecycle', summary: 'Project archived', tone: 'mut' },
  project_restored: { kind: 'lifecycle', summary: 'Project restored', tone: 'ok' },
  project_deleted: { kind: 'lifecycle', summary: 'Project deleted', tone: 'warn' },
})

const ENGINE_CHANGE_STATES = Object.freeze({
  accepted: { verb: 'accepted', tone: 'ok' },
  landed: { verb: 'landed', tone: 'ok' },
  live: { verb: 'live', tone: 'ok' },
  reverted: { verb: 'reverted', tone: 'warn' },
  held: { verb: 'held', tone: 'warn' },
})

const SOURCE_PRIORITY = Object.freeze({
  lifecycle: 6,
  builds: 5,
  jobs: 4,
  versions: 4,
  materials: 4,
  references: 4,
  integrations: 4,
  author: 4,
  engine_changes: 3,
  audit: 2,
})

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function cleanString(value, maxLen) {
  if (typeof value !== 'string') return null
  const compact = value.replace(/[\u0000-\u001f\u007f]+/g, ' ').replace(/\s+/g, ' ').trim()
  if (!compact) return null
  if (JWT_RE.test(compact) || BEARER_RE.test(compact) || SECRET_ASSIGN_RE.test(compact)) {
    return '[redacted]'
  }
  if (compact.length <= maxLen) return compact
  return `${compact.slice(0, Math.max(1, maxLen - 3))}...`
}

function cleanId(value) {
  if (typeof value !== 'string' && typeof value !== 'number') return null
  const raw = String(value).trim()
  if (!raw || raw.length > MAX_ID_LEN || /[\u0000-\u001f\u007f]/.test(raw)) return null
  if (JWT_RE.test(raw) || BEARER_RE.test(raw)) return null
  return raw
}

function parseTimestamp(value) {
  return toEpochMs(value)
}

function isUuid(value) {
  return typeof value === 'string' && UUID_RE.test(value.trim())
}

function normalizeScopeId(value) {
  const cleaned = cleanId(value)
  return cleaned ? cleaned.slice(0, 128) : null
}

// Stable refresh key derived strictly from primitive scope inputs so callers
// passing freshly constructed storage or services objects never trigger a
// refetch loop.
export function activityScopeKey({
  projectId = null,
  orgId = null,
  drawingId = null,
  mock = false,
  signedIn = false,
  hasServices = false,
} = {}) {
  return [
    normalizeScopeId(projectId) || '',
    normalizeScopeId(orgId) || '',
    cleanId(drawingId) || '',
    mock ? '1' : '0',
    signedIn ? '1' : '0',
    hasServices ? '1' : '0',
  ].join('|')
}

function freezeEntry({ id, kind, projectId = null, at, summary, detail = null, source, tone = 'ok', receiptRef = null }) {
  const safeId = cleanId(id)
  const safeSummary = cleanString(summary, MAX_SUMMARY_LEN)
  const safeSource = cleanString(source, 40)
  const safeAt = parseTimestamp(at)
  if (!safeId || !KIND_SET.has(kind) || !safeSummary || !safeSource || safeAt === null) return null
  return Object.freeze({
    id: safeId,
    kind,
    projectId: normalizeScopeId(projectId),
    at: safeAt,
    summary: safeSummary,
    detail: cleanString(detail, MAX_DETAIL_LEN),
    source: safeSource,
    tone: TONE_SET.has(tone) ? tone : 'mut',
    receiptRef: cleanId(receiptRef) ? String(receiptRef).trim().slice(0, MAX_REF_LEN) : null,
  })
}

// --- Server-record mappers (VER-03) ----------------------------------------

export function mapProjectJob(job, projectId = null) {
  if (!isPlainObject(job)) return null
  const jobId = cleanId(job.job_id)
  if (!jobId) return null
  const rowProjectId = normalizeScopeId(job.project_id) || normalizeScopeId(projectId)
  if (projectId && rowProjectId && rowProjectId !== projectId) return null
  const state = TERMINAL_PROJECT_JOB_STATES[String(job.status || '').toLowerCase()]
  if (!state) return null
  const at = parseTimestamp(job.updated_at) ?? parseTimestamp(job.created_at)
  if (at === null) return null
  const spineRef = cleanId(job.spine_ref)
  const tool = cleanString(job.tool_name || job.kind || 'Build', 80) || 'Build'
  const detailParts = []
  if (job.output_version_id) detailParts.push('new version')
  if (typeof job.cost_usd === 'number' && Number.isFinite(job.cost_usd) && job.cost_usd > 0) {
    detailParts.push(job.cost_usd < 0.01 ? `$${job.cost_usd.toFixed(4)}` : `$${job.cost_usd.toFixed(2)}`)
  }
  return freezeEntry({
    id: spineRef ? `build:broker:${spineRef}` : `build:job:${jobId}`,
    kind: 'build_finished',
    projectId: rowProjectId,
    at,
    summary: `${tool} ${state.verb}`,
    detail: detailParts.length ? detailParts.join(' · ') : null,
    source: 'jobs',
    tone: state.tone,
    receiptRef: jobId,
  })
}

export function mapBrokerJob(job, { projectId = null, allowUnscoped = false, linkedRefs = null } = {}) {
  if (!isPlainObject(job)) return null
  const jobId = cleanId(job.job_id)
  if (!jobId) return null
  const rowProjectId = normalizeScopeId(job.project_id)
  if (projectId) {
    if (rowProjectId && rowProjectId !== projectId) return null
    if (!rowProjectId && !allowUnscoped && !(linkedRefs instanceof Set && linkedRefs.has(jobId))) return null
  }
  const state = TERMINAL_BROKER_JOB_STATES[String(job.status || '').toLowerCase()]
  if (!state) return null
  const at = parseTimestamp(job.finished_at) ?? parseTimestamp(job.updated_at) ?? parseTimestamp(job.created_at)
  if (at === null) return null
  const tool = cleanString(job.tool || 'Build', 80) || 'Build'
  const degraded = job.status === 'complete' && Boolean(job.degraded_mode)
  const tone = degraded ? 'warn' : state.tone
  const detail = degraded ? 'local fallback' : (job.status === 'failed' ? cleanString(job.error?.error_code, 64) : null)
  return freezeEntry({
    id: `build:broker:${jobId}`,
    kind: 'build_finished',
    projectId: rowProjectId || normalizeScopeId(projectId),
    at,
    summary: `${tool} ${degraded ? 'finished with fallback' : state.verb}`,
    detail,
    source: 'jobs',
    tone,
    receiptRef: jobId,
  })
}

export function mapBuildRecord(record, { projectId = null, allowUnscoped = false, linkedRefs = null } = {}) {
  if (!isPlainObject(record)) return null
  const id = cleanId(record.id)
  const lane = cleanString(record.lane, 24)
  if (!id || !lane) return null
  if (record.state !== 'done' && record.state !== 'failed') return null
  const rowProjectId = normalizeScopeId(record.project_id)
  if (projectId) {
    if (rowProjectId && rowProjectId !== projectId) return null
    if (!rowProjectId && !allowUnscoped && !(linkedRefs instanceof Set && linkedRefs.has(id))) return null
  }
  const receipts = Array.isArray(record.receipts) ? record.receipts : []
  let receiptAt = null
  let receiptRef = null
  for (const r of receipts) {
    if (!isPlainObject(r)) continue
    if (!receiptRef && cleanId(r.ref)) receiptRef = cleanId(r.ref)
    const ts = parseTimestamp(r.at)
    if (ts !== null && (receiptAt === null || ts > receiptAt)) receiptAt = ts
  }
  const started = parseTimestamp(record.started)
  const elapsed = typeof record.elapsed_ms === 'number' && Number.isFinite(record.elapsed_ms) && record.elapsed_ms >= 0
    ? Math.round(record.elapsed_ms)
    : null
  const at = receiptAt ?? (started !== null && elapsed !== null ? started + elapsed : started)
  if (at === null) return null
  const title = cleanString(record.title || id, 80) || id
  const verb = record.state === 'failed' ? 'failed' : 'finished'
  const badges = []
  if (record.terminal?.verified) badges.push('verified')
  if (record.terminal?.promoted) badges.push('promoted')
  if (!badges.length && record.status?.detail) {
    const d = cleanString(record.status.detail, 64)
    if (d) badges.push(d)
  }
  return freezeEntry({
    id: `build:${lane}:${id}`,
    kind: 'build_finished',
    projectId: rowProjectId || normalizeScopeId(projectId),
    at,
    summary: `${title} ${verb}`,
    detail: badges.length ? badges.join(' · ') : null,
    source: 'builds',
    tone: record.state === 'failed' ? (record.status?.tint === 'warn' ? 'warn' : 'err') : (record.status?.tint || 'ok'),
    receiptRef: receiptRef || id,
  })
}

export function mapBuiltTool(tool, projectId = null) {
  if (!isPlainObject(tool)) return null
  const toolId = cleanId(tool.tool_id)
  if (!toolId) return null
  const rowProjectId = normalizeScopeId(tool.project_id) || normalizeScopeId(projectId)
  if (projectId && rowProjectId && rowProjectId !== projectId) return null
  const at = parseTimestamp(tool.created_at)
  if (at === null) return null
  const name = cleanString(tool.name || toolId, 80) || toolId
  const version = cleanString(tool.version, 32)
  return freezeEntry({
    id: `built-tool:${toolId}`,
    kind: 'build_finished',
    projectId: rowProjectId,
    at,
    summary: `Tool published: ${name}`,
    detail: version ? `v${version}` : null,
    source: 'author',
    tone: 'ok',
    receiptRef: toolId,
  })
}

export function mapAuthorStage(stage, projectId = null) {
  if (!isPlainObject(stage)) return null
  const receipt = isPlainObject(stage.receipt) ? stage.receipt : stage
  const changeSetId = cleanId(receipt.change_set_id || stage.change_set_id)
  if (!changeSetId) return null
  const rawStatus = String(receipt.state || stage.status || '').toLowerCase()
  const mapped = TERMINAL_AUTHOR_STAGE_STATES[rawStatus]
  if (!mapped) return null
  const at = parseTimestamp(receipt.updated_at)
    ?? parseTimestamp(receipt.published_at)
    ?? parseTimestamp(receipt.staged_at)
    ?? parseTimestamp(receipt.created_at)
    ?? parseTimestamp(stage.updated_at)
    ?? parseTimestamp(stage.created_at)
  if (at === null) return null
  const toolName = cleanString(stage.tool?.name || receipt.tool_name || stage.target_tool_name, 80)
  return freezeEntry({
    id: `author-stage:${changeSetId}`,
    kind: 'build_finished',
    projectId: normalizeScopeId(stage.project_id) || normalizeScopeId(projectId),
    at,
    summary: toolName ? `Author build ${mapped.verb}: ${toolName}` : `Author build ${mapped.verb}`,
    detail: changeSetId.slice(0, 12),
    source: 'author',
    tone: mapped.tone,
    receiptRef: changeSetId,
  })
}

export function mapDrawingVersion(version, projectId = null) {
  if (!isPlainObject(version)) return null
  const versionId = cleanId(version.version_id)
  if (!versionId) return null
  const rowProjectId = normalizeScopeId(version.project_id) || normalizeScopeId(projectId)
  if (projectId && rowProjectId && rowProjectId !== projectId) return null
  const at = parseTimestamp(version.created_at)
  if (at === null) return null
  const seq = Number.isInteger(version.seq) ? `v${version.seq}` : versionId.slice(0, 8)
  const provenance = isPlainObject(version.provenance) ? version.provenance : {}
  const origin = String(provenance.source || provenance.action || provenance.kind || '').toLowerCase()
  const imported = origin.includes('import') || origin.includes('upload')
  const tool = cleanString(provenance.tool || provenance.tool_name, 64)
  return freezeEntry({
    id: `version:${versionId}`,
    kind: imported ? 'import_done' : 'version_saved',
    projectId: rowProjectId,
    at,
    summary: imported ? `Drawing imported (${seq})` : `Version ${seq} saved`,
    detail: tool || null,
    source: 'versions',
    tone: 'ok',
    receiptRef: versionId,
  })
}

export function mapDrawingManifestVersion(row, { drawingId = null, projectId = null } = {}) {
  if (!isPlainObject(row)) return null
  const v = row.v
  if (!Number.isInteger(v) || v < 0) return null
  const at = parseTimestamp(row.created)
  if (at === null) return null
  const scopeDrawing = cleanId(drawingId) || 'drawing'
  const tool = cleanString(row.tool, 64)
  const note = cleanString(row.note, 80)
  return freezeEntry({
    id: `drawing-version:${scopeDrawing}:${v}`,
    kind: 'version_saved',
    projectId: normalizeScopeId(projectId),
    at,
    summary: `Version v${v} saved`,
    detail: tool || note || null,
    source: 'versions',
    tone: 'ok',
    receiptRef: cleanId(row.workitem_id) || cleanId(row.sha256)?.slice(0, 12) || `v${v}`,
  })
}

export function mapLifecycleReceipt(receipt, projectId = null) {
  if (!isPlainObject(receipt)) return null
  const receiptId = cleanId(receipt.receipt_id || receipt.id)
  if (!receiptId) return null
  const rowProjectId = normalizeScopeId(receipt.project_id) || normalizeScopeId(projectId)
  if (projectId && rowProjectId && rowProjectId !== projectId) return null
  const action = String(receipt.action || receipt.kind || '').trim().toLowerCase()
  if (!action) return null
  const at = parseTimestamp(receipt.created_at ?? receipt.time)
  if (at === null) return null
  const known = LIFECYCLE_ACTIONS[action]
  const fallbackLabel = cleanString(action.replace(/_/g, ' '), 80) || 'Project update'
  const summary = known ? known.summary : `${fallbackLabel[0].toUpperCase()}${fallbackLabel.slice(1)}`
  return freezeEntry({
    id: `lifecycle:${receiptId}`,
    kind: known ? known.kind : 'lifecycle',
    projectId: rowProjectId,
    at,
    summary,
    detail: null,
    source: 'lifecycle',
    tone: known ? known.tone : 'mut',
    receiptRef: receiptId,
  })
}

export function mapDrawingArtifact(artifact, projectId = null) {
  if (!isPlainObject(artifact)) return null
  const artifactId = cleanId(artifact.artifact_id || artifact.drawing_id)
  if (!artifactId) return null
  const rowProjectId = normalizeScopeId(artifact.project_id) || normalizeScopeId(projectId)
  if (projectId && rowProjectId && rowProjectId !== projectId) return null
  const at = parseTimestamp(artifact.created_at)
  if (at === null) return null
  const name = cleanString(artifact.name || artifact.filename, 80)
  return freezeEntry({
    id: `artifact:${artifactId}`,
    kind: 'import_done',
    projectId: rowProjectId,
    at,
    summary: name ? `Drawing imported: ${name}` : 'Drawing imported',
    detail: null,
    source: 'versions',
    tone: 'ok',
    receiptRef: artifactId,
  })
}

export function mapMaterialImport(material, projectId = null) {
  if (!isPlainObject(material)) return null
  const materialId = cleanId(material.material_id)
  if (!materialId) return null
  const at = parseTimestamp(material.created_at)
  if (at === null) return null
  const name = cleanString(material.name, 80)
  return freezeEntry({
    id: `material:${materialId}`,
    kind: 'import_done',
    projectId: normalizeScopeId(material.project_id) || normalizeScopeId(projectId),
    at,
    summary: name ? `Photo imported: ${name}` : 'Photo imported',
    detail: cleanString(material.media_type, 40),
    source: 'materials',
    tone: 'ok',
    receiptRef: materialId,
  })
}

export function mapReferenceImport(material, projectId = null) {
  if (!isPlainObject(material)) return null
  const materialId = cleanId(material.material_id)
  if (!materialId) return null
  const rowProjectId = normalizeScopeId(material.project_id) || normalizeScopeId(projectId)
  if (projectId && rowProjectId && rowProjectId !== projectId) return null
  const at = parseTimestamp(material.created_at)
  if (at === null) return null
  const name = cleanString(material.name, 80)
  return freezeEntry({
    id: `reference:${materialId}`,
    kind: 'import_done',
    projectId: rowProjectId,
    at,
    summary: name ? `Reference imported: ${name}` : 'Reference file imported',
    detail: cleanString(material.media_type, 40),
    source: 'references',
    tone: 'ok',
    receiptRef: materialId,
  })
}

export function mapIntegration(row, projectId = null) {
  if (!isPlainObject(row)) return null
  const id = cleanId(row.id)
  if (!id) return null
  const updated = parseTimestamp(row.updated_at)
  const created = parseTimestamp(row.created_at)
  const at = updated ?? created
  if (at === null) return null
  const label = cleanString(row.label || row.slug || row.host, 80) || 'Integration'
  const state = String(row.state || '').toLowerCase()
  const changed = updated !== null && created !== null && updated > created
  const verb = state === 'error'
    ? 'reported an error'
    : state === 'connected'
      ? (changed ? 'updated' : 'connected')
      : (changed ? 'updated' : 'added')
  return freezeEntry({
    id: `integration:${id}:${at}`,
    kind: 'integration_changed',
    projectId: normalizeScopeId(projectId),
    at,
    summary: `Integration ${verb}: ${label}`,
    detail: cleanString(row.host, 64),
    source: 'integrations',
    tone: state === 'error' ? 'err' : state === 'connected' ? 'ok' : 'mut',
    receiptRef: id,
  })
}

export function mapMcpServer(server, projectId = null) {
  if (!isPlainObject(server)) return null
  const id = cleanId(server.id)
  if (!id) return null
  const at = parseTimestamp(server.linked_at)
  if (at === null) return null
  const label = cleanString(server.label || server.host, 80) || 'Service'
  const state = String(server.state || '').toLowerCase()
  return freezeEntry({
    id: `mcp-server:${id}:${at}`,
    kind: 'integration_changed',
    projectId: normalizeScopeId(projectId),
    at,
    summary: `Service ${state === 'connected' ? 'connected' : 'linked'}: ${label}`,
    detail: cleanString(server.host, 64),
    source: 'integrations',
    tone: state === 'error' ? 'err' : state === 'connected' ? 'ok' : 'mut',
    receiptRef: id,
  })
}

export function mapAuditRecord(record, { projectId = null, allowUnscoped = false } = {}) {
  if (!isPlainObject(record)) return null
  const at = parseTimestamp(record.ts ?? record.created_at)
  if (at === null) return null
  const extra = isPlainObject(record.extra) ? record.extra : {}
  const rowProjectId = normalizeScopeId(record.project_id || extra.project_id)
  if (projectId) {
    if (rowProjectId && rowProjectId !== projectId) return null
    if (!rowProjectId && !allowUnscoped) return null
  }
  const action = cleanString(record.action || record.tool, 64)
  if (!action) return null
  const decision = String(record.decision || '').toLowerCase()
  const lower = action.toLowerCase()
  let kind = 'audit'
  if (lower.includes('integration') || lower.includes('mcp')) kind = 'integration_changed'
  else if (lower.includes('member')) kind = 'member_changed'
  else if (lower.includes('export')) kind = 'export_done'
  else if (lower.includes('import') || lower.includes('upload')) kind = 'import_done'
  else if (lower.includes('version') || lower.includes('save')) kind = 'version_saved'
  else if (lower.includes('build') || lower.includes('author')) kind = 'build_finished'

  const stableKey = cleanId(record.id)
    || `${cleanId(record.session_id) || 's'}:${cleanId(record.turn_id) || '0'}:${at}:${action}`
  const tone = decision === 'denied' || decision === 'blocked' || decision === 'failed'
    ? 'warn'
    : 'ok'
  return freezeEntry({
    id: `audit:${stableKey}`,
    kind,
    projectId: rowProjectId || normalizeScopeId(projectId),
    at,
    summary: `${action}${decision ? ` (${decision})` : ''}`,
    detail: cleanString(record.reason, 80),
    source: 'audit',
    tone,
    receiptRef: cleanId(record.id) || cleanId(record.turn_id) || null,
  })
}

export function mapEngineChange(card, projectId = null) {
  if (!isPlainObject(card)) return null
  const cardId = cleanId(card.card_id)
  if (!cardId) return null
  const at = parseTimestamp(card.created_at)
  if (at === null) return null
  const state = ENGINE_CHANGE_STATES[String(card.state || '').toLowerCase()] || { verb: 'updated', tone: 'mut' }
  const title = cleanString(card.title || card.feature_id || cardId, 96) || cardId
  return freezeEntry({
    id: `engine-change:${cardId}`,
    kind: 'build_finished',
    projectId: normalizeScopeId(projectId),
    at,
    summary: `Engine change ${state.verb}: ${title}`,
    detail: cleanString(card.feature_id, 48),
    source: 'engine_changes',
    tone: state.tone,
    receiptRef: cardId,
  })
}

// --- Merge, dedupe, sort, bound --------------------------------------------

function entryScore(entry) {
  return (SOURCE_PRIORITY[entry.source] || 1) * 10
    + (entry.receiptRef ? 3 : 0)
    + (entry.detail ? 2 : 0)
}

export function mergeActivityEntries(existing = [], incoming = [], { projectId = null, maxEntries = MAX_ACTIVITY_ENTRIES } = {}) {
  const cap = Math.max(1, Math.min(Math.floor(Number(maxEntries) || MAX_ACTIVITY_ENTRIES), MAX_ACTIVITY_ENTRIES))
  const scopeProject = normalizeScopeId(projectId)
  const byId = new Map()

  const ingest = (list) => {
    if (!Array.isArray(list)) return
    for (const raw of list) {
      if (!isPlainObject(raw)) continue
      const entry = freezeEntry(raw)
      if (!entry) continue
      if (scopeProject && entry.projectId && entry.projectId !== scopeProject) continue
      const prev = byId.get(entry.id)
      if (!prev) {
        byId.set(entry.id, entry)
      } else {
        const nextScore = entryScore(entry)
        const prevScore = entryScore(prev)
        if (nextScore > prevScore || (nextScore === prevScore && entry.at >= prev.at)) {
          byId.set(entry.id, entry)
        }
      }
    }
  }

  ingest(existing)
  ingest(incoming)

  return [...byId.values()]
    .sort((a, b) => (b.at - a.at) || a.id.localeCompare(b.id))
    .slice(0, cap)
}

// --- Last-seen marker persistence (NEVER persists content) -----------------

function defaultStorage() {
  try { return authorityStorage() } catch { return null }
}

function safeUserKey(userId) {
  const raw = typeof userId === 'string' ? userId.trim() : ''
  if (!raw || raw.length > 256 || JWT_RE.test(raw) || BEARER_RE.test(raw)) return null
  return encodeURIComponent(raw)
}

export function resolveActivityUserKey(explicitUserId = null, storage = defaultStorage()) {
  if (typeof explicitUserId === 'string' && explicitUserId.trim()) {
    return safeUserKey(explicitUserId)
  }
  const active = readActiveScope(storage)
  if (typeof active === 'string' && active.trim()) {
    return safeUserKey(active)
  }
  return null
}

export function lastSeenStorageKey(userId, projectId) {
  const userKey = safeUserKey(userId)
  const projKey = normalizeScopeId(projectId)
  if (!userKey || !projKey) return null
  return `${LAST_SEEN_KEY_PREFIX}${userKey}:${encodeURIComponent(projKey)}`
}

export function readLastSeenMarker(userId, projectId, storage = defaultStorage()) {
  const key = lastSeenStorageKey(userId, projectId)
  if (!key || !storage) return null
  try {
    const raw = storage.getItem(key)
    if (!raw) return null
    const parsed = JSON.parse(raw)
    if (!isPlainObject(parsed)) return null
    const lastSeenAt = parseTimestamp(parsed.lastSeenAt)
    if (lastSeenAt === null) return null
    const lastSeenId = parsed.lastSeenId == null ? null : cleanId(parsed.lastSeenId)
    return Object.freeze({ lastSeenAt, lastSeenId })
  } catch {
    return null
  }
}

export function writeLastSeenMarker(userId, projectId, marker, storage = defaultStorage()) {
  const key = lastSeenStorageKey(userId, projectId)
  if (!key || !storage || !isPlainObject(marker)) return null
  const lastSeenAt = parseTimestamp(marker.lastSeenAt)
  if (lastSeenAt === null) return null
  const lastSeenId = marker.lastSeenId == null ? null : cleanId(marker.lastSeenId)
  const payload = Object.freeze({ lastSeenAt, lastSeenId })
  try {
    // Store ONLY the two marker fields. Activity entries and content are never persisted.
    storage.setItem(key, JSON.stringify({ lastSeenAt: payload.lastSeenAt, lastSeenId: payload.lastSeenId }))
    return payload
  } catch {
    return null
  }
}

export function clearLastSeenMarker(userId, projectId, storage = defaultStorage()) {
  const key = lastSeenStorageKey(userId, projectId)
  if (!key || !storage) return
  try { storage.removeItem(key) } catch { /* best effort */ }
}

export function markActivitySeen(userId, projectId, entries = [], storage = defaultStorage()) {
  const list = Array.isArray(entries) ? entries : []
  if (!list.length) return readLastSeenMarker(userId, projectId, storage)
  let newest = null
  for (const item of list) {
    if (!isPlainObject(item)) continue
    const ts = parseTimestamp(item.at)
    const id = cleanId(item.id)
    if (ts === null || !id) continue
    if (!newest || ts > newest.at || (ts === newest.at && id < newest.id)) {
      newest = { at: ts, id }
    }
  }
  if (!newest) return readLastSeenMarker(userId, projectId, storage)
  const prev = readLastSeenMarker(userId, projectId, storage)
  if (prev && prev.lastSeenAt > newest.at) return prev
  return writeLastSeenMarker(userId, projectId, { lastSeenAt: newest.at, lastSeenId: newest.id }, storage)
}

export function partitionActivityBySeen(entries = [], marker = null) {
  const list = Array.isArray(entries) ? entries : []
  if (!marker || parseTimestamp(marker.lastSeenAt) === null) {
    return { missed: [], earlier: list }
  }
  const seenAt = parseTimestamp(marker.lastSeenAt)
  const seenId = marker.lastSeenId || null
  const missed = []
  const earlier = []
  for (const entry of list) {
    if (!isPlainObject(entry)) continue
    const isNewer = entry.at > seenAt || (entry.at === seenAt && seenId !== null && entry.id !== seenId && entry.id < seenId)
    if (isNewer) missed.push(entry)
    else earlier.push(entry)
  }
  return { missed, earlier }
}

// --- Server-backed loading and cursor paging -------------------------------

async function fetchAgentAudit({ limit = 50, signal } = {}) {
  const controller = new AbortController()
  const onAbort = () => controller.abort()
  signal?.addEventListener?.('abort', onAbort, { once: true })
  const timer = setTimeout(() => controller.abort(), AUDIT_FETCH_TIMEOUT_MS)
  try {
    const headers = { 'X-Tenant-Id': config.tenant, ...authHeaders() }
    const path = `/api/agent/audit?limit=${Math.max(1, Math.min(200, Math.floor(Number(limit) || 50)))}`
    const res = await fetch(`${config.apiBase}${path}`, {
      method: 'GET',
      cache: 'no-store',
      headers,
      signal: controller.signal,
    })
    noteUnauthorized(res, path, headers.Authorization, { fatal: false })
    if (!res.ok) return { records: [] }
    const body = await res.json().catch(() => null)
    return { records: Array.isArray(body?.records) ? body.records : [] }
  } catch {
    return { records: [] }
  } finally {
    clearTimeout(timer)
    signal?.removeEventListener?.('abort', onAbort)
  }
}

export function createDefaultActivityServices() {
  return {
    openProject: (projectId, orgId) => openProject(projectId, orgId),
    getProjectLifecycle: (projectId) => getProjectLifecycle(projectId),
    listProjectPhotos: (projectId, opts) => listProjectPhotos(projectId, opts),
    listProjectReferences: (projectId, opts) => listProjectReferences(projectId, opts),
    getDrawingVersions: (drawingId) => getDrawingVersions(false, drawingId),
    listIntegrations: () => listIntegrations(),
    listTenantMcpServers: () => listTenantMcpServers(),
    getAuthorStage: (changeSetId, signal) => getAuthorStage(changeSetId, signal),
    listAgentAudit: (opts) => fetchAgentAudit(opts),
    listEngineChanges: (opts) => listEngineChanges(opts),
  }
}

function collectWorkspaceEntries(workspace, projectId) {
  if (!isPlainObject(workspace)) return { entries: [], linkedRefs: new Set() }
  const entries = []
  const linkedRefs = new Set()
  for (const job of Array.isArray(workspace.jobs) ? workspace.jobs : []) {
    if (cleanId(job?.spine_ref)) linkedRefs.add(cleanId(job.spine_ref))
    const mapped = mapProjectJob(job, projectId)
    if (mapped) entries.push(mapped)
  }
  for (const version of Array.isArray(workspace.drawing_versions) ? workspace.drawing_versions : []) {
    const mapped = mapDrawingVersion(version, projectId)
    if (mapped) entries.push(mapped)
  }
  for (const tool of Array.isArray(workspace.built_tools) ? workspace.built_tools : []) {
    const mapped = mapBuiltTool(tool, projectId)
    if (mapped) entries.push(mapped)
  }
  for (const artifact of Array.isArray(workspace.drawing_artifacts) ? workspace.drawing_artifacts : []) {
    const mapped = mapDrawingArtifact(artifact, projectId)
    if (mapped) entries.push(mapped)
  }
  for (const receipt of Array.isArray(workspace.receipts) ? workspace.receipts : []) {
    const mapped = mapLifecycleReceipt(receipt, projectId)
    if (mapped) entries.push(mapped)
  }
  return { entries, linkedRefs }
}

function hasAnyCursor(cursors) {
  return Boolean(cursors && (cursors.materials || cursors.references || cursors.engineChanges))
}

export function mergeLiveReceipts(
  existing = [],
  {
    projectId = null,
    liveJobs = [],
    liveBuilds = [],
    liveMcpServers = [],
    linkedRefs = null,
    maxEntries = MAX_ACTIVITY_ENTRIES,
  } = {},
) {
  const scopeProject = normalizeScopeId(projectId)
  const incoming = []
  for (const job of Array.isArray(liveJobs) ? liveJobs : []) {
    const mapped = mapBrokerJob(job, { projectId: scopeProject, allowUnscoped: !scopeProject, linkedRefs })
    if (mapped) incoming.push(mapped)
  }
  for (const build of Array.isArray(liveBuilds) ? liveBuilds : []) {
    const mapped = mapBuildRecord(build, { projectId: scopeProject, allowUnscoped: !scopeProject, linkedRefs })
    if (mapped) incoming.push(mapped)
  }
  for (const server of Array.isArray(liveMcpServers) ? liveMcpServers : []) {
    const mapped = mapMcpServer(server, scopeProject)
    if (mapped) incoming.push(mapped)
  }
  return mergeActivityEntries(existing, incoming, { projectId: scopeProject, maxEntries })
}

export async function loadActivityLedger({
  projectId,
  orgId = null,
  drawingId = null,
  workspace = null,
  liveJobs = [],
  liveBuilds = [],
  liveMcpServers = [],
  authorChangeSetId = null,
  includeIntegrations = true,
  includeAudit = true,
  includeEngineChanges = false,
  maxEntries = MAX_ACTIVITY_ENTRIES,
  signal = undefined,
  services = null,
  storage = defaultStorage(),
} = {}) {
  const scopeProject = normalizeScopeId(projectId)
  const cap = Math.max(1, Math.min(Math.floor(Number(maxEntries) || MAX_ACTIVITY_ENTRIES), MAX_ACTIVITY_ENTRIES))
  const svc = { ...createDefaultActivityServices(), ...(services || {}) }

  const entries = []
  const unavailable = []
  const cursors = { materials: null, references: null, engineChanges: null }
  const linkedRefs = new Set()

  if (workspace) {
    const fromWorkspace = collectWorkspaceEntries(workspace, scopeProject)
    entries.push(...fromWorkspace.entries)
    for (const ref of fromWorkspace.linkedRefs) linkedRefs.add(ref)
  }

  let stageId = cleanId(authorChangeSetId)
  if (!stageId) {
    try {
      const pointer = readInflightAuthor(storage)
      const scope = authorAccountScope(config.tenant, storage)
      if (authorPointerValid(pointer, scope) && cleanId(pointer?.change_set_id)) {
        stageId = cleanId(pointer.change_set_id)
      }
    } catch { /* ignore pointer read error */ }
  }

  const tasks = []

  if (scopeProject && !workspace && typeof svc.openProject === 'function') {
    tasks.push(['workspace', svc.openProject(scopeProject, orgId)])
  }
  if (scopeProject && isUuid(scopeProject)) {
    if (typeof svc.getProjectLifecycle === 'function') {
      tasks.push(['lifecycle', svc.getProjectLifecycle(scopeProject)])
    }
    if (typeof svc.listProjectPhotos === 'function') {
      tasks.push(['materials', svc.listProjectPhotos(scopeProject, { signal })])
    }
    if (typeof svc.listProjectReferences === 'function') {
      tasks.push(['references', svc.listProjectReferences(scopeProject, { signal })])
    }
  }
  if (drawingId && typeof svc.getDrawingVersions === 'function') {
    tasks.push(['versions', svc.getDrawingVersions(drawingId)])
  }
  if (includeIntegrations && typeof svc.listIntegrations === 'function') {
    tasks.push(['integrations', svc.listIntegrations()])
  }
  if (includeIntegrations && (!Array.isArray(liveMcpServers) || liveMcpServers.length === 0)
    && typeof svc.listTenantMcpServers === 'function') {
    tasks.push(['mcp', svc.listTenantMcpServers()])
  }
  if (stageId && typeof svc.getAuthorStage === 'function') {
    tasks.push(['author', svc.getAuthorStage(stageId, signal)])
  }
  if (includeAudit && typeof svc.listAgentAudit === 'function') {
    tasks.push(['audit', svc.listAgentAudit({ limit: 50, signal })])
  }
  if (includeEngineChanges && typeof svc.listEngineChanges === 'function') {
    tasks.push(['engineChanges', svc.listEngineChanges({ limit: 25 })])
  }

  const settled = await Promise.allSettled(tasks.map(([, promise]) => promise))

  for (let i = 0; i < tasks.length; i += 1) {
    const [name] = tasks[i]
    const outcome = settled[i]
    if (outcome.status !== 'fulfilled' || !outcome.value) {
      const status = outcome.status === 'rejected' ? Number(outcome.reason?.status) : null
      // 400/401/403/404 are expected when a feature or auth seam is off for this caller.
      if (outcome.status === 'rejected' && ![400, 401, 403, 404].includes(status)) {
        unavailable.push(name)
      }
      continue
    }
    const data = outcome.value
    if (name === 'workspace') {
      const fromWorkspace = collectWorkspaceEntries(data, scopeProject)
      entries.push(...fromWorkspace.entries)
      for (const ref of fromWorkspace.linkedRefs) linkedRefs.add(ref)
    } else if (name === 'lifecycle') {
      for (const receipt of Array.isArray(data.receipts) ? data.receipts : []) {
        const mapped = mapLifecycleReceipt(receipt, scopeProject)
        if (mapped) entries.push(mapped)
      }
    } else if (name === 'materials') {
      for (const item of Array.isArray(data.materials) ? data.materials : []) {
        const mapped = mapMaterialImport(item, scopeProject)
        if (mapped) entries.push(mapped)
      }
      cursors.materials = cleanId(data.next_cursor) || null
    } else if (name === 'references') {
      for (const item of Array.isArray(data.materials) ? data.materials : []) {
        const mapped = mapReferenceImport(item, scopeProject)
        if (mapped) entries.push(mapped)
      }
      cursors.references = cleanId(data.next_cursor) || null
    } else if (name === 'versions') {
      for (const row of Array.isArray(data.versions) ? data.versions : []) {
        const mapped = mapDrawingManifestVersion(row, { drawingId, projectId: scopeProject })
        if (mapped) entries.push(mapped)
      }
    } else if (name === 'integrations') {
      for (const row of Array.isArray(data.integrations) ? data.integrations : []) {
        const mapped = mapIntegration(row, scopeProject)
        if (mapped) entries.push(mapped)
      }
    } else if (name === 'mcp') {
      for (const row of Array.isArray(data) ? data : (Array.isArray(data.servers) ? data.servers : [])) {
        const mapped = mapMcpServer(row, scopeProject)
        if (mapped) entries.push(mapped)
      }
    } else if (name === 'author') {
      const mapped = mapAuthorStage(data, scopeProject)
      if (mapped) entries.push(mapped)
    } else if (name === 'audit') {
      for (const rec of Array.isArray(data.records) ? data.records : []) {
        const mapped = mapAuditRecord(rec, { projectId: scopeProject, allowUnscoped: !scopeProject })
        if (mapped) entries.push(mapped)
      }
    } else if (name === 'engineChanges' && data.kind === 'ok') {
      for (const card of Array.isArray(data.cards) ? data.cards : []) {
        const mapped = mapEngineChange(card, scopeProject)
        if (mapped) entries.push(mapped)
      }
      cursors.engineChanges = cleanId(data.next_cursor) || null
    }
  }

  for (const job of Array.isArray(liveJobs) ? liveJobs : []) {
    const mapped = mapBrokerJob(job, { projectId: scopeProject, allowUnscoped: !scopeProject, linkedRefs })
    if (mapped) entries.push(mapped)
  }
  for (const build of Array.isArray(liveBuilds) ? liveBuilds : []) {
    const mapped = mapBuildRecord(build, { projectId: scopeProject, allowUnscoped: !scopeProject, linkedRefs })
    if (mapped) entries.push(mapped)
  }
  for (const server of Array.isArray(liveMcpServers) ? liveMcpServers : []) {
    const mapped = mapMcpServer(server, scopeProject)
    if (mapped) entries.push(mapped)
  }

  const merged = mergeActivityEntries([], entries, { projectId: scopeProject, maxEntries: cap })
  const capped = merged.length >= cap
  return {
    projectId: scopeProject,
    entries: merged,
    linkedRefs,
    cursors,
    hasOlder: !capped && hasAnyCursor(cursors),
    capped,
    unavailable,
  }
}

export async function loadOlderActivity({
  projectId,
  state,
  maxEntries = MAX_ACTIVITY_ENTRIES,
  signal = undefined,
  services = null,
} = {}) {
  const scopeProject = normalizeScopeId(projectId ?? state?.projectId)
  const cap = Math.max(1, Math.min(Math.floor(Number(maxEntries) || MAX_ACTIVITY_ENTRIES), MAX_ACTIVITY_ENTRIES))
  const existing = Array.isArray(state?.entries) ? state.entries : []
  const prevCursors = {
    materials: cleanId(state?.cursors?.materials) || null,
    references: cleanId(state?.cursors?.references) || null,
    engineChanges: cleanId(state?.cursors?.engineChanges) || null,
  }
  if (existing.length >= cap || !hasAnyCursor(prevCursors)) {
    return {
      projectId: scopeProject,
      entries: existing.slice(0, cap),
      cursors: prevCursors,
      hasOlder: false,
      capped: existing.length >= cap,
      unavailable: [],
    }
  }

  const svc = { ...createDefaultActivityServices(), ...(services || {}) }
  const tasks = []
  if (scopeProject && isUuid(scopeProject) && prevCursors.materials && typeof svc.listProjectPhotos === 'function') {
    tasks.push(['materials', prevCursors.materials, svc.listProjectPhotos(scopeProject, { cursor: prevCursors.materials, signal })])
  }
  if (scopeProject && isUuid(scopeProject) && prevCursors.references && typeof svc.listProjectReferences === 'function') {
    tasks.push(['references', prevCursors.references, svc.listProjectReferences(scopeProject, { cursor: prevCursors.references, signal })])
  }
  if (prevCursors.engineChanges && typeof svc.listEngineChanges === 'function') {
    tasks.push(['engineChanges', prevCursors.engineChanges, svc.listEngineChanges({ before: prevCursors.engineChanges, limit: 25 })])
  }

  const settled = await Promise.allSettled(tasks.map(([, , promise]) => promise))
  const incoming = []
  const nextCursors = { ...prevCursors }
  const unavailable = []

  for (let i = 0; i < tasks.length; i += 1) {
    const [name, sentCursor] = tasks[i]
    const outcome = settled[i]
    if (outcome.status !== 'fulfilled' || !outcome.value) {
      unavailable.push(name)
      continue
    }
    const data = outcome.value
    if (name === 'materials') {
      for (const item of Array.isArray(data.materials) ? data.materials : []) {
        const mapped = mapMaterialImport(item, scopeProject)
        if (mapped) incoming.push(mapped)
      }
      const next = cleanId(data.next_cursor) || null
      nextCursors.materials = next && next !== sentCursor ? next : null
    } else if (name === 'references') {
      for (const item of Array.isArray(data.materials) ? data.materials : []) {
        const mapped = mapReferenceImport(item, scopeProject)
        if (mapped) incoming.push(mapped)
      }
      const next = cleanId(data.next_cursor) || null
      nextCursors.references = next && next !== sentCursor ? next : null
    } else if (name === 'engineChanges') {
      if (data.kind === 'ok') {
        for (const card of Array.isArray(data.cards) ? data.cards : []) {
          const mapped = mapEngineChange(card, scopeProject)
          if (mapped) incoming.push(mapped)
        }
        const next = cleanId(data.next_cursor) || null
        nextCursors.engineChanges = next && next !== sentCursor ? next : null
      } else {
        unavailable.push(name)
      }
    }
  }

  const merged = mergeActivityEntries(existing, incoming, { projectId: scopeProject, maxEntries: cap })
  const capped = merged.length >= cap
  return {
    projectId: scopeProject,
    entries: merged,
    linkedRefs: state?.linkedRefs instanceof Set ? state.linkedRefs : new Set(),
    cursors: nextCursors,
    hasOlder: !capped && hasAnyCursor(nextCursors),
    capped,
    unavailable,
  }
}
