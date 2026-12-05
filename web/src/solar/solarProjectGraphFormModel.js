import { createSolarDrawingBinding, sameSolarDrawingBinding } from './solarDrawingBinding.js'
import { deriveProjectSettingsState } from './solarSettingsModel.js'
import { readProjectSolarWorkerRefusal, projectSolarWorkerRefusal } from './solarProjectCompletion.js'

export const PROJECT_SOLAR_GRAPH_TOOLS = Object.freeze([
  'solar-panels-from-drawing', 'solar-panel-groups', 'solar-homeruns', 'solar-feeders', 'solar-schedule',
])

export const PROJECT_SOLAR_GRAPH_REASONS = Object.freeze({
  binding_invalid: 'Select a valid project drawing version to use Solar.',
  context_unreadable: 'This project drawing version could not be read. Reload it and try again.',
  graph_unreadable: 'The Solar design stored with this drawing could not be read.',
  graphless: 'Start a Solar design in settings before using this tool.',
  panel_groups_setup_required: 'Start a Solar design in Settings, then run Panel import. Return here and choose Use proposed memberships to enter Gap between groups.',
  not_current_head: 'Open the newest drawing version before using this tool.',
  version_digest_unavailable: 'This drawing version has no recorded content digest. Reload it before continuing.',
  scope_stale: 'The drawing or session changed. Refresh before continuing.',
  stale_graph_revision: 'The Solar graph revision changed. Refresh before continuing.',
  catalog_digest_required: 'Refresh the Solar tools before preparing this request.',
  idempotency_key_required: 'This Solar request could not be identified. Review it again.',
  request_invalid: 'This Solar request could not be prepared. Review the inputs.',
  insertion_invalid: 'Enter two or three comma-separated coordinates, each between -1000000000000 and 1000000000000.',
  no_panel_groups: 'No panel angles have at least two ungrouped panels.',
  too_many_groups: 'There are more than 128 proposed groups. No groups have been omitted.',
  group_too_large: 'A proposed group has more than 4096 panels. No panels have been omitted.',
  ambiguous_panel_handle: 'Two panels share a drawing handle, so they cannot be grouped. Re-import the panels.',
  panel_groups_stale: 'The proposed panel groups changed. Refresh the preview before continuing.',
  group_name_invalid: 'Enter a group name of 1 to 255 characters without [.',
  group_name_collision: 'Group names must be unique, including existing panel groups.',
  group_numbers_invalid: 'Enter all three dimensions and tolerances as finite numbers greater than 0 and at most 1000000.',
  group_gap_invalid: 'Enter a gap distance as a finite number greater than 0, or leave it blank to group by angle.',
  group_gap_measurement_invalid: 'Choose outline separation or panel center distance for the gap measurement.',
  group_geometry_invalid: 'Panel positions could not be read. Re-import the panels before grouping by gap.',
  group_discovery_invalid: 'Use a Roof or Ground project and enter an outline offset and alignment tolerance greater than 0 and at most 1000000.',
  sizing_confirmation_required: 'Confirm the saved string length before creating panel groups.',
  tool_unsupported: 'This tool has no project form in this view.',
  submit_unavailable: 'Project Solar submission is unavailable in this view.',
  run_in_progress: 'A Solar run is in progress. Wait for it to finish.',
  preview_required: 'Check this request before submitting it.',
  preview_refused: 'This Solar request could not be checked. Refresh before continuing.',
  request_refused: 'The server refused this Solar request. Review the reported code.',
  invalid_source_intake: 'Panels could not be read from this drawing. Check the installation design (Roof or Ground) in Solar settings and the panel layer filter, then refresh the preview.',
  no_panels_recognised: 'No panels matched the panel layer filter. Check the panel layer name and the installation design (Roof or Ground) in Solar settings, then refresh the preview.',
  equipment_assignment_required: 'This tool requires valid equipment assignments. Review the electrical reasons on the inverter.',
  homeruns_equipment_required: 'Homeruns require valid equipment assignments. Review the electrical reasons on the inverter.',
  equipment_voltage_unknown: 'The inverter has no verified string voltage.',
  equipment_power_unknown: 'The inverter has no verified module power.',
  valid_settings_required: 'Feeders require valid L2 collector settings.',
  string_collectors_required: 'Feeders require string collectors.',
  routing_topology_required: 'This tool requires valid routing topology.',
  schedule_topology_required: 'The schedule requires routing topology.',
  complete_routing_required: 'The schedule requires complete current homeruns.',
  solar_output_not_current: 'Electrical output is unavailable because this Solar design is not current.',
  project_unavailable: 'Project Solar runs are unavailable in this view.',
  cancelled: 'The Solar request was cancelled without publishing a drawing version.',
  context_loading: 'Reading the selected project drawing version.',
  submitted: 'The Solar request was submitted.',
  pending: 'The Solar run is still in progress.',
  succeeded: 'The Solar run published a drawing version.',
  failed: 'The Solar run did not publish a drawing version.',
  unreadable: 'This Solar run finished, but its output could not be read.',
  outcome_unknown: 'The Solar run outcome is unknown. Check its job before submitting again.',
  aborted: 'Observation stopped. The server job may still be running.',
})

const CODE = new RegExp('^[A-Za-z][A-Za-z0-9_]{0,127}$')
const DIGEST = new RegExp('^sha256:[0-9a-f]{64}$')
const HEX = new RegExp('^[0-9a-f]{64}$')
const UUID = new RegExp('^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
const DECIMAL = new RegExp('^[+-]?(?:[0-9]+(?:\\.[0-9]+)?|\\.[0-9]+)$')
const CAPABILITY = new RegExp('lco1\\.[0-9a-f]{64}')
const boundedCode = (value) => typeof value === 'string' && CODE.test(value) ? value : null
const validUuid = (value) => typeof value === 'string' && UUID.test(value)

export function projectSolarGraphReason(code, tool) {
  if (code == null) return null
  if (!boundedCode(code)) return PROJECT_SOLAR_GRAPH_REASONS.request_refused
  switch (code.toLowerCase()) {
    case 'invalid_source_intake': return PROJECT_SOLAR_GRAPH_REASONS.invalid_source_intake
    case 'no_panels_recognised': return PROJECT_SOLAR_GRAPH_REASONS.no_panels_recognised
    case 'group_discovery_invalid':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_discovery_invalid
    case 'no_panel_groups':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.no_panel_groups
    case 'too_many_groups':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.too_many_groups
    case 'group_too_large':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_too_large
    case 'ambiguous_panel_handle':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.ambiguous_panel_handle
    case 'panel_groups_stale':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.panel_groups_stale
    case 'group_name_invalid':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_name_invalid
    case 'group_name_collision':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_name_collision
    case 'group_numbers_invalid':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_numbers_invalid
    case 'group_gap_invalid':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_gap_invalid
    case 'group_gap_measurement_invalid':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_gap_measurement_invalid
    case 'group_geometry_invalid':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.group_geometry_invalid
    case 'sizing_confirmation_required':
      if (tool !== 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.request_refused
      return PROJECT_SOLAR_GRAPH_REASONS.sizing_confirmation_required
    case 'sip_r7_binding_invalid':
    case 'binding_invalid': return PROJECT_SOLAR_GRAPH_REASONS.binding_invalid
    case 'context_unreadable': return PROJECT_SOLAR_GRAPH_REASONS.context_unreadable
    case 'graph_unreadable': return PROJECT_SOLAR_GRAPH_REASONS.graph_unreadable
    case 'panel_groups_setup_required':
      if (tool === 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.panel_groups_setup_required
      return PROJECT_SOLAR_GRAPH_REASONS.request_refused
    case 'graphless':
      if (tool === 'solar-panel-groups') return PROJECT_SOLAR_GRAPH_REASONS.panel_groups_setup_required
      return PROJECT_SOLAR_GRAPH_REASONS.graphless
    case 'not_current_head': return PROJECT_SOLAR_GRAPH_REASONS.not_current_head
    case 'version_digest_unavailable': return PROJECT_SOLAR_GRAPH_REASONS.version_digest_unavailable
    case 'sip_r7_scope_stale':
    case 'scope_stale': return PROJECT_SOLAR_GRAPH_REASONS.scope_stale
    case 'stale_graph_revision': return PROJECT_SOLAR_GRAPH_REASONS.stale_graph_revision
    case 'catalog_digest_required': return PROJECT_SOLAR_GRAPH_REASONS.catalog_digest_required
    case 'idempotency_key_required': return PROJECT_SOLAR_GRAPH_REASONS.idempotency_key_required
    case 'sip_r7_request_invalid':
    case 'request_invalid': return PROJECT_SOLAR_GRAPH_REASONS.request_invalid
    case 'insertion_invalid': return PROJECT_SOLAR_GRAPH_REASONS.insertion_invalid
    case 'tool_unsupported': return PROJECT_SOLAR_GRAPH_REASONS.tool_unsupported
    case 'submit_unavailable': return PROJECT_SOLAR_GRAPH_REASONS.submit_unavailable
    case 'sip_r13b_run_in_progress':
    case 'run_in_progress': return PROJECT_SOLAR_GRAPH_REASONS.run_in_progress
    case 'preview_required': return PROJECT_SOLAR_GRAPH_REASONS.preview_required
    case 'preview_refused': return PROJECT_SOLAR_GRAPH_REASONS.preview_refused
    case 'request_refused': return PROJECT_SOLAR_GRAPH_REASONS.request_refused
    case 'equipment_assignment_required':
      if (tool === 'solar-homeruns') return PROJECT_SOLAR_GRAPH_REASONS.homeruns_equipment_required
      return PROJECT_SOLAR_GRAPH_REASONS.equipment_assignment_required
    case 'homeruns_equipment_required': return PROJECT_SOLAR_GRAPH_REASONS.homeruns_equipment_required
    case 'equipment_voltage_unknown': return PROJECT_SOLAR_GRAPH_REASONS.equipment_voltage_unknown
    case 'equipment_power_unknown': return PROJECT_SOLAR_GRAPH_REASONS.equipment_power_unknown
    case 'valid_settings_required': return PROJECT_SOLAR_GRAPH_REASONS.valid_settings_required
    case 'string_collectors_required': return PROJECT_SOLAR_GRAPH_REASONS.string_collectors_required
    case 'routing_topology_required':
      if (tool === 'solar-schedule') return PROJECT_SOLAR_GRAPH_REASONS.schedule_topology_required
      return PROJECT_SOLAR_GRAPH_REASONS.routing_topology_required
    case 'schedule_topology_required': return PROJECT_SOLAR_GRAPH_REASONS.schedule_topology_required
    case 'complete_routing_required': return PROJECT_SOLAR_GRAPH_REASONS.complete_routing_required
    case 'solar_output_not_current': return PROJECT_SOLAR_GRAPH_REASONS.solar_output_not_current
    case 'project_execution_disabled':
    case 'project_adapter_unavailable':
    case 'project_unavailable': return PROJECT_SOLAR_GRAPH_REASONS.project_unavailable
    case 'graph_commit_cancelled':
    case 'cancelled': return PROJECT_SOLAR_GRAPH_REASONS.cancelled
    case 'context_loading': return PROJECT_SOLAR_GRAPH_REASONS.context_loading
    case 'submitted': return PROJECT_SOLAR_GRAPH_REASONS.submitted
    case 'pending': return PROJECT_SOLAR_GRAPH_REASONS.pending
    case 'succeeded': return PROJECT_SOLAR_GRAPH_REASONS.succeeded
    case 'failed': return PROJECT_SOLAR_GRAPH_REASONS.failed
    case 'unreadable': return PROJECT_SOLAR_GRAPH_REASONS.unreadable
    case 'sip_r13b_outcome_unknown':
    case 'outcome_unknown': return PROJECT_SOLAR_GRAPH_REASONS.outcome_unknown
    case 'sip_r7_aborted':
    case 'aborted': return PROJECT_SOLAR_GRAPH_REASONS.aborted
    default: return PROJECT_SOLAR_GRAPH_REASONS.request_refused
  }
}

export function parseProjectSolarInsertionPoint(text) {
  const fail = () => ({ ok: false, reason: 'insertion_invalid' })
  if (typeof text !== 'string' || text.length > 160) return fail()
  const tokens = text.split(',').map((token) => token.trim())
  if (tokens.length !== 2 && tokens.length !== 3) return fail()
  const point = []
  for (const token of tokens) {
    if (token.length > 48 || !DECIMAL.test(token)) return fail()
    const value = Number(token)
    if (!Number.isFinite(value) || Math.abs(value) > 1e12) return fail()
    point.push(value === 0 ? 0 : value)
  }
  if (point.length === 2) point.push(0)
  return { ok: true, point }
}

export function deriveProjectSolarGraphFormState({ binding, contextView }) {
  let state
  try { state = deriveProjectSettingsState({ binding, contextView }) }
  catch { return { mode: 'refused', reason: 'context_unreadable' } }
  if (state.mode === 'refused') return state
  if (state.mode === 'initialize') return { mode: 'refused', reason: 'graphless' }
  if (!Number.isSafeInteger(state.rev) || state.rev < 0) return { mode: 'refused', reason: 'graph_unreadable' }
  return { mode: 'edit', binding: state.binding, intakeSha256: state.intakeSha256, rev: state.rev }
}

export function panelGroupAngleKey(angleDegrees) {
  if (!Number.isFinite(angleDegrees)) return null
  // Match angle_key(math.radians(panel.angle)), including r_to_d's strict snaps.
  let degrees = (angleDegrees * (Math.PI / 180)) * (180 / Math.PI)
  for (const snap of [360, 270, 180, 90, 0]) {
    if (degrees < snap + 0.001 && degrees > snap - 0.001) { degrees = snap; break }
  }
  degrees %= 360
  if (degrees < 0) degrees += 360
  if (degrees >= 180) degrees -= 180
  // toFixed rounds the exact positive binary value, as Decimal(float) HALF_UP does.
  return degrees.toFixed(1)
}

export function panelHandleValid(handle) {
  return typeof handle === 'string' && /^\s*[+-]?(?:0[xX]_?)?[0-9a-fA-F](?:_?[0-9a-fA-F])*\s*$/.test(handle)
}

function positiveGroupNumber(input, maximum = Infinity) {
  const value = typeof input === 'number' ? input
    : typeof input === 'string' && input.trim() ? Number(input) : NaN
  return Number.isFinite(value) && value > 0 && value <= maximum ? value : null
}

function panelCentreInDrawingUnits(panel, scale) {
  const centre = panel.centre
  if (!Array.isArray(centre) || (centre.length !== 2 && centre.length !== 3)
      || !centre.every(Number.isFinite)) return null
  if (panel.provenance?.created_by !== 'solar-panels-from-drawing' || panel.extra?.centre_units !== 'm') return centre
  if (!Number.isFinite(scale) || scale <= 0) return null
  const drawingCentre = centre.map((value) => value / scale)
  return drawingCentre.every(Number.isFinite) ? drawingCentre : null
}

function panelRectangle(centre, angle, width, height) {
  const radians = (angle % 360) * Math.PI / 180
  const cos = Math.cos(radians), sin = Math.sin(radians)
  const points = [[-1, -1], [1, -1], [1, 1], [-1, 1]].map(([x, y]) => [
    centre[0] + x * width / 2 * cos - y * height / 2 * sin,
    centre[1] + x * width / 2 * sin + y * height / 2 * cos,
  ])
  if (points.some((point) => !point.every(Number.isFinite))) return null
  const extent = Math.max(Math.abs(width * cos) + Math.abs(height * sin),
    Math.abs(width * sin) + Math.abs(height * cos))
  return { points, axes: [[cos, sin], [-sin, cos]], extent }
}

function rectanglesWithinGap(a, b, gap) {
  // Include exact thresholds despite rounding when rotating and projecting edges.
  const inclusiveGap = gap + 1e-9 * Math.max(gap, a.extent, b.extent)
  // Overlapping or touching rectangles have zero separation. Test both rotations,
  // since angles in one rounded bucket can still differ slightly.
  let separated = false
  for (const [x, y] of [...a.axes, ...b.axes]) {
    const left = a.points.map(([px, py]) => px * x + py * y)
    const right = b.points.map(([px, py]) => px * x + py * y)
    const distance = Math.max(Math.min(...right) - Math.max(...left), Math.min(...left) - Math.max(...right))
    if (distance > inclusiveGap) return false
    if (distance > 0) separated = true
  }
  if (!separated) return true
  // For disjoint rectangles the shortest segment joins a vertex to an edge.
  for (const [vertices, edges] of [[a.points, b.points], [b.points, a.points]]) {
    for (const [x, y] of vertices) {
      for (let index = 0; index < 4; index += 1) {
        const [sx, sy] = edges[index], [ex, ey] = edges[(index + 1) % 4]
        const dx = ex - sx, dy = ey - sy
        const length = dx * dx + dy * dy
        const t = length === 0 ? 0 : Math.max(0, Math.min(1, ((x - sx) * dx + (y - sy) * dy) / length))
        if (Math.hypot(x - sx - t * dx, y - sy - t * dy) <= inclusiveGap) return true
      }
    }
  }
  return false
}

function panelIslands(panels, centres, rectangles, gap, measurement) {
  const parents = panels.map((_, index) => index)
  const root = (index) => {
    while (parents[index] !== index) {
      parents[index] = parents[parents[index]]
      index = parents[index]
    }
    return index
  }
  // Any connected pair's centres differ by at most extent + gap on either
  // axis, including the comparison epsilon. Only the nine neighbouring cells
  // can contain a connection. Space is O(n); work is O(n + nearby pairs).
  // Dense cells can still be quadratic, bounded by the existing 4096-panel cap.
  const extent = measurement === 'centers' ? 0 : Math.max(...rectangles.map((rectangle) => rectangle.extent))
  const cellSize = extent + gap + 1e-9 * Math.max(extent, gap)
  const cells = new Map()
  for (let index = 0; index < panels.length; index += 1) {
    const [x, y] = centres[index].map((value) => Math.floor(value / cellSize))
    for (let dx = -1; dx <= 1; dx += 1) {
      for (let dy = -1; dy <= 1; dy += 1) {
        const neighbours = cells.get(`${x + dx},${y + dy}`)
        if (!neighbours) continue
        for (const neighbour of neighbours) {
          const a = root(index), b = root(neighbour)
          if (a !== b) {
            const connected = measurement === 'centers'
              ? Math.hypot(centres[index][0] - centres[neighbour][0],
                centres[index][1] - centres[neighbour][1]) <= gap + 1e-9 * gap
              : rectanglesWithinGap(rectangles[index], rectangles[neighbour], gap)
            if (connected) parents[b] = a
          }
        }
      }
    }
    const key = `${x},${y}`
    if (!cells.has(key)) cells.set(key, [])
    cells.get(key).push(index)
  }
  const islands = new Map()
  for (let index = 0; index < panels.length; index += 1) {
    const key = root(index)
    if (!islands.has(key)) islands.set(key, [])
    islands.get(key).push(panels[index])
  }
  return [...islands.values()]
}

// Optional form values: gap_distance (drawing units), gap_measurement (outlines
// by default, or centers), module_width_along_row,
// module_height_across_row. Graph panels carry centres/angles but no dimensions.
export function proposePanelGroups(graph, numbers) {
  const buckets = new Map()
  let ungrouped = 0
  let invalid_handles = 0
  for (const panel of graph?.panels ?? []) {
    if (panel?.frame_ref !== null || typeof panel.id !== 'string') continue
    if (!panelHandleValid(panel.provenance?.source_handle)) { invalid_handles += 1; continue }
    const key = panelGroupAngleKey(panel.angle)
    if (key === null) continue
    ungrouped += 1
    if (!buckets.has(key)) buckets.set(key, [])
    buckets.get(key).push(panel)
  }
  const result = (refused) => ({ proposals: [], singletons: 0, ungrouped, invalid_handles, refused })
  const gapInput = numbers?.gap_distance
  const hasGap = gapInput != null && !(typeof gapInput === 'string' && !gapInput.trim())
  const measurement = numbers?.gap_measurement ?? 'outlines'
  if (hasGap && !['outlines', 'centers'].includes(measurement)) return result('group_gap_measurement_invalid')
  const gap = hasGap ? positiveGroupNumber(gapInput) : null
  if (hasGap && gap === null) return result('group_gap_invalid')
  const width = hasGap ? positiveGroupNumber(numbers?.module_width_along_row, 1e6) : null
  const height = hasGap ? positiveGroupNumber(numbers?.module_height_across_row, 1e6) : null
  if (hasGap && (width === null || height === null)) return result('group_numbers_invalid')
  const scale = hasGap ? graph?.project?.units?.meters_per_unit : undefined
  let singletons = 0
  const proposals = []
  const seenHandles = new Set()
  let ambiguous = false
  for (const [key, panels] of [...buckets].sort(([a], [b]) => Number(a) - Number(b))) {
    let islands = [panels]
    if (hasGap) panels.sort((a, b) => a.id < b.id ? -1 : a.id > b.id ? 1 : 0)
    if (hasGap && panels.length <= 4096) {
      const centres = panels.map((panel) => panelCentreInDrawingUnits(panel, scale))
      if (centres.includes(null)) return result('group_geometry_invalid')
      const rectangles = panels.map((panel, index) => panelRectangle(centres[index], panel.angle, width, height))
      if (rectangles.includes(null)) return result('group_geometry_invalid')
      islands = panelIslands(panels, centres, rectangles, gap, measurement)
    }
    for (const island of islands) {
      if (island.length === 1) { singletons += 1; continue }
      for (const panel of island) {
        const handle = panel.provenance.source_handle.toUpperCase()
        if (seenHandles.has(handle)) ambiguous = true
        seenHandles.add(handle)
      }
      proposals.push({ key: hasGap ? `${key}:${island[0].id}` : key, angle_key: key,
        panel_refs: island.map((panel) => panel.id).sort(), count: island.length })
    }
  }
  const refused = proposals.length > 128 ? 'too_many_groups'
    : proposals.some((proposal) => proposal.count > 4096) ? 'group_too_large'
      : ambiguous ? 'ambiguous_panel_handle' : null
  return { proposals, singletons, ungrouped, invalid_handles, refused }
}

export function validatePanelGroups(graph, groups, numbers) {
  const fail = (reason) => ({ ok: false, reason })
  const { proposals, refused } = proposePanelGroups(graph, numbers)
  if (refused) return fail(refused)
  if (!proposals.length) return fail('no_panel_groups')
  if (!Array.isArray(groups) || groups.length !== proposals.length
      || proposals.some((proposal, index) => groups[index]?.key !== proposal.key)) return fail('panel_groups_stale')
  const names = new Set((graph?.frames ?? []).map((frame) => foldGroupName(frame.name ?? '')))
  const named = []
  for (const group of groups) {
    const name = typeof group.name === 'string' ? group.name.trim() : ''
    if (!name || [...name].length > 255 || name.includes('[')) return fail('group_name_invalid')
    const folded = foldGroupName(name)
    if (names.has(folded)) return fail('group_name_collision')
    names.add(folded)
    named.push(name)
  }
  const parsed = {}
  for (const key of ['module_width_along_row', 'module_height_across_row', 'alignment_tolerance']) {
    const text = numbers?.[key]
    const value = typeof text === 'string' && text.trim() ? Number(text) : NaN
    if (!Number.isFinite(value) || value <= 0 || value > 1e6) return fail('group_numbers_invalid')
    parsed[key] = value
  }
  return { ok: true, value: proposals.map((proposal, index) => ({ name: named[index],
    panel_refs: proposal.panel_refs, ...parsed })) }
}

function foldGroupName(name) {
  // Expand Unicode case variants (including sharp s, ligatures and final sigma).
  // Dotless i has no casefold mapping and must remain distinct from ASCII i.
  return name.replace(/[^\u0131]+/gu, (text) => text.toUpperCase().toLowerCase()).replace(/ß/g, 'ss')
}

function validPanelGroupDiscovery(value) {
  return value && Object.keys(value).length === 3 && ['Roof', 'Ground'].includes(value.InstallationDesign)
    && ['BranchMaxOffset', 'AlignmentTolerance'].every((key) => typeof value[key] === 'number'
      && Number.isFinite(value[key]) && value[key] > 0 && value[key] <= 1e6)
}

export function validatePanelGroupDiscovery(graph, numbers) {
  const value = { InstallationDesign: graph?.project?.installation_design }
  for (const key of ['BranchMaxOffset', 'AlignmentTolerance']) {
    const raw = numbers?.[key]
    value[key] = typeof raw === 'string' && DECIMAL.test(raw.trim()) ? Number(raw.trim()) : raw
  }
  return validPanelGroupDiscovery(value) ? { ok: true, value } : { ok: false, reason: 'group_discovery_invalid' }
}

export function buildProjectSolarGraphRequest({ tool, binding, state, currentState, insertionPointText, groups, discover,
  catalogDigest, idempotencyKey, geometryOnly = false, savedAisleLayer = '' }) {
  const fail = (reason) => ({ ok: false, reason })
  try {
    state = state == null ? state : { mode: state.mode, reason: state.reason, binding: state.binding,
      rev: state.rev, intakeSha256: state.intakeSha256 }
    currentState = currentState == null ? currentState : { mode: currentState.mode, reason: currentState.reason,
      binding: currentState.binding, rev: currentState.rev, intakeSha256: currentState.intakeSha256 }
  } catch { return fail('request_invalid') }
  let exact
  try { exact = createSolarDrawingBinding(binding) } catch { return fail('binding_invalid') }
  if (!PROJECT_SOLAR_GRAPH_TOOLS.includes(tool)) return fail('tool_unsupported')
  if (typeof geometryOnly !== 'boolean' || geometryOnly && tool !== 'solar-panel-groups') return fail('request_invalid')
  for (const value of [state, currentState]) {
    if (value?.mode === 'refused') return fail(value.reason)
    if (!sameSolarDrawingBinding(exact, value?.binding)) return fail('scope_stale')
    if (value.mode !== 'edit' || !Number.isSafeInteger(value.rev) || value.rev < 0
        || typeof value.intakeSha256 !== 'string' || !HEX.test(value.intakeSha256)) return fail('request_invalid')
  }
  if (state.intakeSha256 !== currentState.intakeSha256) return fail('scope_stale')
  if (state.rev !== currentState.rev) return fail('stale_graph_revision')
  if (typeof catalogDigest !== 'string' || !DIGEST.test(catalogDigest)) return fail('catalog_digest_required')
  if (typeof idempotencyKey !== 'string' || !idempotencyKey.trim()
      || new TextEncoder().encode(idempotencyKey).byteLength > 256 || CAPABILITY.test(idempotencyKey)) {
    return fail('idempotency_key_required')
  }
  const params = { drawing_id: exact.drawing_id, expected_rev: state.rev }
  if (tool === 'solar-panel-groups') {
    if (geometryOnly) params.geometry_only = true
    if (discover !== undefined) {
      if (groups !== undefined || !validPanelGroupDiscovery(discover)) return fail('request_invalid')
      params.discover = { BranchMaxOffset: discover.BranchMaxOffset,
        AlignmentTolerance: discover.AlignmentTolerance, InstallationDesign: discover.InstallationDesign }
    } else {
      if (!Array.isArray(groups) || !groups.length || groups.length > 128) return fail('request_invalid')
      params.groups = groups
    }
  } else if (discover !== undefined) return fail('request_invalid')
  if (tool === 'solar-schedule') {
    const parsed = parseProjectSolarInsertionPoint(insertionPointText)
    if (!parsed.ok) return parsed
    params.insertion_point = parsed.point
  } else if (insertionPointText !== undefined && insertionPointText !== '') return fail('request_invalid')
  if (typeof savedAisleLayer !== 'string' || [...savedAisleLayer].length > 128
      || (savedAisleLayer && tool !== 'solar-homeruns')) return fail('request_invalid')
  if (savedAisleLayer) params.saved_aisle_layer = savedAisleLayer
  return { ok: true, request: { tool, params, catalogDigest, idempotencyKey } }
}

function previewField(value, key) {
  if (value == null) return undefined
  if (typeof value !== 'object' || ![Object.prototype, null].includes(Object.getPrototypeOf(value))) {
    throw new TypeError('Invalid preview record')
  }
  const descriptor = Object.getOwnPropertyDescriptor(value, key)
  if (!descriptor) return undefined
  if (!Object.hasOwn(descriptor, 'value')) throw new TypeError('Invalid preview field')
  return descriptor.value
}

function previewList(value, limit) {
  if (!Array.isArray(value) || value.length > limit) throw new TypeError('Invalid preview list')
  const copy = []
  for (let index = 0; index < value.length; index += 1) {
    const descriptor = Object.getOwnPropertyDescriptor(value, String(index))
    if (!descriptor || !Object.hasOwn(descriptor, 'value')) throw new TypeError('Invalid preview item')
    copy.push(descriptor.value)
  }
  return copy
}

function affectedHomerunLeads(tool, status, error) {
  const reason = previewField(error, 'reason_code')
  const schedule = tool === 'solar-schedule' && boundedCode(reason)?.toLowerCase() === 'complete_routing_required'
  const manual = tool === 'solar-homeruns' && reason === 'JOINT_ROUTING_INFEASIBLE'
  if (status !== 409 || (!schedule && !manual)) return null
  const limit = schedule ? 8192 : 64
  const value = previewField(error, 'affected_leads')
  if (!Array.isArray(value) || value.length === 0 || value.length > limit) return null
  const leads = previewList(value, limit)
  return leads.every((lead) => {
    if (typeof lead !== 'string' || lead.length > 50 || lead[36] !== '/') return false
    return validUuid(lead.slice(0, 36)) && ['start homerun', 'end homerun'].includes(lead.slice(37))
  }) && new Set(leads).size === leads.length ? leads : null
}

export function exactProjectSolarGraphPreview(input) {
  try {
    const { tool, catalogDigest, outcome } = input
    const fail = (reasonCode = null) => ({ accepted: false, reasonCode })
    if (previewField(outcome, 'ok') !== true) {
      const submission = feedbackSubmission(outcome)
      const codes = [submission?.reason, submission?.reason_code, submission?.reasonCode,
        submission?.error?.reason_code, submission?.envelope?.reason_code,
        submission?.envelope?.error?.reason_code]
      if (codes.some((code) => typeof code === 'string' && code.toLowerCase() === 'sip_r4_worker_unavailable')) {
        return fail(readProjectSolarWorkerRefusal(submission))
      }
      return fail(boundedCode(submission?.envelope?.error?.reason_code) ?? boundedCode(submission?.reason))
    }
    const families = previewField(previewField(outcome, 'data'), 'families')
    if (!PROJECT_SOLAR_GRAPH_TOOLS.includes(tool) || typeof catalogDigest !== 'string' || !DIGEST.test(catalogDigest)
        || !Array.isArray(families) || families.length > 64) return fail()
    const rows = []
    let total = 0
    for (const family of previewList(families, 64)) {
      const capabilities = previewList(previewField(family, 'capabilities'), 1024)
      total += capabilities.length
      if (total > 1024) return fail()
      for (const row of capabilities) if (previewField(row, 'name') === tool) rows.push(row)
    }
    if (!rows.length) return fail()
    let accepted = true
    let affectedLeads = null
    const codes = new Set()
    for (const row of rows) {
      const view = previewField(row, 'availability')
      const admission = previewField(view, 'admission')
      const error = previewField(admission, 'error')
      const rawListed = previewField(view, 'refusal_reasons')
      const listed = Array.isArray(rawListed) ? previewList(rawListed, 1024) : null
      const ready = previewField(row, 'catalog_digest') === catalogDigest && previewField(view, 'admission_checked') === true
        && previewField(admission, 'status_code') === 200 && error === null
        && ['entitled', 'engine_ready', 'implemented', 'input_ready', 'runnable'].every((key) => previewField(view, key) === true)
        && listed !== null && listed.length === 0
      if (!ready) accepted = false
      const admissionCode = boundedCode(previewField(error, 'reason_code'))
      if (rows.length === 1 && previewField(row, 'catalog_digest') === catalogDigest
          && previewField(view, 'admission_checked') === true && previewField(view, 'runnable') === false) {
        affectedLeads = affectedHomerunLeads(tool, previewField(admission, 'status_code'), error)
      }
      if (admissionCode) codes.add(admissionCode)
      else if (listed) {
        for (const value of listed) {
          const code = boundedCode(value)
          if (code) codes.add(code)
        }
      }
      // A worker denial must agree with every reported reason, including the list
      // accompanying an admission error. Other catalog refusal precedence is unchanged.
      if (admissionCode?.toLowerCase() === 'sip_r4_worker_unavailable'
          || (Array.isArray(listed) && listed.some((code) =>
            typeof code === 'string' && code.toLowerCase() === 'sip_r4_worker_unavailable'))) {
        if (!Array.isArray(listed) || listed.length > 1024 || listed.some((code) =>
          !boundedCode(code) || code.toLowerCase() !== 'sip_r4_worker_unavailable')
          || (admissionCode && admissionCode.toLowerCase() !== 'sip_r4_worker_unavailable')) return fail()
        if (!readProjectSolarWorkerRefusal({ ok: false, status: 503, reason: 'sip_r4_worker_unavailable', error })) return fail()
        const outerReason = previewField(outcome, 'reason')
        if (outerReason != null && (typeof outerReason !== 'string'
            || outerReason.toLowerCase() !== 'sip_r4_worker_unavailable')) return fail()
        codes.delete(admissionCode)
        for (const code of listed) codes.delete(code)
        codes.add('sip_r4_worker_unavailable')
      }
    }
    if (accepted) return { accepted: true, reasonCode: null }
    if (!codes.size) {
      const code = boundedCode(previewField(outcome, 'reason'))
      if (code) codes.add(code)
    }
    const refusal = fail(codes.size === 1 ? [...codes][0] : null)
    return affectedLeads ? { ...refusal, affectedLeads } : refusal
  } catch { return { accepted: false, reasonCode: null } }
}

function refusalText(code, tool) {
  switch (code?.toLowerCase()) {
    case 'saved_aisle_layer_empty':
      return tool === 'solar-homeruns'
        ? 'The selected layer has no saved aisle centerlines.' : PROJECT_SOLAR_GRAPH_REASONS.request_refused
    case 'invalid_saved_aisle_geometry':
      return tool === 'solar-homeruns'
        ? 'Use straight, open aisle centerlines on the selected layer.' : PROJECT_SOLAR_GRAPH_REASONS.request_refused
    case 'submitted':
    case 'pending':
    case 'succeeded':
    case 'context_loading': return PROJECT_SOLAR_GRAPH_REASONS.request_refused
    default: return projectSolarGraphReason(code ?? 'request_refused', tool)
  }
}

// Read only the feedback projection. Accessors in these fields cannot manufacture
// a definite refusal (or run while we decide whether a response is uncertain).
function feedbackSubmission(value, depth = 0) {
  if (value == null) return value
  if (depth > 2 || typeof value !== 'object' ||
      ![Object.prototype, null].includes(Object.getPrototypeOf(value))) throw new TypeError('Invalid submission')
  const copy = {}
  for (const key of ['ok', 'status', 'status_code', 'state', 'reason', 'reason_code', 'reasonCode', 'job_id', 'jobId',
    'output_version_id', 'outputVersionId', 'result', 'job', 'data', 'envelope', 'error', 'affected_leads']) {
    const descriptor = Object.getOwnPropertyDescriptor(value, key)
    if (!descriptor) continue
    if (!Object.hasOwn(descriptor, 'value')) throw new TypeError('Invalid submission field')
    copy[key] = ['data', 'envelope', 'error'].includes(key)
      ? feedbackSubmission(descriptor.value, depth + 1) : descriptor.value
  }
  return copy
}

export function projectSolarGraphFeedback(input) {
  try {
    const { tool, completion } = input
    const submission = input.submission === undefined ? undefined : feedbackSubmission(input.submission)
    const result = (state, reasonCode = null, jobId = null, outputVersionId = null) => ({ state, reasonCode,
      text: state === 'refused' || (state === 'failed' && reasonCode !== null) ? refusalText(reasonCode, tool)
        : projectSolarGraphReason(state === 'stale' ? 'scope_stale' : state, tool), jobId, outputVersionId })
    if ((submission !== undefined) === (completion !== undefined)) return result('outcome_unknown')
    if (submission !== undefined) {
      const workerReason = readProjectSolarWorkerRefusal(submission)
      // Preview denials already use a synthetic 409; apply the same guarded
      // reason agreement without changing catalog readiness or admission.
      const previewWorkerReason = submission?.status === 409
        ? readProjectSolarWorkerRefusal({ ...submission, status: 503 }) : null
      if (workerReason || previewWorkerReason) return { ...result('refused', 'sip_r4_worker_unavailable'),
        text: projectSolarWorkerRefusal(tool).message }
      if (submission?.ok === true && submission.status === 202 && submission.data?.status === 'submitted'
          && validUuid(submission.data.job_id) && submission.reason == null && submission.error == null
          && submission.envelope?.error == null && submission.data.error == null) {
        return result('submitted', null, submission.data.job_id)
      }
      if (submission?.ok === false) {
        const code = boundedCode(submission.envelope?.error?.reason_code) ?? boundedCode(submission.reason)
        const lower = code?.toLowerCase()
        if (lower === 'sip_r13b_run_in_progress') return result('refused', code)
        if (lower === 'sip_r13b_outcome_unknown' || lower === 'outcome_unknown'
            || lower === 'sip_r7_transport_failed' || lower === 'sip_r7_timeout'
            || lower === 'sip_r7_response_invalid' || (!code && submission.status == null)
            || (submission.status != null && (!Number.isInteger(submission.status) || submission.status >= 500))) {
          return result('outcome_unknown', lower === 'sip_r13b_outcome_unknown' ? code : null)
        }
        if ((submission.status >= 400 && submission.status < 500) || (submission.status == null && code)) {
          const feedback = result('refused', code)
          const leads = submission.reason == null || submission.reason === code
            ? affectedHomerunLeads(tool, submission.status, submission.envelope?.error) : null
          if (!leads) return feedback
          const message = tool === 'solar-schedule' ? 'Check these homerun leads.' : 'Route these homerun leads manually.'
          return { ...feedback, text: `${message} ${leads.join(', ')}` }
        }
      }
      return result('outcome_unknown')
    }
    if (!completion || !validUuid(completion.jobId)) return result('outcome_unknown')
    const { state, jobId } = completion
    const code = boundedCode(completion.reasonCode)
    if (state === 'succeeded') {
      if (!validUuid(completion.outputVersionId) || completion.reasonCode != null) return result('outcome_unknown', null, jobId)
      return result('succeeded', null, jobId, completion.outputVersionId)
    }
    if (completion.outputVersionId != null) return result('outcome_unknown', null, jobId)
    switch (state) {
      case 'pending': return code ? result('outcome_unknown', null, jobId) : result('pending', null, jobId)
      case 'refused': return result('refused', code, jobId)
      case 'failed': return result('failed', code, jobId)
      case 'unreadable': return result('unreadable', null, jobId)
      case 'outcome_unknown': return result('outcome_unknown', null, jobId)
      case 'aborted': return result('aborted', null, jobId)
      case 'stale': return result('stale', null, jobId)
      default: return result('outcome_unknown', null, jobId)
    }
  } catch {
    return { state: 'outcome_unknown', reasonCode: null, text: PROJECT_SOLAR_GRAPH_REASONS.outcome_unknown,
      jobId: null, outputVersionId: null }
  }
}
