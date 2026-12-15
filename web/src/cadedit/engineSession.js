/**
 * engineSession — the ONE engine-session store (convergence W1,
 * docs/convergence/ACCEPTANCE.md "Engine-session ownership", binding).
 *
 * Extracted from CadEditSurface.jsx, which is now the (still only) CONSUMER.
 * The store owns, and is the only thing that owns: EngineBoundary
 * construction, worker lifetime, document bytes and documentId, the entity
 * list, selection identity, edit dispatch (delete / translate / move-vertex /
 * add-vertex / delete-vertex / set-layer), the save-as-version flow, the
 * re-parse-written-bytes truth, and the busy / error / refusal states. The
 * PropertiesDock and every other cockpit surface CONSUME this store; none of
 * them may construct a second EngineBoundary.
 *
 * LICENSE FENCE (docs/CAD-ENGINE-LICENSE-FENCE.md, deny rule 3). This module
 * NEVER names the engine worker path. `createWorker` is a REQUIRED injected
 * dependency, so the one fence-legal `new Worker(new URL(..., import.meta.url))`
 * spawn site stays exactly where it is today — in CadEditSurface.jsx — and
 * this extraction adds no second legal site to bless. Every engine MESSAGE
 * still crosses EngineBoundary, unmodified, which stays the sole
 * schema-validating channel in both directions. The only thing this module
 * attaches to the raw worker handle is a DEATH WATCH (`error` /
 * `messageerror`), because worker LIFETIME is this store's by contract and
 * lifetime includes death; no engine payload is read there.
 *
 * HARDENING CONTRACT, stated so it survives the next edit:
 *   * Every async leg carries a generation token. A file read, or a save,
 *     that resolves after a reset or a drawing switch is ABANDONED — it never
 *     seats bytes from a document that is no longer open (no cross-document
 *     bleed).
 *   * The byte cap is checked against File.size BEFORE any read, so an
 *     oversized file costs a comparison, never a decode, and never a spawn.
 *   * Malformed edit inputs are refused in this module, before the boundary,
 *     so a bad delta is a typed refusal instead of an engine round trip.
 *   * The worker is spawned lazily on the first open, never at mount.
 *   * State is ONE frozen record behind ONE setState: a transition costs one
 *     render, not one per field.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { EngineBoundary } from '../cad/engineWorker.js'
import { SESSION_ERROR } from './engineSessionErrors.js'
import { humanizeError } from '../errorHumanize.js'
import { offsetEntity } from './offset.js'
import { MAX_BATCH_STEPS, MAX_COORD, MAX_INTERSECT_POINTS, chamferLines, extendEntity, filletLines, trimEntity } from './intersect.js'
import { clipboardRecord, describeRecord, pasteOp } from './clipboard.js'
import { diffPlan } from './mutationDiff.js'
import { savedStatusSuffix } from './projectCadSync.js'
import { NO_IDS, withSelection, surviveSelectionIds, addId, toggleId, replaceIds, multiSelectionRefusal, SELECTION_EDIT_OPS, MAX_SELECTION_EDIT_ENTITIES } from './selection.js'

// Mirrors the worker's own bound. Checked against File.size BEFORE any read.
export const MAX_DOCUMENT_BYTES = 16 * 1024 * 1024

/**
 * Which geometry the entity list currently describes — the ACCEPTANCE
 * "optimistic vs reparsed geometry" state, exposed rather than implied.
 *
 *   ENGINE_PARSE   the engine's parse of the bytes we HANDED it (a load)
 *   ENGINE_REPARSE the engine's re-parse of the bytes it WROTE (an edit) —
 *                  what a reader of the saved file would actually see
 *   OPTIMISTIC     geometry this client predicted and the engine has not
 *                  confirmed. No path produces it today; the value exists so
 *                  a consumer can already distinguish it rather than assume
 *                  every list is engine truth.
 */
export const GEOMETRY_SOURCE = Object.freeze({
  OPTIMISTIC: 'optimistic',
  ENGINE_PARSE: 'engine-parse',
  ENGINE_REPARSE: 'engine-reparse',
})

/** Typed session errors. `CRASHED` is recoverable: open a document again. */
// The typed error kinds live in their own module so web/src/lib/actionRegistry.js
// (React-free by contract) can read them without importing this hook module.
// Re-exported here unchanged: every existing importer keeps its path.
export { SESSION_ERROR } from './engineSessionErrors.js'

const NO_ENTITIES = Object.freeze([])

export function drawingUnitFromBytes(bytes) {
  const header = new TextDecoder().decode(bytes.subarray(0, 65536))
  const section = header.match(/(?:^|\r?\n)\s*0\r?\nSECTION\r?\n\s*2\r?\nHEADER\r?\n([\s\S]*?)(?:\r?\n\s*0\r?\nENDSEC|$)/)
  const code = section?.[1].match(/(?:^|\r?\n)\s*9\r?\n\$INSUNITS\r?\n\s*70\r?\n\s*(\d+)\s*(?:\r?\n|$)/)?.[1]
  return ({ 1: 'in', 2: 'ft', 4: 'mm', 5: 'cm', 6: 'm' })[Number(code)] ?? null
}

const CHANGE_NAMES = Object.freeze({
  move: 'Move', copy: 'Copy', delete: 'Erase', setLayer: 'Layer change', setColor: 'Colour change',
  setLinetype: 'Linetype change', setLineweight: 'Lineweight change', setVertices: 'Shape change',
  addVertex: 'Add vertex', moveVertex: 'Move vertex', deleteVertex: 'Delete vertex',
  createLine: 'Draw line', createCircle: 'Draw circle', createArc: 'Draw arc', createText: 'Place text',
  createPolyline: 'Draw polyline', createRectangle: 'Draw rectangle', createPoint: 'Place point',
  createEllipse: 'Draw ellipse', createInsert: 'Place block', createDimension: 'Place dimension',
  dimlinear: 'Place linear dimension', dimaligned: 'Place aligned dimension',
  createMleader: 'Place multileader', createBlock: 'Create block', createGroup: 'Group', removeGroup: 'Ungroup',
  group: 'Group', ungroup: 'Ungroup', matchprop: 'Match properties', offset: 'Offset', trim: 'Trim',
  extend: 'Extend', break: 'Break', join: 'Join', fillet: 'Fillet', chamfer: 'Chamfer',
  mirror: 'Mirror', rotate: 'Rotate', scale: 'Scale', array: 'Array', arrayRect: 'Array', arrayPolar: 'Polar array',
  explode: 'Explode', undo: 'Undo', redo: 'Redo', save: 'Save', setArc: 'Arc change',
})
const changeName = (op) => Object.hasOwn(CHANGE_NAMES, op) ? CHANGE_NAMES[op] : 'Change'
const CAD_REFUSALS = Object.freeze({
  line_zero_length: 'The line needs two different endpoints. Choose another point and retry.',
  line_has_fixed_endpoints: 'A line needs both endpoints. Move an endpoint instead.',
  bad_entity_id: 'The selected object is no longer available. Select it again and retry.',
  bad_entity_handle: 'The selected object could not be identified. Select it again and retry.',
  handle_precision_lost: 'The drawing has an object reference that cannot be read safely. Open another DXF file.',
  create_returned_no_handle: 'The new object could not be identified. Undo and try drawing it again.',
  explode_returned_no_parts: 'Exploding this object produced no parts. Undo and select another object.',
  array_returned_no_copies: 'The array produced no copies. Undo and check the count and spacing.',
  entity_handle_not_found: 'The selected object was not found. Select another object and retry.',
  entity_index_out_of_range: 'The selected object is outside the drawing. Select it again and retry.',
  no_document_loaded: 'No drawing is open. Open a drawing and retry.',
  bad_document_bytes: 'The drawing could not be read. Open another DXF file and retry.',
  document_too_large: 'This drawing exceeds the 16 MB size limit. Open a smaller drawing.',
  bad_document_id: 'The drawing name could not be read. Open the drawing again.',
  bad_message: 'The drawing command could not be read. Try the command again.',
  engine_unavailable: 'Drawing tools are unavailable. Reopen the drawing and retry.',
  batch_empty: 'There are no changes to apply. Choose a change and retry.',
  batch_too_many_steps: 'There are too many changes to apply at once. Select fewer objects and retry.',
  batch_nested: 'These combined changes cannot run together. Apply them separately.',
  batch_snapshot_failed: 'The drawing could not be prepared for these changes. Reopen it and retry.',
  batch_restore_failed: 'The drawing could not be restored after the failed change. Open the drawing again.',
  batch_write_failed: 'These changes could not be written to the drawing. Retry or reopen the drawing.',
  batch_parse_failed: 'The changed drawing could not be read. Undo and retry the change.',
  batch_projection_failed: 'The changed objects could not be displayed. Reopen the drawing and retry.',
  parse_failed: 'The drawing could not be read. Open another DXF file and retry.',
  created_entity_lost: 'The new object could not be found. Undo and try drawing it again.',
  coordinate_not_finite: 'The coordinates must be numbers. Correct the points and retry.',
  delta_not_finite: 'The displacement must be a number. Correct the distance and retry.',
  radius_not_positive: 'The radius must be greater than zero. Enter another radius and retry.',
  scale_not_positive: 'The scale must be greater than zero. Enter another scale and retry.',
  arc_sweep_zero: 'The arc needs different start and end angles. Change an angle and retry.',
  circle_has_no_sweep: 'A circle has no start or end angle. Select an arc instead.',
  mirror_line_zero_length: 'The mirror line needs two different points. Choose another point and retry.',
  ellipse_axis_zero: 'The ellipse axis must have length. Choose an endpoint away from its centre.',
  ellipse_ratio_out_of_range: 'The ellipse ratio must be greater than zero and at most one. Correct it and retry.',
  points_not_pairs: 'Each point needs two coordinates. Enter x,y pairs and retry.',
  polyline_needs_two_vertices: 'A polyline needs at least two points. Add another point and retry.',
  polyline_too_many_vertices: 'The polyline has too many points. Use fewer points and retry.',
  bulge_not_finite: 'The curve amount must be a number. Correct it and retry.',
  bulges_not_per_vertex: 'Each point needs one curve amount. Correct the curve values and retry.',
  bulges_not_a_list: 'Enter the curve amounts as a list, one per point, and retry.',
  vertex_index_out_of_range: 'That vertex is no longer available. Select another vertex and retry.',
  entity_kind_has_no_vertex_list: 'This object has no editable vertices. Select a line or polyline.',
  entity_kind_not_an_arc: 'This object is not an arc. Select an arc and retry.',
  entity_kind_not_editable: 'This kind of object can only be viewed here. Select another object.',
  entity_not_explodable: 'This object cannot be exploded. Select a block or polyline.',
  explode_too_many_parts: 'Exploding this object would create too many parts. Choose a smaller object.',
  color_index_out_of_range: 'Choose a colour from 1 to 255, ByLayer or ByBlock and retry.',
  lineweight_not_valid: 'Choose a standard lineweight, ByLayer, ByBlock or Default and retry.',
  layer_name_empty: 'Enter a layer name and retry.',
  layer_name_too_long: 'The layer name is too long. Shorten it and retry.',
  group_name_invalid: 'Use a group name of 1 to 255 letters, numbers or spaces.',
  group_name_exists: 'That group name is already used. Choose another name.',
  group_needs_two_members: 'Select at least two distinct objects.',
  group_not_found: 'That group no longer exists. Choose an existing group and retry.',
  group_member_not_editable: 'One group member cannot be edited. Select editable objects and retry.',
  group_dictionary_missing: 'Groups could not be read from this drawing. Reopen it and retry.',
  group_projection_failed: 'Groups could not be displayed. Reopen the drawing and retry.',
  mleader_style_unknown: 'Choose a callout style available in this drawing and retry.',
  dimension_points_coincide: 'The dimension needs two different points. Choose another point and retry.',
  dimension_projection_zero: 'The dimension has no length at this angle. Choose another angle or point.',
  dimension_rotation_not_allowed: 'Only a linear dimension can be rotated. Choose a linear dimension.',
  dimension_type_not_supported: 'Choose a linear or aligned dimension and retry.',
  insert_name_invalid: 'Enter a valid block name and retry.',
  insert_scale_zero: 'A block scale cannot be zero. Enter another scale and retry.',
  array_count_not_positive: 'The array count must be positive. Correct the count and retry.',
  array_spacing_zero: 'Array copies need spacing. Enter a distance and retry.',
  array_sweep_zero: 'The array needs a nonzero angle. Enter another angle and retry.',
  array_sweep_past_full_turn: 'The array angle cannot exceed a full turn. Reduce the angle and retry.',
  array_too_many_copies: 'The array would create too many copies. Reduce the count and retry.',
  text_empty: 'Enter the text to place and retry.',
  text_too_long: 'The text is too long. Shorten it and retry.',
  text_control_character: 'Text cannot contain control characters. Remove them and retry.',
  text_caret: 'Text cannot contain a caret. Remove it and retry.',
  text_height_not_positive: 'Text height must be greater than zero. Enter another height and retry.',
  block_base_not_finite: 'The block base point must contain numbers. Correct it and retry.',
  block_child_not_editable: 'One object cannot be included in a block. Select editable objects and retry.',
  block_member_missing: 'One block member is missing. Select the members again and retry.',
  block_name_invalid: 'Use a new block name without reserved punctuation and retry.',
  block_name_exists: 'That block name is already used. Choose another name.',
  block_bases_unknown: 'The block base points could not be read. Save as a text DXF file and reopen it.',
  block_base_invalid: 'The block base needs two valid coordinates. Correct the point and retry.',
  block_insert_layer: 'The new block must be placed on layer 0. Choose layer 0 and retry.',
  block_member_count: 'Select between 1 and 60 objects for the block and retry.',
  block_member_duplicate: 'The same object was included twice. Select distinct block members and retry.',
  block_member_kind: 'This block needs lines, polylines, circles or arcs. Select those objects and retry.',
  block_member_space: 'Block members must be in the drawing area. Select objects outside existing blocks.',
  block_member_normal: 'Block members must lie flat in the drawing. Select flat objects and retry.',
  block_member_width: 'Block members cannot have polyline width. Remove the width and retry.',
  block_member_bulge: 'Block members cannot have curved polyline segments. Select straight segments and retry.',
  block_member_byblock: 'Block members cannot use ByBlock properties. Choose explicit properties and retry.',
  block_member_dimension: 'An object defining a dimension cannot be included in a block. Select other objects and retry.',
  block_member_group: 'A block member is already grouped. Ungroup it before creating the block.',
  block_members_invalid: 'The block members could not be identified. Select them again and retry.',
  block_not_defined: 'The block is not defined in this drawing. Choose an available block and retry.',
  block_incomplete: 'The block is incomplete in this drawing. Choose another block and retry.',
  dimstyle_not_loaded: 'The dimension style is not loaded in this drawing. Choose an available style and retry.',
  block_create_failed: 'The block could not be created. Select its members again and retry.',
  create_failed: 'The object could not be created. Check its points and retry.',
  block_base_retention_failed: 'The block base point could not be preserved. Open another DXF file.',
  block_marker_handle_collision: 'The block conflicts with an existing object. Reopen the drawing and retry.',
  block_name_scan_truncated: 'The block names could not all be checked. Reopen a smaller drawing and retry.',
  block_catalogue_projection_failed: 'The block list could not be read. Reopen the drawing and retry.',
  dimstyle_catalogue_projection_failed: 'Dimension styles could not be read. Reopen the drawing and retry.',
  linetype_catalogue_projection_failed: 'Linetypes could not be read. Reopen the drawing and retry.',
  mleader_style_catalogue_projection_failed: 'Callout styles could not be read. Reopen the drawing and retry.',
})

const NATIVE_LAYOUT_RESHAPE = 'Generated tracker frames can be moved or rotated, not reshaped.'
const NATIVE_LAYOUT_PROPERTIES = 'Generated tracker frames keep their properties. Move or rotate the frame instead.'
const NATIVE_LAYOUT_FALLBACK = 'The generated layout could not be updated. Reopen the drawing and retry.'
const NATIVE_LAYOUT_REFUSALS = Object.freeze({
  owned_entity_missing: 'Generated tracker frames cannot be erased here. Change the layout inputs and generate again, or move the frame.',
  managed_entity_added: 'New objects cannot go on the generated tracker or piling layers. Draw on another layer.',
  frame_shape: NATIVE_LAYOUT_RESHAPE,
  frame_winding: NATIVE_LAYOUT_RESHAPE,
  frame_vertices: NATIVE_LAYOUT_RESHAPE,
  owned_fields: NATIVE_LAYOUT_PROPERTIES,
  owned_codes: NATIVE_LAYOUT_PROPERTIES,
  owned_attribute: NATIVE_LAYOUT_PROPERTIES,
})

export function cadMessage(reason, op) {
  let text = String(reason ?? '')
  const wrapped = text.match(/^(?:Edit|Draw) refused \(([^)]+)\): (.*)$/)
  if (wrapped) { op = wrapped[1]; text = wrapped[2] }
  const action = text.match(/^([A-Za-z]+) refused:/)?.[1]
  if (!op && action) op = Object.keys(CHANGE_NAMES).find((id) => CHANGE_NAMES[id].toLowerCase() === action.toLowerCase())
  // A batch prefix identifies where the failure happened, not what the user
  // must correct. Preserve the specific underlying reason.
  const step = text.match(/^step_\d+_([^:]+)(?::(.*))?$/)
  if (step) { if (!op || op === 'batch') op = step[1]; text = step[2] || step[1] }
  // A generated solar layout owns its frames and piles; the worker refuses any
  // edit that breaks that contract. Name the rule, never the raw code, and
  // never suggest a retry that cannot succeed.
  const nativeLayout = text.match(/^(?:native_export_failed:)?native_layout:([a-z_]+)/)
  if (nativeLayout) return humanizeError(Object.hasOwn(NATIVE_LAYOUT_REFUSALS, nativeLayout[1]) ? NATIVE_LAYOUT_REFUSALS[nativeLayout[1]] : NATIVE_LAYOUT_FALLBACK)
  const code = text.split(':')[0]
  if (Object.hasOwn(CAD_REFUSALS, code)) return humanizeError(CAD_REFUSALS[code])
  if (code === 'linetype_not_loaded') {
    const name = text.slice(code.length + 1)
    return humanizeError(name
      ? `Property refused: linetype ${name} is not loaded in this drawing`
      : 'Choose a linetype loaded in this drawing and retry.')
  }
  if (code === 'unknown_op') return humanizeError(`${changeName(op)} is not available here. Choose another command.`)
  if (code === 'engine_lacks_op' || code === 'engine_lacks_create') return humanizeError(`${changeName(op || text.split(':')[1])} is unavailable in this drawing. Reopen it and retry.`)
  if (/\bINSERT is placed/.test(text)) return humanizeError('A block can be placed here but not edited.')
  if (/\bdimension is placed/i.test(text)) return humanizeError('A dimension can be placed here but not edited.')
  if (/\bmleader is placed/i.test(text)) return humanizeError('A multileader can be placed here but not edited.')
  if (/keeps its layer in this round/.test(text)) return humanizeError('Match refused: the block keeps its layer. Choose another property to copy.')
  if (/read-only entity kind/.test(text)) return humanizeError('This kind of object can only be viewed here. Select another object.')
  if (/the boundary rejected|refused by the boundary/.test(text)) return humanizeError(`${changeName(op)} could not be sent. Try again or reopen the drawing.`)
  if (/not a pinned target/.test(text)) return humanizeError(`${changeName(op)} works on the current selection. Select the objects and retry.`)
  if (/the target entity is no longer/.test(text)) return humanizeError(`${changeName(op)} refused: the target object is no longer in the drawing.`)
  if (/APS rejected the plan/.test(text)) return humanizeError('The project could not accept these changes. Download the drawing to keep them.')
  if (/unknown operation|unknown step/.test(text)) return humanizeError(`${changeName(op)} is not available here. Choose another command.`)
  if (/the plan has no steps/.test(text)) return humanizeError(CAD_REFUSALS.batch_empty)
  if (/the plan has more than/.test(text)) return humanizeError(CAD_REFUSALS.batch_too_many_steps)
  if (/step \S+ names no entity/.test(text)) return humanizeError('A change has no selected object. Select the object again and retry.')
  if (/a layer step names no layer/.test(text)) return humanizeError('Enter a layer name and retry.')
  if (/a colour step has an invalid ACI/.test(text)) return humanizeError(CAD_REFUSALS.color_index_out_of_range)
  if (/a linetype step names no linetype/.test(text)) return humanizeError('Choose a linetype and retry.')
  if (/a lineweight step has an invalid value/.test(text)) return humanizeError(CAD_REFUSALS.lineweight_not_valid)
  if (/a geometry step needs \d+ to \d+ points/.test(text)) return humanizeError('The shape has too few or too many points. Choose a simpler shape and retry.')
  if (/a geometry step has a point that is not a number|an arc step has a value that is not a number/.test(text)) return humanizeError(CAD_REFUSALS.coordinate_not_finite)
  if (/a geometry step needs one bulge per point/.test(text)) return humanizeError(CAD_REFUSALS.bulges_not_per_vertex)
  if (/an arc step needs a radius greater than 0/.test(text)) return humanizeError(CAD_REFUSALS.radius_not_positive)
  if (/an arc step needs a start and end that differ/.test(text)) return humanizeError(CAD_REFUSALS.arc_sweep_zero)
  if (/eligible inline child|same-plan ordinals/.test(text)) return humanizeError('Save refused: save the new objects before creating the block, then retry.')
  const clipboard = text.match(/^(Copy|Cut) refused: a (\S+) of this kind cannot go on the clipboard yet\.$/)
  if (clipboard) {
    const kind = ({ INSERT: 'block', DIMENSION: 'dimension', MLEADER: 'multileader', HATCH: 'hatch', SPLINE: 'spline', XLINE: 'construction line', RAY: 'ray', SOLID: 'solid', OPAQUE: 'read-only object' })[clipboard[2]] || 'object of this kind'
    return humanizeError(`${clipboard[1]} refused: this ${kind} cannot be copied here. Select another object.`)
  }
  if (/\bhandle\b|the plan cannot carry|engine does not carry/.test(text)) return humanizeError(`${changeName(op)} is unavailable for this object. Download the drawing to keep your changes.`)
  if (/^[a-z][a-z_]+(?::|$)|\bat .+\(.+:\d+/.test(text)) return humanizeError(`${changeName(op)} could not be applied. Try again or reopen the drawing.`)
  for (const [id, name] of Object.entries(CHANGE_NAMES)) {
    if (text.startsWith(`${id} refused:`)) text = name + text.slice(id.length)
  }
  text = text.replace(/ in this round/g, '').replace(/ in the browser engine/g, ' here').replace(/\bengine\b/g, 'drawing tools').replace(/[\u2013\u2014]/g, ',')
  // Angle notation belongs to the point syntax help, not transport text.
  if (/is not a point: use x,y, @dx,dy, dist<angle or @dist<angle\.$/.test(text)) {
    return humanizeError(text.replaceAll('<angle', '(angle')).replaceAll('(angle', '<angle')
  }
  return humanizeError(text)
}

// Keep the catalogue on the entity snapshot: existing viewer consumers take
// this array, and committed/undo snapshots must carry the same definitions.
export function projectionEntities(message) {
  const entities = Array.isArray(message?.entities) ? message.entities : NO_ENTITIES
  const blocks = message?.blocks ?? entities.blocks
  const groups = message?.groups ?? entities.groups
  // W4g-7b-03c: the LTYPE catalogue rides the same way blocks does, so a
  // consumer that reads `session.entities.linetypes` sees it survive an
  // undo/redo re-load exactly like the block catalogue does.
  const linetypes = message?.linetypes ?? entities.linetypes
  const linetypesTruncated = (message?.linetypesTruncated ?? entities.linetypesTruncated) === true
  // W4g-7b-04c: the DIMSTYLE catalogue rides the same way blocks/linetypes
  // do, so createDimension's style validation sees it survive undo/redo.
  const dimstyles = message?.dimstyles ?? entities.dimstyles
  const mlstyles = message?.mlstyles ?? entities.mlstyles
  if (!Array.isArray(groups) && !Array.isArray(blocks) && !Array.isArray(linetypes) && !Array.isArray(dimstyles) && !Array.isArray(mlstyles) && !linetypesTruncated) return entities
  const next = entities.slice()
  if (Array.isArray(groups)) next.groups = groups
  if (Array.isArray(blocks)) next.blocks = blocks
  next.blocksTruncated = (message?.blocksTruncated ?? entities.blocksTruncated) === true
  if (Array.isArray(linetypes)) next.linetypes = linetypes
  next.linetypesTruncated = linetypesTruncated
  if (Array.isArray(dimstyles)) next.dimstyles = dimstyles
  if (Array.isArray(mlstyles)) next.mlstyles = mlstyles
  return next
}

function validEditSuccess(message) {
  const bytes = message.bytes
  if (!ArrayBuffer.isView(bytes) || Object.prototype.toString.call(bytes) !== '[object Uint8Array]'
      || bytes.byteLength === 0 || bytes.byteLength > MAX_UNDO_BYTES
      || (message.byteLength !== undefined && message.byteLength !== bytes.byteLength)) return false
  return Array.isArray(message.entities) && message.entities.every(entity => entity
    && typeof entity.type === 'string'
    && (typeof entity.id === 'string' || (typeof entity.id === 'number' && Number.isFinite(entity.id)))
    && (entity.vertices === undefined || (Array.isArray(entity.vertices) && entity.vertices.every(point =>
      Array.isArray(point) && point.length >= 2 && point.every(Number.isFinite)))))
}

const INITIAL_SESSION = Object.freeze({
  documentId: '',
  documentOrigin: null,
  documentLoadIdentity: null,
  documentSourceIdentity: null,
  entities: NO_ENTITIES,
  entityCount: 0,
  blockBasePatched: false,
  selectedIds: NO_IDS,
  ...withSelection([]),
  status: '',
  savedBytes: null,
  drawingUnit: null,
  // W4g-1b: the bytes the last successful save committed (the same reference
  // `savedBytes` held then). `dirty` below is savedBytes !== committedBytes:
  // an undo back to the committed snapshot reads clean by reference.
  committedBytes: null,
  // W4g-3b: the entity list the HEAD document loaded with (null for a hand
  // import, which has no head to diff against). A save posts the diff of the
  // current list against it as the mutation plan; a successful save moves it
  // to the list just saved. The snapshot stack never touches it: an undo back
  // to the loaded state diffs to nothing.
  committedEntities: null,
  committedVersion: null,
  busy: false,
  // Engine-truth gate (ACCEPTANCE): entity/byte readouts render ONLY for a
  // document that actually passed through the engine. There is no setter for
  // this outside a `documentLoaded` message, so a server-loaded intake can
  // never turn it on.
  engineParsed: false,
  geometrySource: null,
  errorKind: null,
  receipt: null,
  savedVersion: null,
  // W4g-5c: the session clipboard, ONE frozen record of copied geometry.
  // Not bytes and not a live entity: an entity would go stale the moment
  // the document is edited, since the list is replaced wholesale on every
  // apply. Survives a document switch on purpose, the way every clipboard
  // a drafter already uses does; cleared only by reset.
  clipboard: null,
  // W4f slice F: how many engine edits can be undone / redone right now.
  // The snapshots themselves (whole-document bytes) live in refs, never in
  // React state; these counts are what the affordances read.
  undoDepth: 0,
  redoDepth: 0,
})

const CRASH_STATUS = 'Drawing tools stopped unexpectedly. Open a drawing again to restart them.'

// W4f slice F: undo is a bytes-snapshot stack. Every applied edit re-parses
// the WHOLE written document and hands the bytes back, so the state before an
// edit is exactly the bytes that were current then, and undoing is re-loading
// them through the same loadDocument path the open uses. Bounded by total
// bytes, not count: a 16 MB document would make fifty snapshots 800 MB.
export const MAX_UNDO_BYTES = 64 * 1024 * 1024

function trimSnapshots(stack, limit = MAX_UNDO_BYTES) {
  let total = 0
  for (const snap of stack) total += snap.bytes.length
  while (stack.length > 1 && total > limit) {
    total -= stack.shift().bytes.length
  }
  return stack
}

// W4f-9: an operand is a decimal literal or nothing. Number.parseFloat read
// "10abc" as 10 and "1,5" as 1, so a typo drew a wrong line instead of a
// refusal; the strict reading (the same grammar the prompt's point
// expressions use) fails closed on anything that is not a finite number.
const DECIMAL_LITERAL = /^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$/
export function readNumber(raw) {
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : null
  if (typeof raw !== 'string') return null
  const text = raw.trim()
  if (!text || text.length > 64 || !DECIMAL_LITERAL.test(text)) return null
  const n = Number(text)
  return Number.isFinite(n) ? n : null
}

function fmtDelta(raw) {
  return readNumber(raw)
}

function numericRefusal(verb, fields, allFields) {
  const failed = fields.filter(([, value]) => value === null).map(([key]) => key)
  if (!failed.length) return null
  const names = failed.length === 1 ? failed[0] : `${failed.slice(0, -1).join(', ')} and ${failed.at(-1)}`
  if (failed.length === fields.length) return `${verb} refused: ${allFields || names} must all be numbers.`
  return `${verb} refused: ${names} must be ${failed.length === 1 ? 'a number' : 'numbers'}.`
}

// W4g-7b-02c-e: the ONE name rule an INSERT's block name must pass, shared by
// the store's own validation and the prompt's datalist (EngineRibbonClusters.jsx),
// so the datalist never offers a name a typed selection would then refuse:
// trimmed, non-empty, not `*`-prefixed (anonymous blocks are never insertable
// by name), no `|` (the plan's field separator) or CR/LF, at most 255 chars,
// and printable ASCII only (mirrors mutation_plan.py's 0x20..0x7E refusal, so
// the datalist never offers a name the server would refuse on save).
// Returns the trimmed spelling to offer or compare, or null when the name
// itself (not the definition it might name) is inadmissible.
export function admissibleBlockName(rawName) {
  const trimmed = String(rawName ?? '').trim()
  if (!trimmed || trimmed.startsWith('*') || /[|\r\n]/.test(trimmed) || [...trimmed].length > 255) return null
  if ([...trimmed].some((ch) => ch.codePointAt(0) < 0x20 || ch.codePointAt(0) > 0x7e)) return null
  return trimmed
}

export function admissibleServerName(name) {
  return typeof name === 'string' && /^[A-Za-z0-9][A-Za-z0-9 _.$-]{0,254}$/.test(name)
}

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('')
}

/**
 * Selection identity across an edit (ACCEPTANCE, required state): the
 * selection SURVIVES when the entity survives the re-parse, and CLEARS when
 * it does not. Pure so the rule is checkable on its own.
 */
export function surviveSelection(previousId, entities) {
  if (!previousId) return ''
  return (entities || []).some((entity) => entity.id === previousId) ? previousId : ''
}

/** The W4d Draw group's operations: creation needs no selection. */
// W4g-7b-04c-3: dimLinear / dimAligned are the seat ops the ribbon, the
// command words and the picks all name; they lower to createDimension below
// (WORKER_OP, buildCreatePayload) the same way createRectangle lowers to
// createPolyline.
export const CREATE_OPS = Object.freeze(['createLine', 'createCircle', 'createArc', 'createPolyline', 'createRectangle', 'createText', 'createPoint', 'createEllipse', 'createInsert', 'createDimension', 'dimLinear', 'dimAligned'])
// W4g-4: edits that MAKE an entity (a displaced copy, a mirrored copy, the
// segments of an explode) report what they made by id like the Draw group
// does; the selection lands on it.
/// The most copies one ARRAY may add. The engine carries the same number,
/// so a count the prompt refuses could not have reached the document either.
/// The most characters one TEXT may carry; the engine carries the same number.
export const MAX_TEXT_CHARS = 1024

export const MAX_ARRAY_COPIES = 1000

export const CREATING_EDITS = Object.freeze(['copy', 'mirror', 'explode', 'arrayRect', 'arrayPolar', 'batch'])
// W4g-6: the verbs whose geometry is planned in the browser (intersect.js)
// and applied by the engine as ONE batch. `edge` names the second entity
// the prompt asks for; `point` names the point on the selection.
export const INTERSECT_VERBS = Object.freeze({
  trim: { name: 'Trim', edge: 'cutting edge', point: 'the point on the part to remove:' },
  extend: { name: 'Extend', edge: 'boundary edge', point: 'the point near the end to extend:' },
  fillet: { name: 'Fillet', edge: 'second object', point: 'the point on the first line:' },
  chamfer: { name: 'Chamfer', edge: 'second line', point: 'the point on the first line:' },
})
// RECTANG is a closed four-point polyline to the engine: the store lowers it
// before the post, so the worker's op vocabulary is unchanged. W4g-7b-04c-3:
// DIMLINEAR/DIMALIGNED are seat ops the same way — dimLinear/dimAligned lower
// to createDimension, the worker's only dimension-create op.
export const WORKER_OP = Object.freeze({ createRectangle: 'createPolyline', dimLinear: 'createDimension', dimAligned: 'createDimension' })
// Groups create dictionary objects, not Draw entities or scalar selections.
export const MLEADER_OPS = Object.freeze({ createMleader: 'createMleader' })
const MLEADER_TABLE = new Map(Object.entries(MLEADER_OPS))
const isCreateOp = (op) => CREATE_OPS.includes(op) || MLEADER_TABLE.has(op) || op === BLOCK_OPS.block
const GROUP_OPS = Object.freeze({ group: 'createGroup', ungroup: 'ungroup' })
// Block creation replaces committed members and selects the new INSERT.
export const BLOCK_OPS = Object.freeze({ block: 'createBlock' })

// W4g-7b-04c-3: the fixed dimtype each seat op carries into createDimension's
// own payload builder. buildCreatePayload never reads a typed `dimtype` input
// for these two (neither prompt has that field; the internal 'createDimension'
// op keeps taking dimtype from its own inputs, unchanged, for the store rows).
const DIMTYPE_OF = Object.freeze({ dimLinear: 'LINEAR', dimAligned: 'ALIGNED' })
// mutation_plan.py _LAYER_RE: dimension style names use the same plan charset.
const PLAN_DIMSTYLE_NAME = /^[A-Za-z0-9][A-Za-z0-9 _.$-]{0,254}$/

// Client-side bound on a typed point list. The engine bounds harder
// (100,000); past this a "polyline" is a paste, not a drawing gesture.
export const MAX_CREATE_POINTS = 1000

/**
 * "x,y x,y ..." (pairs split on whitespace or ';') -> a flat finite
 * [x0, y0, x1, y1, ...], or null for anything malformed or oversized.
 */
export function parsePointList(raw) {
  const text = String(raw ?? '').trim()
  if (!text) return null
  const points = []
  for (const pair of text.split(/[;\s]+/)) {
    if (!pair) continue
    const parts = pair.split(',')
    if (parts.length !== 2) return null
    const x = readNumber(parts[0])
    const y = readNumber(parts[1])
    if (x === null || y === null) return null
    points.push(x, y)
    if (points.length > MAX_CREATE_POINTS * 2) return null
  }
  return points.length >= 4 ? points : null
}

/**
 * Create-input validation (W4d Draw group), refused here rather than at the
 * engine: `{ payload }` or `{ refusal }` with the operator-facing sentence.
 * The engine re-validates (finite, radius > 0, sweep, bounds) and refuses
 * with a typed reason; this layer exists so a typo costs a sentence, not a
 * round trip.
 */
export function buildCreatePayload(op, { x, y, x2, y2, r, a0, a1, pts, closed, layer, height, rot, text, ratio, bulges, name, sx, sy, dimtype, dx, dy, style, members, selectedId } = {}, blocks = [], dimstyles = [], context = {}, mlstyles) {
  const layerName = String(layer ?? '').trim()
  // W4g-7b-04c-3: the seat ops dimLinear / dimAligned lower to createDimension
  // with a fixed dimtype from DIMTYPE_OF (the typed dimtype input is ignored
  // for these two).
  const seatDimtype = DIMTYPE_OF[op]
  const effectiveOp = seatDimtype ? 'createDimension' : op
  if (op === 'createBlock') {
    const fail = (rule) => ({ refusal: `Create block refused: ${rule}.` })
    const blockName = String(name ?? '').trim()
    if (!admissibleBlockName(blockName) || /[<>/\\":;?*|,=`]/.test(blockName)) return fail('use a new printable block name without reserved punctuation')
    if (!context.entities?.blocksTruncated && !context.blocksTruncated
        && (Array.isArray(blocks) ? blocks : []).some((b) => String(b.name).trim().toLowerCase() === blockName.toLowerCase())) return fail('a block with this name already exists')
    const [bx, by] = [x, y].map(fmtDelta)
    if (bx === null || by === null) return fail('the base must be a finite XY point')
    const rest = Array.isArray(members) ? members.map(String) : String(members ?? '').split(/\s+/).filter(Boolean)
    const first = selectedId ?? context.selectedId
    const ids = [...new Set([first, ...rest].filter(Boolean).map(String))]
    if (!first || ids.length < 1 || ids.length > 60) return fail('select 1 to 60 committed entities')
    const entities = context.entities || []
    const committed = context.committedEntities || []
    for (const id of ids) {
      const entity = entities.find((e) => String(e.id ?? e.handle) === id)
      if (!entity || !['LINE', 'LWPOLYLINE', 'CIRCLE', 'ARC'].includes(entity.type)) return fail('only LINE, straight LWPOLYLINE, CIRCLE and ARC can become block children')
      if (entity.modelSpace === false || entity.blockChild || entity.ownerBlock) return fail('every member must be in model space')
      const normal = entity.normal ?? [0, 0, 1]
      if (!Array.isArray(normal) || normal.length !== 3 || normal.some((v, i) => v !== [0, 0, 1][i])) return fail('every member must have normal +Z')
      if ((entity.bulges || []).some((b) => b !== 0)) return fail('polyline segments must be straight')
      if ((entity.constantWidth ?? 0) !== 0 || (entity.startWidths || []).some((w) => w !== 0)
          || (entity.endWidths || []).some((w) => w !== 0)) return fail('polyline widths must be zero')
      if (entity.aci === 0 || String(entity.linetype).toLowerCase() === 'byblock' || entity.lineweight === -2) return fail('members must not use ByBlock properties')
      if ((entities.groups || []).some((g) => (g.memberIds || []).map(String).includes(id))) return fail('ungroup members before creating a block')
      if (entity.dimensionDefined || entities.some((e) => e.type === 'DIMENSION' && (e.definingHandles || []).map(String).includes(id))) return fail('a dimension defining entity cannot become a block child')
      const original = committed.find((e) => String(e.id ?? e.handle) === id)
      // Unsaved members become inline children. A hand import with null
      // committedEntities has no head, so every otherwise eligible member is admitted.
      if (!original) continue
      const properties = (e) => [Number.isFinite(e.aci) ? e.aci : 256,
        Array.isArray(e.trueColor) && e.trueColor.length === 3 && e.trueColor.every(Number.isFinite) ? e.trueColor : null,
        (typeof e.linetype === 'string' && e.linetype ? e.linetype : 'ByLayer').toLowerCase(),
        Number.isFinite(e.lineweight) ? e.lineweight : -1]
      if (JSON.stringify(properties(original)) !== JSON.stringify(properties(entity))) {
        return fail('block members keep their colour, linetype and lineweight; change them after the block exists')
      }
    }
    return { payload: { name: blockName, x: bx, y: by, members: ids, layer: '0' } }
  }
  if (MLEADER_TABLE.has(op)) {
    const [px, py, lx, ly] = [x, y, x2, y2].map(fmtDelta)
    const refusal = numericRefusal('Mleader', [['x', px], ['y', py], ['x2', lx], ['y2', ly]])
    if (refusal) return { refusal }
    if (Number(px.toFixed(3)) === Number(lx.toFixed(3)) && Number(py.toFixed(3)) === Number(ly.toFixed(3))) return { refusal: 'the two points coincide at the drawing precision (0.001)' }
    const value = String(text ?? '')
    if (value.includes('^')) return { refusal: 'Multileader text cannot contain a caret. Remove it and retry.' }
    if (!value) return { refusal: 'Mleader refused: enter the text to place.' }
    if ([...value].length > 256) return { refusal: 'Mleader refused: at most 256 characters.' }
    if ([...value].some((c) => c.charCodeAt(0) < 32 || c.charCodeAt(0) > 126 || '|\\%'.includes(c)) || value.trim() !== value) {
      return { refusal: 'mleader text must be printable ASCII without |, \\ or % and without edge whitespace' }
    }
    const requestedStyle = String(style ?? '').trim()
    const styleName = requestedStyle || 'Standard'
    if (!admissibleServerName(styleName)) return { refusal: 'Multileader refused: use a style name of at most 255 letters, numbers, spaces, _, ., $ or -. Start with a letter or number.' }
    if (!admissibleServerName(layerName || '0')) return { refusal: 'Multileader refused: use a layer name of at most 255 letters, numbers, spaces, _, ., $ or -. Start with a letter or number.' }
    const definition = Array.isArray(mlstyles) ? mlstyles.find((s) => String(s?.name ?? '').toLowerCase() === styleName.toLowerCase()) : null
    if (Array.isArray(mlstyles) && !definition) return { refusal: 'mleader_style_unknown' }
    if (definition && typeof definition.segments === 'number' && definition.segments !== 1) return { refusal: 'Mleader refused: the style must use one leader segment.' }
    return { payload: { x: px, y: py, x2: lx, y2: ly, text: value, style: definition?.name ?? styleName, layer: layerName } }
  }
  if (op === 'createLine') {
    const [x1, y1, xx2, yy2] = [x, y, x2, y2].map(fmtDelta)
    const refusal = numericRefusal('Line', [['x', x1], ['y', y1], ['x2', xx2], ['y2', yy2]])
    if (refusal) return { refusal }
    if (x1 === xx2 && y1 === yy2) return { refusal: 'Line refused: the two points must differ.' }
    return { payload: { x1, y1, x2: xx2, y2: yy2, layer: layerName } }
  }
  if (op === 'createCircle') {
    const [cx, cy, radius] = [x, y, r].map(fmtDelta)
    const refusal = numericRefusal('Circle', [['x', cx], ['y', cy], ['r', radius]])
    if (refusal) return { refusal }
    if (radius <= 0) return { refusal: 'Circle refused: r must be greater than 0.' }
    return { payload: { cx, cy, radius, layer: layerName } }
  }
  if (op === 'createArc') {
    const [cx, cy, radius, startDeg, endDeg] = [x, y, r, a0, a1].map(fmtDelta)
    const refusal = numericRefusal('Arc', [['x', cx], ['y', cy], ['r', radius], ['a0', startDeg], ['a1', endDeg]], 'x, y, r, start and end')
    if (refusal) return { refusal }
    if (radius <= 0) return { refusal: 'Arc refused: r must be greater than 0.' }
    if ((endDeg - startDeg) % 360 === 0) return { refusal: 'Arc refused: start and end must differ (degrees).' }
    return { payload: { cx, cy, radius, startDeg, endDeg, layer: layerName } }
  }
  // W4g-5d: TEXT. The same bounds the engine enforces, read here first so a
  // bad value refuses on the prompt with a sentence and never round-trips: a
  // DXF group value is one line, so a control character (a pasted newline,
  // a tab) is refused rather than split into a broken record.
  if (op === 'createText') {
    const [px, py] = [x, y].map(fmtDelta)
    if (px === null || py === null) return { refusal: 'Text refused: x and y must both be numbers.' }
    const h = fmtDelta(height)
    if (h === null) return { refusal: 'Text refused: the height must be a number.' }
    if (h <= 0) return { refusal: 'Text refused: the height must be greater than 0.' }
    const angle = fmtDelta(rot)
    if (angle === null) return { refusal: 'Text refused: the rotation must be a number (degrees).' }
    const value = String(text ?? '').replace(/[\r\n]+$/, '')
    if (!value.trim()) return { refusal: 'Text refused: enter the text to place.' }
    if ([...value].length > MAX_TEXT_CHARS) return { refusal: `Text refused: at most ${MAX_TEXT_CHARS} characters.` }
    // eslint-disable-next-line no-control-regex
    // C1 controls too (U+0080..U+009F, a NEL from a paste): the crate's
    // char::is_control covers the whole Cc category, and the prompt must
    // refuse everything the engine would, never the reverse (kimi on #1028).
    if (/[\u0000-\u001f\u007f-\u009f]/.test(value)) return { refusal: 'Text refused: one line only, with no control characters.' }
    return { payload: { x: px, y: py, height: h, rotationDeg: angle, text: value, layer: layerName } }
  }
  if (op === 'createPoint') {
    // W4g-4b POINT: one location.
    const [px, py] = [x, y].map(fmtDelta)
    if (px === null || py === null) return { refusal: 'Point refused: x and y must both be numbers.' }
    return { payload: { x: px, y: py, layer: layerName } }
  }
  if (op === 'createEllipse') {
    // W4g-4b ELLIPSE: the centre, the axis ENDPOINT (absolute, as picked) and
    // the minor-to-major ratio in (0, 1]; the engine takes the axis relative
    // to the centre, so the difference is sent, never the endpoint.
    const [cx, cy, ex, ey] = [x, y, x2, y2].map(fmtDelta)
    const refusal = numericRefusal('Ellipse', [['x', cx], ['y', cy], ['x2', ex], ['y2', ey]], 'the centre x, y and the axis endpoint x2, y2')
    if (refusal) return { refusal }
    if (cx === ex && cy === ey) return { refusal: 'Ellipse refused: the axis endpoint must differ from the centre.' }
    const k = fmtDelta(ratio)
    if (k === null) return { refusal: 'Ellipse refused: the ratio must be a number.' }
    if (k <= 0 || k > 1) return { refusal: 'Ellipse refused: the ratio (minor to major) must be greater than 0 and at most 1.' }
    return { payload: { cx, cy, ax: ex - cx, ay: ey - cy, ratio: k, layer: layerName } }
  }
  if (op === 'createInsert') {
    // W4g-7b-02c: INSERT of an existing block definition. The name, x and y
    // are always required; sx defaults to 1, sy to sx, and rot to 0 when
    // left empty (a DEFAULT, not a waiting step: promptInputs.js's
    // 'decimal-default' mode keeps the prompt from holding Run on them).
    const [px, py] = [x, y].map(fmtDelta)
    if (px === null || py === null) return { refusal: 'Insert refused: x and y must both be numbers.' }
    const trimmedName = String(name ?? '').trim()
    if (!trimmedName) return { refusal: 'Insert refused: enter a block name.' }
    const rawName = admissibleBlockName(name)
    if (!rawName) return { refusal: 'Insert refused: a block name must be printable ASCII with no | and no leading *.' }
    const sxText = String(sx ?? '').trim()
    const scaleX = sxText === '' ? 1 : fmtDelta(sxText)
    if (scaleX === null) return { refusal: 'Insert refused: the x scale factor must be a number.' }
    const syText = String(sy ?? '').trim()
    const scaleY = syText === '' ? scaleX : fmtDelta(syText)
    if (scaleY === null) return { refusal: 'Insert refused: the y scale factor must be a number.' }
    if (scaleX === 0 || scaleY === 0) return { refusal: 'Insert refused: a scale factor must not be 0' }
    const rotText = String(rot ?? '').trim()
    const rotationDeg = rotText === '' ? 0 : fmtDelta(rotText)
    if (rotationDeg === null) return { refusal: 'Insert refused: the rotation must be a number.' }
    const catalogue = Array.isArray(blocks) ? blocks : []
    // W4g-7b-02c-e: trimmed to trimmed. A catalogue name is compared as
    // admissibleBlockName would offer it, so a definition whose own DXF name
    // carries incidental whitespace still matches the typed (also trimmed) name.
    const definition = catalogue.find((b) => String(b?.name ?? '').trim().toLowerCase() === rawName.toLowerCase())
    if (!definition) return { refusal: `Insert refused: block ${rawName} is not defined in this drawing` }
    if (definition.complete !== true || definition.baseUnknown === true) {
      return { refusal: `Insert refused: block ${definition.name} is incomplete in this drawing` }
    }
    return { payload: { name: admissibleBlockName(definition.name), x: px, y: py, rotationDeg, sx: scaleX, sy: scaleY, sz: 1, layer: layerName } }
  }
  if (effectiveOp === 'createDimension') {
    // W4g-7b-04c: LINEAR / ALIGNED. def1/def2 are (x, y) / (x2, y2); the
    // dimension line point is (dx, dy); rot applies to LINEAR only (the
    // store normalizes it into [0, 360) before the crate ever sees it, the
    // same wrap the diff's added INSERT rotation already uses); style
    // defaults to 'Standard' and must be loaded (case-insensitively, the
    // catalogue's own spelling rides in the payload).
    const kind = seatDimtype ?? String(dimtype ?? '').trim().toUpperCase()
    if (kind !== 'LINEAR' && kind !== 'ALIGNED') return { refusal: 'Dimension refused: choose LINEAR or ALIGNED.' }
    const [px1, py1, px2, py2] = [x, y, x2, y2].map(fmtDelta)
    if ([px1, py1, px2, py2].some((v) => v === null)) return { refusal: 'Dimension refused: the two definition points must both be numbers.' }
    if (px1 === px2 && py1 === py2) return { refusal: 'Dimension refused: the two definition points coincide' }
    const [lx, ly] = [dx, dy].map(fmtDelta)
    if (lx === null || ly === null) return { refusal: 'Dimension refused: the dimension line point must be a number.' }
    // W4g-7b-04c-7: the dimAligned SEAT shows no rotation field, so any `rot` the provider still holds is stale from
    // an earlier prompt (the proof's DIMALIGNED step refused it as a rotation); the seat reads none. The explicit
    // createDimension + ALIGNED + rot call keeps its refusal. The provider's
    // promptKeys reset (W4g-7b-04c-8) now prevents this stale input at arming.
    const rotText = seatDimtype === 'ALIGNED' ? '' : String(rot ?? '').trim()
    const rawRot = rotText === '' ? 0 : fmtDelta(rotText)
    if (rawRot === null) return { refusal: 'Dimension refused: the rotation must be a number (degrees).' }
    if (kind === 'ALIGNED' && rawRot !== 0) return { refusal: 'Dimension refused: a rotation applies to a linear dimension only' }
    const rotationDeg = kind === 'LINEAR' ? ((rawRot % 360) + 360) % 360 : 0
    // W4g-7b-04c-3 F3a: a LINEAR whose rotation is perpendicular to
    // def1-def2 projects both definition points onto the same foot, a
    // zero-length dimension line the schematic would otherwise draw under a
    // "0" box (engineIntake.js's dimensionSchematic refuses it too).
    if (kind === 'LINEAR') {
      const rad = (rotationDeg * Math.PI) / 180
      const projection = (px2 - px1) * Math.cos(rad) + (py2 - py1) * Math.sin(rad)
      if (Math.abs(projection) < 1e-9) return { refusal: 'Dimension refused: the definition points project to nothing along that rotation' }
    }
    const styleText = String(style ?? '').trim() || 'Standard'
    const catalogue = Array.isArray(dimstyles) ? dimstyles : []
    const matchedStyle = catalogue.find((n) => String(n).toLowerCase() === styleText.toLowerCase())
    if (!matchedStyle) return { refusal: `Dimension refused: dimension style ${styleText} is not loaded in this drawing` }
    if (!PLAN_DIMSTYLE_NAME.test(matchedStyle)) return { refusal: `Dimension refused: dimension style ${matchedStyle} has unsupported characters. Choose another style.` }
    return { payload: { dimtype: kind, x1: px1, y1: py1, x2: px2, y2: py2, dx: lx, dy: ly, rotationDeg, style: matchedStyle, layer: layerName } }
  }
  if (op === 'createPolyline') {
    const points = parsePointList(pts)
    if (!points) return { refusal: `Polyline refused: enter at least two points as x,y pairs (at most ${MAX_CREATE_POINTS}).` }
    // W4g-6e: a plan step may hand a created polyline its bulges (one per
    // vertex, finite; the prompt's PLINE sends none). The wire shape of a
    // straight polyline is unchanged: the list rides only when a bulge is set.
    let bulgeList = null
    if (bulges != null) {
      if (!Array.isArray(bulges) || bulges.length !== points.length / 2) {
        return { refusal: 'Polyline refused: one bulge per vertex, each a finite number.' }
      }
      let anySet = false
      for (let i = 0; i < bulges.length; i += 1) {
        const b = bulges[i]
        if (typeof b !== 'number' || !Number.isFinite(b)) return { refusal: 'Polyline refused: one bulge per vertex, each a finite number.' }
        if (b !== 0) anySet = true
      }
      if (anySet) bulgeList = Array.from(bulges)
    }
    return { payload: { points, closed: closed === true || closed === 'true', layer: layerName, ...(bulgeList ? { bulges: bulgeList } : {}) } }
  }
  if (op === 'createRectangle') {
    // W4g-4 RECTANG: two opposite corners -> the closed polyline the engine
    // draws (corner, corner, corner, corner). A zero-width or zero-height
    // rectangle is a line, not a rectangle, and is refused.
    const [x1, y1, xx2, yy2] = [x, y, x2, y2].map(fmtDelta)
    const refusal = numericRefusal('Rectangle', [['x', x1], ['y', y1], ['x2', xx2], ['y2', yy2]])
    if (refusal) return { refusal }
    if (x1 === xx2 || y1 === yy2) return { refusal: 'Rectangle refused: the corners must differ in both x and y.' }
    return { payload: { points: [x1, y1, xx2, y1, xx2, yy2, x1, yy2], closed: true, layer: layerName } }
  }
  return { refusal: `Draw refused: unknown operation ${op}.` }
}

/**
 * W4g-4b MATCHPROP: ONE setLayer step on the destination with the source's
 * layer, from the session's own entity list; `{ steps }` or `{ refusal }`.
 * A destination already on that layer is a refusal (nothing would change),
 * a read-only one too. Pure so a row can drive it without a worker.
 */
export function planMatchprop(session, inputs = {}) {
  const { entities, selectedId } = session
  const checked = buildEditPayload('matchprop', selectedId, inputs, undefined, entities)
  if (checked.refusal) return { refusal: checked.refusal }
  const source = (entities || []).find((candidate) => candidate.id === selectedId)
  if (!source) return { refusal: 'Match refused: the selected entity is no longer in the document.' }
  const target = (entities || []).find((candidate) => candidate.id === checked.payload.edge)
  if (!target) return { refusal: 'Match refused: the destination object is no longer in the document.' }
  // W4g-7b-03c-f: an INSERT reference's own properties are as matchable as
  // any other entity's (kimi, #1121 point 6); only a non-INSERT read-only
  // kind refuses here.
  if (target.editable === false && target.type !== 'INSERT') return { refusal: 'Match refused: the destination object is read-only here.' }
  const layer = String(source.layer ?? '').trim()
  if (!layer) return { refusal: 'Match refused: the selection has no layer to copy.' }
  // W4g-7b-03c: MATCHPROP copies the layer AND the three properties, as ONE
  // batch of only the steps whose value actually differs (a batch of one
  // step when just the layer differs, matching the pre-03c behaviour).
  const sourceAci = Number.isFinite(source.aci) ? source.aci : 256
  const sourceLinetype = String(source.linetype ?? 'ByLayer')
  const sourceLineweight = Number.isFinite(source.lineweight) ? source.lineweight : -1
  const targetAci = Number.isFinite(target.aci) ? target.aci : 256
  const targetLinetype = String(target.linetype ?? 'ByLayer')
  const targetLineweight = Number.isFinite(target.lineweight) ? target.lineweight : -1
  const layerDiffers = String(target.layer ?? '') !== layer
  const keepsLayer = target.type === 'INSERT' || target.type === 'DIMENSION'
  // W4g-7b-03c-g F6: the contract carries ACI only, so a source's own true
  // colour copies as its nearest index (sourceAci above, unchanged). A
  // destination that STILL carries a true colour needs its own setColor step
  // even at an unchanged nearest index: the step is what clears its 420, and
  // an ACI-only compare would otherwise call a true-coloured destination
  // "already matching" and leave the 420 in place.
  const targetHasTrueColor = Array.isArray(target.trueColor) && target.trueColor.length === 3
  const colorDiffers = targetAci !== sourceAci || targetHasTrueColor
  const linetypeDiffers = targetLinetype.toLowerCase() !== sourceLinetype.toLowerCase()
  const lineweightDiffers = targetLineweight !== sourceLineweight
  if (!layerDiffers && !colorDiffers && !linetypeDiffers && !lineweightDiffers) {
    return { refusal: 'Match refused: nothing to match.' }
  }
  const steps = []
  if (layerDiffers && keepsLayer && !colorDiffers && !linetypeDiffers && !lineweightDiffers) {
    return { refusal: 'Match refused: the block keeps its layer. Choose another property to copy.' }
  }
  if (layerDiffers && !keepsLayer) steps.push({ op: 'setLayer', entityId: target.id, layer })
  if (colorDiffers) steps.push({ op: 'setColor', entityId: target.id, aci: sourceAci })
  if (linetypeDiffers) steps.push({ op: 'setLinetype', entityId: target.id, linetype: sourceLinetype, exact: true })
  if (lineweightDiffers) steps.push({ op: 'setLineweight', entityId: target.id, lineweight: sourceLineweight })
  return { steps, ...(layerDiffers && keepsLayer ? { skipped: ['layer'] } : {}) }
}

/**
 * W4g-6: the batch an intersection verb lowers to, from the session's own
 * entity list and the prompt's operands: `{ steps }` in intersect.js's terms
 * or `{ refusal }`. Pure so a row can drive it without a worker.
 */
export function planIntersectVerb(op, session, inputs = {}) {
  const verb = INTERSECT_VERBS[op]
  if (!verb) return { refusal: `Edit refused: unknown operation ${op}.` }
  const { entities, selectedId } = session
  const checked = buildEditPayload(op, selectedId, inputs, undefined, entities)
  if (checked.refusal) return { refusal: checked.refusal }
  const target = (entities || []).find((candidate) => candidate.id === selectedId)
  if (!target) return { refusal: `${verb.name} refused: the selected entity is no longer in the document.` }
  const edge = (entities || []).find((candidate) => candidate.id === checked.payload.edge)
  if (!edge) return { refusal: `${verb.name} refused: the ${verb.edge} is no longer in the document.` }
  // The typed path reaches exactly the candidates a canvas pick can name: a
  // read-only entity is never one (FILLET and CHAMFER rewrite the edge).
  if (edge.editable === false) return { refusal: `${verb.name} refused: the ${verb.edge} is read-only here.` }
  const { x, y } = checked.payload
  if (op === 'trim') {
    const tol = readNumber(inputs.etol)
    return Number.isFinite(tol) && tol > 0 && tol <= MAX_COORD
      ? trimEntity(target, edge, x, y, tol)
      : trimEntity(target, edge, x, y)
  }
  if (op === 'extend') return extendEntity(target, edge, x, y)
  if (op === 'fillet') return filletLines(target, edge, fmtDelta(inputs.r), x, y, fmtDelta(inputs.ex), fmtDelta(inputs.ey))
  return chamferLines(target, edge, fmtDelta(inputs.d1), fmtDelta(inputs.d2), x, y, fmtDelta(inputs.ex), fmtDelta(inputs.ey))
}

/**
 * W4g-6: intersect.js's steps lowered to the worker's payloads, every one
 * validated by the SAME builders a single op goes through (a create through
 * buildCreatePayload; a geometry replacement bounded here). `{ steps }` of
 * `{ op, payload }`, or `{ refusal }` naming the first bad step.
 */
export function lowerSteps(steps, linetypes = [], entities = null) {
  if (!Array.isArray(steps) || steps.length === 0) return { refusal: 'Edit refused: the plan has no steps.' }
  if (steps.length > MAX_BATCH_STEPS) return { refusal: `Edit refused: the plan has more than ${MAX_BATCH_STEPS} steps.` }
  const lowered = []
  for (const step of steps) {
    const op = String(step?.op ?? '')
    if (isCreateOp(op)) {
      const { payload, refusal } = buildCreatePayload(op, step.inputs || {}, entities?.blocks, entities?.dimstyles, undefined, entities?.mlstyles)
      if (refusal) return { refusal }
      lowered.push({ op, payload })
      continue
    }
    const entityId = String(step?.entityId ?? '')
    if (!entityId) return { refusal: `Edit refused: step ${op} names no entity.` }
    // The posting path supplies the live projection: every edit step goes
    // through the single-op gate before any part of the batch can post.
    let validatedPayload
    if (entities !== null) {
      const stepInputs = { ...step, ...step.inputs }
      if (op === 'setLineweight' && [-1, -2, -3].includes(stepInputs.lineweight)) {
        stepInputs.lineweight = { '-1': 'ByLayer', '-2': 'ByBlock', '-3': 'Default' }[stepInputs.lineweight]
      }
      const checked = buildEditPayload(op, entityId, stepInputs, linetypes, entities)
      if (checked.refusal) return { refusal: checked.refusal }
      validatedPayload = checked.payload
    }
    if (op === 'delete') {
      lowered.push({ op, payload: { entityId } })
    } else if (op === 'setLayer') {
      // W4g-4b: MATCHPROP's one step, the same shape the single op posts.
      const layer = String(step.layer ?? '').trim()
      if (!layer) return { refusal: 'Edit refused: a layer step names no layer.' }
      lowered.push({ op, payload: { entityId, layer } })
    } else if (op === 'setColor') {
      // W4g-7b-03c: MATCHPROP's colour step; aci is already a validated
      // 0..256 integer computed from the source entity, never re-parsed.
      const aci = Number(step.aci)
      if (!Number.isInteger(aci) || aci < 0 || aci > 256) return { refusal: 'Edit refused: a colour step has an invalid ACI.' }
      lowered.push({ op, payload: { entityId, aci } })
    } else if (op === 'setLinetype') {
      const raw = String(step.linetype ?? '')
      const linetype = step.exact === true ? raw : raw.trim()
      if (!linetype) return { refusal: 'Edit refused: a linetype step names no linetype.' }
      lowered.push({ op, payload: validatedPayload || { entityId, linetype } })
    } else if (op === 'setLineweight') {
      const lineweight = Number(step.lineweight)
      if (!Number.isInteger(lineweight)) return { refusal: 'Edit refused: a lineweight step has an invalid value.' }
      lowered.push({ op, payload: { entityId, lineweight } })
    } else if (op === 'setVertices') {
      // A trim keeps at most the entity's own points plus its two cut points,
      // so the bound is the kernel's, plus two, not the create bound.
      const pts = Array.isArray(step.points) ? step.points : null
      if (!pts || pts.length < 2 || pts.length > MAX_INTERSECT_POINTS + 2) return { refusal: `Edit refused: a geometry step needs 2 to ${MAX_INTERSECT_POINTS + 2} points.` }
      const flat = []
      for (const pt of pts) {
        if (!Array.isArray(pt) || !Number.isFinite(pt[0]) || !Number.isFinite(pt[1])) return { refusal: 'Edit refused: a geometry step has a point that is not a number.' }
        flat.push(pt[0], pt[1])
      }
      // W4g-6d: a polyline step may carry one bulge per point (a corner
      // fillet's arc, and every bulge the polyline already had); absent or
      // empty means every segment straight. Anything else is refused here,
      // before the engine sees it.
      const bulges = step.bulges == null ? [] : step.bulges
      if (!Array.isArray(bulges) || (bulges.length !== 0 && bulges.length !== pts.length) || bulges.some((b) => !Number.isFinite(b))) {
        return { refusal: 'Edit refused: a geometry step needs one bulge per point, or none.' }
      }
      // Straight plans keep the wire shape they had: `bulges` rides only when one is set.
      lowered.push({ op, payload: { entityId, points: flat, closed: step.closed === true, ...(bulges.some((b) => b !== 0) ? { bulges } : {}) } })
    } else if (op === 'setArc') {
      const [cx, cy, radius, startDeg, endDeg] = [step.x, step.y, step.r, step.a0, step.a1].map(fmtDelta)
      if ([cx, cy, radius, startDeg, endDeg].some((v) => v === null)) return { refusal: 'Edit refused: an arc step has a value that is not a number.' }
      if (radius <= 0) return { refusal: 'Edit refused: an arc step needs a radius greater than 0.' }
      if ((endDeg - startDeg) % 360 === 0) return { refusal: 'Edit refused: an arc step needs a start and end that differ.' }
      lowered.push({ op, payload: { entityId, cx, cy, radius, startDeg, endDeg } })
    } else return { refusal: `Edit refused: unknown step ${op}.` }
  }
  return { steps: lowered }
}

/**
 * Edit-input validation, refused here rather than at the engine. Returns
 * either `{ payload }` or `{ refusal }` with the exact operator-facing
 * sentence — never both, never a throw.
 */
// W4g-7b-03c: the crate's lineweight enumeration (1/100 mm), shared by the
// payload builder's validation and the panel's <select>.
export const LINEWEIGHT_VALUES = Object.freeze([
  0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40, 50,
  53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211,
])

// W4g-7b-03c: the seven standard ACI names the reference shows in its colour
// combo, shared by the typed COLOR word's parser and the panel's <select>.
export const ACI_NAMES = Object.freeze({
  1: 'red', 2: 'yellow', 3: 'green', 4: 'cyan', 5: 'blue', 6: 'magenta', 7: 'white',
})
const ACI_NAME_TO_INDEX = Object.freeze(
  Object.fromEntries(Object.entries(ACI_NAMES).map(([index, name]) => [name, Number(index)])),
)

// One reading for every ACI value the store or a panel needs to show a
// drafter: ByLayer / ByBlock, a standard name with its index, or a bare
// index for anything else. The dock's Color row and the panel's <select>
// share this so "red (1)" never drifts between the two.
export function formatAci(aci) {
  if (aci === 256) return 'ByLayer'
  if (aci === 0) return 'ByBlock'
  const name = ACI_NAMES[aci]
  return name ? `${name} (${aci})` : `index ${aci}`
}

// W4g-7b-03c-h D2: the honest reading for a TRUE-COLOURED entity, which the
// projection carries as trueColor [r, g, b] alongside aci, the nearest
// standard index (approximate_index) — reading aci alone reported an RGB
// entity as its nearest name outright, with no sign the colour was ever
// approximate. A non-finite aci (an entity the engine could not classify)
// reads as 256, the same ByLayer floor formatAci itself falls back to.
export function formatColor(entity) {
  const aci = Number.isFinite(entity?.aci) ? entity.aci : 256
  const trueColor = entity?.trueColor
  if (!Array.isArray(trueColor) || trueColor.length !== 3) return formatAci(aci)
  const [r, g, b] = trueColor
  return `rgb(${r},${g},${b}) (nearest ${formatAci(aci)})`
}

function parseAci(raw) {
  const text = String(raw ?? '').trim()
  if (/^bylayer$/i.test(text)) return 256
  if (/^byblock$/i.test(text)) return 0
  const named = ACI_NAME_TO_INDEX[text.toLowerCase()]
  if (named) return named
  if (!/^\d{1,3}$/.test(text)) return null
  const n = Number(text)
  return n >= 0 && n <= 256 ? n : null
}

function parseLineweight(raw) {
  const text = String(raw ?? '').trim()
  if (/^bylayer$/i.test(text)) return -1
  if (/^byblock$/i.test(text)) return -2
  if (/^default$/i.test(text)) return -3
  // W4g-7b-03c: the panel's <select> shows the enum in millimetres (the
  // reference's own display unit, "0.25 mm"); accepted here too so the
  // typed COLOR-style prompt and a picked option validate identically.
  const mm = text.match(/^(\d{1,4}(?:\.\d+)?)\s*mm$/i)
  if (mm) {
    const n = Math.round(Number(mm[1]) * 100)
    return LINEWEIGHT_VALUES.includes(n) ? n : null
  }
  if (!/^-?\d{1,4}$/.test(text)) return null
  const n = Number(text)
  return LINEWEIGHT_VALUES.includes(n) ? n : null
}

// The enum's millimetre reading, shared by the panel's <select> and the
// dock's Lineweight row (e.g. "0.25 mm"); ByLayer/ByBlock/Default read as
// words, matching parseLineweight's own vocabulary.
export function formatLineweight(weight) {
  if (weight === -1) return 'ByLayer'
  if (weight === -2) return 'ByBlock'
  if (weight === -3) return 'Default'
  return LINEWEIGHT_VALUES.includes(weight) ? `${(weight / 100).toFixed(2)} mm` : String(weight)
}

// W4g-7b-05c-2: a property op copies EntityCommon fields, never geometry, so
// an INSERT or a DIMENSION reference is as matchable/colourable as any other
// entity (03c-f, 04c); every OTHER op is a geometry verb and refuses by kind
// before the worker sees it. Shared by buildEditPayload's own by-kind gate
// and applyEdit's backstop, so the two lists cannot drift apart.
export const EDIT_KIND_EXEMPT_OPS = Object.freeze(new Set(['setColor', 'setLinetype', 'setLineweight', 'matchprop']))

export function buildEditPayload(op, entityId, { dx, dy, vertexIndex, layer, x1, y1, x2, y2, keep, cx, cy, deg, factor, rows, cols, rowGap, colGap, count, totalDeg, edge, ex, ey, x, y, r, d1, d2, aci, linetype, exact, lineweight, members, groupName } = {}, linetypeCatalogue = [], entities = null) {
  if (op === 'group' || op === 'ungroup') {
    const typedName = String(groupName ?? '').trim()
    if (!typedName || typedName.length > 255 || /[^\x20-\x7e]|[<>/\\":;?*|,=`]/.test(typedName)) return { refusal: 'Use a group name of 1 to 255 letters, numbers or spaces.' }
    const name = typedName.toUpperCase()
    const existing = (entities?.groups || []).find((g) => g.name.toLowerCase() === name.toLowerCase())
    if (op === 'ungroup') return existing ? { payload: { name: existing.name.toUpperCase() } } : { refusal: 'Enter an existing group name.' }
    if (existing) return { refusal: 'That group name is already used. Choose another name.' }
    const ids = [...new Set((Array.isArray(members) ? members : [entityId, ...String(members || '').split(/\s+/)]).filter(Boolean).map(String))]
    if (ids.length < 2) return { refusal: 'Select at least two distinct objects.' }
    if (ids.some((id) => {
      const e = entities?.find((candidate) => String(candidate.id) === id)
      return !e || e.modelSpace === false || e.blockChild || e.ownerBlock || (!e.editable && !['INSERT', 'DIMENSION'].includes(e.type))
    })) return { refusal: 'Select objects that can be edited in the drawing.' }
    return { payload: { name, members: ids } }
  }
  const payload = { entityId }
  // W4g-7b-05c-2: the by-kind refusal, before any operand check below, on
  // every surface that calls this builder (the ribbon's live validation, the
  // script runner, the store's own run, planMatchprop, the batch planner):
  // an INSERT or a DIMENSION selection refuses every geometry verb, ERASE
  // and the three property ops (plus MATCHPROP's own source ladder) excepted.
  if (Array.isArray(entities) && op !== 'delete' && entities.find((candidate) => candidate.id === entityId)?.type === 'MLEADER') {
    return { refusal: 'A multileader can be placed here but not edited.' }
  }
  if (Array.isArray(entities) && op !== 'delete' && !EDIT_KIND_EXEMPT_OPS.has(op)) {
    const target = entities.find((candidate) => candidate.id === entityId)
    if (target?.type === 'INSERT') return { refusal: 'A block can be placed here but not edited.' }
    if (target?.type === 'DIMENSION') return { refusal: 'A dimension can be placed here but not edited.' }
  }
  // W4g-6: the intersection verbs validate their OPERANDS here, so the
  // prompt holds Run with the sentence as the drafter types; whether the
  // geometry works out (a crossing, a corner) is intersect.js's answer at
  // run time, as OFFSET's is. The payload is never posted as-is: the run
  // path plans a batch from the two entities.
  if (op === 'matchprop') {
    // W4g-4b MATCHPROP: the selection is the source, the pick names the
    // destination; the layer is copied (the reference copies colour,
    // linetype and lineweight too, which wait on the contract).
    const edgeId = String(edge ?? '').trim()
    if (!edgeId) return { refusal: 'Match refused: select the destination object by clicking it on the drawing.' }
    if (edgeId === String(entityId ?? '')) return { refusal: 'Match refused: the destination must be a different entity from the selection.' }
    return { payload: { ...payload, edge: edgeId } }
  }
  if (INTERSECT_VERBS[op]) {
    const verb = INTERSECT_VERBS[op]
    const edgeId = String(edge ?? '').trim()
    if (!edgeId) return { refusal: `${verb.name} refused: select the ${verb.edge} by clicking it on the drawing.` }
    // W4g-6d: FILLET / CHAMFER may name the selection itself as the second
    // object when it is a polyline (its own corner); the kernel decides by
    // kind. TRIM / EXTEND never cut an entity against itself.
    if (edgeId === String(entityId ?? '') && op !== 'fillet' && op !== 'chamfer') return { refusal: `${verb.name} refused: the ${verb.edge} must be a different entity from the selection.` }
    const px = fmtDelta(x)
    const py = fmtDelta(y)
    if (px === null || py === null) return { refusal: `${verb.name} refused: ${verb.point} x and y must both be numbers.` }
    if (op === 'fillet') {
      const radius = fmtDelta(r)
      if (radius === null) return { refusal: 'Fillet refused: the radius must be a number.' }
      if (radius < 0) return { refusal: 'Fillet refused: the radius must be 0 or more.' }
    }
    if (op === 'chamfer') {
      const first = fmtDelta(d1)
      const second = fmtDelta(d2)
      if (first === null || second === null) return { refusal: 'Chamfer refused: both distances must be numbers.' }
      if (first < 0 || second < 0) return { refusal: 'Chamfer refused: both distances must be 0 or more.' }
    }
    if (op === 'fillet' || op === 'chamfer') {
      const qx = fmtDelta(ex)
      const qy = fmtDelta(ey)
      if (qx === null || qy === null) return { refusal: `${verb.name} refused: the point on the ${verb.edge} (edge x, edge y) must both be numbers.` }
    }
    return { payload: { ...payload, edge: edgeId, x: px, y: py } }
  }
  if (op === 'move' || op === 'copy') {
    const deltaX = fmtDelta(dx)
    const deltaY = fmtDelta(dy)
    if (deltaX === null || deltaY === null) return { refusal: `${op === 'copy' ? 'Copy' : 'Move'} refused: dx and dy must both be numbers.` }
    payload.dx = deltaX
    payload.dy = deltaY
  }
  // W4g-4: the reference's Modify verbs the crate carries. Each refuses
  // here with the operator-facing sentence; the engine validates again.
  if (op === 'mirror') {
    const [ax, ay, bx, by] = [x1, y1, x2, y2].map(fmtDelta)
    const refusal = numericRefusal('Mirror', [['x1', ax], ['y1', ay], ['x2', bx], ['y2', by]])
    if (refusal) return { refusal }
    if (ax === bx && ay === by) return { refusal: 'Mirror refused: the two points of the mirror line must differ.' }
    payload.x1 = ax
    payload.y1 = ay
    payload.x2 = bx
    payload.y2 = by
    payload.keep = keep === true || keep === 'true'
  }
  if (op === 'rotate' || op === 'scale') {
    const [bx, by] = [cx, cy].map(fmtDelta)
    if (bx === null || by === null) return { refusal: `${op === 'rotate' ? 'Rotate' : 'Scale'} refused: the base point x and y must both be numbers.` }
    payload.cx = bx
    payload.cy = by
    if (op === 'rotate') {
      const angle = fmtDelta(deg)
      if (angle === null) return { refusal: 'Rotate refused: the angle must be a number (degrees).' }
      payload.deg = angle
    } else {
      const f = fmtDelta(factor)
      if (f === null) return { refusal: 'Scale refused: the factor must be a number.' }
      if (f <= 0) return { refusal: 'Scale refused: the factor must be greater than 0.' }
      payload.factor = f
    }
  }
  // W4g-5b: ARRAY is ONE engine op, never N copies, because every applied
  // edit re-parses the whole document. The counts are read the strict way
  // (whole numbers only) and bounded here as well as in the engine, so a
  // typo refuses on the prompt instead of asking the engine for a million
  // entities.
  if (op === 'arrayRect' || op === 'arrayPolar') {
    const whole = (value) => (/^\s*\d{1,7}\s*$/.test(String(value ?? '')) ? Number.parseInt(value, 10) : NaN)
    if (op === 'arrayRect') {
      const r = whole(rows)
      const c = whole(cols)
      if (!Number.isInteger(r) || !Number.isInteger(c)) return { refusal: 'Array refused: rows and columns must be whole numbers.' }
      if (r < 1 || c < 1) return { refusal: 'Array refused: rows and columns must be at least 1.' }
      if (r * c - 1 < 1) return { refusal: 'Array refused: 1 row by 1 column is the source alone, so there is nothing to copy.' }
      if (r * c - 1 > MAX_ARRAY_COPIES) return { refusal: `Array refused: that is more than ${MAX_ARRAY_COPIES} copies.` }
      const rg = fmtDelta(rowGap)
      const cg = fmtDelta(colGap)
      if (rg === null || cg === null) return { refusal: 'Array refused: the row and column spacing must both be numbers.' }
      if (rg === 0 && cg === 0) return { refusal: 'Array refused: with no spacing every copy lands on the source.' }
      payload.rows = r
      payload.cols = c
      payload.rowGap = rg
      payload.colGap = cg
    } else {
      const n = whole(count)
      if (!Number.isInteger(n)) return { refusal: 'Polar array refused: the count must be a whole number.' }
      if (n < 2) return { refusal: 'Polar array refused: the count includes the source, so it must be at least 2.' }
      if (n - 1 > MAX_ARRAY_COPIES) return { refusal: `Polar array refused: that is more than ${MAX_ARRAY_COPIES} copies.` }
      const bx = fmtDelta(cx)
      const by = fmtDelta(cy)
      if (bx === null || by === null) return { refusal: 'Polar array refused: the centre x and y must both be numbers.' }
      const sweep = fmtDelta(totalDeg)
      if (sweep === null) return { refusal: 'Polar array refused: the angle to fill must be a number (degrees).' }
      if (sweep === 0) return { refusal: 'Polar array refused: an angle of 0 puts every copy on the source.' }
      // Past one turn the sweep wraps and copies land back on the source
      // (3 items over 720 degrees puts both on the original). The engine
      // refuses it too; this is the sentence a drafter reads.
      if (Math.abs(sweep) > 360) return { refusal: 'Polar array refused: the angle to fill cannot be more than one full turn.' }
      payload.count = n
      payload.cx = bx
      payload.cy = by
      payload.totalDeg = sweep
    }
  }
  if (op === 'moveVertex' || op === 'addVertex' || op === 'deleteVertex') {
    // W4f-9: digits only; parseInt read "3abc" as 3.
    const vi = /^\s*\d{1,9}\s*$/.test(String(vertexIndex ?? '')) ? Number.parseInt(vertexIndex, 10) : NaN
    if (!Number.isInteger(vi) || vi < 0) {
      return { refusal: `${changeName(op)} refused: vertex must be a non-negative integer.` }
    }
    payload.vertexIndex = vi
    if (op === 'moveVertex') {
      const deltaX = fmtDelta(dx)
      const deltaY = fmtDelta(dy)
      if (deltaX === null || deltaY === null) return { refusal: 'Move vertex refused: dx and dy must both be numbers.' }
      payload.dx = deltaX
      payload.dy = deltaY
    }
    if (op === 'addVertex') {
      const x = fmtDelta(dx)
      const y = fmtDelta(dy)
      if (x === null || y === null) return { refusal: 'Add vertex refused: x and y must both be numbers.' }
      payload.x = x
      payload.y = y
    }
  }
  if (op === 'setLayer') {
    const trimmed = String(layer ?? '').trim()
    if (!trimmed) return { refusal: 'Set layer refused: enter a layer name.' }
    payload.layer = trimmed
  }
  // W4g-7b-03c: colour, linetype and lineweight. Each is a single value on
  // the selection; the sentence always leads with "Property refused:" per
  // the reference's ladder for these three.
  if (op === 'setColor') {
    const value = parseAci(aci)
    if (value === null) return { refusal: 'Property refused: a colour index is 1 to 255, ByLayer or ByBlock' }
    payload.aci = value
  }
  if (op === 'setLinetype') {
    const raw = String(linetype ?? '')
    // Reject controls before typed whitespace is trimmed, including C1.
    // eslint-disable-next-line no-control-regex
    if (/[\u0000-\u001f\u007f-\u009f]/.test(raw)) return { refusal: 'Property refused: a linetype name cannot contain control characters.' }
    const value = exact === true ? raw : raw.trim()
    if (!value) return { refusal: 'Property refused: enter a linetype name.' }
    const catalogue = Array.isArray(linetypeCatalogue) ? linetypeCatalogue : []
    const match = catalogue.find((name) => exact === true ? name === value : String(name).toLowerCase() === value.toLowerCase())
    if (!match && entities?.linetypesTruncated !== true) return { refusal: `Property refused: linetype ${value} is not loaded in this drawing` }
    payload.linetype = exact === true ? value : match || value
  }
  if (op === 'setLineweight') {
    const value = parseLineweight(lineweight)
    if (value === null) return { refusal: 'Property refused: lineweight must be a standard value in millimetres, ByLayer, ByBlock or Default' }
    payload.lineweight = value
  }
  return { payload }
}

/**
 * The store. ONE per engine session; CadEditSurface is its only consumer
 * today.
 *
 * @param createWorker REQUIRED factory for the engine worker. This module
 *        never names the worker path (license fence) — the caller supplies
 *        the one legal spawn.
 * @param saveTarget   `{ headVersion, save(bytes, parent, digest) }` when the
 *        host can persist a new version; null means download-only.
 * @param drawingId    the current drawing identity (DrawingIdentityProvider).
 *        A CHANGE resets the session: no engine state from one document may
 *        survive into another.
 */
export function buildSelectionEditPayload(op, ids, inputs, entities) {
  if (!Array.isArray(ids) || ids.some((id) => typeof id !== 'string' || !id.trim())) {
    return { refusal: 'Edit refused: every selected object must have a valid entity id.' }
  }
  const distinct = [...new Set(ids)]
  if (distinct.length > MAX_SELECTION_EDIT_ENTITIES) return { refusal: 'Edit refused: select at most 256 objects.' }
  if (!SELECTION_EDIT_OPS.includes(op)) return { refusal: multiSelectionRefusal(op, distinct.length) }
  const members = distinct.map((id) => (entities || []).find((entity) => entity.id === id))
  if (members.some((entity) => !entity)) return { refusal: 'Edit refused: a selected object is no longer in the document.' }
  for (const entity of members) {
    if (op !== 'delete') {
      if (entity.type === 'INSERT') return { refusal: 'A block can be placed here but not edited.' }
      if (entity.type === 'DIMENSION') return { refusal: 'A dimension can be placed here but not edited.' }
      if (entity.type === 'MLEADER') return { refusal: 'A multileader can be placed here but not edited.' }
    }
    if (entity.editable === false && !(op === 'delete' && ['INSERT', 'DIMENSION', 'MLEADER'].includes(entity.type))) {
      return { refusal: 'This kind of object can only be viewed here. Select another object.' }
    }
  }
  const steps = []
  for (const entityId of distinct) {
    const built = buildEditPayload(op, entityId, inputs, entities?.linetypes, entities)
    if (built.refusal) return built
    steps.push({ op, payload: built.payload })
  }
  return { payload: { verb: op, steps } }
}

export default function useEngineSession({
  createWorker,
  saveTarget = null,
  onSaved = null,
  drawingId = null,
} = {}) {
  if (typeof createWorker !== 'function') {
    throw new TypeError('useEngineSession requires a createWorker factory (the license fence keeps the worker path at the call site)')
  }

  const [session, setSession] = useState(INITIAL_SESSION)
  // Latest-value mirror, so an event handler can READ the session without a
  // side effect inside a state updater (which StrictMode would run twice).
  const sessionRef = useRef(session)
  sessionRef.current = session
  const boundaryRef = useRef(null)
  // Bumped by every reset, drawing switch and unmount. Async legs captured
  // before an await compare against it and abandon if it moved.
  const generationRef = useRef(0)
  const createWorkerRef = useRef(createWorker)
  createWorkerRef.current = createWorker
  const saveTargetRef = useRef(saveTarget)
  saveTargetRef.current = saveTarget
  // W4g-3b: whether the load in flight is the head (see openBytes).
  const committedLoadRef = useRef(false)
  const pendingLoadRef = useRef(null)
  const pendingEditRef = useRef(null)
  const replacementOpenRef = useRef(null)
  const fileReadSessionRef = useRef(null)
  const committedVersionRef = useRef(null)
  const onSavedRef = useRef(onSaved)
  onSavedRef.current = onSaved
  // In-flight latch for the version write. See save().
  const savingRef = useRef(false)
  // W4g-6: the verb behind an in-flight batch, so its reply and its undo
  // step read under the verb's name rather than `batch`.
  const batchVerbRef = useRef(null)
  const batchNoteRef = useRef('')
  const selectionEditRef = useRef(null)
  // W4f slice F: the undo machinery. `current` is the bytes the engine holds
  // right now (the opened file, then each applied edit's written bytes);
  // `undo`/`redo` hold {bytes, op}; `reload` names an undo/redo re-load in
  // flight so the documentLoaded that answers it is read as a step back or
  // forward, not as a fresh open.
  const historyRef = useRef({ original: null, current: null, undo: [], redo: [], reload: null })
  // Public byte arrays stay compatible with existing callers. Keep an owned
  // snapshot so a caller cannot alter the bytes used by a later Undo/Redo.
  const snapshotCopiesRef = useRef(new WeakMap())
  const rememberSnapshot = (bytes) => {
    if (bytes && !snapshotCopiesRef.current.has(bytes)) {
      snapshotCopiesRef.current.set(bytes, Uint8Array.from(bytes))
    }
  }
  const restoredSnapshot = (bytes) => {
    const owned = snapshotCopiesRef.current.get(bytes)
    if (!owned) return bytes
    if (bytes.byteLength === owned.byteLength && owned.every((value, i) => bytes[i] === value)) return bytes
    return Uint8Array.from(owned)
  }
  const clearHistory = () => {
    pendingEditRef.current = null
    snapshotCopiesRef.current = new WeakMap()
    selectionEditRef.current = null
    batchVerbRef.current = null
    batchNoteRef.current = ''
    historyRef.current = { original: null, current: null, undo: [], redo: [], reload: null }
  }

  const patch = useCallback((next) => {
    setSession((current) => Object.freeze({ ...current, ...next,
      ...(next.status && next.errorKind ? { status: cadMessage(next.status) } : {}),
    }))
  }, [])

  const teardown = useCallback(() => {
    generationRef.current += 1
    savingRef.current = false
    boundaryRef.current?.terminate()
    boundaryRef.current = null
    pendingLoadRef.current = null
    replacementOpenRef.current = null
    fileReadSessionRef.current = null
    clearHistory()
  }, [])

  // Worker death. Not an engine message — the boundary never sees this — so
  // it is handled here, where worker lifetime lives. The boundary is dropped
  // so the NEXT open spawns a fresh worker: that is the recovery.
  const onWorkerDied = useCallback(() => {
    teardown()
    setSession((current) => Object.freeze({
      ...INITIAL_SESSION,
      documentId: current.documentId,
      status: CRASH_STATUS,
      errorKind: SESSION_ERROR.CRASHED,
    }))
  }, [teardown])
  const onWorkerDiedRef = useRef(onWorkerDied)
  onWorkerDiedRef.current = onWorkerDied

  const postEdit = (boundary, message) => {
    if (pendingEditRef.current) return false
    pendingEditRef.current = message.op
    const posted = boundary.post(message)
    if (!posted) pendingEditRef.current = null
    return posted
  }
  const failOpenRestore = useCallback((opening) => {
    replacementOpenRef.current = null
    clearHistory()
    patch({ ...opening.session, busy: false, entities: NO_ENTITIES, entityCount: 0,
      ...withSelection([]), savedBytes: opening.bytes, committedEntities: null,
      engineParsed: false, geometrySource: null, undoDepth: 0, redoDepth: 0,
      errorKind: SESSION_ERROR.ENGINE,
      status: 'The previous drawing could not be restored. Download its retained bytes, then open it again.' })
  }, [patch])

  const ensureBoundary = useCallback(() => {
    if (boundaryRef.current) return boundaryRef.current
    const spawn = () => {
      const worker = createWorkerRef.current()
      // Death watch only — no engine payload is read here. See the license
      // fence note in this file's header.
      worker?.addEventListener?.('error', (event) => onWorkerDiedRef.current(event))
      worker?.addEventListener?.('messageerror', (event) => onWorkerDiedRef.current(event))
      return worker
    }
    const boundary = new EngineBoundary({ flags: { cad_edit: true }, createWorker: spawn })
    const generation = generationRef.current
    boundary.onMessage((message) => {
      // A message from a superseded session (a switch raced the worker's
      // reply) must never seat state over the current document.
      if (generation !== generationRef.current) return
      if (message.type === 'documentLoaded' && message.documentId === pendingLoadRef.current?.documentId) {
        selectionEditRef.current = null
        batchVerbRef.current = null
        batchNoteRef.current = ''
      }
      const opening = replacementOpenRef.current
      if (opening) {
        const loaded = message.type === 'documentLoaded'
          && message.documentId === pendingLoadRef.current?.documentId
        if (opening.restoring && loaded && !message.refusal) {
          replacementOpenRef.current = null
          historyRef.current = opening.history
          snapshotCopiesRef.current = opening.copies
          pendingLoadRef.current = opening.pendingLoad
          committedLoadRef.current = opening.committedLoad
          committedVersionRef.current = opening.committedVersion
          setSession(Object.freeze({ ...opening.session, busy: false,
            errorKind: opening.errorKind,
            status: 'The new drawing could not be opened. Your previous drawing is still open.' }))
          return
        }
        if (message.type === 'error' || (loaded && message.refusal)) {
          if (opening.restoring) {
            failOpenRestore(opening)
            return
          }
          opening.restoring = true
          opening.errorKind = message.refusal ? SESSION_ERROR.REFUSED : SESSION_ERROR.ENGINE
          pendingLoadRef.current = { documentId: opening.session.documentId }
          try {
            if (boundary.post({ type: 'loadDocument', documentId: opening.session.documentId, bytes: opening.bytes })) return
          } catch { /* Restore failure must not leave an editable projection. */ }
          failOpenRestore(opening)
          return
        }
        if (loaded) replacementOpenRef.current = null
      }
      if (message.type === 'ready') return
      if (message.type === 'documentLoaded') {
        const pendingLoad = pendingLoadRef.current
        if (!pendingLoad || message.documentId !== pendingLoad.documentId) return
        const documentLoadIdentity = {}
        if (message.refusal) {
          clearHistory()
          setSession((current) => Object.freeze({ ...INITIAL_SESSION, documentId: message.documentId, documentLoadIdentity,
            clipboard: current.clipboard, errorKind: SESSION_ERROR.REFUSED, status: cadMessage(message.refusal) }))
          return
        }
        const entities = projectionEntities(message)
        const history = historyRef.current
        const reload = history.reload
        if (reload) {
          // W4f slice F: this load answers an undo/redo. The engine now holds
          // the snapshot; the selection survives by id where it can; the
          // bytes count as edited unless they ARE the opened file.
          history.reload = null
          const restored = restoredSnapshot(reload.bytes)
          rememberSnapshot(restored)
          if (reload.original) history.original = restored
          history.current = restored
          const edited = restored !== history.original
          setSession((current) => Object.freeze({
            ...current,
            documentLoadIdentity,
            entities,
            entityCount: message.entityCount ?? 0,
            blockBasePatched: message.blockBasePatched ?? false,
            ...withSelection(surviveSelectionIds(current.selectedIds, entities)),
            savedBytes: edited || current.committedBytes !== null ? restored : null,
            busy: false,
            engineParsed: true,
            geometrySource: GEOMETRY_SOURCE.ENGINE_REPARSE,
            errorKind: null,
            undoDepth: history.undo.length,
            redoDepth: history.redo.length,
            status: `${reload.kind === 'undo' ? 'Undid' : 'Redid'} the ${changeName(reload.op).toLowerCase()}.`,
          }))
          return
        }
        // A fresh open: the history starts here.
        history.undo = []
        history.redo = []
        history.current = history.original
        patch({
          documentLoadIdentity,
          documentId: pendingLoad.documentId,
          documentOrigin: pendingLoad.origin,
          documentSourceIdentity: pendingLoad.sourceIdentity,
          drawingUnit: pendingLoad.drawingUnit,
          entities,
          entityCount: message.entityCount ?? 0,
          blockBasePatched: message.blockBasePatched ?? false,
          ...withSelection([]),
          savedBytes: null,
          committedBytes: null,
          committedEntities: committedLoadRef.current ? entities : null,
          committedVersion: committedLoadRef.current ? committedVersionRef.current : null,
          busy: false,
          engineParsed: true,
          geometrySource: GEOMETRY_SOURCE.ENGINE_PARSE,
          errorKind: null,
          undoDepth: 0,
          redoDepth: 0,
          status: 'Drawing opened.',
        })
        return
      }
      if (message.type === 'editApplied') {
        if ((pendingEditRef.current && message.op !== pendingEditRef.current) || typeof message.ok !== 'boolean'
            || (message.ok && !validEditSuccess(message))) {
          // The worker may already have mutated its document. Keep trusted
          // bytes for download, but invalidate alignment instead of claiming
          // rollback or seating an unproved projection/history snapshot.
          const savedBytes = restoredSnapshot(sessionRef.current.savedBytes)
          const committedBytes = restoredSnapshot(sessionRef.current.committedBytes)
          teardown()
          setSession(current => Object.freeze({
            ...INITIAL_SESSION,
            documentId: current.documentId,
            documentOrigin: current.documentOrigin,
            savedBytes,
            committedBytes,
            errorKind: SESSION_ERROR.TRANSPORT,
            status: 'The drawing reply could not be verified. Download your last changes or reopen the drawing.',
          }))
          return
        }
        pendingEditRef.current = null
        const selectionEdit = message.op === 'batch' ? selectionEditRef.current : null
        selectionEditRef.current = null
        // W4g-6: a batch answers as `batch`; the verb that posted it is the
        // name the drafter sees (and the undo stack keeps).
        const label = message.op === 'batch' ? (batchVerbRef.current || 'batch') : message.op
        const batchNote = message.op === 'batch' ? batchNoteRef.current : ''
        if (message.op === 'batch') {
          batchVerbRef.current = null
          batchNoteRef.current = ''
        }
        if (!message.ok) {
          patch({
            busy: false,
            errorKind: SESSION_ERROR.REFUSED,
            status: cadMessage(message.reason, label),
          })
          return
        }
        const entities = projectionEntities(message)
        // A create reports what it drew BY ID (the worker found it again by
        // handle in the re-parse); the selection lands on it. A create whose
        // entity the writer dropped is a defect and reads as one.
        const isCreate = isCreateOp(message.op)
          || (CREATING_EDITS.includes(message.op) && Object.prototype.hasOwnProperty.call(message, 'createdId'))
        const createdId = isCreate && message.createdId !== null && message.createdId !== undefined
          ? String(message.createdId)
          : ''
        const createLost = isCreate && !createdId
        const createdGroupId = message.op === GROUP_OPS.group && message.createdId != null
          ? String(message.createdId)
          : ''
        // W4f slice F: the state BEFORE this edit is a snapshot; a new edit
        // ends any redo branch. Done once here (outside the updater, which
        // StrictMode runs twice).
        const history = historyRef.current
        if (message.bytes && history.current) {
          history.undo.push({ bytes: history.current, op: label })
          trimSnapshots(history.undo)
          history.redo = []
        }
        if (message.bytes) {
          rememberSnapshot(message.bytes)
          history.current = message.bytes
        }
        setSession((current) => Object.freeze({
          ...current,
          busy: false,
          entities,
          entityCount: message.entityCount ?? 0,
          savedBytes: message.bytes ?? null,
          blockBasePatched: message.blockBasePatched ?? false,
          ...withSelection(selectionEdit
            ? selectionEdit.op === 'delete' ? []
              : selectionEdit.selectCreated ? (message.createdIds || []).map(String)
                : surviveSelectionIds(selectionEdit.ids, entities)
            : createdId ? [createdId] : surviveSelectionIds(current.selectedIds, entities)),
          undoDepth: history.undo.length,
          redoDepth: history.redo.length,
          engineParsed: true,
          // The written bytes, read back: what a reader of the saved file
          // would actually see, never an optimistic prediction.
          geometrySource: GEOMETRY_SOURCE.ENGINE_REPARSE,
          errorKind: createLost ? SESSION_ERROR.REFUSED : null,
          status: createLost
            ? humanizeError('The new object could not be confirmed. Undo and try drawing it again.')
            : createdId
              ? 'Drawing applied: entity created.'
              : createdGroupId
                ? 'Group created.'
                : batchNote ? 'Properties copied. The destination keeps its layer.' : 'Change applied.',
        }))
        return
      }
      if (message.type === 'error') {
        // W4f slice F: a refused undo/redo re-load (the engine could not
        // parse the snapshot) leaves the engine holding NO document (the
        // worker drops it on a failed load), so the history is moot: clear
        // it, count zero, and say which step failed. Leaving `reload` set
        // would silently kill every later step (kimi, #970).
        const failedStep = historyRef.current.reload
        clearHistory()
        patch({
          busy: false,
          entities: NO_ENTITIES,
          entityCount: 0,
          ...withSelection([]),
          savedBytes: null,
          committedBytes: null,
          committedEntities: null,
          committedVersion: null,
          // Nothing passed through the engine: no engine-truth readout is owed.
          engineParsed: false,
          geometrySource: null,
          errorKind: SESSION_ERROR.ENGINE,
          undoDepth: 0,
          redoDepth: 0,
          status: failedStep
            ? 'The change could not be restored. Open the drawing again.'
            : cadMessage(message.message),
        })
      }
    })
    boundary.start()
    boundary.post({ type: 'init' })
    boundaryRef.current = boundary
    return boundary
  }, [failOpenRestore, patch])

  // W4g-1b: the ONE load path. `open(file)` reads a chosen file into it;
  // `openBytes(bytes, name)` is what the head opener calls with bytes it
  // already holds (no File object, no second read). Same size ceiling, same
  // history floor, same boundary message. Fails closed on any other shape.
  const openBytes = useCallback((bytes, name, opts = null) => {
    if (savingRef.current) {
      patch({ status: 'Wait for the drawing to finish saving, then try again.' })
      return null
    }
    const previous = fileReadSessionRef.current || sessionRef.current
    fileReadSessionRef.current = null
    if (replacementOpenRef.current || (previous.engineParsed && previous.busy)) {
      patch({ status: 'Wait for the current drawing operation to finish, then open another drawing.' })
      return null
    }
    // toString, not instanceof: bytes from another realm (a test harness, a
    // worker) are still bytes.
    if (Object.prototype.toString.call(bytes) !== '[object Uint8Array]' || typeof name !== 'string' || !name) return
    if (bytes.length > MAX_DOCUMENT_BYTES) {
      patch({
        errorKind: SESSION_ERROR.LIMIT,
        status: 'This drawing exceeds the 16 MB size limit. Open a smaller drawing.',
      })
      return
    }
    // W4g-3b: `{ committed: true }` says these bytes ARE the head (the
    // opener's call), so the entity list this load produces becomes the base
    // a save diffs against. Any other shape (a hand import) keeps no base.
    let loadBytes
    try {
      loadBytes = Uint8Array.from(bytes)
    } catch {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: 'Open refused: the drawing bytes are no longer available.' })
      return null
    }
    if (previous.engineParsed && historyRef.current.current) {
      const history = historyRef.current
      replacementOpenRef.current = { session: previous, history,
        copies: snapshotCopiesRef.current, pendingLoad: pendingLoadRef.current,
        committedLoad: committedLoadRef.current, committedVersion: committedVersionRef.current,
        bytes: Uint8Array.from(snapshotCopiesRef.current.get(history.current) || history.current),
        restoring: false }
    }
    committedLoadRef.current = !!(opts && typeof opts === 'object' && opts.committed === true)
    const projectVersion = opts?.project === true && saveTargetRef.current?.kind === 'project'
      && typeof opts.version === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(opts.version)
    committedVersionRef.current = committedLoadRef.current && (projectVersion || Number.isInteger(opts.version) && opts.version > 0) ? opts.version : null
    patch({ busy: true, documentId: name, documentOrigin: null,
      errorKind: null, status: `Opening ${name}...` })
    const boundary = ensureBoundary()
    // W4f slice F: the opened bytes are the floor of the undo history.
    clearHistory()
    historyRef.current.original = bytes
    snapshotCopiesRef.current.set(bytes, loadBytes)
    pendingLoadRef.current = { sourceIdentity: committedLoadRef.current ? opts?.sourceIdentity ?? null : null, documentId: name, drawingUnit: drawingUnitFromBytes(loadBytes), origin: committedLoadRef.current ? 'head' : opts?.starter === true ? 'starter' : 'import' }
    // Native postMessage clones synchronously. Keep the boundary-facing identity;
    // the private history copy above is independent of later caller mutation.
    let posted
    try { posted = boundary.post({ type: 'loadDocument', documentId: name, bytes }) }
    catch { posted = false }
    if (!posted) {
      const opening = replacementOpenRef.current
      if (opening) {
        replacementOpenRef.current = null
        historyRef.current = opening.history
        snapshotCopiesRef.current = opening.copies
        pendingLoadRef.current = opening.pendingLoad
        committedLoadRef.current = opening.committedLoad
        committedVersionRef.current = opening.committedVersion
        setSession(Object.freeze({ ...opening.session, busy: false, errorKind: SESSION_ERROR.TRANSPORT,
          status: 'The new drawing could not be sent. Your previous drawing is still open.' }))
        return null
      }
      patch({
        busy: false,
        errorKind: SESSION_ERROR.TRANSPORT,
        status: 'The drawing could not be opened. Try opening it again.',
      })
    }
  }, [ensureBoundary, patch])

  const open = useCallback(async (file) => {
    if (savingRef.current) {
      patch({ status: 'Wait for the drawing to finish saving, then try again.' })
      return null
    }
    if (!file) return
    if (file.size > MAX_DOCUMENT_BYTES) {
      patch({
        errorKind: SESSION_ERROR.LIMIT,
        status: 'This drawing exceeds the 16 MB size limit. Open a smaller drawing.',
      })
      return
    }
    const projectTarget = saveTargetRef.current
    if (projectTarget?.kind === 'project') {
      const current = sessionRef.current
      if (current.busy || pendingEditRef.current) {
        patch({ status: 'Wait for the current drawing operation to finish, then open another drawing.' })
        return null
      }
      if (current.savedBytes !== null && current.savedBytes !== current.committedBytes) {
        patch({ errorKind: SESSION_ERROR.REFUSED,
          status: 'Save or undo your current edits before opening another drawing. Download the edited DXF to keep a copy.' })
        return null
      }
      const generation = generationRef.current
      const scopeKey = projectTarget.scopeKey
      patch({ busy: true, errorKind: null, status: `Adding ${file.name} to the project...` })
      try {
        if (typeof projectTarget.openFile !== 'function') throw new Error('Project drawing import is unavailable.')
        const receipt = await projectTarget.openFile(file)
        if (generation !== generationRef.current || saveTargetRef.current?.scopeKey !== scopeKey) return null
        patch({ busy: false, errorKind: null, status: 'Project drawing imported. Opening its saved version...' })
        onSavedRef.current?.(receipt)
        return receipt
      } catch (error) {
        if (generation !== generationRef.current || saveTargetRef.current?.scopeKey !== scopeKey) return null
        patch({ busy: false, errorKind: SESSION_ERROR.READ, status: cadMessage(error?.message || error, 'open') })
        return null
      }
    }
    if (sessionRef.current.engineParsed && sessionRef.current.busy) return null
    const generation = generationRef.current
    const previous = sessionRef.current
    const { documentId, documentOrigin } = previous
    patch({ busy: true, ...(previous.engineParsed ? {} : { documentId: file.name }), documentOrigin: null,
      errorKind: null, status: `Reading ${file.name}...` })
    let bytes
    try {
      bytes = new Uint8Array(await file.arrayBuffer())
    } catch {
      if (generation !== generationRef.current) return
      patch({ busy: false, documentId, documentOrigin, errorKind: SESSION_ERROR.READ, status: `Could not read ${file.name}.` })
      return
    }
    // The read outlived this session (drawing switch, reset, unmount): drop
    // the bytes rather than post a document nobody asked for any more.
    if (generation !== generationRef.current) return
    fileReadSessionRef.current = previous
    openBytes(bytes, file.name)
  }, [openBytes, patch])

  const openProjectVersion = useCallback(async (versionId) => {
    const target = saveTargetRef.current
    if (target?.kind !== 'project' || typeof target.readVersion !== 'function' || !versionId || savingRef.current) return null
    const generation = generationRef.current
    const scopeKey = target.scopeKey
    patch({ busy: true, errorKind: null, status: 'Opening the saved project drawing...' })
    try {
      const result = await target.readVersion(versionId)
      if (generation !== generationRef.current || saveTargetRef.current?.scopeKey !== scopeKey) return null
      if (result?.versionId !== versionId) throw new Error('The project drawing version could not be verified.')
      // Two saved versions may share a filename. Retire the previous worker so
      // its delayed same-name parse cannot seat over this immutable selection.
      teardown()
      openBytes(result.bytes, result.documentId || 'project.dxf', { committed: true, project: true, version: versionId,
        sourceIdentity: versionId === target.headVersion ? `project:${scopeKey}` : null })
      return result
    } catch (error) {
      if (generation !== generationRef.current || saveTargetRef.current?.scopeKey !== scopeKey) return null
      patch({ busy: false, errorKind: SESSION_ERROR.READ, status: cadMessage(error?.message || error, 'open') })
      return null
    }
  }, [openBytes, patch, teardown])

  const updateSelection = useCallback((resolve) => {
    setSession((current) => {
      const ids = resolve(current)
      if (ids.length === current.selectedIds.length && ids.every((id, i) => id === current.selectedIds[i])) return current
      return Object.freeze({ ...current, ...withSelection(ids) })
    })
  }, [])
  const selectReplace = useCallback((ids) => {
    updateSelection((current) => replaceIds(ids, current.entities))
  }, [updateSelection])
  const select = useCallback((entityId) => {
    setSession((current) => {
      const selectedIds = typeof entityId === 'string' && entityId !== '' ? Object.freeze([entityId]) : NO_IDS
      if (current.selectedId === entityId && selectedIds.length === current.selectedIds.length
          && selectedIds.every((id, i) => id === current.selectedIds[i])) return current
      // Legacy select preserves its argument verbatim, the sole exception to withSelection writes.
      return Object.freeze({ ...current, selectedId: entityId, selectedIds })
    })
  }, [])
  const selectAdd = useCallback((id) => {
    updateSelection((current) => addId(current.selectedIds, id, current.entities))
  }, [updateSelection])
  const selectToggle = useCallback((id) => {
    updateSelection((current) => toggleId(current.selectedIds, id, current.entities))
  }, [updateSelection])
  const selectClear = useCallback(() => selectReplace([]), [selectReplace])

  // W4d Draw group: creation needs an open, engine-parsed document and no
  // selection. Refused here for malformed input (a sentence, no round trip),
  // refused as TRANSPORT when nothing is open.
  const create = useCallback((op, inputs) => {
    if (op === 'createBlock' && sessionRef.current.selectedIds.length > 1) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: multiSelectionRefusal(op, sessionRef.current.selectedIds.length) })
      return
    }
    if (savingRef.current) {
      patch({ status: 'Wait for the drawing to finish saving, then try again.' })
      return null
    }
    if (!isCreateOp(op)) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: `Draw refused: unknown operation ${op}.` })
      return
    }
    const { payload, refusal } = buildCreatePayload(op, inputs, sessionRef.current.entities.blocks, sessionRef.current.entities.dimstyles, sessionRef.current, sessionRef.current.entities.mlstyles)
    if (refusal) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: refusal })
      return
    }
    if (pendingEditRef.current) return
    const boundary = boundaryRef.current
    if (!boundary || !sessionRef.current.engineParsed) {
      patch({ errorKind: SESSION_ERROR.TRANSPORT, status: 'Draw refused: no document is open.' })
      return
    }
    patch({ busy: true, errorKind: null })
    if (!postEdit(boundary, { type: 'applyEdit', op: WORKER_OP[op] || op, payload })) {
      patch({
        busy: false,
        errorKind: SESSION_ERROR.TRANSPORT,
        status: `Draw refused (${op}): the boundary rejected the message.`,
      })
    }
  }, [patch])

  // S1 (Apply boundary): an optional third argument `{ targetId }` pins the
  // edit to that entity instead of the LIVE selection (the ribbon's staged
  // property change applies to the target it was staged on). Honoured only by
  // the ops that reach buildEditPayload below; the verbs that read the
  // selection themselves (group, ungroup, offset, matchprop, the intersect
  // verbs) refuse it with a status and post nothing. Without it, every rung
  // below is exactly the selection-driven ladder it always was.
  const applyEdit = useCallback((op, inputs, options) => {
    if (pendingEditRef.current) return
    const explicit = options !== null && typeof options === 'object' && options.targetId !== undefined
    if (explicit) {
      if (op === 'group' || op === 'ungroup' || op === 'offset' || op === 'matchprop' || INTERSECT_VERBS[op]) {
        patch({ errorKind: SESSION_ERROR.REFUSED, status: `Edit refused (${op}): this command works on the selection, not a pinned target.` })
        return
      }
      const pinned = typeof options.targetId === 'string' ? options.targetId : ''
      if (!pinned || !sessionRef.current.entities.some((entity) => entity.id === pinned)) {
        patch({ errorKind: SESSION_ERROR.REFUSED, status: `Edit refused (${op}): the target entity is no longer in the document.` })
        return
      }
    }
    if (!explicit && SELECTION_EDIT_OPS.includes(op) && sessionRef.current.selectedIds.length > 1) {
      if (!boundaryRef.current || !sessionRef.current.engineParsed || sessionRef.current.busy || selectionEditRef.current) return
      if (savingRef.current) { patch({ status: 'Wait for the drawing to finish saving, then try again.' }); return null }
      const { payload, refusal } = buildSelectionEditPayload(op, sessionRef.current.selectedIds, inputs, sessionRef.current.entities)
      if (refusal) { patch({ errorKind: SESSION_ERROR.REFUSED, status: refusal }); return }
      selectionEditRef.current = {
        op, ids: payload.steps.map((step) => step.payload.entityId),
        selectCreated: op === 'copy' || (op === 'mirror' && payload.steps[0].payload.keep),
      }
      batchVerbRef.current = op
      batchNoteRef.current = ''
      patch({ busy: true, errorKind: null })
      if (!postEdit(boundaryRef.current, { type: 'applyEdit', op: 'batch', payload })) {
        selectionEditRef.current = null
        batchVerbRef.current = null
        patch({ busy: false, errorKind: SESSION_ERROR.TRANSPORT, status: `Edit refused (${op}): the boundary rejected the message.` })
      }
      return
    }
    if (selectionEditRef.current) return
    if (!explicit && op !== 'group' && op !== 'ungroup' && sessionRef.current.selectedIds.length > 1) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: multiSelectionRefusal(op, sessionRef.current.selectedIds.length) })
      return
    }
    if (savingRef.current) {
      patch({ status: 'Wait for the drawing to finish saving, then try again.' })
      return null
    }
    // Nothing selected is not an error, it is a no-op: the affordances that
    // dispatch an edit are disabled until something is.
    if (!explicit && !sessionRef.current.selectedId && op !== 'group' && op !== 'ungroup') return
    const targetId = explicit ? options.targetId : sessionRef.current.selectedId
    if (op === 'group' || op === 'ungroup') {
      const members = [...new Set([...sessionRef.current.selectedIds, ...(Array.isArray(inputs?.members) ? inputs.members : String(inputs?.members || '').split(/\s+/))].filter(Boolean))]
      const { payload, refusal } = buildEditPayload(op, sessionRef.current.selectedId, { ...inputs, members }, [], sessionRef.current.entities)
      if (refusal) { patch({ errorKind: SESSION_ERROR.REFUSED, status: refusal }); return }
      const boundary = boundaryRef.current
      if (!boundary || !sessionRef.current.engineParsed) return
      patch({ busy: true, errorKind: null })
      if (!postEdit(boundary, { type: 'applyEdit', op: GROUP_OPS[op], payload })) {
        patch({ busy: false, errorKind: SESSION_ERROR.TRANSPORT, status: 'Group operation refused by the boundary.' })
      }
      return
    }
    // W4g-7b-03c: a property is not geometry. The "an INSERT is placed, not
    // edited, in this round" refusal is for the geometry verbs; colour,
    // linetype and lineweight ride on an INSERT reference's own EntityCommon
    // exactly like any other entity's. W4g-7b-03c-f: MATCHPROP is the same
    // kind of verb (it copies properties, never geometry) so an INSERT
    // reference as the SOURCE reaches planMatchprop's own ladder instead of
    // this blanket one. W4g-7b-05c-2: ERASE stays allowed on both kinds (the
    // contract carries `removed` for any kind), so it is exempt here too.
    const targetType = sessionRef.current.entities.find((entity) => entity.id === targetId)?.type
    if (op !== 'delete' && !EDIT_KIND_EXEMPT_OPS.has(op) && targetType === 'INSERT') {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: 'A block can be placed here but not edited.' })
      return
    }
    // W4g-7b-04c: the 05c sentence, adopted for DIMENSION. Unlike INSERT, a
    // dimension's DELETE is still allowed (a removal lowers as `removed`);
    // every other verb, including the property ops above, refuses here.
    if (op !== 'delete' && targetType === 'MLEADER') {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: 'A multileader can be placed here but not edited.' })
      return
    }
    if (op !== 'delete' && targetType === 'DIMENSION') {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: 'A dimension can be placed here but not edited.' })
      return
    }
    // W4g-5 OFFSET: a parallel copy is a CREATE whose geometry comes from the
    // selection, the distance and the side clicked, computed here (offset.js)
    // and drawn by the engine's own create op. One round trip, and every
    // refusal is the geometry's own sentence.
    if (op === 'offset') {
      const { entities, selectedId } = sessionRef.current
      const entity = entities.find((candidate) => candidate.id === selectedId)
      if (!entity) {
        patch({ errorKind: SESSION_ERROR.REFUSED, status: 'Offset refused: the selected entity is no longer in the document.' })
        return
      }
      const px = readNumber(inputs?.x)
      const py = readNumber(inputs?.y)
      if (px === null || py === null) {
        patch({ errorKind: SESSION_ERROR.REFUSED, status: 'Offset refused: the side point x and y must both be numbers.' })
        return
      }
      const answer = offsetEntity(entity, readNumber(inputs?.dist), px, py)
      if (answer.refusal) {
        patch({ errorKind: SESSION_ERROR.REFUSED, status: answer.refusal })
        return
      }
      create(answer.op, answer.inputs)
      return
    }
    // W4g-6 TRIM / EXTEND / FILLET / CHAMFER: the geometry is planned here
    // (intersect.js) from the selection and the second entity, and the
    // engine applies the plan as ONE batch: one round trip, one undo step,
    // all of it or none of it.
    if (INTERSECT_VERBS[op] || op === 'matchprop') {
      const planned = op === 'matchprop' ? planMatchprop(sessionRef.current, inputs) : planIntersectVerb(op, sessionRef.current, inputs)
      if (planned.refusal) {
        patch({ errorKind: SESSION_ERROR.REFUSED, status: planned.refusal })
        return
      }
      const { entities } = sessionRef.current
      const lowered = lowerSteps(planned.steps, entities.linetypes, entities)
      if (lowered.refusal) {
        patch({ errorKind: SESSION_ERROR.REFUSED, status: lowered.refusal })
        return
      }
      const boundary = boundaryRef.current
      if (!boundary) {
        patch({ errorKind: SESSION_ERROR.TRANSPORT, status: 'Edit refused: no document is open.' })
        return
      }
      batchVerbRef.current = op
      const destination = entities.find((entity) => entity.id === String(inputs?.edge ?? '').trim())
      batchNoteRef.current = planned.skipped?.includes('layer')
        ? `; layer not copied: an ${destination.type} keeps its layer in this round` : ''
      patch({ busy: true, errorKind: null })
      if (!postEdit(boundary, { type: 'applyEdit', op: 'batch', payload: { verb: op, steps: lowered.steps } })) {
        batchVerbRef.current = null
        batchNoteRef.current = ''
        patch({
          busy: false,
          errorKind: SESSION_ERROR.TRANSPORT,
          status: `Edit refused (${op}): the boundary rejected the message.`,
        })
      }
      return
    }
    const { payload, refusal } = buildEditPayload(op, targetId, inputs, sessionRef.current.entities.linetypes, sessionRef.current.entities)
    if (refusal) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: refusal })
      return
    }
    const boundary = boundaryRef.current
    if (!boundary) {
      patch({ errorKind: SESSION_ERROR.TRANSPORT, status: 'Edit refused: no document is open.' })
      return
    }
    patch({ busy: true, errorKind: null })
    if (!postEdit(boundary, { type: 'applyEdit', op, payload })) {
      patch({
        busy: false,
        errorKind: SESSION_ERROR.TRANSPORT,
        status: `Edit refused (${op}): the boundary rejected the message.`,
      })
    }
  }, [create, patch])

  // The persistence leg: post the EXACT edited bytes with a client-computed
  // digest; the server recomputes, parses, and compare-and-sets against the
  // head. A 409 (head moved) reads back as a plain instruction to refresh.
  const save = useCallback(async () => {
    const target = saveTargetRef.current
    const bytes = restoredSnapshot(sessionRef.current.savedBytes)
    // `busy` alone cannot gate this: two clicks in one tick both read the
    // pre-render value. A version write is not an operation to do twice, so
    // the in-flight latch is a ref, set before the first await.
    if (!bytes || !target || !sessionRef.current.engineParsed || sessionRef.current.busy || savingRef.current) return null
    const { committedEntities, entities } = sessionRef.current
    // W4g-3b: the edit as a plan, when the engine holds the head. A diff the
    // contract cannot carry (a kind change, past the operation bound) sends
    // NO plan and names why in the status; the server then takes the DXF
    // sidecar leg and says so in its receipt. A hand import has nothing to
    // diff against and never sends one.
    // W4g-7b-05c-2: a moved INSERT/DIMENSION reference, a true colour set,
    // or a group requiring a singleton ADDGROUP
    // is neither carried by a plan NOR by the sidecar leg: the save REJECTS
    // here, before any fetch (no digest, no versions/edited, no
    // versions/plan), commits nothing, and leaves the document dirty. Every
    // other refusal (an opaque kind, curved geometry, a definition change,
    // the operation cap) keeps today's sidecar-leg inheritance below.
    const diff = committedEntities ? diffPlan(committedEntities, entities) : null
    if (target.kind !== 'project' && diff && !diff.mutations && (diff.cause === 'moved-reference' || diff.cause === 'true-colour' || diff.cause === 'group-singleton' || diff.cause === 'block-def-unmatched')) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: diff.cause === 'block-def-unmatched'
        ? cadMessage(`Save refused: ${diff.reason}.`)
        : diff.cause === 'group-singleton' ? cadMessage(`Save refused: ${diff.reason}.`, 'save')
          : diff.cause === 'true-colour' ? humanizeError('Save refused: custom colours cannot be saved here. Choose a standard colour or download the drawing.')
            : humanizeError(`Save refused: a placed ${diff.kind === 'DIMENSION' ? 'dimension' : 'block'} was moved. Undo that move or download the drawing to keep it.`) })
      return null
    }
    savingRef.current = true
    patch({ busy: true, errorKind: null, status: 'Saving to the project as a new version...' })
    const generation = generationRef.current
    // W4g-7b-02c-e: a plan the contract DOES carry (an INSERT add, 02s) still
    // depends on the SERVER admitting that kind. Against a target where v3 is
    // not provisioned for it, the server refuses the whole save with its own
    // sentence ("Save failed: ...") and the document stays dirty: there is no
    // DXF sidecar fallback for a kind the plan already carries (v63's rule —
    // the fallback exists only for a diff this module itself cannot express).
    const parent = sessionRef.current.committedVersion ?? target.headVersion
    const onStatus = () => {
      if (generation !== generationRef.current || !savingRef.current) return
      patch({ status: 'Saving to the project as a new version...' })
    }
    let plan = null
    if (diff) {
      if (diff.mutations) plan = { mutations: diff.mutations, count: diff.count }
    }
    try {
      const digest = await sha256Hex(bytes)
      const receipt = await target.save(bytes, parent, digest, plan, onStatus)
      // A save that outlived its document must not report a version onto a
      // session that has since switched drawings.
      if (generation !== generationRef.current) return null
      if (target.kind === 'project') {
        if (saveTargetRef.current?.scopeKey !== target.scopeKey || !receipt?.drawing_version?.version_id) return null
        const version = receipt.drawing_version
        rememberSnapshot(bytes)
        historyRef.current.current = bytes
        patch({ busy: false, receipt, savedVersion: version.version_id,
          savedBytes: bytes, committedBytes: bytes, committedEntities: sessionRef.current.entities,
          committedVersion: version.version_id, errorKind: null,
          status: `Saved project drawing version ${version.seq}.${savedStatusSuffix(receipt)}` })
        onSavedRef.current?.(receipt)
        return receipt
      }
      const nv = receipt?.new_version?.version ?? receipt?.head
      const live = receipt?.live === true
      const readBackPending = live && receipt.new_version_readable === false
      rememberSnapshot(bytes)
      historyRef.current.current = bytes
      patch({
        busy: false,
        receipt,
        savedVersion: live && !readBackPending ? null : nv ?? null,
        savedBytes: bytes,
        committedBytes: bytes,
        committedEntities: live ? null : committedEntities ? sessionRef.current.entities : null,
        committedVersion: live ? (readBackPending ? nv ?? null : null) : nv ?? null,
        errorKind: null,
        status: (nv == null ? 'Drawing saved.' : `Saved as version ${nv}.`)
          + (readBackPending ? ' Reopen the drawing to view the saved version.'
            : live ? ' Opening the saved version...' : ''),
      })
      onSavedRef.current?.(receipt)
      return receipt
    } catch (error) {
      if (generation !== generationRef.current) return null
      const message = humanizeError(error?.outcomeUnknown
        ? 'The save may still be running. Reopen the drawing to check before saving again.'
        : /^live commit\b/i.test(error?.message || '')
          ? 'The drawing was not saved. Try again.'
          : cadMessage(error?.message || error, 'save'))
      patch({
        busy: false,
        errorKind: SESSION_ERROR.SAVE,
        status: error?.status === 409
          ? `Save refused: ${message}`
          : `Save failed: ${message}`,
      })
      return null
    } finally {
      if (generation === generationRef.current) savingRef.current = false
    }
  }, [patch])

  const restoreProjectVersion = useCallback(async (versionId) => {
    const target = saveTargetRef.current
    if (target?.kind !== 'project' || typeof target.restoreVersion !== 'function' || !versionId || savingRef.current) return null
    const generation = generationRef.current
    const scopeKey = target.scopeKey
    savingRef.current = true
    patch({ busy: true, errorKind: null, status: 'Restoring the saved project drawing...' })
    try {
      const receipt = await target.restoreVersion(versionId)
      if (generation !== generationRef.current || saveTargetRef.current?.scopeKey !== scopeKey) return null
      patch({ busy: false, receipt, errorKind: null, status: 'Project drawing restored. Opening its saved version...' })
      onSavedRef.current?.(receipt)
      return receipt
    } catch (error) {
      if (generation !== generationRef.current || saveTargetRef.current?.scopeKey !== scopeKey) return null
      patch({ busy: false, errorKind: SESSION_ERROR.SAVE, status: cadMessage(error?.message || error, 'restore') })
      return null
    } finally {
      if (generation === generationRef.current) savingRef.current = false
    }
  }, [patch])

  // W4f slice F: step back (or forward) by re-loading the neighbouring
  // snapshot through the open path. A no-op while busy or with nothing to
  // step to; the documentLoaded reply is read by the `reload` marker.
  const step = useCallback((kind) => {
    const history = historyRef.current
    const from = kind === 'undo' ? history.undo : history.redo
    const to = kind === 'undo' ? history.redo : history.undo
    const boundary = boundaryRef.current
    if (sessionRef.current.busy || history.reload || !boundary || !from.length || !history.current) return false
    const snap = from.pop()
    to.push({ bytes: history.current, op: snap.op })
    trimSnapshots(to)
    const restored = restoredSnapshot(snap.bytes)
    rememberSnapshot(restored)
    history.reload = { kind, op: snap.op, bytes: restored, original: snap.bytes === history.original }
    patch({ busy: true, errorKind: null, undoDepth: history.undo.length, redoDepth: history.redo.length })
    if (!boundary.post({ type: 'loadDocument', documentId: sessionRef.current.documentId, bytes: restored,
      blockBasesUnknown: sessionRef.current.entities.blocks?.some((block) => block.baseUnknown === true) ?? false })) {
      // Put the snapshot back: nothing moved.
      history.reload = null
      to.pop()
      from.push(snap)
      patch({
        busy: false,
        errorKind: SESSION_ERROR.TRANSPORT,
        undoDepth: history.undo.length,
        redoDepth: history.redo.length,
        status: cadMessage('the boundary rejected the message.', kind),
      })
      return false
    }
    return true
  }, [patch])
  const undo = useCallback(() => step('undo'), [step])
  const redo = useCallback(() => step('redo'), [step])

  const reset = useCallback(() => {
    teardown()
    setSession(INITIAL_SESSION)
  }, [teardown])

  // Drawing switch mid-edit (ACCEPTANCE, required state): the session resets
  // and the worker is torn down, so no entity list, selection or byte buffer
  // from one document can bleed into another. The FIRST observation is the
  // session learning which drawing it is on, not a switch.
  const previousDrawingRef = useRef(undefined)
  const projectScopeKey = saveTarget?.kind === 'project' ? saveTarget.scopeKey : null
  const previousProjectScopeRef = useRef(undefined)
  useLayoutEffect(() => {
    const previous = previousDrawingRef.current
    const previousScope = previousProjectScopeRef.current
    previousDrawingRef.current = drawingId
    previousProjectScopeRef.current = projectScopeKey
    if (previous === undefined && previousScope === undefined) return
    if (previous === drawingId && previousScope === projectScopeKey) return
    reset()
  }, [drawingId, projectScopeKey, reset])

  useEffect(() => () => { teardown() }, [teardown])

  // W4g-5c CUT / COPY / PASTE. No engine op: a copy is a record of the
  // selection's own geometry, and a paste is one create at a base point
  // through the same path the Draw group uses.
  const copyToClipboard = useCallback((cut = false) => {
    if (sessionRef.current.selectedIds.length > 1) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: multiSelectionRefusal(cut ? 'cutClip' : 'copyClip', sessionRef.current.selectedIds.length) })
      return
    }
    const { entities, selectedId } = sessionRef.current
    const entity = entities.find((candidate) => candidate.id === selectedId)
    const verb = cut ? 'Cut' : 'Copy'
    if (!entity) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: `${verb} refused: select an entity first.` })
      return
    }
    if (entity.type === 'INSERT') {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: 'A block can be placed here but not edited.' })
      return
    }
    // The record is taken BEFORE anything is deleted, so a cut that cannot be
    // put on the clipboard leaves the drawing exactly as it was.
    const { record, refusal } = clipboardRecord(entity, verb)
    if (refusal) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: refusal })
      return
    }
    patch({ clipboard: record, errorKind: null, status: `${verb}: ${describeRecord(record)} is on the clipboard.` })
    if (cut) applyEdit('delete', {})
  }, [applyEdit, patch])

  const pasteFromClipboard = useCallback((inputs) => {
    const record = sessionRef.current.clipboard
    const answer = pasteOp(record, readNumber(inputs?.x), readNumber(inputs?.y))
    if (answer.refusal) {
      patch({ errorKind: SESSION_ERROR.REFUSED, status: answer.refusal })
      return
    }
    create(answer.op, answer.inputs)
  }, [create, patch])

  const actions = useMemo(() => ({
    open, openBytes, openProjectVersion, restoreProjectVersion, select, selectAdd, selectToggle, selectReplace, selectClear, applyEdit, create, save, reset, undo, redo,
    copyToClipboard, pasteFromClipboard,
  }), [applyEdit, copyToClipboard, create, open, openBytes, openProjectVersion, restoreProjectVersion, pasteFromClipboard, redo, reset, save, select, selectAdd, selectToggle, selectReplace, selectClear, undo])

  const selected = useMemo(
    () => session.entities.find((entity) => entity.id === session.selectedId) || null,
    [session.entities, session.selectedId],
  )

  return {
    ...session,
    projectMode: saveTarget?.kind === 'project',
    selected,
    // A crash is the one error a retry can clear on its own: the next open
    // spawns a fresh worker.
    recoverable: session.errorKind === SESSION_ERROR.CRASHED,
    reparsed: session.geometrySource === GEOMETRY_SOURCE.ENGINE_REPARSE,
    // W4g-1b: edited since the last save (or since the open, when nothing
    // was saved). By reference: an undo back to the committed snapshot is
    // clean, a new edit after a save is dirty.
    dirty: session.savedBytes !== null && session.savedBytes !== session.committedBytes,
    actions,
  }
}
