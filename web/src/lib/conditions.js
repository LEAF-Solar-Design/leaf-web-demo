// NOT-02 ongoing-condition registry for Full Studio.
//
// External store subscribed to via useSyncExternalStore (matching
// notifications.js). Every active ongoing condition (offline, service outage,
// spend cap, CAD host unlinked, read-only preview, degraded mode) registers by
// stable id and clears itself when the condition ends. Highest priority shows
// first; equal priorities keep stable registration order.
import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from 'react'
import useOnline from './useOnline.js'

const EMPTY = Object.freeze([])
const useIsomorphicLayoutEffect = typeof window !== 'undefined' ? useLayoutEffect : useEffect

export const CONDITION_PRIORITY = Object.freeze({
  offline: 100,
  maintenance: 90,
  auth: 85,
  credit: 80,
  quota: 75,
  cadHost: 70,
  account: 65,
  entitlement: 60,
  degraded: 50,
  readonly: 40,
  project: 30,
  info: 20,
})

function normalizeAction(action) {
  if (!action || typeof action !== 'object') return null
  if (typeof action.onClick !== 'function') return null
  const label = typeof action.label === 'string' ? action.label.trim() : ''
  if (!label) return null
  return Object.freeze({ label, onClick: action.onClick })
}

function sameEntry(a, b) {
  if (!a || !b) return false
  return a.text === b.text
    && a.priority === b.priority
    && a.dismissible === b.dismissible
    && (a.onDismiss ?? null) === (b.onDismiss ?? null)
    && (a.action?.label ?? null) === (b.action?.label ?? null)
    && (a.action?.onClick ?? null) === (b.action?.onClick ?? null)
}

function sortEntries(entries) {
  if (entries.size === 0) return EMPTY
  return Object.freeze(
    Array.from(entries.values()).sort((a, b) => (b.priority - a.priority) || (a.seq - b.seq)),
  )
}

/**
 * Factory for an isolated condition registry (useful for tests or alternate
 * surfaces without sharing module-level state).
 */
export function createConditionRegistry() {
  const entries = new Map()
  const listeners = new Set()
  let seq = 0
  let snapshot = EMPTY

  function publish() {
    snapshot = sortEntries(entries)
    for (const fn of listeners) fn()
  }

  function clear(id) {
    if (typeof id !== 'string' || !id || !entries.has(id)) return false
    entries.delete(id)
    publish()
    return true
  }

  function set(id, condition) {
    if (typeof id !== 'string' || !id.trim()) return false
    if (!condition || typeof condition !== 'object') return clear(id)
    const text = typeof condition.text === 'string' ? condition.text.trim() : ''
    if (!text) return clear(id)
    const rawPriority = condition.priority
    const priority = Number.isFinite(Number(rawPriority)) ? Number(rawPriority) : 0
    const action = normalizeAction(condition.action)
    const dismissible = condition.dismissible === true
    const onDismiss = dismissible && typeof condition.onDismiss === 'function' ? condition.onDismiss : null
    const prev = entries.get(id)
    const next = Object.freeze({
      id,
      text,
      action,
      priority,
      dismissible,
      onDismiss,
      seq: prev ? prev.seq : ++seq,
    })
    if (sameEntry(prev, next)) return false
    entries.set(id, next)
    publish()
    return true
  }

  function clearAll() {
    if (entries.size === 0) return false
    entries.clear()
    publish()
    return true
  }

  return {
    set,
    clear,
    clearAll,
    subscribe(fn) {
      listeners.add(fn)
      return () => listeners.delete(fn)
    },
    getSnapshot() {
      return snapshot
    },
    listenerCount() {
      return listeners.size
    },
  }
}

export const conditionRegistry = createConditionRegistry()

export function set(id, condition) {
  return conditionRegistry.set(id, condition)
}

export function clear(id) {
  return conditionRegistry.clear(id)
}

export function clearAll() {
  return conditionRegistry.clearAll()
}

export function useConditions(registry = conditionRegistry) {
  return useSyncExternalStore(registry.subscribe, registry.getSnapshot, registry.getSnapshot)
}

/**
 * Declarative self-clearing hook: registers `id` synchronously before paint
 * while `condition` has text, and clears `id` as soon as `condition` becomes
 * falsy or the caller unmounts. Action and dismiss callbacks are read through
 * refs so inline handlers stay stable.
 */
export function useCondition(id, condition, registry = conditionRegistry) {
  const actionRef = useRef(null)
  actionRef.current = typeof condition?.action?.onClick === 'function' ? condition.action.onClick : null
  const invokeRef = useRef(null)
  if (!invokeRef.current) {
    invokeRef.current = () => { actionRef.current?.() }
  }

  const dismissRef = useRef(null)
  dismissRef.current = condition?.dismissible === true && typeof condition?.onDismiss === 'function'
    ? condition.onDismiss
    : null
  const invokeDismissRef = useRef(null)
  if (!invokeDismissRef.current) {
    invokeDismissRef.current = () => { dismissRef.current?.() }
  }

  const text = typeof condition?.text === 'string' ? condition.text.trim() : ''
  const priority = Number.isFinite(Number(condition?.priority)) ? Number(condition.priority) : 0
  const actionLabel = actionRef.current && typeof condition?.action?.label === 'string'
    ? condition.action.label.trim()
    : ''
  const dismissible = condition?.dismissible === true
  const hasOnDismiss = dismissRef.current !== null

  useIsomorphicLayoutEffect(() => {
    if (!text) {
      registry.clear(id)
      return
    }
    registry.set(id, {
      text,
      priority,
      action: actionLabel ? { label: actionLabel, onClick: invokeRef.current } : null,
      dismissible,
      onDismiss: hasOnDismiss ? invokeDismissRef.current : null,
    })
  }, [id, text, priority, actionLabel, dismissible, hasOnDismiss, registry])

  useIsomorphicLayoutEffect(() => () => {
    registry.clear(id)
  }, [id, registry])
}

/**
 * Bridges browser online/offline state into the condition registry so offline
 * self-clears when connectivity returns.
 */
export function useOnlineCondition(registry = conditionRegistry) {
  const online = useOnline()
  useCondition(
    'offline',
    online
      ? null
      : {
          text: 'Offline. Leaf Automation reconnects on its own.',
          priority: CONDITION_PRIORITY.offline,
        },
    registry,
  )
  return online
}
