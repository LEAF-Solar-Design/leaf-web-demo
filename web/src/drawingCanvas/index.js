// Adapted from leaf-studio 8866e851 (Lite), lib/intake.ts block projection
// and normalizeIntake annotation collection. No visibility filtering or bounds.
import { MAX_POINTS, finiteNum, serverPoint, serverBlockChild, ocsBasisForNormal, ocsToWcs } from './geometry.js'
import { styleTable, textStyle, textWidth, textOblique } from './fonts.js'
import { MAX_CLIP_EDGE_CHECKS, prepareBlockClip } from '../cadedit/clipBlockPolyline.js'
export { paintLabels, projectLabelsToScreen, tessellateDashedSegments } from './labels.js'

// Preserve off-screen labels until the camera cull. Paint at most 2,000.
const MAX_LABELS = 50_000
const MAX_CELLS = 1000
const rows = value => Array.isArray(value) ? value : []
const visibleEntity = row => row && row.space !== 'paper' && row.modelSpace !== false
  && row.invisible !== true && row.invisible !== 1
const kindOf = row => String(row?.kind === 'OTHER' ? row.type : row?.kind ?? row?.type ?? '').toUpperCase()
const tagOf = row => String(row?.tag ?? '').toUpperCase()
const handleOf = row => String(row?.handle ?? row?.sourceHandle ?? '')

// Decode DXF AcCmEntityColor (group 93) into the appearance schema:
// 0xc0 = ByLayer (undefined), 0xc1 = ByBlock (0), 0xc2 = RGB, 0xc3 = ACI.
function decodeAcCmColor(value) {
  if (!Number.isInteger(value) || value < -0x80000000 || value > 0xffffffff) return undefined
  const raw = value >>> 0
  const method = (raw >>> 24) & 0xff
  if (method === 0xc1) return 0
  if (method === 0xc0) return undefined
  if (method === 0xc2) return [(raw >>> 16) & 0xff, (raw >>> 8) & 0xff, raw & 0xff]
  if (method === 0xc3) {
    const aci = raw & 0xff
    return aci === 0 ? 0 : aci >= 1 && aci <= 255 ? aci : undefined
  }
  return undefined
}

// Keep ACI indices and RGB triples, not CSS colors. ByLayer stays unresolved.
// ByBlock inherits the containing reference's effective value. Layer 0 inherits
// that reference's layer. Other child layers and explicit appearance win.
function appearance(row, parent = {}) {
  const layer = row.layer && row.layer !== '0' ? row.layer : parent.layer || '0'
  const own = row.trueColor ?? row.color ?? row.aci
  const byBlockColor = own === 0 || String(own).toUpperCase() === 'BYBLOCK'
  const color = byBlockColor ? parent.color : own
  const out = { layer }
  if (color !== undefined && color !== null) out.color = color
  if (byBlockColor) out.colorLayer = parent.colorLayer || parent.layer || layer
  for (const key of ['linetype', 'lineweight', 'ltscale']) {
    const value = row[key]
    const byBlock = String(value).toUpperCase() === 'BYBLOCK' || (key === 'lineweight' && value === -2)
    if (byBlock ? parent[key] !== undefined : value !== undefined) out[key] = byBlock ? parent[key] : value
    if (byBlock) out[`${key}Layer`] = parent[`${key}Layer`] || parent.layer || layer
  }
  return out
}

function labelOf(row, source, styles) {
  if (!visibleEntity(row)) return null
  const text = typeof row.text === 'string' ? row.text.replace(/^\\A\d+;/, '').replace(/\\P/g, '\n').trim() : ''
  const style = textStyle(styles, row.textstyle ?? row.style)
  const isText = ['TEXT', 'ATTRIB', 'ATTDEF'].includes(kindOf(row))
  const anchor = value => {
    const p = serverPoint(value)
    const basis = ocsBasisForNormal(row.normal ?? row.nrm ?? [0, 0, 1])
    return p && basis ? ocsToWcs(p, basis) : p
  }
  const aligned = isText && (row.halign || row.valign)
  const fit = isText && [3, 5].includes(row.halign)
  const start = fit ? anchor(row.insertion_point) : null
  const end = aligned ? anchor(row.alignment_point) : null
  const pt = (fit && start && end ? start : end) || serverPoint(row.pt ?? row.vertices?.[0])
  if (!text || !pt || ((kindOf(row) === 'ATTRIB' || kindOf(row) === 'ATTDEF') && (row.flags & 1))) return null
  const lines = Array.isArray(row.lines) ? row.lines.filter(line => typeof line === 'string') : text.split('\n')
  return {
    text: text.replace(/\n/g, ' '), lines, pt,
    height: finiteNum(row.height) && row.height > 0 ? row.height : textWidth(style.height, 2.5),
    rotDeg: row.rot ?? row.rotDeg ?? row.rotationDeg ?? 0,
    width: isText ? undefined : row.width, attach: row.attach,
    bgMask: row.bg_mask === true || row.bgMask === true,
    bgOffset: row.bg_offset ?? row.bgOffset,
    style: row.textstyle ?? row.style,
    width_factor: textWidth(row.width_factor, textWidth(style.width)),
    oblique: textOblique(row.oblique, textOblique(style.oblique)),
    halign: isText ? row.halign : undefined, valign: isText ? row.valign : undefined,
    fitEnd: fit && start && end ? end : undefined,
    ...appearance(row), handle: handleOf(row), source,
  }
}

// Lite's INSERT convention: pt/rot uses degrees; legacy x/y/rotation uses
// radians. DXF array spacing rotates but is not multiplied by insert scale.
function referenceFrames(row, definition) {
  const positioned = Array.isArray(row.pt)
  const ip = serverPoint(positioned ? row.pt : row.ip ?? [row.x, row.y, row.z ?? 0])
  const base = serverPoint(definition.base ?? [0, 0, 0])
  const scale = row.scale ?? [1, 1, 1]
  const rotation = row.rotationDeg ?? ((row.rot ?? row.rotation ?? 0) * (positioned ? 1 : 180 / Math.PI))
  const normal = row.nrm ?? row.normal ?? [0, 0, 1]
  const columns = row.columns ?? 1, countRows = row.rows ?? 1
  const dx = row.columnSpacing ?? row.column_spacing ?? 0
  const dy = row.rowSpacing ?? row.row_spacing ?? 0
  if (!ip || !base || definition.baseUnknown || !Array.isArray(scale) || ![2, 3].includes(scale.length)
    || !scale.every(finiteNum) || !finiteNum(rotation) || !Array.isArray(normal) || normal.length !== 3
    || !normal.every(finiteNum) || !finiteNum(Math.hypot(...normal)) || Math.hypot(...normal) <= 1e-12
    || !Number.isSafeInteger(columns) || columns < 1 || !Number.isSafeInteger(countRows) || countRows < 1
    || !finiteNum(dx) || !finiteNum(dy)) return null
  const basis = ocsBasisForNormal(normal)
  const cos = Math.cos(rotation * Math.PI / 180), sin = Math.sin(rotation * Math.PI / 180)
  const vector = p => basis ? ocsToWcs(p, basis) : p
  const dxfArray = (row.column_spacing !== undefined || row.row_spacing !== undefined)
    && row.columnSpacing == null && row.rowSpacing == null
  const total = columns * countRows
  return { total, frames: Array.from({ length: Math.min(total, MAX_CELLS) }, (_, cell) => {
    const x = (cell % columns) * dx, y = Math.floor(cell / columns) * dy
    const offset = dxfArray ? vector([x * cos - y * sin, x * sin + y * cos, 0]) : [x, y, 0]
    return {
      heightScale: Math.max(Math.abs(scale[0]), Math.abs(scale[1])) || 1,
      rotation,
      point(p) {
        const x = (p[0] - base[0]) * scale[0], y = (p[1] - base[1]) * scale[1]
        const v = vector([x * cos - y * sin, x * sin + y * cos, ((p[2] ?? 0) - base[2]) * (scale[2] ?? 1)])
        return v.map((n, axis) => n + ip[axis] + offset[axis])
      },
    }
  }) }
}

/**
 * Return only annotation/block paths, fallback insert markers and world labels.
 * Never feed top-level intake.polylines here: engine/bridge paths are expanded.
 * truncated counts rejected work units, not an exact count of missing entities.
 */
export function projectAnnotations(intake = {}) {
  intake ??= {}
  const result = { polylines: [], inserts: [], labels: [], truncated: 0, dimensionHandles: new Set() }
  let points = 0, visits = 0, sampledPoints = 0
  const cache = new WeakMap()
  const styles = styleTable(intake.text_styles)
  const definitions = new Map()
  // No 500-definition cut: late anonymous *D and dynamic *U blocks matter.
  for (const catalog of [intake.blockdefs, intake.blocks]) {
    if (Array.isArray(catalog)) {
      for (const def of catalog) if (def?.name) definitions.set(String(def.name).toUpperCase(), def)
    } else if (catalog && typeof catalog === 'object') {
      for (const name of Object.keys(catalog)) definitions.set(name.toUpperCase(), catalog[name])
    }
  }
  const clipBudget = { remaining: MAX_CLIP_EDGE_CHECKS }
  const clips = new Map()
  const clipFor = row => {
    const handle = handleOf(row).toUpperCase()
    if (!handle) return undefined
    const record = intake.insert_clips?.[handle]
    if (record === undefined) return undefined
    if (!clips.has(handle)) {
      const clip = prepareBlockClip(record, clipBudget)
      clips.set(handle, clip && { clip, clipPoints: record.points })
    }
    return clips.get(handle)
  }
  const spend = () => {
    if (++visits <= MAX_POINTS) return true
    result.truncated++
    return false
  }
  const identity = (row, owner, insert) => ({
    handle: handleOf(owner || row),
    sourceHandle: String(owner?.sourceHandle ?? owner?.handle ?? row.sourceHandle ?? row.handle ?? ''),
    ...(insert ? { insertHandle: handleOf(insert) } : {}),
    ...(row.handle ? { childHandle: String(row.handle) } : {}),
  })
  const addLabel = (row, source, frames = [], parent = {}, owner, insert) => {
    let label = labelOf(row, source, styles)
    if (!label) return
    const clipPolygons = []
    for (const [index, frame] of frames.entries()) {
      if (frame.clip) {
        // Charge each label for the window, even when siblings share its projection.
        const cost = 2 * frame.clipPoints.length
        if (cost > clipBudget.remaining) { result.truncated++; return }
        clipBudget.remaining -= cost
        if (!frame.worldClip) {
          let polygon = frame.clipPoints
          for (let i = index; i < frames.length; i++) polygon = polygon.map(frames[i].point)
          if (!polygon.every(p => p.every(finiteNum))) { result.truncated++; return }
          frame.worldClip = polygon
        }
        clipPolygons.push(frame.worldClip)
      }
      label = { ...label, pt: frame.point(label.pt),
        fitEnd: label.fitEnd ? frame.point(label.fitEnd) : undefined,
        height: label.height * frame.heightScale, rotDeg: label.rotDeg + frame.rotation,
        ...(finiteNum(label.width) ? { width: label.width * frame.heightScale } : {}) }
    }
    if (!label.pt.every(finiteNum) || !finiteNum(label.height) || !finiteNum(label.rotDeg)) return
    if (result.labels.length >= MAX_LABELS) { result.truncated++; return }
    result.labels.push({ ...label, ...appearance(row, parent), ...identity(row, owner, insert),
      ...(clipPolygons.length ? { clipPolygons } : {}),
      ...(source === 'attrib' && row.handle ? { handle: String(row.handle) } : {}) })
  }
  const addPath = (path, row, frames = [], parent = {}, owner, insert) => {
    if (!path || path.pts.length < 2) return
    let pieces = [path]
    for (const frame of frames) {
      const next = []
      for (const piece of pieces) {
        const clipped = frame.clip ? frame.clip(piece) : [piece]
        if (!clipped) { result.truncated++; continue }
        for (const part of clipped) next.push({ ...part, pts: part.pts.map(frame.point) })
      }
      pieces = next
    }
    for (const piece of pieces) {
      if (points + piece.pts.length > MAX_POINTS) { result.truncated++; continue }
      if (!piece.pts.every(p => p.every(finiteNum))) continue
      result.polylines.push({ ...piece, ...appearance(row, parent), ...identity(row, owner, insert) })
      points += piece.pts.length
    }
  }
  const sample = row => {
    if (cache.has(row)) return cache.get(row)
    const vertices = row.vertices ?? row.pts ?? row.outline?.pts
    // Bound the helper's allocation before it samples up to 49 points per bulge.
    const estimate = Array.isArray(vertices) ? vertices.length * (rows(row.bulges).some(b => b !== 0) ? 50 : 1) : 64
    if (estimate + sampledPoints > MAX_POINTS) { result.truncated++; cache.set(row, null); return null }
    const path = serverBlockChild(row)
    sampledPoints += path?.pts.length ?? 0
    cache.set(row, path)
    return path
  }
  const attributes = (ref, frames, parent, owner) => {
    for (const attr of rows(ref.attribs)) {
      if (!spend()) break
      if (attr) addLabel({ ...attr, kind: 'ATTRIB' }, 'attrib', frames, parent, owner, ref)
    }
  }
  const expand = (ref, outerFrames, parent, owner, ancestors = new Set()) => {
    if (!visibleEntity(ref) || !spend()) return
    const app = appearance(ref, parent)
    // Attached attributes are already in the reference's parent coordinates.
    attributes(ref, outerFrames, app, owner)
    const name = String(ref.name ?? '').toUpperCase()
    const definition = definitions.get(name)
    if (!definition || ancestors.has(name) || ancestors.size >= 8) return
    const setup = referenceFrames(ref, definition), windowClip = clipFor(ref)
    if (!setup || windowClip === null) return
    if (setup.total > MAX_CELLS) result.truncated++
    const nextAncestors = new Set(ancestors).add(name)
    const tags = new Set(rows(ref.attribs).map(tagOf))
    const extra = rows(definition.extra_children), nested = rows(definition.nested_inserts)
    for (const frame of setup.frames) {
      if (!spend()) break
      const frames = [{ ...frame, ...windowClip }, ...outerFrames]
      for (const collection of [rows(definition.children), extra]) for (const child of collection) {
        if (!spend()) break
        if (!visibleEntity(child)) continue
        const kind = kindOf(child)
        if (child.kind === 'OTHER' && ((kind === 'INSERT' && nested.length)
          || (extra.length && ['MTEXT', 'ATTDEF', 'SOLID', 'ELLIPSE', 'SPLINE', 'POLYLINE'].includes(kind)))) continue
        if (kind === 'INSERT') { expand(child, frames, app, owner, nextAncestors); continue }
        if (['TEXT', 'MTEXT', 'ATTDEF', 'ATTRIB'].includes(kind)) {
          if (kind === 'ATTDEF' && tags.has(tagOf(child))) continue
          addLabel(child, kind === 'ATTRIB' ? 'attrib' : 'block', frames, app, owner, ref)
        } else addPath(sample(child), child, frames, app, owner, ref)
      }
      for (const child of nested) {
        if (visits >= MAX_POINTS) { result.truncated++; break }
        expand(child, frames, app, owner, nextAncestors)
      }
    }
  }
  for (const text of rows(intake.texts)) {
    if (!spend()) break
    if (text) addLabel(text, 'text')
  }
  const expandedEngine = intake.source === 'engine' || intake.source === 'bridge'
  for (const ref of rows(intake.inserts)) {
    if (!spend()) break
    if (!visibleEntity(ref)) continue
    const before = result.polylines.length + result.labels.length
    if (expandedEngine) attributes(ref, [], appearance(ref), ref)
    else expand(ref, [], {}, ref)
    if ((!expandedEngine && before === result.polylines.length + result.labels.length)
      || (expandedEngine && !ref.hasVisualGeometry)) {
      const setup = referenceFrames(ref, {})
      if (setup) result.inserts.push({ ...ref, pt: serverPoint(ref.pt ?? [ref.x, ref.y, ref.z ?? 0]),
        handle: handleOf(ref), sourceHandle: ref.sourceHandle ?? handleOf(ref),
        rot: setup.frames[0].rotation, hasVisualGeometry: false, incomplete: true })
    }
  }
  if (!expandedEngine) {
    for (const [collection, dimension] of [[intake.tables, false], [intake.dimensions, true], [intake.dimensions_display, true]]) {
      for (const row of rows(collection)) {
        if (!spend()) break
        if (!visibleEntity(row) || !row.block || (dimension && result.dimensionHandles.has(handleOf(row)))) continue
        const before = result.polylines.length + result.labels.length
        const firstPath = result.polylines.length
        expand({ ...row, name: row.block, pt: dimension ? [0, 0, 0] : row.pt ?? [0, 0, 0],
          rows: 1, columns: 1, rot: 0, rotationDeg: 0, scale: [1, 1, 1] }, [], {}, row)
        if (dimension && handleOf(row) && before < result.polylines.length + result.labels.length) {
          result.dimensionHandles.add(handleOf(row))
          for (let i = firstPath; i < result.polylines.length; i++) result.polylines[i].dimensionPath = true
        }
      }
    }
  }
  let leaderPoints = 0
  const leaderLine = (row, vertices, landing, tipIndex) => {
    const count = vertices.length + (landing ? 1 : 0)
    if (count < 2) return
    if (count > MAX_POINTS - points || count > MAX_POINTS - leaderPoints) { result.truncated++; return }
    leaderPoints += count
    const pts = vertices.map(serverPoint)
    if (landing) pts.push(landing)
    if (pts.includes(null) || pts.includes(undefined)) return
    // Intake retains sub-grid arrow tips separately. Never restore a stale
    // source coordinate over a transformed leader.
    const precise = tipIndex == null ? null : serverPoint(row.arrow_tips?.[tipIndex])
    if (precise && precise.every((n, axis) => Math.abs(n - pts[0][axis]) <= 0.0005)) pts[0] = precise
    addPath({ pts, closed: false, strokeOnly: true }, row)
    if (tipIndex == null) return
    const size = row.arrow
    if (!finiteNum(size) || size <= 0) return
    const [x, y, z] = pts[0]
    const next = pts.find(p => p[0] !== x || p[1] !== y)
    if (!next) return
    const length = Math.hypot(next[0] - x, next[1] - y)
    if (!finiteNum(length) || !length) return
    // Match engineIntake.mleaderSchematic's closed triangle in drawing units.
    const dx = (next[0] - x) / length * size, dy = (next[1] - y) / length * size
    addPath({ closed: true, pts: [pts[0],
      [x + dx - dy / 2, y + dy + dx / 2, z],
      [x + dx + dy / 2, y + dy - dx / 2, z]] }, row)
  }
  const leaderDogleg = (row, landingValue, dirValue, length, hasDogleg, hasLanding) => {
    if (hasLanding === 0 || hasLanding === false || hasDogleg === 0 || hasDogleg === false) return
    if (!finiteNum(length) || length <= 0) return
    const landing = serverPoint(landingValue)
    const dir = serverPoint(dirValue)
    if (!landing || !dir) return
    const mag = Math.hypot(dir[0], dir[1], dir[2])
    if (!finiteNum(mag) || mag <= 1e-12) return
    const end = [
      landing[0] + length * dir[0] / mag,
      landing[1] + length * dir[1] / mag,
      landing[2] + length * dir[2] / mag,
    ]
    if (!end.every(finiteNum)) return
    if (2 > MAX_POINTS - points || 2 > MAX_POINTS - leaderPoints) { result.truncated++; return }
    leaderPoints += 2
    addPath({ pts: [landing, end], closed: false, strokeOnly: true }, row)
  }
  const expandMleaderBlock = row => {
    const content = row.block_content
    if (!content || typeof content !== 'object' || typeof content.name !== 'string' || !content.name) return
    const insert = serverPoint(content.insert)
    if (!insert) return
    const rotation = content.rotation == null ? 0 : content.rotation * 180 / Math.PI
    if (!finiteNum(rotation)) return
    const color = decodeAcCmColor(content.color)
    const parent = appearance(row)
    const ref = {
      name: content.name,
      layer: row.layer,
      pt: insert,
      scale: content.scale ?? [1, 1, 1],
      rotationDeg: rotation,
      normal: content.extrusion ?? [0, 0, 1],
      rows: 1,
      columns: 1,
      ...(row.handle ? { handle: row.handle } : {}),
      ...(color !== undefined ? { color } : {}),
      ...(row.linetype !== undefined ? { linetype: row.linetype } : {}),
      ...(row.lineweight !== undefined ? { lineweight: row.lineweight } : {}),
      ...(row.ltscale !== undefined ? { ltscale: row.ltscale } : {}),
    }
    expand(ref, [], parent, row)
  }
  const addBranches = (row, primary) => {
    const roots = rows(row.leader_geometry?.roots)
    if (!roots.length) {
      // Only draw a top-level dogleg when landing still agrees with primary pts.
      const landing = serverPoint(row.landing)
      const tail = primary.length ? serverPoint(primary[primary.length - 1]) : null
      if (landing && (!tail || tail.every((v, axis) => v === landing[axis]))) {
        leaderDogleg(row, landing, row.dogleg_dir, row.dogleg, row.has_dogleg, row.has_landing)
      }
      return true
    }
    // Intake repeats the primary path without its landing. If an edit moved
    // only row.pts, the nested coordinates no longer describe this placement.
    let index = 0
    for (const root of roots) {
      if (!spend()) return false
      const landing = serverPoint(root?.landing)
      const rootLines = rows(root?.lines)
      if (!rootLines.length && !index && primary.length) return false
      for (const line of rootLines) {
        if (!spend()) return false
        const tipIndex = index++
        if (!tipIndex && primary.length) {
          if (!landing || rows(line).length + 1 !== primary.length) return false
          for (let i = 0; i < primary.length; i++) {
            const p = serverPoint(primary[i])
            const q = i === primary.length - 1 ? landing : serverPoint(line[i])
            if (!p || !q || p.some((v, axis) => v !== q[axis])) return false
          }
        } else if (landing) leaderLine(row, rows(line), landing, tipIndex)
      }
      if (landing) leaderDogleg(row, landing, root?.dogleg_dir, root?.dogleg, root?.has_dogleg, root?.has_landing)
    }
    return true
  }
  for (const [collection, mleader] of [[intake.leaders, false], [intake.mleaders, true]]) {
    for (const row of rows(collection)) {
      if (!spend()) break
      if (!visibleEntity(row)) continue
      if (!expandedEngine) {
        const pts = rows(row.pts ?? row.vertices)
        const before = points
        leaderLine(row, pts, null, mleader ? 0 : null)
        const validGeometry = mleader && (!pts.length || points > before) ? addBranches(row, pts) : true
        if (mleader && validGeometry && row.block_content) expandMleaderBlock(row)
      }
      if (mleader && !row.block_content) {
        const attach = row.attach ?? (Number.isInteger(row.attachment) && row.attachment >= 1 && row.attachment <= 9 ? row.attachment : undefined)
        addLabel({ ...row, attach, pt: row.textpt ?? row.text_pt ?? row.textLocation ?? row.pt ?? row.landing }, 'mleader')
      }
    }
  }
  return result
}
