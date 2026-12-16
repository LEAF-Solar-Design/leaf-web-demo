// Cross-tab sign-out broadcast (ACC-01).
// Publishes sign-out over BroadcastChannel and mirrors to a dedicated
// localStorage signal key so tabs without BroadcastChannel still receive
// sign-out via the storage event. Each message carries a sender tab id and a
// unique event id so a tab never echoes its own broadcast and dual delivery
// triggers receivers at most once.

export const SIGNOUT_CHANNEL_NAME = 'leaf.auth.signout.v1'
export const SIGNOUT_STORAGE_KEY = 'leaf.auth.signout.v1'

const MSG_TYPE = 'leaf.auth.signout'
const MAX_SEEN_IDS = 32
const VALID_SCOPES = new Set(['human', 'service', 'host'])

function normalizePrincipal(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed ? trimmed : null
}

function createId() {
  try {
    if (typeof globalThis.crypto?.randomUUID === 'function') return globalThis.crypto.randomUUID()
  } catch { /* fall back */ }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

function defaultStorage() {
  try { return globalThis.localStorage ?? null } catch { return null }
}

function defaultBroadcastChannel() {
  try { return typeof globalThis.BroadcastChannel === 'function' ? globalThis.BroadcastChannel : null } catch { return null }
}

export function createSignOutBroadcast({
  channelName = SIGNOUT_CHANNEL_NAME,
  storageKey = SIGNOUT_STORAGE_KEY,
  BroadcastChannelImpl,
  win,
  storage,
  tabId = createId(),
  now = () => Date.now(),
} = {}) {
  const listeners = new Set()
  const seenIds = new Set()
  let channel = null
  let storageBound = false
  let boundWin = null

  const resolveChannelImpl = () => (BroadcastChannelImpl !== undefined ? BroadcastChannelImpl : defaultBroadcastChannel())
  const resolveWin = () => (win !== undefined ? win : (typeof window !== 'undefined' ? window : null))
  const resolveStorage = () => (storage !== undefined ? storage : defaultStorage())

  const remember = (id) => {
    if (seenIds.has(id)) return false
    seenIds.add(id)
    if (seenIds.size > MAX_SEEN_IDS) {
      const oldest = seenIds.values().next().value
      if (oldest !== undefined) seenIds.delete(oldest)
    }
    return true
  }

  const receive = (payload) => {
    if (!payload || typeof payload !== 'object') return
    if (payload.type !== MSG_TYPE) return
    if (typeof payload.id !== 'string' || !payload.id) return
    if (!VALID_SCOPES.has(payload.scope)) return
    if (payload.principal !== null && typeof payload.principal !== 'string') return
    if (typeof payload.at !== 'number' || !Number.isFinite(payload.at)) return
    if (payload.sender === tabId) return
    if (!remember(payload.id)) return
    const normalized = {
      ...payload,
      principal: normalizePrincipal(payload.principal),
    }
    for (const listener of [...listeners]) {
      try { listener(normalized) } catch { /* observer cannot block sibling cleanup */ }
    }
  }

  const onMessage = (event) => {
    receive(event?.data)
  }

  const onStorage = (event) => {
    if (!event || event.key !== storageKey || !event.newValue) return
    try {
      receive(JSON.parse(event.newValue))
    } catch { /* ignore malformed storage payload */ }
  }

  const ensureSubscribed = () => {
    const ChannelImpl = resolveChannelImpl()
    if (!channel && typeof ChannelImpl === 'function') {
      try {
        channel = new ChannelImpl(channelName)
        if (typeof channel.addEventListener === 'function') channel.addEventListener('message', onMessage)
        else channel.onmessage = onMessage
      } catch {
        channel = null
      }
    }
    const targetWin = resolveWin()
    if (!storageBound && targetWin && typeof targetWin.addEventListener === 'function') {
      try {
        targetWin.addEventListener('storage', onStorage)
        storageBound = true
        boundWin = targetWin
      } catch { /* storage listener unavailable */ }
    }
  }

  const teardownIfIdle = () => {
    if (listeners.size > 0) return
    if (channel) {
      try {
        if (typeof channel.removeEventListener === 'function') channel.removeEventListener('message', onMessage)
        else channel.onmessage = null
        channel.close?.()
      } catch { /* best-effort close */ }
      channel = null
    }
    if (storageBound && boundWin && typeof boundWin.removeEventListener === 'function') {
      try { boundWin.removeEventListener('storage', onStorage) } catch { /* best-effort */ }
    }
    storageBound = false
    boundWin = null
  }

  const publish = (detail = {}) => {
    const scope = VALID_SCOPES.has(detail?.scope) ? detail.scope : null
    if (!scope) return null
    const payload = {
      type: MSG_TYPE,
      id: createId(),
      sender: tabId,
      at: now(),
      scope,
      principal: normalizePrincipal(detail?.principal),
    }
    remember(payload.id)
    if (channel) {
      try { channel.postMessage(payload) } catch { /* fall through to storage fallback */ }
    } else {
      const ChannelImpl = resolveChannelImpl()
      if (typeof ChannelImpl === 'function') {
        try {
          const temp = new ChannelImpl(channelName)
          temp.postMessage(payload)
          const timer = setTimeout(() => { try { temp.close?.() } catch { /* ignore */ } }, 50)
          timer?.unref?.()
        } catch { /* fall through to storage fallback */ }
      }
    }
    const targetStorage = resolveStorage()
    if (targetStorage) {
      try {
        targetStorage.setItem(storageKey, JSON.stringify(payload))
      } catch { /* storage unavailable */ }
    }
    return payload
  }

  const subscribe = (listener) => {
    if (typeof listener !== 'function') return () => {}
    listeners.add(listener)
    ensureSubscribed()
    return () => {
      listeners.delete(listener)
      teardownIfIdle()
    }
  }

  return { publish, subscribe, tabId }
}
