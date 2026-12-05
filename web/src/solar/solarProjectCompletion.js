import { SOLAR_REFUSAL_REASONS } from '../lib/ribbonClusters.js'
import { SOLAR_SIZING_RUN_REASONS } from './solarSizingRunReasons.js'

export const PROJECT_SOLAR_RUN_REASONS = Object.freeze({
  unreadable_output: 'This Solar run finished, but its output could not be read.',
  outcome_unknown: 'The Solar run outcome is unknown. Check its job before submitting again.',
  run_in_progress: 'A Solar run is already in progress for this drawing version.',
  request_invalid: 'This Solar run request could not be prepared.',
  store_unavailable_code: 'SIP_R1_STORE_UNAVAILABLE',
  store_unavailable: 'Solar storage was briefly unavailable. The server may still finish this step, so check the job before trying again.',
})

export const PROJECT_SOLAR_STORE_UNAVAILABLE = PROJECT_SOLAR_RUN_REASONS.store_unavailable_code
export const PROJECT_SOLAR_STORE_UNAVAILABLE_MESSAGE = PROJECT_SOLAR_RUN_REASONS.store_unavailable

const UUID = new RegExp('^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
const CODE = new RegExp('^[A-Za-z][A-Za-z0-9_]{0,127}$')
const TOOL = new RegExp('^[a-z0-9][a-z0-9-]{0,127}$')
const uuid = (value) => typeof value === 'string' && UUID.test(value)
const assert = (value) => { if (!value) throw new TypeError('Invalid job record') }
function field(record, key, required = true) {
  assert(record !== null && typeof record === 'object' &&
    [Object.prototype, null].includes(Object.getPrototypeOf(record)))
  const descriptor = Object.getOwnPropertyDescriptor(record, key)
  if (!descriptor) { assert(!required); return undefined }
  assert(Object.hasOwn(descriptor, 'value'))
  return descriptor.value
}
function record(value) {
  assert(value !== null && typeof value === 'object' &&
    [Object.prototype, null].includes(Object.getPrototypeOf(value)))
  return value
}
const present = (value, key) => !!Object.getOwnPropertyDescriptor(value, key)
export function readProjectSolarStoreUnavailable(value) {
  try {
    if (field(value, 'ok') !== false || field(value, 'status') !== 503) return false
    const envelope = field(value, 'envelope')
    const error = field(envelope, 'error', false)
    const reason = error == null ? field(envelope, 'reason_code') : field(error, 'reason_code')
    return reason === PROJECT_SOLAR_STORE_UNAVAILABLE
  } catch { return false }
}

const completion = (state, jobId, outputVersionId = null, reasonCode = null, message = null) =>
  Object.freeze({ state, jobId, outputVersionId, reasonCode, message })

const WORKER_REASON = 'sip_r4_worker_unavailable'
const WORKER_LABELS = Object.freeze({
  'solar-panels-from-drawing': 'Import panels from drawing',
  'solar-panel-groups': 'Panel groups',
  'solar-homeruns': 'Homeruns',
  'solar-feeders': 'Feeders',
  'solar-schedule': 'Schedule',
  'solar-settings': 'Solar settings',
  'solar-size-strings': 'String sizing',
  'solar-combiners': 'Combiners',
  'solar-string-add': 'Add string',
  'solar-assign-equipment': 'Assign equipment',
  'solar-string-multi-add': 'Add multiple strings',
  'solar-string-conductors': 'String conductors',
  'solar-correct-string': 'Correct string',
  'solar-solve-proposal': 'Solve proposal',
  'solar-commit-solve': 'Apply solve proposal',
})
const WORKER_GRAPH_TOOLS = new Set(['solar-panels-from-drawing', 'solar-panel-groups',
  'solar-homeruns', 'solar-feeders', 'solar-schedule'])

// Only a received initial admission refusal can establish that no job was started.
// Inspect own data descriptors only; wire prose and arbitrary payload fields stay private.
export function readProjectSolarWorkerRefusal(submission) {
  try {
    assert(field(submission, 'ok') === false && field(submission, 'status') === 503)
    const reasons = []
    const inspect = (value, envelope = false) => {
      record(value)
      const ok = field(value, 'ok', false)
      assert(ok === undefined || ok === false)
      for (const key of ['job_id', 'jobId', 'output_version_id', 'outputVersionId', 'data', 'result', 'job', 'state']) {
        assert(field(value, key, false) == null)
      }
      const statusCode = field(value, 'status_code', false)
      assert(statusCode == null || statusCode === 503)
      if (envelope) assert(field(value, 'status', false) == null)
      for (const key of ['reason', 'reason_code', 'reasonCode']) {
        if (present(value, key)) {
          const code = field(value, key)
          assert(typeof code === 'string' && CODE.test(code) && code.toLowerCase() === WORKER_REASON)
          reasons.push(code)
        }
      }
      const error = field(value, 'error', false)
      if (error != null) {
        record(error)
        for (const key of ['reason', 'reason_code', 'reasonCode']) {
          if (present(error, key)) {
            const code = field(error, key)
            assert(typeof code === 'string' && CODE.test(code) && code.toLowerCase() === WORKER_REASON)
            reasons.push(code)
          }
        }
      }
    }
    inspect(submission)
    const envelope = field(submission, 'envelope', false)
    if (envelope != null) inspect(envelope, true)
    assert(reasons.length > 0)
    return WORKER_REASON
  } catch { return null }
}

export function projectSolarWorkerRefusal(tool) {
  if (typeof tool !== 'string' || !Object.hasOwn(WORKER_LABELS, tool)) return projectSolarRunFailure(null)
  const next = WORKER_GRAPH_TOOLS.has(tool) ? ' Try again later: Refresh preview, then Review & run.'
    : ' Try again later.'
  return Object.freeze({ reasonCode: WORKER_REASON,
    message: `No worker was available to start ${WORKER_LABELS[tool]}.${next}` })
}

const panelRef = (value) => typeof value === 'string' && value.length > 0 &&
  value.length <= 256 && !/lco1\.[0-9a-f]{64}/.test(value)

function denseArray(value, length) {
  assert(Array.isArray(value) && value.length === length && Reflect.ownKeys(value).length === length + 1)
}

function arrayData(array, index) {
  const descriptor = Object.getOwnPropertyDescriptor(array, String(index))
  assert(descriptor && Object.hasOwn(descriptor, 'value'))
  return descriptor.value
}

function readTerminalMembership(membership, summary) {
  record(membership)
  assert(Reflect.ownKeys(membership).length === 3)
  const graphRevision = field(membership, 'graph_revision')
  const graphSha256 = field(membership, 'graph_sha256')
  const groups = field(membership, 'groups')
  assert(Number.isSafeInteger(graphRevision) && graphRevision >= 0 && graphRevision <= 2147483647)
  assert(typeof graphSha256 === 'string' && /^[0-9a-f]{64}$/.test(graphSha256))
  assert(summary.length > 0 && summary.reduce((total, row) => total + row.panel_count, 0) <= 1_000_000)
  denseArray(groups, summary.length)
  const seen = new Set()
  const orderedGroups = summary.map(({ panel_count }, index) => {
    const string = arrayData(groups, index)
    denseArray(string, panel_count)
    const refs = []
    for (let panel = 0; panel < panel_count; panel += 1) {
      const ref = arrayData(string, panel)
      assert(panelRef(ref) && !seen.has(ref))
      seen.add(ref)
      refs.push(ref)
    }
    return Object.freeze(refs)
  })
  return Object.freeze({ graphRevision, graphSha256, groups: Object.freeze(orderedGroups) })
}

// Project proposals expose the review projection and verified panel order.
export function readSolarSolveProposal(result, jobId) {
  assert(uuid(jobId) && field(result, 'schema') === 'leaf.solar-solve-proposal.v1')
  const candidateSha256 = field(result, 'candidate_sha256')
  const frameId = field(result, 'frame_id')
  const phase = field(result, 'phase')
  assert(typeof candidateSha256 === 'string' && /^[0-9a-f]{64}$/.test(candidateSha256))
  assert(typeof frameId === 'string' && frameId.trim() && frameId.length <= 256 && !/lco1\.[0-9a-f]{64}/.test(frameId))
  assert(['initial', 'background'].includes(phase))
  const strings = field(result, 'candidate_summary')
  assert(Array.isArray(strings) && strings.length <= 4096)
  denseArray(strings, strings.length)
  const rows = []
  for (let index = 0; index < strings.length; index += 1) {
    const row = arrayData(strings, index)
    const panelCount = field(row, 'panel_count')
    const endpoints = field(row, 'endpoints')
    assert(Number.isSafeInteger(panelCount) && panelCount > 0 && Array.isArray(endpoints) && endpoints.length === 2)
    const copied = []
    for (let endpoint = 0; endpoint < 2; endpoint += 1) {
      const ref = arrayData(endpoints, endpoint)
      assert(panelRef(ref))
      copied.push(ref)
    }
    rows.push(Object.freeze({ panel_count: panelCount, endpoints: Object.freeze(copied) }))
  }
  const proposal = { ...completion('proposal', jobId), candidateSha256, frameId, phase,
    summary: Object.freeze(rows) }
  if (present(result, 'terminal_frame_membership')) {
    proposal.terminalMembership = readTerminalMembership(field(result, 'terminal_frame_membership'), rows)
  }
  return Object.freeze(proposal)
}

export function projectSolarRunFailure(code) {
  if (typeof code !== 'string' || !CODE.test(code)) {
    return Object.freeze({ reasonCode: null, message: SOLAR_REFUSAL_REASONS.unlisted })
  }
  const key = code.toLowerCase()
  switch (key) {
    case 'cold_voltage_failed': return Object.freeze({ reasonCode: key, message: SOLAR_SIZING_RUN_REASONS.cold_voltage })
    case 'cloud_auth_missing': return Object.freeze({ reasonCode: key, message: SOLAR_SIZING_RUN_REASONS.grant_missing })
    case 'cloud_tenant_unauthorized': return Object.freeze({ reasonCode: key, message: SOLAR_SIZING_RUN_REASONS.grant_scope })
    case 'cloud_upstream_failure': return Object.freeze({ reasonCode: key, message: SOLAR_SIZING_RUN_REASONS.cloud_unavailable })
    case 'cloud_response_invalid': return Object.freeze({ reasonCode: key, message: SOLAR_SIZING_RUN_REASONS.cloud_response_invalid })
    case 'cloud_request_invalid': return Object.freeze({ reasonCode: key, message: SOLAR_SIZING_RUN_REASONS.request_invalid })
    case 'cloud_request_rejected': return Object.freeze({ reasonCode: key, message: 'The solver rejected this request. Review the solve inputs (panel group and string sizing) before submitting again.' })
    case 'invalid_pvcase_convert_request': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_pvcase_convert_request })
    case 'invalid_pvcase_solve_request': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_pvcase_solve_request })
    case 'invalid_pvcase_export_request': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_pvcase_export_request })
    case 'pvcase_empty_target_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvcase_empty_target_required })
    case 'pvcase_conversion_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvcase_conversion_required })
    case 'pvcase_solve_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvcase_solve_required })
    case 'pvcase_target_in_use': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvcase_target_in_use })
    case 'pvcase_source_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvcase_source_required })
    case 'pvcase_source_unavailable': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvcase_source_unavailable })
    case 'pvg_invalid_json': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_invalid_json })
    case 'pvg_input_bytes_exceeded': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_input_bytes_exceeded })
    case 'pvg_envelope_fields': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_envelope_fields })
    case 'pvg_envelope_schema': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_envelope_schema })
    case 'pvg_invalid_intake': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_invalid_intake })
    case 'pvg_list_limit': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_list_limit })
    case 'pvg_depth_limit': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_depth_limit })
    case 'pvg_node_limit': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_node_limit })
    case 'pvg_byte_limit': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_byte_limit })
    case 'pvg_matrix_limit': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_matrix_limit })
    case 'pvg_geometry_range': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_geometry_range })
    case 'pvg_invalid_source': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_invalid_source })
    case 'pvg_invalid_target': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_invalid_target })
    case 'pvg_target_context': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_target_context })
    case 'pvg_target_not_empty': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_target_not_empty })
    case 'pvg_no_panel_groups': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_no_panel_groups })
    case 'pvg_no_usable_panels': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_no_usable_panels })
    case 'pvg_invalid_result': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.pvg_invalid_result })
    case 'frame_membership_mismatch': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.frame_membership_mismatch })
    case 'matrix_cell_mismatch': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.matrix_cell_mismatch })
    case 'frame_sequence_mismatch': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.frame_sequence_mismatch })
    case 'matrix_input_mismatch': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.matrix_input_mismatch })
    case 'entitlement_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.entitlement_required })
    case 'entitlement_policy_unavailable': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.entitlement_policy_unavailable })
    case 'broker_adapter_unavailable': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.broker_adapter_unavailable })
    case 'drawing_context_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.drawing_context_required })
    case 'invalid_drawing_context': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_drawing_context })
    case 'persisted_graph_unavailable': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.persisted_graph_unavailable })
    case 'graph_seed_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.graph_seed_required })
    case 'not_current_head': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.not_current_head })
    case 'seed_project_scope_unsupported': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.seed_project_scope_unsupported })
    case 'invalid_seed_request': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_seed_request })
    case 'graph_already_embedded': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.graph_already_embedded })
    case 'unresolved_units': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.unresolved_units })
    case 'strings_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.strings_required })
    case 'valid_settings_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.valid_settings_required })
    case 'project_name_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.project_name_required })
    case 'project_zip_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.project_zip_required })
    case 'invalid_project_zip': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_project_zip })
    case 'invalid_project_coordinates': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_project_coordinates })
    case 'project_units_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.project_units_required })
    case 'sizing_confirmation_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.sizing_confirmation_required })
    case 'sized_panel_groups_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.sized_panel_groups_required })
    case 'valid_strings_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.valid_strings_required })
    case 'equipment_assignment_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.equipment_assignment_required })
    case 'complete_routing_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.complete_routing_required })
    case 'licensed_graph_commit_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.licensed_graph_commit_required })
    case 'module_power_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.module_power_required })
    case 'roof_installation_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.roof_installation_required })
    case 'routing_topology_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.routing_topology_required })
    case 'inverter_assignment_mismatch': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.inverter_assignment_mismatch })
    case 'degenerate_route': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.degenerate_route })
    case 'invalid_route_point': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.invalid_route_point })
    case 'proposal_job_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.proposal_job_required })
    case 'frames_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.frames_required })
    case 'panels_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.panels_required })
    case 'electrical_zones_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.electrical_zones_required })
    case 'panels_already_present': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.panels_already_present })
    case 'panel_layer_filter_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.panel_layer_filter_required })
    case 'branch_graph_not_empty': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.branch_graph_not_empty })
    case 'rooftop_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.rooftop_required })
    case 'drawing_units_unsupported': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.drawing_units_unsupported })
    case 'guardrails_sizing_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.guardrails_sizing_required })
    case 'guardrails_sizing_ambiguous': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.guardrails_sizing_ambiguous })
    case 'guardrails_project_coordinates_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.guardrails_project_coordinates_required })
    case 'guardrails_mixed_inverters': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.guardrails_mixed_inverters })
    case 'guardrails_input_unsupported': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.guardrails_input_unsupported })
    case 'electrical_zones_unsupported': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.electrical_zones_unsupported })
    case 'unassigned_strings_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.unassigned_strings_required })
    case 'string_collectors_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.string_collectors_required })
    case 'schedules_input_unsupported': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.schedules_input_unsupported })
    case 'schedules_kernel_refused': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.schedules_kernel_refused })
    case 'schedules_mapping_failed': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.schedules_mapping_failed })
    case 'schedules_optimizers_unsupported': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.schedules_optimizers_unsupported })
    case 'schedules_zone_sizing_unsupported': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.schedules_zone_sizing_unsupported })
    case 'solar_output_not_current': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.solar_output_not_current })
    case 'ground_installation_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.ground_installation_required })
    case 'ground_conversion_in_use': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.ground_conversion_in_use })
    case 'ground_physical_state_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.ground_physical_state_required })
    case 'ground_tracker_rows_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.ground_tracker_rows_required })
    case 'ground_units_mismatch': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.ground_units_mismatch })
    case 'ground_layout_invalid': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.ground_layout_invalid })
    case 'ground_layout_too_large': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.ground_layout_too_large })
    case 'project_execution_disabled': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.project_execution_disabled })
    case 'project_adapter_unavailable': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.project_adapter_unavailable })
    case 'project_request_required': return Object.freeze({ reasonCode: key, message: SOLAR_REFUSAL_REASONS.project_request_required })
    case 'solve_proposal_stale':
    case 'solve_proposal_not_succeeded':
    case 'solve_proposal_not_found':
    case 'solve_proposal_manifest_mismatch':
    case 'solve_proposal_evidence_invalid':
    case 'solve_proposal_required':
    case 'solve_proposal_invalid':
    case 'invalid_solve_candidate':
    case 'stale_solve_result': return Object.freeze({ reasonCode: key, message: 'The server refused this proposal. Run the solve again.' })
    default: return Object.freeze({ reasonCode: null, message: SOLAR_REFUSAL_REASONS.unlisted })
  }
}

function splitSolveFailureMessage(error) {
  try {
    const progress = field(error, 'solve_progress', false)
    if (progress == null) return null
    const status = field(progress, 'status')
    const completed = field(progress, 'completed_pieces')
    const total = field(progress, 'total_pieces')
    if (!Number.isSafeInteger(total) || total < 1 || total > 64 ||
        !Number.isSafeInteger(completed) || completed < 0 || completed > total) return null
    const phase = field(progress, 'phase', false)
    let detail
    if (phase === 'assembly' && status === 'partial' && completed === total) {
      detail = `Solve could not assemble a proposal from the ${total} completed pieces.`
    } else if (phase === undefined && completed < total &&
        field(progress, 'failed_piece_index', false) === completed &&
        status === (completed === 0 ? 'incomplete' : 'partial')) {
      detail = completed === 0 ? 'Solve stopped before any pieces finished.'
        : `Solve stopped after ${completed} of ${total} pieces.`
    }
    return detail ? `${detail} The drawing keeps the last saved strings.` : null
  } catch {
    return null
  }
}

export function readProjectSolarCompletion(options = {}) {
  let job, binding, jobId, tool
  let retainedId = null
  const unreadable = () => completion('unreadable', retainedId, null, null,
    PROJECT_SOLAR_RUN_REASONS.unreadable_output)
  try {
    jobId = field(options, 'jobId')
    retainedId = uuid(jobId) ? jobId : null
    job = field(options, 'job')
    binding = field(options, 'binding')
    tool = field(options, 'tool')
    assert(retainedId && typeof tool === 'string' && TOOL.test(tool))
    assert(field(binding, 'kind') === 'project')
    for (const [jobKey, bindingKey] of [
      ['org_id', 'organization_id'], ['project_id', 'project_id'],
      ['input_version_id', 'input_version_id'],
    ]) {
      const expected = field(binding, bindingKey)
      assert(uuid(expected) && field(job, jobKey) === expected)
    }
    assert(field(job, 'job_id') === jobId && field(job, 'tool_name') === tool)
    const context = field(job, 'execution_context')
    const drawing = field(binding, 'drawing_id')
    assert(uuid(drawing) && field(context, 'drawing_id') === drawing &&
      field(context, 'schema') === 'leaf.solar-project-graph-job.v1')
    const status = field(job, 'status')
    if (status === 'submitted' || status === 'running') return completion('pending', jobId)
    if (status === 'complete') {
      const result = record(field(job, 'result'))
      if (tool === 'solar-solve-proposal') {
        assert(field(job, 'error', false) == null && field(job, 'output_version_id', false) == null &&
          field(result, 'output_version_id', false) == null)
        for (const key of ['request_sha256', 'response_sha256']) {
          const hash = field(result, key)
          assert(typeof hash === 'string' && /^[0-9a-f]{64}$/.test(hash))
        }
        assert(field(record(field(result, 'execution_provenance')), 'schema') === 'leaf.solar-solve-proposal.v1')
        return readSolarSolveProposal(result, jobId)
      }
      const output = field(result, 'output_version_id')
      assert(uuid(output))
      const top = field(job, 'output_version_id', false)
      assert(!present(job, 'output_version_id') || (uuid(top) && top === output))
      const commit = field(result, 'graph_commit', false)
      if (present(result, 'graph_commit')) {
        record(commit)
        const receiptOutput = field(commit, 'output_version_id', false)
        assert(!present(commit, 'output_version_id') || (uuid(receiptOutput) && receiptOutput === output))
      }
      const error = field(job, 'error', false)
      assert(!present(job, 'error') || error === null)
      return completion('succeeded', jobId, output)
    }
    assert(status === 'failed' || status === 'cancelled')
    const error = record(field(job, 'error'))
    const code = field(error, 'error_code')
    const reason = field(error, 'reason_code', false)
    assert(typeof code === 'string' && CODE.test(code))
    assert(!present(error, 'reason_code') || (typeof reason === 'string' && CODE.test(reason)))
    assert(typeof field(error, 'retryable') === 'boolean')
    const result = field(job, 'result', false)
    const output = field(job, 'output_version_id', false)
    assert((!present(job, 'result') || result === null) && (!present(job, 'output_version_id') || output === null))
    if (['sizing_outcome_unknown', 'solve_outcome_unknown'].includes((reason === undefined ? code : reason).toLowerCase())) {
      return completion('outcome_unknown', jobId, null, null, PROJECT_SOLAR_RUN_REASONS.outcome_unknown)
    }
    const failure = projectSolarRunFailure(reason === undefined ? code : reason)
    const detail = status === 'failed' && tool === 'solar-solve-proposal'
      ? splitSolveFailureMessage(error) : null
    return completion('failed', jobId, null, failure.reasonCode, detail ? `${detail} ${failure.message}` : failure.message)
  } catch { return unreadable() }
}
