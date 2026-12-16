// S24 (A14) + NAV-04: the URL keeps the studio's route (project, drawing,
// view) and view refinements (tool, drawer, sel, cam) across reload, Back,
// Forward, and new-tab navigation.
//
// Route keys: `project` (projectId), `drawing` (drawingId), `surface` and
// `view` (studio surface or project board pane).
// View refinement keys (fork F-studio-rollback-storage): `tool` (the opened
// catalog tool), `drawer` (the open drawer), `sel` (the operator's own
// selection) and `cam` (the camera view: a `focus` preset or a `x,y,zoom`
// pose). Every other search key survives every write BYTE FOR BYTE: the boot
// flags (?demo= including demo=off, ?fixture= ?ops= ?dev= ?proof=), and the
// Auth0 callback (?code=&state=). The search is edited as raw `&` segments,
// never round-tripped through URLSearchParams, because that re-encodes values
// (`%2F` and `+` come back different). The pathname and hash are kept as-is.
//
// Writes (fork A14-replace-vs-push + NAV-04): `push` on user navigation
// (opening/closing a project, switching drawings, switching views/panes,
// opening a drawer or tool), `replace` on refinements (selection, camera,
// closing a drawer/tool, automatic default drawing hydration, dropping
// malformed params). Unknown or malformed params are dropped and never thrown.

import { useCallback, useEffect, useLayoutEffect, useRef, useSyncExternalStore } from 'react'

// A completion belongs to one request in one mounted navigation scope.
export function useAsyncScope(keys = []) {
  const scope = useRef(null)
  useLayoutEffect(() => {
    scope.current = {}
    const retire = () => { scope.current = {} }
    window.addEventListener('popstate', retire)
    window.addEventListener('leaf:navigate', retire)
    return () => {
      scope.current = null
      window.removeEventListener('popstate', retire)
      window.removeEventListener('leaf:navigate', retire)
    }
  }, keys) // The caller supplies a fixed-length list of scope values.
  return useCallback(() => {
    const captured = scope.current
    const request = {}
    if (captured) captured.request = request
    return () => captured !== null && scope.current === captured && captured.request === request
  }, [])
}

export const VIEW_PARAM_KEYS = Object.freeze(['tool', 'drawer', 'sel', 'cam', 'object'])
// The drawers a URL may name: App's studio drawers plus the session/account
// Details drawer. A run's provenance drawer is per-result, so never addressable.
export const VIEW_DRAWERS = Object.freeze(['nav', 'jobs', 'result', 'plan', 'details'])
export const VIEW_PARAM_EVENT = 'leaf:view-params'
export const CAM_FOCUS = 'focus'
// Camera writes trail the last camera move by this long (one replaceState per
// settled view, far under every browser's history rate limit).
export const CAM_WRITE_DELAY_MS = 400
// Frames to wait for a lazily mounted viewer before giving up on the camera.
const CAM_ATTACH_FRAMES = 600

const NAV_EVENT = 'leaf:navigate' // router.js navigate(): the path moved, the search did not
// URL-safe tokens only, so a written value is never percent-encoded and a
// read value never needs decoding to compare.
const TOKEN = /^[A-Za-z0-9_.:-]{1,128}$/
const CAM_POSE = /^(-?\d{1,12}(?:\.\d{1,6})?),(-?\d{1,12}(?:\.\d{1,6})?),(\d{1,9}(?:\.\d{1,12})?)$/

/** Whether `value` is in `key`'s grammar. Unknown keys are never valid. */
export function isViewParamValue(key, value) {
  if (typeof value !== 'string') return false
  switch (key) {
    case 'tool':
    case 'sel':
    case 'object':
      return TOKEN.test(value)
    case 'drawer':
      return VIEW_DRAWERS.includes(value)
    case 'cam':
      return value === CAM_FOCUS || parseCamParam(value) !== null
    default:
      return false
  }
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

/** The validated value of one view key in `search`, or null (absent, unknown key, or out of grammar). */
export function readViewParam(key, search = typeof window === 'undefined' ? '' : window.location.search) {
  if (!VIEW_PARAM_KEYS.includes(key) || typeof search !== 'string') return null
  const body = search.startsWith('?') ? search.slice(1) : search
  if (body === '') return null
  for (const segment of body.split('&')) {
    if (segmentKey(segment) !== key) continue
    const value = segmentValue(segment)
    return isViewParamValue(key, value) ? value : null
  }
  return null
}

/**
 * The search string with `patch` applied, or null when the patch is refused.
 * A patch value of null or undefined removes the key; a string sets it in
 * place (first occurrence, duplicates dropped) or appends it. Every segment
 * that is not one of the patched keys is copied untouched, in order. An
 * unchanged result returns the input string itself.
 */
export function buildViewSearch(search, patch) {
  if (typeof search !== 'string' || !patch || typeof patch !== 'object' || Array.isArray(patch)) return null
  const entries = Object.entries(patch)
  if (entries.length === 0) return search
  for (const [key, value] of entries) {
    if (!VIEW_PARAM_KEYS.includes(key)) return null
    if (value != null && !isViewParamValue(key, value)) return null
  }
  const body = search.startsWith('?') ? search.slice(1) : search
  let parts = body === '' ? [] : body.split('&')
  let changed = false
  for (const [key, value] of entries) {
    const next = []
    let placed = false
    for (const segment of parts) {
      if (segmentKey(segment) !== key) { next.push(segment); continue }
      if (value == null || placed) { changed = true; continue }
      const written = `${key}=${value}`
      if (written !== segment) changed = true
      next.push(written)
      placed = true
    }
    if (value != null && !placed) { next.push(`${key}=${value}`); changed = true }
    parts = next
  }
  if (!changed) return search
  return parts.length ? `?${parts.join('&')}` : ''
}

/**
 * Apply `patch` to the live URL. `mode` is 'replace' (interacting) or 'push'
 * (a commit). Returns true when the URL holds the patch afterwards (written,
 * or already current), false when refused or the history call threw.
 */
export function writeViewParams(patch, { mode = 'replace' } = {}) {
  if (typeof window === 'undefined' || (mode !== 'replace' && mode !== 'push')) return false
  const { pathname, search, hash } = window.location
  const next = buildViewSearch(search, patch)
  if (next === null) return false
  if (next === search) return true
  const url = `${pathname}${next}${hash}`
  try {
    if (mode === 'push') window.history.pushState({}, '', url)
    else window.history.replaceState(window.history.state, '', url)
  } catch {
    return false
  }
  window.dispatchEvent(new Event(VIEW_PARAM_EVENT))
  return true
}

function subscribe(onChange) {
  window.addEventListener('popstate', onChange)
  window.addEventListener(VIEW_PARAM_EVENT, onChange)
  window.addEventListener(NAV_EVENT, onChange)
  return () => {
    window.removeEventListener('popstate', onChange)
    window.removeEventListener(VIEW_PARAM_EVENT, onChange)
    window.removeEventListener(NAV_EVENT, onChange)
  }
}

/** The live value of one view key; re-renders on popstate (Back/Forward) and on every write. */
export function useViewParam(key) {
  return useSyncExternalStore(subscribe, () => readViewParam(key), () => null)
}

/** A commit opens (push); clearing the key is a close (replace). */
export function pushOnOpen(_previous, next) {
  return next == null ? 'replace' : 'push'
}

/**
 * Seat one surface state on one view key, both ways.
 *
 *  - URL -> state: once `ready` (and `enabled`), and again on every Back or
 *    Forward, a URL value that differs from `value` goes to `onRestore(url)`.
 *    `onRestore` returns false to refuse (a tool no longer in the catalog);
 *    the key is then cleared with a replace so no stale param outlives it.
 *  - state -> URL: a CHANGE of `value` is written with `mode` ('replace',
 *    'push', or a (previous, next) => mode function). The value a surface
 *    mounts with is never written, so a boot restore still pending (the URL
 *    names a selection the drawing has not loaded yet) is not erased.
 *
 * `enabled` false (ToolCast mounted but not the active scene) neither reads
 * nor writes.
 */
export function useViewParamSeat(key, { value, onRestore, mode = 'replace', ready = true, enabled = true } = {}) {
  const urlValue = useViewParam(key)
  const own = isViewParamValue(key, value) ? value : null
  const ownRef = useRef(own)
  ownRef.current = own
  const lastOwnRef = useRef(own)
  const onRestoreRef = useRef(onRestore)
  onRestoreRef.current = onRestore
  const modeRef = useRef(mode)
  modeRef.current = mode

  useEffect(() => {
    if (!enabled || !ready || urlValue === ownRef.current) return
    // Restoration wins over a simultaneous local change (for example when a
    // mounted, inactive surface becomes active again).
    lastOwnRef.current = ownRef.current
    let accepted = false
    try { accepted = onRestoreRef.current?.(urlValue) !== false } catch { accepted = false }
    if (!accepted && urlValue != null) writeViewParams({ [key]: null }, { mode: 'replace' })
  }, [key, urlValue, ready, enabled])

  useEffect(() => {
    const previous = lastOwnRef.current
    if (previous === own) return
    lastOwnRef.current = own
    if (!enabled || !ready || readViewParam(key) === own) return
    const chosen = typeof modeRef.current === 'function' ? modeRef.current(previous, own) : modeRef.current
    writeViewParams({ [key]: own }, { mode: chosen === 'push' ? 'push' : 'replace' })
  }, [key, own, enabled, ready])

  return urlValue
}

function camNumber(value, digits) {
  const rounded = Number(value.toFixed(digits))
  return rounded === 0 ? '0' : rounded.toFixed(digits).replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')
}

/** A viewer pose ({target:[x,y,..], zoom}) as a `cam` value, or null when it does not fit the grammar. */
export function formatCamParam(pose) {
  const target = pose?.target
  const zoom = pose?.zoom
  if (!Array.isArray(target) || !Number.isFinite(target[0]) || !Number.isFinite(target[1])) return null
  if (!Number.isFinite(zoom) || zoom <= 0) return null
  const value = `${camNumber(target[0], 3)},${camNumber(target[1], 3)},${camNumber(Number(zoom.toPrecision(6)), 12)}`
  return CAM_POSE.test(value) && parseCamParam(value) !== null ? value : null
}

/** A `cam` pose value as the viewer's setView argument ({center:{x,y}, zoom}), or null. */
export function parseCamParam(value) {
  if (typeof value !== 'string') return null
  const match = CAM_POSE.exec(value)
  if (!match) return null
  const x = Number(match[1]), y = Number(match[2]), zoom = Number(match[3])
  if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(zoom) || zoom <= 0) return null
  return { center: { x, y }, zoom }
}

/**
 * Seat a viewer's camera on `cam`. On the first pose after `ready`, a boot
 * `cam` pose is applied once through `viewer.setView`; after that every
 * settled camera move is written with a replace (never a push: a pan is not a
 * commit). Back/Forward reapplies the URL pose and cancels pending writes.
 * `viewerRef.current` must expose subscribeCamera (Viewer.jsx); a
 * lazily mounted viewer is waited for, bounded to CAM_ATTACH_FRAMES frames.
 */
export function useCameraViewParam(viewerRef, { ready = true, enabled = true, delayMs = CAM_WRITE_DELAY_MS } = {}) {
  useEffect(() => {
    if (!enabled || !ready) return undefined
    let unsubscribe = null
    let timer = null
    let frame = 0
    let tries = 0
    let cancelled = false
    let pending = parseCamParam(readViewParam('cam'))
    let restoring = false
    let firstPose = true
    let lastPose = null
    const cancelWrite = () => {
      if (timer !== null) clearTimeout(timer)
      timer = null
    }
    const applyPending = () => {
      if (pending == null) return false
      const target = pending
      restoring = true
      try {
        if (viewerRef.current?.setView?.(target)) {
          pending = null
          // Viewer publishes on the next animation frame. That publication
          // is a restoration echo, not a new interaction to write back.
          lastPose = formatCamParam(viewerRef.current?.getPose?.())
            ?? (target === 'home' ? null : formatCamParam({ target: [target.center.x, target.center.y], zoom: target.zoom }))
        }
      } finally {
        restoring = false
      }
      return true
    }
    const restore = () => {
      cancelWrite()
      const value = readViewParam('cam')
      pending = value == null ? 'home' : parseCamParam(value)
      applyPending()
    }
    const onCamera = (snapshot) => {
      const pose = snapshot?.pose
      // A null snapshot means the drawing is rebuilding. Never let the old
      // scene's delayed pose overwrite this scene's URL.
      if (!pose) { cancelWrite(); firstPose = true; return }
      if (restoring) return
      const initial = firstPose
      firstPose = false
      if (applyPending()) return
      const value = formatCamParam(pose)
      if (value === lastPose) return
      lastPose = value
      if (initial) return
      cancelWrite()
      timer = setTimeout(() => {
        timer = null
        if (value) writeViewParams({ cam: value }, { mode: 'replace' })
      }, delayMs)
    }
    const attach = () => {
      if (cancelled) return
      const viewer = viewerRef.current
      if (viewer && typeof viewer.subscribeCamera === 'function') {
        unsubscribe = viewer.subscribeCamera(onCamera)
        return
      }
      tries += 1
      if (tries < CAM_ATTACH_FRAMES && typeof requestAnimationFrame === 'function') frame = requestAnimationFrame(attach)
    }
    window.addEventListener('popstate', restore)
    window.addEventListener(NAV_EVENT, restore)
    attach()
    return () => {
      cancelled = true
      if (frame && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(frame)
      cancelWrite()
      window.removeEventListener('popstate', restore)
      window.removeEventListener(NAV_EVENT, restore)
      if (typeof unsubscribe === 'function') unsubscribe()
    }
  }, [viewerRef, ready, enabled, delayMs])
}

// ---------------------------------------------------------------------------
// NAV-04 route codec: project, drawing, and view in the URL.
// ---------------------------------------------------------------------------

export const ROUTE_EVENT = 'leaf:route'
export const ROUTE_SURFACES = Object.freeze(['browser', 'cad', 'solar', 'ios', 'ops', 'lab'])
export const ROUTE_PANES = Object.freeze([
  'material', 'versions', 'conversation', 'tools', 'catalog',
  'jobs', 'receipts', 'annotations', 'authoring', 'settings',
])
export const ROUTE_VIEWS = Object.freeze([...ROUTE_SURFACES, ...ROUTE_PANES])

// Strict URL-safe identifier grammar for projectId and drawingId.
// Disallows path separators, whitespace, control chars, traversal ('..'), and empty/oversize values.
const ROUTE_ID = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/
const LAB_PATH_RE = /^\/app\/lab(?:\/|$)/
const SCHEME_RE = /^[A-Za-z][A-Za-z0-9+.-]*:\/\//

export function isRouteId(value) {
  return typeof value === 'string' && ROUTE_ID.test(value) && !value.includes('..')
}

export function isRouteSurface(value) {
  return typeof value === 'string' && ROUTE_SURFACES.includes(value)
}

export function isRoutePane(value) {
  return typeof value === 'string' && ROUTE_PANES.includes(value)
}

export function isRouteView(value) {
  return typeof value === 'string' && ROUTE_VIEWS.includes(value)
}

function splitUrlParts(input) {
  if (input === undefined) {
    if (typeof window === 'undefined' || !window.location) return { pathname: '', search: '', hash: '' }
    return {
      pathname: typeof window.location.pathname === 'string' ? window.location.pathname : '',
      search: typeof window.location.search === 'string' ? window.location.search : '',
      hash: typeof window.location.hash === 'string' ? window.location.hash : '',
    }
  }
  if (input && typeof input === 'object' && typeof input.search === 'string') {
    return {
      pathname: typeof input.pathname === 'string' ? input.pathname : '',
      search: input.search,
      hash: typeof input.hash === 'string' ? input.hash : '',
    }
  }
  if (typeof input !== 'string' || input === '') return { pathname: '', search: '', hash: '' }
  const hashAt = input.indexOf('#')
  const hash = hashAt === -1 ? '' : input.slice(hashAt)
  const withoutHash = hashAt === -1 ? input : input.slice(0, hashAt)
  const qAt = withoutHash.indexOf('?')
  const rawPath = qAt === -1 ? withoutHash : withoutHash.slice(0, qAt)
  const search = qAt === -1 ? '' : withoutHash.slice(qAt)
  let pathname = rawPath
  if (SCHEME_RE.test(rawPath)) {
    try {
      pathname = new URL(withoutHash).pathname
    } catch {
      const afterScheme = rawPath.indexOf('://') + 3
      const slashAt = rawPath.indexOf('/', afterScheme)
      pathname = slashAt === -1 ? '' : rawPath.slice(slashAt)
    }
  }
  return { pathname, search, hash }
}

function readRawParam(search, key) {
  if (typeof search !== 'string' || !search) return { present: false, value: null }
  const body = search.startsWith('?') ? search.slice(1) : search
  if (body === '') return { present: false, value: null }
  for (const segment of body.split('&')) {
    if (segment === '') continue
    if (segmentKey(segment) !== key) continue
    return { present: true, value: segmentValue(segment) }
  }
  return { present: false, value: null }
}

function applyRawSearchPatch(search, patch) {
  const body = typeof search === 'string' && search.startsWith('?') ? search.slice(1) : (typeof search === 'string' ? search : '')
  let parts = body === '' ? [] : body.split('&').filter((segment) => segment !== '')
  for (const [key, value] of Object.entries(patch)) {
    const next = []
    let placed = false
    for (const segment of parts) {
      if (segmentKey(segment) !== key) { next.push(segment); continue }
      if (value == null || placed) continue
      next.push(`${key}=${value}`)
      placed = true
    }
    if (value != null && !placed) next.push(`${key}=${value}`)
    parts = next
  }
  return parts.length ? `?${parts.join('&')}` : ''
}

/**
 * Parse a studio URL (full URL, path+search, search string, or Location-like
 * object) into `{ projectId, drawingId, view }`. Unknown or malformed params
 * are dropped and read as null; never throws.
 */
export function parse(url) {
  try {
    const { pathname, search } = splitUrlParts(url)
    const rawProject = readRawParam(search, 'project')
    const rawDrawing = readRawParam(search, 'drawing')
    const rawSurface = readRawParam(search, 'surface')
    const rawView = readRawParam(search, 'view')

    const projectId = rawProject.present && isRouteId(rawProject.value) ? rawProject.value : null
    const drawingId = rawDrawing.present && isRouteId(rawDrawing.value) ? rawDrawing.value : null

    const onLabPath = LAB_PATH_RE.test(pathname)
    const surface = onLabPath ? 'lab' : (rawSurface.present && isRouteSurface(rawSurface.value) ? rawSurface.value : null)
    const validView = rawView.present && isRouteView(rawView.value) ? rawView.value : null

    let view = null
    if (surface === 'lab') {
      view = 'lab'
    } else if (validView && isRoutePane(validView) && (surface === null || surface === 'browser')) {
      view = validView
    } else if (surface) {
      view = surface
    } else if (validView && isRouteSurface(validView)) {
      view = validView
    }

    return { projectId, drawingId, view }
  } catch {
    return { projectId: null, drawingId: null, view: null }
  }
}

/**
 * Format `{ projectId, drawingId, view }` into a studio URL.
 * Malformed or unknown fields are dropped and never throw. When `base` (a URL
 * string or `{ base, pathname, search, hash }`) is supplied, non-route search
 * params and hash are preserved byte-for-byte.
 */
export function format(state = {}, options) {
  try {
    const safe = state && typeof state === 'object' && !Array.isArray(state) ? state : {}
    const projectId = isRouteId(safe.projectId) ? safe.projectId : null
    const drawingId = isRouteId(safe.drawingId) ? safe.drawingId : null
    const view = isRouteView(safe.view) ? safe.view : null

    const hasOptions = options !== undefined && options !== null
    let pathname = '/app'
    let baseSearch = ''
    let hash = ''

    if (hasOptions) {
      if (typeof options === 'string' || (typeof options === 'object' && typeof options.search === 'string' && !('base' in options))) {
        const parts = splitUrlParts(options)
        pathname = parts.pathname || '/app'
        baseSearch = parts.search
        hash = parts.hash
      } else if (typeof options === 'object') {
        const baseParts = options.base !== undefined ? splitUrlParts(options.base) : { pathname: '', search: '', hash: '' }
        pathname = typeof options.pathname === 'string' && options.pathname ? options.pathname : (baseParts.pathname || '/app')
        baseSearch = typeof options.search === 'string' ? options.search : baseParts.search
        hash = typeof options.hash === 'string' ? options.hash : baseParts.hash
      }
    }

    const onLabPath = LAB_PATH_RE.test(pathname)
    if (onLabPath && view !== 'lab') pathname = '/app'

    const patch = {
      project: projectId,
      drawing: drawingId,
    }
    if (view === 'lab') {
      patch.surface = LAB_PATH_RE.test(pathname) ? null : 'lab'
    } else if (isRoutePane(view)) {
      patch.surface = 'browser'
      patch.view = view
    } else if (isRouteSurface(view)) {
      patch.surface = view
      patch.view = null
    } else {
      patch.surface = null
      patch.view = null
    }

    const nextSearch = applyRawSearchPatch(baseSearch, patch)
    return `${pathname}${nextSearch}${hash}`
  } catch {
    return '/app'
  }
}

/** True when any route query param in `url` is malformed or unknown. */
export function hasMalformedRouteParams(url) {
  try {
    const { pathname, search } = splitUrlParts(url)
    if (!search) return false
    const onLabPath = LAB_PATH_RE.test(pathname)
    const rawProject = readRawParam(search, 'project')
    const rawDrawing = readRawParam(search, 'drawing')
    const rawSurface = readRawParam(search, 'surface')
    const rawView = readRawParam(search, 'view')
    if (rawProject.present && !isRouteId(rawProject.value)) return true
    if (rawDrawing.present && !isRouteId(rawDrawing.value)) return true
    if (rawSurface.present && !isRouteSurface(rawSurface.value)) return true
    const onLab = onLabPath || (rawSurface.present && rawSurface.value === 'lab')
    if (!onLab && rawView.present) {
      if (!isRouteView(rawView.value)) return true
      if (isRoutePane(rawView.value) && rawSurface.present && rawSurface.value !== 'browser') return true
    }
    return false
  } catch {
    return false
  }
}

/**
 * True only for a plain, unmodified primary-button click that has not been
 * prevented. Modifier clicks (Ctrl, Meta, Shift, Alt) and middle/right clicks
 * return false so an anchor link opens a new tab or context menu natively.
 */
export function isPlainLeftClick(event) {
  if (!event || event.defaultPrevented) return false
  if (event.button !== 0) return false
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false
  return true
}

/**
 * Write `{ projectId, drawingId, view }` to the live browser history via
 * pushState ('push') or replaceState ('replace'). Preserves non-route search
 * params and hash. No-op when the formatted URL matches the current location.
 */
export function writeRoute(state, { mode = 'push' } = {}) {
  if (typeof window === 'undefined' || (mode !== 'push' && mode !== 'replace')) return false
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}`
  const next = format(state, window.location.href)
  if (next === current) return true
  try {
    if (mode === 'push') window.history.pushState({}, '', next)
    else window.history.replaceState(window.history.state, '', next)
  } catch {
    return false
  }
  window.dispatchEvent(new Event(ROUTE_EVENT))
  return true
}

/**
 * Resolve a URL `drawingId` against an open project's `drawing_versions`.
 * Matches an exact `version_id` first, then the highest-seq active row with a
 * matching `drawing_id`.
 */
export function resolveProjectVersionId(workspace, projectId, drawingId) {
  if (!workspace || !projectId || !isRouteId(drawingId)) return null
  const workspaceProjectId = workspace.project?.project_id ?? workspace.project?.id ?? null
  if (workspaceProjectId !== projectId) return null
  const rows = Array.isArray(workspace.drawing_versions) ? workspace.drawing_versions : []
  const needle = drawingId.toLowerCase()
  const byVersion = rows.find((row) => row && row.deleted_at == null && typeof row.version_id === 'string' && row.version_id === drawingId)
  if (byVersion) return byVersion.version_id
  let best = null
  let bestSeq = -Infinity
  for (const row of rows) {
    if (!row || row.deleted_at != null || typeof row.version_id !== 'string' || typeof row.drawing_id !== 'string') continue
    if (row.drawing_id.toLowerCase() !== needle) continue
    const seq = Number.isFinite(Number(row.seq)) ? Number(row.seq) : -Infinity
    if (best === null || seq >= bestSeq) { best = row; bestSeq = seq }
  }
  return best ? best.version_id : null
}

/**
 * Synchronize Full Studio navigation state (`projectId`, `drawingId`, `view`)
 * with the browser URL:
 *  - Drops malformed route params on mount/popstate with replaceState.
 *  - Pushes history on user navigation (open/switch/close project, explicit
 *    drawing switch inside a project, project pane navigation).
 *  - Replaces history on refinements (boot auto-resume, first default drawing
 *    resolved after opening a project, clearing stale pane on surface switch).
 *  - Restores project, drawing, and view on popstate through the exact same
 *    open/close/select functions a click uses.
 */
export function useStudioRoute({
  mock = false,
  projectId = null,
  drawingId = null,
  canonicalVersionId = null,
  surface = 'cad',
  pane = null,
  workspace = null,
  openReason = null,
  openProject,
  closeProject,
  selectDrawingVersion,
  selectSurface,
  selectPane,
  selectStandaloneDrawing,
} = {}) {
  const stateRef = useRef(null)
  stateRef.current = {
    mock,
    projectId: isRouteId(projectId) ? projectId : null,
    drawingId: isRouteId(drawingId) ? drawingId : null,
    canonicalVersionId,
    surface: isRouteSurface(surface) ? surface : null,
    pane: isRoutePane(pane) ? pane : null,
    workspace,
    openReason,
  }
  const actionsRef = useRef(null)
  actionsRef.current = {
    openProject,
    closeProject,
    selectDrawingVersion,
    selectSurface,
    selectPane,
    selectStandaloneDrawing,
  }

  const pendingRestoreRef = useRef(null)
  const suppressWriteRef = useRef(false)
  const prevRef = useRef({
    projectId: stateRef.current.projectId,
    drawingId: stateRef.current.drawingId,
    surface: stateRef.current.surface,
    pane: stateRef.current.pane,
  })

  // Boot: drop malformed route params via replaceState and capture initial
  // drawing/pane restoration targets from the boot URL.
  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const initial = parse(window.location.href)
    if (hasMalformedRouteParams(window.location.href)) {
      writeRoute(initial, { mode: 'replace' })
    }
    if (initial.view && isRoutePane(initial.view)) {
      if (stateRef.current.surface !== 'browser') {
        suppressWriteRef.current = true
        actionsRef.current.selectSurface?.('browser')
      }
      if (!initial.projectId) {
        suppressWriteRef.current = true
        actionsRef.current.selectPane?.(initial.view)
      }
    }
    if (initial.projectId && (initial.drawingId || isRoutePane(initial.view))) {
      pendingRestoreRef.current = {
        projectId: initial.projectId,
        drawingId: initial.drawingId,
        pane: isRoutePane(initial.view) ? initial.view : null,
      }
    }
    return undefined
  }, [])

  // Back / Forward restoration through the exact same open/select functions a click uses.
  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onPopState = () => {
      const target = parse(window.location.href)
      if (hasMalformedRouteParams(window.location.href)) {
        writeRoute(target, { mode: 'replace' })
      }
      const current = stateRef.current
      const actions = actionsRef.current
      let mutated = false
      const runRestore = (fn, ...args) => {
        if (typeof fn !== 'function') return
        mutated = true
        fn(...args)
      }

      // Restore view (surface + project pane). Always apply target surface so
      // `?view=<pane|surface>` without `?surface=` wins over default surface fallback.
      if (target.view && isRoutePane(target.view)) {
        if (current.surface !== 'browser') runRestore(actions.selectSurface, 'browser')
        else actions.selectSurface?.('browser')
        if (target.projectId === current.projectId && current.pane !== target.view) {
          runRestore(actions.selectPane, target.view)
        }
      } else {
        if (current.pane !== null) runRestore(actions.selectPane, null)
        if (target.view && isRouteSurface(target.view)) {
          if (target.view !== current.surface) runRestore(actions.selectSurface, target.view)
          else actions.selectSurface?.(target.view)
        }
      }

      if (!current.mock) {
        // Restore project and drawing.
        if (target.projectId !== current.projectId) {
          if (target.projectId) {
            pendingRestoreRef.current = {
              projectId: target.projectId,
              drawingId: target.drawingId,
              pane: isRoutePane(target.view) ? target.view : null,
              urlView: target.view,
            }
            runRestore(actions.openProject, target.projectId, null, { reason: 'route' })
          } else {
            pendingRestoreRef.current = null
            runRestore(actions.closeProject)
            if (target.drawingId && target.drawingId !== current.drawingId) {
              runRestore(actions.selectStandaloneDrawing, target.drawingId)
            }
          }
        } else if (target.projectId) {
          if (target.drawingId && target.drawingId !== current.drawingId) {
            const versionId = resolveProjectVersionId(current.workspace, target.projectId, target.drawingId)
            if (versionId) {
              runRestore(actions.selectDrawingVersion, versionId)
            } else if (!current.workspace) {
              pendingRestoreRef.current = {
                projectId: target.projectId,
                drawingId: target.drawingId,
                pane: isRoutePane(target.view) ? target.view : null,
                urlView: target.view,
              }
            }
          }
        } else if (target.drawingId && target.drawingId !== current.drawingId) {
          runRestore(actions.selectStandaloneDrawing, target.drawingId)
        }
      }

      if (mutated) suppressWriteRef.current = true
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  // State -> URL synchronization. Declared before pending-restore fulfillment so
  // a restore queued in the second effect is suppressed on the NEXT commit rather
  // than consumed by the current commit. Never writes on initial mount.
  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const prev = prevRef.current
    const curProject = isRouteId(projectId) ? projectId : null
    const curDrawing = isRouteId(drawingId) ? drawingId : null
    const curSurface = isRouteSurface(surface) ? surface : null
    const curPane = isRoutePane(pane) ? pane : null

    const projectChanged = curProject !== prev.projectId
    const drawingChanged = curDrawing !== prev.drawingId
    const surfaceChanged = curSurface !== prev.surface
    const paneChanged = curPane !== prev.pane
    prevRef.current = { projectId: curProject, drawingId: curDrawing, surface: curSurface, pane: curPane }

    if (!projectChanged && !drawingChanged && !surfaceChanged && !paneChanged) return undefined

    if (suppressWriteRef.current) {
      suppressWriteRef.current = false
      // If leaving browser while a pane was set, clear the stale pane silently.
      if (surfaceChanged && curSurface !== 'browser' && curPane !== null) {
        actionsRef.current.selectPane?.(null)
      }
      return undefined
    }

    // While a popped/boot drawing restore is still waiting on this project's
    // hydration, do not overwrite the URL with a transient default drawing.
    if (pendingRestoreRef.current && pendingRestoreRef.current.projectId === curProject
      && !projectChanged && drawingChanged && pendingRestoreRef.current.drawingId) {
      return undefined
    }

    const urlRoute = parse(window.location.href)

    // Leaving browser drops any project pane via replaceState (surface switch already pushed).
    if (surfaceChanged && curSurface !== 'browser' && curPane !== null) {
      actionsRef.current.selectPane?.(null)
      writeRoute({ projectId: mock ? null : curProject, drawingId: curProject ? curDrawing : urlRoute.drawingId, view: curSurface }, { mode: 'replace' })
      return undefined
    }

    const effectiveProject = mock ? null : curProject
    const effectiveDrawing = effectiveProject ? curDrawing : urlRoute.drawingId
    const effectiveView = curSurface === 'browser' && curPane
      ? curPane
      : (surfaceChanged || paneChanged || urlRoute.view !== null || effectiveProject !== null)
        ? curSurface
        : null

    if (projectChanged) {
      if (mock) return undefined
      const isSystemResume = openReason === 'resume' || openReason === 'route'
      writeRoute({ projectId: effectiveProject, drawingId: effectiveDrawing, view: effectiveView }, {
        mode: isSystemResume ? 'replace' : 'push',
      })
      return undefined
    }

    if (drawingChanged && effectiveProject) {
      // First drawing resolved after opening a project is a refinement (replace);
      // explicitly switching from one drawing to another in the same project pushes.
      const mode = prev.drawingId == null || curDrawing == null ? 'replace' : 'push'
      writeRoute({ projectId: effectiveProject, drawingId: effectiveDrawing, view: effectiveView }, { mode })
      return undefined
    }

    if (paneChanged && curSurface === 'browser') {
      writeRoute({ projectId: effectiveProject, drawingId: effectiveDrawing, view: effectiveView }, { mode: 'push' })
      return undefined
    }

    if (surfaceChanged) {
      // App's surface commit already pushed `?surface=`; only replace if stale pane remains.
      if (urlRoute.view !== effectiveView) {
        writeRoute({ projectId: effectiveProject, drawingId: effectiveDrawing, view: effectiveView }, { mode: 'replace' })
      }
    }
    return undefined
  }, [mock, projectId, drawingId, surface, pane, openReason])

  // Fulfill pending pane/drawing restoration once the target project opens and hydrates.
  useEffect(() => {
    const pending = pendingRestoreRef.current
    if (!pending) return
    const current = stateRef.current
    if (current.projectId && current.projectId !== pending.projectId) {
      pendingRestoreRef.current = null
      return
    }
    if (current.projectId !== pending.projectId) return

    if (pending.pane) {
      const targetPane = pending.pane
      pending.pane = null
      if (current.pane !== targetPane) {
        suppressWriteRef.current = true
        actionsRef.current.selectPane?.(targetPane)
      }
    }

    if (pending.drawingId && current.workspace) {
      const workspaceProjectId = current.workspace.project?.project_id ?? current.workspace.project?.id ?? null
      if (workspaceProjectId === pending.projectId) {
        const wantedDrawing = pending.drawingId
        const versionId = resolveProjectVersionId(current.workspace, pending.projectId, wantedDrawing)
        pending.drawingId = null
        if (versionId && versionId !== current.canonicalVersionId) {
          suppressWriteRef.current = true
          actionsRef.current.selectDrawingVersion?.(versionId)
        }
        // If DrawingIdentityProvider's scope reset stripped `?drawing=` during a
        // popped project switch, restore it via replaceState (never pushState).
        if (typeof window !== 'undefined' && versionId) {
          const urlRoute = parse(window.location.href)
          if (urlRoute.projectId === pending.projectId && urlRoute.drawingId !== wantedDrawing) {
            writeRoute({ projectId: urlRoute.projectId, drawingId: wantedDrawing, view: pending.urlView ?? urlRoute.view }, { mode: 'replace' })
          }
        }
      }
    }

    if (!pending.drawingId && !pending.pane) pendingRestoreRef.current = null
  }, [projectId, workspace, canonicalVersionId])
}
