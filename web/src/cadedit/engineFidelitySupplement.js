// Private display data only. Match the identity captured at the verified load.
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const nonempty = (value) => typeof value === 'string' && value.length > 0
const handle = (value) => typeof value === 'string' && /^[0-9a-f]{1,16}$/i.test(value)
  ? BigInt(`0x${value}`).toString(16).toUpperCase() : null

export function fidelitySourceKey(identity) {
  if (identity?.kind === 'project') {
    const fields = ['organization_id', 'project_id', 'drawing_id', 'input_version_id']
    if (fields.every((key) => typeof identity[key] === 'string' && UUID.test(identity[key]))) {
      return 'project:' + JSON.stringify(fields.map((key) => identity[key]))
    }
  }
  if (identity?.kind === 'head' && nonempty(identity.sourceKey) && nonempty(identity.drawingId)
    && Number.isSafeInteger(identity.version) && identity.version > 0) {
    return JSON.stringify(['head', identity.sourceKey, identity.drawingId, identity.version])
  }
  return null
}

// A later projection can reuse the document ID and handles. Only the exact
// intake paired at load may consume these baseline coordinates.
const textSources = new WeakMap()
export function verifiedTextLayouts(raw, supplement) {
  return textSources.get(supplement) === raw ? supplement.textLayouts : null
}

function visibleText(row) {
  return row && row.modelSpace !== false && (!row.space || row.space === 'model')
    && (!row.layout || String(row.layout).trim().toLowerCase() === 'model')
    && !row.hidden && !row.invisible && row.visible !== false && !row.clipped && !row.truncated
    && !row.block && !row.blockChild && !row.ownerBlock && row.childHandle == null && row.sourceHandle == null
    && row.source_child_index == null && row.child_index == null && row.extra_child_index == null
    && ['normal', 'nrm', 'extrusion'].every(key => {
      if (!Object.hasOwn(row, key)) return true
      const n = row[key]
      return Array.isArray(n) && n.length === 3 && n[0] === 0 && n[1] === 0 && n[2] === 1
    })
}

function validTextProperties(catalog, id, layer) {
  // Missing metadata is allowed. An explicit null marks an ambiguous handle.
  if (!Object.hasOwn(catalog, id)) return true
  const prop = catalog[id]
  return prop !== null && typeof prop === 'object' && !Array.isArray(prop) && visibleText(prop)
    && (!Object.hasOwn(prop, 'handle') || handle(prop.handle) === id)
    && (!Object.hasOwn(prop, 'kind') || prop.kind === 'TEXT')
    && (!Object.hasOwn(prop, 'layer') || prop.layer === layer)
}

function textLayouts(intake, raw, live, supplement, ambiguous) {
  const layouts = new Map()
  if (raw.source !== 'engine' || (intake.source != null && intake.source !== 'server')
    || raw.clipped || raw.truncated || raw.diagnostics?.truncated || intake.clipped || intake.truncated || intake.texts_truncated
    || !Array.isArray(intake.texts)) return layouts
  const hidden = new Set((Array.isArray(intake.hidden_layers) ? intake.hidden_layers : [])
    .map(name => String(name).toLowerCase()))
  const seen = new Set()
  for (const row of intake.texts) {
    const id = handle(row?.handle)
    const entity = live.get(id)
    if (entity?.type !== 'TEXT' || ambiguous.has(id)) continue
    // Count even rejected rows so a duplicate can never win by ordering.
    if (seen.has(id)) { layouts.delete(id); continue }
    seen.add(id)
    if (row.kind !== 'TEXT' || !visibleText(entity) || !visibleText(row)
      || !nonempty(entity.text) || row.text !== entity.text || !nonempty(entity.layer)
      || row.layer !== entity.layer || hidden.has(row.layer.toLowerCase())
      || !validTextProperties(supplement.display_properties, id, row.layer)
      || !validTextProperties(supplement.properties, id, row.layer)) continue
    layouts.set(id, { row, origin: entity.vertices?.[0], rotation: entity.rotationDeg ?? 0 })
  }
  return layouts
}

/** Source = { intake, identity }. Rows retain their server schema. */
export function engineFidelitySupplement(session, source, engineIntake) {
  const { intake, identity } = source || {}
  const key = fidelitySourceKey(identity)
  const version = identity?.kind === 'project' ? identity.input_version_id : identity?.version
  if (!key || key !== session.documentSourceIdentity || !intake || intake.source === 'engine'
    || !session.engineParsed || session.documentOrigin !== 'head' || session.busy || session.errorKind
    || session.dirty !== false || session.committedVersion !== version
    || !session.documentLoadIdentity || engineIntake?.documentId !== session.documentId
    || !Array.isArray(session.entities) || session.entities !== session.committedEntities) return null

  const live = new Map()
  for (const entity of session.entities) {
    // Worker IDs are decimal handle values, never hex strings.
    if (!/^\d{1,20}$/.test(String(entity?.id))) continue
    const id = BigInt(entity.id).toString(16).toUpperCase()
    live.set(id, live.has(id) ? null : entity)
  }
  const drawn = new Set(['polylines', 'inserts', 'faces3d'].flatMap((field) =>
    (engineIntake[field] || []).map((row) => handle(row.handle)).filter(Boolean)))
  const claimed = new Set()
  const supplement = { suppressHandles: [] }
  const collections = {
    texts: (row) => row.kind === 'MTEXT',
    hatches: () => true,
    polylines: () => true,
    faces3d: () => true,
    dimensions_display: () => true,
    leaders: () => true,
    mleaders: () => true,
  }
  for (const [field, accepts] of Object.entries(collections)) {
    supplement[field] = []
    for (const row of Array.isArray(intake[field]) ? intake[field] : []) {
      const id = handle(row?.handle)
      const entity = live.get(id)
      const dimension = field === 'dimensions_display'
      const mleader = field === 'mleaders'
      if (!entity || entity.modelSpace === false || row.space === 'paper'
        || (row.layout && String(row.layout).toLowerCase() !== 'model')
        || !accepts(row) || claimed.has(id)
        || (dimension ? entity.type !== 'DIMENSION'
          : mleader ? (entity.type !== 'MLEADER' && entity.type !== 'OTHER') || drawn.has(id)
          : entity.type !== 'OTHER' || drawn.has(id))) continue
      claimed.add(id)
      supplement[field].push({ ...row, handle: id })
      if (dimension) supplement.suppressHandles.push(id)
    }
  }
  // Metadata stays private too, including properties for engine-drawn paths.
  for (const field of ['layers', 'hidden_layers', 'layer_colors', 'layer_linetypes', 'layer_lineweights', 'linetypes', 'ltscale', 'celtscale', 'lwdisplay', 'text_styles']) {
    if (intake[field] !== undefined) supplement[field] = intake[field]
  }
  // Copy only definitions reachable from admitted dimension displays and callout mleaders.
  const definitions = new Map()
  for (const catalog of [intake.blockdefs, intake.blocks]) {
    for (const [name, value] of Array.isArray(catalog)
      ? catalog.map((row) => [row?.name, row]) : Object.entries(catalog || {})) {
      if (name) definitions.set(String(name).toUpperCase(), value)
    }
  }
  supplement.blocks = Object.create(null)
  const pending = [
    ...supplement.dimensions_display.map((row) => row.block),
    ...supplement.mleaders.map((row) => row.block_content?.name),
  ]
  while (pending.length) {
    const name = String(pending.pop() || '').toUpperCase()
    const definition = definitions.get(name)
    if (!definition || Object.hasOwn(supplement.blocks, name)) continue
    supplement.blocks[name] = definition
    for (const child of [...(definition.nested_inserts || []), ...(definition.children || []), ...(definition.extra_children || [])]) {
      if (child?.name) pending.push(child.name)
    }
  }
  const ambiguous = new Set()
  for (const field of ['display_properties', 'properties']) {
    supplement[field] = {}
    for (const [key, value] of Object.entries(intake[field] || {})) {
      const id = handle(key)
      const entity = live.get(id)
      if (!entity || entity.modelSpace === false) continue
      if (Object.hasOwn(supplement[field], id)) ambiguous.add(id)
      supplement[field][id] = value
    }
  }
  const layouts = textLayouts(intake, engineIntake, live, supplement, ambiguous)
  if (layouts.size) supplement.textLayouts = layouts
  // Detach admitted data once per display revision, never on selection changes.
  const detached = structuredClone(supplement)
  if (layouts.size) textSources.set(detached, engineIntake)
  return detached
}
