/**
 * One-use view-record handoff from Studio Lite to Leaf Automation Full Studio (#4566).
 *
 * Studio Lite navigates the current tab to `/open?view=<43-char-token>` (or `?record=<token>`).
 * We capture and strip the token at boot into sessionStorage so it:
 *   1. Never leaks into browser history, Referer headers, or urlState's malformed-param sweep.
 *   2. Survives a same-tab Auth0 redirect sign-in on the Full Studio origin.
 *   3. Redeems once via POST /api/view-records/redeem and opens strictly in read-only Review mode.
 */
import { authHeaders, config, noteUnauthorized } from '../api.js'

export const VIEW_RECORD_TOKEN_RE = /^[A-Za-z0-9_-]{43}$/
export const PENDING_VIEW_RECORD_KEY = 'leaf_studio_pending_view_record_v1'
const ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function isViewRecordToken(value) {
  return typeof value === 'string' && VIEW_RECORD_TOKEN_RE.test(value)
}

/** Extract a 43-char view-record token from `?view=` or `?record=` without touching route views like `?view=cad`. */
export function readViewRecordTokenFromSearch(search) {
  if (typeof search !== 'string' || !search) return null
  try {
    const params = new URLSearchParams(search)
    for (const key of ['view', 'record']) {
      const value = params.get(key)
      if (isViewRecordToken(value)) return value
    }
  } catch { /* ignore malformed search */ }
  return null
}

export function isViewRecordEntry(search, pathname = '') {
  if (pathname === '/open' || pathname === '/open/') return true
  return readViewRecordTokenFromSearch(search) !== null
}

export function peekPendingViewRecordToken(storage = typeof sessionStorage === 'undefined' ? null : sessionStorage) {
  try {
    const raw = storage?.getItem?.(PENDING_VIEW_RECORD_KEY)
    return isViewRecordToken(raw) ? raw : null
  } catch {
    return null
  }
}

export function storePendingViewRecordToken(token, storage = typeof sessionStorage === 'undefined' ? null : sessionStorage) {
  if (!isViewRecordToken(token)) return false
  try {
    storage?.setItem?.(PENDING_VIEW_RECORD_KEY, token)
    return true
  } catch {
    return false
  }
}

export function clearPendingViewRecordToken(storage = typeof sessionStorage === 'undefined' ? null : sessionStorage) {
  try {
    storage?.removeItem?.(PENDING_VIEW_RECORD_KEY)
  } catch { /* best effort */ }
}

/**
 * Capture a one-use view-record token from the boot URL into sessionStorage
 * and scrub it from window.location via replaceState.
 */
export function captureViewRecordToken(
  win = typeof window === 'undefined' ? null : window,
  storage = typeof sessionStorage === 'undefined' ? null : sessionStorage,
) {
  if (!win?.location) return null
  const token = readViewRecordTokenFromSearch(win.location.search)
  if (!token) return peekPendingViewRecordToken(storage)
  storePendingViewRecordToken(token, storage)
  try {
    const url = new URL(win.location.href)
    if (isViewRecordToken(url.searchParams.get('view'))) url.searchParams.delete('view')
    if (isViewRecordToken(url.searchParams.get('record'))) url.searchParams.delete('record')
    if (url.pathname === '/' || url.pathname === '/open' || url.pathname === '/open/') url.pathname = '/app'
    win.history?.replaceState?.(win.history.state, '', `${url.pathname}${url.search}${url.hash}`)
  } catch { /* keep token captured even if history API is restricted */ }
  return token
}

function normalizeCamera(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const out = {}
  for (const [key, value] of Object.entries(raw)) {
    if (typeof value === 'number' && Number.isFinite(value)) out[key] = value
  }
  return Object.keys(out).length ? out : null
}

/** Validate and normalize the server response from POST /api/view-records/redeem. */
export function parseRedeemedViewRecord(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const projectId = typeof raw.project_id === 'string' && UUID_RE.test(raw.project_id) ? raw.project_id : null
  if (!projectId) return null
  const drawingId = typeof raw.drawing_id === 'string' && ID_RE.test(raw.drawing_id) ? raw.drawing_id : null
  const versionId = typeof raw.version_id === 'string' && ID_RE.test(raw.version_id) ? raw.version_id : null
  const mode = raw.view?.mode === '3d' ? '3d' : '2d'
  const camera = normalizeCamera(raw.view?.camera)
  return {
    projectId,
    drawingId,
    versionId,
    view: { mode, ...(camera ? { camera } : {}) },
    // Decision 8: handoffs always open strictly in read-only Review mode.
    openMode: 'review',
  }
}

/** Convert a redeemed camera payload into a Viewer.setView pose when finite coordinates or zoom are present. */
export function viewRecordCameraPose(camera) {
  if (!camera || typeof camera !== 'object') return null
  const x = camera.x ?? camera.cx ?? camera.targetX ?? camera.target_x
  const y = camera.y ?? camera.cy ?? camera.targetY ?? camera.target_y
  const zoom = camera.zoom ?? camera.z
  const pose = {}
  if (typeof x === 'number' && Number.isFinite(x) && typeof y === 'number' && Number.isFinite(y)) {
    pose.center = { x, y }
  }
  if (typeof zoom === 'number' && Number.isFinite(zoom) && zoom > 0) {
    pose.zoom = zoom
  }
  return Object.keys(pose).length ? pose : null
}

/** Redeem a one-use view-record token on the server. */
export async function redeemViewRecord(token, {
  signal,
  fetchImpl = fetch,
  apiBase = config.apiBase,
  headers = authHeaders(),
} = {}) {
  if (!isViewRecordToken(token)) return { ok: false, status: 400, reason: 'invalid' }
  const path = '/api/view-records/redeem'
  const response = await fetchImpl(`${apiBase}${path}`, {
    method: 'POST',
    headers: { ...headers, 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
    cache: 'no-store',
    redirect: 'error',
    signal,
  })
  if (signal?.aborted) throw signal.reason
  if (!response.ok) {
    noteUnauthorized(response, path, headers.Authorization)
    if (response.status === 401) return { ok: false, status: 401, reason: 'auth_required' }
    if (response.status === 410) return { ok: false, status: 410, reason: 'expired_or_used' }
    if (response.status === 404) return { ok: false, status: 404, reason: 'not_found' }
    return { ok: false, status: response.status, reason: 'unavailable' }
  }
  const payload = await response.json().catch(() => null)
  const record = parseRedeemedViewRecord(payload)
  if (!record) return { ok: false, status: 502, reason: 'invalid_payload' }
  return { ok: true, status: 200, record }
}

const inFlightRedemptions = new Map()

/**
 * Single-flight wrapper around redeemViewRecord so React StrictMode double-mounts
 * never issue two POSTs for a one-use token. Clears cache on 401 so post-login
 * redemption can retry.
 */
export function redeemViewRecordOnce(token, options = {}) {
  if (!isViewRecordToken(token)) return Promise.resolve({ ok: false, status: 400, reason: 'invalid' })
  if (inFlightRedemptions.has(token)) return inFlightRedemptions.get(token)
  const { signal: _ignoredSignal, ...rest } = options
  const promise = redeemViewRecord(token, rest).then((result) => {
    if (result.status === 401) inFlightRedemptions.delete(token)
    return result
  }).catch((error) => {
    inFlightRedemptions.delete(token)
    throw error
  })
  inFlightRedemptions.set(token, promise)
  return promise
}

export function resetViewRecordRedemptionCache() {
  inFlightRedemptions.clear()
}
