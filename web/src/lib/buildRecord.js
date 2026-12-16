// ---------------------------------------------------------------------------
// AI-15: ONE BuildRecord across the Builds rail, the job rail, and the
// authoring card so the same build never shows two different statuses in two
// places.
//
// Normalizes the three Full Studio build sources into one frozen shape:
//   { id, kind, toolName, status, startedAt, finishedAt, links }
//
// Sources handled by toBuildRecord(source, opts):
//   1. Author stage records (GET /api/author/stages/{id},
//      leaf.customization-stage-job.v1, useAuthorStageController pointers and
//      controller snapshots, AuthoringCard stage state).
//   2. Broker jobs and job rail rows (GET /api/jobs, useJobController jobs,
//      currentJob, inflight pointers, project jobs).
//   3. Build queue rows (GET /api/builds, leaf.build-queue.v1 from
//      lib/buildQueue.js, plus raw fold state / fleet task rows).
//
// Pure module: no React, no fetch, no clock, no locale, no circular imports.
// Fails closed on malformed inputs or unrecognized statuses (returns null).
// ---------------------------------------------------------------------------

export const BUILD_RECORD_STATUSES = Object.freeze([
  'queued',
  'running',
  'staged',
  'published',
  'failed',
  'withdrawn',
])

export const BUILD_RECORD_KINDS = Object.freeze([
  'author',
  'broker',
  'fold',
  'fleet',
])

// Monotonic progression order used by mergeBuildRecords(): when the same build
// is observed from two sources at different lifecycle points, the merged record
// keeps the more advanced status and never regresses.
export const BUILD_STATUS_RANK = Object.freeze({
  queued: 0,
  running: 1,
  staged: 2,
  failed: 3,
  withdrawn: 4,
  published: 5,
})

// THE ONE status mapping table across author stages, broker jobs, build queue
// rows (broker / fold / fleet), and stopOwner / controller phases.
export const BUILD_STATUS_MAP = Object.freeze({
  // queued: open work waiting to start
  queued: 'queued',
  submitted: 'queued',
  submitting: 'queued',
  accepted: 'queued',
  pending: 'queued',
  waiting: 'queued',
  admission_pending: 'queued',

  // running: open work actively executing, compiling, or verifying
  running: 'running',
  authoring: 'running',
  reconnecting: 'running',
  interrupted: 'running',
  verifying: 'running',
  compiling: 'running',
  active: 'running',
  idle: 'running',
  waiting_human: 'running',
  blocked: 'running',
  stalled: 'running',

  // staged: built / completed (not yet promoted or published)
  staged: 'staged',
  done: 'staged',
  complete: 'staged',
  completed: 'staged',
  succeeded: 'staged',
  finished: 'staged',
  verified: 'staged',
  degraded: 'staged',
  publishing: 'staged',
  awaiting_approval: 'staged',

  // published: promoted / published to catalog or target
  published: 'published',
  promoted: 'published',
  live: 'published',

  // failed: terminal build, compile, runtime, quota, plan, or review refusal
  failed: 'failed',
  error: 'failed',
  escalated: 'failed',
  unverified: 'failed',
  denied: 'failed',
  rejected: 'failed',
  request_changes: 'failed',
  'spend cap': 'failed',
  quota_exceeded: 'failed',
  plan: 'failed',
  not_entitled: 'failed',
  compile_failed: 'failed',
  verify_failed: 'failed',

  // withdrawn: cancelled, withdrawn, deleted, stopped, abandoned, superseded, or rolled back
  withdrawn: 'withdrawn',
  stage_grant_withdrawn: 'withdrawn',
  tool_deleted: 'withdrawn',
  deleted: 'withdrawn',
  cancelled: 'withdrawn',
  canceled: 'withdrawn',
  closed: 'withdrawn',
  stopped: 'withdrawn',
  abandoned: 'withdrawn',
  superseded: 'withdrawn',
  rolled_back: 'withdrawn',
})

const BUILD_RECORD_LIMITS = Object.freeze({ id: 128, text: 200, ref: 512, receipts: 32 })
const KIND_SET = new Set(BUILD_RECORD_KINDS)
const BUILD_QUEUE_LANES = new Set(['broker', 'fold', 'fleet'])
const PREWARM_RELAY_SCHEMA = 'leaf.staging-prewarm-relay.v1'
const ASC_OK_STATUSES = new Set(['succeeded', 'processed', 'valid', 'accepted'])
const JANITOR_PROMOTED_STATUSES = new Set(['promoted', 'done', 'complete'])
const RECEIPT_KINDS = new Set(['terminal', 'verification', 'promotion', 'artifact', 'gate-proof'])
const MERGE_OPTION_KEYS = new Set(['stoppedIds', 'stoppedJobIds', 'stoppedBuildIds', 'fallbackId', 'kind'])
const FORBIDDEN_LINK_KEYS = new Set(['__proto__', 'constructor', 'prototype'])

// --- pure guards -----------------------------------------------------------

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function boundedId(value, max = BUILD_RECORD_LIMITS.id) {
  if (typeof value !== 'string' || value.length === 0 || value.length > max) return null
  return value
}

function normalizeRawId(value, max = BUILD_RECORD_LIMITS.id) {
  if (typeof value === 'string') return boundedId(value, max)
  if (typeof value === 'number' && Number.isSafeInteger(value)) return boundedId(String(value), max)
  return null
}

function clipText(value, max = BUILD_RECORD_LIMITS.text) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed) return null
  return trimmed.length > max ? `${trimmed.slice(0, max - 1)}...` : trimmed
}

function nonNegativeInt(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null
  return Math.round(value)
}

function toEpochMs(value) {
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return null
    return Math.round(value < 1e12 ? value * 1000 : value)
  }
  if (typeof value === 'string' && value.length > 0 && value.length <= 64) {
    const parsed = Date.parse(value)
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null
  }
  return null
}

function earliestTimestamp(values) {
  let best = null
  for (const raw of values) {
    const ms = toEpochMs(raw)
    if (ms !== null && (best === null || ms < best)) best = ms
  }
  return best
}

function latestTimestamp(values) {
  let best = null
  for (const raw of values) {
    const ms = toEpochMs(raw)
    if (ms !== null && (best === null || ms > best)) best = ms
  }
  return best
}

function normalizeReceipts(list) {
  if (!Array.isArray(list)) return []
  const out = []
  const seen = new Set()
  for (const item of list) {
    if (!isPlainObject(item)) continue
    const kind = typeof item.kind === 'string' && RECEIPT_KINDS.has(item.kind) ? item.kind : null
    const ref = boundedId(item.ref, BUILD_RECORD_LIMITS.ref)
    if (!kind || !ref) continue
    const key = `${kind}:${ref}`
    if (seen.has(key)) continue
    seen.add(key)
    const at = item.at == null ? null : toEpochMs(item.at)
    if (item.at != null && at === null) continue
    out.push(Object.freeze({ kind, ref, at }))
    if (out.length >= BUILD_RECORD_LIMITS.receipts) break
  }
  return out
}

function hasPromotionArtifact(source) {
  if (!isPlainObject(source)) return false
  const relay = source.prewarm_relay
  if (isPlainObject(relay) && relay.schema === PREWARM_RELAY_SCHEMA) {
    const dispatched = Array.isArray(relay.dispatched) ? relay.dispatched.length : 0
    const runId = normalizeRawId(relay.relay_run_id, BUILD_RECORD_LIMITS.ref)
    if (dispatched > 0 && runId) return true
  }
  const asc = source.app_store_connect_result
  if (isPlainObject(asc)) {
    const status = typeof asc.status === 'string' ? asc.status.trim().toLowerCase() : ''
    const buildId = normalizeRawId(asc.build_id, BUILD_RECORD_LIMITS.ref)
    if (ASC_OK_STATUSES.has(status) && buildId) return true
  }
  const stage = source.promotion_stage
  if (isPlainObject(stage)) {
    const status = typeof stage.status === 'string' ? stage.status.trim().toLowerCase() : ''
    const ref = boundedId(stage.ref, BUILD_RECORD_LIMITS.ref)
    if (JANITOR_PROMOTED_STATUSES.has(status) && ref) return true
  }
  return false
}

function hasPromotionReceipt(receipts) {
  return Array.isArray(receipts) && receipts.some((r) => r && r.kind === 'promotion')
}

function packageNameFromPath(value) {
  if (typeof value !== 'string' || !value.trim()) return null
  const parts = value.trim().split('/').filter(Boolean)
  return parts.length ? parts[parts.length - 1] : null
}

function collectStoppedIds(opts) {
  if (!isPlainObject(opts)) return null
  const ids = new Set()
  for (const field of ['stoppedIds', 'stoppedJobIds', 'stoppedBuildIds']) {
    const value = opts[field]
    if (!value) continue
    if (value instanceof Set || Array.isArray(value)) {
      for (const id of value) {
        if (typeof id === 'string' && id) ids.add(id)
      }
    }
  }
  return ids.size > 0 ? ids : null
}

function matchesStopped(stoppedIds, candidates) {
  if (!stoppedIds || stoppedIds.size === 0) return false
  for (const candidate of candidates) {
    if (typeof candidate === 'string' && candidate && stoppedIds.has(candidate)) return true
  }
  return false
}

function freezeLinks(rawLinks) {
  const clean = {}
  for (const [key, value] of Object.entries(rawLinks)) {
    if (FORBIDDEN_LINK_KEYS.has(key)) continue
    if (value === undefined || value === null || value === '') continue
    if (key === 'receipts') {
      const normalized = normalizeReceipts(value)
      if (normalized.length > 0) clean.receipts = Object.freeze(normalized)
      continue
    }
    if (typeof value === 'string') {
      const bounded = boundedId(value, BUILD_RECORD_LIMITS.ref)
      if (bounded) clean[key] = bounded
    }
  }
  return Object.freeze(clean)
}

function makeBuildRecord({ id, kind, toolName, status, startedAt, finishedAt, links }) {
  const safeId = boundedId(id)
  if (!safeId || !KIND_SET.has(kind) || !Object.hasOwn(BUILD_STATUS_RANK, status)) return null
  const safeStarted = toEpochMs(startedAt)
  const safeFinished = isOpenBuildStatus(status) ? null : toEpochMs(finishedAt)
  return Object.freeze({
    id: safeId,
    kind,
    toolName: clipText(toolName),
    status,
    startedAt: safeStarted,
    finishedAt: safeFinished,
    links: freezeLinks(links || {}),
  })
}

// --- status helpers --------------------------------------------------------

/** Map any source status string through the one canonical status table. */
export function normalizeBuildStatus(rawStatus) {
  if (typeof rawStatus !== 'string') return null
  const key = rawStatus.trim().toLowerCase()
  if (!key) return null
  return Object.hasOwn(BUILD_STATUS_MAP, key) ? BUILD_STATUS_MAP[key] : null
}

/** True while a build is still open work (queued or running). */
export function isOpenBuildStatus(status) {
  return status === 'queued' || status === 'running'
}

// --- source classifiers & mappers ------------------------------------------

function isAlreadyBuildRecord(source) {
  return typeof source.id === 'string'
    && typeof source.status === 'string'
    && KIND_SET.has(source.kind)
    && isPlainObject(source.links)
    && !(typeof source.lane === 'string' && typeof source.state === 'string')
}

function isAuthorControllerSnapshot(source) {
  return typeof source.phase === 'string'
    && (isPlainObject(source.pointer) || isPlainObject(source.recoveredRequest))
    && !('change_set_id' in source)
    && !('job_id' in source)
}

function isAuthorSource(source) {
  if (source.contract === 'leaf.customization-stage-job.v1') return true
  if (isAuthorControllerSnapshot(source)) return true
  if (typeof source.lane === 'string' && BUILD_QUEUE_LANES.has(source.lane)) return false
  if (typeof source.change_set_id === 'string' && !('job_id' in source)) return true
  if (isPlainObject(source.receipt) && typeof source.receipt.change_set_id === 'string') return true
  if (isPlainObject(source.staged_result?.receipt) && typeof source.staged_result.receipt.change_set_id === 'string') return true
  if (typeof source.idempotency_key === 'string'
    && (typeof source.description === 'string' || typeof source.poll_url === 'string'
      || source.terminal_staged === true || source.terminal_failed === true || source.draft_only === true)) {
    return true
  }
  return false
}

function isBuildQueueRow(source) {
  return typeof source.lane === 'string' && BUILD_QUEUE_LANES.has(source.lane) && typeof source.state === 'string'
}

function isFleetTaskRow(source) {
  return typeof source.task_id === 'string' && typeof source.state === 'string'
}

function isFoldStateRow(source) {
  return typeof source.run_id === 'string'
    && ('rounds' in source || 'milestones' in source || 'mission_complete' in source || 'escalated' in source)
}

function resolveAuthorStatus(source, id, stoppedIds) {
  const pubStatus = normalizeBuildStatus(source.publication?.state)
  if (pubStatus === 'published' || pubStatus === 'withdrawn' || pubStatus === 'failed') {
    return pubStatus
  }
  const decisionStatus = normalizeBuildStatus(source.decision?.status)
  if (decisionStatus === 'published' || decisionStatus === 'withdrawn' || decisionStatus === 'failed') {
    return decisionStatus
  }
  if (source.withdrawn === true) return 'withdrawn'
  if (normalizeBuildStatus(source.review?.decision) === 'failed'
    || normalizeBuildStatus(source.decision?.decision) === 'failed') {
    return 'failed'
  }

  let status = null
  if (typeof source.status === 'string') {
    status = normalizeBuildStatus(source.status)
    if (!status) return null
  }
  if (!status && typeof source.receipt?.state === 'string') {
    status = normalizeBuildStatus(source.receipt.state)
  }
  if (!status && source.terminal_failed === true) status = 'failed'
  if (!status && source.terminal_staged === true) status = 'staged'
  if (!status && typeof source.phase === 'string') {
    status = normalizeBuildStatus(source.phase)
  }
  if (!status && typeof source.receipt?.staged_commit === 'string' && source.receipt.staged_commit) {
    status = 'staged'
  }
  if (!status && pubStatus) status = pubStatus
  if (!status) return null

  // Server withdraw_stage writes ChangeState.FAILED with reason_code
  // 'stage_grant_withdrawn' (and soft delete uses 'tool_deleted').
  if (status === 'failed') {
    const reasonStatus = normalizeBuildStatus(
      source.error?.reason_code ?? source.failure?.reason_code ?? source.reason_code,
    )
    if (reasonStatus === 'withdrawn') return 'withdrawn'
  }

  const stopKeys = [id, source.change_set_id, source.job_id, source.idempotency_key]
  if ((source.stopped === true || matchesStopped(stoppedIds, stopKeys)) && isOpenBuildStatus(status)) {
    return 'withdrawn'
  }
  return status
}

function fromAuthorSource(raw, opts, stoppedIds) {
  let source = raw
  if (isAuthorControllerSnapshot(raw)) {
    const pointer = isPlainObject(raw.pointer) ? raw.pointer : null
    const recoveredJob = isPlainObject(raw.recoveredRequest?.job) ? raw.recoveredRequest.job : null
    if (pointer?.draft_only === true && !recoveredJob) return null
    if (!pointer && !recoveredJob) return null
    if (!recoveredJob && (raw.phase === 'idle' || raw.phase === 'draft')) return null
    const phaseOverride = raw.phase !== 'idle' && raw.phase !== 'draft' ? { phase: raw.phase } : {}
    source = {
      ...(recoveredJob || {}),
      ...(pointer && !pointer.draft_only ? pointer : {}),
      ...(isPlainObject(raw.result) ? { result: raw.result } : {}),
      ...phaseOverride,
    }
  }
  if (source.draft_only === true) return null

  const changeSetId = boundedId(
    source.change_set_id
      ?? source.receipt?.change_set_id
      ?? source.staged_result?.receipt?.change_set_id
      ?? source.result?.receipt?.change_set_id,
  )
  const idempotencyKey = boundedId(source.idempotency_key)
  const id = changeSetId || idempotencyKey || boundedId(opts.fallbackId)
  if (!id) return null

  const status = resolveAuthorStatus(source, id, stoppedIds)
  if (!status) return null

  const toolName = source.tool_name
    || source.result?.tool?.name
    || source.result?.branch_package?.name
    || source.staged_result?.tool?.name
    || source.staged_result?.branch_package?.name
    || source.receipt?.tool_name
    || source.target_tool_name
    || source.plan?.tool_name
    || source.plan?.plan?.tool_name
    || source.plan?.title
    || source.plan?.plan?.title
    || packageNameFromPath(source.package_path || source.receipt?.package_path)
    || source.description
    || null

  const startedAt = earliestTimestamp([
    source.stage_started_at,
    source.created_at,
    source.receipt?.created_at,
  ])

  let finishedAt = null
  if (!isOpenBuildStatus(status)) {
    if (status === 'published') {
      finishedAt = toEpochMs(
        source.publication?.published_at
          ?? source.publication?.decided_at
          ?? source.decision?.decided_at
          ?? source.receipt?.published_at
          ?? source.updated_at
          ?? source.receipt?.updated_at
          ?? source.staged_at,
      )
    } else if (status === 'failed') {
      finishedAt = toEpochMs(
        source.failed_at
          ?? source.stage_finished_at
          ?? source.finished_at
          ?? source.review?.decided_at
          ?? source.updated_at
          ?? source.receipt?.updated_at,
      )
    } else if (status === 'withdrawn') {
      finishedAt = toEpochMs(
        source.withdrawn_at
          ?? source.deleted_at
          ?? source.stage_finished_at
          ?? source.finished_at
          ?? source.updated_at
          ?? source.receipt?.updated_at,
      )
    } else {
      finishedAt = toEpochMs(
        source.staged_at
          ?? source.stage_finished_at
          ?? source.finished_at
          ?? source.receipt?.staged_at
          ?? source.updated_at
          ?? source.receipt?.updated_at,
      )
    }
  }

  const target = source.target || source.plan?.target || source.plan?.plan?.target || source.receipt?.target || null
  const packagePath = source.package_path || source.receipt?.package_path || null
  const stagedCommit = source.receipt?.staged_commit || source.staged_result?.receipt?.staged_commit || null
  const stageBaseUrl = changeSetId ? `/api/author/stages/${encodeURIComponent(changeSetId)}` : null
  const pollUrl = typeof source.poll_url === 'string' && source.poll_url ? source.poll_url : stageBaseUrl
  const sourceUrl = stageBaseUrl && (stagedCommit || status === 'staged' || status === 'published')
    ? `${stageBaseUrl}?view=source`
    : null
  const packageUrl = stageBaseUrl && (packagePath || target === 'branch' || target === 'archicad' || target === 'revit')
    ? `${stageBaseUrl}?view=package`
    : null

  return makeBuildRecord({
    id,
    kind: 'author',
    toolName,
    status,
    startedAt,
    finishedAt,
    links: {
      changeSetId,
      idempotencyKey,
      pollUrl,
      sourceUrl,
      packageUrl,
      stagedCommit,
      packagePath,
      target,
      jobId: typeof source.job_id === 'string' ? source.job_id : null,
      receipts: source.receipts,
    },
  })
}

function fromBuildQueueRow(source, stoppedIds) {
  const id = boundedId(source.id)
  if (!id) return null
  let status = normalizeBuildStatus(source.state)
  if (!status) return null

  const receipts = normalizeReceipts(source.receipts)
  if (status === 'staged' && (source.terminal?.promoted === true || hasPromotionReceipt(receipts) || hasPromotionArtifact(source))) {
    status = 'published'
  }
  if (status === 'failed' && isPlainObject(source.status) && normalizeBuildStatus(source.status.word) === 'withdrawn') {
    status = 'withdrawn'
  }
  if (stoppedIds && stoppedIds.has(id) && isOpenBuildStatus(status)) {
    status = 'withdrawn'
  }

  const startedAt = toEpochMs(source.started)
  const elapsed = nonNegativeInt(source.elapsed_ms)
  let finishedAt = null
  if (!isOpenBuildStatus(status)) {
    finishedAt = latestTimestamp(receipts.map((r) => r.at))
      ?? (startedAt !== null && elapsed !== null ? startedAt + elapsed : null)
  }

  const links = { lane: source.lane, receipts }
  if (source.lane === 'broker') {
    links.jobId = id
    links.jobUrl = `/api/jobs/${encodeURIComponent(id)}`
  } else if (source.lane === 'fold') {
    links.runId = id
  } else if (source.lane === 'fleet') {
    links.taskId = id
  }

  return makeBuildRecord({
    id,
    kind: source.lane,
    toolName: typeof source.title === 'string' ? source.title : null,
    status,
    startedAt,
    finishedAt,
    links,
  })
}

function fromFleetTaskRow(source, stoppedIds) {
  const id = boundedId(source.task_id)
  if (!id) return null
  let status = normalizeBuildStatus(source.state)
  if (!status) return null
  const receipts = normalizeReceipts(source.receipts)
  if (status === 'staged' && (hasPromotionReceipt(receipts) || hasPromotionArtifact(source))) {
    status = 'published'
  }
  if (stoppedIds && stoppedIds.has(id) && isOpenBuildStatus(status)) {
    status = 'withdrawn'
  }
  const startedAt = toEpochMs(source.created_at)
  const finishedAt = isOpenBuildStatus(status)
    ? null
    : (latestTimestamp(receipts.map((r) => r.at)) ?? toEpochMs(source.last_evidence_at))
  return makeBuildRecord({
    id,
    kind: 'fleet',
    toolName: typeof source.title === 'string' && source.title.trim() ? source.title : id,
    status,
    startedAt,
    finishedAt,
    links: { lane: 'fleet', taskId: id, receipts },
  })
}

function fromFoldStateRow(source, stoppedIds) {
  const id = boundedId(source.run_id)
  if (!id) return null
  const milestones = isPlainObject(source.milestones) ? Object.values(source.milestones) : []
  let verifiedAt = null
  for (const m of milestones) {
    if (!isPlainObject(m)) continue
    const ts = toEpochMs(m.verified_at)
    if (ts !== null && (verifiedAt === null || ts > verifiedAt)) verifiedAt = ts
  }
  const rounds = nonNegativeInt(source.rounds) ?? 0
  const escalated = typeof source.escalated === 'string' && source.escalated.length > 0
  const vacuous = source.mission_complete_vacuous === true
  const complete = source.mission_complete === true && !vacuous
  const unverified = source.unverified_complete === true
  const inRound = isPlainObject(source.round_in_progress)
  const receipts = normalizeReceipts(source.receipts)
  const promoted = hasPromotionReceipt(receipts) || hasPromotionArtifact(source)

  let status
  if (escalated) status = 'failed'
  else if (complete) status = verifiedAt !== null ? (promoted ? 'published' : 'staged') : 'running'
  else if (vacuous) status = 'running'
  else if (unverified) status = 'failed'
  else if (inRound || rounds > 0) status = 'running'
  else status = 'queued'

  if (matchesStopped(stoppedIds, [id]) && isOpenBuildStatus(status)) {
    status = 'withdrawn'
  }
  const startedAt = toEpochMs(source.started_at ?? source.created_at)
  const finishedAt = isOpenBuildStatus(status)
    ? null
    : (latestTimestamp([verifiedAt, source.state_mtime, ...receipts.map((r) => r.at)]))

  return makeBuildRecord({
    id,
    kind: 'fold',
    toolName: typeof source.title === 'string' && source.title.trim() ? source.title : id,
    status,
    startedAt,
    finishedAt,
    links: { lane: 'fold', runId: id, receipts },
  })
}

function brokerToolName(source) {
  if (source.tool === 'internal.native-preview') {
    const preview = source.native_preview?.source
    if (isPlainObject(preview) && preview.schema === 'leaf.project-preview-source.v1'
      && Number.isSafeInteger(preview.revision) && preview.revision > 0) {
      return `iOS preview · Saved revision ${preview.revision}`
    }
  }
  return source.tool || source.tool_name || source.title || null
}

function fromBrokerSource(source, opts, stoppedIds) {
  const rawJobId = normalizeRawId(source.job_id)
  const hasExplicitFallback = typeof opts.fallbackId === 'string' && opts.fallbackId.length > 0
  const sessionFallback = !rawJobId && source.job_id === null && typeof source.tool === 'string'
    ? 'this-session'
    : null
  const id = rawJobId || boundedId(source.id) || (hasExplicitFallback ? boundedId(opts.fallbackId) : sessionFallback)
  if (!id) return null

  let status = null
  if (typeof source.status === 'string') {
    status = normalizeBuildStatus(source.status)
    if (!status) return null
  } else if (rawJobId && typeof source.tool === 'string' && toEpochMs(source.ts) !== null) {
    // Inflight job pointer ({ job_id, tool, ts })
    status = 'running'
  } else {
    return null
  }

  const receipts = normalizeReceipts(source.receipts)
  if (status === 'staged' && (hasPromotionReceipt(receipts) || hasPromotionArtifact(source))) {
    status = 'published'
  }
  const progressStatus = normalizeBuildStatus(source.progress)
  const brokerStopKeys = [id, rawJobId, source.change_set_id, source.spine_ref]
  if (progressStatus === 'withdrawn' && (isOpenBuildStatus(status) || status === 'failed')) {
    status = 'withdrawn'
  } else if (isOpenBuildStatus(status)
    && (source.stopped === true || matchesStopped(stoppedIds, brokerStopKeys))) {
    status = 'withdrawn'
  }

  const startedAt = earliestTimestamp([source.created_at, source.started_at, source.ts])
  const elapsed = nonNegativeInt(source.elapsed_ms)
  let finishedAt = null
  if (!isOpenBuildStatus(status)) {
    finishedAt = toEpochMs(source.finished_at ?? source.updated_at)
      ?? latestTimestamp(receipts.map((r) => r.at))
      ?? (startedAt !== null && elapsed !== null ? startedAt + elapsed : null)
  }

  const jobId = rawJobId || boundedId(source.spine_ref)
  return makeBuildRecord({
    id,
    kind: 'broker',
    toolName: brokerToolName(source),
    status,
    startedAt,
    finishedAt,
    links: {
      lane: 'broker',
      jobId,
      jobUrl: jobId ? `/api/jobs/${encodeURIComponent(jobId)}` : null,
      spineRef: typeof source.spine_ref === 'string' ? source.spine_ref : null,
      changeSetId: typeof source.change_set_id === 'string' ? source.change_set_id : null,
      projectId: typeof source.project_id === 'string' ? source.project_id : null,
      receipts,
    },
  })
}

/**
 * Normalize an author stage, broker job, build queue row, or existing
 * BuildRecord into the one canonical BuildRecord shape:
 *   { id, kind, toolName, status, startedAt, finishedAt, links }
 * Returns null if the source cannot be mapped honestly.
 */
export function toBuildRecord(source, opts = {}) {
  if (!isPlainObject(source)) return null
  const stoppedIds = collectStoppedIds(opts)

  if (isAlreadyBuildRecord(source)) {
    let status = normalizeBuildStatus(source.status)
    if (!status) return null
    const stopKeys = [
      source.id,
      source.links?.changeSetId,
      source.links?.jobId,
      source.links?.spineRef,
      source.links?.runId,
      source.links?.taskId,
    ]
    if (matchesStopped(stoppedIds, stopKeys) && isOpenBuildStatus(status)) {
      status = 'withdrawn'
    }
    return makeBuildRecord({
      id: source.id,
      kind: opts.kind && KIND_SET.has(opts.kind) ? opts.kind : source.kind,
      toolName: source.toolName,
      status,
      startedAt: source.startedAt,
      finishedAt: source.finishedAt,
      links: source.links,
    })
  }
  if (isAuthorSource(source)) return fromAuthorSource(source, opts, stoppedIds)
  if (isBuildQueueRow(source)) return fromBuildQueueRow(source, stoppedIds)
  if (isFleetTaskRow(source)) return fromFleetTaskRow(source, stoppedIds)
  if (isFoldStateRow(source)) return fromFoldStateRow(source, stoppedIds)
  return fromBrokerSource(source, opts, stoppedIds)
}

// --- merging & deduplication -----------------------------------------------

function lookupKeysFor(record) {
  const links = record.links || {}
  const keys = []
  if (record.kind === 'fold') {
    keys.push(`fold:${record.id}`)
  } else if (record.kind === 'fleet') {
    keys.push(`fleet:${record.id}`)
  } else {
    keys.push(`id:${record.id}`)
  }
  if (links.changeSetId) keys.push(`cs:${links.changeSetId}`, `id:${links.changeSetId}`)
  if (links.jobId) keys.push(`job:${links.jobId}`, `id:${links.jobId}`)
  if (links.spineRef) keys.push(`job:${links.spineRef}`, `id:${links.spineRef}`)
  if (links.idempotencyKey) keys.push(`idem:${links.idempotencyKey}`)
  return keys
}

function isSyntheticId(record) {
  if (record.id === 'this-session') return true
  if (record.kind === 'author' && !record.links?.changeSetId && record.links?.idempotencyKey === record.id) {
    return true
  }
  return false
}

function mergeTwoRecords(a, b) {
  const rankA = BUILD_STATUS_RANK[a.status]
  const rankB = BUILD_STATUS_RANK[b.status]
  // Never regress: the record with the strictly higher status rank wins status
  // and breaks conflicts on scalar metadata.
  const winner = rankB > rankA ? b : a
  const loser = winner === a ? b : a

  let id = winner.id
  if (isSyntheticId(winner) && !isSyntheticId(loser)) {
    id = loser.id
  } else if (winner.links?.changeSetId || loser.links?.changeSetId) {
    id = winner.links?.changeSetId || loser.links?.changeSetId
  }

  let kind = winner.kind
  if (a.kind === 'author' || b.kind === 'author') kind = 'author'

  let toolName = winner.toolName
  if (!toolName) {
    toolName = loser.toolName
  } else if (toolName === winner.id && loser.toolName && loser.toolName !== loser.id) {
    toolName = loser.toolName
  }

  const startedAt = earliestTimestamp([a.startedAt, b.startedAt])
  const finishedAt = isOpenBuildStatus(winner.status)
    ? null
    : (rankA === rankB
      ? latestTimestamp([a.finishedAt, b.finishedAt])
      : (winner.finishedAt ?? loser.finishedAt ?? null))

  const mergedReceipts = normalizeReceipts([
    ...(Array.isArray(loser.links?.receipts) ? loser.links.receipts : []),
    ...(Array.isArray(winner.links?.receipts) ? winner.links.receipts : []),
  ])
  const mergedLinks = {
    ...(loser.links || {}),
    ...(winner.links || {}),
    ...(mergedReceipts.length > 0 ? { receipts: mergedReceipts } : {}),
  }

  return makeBuildRecord({
    id,
    kind,
    toolName,
    status: winner.status,
    startedAt,
    finishedAt,
    links: mergedLinks,
  })
}

function isMergeOptions(arg) {
  if (!isPlainObject(arg)) return false
  const keys = Object.keys(arg)
  return keys.length > 0 && keys.every((k) => MERGE_OPTION_KEYS.has(k))
}

/**
 * Deduplicate and merge builds observed from one or more sources.
 * Accepts one array (`mergeBuildRecords(list)`), multiple arrays/items
 * (`mergeBuildRecords(builds, jobs, authorStages)`), and an optional trailing
 * options object (`{ stoppedIds, stoppedJobIds, stoppedBuildIds }`).
 *
 * Guarantees:
 *   - Same build seen from two sources collapses to one BuildRecord.
 *   - Status prefers the most advanced rank and never regresses.
 *   - Newest startedAt first (null timestamps sort stably after dated ones).
 */
export function mergeBuildRecords(...args) {
  if (args.length === 0) return []
  let opts = {}
  let inputs = args
  if (args.length > 1 && isMergeOptions(args[args.length - 1])) {
    opts = args[args.length - 1]
    inputs = args.slice(0, -1)
  }

  const records = []
  const keyToIndex = new Map()

  const ingest = (item) => {
    if (!item) return
    if (Array.isArray(item)) {
      for (const child of item) ingest(child)
      return
    }
    const normalized = toBuildRecord(item, opts)
    if (!normalized) return
    const keys = lookupKeysFor(normalized)
    const matchedIndices = new Set()
    for (const key of keys) {
      if (keyToIndex.has(key)) {
        const idx = keyToIndex.get(key)
        if (records[idx]) matchedIndices.add(idx)
      }
    }
    if (matchedIndices.size === 0) {
      const idx = records.length
      records.push(normalized)
      for (const key of keys) keyToIndex.set(key, idx)
      return
    }
    const sortedMatches = [...matchedIndices].sort((x, y) => x - y)
    const targetIdx = sortedMatches[0]
    let merged = records[targetIdx]
    const retired = new Set()
    for (let i = 1; i < sortedMatches.length; i += 1) {
      const otherIdx = sortedMatches[i]
      const other = records[otherIdx]
      if (!other) continue
      const nextMerged = mergeTwoRecords(merged, other)
      if (nextMerged) merged = nextMerged
      records[otherIdx] = null
      retired.add(otherIdx)
    }
    merged = mergeTwoRecords(merged, normalized)
    if (!merged) return
    records[targetIdx] = merged
    if (retired.size > 0) {
      for (const [k, idx] of keyToIndex.entries()) {
        if (retired.has(idx)) keyToIndex.set(k, targetIdx)
      }
    }
    for (const key of lookupKeysFor(merged)) {
      keyToIndex.set(key, targetIdx)
    }
  }

  for (const input of inputs) ingest(input)

  return records.filter(Boolean).sort((a, b) => {
    const aHas = a.startedAt !== null
    const bHas = b.startedAt !== null
    if (aHas !== bHas) return aHas ? -1 : 1
    return (b.startedAt || 0) - (a.startedAt || 0)
  })
}

// --- running-count badge & Builds list reconciliation helpers --------------

function isRailInputObject(value) {
  if (!isPlainObject(value)) return false
  return 'jobs' in value || 'currentJob' in value || 'builds' in value || 'authorStages' in value
}

/**
 * Single source of truth for the running-count badge and JobRail spine count.
 * Accepts either:
 *   - a rail bundle `{ jobs, currentJob, builds, authorStages, stoppedJobIds, stoppedBuildIds }`
 *   - or an array of BuildRecords / raw source rows (plus optional `opts`).
 *
 * Read-only call sites that can adopt this one helper when unlocked:
 *   - web/src/site/SurfaceFrame.jsx (`Builds()`, lines 457-463)
 *   - web/src/components/JobRail.jsx (`liveCount`, lines 202-204)
 */
export function countRunningBuilds(input, opts = {}) {
  if (!input) return 0
  if (isRailInputObject(input)) {
    const stoppedIds = collectStoppedIds({
      stoppedIds: opts.stoppedIds,
      stoppedJobIds: input.stoppedJobIds ?? opts.stoppedJobIds,
      stoppedBuildIds: input.stoppedBuildIds ?? opts.stoppedBuildIds,
    })
    const items = []
    if (Array.isArray(input.jobs)) items.push(...input.jobs)
    if (input.currentJob) {
      const currentRec = toBuildRecord(input.currentJob, { fallbackId: 'this-session', stoppedIds })
      if (currentRec) items.push(currentRec)
    }
    if (Array.isArray(input.builds)) items.push(...input.builds)
    if (Array.isArray(input.authorStages)) items.push(...input.authorStages)
    const merged = stoppedIds ? mergeBuildRecords(items, { stoppedIds }) : mergeBuildRecords(items)
    let n = 0
    for (const rec of merged) {
      if (isOpenBuildStatus(rec.status)) n += 1
    }
    return n
  }
  const merged = isMergeOptions(opts) ? mergeBuildRecords(input, opts) : mergeBuildRecords(input)
  let n = 0
  for (const rec of merged) {
    if (isOpenBuildStatus(rec.status)) n += 1
  }
  return n
}

function advanceBrokerJobRow(job, merged) {
  if (merged.status === 'running') return { ...job, status: 'running' }
  if (merged.status === 'staged' || merged.status === 'published') return { ...job, status: 'complete' }
  if (merged.status === 'failed') return { ...job, status: 'failed' }
  if (merged.status === 'withdrawn') {
    const nextStatus = job.status === 'running' || job.status === 'submitted'
      ? job.status
      : (job.status === 'queued' ? 'submitted' : 'failed')
    return {
      ...job,
      status: nextStatus,
      progress: 'closed',
    }
  }
  return job
}

function advanceBuildQueueRow(row, merged) {
  const existingReceipts = Array.isArray(row.receipts) ? row.receipts : []
  const mergedReceipts = Array.isArray(merged.links?.receipts) ? merged.links.receipts : []
  const receipts = normalizeReceipts([...existingReceipts, ...mergedReceipts])
  const hasPromo = hasPromotionReceipt(receipts)
  const hasTerm = receipts.some((r) => r.kind === 'terminal' || r.kind === 'verification' || r.kind === 'gate-proof')
  const wasOpen = row.state === 'queued' || row.state === 'running' || row.state === 'verifying'
  const terminalDetail = wasOpen ? null : (row.status?.detail ?? null)

  if (merged.status === 'running') {
    return Object.freeze({
      ...row,
      state: 'running',
      actions: Object.freeze(['cancel']),
      status: Object.freeze({ word: 'running', tint: 'ok', detail: row.status?.detail ?? null }),
    })
  }
  if (merged.status === 'staged' || merged.status === 'published') {
    const verified = hasTerm
    const promoted = hasPromo
    return Object.freeze({
      ...row,
      state: 'done',
      receipts: Object.freeze(receipts),
      terminal: Object.freeze({ verified, promoted }),
      actions: Object.freeze([]),
      status: Object.freeze({
        word: merged.status === 'published' ? 'published' : 'complete',
        tint: 'ok',
        detail: terminalDetail,
      }),
    })
  }
  if (merged.status === 'withdrawn') {
    return Object.freeze({
      ...row,
      state: 'failed',
      actions: Object.freeze([]),
      status: Object.freeze({ word: 'stopped', tint: 'warn', detail: null }),
    })
  }
  if (merged.status === 'failed') {
    return Object.freeze({
      ...row,
      state: 'failed',
      actions: Object.freeze(['retry']),
      status: Object.freeze({ word: 'failed', tint: 'err', detail: terminalDetail }),
    })
  }
  return row
}

/**
 * Reconcile the Builds list, recent jobs, and currentJob through
 * mergeBuildRecords() before handing them to SurfaceFrame / JobRail.
 *
 * When the same build appears in both /api/jobs and /api/builds at different
 * statuses, both views advance to the merged BuildRecord's status so neither
 * the Builds rail, the job rail, nor the running-count badge can regress or
 * disagree on the same build.
 */
export function reconcileBuildsFeed({
  jobs = [],
  currentJob = null,
  builds = [],
  authorStages = [],
  stoppedJobIds = null,
  stoppedBuildIds = null,
} = {}) {
  const stoppedIds = collectStoppedIds({ stoppedJobIds, stoppedBuildIds })
  const opts = stoppedIds ? { stoppedIds } : {}
  const jobList = Array.isArray(jobs) ? jobs : []
  const buildList = Array.isArray(builds) ? builds : []
  const stageList = Array.isArray(authorStages) ? authorStages : []

  const mergeInputs = [...jobList, ...buildList, ...stageList]
  if (currentJob) {
    const currentRec = toBuildRecord(currentJob, { fallbackId: 'this-session', ...opts })
    if (currentRec) mergeInputs.push(currentRec)
  }
  const records = stoppedIds ? mergeBuildRecords(mergeInputs, opts) : mergeBuildRecords(mergeInputs)

  const byKey = new Map()
  for (const rec of records) {
    for (const key of lookupKeysFor(rec)) {
      byKey.set(key, rec)
    }
  }
  const lookupMerged = (rec) => {
    if (!rec) return null
    for (const key of lookupKeysFor(rec)) {
      const found = byKey.get(key)
      if (found) return found
    }
    return null
  }

  // Reconcile and dedupe jobs while preserving first-seen order and keeping
  // the most advanced row's metadata when duplicates exist. Compare against
  // the unstopped raw status so stoppedIds advances the row in nextJobs too.
  const bestJobById = new Map()
  for (const job of jobList) {
    if (!isPlainObject(job)) continue
    const raw = toBuildRecord(job)
    if (!raw) continue
    const prev = bestJobById.get(raw.id)
    if (!prev || BUILD_STATUS_RANK[raw.status] > BUILD_STATUS_RANK[prev.raw.status]) {
      bestJobById.set(raw.id, { job, raw })
    }
  }
  const seenJobIds = new Set()
  const nextJobs = []
  for (const job of jobList) {
    if (!isPlainObject(job)) continue
    const raw = toBuildRecord(job)
    if (raw) {
      if (seenJobIds.has(raw.id)) continue
      seenJobIds.add(raw.id)
      const chosen = bestJobById.get(raw.id)
      const merged = lookupMerged(chosen.raw)
      if (merged && BUILD_STATUS_RANK[merged.status] > BUILD_STATUS_RANK[chosen.raw.status]) {
        nextJobs.push(advanceBrokerJobRow(chosen.job, merged))
        continue
      }
      nextJobs.push(chosen.job)
      continue
    }
    nextJobs.push(job)
  }

  let nextCurrentJob = currentJob
  if (isPlainObject(currentJob)) {
    const rawCurrent = toBuildRecord(currentJob, { fallbackId: 'this-session' })
    const mergedCurrent = lookupMerged(rawCurrent)
    if (rawCurrent && mergedCurrent && BUILD_STATUS_RANK[mergedCurrent.status] > BUILD_STATUS_RANK[rawCurrent.status]) {
      nextCurrentJob = advanceBrokerJobRow(currentJob, mergedCurrent)
    }
  }

  // Reconcile and dedupe build queue rows while preserving first-seen order
  // and keeping the most advanced row's receipts/metadata on duplicates.
  const bestBuildByKey = new Map()
  for (const row of buildList) {
    if (!isPlainObject(row)) continue
    const raw = toBuildRecord(row)
    if (!raw) continue
    const dedupeKey = `${row.lane || raw.kind}:${raw.id}`
    const prev = bestBuildByKey.get(dedupeKey)
    if (!prev || BUILD_STATUS_RANK[raw.status] > BUILD_STATUS_RANK[prev.raw.status]) {
      bestBuildByKey.set(dedupeKey, { row, raw })
    }
  }
  const seenBuildKeys = new Set()
  const nextBuilds = []
  for (const row of buildList) {
    if (!isPlainObject(row)) continue
    const raw = toBuildRecord(row)
    if (raw) {
      const dedupeKey = `${row.lane || raw.kind}:${raw.id}`
      if (seenBuildKeys.has(dedupeKey)) continue
      seenBuildKeys.add(dedupeKey)
      const chosen = bestBuildByKey.get(dedupeKey)
      const merged = lookupMerged(chosen.raw)
      if (merged && BUILD_STATUS_RANK[merged.status] > BUILD_STATUS_RANK[chosen.raw.status]) {
        nextBuilds.push(advanceBuildQueueRow(chosen.row, merged))
        continue
      }
      nextBuilds.push(chosen.row)
      continue
    }
    nextBuilds.push(row)
  }

  let runningCount = 0
  for (const rec of records) {
    if (isOpenBuildStatus(rec.status)) runningCount += 1
  }

  return Object.freeze({
    records,
    jobs: nextJobs,
    currentJob: nextCurrentJob,
    builds: nextBuilds,
    runningCount,
  })
}
