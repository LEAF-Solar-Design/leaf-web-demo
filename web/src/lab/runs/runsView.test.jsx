import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createHash } from 'node:crypto'
import RunsView from './RunsView.jsx'
import { createValueStore } from './valueStore.js'
import { config } from '../../api.js'
import { notifyActiveScopeChanged } from '../../auth/activeScope.js'
import { canonicalJSON } from '../contract.js'
import { addBlock, connectPipe, emptyGraph, updateSettings } from '../canvas/graphDoc.js'
import { registry } from '../canvas/registry.js'

const surface = vi.hoisted(() => ({ current: null }))
const authority = vi.hoisted(() => ({ headers: {}, account: 'account-one' }))
vi.mock('../useLabSurfaceStatus.js', () => ({ useLabSurfaceStatus: () => surface.current }))
vi.mock('../../api.js', async importOriginal => ({ ...await importOriginal(), authHeaders: () => authority.headers }))
vi.mock('../../auth/activeScope.js', async importOriginal => ({ ...await importOriginal(), readActiveScope: () => authority.account }))
const originalConfig = { apiBase: config.apiBase, tenant: config.tenant }
afterEach(() => {
  cleanup(); surface.current = null; authority.headers = {}; authority.account = 'account-one'
  Object.assign(config, originalConfig)
  vi.restoreAllMocks(); vi.useRealTimers()
})
function identityRow(root, label, value, suffix = '') {
  const text = String(value ?? '')
  const row = root.getAllByText(`${label}:${suffix ? ` ${suffix}` : ''}`).find(element =>
    [...element.querySelectorAll('code')].some(code => text.length > 8 ? code.title === text : code.textContent === (text || 'Unavailable')))
  expect(row).toBeDefined()
  const identity = within(row).getByText(text.length > 8 ? `${text.slice(0, 8)}…` : text || 'Unavailable', { selector: 'code' })
  if (text.length > 8) {
    expect(identity).toHaveAttribute('title', text)
    expect(within(row).getByRole('button', { name: `Copy ${text}` })).toBeVisible()
  }
  return row
}

function evidenceField(section, label) {
  const summary = section.getByText(label, { selector: 'summary', exact: true })
  const details = summary.closest('details')
  if (!details.open) {
    expect(details).not.toHaveAttribute('open')
    fireEvent.click(summary)
    expect(details).toHaveAttribute('open')
  }
  return summary.nextElementSibling
}

const seed = () => {
  const store = createValueStore()
  store.upsertRun('r', { state: 'running', graph_revision: 4 })
  store.apply('r', { seq: 0, kind: 'value', block_id: 'count', payload: { result: { data: 3, as_of: Date.now() - 120000 } } })
  return store
}
const evidenceRun = (confirmation = true, confirmationOverrides = {}) => {
  const store = createValueStore()
  const digest = 'a'.repeat(64), parent = 'b'.repeat(64), rows = 'c'.repeat(64)
  const report = { schema: 'leafhft.block-suite-result.v1', suite_sha256: 'd'.repeat(64), rows_sha256: rows,
    candidates: [{ child_min_k: 1, select_tickets: 7, select_total_c: -0.0000000000001 }],
    chosen: confirmation ? { child_min_k: 1, select_tickets: 7 } : null,
    verdict: confirmation ? 'fail' : 'no_candidate', reasons: ['selection and confirmation remain distinct'],
    confirm_report: confirmation ? { verdict: 'insufficient', reasons: ['too few confirmation tickets'],
      parent: { select: { n_tickets: 7 }, confirm: { n_tickets: 2 } },
      child: { select: { n_tickets: 7 }, confirm: { n_tickets: 2 } },
      calibration: { parent: { n: 0, mean_claimed_prob: null, win_rate: null },
        child: { n: 2, mean_claimed_prob: 0.5000000000000001, win_rate: 0 } },
      confirm_comparison: { paired_ci95_c: [null, null], child_minus_parent_mean_c: -0.0000000000001 },
      confirm_tickets: { parent: [], child: [{ market_id: 'synthetic-final-ticket' }] },
      protocol: { draws: 10, seed: 7 }, splits: { select: { rows: 30 }, confirm: { rows: 20 } },
      ...confirmationOverrides } : null }
  const evidence = { policy: { schema: 'leaf.lab-corpus-policy.v1', version: 1, digest,
    parent_suite_sha256: parent, parameters: { min_select_tickets: 0 },
    lineage: { doc_id: 'saved-composition', graph_revision: 2, graph_sha256: 'e'.repeat(64) } },
    policy_digest: digest, evaluated_suite_sha256: report.suite_sha256,
    context: { corpus: { material_id: 'synthetic-corpus', sha256: rows },
      suite: { material_id: 'synthetic-suite', sha256: parent } },
    row_count: 80, rows_sha256: rows, result_sha256: 'f'.repeat(64),
    run_id: 'evaluation', job_id: 'durable-evaluation', worker_id: 'evaluator', attempt: 2, evaluation: report }
  store.upsertRun('evaluation', { state: 'running', graph_revision: 2 })
  store.apply('evaluation', { seq: 0, kind: 'value', block_id: 'corpus', payload: { result: { data: JSON.stringify(evidence) } } })
  store.apply('evaluation', { seq: 1, kind: 'finished', payload: {} })
  return { store, evidence }
}
const signPlan = plan => {
  const { digest: unused, ...unsigned } = plan
  return { ...unsigned, digest: createHash('sha256').update(canonicalJSON(unsigned)).digest('hex') }
}
const freezePlan = value => {
  if (value && typeof value === 'object') { Object.values(value).forEach(freezePlan); Object.freeze(value) }
  return value
}
const recoveryFixture = (nodes, runId = 'source/run ?', revision = 7) => {
  const blocks = nodes.map(([block_id, disposition, reason_category, status = disposition === 'retained' ? 'complete' : 'failed'], index) => ({
    block_id, disposition, reason_category, idempotency_key: `lab:${runId}:${block_id}:corpus:v1`,
    job_id: status === null ? null : `authoritative-job-${index}`, status,
    receipt_sha256: status === null ? null : 'b'.repeat(64),
  }))
  const selected = blocks.filter(block => block.disposition === 'selected').map(block => block.block_id)
  const unresolved = blocks.filter(block => block.disposition === 'unresolved').map(block => block.block_id)
  return signPlan({ schema: 'leaf.lab-corpus-recovery-plan.v1',
    source: { run_id: runId, doc_id: 'original-document', graph_revision: revision, graph_sha256: 'a'.repeat(64), state: 'finished' },
    blocks, selected_failed_block_ids: selected,
    retained_completed_block_ids: blocks.filter(block => block.disposition === 'retained').map(block => block.block_id),
    unresolved_block_ids: unresolved,
    draft_graph: selected.length && !unresolved.length ? { schema: 'leaf.lab-graph.v1',
      blocks: selected.map(id => ({ id, registry: { id: 'corpus-evaluator', version: '1.0.0', code_sha256: 'c'.repeat(64) },
        settings: { project_id: 'synthetic-project' } })), pipes: [], outputs: {} } : null,
    execution_allowed: false, confirmation_required: true })
}
const smallRecoveryPlan = freezePlan(recoveryFixture([
  ['failed-timeout', 'selected', 'timeout'], ['completed-pass', 'retained', 'completed'],
  ['completed-verdict-fail', 'retained', 'completed'],
]))
const largeRecoveryPlan = freezePlan(recoveryFixture([
  ['timeout-node', 'selected', 'timeout'], ['resource-node', 'selected', 'resource_exhausted'],
  ['completed-pass', 'retained', 'completed'], ['completed-verdict-fail', 'retained', 'completed'],
  ['invalid-node', 'unresolved', 'invalid_input'], ['missing-node', 'unresolved', 'missing_job', null],
  ['running-node', 'unresolved', 'job_nonterminal', 'running'], ['cleanup-node', 'unresolved', 'cleanup_unconfirmed'],
  ['access-node', 'unresolved', 'access_revoked'], ['runtime-node', 'unresolved', 'runtime_unavailable'],
  ['verification-node', 'unresolved', 'verification_required'], ['<img src=x onerror=alert(1)>', 'unresolved', 'unknown_failure'],
]))
const recoveryStore = plan => {
  const store = createValueStore()
  store.upsertRun(plan.source.run_id, { state: plan.source.state, graph_revision: plan.source.graph_revision })
  return store
}
// Empty-store renders without mock discover server runs; this client has none.
const offlineClient = () => ({ currentDocId: () => 'doc-a', head: vi.fn(async () => ({ ok: false })),
  revision: vi.fn(async () => ({ ok: false })) })
const deferred = () => {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}
const recoveryResponse = (plan, { text = JSON.stringify(plan), status = 200, media = 'application/json', gate } = {}) => {
  const reader = { read: vi.fn().mockImplementationOnce(async () => {
    if (gate) await gate.promise
    return { done: false, value: new TextEncoder().encode(text) }
  }).mockResolvedValue({ done: true }), cancel: vi.fn().mockResolvedValue(), releaseLock: vi.fn() }
  return { ok: status === 200, status, headers: { get: name => name === 'content-type' ? media : null },
    body: { getReader: () => reader }, reader }
}
const reviewRecovery = () => fireEvent.click(screen.getByRole('button', { name: 'Review recovery options' }))
const expectRecoveryGets = fetchImpl => {
  expect(fetchImpl.mock.calls.length).toBeGreaterThan(0)
  for (const [url, options] of fetchImpl.mock.calls) {
    expect(url).toMatch(/\/recovery-plan\?include_cleanup=true$/)
    expect(options.method).toBe('GET')
    expect(options.body).toBeUndefined()
  }
}

const cleanupFixture = (state = 'confirmed_reaped') => {
  const plan = recoveryFixture([
    ['BTC', 'retained', 'completed'], ['ETH', 'unresolved', 'cancelled'],
  ])
  plan.schema = 'leaf.lab-corpus-recovery-plan.v2'
  plan.blocks.forEach(block => {
    block.cleanup_evidence = { schema: 'leaf.lab-corpus-cleanup-evidence.v1', job_id: block.job_id,
      attempt: 1, state: 'unconfirmed', cancel: null, receipt: null }
  })
  const evidence = plan.blocks[1].cleanup_evidence
  if (state !== 'unconfirmed') {
    const tag = { run_id: plan.source.run_id, block_id: 'ETH', attempt: 1, fence: 7, reason: 'deadline' }
    Object.assign(evidence, { state, cancel: tag, receipt: { attempt: 1, cancel: { ...tag },
      reaped: state === 'confirmed_reaped', not_started: state === 'confirmed_not_started' } })
  }
  return signPlan(plan)
}

describe('Runs factual cleanup evidence', () => {
  it.each([
    ['unconfirmed', 'Unconfirmed'], ['confirmed_reaped', 'Confirmed reaped'],
    ['confirmed_not_started', 'Confirmed not started'],
  ])('renders retained BTC and %s ETH from one source without execution calls', async (state, label) => {
    const plan = freezePlan(cleanupFixture(state))
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(plan))
    render(<RunsView store={recoveryStore(plan)} fetchImpl={fetchImpl} mock />)
    expect(fetchImpl).not.toHaveBeenCalled()
    reviewRecovery()
    const preview = within(await screen.findByRole('region', { name: 'Recovery options preview' }))
    expect(preview.getByText('BTC')).toBeVisible()
    expect(preview.getByText('ETH')).toBeVisible()
    const eth = within(preview.getByText('ETH').closest('li'))
    expect(eth.getByText(`Cleanup: ${label} · attempt: 1`)).toBeVisible()
    expect(identityRow(eth, 'Job', 'authoritative-job-1', '· status: failed')).toBeVisible()
    expect(identityRow(preview, 'Source run', plan.source.run_id, '· finished')).toBeVisible()
    expect(identityRow(preview, 'Graph digest', plan.source.graph_sha256)).toBeVisible()
    expect(preview.getByText('Execution is unavailable in this preview. A later execution stage requires confirmation.')).toBeVisible()
    expect(screen.getAllByRole('button')).toHaveLength(7)
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expectRecoveryGets(fetchImpl)
  })
  it('reads a default v1 plan as having no cleanup proof', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(smallRecoveryPlan))
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    const preview = within(await screen.findByRole('region', { name: 'Recovery options preview' }))
    expect(preview.getAllByText('Cleanup: Unconfirmed · attempt: Unavailable')).toHaveLength(3)
    expectRecoveryGets(fetchImpl)
  })
  it.each([
    ['extra block field', plan => { plan.blocks[1].safe_to_start = true }],
    ['missing evidence', plan => { delete plan.blocks[1].cleanup_evidence }],
    ['extra evidence', (plan, e) => { e.private = 'private-never-display' }],
    ['wrong schema', (plan, e) => { e.schema = 'unexpected' }],
    ['foreign job', (plan, e) => { e.job_id = 'private-never-display' }],
    ['negative attempt', (plan, e) => { e.attempt = -1 }],
    ['bool attempt', (plan, e) => { e.attempt = true }],
    ['null attempt', (plan, e) => { e.attempt = null }],
    ['wrong state', (plan, e) => { e.state = 'safe_to_start' }],
    ['missing tag', (plan, e) => { e.cancel = null }],
    ['foreign run', (plan, e) => { e.cancel.run_id = 'private-never-display' }],
    ['foreign block', (plan, e) => { e.cancel.block_id = 'BTC' }],
    ['wrong tag attempt', (plan, e) => { e.cancel.attempt = 2 }],
    ['zero fence', (plan, e) => { e.cancel.fence = 0 }],
    ['bool fence', (plan, e) => { e.cancel.fence = true }],
    ['wrong reason', (plan, e) => { e.cancel.reason = 'private-never-display' }],
    ['extra tag', (plan, e) => { e.cancel.actor = 'private-never-display' }],
    ['missing receipt', (plan, e) => { e.receipt = null }],
    ['extra receipt', (plan, e) => { e.receipt.worker_id = 'private-never-display' }],
    ['wrong receipt attempt', (plan, e) => { e.receipt.attempt = 2 }],
    ['changed receipt fence', (plan, e) => { e.receipt.cancel.fence = 8 }],
    ['extra receipt tag', (plan, e) => { e.receipt.cancel.private = 'private-never-display' }],
    ['both facts true', (plan, e) => { e.receipt.not_started = true }],
    ['both facts false', (plan, e) => { e.receipt.reaped = false }],
    ['nonboolean fact', (plan, e) => { e.receipt.reaped = 1 }],
    ['inconsistent fact state', (plan, e) => { e.state = 'confirmed_not_started' }],
    ['unconfirmed with receipt', (plan, e) => { e.state = 'unconfirmed' }],
    ['unbound proof', (plan, e) => {
      Object.assign(plan.blocks[1], { job_id: null, status: null, receipt_sha256: null })
      e.job_id = null
    }],
    ['wrong source', plan => { plan.source.graph_sha256 = 'd'.repeat(64) }],
    ['wrong revision', plan => { plan.source.graph_revision = 9 }],
    ['v1 with proof fields', plan => { plan.schema = 'leaf.lab-corpus-recovery-plan.v1' }],
    ['execution granted', plan => { plan.execution_allowed = true }],
  ])('refuses signed v2 tamper: %s', async (unused, change) => {
    const baseline = cleanupFixture(), mutable = JSON.parse(JSON.stringify(baseline))
    change(mutable, mutable.blocks[1].cleanup_evidence)
    const store = recoveryStore(baseline)
    store.upsertRun(baseline.source.run_id, { doc_id: baseline.source.doc_id,
      graph_sha256: baseline.source.graph_sha256 })
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(signPlan(mutable)))
    render(<RunsView store={store} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await screen.findByText('Recovery options unavailable. The plan could not be verified.')
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(screen.queryByText(/private-never-display/)).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expectRecoveryGets(fetchImpl)
  })
  it('rejects a changed cleanup fact under the previous digest', async () => {
    const baseline = cleanupFixture(), changed = JSON.parse(JSON.stringify(baseline))
    changed.blocks[1].cleanup_evidence.cancel.fence = 8
    changed.blocks[1].cleanup_evidence.receipt.cancel.fence = 8
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(changed))
    render(<RunsView store={recoveryStore(baseline)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await screen.findByText('Recovery options unavailable. The plan could not be verified.')
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expectRecoveryGets(fetchImpl)
  })
})

describe('Runs recovery options preview', () => {
  it('reviews a frozen three-node plan only on explicit clicks and retains completed verdict fail', async () => {
    authority.headers = { Authorization: 'one' }
    const fetchImpl = vi.fn().mockImplementation(async () => recoveryResponse(smallRecoveryPlan))
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    expect(fetchImpl).not.toHaveBeenCalled()
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    reviewRecovery(); reviewRecovery()
    const preview = within(await screen.findByRole('region', { name: 'Recovery options preview' }))
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    const [url, options] = fetchImpl.mock.calls[0]
    expect(url).toBe(`${config.apiBase}/api/lab/runs/${encodeURIComponent(smallRecoveryPlan.source.run_id)}/recovery-plan?include_cleanup=true`)
    expect(options).toMatchObject({ method: 'GET', credentials: 'same-origin', redirect: 'error', cache: 'no-store',
      headers: { Authorization: 'one', 'X-Tenant-Id': config.tenant, accept: 'application/json' } })
    expect(preview.getByText('Source document: original-document · revision 7')).toBeVisible()
    expect(identityRow(preview, 'Graph digest', smallRecoveryPlan.source.graph_sha256)).toBeVisible()
    expect(identityRow(preview, 'Plan digest', smallRecoveryPlan.digest)).toBeVisible()
    for (const [label, ids] of [['Selected failed nodes', smallRecoveryPlan.selected_failed_block_ids],
      ['Retained completed nodes', smallRecoveryPlan.retained_completed_block_ids]]) {
      const group = within(preview.getByRole('region', { name: label }))
      expect(group.getAllByRole('listitem').map(row => row.querySelector('strong').textContent)).toEqual(ids)
    }
    for (const block of smallRecoveryPlan.blocks) expect(identityRow(within(preview.getByText(block.block_id).closest('li')), 'Job', block.job_id, `· status: ${block.status}`)).toBeVisible()
    expect(preview.getByText(/including verdict fail/)).toBeVisible()
    expect(preview.getByText('Preparation available for the selected failed nodes.')).toBeVisible()
    expect(screen.getAllByRole('button')).toHaveLength(8)
    expect(preview.queryByText(/synthetic-project|leaf.lab-graph/)).toBeNull()
    reviewRecovery()
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    await screen.findByRole('region', { name: 'Recovery options preview' })
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expectRecoveryGets(fetchImpl)
  })
  it('keeps twelve nodes readable with unresolved explanations and hostile identities as inert text', async () => {
    const mutable = JSON.parse(JSON.stringify(largeRecoveryPlan))
    mutable.source.doc_id = '<svg onload=alert(2)>'
    mutable.blocks[11].job_id = '<script>alert(3)</script>'
    const plan = freezePlan(signPlan(mutable))
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(plan))
    const view = render(<RunsView store={recoveryStore(plan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    const preview = within(await screen.findByRole('region', { name: 'Recovery options preview' }))
    expect(preview.getByText('Preparation blocked: unresolved nodes need review.')).toBeVisible()
    expect(preview.getAllByRole('listitem')).toHaveLength(12)
    for (const [label, disposition] of [['Selected failed nodes', 'selected'], ['Retained completed nodes', 'retained'], ['Unresolved nodes', 'unresolved']]) {
      const group = within(preview.getByRole('region', { name: label }))
      expect(group.getByRole('heading', { name: label })).toBeVisible()
      expect(group.getAllByRole('listitem').map(row => row.querySelector('strong').textContent))
        .toEqual(plan.blocks.filter(block => block.disposition === disposition).map(block => block.block_id))
    }
    for (const reason of ['Input needs correction (invalid_input)', 'Authoritative job missing (missing_job)',
      'Job is still pending or running (job_nonterminal)', 'Failure cause is unverified (unknown_failure)']) {
      expect(preview.getByText(reason)).toBeVisible()
    }
    expect(identityRow(preview, 'Job', null, '· status: Unavailable')).toBeVisible()
    expect(preview.getByText('<img src=x onerror=alert(1)>')).toBeVisible()
    expect(identityRow(within(preview.getByText(plan.blocks[11].block_id).closest('li')), 'Job', '<script>alert(3)</script>', '· status: failed')).toBeVisible()
    expect(preview.getByText('Source document: <svg onload=alert(2)> · revision 7')).toBeVisible()
    expect(view.container.querySelector('img, script, svg')).toBeNull()
    expect(screen.getAllByRole('button')).toHaveLength(16)
    expectRecoveryGets(fetchImpl)
  })
  it('does not offer recovery on running, missing, or local runs', () => {
    const store = seed()
    store.upsertRun('absent', { state: 'missing' })
    store.upsertRun('local', { state: 'finished' })
    const fetchImpl = vi.fn()
    render(<RunsView store={store} fetchImpl={fetchImpl} mock />)
    expect(screen.queryByRole('button', { name: 'Review recovery options' })).toBeNull()
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([
    ['wrong schema', plan => { plan.schema = 'unexpected' }],
    ['executable response', plan => { plan.execution_allowed = true }],
    ['missing confirmation', plan => { plan.confirmation_required = false }],
    ['unexpected execution action', plan => { plan.execute_url = '/api/evaluate' }],
    ['wrong run', plan => { plan.source.run_id = 'another-run' }],
    ['wrong revision', plan => { plan.source.graph_revision = 8 }],
    ['nonterminal source', plan => { plan.source.state = 'running' }],
    ['invalid source digest', plan => { plan.source.graph_sha256 = 'not-a-digest' }],
    ['duplicate selected node', plan => { plan.selected_failed_block_ids.push('failed-timeout') }],
    ['overlapping membership', plan => { plan.unresolved_block_ids.push('completed-pass') }],
    ['missing membership', plan => { plan.retained_completed_block_ids.pop() }],
    ['missing block', plan => { plan.blocks.pop() }],
    ['duplicate block', plan => { plan.blocks.push(plan.blocks[0]) }],
    ['wrong disposition', plan => { plan.blocks[0].disposition = 'retained' }],
    ['wrong job intent', plan => { plan.blocks[0].idempotency_key = 'another-intent' }],
    ['retained failed execution', plan => { plan.blocks[1].status = 'failed' }],
    ['unknown reason', plan => { plan.blocks[0].reason_category = '<script>untrusted</script>' }],
    ['unbounded blocks', plan => { plan.blocks = Array(201).fill(plan.blocks[0]) }],
    ['unbounded membership', plan => { plan.unresolved_block_ids = Array(201).fill('missing') }],
    ['wrong draft selection', plan => { plan.draft_graph.blocks[0].id = 'completed-pass' }],
  ])('refuses a signed but invalid plan: %s', async (unused, change) => {
    const plan = JSON.parse(JSON.stringify(smallRecoveryPlan)); change(plan)
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(signPlan(plan)))
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await screen.findByText('Recovery options unavailable. The plan could not be verified.')
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expectRecoveryGets(fetchImpl)
  })
  it.each(['doc_id', 'graph_sha256'])('checks the stored source %s when available', async field => {
    const store = recoveryStore(smallRecoveryPlan)
    store.upsertRun(smallRecoveryPlan.source.run_id, { [field]: field === 'doc_id' ? 'different-document' : 'c'.repeat(64) })
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(smallRecoveryPlan))
    render(<RunsView store={store} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await screen.findByText('Recovery options unavailable. The plan could not be verified.')
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expectRecoveryGets(fetchImpl)
  })
  it.each(['digest', 'malformed', 'oversized', 'media', 'redirect'])('refuses %s responses safely without retries', async kind => {
    const tampered = { ...smallRecoveryPlan, source: { ...smallRecoveryPlan.source, doc_id: 'tampered-document' } }
    const response = recoveryResponse(kind === 'digest' ? tampered : smallRecoveryPlan, {
      ...(kind === 'malformed' ? { text: 'private server exception: invalid JSON' } : {}),
      ...(kind === 'oversized' ? { text: ' '.repeat(524289) } : {}),
      ...(kind === 'media' ? { media: 'text/html' } : {}),
    })
    if (kind === 'redirect') response.redirected = true
    const fetchImpl = vi.fn().mockResolvedValue(response)
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await screen.findByText('Recovery options unavailable. The plan could not be verified.')
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(screen.queryByText(/private server exception|tampered-document/)).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expectRecoveryGets(fetchImpl)
  })
  it.each([401, 403])('shows safe feedback for %s without exposing the server error body', async status => {
    const response = recoveryResponse(null, { status, text: 'private exception /secret/path credential=never-display' })
    const fetchImpl = vi.fn().mockResolvedValue(response)
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await screen.findByText(status === 401 ? 'Sign in again to review recovery options.' : 'You no longer have access to these recovery options.')
    expect(response.reader.read).not.toHaveBeenCalled()
    expect(screen.queryByText(/private exception|credential=never-display/)).toBeNull()
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expectRecoveryGets(fetchImpl)
  })
  it.each(['account', 'auth', 'api', 'tenant'])('rechecks %s after body completion even without a scope event', async kind => {
    const gate = deferred(), response = recoveryResponse(smallRecoveryPlan, { gate })
    const fetchImpl = vi.fn().mockResolvedValue(response)
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await waitFor(() => expect(response.reader.read).toHaveBeenCalledTimes(1))
    if (kind === 'account') authority.account = 'account-two'
    if (kind === 'auth') authority.headers = { Authorization: 'two' }
    if (kind === 'api') config.apiBase = '/another-api'
    if (kind === 'tenant') config.tenant = 'another-tenant'
    await act(async () => { gate.resolve() })
    await screen.findByText('Run or account context changed. Review recovery options again.')
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expectRecoveryGets(fetchImpl)
  })
  it('clears verified evidence when the account scope changes', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(recoveryResponse(smallRecoveryPlan))
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await screen.findByRole('region', { name: 'Recovery options preview' })
    act(() => { authority.account = 'account-two'; notifyActiveScopeChanged() })
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(screen.getByText('Run or account context changed. Review recovery options again.')).toBeVisible()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it('keeps the new account response when an old account body completes later', async () => {
    const gate = deferred(), oldResponse = recoveryResponse(smallRecoveryPlan, { gate })
    const mutable = JSON.parse(JSON.stringify(smallRecoveryPlan))
    mutable.blocks[0].job_id = 'current-authoritative-job'
    const currentPlan = freezePlan(signPlan(mutable))
    const fetchImpl = vi.fn().mockResolvedValueOnce(oldResponse).mockResolvedValueOnce(recoveryResponse(currentPlan))
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await waitFor(() => expect(oldResponse.reader.read).toHaveBeenCalledTimes(1))
    act(() => { authority.account = 'account-two'; notifyActiveScopeChanged() })
    expect(oldResponse.reader.cancel).toHaveBeenCalled()
    reviewRecovery()
    await screen.findByTitle(currentPlan.digest)
    await act(async () => { gate.resolve() })
    expect(identityRow(screen, 'Job', 'current-authoritative-job', '· status: failed')).toBeVisible()
    expect(screen.queryByTitle(smallRecoveryPlan.digest)).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expectRecoveryGets(fetchImpl)
  })
  it('invalidates a pending body even if account changes are batched back to the original account', async () => {
    const gate = deferred(), response = recoveryResponse(smallRecoveryPlan, { gate })
    const fetchImpl = vi.fn().mockResolvedValue(response)
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await waitFor(() => expect(response.reader.read).toHaveBeenCalledTimes(1))
    act(() => {
      authority.account = 'account-two'; notifyActiveScopeChanged()
      authority.account = 'account-one'; notifyActiveScopeChanged()
    })
    expect(response.reader.cancel).toHaveBeenCalled()
    await act(async () => { gate.resolve() })
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(screen.getByText('Run or account context changed. Review recovery options again.')).toBeVisible()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it.each(['run', 'revision', 'store'])('keeps only the current plan when bodies finish in reverse order after a %s change', async kind => {
    const gate = deferred(), oldResponse = recoveryResponse(smallRecoveryPlan, { gate })
    const currentPlan = freezePlan(recoveryFixture([['current-node', 'selected', 'timeout']], kind === 'run' ? 'current-run' : smallRecoveryPlan.source.run_id, kind === 'revision' ? 8 : 7))
    const fetchImpl = vi.fn().mockResolvedValueOnce(oldResponse).mockResolvedValueOnce(recoveryResponse(currentPlan))
    const store = recoveryStore(smallRecoveryPlan)
    const view = render(<RunsView store={store} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await waitFor(() => expect(oldResponse.reader.read).toHaveBeenCalledTimes(1))
    if (kind === 'revision') act(() => store.upsertRun(currentPlan.source.run_id, { graph_revision: 8 }))
    else view.rerender(<RunsView store={recoveryStore(currentPlan)} fetchImpl={fetchImpl} mock />)
    expect(oldResponse.reader.cancel).toHaveBeenCalled()
    reviewRecovery()
    await screen.findByRole('region', { name: 'Recovery options preview' })
    expect(screen.getByText('current-node')).toBeVisible()
    await act(async () => { gate.resolve() })
    expect(screen.getByText('current-node')).toBeVisible()
    expect(screen.queryByText('failed-timeout')).toBeNull()
    expect(identityRow(screen, 'Plan digest', currentPlan.digest)).toBeVisible()
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expectRecoveryGets(fetchImpl)
  })
  it('cancels body reading on unmount and ignores its late completion', async () => {
    const gate = deferred(), response = recoveryResponse(smallRecoveryPlan, { gate })
    const fetchImpl = vi.fn().mockResolvedValue(response)
    const view = render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    await waitFor(() => expect(response.reader.read).toHaveBeenCalledTimes(1))
    view.unmount()
    expect(response.reader.cancel).toHaveBeenCalled()
    await act(async () => { gate.resolve() })
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it('aborts a pending request on unmount', async () => {
    const gate = deferred(), fetchImpl = vi.fn().mockReturnValue(gate.promise)
    const view = render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    reviewRecovery()
    const signal = fetchImpl.mock.calls[0][1].signal
    view.unmount()
    expect(signal.aborted).toBe(true)
    await act(async () => { gate.resolve(recoveryResponse(smallRecoveryPlan)) })
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
  })
  it('bounds a stalled body lifetime and never automatically retries', async () => {
    vi.useFakeTimers()
    const gate = deferred(), response = recoveryResponse(smallRecoveryPlan, { gate })
    const fetchImpl = vi.fn().mockResolvedValue(response)
    render(<RunsView store={recoveryStore(smallRecoveryPlan)} fetchImpl={fetchImpl} mock />)
    await act(async () => { reviewRecovery() })
    expect(response.reader.read).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(10001) })
    expect(screen.getByText('Recovery options unavailable. The plan could not be verified.')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Review recovery options' })).toBeEnabled()
    expect(response.reader.cancel).toHaveBeenCalled()
    await act(async () => { gate.resolve(); await vi.advanceTimersByTimeAsync(20000) })
    expect(screen.queryByRole('region', { name: 'Recovery options preview' })).toBeNull()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expectRecoveryGets(fetchImpl)
  })
})

describe('Runs view', () => {
  it.each([
    ['parent ticket shortfall', 'insufficient', 19, 37, 8, ['Parent needs 1 more qualifying confirmation ticket (19 of 20).']],
    ['child and group shortfalls', 'insufficient', 26, 17, 1, [
      'Child needs 3 more qualifying confirmation tickets (17 of 20).',
      'Confirmation needs 1 more expiry group (1 of 2).',
    ]],
    ['interval crossing zero', 'inconclusive', 30, 37, 8, ['The paired 95% interval still crosses or touches zero.']],
  ])('explains the evidence needed for %s while retaining the saved policy', (_, verdict, parent, child, groups, messages) => {
    const { store, evidence } = evidenceRun(true, {
      verdict, parent: { confirm: { n_tickets: parent } }, child: { confirm: { n_tickets: child } },
      protocol: { min_confirm_tickets: 20, min_confirm_groups: 2 },
      splits: { confirm: { groups } },
      confirm_comparison: { paired_ci95_c: [-5, 8], child_minus_parent_mean_c: 1 },
    })
    render(<RunsView store={store} mock />)
    const section = within(screen.getByRole('region', { name: 'Corpus evaluation evidence' }))
    expect(section.getByRole('heading', { name: 'What would resolve confirmation' })).toBeVisible()
    for (const message of messages) expect(section.getByText(message)).toBeVisible()
    expect(section.getByText(/Replaying the pinned inputs adds no new confirmation evidence/)).toBeVisible()
    expect(section.getByText(/same saved policy/)).toBeVisible()
    expect(identityRow(section, 'Policy digest', evidence.policy_digest)).toBeVisible()
  })
  it('leaves conclusive confirmation outcomes without resolution guidance', () => {
    const { store } = evidenceRun(true, { verdict: 'worse' })
    render(<RunsView store={store} mock />)
    expect(screen.queryByRole('heading', { name: 'What would resolve confirmation' })).toBeNull()
  })
  it('displays complete policy and evaluation evidence without rounding an insufficient outcome into success', () => {
    const { store, evidence } = evidenceRun()
    render(<RunsView store={store} mock />)
    const section = within(screen.getByRole('region', { name: 'Corpus evaluation evidence' }))
    expect(identityRow(section, 'Policy digest', evidence.policy_digest)).toBeVisible()
    expect(identityRow(section, 'Parent suite digest', evidence.policy.parent_suite_sha256)).toBeVisible()
    expect(section.getByText('Policy version: 1')).toBeVisible()
    expect(section.getByText('Verdict: fail')).toBeVisible()
    expect(section.getByText('Confirmation verdict: insufficient')).toBeVisible()
    const field = label => evidenceField(section, label)
    expect(JSON.parse(field('Policy and graph lineage').textContent)).toEqual(evidence.policy)
    expect(JSON.parse(field('Selection evidence').textContent)).toEqual({
      candidates: evidence.evaluation.candidates, chosen: evidence.evaluation.chosen })
    expect(JSON.parse(field('Calibration').textContent)).toEqual(evidence.evaluation.confirm_report.calibration)
    expect(JSON.parse(field('Uncertainty').textContent)).toEqual(evidence.evaluation.confirm_report.confirm_comparison)
    expect(field('Confirmation reasons')).toHaveTextContent('too few confirmation tickets')
    expect(field('Input identities')).toHaveTextContent('synthetic-corpus')
    expect(field('Input identities')).toHaveTextContent('durable-evaluation')
    fireEvent.click(section.getByText('Complete evaluation evidence'))
    expect(field('Evaluation report')).toBeVisible()
    expect(JSON.parse(field('Evaluation report').textContent)).toEqual(evidence.evaluation)
  })
  it('keeps missing confirmation, calibration and uncertainty explicit after completion', () => {
    const { store } = evidenceRun(false)
    render(<RunsView store={store} mock />)
    const section = within(screen.getByRole('region', { name: 'Corpus evaluation evidence' }))
    expect(section.getByText('Verdict: no_candidate')).toBeVisible()
    expect(section.getByText('Confirmation verdict: Unavailable (not evaluated)')).toBeVisible()
    for (const label of ['Confirmation evidence', 'Calibration', 'Uncertainty']) {
      expect(evidenceField(section, label)).toHaveTextContent('Unavailable (not evaluated)')
    }
    expect(section.queryByText('Verdict: pass')).toBeNull()
  })
  it('compares three retained values, including two block outputs from the same run and a failed run', async () => {
    const { store, evidence } = evidenceRun()
    const add = (run, block, runRevision, state, report) => {
      const result = { ...evidence, run_id: run, evaluation: report }
      store.upsertRun(run, { graph_revision: runRevision, state })
      store.apply(run, { seq: store.getRun(run).lastSeq + 1, kind: 'value', block_id: block,
        payload: { result: { data: JSON.stringify(result) } } })
    }
    add('evaluation', 'second-evaluator', 2, 'finished', { ...evidence.evaluation, confirm_report: null })
    add('other-run', 'corpus', 3, 'failed', {
      ...evidence.evaluation, verdict: 'pass', confirm_report: { verdict: 'better', reasons: ['positive interval'],
        confirm_comparison: { paired_ci95_c: [1, 2], child_minus_parent_mean_c: 1.5 } },
    })
    const snapshot = store.getRuns()
    render(<RunsView store={store} mock />)
    screen.getByText('Compare corpus evaluations').parentElement.open = true
    const first = await screen.findByLabelText('Report 1')
    const second = screen.getByLabelText('Report 2')
    const third = screen.getByLabelText('Report 3 (optional)')
    const choose = (select, label) => fireEvent.change(select, {
      target: { value: within(select).getByRole('option', { name: label }).value },
    })
    const original = /· corpus · result · revision 2 · evaluation$/
    choose(first, original)
    expect(within(second).getByRole('option', { name: original })).toBeDisabled()
    expect(screen.queryByRole('table')).toBeNull()
    choose(second, /second-evaluator.*revision 2/)
    const table = within(screen.getByRole('table', { name: 'Corpus evaluation comparison' }))
    expect(table.getAllByRole('columnheader')).toHaveLength(3)
    choose(third, /revision 3 · other-run/)
    expect(table.getAllByRole('columnheader')).toHaveLength(4)
    const values = label => within(table.getByRole('rowheader', { name: label }).parentElement)
      .getAllByRole('cell').map(cell => cell.textContent)
    expect(values('Run state')).toEqual(['finished', 'finished', 'failed'])
    expect(values('Confirmation verdict')).toEqual(['insufficient', 'Unavailable', 'better'])
    expect(values('Paired 95% interval (cents)')).toEqual(['Unavailable', 'Unavailable', '1 to 2'])
    expect(values('Confirmation reasons')).toEqual(['too few confirmation tickets', 'Unavailable', 'positive interval'])
    expect(store.getRuns()).toBe(snapshot)
    act(() => store.resetSnapshot('other-run', { state: 'failed', graph_revision: 3 }))
    expect(third).toHaveValue('')
    expect(table.getAllByRole('columnheader')).toHaveLength(3)
  })
  it('rejects invalid composition edits while retaining the last composition and completed evidence', () => {
    const { store, evidence } = evidenceRun()
    const manifest = registry['constant@1.0.0']
    let graph = addBlock(emptyGraph(), manifest)
    graph = updateSettings(graph, graph.blocks[0].id, { value: 3 })
    const previous = JSON.stringify(graph)
    const previousRun = store.getRun('evaluation')
    expect(() => { graph = updateSettings(graph, graph.blocks[0].id, { value: 'invalid' }) }).toThrow()
    expect(() => { graph = connectPipe(graph, {
      from: { node: graph.blocks[0].id, port: 'result' }, to: { node: graph.blocks[0].id, port: 'missing' },
    }) }).toThrow()
    expect(JSON.stringify(graph)).toBe(previous)
    expect(store.getRun('evaluation')).toBe(previousRun)
    render(<RunsView store={store} mock />)
    expect(identityRow(screen, 'Policy digest', evidence.policy_digest)).toBeVisible()
    expect(screen.getByText('Confirmation verdict: insufficient')).toBeVisible()
  })
  it('shows execution failure as an explicit output error', () => {
    const store = createValueStore()
    store.upsertRun('failed-evaluation', { state: 'running' })
    store.apply('failed-evaluation', { seq: 0, kind: 'value', block_id: 'corpus',
      payload: { result: { data: null, error: { code: 'lab_corpus_failed' } } } })
    render(<RunsView store={store} mock />)
    expect(screen.getByText('Output error: lab corpus failed')).toBeVisible()
    expect(screen.queryByRole('region', { name: 'Corpus evaluation evidence' })).toBeNull()
  })
  it('says the worker status is unavailable instead of offline when the store read failed', () => {
    surface.current = { worker: { state: 'unavailable', reason: 'lab_store_unavailable' } }
    render(<RunsView store={createValueStore()} client={offlineClient()} />)
    expect(screen.getByText('Lab worker status is unavailable right now.')).toBeVisible()
    expect(screen.queryByText('Worker offline')).toBeNull()
    expect(screen.queryByText('Worker paused')).toBeNull()
    expect(screen.queryByText('Worker status unavailable')).toBeNull()
    expect(screen.queryByText(/^Queue age/)).toBeNull()
  })
  it('offers Resume for an auth-expired run and retries its registered stream once', () => {
    const store = seed(), retry = vi.fn()
    store.setStreamControl('r', { retry, stop: vi.fn() })
    const view = render(<RunsView store={store} mock />)
    expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull()
    act(() => store.setTransport('r', { status: 'auth_expired' }))
    expect(screen.getByText('Sign in again, then resume')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Resume' }))
    expect(retry).toHaveBeenCalledTimes(1)
    act(() => store.setTransport('r', { status: 'connected' }))
    expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull()
    view.unmount()
  })
  it('renders worker offline, paused, transport lag and stale source as separate indicators', () => {
    surface.current = { worker: { paused: true, workers: [{ heartbeat_age_s: 61 }], queue_age_max_s: 17 } }
    const store = seed(); store.setTransport('r', { status: 'connected', lagMs: 12 })
    render(<RunsView store={store} />)
    expect(screen.getByText('Worker offline')).toBeVisible()
    expect(screen.getByText('Worker paused')).toBeVisible()
    expect(screen.getByText('Stale source')).toBeVisible()
    expect(screen.getByText('Queue age: 17s')).toBeVisible()
    expect(screen.getByText('Stream: connected · lag: 12 ms')).toBeVisible()
    expect(screen.getByText('Source age: 120s')).toBeVisible()
  })
  it('does not confuse an offline worker with fresh source data or healthy transport', () => {
    surface.current = { worker: { paused: false, workers: [], queue_age_max_s: 0 } }
    const store = seed()
    store.apply('r', { seq: 1, kind: 'value', block_id: 'count', payload: { result: { data: 4, as_of: Date.now() } } })
    render(<RunsView store={store} />)
    expect(screen.getByText('Worker offline')).toBeVisible()
    expect(screen.queryByText('Stale source')).toBeNull()
    expect(screen.queryByText('Worker paused')).toBeNull()
  })
  it('keeps a stale source visible when a worker is online at the heartbeat boundary', () => {
    surface.current = { worker: { paused: false, workers: [{ heartbeat_age_s: 60 }] } }
    render(<RunsView store={seed()} />)
    expect(screen.queryByText('Worker offline')).toBeNull()
    expect(screen.getByText('Stale source')).toBeVisible()
  })
  it('posts cancel only once while the request is pending or accepted', async () => {
    const fetchImpl = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ cancel_requested: true }) })
    render(<RunsView store={seed()} fetchImpl={fetchImpl} mock />)
    const cancel = screen.getByRole('button', { name: 'Cancel' })
    fireEvent.click(cancel); fireEvent.click(cancel)
    await screen.findByText('Cancellation requested')
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expect(fetchImpl.mock.calls[0][0]).toBe(`${config.apiBase}/api/lab/runs/r/cancel`)
    expect(fetchImpl.mock.calls[0][1].method).toBe('POST')
    expect(cancel).toBeDisabled()
  })
  it('shows recovered gaps, bounded summaries and event/drop counts with newest runs first', () => {
    const store = createValueStore({ maxEvents: 1 })
    store.upsertRun('older', { state: 'finished', graph_revision: 1 })
    store.upsertRun('newer', { state: 'running', graph_revision: 2 })
    store.addGap('newer', { recovered: true })
    store.apply('newer', { seq: 0, kind: 'value', block_id: 'block', payload: { out: 'x'.repeat(500) } })
    store.apply('newer', { seq: 1, kind: 'value', block_id: 'block', payload: { out: 'x'.repeat(500) } })
    render(<RunsView store={store} mock />)
    expect(screen.getByText('Recovered from a snapshot after a gap')).toBeVisible()
    expect(screen.getAllByRole('article')[0]).toHaveAccessibleName('Run newer')
    const run = within(screen.getByRole('article', { name: 'Run newer' }))
    expect(run.getByText('Events: 1 · Dropped: 1')).toBeVisible()
    expect(run.getByText(/^out:/).textContent).toHaveLength(205)
  })
  it('reads worker details when the shared hook supplies only posture', async () => {
    surface.current = { state: 'on', posture: 'local' }
    const fetchImpl = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ worker: { paused: true, workers: [] } }) })
    render(<RunsView store={createValueStore()} fetchImpl={fetchImpl} client={offlineClient()} />)
    await screen.findByText('Worker paused')
    expect(fetchImpl.mock.calls[0][0]).toBe(`${config.apiBase}/api/lab/status`)
  })
  it('updates an individual block from the shared store', async () => {
    const store = seed(); render(<RunsView store={store} mock />)
    act(() => store.apply('r', { seq: 1, kind: 'value', block_id: 'count', payload: { result: { data: 99, as_of: Date.now() } } }))
    await waitFor(() => expect(screen.getByText(/result:.*99/)).toBeVisible())
  })
})

describe('corpus job lineage', () => {
  const lineage = (first = 'queued', second = 'running') => ({
    corpus: true,
    source: { run_id: 'r', graph_revision: 4, graph_sha256: 'a'.repeat(64), input_digest: 'b'.repeat(64) },
    blocks: [first, second, 'not submitted'].map((status, index) => ({
      block_id: ['first', 'second', 'third'][index], status,
      job_id: index === 2 ? null : 'job-' + index, attempt: index === 2 ? null : index + 1,
      inputs: { corpus_sha256: 'c'.repeat(64), suite_sha256: 'd'.repeat(64), settings_sha256: 'e'.repeat(64) },
    })),
  })
  const respond = value => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } })
  const show = () => fireEvent.click(screen.getByRole('button', { name: 'Show corpus jobs' }))
  const panel = () => within(screen.getByRole('region', { name: 'Corpus jobs' }))

  it('reads active jobs on demand and refreshes the same pinned lineage after the run finishes', async () => {
    const store = seed()
    const terminal = lineage('failed', 'completed')
    terminal.blocks[2].status = 'unavailable'
    surface.current = { worker: { workers: [] } }
    const fetchImpl = vi.fn().mockResolvedValueOnce(respond(lineage())).mockResolvedValueOnce(respond(terminal))
    render(<RunsView store={store} fetchImpl={fetchImpl} />)
    expect(fetchImpl).not.toHaveBeenCalled()
    show()
    expect(await panel().findByText('job-0')).toBeTruthy()
    expect(panel().getByText('first').closest('li').textContent).toContain('Queued')
    expect(panel().getByText('second').closest('li').textContent).toContain('Running')
    expect(panel().getByText('third').closest('li').textContent).toContain('Not submitted')
    expect(panel().getByText('bbbbbbbb…', { selector: 'code' })).toHaveAttribute('title', 'b'.repeat(64))
    expect(panel().getAllByTitle('e'.repeat(64))).toHaveLength(3)
    act(() => store.apply('r', { seq: 1, kind: 'finished', payload: {} }))
    fireEvent.click(panel().getByRole('button', { name: 'Refresh corpus jobs' }))
    expect(await panel().findByText('job-1')).toBeTruthy()
    expect(panel().getByText('first').closest('li').textContent).toContain('Failed')
    expect(panel().getByText('second').closest('li').textContent).toContain('Completed')
    expect(panel().getByText('third').closest('li').textContent).toContain('Unavailable')
    expect(fetchImpl.mock.calls).toHaveLength(2)
    for (const [url, options] of fetchImpl.mock.calls) {
      expect(url).toMatch(/\/runs\/r\/corpus-jobs$/)
      expect(options.method).toBe('GET')
    }
  })

  it.each(['wrong revision', 'missing job ID', 'ordinary run'])('withholds lineage for %s', async variant => {
    const data = lineage()
    if (variant === 'wrong revision') data.source.graph_revision = 3
    if (variant === 'missing job ID') data.blocks[0].job_id = null
    surface.current = { worker: { workers: [] } }
    const fetchImpl = vi.fn().mockResolvedValue(respond(variant === 'ordinary run' ? { corpus: false } : data))
    render(<RunsView store={seed()} fetchImpl={fetchImpl} />)
    show()
    expect(await panel().findByText(variant === 'ordinary run'
      ? 'No corpus jobs for this run.' : 'Corpus job status unavailable. Try refreshing.')).toBeTruthy()
    expect(panel().queryByText('job-1')).toBeNull()
  })

  it('discards in-flight lineage when account scope changes', async () => {
    surface.current = { worker: { workers: [] } }
    let complete
    const fetchImpl = vi.fn().mockImplementation(() => new Promise(resolve => { complete = resolve }))
    render(<RunsView store={seed()} fetchImpl={fetchImpl} />)
    show()
    const signal = fetchImpl.mock.calls[0][1].signal
    act(() => { authority.account = 'account-two'; notifyActiveScopeChanged() })
    expect(signal.aborted).toBe(true)
    await act(async () => complete(respond(lineage())))
    expect(panel().queryByText('job-0')).toBeNull()
    expect(panel().getByRole('button', { name: 'Show corpus jobs' }).disabled).toBe(false)
  })
})

describe('server run discovery after a reload', () => {
  const json = (value, status = 200) => new Response(JSON.stringify(value),
    { status, headers: { 'content-type': 'application/json' } })
  const discoveryClient = () => ({ currentDocId: () => 'doc-a', head: vi.fn(async () => ({ ok: true, revision: 3 })),
    revision: vi.fn(async () => ({ ok: true, graph: { blocks: [] } })) })
  const discoveryFetch = (listStatus = 200) => vi.fn(async url => {
    const path = String(url).slice(config.apiBase.length)
    if (path === '/api/lab/runs?doc_id=doc-a&project_id=') {
      return listStatus === 200 ? json({ runs: [{ run_id: 'run-1', state: 'finished', graph_revision: 3, doc_id: 'doc-a',
        project_id: '', submission_id: 'v1.1234567890123.' + 'a'.repeat(32) }] }) : json({ detail: 'unavailable' }, listStatus)
    }
    if (path === '/api/lab/runs/run-1') return json({ run_id: 'run-1', state: 'finished', graph_revision: 3 })
    if (path === '/api/lab/runs/run-1/events?after_seq=-1&limit=500') {
      return json({ events: [{ seq: 0, kind: 'value', block_id: 'add', payload: { result: { data: 42 } }, at: new Date().toISOString() },
        { seq: 1, kind: 'finished', payload: {} }] })
    }
    if (path === '/api/lab/status') return json({ worker: null })
    return json({ detail: 'unexpected' }, 404)
  })

  it('shows the server runs for the current document after a reload', async () => {
    const store = createValueStore(), client = discoveryClient(), fetchImpl = discoveryFetch()
    render(<RunsView store={store} client={client} fetchImpl={fetchImpl} />)
    const run = await screen.findByRole('article', { name: 'Run run-1' })
    expect(within(run).getByText(/^finished/)).toBeVisible()
    await waitFor(() => expect(store.getRun('run-1')?.transport.status).toBe('finished'))
    expect(within(run).getByText(/result:.*42/)).toBeVisible()
    expect(screen.queryByText('No runs yet. Run a saved revision from the graph.')).toBeNull()
    expect(client.head).toHaveBeenCalledTimes(1)
    expect(client.head).toHaveBeenCalledWith('doc-a')
    expect(client.revision).toHaveBeenCalledWith('doc-a', 3)
  })

  it('does not discover when the store already holds a run', async () => {
    const client = discoveryClient(), fetchImpl = discoveryFetch()
    render(<RunsView store={seed()} client={client} fetchImpl={fetchImpl} />)
    expect(await screen.findByRole('article', { name: 'Run r' })).toBeTruthy()
    expect(client.head).not.toHaveBeenCalled()
  })

  it('does not discover while hidden or in mock mode', () => {
    const hiddenClient = discoveryClient(), mockClient = discoveryClient()
    render(<RunsView store={createValueStore()} client={hiddenClient} fetchImpl={discoveryFetch()} hidden />)
    render(<RunsView store={createValueStore()} client={mockClient} fetchImpl={discoveryFetch()} mock />)
    expect(hiddenClient.head).not.toHaveBeenCalled()
    expect(mockClient.head).not.toHaveBeenCalled()
  })

  it('says previous runs could not be loaded when discovery fails', async () => {
    const client = discoveryClient()
    render(<RunsView store={createValueStore()} client={client} fetchImpl={discoveryFetch(500)} />)
    expect(await screen.findByText('Previous runs could not be loaded.')).toBeVisible()
    expect(screen.getByText('No runs yet. Run a saved revision from the graph.')).toBeVisible()
    expect(screen.queryByRole('article')).toBeNull()
  })
})
