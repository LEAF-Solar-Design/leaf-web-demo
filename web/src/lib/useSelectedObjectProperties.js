// Hook and pure extractors for CAD-08 selected object properties.
//
// Reads from the browser CAD engine session when available (falling back to
// intake data already loaded in the console), formats geometry values with the
// drawing's units (defaulting to "drawing units" when no unit table is present),
// and wires layer and color edits through the existing engine applyEdit command
// path so changes enter engine undo history and Undo reverts them.
//
// Deliberately imports nothing from cadedit/EngineSessionProvider.jsx or
// cadedit/engineSession.js so a VITE_CAD_EDIT=0 build keeps the bundle fence
// airtight; callers inside an ENV_CAD_EDIT guard pass the engine context in.

import { useCallback, useMemo } from 'react'

import { arcSweepDeg, expandBulgedPolylines, hexHandle } from '../cadedit/engineIntake.js'
import { formatUnits, polyArea, polyLength } from './entityMetrics.js'

export const DEFAULT_UNIT_LABEL = 'drawing units'

export const STANDARD_ACI_NAMES = Object.freeze({
  1: 'red',
  2: 'yellow',
  3: 'green',
  4: 'cyan',
  5: 'blue',
  6: 'magenta',
  7: 'white',
})

export const STANDARD_COLOR_OPTIONS = Object.freeze([
  Object.freeze({ value: 'ByLayer', label: 'ByLayer' }),
  Object.freeze({ value: 'ByBlock', label: 'ByBlock' }),
  Object.freeze({ value: 'red', label: 'red (1)' }),
  Object.freeze({ value: 'yellow', label: 'yellow (2)' }),
  Object.freeze({ value: 'green', label: 'green (3)' }),
  Object.freeze({ value: 'cyan', label: 'cyan (4)' }),
  Object.freeze({ value: 'blue', label: 'blue (5)' }),
  Object.freeze({ value: 'magenta', label: 'magenta (6)' }),
  Object.freeze({ value: 'white', label: 'white (7)' }),
])

const STANDARD_LINEWEIGHT_VALUES = new Set([
  0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40, 50,
  53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211,
])

const ENGINE_TYPE_LABELS = Object.freeze({
  LINE: 'Line',
  LWPOLYLINE: 'Polyline',
  POLYLINE: 'Polyline',
  CIRCLE: 'Circle',
  ARC: 'Arc',
  ELLIPSE: 'Ellipse',
  TEXT: 'Text',
  MTEXT: 'MText',
  POINT: 'Point',
  INSERT: 'Block insert',
  DIMENSION: 'Dimension',
  MLEADER: 'Multileader',
  '3DFACE': '3D face',
})

const INTAKE_KIND_LABELS = Object.freeze({
  polyline: 'Polyline',
  insert: 'Block insert',
  '3dface': '3D face',
  entity: 'Entity',
})

const LAYER_READONLY_TYPES = new Set(['INSERT', 'DIMENSION', 'MLEADER'])
const COLOR_READONLY_TYPES = new Set(['DIMENSION', 'MLEADER'])

function finite(value) {
  return typeof value === 'number' && Number.isFinite(value)
}

function resolveUnitLabel(unitLabel, intake) {
  if (typeof unitLabel === 'string' && unitLabel.trim()) return unitLabel.trim()
  const raw = intake?.units ?? intake?.drawing_units
  if (typeof raw === 'string' && raw.trim()) return raw.trim()
  return DEFAULT_UNIT_LABEL
}

export function formatAciValue(aci) {
  if (aci === 256) return 'ByLayer'
  if (aci === 0) return 'ByBlock'
  const named = STANDARD_ACI_NAMES[aci]
  return named ? `${named} (${aci})` : `index ${aci}`
}

export function formatEntityColor(entity) {
  if (!entity) return { display: 'ByLayer', value: 'ByLayer' }
  if (Array.isArray(entity.trueColor) && entity.trueColor.length === 3 && entity.trueColor.every(finite)) {
    const [r, g, b] = entity.trueColor
    const aci = finite(entity.aci) ? entity.aci : 256
    const rgb = `rgb(${r},${g},${b})`
    return { display: `${rgb} (nearest ${formatAciValue(aci)})`, value: rgb }
  }
  if (finite(entity.aci)) {
    const aci = entity.aci
    if (aci === 256) return { display: 'ByLayer', value: 'ByLayer' }
    if (aci === 0) return { display: 'ByBlock', value: 'ByBlock' }
    const named = STANDARD_ACI_NAMES[aci]
    if (named) return { display: `${named} (${aci})`, value: named }
    return { display: `index ${aci}`, value: String(aci) }
  }
  if (Array.isArray(entity.color) && entity.color.length === 3 && entity.color.every(finite)) {
    const [r, g, b] = entity.color
    const rgb = `rgb(${r},${g},${b})`
    return { display: rgb, value: rgb }
  }
  if (finite(entity.color) && entity.color >= 0 && entity.color <= 256) {
    const aci = entity.color
    if (aci === 256) return { display: 'ByLayer', value: 'ByLayer' }
    if (aci === 0) return { display: 'ByBlock', value: 'ByBlock' }
    const named = STANDARD_ACI_NAMES[aci]
    if (named) return { display: `${named} (${aci})`, value: named }
    return { display: `index ${aci}`, value: String(aci) }
  }
  if (typeof entity.color === 'string' && entity.color.trim()) {
    const trimmed = entity.color.trim()
    return { display: trimmed, value: trimmed }
  }
  return { display: 'ByLayer', value: 'ByLayer' }
}

export function formatEntityLineweight(weight) {
  if (!finite(weight) || weight === -1) return 'ByLayer'
  if (weight === -2) return 'ByBlock'
  if (weight === -3) return 'Default'
  return STANDARD_LINEWEIGHT_VALUES.has(weight) ? `${(weight / 100).toFixed(2)} mm` : String(weight)
}

export function formatLength(value, unitLabel = DEFAULT_UNIT_LABEL, digits = 2) {
  if (!finite(value)) return null
  return `${formatUnits(value, digits)} ${unitLabel}`
}

export function formatArea(value, unitLabel = DEFAULT_UNIT_LABEL, digits = 2) {
  if (!finite(value)) return null
  return `${formatUnits(value, digits)} sq ${unitLabel}`
}

export function formatPoint(pt, unitLabel = DEFAULT_UNIT_LABEL, digits = 2) {
  if (!Array.isArray(pt) || !finite(pt[0]) || !finite(pt[1])) return null
  const x = formatUnits(pt[0], digits)
  const y = formatUnits(pt[1], digits)
  if (finite(pt[2]) && Math.abs(pt[2]) > 1e-9) {
    return `${x}, ${y}, ${formatUnits(pt[2], digits)} ${unitLabel}`
  }
  return `${x}, ${y} ${unitLabel}`
}

function triangleArea3d(a, b, c) {
  const abx = b[0] - a[0]
  const aby = b[1] - a[1]
  const abz = (finite(b[2]) ? b[2] : 0) - (finite(a[2]) ? a[2] : 0)
  const acx = c[0] - a[0]
  const acy = c[1] - a[1]
  const acz = (finite(c[2]) ? c[2] : 0) - (finite(a[2]) ? a[2] : 0)
  const cx = aby * acz - abz * acy
  const cy = abz * acx - abx * acz
  const cz = abx * acy - aby * acx
  return 0.5 * Math.hypot(cx, cy, cz)
}

function faceArea(corners) {
  if (corners.length === 3) return triangleArea3d(corners[0], corners[1], corners[2])
  if (corners.length === 4) {
    return triangleArea3d(corners[0], corners[1], corners[2]) + triangleArea3d(corners[0], corners[2], corners[3])
  }
  return null
}

function validPoints(list) {
  if (!Array.isArray(list)) return []
  return list.filter((p) => Array.isArray(p) && finite(p[0]) && finite(p[1]))
}

function buildEngineGeometry(entity, unitLabel) {
  const rows = []
  const push = (key, label, value) => {
    if (value !== null && value !== undefined && value !== '') rows.push({ key, label, value })
  }
  const type = String(entity.type || '')
  const verts = validPoints(entity.vertices)

  if (type === 'LINE') {
    if (verts.length >= 2) {
      const len = Math.hypot(verts[1][0] - verts[0][0], verts[1][1] - verts[0][1])
      push('length', 'Length', formatLength(len, unitLabel))
      push('start', 'Start', formatPoint(verts[0], unitLabel))
      push('end', 'End', formatPoint(verts[1], unitLabel))
    }
    return rows
  }

  if (type === 'LWPOLYLINE' || type === 'POLYLINE') {
    const expanded = expandBulgedPolylines([{
      pts: verts,
      closed: entity.closed === true,
      bulges: Array.isArray(entity.bulges) ? entity.bulges : undefined,
      normal: entity.normal,
    }])[0]
    const pts = expanded?.pts || verts
    const closed = entity.closed === true
    push('vertices', 'Vertices', String(verts.length))
    push('length', closed ? 'Perimeter' : 'Length', formatLength(polyLength(pts, closed), unitLabel))
    if (closed && pts.length >= 3) {
      push('area', 'Area', formatArea(polyArea(pts), unitLabel))
    }
    if (!closed && pts.length >= 2) {
      push('start', 'Start', formatPoint(pts[0], unitLabel))
      push('end', 'End', formatPoint(pts[pts.length - 1], unitLabel))
    }
    return rows
  }

  if (type === 'CIRCLE') {
    const r = entity.radius
    if (verts[0]) push('center', 'Center', formatPoint(verts[0], unitLabel))
    if (finite(r) && r > 0) {
      push('radius', 'Radius', formatLength(r, unitLabel))
      push('length', 'Circumference', formatLength(2 * Math.PI * r, unitLabel))
      push('area', 'Area', formatArea(Math.PI * r * r, unitLabel))
    }
    return rows
  }

  if (type === 'ARC') {
    const r = entity.radius
    if (verts[0]) push('center', 'Center', formatPoint(verts[0], unitLabel))
    if (finite(r) && r > 0) {
      push('radius', 'Radius', formatLength(r, unitLabel))
      if (finite(entity.startDeg) && finite(entity.endDeg)) {
        const sweep = arcSweepDeg(entity.startDeg, entity.endDeg)
        push('length', 'Length', formatLength(r * ((sweep * Math.PI) / 180), unitLabel))
        push('angles', 'Angles', `${formatUnits(entity.startDeg, 1)}° to ${formatUnits(entity.endDeg, 1)}°`)
      }
    }
    return rows
  }

  if (type === 'ELLIPSE') {
    if (verts[0]) push('center', 'Center', formatPoint(verts[0], unitLabel))
    if (Array.isArray(entity.majorAxis) && finite(entity.majorAxis[0]) && finite(entity.majorAxis[1])) {
      const major = Math.hypot(entity.majorAxis[0], entity.majorAxis[1])
      if (major > 0) {
        push('majorRadius', 'Major radius', formatLength(major, unitLabel))
        if (finite(entity.ratio) && entity.ratio > 0) {
          const minor = major * entity.ratio
          push('minorRadius', 'Minor radius', formatLength(minor, unitLabel))
          push('area', 'Area', formatArea(Math.PI * major * minor, unitLabel))
        }
      }
    }
    return rows
  }

  if (type === 'INSERT') {
    if (typeof entity.name === 'string' && entity.name) push('block', 'Block', entity.name)
    if (Array.isArray(entity.ip)) push('insertionPoint', 'Insertion point', formatPoint(entity.ip, unitLabel))
    if (finite(entity.rotationDeg)) push('rotation', 'Rotation', `${formatUnits(entity.rotationDeg, 1)}°`)
    if (Array.isArray(entity.scale) && entity.scale.some(finite)) {
      push('scale', 'Scale', entity.scale.filter(finite).map((s) => formatUnits(s, 2)).join(', '))
    }
    return rows
  }

  if (type === 'TEXT' || type === 'MTEXT') {
    if (verts[0]) push('insertionPoint', 'Insertion point', formatPoint(verts[0], unitLabel))
    if (finite(entity.height)) push('height', 'Height', formatLength(entity.height, unitLabel))
    if (finite(entity.rotationDeg)) push('rotation', 'Rotation', `${formatUnits(entity.rotationDeg, 1)}°`)
    return rows
  }

  if (type === 'POINT') {
    if (verts[0]) push('insertionPoint', 'Insertion point', formatPoint(verts[0], unitLabel))
    return rows
  }

  if (type === 'DIMENSION') {
    if (finite(entity.measurement)) push('measurement', 'Measurement', formatLength(entity.measurement, unitLabel))
    if (typeof entity.style === 'string' && entity.style) push('style', 'Style', entity.style)
    return rows
  }

  if (type === '3DFACE') {
    if (verts.length) {
      push('corners', 'Corners', String(verts.length))
      const area = faceArea(verts)
      if (finite(area)) push('area', 'Area', formatArea(area, unitLabel))
    }
    return rows
  }

  return rows
}

function buildIntakeGeometry(entity, kind, unitLabel) {
  const rows = []
  const push = (key, label, value) => {
    if (value !== null && value !== undefined && value !== '') rows.push({ key, label, value })
  }
  if (!entity) return rows

  if (kind === 'polyline') {
    const rawPts = validPoints(entity.pts)
    const expanded = expandBulgedPolylines([{ ...entity, pts: rawPts }])[0]
    const pts = expanded?.pts || rawPts
    const closed = entity.closed === true
    push('vertices', 'Vertices', String(rawPts.length))
    push('length', closed ? 'Perimeter' : 'Length', formatLength(polyLength(pts, closed), unitLabel))
    if (closed && pts.length >= 3) {
      push('area', 'Area', formatArea(polyArea(pts), unitLabel))
    }
    if (!closed && pts.length >= 2) {
      push('start', 'Start', formatPoint(pts[0], unitLabel))
      push('end', 'End', formatPoint(pts[pts.length - 1], unitLabel))
    }
    return rows
  }

  if (kind === 'insert') {
    if (typeof entity.name === 'string' && entity.name) push('block', 'Block', entity.name)
    if (Array.isArray(entity.pt)) push('insertionPoint', 'Insertion point', formatPoint(entity.pt, unitLabel))
    if (finite(entity.rot)) push('rotation', 'Rotation', `${formatUnits(entity.rot, 1)}°`)
    if (Array.isArray(entity.scale) && entity.scale.some(finite)) {
      push('scale', 'Scale', entity.scale.filter(finite).map((s) => formatUnits(s, 2)).join(', '))
    }
    return rows
  }

  if (kind === '3dface') {
    const corners = [entity.p1, entity.p2, entity.p3, entity.p4].filter((p) => Array.isArray(p) && finite(p[0]) && finite(p[1]))
    push('corners', 'Corners', String(corners.length))
    const area = faceArea(corners)
    if (finite(area)) push('area', 'Area', formatArea(area, unitLabel))
    return rows
  }

  return rows
}

function findIntakeMatch(intake, handle) {
  if (!intake || !handle) return null
  const polyline = (intake.polylines || []).find((e) => e.handle === handle)
  if (polyline) return { entity: polyline, kind: 'polyline' }
  const insert = (intake.inserts || []).find((e) => e.handle === handle)
  if (insert) return { entity: insert, kind: 'insert' }
  const face = (intake.faces3d || []).find((e) => e.handle === handle)
  if (face) return { entity: face, kind: '3dface' }
  return null
}

function findEngineEntity(session, selectedHandle) {
  if (!session || !session.engineParsed || session.errorKind === 'crashed') return null
  const entities = Array.isArray(session.entities) ? session.entities : []
  if (session.selectedId) {
    const byId = entities.find((e) => e.id === session.selectedId)
    if (byId) return byId
  }
  if (selectedHandle) {
    return entities.find((e) => (
      hexHandle(e.id) === selectedHandle
      || String(e.handle ?? '') === selectedHandle
      || String(e.id ?? '') === selectedHandle
    )) || null
  }
  return null
}

export function collectLayerOptions(intake, session, currentLayer) {
  const seen = new Set()
  const out = []
  const add = (name) => {
    if (typeof name !== 'string') return
    const trimmed = name.trim()
    if (!trimmed || seen.has(trimmed)) return
    seen.add(trimmed)
    out.push(trimmed)
  }
  if (Array.isArray(intake?.layers)) {
    for (const name of intake.layers) add(name)
  }
  if (Array.isArray(session?.entities)) {
    for (const entity of session.entities) add(entity?.layer)
  }
  add(currentLayer)
  return out
}

export function buildColorOptions(current) {
  if (!current || !current.value) return STANDARD_COLOR_OPTIONS
  if (STANDARD_COLOR_OPTIONS.some((opt) => opt.value === current.value)) {
    return STANDARD_COLOR_OPTIONS
  }
  return [...STANDARD_COLOR_OPTIONS, { value: current.value, label: current.display || current.value }]
}

/**
 * Pure builder for selected object properties so callers and unit checks can
 * compute the exact view model without mounting a React tree.
 */
export function buildSelectedObjectProperties({
  intake = null,
  selectedHandle = null,
  selection = null,
  engine = null,
  editable = false,
  unitLabel = null,
} = {}) {
  const session = engine?.session ?? null
  const reach = engine?.reach ?? null
  const units = resolveUnitLabel(unitLabel, intake)
  const engineActive = Boolean(session && session.engineParsed && session.errorKind !== 'crashed')
  const held = reach?.state === 'held'
  const busy = Boolean(engineActive && session.busy)

  if (engineActive && Array.isArray(session.selectedIds) && session.selectedIds.length > 1) {
    return {
      object: {
        multiCount: session.selectedIds.length,
        type: `${session.selectedIds.length} objects selected`,
        layer: '',
        color: '',
        colorValue: '',
        linetype: '',
        lineweight: '',
        geometry: [],
      },
      layers: collectLayerOptions(intake, session, ''),
      colorOptions: STANDARD_COLOR_OPTIONS,
      editable: false,
      canEditLayer: false,
      canEditColor: false,
      busy,
      unitLabel: units,
      targetId: null,
    }
  }

  const engineEntity = findEngineEntity(session, selectedHandle)
  const effectiveHandle = selectedHandle || (engineEntity ? hexHandle(engineEntity.id) : null)
  const intakeMatch = findIntakeMatch(intake, effectiveHandle)

  if (!engineEntity && !intakeMatch && !selection) {
    return {
      object: null,
      layers: collectLayerOptions(intake, session, ''),
      colorOptions: STANDARD_COLOR_OPTIONS,
      editable: false,
      canEditLayer: false,
      canEditColor: false,
      busy,
      unitLabel: units,
      targetId: null,
    }
  }

  const rawType = engineEntity?.type || intakeMatch?.kind || selection?.kind || 'entity'
  const type = engineEntity
    ? (ENGINE_TYPE_LABELS[engineEntity.type] || String(engineEntity.type || 'Entity'))
    : (INTAKE_KIND_LABELS[intakeMatch?.kind || selection?.kind] || 'Entity')

  const layer = engineEntity
    ? (typeof engineEntity.layer === 'string' && engineEntity.layer ? engineEntity.layer : '0')
    : (intakeMatch?.entity?.layer || selection?.layer || '0')

  const colorInfo = engineEntity
    ? formatEntityColor(engineEntity)
    : formatEntityColor(intakeMatch?.entity)

  const linetype = engineEntity
    ? (typeof engineEntity.linetype === 'string' && engineEntity.linetype ? engineEntity.linetype : 'ByLayer')
    : (typeof intakeMatch?.entity?.linetype === 'string' && intakeMatch.entity.linetype ? intakeMatch.entity.linetype : 'ByLayer')

  const lineweight = engineEntity
    ? formatEntityLineweight(engineEntity.lineweight)
    : formatEntityLineweight(intakeMatch?.entity?.lineweight)

  const engineGeometry = engineEntity ? buildEngineGeometry(engineEntity, units) : []
  const geometry = engineGeometry.length > 0
    ? engineGeometry
    : buildIntakeGeometry(intakeMatch?.entity, intakeMatch?.kind || selection?.kind, units)

  const entityEditable = Boolean(editable && engineActive && !held && engineEntity)
  const engineType = engineEntity?.type || ''
  const canEditLayer = Boolean(
    entityEditable
    && engineEntity.editable !== false
    && !LAYER_READONLY_TYPES.has(engineType),
  )
  const canEditColor = Boolean(
    entityEditable
    && (engineEntity.editable !== false || engineType === 'INSERT')
    && !COLOR_READONLY_TYPES.has(engineType),
  )

  return {
    object: {
      id: engineEntity?.id ?? null,
      handle: effectiveHandle || '',
      type,
      rawType,
      layer,
      color: colorInfo.display,
      colorValue: colorInfo.value,
      linetype,
      lineweight,
      geometry,
      source: engineEntity ? 'engine' : 'intake',
    },
    layers: collectLayerOptions(intake, session, layer),
    colorOptions: buildColorOptions(colorInfo),
    editable: canEditLayer || canEditColor,
    canEditLayer,
    canEditColor,
    busy,
    unitLabel: units,
    targetId: engineEntity?.id ?? null,
  }
}

/**
 * React hook returning pure props + edit callbacks for <ObjectProperties />.
 */
export function useSelectedObjectProperties({
  intake = null,
  selectedHandle = null,
  selection = null,
  engine = null,
  editable = false,
  unitLabel = null,
} = {}) {
  const model = useMemo(
    () => buildSelectedObjectProperties({ intake, selectedHandle, selection, engine, editable, unitLabel }),
    [intake, selectedHandle, selection, engine, editable, unitLabel],
  )

  const applyEdit = engine?.session?.actions?.applyEdit ?? null
  const { targetId, canEditLayer, canEditColor, busy, object } = model

  const onChangeLayer = useCallback((nextLayer) => {
    if (!canEditLayer || busy || !targetId || typeof applyEdit !== 'function') return
    const trimmed = String(nextLayer ?? '').trim()
    if (!trimmed || trimmed === object?.layer) return
    applyEdit('setLayer', { layer: trimmed }, { targetId })
  }, [applyEdit, busy, canEditLayer, object?.layer, targetId])

  const onChangeColor = useCallback((nextColor) => {
    if (!canEditColor || busy || !targetId || typeof applyEdit !== 'function') return
    const trimmed = String(nextColor ?? '').trim()
    if (!trimmed || trimmed === object?.colorValue) return
    applyEdit('setColor', { aci: trimmed }, { targetId })
  }, [applyEdit, busy, canEditColor, object?.colorValue, targetId])

  return useMemo(() => ({
    object: model.object,
    layers: model.layers,
    colorOptions: model.colorOptions,
    editable: model.editable,
    canEditLayer: model.canEditLayer,
    canEditColor: model.canEditColor,
    busy: model.busy,
    unitLabel: model.unitLabel,
    onChangeLayer,
    onChangeColor,
  }), [model, onChangeLayer, onChangeColor])
}

export default useSelectedObjectProperties
