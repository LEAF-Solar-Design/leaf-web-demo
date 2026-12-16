// Lite's buildEmulatorDrawingSeed, adapted to the active Full Studio model.
// The service counts compact JSON with each non-ASCII UTF-16 unit escaped.
export const MAX_SEED_BYTES = 448 * 1024
export function compactBytes(value) {
  const json = JSON.stringify(value)
  return json.length + (json.match(/[^\x20-\x7e]/g)?.length ?? 0) * 5
}

const rows = value => Array.isArray(value) ? value : []
const point = p => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1])
const handleKey = h => typeof h === 'string' && /^[0-9a-f]{1,15}$/i.test(h)
  ? h.toUpperCase().replace(/^0+/, '') : ''
const layerOf = row => typeof row.layer === 'string' && row.layer.trim() ? row.layer : '0'
const tooLarge = () => new Error('This drawing is too large for a full simulation. Try a smaller drawing or test in AutoCAD.')

export function buildEmulatorDrawingSeed(intake, visibleLayers = {}) {
  if (!intake) throw new Error('Open a drawing to test this tool.')
  const hidden = new Set(rows(intake.hidden_layers))
  const shown = name => visibleLayers?.[name] ?? !hidden.has(name)
  const visible = row => row && row.space !== 'paper' && row.modelSpace !== false
    && (!row.layout || String(row.layout).toLowerCase() === 'model')
    && !row.hidden && !row.invisible && row.visible !== false && !row.erased && shown(layerOf(row))
  if (intake.faces3d_truncated > 0 || intake.faces3d_invalid > 0) {
    throw new Error('Some model-space 3DFACE objects could not be loaded. Open a DXF without those faces or test in AutoCAD.')
  }
  if (rows(intake.faces3d).some(visible)) {
    throw new Error('Studio cannot simulate 3DFACE objects. Hide their layers or test in AutoCAD.')
  }
  if (intake.truncated > 0) throw tooLarge()
  const seed = { layers: [], polylines: [], inserts: [] }
  let remaining = MAX_SEED_BYTES - compactBytes(seed)
  function add(list, row) {
    remaining -= compactBytes(row) + (list.length ? 1 : 0)
    if (remaining < 0) throw tooLarge()
    list.push(row)
  }
  const layers = new Set()
  function includeLayer(name) {
    if (typeof name !== 'string' || !name.trim() || layers.has(name)) return
    layers.add(name)
    add(seed.layers, { name })
  }
  includeLayer('0')
  for (const layer of rows(intake.layers)) {
    const name = typeof layer === 'string' ? layer : layer?.name
    if (shown(name)) includeLayer(name)
  }
  const handles = new Set()
  function entity(row) {
    const layer = layerOf(row)
    includeLayer(layer)
    const key = handleKey(row.handle)
    if (!key) return { layer }
    if (handles.has(key)) throw new Error('The drawing contains duplicate object handles. Test in AutoCAD.')
    handles.add(key)
    return { layer, handle: row.handle }
  }
  const unsupportedCurve = () => new Error('Studio cannot simulate curved objects in this drawing. Use a DXF with straight polylines and block inserts or test in AutoCAD.')
  for (const kind of ['circles', 'arcs', 'splines', 'ellipses', 'beam_ellipses']) {
    if (rows(intake[kind]).some(visible)) throw unsupportedCurve()
  }
  for (const pl of rows(intake.polylines)) {
    // Expanded block graphics share their parent's handle and are display-only.
    if (!visible(pl) || pl.sourceHandle) continue
    // Even a single engine path can represent a sampled circle or a line.
    if (intake.source === 'engine') {
      throw new Error('Studio cannot identify the original objects from this drawing preview. Open a DXF with straight polylines and block inserts or test in AutoCAD.')
    }
    const dxfType = pl.dxfType ?? pl.dxf_type
    const flags = Number.isInteger(pl.flags) ? pl.flags : 0
    if (dxfType === 'POLYLINE' && (flags & (16 | 64))) {
      throw new Error('Studio cannot simulate polygon meshes or polyface meshes. Hide their layers or test in AutoCAD.')
    }
    if (rows(pl.bulges).some(b => b !== 0) || (dxfType === 'POLYLINE' && (flags & (2 | 4)))) throw unsupportedCurve()
    // DXF lines and sampled splines and ellipses can also arrive without a type.
    if (!['POLYLINE', 'LWPOLYLINE'].includes(dxfType)) {
      throw new Error('Studio can simulate only straight DXF polylines and block inserts. This drawing contains an unsupported or unidentified path. Test in AutoCAD.')
    }
    if (!Array.isArray(pl.pts) || pl.pts.length < 2 || !pl.pts.every(point)) continue
    if (pl.pts.length * 6 > remaining) throw tooLarge()
    add(seed.polylines, { ...entity(pl), points: pl.pts.map(p => Number.isFinite(p[2]) ? p.slice(0, 3) : p.slice(0, 2)),
      closed: Boolean(pl.closed ?? (flags & 1)),
      dxfType,
      ...(Number.isInteger(pl.flags) ? { flags } : {}),
      ...(Array.isArray(pl.bulges) && pl.bulges.every(Number.isFinite) ? { bulges: pl.bulges } : {}),
      ...(Number.isFinite(pl.elevation) ? { elevation: pl.elevation } : {}) })
  }
  for (const ins of rows(intake.inserts)) {
    if (!visible(ins) || typeof ins.name !== 'string' || !ins.name.trim() || ins.name.length > 255) continue
    const pt = ins.pt ?? [ins.x, ins.y, ins.z ?? 0]
    if (!point(pt) || (pt.length > 2 && !Number.isFinite(pt[2]))) continue
    const attributes = ins.attribs ?? ins.tags
    const tags = Array.isArray(attributes) ? attributes
      : attributes && typeof attributes === 'object' ? Object.entries(attributes).map(([tag, text]) => ({ tag, text })) : []
    const attribs = tags.filter(a => visible({ ...a, layer: a?.layer || ins.layer }) && typeof a?.tag === 'string' && typeof a.text === 'string')
      .map(({ tag, text }) => ({ tag, text }))
    const rotation = ins.rotation ?? (intake.source === 'engine' && Number.isFinite(ins.rot) ? ins.rot * Math.PI / 180 : ins.rot)
    add(seed.inserts, { ...entity(ins), name: ins.name, position: [pt[0], pt[1], pt[2] ?? 0],
      ...(Number.isFinite(rotation) ? { rotation } : {}),
      ...(Array.isArray(ins.scale) && ins.scale.length >= 2 && ins.scale.every(Number.isFinite) ? { scale: ins.scale.slice(0, 3) } : {}),
      ...(attribs.length ? { attribs } : {}) })
  }
  return seed
}

// V7 in server/branch_tools/package_check.py allows more types than the seed can represent.
const pickTypes = new Set([
  'LWPOLYLINE', 'POLYLINE', 'LINE', 'ARC', 'CIRCLE', 'INSERT', 'TEXT', 'MTEXT', 'HATCH', 'POINT',
  'SPLINE', 'ELLIPSE', 'SOLID', '3DFACE', '3DSOLID', 'REGION', 'RAY', 'XLINE', 'DIMENSION', 'LEADER',
  'MULTILEADER',
])

function validatePick(field) {
  const spec = field.canvasPick
  if (field.type !== 'string' || !spec || typeof spec !== 'object' || Array.isArray(spec)
    || Object.keys(spec).some(key => !['prompt', 'dxf', 'closed', 'implied'].includes(key))
    || typeof spec.prompt !== 'string' || !spec.prompt.trim() || spec.prompt.length > 120
    || /[\p{C}\p{Zl}\p{Zp}]/u.test(spec.prompt)
    || !Array.isArray(spec.dxf) || !spec.dxf.length || spec.dxf.length > 16
    || !spec.dxf.every(name => pickTypes.has(name)) || new Set(spec.dxf).size !== spec.dxf.length
    || ['closed', 'implied'].some(key => Object.hasOwn(spec, key) && typeof spec[key] !== 'boolean')) {
    throw new Error('Invalid x-leaf-pick for ' + field.name + '. Check the pick declaration or test in AutoCAD.')
  }
}

function seedObject(seed, selectedHandle) {
  const key = handleKey(selectedHandle)
  if (!key) return null
  const matches = row => handleKey(row.handle) === key
  const polyline = seed.polylines.find(matches)
  if (polyline) return { handle: key, type: polyline.dxfType, closed: Boolean(polyline.closed) }
  if (seed.inserts.some(matches)) return { handle: key, type: 'INSERT', closed: false }
  return null
}

// Resolves the initial canvas selection for a tool run.
// Required x-leaf-pick fields refuse missing or incompatible selections; optional
// x-leaf-pick fields omit incompatible selections with a quiet note instead of blocking.
export function resolveInitialPick(seed, selectedHandle, field) {
  if (field) validatePick(field)
  if (selectedHandle == null || selectedHandle === '') {
    if (field?.required) throw new Error(field.canvasPick.prompt + '. Select a visible model object and test again.')
    return { handle: null, note: '' }
  }
  const found = seedObject(seed, selectedHandle)
  if (!field) return { handle: found ? found.handle : null, note: '' }
  if (!found) {
    if (field.required) {
      throw new Error('Select a visible model polyline or block insert and test again, or test in AutoCAD.')
    }
    return {
      handle: null,
      note: 'Omitted optional ' + field.name + ': selected object is not a visible model polyline or block insert.',
    }
  }
  const spec = field.canvasPick
  if (!spec.dxf.includes(found.type)) {
    if (field.required) {
      throw new Error('Selected ' + found.type + '. Select ' + spec.dxf.join(' or ') + ' for ' + field.name + ' or test in AutoCAD.')
    }
    return {
      handle: null,
      note: 'Omitted optional ' + field.name + ': selected ' + found.type + ', expected ' + spec.dxf.join(' or ') + '.',
    }
  }
  if (spec.closed && !found.closed) {
    if (field.required) {
      throw new Error('Select a closed polyline for ' + field.name + ' or test in AutoCAD.')
    }
    return {
      handle: null,
      note: 'Omitted optional ' + field.name + ': selected polyline is open, expected a closed polyline.',
    }
  }
  return { handle: found.handle, note: '' }
}

// Resolves a canvas pick answering an interactive entity or selection prompt.
export function resolvePromptPick(seed, selectedHandle) {
  if (selectedHandle == null || selectedHandle === '') return null
  const found = seedObject(seed, selectedHandle)
  if (!found) {
    throw new Error('Select a visible model polyline or block insert and test again, or test in AutoCAD.')
  }
  return found.handle
}

export function selectedObject(seed, selectedHandle, field, { impliedOnly = false } = {}) {
  if (field) return resolveInitialPick(seed, selectedHandle, field).handle
  return impliedOnly ? resolveInitialPick(seed, selectedHandle, null).handle : resolvePromptPick(seed, selectedHandle)
}

// Named indices also work when the command consumed optional prompts first.
export function objectPrompt(env, answers) {
  const result = env?.result
  if (env?.ok !== false || result?.host !== 'branch' || result.emulated !== true
    || result.error_code !== 'prompt_required') return null
  const prompt = result.prompt
  if (!['entity', 'selection'].includes(prompt?.kind) || !Number.isInteger(prompt.index)
    || prompt.index < 0 || prompt.index >= 16 || Object.hasOwn(answers, prompt.index)
    || Object.keys(answers).length >= 8) return null
  return prompt
}
