// Pure DXF header units ($INSUNITS + $MEASUREMENT) and read-only Measure
// formatting helpers for Leaf Automation Full Studio. React-free and
// worker-free so both the cockpit status bar and the read-only Measure tool
// can consume it without touching the engine bundle fence.

export const UNITS_NOT_SET = 'Units not set'

export const INSUNITS_NAMES = Object.freeze({
  0: 'Unitless',
  1: 'Inches',
  2: 'Feet',
  3: 'Miles',
  4: 'Millimeters',
  5: 'Centimeters',
  6: 'Meters',
  7: 'Kilometers',
  8: 'Microinches',
  9: 'Mils',
  10: 'Yards',
  11: 'Angstroms',
  12: 'Nanometers',
  13: 'Microns',
  14: 'Decimeters',
  15: 'Decameters',
  16: 'Hectometers',
  17: 'Gigameters',
  18: 'Astronomical units',
  19: 'Light years',
  20: 'Parsecs',
  21: 'US Survey Feet',
  22: 'US Survey Inches',
  23: 'US Survey Yards',
  24: 'US Survey Miles',
})

export const INSUNITS_ABBR = Object.freeze({
  1: 'in',
  2: 'ft',
  3: 'mi',
  4: 'mm',
  5: 'cm',
  6: 'm',
  7: 'km',
  8: 'uin',
  9: 'mil',
  10: 'yd',
  11: 'A',
  12: 'nm',
  13: 'um',
  14: 'dm',
  15: 'dam',
  16: 'hm',
  17: 'Gm',
  18: 'au',
  19: 'ly',
  20: 'pc',
  21: 'ft',
  22: 'in',
  23: 'yd',
  24: 'mi',
})

const ENGINE_UNIT_BY_CODE = Object.freeze({ 1: 'in', 2: 'ft', 4: 'mm', 5: 'cm', 6: 'm' })
const CODE_BY_ENGINE_UNIT = Object.freeze({ in: 1, ft: 2, mm: 4, cm: 5, m: 6 })
const HEADER_SCAN_BYTES = 262144

export function insunitsName(code) {
  if (!Number.isInteger(code) || !Object.prototype.hasOwnProperty.call(INSUNITS_NAMES, code)) return null
  return INSUNITS_NAMES[code]
}

export function insunitsAbbr(code) {
  if (!Number.isInteger(code) || !Object.prototype.hasOwnProperty.call(INSUNITS_ABBR, code)) return null
  return INSUNITS_ABBR[code]
}

export function measurementName(code) {
  if (code === 0) return 'Imperial'
  if (code === 1) return 'Metric'
  return null
}

/**
 * Parse $INSUNITS and $MEASUREMENT from the HEADER section of ASCII DXF bytes.
 * Conflicting $INSUNITS declarations resolve to null rather than guessing.
 */
export function parseDxfHeaderUnits(bytes) {
  const view = bytes instanceof ArrayBuffer
    ? new Uint8Array(bytes)
    : ArrayBuffer.isView(bytes)
      ? new Uint8Array(bytes.buffer, bytes.byteOffset, bytes.byteLength)
      : null
  if (!view || view.byteLength === 0) {
    return { insunits: null, measurement: null, drawingUnit: null }
  }
  const limit = Math.min(view.byteLength, HEADER_SCAN_BYTES)
  const text = new TextDecoder().decode(view.subarray(0, limit))
  const section = text.match(/(?:^|\r?\n)\s*0\r?\nSECTION\r?\n\s*2\r?\nHEADER\r?\n([\s\S]*?)(?:\r?\n\s*0\r?\nENDSEC|$)/i)
  if (!section) return { insunits: null, measurement: null, drawingUnit: null }
  const body = section[1]

  const unitValues = new Set()
  const unitRe = /(?:^|\r?\n)\s*9\r?\n\$INSUNITS\r?\n\s*70\r?\n\s*(-?\d+)\s*(?=\r?\n|$)/gi
  let match
  while ((match = unitRe.exec(body)) !== null) {
    const parsed = Number.parseInt(match[1], 10)
    unitValues.add(Number.isSafeInteger(parsed) ? parsed : null)
  }
  const insunits = unitValues.size === 1 ? [...unitValues][0] : null

  let measurement = null
  const measRe = /(?:^|\r?\n)\s*9\r?\n\$MEASUREMENT\r?\n\s*70\r?\n\s*(-?\d+)\s*(?=\r?\n|$)/gi
  while ((match = measRe.exec(body)) !== null) {
    const parsed = Number.parseInt(match[1], 10)
    if (parsed === 0 || parsed === 1) measurement = parsed
  }

  const drawingUnit = insunits !== null && Object.prototype.hasOwnProperty.call(ENGINE_UNIT_BY_CODE, insunits)
    ? ENGINE_UNIT_BY_CODE[insunits]
    : null
  return { insunits, measurement, drawingUnit }
}

/**
 * Resolve real drawing units for status bar and Measure labels from an intake.
 * Never invents a fixed scale; unknown/unset headers return "Units not set".
 */
export function formatDrawingUnits(intake) {
  if (!intake || typeof intake !== 'object') {
    return { label: UNITS_NOT_SET, unitName: null, unitAbbr: null, system: null, known: false }
  }
  const system = measurementName(intake.measurement)
  let code = null
  if (!intake.insunits_error) {
    if (Number.isInteger(intake.insunits)) {
      code = intake.insunits
    } else if (typeof intake.drawingUnit === 'string' && Object.prototype.hasOwnProperty.call(CODE_BY_ENGINE_UNIT, intake.drawingUnit)) {
      code = CODE_BY_ENGINE_UNIT[intake.drawingUnit]
    }
  }
  const name = code !== null ? insunitsName(code) : null
  const abbr = code !== null ? insunitsAbbr(code) : null
  if (name && code > 0) {
    return {
      label: system ? `${name} (${system})` : name,
      unitName: name,
      unitAbbr: abbr,
      system,
      known: true,
    }
  }
  if (code === 0 && system) {
    return {
      label: `${name} (${system})`,
      unitName: name,
      unitAbbr: null,
      system,
      known: true,
    }
  }
  if (system) {
    return {
      label: system,
      unitName: null,
      unitAbbr: null,
      system,
      known: true,
    }
  }
  return { label: UNITS_NOT_SET, unitName: null, unitAbbr: null, system: null, known: false }
}

export function formatMeasureNumber(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '0.00'
  const rounded = Math.round(value * 1000) / 1000
  const safe = Object.is(rounded, -0) ? 0 : rounded
  return safe.toFixed(3).replace(/(\.\d{2})0$/, '$1')
}

export function formatMeasureReadout(p1, p2, unitsInfo = null) {
  if (!Array.isArray(p1) || !Array.isArray(p2) || p1.length < 2 || p2.length < 2) return null
  if (!Number.isFinite(p1[0]) || !Number.isFinite(p1[1]) || !Number.isFinite(p2[0]) || !Number.isFinite(p2[1])) return null
  const dx = p2[0] - p1[0]
  const dy = p2[1] - p1[1]
  const distance = Math.hypot(dx, dy)
  const suffix = unitsInfo?.unitAbbr || 'units'
  const distanceText = `${formatMeasureNumber(distance)} ${suffix}`
  const dxText = formatMeasureNumber(dx)
  const dyText = formatMeasureNumber(dy)
  const deltaText = `dX ${dxText} · dY ${dyText}`
  return {
    distance,
    dx,
    dy,
    suffix,
    distanceText,
    deltaText,
    summary: `Distance ${distanceText}, delta X ${dxText}, delta Y ${dyText}`,
  }
}

// EngineDocumentView registers the exact engine entity list for its projected
// intake so Measure snaps against identical primitives without importing
// EngineSessionProvider across the cad_edit bundle fence.
const engineSnapSources = new WeakMap()

export function registerIntakeSnapEntities(intake, entities) {
  if (intake && typeof intake === 'object' && Array.isArray(entities)) {
    engineSnapSources.set(intake, entities)
  }
}

function layerShown(layer, visibleLayers) {
  if (!visibleLayers || typeof visibleLayers !== 'object') return true
  const key = typeof layer === 'string' && layer ? layer : '0'
  return visibleLayers[key] !== false
}

/**
 * Project either an engine intake (via its registered entities) or a server
 * intake into the entity list shape consumed by pointPicking.buildSnapIndex.
 */
export function intakeToSnapEntities(intake, visibleLayers = null) {
  if (!intake || typeof intake !== 'object') return []
  const registered = engineSnapSources.get(intake)
  if (Array.isArray(registered)) {
    return registered.filter((entity) => entity && layerShown(entity.layer, visibleLayers))
  }
  const entities = []
  for (const pl of Array.isArray(intake.polylines) ? intake.polylines : []) {
    if (!pl || pl.strokeOnly || !Array.isArray(pl.pts) || pl.pts.length < 2) continue
    if (!layerShown(pl.layer, visibleLayers)) continue
    entities.push({
      type: pl.pts.length === 2 && !pl.closed ? 'LINE' : 'LWPOLYLINE',
      layer: pl.layer || '0',
      vertices: pl.pts,
      closed: !!pl.closed,
    })
  }
  for (const c of Array.isArray(intake.circles) ? intake.circles : []) {
    if (!c || !Array.isArray(c.c) || !Number.isFinite(c.r) || c.r <= 0) continue
    if (!layerShown(c.layer, visibleLayers)) continue
    entities.push({ type: 'CIRCLE', layer: c.layer || '0', vertices: [c.c], radius: c.r })
  }
  for (const a of Array.isArray(intake.arcs) ? intake.arcs : []) {
    if (!a || !Array.isArray(a.c) || !Number.isFinite(a.r) || a.r <= 0
      || !Number.isFinite(a.start_deg) || !Number.isFinite(a.end_deg)) continue
    if (!layerShown(a.layer, visibleLayers)) continue
    entities.push({
      type: 'ARC',
      layer: a.layer || '0',
      vertices: [a.c],
      radius: a.r,
      startDeg: a.start_deg,
      endDeg: a.end_deg,
    })
  }
  for (const ins of Array.isArray(intake.inserts) ? intake.inserts : []) {
    if (!ins || !Array.isArray(ins.pt) || ins.pt.length < 2) continue
    if (!layerShown(ins.layer, visibleLayers)) continue
    entities.push({ type: 'INSERT', layer: ins.layer || '0', vertices: [ins.pt] })
  }
  for (const face of Array.isArray(intake.faces3d) ? intake.faces3d : []) {
    if (!face || !Array.isArray(face.pts) || face.pts.length < 3) continue
    if (!layerShown(face.layer, visibleLayers)) continue
    entities.push({ type: 'LWPOLYLINE', layer: face.layer || '0', vertices: face.pts, closed: true })
  }
  return entities
}
