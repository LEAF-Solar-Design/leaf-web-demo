// Shared codec, entity budget and transferable packing for off-thread drawing preparation.
// Threshold derived from engineIntake MAX_POINTS (200_000) at ~8 vertices per entity.
export const WORKER_ENTITY_THRESHOLD = 5_000
export const LARGE_DRAWING_ENTITY_THRESHOLD = 25_000
export const LARGE_DRAWING_LABEL_CAP = 2_000
export const PARSE_DEADLINE_MS = 30_000
export const LARGE_DRAWING_WARNING =
  'Large drawing: some detail is simplified to keep the canvas responsive.'

const countList = (value) => (Array.isArray(value) ? value.length : 0)

const INTAKE_COLLECTION_KEYS = [
  'polylines',
  'circles',
  'arcs',
  'inserts',
  'faces3d',
  'hatches',
  'texts',
  'leaders',
  'mleaders',
  'dimensions',
  'dimensions_display',
  'tables',
]

export function countDrawingEntities(raw, supplement = null) {
  if (!raw || typeof raw !== 'object') return 0
  if (Array.isArray(raw)) return raw.length
  let total = 0
  for (const key of INTAKE_COLLECTION_KEYS) total += countList(raw[key])
  if (Number.isSafeInteger(raw.sourceSummary?.entityCount) && raw.sourceSummary.entityCount > total) {
    total = raw.sourceSummary.entityCount
  }
  if (supplement && typeof supplement === 'object' && supplement !== raw) {
    for (const key of ['hatches', 'texts', 'leaders', 'mleaders', 'dimensions', 'dimensions_display', 'tables', 'polylines', 'faces3d']) {
      total += countList(supplement[key])
    }
  }
  return total
}

export function countEngineEntities(entities, sourceEntityCount = null) {
  const listCount = Array.isArray(entities)
    ? entities.length
    : Array.isArray(entities?.entities)
      ? entities.entities.length
      : 0
  return Number.isSafeInteger(sourceEntityCount) && sourceEntityCount > listCount
    ? sourceEntityCount
    : listCount
}

export function shouldUseParseWorker(entityCount) {
  const count = Number.isSafeInteger(entityCount) && entityCount > 0 ? entityCount : 0
  return count > WORKER_ENTITY_THRESHOLD
}

export function evaluateLargeDrawing(entityCount) {
  const count = Number.isSafeInteger(entityCount) && entityCount > 0 ? entityCount : 0
  if (count <= LARGE_DRAWING_ENTITY_THRESHOLD) return null
  return {
    simplified: true,
    entityCount: count,
    threshold: LARGE_DRAWING_ENTITY_THRESHOLD,
    message: LARGE_DRAWING_WARNING,
  }
}

export function packPolylines(polylines, transferables) {
  const list = Array.isArray(polylines) ? polylines : []
  let totalPoints = 0
  for (let i = 0; i < list.length; i += 1) {
    const pts = list[i]?.pts
    if (Array.isArray(pts)) totalPoints += pts.length
  }
  const coords = new Float64Array(totalPoints * 3)
  const counts = new Uint32Array(list.length)
  const metas = new Array(list.length)
  let offset = 0
  for (let i = 0; i < list.length; i += 1) {
    const { pts, ...meta } = list[i]
    metas[i] = meta
    const n = Array.isArray(pts) ? pts.length : 0
    counts[i] = n
    for (let j = 0; j < n; j += 1) {
      const p = pts[j]
      coords[offset] = p[0]
      coords[offset + 1] = p[1]
      coords[offset + 2] = p[2] ?? 0
      offset += 3
    }
  }
  transferables.push(coords.buffer, counts.buffer)
  return { metas, coords, counts }
}

export function unpackPolylines(packed) {
  if (!packed || !Array.isArray(packed.metas)) return []
  const { metas, coords, counts } = packed
  const out = new Array(metas.length)
  let offset = 0
  for (let i = 0; i < metas.length; i += 1) {
    const n = counts[i]
    const pts = new Array(n)
    for (let j = 0; j < n; j += 1) {
      pts[j] = [coords[offset], coords[offset + 1], coords[offset + 2]]
      offset += 3
    }
    const row = metas[i]
    row.pts = pts
    out[i] = row
  }
  return out
}

export function packHatches(hatches, transferables) {
  const list = Array.isArray(hatches) ? hatches : []
  let triLen = 0
  let segLen = 0
  for (let i = 0; i < list.length; i += 1) {
    triLen += list[i]?.triangles?.length || 0
    segLen += list[i]?.segments?.length || 0
  }
  const triData = new Float64Array(triLen)
  const triCounts = new Uint32Array(list.length)
  const segData = new Float64Array(segLen)
  const segCounts = new Uint32Array(list.length)
  const metas = new Array(list.length)
  let triOff = 0
  let segOff = 0
  for (let i = 0; i < list.length; i += 1) {
    const { triangles, segments, ...meta } = list[i]
    metas[i] = meta
    const t = triangles || []
    const s = segments || []
    triCounts[i] = t.length
    segCounts[i] = s.length
    if (t.length) {
      triData.set(t, triOff)
      triOff += t.length
    }
    if (s.length) {
      segData.set(s, segOff)
      segOff += s.length
    }
  }
  transferables.push(triData.buffer, triCounts.buffer, segData.buffer, segCounts.buffer)
  return { metas, triData, triCounts, segData, segCounts }
}

export function unpackHatches(packed) {
  if (!packed || !Array.isArray(packed.metas)) return []
  const { metas, triData, triCounts, segData, segCounts } = packed
  const out = new Array(metas.length)
  let triOff = 0
  let segOff = 0
  for (let i = 0; i < metas.length; i += 1) {
    const tLen = triCounts[i]
    const sLen = segCounts[i]
    const row = metas[i]
    row.triangles = triData.subarray(triOff, triOff + tLen)
    row.segments = segData.subarray(segOff, segOff + sLen)
    triOff += tLen
    segOff += sLen
    out[i] = row
  }
  return out
}

export function packPreparedDrawing(prepared) {
  const transferables = []
  const dataPolylines = packPolylines(prepared.data.polylines, transferables)
  const blockPolylines = packPolylines(prepared.blocks.polylines, transferables)
  const hatches = packHatches(prepared.hatches, transferables)
  const payload = {
    dataPolylines,
    dataArcs: prepared.data.arcs,
    dataDimensions: prepared.data.dimensions,
    dataFaces3d: prepared.data.faces3d,
    blocks: {
      inserts: prepared.blocks.inserts,
      labels: prepared.blocks.labels,
      truncated: prepared.blocks.truncated,
      dimensionHandles: Array.from(prepared.blocks.dimensionHandles || []),
    },
    blockPolylines,
    hatches,
    styles: prepared.styles,
    simplified: !!prepared.simplified,
    largeDrawing: prepared.largeDrawing || null,
  }
  return { payload, transferables }
}

export function unpackPreparedDrawing(payload, raw) {
  const data = {
    ...raw,
    polylines: unpackPolylines(payload.dataPolylines),
    circles: [],
    arcs: payload.dataArcs,
    dimensions: payload.dataDimensions,
    faces3d: payload.dataFaces3d,
  }
  const blocks = {
    polylines: unpackPolylines(payload.blockPolylines),
    inserts: payload.blocks.inserts,
    labels: payload.blocks.labels,
    truncated: payload.blocks.truncated,
    dimensionHandles: new Set(payload.blocks.dimensionHandles || []),
  }
  const hatches = unpackHatches(payload.hatches)
  return {
    data,
    blocks,
    hatches,
    styles: payload.styles || {},
    simplified: !!payload.simplified,
    largeDrawing: payload.largeDrawing || null,
  }
}

export function packEngineIntake(intake) {
  const transferables = []
  const packedPolylines = packPolylines(intake.polylines, transferables)
  const { polylines: _unused, ...rest } = intake
  return {
    payload: { ...rest, packedPolylines },
    transferables,
  }
}

export function unpackEngineIntake(payload) {
  const { packedPolylines, ...rest } = payload
  return {
    ...rest,
    polylines: unpackPolylines(packedPolylines),
  }
}

const preparedDrawingCache = new WeakMap()

export function cachePreparedDrawing(raw, supplement, prepared) {
  if (!raw || typeof raw !== 'object') return
  const key = supplement ?? null
  let bySupplement = preparedDrawingCache.get(raw)
  if (!bySupplement) {
    bySupplement = new Map()
    preparedDrawingCache.set(raw, bySupplement)
  }
  bySupplement.set(key, prepared)
}

export function getCachedPreparedDrawing(raw, supplement = null) {
  if (!raw || typeof raw !== 'object') return null
  const bySupplement = preparedDrawingCache.get(raw)
  if (!bySupplement) return null
  return bySupplement.get(supplement ?? null) ?? null
}

