import { useEffect, useMemo, useRef, useState } from 'react'
import { getDrawingSyncStatus } from '../api.js'
import {
  HEAD_STATUS,
  compareDrawingHeads,
  resolveProjectDrawingHeads,
  resolveStandaloneDrawingHeads,
  unsavedEditCount,
} from '../lib/drawingHeads.js'
import './drawingHeadsLine.css'

const DEFAULT_POLL_MS = 60_000
const VISIBILITY_THROTTLE_MS = 30_000

function isTerminalSyncError(error) {
  const status = Number(error?.status)
  return status === 401 || status === 403 || status === 404
}

export default function DrawingHeadsLine({
  mock = false,
  signedOut = false,
  knownGuest = false,
  localCadActive = false,
  projectMode = false,
  drawingState = null,
  previewing = null,
  checkoutServerHead = null,
  checkoutRefreshSeq = 0,
  workspace = null,
  canonicalVersionId = null,
  engineDirty = false,
  engineHistory = null,
  engineDocument = null,
  onReload = null,
  loadSyncStatus = getDrawingSyncStatus,
  pollIntervalMs = DEFAULT_POLL_MS,
}) {
  const [syncRecord, setSyncRecord] = useState(null)
  const [reloading, setReloading] = useState(false)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  // Track the engine undo depth at the last clean/saved snapshot so edits made
  // after a save count only the unsaved delta rather than the whole undo stack.
  const scopeKey = projectMode
    ? `project:${canonicalVersionId ?? ''}:${engineDocument?.documentId ?? ''}`
    : `standalone:${drawingState?.drawing_id ?? ''}:${engineDocument?.documentId ?? ''}`
  const cleanUndoRef = useRef({ scopeKey: '', depth: 0 })
  const undoDepth = Number.isSafeInteger(engineHistory?.undoDepth) ? engineHistory.undoDepth : null
  if (cleanUndoRef.current.scopeKey !== scopeKey) {
    cleanUndoRef.current = {
      scopeKey,
      depth: !engineDirty && undoDepth != null ? undoDepth : 0,
    }
  } else if (!engineDirty && undoDepth != null) {
    cleanUndoRef.current.depth = undoDepth
  }

  // Fence checkoutServerHead to the current drawing head epoch so a pre-undo
  // checkout read cannot look newer than a freshly undone drawingState.head.
  const headEpoch = projectMode
    ? `p:${canonicalVersionId ?? ''}`
    : `s:${drawingState?.drawing_id ?? ''}#${drawingState?.head ?? ''}#${drawingState?.version ?? ''}`
  const epochCheckoutRef = useRef({ headEpoch: '', seq: checkoutRefreshSeq })
  if (epochCheckoutRef.current.headEpoch !== headEpoch) {
    epochCheckoutRef.current = { headEpoch, seq: checkoutRefreshSeq }
  }
  const freshCheckoutHead = checkoutRefreshSeq > epochCheckoutRef.current.seq
    ? checkoutServerHead
    : null

  // Resolve the drawing-store id for sync-status reads (standalone id, or
  // project import provenance binding when one exists).
  const initialResolved = useMemo(() => (
    projectMode
      ? resolveProjectDrawingHeads({ workspace, selectedVersionId: canonicalVersionId, storeSyncStatus: null })
      : resolveStandaloneDrawingHeads({
        drawingState,
        previewing,
        engineCommittedVersion: engineDocument?.committedVersion ?? null,
        engineDocumentOrigin: engineDocument?.documentOrigin ?? null,
        remoteServerHead: freshCheckoutHead,
        syncStatus: null,
      })
  ), [
    projectMode,
    workspace,
    canonicalVersionId,
    drawingState,
    previewing,
    engineDocument?.committedVersion,
    engineDocument?.documentOrigin,
    freshCheckoutHead,
  ])

  const storeDrawingId = initialResolved.storeDrawingId
  const canPollSync = !mock && !signedOut && !knownGuest && !localCadActive
    && typeof storeDrawingId === 'string' && storeDrawingId.length > 0
    && typeof loadSyncStatus === 'function'

  useEffect(() => {
    if (!canPollSync) {
      setSyncRecord(null)
      return undefined
    }
    let alive = true
    let inFlight = false
    let stopped = false
    let lastFetchAt = 0
    let timer = null

    const fetchOnce = async () => {
      if (!alive || stopped || inFlight) return
      inFlight = true
      lastFetchAt = Date.now()
      try {
        const data = await loadSyncStatus(storeDrawingId)
        if (!alive) return
        if (data && typeof data === 'object') {
          setSyncRecord({ storeDrawingId, headEpoch, data })
        }
      } catch (error) {
        if (!alive) return
        if (isTerminalSyncError(error)) {
          stopped = true
          if (timer != null) {
            clearInterval(timer)
            timer = null
          }
          setSyncRecord(null)
        }
      } finally {
        inFlight = false
      }
    }

    void fetchOnce()

    const interval = Number.isFinite(pollIntervalMs) && pollIntervalMs >= 1000 ? pollIntervalMs : DEFAULT_POLL_MS
    timer = setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return
      void fetchOnce()
    }, interval)

    const onVisibilityChange = () => {
      if (typeof document === 'undefined' || document.hidden) return
      if (Date.now() - lastFetchAt < VISIBILITY_THROTTLE_MS) return
      void fetchOnce()
    }
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }

    return () => {
      alive = false
      if (timer != null) clearInterval(timer)
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange)
      }
    }
  }, [canPollSync, storeDrawingId, headEpoch, loadSyncStatus, pollIntervalMs])

  const activeSyncStatus = syncRecord
    && syncRecord.storeDrawingId === storeDrawingId
    && syncRecord.headEpoch === headEpoch
    ? syncRecord.data
    : null

  const resolved = useMemo(() => (
    projectMode
      ? resolveProjectDrawingHeads({
        workspace,
        selectedVersionId: canonicalVersionId,
        storeSyncStatus: activeSyncStatus,
      })
      : resolveStandaloneDrawingHeads({
        drawingState,
        previewing,
        engineCommittedVersion: engineDocument?.committedVersion ?? null,
        engineDocumentOrigin: engineDocument?.documentOrigin ?? null,
        remoteServerHead: freshCheckoutHead,
        syncStatus: activeSyncStatus,
      })
  ), [
    projectMode,
    workspace,
    canonicalVersionId,
    drawingState,
    previewing,
    engineDocument?.committedVersion,
    engineDocument?.documentOrigin,
    freshCheckoutHead,
    activeSyncStatus,
  ])

  const unsavedEdits = unsavedEditCount({
    dirty: engineDirty,
    undoDepth,
    cleanUndoDepth: cleanUndoRef.current.depth,
  })

  const comparison = useMemo(() => compareDrawingHeads({
    viewedVersion: resolved.viewedVersion,
    serverHead: resolved.serverHead,
    localDirty: engineDirty,
    unsavedEdits,
    hostBinding: resolved.hostBinding,
    hostName: resolved.hostName,
    hostHead: resolved.hostHead,
    hostSyncedBase: resolved.hostSyncedBase,
    hostSyncState: resolved.hostSyncState,
    hostAhead: resolved.hostAhead,
  }), [resolved, engineDirty, unsavedEdits])

  if (localCadActive || comparison.status === HEAD_STATUS.UNKNOWN) return null

  const handleReload = async () => {
    if (reloading || typeof onReload !== 'function') return
    setReloading(true)
    try {
      await onReload({
        projectMode,
        latestVersionId: resolved.latestVersionId,
        serverHead: comparison.serverHead,
      })
    } catch {
      // The version controller owns reload error reporting.
    } finally {
      if (mountedRef.current) setReloading(false)
    }
  }

  return (
    <span
      className={`drawing-heads-line drawing-heads-line--${comparison.status}`}
      role="status"
      aria-live="polite"
      data-testid="drawing-heads-line"
      data-head-status={comparison.status}
      title={comparison.detail || undefined}
    >
      <span className="drawing-heads-text">
        {comparison.label}
        {comparison.canReload && typeof onReload === 'function' ? ', ' : null}
      </span>
      {comparison.canReload && typeof onReload === 'function' && (
        <button
          type="button"
          className="chip-act drawing-heads-reload"
          data-testid="drawing-heads-reload"
          disabled={reloading}
          onClick={handleReload}
        >
          {reloading ? 'Reloading...' : comparison.actionLabel}
        </button>
      )}
    </span>
  )
}
