// Read-only adapter for the Lite renderer. Preserve the source rows, handles
// and WCS paths used by Full Studio's tools and editing session.
import { polylineDrawColor } from '../components/entityColor.js'
import { verifiedTextLayouts } from '../cadedit/engineFidelitySupplement.js'
import { projectAnnotations, tessellateDashedSegments } from './index.js'
import { circlePath, serverPoint } from './geometry.js'
import { styleTable, textStyle, textWidth, textOblique } from './fonts.js'
import { hatchGeometry } from './hatch.js'
import {
  LARGE_DRAWING_LABEL_CAP,
  countDrawingEntities,
  evaluateLargeDrawing,
  getCachedPreparedDrawing,
} from '../workers/drawingPrepareCodec.js'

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

function layoutContours(paths, indices, layout, prop, styles) {
  const row = styled(layout.row, prop)
  const style = textStyle(styles, row.textstyle ?? row.style)
  const width = textWidth(row.width_factor ?? style.width ?? 1, NaN)
  const oblique = textOblique(row.oblique ?? style.oblique ?? 0, NaN)
  if (!Number.isFinite(width) || !Number.isFinite(oblique)) return
  const shear = Math.tan(oblique * Math.PI / 180)
  const h = row.halign ?? 0, v = row.valign ?? 0
  if (![0, 1, 2].includes(h) || ![0, 1, 2, 3].includes(v)) return
  const origin = serverPoint(layout.origin)
  const anchor = serverPoint(h || v ? row.alignment_point : row.pt ?? row.vertices?.[0])
  const rotation = row.rot ?? row.rotDeg ?? row.rotationDeg ?? layout.rotation
  if (!origin || !anchor || !Number.isFinite(layout.rotation) || !Number.isFinite(rotation)) return
  if (!h && !v && width === 1 && !shear && Math.abs(rotation - layout.rotation) <= 1e-6) return

  // Undo the engine baseline first. Measure the entire sheared run, including
  // holes, before choosing a single justification offset for every contour.
  const from = layout.rotation * (Math.PI / 180), to = rotation * (Math.PI / 180)
  const cos = Math.cos(from), sin = Math.sin(from)
  const outCos = Math.cos(to), outSin = Math.sin(to)
  let left = Infinity, right = -Infinity, bottom = Infinity, top = -Infinity
  const contours = []
  for (const index of indices) {
    const path = paths[index]
    if (path.layer !== row.layer || path.strokeOnly !== true || path.closed !== false || path.readOnly
      || path.pickOnly || path.hidden || path.invisible || path.clipped || path.truncated
      || !Array.isArray(path.pts) || path.pts.length < 2) return
    // The engine repeats the first sample at the end of every glyph path.
    const first = path.pts[0], last = path.pts[path.pts.length - 1]
    if (!first || !last || first[0] !== last[0] || first[1] !== last[1]) return
    const points = []
    for (const p of path.pts) {
      if (!serverPoint(p) || p[2] !== origin[2]) return
      const dx = p[0] - origin[0], dy = p[1] - origin[1]
      const y = dy * cos - dx * sin
      const x = (dx * cos + dy * sin) * width + y * shear
      left = Math.min(left, x)
      right = Math.max(right, x)
      bottom = Math.min(bottom, y)
      top = Math.max(top, y)
      points.push([x, y, p[2]])
    }
    contours.push(points)
  }
  const offsetX = h === 2 ? right : h === 1 ? (left + right) / 2 : 0
  const offsetY = v === 3 ? top : v === 2 ? (bottom + top) / 2 : v === 1 ? bottom : 0
  for (const points of contours) {
    for (const p of points) {
      const x = p[0] - offsetX, y = p[1] - offsetY
      p[0] = anchor[0] + x * outCos - y * outSin
      p[1] = anchor[1] + x * outSin + y * outCos
      if (!Number.isFinite(p[0]) || !Number.isFinite(p[1])) return
    }
  }
  indices.forEach((index, i) => { paths[index] = { ...paths[index], pts: contours[i] } })
}

function layoutEngineText(raw, view, paths, props) {
  const layouts = verifiedTextLayouts(raw, view)
  if (!layouts?.size) return
  const styles = styleTable(view.text_styles)
  const groups = new Map()
  paths.forEach((path, index) => {
    if (!layouts.has(path.handle) || path.childHandle != null || path.sourceHandle != null
      || path.block || path.blockChild || path.ownerBlock) return
    if (!groups.has(path.handle)) groups.set(path.handle, [])
    groups.get(path.handle).push(index)
  })
  for (const [id, indices] of groups) layoutContours(paths, indices, layouts.get(id), props[id], styles)
}

function simplifiedCirclePath(row) {
  const center = serverPoint(row?.c ?? row?.center)
  const r = row?.r ?? row?.radius
  if (!center || !Number.isFinite(r) || r <= 0) return null
  const count = 8
  const pts = Array.from({ length: count }, (_, i) => {
    const angle = (i / count) * Math.PI * 2
    return [center[0] + r * Math.cos(angle), center[1] + r * Math.sin(angle), center[2]]
  })
  return { ...row, layer: row.layer || '0', pts, closed: true }
}

export function prepareDrawingData(raw, supplement = null) {
  const engine = raw.source === 'engine'
  const view = engine ? supplement || {} : raw
  const entityCount = countDrawingEntities(raw, engine ? supplement : null)
  const largeDrawing = raw.largeDrawing?.simplified ? raw.largeDrawing : evaluateLargeDrawing(entityCount)
  const simplified = Boolean(largeDrawing?.simplified)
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
  if (simplified && blocks.labels.length > LARGE_DRAWING_LABEL_CAP) {
    blocks.truncated += blocks.labels.length - LARGE_DRAWING_LABEL_CAP
    blocks.labels = blocks.labels.slice(0, LARGE_DRAWING_LABEL_CAP)
  }
  const hatches = []
  if (!simplified) {
    let remaining = 500_000
    for (const hatch of select(view.hatches)) {
      if (remaining <= 0) { blocks.truncated++; continue }
      const geometry = hatchGeometry(hatch, Math.min(20000, remaining))
      if (geometry.truncated) blocks.truncated++
      remaining -= geometry.triangles.length / 3 + geometry.segments.length / 3
      hatches.push({ ...hatch, ...geometry })
    }
  } else if (list(view.hatches).length) {
    blocks.truncated += list(view.hatches).filter(model).length
  }
  const hide = new Set(engine ? view.suppressHandles?.filter(id => blocks.dimensionHandles.has(id)) : [])
  const dimensionSources = new Map()
  const polylines = select(raw.polylines).filter(row => {
    if (!hide.has(row.handle)) return true
    dimensionSources.set(row.handle, row.readOnly ? null : row.sourceHandle ?? row.handle)
    return false
  })
  if (engine) {
    layoutEngineText(raw, view, polylines, props)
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
  const sampleCircle = simplified ? simplifiedCirclePath : circlePath
  for (const circle of select(raw.circles)) {
    const path = sampleCircle(circle)
    if (path) polylines.push(path)
  }
  const data = { ...raw, polylines, circles: [], arcs: select(raw.arcs),
    dimensions: entities.dimensions.filter(d => !blocks.dimensionHandles.has(d.handle)),
    faces3d: [...list(raw.faces3d).filter(model), ...(engine ? select(view.faces3d).map(f => ({ ...f, readOnly: true })) : [])],
    ...(largeDrawing ? { largeDrawing } : {}) }
  return { data, blocks, hatches, styles: view.text_styles || {}, simplified, largeDrawing }
}

export function attachDrawingHelpers(prepared, raw, supplement = null) {
  const engine = raw.source === 'engine'
  const view = engine ? supplement || {} : raw
  const props = { ...view.properties, ...view.display_properties }
  const patterns = new Map(Object.entries(view.linetypes || {}).map(([name, values]) => [name.toUpperCase(), values]))
  const layer = (name, fallback) => layerColor(view.layer_colors?.[name], fallback)
  const directInk = row => polylineDrawColor(row, row.childHandle ? null : props)
  const isFixedInk = row => directInk(row) != null
  function ink(row, fallback) {
    const direct = directInk(row)
    return direct == null ? layer(row.colorLayer || row.layer, fallback) : css(direct)
  }
  function weight(row) {
    if (prepared.simplified || !view.lwdisplay) return 1
    const value = row.lineweight ?? props[row.handle]?.lineweight
    const width = value == null || value === -1 ? view.layer_lineweights?.[row.lineweightLayer || row.layer] : value
    // DXF lineweight is in hundredths of a millimetre. Use CSS reference pixels.
    return width > 0 ? Math.min(8, Math.max(1, Math.round(width * 96 / 2540))) : 1
  }
  let dashBudget = 500_000
  function segments(row, z, out) {
    if (prepared.simplified) return 0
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
  return {
    data: prepared.data,
    blocks: prepared.blocks,
    hatches: prepared.hatches,
    ink,
    isFixedInk,
    layer,
    weight,
    segments,
    styles: prepared.styles || {},
    largeDrawing: prepared.largeDrawing || null,
  }
}

export function prepareDrawing(raw, supplement = null) {
  const cached = getCachedPreparedDrawing(raw, supplement)
  const prepared = cached || prepareDrawingData(raw, supplement)
  return attachDrawingHelpers(prepared, raw, supplement)
}
