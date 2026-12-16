// Standard AI-02: one Stop owner across the running assistant turn and every
// job, build, or test run that turn started.
//
// Both the composer Stop button and Esc (while a turn runs) route through one
// `stop(turnId)` entry point. Each cancel call (turn + every linked job) runs
// through the existing cancel endpoints with its own AbortController and 10 s
// deadline. Repeat presses are idempotent no-ops, busy state always clears in
// finally, and any refused job cancel surfaces the existing error toast naming
// the job.

import { useSyncExternalStore } from 'react'
import { cancelTurn as apiCancelTurn } from '../converse.js'
import {
  authHeaders,
  closeJob as apiCloseJob,
  config,
  getAuthorStage as apiGetAuthorStage,
  getJob as apiGetJob,
  withdrawAuthorStage as apiWithdrawAuthorStage,
} from '../api.js'
import { subscribeBeforeLogout } from '../auth.js'
import { readActiveScope, subscribeActiveScope } from '../auth/activeScope.js'
import { cancelRun as apiCancelLabRun } from '../lab/runs/runStream.js'
import { labValueStore } from '../lab/runs/valueStore.js'
import { notificationBus } from './notifications.js'

export const STOP_DEADLINE_MS = 10_000
const MAX_TRACKED_ENTRIES = 200
const JOB_KINDS = new Set(['job', 'build', 'lab_run'])
const TERMINAL_BUILD_STATUSES = new Set([
  'staged', 'published', 'failed', 'withdrawn', 'deleted', 'denied', 'superseded', 'rolled_back',
])
const TERMINAL_JOB_STATUSES = new Set([
  'complete', 'completed', 'finished', 'succeeded', 'failed', 'cancelled', 'canceled', 'closed', 'deleted', 'missing',
  ...TERMINAL_BUILD_STATUSES,
])
export const COMPILING_BUILD_TOAST_TEXT = 'Tool build is already compiling and will finish'

function trimSet(set, limit = MAX_TRACKED_ENTRIES) {
  while (set.size > limit) {
    const oldest = set.values().next().value
    set.delete(oldest)
  }
}

function trimMap(map, limit = MAX_TRACKED_ENTRIES) {
  while (map.size > limit) {
    const oldest = map.keys().next().value
    map.delete(oldest)
  }
}

function normalizeStatus(status) {
  return typeof status === 'string' ? status.trim().toLowerCase() : ''
}

export function isTerminalStatus(status) {
  return TERMINAL_JOB_STATUSES.has(normalizeStatus(status))
}

function isTerminalLabDetail(detail) {
  const normalized = normalizeStatus(detail)
  if (!normalized) return false
  if (isTerminalStatus(normalized)) return true
  return /(?:^|[\s_-])(?:already[\s_-]*(?:finished|ended|complete|completed|cancelled|canceled|closed)|terminal)(?:$|[\s_.-])/.test(normalized)
}

async function defaultReadLabRun({ runId, signal }) {
  const cached = labValueStore.getRun(runId)
  if (cached && isTerminalStatus(cached.state)) return cached
  if (typeof globalThis.fetch !== 'function') return cached || null
  const res = await globalThis.fetch(
    `${config.apiBase}/api/lab/runs/${encodeURIComponent(runId)}`,
    {
      method: 'GET',
      headers: { accept: 'application/json', 'X-Tenant-Id': config.tenant, ...authHeaders() },
      signal,
      credentials: 'same-origin',
      redirect: 'error',
    },
  )
  if (!res.ok) return cached || null
  const data = await res.json().catch(() => null)
  return data && typeof data === 'object' ? data : (cached || null)
}

function isTerminalBuildStatus(status) {
  return TERMINAL_BUILD_STATUSES.has(normalizeStatus(status))
}

function buildStatusFromStage(stage) {
  if (!stage || typeof stage !== 'object') return ''
  const pubState = normalizeStatus(stage.publication?.state)
  if (pubState === 'published') return 'published'
  const status = normalizeStatus(stage.status)
  if (status) return status
  const receiptState = normalizeStatus(stage.receipt?.state)
  if (receiptState) return receiptState
  if (stage.receipt?.staged_commit) return 'staged'
  return ''
}

function normalizeJob(entry) {
  if (typeof entry === 'string') {
    const id = entry.trim()
    if (!id) return null
    return { id, kind: 'job', key: `job:${id}`, label: id, status: null, progress: null, cancel: null }
  }
  if (!entry || typeof entry !== 'object') return null
  const id = typeof entry.id === 'string' ? entry.id.trim() : ''
  if (!id) return null
  const kind = JOB_KINDS.has(entry.kind) ? entry.kind : 'job'
  const rawLabel = entry.label ?? entry.tool ?? entry.title ?? ''
  const label = typeof rawLabel === 'string' && rawLabel.trim() ? rawLabel.trim() : id
  const status = typeof entry.status === 'string' ? entry.status : null
  const progress = typeof entry.progress === 'string' ? entry.progress : null
  const cancel = typeof entry.cancel === 'function' ? entry.cancel : null
  return { id, kind, key: `${kind}:${id}`, label, status, progress, cancel }
}

function jobDisplayName(job) {
  if (!job) return 'job'
  if (job.label && job.label !== job.id) {
    const shortId = job.id.length <= 24 ? job.id : job.id.slice(0, 8)
    return `${job.label} (${shortId})`
  }
  return job.label || job.id || 'job'
}

export function refusedJobToastText(job) {
  return `Could not stop ${jobDisplayName(job)}. Check Jobs to confirm its status.`
}

function runWithDeadline(fn, deadlineMs = STOP_DEADLINE_MS, { setTimer = setTimeout, clearTimer = clearTimeout } = {}) {
  const controller = new AbortController()
  return new Promise((resolve, reject) => {
    let settled = false
    const finish = (cb, value) => {
      if (settled) return
      settled = true
      clearTimer(timer)
      cb(value)
    }
    const timer = setTimer(() => {
      const timeoutError = new Error(`Cancel request timed out after ${Math.round(deadlineMs / 1000)}s`)
      timeoutError.name = 'TimeoutError'
      timeoutError.code = 'cancel_timeout'
      controller.abort(timeoutError)
      finish(reject, timeoutError)
    }, deadlineMs)
    try {
      Promise.resolve(fn(controller.signal)).then(
        (value) => finish(resolve, value),
        (error) => finish(reject, error),
      )
    } catch (error) {
      finish(reject, error)
    }
  })
}

async function defaultCancelTurn({ sessionId, turnId, signal }) {
  if (!sessionId) throw new Error('Missing session id for turn cancel')
  return apiCancelTurn(sessionId, turnId, { signal })
}

export function createStopOwner({
  cancelTurn = defaultCancelTurn,
  closeJob = apiCloseJob,
  readJob = apiGetJob,
  withdrawBuild = apiWithdrawAuthorStage,
  getBuildStage = apiGetAuthorStage,
  cancelLabRun = apiCancelLabRun,
  readLabRun = defaultReadLabRun,
  notify = (notice) => notificationBus.push(notice),
  deadlineMs = STOP_DEADLINE_MS,
  setTimer = setTimeout,
  clearTimer = clearTimeout,
} = {}) {
  const timers = { setTimer, clearTimer }
  const turnMeta = new Map()       // turnId -> { sessionId, cancelTurn, onStopped }
  const activeTurns = new Set()    // turnIds currently running in the UI
  const linkedByTurn = new Map()   // turnId -> Map<jobKey, normalizedJob>
  const inFlight = new Map()       // turnId -> Promise<StopOutcome>
  const busyTurns = new Set()      // turnIds with a stop() call in flight
  const cancelledTurns = new Set() // turnIds confirmed cancelled or already_ended
  const cancelledKeys = new Set()  // `${kind}:${id}` confirmed stopped for display
  const settledKeys = new Set()    // `${kind}:${id}` resolved (stopped, already_ended, or compiling)
  const reportedCompilingBuilds = new Set()
  const stoppedJobIds = new Set()
  const stoppedBuildIds = new Set()
  const stoppedRunIds = new Set()
  const listeners = new Set()
  let epoch = 0

  let snapshot = makeSnapshot()

  function makeSnapshot() {
    return Object.freeze({
      busyTurns: new Set(busyTurns),
      activeTurns: new Set(activeTurns),
      cancelledTurns: new Set(cancelledTurns),
      stoppedJobIds: new Set(stoppedJobIds),
      stoppedBuildIds: new Set(stoppedBuildIds),
      stoppedRunIds: new Set(stoppedRunIds),
    })
  }

  function publish() {
    snapshot = makeSnapshot()
    for (const fn of listeners) fn()
  }

  function recordStoppedTarget(job) {
    cancelledKeys.add(job.key)
    trimSet(cancelledKeys)
    if (job.kind === 'job') {
      stoppedJobIds.add(job.id)
      trimSet(stoppedJobIds)
    } else if (job.kind === 'build') {
      stoppedBuildIds.add(job.id)
      trimSet(stoppedBuildIds)
    } else if (job.kind === 'lab_run') {
      stoppedRunIds.add(job.id)
      trimSet(stoppedRunIds)
    }
  }

  function linkJob(turnId, entry) {
    if (typeof turnId !== 'string' || !turnId) return null
    const job = normalizeJob(entry)
    if (!job) return null
    let map = linkedByTurn.get(turnId)
    if (!map) {
      map = new Map()
      linkedByTurn.set(turnId, map)
      trimMap(linkedByTurn)
    }
    const existing = map.get(job.key)
    if (existing) {
      const merged = {
        ...existing,
        label: existing.label === existing.id && job.label !== job.id ? job.label : existing.label,
        status: job.status ?? existing.status,
        progress: job.progress ?? existing.progress,
        cancel: job.cancel ?? existing.cancel,
      }
      map.set(job.key, merged)
      return merged
    }
    map.set(job.key, job)
    return job
  }

  function linkedJobs(turnId) {
    const map = linkedByTurn.get(turnId)
    return map ? [...map.values()] : []
  }

  function registerTurn(turnId, meta = {}) {
    if (typeof turnId !== 'string' || !turnId) return
    const prevActive = activeTurns.has(turnId)
    activeTurns.add(turnId)
    turnMeta.set(turnId, {
      sessionId: meta.sessionId ?? null,
      cancelTurn: typeof meta.cancelTurn === 'function' ? meta.cancelTurn : null,
      onStopped: typeof meta.onStopped === 'function' ? meta.onStopped : null,
    })
    trimMap(turnMeta)
    if (!prevActive) publish()
  }

  function unregisterTurn(turnId) {
    if (typeof turnId !== 'string' || !turnId) return
    const wasActive = activeTurns.delete(turnId)
    turnMeta.delete(turnId)
    if (wasActive) publish()
  }

  function activeTurnForJob(jobId, kind = 'job') {
    if (typeof jobId !== 'string' || !jobId) return null
    const key = `${kind}:${jobId}`
    for (const turnId of activeTurns) {
      if (linkedByTurn.get(turnId)?.has(key)) return turnId
    }
    return null
  }

  async function readBuildStageSafe(changeSetId, signal) {
    if (typeof getBuildStage !== 'function') return null
    try {
      return await getBuildStage(changeSetId, signal)
    } catch {
      return null
    }
  }

  async function readJobSafe(jobId, signal) {
    if (typeof readJob !== 'function') return null
    try {
      return await readJob(jobId, { signal })
    } catch {
      return null
    }
  }

  async function readLabRunSafe(runId, signal) {
    if (typeof readLabRun !== 'function') return null
    try {
      return await readLabRun({ runId, signal })
    } catch {
      return null
    }
  }

  async function cancelLinkedJob(job, signal) {
    if (job.cancel) {
      const result = await job.cancel(signal)
      if (result === false || (result && typeof result === 'object' && result.ok === false)) {
        throw new Error(`Cancel refused for ${jobDisplayName(job)}`)
      }
      const status = (result && typeof result === 'object' && result.status) || 'cancelled'
      const markStopped = result && typeof result === 'object' && typeof result.markStopped === 'boolean'
        ? result.markStopped
        : status !== 'already_ended'
      return { status, markStopped }
    }
    if (job.kind === 'build') {
      const stageStatus = normalizeStatus(job.status)
      if (isTerminalBuildStatus(stageStatus)) {
        return { status: 'already_ended', markStopped: false }
      }
      if (!stageStatus) {
        const stage = await readBuildStageSafe(job.id, signal)
        const observed = buildStatusFromStage(stage)
        if (isTerminalBuildStatus(observed)) {
          return { status: 'already_ended', markStopped: false }
        }
        if (observed === 'running') {
          return { status: 'compiling', markStopped: false, infoText: COMPILING_BUILD_TOAST_TEXT }
        }
      }
      const result = await withdrawBuild(job.id, signal)
      if (result?.withdrawn === true) {
        return { status: 'cancelled', markStopped: true }
      }
      const refreshedStage = await readBuildStageSafe(job.id, signal)
      const currentStatus = buildStatusFromStage(refreshedStage) || stageStatus
      if (isTerminalBuildStatus(currentStatus)) {
        return { status: 'already_ended', markStopped: false }
      }
      if (currentStatus === 'running' || result?.revoked === true) {
        return { status: 'compiling', markStopped: false, infoText: COMPILING_BUILD_TOAST_TEXT }
      }
      throw new Error(`Build ${jobDisplayName(job)} could not be withdrawn`)
    }
    if (job.kind === 'lab_run') {
      if (isTerminalStatus(job.status)) {
        return { status: 'already_ended', markStopped: false }
      }
      const result = await cancelLabRun({ runId: job.id, signal })
      if (result?.ok === true) {
        if (result.cancel_requested === false) {
          return { status: 'already_ended', markStopped: false }
        }
        return { status: 'cancelled', markStopped: true }
      }
      if (
        result?.cancel_requested === false
        || isTerminalStatus(result?.state)
        || isTerminalStatus(result?.status)
        || result?.already_ended === true
        || isTerminalLabDetail(result?.detail)
      ) {
        return { status: 'already_ended', markStopped: false }
      }
      const currentRun = await readLabRunSafe(job.id, signal)
      if (currentRun && isTerminalStatus(currentRun.state ?? currentRun.status)) {
        return { status: 'already_ended', markStopped: false }
      }
      throw new Error(result?.detail || `Run ${jobDisplayName(job)} could not be cancelled`)
    }
    if (normalizeStatus(job.progress) === 'closed' || isTerminalStatus(job.status)) {
      return { status: 'already_ended', markStopped: false }
    }
    const result = await closeJob(job.id, { signal })
    if (result?.closed === true) return { status: 'cancelled', markStopped: true }
    if (
      isTerminalStatus(result?.status)
      || normalizeStatus(result?.progress) === 'closed'
      || result?.already_closed === true
    ) {
      return { status: 'already_ended', markStopped: false }
    }
    const currentJob = await readJobSafe(job.id, signal)
    if (
      currentJob
      && (normalizeStatus(currentJob.progress) === 'closed' || isTerminalStatus(currentJob.status))
    ) {
      return { status: 'already_ended', markStopped: false }
    }
    throw new Error(`Job ${jobDisplayName(job)} could not be stopped`)
  }

  function stop(turnId, options = {}) {
    if (typeof turnId !== 'string' || !turnId) {
      return Promise.resolve({
        ok: false,
        noop: true,
        alreadyStopped: false,
        turnId: null,
        turnStatus: null,
        turnError: null,
        jobs: [],
        refused: [],
        stoppedJobIds: [],
        stoppedBuildIds: [],
        stoppedRunIds: [],
      })
    }

    if (Array.isArray(options.jobs)) {
      for (const entry of options.jobs) linkJob(turnId, entry)
    }

    const existing = inFlight.get(turnId)
    if (existing) return existing

    const turnAlreadyDone = cancelledTurns.has(turnId)
    const pendingJobs = linkedJobs(turnId).filter(
      (job) => !settledKeys.has(job.key) && !isTerminalStatus(job.status),
    )

    if (turnAlreadyDone && pendingJobs.length === 0) {
      return Promise.resolve({
        ok: true,
        noop: true,
        alreadyStopped: true,
        turnId,
        turnStatus: 'already_stopped',
        turnError: null,
        jobs: [],
        refused: [],
        stoppedJobIds: [],
        stoppedBuildIds: [],
        stoppedRunIds: [],
      })
    }

    const meta = turnMeta.get(turnId) || null
    const sessionId = options.sessionId ?? meta?.sessionId ?? null
    const turnCanceller = options.cancelTurn ?? meta?.cancelTurn ?? cancelTurn
    const effectiveDeadline = Number.isFinite(options.deadlineMs) && options.deadlineMs > 0
      ? options.deadlineMs
      : deadlineMs

    const runEpoch = epoch
    busyTurns.add(turnId)
    publish()

    const work = (async () => {
      let turnStatus = turnAlreadyDone ? 'already_stopped' : null
      let turnError = null
      const jobResults = []
      const refused = []
      const infoNotices = []
      const newlyStoppedJobs = []
      const newlyStoppedBuilds = []
      const newlyStoppedRuns = []

      try {
        const turnTask = turnAlreadyDone
          ? Promise.resolve({ skipped: true })
          : runWithDeadline(
              (signal) => turnCanceller({ sessionId, turnId, signal }),
              effectiveDeadline,
              timers,
            ).then(
              (result) => {
                turnStatus = result?.status || 'cancelled'
                if (epoch === runEpoch) {
                  cancelledTurns.add(turnId)
                  trimSet(cancelledTurns)
                  activeTurns.delete(turnId)
                }
                return { ok: true, status: turnStatus }
              },
              (error) => {
                turnStatus = 'refused'
                turnError = error
                return { ok: false, error }
              },
            )

        const jobTasks = pendingJobs.map((job) =>
          runWithDeadline(
            (signal) => cancelLinkedJob(job, signal),
            effectiveDeadline,
            timers,
          ).then(
            (res) => {
              const markStopped = res.markStopped !== false
              if (epoch === runEpoch) {
                settledKeys.add(job.key)
                trimSet(settledKeys)
                if (markStopped) {
                  recordStoppedTarget(job)
                  if (job.kind === 'job') newlyStoppedJobs.push(job.id)
                  else if (job.kind === 'build') newlyStoppedBuilds.push(job.id)
                  else if (job.kind === 'lab_run') newlyStoppedRuns.push(job.id)
                }
              }
              if (res.infoText) {
                infoNotices.push({ job, text: res.infoText })
              }
              const entry = { id: job.id, kind: job.kind, label: job.label, ok: true, status: res.status }
              jobResults.push(entry)
              return entry
            },
            (error) => {
              const entry = { id: job.id, kind: job.kind, label: job.label, ok: false, status: 'refused', error }
              jobResults.push(entry)
              refused.push(entry)
              return entry
            },
          ),
        )

        await Promise.allSettled([turnTask, ...jobTasks])

        if (epoch === runEpoch) {
          for (const notice of infoNotices) {
            if (notice.job.kind === 'build' && reportedCompilingBuilds.has(notice.job.id)) continue
            if (notice.job.kind === 'build') {
              reportedCompilingBuilds.add(notice.job.id)
              trimSet(reportedCompilingBuilds)
            }
            try {
              notify({
                kind: 'info',
                text: notice.text,
                key: `stop-info:${notice.job.kind}:${notice.job.id}`,
              })
            } catch {
              // Toast failures must never keep Stop stuck.
            }
          }

          for (const failedJob of refused) {
            try {
              notify({
                kind: 'error',
                text: refusedJobToastText(failedJob),
                key: `stop-refused:${failedJob.kind}:${failedJob.id}`,
              })
            } catch {
              // Toast failures must never keep Stop stuck.
            }
          }
        }

        const outcome = {
          ok: !turnError && refused.length === 0,
          noop: false,
          alreadyStopped: false,
          turnId,
          turnStatus,
          turnError,
          jobs: jobResults,
          refused,
          stoppedJobIds: newlyStoppedJobs,
          stoppedBuildIds: newlyStoppedBuilds,
          stoppedRunIds: newlyStoppedRuns,
        }

        if (epoch === runEpoch) {
          const callbacks = new Set([meta?.onStopped, options.onStopped])
          for (const callback of callbacks) {
            if (typeof callback === 'function') {
              try { callback(outcome) } catch { /* Listener errors never leave Stop busy. */ }
            }
          }
        }

        return outcome
      } finally {
        if (epoch === runEpoch) {
          inFlight.delete(turnId)
          busyTurns.delete(turnId)
          publish()
        }
      }
    })()

    inFlight.set(turnId, work)
    return work
  }

  function reset() {
    epoch += 1
    turnMeta.clear()
    activeTurns.clear()
    linkedByTurn.clear()
    inFlight.clear()
    busyTurns.clear()
    cancelledTurns.clear()
    cancelledKeys.clear()
    settledKeys.clear()
    reportedCompilingBuilds.clear()
    stoppedJobIds.clear()
    stoppedBuildIds.clear()
    stoppedRunIds.clear()
    publish()
  }

  return {
    stop,
    linkJob,
    linkedJobs,
    registerTurn,
    unregisterTurn,
    activeTurnForJob,
    hasActiveTurn: () => activeTurns.size > 0,
    isBusy: (turnId) => (turnId ? busyTurns.has(turnId) : busyTurns.size > 0),
    isStopped: (turnId) => cancelledTurns.has(turnId),
    isJobStopped: (jobId, kind = 'job') => cancelledKeys.has(`${kind}:${jobId}`),
    subscribe(fn) {
      listeners.add(fn)
      return () => listeners.delete(fn)
    },
    getSnapshot() {
      return snapshot
    },
    reset,
  }
}

export const stopOwner = createStopOwner()

export function bindStopOwnerLifecycle(owner = stopOwner, {
  onBeforeLogout = subscribeBeforeLogout,
  onActiveScope = subscribeActiveScope,
  getActiveScope = readActiveScope,
} = {}) {
  let activeScope = getActiveScope()
  const offLogout = onBeforeLogout(() => {
    activeScope = null
    owner.reset()
  })
  const offScope = onActiveScope(() => {
    const nextScope = getActiveScope()
    if (nextScope !== activeScope) {
      activeScope = nextScope
      owner.reset()
    }
  })
  return () => {
    offLogout?.()
    offScope?.()
  }
}

bindStopOwnerLifecycle(stopOwner)

export function stop(turnId, options) {
  return stopOwner.stop(turnId, options)
}

export function useStoppedJobIds(owner = stopOwner) {
  return useSyncExternalStore(owner.subscribe, owner.getSnapshot, owner.getSnapshot).stoppedJobIds
}

export function useStoppedBuildIds(owner = stopOwner) {
  return useSyncExternalStore(owner.subscribe, owner.getSnapshot, owner.getSnapshot).stoppedBuildIds
}

export function useStopBusy(turnId = null, owner = stopOwner) {
  const snap = useSyncExternalStore(owner.subscribe, owner.getSnapshot, owner.getSnapshot)
  return turnId ? snap.busyTurns.has(turnId) : snap.busyTurns.size > 0
}

export function useActiveTurnForJob(jobId, kind = 'job', owner = stopOwner) {
  useSyncExternalStore(owner.subscribe, owner.getSnapshot, owner.getSnapshot)
  return owner.activeTurnForJob(jobId, kind)
}
