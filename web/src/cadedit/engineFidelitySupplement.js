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
  }
  for (const [field, accepts] of Object.entries(collections)) {
    supplement[field] = []
    for (const row of Array.isArray(intake[field]) ? intake[field] : []) {
      const id = handle(row?.handle)
      const entity = live.get(id)
      const dimension = field === 'dimensions_display'
      if (!entity || entity.modelSpace === false || row.space === 'paper'
        || (row.layout && String(row.layout).toLowerCase() !== 'model')
        || !accepts(row) || claimed.has(id)
        || (dimension ? entity.type !== 'DIMENSION' : entity.type !== 'OTHER' || drawn.has(id))) continue
      claimed.add(id)
      supplement[field].push({ ...row, handle: id })
      if (dimension) supplement.suppressHandles.push(id)
    }
  }
  // Metadata stays private too, including properties for engine-drawn paths.
  for (const field of ['layers', 'hidden_layers', 'layer_colors', 'layer_linetypes', 'layer_lineweights', 'linetypes', 'ltscale', 'celtscale', 'lwdisplay', 'text_styles']) {
    if (intake[field] !== undefined) supplement[field] = intake[field]
  }
  // Copy only definitions reachable from admitted dimension displays.
  const definitions = new Map()
  for (const catalog of [intake.blockdefs, intake.blocks]) {
    for (const [name, value] of Array.isArray(catalog)
      ? catalog.map((row) => [row?.name, row]) : Object.entries(catalog || {})) {
      if (name) definitions.set(String(name).toUpperCase(), value)
    }
  }
  supplement.blocks = Object.create(null)
  const pending = supplement.dimensions_display.map((row) => row.block)
  while (pending.length) {
    const name = String(pending.pop() || '').toUpperCase()
    const definition = definitions.get(name)
    if (!definition || Object.hasOwn(supplement.blocks, name)) continue
    supplement.blocks[name] = definition
    for (const child of [...(definition.nested_inserts || []), ...(definition.children || []), ...(definition.extra_children || [])]) {
      if (child?.name) pending.push(child.name)
    }
  }
  for (const field of ['display_properties', 'properties']) {
    supplement[field] = Object.fromEntries(Object.entries(intake[field] || {})
      .filter(([id]) => live.get(handle(id))?.modelSpace !== false && live.get(handle(id)))
      .map(([id, value]) => [handle(id), value]))
  }
  // Detach admitted data once per display revision, never on selection changes.
  return structuredClone(supplement)
}
