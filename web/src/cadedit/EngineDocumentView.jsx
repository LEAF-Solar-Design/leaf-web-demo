/**
 * W4f slice A0: the engine document on the canvas.
 *
 * While the browser engine holds an imported DXF, the console's viewer keeps
 * drawing the console's own drawing, so the prompts had nothing on screen to
 * point at. This consumer (mounted inside the ONE EngineSessionProvider, like
 * every cadedit surface) maps the session's entities into the viewer's intake
 * shape (engineIntake.js) and hands it to the viewer's own `applyVersion`,
 * the same seam a backend version push uses; when the document closes or the
 * worker dies it hands back `null`, and the console drawing returns. It
 * renders nothing, owns no session, constructs no boundary.
 *
 * Bounded: the mapper caps points and reports truncation; the viewer is
 * touched only when the entity list or the document actually changed.
 */
import { useEffect, useRef, useState } from 'react'

import { engineIntake, hexHandle, isFullStudioDwgFidelityEnabled } from './engineIntake.js'
import { engineFidelitySupplement, fidelitySourceKey } from './engineFidelitySupplement.js'
import { SESSION_ERROR } from './engineSession.js'
import { useEngineSessionContext } from './EngineSessionProvider.jsx'
import {
  buildEngineIntakeOffThread,
  getCachedEngineIntake,
  isWorkerAvailable,
} from '../workers/drawingParseClient.js'
import {
  countEngineEntities,
  shouldUseParseWorker,
} from '../workers/drawingPrepareCodec.js'
import { registerIntakeSnapEntities } from '../lib/drawingUnits.js'

export default function EngineDocumentView({ viewerRef = null, consoleIntake = null, fidelitySource = null, onShown = null, onHidden = null, selectedHandle = null, onSelectedHandleChange = null, registerCanvasPick = null, registerCanvasMarquee = null }) {
  const { session, highlightedIds } = useEngineSessionContext()
  const showing = session.engineParsed && session.errorKind !== SESSION_ERROR.CRASHED
  const entities = showing ? session.entities : null
  const documentId = showing ? session.documentId : ''
  const lastRef = useRef(null)
  const intakeRef = useRef(null)
  const displayRef = useRef(null)
  const displayedViewerRef = useRef(null)
  const displayInputsRef = useRef([])
  const historyRef = useRef({ documentId: '', undoDepth: 0 })
  const pendingCreationRef = useRef(null)
  const parseAbortRef = useRef(null)
  const parseTokenRef = useRef(0)
  const [preparedRev, setPreparedRev] = useState(0)
  // Both mirrors share this ref so each other's writes cannot echo as changes.
  const lastSelectedHandleRef = useRef(undefined)
  const lastEngineSelectionRef = useRef(undefined)
  const wasShownRef = useRef(false)
  const canvasSessionRef = useRef({ session, entities })
  canvasSessionRef.current = { session, entities }
  const canvasShown = entities !== null
  useEffect(() => {
    if (!canvasShown || typeof registerCanvasPick !== 'function') return undefined
    registerCanvasPick((handle, { additive } = {}) => {
      const { session: current, entities: currentEntities } = canvasSessionRef.current
      if (additive) {
        const entity = currentEntities?.find((item) => hexHandle(item.id) === handle)
        if (entity) current.actions.selectToggle(entity.id)
        return true
      }
      if (handle === null && current.selectedIds.length > 1) {
        current.actions.selectClear()
        return true
      }
      return false
    })
    return () => registerCanvasPick(null)
  }, [canvasShown, registerCanvasPick])
  useEffect(() => {
    if (!canvasShown || typeof registerCanvasMarquee !== 'function') return undefined
    registerCanvasMarquee((handles, { additive } = {}) => {
      const { session: current, entities: currentEntities } = canvasSessionRef.current
      const byHandle = new Map((currentEntities || []).map((entity) => [hexHandle(entity.id), entity.id]))
      const ids = additive ? [...current.selectedIds] : []
      const seen = new Set(ids)
      for (const handle of handles) {
        const id = byHandle.get(handle)
        if (id !== undefined && !seen.has(id)) { seen.add(id); ids.push(id) }
      }
      if (additive && ids.length === current.selectedIds.length) return
      current.actions.selectReplace(ids)
    })
    return () => registerCanvasMarquee(null)
  }, [canvasShown, registerCanvasMarquee])
  /** one-way: console handle -> engine selection, on change */
  useEffect(() => {
    const previous = lastSelectedHandleRef.current
    if (previous === selectedHandle) return
    lastSelectedHandleRef.current = selectedHandle
    if (!entities || (previous === undefined && selectedHandle === null)) return
    if (selectedHandle === null) {
      session.actions.select(null)
      return
    }
    for (const entity of entities) {
      if (hexHandle(entity.id) === selectedHandle) {
        session.actions.select(entity.id)
        return
      }
    }
  }, [selectedHandle, entities, session.actions])
  useEffect(() => {
    const wasShown = wasShownRef.current
    wasShownRef.current = entities !== null
    if (entities === null) {
      if (wasShown && lastSelectedHandleRef.current != null && typeof onSelectedHandleChange === 'function') {
        lastSelectedHandleRef.current = null
        onSelectedHandleChange(null)
      }
      return
    }
    const selectedId = session.selectedId
    const previous = lastEngineSelectionRef.current
    lastEngineSelectionRef.current = selectedId
    if (typeof onSelectedHandleChange !== 'function' || selectedId === previous) return
    if (typeof selectedId === 'string' && selectedId !== '') {
      const hex = hexHandle(selectedId)
      if (hex === lastSelectedHandleRef.current) return
      lastSelectedHandleRef.current = hex
      onSelectedHandleChange(hex)
    } else if (selectedId === null || (selectedId === '' && typeof previous === 'string' && previous !== '')) {
      if (lastSelectedHandleRef.current === null) return
      lastSelectedHandleRef.current = null
      onSelectedHandleChange(null)
    }
  }, [session.selectedId, entities, onSelectedHandleChange])
  // The latest onShown, so the unmount cleanup (a closure from the first
  // render) tells the host the stamp is gone (kimi, #969).
  const onShownRef = useRef(onShown)
  onShownRef.current = onShown
  const onHiddenRef = useRef(onHidden)
  onHiddenRef.current = onHidden
  useEffect(() => {
    const viewer = viewerRef?.current
    if (!entities) {
      parseTokenRef.current += 1
      if (parseAbortRef.current) {
        parseAbortRef.current.abort()
        parseAbortRef.current = null
      }
      pendingCreationRef.current = null
      if (lastRef.current !== null) {
        lastRef.current = null
        intakeRef.current = null
        displayRef.current = null
        displayInputsRef.current = []
        historyRef.current = { documentId: '', undoDepth: 0 }
        viewer?.applyVersion?.(null)
        onShown?.(null)
        onHiddenRef.current?.()
      }
      return undefined
    }
    if (!viewer || typeof viewer.applyVersion !== 'function') return undefined
    const previous = historyRef.current
    const pending = pendingCreationRef.current
    if (pending && (pending.entities !== entities || pending.documentId !== documentId || pending.undoDepth !== session.undoDepth)) {
      pendingCreationRef.current = null
    }
    const pendingStatusChanged = pendingCreationRef.current && previous.status !== session.status
    const finishCommit = (computed, committedEntities = null) => {
      if (computed) {
        const layers = Object.keys(computed.sourceSummary?.countsByLayer || {})
        const headerUnits = {}
        if (Number.isInteger(session.insunits)) headerUnits.insunits = session.insunits
        if (session.measurement === 0 || session.measurement === 1) headerUnits.measurement = session.measurement
        intakeRef.current = {
          ...computed,
          ...headerUnits,
          layers,
        }
        registerIntakeSnapEntities(intakeRef.current, committedEntities || entities)
        if (committedEntities !== null) lastRef.current = committedEntities
      }
      if (!intakeRef.current) return
      let createdResult = null
      if (pendingCreationRef.current && / applied: entity /.test(session.status || '')) {
        const { addedIds } = pendingCreationRef.current
        const selectedId = String(session.selectedId)
        const addedId = addedIds.includes(selectedId) ? selectedId : addedIds[addedIds.length - 1]
        const added = entities.find((entity) => String(entity.id) === addedId)
        if (added) createdResult = { documentId, handle: hexHandle(added.id), kind: added.kind || added.type || 'entity' }
        pendingCreationRef.current = null
      }
      historyRef.current = {
        documentId,
        entityCount: session.entityCount,
        undoDepth: session.undoDepth,
        redoDepth: session.redoDepth,
        status: session.status,
        insunits: session.insunits,
        measurement: session.measurement,
      }
      onShownRef.current?.(intakeRef.current, { undoDepth: session.undoDepth, redoDepth: session.redoDepth, createdResult })
    }

    if (lastRef.current !== entities || previous.documentId !== documentId || previous.entityCount !== session.entityCount
      || previous.insunits !== session.insunits || previous.measurement !== session.measurement) {
      if (previous.documentId === documentId && session.undoDepth > previous.undoDepth
        && lastRef.current && !pendingCreationRef.current) {
        const ids = new Set()
        for (const entity of lastRef.current) ids.add(String(entity.id))
        const addedIds = []
        for (const entity of entities) {
          if (!ids.has(String(entity.id))) addedIds.push(String(entity.id))
        }
        if (addedIds.length) pendingCreationRef.current = { entities, documentId, undoDepth: session.undoDepth, addedIds }
      }
      const useWorker = isFullStudioDwgFidelityEnabled()
        && isWorkerAvailable()
        && shouldUseParseWorker(countEngineEntities(entities, session.entityCount))
      if (!useWorker) {
        parseTokenRef.current += 1
        if (parseAbortRef.current) {
          parseAbortRef.current.abort()
          parseAbortRef.current = null
        }
        finishCommit(engineIntake(entities, documentId, entities?.blocks, session.entityCount), entities)
        return undefined
      }

      const cached = getCachedEngineIntake(entities, documentId, session.entityCount)
      if (cached) {
        parseTokenRef.current += 1
        if (parseAbortRef.current) {
          parseAbortRef.current.abort()
          parseAbortRef.current = null
        }
        finishCommit(cached, entities)
        return undefined
      }

      if (parseAbortRef.current) parseAbortRef.current.abort()
      const token = ++parseTokenRef.current
      const controller = new AbortController()
      parseAbortRef.current = controller
      buildEngineIntakeOffThread(entities, documentId, entities?.blocks, session.entityCount, { signal: controller.signal }).then(
        (computed) => {
          if (controller.signal.aborted || parseTokenRef.current !== token) return
          if (parseAbortRef.current === controller) parseAbortRef.current = null
          finishCommit(computed, entities)
          setPreparedRev((n) => n + 1)
        },
        (err) => {
          if (controller.signal.aborted || parseTokenRef.current !== token || err?.code === 'PARSE_ABORTED') return
          if (parseAbortRef.current === controller) parseAbortRef.current = null
          finishCommit(engineIntake(entities, documentId, entities?.blocks, session.entityCount), entities)
          setPreparedRev((n) => n + 1)
        },
      )
      return () => {
        if (parseTokenRef.current === token) parseTokenRef.current += 1
        if (parseAbortRef.current === controller) parseAbortRef.current = null
        controller.abort()
      }
    } else if (previous.undoDepth === session.undoDepth && previous.redoDepth === session.redoDepth && !pendingStatusChanged) {
      return undefined
    }
    finishCommit(null)
    return undefined
  }, [viewerRef, entities, documentId, onShown, highlightedIds, session.entityCount, session.undoDepth, session.redoDepth, session.selectedId, session.status, session.insunits, session.measurement])
  // Only the viewer receives the supplement. onShown and editing consumers
  // retain the original engine intake, including its selection geometry.
  useEffect(() => {
    if (!entities || !intakeRef.current) return
    const inputs = [intakeRef.current, viewerRef?.current, fidelitySource?.intake, fidelitySourceKey(fidelitySource?.identity),
      session.documentOrigin, session.documentLoadIdentity, session.documentSourceIdentity, session.committedVersion,
      session.committedEntities, session.engineParsed, session.busy, session.errorKind, session.dirty]
    if (inputs.every((value, index) => Object.is(value, displayInputsRef.current[index]))) return
    displayInputsRef.current = inputs
    const supplement = engineFidelitySupplement(session, fidelitySource, intakeRef.current)
    if (intakeRef.current !== displayRef.current?.intake || supplement !== displayRef.current?.supplement
      || inputs[1] !== displayedViewerRef.current) {
      displayRef.current = { intake: intakeRef.current, supplement }
      displayedViewerRef.current = inputs[1]
      viewerRef?.current?.applyVersion?.(intakeRef.current, supplement)
      viewerRef?.current?.setHighlight?.(Array.from(highlightedIds || []))
    }
  }, [viewerRef, entities, documentId, onShown, session.entityCount, highlightedIds, fidelitySource, preparedRev,
    session.documentOrigin, session.documentLoadIdentity, session.documentSourceIdentity, session.committedVersion,
    session.committedEntities, session.engineParsed, session.busy, session.errorKind, session.dirty])
  useEffect(() => {
    if (entities) viewerRef?.current?.setHighlight?.(Array.from(highlightedIds || []))
  }, [viewerRef, entities, highlightedIds])
  // Viewer clears its override when the console intake seats. Run after all
  // passive effects so a retained engine document remains the visible drawing.
  const consoleIntakeRef = useRef(consoleIntake)
  useEffect(() => {
    if (consoleIntakeRef.current === consoleIntake) return undefined
    consoleIntakeRef.current = consoleIntake
    let cancelled = false
    Promise.resolve().then(() => {
      if (!cancelled && displayRef.current) viewerRef?.current?.applyVersion?.(displayRef.current.intake, displayRef.current.supplement)
    })
    return () => { cancelled = true }
  }, [consoleIntake, viewerRef])
  // Unmount (the surface leaves): the console drawing comes back.
  useEffect(() => () => {
    parseTokenRef.current += 1
    if (parseAbortRef.current) {
      parseAbortRef.current.abort()
      parseAbortRef.current = null
    }
    if (lastRef.current === null) return
    lastRef.current = null
    const viewer = viewerRef?.current
    if (viewer && typeof viewer.applyVersion === 'function') viewer.applyVersion(null)
    onShownRef.current?.(null)
    onHiddenRef.current?.()
  }, [viewerRef])
  return null
}
