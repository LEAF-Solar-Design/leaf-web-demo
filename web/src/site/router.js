// Minimal pushState router for the Website One Surface layer.
// Views: '/' (site cover) · '/try' (tool scene pre-set) · '/sheets' and
// '/sheets/<code>' (sheet pages; <code> normalized by consumers) · '/app'
// (the untouched console) · '/ty' (an alias for that same console).
// location.search is ALWAYS preserved by navigate()
// so the console's boot params (?demo= ?fixture= ?ops= ?dev= ?drawing= and the
// Auth0 ?code=&state= callback) survive every in-site navigation.
//
// EXACT exports (a sibling agent depends on them): useRoute(), navigate(path).

import { useEffect, useSyncExternalStore } from 'react'
import { sceneForPath } from './routeScene.js'

const NAV_EVENT = 'leaf:navigate'
export const STUDIO_DOCUMENT_TITLE = 'Leaf Automation Studio'

const SURFACE_TITLE_LABELS = Object.freeze({
  cad: 'CAD',
  solar: 'Solar CAD',
  browser: 'Browser',
  ios: 'iOS',
  ops: 'Ops',
  lab: 'Lab',
  estimator: 'Estimator',
})

const LAB_VIEW_TITLE_LABELS = Object.freeze({
  graph: 'Strategy',
  widgets: 'Widgets',
  history: 'History',
  runs: 'Runs',
  deploys: 'Deploys',
  'test-trade': 'Test trade',
})

function read() {
  if (typeof window === 'undefined') return { path: '/', hash: '' }
  return { path: window.location.pathname, hash: window.location.hash }
}

let snapshot = read()
let routeTitleState = {}

export function cleanDrawingTitle(name) {
  if (typeof name !== 'string') return ''
  const leaf = name.split(/[\\/]/).pop() || ''
  return leaf.replace(/\.(dwg|dxf)$/i, '').trim()
}

function cleanTitlePart(value) {
  return typeof value === 'string' ? value.trim() : ''
}

function joinTitleParts(parts) {
  const out = []
  const seen = new Set()
  for (const raw of parts) {
    const part = cleanTitlePart(raw)
    if (!part) continue
    const key = part.toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    out.push(part)
  }
  if (!seen.has(STUDIO_DOCUMENT_TITLE.toLowerCase())) out.push(STUDIO_DOCUMENT_TITLE)
  return out.join(', ')
}

function parseLabViewFromLocation(path, search) {
  const pathMatch = /^\/app\/lab\/(graph|widgets|history|runs|deploys|test-trade)\/?$/.exec(path)
  if (pathMatch) return pathMatch[1]
  try {
    const view = new URLSearchParams(search).get('view')
    if (view && Object.hasOwn(LAB_VIEW_TITLE_LABELS, view)) return view
  } catch { /* ignore malformed search */ }
  return 'graph'
}

function inferSurfaceFromLocation(path, search) {
  if (/^\/app\/lab(?:\/|$)/.test(path)) return 'lab'
  try {
    const param = new URLSearchParams(search).get('surface')
    if (param && Object.hasOwn(SURFACE_TITLE_LABELS, param)) return param
  } catch { /* ignore malformed search */ }
  return 'cad'
}

/**
 * Format a unique, descriptive document.title for the active route and open
 * workspace context (for example "Site plan, Project Alpha, Leaf Automation Studio").
 */
export function formatDocumentTitle({
  path,
  hash,
  search,
  scene,
  surface,
  project,
  drawing,
  labView,
  boardVisible = false,
} = {}) {
  const resolvedPath = typeof path === 'string'
    ? path
    : (typeof window !== 'undefined' ? window.location.pathname : '/')
  const resolvedHash = typeof hash === 'string'
    ? hash
    : (typeof window !== 'undefined' ? window.location.hash : '')
  const resolvedSearch = typeof search === 'string'
    ? search
    : (typeof window !== 'undefined' ? window.location.search : '')
  const resolvedScene = scene || sceneForPath(resolvedPath)
  const projectName = cleanTitlePart(project)
  const drawingName = cleanDrawingTitle(drawing)

  if (resolvedScene === 'site') return STUDIO_DOCUMENT_TITLE
  if (resolvedScene === 'tool') return joinTitleParts([drawingName, 'Try Studio'])
  if (resolvedScene === 'sheets') {
    const code = resolvedPath.match(/^\/sheets\/([a-z]-\d{3})\/?$/i)?.[1]
      || resolvedHash.match(/^#?([a-z]-\d{3})$/i)?.[1]
      || ''
    return joinTitleParts([code ? `Sheet ${code.toUpperCase()}` : '', 'Sheets'])
  }
  if (resolvedScene === 'leaf-platform') {
    return joinTitleParts(['Leaf Platform', projectName])
  }

  const resolvedSurface = typeof surface === 'string' && Object.hasOwn(SURFACE_TITLE_LABELS, surface)
    ? surface
    : inferSurfaceFromLocation(resolvedPath, resolvedSearch)

  if (resolvedSurface === 'lab') {
    const resolvedLabView = typeof labView === 'string' && Object.hasOwn(LAB_VIEW_TITLE_LABELS, labView)
      ? labView
      : parseLabViewFromLocation(resolvedPath, resolvedSearch)
    return joinTitleParts([LAB_VIEW_TITLE_LABELS[resolvedLabView], 'Lab', projectName])
  }

  if (resolvedSurface === 'cad') {
    if (boardVisible) return joinTitleParts(['Start', projectName || 'CAD'])
    if (drawingName && projectName) return joinTitleParts([drawingName, projectName])
    if (drawingName) return joinTitleParts([drawingName, 'CAD'])
    if (projectName) return joinTitleParts(['CAD', projectName])
    return joinTitleParts(['CAD'])
  }

  if (resolvedSurface === 'solar') {
    if (boardVisible) return joinTitleParts(['Start', 'Solar CAD', projectName])
    return joinTitleParts([drawingName, 'Solar CAD', projectName])
  }

  return joinTitleParts([SURFACE_TITLE_LABELS[resolvedSurface], projectName])
}

export function syncDocumentTitle(override = null) {
  const input = override ? { ...routeTitleState, ...override } : routeTitleState
  const next = formatDocumentTitle(input)
  if (typeof document !== 'undefined' && document.title !== next) {
    document.title = next
  }
  return next
}

export function setRouteTitleContext(next = {}, { merge = false } = {}) {
  const clean = {}
  for (const [key, value] of Object.entries(next || {})) {
    if (value !== undefined) clean[key] = value
  }
  routeTitleState = merge ? { ...routeTitleState, ...clean } : clean
  return syncDocumentTitle()
}

export function resetRouteTitleContext() {
  routeTitleState = {}
}

export function useRouteTitle(context = {}, { enabled = true, merge = false } = {}) {
  const { scene, surface, project, drawing, labView, boardVisible, path, hash, search } = context || {}
  useEffect(() => {
    if (!enabled) return
    setRouteTitleContext(
      { scene, surface, project, drawing, labView, boardVisible },
      { merge },
    )
  }, [enabled, merge, scene, surface, project, drawing, labView, boardVisible, path, hash, search])
}

function refresh() {
  const next = read()
  if (next.path !== snapshot.path || next.hash !== snapshot.hash) snapshot = next
  syncDocumentTitle()
}

function subscribe(onChange) {
  const handler = () => { refresh(); onChange() }
  window.addEventListener('popstate', handler)
  window.addEventListener(NAV_EVENT, handler)
  return () => {
    window.removeEventListener('popstate', handler)
    window.removeEventListener(NAV_EVENT, handler)
  }
}

// {path, hash} — subscribes to popstate + the custom event navigate() fires.
export function useRoute() {
  return useSyncExternalStore(subscribe, () => snapshot)
}

// pushState to `path` (may carry a '#hash'), preserving location.search, then
// notify all useRoute subscribers via the custom event.
export function navigate(path) {
  const hashAt = path.indexOf('#')
  const pathname = hashAt === -1 ? path : path.slice(0, hashAt)
  const hash = hashAt === -1 ? '' : path.slice(hashAt)
  const url = pathname + window.location.search + hash
  window.history.pushState({}, '', url)
  syncDocumentTitle()
  window.dispatchEvent(new Event(NAV_EVENT))
}
