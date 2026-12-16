import { useCallback, useEffect, useLayoutEffect, useRef } from 'react'

import {
  describePinAnchor,
  projectPinToOverlay,
  resolvePinPosition,
} from '../lib/annotationPins.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import AnnotationPinsPanel from './AnnotationPinsPanel.jsx'
import './annotationPins.css'

const CLICK_MOVE_PX = 5
const CLICK_MAX_MS = 500

/**
 * Drawing-space pin overlay mounted inside Viewer.jsx (one overlay mount line).
 * Subscribes to Viewer.subscribeCamera and writes pin marker transforms directly
 * on camera updates so pins remain locked to drawing coordinates across pan and
 * zoom without triggering React re-renders.
 */
export default function AnnotationPinsOverlay({
  controller,
  viewerRef,
  objectIndex = null,
  selectedHandle = null,
  safeRect = null,
  drawingKey = null,
  hasDrawing = false,
  onUiInteractChange = null,
}) {
  const overlayRef = useRef(null)
  const dockRef = useRef(null)
  const markerRefs = useRef(new Map())
  const draftMarkerRef = useRef(null)
  const latestRef = useRef(null)

  const {
    hasScope,
    filteredPins,
    counts,
    activePinId,
    placingPoint,
    draftAnchor,
    panelOpen,
    setPanelOpen,
    loading,
    loadError,
    startPointPin,
    cancelPlacing,
    pickDrawingPoint,
    focusAndFramePin,
  } = controller

  latestRef.current = { filteredPins, draftAnchor, objectIndex, viewerRef }

  useEscapeOwner('annotation-pin-place', placingPoint, cancelPlacing, { layer: 'command' })
  useEscapeOwner('annotation-pin-draft', !placingPoint && Boolean(draftAnchor), cancelPlacing, { layer: 'edit' })
  useEscapeOwner(
    'annotation-pins-panel',
    panelOpen && !placingPoint && !draftAnchor,
    () => setPanelOpen(false),
    { layer: 'drawer', scope: dockRef },
  )

  const syncMarkerPositions = useCallback(() => {
    const overlay = overlayRef.current
    const current = latestRef.current
    const viewer = current?.viewerRef?.current
    if (!overlay || !viewer || typeof viewer.project !== 'function') return
    const rect = overlay.getBoundingClientRect()
    if (!(rect.width > 0 && rect.height > 0)) return

    for (const pin of current.filteredPins) {
      const el = markerRefs.current.get(pin.id)
      if (!el) continue
      const projected = projectPinToOverlay(pin, current.objectIndex, viewer, rect)
      if (!projected || !projected.visible) {
        el.style.display = 'none'
        continue
      }
      el.style.display = ''
      el.style.transform = `translate3d(${projected.left}px, ${projected.top}px, 0) translate(-50%, -100%)`
      el.dataset.worldX = String(projected.worldX)
      el.dataset.worldY = String(projected.worldY)
    }

    const draftEl = draftMarkerRef.current
    if (draftEl && current.draftAnchor) {
      const projected = projectPinToOverlay({ anchor: current.draftAnchor }, current.objectIndex, viewer, rect)
      if (!projected || !projected.visible) {
        draftEl.style.display = 'none'
      } else {
        draftEl.style.display = ''
        draftEl.style.transform = `translate3d(${projected.left}px, ${projected.top}px, 0) translate(-50%, -100%)`
      }
    }
  }, [])

  // Subscribe to Viewer's camera channel and overlay size changes so pins track
  // drawing coordinates through every pan, zoom, fit, and resize.
  useEffect(() => {
    const viewer = viewerRef?.current
    const overlay = overlayRef.current
    let unsubscribe = null
    if (viewer && typeof viewer.subscribeCamera === 'function') {
      unsubscribe = viewer.subscribeCamera(() => syncMarkerPositions())
    }
    let ro = null
    if (overlay && typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => syncMarkerPositions())
      ro.observe(overlay)
    }
    syncMarkerPositions()
    return () => {
      unsubscribe?.()
      ro?.disconnect()
    }
  }, [viewerRef, syncMarkerPositions, hasDrawing, drawingKey])

  useLayoutEffect(() => {
    syncMarkerPositions()
  }, [filteredPins, draftAnchor, objectIndex, syncMarkerPositions])

  // Click-to-place pin in drawing coordinates (unprojected from client click
  // directly on the WebGL canvas, without interfering with pan drags).
  useEffect(() => {
    if (!placingPoint) return undefined
    const overlay = overlayRef.current
    const host = overlay?.parentElement
    if (!host) return undefined
    let down = null
    const onPointerDown = (event) => {
      if (event.button !== 0) return
      if (event.target?.tagName !== 'CANVAS') return
      down = { x: event.clientX, y: event.clientY, t: performance.now(), pointerId: event.pointerId }
    }
    const onPointerUp = (event) => {
      if (!down || event.pointerId !== down.pointerId) return
      const moved = Math.hypot(event.clientX - down.x, event.clientY - down.y)
      const dt = performance.now() - down.t
      down = null
      if (moved >= CLICK_MOVE_PX || dt >= CLICK_MAX_MS) return
      if (event.target?.tagName !== 'CANVAS') return
      const viewer = viewerRef?.current
      const world = typeof viewer?.unproject === 'function'
        ? viewer.unproject(event.clientX, event.clientY)
        : null
      if (world && Number.isFinite(world.x) && Number.isFinite(world.y)) {
        event.stopPropagation()
        pickDrawingPoint(world)
      }
    }
    const onPointerCancel = (event) => {
      if (down && event.pointerId === down.pointerId) down = null
    }
    host.addEventListener('pointerdown', onPointerDown, true)
    host.addEventListener('pointerup', onPointerUp, true)
    host.addEventListener('pointercancel', onPointerCancel, true)
    return () => {
      host.removeEventListener('pointerdown', onPointerDown, true)
      host.removeEventListener('pointerup', onPointerUp, true)
      host.removeEventListener('pointercancel', onPointerCancel, true)
    }
  }, [placingPoint, viewerRef, pickDrawingPoint])

  useEffect(() => () => { onUiInteractChange?.(false) }, [onUiInteractChange])

  const dockStyle = {
    right: safeRect ? `calc(100% - ${safeRect.left + safeRect.width - 14}px)` : 14,
    bottom: safeRect ? `calc(100% - ${safeRect.top + safeRect.height - 14}px)` : 14,
    maxWidth: safeRect ? Math.max(0, safeRect.width - 28) : 'calc(100% - 28px)',
  }
  const panelMaxHeight = safeRect ? Math.max(200, Math.min(440, safeRect.height - 88)) : 420
  const drawingReady = Boolean(hasDrawing && hasScope)

  const toggleLabel = loading && counts.all === 0
    ? 'Pins...'
    : loadError && counts.all === 0
      ? 'Pins (error)'
      : counts.open > 0
        ? `Pins (${counts.open} open)`
        : counts.all > 0
          ? `Pins (${counts.all})`
          : 'Pins'

  return (
    <div
      ref={overlayRef}
      className="annotation-pins-overlay"
      data-testid="annotation-pins-overlay"
      data-placing={placingPoint ? 'true' : undefined}
    >
      <div className="annotation-pins-layer" aria-label="Projected comment pins">
        {filteredPins.map((pin) => {
          const resolved = resolvePinPosition(pin, objectIndex)
          const active = pin.id === activePinId
          return (
            <button
              key={pin.id}
              ref={(node) => {
                if (node) markerRefs.current.set(pin.id, node)
                else markerRefs.current.delete(pin.id)
              }}
              type="button"
              className="annotation-pin-marker"
              data-testid="annotation-pin-marker"
              data-pin-id={pin.id}
              data-pin-status={pin.status}
              data-pin-active={active ? 'true' : undefined}
              data-anchor-kind={pin.anchor.kind}
              data-world-x={resolved ? String(resolved.x) : undefined}
              data-world-y={resolved ? String(resolved.y) : undefined}
              aria-label={`Pin ${pin.number} (${pin.status}) at ${describePinAnchor(pin, objectIndex)}: ${pin.body}`}
              title={`#${pin.number} (${pin.status}): ${pin.body}`}
              onPointerEnter={() => onUiInteractChange?.(true)}
              onPointerLeave={() => onUiInteractChange?.(false)}
              onClick={(event) => {
                event.stopPropagation()
                focusAndFramePin(pin.id)
              }}
            >
              {pin.number}
            </button>
          )
        })}
        {draftAnchor && (
          <span
            ref={draftMarkerRef}
            className="annotation-pin-marker"
            data-pin-draft="true"
            aria-hidden="true"
          >
            +
          </span>
        )}
      </div>

      <div
        ref={dockRef}
        className="annotation-pins-dock"
        style={dockStyle}
        onPointerEnter={() => onUiInteractChange?.(true)}
        onPointerLeave={() => onUiInteractChange?.(false)}
        onFocusCapture={() => onUiInteractChange?.(true)}
        onBlurCapture={(event) => {
          if (!dockRef.current?.contains(event.relatedTarget)) onUiInteractChange?.(false)
        }}
      >
        {panelOpen && (
          <AnnotationPinsPanel
            controller={controller}
            objectIndex={objectIndex}
            selectedHandle={selectedHandle}
            hasDrawing={drawingReady}
            variant="canvas"
            maxHeight={panelMaxHeight}
            onClose={() => setPanelOpen(false)}
          />
        )}
        <div className="annotation-pins-bar">
          <button
            type="button"
            className="annotation-pins-trigger"
            aria-expanded={panelOpen}
            data-testid="annotation-pins-toggle"
            onClick={() => setPanelOpen((open) => !open)}
          >
            {toggleLabel}
          </button>
          <button
            type="button"
            className="annotation-pins-trigger"
            aria-pressed={placingPoint}
            disabled={!drawingReady}
            data-testid="annotation-pins-quick-add"
            onClick={() => (placingPoint ? cancelPlacing() : startPointPin())}
          >
            {placingPoint ? 'Cancel' : '+ Pin'}
          </button>
        </div>
      </div>
    </div>
  )
}
