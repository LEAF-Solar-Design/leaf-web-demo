import { readAuthClaims } from './hostAuthSession.js'
import { authorityStorage, serviceState } from './serviceAuthSession.js'

// Per-user preference storage for Full Studio's first-run coach (HLP-02) and
// feature announcements (HLP-05). Mirrors editingStylePreference.js and
// composerDraft.js: keys partition by issuer + subject (never a bearer token),
// and every storage call is wrapped so private mode or SSR fails safely.

export const STUDIO_COACH_PREFIX = 'leaf.studio.coach.v1:'
export const ANNOUNCED_FEATURES_PREFIX = 'leaf.studio.announcedFeatures.v1:'
export const COACH_STATUSES = Object.freeze(['pending', 'skipped', 'completed'])
const MAX_ANNOUNCED_FEATURES = 200

function targetStorage(storage) {
  if (storage !== undefined) return storage
  try {
    return authorityStorage() || globalThis.localStorage || null
  } catch {
    return null
  }
}

function validScope(scope) {
  return typeof scope === 'string' && scope.trim().length > 0 && scope !== 'guest'
}

/**
 * Resolves a stable per-user scope string (`account:["iss","sub"]`).
 * Returns null when no signed-in user identity is available.
 */
export function resolveHelpUserScope(explicitScope = null, storage) {
  if (validScope(explicitScope)) return explicitScope.trim()
  const store = targetStorage(storage)
  const service = serviceState(store)
  if (service.mode) {
    const id = service.identity
    if (typeof id?.sub === 'string' && id.sub.trim()) {
      return `account:${JSON.stringify([typeof id.iss === 'string' ? id.iss : '', id.sub.trim()])}`
    }
    return null
  }
  const claims = readAuthClaims(store)
  if (typeof claims?.sub === 'string' && claims.sub.trim()) {
    return `account:${JSON.stringify([typeof claims.iss === 'string' ? claims.iss : '', claims.sub.trim()])}`
  }
  return null
}

export function coachPreferenceKey(userScope) {
  return validScope(userScope) ? `${STUDIO_COACH_PREFIX}${encodeURIComponent(userScope.trim())}` : null
}

export function readCoachStatus(userScope, storage) {
  try {
    const key = coachPreferenceKey(userScope)
    const store = targetStorage(storage)
    if (!key || !store) return 'pending'
    const raw = store.getItem(key)
    return raw === 'skipped' || raw === 'completed' ? raw : 'pending'
  } catch {
    return 'pending'
  }
}

export function isCoachDismissed(userScope, storage) {
  const status = readCoachStatus(userScope, storage)
  return status === 'skipped' || status === 'completed'
}

export function writeCoachStatus(userScope, status, storage) {
  if (status !== 'skipped' && status !== 'completed') return false
  try {
    const key = coachPreferenceKey(userScope)
    const store = targetStorage(storage)
    if (!key || !store) return false
    store.setItem(key, status)
    return true
  } catch {
    return false
  }
}

export function announcedFeaturesKey(userScope) {
  return validScope(userScope) ? `${ANNOUNCED_FEATURES_PREFIX}${encodeURIComponent(userScope.trim())}` : null
}

function normalizeFeatureIds(value) {
  if (!Array.isArray(value)) return []
  const out = []
  const seen = new Set()
  for (const item of value) {
    if (typeof item !== 'string') continue
    const id = item.trim()
    if (!id || id.length > 128 || seen.has(id)) continue
    seen.add(id)
    out.push(id)
    if (out.length >= MAX_ANNOUNCED_FEATURES) break
  }
  return out
}

export function readAnnouncedFeatures(userScope, storage) {
  try {
    const key = announcedFeaturesKey(userScope)
    const store = targetStorage(storage)
    if (!key || !store) return []
    const raw = store.getItem(key)
    if (!raw || raw.length > 16384) return []
    return normalizeFeatureIds(JSON.parse(raw))
  } catch {
    return []
  }
}

export function hasAnnouncedFeature(userScope, featureId, storage) {
  if (typeof featureId !== 'string' || !featureId.trim()) return false
  return readAnnouncedFeatures(userScope, storage).includes(featureId.trim())
}

export function markFeatureAnnounced(userScope, featureId, storage) {
  if (typeof featureId !== 'string' || !featureId.trim()) return false
  const id = featureId.trim()
  try {
    const key = announcedFeaturesKey(userScope)
    const store = targetStorage(storage)
    if (!key || !store) return false
    const existing = readAnnouncedFeatures(userScope, store)
    if (existing.includes(id)) return false
    const next = [id, ...existing].slice(0, MAX_ANNOUNCED_FEATURES)
    store.setItem(key, JSON.stringify(next))
    return true
  } catch {
    return false
  }
}
