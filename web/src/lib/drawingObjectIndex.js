import { entityToPolyline, hexHandle, projectServerBlocks } from '../cadedit/engineIntake.js'

const list = (value) => Array.isArray(value) ? value : []
const handleOf = (value) => String(value ?? '').replace(/^0x/i, '').toUpperCase()
export const validObjectBounds = (b) => !!b && [b.minX, b.minY, b.maxX, b.maxY].every(Number.isFinite)
  && b.minX <= b.maxX && b.minY <= b.maxY
const union = (a, b) => !b ? a : !a ? { ...b } : ({ minX: Math.min(a.minX, b.minX),
  minY: Math.min(a.minY, b.minY), maxX: Math.max(a.maxX, b.maxX), maxY: Math.max(a.maxY, b.maxY) })

/** Pure, drawing-scoped navigation data. Definitions never become placed objects. */
export function buildDrawingObjectIndex({ drawingKey, entities, intake, solarGraph } = {}) {
  const records = [], byId = new Map(), byHandle = new Map(), graphIds = new Map(), counts = new Map(), layers = new Map(), rawKinds = new Map()
  const blocks = projectServerBlocks(intake)
  const normalizedInserts = new Map(blocks.inserts.map((row) => [handleOf(row.handle), row]))
  const serverBlocks = intake?.source !== 'engine' && intake?.source !== 'bridge'
  // A placed block owns all its child geometry, but each child keeps its rendered layer.
  const blockLayers = new Map()
  const issue = (code) => counts.set(code, (counts.get(code) || 0) + 1)
  const add = (id, kind, name) => {
    const record = { id, kind, name: String(name), layer: '', aliases: [], path: '', bounds: null, physicalParentId: null,
      parentKind: null, electrical: [], handles: [], engineIds: [] }
    records.push(record); byId.set(id, record)
    return record
  }
  const noteKind = (record, kind) => {
    if (!record || !kind) return
    let kinds = rawKinds.get(record)
    if (!kinds) { kinds = new Set(); rawKinds.set(record, kinds) }
    kinds.add(String(kind))
  }
  // scaledPoint names the one point field stored in graph metres; pathScale divides
  // the object's path (pts, points, route) when that path is stored in graph metres.
  const boundsOf = (object, scaledPoint, scale = 1, pathScale = 1) => {
    if (object.bounds != null) {
      if (validObjectBounds(object.bounds)) return { ...object.bounds }
      issue('invalid-bounds'); return null
    }
    let bounds = null, invalid = false
    const grow = (p, divisor = 1) => {
      if (p == null) return
      const rawX = Array.isArray(p) ? p[0] : p.x, rawY = Array.isArray(p) ? p[1] : p.y
      if (!Number.isFinite(rawX) || !Number.isFinite(rawY)) { invalid = true; return }
      const x = rawX / divisor, y = rawY / divisor
      if (!Number.isFinite(x) || !Number.isFinite(y)) { invalid = true; return }
      bounds = union(bounds, { minX: x, minY: y, maxX: x, maxY: y })
    }
    for (const p of list(object.pts || object.points || object.route || object.vertices)) {
      if (p == null) invalid = true
      else grow(p, pathScale)
    }
    for (const key of ['pt', 'p1', 'p2', 'p3', 'p4', 'centre', 'position', 'insertion_point']) {
      grow(object[key], key === scaledPoint ? scale : 1)
    }
    if (invalid) { issue('invalid-bounds'); return null }
    return bounds
  }
  const layerFor = (name = '0') => {
    name = String(name ?? '0')
    const id = `layer:${name}`
    const existing = byId.get(id)
    if (existing) return existing
    const created = add(id, 'layer', name)
    created.layer = name
    return created
  }
  const entityRecord = (handle, kind, layer) => {
    if (!handle) return null
    let record = byHandle.get(handle)
    if (!record) {
      const group = layerFor(layer)
      record = add(`h:${handle}`, kind, `${kind} · handle ${handle}`)
      record.layer = group.name
      record.handles.push(handle); byHandle.set(handle, record)
      record.physicalParentId = group.id
      layers.set(record, record.physicalParentId)
      record.parentKind = 'layer-fallback'
    }
    noteKind(record, kind)
    return record
  }
  for (const entity of list(entities)) {
    if (!entity || entity.type === 'BLOCK' || entity.type === 'BLOCK_RECORD') continue
    const record = entityRecord(handleOf(hexHandle(entity.id)), entity.type || entity.kind || 'entity', entity.layer)
    if (!record) continue
    record.engineIds.push(String(entity.id))
    const extraHandle = entity.handle != null ? handleOf(entity.handle) : ''
    if (extraHandle && !record.handles.includes(extraHandle)) {
      record.handles.push(extraHandle)
      if (!byHandle.has(extraHandle)) byHandle.set(extraHandle, record)
    }
    const label = String(entity.label ?? entity.name ?? '').trim()
    if (label && label !== record.name) {
      record.aliases.push(record.name, label)
      record.name = label
    }
    const rawBounds = boundsOf(entity)
    const invalid = list(entity.vertices).some((p) => !Array.isArray(p) || !Number.isFinite(p[0]) || !Number.isFinite(p[1]))
    const geometry = invalid ? null : entityToPolyline(entity)
    record.bounds = entity.bounds != null || invalid ? rawBounds : geometry ? boundsOf(geometry) : rawBounds
  }
  for (const [key, kind] of [['polylines', 'LWPOLYLINE'], ['inserts', 'INSERT'], ['faces3d', '3DFACE'], ['circles', 'CIRCLE'], ['arcs', 'ARC']]) {
    for (const source of list(intake?.[key])) {
      if (!source) continue
      const object = key === 'inserts' && serverBlocks
        ? normalizedInserts.get(handleOf(source.handle)) ?? source : source
      const record = entityRecord(handleOf(object.sourceHandle ?? object.handle), kind, object.layer)
      if (!record) continue
      let bounds = key === 'inserts' && serverBlocks && object.incomplete === false ? null : boundsOf(object)
      if (key === 'inserts' && serverBlocks) {
        blockLayers.set(record, new Map([[String(object.layer ?? '0'), bounds]]))
      }
      if (object.c && Number.isFinite(object.r) && object.r > 0) {
        bounds = boundsOf({ pts: [[object.c[0] - object.r, object.c[1] - object.r], [object.c[0] + object.r, object.c[1] + object.r]] })
      }
      record.bounds = union(record.bounds, bounds)
    }
  }
  for (const pl of blocks.polylines) {
    const record = byHandle.get(handleOf(pl.sourceHandle ?? pl.handle))
    if (!record) continue
    const bounds = boundsOf(pl), layer = String(pl.layer ?? '0')
    record.bounds = union(record.bounds, bounds)
    const placed = blockLayers.get(record)
    if (placed) placed.set(layer, union(placed.get(layer), bounds))
    layerFor(layer)
  }
  let graph = solarGraph?.graph
  if (solarGraph && solarGraph.drawingKey !== drawingKey) { issue('drawing-key-mismatch'); graph = null }
  const scale = graph?.project?.units?.meters_per_unit
  const drawingScale = Number.isFinite(scale) && scale > 1e-12 ? scale : 1
  const collectionOf = new Map()
  const objects = graph ? [graph.project, ...['frames', 'panels', 'strings', 'electrical_zones', 'inverters', 'routes', 'schedules']
    .flatMap((key) => list(graph[key]).map((o) => { if (o && typeof o === 'object') collectionOf.set(o, key); return o }))]
    .filter((o) => o && typeof o.id === 'string') : []
  const legacyNativePanel = (object) => object.provenance?.created_by === 'solar-panels-from-drawing'
    && object.extra?.centre_units !== 'm'
  // Raw stored centres by panel id, as the Solar overlay reads them.
  const panelCentres = new Map()
  for (const panel of graph ? list(graph.panels) : []) {
    const centre = panel?.centre
    if (typeof panel?.id === 'string' && Array.isArray(centre) && Number.isFinite(centre[0]) && Number.isFinite(centre[1])) {
      panelCentres.set(panel.id, { centre, native: panel.provenance?.created_by === 'solar-panels-from-drawing',
        legacy: legacyNativePanel(panel) })
    }
  }
  // A panel centre in drawing units: legacy native imports stored drawing units, all others graph metres.
  const panelDrawingCentre = ({ centre, legacy }) => legacy ? centre : [centre[0] / drawingScale, centre[1] / drawingScale]
  // String routes, cable route points and equipment positions are graph metres. A derived
  // panel-centre-path route that copies the native centres verbatim is measured from the
  // panels instead, so a legacy import's drawing-unit copy is not divided again (the overlay's rule).
  const graphBounds = (object) => {
    const collection = collectionOf.get(object)
    if (collection === 'strings') {
      const refs = list(object.ordered_panel_refs), route = list(object.route)
      const provenance = object.extra?.length_provenance
      const copied = route.length > 1 && route.length === refs.length
        && provenance?.source === 'derived' && provenance?.rule === 'panel-centre-path'
        && refs.some((ref) => panelCentres.get(ref)?.native)
        && route.every((p, i) => {
          const stored = panelCentres.get(refs[i])
          return Array.isArray(p) && stored !== undefined && p[0] === stored.centre[0] && p[1] === stored.centre[1]
        })
      if (copied) return boundsOf({ pts: refs.map((ref) => panelDrawingCentre(panelCentres.get(ref))) })
      return boundsOf(object, undefined, 1, drawingScale)
    }
    if (collection === 'routes') return boundsOf(object, undefined, 1, drawingScale)
    if (collection === 'inverters') return boundsOf(object, 'position', drawingScale)
    const scaledPoint = object.kind === 'frame' ? 'insertion_point'
      : object.kind === 'panel' && !legacyNativePanel(object) ? 'centre' : undefined
    return boundsOf(object, scaledPoint, drawingScale)
  }
  for (const object of objects) {
    const handle = handleOf(object.provenance?.source_handle)
    let record = byHandle.get(handle)
    if (!record) {
      const id = handle ? `h:${handle}` : `g:${object.id}`
      record = byId.get(id) || add(id, object.kind, object.name || object.circuit_tag || object.id)
      if (handle) { record.handles.push(handle); byHandle.set(handle, record) }
    }
    record.kind = object.kind || record.kind
    record.aliases.push(object.id)
    const name = String(object.name || object.circuit_tag || '')
    if (name && name !== record.name) { record.aliases.push(record.name, name); record.name = name }
    record.bounds = union(record.bounds, graphBounds(object))
    graphIds.set(object.id, record)
  }
  const reference = (id) => {
    if (id == null) return null
    const record = graphIds.get(id)
    if (!record) issue('unknown-reference')
    return record
  }
  const contain = (child, parent) => {
    if (child && parent) { child.physicalParentId = parent.id; child.parentKind = 'physical' }
  }
  const memberships = new Map()
  const member = (record, parent) => {
    if (!memberships.has(record)) memberships.set(record, new Set())
    const ids = memberships.get(record)
    if (ids.has(parent.id)) return
    ids.add(parent.id); record.electrical.push({ id: parent.id, kind: parent.kind })
  }
  for (const object of objects) {
    const record = graphIds.get(object.id)
    contain(record, reference(object.frame_ref ?? object.parent_ref))
    for (const [field, value] of Object.entries(object)) {
      if (field === 'frame_ref' || field === 'parent_ref') continue
      if (field.endsWith('_refs') || field.endsWith('_ref')) {
        for (const id of field.endsWith('_refs') ? list(value) : [value]) {
          const target = reference(id)
          if (!target) continue
          if (object.kind === 'frame' && field === 'panel_refs') contain(target, record)
          else if (field === 'ordered_panel_refs' || (object.kind === 'zone-el' && field === 'panel_refs')) {
            member(target, record)
          } else if (field === 'electrical_zone_ref' || field === 'inverter_ref') {
            member(record, target)
          }
        }
      }
    }
  }
  for (const object of objects) {
    const record = graphIds.get(object.id), target = reference(object.assignment?.string_ref)
    if (target) member(record, target)
    // Nested references do not imply physical containment.
    const nested = ['matrix', 'sequences', 'panel_assignments', 'input_assignments', 'l1_assignments'].flatMap((key) => list(object[key]))
    while (nested.length) {
      const value = nested.pop()
      if (Array.isArray(value)) { for (const item of value) nested.push(item); continue }
      if (!value || typeof value !== 'object') continue
      for (const [key, ref] of Object.entries(value)) {
        if (key.endsWith('_refs')) { for (const id of list(ref)) reference(id) }
        else if (key.endsWith('_ref') || key === 'inverter_id') reference(ref)
        else if (ref && typeof ref === 'object') nested.push(ref)
      }
    }
  }
  // Iterative three-colour traversal: each parent edge is visited once, even for deep graphs.
  const done = new Set(), ordered = []
  for (const record of records) {
    if (done.has(record)) continue
    const chain = [], visiting = new Map()
    let cursor = record
    while (cursor && !done.has(cursor) && !visiting.has(cursor)) {
      visiting.set(cursor, chain.length); chain.push(cursor)
      cursor = byId.get(cursor.physicalParentId)
    }
    if (cursor && visiting.has(cursor)) {
      for (let i = visiting.get(cursor); i < chain.length; i++) {
        issue('cycle'); chain[i].physicalParentId = layers.get(chain[i]) || null
        chain[i].parentKind = chain[i].physicalParentId ? 'layer-fallback' : null
      }
    }
    for (let i = chain.length - 1; i >= 0; i--) { done.add(chain[i]); ordered.push(chain[i]) }
  }
  // Parents before children for paths; children before parents for aggregated bounds.
  for (const record of ordered) {
    const parent = byId.get(record.physicalParentId)
    record.path = `${parent?.path || (record.kind === 'layer' ? 'drawing / Layers' : 'drawing')} / ${record.name}`
  }
  for (let i = ordered.length - 1; i >= 0; i--) {
    const record = ordered[i], parent = byId.get(record.physicalParentId)
    if (parent && !(parent.kind === 'layer' && blockLayers.has(record))) parent.bounds = union(parent.bounds, record.bounds)
  }
  for (const [record, layer] of layers) {
    const placed = blockLayers.get(record)
    if (placed) {
      for (const [name, bounds] of placed) {
        const group = byId.get(`layer:${name}`)
        if (group) group.bounds = union(group.bounds, bounds)
      }
    } else {
      const group = byId.get(layer)
      group.bounds = union(group.bounds, record.bounds)
    }
  }
  const searchable = []
  for (const record of records) {
    if (!record.layer) {
      record.layer = record.kind === 'layer' ? record.name : (byId.get(layers.get(record))?.name || '')
    }
    if (record.bounds) {
      for (const axis of ['X', 'Y']) if (record.bounds[`min${axis}`] === record.bounds[`max${axis}`]) {
        record.bounds[`min${axis}`] -= 0.5; record.bounds[`max${axis}`] += 0.5
      }
      Object.freeze(record.bounds)
    }
    for (const key of ['aliases', 'electrical', 'handles', 'engineIds']) Object.freeze(record[key])
    Object.freeze(record)
    const typeTerms = [...new Set([record.kind, ...(rawKinds.get(record) || [])].filter(Boolean))]
    searchable.push(Object.freeze({
      record,
      type: typeTerms.join('\0').toLowerCase(),
      layer: String(record.layer || '').toLowerCase(),
      handle: [...record.handles, ...record.engineIds].filter(Boolean).join('\0').toLowerCase(),
      label: [record.name, ...record.aliases, record.path].filter(Boolean).join('\0').toLowerCase(),
    }))
  }
  const filter = (input, { includeLayers = false } = {}) => {
    const raw = String(input ?? '').trim().toLowerCase()
    const strippedHandle = raw.startsWith('0x') ? raw.slice(2) : ''
    const out = []
    for (let i = 0; i < searchable.length; i += 1) {
      const entry = searchable[i]
      if (!includeLayers && entry.record.kind === 'layer') continue
      if (!raw
        || entry.type.includes(raw)
        || entry.layer.includes(raw)
        || entry.handle.includes(raw)
        || (strippedHandle.length > 0 && entry.handle.includes(strippedHandle))
        || entry.label.includes(raw)) {
        out.push(entry.record)
      }
    }
    return out
  }
  const resolve = (input) => {
    const query = String(input ?? '').trim().replace(/^(zoom to |go to )/i, '').trim(), lower = query.toLowerCase()
    let matches = []
    if (query) {
      const exact = byId.get(query) || byHandle.get(handleOf(query))
      matches = exact ? [exact] : records.filter((r) => r.name.toLowerCase() === lower || r.aliases.some((a) => a.toLowerCase() === lower))
      if (!matches.length) matches = records.filter((r) => r.name.toLowerCase().includes(lower) || r.path.toLowerCase().includes(lower))
    }
    matches.sort((a, b) => a.path.localeCompare(b.path) || a.id.localeCompare(b.id))
    return { status: matches.length > 1 ? 'ambiguous' : matches.length ? 'unique' : 'missing', query,
      matches: matches.slice(0, 50), ...(matches.length > 50 ? { truncated: true } : {}) }
  }
  return Object.freeze({ drawingKey, intake, records: Object.freeze(records), byId, byHandle, resolve, filter,
    issues: Object.freeze(Array.from(counts, ([code, count]) => Object.freeze({ code, count }))) })
}

/** Filter an already-built drawing object index by type, layer, handle, or label substring. */
export function filterDrawingObjectIndex(index, query, options = {}) {
  if (!index) return []
  if (typeof index.filter === 'function') return index.filter(query, options)
  const includeLayers = !!options.includeLayers
  const raw = String(query ?? '').trim().toLowerCase()
  const strippedHandle = raw.startsWith('0x') ? raw.slice(2) : ''
  const out = []
  for (const record of list(index.records)) {
    if (!record || (!includeLayers && record.kind === 'layer')) continue
    if (!raw) { out.push(record); continue }
    const type = String(record.kind || '').toLowerCase()
    const layer = String(record.layer || (record.physicalParentId?.startsWith('layer:') ? record.physicalParentId.slice(6) : '')).toLowerCase()
    const handle = [...list(record.handles), ...list(record.engineIds)].join('\0').toLowerCase()
    const label = [record.name, ...list(record.aliases), record.path].filter(Boolean).join('\0').toLowerCase()
    if (type.includes(raw) || layer.includes(raw) || handle.includes(raw)
      || (strippedHandle.length > 0 && handle.includes(strippedHandle)) || label.includes(raw)) {
      out.push(record)
    }
  }
  return out
}
