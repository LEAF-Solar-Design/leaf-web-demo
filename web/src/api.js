// API layer — the single seam between the frontend and the backend.
// In MOCK mode (default) it serves /api/tools, /api/run, /api/author from
// local fixtures + a client-side engine, so `npm run dev` demos with no
// backend. In LIVE mode it proxies to the Lane D server.
//
// LIVE /api/run is ASYNC (CONTRACT-ADDENDUM §7): POST returns HTTP 202
// {job_id, status:"submitted"}; the job runs in the background and is polled
// (GET /api/jobs/{id}) / streamed (SSE /api/jobs/{id}/stream) to a terminal
// state. `runToolAsync` hides all of that and resolves with the §3 envelope
// (job.result on complete; a §3-shaped error envelope on failed) — so callers
// see the same shape the old synchronous /api/run used to return.

import { createRunSubmissionRequest } from './runIntent.js'
import { compactBytes, MAX_SEED_BYTES } from './components/converse/autoCadSeed.js'
import { clearInvestorWorkspace, isInvestorToken } from './investorDemo.js'
import { readSourceFailureBody, sourceInitializationError } from './lib/sourceFailureDiagnostic.js'
import { isSolarReasonCode } from './solar/solarSettingsWire.js'
import { runMock } from './mock/mockEngine.js'
import { authorMock } from './mock/mockAuthor.js'
import { matchPrompt, MIN_RUN_MATCH_CONF } from './mock/mockNlPrompt.js'
import { humanizeError } from './errorHumanize.js'
import { CAD_SYNC_SUFFIX, cadSyncForm, hasSyncablePlan, storeRefusalSentence } from './cadedit/projectCadSync.js'
import { PLAN_REQUIRED_MESSAGE } from './errorPresentation.js'
import { groupToolsByFamily } from './mock/mockCapabilities.js'
import { listMockCatalogTools, registerMockCatalogTool } from './mock/mockCatalog.js'
import { DEFAULT_FETCH_TIMEOUT_MS, fetchWithBudget } from './fetchBudget.js'
import * as mockVersions from './mock/mockVersions.js'
import { track, trackErrorShown } from './telemetry.js'
// The credential guard rides the WIRE, not the composers (slice 8a round 3).
// Every function below that carries user-typed free text toward a model calls
// guardedText FIRST — above its mock branch too, so the demo and the live app
// refuse identically — and throws SecretRefusedError instead of sending. See
// lib/secretGuardTransport.js for why the guard is here and not in a composer.
import { SecretRefusedError, guardedText } from './lib/secretGuardTransport.js'
import { createSolarProjectClient } from './solar/solarProjectClient.js'
import { sameSolarDrawingBinding } from './solar/solarDrawingBinding.js'
import { notifyActiveScopeChanged, readActiveScope } from './auth/activeScope.js'
import { setAccountWorkspace } from './auth/accountIdentity.js'
import { serviceState, serviceHeaders, serviceRequestAuthority, authorityStorage, rememberServiceResponse, invalidateServiceResponse } from './lib/serviceAuthSession.js'
import { isHostAuthMode, hostAuthState, hostReauth } from './lib/hostAuthSession.js'
import { OFFLINE_ACTION_REFUSAL, createOfflineError, isBrowserOffline } from './lib/streamResume.js'

// A deployed static bundle talks to the app through the same public origin.
// Local stacks pass VITE_API_BASE explicitly from .env or docker-compose.
// `import.meta.env?.` rather than `import.meta.env.`: vite always defines the
// object, plain node never does, and the existing `?? ''` only defended against
// a missing VALUE. Without the optional chain this module throws on import
// outside vite, which put every pure function downstream of it out of reach of
// a `node --test` unit test.
const API_BASE = import.meta.env?.VITE_API_BASE ?? ''
const STARTUP_FETCH_TIMEOUT_MS = Number(import.meta.env?.VITE_STARTUP_FETCH_TIMEOUT_MS || 5000)
// Drawing-scoped Catalog reads evaluate readiness against the saved graph.
const DRAWING_CAPABILITIES_TIMEOUT_MS = Number(import.meta.env?.VITE_STARTUP_FETCH_TIMEOUT_MS || 15_000)
// Default to mock unless explicitly disabled (VITE_MOCK=0).
const MOCK_DEFAULT = import.meta.env?.VITE_MOCK !== '0'
// Tenant stub (X-Tenant-Id header) until real auth lands — matches the
// server default so the broker ledger / job list stay consistent.
const TENANT = import.meta.env?.VITE_TENANT_ID || 'demo-tenant'
// Auth seam (auth0-identity-signup): the platform JWT lives in localStorage
// under `leaf.jwt`. When present we attach `Authorization: Bearer <token>` to
// EVERY /api call so LEAF_AUTH_LIVE=1 works from the UI; when absent, headers are
// byte-identical to the open-demo path (zero behavior change off-auth).
const AUTH_KEY = 'leaf.jwt'
const GUEST_SESSION_KEY = 'leaf.guest_session'
const unauthorizedListeners = new Set()

export const config = { apiBase: API_BASE, get mockDefault() { return serviceState().mode || isHostAuthMode() ? false : MOCK_DEFAULT }, tenant: TENANT }

const SOURCE_UUID = /^(?!00000000-0000-0000-0000-000000000000$)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const sourceHash = (value, size) => typeof value === 'string' && new RegExp(`^[0-9a-f]{${size}}$`).test(value)
const sourceUnavailable = () => new Error('Project source is unavailable. Refresh to review its current state.')
const preGenerationRefusals = new WeakMap()
const VIDEO_REFUSAL_MESSAGE = 'Private video decoding is unavailable. Source generation did not start.'
const refusalKeys = ['schema', 'project_id', 'source_request_id', 'source_profile', 'action',
  'authority_session_id', 'authority_turn_id', 'stage']
const closedSourceObject = (value, keys) => value && typeof value === 'object' && !Array.isArray(value)
  && Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key))
export function isProjectSourcePreGenerationRefusal(error, expected) {
  const witness = preGenerationRefusals.get(error)
  return !!witness && closedSourceObject(expected, refusalKeys)
    && refusalKeys.every((key) => witness[key] === expected[key])
}
function readVideoRefusal(value, expected) {
  if (!closedSourceObject(value, ['error', 'refusal']) || !closedSourceObject(value.error, ['code', 'message'])
    || value.error.code !== 'video_unavailable' || value.error.message !== VIDEO_REFUSAL_MESSAGE
    || !closedSourceObject(value.refusal, refusalKeys)
    || refusalKeys.some((key) => value.refusal[key] !== expected[key])) return null
  return Object.freeze({ ...value.refusal })
}
export function isSourceUuid(value) { return typeof value === 'string' && SOURCE_UUID.test(value) }
function sourceId(value) {
  if (!isSourceUuid(value)) throw sourceUnavailable()
  return value
}
const SOURCE_FIELDS = ['schema', 'project_id', 'source_request_id', 'state', 'version', 'receipt_digest',
  'base_commit', 'source_commit', 'source_tree', 'changed_paths', 'created_at', 'updated_at']
const SOURCE_STATES = ['staged', 'awaiting_confirmation', 'publishing', 'published', 'rejected',
  'conflicted', 'failed', 'superseded', 'rolled_back']
function sourceTimestamp(value) {
  if (typeof value !== 'string' || value.length > 64
    || !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?$/.test(value)
    || !Number.isFinite(Date.parse(value))) return false
  const day = value.slice(0, 10)
  return new Date(`${day}T00:00:00Z`).toISOString().slice(0, 10) === day
}
function sourceProfile(sourceContext = 'browser') {
  if (sourceContext === 'browser') return { route: 'browser', schema: 'leaf.browser-project-source.v1' }
  if (sourceContext === 'native') return { route: 'native', schema: 'leaf.native-project-source.v1' }
  throw sourceUnavailable()
}
export function validateProjectSource(value, projectId, requestId, sourceContext = 'browser') {
  const profile = sourceProfile(sourceContext)
  if (!value || Object.keys(value).length !== SOURCE_FIELDS.length || SOURCE_FIELDS.some((key) => !Object.hasOwn(value, key))
    || value.schema !== profile.schema || value.project_id !== projectId
    || !isSourceUuid(value.project_id) || !isSourceUuid(value.source_request_id)
    || (requestId && value.source_request_id !== requestId) || !SOURCE_STATES.includes(value.state)
    || !Number.isInteger(value.version) || value.version < 1 || value.version > 2147483647
    || !sourceHash(value.receipt_digest, 64) || !sourceHash(value.base_commit, 40)
    || !sourceHash(value.source_commit, 40) || !sourceHash(value.source_tree, 40)
    || !Array.isArray(value.changed_paths) || value.changed_paths.length > 1000
    || value.changed_paths.some((path) => typeof path !== 'string' || !path || path.length > 4096
      || path.startsWith('/') || path.includes('\\') || path.split('/').some((part) => !part || part === '..' || part === '.') || /[\x00-\x1f]/.test(path))
    || new Set(value.changed_paths).size !== value.changed_paths.length
    || !sourceTimestamp(value.created_at) || !sourceTimestamp(value.updated_at)
    || Date.parse(value.updated_at) < Date.parse(value.created_at)) throw sourceUnavailable()
  return value
}
function sourceBody(action, body, sourceContext) {
  const fields = action === 'request'
    ? ['source_request_id', 'requirements', 'source_operation', 'material_refs']
    : ['receipt_digest', 'expected_version', ...(action === 'confirm' ? ['confirmation_id'] : [])]
  if (!body || fields.some((key) => !Object.hasOwn(body, key))
    || Object.keys(body).some((key) => !fields.includes(key) && !(action === 'request' && key === 'expected_base_commit'))) throw sourceUnavailable()
  if (action === 'request') {
    sourceId(body.source_request_id)
    if (sourceContext === 'native' && body.source_operation === 'create' && (!body.material_refs?.length
      || Object.hasOwn(body, 'expected_base_commit'))) throw sourceUnavailable()
    if (typeof body.requirements !== 'string' || !body.requirements.trim() || body.requirements.includes('\0')
      || new TextEncoder().encode(body.requirements).length > 16384
      || !['create', 'edit'].includes(body.source_operation)
      || (body.source_operation === 'edit' && !sourceHash(body.expected_base_commit, 40))
      || (body.expected_base_commit !== undefined && !sourceHash(body.expected_base_commit, 40))
      || !Array.isArray(body.material_refs) || body.material_refs.length > 8
      || body.material_refs.some((ref) => !ref || Object.keys(ref).sort().join(',') !== 'material_id,sha256'
        || !isSourceUuid(ref.material_id) || !sourceHash(ref.sha256, 64))
      || new Set(body.material_refs.map((ref) => ref.material_id)).size !== body.material_refs.length) throw sourceUnavailable()
  } else if (!sourceHash(body.receipt_digest, 64) || !Number.isInteger(body.expected_version)
    || body.expected_version < 1 || body.expected_version > 2147483647
    || (action === 'confirm' && !isSourceUuid(body.confirmation_id))) throw sourceUnavailable()
}
async function projectSourceRequest(projectId, requestId, action, body, { expectedScope, signal, authority, allowSecretOnce = false,
  sourceContext = 'browser', materialMetadata } = {}) {
  const profile = sourceProfile(sourceContext)
  sourceId(projectId)
  if (requestId !== null) sourceId(requestId)
  if (action) {
    sourceBody(action, body, sourceContext)
    if (action === 'request' && Array.isArray(materialMetadata)
      && materialMetadata.some((row) => row?.media_type === 'video/quicktime')
      && (sourceContext !== 'native' || body.source_operation !== 'create')) throw sourceUnavailable()
    if (sourceContext === 'native' && action === 'request' && materialMetadata !== undefined) {
      if (!Array.isArray(materialMetadata) || materialMetadata.length !== body.material_refs.length
        || body.material_refs.some((ref) => {
          const rows = materialMetadata.filter((row) => row?.material_id === ref.material_id)
          const row = rows[0]
          return rows.length !== 1 || row.project_id !== projectId || !isSourceUuid(row.org_id)
            || !isSourceUuid(row.actor_binding_id) || row.sha256 !== ref.sha256 || typeof row.name !== 'string' || !row.name.trim()
            || !['text/plain', 'application/json', 'video/quicktime'].includes(row.media_type)
            || !Number.isInteger(row.byte_size) || row.byte_size < 1
            || row.byte_size > (row.media_type === 'video/quicktime' ? 64 * 1024 * 1024 : 1048576)
        }) || materialMetadata.filter((row) => row.media_type === 'video/quicktime').length > 1
        || (materialMetadata.some((row) => row.media_type === 'video/quicktime')
          && !materialMetadata.some((row) => ['text/plain', 'application/json'].includes(row.media_type)))
        || materialMetadata.filter((row) => row.media_type !== 'video/quicktime')
          .reduce((total, row) => total + row.byte_size, 0) > 4194304) throw sourceUnavailable()
    }
    if (action === 'request') {
      const verdict = guardedText(body.requirements, { allowSecretOnce })
      if (!verdict.ok) throw new SecretRefusedError(verdict.refusal)
    }
    if ([authority?.session_id, authority?.turn_id].some((id) => typeof id !== 'string' || !id || id.length > 200 || /[\x00-\x20\x7f]/.test(id))) throw sourceUnavailable()
  }
  const current = () => expectedScope && !signal?.aborted && readActiveScope() === expectedScope && !!authHeaders().Authorization && !isMockConversation()
  if (!current()) throw new Error('Sign in to the current account and open this project again.')
  const path = `/api/projects/${projectId}/${profile.route}/source/requests${requestId ? `/${requestId}` : ''}${action && action !== 'request' ? `/${action}` : ''}`
  const headers = { ...authHeaders(), ...(body ? { 'Content-Type': 'application/json',
    'X-Authority-Session-Id': authority.session_id, 'X-Authority-Turn-Id': authority.turn_id } : {}) }
  const refusalExpected = sourceContext === 'native' && action === 'request' && body.source_operation === 'create'
    ? { schema: 'leaf.native-source-pre-generation-refusal.v1', project_id: projectId,
      source_request_id: body.source_request_id, source_profile: 'ios-swiftui-xcodegen-v1', action: 'create',
      authority_session_id: authority.session_id, authority_turn_id: authority.turn_id, stage: 'before_generation' } : null
  const response = await apiFetch(`${API_BASE}${path}`, { method: body ? 'POST' : 'GET', cache: 'no-store',
    redirect: 'error', signal, headers, ...(body ? { body: JSON.stringify(body) } : {}) }, path)
  if (!current()) throw sourceUnavailable()
  if (!response.ok) {
    const failureBody = await readSourceFailureBody(response)
    const refusal = refusalExpected && readVideoRefusal(failureBody, refusalExpected)
    if (!current()) throw sourceUnavailable()
    if (refusal) {
      const error = new Error(VIDEO_REFUSAL_MESSAGE)
      error.status = 503
      preGenerationRefusals.set(error, refusal)
      throw error
    }
    const initialization = action === 'request' && sourceInitializationError(failureBody, body.source_request_id)
    if (initialization) throw initialization
    const error = new Error(response.status === 409 ? 'Project source changed or its outcome is unknown. Refresh and review.'
      : response.status === 403 ? 'Project source access denied.' : 'Project source is unavailable. Refresh to review its current state.')
    error.status = response.status
    throw error
  }
  const raw = await response.text()
  if (new TextEncoder().encode(raw).length > 262144 || !current()) throw sourceUnavailable()
  let value
  try { value = JSON.parse(raw) } catch { throw sourceUnavailable() }
  if (!body && !requestId) {
    if (!Array.isArray(value) || value.length > 20 || new Set(value.map((row) => row?.source_request_id)).size !== value.length) throw sourceUnavailable()
    return value.map((row) => validateProjectSource(row, projectId, undefined, sourceContext))
  }
  return validateProjectSource(value, projectId, requestId || body.source_request_id, sourceContext)
}
export const listProjectSourceRequests = (projectId, options) => projectSourceRequest(projectId, null, null, null, options)
export const readProjectSourceRequest = (projectId, requestId, options) => projectSourceRequest(projectId, requestId, null, null, options)
export const stageProjectSource = (projectId, body, options) => projectSourceRequest(projectId, null, 'request', body, options)
export const confirmProjectSource = (projectId, requestId, body, options) => projectSourceRequest(projectId, requestId, 'confirm', body, options)
export const recoverProjectSource = (projectId, requestId, body, options) => projectSourceRequest(projectId, requestId, 'recover', body, options)
export const rejectProjectSource = (projectId, requestId, body, options) => projectSourceRequest(projectId, requestId, 'reject', body, options)

export async function exportProjectSourceBundle(projectId, candidate, { expectedScope, signal, sourceContext = 'browser' } = {}) {
  if (sourceProfile(sourceContext).route !== 'browser') throw sourceUnavailable()
  sourceId(projectId)
  // Freeze caller witnesses before the first await; they never select a newer version.
  const row = { ...validateProjectSource(candidate, projectId) }
  if (row.state !== 'published') throw sourceUnavailable()
  const current = () => expectedScope && !signal?.aborted && readActiveScope() === expectedScope
    && !!authHeaders().Authorization && !isMockConversation()
  const check = () => { if (!current()) throw sourceUnavailable() }
  check()
  const query = new URLSearchParams({ source_commit: row.source_commit, source_tree: row.source_tree,
    receipt_digest: row.receipt_digest, version: String(row.version) })
  const path = `/api/projects/${projectId}/browser/source/requests/${row.source_request_id}/export?${query}`
  let response
  try {
    response = await apiFetch(`${API_BASE}${path}`, { method: 'GET', cache: 'no-store', redirect: 'error',
      signal, headers: authHeaders() }, path)
  } catch { throw sourceUnavailable() }
  check()
  if (!response.ok) {
    throw new Error(response.status === 403 ? 'Project source access denied.'
      : response.status === 409 ? 'Project source changed. Refresh and review before downloading.'
        : 'Project source download is unavailable. Try again later.')
  }
  const cap = 64 * 1024 * 1024
  const headers = response.headers
  const filename = `project-source-${row.source_commit}.bundle`
  const declared = headers.get('Content-Length')
  const sha256 = headers.get('X-Leaf-Bundle-Sha256')
  if (headers.get('Content-Type') !== 'application/octet-stream'
    || headers.get('Content-Disposition') !== `attachment; filename="${filename}"`
    || !/^[1-9][0-9]{0,7}$/.test(declared || '') || Number(declared) > cap
    || !sourceHash(sha256, 64) || headers.get('X-Leaf-Source-Commit') !== row.source_commit
    || headers.get('X-Leaf-Source-Tree') !== row.source_tree
    || headers.get('X-Leaf-Source-Version') !== String(row.version)
    || headers.get('X-Leaf-Source-Receipt-Digest') !== row.receipt_digest
    || headers.get('Cache-Control') !== 'private, no-store'
    || headers.get('X-Content-Type-Options') !== 'nosniff'
    || !['identity', null].includes(headers.get('Content-Encoding'))) throw sourceUnavailable()
  let bytes
  if (response.body?.getReader) {
    // Use the intrinsic brand across realms without trusting a caller-supplied tag.
    const typedArrayBrand = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(Uint8Array.prototype), Symbol.toStringTag).get
    bytes = new Uint8Array(Number(declared))
    const reader = response.body.getReader()
    let total = 0, complete = false
    try {
      while (true) {
        check()
        const { done, value } = await reader.read()
        check()
        if (done) { complete = true; break }
        if (!ArrayBuffer.isView(value) || typedArrayBrand.call(value) !== 'Uint8Array'
          || total + value.byteLength > Math.min(cap, Number(declared))) throw sourceUnavailable()
        bytes.set(value, total)
        total += value.byteLength
      }
      if (total !== Number(declared)) throw sourceUnavailable()
    } finally {
      if (!complete) { try { await reader.cancel() } catch { /* Discard rejected bytes. */ } }
      reader.releaseLock()
    }
  } else {
    // Bounded inert responses in tests; real Fetch responses provide a stream.
    bytes = new Uint8Array(await response.arrayBuffer())
  }
  check()
  if (bytes.byteLength !== Number(declared) || bytes.byteLength > cap || !globalThis.crypto?.subtle) throw sourceUnavailable()
  const signature = new TextDecoder().decode(bytes.subarray(0, 16))
  if (!signature.startsWith('# v2 git bundle\n') && !signature.startsWith('# v3 git bundle\n')) throw sourceUnavailable()
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes)
  check()
  const actual = Array.from(new Uint8Array(digest), (value) => value.toString(16).padStart(2, '0')).join('')
  if (actual !== sha256) throw sourceUnavailable()
  return { blob: new Blob([bytes], { type: 'application/octet-stream' }), filename, sha256,
    sourceCommit: row.source_commit, sourceTree: row.source_tree, version: row.version,
    receiptDigest: row.receipt_digest, sourceRequestId: row.source_request_id, projectId }
}

// Intake and catalog loads carry the shell's current mode, including empty or
// fixture workspaces that skip intake. Conversation authoring reads that same
// choice instead of build defaults or URL parameters. Default to live.
let conversationMock = false
export function isMockConversation() { return conversationMock }

// Read the bearer token at CALL time (not module load) so a sign-in mid-session
// is picked up. Returns {} when absent -> merging it is a no-op off-auth.
export function authHeaders() {
  if (isHostAuthMode()) return {}
  if (serviceState().mode) return serviceHeaders(API_BASE)
  try {
    const tok = localStorage.getItem(AUTH_KEY)
    return tok ? { Authorization: `Bearer ${tok}` } : {}
  } catch { return {} }
}

// Guest authority is intentionally narrower than account authority. Reuse it
// only for the uploaded-drawing endpoints that the server guest allowlist
// exposes. It must never flow into run, solve, author, converse, or job calls.
function storedGuestSession() {
  if (serviceState().mode) return null
  try { return localStorage.getItem(GUEST_SESSION_KEY) }
  catch { return null }
}

function guestDrawingHeaders(drawingId) {
  if (!String(drawingId || '').startsWith('u-')) return {}
  const guestSession = storedGuestSession()
  return guestSession ? { 'X-Guest-Session': guestSession } : {}
}

function rememberUploadAuthority(receipt) {
  try {
    if (receipt?.tenant_kind === 'guest' && receipt.guest_session) {
      localStorage.setItem(GUEST_SESSION_KEY, receipt.guest_session)
    } else if (receipt?.tenant_kind === 'account') {
      localStorage.removeItem(GUEST_SESSION_KEY)
    }
  } catch { /* storage unavailable */ }
}

export function subscribeUnauthorized(listener) {
  unauthorizedListeners.add(listener)
  return () => unauthorizedListeners.delete(listener)
}

// A 401 proves the token is bad ONLY when the failing request actually carried
// the currently-stored token. `sentAuth` is the Authorization header value the
// request was sent with (undefined/absent = no bearer was sent). Guest-phase
// requests and stragglers sent with an older token must never wipe a token
// stored since: post-login, the pre-auth bootstrap 401s resolve in the window
// between handleRedirectCallback storing leaf.jwt and the reload committing,
// and the previous unconditional wipe here cleared the fresh token every time,
// stranding every signed-in user back in the guest workspace (found by the
// 2026-08-08 production synthetic walk).
// `fatal` (default true): a bounded opt-out for a caller whose 401 must never
// tear down the session, e.g. an advisory discovery call that is never
// load-bearing (PromptBox's tenant-scoped MCP list, BLOCKER 1 2026-09-04:
// a tenant without that call's entitlement could 401 a signed-in stage user
// off a background call the stage never made). `fatal: false` returns the
// response untouched: no localStorage wipe, no unauthorized listener firing.
// Every other call site is unchanged (the default stays true).
export function noteUnauthorized(response, source = 'api', sentAuth = undefined, { fatal = true, serviceAuthority } = {}) {
  if (response?.status !== 401) return response
  if (!fatal) return response
  if (isHostAuthMode()) {
    if (hostAuthState().signedIn) {
      hostReauth()
      notifyActiveScopeChanged()
      for (const listener of unauthorizedListeners) {
        try { listener(source) } catch { /* observer */ }
      }
    }
    return response
  }
  if (typeof sentAuth === 'string' && sentAuth.startsWith('LeafServiceSession ')) {
    if (!invalidateServiceResponse(response, sentAuth, serviceAuthority)) return response
    notifyActiveScopeChanged()
    for (const listener of unauthorizedListeners) {
      try { listener(source) } catch { /* observer */ }
    }
    return response
  }
  if (serviceState().mode) return response
  const sentToken = typeof sentAuth === 'string' && sentAuth.startsWith('Bearer ')
    ? sentAuth.slice('Bearer '.length)
    : null
  let stored = null
  try { stored = localStorage.getItem(AUTH_KEY) } catch { /* storage unavailable */ }
  if (!sentToken || !stored || sentToken !== stored) return response
  try { if (isInvestorToken(stored)) clearInvestorWorkspace(localStorage) } catch { /* storage unavailable */ }
  try { localStorage.removeItem(AUTH_KEY) } catch { /* storage unavailable */ }
  notifyActiveScopeChanged()
  for (const listener of unauthorizedListeners) {
    try { listener(source) } catch { /* observers cannot change transport behavior */ }
  }
  return response
}

async function apiFetch(input, init, source = 'api', timeoutMs = null) {
  // Every api.js call site passes plain-object headers, so the sent bearer is
  // readable directly; a Headers instance would read as undefined -> no wipe.
  const serviceAuthority = serviceRequestAuthority()
  const res = timeoutMs == null
    ? await fetch(input, init)
    : await fetchWithBudget(fetch, input, init || {}, timeoutMs)
  return noteUnauthorized(res, source, init?.headers?.Authorization, { serviceAuthority })
}

export class BindingGrantError extends Error {
  constructor(status, retryAfter = null) {
    const messages = {
      401: 'Sign in again to connect this drawing.',
      403: 'You need project owner or editor access to connect this drawing.',
      404: 'This drawing version is no longer available. Choose another version.',
      422: 'The drawing connection details are invalid. Check the names in Studio, then reconnect AutoCAD.',
      429: 'Too many connection requests. Please try again later.',
      503: 'Leaf Automation Studio cannot authorize this connection right now. Please try again.',
    }
    const seconds = retryAfter && /^\d+$/.test(retryAfter) ? Number(retryAfter)
      : retryAfter ? Math.ceil((Date.parse(retryAfter) - Date.now()) / 1000) : NaN
    super(status === 429 && Number.isFinite(seconds)
      ? `Too many connection requests. Try again in ${Math.max(1, seconds)} seconds.`
      : messages[status] || 'The drawing could not be connected. Please try again.')
    this.name = 'BindingGrantError'
    this.status = status
    this.code = `binding_grant_${status}`
    this.userMessage = this.message
  }
}

export async function requestBindingGrant(projectId, versionId, { pluginSessionId, documentFingerprint }, { signal } = {}) {
  const path = `/api/projects/${encodeURIComponent(projectId)}/drawing-versions/${encodeURIComponent(versionId)}/binding-grants`
  const response = await apiFetch(`${API_BASE}${path}`, {
    method: 'POST', cache: 'no-store', redirect: 'error', signal,
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ pluginSessionId, documentFingerprint }),
  }, path)
  if (!response.ok) throw new BindingGrantError(response.status, response.headers.get('Retry-After'))
  const { grant, expiresAt } = await response.json()
  if (typeof grant !== 'string' || !grant || typeof expiresAt !== 'string') throw new BindingGrantError(503)
  return { grant, expiresAt }
}

// A tiny artificial delay so mock runs show loading states like the real thing.
const nap = (ms) => new Promise((r) => setTimeout(r, ms))

const REQUEST_FAILURE_CAP = 8
const requestFailures = []
export function recentRequestFailures() { return requestFailures.slice() }
export function clearRequestFailures() { requestFailures.length = 0 }

async function http(path, opts, timeoutMs = null) {
  const headers = { ...(opts?.headers || {}), ...authHeaders() }
  const serviceAuthority = serviceRequestAuthority()
  const request = timeoutMs == null
    ? fetch(`${API_BASE}${path}`, { ...opts, headers })
    : fetchWithBudget(fetch, `${API_BASE}${path}`, { ...opts, headers }, timeoutMs)
  const res = noteUnauthorized(await request, path, headers.Authorization, { serviceAuthority })
  if (!res.ok) {
    const e = new Error(`${opts?.method || 'GET'} ${path} -> ${res.status}`)
    e.status = res.status // callers gate on 401/403 without string-matching
    try {
      e.body = await res.clone().json()
    } catch { /* non-JSON errors keep the stable status-only contract */ }
    // P2 auto-capture: the transport seam every user-visible API error
    // crosses. endpoint_class = the route shape, never ids or params.
    trackErrorShown({
      http_status: res.status,
      error_code: e.body?.error?.error_code,
      endpoint_class: path.split('?')[0].split('/').slice(0, 3).join('/'),
    })
    requestFailures.push(Object.freeze({
      at: new Date().toISOString(),
      method: opts?.method || 'GET',
      endpointClass: path.split('?')[0].split('/').slice(0, 3).join('/'),
      status: res.status,
      errorCode: e.body?.error?.error_code ?? null,
      errorId: typeof e.body?.error?.message === 'string'
        ? e.body.error.message.match(/error_id: ([0-9a-f]{16})(?![0-9A-Za-z])/)?.[1] ?? null
        : null,
    }))
    if (requestFailures.length > REQUEST_FAILURE_CAP) {
      requestFailures.splice(0, requestFailures.length - REQUEST_FAILURE_CAP)
    }
    throw e
  }
  return res.json()
}

const WORKSPACE_BOOTSTRAP_DETAILS = new Set([
  'verified subject has no active platform identity binding',
  'verified subject has no active platform tenant authority',
])

export function isWorkspaceBootstrapRequired(error) {
  return error?.status === 403 && (
    WORKSPACE_BOOTSTRAP_DETAILS.has(error?.body?.detail) ||
    WORKSPACE_BOOTSTRAP_DETAILS.has(error?.body?.error?.message)
  )
}

// --- Session / intake ---------------------------------------------------
export async function getUsageCost({ limit = 20, period = 'month', signal } = {}) {
  const query = new URLSearchParams({ limit, period })
  return http(`/api/usage/cost?${query}`, { cache: 'no-store', signal }, STARTUP_FETCH_TIMEOUT_MS)
}

export async function getSessionIdentity(mock) {
  conversationMock = mock === true
  if (mock) return { tenant: null, tier: null, org: null, workspace: null, costMeterEnabled: false, ticketsEnabled: false }
  // Identity proof must be fresh, independently of any selected drawing.
  const data = await http('/api/session/identity', { cache: 'no-store' }, STARTUP_FETCH_TIMEOUT_MS)
  setAccountWorkspace(data.workspace ?? null)
  return { costMeterEnabled: data.cost_meter_enabled === true, ticketsEnabled: data.tickets_enabled === true, tenant: data.tenant_id || null, tier: data.tier || null, org: data.org_id || null,
    workspace: data.workspace && typeof data.workspace === 'object' ? data.workspace : null }
}

export async function getTenantToolStatus() {
  try {
    if (isMockConversation()) return null
    const headers = authHeaders()
    const serviceAuthority = serviceRequestAuthority()
    const res = noteUnauthorized(
      await fetchWithBudget(fetch, `${API_BASE}/api/tool-envelopes/tenant/status`, { cache: 'no-store', headers }, STARTUP_FETCH_TIMEOUT_MS),
      '/api/tool-envelopes/tenant/status', headers.Authorization, { serviceAuthority },
    )
    if (!res.ok) return null
    const data = await res.json()
    if (!data || typeof data !== 'object' || Array.isArray(data)) return null
    return {
      workspaceId: typeof data.workspace_id === 'string' ? data.workspace_id : null,
      workspaceName: typeof data.workspace_name === 'string' ? data.workspace_name : null,
      lastPluginCheckAt: typeof data.last_plugin_check_at === 'string' ? data.last_plugin_check_at : null,
    }
  } catch { return null }
}

// Returns {intake, tenant}. `tenant` is the resolved tenant id echoed by
// /api/session when auth is live (deps.tenant_echo adds tenant_id/org_id);
// null in mock or when auth is off. The UI uses it for the honest tier chip
// (falls back to "demo" when absent).
export async function getSession(mock, dwg = 'rooftop_demo') {
  // Record the choice before awaiting intake, so a late mock response cannot
  // re-enable demo authority after the shell has switched to live.
  conversationMock = mock === true
  // P2: never the raw dwg value (it can be a caller-supplied name/path via
  // ?drawing=; the privacy contract bans drawing names and paths).
  const catalogSource = dwg === 'rooftop_demo' ? 'default' : 'custom'
  if (mock) {
    const res = await fetchWithBudget(fetch, '/sample.intake.json')
    if (!res.ok) throw new Error('failed to load sample.intake.json')
    const intake = await res.json()
    // P2 funnel top, mock branch included, emitted only AFTER the session
    // actually resolved (a failed intake must not inflate session counts).
    track('session.started', { mock: true, catalog_source: catalogSource })
    return { intake, tenant: null, tier: null, org: null }
  }
  // Always read current intake; account identity is proven separately.
  const data = await http(`/api/session?dwg=${encodeURIComponent(dwg)}`, { cache: 'no-store' }, STARTUP_FETCH_TIMEOUT_MS)
  // P2 funnel top: how many people open the product, and as who.
  track('session.started', {
    mock: false,
    tier: data.tier || undefined,
    catalog_source: catalogSource,
  })
  // tier/org_id are echoed by deps.tenant_echo only when auth is live; null off-auth.
  return {
    intake: data.intake,
    tenant: data.tenant_id || null,
    tier: data.tier || null,
    org: data.org_id || null,
  }
}

// --- NL prompt routing (CONTRACT-ADDENDUM §12) --------------------------
// POST /api/nl-prompt {text} -> {lane, tool, params, confidence, rationale}.
// MOCK: pure client-side stub (matchPrompt) — zero network. LIVE: hits the
// server router; if the sibling lane has not deployed it yet (404/unreachable),
// falls back to the SAME client stub and flags `stub:true` so the UI can say it
// routed locally. Always resolves to a normalized route object with
// `alternatives` defaulted to [].
export async function nlPrompt(mock, text, tools = [], { allowSecretOnce = false } = {}) {
  // GUARDED TRANSPORT. Above the mock branch on purpose: the client-side stub
  // reaches no model, but a bar that accepts a pasted key in the demo and
  // refuses it in production teaches the wrong thing, and the demo is where
  // most people first paste something. `credentialMountAvailable: !mock` is
  // the same answer the Claude accounts panel gives itself (it renders null
  // under mock), so the closing sentence never points at a control that is
  // not on screen.
  const guard = guardedText(text, { allowSecretOnce, credentialMountAvailable: !mock })
  if (!guard.ok) throw new SecretRefusedError(guard.refusal)
  if (mock) return { ...matchPrompt(text, tools), stub: true, stubKind: 'demo' }
  try {
    const res = await apiFetch(`${API_BASE}/api/nl-prompt`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...authHeaders() },
      body: JSON.stringify({ text }),
    }, '/api/nl-prompt')
    if (!res.ok) {
      const error = new Error(`POST /api/nl-prompt -> ${res.status}`)
      error.status = res.status
      throw error
    }
    const body = await res.json()
    const route = { alternatives: [], ...body, stub: false }
    // P2: router quality and lane mix (folds the raw dispatch-tier signal).
    track('prompt.routed', {
      lane: route.lane, tool: route.tool, stub: false,
      confidence_bucket: route.confidence >= 0.8 ? 'high'
        : route.confidence >= 0.5 ? 'mid' : 'low',
      alternatives_n: route.alternatives.length,
    })
    return route
  } catch (e) {
    if (e?.status === 401) throw e
    // Local matches remain catalog suggestions while the live router is down.
    const local = matchPrompt(text, tools)
    const route = {
      ...local, tool: local.confidence >= MIN_RUN_MATCH_CONF ? local.tool : null,
      stub: true, stubKind: 'outage', stubReason: humanizeError(e),
    }
    track('prompt.routed', {
      lane: route.lane, tool: route.tool, stub: true,
      alternatives_n: (route.alternatives || []).length,
    })
    return route
  }
}

// --- Health (GET /api/health) -------------------------------------------
// {ok, aps_live, data_file_present, engine_registry_present, da_client_present,
//  n_tools, n_authored, ...}. Feeds the footer's real diagnostic chips (live
// only). Returns null on any error so the footer falls back to calm static text
// instead of surfacing a red failure.
export async function getHealth() {
  try {
    return await http('/api/health')
  } catch {
    return null
  }
}

// --- Tools --------------------------------------------------------------
export async function getTools(mock) {
  conversationMock = mock === true
  if (mock) {
    await nap(150)
    return listMockCatalogTools()
  }
  const data = await http('/api/tools', undefined, STARTUP_FETCH_TIMEOUT_MS)
  return data.tools
}

// --- Capability families (CONTRACT-ADDENDUM §9) -------------------------
// GET /api/capabilities -> { families: [{family_id, label, description,
//   capabilities:[{name, version, description, params_schema, capabilities,
//   provenance}]}] }. Returns a normalized shape the left-rail catalog renders
// grouped:  { families:[{..., capabilities:[toolShaped]}], source }.
//   source: 'endpoint'      — real /api/capabilities (server-side filtered)
//           'flat-fallback' — endpoint errored; grouped the flat /api/tools into
//                             one "Tools" family so the rail stays populated
//           'mock'          — grouped the local registry client-side (no /api)
// Capability entries carry `params_schema`; ToolsPanel consumes `params` + `kind`,
// so we normalize each into the tool shape it already renders.
const normalizeCap = (c) => ({
  ...c,
  params: c.params_schema || c.params || { type: 'object', properties: {} },
  kind: c.kind || 'script',
})

const normalizeFamilies = (families) =>
  (families || []).map((f) => ({
    family_id: f.family_id,
    label: f.label || f.family_id,
    description: f.description || '',
    capabilities: (f.capabilities || []).map(normalizeCap),
  }))

export function createProjectSolarClient(options = {}) {
  return createSolarProjectClient({
    apiBase: API_BASE,
    fetchImpl: async (...args) => {
      const authority = serviceRequestAuthority()
      return rememberServiceResponse(await globalThis.fetch(...args), authority)
    },
    authHeaders,
    onUnauthorized: (response, sentAuth) => noteUnauthorized(response, 'project-solar', sentAuth),
    ...options,
  })
}

// Browser editor material stays on the canonical project's immutable version rail.
// Capability values are transport inputs only, never retained in a public snapshot.
export function createProjectDrawingEditorTransport({ fetchImpl = apiFetch } = {}) {
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
  const digest = /^[0-9a-f]{64}$/
  const maximum = 16 * 1024 * 1024
  // G15: a cad-sync refusal (STORE_*) names what happened on the AutoCAD side.
  const failure = (status, reason = 'project_editor_unavailable') => Object.assign(
    new Error(storeRefusalSentence(reason) ?? 'The project drawing operation could not be completed.'), { status, reason })
  const pathFor = (scope) => {
    if (!scope || !['organization_id', 'project_id', 'drawing_id'].every((key) => uuid.test(scope[key]))) {
      throw failure(null, 'project_editor_scope_invalid')
    }
    return `/api/projects/${scope.project_id}/drawings/${scope.drawing_id}`
  }
  const headersFor = (scope) => ({ ...authHeaders(), 'X-Org-Id': scope.organization_id,
    'X-Project-Id': scope.project_id, 'X-Tenant-Id': scope.organization_id })
  async function bounded(response, limit) {
    if (Number(response.headers.get('content-length')) > limit) throw failure(response.status, 'project_editor_response_invalid')
    if (!response.body?.getReader) {
      const bytes = new Uint8Array(await response.arrayBuffer())
      if (bytes.byteLength > limit) throw failure(response.status, 'project_editor_response_invalid')
      return bytes
    }
    const reader = response.body.getReader()
    const chunks = []
    let size = 0
    try {
      while (true) {
        const { value, done } = await reader.read()
        if (done) break
        size += value.byteLength
        if (size > limit) { await reader.cancel(); throw failure(response.status, 'project_editor_response_invalid') }
        chunks.push(value)
      }
    } finally { reader.releaseLock() }
    const bytes = new Uint8Array(size)
    let offset = 0
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength }
    return bytes
  }
  async function request(scope, path, options, bytes = false) {
    let response
    try {
      response = await fetchImpl(`${API_BASE}${path}`, { cache: 'no-store', redirect: 'error', ...options,
        signal: options.signal || globalThis.AbortSignal?.timeout?.(30000),
        headers: { ...headersFor(scope), ...options.headers } }, path)
    } catch (error) {
      const refused = failure(null)
      refused.outcomeUnknown = options.method === 'POST'
      throw refused
    }
    if (!response.ok) {
      let reason
      try { reason = JSON.parse(new TextDecoder().decode(await bounded(response, 1024 * 1024)))?.error?.reason_code } catch { /* sanitized refusal */ }
      const refused = failure(response.status, typeof reason === 'string' && /^[A-Za-z0-9_]+$/.test(reason) ? reason : undefined)
      refused.outcomeUnknown = options.method === 'POST' && response.status >= 500
      throw refused
    }
    if (bytes) {
      const source = response.headers.get('X-Leaf-Source-Sha256')
      if (!digest.test(source || '') || response.headers.get('content-type')?.split(';', 1)[0].trim() !== 'application/dxf') {
        throw failure(response.status, 'project_editor_response_invalid')
      }
      return { bytes: await bounded(response, maximum), source_sha256: source }
    }
    try { return JSON.parse(new TextDecoder().decode(await bounded(response, 1024 * 1024))) }
    catch { const refused = failure(response.status, 'project_editor_response_invalid'); refused.outcomeUnknown = options.method === 'POST'; throw refused }
  }
  const versionPath = (scope) => {
    const path = pathFor(scope)
    if (!uuid.test(scope.input_version_id)) throw failure(null, 'project_editor_scope_invalid')
    return `${path}/versions/${scope.input_version_id}`
  }
  const writeHeaders = ({ requestId, capability }) => {
    if (!uuid.test(requestId) || typeof capability !== 'string' || !/^lco1\.[0-9a-f]{64}$/.test(capability)) {
      throw failure(null, 'project_editor_checkout_required')
    }
    return { 'Idempotency-Key': requestId, 'X-Checkout-Capability': capability }
  }
  return {
    read: (scope, { signal } = {}) => request(scope, `${versionPath(scope)}/dxf`, { method: 'GET', signal }, true),
    save: (scope, bytes, options) => {
      if (!(bytes instanceof Uint8Array) || bytes.byteLength === 0 || bytes.byteLength > maximum) throw failure(null, 'project_editor_source_invalid')
      // G15: a save carrying the engine's plan also commits to the drawing store AutoCAD
      // pulls from (the server takes that lock itself); the browser sets the multipart type.
      if (hasSyncablePlan(options.plan) && digest.test(options.sourceDigest || '')) {
        return request(scope, `${versionPath(scope)}${CAD_SYNC_SUFFIX}`, { method: 'POST', signal: options.signal,
          body: cadSyncForm(bytes, options.sourceDigest, options.plan), headers: writeHeaders(options) })
      }
      return request(scope, `${versionPath(scope)}/editor`, { method: 'POST', body: bytes, signal: options.signal,
        headers: { 'Content-Type': 'application/dxf', ...writeHeaders(options) } })
    },
    restore: (scope, versionId, options) => {
      if (!uuid.test(versionId)) throw failure(null, 'project_editor_scope_invalid')
      return request(scope, `${versionPath(scope)}/editor/restore`, { method: 'POST', body: JSON.stringify({ version_id: versionId }), signal: options.signal,
        headers: { 'Content-Type': 'application/json', ...writeHeaders(options) } })
    },
    acquireCheckout: async (scope) => {
      const body = await request(scope, `${pathFor(scope)}/checkout`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ holder: 'Project drawing editor' }) })
      if (body.project_id !== scope.project_id || body.drawing_id !== scope.drawing_id || body.organization_id !== scope.organization_id
        || body.acquired !== true || !/^lco1\.[0-9a-f]{64}$/.test(body.checkout_capability || '')) throw failure(null, 'project_editor_response_invalid')
      return { capability: body.checkout_capability }
    },
    releaseCheckout: (scope, capability) => request(scope, `${pathFor(scope)}/checkout`, { method: 'DELETE',
      headers: { 'X-Checkout-Capability': capability } }),
  }
}

export async function getCapabilities(mock, context, options = {}) {
  if (context?.catalogDiscovery) {
    const { projectId, orgId } = context.catalogDiscovery
    if (mock || typeof projectId !== 'string' || !projectId.trim() ||
        typeof orgId !== 'string' || !orgId.trim()) throw new Error('Project tools are unavailable.')
    const data = await http(`/api/capabilities?project_id=${encodeURIComponent(projectId)}`, {
      headers: { 'X-Org-Id': orgId, 'X-Project-Id': projectId }, signal: options.signal,
    }, STARTUP_FETCH_TIMEOUT_MS)
    return { families: normalizeFamilies(data.families || []), source: 'endpoint',
      workspace_integrations_enabled: data.workspace_integrations_enabled === true }
  }
  if (context && Object.hasOwn(context, 'solarBinding') && context.solarBinding !== undefined) {
    const client = options.projectClient
    const snapshot = client?.getSnapshot?.()
    const stale = { ok: false, status: null, reason: 'SIP_R7_SCOPE_STALE', envelope: null }
    const unavailable = (outcome) => {
      const error = new Error('Project tools are unavailable.')
      error.status = outcome.status
      error.body = outcome.envelope
      error.reason = outcome.reason
      return error
    }
    if (typeof client?.catalog !== 'function' || typeof context.authorityKey !== 'string' ||
        !sameSolarDrawingBinding(context.solarBinding, snapshot?.binding) ||
        context.authorityKey !== snapshot?.authorityKey) {
      throw unavailable({ ok: false, status: null, reason: 'SIP_R7_BINDING_INVALID', envelope: null })
    }
    const stillCurrent = client.captureCatalogScope()
    const outcome = await client.catalog({ intents: context.projectIntents || [], signal: options.signal })
    if (!stillCurrent()) throw unavailable(stale)
    if (!outcome.ok) throw unavailable(outcome)
    const result = { ...outcome.data, families: (outcome.data.families || []).map((family) =>
      ({ ...family, ...normalizeFamilies([family])[0] })), source: 'endpoint' }
    // Normalization reads the caller's data, so the scope is checked again once it is done.
    if (!stillCurrent()) throw unavailable(stale)
    return result
  }
  if (mock) {
    await nap(150)
    const tools = listMockCatalogTools()
    return { families: normalizeFamilies(groupToolsByFamily(tools)), source: 'mock' }
  }
  try {
    const hasDrawing = typeof context?.drawing_id === 'string' && context.drawing_id.length > 0
    const path = hasDrawing
      ? `/api/capabilities?drawing_id=${encodeURIComponent(context.drawing_id)}&drawing_version=${encodeURIComponent(context.drawing_version ?? 'head')}`
      : '/api/capabilities'
    const timeout = hasDrawing ? DRAWING_CAPABILITIES_TIMEOUT_MS : STARTUP_FETCH_TIMEOUT_MS
    const data = await http(path, undefined, timeout)
    return { families: normalizeFamilies(data.families || []), source: 'endpoint',
      workspace_integrations_enabled: data.workspace_integrations_enabled === true }
  } catch (error) {
    if (error?.status !== 404) throw error
    // Endpoint unavailable — fall back calmly to the flat catalog as one family.
    const tools = await getTools(false)
    return {
      families: [{
        family_id: 'all',
        label: 'Tools',
        description: 'The classic flat catalog (families endpoint unavailable).',
        capabilities: tools.map(normalizeCap),
      }],
      source: 'flat-fallback',
    }
  }
}

// --- Surface-config overlay (standardization slice 7b) -------------------
// GET /api/surface-config -> {surfaces: <tenant overlay>, source?: {sha256,
// authored_at}}. Mock mode makes NO network call (matches getCapabilities):
// the demo tenant never authors an overlay file, so there is nothing to read.
export async function getSurfaceConfig(mock, { fresh = false } = {}) {
  if (mock) return { surfaces: {} }
  const data = await http(fresh ? '/api/surface-config?fresh=true' : '/api/surface-config', { cache: 'no-store', headers: { 'X-Tenant-Id': TENANT } })
  const surfaces = data?.surfaces
  return {
    surfaces,
    source: (data?.source && typeof data.source === 'object') ? data.source : null,
  }
}

export async function submitSurfaceConfig(overlay) {
  return http('/api/surface-config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body: JSON.stringify({ overlay }),
  })
}

// --- Projects / Orgs workspace (platform/api.py; UI wave 2) --------------
// The canonical org-scoped Project/Job entity. Every project/job read is scoped
// by an `X-Org-Id` header; the org id is minted by POST /api/orgs and persisted
// in localStorage under `leaf.org_id`. LIVE only — mock mode never calls these
// (the header chip stays a static label with zero /api calls).
const ORG_KEY = 'leaf.org_id'

export function getStoredOrgId() {
  const service = serviceState()
  if (service.mode) return service.identity?.org_id || null
  if (isHostAuthMode() && hostAuthState().account?.orgId) return hostAuthState().account.orgId
  try { return authorityStorage()?.getItem(ORG_KEY) || null } catch { return null }
}
export function setStoredOrgId(id) {
  try { if (id) authorityStorage()?.setItem(ORG_KEY, id); else authorityStorage()?.removeItem(ORG_KEY) } catch { /* noop */ }
  notifyActiveScopeChanged()
}
// X-Org-Id header for the stored org (or {} when none — a no-op off-workspace).
function orgHeaders(orgId) {
  const id = serviceState().mode ? getStoredOrgId() : orgId || getStoredOrgId()
  return id ? { 'X-Org-Id': id } : {}
}

// POST /api/orgs {name, tier?} -> {org:{org_id,name,tier,status,created_at}}.
// Sibling contract (backend lane lands it concurrently); throws if not live yet
// so the caller can surface a calm "couldn't create workspace" note.
export async function createOrg(name, tier) {
  const body = tier ? { name, tier } : { name }
  const data = await http('/api/orgs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  return data.org
}

// GET /api/orgs/{org_id} -> {org}. X-Org-Id scoped. Used to confirm a stored org
// still resolves; returns null on any error (stale/unknown id) so the UI can
// re-offer the create affordance instead of wedging.
export async function getOrg(orgId) {
  try {
    const data = await http(`/api/orgs/${encodeURIComponent(orgId)}`, { headers: { ...orgHeaders(orgId) } })
    return data.org || null
  } catch {
    return null
  }
}

// GET /api/projects -> {projects:[{project_id,name,status,created_at,...}]}. X-Org-Id scoped.
export async function listProjects(orgId, { signal } = {}) {
  const data = await http('/api/projects', { headers: { ...orgHeaders(orgId) }, signal }, DEFAULT_FETCH_TIMEOUT_MS)
  return data.projects || []
}

// POST /api/projects {name} -> {project, created}. X-Org-Id scoped.
// Retries remain idempotent unless the caller explicitly requires a new project.
export async function createProject(name, orgId, { requireCreated = false } = {}) {
  const data = await http('/api/projects', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...orgHeaders(orgId) },
    body: JSON.stringify({ name }),
  })
  if (requireCreated && data.created === false) {
    throw Object.assign(new Error('A project with this name already exists. Choose a different name, or open the existing project from the project list.'), {
      code: 'project_name_collision',
    })
  }
  return data.project
}

// GET /api/projects/{id} -> {project, drawing_versions[], jobs[], built_tools[]}.
// The workspace hydration payload the summary card renders. X-Org-Id scoped.
export async function importUploadedDrawingVersion(projectId, { drawingId, version, name }, { idempotencyKey }) {
  const path = `/api/projects/${encodeURIComponent(projectId)}/drawing-versions/import`
  const controller = new AbortController()
  let timer
  const request = async () => {
    const headers = { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...orgHeaders(), ...authHeaders(), 'Idempotency-Key': idempotencyKey }
    const res = await apiFetch(`${API_BASE}${path}`, {
      method: 'POST', headers, signal: controller.signal,
      body: JSON.stringify({ source: { kind: 'account_upload', drawing_id: drawingId, version }, name }),
    }, path)
    const invalid = () => Object.assign(new Error('invalid_response'), { status: res.status, code: 'invalid_response' })
    const successful = res.status >= 200 && res.status < 300
    let text = ''
    let body
    try {
      if (Number(res.headers.get('content-length')) > 1024 * 1024) throw invalid()
      if (res.body?.getReader) {
        const reader = res.body.getReader()
        const decoder = new TextDecoder()
        let bytes = 0
        try {
          while (true) {
            const chunk = await reader.read()
            if (chunk.done) break
            bytes += chunk.value.byteLength
            if (bytes > 1024 * 1024) { void reader.cancel(); throw invalid() }
            text += decoder.decode(chunk.value, { stream: true })
          }
          text += decoder.decode()
        } finally { reader.releaseLock() }
      } else {
        text = await res.text()
        if (new TextEncoder().encode(text).byteLength > 1024 * 1024) throw invalid()
      }
    } catch {
      if (successful) throw invalid()
      throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status })
    }
    try { body = JSON.parse(text) } catch { if (successful) throw invalid() }
    if (!successful) {
      throw Object.assign(new Error(typeof body?.detail === 'string' ? body.detail : `HTTP ${res.status}`), { status: res.status })
    }
    if (!body?.drawing_version || typeof body.replayed !== 'boolean') throw invalid()
    return { drawingVersion: body.drawing_version, replayed: body.replayed }
  }
  try {
    return await Promise.race([
      request(),
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          controller.abort()
          reject(new Error('The service did not respond within 30000 ms.'))
        }, 30000)
      }),
    ])
  } finally { clearTimeout(timer) }
}

export async function openProject(projectId, orgId, { signal } = {}) {
  return http(`/api/projects/${encodeURIComponent(projectId)}`, { headers: { ...orgHeaders(orgId) }, signal }, DEFAULT_FETCH_TIMEOUT_MS)
}

// --- Operator tenant controls (?ops=1 only) -------------------------------
// The browser presents only its normal bearer. The server resolves that subject
// through the server-owned operator_principals grant. No shared ops credential
// is stored in or sent by the browser.
const OPERATOR_DENIED = new Set([401, 403, 404])

function throwOperatorDenied(response) {
  if (!OPERATOR_DENIED.has(response.status)) return
  const error = new Error('operator grant required')
  error.status = response.status
  throw error
}

// The whole usage body, not just the rows: it also carries the `platform`
// block the drawer's scoreboard reads. Callers get the raw wire object and
// hand it to normalizeOpsUsage, so the absent-vs-zero decision lives in one
// place instead of being re-made at each call site.
export async function getOpsUsage() {
  const path = '/api/operator/tenants'
  const res = await apiFetch(`${API_BASE}${path}`, { headers: authHeaders() }, path)
  throwOperatorDenied(res)
  if (!res.ok) throw new Error(`GET ${path} -> ${res.status}`)
  return res.json()
}

export async function setTenantDisabled(tenantId, disabled) {
  const action = disabled ? 'disable' : 'enable'
  const path = `/api/operator/tenants/${encodeURIComponent(tenantId)}/${action}`
  const res = await apiFetch(
    `${API_BASE}${path}`,
    { method: 'POST', headers: authHeaders() },
    path,
  )
  throwOperatorDenied(res)
  if (!res.ok) throw new Error(`POST ${path} -> ${res.status}`)
  return res.json()
}

// --- Current-account administration ------------------------------------
// These calls rely only on the signed-in user's bearer token. Internal ops
// and customization approval secrets must never enter the browser request.
export async function getAccountControls() {
  const res = await apiFetch(
    `${API_BASE}/api/admin/account-controls`,
    { headers: authHeaders() },
    '/api/admin/account-controls',
  )
  if (!res.ok) {
    const e = new Error(`GET /api/admin/account-controls -> ${res.status}`)
    e.status = res.status
    throw e
  }
  return res.json()
}

export async function updateAccountControls(toolPublicationApprovalRequired, expectedRevision) {
  const res = await apiFetch(
    `${API_BASE}/api/admin/account-controls`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({
        tool_publication_approval_required: Boolean(toolPublicationApprovalRequired),
        expected_revision: expectedRevision,
      }),
    },
    '/api/admin/account-controls',
  )
  if (!res.ok) {
    const e = new Error(`PUT /api/admin/account-controls -> ${res.status}`)
    e.status = res.status
    throw e
  }
  return res.json()
}

// --- Platform self-edit (R7 admin lane) ----------------------------------
// Admin-tier only, enforced server-side (verified admin claim + subject
// allowlist + internal-tenant rollout flag); these calls carry only the
// signed-in user's bearer like every other /api call. The co-sign
// approve/deny routes authenticate with an independent secret and therefore
// deliberately have NO client here.
export async function proposePlatformChange(title, edits) {
  return http('/api/platform/customize', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title, edits }),
  })
}

export async function getPlatformChange(changeId) {
  return http(`/api/platform/customize/${encodeURIComponent(changeId)}`)
}

export async function mergePlatformChange(changeId, commitSha) {
  return http(`/api/platform/customize/${encodeURIComponent(changeId)}/merge`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ commit_sha: commitSha }),
  })
}

export async function landPlatformChange(changeId, commitSha) {
  return http(`/api/platform/customize/${encodeURIComponent(changeId)}/land`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ commit_sha: commitSha }),
  })
}

// --- Per-tenant spend / quota meter (thin ledger-backed read) -----------
// GET /api/usage -> {tenant_id, today:{runs, usd_est}, total:{runs, usd_est},
//   cap:{usd_cap, remaining, enabled}, updated_at} (§10-enveloped). LIVE only —
// mock hides the spend chip (no fabricated numbers). Returns null when the
// sibling endpoint isn't deployed yet (404/unreachable) so the chip stays hidden.
export async function getUsage() {
  try {
    return await http('/api/usage', { headers: { 'X-Tenant-Id': TENANT } })
  } catch {
    return null
  }
}

// Monthly transparency, with the same tenant/auth and unavailable semantics as usage.
export async function getCost(period, { signal } = {}) {
  try {
    return await http(`/api/cost?period=${encodeURIComponent(period)}`, { headers: { 'X-Tenant-Id': TENANT }, signal })
  } catch {
    return null
  }
}

// --- Entitlements (REAL plan gates) --------------------------------------
// GET /api/entitlements -> {tier, entitlements:{run_read, run_write, build},
// source:"policy"} (§10-enveloped: those fields sit at top level alongside
// error/degraded_mode). This drives the UI's REAL gates — write-tool Run and the
// Build lane's Generate — and the entitlement panel. It is ENFORCED server-side
// (POST /api/run write tools + POST /api/author return 403 entitlement_required
// on a disallowed tier), so the UI states the real plan, never a fake claim.
// LIVE only. Returns null in the caller's mock path, and null here when the
// sibling endpoint isn't deployed yet (404/unreachable) — the UI treats null as
// the honest off-auth demo state (full access, all capabilities permitted).
export async function getEntitlements() {
  try {
    return await http('/api/entitlements', { headers: { 'X-Tenant-Id': TENANT } })
  } catch {
    return null
  }
}

export async function fetchInlineAuthoringFlags() {
  const disabled = { plan_mode: false, inline_review: false, self_approval: false }
  try {
    const flags = await http('/api/author/inline-authoring', { headers: { 'X-Tenant-Id': TENANT } })
    if (!Object.keys(disabled).every(key => typeof flags?.[key] === 'boolean')) return disabled
    const { plan_mode, inline_review, self_approval } = flags
    return { plan_mode, inline_review, self_approval }
  } catch {
    return disabled
  }
}

// --- Claude account grant (CONCERN 2 — the user's Claude login) ----------
// This is the SIBLING of the platform JWT (Concern 1), and NEVER the same thing
// (AUTH.md §0). It answers "whose Anthropic credit runs the authoring agent?" —
// an Anthropic API key billed at API rates, stored per tenant server-side.
// Existing oauth links from `claude setup-token` remain supported.
// The credential is WRITE-ONLY from the UI: we POST it once and never
// read it back (GET never returns it), never log it, never echo it.
//   GET    /api/tenant/claude-grant -> {linked: bool, linked_at: str|null}
//   POST   /api/tenant/claude-grant {token} -> {linked: true, linked_at}
//   DELETE /api/tenant/claude-grant -> {linked: false}
// All tenant-scoped (X-Tenant-Id / auth). LIVE only — mock hides the panel.
// Administrative status failures are not evidence of an unlinked account.
export async function getClaudeGrant() {
  return http('/api/tenant/claude-grant', { headers: { 'X-Tenant-Id': TENANT } })
}

// Workspace model switch: which model answers this workspace's turns.
//   GET /api/tenant/model-route -> {choice, options:[{id,label,available,health?}]}
//   PUT /api/tenant/model-route {choice: "claude"|"local_mini"|"openai"} -> same; 409 when
//   the local model is not available on this deployment.
export async function manageStudioLibrary(command, raw, expected) {
  // Preserve the original JSON for duplicate-key checks. Accept only one
  // complete object so an upload cannot supply fields in the outer envelope.
  const body = JSON.stringify({ command, expected })
  let payload = body
  if (command === 'review' || command === 'publish') {
    try {
      const parsed = JSON.parse(raw)
      if (!parsed || Array.isArray(parsed) || typeof parsed !== 'object') throw new Error()
    } catch { throw Object.assign(new Error('Invalid library pack'), { status: 400 }) }
    payload = body.slice(0, -1) + ',"draft":' + raw + '}'
  }
  return http('/api/tenant/studio-library', {
    method: 'POST', headers: { 'X-Tenant-Id': TENANT, 'Content-Type': 'application/json' }, body: payload,
  }, 25000)
}

export async function getModelRoute() {
  return http('/api/tenant/model-route', { headers: { 'X-Tenant-Id': TENANT } })
}

export async function setModelRoute(choice) {
  return http('/api/tenant/model-route', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body: JSON.stringify(typeof choice === 'string' ? { choice } : choice),
  })
}

// Gateway model route (owner only). The server returns normalized eligible models only.
//   GET /api/tenant/model-route/models?preset=openrouter -> {models: GatewayModel[]}
//   PUT /api/tenant/model-route {choice: "gateway", preset, model, effort} -> route; the server
//   validates the full selection before replacing the previous route (400/403/409/429/503).
export async function getGatewayModels(preset = 'openrouter') {
  if (preset !== 'openrouter') throw new Error('Unsupported model gateway.')
  return http(`/api/tenant/model-route/models?preset=${encodeURIComponent(preset)}`, { headers: { 'X-Tenant-Id': TENANT } })
}

export async function getByokSettings() {
  return http('/api/studio/byok/settings')
}

export async function saveByokSettings(changes) {
  return http('/api/studio/byok/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(changes),
  })
}

// LocalLink devices (owner-bound; the server lists only the caller's own).
//   GET  /api/link/devices -> {devices:[{device_id,label,platform,link_version,modules,online,
//        last_seen,revoked,endpoints,tool_call_probe}]}
//   POST /api/link/devices/{id}/detect -> {detect_requested:true}; the result arrives on the
//        device's next heartbeat, so callers poll listLinkDevices.
//   PUT  /api/tenant/model-route {provider:"local_device",device_id,model,label,offline_policy}
//        Errors carry the server `code` in error.body.code.
export async function listLinkDevices() {
  return http('/api/link/devices', { headers: { 'X-Tenant-Id': TENANT }, cache: 'no-store' })
}

export async function requestLinkDetect(deviceId) {
  return http(`/api/link/devices/${encodeURIComponent(deviceId)}/detect`, {
    method: 'POST',
    headers: { 'X-Tenant-Id': TENANT },
  })
}

export async function setLocalDeviceRoute({ deviceId, model, label, offlinePolicy }) {
  return http('/api/tenant/model-route', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body: JSON.stringify({
      choice: 'local_device',
      device_id: deviceId,
      model,
      label,
      offline_policy: offlinePolicy,
    }),
  })
}

// POST the token ONCE. Callers must clear their field immediately after; this
// layer keeps no reference to it beyond the request body and logs nothing.
// `kind` ("api_key" = an Anthropic API key billed at API rates) is sent explicitly
// for new links. Existing "oauth" links from `claude setup-token` remain supported.
// It is OPTIONAL in the contract (the server auto-detects
// from the token shape when omitted); we send it so the linked kind is honest
// even if detection is ambiguous. The token itself is never stored/echoed/logged.
export async function linkClaudeGrant(token, kind, label, plan) {
  const body = { token }
  if (kind) body.kind = kind
  if (label) body.label = label
  if (plan) body.plan = plan
  return http('/api/tenant/claude-grant', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body: JSON.stringify(body),
  })
}

export async function activateClaudeGrant(accountId) {
  return http('/api/tenant/claude-grant', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body: JSON.stringify({ account_id: accountId }),
  })
}

export async function unlinkClaudeGrant(accountId) {
  const query = accountId ? `?account_id=${encodeURIComponent(accountId)}` : ''
  return http(`/api/tenant/claude-grant${query}`, {
    method: 'DELETE',
    headers: { 'X-Tenant-Id': TENANT },
  })
}

// --- Tenant MCP server registry (standardization slice 8c) --------------
// Wraps server/routers/tenant_mcp.py (slice 8b), mounted at
// /api/tenant/mcp-servers. Every response is that router's own safe
// projection: {id, label, host, state, linked_at} on list/register,
// {authorize_url} on connect, {id, state} on health, {deleted} on unlink.
// This layer maps those fields ONLY — it never invents a field the router
// does not return, and never carries a raw fetch object past this file.
//   GET    /api/tenant/mcp-servers               list (safe projection)
//   POST   /api/tenant/mcp-servers {url,label}    register
//   POST   /api/tenant/mcp-servers/{id}/connect   start the OAuth flow
//   GET    /api/tenant/mcp-servers/{id}/health    bounded ping
//   DELETE /api/tenant/mcp-servers/{id}           unlink
// List failures must remain distinguishable from a successful empty list.
export async function listTenantMcpServers({ signal } = {}) {
  const body = await http('/api/tenant/mcp-servers', { headers: { 'X-Tenant-Id': TENANT }, signal }, DEFAULT_FETCH_TIMEOUT_MS)
  if (!Array.isArray(body?.servers)) throw new Error('Linked services could not be loaded. Try again.')
  return body.servers
}

export async function registerTenantMcpServer(url, label) {
  return http('/api/tenant/mcp-servers', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body: JSON.stringify({ url, label }),
  })
}

export async function connectTenantMcpServer(id) {
  return http(`/api/tenant/mcp-servers/${encodeURIComponent(id)}/connect`, {
    method: 'POST',
    headers: { 'X-Tenant-Id': TENANT },
  })
}

export async function healthTenantMcpServer(id) {
  return http(`/api/tenant/mcp-servers/${encodeURIComponent(id)}/health`, {
    headers: { 'X-Tenant-Id': TENANT },
  })
}

export async function unlinkTenantMcpServer(id) {
  return http(`/api/tenant/mcp-servers/${encodeURIComponent(id)}`, {
    method: 'DELETE',
    headers: { 'X-Tenant-Id': TENANT },
  })
}

// Keep sensitive payloads and error bodies out of http diagnostics.
const integrationsPath = '/api/integrations'
const uuidPattern = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i
const canonicalName = /^[a-z0-9]+(?:-[a-z0-9]+)*$/
const safeId = /^[a-zA-Z0-9_:-]{1,256}$/
const hexDigest = /^[a-f0-9]{64}$/i
const textWithin = (s, max) => typeof s === 'string' && s.length <= max && !!s.trim()

function requireIntegration(value) {
  if (!value) throw new Error('Invalid integration request or response.')
}

function integrationRow(row) {
  const { id, slug, label, kind, auth_type, host, last4, state, require_approval_for_reads,
    tool_count, tools, last_used_at, created_at, updated_at, error_code } = row || {}
  requireIntegration(typeof id === 'string' && uuidPattern.test(id) && textWithin(slug, 44)
    && canonicalName.test(slug) && textWithin(label, 80) && textWithin(host, 253)
    && /^[a-z0-9.-]+$/i.test(host) && ['pending', 'connected', 'error'].includes(state)
    && ['rest_api', 'mcp_remote'].includes(kind) && ['bearer', 'api_key', 'none', 'oauth2'].includes(auth_type)
    && !(kind === 'rest_api' && auth_type === 'oauth2')
    && (last4 === null || textWithin(last4, 4)) && typeof require_approval_for_reads === 'boolean'
    && Array.isArray(tools) && tools.length === tool_count && tool_count <= (kind === 'rest_api' ? 20 : 50)
    && [created_at, updated_at, ...(last_used_at === null ? [] : [last_used_at])]
      .every(t => textWithin(t, 64) && Number.isFinite(Date.parse(t))))
  const ids = new Set()
  return { id, slug, label, kind, auth_type, host, last4, state, require_approval_for_reads,
    tool_count, last_used_at, created_at, updated_at,
    error_code: typeof error_code === 'string' && /^[a-z_]{1,64}$/.test(error_code) ? error_code : null,
    tools: tools.map(tool => {
      const { tool_id, effect, description } = tool || {}
      requireIntegration(textWithin(tool_id, 64) && canonicalName.test(tool_id) && tool_id !== 'catalog'
        && !ids.has(tool_id) && ['read', 'external_read', 'external_write'].includes(effect)
        && typeof description === 'string' && description.length <= 400)
      ids.add(tool_id)
      return { tool_id, effect, description }
    }) }
}

async function integrationRequest(path, method = 'GET', payload, expected = 200, { signal } = {}) {
  const controller = new AbortController()
  let timedOut = false
  const abortFromUpstream = () => controller.abort(signal?.reason)
  if (signal?.aborted) abortFromUpstream()
  else signal?.addEventListener('abort', abortFromUpstream, { once: true })
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, 30000)
  let status = 0
  let response
  try {
    const url = API_BASE + path
    const headers = { ...authHeaders(), ...orgHeaders(), 'X-Tenant-Id': TENANT }
    const body = JSON.stringify(payload)
    if (body) {
      requireIntegration(new TextEncoder().encode(body).length <= 65536)
      headers['Content-Type'] = 'application/json'
      if (payload.auth?.secret != null || payload.secret != null) {
        requireIntegration(window.location.protocol === 'https:' && new URL(url, window.location.href).protocol === 'https:')
      }
    }
    response = await apiFetch(url, { method, headers, body, cache: 'no-store', redirect: 'error',
      signal: controller.signal }, path)
    if (!response.ok) {
      status = response.status
      throw new Error()
    }
    if (expected === null) return
    requireIntegration(response.status === expected)
    if (expected === 204) return
    const cap = path === integrationsPath && method === 'GET' ? 3 * 1024 * 1024 : 512 * 1024
    requireIntegration(Number(response.headers.get('content-length')) <= cap)
    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8', { fatal: true })
    let raw = ''
    let size = 0
    try {
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        size += value.byteLength
        requireIntegration(size <= cap)
        raw += decoder.decode(value, { stream: true })
      }
      return JSON.parse(raw + decoder.decode())
    } finally {
      reader.releaseLock()
    }
  } catch {
    throw Object.assign(new Error('Integration request failed.'), { status: timedOut ? 504 : status })
  } finally {
    clearTimeout(timer)
    signal?.removeEventListener('abort', abortFromUpstream)
    if (response?.body && !response.body.locked) void response.body.cancel().catch(() => {})
  }
}

// Reuse the same live _require_grant_owner check as integration writes.
// The entitlement roles alone do not prove membership in this workspace.
export async function isIntegrationOwner(workspace, { signal } = {}) {
  const result = await integrationRequest('/api/tenant/mcp-servers', 'GET', undefined, 200, { signal })
  return !!workspace && result?.tenant_id === workspace && Array.isArray(result.servers)
}

export async function listIntegrations({ signal } = {}) {
  const body = await integrationRequest(integrationsPath, 'GET', undefined, 200, { signal })
  const rows = body?.integrations
  requireIntegration(body?.limit === 25 && Array.isArray(rows) && rows.length <= 25
    && new Set(rows.map(row => row?.id)).size === rows.length)
  return { integrations: rows.map(integrationRow), limit: 25 }
}

function authorizationUrl(value) {
  requireIntegration(textWithin(value, 8192) && /^https:\/\//i.test(value))
  let url
  try { url = new URL(value) } catch { throw new Error('Invalid authorization address.') }
  requireIntegration(!url.username && !url.password && !url.hash)
  return url.href
}

function checkIntegrationTarget(value) {
  requireIntegration(textWithin(value, 2048) && /^https:\/\//i.test(value) && !/[\\\s?#]/.test(value))
  let target
  try { target = new URL(value) } catch { throw new Error('Invalid integration address.') }
  requireIntegration(!target.username && !target.password)
}

function checkEndpoints(endpoints) {
  requireIntegration(Array.isArray(endpoints) && endpoints.length >= 1 && endpoints.length <= 20)
  const ids = new Set()
  for (const endpoint of endpoints) {
    const { tool_id, path, method, description, input_schema } = endpoint || {}
    requireIntegration(textWithin(tool_id, 64) && canonicalName.test(tool_id) && tool_id !== 'catalog' && !ids.has(tool_id)
      && ['GET', 'POST', 'PATCH', 'PUT', 'DELETE'].includes(method)
      && textWithin(path, 2048) && /^\/(?!\/)[^\\?#\s]*$/.test(path)
      && !/(?:^|\/)\.{1,2}(?:\/|$)|%(?:2f|5c|2e)/i.test(path)
      && typeof description === 'string' && description.length <= 400)
    if (input_schema !== undefined) {
      requireIntegration(input_schema?.type === 'object' && new TextEncoder().encode(JSON.stringify(input_schema)).length <= 2048)
    }
    ids.add(tool_id)
  }
}

export async function createIntegration(payload) {
  const rest = payload?.kind === 'rest_api'
  requireIntegration((rest || payload?.kind === 'mcp_remote') && textWithin(payload.label, 80)
    && (payload.slug === undefined || (textWithin(payload.slug, 44) && canonicalName.test(payload.slug))))
  const auth = payload.auth
  requireIntegration(['api_key', 'bearer', 'none', ...(rest ? [] : ['oauth2'])].includes(auth?.type))
  if (['api_key', 'bearer'].includes(auth.type)) requireIntegration(textWithin(auth.secret, 65536))
  else requireIntegration(!('secret' in auth))
  checkIntegrationTarget(rest ? payload.base_url : payload.url)
  if (rest) {
    if (auth.type === 'api_key') requireIntegration(auth.header_name === 'X-API-Key')
    checkEndpoints(payload.endpoints)
  }
  const response = await integrationRequest(integrationsPath, 'POST', payload, 201)
  const oauth = auth.type === 'oauth2'
  const row = integrationRow(oauth ? response?.integration : response)
  requireIntegration(!auth.secret || auth.secret.length <= 4 || !JSON.stringify(row).includes(auth.secret))
  requireIntegration(row.kind === payload.kind && row.auth_type === auth.type && (!oauth || row.state === 'pending'))
  return oauth ? { integration: row, authorize_url: authorizationUrl(response.authorize_url) } : row
}

function integrationPath(id) {
  requireIntegration(typeof id === 'string' && uuidPattern.test(id))
  return integrationsPath + '/' + id
}

export async function connectIntegration(id) {
  const response = await integrationRequest(integrationPath(id) + '/connect', 'POST')
  return { authorize_url: authorizationUrl(response?.authorize_url) }
}

async function changeIntegration(id, method, suffix, patch) {
  if (method === 'PATCH') {
    requireIntegration(patch && Object.keys(patch).length && Object.keys(patch).every(key =>
      ['label', 'secret', 'endpoints', 'require_approval_for_reads'].includes(key)))
    if ('endpoints' in patch) checkEndpoints(patch.endpoints)
    if ('secret' in patch) requireIntegration(textWithin(patch.secret, 65536))
    if ('label' in patch) requireIntegration(textWithin(patch.label, 80))
    if ('require_approval_for_reads' in patch) requireIntegration(typeof patch.require_approval_for_reads === 'boolean')
  }
  const row = integrationRow(await integrationRequest(integrationPath(id) + suffix, method, patch))
  requireIntegration(row.id === id && (!patch?.secret || patch.secret.length <= 4 || !JSON.stringify(row).includes(patch.secret)))
  return row
}

export const testIntegration = id => changeIntegration(id, 'POST', '/test')
export const updateIntegration = (id, patch) => changeIntegration(id, 'PATCH', '', patch)
export async function deleteIntegration(id) {
  await integrationRequest(integrationPath(id), 'DELETE', undefined, 204)
  return { deleted: true }
}

export async function approveIntegrationCall(approval_id, argument_digest) {
  requireIntegration(typeof approval_id === 'string' && safeId.test(approval_id)
    && typeof argument_digest === 'string' && hexDigest.test(argument_digest))
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const result = await integrationRequest(integrationsPath + '/tool-call/approve', 'POST', { approval_id, argument_digest })
  requireIntegration(result?.status === 'completed' && typeof result.receipt_id === 'string'
    && hexDigest.test(result.receipt_id) && 'data' in result)
  return { status: 'completed', receipt_id: result.receipt_id }
}

// Signal a second pause even if React never observed an intermediate running
// status. No arguments or result data leave the job subscription.
const approvalListeners = new Set()
export function onJobApprovalChange(listener) {
  approvalListeners.add(listener)
  return () => approvalListeners.delete(listener)
}

export async function resumeJob(jobId) {
  requireIntegration(typeof jobId === 'string' && safeId.test(jobId))
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  await integrationRequest('/api/jobs/' + encodeURIComponent(jobId) + '/resume', 'POST', {}, null)
}

// Defensive detector for the authoring "grant required" signal (Concern 2). The
// sibling backend documents the exact field; until it lands we key on EITHER an
// explicit `grant_required` flag OR the §10 error code/message mentioning a
// Claude grant / sign-in. Turns an authoring rejection into the calm "link your
// Claude account" gate instead of a red failure. Accepts a §10 error object, a
// full envelope, or an Error carrying a parsed `.body`.
export function isGrantRequired(input) {
  if (!input) return false
  const body = input.body || input
  if (body.grant_required === true) return true
  const e = body.error || body
  if (e && e.grant_required === true) return true
  const code = String((e && e.error_code) || '').toLowerCase()
  const msg = String((e && e.message) || input.message || '').toLowerCase()
  const hay = `${code} ${msg}`
  return /grant[_ -]?required|link (your )?claude|sign ?in with claude|claude account|claude subscription|claude (grant|token|oauth|login)/.test(hay)
}

// --- Async job model (CONTRACT-ADDENDUM §7) -----------------------------
const TERMINAL = new Set(['complete', 'failed'])

// GET one durable job record. Body already carries `result` (§3 envelope on
// complete), `error` ({error_code,message,retryable} on failed), `status`,
// `progress`, `elapsed_ms`, `degraded_mode`.
export async function getJob(jobId, { approvalOnly = false } = {}) {
  if (approvalOnly) {
    requireIntegration(typeof jobId === 'string' && safeId.test(jobId))
    return integrationRequest('/api/jobs/' + encodeURIComponent(jobId))
  }
  // Job reads are tenant-scoped server-side (security-audit F8) — send our tenant so
  // a non-default VITE_TENANT_ID still resolves to its own jobs. (SSE + sendBeacon
  // cannot set headers and rely on the demo-tenant default; documented follow-up.)
  return http(`/api/jobs/${encodeURIComponent(jobId)}`, { headers: { 'X-Tenant-Id': TENANT } })
}


// GET recent jobs for a tenant (reconnect-after-tab-close list).
export async function listJobs(tenantId = TENANT, limit = 20, { signal } = {}) {
  // tenant scope is enforced from the header server-side; the query param is legacy/ignored
  const data = await http(`/api/jobs?limit=${limit}&summary=1`, { headers: { 'X-Tenant-Id': tenantId }, signal }, DEFAULT_FETCH_TIMEOUT_MS)
  return data.jobs || []
}

// GET the tenant's builds across every lane (slice 11a): the broker's jobs,
// the fleet gateway's tasks (read server-side with the platform's own
// credential, never ours), and the multi-round runs the tenant owns, behind
// ONE record shape (lib/buildQueue.js). Bounded by a timeout so a slow lane
// upstream never holds the poll; the caller validates every record.
export const BUILDS_FETCH_TIMEOUT_MS = 8000
export async function listBuilds(tenantId = TENANT, limit = 20, { signal } = {}) {
  const bounded = Math.max(1, Math.min(Number(limit) || 20, 200))
  return http(`/api/builds?limit=${bounded}`, { headers: { 'X-Tenant-Id': tenantId }, signal }, BUILDS_FETCH_TIMEOUT_MS)
}

// Turn a terminal job record into a §3 result envelope (the shape the UI
// renders). Complete -> the stored envelope verbatim; failed (or a
// complete-without-result edge) -> a §3-shaped error envelope.
export function recordToEnvelope(rec) {
  if (rec?.status === 'complete' && rec.result?.solver === 'arlo-design') {
    return {
      ok: true, tool: 'arlo-design', version: rec.result.solver_revision,
      result: rec.result, overlay: null, timing_ms: rec.elapsed_ms ?? null, cost: null,
      job_context: { job_id: rec.job_id, org_id: rec.org_id, project_id: rec.project_id,
        input_version_id: rec.input_version_id },
    }
  }
  if (rec && rec.status === 'complete' && rec.result) return rec.result
  const err = (rec && rec.error) || { error_code: 'INTERNAL', message: 'job failed', retryable: false }
  return {
    ok: false,
    tool: (rec && rec.tool) || null,
    version: null,
    result: null,
    overlay: null,
    timing_ms: (rec && rec.elapsed_ms) || 0,
    cost: null,
    error: err,
    degraded_mode: !!(rec && rec.degraded_mode),
  }
}

export async function getArloJob(context) {
  return http(`/api/projects/${encodeURIComponent(context.project_id)}/arlo-jobs/${encodeURIComponent(context.job_id)}`,
    { headers: orgHeaders(context.org_id) })
}

export async function getArloReviews(context) {
  return http(`/api/projects/${encodeURIComponent(context.project_id)}/arlo-jobs/${encodeURIComponent(context.job_id)}/reviews`,
    { headers: orgHeaders(context.org_id) })
}

export async function saveArloReview(context, body, idempotencyKey) {
  return http(`/api/projects/${encodeURIComponent(context.project_id)}/arlo-jobs/${encodeURIComponent(context.job_id)}/reviews`, {
    method: 'POST', headers: { ...orgHeaders(context.org_id), 'Content-Type': 'application/json', 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify(body),
  })
}

// Subscribe to a job until it reaches a terminal state, then resolve with its
// §3 envelope. Belt-and-suspenders: an EventSource stream for instant status
// transitions PLUS a 1s poll fallback (works even if SSE is blocked). The
// authoritative resolution always comes from a GET record (the SSE payload
// carries no `result`), so a terminal SSE event just triggers one more poll.
// `onStatus({status, progress, elapsed_ms, error, job_id})` fires on updates.
function subscribeJob(jobId, onStatus, signal = null) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason || new DOMException('Aborted', 'AbortError'))
      return
    }
    let settled = false
    let es = null
    let poll = null
    let errStreak = 0
    const onAbort = () => {
      if (settled) return
      settled = true
      cleanup()
      reject(signal.reason || new DOMException('Aborted', 'AbortError'))
    }
    signal?.addEventListener('abort', onAbort, { once: true })

    const onOffline = () => {
      if (settled) return
      if (es) { try { es.close() } catch { /* noop */ } es = null }
    }
    const openEventSource = () => {
      if (settled || es || isBrowserOffline() || typeof EventSource === 'undefined') return
      try {
        const source = new EventSource(`${API_BASE}/api/jobs/${encodeURIComponent(jobId)}/stream`)
        es = source
        source.onmessage = (ev) => {
          if (settled || es !== source) return
          let p
          try { p = JSON.parse(ev.data) } catch { return }
          if (!p || p.status === 'unknown') return
          emit(p)
          if (TERMINAL.has(p.status)) pollOnce() // fetch the authoritative record (incl. result)
        }
        source.onerror = () => {
          if (es === source && source.readyState === 2) {
            try { source.close() } catch { /* noop */ }
            es = null
          }
        }
      } catch { /* EventSource construction failed; poll covers it */ }
    }
    const onOnline = () => {
      if (settled || isBrowserOffline()) return
      errStreak = 0
      openEventSource()
      void pollOnce()
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('online', onOnline)
      window.addEventListener('offline', onOffline)
    }

    const cleanup = () => {
      signal?.removeEventListener('abort', onAbort)
      if (typeof window !== 'undefined') {
        window.removeEventListener('online', onOnline)
        window.removeEventListener('offline', onOffline)
      }
      if (es) { try { es.close() } catch { /* noop */ } es = null }
      if (poll) { clearInterval(poll); poll = null }
    }
    const finish = (rec) => {
      if (settled) return
      settled = true
      cleanup()
      resolve(recordToEnvelope(rec))
    }
    const fail = (e) => {
      if (settled) return
      settled = true
      cleanup()
      reject(e instanceof Error ? e : new Error(String(e)))
    }
    const emit = (o) => {
      if (settled || !onStatus) return
      onStatus({ status: o.status, progress: o.progress, elapsed_ms: o.elapsed_ms, error: o.error, job_id: jobId })
    }
    const handleRec = (rec) => {
      if (settled || !rec) return
      if (typeof rec.job_id !== 'string' || rec.job_id !== jobId) {
        fail(new Error(`job record mismatch: asked for ${jobId}, got ${rec.job_id}`))
        return
      }
      emit(rec)
      if (rec.status === 'approval_required' && typeof rec.pending_approval?.approval_id === 'string') {
        for (const listener of approvalListeners) listener(jobId, rec.pending_approval.approval_id)
      }
      if (TERMINAL.has(rec.status)) finish(rec)
    }
    const pollOnce = async () => {
      if (settled || isBrowserOffline()) return
      try {
        const rec = await getJob(jobId)
        errStreak = 0
        handleRec(rec)
      } catch (e) {
        if (settled) return
        if (e?.status === 404) {
          fail(Object.assign(new Error(`job ${jobId} not found`), { status: 404 }))
          return
        }
        if (isBrowserOffline()) return
        errStreak += 1
        if (errStreak >= 12) fail(new Error(`lost job ${jobId}: ${e.message || e}`))
      }
    }

    // Poll fallback (also the immediate first read).
    poll = setInterval(pollOnce, 1000)
    pollOnce()

    // SSE for low-latency transitions; poll covers it if this is unavailable.
    openEventSource()
  })
}

// Re-attach to an EXISTING job (tab-close survivability) without re-submitting.
export function attachToJob(jobId, opts = {}) {
  return subscribeJob(jobId, opts.onStatus, opts.signal || null)
}

// --- Tab-close reap beacon (CONTRACT-ADDENDUM §7 / routers/jobs.py:121) --
// Fire-and-forget POST /api/jobs/{id}/close via navigator.sendBeacon on tab-close
// so an abandoned in-flight WorkItem is flagged closable server-side (the orphan
// reaper fails it / cancels the WorkItem broker-side) instead of billing until the
// heartbeat-stale window. Bodyless; the tenant resolves to the demo default when
// no header is sent (off-auth), matching the run's tenant. Absolute URL so it
// respects VITE_API_BASE. Returns the sendBeacon boolean (queued or not).
export function closeJobBeacon(jobId) {
  if (!jobId || typeof navigator === 'undefined' || !navigator.sendBeacon) return false
  try {
    return navigator.sendBeacon(`${API_BASE}/api/jobs/${encodeURIComponent(jobId)}/close`)
  } catch {
    return false
  }
}

// Explicit POST /api/jobs/{id}/close with headers and AbortSignal, used by
// lib/stopOwner.js so Stop cancels linked broker jobs and detects refusals.
export async function closeJob(jobId, { signal } = {}) {
  return http(`/api/jobs/${encodeURIComponent(jobId)}/close`, {
    method: 'POST',
    headers: { 'X-Tenant-Id': TENANT },
    signal,
  })
}

// P2 wave C-2: the run-lane wall classifier. One call per recognized wall,
// placed exactly where runToolAsync already classifies the response for the
// UI, so the event can never disagree with the card the user saw. wall_kind
// is a CLOSED vocabulary; nothing client-influenceable passes through raw.
function trackRunWall(wallKind, toolName, tier) {
  track('run.wall_hit', {
    wall_kind: wallKind,
    tool: toolName,
    ...(tier ? { tier } : {}),
  })
}

// --- Run (LIVE async) ---------------------------------------------------
// POST /api/run -> 202 {job_id} -> subscribe -> resolve with the §3 envelope.
// `opts.onSubmit(job_id)` fires the instant the job_id is known (for durable
// localStorage persistence); `opts.onStatus` streams progress.
export async function runToolAsync(tool, params, dwg = 'rooftop_demo', opts = {}) {
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const toolName = typeof tool === 'string' ? tool : tool.name
  // When a project is open, X-Org-Id + X-Project-Id make the backend record a
  // canonical platform Job row (spine_ref-linked) so the workspace jobs[] grows.
  // Absent -> byte-identical to the plain tenant-only run (no linkage).
  const submission = createRunSubmissionRequest(toolName, params, dwg, opts)
  const res = await apiFetch(`${API_BASE}/api/run`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...submission.headers, ...authHeaders() },
    body: JSON.stringify(submission.body),
  }, '/api/run')
  const body = await res.json().catch(() => null)

  if (res.status !== 202 || !body || !body.job_id) {
    // Entitlement rejection (HTTP 403 {entitlement_required, required, tier}) —
    // a write tool the tenant's plan doesn't include. Tag the envelope so the UI
    // renders it CALM (amber), like a spend cap, not a red failure. Checked FIRST
    // so the tag survives even when the body also carries `ok`.
    if (res.status === 403 && body && body.entitlement_required) {
      trackRunWall('entitlement', toolName, body.tier)
      return {
        ok: false, tool: toolName, version: null, result: null, overlay: null,
        timing_ms: 0, cost: null, degraded_mode: false,
        error: body.error || { error_code: 'ENTITLEMENT_REQUIRED', message: 'This action is not included in your plan.', retryable: false },
        entitlement_required: true,
        required: body.required || null,
        tier: body.tier || null,
      }
    }
    // Coarse per-tenant DAILY run-quota over-cap (HTTP 429 {error, tier, limit,
    // used, retryable}). Distinct from the 402 spend-cap even though both carry
    // error_code:"quota_exceeded" — tag it `quota_kind:"daily_runs"` so the UI
    // renders the calm "daily run limit reached" card (amber), never the spend
    // card and never a red failure. Nothing ran; the job was rejected pre-APS.
    if (res.status === 429) {
      trackRunWall('daily_quota', toolName, body && body.tier)
      const qErr = (body && body.error) ||
        { error_code: 'quota_exceeded', message: 'Daily run limit reached.', retryable: true }
      return {
        ok: false, tool: toolName, version: null, result: null, overlay: null,
        timing_ms: 0, cost: null, degraded_mode: false,
        error: qErr,
        quota_kind: 'daily_runs',
        tier: (body && body.tier) || null,
        limit: (body && Number.isFinite(Number(body.limit))) ? Number(body.limit) : null,
        used: (body && Number.isFinite(Number(body.used))) ? Number(body.used) : null,
      }
    }
    // Submission itself failed. If the server already returned a §3 envelope
    // (e.g. UNKNOWN_TOOL 404), pass it straight through; else synthesize one.
    // The 402 spend cap arrives on this path as a quota_exceeded envelope
    // WITHOUT quota_kind (the 429 daily-runs branch above tags its own), which
    // is exactly the predicate the UI's spend card uses.
    if (body && 'ok' in body) {
      if (body.error?.error_code === 'quota_exceeded') {
        trackRunWall('spend_cap', toolName, body.tier)
      }
      return body
    }
    if (body && body.error) {
      return { ok: false, tool: toolName, version: null, result: null, overlay: null,
        timing_ms: 0, cost: null, error: body.error, degraded_mode: false,
        ...((toolName === 'solar-settings' || toolName === 'solar-size-strings') && isSolarReasonCode(body.reason_code) ? { reason_code: body.reason_code } : {}) }
    }
    if (body && (typeof body.error_code === 'string' || typeof body.message === 'string')) {
      return {
        ok: false, tool: toolName, version: null, result: null, overlay: null,
        timing_ms: 0, cost: null, degraded_mode: false,
        error: {
          error_code: typeof body.error_code === 'string' ? body.error_code : `HTTP_${res.status}`,
          message: typeof body.message === 'string' && body.message.trim()
            ? body.message.trim()
            : `POST /api/run -> ${res.status}`,
          retryable: Boolean(body.retryable),
        },
      }
    }
    throw new Error(`POST /api/run -> ${res.status}`)
  }

  const jobId = body.job_id
  if (opts.onSubmit) opts.onSubmit(jobId)
  if (opts.onStatus) opts.onStatus({ status: 'submitted', progress: 'queued', elapsed_ms: null, job_id: jobId })
  return subscribeJob(jobId, opts.onStatus, opts.signal || null)
}

// --- Run (dispatch) -----------------------------------------------------
// `intake` is only used in mock mode (client-side engine). Mock stays fully
// client-side and never touches the jobs API; live delegates to the async path.
export async function runTool(mock, tool, params, intake, dwg = 'rooftop_demo') {
  if (mock) {
    await nap(400 + Math.random() * 500)
    return runMock(tool, params, intake)
  }
  return runToolAsync(tool, params, dwg)
}

// --- Versioned drawing write loop (CONTRACT-ADDENDUM §11) ----------------
// A `drawing.write` run stamps `result.new_version` into its §3 envelope; these
// endpoints serve the versions it creates. Each returns the enveloped body
// verbatim: intake reads carry {intake, version, head, latest}; undo/redo carry
// {version, head, latest, intake}. The X-Tenant-Id header MUST match the one
// /api/run uses (same TENANT) so the per-tenant store resolves the same drawing.
// In MOCK the same four calls are served by the pure in-memory chain in
// mock/mockVersions.js (same shapes, zero network); the LIVE branch below is
// untouched.
export async function getDrawingIntake(mock, drawingId, version = 'head') {
  if (mock) { await nap(120); return mockVersions.view(version) }
  return http(
    `/api/drawings/${encodeURIComponent(drawingId)}/intake?version=${encodeURIComponent(version)}`,
    { headers: { 'X-Tenant-Id': TENANT, ...guestDrawingHeaders(drawingId) } },
  )
}

// --- Drawing upload and extraction (CONTRACT-ADDENDUM section 19) -------
export async function getGuestUploadPolicy() {
  return http('/api/site/guest-upload-policy', undefined, STARTUP_FETCH_TIMEOUT_MS)
}

export async function uploadDrawing(file, guestSession = null, engine = null) {
  const form = new FormData()
  form.append('file', file)
  // DWG extraction engine ('local' | 'aps') — the /try toggle's choice. The
  // server validates it and applies it to .dwg only.
  if (engine) form.append('engine', engine)
  const headers = { 'X-Tenant-Id': TENANT, ...authHeaders() }
  const uploadGuestSession = guestSession || storedGuestSession()
  if (uploadGuestSession) headers['X-Guest-Session'] = uploadGuestSession
  const res = await apiFetch(`${API_BASE}/api/drawings/upload`, { method: 'POST', headers, body: form }, '/api/drawings/upload')
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    let message = body?.error?.message || `POST /api/drawings/upload -> ${res.status}`
    if (res.status === 429 && typeof body?.quota?.resets_at === 'string') {
      const reset = new Date(body.quota.resets_at)
      if (!Number.isNaN(reset.getTime())) {
        const time = reset.toLocaleString(undefined, { weekday: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' })
        message += ` Resets at ${time}.`
      }
    }
    const error = new Error(message)
    error.status = res.status
    error.body = body
    throw error
  }
  rememberUploadAuthority(body)
  return body
}

// The upload name for an edited drawing version: the drawing's own stem as a .dxf, or edited.dxf when
// the supplied name is missing or unsafe (path, control or reserved characters, Windows device names).
// One rule for every save route, so a plan save and a plain save name the version the same way.
export function editedUploadName(fileName) {
  const basename = typeof fileName === 'string' ? fileName.split(/[\\/]/).pop().trim() : ''
  const stem = basename.replace(/\.[^.]*$/, '').slice(0, 116).replace(/[. ]+$/, '')
  const safe = stem && !/^[.]|[<>:"|?*\x00-\x1f\x7f]/.test(basename)
    && !/^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(stem)
  return safe ? stem + '.dxf' : 'edited.dxf'
}

// Card F-3 (persistence leg): save a browser-edited DXF as a NEW VERSION of
// the drawing. `digest` is the sha256 the CLIENT computed over the exact
// bytes it edited — the server recomputes and refuses a mismatch, so a
// corrupted body can never become a version. `parentVersion` rides the
// server's compare-and-set (409 when the head moved). The single-writer
// checkout capability travels the same header undo/redo use.
export async function saveEditedDrawingVersion(drawingId, bytes, parentVersion, digest, capability = null, opts = {}) {
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const form = new FormData()
  form.append('file', new Blob([bytes], { type: 'application/dxf' }), editedUploadName(opts.fileName))
  if (['autocad', 'archicad', 'revit'].includes(opts.origin)) form.append('origin', opts.origin)
  form.append('parent_version', String(parentVersion))
  form.append('source_digest', digest)
  const headers = { 'X-Tenant-Id': TENANT, ...authHeaders() }
  if (capability) headers['X-Checkout-Capability'] = capability
  const path = `/api/drawings/${encodeURIComponent(drawingId)}/versions/edited`
  const res = await apiFetch(`${API_BASE}${path}`, { method: 'POST', headers, body: form }, path)
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    const error = new Error(body?.error?.message || `POST ${path} -> ${res.status}`)
    error.status = res.status
    error.body = body
    throw error
  }
  return body
}

// W4g-3b (one head): save a browser edit through the commit leg the SERVER
// picks (POST /api/drawings/{id}/versions/plan). The body carries both forms
// of the edit: the exact DXF bytes with the client digest (the F-3 contract,
// verbatim) and `mutations`, the diff of the engine document against the
// head in the mutation contract v2; the receipt's `commit` says which leg
// carried it ("dwg-plan" or "dxf-sidecar") and `commit_note` why.
const PLAN_JOB_POINTER_PREFIX = 'leaf.cadedit.plan-job.'

export function loadPlanJobPointer(drawingId) {
  try { return sessionStorage.getItem(PLAN_JOB_POINTER_PREFIX + TENANT + '.' + drawingId) || null }
  catch { return null }
}

function rememberPlanJob(drawingId, jobId) {
  try { sessionStorage.setItem(PLAN_JOB_POINTER_PREFIX + TENANT + '.' + drawingId, jobId) }
  catch { /* storage unavailable */ }
}

function clearPlanJob(drawingId) {
  try { sessionStorage.removeItem(PLAN_JOB_POINTER_PREFIX + TENANT + '.' + drawingId) }
  catch { /* storage unavailable */ }
}

export async function saveDrawingVersionPlan(drawingId, bytes, parentVersion, digest, mutations, capability = null, opts = {}) {
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const pending = loadPlanJobPointer(drawingId)
  if (pending) {
    let env
    try {
      env = await attachToJob(pending, { onStatus: opts.onStatus })
    } catch (cause) {
      if (cause?.status !== 404) {
        const error = new Error(`outcome unknown: job ${pending} may still be running; reopen the drawing to see whether the version landed`)
        error.outcomeUnknown = true
        error.jobId = pending
        throw error
      }
    }
    clearPlanJob(drawingId)
    if (env?.ok === true) {
      const version = env.result?.new_version?.version
      if (!Number.isInteger(version) || version <= 0) {
        const error = new Error('live commit reported no version')
        error.status = 502
        error.jobId = pending
        error.body = env
        throw error
      }
      if (typeof env.result.new_version.drawing_id === 'string' && env.result.new_version.drawing_id !== drawingId) {
        const error = new Error('live commit named another drawing')
        error.status = 502
        error.jobId = pending
        error.body = env
        throw error
      }
      const error = new Error(`an earlier save landed as version ${version}; reopen the drawing before saving again`)
      error.status = 409
      error.landedVersion = version
      error.jobId = pending
      throw error
    }
  }
  const form = new FormData()
  form.append('file', new Blob([bytes], { type: 'application/dxf' }), editedUploadName(opts.fileName))
  form.append('parent_version', String(parentVersion))
  form.append('source_digest', digest)
  form.append('plan', JSON.stringify({ mutations: mutations || {} }))
  const headers = { 'X-Tenant-Id': TENANT, ...authHeaders() }
  if (capability) headers['X-Checkout-Capability'] = capability
  const path = `/api/drawings/${encodeURIComponent(drawingId)}/versions/plan`
  const res = await apiFetch(`${API_BASE}${path}`, { method: 'POST', headers, body: form }, path)
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    const error = new Error(body?.error?.message || `POST ${path} -> ${res.status}`)
    error.status = res.status
    error.body = body
    throw error
  }
  if (res.status === 202) {
    if (typeof body?.job_id !== 'string' || body.job_id.length === 0) {
      const error = new Error('the server accepted the plan without a job id')
      error.status = 502
      error.body = body
      throw error
    }
    const jobId = body.job_id
    rememberPlanJob(drawingId, jobId)
    let env
    try {
      env = await subscribeJob(jobId, opts.onStatus)
    } catch {
      try {
        env = await attachToJob(jobId, opts)
      } catch {
        const error = new Error(`outcome unknown: job ${jobId} may still be running; reopen the drawing to see whether the version landed`)
        error.outcomeUnknown = true
        error.jobId = jobId
        throw error
      }
    }
    clearPlanJob(drawingId)
    if (env?.ok !== true) {
      const error = new Error(env?.error?.message || 'live commit failed')
      error.status = 422
      error.body = env
      error.jobId = jobId
      throw error
    }
    const version = env.result?.new_version?.version
    if (!Number.isInteger(version) || version <= 0) {
      const error = new Error('live commit reported no version')
      error.status = 502
      error.jobId = jobId
      error.body = env
      throw error
    }
    if (typeof env.result.new_version.drawing_id === 'string' && env.result.new_version.drawing_id !== drawingId) {
      const error = new Error('live commit named another drawing')
      error.status = 502
      error.jobId = jobId
      error.body = env
      throw error
    }
    return {
      drawing_id: drawingId,
      job_id: jobId,
      new_version: env.result.new_version,
      head: env.result.new_version?.version,
      parent: body.parent,
      commit: 'dwg-plan',
      commit_note: body.commit_note,
      plan_sha256: body.plan_sha256,
      source_sha256: body.source_sha256,
      workitem_id: env.result.workitem_id,
      new_version_readable: env.result.new_version_readable !== false,
      live: true,
      cost: {
        engine: 'aps-workitem',
        engine_usd: typeof env.cost?.usd_est === 'number' ? env.cost.usd_est : null,
        engine_seconds: typeof env.cost?.engine_seconds === 'number' ? env.cost.engine_seconds : null,
      },
    }
  }
  return body
}

// W4g-1b (engine reach): the drawing's head as DXF bytes for the browser
// engine (GET /api/drawings/{id}/dxf, W4g-1a). Resolves
// `{ bytes, version, head, source, etag }`; `bytes` is null on a 304 (the
// caller passed the ETag it already holds). Bounded twice: the transfer has
// a budget, and a body over the engine's own ceiling is refused here from
// Content-Length before a byte is read (the store would refuse it anyway,
// after the whole transfer). Errors carry `.status` like every http() error.
export const MAX_DRAWING_DXF_BYTES = 16 * 1024 * 1024
export const DRAWING_DXF_TIMEOUT_MS = 20_000

export async function fetchDrawingDxf(drawingId, { version = 'head', etag = null, fetchImpl = fetch } = {}) {
  const path = `/api/drawings/${encodeURIComponent(drawingId)}/dxf?version=${encodeURIComponent(String(version))}`
  const headers = { 'X-Tenant-Id': TENANT, ...guestDrawingHeaders(drawingId), ...authHeaders() }
  if (etag) headers['If-None-Match'] = etag
  const serviceAuthority = serviceRequestAuthority()
  const res = noteUnauthorized(
    await fetchWithBudget(fetchImpl, `${API_BASE}${path}`, { headers }, DRAWING_DXF_TIMEOUT_MS),
    path, headers.Authorization, { serviceAuthority },
  )
  const meta = {
    version: Number(res.headers.get('x-leaf-version')) || null,
    head: Number(res.headers.get('x-leaf-head')) || null,
    source: res.headers.get('x-leaf-dxf-source') || '',
    etag: res.headers.get('etag') || null,
  }
  if (res.status === 304) return { bytes: null, ...meta }
  if (!res.ok) {
    let body = null
    try { body = await res.clone().json() } catch { /* non-JSON errors keep the status-only contract */ }
    const e = new Error(body?.error?.message || `GET ${path} -> ${res.status}`)
    e.status = res.status
    e.body = body
    trackErrorShown({ http_status: res.status, error_code: body?.error?.error_code, endpoint_class: '/api/drawings' })
    throw e
  }
  const declared = Number(res.headers.get('content-length'))
  if (Number.isFinite(declared) && declared > MAX_DRAWING_DXF_BYTES) {
    const e = new Error(`the drawing's DXF is ${declared} bytes, over the ${MAX_DRAWING_DXF_BYTES}-byte browser engine ceiling`)
    e.status = 413
    throw e
  }
  const buffer = await res.arrayBuffer()
  if (buffer.byteLength > MAX_DRAWING_DXF_BYTES) {
    const e = new Error(`the drawing's DXF is ${buffer.byteLength} bytes, over the ${MAX_DRAWING_DXF_BYTES}-byte browser engine ceiling`)
    e.status = 413
    throw e
  }
  return { bytes: new Uint8Array(buffer), ...meta }
}

// W4g-1c (engine reach on the public demo): the demo draws /sample.intake.json
// with no server session, so its "head" is the static DXF beside it,
// /sample.dxf, the synthesis of that intake by the same code the DXF route
// runs (web/scripts/build_sample_dxf.py; the manifest binds the two and
// server/tests/test_sample_dxf_asset.py pins it). Same answer shape as
// fetchDrawingDxf, same budget, same ceiling; version 1 is the demo's only
// head, and there is nothing to save it back to (the target stays null).
export const SAMPLE_DXF_PATH = '/sample.dxf'

export async function fetchSampleDxf(drawingId, { fetchImpl = fetch } = {}) {
  const res = await fetchWithBudget(fetchImpl, SAMPLE_DXF_PATH, {}, DRAWING_DXF_TIMEOUT_MS)
  if (!res.ok) {
    const e = new Error(`GET ${SAMPLE_DXF_PATH} -> ${res.status}`)
    e.status = res.status
    throw e
  }
  const declared = Number(res.headers.get('content-length'))
  if (Number.isFinite(declared) && declared > MAX_DRAWING_DXF_BYTES) {
    const e = new Error(`the demo drawing's DXF is ${declared} bytes, over the ${MAX_DRAWING_DXF_BYTES}-byte browser engine ceiling`)
    e.status = 413
    throw e
  }
  const buffer = await res.arrayBuffer()
  if (buffer.byteLength > MAX_DRAWING_DXF_BYTES) {
    const e = new Error(`the demo drawing's DXF is ${buffer.byteLength} bytes, over the ${MAX_DRAWING_DXF_BYTES}-byte browser engine ceiling`)
    e.status = 413
    throw e
  }
  return { bytes: new Uint8Array(buffer), version: 1, head: 1, source: 'sample-static', etag: null, drawingId }
}

export async function getDrawingUploadStatus(drawingId, guestSession = null, tenantId = null) {
  const headers = { 'X-Tenant-Id': tenantId || TENANT, ...authHeaders() }
  if (guestSession) headers['X-Guest-Session'] = guestSession
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/upload-status`, { headers }, 5000)
}

export async function getUploadedDrawingIntake(drawingId, guestSession = null, tenantId = null) {
  const headers = { 'X-Tenant-Id': tenantId || TENANT, ...authHeaders() }
  if (guestSession) headers['X-Guest-Session'] = guestSession
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/intake?version=head`, { headers }, 8000)
}

// Version-history chain (sibling contract): GET /api/drawings/{id}/versions ->
// {drawing_id, head, latest, versions:[{v, parent, created, bytes, sha256, tool,
// workitem_id, note}]}. LIVE only. Throws if the sibling endpoint isn't live yet
// so the caller can render a calm "history unavailable" note.
// `includeDeltas`: opt-in per-row `delta` chips (?include_deltas=1). The
// server computes them by loading EVERY version payload, so only the history
// drawer asks; checkout-state reads keep the cheap default shape.
export const DRAWING_VERSIONS_DELTAS_TIMEOUT_MS = 60_000
export async function getDrawingVersions(mock, drawingId, { includeDeltas = false, signal } = {}) {
  if (mock) { await nap(120); return mockVersions.list({ includeDeltas }) }
  const query = includeDeltas ? '?include_deltas=1' : ''
  const timeoutMs = includeDeltas ? DRAWING_VERSIONS_DELTAS_TIMEOUT_MS : DEFAULT_FETCH_TIMEOUT_MS
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/versions${query}`, {
    headers: { 'X-Tenant-Id': TENANT, ...guestDrawingHeaders(drawingId) },
    signal,
  }, timeoutMs)
}

export async function getDrawingVersionPlan(drawingId, version) {
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/versions/${encodeURIComponent(version)}/plan`, {
    headers: { 'X-Tenant-Id': TENANT, ...guestDrawingHeaders(drawingId) },
  })
}

export async function getDrawingSyncStatus(drawingId) {
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/sync-status`, {
    headers: { 'X-Tenant-Id': TENANT, ...guestDrawingHeaders(drawingId) },
    cache: 'no-store',
  }, 5000)
}

export async function ackDrawingSync(drawingId, { cursorVersion, direction }) {
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/sync-ack`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...guestDrawingHeaders(drawingId) },
    body: JSON.stringify({ cursor_version: cursorVersion, direction }),
  }, 5000)
}

// GET /api/operator/sessions -> {sessions:[...]}. Slice 10b's act-scope
// palette artifact index. Operator-gated at the server (contract/OPERATOR.md
// §1-2): a caller with no granted operator principal gets 404. That is not a
// palette-load failure — most tenants are not operators — so it is caught
// here and folded into an honest empty index rather than surfaced as an
// error strip. Bounded 4s: one slow store must not stall the palette open.
export async function listOperatorSessions(mock) {
  if (mock) return { sessions: [] }
  try {
    return await http('/api/operator/sessions', {
      headers: { 'X-Tenant-Id': TENANT },
    }, 4000)
  } catch (error) {
    if (error?.status === 404) return { sessions: [] }
    throw error
  }
}

// GET /api/search?q=&drawing_id= — slice 10c's search index, consumed by the
// bar's find scope. Tenant-scoped and bounded server-side (server/routers/
// search.py); this wrapper adds its own client-side timeout so a slow
// backend never stalls the resolver's arrow/Enter keys. Failures reject so
// the resolver can show an error and offer a retry.
export async function searchIndex(mock, q, { drawingId = null } = {}) {
  if (mock) return { query: String(q || ''), results: [] }
  const params = new URLSearchParams({ q: String(q || '') })
  if (drawingId) params.set('drawing_id', drawingId)
  return await http(`/api/search?${params.toString()}`, {
    headers: { 'X-Tenant-Id': TENANT },
  }, 4000)
}

// --- Single-writer checkout take / release (3B) -------------------------
// Wave-2 landed the checkout as a DISPLAY-ONLY chip (read from /versions). These
// two calls make it MUTABLE: acquire the single-writer lock, or release it.
//
// The holder is a public display label, not authorization. The server returns
// an opaque capability once on a successful take. Callers keep it in memory
// only and present it for every protected checkout or version mutation.
export const CHECKOUT_CAPABILITY_HEADER = 'X-Checkout-Capability'

export function checkoutHeaders(capability) {
  return capability ? { [CHECKOUT_CAPABILITY_HEADER]: capability } : {}
}

// POST /api/drawings/{id}/checkout {holder?, ttl_s?}
//   200 {acquired:true, holder, checkout_capability, checkout:{holder,acquired,expires}}
//   409 {acquired:false, locked_by, ...}   (someone else holds it — EXPECTED)
// The 409 is a normal coordination outcome, not an error: we fold it into the
// resolved value (`acquired:false`) instead of throwing, so the caller just
// refetches /versions to show the real lock. LIVE only.
export async function takeCheckout(drawingId, holder, ttlS, capability) {
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const payload = {}
  if (holder) payload.holder = holder
  if (ttlS) payload.ttl_s = ttlS
  const res = await apiFetch(`${API_BASE}/api/drawings/${encodeURIComponent(drawingId)}/checkout`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Tenant-Id': TENANT,
      ...checkoutHeaders(capability),
      ...authHeaders(),
    },
    body: JSON.stringify(payload),
  }, `/api/drawings/${drawingId}/checkout`)
  const data = await res.json().catch(() => null)
  if (res.status === 409) {
    return {
      acquired: false,
      locked_by: (data && (data.locked_by || (data.checkout && data.checkout.holder))) || null,
      checkout: (data && data.checkout) || null,
    }
  }
  if (!res.ok) throw new Error(`POST /api/drawings/${drawingId}/checkout -> ${res.status}`)
  return { acquired: true, ...(data || {}) }
}

// DELETE /api/drawings/{id}/checkout   (X-Checkout-Capability)
//   200 {released, checkout:null}
//   403 (cannot prove ownership) — tagged .status=403 so the caller can keep
//   the current lock state and explain the refusal calmly. LIVE only.
export async function releaseCheckout(drawingId, capability) {
  const res = await apiFetch(`${API_BASE}/api/drawings/${encodeURIComponent(drawingId)}/checkout`, {
    method: 'DELETE',
    headers: {
      'X-Tenant-Id': TENANT,
      ...checkoutHeaders(capability),
      ...authHeaders(),
    },
  }, `/api/drawings/${drawingId}/checkout`)
  if (res.status === 403) { const e = new Error('not the lock holder'); e.status = 403; throw e }
  const data = await res.json().catch(() => null)
  if (!res.ok) throw new Error(`DELETE /api/drawings/${drawingId}/checkout -> ${res.status}`)
  return data || { released: true, checkout: null }
}

// POST /api/drawings/{id}/versions/{v}/restore -> restore-as-new-head: appends
// a NEW version whose content equals `version`'s, with parent = the CURRENT
// head (history is never rewritten). Same single-writer gate as undo/redo/
// publish — pass the held checkout capability when one is active (omitted ->
// the ordinary no-lock demo path, unauthenticated by that gate). Enveloped
// body verbatim: {drawing_id, restored_from, new_version:{drawing_id,version,
// parent}, head, latest}. MOCK: mockVersions.restore(version) (same
// append-only in-memory chain, zero network).
export async function restoreDrawingVersion(mock, drawingId, version, capability) {
  if (mock) { await nap(180); return mockVersions.restore(version) }
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/versions/${encodeURIComponent(version)}/restore`, {
    method: 'POST',
    headers: { 'X-Tenant-Id': TENANT, ...checkoutHeaders(capability) },
  })
}

export async function undoDrawing(mock, drawingId, capability) {
  if (mock) { await nap(180); return mockVersions.undo() }
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/undo`, {
    method: 'POST',
    headers: { 'X-Tenant-Id': TENANT, ...checkoutHeaders(capability) },
  })
}

export async function redoDrawing(mock, drawingId, capability) {
  if (mock) { await nap(180); return mockVersions.redo() }
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  return http(`/api/drawings/${encodeURIComponent(drawingId)}/redo`, {
    method: 'POST',
    headers: { 'X-Tenant-Id': TENANT, ...checkoutHeaders(capability) },
  })
}

// --- Author -------------------------------------------------------------
// LIVE authoring is tenant-scoped (X-Tenant-Id) — the same tenant whose Claude
// grant (Concern 2) funds the agent. On a non-2xx we parse the §10 body and
// throw an Error carrying it (`.body`, `.status`, `.grantRequired`) so the
// AuthorPanel can render the calm "link your Claude account" gate for a
// grant-required rejection instead of a red failure. The templated path (no
// agent) still returns a normal 2xx envelope, so template authoring is
// unaffected by whether a Claude account is linked.
export async function authorTool(mock, description, { allowSecretOnce = false } = {}) {
  // GUARDED TRANSPORT. server/routers/author.py forwards `description`
  // verbatim to the Agent SDK author harness, so this free text reaches a real
  // model — the round-3 review's open path, closed here rather than at the
  // AuthorPanel textarea, because the textarea is not the only caller.
  const guard = guardedText(description, { allowSecretOnce, credentialMountAvailable: !mock })
  if (!guard.ok) throw new SecretRefusedError(guard.refusal)
  if (mock) {
    await nap(700)
    return authorMock(description)
  }
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const res = await apiFetch(`${API_BASE}/api/author`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...authHeaders() },
    body: JSON.stringify({ description }),
  }, '/api/author')
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    // The message can reach the DOM (AuthorPanel renders it), so it is
    // humanized here — no verb/path/status ever leaks onto the stage. The
    // machine-readable signal lives on .status/.body, which callers use.
    const err = new Error(humanizeError(
      (body && body.error && (body.error.message || body.error.error_code)) ||
      `POST /api/author -> ${res.status}`,
    ))
    err.status = res.status
    err.body = body
    err.grantRequired = isGrantRequired(body)
    // Build-lane entitlement rejection (HTTP 403 {entitlement_required}) — the
    // tenant's plan doesn't include tool authoring. Distinct from grantRequired
    // (which is about linking a Claude account). The AuthorPanel renders this as
    // a calm "upgrade to build" gate, not a red failure.
    err.entitlementRequired = res.status === 403 && !!(body && body.entitlement_required)
    if (err.entitlementRequired) { err.required = body.required || 'build'; err.tier = body.tier || null }
    tagAuthorQuota(err, res.status, body)
    throw err
  }
  return body
}

// Daily authoring-quota rejection (HTTP 429 {quota_kind:"daily_author", tier,
// limit, used}). A plan boundary that lifts at 00:00 UTC, not a failure, so the
// AuthorPanel renders it as a calm gate like the build-entitlement one. Applied
// by BOTH author error paths: the legacy POST /api/author client and the R5
// POST /api/author/stage client the app actually calls, which is the one a user
// reaches by pressing Generate. Distinct from the run lane's 402 spend cap and
// its daily RUN quota, neither of which reaches these routes.
function tagAuthorQuota(err, status, body) {
  err.quotaExceeded = status === 429 && !!(body && body.quota_kind === 'daily_author')
  if (err.quotaExceeded) {
    err.tier = body.tier || null
    err.limit = Number.isFinite(Number(body.limit)) ? Number(body.limit) : null
    err.used = Number.isFinite(Number(body.used)) ? Number(body.used) : null
  }
  return err
}

function customizationError(method, path, status, body) {
  const err = new Error(humanizeError(
    (body && body.error && (body.error.message || body.error.code)) || `${method} ${path} -> ${status}`,
  ))
  if (body?.reason_code === 'plan_required') err.message = PLAN_REQUIRED_MESSAGE
  err.status = status
  err.body = body
  err.grantRequired = isGrantRequired(body)
  err.entitlementRequired = status === 403 && !!(body && body.entitlement_required)
  return tagAuthorQuota(err, status, body)
}

function requestId() {
  // CSPRNG only: these ids key run-intent consumption, so they must not be
  // guessable. Every supported runtime (browsers, node >= 19, jsdom) has
  // webcrypto; there is deliberately no Math.random fallback.
  const c = globalThis.crypto
  if (c?.randomUUID) return c.randomUUID()
  const bytes = c.getRandomValues(new Uint8Array(16))
  return `leaf-${Date.now()}-${Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')}`
}

const AUTHOR_PENDING = new Set(['accepted', 'submitted', 'queued', 'pending', 'running', 'authoring'])
const AUTHOR_COMPLETE = new Set(['staged', 'complete', 'completed', 'succeeded'])
const AUTHOR_FAILED = new Set(['failed', 'error'])

function authorPollUrl(pollUrl, changeSetId) {
  if (!pollUrl) return null
  try {
    const origin = globalThis.location?.origin || 'http://localhost'
    const base = new URL(API_BASE || '/', origin)
    const resolved = new URL(pollUrl, base)
    if (resolved.origin !== base.origin) throw new TypeError('cross-origin author poll URL')
    const expectedPath = `/api/author/stages/${encodeURIComponent(changeSetId || '')}`
    if (resolved.pathname !== expectedPath || resolved.search || resolved.hash) {
      throw new TypeError('non-canonical author poll URL')
    }
    return resolved.toString()
  } catch {
    const error = new Error('The authoring request returned an invalid status address.')
    error.authorTerminal = true
    throw error
  }
}

export function authorPollSleep(delay, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason || new DOMException('Aborted', 'AbortError'))
      return
    }
    const onAbort = () => {
      clearTimeout(timer)
      reject(signal.reason || new DOMException('Aborted', 'AbortError'))
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, delay)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

export function authorRetryDelay(value) {
  const delay = Number(value)
  return Number.isFinite(delay) ? Math.min(5000, Math.max(250, delay)) : 1000
}

export function getAuthorStage(changeSetId, signal) {
  return http(`/api/author/stages/${encodeURIComponent(changeSetId)}`, {
    headers: { 'X-Tenant-Id': TENANT }, signal, cache: 'no-store',
  })
}

export async function withdrawAuthorStage(changeSetId, signal) {
  const result = await http(`/api/author/stages/${encodeURIComponent(changeSetId)}/withdraw`, {
    method: 'POST', headers: { 'X-Tenant-Id': TENANT }, signal,
  })
  if (result?.contract !== 'leaf.customization-stage-withdraw.v1'
    || typeof result.withdrawn !== 'boolean' || typeof result.revoked !== 'boolean') {
    throw new Error('Invalid build withdrawal response.')
  }
  return result
}

// Delete a built, unpublished tool (owner or editor). The server refuses published
// tools and repeats answer deleted: true, so a double click is harmless.
export async function deleteAuthorStage(changeSetId, signal) {
  const result = await http(`/api/author/stages/${encodeURIComponent(changeSetId)}/delete`, {
    method: 'POST', headers: { 'X-Tenant-Id': TENANT }, signal,
  })
  if (result?.contract !== 'leaf.customization-stage-delete.v1' || result.deleted !== true
    || result.change_set_id !== changeSetId) {
    throw new Error('Invalid build delete response.')
  }
  return result
}

export async function getAuthorStageSource(changeSetId, commit, signal) {
  const path = `/api/author/stages/${encodeURIComponent(changeSetId)}?view=source`
  const response = await apiFetch(`${API_BASE}${path}`, {
    headers: { 'X-Tenant-Id': TENANT, ...authHeaders() }, signal, cache: 'no-store', redirect: 'error',
  }, path)
  const file = response.headers.get('X-Leaf-Source-Path')
  if (!response.ok || response.headers.get('X-Leaf-Source-Commit') !== commit
    || !/(?:^|\/)(main\.csx|tool\.py)$/.test(file || '')) return null
  return { path: file, text: await response.text() }
}

// leaf.host-run/v1 caps: args <= 16 KiB, overlay <= 5,000 polylines (C3),
// <= 200,000 points (C1 emulator cap). The harness run is bounded at 60 s; the client waits 75 s.
const HOST_TEST_RUN_BODY_LIMIT = 16 * 1024
const HOST_TEST_RUN_MAX_POLYLINES = 5000
const HOST_TEST_RUN_MAX_POINTS = 200000
const HOST_TEST_RUN_TIMEOUT_MS = 75000

function invalidHostTestRun(message) {
  const error = new Error(message)
  error.code = 'invalid_host_test_run'
  return error
}

function checkHostTestRunEnvelope(env) {
  if (!env || typeof env !== 'object' || Array.isArray(env) || typeof env.ok !== 'boolean') {
    throw invalidHostTestRun('The Studio test run returned an invalid result.')
  }
  if (env.ok && (!env.result || typeof env.result !== 'object' || Array.isArray(env.result))) {
    throw invalidHostTestRun('The Studio test run returned an invalid result.')
  }
  const polylines = env.overlay?.polylines
  if (env.overlay == null || polylines == null) return env
  if (!Array.isArray(polylines) || polylines.length > HOST_TEST_RUN_MAX_POLYLINES) {
    throw invalidHostTestRun('The Studio test run returned an oversized drawing overlay.')
  }
  let points = 0
  for (const line of polylines) {
    if (!Array.isArray(line?.pts)) throw invalidHostTestRun('The Studio test run returned an invalid drawing overlay.')
    points += line.pts.length
    if (points > HOST_TEST_RUN_MAX_POINTS) {
      throw invalidHostTestRun('The Studio test run returned an oversized drawing overlay.')
    }
    for (const point of line.pts) {
      if (!Array.isArray(point) || point.length !== 2 || !point.every(Number.isFinite)) {
        throw invalidHostTestRun('The Studio test run returned an invalid drawing overlay.')
      }
    }
  }
  return env
}

// Runs a STAGED host package (e.g. an Archicad tool) inside Studio against the host
// emulator (POST /api/author/stages/{id}/test-run, leaf.host-run/v1). Fails closed on a
// non-object or oversized args body and on an envelope outside the contract.
export async function testRunAuthorStage(changeSetId, args, signal, drawingSeed, autoCad = false) {
  if (typeof changeSetId !== 'string' || !changeSetId) throw invalidHostTestRun('No build to test.')
  if (!args || typeof args !== 'object' || Array.isArray(args)) throw invalidHostTestRun('Tool inputs must be an object.')
  const body = JSON.stringify({ args, drawing_seed: drawingSeed })
  if (autoCad && (!drawingSeed || typeof drawingSeed !== 'object' || Array.isArray(drawingSeed)
    || compactBytes(drawingSeed) > MAX_SEED_BYTES || compactBytes(args) > HOST_TEST_RUN_BODY_LIMIT)) {
    throw invalidHostTestRun('The drawing or tool inputs are too large to test in Studio.')
  }
  if (new TextEncoder().encode(body).length > (autoCad ? 512 * 1024 : HOST_TEST_RUN_BODY_LIMIT)) {
    throw invalidHostTestRun('Tool inputs are too large to test in Studio.')
  }
  const env = await http(`/api/author/stages/${encodeURIComponent(changeSetId)}/test-run`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body, signal, cache: 'no-store',
  }, HOST_TEST_RUN_TIMEOUT_MS)
  const checked = checkHostTestRunEnvelope(env)
  if (autoCad && (checked.result?.host !== 'branch' || checked.result.emulated !== true)) {
    throw invalidHostTestRun('The Studio test run returned an invalid AutoCAD result.')
  }
  return checked
}

export function reviewContext(changeSetId, signal) {
  return http(`/api/author/reviews/context?change_set_id=${encodeURIComponent(changeSetId)}`, {
    headers: { 'X-Tenant-Id': TENANT }, signal, cache: 'no-store',
  })
}

export async function postReview({ change_set_id, staged_commit, catalog_digest, decision, comment }) {
  if (comment != null) {
    const guard = guardedText(comment)
    if (!guard.ok) throw new SecretRefusedError(guard.refusal)
  }
  return http('/api/author/reviews', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT },
    body: JSON.stringify({ change_set_id, staged_commit, catalog_digest, decision, comment }),
  })
}

function authorStageResult(body) {
  if (body?.result?.receipt) return body.result
  if (body?.receipt && body?.result && typeof body.result === 'object') {
    return { ...body.result, receipt: body.receipt }
  }
  if (body?.staged?.receipt) return body.staged
  if (body?.receipt) return body
  return null
}

async function pollAuthorStage(accepted, opts = {}) {
  const acceptedId = opts.changeSetId || accepted?.change_set_id
  const pollUrl = authorPollUrl(opts.pollUrl || accepted?.poll_url, acceptedId)
  if (!pollUrl) throw new Error('The authoring request did not include a poll URL.')
  let delay = authorRetryDelay(opts.retryAfterMs || accepted?.retry_after_ms)
  const started = Date.now()
  while (Date.now() - started < 20 * 60 * 1000) {
    if (opts.signal?.aborted) throw opts.signal.reason || new DOMException('Aborted', 'AbortError')
    await authorPollSleep(delay, opts.signal)
    // A caller that has moved on (another account, another request, a disabled
    // panel) sends no further status read: checked after every wait, right
    // before the read, so no request leaves under credentials it no longer holds.
    if (typeof opts.isCurrent === 'function' && !opts.isCurrent()) {
      throw new DOMException('Aborted', 'AbortError')
    }
    const res = await apiFetch(pollUrl, {
      headers: { 'X-Tenant-Id': TENANT, ...authHeaders() },
      signal: opts.signal,
    }, pollUrl)
    let body = null
    try {
      body = await res.json()
    } catch (readError) {
      // A status body that cannot be read says nothing about the request: an
      // interrupted read (a reload, a dropped connection) or a page that is not
      // JSON keeps the request saved for Resume. A refused status keeps its code.
      if (res.ok) throw readError
    }
    if (!res.ok) throw customizationError('GET', pollUrl, res.status, body)
    const status = String(body?.status || '').toLowerCase()
    if (body?.change_set_id !== acceptedId) {
      const error = new Error('The authoring status did not match the accepted change set.')
      error.authorTerminal = true
      throw error
    }
    opts.onStatus?.({
      status: status || 'running',
      progress: body?.progress || body?.message || status || 'authoring',
      change_set_id: body?.change_set_id || accepted?.change_set_id || null,
    })
    const staged = authorStageResult(body)
    if (staged && staged?.receipt?.change_set_id !== acceptedId) {
      const error = new Error('The staged receipt did not match the accepted change set.')
      error.authorTerminal = true
      throw error
    }
    if (staged && (AUTHOR_COMPLETE.has(status) || !status)) return staged
    if (AUTHOR_FAILED.has(status)) {
      const error = customizationError('GET', pollUrl, 500, body)
      error.authorTerminal = true
      throw error
    }
    if (!AUTHOR_PENDING.has(status) && !AUTHOR_COMPLETE.has(status)) {
      const error = new Error('The authoring status response was not recognized. The staged tool was not published.')
      throw error
    }
    if (AUTHOR_COMPLETE.has(status)) {
      const error = new Error('Authoring completed without a staged tool receipt.')
      error.authorTerminal = true
      throw error
    }
    delay = authorRetryDelay(body?.retry_after_ms || delay)
  }
  throw new Error('Authoring is still running. Resume this request to keep checking it.')
}

function authorRecoveryError(status) {
  const error = new Error('Could not check the saved request. Try Resume again.')
  error.code = 'author_recovery_failed'
  error.authorRecovery = true
  error.authorTerminal = false
  if (status !== undefined) error.status = status
  return error
}

const recoveryObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value)
const recoveryString = (value) => typeof value === 'string' && value.trim().length > 0

// One lookup only. The controller owns admission waits and decides whether a
// validated absence permits submission of the saved request.
export async function recoverAuthorStage(idempotencyKey, { signal, changeSetId = null, targetToolName = null } = {}) {
  if (!recoveryString(idempotencyKey) || idempotencyKey.length > 200) throw authorRecoveryError()
  return readAuthorStageRecovery({ idempotency_key: idempotencyKey }, { signal, changeSetId, targetToolName })
}

export async function recoverAuthorStageById(changeSetId, { signal } = {}) {
  if (typeof changeSetId !== 'string'
    || !/^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$/.test(changeSetId)) throw authorRecoveryError()
  const recovered = await readAuthorStageRecovery({ change_set_id: changeSetId }, { signal, changeSetId })
  if (recovered.job?.status === 'staged') {
    const result = authorStageResult(recovered.job)
    if (result?.receipt?.change_set_id !== changeSetId || !recoveryString(result?.tool?.name)) throw authorRecoveryError()
    return { ...recovered, result }
  }
  return recovered
}

export async function retryAuthorStage(job, authority, { signal } = {}) {
  if (job?.status !== 'failed' || job?.error?.retryable !== true
    || !Number.isInteger(job.version) || job.version < 0
    || !Number.isInteger(job.attempt) || job.attempt < 0
    || !recoveryString(authority?.sessionId) || !recoveryString(authority?.turnId)
    || !/^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$/.test(job.change_set_id || '')) throw authorRecoveryError()
  return readAuthorStageRecovery({ change_set_id: job.change_set_id, retry: true,
    expected_version: job.version, expected_attempt: job.attempt }, {
    signal, changeSetId: job.change_set_id, authority,
  })
}

async function readAuthorStageRecovery(request, { signal, changeSetId = null, targetToolName = null, authority = null } = {}) {
  if (signal?.aborted) throw signal.reason || new DOMException('Aborted', 'AbortError')
  let status
  try {
    const path = '/api/author/stage/recover'
    const res = await apiFetch(`${API_BASE}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...authHeaders(),
        ...(authority ? { 'X-Authority-Session-Id': authority.sessionId, 'X-Authority-Turn-Id': authority.turnId } : {}) },
      body: JSON.stringify(request),
      signal,
    }, path)
    status = res.status
    const body = await res.json()
    if (signal?.aborted) throw signal.reason || new DOMException('Aborted', 'AbortError')
    if (!recoveryObject(body) || body.contract !== 'leaf.customization-stage-recovery.v1' || 'error' in body) {
      throw authorRecoveryError(status)
    }
    if (status === 200 && body.status === 'found') {
      const job = body.job
      if (!recoveryObject(job) || job.contract !== 'leaf.customization-stage-job.v1'
        || !['queued', 'running', 'staged', 'failed'].includes(job.status)
        || !recoveryString(job.change_set_id) || !recoveryString(job.poll_url)
        || (changeSetId !== null && job.change_set_id !== changeSetId)
        || (targetToolName !== null && job.target_tool_name !== targetToolName)) {
        throw authorRecoveryError(status)
      }
      for (const container of [job, job.result, job.staged]) {
        if (container && typeof container === 'object' && 'receipt' in container
          && (!recoveryObject(container.receipt) || container.receipt.change_set_id !== job.change_set_id)) {
          throw authorRecoveryError(status)
        }
      }
      authorPollUrl(job.poll_url, job.change_set_id)
      return { status: 'found', job }
    }
    if (status === 202 && body.status === 'admission_pending' && !('job' in body)) {
      if ('retry_after_ms' in body && (typeof body.retry_after_ms !== 'number'
        || !Number.isFinite(body.retry_after_ms) || body.retry_after_ms < 0)) throw authorRecoveryError(status)
      return { status: 'admission_pending', retry_after_ms: body.retry_after_ms ?? 1000 }
    }
    if (status === 404 && body.status === 'not_found' && !('job' in body)) return { status: 'not_found' }
    throw authorRecoveryError(status)
  } catch (cause) {
    if (signal?.aborted) throw signal.reason || new DOMException('Aborted', 'AbortError')
    if (cause?.name === 'AbortError') throw cause
    throw authorRecoveryError(status)
  }
}

// R5: stage only. The server resolves base and policy fields, while this client
// carries the public contract request and never treats staging as publication.
export async function stageAuthorTool(mock, description, targetToolName = null, opts = {}) {
  // GUARDED TRANSPORT. The description is what the authoring agent reads, so
  // it is guarded on every call that CARRIES it. A poll/reconnect (`pollUrl`
  // set) re-enters this function to read a durable status and sends no
  // description at all; guarding that would refuse the resume of a send the
  // user already authorised, for text that is not on the wire.
  if (!opts.pollUrl) {
    const guard = guardedText(description, {
      allowSecretOnce: opts.allowSecretOnce === true,
      credentialMountAvailable: !mock,
    })
    if (!guard.ok) throw new SecretRefusedError(guard.refusal)
  }
  if (mock) {
    await nap(700)
    const authored = authorMock(description)
    if (authored.unsupported) {
      const error = new Error(authored.message)
      error.unsupported = true
      throw error
    }
    const tool = targetToolName
      ? { ...authored.tool, name: targetToolName }
      : authored.tool
    return {
      ...authored,
      tool,
      demo: true,
      receipt: { change_set_id: `demo-${requestId()}`, state: 'staged' },
      diff_summary: 'Demo preview only. No live tenant catalog changed.',
      validation: { status: 'demo' },
    }
  }
  if ([opts.authority?.sessionId, opts.authority?.turnId].some((id) => typeof id === 'string' && id.startsWith('demo-'))) {
    throw Object.assign(new Error('Demo authority cannot authorize live tool building.'), { authorTerminal: true })
  }
  if (!opts.pollUrl && isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  if (opts.pollUrl) {
    return pollAuthorStage({
      poll_url: opts.pollUrl,
      change_set_id: opts.changeSetId,
      retry_after_ms: opts.retryAfterMs,
    }, opts)
  }
  const path = '/api/author/stage'
  // Authority headers are OPTIONAL and stage-POST-only: the caller supplies the
  // ids of an ACTIVE turn it owns so the server's fail-closed authority check
  // (stage_authority_invalid) has a subject to match. Absent -> unchanged wire.
  const authorityHeaders = (opts.authority && opts.authority.sessionId && opts.authority.turnId)
    ? {
      'X-Authority-Session-Id': opts.authority.sessionId,
      'X-Authority-Turn-Id': opts.authority.turnId,
    }
    : {}
  const res = await apiFetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...authHeaders(), ...authorityHeaders },
    body: JSON.stringify({
      description,
      mode: 'build',
      idempotency_key: opts.idempotencyKey || requestId(),
      ...(targetToolName ? { target_tool_name: targetToolName } : {}),
    }),
    signal: opts.signal,
  }, path)
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    const error = customizationError('POST', path, res.status, body)
    error.authorTerminal = res.status >= 400 && res.status < 500 && ![401, 408].includes(res.status)
    throw error
  }
  if (res.status === 202) {
    if (!body?.poll_url || !body?.change_set_id) {
      const error = new Error('The accepted authoring request did not include its durable status address.')
      throw error
    }
    opts.onAccepted?.(body)
    opts.onStatus?.({
      status: body.status || 'accepted',
      progress: 'queued',
      change_set_id: body.change_set_id,
    })
    return pollAuthorStage(body, opts)
  }
  return body
}

// Request publication or resume an existing request. The server owns approval
// policy, durable continuation, and the exact receipt used for publication.
async function toolManagementPost(mock, path, payload) {
  if (mock === true) throw new Error('Tool management is unavailable in demo mode.')
  const res = await apiFetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...authHeaders() },
    body: JSON.stringify(payload),
  }, path)
  const body = await res.json().catch(() => null)
  if (!res.ok) throw customizationError('POST', path, res.status, body)
  return body
}

const managementString = (value) => typeof value === 'string' && value.trim().length > 0

export function stagedSourceIdentity(staged) {
  const receipt = staged?.receipt
  const tool = staged?.tool
  if (staged?.demo || staged?.legacy_demo || staged?.published || receipt?.state !== 'staged'
    || !isSourceUuid(receipt?.change_set_id) || !sourceHash(receipt?.staged_commit, 40)
    || !sourceHash(receipt?.catalog_digest, 64) || tool?.kind !== 'script'
    || typeof tool?.name !== 'string' || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(tool.name)
    || tool.entry !== `tools/${tool.name}/tool.py`) return null
  return { changeSetId: receipt.change_set_id, commit: receipt.staged_commit,
    path: tool.entry, filename: `${tool.name}.py` }
}

export async function downloadStagedSource(staged, { expectedScope, signal } = {}) {
  const identity = stagedSourceIdentity(staged)
  const unavailable = () => new Error('Staged source could not be verified. Refresh the saved request and try again.')
  const check = () => {
    if (!identity || !expectedScope || signal?.aborted || readActiveScope() !== expectedScope
      || !authHeaders().Authorization || isMockConversation()) throw unavailable()
  }
  check()
  const path = `/api/author/stages/${identity.changeSetId}?view=source`
  const url = new URL(`${API_BASE}${path}`, window.location.origin)
  if (url.origin !== window.location.origin || url.pathname !== path.split('?')[0]
    || url.search !== '?view=source' || url.hash || url.username || url.password) throw unavailable()
  const response = await apiFetch(url.href, { method: 'GET', headers: authHeaders(),
    cache: 'no-store', redirect: 'error', signal }, path)
  check()
  if (response.status !== 200 || response.redirected) throw unavailable()
  const headers = response.headers
  const length = headers.get('Content-Length')
  const sha256 = headers.get('X-Leaf-Source-Sha256')
  const blob = headers.get('X-Leaf-Source-Blob')
  if (!/^(0|[1-9][0-9]{0,5})$/.test(length || '') || Number(length) > 262144
    || headers.get('Content-Type') !== 'application/octet-stream'
    || ![null, 'identity'].includes(headers.get('Content-Encoding'))
    || headers.get('X-Leaf-Source-Commit') !== identity.commit
    || headers.get('X-Leaf-Source-Path') !== identity.path
    || !sourceHash(sha256, 64) || !sourceHash(blob, 40)
    || !globalThis.crypto?.subtle || !response.body?.getReader) throw unavailable()
  const reader = response.body.getReader()
  const bytes = new Uint8Array(Number(length))
  const typedArrayBrand = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(Uint8Array.prototype), Symbol.toStringTag).get
  let total = 0
  try {
    while (true) {
      const { done, value } = await reader.read()
      check()
      if (done) break
      if (!ArrayBuffer.isView(value) || typedArrayBrand.call(value) !== 'Uint8Array'
        || total + value.byteLength > bytes.length) throw unavailable()
      bytes.set(value, total)
      total += value.byteLength
    }
    if (total !== bytes.length) throw unavailable()
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
  const prefix = new TextEncoder().encode(`blob ${bytes.length}\0`)
  const gitBytes = new Uint8Array(prefix.length + bytes.length)
  gitBytes.set(prefix)
  gitBytes.set(bytes, prefix.length)
  const hex = (buffer) => Array.from(new Uint8Array(buffer), (n) => n.toString(16).padStart(2, '0')).join('')
  const [actualSha, actualBlob] = await Promise.all([
    crypto.subtle.digest('SHA-256', bytes), crypto.subtle.digest('SHA-1', gitBytes),
  ])
  check()
  if (hex(actualSha) !== sha256 || hex(actualBlob) !== blob) throw unavailable()
  return { bytes, filename: identity.filename }
}

export async function getToolRemovalAuthority(mock, toolName) {
  const body = await toolManagementPost(mock, '/api/author/removals/authority', { tool_name: toolName })
  const digest = body?.effective_catalog_digest
  if (body?.contract !== 'leaf.customization-removal-authority.v1' || body?.tool_name !== toolName
    || typeof digest !== 'string' || digest.length !== 64 || /[^a-f0-9]/.test(digest)
    || body?.target_row_count !== 1 || body?.target_provenance !== 'tenant_repo'
    || body?.removal_authorized !== true) {
    throw new Error('The tool removal authority could not be verified.')
  }
  return body
}

export async function stageToolRemoval(mock, { toolName, catalogDigest, idempotencyKey }) {
  const body = await toolManagementPost(mock, '/api/author/removals', {
    tool_name: toolName, expected_catalog_digest: catalogDigest, idempotency_key: idempotencyKey,
  })
  if (body?.receipt?.state !== 'staged' || !managementString(body?.receipt?.change_set_id)
    || !managementString(body?.predecessor_change_set_id)
    || body.predecessor_change_set_id === body.receipt.change_set_id) {
    throw new Error('The tool removal receipt could not be verified.')
  }
  return body
}

export async function restoreToolCatalog(mock, { changeSetId, idempotencyKey }) {
  const body = await toolManagementPost(mock, '/api/author/rollback', {
    change_set_id: changeSetId, idempotency_key: idempotencyKey,
  })
  if (body?.change_set_id !== changeSetId || !managementString(body?.catalog_commit)
    || !managementString(body?.catalog_digest)) {
    throw new Error('The catalog restore receipt could not be verified.')
  }
  return body
}

export async function publishStagedAuthor(mock, staged) {
  if (!staged || !staged.receipt) throw new Error('A staged tool is required before publishing.')
  if (mock) {
    await nap(250)
    registerMockCatalogTool(staged.tool)
    return { ...staged, published: true, publication_status: 'published', demo: true, demo_session_only: true }
  }
  if (isBrowserOffline()) throw createOfflineError(OFFLINE_ACTION_REFUSAL)
  const receipt = staged.receipt
  const path = '/api/author/publication-requests'
  const res = await apiFetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tenant-Id': TENANT, ...authHeaders() },
    body: JSON.stringify({ change_set_id: receipt.change_set_id }),
  }, path)
  const body = await res.json().catch(() => null)
  if (!res.ok) throw customizationError('POST', path, res.status, body)
  const publicationStatus = body?.status
  if (!['published', 'awaiting_approval', 'denied'].includes(publicationStatus)) {
    throw new Error('The publication request returned an unknown status. The staged tool was not published.')
  }
  return {
    ...staged,
    ...body,
    published: publicationStatus === 'published',
    publication_status: publicationStatus,
  }
}

// --- Demand capture ------------------------------------------------------
// Public waitlist endpoint. This intentionally bypasses mock mode because it
// records a real request even when the operator surface is otherwise mocked.
export async function submitDemandCapture({ email, interest, org = null }) {
  const path = '/api/demand'
  const res = await apiFetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, interest, org }),
  }, path)
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    const error = new Error(body?.error?.message || 'We could not save your request. Please try again.')
    error.status = res.status
    throw error
  }
  return body
}

// --- Studio support tickets (/api/studio/tickets) ------------------------
const STUDIO_TICKET_STATUSES = Object.freeze([
  'open', 'working', 'submitted', 'ready', 'closed', 'goal', 'planned', 'deferred',
])
const STUDIO_TICKET_REPORT_MAX = 2000
const STUDIO_TICKET_COMMENT_MAX = 1000
const STUDIO_TICKET_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const DXF_SECTION_RE = /(?:^|\r?\n)\s*0\s*\r?\n\s*SECTION\s*\r?\n\s*2\s*\r?\n\s*(?:HEADER|TABLES|BLOCKS|ENTITIES|OBJECTS)\b/i

function containsDrawingPayload(text) {
  if (DXF_SECTION_RE.test(text)) return true
  const trimmed = text.trim()
  if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
    try {
      const parsed = JSON.parse(trimmed)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        const hasEntities = Array.isArray(parsed.entities) || Array.isArray(parsed.intake?.entities)
        const hasDrawingFields = 'layers' in parsed || 'bounds' in parsed || 'drawing_id' in parsed || 'intake' in parsed
        if (hasEntities && hasDrawingFields) return true
      }
    } catch { /* plain text */ }
  }
  return false
}

function assertSafeTicketText(text) {
  const verdict = guardedText(text, { allowSecretOnce: false, credentialMountAvailable: false })
  if (!verdict.ok) throw new SecretRefusedError(verdict.refusal)
  if (containsDrawingPayload(text)) {
    const error = new Error('Remove drawing contents before submitting a support report.')
    error.code = 'drawing_content_refused'
    error.drawingContentRefused = true
    throw error
  }
}

function validateStudioTicket(item) {
  if (!item || typeof item !== 'object' || Array.isArray(item)
    || typeof item.id !== 'string' || !item.id.trim()
    || !STUDIO_TICKET_STATUSES.includes(item.status)
    || typeof item.report !== 'string'
    || !Number.isInteger(item.version) || item.version <= 0
    || typeof item.updated_at !== 'number' || !Number.isFinite(item.updated_at)) {
    throw new Error('Invalid ticket response')
  }
  return {
    id: item.id,
    report: item.report,
    status: item.status,
    version: item.version,
    instructions: typeof item.instructions === 'string' ? item.instructions : '',
    comment: typeof item.comment === 'string' ? item.comment : '',
    updated_at: item.updated_at,
  }
}

export async function listStudioTickets({ signal } = {}) {
  const list = await http('/api/studio/tickets', {
    cache: 'no-store',
    redirect: 'error',
    signal,
  })
  if (!Array.isArray(list)) throw new Error('Invalid ticket list')
  return list.map(validateStudioTicket)
}

export async function createStudioTicket({ requestId, report }, { signal } = {}) {
  if (typeof requestId !== 'string' || !STUDIO_TICKET_UUID_RE.test(requestId)) {
    throw new Error('Invalid ticket request id')
  }
  const trimmed = String(report ?? '').trim()
  if (!trimmed || trimmed.length > STUDIO_TICKET_REPORT_MAX) {
    const error = new Error('Describe the action you took in Leaf Automation Studio, what you expected, and what actually happened.')
    error.status = 422
    throw error
  }
  assertSafeTicketText(trimmed)
  const saved = await http('/api/studio/tickets', {
    method: 'POST',
    cache: 'no-store',
    redirect: 'error',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: requestId, report: trimmed }),
    signal,
  })
  return validateStudioTicket(saved)
}

export async function submitStudioTicketFeedback(ticketId, { version, worked, comment = '' }, { signal } = {}) {
  const id = typeof ticketId === 'string' ? ticketId.trim() : ''
  if (!id || !Number.isInteger(version) || version <= 0 || typeof worked !== 'boolean') {
    throw new Error('Invalid ticket feedback request')
  }
  const trimmedComment = String(comment ?? '').trim()
  if (trimmedComment.length > STUDIO_TICKET_COMMENT_MAX) {
    const error = new Error('Feedback note is too long.')
    error.status = 422
    throw error
  }
  if (trimmedComment) assertSafeTicketText(trimmedComment)
  const saved = await http(`/api/studio/tickets/${encodeURIComponent(id)}/feedback`, {
    method: 'POST',
    cache: 'no-store',
    redirect: 'error',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ version, worked, comment: trimmedComment }),
    signal,
  })
  return validateStudioTicket(saved)
}
