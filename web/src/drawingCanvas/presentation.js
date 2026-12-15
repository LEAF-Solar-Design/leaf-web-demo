// Read-only adapter for the Lite renderer. Preserve the source rows, handles
// and WCS paths used by Full Studio's tools and editing session.
import { polylineDrawColor } from '../components/entityColor.js'
import { projectAnnotations, tessellateDashedSegments } from './index.js'
import { circlePath } from './geometry.js'
import { hatchGeometry } from './hatch.js'

const list = rows => Array.isArray(rows) ? rows : []
const model = row => row && row.space !== 'paper' && row.modelSpace !== false
  && (!row.layout || String(row.layout).trim().toLowerCase() === 'model')
const positive = n => Number.isFinite(n) && n > 0 ? n : 1
const color = p => p?.rgb ?? p?.aci
const css = n => '#' + n.toString(16).padStart(6, '0')

export function layerColor(entry, fallback) {
  const hex = polylineDrawColor({ color: color(entry) })
  return hex == null ? fallback : css(hex)
}

function styled(row, prop) {
  if (!prop || !row) return row
  const result = { ...row }
  if (prop.rgb || prop.aci != null) result.color = color(prop)
  for (const key of ['linetype', 'lineweight', 'ltscale', 'style', 'height', 'width_factor', 'oblique',
    'halign', 'valign', 'insertion_point', 'alignment_point', 'normal']) {
    if (prop[key] != null) result[key] = prop[key]
  }
  return result
}

// Block child handles are absent from the writer's frozen schema. Resolve
// their appearance by the display locator before expanding each INSERT.
function styledBlocks(blocks, entries, leaders) {
  if (!blocks || Array.isArray(blocks)) return blocks
  const result = Object.assign(Object.create(null), blocks)
  const mutable = name => {
    if (!Object.hasOwn(result, name)) return null
    if (result[name] === blocks[name]) {
      const b = blocks[name]
      result[name] = { ...b, children: [...list(b.children)], extra_children: [...list(b.extra_children)],
        nested_inserts: [...list(b.nested_inserts)] }
    }
    return result[name]
  }
  for (const [handle, p] of Object.entries(entries)) {
    if (!p?.block || !model(p)) continue
    const block = mutable(p.block)
    if (!block) continue
    for (const [field, index] of [['children', p.child_index], ['extra_children', p.extra_child_index],
      ['nested_inserts', p.nested_insert_index]]) {
      const child = block[field][index]
      if (Number.isInteger(index) && child) block[field][index] = styled({ ...child, handle }, p)
    }
  }
  for (const row of leaders) {
    if (row.block && model(row)) mutable(row.block)?.extra_children.push(styled({
      ...row, kind: 'LWPOLYLINE', closed: false,
    }, entries[row.handle]))
  }
  return result
}

export function prepareDrawing(raw, supplement = null) {
  const engine = raw.source === 'engine'
  const view = engine ? supplement || {} : raw
  const props = { ...view.properties, ...view.display_properties }
  const select = collection => list(collection).filter(model).map(row => styled(row, props[row.handle]))
  const leaders = list(view.leaders)
  const entities = {
    ...view, blocks: styledBlocks(view.blocks, view.display_properties || {}, leaders),
    texts: select(view.texts), leaders: select(leaders.filter(row => !row.block)),
    mleaders: select(view.mleaders), dimensions: select(view.dimensions),
    dimensions_display: select(view.dimensions_display), tables: select(view.tables),
    inserts: select(view.inserts).map(ref => ref.attribs ? { ...ref, attribs: select(ref.attribs) } : ref),
  }
  const blocks = projectAnnotations(entities)
  const hatches = []
  let remaining = 500_000
  for (const hatch of select(view.hatches)) {
    if (remaining <= 0) { blocks.truncated++; continue }
    const geometry = hatchGeometry(hatch, Math.min(20000, remaining))
    if (geometry.truncated) blocks.truncated++
    remaining -= geometry.triangles.length / 3 + geometry.segments.length / 3
    hatches.push({ ...hatch, ...geometry })
  }
  const hide = new Set(engine ? view.suppressHandles?.filter(id => blocks.dimensionHandles.has(id)) : [])
  const dimensionSources = new Map()
  const polylines = select(raw.polylines).filter(row => {
    if (!hide.has(row.handle)) return true
    dimensionSources.set(row.handle, row.readOnly ? null : row.sourceHandle ?? row.handle)
    return false
  })
  if (engine) {
    blocks.inserts = list(raw.inserts).filter(model)
    // Only an admitted dimension may proxy its displayed strokes for picking.
    // Some engine dimension types have no schematic to replace.
    for (const path of blocks.polylines) {
      polylines.push({ ...path, readOnly: true, strokeOnly: true })
      if (!path.dimensionPath || !hide.has(path.handle)) continue
      const sourceHandle = dimensionSources.has(path.handle) ? dimensionSources.get(path.handle) : path.handle
      if (sourceHandle) polylines.push({ ...path, sourceHandle, pickOnly: true, strokeOnly: true })
    }
    for (const path of select(view.polylines)) polylines.push({ ...path, readOnly: true, strokeOnly: true })
    blocks.polylines = []
  }
  for (const circle of select(raw.circles)) {
    const path = circlePath(circle)
    if (path) polylines.push(path)
  }
  const data = { ...raw, polylines, circles: [], arcs: select(raw.arcs),
    dimensions: entities.dimensions.filter(d => !blocks.dimensionHandles.has(d.handle)),
    faces3d: [...list(raw.faces3d).filter(model), ...(engine ? select(view.faces3d).map(f => ({ ...f, readOnly: true })) : [])] }
  const patterns = new Map(Object.entries(view.linetypes || {}).map(([name, values]) => [name.toUpperCase(), values]))
  const layer = (name, fallback) => layerColor(view.layer_colors?.[name], fallback)
  const directInk = row => polylineDrawColor(row, row.childHandle ? null : props)
  const isFixedInk = row => directInk(row) != null
  function ink(row, fallback) {
    const direct = directInk(row)
    return direct == null ? layer(row.colorLayer || row.layer, fallback) : css(direct)
  }
  function weight(row) {
    if (!view.lwdisplay) return 1
    const value = row.lineweight ?? props[row.handle]?.lineweight
    const width = value == null || value === -1 ? view.layer_lineweights?.[row.lineweightLayer || row.layer] : value
    // DXF lineweight is in hundredths of a millimetre. Use CSS reference pixels.
    return width > 0 ? Math.min(8, Math.max(1, Math.round(width * 96 / 2540))) : 1
  }
  let dashBudget = 500_000
  function segments(row, z, out) {
    const p = props[row.handle]
    let name = String(row.linetype || p?.linetype || 'BYLAYER').toUpperCase()
    if (name === 'BYLAYER') name = String(view.layer_linetypes?.[row.linetypeLayer || row.layer] || '').toUpperCase()
    const pattern = patterns.get(name)
    if (!Array.isArray(pattern) || !pattern.length || pattern.length > 256 || dashBudget <= 0) return 0
    const before = out.length
    const scale = positive(view.ltscale) * positive(view.celtscale) * positive(row.ltscale ?? p?.ltscale)
    tessellateDashedSegments(row.pts, row.closed, z, pattern, scale, out, Math.min(2000, dashBudget))
    const count = (out.length - before) / 6
    dashBudget -= count
    return count
  }
  return { data, blocks, hatches, ink, isFixedInk, layer, weight, segments, styles: view.text_styles || {} }
}
