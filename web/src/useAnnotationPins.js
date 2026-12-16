import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  createDrawingComment,
  deleteDrawingComment,
  deleteDrawingCommentReply,
  listDrawingComments,
  reopenDrawingComment,
  replyToDrawingComment,
  resolveDrawingComment,
} from './annotationClient.js'
import { createRequestGuard } from './fetchBudget.js'
import {
  ANNOTATION_PIN_REASONS,
  DEFAULT_PIN_PAGE_LIMIT,
  PIN_FILTERS,
  adjustCountsForCreate,
  adjustCountsForDelete,
  adjustCountsForStatus,
  canRoleResolvePins,
  commentScopeKey,
  describePinAnchor,
  filterPins,
  mergePinsById,
  pinFrameBounds,
  removePinById,
  removeReplyById,
  resolveObjectAnchor,
  resolvePinPosition,
  upsertPinSorted,
  validateCommentBody,
} from './lib/annotationPins.js'
import { getProjectLifecycle } from './projects/api.js'

const EMPTY_COUNTS = Object.freeze({ open: 0, resolved: 0, all: 0 })

const DEFAULT_CLIENT = Object.freeze({
  listDrawingComments,
  createDrawingComment,
  replyToDrawingComment,
  resolveDrawingComment,
  reopenDrawingComment,
  deleteDrawingComment,
  deleteDrawingCommentReply,
})

async function defaultLoadProjectRole(projectId, { signal } = {}) {
  const snapshot = await getProjectLifecycle(projectId, { signal })
  return typeof snapshot?.viewer?.role === 'string' ? snapshot.viewer.role : null
}

/**
 * State controller for shared drawing comment pins (Full Studio COL-02), backed
 * by server/routers/drawing_comments.py. Anchors live in drawing world
 * coordinates or entity handles, with reply threads, resolve/reopen (owner or
 * editor), author-only delete, open/resolved/all filtering, pagination, and
 * camera framing.
 */
export function useAnnotationPins({
  scope = null,
  enabled = true,
  projectRole = undefined,
  canResolve: canResolveProp = undefined,
  objectIndex = null,
  viewerRef = null,
  onSelectHandle = null,
  onBeforeFrame = null,
  client = null,
  loadProjectRole = undefined,
} = {}) {
  const api = client || DEFAULT_CLIENT
  const roleLoader = loadProjectRole === undefined ? defaultLoadProjectRole : loadProjectRole
  const scopeKey = enabled ? commentScopeKey(scope) : null

  const [pins, setPins] = useState([])
  const [counts, setCounts] = useState(EMPTY_COUNTS)
  const [nextCursor, setNextCursor] = useState(null)
  const [filter, setFilterState] = useState('open')
  const [activePinId, setActivePinId] = useState(null)
  const [activePinSnapshot, setActivePinSnapshot] = useState(null)
  const [placingPoint, setPlacingPoint] = useState(false)
  const [draftAnchor, setDraftAnchor] = useState(null)
  const [panelOpen, setPanelOpen] = useState(false)
  const [loading, setLoading] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [loadError, setLoadError] = useState(null)
  const [loadErrorStatus, setLoadErrorStatus] = useState(null)
  const [actionError, setActionError] = useState(null)
  const [pendingAction, setPendingAction] = useState(null)
  const [announcement, setAnnouncement] = useState('')
  const [fetchedRole, setFetchedRole] = useState(null)

  const listGuardRef = useRef(null)
  if (!listGuardRef.current) listGuardRef.current = createRequestGuard()
  const roleGuardRef = useRef(null)
  if (!roleGuardRef.current) roleGuardRef.current = createRequestGuard()
  const scopeGenRef = useRef(0)

  const latestRef = useRef(null)
  latestRef.current = {
    scope,
    scopeKey,
    pins,
    counts,
    filter,
    nextCursor,
    activePinId,
    activePinSnapshot,
    draftAnchor,
    objectIndex,
    viewerRef,
    onSelectHandle,
    onBeforeFrame,
    api,
    pendingAction,
  }

  const announce = useCallback((text) => {
    setAnnouncement('')
    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => setAnnouncement(text))
    } else {
      setAnnouncement(text)
    }
  }, [])

  // Reset all drawing-scoped state whenever the project or drawing changes.
  useEffect(() => {
    scopeGenRef.current += 1
    listGuardRef.current.invalidate(scopeKey)
    roleGuardRef.current.invalidate(scopeKey)
    setPins([])
    setCounts(EMPTY_COUNTS)
    setNextCursor(null)
    setActivePinId(null)
    setActivePinSnapshot(null)
    setPlacingPoint(false)
    setDraftAnchor(null)
    setLoading(false)
    setLoadingMore(false)
    setLoaded(false)
    setLoadError(null)
    setLoadErrorStatus(null)
    setActionError(null)
    setPendingAction(null)
    setFetchedRole(null)
  }, [scopeKey])

  // Best-effort lookup of the viewer's project role so resolve/reopen controls
  // stay hidden for reviewer and read_only members. The server always enforces.
  useEffect(() => {
    if (!scopeKey || typeof canResolveProp === 'boolean' || projectRole !== undefined || !roleLoader) {
      return undefined
    }
    const projectId = latestRef.current.scope?.projectId
    if (!projectId) return undefined
    const req = roleGuardRef.current.begin(scopeKey)
    Promise.resolve(roleLoader(projectId, { signal: req.signal }))
      .then((role) => {
        if (!req.isCurrent()) return
        setFetchedRole(typeof role === 'string' && role.trim() ? role.trim() : null)
      })
      .catch(() => {
        // Role lookup is advisory only; never surface lifecycle errors as comment errors.
      })
    return () => {
      roleGuardRef.current.abort()
    }
  }, [scopeKey, canResolveProp, projectRole, roleLoader])

  const fetchList = useCallback(async (targetFilter, { cursor = null, append = false } = {}) => {
    const current = latestRef.current
    if (!current.scopeKey || !current.scope) return null
    const requestKey = `${current.scopeKey}:${targetFilter}:${append ? cursor || '' : 'first'}`
    const req = listGuardRef.current.begin(requestKey)
    if (append) {
      setLoadingMore(true)
    } else {
      setLoading(true)
      setLoadError(null)
      setLoadErrorStatus(null)
    }
    try {
      const result = await current.api.listDrawingComments(current.scope, {
        status: targetFilter,
        cursor: append ? cursor : null,
        limit: DEFAULT_PIN_PAGE_LIMIT,
        signal: req.signal,
      })
      if (!req.isCurrent()) return null
      setPins((prev) => (append ? mergePinsById(prev, result.pins) : result.pins))
      setCounts(result.counts)
      setNextCursor(result.nextCursor)
      setLoaded(true)
      setLoadError(null)
      setLoadErrorStatus(null)
      setActivePinSnapshot((prev) => {
        if (!prev) return null
        const fresh = result.pins.find((item) => item.id === prev.id)
        return fresh || prev
      })
      return result
    } catch (error) {
      if (!req.isCurrent() || error?.aborted) return null
      if (append) {
        setActionError(error?.message || 'Could not load more pins. Try again.')
      } else {
        setLoadError(error?.message || 'Could not load drawing pins. Try again.')
        setLoadErrorStatus(Number.isInteger(error?.status) ? error.status : null)
      }
      return null
    } finally {
      if (req.isCurrent()) {
        if (append) setLoadingMore(false)
        else setLoading(false)
      }
    }
  }, [])

  // Fetch pins whenever the active drawing scope or filter changes.
  useEffect(() => {
    if (!scopeKey) return undefined
    void fetchList(filter)
    return () => {
      listGuardRef.current.abort()
    }
  }, [scopeKey, filter, fetchList])

  const setFilter = useCallback((nextFilter) => {
    if (!PIN_FILTERS.includes(nextFilter)) return
    setActionError(null)
    setFilterState(nextFilter)
  }, [])

  const reload = useCallback(() => {
    if (!latestRef.current.scopeKey) return Promise.resolve(null)
    setActionError(null)
    return fetchList(latestRef.current.filter)
  }, [fetchList])

  const loadMore = useCallback(() => {
    const current = latestRef.current
    if (!current.scopeKey || !current.nextCursor || loadingMore || loading) {
      return Promise.resolve(null)
    }
    return fetchList(current.filter, { cursor: current.nextCursor, append: true })
  }, [fetchList, loading, loadingMore])

  const filteredPins = useMemo(() => filterPins(pins, filter), [pins, filter])

  const activePin = useMemo(() => {
    if (!activePinId) return null
    const inList = pins.find((pin) => pin.id === activePinId)
    if (inList) return inList
    if (activePinSnapshot?.id === activePinId) return activePinSnapshot
    return null
  }, [pins, activePinId, activePinSnapshot])

  const canResolve = useMemo(() => {
    if (typeof canResolveProp === 'boolean') return canResolveProp
    const derived = canRoleResolvePins(projectRole !== undefined ? projectRole : fetchedRole)
    return derived !== false
  }, [canResolveProp, projectRole, fetchedRole])

  const startPointPin = useCallback(() => {
    if (!latestRef.current.scopeKey) {
      setActionError(ANNOTATION_PIN_REASONS.noDrawing)
      return false
    }
    setActionError(null)
    setDraftAnchor(null)
    setPlacingPoint(true)
    setPanelOpen(true)
    announce('Pin placement active. Click on the drawing to place a pin, or press Escape to cancel.')
    return true
  }, [announce])

  const cancelPlacing = useCallback(() => {
    setPlacingPoint(false)
    setDraftAnchor(null)
    setActionError(null)
  }, [])

  const pickDrawingPoint = useCallback((point) => {
    if (!point || !Number.isFinite(point.x) || !Number.isFinite(point.y)) {
      setActionError(ANNOTATION_PIN_REASONS.invalidPoint)
      return false
    }
    setPlacingPoint(false)
    setActionError(null)
    setDraftAnchor({ kind: 'point', handle: null, x: point.x, y: point.y, label: null })
    setPanelOpen(true)
    announce(`Selected drawing point ${point.x.toFixed(2)}, ${point.y.toFixed(2)}. Enter a comment to post.`)
    return true
  }, [announce])

  const startObjectPin = useCallback((handle) => {
    if (!latestRef.current.scopeKey) {
      setActionError(ANNOTATION_PIN_REASONS.noDrawing)
      return false
    }
    if (!handle) {
      setActionError(ANNOTATION_PIN_REASONS.noSelectedObject)
      return false
    }
    const anchor = resolveObjectAnchor(latestRef.current.objectIndex, handle)
    if (!anchor) {
      setActionError(ANNOTATION_PIN_REASONS.objectUnindexed)
      return false
    }
    setPlacingPoint(false)
    setActionError(null)
    setDraftAnchor({
      kind: 'object',
      handle: anchor.handle,
      x: anchor.x,
      y: anchor.y,
      label: anchor.label,
    })
    setPanelOpen(true)
    announce(`Pinning comment to object handle ${anchor.handle}. Enter a comment to post.`)
    return true
  }, [announce])

  const createPinFromDraft = useCallback(async (body) => {
    const current = latestRef.current
    if (!current.scopeKey || !current.scope) {
      setActionError(ANNOTATION_PIN_REASONS.noDrawing)
      return { ok: false, reason: ANNOTATION_PIN_REASONS.noDrawing }
    }
    if (!current.draftAnchor) {
      setActionError(ANNOTATION_PIN_REASONS.invalidPoint)
      return { ok: false, reason: ANNOTATION_PIN_REASONS.invalidPoint }
    }
    const checked = validateCommentBody(body)
    if (!checked.ok) {
      setActionError(checked.reason)
      return checked
    }
    const gen = scopeGenRef.current
    setPendingAction('create')
    setActionError(null)
    try {
      const pin = await current.api.createDrawingComment(current.scope, {
        anchor: current.draftAnchor,
        body: checked.text,
      })
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      setPins((prev) => upsertPinSorted(prev, pin))
      setCounts((prev) => adjustCountsForCreate(prev))
      setDraftAnchor(null)
      setPlacingPoint(false)
      setActivePinId(pin.id)
      setActivePinSnapshot(pin)
      setFilterState((prev) => (prev === 'resolved' ? 'open' : prev))
      announce(`Created pin ${pin.number} at ${describePinAnchor(pin, latestRef.current.objectIndex)}.`)
      return { ok: true, pin }
    } catch (error) {
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      const message = error?.message || 'Could not create comment pin.'
      setActionError(message)
      return { ok: false, reason: message, error }
    } finally {
      if (scopeGenRef.current === gen) setPendingAction(null)
    }
  }, [announce])

  const replyToPin = useCallback(async (pinId, body) => {
    const current = latestRef.current
    if (!current.scopeKey || !current.scope) {
      setActionError(ANNOTATION_PIN_REASONS.noDrawing)
      return { ok: false, reason: ANNOTATION_PIN_REASONS.noDrawing }
    }
    const checked = validateCommentBody(body)
    if (!checked.ok) {
      setActionError(checked.reason)
      return checked
    }
    const gen = scopeGenRef.current
    setPendingAction(`reply:${pinId}`)
    setActionError(null)
    try {
      const { pin, reply } = await current.api.replyToDrawingComment(current.scope, pinId, {
        body: checked.text,
      })
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      setPins((prev) => upsertPinSorted(prev, pin))
      setActivePinSnapshot((prev) => (prev?.id === pin.id ? pin : prev))
      announce('Reply added to comment thread.')
      return { ok: true, pin, reply }
    } catch (error) {
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      const message = error?.message || 'Could not post reply.'
      setActionError(message)
      return { ok: false, reason: message, error }
    } finally {
      if (scopeGenRef.current === gen) setPendingAction(null)
    }
  }, [announce])

  const updatePinStatus = useCallback(async (pinId, nextStatus) => {
    const current = latestRef.current
    if (!current.scopeKey || !current.scope) {
      setActionError(ANNOTATION_PIN_REASONS.noDrawing)
      return { ok: false, reason: ANNOTATION_PIN_REASONS.noDrawing }
    }
    const existing = current.pins.find((item) => item.id === pinId)
      || (current.activePinSnapshot?.id === pinId ? current.activePinSnapshot : null)
    const prevStatus = existing?.status || (nextStatus === 'resolved' ? 'open' : 'resolved')
    const gen = scopeGenRef.current
    setPendingAction(`${nextStatus === 'resolved' ? 'resolve' : 'reopen'}:${pinId}`)
    setActionError(null)
    try {
      const pin = nextStatus === 'resolved'
        ? await current.api.resolveDrawingComment(current.scope, pinId)
        : await current.api.reopenDrawingComment(current.scope, pinId)
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      setPins((prev) => upsertPinSorted(prev, pin))
      setCounts((prev) => adjustCountsForStatus(prev, prevStatus, pin.status))
      setActivePinSnapshot((prev) => (prev?.id === pin.id || current.activePinId === pin.id ? pin : prev))
      announce(`${nextStatus === 'resolved' ? 'Resolved' : 'Reopened'} pin ${pin.number}.`)
      return { ok: true, pin }
    } catch (error) {
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      const message = error?.message || 'Could not update pin status.'
      setActionError(message)
      return { ok: false, reason: message, error }
    } finally {
      if (scopeGenRef.current === gen) setPendingAction(null)
    }
  }, [announce])

  const resolvePin = useCallback((pinId) => updatePinStatus(pinId, 'resolved'), [updatePinStatus])
  const reopenPin = useCallback((pinId) => updatePinStatus(pinId, 'open'), [updatePinStatus])

  const deletePin = useCallback(async (pinId) => {
    const current = latestRef.current
    if (!current.scopeKey || !current.scope) {
      setActionError(ANNOTATION_PIN_REASONS.noDrawing)
      return { ok: false, reason: ANNOTATION_PIN_REASONS.noDrawing }
    }
    const existing = current.pins.find((item) => item.id === pinId)
      || (current.activePinSnapshot?.id === pinId ? current.activePinSnapshot : null)
    const deletedStatus = existing?.status || 'open'
    const deletedNumber = existing?.number
    const gen = scopeGenRef.current
    setPendingAction(`delete:${pinId}`)
    setActionError(null)
    try {
      const result = await current.api.deleteDrawingComment(current.scope, pinId)
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      setPins((prev) => removePinById(prev, pinId))
      setCounts((prev) => adjustCountsForDelete(prev, deletedStatus))
      if (latestRef.current.activePinId === pinId) {
        setActivePinId(null)
        setActivePinSnapshot(null)
      }
      announce(deletedNumber ? `Deleted pin ${deletedNumber}.` : 'Deleted comment pin.')
      return { ok: true, ...result }
    } catch (error) {
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      const message = error?.message || 'Could not delete comment pin.'
      setActionError(message)
      return { ok: false, reason: message, error }
    } finally {
      if (scopeGenRef.current === gen) setPendingAction(null)
    }
  }, [announce])

  const deleteReply = useCallback(async (pinId, replyId) => {
    const current = latestRef.current
    if (!current.scopeKey || !current.scope) {
      setActionError(ANNOTATION_PIN_REASONS.noDrawing)
      return { ok: false, reason: ANNOTATION_PIN_REASONS.noDrawing }
    }
    const gen = scopeGenRef.current
    setPendingAction(`delete-reply:${replyId}`)
    setActionError(null)
    try {
      const result = await current.api.deleteDrawingCommentReply(current.scope, pinId, replyId)
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      setPins((prev) => removeReplyById(prev, pinId, replyId))
      setActivePinSnapshot((prev) => {
        if (!prev || prev.id !== pinId) return prev
        return {
          ...prev,
          replies: (prev.replies || []).filter((reply) => reply.id !== replyId),
        }
      })
      announce('Deleted reply.')
      return { ok: true, ...result }
    } catch (error) {
      if (scopeGenRef.current !== gen) return { ok: false, aborted: true }
      const message = error?.message || 'Could not delete reply.'
      setActionError(message)
      return { ok: false, reason: message, error }
    } finally {
      if (scopeGenRef.current === gen) setPendingAction(null)
    }
  }, [announce])

  const focusAndFramePin = useCallback((pinId) => {
    const {
      pins: current,
      activePinSnapshot: snapshot,
      objectIndex: index,
      viewerRef: vRef,
      onSelectHandle: selectHandle,
      onBeforeFrame: beforeFrame,
    } = latestRef.current
    const pin = current.find((item) => item.id === pinId)
      || (snapshot?.id === pinId ? snapshot : null)
    if (!pin) return false
    setActivePinId(pin.id)
    setActivePinSnapshot(pin)
    setPanelOpen(true)
    setActionError(null)

    if (pin.anchor.kind === 'object' && pin.anchor.handle) {
      selectHandle?.(pin.anchor.handle)
    }

    const viewer = vRef?.current
    const resolved = resolvePinPosition(pin, index)
    if (viewer && resolved) {
      beforeFrame?.()
      const pose = typeof viewer.getPose === 'function' ? viewer.getPose() : null
      const bounds = pinFrameBounds(pin, index, pose)
      let framed = false
      if (bounds && typeof viewer.frame === 'function') {
        framed = viewer.frame(bounds, 0.35) === true
      }
      if (!framed && typeof viewer.setView === 'function') {
        viewer.setView({ center: { x: resolved.x, y: resolved.y } })
      }
      if (typeof viewer.setFocusMarker === 'function') {
        viewer.setFocusMarker(resolved.bounds || null)
      }
    }

    announce(`Framed pin ${pin.number} at ${describePinAnchor(pin, index)}.`)
    return true
  }, [announce])

  return {
    scopeKey,
    hasScope: Boolean(scopeKey),
    pins,
    filteredPins,
    counts,
    nextCursor,
    filter,
    setFilter,
    activePinId,
    setActivePinId,
    activePin,
    placingPoint,
    draftAnchor,
    panelOpen,
    setPanelOpen,
    loading,
    loadingMore,
    loaded,
    loadError,
    loadErrorStatus,
    actionError,
    pendingAction,
    busy: pendingAction !== null,
    canResolve,
    announcement,
    reload,
    loadMore,
    startPointPin,
    cancelPlacing,
    pickDrawingPoint,
    startObjectPin,
    createPinFromDraft,
    replyToPin,
    resolvePin,
    reopenPin,
    deletePin,
    deleteReply,
    focusAndFramePin,
  }
}
