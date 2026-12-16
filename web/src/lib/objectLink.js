// FIL-08 helper module: composes lib/urlState.js with project and drawing
// query parameters to format, parse, and resolve shareable object/view links.
import { validObjectBounds } from './drawingObjectIndex.js'
import { selectEntity } from './selectEntity.js'
import {
  buildViewSearch,
  formatCamParam,
  isViewParamValue,
  readViewParam,
} from './urlState.js'

export const MISSING_OBJECT_MESSAGE = 'That object is no longer in this drawing'

const TRANSIENT_AUTH_KEYS = new Set(['code', 'state', 'error', 'error_description'])
const SAFE_ID = /^[^\s\u0000-\u001f]{1,256}$/

function normalizeHandle(value) {
  return String(value ?? '').replace(/^0x/i, '').toUpperCase()
}

function segmentKey(segment) {
  const at = segment.indexOf('=')
  const raw = at === -1 ? segment : segment.slice(0, at)
  try { return decodeURIComponent(raw.replace(/\+/g, ' ')) } catch { return raw }
}

function segmentValue(segment) {
  const at = segment.indexOf('=')
  if (at === -1) return ''
  const raw = segment.slice(at + 1)
  try { return decodeURIComponent(raw.replace(/\+/g, ' ')) } catch { return null }
}

function readRawParam(key, search) {
  if (typeof search !== 'string') return null
  const body = search.startsWith('?') ? search.slice(1) : search
  if (!body) return null
  for (const segment of body.split('&')) {
    if (segmentKey(segment) !== key) continue
    const value = segmentValue(segment)
    if (typeof value !== 'string') return null
    const trimmed = value.trim()
    return trimmed && SAFE_ID.test(trimmed) ? trimmed : null
  }
  return null
}

function patchRawSearch(search, updates) {
  const body = typeof search === 'string' && search.startsWith('?') ? search.slice(1) : String(search || '')
  let parts = body === '' ? [] : body.split('&').filter((segment) => !TRANSIENT_AUTH_KEYS.has(segmentKey(segment)))
  for (const [key, value] of Object.entries(updates)) {
    if (value === undefined) continue
    const cleaned = typeof value === 'string' ? value.trim() : ''
    const valid = cleaned && SAFE_ID.test(cleaned) ? cleaned : null
    const next = []
    let placed = false
    for (const segment of parts) {
      if (segmentKey(segment) !== key) { next.push(segment); continue }
      if (valid == null || placed) continue
      next.push(`${key}=${encodeURIComponent(valid)}`)
      placed = true
    }
    if (valid != null && !placed) next.push(`${key}=${encodeURIComponent(valid)}`)
    parts = next
  }
  return parts.length ? `?${parts.join('&')}` : ''
}

/**
 * Parse a shareable object/view link search string.
 * Composes urlState.js for `object` and `cam` while reading `project` and `drawing`.
 */
export function parseObjectLink(search = typeof window === 'undefined' ? '' : window.location.search) {
  return {
    projectId: readRawParam('project', search),
    drawingId: readRawParam('drawing', search),
    objectHandle: readViewParam('object', search),
    cam: readViewParam('cam', search),
  }
}

/**
 * Format a shareable URL that opens a project at a drawing, optional object
 * handle, and view. Uses urlState.js (`buildViewSearch` and `formatCamParam`)
 * for view parameters while preserving non-transient query parameters.
 */
export function formatObjectLink({
  href,
  origin,
  pathname,
  search,
  projectId,
  drawingId,
  objectHandle,
  pose,
  cam,
  surface,
} = {}) {
  let baseOrigin = origin
  let basePath = pathname
  let baseSearch = search
  const fallbackHref = typeof window !== 'undefined' && window.location?.href
    ? window.location.href
    : 'http://localhost/app'
  try {
    const parsed = new URL(href || fallbackHref)
    if (baseOrigin === undefined) baseOrigin = parsed.origin
    if (basePath === undefined) basePath = parsed.pathname
    if (baseSearch === undefined) baseSearch = parsed.search
  } catch {
    if (baseOrigin === undefined) baseOrigin = ''
    if (basePath === undefined) basePath = '/app'
    if (baseSearch === undefined) baseSearch = ''
  }
  const resolvedPath = !basePath || basePath === '/' ? '/app' : basePath

  let nextSearch = patchRawSearch(baseSearch, {
    project: projectId,
    drawing: drawingId,
    surface,
  })

  const viewPatch = {}
  if (objectHandle !== undefined) {
    const token = objectHandle == null ? null : String(objectHandle).trim()
    const validObject = token && isViewParamValue('object', token) ? token : null
    viewPatch.object = validObject
    if (validObject) viewPatch.sel = null
  }
  if (cam !== undefined || pose !== undefined) {
    const resolvedCam = typeof cam === 'string' && isViewParamValue('cam', cam)
      ? cam
      : pose != null
        ? formatCamParam(pose)
        : null
    viewPatch.cam = resolvedCam
  }
  if (Object.keys(viewPatch).length > 0) {
    const built = buildViewSearch(nextSearch, viewPatch)
    if (built !== null) nextSearch = built
  }
  return `${baseOrigin}${resolvedPath}${nextSearch}`
}

function padBounds(bounds) {
  if (!validObjectBounds(bounds)) return null
  let { minX, minY, maxX, maxY } = bounds
  if (maxX - minX <= 0) { minX -= 0.5; maxX += 0.5 }
  if (maxY - minY <= 0) { minY -= 0.5; maxY += 0.5 }
  return { minX, minY, maxX, maxY }
}

function boundsFromEntity(entity) {
  if (!entity || typeof entity !== 'object') return null
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  const grow = (pt) => {
    if (!pt) return
    const x = Array.isArray(pt) ? pt[0] : pt.x
    const y = Array.isArray(pt) ? pt[1] : pt.y
    if (!Number.isFinite(x) || !Number.isFinite(y)) return
    if (x < minX) minX = x
    if (x > maxX) maxX = x
    if (y < minY) minY = y
    if (y > maxY) maxY = y
  }
  if (Array.isArray(entity.pts)) {
    for (const pt of entity.pts) grow(pt)
  }
  if (Array.isArray(entity.c) && Number.isFinite(entity.c[0]) && Number.isFinite(entity.c[1])
    && Number.isFinite(entity.r) && entity.r > 0) {
    grow([entity.c[0] - entity.r, entity.c[1] - entity.r])
    grow([entity.c[0] + entity.r, entity.c[1] + entity.r])
  }
  for (const key of ['pt', 'p1', 'p2', 'p3', 'p4']) grow(entity[key])
  if (!Number.isFinite(minX) || !Number.isFinite(minY)) return null
  return padBounds({ minX, minY, maxX, maxY })
}

function findIntakeEntity(intake, rawHandle) {
  const targetNorm = normalizeHandle(rawHandle)
  const collections = ['polylines', 'inserts', 'faces3d', 'circles', 'arcs']
  for (const key of collections) {
    const items = Array.isArray(intake?.[key]) ? intake[key] : []
    const exact = items.find((item) => item && item.handle === rawHandle)
    if (exact) return exact
  }
  for (const key of collections) {
    const items = Array.isArray(intake?.[key]) ? intake[key] : []
    const normalized = items.find((item) => item && normalizeHandle(item.handle) === targetNorm)
    if (normalized) return normalized
  }
  return null
}

/**
 * Resolve a handle from `?object=<handle>` against the loaded drawing intake
 * and optional object index. Returns `{ handle, bounds }` when present, or
 * null when the object is missing or deleted.
 */
export function resolveObjectInDrawing(intake, objectIndex, rawHandle) {
  if (!intake || typeof rawHandle !== 'string' || !rawHandle.trim()) return null
  const handle = rawHandle.trim()
  const direct = selectEntity(intake, handle)
  const entity = findIntakeEntity(intake, direct ? direct.handle : handle)
  const indexed = objectIndex?.byHandle?.get(normalizeHandle(entity?.handle ?? handle)) || null
  if (!direct && !entity && !indexed) return null
  const canonicalHandle = entity?.handle ?? direct?.handle ?? indexed?.handles?.[0] ?? handle
  const bounds = padBounds(indexed?.bounds) || boundsFromEntity(entity)
  return { handle: canonicalHandle, bounds }
}

/**
 * Write text to the browser clipboard. Resolves to true only after the write
 * settles cleanly; resolves to false when unavailable or blocked.
 */
export async function copyTextToClipboard(text) {
  if (typeof text !== 'string' || typeof navigator === 'undefined'
    || typeof navigator.clipboard?.writeText !== 'function') {
    return false
  }
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}
