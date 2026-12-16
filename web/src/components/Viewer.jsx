import { observationDrawingKey } from '../lib/projectDrawingObservation.js'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'
import { CAD_STATUS_CURSOR_EVENT } from '../vendor/studio-shell/CadStatusBar.jsx'
import { useEffect, useLayoutEffect, useMemo, useRef, useState, forwardRef, useImperativeHandle } from 'react'
import { applyCameraCarry, applyViewPose, cameraCarry, cameraCarryKey, cameraPose, captureCameraCarry, insertGlyphScale, nextFitState, pickLineThreshold, contentBounds, changedHandles, versionFocusBounds, resizeCameraAction, rollDrawingCamera, safeFitFrustum, safeCenterShift, safeRectCameraAction, unprojectClientToPlane } from './viewerMath.js'
import { blockDefinitions } from './viewerIntake.js'
import { drawingOrigin, finiteXY, localPositions } from './viewerLocalFrame.js'
import { vertexZ, vertexSegments } from './viewerVertexZ.js'
import { createCameraChannel } from './cameraChannel.js'
import { viewportFromCamera } from './viewerMath.js'
import { validObjectBounds } from '../lib/drawingObjectIndex.js'
import { expandBulgedPolylines, intakeDimensionPolylines, intakeRoundPolylines, projectServerBlocks } from '../cadedit/engineIntake.js'
import { partitionByDrawColor } from './entityColor.js'
import { snapMarkerSegments } from '../cadedit/snapMarker.js'
import { formatElementId } from '../lib/elementIdentity.js'
import { marqueeMode, marqueeMapping, marqueeHandles } from '../lib/marqueeSelection.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { buildSolarGraphOverlayLayer } from '../solar/solarGraphOverlayLayer.js'
import SolarRouteInspector from '../solar/SolarRouteInspector.jsx'
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { attachDoubleMiddleFit, configureCadControls, readCadMousePreset } from '../lib/cadControls.js'
import { createMaterialCache } from '../lib/materialCache.js'

// Edit-capable top-down CADViewport (CONTRACT §1/§3). Plain three.js with an
// orthographic camera + OrbitControls locked to pan+zoom (no rotate). Renders:
//   - LWPOLYLINEs  : per-layer merged fill + border (unchanged fast path)
//   - INSERTs       : a block glyph at pt, rotated by rot (deg), scaled by scale
//   - 3DFACEs       : filled triangle-pair surfaces
// Adds click-to-pick (raycast -> DWG handle -> onSelectEntity), a user-driven
// selection highlight (independent of Result overlays), an optimistic
// pending-edit ghost overlay, and a version-apply hook (applyVersion) that
// rebuilds geometry from a new intake and clears the ghost.
//
// Colors come from the calm --cv-* CSS variables (read once per build) so the
// scene stays in sync with the design tokens in styles.css.

const CLICK_MOVE_PX = 5      // pointer travel under this = click (not a pan/drag)
const CLICK_MAX_MS = 500

function observationVisible(object) {
  for (let ancestor = object; ancestor; ancestor = ancestor.parent) if (!ancestor.visible) return false
  const materials = Array.isArray(object.material) ? object.material : [object.material]
  return materials.some(material => material && material.visible !== false && material.opacity > 0)
}

function observationPrimitiveCount(object) {
  const geometry = object.geometry
  const count = geometry?.index?.count ?? geometry?.attributes.position?.count ?? 0
  return Math.floor(count / (object.isLineSegments ? 2 : 3))
}

export function recolorLayerGroups(layerGroups, colorForLayer) {
  if (!(layerGroups instanceof Map) || typeof colorForLayer !== 'function') return 0
  let updated = 0
  for (const [layer, group] of layerGroups) {
    for (const child of group.children) {
      if (child.userData?.fixedColor === true) continue
      const material = child.material
      if (typeof material?.color?.set !== 'function') continue
      const value = colorForLayer(child.userData?.colorLayer ?? layer)
      material.color.set(value)
      if (typeof material.emissive?.set === 'function') material.emissive.set(value)
      updated++
    }
  }
  return updated
}

export function addPickDescriptor(index, handle, descriptor) {
  if (!index.has(handle)) index.set(handle, [])
  index.get(handle).push(descriptor)
}

function hitHandle(hit) {
  const ud = hit.object.userData
  for (let object = hit.object; object; object = object.parent) {
    if (object.visible === false) return null
  }
  const handle = Array.isArray(ud.triHandles) ? ud.triHandles[hit.faceIndex]
    : Array.isArray(ud.lineHandles) ? ud.lineHandles[Math.floor(hit.index / 2)] : ud.handle
  return handle ?? null
}

export function pickHandleFromHits(hits) {
  for (const hit of hits) {
    const handle = hitHandle(hit)
    if (handle != null) return handle
  }
  return null
}

// Distinct handles under one click ray, nearest first (raycaster order), with
// the same visibility and attribution rules as pickHandleFromHits, so
// stackedPickOrder(hits)[0] is always the plain pick. One pass, no sort.
export function stackedPickOrder(hits) {
  const order = []
  const seen = new Set()
  for (const hit of hits) {
    const handle = hitHandle(hit)
    if (handle == null || seen.has(handle)) continue
    seen.add(handle)
    order.push(handle)
  }
  return order
}

export const STACKED_PICK_MOVE_PX = 4
export const STACKED_PICK_WINDOW_MS = 600

function sameOrder(a, b) {
  if (a.length !== b.length) return false
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false
  return true
}

// Stacked pick disambiguation: a repeat click within movePx and windowMs of the
// previous click over the same stack selects the next candidate (wrapping).
// A pointer move over movePx, a gap over windowMs, or a different stack resets
// to the nearest hit. A single or empty stack picks exactly as before.
export function createStackedPickCycle({ movePx = STACKED_PICK_MOVE_PX, windowMs = STACKED_PICK_WINDOW_MS } = {}) {
  let last = null // { x, y, t, order, index }
  return {
    pick(order, x, y, t) {
      if (!Array.isArray(order) || order.length < 2) {
        last = null
        return order?.[0] ?? null
      }
      const repeat = last !== null
        && t - last.t >= 0 && t - last.t <= windowMs
        && Math.hypot(x - last.x, y - last.y) <= movePx
        && sameOrder(last.order, order)
      const index = repeat ? (last.index + 1) % order.length : 0
      last = { x, y, t, order, index }
      return order[index]
    },
    move(x, y) {
      if (last && Math.hypot(x - last.x, y - last.y) > movePx) last = null
    },
    reset() { last = null },
  }
}

function configureControls(controls, enabled, rotate) {
  configureCadControls(controls, {
    mode: rotate ? '3d' : '2d',
    preset: readCadMousePreset(),
    enabled,
  }, THREE)
}

function readTokens() {
  const cs = getComputedStyle(document.documentElement)
  const v = (name, fallback) => {
    const raw = cs.getPropertyValue(name).trim()
    return raw || fallback
  }
  return {
    // Fallbacks mirror the committed dark values in styles.css (:root --cv-*)
    // so a failed variable resolve still renders the dark scheme, never the
    // retired light "paper" palette.
    bg: v('--cv-bg', '#0f0f11'),
    insert: v('--cv-insert', '#4f83c2'),
    face: v('--cv-face', '#4b8f68'),
    select: ENV_STUDIO_CONCEPT_C ? v('--cad-selection', '#00b4ff') : v('--cv-select', '#e7b643'),
    ghost: v('--cv-ghost', '#6b7280'),
    ghostRemove: v('--cv-ghost-remove', '#a05555'),
    danger: v('--cv-danger', '#e24947'),
    // Default color for result-overlay polylines when the envelope carries
    // none — info-blue family, off the accent/status reds and greens. The
    // token itself lives in styles.css; the fallback is the faithful hex of
    // oklch(0.72 0.12 230).
    overlay: v('--cv-overlay', '#43b2e1'),
  }
}

// Additive site-stage props (Website One Surface; defaults preserve the
// console's behavior EXACTLY when absent):
//   background      : 'transparent' -> renderer alpha:true + scene.background
//                     null (the stage grid shows through). Default: today's
//                     opaque --cv-bg scene, byte-identical.
//   controlsEnabled : false disables OrbitControls (the landing stage is a
//                     static hero, not an editor). Default true.
//   rotateEnabled   : true changes left-drag from pan to orbit. Default false,
//                     preserving the top-down CAD editor.
//   panelSculpture  : true extrudes panels in display space as a curved relief.
//                     It never changes intake coordinates or evidence.
//   stringRoutes    : [{id, color?, pts:[[x,y],...]}] world-coord routes drawn
//                     as THREE.Line overlays and animated in the existing rAF
//                     loop — sequential draw-on at ~650 world-units/s with a
//                     glowing head sprite, 2.6s hold at full, loop. Under
//                     prefers-reduced-motion they render fully drawn, static.
//   onGlError       : optional callback fired when WebGL is unavailable so a
//                     host can mount its own 2D fallback.
const STRING_SPEED = 650 // world units / second
const STRING_GAP_S = 0.35
const STRING_HOLD_S = 2.6

function makeGlowTexture() {
  const c = document.createElement('canvas')
  c.width = c.height = 64
  const ctx = c.getContext('2d')
  const grad = ctx.createRadialGradient(32, 32, 0, 32, 32, 32)
  grad.addColorStop(0, 'rgba(255,255,255,1)')
  grad.addColorStop(0.25, 'rgba(255,255,255,.85)')
  grad.addColorStop(1, 'rgba(255,255,255,0)')
  ctx.fillStyle = grad
  ctx.fillRect(0, 0, 64, 64)
  return new THREE.CanvasTexture(c)
}

const Viewer = forwardRef(function Viewer(
  {
    intake, colorForLayer, visibleLayers, paletteRevision = undefined, drawingRenderer = null,
    highlightHandles, markers, overlayPolylines,
    selectedHandle, onSelectEntity, pendingEdit,
    marqueeGate, onMarqueeSelect,
    background, controlsEnabled = true, rotateEnabled = false, reportCadCursor = false,
    panelSculpture = false, stringRoutes, onGlError, safeRect = null, drawingKey = null, engineObservationBinding = null, onSceneReady, solarOverlay = null,
    onIntakeOverride,
  },
  ref,
) {
  const mountRef = useRef(null)
  const stateRef = useRef(null)
  const unproject = (clientX, clientY) => {
    const s = stateRef.current
    if (!s) return null
    return unprojectClientToPlane(
      s.camera, s.getCanvasRect(), clientX, clientY)
  }

  useEffect(() => {
    if (!ENV_STUDIO_CONCEPT_C || !reportCadCursor) return
    const mount = mountRef.current
    let frame = null
    let clientX, clientY
    const publish = () => {
      frame = null
      const detail = unproject(clientX, clientY)
      if (detail) window.dispatchEvent(new CustomEvent(CAD_STATUS_CURSOR_EVENT, { detail }))
    }
    const track = (event) => {
      clientX = event.clientX
      clientY = event.clientY
      if (frame === null) frame = requestAnimationFrame(publish)
    }
    mount.addEventListener('pointermove', track, true)
    return () => {
      mount.removeEventListener('pointermove', track, true)
      if (frame !== null) cancelAnimationFrame(frame)
    }
  }, [reportCadCursor])
  const channelRef = useRef(null)
  const focusMarkerRef = useRef(null)
  const desiredSceneRef = useRef(null)
  const onSceneReadyRef = useRef(onSceneReady)
  onSceneReadyRef.current = onSceneReady
  const onIntakeOverrideRef = useRef(onIntakeOverride)
  onIntakeOverrideRef.current = onIntakeOverride
  const baseIntakeRef = useRef(intake)
  baseIntakeRef.current = intake
  const channel = () => channelRef.current || (channelRef.current = createCameraChannel({
    schedule: (fn) => requestAnimationFrame(fn), cancel: (id) => cancelAnimationFrame(id),
  }))
  const sceneReady = () => {
    const s = stateRef.current
    if (!s || s.intake !== desiredSceneRef.current?.intake || s.drawingKey !== desiredSceneRef.current?.drawingKey || s.pending) return false
    const rect = s.getCanvasRect()
    return rect.width > 0 && rect.height > 0
  }
  const publishCamera = () => {
    const s = stateRef.current
    if (!sceneReady()) { channel().publish({ pose: null, viewport: null }); return }
    s.camera.updateMatrixWorld(true)
    const rect = s.getCanvasRect()
    channel().publish({ pose: cameraPose(s.camera, s.controls.target, rect),
      canRoll: !s.sculpture && controlsEnabledRef.current && !rotateEnabledRef.current,
      viewport: viewportFromCamera(s.camera, { ...(safeRectRef.current || { left: 0, top: 0, width: rect.width, height: rect.height }),
        canvasWidth: rect.width, canvasHeight: rect.height }) })
  }
  const setFocusMarker = (bounds) => {
    const s = stateRef.current
    if (!sceneReady() || (bounds !== null && !validObjectBounds(bounds))) return false
    if (s.focusOutline && bounds && ['minX', 'minY', 'maxX', 'maxY'].every((key) => bounds[key] === focusMarkerRef.current?.bounds[key])) return true
    if (s.focusOutline) {
      s.root.remove(s.focusOutline)
      s.focusOutline.geometry.dispose(); s.focusOutline.material.dispose()
      s.focusOutline = null
    }
    focusMarkerRef.current = bounds ? { drawingKey: s.drawingKey, bounds: { ...bounds } } : null
    if (bounds) {
      const { minX: x, minY: y, maxX: X, maxY: Y } = bounds
      const geometry = new THREE.BufferGeometry().setFromPoints([[x, y], [X, y], [X, Y], [x, Y], [x, y]]
        .map(([px, py]) => new THREE.Vector3(px - s.origin.x, py - s.origin.y, 3)))
      const unit = Math.max(X - x, Y - y, 1) / 24
      const material = new THREE.LineDashedMaterial({ color: s.tokens.select, dashSize: unit, gapSize: unit, depthTest: false })
      s.focusOutline = new THREE.Line(geometry, material)
      s.focusOutline.computeLineDistances(); s.focusOutline.renderOrder = 11
      s.root.add(s.focusOutline)
    }
    return true
  }
  const colorForLayerRef = useRef(colorForLayer)
  colorForLayerRef.current = colorForLayer
  const safeRectRef = useRef(safeRect)
  safeRectRef.current = safeRect
  const previousSafeRef = useRef(safeRect)
  const fittedRef = useRef(false)
  // The camera the last build of this engine document left behind, restored by the next build when the drafter had moved the view.
  const viewCarryRef = useRef(null)
  // The last scene's per-handle geometry signatures, so a new version of the
  // same drawing can frame what the run touched (versionFocusBounds).
  const sceneSignaturesRef = useRef(null)
  const interactingRef = useRef(false)
  // Latest onSelectEntity kept in a ref so the (one-time) pointer handler never
  // fires a stale closure.
  const onSelectRef = useRef(onSelectEntity)
  onSelectRef.current = onSelectEntity
  const marqueeRef = useRef(null)
  marqueeRef.current = { gate: marqueeGate, select: onMarqueeSelect, visibleLayers }
  // S27: a marquee drag in progress owns Escape through the one owner stack
  // (command layer). State flips only when a drag starts or ends, never per
  // pointer move; the scene build hands its clear function over the ref.
  const [marqueeLive, setMarqueeLive] = useState(false)
  const clearMarqueeRef = useRef(null)
  useEscapeOwner('viewer-marquee', marqueeLive, () => clearMarqueeRef.current?.(), { layer: 'command' })
  const onGlErrorRef = useRef(onGlError)
  onGlErrorRef.current = onGlError
  // controlsEnabled read via ref inside the scene build (and synced by its own
  // effect) so toggling it never forces a scene rebuild.
  const controlsEnabledRef = useRef(controlsEnabled)
  controlsEnabledRef.current = controlsEnabled
  const rotateEnabledRef = useRef(rotateEnabled)
  rotateEnabledRef.current = rotateEnabled

  // Internal override intake set by the imperative applyVersion(). Drives a
  // rebuild without the parent having to swap the `intake` prop. Reset whenever
  // a genuinely new `intake` prop arrives (fixture/drawing switch).
  const [internalIntake, setInternalIntake] = useState(null)
  const [supplement, setSupplement] = useState(null)
  const [groupHighlight, setGroupHighlight] = useState([])
  useEffect(() => { setGroupHighlight([]) }, [intake])
  // The owner is told about every write of this override, in the batch that makes it and with the
  // base intake it sits over, so the owner knows which intake is on the canvas on every render.
  useEffect(() => { setInternalIntake(null); setSupplement(null); onIntakeOverrideRef.current?.(null, intake) }, [intake])
  const activeIntake = internalIntake || intake
  const sceneDrawingKey = activeIntake?.source === 'engine' ? `engine:${activeIntake.documentId}` : drawingKey
  const { intake: overlayIntake, drawingKey: overlayDrawingKey, polylines: offeredOverlayLines,
    graphRev: overlayGraphRev, graphSha256: overlayGraphSha256, proof: overlayProof } = solarOverlay ?? {}
  // An overlay admitted over the engine copy by the observation proof draws only while
  // this render still holds that exact proof (a revoked proof hides it at once): without
  // it the lines are withheld, so the memo below sees no lines and returns null.
  const overlayProofHeld = overlayProof === undefined || (overlayProof !== null
    && overlayProof === engineObservationBinding && engineObservationBinding.drawingKey === drawingKey)
  const overlayLines = overlayProofHeld ? offeredOverlayLines : null
  const visibleSolarOverlay = useMemo(() => {
    if (!Array.isArray(overlayLines) || overlayIntake !== activeIntake || overlayDrawingKey !== sceneDrawingKey) return null
    return {
      intake: overlayIntake, drawingKey: overlayDrawingKey,
      graphRev: overlayGraphRev, graphSha256: overlayGraphSha256,
      polylines: overlayLines.filter(line => line.pts.length >= 2 && line.pts.every(finiteXY)),
    }
  }, [overlayLines, overlayIntake, overlayDrawingKey, overlayGraphRev, overlayGraphSha256, activeIntake, sceneDrawingKey])
  const committedSolarOverlay = useRef(null)
  useLayoutEffect(() => {
    committedSolarOverlay.current = visibleSolarOverlay
  }, [visibleSolarOverlay])
  const [solarRouteLayer, setSolarRouteLayer] = useState(null)
  const inspectorLayer = solarRouteLayer?.overlay === visibleSolarOverlay ? solarRouteLayer : null
  function selectSolarRoute(layer, id) {
    layer.selectRoute(id)
    setSolarRouteLayer(current => current?.layer === layer && current.id !== id ? { ...current, id } : current)
  }
  const observationBindingRef = useRef(null)
  observationBindingRef.current = { binding: engineObservationBinding, parentDrawingKey: drawingKey }
  desiredSceneRef.current = { intake: activeIntake, drawingKey: sceneDrawingKey }
  // The owner reads the held proof through getDrawingScene during its own render, one
  // render behind this prop; tell it once when the proof changes over a ready scene.
  const heldProofRef = useRef(engineObservationBinding)
  useEffect(() => {
    if (heldProofRef.current === engineObservationBinding) return
    heldProofRef.current = engineObservationBinding
    if (sceneReady()) onSceneReadyRef.current?.()
  }, [engineObservationBinding])

  // Bumped at the end of each scene build so the dynamic-overlay effects
  // (highlight/markers/overlay/selection/pending) re-apply against the fresh
  // scene even when their own props did not change.
  const [buildTick, setBuildTick] = useState(0)
  // Set when the browser cannot provide a WebGL context — degrade to a calm
  // message instead of crashing the React tree.
  const [glError, setGlError] = useState(false)

  // OrbitControls removes document listeners via the canvas root. Disconnect before React
  // detaches that root; keep scene setup and ready callbacks in the existing passive effect.
  useLayoutEffect(() => () => { stateRef.current?.controls.disconnect?.() }, [])

  // --- scene build (re-runs on activeIntake / colorForLayer change) --------
  useEffect(() => {
    channel().cancelPending()
    channel().publish({ pose: null, viewport: null })
    if (!activeIntake) return
    const mount = mountRef.current
    const width = mount.clientWidth
    const height = mount.clientHeight
    const tokens = readTokens()

    const transparent = background === 'transparent'
    const scene = new THREE.Scene()
    scene.background = transparent ? null : new THREE.Color(tokens.bg)

    const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, -1000, 1000)
    let renderer
    try {
      renderer = transparent
        ? new THREE.WebGLRenderer({ antialias: true, alpha: true })
        : new THREE.WebGLRenderer({ antialias: true })
    } catch (e) {
      // eslint-disable-next-line no-console
      console.warn('[CADViewport] WebGL unavailable:', e?.message || e)
      setGlError(true)
      if (onGlErrorRef.current) onGlErrorRef.current(e)
      return
    }
    setGlError(false)
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2))
    renderer.setSize(width, height)
    // The size the renderer was last set to, and the size the camera's frustum was last computed for.
    let rendererWidth = width, rendererHeight = height
    let frustumWidth = 0, frustumHeight = 0
    const dom = renderer.domElement
    mount.appendChild(dom)

    // Cache canvas and mount rects so getPose/unproject/project/publishCamera
    // never force synchronous layout during pan/zoom frames. Updated on mount,
    // ResizeObserver, ancestor/window scroll, and window resize.
    let cachedCanvasRect = null
    let cachedMountRect = null
    function refreshCanvasRect() {
      const r = dom.getBoundingClientRect()
      cachedCanvasRect = { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height }
      const mr = mount.getBoundingClientRect()
      cachedMountRect = { left: mr.left, top: mr.top, right: mr.right, bottom: mr.bottom, width: mr.width, height: mr.height }
      return cachedCanvasRect
    }
    function getCanvasRect() {
      return cachedCanvasRect || refreshCanvasRect()
    }
    function getMountRect() {
      if (!cachedMountRect) refreshCanvasRect()
      return cachedMountRect
    }
    refreshCanvasRect()

    const controls = new OrbitControls(camera, dom)
    configureControls(
      controls,
      controlsEnabledRef.current,
      rotateEnabledRef.current,
    )
    const detachDoubleMiddleFit = attachDoubleMiddleFit(renderer.domElement, () => fitToBounds(true), {
      isEnabled: () => controlsEnabledRef.current !== false,
    })

    // W4g-3b: circles and arcs a server intake carries (the contract v2's
    // additive lists) draw as sampled polylines; an intake without them
    // draws exactly as before ([] appended).
    const drawing = drawingRenderer && !panelSculpture && activeIntake.source !== 'bridge'
      ? drawingRenderer.prepareDrawing(activeIntake, supplement) : null
    const display = drawing?.data || activeIntake
    const roundPolylines = intakeRoundPolylines(display)
    const { polylines: dimensionPolylines, truncated: truncatedDimensions } = intakeDimensionPolylines(display)
    const validPolyline = pl => Array.isArray(pl?.pts) && pl.pts.length >= 2 && Array.from(pl.pts).every(finiteXY)
    const intakePolylines = expandBulgedPolylines((display.polylines || []).filter(validPolyline))
    const blocks = drawing?.blocks || projectServerBlocks(activeIntake)
    const polylines = (roundPolylines.length || dimensionPolylines.length || blocks.polylines.length
      ? [...intakePolylines, ...roundPolylines, ...dimensionPolylines, ...blocks.polylines]
      : intakePolylines).filter(validPolyline)
    const inserts = blocks.inserts.filter(ins => finiteXY(ins?.pt))
    const faces3d = (display.faces3d || []).filter(f => f && [f.p1, f.p2, f.p3].every(finiteXY)
      && (f.p4 == null || finiteXY(f.p4)))
    const extraBounds = []
    for (const hatch of drawing?.hatches || []) {
      for (const pts of hatch.loops) if (Array.isArray(pts) && pts.every(finiteXY)) extraBounds.push({ ...hatch, pts })
    }
    for (const label of blocks.labels || []) {
      const [x, y] = label.pt
      const width = label.width || label.height * label.text.length * 0.6
      if (label.clipPolygons?.length) {
        // Bound the fit estimate by every kept window. An aligned or rotated
        // label can extend back into the window from either side.
        const span = label.fitEnd ? Math.hypot(label.fitEnd[0] - x, label.fitEnd[1] - y) : width
        const radius = Math.hypot(span, label.height * Math.max(1, label.lines.length) * 1.25)
        let left = x - radius, right = x + radius, bottom = y - radius, top = y + radius
        for (const polygon of label.clipPolygons) {
          const xs = polygon.map(p => p[0]), ys = polygon.map(p => p[1])
          left = Math.max(left, Math.min(...xs)); right = Math.min(right, Math.max(...xs))
          bottom = Math.max(bottom, Math.min(...ys)); top = Math.min(top, Math.max(...ys))
        }
        if (left < right && bottom < top) extraBounds.push({ ...label, pts: [[left, bottom], [right, top]] })
        continue
      }
      extraBounds.push({ ...label, pts: [[x, y], [x + width, y + label.height]] })
    }
    const origin = drawingOrigin(extraBounds.length ? polylines.concat(extraBounds) : polylines, inserts, faces3d)
    const root = new THREE.Group()
    root.position.set(origin.x, origin.y, 0)
    scene.add(root)
    // W4f slice A0: an ENGINE document (the browser engine's imported DXF,
    // shown through applyVersion) and a live AutoCAD (bridge) drawing draw
    // open polylines, lines and arcs as strokes only; the console drawing
    // keeps its panel fills (this flag is false for every intake the server seats).
    const strokeOnlyOpen = activeIntake.source === 'engine' || activeIntake.source === 'bridge'
    const bridge = activeIntake.source === 'bridge'

    // bounds — include polylines, insert points, and face corners so the
    // whole drawing (not just polylines) is framed.
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
    const grow = (x, y) => {
      if (x < minX) minX = x
      if (y < minY) minY = y
      if (x > maxX) maxX = x
      if (y > maxY) maxY = y
    }
    // One box per entity (handles aggregate their pieces) feeds content framing;
    // one signature per handle feeds the touched-geometry diff. One pass over
    // the points that the raw extents walk already makes.
    const entityBoxes = []
    const byHandle = new Map()
    const track = (handle, layer, pts) => {
      let eMinX = Infinity, eMinY = Infinity, eMaxX = -Infinity, eMaxY = -Infinity, s1 = 0, s2 = 0
      for (let i = 0; i < pts.length; i++) {
        const x = pts[i][0], y = pts[i][1]
        grow(x, y)
        if (x < eMinX) eMinX = x
        if (y < eMinY) eMinY = y
        if (x > eMaxX) eMaxX = x
        if (y > eMaxY) eMaxY = y
        s1 += x * (i + 1); s2 += y * (i + 2)
      }
      if (!(eMaxX >= eMinX)) return
      if (handle == null || handle === '') { entityBoxes.push({ minX: eMinX, minY: eMinY, maxX: eMaxX, maxY: eMaxY }); return }
      const entry = byHandle.get(handle)
      if (!entry) {
        byHandle.set(handle, { minX: eMinX, minY: eMinY, maxX: eMaxX, maxY: eMaxY, n: pts.length, s1, s2, layer })
        return
      }
      entry.minX = Math.min(entry.minX, eMinX); entry.minY = Math.min(entry.minY, eMinY)
      entry.maxX = Math.max(entry.maxX, eMaxX); entry.maxY = Math.max(entry.maxY, eMaxY)
      entry.n += pts.length; entry.s1 += s1; entry.s2 += s2
    }
    for (const pl of polylines) track(pl.handle, pl.layer, pl.pts)
    for (const row of extraBounds) track(row.handle, row.layer, row.pts)
    for (const ins of inserts) if (ins.pt) track(ins.handle, ins.layer, [ins.pt])
    for (const f of faces3d) track(f.handle, f.layer, [f.p1, f.p2, f.p3, f.p4].filter(Boolean))
    const signatures = new Map()
    for (const [handle, entry] of byHandle) {
      entityBoxes.push(entry)
      signatures.set(handle, `${entry.n}|${entry.s1}|${entry.s2}|${entry.layer ?? ''}`)
    }
    if (!isFinite(minX)) { minX = -1; minY = -1; maxX = 1; maxY = 1 }
    const dataW = maxX - minX || 1
    const dataH = maxY - minY || 1
    const cx = minX / 2 + maxX / 2
    const cy = minY / 2 + maxY / 2
    // What the default fit frames: the main entity cluster, or, for a new
    // version of the same drawing pushed by a run, the geometry it touched.
    // Raw extents still size the clip planes and the sculpture. Engine edits
    // (the drafter's own) and live AutoCAD polls keep the content fit.
    const content = contentBounds(entityBoxes) || { minX, minY, maxX, maxY }
    const previousScene = sceneSignaturesRef.current
    sceneSignaturesRef.current = { drawingKey: sceneDrawingKey, signatures }
    let versionFocus = null
    if (previousScene && previousScene.drawingKey === sceneDrawingKey && activeIntake.source !== 'engine' && !bridge) {
      const touched = changedHandles(previousScene.signatures, signatures)
      if (touched.length) {
        let tMinX = Infinity, tMinY = Infinity, tMaxX = -Infinity, tMaxY = -Infinity
        for (const handle of touched) {
          const box = byHandle.get(handle)
          tMinX = Math.min(tMinX, box.minX); tMinY = Math.min(tMinY, box.minY)
          tMaxX = Math.max(tMaxX, box.maxX); tMaxY = Math.max(tMaxY, box.maxY)
        }
        versionFocus = versionFocusBounds({ touched: { minX: tMinX, minY: tMinY, maxX: tMaxX, maxY: tMaxY },
          touchedCount: touched.length, totalCount: signatures.size, content })
      }
    }
    const frameFor = (bounds) => ({ cx: (bounds.minX + bounds.maxX) / 2, cy: (bounds.minY + bounds.maxY) / 2,
      w: bounds.maxX - bounds.minX || dataW, h: bounds.maxY - bounds.minY || dataH })
    const contentFrame = frameFor(content)
    let fitFrame = versionFocus ? frameFor(versionFocus) : contentFrame
    const dataSpan = Math.max(dataW, dataH)
    let bridgeMinZ = 0, bridgeMaxZ = 0
    if (bridge) for (const pl of polylines) for (const p of pl.pts) {
      bridgeMinZ = Math.min(bridgeMinZ, vertexZ(p))
      bridgeMaxZ = Math.max(bridgeMaxZ, vertexZ(p))
    }
    const clipSpan = Math.max(dataSpan * 4, 1000,
      bridge ? (bridgeMaxZ - bridgeMinZ) * 2 + 1000 : 0)
    camera.near = -clipSpan
    camera.far = clipSpan
    camera.updateProjectionMatrix()
    const sculpture = panelSculpture === true
    const sculptureDepth = sculpture ? dataSpan * 0.24 : 0
    const panelThickness = sculpture ? Math.max(dataSpan * 0.006, 0.45) : 0
    let minDisplayZ = Infinity
    let maxDisplayZ = -Infinity

    const displayZ = (pl) => {
      const pts = pl.pts || []
      const baseZ = pts.length
        ? pts.reduce((sum, point) => sum + (Number(point[2]) || 0), 0) / pts.length
        : 0
      if (!sculpture) return 0
      if (pts.length === 0) return baseZ
      const px = pts.reduce((sum, point) => sum + point[0], 0) / pts.length
      const py = pts.reduce((sum, point) => sum + point[1], 0) / pts.length
      const nx = (px - cx) / Math.max(dataW / 2, 1)
      const ny = (py - cy) / Math.max(dataH / 2, 1)
      const dome = Math.sqrt(Math.max(0, 1 - Math.min(1, nx * nx * 0.82 + ny * ny * 0.18)))
      const facets = 0.04 * Math.sin(px * 0.48) * Math.cos(py * 0.31)
      return baseZ + sculptureDepth * Math.max(0.12, dome + facets)
    }

    if (sculpture) {
      scene.add(new THREE.HemisphereLight(0xd8efff, 0x17202a, 1.9))
      const keyLight = new THREE.DirectionalLight(0xffffff, 2.8)
      keyLight.position.set(cx + dataSpan, cy - dataSpan * 0.4, dataSpan * 1.4)
      scene.add(keyLight)
      const rimLight = new THREE.DirectionalLight(0x39ff88, 1.15)
      rimLight.position.set(cx - dataSpan, cy + dataSpan * 0.5, dataSpan * 0.6)
      scene.add(rimLight)
    }

    // pickIndex: parent handle -> all geometry descriptors for its highlight.
    const pickIndex = new Map()
    // pickables: flat meshes the raycaster tests (carry handle attribution)
    const pickables = []
    const wideStrokes = new Map()
    const materialCache = createMaterialCache()

    // --- polylines: per-layer merged fill + border --------------------------
    const byLayer = new Map()
    for (const pl of polylines) {
      if (!byLayer.has(pl.layer)) byLayer.set(pl.layer, [])
      byLayer.get(pl.layer).push(pl)
    }

    const layerGroups = new Map()
    for (const [layer, polys] of byLayer) {
      const group = new THREE.Group()
      const pickPos = []
      const pickHandles = []

      // G7: one fill + one line mesh per colour bucket. ByLayer entities take the
      // layer colour (re-coloured by recolorLayerGroups); an entity with its own
      // ACI or true colour draws in it and is marked fixedColor.
      const drawBucket = (bucketPolys, color, isFixedColor, weight = 1, colorLayer = layer) => {
        const fillPos = []
        const linePos = []
        const lineHandles = []
        const triHandles = [] // triangle index -> polyline handle (fill pick map)
        for (const pl of bucketPolys) {
          const pts = pl.pts
          const topZ = bridge ? 0 : displayZ(pl)
          const bottomZ = topZ - panelThickness
          minDisplayZ = Math.min(minDisplayZ, bottomZ)
          maxDisplayZ = Math.max(maxDisplayZ, topZ)
          if (!pl.readOnly) addPickDescriptor(pickIndex, pl.sourceHandle ?? pl.handle, { kind: 'poly', layer: pl.layer, pts, strokeOnly: bridge || !!pl.strokeOnly, closed: !!pl.closed })
          if (pl.pickOnly) {
            if (!pl.readOnly) {
              for (let i = 0; i < pts.length - (pl.closed ? 0 : 1); i++) {
                const a = pts[i], b = pts[(i + 1) % pts.length]
                pickPos.push(a[0], a[1], bridge ? vertexZ(a) : topZ + 0.05,
                  b[0], b[1], bridge ? vertexZ(b) : topZ + 0.05)
                pickHandles.push(pl.sourceHandle ?? pl.handle)
              }
            }
            continue
          }
          // fan-triangulate (panels are convex quads) for a subtle fill; an
          // engine document's OPEN polyline (a line, an arc) is a stroke only.
          // AutoCAD shows bridge drawings as wireframe, including closed shapes.
          const fillThis = (!drawing || pl.closed) && activeIntake.source !== 'bridge' && !(strokeOnlyOpen && !pl.closed) && !pl.strokeOnly
          for (let i = 1; fillThis && i < pts.length - 1; i++) {
            fillPos.push(pts[0][0], pts[0][1], topZ)
            fillPos.push(pts[i][0], pts[i][1], topZ)
            fillPos.push(pts[i + 1][0], pts[i + 1][1], topZ)
            triHandles.push(pl.sourceHandle ?? pl.handle)
          }
          if (sculpture && fillThis) {
            // Bottom and four walls turn each unchanged panel into a thin tile.
            // The depth is a display-space treatment, not drawing geometry.
            for (let i = 1; i < pts.length - 1; i++) {
              fillPos.push(pts[0][0], pts[0][1], bottomZ)
              fillPos.push(pts[i + 1][0], pts[i + 1][1], bottomZ)
              fillPos.push(pts[i][0], pts[i][1], bottomZ)
              triHandles.push(pl.handle)
            }
            for (let i = 0; i < pts.length; i++) {
              const a = pts[i]
              const b = pts[(i + 1) % pts.length]
              fillPos.push(a[0], a[1], bottomZ, b[0], b[1], bottomZ, b[0], b[1], topZ)
              fillPos.push(a[0], a[1], bottomZ, b[0], b[1], topZ, a[0], a[1], topZ)
              triHandles.push(pl.handle, pl.handle)
              linePos.push(a[0], a[1], bottomZ, a[0], a[1], topZ)
              lineHandles.push(pl.sourceHandle ?? null)
            }
          }
          // Keep one handle per emitted dash segment. Snaps and window
          // selection still operate on the original unsplit paths.
          const pathHandle = pl.readOnly ? null : pl.sourceHandle ?? pl.handle
          const dashes = drawing?.segments(pl, topZ + 0.05, linePos)
          if (dashes) {
            for (let i = 0; i < dashes; i++) lineHandles.push(pathHandle)
            continue
          }
          // border segments
          if (bridge) for (const value of vertexSegments(pts, pl.closed)) linePos.push(value)
          for (let i = 0; i < pts.length; i++) {
            const a = pts[i]
            const b = pts[(i + 1) % pts.length]
            if (i === pts.length - 1 && !pl.closed) break
            if (!bridge) linePos.push(a[0], a[1], topZ + 0.05, b[0], b[1], topZ + 0.05)
            lineHandles.push(pathHandle)
          }
        }
        if (!fillPos.length && !linePos.length) return
        const matScope = isFixedColor ? '' : `layer:${colorLayer}`
        const fillGeom = new THREE.BufferGeometry()
        fillGeom.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(fillPos, origin), 3))
        const fillMat = sculpture
          ? materialCache.getOrCreate(
            { kind: 'meshStandard', color, opacity: 0.82, side: THREE.DoubleSide, scope: matScope },
            () => new THREE.MeshStandardMaterial({
              color, roughness: 0.72, metalness: 0.14,
              emissive: color, emissiveIntensity: 0.18, flatShading: true,
              transparent: true, opacity: 0.82, side: THREE.DoubleSide,
            }),
          )
          : materialCache.getOrCreate(
            { kind: 'meshBasic', color, opacity: 0.14, depthWrite: false, scope: matScope },
            () => new THREE.MeshBasicMaterial({
              color, transparent: true, opacity: 0.14, depthWrite: false,
            }),
          )
        const fillMesh = new THREE.Mesh(fillGeom, fillMat)
        fillMesh.userData = { kind: 'polyfill', triHandles, fixedColor: isFixedColor, colorLayer }
        group.add(fillMesh)
        pickables.push(fillMesh)

        const lineGeom = new THREE.BufferGeometry()
        lineGeom.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(linePos, origin), 3))
        const hasWide = weight > 1 && linePos.length > 0
        const lineMat = materialCache.getOrCreate(
          { kind: 'lineBasic', color, lineweight: weight, opacity: 0.9, depthWrite: !bridge, visible: !hasWide, scope: matScope },
          () => new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.9, depthWrite: !bridge, visible: !hasWide }),
        )
        const lines = new THREE.LineSegments(lineGeom, lineMat)
        lines.userData = { fixedColor: isFixedColor, colorLayer }
        if (bridge) lines.renderOrder = 1
        group.add(lines)
        if (hasWide) {
          const wide = drawingRenderer.wideStroke(lines, weight, color, isFixedColor)
          wide.userData.colorLayer = colorLayer
          wideStrokes.set(lines, wide)
          group.add(wide)
        }
        if (lineHandles.some(Boolean)) {
          Object.assign(lines.userData, { kind: 'blocklines', lineHandles })
          pickables.push(lines)
        }
      }

      if (drawing) {
        const buckets = new Map()
        for (const pl of polys) {
          const colorLayer = pl.colorLayer || layer
          const color = drawing.ink(pl, colorForLayerRef.current(colorLayer))
          const weight = drawing.weight(pl)
          const fixed = drawing.isFixedInk(pl)
          const key = color + '/' + weight + '/' + fixed + '/' + colorLayer
          if (!buckets.has(key)) buckets.set(key, { color, weight, fixed, colorLayer, paths: [] })
          buckets.get(key).paths.push(pl)
        }
        for (const { paths, color, weight, fixed, colorLayer } of buckets.values()) drawBucket(paths, new THREE.Color(color), fixed, weight, colorLayer)
      } else {
        const buckets = partitionByDrawColor(polys, activeIntake.properties)
        for (const [color, bucketPolys] of buckets) {
          drawBucket(bucketPolys, color !== null ? new THREE.Color(color) : new THREE.Color(colorForLayerRef.current(layer)), color !== null)
        }
      }
      if (pickHandles.length) {
        // Hide only the material so hitHandle still checks the owning layer's visibility.
        const geometry = new THREE.BufferGeometry()
        geometry.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(pickPos, origin), 3))
        const hiddenPickMat = materialCache.getOrCreate(
          { kind: 'lineBasic', visible: false },
          () => new THREE.LineBasicMaterial({ visible: false }),
        )
        const target = new THREE.LineSegments(geometry, hiddenPickMat)
        target.userData = { kind: 'blocklines', lineHandles: pickHandles, fixedColor: true }
        group.add(target)
        pickables.push(target)
      }
      root.add(group)
      layerGroups.set(layer, group)
    }

    // --- inserts: block glyph at pt, rotated by rot (deg), scaled by scale ---
    const insertColor = new THREE.Color(tokens.insert)
    const insertLayerGroups = new Map()
    function entityLayerGroup(groups, layer) {
      if (!groups.has(layer)) {
        const group = new THREE.Group()
        groups.set(layer, group)
        root.add(group)
      }
      return groups.get(layer)
    }
    if (drawing) drawingRenderer.drawHatches(drawing, origin, layer => entityLayerGroup(layerGroups, layer), colorForLayerRef.current)
    // A small marker (0.5% of the span): 88 roof circuit-tag dots at 2% covered a whole array as translucent tiles.
    const hs = dataSpan * 0.005 // base half-size of the glyph
    const insertsByLayer = new Map()
    let nInserts = 0
    const definitions = blockDefinitions(activeIntake)
    for (const ins of inserts) {
      if (!ins.pt) continue
      const definition = definitions.get(String(ins.name).toUpperCase())
      if (ins.incomplete === false || ((activeIntake.source === 'engine' || activeIntake.source === 'bridge')
        && definition?.complete === true && definition.baseUnknown !== true && ins.incomplete !== true)) continue
      if (!insertsByLayer.has(ins.layer)) insertsByLayer.set(ins.layer, [])
      insertsByLayer.get(ins.layer).push(ins)
    }
    const insertFillMat = insertsByLayer.size
      ? materialCache.getOrCreate(
        { kind: 'meshBasic', color: insertColor, opacity: 0.18, depthWrite: false, side: THREE.DoubleSide },
        () => new THREE.MeshBasicMaterial({
          color: insertColor, transparent: true, opacity: 0.18, depthWrite: false, side: THREE.DoubleSide,
        }),
      )
      : null
    const insertLineMat = insertsByLayer.size
      ? materialCache.getOrCreate(
        { kind: 'lineBasic', color: insertColor, lineweight: 1, opacity: 0.95 },
        () => new THREE.LineBasicMaterial({ color: insertColor, transparent: true, opacity: 0.95 }),
      )
      : null
    for (const [layer, layerInserts] of insertsByLayer) {
      const count = layerInserts.length
      const fillPos = new Float32Array(count * 18) // 2 triangles * 3 verts * 3 floats
      const linePos = new Float32Array(count * 30) // 5 segments * 2 verts * 3 floats
      const triHandles = new Array(count * 2)
      const lineHandles = new Array(count * 5)
      const markerHandles = new Array(count)
      let fp = 0, lp = 0, ti = 0, li = 0, mi = 0
      for (const ins of layerInserts) {
        const px = ins.pt[0] - origin.x
        const py = ins.pt[1] - origin.y
        const rad = THREE.MathUtils.degToRad(ins.rot || 0)
        const cos = Math.cos(rad)
        const sin = Math.sin(rad)
        const [sx, sy] = insertGlyphScale(ins.scale)
        const dx = hs * sx
        const dy = hs * sy
        const ux = dx * cos, uy = dx * sin
        const vx = -dy * sin, vy = dy * cos
        const x0 = px - ux - vx, y0 = py - uy - vy
        const x1 = px + ux - vx, y1 = py + uy - vy
        const x2 = px + ux + vx, y2 = py + uy + vy
        const x3 = px - ux + vx, y3 = py - uy + vy
        fillPos[fp++] = x0; fillPos[fp++] = y0; fillPos[fp++] = 2
        fillPos[fp++] = x1; fillPos[fp++] = y1; fillPos[fp++] = 2
        fillPos[fp++] = x2; fillPos[fp++] = y2; fillPos[fp++] = 2
        fillPos[fp++] = x0; fillPos[fp++] = y0; fillPos[fp++] = 2
        fillPos[fp++] = x2; fillPos[fp++] = y2; fillPos[fp++] = 2
        fillPos[fp++] = x3; fillPos[fp++] = y3; fillPos[fp++] = 2
        triHandles[ti++] = ins.handle
        triHandles[ti++] = ins.handle
        // outline square + a tick toward local +X so rotation reads visually
        const tx = px + ux, ty = py + uy
        linePos[lp++] = x0; linePos[lp++] = y0; linePos[lp++] = 2.1
        linePos[lp++] = x1; linePos[lp++] = y1; linePos[lp++] = 2.1
        linePos[lp++] = x1; linePos[lp++] = y1; linePos[lp++] = 2.1
        linePos[lp++] = x2; linePos[lp++] = y2; linePos[lp++] = 2.1
        linePos[lp++] = x2; linePos[lp++] = y2; linePos[lp++] = 2.1
        linePos[lp++] = x3; linePos[lp++] = y3; linePos[lp++] = 2.1
        linePos[lp++] = x3; linePos[lp++] = y3; linePos[lp++] = 2.1
        linePos[lp++] = x0; linePos[lp++] = y0; linePos[lp++] = 2.1
        linePos[lp++] = px; linePos[lp++] = py; linePos[lp++] = 2.1
        linePos[lp++] = tx; linePos[lp++] = ty; linePos[lp++] = 2.1
        lineHandles[li++] = ins.handle
        lineHandles[li++] = ins.handle
        lineHandles[li++] = ins.handle
        lineHandles[li++] = ins.handle
        lineHandles[li++] = ins.handle
        markerHandles[mi++] = ins.handle
        nInserts++
        addPickDescriptor(pickIndex, ins.handle, { kind: 'insert', layer: ins.layer, pt: ins.pt, rot: ins.rot || 0, scale: [sx, sy], hs })
      }
      const geom = new THREE.BufferGeometry()
      geom.setAttribute('position', new THREE.BufferAttribute(fillPos, 3))
      const olg = new THREE.BufferGeometry()
      olg.setAttribute('position', new THREE.BufferAttribute(linePos, 3))
      const outlineLines = new THREE.LineSegments(olg, insertLineMat)
      outlineLines.userData = { kind: 'insertlines', lineHandles, fixedColor: true }
      const mesh = new THREE.Mesh(geom, insertFillMat)
      mesh.userData = { kind: 'insert', triHandles, markerHandles, outline: outlineLines, fixedColor: true }
      const insertGroup = entityLayerGroup(insertLayerGroups, layer)
      insertGroup.add(mesh)
      insertGroup.add(outlineLines)
      pickables.push(mesh)
    }

    // --- 3DFACEs: per-layer merged filled triangle-pair surfaces ------------
    const faceColor = new THREE.Color(tokens.face)
    const faceLayerGroups = new Map()
    const faceBorders = []
    const facesByLayer = new Map()
    let nFaces = 0
    for (const f of faces3d) {
      const ring = [f.p1, f.p2, f.p3, f.p4].filter(Boolean)
      if (ring.length < 3) continue
      if (!facesByLayer.has(f.layer)) facesByLayer.set(f.layer, [])
      facesByLayer.get(f.layer).push({ f, ring })
    }
    const faceFillMat = facesByLayer.size
      ? materialCache.getOrCreate(
        { kind: 'meshBasic', color: faceColor, opacity: 0.24, depthWrite: false, side: THREE.DoubleSide },
        () => new THREE.MeshBasicMaterial({
          color: faceColor, transparent: true, opacity: 0.24, depthWrite: false, side: THREE.DoubleSide,
        }),
      )
      : null
    const faceBorderMat = facesByLayer.size
      ? materialCache.getOrCreate(
        { kind: 'lineBasic', color: faceColor, lineweight: 1, opacity: 0.9 },
        () => new THREE.LineBasicMaterial({ color: faceColor, transparent: true, opacity: 0.9 }),
      )
      : null
    for (const [layer, layerFaces] of facesByLayer) {
      let triCount = 0
      let segCount = 0
      for (const { ring } of layerFaces) {
        triCount += ring.length === 4 ? 2 : 1
        segCount += ring.length
      }
      const fillPos = new Float32Array(triCount * 9)
      const borderPos = new Float32Array(segCount * 6)
      const triHandles = new Array(triCount)
      const borderHandles = new Array(segCount)
      let fp = 0, bp = 0, ti = 0, bi = 0, hasPickable = false
      for (const { f, ring } of layerFaces) {
        const pickH = f.readOnly ? null : f.handle
        if (pickH != null) hasPickable = true
        const r0x = ring[0][0] - origin.x, r0y = ring[0][1] - origin.y
        const r1x = ring[1][0] - origin.x, r1y = ring[1][1] - origin.y
        const r2x = ring[2][0] - origin.x, r2y = ring[2][1] - origin.y
        fillPos[fp++] = r0x; fillPos[fp++] = r0y; fillPos[fp++] = 0.5
        fillPos[fp++] = r1x; fillPos[fp++] = r1y; fillPos[fp++] = 0.5
        fillPos[fp++] = r2x; fillPos[fp++] = r2y; fillPos[fp++] = 0.5
        triHandles[ti++] = pickH
        if (ring[3]) {
          const r3x = ring[3][0] - origin.x, r3y = ring[3][1] - origin.y
          fillPos[fp++] = r0x; fillPos[fp++] = r0y; fillPos[fp++] = 0.5
          fillPos[fp++] = r2x; fillPos[fp++] = r2y; fillPos[fp++] = 0.5
          fillPos[fp++] = r3x; fillPos[fp++] = r3y; fillPos[fp++] = 0.5
          triHandles[ti++] = pickH
        }
        for (let i = 0; i < ring.length; i++) {
          const a = ring[i], b = ring[(i + 1) % ring.length]
          borderPos[bp++] = a[0] - origin.x; borderPos[bp++] = a[1] - origin.y; borderPos[bp++] = 0.6
          borderPos[bp++] = b[0] - origin.x; borderPos[bp++] = b[1] - origin.y; borderPos[bp++] = 0.6
          borderHandles[bi++] = f.handle
        }
        nFaces++
        if (!f.readOnly) addPickDescriptor(pickIndex, f.handle, { kind: 'face', layer: f.layer, pts: ring })
      }
      const g = new THREE.BufferGeometry()
      g.setAttribute('position', new THREE.BufferAttribute(fillPos, 3))
      const mesh = new THREE.Mesh(g, faceFillMat)
      mesh.userData = { kind: 'face', triHandles, fixedColor: true }
      const faceGroup = entityLayerGroup(faceLayerGroups, layer)
      faceGroup.add(mesh)
      if (hasPickable) pickables.push(mesh)
      const bg = new THREE.BufferGeometry()
      bg.setAttribute('position', new THREE.BufferAttribute(borderPos, 3))
      const border = new THREE.LineSegments(bg, faceBorderMat)
      border.userData = { kind: 'facelines', lineHandles: borderHandles, fixedColor: true }
      faceGroup.add(border)
      faceBorders.push({ object: border, lineHandles: borderHandles })
    }

    // dynamic overlay containers (rebuilt on prop change)
    const highlightGroup = new THREE.Group(); root.add(highlightGroup)
    const markerGroup = new THREE.Group(); root.add(markerGroup)
    const overlayGroup = new THREE.Group(); root.add(overlayGroup)
    const solarGroup = new THREE.Group(); root.add(solarGroup)
    const selectionGroup = new THREE.Group(); root.add(selectionGroup)
    const pendingGroup = new THREE.Group(); root.add(pendingGroup)
    const stringGroup = new THREE.Group(); root.add(stringGroup)
    // W4f slice A1: the command line's rubber band (the shape being drawn,
    // from the picked points to the cursor); set imperatively per pointer
    // move, never through React state, never rebuilding the scene.
    const rubberGroup = new THREE.Group(); root.add(rubberGroup)
    // W4f-5: the object-snap marker (a small square at the snapped point),
    // its own group so the rubber band and the marker clear independently.
    const snapGroup = new THREE.Group(); root.add(snapGroup)

    // Count only built buffers using their renderer/picker attribution. Glyphs
    // are marker references, never drawing triangles or segments.
    const observationEntries = []
    for (const object of pickables) {
      const counts = new Map()
      const { kind, triHandles, lineHandles, markerHandles, handle, outline } = object.userData
      if (kind === 'insert' && Array.isArray(markerHandles)) {
        for (const h of markerHandles) {
          if (h != null) counts.set(h, (counts.get(h) || 0) + 1)
        }
      } else {
        const count = observationPrimitiveCount(object)
        for (let i = 0; i < (kind === 'insert' ? Math.min(count, 1) : count); i++) {
          const h = Array.isArray(triHandles) ? triHandles[i] : Array.isArray(lineHandles) ? lineHandles[i] : handle
          if (h != null) counts.set(h, (counts.get(h) || 0) + 1)
        }
      }
      const visibleObjects = [wideStrokes.get(object) || object]
      if (kind === 'insert') {
        if (outline && observationPrimitiveCount(outline)) visibleObjects.push(outline)
        object.traverse(child => {
          if (child !== object && observationPrimitiveCount(child)) visibleObjects.push(child)
        })
      }
      observationEntries.push({ object, visibleObjects, counts, field: kind === 'insert' ? 'markerCount'
        : object.isLineSegments ? 'geometrySegments' : 'geometryTriangles' })
    }
    for (const { object, lineHandles, handle } of faceBorders) {
      if (Array.isArray(lineHandles)) {
        const counts = new Map()
        const count = observationPrimitiveCount(object)
        for (let i = 0; i < count; i++) {
          const h = lineHandles[i]
          if (h != null) counts.set(h, (counts.get(h) || 0) + 1)
        }
        if (counts.size) observationEntries.push({ object, counts, field: 'geometrySegments' })
      } else if (handle != null) {
        observationEntries.push({ object, counts: new Map([[handle, observationPrimitiveCount(object)]]), field: 'geometrySegments' })
      }
    }
    const observation = { alive: true, rendered: false, serial: 0, generation: 0,
      pending: null, timer: null, history: [], committed: { version: 0, handles: [], entries: [], ms: null } }
    const observationCurrent = () => observation.alive && stateRef.current?.scene === scene
      && desiredSceneRef.current?.intake === activeIntake && desiredSceneRef.current?.drawingKey === sceneDrawingKey
    const solarDrawListeners = new Set()
    let solarDrawSerial = 0
    function invalidateObservation() {
      observation.generation++
      observation.pending = null
      if (observation.timer !== null) clearTimeout(observation.timer)
      observation.timer = null
    }
    let observationInput = null
    function observePointerDown(e) {
      invalidateObservation()
      observationInput = { start_ms: performance.now(), event_timestamp: e.timeStamp,
        trusted: e.isTrusted, pointerId: e.pointerId }
    }
    function armObservation(handles, kind, additive, e) {
      if (!observationInput || observationInput.pointerId !== e.pointerId || !observationCurrent()) return null
      const pending = { ...observationInput, requested_handles: [...new Set(handles)], kind, additive,
        generation: observation.generation, version: observation.committed.version, handler_finished_ms: null }
      observation.pending = pending
      return pending
    }
    function finishObservation(pending) {
      if (pending && observation.pending === pending) pending.handler_finished_ms = performance.now()
    }
    function selectionProof(pending) {
      const committed = observation.committed
      if (committed.version <= pending.version || pending.handler_finished_ms === null) return null
      const actual = new Set(committed.handles)
      if ((!pending.additive && actual.size !== pending.requested_handles.length)
        || pending.requested_handles.some(handle => !actual.has(handle))) return null
      const counts = new Map()
      for (const entry of committed.entries) if (observationVisible(entry.object)) {
        counts.set(entry.handle, (counts.get(entry.handle) || 0) + entry.count)
      }
      if (pending.requested_handles.some(handle => !(counts.get(handle) > 0))) return null
      return { selected_handles: [...committed.handles], highlight_geometry_count: [...counts.values()].reduce((a, b) => a + b, 0),
        highlight_committed_ms: committed.ms }
    }
    function observeRender() {
      if (!observationCurrent()) return
      observation.rendered = true
      const pending = observation.pending
      if (!pending || observation.timer !== null) return
      if (document.visibilityState !== 'visible') { invalidateObservation(); return }
      const proof = selectionProof(pending)
      if (!proof) return
      const version = observation.committed.version
      const render_ms = performance.now()
      // A task following rAF offers the browser a paint opportunity. This is
      // an observation of scheduling and submitted geometry, not GPU readback.
      observation.timer = setTimeout(() => {
        observation.timer = null
        if (!observationCurrent() || document.visibilityState !== 'visible'
          || observation.pending !== pending || observation.generation !== pending.generation
          || observation.committed.version !== version || !selectionProof(pending)) {
          if (observation.pending === pending) invalidateObservation()
          return
        }
        observation.history.push({ serial: ++observation.serial, kind: pending.kind, additive: pending.additive,
          start_ms: pending.start_ms, event_timestamp: pending.event_timestamp, trusted: pending.trusted,
          pointerId: pending.pointerId, handler_finished_ms: pending.handler_finished_ms, ...proof,
          render_ms, after_frame_ms: performance.now(), requested_handles: [...pending.requested_handles] })
        if (observation.history.length > 64) observation.history.shift()
        observation.pending = null
      }, 0)
    }

    // rendered-count assertion (acceptance: rendered == intake lengths)
    // eslint-disable-next-line no-console
    console.log(
      `[CADViewport] rendered ${polylines.length} polylines (intake ${polylines.length}), ` +
      `${nInserts} inserts (intake ${inserts.length}), ` +
      `${nFaces} faces3d (intake ${faces3d.length})`,
    )

    let lastCamPos = ''
    let lastCamTarget = ''
    let poseDatasetDirty = false
    function recordCameraPose() {
      poseDatasetDirty = false
      const pos = camera.position
        .toArray()
        .map((value) => Number(value.toFixed(4)))
        .join(',')
      const tgt = controls.target
        .toArray()
        .map((value) => Number(value.toFixed(4)))
        .join(',')
      if (pos !== lastCamPos) {
        lastCamPos = pos
        mount.dataset.cameraPosition = pos
      }
      if (tgt !== lastCamTarget) {
        lastCamTarget = tgt
        mount.dataset.cameraTarget = tgt
      }
    }
    const markPoseDatasetDirty = () => { poseDatasetDirty = true }

    function applyFrustum() {
      const w = rendererWidth || mount.clientWidth, h = rendererHeight || mount.clientHeight
      if (!sculpture && safeRectRef.current) {
        const fit = safeFitFrustum({ width: w, height: h, safe: safeRectRef.current, bounds: fitFrame })
        if (!fit) return null
        camera.left = -fit.halfW; camera.right = fit.halfW
        camera.top = fit.halfH; camera.bottom = -fit.halfH
        frustumWidth = w; frustumHeight = h
        camera.updateProjectionMatrix()
        return fit
      }
      const viewAspect = w / h
      const frameW = sculpture ? dataW : fitFrame.w, frameH = sculpture ? dataH : fitFrame.h
      const dataAspect = frameW / frameH
      const margin = sculpture ? 1.28 : 1.08
      let halfW, halfH
      if (dataAspect > viewAspect) {
        halfW = (frameW / 2) * margin
        halfH = halfW / viewAspect
      } else {
        halfH = (frameH / 2) * margin
        halfW = halfH * viewAspect
      }
      camera.left = -halfW; camera.right = halfW
      camera.top = halfH; camera.bottom = -halfH
      frustumWidth = w; frustumHeight = h
      camera.updateProjectionMatrix()
    }

    // `home` (the Fit tool, setView('home')) drops a version focus and frames the content.
    function fitToBounds(home = false) {
      if (home) fitFrame = contentFrame
      if (!sculpture) camera.up.set(0, 1, 0)
      const fit = applyFrustum()
      const centerX = fit?.centerX ?? (sculpture ? cx : fitFrame.cx), centerY = fit?.centerY ?? (sculpture ? cy : fitFrame.cy)
      const targetZ = bridge ? bridgeMinZ / 2 + bridgeMaxZ / 2
        : isFinite(minDisplayZ) && isFinite(maxDisplayZ)
          ? (minDisplayZ + maxDisplayZ) / 2
          : 0
      if (sculpture && rotateEnabledRef.current) {
        camera.position.set(
          cx + dataSpan * 0.42,
          cy - dataSpan * 0.2,
          bridge ? bridgeMaxZ + Math.max(100, dataSpan * 1.15) : targetZ + dataSpan * 1.15,
        )
      } else {
        camera.position.set(centerX, centerY, bridge ? bridgeMaxZ + 100 : 100)
      }
      camera.zoom = 1
      camera.updateProjectionMatrix()
      controls.target.set(centerX, centerY, targetZ)
      controls.update()
      updateFitState('fit')
      recordCameraPose()
      publishCamera()
    }
    // An edit to the same engine document rebuilds the scene; a view the
    // drafter moved stays where it was, anything else refits.
    const carryKey = cameraCarryKey(activeIntake, sculpture)
    const carried = cameraCarry(viewCarryRef.current, { key: carryKey, width, height })
    viewCarryRef.current = null
    if (carried) {
      applyCameraCarry(camera, controls.target, carried)
      frustumWidth = carried.width; frustumHeight = carried.height
      controls.update()
    } else {
      previousSafeRef.current = safeRectRef.current
      fitToBounds()
    }
    function updateFitState(event) {
      const next = nextFitState({ fitted: fittedRef.current, interacting: interactingRef.current }, event)
      fittedRef.current = next.fitted
      interactingRef.current = next.interacting
    }
    const onControlsStart = () => updateFitState('start')
    const onControlsChange = () => { updateFitState('change'); markPoseDatasetDirty(); publishCamera() }
    const onControlsEnd = () => updateFitState('end')
    controls.addEventListener('start', onControlsStart)
    controls.addEventListener('change', onControlsChange)
    controls.addEventListener('end', onControlsEnd)
    recordCameraPose()

    // --- picking: click (not drag) -> raycast -> handle ---------------------
    const raycaster = new THREE.Raycaster()
    const ndc = new THREE.Vector2()
    let down = null // { x, y, t, pointerId }
    const activeTouches = new Set()
    let suppressTouchPick = false
    const stackedPick = createStackedPickCycle()
    const stackedRoutePick = createStackedPickCycle()
    let lastRouteLayer = null
    function onPointerDown(e) {
      if (e.button !== 0) return // only left-click selects
      if (e.pointerType === 'touch' && (suppressTouchPick || e.isPrimary === false)) return
      if (down && down.pointerId !== e.pointerId && e.isPrimary === false) return
      down = { x: e.clientX, y: e.clientY, t: performance.now(), pointerId: e.pointerId }
    }
    function onPointerUp(e) {
      if (!down) return
      if (down.pointerId !== e.pointerId) return
      const moved = Math.hypot(e.clientX - down.x, e.clientY - down.y)
      const dt = performance.now() - down.t
      const wasClick = moved < CLICK_MOVE_PX && dt < CLICK_MAX_MS
      down = null
      if (!wasClick) return
      if (mount.closest('[data-cockpit-measuring="1"]')) return
      const rect = getCanvasRect()
      ndc.x = ((e.clientX - rect.left) / rect.width) * 2 - 1
      ndc.y = -((e.clientY - rect.top) / rect.height) * 2 + 1
      raycaster.setFromCamera(ndc, camera)
      const world = unprojectClientToPlane(camera, rect, e.clientX, e.clientY)
      const adjacent = unprojectClientToPlane(camera, rect, e.clientX + 1, e.clientY)
      const worldPerPixel = world && adjacent
        ? Math.hypot(adjacent.x - world.x, adjacent.y - world.y) : undefined
      raycaster.params.Line.threshold = pickLineThreshold(worldPerPixel)
      scene.updateMatrixWorld(true)
      const additive = e.shiftKey || e.ctrlKey || e.metaKey
      const routeLayer = stateRef.current?.solarLayer ?? null
      if (routeLayer !== lastRouteLayer || additive) stackedRoutePick.reset()
      lastRouteLayer = routeLayer
      if (!additive && routeLayer?.pickObjects.length) {
        const routeHits = raycaster.intersectObjects(routeLayer.pickObjects, false)
        const routeId = stackedRoutePick.pick(routeLayer.routesFromHits(routeHits), e.clientX, e.clientY, performance.now())
        selectSolarRoute(routeLayer, routeId)
        if (routeId !== null) {
          stackedPick.reset()
          return
        }
      }
      const hits = raycaster.intersectObjects(pickables, false)
      let handle
      if (additive) {
        stackedPick.reset()
        handle = pickHandleFromHits(hits)
      } else {
        handle = stackedPick.pick(stackedPickOrder(hits), e.clientX, e.clientY, performance.now())
      }
      const cb = onSelectRef.current
      if (cb) {
        const pending = armObservation(handle == null ? [] : [handle], 'click', additive, e)
        cb(handle, { additive })
        finishObservation(pending)
      }
    }
    function onPointerCancel(e) {
      if (down && down.pointerId === e.pointerId) down = null
    }
    function onPickMove(e) {
      stackedPick.move(e.clientX, e.clientY)
      stackedRoutePick.move(e.clientX, e.clientY)
    }
    let candidate = null
    let marquee = null
    function foreignPointer(e) { return !!marquee && e.pointerId !== marquee.pointerId }
    function endCandidate() {
      if (!candidate) return
      controls.enabled = candidate.controlsWereEnabled
      candidate = null
    }
    function clearMarquee() {
      invalidateObservation()
      endCandidate()
      down = null
      if (!marquee) return
      const pointerId = marquee.pointerId
      marquee.overlay.remove()
      marquee = null
      setMarqueeLive(false)
      try {
        if (dom.hasPointerCapture(pointerId)) dom.releasePointerCapture(pointerId)
      } catch {}
    }
    function drawMarquee(e) {
      const rect = getMountRect()
      const end = { x: e.clientX, y: e.clientY }
      marquee.overlay.dataset.mode = marqueeMode(marquee.start, end)
      Object.assign(marquee.overlay.style, {
        left: `${Math.min(marquee.start.x, end.x) - rect.left}px`,
        top: `${Math.min(marquee.start.y, end.y) - rect.top}px`,
        width: `${Math.abs(end.x - marquee.start.x)}px`,
        height: `${Math.abs(end.y - marquee.start.y)}px`,
      })
    }
    function startMarquee(e) {
      if (e.pointerType === 'touch') {
        activeTouches.add(e.pointerId)
        if (activeTouches.size > 1) suppressTouchPick = true
        clearMarquee()
        return
      }
      if (foreignPointer(e)) {
        e.stopPropagation()
        if (e.cancelable) e.preventDefault()
        return
      }
      if (candidate && !marquee && e.pointerId !== candidate.pointerId) {
        endCandidate()
        return
      }
      const callbacks = marqueeRef.current
      if (e.button !== 0 || candidate || marquee || !controls.enabled || rotateEnabledRef.current
        || typeof callbacks.gate !== 'function' || typeof callbacks.select !== 'function'
        || !callbacks.gate()) return
      candidate = {
        pointerId: e.pointerId, start: { x: e.clientX, y: e.clientY },
        controlsWereEnabled: controls.enabled,
      }
      controls.enabled = false
    }
    function moveMarquee(e) {
      if (foreignPointer(e)) {
        e.stopPropagation()
        return
      }
      if (!marquee && candidate && e.pointerId === candidate.pointerId
        && Math.hypot(e.clientX - candidate.start.x, e.clientY - candidate.start.y) >= CLICK_MOVE_PX) {
        down = null
        const overlay = document.createElement('div')
        overlay.className = 'viewer-marquee'
        overlay.style.pointerEvents = 'none'
        mount.appendChild(overlay)
        marquee = { pointerId: candidate.pointerId, start: candidate.start, overlay }
        setMarqueeLive(true)
        try { dom.setPointerCapture(e.pointerId) } catch {}
      }
      if (!marquee || e.pointerId !== marquee.pointerId) return
      e.stopPropagation()
      drawMarquee(e)
    }
    function finishMarquee(e) {
      if (!marquee && candidate && e.pointerId === candidate.pointerId) {
        endCandidate()
        return
      }
      if (foreignPointer(e)) {
        e.stopPropagation()
        return
      }
      if (!marquee || e.pointerId !== marquee.pointerId || e.button !== 0) return
      e.stopPropagation()
      const start = marquee.start
      const end = { x: e.clientX, y: e.clientY }
      if (Math.hypot(end.x - start.x, end.y - start.y) < CLICK_MOVE_PX) {
        clearMarquee()
        return
      }
      const mode = marqueeMode(start, end)
      const bounds = getCanvasRect()
      const mapping = marqueeMapping(camera, bounds, start, end,
        pl => bridge ? null : displayZ(pl) + 0.05)
      clearMarquee()
      const callbacks = marqueeRef.current
      if (!mapping || !callbacks.gate?.()) return
      const handles = marqueeHandles(polylines, mapping.rect, mode,
        (pl) => !pl.readOnly && (!callbacks.visibleLayers || callbacks.visibleLayers[pl.layer] !== false), mapping.project)
      const additive = e.shiftKey || e.ctrlKey || e.metaKey
      const pending = armObservation(handles, 'marquee', additive, e)
      callbacks.select?.(handles, e.altKey ? { additive, mode, subtract: true } : { additive, mode })
      finishObservation(pending)
    }
    function cancelMarquee(e) {
      if (foreignPointer(e)) {
        e.stopPropagation()
        return
      }
      const active = marquee || candidate
      if (!active || (e.pointerId !== undefined && e.pointerId !== active.pointerId)) return
      clearMarquee()
    }
    function orphanRelease(e) {
      if (activeTouches.delete(e.pointerId)) {
        // Window capture runs before picking, including releases outside the canvas.
        if (suppressTouchPick || e.type === 'pointercancel') down = null
        if (activeTouches.size === 0) suppressTouchPick = false
      }
      const active = marquee || candidate
      if (active && e.pointerId === active.pointerId && !mount.contains(e.target)) clearMarquee()
    }
    clearMarqueeRef.current = clearMarquee
    mount.addEventListener('pointerdown', startMarquee, true)
    mount.addEventListener('pointerdown', observePointerDown, true)
    mount.addEventListener('pointercancel', invalidateObservation, true)
    window.addEventListener('pointercancel', invalidateObservation, true)
    document.addEventListener('visibilitychange', invalidateObservation)
    mount.addEventListener('pointermove', moveMarquee, true)
    mount.addEventListener('pointerup', finishMarquee, true)
    mount.addEventListener('pointercancel', cancelMarquee, true)
    mount.addEventListener('lostpointercapture', cancelMarquee, true)
    window.addEventListener('pointerup', orphanRelease, true)
    window.addEventListener('pointercancel', orphanRelease, true)
    dom.addEventListener('pointerdown', onPointerDown)
    dom.addEventListener('pointerup', onPointerUp)
    dom.addEventListener('pointercancel', onPointerCancel)
    dom.addEventListener('pointermove', onPickMove)

    let raf
    const labels = drawingRenderer?.labelOverlay(mount, drawing, name => colorForLayerRef.current(name))
    const renderScene = () => {
      renderer.render(scene, camera)
      labels?.paint(camera, marqueeRef.current.visibleLayers, rendererWidth, rendererHeight, renderer.getPixelRatio())
    }
    function renderWithSolarObservation() {
      const rect = getCanvasRect()
      if (!solarDrawListeners.size || !observationCurrent() ||
          document.visibilityState !== 'visible' || !mount.isConnected ||
          rect.width <= 0 || rect.height <= 0) return renderScene()
      const overlay = committedSolarOverlay.current
      const { solarLayer, solarOverlay: attachedOverlay } = stateRef.current
      const graphRev = overlay?.graphRev ?? activeIntake.solar_design_graph?.rev
      const graphSha256 = overlay?.graphSha256 ?? activeIntake.solar_design_graph_sha256
      if (!overlay || renderer.getContext().isContextLost() ||
          !Number.isSafeInteger(graphRev) || graphRev < 0 ||
          typeof graphSha256 !== 'string' || !/^[a-f0-9]{64}$/.test(graphSha256) ||
          attachedOverlay !== overlay) return renderScene()
      let memberships
      if (solarLayer) memberships = solarLayer.captureStringDraws(renderScene)
      else {
        renderScene()
        memberships = Object.freeze([])
      }
      if (memberships === null) return
      const record = Object.freeze({
        drawingKey: observationDrawingKey(sceneDrawingKey, activeIntake,
          observationBindingRef.current.binding, observationBindingRef.current.parentDrawingKey),
        graphRev, graphSha256, serial: ++solarDrawSerial, render_ms: performance.now(), memberships,
      })
      for (const listener of [...solarDrawListeners]) {
        try { listener(record) } catch { solarDrawListeners.delete(listener) }
      }
    }
    function animate() {
      raf = requestAnimationFrame(animate)
      controls.update()
      // string-route draw-on animation (site stage); no-op when absent
      const sa = stateRef.current && stateRef.current.stringAnim
      if (sa) sa.tick()
      renderWithSolarObservation()
      observeRender()
      if (poseDatasetDirty) recordCameraPose()
    }
    animate()

    function onResize() {
      const w = mount.clientWidth, h = mount.clientHeight
      if (!(w > 0) || !(h > 0)) {
        refreshCanvasRect()
        return
      }
      if (w !== rendererWidth || h !== rendererHeight) {
        rendererWidth = w; rendererHeight = h
        renderer.setSize(w, h)
      }
      refreshCanvasRect()
      const action = resizeCameraAction({
        frustumWidth, frustumHeight, width: w, height: h,
        fitted: fittedRef.current, sculpture, safe: safeRectRef.current,
      })
      if (action === 'refit') fitToBounds()
      else if (action === 'frustum') applyFrustum()
      if (!stateRef.current?.focusOutline && focusMarkerRef.current?.drawingKey === sceneDrawingKey) setFocusMarker(focusMarkerRef.current.bounds)
      publishCamera()
    }
    const ro = new ResizeObserver(() => { onResize(); publishCamera() })
    ro.observe(mount)
    const onScroll = (e) => {
      if (e.target === document || e.target === window || (e.target instanceof Node && e.target.contains(dom))) {
        refreshCanvasRect()
      }
    }
    window.addEventListener('scroll', onScroll, { passive: true, capture: true })
    window.addEventListener('resize', refreshCanvasRect, { passive: true })

    const sceneState = {
      drawing,
      labels,
      intake: activeIntake, drawingKey: sceneDrawingKey,
      renderStats: {
        paths: polylines.length,
        layers: Array.isArray(activeIntake.layers) ? activeIntake.layers.length
          : new Set([...layerGroups.keys(), ...insertLayerGroups.keys(), ...faceLayerGroups.keys()]).size,
        markerReferences: nInserts,
        omitted: blocks.truncated + truncatedDimensions + (activeIntake.truncated || 0),
      },
      scene, root, origin, camera, renderer, controls, layerGroups, insertLayerGroups, faceLayerGroups, pickIndex,
      highlightGroup, markerGroup, overlayGroup, selectionGroup, pendingGroup,
      stringGroup, rubberGroup, snapGroup, stringAnim: null,
      fitToBounds, dataSpan, tokens, sculpture, bridge,
      getCanvasRect, refreshCanvasRect, recordCameraPose,
      canRoll: () => !candidate && !marquee,
      solarGroup, solarLayer: null, solarOverlay: null,
      observation,
    }
    stateRef.current = sceneState
    const observationAPI = Object.freeze({
      // The caller owns storage and the canvas evidence. This observes only
      // viewport-intersecting geometry submitted by the mounted renderer.
      subscribeSolarDraws(listener) {
        if (!observationCurrent() || typeof listener !== 'function') return null
        solarDrawListeners.add(listener)
        return () => solarDrawListeners.delete(listener)
      },
      snapshot() {
        if (!observationCurrent() || !observation.rendered) return null
        const rows = new Map()
        for (const entry of observationEntries) {
          const visible = (entry.visibleObjects || [entry.object]).some(observationVisible)
          for (const [handle, count] of entry.counts) {
            if (!count) continue
            if (!rows.has(handle)) rows.set(handle, { handle, geometryTriangles: 0, geometrySegments: 0, markerCount: 0 })
            if (visible) rows.get(handle)[entry.field] += count
          }
        }
        return { drawingKey: observationDrawingKey(sceneDrawingKey, activeIntake,
          observationBindingRef.current.binding, observationBindingRef.current.parentDrawingKey), handles: [...rows.values()],
          omitted: { blocks: blocks.truncated, activeIntake: truncatedDimensions + (activeIntake.truncated || 0) },
          selections: observation.history.map(record => ({ ...record,
            selected_handles: [...record.selected_handles], requested_handles: [...record.requested_handles] })) }
      },
      project(wx, wy) {
        if (!observationCurrent() || !observation.rendered || !Number.isFinite(wx) || !Number.isFinite(wy)) return null
        const v = new THREE.Vector3(wx, wy, 0).project(camera)
        const rect = getCanvasRect()
        return { x: rect.left + (v.x * 0.5 + 0.5) * rect.width, y: rect.top + (-v.y * 0.5 + 0.5) * rect.height }
      },
    })
    mount.__leafViewerObservation = observationAPI
    if (focusMarkerRef.current?.drawingKey === sceneDrawingKey) setFocusMarker(focusMarkerRef.current.bounds)
    else focusMarkerRef.current = null
    publishCamera()
    onSceneReadyRef.current?.()

    const depthSpan = isFinite(minDisplayZ) && isFinite(maxDisplayZ)
      ? maxDisplayZ - minDisplayZ
      : 0
    mount.dataset.viewMode = sculpture ? 'panel-sculpture' : 'flat'
    mount.dataset.depthSpan = depthSpan.toFixed(3)

    // DEV-only test hook: project a world point to a client pixel so automated
    // verification can dispatch a real click on a known entity. Stripped from
    // production builds (dead-code eliminated when import.meta.env.DEV is false).
    if (import.meta.env.DEV) {
      mount.__cadviewer = {
        project(wx, wy) {
          const v = new THREE.Vector3(wx, wy, 0).project(camera)
          const rect = getCanvasRect()
          return {
            x: rect.left + (v.x * 0.5 + 0.5) * rect.width,
            y: rect.top + (-v.y * 0.5 + 0.5) * rect.height,
          }
        },
        cameraPose() {
          return {
            position: camera.position.toArray().map((value) => Number(value.toFixed(4))),
            target: controls.target.toArray().map((value) => Number(value.toFixed(4))),
            near: camera.near,
            far: camera.far,
          }
        },
        // W3 surface twins (same helpers the ref API uses), so automated
        // checks can drive them without holding the React ref.
        unproject(clientX, clientY) {
          return unprojectClientToPlane(camera, getCanvasRect(), clientX, clientY)
        },
        setView(pose) {
          if (pose === 'home') { fitToBounds(true); return true }
          if (pose && typeof pose === 'object') fittedRef.current = false
          const changed = applyViewPose(camera, controls.target, pose)
          if (changed) { controls.update(); recordCameraPose() }
          return changed
        },
        getPose() {
          return cameraPose(camera, controls.target, getCanvasRect())
        },
      }
    }

    // let the dynamic-overlay effects re-apply against this fresh scene
    setBuildTick((t) => t + 1)

    return () => {
      observation.alive = false
      solarDrawListeners.clear()
      invalidateObservation()
      if (mount.__leafViewerObservation === observationAPI) delete mount.__leafViewerObservation
      mount.removeEventListener('pointerdown', observePointerDown, true)
      mount.removeEventListener('pointercancel', invalidateObservation, true)
      window.removeEventListener('pointercancel', invalidateObservation, true)
      document.removeEventListener('visibilitychange', invalidateObservation)
      channel().cancelPending()
      viewCarryRef.current = captureCameraCarry(camera, controls.target, {
        key: carryKey, fitted: fittedRef.current,
        width: frustumWidth, height: frustumHeight,
      })
      cancelAnimationFrame(raf)
      ro.disconnect()
      window.removeEventListener('scroll', onScroll, true)
      window.removeEventListener('resize', refreshCanvasRect)
      dom.removeEventListener('pointerdown', onPointerDown)
      clearMarquee()
      if (clearMarqueeRef.current === clearMarquee) clearMarqueeRef.current = null
      mount.removeEventListener('pointerdown', startMarquee, true)
      mount.removeEventListener('pointermove', moveMarquee, true)
      mount.removeEventListener('pointerup', finishMarquee, true)
      mount.removeEventListener('pointercancel', cancelMarquee, true)
      mount.removeEventListener('lostpointercapture', cancelMarquee, true)
      window.removeEventListener('pointerup', orphanRelease, true)
      window.removeEventListener('pointercancel', orphanRelease, true)
      dom.removeEventListener('pointerup', onPointerUp)
      dom.removeEventListener('pointercancel', onPointerCancel)
      dom.removeEventListener('pointermove', onPickMove)
      controls.removeEventListener('start', onControlsStart)
      controls.removeEventListener('change', onControlsChange)
      controls.removeEventListener('end', onControlsEnd)
      interactingRef.current = false
      detachDoubleMiddleFit()
      controls.dispose()
      labels?.dispose()
      renderer.dispose()
      if (renderer.domElement.parentNode) renderer.domElement.parentNode.removeChild(renderer.domElement)
      sceneState.solarLayer?.dispose()
      sceneState.solarLayer = null
      const disposedMaterials = new Set()
      scene.traverse((o) => {
        o.geometry?.dispose?.()
        const mats = Array.isArray(o.material) ? o.material : [o.material]
        for (const m of mats) {
          if (m && !disposedMaterials.has(m)) {
            disposedMaterials.add(m)
            m.dispose?.()
          }
        }
      })
      materialCache.clear()
      delete mount.dataset.viewMode
      delete mount.dataset.depthSpan
      delete mount.dataset.cameraPosition
      delete mount.dataset.cameraTarget
      delete mount.__cadviewer
      if (stateRef.current === sceneState) stateRef.current = null
      channel().publish({ pose: null, viewport: null })
    }
  }, [activeIntake, drawingRenderer, supplement, paletteRevision === undefined ? colorForLayer : null, background, panelSculpture, sceneDrawingKey])
  useEffect(() => () => { channelRef.current?.dispose(); channelRef.current = null }, [])

  useEffect(() => {
    const s = stateRef.current
    if (!s || !visibleSolarOverlay || s.intake !== visibleSolarOverlay.intake
      || s.drawingKey !== visibleSolarOverlay.drawingKey) {
      setSolarRouteLayer(null)
      return
    }
    s.solarOverlay = visibleSolarOverlay
    if (!visibleSolarOverlay.polylines.length) {
      setSolarRouteLayer(null)
      return () => { s.solarOverlay = null }
    }
    const layer = buildSolarGraphOverlayLayer(visibleSolarOverlay.polylines, s.origin)
    s.solarGroup.add(layer.group)
    s.solarLayer = layer
    setSolarRouteLayer(layer.pickObjects.length ? { layer, overlay: visibleSolarOverlay, id: null } : null)
    return () => {
      layer.dispose()
      if (s.solarLayer === layer) {
        s.solarLayer = null
        s.solarOverlay = null
      }
    }
  }, [visibleSolarOverlay, buildTick])

  useEffect(() => {
    if (paletteRevision === undefined || !stateRef.current) return
    const { drawing, layerGroups } = stateRef.current
    recolorLayerGroups(layerGroups, drawing
      ? name => drawing.layer(name, colorForLayerRef.current(name))
      : colorForLayerRef.current)
    stateRef.current.labels?.invalidate()
  }, [paletteRevision])

  useEffect(() => {
    const from = previousSafeRef.current
    previousSafeRef.current = safeRect
    const s = stateRef.current
    if (!s || s.sculpture) return
    const action = safeRectCameraAction({ fitted: fittedRef.current, from, to: safeRect })
    if (action === 'refit') { s.fitToBounds(); return }
    if (action !== 'shift') return
    const width = s.refreshCanvasRect().width
    const { dx, dy } = safeCenterShift({
      unitsPerPixel: (s.camera.right - s.camera.left) / (s.camera.zoom * width),
      from, to: safeRect,
    })
    s.camera.position.x += dx; s.camera.position.y += dy
    s.controls.target.x += dx; s.controls.target.y += dy
    s.controls.update()
  }, [safeRect])
  useEffect(() => { publishCamera() }, [safeRect])

  useImperativeHandle(ref, () => ({
    subscribeCamera: (listener) => channel().subscribe(listener),
    getDrawingScene: () => ({ ...desiredSceneRef.current, ready: sceneReady(),
      renderStats: sceneReady() ? stateRef.current.renderStats : null,
      engineObservationBinding: observationBindingRef.current?.binding ?? null }),
    canSetFocusMarker: (bounds) => sceneReady() && validObjectBounds(bounds),
    setFocusMarker,
    fit: () => stateRef.current?.fitToBounds(true),
    frame: (bounds, share = 0.4) => {
      const s = stateRef.current
      if (!s || s.sculpture || !bounds || !Number.isFinite(share) || share <= 0) return false
      const { width, height } = s.getCanvasRect()
      const fit = safeFitFrustum({ width, height, safe: safeRectRef.current, margin: 1 / share,
        bounds: { cx: (bounds.minX + bounds.maxX) / 2, cy: (bounds.minY + bounds.maxY) / 2,
          w: bounds.maxX - bounds.minX, h: bounds.maxY - bounds.minY } })
      if (!fit || !(fit.unitsPerPixel > 0)) return false
      applyViewPose(s.camera, s.controls.target, { center: { x: fit.centerX, y: fit.centerY },
        zoom: (s.camera.right - s.camera.left) / (width * fit.unitsPerPixel) })
      s.controls.update()
      fittedRef.current = false
      publishCamera()
      return true
    },
    // Rebuild scene geometry from a new intake version (e.g. a backend push of
    // the next drawing version). Disposes old geometry and clears the pending
    // ghost as part of the rebuild.
    applyVersion: (newIntake, readOnlyDisplay = null) => {
      setSupplement(readOnlyDisplay)
      if (stateRef.current && stateRef.current.intake !== (newIntake || intake)) stateRef.current.pending = true
      publishCamera(); setGroupHighlight([]); setInternalIntake(newIntake)
      onIntakeOverrideRef.current?.(newIntake || null, baseIntakeRef.current)
    },
    // Project a world point to a client pixel (production twin of the DEV
    // mount.__cadviewer hook — used by the site layer and automated checks).
    project: (wx, wy) => {
      const s = stateRef.current
      if (!s) return null
      const v = new THREE.Vector3(wx, wy, 0).project(s.camera)
      const rect = s.getCanvasRect()
      return {
        x: rect.left + (v.x * 0.5 + 0.5) * rect.width,
        y: rect.top + (-v.y * 0.5 + 0.5) * rect.height,
      }
    },
    // --- W3 shared-shell surface (math in viewerMath.js, node-tested) -------
    // Client pixel -> drawing-plane world point ({x,y} or null). The status
    // bar's cursor readout calls this from a rAF DOM-write path: no React
    // state, no allocation beyond the helper's own vectors.
    unproject,
    getViewMode: () => rotateEnabledRef.current || stateRef.current?.sculpture ? '3d' : '2d',
    // Snap the view: 'home' refits; {center?, zoom?} recenters preserving the
    // camera tilt. Snaps are instant by design - reduced-motion parity needs
    // no branch because there is no animation to suppress.
    setView: (pose) => {
      const s = stateRef.current
      if (!s) return false
      if (pose === 'home') { s.fitToBounds(true); return true }
      if (pose && typeof pose === 'object') fittedRef.current = false
      const changed = applyViewPose(s.camera, s.controls.target, pose)
      if (changed) { s.controls.update(); s.recordCameraPose() }
      publishCamera()
      return changed
    },
    rollDrawing: (direction) => {
      const s = stateRef.current
      if (!sceneReady() || s.sculpture || !controlsEnabledRef.current || rotateEnabledRef.current || !s.canRoll()) return false
      if (!rollDrawingCamera(s.camera, s.controls.target, direction)) return false
      fittedRef.current = false
      s.controls.update()
      s.recordCameraPose()
      publishCamera()
      return true
    },
    // Camera pose as plain data (position/target/zoom/near/far/worldPerPixel)
    // or null before layout - the scale readout's input.
    getPose: () => {
      const s = stateRef.current
      if (!s) return null
      return cameraPose(s.camera, s.controls.target, s.getCanvasRect())
    },
    // W4f slice A1: the rubber band. `pts` is [[x,y],...] in world units
    // (closed joins the last point back to the first); null clears it. One
    // LineSegments in the selection colour, depth-tested off so it reads
    // over the drawing; called per pointer move, so it disposes what it
    // replaces and allocates nothing when clearing an empty band.
    setRubberBand: (pts, closed = false) => {
      const s = stateRef.current
      if (!s) return false
      const g = s.rubberGroup
      for (const child of g.children) { child.geometry?.dispose?.(); child.material?.dispose?.() }
      g.clear()
      if (!Array.isArray(pts) || pts.length < 2) return true
      if (!pts.every(finiteXY)) return true
      const pos = []
      const n = pts.length
      for (let i = 0; i < n - 1; i++) pos.push(pts[i][0], pts[i][1], 2, pts[i + 1][0], pts[i + 1][1], 2)
      if (closed) pos.push(pts[n - 1][0], pts[n - 1][1], 2, pts[0][0], pts[0][1], 2)
      const geo = new THREE.BufferGeometry()
      geo.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(pos, s.origin), 3))
      const mat = new THREE.LineBasicMaterial({ color: s.tokens.select, depthTest: false })
      const mesh = new THREE.LineSegments(geo, mat)
      mesh.renderOrder = 10
      g.add(mesh)
      return true
    },
    // W4f-5: the object-snap marker, the snap kind's glyph `size` world units
    // across centred on the snapped point, or nothing. Called when the snap CHANGES (the
    // picker remembers the last one), so it disposes what it replaces and
    // allocates nothing when clearing an empty group.
    setHighlight: (ids, { nativeHandles = false, additive = false, subtract = false } = {}) => {
      const handles = Array.from(ids || [], (id) => {
        if (nativeHandles) return String(id)
        try { return BigInt(id).toString(16).toUpperCase() } catch { return String(id) }
      })
      if (subtract) {
        const removed = new Set(handles)
        setGroupHighlight(current => current.filter(handle => !removed.has(handle)))
      } else {
        setGroupHighlight(current => additive ? [...new Set([...current, ...handles])] : handles)
      }
    },
    // B1b: the glyph is the snap kind's own (snapMarkerSegments), so an
    // unknown kind or a bad point or size draws nothing.
    setSnapMarker: (pt, size = 1) => {
      const s = stateRef.current
      if (!s) return false
      const g = s.snapGroup
      for (const child of g.children) { child.geometry?.dispose?.(); child.material?.dispose?.() }
      g.clear()
      const segments = snapMarkerSegments(pt, size)
      if (!segments.length) return true
      const pos = []
      for (const [[x1, y1], [x2, y2]] of segments) pos.push(x1, y1, 2, x2, y2, 2)
      const geo = new THREE.BufferGeometry()
      geo.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(pos, s.origin), 3))
      const mat = new THREE.LineBasicMaterial({ color: s.tokens.select, depthTest: false })
      const mesh = new THREE.LineSegments(geo, mat)
      mesh.renderOrder = 11
      g.add(mesh)
      return true
    },
  }), [])

  // --- controls enable/disable (site stage: static hero) --------------------
  useEffect(() => {
    const s = stateRef.current
    if (s) {
      configureControls(s.controls, controlsEnabled, rotateEnabled)
      publishCamera()
    }
  }, [controlsEnabled, rotateEnabled, buildTick])

  // --- string routes (site stage draw-on animation) --------------------------
  // [{id, color?, pts:[[x,y],...]}] -> THREE.Line per route in stringGroup.
  // Animated inside the EXISTING rAF loop (stateRef.stringAnim.tick): strings
  // draw on sequentially at ~650 world-units/s via setDrawRange, with the
  // in-flight vertex interpolated for a smooth head + a glowing head sprite;
  // 2.6s hold at full, then loop. prefers-reduced-motion -> fully drawn, no
  // animation. No routes -> everything here is a no-op (byte-compatible).
  useEffect(() => {
    const s = stateRef.current
    if (!s) return undefined
    const g = s.stringGroup
    s.stringAnim = null
    g.clear()
    // Observable receipt for automation (W4c-V3): the mount says how many
    // routes are actually drawn, and says NOTHING when none are - e2e
    // asserts the honesty gates through this attribute.
    const routeCount = stringRoutes ? stringRoutes.filter((rt) => (rt.pts || []).length >= 2).length : 0
    const mountEl = mountRef.current
    if (mountEl) {
      if (routeCount > 0) mountEl.dataset.stringRoutes = String(routeCount)
      else delete mountEl.dataset.stringRoutes
    }
    if (!stringRoutes || stringRoutes.length === 0) return undefined

    const disposables = []
    const entries = []
    for (const rt of stringRoutes) {
      const pts = rt.pts || []
      if (pts.length < 2 || !pts.every(finiteXY)) continue
      const pos = new Float32Array(pts.length * 3)
      for (let i = 0; i < pts.length; i++) {
        pos[i * 3] = pts[i][0] - s.origin.x; pos[i * 3 + 1] = pts[i][1] - s.origin.y; pos[i * 3 + 2] = 4
      }
      const geo = new THREE.BufferGeometry()
      geo.setAttribute('position', new THREE.BufferAttribute(pos, 3))
      const mat = new THREE.LineBasicMaterial({
        color: rt.color || s.tokens.overlay, transparent: true, opacity: 0.95, depthTest: false,
      })
      const line = new THREE.Line(geo, mat)
      line.renderOrder = 14
      g.add(line)
      disposables.push(geo, mat)
      const cum = [0]; let len = 0
      for (let i = 1; i < pts.length; i++) {
        len += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
        cum.push(len)
      }
      entries.push({ geo, pos, orig: pos.slice(), n: pts.length, cum, len, dirty: null })
    }
    if (entries.length === 0) return undefined

    const reduced = typeof window !== 'undefined' && window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches
    if (reduced) {
      for (const e of entries) e.geo.setDrawRange(0, e.n)
      return () => { if (stateRef.current) stateRef.current.stringGroup.clear(); disposables.forEach((d) => d.dispose()) }
    }

    // glowing head sprite (one, repositioned onto the active string)
    const headTex = makeGlowTexture()
    const headMat = new THREE.SpriteMaterial({
      map: headTex, transparent: true, depthTest: false, blending: THREE.AdditiveBlending,
    })
    const head = new THREE.Sprite(headMat)
    const hsz = s.dataSpan * 0.02
    head.scale.set(hsz, hsz, 1)
    head.renderOrder = 15
    head.visible = false
    g.add(head)
    disposables.push(headTex, headMat)

    for (const e of entries) e.geo.setDrawRange(0, 0)
    const restore = (e) => {
      if (e.dirty == null) return
      const i = e.dirty
      e.pos[i * 3] = e.orig[i * 3]; e.pos[i * 3 + 1] = e.orig[i * 3 + 1]
      e.geo.attributes.position.needsUpdate = true
      e.dirty = null
    }
    const total = entries.reduce((a, e) => a + e.len / STRING_SPEED + STRING_GAP_S, 0) + STRING_HOLD_S
    const t0 = performance.now()
    s.stringAnim = {
      tick() {
        const t = ((performance.now() - t0) / 1000) % total
        let acc = 0
        let headOn = false
        for (const e of entries) {
          const dur = e.len / STRING_SPEED
          if (t >= acc + dur + STRING_GAP_S) {
            restore(e)
            e.geo.setDrawRange(0, e.n)
          } else if (t > acc) {
            const dist = Math.min((t - acc) * STRING_SPEED, e.len)
            let i = 0
            while (i < e.n - 2 && e.cum[i + 1] <= dist) i++
            const span = e.cum[i + 1] - e.cum[i] || 1
            const k = Math.min(Math.max((dist - e.cum[i]) / span, 0), 1)
            const ax = e.orig[i * 3], ay = e.orig[i * 3 + 1]
            const bx = e.orig[(i + 1) * 3], by = e.orig[(i + 1) * 3 + 1]
            const hx = ax + (bx - ax) * k, hy = ay + (by - ay) * k
            restore(e)
            e.pos[(i + 1) * 3] = hx; e.pos[(i + 1) * 3 + 1] = hy
            e.dirty = i + 1
            e.geo.attributes.position.needsUpdate = true
            e.geo.setDrawRange(0, i + 2)
            if (dist < e.len) { head.position.set(hx, hy, 4.5); head.visible = true; headOn = true }
          } else {
            restore(e)
            e.geo.setDrawRange(0, 0)
          }
          acc += dur + STRING_GAP_S
        }
        if (!headOn) head.visible = false
      },
    }

    return () => {
      if (stateRef.current) {
        stateRef.current.stringAnim = null
        stateRef.current.stringGroup.clear()
      }
      disposables.forEach((d) => d.dispose())
    }
  }, [stringRoutes, buildTick])

  // --- layer visibility ----------------------------------------------------
  useEffect(() => {
    const s = stateRef.current
    if (!s) return
    for (const groups of [s.layerGroups, s.insertLayerGroups, s.faceLayerGroups]) {
      for (const [layer, group] of groups) {
        group.visible = visibleLayers ? visibleLayers[layer] !== false : true
      }
    }
  }, [visibleLayers, buildTick])

  // --- result highlight handles (CONTRACT §3, result-driven) ---------------
  useEffect(() => {
    const s = stateRef.current
    if (!s) return
    const g = s.highlightGroup
    g.clear()
    if (!highlightHandles || highlightHandles.length === 0) return
    const fillPos = [], linePos = []
    for (const h of highlightHandles) for (const d of s.pickIndex.get(h) || []) {
      if (!d || d.kind !== 'poly') continue
      const pts = d.pts
      for (let i = 1; !d.strokeOnly && i < pts.length - 1; i++) {
        fillPos.push(pts[0][0], pts[0][1], 1)
        fillPos.push(pts[i][0], pts[i][1], 1)
        fillPos.push(pts[i + 1][0], pts[i + 1][1], 1)
      }
      if (s.bridge) for (const value of vertexSegments(pts, d.closed)) linePos.push(value)
      for (let i = 0; !s.bridge && i < pts.length - (d.strokeOnly ? 1 : 0); i++) {
        const a = pts[i], b = pts[(i + 1) % pts.length]
        linePos.push(a[0], a[1], 1.1, b[0], b[1], 1.1)
      }
    }
    const fg = new THREE.BufferGeometry()
    fg.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(fillPos, s.origin), 3))
    const fm = new THREE.MeshBasicMaterial({ color: s.tokens.select, transparent: true, opacity: 0.35, depthTest: false, depthWrite: false })
    const fMesh = new THREE.Mesh(fg, fm); fMesh.renderOrder = 10; g.add(fMesh)

    const lg = new THREE.BufferGeometry()
    lg.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(linePos, s.origin), 3))
    const lm = new THREE.LineBasicMaterial({ color: s.tokens.select, transparent: true, opacity: 1, depthTest: false })
    const lMesh = new THREE.LineSegments(lg, lm); lMesh.renderOrder = 11; g.add(lMesh)
  }, [highlightHandles, buildTick])

  // --- user selection highlight (picking-driven, independent of results) ---
  useEffect(() => {
    const s = stateRef.current
    if (!s) return
    const g = s.selectionGroup
    for (const child of g.children) {
      child.geometry.dispose()
      child.material.dispose()
    }
    g.clear()
    const committed = { version: s.observation.committed.version + 1,
      handles: [...new Set([selectedHandle, ...groupHighlight].filter(Boolean))], entries: [], ms: performance.now() }
    s.observation.committed = committed
    if (!selectedHandle && !groupHighlight.length) return
    const col = s.tokens.select
    const z = 5

    for (const handle of new Set([selectedHandle, ...groupHighlight].filter(Boolean))) {
    const firstChild = g.children.length
    for (const d of s.pickIndex.get(handle) || []) {
    if (visibleLayers?.[d.layer] === false) continue
    if (d.kind === 'poly' || d.kind === 'face') {
      const pts = d.pts
      const fillPos = [], linePos = []
      const strokeOnly = d.kind === 'poly' && d.strokeOnly
      for (let i = 1; !strokeOnly && i < pts.length - 1; i++) {
        fillPos.push(pts[0][0], pts[0][1], z)
        fillPos.push(pts[i][0], pts[i][1], z)
        fillPos.push(pts[i + 1][0], pts[i + 1][1], z)
      }
      if (s.bridge && d.kind === 'poly') for (const value of vertexSegments(pts, d.closed)) linePos.push(value)
      for (let i = 0; !(s.bridge && d.kind === 'poly') && i < pts.length - (strokeOnly ? 1 : 0); i++) {
        const a = pts[i], b = pts[(i + 1) % pts.length]
        linePos.push(a[0], a[1], z + 0.1, b[0], b[1], z + 0.1)
      }
      const fg = new THREE.BufferGeometry()
      fg.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(fillPos, s.origin), 3))
      const fm = new THREE.MeshBasicMaterial({ color: col, transparent: true, opacity: 0.28, depthTest: false, depthWrite: false })
      const fMesh = new THREE.Mesh(fg, fm); fMesh.renderOrder = 20; g.add(fMesh)
      const lg = new THREE.BufferGeometry()
      lg.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(linePos, s.origin), 3))
      const lm = new THREE.LineBasicMaterial({ color: col, transparent: true, opacity: 1, depthTest: false })
      const lMesh = new THREE.LineSegments(lg, lm); lMesh.renderOrder = 21; g.add(lMesh)
    } else if (d.kind === 'insert') {
      // square outline slightly larger than the glyph, honoring rot/scale
      const o = d.hs * 1.35
      const local = [
        -o, -o, 0, o, -o, 0, o, -o, 0, o, o, 0,
        o, o, 0, -o, o, 0, -o, o, 0, -o, -o, 0,
      ]
      const lg = new THREE.BufferGeometry()
      lg.setAttribute('position', new THREE.Float32BufferAttribute(local, 3))
      const lm = new THREE.LineBasicMaterial({ color: col, transparent: true, opacity: 1, depthTest: false })
      const lMesh = new THREE.LineSegments(lg, lm)
      lMesh.position.set(d.pt[0] - s.origin.x, d.pt[1] - s.origin.y, z)
      lMesh.rotation.z = THREE.MathUtils.degToRad(d.rot)
      lMesh.scale.set(d.scale[0], d.scale[1], 1)
      lMesh.renderOrder = 21
      g.add(lMesh)
    }
    }
    for (const object of g.children.slice(firstChild)) {
      const count = observationPrimitiveCount(object)
      if (count) committed.entries.push({ object, handle, count })
    }
    }
  }, [selectedHandle, groupHighlight, visibleLayers, buildTick])

  // --- markers (result-driven) ---------------------------------------------
  useEffect(() => {
    const s = stateRef.current
    if (!s) return
    const g = s.markerGroup
    g.clear()
    if (!markers || markers.length === 0) return
    const r = s.dataSpan * 0.012
    const pos = []
    for (const m of markers) {
      const [x, y] = m.pt
      pos.push(x - r, y, 2, x + r, y, 2)
      pos.push(x, y - r, 2, x, y + r, 2)
      pos.push(x - r, y, 2, x, y + r, 2)
      pos.push(x, y + r, 2, x + r, y, 2)
      pos.push(x + r, y, 2, x, y - r, 2)
      pos.push(x, y - r, 2, x - r, y, 2)
    }
    const geo = new THREE.BufferGeometry()
    geo.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(pos, s.origin), 3))
    const mat = new THREE.LineBasicMaterial({ color: s.tokens.danger, depthTest: false })
    const mesh = new THREE.LineSegments(geo, mat); mesh.renderOrder = 12; g.add(mesh)
  }, [markers, buildTick])

  // --- overlay polylines (result-driven) -----------------------------------
  useEffect(() => {
    const s = stateRef.current
    if (!s) return
    const g = s.overlayGroup
    g.clear()
    if (!overlayPolylines || overlayPolylines.length === 0) return
    for (const ov of overlayPolylines) {
      const pts = ov.pts || []
      const pos = []
      for (let i = 0; i < pts.length - 1; i++) {
        pos.push(pts[i][0], pts[i][1], 1.5, pts[i + 1][0], pts[i + 1][1], 1.5)
      }
      const geo = new THREE.BufferGeometry()
      geo.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(pos, s.origin), 3))
      const mat = new THREE.LineBasicMaterial({ color: ov.color || s.tokens.overlay, depthTest: false })
      const mesh = new THREE.LineSegments(geo, mat); mesh.renderOrder = 9; g.add(mesh)
    }
  }, [overlayPolylines, buildTick])

  // --- pending-edit ghost overlay (optimistic, pre-commit) -----------------
  useEffect(() => {
    const s = stateRef.current
    if (!s) return
    const g = s.pendingGroup
    g.clear()
    if (!pendingEdit) return
    const addedCol = s.tokens.ghost
    const removeCol = s.tokens.ghostRemove
    const z = 3

    // added: dashed low-opacity ghost of the proposed new geometry
    const addPos = []
    for (const ent of pendingEdit.added || []) {
      const pts = ent.pts
      if (!pts) continue
      const n = ent.closed === false ? pts.length - 1 : pts.length
      for (let i = 0; i < n; i++) {
        const a = pts[i], b = pts[(i + 1) % pts.length]
        addPos.push(a[0], a[1], z, b[0], b[1], z)
      }
    }
    if (addPos.length) {
      const geo = new THREE.BufferGeometry()
      geo.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(addPos, s.origin), 3))
      const mat = new THREE.LineDashedMaterial({
        color: addedCol, transparent: true, opacity: 0.85, depthTest: false,
        dashSize: s.dataSpan * 0.02, gapSize: s.dataSpan * 0.012,
      })
      const mesh = new THREE.LineSegments(geo, mat)
      mesh.computeLineDistances()
      mesh.renderOrder = 15
      g.add(mesh)
    }

    // removed: dashed "struck-out" outline over the entity being deleted
    const remPos = []
    for (const h of pendingEdit.removed || []) for (const d of s.pickIndex.get(h) || []) {
      if (!d || !d.pts) continue
      const pts = d.pts
      for (let i = 0; i < pts.length; i++) {
        const a = pts[i], b = pts[(i + 1) % pts.length]
        remPos.push(a[0], a[1], z, b[0], b[1], z)
      }
      // an X across the bbox to read as "removed"
      let mnx = Infinity, mny = Infinity, mxx = -Infinity, mxy = -Infinity
      for (const p of pts) {
        if (p[0] < mnx) mnx = p[0]; if (p[1] < mny) mny = p[1]
        if (p[0] > mxx) mxx = p[0]; if (p[1] > mxy) mxy = p[1]
      }
      remPos.push(mnx, mny, z, mxx, mxy, z)
      remPos.push(mnx, mxy, z, mxx, mny, z)
    }
    if (remPos.length) {
      const geo = new THREE.BufferGeometry()
      geo.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(remPos, s.origin), 3))
      const mat = new THREE.LineDashedMaterial({
        color: removeCol, transparent: true, opacity: 0.9, depthTest: false,
        dashSize: s.dataSpan * 0.018, gapSize: s.dataSpan * 0.01,
      })
      const mesh = new THREE.LineSegments(geo, mat)
      mesh.computeLineDistances()
      mesh.renderOrder = 15
      g.add(mesh)
    }
  }, [pendingEdit, buildTick])

  return (
    <div
      ref={mountRef}
      className={ENV_STUDIO_CONCEPT_C ? 'viewer-canvas leaf-cad' : 'viewer-canvas'}
      data-tour="viewer"
      data-safe-rect={!panelSculpture && safeRect ? [safeRect.left, safeRect.top, safeRect.width, safeRect.height].join(',') : undefined}
      data-group-highlight={groupHighlight.length ? groupHighlight.join(' ') : undefined}
      // The ONE element identity a WebGL entity gets, since it has no DOM
      // node of its own: the current selection, reflected through the same
      // `selectedHandle` prop the click-to-pick path already drives. No
      // selection means no attribute, never a fabricated handle.
      data-element-id={(selectedHandle && formatElementId('entity', selectedHandle)) || undefined}
    >
      {inspectorLayer && (
        <div className="selection-readout" style={{
          position: 'absolute', left: (safeRect?.left ?? 0) + 14, top: 'auto',
          bottom: safeRect ? `calc(100% - ${safeRect.top + safeRect.height - 14}px)` : 14,
          minWidth: 0, width: 'max-content', maxWidth: safeRect ? Math.max(0, safeRect.width - 28) : 'calc(100% - 28px)',
          cursor: 'auto',
        }}>
          <SolarRouteInspector overlay={inspectorLayer.overlay} selectedRouteId={inspectorLayer.id}
            onRouteSelect={id => selectSolarRoute(inspectorLayer.layer, id)} />
        </div>
      )}
      {glError && (
        <div className="viewer-fallback">
          3D preview needs WebGL, which is unavailable in this browser.
        </div>
      )}
    </div>
  )
})

export default Viewer
