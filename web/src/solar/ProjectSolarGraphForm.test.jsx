import React from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import ProjectSolarGraphForm from './ProjectSolarGraphForm.jsx'
import { SEED_SETTINGS } from './solarSettingsModel.js'
import { createProjectSolarRunController } from './createProjectSolarRunController.js'
import { createSolarProjectClient } from './solarProjectClient.js'
import workerUnavailable from './__fixtures__/workerUnavailable.json'

const realSetTimeout = globalThis.setTimeout
beforeEach(() => {
  // Real-timer tests only need the 300 ms input debounce to elapse; the W1C-28 fake-timer tests still pin 300.
  globalThis.setTimeout = (fn, delay, ...rest) => realSetTimeout(fn, delay === 300 ? 0 : delay, ...rest)
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  globalThis.setTimeout = realSetTimeout
})

const binding = { kind: 'project', organization_id: '11111111-1111-1111-1111-111111111111',
  project_id: '22222222-2222-2222-2222-222222222222', drawing_id: '33333333-3333-3333-3333-333333333333',
  input_version_id: '44444444-4444-4444-4444-444444444444' }
const nextBinding = { ...binding, input_version_id: '66666666-6666-6666-6666-666666666666' }
const job = '55555555-5555-5555-5555-555555555555'
const output = '77777777-7777-7777-7777-777777777777'
const digest = 'sha256:' + 'd'.repeat(64)
const published = 'The Solar run published a drawing version.'
const unknown = 'The Solar run outcome is unknown. Check its job before submitting again.'
const generic = 'The server refused this Solar request. Review the reported code.'
function context(value = binding, rev = 6) {
  return { context: { organization_id: value.organization_id, project_id: value.project_id,
    drawing_id: value.drawing_id, input_version_id: value.input_version_id,
    head_version_id: value.input_version_id, is_head: true, intake_sha256: 'a'.repeat(64) },
  intake: { solar_design_graph: { rev, settings: { ...SEED_SETTINGS },
    project: { name: 'Field', zip_code: '', latitude: null, longitude: null } }, solar_design_graph_sha256: 'b'.repeat(64) } }
}
function catalog(name, code = null) {
  return { ok: true, status: 200, data: { families: [{ capabilities: [{ name, catalog_digest: digest,
    availability: { admission_checked: true, admission: code === null ? { status_code: 200, error: null }
      : { status_code: 409, error: { reason_code: code, message: 'private path /srv/secret', detail: 'hostile detail' } },
    entitled: true, engine_ready: true, implemented: true, input_ready: code === null, runnable: code === null,
    refusal_reasons: code === null ? [] : [code] } }] }] } }
}
function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
const accepted = () => ({ ok: true, status: 202, data: { job_id: job, status: 'submitted' } })
function harness(name = 'solar-homeruns', code = null) {
  const h = { name, code, current: true, epoch: 0, lease: 0, snapshot: { binding, authorityKey: 'authority-a' },
    reads: [], previews: [], submissions: [], rev: 6, listeners: new Set() }
  h.client = {
    getSnapshot: vi.fn(() => h.snapshot),
    subscribe: vi.fn((listener) => { h.listeners.add(listener); return () => h.listeners.delete(listener) }),
    captureCatalogScope: vi.fn(() => {
      const epoch = h.epoch, lease = h.lease
      return () => h.epoch === epoch && h.lease === lease
    }),
    readContext: vi.fn(() => h.reads.length ? h.reads.shift() : Promise.resolve({ ok: true, status: 200,
      data: context(h.snapshot.binding, h.rev) })),
    prepareRun: vi.fn((request) => Object.freeze({ binding: h.snapshot.binding, authorityKey: h.snapshot.authorityKey,
      tool: request.tool, params: request.params, catalogDigest: request.catalogDigest, idempotencyKey: request.idempotencyKey })),
    catalog: vi.fn(() => h.previews.length ? h.previews.shift() : Promise.resolve(catalog(h.name, h.code))),
  }
  h.submit = vi.fn(() => h.submissions.length ? h.submissions.shift() : Promise.resolve(accepted()))
  h.key = vi.fn(() => 'intent-' + h.key.mock.calls.length)
  h.guard = vi.fn(() => h.current)
  h.parent = new AbortController()
  h.close = vi.fn()
  h.props = { tool: { name, label: 'private tool label' }, solarBinding: binding, authorityKey: 'authority-a',
    projectClient: h.client, catalogDigest: digest, newProjectIntentKey: h.key, onProjectSubmit: h.submit,
    isCurrent: h.guard, submissionSignal: h.parent.signal, onClose: h.close }
  h.emit = () => { for (const listener of [...h.listeners]) listener() }
  h.rotate = () => { h.lease += 1; h.emit() }
  h.move = (value = binding, authorityKey = 'authority-a') => {
    h.epoch += 1; h.snapshot = { binding: value, authorityKey }; h.emit()
  }
  return h
}
const action = () => screen.getByRole('button', { name: 'Review & run' })
const refresh = () => screen.getByRole('button', { name: 'Refresh preview' })
const location = () => screen.getByRole('textbox', { name: 'Insertion point (x, y, optional z)' })
const feedback = () => screen.getByTestId('project-solar-graph-feedback').textContent
const arm = async () => waitFor(() => expect(action().disabled).toBe(false))

it('binds saved aisle routing to a fresh homerun preview and submits that same layer', async () => {
  const h = harness()
  render(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  expect(h.client.catalog.mock.calls.at(-1)[0].intents[0].params).toEqual({
    drawing_id: binding.drawing_id, expected_rev: 6,
  })
  fireEvent.change(screen.getByLabelText('Saved aisle layer (optional)'), { target: { value: ' Roof Aisles ' } })
  expect(action().disabled).toBe(true)
  await arm()
  const params = { drawing_id: binding.drawing_id, expected_rev: 6, saved_aisle_layer: 'Roof Aisles' }
  expect(h.client.catalog.mock.calls.at(-1)[0].intents[0].params).toEqual(params)
  fireEvent.click(action())
  await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1))
  expect(h.submit.mock.calls[0][0].params).toEqual(params)
})

it.each([
  ['saved_aisle_layer_empty', 'The selected layer has no saved aisle centerlines.'],
  ['invalid_saved_aisle_geometry', 'Use straight, open aisle centerlines on the selected layer.'],
])('shows the saved aisle preview refusal %s and disables submit', async (code, message) => {
  const h = harness()
  render(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  h.code = code
  fireEvent.change(screen.getByLabelText('Saved aisle layer (optional)'), { target: { value: 'Roof Aisles' } })
  await screen.findByText(message)
  expect(action().disabled).toBe(true)
  expect(h.submit).not.toHaveBeenCalled()
})

function discoveryHarness() {
  const h = harness('solar-panel-groups')
  h.client.readContext.mockImplementation(() => {
    const data = context(h.snapshot.binding, h.rev)
    data.intake.solar_design_graph.project.installation_design = 'Roof'
    return Promise.resolve({ ok: true, status: 200, data })
  })
  return h
}
async function chooseDiscovery(h) {
  const view = render(<ProjectSolarGraphForm {...h.props} />)
  const mode = await screen.findByLabelText('Membership source')
  expect(mode.value).toBe('manual')
  expect(screen.queryByLabelText('Maximum outline offset')).toBeNull()
  fireEvent.change(mode, { target: { value: 'discover' } })
  fireEvent.change(screen.getByLabelText('Maximum outline offset'), { target: { value: '0.75' } })
  fireEvent.change(screen.getByLabelText('Discovery alignment tolerance'), { target: { value: '0.05' } })
  await arm()
  return view
}

it('S02 explicitly discovers through the canonical preview and run rail, with no caller membership', async () => {
  const h = discoveryHarness()
  await chooseDiscovery(h)
  expect(screen.getByText('Installation design: Roof')).toBeTruthy()
  expect(screen.queryByLabelText('Gap between groups')).toBeNull()
  const intent = h.client.prepareRun.mock.calls.at(-1)[0]
  expect(intent.params).toEqual({ drawing_id: binding.drawing_id, expected_rev: 6,
    discover: { BranchMaxOffset: 0.75, AlignmentTolerance: 0.05, InstallationDesign: 'Roof' } })
  expect(h.client.catalog).toHaveBeenCalled()
  fireEvent.click(action())
  await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1))
  expect(h.submit.mock.calls[0][0].params).toEqual(intent.params)
  expect(h.submit.mock.calls[0][1]).toMatchObject({ binding, authorityKey: 'authority-a', signal: h.parent.signal })
})

it('S02 invalidates discovery preview when settings change and preserves manual mode on return', async () => {
  const h = discoveryHarness()
  await chooseDiscovery(h)
  fireEvent.change(screen.getByLabelText('Maximum outline offset'), { target: { value: '0' } })
  expect(action().disabled).toBe(true)
  await screen.findByText('Use a Roof or Ground project and enter an outline offset and alignment tolerance greater than 0 and at most 1000000.')
  expect(h.submit).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('Membership source'), { target: { value: 'manual' } })
  expect(screen.getByLabelText('Gap between groups')).toBeTruthy()
  expect(screen.queryByLabelText('Maximum outline offset')).toBeNull()
  expect(action().disabled).toBe(true)
})

it('S02 discards a discovery draft when project version selection changes', async () => {
  const h = discoveryHarness()
  const view = await chooseDiscovery(h)
  act(() => {
    h.move(nextBinding)
    view.rerender(<ProjectSolarGraphForm {...h.props} solarBinding={nextBinding} />)
  })
  expect(screen.getByLabelText('Membership source').value).toBe('manual')
  expect(screen.queryByLabelText('Maximum outline offset')).toBeNull()
  expect(h.submit).not.toHaveBeenCalled()
})

it('S02 refuses discovery if the project installation design changes during submit recheck', async () => {
  const h = discoveryHarness()
  await chooseDiscovery(h)
  const data = context()
  data.intake.solar_design_graph.project.installation_design = 'Ground'
  h.client.readContext.mockResolvedValueOnce({ ok: true, status: 200, data })
  fireEvent.click(action())
  await screen.findByText('The proposed panel groups changed. Refresh the preview before continuing.')
  expect(h.submit).not.toHaveBeenCalled()
})

it('G17 panel import refusal permits explicit preview recovery', async () => {
  const h = harness('solar-panels-from-drawing')
  const fetchImpl = vi.fn(async () => ({ ok: false, status: 503, json: async () => workerUnavailable }))
  const wire = createSolarProjectClient({ fetchImpl })
  wire.setScope(binding, 'authority-a')
  h.client.submitRun = vi.fn(wire.submitRun)
  h.client.readJob = vi.fn()
  const onOutcome = vi.fn()
  const controller = createProjectSolarRunController({ projectClient: h.client, onOutcome })
  h.submit.mockImplementation(controller.onProjectSubmit)
  const message = 'No worker was available to start Import panels from drawing. Try again later: Refresh preview, then Review & run.'
  try {
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await arm()
    action().focus()
    expect(document.activeElement).toBe(action())
    // A native button's keyboard activation dispatches its click handler.
    fireEvent.click(action(), { detail: 0 })
    await waitFor(() => expect(feedback()).toContain(message))
    expect(screen.getByTestId('project-solar-graph-feedback').getAttribute('role')).toBe('status')
    expect(feedback()).toContain('(sip_r4_worker_unavailable)')
    expect(refresh().disabled).toBe(false)
    expect(action().disabled).toBe(true)
    expect(h.submit).toHaveBeenCalledOnce()
    expect(fetchImpl).toHaveBeenCalledOnce()
    expect(h.client.readJob).not.toHaveBeenCalled()
    expect(onOutcome).toHaveBeenCalledOnce()
    expect(onOutcome.mock.calls[0][0]).toMatchObject({ state: 'refused', jobId: null, outputVersionId: null, message })
    const intent = h.submit.mock.calls[0][0]
    const previews = h.client.catalog.mock.calls.length
    await act(async () => {})
    expect(h.client.catalog).toHaveBeenCalledTimes(previews)
    expect(fetchImpl).toHaveBeenCalledOnce()
    expect(mounted.container.textContent).not.toContain(published)
    // A refresh must finish successfully before Review & run can be armed again.
    const previewGate = deferred()
    h.previews.push(previewGate.promise)
    refresh().focus()
    fireEvent.click(refresh(), { detail: 0 })
    await waitFor(() => expect(h.client.catalog).toHaveBeenCalledTimes(previews + 1))
    expect(action().disabled).toBe(true)
    expect(fetchImpl).toHaveBeenCalledOnce()
    await act(async () => { previewGate.resolve(catalog(h.name)); await previewGate.promise })
    await arm()
    fireEvent.click(action(), { detail: 0 })
    await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(feedback()).toContain(message))
    expect(h.submit.mock.calls[1][0]).toBe(intent)
    expect(h.key).toHaveBeenCalledOnce()
    expect(h.client.readJob).not.toHaveBeenCalled()
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    mounted.unmount()
  } finally { controller.dispose(); wire.dispose() }
})

it('G17 a denied worker preview does not submit', async () => {
  const h = harness('solar-panels-from-drawing', 'SIP_R4_WORKER_UNAVAILABLE')
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await waitFor(() => expect(feedback()).toContain(
    'No worker was available to start Import panels from drawing. Try again later: Refresh preview, then Review & run.'))
  expect(feedback()).toContain('(sip_r4_worker_unavailable)')
  expect(action().disabled).toBe(true)
  expect(refresh().disabled).toBe(false)
  expect(h.submit).not.toHaveBeenCalled()
  expect(mounted.container.textContent).not.toContain('private path')
})

it('G17 busy-to-idle worker refusal requires an explicit Refresh preview', async () => {
  const h = harness('solar-panels-from-drawing')
  const pending = deferred()
  h.submissions.push(pending.promise)
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  fireEvent.click(action())
  await waitFor(() => expect(h.submit).toHaveBeenCalledOnce())
  // The app runtime publishes busy while the HTTP request is pending, then
  // clears it through the controller's synchronous refusal notification.
  mounted.rerender(<ProjectSolarGraphForm {...h.props} busy />)
  await act(async () => {
    pending.resolve({ ok: false, status: 503, reason: 'SIP_R4_WORKER_UNAVAILABLE', envelope: workerUnavailable })
    await pending.promise
  })
  await waitFor(() => expect(feedback()).toContain('No worker was available to start Import panels from drawing.'))
  const previews = h.client.catalog.mock.calls.length
  mounted.rerender(<ProjectSolarGraphForm {...h.props} busy={false} />)
  await act(async () => { for (let index = 0; index < 40; index += 1) await Promise.resolve() })
  expect(h.client.catalog).toHaveBeenCalledTimes(previews)
  expect(feedback()).toContain('No worker was available to start Import panels from drawing.')
  expect(action().disabled).toBe(true)
  expect(refresh().disabled).toBe(false)
  expect(h.submit).toHaveBeenCalledOnce()
  fireEvent.click(refresh())
  await arm()
  expect(h.client.catalog).toHaveBeenCalledTimes(previews + 1)
  expect(h.submit).toHaveBeenCalledOnce()
})

it('G17 a worker refusal preserves typed schedule coordinates and drawing binding', async () => {
  const h = harness('solar-schedule')
  h.submissions.push(Promise.resolve({ ok: false, status: 503,
    reason: 'SIP_R4_WORKER_UNAVAILABLE', envelope: workerUnavailable }))
  render(<ProjectSolarGraphForm {...h.props} />)
  fireEvent.change(location(), { target: { value: ' +1.0, 2.0, -0 ' } })
  await submitAndWait(h)
  await waitFor(() => expect(feedback()).toContain('No worker was available to start Schedule.'))
  expect(location().value).toBe(' +1.0, 2.0, -0 ')
  expect(location().disabled).toBe(false)
  expect(refresh().disabled).toBe(false)
  expect(action().disabled).toBe(true)
  const intent = h.submit.mock.calls[0][0]
  expect(intent.binding).toEqual(binding)
  expect(intent.params.insertion_point).toEqual([1, 2, 0])
  fireEvent.click(refresh())
  await arm()
  expect(location().value).toBe(' +1.0, 2.0, -0 ')
  expect(h.client.catalog.mock.calls.at(-1)[0].intents[0]).toBe(intent)
  expect(h.submit).toHaveBeenCalledOnce()
})

it('G17 editing an input after worker refusal still previews', async () => {
  const h = harness('solar-schedule')
  h.submissions.push(Promise.resolve({ ok: false, status: 503,
    reason: 'SIP_R4_WORKER_UNAVAILABLE', envelope: workerUnavailable }))
  render(<ProjectSolarGraphForm {...h.props} />)
  fireEvent.change(location(), { target: { value: '1,2' } })
  await submitAndWait(h)
  expect(feedback()).toContain('No worker was available to start Schedule.')
  const previews = h.client.catalog.mock.calls.length
  const previewGate = deferred()
  h.previews.push(previewGate.promise)
  fireEvent.change(location(), { target: { value: '3,4' } })
  expect(action().disabled).toBe(true)
  await waitFor(() => expect(h.client.catalog).toHaveBeenCalledTimes(previews + 1))
  expect(action().disabled).toBe(true)
  expect(h.submit).toHaveBeenCalledOnce()
  expect(h.client.catalog.mock.calls.at(-1)[0].intents[0]).toMatchObject({ binding,
    params: { insertion_point: [3, 4, 0] } })
  await act(async () => { previewGate.resolve(catalog(h.name)); await previewGate.promise })
  await arm()
  expect(location().value).toBe('3,4')
  expect(h.submit).toHaveBeenCalledOnce()
})

it('G17 a late worker refusal cannot update a changed graph scope', async () => {
  const h = harness('solar-panels-from-drawing')
  const late = deferred()
  h.submissions.push(late.promise)
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  fireEvent.click(action())
  await waitFor(() => expect(h.submit).toHaveBeenCalledOnce())
  await act(async () => { h.move(nextBinding) })
  mounted.rerender(<ProjectSolarGraphForm {...h.props} solarBinding={nextBinding} />)
  await act(async () => {
    late.resolve({ ok: false, status: 503, reason: 'SIP_R4_WORKER_UNAVAILABLE', envelope: workerUnavailable })
    await late.promise
  })
  expect(mounted.container.textContent).not.toContain('No worker was available')
  expect(h.submit).toHaveBeenCalledOnce()
})

async function submitAndWait(h) {
  await arm()
  fireEvent.click(action())
  await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(screen.queryByTestId('project-solar-graph-feedback')).not.toBe(null))
}
function receipt(h, state, changes = {}, metaChanges = {}) {
  const options = h.submit.mock.calls[0][1]
  return { outcome: { state, jobId: job, outputVersionId: state === 'succeeded' ? output : null,
    reasonCode: null, message: 'private completion message /srv/secret', ...changes },
  meta: { ...options, tool: h.name, ...metaChanges } }
}
async function assertRefusal(name, code, sentence) {
  const h = harness(name, code)
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  if (name === 'solar-schedule') fireEvent.change(location(), { target: { value: '1,2' } })
  await waitFor(() => expect(feedback()).toContain(sentence))
  expect(feedback()).toContain(code)
  expect(h.submit).toHaveBeenCalledTimes(0)
  expect(action().disabled).toBe(true)
  expect(screen.queryByText(published)).toBe(null)
  expect(mounted.container.textContent).not.toContain('private path')
  mounted.unmount()
  return h
}

function panelGroupHarness() {
  const h = harness('solar-panel-groups')
  h.graph = { panels: [
    { id: 'a', angle: 0, frame_ref: null, provenance: { source_handle: 'A' } },
    { id: 'b', angle: 0, frame_ref: null, provenance: { source_handle: 'B' } },
    { id: 'c', angle: 90, frame_ref: null, provenance: { source_handle: 'C' } },
    { id: 'd', angle: 90, frame_ref: null, provenance: { source_handle: 'D' } },
    { id: 'e', angle: 45, frame_ref: null, provenance: { source_handle: 'E' } },
  ], frames: [] }
  h.client.readContext.mockImplementation(() => {
    const data = context()
    Object.assign(data.intake.solar_design_graph, h.graph)
    return Promise.resolve({ ok: true, data })
  })
  return h
}
function fillGroupNumbers() {
  for (const label of ['Module width along row', 'Module height across row', 'Alignment tolerance']) {
    fireEvent.change(screen.getByRole('spinbutton', { name: label }), { target: { value: '1' } })
  }
}
function gapPanelGroupHarness() {
  const h = panelGroupHarness()
  h.graph.panels = h.graph.panels.slice(0, 4).map((panel, index) => ({ ...panel, angle: 0,
    centre: [[0, 0], [3, 0], [20, 0], [23, 0]][index] }))
  return h
}
it('requires a fresh preview when gap measurement changes and submits the revised memberships', async () => {
  const h = gapPanelGroupHarness()
  h.graph.panels = [0, 5, 10, 18, 23].map((x, index) => ({ id: String(index), angle: 0,
    frame_ref: null, centre: [x, 0], provenance: { source_handle: `A${index}` } }))
  render(<ProjectSolarGraphForm {...h.props} />)
  const measurement = screen.getByRole('combobox', { name: 'Gap measurement' })
  expect(measurement.value).toBe('outlines')
  fillGroupNumbers()
  changeGroupNumber('Module width along row', '4')
  changeGroupNumber('Gap between groups', '6')
  await arm()
  const before = h.client.catalog.mock.calls.at(-1)[0].intents[0]
  expect(before.params.groups.map(group => group.panel_refs)).toEqual([['0', '1', '2', '3', '4']])
  fireEvent.change(measurement, { target: { value: 'centers' } })
  expect(action().disabled).toBe(true)
  await screen.findByRole('textbox', { name: 'Group 2 name' })
  await arm()
  const intent = h.client.catalog.mock.calls.at(-1)[0].intents[0]
  expect(intent).not.toBe(before)
  expect(intent.params.groups.map(group => group.panel_refs)).toEqual([['0', '1', '2'], ['3', '4']])
  await submitAndWait(h)
  expect(h.submit.mock.calls[0][0]).toBe(intent)
})
it('replaces the armed intent when geometry-only grouping changes and submits that choice', async () => {
  const h = gapPanelGroupHarness()
  render(<ProjectSolarGraphForm {...h.props} />)
  const choice = screen.getByRole('checkbox', { name: 'Create geometry groups for imported tracking' })
  expect(choice.checked).toBe(false)
  fillGroupNumbers()
  await arm()
  const before = h.client.catalog.mock.calls.at(-1)[0].intents[0]
  expect(before.params).not.toHaveProperty('geometry_only')
  fireEvent.click(choice)
  expect(action().disabled).toBe(true)
  await arm()
  const intent = h.client.catalog.mock.calls.at(-1)[0].intents[0]
  expect(intent).not.toBe(before)
  expect(intent.params.geometry_only).toBe(true)
  await submitAndWait(h)
  expect(h.submit.mock.calls[0][0]).toBe(intent)
})
it('exposes an optional drawing-unit gap and submits the named islands through normal controls', async () => {
  const h = gapPanelGroupHarness()
  render(<ProjectSolarGraphForm {...h.props} />)
  const gap = screen.getByRole('spinbutton', { name: 'Gap between groups' })
  expect(gap.value).toBe('')
  expect(gap.required).toBe(false)
  expect(gap).toHaveAccessibleDescription('Drawing units. Enter a positive distance, or leave blank to group by angle.')
  fillGroupNumbers()
  changeGroupNumber('Module width along row', '2')
  await arm()
  expect(h.client.catalog.mock.calls.at(-1)[0].intents[0].params.groups.map(({ panel_refs }) => panel_refs))
    .toEqual([['a', 'b', 'c', 'd']])
  changeGroupNumber('Gap between groups', '1')
  expect(action().disabled).toBe(true)
  await screen.findByRole('textbox', { name: 'Group 2 name' })
  fireEvent.change(screen.getByRole('textbox', { name: 'Group 1 name' }), { target: { value: 'West' } })
  fireEvent.change(screen.getByRole('textbox', { name: 'Group 2 name' }), { target: { value: 'East' } })
  await arm()
  const intent = h.client.catalog.mock.calls.at(-1)[0].intents[0]
  expect(intent.params.groups).toEqual([
    { name: 'West', panel_refs: ['a', 'b'], module_width_along_row: 2,
      module_height_across_row: 1, alignment_tolerance: 1 },
    { name: 'East', panel_refs: ['c', 'd'], module_width_along_row: 2,
      module_height_across_row: 1, alignment_tolerance: 1 },
  ])
  await submitAndWait(h)
  expect(h.submit.mock.calls[0][0]).toBe(intent)
})
it('rejects nonpositive gaps, merges islands for a larger gap and restores angle grouping when cleared', async () => {
  const h = gapPanelGroupHarness()
  render(<ProjectSolarGraphForm {...h.props} />)
  fillGroupNumbers()
  changeGroupNumber('Module width along row', '2')
  await arm()
  const previews = h.client.catalog.mock.calls.length
  for (const value of ['0', '-1']) {
    changeGroupNumber('Gap between groups', value)
    expect(action().disabled).toBe(true)
    await screen.findByText('Enter a gap distance as a finite number greater than 0, or leave it blank to group by angle.')
    expect(h.client.catalog).toHaveBeenCalledTimes(previews)
    expect(h.submit).not.toHaveBeenCalled()
  }
  changeGroupNumber('Gap between groups', '1')
  await arm()
  expect(h.client.catalog.mock.calls.at(-1)[0].intents[0].params.groups.map(({ panel_refs }) => panel_refs))
    .toEqual([['a', 'b'], ['c', 'd']])
  changeGroupNumber('Gap between groups', '15')
  expect(action().disabled).toBe(true)
  await arm()
  expect(screen.queryByRole('textbox', { name: 'Group 2 name' })).toBe(null)
  expect(h.client.catalog.mock.calls.at(-1)[0].intents[0].params.groups.map(({ panel_refs }) => panel_refs))
    .toEqual([['a', 'b', 'c', 'd']])
  changeGroupNumber('Gap between groups', '')
  expect(action().disabled).toBe(true)
  await arm()
  const intent = h.client.catalog.mock.calls.at(-1)[0].intents[0]
  expect(intent.params.groups.map(({ panel_refs }) => panel_refs)).toEqual([['a', 'b', 'c', 'd']])
  await submitAndWait(h)
  expect(h.submit.mock.calls[0][0]).toBe(intent)
})
it('rechecks gap island membership against the fresh context before submission', async () => {
  const h = gapPanelGroupHarness()
  render(<ProjectSolarGraphForm {...h.props} />)
  fillGroupNumbers()
  changeGroupNumber('Module width along row', '2')
  changeGroupNumber('Gap between groups', '1')
  await arm()
  h.graph = { ...h.graph, panels: h.graph.panels.map((panel) => panel.id === 'd' ? { ...panel, centre: [30, 0] } : panel) }
  fireEvent.click(action())
  await screen.findByText('The proposed panel groups changed. Refresh the preview before continuing.')
  expect(action().disabled).toBe(true)
  expect(h.submit).not.toHaveBeenCalled()
})
it.each([true, false])('W1C-31 reports the busy state when panel-group submission is unavailable (busy=%s)', (busy) => {
  const h = panelGroupHarness()
  render(<ProjectSolarGraphForm {...h.props} busy={busy} onProjectSubmit={undefined} />)
  const inProgress = 'A Solar run is in progress. Wait for it to finish.'
  const unavailable = 'Project Solar submission is unavailable in this view.'
  expect(screen.getByText(busy ? inProgress : unavailable)).toBeTruthy()
  expect(screen.queryByText(busy ? unavailable : inProgress)).toBeNull()
  expect(action().disabled).toBe(true)
})
it('W1C-26 renders angle proposals and requires all shared dimensions before preview and submission', async () => {
  const h = panelGroupHarness()
  render(<ProjectSolarGraphForm {...h.props} />)
  await waitFor(() => expect(screen.getByRole('textbox', { name: 'Group 1 name' }).value).toBe('Group 1'))
  expect(screen.getByRole('textbox', { name: 'Group 2 name' }).value).toBe('Group 2')
  expect(screen.getByText('2 panels, angle 0.0°')).toBeTruthy()
  expect(screen.getByText('2 panels, angle 90.0°')).toBeTruthy()
  expect(screen.getByText('1 singleton panels cannot be grouped.')).toBeTruthy()
  expect(action().disabled).toBe(true)
  for (const label of ['Module width along row', 'Module height across row', 'Alignment tolerance']) {
    expect(screen.getByRole('spinbutton', { name: label }).value).toBe('')
  }
  fireEvent.change(screen.getByRole('spinbutton', { name: 'Module width along row' }), { target: { value: '1' } })
  fireEvent.change(screen.getByRole('spinbutton', { name: 'Module height across row' }), { target: { value: '1' } })
  await act(async () => {})
  expect(action().disabled).toBe(true)
  expect(h.client.catalog).not.toHaveBeenCalled()
  fireEvent.change(screen.getByRole('spinbutton', { name: 'Alignment tolerance' }), { target: { value: '0' } })
  await act(async () => {})
  expect(action().disabled).toBe(true)
  fireEvent.change(screen.getByRole('spinbutton', { name: 'Alignment tolerance' }), { target: { value: '0.01' } })
  await submitAndWait(h)
  expect(h.submit.mock.calls[0][0].params.groups).toEqual([
    { name: 'Group 1', panel_refs: ['a', 'b'], module_width_along_row: 1, module_height_across_row: 1, alignment_tolerance: 0.01 },
    { name: 'Group 2', panel_refs: ['c', 'd'], module_width_along_row: 1, module_height_across_row: 1, alignment_tolerance: 0.01 },
  ])
})
it('W1C-26 shows existing frame name collisions and invalidates preview on name and number edits', async () => {
  const h = panelGroupHarness()
  h.graph.frames.push({ name: 'GROUP 1' })
  render(<ProjectSolarGraphForm {...h.props} />)
  await screen.findByRole('textbox', { name: 'Group 1 name' })
  fillGroupNumbers()
  await screen.findByText('Group names must be unique, including existing panel groups.')
  expect(action().disabled).toBe(true)
  fireEvent.change(screen.getByRole('textbox', { name: 'Group 1 name' }), { target: { value: 'North' } })
  await arm()
  const delayed = deferred()
  h.previews.push(delayed.promise)
  fireEvent.change(screen.getByRole('textbox', { name: 'Group 1 name' }), { target: { value: 'South' } })
  expect(action().disabled).toBe(true)
  await waitFor(() => expect(h.client.catalog.mock.calls.length).toBe(2))
  await act(async () => delayed.resolve(catalog(h.name)))
  await arm()
  fireEvent.change(screen.getByRole('spinbutton', { name: 'Alignment tolerance' }), { target: { value: '' } })
  expect(action().disabled).toBe(true)
  await screen.findByText('Enter all three dimensions and tolerances as finite numbers greater than 0 and at most 1000000.')
  expect(h.submit).not.toHaveBeenCalled()
})
it('W1C-26b keeps submission disabled when the panel-groups preview refuses sizing readiness', async () => {
  const h = panelGroupHarness()
  h.code = 'sizing_confirmation_required'
  render(<ProjectSolarGraphForm {...h.props} />)
  await screen.findByRole('textbox', { name: 'Group 1 name' })
  fillGroupNumbers()
  await waitFor(() => expect(feedback()).toContain('sizing_confirmation_required'))
  expect(feedback()).toContain('Confirm the saved string length before creating panel groups.')
  expect(screen.getByTestId('project-solar-graph-feedback').getAttribute('role')).toBe('status')
  expect(h.client.catalog).toHaveBeenCalledTimes(1)
  expect(h.client.catalog.mock.calls[0][0].intents[0]).toMatchObject({ tool: 'solar-panel-groups',
    params: { groups: [expect.objectContaining({ panel_refs: ['a', 'b'] }),
      expect.objectContaining({ panel_refs: ['c', 'd'] })] } })
  expect(action().disabled).toBe(true)
  fireEvent.click(action())
  expect(h.submit).not.toHaveBeenCalled()
  expect(screen.queryByText(/private path|hostile detail/)).toBe(null)
})
it('W1C-26b reports invalid handle exclusions and refuses duplicate handles before preview', async () => {
  const h = panelGroupHarness()
  h.graph.panels.push({ id: 'bad', angle: 0, frame_ref: null, provenance: { source_handle: 'g1' } })
  h.graph.panels[2].provenance.source_handle = 'a'
  render(<ProjectSolarGraphForm {...h.props} />)
  await screen.findByText('Two panels share a drawing handle, so they cannot be grouped. Re-import the panels.')
  expect(screen.getByText('1 panels have a drawing handle that cannot be grouped.')).toBeTruthy()
  expect(screen.getByText('2 panels, angle 0.0°')).toBeTruthy()
  expect(action().disabled).toBe(true)
  expect(h.client.prepareRun).not.toHaveBeenCalled()
})
it('W1C-26 refuses changed proposal membership on the fresh submit context', async () => {
  const h = panelGroupHarness()
  render(<ProjectSolarGraphForm {...h.props} />)
  await screen.findByRole('textbox', { name: 'Group 1 name' })
  fillGroupNumbers()
  await arm()
  h.graph = { ...h.graph, panels: h.graph.panels.map(panel => panel.id === 'a' ? { ...panel, id: 'new' } : panel) }
  fireEvent.click(action())
  await screen.findByText('The proposed panel groups changed. Refresh the preview before continuing.')
  expect(action().disabled).toBe(true)
  expect(h.submit).not.toHaveBeenCalled()
})
it('W1C-26 disables an empty proposal set with a status reason', async () => {
  const h = panelGroupHarness()
  h.graph.panels = []
  render(<ProjectSolarGraphForm {...h.props} />)
  await screen.findByText('No panel angles have at least two ungrouped panels.')
  expect(action().disabled).toBe(true)
  expect(h.client.catalog).not.toHaveBeenCalled()
})
it('W1C-26 shows a refused proposal set without preparing a partial request', async () => {
  const h = panelGroupHarness()
  h.graph.panels = Array.from({ length: 4097 }, (_, index) => ({ id: String(index), angle: 0,
    frame_ref: null, provenance: { source_handle: index.toString(16) } }))
  render(<ProjectSolarGraphForm {...h.props} />)
  await screen.findByText('A proposed group has more than 4096 panels. No panels have been omitted.')
  expect(screen.getByText('4097 panels, angle 0.0°')).toBeTruthy()
  expect(action().disabled).toBe(true)
  expect(h.client.prepareRun).not.toHaveBeenCalled()
})

const advancePreview = async (milliseconds) => act(async () => { await vi.advanceTimersByTimeAsync(milliseconds) })
async function armedPanelGroupPreview() {
  vi.useFakeTimers()
  const h = panelGroupHarness()
  let mounted
  await act(async () => { mounted = render(<ProjectSolarGraphForm {...h.props} />) })
  fillGroupNumbers()
  await advancePreview(300)
  expect(action().disabled).toBe(false)
  expect(h.client.readContext).toHaveBeenCalledTimes(1)
  expect(h.client.catalog).toHaveBeenCalledTimes(1)
  return { h, mounted }
}
function changeGroupNumber(label, value) {
  fireEvent.change(screen.getByRole('spinbutton', { name: label }), { target: { value } })
}
it('W1C-28 reuses context and previews only the final three numbers after 300 ms without input', async () => {
  const { h } = await armedPanelGroupPreview()
  changeGroupNumber('Module width along row', '38.4688')
  expect(action().disabled).toBe(true)
  expect(screen.getByText('Reading the selected project drawing version.')).toBeTruthy()
  await advancePreview(200)
  changeGroupNumber('Module height across row', '76.9376')
  await advancePreview(200)
  changeGroupNumber('Alignment tolerance', '0.01')
  await advancePreview(299)
  expect(h.client.readContext).toHaveBeenCalledTimes(1)
  expect(h.client.prepareRun).toHaveBeenCalledTimes(1)
  expect(h.client.catalog).toHaveBeenCalledTimes(1)
  await advancePreview(1)
  expect(h.client.readContext).toHaveBeenCalledTimes(1)
  expect(h.client.prepareRun).toHaveBeenCalledTimes(2)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  expect(h.client.catalog.mock.calls[1][0].intents[0].params.groups).toEqual([
    { name: 'Group 1', panel_refs: ['a', 'b'], module_width_along_row: 38.4688,
      module_height_across_row: 76.9376, alignment_tolerance: 0.01 },
    { name: 'Group 2', panel_refs: ['c', 'd'], module_width_along_row: 38.4688,
      module_height_across_row: 76.9376, alignment_tolerance: 0.01 },
  ])
  expect(action().disabled).toBe(false)
})
it('W1C-28 previews separated input changes individually without reading context again', async () => {
  const { h } = await armedPanelGroupPreview()
  changeGroupNumber('Module width along row', '2')
  await advancePreview(301)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  expect(action().disabled).toBe(false)
  changeGroupNumber('Module height across row', '3')
  await advancePreview(300)
  expect(h.client.readContext).toHaveBeenCalledTimes(1)
  expect(h.client.catalog).toHaveBeenCalledTimes(3)
  expect(action().disabled).toBe(false)
})
it('W1C-28 Refresh immediately replaces the kept context', async () => {
  const { h } = await armedPanelGroupPreview()
  changeGroupNumber('Module width along row', '2')
  h.graph = { ...h.graph, panels: h.graph.panels.filter(panel => panel.id !== 'e') }
  await act(async () => { fireEvent.click(refresh()) })
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  expect(screen.getByText('0 singleton panels cannot be grouped.')).toBeTruthy()
  expect(action().disabled).toBe(false)
  await advancePreview(300)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  changeGroupNumber('Module width along row', '3')
  await advancePreview(300)
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(h.client.catalog).toHaveBeenCalledTimes(3)
})
it('W1C-28 reads fresh context immediately when busy ends', async () => {
  const { h, mounted } = await armedPanelGroupPreview()
  mounted.rerender(<ProjectSolarGraphForm {...h.props} busy />)
  expect(h.client.readContext).toHaveBeenCalledTimes(1)
  await act(async () => { mounted.rerender(<ProjectSolarGraphForm {...h.props} />) })
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  expect(action().disabled).toBe(false)
})
it.each(['rejecting', 'non-ok'])('W1C-28 never reuses a %s context read', async (failure) => {
  const { h } = await armedPanelGroupPreview()
  if (failure === 'rejecting') h.client.readContext.mockRejectedValueOnce(new Error('Unreadable context'))
  else h.client.readContext.mockResolvedValueOnce({ ok: false, status: 503 })
  await act(async () => { fireEvent.click(refresh()) })
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(screen.getByText('This project drawing version could not be read. Reload it and try again.')).toBeTruthy()
  changeGroupNumber('Module width along row', '2')
  await advancePreview(299)
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  await advancePreview(1)
  expect(h.client.readContext).toHaveBeenCalledTimes(3)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  expect(action().disabled).toBe(false)
})
it('W1C-28 unmount cancels a waiting preview before preparation or catalog', async () => {
  const { h, mounted } = await armedPanelGroupPreview()
  changeGroupNumber('Module width along row', '2')
  await advancePreview(299)
  mounted.unmount()
  await advancePreview(301)
  expect(h.client.readContext).toHaveBeenCalledTimes(1)
  expect(h.client.prepareRun).toHaveBeenCalledTimes(1)
  expect(h.client.catalog).toHaveBeenCalledTimes(1)
})
it('W1C-28 a stale checkout discards kept context and cancels the waiting preview', async () => {
  const { h } = await armedPanelGroupPreview()
  changeGroupNumber('Module width along row', '2')
  act(() => h.rotate())
  await advancePreview(300)
  expect(h.client.prepareRun).toHaveBeenCalledTimes(1)
  expect(h.client.catalog).toHaveBeenCalledTimes(1)
  await act(async () => { changeGroupNumber('Module height across row', '3') })
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  expect(action().disabled).toBe(false)
})
it('W1C-28 replacing the scope cancels its wait and immediately reads context for the new scope', async () => {
  const { h, mounted } = await armedPanelGroupPreview()
  changeGroupNumber('Module width along row', '2')
  await act(async () => {
    h.move(binding, 'authority-b')
    mounted.rerender(<ProjectSolarGraphForm {...h.props} authorityKey="authority-b" />)
  })
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  await advancePreview(300)
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(h.client.prepareRun).toHaveBeenCalledTimes(1)
  expect(h.client.catalog).toHaveBeenCalledTimes(1)
  expect(action().disabled).toBe(true)
})
it('W1C-28 a changed catalog digest immediately reads context again', async () => {
  const { h, mounted } = await armedPanelGroupPreview()
  const nextDigest = 'sha256:' + 'e'.repeat(64)
  const nextCatalog = catalog(h.name)
  nextCatalog.data.families[0].capabilities[0].catalog_digest = nextDigest
  h.client.catalog.mockResolvedValueOnce(nextCatalog)
  await act(async () => { mounted.rerender(<ProjectSolarGraphForm {...h.props} catalogDigest={nextDigest} />) })
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(h.client.catalog).toHaveBeenCalledTimes(2)
  expect(action().disabled).toBe(false)
})

it('R13C-15 renders equipment assignment refusal', async () => {
  for (const code of ['EQUIPMENT_ASSIGNMENT_REQUIRED', 'equipment_assignment_required']) {
    await assertRefusal('solar-homeruns', code,
      'Homeruns require valid equipment assignments. Review the electrical reasons on the inverter.')
  }
})

const startHomerun = `${binding.drawing_id}/start homerun`
const endHomerun = `${binding.input_version_id}/end homerun`
it.each([
  { leads: [startHomerun] }, { leads: [endHomerun] }, { leads: [startHomerun, endHomerun] },
])('shows the affected manual homeruns when preview or submission refuses', async ({ leads }) => {
  const code = 'JOINT_ROUTING_INFEASIBLE'
  const sentence = `Route these homerun leads manually. ${leads.join(', ')}`
  const blocked = harness('solar-homeruns', code)
  const denied = catalog(blocked.name, code)
  const error = denied.data.families[0].capabilities[0].availability.admission.error
  error.affected_leads = leads
  blocked.previews.push(Promise.resolve(denied))
  const mounted = render(<ProjectSolarGraphForm {...blocked.props} />)
  await waitFor(() => expect(feedback()).toContain(sentence))
  expect(action().disabled).toBe(true)
  expect(blocked.submit).not.toHaveBeenCalled()
  mounted.unmount()

  const raced = harness()
  raced.submissions.push(Promise.resolve({ ok: false, status: 409, reason: code, envelope: { error } }))
  render(<ProjectSolarGraphForm {...raced.props} />)
  await submitAndWait(raced)
  await waitFor(() => expect(feedback()).toContain(sentence))
  expect(screen.queryByText(published)).toBeNull()
})

it('R13C-16 renders unknown voltage', async () => {
  await assertRefusal('solar-homeruns', 'EQUIPMENT_VOLTAGE_UNKNOWN', 'The inverter has no verified string voltage.')
})
it('R13C-17 renders unknown power', async () => {
  await assertRefusal('solar-homeruns', 'EQUIPMENT_POWER_UNKNOWN', 'The inverter has no verified module power.')
})
it('R13C-18 renders feeder settings refusal', async () => {
  await assertRefusal('solar-feeders', 'VALID_SETTINGS_REQUIRED', 'Feeders require valid L2 collector settings.')
})
it('R13C-19 renders missing collectors', async () => {
  await assertRefusal('solar-feeders', 'STRING_COLLECTORS_REQUIRED', 'Feeders require string collectors.')
})
it('R13C-20 renders topology refusal', async () => {
  await assertRefusal('solar-schedule', 'ROUTING_TOPOLOGY_REQUIRED', 'The schedule requires routing topology.')
  await assertRefusal('solar-homeruns', 'ROUTING_TOPOLOGY_REQUIRED', 'This tool requires valid routing topology.')
})
it('R13C-21 renders incomplete routing', async () => {
  await assertRefusal('solar-schedule', 'COMPLETE_ROUTING_REQUIRED', 'The schedule requires complete current homeruns.')
})
it.each([
  { code: 'COMPLETE_ROUTING_REQUIRED', leads: [startHomerun] },
  { code: 'complete_routing_required', leads: [endHomerun, startHomerun] },
])('shows saved schedule lead IDs and disables Run after an exact refusal', async ({ code, leads }) => {
  const blocked = harness('solar-schedule', code)
  const denied = catalog(blocked.name, code)
  const error = denied.data.families[0].capabilities[0].availability.admission.error
  error.affected_leads = leads
  blocked.previews.push(Promise.resolve(denied))
  const mounted = render(<ProjectSolarGraphForm {...blocked.props} />)
  const sentence = `Check these homerun leads. ${leads.join(', ')}`
  fireEvent.change(location(), { target: { value: '1,2' } })
  await waitFor(() => expect(feedback()).toContain(sentence))
  expect(action().disabled).toBe(true)
  expect(blocked.submit).not.toHaveBeenCalled()
  mounted.unmount()

  const raced = harness('solar-schedule')
  raced.submissions.push(Promise.resolve({ ok: false, status: 409, reason: code, envelope: { error } }))
  render(<ProjectSolarGraphForm {...raced.props} />)
  fireEvent.change(location(), { target: { value: '1,2' } })
  await submitAndWait(raced)
  await waitFor(() => expect(feedback()).toContain(sentence))
  expect(screen.queryByText(published)).toBeNull()
})
it('R13C-22 renders unavailable electrical output', async () => {
  const h = await assertRefusal('solar-schedule', 'SOLAR_OUTPUT_NOT_CURRENT',
    'Electrical output is unavailable because this Solar design is not current.')
  expect(h.client).not.toHaveProperty('downloadArtifact')
  expect(screen.queryByRole('link')).toBe(null)
})
it('R13C-23 bounds unknown refusal display', async () => {
  await assertRefusal('solar-homeruns', 'NEW_SERVER_CODE', generic)
  await assertRefusal('solar-homeruns', 'SUCCEEDED', generic)
  for (const code of ['bad code /srv/secret', 'A'.repeat(129)]) {
    const h = harness('solar-homeruns', code)
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await waitFor(() => expect(feedback()).toContain(generic))
    expect(mounted.container.textContent).not.toContain(code)
    expect(mounted.container.textContent).not.toContain('hostile detail')
    expect(mounted.container.textContent).not.toContain('/srv/secret')
    expect(h.submit).toHaveBeenCalledTimes(0)
    mounted.unmount()
  }
})
it('R13C-24 renders panel import refusals', async () => {
  for (const code of ['INVALID_PANEL_IMPORT_REQUEST', 'PANELS_ALREADY_PRESENT', 'PANEL_LAYER_FILTER_REQUIRED',
    'SOURCE_INTAKE_REQUIRED', 'AMBIGUOUS_PANEL_HANDLE',
    'PANEL_LIMIT_EXCEEDED', 'INVALID_PANEL_HANDLE', 'UNSUPPORTED_PANEL_OUTLINE']) {
    await assertRefusal('solar-panels-from-drawing', code, generic)
  }
  for (const [code, sentence] of [
    ['INVALID_SOURCE_INTAKE', 'Panels could not be read from this drawing. Check the installation design (Roof or Ground) in Solar settings and the panel layer filter, then refresh the preview.'],
    ['NO_PANELS_RECOGNISED', 'No panels matched the panel layer filter. Check the panel layer name and the installation design (Roof or Ground) in Solar settings, then refresh the preview.'],
  ]) {
    for (const reason of [code, code.toLowerCase()]) {
      await assertRefusal('solar-panels-from-drawing', reason, sentence)
    }
  }
})
it('keeps ambiguous panel import handles on the generic refusal message', async () => {
  await assertRefusal('solar-panels-from-drawing', 'AMBIGUOUS_PANEL_HANDLE', generic)
})
it('R13C-25 renders routing and feeder refusals', async () => {
  for (const code of ['INVALID_ROUTING_REQUEST', 'PERSISTED_GRAPH_UNAVAILABLE', 'INVALID_FEEDER_REQUEST',
    'INVALID_DRAWING_CONTEXT', 'CAPABILITY_NOT_READY', 'INVALID_SCHEDULE_REQUEST', 'INVALID_ROUTE_POINT',
    'INVERTER_ASSIGNMENT_MISMATCH', 'DEGENERATE_ROUTE']) await assertRefusal('solar-feeders', code, generic)
  for (const [code, sentence] of [
    ['VALID_SETTINGS_REQUIRED', 'Feeders require valid L2 collector settings.'],
    ['EQUIPMENT_ASSIGNMENT_REQUIRED', 'This tool requires valid equipment assignments. Review the electrical reasons on the inverter.'],
    ['STRING_COLLECTORS_REQUIRED', 'Feeders require string collectors.'],
    ['ROUTING_TOPOLOGY_REQUIRED', 'This tool requires valid routing topology.'],
    ['COMPLETE_ROUTING_REQUIRED', 'The schedule requires complete current homeruns.'],
  ]) await assertRefusal('solar-feeders', code, sentence)
})
it('R13C-26 renders adapter and graph refusals', async () => {
  for (const code of ['SIP_R3_PROOF_REJECTED', 'INVALID_SEED_PARENT', 'GRAPH_DIGEST_MISMATCH', 'INTAKE_DIGEST_MISMATCH',
    'GRAPH_NOT_EMBEDDED', 'SIP_R3_TOOL_UNSUPPORTED', 'SIP_R3_TOOL_MANIFEST_MISMATCH', 'INVALID_SETTINGS_REQUEST',
    'INVALID_NUMERIC_PARAM', 'DRAWING_ID_CONFLICT', 'GRAPH_ALREADY_EMBEDDED', 'GRAPH_LIMIT_EXCEEDED',
    'INVALID_JSON_OBJECT', 'INVALID_JSON_STRING', 'NONFINITE_NUMBER', 'NUMBER_LIMIT_EXCEEDED', 'INVALID_JSON_VALUE',
    'UNRESOLVED_UNITS']) await assertRefusal('solar-homeruns', code, generic)
  await assertRefusal('solar-homeruns', 'STALE_GRAPH_REVISION', 'The Solar graph revision changed. Refresh before continuing.')
  await assertRefusal('solar-homeruns', 'GRAPH_COMMIT_CANCELLED',
    'The Solar request was cancelled without publishing a drawing version.')
})
it('R13C-27 renders project unavailability', async () => {
  for (const code of ['project_execution_disabled', 'project_adapter_unavailable']) {
    await assertRefusal('solar-feeders', code, 'Project Solar runs are unavailable in this view.')
  }
})
it('R13C-28 starts no request while busy', async () => {
  const h = harness()
  const mounted = render(<ProjectSolarGraphForm {...h.props} busy />)
  expect(screen.getByText('A Solar run is in progress. Wait for it to finish.')).not.toBe(null)
  expect(action().disabled).toBe(true)
  fireEvent.click(action()); fireEvent.click(refresh())
  await act(async () => {})
  expect(h.client.readContext).toHaveBeenCalledTimes(0)
  expect(h.client.catalog).toHaveBeenCalledTimes(0)
  expect(h.submit).toHaveBeenCalledTimes(0)
  mounted.rerender(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  const preflight = deferred()
  h.reads.push(preflight.promise)
  fireEvent.click(action())
  mounted.rerender(<ProjectSolarGraphForm {...h.props} busy />)
  await act(async () => { preflight.resolve({ ok: true, data: context() }); await preflight.promise })
  expect(h.submit).toHaveBeenCalledTimes(0)
})
it('R13C-29 suppresses a second click', async () => {
  const h = harness()
  render(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  const preflight = deferred()
  h.reads.push(preflight.promise)
  const before = h.client.readContext.mock.calls.length
  act(() => { fireEvent.click(action()); fireEvent.click(action()) })
  expect(h.client.readContext).toHaveBeenCalledTimes(before + 1)
  expect(h.submit).toHaveBeenCalledTimes(0)
  await act(async () => { preflight.resolve({ ok: true, data: context() }); await preflight.promise })
  await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1))
  expect(h.client.readContext).toHaveBeenCalledTimes(before + 1)
})
it('R13C-30 refuses stale scope before requests', async () => {
  for (const variant of ['guard', 'snapshot', 'authority', 'binding', 'client']) {
    const h = harness()
    if (variant === 'guard') h.current = false
    if (variant === 'snapshot') h.snapshot.binding = nextBinding
    if (variant === 'authority') h.snapshot.authorityKey = 'authority-b'
    const props = variant === 'binding' ? { ...h.props, solarBinding: null }
      : variant === 'client' ? { ...h.props, projectClient: null } : h.props
    const mounted = render(<ProjectSolarGraphForm {...props} />)
    fireEvent.click(action()); fireEvent.click(refresh())
    await act(async () => {})
    expect(h.client.readContext).toHaveBeenCalledTimes(0)
    expect(h.client.catalog).toHaveBeenCalledTimes(0)
    expect(h.submit).toHaveBeenCalledTimes(0)
    expect(action().disabled).toBe(true)
    mounted.unmount()
  }
})
it('R13C-31 rejects a changed preflight revision', async () => {
  const h = harness()
  render(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  const before = h.client.readContext.mock.calls.length
  h.rev = 7
  fireEvent.click(action())
  await waitFor(() => expect(screen.getByText('The Solar graph revision changed. Refresh before continuing.')).not.toBe(null))
  expect(h.client.readContext).toHaveBeenCalledTimes(before + 1)
  expect(h.client.catalog).toHaveBeenCalledTimes(1)
  expect(h.submit).toHaveBeenCalledTimes(0)
  expect(action().disabled).toBe(true)
})
it('R13C-32 discards late scope results', async () => {
  for (const stage of ['context', 'preview', 'submission']) {
    for (const transition of ['round-trip', 'authority']) {
      const h = harness()
      const late = deferred()
      if (stage === 'context') h.reads.push(late.promise)
      if (stage === 'preview') h.previews.push(late.promise)
      if (stage === 'submission') h.submissions.push(late.promise)
      const mounted = render(<ProjectSolarGraphForm {...h.props} />)
      if (stage === 'context') await waitFor(() => expect(h.client.readContext).toHaveBeenCalledTimes(1))
      if (stage === 'preview') await waitFor(() => expect(h.client.catalog).toHaveBeenCalledTimes(1))
      if (stage === 'submission') {
        await arm(); fireEvent.click(action())
        await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1))
      }
      act(() => {
        h.move(nextBinding)
        if (transition === 'round-trip') h.move(binding)
        else h.move(binding, 'authority-b')
      })
      if (transition === 'authority') {
        mounted.rerender(<ProjectSolarGraphForm {...h.props} authorityKey="authority-b" busy />)
      }
      const lateValue = stage === 'context' ? { ok: true, data: context(binding, 99) }
        : stage === 'preview' ? catalog(h.name, 'OLD_SCOPE_CODE') : accepted()
      await act(async () => { late.resolve(lateValue); await late.promise })
      expect(mounted.container.textContent).not.toContain('Graph revision 99')
      expect(mounted.container.textContent).not.toContain('OLD_SCOPE_CODE')
      expect(mounted.container.textContent).not.toContain('The Solar request was submitted.')
      expect(mounted.container.textContent).not.toContain(job)
      expect(mounted.container.textContent).not.toContain(published)
      mounted.unmount()
    }
  }
})
it('R13C-33 disarms after checkout rotation', async () => {
  for (const stage of ['pending', 'armed']) {
    const h = harness()
    const late = deferred()
    if (stage === 'pending') h.previews.push(late.promise)
    render(<ProjectSolarGraphForm {...h.props} />)
    if (stage === 'pending') await waitFor(() => expect(h.client.catalog).toHaveBeenCalledTimes(1))
    else await arm()
    act(() => h.rotate())
    if (stage === 'pending') await act(async () => { late.resolve(catalog(h.name)); await late.promise })
    expect(action().disabled).toBe(true)
    fireEvent.click(action())
    expect(h.submit).toHaveBeenCalledTimes(0)
    const reads = h.client.readContext.mock.calls.length
    fireEvent.click(refresh())
    await arm()
    expect(h.client.readContext).toHaveBeenCalledTimes(reads + 1)
    expect(h.client.catalog).toHaveBeenCalledTimes(2)
    cleanup()
  }
})
it('R13C-34 requires a valid schedule location', async () => {
  const h = harness('solar-schedule')
  render(<ProjectSolarGraphForm {...h.props} />)
  expect(location().value).toBe('')
  await waitFor(() => expect(screen.getByText('Enter two or three comma-separated coordinates, each between -1000000000000 and 1000000000000.')).not.toBe(null))
  for (const text of ['1', '[1,2]', '1e2,3']) {
    fireEvent.change(location(), { target: { value: text } })
    fireEvent.click(action())
    expect(h.client.catalog).toHaveBeenCalledTimes(0)
    expect(h.submit).toHaveBeenCalledTimes(0)
  }
  fireEvent.change(location(), { target: { value: '1,2' } })
  await arm()
  const intent = h.client.catalog.mock.calls[0][0].intents[0]
  expect(intent.params.insertion_point).toEqual([1, 2, 0])
  fireEvent.change(location(), { target: { value: ' +1.0, 2.0, -0 ' } })
  expect(action().disabled).toBe(false)
  expect(h.key).toHaveBeenCalledTimes(1)
  await submitAndWait(h)
  expect(h.submit.mock.calls[0][0]).toBe(intent)
  expect(h.submit.mock.calls[0][0].params.insertion_point).toEqual([1, 2, 0])
})
it('R13C-35 submits the identical prepared object', async () => {
  const h = harness()
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await submitAndWait(h)
  const previewIntent = h.client.catalog.mock.calls[0][0].intents[0]
  const [intent, options] = h.submit.mock.calls[0]
  expect(intent).toBe(previewIntent)
  expect(Object.keys(intent)).toEqual(['binding', 'authorityKey', 'tool', 'params', 'catalogDigest', 'idempotencyKey'])
  expect(intent.params).toEqual({ drawing_id: binding.drawing_id, expected_rev: 6 })
  expect(intent.catalogDigest).toBe(digest)
  expect(intent.idempotencyKey).toBe('intent-1')
  expect(options).toEqual({ binding, authorityKey: 'authority-a', signal: h.parent.signal, isCurrent: expect.any(Function) })
  expect(options.isCurrent()).toBe(true)
  expect(h.client.readContext).toHaveBeenCalledTimes(2)
  expect(h.key).toHaveBeenCalledTimes(1)
  expect(mounted.container.textContent).not.toContain('private tool label')
  mounted.unmount()
  expect(options.isCurrent()).toBe(true)
  expect(options.signal.aborted).toBe(false)
})
it('R13C-36 treats acceptance as submitted', async () => {
  for (const [submission, text] of [[accepted(), 'The Solar request was submitted.'],
    [{ ...accepted(), status: 200 }, unknown],
    [{ ...accepted(), data: { status: 'submitted' } }, unknown],
    [{ ...accepted(), data: { job_id: job, status: 'completed' } }, unknown],
    [{ ...accepted(), reason: 'FAIL_CODE' }, unknown],
    [{ ok: false, status: null, reason: 'SIP_R13B_RUN_IN_PROGRESS', envelope: null },
      'A Solar run is in progress. Wait for it to finish.']]) {
    const h = harness(); h.submissions.push(Promise.resolve(submission))
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await submitAndWait(h)
    expect(feedback()).toContain(text)
    expect(mounted.container.textContent).not.toContain(published)
    mounted.unmount()
  }
})
it('R13C-37 renders scoped terminal outcomes', async () => {
  const h = harness()
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await submitAndWait(h)
  for (const [state, text] of [['pending', 'The Solar run is still in progress.'], ['succeeded', published],
    ['failed', 'The Solar run did not publish a drawing version.'], ['refused', generic],
    ['unreadable', 'This Solar run finished, but its output could not be read.'], ['outcome_unknown', unknown],
    ['aborted', 'Observation stopped. The server job may still be running.'],
    ['stale', 'The drawing or session changed. Refresh before continuing.']]) {
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={receipt(h, state)} />)
    await waitFor(() => expect(mounted.container.textContent).toContain(text))
    expect(mounted.container.textContent).not.toContain('private completion message')
    if (state !== 'succeeded') expect(mounted.container.textContent).not.toContain(published)
  }
  mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={receipt(h, 'refused', {
    reasonCode: 'equipment_assignment_required' })} />)
  await waitFor(() => expect(feedback()).toContain('Homeruns require valid equipment assignments. Review the electrical reasons on the inverter.'))
  expect(feedback()).toContain('equipment_assignment_required')
  for (const value of [receipt(h, 'succeeded', { jobId: output }),
    receipt(h, 'succeeded', {}, { binding: nextBinding }), receipt(h, 'succeeded', {}, { authorityKey: 'foreign' }),
    receipt(h, 'succeeded', {}, { tool: 'solar-feeders' }), receipt(h, 'succeeded', {}, { isCurrent: () => false }),
    receipt(h, 'succeeded', {}, { signal: { aborted: true } })]) {
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={value} />)
    expect(mounted.container.textContent).not.toContain(published)
  }
  for (const changes of [{ outputVersionId: null }, { outputVersionId: 'bad' }, { reasonCode: 'FAILED_CODE' }]) {
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={receipt(h, 'succeeded', changes)} />)
    await waitFor(() => expect(feedback()).toContain(unknown))
    expect(mounted.container.textContent).not.toContain(published)
  }
  mounted.unmount()
  const early = harness()
  const delayed = deferred()
  early.submissions.push(delayed.promise)
  const earlyMounted = render(<ProjectSolarGraphForm {...early.props} />)
  await arm()
  fireEvent.click(action())
  await waitFor(() => expect(early.submit).toHaveBeenCalledTimes(1))
  const earlyReceipt = receipt(early, 'succeeded')
  earlyMounted.rerender(<ProjectSolarGraphForm {...early.props} projectOutcome={earlyReceipt} />)
  expect(earlyMounted.container.textContent).not.toContain(published)
  await act(async () => { delayed.resolve(accepted()); await delayed.promise })
  await waitFor(() => expect(feedback()).toContain(published))
})
it('R13C-38 never reports cancellation as success', async () => {
  await assertRefusal('solar-homeruns', 'GRAPH_COMMIT_CANCELLED',
    'The Solar request was cancelled without publishing a drawing version.')
  const h = harness()
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await submitAndWait(h)
  mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={{
    outcome: { state: 'failed', jobId: job, outputVersionId: null, reasonCode: null, message: 'cancelled' },
    meta: { ...h.submit.mock.calls[0][1], tool: h.name } }} />)
  await waitFor(() => expect(feedback()).toContain('The Solar run did not publish a drawing version.'))
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  expect(h.close).toHaveBeenCalledTimes(1)
  expect(h.submit).toHaveBeenCalledTimes(1)
  expect(h.submit.mock.calls[0][0].params).toEqual({ drawing_id: binding.drawing_id, expected_rev: 6 })
  expect(mounted.container.textContent).not.toContain(published)
  expect(h.parent.signal.aborted).toBe(false)
})
it('R13C-39 preserves uncertain submission identity', async () => {
  for (const variant of ['throw', 'lost', 'reported']) {
    const h = harness()
    if (variant === 'throw') h.submit.mockImplementationOnce(() => { throw new Error('private exception /srv/secret') })
    if (variant === 'lost') h.submissions.push(Promise.resolve(null))
    if (variant === 'reported') h.submissions.push(Promise.resolve({ ok: false, status: null,
      reason: 'SIP_R13B_OUTCOME_UNKNOWN', envelope: { message: 'private envelope' } }))
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await submitAndWait(h)
    expect(feedback()).toContain(unknown)
    fireEvent.click(action()); fireEvent.click(refresh())
    await act(async () => {})
    expect(action().disabled).toBe(true)
    expect(h.submit).toHaveBeenCalledTimes(1)
    expect(h.key).toHaveBeenCalledTimes(1)
    expect(h.client.readContext).toHaveBeenCalledTimes(2)
    expect(mounted.container.textContent).not.toContain('private')
    mounted.unmount()
  }
})
it('R13C-40 preserves the manual chain boundary', async () => {
  const fixture = context()
  fixture.intake.solar_design_graph.inverters = [{ validity: { valid: false,
    reasons: ['EQUIPMENT_VOLTAGE_UNKNOWN', 'EQUIPMENT_POWER_UNKNOWN'] } }]
  fixture.intake.solar_design_graph.strings = [{ validity: { valid: false, reasons: ['EQUIPMENT_ASSIGNMENT_REQUIRED'] } }]
  fixture.intake.solar_design_graph.routes = []
  const before = JSON.stringify(fixture)
  const h = harness('solar-homeruns', 'EQUIPMENT_ASSIGNMENT_REQUIRED')
  h.client.readContext.mockResolvedValue({ ok: true, data: fixture })
  render(<ProjectSolarGraphForm {...h.props} />)
  await waitFor(() => expect(feedback()).toContain('Homeruns require valid equipment assignments. Review the electrical reasons on the inverter.'))
  expect(h.submit).toHaveBeenCalledTimes(0)
  expect(JSON.stringify(fixture)).toBe(before)
  expect(fixture.intake.solar_design_graph.routes).toEqual([])
})
it('R13C-41 closes without persistence or job cancellation', async () => {
  const writes = [vi.spyOn(Storage.prototype, 'setItem'), vi.spyOn(Storage.prototype, 'removeItem'),
    vi.spyOn(Storage.prototype, 'clear')]
  try {
    for (const stage of ['context', 'preview', 'submission', 'accepted']) {
      const h = harness('solar-schedule')
      const late = deferred()
      if (stage === 'context') h.reads.push(late.promise, late.promise)
      if (stage === 'preview') h.previews.push(late.promise)
      if (stage === 'submission') h.submissions.push(late.promise)
      const mounted = render(<ProjectSolarGraphForm {...h.props} />)
      fireEvent.change(location(), { target: { value: '1,2' } })
      if (stage === 'context') await waitFor(() => expect(h.client.readContext).toHaveBeenCalled())
      if (stage === 'preview') await waitFor(() => expect(h.client.catalog).toHaveBeenCalledTimes(1))
      if (stage === 'submission') { await arm(); fireEvent.click(action()); await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1)) }
      if (stage === 'accepted') await submitAndWait(h)
      const localSignals = [...h.client.readContext.mock.calls, ...h.client.catalog.mock.calls].map(([options]) => options.signal)
      fireEvent.click(screen.getByRole('button', { name: 'Close' }))
      expect(h.close).toHaveBeenCalledTimes(1)
      if (stage === 'context' || stage === 'preview') {
        expect(localSignals.length).toBeGreaterThan(0)
        for (const signal of localSignals) expect(signal.aborted).toBe(true)
      }
      mounted.unmount()
      if (stage === 'context' || stage === 'preview') expect(localSignals.some((signal) => signal.aborted)).toBe(true)
      expect(h.parent.signal.aborted).toBe(false)
      if (h.submit.mock.calls.length) {
        expect(h.submit.mock.calls[0][1].signal).toBe(h.parent.signal)
        expect(h.submit.mock.calls[0][1].isCurrent()).toBe(true)
        expect(h.submit.mock.calls[0][0].params).not.toHaveProperty('cancel')
      }
      if (stage !== 'accepted') {
        const value = stage === 'context' ? { ok: true, data: context() }
          : stage === 'preview' ? catalog(h.name) : accepted()
        await act(async () => { late.resolve(value); await late.promise })
      }
      const remounted = render(<ProjectSolarGraphForm {...h.props} busy />)
      expect(location().value).toBe('')
      remounted.unmount()
    }
    for (const write of writes) expect(write).toHaveBeenCalledTimes(0)
  } finally { for (const write of writes) write.mockRestore() }
})
it('R13C-43 guards rejected submissions with the submitted scope', async () => {
  for (const variant of ['current', 'round-trip', 'replacement', 'checkout']) {
    const h = harness()
    const pending = deferred()
    h.submissions.push(pending.promise)
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await arm()
    fireEvent.click(action())
    await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1))
    if (variant === 'round-trip') {
      act(() => { h.move(nextBinding); h.move(binding) })
      mounted.rerender(<ProjectSolarGraphForm {...h.props} />)
    }
    if (variant === 'replacement') {
      act(() => h.move(nextBinding))
      mounted.rerender(<ProjectSolarGraphForm {...h.props} solarBinding={nextBinding} busy />)
      act(() => h.move(binding))
      mounted.rerender(<ProjectSolarGraphForm {...h.props} busy />)
    }
    if (variant === 'checkout') act(() => h.rotate())
    await act(async () => {
      pending.reject(new Error('Lost submission response'))
      await pending.promise.catch(() => {})
    })
    if (variant === 'current') expect(feedback()).toContain(unknown)
    else expect(mounted.container.textContent).not.toContain(unknown)
    expect(h.submit).toHaveBeenCalledTimes(1)
    mounted.unmount()
  }
})
it('R13C-44 withdraws completion feedback when its receipt expires', async () => {
  for (const variant of ['false', 'throw', 'accepted']) {
    const h = harness()
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await submitAndWait(h)
    let receiptCurrent = true
    const projectOutcome = receipt(h, 'succeeded', {}, { isCurrent: () => {
      if (!receiptCurrent && variant === 'throw') throw new Error('Expired receipt')
      return receiptCurrent
    } })
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} />)
    await waitFor(() => expect(feedback()).toContain(published))
    if (variant === 'accepted') h.lease += 1
    else receiptCurrent = false
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} />)
    expect(screen.queryByTestId('project-solar-graph-feedback')).toBe(null)
    expect(screen.getByText('The drawing or session changed. Refresh before continuing.')).not.toBe(null)
    expect(mounted.container.textContent).not.toContain(published)
    mounted.unmount()
  }
})
it('R13C-45 contains hostile completion getters', async () => {
  class CompletionBoundary extends React.Component {
    state = { failed: false }
    static getDerivedStateFromError() { return { failed: true } }
    render() { return this.state.failed ? <p>Completion boundary fallback.</p> : this.props.children }
  }
  for (const field of ['reasonCode', 'jobId']) {
    const h = harness()
    const mounted = render(<CompletionBoundary><ProjectSolarGraphForm {...h.props} /></CompletionBoundary>)
    await submitAndWait(h)
    const before = feedback()
    const projectOutcome = receipt(h, 'failed')
    Object.defineProperty(projectOutcome.outcome, field, { get() { throw new Error('Hostile completion') } })
    mounted.rerender(<CompletionBoundary><ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} /></CompletionBoundary>)
    if (field === 'reasonCode') await waitFor(() => expect(feedback()).toContain(unknown))
    else expect(feedback()).toBe(before)
    expect(screen.queryByText('Completion boundary fallback.')).toBe(null)
    expect(mounted.container.textContent).not.toContain('Hostile completion')
    mounted.unmount()
  }
})
it('R13C-49 a replaced receipt predicate withdraws published feedback', async () => {
  for (const variant of ['assigned', 'accessor']) {
    const h = harness()
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await submitAndWait(h)
    const base = receipt(h, 'succeeded')
    let predicate = () => true
    const meta = variant === 'assigned' ? { ...base.meta, isCurrent: predicate }
      : Object.freeze(Object.defineProperty({ ...base.meta }, 'isCurrent', { get: () => predicate, enumerable: true }))
    const projectOutcome = { outcome: base.outcome, meta }
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} />)
    await waitFor(() => expect(feedback()).toContain(published))
    predicate = () => false
    if (variant === 'assigned') meta.isCurrent = predicate
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} />)
    expect(screen.queryByTestId('project-solar-graph-feedback')).toBe(null)
    expect(screen.getByText('The drawing or session changed. Refresh before continuing.')).not.toBe(null)
    expect(mounted.container.textContent).not.toContain(published)
    mounted.unmount()
  }
})
it('R13C-50 a run in progress keeps expired receipt feedback hidden', async () => {
  const h = harness()
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await submitAndWait(h)
  let receiptCurrent = true
  const projectOutcome = receipt(h, 'succeeded', {}, { isCurrent: () => receiptCurrent })
  mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} />)
  await waitFor(() => expect(feedback()).toContain(published))
  mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} busy />)
  expect(feedback()).toContain(published)
  expect(screen.getByText('A Solar run is in progress. Wait for it to finish.')).not.toBe(null)
  receiptCurrent = false
  mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} busy />)
  expect(screen.queryByTestId('project-solar-graph-feedback')).toBe(null)
  expect(screen.getByText('A Solar run is in progress. Wait for it to finish.')).not.toBe(null)
  expect(screen.queryByText('The drawing or session changed. Refresh before continuing.')).toBe(null)
  mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} />)
  expect(screen.getByText('The drawing or session changed. Refresh before continuing.')).not.toBe(null)
  expect(screen.queryByTestId('project-solar-graph-feedback')).toBe(null)
  mounted.unmount()
})
it('R13C-51 a completion job id is read once', async () => {
  const other = '88888888-8888-8888-8888-888888888888'
  for (const first of [job, other]) {
    const h = harness()
    const mounted = render(<ProjectSolarGraphForm {...h.props} />)
    await submitAndWait(h)
    const before = feedback()
    const projectOutcome = receipt(h, 'succeeded')
    let reads = 0
    Object.defineProperty(projectOutcome.outcome, 'jobId', { get() {
      reads += 1
      return reads === 1 ? first : (first === job ? other : job)
    } })
    mounted.rerender(<ProjectSolarGraphForm {...h.props} projectOutcome={projectOutcome} />)
    if (first === job) await waitFor(() => expect(feedback()).toContain(published))
    else {
      await act(async () => {})
      expect(feedback()).toBe(before)
      expect(mounted.container.textContent).not.toContain(published)
    }
    expect(reads).toBe(1)
    mounted.unmount()
  }
})
it('R13C-47 prepares a fresh candidate for a changed intake digest', async () => {
  const h = harness()
  const mounted = render(<ProjectSolarGraphForm {...h.props} />)
  await arm()
  expect(h.client.prepareRun).toHaveBeenCalledTimes(1)
  const changed = context()
  changed.context.intake_sha256 = 'c'.repeat(64)
  h.reads.push(Promise.resolve({ ok: true, data: changed }), Promise.resolve({ ok: true, data: changed }))
  fireEvent.click(refresh())
  await waitFor(() => expect(h.client.catalog).toHaveBeenCalledTimes(2))
  await arm()
  expect(h.client.prepareRun).toHaveBeenCalledTimes(2)
  const secondIntent = h.client.prepareRun.mock.results[1].value
  expect(h.client.catalog.mock.calls[1][0].intents[0]).toBe(secondIntent)
  await submitAndWait(h)
  expect(h.submit).toHaveBeenCalledTimes(1)
  expect(h.submit.mock.calls[0][0]).toBe(secondIntent)
  expect(feedback()).toContain('The Solar request was submitted.')
  expect(mounted.container.textContent).not.toContain('The drawing or session changed. Refresh before continuing.')
})

it('shows one plain next step and confirms manual string sizing in place on SIZING_CONFIRMATION_REQUIRED', async () => {
  const h = harness('solar-panel-groups', 'SIZING_CONFIRMATION_REQUIRED')
  const sizingDigest = 'sha256:' + 'e'.repeat(64)
  const confirmSizing = vi.fn(() => Promise.resolve(accepted()))
  const openSizing = vi.fn()
  let sizingConfirmed = false
  const graphContext = () => {
    const data = context(h.snapshot.binding, h.rev)
    data.intake.solar_design_graph.project.installation_design = 'Roof'
    data.intake.solar_design_graph.settings = {
      ...SEED_SETTINGS, id: 'leaf:settings:1', panels_in_sequence: 18,
      global_string_sizing_confirmed: sizingConfirmed, extra: {},
    }
    data.intake.solar_design_graph.panels = [{ id: 'leaf:panel:1' }, { id: 'leaf:panel:2' }]
    data.intake.solar_design_graph.electrical_zones = []
    data.intake.solar_design_graph.frames = []
    return data
  }
  h.client.readContext.mockImplementation(() => Promise.resolve({ ok: true, status: 200, data: graphContext() }))
  h.client.catalog.mockImplementation(({ intents }) => {
    const tool = intents[0]?.tool
    if (tool === 'solar-size-strings') {
      return Promise.resolve({ ok: true, status: 200, data: { families: [{ capabilities: [{ name: 'solar-size-strings',
        catalog_digest: sizingDigest,
        availability: { admission_checked: true, admission: { status_code: 200, error: null },
          entitled: true, engine_ready: true, implemented: true, input_ready: true, runnable: true,
          refusal_reasons: [] } }] }] } })
    }
    return Promise.resolve(catalog('solar-panel-groups', sizingConfirmed ? null : 'SIZING_CONFIRMATION_REQUIRED'))
  })

  const mounted = render(<ProjectSolarGraphForm {...h.props} sizingCatalogDigest={sizingDigest}
    onConfirmSizing={confirmSizing} onOpenSizing={openSizing} />)
  fireEvent.change(await screen.findByLabelText('Membership source'), { target: { value: 'discover' } })
  fireEvent.change(screen.getByLabelText('Maximum outline offset'), { target: { value: '0.75' } })
  fireEvent.change(screen.getByLabelText('Discovery alignment tolerance'), { target: { value: '0.05' } })

  const recovery = await screen.findByTestId('panel-groups-sizing-recovery')
  expect(recovery.textContent).toContain('Confirm the saved global string length (18 panels) to continue creating panel groups.')
  expect(feedback()).toContain('Confirm the saved string length before creating panel groups.')
  expect(screen.queryByText('This Solar request could not be checked. Refresh before continuing.')).toBeNull()
  expect(action().disabled).toBe(true)

  fireEvent.click(screen.getByRole('button', { name: 'Confirm string sizing' }))
  await waitFor(() => expect(confirmSizing).toHaveBeenCalledTimes(1))
  expect(confirmSizing.mock.calls[0][0]).toMatchObject({
    tool: 'solar-size-strings',
    catalogDigest: sizingDigest,
    params: { drawing_id: binding.drawing_id, expected_rev: 6, mode: 'manual-global', confirm: true },
  })
  expect(h.submit).not.toHaveBeenCalled()

  sizingConfirmed = true
  h.rev = 7
  const handoff = confirmSizing.mock.calls[0][1]
  mounted.rerender(<ProjectSolarGraphForm {...h.props} sizingCatalogDigest={sizingDigest}
    onConfirmSizing={confirmSizing} onOpenSizing={openSizing}
    projectOutcome={{
      meta: { binding: handoff.binding, authorityKey: handoff.authorityKey, tool: 'solar-size-strings',
        isCurrent: handoff.isCurrent, signal: handoff.signal },
      outcome: { jobId: job, state: 'succeeded', outputVersionId: output },
    }} />)
  await waitFor(() => expect(action().disabled).toBe(false))
  expect(screen.queryByTestId('panel-groups-sizing-recovery')).toBeNull()
})

it('offers Open string sizing when saved global string length is missing on SIZING_CONFIRMATION_REQUIRED', async () => {
  const h = harness('solar-panel-groups', 'SIZING_CONFIRMATION_REQUIRED')
  const openSizing = vi.fn()
  const graphContext = () => {
    const data = context(h.snapshot.binding, h.rev)
    data.intake.solar_design_graph.project.installation_design = 'Roof'
    data.intake.solar_design_graph.settings = {
      ...SEED_SETTINGS, id: 'leaf:settings:1', panels_in_sequence: 0, global_string_sizing_confirmed: false, extra: {},
    }
    data.intake.solar_design_graph.panels = [{ id: 'leaf:panel:1' }]
    data.intake.solar_design_graph.electrical_zones = []
    return data
  }
  h.client.readContext.mockImplementation(() => Promise.resolve({ ok: true, status: 200, data: graphContext() }))

  render(<ProjectSolarGraphForm {...h.props} sizingCatalogDigest={'sha256:' + 'e'.repeat(64)}
    onConfirmSizing={vi.fn()} onOpenSizing={openSizing} />)
  fireEvent.change(await screen.findByLabelText('Membership source'), { target: { value: 'discover' } })
  fireEvent.change(screen.getByLabelText('Maximum outline offset'), { target: { value: '0.75' } })
  fireEvent.change(screen.getByLabelText('Discovery alignment tolerance'), { target: { value: '0.05' } })

  const openButton = await screen.findByRole('button', { name: 'Open string sizing' })
  expect(screen.queryByRole('button', { name: 'Confirm string sizing' })).toBeNull()
  fireEvent.click(openButton)
  expect(openSizing).toHaveBeenCalledTimes(1)
})
