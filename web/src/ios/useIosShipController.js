import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { humanizeError } from '../errorHumanize.js'
import {
  emptyIosShipReadiness, fetchIosShipReadiness, getIosShipExecution,
  getIosShipReceipt, iosShipLaunchAffordance, makeIosShipLaunchKey,
  requestIosShipLaunch, fetchIosShipSources, requestIosShipApproval, iosSourceApprovalState,
  IOS_SOURCE_FIELDS, iosImportState, requestIosImportRetry,
} from '../site/iosShipReadiness.js'

const terminal = (execution) => ['succeeded', 'failed'].includes(execution?.status)
const message = (cause) => {
  const text = String(cause?.envelope?.message || cause?.message || '')
  return humanizeError(/\b\w+_\w+\b|\b\d{3}\b|field invalid|\n\s*at\b/.test(text) ? null : text)
}
const FOLLOW_LIMIT = 30 * 60 * 1000
const SOURCE_DEFAULTS = Object.freeze({ sources: [], approvals: [], imports: [], sync: null, canApprove: false, sourcesError: null })
const UNKNOWN_APPROVAL = "The last approval's outcome is unknown. Refresh the sources to confirm it before approving again."

// Catalog reads belong to the project; approvals use the explicitly chosen revision label.
function useShipSources({ projectId, tenantKey, enabled, sessionActive }) {
  const pendingApproval = useMemo(() => new Map(), [projectId, tenantKey])
  const pendingRetries = useMemo(() => new Map(), [projectId, tenantKey])
  const currentRetries = useRef(pendingRetries)
  currentRetries.current = pendingRetries
  const scope = useMemo(() => ({}), [projectId, tenantKey, enabled, sessionActive])
  const current = useRef(scope)
  current.current = scope
  const mounted = useRef(false)
  const sourcesGeneration = useRef(0)
  const [state, setState] = useState(() => ({ scope, ...SOURCE_DEFAULTS }))
  const live = useCallback(() => mounted.current && current.current === scope, [scope])
  const update = useCallback((patch) => {
    if (live()) setState((old) => live() ? { ...(old.scope === scope ? old : SOURCE_DEFAULTS), scope, ...patch } : old)
  }, [live, scope])
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const refreshSources = useCallback(async () => {
    if (!live()) return null
    const generation = ++sourcesGeneration.current
    if (!enabled || !sessionActive || !projectId) {
      update(SOURCE_DEFAULTS)
      return null
    }
    try {
      const next = await fetchIosShipSources({ projectId })
      if (!live() || generation !== sourcesGeneration.current) return null
      for (const key of pendingApproval.keys()) {
        if (key.startsWith(`${projectId}\n`)) pendingApproval.delete(key)
      }
      update({ ...next, imports: next.imports || [], sourcesError: null })
      return next
    } catch (cause) {
      if (!live() || generation !== sourcesGeneration.current) return null
      update({ sourcesError: message(cause) })
      return null
    }
  }, [enabled, sessionActive, projectId, live, update])
  useEffect(() => { refreshSources() }, [refreshSources])
  const visible = state.scope === scope ? state : SOURCE_DEFAULTS
  const retryImport = useCallback(async (sourceRevision) => {
    if (!live() || !enabled || !sessionActive || !projectId) return undefined
    if (pendingRetries.has(sourceRevision)) return null
    const entry = visible.imports.find((item) => item.source_revision === sourceRevision)
    if (!entry || !iosImportState(entry).canRetry) return undefined
    pendingRetries.set(sourceRevision, true)
    update({ sourcesError: null })
    try {
      await requestIosImportRetry({ projectId, sourceRevision })
      if (live()) await refreshSources()
    } catch (cause) {
      update({ sourcesError: cause?.status === 409 ? 'This revision cannot be retried. Refresh imported sources.'
        : cause?.status === 404 ? 'This revision is unavailable. Refresh imported sources.'
          : 'Could not retry this import. Try again.' })
    } finally {
      pendingRetries.delete(sourceRevision)
      if (mounted.current && currentRetries.current === pendingRetries) setState((old) => ({ ...old }))
    }
  }, [live, enabled, sessionActive, projectId, pendingRetries, visible.imports, update, refreshSources])
  return { ...visible, refreshSources, update, pendingApproval, retryImport, retryingImports: [...pendingRetries.keys()] }
}

export function shipSetupState(readiness) {
  const reason = readiness?.reason
  if (['no_approved_project_revision', 'revision_mismatch'].includes(reason)) return 'no-approved-revision'
  if (['executor_busy', 'mini_busy'].includes(reason)) return 'executor-busy'
  if (['provider_unavailable', 'dispatch_unavailable', 'app_color_unavailable'].includes(reason)) return 'executor-unavailable'
  if (readiness?.setupAction === 'mini-busy' || readiness?.setup_action === 'mini-busy') return 'executor-busy'
  if (readiness?.setupAction === 'mini-unavailable' || readiness?.setup_action === 'mini-unavailable') return 'executor-unavailable'
  const grant = readiness?.grantStatus ?? readiness?.grant_status
  if ((grant && grant !== 'healthy') || /grant/i.test(readiness?.setupAction || readiness?.setup_action || '')) return 'grant-not-ready'
  return 'none'
}

const decorate = (readiness) => Object.freeze({ ...readiness, setupState: shipSetupState(readiness) })
function storage(key, action, value) {
  if (!key) return null
  try {
    if (action === 'read') return JSON.parse(sessionStorage.getItem(key))
    if (action === 'write') sessionStorage.setItem(key, JSON.stringify(value))
    if (action === 'remove') sessionStorage.removeItem(key)
  } catch { /* Storage can be unavailable in private mode. */ }
  return null
}

export function useIosShipController({ projectId, revision: legacyRevision, sessionActive, enabled = true, tenantKey }) {
  const catalog = useShipSources({ projectId, tenantKey, enabled, sessionActive })
  const { refreshSources, update: updateSources, pendingApproval } = catalog
  const selectionScope = useMemo(() => ({}), [tenantKey, projectId, sessionActive])
  const [selection, setSelection] = useState(null)
  useEffect(() => { setSelection(null) }, [selectionScope])
  const selected = selection?.scope === selectionScope ? selection.source : null
  const selectedSource = selected && catalog.sources.find((source) => IOS_SOURCE_FIELDS.every((field) => source[field] === selected[field]))
  const revision = selected ? selected.source_revision : legacyRevision
  const sourceConsumed = selectedSource && iosSourceApprovalState(selectedSource, catalog.approvals, revision) === 'consumed'
  const projectOwner = JSON.stringify([tenantKey, projectId])
  const owner = JSON.stringify([tenantKey, projectId, revision, selected && IOS_SOURCE_FIELDS.map((field) => selected[field])])
  const ownership = useMemo(() => ({}), [owner])
  const currentOwnership = useRef(ownership)
  currentOwnership.current = ownership
  const scope = useMemo(() => ({}), [owner, revision, sessionActive, enabled])
  const current = useRef(scope)
  current.current = scope
  const mounted = useRef(false)
  const flight = useRef(null)
  const approveFlight = useRef(null)
  const unknownLaunches = useRef(new Map())
  const receiptReads = useRef(new Map())
  const following = useRef(null)
  const executionGeneration = useRef(0)
  const readGeneration = useRef(0)
  const [follow, setFollow] = useState(0)
  const [state, setState] = useState(() => ({ owner, ...SOURCE_DEFAULTS, approving: false, readiness: decorate(emptyIosShipReadiness()), execution: null, receipt: null, error: null, loading: false, launching: false }))
  const visible = state.owner === owner ? state : { ...SOURCE_DEFAULTS, approving: false, readiness: decorate(emptyIosShipReadiness()), execution: null, receipt: null, error: null, loading: false, launching: false }
  const pointerKey = tenantKey && projectId ? `leaf.ios-ship.pointer:${tenantKey}:${projectId}` : null
  const live = useCallback(() => mounted.current && current.current === scope, [scope])
  const update = useCallback((patch) => {
    if (live()) {
      for (const field of ['error', 'sourcesError']) {
        if (patch[field] != null) patch = { ...patch, [field]: message({ message: patch[field] }) }
      }
      if (Object.hasOwn(patch, 'sourcesError')) updateSources({ sourcesError: patch.sourcesError })
      setState((old) => live() ? ({ ...(old.owner === owner ? old : { ...SOURCE_DEFAULTS, approving: false, execution: null, receipt: null }), owner, ...patch }) : old)
    }
  }, [live, owner, updateSources])

  const recoveryPointer = storage(pointerKey, 'read')
  const selectionLocked = visible.launching || visible.approving || Boolean(visible.execution && !terminal(visible.execution))
    || unknownLaunches.current.has(projectOwner) || pendingApproval.size > 0
    || Boolean(recoveryPointer?.execution_id && (recoveryPointer.revision === revision || /^[0-9a-f]{40}$/.test(recoveryPointer.revision)))
  const selectSource = useCallback((sourceRevision) => {
    if (!live() || !enabled || !sessionActive || !projectId || selectionLocked
      || flight.current || approveFlight.current) return false
    const source = catalog.sources.find((item) => item.source_revision === sourceRevision)
    if (!source) return false
    current.current = null // Fence callbacks immediately, including before React commits the selection.
    setSelection({ scope: selectionScope, source })
    return true
  }, [live, enabled, sessionActive, projectId, selectionLocked, catalog.sources, selectionScope])

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const refresh = useCallback(async () => {
    if (!live()) return
    const generation = ++readGeneration.current
    if (!following.current) setFollow((n) => n + 1)
    if (!enabled || !sessionActive || !projectId || !revision) {
      update({ readiness: decorate(emptyIosShipReadiness('no_approved_project_revision', null, projectId)), loading: false, launching: false, error: null })
      return
    }
    update({ loading: true, error: null })
    try {
      const next = await fetchIosShipReadiness({ projectId, revision })
      if (generation !== readGeneration.current) return
      update({ readiness: decorate(next), loading: false, error: null })
      return next
    } catch (cause) {
      if (generation !== readGeneration.current) return
      update({ readiness: decorate(emptyIosShipReadiness('unreachable', null, projectId)), loading: false, error: message(cause) })
    }
  }, [enabled, sessionActive, projectId, revision, live, update])

  const nextBuild = useCallback(async () => {
    if (!terminal(visible.execution)) return
    const generation = executionGeneration.current
    const next = await refresh()
    if (!live() || executionGeneration.current !== generation) return
    if (iosShipLaunchAffordance(next, { projectId, revision, sessionActive })) {
      executionGeneration.current += 1
      storage(pointerKey, 'remove')
      update({ execution: null, receipt: null, followStopped: false })
    }
  }, [visible.execution, refresh, live, projectId, revision, sessionActive, pointerKey, update])

  useEffect(() => {
    update({ readiness: decorate(emptyIosShipReadiness('loading', null, projectId)), loading: false, launching: false, error: null })
    refresh()
  }, [refresh, update, projectId])

  useEffect(() => {
    if (!enabled || !sessionActive || !projectId) return undefined
    let cancelled = false
    const generation = executionGeneration.current
    const pointer = storage(pointerKey, 'read')
    if (typeof pointer?.execution_id !== 'string' || !pointer.execution_id
      || (pointer.revision !== revision && (selected || !/^[0-9a-f]{40}$/.test(pointer.revision)))) return undefined
    getIosShipExecution({ projectId, executionId: pointer.execution_id }).then((response) => {
      if (!cancelled && live() && executionGeneration.current === generation) update({ execution: response.execution })
    }).catch((cause) => {
      if (cancelled || !live() || executionGeneration.current !== generation) return
      if (cause?.status === 404) { storage(pointerKey, 'remove'); update({}) }
      else update({ error: message(cause) })
    })
    return () => { cancelled = true }
  }, [enabled, sessionActive, projectId, revision, pointerKey, live, update, selected])

  const executionId = visible.execution?.execution_id
  useEffect(() => {
    if (!enabled || !sessionActive || !executionId) return undefined
    let cancelled = false
    let timer
    let deadlineTimer
    let failures = 0
    const generation = executionGeneration.current
    const valid = () => !cancelled && live() && executionGeneration.current === generation
    const token = {}
    following.current = token
    update({ followStopped: false })
    const stop = () => {
      clearTimeout(timer)
      clearTimeout(deadlineTimer)
      if (following.current === token) following.current = null
    }
    const settle = async (execution) => {
      if (!terminal(execution)) return false
      clearTimeout(timer)
      clearTimeout(deadlineTimer)
      if (execution.receipt_id && visible.receipt?.receipt_id !== execution.receipt_id) {
        const receiptKey = JSON.stringify([owner, execution.receipt_id])
        let read = receiptReads.current.get(receiptKey)
        if (!read) {
          read = getIosShipReceipt({ projectId, receiptId: execution.receipt_id }).catch((cause) => {
            if (receiptReads.current.get(receiptKey) === read) receiptReads.current.delete(receiptKey)
            throw cause
          })
          receiptReads.current.set(receiptKey, read)
        }
        const response = await read
        if (!mounted.current || currentOwnership.current !== ownership || executionGeneration.current !== generation) return true
        setState((old) => mounted.current && currentOwnership.current === ownership
          && executionGeneration.current === generation && old.owner === owner ? { ...old, receipt: response.receipt } : old)
      }
      if (valid()) {
        storage(pointerKey, 'remove')
        stop()
      }
      return true
    }
    const poll = async () => {
      let settledExecution
      try {
        const response = await getIosShipExecution({ projectId, executionId })
        if (!valid()) return
        settledExecution = response.execution
        update({ execution: response.execution, error: null })
        if (!await settle(response.execution) && valid()) timer = setTimeout(poll, 2000)
        failures = 0
      } catch (cause) {
        if (!valid()) return
        update({ error: message(cause) })
        if (!terminal(settledExecution) && (cause?.status == null || cause.status >= 500 || cause.status === 429) && failures < 3) {
          timer = setTimeout(poll, 2000 * 2 ** failures++)
        } else {
          update({ followStopped: true })
          stop()
        }
      }
    }
    if (terminal(visible.execution)) {
      settle(visible.execution).catch((cause) => { if (valid()) update({ error: message(cause), followStopped: true }); stop() })
    } else {
      deadlineTimer = setTimeout(() => {
        if (valid()) update({ error: 'Status updates paused. Resume to check the build.', followStopped: true })
        cancelled = true
        stop()
      }, FOLLOW_LIMIT)
      timer = setTimeout(poll, 2000)
    }
    return () => { cancelled = true; stop() }
    // Status updates belong to this follower, not a new 30-minute window.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, sessionActive, projectId, pointerKey, executionId, live, update, follow])

  const launch = useCallback(async () => {
    if (flight.current !== null) return null
    const unknown = unknownLaunches.current.get(projectOwner)
    if (unknown && (unknown.owner !== owner || Object.keys(unknown.approvedLaunch).some((field) => unknown.approvedLaunch[field] !== visible.readiness?.approvedLaunch?.[field]))) return undefined
    if (visible.execution && !terminal(visible.execution)) return undefined
    if (!live() || !enabled || sourceConsumed || (selected && (!selectedSource || !IOS_SOURCE_FIELDS.every((field) => visible.readiness?.approvedLaunch?.[field] === selectedSource[field])))
      || !iosShipLaunchAffordance(visible.readiness, { projectId, revision, sessionActive })) return undefined
    flight.current = scope
    executionGeneration.current += 1
    update({ launching: true, error: null })
    try {
      const response = await requestIosShipLaunch({ projectId, approvedLaunch: visible.readiness.approvedLaunch,
        idempotencyKey: makeIosShipLaunchKey(projectId, visible.readiness.approvedLaunch) })
      unknownLaunches.current.delete(projectOwner)
      if (!live()) return undefined
      storage(pointerKey, 'write', { execution_id: response.execution.execution_id, revision, at: new Date().toISOString() })
      update({ execution: response.execution, receipt: null, launching: false })
      setFollow((n) => n + 1)
      return response
    } catch (cause) {
      if (cause?.status == null || cause.status >= 500) unknownLaunches.current.set(projectOwner, { owner, approvedLaunch: visible.readiness.approvedLaunch })
      update({ error: message(cause), launching: false })
      return undefined
    } finally {
      if (flight.current === scope) flight.current = null
    }
  }, [live, enabled, scope, visible.execution, visible.readiness, projectId, revision, sessionActive, update, pointerKey, selected, selectedSource, sourceConsumed, owner, projectOwner])

  const approve = useCallback(async (sourceRevision) => {
    if (approveFlight.current !== null) return null
    if (!live() || !enabled || !sessionActive || catalog.canApprove !== true || !revision) return undefined
    if (flight.current || unknownLaunches.current.has(projectOwner) || (visible.execution && !terminal(visible.execution))) return undefined
    const source = catalog.sources.find((item) => item.source_revision === sourceRevision)
    if (selected && (!selectedSource || source !== selectedSource)) return undefined
    if (!source || iosSourceApprovalState(source, catalog.approvals, revision) !== 'unapproved') return undefined
    const tuple = `${projectId}\n${revision}\n${sourceRevision}`
    if (pendingApproval.has(tuple)) {
      update({ sourcesError: UNKNOWN_APPROVAL })
      return undefined
    }
    approveFlight.current = scope
    update({ approving: true, sourcesError: null })
    try {
      const approval = await requestIosShipApproval({ projectId, revision, source })
      pendingApproval.set(tuple, true)
      if (!live()) return undefined
      await refreshSources()
      if (!live()) return undefined
      await refresh()
      update({ approving: false })
      return { approval, readBack: false }
    } catch (cause) {
      const unknown = cause?.status == null || cause.status >= 500
      if (unknown) pendingApproval.set(tuple, true)
      if (!live()) return undefined
      if (!unknown) {
        update({ sourcesError: message(cause), approving: false })
        await refreshSources()
        update({ sourcesError: message(cause), approving: false })
        return undefined
      }
      update({ sourcesError: message(cause) })
      const fresh = await refreshSources()
      if (!live()) return undefined
      if (fresh && iosSourceApprovalState(source, fresh.approvals, revision) !== 'unapproved') {
        await refresh()
        update({ approving: false })
        return { approval: null, readBack: true }
      }
      update({ sourcesError: message(cause), approving: false })
      return undefined
    } finally {
      if (approveFlight.current === scope) approveFlight.current = null
    }
  }, [live, enabled, sessionActive, catalog.canApprove, catalog.sources, catalog.approvals, revision, scope, update, projectId, refreshSources, refresh, pendingApproval, selected, selectedSource, projectOwner, visible.execution])

  const readiness = selected && (!selectedSource || sourceConsumed || (visible.readiness?.approvedLaunch
    && !IOS_SOURCE_FIELDS.every((field) => visible.readiness.approvedLaunch[field] === selectedSource[field])))
    ? decorate(emptyIosShipReadiness('revision_mismatch', null, projectId))
    : visible.readiness || decorate(emptyIosShipReadiness())
  const phase = !enabled || !sessionActive ? 'idle'
    : visible.launching ? 'launching'
      : visible.execution ? terminal(visible.execution) ? visible.execution.status : 'running'
        : visible.loading ? 'loading'
          : iosShipLaunchAffordance(readiness, { projectId, revision, sessionActive }) ? 'ready'
            : /^(http_|unreachable$|readiness_unavailable$|provider_unavailable$)/.test(readiness.reason || '') ? 'unavailable'
              : readiness.setupState !== 'none' ? 'setup-required' : 'unavailable'
  return Object.freeze({ readiness, execution: visible.execution, receipt: visible.receipt, error: visible.error,
    revision, selectedSourceRevision: selected?.source_revision || null, selectedSourceAvailable: Boolean(selectedSource), selectSource, selectionLocked,
    busy: phase === 'launching', phase, launch, refresh, nextBuild, loading: visible.loading, followStopped: visible.followStopped === true,
    sources: catalog.sources, approvals: catalog.approvals, imports: catalog.imports, retryImport: catalog.retryImport,
    retryingImports: catalog.retryingImports, sync: catalog.sync, canApprove: catalog.canApprove,
    sourcesError: catalog.sourcesError, approving: visible.approving, approve, refreshSources })
}

export default useIosShipController
