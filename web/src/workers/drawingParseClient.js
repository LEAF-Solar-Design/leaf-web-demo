// Lazy module Web Worker client for off-thread drawing preparation and engine intake.
// Enforces a 30 s deadline, uses transferable ArrayBuffer results, and falls back to the
// main thread ONLY when Worker is unavailable in the runtime environment.
import { engineIntake } from '../cadedit/engineIntake.js'
import {
  PARSE_DEADLINE_MS,
  cachePreparedDrawing,
  countDrawingEntities,
  countEngineEntities,
  getCachedPreparedDrawing,
  shouldUseParseWorker,
  unpackEngineIntake,
  unpackPreparedDrawing,
} from './drawingPrepareCodec.js'

let activeWorker = null
let nextRequestId = 1
const pending = new Map()
const workerWatch = new WeakMap()
const engineIntakeCache = new WeakMap()

export function isWorkerAvailable() {
  return typeof Worker === 'function'
}

function makeError(message, code) {
  const err = new Error(message)
  err.code = code
  return err
}

function retireWorker(worker) {
  if (!worker) return
  workerWatch.delete(worker)
  if (activeWorker === worker) {
    activeWorker = null
  }
  try { worker.terminate() } catch {}
}

function failAllPending(error) {
  const entries = Array.from(pending.values())
  pending.clear()
  for (const entry of entries) {
    clearTimeout(entry.timer)
    if (entry.signal && entry.onAbort) {
      entry.signal.removeEventListener('abort', entry.onAbort)
    }
    entry.reject(error)
  }
}

function failPendingForWorker(worker, error) {
  const entries = []
  for (const [id, entry] of pending.entries()) {
    if (entry.worker === worker) {
      pending.delete(id)
      entries.push(entry)
    }
  }
  for (const entry of entries) {
    clearTimeout(entry.timer)
    if (entry.signal && entry.onAbort) {
      entry.signal.removeEventListener('abort', entry.onAbort)
    }
    entry.reject(error)
  }
}

function retryPendingOnNewWorker(oldWorker) {
  const remaining = []
  for (const entry of pending.values()) {
    if (entry.worker === oldWorker) remaining.push(entry)
  }
  if (remaining.length === 0) return
  let nextWorker
  try {
    nextWorker = getWorker()
  } catch (err) {
    failPendingForWorker(oldWorker, err)
    return
  }
  for (const entry of remaining) {
    entry.worker = nextWorker
    try {
      nextWorker.postMessage({ ...entry.message, id: entry.id })
    } catch (err) {
      pending.delete(entry.id)
      clearTimeout(entry.timer)
      if (entry.signal && entry.onAbort) {
        entry.signal.removeEventListener('abort', entry.onAbort)
      }
      entry.reject(err)
    }
  }
}

function onWorkerRequestUnanswered(worker, id) {
  let watched = workerWatch.get(worker)
  if (watched) {
    watched.delete(id)
  } else {
    watched = new Set()
    for (const [pendingId, entry] of pending.entries()) {
      if (entry.worker === worker) watched.add(pendingId)
    }
    if (watched.size > 0) workerWatch.set(worker, watched)
  }
  if (watched.size === 0) {
    retireWorker(worker)
    retryPendingOnNewWorker(worker)
  }
}

function onWorkerRequestAborted(worker, id) {
  const watched = workerWatch.get(worker)
  if (!watched) return
  watched.delete(id)
  if (watched.size === 0) {
    retireWorker(worker)
    retryPendingOnNewWorker(worker)
  }
}

export function terminateParseWorker(reason = 'Drawing preparation cancelled') {
  if (activeWorker) {
    retireWorker(activeWorker)
  }
  if (pending.size > 0) {
    failAllPending(makeError(reason, 'PARSE_CANCELLED'))
  }
}

function getWorker() {
  if (activeWorker) return activeWorker
  const worker = new Worker(
    new URL('./drawingParseWorker.js', import.meta.url),
    { type: 'module' },
  )
  worker.addEventListener('message', (event) => {
    workerWatch.delete(worker)
    const data = event.data
    if (!data || typeof data !== 'object') return
    const entry = pending.get(data.id)
    if (!entry || entry.worker !== worker) return
    pending.delete(data.id)
    clearTimeout(entry.timer)
    if (entry.signal && entry.onAbort) {
      entry.signal.removeEventListener('abort', entry.onAbort)
    }
    if (data.ok) {
      try {
        entry.resolve(entry.unpack(data.result))
      } catch (err) {
        entry.reject(err)
      }
    } else {
      entry.reject(makeError(data.error || 'Drawing preparation failed', 'PARSE_FAILED'))
    }
  })
  const handleFatal = (reason) => {
    retireWorker(worker)
    failPendingForWorker(worker, makeError(reason, 'PARSE_WORKER_ERROR'))
  }
  worker.addEventListener('error', (event) => {
    handleFatal(event?.message || 'Drawing preparation worker crashed')
  })
  worker.addEventListener('messageerror', () => {
    handleFatal('Drawing preparation worker message could not be decoded')
  })
  activeWorker = worker
  return worker
}

function dispatchToWorker(message, unpack, { signal = null, deadlineMs = PARSE_DEADLINE_MS } = {}) {
  if (signal?.aborted) {
    return Promise.reject(makeError('Drawing preparation aborted', 'PARSE_ABORTED'))
  }
  const worker = getWorker()
  const id = nextRequestId++
  return new Promise((resolve, reject) => {
    const entry = { id, worker, message, resolve, reject, unpack, timer: null, signal, onAbort: null }
    entry.timer = setTimeout(() => {
      if (pending.get(id) !== entry) return
      pending.delete(id)
      if (signal && entry.onAbort) signal.removeEventListener('abort', entry.onAbort)
      onWorkerRequestUnanswered(entry.worker, id)
      reject(makeError(
        `Drawing preparation timed out after ${Math.round(deadlineMs / 1000)} s`,
        'PARSE_TIMEOUT',
      ))
    }, deadlineMs)

    entry.onAbort = () => {
      if (pending.get(id) !== entry) return
      pending.delete(id)
      clearTimeout(entry.timer)
      onWorkerRequestAborted(entry.worker, id)
      reject(makeError('Drawing preparation aborted', 'PARSE_ABORTED'))
    }
    if (signal) signal.addEventListener('abort', entry.onAbort, { once: true })

    pending.set(id, entry)
    try {
      worker.postMessage({ ...message, id })
    } catch (err) {
      pending.delete(id)
      clearTimeout(entry.timer)
      if (signal) signal.removeEventListener('abort', entry.onAbort)
      reject(err)
    }
  })
}

export async function prepareDrawingOffThread(raw, supplement = null, options = {}) {
  if (!raw || typeof raw !== 'object') return null
  const cached = getCachedPreparedDrawing(raw, supplement)
  if (cached) return cached
  if (!isWorkerAvailable() || !shouldUseParseWorker(countDrawingEntities(raw, supplement))) {
    const { prepareDrawingData } = await import('../drawingCanvas/presentation.js')
    const prepared = prepareDrawingData(raw, supplement)
    cachePreparedDrawing(raw, supplement, prepared)
    return prepared
  }
  const prepared = await dispatchToWorker(
    { op: 'prepareDrawing', raw, supplement },
    (payload) => unpackPreparedDrawing(payload, raw),
    options,
  )
  cachePreparedDrawing(raw, supplement, prepared)
  return prepared
}

function engineCacheKey(documentId, sourceEntityCount) {
  return `${String(documentId || '')}|${sourceEntityCount ?? ''}`
}

export function getCachedEngineIntake(entities, documentId = '', sourceEntityCount = null) {
  if (!entities || typeof entities !== 'object') return null
  const bucket = engineIntakeCache.get(entities)
  if (!bucket) return null
  const entry = bucket.get(engineCacheKey(documentId, sourceEntityCount))
  return entry?.value ?? null
}

export function buildEngineIntakeOffThread(
  entities,
  documentId = '',
  catalogue = entities?.blocks,
  sourceEntityCount = null,
  options = {},
) {
  if (!entities || typeof entities !== 'object') {
    return Promise.resolve(engineIntake(entities, documentId, catalogue, sourceEntityCount))
  }
  const key = engineCacheKey(documentId, sourceEntityCount)
  let bucket = engineIntakeCache.get(entities)
  if (!bucket) {
    bucket = new Map()
    engineIntakeCache.set(entities, bucket)
  }
  const existing = bucket.get(key)
  if (existing?.value) return Promise.resolve(existing.value)
  if (existing?.promise) {
    if (!options.signal) return existing.promise
    return new Promise((resolve, reject) => {
      const onAbort = () => reject(makeError('Drawing preparation aborted', 'PARSE_ABORTED'))
      if (options.signal.aborted) { onAbort(); return }
      options.signal.addEventListener('abort', onAbort, { once: true })
      existing.promise.then(
        (value) => { options.signal.removeEventListener('abort', onAbort); resolve(value) },
        (err) => { options.signal.removeEventListener('abort', onAbort); reject(err) },
      )
    })
  }
  if (!isWorkerAvailable() || !shouldUseParseWorker(countEngineEntities(entities, sourceEntityCount))) {
    const value = engineIntake(entities, documentId, catalogue, sourceEntityCount)
    bucket.set(key, { value })
    return Promise.resolve(value)
  }
  const plainEntities = Array.isArray(entities) ? Array.from(entities) : entities
  const plainCatalogue = Array.isArray(catalogue) ? catalogue : Array.isArray(entities?.blocks) ? entities.blocks : []
  const plainGroups = Array.isArray(entities?.groups) ? entities.groups : []
  const promise = dispatchToWorker(
    {
      op: 'engineIntake',
      entities: plainEntities,
      documentId: String(documentId || ''),
      catalogue: plainCatalogue,
      groups: plainGroups,
      sourceEntityCount,
    },
    unpackEngineIntake,
    { deadlineMs: options.deadlineMs },
  ).then(
    (value) => {
      bucket.set(key, { value })
      return value
    },
    (err) => {
      if (bucket.get(key)?.promise === promise) bucket.delete(key)
      throw err
    },
  )
  bucket.set(key, { promise })
  if (!options.signal) return promise
  return new Promise((resolve, reject) => {
    const onAbort = () => reject(makeError('Drawing preparation aborted', 'PARSE_ABORTED'))
    if (options.signal.aborted) { onAbort(); return }
    options.signal.addEventListener('abort', onAbort, { once: true })
    promise.then(
      (value) => { options.signal.removeEventListener('abort', onAbort); resolve(value) },
      (err) => { options.signal.removeEventListener('abort', onAbort); reject(err) },
    )
  })
}
