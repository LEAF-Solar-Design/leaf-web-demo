// W4f slice A0: the engine document as viewer geometry. The browser engine
// edits an IMPORTED DXF and reports its entities as {id, handle, type, layer,
// closed, vertices, radius, startDeg, endDeg} (the worker's projection); the
// viewer draws an INTAKE ({polylines: [{handle, layer, pts, closed}], inserts,
// faces3d}). This is the pure mapper between them, so the canvas can show what
// the engine holds while a DXF is open and the prompts have something to point
// at. Bounded and fail-closed: a malformed entity is skipped, never thrown on;
// a huge document is truncated at MAX_POINTS with the truncation reported.
import { blockDefinitions, MAX_GLYPH_CHARS, textGlyphPolylines } from '../components/viewerIntake.js'
import { MAX_CLIP_EDGE_CHECKS, prepareBlockClip } from './clipBlockPolyline.js'
import { evaluateLargeDrawing } from '../workers/drawingPrepareCodec.js'

export const MAX_POINTS = 200_000
export const CIRCLE_SEGMENTS = 48

export function isFullStudioDwgFidelityEnabled() {
  if (typeof import.meta !== 'undefined' && import.meta.env) {
    return import.meta.env.VITE_FULL_STUDIO_DWG_FIDELITY === '1'
  }
  return false
}
export const ARC_STEP_DEG = 7.5
export const MIN_ARC_POINTS = 8
/** A TEXT's bounds/preview proxy is this many heights wide per character. */
export const TEXT_ADVANCE = 0.6
// W4g-4b: a POINT draws as a small bow-tie marker (honest about being a
// marker, like PDMODE 3's cross). Its half-size is a fraction of the
// drawing's larger extent (PDSIZE's negative form: a share of what is on
// screen at fit), floored at POINT_MARK drawing units for a drawing that is
// nothing but points; a marker in fixed drawing units read as invisible on
// a millimetre drawing and as geometry on a feet drawing (kimi, #1059). An
// ELLIPSE samples ELLIPSE_SEGMENTS points around its full turn.
export const POINT_MARK = 0.5
export const POINT_MARK_FRACTION = 0.005
export const ELLIPSE_SEGMENTS = 64
export const BLOCK_CHILD_CAP = 60
export const MAX_ARRAY_CELLS = 1000
// W4g-7b-04c: a LINEAR/ALIGNED dimension's schematic. DIM_EXT_PAST is the
// fixed-units choice from the spec's two options (a fixed span reads the
// same at any drawing scale, unlike a magnitude-order guess); the tick and
// text sizes are the same order as TEXT_ADVANCE's own convention.
export const DIM_EXT_PAST = 2
export const DIM_TICK_HALF = 0.15
export const DIM_TEXT_HEIGHT = 0.5
export const DIM_TEXT_GAP = 0.3

const finite = (v) => typeof v === 'number' && Number.isFinite(v)
const point = (v) => (Array.isArray(v) && finite(v[0]) && finite(v[1]) ? [v[0], v[1], finite(v[2]) ? v[2] : 0] : null)
// The same nanometre-grid clean rule as intersect.js's `clean`: the
// dimension schematic's trig (unit vectors, projections) leaves 1e-16
// noise on numbers a hand-derived row expects exact (1.4999999999999996
// for 1.5), and the engine writes what it is given.
const cleanCoord = (v) => {
  const r = Math.round(v * 1e9) / 1e9
  return Object.is(r, -0) ? 0 : r
}
const cleanPoint = (p) => [cleanCoord(p[0]), cleanCoord(p[1]), cleanCoord(p[2])]

const DECIMAL_ID = /^\d{1,20}$/

/**
 * W4g-1b: the worker names an entity by its handle VALUE in decimal
 * ("37986"), while every intake, the console's selection readout and the
 * write contract name the same entity by the DXF handle in hex ("9462").
 * Now that the console's own drawing is the engine document, the viewer
 * intake carries the hex form so a pick on the canvas reads as the drawing's
 * own handle; the engine's decimal id stays the engine's (the prompts and
 * the picker never see this). BigInt: a handle can exceed 2^53.
 */
export function hexHandle(id) {
  const raw = String(id ?? '')
  if (!DECIMAL_ID.test(raw)) return raw
  return BigInt(raw).toString(16).toUpperCase()
}

function circlePoints(cx, cy, z, r, segments = CIRCLE_SEGMENTS) {
  const pts = new Array(segments)
  for (let i = 0; i < segments; i += 1) {
    const a = (i / segments) * Math.PI * 2
    pts[i] = [cx + r * Math.cos(a), cy + r * Math.sin(a), z]
  }
  return pts
}

/**
 * Counter-clockwise sweep in degrees from startDeg to endDeg, in (0, 360]: the DXF rule, an
 * end below the start wrapping through 360. Constant time. Up to four turns (|endDeg -
 * startDeg| <= 1440 as computed in doubles) it is the base rule over the rounded difference,
 * unchanged, at most five additions or three subtractions of 360. Past four turns, or when the
 * difference is not finite, it is the true sweep between the two exact residues (% is exact for
 * doubles): their difference is carried as an exact two-term sum (hi + lo) through at most two
 * additions or subtractions of 360 and rounded once at the end, so a sweep far below one ulp of
 * 360 stays that sweep and is never read as a full circle. The intake sampler and the
 * intersection kernel both read this one function. No allocation.
 */
export function arcSweepDeg(startDeg, endDeg) {
  let sweep = endDeg - startDeg
  if (Math.abs(sweep) <= 1440) {
    while (sweep <= 0) sweep += 360
    while (sweep > 360) sweep -= 360
    return sweep
  }
  const a = endDeg % 360
  const b = -(startDeg % 360)
  // TwoSum: hi + lo is exactly a + b.
  let hi = a + b
  let t = hi - a
  let lo = (a - (hi - t)) + (b - t)
  while (hi < 0 || (hi === 0 && lo <= 0)) {
    const s = hi + 360
    t = s - hi
    const e = (hi - (s - t)) + (360 - t)
    // FastTwoSum: |s| dominates e + lo, so hi + lo stays the exact sum.
    const m = e + lo
    hi = s + m
    lo = m - (hi - s)
  }
  while (hi > 360 || (hi === 360 && lo > 0)) {
    const s = hi - 360
    t = s - hi
    const e = (hi - (s - t)) + (-360 - t)
    const m = e + lo
    hi = s + m
    lo = m - (hi - s)
  }
  return hi
}

function arcPoints(cx, cy, z, r, startDeg, endDeg, stepDeg = ARC_STEP_DEG, minPts = MIN_ARC_POINTS) {
  // DXF arcs sweep counter-clockwise from start to end (arcSweepDeg), and the samples start
  // from the start's exact residue past four turns, so a huge start cannot absorb the sweep.
  const sweep = arcSweepDeg(startDeg, endDeg)
  const s0 = Math.abs(startDeg) <= 1440 ? startDeg : startDeg % 360
  const n = Math.max(minPts, Math.ceil(sweep / stepDeg) + 1)
  const pts = new Array(n)
  for (let i = 0; i < n; i += 1) {
    const a = ((s0 + (sweep * i) / (n - 1)) * Math.PI) / 180
    pts[i] = [cx + r * Math.cos(a), cy + r * Math.sin(a), z]
  }
  return pts
}

/**
 * The arc a DXF bulge describes between a and b: `{ cx, cy, r, a0, sweep }`
 * (radians, the sweep signed by the bulge, counter-clockwise positive), or
 * null for a straight or degenerate segment or a bulge that is not a
 * number. ONE rule for the mapper and the snap index (pointPicking), the
 * crate's own (explode's arc_from_bulge): radius d (1 + b^2) / 4|b|, the
 * centre d (1 - b^2) / 4b along the chord's left perpendicular from the
 * midpoint, the sweep 4 atan(|b|).
 */
export function bulgeArc(a, b, bulge) {
  if (!Number.isFinite(bulge) || Math.abs(bulge) <= 1e-10) return null
  if (!a || !b || !Number.isFinite(a[0]) || !Number.isFinite(a[1]) || !Number.isFinite(b[0]) || !Number.isFinite(b[1])) return null
  const dx = b[0] - a[0]
  const dy = b[1] - a[1]
  const d = Math.hypot(dx, dy)
  if (d <= 1e-12) return null
  const b2 = bulge * bulge
  const r = (d * (1 + b2)) / (4 * Math.abs(bulge))
  const off = (d * (1 - b2)) / (4 * bulge)
  const cx = (a[0] + b[0]) / 2 + (-dy / d) * off
  const cy = (a[1] + b[1]) / 2 + (dx / d) * off
  const a0 = Math.atan2(a[1] - cy, a[0] - cx)
  const sweep = 4 * Math.atan(Math.abs(bulge)) * (bulge > 0 ? 1 : -1)
  return { cx, cy, r, a0, sweep }
}

// W4g-bulge-plane-aware: a row's `normal` (WCS, present only when it is not
// +Z) puts a bulged polyline's own plane at a tilt. The stored bulge is
// already the WCS-sense bulge (dxf_intake flips it when Nz < 0), so the OCS
// bulge is recovered by re-applying that same flip. AutoCAD's arbitrary-axis
// algorithm, the same one server/dxf_intake.py's `_ocs_to_wcs` and
// server/intake_dxf.py's `_wcs_to_ocs` already run: within 1e-6 of +Z is the
// identity (null), so a +Z polyline never leaves the untouched path below.
const OCS_IDENTITY_TOL = 1e-6

function ocsBasis(nx, ny, nz) {
  let axx; let axy; let axz
  if (Math.abs(nx) < 1 / 64 && Math.abs(ny) < 1 / 64) {
    axx = nz; axy = 0; axz = -nx // (0,1,0) x n
  } else {
    axx = -ny; axy = nx; axz = 0 // (0,0,1) x n
  }
  const axLen = Math.hypot(axx, axy, axz) || 1
  axx /= axLen; axy /= axLen; axz /= axLen
  const ayx = ny * axz - nz * axy
  const ayy = nz * axx - nx * axz
  const ayz = nx * axy - ny * axx
  return { ax: [axx, axy, axz], ay: [ayx, ayy, ayz], az: [nx, ny, nz] }
}

/** null for no normal, a degenerate one, or one within OCS_IDENTITY_TOL of +Z: the untouched path. */
function ocsBasisForNormal(normal) {
  if (!Array.isArray(normal) || normal.length < 3) return null
  const [x, y, z] = normal
  if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) return null
  if (Math.abs(x) <= OCS_IDENTITY_TOL && Math.abs(y) <= OCS_IDENTITY_TOL && Math.abs(z - 1) <= OCS_IDENTITY_TOL) return null
  const mag = Math.hypot(x, y, z)
  if (!(mag > 1e-12)) return null
  return ocsBasis(x / mag, y / mag, z / mag)
}

function ocsToWcs([x, y, z], { ax, ay, az }) {
  return [x * ax[0] + y * ay[0] + z * az[0], x * ax[1] + y * ay[1] + z * az[1], x * ax[2] + y * ay[2] + z * az[2]]
}

function wcsToOcs([x, y, z], { ax, ay, az }) {
  return [x * ax[0] + y * ax[1] + z * ax[2], x * ay[0] + y * ay[1] + z * ay[2], x * az[0] + y * az[1] + z * az[2]]
}

function sampleArcPoints({ cx, cy, r, a0, sweep }) {
  const n = Math.max(MIN_ARC_POINTS, Math.ceil(Math.abs(sweep) / (ARC_STEP_DEG * Math.PI / 180)) + 1)
  const out = []
  for (let i = 1; i < n - 1; i += 1) {
    const t = a0 + (sweep * i) / (n - 1)
    out.push([cx + r * Math.cos(t), cy + r * Math.sin(t)])
  }
  return out
}

/**
 * W4g-6d: the points BETWEEN a and b along the arc a DXF bulge describes
 * (tan of a quarter of the included angle, positive counter-clockwise): the
 * crate's own rule (explode's arc_from_bulge), radius d (1 + b^2) / 4|b| and
 * the centre d (1 - b^2) / 4b along the chord's left perpendicular from its
 * midpoint. Endpoints excluded (they are the polyline's own vertices); a
 * straight or degenerate segment yields nothing. Bounded by the arc sampler's
 * own step, so a full semicircle is 24 points. `normal` is the row's WCS
 * normal (absent or +Z-identity keeps this the plain XY path, `z` stamped on
 * every sample); otherwise the existing `bulgeArc` runs in the polyline's
 * OWN plane (a and b mapped into OCS, the OCS bulge recovered, the samples
 * mapped back to WCS) so a tilted polyline's arc never leaves its plane.
 */
export function bulgePoints(a, b, bulge, z, normal) {
  const basis = ocsBasisForNormal(normal)
  if (!basis) {
    const arc = bulgeArc(a, b, bulge)
    if (!arc) return []
    return sampleArcPoints(arc).map(([x, y]) => [x, y, z])
  }
  const ocsBulge = bulge * (normal[2] < 0 ? -1 : 1)
  const aOcs = wcsToOcs(a, basis)
  const bOcs = wcsToOcs(b, basis)
  const arc = bulgeArc(aOcs, bOcs, ocsBulge)
  if (!arc) return []
  const elevation = aOcs[2]
  return sampleArcPoints(arc).map(([x, y]) => ocsToWcs([x, y, elevation], basis))
}

/**
 * Sample server intake bulges for the viewer's fills, strokes and picks.
 * Returns the same array when no valid record has a nonzero bulge, and keeps
 * every untouched record by identity. Malformed bulge lists remain chords.
 */
export function expandBulgedPolylines(polylines) {
  const isBulged = (pl) => Array.isArray(pl?.pts) && pl.pts.length >= 2
    && Array.isArray(pl.bulges) && pl.bulges.length === pl.pts.length
    && pl.bulges.every(finite) && pl.bulges.some((b) => b !== 0)
  if (!polylines.some(isBulged)) return polylines
  return polylines.map((pl) => {
    if (!isBulged(pl)) return pl
    const pts = []
    const append = (p) => {
      const last = pts[pts.length - 1]
      if (!last || last[0] !== p[0] || last[1] !== p[1] || (last[2] ?? 0) !== (p[2] ?? 0)) pts.push(p)
    }
    const count = pl.pts.length
    for (let i = 0; i < count; i += 1) {
      const a = pl.pts[i]
      append(a)
      if (i + 1 < count || pl.closed === true) {
        const b = pl.pts[(i + 1) % count]
        if (pl.bulges[i] !== 0) {
          for (const p of bulgePoints(a, b, pl.bulges[i], a[2] ?? 0, pl.normal)) append(p)
        }
      }
    }
    return { ...pl, pts, ...(pl.closed === true ? {} : { strokeOnly: true }) }
  })
}

/** A measurement to 3 decimals with trailing zeros trimmed ("3", "4.125", never "3.000"). */
export function formatMeasurement(n) {
  if (!finite(n)) return ''
  return Number(n.toFixed(3)).toString()
}

/**
 * W4g-7b-04c: a LINEAR or ALIGNED DIMENSION's SCHEMATIC, drawn from the
 * projection alone (`def1`, `def2`, `dimline`, `rotationDeg`, `measurement`):
 * two extension lines from each definition point to the dimension line and
 * DIM_EXT_PAST past it, the dimension line itself between the two feet, a
 * 45-degree tick mark at each foot (honest until the viewer draws
 * arrowhead glyphs), and the measurement's bounds/preview proxy as an
 * axis-aligned TEXT outline box centred (in X) and
 * DIM_TEXT_GAP above the dimension line's midpoint. LINEAR's dimension
 * line runs along the rotation axis through the dimline point; ALIGNED's
 * runs parallel to def1-def2 through it. `dimline` is used only as A point
 * ON that line (never as an offset itself), so a raw click and the
 * server's canonical projection of it draw the identical line. Returns []
 * for a malformed record (never throws): the caller skips it like any
 * other undrawable entity.
 */
export function dimensionSchematic(entity) {
  const def1 = point(entity?.def1)
  const def2 = point(entity?.def2)
  const dimline = point(entity?.dimline)
  if (!def1 || !def2 || !dimline) return []
  let u
  if (entity.dimtype === 'ALIGNED') {
    const dx = def2[0] - def1[0]
    const dy = def2[1] - def1[1]
    const len = Math.hypot(dx, dy)
    if (len <= 1e-9) return []
    u = [dx / len, dy / len]
  } else {
    const rad = (finite(entity.rotationDeg) ? entity.rotationDeg : 0) * (Math.PI / 180)
    u = [Math.cos(rad), Math.sin(rad)]
    // W4g-7b-04c-3 F3a: a rotation perpendicular to def1-def2 projects both
    // definition points onto the same foot (measurement 0); draw nothing
    // rather than a zero-length dimension line under a "0" box. The store
    // and the crate both refuse creating this; a loaded document can still
    // carry one.
    const projection = (def2[0] - def1[0]) * u[0] + (def2[1] - def1[1]) * u[1]
    if (Math.abs(projection) < 1e-9) return []
  }
  const n = [-u[1], u[0]]
  // The foot where an extension line perpendicular to u meets the
  // dimension-line-through-`dimline`: the projection of `def` onto the
  // u-direction offset from `dimline`, added back to `dimline`.
  const foot = (def) => {
    const t = (def[0] - dimline[0]) * u[0] + (def[1] - dimline[1]) * u[1]
    return [dimline[0] + t * u[0], dimline[1] + t * u[1], dimline[2]]
  }
  const foot1 = foot(def1)
  const foot2 = foot(def2)
  const extDir = (def, ft) => {
    const dx = ft[0] - def[0]
    const dy = ft[1] - def[1]
    const len = Math.hypot(dx, dy)
    return len > 1e-9 ? [dx / len, dy / len] : n
  }
  const dir1 = extDir(def1, foot1)
  const dir2 = extDir(def2, foot2)
  const past = (ft, dir) => [ft[0] + dir[0] * DIM_EXT_PAST, ft[1] + dir[1] * DIM_EXT_PAST, ft[2]]
  const handle = hexHandle(entity.id ?? entity.handle ?? '')
  const layer = typeof entity.layer === 'string' && entity.layer ? entity.layer : '0'
  const tickDir = [(u[0] + n[0]) / Math.SQRT2, (u[1] + n[1]) / Math.SQRT2]
  const tick = (ft) => ({ handle, layer, closed: false, pts: [
    [ft[0] - tickDir[0] * DIM_TICK_HALF, ft[1] - tickDir[1] * DIM_TICK_HALF, ft[2]],
    [ft[0] + tickDir[0] * DIM_TICK_HALF, ft[1] + tickDir[1] * DIM_TICK_HALF, ft[2]],
  ] })
  const mid = [(foot1[0] + foot2[0]) / 2, (foot1[1] + foot2[1]) / 2, foot1[2]]
  const label = formatMeasurement(entity.measurement)
  const chars = Math.max(label.length, 1)
  const w = TEXT_ADVANCE * DIM_TEXT_HEIGHT * chars
  const bl = [mid[0] - w / 2, mid[1] + DIM_TEXT_GAP, mid[2]]
  const textBox = { handle, layer, closed: true, pts: [
    [bl[0], bl[1], bl[2]], [bl[0] + w, bl[1], bl[2]], [bl[0] + w, bl[1] + DIM_TEXT_HEIGHT, bl[2]], [bl[0], bl[1] + DIM_TEXT_HEIGHT, bl[2]],
  ] }
  const tick1 = tick(foot1)
  const tick2 = tick(foot2)
  return [
    { handle, layer, closed: false, pts: [def1, past(foot1, dir1)].map(cleanPoint) },
    { handle, layer, closed: false, pts: [def2, past(foot2, dir2)].map(cleanPoint) },
    { handle, layer, closed: false, pts: [foot1, foot2].map(cleanPoint) },
    { ...tick1, pts: tick1.pts.map(cleanPoint) },
    { ...tick2, pts: tick2.pts.map(cleanPoint) },
    { ...textBox, pts: textBox.pts.map(cleanPoint) },
  ]
}

/**
 * The half-size of a POINT marker for a drawing whose entities span the
 * box `extent` ({ w, h } in drawing units): a fraction of the larger side,
 * never below POINT_MARK. Null or a degenerate box means the floor.
 */
export function pointMarkSize(extent) {
  const w = extent && finite(extent.w) ? extent.w : 0
  const h = extent && finite(extent.h) ? extent.h : 0
  return Math.max(POINT_MARK, POINT_MARK_FRACTION * Math.max(w, h))
}

/** MLEADER outline: leader, dogleg, arrow triangle and text box, all owned by its handle. */
export function mleaderSchematic(entity) {
  const vertices = Array.isArray(entity?.vertices) ? entity.vertices.map(point) : []
  const textLocation = point(entity?.textLocation)
  const height = entity?.height
  const arrow = entity?.arrow
  const dogleg = entity?.dogleg
  const chars = typeof entity?.text === 'string' ? [...entity.text].length : 0
  if (vertices.length < 2 || vertices.some((p) => !p) || !textLocation || !chars
    || !finite(height) || height <= 0 || !finite(arrow) || arrow < 0 || !finite(dogleg) || dogleg < 0) return []
  const tip = vertices[0]
  const next = vertices[1]
  const landing = vertices[vertices.length - 1]
  const length = Math.hypot(next[0] - tip[0], next[1] - tip[1])
  if (length <= 1e-9) return []
  const ux = (next[0] - tip[0]) / length
  const uy = (next[1] - tip[1]) / length
  // The worker's text placement carries the horizontal side when no explicit
  // direction is projected. Created leaders place text to the right.
  const dir = point(entity.dogleg_dir) || [textLocation[0] < landing[0] ? -1 : 1, 0, 0]
  const dirLength = Math.hypot(dir[0], dir[1])
  if (dirLength <= 1e-9) return []
  const end = [landing[0] + dogleg * dir[0] / dirLength, landing[1] + dogleg * dir[1] / dirLength, landing[2]]
  const base = [tip[0] + arrow * ux, tip[1] + arrow * uy, tip[2]]
  const half = arrow / 2
  const width = TEXT_ADVANCE * height * chars
  const [x, y, z] = textLocation
  const handle = hexHandle(entity.id ?? entity.handle ?? '')
  const layer = typeof entity.layer === 'string' && entity.layer ? entity.layer : '0'
  const piece = (pts, closed = false) => ({ handle, layer, pts: pts.map(cleanPoint), closed })
  const pieces = [
    piece(vertices),
    piece([landing, end]),
    piece([tip, [base[0] - uy * half, base[1] + ux * half, tip[2]], [base[0] + uy * half, base[1] - ux * half, tip[2]]], true),
    piece([[x, y, z], [x + width, y, z], [x + width, y + height, z], [x, y + height, z]], true),
  ]
  return pieces.every((pl) => pl.pts.every((p) => p.every(finite))) ? pieces : []
}

/** One entity -> one intake polyline, or null when it has nothing drawable. `markSize` is a POINT marker's half-size. */
export function entityToPolyline(entity, markSize = POINT_MARK, simplify = false) {
  if (!entity || typeof entity !== 'object') return null
  const handle = hexHandle(entity.id ?? entity.handle ?? '')
  const layer = typeof entity.layer === 'string' && entity.layer ? entity.layer : '0'
  const verts = Array.isArray(entity.vertices) ? entity.vertices : []
  const type = String(entity.type || '')

  let color = null
  if (Array.isArray(entity.trueColor) && entity.trueColor.length === 3 && entity.trueColor.every(c => typeof c === 'number' && c >= 0 && c <= 255)) {
    color = entity.trueColor
  } else if (typeof entity.aci === 'number' && entity.aci >= 1 && entity.aci <= 255) {
    color = entity.aci
  }

  const addColor = (obj) => {
    if (color !== null) obj.color = color
    return obj
  }

  // W4g-5d: a TEXT's bounds and creation previews use an outline box:
  // the insertion point at the box's bottom-left, the box `height` tall and
  // TEXT_ADVANCE * height wide per character (a conventional average glyph
  // advance), rotated about the insertion point. Honest about being a box,
  // never a fabricated glyph. Top-level rendering uses glyph contours.
  if (type === 'TEXT') {
    const c = point(verts[0])
    const h = entity.height
    const chars = typeof entity.text === 'string' ? [...entity.text].length : 0
    if (!c || !finite(h) || h <= 0 || chars < 1) return null
    const rad = (finite(entity.rotationDeg) ? entity.rotationDeg : 0) * (Math.PI / 180)
    const w = TEXT_ADVANCE * h * chars
    const cos = Math.cos(rad)
    const sin = Math.sin(rad)
    const at = (dx, dy) => [c[0] + dx * cos - dy * sin, c[1] + dx * sin + dy * cos, c[2]]
    return addColor({ handle, layer, pts: [at(0, 0), at(w, 0), at(w, h), at(0, h)], closed: true })
  }
  // W4g-4b: a POINT is a marker; an ELLIPSE is sampled from its centre, its
  // major axis (relative to the centre) and its minor-to-major ratio.
  if (type === 'POINT') {
    const c = point(verts[0])
    if (!c) return null
    const s = finite(markSize) && markSize > 0 ? markSize : POINT_MARK
    return addColor({ handle, layer, pts: [[c[0] - s, c[1] - s, c[2]], [c[0] + s, c[1] + s, c[2]], [c[0], c[1], c[2]], [c[0] - s, c[1] + s, c[2]], [c[0] + s, c[1] - s, c[2]]], closed: false })
  }
  if (type === 'ELLIPSE') {
    const c = point(verts[0])
    const axis = Array.isArray(entity.majorAxis) ? entity.majorAxis : null
    const ratio = entity.ratio
    if (!c || !axis || !finite(axis[0]) || !finite(axis[1]) || (axis[0] === 0 && axis[1] === 0) || !finite(ratio) || ratio <= 0 || ratio > 1) return null
    const segs = simplify ? 16 : ELLIPSE_SEGMENTS
    const pts = new Array(segs)
    for (let i = 0; i < segs; i += 1) {
      const t = (i / segs) * Math.PI * 2
      const cs = Math.cos(t)
      const sn = Math.sin(t) * ratio
      pts[i] = [c[0] + axis[0] * cs - axis[1] * sn, c[1] + axis[1] * cs + axis[0] * sn, c[2]]
    }
    return addColor({ handle, layer, pts, closed: true })
  }
  if (type === 'CIRCLE' || type === 'ARC') {
    const c = point(verts[0])
    const r = entity.radius
    if (!c || !finite(r) || r <= 0) return null
    if (type === 'CIRCLE') return addColor({ handle, layer, pts: circlePoints(c[0], c[1], c[2], r, simplify ? 12 : CIRCLE_SEGMENTS), closed: true })
    const { startDeg, endDeg } = entity
    if (!finite(startDeg) || !finite(endDeg)) return null
    return addColor({ handle, layer, pts: arcPoints(c[0], c[1], c[2], r, startDeg, endDeg, simplify ? 30 : ARC_STEP_DEG, simplify ? 4 : MIN_ARC_POINTS), closed: false })
  }
  if (!['LINE', 'LWPOLYLINE', 'POLYLINE'].includes(type)) return null
  const pts = []
  for (const v of verts) {
    const p = point(v)
    if (p) pts.push(p)
  }
  if (pts.length < 2) return null
  const closed = entity.closed === true
  // W4g-6d: a curved segment (bulge on its start vertex) draws as its arc;
  // a list that does not match the points is ignored as straight, since a
  // drawing is better than none and the kernel refuses such a list itself.
  const bulges = Array.isArray(entity.bulges) && entity.bulges.length === verts.length && pts.length === verts.length ? entity.bulges : null
  if (bulges && bulges.some((b) => Number.isFinite(b) && Math.abs(b) > 1e-10)) {
    const out = []
    const last = closed ? pts.length : pts.length - 1
    for (let i = 0; i < pts.length; i += 1) {
      out.push(pts[i])
      if (i < last) out.push(...bulgePoints(pts[i], pts[(i + 1) % pts.length], bulges[i], pts[i][2], entity.normal))
    }
    return addColor({ handle, layer, pts: out, closed })
  }
  return addColor({ handle, layer, pts, closed })
}

/**
 * The engine's entity list -> a viewer intake. `truncated` says how many
 * entities were dropped past MAX_POINTS (an honest number for the status
 * line, never a silent cut).
 */
export function expandBlockReference(insert, definition, options = {}) {
  if (definition?.baseUnknown === true || options.clip === null) return { polylines: [], complete: false }
  const base = point(definition?.base)
  const ip = point(insert?.ip)
  const scale = insert?.scale
  const rotation = insert?.rotationDeg
  if (!base || !ip || !Array.isArray(scale) || scale.length !== 3 || !scale.every(finite) || !finite(rotation)) {
    return { polylines: [], complete: false }
  }
  const columns = insert.columns ?? 1
  const rows = insert.rows ?? 1
  const columnSpacing = insert.columnSpacing ?? 0
  const rowSpacing = insert.rowSpacing ?? 0
  if (!Number.isSafeInteger(columns) || columns < 1 || !Number.isSafeInteger(rows) || rows < 1
    || !finite(columnSpacing) || !finite(rowSpacing)) return { polylines: [], complete: false }
  const cells = Math.min(columns * rows, MAX_ARRAY_CELLS)
  const children = Array.isArray(definition?.children) ? definition.children : []
  let complete = definition?.complete === true && children.length <= BLOCK_CHILD_CAP && columns * rows <= MAX_ARRAY_CELLS
  const pointLimit = Number.isSafeInteger(options.pointLimit) ? Math.max(0, options.pointLimit) : Infinity
  const normal = insert.normal
  if (normal !== undefined && (!Array.isArray(normal) || normal.length !== 3
    || !normal.every(finite) || !finite(Math.hypot(...normal))
    || Math.hypot(...normal) <= 1e-12)) return { polylines: [], complete: false }
  const basis = ocsBasisForNormal(normal)
  const rad = rotation * Math.PI / 180
  const cos = Math.cos(rad)
  const sin = Math.sin(rad)
  const handle = typeof insert.sourceHandle === 'string' ? insert.sourceHandle : hexHandle(insert.id ?? insert.handle ?? '')
  const polylines = []
  let points = 0, truncated = 0
  if (children.length && pointLimit < 2) return { polylines, complete: false, truncated: children.length * cells }
  for (const child of children.slice(0, BLOCK_CHILD_CAP)) {
    if (!['LINE', 'LWPOLYLINE', 'POLYLINE', 'CIRCLE', 'ARC', 'TEXT'].includes(child?.type)) { complete = false; continue }
    // Sample in child coordinates first so non-uniform scale and mirrors
    // transform circular arcs and text outlines correctly too.
    const pl = entityToPolyline(child)
    if (!pl) { complete = false; continue }
    const sampled = child.strokeOnly ? { ...pl, strokeOnly: true } : pl
    const pieces = options.clip ? options.clip(sampled) : [sampled]
    if (!pieces) { complete = false; continue }
    if (!pieces.length) continue
    const cellPoints = pieces.reduce((sum, piece) => sum + piece.pts.length, 0)
    for (let cell = 0; cell < cells; cell += 1) {
      if (points + cellPoints > pointLimit) { complete = false; truncated += cells - cell; break }
      const column = cell % columns
      const row = Math.floor(cell / columns)
      const dx = column * columnSpacing
      const dy = row * rowSpacing
      // DXF MINSERT spacing rotates in the reference OCS without array scale.
      // Engine references keep the pinned Insert::array_transforms convention.
      const offset = options.dxfArray ? [dx * cos - dy * sin, dx * sin + dy * cos, 0] : [dx, dy, 0]
      const cellOffset = options.dxfArray && basis ? ocsToWcs(offset, basis) : offset
      const origin = [ip[0] + cellOffset[0], ip[1] + cellOffset[1], ip[2] + cellOffset[2]]
      const transformed = pieces.map(piece => {
        const pts = piece.pts.map(p => {
          const x = (p[0] - base[0]) * scale[0]
          const y = (p[1] - base[1]) * scale[1]
          const relative = [x * cos - y * sin, x * sin + y * cos, (p[2] - base[2]) * scale[2]]
          const world = basis ? ocsToWcs(relative, basis) : relative
          return [origin[0] + world[0], origin[1] + world[1], origin[2] + world[2]]
        })
        return { ...piece, handle, sourceHandle: handle,
          layer: piece.layer === '0' ? (insert.layer || '0') : piece.layer, pts }
      })
      if (transformed.some(piece => piece.pts.some(p => !p.every(finite)))) { complete = false; continue }
      polylines.push(...transformed)
      points += cellPoints
    }
  }
  return { polylines, complete, ...(finite(pointLimit) ? { truncated } : {}) }
}

function serverPoint(value) {
  if (!Array.isArray(value) || !finite(value[0]) || !finite(value[1])
    || (value[2] !== undefined && !finite(value[2]))) return null
  return point(value)
}

// The server's BKE catalogue uses kind/pts and OCS coordinates; the engine
// uses type/vertices. Sample each stored definition once, then use the same
// base/scale/rotation projector as an engine INSERT. Never change the intake.
function serverBlockChild(child) {
  if (!child || typeof child !== 'object') return null
  if (typeof child.type === 'string' && Array.isArray(child.vertices)) {
    if (child.vertices.length > MAX_POINTS || !child.vertices.every(serverPoint)) return null
    if (child.type === 'TEXT' && (typeof child.text !== 'string' || child.text.length > MAX_GLYPH_CHARS)) return null
    return entityToPolyline(child)
  }
  const kind = child.kind
  if (kind === 'OTHER' && child.type === 'POLYLINE') {
    const outline = child.outline
    if (!Array.isArray(outline?.pts) || outline.pts.length < 2 || outline.pts.length > MAX_POINTS
      || !outline.pts.every(serverPoint)) return null
    return entityToPolyline({ type: 'POLYLINE', vertices: outline.pts, layer: outline.layer, closed: outline.closed === true })
  }
  if (!['LINE', 'LWPOLYLINE', 'CIRCLE', 'ARC'].includes(kind)) return null
  let vertices
  if (kind === 'LINE' || kind === 'LWPOLYLINE') {
    if (!Array.isArray(child.pts) || child.pts.length < 2 || child.pts.length > MAX_POINTS
      || !child.pts.every((p) => Array.isArray(p) && finite(p[0]) && finite(p[1])
        && (p[2] === undefined || finite(p[2])))) return null
    if (kind === 'LWPOLYLINE' && child.elev !== undefined && !finite(child.elev)) return null
    vertices = child.pts.map((p) => [p[0], p[1], kind === 'LWPOLYLINE' ? (child.elev ?? 0) : (p[2] ?? 0)])
  } else {
    if (!serverPoint(child.c)) return null
    vertices = [child.c]
  }
  const row = { type: kind, layer: typeof child.layer === 'string' && child.layer ? child.layer : '0',
    vertices, closed: child.closed === true, radius: child.r, startDeg: child.start_deg, endDeg: child.end_deg,
    bulges: child.bulges }
  const pl = entityToPolyline(row)
  if (!pl) return null
  if (kind === 'LINE') return pl
  const normal = child.nrm ?? [0, 0, 1]
  if (!Array.isArray(normal) || normal.length !== 3 || !normal.every(finite) || !finite(Math.hypot(...normal))
    || Math.hypot(...normal) <= 1e-12) return null
  const basis = ocsBasisForNormal(normal)
  return basis ? { ...pl, pts: pl.pts.map((p) => ocsToWcs(p, basis)) } : pl
}

export function projectServerBlocks(intake) {
  const originals = Array.isArray(intake?.inserts) ? intake.inserts : []
  // These paths have already gone through their own geometry projection.
  if (intake?.source === 'engine' || intake?.source === 'bridge') {
    return { polylines: [], inserts: originals, truncated: 0, incompleteInserts: 0 }
  }
  const modelInserts = originals.filter((insert) => insert?.space !== 'paper')
  const definitions = blockDefinitions(intake)
  const cache = new Map()
  const clipBudget = { remaining: MAX_CLIP_EDGE_CHECKS }
  const clips = intake?.insert_clips ?? {}
  const preparedClips = new Map()
  const clipFor = reference => {
    const handle = reference.sourceHandle.toUpperCase()
    if (!Object.hasOwn(clips, handle)) return undefined
    if (!preparedClips.has(handle)) preparedClips.set(handle, prepareBlockClip(clips[handle], clipBudget))
    return preparedClips.get(handle)
  }
  const projectReference = (reference, definition, pointLimit) =>
    expandBlockReference(reference, definition, {
      pointLimit, dxfArray: reference.dxfArray, clip: clipFor(reference),
    })
  const polylines = [], inserts = []
  let points = 0, sampledPoints = 0, truncated = 0
  let nestedVisits = 0, nestedPoints = 0
  const nestedDepthLimit = 8
  const polylineChild = (pl) => ({ type: 'LWPOLYLINE', layer: pl.layer,
    vertices: pl.pts, closed: pl.closed, strokeOnly: pl.strokeOnly })
  const normalizeReference = (source) => {
    const positioned = Array.isArray(source.pt)
    const ip = positioned ? serverPoint(source.pt) : (finite(source.x) && finite(source.y)
      && (source.z === undefined || finite(source.z)) ? [source.x, source.y, source.z ?? 0] : null)
    if (!ip) return null
    const rotation = source.rot ?? 0
    return { ...source, ip, pt: ip, sourceHandle: String(source.handle ?? ''),
      layer: typeof source.layer === 'string' && source.layer ? source.layer : '0',
      scale: source.scale ?? [1, 1, 1], normal: source.nrm ?? [0, 0, 1],
      rotationDeg: finite(rotation) ? (positioned ? rotation : rotation * 180 / Math.PI) : NaN,
      // The DXF parser emits group 44/45 as snake_case fields. Existing
      // camelCase inputs use parent-axis spacing and take precedence.
      dxfArray: (source.column_spacing !== undefined || source.row_spacing !== undefined)
        && source.columnSpacing == null && source.rowSpacing == null,
      columnSpacing: source.columnSpacing ?? source.column_spacing,
      rowSpacing: source.rowSpacing ?? source.row_spacing }
  }

  // Cache direct samples only. An expanded definition depends on its current
  // ancestors and remaining budget, so a shared child must be visited per path.
  const normalizedDefinition = (name) => {
    if (cache.has(name)) return cache.get(name)
    const source = definitions.get(name)
    if (!source) { cache.set(name, null); return null }
    const children = [], rows = Array.isArray(source.children) ? source.children : []
    const nested = Array.isArray(source.nested_inserts) ? source.nested_inserts : []
    const nestedRows = rows.slice(0, BLOCK_CHILD_CAP).filter((row) => row?.kind === 'OTHER' && row.type === 'INSERT')
    const nestedCaptured = nested.length > 0 && nested.length === nestedRows.length
      && source.count === rows.length && source.nested_inserts_incomplete !== true
    const outlineCaptured = rows.slice(0, BLOCK_CHILD_CAP).some((row) =>
      row?.kind === 'OTHER' && row.type === 'POLYLINE' && row.outline != null)
    let complete = (source.complete === true || nestedCaptured || outlineCaptured) && rows.length <= BLOCK_CHILD_CAP
      && source.nested_inserts_incomplete !== true
    if (source.count !== undefined && source.count !== rows.length) complete = false
    if (nested.length && !nestedCaptured) complete = false
    for (const child of rows.slice(0, BLOCK_CHILD_CAP)) {
      if (child?.kind === 'OTHER' && child.type === 'INSERT' && nested.length) continue
      if (sampledPoints >= MAX_POINTS) { complete = false; truncated++; break }
      const pl = serverBlockChild(child)
      if (!pl) { complete = false; continue }
      if (sampledPoints + pl.pts.length > MAX_POINTS) { complete = false; truncated++; continue }
      sampledPoints += pl.pts.length
      children.push(polylineChild(pl))
    }
    const result = { base: serverPoint(source.base), baseUnknown: source.baseUnknown, complete, children, nested }
    cache.set(name, result)
    return result
  }

  const expandDefinition = (name, ancestors) => {
    if (ancestors.has(name) || ancestors.size > nestedDepthLimit) return null
    const direct = normalizedDefinition(name)
    if (!direct?.nested.length) return direct
    ancestors.add(name)
    const children = [...direct.children]
    let complete = direct.complete
    for (const source of direct.nested.slice(0, BLOCK_CHILD_CAP)) {
      if (nestedVisits >= MAX_POINTS || nestedPoints >= MAX_POINTS || children.length >= BLOCK_CHILD_CAP) {
        complete = false
        truncated++
        break
      }
      nestedVisits++
      if (source?.invisible === true) continue
      const reference = source && normalizeReference(source)
      const definition = reference && expandDefinition(String(reference.name).toUpperCase(), ancestors)
      if (!definition) { complete = false; continue }
      const expanded = projectReference(reference, definition, MAX_POINTS - nestedPoints)
      if (!expanded.complete) complete = false
      truncated += expanded.truncated ?? 0
      for (const pl of expanded.polylines) {
        nestedPoints += pl.pts.length
        if (children.length >= BLOCK_CHILD_CAP) { complete = false; truncated++; continue }
        children.push(polylineChild(pl))
      }
    }
    ancestors.delete(name)
    return { ...direct, complete: complete && direct.nested.length <= BLOCK_CHILD_CAP, children }
  }

  for (let i = 0; i < Math.min(modelInserts.length, MAX_POINTS); i++) {
    const source = modelInserts[i]
    if (!source || typeof source !== 'object' || source.invisible === true) continue
    const row = normalizeReference(source)
    if (!row) continue
    const ip = row.ip
    const name = String(source.name).toUpperCase()
    const direct = normalizedDefinition(name)
    const definition = direct?.nested.length ? expandDefinition(name, new Set()) : direct
    const expanded = definition ? projectReference(row, definition, MAX_POINTS - points)
      : { polylines: [], complete: false }
    for (const pl of expanded.polylines) { polylines.push(pl); points += pl.pts.length }
    truncated += expanded.truncated ?? 0
    const markerScale = Array.isArray(row.scale) && row.scale.length === 3 && row.scale.every(finite)
      ? row.scale : [1, 1, 1]
    inserts.push({ ...source, handle: row.sourceHandle, pt: ip,
      rot: finite(row.rotationDeg) ? row.rotationDeg : 0,
      scale: markerScale, incomplete: source.incomplete === true || !expanded.complete })
  }
  truncated += Math.max(0, modelInserts.length - MAX_POINTS)
  return { polylines, inserts, truncated,
    incompleteInserts: inserts.filter((insert) => insert.incomplete).length }
}

export function engineIntake(entities, documentId = '', catalogue = entities?.blocks, sourceEntityCount = null, options = null) {
  const polylines = []
  const inserts = []
  let points = 0
  let truncated = 0
  const omittedDimensions = {}
  const list = Array.isArray(entities) ? entities : Array.isArray(entities?.entities) ? entities.entities : []
  const blocks = Array.isArray(catalogue) ? catalogue : []
  const definitions = new Map(blocks.map((b) => [String(b.name).toUpperCase(), b]))
  const countsByType = new Map()
  const countsByLayer = new Map()
  let sourceCount = 0
  // One pass for the drawing's extent (every vertex, plus a circle's or
  // arc's radius), so a POINT marker is sized to what the drawing spans.
  let minX = Infinity; let minY = Infinity; let maxX = -Infinity; let maxY = -Infinity
  for (const entity of list) {
    // Count original objects before render expansion or omission. A text,
    // dimension or block can produce many paths without becoming more objects.
    if (entity && typeof entity === 'object' && !Array.isArray(entity)) {
      const type = typeof entity.type === 'string' && entity.type ? entity.type : 'UNKNOWN'
      const layer = typeof entity.layer === 'string' && entity.layer ? entity.layer : '0'
      sourceCount += 1
      countsByType.set(type, (countsByType.get(type) || 0) + 1)
      countsByLayer.set(layer, (countsByLayer.get(layer) || 0) + 1)
    }
    if (entity?.modelSpace === false) continue
    const verts = Array.isArray(entity?.vertices) ? entity.vertices : []
    const r = (entity?.type === 'CIRCLE' || entity?.type === 'ARC') && finite(entity.radius) && entity.radius > 0 ? entity.radius : 0
    for (const v of verts) {
      const p = point(v)
      if (!p) continue
      if (p[0] - r < minX) minX = p[0] - r
      if (p[0] + r > maxX) maxX = p[0] + r
      if (p[1] - r < minY) minY = p[1] - r
      if (p[1] + r > maxY) maxY = p[1] + r
    }
  }
  const markSize = pointMarkSize(minX <= maxX ? { w: maxX - minX, h: maxY - minY } : null)
  const effectiveEntityCount = Number.isSafeInteger(sourceEntityCount) && sourceEntityCount >= 0
    ? Math.max(sourceEntityCount, sourceCount)
    : sourceCount
  const largeDrawingNoticeAllowed = isFullStudioDwgFidelityEnabled() && options?.largeDrawingNoticeShown !== false
  const largeDrawing = largeDrawingNoticeAllowed ? evaluateLargeDrawing(effectiveEntityCount) : null
  const simplify = Boolean(largeDrawing?.simplified && largeDrawing.message)
  for (const entity of list) {
    if (entity?.modelSpace === false) continue
    if (entity?.type === 'INSERT') {
      const definition = definitions.get(String(entity.name).toUpperCase())
      const expanded = definition ? expandBlockReference(entity, definition) : { polylines: [], complete: false }
      for (const pl of expanded.polylines) {
        if (points + pl.pts.length > MAX_POINTS) { truncated += 1; expanded.complete = false; continue }
        points += pl.pts.length
        polylines.push(pl)
      }
      const pt = point(entity.ip)
      if (pt) inserts.push({ handle: hexHandle(entity.id ?? entity.handle ?? ''), name: entity.name, layer: entity.layer || '0', pt,
        rot: entity.rotationDeg, scale: entity.scale, incomplete: !expanded.complete })
      continue
    }
    // W4g-7b-04c: only LINEAR/ALIGNED draw (a schematic); OTHER dimtypes
    // (RADIUS etc.) are visible-by-handle-only projections and draw nothing,
    // per the case table.
    if (entity?.type === 'MLEADER') {
      for (const pl of mleaderSchematic(entity)) {
        if (points + pl.pts.length > MAX_POINTS) { truncated += 1; continue }
        points += pl.pts.length
        polylines.push(pl)
      }
      continue
    }
    if (entity?.type === 'DIMENSION') {
      if (entity.dimtype === 'LINEAR' || entity.dimtype === 'ALIGNED') {
        const batch = dimensionDrawPolylines(entity)
        const size = batch.reduce((sum, pl) => sum + pl.pts.length, 0)
        if (points + size > MAX_POINTS) { truncated += 1; continue }
        points += size
        polylines.push(...batch)
      } else {
        const kind = ['RADIUS', 'DIAMETER', 'ANGULAR', 'ANGULAR3POINT', 'ORDINATE'].includes(entity.dimtype) ? entity.dimtype : 'OTHER'
        omittedDimensions[kind] = (omittedDimensions[kind] || 0) + 1
      }
      continue
    }
    if (entity?.type === 'TEXT') {
      const pt = point(entity.vertices?.[0])
      const rotationDeg = finite(entity.rotationDeg) ? entity.rotationDeg : 0
      if (typeof entity.text !== 'string' || !entity.text.length || !pt || !finite(entity.height) || entity.height <= 0) continue
      let chars = 0
      for (const char of entity.text) {
        chars += 1
        if (chars > MAX_GLYPH_CHARS) break
      }
      if (chars > MAX_GLYPH_CHARS) { truncated += 1; continue }
      const batch = textGlyphPolylines({ text: entity.text, pt, height: entity.height, rotationDeg,
        handle: hexHandle(entity.id ?? entity.handle ?? ''),
        layer: typeof entity.layer === 'string' && entity.layer ? entity.layer : '0',
      })
      const size = batch.reduce((sum, pl) => sum + pl.pts.length, 0)
      if (points + size > MAX_POINTS) { truncated += 1; continue }
      points += size
      polylines.push(...batch)
      continue
    }
    const pl = entityToPolyline(entity, markSize, simplify)
    if (!pl) continue
    if (points + pl.pts.length > MAX_POINTS) { truncated += 1; continue }
    points += pl.pts.length
    polylines.push(pl)
  }
  const groups = (entities?.groups || []).map((group) => ({
    handle: hexHandle(group.id), name: group.name, flags: group.unnamed ? 1 : 0,
    selectable: group.selectable, description: group.description,
    members: (group.memberIds || []).map(hexHandle),
  }))
  const diagnostics = {
    truncated,
    omittedDimensions,
    incompleteInserts: inserts.filter((insert) => insert.incomplete).length,
    ...(largeDrawing ? { largeDrawing: true } : {}),
  }
  const sourceSummary = {
    entityCount: Number.isSafeInteger(sourceEntityCount) && sourceEntityCount >= 0 ? sourceEntityCount : sourceCount,
    countsByType: Object.fromEntries(countsByType),
    countsByLayer: Object.fromEntries(countsByLayer),
  }
  return {
    source: 'engine',
    documentId: String(documentId || ''),
    sourceSummary,
    polylines,
    inserts,
    blocks,
    groups,
    faces3d: [],
    points,
    truncated,
    diagnostics,
    ...(largeDrawing ? { largeDrawing } : {}),
  }
}

export function projectionSummary(diagnostics) {
  if (diagnostics?.truncated || Object.values(diagnostics?.omittedDimensions || {}).some(Boolean)) {
    return 'Partial drawing view'
  }
  const count = diagnostics?.incompleteInserts
  return count ? `${count} block${count === 1 ? '' : 's'} shown in part` : ''
}

export function projectionWarning(diagnostics) {
  if (!diagnostics) return ''
  const parts = []
  if (diagnostics.truncated) parts.push(`${diagnostics.truncated} drawing part${diagnostics.truncated === 1 ? '' : 's'} omitted because the view limit was reached`)
  const labels = { RADIUS: 'radius', DIAMETER: 'diameter', ANGULAR: 'angular', ANGULAR3POINT: 'three-point angular', ORDINATE: 'ordinate', OTHER: 'unsupported' }
  for (const [kind, count] of Object.entries(diagnostics.omittedDimensions || {})) {
    if (count) parts.push(`${count} ${labels[kind] || 'unsupported'} dimension${count === 1 ? '' : 's'} omitted`)
  }
  if (diagnostics.incompleteInserts) parts.push(`${diagnostics.incompleteInserts} block reference${diagnostics.incompleteInserts === 1 ? '' : 's'} shown only in part`)
  return parts.length ? `Incomplete drawing view: ${parts.join('; ')}. The original DXF is preserved for export.` : ''
}

/**
 * W4g-3b: a SERVER intake may carry the two additive lists the contract v2
 * writes, `circles` [{handle, layer, c, r}] and `arcs` [{handle, layer, c,
 * r, start_deg, end_deg}]. The viewer draws polylines, so they are sampled
 * here with the same rule the engine document uses (48-gon, 7.5 deg arc
 * steps); a malformed record is skipped, never thrown on. Returns [] for an
 * intake without them, so every existing intake draws exactly as before.
 */
export function intakeRoundPolylines(intake) {
  const out = []
  if (!intake || typeof intake !== 'object') return out
  for (const c of Array.isArray(intake.circles) ? intake.circles : []) {
    const centre = point(c?.c)
    if (!centre || !finite(c.r) || c.r <= 0) continue
    out.push({ handle: String(c.handle ?? ''), layer: typeof c.layer === 'string' && c.layer ? c.layer : '0', pts: circlePoints(centre[0], centre[1], centre[2], c.r), closed: true })
  }
  for (const a of Array.isArray(intake.arcs) ? intake.arcs : []) {
    const centre = point(a?.c)
    if (!centre || !finite(a.r) || a.r <= 0 || !finite(a.start_deg) || !finite(a.end_deg)) continue
    out.push({ handle: String(a.handle ?? ''), layer: typeof a.layer === 'string' && a.layer ? a.layer : '0', pts: arcPoints(centre[0], centre[1], centre[2], a.r, a.start_deg, a.end_deg), closed: false })
  }
  return out
}

function dimensionDrawPolylines(entity) {
  const schematic = dimensionSchematic(entity)
  if (!schematic.length) return []
  const { pts: [a, b], handle, layer } = schematic[2]
  return [...schematic.slice(0, 5), ...textGlyphPolylines({
    text: formatMeasurement(entity.measurement),
    pt: [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2 + DIM_TEXT_GAP, a[2]],
    height: DIM_TEXT_HEIGHT, centered: true, handle, layer,
  })]
}

// The server intake carries DXF dimensions separately from its polylines.
// Model-space records omit space metadata, including in older saved intakes.
export function intakeDimensionPolylines(intake) {
  const dimensions = intake?.dimensions
  const polylines = []
  let truncated = 0
  if (!Array.isArray(dimensions) || intake.source === 'engine') return { polylines, truncated }
  let points = 0
  for (const dimension of dimensions) {
    if (dimension?.type !== 'LINEAR' && dimension?.type !== 'ALIGNED') continue
    if (dimension.space === 'paper') continue
    if (typeof dimension.layout === 'string' && dimension.layout && dimension.layout.toLowerCase() !== 'model') continue
    const { handle } = dimension
    if (typeof handle !== 'string' || !handle.trim()) continue
    const batch = dimensionDrawPolylines({
      dimtype: dimension.type,
      def1: dimension.p1,
      def2: dimension.p2,
      dimline: dimension.dimline,
      rotationDeg: dimension.rotation_deg,
      measurement: dimension.measurement,
      layer: dimension.layer,
    })
    const size = batch.reduce((sum, polyline) => sum + polyline.pts.length, 0)
    if (points + size > MAX_POINTS) {
      truncated++
      continue
    }
    for (const polyline of batch) polylines.push({ ...polyline, handle, strokeOnly: true })
    points += size
  }
  return { polylines, truncated }
}
