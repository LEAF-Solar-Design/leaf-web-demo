import { useCallback, useEffect, useRef } from 'react'

export const OFFLINE_SEND_REFUSAL =
  'You are offline. Your message is kept and will not send until you are back online.'

export const OFFLINE_ACTION_REFUSAL =
  'You are offline. This action was not sent and will not run automatically when you reconnect.'

export function isBrowserOffline(nav = globalThis.navigator) {
  return Boolean(nav && nav.onLine === false)
}

export function createOfflineError(message = OFFLINE_SEND_REFUSAL) {
  const err = new Error(message)
  err.name = 'OfflineRefusalError'
  err.errorCode = 'offline'
  err.offline = true
  err.retryable = false
  err.body = { error: { error_code: 'offline', message, retryable: false } }
  return err
}

export function isOfflineError(err) {
  if (!err || typeof err !== 'object') return false
  if (err.offline === true) return true
  const code = String(err.errorCode || err.body?.error?.error_code || '').toLowerCase()
  return code === 'offline'
}

export function isRetryableStreamStatus(status) {
  if (status == null) return true
  const code = Number(status)
  if (!Number.isFinite(code)) return true
  return code === 408 || code === 429 || code >= 500
}

export function isRetryableStreamError(err) {
  if (err && err.retryable === false) return false
  if (err && err.status != null) return isRetryableStreamStatus(err.status)
  return true
}

function normalizeEventId(value) {
  if (typeof value === 'string') {
    const trimmed = value.trim()
    return trimmed || null
  }
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  return null
}

/**
 * Tracks the monotonic sequence cursor for ?after_seq=N reconnects and a
 * bounded set of seen event IDs so SSE replay and poll overlap never deliver
 * duplicate events.
 */
export function createStreamCursor(initialSeq = 0, { maxSeenIds = 10000 } = {}) {
  const parsed = Number(initialSeq)
  let lastSeq = Number.isFinite(parsed) && parsed > 0 ? Math.floor(parsed) : 0
  const cap = Math.max(1, Number(maxSeenIds) || 10000)
  const seenIds = new Set()

  const remember = (id) => {
    if (seenIds.has(id)) return
    if (seenIds.size >= cap) {
      const oldest = seenIds.values().next().value
      if (oldest !== undefined) seenIds.delete(oldest)
    }
    seenIds.add(id)
  }

  const eventIdOf = (envelope, sseId = null) =>
    normalizeEventId(envelope?.id)
    ?? normalizeEventId(envelope?.event_id)
    ?? normalizeEventId(sseId)

  const accept = (envelope, sseId = null) => {
    if (!envelope || typeof envelope !== 'object' || !envelope.type) return false
    const explicitId = eventIdOf(envelope, sseId)
    if (explicitId !== null && seenIds.has(explicitId)) return false

    const hasSeq = envelope.seq != null && envelope.seq !== '' && Number.isFinite(Number(envelope.seq))
    if (hasSeq) {
      const seq = Number(envelope.seq)
      const seqKey = `seq:${envelope.session_id || ''}:${seq}`
      if (seq <= lastSeq || seenIds.has(seqKey)) return false
      lastSeq = seq
      remember(seqKey)
    }

    if (explicitId !== null) remember(explicitId)
    return true
  }

  const buildStreamUrl = (apiBase, sessionId) =>
    `${apiBase}/api/sessions/${encodeURIComponent(sessionId)}/stream?after_seq=${lastSeq}`

  return {
    accept,
    eventIdOf,
    buildStreamUrl,
    hasSeenId: (id) => seenIds.has(String(id)),
    get seq() { return lastSeq },
    get afterSeq() { return lastSeq },
  }
}

/**
 * Coordinates stream open, retryable-error backoff, offline pause, and
 * immediate reconnect + reconcile when the browser comes back online.
 * Generation tokens prevent stale disconnect/finally paths from spawning a
 * parallel stream or second timer.
 */
export function createStreamReconnectController({
  connect,
  disconnect,
  onReconcile,
  onState,
  onStreamDown,
  initialRetryMs = 1000,
  maxRetryMs = 10000,
  target = typeof window !== 'undefined' ? window : null,
  navigatorObj = globalThis.navigator,
} = {}) {
  let closed = false
  let retryMs = initialRetryMs
  let reconnectTimer = null
  let attemptId = 0
  let offline = isBrowserOffline(navigatorObj)

  const clearTimer = () => {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
  }

  const openNext = () => {
    if (closed) return
    clearTimer()
    if (isBrowserOffline(navigatorObj)) {
      offline = true
      onState?.('retrying')
      return
    }
    offline = false
    attemptId += 1
    const myAttempt = attemptId
    connect?.(myAttempt)
  }

  const handleOffline = () => {
    if (closed) return
    offline = true
    clearTimer()
    attemptId += 1
    disconnect?.()
    onStreamDown?.()
    if (!closed) onState?.('retrying')
  }

  const handleOnline = () => {
    if (closed) return
    offline = false
    retryMs = initialRetryMs
    clearTimer()
    attemptId += 1
    disconnect?.()
    openNext()
    if (!closed) onReconcile?.()
  }

  const stop = () => {
    if (closed) return
    closed = true
    attemptId += 1
    clearTimer()
    target?.removeEventListener?.('online', handleOnline)
    target?.removeEventListener?.('offline', handleOffline)
    disconnect?.()
  }

  const start = () => {
    if (closed) return
    target?.addEventListener?.('online', handleOnline)
    target?.addEventListener?.('offline', handleOffline)
    if (isBrowserOffline(navigatorObj)) {
      offline = true
      onStreamDown?.()
      if (!closed) onState?.('retrying')
      return
    }
    openNext()
  }

  const isCurrent = (id) => !closed && id === attemptId

  const markConnected = (id) => {
    if (!isCurrent(id)) return
    retryMs = initialRetryMs
    onState?.('connected')
  }

  const markActivity = (id) => {
    if (!isCurrent(id)) return
    retryMs = initialRetryMs
  }

  const onDrop = (id, { retryable = true, state = 'retrying', fatal = false } = {}) => {
    if (!isCurrent(id)) return
    if (!retryable) {
      onState?.(state)
      if (fatal) stop()
      return
    }
    onStreamDown?.()
    if (closed) return
    onState?.('retrying')
    if (isBrowserOffline(navigatorObj)) {
      offline = true
      return
    }
    clearTimer()
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      openNext()
    }, retryMs)
    retryMs = Math.min(retryMs * 2, maxRetryMs)
  }

  return {
    start,
    stop,
    reconnectNow: handleOnline,
    isCurrent,
    markConnected,
    markActivity,
    onDrop,
    get closed() { return closed },
    get attempt() { return attemptId },
    get offline() { return offline },
  }
}

/**
 * Tracks an in-flight job interrupted by an offline transition and reattaches
 * through useJobController's exported attachJob path when the browser comes
 * back online, without ever starting a second run.
 */
export function createJobOnlineReattacher({
  attachJob,
  isOffline = () => isBrowserOffline(),
  target = typeof window !== 'undefined' ? window : null,
} = {}) {
  let tracked = null
  let running = false
  let hasTerminalResult = false
  let inflightJobId = null
  let error = null
  let paused = false
  let droppedWhileOffline = false
  let reattachingJobId = null

  const sync = (snapshot = {}) => {
    paused = Boolean(snapshot.paused)
    running = Boolean(snapshot.running)
    error = snapshot.error || null
    inflightJobId = snapshot.inflight?.job_id || null
    if (paused) return

    if (!running && snapshot.result != null) {
      tracked = null
      droppedWhileOffline = false
      hasTerminalResult = true
      return
    }

    hasTerminalResult = false
    if (running && snapshot.currentJobId) {
      tracked = {
        jobId: snapshot.currentJobId,
        toolName: snapshot.toolName || snapshot.inflight?.tool || 'job',
      }
    } else if (snapshot.inflight?.job_id) {
      if (!tracked || tracked.jobId !== snapshot.inflight.job_id) {
        tracked = {
          jobId: snapshot.inflight.job_id,
          toolName: snapshot.inflight.tool || snapshot.toolName || 'job',
        }
      }
    }

    if (!running && tracked && isOffline()) {
      droppedWhileOffline = true
    }
  }

  const clear = () => {
    tracked = null
    droppedWhileOffline = false
    reattachingJobId = null
  }

  const handleOffline = () => {
    if (paused) return
    if (tracked && (running || inflightJobId)) {
      droppedWhileOffline = true
    }
  }

  const handleOnline = () => {
    if (paused || isOffline()) return null
    if (running || hasTerminalResult || !tracked?.jobId) return null
    if (!droppedWhileOffline && !inflightJobId && !error) return null
    if (reattachingJobId === tracked.jobId) return null
    if (typeof attachJob !== 'function') return null
    const { jobId, toolName } = tracked
    reattachingJobId = jobId
    droppedWhileOffline = false
    return Promise.resolve(
      attachJob(jobId, { toolName, persist: true, reattach: true }),
    ).finally(() => {
      if (reattachingJobId === jobId) reattachingJobId = null
    })
  }

  const attach = () => {
    target?.addEventListener?.('online', handleOnline)
    target?.addEventListener?.('offline', handleOffline)
  }

  const detach = () => {
    target?.removeEventListener?.('online', handleOnline)
    target?.removeEventListener?.('offline', handleOffline)
  }

  return {
    sync,
    clear,
    attach,
    detach,
    handleOffline,
    handleOnline,
    get tracked() { return tracked },
  }
}

export function useOnlineJobReattach({
  mock = false,
  readsPaused = false,
  running = false,
  currentJobId = null,
  currentJobTool = null,
  inflight = null,
  result = null,
  error = null,
  resetKey = null,
  attachJob = null,
} = {}) {
  const attachRef = useRef(attachJob)
  attachRef.current = attachJob

  const reattacherRef = useRef(null)
  if (!reattacherRef.current) {
    reattacherRef.current = createJobOnlineReattacher({
      attachJob: (...args) => attachRef.current?.(...args),
    })
  }

  reattacherRef.current.sync({
    paused: mock || readsPaused,
    running,
    currentJobId,
    toolName: currentJobTool,
    inflight,
    result,
    error,
  })

  useEffect(() => {
    reattacherRef.current.clear()
  }, [mock, resetKey])

  useEffect(() => {
    const controller = reattacherRef.current
    controller.attach()
    return () => controller.detach()
  }, [])

  const clear = useCallback(() => {
    reattacherRef.current?.clear()
  }, [])

  return { clear }
}
