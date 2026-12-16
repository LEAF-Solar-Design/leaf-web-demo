import { serviceState, serviceScope, authorityStorage } from './serviceAuthSession.js'
import { readAuthClaims } from './hostAuthSession.js'

export const RECENT_PROJECTS_KEY = 'leaf.studio.recentProjects.v1'
export const RECENT_PROJECTS_LIMIT = 5
export const RECENT_PROJECTS_EVENT = 'leaf:recent-projects'

const validId = (id) => typeof id === 'string' && id.trim().length > 0
const idsOnly = (ids) => [...new Set(Array.isArray(ids) ? ids.filter(validId) : [])]
const projectIdOf = (project) => project?.project_id || project?.id
const normalize = (value) => ({
  recent: idsOnly(value?.recent).slice(0, RECENT_PROJECTS_LIMIT),
  pinned: idsOnly(value?.pinned),
})

export function recentProjectsKey(principal) {
  return validId(principal) ? `${RECENT_PROJECTS_KEY}.${encodeURIComponent(principal)}` : null
}

export function notifyRecentProjectsChanged() {
  if (typeof window !== 'undefined' && typeof window.Event === 'function') {
    window.dispatchEvent(new window.Event(RECENT_PROJECTS_EVENT))
  }
}

export function subscribeRecentProjects(listener) {
  if (typeof window === 'undefined' || typeof listener !== 'function') return () => {}
  const onStorage = (event) => {
    if (
      event.key === null ||
      event.key === 'leaf.jwt' ||
      event.key === 'leaf.org_id' ||
      event.key === RECENT_PROJECTS_KEY ||
      event.key.startsWith(`${RECENT_PROJECTS_KEY}.`)
    ) {
      listener()
    }
  }
  window.addEventListener('storage', onStorage)
  window.addEventListener(RECENT_PROJECTS_EVENT, listener)
  window.addEventListener('leaf:active-scope', listener)
  return () => {
    window.removeEventListener('storage', onStorage)
    window.removeEventListener(RECENT_PROJECTS_EVENT, listener)
    window.removeEventListener('leaf:active-scope', listener)
  }
}

// Claims scope browser preferences only; the server still owns authentication.
// Never use an opaque bearer as a key or persist the bearer itself.
export function readProjectPrincipal(storage, orgId) {
  const service = serviceState(storage)
  if (service.mode) {
    if (!validId(orgId)) return serviceScope(storage)
    const { identity } = service
    if (!identity || !validId(identity.sub)) return null
    return JSON.stringify([identity.iss || '', identity.sub, orgId.trim()])
  }
  try {
    const target = authorityStorage(storage)
    const claims = readAuthClaims(storage)
    if (!claims || !validId(claims.sub)) return null
    const iss = typeof claims.iss === 'string' ? claims.iss : ''
    let storedOrg = null
    try { storedOrg = target?.getItem('leaf.org_id') } catch { storedOrg = null }
    const resolvedOrg = validId(orgId)
      ? orgId.trim()
      : (validId(storedOrg) ? storedOrg.trim() : (validId(claims.org_id) ? claims.org_id.trim() : ''))
    return JSON.stringify([iss, claims.sub.trim(), resolvedOrg])
  } catch { return null }
}

export function readRecentProjects(principal, storage) {
  try {
    const key = recentProjectsKey(principal)
    if (!key) return normalize(null)
    const target = authorityStorage(storage)
    return normalize(JSON.parse(target?.getItem(key) || 'null'))
  } catch { return normalize(null) }
}

export function writeRecentProjects(principal, value, storage) {
  try {
    const key = recentProjectsKey(principal)
    if (!key) return false
    const target = authorityStorage(storage)
    if (!target) return false
    target.setItem(key, JSON.stringify(normalize(value)))
    notifyRecentProjectsChanged()
    return true
  } catch { return false }
}

export function clearRecentProjects(storage, { principal } = {}) {
  try {
    const target = authorityStorage(storage)
    if (!target) return false
    if (validId(principal)) {
      const key = recentProjectsKey(principal)
      if (key) target.removeItem(key)
      notifyRecentProjectsChanged()
      return true
    }
    const keys = []
    if (typeof target.key === 'function' && typeof target.length === 'number') {
      for (let index = 0; index < target.length; index += 1) {
        const key = target.key(index)
        if (key === RECENT_PROJECTS_KEY || key?.startsWith(`${RECENT_PROJECTS_KEY}.`)) {
          keys.push(key)
        }
      }
    }
    const activeKey = recentProjectsKey(readProjectPrincipal(storage))
    if (activeKey && !keys.includes(activeKey)) keys.push(activeKey)
    for (const key of keys) {
      try { target.removeItem(key) } catch { /* continue clearing other scopes */ }
    }
    notifyRecentProjectsChanged()
    return true
  } catch { return false }
}

export function addRecentProject(value, id) {
  const state = normalize(value)
  return validId(id) ? { ...state, recent: [id, ...state.recent.filter((item) => item !== id)].slice(0, RECENT_PROJECTS_LIMIT) } : state
}

export function togglePinnedProject(value, id) {
  const state = normalize(value)
  if (!validId(id)) return state
  return { ...state, pinned: state.pinned.includes(id) ? state.pinned.filter((item) => item !== id) : [...state.pinned, id] }
}

// Group and order projects locally for the signed-in user without mutating the
// shared project list or changing ordering for any other org member.
export function groupProjectsByPins(projects, history, principalId) {
  const list = Array.isArray(projects) ? projects : []
  if (!validId(principalId)) {
    return { pinned: [], recent: [], rest: [...list], ordered: [...list] }
  }
  const state = normalize(history)
  const byId = new Map()
  for (const project of list) {
    const id = projectIdOf(project)
    if (validId(id) && !byId.has(id)) byId.set(id, project)
  }
  const resolve = (ids) => ids.map((id) => byId.get(id)).filter(Boolean)
  const pinned = resolve(state.pinned)
  const pinnedIds = new Set(pinned.map(projectIdOf))
  const recent = resolve(state.recent).filter((project) => !pinnedIds.has(projectIdOf(project)))
  const historyIds = new Set([...pinned, ...recent].map(projectIdOf))
  const rest = list.filter((project) => !historyIds.has(projectIdOf(project)))
  return { pinned, recent, rest, ordered: [...pinned, ...recent, ...rest] }
}

export function orderProjectsWithPins(projects, history, principalId) {
  return groupProjectsByPins(projects, history, principalId).ordered
}
