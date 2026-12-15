// Only these literal families can reach canvas font selection.
export const MONOSPACE = 'ui-monospace, SFMono-Regular, Menlo, monospace'
const faces = new Map()
for (const [family, stem, suffixes] of [
  ['Arial', 'arial', ['', 'bd', 'i', 'bi']],
  ['Times New Roman', 'times', ['', 'bd', 'i', 'bi']],
  ['Courier New', 'cour', ['', 'bd', 'i', 'bi']],
  ['Calibri', 'calibri', ['', 'b', 'i', 'z']],
]) {
  suffixes.forEach((suffix, index) => {
    const face = { family, weight: index === 1 || index === 3 ? 'bold' : 'normal',
      slant: index >= 2 ? 'italic' : 'normal' }
    faces.set(stem + suffix + '.ttf', face)
    if (!index) { faces.set(stem, face); faces.set(family.toLowerCase(), face) }
  })
}
export function styleTable(styles) {
  const result = new Map()
  for (const [key, value] of Object.entries(styles || {})) {
    if (!value || typeof value !== 'object') continue
    result.set(key.toLowerCase(), value)
    if (typeof value.name === 'string') result.set(value.name.toLowerCase(), value)
  }
  return result
}
export function textStyle(styles, name) {
  return styles.get(typeof name === 'string' ? name.toLowerCase() : 'standard') || {}
}
export function fontNumber(value) {
  return typeof value === 'number' || typeof value === 'string' && value.trim() !== ''
    ? Number(value) : NaN
}
export function textWidth(value, fallback = 1) {
  const n = fontNumber(value)
  return Number.isFinite(n) && n > 0 && n <= 100 ? n : fallback
}
export function textOblique(value, fallback = 0) {
  const n = fontNumber(value)
  return Number.isFinite(n) && Math.abs(n) <= 85 ? n : fallback
}
export function canvasFont(face, px) {
  return `${face.slant} ${face.weight} ${px}px ${face.family}`
}
// Probe once per overlay, before its first paint. Never load or register fonts.
export function fontResolver(ctx, styles, fontSet = globalThis.document?.fonts) {
  const table = styleTable(styles), cache = new Map()
  const fallback = reason => ({ family: MONOSPACE, weight: 'normal', slant: 'normal', reason })
  return name => {
    const style = textStyle(table, name)
    const key = typeof style.font === 'string' ? style.font.toLowerCase() : ''
    if (cache.has(key)) return cache.get(key)
    const face = faces.get(key)
    let resolved = fallback(key.endsWith('.shx') ? 'shx' : 'unmapped')
    if (face) {
      // Registered web faces could load asynchronously and change metrics.
      const registered = fontSet && Array.from(fontSet).some(f =>
        String(f.family).replace(/["']/g, '').toLowerCase() === face.family.toLowerCase())
      resolved = fallback(registered ? 'registered-face' : 'missing-local')
      if (!registered && typeof ctx.measureText === 'function') {
        ctx.save()
        try {
          const probe = 'mmmmmmmmWWWWiiii0123456789'
          // A local font may itself be the default serif or monospace face.
          // It must give the same advance with either fallback, while the
          // two fallback advances must be distinguishable on this platform.
          const probes = ['monospace', 'serif'].map(base => {
            ctx.font = canvasFont({ ...face, family: base }, 32)
            const baseline = ctx.measureText(probe).width
            ctx.font = canvasFont({ ...face, family: `"${face.family}", ${base}` }, 32)
            const measured = ctx.measureText(probe).width
            return { baseline, measured }
          })
          const [a, b] = probes
          if (Math.abs(a.baseline - b.baseline) > 0.01 && Math.abs(a.measured - b.measured) <= 0.01) {
            resolved = { ...face, family: `"${face.family}", ${MONOSPACE}`, reason: 'local-metrics' }
          }
        } finally { ctx.restore() }
      }
    }
    cache.set(key, resolved)
    return resolved
  }
}
