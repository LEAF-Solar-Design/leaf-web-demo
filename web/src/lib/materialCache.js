import * as THREE from 'three'

export const DEFAULT_MATERIAL_CACHE_MAX = 256

function normalizeColor(color) {
  if (color && typeof color.getHexString === 'function') return `#${color.getHexString()}`
  if (typeof color === 'number' && Number.isFinite(color)) return `#${(color >>> 0).toString(16).padStart(6, '0')}`
  return String(color ?? '')
}

// Canonical cache key for Three.js materials shared within a Viewer scene build.
// Keyed by (color, lineweight, opacity) plus material type and rendering flags so
// distinct material classes, depth/cull settings, or mutable ByLayer scopes never collide.
export function materialCacheKey({
  kind = 'meshBasic',
  color = '',
  lineweight = 1,
  opacity = 1,
  depthWrite = true,
  side = THREE.FrontSide,
  visible = true,
  scope = '',
} = {}) {
  return `${kind}|${normalizeColor(color)}|${Number(lineweight)}|${Number(opacity)}|${depthWrite ? 1 : 0}|${side}|${visible ? 1 : 0}|${scope}`
}

// Small bounded LRU cache of Three.js materials for a single Viewer scene build.
// Eviction only drops lookup entries and never disposes live materials; scene
// teardown disposes every unique material once and calls clear().
export function createMaterialCache({ maxEntries = DEFAULT_MATERIAL_CACHE_MAX } = {}) {
  const limit = Number.isInteger(maxEntries) && maxEntries > 0 ? maxEntries : DEFAULT_MATERIAL_CACHE_MAX
  const entries = new Map()

  function getOrCreate(spec, factory) {
    const key = materialCacheKey(spec)
    if (entries.has(key)) {
      const hit = entries.get(key)
      entries.delete(key)
      entries.set(key, hit)
      return hit
    }
    const material = factory()
    if (entries.size >= limit) {
      const oldestKey = entries.keys().next().value
      entries.delete(oldestKey)
    }
    entries.set(key, material)
    return material
  }

  return {
    getOrCreate,
    get size() { return entries.size },
    clear() { entries.clear() },
  }
}
