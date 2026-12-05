import React, { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { readFileSync } from 'node:fs'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, it, expect, vi } from 'vitest'
import ProjectSolarWorkspace, { PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES } from './ProjectSolarWorkspace.jsx'
import SolarFlowRail from './SolarFlowRail.jsx'
import ProjectSolarGraphForm from './ProjectSolarGraphForm.jsx'
import { PROJECT_SOLAR_WORKSPACE_LABELS, PROJECT_SOLAR_WORKSPACE_REASONS, projectSolarWorkspaceReason } from './ProjectSolarReadPanel.jsx'
import { SEED_SETTINGS } from './solarSettingsModel.js'
import ProjectGroundEstimatePanel, { estimateLineCents } from './ProjectGroundEstimatePanel.jsx'

// Discovery reads and status rendering have dedicated component tests.
vi.mock('./DrawingRoleProposal.jsx', () => ({
  default: () => <section data-testid="drawing-role-proposal" />,
}))

afterEach(cleanup)
afterEach(() => vi.restoreAllMocks())

const takeoffLine = (line_id, quantity, changes = {}) => ({ line_id, description: line_id,
  unit: 'ea', quantity, status: 'computed', priceable: true, ...changes })

function takeoffResult(lines) {
  const outcome = readResult('solar-takeoff')
  outcome.data.result.output = { summary: { schema: 'leaf.solar-takeoff.v1', lines } }
  return outcome
}

it('prices TEST decimals with half-even cents and refuses missing or nonpriceable values', () => {
  expect(estimateLineCents(takeoffLine('a', '1'), '0.005')).toBe(0n)
  expect(estimateLineCents(takeoffLine('a', '1'), '0.015')).toBe(2n)
  expect(estimateLineCents(takeoffLine('a', '3'), '0.335')).toBe(100n)
  expect(estimateLineCents(takeoffLine('a', '9007199254.741'), '1000000')).toBe(900719925474100000n)
  for (const rate of ['', '-1', '1e2', 'NaN', '1000000000001', '1'.repeat(41)]) {
    expect(estimateLineCents(takeoffLine('a', '1'), rate)).toBeNull()
  }
  expect(estimateLineCents(takeoffLine('a', null), '1')).toBeNull()
  expect(estimateLineCents(takeoffLine('a', '1', { status: 'not-computed' }), '1')).toBeNull()
  expect(estimateLineCents(takeoffLine('a', '1', { priceable: false }), '1')).toBeNull()
})

it('counts missing rates separately from unavailable quantities in a partial estimate', async () => {
  const h = fixture('solar-takeoff')
  h.client.readSolar.mockResolvedValue(takeoffResult([
    takeoffLine('zero', '0'), takeoffLine('missing', null), takeoffLine('invalid', '-1'),
    takeoffLine('excluded', '1', { priceable: false }), takeoffLine('later', '1', { status: 'not-computed' }),
  ]))
  h.mount({ openTool: h.row })
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  const input = await screen.findByLabelText('TEST rate USD zero')
  const breakdown = () => screen.getByLabelText('Unpriced line breakdown')
  expect(breakdown()).toHaveTextContent('Missing rates: 1')
  expect(breakdown()).toHaveTextContent('Unavailable quantities: 2')
  fireEvent.change(input, { target: { value: 'invalid' } })
  expect(breakdown()).toHaveTextContent('Missing rates: 0')
  expect(breakdown()).toHaveTextContent('Invalid rates: 1')
  fireEvent.change(input, { target: { value: '0' } })
  expect(breakdown()).toHaveTextContent('Invalid rates: 0')
  expect(screen.getByText('Priced subtotal (preview): $0.00')).toBeTruthy()
})

it('mounts the takeoff inspection host and edits preview rates without worker submission', async () => {
  const h = fixture('solar-takeoff')
  h.client.readSolar.mockResolvedValue(takeoffResult([
    takeoffLine('one', '1'), takeoffLine('two', '1'), takeoffLine('missing', null),
    takeoffLine('later', '1', { status: 'not-computed' }), takeoffLine('net', '1', { priceable: false }),
  ]))
  h.mount()
  h.inspect()
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  await screen.findByLabelText('TEST rate USD one')
  expect(screen.getAllByText('Unpriced')).toHaveLength(5)
  fireEvent.change(screen.getByLabelText('TEST rate USD one'), { target: { value: '0.005' } })
  fireEvent.change(screen.getByLabelText('TEST rate USD two'), { target: { value: '0.015' } })
  fireEvent.change(screen.getByLabelText('TEST rate USD missing'), { target: { value: '100' } })
  expect(screen.getByText('Priced subtotal (preview): $0.02')).toBeTruthy()
  expect(screen.getAllByText('Unpriced')).toHaveLength(3)
  fireEvent.change(screen.getByLabelText('TEST rate card version'), { target: { value: 'TEST-2' } })
  expect(screen.getByLabelText('TEST rate card version').value).toBe('TEST-2')
  fireEvent.change(screen.getByLabelText('TEST rate USD one'), { target: { value: '' } })
  expect(screen.getAllByText('Unpriced')).toHaveLength(4)
  expect(h.client.readSolar).toHaveBeenCalledWith(expect.objectContaining({ tool: 'solar-takeoff', catalogDigest: D, current: true }))
  expect(h.submit).not.toHaveBeenCalled()
})

it.each(['version', 'authority', 'catalog'])('retires a pending takeoff on %s change and rejects late output', async (change) => {
  const h = fixture('solar-takeoff'), pending = deferred()
  h.client.readSolar.mockReturnValue(pending.promise)
  const props = { tool: h.row, solarBinding: B, authorityKey: 'epoch-1', projectClient: h.client,
    projectCatalog: h.catalog, isCurrent: () => h.current }
  const view = render(<ProjectGroundEstimatePanel {...props} />)
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  const signal = h.client.readSolar.mock.calls[0][0].signal
  if (change === 'version') h.snapshot = { ...h.snapshot, binding: { ...B, input_version_id: JOB } }
  if (change === 'authority') h.snapshot = { ...h.snapshot, authorityKey: 'epoch-2' }
  if (change === 'catalog') h.epoch += 1
  act(() => h.emit())
  expect(signal.aborted).toBe(true)
  await act(async () => pending.resolve(takeoffResult([takeoffLine('late', '1')])))
  expect(screen.queryByLabelText('TEST rate USD late')).toBeNull()
  view.unmount()
  expect(h.listeners.size).toBe(0)
})

it('hides presented takeoff quantities when the catalog receipt changes', async () => {
  const h = fixture('solar-takeoff')
  h.client.readSolar.mockResolvedValue(takeoffResult([takeoffLine('old', '1')]))
  h.mount({ openTool: h.row })
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  await screen.findByLabelText('TEST rate USD old')
  h.catalogCurrent = false
  act(() => h.emit())
  expect(screen.queryByLabelText('TEST rate USD old')).toBeNull()
})

it('refuses oversized takeoff output and leaves invalid quantities unpriced', async () => {
  const h = fixture('solar-takeoff')
  h.client.readSolar.mockResolvedValue(takeoffResult(Array.from({ length: 129 }, (_, index) => takeoffLine(`line${index}`, '1'))))
  h.mount({ openTool: h.row })
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  await screen.findByText('The project quantity read was refused.')
  expect(screen.getByRole('region', { name: 'Ground estimate preview' }).querySelector('table')).toBeNull()
  h.client.readSolar.mockResolvedValue(takeoffResult([takeoffLine('invalid', '-1'), takeoffLine('long', '1'.repeat(41))]))
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  await screen.findByLabelText('TEST rate USD invalid')
  fireEvent.change(screen.getByLabelText('TEST rate USD invalid'), { target: { value: '1' } })
  expect(screen.getAllByText('Unpriced')).toHaveLength(2)
})

const B = {
  kind: 'project',
  organization_id: '11111111-1111-4111-8111-111111111111',
  project_id: '22222222-2222-4222-8222-222222222222',
  drawing_id: '33333333-3333-4333-8333-333333333333',
  input_version_id: '44444444-4444-4444-8444-444444444444',
}
const D = 'sha256:' + 'c'.repeat(64)
const STEP = ['solar-size-strings', 'solar-string-add', 'solar-string-multi-add',
  'solar-string-conductors', 'solar-assign-equipment']
const GRAPH = ['solar-panels-from-drawing', 'solar-panel-groups', 'solar-homeruns', 'solar-schedule', 'solar-feeders']
const READ = ['solar-string-data', 'solar-electrical-schedules', 'solar-cable-export']
const JOB = '55555555-5555-4555-8555-555555555555'
const accepted = () => ({ ok: true, status: 202, data: { job_id: JOB, status: 'submitted' } })
function Row(name, code = null) {
  return { name, label: name, catalog_digest: D, params: { type: 'object', properties: {} },
    availability: { admission_checked: true, admission: code === null ? { status_code: 200, error: null }
      : { status_code: 409, error: { reason_code: code, message: 'private message /srv/secret' } },
    entitled: true, engine_ready: true, implemented: true, input_ready: code === null, runnable: code === null,
    refusal_reasons: code === null ? [] : [code] } }
}
function context(graphless = false) {
  return { context: { organization_id: B.organization_id, project_id: B.project_id,
    drawing_id: B.drawing_id, input_version_id: B.input_version_id, head_version_id: B.input_version_id,
    is_head: true, intake_sha256: 'a'.repeat(64) },
  intake: graphless ? {} : { solar_design_graph: { rev: 6, settings: { ...SEED_SETTINGS },
    project: { name: 'Field', zip_code: '', latitude: null, longitude: null } }, solar_design_graph_sha256: 'b'.repeat(64) } }
}
function readResult(name) {
  const output = { result: 57.4, units: 'A' }
  return { ok: true, status: 200, data: { result: {
    schema: 'leaf.solar-project-read.v1', adapter: 'project-local-graph-read',
    organization_id: B.organization_id, project_id: B.project_id, drawing_id: B.drawing_id,
    input_version_id: B.input_version_id, input_intake_sha256: 'a'.repeat(64), graph_sha256: 'b'.repeat(64),
    tool: name, tool_manifest_sha256: D, graph_project_id: 'private-graph-project',
    head_version_id: B.input_version_id, is_head: true, current_required: true,
    request_sha256: 'e'.repeat(64), output_sha256: 'f'.repeat(64),
    output_bytes: Buffer.byteLength(JSON.stringify(output)), drawing_changed: false, output,
  } } }
}
function deferred() {
  let resolve
  const promise = new Promise((yes) => { resolve = yes })
  return { promise, resolve }
}
function fixture(name = STEP[0], { code = null, realGraph = false, rows = null } = {}) {
  const h = { row: Row(name, code), current: true, catalogCurrent: true, epoch: 0,
    snapshot: { binding: B, authorityKey: 'epoch-1' }, listeners: new Set(), graphless: false,
    rails: [], steps: [], graphs: [], local: null, code, realGraph, outcome: accepted() }
  h.rows = rows || [h.row]
  h.scopeController = new AbortController()
  h.key = vi.fn(() => 'intent-e2b')
  h.client = {
    getSnapshot: vi.fn(() => h.snapshot),
    subscribe: vi.fn((listener) => { h.listeners.add(listener); return () => h.listeners.delete(listener) }),
    captureCatalogScope: vi.fn(() => { const captured = h.epoch; return () => captured === h.epoch }),
    readContext: vi.fn(async () => ({ ok: true, status: 200, data: context(h.graphless) })),
    prepareRun: vi.fn((request) => Object.freeze({ binding: B, authorityKey: 'epoch-1', tool: request.tool,
      params: request.params, catalogDigest: request.catalogDigest, idempotencyKey: request.idempotencyKey })),
    catalog: vi.fn(async () => ({ ok: true, status: 200, data: { families: [{ capabilities: [Row(name, h.code)] }] } })),
    readSolar: vi.fn(async ({ tool }) => readResult(tool)), downloadArtifact: vi.fn(),
    submitRun: vi.fn(), dispose: vi.fn(), cancel: vi.fn(), readIntake: vi.fn(), readVersions: vi.fn(),
  }
  h.catalog = { binding: B, authorityKey: 'epoch-1', client: h.client,
    families: [{ capabilities: h.rows }], isCurrent: () => h.catalogCurrent }
  h.submit = vi.fn(() => Promise.resolve(h.outcome))
  h.close = vi.fn()
  h.flow = vi.fn()
  function Rail(props) {
    h.rails.push(props)
    return <nav data-testid="recorded-rail">
      {h.rows.map((row, index) => <button key={index} disabled={!props.onOpenStep || props.busy}
        onClick={() => props.onOpenStep?.(row)}>{'Rail ' + (row && typeof row === 'object' ? row.name : 'invalid')}</button>)}
      <button onClick={() => props.onFlowChange('outputs')}>Switch flow</button>
    </nav>
  }
  function RecordingHost({ kind, props }) {
    const [draft, setDraft] = useState('')
    const local = useRef(null)
    if (!local.current) local.current = { controller: new AbortController(), alive: true }
    h.local = local.current
    useEffect(() => () => { local.current.alive = false; local.current.controller.abort() }, [])
    return <section data-testid={'recorded-' + kind}>
      <input aria-label="Fixture draft" value={draft} onChange={(event) => setDraft(event.target.value)} />
      <button disabled={props.busy || !props.onProjectSubmit} onClick={() => props.onProjectSubmit?.(
        h.intent(), { binding: B, authorityKey: 'epoch-1', signal: local.current.controller.signal,
          isCurrent: () => local.current.alive })}>Submit fixture</button>
      <button onClick={props.onClose}>Close</button>
    </section>
  }
  function Editor(props) {
    h.steps.push(props)
    return <RecordingHost kind="step" props={props} />
  }
  function Graph(props) {
    h.graphs.push(props)
    return realGraph ? <ProjectSolarGraphForm {...props} /> : <RecordingHost kind="graph" props={props} />
  }
  h.props = { solarBinding: B, authorityKey: 'epoch-1', projectClient: h.client, projectCatalog: h.catalog,
    isCurrent: () => h.current, FlowRail: Rail, StepEditor: Editor, GraphForm: Graph, openTool: null,
    onOpenTool: vi.fn((row) => h.update({ openTool: row })), onClose: h.close, onFlowChange: h.flow,
    newProjectIntentKey: h.key, onProjectSubmit: h.submit, busy: false,
    projectRunMemory: null, projectPending: null, projectOutcome: null, submissionSignal: h.scopeController.signal }
  h.intent = () => h.client.prepareRun({ tool: h.props.openTool.name,
    params: { drawing_id: B.drawing_id, expected_rev: 6 }, catalogDigest: D, idempotencyKey: 'intent-e2b' })
  h.mount = (changes = {}) => { h.props = { ...h.props, ...changes }; h.view = render(<ProjectSolarWorkspace {...h.props} />); return h.view }
  h.update = (changes = {}) => { h.props = { ...h.props, ...changes }; h.view.rerender(<ProjectSolarWorkspace {...h.props} />) }
  h.open = (row = h.row) => fireEvent.click(screen.getByRole('button', { name: 'Rail ' + row.name }))
  h.inspect = (row = h.row) => fireEvent.click(screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS[row.name] || row.label || row.name }))
  h.emit = () => { for (const listener of [...h.listeners]) listener() }
  return h
}
const last = (values) => values[values.length - 1]

function savedEstimateFixture() {
  const lines = [takeoffLine('panels', '2.000'), takeoffLine('missing', null), takeoffLine('no-rate', '3')]
    .map((line) => ({ ...line, category: 'equipment', reason: null, source: {} }))
  const rate_card = { schema: 'leaf.solar-estimate-rate-card.v1', label: 'TEST RATES', currency: 'USD',
    version: 'TEST-saved', rates: [{ line_id: 'panels', unit: 'ea', rate: '1.005' }] }
  return { schema: 'leaf.solar-estimate.v1', label: 'TEST RATES', currency: 'USD', rate_version: rate_card.version,
    complete: false, priced_subtotal: '2.01', unpriced_count: 2, content_sha256: 'a'.repeat(64),
    takeoff_sha256: 'b'.repeat(64), rate_card_sha256: 'c'.repeat(64), source_binding: {
      organization_id: B.organization_id, project_id: B.project_id, drawing_id: B.drawing_id,
      input_version_id: B.input_version_id, graph_sha256: 'd'.repeat(64), intake_sha256: 'e'.repeat(64) },
    takeoff: { schema: 'leaf.solar-takeoff.v1', complete: false, source: { project_id: B.project_id,
      drawing_id: B.drawing_id, graph_sha256: 'd'.repeat(64), drawing_version: 1 }, lines }, rate_card,
    lines: lines.map((line, index) => ({ ...line, rate: index === 0 ? '1.005' : null,
      amount: index === 0 ? '2.01' : null, pricing_reason: index === 0 ? null : index === 1 ? 'QUANTITY_MISSING' : 'RATE_MISSING' })) }
}
function estimateControlsFixture() {
  const h = fixture('solar-takeoff'), estimate = savedEstimateFixture()
  const publication = { organization_id: B.organization_id, project_id: B.project_id, drawing_id: B.drawing_id,
    parent_version_id: B.input_version_id, request_id: JOB, drawing_version: {
      version_id: JOB, org_id: B.organization_id, project_id: B.project_id, drawing_id: B.drawing_id } }
  h.saved = { schema: 'leaf.project-estimate.v1', saved: true, organization_id: B.organization_id,
    project_id: B.project_id, drawing_id: B.drawing_id, input_version_id: B.input_version_id,
    content_sha256: estimate.content_sha256, estimate }
  h.snapshot = { ...h.snapshot, ownsCheckout: true }
  h.key.mockReturnValue(JOB)
  h.published = vi.fn(async () => true)
  h.client.readEstimate = vi.fn(async () => ({ ok: true, data: { result: { ...h.saved, saved: false } } }))
  h.client.saveEstimate = vi.fn(async () => ({ ok: true, data: { result: {
    schema: 'leaf.project-estimate.v1', saved: true, estimate, content_sha256: estimate.content_sha256, publication } } }))
  h.client.acquireCheckout = vi.fn(async () => { h.snapshot = { ...h.snapshot, ownsCheckout: true }; h.emit(); return { ok: true } })
  h.client.exportEstimate = vi.fn(async () => ({ ok: true, data: { bytes: new TextEncoder().encode(JSON.stringify(estimate)) } }))
  h.client.readSolar.mockResolvedValue(takeoffResult(estimate.takeoff.lines))
  h.mountEstimate = () => h.mount({ openTool: h.row, onEstimatePublished: h.published })
  h.draft = async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
    await screen.findByLabelText('TEST rate USD panels')
    fireEvent.change(screen.getByLabelText('TEST rate USD panels'), { target: { value: '1.005' } })
  }
  return h
}

const quoteBasis = { price_basis: '1000', basis_unit: 'ea' }
const quoteMinimum = { minimum_amount: '25.00', minimum_semantics: 'per_line_floor_after_rounding' }
const quoteIncrement = { increment: '1/3', increment_semantics: 'ceil_quantity_before_pricing' }
const quoteTiers = [{ up_to: 1000, rate: '40' }, { up_to: null, rate: '30' }]
const anniversaryPolicy = (base_date, as_of) => ({
  base_date, as_of, annual_basis_points: 1000, compound: 'anniversary', rounding: 'half_even_final_cent',
})

it.each([
  ['minimum binds', '2', { ...quoteBasis, ...quoteMinimum }, '25.00', '25.00'],
  ['one basis', '1000', { ...quoteBasis, ...quoteMinimum }, '40.00', '50.00'],
  ['fractional basis', '1500', { ...quoteBasis, ...quoteMinimum }, '60.00', '75.00'],
  ['half-cent rounds down to even', '0.1', quoteBasis, '0.00', '0.00'],
  ['half-cent rounds up to even', '0.3', quoteBasis, '0.01', '0.02'],
  ['fractional billing increment', '1000.1', { ...quoteBasis, ...quoteIncrement }, '40.01', '50.02'],
  ['volume tiers', '1000.1', { ...quoteBasis, ...quoteIncrement, tiers: quoteTiers, tier_mode: 'volume' }, '30.01', '30.01'],
  ['marginal tiers', '1000.1', { ...quoteBasis, ...quoteIncrement, tiers: quoteTiers, tier_mode: 'marginal' }, '40.01', '40.01'],
  ['base day', '1000', quoteBasis, '40.00', '50.00', anniversaryPolicy('2024-02-29', '2024-02-29')],
  ['before leap-day anniversary', '1000', quoteBasis, '40.00', '50.00', anniversaryPolicy('2024-02-29', '2025-02-27')],
  ['leap-day anniversary', '1000', quoteBasis, '44.00', '55.00', anniversaryPolicy('2024-02-29', '2025-02-28')],
  ['three anniversaries', '1000', quoteBasis, '53.24', '66.55', anniversaryPolicy('2024-02-29', '2027-02-28')],
  ['minimum after escalation', '2', { ...quoteBasis, ...quoteMinimum }, '25.00', '25.00',
    anniversaryPolicy('2024-02-29', '2027-02-28')],
  ['tier selected before billing and then escalated', '1000.1', { ...quoteBasis, ...quoteIncrement,
    tiers: [{ up_to: '1000.1', rate: '40' }, quoteTiers[1]], tier_mode: 'volume', tier_quantity_basis: 'measured',
  }, '44.01', '44.01', anniversaryPolicy('2024-02-29', '2025-02-28')],
])('preserves reopened quote terms when editing the rate card (%s)', async (
  name, quantity, terms, savedSubtotal, editedSubtotal, escalation,
) => {
  const h = estimateControlsFixture()
  const estimate = h.saved.estimate
  estimate.takeoff.lines[0].quantity = quantity
  estimate.lines[0].quantity = quantity
  estimate.lines[0].rate = '40'
  estimate.lines[0].amount = savedSubtotal
  estimate.priced_subtotal = savedSubtotal
  Object.assign(estimate.rate_card.rates[0], { ...terms, rate: '40' })
  if (escalation) estimate.rate_card.cost_escalation = escalation
  const retry = name === 'tier selected before billing and then escalated'
  if (retry) h.client.saveEstimate.mockResolvedValueOnce({ ok: false, status: null, reason: 'SIP_R7_TIMEOUT' })

  h.mountEstimate()
  h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
  fireEvent.click(screen.getByRole('button', { name: 'Reopen saved estimate' }))
  await screen.findByText('Saved estimate reopened.')
  expect(screen.getByText(`Priced subtotal (preview): $${savedSubtotal}`)).toBeTruthy()
  const rate = screen.getByLabelText('TEST rate USD panels')
  expect(rate.value).toBe('40')
  fireEvent.change(rate, { target: { value: '50' } })
  expect(screen.getByText(`Priced subtotal (preview): $${editedSubtotal}`)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
  await waitFor(() => expect(h.client.saveEstimate).toHaveBeenCalledTimes(1))
  const first = h.client.saveEstimate.mock.calls[0][0]
  expect(first.rateCard.cost_escalation).toEqual(escalation)
  expect(first.rateCard.rates).toEqual([
    { line_id: 'panels', unit: 'ea', rate: '50', ...terms },
  ])
  if (retry) {
    await screen.findByText('Save outcome unknown. Retry Save estimate with the unchanged card.')
    fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
    await waitFor(() => expect(h.client.saveEstimate).toHaveBeenCalledTimes(2))
    const second = h.client.saveEstimate.mock.calls[1][0]
    expect(second.requestId).toBe(first.requestId)
    expect(second.rateCard).toBe(first.rateCard)
    expect(h.key).toHaveBeenCalledTimes(1)
  }
})

it.each([
  [0, 0, 0, 3000, '$0.00', '$30.00'],
  [750, 0, 225, 2775, '$2.25', '$27.75'],
  [750, 100, 125, 2875, '$1.25', '$28.75'],
  [750, 225, 0, 3000, '$0.00', '$30.00'],
])('shows saved retainage at %i basis points with %i cents released', async (
  basisPoints, released, withheld, payable, heldLabel, payableLabel,
) => {
  const h = estimateControlsFixture()
  const estimate = h.saved.estimate
  const policy = { contract_basis: 'priced_subtotal', withhold_basis_points: basisPoints, released_cents: released }
  estimate.rate_card.retainage = policy
  estimate.priced_subtotal = '30.00'
  estimate.payment = { withheld_cents: withheld, payable_cents: payable }
  h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
  h.client.saveEstimate.mockResolvedValueOnce({ ok: false, status: null, reason: 'SIP_R7_TIMEOUT' })

  h.mountEstimate()
  fireEvent.click(screen.getByRole('button', { name: 'Reopen saved estimate' }))
  await screen.findByText('Saved estimate reopened.')
  const paymentText = `Saved retainage withheld: ${heldLabel}. Saved payable: ${payableLabel}.`
  expect(screen.getByText(/Saved subtotal: 30.00 USD/)).toBeTruthy()
  expect(screen.getByText(paymentText)).toBeTruthy()
  fireEvent.change(screen.getByLabelText('TEST rate USD panels'), { target: { value: '50' } })
  expect(screen.getByText(paymentText)).toBeTruthy()
  const save = screen.getByRole('button', { name: 'Save estimate' })
  fireEvent.click(save)
  await screen.findByText('Save outcome unknown. Retry Save estimate with the unchanged card.')
  const first = h.client.saveEstimate.mock.calls[0][0]
  expect(first.rateCard.retainage).toEqual(policy)
  expect(Object.isFrozen(first.rateCard.retainage)).toBe(true)
  fireEvent.click(save)
  await waitFor(() => expect(h.client.saveEstimate).toHaveBeenCalledTimes(2))
  const second = h.client.saveEstimate.mock.calls[1][0]
  expect(second.requestId).toBe(first.requestId)
  expect(second.rateCard).toBe(first.rateCard)
  await waitFor(() => expect(h.published).toHaveBeenCalledTimes(1))
})

it.each([
  ['additive', 1250, 800, '3.75', '2.40', '36.15', '$120.50', '$8.00'],
  ['sequential', 1250, 800, '3.75', '2.70', '36.45', '$121.50', '$9.00'],
  ['sequential', 0, 0, '0.00', '0.00', '30.00', '$100.00', '$0.00'],
  ['sequential', 15, 15, '0.04', '0.05', '30.09', '$100.30', '$0.15'],
])('shows and preserves %s overhead and profit at %i and %i basis points', async (
  method, overheadBps, profitBps, overhead, profit, savedTotal, editedTotal, editedProfit,
) => {
  const h = estimateControlsFixture()
  const estimate = h.saved.estimate
  const policy = { method, overhead_bps: overheadBps, profit_bps: profitBps,
    order: ['overhead', 'profit'], rounding: 'half_even_each_charge' }
  estimate.rate_card.overhead_profit = policy
  estimate.rate_card.rates[0].rate = '15'
  estimate.lines[0].amount = '30.00'
  estimate.priced_subtotal = savedTotal
  estimate.lines.push({ line_id: 'estimate.overhead', amount: overhead }, { line_id: 'estimate.profit', amount: profit })
  h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
  h.client.saveEstimate.mockResolvedValueOnce({ ok: false, status: null, reason: 'SIP_R7_TIMEOUT' })

  h.mountEstimate()
  fireEvent.click(screen.getByRole('button', { name: 'Reopen saved estimate' }))
  await screen.findByText('Saved estimate reopened.')
  const charge = (name) => within(screen.getByRole('row', { name: new RegExp('^' + name + ' ') })).getAllByRole('cell').at(-1)
  expect(charge('Overhead')).toHaveTextContent('$' + overhead)
  expect(charge('Profit')).toHaveTextContent('$' + profit)
  expect(screen.getByText('Priced subtotal (preview): $' + savedTotal)).toBeTruthy()

  fireEvent.change(screen.getByLabelText('TEST rate USD panels'), { target: { value: '50' } })
  expect(charge('Profit')).toHaveTextContent(editedProfit)
  expect(screen.getByText('Priced subtotal (preview): ' + editedTotal)).toBeTruthy()
  const save = screen.getByRole('button', { name: 'Save estimate' })
  fireEvent.click(save)
  await screen.findByText('Save outcome unknown. Retry Save estimate with the unchanged card.')
  const first = h.client.saveEstimate.mock.calls[0][0]
  expect(first.rateCard.overhead_profit).toEqual(policy)
  expect(Object.isFrozen(first.rateCard.overhead_profit.order)).toBe(true)
  expect(Object.isFrozen(first.rateCard.overhead_profit)).toBe(true)
  fireEvent.click(save)
  await waitFor(() => expect(h.client.saveEstimate).toHaveBeenCalledTimes(2))
  const second = h.client.saveEstimate.mock.calls[1][0]
  expect(second.requestId).toBe(first.requestId)
  expect(second.rateCard).toBe(first.rateCard)
  await waitFor(() => expect(h.published).toHaveBeenCalledTimes(1))
})

it.each([
  [450, '$180.00', '$200.00'], [480, '$192.00', '$212.00'], [510, '$210.00', '$230.00'],
])('prices %i worked minutes in the estimate editor and saves the shift terms', async (minutes, labor, total) => {
  const h = estimateControlsFixture()
  h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
  h.client.saveEstimate.mockResolvedValueOnce({ ok: false, status: null, reason: 'SIP_R7_TIMEOUT' })
  h.mountEstimate()
  fireEvent.click(screen.getByRole('button', { name: 'Reopen saved estimate' }))
  await screen.findByText('Saved estimate reopened.')
  fireEvent.click(screen.getByRole('button', { name: 'Add shift labor' }))
  const save = screen.getByRole('button', { name: 'Save estimate' })
  const duration = screen.getByLabelText('Worked minutes')
  fireEvent.change(duration, { target: { value: '' } })
  expect(save).toBeDisabled()
  fireEvent.change(duration, { target: { value: String(minutes) } })
  fireEvent.change(screen.getByLabelText('Ordinary hourly rate (cents)'), { target: { value: '2400' } })
  fireEvent.change(screen.getByLabelText('TEST rate USD panels'), { target: { value: '10' } })
  expect(within(screen.getByRole('row', { name: /^Shift labor / })).getAllByRole('cell').at(-1)).toHaveTextContent(labor)
  expect(screen.getByText('Priced subtotal (preview): ' + total)).toBeTruthy()
  fireEvent.click(save)
  await screen.findByText('Save outcome unknown. Retry Save estimate with the unchanged card.')
  const first = h.client.saveEstimate.mock.calls[0][0]
  expect(first.rateCard.overtime).toEqual({ worked_minutes: minutes, ordinary_hour_cents: 2400,
    threshold_minutes: 480, extra_premium_percent: 50 })
  expect(Object.isFrozen(first.rateCard.overtime)).toBe(true)
  expect(duration).toBeDisabled()
  fireEvent.click(save)
  await waitFor(() => expect(h.client.saveEstimate).toHaveBeenCalledTimes(2))
  expect(h.client.saveEstimate.mock.calls[1][0].rateCard).toBe(first.rateCard)
})

it.each([
  ['first window', '2026-01-15T12:00', '10', '$20.00', null],
  ['shared boundary', '2026-02-01T00:00', '20', '$40.00', null],
  ['gap at exclusive end', '2026-03-01T00:00', '', '$0.00', 'Dates without a rate: 1'],
  ['overlap', '2026-04-15T00:00', '', '$0.00', 'Overlapping rate windows: 1'],
])('reopens and reprices dated rate cards at the %s', async (name, date, expectedRate, subtotal, breakdown) => {
  const h = estimateControlsFixture()
  const estimate = h.saved.estimate
  const asOf = '2026-01-15T12:00:00Z'
  const makeWindow = (rate, start, end, unit = 'ea') =>
    ({ line_id: 'panels', unit, rate, start: start + 'T00:00:00Z', end: end + 'T00:00:00Z' })
  const rates = [
    makeWindow('10', '2026-01-01', '2026-02-01'),
    makeWindow('20', '2026-02-01', '2026-03-01'),
    makeWindow('88', '2026-01-01', '2026-06-01', 'ft'),
    makeWindow('30', '2026-04-01', '2026-05-01'),
    makeWindow('40', '2026-04-10', '2026-05-10'),
  ]
  Object.assign(estimate.rate_card, { as_of: asOf, rates })
  estimate.lines[0].amount = '20.00'
  estimate.priced_subtotal = '20.00'
  h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
  h.client.saveEstimate.mockResolvedValueOnce({ ok: false, status: null, reason: 'SIP_R7_TIMEOUT' })

  h.mountEstimate()
  fireEvent.click(screen.getByRole('button', { name: 'Reopen saved estimate' }))
  await screen.findByText('Saved estimate reopened.')
  const effectiveDate = screen.getByLabelText('Effective date and time (UTC)')
  const rate = screen.getByLabelText('TEST rate USD panels')
  expect(rate.value).toBe('10')
  fireEvent.change(effectiveDate, { target: { value: date } })
  expect(rate.value).toBe(expectedRate)
  expect(screen.getByText('Priced subtotal (preview): ' + subtotal)).toBeTruthy()
  if (breakdown) expect(screen.getByText(breakdown)).toBeTruthy()
  if (!expectedRate) expect(rate).toBeDisabled()
  const save = screen.getByRole('button', { name: 'Save estimate' })
  if (name === 'overlap') {
    expect(save).toBeDisabled()
    fireEvent.click(save)
    expect(h.client.saveEstimate).not.toHaveBeenCalled()
    return
  }
  if (expectedRate) fireEvent.change(rate, { target: { value: '11' } })
  fireEvent.click(save)
  await screen.findByText('Save outcome unknown. Retry Save estimate with the unchanged card.')
  const first = h.client.saveEstimate.mock.calls[0][0]
  expect(first.rateCard.as_of).toBe(date + ':00Z')
  expect(first.rateCard.rates).toEqual(rates.map((row) => row.rate === expectedRate ? { ...row, rate: '11' } : row))
  expect(effectiveDate).toBeDisabled()
  fireEvent.click(save)
  await waitFor(() => expect(h.client.saveEstimate).toHaveBeenCalledTimes(2))
  const second = h.client.saveEstimate.mock.calls[1][0]
  expect(second.requestId).toBe(first.requestId)
  expect(second.rateCard).toBe(first.rateCard)
})

it('saves through the validated callback boundary, reopens all saved quantities and exports exact Blob bytes', async () => {
  const h = estimateControlsFixture(), blobs = []
  const oldCreate = URL.createObjectURL, oldRevoke = URL.revokeObjectURL
  URL.createObjectURL = vi.fn((blob) => { blobs.push(blob); return 'blob:estimate' })
  URL.revokeObjectURL = vi.fn()
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  try {
    h.mountEstimate(); await h.draft()
    fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
    await waitFor(() => expect(h.published).toHaveBeenCalledTimes(1))
    expect(h.client.saveEstimate.mock.calls[0][0]).toMatchObject({ requestId: JOB, catalogDigest: D,
      rateCard: { rates: [{ line_id: 'panels', unit: 'ea', rate: '1.005' }] } })
    expect(h.published.mock.calls[0][1]).toEqual(B)
    expect(h.published.mock.calls[0][2]()).toBe(true)
    h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
    fireEvent.click(screen.getByRole('button', { name: 'Reopen saved estimate' }))
    await screen.findByText('Saved estimate reopened.')
      expect(screen.getByLabelText('Unpriced line breakdown')).toHaveTextContent('Missing rates: 1')
      expect(screen.getByLabelText('Unpriced line breakdown')).toHaveTextContent('Unavailable quantities: 1')
    expect(screen.getByLabelText('TEST rate card version').value).toBe('TEST-saved')
    expect(screen.getByText('2.000')).toBeTruthy()
    expect(screen.getAllByText('Unpriced')).toHaveLength(2)
    expect(screen.getByText(/Saved subtotal: 2.01 USD/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Export saved estimate' }))
    await waitFor(() => expect(click).toHaveBeenCalledTimes(1))
    const exported = await new Promise((resolve) => {
      const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.readAsText(blobs[0])
    })
    expect(exported).toBe(JSON.stringify(h.saved.estimate))
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:estimate')
    fireEvent.change(screen.getByLabelText('TEST rate USD panels'), { target: { value: '7' } })
    expect(screen.getByRole('button', { name: 'Export saved estimate' }).disabled).toBe(true)
  } finally { URL.createObjectURL = oldCreate; URL.revokeObjectURL = oldRevoke }
})

it('offers checkout for save while allowing a reader to reopen and export', async () => {
  const h = estimateControlsFixture()
  h.snapshot = { ...h.snapshot, ownsCheckout: false }
  h.mountEstimate(); await h.draft()
  fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
  await screen.findByText('Check out drawing before saving an estimate.')
  expect(h.client.saveEstimate).not.toHaveBeenCalled()
  h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
  fireEvent.click(screen.getByRole('button', { name: 'Reopen saved estimate' }))
  await screen.findByText('Saved estimate reopened.')
  expect(screen.getByRole('button', { name: 'Export saved estimate' }).disabled).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: 'Check out drawing' }))
  await waitFor(() => expect(h.client.acquireCheckout).toHaveBeenCalledTimes(1))
})

it.each(['refused', 'ambiguous'])('keeps drafts after a %s save and reuses the original ambiguous nonce', async (kind) => {
  const h = estimateControlsFixture()
  h.client.saveEstimate.mockResolvedValueOnce({ ok: false, status: kind === 'refused' ? 409 : null,
    reason: kind === 'refused' ? 'ESTIMATE_SOURCE_CHANGED' : 'SIP_R7_TIMEOUT' })
  h.mountEstimate(); await h.draft()
  fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
  await screen.findByText(kind === 'refused' ? 'Estimate save was refused. Your rates are retained.' :
    'Save outcome unknown. Retry Save estimate with the unchanged card.')
  expect(screen.getByLabelText('TEST rate USD panels').value).toBe('1.005')
  expect(screen.getByLabelText('TEST rate USD panels').disabled).toBe(kind === 'ambiguous')
  if (kind === 'ambiguous') {
    const first = h.client.saveEstimate.mock.calls[0][0]
    fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
    await waitFor(() => expect(h.published).toHaveBeenCalledTimes(1))
    expect(h.key).toHaveBeenCalledTimes(1)
    expect(h.client.saveEstimate.mock.calls[1][0]).toMatchObject({ requestId: first.requestId, rateCard: first.rateCard })
  }
})

it('retains a known saved receipt if publication seating fails', async () => {
  const h = estimateControlsFixture()
  h.published.mockRejectedValue(new Error('hydrate failed'))
  h.mountEstimate(); await h.draft()
  fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
  await screen.findByText(new RegExp(`Estimate saved as version ${JOB}.*selection was not changed`))
  expect(screen.getByText(/Saved content hash:/)).toBeTruthy()
})

it('aborts late save and export on lost scope and cleans up listeners on unmount', async () => {
  const h = estimateControlsFixture(), pending = deferred()
  h.client.saveEstimate.mockReturnValue(pending.promise)
  h.mountEstimate(); await h.draft()
  fireEvent.click(screen.getByRole('button', { name: 'Save estimate' }))
  const signal = h.client.saveEstimate.mock.calls[0][0].signal
  h.current = false
  act(() => h.emit())
  expect(signal.aborted).toBe(true)
  await act(async () => pending.resolve({ ok: true, data: { result: h.saved } }))
  expect(h.published).not.toHaveBeenCalled()
  expect(screen.queryByLabelText('TEST rate USD panels')).toBeNull()
  h.view.unmount()
  expect(h.listeners.size).toBe(0)
})

it('preserves same-source drafts while refreshing quantity proof and clears drafts for a new version', async () => {
  const h = estimateControlsFixture()
  const props = { tool: h.row, solarBinding: B, authorityKey: 'epoch-1', projectClient: h.client,
    projectCatalog: h.catalog, isCurrent: () => h.current, newProjectIntentKey: h.key }
  const view = render(<ProjectGroundEstimatePanel {...props} />)
  await h.draft()
  fireEvent.change(screen.getByLabelText('TEST rate card version'), { target: { value: 'draft-version' } })
  h.epoch += 1
  act(() => h.emit())
  expect(screen.queryByLabelText('TEST rate USD panels')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  await screen.findByLabelText('TEST rate USD panels')
  expect(screen.getByLabelText('TEST rate USD panels').value).toBe('1.005')
  expect(screen.getByLabelText('TEST rate card version').value).toBe('draft-version')
  const next = { ...B, input_version_id: JOB }
  h.snapshot = { ...h.snapshot, binding: next }
  h.catalog = { ...h.catalog, binding: next }
  const outcome = takeoffResult(savedEstimateFixture().takeoff.lines)
  outcome.data.result.input_version_id = JOB
  h.client.readSolar.mockResolvedValue(outcome)
  view.rerender(<ProjectGroundEstimatePanel {...props} solarBinding={next} projectCatalog={h.catalog} />)
  expect(screen.queryByLabelText('TEST rate USD panels')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Read project quantities' }))
  await screen.findByLabelText('TEST rate USD panels')
  expect(screen.getByLabelText('TEST rate USD panels').value).toBe('')
  expect(screen.getByLabelText('TEST rate card version').value).toBe('TEST-1')
})

it('aborts a pending export on unmount before creating any download', async () => {
  const h = estimateControlsFixture(), pending = deferred()
  h.client.readEstimate.mockResolvedValue({ ok: true, data: { result: h.saved } })
  h.client.exportEstimate.mockReturnValue(pending.promise)
  h.mountEstimate()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Export saved estimate' }).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Export saved estimate' }))
  const options = h.client.exportEstimate.mock.calls[0][0]
  h.view.unmount()
  expect(options.signal.aborted).toBe(true)
  expect(options.isCurrent()).toBe(false)
  await act(async () => pending.resolve({ ok: true, data: { bytes: new Uint8Array([123, 125]) } }))
  expect(h.listeners.size).toBe(0)
})

it('hosts engineering reconciliation in the admitted project scope and removes it when stale', async () => {
  const h = fixture()
  h.mount()
  expect(screen.getByRole('region', { name: 'Engineering reconciliation' })).toBeTruthy()
  expect(h.client.readContext).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Read saved design' }))
  await screen.findByText(/Saved design unavailable/)
  expect(h.client.readContext).toHaveBeenCalledWith({ signal: expect.any(AbortSignal) })
  h.current = false
  act(() => h.emit())
  expect(screen.queryByRole('region', { name: 'Engineering reconciliation' })).toBeNull()
  expect(h.submit).not.toHaveBeenCalled()
})

it('S02 focuses recovery once when an active editor is removed by lost authority', async () => {
  vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  const h = fixture('solar-panel-groups')
  h.mount({ openTool: h.row })
  screen.getByLabelText('Fixture draft').focus()
  h.current = false
  h.update()
  const recovery = screen.getByText(PROJECT_SOLAR_WORKSPACE_REASONS.scope_stale)
  await waitFor(() => expect(document.activeElement).toBe(recovery))
  render(<button>Other workspace control</button>)
  const other = screen.getByRole('button', { name: 'Other workspace control' })
  other.focus()
  h.update()
  expect(document.activeElement).toBe(other)
  expect(h.submit).not.toHaveBeenCalled()
})

it('S02 preserves focus outside the editor when authority expires', () => {
  vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  const h = fixture('solar-panel-groups')
  h.mount({ openTool: h.row })
  render(<button>Other workspace control</button>)
  const other = screen.getByRole('button', { name: 'Other workspace control' })
  other.focus()
  h.current = false
  h.update()
  expect(document.activeElement).toBe(other)
  expect(h.submit).not.toHaveBeenCalled()
})

it('S02 leaves other Solar editor focus behavior unchanged', () => {
  vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  const h = fixture('solar-string-add')
  h.mount({ openTool: h.row })
  screen.getByLabelText('Fixture draft').focus()
  h.current = false
  h.update()
  expect(document.activeElement).not.toBe(screen.getByText(PROJECT_SOLAR_WORKSPACE_REASONS.scope_stale))
  expect(h.submit).not.toHaveBeenCalled()
})

it('S02 does not focus a different drawing recovery notice after a context switch', () => {
  vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  const h = fixture('solar-panel-groups')
  h.mount({ openTool: h.row })
  screen.getByLabelText('Fixture draft').focus()
  const next = { ...B, drawing_id: '66666666-6666-4666-8666-666666666666' }
  h.snapshot = { ...h.snapshot, binding: next }
  h.current = false
  h.update({ solarBinding: next })
  const recovery = screen.getByText(PROJECT_SOLAR_WORKSPACE_REASONS.scope_stale)
  expect(document.activeElement).not.toBe(recovery)
  expect(h.submit).not.toHaveBeenCalled()
})

function solveDraftFixture() {
  const h = fixture('solar-solve-proposal')
  h.row.params = { type: 'object', properties: { grant_ref: { type: 'string' } } }
  return h
}

it('hosts canonical SolarEdge upload and report without falling back to standalone editors', async () => {
  const h = fixture('solar-solaredge-accept')
  h.client.uploadSolarEdgePdf = vi.fn()
  h.client.reportSolarEdgePdf = vi.fn()
  h.mount({ openTool: h.row })
  expect(await screen.findByLabelText('SolarEdge layout PDF')).toBeTruthy()
  expect(h.client.readContext).toHaveBeenCalledTimes(1)
  expect(h.steps).toHaveLength(0)
  expect(h.graphs).toHaveLength(0)
  expect(h.client.submitRun).not.toHaveBeenCalled()
  expect(h.submit).not.toHaveBeenCalled()
})

it('restores typed Solve values after a same-owner scope_stale remount', () => {
  const h = solveDraftFixture()
  h.mount({ openTool: h.row })
  const frame = screen.getByLabelText('Frame')
  const grant = screen.getByLabelText('Grant ref')
  fireEvent.change(frame, { target: { value: 'kept-frame' } })
  fireEvent.change(grant, { target: { value: 'kept-grant' } })
  fireEvent.change(screen.getByLabelText('Phase'), { target: { value: '1' } })
  h.current = false
  h.update()
  expect(screen.queryByLabelText('Frame')).toBeNull()
  expect(h.view.container.querySelector('.project-solar-workspace-editor')).toBeNull()
  expect(screen.getByRole('status')).toHaveTextContent(PROJECT_SOLAR_WORKSPACE_REASONS.scope_stale)
  const fresh = { ...h.row, catalog_digest: 'sha256:' + 'd'.repeat(64),
    params: { properties: { grant_ref: { type: 'string' } }, type: 'object' } }
  h.rows = [fresh]
  h.current = true
  h.epoch += 1
  h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: [fresh] }] } })
  expect(screen.getByLabelText('Frame')).not.toBe(frame)
  expect(screen.getByLabelText('Grant ref')).not.toBe(grant)
  expect(screen.getByLabelText('Frame')).toBeEnabled()
  expect(screen.getByLabelText('Frame').value).toBe('kept-frame')
  expect(screen.getByLabelText('Grant ref').value).toBe('kept-grant')
  expect(screen.getByLabelText('Phase').value).toBe('1')
  h.open(fresh)
  expect(screen.getByLabelText('Frame').value).toBe('kept-frame')
  expect(screen.getByLabelText('Grant ref').value).toBe('kept-grant')
  expect(h.submit).not.toHaveBeenCalled()
})

it('a user Close discards the kept Solve draft', () => {
  const h = solveDraftFixture()
  h.mount({ openTool: h.row })
  fireEvent.change(screen.getByLabelText('Frame'), { target: { value: 'old-frame' } })
  fireEvent.change(screen.getByLabelText('Grant ref'), { target: { value: 'old-grant' } })
  closeWorkspace()
  expect(screen.queryByLabelText('Frame')).toBeNull()
  expect(h.close).toHaveBeenCalledOnce()
  h.open()
  expect(screen.getByLabelText('Frame').value).toBe('')
  expect(screen.getByLabelText('Grant ref').value).toBe('')
})

it('an owner change discards the kept Solve draft', () => {
  for (const change of ['binding', 'authority']) {
    const h = solveDraftFixture()
    h.mount({ openTool: h.row })
    fireEvent.change(screen.getByLabelText('Frame'), { target: { value: 'old-frame' } })
    fireEvent.change(screen.getByLabelText('Grant ref'), { target: { value: 'old-grant' } })
    const binding = change === 'binding' ? { ...B, drawing_id: JOB } : B
    const authorityKey = change === 'authority' ? 'epoch-2' : 'epoch-1'
    h.snapshot = { binding, authorityKey }
    h.update({ solarBinding: binding, authorityKey,
      projectCatalog: { ...h.catalog, binding, authorityKey } })
    expect(screen.queryByLabelText('Frame')).toBeNull()
    h.open()
    expect(screen.getByLabelText('Frame').value).toBe('')
    expect(screen.getByLabelText('Grant ref').value).toBe('')
    // Returning to the old owner cannot restore its earlier values either.
    h.snapshot = { binding: B, authorityKey: 'epoch-1' }
    h.update({ solarBinding: B, authorityKey: 'epoch-1', projectCatalog: h.catalog })
    h.open()
    expect(screen.getByLabelText('Frame').value).toBe('')
    expect(screen.getByLabelText('Grant ref').value).toBe('')
    h.view.unmount()
  }
})

it('a changed schema does not restore the kept draft', () => {
  for (const restoreSchema of [false, true]) {
    const h = solveDraftFixture()
    h.mount({ openTool: h.row })
    const frame = screen.getByLabelText('Frame')
    fireEvent.change(frame, { target: { value: 'old-frame' } })
    fireEvent.change(screen.getByLabelText('Grant ref'), { target: { value: 'old-grant' } })
    const fresh = { ...h.row, params: { type: 'object', properties: {
      grant_ref: { type: 'string', default: 'new-default' },
    } } }
    h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: [fresh] }] } })
    expect(screen.getByLabelText('Frame')).toBe(frame)
    expect(frame).toBeDisabled()
    const row = restoreSchema ? h.row : fresh
    h.rows = [row]
    h.current = false
    h.update()
    expect(screen.queryByLabelText('Frame')).toBeNull()
    h.current = true
    h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: [row] }] } })
    h.open(row)
    expect(screen.getByLabelText('Frame').value).toBe('')
    expect(screen.getByLabelText('Grant ref').value).toBe(restoreSchema ? '' : 'new-default')
    expect(h.submit).not.toHaveBeenCalled()
    h.view.unmount()
  }
})

it('a handed-off run discards the kept draft', async () => {
  const h = solveDraftFixture()
  h.mount({ openTool: h.row })
  fireEvent.change(screen.getByLabelText('Frame'), { target: { value: 'submitted-frame' } })
  fireEvent.change(screen.getByLabelText('Grant ref'), { target: { value: 'submitted-grant' } })
  fireEvent.click(screen.getByRole('button', { name: 'Run solve' }))
  await waitFor(() => expect(h.submit).toHaveBeenCalledOnce())
  expect(h.client.prepareRun.mock.calls[0][0]).toMatchObject({
    params: { grant_ref: 'submitted-grant', drawing_id: B.drawing_id },
    solveContext: { frame_ref: 'submitted-frame', phase: 'initial', expected_rev: 6 },
  })
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(PROJECT_SOLAR_WORKSPACE_REASONS.run_submitted))
  h.open()
  expect(screen.getByLabelText('Frame').value).toBe('')
  expect(screen.getByLabelText('Grant ref').value).toBe('')
})

it('keeps an open Solve draft across an empty then same-schema catalog refresh', () => {
  const solve = Row('solar-solve-proposal')
  solve.params = { type: 'object', properties: { site: { type: 'string', title: 'Site' },
    request: { type: 'object', title: 'Request' } } }
  const h = fixture(solve.name, { rows: [solve] })
  h.mount({ openTool: solve })
  const frame = screen.getByLabelText('Frame')
  const editor = h.view.container.querySelector('.project-solar-workspace-editor')
  fireEvent.change(frame, { target: { value: 'kept-frame' } })
  fireEvent.change(screen.getByLabelText('Site'), { target: { value: 'kept-site' } })
  const request = screen.getByLabelText('Request')
  fireEvent.change(request, { target: { value: '{"partial":' } })
  h.epoch += 1
  h.update({ projectCatalog: { ...h.catalog, families: [], isCurrent: () => false } })
  expect(screen.getByLabelText('Frame')).toBe(frame)
  expect(frame).toBeDisabled()
  expect(frame.value).toBe('kept-frame')
  expect(screen.getByLabelText('Request')).toBe(request)
  expect(request.value).toBe('{"partial":')
  expect(screen.getByRole('status')).toHaveTextContent('Refreshing the Solar tools. Your inputs are kept.')
  h.update({ projectCatalog: { ...h.catalog, families: [] } })
  expect(frame).toBeDisabled()
  expect(screen.getByRole('status')).toHaveTextContent(PROJECT_SOLAR_WORKSPACE_REASONS.catalog_refreshing)
  // New objects and JSON key order do not change the input contract.
  const fresh = { ...solve, params: { properties: { request: { title: 'Request', type: 'object' },
    site: { title: 'Site', type: 'string' } }, type: 'object' } }
  h.update({ openTool: fresh, projectCatalog: { ...h.catalog, families: [{ capabilities: [fresh] }] } })
  expect(h.view.container.querySelector('.project-solar-workspace-editor')).toBe(editor)
  expect(screen.getByLabelText('Frame')).toBe(frame)
  expect(frame).toBeEnabled()
  expect(frame.value).toBe('kept-frame')
  expect(screen.getByLabelText('Site').value).toBe('kept-site')
  expect(screen.getByLabelText('Request')).toBe(request)
  expect(request.value).toBe('{"partial":')
  expect(screen.queryByRole('status')).toBeNull()
})

it('a same-schema refresh with a new digest submits against the current row', async () => {
  const solve = Row('solar-solve-proposal')
  const h = fixture(solve.name, { rows: [solve] })
  h.mount({ openTool: solve })
  fireEvent.change(screen.getByLabelText('Frame'), { target: { value: 'kept-frame' } })
  const oldPrepared = h.client.prepareRun({ tool: solve.name, params: { drawing_id: B.drawing_id },
    catalogDigest: D, idempotencyKey: 'prepared-before-refresh' })
  const digest = 'sha256:' + 'd'.repeat(64)
  const fresh = { ...solve, catalog_digest: digest, params: { ...solve.params } }
  h.epoch += 1
  h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: [fresh] }] } })
  expect(screen.getByLabelText('Frame').value).toBe('kept-frame')
  expect(screen.getByLabelText('Frame')).toBeEnabled()
  h.client.prepareRun.mockReturnValueOnce(oldPrepared)
  fireEvent.click(screen.getByRole('button', { name: 'Run solve' }))
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES.CATALOG_STALE))
  expect(h.submit).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Run solve' }))
  await waitFor(() => expect(h.submit).toHaveBeenCalledOnce())
  expect(h.client.prepareRun.mock.calls.at(-1)[0]).toMatchObject({ tool: solve.name, catalogDigest: digest,
    solveContext: { frame_ref: 'kept-frame', phase: 'initial', expected_rev: 6 } })
  expect(h.submit.mock.calls[0][0]).toMatchObject({ tool: solve.name, catalogDigest: digest })
  expect(h.submit.mock.calls[0][1].isCurrent()).toBe(true)
})

it('names params_schema_changed and keeps the draft disabled', () => {
  const solve = Row('solar-solve-proposal')
  solve.params = { type: 'object', properties: { site: { type: 'string', title: 'Site' } } }
  const h = fixture(solve.name, { rows: [solve] })
  h.mount({ openTool: solve })
  const frame = screen.getByLabelText('Frame')
  fireEvent.change(frame, { target: { value: 'kept-frame' } })
  fireEvent.change(screen.getByLabelText('Site'), { target: { value: 'kept-site' } })
  const fresh = { ...solve, params: { type: 'object', properties: { replacement: { type: 'number' } } } }
  const catalog = { ...h.catalog, families: [{ capabilities: [fresh] }] }
  h.update({ openTool: fresh, projectCatalog: catalog })
  expect(screen.getByLabelText('Frame')).toBe(frame)
  expect(frame.value).toBe('kept-frame')
  expect(frame).toBeDisabled()
  expect(screen.getByLabelText('Site').value).toBe('kept-site')
  expect(screen.queryByLabelText('Replacement')).toBeNull()
  expect(screen.getByRole('status')).toHaveTextContent('This Solar tool changed. Close and reopen it to use the new inputs.')
  closeWorkspace()
  expect(screen.queryByLabelText('Frame')).toBeNull()
  expect(h.close).toHaveBeenCalledOnce()
  h.rows = [fresh]
  h.update()
  h.open(fresh)
  expect(screen.getByLabelText('Replacement')).toBeEnabled()
  expect(screen.getByLabelText('Frame').value).toBe('')
  expect(h.submit).not.toHaveBeenCalled()
})

it('names tool_not_admitted when the refreshed catalog drops the tool', () => {
  const solve = Row('solar-solve-proposal')
  const h = fixture(solve.name, { rows: [solve] })
  h.mount({ openTool: solve })
  const frame = screen.getByLabelText('Frame')
  fireEvent.change(frame, { target: { value: 'kept-frame' } })
  h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: [Row('count-by-layer')] }] } })
  expect(screen.getByLabelText('Frame')).toBe(frame)
  expect(frame.value).toBe('kept-frame')
  expect(frame).toBeDisabled()
  expect(screen.getByRole('status')).toHaveTextContent('This Solar tool is no longer available for this project. Close it to continue.')
  closeWorkspace()
  expect(screen.queryByLabelText('Frame')).toBeNull()
  expect(h.close).toHaveBeenCalledOnce()
  expect(h.submit).not.toHaveBeenCalled()
})

it('an owner change still closes the editor', () => {
  for (const change of ['binding', 'authority']) {
    const solve = Row('solar-solve-proposal')
    const h = fixture(solve.name, { rows: [solve] })
    h.mount({ openTool: solve })
    fireEvent.change(screen.getByLabelText('Frame'), { target: { value: 'old-frame' } })
    const binding = change === 'binding' ? { ...B, drawing_id: JOB } : B
    const authorityKey = change === 'authority' ? 'epoch-2' : 'epoch-1'
    h.snapshot = { binding, authorityKey }
    h.update({ solarBinding: binding, authorityKey,
      projectCatalog: { ...h.catalog, binding, authorityKey } })
    expect(screen.queryByLabelText('Frame')).toBeNull()
    expect(h.view.container.querySelector('.project-solar-workspace-editor')).toBeNull()
    // Returning to the old owner cannot revive its retired draft.
    h.snapshot = { binding: B, authorityKey: 'epoch-1' }
    h.update({ solarBinding: B, authorityKey: 'epoch-1', projectCatalog: h.catalog })
    expect(screen.queryByLabelText('Frame')).toBeNull()
    expect(h.submit).not.toHaveBeenCalled()
    h.view.unmount()
  }
})

it.each(['selected', 'commit'])('refuses a removed %s row without authorizing a retained draft', async (removed) => {
  const row = Row('solar-homeruns'), commit = Row('solar-commit-solve')
  const h = fixture(row.name, { rows: [row, commit] })
  h.mount({ openTool: row })
  const prepared = h.intent(), options = optionsFor(h)
  // A missing commit row must be refused even when the caller kept its old row object.
  const runRow = removed === 'commit' ? commit : row
  const remaining = removed === 'commit' ? [row] : [commit]
  h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: remaining }] } })
  const submit = last(h.graphs).onProjectSubmit
  await expect(submit({ ...prepared, tool: runRow.name }, options, runRow)).resolves.toMatchObject({
    ok: false, reason: PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES.ROW_NOT_ADMITTED,
  })
  expect(h.submit).not.toHaveBeenCalled()
})

it('resolves a cloned selection by name while taking schema and digest only from the admitted row', async () => {
  const h = fixture('solar-homeruns')
  const supplied = { ...h.row, catalog_digest: 'sha256:' + 'd'.repeat(64),
    params: { type: 'object', properties: { injected: { type: 'string' } } } }
  h.mount({ openTool: supplied })
  const editor = last(h.graphs)
  expect(editor.tool).toBe(h.row)
  expect(editor.catalogDigest).toBe(D)
  await expect(editor.onProjectSubmit({ ...h.intent(), catalogDigest: supplied.catalog_digest }, optionsFor(h)))
    .resolves.toMatchObject({ ok: false, reason: PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES.CATALOG_STALE })
  expect(h.submit).not.toHaveBeenCalled()
  expect(await editor.onProjectSubmit(h.intent(), optionsFor(h))).toBe(h.outcome)
})

it('W1C5 mounts proposal review, keeps it through commit submission, and discards without writing', async () => {
  const solve = Row('solar-solve-proposal'), commit = Row('solar-commit-solve')
  const h = fixture(solve.name, { rows: [solve, commit] })
  const receipt = { outcome: { state: 'proposal', jobId: JOB, candidateSha256: 'a'.repeat(64),
    frameId: 'frame-1', phase: 'initial', summary: [] }, meta: {
    binding: B, authorityKey: 'epoch-1', tool: solve.name, isCurrent: () => h.current } }
  h.client.prepareRun.mockImplementation(request => ({ ...request, binding: B, authorityKey: 'epoch-1' }))
  h.mount({ openTool: solve, projectOutcome: receipt })
  fireEvent.click(screen.getByRole('button', { name: 'Commit proposal' }))
  await waitFor(() => expect(h.submit).toHaveBeenCalledOnce())
  expect(h.submit.mock.calls[0][0]).toMatchObject({ tool: commit.name, proposalJobId: JOB, catalogDigest: D })
  h.update({ projectOutcome: null, busy: true })
  expect(screen.getByRole('region', { name: 'Solve proposal review' })).toBeInTheDocument()
  h.update({ busy: false })
  fireEvent.click(screen.getByRole('button', { name: 'Discard' }))
  expect(screen.queryByRole('region', { name: 'Solve proposal review' })).toBeNull()
  expect(h.submit).toHaveBeenCalledOnce()
})

it.each(['solar-solve-proposal', 'solar-correct-string'])('W1C5 resets tool fields when switching away from %s', async (first) => {
  const solve = Row('solar-solve-proposal'), correct = Row('solar-correct-string')
  solve.params = { type: 'object', properties: {
    grant_ref: { type: 'string' }, request: { type: 'object' },
  }, required: ['grant_ref', 'request'] }
  correct.params = { type: 'object', properties: {
    memberships: { type: 'array', items: { type: 'object' } },
  }, required: ['memberships'] }
  const h = fixture(first, { rows: [solve, correct] })
  h.client.prepareRun.mockImplementation(request => ({ ...request, binding: B, authorityKey: 'epoch-1' }))
  h.mount()
  const memberships = [{ string_ref: 's1', ordered_panel_refs: ['p1', 'p2'] }]
  const editSolve = (frame, phase) => {
    fireEvent.change(screen.getByLabelText('Grant ref'), { target: { value: 'grant-1' } })
    fireEvent.change(screen.getByLabelText('Request'), { target: { value: '{"grid":{}}' } })
    fireEvent.change(screen.getByLabelText('Frame'), { target: { value: frame } })
    fireEvent.change(screen.getByLabelText('Phase'), { target: { value: phase === 'initial' ? '0' : '1' } })
  }
  const editCorrection = () => fireEvent.change(screen.getByLabelText('Memberships'), {
    target: { value: JSON.stringify(memberships) },
  })
  if (first === solve.name) {
    h.open(solve)
    editSolve('old-frame', 'background')
    h.open(correct)
    expect(screen.getByLabelText('Memberships').value).toBe('')
    editCorrection()
    fireEvent.click(screen.getByRole('button', { name: 'Correct strings' }))
    await waitFor(() => expect(h.submit).toHaveBeenCalledOnce())
    expect(h.submit.mock.calls[0][0]).toMatchObject({ tool: correct.name })
    expect(h.submit.mock.calls[0][0].params).toEqual({ memberships, drawing_id: B.drawing_id, expected_rev: 6 })
    expect(h.submit.mock.calls[0][0]).not.toHaveProperty('solveContext')
  } else {
    // Seed an earlier solve draft so returning from correction also checks context reset.
    h.open(solve)
    editSolve('old-frame', 'background')
    h.open(correct)
    editCorrection()
    h.open(solve)
    expect(screen.getByLabelText('Grant ref').value).toBe('')
    expect(screen.getByLabelText('Request').value).toBe('')
    expect(screen.getByLabelText('Frame').value).toBe('')
    expect(screen.getByLabelText('Phase').value).toBe('0')
    expect(screen.getByRole('button', { name: 'Run solve' }).disabled).toBe(true)
    editSolve('new-frame', 'initial')
    fireEvent.click(screen.getByRole('button', { name: 'Run solve' }))
    await waitFor(() => expect(h.submit).toHaveBeenCalledOnce())
    expect(h.submit.mock.calls[0][0]).toMatchObject({ tool: solve.name })
    expect(h.submit.mock.calls[0][0].params).toEqual({ grant_ref: 'grant-1', request: { grid: {} }, drawing_id: B.drawing_id })
    expect(h.submit.mock.calls[0][0].solveContext).toEqual({ frame_ref: 'new-frame', phase: 'initial', expected_rev: 6 })
  }
  expect(h.client.prepareRun).toHaveBeenCalledOnce()
})

it('W1C5 rejects a foreign proposal and offers solve when commit has no reviewed candidate', () => {
  const solve = Row('solar-solve-proposal'), commit = Row('solar-commit-solve')
  const h = fixture(commit.name, { rows: [solve, commit] })
  h.mount({ openTool: commit, projectOutcome: { outcome: { state: 'proposal', jobId: JOB }, meta: {
    binding: { ...B, project_id: JOB }, authorityKey: 'epoch-1', tool: solve.name, isCurrent: () => true } } })
  expect(screen.queryByRole('button', { name: 'Commit proposal' })).toBeNull()
  expect(screen.getByRole('status').textContent).toBe(PROJECT_SOLAR_WORKSPACE_REASONS.proposal_required)
  fireEvent.click(screen.getByRole('button', { name: 'Run solve' }))
  expect(h.props.onOpenTool).toHaveBeenCalledWith(solve)
  expect(h.submit).not.toHaveBeenCalled()
})
const optionsFor = (h) => ({ binding: B, authorityKey: 'epoch-1', signal: h.local.controller.signal,
  isCurrent: () => h.local.alive })
const closeWorkspace = () => fireEvent.click(last(screen.getAllByRole('button', { name: 'Close' })))
function noHost() {
  expect(screen.queryByTestId('recorded-step')).toBeNull()
  expect(screen.queryByTestId('recorded-graph')).toBeNull()
  expect(screen.queryByTestId('solar-settings-form')).toBeNull()
  expect(screen.queryByTestId('project-solar-graph-form')).toBeNull()
  expect(document.querySelector('.project-solar-read-panel')).toBeNull()
}
function stepContract(h) {
  expect(screen.getAllByTestId('recorded-step')).toHaveLength(1)
  const props = last(h.steps)
  expect(props.row).toBe(h.row)
  expect(props.solarBinding).toBe(B)
  expect(last(h.rails).solarBinding).toBe(B)
  expect(props.projectClient).toBe(h.client)
  expect(props.authorityKey).toBe('epoch-1')
  expect(props.catalogDigest).toBe(D)
  expect(props.newProjectIntentKey).toBe(h.key)
  expect(typeof props.onProjectSubmit).toBe('function')
  expect(typeof props.onClose).toBe('function')
  expect(props.busy).toBe(false)
  expect(h.graphs).toHaveLength(0)
  expect(screen.queryByTestId('solar-settings-form')).toBeNull()
  expect(document.querySelector('.project-solar-read-panel')).toBeNull()
  expect(h.client.readIntake).not.toHaveBeenCalled()
  expect(h.client.readVersions).not.toHaveBeenCalled()
  return props
}
const runButton = () => screen.getByRole('button', { name: 'Review & run' })
const insertion = () => screen.getByRole('textbox', { name: 'Insertion point (x, y, optional z)' })
const graphFeedback = () => screen.getByTestId('project-solar-graph-feedback').textContent
async function expectGraphRefusal(h, code, sentence) {
  await waitFor(() => expect(graphFeedback()).toContain(sentence))
  expect(graphFeedback()).toContain(code)
  expect(last(h.graphs).tool).toBe(h.row)
  expect(runButton().disabled).toBe(true)
  expect(h.view.container.textContent).not.toContain('private message')
  expect(h.view.container.textContent).not.toContain('/srv/secret')
  expect(h.submit).not.toHaveBeenCalled()
}

describe('Project Solar workspace composition', () => {
  it.each([
    ['BUSY', (h) => h.update({ busy: true })],
    ['TOOL_NOT_OPEN', (h) => h.update({ openTool: null })],
    ['NOT_ADMITTED', (h) => { h.catalogCurrent = false }],
    ['BINDING_MISMATCH', (_h, intent) => { intent.binding = { ...B, drawing_id: B.project_id } }],
    ['CATALOG_STALE', (_h, intent) => { intent.catalogDigest = 'sha256:' + 'd'.repeat(64) }],
    ['ABORTED', (_h, _intent, options) => {
      const controller = new AbortController()
      controller.abort()
      options.signal = controller.signal
    }],
    ['SCOPE_STALE', (h) => h.client.captureCatalogScope.mockReturnValue(() => false)],
    ['ERROR', (h) => h.client.captureCatalogScope.mockImplementation(() => { throw new Error('private') })],
  ])('W1C15 resolves %s refusals with the local controller shape', async (code, refuse) => {
    const h = fixture('solar-string-add')
    h.mount({ openTool: h.row })
    const submit = last(h.steps).onProjectSubmit
    const intent = { ...h.intent() }, options = optionsFor(h)
    refuse(h, intent, options)
    await expect(submit(intent, options)).resolves.toEqual({ ok: false, status: null,
      reason: PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES[code], envelope: null })
    expect(PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES[code]).toBe('SIP_R7_WORKSPACE_' + code)
    expect(Object.isFrozen(PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES)).toBe(true)
    expect(h.submit).not.toHaveBeenCalled()
  })

  it('W1C15 preserves the admitted submit and captured handoff', async () => {
    const h = fixture('solar-string-add')
    h.mount({ openTool: h.row })
    const intent = h.intent()
    await expect(last(h.steps).onProjectSubmit(intent, optionsFor(h))).resolves.toBe(h.outcome)
    expect(h.submit).toHaveBeenCalledExactlyOnceWith(intent, { binding: B, authorityKey: 'epoch-1',
      signal: h.scopeController.signal, isCurrent: expect.any(Function) })
    expect(h.submit.mock.calls[0][1].isCurrent()).toBe(true)
  })

  it('W1C12 keeps the full catalog available and opens Solve with a generic row without availability', () => {
    const solve = Row('solar-solve-proposal'), commit = Row('solar-commit-solve')
    const generic = { name: 'count-by-layer', label: 'Count by layer', catalog_digest: D,
      params: { type: 'object', properties: { layer: { type: 'string' } } } }
    const h = fixture(solve.name, { rows: [solve, commit, Row('solar-settings'), generic] })
    h.mount()
    expect(screen.queryByRole('status')).toBeNull()
    expect(last(h.rails).projectCatalog).toBe(h.catalog)
    expect(last(h.rails).projectCatalog.families[0].capabilities).toContain(generic)
    expect(typeof last(h.rails).onOpenStep).toBe('function')
    h.open(solve)
    expect(h.props.onOpenTool).toHaveBeenCalledWith(solve)
    expect(screen.getByRole('form', { name: 'Solve' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run solve' })).toBeInTheDocument()
    expect(last(h.rails).projectCatalog).toBe(h.catalog)
  })

  it.each(['digest', 'schema', 'availability'])('W1C12 still rejects a hostable row with malformed %s', (field) => {
    const solve = Row('solar-solve-proposal'), malformed = Row('solar-settings')
    if (field === 'digest') malformed.catalog_digest = 'invalid'
    if (field === 'schema') malformed.params = { type: 'array', items: { type: 'string' } }
    if (field === 'availability') delete malformed.availability
    const h = fixture(solve.name, { rows: [solve, malformed] })
    h.mount()
    expect(screen.getByRole('status').textContent).toBe(projectSolarWorkspaceReason('catalog_unavailable'))
    expect(last(h.rails).projectCatalog).toBeNull()
    expect(last(h.rails).onOpenStep).toBeUndefined()
    h.open(solve)
    expect(h.props.onOpenTool).not.toHaveBeenCalled()
    expect(screen.queryByRole('form', { name: 'Solve' })).toBeNull()
  })

  it('W1C12 excludes unhostable rows and their declarations from the hosted scope', async () => {
    const h = fixture('solar-string-add')
    const generic = Row('count-by-layer')
    h.rows.push(generic)
    h.mount({ openTool: h.row })
    const draft = screen.getByRole('textbox', { name: 'Fixture draft' })
    fireEvent.change(draft, { target: { value: 'Keep this draft' } })
    const submit = last(h.steps).onProjectSubmit, prepared = h.intent(), options = optionsFor(h)
    h.open(generic)
    expect(h.props.onOpenTool).not.toHaveBeenCalled()
    // Neither conflicting generic declarations nor generic row identities belong to the hosted scope.
    h.rows.push({ ...generic, catalog_digest: 'sha256:' + 'd'.repeat(64) })
    delete generic.availability
    h.update()
    expect(last(h.rails).projectCatalog).toBe(h.catalog)
    expect(screen.getByRole('textbox', { name: 'Fixture draft' })).toBe(draft)
    expect(draft.value).toBe('Keep this draft')
    h.rows.splice(1)
    h.update()
    expect(screen.getByRole('textbox', { name: 'Fixture draft' })).toBe(draft)
    expect(await submit(prepared, options)).toBe(h.outcome)
    expect(h.submit).toHaveBeenCalledOnce()
  })

  it('R13E-30 settings dispatches to the existing R8 project host', async () => {
    const h = fixture('solar-settings')
    h.graphless = true
    h.mount()
    h.open()
    await waitFor(() => expect(screen.getByTestId('solar-settings-form').getAttribute('data-mode')).toBe('initialize'))
    expect(screen.getAllByTestId('solar-settings-form')).toHaveLength(1)
    expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
    expect(h.client.readContext).toHaveBeenCalledTimes(1)
    expect(h.client.readContext.mock.calls[0][0].signal).toBeInstanceOf(AbortSignal)
    expect(h.steps).toHaveLength(0)
    expect(h.graphs).toHaveLength(0)
    expect(document.querySelector('.project-solar-read-panel')).toBeNull()
    expect(h.client.readIntake).not.toHaveBeenCalled()
    expect(h.client.readVersions).not.toHaveBeenCalled()
    expect(h.client.submitRun).not.toHaveBeenCalled()
  })

  it('W1C13 the project rail opens seed-openable Settings without starting a run', async () => {
    const h = fixture('solar-settings', { code: 'persisted_graph_unavailable' })
    h.row.label = 'Settings'
    h.row.solar = { schema: 'leaf.solar-tool-view.v1', name: h.row.name, family: 'settings',
      wave: 1, order: 10, entitlement: 'run_write', interaction: { mode: 'form' } }
    h.graphless = true
    h.mount({ FlowRail: SolarFlowRail })
    const settings = screen.getByRole('button', { name: /Settings Ready/ })
    expect(settings).toBeEnabled()
    expect(settings.closest('li')).toHaveAttribute('data-status', 'ready')
    fireEvent.click(settings)
    await waitFor(() => expect(screen.getByTestId('solar-settings-form')).toHaveAttribute('data-mode', 'initialize'))
    expect(screen.getByRole('button', { name: 'Start Solar design' })).toBeInTheDocument()
    expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
    expect(h.client.readContext).toHaveBeenCalledOnce()
    expect(h.client.prepareRun).not.toHaveBeenCalled()
    expect(h.client.submitRun).not.toHaveBeenCalled()
    expect(h.submit).not.toHaveBeenCalled()
  })

  it('reopens Settings on the seeded Branch head and submits import through the workspace', async () => {
    const settings = Row('solar-settings', 'project_request_required')
    settings.label = 'Settings'
    settings.solar = { schema: 'leaf.solar-tool-view.v1', name: settings.name, family: 'settings',
      wave: 1, order: 10, entitlement: 'run_write', interaction: { mode: 'form' } }
    settings.availability = { ...settings.availability, entitled: false, admission_checked: false, admission: null }
    const importTool = 'solar-import-branch-design'
    const importDigest = 'sha256:' + 'd'.repeat(64)
    const importRow = { ...Row(importTool, 'project_request_required'), catalog_digest: importDigest,
      availability: { ...settings.availability } }
    const h = fixture(settings.name, { rows: [settings, importRow] })
    const leafRecords = { objects: { 'LEAF-PROPERTIES': ['{}'] }, entities: [] }
    const action = () => screen.queryByRole('button', { name: 'Import Branch design' })
    let drawingContext = context(true)
    drawingContext.intake.leaf_records = leafRecords
    h.client.readContext.mockImplementation(async () => ({ ok: true, status: 200, data: drawingContext }))
    h.client.prepareRun.mockImplementation((request) => Object.freeze({ ...request, ...h.snapshot }))
    h.client.catalog.mockImplementation(async ({ intents }) => ({ ok: true, status: 200,
      data: { families: [{ capabilities: intents.map(({ tool, catalogDigest }) => ({
        ...Row(tool), catalog_digest: catalogDigest,
      })) }] } }))

    h.mount({ FlowRail: SolarFlowRail })
    fireEvent.click(screen.getByRole('button', { name: /Settings/ }))
    await waitFor(() => expect(screen.getByTestId('solar-settings-form')).toHaveAttribute('data-mode', 'initialize'))
    expect(action()).toBeNull()
    fireEvent.change(screen.getByLabelText('Panels in sequence'), { target: { value: '3' } })
    fireEvent.change(screen.getByLabelText('Drawing units'), { target: { value: 'ft' } })
    const start = screen.getByRole('button', { name: 'Start Solar design' })
    await waitFor(() => expect(start).toBeEnabled())
    fireEvent.click(start)
    await screen.findByText('Solar settings submitted.')
    expect(action()).toBeNull()
    expect(h.submit).toHaveBeenCalledOnce()

    const output = { ...B, input_version_id: '66666666-6666-4666-8666-666666666666' }
    drawingContext = context()
    Object.assign(drawingContext.context, { input_version_id: output.input_version_id, head_version_id: output.input_version_id })
    drawingContext.intake.leaf_records = leafRecords
    const graph = drawingContext.intake.solar_design_graph
    Object.assign(graph, { rev: 1, electrical_zones: [], frames: [], panels: [], strings: [], inverters: [], routes: [],
      schedules: [], opaque_stores: {}, orphaned_xdata: [] })
    h.snapshot = { ...h.snapshot, binding: output }
    const reopen = vi.fn()
    h.view.unmount()
    h.mount({ solarBinding: output, projectCatalog: { ...h.catalog, binding: output }, openTool: null,
      onOpenTool: reopen, projectOutcome: { meta: { tool: settings.name, binding: B, authorityKey: 'epoch-1' },
        outcome: { state: 'succeeded', jobId: JOB, outputVersionId: output.input_version_id } } })
    expect(reopen).toHaveBeenCalledExactlyOnceWith(settings)
    h.update({ openTool: settings })
    fireEvent.click(await screen.findByRole('button', { name: 'Import Branch design' }))
    await screen.findByText('Branch design import submitted.')
    expect(h.submit).toHaveBeenCalledTimes(2)
    const [intent, handoff] = h.submit.mock.calls[1]
    expect(intent).toMatchObject({ binding: output, authorityKey: 'epoch-1', tool: importTool, catalogDigest: importDigest,
      params: { drawing_id: output.drawing_id, expected_rev: 1 } })
    expect(h.client.catalog.mock.lastCall[0].intents).toEqual([intent])
    expect(handoff).toMatchObject({ binding: output, authorityKey: 'epoch-1', signal: h.scopeController.signal })

    const imported = { ...output, input_version_id: '77777777-7777-4777-8777-777777777777' }
    drawingContext.context = { ...drawingContext.context,
      input_version_id: imported.input_version_id, head_version_id: imported.input_version_id }
    graph.panels = [{ id: 'imported-panel' }]
    graph.rev = 2
    h.snapshot = { ...h.snapshot, binding: imported }
    h.view.unmount()
    h.mount({ solarBinding: imported, projectCatalog: { ...h.catalog, binding: imported }, openTool: settings,
      projectOutcome: null })
    await waitFor(() => expect(screen.getByTestId('solar-settings-form')).toHaveAttribute('data-mode', 'edit'))
    expect(action()).toBeNull()
  })

  it('R13E-31 sizing dispatches to the manual-global R9 project host', () => {
    const h = fixture('solar-size-strings')
    h.mount()
    expect(screen.getByTestId('drawing-role-proposal')).toBeInTheDocument()
    h.open()
    stepContract(h)
    expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
    expect(document.querySelector('.solar-sizing-form')).toBeNull()
  })

  it('R13E-32 single string dispatches to the R10 project host', () => {
    const h = fixture('solar-string-add')
    h.mount()
    h.open()
    expect(stepContract(h).row.name).toBe('solar-string-add')
    expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
    expect(document.querySelector('.solar-string-composer')).toBeNull()
  })

  it('R13E-33 multiple strings dispatches to the R10 project host', () => {
    const h = fixture('solar-string-multi-add')
    h.mount()
    h.open()
    expect(stepContract(h).row.name).toBe('solar-string-multi-add')
    expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
    expect(document.querySelector('.solar-string-composer')).toBeNull()
  })

  it('R13E-34 conductors dispatches to the R9 project host', () => {
    const h = fixture('solar-string-conductors')
    h.row.params.properties = { material: { type: 'string', enum: ['copper', 'aluminum'] } }
    h.mount()
    h.open()
    expect(stepContract(h).row.params).toBe(h.row.params)
    expect(document.querySelector('.solar-conductor-form')).toBeNull()
  })

  it('R13E-35 equipment dispatches without converting publication into electrical validity', () => {
    const h = fixture('solar-assign-equipment', { code: 'EQUIPMENT_ASSIGNMENT_REQUIRED' })
    const memory = { artifactKey: 'scoped-memory', runs: { 'solar-assign-equipment': {
      binding: B, authorityKey: 'epoch-1', ok: true, code: null } } }
    const pending = { tool: h.row.name, binding: B, authorityKey: 'epoch-1' }
    const original = JSON.stringify(h.row.availability)
    h.mount({ projectRunMemory: memory, projectPending: pending })
    h.open()
    expect(stepContract(h).row.name).toBe('solar-assign-equipment')
    expect(last(h.rails).projectCatalog).toBe(h.catalog)
    expect(last(h.rails).projectRunMemory).toBe(memory)
    expect(last(h.rails).projectPending).toBe(pending)
    expect(last(h.rails).openName).toBe(h.row.name)
    expect(JSON.stringify(h.row.availability)).toBe(original)
    expect(h.row.availability.runnable).toBe(false)
    expect(h.view.container.textContent).not.toMatch(new RegExp('electrically ready', 'i'))
  })

  it('R13E-36 panel import receives the exact prepared submission contract', async () => {
    const h = fixture('solar-panels-from-drawing', { realGraph: true })
    const outcome = { meta: { binding: B, authorityKey: 'epoch-1', tool: h.row.name }, outcome: { state: 'running' } }
    const pending = deferred()
    h.submit.mockReturnValue(pending.promise)
    h.mount({ projectOutcome: outcome })
    h.open()
    await waitFor(() => expect(runButton().disabled).toBe(false))
    expect(last(h.graphs).tool).toBe(h.row)
    expect(last(h.graphs).projectOutcome).toBe(outcome)
    expect(last(h.graphs).submissionSignal).toBe(h.scopeController.signal)
    expect(h.client.prepareRun.mock.calls[0][0]).toEqual({ tool: h.row.name,
      params: { drawing_id: B.drawing_id, expected_rev: 6 }, catalogDigest: D, idempotencyKey: 'intent-e2b' })
    fireEvent.click(runButton())
    await waitFor(() => expect(h.submit).toHaveBeenCalledTimes(1))
    const intent = h.client.prepareRun.mock.results[0].value
    const [actual, options] = h.submit.mock.calls[0]
    expect(actual).toBe(intent)
    expect(options.binding).toBe(B)
    expect(options.authorityKey).toBe('epoch-1')
    expect(options.signal).toBe(h.scopeController.signal)
    expect(options.isCurrent()).toBe(true)
    await act(async () => { pending.resolve(h.outcome) })
    await waitFor(() => expect(graphFeedback()).toContain('The Solar request was submitted.'))
    h.view.unmount()
    // A recording host exposes the synchronous adapter return, including promise and outcome identity.
    for (const response of [accepted(), { ok: false, status: 409, reason: 'FUTURE_PREREQUISITE' }]) {
      const recording = fixture('solar-panels-from-drawing')
      const promised = Promise.resolve(response)
      recording.submit.mockReturnValue(promised)
      recording.mount({ openTool: recording.row })
      const prepared = recording.intent()
      const returned = last(recording.graphs).onProjectSubmit(prepared, optionsFor(recording))
      expect(returned).toBe(promised)
      expect(await returned).toBe(response)
      expect(recording.submit.mock.calls[0][0]).toBe(prepared)
      recording.view.unmount()
    }
  })

  it('R13E-37 homerun inspection preserves EQUIPMENT_ASSIGNMENT_REQUIRED verbatim', async () => {
    const code = 'EQUIPMENT_ASSIGNMENT_REQUIRED'
    const h = fixture('solar-homeruns', { code, realGraph: true })
    h.mount()
    expect(screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS[h.row.name] }).disabled).toBe(false)
    h.inspect()
    expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
    await expectGraphRefusal(h, code,
      'Homeruns require valid equipment assignments. Review the electrical reasons on the inverter.')
    expect(h.row.availability.runnable).toBe(false)
  })

  it('R13E-38 schedule inspection preserves ROUTING_TOPOLOGY_REQUIRED and insertion input', async () => {
    const code = 'ROUTING_TOPOLOGY_REQUIRED'
    const h = fixture('solar-schedule', { code, realGraph: true })
    h.mount()
    h.inspect()
    fireEvent.change(insertion(), { target: { value: '1,2' } })
    await expectGraphRefusal(h, code, 'The schedule requires routing topology.')
    const input = insertion()
    const prepared = last(h.client.prepareRun.mock.calls)[0]
    expect(prepared).toEqual({ tool: h.row.name,
      params: { drawing_id: B.drawing_id, expected_rev: 6, insertion_point: [1, 2, 0] },
      catalogDigest: D, idempotencyKey: 'intent-e2b' })
    h.update({ projectPending: { tool: h.row.name, binding: B, authorityKey: 'epoch-1' } })
    expect(insertion()).toBe(input)
    expect(insertion().value).toBe('1,2')
    const previews = h.client.catalog.mock.calls.length
    fireEvent.click(screen.getByRole('button', { name: 'Refresh preview' }))
    await waitFor(() => expect(h.client.catalog.mock.calls.length).toBeGreaterThan(previews))
    await expectGraphRefusal(h, code, 'The schedule requires routing topology.')
    expect(insertion()).toBe(input)
    expect(insertion().value).toBe('1,2')
  })

  it('R13E-39 feeder inspection preserves the returned prerequisite without inventing one', async () => {
    for (const [code, sentence] of [
      ['VALID_SETTINGS_REQUIRED', 'Feeders require valid L2 collector settings.'],
      ['STRING_COLLECTORS_REQUIRED', 'Feeders require string collectors.'],
      ['FUTURE_PREREQUISITE', 'The server refused this Solar request. Review the reported code.'],
    ]) {
      const h = fixture('solar-feeders', { code, realGraph: true })
      h.mount()
      h.inspect()
      await expectGraphRefusal(h, code, sentence)
      expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
      expect(h.view.container.textContent).not.toContain('Homeruns require')
      if (code === 'FUTURE_PREREQUISITE') {
        expect(h.view.container.textContent).not.toContain('Feeders require valid L2 collector settings.')
        expect(h.view.container.textContent).not.toContain('Feeders require string collectors.')
      }
      h.view.unmount()
    }
  })

  it('R13E-40 project busy state prevents writes across every injected form host', async () => {
    for (const name of ['solar-settings', ...STEP, ...GRAPH]) {
      const h = fixture(name)
      const memory = { artifactKey: 'memory', runs: {} }
      h.mount({ openTool: h.row, projectRunMemory: memory })
      if (name === 'solar-settings') await waitFor(() => expect(screen.getByTestId('solar-settings-form').getAttribute('data-mode')).toBe('edit'))
      const initial = name === 'solar-settings' ? null : last(STEP.includes(name) ? h.steps : h.graphs)
      const retained = initial?.onProjectSubmit
      const prepared = initial ? h.intent() : null
      const options = initial ? optionsFor(h) : null
      h.update({ busy: true })
      expect(last(h.rails).busy).toBe(true)
      expect(last(h.rails).onOpenStep).toBeUndefined()
      expect(last(h.rails).projectRunMemory).toBe(memory)
      const boundary = h.view.container.querySelector('.project-solar-workspace-editor fieldset')
      expect(boundary.disabled).toBe(true)
      expect(last(screen.getAllByRole('button', { name: 'Close' })).closest('fieldset')).toBeNull()
      if (initial) {
        const live = last(STEP.includes(name) ? h.steps : h.graphs)
        expect(live.busy).toBe(true)
        expect(live.row || live.tool).toBe(h.row)
        expect(live.onProjectSubmit).toBeUndefined()
        expect(screen.getByRole('button', { name: 'Submit fixture' }).disabled).toBe(true)
        fireEvent.click(screen.getByRole('button', { name: 'Submit fixture' }))
        await expect(retained(prepared, options)).resolves.toMatchObject({ ok: false, reason: 'SIP_R7_WORKSPACE_BUSY' })
      } else {
        expect(screen.getByRole('button', { name: 'Apply settings' }).disabled).toBe(true)
        fireEvent.click(screen.getByRole('button', { name: 'Apply settings' }))
      }
      expect(h.submit).not.toHaveBeenCalled()
      h.update({ busy: false })
      expect(boundary.disabled).toBe(false)
      expect(last(h.rails).projectRunMemory).toBe(memory)
      if (initial) {
        const live = last(STEP.includes(name) ? h.steps : h.graphs)
        expect(live.row || live.tool).toBe(h.row)
        expect(typeof live.onProjectSubmit).toBe('function')
        expect(await live.onProjectSubmit(prepared, options)).toBe(h.outcome)
        expect(h.submit).toHaveBeenCalledTimes(1)
      }
      h.view.unmount()
    }
    for (const name of READ) {
      const h = fixture(name)
      h.mount({ openTool: h.row, busy: true })
      const read = screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS.read_action })
      expect(read.disabled).toBe(true)
      fireEvent.click(read)
      expect(h.client.readSolar).not.toHaveBeenCalled()
      h.update({ busy: false })
      expect(read.disabled).toBe(false)
      fireEvent.click(read)
      await waitFor(() => expect(h.client.readSolar).toHaveBeenCalledTimes(1))
      h.view.unmount()
    }
  })

  it('R13E-41 stale or contradictory catalog rows cannot open an actionable form', async () => {
    const attacks = [
      ['binding_invalid', (h) => { h.props.solarBinding = { ...B, input_version_id: 'bad' } }],
      ['client_unavailable', (h) => { h.props.authorityKey = '' }],
      ['client_unavailable', (h) => { h.props.authorityKey = 'x'.repeat(257) }],
      ['client_unavailable', (h) => { h.props.projectClient = null }],
      ['client_unavailable', (h) => { h.client.captureCatalogScope = undefined }],
      ['scope_stale', (h) => { h.snapshot = { binding: { ...B, drawing_id: B.project_id }, authorityKey: 'epoch-1' } }],
      ['scope_stale', (h) => { h.snapshot.authorityKey = 'epoch-2' }],
      ['scope_stale', (h) => { h.props.isCurrent = undefined }],
      ['scope_stale', (h) => { h.props.isCurrent = () => false }],
      ['scope_stale', (h) => { h.props.isCurrent = () => 1 }],
      ['scope_stale', (h) => { h.props.isCurrent = () => { throw new Error('expired') } }],
      ['catalog_unavailable', (h) => { h.catalog.client = { ...h.client } }],
      ['catalog_unavailable', (h) => { h.catalog.authorityKey = 'epoch-2' }],
      ['catalog_unavailable', (h) => { h.catalog.binding = { ...B, drawing_id: B.project_id } }],
      ['catalog_unavailable', (h) => { h.catalog.isCurrent = () => false }],
      ['catalog_unavailable', (h) => { h.catalog.isCurrent = () => 'true' }],
      ['catalog_unavailable', (h) => { h.catalog.isCurrent = () => { throw new Error('expired') } }],
      ['catalog_unavailable', (h) => { Object.defineProperty(h.catalog, 'isCurrent', { get() { throw new Error('expired') } }) }],
      ['catalog_unavailable', (h) => { delete h.row.catalog_digest }],
      ['catalog_unavailable', (h) => { h.rows.push({ ...h.row, catalog_digest: 'sha256:' + 'd'.repeat(64) }) }],
      ['catalog_unavailable', (h) => { h.rows.push({ ...h.row, params: { type: 'object', properties: { extra: { type: 'string' } } } }) }],
      ['catalog_unavailable', (h) => { h.rows.push({ ...h.row, availability: { ...h.row.availability, runnable: true } }) }],
      ['catalog_unavailable', (h) => { h.rows.push({ ...h.row, availability: { ...h.row.availability,
        admission: { status_code: 200, error: null } } }) }],
      ['catalog_unavailable', (h) => { h.row.params_schema = { type: 'object', properties: { extra: { type: 'string' } } } }],
      ['catalog_unavailable', (h) => { h.rows.push(null) }],
      ['catalog_unavailable', (h) => { h.catalog.families.push({ capabilities: null }) }],
      ['catalog_unavailable', (h) => { h.row.params.properties.bad = { type: 'string', title: {} } }],
    ]
    for (const [reason, attack] of attacks) {
      const h = fixture('solar-homeruns', { code: 'EQUIPMENT_ASSIGNMENT_REQUIRED' })
      h.props.openTool = h.row
      attack(h)
      h.mount()
      noHost()
      expect(h.view.container.textContent).toContain(projectSolarWorkspaceReason(reason))
      if (last(h.rails)?.onOpenStep) act(() => last(h.rails).onOpenStep(h.props.openTool))
      const inspection = screen.queryByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS[h.row.name] })
      if (inspection && h.props.openTool === h.row) fireEvent.click(inspection)
      noHost()
      expect(h.submit).not.toHaveBeenCalled()
      expect(h.client.submitRun).not.toHaveBeenCalled()
      h.view.unmount()
    }
    // Equal declarations, including wire/normalized schemas and property-order differences, remain usable.
    const equal = fixture('solar-homeruns')
    equal.rows.push({ ...equal.row, params_schema: equal.row.params })
    equal.mount({ openTool: equal.row })
    expect(last(equal.graphs).tool).toBe(equal.row)
    equal.view.unmount()
    // Action-time validation also catches a change without a parent render.
    for (const variant of ['busy', 'owner', 'catalog', 'snapshot', 'duplicate', 'receipt', 'signal']) {
      const h = fixture('solar-homeruns')
      h.mount({ openTool: h.row })
      const retained = last(h.graphs).onProjectSubmit
      const open = last(h.rails).onOpenStep
      const prepared = h.intent(), options = optionsFor(h)
      if (variant === 'busy') h.update({ busy: true })
      if (variant === 'owner') h.current = false
      if (variant === 'catalog') h.catalogCurrent = false
      if (variant === 'snapshot') h.snapshot.authorityKey = 'epoch-2'
      if (variant === 'duplicate') h.rows.push({ ...h.row, catalog_digest: 'sha256:' + 'd'.repeat(64) })
      if (variant === 'receipt') h.update({ projectCatalog: { ...h.catalog } })
      if (variant === 'signal') h.update({ submissionSignal: new AbortController().signal })
      await expect(retained(prepared, options)).resolves.toMatchObject({ ok: false,
        reason: expect.stringMatching(/^SIP_R7_WORKSPACE_/) })
      act(() => open(h.row))
      expect(h.props.onOpenTool).not.toHaveBeenCalled()
      expect(h.submit).not.toHaveBeenCalled()
      if (variant !== 'busy') {
        h.update()
        // Same-owner refreshes keep the draft; their old callbacks still fail authorization above.
        if (['catalog', 'duplicate', 'receipt', 'signal'].includes(variant)) {
          expect(screen.getByTestId('recorded-graph')).toBeInTheDocument()
          const boundary = h.view.container.querySelector('.project-solar-workspace-editor fieldset')
          expect(boundary.disabled).toBe(['catalog', 'duplicate'].includes(variant))
          const draft = screen.getByRole('textbox', { name: 'Fixture draft' })
          if (['catalog', 'duplicate'].includes(variant)) expect(draft).toBeDisabled()
          else expect(draft).toBeEnabled()
        } else noHost()
      }
      h.view.unmount()
    }
    // The incoming form must still be current at the exact handoff boundary.
    const h = fixture('solar-string-add')
    h.mount({ openTool: h.row })
    const handoff = last(h.steps).onProjectSubmit, prepared = h.intent(), options = optionsFor(h)
    for (const invalid of [
      { ...options, isCurrent: () => false }, { ...options, isCurrent: () => 1 },
      { ...options, isCurrent: () => { throw new Error('expired') } }, { ...options, authorityKey: 'wrong' },
      { ...options, binding: { ...B, drawing_id: B.project_id } }, { ...options, signal: {} },
    ]) await expect(handoff(prepared, invalid)).resolves.toMatchObject({ ok: false,
      reason: expect.stringMatching(/^SIP_R7_WORKSPACE_/) })
    for (const invalid of [{ ...prepared, binding: null }, { ...prepared, authorityKey: 'wrong' },
      { ...prepared, tool: 'solar-string-multi-add' }, { ...prepared, catalogDigest: 'sha256:' + 'd'.repeat(64) }]) {
      await expect(handoff(invalid, options)).resolves.toMatchObject({ ok: false,
        reason: expect.stringMatching(/^SIP_R7_WORKSPACE_/) })
    }
    const accessor = { ...prepared }
    const readTool = vi.fn(() => prepared.tool)
    Object.defineProperty(accessor, 'tool', { get: readTool, enumerable: true })
    await expect(handoff(accessor, options)).resolves.toMatchObject({ ok: false, reason: 'SIP_R7_WORKSPACE_INTENT_INVALID' })
    expect(readTool).not.toHaveBeenCalled()
    const aborted = new AbortController()
    aborted.abort()
    await expect(handoff(prepared, { ...options, signal: aborted.signal })).resolves.toMatchObject({ ok: false, reason: 'SIP_R7_WORKSPACE_ABORTED' })
    expect(h.submit).not.toHaveBeenCalled()
    expect(await handoff(prepared, options)).toBe(h.outcome)
  })

  it('R13E-42 unsupported tools and missing injected hosts never reach standalone execution', async () => {
    for (const [name, missing, reason] of [
      ['solar-unknown', null, 'unsupported'], ['solar-settings', 'FlowRail', 'host_unavailable'],
      ['solar-string-add', 'StepEditor', 'host_unavailable'], ['solar-homeruns', 'GraphForm', 'host_unavailable'],
    ]) {
      const h = fixture(name)
      h.mount({ openTool: h.row, ...(missing ? { [missing]: undefined } : {}) })
      noHost()
      expect(h.view.container.textContent).toContain(projectSolarWorkspaceReason(reason))
      if (missing === 'FlowRail') expect(screen.queryByTestId('recorded-rail')).toBeNull()
      if (last(h.rails)?.onOpenStep) act(() => last(h.rails).onOpenStep(h.row))
      expect(h.props.onOpenTool).not.toHaveBeenCalled()
      expect(h.client.submitRun).not.toHaveBeenCalled()
      expect(h.client.readIntake).not.toHaveBeenCalled()
      h.view.unmount()
    }
    for (const missing of ['newProjectIntentKey', 'onProjectSubmit']) {
      const h = fixture('solar-string-add')
      h.mount({ openTool: h.row, [missing]: undefined })
      expect(last(h.steps).onProjectSubmit).toBeUndefined()
      expect(h.view.container.querySelector('.project-solar-workspace-editor fieldset').disabled).toBe(true)
      fireEvent.click(screen.getByRole('button', { name: 'Submit fixture' }))
      expect(h.submit).not.toHaveBeenCalled()
      expect(h.client.submitRun).not.toHaveBeenCalled()
      h.view.unmount()
    }
    const noOpening = fixture('solar-homeruns')
    noOpening.mount({ onOpenTool: undefined })
    expect(last(noOpening.rails).onOpenStep).toBeUndefined()
    expect(screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS[noOpening.row.name] }).disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS[noOpening.row.name] }))
    noHost()
    noOpening.view.unmount()
    for (const name of READ) {
      const h = fixture(name)
      h.mount()
      h.inspect()
      expect(h.props.onOpenTool).toHaveBeenCalledWith(h.row)
      expect(document.querySelectorAll('.project-solar-read-panel')).toHaveLength(1)
      expect(h.steps).toHaveLength(0)
      expect(h.graphs).toHaveLength(0)
      fireEvent.click(screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS.read_action }))
      await waitFor(() => expect(screen.getByTestId('solar-read-headline').textContent).toBe('57.4 A'))
      expect(h.client.readSolar).toHaveBeenCalledTimes(1)
      expect(h.client.readSolar.mock.calls[0][0]).toEqual({ tool: name, params: { drawing_id: B.drawing_id },
        catalogDigest: D, current: true, signal: expect.any(AbortSignal) })
      expect(h.client.prepareRun).not.toHaveBeenCalled()
      expect(h.submit).not.toHaveBeenCalled()
      expect(h.client.submitRun).not.toHaveBeenCalled()
      h.view.unmount()
    }
    // Only scope methods are required by Workspace; operation refusal stays with the selected host.
    const missingOperation = fixture('solar-string-data')
    missingOperation.client.readSolar = undefined
    missingOperation.mount({ openTool: missingOperation.row })
    expect(document.querySelector('.project-solar-read-panel')).not.toBeNull()
    expect(screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS.read_action }).disabled).toBe(true)
    expect(missingOperation.view.container.textContent).toContain(PROJECT_SOLAR_WORKSPACE_REASONS.client_unavailable)
  })

  it('R13E-43 closing or switching flow clears presentation without disposing the accepted run', async () => {
    for (const switchFlow of [false, true]) {
      const h = fixture('solar-string-add')
      const memory = { artifactKey: 'memory', runs: {} }
      const pending = { tool: h.row.name, binding: B, authorityKey: 'epoch-1' }
      h.close.mockImplementation(() => { noHost() })
      h.flow.mockImplementation(() => { noHost(); expect(h.close).toHaveBeenCalledTimes(1) })
      h.mount({ openTool: h.row, projectRunMemory: memory, projectPending: pending })
      fireEvent.change(screen.getByRole('textbox', { name: 'Fixture draft' }), { target: { value: 'old draft' } })
      const local = h.local
      const prepared = h.intent()
      const callback = last(h.steps).onProjectSubmit
      expect(await callback(prepared, optionsFor(h))).toBe(h.outcome)
      const options = h.submit.mock.calls[0][1]
      expect(options.signal).toBe(h.scopeController.signal)
      expect(options.isCurrent()).toBe(true)
      if (switchFlow) fireEvent.click(screen.getByRole('button', { name: 'Switch flow' }))
      else closeWorkspace()
      noHost()
      expect(h.props.openTool).toBe(h.row)
      expect(local.controller.signal.aborted).toBe(true)
      expect(local.alive).toBe(false)
      expect(options.signal.aborted).toBe(false)
      expect(options.isCurrent()).toBe(true)
      expect(h.close).toHaveBeenCalledTimes(1)
      expect(h.flow).toHaveBeenCalledTimes(switchFlow ? 1 : 0)
      if (switchFlow) expect(h.flow).toHaveBeenCalledWith('outputs')
      expect(last(h.rails).projectRunMemory).toBe(memory)
      expect(last(h.rails).projectPending).toBe(pending)
      h.update({ busy: true })
      expect(options.isCurrent()).toBe(true)
      noHost()
      h.update({ busy: false })
      noHost()
      await expect(callback(prepared, { binding: B, authorityKey: 'epoch-1', isCurrent: () => true })).resolves.toMatchObject({
        ok: false, reason: 'SIP_R7_WORKSPACE_RETIRED' })
      h.open()
      expect(screen.getByRole('textbox', { name: 'Fixture draft' }).value).toBe('')
      expect(options.isCurrent()).toBe(true)
      h.update({ authorityKey: 'epoch-2' })
      noHost()
      expect(options.isCurrent()).toBe(false)
      expect(h.client.dispose).not.toHaveBeenCalled()
      expect(h.client.cancel).not.toHaveBeenCalled()
      expect(h.client.submitRun).not.toHaveBeenCalled()
      h.view.unmount()
    }
    // E2a's own cleanup aborts reads, while the accepted-run signal remains scope-owned.
    for (const switchFlow of [false, true]) {
      const h = fixture('solar-string-data')
      h.row.params.properties = { note: { type: 'string', default: '' } }
      const read = deferred()
      h.client.readSolar.mockReturnValueOnce(read.promise)
      h.mount({ openTool: h.row })
      fireEvent.change(screen.getByRole('textbox', { name: 'Note' }), { target: { value: 'old read draft' } })
      fireEvent.click(screen.getByRole('button', { name: PROJECT_SOLAR_WORKSPACE_LABELS.read_action }))
      await waitFor(() => expect(h.client.readSolar).toHaveBeenCalledTimes(1))
      const signal = h.client.readSolar.mock.calls[0][0].signal
      if (switchFlow) fireEvent.click(screen.getByRole('button', { name: 'Switch flow' }))
      else closeWorkspace()
      noHost()
      expect(signal.aborted).toBe(true)
      expect(h.scopeController.signal.aborted).toBe(false)
      await act(async () => { read.resolve(readResult(h.row.name)) })
      expect(screen.queryByTestId('solar-read-result')).toBeNull()
      h.update()
      noHost()
      h.inspect()
      expect(screen.getByRole('textbox', { name: 'Note' }).value).toBe('')
      expect(screen.queryByTestId('solar-read-result')).toBeNull()
      expect(h.client.dispose).not.toHaveBeenCalled()
      expect(h.client.cancel).not.toHaveBeenCalled()
      h.view.unmount()
    }
    // A new controlled selection transition is also allowed to reopen a retired presentation.
    const transitioned = fixture('solar-string-add')
    transitioned.mount({ openTool: transitioned.row })
    closeWorkspace()
    transitioned.update({ openTool: null })
    transitioned.update({ openTool: transitioned.row })
    expect(screen.getByTestId('recorded-step')).not.toBeNull()
  })

  it('R13E-45 an accepted handoff outlives the workspace and follows only its captured scope', async () => {
    // After a 202 the guard belongs to the captured scope: unmounting the workspace does not retire it.
    for (const change of ['snapshot', 'epoch', 'owner', 'catalog']) {
      const h = fixture('solar-string-add')
      h.mount({ openTool: h.row })
      expect(await last(h.steps).onProjectSubmit(h.intent(), optionsFor(h))).toBe(h.outcome)
      const options = h.submit.mock.calls[0][1]
      h.view.unmount()
      expect(options.isCurrent()).toBe(true)
      if (change === 'snapshot') h.snapshot = { binding: B, authorityKey: 'epoch-2' }
      if (change === 'epoch') h.epoch += 1
      if (change === 'owner') h.current = false
      if (change === 'catalog') h.catalogCurrent = false
      expect(options.isCurrent()).toBe(false)
    }
    // A catalog epoch that moves after submission ends the guard while the workspace is still mounted.
    const mounted = fixture('solar-string-add')
    mounted.mount({ openTool: mounted.row })
    expect(await last(mounted.steps).onProjectSubmit(mounted.intent(), optionsFor(mounted))).toBe(mounted.outcome)
    const guarded = mounted.submit.mock.calls[0][1]
    expect(guarded.isCurrent()).toBe(true)
    mounted.epoch += 1
    expect(guarded.isCurrent()).toBe(false)
    mounted.view.unmount()
    // StrictMode replays effects on mount; the handoff still submits exactly once without a further render.
    const strict = fixture('solar-string-add')
    strict.props = { ...strict.props, openTool: strict.row }
    strict.view = render(<React.StrictMode><ProjectSolarWorkspace {...strict.props} /></React.StrictMode>)
    const handoff = last(strict.steps).onProjectSubmit
    expect(await handoff(strict.intent(), { binding: B, authorityKey: 'epoch-1', isCurrent: () => true })).toBe(strict.outcome)
    expect(strict.submit).toHaveBeenCalledTimes(1)
    expect(strict.submit.mock.calls[0][1].isCurrent()).toBe(true)
    strict.view.unmount()
  })

  it('R13E-46 a catalog list with a hole or an accessor index is refused whatever its key count', () => {
    const holed = (values) => {
      const list = [...values, undefined]
      delete list[values.length]
      list.extra = 'keeps the key count'
      return list
    }
    const accessorAt = (values) => {
      const list = [...values]
      const first = list[0]
      Object.defineProperty(list, '0', { get: () => first, enumerable: true, configurable: true })
      return list
    }
    const attacks = [
      (h) => { h.catalog.families = [{ capabilities: holed(h.rows) }] },
      (h) => { h.catalog.families = holed([{ capabilities: h.rows }]) },
      (h) => { h.catalog.families = [{ capabilities: accessorAt(h.rows) }] },
      (h) => { h.catalog.families = accessorAt([{ capabilities: h.rows }]) },
    ]
    for (const attack of attacks) {
      const h = fixture('solar-homeruns')
      h.props.openTool = h.row
      attack(h)
      const list = h.catalog.families
      expect(Reflect.ownKeys(list).length).toBe(list.length + 1)
      h.mount()
      noHost()
      expect(h.view.container.textContent).toContain(projectSolarWorkspaceReason('catalog_unavailable'))
      expect(last(h.rails).projectCatalog).toBeNull()
      expect(h.submit).not.toHaveBeenCalled()
      h.view.unmount()
    }
    // The same rows in dense lists open the graph host.
    const dense = fixture('solar-homeruns')
    dense.mount({ openTool: dense.row })
    expect(last(dense.graphs).tool).toBe(dense.row)
  })

  it('R13E-47 a render React abandons leaves the committed scope and its accepted run current', async () => {
    // A transition renders new props, a sibling suspends so nothing it rendered commits, and an urgent
    // update returns to the committed props. Only committed renders may retire a scope.
    const h = fixture('solar-string-add')
    const never = new Promise(() => {})
    function Blocker({ hold }) { if (hold) throw never; return null }
    let setFrame
    function Host() {
      const [frame, set] = useState({ props: { ...h.props, openTool: h.row }, hold: false })
      setFrame = set
      return <React.Suspense fallback={<p>Suspended fixture</p>}>
        <ProjectSolarWorkspace {...frame.props} />
        <Blocker hold={frame.hold} />
      </React.Suspense>
    }
    h.props = { ...h.props, openTool: h.row }
    h.view = render(<Host />)
    expect(await last(h.steps).onProjectSubmit(h.intent(), optionsFor(h))).toBe(h.outcome)
    const options = h.submit.mock.calls[0][1]
    expect(options.isCurrent()).toBe(true)
    const rendered = h.rails.length
    act(() => { React.startTransition(() => setFrame((frame) => ({ props: { ...frame.props, authorityKey: 'epoch-2' }, hold: true }))) })
    expect(h.rails.length).toBeGreaterThan(rendered)
    expect(screen.queryByText('Suspended fixture')).toBeNull()
    expect(screen.getAllByTestId('recorded-step')).toHaveLength(1)
    expect(options.isCurrent()).toBe(true)
    // The committed editor still writes while the transition is suspended: its handlers read committed props.
    expect(await last(h.steps).onProjectSubmit(h.intent(), optionsFor(h))).toBe(h.outcome)
    expect(h.submit).toHaveBeenCalledTimes(2)
    act(() => { setFrame((frame) => ({ props: { ...frame.props, authorityKey: 'epoch-1' }, hold: false })) })
    expect(screen.getAllByTestId('recorded-step')).toHaveLength(1)
    expect(options.isCurrent()).toBe(true)
    expect(await last(h.steps).onProjectSubmit(h.intent(), optionsFor(h))).toBe(h.outcome)
    expect(h.submit).toHaveBeenCalledTimes(3)
    // A committed change of authority still retires the scope and the run that followed it.
    act(() => { setFrame((frame) => ({ props: { ...frame.props, authorityKey: 'epoch-2' }, hold: false })) })
    expect(options.isCurrent()).toBe(false)
    expect(screen.queryByTestId('recorded-step')).toBeNull()
    h.view.unmount()
  })

  it('R13E-49 an editor that closes itself while it mounts stays closed', () => {
    // A child's layout effect runs before the workspace's own, so a close requested during the
    // commit that opened the editor must not be overwritten by that commit's presentation.
    const h = fixture('solar-string-add')
    const closes = []
    function ClosingEditor(props) {
      h.steps.push(props)
      useLayoutEffect(() => { closes.push(true); props.onClose() }, [])
      return <section data-testid="recorded-step" />
    }
    h.mount({ openTool: h.row, StepEditor: ClosingEditor })
    expect(closes).toHaveLength(1)
    expect(screen.queryByTestId('recorded-step')).toBeNull()
    expect(h.close).toHaveBeenCalledTimes(1)
    h.view.unmount()
  })

  it('R13E-50 an editor that closes itself as the workspace opens it stays closed until opened again', () => {
    // Opened from no selection, the commit that shows the new row also carries the child's close;
    // the next render keeps both, so the workspace neither reopens the editor nor loops.
    for (const everyMount of [false, true]) {
      const h = fixture('solar-string-add')
      let mounts = 0
      function ClosingEditor(props) {
        h.steps.push(props)
        useLayoutEffect(() => {
          mounts += 1
          if (everyMount || mounts === 1) props.onClose()
        }, [])
        return <section data-testid="recorded-step" />
      }
      h.mount({ StepEditor: ClosingEditor })
      expect(screen.queryByTestId('recorded-step')).toBeNull()
      h.open()
      expect(mounts).toBe(1)
      expect(h.close).toHaveBeenCalledTimes(1)
      expect(h.props.openTool).toBe(h.row)
      expect(screen.queryByTestId('recorded-step')).toBeNull()
      h.open()
      expect(mounts).toBe(2)
      expect(h.close).toHaveBeenCalledTimes(everyMount ? 2 : 1)
      if (everyMount) expect(screen.queryByTestId('recorded-step')).toBeNull()
      else expect(screen.getAllByTestId('recorded-step')).toHaveLength(1)
      h.view.unmount()
    }
  })

  it('R13E-51 a submit kept by an editor that closed itself during a scope change is refused after a reopen', async () => {
    // The close and a scope change land in one commit; the presentation keeps the newer
    // generation, so the closed editor's retained submit never passes for the reopened editor.
    const h = fixture('solar-string-add')
    let mounts = 0
    function ClosingEditor(props) {
      h.steps.push(props)
      useLayoutEffect(() => {
        mounts += 1
        if (mounts === 1) props.onClose()
      }, [])
      return <section data-testid="recorded-step" />
    }
    const options = () => ({ binding: B, authorityKey: 'epoch-1', signal: new AbortController().signal,
      isCurrent: () => true })
    h.mount({ StepEditor: ClosingEditor })
    h.update({ isCurrent: () => h.current, openTool: h.row })
    expect(mounts).toBe(1)
    expect(h.close).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('recorded-step')).toBeNull()
    const retained = h.steps[0].onProjectSubmit
    h.open()
    expect(mounts).toBe(2)
    expect(screen.getAllByTestId('recorded-step')).toHaveLength(1)
    await expect(retained(h.intent(), options())).resolves.toMatchObject({ ok: false, reason: 'SIP_R7_WORKSPACE_PRESENTATION_STALE' })
    expect(h.submit).not.toHaveBeenCalled()
    expect(await last(h.steps).onProjectSubmit(h.intent(), options())).toBe(h.outcome)
    expect(h.submit).toHaveBeenCalledTimes(1)
    h.view.unmount()
  })

  it('R13E-52 a reopen requested while the workspace commits starts a fresh editor and refuses the kept submit', async () => {
    // open() advances the generation during the commit while that commit's view still carries the
    // old one; the workspace keeps the larger, so the earlier editor is replaced and the submit it
    // kept no longer passes for the editor that replaced it.
    const h = fixture('solar-string-add')
    let mounts = 0
    let reopen = false
    function ReopeningRail(props) {
      h.rails.push(props)
      useLayoutEffect(() => {
        if (!reopen) return
        reopen = false
        props.onOpenStep?.(h.row)
      })
      return <nav data-testid="recorded-rail" />
    }
    function CountingEditor(props) {
      h.steps.push(props)
      useLayoutEffect(() => { mounts += 1 }, [])
      return <section data-testid="recorded-step" />
    }
    const opened = vi.fn()
    const options = () => ({ binding: B, authorityKey: 'epoch-1', signal: new AbortController().signal,
      isCurrent: () => true })
    h.mount({ openTool: h.row, FlowRail: ReopeningRail, StepEditor: CountingEditor, onOpenTool: opened })
    expect(mounts).toBe(1)
    const retained = h.steps[0].onProjectSubmit
    reopen = true
    h.update({})
    expect(reopen).toBe(false)
    expect(opened).toHaveBeenCalledTimes(1)
    expect(opened).toHaveBeenCalledWith(h.row)
    expect(mounts).toBe(2)
    expect(screen.getAllByTestId('recorded-step')).toHaveLength(1)
    await expect(retained(h.intent(), options())).resolves.toMatchObject({ ok: false, reason: 'SIP_R7_WORKSPACE_PRESENTATION_STALE' })
    expect(h.submit).not.toHaveBeenCalled()
    expect(await last(h.steps).onProjectSubmit(h.intent(), options())).toBe(h.outcome)
    expect(h.submit).toHaveBeenCalledTimes(1)
    h.view.unmount()
  })

  it('R13E-48 aborting the scope signal ends an accepted run, mounted or not', async () => {
    for (const unmountFirst of [false, true]) {
      const h = fixture('solar-string-add')
      h.mount({ openTool: h.row })
      expect(await last(h.steps).onProjectSubmit(h.intent(), optionsFor(h))).toBe(h.outcome)
      const options = h.submit.mock.calls[0][1]
      expect(options.signal).toBe(h.scopeController.signal)
      expect(options.isCurrent()).toBe(true)
      if (unmountFirst) h.view.unmount()
      h.scopeController.abort()
      expect(options.isCurrent()).toBe(false)
      if (!unmountFirst) h.view.unmount()
    }
  })

  it('R13E-44 composition owns no Viewer or runtime and all new copy uses the frozen maps', () => {
    const source = readFileSync(`${process.cwd()}/src/solar/ProjectSolarWorkspace.jsx`, 'utf8')
    const imports = [...source.matchAll(new RegExp("from ['\"]([^'\"]+)['\"]", 'g'))].map((match) => match[1])
    expect(imports).toEqual(['react', './solarDrawingBinding.js', './SolarSettingsForm.jsx', './solarSettingsWire.js', './ProjectSolarReadPanel.jsx', './ProjectSolveReview.jsx', './ProjectSolarEdgePanel.jsx', './ProjectGroundEstimatePanel.jsx', './ProjectSolarPreparedSolveForm.jsx', './DrawingRoleProposal.jsx', './X07ProjectProfileReview.jsx', './ProjectReconciliationPanel.jsx'])
    const reviewSource = readFileSync(`${process.cwd()}/src/solar/ProjectSolveReview.jsx`, 'utf8')
    const reviewImports = [...reviewSource.matchAll(new RegExp("from ['\"]([^'\"]+)['\"]", 'g'))].map((match) => match[1])
    for (const dependency of reviewImports) {
      expect(dependency).not.toMatch(/Viewer|runtime|client|controller|useProjectSolarScope/i)
    }
    expect(source).not.toMatch(new RegExp('(?:Viewer|createProjectSolarRunController|useProjectSolarScope|createSolarProjectClient|fetch\\s*\\(|readIntake|readVersions|contextView|onSubmit=)'))
    expect(source).not.toMatch(new RegExp('(?:export\\s+const|const)\\s+\\w*REASONS\\s*='))
    expect(source).toContain("projectSolarWorkspaceReason(reason || 'busy')")
    expect(source).not.toContain('This editor is not available in the project Solar workspace.')
    expect(source).not.toContain('\r')
    expect(source.endsWith('\n')).toBe(true)
    expect(source.endsWith('\n\n')).toBe(false)
    for (const [reason, changes] of [
      ['binding_invalid', { solarBinding: null }], ['scope_stale', { isCurrent: () => false }],
      ['client_unavailable', { projectClient: null }], ['catalog_unavailable', { projectCatalog: null }],
      ['unsupported', {}], ['host_unavailable', { FlowRail: undefined }],
    ]) {
      const h = fixture('solar-unknown')
      h.mount({ openTool: h.row, ...changes })
      expect(h.view.container.querySelector('p[role="status"]').textContent).toBe(projectSolarWorkspaceReason(reason))
      noHost()
      h.view.unmount()
    }
    expect(Object.keys(PROJECT_SOLAR_WORKSPACE_REASONS)).toHaveLength(26)
    expect(projectSolarWorkspaceReason('not_a_reason')).toBeNull()
  })

  it('W1C5 review sentences and labels come from the frozen workspace maps', () => {
    const source = readFileSync(`${process.cwd()}/src/solar/ProjectSolveReview.jsx`, 'utf8')
    const maps = { PROJECT_SOLAR_WORKSPACE_REASONS, PROJECT_SOLAR_WORKSPACE_LABELS }
    const references = [...source.matchAll(new RegExp('PROJECT_SOLAR_WORKSPACE_(REASONS|LABELS)\\.(\\w+)', 'g'))]
    for (const map of Object.values(maps)) expect(Object.isFrozen(map)).toBe(true)
    expect(new Set(references.map((match) => match[0])).size).toBe(27)
    for (const [, kind, key] of references) {
      const map = maps[`PROJECT_SOLAR_WORKSPACE_${kind}`]
      expect(Object.hasOwn(map, key)).toBe(true)
      expect(typeof map[key]).toBe('string')
    }
    // No literal JSX copy, accessible labels, schema titles or feedback sentences bypass the map.
    const literalText = [...source.matchAll(/(?:<\/?[A-Za-z][A-Za-z0-9]*>|["'}]>|\})([^<>{}\r\n]+)</g)].map((match) => match[1].trim())
    expect(literalText.filter((text) => /[A-Za-z]/.test(text))).toEqual([])
    expect(source).not.toMatch(/aria-label=["'][^"']*[A-Za-z][^"']*["']/)
    expect(source).not.toMatch(/title:\s*['"][^'"]+[A-Za-z][^'"]*['"]|['"][^'"\r\n]*[A-Za-z][^'"\r\n]*\.['"]/)
  })
})

it('production cloud Solve opens the saved-group preparation form', async () => {
  const h = fixture('solar-solve-proposal')
  h.row.engine_op = 'solar_solve_proposal'
  h.mount({ openTool: h.row })
  expect(screen.getByLabelText('Panel group')).toBeTruthy()
  expect(screen.getByLabelText('Solver connection')).toBeTruthy()
  expect(screen.queryByLabelText('Frame')).toBeNull()
  expect(screen.queryByLabelText('Request')).toBeNull()
  await waitFor(() => expect(h.client.readContext).toHaveBeenCalledWith(expect.objectContaining({ prepareSolve: true })))
  expect(h.submit).not.toHaveBeenCalled()
})

it('offers current drawing recovery through the mounted Solve workspace without submitting', async () => {
  const h = fixture('solar-solve-proposal')
  h.row.engine_op = 'solar_solve_proposal'
  h.client.readContext.mockResolvedValue({ ok: true, data: { ...context(),
    solve_preparation: { available: false, reason: 'STALE_VERSION' } } })
  const recover = vi.fn(async () => ({ ok: false, reason: 'The current drawing head is not available.' }))
  h.mount({ openTool: h.row, onOpenCurrentDrawingVersion: recover })
  const action = await screen.findByRole('button', { name: 'Open current drawing version' })
  expect(recover).not.toHaveBeenCalled()
  expect(screen.getByRole('button', { name: 'Run solve' })).toBeDisabled()
  fireEvent.click(action)
  await screen.findByText('The current drawing head is not available.')
  expect(recover).toHaveBeenCalledWith(B, expect.any(Function))
  expect(recover.mock.calls[0][1]()).toBe(true)
  expect(h.submit).not.toHaveBeenCalled()
  expect(h.client.prepareRun).not.toHaveBeenCalled()
})

it('mounts fresh prepared choices when recovery selects a newer saved version', async () => {
  const h = fixture('solar-solve-proposal')
  h.row.engine_op = 'solar_solve_proposal'
  h.client.readContext.mockResolvedValue({ ok: true, data: { ...context(),
    solve_preparation: { available: false, reason: 'STALE_VERSION' } } })
  const next = { ...B, input_version_id: JOB }
  const recover = vi.fn(async () => {
    h.snapshot = { ...h.snapshot, binding: next }
    h.client.readContext.mockResolvedValue({ ok: true, data: {
      ...context(), context: { ...next, head_version_id: JOB, is_head: true, intake_sha256: 'a'.repeat(64) },
      solve_preparation: { available: true, frames: [{ id: 'current-frame', name: 'Current roof', panel_count: 8 }],
        solver_connection_refs: ['current-solver'] } } })
    h.props = { ...h.props, solarBinding: next, projectCatalog: { ...h.catalog, binding: next } }
    // App keys the workspace by its binding and reopens Solve after the new catalog arrives.
    h.view.rerender(<ProjectSolarWorkspace key={JOB} {...h.props} />)
    return { ok: true }
  })
  h.mount({ openTool: h.row, onOpenCurrentDrawingVersion: recover })
  fireEvent.click(await screen.findByRole('button', { name: 'Open current drawing version' }))
  await screen.findByRole('option', { name: 'Current roof (8 panels)' })
  expect(screen.getByLabelText('Solver connection')).toHaveValue('current-solver')
  expect(screen.getByLabelText('Panel group')).toHaveValue('')
  expect(screen.getByRole('button', { name: 'Run solve' })).toBeDisabled()
  expect(h.submit).not.toHaveBeenCalled()
  expect(h.client.prepareRun).not.toHaveBeenCalled()
})

it('retires the recovery guard when a different drawing is mounted during refresh', async () => {
  const h = fixture('solar-solve-proposal')
  h.row.engine_op = 'solar_solve_proposal'
  h.client.readContext.mockResolvedValue({ ok: true, data: { ...context(),
    solve_preparation: { available: false, reason: 'STALE_VERSION' } } })
  const pending = deferred()
  const recover = vi.fn(() => pending.promise)
  h.mount({ openTool: h.row, onOpenCurrentDrawingVersion: recover })
  fireEvent.click(await screen.findByRole('button', { name: 'Open current drawing version' }))
  const guard = recover.mock.calls[0][1]
  expect(guard()).toBe(true)
  const next = { ...B, drawing_id: JOB }
  h.snapshot = { ...h.snapshot, binding: next }
  h.update({ solarBinding: next, projectCatalog: { ...h.catalog, binding: next } })
  expect(guard()).toBe(false)
  await act(async () => pending.resolve({ ok: false, reason: 'Old recovery result' }))
  expect(screen.queryByText('Old recovery result')).toBeNull()
  expect(h.submit).not.toHaveBeenCalled()
})

it.each(['solar-panel-groups', 'solar-solaredge-accept'])('explains revoked write access for %s without submitting', (name) => {
  const h = fixture(name)
  h.mount({ openTool: h.row })
  const guidance = 'You do not have write access for this Solar step. Ask a project owner to review your access before trying again.'
  expect(screen.queryByText(guidance)).toBeNull()
  const denied = { ...h.row, availability: { ...h.row.availability, entitled: false, runnable: false,
    refusal_reasons: ['ENTITLEMENT_REQUIRED'] } }
  h.rows = [denied]
  h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: h.rows }] } })
  expect(screen.getByText(guidance).getAttribute('role')).toBe('status')
  expect(h.submit).not.toHaveBeenCalled()
  const restored = { ...h.row, availability: { ...h.row.availability } }
  h.update({ projectCatalog: { ...h.catalog, families: [{ capabilities: [restored] }] } })
  expect(screen.queryByText(guidance)).toBeNull()
  expect(h.submit).not.toHaveBeenCalled()
})

it.each(['project_request_required', 'SIP_R4_WORKER_UNAVAILABLE', 'capability_not_ready'])(
  'does not describe %s as a write permission denial', (reason) => {
    const h = fixture('solar-panel-groups')
    const row = { ...h.row, availability: { ...h.row.availability, entitled: false,
      entitlement_reason: null, runnable: false, refusal_reasons: [reason] } }
    h.mount({ openTool: row, projectCatalog: { ...h.catalog, families: [{ capabilities: [row] }] } })
    expect(screen.queryByText(/You do not have write access for this Solar step/)).toBeNull()
    expect(h.submit).not.toHaveBeenCalled()
  })

it('does not describe denied read permission as lost write access', () => {
  const h = fixture('solar-string-data')
  const denied = { ...h.row, availability: { ...h.row.availability, entitled: false, runnable: false } }
  h.mount({ openTool: h.row, projectCatalog: { ...h.catalog, families: [{ capabilities: [denied] }] } })
  expect(screen.queryByText(/You do not have write access for this Solar step/)).toBeNull()
  expect(h.submit).not.toHaveBeenCalled()
})

it('authorizes in-place solar-size-strings confirmation from solar-panel-groups and exposes Open string sizing', async () => {
  const groups = Row('solar-panel-groups'), sizing = Row('solar-size-strings')
  const h = fixture(groups.name, { rows: [groups, sizing] })
  h.mount({ openTool: groups })
  const editor = last(h.graphs)
  expect(editor.sizingCatalogDigest).toBe(D)
  expect(typeof editor.onConfirmSizing).toBe('function')
  expect(typeof editor.onOpenSizing).toBe('function')
  const sizingIntent = { ...h.intent(), tool: sizing.name, catalogDigest: D }
  expect(await editor.onConfirmSizing(sizingIntent, optionsFor(h))).toBe(h.outcome)
  expect(h.submit).toHaveBeenCalledTimes(1)
  expect(h.submit.mock.calls[0][0].tool).toBe('solar-size-strings')
  editor.onOpenSizing()
  expect(h.props.onOpenTool).toHaveBeenCalledWith(sizing)
})
