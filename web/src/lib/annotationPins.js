// Pure model, coordinate projection, framing math, and payload helpers for
// shared drawing comment pins (Full Studio COL-02).
//
// Anchors live exclusively in drawing world coordinates (x, y) and optional
// entity handles (never screen pixels) so pins stay locked across pan, zoom,
// and viewport resize.

export const PIN_FILTERS = Object.freeze(['open', 'resolved', 'all'])
export const MAX_PIN_TEXT = 2000
export const MAX_PIN_LABEL = 120
export const MAX_PIN_COORD = 1e15
export const DEFAULT_PIN_PAGE_LIMIT = 50
export const MAX_PIN_PAGE_LIMIT = 100
export const RESOLVE_ROLES = Object.freeze(new Set(['owner', 'editor']))
export const READ_ONLY_COMMENT_ROLES = Object.freeze(new Set(['reviewer', 'read_only', 'read-only']))

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const HEX_HANDLE_RE = /^[0-9A-F]{1,16}$/
const CURSOR_RE = /^[0-9]{1,7}$/

export const ANNOTATION_PIN_REASONS = Object.freeze({
  noDrawing: 'Open a project drawing before placing a comment pin.',
  noSelectedObject: 'Select an object on the drawing to pin a comment to it.',
  objectUnindexed: 'The selected object has no drawing bounds available yet.',
  invalidPoint: 'Click inside the drawing canvas to choose a valid drawing coordinate.',
  emptyBody: 'Enter a comment before posting.',
  bodyTooLong: `Comment must be ${MAX_PIN_TEXT} characters or fewer.`,
})

export function isUuid(value) {
  return typeof value === 'string' && UUID_RE.test(value.trim())
}

export function isValidCommentScope(scope) {
  if (!scope || typeof scope !== 'object') return false
  if (!isUuid(scope.projectId) || !isUuid(scope.drawingId)) return false
  if (scope.orgId != null && scope.orgId !== '' && !isUuid(scope.orgId)) return false
  return true
}

export function commentScopeKey(scope) {
  if (!isValidCommentScope(scope)) return null
  const org = scope.orgId ? String(scope.orgId).trim().toLowerCase() : ''
  const project = String(scope.projectId).trim().toLowerCase()
  const drawing = String(scope.drawingId).trim().toLowerCase()
  return `${org}:${project}:${drawing}`
}

export function isValidCursor(cursor) {
  return typeof cursor === 'string' && CURSOR_RE.test(cursor)
}

export function normalizeHandle(handle) {
  if (handle == null) return null
  const text = String(handle).trim().replace(/^0x/i, '').toUpperCase()
  return HEX_HANDLE_RE.test(text) ? text : null
}

export function isFiniteCoord(value) {
  return typeof value === 'number' && Number.isFinite(value) && Math.abs(value) <= MAX_PIN_COORD
}

export function isFinitePoint(point) {
  return !!point && isFiniteCoord(point.x) && isFiniteCoord(point.y)
}

export function validBounds(bounds) {
  return !!bounds
    && [bounds.minX, bounds.minY, bounds.maxX, bounds.maxY].every(isFiniteCoord)
    && bounds.minX <= bounds.maxX
    && bounds.minY <= bounds.maxY
}

export function validateCommentBody(value) {
  if (typeof value !== 'string') return { ok: false, reason: ANNOTATION_PIN_REASONS.emptyBody }
  const text = value.trim()
  if (!text) return { ok: false, reason: ANNOTATION_PIN_REASONS.emptyBody }
  if (text.includes('\u0000')) return { ok: false, reason: 'Comment text contains unsupported control characters.' }
  if (text.length > MAX_PIN_TEXT) return { ok: false, reason: ANNOTATION_PIN_REASONS.bodyTooLong }
  return { ok: true, text }
}

/**
 * Build a wire anchor payload strictly matching server/routers/drawing_comments.py
 * AnchorIn (extra="forbid") and platform/drawing_comments.py clean_anchor.
 */
export function buildAnchorPayload(anchor) {
  if (!anchor || typeof anchor !== 'object') {
    return { ok: false, reason: ANNOTATION_PIN_REASONS.invalidPoint }
  }
  const x = Number(anchor.x)
  const y = Number(anchor.y)
  if (!isFiniteCoord(x) || !isFiniteCoord(y)) {
    return { ok: false, reason: ANNOTATION_PIN_REASONS.invalidPoint }
  }
  if (anchor.kind === 'object') {
    const handle = normalizeHandle(anchor.handle)
    if (!handle) {
      return { ok: false, reason: ANNOTATION_PIN_REASONS.noSelectedObject }
    }
    let label = null
    if (typeof anchor.label === 'string') {
      const cleaned = anchor.label.replace(/\u0000/g, '').trim().slice(0, MAX_PIN_LABEL)
      label = cleaned || null
    }
    return {
      ok: true,
      anchor: {
        kind: 'object',
        handle,
        x,
        y,
        label,
      },
    }
  }
  if (anchor.kind === 'point') {
    return {
      ok: true,
      anchor: {
        kind: 'point',
        handle: null,
        x,
        y,
        label: null,
      },
    }
  }
  return { ok: false, reason: ANNOTATION_PIN_REASONS.invalidPoint }
}

/**
 * Determine whether a known project role can resolve or reopen pins.
 * Returns true for owner/editor, false for reviewer/read_only, and null when
 * the role is unknown. The server remains the final authority.
 */
export function canRoleResolvePins(role) {
  if (typeof role !== 'string' || !role.trim()) return null
  const normalized = role.trim().toLowerCase()
  if (RESOLVE_ROLES.has(normalized)) return true
  if (READ_ONLY_COMMENT_ROLES.has(normalized)) return false
  return null
}

export function formatDrawingCoord(value) {
  if (!Number.isFinite(value)) return '0.00'
  const fixed = value.toFixed(2)
  return fixed === '-0.00' ? '0.00' : fixed
}

/**
 * Resolve a drawing object handle to a world-coordinate anchor using the live
 * drawingObjectIndex. Returns null when the handle or its bounds are absent.
 */
export function resolveObjectAnchor(objectIndex, handle) {
  const norm = normalizeHandle(handle)
  if (!norm || !objectIndex?.byHandle) return null
  const record = objectIndex.byHandle.get(norm)
  if (!record || !validBounds(record.bounds)) return null
  const { minX, minY, maxX, maxY } = record.bounds
  const rawLabel = typeof record.name === 'string' ? record.name.replace(/\u0000/g, '').trim().slice(0, MAX_PIN_LABEL) : ''
  return {
    kind: 'object',
    handle: norm,
    x: (minX + maxX) / 2,
    y: (minY + maxY) / 2,
    bounds: { minX, minY, maxX, maxY },
    label: rawLabel || null,
  }
}

/**
 * Resolve a pin's live drawing-space position. Object-pinned annotations track
 * the live object bounds when present and fall back to their stored drawing
 * coordinates if the handle is absent from the current index.
 */
export function resolvePinPosition(pin, objectIndex = null) {
  if (!pin?.anchor) return null
  if (pin.anchor.kind === 'object' && pin.anchor.handle) {
    const live = resolveObjectAnchor(objectIndex, pin.anchor.handle)
    if (live) {
      return { x: live.x, y: live.y, bounds: live.bounds, live: true }
    }
  }
  if (!isFinitePoint(pin.anchor)) return null
  return {
    x: pin.anchor.x,
    y: pin.anchor.y,
    bounds: null,
    live: pin.anchor.kind === 'point',
  }
}

/**
 * Compute non-degenerate world bounds to pass to Viewer.frame(bounds, share).
 * Viewer's safeFitFrustum rejects zero-area bounds (w === 0 && h === 0), so
 * point pins and single-point objects expand to a view-proportioned window.
 */
export function pinFrameBounds(pin, objectIndex = null, pose = null) {
  const resolved = resolvePinPosition(pin, objectIndex)
  if (!resolved) return null
  const { x, y, bounds } = resolved
  if (bounds && (bounds.maxX > bounds.minX || bounds.maxY > bounds.minY)) {
    return { ...bounds }
  }
  const wpp = Number.isFinite(pose?.worldPerPixel) && pose.worldPerPixel > 0 ? pose.worldPerPixel : 0
  const half = Math.max(wpp * 140, 1)
  return {
    minX: x - half,
    minY: y - half,
    maxX: x + half,
    maxY: y + half,
  }
}

/**
 * Project a pin's drawing coordinates onto an overlay container using
 * Viewer.project(wx, wy). Returns overlay-local CSS pixel coordinates and
 * visibility inside the container bounds.
 */
export function projectPinToOverlay(pin, objectIndex, viewer, overlayRect) {
  if (!viewer || typeof viewer.project !== 'function' || !overlayRect) return null
  if (!(overlayRect.width > 0 && overlayRect.height > 0)) return null
  const resolved = resolvePinPosition(pin, objectIndex)
  if (!resolved) return null
  const client = viewer.project(resolved.x, resolved.y)
  if (!client || !Number.isFinite(client.x) || !Number.isFinite(client.y)) return null
  const left = client.x - overlayRect.left
  const top = client.y - overlayRect.top
  const margin = 24
  const visible = left >= -margin
    && left <= overlayRect.width + margin
    && top >= -margin
    && top <= overlayRect.height + margin
  return {
    left,
    top,
    visible,
    worldX: resolved.x,
    worldY: resolved.y,
  }
}

export function normalizeReply(raw) {
  if (!raw || typeof raw !== 'object') return null
  if (typeof raw.id !== 'string' || !raw.id) return null
  if (typeof raw.body !== 'string' || !raw.body.trim()) return null
  return {
    id: raw.id,
    body: raw.body,
    author: typeof raw.author === 'string' && raw.author.trim() ? raw.author : 'Project member',
    authorId: typeof raw.authorId === 'string' ? raw.authorId : null,
    mine: raw.mine === true,
    createdAt: typeof raw.createdAt === 'string' ? raw.createdAt : '',
  }
}

export function normalizePin(raw) {
  if (!raw || typeof raw !== 'object') return null
  if (typeof raw.id !== 'string' || !raw.id) return null
  if (typeof raw.body !== 'string' || !raw.body.trim()) return null
  if (!raw.anchor || typeof raw.anchor !== 'object') return null
  const x = Number(raw.anchor.x)
  const y = Number(raw.anchor.y)
  if (!isFiniteCoord(x) || !isFiniteCoord(y)) return null
  const handle = raw.anchor.kind === 'object' ? normalizeHandle(raw.anchor.handle) : null
  const kind = raw.anchor.kind === 'object' && handle ? 'object' : 'point'
  const status = raw.status === 'resolved' ? 'resolved' : 'open'
  const number = Number.isInteger(raw.number) && raw.number > 0 ? raw.number : 1
  const replies = Array.isArray(raw.replies) ? raw.replies.map(normalizeReply).filter(Boolean) : []
  return {
    id: raw.id,
    number,
    status,
    anchor: {
      kind,
      handle,
      x,
      y,
      label: kind === 'object' && typeof raw.anchor.label === 'string' && raw.anchor.label.trim()
        ? raw.anchor.label.trim().slice(0, MAX_PIN_LABEL)
        : null,
    },
    body: raw.body,
    author: typeof raw.author === 'string' && raw.author.trim() ? raw.author : 'Project member',
    authorId: typeof raw.authorId === 'string' ? raw.authorId : null,
    mine: raw.mine === true,
    createdAt: typeof raw.createdAt === 'string' ? raw.createdAt : '',
    updatedAt: typeof raw.updatedAt === 'string' ? raw.updatedAt : '',
    resolvedAt: status === 'resolved' && typeof raw.resolvedAt === 'string' ? raw.resolvedAt : null,
    resolvedBy: status === 'resolved' && typeof raw.resolvedBy === 'string' ? raw.resolvedBy : null,
    replies,
  }
}

export function normalizePinCounts(raw, fallbackPins = []) {
  if (raw && typeof raw === 'object') {
    const open = Number.isInteger(raw.open) && raw.open >= 0 ? raw.open : 0
    const resolved = Number.isInteger(raw.resolved) && raw.resolved >= 0 ? raw.resolved : 0
    const all = Number.isInteger(raw.all) && raw.all >= 0 ? raw.all : open + resolved
    return { open, resolved, all }
  }
  let open = 0
  let resolved = 0
  for (const pin of Array.isArray(fallbackPins) ? fallbackPins : []) {
    if (pin?.status === 'resolved') resolved += 1
    else open += 1
  }
  return { open, resolved, all: open + resolved }
}

export function normalizePinListResponse(raw) {
  if (!raw || typeof raw !== 'object' || !Array.isArray(raw.pins)) return null
  const pins = raw.pins.map(normalizePin).filter(Boolean)
  const filter = PIN_FILTERS.includes(raw.filter) ? raw.filter : 'open'
  const nextCursor = typeof raw.next_cursor === 'string' && isValidCursor(raw.next_cursor)
    ? raw.next_cursor
    : null
  return {
    pins,
    nextCursor,
    counts: normalizePinCounts(raw.counts, pins),
    filter,
  }
}

export function filterPins(pins, filter = 'open') {
  const list = Array.isArray(pins) ? pins : []
  if (filter === 'open') return list.filter((pin) => pin.status !== 'resolved')
  if (filter === 'resolved') return list.filter((pin) => pin.status === 'resolved')
  return list
}

export function upsertPinSorted(pins, pin) {
  const list = Array.isArray(pins) ? pins : []
  const exists = list.some((item) => item.id === pin.id)
  const next = exists
    ? list.map((item) => (item.id === pin.id ? pin : item))
    : [...list, pin]
  return next.sort((a, b) => a.number - b.number)
}

export function mergePinsById(existing, incoming) {
  const map = new Map()
  for (const pin of Array.isArray(existing) ? existing : []) map.set(pin.id, pin)
  for (const pin of Array.isArray(incoming) ? incoming : []) map.set(pin.id, pin)
  return [...map.values()].sort((a, b) => a.number - b.number)
}

export function removePinById(pins, pinId) {
  return (Array.isArray(pins) ? pins : []).filter((pin) => pin.id !== pinId)
}

export function removeReplyById(pins, pinId, replyId) {
  return (Array.isArray(pins) ? pins : []).map((pin) => {
    if (pin.id !== pinId) return pin
    return {
      ...pin,
      replies: (Array.isArray(pin.replies) ? pin.replies : []).filter((reply) => reply.id !== replyId),
    }
  })
}

export function adjustCountsForCreate(counts) {
  const open = (counts?.open || 0) + 1
  const resolved = counts?.resolved || 0
  return { open, resolved, all: open + resolved }
}

export function adjustCountsForStatus(counts, prevStatus, nextStatus) {
  if (!prevStatus || prevStatus === nextStatus) return counts
  let open = counts?.open || 0
  let resolved = counts?.resolved || 0
  if (prevStatus === 'open' && nextStatus === 'resolved') {
    open = Math.max(0, open - 1)
    resolved += 1
  } else if (prevStatus === 'resolved' && nextStatus === 'open') {
    resolved = Math.max(0, resolved - 1)
    open += 1
  }
  return { open, resolved, all: open + resolved }
}

export function adjustCountsForDelete(counts, status) {
  let open = counts?.open || 0
  let resolved = counts?.resolved || 0
  if (status === 'resolved') resolved = Math.max(0, resolved - 1)
  else open = Math.max(0, open - 1)
  return { open, resolved, all: open + resolved }
}

export function describePinAnchor(pin, objectIndex = null) {
  const pos = resolvePinPosition(pin, objectIndex)
  const coords = pos ? `${formatDrawingCoord(pos.x)}, ${formatDrawingCoord(pos.y)}` : 'unknown coordinates'
  if (pin?.anchor?.kind === 'object' && pin.anchor.handle) {
    const label = pin.anchor.label ? `${pin.anchor.label} ` : ''
    return `${label}Handle ${pin.anchor.handle} (${coords})`
  }
  return `Point (${coords})`
}
