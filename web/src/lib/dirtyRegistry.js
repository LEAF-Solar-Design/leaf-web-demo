/**
 * Bounded dirty-state registry for SAV-03 (leaving dirty work).
 *
 * Sources register `{ isDirty, save?, canSave?, keepDraft?, discard?, label? }`.
 * A `beforeunload` handler is attached to the target window only while at least
 * one registered source is dirty, and removed immediately when clean or when
 * the last dirty source unregisters.
 */

function safeBool(fn) {
  try {
    return Boolean(fn())
  } catch {
    return false
  }
}

function normalizeOutcome(result, fallbackError) {
  if (result === false) return { ok: false, error: fallbackError }
  if (result && typeof result === 'object' && result.ok === false) {
    return { ok: false, error: typeof result.error === 'string' && result.error ? result.error : fallbackError }
  }
  return { ok: true }
}

function sourceCanSave(source) {
  if (typeof source.save !== 'function') return false
  if (typeof source.canSave === 'function') return safeBool(source.canSave)
  return true
}

function sourceCanKeepDraft(source) {
  if (typeof source.keepDraft !== 'function') return false
  if (typeof source.canKeepDraft === 'function') return safeBool(source.canKeepDraft)
  return true
}

export function createDirtyRegistry({ target } = {}) {
  const sources = new Set()
  const subscribers = new Set()
  let unloadAttached = false
  let lastSnapshotKey = ''

  const resolveTarget = () => {
    if (target !== undefined) return target
    return typeof window !== 'undefined' ? window : null
  }

  const dirtySources = () => {
    const active = []
    for (const source of sources) {
      if (safeBool(source.isDirty)) active.push(source)
    }
    return active
  }

  const isDirty = () => {
    for (const source of sources) {
      if (safeBool(source.isDirty)) return true
    }
    return false
  }

  const capabilities = () => {
    const active = dirtySources()
    const dirty = active.length > 0
    const canSave = dirty && active.every(sourceCanSave)
    const canKeepDraft = dirty && active.every(sourceCanKeepDraft)
    const labels = active
      .map((source) => (typeof source.label === 'string' ? source.label.trim() : ''))
      .filter(Boolean)
    return Object.freeze({ dirty, canSave, canKeepDraft, labels: Object.freeze(labels) })
  }

  const detachUnload = () => {
    if (!unloadAttached) return
    const host = resolveTarget()
    host?.removeEventListener?.('beforeunload', onBeforeUnload)
    unloadAttached = false
  }

  const attachUnload = () => {
    if (unloadAttached) return
    const host = resolveTarget()
    if (!host?.addEventListener) return
    host.addEventListener('beforeunload', onBeforeUnload)
    unloadAttached = true
  }

  function onBeforeUnload(event) {
    if (!isDirty()) {
      detachUnload()
      return
    }
    if (event && typeof event.preventDefault === 'function') event.preventDefault()
    if (event && 'returnValue' in event) event.returnValue = ''
  }

  const sync = () => {
    const caps = capabilities()
    if (caps.dirty) attachUnload()
    else detachUnload()
    const key = `${caps.dirty}:${caps.canSave}:${caps.canKeepDraft}:${caps.labels.join('|')}`
    if (key !== lastSnapshotKey) {
      lastSnapshotKey = key
      for (const listener of subscribers) {
        try { listener(caps) } catch { /* subscriber errors must not break registry sync */ }
      }
    }
    return caps
  }

  const register = (source) => {
    if (!source || typeof source.isDirty !== 'function') {
      throw new TypeError('Dirty source must provide an isDirty() function.')
    }
    const entry = {
      id: typeof source.id === 'string' ? source.id : '',
      label: typeof source.label === 'string' ? source.label : '',
      isDirty: source.isDirty,
      canSave: typeof source.canSave === 'function' ? source.canSave : null,
      save: typeof source.save === 'function' ? source.save : null,
      canKeepDraft: typeof source.canKeepDraft === 'function' ? source.canKeepDraft : null,
      keepDraft: typeof source.keepDraft === 'function' ? source.keepDraft : null,
      discard: typeof source.discard === 'function' ? source.discard : null,
    }
    sources.add(entry)
    sync()
    let active = true
    return () => {
      if (!active) return
      active = false
      sources.delete(entry)
      sync()
    }
  }

  const saveAll = async () => {
    const active = dirtySources()
    if (active.length === 0) {
      sync()
      return { ok: true }
    }
    if (!active.every(sourceCanSave)) {
      sync()
      return { ok: false, error: 'These unsaved changes cannot be saved directly. Discard them or stay.' }
    }
    for (const source of active) {
      try {
        const outcome = normalizeOutcome(await source.save(), 'Could not save your changes.')
        if (!outcome.ok) {
          sync()
          return outcome
        }
      } catch (error) {
        sync()
        return { ok: false, error: String(error?.message || error || 'Could not save your changes.') }
      }
    }
    sync()
    return { ok: true }
  }

  const keepDraftAll = async () => {
    const active = dirtySources()
    if (active.length === 0) {
      sync()
      return { ok: true }
    }
    if (!active.every(sourceCanKeepDraft)) {
      sync()
      return { ok: false, error: 'Keeping a draft is not available for these changes.' }
    }
    for (const source of active) {
      try {
        const outcome = normalizeOutcome(await source.keepDraft(), 'Could not keep a draft of your changes.')
        if (!outcome.ok) {
          sync()
          return outcome
        }
      } catch (error) {
        sync()
        return { ok: false, error: String(error?.message || error || 'Could not keep a draft of your changes.') }
      }
    }
    sync()
    return { ok: true }
  }

  const discardAll = async () => {
    const active = dirtySources()
    for (const source of active) {
      if (typeof source.discard === 'function') {
        try { await source.discard() } catch { /* discard is best effort */ }
      }
    }
    sync()
    return { ok: true }
  }

  /**
   * Guard a leave action (project switch, sign-out). Never calls `ask` when clean.
   * When dirty, calls `ask(capabilities)` once and resolves according to the choice:
   * 'save', 'keep-draft', 'discard', or 'stay'.
   */
  const requestLeave = async ({ ask, proceed } = {}) => {
    const caps = sync()
    if (!caps.dirty) {
      const result = typeof proceed === 'function' ? await proceed() : undefined
      return { proceeded: true, choice: 'clean', result }
    }
    const choice = typeof ask === 'function' ? await ask(caps) : 'stay'
    if (choice === 'save') {
      const outcome = await saveAll()
      if (!outcome.ok) return { proceeded: false, choice: 'save', error: outcome.error }
      const result = typeof proceed === 'function' ? await proceed() : undefined
      return { proceeded: true, choice: 'save', result }
    }
    if (choice === 'keep-draft') {
      const outcome = await keepDraftAll()
      if (!outcome.ok) return { proceeded: false, choice: 'keep-draft', error: outcome.error }
      const result = typeof proceed === 'function' ? await proceed() : undefined
      return { proceeded: true, choice: 'keep-draft', result }
    }
    if (choice === 'discard') {
      await discardAll()
      const result = typeof proceed === 'function' ? await proceed() : undefined
      return { proceeded: true, choice: 'discard', result }
    }
    return { proceeded: false, choice: 'stay' }
  }

  const subscribe = (listener) => {
    if (typeof listener !== 'function') return () => {}
    subscribers.add(listener)
    return () => { subscribers.delete(listener) }
  }

  const destroy = () => {
    sources.clear()
    subscribers.clear()
    detachUnload()
    lastSnapshotKey = ''
  }

  return {
    register,
    notify: sync,
    sync,
    isDirty,
    dirtySources,
    capabilities,
    saveAll,
    keepDraftAll,
    discardAll,
    requestLeave,
    subscribe,
    destroy,
    get hasUnloadListener() { return unloadAttached },
  }
}

export const dirtyRegistry = createDirtyRegistry()
export default dirtyRegistry
