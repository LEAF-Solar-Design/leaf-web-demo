import React, { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react'
import Viewer from '../components/Viewer.jsx'
import { prepareDrawing, prepareDrawingData } from './presentation.js'
import { drawHatches, labelOverlay, wideStroke } from './render.js'
import {
  cachePreparedDrawing,
  countDrawingEntities,
  getCachedPreparedDrawing,
  shouldUseParseWorker,
} from '../workers/drawingPrepareCodec.js'
import {
  isWorkerAvailable,
  prepareDrawingOffThread,
} from '../workers/drawingParseClient.js'

// Keep the renderer and its Three.js extensions out of flag-off exports.
// The existing Viewer still owns the scene, camera, edit state and picking.
const renderer = { prepareDrawing, drawHatches, labelOverlay, wideStroke }

const BANNER_STYLE = {
  position: 'absolute',
  top: 12,
  left: '50%',
  transform: 'translateX(-50%)',
  zIndex: 12,
  maxWidth: 'min(520px, calc(100% - 24px))',
  padding: '6px 12px',
  borderRadius: 6,
  background: 'var(--leaf-raised)',
  border: '1px solid var(--leaf-line)',
  color: 'var(--leaf-ink)',
  fontSize: 12,
  lineHeight: 1.4,
  pointerEvents: 'auto',
}

export default forwardRef(function StudioViewer(
  { drawingFidelity, intake, panelSculpture = false, onLargeDrawingWarning = null, ...props },
  ref,
) {
  const innerRef = useRef(null)
  const versionAbortRef = useRef(null)
  const pendingHighlightRef = useRef(null)
  const awaitingVersionRef = useRef(false)
  const modeRef = useRef({ drawingFidelity, panelSculpture })
  modeRef.current = { drawingFidelity, panelSculpture }

  const needsPrepare = Boolean(drawingFidelity && !panelSculpture && intake && intake.source !== 'bridge')
  const [basePrepared, setBasePrepared] = useState({ intake: null, warning: '', error: '' })
  const [overrideNotice, setOverrideNotice] = useState({ active: false, warning: '', error: '' })

  useEffect(() => {
    setOverrideNotice({ active: false, warning: '', error: '' })
    if (versionAbortRef.current) {
      versionAbortRef.current.abort()
      versionAbortRef.current = null
    }
    awaitingVersionRef.current = false
    pendingHighlightRef.current = null

    if (!needsPrepare) {
      setBasePrepared({ intake, warning: intake?.largeDrawing?.message || '', error: '' })
      return undefined
    }

    const cached = getCachedPreparedDrawing(intake, null)
    if (cached) {
      setBasePrepared({ intake, warning: cached.largeDrawing?.message || '', error: '' })
      return undefined
    }

    if (!isWorkerAvailable() || !shouldUseParseWorker(countDrawingEntities(intake, null))) {
      const prepared = prepareDrawingData(intake, null)
      cachePreparedDrawing(intake, null, prepared)
      setBasePrepared({ intake, warning: prepared.largeDrawing?.message || '', error: '' })
      return undefined
    }

    // Clear the displayed intake while the next drawing prepares off-thread so
    // previous GPU buffers dispose before new buffers are allocated.
    setBasePrepared({ intake: null, warning: '', error: '' })
    const controller = new AbortController()
    prepareDrawingOffThread(intake, null, { signal: controller.signal }).then(
      (prepared) => {
        if (controller.signal.aborted) return
        setBasePrepared({ intake, warning: prepared?.largeDrawing?.message || '', error: '' })
      },
      (err) => {
        if (controller.signal.aborted || err?.code === 'PARSE_ABORTED') return
        setBasePrepared({
          intake: null,
          warning: '',
          error: err?.message || 'Could not prepare this drawing.',
        })
      },
    )
    return () => controller.abort()
  }, [needsPrepare, intake])

  useEffect(() => () => {
    if (versionAbortRef.current) {
      versionAbortRef.current.abort()
      versionAbortRef.current = null
    }
  }, [])

  const readyIntake = !needsPrepare
    ? intake
    : basePrepared.intake === intake
      ? intake
      : getCachedPreparedDrawing(intake, null)
        ? intake
        : null

  const activeWarning = overrideNotice.active
    ? overrideNotice.warning
    : (basePrepared.intake === intake ? basePrepared.warning : '')
  const activeError = overrideNotice.active
    ? overrideNotice.error
    : basePrepared.error

  const onWarningRef = useRef(onLargeDrawingWarning)
  onWarningRef.current = onLargeDrawingWarning
  useEffect(() => {
    onWarningRef.current?.(activeWarning || '')
  }, [activeWarning])
  useEffect(() => () => { onWarningRef.current?.('') }, [])

  useImperativeHandle(ref, () => ({
    subscribeCamera: (listener) => innerRef.current?.subscribeCamera(listener) ?? (() => {}),
    getDrawingScene: () => innerRef.current?.getDrawingScene() ?? { intake: null, drawingKey: null, ready: false, renderStats: null, engineObservationBinding: null },
    canSetFocusMarker: (bounds) => innerRef.current?.canSetFocusMarker(bounds) ?? false,
    setFocusMarker: (bounds) => innerRef.current?.setFocusMarker(bounds) ?? false,
    fit: () => innerRef.current?.fit(),
    frame: (bounds, share) => innerRef.current?.frame(bounds, share) ?? false,
    project: (wx, wy) => innerRef.current?.project(wx, wy) ?? null,
    unproject: (clientX, clientY) => innerRef.current?.unproject(clientX, clientY) ?? null,
    getViewMode: () => innerRef.current?.getViewMode?.() ?? '2d',
    setView: (pose) => innerRef.current?.setView(pose) ?? false,
    rollDrawing: (direction) => innerRef.current?.rollDrawing(direction) ?? false,
    getPose: () => innerRef.current?.getPose() ?? null,
    setRubberBand: (pts, closed) => innerRef.current?.setRubberBand(pts, closed) ?? false,
    setSnapMarker: (pt, size) => innerRef.current?.setSnapMarker(pt, size) ?? false,
    setHighlight: (ids, opts) => {
      if (awaitingVersionRef.current) {
        pendingHighlightRef.current = { ids, opts }
      }
      return innerRef.current?.setHighlight(ids, opts)
    },
    applyVersion: (newIntake, readOnlyDisplay = null) => {
      if (versionAbortRef.current) {
        versionAbortRef.current.abort()
        versionAbortRef.current = null
      }
      awaitingVersionRef.current = false
      pendingHighlightRef.current = null

      const { drawingFidelity: fidelityOn, panelSculpture: isSculpture } = modeRef.current
      if (!newIntake || !fidelityOn || isSculpture || newIntake.source === 'bridge') {
        setOverrideNotice(newIntake
          ? { active: true, warning: newIntake?.largeDrawing?.message || '', error: '' }
          : { active: false, warning: '', error: '' })
        innerRef.current?.applyVersion(newIntake, readOnlyDisplay)
        return
      }

      const cached = getCachedPreparedDrawing(newIntake, readOnlyDisplay)
      if (cached) {
        setOverrideNotice({ active: true, warning: cached.largeDrawing?.message || '', error: '' })
        innerRef.current?.applyVersion(newIntake, readOnlyDisplay)
        return
      }

      if (!isWorkerAvailable() || !shouldUseParseWorker(countDrawingEntities(newIntake, readOnlyDisplay))) {
        const prepared = prepareDrawingData(newIntake, readOnlyDisplay)
        cachePreparedDrawing(newIntake, readOnlyDisplay, prepared)
        setOverrideNotice({ active: true, warning: prepared.largeDrawing?.message || '', error: '' })
        innerRef.current?.applyVersion(newIntake, readOnlyDisplay)
        return
      }

      const controller = new AbortController()
      versionAbortRef.current = controller
      awaitingVersionRef.current = true
      prepareDrawingOffThread(newIntake, readOnlyDisplay, { signal: controller.signal }).then(
        (prepared) => {
          if (controller.signal.aborted) return
          if (versionAbortRef.current === controller) versionAbortRef.current = null
          awaitingVersionRef.current = false
          setOverrideNotice({ active: true, warning: prepared?.largeDrawing?.message || '', error: '' })
          innerRef.current?.applyVersion(newIntake, readOnlyDisplay)
          const pendingHighlight = pendingHighlightRef.current
          pendingHighlightRef.current = null
          if (pendingHighlight) {
            innerRef.current?.setHighlight(pendingHighlight.ids, pendingHighlight.opts)
          }
        },
        (err) => {
          if (controller.signal.aborted || err?.code === 'PARSE_ABORTED') return
          if (versionAbortRef.current === controller) versionAbortRef.current = null
          awaitingVersionRef.current = false
          pendingHighlightRef.current = null
          setOverrideNotice({
            active: true,
            warning: '',
            error: err?.message || 'Could not prepare this drawing.',
          })
        },
      )
    },
  }), [])

  return (
    <>
      <Viewer
        {...props}
        ref={innerRef}
        intake={readyIntake}
        panelSculpture={panelSculpture}
        drawingRenderer={drawingFidelity ? renderer : null}
      />
      {!onLargeDrawingWarning && activeWarning && (
        <div role="status" data-testid="large-drawing-warning" style={BANNER_STYLE}>
          {activeWarning}
        </div>
      )}
      {activeError && (
        <div role="alert" data-testid="drawing-prepare-error" style={BANNER_STYLE}>
          {activeError}
        </div>
      )}
    </>
  )
})
