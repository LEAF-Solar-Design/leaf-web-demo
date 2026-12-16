// The drawing cockpit (W4b, re-seated in W4e): the instrument chrome that
// touches the drawing under the studio shell, in the reference CAD grammar
// (the viewport strip at the canvas's top-left, the view cube at its
// top-right; live cursor coordinates, scale, counts, and selection in the
// status bar). Both pieces are built on the Viewer's existing ref surface
// (setView / getPose / unproject, W3 pre-work #890) and render ONLY under the
// rail (App guards each with `studioGround &&`), so the old shell never
// carries them.
//
// Two-material rule: this is chrome ON the drawing, so it is dark glass, the
// legend's material, never paper. The cursor readout is a rAF-throttled DOM
// write, never React state: pointer-rate re-renders were risk R11 in the
// convergence plan.
import { Fragment, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { createPortal, flushSync } from 'react-dom'

import CockpitIcon from './CockpitIcon.jsx'
import { notYetAvailable } from './studioAvailability.js'
import { CadStatusBar } from '../vendor/studio-shell/CadStatusBar.jsx'
import ObjectSnapMenu, { SNAP_LIMITED_SENTENCE } from '../cadedit/ObjectSnapMenu.jsx'
import { buildSnapIndex, snapPoint } from '../cadedit/pointPicking.js'
import { ALL_SNAP_MODES, DEFAULT_SNAP_MODES, isSnapModeMask } from '../cadedit/snapModes.js'
import LiveRegion, { HIDE_WITH_STYLE } from '../components/LiveRegion.jsx'
import { formatDrawingUnits, formatMeasureReadout, intakeToSnapEntities } from '../lib/drawingUnits.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { layerBounds } from '../lib/viewHistory.js'
import { findLayerName, VIEW_CONTROL_EVENT } from '../lib/viewControl.js'
import { humanizeError } from '../errorHumanize.js'

const ZOOM_IN = 1.25
const ZOOM_OUT = 0.8

// Fixed-precision, sign-stable formatting for a drawing-unit coordinate:
// tabular in the status bar, never scientific notation, never "-0.00".
export function formatCoordinate(value) {
  if (!Number.isFinite(value)) return '·'
  const fixed = value.toFixed(2)
  return fixed === '-0.00' ? '0.00' : fixed
}

// "1px = 0.42in" (or "u" when drawing units are not set): drawing units per screen pixel.
export function formatScale(worldPerPixel, unitAbbr = 'u') {
  if (!Number.isFinite(worldPerPixel) || worldPerPixel <= 0) return '·'
  return `1px = ${Number(worldPerPixel.toPrecision(3))}${unitAbbr || 'u'}`
}

// Zoom by a factor around the current pose; a missing viewer or pose is a
// no-op (the drawing is not laid out yet), never a throw.
export function zoomViewer(viewer, factor) {
  if (!viewer || typeof viewer.getPose !== 'function' || typeof viewer.setView !== 'function') return false
  const pose = viewer.getPose()
  if (!pose || !Number.isFinite(pose.zoom) || pose.zoom <= 0) return false
  return viewer.setView({ zoom: pose.zoom * factor })
}

export const BACK_UNAVAILABLE = 'There is no earlier view to go back to'

export function backAnnouncement(selectedHandle) {
  return selectedHandle ? `Back to your previous view, ${selectedHandle} selected` : 'Back to your previous view'
}

// The share of the safe rectangle a layer fills when Up frames it.
const UP_LAYER_SHARE = 0.8

/**
 * Back and Up for the drawing viewer (S3, navigation rules R4 and R13).
 *
 * Back returns to exactly where the user was: the camera, the selection and
 * the visible layers from one snapshot. Up goes one level toward the whole
 * drawing: from a selected entity to its layer's bounds, else to the whole
 * drawing. The caller owns the ONE bounded history (lib/viewHistory.js) and a
 * size counter, so every consumer re-renders when the size changes.
 *
 * Callbacks are stable: they read the latest selection, layers and intake
 * from a ref written on each render, so a jump never pushes a stale snapshot.
 */
export function useViewNavigation({
  viewerRef, history, setHistorySize,
  selectedHandle = null, selectedLayer = null, setSelectedHandle,
  visibleLayers = null, setVisibleLayers, intake = null,
  navigationSource = null,
}) {
  const latest = useRef(null)
  latest.current = { history, setHistorySize, selectedHandle, selectedLayer, setSelectedHandle, visibleLayers, setVisibleLayers, intake, navigationSource }
  const scope = useRef(undefined)
  const [announcement, setAnnouncement] = useState('')
  const frameRef = useRef(0)
  useEffect(() => () => {
    if (frameRef.current && typeof window !== 'undefined') window.cancelAnimationFrame(frameRef.current)
  }, [])

  // Clear, then set again on the next frame: a repeated message is a real
  // mutation, so a screen reader announces it again.
  const announce = useCallback((text) => {
    setAnnouncement('')
    if (typeof window === 'undefined' || typeof window.requestAnimationFrame !== 'function') {
      setAnnouncement(text)
      return
    }
    if (frameRef.current) window.cancelAnimationFrame(frameRef.current)
    frameRef.current = window.requestAnimationFrame(() => {
      frameRef.current = 0
      setAnnouncement(text)
    })
  }, [])

  const syncScope = useCallback(() => {
    const now = latest.current
    const source = now.navigationSource?.current
    if (source && scope.current !== source.drawingKey) {
      scope.current = source.drawingKey
      now.history?.clear()
      now.setHistorySize?.(0)
    }
    return source
  }, [])

  const capture = useCallback(() => {
    const source = syncScope(), now = latest.current
    const viewer = viewerRef.current
    const current = typeof viewer?.getPose === 'function' ? viewer.getPose() : null
    const pose = current ? { ...current, target: [...(current.target || [])], position: current.position && [...current.position] } : null
    return { pose, selectedHandle: now.selectedHandle, visibleLayers: { ...now.visibleLayers }, ...source?.capture() }
  }, [syncScope, viewerRef])

  const commit = useCallback((snapshot) => {
    const now = latest.current
    const pushed = now.history?.push(snapshot) ?? false
    if (pushed) now.setHistorySize?.(now.history.size())
    return pushed
  }, [])

  const pushView = useCallback(() => commit(capture()), [capture, commit])

  const jump = useCallback((id) => {
    const source = syncScope(), now = latest.current
    if (!source) return { ok: false, reason: 'viewer not ready' }
    if (!source.isVisible(id, now.visibleLayers)) return { ok: false, reason: 'This object is hidden by its layers.' }
    const snapshot = capture()
    const result = source.focus(id)
    if (result.ok) commit(snapshot)
    return result
  }, [capture, commit, syncScope])

  const fit = useCallback(() => {
    pushView()
    viewerRef.current?.setView?.('home')
  }, [pushView, viewerRef])

  const back = useCallback(() => {
    const source = syncScope()
    const now = latest.current
    const snap = now.history?.pop() ?? null
    if (!snap) return false
    now.setHistorySize?.(now.history.size())
    if (source && snap.drawingKey !== source.drawingKey) return false
    // Commit visibility before focus frames, then let the saved camera win.
    flushSync(() => now.setVisibleLayers?.({ ...snap.visibleLayers }))
    const restoredSelection = source?.restore(snap)
    if (!restoredSelection) now.setSelectedHandle?.(snap.selectedHandle)
    const viewer = viewerRef.current
    const { pose } = snap
    // Restore the SCALE, not the raw zoom: Fit and resize recompute the
    // frustum, so the same zoom number can mean a different scale now.
    const current = typeof viewer?.getPose === 'function' ? viewer.getPose() : null
    const scaled = current && pose.worldPerPixel > 0 ? current.zoom * current.worldPerPixel / pose.worldPerPixel : NaN
    const zoom = Number.isFinite(scaled) && scaled > 0 ? scaled : pose.zoom
    viewer?.setView?.({ center: { x: pose.target[0], y: pose.target[1] }, zoom })
    announce(backAnnouncement(snap.selectedHandle))
    return true
  }, [announce, syncScope, viewerRef])

  const up = useCallback(() => {
    const source = syncScope()
    const parent = source?.parent()
    if (parent) {
      const result = jump(parent.id)
      announce(result.ok ? `Showing ${parent.name}` : result.reason)
      return
    }
    const now = latest.current
    const viewer = viewerRef.current
    if (now.selectedHandle && now.visibleLayers?.[now.selectedLayer] === false) {
      announce('This object is hidden by its layers.')
      return
    }
    pushView()
    if (now.selectedHandle) {
      const bounds = layerBounds(now.intake, now.selectedLayer)
      if (bounds && typeof viewer?.frame === 'function' && viewer.frame(bounds, UP_LAYER_SHARE) === true) {
        announce(`Showing layer ${now.selectedLayer}`)
        return
      }
    }
    viewer?.setView?.('home')
    announce('Showing the whole drawing')
  }, [announce, jump, pushView, syncScope, viewerRef])

  useEffect(() => {
    const moveView = ({ detail }) => {
      const viewer = viewerRef.current
      switch (detail?.op) {
        case 'fit':
          fit()
          announce('Showing the whole drawing')
          break
        case 'zoom_in':
        case 'zoom_out':
          zoomViewer(viewer, detail.op === 'zoom_in' ? ZOOM_IN : ZOOM_OUT)
          break
        case 'zoom_to_layer': {
          const intake = latest.current.intake
          const name = findLayerName(intake?.layers, detail.layer)
          if (name === null) {
            announce(`No layer named ${detail.layer} in this drawing`)
            break
          }
          pushView()
          const bounds = layerBounds(intake, name)
          announce(bounds && viewer?.frame?.(bounds, UP_LAYER_SHARE) === true
            ? `Showing layer ${name}` : 'That layer has nothing to show')
          break
        }
      }
    }
    window.addEventListener(VIEW_CONTROL_EVENT, moveView)
    return () => window.removeEventListener(VIEW_CONTROL_EVENT, moveView)
  }, [announce, fit, pushView, viewerRef])

  return { pushView, fit, back, up, jump, syncScope, announcement }
}

export function ViewCluster({ viewerRef, onFit = null, canBack = false, onBack = null, onUp = null, measureActive = false, onToggleMeasure = null, announcement = '' }) {
  const backReasonId = useId()
  const fit = typeof onFit === 'function' ? onFit : () => viewerRef.current?.setView?.('home')
  return (
    <>
      {/* The viewport strip: fit / back / up / zoom / measure, then the view mode the
          Viewer actually renders (2D wireframe; there is no other mode, so
          it is a readout, never a fake dropdown). */}
      <div className="cockpit-view" role="toolbar" aria-label="View" data-testid="cockpit-view">
        <button type="button" onClick={fit} aria-label="Fit drawing to view" title="Fit to view">
          <CockpitIcon id="fit" fallback="Fit" size="strip" />
        </button>
        {typeof onBack === 'function' ? (
          // aria-disabled, never `disabled`: an empty Back stays in the Tab
          // order and keeps focus, and says why it does nothing.
          <button
            type="button"
            className="cockpit-view-word"
            data-view="back"
            aria-label="Back to the previous view"
            aria-disabled={canBack ? undefined : 'true'}
            aria-describedby={canBack ? undefined : backReasonId}
            title={canBack ? 'Back to the previous view' : BACK_UNAVAILABLE}
            onClick={() => { if (canBack) onBack() }}
          >
            <span className="ci-word" aria-hidden="true">Back</span>
          </button>
        ) : null}
        {typeof onUp === 'function' ? (
          <button type="button" className="cockpit-view-word" data-view="up" aria-label="Up one level" title="Up one level" onClick={() => onUp()}>
            <span className="ci-word" aria-hidden="true">Up</span>
          </button>
        ) : null}
        {typeof onBack === 'function' ? <span id={backReasonId} hidden>{BACK_UNAVAILABLE}</span> : null}
        <button type="button" onClick={() => zoomViewer(viewerRef.current, ZOOM_IN)} aria-label="Zoom in" title="Zoom in">
          <CockpitIcon id="zoom-in" fallback="+" size="strip" />
        </button>
        <button type="button" onClick={() => zoomViewer(viewerRef.current, ZOOM_OUT)} aria-label="Zoom out" title="Zoom out">
          <CockpitIcon id="zoom-out" fallback="−" size="strip" />
        </button>
        {typeof onToggleMeasure === 'function' ? (
          <button
            type="button"
            className="cockpit-view-word"
            data-view="measure"
            aria-label="Measure distance"
            aria-pressed={measureActive}
            title={measureActive ? 'Exit Measure (Esc)' : 'Measure distance between two points (M)'}
            onClick={() => onToggleMeasure()}
          >
            <span className="ci-word" aria-hidden="true">Measure</span>
          </button>
        ) : null}
        <span className="cockpit-view-mode" aria-label="View mode">
          <CockpitIcon id="wireframe" fallback="WF" size="strip" />
          Wireframe 2D
        </span>
      </div>
      {typeof onBack === 'function' || typeof onUp === 'function' ? (
        <LiveRegion role="status" visuallyHidden={HIDE_WITH_STYLE} data-testid="cockpit-view-live">{announcement}</LiveRegion>
      ) : null}
      {/* The view cube: TOP is the only view this 2D viewer has, so the cube
          is a readout of that fact with the compass around it. */}
      <div className="cockpit-cube-wrap" aria-hidden="true">
        <span className="cockpit-cube-n">N</span>
        <span className="cockpit-cube-w">W</span>
        <span className="cockpit-cube"><span>TOP</span></span>
        <span className="cockpit-cube-e">E</span>
        <span className="cockpit-cube-s">S</span>
      </div>
      <div className="cockpit-cube-wcs" aria-hidden="true"><span>WCS</span><span>▾</span></div>
    </>
  )
}

// Live cursor coordinates over the drawing ground. Listens on the GROUND
// node (the portal target) so only pointer traffic that actually reaches the
// drawing through the console's punch-through counts; over a painted pane
// the readout simply holds, and leaving the ground clears it.
export function useCursorReadout(ground, viewerRef, refs, canvasSelector = null, unitAbbr = 'u') {
  const unitAbbrRef = useRef(unitAbbr)
  unitAbbrRef.current = unitAbbr
  useEffect(() => {
    if (!ground || typeof window === 'undefined') return undefined
    let frame = 0
    let last = null
    let offCanvas = false
    const write = () => {
      frame = 0
      const viewer = viewerRef.current
      if (!viewer || !last) return
      const point = typeof viewer.unproject === 'function' ? viewer.unproject(last.x, last.y) : null
      if (refs.x.current) refs.x.current.textContent = point && Number.isFinite(point.x) ? formatCoordinate(point.x) : '·'
      if (refs.y.current) refs.y.current.textContent = point && Number.isFinite(point.y) ? formatCoordinate(point.y) : '·'
      const pose = typeof viewer.getPose === 'function' ? viewer.getPose() : null
      const scale = formatScale(pose?.worldPerPixel, unitAbbrRef.current)
      if (refs.scale.current) refs.scale.current.textContent = scale === '·' ? '·' : scale
    }
    const onMove = (event) => {
      const target = event.target
      if (canvasSelector != null && !(target instanceof Element && ground.contains(target) && ground.contains(target.closest(canvasSelector)))) {
        if (!offCanvas) onLeave()
        offCanvas = true
        return
      }
      offCanvas = false
      last = { x: event.clientX, y: event.clientY }
      if (!frame) frame = window.requestAnimationFrame(write)
    }
    const onLeave = () => {
      last = null
      if (refs.x.current) refs.x.current.textContent = '·'
      if (refs.y.current) refs.y.current.textContent = '·'
    }
    ground.addEventListener('pointermove', onMove, { passive: true })
    ground.addEventListener('pointerleave', onLeave)
    return () => {
      if (frame) window.cancelAnimationFrame(frame)
      ground.removeEventListener('pointermove', onMove)
      ground.removeEventListener('pointerleave', onLeave)
    }
  }, [ground, viewerRef, refs, canvasSelector])
}

// The status bar's left end (W4e slice I): the reference's Model tab, the
// drawing's name tab, and +. Model is the only space this viewer has, so the
// tab is a readout; the name tab is the same drawing the document band
// shows; + opens the project board inside the current workspace profile.
export function StatusTabs({ name = '', onStart = null }) {
  return (
    <span className="cockpit-status-tabs" data-testid="cockpit-status-tabs">
      <span className="foot-model-tab" aria-label="Model space">Model</span>
      {name ? <span className="foot-doc-tab">{name}</span> : null}
      {onStart ? (
        <button type="button" className="foot-doc-add" aria-label="Open the project board" title="Project board" onClick={onStart}>+</button>
      ) : null}
    </span>
  )
}

// A status-bar REGION (P1 studio-shell pass).
//
// The reference's bar is not a run of equal cells: the document tabs own the
// left end and the drafting instruments own the right, with a gap between,
// and ours carries a third group the reference has no equivalent for · the
// honesty signals (backend, solver, catalog fold, build). Flex `order` alone
// arranged those three into ONE continuous strip: measured on the studio at
// 1512x950 before this pass, every segment from x=505 to x=1504 was an
// unbroken run of identical 1px #383838-separated cells on one transparent
// ground, so a coordinate readout and a build hash read as neighbours.
//
// So each group is a real element here, and the boundary is a region edge
// with its own ground. `on` is the gate: OFF, this renders a fragment and
// contributes NO element, which is how the old shell's flat status bar (and
// every non-drafting surface) keeps its DOM byte-identical. Nothing is
// conditional inside the region, so the branch is one comparison per render.
export function FootRegion({ on, name, children }) {
  if (!on) return <>{children}</>
  return (
    <span className={`foot-region foot-region-${name}`} data-testid={`foot-region-${name}`}>
      {children}
    </span>
  )
}

// `source` names who owns a live toggle: 'engine' modes come from
// StatusModesBridge, 'viewer' modes from ViewerGrid; no source stays disabled.
const STATUS_TOGGLES = Object.freeze([
  { id: 'snap', label: 'Snap mode', icon: 'snap', effect: 'moves the cursor in fixed steps' },
  { id: 'grid', label: 'Grid display', icon: 'grid', source: 'viewer', effect: 'shows a reference grid behind the drawing' },
  { id: 'ortho', label: 'Ortho mode', icon: 'ortho', source: 'engine', key: 'F8', effect: 'locks drawing to horizontal and vertical' },
  { id: 'polar', label: 'Polar tracking', icon: 'polar', effect: 'guides the cursor along set angles' },
  { id: 'osnap', label: 'Object snap', icon: 'osnap', source: 'engine', key: 'F3', effect: 'locks the cursor onto existing geometry, like endpoints and midpoints' },
])
const TOGGLE_REASON = 'not in the browser viewer yet'

function toggleLive(toggle, state) {
  if (toggle.source === 'engine') return state.live
  if (toggle.source === 'viewer') return typeof state[toggle.id] === 'boolean'
  return false
}

// The grid's minor step in drawing units: the smallest 1-2-5 step whose
// spacing is at least `minPx` screen pixels, so lines never crowd at any zoom.
// Major lines fall every fifth minor step. Null on a missing or bad scale.
export const GRID_MIN_PX = 12
export function gridStep(worldPerPixel, minPx = GRID_MIN_PX) {
  if (!Number.isFinite(worldPerPixel) || worldPerPixel <= 0 || !Number.isFinite(minPx) || minPx <= 0) return null
  const raw = worldPerPixel * minPx
  const decade = 10 ** Math.floor(Math.log10(raw))
  if (!Number.isFinite(decade) || decade <= 0) return null
  const minor = [1, 2, 5, 10].map((m) => decade * m).find((step) => step >= raw * (1 - 1e-9))
  return { minor, major: minor * 5 }
}

// Pure layout for the grid layer: tile sizes and offsets in CSS pixels so the
// world lines x = k*step and y = k*step pass through `origin`, the client
// position of world (0, 0). `box` is the layer's own client rect.
export function gridLayout(origin, worldPerPixel, box) {
  const step = gridStep(worldPerPixel)
  if (!step || !origin || !box || ![origin.x, origin.y, box.left, box.top].every(Number.isFinite)) return null
  const minorPx = step.minor / worldPerPixel
  const majorPx = step.major / worldPerPixel
  const mod = (value, size) => ((value % size) + size) % size
  const ox = origin.x - box.left, oy = origin.y - box.top
  return {
    step: Number(step.minor.toPrecision(6)),
    minorPx, majorPx,
    minorX: mod(ox, minorPx), minorY: mod(oy, minorPx),
    majorX: mod(ox, majorPx), majorY: mod(oy, majorPx),
  }
}

const GRID_MINOR_LINE = 'rgba(255, 255, 255, 0.06)'
const GRID_MAJOR_LINE = 'rgba(255, 255, 255, 0.13)'
const GRID_IMAGE = [GRID_MAJOR_LINE, GRID_MAJOR_LINE, GRID_MINOR_LINE, GRID_MINOR_LINE]
  .map((color, i) => `linear-gradient(to ${i % 2 ? 'bottom' : 'right'}, ${color} 1px, transparent 1px)`).join(', ')

// One DOM write per camera publish, never React state. A tilted camera (the
// 3D sculpture view) or a pose before layout clears the layer: a flat grid
// would lie about a view that is not top-down.
export function paintGrid(layer, viewer, pose) {
  if (!layer) return false
  const position = pose?.position, target = pose?.target
  const flat = Array.isArray(position) && Array.isArray(target)
    && Math.hypot(position[0] - target[0], position[1] - target[1]) <= 1e-3 * Math.max(1, Math.abs(position[2] - target[2]))
  const origin = flat && typeof viewer?.project === 'function' ? viewer.project(0, 0) : null
  const layout = origin ? gridLayout(origin, pose.worldPerPixel, layer.getBoundingClientRect()) : null
  if (!layout) {
    layer.style.backgroundImage = ''
    layer.style.backgroundSize = ''
    layer.style.backgroundPosition = ''
    layer.removeAttribute('data-grid-step')
    return false
  }
  const { minorPx, majorPx } = layout
  layer.style.backgroundImage = GRID_IMAGE
  layer.style.backgroundSize = `${majorPx}px ${majorPx}px, ${majorPx}px ${majorPx}px, ${minorPx}px ${minorPx}px, ${minorPx}px ${minorPx}px`
  layer.style.backgroundPosition = `${layout.majorX}px ${layout.majorY}px, ${layout.majorX}px ${layout.majorY}px, ${layout.minorX}px ${layout.minorY}px, ${layout.minorX}px ${layout.minorY}px`
  layer.setAttribute('data-grid-step', String(layout.step))
  return true
}

const GRID_LAYER_STYLE = Object.freeze({ position: 'absolute', inset: 0, zIndex: -1, pointerEvents: 'none' })

// GRID display, owned by the viewer (no engine involved): publishes
// { grid } on cockpit:modes, answers cockpit:modes-request, flips on a
// cockpit:mode-toggle for 'grid', and publishes { grid: null } when it goes
// away so the status bar disables the toggle again. While on, it portals one
// layer into the drawing ground BEHIND the transparent viewer canvas
// (z-index -1 inside the ground's stacking context), anchored to world (0, 0)
// and repainted from the viewer's camera channel, so it pans and zooms with
// the drawing.
export function ViewerGrid({ ground, viewerRef }) {
  const [on, setOn] = useState(false)
  const current = useRef(on)
  current.current = on
  const layer = useRef(null)

  useEffect(() => {
    if (typeof window === 'undefined') return
    window.dispatchEvent(new CustomEvent('cockpit:modes', { detail: { grid: on } }))
  }, [on])

  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onRequest = () => window.dispatchEvent(new CustomEvent('cockpit:modes', { detail: { grid: current.current } }))
    const onToggle = ({ detail }) => {
      if (detail && typeof detail === 'object' && detail.id === 'grid') setOn((value) => !value)
    }
    window.addEventListener('cockpit:modes-request', onRequest)
    window.addEventListener('cockpit:mode-toggle', onToggle)
    return () => {
      window.removeEventListener('cockpit:modes-request', onRequest)
      window.removeEventListener('cockpit:mode-toggle', onToggle)
      window.dispatchEvent(new CustomEvent('cockpit:modes', { detail: { grid: null } }))
    }
  }, [])

  const attached = on && typeof Element !== 'undefined' && ground instanceof Element
  useEffect(() => {
    if (!attached || typeof window === 'undefined') return undefined
    let api = null, off = null, frame = 0, stopped = false
    const paint = (snapshot) => { paintGrid(layer.current, api, snapshot?.pose) }
    // The Viewer is lazy, so its ref can attach after this effect runs:
    // retry once per frame until a camera channel exists, then stop polling.
    const attach = () => {
      frame = 0
      if (stopped) return
      const next = viewerRef?.current ?? null
      if (next !== api) {
        off?.()
        off = null
        api = next
        if (typeof api?.subscribeCamera === 'function') off = api.subscribeCamera(paint)
        else paint(null)
      }
      if (!off) frame = window.requestAnimationFrame(attach)
    }
    attach()
    return () => {
      stopped = true
      if (frame) window.cancelAnimationFrame(frame)
      off?.()
    }
  }, [attached, ground, viewerRef])

  if (!attached) return null
  return createPortal(
    <div ref={layer} className="viewer-grid" data-testid="viewer-grid" aria-hidden="true" style={GRID_LAYER_STYLE} />,
    ground,
  )
}

async function requestFullscreen() {
  const root = document.documentElement
  if (document.fullscreenElement) await document.exitFullscreen()
  else await root.requestFullscreen()
}

// The status bar's right end: the reference's drafting toggles. This viewer
// mirrors real ORTHO and OSNAP through StatusModesBridge window events and
// real GRID through ViewerGrid on the same cockpit:modes path; snap and
// polar stay disabled. Fullscreen is also real. An engine detail carries
// `live`; a viewer detail carries `grid` (null when the grid owner is gone).
// B1b: a publication's snap fields. Absent (an older bridge) reads as the
// defaults; present, even as an explicit undefined, they must be a whole
// mode mask inside ALL_SNAP_MODES and a boolean, or the whole detail is
// dropped. The range check matters: isSnapModeMask's bitwise test truncates
// to 32 bits, so 2 ** 32 would otherwise read as no modes.
const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object, key)
function validSnapFields(detail) {
  if (hasOwn(detail, 'snapModes')) {
    const value = detail.snapModes
    if (!Number.isSafeInteger(value) || value < 0 || value > ALL_SNAP_MODES || !isSnapModeMask(value)) return false
  }
  return !hasOwn(detail, 'snapLimited') || typeof detail.snapLimited === 'boolean'
}
const OFFLINE_ENGINE = Object.freeze({ live: false, ortho: false, osnap: true, snapModes: DEFAULT_SNAP_MODES, snapLimited: false })
const requestSnapMode = (kind, enabled) => {
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('cockpit:osnap-mode-set', { detail: { kind, enabled } }))
}

export function StatusToggles() {
  const [state, setState] = useState({ ...OFFLINE_ENGINE, grid: null })
  const [fullscreenMessage, setFullscreenMessage] = useState('')
  const fullscreenSupported = typeof document !== 'undefined' && document.fullscreenEnabled !== false && typeof document.documentElement.requestFullscreen === 'function'
  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onModes = ({ detail }) => {
      if (!detail || typeof detail !== 'object') return
      const hasGrid = Object.prototype.hasOwnProperty.call(detail, 'grid')
      if (hasGrid && detail.grid !== null && typeof detail.grid !== 'boolean') return
      const hasEngine = typeof detail.live === 'boolean'
      if (hasEngine && detail.live && (typeof detail.ortho !== 'boolean' || typeof detail.osnap !== 'boolean')) return
      if (!validSnapFields(detail)) return
      if (!hasGrid && !hasEngine) return
      setState((previous) => ({
        ...(!hasEngine
          ? { live: previous.live, ortho: previous.ortho, osnap: previous.osnap, snapModes: previous.snapModes, snapLimited: previous.snapLimited }
          : detail.live
            ? {
              live: true, ortho: detail.ortho, osnap: detail.osnap,
              snapModes: hasOwn(detail, 'snapModes') ? detail.snapModes : DEFAULT_SNAP_MODES,
              snapLimited: hasOwn(detail, 'snapLimited') ? detail.snapLimited : false,
            }
            : OFFLINE_ENGINE),
        grid: hasGrid ? detail.grid : previous.grid,
      }))
    }
    window.addEventListener('cockpit:modes', onModes)
    window.dispatchEvent(new CustomEvent('cockpit:modes-request'))
    return () => window.removeEventListener('cockpit:modes', onModes)
  }, [])
  return (
    <span className="cockpit-status-toggles" role="toolbar" aria-label="Drafting settings" data-testid="cockpit-status-toggles">
      {STATUS_TOGGLES.map((t) => toggleLive(t, state) ? (
        <Fragment key={t.id + '-live'}>
          <button
            type="button"
            data-toggle={t.id}
            aria-pressed={state[t.id]}
            title={`${t.label} ${state[t.id] ? 'on' : 'off'}${t.key ? ` (${t.key})` : ''}. ${t.effect[0].toUpperCase() + t.effect.slice(1)}.`}
            aria-label={t.label}
            onClick={() => {
              if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('cockpit:mode-toggle', { detail: { id: t.id } }))
            }}
          >
            <CockpitIcon id={t.icon} fallback={t.label} size="strip" />
          </button>
          {/* B1b: the mode menu rides beside the live OSNAP master only, so
              the offline bar keeps its exact DOM; the polite line speaks
              only when the limitation changes. */}
          {t.id === 'osnap' ? (
            <>
              <ObjectSnapMenu snapModes={state.snapModes} snapLimited={state.snapLimited} onSetMode={requestSnapMode} />
              <span className="cockpit-osnap-limited" role="status" aria-live="polite" data-testid="cockpit-osnap-limited">
                {state.snapLimited ? SNAP_LIMITED_SENTENCE : ''}
              </span>
            </>
          ) : null}
        </Fragment>
      ) : (
        <button
          key={t.id}
          type="button"
          data-toggle={t.id}
          disabled
          title={`${t.label}: ${t.effect}. ${TOGGLE_REASON[0].toUpperCase() + TOGGLE_REASON.slice(1)}.`}
          aria-label={`${t.label} (unavailable: ${TOGGLE_REASON})`}
        >
          <CockpitIcon id={t.icon} fallback={t.label} size="strip" />
        </button>
      ))}
      <button type="button" data-toggle="fullscreen" disabled={!fullscreenSupported}
        title={fullscreenSupported ? 'Fullscreen' : 'Fullscreen is not available in this browser.'}
        aria-label="Toggle fullscreen" aria-description={!fullscreenSupported ? 'Fullscreen is not available in this browser.' : undefined}
        onClick={async () => {
          setFullscreenMessage('')
          try { await requestFullscreen() }
          catch { setFullscreenMessage(humanizeError('Fullscreen could not be opened or closed. Try again.')) }
        }}>
        <CockpitIcon id="fullscreen" fallback="Full" size="strip" />
      </button>
      {!fullscreenSupported && 'Fullscreen is not available in this browser.'}
      {fullscreenMessage && <span role="status">{fullscreenMessage}</span>}
    </span>
  )
}

// Count the document's total layers consistently across the header, dock,
// and footer, falling back to source facts when no layer table is available.
export function drawingLayerNames(drawing) {
  return Array.isArray(drawing?.layers) ? drawing.layers
    : Object.keys(drawing?.sourceSummary?.countsByLayer || {})
}

const MEASURE_CLICK_MOVE_PX = 5
const MEASURE_CLICK_MAX_MS = 500
const MEASURE_SNAP_PX = 10

// Read-only Measure tool mode (CAD-12). Uses the viewer's own unproject/project
// raycast surface and pointPicking's snap index/marker, renders a screen-space
// overlay line plus midpoint label (distance, delta X, delta Y) locked to camera
// pan/zoom, clears on Esc, and never writes to the drawing or engine history.
export function ViewerMeasure({
  active = false,
  onActiveChange = null,
  ground = null,
  viewerRef = null,
  intake = null,
  visibleLayers = null,
  canvasSelector = null,
}) {
  const units = useMemo(() => formatDrawingUnits(intake), [intake])
  const unitsRef = useRef(units)
  unitsRef.current = units

  const onActiveChangeRef = useRef(onActiveChange)
  onActiveChangeRef.current = onActiveChange
  const canvasSelectorRef = useRef(canvasSelector)
  canvasSelectorRef.current = canvasSelector

  const osnapRef = useRef(true)
  const snapModesRef = useRef(DEFAULT_SNAP_MODES)
  const snapIndexRef = useRef(null)
  const pointsRef = useRef({ p1: null, p2: null, preview: null })
  const layerRef = useRef(null)
  const lineRef = useRef(null)
  const dot1Ref = useRef(null)
  const dot2Ref = useRef(null)
  const labelRef = useRef(null)
  const distRef = useRef(null)
  const deltaRef = useRef(null)

  const [hint, setHint] = useState('Measure: pick first point (Esc to cancel)')
  const [announcement, setAnnouncement] = useState('')

  const paintOverlay = useCallback((viewer) => {
    const layer = layerRef.current
    const line = lineRef.current
    const dot1 = dot1Ref.current
    const dot2 = dot2Ref.current
    const label = labelRef.current
    if (!layer || !line || !dot1 || !dot2 || !label) return
    const { p1, p2, preview } = pointsRef.current
    const end = p2 || preview
    if (!p1 || !end || !viewer || typeof viewer.project !== 'function') {
      line.setAttribute('visibility', 'hidden')
      dot1.setAttribute('visibility', 'hidden')
      dot2.setAttribute('visibility', 'hidden')
      label.hidden = true
      return
    }
    const rect = layer.getBoundingClientRect()
    if (!rect || rect.width <= 0 || rect.height <= 0) return
    const a = viewer.project(p1[0], p1[1])
    const b = viewer.project(end[0], end[1])
    if (!a || !b || ![a.x, a.y, b.x, b.y].every(Number.isFinite)) {
      line.setAttribute('visibility', 'hidden')
      dot1.setAttribute('visibility', 'hidden')
      dot2.setAttribute('visibility', 'hidden')
      label.hidden = true
      return
    }
    const x1 = a.x - rect.left
    const y1 = a.y - rect.top
    const x2 = b.x - rect.left
    const y2 = b.y - rect.top
    line.setAttribute('x1', String(x1))
    line.setAttribute('y1', String(y1))
    line.setAttribute('x2', String(x2))
    line.setAttribute('y2', String(y2))
    line.setAttribute('data-locked', p2 ? 'true' : 'false')
    line.setAttribute('visibility', 'visible')
    dot1.setAttribute('cx', String(x1))
    dot1.setAttribute('cy', String(y1))
    dot1.setAttribute('visibility', 'visible')
    dot2.setAttribute('cx', String(x2))
    dot2.setAttribute('cy', String(y2))
    dot2.setAttribute('visibility', 'visible')

    const readout = formatMeasureReadout(p1, end, unitsRef.current)
    if (!readout) {
      label.hidden = true
      return
    }
    if (distRef.current) distRef.current.textContent = readout.distanceText
    if (deltaRef.current) deltaRef.current.textContent = readout.deltaText
    label.dataset.distance = String(readout.distance)
    label.dataset.dx = String(readout.dx)
    label.dataset.dy = String(readout.dy)
    label.dataset.units = readout.suffix
    label.dataset.locked = p2 ? 'true' : 'false'
    label.hidden = false
    const midX = Math.max(84, Math.min(rect.width - 84, (x1 + x2) / 2))
    const midY = Math.max(42, Math.min(rect.height - 42, (y1 + y2) / 2))
    label.style.transform = `translate(${midX}px, ${midY}px) translate(-50%, -120%)`
  }, [])

  const clearMeasure = useCallback(() => {
    pointsRef.current = { p1: null, p2: null, preview: null }
    viewerRef?.current?.setSnapMarker?.(null)
    paintOverlay(viewerRef?.current)
    setHint('Measure: pick first point (Esc to cancel)')
    setAnnouncement('')
    onActiveChangeRef.current?.(false)
  }, [paintOverlay, viewerRef])

  useEscapeOwner('measure', active, clearMeasure, { layer: 'command' })

  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onModes = ({ detail }) => {
      if (!detail || typeof detail !== 'object' || typeof detail.live !== 'boolean') return
      if (!validSnapFields(detail)) return
      if (detail.live) {
        if (typeof detail.osnap === 'boolean') osnapRef.current = detail.osnap
        snapModesRef.current = hasOwn(detail, 'snapModes') ? detail.snapModes : DEFAULT_SNAP_MODES
      } else {
        osnapRef.current = true
        snapModesRef.current = DEFAULT_SNAP_MODES
      }
    }
    window.addEventListener('cockpit:modes', onModes)
    window.dispatchEvent(new CustomEvent('cockpit:modes-request'))
    return () => window.removeEventListener('cockpit:modes', onModes)
  }, [])

  useEffect(() => {
    if (!active) {
      snapIndexRef.current = null
      pointsRef.current = { p1: null, p2: null, preview: null }
      viewerRef?.current?.setSnapMarker?.(null)
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('cockpit:measure-active', { detail: { active: false } }))
      }
      return undefined
    }
    snapIndexRef.current = buildSnapIndex(intakeToSnapEntities(intake, visibleLayers))
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('cockpit:measure-active', { detail: { active: true } }))
      window.dispatchEvent(new CustomEvent('cockpit:modes-request'))
    }
    return undefined
  }, [active, intake, visibleLayers, viewerRef])

  useEffect(() => {
    if (!active || typeof window === 'undefined') return undefined
    const onArmed = ({ detail }) => {
      if (detail !== null && detail !== undefined) clearMeasure()
    }
    window.addEventListener('cockpit:armed', onArmed)
    return () => window.removeEventListener('cockpit:armed', onArmed)
  }, [active, clearMeasure])

  useEffect(() => {
    if (active) paintOverlay(viewerRef?.current)
  }, [active, units, paintOverlay, viewerRef])

  const attached = active && typeof Element !== 'undefined' && ground instanceof Element
  useEffect(() => {
    if (!attached || typeof window === 'undefined') return undefined
    ground.dataset.cockpitMeasuring = '1'
    let api = null
    let off = null
    let attachFrame = 0
    let stopped = false
    const onCamera = () => { paintOverlay(api) }
    const attach = () => {
      attachFrame = 0
      if (stopped) return
      const next = viewerRef?.current ?? null
      if (next !== api) {
        off?.()
        off = null
        api = next
        if (typeof api?.subscribeCamera === 'function') off = api.subscribeCamera(onCamera)
        else paintOverlay(api)
      }
      if (!off) attachFrame = window.requestAnimationFrame(attach)
    }
    attach()

    let down = null
    let moveFrame = 0
    let last = null
    let offCanvas = false
    let markerShown = false
    let markerX = NaN
    let markerY = NaN
    let markerKind = ''
    let markerSize = NaN

    const onCanvas = (event) => {
      const selector = canvasSelectorRef.current
      if (selector == null) return true
      const target = event.target
      return target instanceof Element && ground.contains(target) && ground.contains(target.closest(selector))
    }

    const showMarker = (v, hit) => {
      if (hit) {
        if (!markerShown || hit.x !== markerX || hit.y !== markerY || hit.kind !== markerKind || hit.tol !== markerSize) {
          v.setSnapMarker?.({ x: hit.x, y: hit.y, kind: hit.kind }, hit.tol)
          markerShown = true; markerX = hit.x; markerY = hit.y; markerKind = hit.kind; markerSize = hit.tol
        }
      } else if (markerShown) {
        v.setSnapMarker?.(null)
        markerShown = false; markerX = NaN; markerY = NaN; markerKind = ''; markerSize = NaN
      }
    }

    const snapAt = (v, cx, cy, p, anchor) => {
      const index = snapIndexRef.current
      if (!osnapRef.current || !p || !index) return null
      const q = v.unproject(cx + MEASURE_SNAP_PX, cy)
      const tol = q ? Math.hypot(q.x - p.x, q.y - p.y) : 0
      const hit = snapPoint(index, p.x, p.y, tol, { modes: snapModesRef.current, anchor })
      if (!hit) return null
      return { ...hit, tol }
    }

    const drawMove = () => {
      moveFrame = 0
      const v = viewerRef?.current
      if (!v || !last || typeof v.unproject !== 'function') return
      const p = v.unproject(last.x, last.y)
      if (!p) { showMarker(v, null); return }
      const { p1, p2 } = pointsRef.current
      const anchor = p1 && !p2 ? p1 : null
      const hit = snapAt(v, last.x, last.y, p, anchor)
      showMarker(v, hit)
      if (p1 && !p2) {
        pointsRef.current.preview = hit ? [hit.x, hit.y] : [p.x, p.y]
        paintOverlay(v)
      }
    }

    const onMove = (event) => {
      if (!onCanvas(event)) {
        if (!offCanvas) {
          offCanvas = true
          last = null
          const v = viewerRef?.current
          if (v) showMarker(v, null)
        }
        return
      }
      offCanvas = false
      last = { x: event.clientX, y: event.clientY }
      if (!moveFrame) moveFrame = window.requestAnimationFrame(drawMove)
    }

    const onDown = (event) => {
      if (!onCanvas(event) || event.button !== 0) { down = null; return }
      down = { x: event.clientX, y: event.clientY, t: performance.now() }
    }

    const onUp = (event) => {
      if (!onCanvas(event) || !down) { down = null; return }
      const moved = Math.hypot(event.clientX - down.x, event.clientY - down.y)
      const dt = performance.now() - down.t
      down = null
      if (moved >= MEASURE_CLICK_MOVE_PX || dt >= MEASURE_CLICK_MAX_MS) return
      const v = viewerRef?.current
      if (!v || typeof v.unproject !== 'function') return
      const p = v.unproject(event.clientX, event.clientY)
      if (!p) return
      const { p1, p2 } = pointsRef.current
      const anchor = p1 && !p2 ? p1 : null
      const hit = snapAt(v, event.clientX, event.clientY, p, anchor)
      const pt = hit ? [hit.x, hit.y] : [p.x, p.y]
      if (!p1 || p2) {
        pointsRef.current = { p1: pt, p2: null, preview: pt }
        setHint('Measure: pick second point (Esc to cancel)')
        paintOverlay(v)
      } else {
        pointsRef.current = { p1, p2: pt, preview: null }
        showMarker(v, null)
        setHint('Click to measure again · Esc to clear')
        paintOverlay(v)
        const readout = formatMeasureReadout(p1, pt, unitsRef.current)
        if (readout) setAnnouncement(readout.summary)
      }
    }

    const onLeave = () => {
      last = null
      const v = viewerRef?.current
      if (v) showMarker(v, null)
    }

    const onCancel = () => {
      down = null
      onLeave()
    }

    ground.addEventListener('pointermove', onMove, { passive: true })
    ground.addEventListener('pointerdown', onDown)
    ground.addEventListener('pointerup', onUp)
    ground.addEventListener('pointerleave', onLeave)
    ground.addEventListener('pointercancel', onCancel)
    window.addEventListener('pointercancel', onCancel)
    return () => {
      stopped = true
      if (attachFrame) window.cancelAnimationFrame(attachFrame)
      if (moveFrame) window.cancelAnimationFrame(moveFrame)
      off?.()
      ground.removeEventListener('pointermove', onMove)
      ground.removeEventListener('pointerdown', onDown)
      ground.removeEventListener('pointerup', onUp)
      ground.removeEventListener('pointerleave', onLeave)
      ground.removeEventListener('pointercancel', onCancel)
      window.removeEventListener('pointercancel', onCancel)
      delete ground.dataset.cockpitMeasuring
      const v = viewerRef?.current
      if (v) showMarker(v, null)
    }
  }, [attached, ground, viewerRef, paintOverlay])

  if (!attached) return null
  return createPortal(
    <div ref={layerRef} className="viewer-measure-layer" data-testid="viewer-measure-overlay">
      <svg className="viewer-measure-svg" aria-hidden="true">
        <line ref={lineRef} className="viewer-measure-line" visibility="hidden" />
        <circle ref={dot1Ref} className="viewer-measure-dot" r="4" visibility="hidden" />
        <circle ref={dot2Ref} className="viewer-measure-dot" r="4" visibility="hidden" />
      </svg>
      <div ref={labelRef} className="viewer-measure-label" data-testid="viewer-measure-label" hidden>
        <span ref={distRef} className="viewer-measure-dist" />
        <span ref={deltaRef} className="viewer-measure-delta" />
      </div>
      <div className="viewer-measure-hint" data-testid="viewer-measure-hint">{hint}</div>
      <LiveRegion role="status" visuallyHidden={HIDE_WITH_STYLE} data-testid="viewer-measure-live">{announcement}</LiveRegion>
    </div>,
    ground,
  )
}

export function DraftingStatus({ ground, viewerRef, review, commandLine, modes, localCad, eligible, onConnect, onDisconnect }) {
  const { status, drawing } = localCad
  const stopped = status === 'stopped'
  const lock = stopped && (notYetAvailable('profile.cad.connect-autocad') || notYetAvailable('cad.connect-autocad'))
  const activate = eligible && !lock ? (stopped ? onConnect : onDisconnect) : undefined
  const action = stopped ? 'AutoCAD live view' : 'Disconnect'
  const word = status === 'connected' ? 'connected'
    : status === 'connecting' ? 'connecting'
      : status === 'waiting' ? 'waiting for a drawing'
        : stopped ? 'not connected' : 'not found on this computer'

  return (
    <CadStatusBar
      unitsLabel={null}
      spaceLabel={viewerRef.current?.getViewMode?.() === '3d' ? '3D orbit' : 'Model'}
      target={{
        label: 'AutoCAD',
        ariaLabel: 'Target AutoCAD',
        onActivate: onConnect,
        disabled: !stopped || !activate,
      }}
      connection={{
        word,
        narrowWord: `CAD: ${word}`,
        tone: status === 'connected' ? 'ok' : status === 'unreachable' ? 'bad' : stopped ? 'idle' : 'info',
        title: lock || (status === 'connected' ? `Connected to AutoCAD · ${drawing ?? ''}` : `AutoCAD: ${word}`),
        ariaLabel: `CADbridge ${word}${activate ? ', ' + action : ''}`,
        onActivate: activate,
      }}
      statusModes={<><ViewerGrid ground={ground} viewerRef={viewerRef} />{modes}</>}
      statusModesHidden={false}
      commandLine={commandLine}
      commandLineHidden={review}
      classNames={{
        root: 'cad-status', coords: 'cad-coords', shrink: 'cad-extra', spacer: 'cad-spacer',
        target: 'cad-host', connection: 'cad-connection', dot: 'cad-dot', slot: 'cad-slot',
        wide: 'cad-wide', narrow: 'cad-narrow',
      }}
    />
  )
}

export function CockpitStatus({ ground, viewerRef, shown = null, canvasIntake = undefined, selectedHandle = null, canvasSelector = null }) {
  const units = formatDrawingUnits(shown)
  const refs = useRef({ x: { current: null }, y: { current: null }, scale: { current: null } }).current
  useCursorReadout(ground, viewerRef, refs, canvasSelector, units.unitAbbr || 'u')
  // App repaints when the lazy Viewer reports scene readiness. Read that
  // built scene instead of expanding blocks again or counting source rows.
  // GAPS 47 (film take 4): the scene is judged against the intake the Viewer
  // actually draws (its applyVersion override over its prop), not the
  // owner's engine record, which is a new object after Save while the canvas
  // keeps its own; that mismatch left "Drawing preview not ready" up for the
  // rest of the session. `shown` still gates whether the count shows at all.
  const scene = viewerRef?.current?.getDrawingScene?.()
  const sceneFor = canvasIntake === undefined ? shown : canvasIntake
  const stats = scene?.ready && sceneFor != null && scene.intake === sceneFor ? scene.renderStats : null
  const layerCount = drawingLayerNames(shown).length
  const layers = stats && `${layerCount} ${layerCount === 1 ? 'layer' : 'layers'}`
  const markers = stats?.markerReferences > 0
    ? ` · ${stats.markerReferences} block ${stats.markerReferences === 1 ? 'reference' : 'references'} shown as markers` : ''
  return (
    <span className="cockpit-status" data-testid="cockpit-status">
      <span className="cockpit-coord">X <b ref={(el) => { refs.x.current = el }}>·</b></span>
      {' · '}
      <span className="cockpit-coord">Y <b ref={(el) => { refs.y.current = el }}>·</b></span>
      {' · '}
      <span className="cockpit-scale">Scale <b ref={(el) => { refs.scale.current = el }}>·</b></span>
      {' · '}
      <span className="cockpit-units" data-testid="cockpit-units" data-units-known={units.known ? 'true' : 'false'}>
        {units.label}
      </span>
      {shown && (
        <span className="cockpit-count" title={stats ? `${stats.paths} rendered paths · ${layers}${markers}` : undefined}>
          {stats ? <>{layers}
            {stats.omitted > 0 && <> · preview limited</>}
          </> : 'Drawing preview not ready'}
        </span>
      )}
      <span className="cockpit-sel" data-selected={selectedHandle ? 'true' : 'false'}>
        {selectedHandle ? `sel ${selectedHandle}` : 'no selection'}
      </span>
      <ViewerGrid ground={ground} viewerRef={viewerRef} />
    </span>
  )
}
