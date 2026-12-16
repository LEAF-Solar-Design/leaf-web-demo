// Conversational agent lane (§18) — the web client for server/routers/sessions.py.
// Mirrors api.js conventions exactly: same API_BASE / X-Tenant-Id / authHeaders
// on every call, errors tagged with .status/.body so callers gate without
// string-matching, and the same belt-and-suspenders stream pattern subscribeJob
// uses (SSE for low latency PLUS a poll fallback — here the durable
// transcript, deduped by seq, so replay after a reconnect is exact).
//
// This lane is ADDITIVE: the deterministic §12 prompt router stays the floor.
// LIVE only — mock mode never imports a session (the agent tier is disabled
// entirely in VITE_MOCK; see App.jsx onDispatch).

import { config, authHeaders, noteUnauthorized } from './api.js'
import { trackErrorShown, trackStreamDown } from './telemetry.js'
// The credential guard rides the WIRE (slice 8a round 3): postMessage is the
// endpoint every conversational surface shares, so it carries the guard rather
// than each of its four callers. See lib/secretGuardTransport.js.
import { SecretRefusedError, guardedText } from './lib/secretGuardTransport.js'
import { composerDraftAccountScope } from './lib/composerDraft.js'
import { readActiveScope } from './auth/activeScope.js'
import { announceViewRequest } from './lib/viewControl.js'
import { recordTurnUsageEnvelope } from './lib/turnUsageStore.js'
import {
  OFFLINE_ACTION_REFUSAL,
  OFFLINE_SEND_REFUSAL,
  createOfflineError,
  createStreamCursor,
  createStreamReconnectController,
  isBrowserOffline,
  isOfflineError,
  isRetryableStreamError,
  isRetryableStreamStatus,
} from './lib/streamResume.js'

const API_BASE = config.apiBase
const TENANT = config.tenant

// Two-tier dispatch thresholds (wire contract §11) — the ONE place they live.
//   confidence >= CHIP_ONLY (lane run)  -> RoutePanel chip only (today's UX)
//   RACE_MIN..CHIP_ONLY (lane run)      -> chip AND an agent turn race
//   below RACE_MIN / build / solve      -> ConversePanel primary
export const THRESHOLDS = { CHIP_ONLY: 0.80, RACE_MIN: 0.55 }
export const PLAN_MODE_CONTEXT_KEY = 'planMode'

const EMPTY_ACTIVITY = Object.freeze({ queued: 0, executing: 0, total: 0 })

export function projectActivityProjection(value) {
  if (!value || typeof value !== 'object') return EMPTY_ACTIVITY
  const queued = Math.max(0, Number(value.queued) || 0)
  const executing = Math.max(0, Number(value.executing) || 0)
  const total = Math.max(queued + executing, Number(value.total) || 0)
  return { queued, executing, total }
}

// §3 SSE event vocabulary (event name = type; each data line is the full
// {v, session_id, turn_id, seq, type, data} envelope).
// EVERY type the server can emit must appear here. EventSource dispatches by
// name, so a type without a listener below is dropped in total silence — no
// error, no warning. It then arrives only if the transcript poll happens to
// win a race, which is exactly how `question_required` and the two queue
// events shipped as intermittent bugs. test_contract_freeze.py pins this list
// against the server's S18_STREAM_TYPES so the next addition cannot repeat it.
export const STREAM_EVENT_TYPES = [
  'turn_started', 'text_delta', 'tool_call', 'tool_result', 'job_linked',
  'proposed_run', 'confirmation_required', 'standard_service_approval_required', 'question_required', 'confirmation_resolved',
  'questions_required', 'plan_proposed', 'standard_service_approval_receipt', 'standard_service_approval_status',
  'turn_usage', 'turn_complete', 'session_state', 'error',
  // Durable queue events (turn_runner appends them; composer.js reads them).
  'turn_queued', 'turn_queue_dropped',
  // T1 overlay lifecycle (server/overlay_stream.py). `overlay_revoked` is the
  // one a user must never miss — missing it leaves a withdrawn theme on screen.
  'overlay_proposed', 'overlay_decided', 'overlay_revoked',
]

// Tag a non-2xx into an Error carrying the §10 body, like api.js authorTool
// does — callers classify via classifyAgentError, never by message text.
function tagged(res, body, fallback) {
  const e = new Error(
    (body && body.error && (body.error.message || body.error.error_code)) || fallback,
  )
  e.status = res.status
  e.body = body
  e.errorCode = (body && body.error && body.error.error_code) || null
  e.degraded = !!(body && body.degraded_mode)
  // P2 auto-capture: the agent-wire seam every user-visible chat error
  // crosses (the api.js http() seam covers the rest).
  trackErrorShown({
    http_status: res.status,
    error_code: e.errorCode || undefined,
    endpoint_class: '/api/sessions',
    ui_class: 'agent',
  })
  return e
}

async function post(path, payload, { rejectRedirect = false, signal } = {}) {
  const headers = { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...authHeaders() }
  const res = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
    ...(rejectRedirect ? { redirect: 'error' } : {}),
    ...(signal ? { signal } : {}),
  })
  const body = await res.json().catch(() => null)
  const code = String(body?.error?.error_code || '').toLowerCase()
  const grantRequired = res.status === 401 && (code === 'grant_required' || body?.grant_required === true)
  if (!grantRequired) noteUnauthorized(res, path, headers.Authorization)
  return { res, body }
}

async function get(path) {
  const headers = { 'X-Tenant-Id': TENANT, ...authHeaders() }
  const res = await fetch(`${API_BASE}${path}`, {
    method: 'GET',
    headers,
  })
  const body = await res.json().catch(() => null)
  noteUnauthorized(res, path, headers.Authorization)
  return { res, body }
}

// Coarse error classification for the calm degraded surfaces (wire §8 codes
// are lowercase on the wire, like the existing quota_exceeded).
export function classifyAgentError(err) {
  if (isOfflineError(err)) return 'offline'
  const code = String(err?.errorCode || '').toLowerCase()
  // Body-only codes describe access failures, but must not authorize busy retries.
  const accessCode = code || String(err?.body?.error?.error_code || '').toLowerCase()
  if (['unauthenticated', 'authentication_required', 'session_expired'].includes(accessCode)) return 'authentication'
  if (accessCode === 'grant_required' || err?.body?.grant_required === true) return 'grant'
  if (accessCode === 'entitlement_required' || err?.body?.entitlement_required === true) return 'entitlement'
  if (['workspace_binding_required', 'identity_binding_required', 'tenant_binding_required'].includes(accessCode)) return 'workspace'
  if (code === 'llm_quota_exhausted') return 'quota'
  if (code === 'llm_rate_limited') return 'rate_limited'
  if (code === 'turn_in_progress') return 'busy'
  if (code === 'session_not_found') return 'not_found'
  // Approval-lifecycle errors get their own kinds (both arrive as BAD_PARAMS,
  // so the status is the discriminator; 409 turn_in_progress is already
  // caught by errorCode above): 409 = routers/agent.py "approval not
  // resolvable" (record already decided — retry-safe for the §7 confirm
  // message), 410 = routers/sessions.py "confirmation expired" (TTL lapsed —
  // only a fresh proposal can proceed).
  if (err?.status === 410) return 'confirmation_expired'
  if (err?.status === 409 && code === 'bad_params') return 'approval_stale'
  // 413 is also BAD_PARAMS, and falling through to 'unreachable' told the user
  // we could not reach the assistant when the assistant had answered clearly:
  // the payload is too big. That is a thing the user can act on (send fewer or
  // smaller images), and an outage is not.
  if (err?.status === 413) return 'too_large'
  if (err?.status === 401) return 'authentication'
  if (err?.status === 403) return 'workspace'
  return 'unreachable'
}

// --- Conversation scope (standardization slice 6b) ------------------------
// The CLOSED kind set. Pinned byte-equal to server/session_store.py SCOPE_KINDS
// and routers/sessions.py by test_contract_freeze.py, exactly as
// STREAM_EVENT_TYPES is: an addition here that never reaches the server is a
// 422 the user reads as "the conversation would not start".
export const SCOPE_KINDS = ['project', 'drawing', 'entity']
// A handle is an opaque identifier (drawing id, project uuid, entity handle).
// Bounded HERE too, not only at the wire: a client that would post an
// over-long handle gets a local `null` scope and falls back to the legacy
// identity instead of a round trip that can only 422.
export const SCOPE_HANDLE_MAX = 128
// The drawing key a project-scoped attach carries when it names no drawing.
// The same sentinel the cache key has always used and the same one
// routers/sessions.py DEFAULT_SCOPE_DRAWING_ID writes, so both ends agree on
// which session a project conversation with no drawing is.
const DEFAULT_DRAWING_KEY = 'default'

/**
 * `{kind, handle}` (plus an optional client-side `drawingId` for the kinds
 * that live inside a drawing) -> the same shape, validated; anything else ->
 * null. Pure, allocation-light, and FAILS CLOSED: an unknown kind, a missing,
 * non-string, empty or over-long handle all return null rather than a
 * half-formed scope that would reach the wire.
 */
export function normalizeScope(value) {
  if (!value || typeof value !== 'object') return null
  const { kind, handle } = value
  if (!SCOPE_KINDS.includes(kind)) return null
  if (typeof handle !== 'string') return null
  const trimmed = handle.trim()
  if (!trimmed || trimmed.length > SCOPE_HANDLE_MAX) return null
  const scope = { kind, handle: trimmed }
  // `drawingId` is CLIENT-SIDE ONLY: the wire scope is exactly {kind, handle}
  // (the server model forbids extra keys), and the drawing rides the body's
  // own `drawing_id` field. An entity scope names an entity INSIDE a drawing,
  // so the server refuses one without a drawing_id — carrying it here is what
  // lets a caller pass one object instead of two arguments.
  if (typeof value.drawingId === 'string' && value.drawingId) {
    scope.drawingId = value.drawingId
  }
  return scope
}

/** The (drawingId, projectId) a scope resolves to on today's wire. */
function identityOfScope(scope) {
  if (scope.kind === 'project') {
    return { drawingId: scope.drawingId || DEFAULT_DRAWING_KEY, projectId: scope.handle }
  }
  if (scope.kind === 'drawing') return { drawingId: scope.handle, projectId: null }
  return { drawingId: scope.drawingId || null, projectId: null } // entity
}

// --- Session create/attach (idempotent per tenant+drawing) ----------------
// POST /api/sessions is idempotent server-side; the cache here only saves the
// round-trip on repeat dispatches. A failed create never sticks, and callers
// drop a stale entry via resetSession when a message 404s (harness restarted).
const sessionCache = new Map() // project+drawing -> Promise<{session_id, status, created_at}>

/**
 * The cache key for one conversation. TWO accepted call shapes, ONE template
 * family, so slice 6b widened the signature without moving a single existing
 * key string:
 *
 *   sessionCacheKey(drawingId, projectId?)   the legacy positional form
 *   sessionCacheKey({kind, handle, drawingId?})   the scope form
 *
 * A `drawing` scope keys exactly like the bare drawing it names, and a
 * `project` scope keys exactly like today's project+drawing pair, so a client
 * that switches from the positional form to the scope form ATTACHES TO THE
 * SAME cached session rather than opening a second one. `entity` gets its own
 * prefix because two entity conversations in one drawing are two
 * conversations. An unnormalizable scope object falls back to the 'default'
 * key rather than keying on `[object Object]`.
 */
export function sessionCacheKey(drawingIdOrScope, projectId = null) {
  if (drawingIdOrScope && typeof drawingIdOrScope === 'object') {
    const scope = normalizeScope(drawingIdOrScope)
    if (!scope) return DEFAULT_DRAWING_KEY
    const identity = identityOfScope(scope)
    const drawingKey = identity.drawingId || DEFAULT_DRAWING_KEY
    if (scope.kind === 'entity') return `entity:${scope.handle}:drawing:${drawingKey}`
    return identity.projectId
      ? `project:${identity.projectId}:drawing:${drawingKey}`
      : drawingKey
  }
  const drawingKey = drawingIdOrScope || DEFAULT_DRAWING_KEY
  return projectId ? `project:${projectId}:drawing:${drawingKey}` : drawingKey
}

async function createSession(drawingIdOrScope, projectId = null) {
  const scope = drawingIdOrScope && typeof drawingIdOrScope === 'object'
    ? normalizeScope(drawingIdOrScope)
    : null
  // The LEGACY body is unchanged, byte for byte, when no scope was passed:
  // `scope` is emitted ONLY for a caller that asked for one, so every deployed
  // caller and every recorded wire fixture keeps its exact payload.
  const identity = scope ? identityOfScope(scope) : { drawingId: drawingIdOrScope, projectId }
  const payload = { drawing_id: identity.drawingId }
  if (identity.projectId) payload.project_id = identity.projectId
  if (scope) payload.scope = { kind: scope.kind, handle: scope.handle }
  const { res, body } = await post('/api/sessions', payload)
  if (!res.ok || !body || !body.session_id) {
    throw tagged(res, body, `POST /api/sessions -> ${res.status}`)
  }
  return body
}

export function ensureSession(drawingIdOrScope, projectId = null) {
  const key = sessionCacheKey(drawingIdOrScope, projectId)
  if (!sessionCache.has(key)) {
    const p = createSession(drawingIdOrScope, projectId).catch((e) => {
      sessionCache.delete(key)
      throw e
    })
    sessionCache.set(key, p)
  }
  return sessionCache.get(key)
}

export function resetSession(drawingIdOrScope, projectId = null) {
  sessionCache.delete(sessionCacheKey(drawingIdOrScope, projectId))
}

// --- The tenant's conversations (GET /api/sessions, slice 6b) -------------
//: One page is at most this many rows. The server clamps to the same figure;
//: asking for more is a slower query for a page the server will trim anyway.
export const CONVERSATION_PAGE_MAX = 50

/**
 * One bounded page of the CALLER'S OWN conversations, newest first.
 *
 * `scope` narrows to one conversation scope (omit for every conversation of
 * the tenant); `limit` is clamped to [1, CONVERSATION_PAGE_MAX] before it
 * reaches the wire; `cursor` is the previous page's `next_cursor`. Throws
 * tagged like every other call here, so ConversationList can classify the
 * failure instead of string-matching it. Never returns a partial page as if it
 * were the whole list: a non-2xx is an error, not an empty array.
 */
export async function listSessions({ scope = null, limit = 20, cursor = null } = {}) {
  const params = new URLSearchParams()
  const normalized = normalizeScope(scope)
  if (normalized) params.set('scope', `${normalized.kind}:${normalized.handle}`)
  const bounded = Math.max(1, Math.min(Number(limit) || 1, CONVERSATION_PAGE_MAX))
  params.set('limit', String(bounded))
  if (typeof cursor === 'string' && cursor) params.set('cursor', cursor)
  const path = `/api/sessions?${params.toString()}`
  const { res, body } = await get(path)
  if (!res.ok || !body) throw tagged(res, body, `GET ${path} -> ${res.status}`)
  return {
    sessions: Array.isArray(body.sessions) ? body.sessions : [],
    nextCursor: typeof body.next_cursor === 'string' && body.next_cursor
      ? body.next_cursor
      : null,
  }
}

function isCompletedJournalReply(res, body, requestId) {
  if (res.status !== 200 || body === null || typeof body !== 'object') return false
  if (body.status !== 'completed') return false
  if (typeof body.turn_id !== 'string' || body.turn_id === '') return false
  // A caller-supplied request_id must come back exactly; without one the
  // server mints the id, so the stored answer must carry a non-empty one.
  if (requestId != null) return body.request_id === requestId
  return typeof body.request_id === 'string' && body.request_id !== ''
}

// --- Start a turn ---------------------------------------------------------
// POST /api/sessions/{id}/messages — exactly one of a user message (text
// and/or images) or confirm (wire §2).
// 202 {turn_id, status:"started"}, or 200 completed for a journaled request
// whether the caller or the server supplied the request_id, with a non-empty
// string turn_id; everything else throws tagged (409
// turn_in_progress · 401 grant_required · 429 llm_quota_exhausted /
// llm_rate_limited · 404 session_not_found).
export async function postMessage(sessionId, {
  text, confirm, answers, images, classifier_hint, credential_grant, queue, request_id,
  entity_scope, plan_mode,
  projectContext,
  // Slice 6b hand-off identity: WHO asked for this background start. Bounded
  // and trimmed below before it can reach the wire; slice 11 is its consumer
  // (the build queue card), and nothing in this slice reads it back.
  requested_by,
  // Per-call authorisation for an OVERRIDABLE refusal only, passed in by the
  // composer whose "Send anyway" the user just clicked. It is read here and
  // never forwarded onto the wire, and nothing stores it: the next call starts
  // from refused again. See lib/secretGuardTransport.js.
  allowSecretOnce = false,
} = {}, { rejectRedirect = false } = {}) {
  // GUARDED TRANSPORT. This endpoint is where user text becomes model context,
  // and it has FOUR client callers: the assistant reply box, the catalog
  // controller's agent turn, the Author-a-tool authority mint on both shells,
  // and this module's own confirm/resume. Guarding it here is what makes the
  // count irrelevant.
  if (text != null) {
    const guard = guardedText(text, { allowSecretOnce })
    if (!guard.ok) throw new SecretRefusedError(guard.refusal)
  }
  const payload = {}
  if (text != null) payload.text = text
  if (confirm != null) payload.confirm = confirm
  if (confirm?.feedback != null) guardPlanText(confirm.feedback)
  if (images != null) payload.images = images
  if (classifier_hint != null) payload.classifier_hint = classifier_hint
  if (plan_mode !== undefined) payload.plan_mode = plan_mode === true
  if (credential_grant != null) payload.credential_grant = credential_grant
  if (queue === true) payload.queue = true
  if (request_id != null) payload.request_id = request_id
  if (entity_scope !== undefined) payload.entity_scope = entity_scope
  // A selection is a request pin for app validation, never model authority.
  // Confirmations recover their original binding from the stored proposal.
  if (confirm == null && projectContext != null) {
    payload.project_context = {
      project_id: projectContext.project_id,
      input_version_id: projectContext.input_version_id,
    }
  }
  // Only a QUEUED start is a background hand-off, and only a bounded non-empty
  // string rides along: an over-long or blank value is dropped here rather
  // than posted for the server to refuse. Never logged, never echoed.
  if (queue === true && typeof requested_by === 'string') {
    const who = requested_by.trim()
    if (who && who.length <= SCOPE_HANDLE_MAX) payload.requested_by = who
  }
  if (answers != null) {
    if (Object.keys(payload).length) throw new Error('Send answers in a separate turn.')
    for (const answer of Object.values(answers.answers || {})) {
      for (const value of answer.labels || []) guardPlanText(value)
      if (answer.other != null) guardPlanText(answer.other)
    }
    payload.answers = answers
  }
  // Refuse offline sends before touching the network; never queue or replay.
  if (isBrowserOffline()) {
    throw createOfflineError(confirm != null ? OFFLINE_ACTION_REFUSAL : OFFLINE_SEND_REFUSAL)
  }
  const { res, body } = await post(
    `/api/sessions/${encodeURIComponent(sessionId)}/messages`, payload, { rejectRedirect },
  )
  if (res.status === 202 && body && (body.turn_id || body.status === 'queued')) return body
  // The stored completed answer of this journaled request is its answer,
  // not a failure. Require the same request identity and a turn identity;
  // anything else stays a tagged error.
  if (isCompletedJournalReply(res, body, request_id)) return body
  throw tagged(res, body, `POST /api/sessions/${sessionId}/messages -> ${res.status}`)
}

// --- Slash-menu registry --------------------------------------------------
// Commands + skills + tools in one tenant-scoped catalog (server:
// converse_registry.build_registry). Every entry carries `kind` — which is
// what web/src/composer.js rankEntries groups on — and `client_action`, which
// filterRunnable uses to drop anything this client cannot dispatch.
//
// Resolves to an empty list on ANY failure: the picker degrades to the tools
// the catalog lane already supplies rather than the composer erroring. A menu
// is not worth breaking the input over.
export async function fetchRegistry() {
  try {
    const headers = { 'X-Tenant-Id': TENANT, ...authHeaders() }
    const res = await fetch(`${API_BASE}/api/converse/registry`, { headers })
    noteUnauthorized(res, '/api/converse/registry', headers.Authorization)
    if (!res.ok) return { entries: [], counts: {} }
    const body = await res.json().catch(() => null)
    const entries = Array.isArray(body?.entries) ? body.entries : []
    return { entries, counts: body?.counts || {} }
  } catch {
    return { entries: [], counts: {} }
  }
}

// The standalone skills catalog is a fallback source for the slash picker.
// It must never make the composer fail when an older deployment lacks it.
export async function fetchSkills() {
  try {
    const headers = { 'X-Tenant-Id': TENANT, ...authHeaders() }
    const res = await fetch(`${API_BASE}/api/skills`, { headers })
    noteUnauthorized(res, '/api/skills', headers.Authorization)
    if (!res.ok) return { skills: [] }
    const body = await res.json().catch(() => null)
    return { skills: Array.isArray(body?.skills) ? body.skills : [] }
  } catch {
    return { skills: [] }
  }
}

// --- Interrupt (Esc / Stop) -----------------------------------------------
// Ends the session's ACTIVE turn. The server terminalizes it as
// `turn_complete{stop_reason:'interrupted'}` — an event this client already
// renders — so nothing new arrives on the wire and the transcript keeps the
// work done so far.
//
// A 409 means the turn already ended on its own (it is no longer the active
// turn) — the user's intent is satisfied either way, so this resolves rather
// than throwing: an interrupt that races completion is not an error the user
// should see.
export async function cancelTurn(sessionId, turnId, { signal } = {}) {
  const { res, body } = await post(
    `/api/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/cancel`,
    {},
    { signal },
  )
  if (res.status === 202) return body || { turn_id: turnId, status: 'cancelled' }
  if (res.status === 409) {
    const code = String(body?.error?.error_code || '').toLowerCase()
    if (code === 'turn_in_progress') {
      throw tagged(res, body, `POST /api/sessions/${sessionId}/turns/${turnId}/cancel -> ${res.status}`)
    }
    return { turn_id: turnId, status: 'already_ended' }
  }
  throw tagged(res, body, `POST /api/sessions/${sessionId}/turns/${turnId}/cancel -> ${res.status}`)
}

// --- Split-turn approval (wire §7) ----------------------------------------
// Step (a) only: record the decision. The caller then posts the confirm
// MESSAGE (postMessage with {confirm}) to start the resume turn — the server
// deliberately never auto-starts it.
export async function approve(confirmationId, approved) {
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const { res, body } = await post(
    `/api/agent/approvals/${encodeURIComponent(confirmationId)}`,
    { approved: !!approved },
  )
  if (!res.ok) throw tagged(res, body, `POST /api/agent/approvals/${confirmationId} -> ${res.status}`)
  return body || { resolved: true, approved: !!approved }
}

function guardPlanText(value) {
  const guard = guardedText(value)
  if (!guard.ok) throw new SecretRefusedError(guard.refusal)
}

export function sendAnswers(sessionId, questionId, answers) {
  return postMessage(sessionId, { answers: { question_id: questionId, answers } })
}

export async function listPendingApprovals(sessionId, limit = 100) {
  const bounded = Math.max(1, Math.min(Number(limit) || 100, 100))
  const query = `session_id=${encodeURIComponent(sessionId)}&limit=${bounded}`
  const { res, body } = await get(`/api/agent/approvals/pending?${query}`)
  if (!res.ok) throw tagged(res, body, `GET /api/agent/approvals/pending -> ${res.status}`)
  return Array.isArray(body?.approvals) ? body.approvals : []
}

// Human-only standard-service approval. The app resolves the stored broker
// identity, mints both short-lived credentials server-side, executes the exact
// stored call through the private harness host, and returns only a safe receipt.
export async function approveStandardService(approvalId, argumentDigest) {
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const { res, body } = await post('/api/mcp/gateway/approvals/execute', {
    approval_id: approvalId,
    argument_digest: argumentDigest,
  }, { rejectRedirect: true })
  if (!res.ok) {
    throw tagged(res, body, `POST /api/mcp/gateway/approvals/execute -> ${res.status}`)
  }
  return body
}

/**
 * Await the caller's hold after recording approval and before submitting its resume.
 * A held resolution leaves the approval recorded server-side, where the next
 * pending-approvals poll reports it as resume-required. Nothing is lost and
 * nothing runs until the caller permits the resume.
 */
export async function resolveApproval(
  confirmationId, owningSessionId, approved, decisionRecorded = false,
  { beforeResume = null, feedback, onRecorded, isCurrent } = {},
) {
  // Keep the feedback in this tab across the gap between the two POSTs.
  // Only a server-recorded denial can resume with a previously saved note.
  const scope = readActiveScope() || composerDraftAccountScope()
  const feedbackKey = scope && 'leaf.planFeedback:' + JSON.stringify([scope, owningSessionId, confirmationId])
  let storage
  if (!approved && feedbackKey) {
    try { storage = globalThis.sessionStorage } catch { /* Tab storage is optional for ordinary denials. */ }
    if (decisionRecorded && feedback == null) feedback = storage?.getItem(feedbackKey)
  }
  if (feedback != null) {
    if (approved || typeof feedback !== 'string' || feedback.length > 1000) throw new Error('Invalid plan feedback.')
    guardPlanText(feedback)
  }
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  if (!decisionRecorded) {
    if (feedback != null) {
      if (!storage) throw new Error('Could not save the pending plan feedback.')
      storage.setItem(feedbackKey, feedback)
    } else if (storage?.getItem(feedbackKey) != null) {
      storage.removeItem(feedbackKey)
    }
    await approve(confirmationId, approved)
    onRecorded?.()
  }
  if (isCurrent && !isCurrent()) return { held: true, recorded: true }
  if (approved && typeof beforeResume === 'function' && (await beforeResume()) === false) {
    return { held: true, recorded: true }
  }
  const result = await postMessage(owningSessionId, {
    confirm: { confirmationId, approved: !!approved, ...(feedback != null ? { feedback } : {}) },
  })
  if (feedback != null) {
    storage?.removeItem(feedbackKey)
    return { ...result, planRevised: true }
  }
  return result
}

// --- Event stream ---------------------------------------------------------
// SSE on GET /api/sessions/{id}/stream?after_seq=N with automatic
// reconnect (replaying from the last seen seq — the harness replays from
// sessions.db), PLUS a transcript poll fallback that works when SSE is
// blocked. Both channels feed one seq-deduped deliver(), so overlap is safe
// and events arrive exactly once, in order.
//
// Authenticated SSE uses fetch so it carries the same bearer and tenant as
// polling. Public callers may still use native EventSource.
//
// handlers: { [eventType]: (data, envelope) => {}, onEvent(envelope),
//             onStreamDown() } — all optional. Returns { close(), seq }.
// Poll fallback window (the transcript route returns the most recent N events,
// ascending, with no after_seq cursor): starts cheap, widens when a gap is
// detected, resets once caught up.
const POLL_LIMIT = 200
const POLL_LIMIT_MAX = 10000

export function openStream(sessionId, afterSeq = 0, handlers = {}) {
  let closed = false
  const cursor = createStreamCursor(afterSeq)
  let es = null
  let pollTimer = null
  let pollTimeout = null
  let pollLimit = POLL_LIMIT
  let polling = null
  let pollController = null
  let streamController = null
  let streamReader = null
  let useFetch = false
  const connection = (state) => { if (!closed) handlers.onConnectionState?.(state) }

  const closeActiveTransport = () => {
    streamController?.abort()
    streamController = null
    if (streamReader) {
      void streamReader.cancel().catch(() => {})
      streamReader = null
    }
    if (es) {
      try { es.close() } catch { /* noop */ }
      es = null
    }
  }

  let reconnect = null

  const stop = () => {
    if (closed) return
    closed = true
    pollController?.abort()
    reconnect?.stop()
    closeActiveTransport()
    if (pollTimer) clearInterval(pollTimer)
    if (pollTimeout) clearTimeout(pollTimeout)
  }

  const deliver = (envelope, sseId = null) => {
    if (closed || !cursor.accept(envelope, sseId)) return
    try {
      announceViewRequest(envelope, sessionId)
      recordTurnUsageEnvelope(envelope, sessionId)
      const h = handlers[envelope.type]
      if (h) h(envelope.data || {}, envelope)
      if (!closed && handlers.onEvent) handlers.onEvent(envelope)
    } catch { /* a handler exception must never kill the stream */ }
  }

  const parse = (raw) => {
    try { return JSON.parse(raw) } catch { return null }
  }

  const openFetch = async (headers, attempt) => {
    const controller = new AbortController()
    streamController = controller
    let reader = null
    let dropError = null
    try {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/stream`
      const res = await fetch(cursor.buildStreamUrl(API_BASE, sessionId), {
        method: 'GET', headers: { Accept: 'text/event-stream', 'X-Tenant-Id': TENANT, ...headers },
        signal: controller.signal, cache: 'no-store', redirect: 'error',
      })
      if (closed || !reconnect.isCurrent(attempt)) return
      noteUnauthorized(res, path, headers.Authorization)
      if (res.status === 401 || res.status === 403) {
        connection(res.status === 401 ? 'authentication' : 'workspace')
        stop()
        return
      }
      if (!res.ok || !res.body?.getReader) {
        const err = new Error('Stream unavailable')
        if (!res.ok) {
          err.status = res.status
          err.retryable = isRetryableStreamStatus(res.status)
        }
        throw err
      }
      reader = res.body.getReader()
      streamReader = reader
      reconnect.markConnected(attempt)
      void reconcile()
      const decoder = new TextDecoder()
      let line = '', data = [], sseId = null, skipLF = false
      const consumeLine = () => {
        if (!line) {
          const env = parse(data.join('\n'))
          const frameId = sseId
          data = []
          sseId = null
          if (env && typeof env.type === 'string' && STREAM_EVENT_TYPES.includes(env.type)
            && Number.isSafeInteger(env.seq) && env.seq > 0) {
            reconnect.markActivity(attempt)
            deliver(env, frameId)
          }
        } else if (!line.startsWith(':')) {
          const colon = line.indexOf(':')
          const field = colon < 0 ? line : line.slice(0, colon)
          let value = colon < 0 ? '' : line.slice(colon + 1)
          if (value.startsWith(' ')) value = value.slice(1)
          if (field === 'data') data.push(value)
          else if (field === 'id' && !value.includes('\0')) sseId = value
        }
        line = ''
      }
      while (!closed && reconnect.isCurrent(attempt)) {
        const chunk = await reader.read()
        if (closed || !reconnect.isCurrent(attempt) || controller.signal.aborted || chunk.done) break
        for (const char of decoder.decode(chunk.value, { stream: true })) {
          if (closed || !reconnect.isCurrent(attempt)) break
          if (skipLF && char === '\n') { skipLF = false; continue }
          skipLF = char === '\r'
          if (char === '\r' || char === '\n') consumeLine()
          else line += char
        }
      }
    } catch (err) {
      dropError = err
      /* polling covers disconnects and unavailable streaming bodies */
    }
    finally {
      controller.abort()
      if (reader) {
        try { await reader.cancel() } catch { /* disconnected */ }
        reader.releaseLock()
      }
      if (streamReader === reader) streamReader = null
      if (streamController === controller) streamController = null
      reconnect.onDrop(attempt, {
        retryable: isRetryableStreamError(dropError),
        state: 'retrying',
        fatal: false,
      })
    }
  }

  const openEs = (attempt) => {
    if (closed || !reconnect.isCurrent(attempt)) return
    const headers = authHeaders()
    useFetch = useFetch || !!headers.Authorization
    if (useFetch) { void openFetch(headers, attempt); return }
    if (typeof EventSource === 'undefined') return
    let source = null
    try {
      source = new EventSource(cursor.buildStreamUrl(API_BASE, sessionId))
      es = source
    } catch (err) {
      es = null
      reconnect.onDrop(attempt, { retryable: isRetryableStreamError(err) })
      return
    }
    const onEvt = (ev) => {
      if (!reconnect.isCurrent(attempt)) return
      const env = parse(ev.data)
      if (env) {
        reconnect.markConnected(attempt)
        deliver(env, ev.lastEventId || null)
      }
    }
    for (const t of STREAM_EVENT_TYPES) source.addEventListener(t, onEvt)
    source.onmessage = onEvt // defensive: unnamed frames still carry the envelope
    source.onopen = () => {
      if (!reconnect.isCurrent(attempt)) return
      reconnect.markConnected(attempt)
      void reconcile()
    }
    source.onerror = () => {
      if (!reconnect.isCurrent(attempt)) return
      // Reconnect with after_seq replay; backoff caps at 10s. The transcript
      // poll keeps events flowing while the SSE leg is down.
      try { source.close() } catch { /* noop */ }
      if (es === source) es = null
      reconnect.onDrop(attempt, { retryable: true })
    }
  }

  const pollOnce = async () => {
    if (closed) return
    if (isBrowserOffline()) {
      connection('retrying')
      return
    }
    pollController = new AbortController()
    pollTimeout = setTimeout(() => pollController?.abort(), 8000)
    try {
      for (;;) {
        if (closed) return
        const headers = { 'X-Tenant-Id': TENANT, ...authHeaders() }
        const res = noteUnauthorized(await fetch(
          `${API_BASE}/api/sessions/${encodeURIComponent(sessionId)}/transcript?limit=${pollLimit}`,
          { headers, signal: pollController.signal },
        ), `/api/sessions/${sessionId}/transcript`, headers.Authorization)
        if (closed) return
        if (res.status === 401) {
          connection('authentication')
          stop()
          return
        }
        if (!res.ok) { connection(res.status === 403 ? 'workspace' : 'retrying'); return }
        const body = await res.json().catch(() => null)
        if (closed) return
        if (!Array.isArray(body?.events)) { connection('retrying'); return }
        const events = (body && body.events) || [] // ascending seq
        // The transcript window is the most recent N only: a first seq beyond
        // lastSeq+1 means events between fell off the front of the window.
        // Delivering the tail anyway would advance lastSeq past the gap, and
        // the SSE reconnect (after_seq=lastSeq) could never replay it: widen
        // the window until it reaches lastSeq+1 instead. At the cap, deliver
        // the tail rather than nothing (bounded, and only past a 10k-event gap).
        const firstSeq = events.length ? Number(events[0].seq) : NaN
        if (Number.isFinite(firstSeq) && firstSeq > cursor.seq + 1 && pollLimit < POLL_LIMIT_MAX) {
          pollLimit = Math.min(pollLimit * 4, POLL_LIMIT_MAX)
          continue
        }
        for (const env of events) deliver(env)
        connection('connected')
        pollLimit = POLL_LIMIT // caught up; back to the cheap window
        return
      }
    } catch { connection('retrying') }
    finally { clearTimeout(pollTimeout); pollTimeout = null; pollController = null }
  }
  const reconcile = () => {
    if (!polling) polling = pollOnce().finally(() => { polling = null })
    return polling
  }

  reconnect = createStreamReconnectController({
    connect: openEs,
    disconnect: closeActiveTransport,
    onReconcile: () => { void reconcile() },
    onState: connection,
    onStreamDown: () => {
      handlers.onStreamDown?.()
      trackStreamDown(1)
    },
  })

  reconnect.start()
  pollTimer = setInterval(reconcile, 2500)
  reconcile()

  return {
    reconcile,
    close: stop,
    get seq() { return cursor.seq },
  }
}
