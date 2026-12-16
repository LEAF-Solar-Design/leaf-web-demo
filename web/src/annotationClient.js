import { authHeaders, config, noteUnauthorized } from './api.js'
import {
  DEFAULT_PIN_PAGE_LIMIT,
  MAX_PIN_PAGE_LIMIT,
  PIN_FILTERS,
  buildAnchorPayload,
  isUuid,
  isValidCursor,
  normalizePin,
  normalizePinListResponse,
  normalizeReply,
  validateCommentBody,
} from './lib/annotationPins.js'

const API_BASE = config.apiBase
const TENANT = config.tenant

export const ANNOTATION_TIMEOUT_MS = 15_000
export const COMMENT_READ_TIMEOUT_MS = 15_000
export const COMMENT_MUTATION_TIMEOUT_MS = 30_000

const STATES = new Set(['pending', 'accepted', 'rejected', 'expired', 'stale'])
const KINDS = new Set(['apply', 'undo'])
const HEX40 = /^[0-9a-f]{40}$/
const HEX64 = /^[0-9a-f]{64}$/

const COMMENT_STATUS_MESSAGES = Object.freeze({
  401: 'Your session is not signed in. Sign in again to access drawing comments.',
  403: 'Your project role cannot perform this comment action.',
  404: 'Comment or drawing not found.',
  409: 'The project is archived or the comment limit is reached.',
  422: 'Comment request is invalid.',
  503: 'Comments are unavailable. Try again.',
})

function headers(json = false) {
  return {
    ...(json ? { 'Content-Type': 'application/json' } : {}),
    'X-Tenant-Id': TENANT,
    ...authHeaders(),
  }
}

function safeError(status = 0, { timedOut = false } = {}) {
  const error = new Error('Annotation status could not be updated. Nothing changed.')
  error.status = status
  if (timedOut) {
    error.timedOut = true
    error.code = 'timeout'
  }
  return error
}

function cleanServerMessage(raw) {
  if (typeof raw !== 'string') return null
  const text = raw.trim()
  if (!text || text.length > 160) return null
  if (/[\r\n{}<>]|\/api\/|->\s*\d{3}\b|\b(GET|POST|PUT|PATCH|DELETE)\b/.test(text)) return null
  return text
}

function commentError(status = 0, { message = null, reasonCode = null, retryable = false, timedOut = false, aborted = false } = {}) {
  const fallback = timedOut
    ? 'The comment request timed out. Try again.'
    : status === 0
      ? 'Could not reach the comment service. Check your connection and try again.'
      : COMMENT_STATUS_MESSAGES[status] || (status >= 500
        ? 'Comments are unavailable. Try again.'
        : 'Comment action could not be completed. Nothing changed.')
  const error = new Error(cleanServerMessage(message) || fallback)
  error.status = status
  if (reasonCode) error.reasonCode = reasonCode
  if (retryable || status >= 500) error.retryable = true
  if (timedOut) {
    error.timedOut = true
    error.code = 'timeout'
  }
  if (aborted) {
    error.aborted = true
    error.name = 'AbortError'
  }
  return error
}

async function runWithDeadline(task, { signal: outerSignal, timeoutMs = ANNOTATION_TIMEOUT_MS } = {}) {
  const controller = new AbortController()
  let timedOut = false
  const onOuterAbort = () => controller.abort(outerSignal.reason)
  if (outerSignal) {
    if (outerSignal.aborted) controller.abort(outerSignal.reason)
    else outerSignal.addEventListener('abort', onOuterAbort, { once: true })
  }
  const budgetMs = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : ANNOTATION_TIMEOUT_MS
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort(new DOMException('Request timed out', 'TimeoutError'))
  }, budgetMs)
  try {
    return await task({
      signal: controller.signal,
      isTimedOut: () => timedOut,
      isOuterAborted: () => Boolean(outerSignal?.aborted) && !timedOut,
    })
  } finally {
    clearTimeout(timer)
    if (outerSignal) outerSignal.removeEventListener('abort', onOuterAbort)
  }
}

function nullable(value, check) {
  return value === null || check(value)
}

export function projectAnnotation(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) throw safeError()
  const isInt = (value) => Number.isInteger(value) && value >= 0
  const isString = (value) => typeof value === 'string' && value.length > 0
  if (!isString(body.decision_copy)
      || !isString(body.batch_id)
      || !isInt(body.revision)
      || !STATES.has(body.state)
      || !KINDS.has(body.kind)
      || !HEX64.test(body.payload_digest)
      || !Number.isInteger(body.payload_count) || body.payload_count < 1
      || !isInt(body.base_version)
      || !HEX40.test(body.base_commit) || !HEX40.test(body.base_tree)
      || !HEX40.test(body.preview_commit) || !HEX40.test(body.preview_tree)
      || !nullable(body.retry_of_batch_id, isString)
      || !nullable(body.reverses_batch_id, isString)
      || !nullable(body.reverses_commit, (value) => HEX40.test(value))
      || !nullable(body.reverses_tree, (value) => HEX40.test(value))
      || !nullable(body.applied_version, isInt)
      || !isInt(body.target_version)
      || !HEX40.test(body.target_commit) || !HEX40.test(body.target_tree)) {
    throw safeError()
  }
  return Object.freeze({
    decisionCopy: body.decision_copy,
    batchId: body.batch_id,
    revision: body.revision,
    state: body.state,
    kind: body.kind,
    payloadDigest: body.payload_digest,
    payloadCount: body.payload_count,
    baseVersion: body.base_version,
    baseCommit: body.base_commit,
    baseTree: body.base_tree,
    previewCommit: body.preview_commit,
    previewTree: body.preview_tree,
    retryOfBatchId: body.retry_of_batch_id,
    reversesBatchId: body.reverses_batch_id,
    reversesCommit: body.reverses_commit,
    reversesTree: body.reverses_tree,
    appliedVersion: body.applied_version,
    targetVersion: body.target_version,
    targetCommit: body.target_commit,
    targetTree: body.target_tree,
  })
}

export async function fetchCurrentAnnotation(sessionId, options = {}) {
  const path = `/api/overlay/annotations/current?session_id=${encodeURIComponent(sessionId)}`
  const requestHeaders = headers()
  return runWithDeadline(async ({ signal, isTimedOut }) => {
    let res
    try {
      res = await fetch(`${API_BASE}${path}`, { method: 'GET', headers: requestHeaders, signal })
    } catch {
      throw safeError(0, { timedOut: isTimedOut() })
    }
    noteUnauthorized(res, '/api/overlay/annotations/current', requestHeaders.Authorization)
    if (res.status === 204 || res.status === 404) return null
    let body = null
    try {
      body = await res.json()
    } catch {
      if (isTimedOut()) throw safeError(0, { timedOut: true })
    }
    if (!res.ok) throw safeError(res.status)
    return projectAnnotation(body)
  }, options)
}

async function mutate(batchId, action, keyName, key, options = {}) {
  const path = `/api/overlay/annotations/${encodeURIComponent(batchId)}/${action}`
  const requestHeaders = headers(true)
  return runWithDeadline(async ({ signal, isTimedOut }) => {
    let res
    try {
      res = await fetch(`${API_BASE}${path}`, {
        method: 'POST',
        headers: requestHeaders,
        body: JSON.stringify({ [keyName]: key }),
        signal,
      })
    } catch {
      throw safeError(0, { timedOut: isTimedOut() })
    }
    let body = null
    try {
      body = await res.json()
    } catch {
      if (isTimedOut()) throw safeError(0, { timedOut: true })
    }
    noteUnauthorized(res, path, requestHeaders.Authorization)
    if (!res.ok) throw safeError(res.status)
    return projectAnnotation(body)
  }, options)
}

export const acceptAnnotation = (batchId, decisionKey, options) => (
  mutate(batchId, 'accept', 'decision_key', decisionKey, options)
)
export const rejectAnnotation = (batchId, decisionKey, options) => (
  mutate(batchId, 'reject', 'decision_key', decisionKey, options)
)
export const retryAnnotation = (batchId, requestKey, options) => (
  mutate(batchId, 'retry', 'request_key', requestKey, options)
)
export const undoAnnotation = (batchId, requestKey, options) => (
  mutate(batchId, 'undo', 'request_key', requestKey, options)
)

// ---------------------------------------------------------------------------
// Shared drawing comment pins (Full Studio COL-02)
// Exact router contract: server/routers/drawing_comments.py
// Base path: /api/projects/{project_id}/drawings/{drawing_id}/comments
// ---------------------------------------------------------------------------

function requireScopeUuid(value, label) {
  if (!isUuid(value)) {
    throw commentError(422, { message: `Invalid ${label} id.` })
  }
  return String(value).trim()
}

function commentsBasePath(scope) {
  const projectId = requireScopeUuid(scope?.projectId, 'project')
  const drawingId = requireScopeUuid(scope?.drawingId, 'drawing')
  return `/api/projects/${encodeURIComponent(projectId)}/drawings/${encodeURIComponent(drawingId)}/comments`
}

function commentHeaders(scope, json = false) {
  const orgId = isUuid(scope?.orgId) ? String(scope.orgId).trim() : null
  const projectId = requireScopeUuid(scope?.projectId, 'project')
  return {
    ...(json ? { 'Content-Type': 'application/json' } : {}),
    'X-Tenant-Id': orgId || TENANT,
    ...(orgId ? { 'X-Org-Id': orgId } : {}),
    'X-Project-Id': projectId,
    ...authHeaders(),
  }
}

async function commentRequest(scope, path, { method = 'GET', jsonBody = undefined, timeoutMs, signal, fetchImpl = fetch } = {}) {
  const hasBody = jsonBody !== undefined
  const requestHeaders = commentHeaders(scope, hasBody)
  const resolvedTimeout = timeoutMs ?? (method === 'GET' ? COMMENT_READ_TIMEOUT_MS : COMMENT_MUTATION_TIMEOUT_MS)

  return runWithDeadline(async ({ signal: requestSignal, isTimedOut, isOuterAborted }) => {
    let res
    try {
      const init = {
        method,
        headers: requestHeaders,
        cache: 'no-store',
        signal: requestSignal,
      }
      if (hasBody) {
        init.body = JSON.stringify(jsonBody)
      }
      res = await fetchImpl(`${API_BASE}${path}`, init)
    } catch {
      if (isOuterAborted()) throw commentError(0, { aborted: true })
      throw commentError(0, { timedOut: isTimedOut() })
    }

    noteUnauthorized(res, path, requestHeaders.Authorization)

    let body = null
    try {
      body = await res.json()
    } catch {
      if (isOuterAborted()) throw commentError(0, { aborted: true })
      if (isTimedOut()) throw commentError(0, { timedOut: true })
    }

    if (!res.ok) {
      const serverErr = body?.error && typeof body.error === 'object' ? body.error : null
      const rawMessage = serverErr?.message ?? (typeof body?.detail === 'string' ? body.detail : null)
      const reasonCode = typeof serverErr?.reason_code === 'string' ? serverErr.reason_code : null
      throw commentError(res.status, {
        message: rawMessage,
        reasonCode,
        retryable: Boolean(serverErr?.retryable),
      })
    }

    if (!body || typeof body !== 'object') {
      throw commentError(res.status, { message: 'Comment response could not be read.' })
    }
    return body
  }, { signal, timeoutMs: resolvedTimeout })
}

export async function listDrawingComments(scope, { status = 'open', cursor = null, limit = DEFAULT_PIN_PAGE_LIMIT, signal, timeoutMs, fetchImpl } = {}) {
  const base = commentsBasePath(scope)
  const cleanStatus = PIN_FILTERS.includes(status) ? status : 'open'
  const cleanLimit = Number.isInteger(limit) && limit >= 1 && limit <= MAX_PIN_PAGE_LIMIT
    ? limit
    : DEFAULT_PIN_PAGE_LIMIT
  const params = new URLSearchParams({ status: cleanStatus, limit: String(cleanLimit) })
  if (cursor != null && cursor !== '') {
    if (!isValidCursor(String(cursor))) {
      throw commentError(422, { message: 'Comment page cursor is invalid.' })
    }
    params.set('cursor', String(cursor))
  }
  const body = await commentRequest(scope, `${base}?${params.toString()}`, {
    method: 'GET',
    signal,
    timeoutMs,
    fetchImpl,
  })
  const normalized = normalizePinListResponse(body)
  if (!normalized) {
    throw commentError(502, { message: 'Comment list response could not be read.' })
  }
  return normalized
}

export async function createDrawingComment(scope, { anchor, body }, options = {}) {
  const base = commentsBasePath(scope)
  const builtAnchor = buildAnchorPayload(anchor)
  if (!builtAnchor.ok) throw commentError(422, { message: builtAnchor.reason })
  const checkedBody = validateCommentBody(body)
  if (!checkedBody.ok) throw commentError(422, { message: checkedBody.reason })

  const data = await commentRequest(scope, base, {
    method: 'POST',
    jsonBody: { anchor: builtAnchor.anchor, body: checkedBody.text },
    ...options,
  })
  const pin = normalizePin(data.pin)
  if (!pin) throw commentError(502, { message: 'Created comment response could not be read.' })
  return pin
}

export async function replyToDrawingComment(scope, pinId, { body }, options = {}) {
  const base = commentsBasePath(scope)
  const validPinId = requireScopeUuid(pinId, 'comment')
  const checkedBody = validateCommentBody(body)
  if (!checkedBody.ok) throw commentError(422, { message: checkedBody.reason })

  const data = await commentRequest(scope, `${base}/${encodeURIComponent(validPinId)}/replies`, {
    method: 'POST',
    jsonBody: { body: checkedBody.text },
    ...options,
  })
  const pin = normalizePin(data.pin)
  const reply = normalizeReply(data.reply)
  if (!pin || !reply) throw commentError(502, { message: 'Reply response could not be read.' })
  return { pin, reply }
}

export async function resolveDrawingComment(scope, pinId, options = {}) {
  const base = commentsBasePath(scope)
  const validPinId = requireScopeUuid(pinId, 'comment')
  const data = await commentRequest(scope, `${base}/${encodeURIComponent(validPinId)}/resolve`, {
    method: 'POST',
    ...options,
  })
  const pin = normalizePin(data.pin)
  if (!pin) throw commentError(502, { message: 'Resolved comment response could not be read.' })
  return pin
}

export async function reopenDrawingComment(scope, pinId, options = {}) {
  const base = commentsBasePath(scope)
  const validPinId = requireScopeUuid(pinId, 'comment')
  const data = await commentRequest(scope, `${base}/${encodeURIComponent(validPinId)}/reopen`, {
    method: 'POST',
    ...options,
  })
  const pin = normalizePin(data.pin)
  if (!pin) throw commentError(502, { message: 'Reopened comment response could not be read.' })
  return pin
}

export async function deleteDrawingComment(scope, pinId, options = {}) {
  const base = commentsBasePath(scope)
  const validPinId = requireScopeUuid(pinId, 'comment')
  const data = await commentRequest(scope, `${base}/${encodeURIComponent(validPinId)}`, {
    method: 'DELETE',
    ...options,
  })
  return { id: typeof data.id === 'string' ? data.id : validPinId, deleted: data.deleted === true }
}

export async function deleteDrawingCommentReply(scope, pinId, replyId, options = {}) {
  const base = commentsBasePath(scope)
  const validPinId = requireScopeUuid(pinId, 'comment')
  const validReplyId = requireScopeUuid(replyId, 'reply')
  const data = await commentRequest(
    scope,
    `${base}/${encodeURIComponent(validPinId)}/replies/${encodeURIComponent(validReplyId)}`,
    {
      method: 'DELETE',
      ...options,
    },
  )
  return { id: typeof data.id === 'string' ? data.id : validReplyId, deleted: data.deleted === true }
}
