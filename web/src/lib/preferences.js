// Standard SET-02: one versioned, account-scoped user preferences store.
//
// Every user preference in Full Studio lives under one schema-versioned record:
// account records keyed by user id plus org id (derived from the active auth
// scope), and one device-level record (leaf.preferences.v1:device) when signed
// out. When an account record is created for the first time on this device, it
// is seeded from the device record and then from any remaining legacy keys.
// Legacy keys are never deleted until copied into both the device record and,
// when signed in, the account record. Each record is loaded once per scope into
// a memory cache; reads and subscribers serve from the cache, and set() updates
// the cache and writes through once. Sign-out removes only the signing-out
// account's in-memory cache via subscribeBeforeLogout in auth.js, leaving
// stored records on this device intact (preferences follow the account on this
// device; no server persistence).
//
// Only allow-listed preference keys with strict scalar/bounded schemas are
// accepted. Secrets, tokens, emails, and drawing content are never stored here.

import { readActiveScope, subscribeActiveScope } from '../auth/activeScope.js'
import { subscribeBeforeLogout, subscribeTokenStored } from '../auth.js'
import { authorityStorage, serviceState } from './serviceAuthSession.js'

export const PREFERENCES_SCHEMA_VERSION = 1
export const PREFERENCES_STORAGE_PREFIX = 'leaf.preferences.v1:'
export const DEVICE_PREFERENCES_SCOPE = 'device'
export const DEVICE_PREFERENCES_STORAGE_KEY = `${PREFERENCES_STORAGE_PREFIX}${DEVICE_PREFERENCES_SCOPE}`

const LISTENER_MAX = 64

const MAX_PANEL_PX = 10000
const AUTHORING_GUIDE_STEPS = 5

const LEGACY_LOCAL_KEYS = Object.freeze({
  singleKeyShortcuts: 'leaf.singleKeyShortcuts',
  cadMousePreset: 'leaf.cadMousePreset',
  boardTheme: 'leaf.boardTheme',
  studioTheme: 'leaf.studioTheme',
  navExpanded: 'leaf.studio.navExpanded.v1',
  chatPanelSize: 'leaf.chatPanelSize',
  canvasFocus: 'leaf.canvasFocus',
  authoringGuide: 'leaf.studioAuthoringGuide.v1',
  localCadConnect: 'leaf.localCad.connect',
})

const LEGACY_GUEST_KEYS = Object.freeze([
  'leaf.chatPanelSize:guest',
  'leaf.canvasFocus:guest',
])

function normalizeBoolean(value) {
  return typeof value === 'boolean' ? value : undefined
}

function normalizeEnum(allowed) {
  return (value) => (typeof value === 'string' && allowed.includes(value) ? value : undefined)
}

function normalizePanelDimension(value) {
  if (value === null || value === undefined) return null
  if (typeof value !== 'number' && typeof value !== 'string') return undefined
  if (typeof value === 'string' && !value.trim()) return null
  const numeric = Number(value)
  if (!Number.isFinite(numeric) || numeric <= 0 || numeric > MAX_PANEL_PX) return undefined
  return Math.round(numeric)
}

function normalizeChatPanelSize(value) {
  if (value === null) return { width: null, height: null }
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined
  const width = normalizePanelDimension(value.width)
  const height = normalizePanelDimension(value.height)
  if (width === undefined || height === undefined) return undefined
  return { width, height }
}

function normalizeAuthoringGuide(value) {
  if (value === null) return null
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined
  const step = Number.isInteger(value.step)
    ? Math.min(AUTHORING_GUIDE_STEPS, Math.max(1, value.step))
    : undefined
  if (step === undefined || typeof value.collapsed !== 'boolean') return undefined
  const rawCompleted = Array.isArray(value.completed) ? value.completed : []
  const completed = [...new Set(rawCompleted.filter(
    (item) => Number.isInteger(item) && item >= 1 && item <= AUTHORING_GUIDE_STEPS,
  ))]
  return { step, collapsed: value.collapsed, completed }
}

function clonePreferenceValue(key, value) {
  if (key === 'chatPanelSize') {
    return { width: value?.width ?? null, height: value?.height ?? null }
  }
  if (key === 'authoringGuide') {
    return value ? { step: value.step, collapsed: value.collapsed, completed: [...value.completed] } : null
  }
  return value
}

function equalPreferenceValue(key, a, b) {
  if (key === 'chatPanelSize') {
    return (a?.width ?? null) === (b?.width ?? null) && (a?.height ?? null) === (b?.height ?? null)
  }
  if (key === 'authoringGuide') {
    if (a === b) return true
    if (!a || !b) return false
    return a.step === b.step
      && a.collapsed === b.collapsed
      && a.completed.length === b.completed.length
      && a.completed.every((step, index) => step === b.completed[index])
  }
  return a === b
}

const PREFERENCE_SCHEMA = Object.freeze({
  singleKeyShortcuts: Object.freeze({
    defaultValue: true,
    normalize: normalizeBoolean,
    parseLegacy: (raw) => (raw === 'off' ? false : raw === 'on' ? true : undefined),
  }),
  cadMousePreset: Object.freeze({
    defaultValue: 'autocad',
    normalize: normalizeEnum(['autocad', 'classic']),
    parseLegacy: (raw) => (raw === 'autocad' || raw === 'classic' ? raw : undefined),
  }),
  boardTheme: Object.freeze({
    defaultValue: 'dark',
    normalize: normalizeEnum(['dark', 'light']),
    parseLegacy: (raw) => (raw === 'light' || raw === 'dark' ? raw : undefined),
  }),
  studioTheme: Object.freeze({
    defaultValue: 'dark',
    normalize: normalizeEnum(['dark', 'paper']),
    parseLegacy: (raw) => (raw === 'paper' || raw === 'dark' ? raw : undefined),
  }),
  navExpanded: Object.freeze({
    defaultValue: false,
    normalize: normalizeBoolean,
    parseLegacy: (raw) => (raw === '1' ? true : raw === '0' ? false : undefined),
  }),
  editingStyle: Object.freeze({
    defaultValue: 'sidebar',
    normalize: normalizeEnum(['sidebar', 'environment']),
    parseLegacy: (raw) => (raw === 'environment' || raw === 'sidebar' ? raw : undefined),
  }),
  chatPanelSize: Object.freeze({
    defaultValue: Object.freeze({ width: null, height: null }),
    normalize: normalizeChatPanelSize,
    parseLegacy: (raw) => {
      if (typeof raw !== 'string' || !raw || raw.length > 512) return undefined
      try {
        const parsed = JSON.parse(raw)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return undefined
        const width = parsed.width != null && Number.isFinite(Number(parsed.width)) ? Math.round(Number(parsed.width)) : null
        const height = parsed.height != null && Number.isFinite(Number(parsed.height)) ? Math.round(Number(parsed.height)) : null
        if (width === null && height === null) return undefined
        return normalizeChatPanelSize({ width, height })
      } catch {
        return undefined
      }
    },
  }),
  canvasFocus: Object.freeze({
    defaultValue: false,
    normalize: normalizeBoolean,
    parseLegacy: (raw) => (raw === 'on' ? true : raw === 'off' ? false : undefined),
  }),
  authoringGuide: Object.freeze({
    defaultValue: null,
    normalize: normalizeAuthoringGuide,
    parseLegacy: (raw) => {
      if (typeof raw !== 'string' || !raw || raw.length > 2048) return undefined
      try {
        const parsed = JSON.parse(raw)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return undefined
        const step = Number.isInteger(parsed.step) ? Math.min(AUTHORING_GUIDE_STEPS, Math.max(1, parsed.step)) : 1
        const completed = Array.isArray(parsed.completed)
          ? [...new Set(parsed.completed.filter((s) => Number.isInteger(s) && s >= 1 && s <= AUTHORING_GUIDE_STEPS))]
          : []
        return normalizeAuthoringGuide({ step, collapsed: parsed.collapsed === true, completed })
      } catch {
        return undefined
      }
    },
  }),
  localCadConnect: Object.freeze({
    defaultValue: false,
    normalize: normalizeBoolean,
    parseLegacy: (raw) => (raw === '1' ? true : raw === '0' ? false : undefined),
  }),
})

export const PREFERENCE_KEYS = Object.freeze(Object.keys(PREFERENCE_SCHEMA))

export const PREFERENCE_DEFAULTS = Object.freeze(
  Object.fromEntries(PREFERENCE_KEYS.map((key) => [key, PREFERENCE_SCHEMA[key].defaultValue])),
)

// Per-storage in-memory cache:
// WeakMap<storageObject, { records: Map<string, { prefs: Object, migratedHints: Set<string>, persisted: boolean }>, lastAccountScope: string | null }>
const storageCaches = new WeakMap()

const listeners = new Set()
let notifyingDefaultScope

function notifySubscribers(resolvedScope, event = {}) {
  const reason = event.reason || 'scope'
  const changedKey = event.key ?? null
  const changedKeys = event.keys ?? null
  const payload = Object.freeze({ reason, key: changedKey, scope: resolvedScope })
  const previous = notifyingDefaultScope
  notifyingDefaultScope = resolvedScope
  try {
    for (const entry of Array.from(listeners)) {
      if (entry.key !== null) {
        if (changedKey !== null) {
          if (entry.key !== changedKey) continue
        } else if (changedKeys !== null) {
          if (!changedKeys.has(entry.key)) continue
        }
      }
      try { entry.fn(payload) } catch { /* a subscriber cannot break preference writes */ }
    }
  } finally {
    notifyingDefaultScope = previous
  }
}

function defaultTargetStorage() {
  try { return authorityStorage() } catch { return null }
}

function defaultTabStorage() {
  try { return globalThis.sessionStorage || null } catch { return null }
}

function resolveStorages(options = {}) {
  const customStorage = options.storage !== undefined
  const target = customStorage ? options.storage : defaultTargetStorage()
  return { target, isDefault: !customStorage }
}

function resolveCacheContext(target, isDefault, scope) {
  if (!target || typeof target !== 'object') return null
  let cacheOwner = target
  let cacheKey = scope
  if (isDefault) {
    const service = serviceState()
    if (service.mode) {
      const tab = defaultTabStorage()
      cacheOwner = tab || target
      const id = service.identity
      const serviceNs = id
        ? `service:${JSON.stringify([id.iss, id.sub, id.org_id || '', id.tenant_id])}`
        : `service:unverified:${service.authority}`
      cacheKey = `${serviceNs}:${scope}`
    }
  }
  let bucket = storageCaches.get(cacheOwner)
  if (!bucket) {
    bucket = { records: new Map(), lastAccountScope: null }
    storageCaches.set(cacheOwner, bucket)
  }
  return { bucket, cacheKey }
}

export function readPreferencesScope(storage, options = {}) {
  if (typeof options.userId === 'string' && options.userId.trim()) {
    const iss = typeof options.issuer === 'string' ? options.issuer : ''
    const org = typeof options.orgId === 'string' ? options.orgId : ''
    return JSON.stringify([iss, options.userId.trim(), org])
  }
  if (typeof options.scope === 'string' && options.scope.trim()) {
    return options.scope.trim()
  }
  return readActiveScope(storage)
}

function resolveRecordScope(storage, options = {}) {
  if (typeof options.userId === 'string' && options.userId.trim()) {
    const iss = typeof options.issuer === 'string' ? options.issuer : ''
    const org = typeof options.orgId === 'string' ? options.orgId : ''
    return JSON.stringify([iss, options.userId.trim(), org])
  }
  if (typeof options.scope === 'string' && options.scope.trim()) {
    return options.scope.trim()
  }
  if (storage === undefined && notifyingDefaultScope !== undefined) {
    return notifyingDefaultScope
  }
  return readActiveScope(storage) || DEVICE_PREFERENCES_SCOPE
}

export function preferencesStorageKey(scope) {
  if (typeof scope !== 'string' || !scope.trim()) return null
  if (scope === DEVICE_PREFERENCES_SCOPE) return DEVICE_PREFERENCES_STORAGE_KEY
  return `${PREFERENCES_STORAGE_PREFIX}${encodeURIComponent(scope)}`
}

function parseScopeTuple(scope) {
  try {
    const tuple = JSON.parse(scope)
    if (Array.isArray(tuple) && tuple.length >= 2 && typeof tuple[1] === 'string' && tuple[1].trim()) {
      return {
        iss: typeof tuple[0] === 'string' ? tuple[0] : '',
        sub: tuple[1],
        org: typeof tuple[2] === 'string' ? tuple[2] : '',
      }
    }
  } catch { /* non-tuple custom scope */ }
  return null
}

function legacyAccountScopesFor(scope, storage, hint) {
  if (scope === DEVICE_PREFERENCES_SCOPE) return []
  const scopes = []
  const add = (value) => {
    if (typeof value === 'string' && value.trim() && !scopes.includes(value.trim())) {
      scopes.push(value.trim())
    }
  }
  if (typeof hint === 'string' && hint.startsWith('account:')) add(hint)
  const service = serviceState(storage)
  if (service.mode && service.identity) {
    const id = service.identity
    add(`account:${JSON.stringify([id.iss, id.sub, id.org_id || '', id.tenant_id])}`)
  }
  const parsed = parseScopeTuple(scope)
  if (parsed?.iss && parsed?.sub) {
    add(`account:${JSON.stringify([parsed.iss, parsed.sub])}`)
  }
  return scopes
}

function legacyKeySpecs(scope, accountScopes) {
  const isDevice = scope === DEVICE_PREFERENCES_SCOPE
  return {
    singleKeyShortcuts: [{ kind: 'shared', key: LEGACY_LOCAL_KEYS.singleKeyShortcuts }],
    cadMousePreset: [{ kind: 'shared', key: LEGACY_LOCAL_KEYS.cadMousePreset }],
    boardTheme: [{ kind: 'shared', key: LEGACY_LOCAL_KEYS.boardTheme }],
    studioTheme: [{ kind: 'shared', key: LEGACY_LOCAL_KEYS.studioTheme }],
    navExpanded: [{ kind: 'shared', key: LEGACY_LOCAL_KEYS.navExpanded }],
    localCadConnect: [{ kind: 'shared', key: LEGACY_LOCAL_KEYS.localCadConnect }],
    authoringGuide: [{ kind: 'shared', key: LEGACY_LOCAL_KEYS.authoringGuide }],
    editingStyle: accountScopes.map((item) => ({
      kind: 'account',
      key: `leaf.editingStyle.v1:${encodeURIComponent(item)}`,
    })),
    chatPanelSize: [
      ...(isDevice
        ? [{ kind: 'guest', key: 'leaf.chatPanelSize:guest' }]
        : accountScopes.map((item) => ({ kind: 'account', key: `leaf.chatPanelSize:${item}` }))),
      { kind: 'shared', key: LEGACY_LOCAL_KEYS.chatPanelSize },
    ],
    canvasFocus: [
      ...(isDevice
        ? [{ kind: 'guest', key: 'leaf.canvasFocus:guest' }]
        : accountScopes.map((item) => ({ kind: 'account', key: `leaf.canvasFocus:${item}` }))),
      { kind: 'shared', key: LEGACY_LOCAL_KEYS.canvasFocus },
    ],
  }
}

function sanitizePreferencesObject(raw) {
  const clean = Object.create(null)
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return clean
  for (const key of PREFERENCE_KEYS) {
    if (!Object.prototype.hasOwnProperty.call(raw, key)) continue
    const normalized = PREFERENCE_SCHEMA[key].normalize(raw[key])
    if (normalized !== undefined) clean[key] = normalized
  }
  return clean
}

function migrateEnvelope(parsed) {
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { version: PREFERENCES_SCHEMA_VERSION, preferences: Object.create(null), needsSave: false }
  }
  if (typeof parsed.version === 'number' && Number.isInteger(parsed.version) && parsed.version >= 1) {
    return {
      version: PREFERENCES_SCHEMA_VERSION,
      preferences: sanitizePreferencesObject(parsed.preferences),
      needsSave: parsed.version < PREFERENCES_SCHEMA_VERSION,
    }
  }
  // Tolerate an unversioned flat object by upgrading it into schema v1.
  return {
    version: PREFERENCES_SCHEMA_VERSION,
    preferences: sanitizePreferencesObject(parsed),
    needsSave: true,
  }
}

function writeEnvelope(target, storeKey, preferences) {
  const compact = Object.create(null)
  for (const key of PREFERENCE_KEYS) {
    if (!Object.prototype.hasOwnProperty.call(preferences, key)) continue
    const value = preferences[key]
    if (!equalPreferenceValue(key, value, PREFERENCE_SCHEMA[key].defaultValue)) {
      compact[key] = value
    }
  }
  const serialized = JSON.stringify({
    version: PREFERENCES_SCHEMA_VERSION,
    preferences: compact,
  })
  target.setItem(storeKey, serialized)
}

function safeGetItem(store, key) {
  try { return store?.getItem?.(key) ?? null } catch { return null }
}

function safeRemoveItem(store, key) {
  try { store?.removeItem?.(key) } catch { /* best effort cleanup */ }
}

function migrateAccountHint(target, storeKey, prefs, accountScope, deferWrite) {
  const hintSpecs = {
    editingStyle: `leaf.editingStyle.v1:${encodeURIComponent(accountScope)}`,
    chatPanelSize: `leaf.chatPanelSize:${accountScope}`,
    canvasFocus: `leaf.canvasFocus:${accountScope}`,
  }
  const toDelete = []
  let migratedAny = false
  for (const [prefKey, legacyKey] of Object.entries(hintSpecs)) {
    const raw = safeGetItem(target, legacyKey)
    if (raw === null) continue
    toDelete.push(legacyKey)
    if (!Object.prototype.hasOwnProperty.call(prefs, prefKey)) {
      const parsed = PREFERENCE_SCHEMA[prefKey].parseLegacy(raw)
      if (parsed !== undefined) {
        prefs[prefKey] = parsed
        migratedAny = true
      }
    }
  }
  if (deferWrite) return toDelete
  if (migratedAny) {
    try {
      writeEnvelope(target, storeKey, prefs)
      for (const key of toDelete) safeRemoveItem(target, key)
    } catch {
      // Keep migrated values in memory and leave legacy keys until persistence succeeds.
    }
  } else if (toDelete.length > 0) {
    for (const key of toDelete) safeRemoveItem(target, key)
  }
  return []
}

function hasAnyDeviceLegacyKey(target) {
  return Object.values(LEGACY_LOCAL_KEYS).some((k) => safeGetItem(target, k) !== null)
    || LEGACY_GUEST_KEYS.some((k) => safeGetItem(target, k) !== null)
}

function ensureDeviceLoaded(target, isDefault) {
  let deviceLoaded = loadScopedPreferences(target, DEVICE_PREFERENCES_SCOPE, undefined, isDefault)
  if (deviceLoaded && !deviceLoaded.entry.storedOnDisk && hasAnyDeviceLegacyKey(target)) {
    deviceLoaded.ctx.bucket.records.delete(deviceLoaded.ctx.cacheKey)
    deviceLoaded = loadScopedPreferences(target, DEVICE_PREFERENCES_SCOPE, undefined, isDefault)
  }
  return deviceLoaded
}

function loadScopedPreferences(target, scope, hint, isDefault, { deferWrite = false } = {}) {
  const storeKey = preferencesStorageKey(scope)
  if (!target || typeof target.getItem !== 'function' || !storeKey) return null
  const ctx = resolveCacheContext(target, isDefault, scope)
  if (!ctx) return null

  const normalizedHint = typeof hint === 'string' && hint.startsWith('account:') ? hint.trim() : null
  const cached = ctx.bucket.records.get(ctx.cacheKey)
  if (cached) {
    if (scope !== DEVICE_PREFERENCES_SCOPE) ctx.bucket.lastAccountScope = scope
    if (scope !== DEVICE_PREFERENCES_SCOPE && normalizedHint && !cached.migratedHints.has(normalizedHint)) {
      const pendingDeletes = migrateAccountHint(target, storeKey, cached.prefs, normalizedHint, deferWrite)
      cached.migratedHints.add(normalizedHint)
      return { ctx, storeKey, entry: cached, pendingDeletes }
    }
    return { ctx, storeKey, entry: cached, pendingDeletes: [] }
  }

  // Load the versioned record once per scope; let storage errors throw so a
  // blocked storage is never cached.
  const rawEnvelope = target.getItem(storeKey)
  const hasStoredRecord = typeof rawEnvelope === 'string' && rawEnvelope.length > 0
  let prefs = Object.create(null)
  let needsSave = false

  if (hasStoredRecord) {
    try {
      const migrated = migrateEnvelope(JSON.parse(rawEnvelope))
      prefs = migrated.preferences
      needsSave = migrated.needsSave
    } catch {
      prefs = Object.create(null)
    }
  }

  const isDevice = scope === DEVICE_PREFERENCES_SCOPE
  const accountScopes = legacyAccountScopesFor(scope, target, hint)
  const specs = legacyKeySpecs(scope, accountScopes)
  const toDelete = []
  let migratedAny = false
  let sawLegacy = false
  let seededFromDevice = false
  let storedOnDisk = hasStoredRecord
  let persisted = hasStoredRecord && !needsSave

  if (isDevice) {
    // Device record: migrate legacy keys on first creation, and keep them until
    // an account record has also copied them.
    if (!hasStoredRecord) {
      for (const prefKey of PREFERENCE_KEYS) {
        const schema = PREFERENCE_SCHEMA[prefKey]
        let adopted = Object.prototype.hasOwnProperty.call(prefs, prefKey)
        for (const spec of specs[prefKey]) {
          const raw = safeGetItem(target, spec.key)
          if (raw === null) continue
          sawLegacy = true
          if (!adopted) {
            const parsed = schema.parseLegacy(raw)
            if (parsed !== undefined) {
              prefs[prefKey] = parsed
              adopted = true
              migratedAny = true
            }
          }
        }
      }
    }
  } else {
    // Account record: ensure the device record has migrated shared legacy keys
    // first, seed a first-time account record from the device record, then adopt
    // any remaining legacy keys. Never delete a legacy key until it has been
    // copied into both the device record and this account record.
    let deviceLoaded = null
    try {
      deviceLoaded = ensureDeviceLoaded(target, isDefault)
    } catch {
      deviceLoaded = null
    }
    const devicePersisted = Boolean(deviceLoaded?.entry?.persisted && deviceLoaded?.entry?.storedOnDisk)

    if (!hasStoredRecord && deviceLoaded) {
      for (const prefKey of PREFERENCE_KEYS) {
        if (Object.prototype.hasOwnProperty.call(deviceLoaded.entry.prefs, prefKey)) {
          prefs[prefKey] = clonePreferenceValue(prefKey, deviceLoaded.entry.prefs[prefKey])
          seededFromDevice = true
        }
      }
    }

    for (const prefKey of PREFERENCE_KEYS) {
      const schema = PREFERENCE_SCHEMA[prefKey]
      const alreadyInStoredAccount = hasStoredRecord && Object.prototype.hasOwnProperty.call(prefs, prefKey)
      let adoptedAccount = alreadyInStoredAccount
      let adoptedAny = Object.prototype.hasOwnProperty.call(prefs, prefKey)
      for (const spec of specs[prefKey]) {
        const raw = safeGetItem(target, spec.key)
        if (raw === null) continue
        sawLegacy = true
        if (spec.kind === 'account') {
          toDelete.push(spec.key)
          if (!adoptedAccount) {
            const parsed = schema.parseLegacy(raw)
            if (parsed !== undefined) {
              prefs[prefKey] = parsed
              adoptedAccount = true
              adoptedAny = true
              migratedAny = true
            }
          }
        } else {
          if (devicePersisted) toDelete.push(spec.key)
          if (!adoptedAny) {
            const parsed = schema.parseLegacy(raw)
            if (parsed !== undefined) {
              prefs[prefKey] = parsed
              adoptedAny = true
              migratedAny = true
            }
          }
        }
      }
    }

    if (devicePersisted) {
      for (const guestKey of LEGACY_GUEST_KEYS) {
        if (safeGetItem(target, guestKey) !== null) {
          sawLegacy = true
          toDelete.push(guestKey)
        }
      }
    }
  }

  let pendingDeletes = []
  const shouldWrite = seededFromDevice || migratedAny || needsSave || (sawLegacy && !hasStoredRecord)
  if (deferWrite) {
    pendingDeletes = toDelete
  } else if (shouldWrite) {
    try {
      writeEnvelope(target, storeKey, prefs)
      storedOnDisk = true
      persisted = true
      for (const key of toDelete) safeRemoveItem(target, key)
    } catch {
      // Storage write failed; keep migrated values in memory and do not delete
      // legacy keys before persistence succeeds.
      persisted = false
    }
  } else if (toDelete.length > 0 && persisted) {
    // Legacy keys existed only with invalid values or values already superseded
    // by both persisted versioned records; delete them once so they do not linger.
    for (const key of toDelete) safeRemoveItem(target, key)
  } else if (!sawLegacy && !hasStoredRecord) {
    persisted = true
  }

  const entry = {
    prefs,
    migratedHints: new Set(accountScopes),
    persisted,
    storedOnDisk,
  }
  ctx.bucket.records.set(ctx.cacheKey, entry)
  if (scope !== DEVICE_PREFERENCES_SCOPE) ctx.bucket.lastAccountScope = scope
  return { ctx, storeKey, entry, pendingDeletes }
}

export function get(key, options = {}) {
  if (!Object.prototype.hasOwnProperty.call(PREFERENCE_SCHEMA, key)) return undefined
  const schema = PREFERENCE_SCHEMA[key]
  try {
    const { target, isDefault } = resolveStorages(options)
    if (!target || typeof target.getItem !== 'function') return clonePreferenceValue(key, schema.defaultValue)
    const scope = resolveRecordScope(options.storage, options)
    const loaded = loadScopedPreferences(target, scope, options.legacyAccountScope, isDefault)
    if (!loaded) return clonePreferenceValue(key, schema.defaultValue)
    const { prefs } = loaded.entry
    if (Object.prototype.hasOwnProperty.call(prefs, key)) {
      return clonePreferenceValue(key, prefs[key])
    }
    return clonePreferenceValue(key, schema.defaultValue)
  } catch {
    return clonePreferenceValue(key, schema.defaultValue)
  }
}

export function getAll(options = {}) {
  const result = {}
  try {
    const { target, isDefault } = resolveStorages(options)
    if (!target || typeof target.getItem !== 'function') {
      for (const key of PREFERENCE_KEYS) {
        result[key] = clonePreferenceValue(key, PREFERENCE_SCHEMA[key].defaultValue)
      }
      return result
    }
    const scope = resolveRecordScope(options.storage, options)
    const loaded = loadScopedPreferences(target, scope, options.legacyAccountScope, isDefault)
    const prefs = loaded ? loaded.entry.prefs : Object.create(null)
    for (const key of PREFERENCE_KEYS) {
      const value = Object.prototype.hasOwnProperty.call(prefs, key)
        ? prefs[key]
        : PREFERENCE_SCHEMA[key].defaultValue
      result[key] = clonePreferenceValue(key, value)
    }
    return result
  } catch {
    for (const key of PREFERENCE_KEYS) {
      result[key] = clonePreferenceValue(key, PREFERENCE_SCHEMA[key].defaultValue)
    }
    return result
  }
}

export function set(key, value, options = {}) {
  if (!Object.prototype.hasOwnProperty.call(PREFERENCE_SCHEMA, key)) return false
  const schema = PREFERENCE_SCHEMA[key]
  const normalized = schema.normalize(value)
  if (normalized === undefined) return false
  try {
    const { target, isDefault } = resolveStorages(options)
    if (!target || typeof target.getItem !== 'function' || typeof target.setItem !== 'function') return false
    const scope = resolveRecordScope(options.storage, options)
    const loaded = loadScopedPreferences(target, scope, options.legacyAccountScope, isDefault, {
      deferWrite: true,
    })
    if (!loaded) return false
    const nextPrefs = Object.create(null)
    for (const prefKey of PREFERENCE_KEYS) {
      if (Object.prototype.hasOwnProperty.call(loaded.entry.prefs, prefKey)) {
        nextPrefs[prefKey] = loaded.entry.prefs[prefKey]
      }
    }
    if (equalPreferenceValue(key, normalized, schema.defaultValue)) {
      delete nextPrefs[key]
    } else {
      nextPrefs[key] = clonePreferenceValue(key, normalized)
    }
    writeEnvelope(target, loaded.storeKey, nextPrefs)
    loaded.entry.prefs = nextPrefs
    loaded.entry.persisted = true
    loaded.entry.storedOnDisk = true
    for (const legacyKey of loaded.pendingDeletes) safeRemoveItem(target, legacyKey)
    if (isDefault) notifySubscribers(scope, { reason: 'set', key })
    return true
  } catch {
    return false
  }
}

export function reset(options = {}) {
  try {
    const { target, isDefault } = resolveStorages(options)
    if (!target || typeof target.getItem !== 'function' || (typeof target.setItem !== 'function' && typeof target.removeItem !== 'function')) return false
    const scope = resolveRecordScope(options.storage, options)
    const storeKey = preferencesStorageKey(scope)
    if (!storeKey) return false
    const ctx = resolveCacheContext(target, isDefault, scope)
    if (!ctx) return false
    if (!ctx.bucket.records.has(ctx.cacheKey)) {
      target.getItem(storeKey)
    }
    const isDevice = scope === DEVICE_PREFERENCES_SCOPE
    let devicePersisted = false
    if (!isDevice) {
      try {
        const deviceLoaded = ensureDeviceLoaded(target, isDefault)
        devicePersisted = Boolean(deviceLoaded?.entry?.persisted && deviceLoaded?.entry?.storedOnDisk)
      } catch {
        devicePersisted = false
      }
    }
    if (typeof target.setItem === 'function') {
      writeEnvelope(target, storeKey, Object.create(null))
    } else {
      target.removeItem(storeKey)
    }
    const accountScopes = legacyAccountScopesFor(scope, target, options.legacyAccountScope)
    if (!isDevice) {
      const specs = legacyKeySpecs(scope, accountScopes)
      for (const prefKey of PREFERENCE_KEYS) {
        for (const spec of specs[prefKey]) {
          if (spec.kind === 'account' || devicePersisted) safeRemoveItem(target, spec.key)
        }
      }
      if (devicePersisted) {
        for (const guestKey of LEGACY_GUEST_KEYS) safeRemoveItem(target, guestKey)
      }
    }
    ctx.bucket.records.set(ctx.cacheKey, {
      prefs: Object.create(null),
      migratedHints: new Set(accountScopes),
      persisted: true,
      storedOnDisk: true,
    })
    if (!isDevice) ctx.bucket.lastAccountScope = scope
    if (isDefault) notifySubscribers(scope, { reason: 'reset', key: null })
    return true
  } catch {
    return false
  }
}

export const resetPreferences = reset
export const getPreference = get
export const getPreferences = getAll
export const setPreference = set

// On sign-out, remove only the signing-out account's in-memory cache and leave
// every stored record (all accounts and the device record) intact on disk.
export function clearPreferencesForSignOut(storage, optionsOrSession) {
  const options = optionsOrSession && typeof optionsOrSession === 'object' && typeof optionsOrSession.getItem !== 'function'
    ? optionsOrSession
    : {}
  const { target, isDefault } = resolveStorages({ storage })
  const activeScope = readPreferencesScope(storage, options)
  const ctx = resolveCacheContext(target, isDefault, activeScope || DEVICE_PREFERENCES_SCOPE)
  const scopeToEvict = (activeScope && activeScope !== DEVICE_PREFERENCES_SCOPE)
    ? activeScope
    : ctx?.bucket.lastAccountScope || null

  if (ctx && scopeToEvict && scopeToEvict !== DEVICE_PREFERENCES_SCOPE) {
    const evictCtx = resolveCacheContext(target, isDefault, scopeToEvict)
    if (evictCtx) {
      evictCtx.bucket.records.delete(evictCtx.cacheKey)
      if (evictCtx.bucket.lastAccountScope === scopeToEvict) {
        evictCtx.bucket.lastAccountScope = null
      }
    }
  }

  // Only notify subscribers when the active scope has already moved off the
  // evicted account (otherwise auth.js's beforeLogout hook would trigger
  // subscribers to immediately re-read and re-cache the signing-out account).
  if (isDefault && scopeToEvict) {
    const currentScope = readActiveScope()
    if (currentScope !== scopeToEvict) {
      const nextScope = currentScope || DEVICE_PREFERENCES_SCOPE
      try {
        loadScopedPreferences(target, nextScope, undefined, true)
      } catch { /* storage may be unavailable */ }
      notifySubscribers(nextScope, { reason: 'signout', key: null })
    }
  }
}

export function subscribe(keyOrListener, maybeListener) {
  let filterKey = null
  let fn = null
  if (typeof keyOrListener === 'function') {
    fn = keyOrListener
  } else if (typeof keyOrListener === 'string' && typeof maybeListener === 'function') {
    if (!Object.prototype.hasOwnProperty.call(PREFERENCE_SCHEMA, keyOrListener)) return () => {}
    filterKey = keyOrListener
    fn = maybeListener
  } else {
    return () => {}
  }
  for (const existing of listeners) {
    if (existing.key === filterKey && existing.fn === fn) {
      return () => { listeners.delete(existing) }
    }
  }
  if (listeners.size >= LISTENER_MAX) return () => {}
  const entry = { key: filterKey, fn }
  listeners.add(entry)
  return () => { listeners.delete(entry) }
}

export const subscribePreferences = subscribe

// Drop the signing-out account's in-memory cache through auth.js's logout hook.
subscribeBeforeLogout(() => {
  clearPreferencesForSignOut()
})

// Notify mounted subscribers when the active account or org scope changes.
function onScopeTransition() {
  const target = defaultTargetStorage()
  const activeScope = readActiveScope()
  const nextScope = activeScope || DEVICE_PREFERENCES_SCOPE
  const ctx = resolveCacheContext(target, true, nextScope)
  if (ctx && !activeScope && ctx.bucket.lastAccountScope) {
    const prevScope = ctx.bucket.lastAccountScope
    const prevCtx = resolveCacheContext(target, true, prevScope)
    if (prevCtx) prevCtx.bucket.records.delete(prevCtx.cacheKey)
    ctx.bucket.lastAccountScope = null
  }
  try {
    loadScopedPreferences(target, nextScope, undefined, true)
  } catch { /* storage may be unavailable */ }
  notifySubscribers(nextScope, { reason: activeScope ? 'scope' : 'signout', key: null })
}

subscribeTokenStored(onScopeTransition)
subscribeActiveScope(onScopeTransition)

function diffPreferenceKeys(prevPrefs, nextPrefs) {
  const changed = new Set()
  for (const key of PREFERENCE_KEYS) {
    const fallback = PREFERENCE_SCHEMA[key].defaultValue
    const before = Object.prototype.hasOwnProperty.call(prevPrefs, key) ? prevPrefs[key] : fallback
    const after = Object.prototype.hasOwnProperty.call(nextPrefs, key) ? nextPrefs[key] : fallback
    if (!equalPreferenceValue(key, before, after)) changed.add(key)
  }
  return changed
}

function syncCacheFromStorageEvent(event) {
  const target = defaultTargetStorage()
  const nextScope = readActiveScope() || DEVICE_PREFERENCES_SCOPE
  const ctx = resolveCacheContext(target, true, nextScope)
  if (!ctx) return { scope: nextScope, event: { reason: 'storage', key: null } }

  if (event.key === null) {
    ctx.bucket.records.clear()
    ctx.bucket.lastAccountScope = null
    try { loadScopedPreferences(target, nextScope, undefined, true) } catch { /* storage may be unavailable */ }
    return { scope: nextScope, event: { reason: 'reset', key: null } }
  }

  let eventScope = null
  if (event.key === DEVICE_PREFERENCES_STORAGE_KEY) {
    eventScope = DEVICE_PREFERENCES_SCOPE
  } else if (event.key.startsWith(PREFERENCES_STORAGE_PREFIX)) {
    try {
      eventScope = decodeURIComponent(event.key.slice(PREFERENCES_STORAGE_PREFIX.length))
    } catch { eventScope = null }
  }

  let notifyEvent = null
  if (eventScope) {
    const eventCtx = resolveCacheContext(target, true, eventScope)
    if (eventCtx) {
      const existing = eventCtx.bucket.records.get(eventCtx.cacheKey)
      if (typeof event.newValue === 'string' && event.newValue) {
        try {
          const migrated = migrateEnvelope(JSON.parse(event.newValue))
          eventCtx.bucket.records.set(eventCtx.cacheKey, {
            prefs: migrated.preferences,
            migratedHints: existing ? existing.migratedHints : new Set(legacyAccountScopesFor(eventScope, target)),
            persisted: true,
            storedOnDisk: true,
          })
          if (eventScope === nextScope) {
            if (existing) {
              const changed = diffPreferenceKeys(existing.prefs, migrated.preferences)
              if (changed.size === 1) {
                notifyEvent = { reason: 'storage', key: changed.values().next().value }
              } else if (changed.size > 1) {
                notifyEvent = { reason: 'storage', key: null, keys: changed }
              }
            } else {
              notifyEvent = { reason: 'storage', key: null }
            }
          }
        } catch {
          eventCtx.bucket.records.delete(eventCtx.cacheKey)
          if (eventScope === nextScope) notifyEvent = { reason: 'reset', key: null }
        }
      } else {
        eventCtx.bucket.records.delete(eventCtx.cacheKey)
        if (eventScope === nextScope) notifyEvent = { reason: 'reset', key: null }
      }
    }
  }

  try {
    loadScopedPreferences(target, nextScope, undefined, true)
  } catch { /* storage may be unavailable */ }
  return { scope: nextScope, event: notifyEvent }
}

try {
  if (typeof globalThis.window?.addEventListener === 'function') {
    globalThis.window.addEventListener('storage', (event) => {
      if (event.key === null || event.key.startsWith(PREFERENCES_STORAGE_PREFIX)) {
        const result = syncCacheFromStorageEvent(event)
        if (result.event) notifySubscribers(result.scope, result.event)
      }
    })
  }
} catch { /* SSR or locked window */ }

export default Object.freeze({
  schemaVersion: PREFERENCES_SCHEMA_VERSION,
  defaults: PREFERENCE_DEFAULTS,
  get,
  getAll,
  set,
  subscribe,
  reset,
  resetPreferences,
})
