// Bounded in-memory observer for conversation turn_usage and turn_complete
// envelopes delivered by web/src/converse.js openStream.
// Pure read-only observation: no network requests, no storage writes.

import { subscribeBeforeLogout } from '../auth.js'
import { readActiveScope, subscribeActiveScope } from '../auth/activeScope.js'

const MAX_STORED_TURNS = 200
const UNSET_SCOPE = Symbol('unset')

const entries = new Map() // `${sessionId}:${turnId}` -> record
const listeners = new Set()
let activeSessionId = null
let seqCounter = 0
let recordedScope = UNSET_SCOPE
let snapshot = Object.freeze({ activeSessionId: null, turns: Object.freeze([]) })

function rebuildSnapshot() {
  const turns = Object.freeze(
    [...entries.values()]
      .filter((entry) => entry.usage !== null && entry.finished)
      .map((entry) => ({
        sessionId: entry.sessionId,
        turnId: entry.turnId,
        ts: entry.completedAt || entry.usageAt || entry.startedAt || null,
        usage: entry.usage,
        finished: entry.finished,
        stopReason: entry.stopReason,
        order: entry.order,
      })),
  )
  snapshot = Object.freeze({ activeSessionId, turns })
}

function notify() {
  rebuildSnapshot()
  for (const listener of listeners) {
    try {
      listener()
    } catch {
      // A subscriber error must never disrupt stream ingestion.
    }
  }
}

function trimIfNeeded() {
  while (entries.size > MAX_STORED_TURNS) {
    const oldestKey = entries.keys().next().value
    if (oldestKey === undefined) break
    entries.delete(oldestKey)
  }
}

function ensureEntry(sessionId, turnId) {
  const key = `${sessionId}:${turnId}`
  let entry = entries.get(key)
  if (!entry) {
    entry = {
      sessionId,
      turnId,
      usage: null,
      startedAt: null,
      usageAt: null,
      completedAt: null,
      finished: false,
      stopReason: null,
      order: ++seqCounter,
    }
    entries.set(key, entry)
    trimIfNeeded()
  }
  return entry
}

export function recordTurnUsageEnvelope(envelope, sessionId) {
  if (!envelope || typeof envelope !== 'object') return
  const sid = typeof sessionId === 'string' && sessionId
    ? sessionId
    : (typeof envelope.session_id === 'string' && envelope.session_id ? envelope.session_id : null)
  if (!sid) return

  const currentScope = readActiveScope()
  if (recordedScope !== UNSET_SCOPE && recordedScope !== currentScope) {
    clearTurnUsageStore()
  }
  recordedScope = currentScope

  let changed = false
  if (activeSessionId !== sid) {
    activeSessionId = sid
    changed = true
  }

  const turnId = typeof envelope.turn_id === 'string' && envelope.turn_id ? envelope.turn_id : null
  if (!turnId) {
    if (changed) notify()
    return
  }

  const type = envelope.type
  const data = envelope.data && typeof envelope.data === 'object' ? envelope.data : {}
  const ts = typeof envelope.ts === 'string' && envelope.ts ? envelope.ts : null

  if (type === 'turn_started') {
    const entry = ensureEntry(sid, turnId)
    if (!entry.startedAt && ts) entry.startedAt = ts
    if (changed) notify()
    return
  }

  if (type === 'turn_usage') {
    const entry = ensureEntry(sid, turnId)
    entry.usage = { ...data }
    if (ts) entry.usageAt = ts
    entry.order = ++seqCounter
    if (entry.finished || changed) notify()
    return
  }

  if (type === 'turn_complete') {
    const entry = ensureEntry(sid, turnId)
    entry.finished = true
    entry.stopReason = typeof data.stop_reason === 'string' && data.stop_reason ? data.stop_reason : 'end_turn'
    if (ts) entry.completedAt = ts
    if (entry.usage !== null || changed) notify()
    return
  }

  if (type === 'error') {
    const terminal = (typeof data.stop_reason === 'string' && data.stop_reason)
      || data.error?.retryable === false
    if (terminal) {
      const entry = ensureEntry(sid, turnId)
      entry.finished = true
      entry.stopReason = typeof data.stop_reason === 'string' && data.stop_reason
        ? data.stop_reason
        : (typeof data.error?.error_code === 'string' ? data.error.error_code : 'error')
      if (ts) entry.completedAt = ts
      if (entry.usage !== null || changed) notify()
      return
    }
  }

  if (changed) notify()
}

export function getTurnUsageSnapshot() {
  return snapshot
}

export function subscribeTurnUsage(listener) {
  if (typeof listener !== 'function') return () => {}
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function clearTurnUsageStore() {
  recordedScope = UNSET_SCOPE
  if (entries.size === 0 && activeSessionId === null) return
  entries.clear()
  activeSessionId = null
  seqCounter = 0
  notify()
}

// Clear automatically on sign-out or active scope change, independent of any
// mounted React component.
subscribeBeforeLogout(() => {
  clearTurnUsageStore()
})
subscribeActiveScope(() => {
  clearTurnUsageStore()
})
