// @vitest-environment node
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSolarProjectClient } from './solarProjectClient.js'
import { createRunSubmissionRequest } from '../runIntent.js'
import {
  PROJECT_CHECKOUT_AUTH_RECLAIM_KEY,
  clearCheckoutAuthReturn,
  completeCheckoutAuthReturn,
  consumeProjectCheckoutAuthReclaim,
  stageCheckoutAuthReturn,
} from '../checkoutIdentity.js'
import { projectSolarCheckoutState } from './solarProjectAppModel.js'
import { webcrypto } from 'node:crypto'
import { engineeringTotalsPath, createEngineeringTotalsRecord } from './projectReconciliation.js'

const O = '11111111-1111-1111-1111-111111111111'
const P = '22222222-2222-2222-2222-222222222222'
const D = '33333333-3333-3333-3333-333333333333'
const V = '44444444-4444-4444-4444-444444444444'
const J = '55555555-5555-5555-5555-555555555555'
const binding = { kind: 'project', organization_id: O, project_id: P, drawing_id: D, input_version_id: V }
const digest = 'sha256:' + 'a'.repeat(64)
const token = () => 'lco1.' + 'b'.repeat(64)
const identity = { organization_id: O, project_id: P, drawing_id: D }
const lease = { holder: 'editor', acquired: '2026-01-01T00:00:00Z', expires: '2099-01-01T00:00:00Z', fence: '9007199254740993' }
const acquired = () => ({ ...identity, acquired: true, checkout: lease, checkout_capability: token() })
const contextData = { context: { ...identity, input_version_id: V, head_version_id: V, is_head: true }, intake: {} }
const job = (changes = {}) => ({ job_id: J, org_id: O, project_id: P, input_version_id: V,
  tool_name: 'solar-settings', status: 'complete', execution_context: { schema: 'leaf.solar-project-graph-job.v1', drawing_id: D }, ...changes })
const readData = { result: { ...identity, input_version_id: V, schema: 'leaf.solar-project-read.v1',
  adapter: 'project-local-graph-read', tool: 'solar-string-data', tool_manifest_sha256: digest,
  current_required: false, drawing_changed: false, output: { historical: true } } }
function response(data, status = 200) { return { ok: status >= 200 && status < 300, status, json: async () => data } }
function deferred() { let resolve; const promise = new Promise((done) => { resolve = done }); return { promise, resolve } }
const clients = []
function setup(data = contextData, status = 200, options = {}) {
  const fetchImpl = vi.fn(async () => response(data, status))
  const onUnauthorized = vi.fn()
  const client = createSolarProjectClient({ fetchImpl, apiBase: 'https://api.test', authHeaders: () => ({ Authorization: 'Bearer synthetic' }), onUnauthorized, ...options })
  client.setScope(binding, 'session-1')
  clients.push(client)
  const intent = (changes = {}) => client.prepareRun({ tool: 'solar-settings', params: { expected_rev: 0 }, catalogDigest: digest, idempotencyKey: 'request-1', ...changes })
  return { client, fetchImpl, onUnauthorized, intent }
}
afterEach(() => { for (const client of clients.splice(0)) client.dispose(); vi.useRealTimers() })
const init = (fetchImpl) => fetchImpl.mock.calls.at(-1)[1]

describe('scope-bound engineering project files', () => {
  const graphSha256 = 'a'.repeat(64), drafts = ['002', '0', '01', '1', '00.8000']
  const record = () => createEngineeringTotalsRecord(binding, graphSha256, drafts)
  const content = () => JSON.stringify(record())
  const path = engineeringTotalsPath(binding)
  const save = { graphSha256, drafts, expectedRevision: 2, idempotencyKey: 'engineering-1' }
  const sha = async (text) => Array.from(new Uint8Array(await webcrypto.subtle.digest('SHA-256', new TextEncoder().encode(text))),
    (byte) => byte.toString(16).padStart(2, '0')).join('')
  const file = async (changes = {}) => ({ file_id: J, path, media_type: 'application/json',
    content: content(), revision: 3, content_sha256: await sha(content()), ...changes })
  const loaded = async (changes = {}) => ({ organization_id: O, project_id: P, can_write: true, file: await file(), ...changes })
  const saved = async (changes = {}) => ({ file: await file(), receipt: { project_id: P, action: 'file_put' }, replayed: false, ...changes })
  afterEach(() => vi.unstubAllGlobals())

  it('loads only the targeted file and hashes its exact UTF-8 content', async () => {
    const digest = vi.fn((...args) => webcrypto.subtle.digest(...args))
    vi.stubGlobal('crypto', { subtle: { digest } })
    const { client, fetchImpl } = setup(await loaded({ can_write: false }))
    expect(await client.loadEngineeringTotals({ graphSha256 })).toEqual({ ok: true, status: 200,
      data: { record: record(), revision: 3, canWrite: false } })
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/files/by-path?path=${encodeURIComponent(path)}`)
    expect(init(fetchImpl).method).toBe('GET')
    expect(init(fetchImpl).headers).toMatchObject({ 'X-Org-Id': O, 'X-Project-Id': P })
    expect(init(fetchImpl)).not.toHaveProperty('body')
    expect(digest).toHaveBeenCalledWith('SHA-256', new TextEncoder().encode(content()))
    expect(fetchImpl).toHaveBeenCalledOnce()
  })

  it('loads absence and read-only access without requiring hashing', async () => {
    vi.stubGlobal('crypto', undefined)
    for (const can_write of [true, false]) {
      const { client } = setup(await loaded({ file: null, can_write }))
      expect(await client.loadEngineeringTotals({ graphSha256 })).toEqual({ ok: true, status: 200,
        data: { record: null, revision: 0, canWrite: can_write } })
    }
  })

  it('PUTs canonical content, CAS revision and caller idempotency key and accepts replay', async () => {
    vi.stubGlobal('crypto', webcrypto)
    for (const replayed of [false, true]) {
      const data = await saved({ replayed }); delete data.file.content
      const { client, fetchImpl } = setup(data)
      expect(await client.saveEngineeringTotals(save)).toEqual({ ok: true, status: 200,
        data: { record: record(), revision: 3, canWrite: true } })
      expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/files`)
      expect(init(fetchImpl).method).toBe('PUT')
      expect(init(fetchImpl).headers).toMatchObject({ 'Idempotency-Key': 'engineering-1', 'Content-Type': 'application/json' })
      expect(JSON.parse(init(fetchImpl).body)).toEqual({ path, media_type: 'application/json', content: content(), expected_revision: 2 })
    }
  })

  it('round-trips blank and zero DC and accepts the boundary CAS revisions', async () => {
    vi.stubGlobal('crypto', webcrypto)
    for (const [expectedRevision, dc] of [[0, ''], [2147483646, '0']]) {
      const values = [...drafts.slice(0, 4), dc]
      const boundRecord = createEngineeringTotalsRecord(binding, graphSha256, values)
      const text = JSON.stringify(boundRecord)
      const stored = await file({ content: text, content_sha256: await sha(text), revision: expectedRevision + 1 })
      const { client, fetchImpl } = setup(await saved({ file: stored }))
      expect((await client.saveEngineeringTotals({ ...save, drafts: values, expectedRevision })).data)
        .toEqual({ record: boundRecord, revision: expectedRevision + 1, canWrite: true })
      fetchImpl.mockResolvedValueOnce(response(await loaded({ file: stored })))
      expect((await client.loadEngineeringTotals({ graphSha256 })).data.record.values[4]).toBe(dc)
    }
  })

  it('rejects malformed outer scopes, files, records and integrity hashes without leaking content', async () => {
    vi.stubGlobal('crypto', webcrypto)
    const { client, fetchImpl } = setup()
    const wrongBinding = { ...binding, project_id: J }
    const foreignContent = JSON.stringify(createEngineeringTotalsRecord(wrongBinding, graphSha256, drafts))
    const noncanonical = content() + '\n'
    const invalid = [await loaded({ organization_id: J }), await loaded({ project_id: J }),
      await loaded({ can_write: 1 }), await loaded({ file: undefined })]
    for (const changes of [{ file_id: 'bad' }, { path: 'other.json' }, { media_type: 'text/plain' },
      { revision: 0 }, { revision: true }, { revision: 2147483648 }, { content_sha256: 'b'.repeat(64) },
      { content: foreignContent, content_sha256: await sha(foreignContent) },
      { content: noncanonical, content_sha256: await sha(noncanonical) }]) invalid.push(await loaded({ file: await file(changes) }))
    for (const data of invalid) {
      fetchImpl.mockResolvedValueOnce(response(data))
      expect(await client.loadEngineeringTotals({ graphSha256 })).toEqual({ ok: false, status: null,
        reason: 'SIP_R7_RESPONSE_INVALID', envelope: null })
    }
  })

  it('requires strict CAS receipts with matching file metadata, hash and next revision', async () => {
    vi.stubGlobal('crypto', webcrypto)
    const { client, fetchImpl } = setup()
    const invalid = [await saved({ receipt: { project_id: J, action: 'file_put' } }),
      await saved({ receipt: { project_id: P, action: 'file_delete' } }), await saved({ replayed: 0 })]
    for (const changes of [{ path: 'other' }, { media_type: 'text/plain' }, { file_id: 'bad' },
      { revision: 2 }, { revision: 4 }, { content_sha256: 'b'.repeat(64) }]) invalid.push(await saved({ file: await file(changes) }))
    for (const data of invalid) {
      fetchImpl.mockResolvedValueOnce(response(data))
      expect((await client.saveEngineeringTotals(save)).reason).toBe('SIP_R7_RESPONSE_INVALID')
    }
    const envelope = refusal('revision_conflict')
    fetchImpl.mockResolvedValueOnce(response(envelope, 409))
    expect(await client.saveEngineeringTotals(save)).toEqual({ ok: false, status: 409, reason: 'revision_conflict', envelope })
  })

  it('validates inputs locally and derives ownership from the captured scope', async () => {
    vi.stubGlobal('crypto', webcrypto)
    const { client, fetchImpl } = setup(await saved())
    for (const expectedRevision of [-1, true, '2', 2.5, NaN, 2147483647]) {
      expect((await client.saveEngineeringTotals({ ...save, expectedRevision })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    for (const idempotencyKey of ['', ' ', 'ÃƒÂ©'.repeat(129), token()]) {
      expect((await client.saveEngineeringTotals({ ...save, idempotencyKey })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect((await client.loadEngineeringTotals({ graphSha256: 'bad' })).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect((await client.saveEngineeringTotals({ ...save, drafts: [] })).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect(fetchImpl).not.toHaveBeenCalled()
    expect((await client.saveEngineeringTotals({ ...save, binding: { ...binding, project_id: J } })).ok).toBe(true)
    expect(JSON.parse(JSON.parse(init(fetchImpl).body).content).binding.project_id).toBe(P)
  })

  it('never bypasses missing or failed SubtleCrypto for an existing record or PUT', async () => {
    const readData = await loaded(), writeData = await saved()
    for (const crypto of [undefined, { subtle: { digest: async () => { throw Error('unavailable') } } }]) {
      vi.stubGlobal('crypto', crypto)
      const { client, fetchImpl } = setup(readData)
      expect((await client.loadEngineeringTotals({ graphSha256 })).reason).toBe('SIP_R7_RESPONSE_INVALID')
      fetchImpl.mockResolvedValueOnce(response(writeData))
      expect((await client.saveEngineeringTotals(save)).reason).toBe('SIP_R7_RESPONSE_INVALID')
    }
  })

  it('discards late GET and PUT responses across authority and binding ABA changes', async () => {
    vi.stubGlobal('crypto', webcrypto)
    for (const write of [false, true]) for (const authority of [false, true]) {
      const { client, fetchImpl } = setup()
      const old = deferred(); fetchImpl.mockReturnValueOnce(old.promise)
      const pending = write ? client.saveEngineeringTotals(save) : client.loadEngineeringTotals({ graphSha256 })
      const signal = init(fetchImpl).signal
      client.setScope(authority ? binding : { ...binding, input_version_id: J }, authority ? 'session-2' : 'session-1')
      client.setScope(binding, 'session-1')
      expect(signal.aborted).toBe(true)
      old.resolve(response(write ? await saved() : await loaded()))
      expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
    }
  })

  it('aborts pending responses and hashing and discards late digest results after scope revocation', async () => {
    for (const write of [false, true]) {
      const data = write ? await saved() : await loaded()
      for (const changeScope of [false, true]) {
        const hashing = deferred(), started = deferred()
        vi.stubGlobal('crypto', { subtle: { digest: vi.fn(() => { started.resolve(); return hashing.promise }) } })
        const { client } = setup(data), controller = new AbortController()
        const pending = write ? client.saveEngineeringTotals({ ...save, signal: controller.signal })
          : client.loadEngineeringTotals({ graphSha256, signal: controller.signal })
        await started.promise
        if (changeScope) {
          client.setScope(binding, 'session-2'); client.setScope(binding, 'session-1')
        } else controller.abort()
        expect((await pending).reason).toBe(changeScope ? 'SIP_R7_SCOPE_STALE' : 'SIP_R7_ABORTED')
        hashing.resolve(await webcrypto.subtle.digest('SHA-256', new TextEncoder().encode(content())))
      }
      const { client, fetchImpl } = setup(data), controller = new AbortController(), old = deferred()
      fetchImpl.mockReturnValueOnce(old.promise)
      const pending = write ? client.saveEngineeringTotals({ ...save, signal: controller.signal })
        : client.loadEngineeringTotals({ graphSha256, signal: controller.signal })
      controller.abort()
      expect((await pending).reason).toBe('SIP_R7_ABORTED')
      old.resolve(response(data))
    }
  })
})

const estimateCard = { schema: 'leaf.solar-estimate-rate-card.v1', label: 'TEST RATES', currency: 'USD',
  version: 'TEST-1', rates: [{ line_id: 'panels', unit: 'ea', rate: '1.005' }] }
function estimateFixture() {
  const line = { line_id: 'panels', category: 'equipment', description: 'Panels', unit: 'ea', quantity: '2.000',
    status: 'computed', reason: null, priceable: true, source: {} }
  return { schema: 'leaf.solar-estimate.v1', label: 'TEST RATES', currency: 'USD', rate_version: 'TEST-1',
    complete: true, priced_subtotal: '2.01', unpriced_count: 0, content_sha256: 'a'.repeat(64),
    takeoff_sha256: 'b'.repeat(64), rate_card_sha256: 'c'.repeat(64),
    source_binding: { ...identity, input_version_id: V, graph_sha256: 'd'.repeat(64), intake_sha256: 'e'.repeat(64) },
    takeoff: { schema: 'leaf.solar-takeoff.v1', complete: true, source: { project_id: P, drawing_id: D,
      graph_sha256: 'd'.repeat(64), drawing_version: 1 }, lines: [line] }, rate_card: estimateCard,
    lines: [{ ...line, rate: '1.005', amount: '2.01', pricing_reason: null }] }
}
function estimateReceipt() {
  return { result: { schema: 'leaf.project-estimate.v1', saved: true, content_sha256: 'a'.repeat(64),
    estimate: estimateFixture(), publication: { ...identity, parent_version_id: V, request_id: J,
      drawing_version: { version_id: J, org_id: O, project_id: P, drawing_id: D } } } }
}

describe('canonical estimate custody', () => {
  const save = { requestId: J, rateCard: estimateCard, catalogDigest: digest }
  it('forwards supplied shift terms in the saved rate card', async () => {
    const h = setup(acquired())
    await h.client.acquireCheckout()
    const card = { ...estimateCard, overtime: { worked_minutes: 510, ordinary_hour_cents: 2400,
      threshold_minutes: 480, extra_premium_percent: 50 } }
    const receipt = estimateReceipt()
    receipt.result.estimate.rate_card = card
    h.fetchImpl.mockResolvedValueOnce(response(receipt))
    expect((await h.client.saveEstimate({ ...save, rateCard: card })).ok).toBe(true)
    expect(JSON.parse(init(h.fetchImpl).body).rate_card).toEqual(card)
  })

  it('sends every dated rate window and leaves overlap decisions to the estimate route', async () => {
    const h = setup(acquired())
    await h.client.acquireCheckout()
    const as_of = '2026-02-01T00:00:00Z'
    const rates = [
      { ...estimateCard.rates[0], start: '2026-01-01T00:00:00Z', end: as_of },
      { ...estimateCard.rates[0], rate: '3', start: as_of, end: '2026-03-01T00:00:00Z' },
    ]
    const card = { ...estimateCard, as_of, rates }
    const receipt = estimateReceipt()
    receipt.result.estimate.rate_card = card
    h.fetchImpl.mockResolvedValueOnce(response(receipt))
    expect((await h.client.saveEstimate({ ...save, rateCard: card })).ok).toBe(true)
    expect(JSON.parse(init(h.fetchImpl).body).rate_card).toEqual(card)
    const overlapping = { ...card, rates: [...rates, { ...rates[1], rate: '4' }] }
    h.fetchImpl.mockResolvedValueOnce(new Response(JSON.stringify({ error: { reason_code: 'RATE_WINDOW_OVERLAP' } }),
      { status: 400, headers: { 'Content-Type': 'application/json' } }))
    expect(await h.client.saveEstimate({ ...save, rateCard: overlapping }))
      .toMatchObject({ ok: false, status: 400, reason: 'RATE_WINDOW_OVERLAP' })
    expect(JSON.parse(init(h.fetchImpl).body).rate_card).toEqual(overlapping)
    const calls = h.fetchImpl.mock.calls.length
    expect((await h.client.saveEstimate({ ...save, rateCard: { ...estimateCard, rates } })).ok).toBe(false)
    expect((await h.client.saveEstimate({ ...save, rateCard: { ...card, rates: estimateCard.rates } })).ok).toBe(false)
    expect(h.fetchImpl).toHaveBeenCalledTimes(calls)
  })

  it('requires a held checkout, then forwards only the copied rate card and catalog with private proof', async () => {
    const h = setup(acquired())
    expect(await h.client.saveEstimate(save)).toMatchObject({ ok: false, reason: 'SIP_R7_CHECKOUT_NOT_HELD' })
    expect(h.fetchImpl).not.toHaveBeenCalled()
    await h.client.acquireCheckout()
    h.fetchImpl.mockResolvedValueOnce(response(estimateReceipt()))
    expect((await h.client.saveEstimate(save)).ok).toBe(true)
    expect(url(h.fetchImpl)).toContain(`/versions/${V}/estimates`)
    expect(init(h.fetchImpl)).toMatchObject({ method: 'POST', cache: 'no-store', headers: {
      Authorization: 'Bearer synthetic', 'X-Org-Id': O, 'X-Project-Id': P,
      'X-Checkout-Capability': token(), 'Idempotency-Key': J } })
    expect(JSON.parse(init(h.fetchImpl).body)).toEqual({ rate_card: estimateCard, catalog_digest: digest })
    expect(await h.client.saveEstimate({ ...save, requestId: 'not-a-uuid' })).toMatchObject({ ok: false })
    expect(await h.client.saveEstimate({ ...save, rateCard: { ...estimateCard, version: 'x'.repeat(262144) } })).toMatchObject({ ok: false })
  })
  it.each(['parent', 'request', 'child', 'organization', 'digest', 'source'])('refuses a mismatching %s receipt', async (field) => {
    const h = setup(acquired())
    await h.client.acquireCheckout()
    const receipt = estimateReceipt(), r = receipt.result
    if (field === 'parent') r.publication.parent_version_id = J
    if (field === 'request') r.publication.request_id = V
    if (field === 'child') r.publication.drawing_version.version_id = V
    if (field === 'organization') r.publication.drawing_version.org_id = J
    if (field === 'digest') r.content_sha256 = 'f'.repeat(64)
    if (field === 'source') r.estimate.source_binding.input_version_id = J
    h.fetchImpl.mockResolvedValueOnce(response(receipt))
    expect(await h.client.saveEstimate(save)).toMatchObject({ ok: false, reason: 'SIP_R7_RESPONSE_INVALID' })
  })
  it('binds reads to the selected successor while retaining the origin parent', async () => {
    const result = { ...estimateReceipt().result, ...identity, input_version_id: J }
    const h = setup({ result })
    h.client.setScope({ ...binding, input_version_id: J }, 'session-1')
    expect((await h.client.readEstimate()).ok).toBe(true)
    h.client.setScope(binding, 'session-1')
    expect((await h.client.readEstimate()).ok).toBe(false)
    h.fetchImpl.mockResolvedValueOnce(response({ result: { schema: 'leaf.project-estimate.v1', saved: false,
      ...identity, input_version_id: V } }))
    expect(await h.client.readEstimate()).toMatchObject({ ok: true, data: { result: { saved: false } } })
  })
  it('refuses late save success after a source switch', async () => {
    const h = setup(acquired()), pending = deferred()
    await h.client.acquireCheckout()
    h.fetchImpl.mockReturnValueOnce(pending.promise)
    const saving = h.client.saveEstimate(save)
    h.client.setScope({ ...binding, input_version_id: J }, 'session-1')
    pending.resolve(response(estimateReceipt()))
    expect(await saving).toMatchObject({ ok: false, reason: 'SIP_R7_SCOPE_STALE' })
  })
  it('exports exact UTF8 bytes with a quoted matching ETag without checkout', async () => {
    const h = setup(), raw = ' \n' + JSON.stringify(estimateFixture()) + '\n'
    h.fetchImpl.mockResolvedValueOnce(new Response(raw, { headers: { ETag: '"' + 'a'.repeat(64) + '"' } }))
    const outcome = await h.client.exportEstimate({ contentSha256: 'a'.repeat(64) })
    expect(outcome.ok).toBe(true)
    expect(new TextDecoder().decode(outcome.data.bytes)).toBe(raw)
    expect(init(h.fetchImpl).headers['X-Checkout-Capability']).toBeUndefined()
  })
  it('cancels oversized export streams and refuses changed caller guards and ETags', async () => {
    const h = setup(), cancel = vi.fn()
    h.fetchImpl.mockResolvedValueOnce({ ok: true, status: 200, headers: new Headers({ ETag: '"' + 'a'.repeat(64) + '"' }),
      body: new ReadableStream({ start(controller) { controller.enqueue(new Uint8Array(262145)) }, cancel }) })
    expect((await h.client.exportEstimate({ contentSha256: 'a'.repeat(64) })).ok).toBe(false)
    expect(cancel).toHaveBeenCalled()
    h.fetchImpl.mockResolvedValueOnce(new Response(JSON.stringify(estimateFixture()), { headers: { ETag: '"wrong"' } }))
    expect((await h.client.exportEstimate({ contentSha256: 'a'.repeat(64) })).ok).toBe(false)
    expect((await h.client.exportEstimate({ contentSha256: 'a'.repeat(64), isCurrent: () => false })).ok).toBe(false)
  })
})

it('requests opt-in frame preparation and rejects mismatched frame/revision metadata', async () => {
  const prepared = { ...contextData, intake: { solar_design_graph: { rev: 4 }, solar_design_graph_sha256: 'a'.repeat(64) },
    solve_preparation: { schema: 'leaf.project-solve-preparation.v1', available: true, graph_revision: 4,
      graph_sha256: 'a'.repeat(64), frames: [{ id: 'frame-1', name: 'Roof', panel_count: 2 }],
      frame_ref: 'frame-1', request: { grid: {} } } }
  const h = setup(prepared)
  expect((await h.client.readContext({ solveFrame: 'frame-1' })).ok).toBe(true)
  expect(h.fetchImpl.mock.calls[0][0]).toContain('solve_frame=frame-1')
  prepared.solve_preparation.frame_ref = 'frame-2'
  expect((await h.client.readContext({ solveFrame: 'frame-1' })).ok).toBe(false)
  prepared.solve_preparation.frame_ref = 'frame-1'
  prepared.solve_preparation.graph_revision = 5
  expect((await h.client.readContext({ solveFrame: 'frame-1' })).ok).toBe(false)
  prepared.solve_preparation.graph_revision = 4
  prepared.context = { ...prepared.context, project_id: J }
  expect((await h.client.readContext({ solveFrame: 'frame-1' })).ok).toBe(false)
})
const url = (fetchImpl) => fetchImpl.mock.calls.at(-1)[0]
const refusal = (reason) => ({ error: { reason_code: reason, error_code: 'BAD_PARAMS', retryable: false }, detail: { preserved: true } })
const custody = () => ({ delegated: true, delegation_id: J, fence: lease.fence, expires_at: lease.expires })
const approveRequest = { confirmationId: 'confirmation-1', sessionId: 'assistant-1', inputVersionId: V }
const edgeCounts = { pdf_matrices: 1, pdf_panels: 2, matchable_grids: 1, bridge_grids: 0, frames: 1,
  matched_frames: 1, group_strings: 1, bridge_strings: 0, strings: 1, assigned_panels: 2,
  unassigned_panels: 0, partial_strings: 0 }
function edgeData(report = false, changes = {}) {
  return { schema: report ? 'leaf.solar-project-solaredge-report-result.v1' : 'leaf.solar-project-import-source.v1',
    kind: report ? 'solaredge-report' : 'solaredge-pdf', ...identity, input_version_id: V,
    source_intake_sha256: 'd'.repeat(64), graph_sha256: 'e'.repeat(64), graph_project_id: 'design-1',
    ...(report ? { source_artifact_id: 'a'.repeat(64), counts: edgeCounts } : { page_count: 1 }),
    [report ? 'report' : 'source']: artifact({ media_type: report ? 'application/json' : 'application/pdf',
      filename: report ? 'solaredge-report.json' : 'solaredge-source.pdf' }), ...changes }
}
function artifact(changes = {}) {
  const artifactId = 'c'.repeat(64)
  return { ...identity, source_version_id: V, source_intake_sha256: 'd'.repeat(64), graph_sha256: 'e'.repeat(64),
    artifact_id: artifactId, media_type: 'text/csv', filename: 'strings.csv', byte_length: 3,
    content_sha256: 'f'.repeat(64), schema: 'leaf.solar-project-artifact-ref.v1',
    download: `/api/projects/${P}/drawings/${D}/solar-artifacts/${artifactId}`, ...changes }
}

describe('project Solar transport and lifecycle', () => {
  it('delegates only private possession to one approved run without acquiring or renewing', async () => {
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValueOnce(response(custody()))
    const before = client.getSnapshot()
    expect(await client.delegateApprovedRun(approveRequest)).toMatchObject({ ok: true, data: custody() })
    expect(url(fetchImpl)).toBe('https://api.test/api/agent/approvals/confirmation-1/checkout-custody')
    expect(init(fetchImpl)).toMatchObject({ method: 'POST', headers: { 'X-Checkout-Capability': token(), Authorization: 'Bearer synthetic' } })
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ session_id: 'assistant-1', input_version_id: V })
    expect(client.getSnapshot()).toBe(before)
    expect(JSON.stringify(client.getSnapshot())).not.toContain(token())
    expect(fetchImpl).toHaveBeenCalledTimes(2)
  })

  it('refuses missing checkout possession and wrong immutable versions before transport', async () => {
    const { client, fetchImpl } = setup()
    expect((await client.delegateApprovedRun(approveRequest)).reason).toBe('SIP_R7_CHECKOUT_REQUIRED')
    expect((await client.delegateApprovedRun({ ...approveRequest, inputVersionId: J })).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it.each(['scope', 'auth', 'release', 'fence', 'expiry', 'dispose'])('revokes exactly the issued grant on %s', async (change) => {
    vi.useFakeTimers()
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValueOnce(response(custody()))
    await client.delegateApprovedRun(approveRequest)
    fetchImpl.mockResolvedValue(response({ revoked: true }))
    if (change === 'scope') client.setScope({ ...binding, input_version_id: J }, 'session-1')
    if (change === 'auth') client.setScope(binding, 'session-2')
    if (change === 'release') {
      fetchImpl.mockImplementation(async (path, options) => response(options.body ? { revoked: true } : { ...identity, released: true, checkout: null }))
      await client.releaseCheckout()
    }
    if (change === 'fence') {
      fetchImpl.mockImplementation(async (path, options) => response(options.method === 'GET' ? { ...identity, checkout: { ...lease, fence: '2' } } : { revoked: true }))
      await client.readCheckout()
    }
    if (change === 'expiry') await vi.advanceTimersByTimeAsync(Date.parse(lease.expires) - Date.now())
    if (change === 'dispose') client.dispose()
    const cleanup = fetchImpl.mock.calls.filter(([path, options]) => path.endsWith('/checkout-custody') && options.method === 'DELETE')
    expect(cleanup).toHaveLength(1)
    expect(JSON.parse(cleanup[0][1].body)).toEqual({ session_id: 'assistant-1', delegation_id: J })
    expect(cleanup[0][1].headers).not.toHaveProperty('X-Checkout-Capability')
    expect(cleanup[0][1].headers.Authorization).toBe('Bearer synthetic')
  })

  it('cleans up late issuance with original subject headers after stale response discard', async () => {
    let subject = 'original'
    const { client, fetchImpl } = setup(acquired(), 200, { authHeaders: () => ({ Authorization: `Bearer ${subject}` }) })
    await client.acquireCheckout()
    const late = deferred()
    fetchImpl.mockReturnValueOnce(late.promise)
    const pending = client.delegateApprovedRun(approveRequest)
    subject = 'replacement'
    client.setScope(binding, 'session-2')
    expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
    fetchImpl.mockResolvedValue(response({ revoked: true }))
    late.resolve(response(custody()))
    await vi.waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(3))
    expect(init(fetchImpl).headers.Authorization).toBe('Bearer original')
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ session_id: 'assistant-1', delegation_id: J })
  })

  it('never cleans a foreign grant through the public cleanup method', async () => {
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValueOnce(response(custody()))
    await client.delegateApprovedRun(approveRequest)
    await client.revokeApprovedRun({ ...approveRequest, sessionId: 'foreign', delegationId: J })
    await client.revokeApprovedRun({ ...approveRequest, delegationId: V })
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    fetchImpl.mockResolvedValue(response({ revoked: true }))
    await client.revokeApprovedRun({ ...approveRequest, delegationId: J })
    expect(fetchImpl).toHaveBeenCalledTimes(3)
  })

  it('revokes custody at its own expiry even when the checkout remains owned', async () => {
    vi.useFakeTimers()
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValueOnce(response({ ...custody(), expires_at: new Date(Date.now() + 1000).toISOString() }))
    await client.delegateApprovedRun(approveRequest)
    fetchImpl.mockResolvedValue(response({ revoked: true }))
    await vi.advanceTimersByTimeAsync(1000)
    expect(init(fetchImpl).method).toBe('DELETE')
    expect(client.getSnapshot().ownsCheckout).toBe(true)
  })

  it('never returns usable custody after a release starts while issuance is pending', async () => {
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    const issue = deferred(), release = deferred()
    fetchImpl.mockReturnValueOnce(issue.promise).mockReturnValueOnce(release.promise)
    const pending = client.delegateApprovedRun(approveRequest)
    const releasing = client.releaseCheckout()
    fetchImpl.mockResolvedValue(response({ revoked: true }))
    issue.resolve(response(custody()))
    expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
    expect(JSON.parse(init(fetchImpl).body).delegation_id).toBe(J)
    release.resolve(response({ ...identity, released: true, checkout: null }))
    await releasing
  })
  it('uploads immutable PDF bytes to the captured canonical version without creating a run', async () => {
    const data = edgeData(), { client, fetchImpl } = setup(data)
    const file = new File(['%PDF-1.7'], 'layout.pdf', { type: 'application/pdf' })
    expect(await client.uploadSolarEdgePdf({ file })).toMatchObject({ ok: true, data })
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawings/${D}/versions/${V}/imports/solaredge-pdf`)
    expect(init(fetchImpl)).toMatchObject({ method: 'POST', body: file,
      headers: { Authorization: 'Bearer synthetic', 'Content-Type': 'application/pdf', 'X-Org-Id': O, 'X-Project-Id': P } })
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })

  it('reports on a canonical immutable artifact without legacy version coercion or catalog fields', async () => {
    const data = edgeData(true), { client, fetchImpl } = setup(data)
    expect((await client.reportSolarEdgePdf({ sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 0.5, selectionOrder: 'recorded' })).ok).toBe(true)
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawings/${D}/versions/${V}/imports/solaredge-pdf/report`)
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ source_artifact_id: 'a'.repeat(64), alignment_tolerance: 0.5, selection_order: 'recorded' })
  })

  it.each(['atomic-v1', 'whole-matrix-v1', 'ranked-review-v1'])('preserves SolarEdge matching policy %s in report transport', async (matchingPolicy) => {
    const { client, fetchImpl } = setup(edgeData(true))
    expect((await client.reportSolarEdgePdf({ sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 0.5,
      matchingPolicy, associations: { east: 0 } })).ok).toBe(true)
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ source_artifact_id: 'a'.repeat(64),
      alignment_tolerance: 0.5, selection_order: 'unknown', matching_policy: matchingPolicy,
      associations: { east: 0 } })
  })

  it('refuses malformed SolarEdge matching policies before transport', async () => {
    const { client, fetchImpl } = setup()
    for (const matchingPolicy of [null, false, 1, '', 'unsupported', [], {}]) {
      expect((await client.reportSolarEdgePdf({ sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 0.5,
        matchingPolicy })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it('binds explicit SolarEdge choices to the existing report request and permits reset', async () => {
    const data = edgeData(true), { client, fetchImpl } = setup(data)
    const options = { sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 0.5 }
    expect((await client.reportSolarEdgePdf({ ...options, associations: { 'roof-east': 2 } })).ok).toBe(true)
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ source_artifact_id: options.sourceArtifactId,
      alignment_tolerance: 0.5, selection_order: 'unknown', associations: { 'roof-east': 2 } })
    expect((await client.reportSolarEdgePdf({ ...options, associations: {} })).ok).toBe(true)
    expect(JSON.parse(init(fetchImpl).body).associations).toEqual({})
    expect(fetchImpl.mock.calls.every(([url]) => url.endsWith('/imports/solaredge-pdf/report'))).toBe(true)
  })

  it('refuses invalid or oversized explicit SolarEdge choices before transport', async () => {
    const { client, fetchImpl } = setup()
    const oversized = Object.fromEntries(Array.from({ length: 80 }, (_, n) => [`frame-${'x'.repeat(65)}-${n}`, n]))
    for (const associations of [null, [], { east: true }, { east: -1 }, { east: 0.5 },
      { east: 1000001 }, { east: 0, west: 0 }, { '': 0 }, { ['x'.repeat(101)]: 0 }, oversized]) {
      expect((await client.reportSolarEdgePdf({ sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 1,
        associations })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it('refuses malformed or foreign canonical SolarEdge producers', async () => {
    const { client, fetchImpl } = setup()
    for (const data of [edgeData(false, { schema: 'leaf.solar-import-source.v1', source_version: 3 }),
      edgeData(false, { input_version_id: J }), edgeData(false, { project_id: J }), edgeData(false, { page_count: 51 }),
      edgeData(false, { source: { ...edgeData().source, source_version_id: J } }),
      edgeData(false, { source: { ...edgeData().source, graph_sha256: 'a'.repeat(64) } })]) {
      fetchImpl.mockResolvedValueOnce(response(data))
      expect((await client.uploadSolarEdgePdf({ file: new File(['%PDF'], 'layout.pdf') })).reason).toBe('SIP_R7_RESPONSE_INVALID')
    }
    for (const data of [edgeData(true, { source_artifact_id: 'b'.repeat(64) }),
      edgeData(true, { counts: { ...edgeCounts, assigned_panels: 1.5 } }),
      edgeData(true, { report: { ...edgeData(true).report, filename: 'other.json' } })]) {
      fetchImpl.mockResolvedValueOnce(response(data))
      expect((await client.reportSolarEdgePdf({ sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 1 })).reason).toBe('SIP_R7_RESPONSE_INVALID')
    }
  })

  it('validates SolarEdge PDF and report limits before transport', async () => {
    const { client, fetchImpl } = setup()
    for (const file of [null, { size: 4 }, new File([], 'empty.pdf'), new Blob([new Uint8Array(16777217)])]) {
      expect((await client.uploadSolarEdgePdf({ file })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    for (const change of [{ sourceArtifactId: 'wrong' }, { alignmentTolerance: 0 }, { alignmentTolerance: Infinity }, { selectionOrder: 'other' }]) {
      expect((await client.reportSolarEdgePdf({ sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 1, ...change })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it('discards late PDF and report results when the selected version or authority changes', async () => {
    const { client, fetchImpl } = setup()
    const upload = deferred()
    fetchImpl.mockReturnValueOnce(upload.promise)
    const pending = client.uploadSolarEdgePdf({ file: new File(['%PDF'], 'layout.pdf') })
    client.setScope({ ...binding, input_version_id: J }, 'session-1')
    expect(init(fetchImpl).signal.aborted).toBe(true)
    upload.resolve(response(edgeData()))
    expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
    client.setScope(binding, 'session-1')
    fetchImpl.mockImplementationOnce(() => new Promise(() => {}))
    const report = client.reportSolarEdgePdf({ sourceArtifactId: 'a'.repeat(64), alignmentTolerance: 1 })
    client.setScope(binding, 'session-2')
    expect((await report).reason).toBe('SIP_R7_SCOPE_STALE')
  })
  it('S1-121 clears a release error after a successful checkout reread', async () => {
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValueOnce(response(refusal('CHECKOUT_STALE'), 409))
    expect((await client.releaseCheckout()).ok).toBe(false)
    expect(client.getSnapshot().error).toBe('CHECKOUT_STALE')
    fetchImpl.mockResolvedValueOnce(response({ ...identity, checkout: null }))
    expect((await client.readCheckout()).ok).toBe(true)
    expect(client.getSnapshot()).toMatchObject({ error: null, checkout: null, ownsCheckout: false })
  })

  const sizingModules = () => ({ schema_version: 1,
    catalog: { source: 'pvlib.CeCMod', pvlib_version: '0.13', count: 1, sha256: 'a'.repeat(64) },
    modules: [{ key: 'Canadian_Solar_CS6U', stc_w: 330, n_s: 72, v_oc_ref: null, length_m: 1.9, width_m: null }],
    truncated: false })

  it('searches the sizing catalog with trimmed query, default limit and guarded auth', async () => {
    const data = sizingModules(), { client, fetchImpl } = setup(data)
    expect(await client.searchSizingModules({ q: ' cs6u ', grantRef: 'grant_1' })).toMatchObject({ ok: true, data })
    expect(url(fetchImpl)).toBe('https://api.test/api/solar/sizing-modules?q=cs6u&limit=20&grant_ref=grant_1')
    expect(init(fetchImpl)).toMatchObject({ method: 'GET', cache: 'no-store',
      headers: { Authorization: 'Bearer synthetic', 'X-Org-Id': O, 'X-Project-Id': P } })
    await client.searchSizingModules({ q: 'CS6U 330+', limit: 50, grantRef: 'grant-2' })
    expect(new URL(url(fetchImpl)).searchParams.get('q')).toBe('CS6U 330+')
    expect(new URL(url(fetchImpl)).searchParams.get('limit')).toBe('50')
  })

  it('aborts a sizing search through the caller signal and refuses stale scopes', async () => {
    const { client, fetchImpl } = setup()
    fetchImpl.mockImplementation(() => new Promise(() => {}))
    const controller = new AbortController()
    const pending = client.searchSizingModules({ q: 'cs6u', grantRef: 'grant_1', signal: controller.signal })
    expect(init(fetchImpl).signal.aborted).toBe(false)
    controller.abort()
    expect(init(fetchImpl).signal.aborted).toBe(true)
    expect((await pending).reason).toBe('SIP_R7_ABORTED')
    const stale = client.searchSizingModules({ q: 'cs6u', grantRef: 'grant_1' })
    client.setScope(binding, 'session-2')
    expect((await stale).reason).toBe('SIP_R7_SCOPE_STALE')
  })

  it('refuses invalid sizing search arguments before fetching', async () => {
    const { client, fetchImpl } = setup(sizingModules())
    const good = { q: 'cs6u', grantRef: 'grant_1' }
    for (const changes of [{ q: '' }, { q: ' a ' }, { q: 'x'.repeat(65) }, { q: 12 },
      { limit: 0 }, { limit: 51 }, { limit: 1.5 }, { limit: '20' }, { limit: null },
      { grantRef: '' }, { grantRef: 'g'.repeat(65) }, { grantRef: 'grant\n' }, { grantRef: 'bad ref' }, { grantRef: null }]) {
      expect((await client.searchSizingModules({ ...good, ...changes })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect((await client.searchSizingModules(null)).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect(fetchImpl).not.toHaveBeenCalled()
    expect((await client.searchSizingModules({ q: 'ab', limit: 1, grantRef: 'g'.repeat(64) })).ok).toBe(true)
    expect((await client.searchSizingModules({ q: 'x'.repeat(64), grantRef: 'g' })).ok).toBe(true)
  })

  it('refuses malformed sizing module bodies and preserves HTTP refusals', async () => {
    const { client, fetchImpl } = setup()
    const base = sizingModules()
    for (const data of [{ ...base, schema_version: 2 }, { ...base, catalog: { ...base.catalog, source: 'other' } },
      { ...base, modules: [{ ...base.modules[0], stc_w: '330' }] },
      { ...base, modules: [{ ...base.modules[0], width_m: '1' }] },
      { ...base, modules: [{ ...base.modules[0], extra: 'unexpected' }] },
      { ...base, modules: Array(51).fill(base.modules[0]) },
      { schema_version: 1, catalog: base.catalog, modules: base.modules }]) {
      fetchImpl.mockResolvedValueOnce(response(data))
      expect((await client.searchSizingModules({ q: 'cs6u', grantRef: 'grant_1' })).reason).toBe('SIP_R7_RESPONSE_INVALID')
    }
    fetchImpl.mockResolvedValueOnce(response(refusal('cloud_upstream_failure'), 502))
    expect(await client.searchSizingModules({ q: 'cs6u', grantRef: 'grant_1' })).toMatchObject({ ok: false,
      status: 502, reason: 'cloud_upstream_failure' })
  })

  it('W1C6 previews carry the same optional solve and commit fields as run bodies', async () => {
    const { client, fetchImpl, intent } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValue(response({ families: [] }))
    for (const [tool, extra, wire] of [
      ['solar-settings', {}, {}],
      ['solar-solve-proposal', {}, {}],
      ['solar-commit-solve', {}, {}],
      ['solar-solve-proposal', { solveContext: { frame_ref: 'frame-1', expected_rev: 6 } },
        { solve_context: { frame_ref: 'frame-1', expected_rev: 6 } }],
      ['solar-solve-proposal', { solveContext: { frame_ref: 'frame-1', expected_rev: 6, phase: 'background' } },
        { solve_context: { frame_ref: 'frame-1', expected_rev: 6, phase: 'background' } }],
      ['solar-commit-solve', { proposalJobId: J }, { proposal_job_id: J }],
    ]) {
      const prepared = intent({ tool, ...extra })
      expect((await client.catalog({ intents: [prepared] })).ok).toBe(true)
      const entry = JSON.parse(init(fetchImpl).body).project_runs
      expect(entry).toEqual({ [tool]: { params: prepared.params, catalog_digest: digest,
        idempotency_key: 'request-1', ...wire } })
      expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(token())
      expect(url(fetchImpl)).not.toContain(token())
      expect(init(fetchImpl).method).toBe('POST')
      expect(new URL(url(fetchImpl)).searchParams.has('project_runs')).toBe(false)
    }
  })
  it('W1C5 carries only tool-matched proposal transport fields and keeps checkout proof private', async () => {
    const { client, fetchImpl, intent } = setup(acquired())
    await client.acquireCheckout()
    const solveContext = { frame_ref: 'frame-1', expected_rev: 6, phase: 'initial' }
    for (const [tool, extra, wire] of [
      ['solar-solve-proposal', { solveContext }, { solve_context: solveContext }],
      ['solar-commit-solve', { proposalJobId: J }, { proposal_job_id: J }],
    ]) {
      const prepared = intent({ tool, ...extra })
      expect(Object.keys(prepared).sort()).toEqual(['binding', 'authorityKey', 'tool', 'params',
        'catalogDigest', 'idempotencyKey', ...Object.keys(extra)].sort())
      fetchImpl.mockResolvedValueOnce(response({ job_id: J, status: 'submitted' }, 202))
      expect((await client.submitRun(prepared)).ok).toBe(true)
      expect(JSON.parse(init(fetchImpl).body)).toEqual({ tool, params: prepared.params, dwg: V, catalog_digest: digest, ...wire })
      expect(init(fetchImpl).headers['Idempotency-Key']).toBe('request-1')
      expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(token())
      expect(init(fetchImpl).body).not.toContain(token())
    }
    const prepared = intent({ tool: 'solar-solve-proposal', solveContext })
    solveContext.frame_ref = 'changed'
    expect(prepared.solveContext.frame_ref).toBe('frame-1')
    expect(Object.isFrozen(prepared.solveContext)).toBe(true)
  })
  it('W1C5 refuses extra fields on other tools, malformed values, accessors and open intents', async () => {
    const { client, fetchImpl, intent } = setup()
    const solveContext = { frame_ref: 'frame-1', expected_rev: 0 }
    for (const changes of [
      { solveContext }, { proposalJobId: J },
      { tool: 'solar-solve-proposal', proposalJobId: J },
      { tool: 'solar-commit-solve', solveContext },
      ...[null, {}, { ...solveContext, extra: 1 }, { ...solveContext, expected_rev: true },
        { ...solveContext, expected_rev: -1 }, { ...solveContext, phase: 'other' }]
        .map((value) => ({ tool: 'solar-solve-proposal', solveContext: value })),
      ...[null, 5, '', 'not-a-uuid'].map((proposalJobId) => ({ tool: 'solar-commit-solve', proposalJobId })),
    ]) expect(() => intent(changes)).toThrow(TypeError)
    let getters = 0
    const forged = { ...intent(), tool: 'solar-solve-proposal' }
    Object.defineProperty(forged, 'solveContext', { enumerable: true, get() { getters += 1; return solveContext } })
    for (const supplied of [forged, { ...intent(), solveContext }, { ...intent(), surprise: true },
      { ...intent(), tool: 'solar-commit-solve', proposalJobId: 'bad' }]) {
      expect((await client.submitRun(supplied)).reason).toBe('SIP_R7_REQUEST_INVALID')
      expect((await client.catalog({ intents: [supplied] })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(getters).toBe(0)
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('R7-37 successes settling after sign-out are refused for every project read and write', async () => {
    for (const [data, invoke] of [
      [contextData, ({ client }) => client.readContext()],
      [{ families: [] }, ({ client, intent }) => client.catalog({ intents: [intent()] })],
      [{ job_id: J, status: 'submitted' }, ({ client, intent }) => client.submitRun(intent())],
      [job(), ({ client }) => client.readJob(J, { tool: 'solar-settings' })],
      [readData, ({ client }) => client.readSolar({ tool: 'solar-string-data', catalogDigest: digest })],
    ]) {
      const run = setup()
      const late = { ...data }
      Object.defineProperty(late, 'settlement', { enumerable: true, get() {
        run.client.setScope(null, null)
        return 'signed out'
      } })
      run.fetchImpl.mockResolvedValueOnce(response(late))
      expect(await invoke(run)).toEqual({ ok: false, status: null, reason: 'SIP_R7_SCOPE_STALE', envelope: null })
      expect(run.fetchImpl).toHaveBeenCalledOnce()
    }
  })
  it('R7-40 catalog carries checkout proof only with an exact preview', async () => {
    const { client, fetchImpl, intent } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValue(response({ families: [] }))
    expect((await client.catalog()).ok).toBe(true)
    expect(url(fetchImpl)).toBe(`https://api.test/api/capabilities?drawing_id=${D}&project_id=${P}&input_version_id=${V}`)
    expect(init(fetchImpl).method).toBe('GET')
    expect(init(fetchImpl)).not.toHaveProperty('body')
    expect(init(fetchImpl).headers).not.toHaveProperty('Content-Type')
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
    expect((await client.catalog({ intents: [intent()] })).ok).toBe(true)
    expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(token())
  })
  it('R7-41 prepare refuses embedded capability in a param value without fetch', () => {
    const { intent, fetchImpl } = setup()
    expect(() => intent({ params: { note: 'prefix ' + token() } })).toThrow(TypeError)
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('R7-42 prepare refuses capability in a param key without fetch', () => {
    const { intent, fetchImpl } = setup()
    for (const key of [token(), 'prefix ' + token()]) {
      expect(() => intent({ params: { [key]: 'value' } })).toThrow(TypeError)
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('R7-43 prepare refuses embedded capability in an idempotency key without fetch', () => {
    const { intent, fetchImpl } = setup()
    expect(() => intent({ idempotencyKey: 'prefix ' + token() })).toThrow(TypeError)
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('R7-44 take refuses embedded capability in holder without fetch', async () => {
    const { client, fetchImpl } = setup()
    expect((await client.acquireCheckout({ holder: 'holder ' + token() })).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('R7-45 refusal envelopes remove embedded capability values and keys', async () => {
    const envelope = refusal('SIP_R1_CHECKOUT_DENIED')
    envelope.error.message = 'rejected ' + token()
    envelope.detail['prefix ' + token()] = 'hidden key'
    envelope.detail.items = ['prefix ' + token(), { nested: 'prefix ' + token() }]
    envelope.detail.leak = 'prefix ' + token()
    const { client } = setup(envelope, 403)
    const outcome = await client.readContext()
    expect(outcome).toMatchObject({ ok: false, status: 403, reason: 'SIP_R1_CHECKOUT_DENIED' })
    expect(JSON.stringify(outcome.envelope)).not.toContain(token())
    expect(outcome.envelope.detail.preserved).toBe(true)
    // A key whose string value carries a capability is dropped, never kept with a null value.
    expect(Object.hasOwn(outcome.envelope.detail, 'leak')).toBe(false)
    expect(Object.hasOwn(outcome.envelope.error, 'message')).toBe(false)
    expect(outcome.envelope.detail.items).toEqual([null, {}])
    expect(Object.keys(outcome.envelope.detail).some((key) => key.includes('lco1.'))).toBe(false)
  })
  it('R7-46 acquisition hides embedded capability in holder from outcome and snapshot', async () => {
    const { client } = setup({ ...acquired(), checkout: { ...lease, holder: 'holder ' + token() } })
    const outcome = await client.acquireCheckout()
    expect(outcome.ok).toBe(true)
    expect(client.getSnapshot().ownsCheckout).toBe(true)
    expect(JSON.stringify(outcome)).not.toContain(token())
    expect(JSON.stringify(client.getSnapshot())).not.toContain(token())
  })
  it('R7-47 exactly 262144 UTF-8 bytes are accepted for read and project preview', async () => {
    const { client, fetchImpl, intent } = setup(readData)
    const bytes = (value) => new TextEncoder().encode(JSON.stringify(value)).byteLength
    const readBase = { tool: 'solar-string-data', params: { drawing_id: D, padding: '' }, catalog_digest: digest, current: false }
    const padding = 'x'.repeat(262144 - bytes(readBase))
    expect(bytes({ ...readBase, params: { drawing_id: D, padding } })).toBe(262144)
    expect((await client.readSolar({ tool: 'solar-string-data', params: { padding }, catalogDigest: digest })).ok).toBe(true)
    expect(new TextEncoder().encode(init(fetchImpl).body).byteLength).toBe(262144)
    expect(fetchImpl).toHaveBeenCalledOnce()
    fetchImpl.mockClear()
    fetchImpl.mockResolvedValueOnce(response({ families: [] }))
    const baseIntent = intent({ params: { padding: '' } })
    const entries = (prepared) => ({ [prepared.tool]: { params: prepared.params, catalog_digest: prepared.catalogDigest, idempotency_key: prepared.idempotencyKey } })
    const prepared = intent({ params: { padding: 'x'.repeat(262144 - bytes({ project_runs: entries(baseIntent) })) } })
    expect(bytes({ project_runs: entries(prepared) })).toBe(262144)
    expect((await client.catalog({ intents: [prepared] })).ok).toBe(true)
    expect(new TextEncoder().encode(init(fetchImpl).body).byteLength).toBe(262144)
    expect(fetchImpl).toHaveBeenCalledOnce()
  })
  it('R7-48 project preview of 262145 UTF-8 bytes refuses before fetch', async () => {
    const { client, fetchImpl, intent } = setup({ families: [] })
    const entries = (prepared) => ({ [prepared.tool]: { params: prepared.params, catalog_digest: prepared.catalogDigest, idempotency_key: prepared.idempotencyKey } })
    const bytes = (value) => new TextEncoder().encode(JSON.stringify(value)).byteLength
    const prepared = intent({ params: { padding: 'x'.repeat(262145 - bytes({ project_runs: entries(intent({ params: { padding: '' } })) })) } })
    expect(bytes({ project_runs: entries(prepared) })).toBe(262145)
    expect((await client.catalog({ intents: [prepared] })).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('R7-49 a server reason outside the code grammar reads HTTP_ERROR in outcomes and the snapshot', async () => {
    for (const reason of ['failure ' + token(), token(), 'a.b', 'not a code', 'X'.repeat(129), '9LEADING', 'trailing\n']) {
      const envelope = refusal(reason)
      const { client, fetchImpl } = setup(envelope, 403)
      const read = await client.readContext()
      expect(read).toMatchObject({ ok: false, status: 403, reason: 'HTTP_ERROR' })
      fetchImpl.mockResolvedValueOnce(response(envelope, 403))
      const take = await client.acquireCheckout()
      expect(take).toMatchObject({ ok: false, status: 403, reason: 'HTTP_ERROR' })
      expect(client.getSnapshot().error).toBe('HTTP_ERROR')
      for (const value of [read, take, client.getSnapshot()]) expect(JSON.stringify(value)).not.toContain(token())
    }
    const longest = 'A' + '_'.repeat(127)
    expect((await setup(refusal(longest), 403).client.readContext()).reason).toBe(longest)
    expect((await setup({ reason_code: 'outer ' + token() }, 409).client.readContext()).reason).toBe('HTTP_ERROR')
    const { client, fetchImpl } = setup()
    fetchImpl.mockResolvedValueOnce({ ok: false, status: 500, json: async () => { throw new SyntaxError('not json') } })
    expect(await client.readContext()).toEqual({ ok: false, status: 500, reason: 'HTTP_ERROR', envelope: null })
  })
  it('R7-50 an artifact header carrying a capability is dropped and the other headers are kept', async () => {
    const { client, fetchImpl } = setup()
    fetchImpl.mockResolvedValueOnce(new Response(new Uint8Array([1, 2, 3]), { headers: {
      'Content-Type': 'text/csv', 'Content-Disposition': `attachment; filename="${token()}.csv"`,
      'X-Leaf-Artifact-Id': 'c'.repeat(64), 'X-Content-Type-Options': 'nosniff' } }))
    const outcome = await client.downloadArtifact(artifact())
    expect(outcome.ok).toBe(true)
    expect(outcome.data.headers).toEqual({ 'Content-Type': 'text/csv', 'X-Leaf-Artifact-Id': 'c'.repeat(64), 'X-Content-Type-Options': 'nosniff' })
    expect(JSON.stringify(outcome.data.headers)).not.toContain(token())
    fetchImpl.mockResolvedValueOnce(new Response(new Uint8Array([1, 2, 3]), { headers: {
      'Content-Disposition': 'attachment; filename="strings.csv"' } }))
    expect((await client.downloadArtifact(artifact())).data.headers).toEqual({ 'Content-Disposition': 'attachment; filename="strings.csv"' })
  })
  it('R7-51 the acquisition body is read once and the capability comes from that one read', async () => {
    let reads = 0
    let run
    const body = acquired()
    delete body.checkout_capability
    Object.defineProperty(body, 'checkout_capability', { enumerable: true, get() {
      reads += 1
      if (reads === 2) run.client.setScope({ ...binding, project_id: J }, 'session-2')
      return token()
    } })
    run = setup(body)
    expect((await run.client.acquireCheckout()).ok).toBe(true)
    expect(reads).toBe(1)
    expect(run.client.getSnapshot().binding.project_id).toBe(P)
    expect(run.client.getSnapshot().ownsCheckout).toBe(true)
    run.fetchImpl.mockResolvedValueOnce(response({ families: [] }))
    expect((await run.client.catalog({ intents: [run.intent()] })).ok).toBe(true)
    expect(init(run.fetchImpl).headers['X-Checkout-Capability']).toBe(token())
    expect(reads).toBe(1)
  })
  it('R7-52 a scope change while the acquisition body is read installs no capability in either scope', async () => {
    let run
    const body = acquired()
    delete body.checkout_capability
    Object.defineProperty(body, 'checkout_capability', { enumerable: true, get() {
      run.client.setScope({ ...binding, project_id: J }, 'session-2')
      return token()
    } })
    run = setup(body)
    expect(await run.client.acquireCheckout()).toEqual({ ok: false, status: null, reason: 'SIP_R7_SCOPE_STALE', envelope: null })
    expect(run.client.getSnapshot()).toMatchObject({ ownsCheckout: false, pending: false, checkout: null })
    expect(run.client.getSnapshot().binding.project_id).toBe(J)
    run.fetchImpl.mockResolvedValueOnce(response({ families: [] }))
    expect((await run.client.catalog({ intents: [run.intent()] })).ok).toBe(true)
    expect(init(run.fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
    expect(JSON.stringify(run.client.getSnapshot())).not.toContain(token())
  })
  it('R7-53 a response object with a custom prototype is refused before any of its getters run', async () => {
    let reads = 0
    const shaped = (run, fields, key) => {
      const value = Object.assign(Object.create({}), fields)
      Object.defineProperty(value, key, { enumerable: true, get() {
        reads += 1
        run.client.setScope(null, null)
        return 'complete'
      } })
      return value
    }
    const cases = [
      [(run) => shaped(run, job(), 'status'), (run) => run.client.readJob(J, { tool: 'solar-settings' })],
      [(run) => shaped(run, job(), 'status'), (run) => run.client.observeJob(J, { tool: 'solar-settings', onStatus: run.onStatus })],
      [(run) => ({ families: [shaped(run, { capabilities: [] }, 'family_id')] }), (run) => run.client.catalog()],
      [(run) => shaped(run, contextData, 'intake'), (run) => run.client.readContext()],
    ]
    for (const [data, invoke] of cases) {
      const run = setup()
      run.onStatus = vi.fn()
      run.fetchImpl.mockResolvedValueOnce(response(data(run)))
      expect(await invoke(run)).toEqual({ ok: false, status: null, reason: 'SIP_R7_RESPONSE_INVALID', envelope: null })
      expect(reads).toBe(0)
      expect(run.onStatus).not.toHaveBeenCalled()
      expect(run.client.getSnapshot().binding).toMatchObject(binding)
    }
  })
  it('reads fresh authentication and reports only a current unauthorized response', async () => {
    let auth = 'Bearer first'
    const { client, fetchImpl, onUnauthorized } = setup(contextData, 200, { authHeaders: () => ({ Authorization: auth }) })
    await client.readContext()
    expect(init(fetchImpl).headers.Authorization).toBe('Bearer first')
    auth = 'Bearer second'
    fetchImpl.mockResolvedValueOnce(response(refusal('UNAUTHENTICATED'), 401))
    const outcome = await client.readContext()
    expect(outcome.status).toBe(401)
    expect(init(fetchImpl).headers.Authorization).toBe('Bearer second')
    expect(onUnauthorized).toHaveBeenCalledWith(expect.objectContaining({ status: 401 }), 'Bearer second')
  })
  it('timeout settles a mutation without retrying a fetch that ignores abort', async () => {
    vi.useFakeTimers()
    const { client, fetchImpl } = setup(acquired(), 200, { timeoutMs: 100 })
    fetchImpl.mockReturnValueOnce(new Promise(() => {}))
    const pending = client.acquireCheckout()
    await vi.advanceTimersByTimeAsync(100)
    expect((await pending).reason).toBe('SIP_R7_TIMEOUT')
    expect(fetchImpl).toHaveBeenCalledOnce()
    expect(client.getSnapshot().pending).toBe(false)
    expect(client.getSnapshot().ownsCheckout).toBe(false)
  })
  it('caller abort is contained and a subsequent context read remains usable', async () => {
    const { client, fetchImpl } = setup()
    const controller = new AbortController()
    fetchImpl.mockReturnValueOnce(new Promise(() => {}))
    const pending = client.readContext({ signal: controller.signal })
    controller.abort()
    expect((await pending).reason).toBe('SIP_R7_ABORTED')
    expect((await client.readContext()).ok).toBe(true)
    expect(fetchImpl).toHaveBeenCalledTimes(2)
  })
  it('invalid JSON parameters and malformed options refuse without dispatch', async () => {
    const { client, fetchImpl } = setup()
    const accessor = {}; Object.defineProperty(accessor, 'value', { enumerable: true, get: () => 1 })
    const cycle = {}; cycle.child = cycle
    for (const params of [accessor, cycle, { value: undefined }, { value: Infinity }, { authorization: 'x' }, { drawing_id: J }]) {
      expect(() => client.prepareRun({ tool: 'solar-settings', params, catalogDigest: digest, idempotencyKey: 'one' })).toThrow(TypeError)
    }
    for (const promise of [client.readContext(null), client.catalog(null), client.acquireCheckout({ ttlS: true }),
      client.releaseCheckout(null), client.readSolar(null), client.downloadArtifact(artifact(), null),
      client.readJob(J, null), client.observeJob(J, null)]) {
      expect((await promise).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('acquire can complete across a version-only switch but does not accept integer fences', async () => {
    const { client, fetchImpl } = setup()
    const waiting = deferred()
    fetchImpl.mockReturnValueOnce(waiting.promise)
    const pending = client.acquireCheckout()
    const signal = init(fetchImpl).signal
    client.setScope({ ...binding, input_version_id: J }, 'session-1')
    expect(signal.aborted).toBe(false)
    waiting.resolve(response(acquired()))
    expect((await pending).ok).toBe(true)
    expect(client.getSnapshot().ownsCheckout).toBe(true)
    fetchImpl.mockResolvedValueOnce(response({ ...acquired(), checkout: { ...lease, fence: 1 } }))
    expect((await client.acquireCheckout()).reason).toBe('SIP_R7_RESPONSE_INVALID')
  })
  it('lease expiry clears proof and invalidates pending previews synchronously', async () => {
    vi.useFakeTimers()
    const { client, fetchImpl, intent } = setup({ ...acquired(), checkout: { ...lease, expires: new Date(Date.now() + 500).toISOString() } })
    await client.acquireCheckout()
    const before = client.getSnapshot().leaseRevision
    fetchImpl.mockReturnValueOnce(new Promise(() => {}))
    const pending = client.catalog({ intents: [intent()] })
    const signal = init(fetchImpl).signal
    await vi.advanceTimersByTimeAsync(500)
    expect(client.getSnapshot().ownsCheckout).toBe(false)
    expect(client.getSnapshot().leaseRevision).toBeGreaterThan(before)
    expect(signal.aborted).toBe(true)
    expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
  })
  it('R7-03 unchanged run builder retains O P K C and distinct drawing identities', () => {
    const built = createRunSubmissionRequest('solar-settings', { drawing_id: D }, V, {
      orgId: O, projectId: P, idempotencyKey: 'request-1', catalogDigest: digest, checkoutCapability: token() })
    expect(built.headers).toEqual({ 'X-Org-Id': O, 'X-Project-Id': P, 'Idempotency-Key': 'request-1', 'X-Checkout-Capability': token() })
    expect(built.body).toEqual({ tool: 'solar-settings', params: { drawing_id: D }, dwg: V, catalog_digest: digest })
  })
  it('R7-07 context uses the exact R1 route query and authenticated scope headers', async () => {
    const { client, fetchImpl } = setup()
    expect(await client.readContext()).toEqual({ ok: true, status: 200, data: contextData })
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawing-versions/${V}/context?drawing_id=${D}`)
    expect(init(fetchImpl)).toMatchObject({ method: 'GET', cache: 'no-store', headers: {
      Authorization: 'Bearer synthetic', 'X-Org-Id': O, 'X-Project-Id': P, 'X-Tenant-Id': O } })
    expect(init(fetchImpl)).not.toHaveProperty('body')
  })
  it('R7-08 catalog sends full binding and only the three exact preview fields', async () => {
    const { client, fetchImpl, intent } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValue(response({ families: [] }))
    const prepared = intent()
    const result = await client.catalog({ intents: [prepared] })
    expect(result.ok).toBe(true)
    const entry = { 'solar-settings': { params: prepared.params, catalog_digest: digest, idempotency_key: 'request-1' } }
    expect(url(fetchImpl)).toBe(`https://api.test/api/capabilities?drawing_id=${D}&project_id=${P}&input_version_id=${V}`)
    expect(init(fetchImpl).method).toBe('POST')
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ project_runs: entry })
    expect(init(fetchImpl).headers['Content-Type']).toBe('application/json')
    expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(token())
    expect(init(fetchImpl).headers).not.toHaveProperty('Idempotency-Key')
    expect(url(fetchImpl)).not.toContain(token())
  })
  it('R7-12 an old scope 401 is stale and cannot invoke the unauthorized callback', async () => {
    const { client, fetchImpl, onUnauthorized } = setup()
    const old = deferred()
    fetchImpl.mockReturnValueOnce(old.promise)
    const pending = client.readContext()
    client.setScope({ ...binding, organization_id: J }, 'session-2')
    old.resolve(response(refusal('UNAUTHENTICATED'), 401))
    expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
    expect(onUnauthorized).not.toHaveBeenCalled()
  })
  it('R7-13 take defaults privately installs capability and omits it from public data', async () => {
    const { client, fetchImpl } = setup(acquired())
    const result = await client.acquireCheckout()
    expect(result.ok).toBe(true)
    expect(result.data).not.toHaveProperty('checkout_capability')
    expect(JSON.stringify(client.getSnapshot())).not.toContain(token())
    expect(client.getSnapshot().ownsCheckout).toBe(true)
    expect(client.getSnapshot().checkout.fence).toBe(lease.fence)
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawings/${D}/checkout`)
    expect(init(fetchImpl).body).toBe('{"ttl_s":3600}')
    expect(init(fetchImpl).method).toBe('POST')
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
  })
  it('R7-13b an explicit takeover posts takeover true and refuses any other value locally', async () => {
    const { client, fetchImpl } = setup(acquired())
    const before = fetchImpl.mock.calls.length
    for (const takeover of ['x', false, 1, null]) {
      expect((await client.acquireCheckout({ takeover })).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(fetchImpl.mock.calls.length).toBe(before)
    const result = await client.acquireCheckout({ takeover: true })
    expect(result.ok).toBe(true)
    expect(fetchImpl.mock.calls.length).toBe(before + 1)
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawings/${D}/checkout`)
    expect(init(fetchImpl).method).toBe('POST')
    expect(init(fetchImpl).body).toBe('{"ttl_s":3600,"takeover":true}')
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
    expect(client.getSnapshot().ownsCheckout).toBe(true)
  })
  it('R7-14 renewal sends current proof replaces it and invalidates pending preview', async () => {
    const { client, fetchImpl, intent } = setup(acquired())
    await client.acquireCheckout()
    const before = client.getSnapshot().leaseRevision
    const old = deferred()
    fetchImpl.mockReturnValueOnce(old.promise)
    const pending = client.catalog({ intents: [intent()] })
    const previewSignal = init(fetchImpl).signal
    const nextToken = 'lco1.' + 'c'.repeat(64)
    fetchImpl.mockResolvedValueOnce(response({ ...acquired(), checkout_capability: nextToken }))
    expect((await client.acquireCheckout({ holder: 'editor', ttlS: 100 })).ok).toBe(true)
    expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(token())
    expect(client.getSnapshot().leaseRevision).toBeGreaterThan(before)
    expect(previewSignal.aborted).toBe(true)
    old.resolve(response({ families: [] }))
    expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
    fetchImpl.mockResolvedValueOnce(response({ families: [] }))
    await client.catalog()
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
    fetchImpl.mockResolvedValueOnce(response({ families: [] }))
    await client.catalog({ intents: [intent()] })
    expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(nextToken)
  })
  it('R7-15 acquire and release overlap returns busy with only one mutation dispatched', async () => {
    const { client, fetchImpl } = setup(acquired())
    const waiting = deferred()
    fetchImpl.mockReturnValueOnce(waiting.promise)
    const taking = client.acquireCheckout()
    expect((await client.releaseCheckout()).reason).toBe('SIP_R7_CHECKOUT_BUSY')
    expect(fetchImpl).toHaveBeenCalledOnce()
    waiting.resolve(response(acquired()))
    expect((await taking).ok).toBe(true)
  })
  it('R7-16 version switch discards reads and readiness while preserving checkout', async () => {
    const { client, fetchImpl, intent } = setup(acquired())
    await client.acquireCheckout()
    const prepared = intent()
    const old = deferred()
    fetchImpl.mockReturnValueOnce(old.promise)
    const read = client.readContext()
    const readSignal = init(fetchImpl).signal
    client.setScope({ ...binding, input_version_id: J }, 'session-1')
    expect(readSignal.aborted).toBe(true)
    expect(client.getSnapshot().ownsCheckout).toBe(true)
    old.resolve(response(contextData))
    expect((await read).reason).toBe('SIP_R7_SCOPE_STALE')
    expect((await client.catalog({ intents: [prepared] })).reason).toBe('SIP_R7_REQUEST_INVALID')
    fetchImpl.mockResolvedValueOnce(response({ ...identity, released: true, checkout: null }))
    await client.releaseCheckout()
    expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(token())
  })
  it('R7-17 project artifact or principal switch discards a late take without automatic release', async () => {
    for (const [next, authority] of [[{ ...binding, project_id: J }, 'session-1'],
      [{ ...binding, drawing_id: J }, 'session-1'], [binding, 'session-2']]) {
      const { client, fetchImpl } = setup()
      const old = deferred()
      fetchImpl.mockReturnValueOnce(old.promise)
      const pending = client.acquireCheckout()
      client.setScope(next, authority)
      expect(client.getSnapshot().ownsCheckout).toBe(false)
      old.resolve(response(acquired()))
      expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
      expect(client.getSnapshot().ownsCheckout).toBe(false)
      expect(fetchImpl).toHaveBeenCalledOnce()
      expect(client.getSnapshot().pending).toBe(false)
    }
  })
  it('R7-18 explicit release sends C with no body key and clears valid ownership', async () => {
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValueOnce(response({ ...identity, released: true, checkout: null }))
    expect((await client.releaseCheckout()).ok).toBe(true)
    expect(init(fetchImpl).method).toBe('DELETE')
    expect(init(fetchImpl).headers['X-Checkout-Capability']).toBe(token())
    expect(Object.hasOwn(init(fetchImpl), 'body')).toBe(false)
    expect(client.getSnapshot().ownsCheckout).toBe(false)
  })
  it('R7-19 a new write without a lease retains the server checkout-required refusal', async () => {
    const envelope = refusal('SIP_R1_CHECKOUT_REQUIRED')
    const { client, fetchImpl, intent } = setup(envelope, 409)
    expect(await client.submitRun(intent())).toEqual({ ok: false, status: 409, reason: 'SIP_R1_CHECKOUT_REQUIRED', envelope })
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
  })
  it('R7-20 a live server lease without proof retains checkout-denied rather than inventing ownership', async () => {
    const { client, fetchImpl, intent } = setup({ ...identity, checkout: lease })
    await client.readCheckout()
    expect(client.getSnapshot().ownsCheckout).toBe(false)
    const envelope = refusal('SIP_R1_CHECKOUT_DENIED')
    fetchImpl.mockResolvedValueOnce(response(envelope, 403))
    expect(await client.submitRun(intent())).toEqual({ ok: false, status: 403, reason: 'SIP_R1_CHECKOUT_DENIED', envelope })
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
  })
  it('R7-21 exact idempotent replay after lease loss retains K and request without invented C', async () => {
    const { client, fetchImpl, intent } = setup(acquired())
    await client.acquireCheckout()
    const prepared = intent()
    fetchImpl.mockResolvedValueOnce(response({ job_id: J, status: 'submitted' }, 202))
    expect((await client.submitRun(prepared)).ok).toBe(true)
    const first = init(fetchImpl)
    fetchImpl.mockResolvedValueOnce(response({ ...identity, checkout: null }))
    await client.readCheckout()
    fetchImpl.mockResolvedValueOnce(response({ job_id: J, status: 'submitted' }, 202))
    expect((await client.submitRun(prepared)).ok).toBe(true)
    expect(init(fetchImpl).body).toBe(first.body)
    expect(init(fetchImpl).headers['Idempotency-Key']).toBe(first.headers['Idempotency-Key'])
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
  })
  it('R7-22 same key changed intent preserves the server idempotency conflict', async () => {
    const envelope = refusal('SIP_R4_IDEMPOTENCY_CONFLICT')
    const { client, intent, fetchImpl } = setup(envelope, 409)
    expect(await client.submitRun(intent({ params: { expected_rev: 1 } }))).toEqual({ ok: false, status: 409, reason: 'SIP_R4_IDEMPOTENCY_CONFLICT', envelope })
    expect(init(fetchImpl).headers['Idempotency-Key']).toBe('request-1')
  })
  it('R7-23 valid project write pins V in dwg D in params and never dwg_version', async () => {
    const { client, fetchImpl, intent } = setup({ job_id: J, status: 'submitted' }, 202)
    expect((await client.submitRun(intent())).ok).toBe(true)
    expect(url(fetchImpl)).toBe('https://api.test/api/run')
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ tool: 'solar-settings', params: { drawing_id: D, expected_rev: 0 }, dwg: V, catalog_digest: digest })
    expect(init(fetchImpl).headers).toMatchObject({ 'X-Org-Id': O, 'X-Project-Id': P, 'Idempotency-Key': 'request-1' })
  })
  it('R7-24 serial authenticated observation stops at a scope switch without stale callbacks', async () => {
    vi.useFakeTimers()
    const { client, fetchImpl } = setup(job({ status: 'running' }))
    const old = deferred()
    fetchImpl.mockResolvedValueOnce(response(job({ status: 'running' }))).mockReturnValueOnce(old.promise)
    const onStatus = vi.fn()
    const pending = client.observeJob(J, { tool: 'solar-settings', onStatus, intervalMs: 250 })
    await vi.advanceTimersByTimeAsync(0)
    expect(onStatus).toHaveBeenCalledOnce()
    expect(fetchImpl).toHaveBeenCalledOnce()
    await vi.advanceTimersByTimeAsync(250)
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expect(url(fetchImpl)).toBe(`https://api.test/api/jobs/${J}`)
    expect(init(fetchImpl).headers.Authorization).toBe('Bearer synthetic')
    client.setScope({ ...binding, input_version_id: J }, 'session-1')
    old.resolve(response(job()))
    expect((await pending).reason).toBe('SIP_R7_SCOPE_STALE')
    expect(onStatus).toHaveBeenCalledOnce()
    await vi.advanceTimersByTimeAsync(1000)
    expect(fetchImpl).toHaveBeenCalledTimes(2)
  })
  it('R7-25 wrong stored D V tool or graph schema refuses job publication', async () => {
    const { client, fetchImpl } = setup()
    for (const data of [job({ input_version_id: J }), job({ tool_name: 'solar-other' }),
      job({ execution_context: { schema: 'leaf.solar-project-graph-job.v1', drawing_id: J } }),
      job({ execution_context: { schema: 'wrong', drawing_id: D } })]) {
      fetchImpl.mockResolvedValueOnce(response(data))
      const onStatus = vi.fn()
      expect((await client.observeJob(J, { tool: 'solar-settings', onStatus })).reason).toBe('SIP_R7_RESPONSE_INVALID')
      expect(onStatus).not.toHaveBeenCalled()
    }
  })
  it('R7-26 historical R6 read uses version POST without C or K and accepts matching result', async () => {
    const { client, fetchImpl } = setup(acquired())
    await client.acquireCheckout()
    fetchImpl.mockResolvedValueOnce(response(readData))
    const outcome = await client.readSolar({ tool: 'solar-string-data', params: { zone: 'one' }, catalogDigest: digest, current: false })
    expect(outcome).toEqual({ ok: true, status: 200, data: readData })
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawings/${D}/versions/${V}/solar-reads`)
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ tool: 'solar-string-data', params: { drawing_id: D, zone: 'one' }, catalog_digest: digest, current: false })
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
    expect(init(fetchImpl).headers).not.toHaveProperty('Idempotency-Key')
  })
  it('R7-27 current R6 read retains stale-current server refusal', async () => {
    const envelope = refusal('SIP_R6_STALE_CURRENT')
    const { client } = setup(envelope, 409)
    expect(await client.readSolar({ tool: 'solar-string-data', catalogDigest: digest, current: true })).toEqual({ ok: false, status: 409, reason: 'SIP_R6_STALE_CURRENT', envelope })
  })
  it('R7-28 disabled R6 read retains project_execution_disabled without fallback', async () => {
    const envelope = refusal('project_execution_disabled')
    const { client, fetchImpl } = setup(envelope, 409)
    expect(await client.readSolar({ tool: 'solar-string-data', catalogDigest: digest })).toEqual({ ok: false, status: 409, reason: 'project_execution_disabled', envelope })
    expect(fetchImpl).toHaveBeenCalledOnce()
    expect(url(fetchImpl)).toContain('/solar-reads')
  })
  it('R7-29 a read body of 262145 UTF-8 bytes refuses locally without fetch', async () => {
    const { client, fetchImpl } = setup()
    const base = JSON.stringify({ tool: 'solar-string-data', params: { drawing_id: D, padding: '' }, catalog_digest: digest, current: false })
    const padding = 'x'.repeat(262145 - new TextEncoder().encode(base).byteLength)
    const request = { tool: 'solar-string-data', params: { padding }, catalogDigest: digest }
    expect((await client.readSolar(request)).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('R7-30 foreign artifact version download missing and extra reference fields refuse locally', async () => {
    const { client, fetchImpl } = setup()
    const missing = artifact(); delete missing.graph_sha256
    const accessor = artifact(); Object.defineProperty(accessor, 'filename', { get: () => 'strings.csv' })
    for (const ref of [artifact({ source_version_id: J }), artifact({ download: 'https://foreign.test/data' }),
      artifact({ extra: true }), missing, accessor, artifact({ graph_sha256: 'G'.repeat(64) }), artifact({ byte_length: true })]) {
      expect((await client.downloadArtifact(ref)).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('comparison report transport is read-only and tied to the original drawing scope', async () => {
    const { client, fetchImpl } = setup()
    const sourceBinding = { ...binding, input_version_id: J }
    expect(client.comparisonReportClient({ ...sourceBinding, drawing_id: J })).toBeNull()
    const comparison = client.comparisonReportClient(sourceBinding)
    const report = artifact({ source_version_id: J, media_type: 'application/json', filename: 'solaredge-report.json' })
    expect((await client.downloadArtifact(report)).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect((await comparison.downloadArtifact(report, { current: true })).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect((await comparison.downloadArtifact({ ...report, source_version_id: V }, { current: false })).reason).toBe('SIP_R7_REQUEST_INVALID')
    expect((await comparison.downloadArtifact(artifact({ source_version_id: J }), { current: false })).reason).toBe('SIP_R7_REQUEST_INVALID')
    client.setScope(binding, 'session-2')
    expect(comparison.captureCatalogScope()()).toBe(false)
    expect((await comparison.downloadArtifact(report, { current: false })).reason).toBe('SIP_R7_SCOPE_STALE')
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it('R7-31 artifact 200 returns bounded transport bytes and selected headers', async () => {
    const { client, fetchImpl } = setup()
    fetchImpl.mockResolvedValueOnce(new Response(new Uint8Array([1, 2, 3]), { headers: {
      'Content-Type': 'text/csv', ETag: '"' + 'f'.repeat(64) + '"', 'X-Leaf-Artifact-Id': 'c'.repeat(64), 'X-Secret': 'excluded' } }))
    const outcome = await client.downloadArtifact(artifact())
    expect(outcome.ok).toBe(true)
    expect(Array.from(outcome.data.bytes)).toEqual([1, 2, 3])
    expect(outcome.data.headers).toEqual({ 'Content-Type': 'text/csv', ETag: '"' + 'f'.repeat(64) + '"', 'X-Leaf-Artifact-Id': 'c'.repeat(64) })
    expect(url(fetchImpl)).toBe(`https://api.test${artifact().download}?current=false`)
    expect(init(fetchImpl)).not.toHaveProperty('body')
    expect(init(fetchImpl).headers).not.toHaveProperty('X-Checkout-Capability')
  })
  it('R7-32 matching ETag 304 returns notModified and null bytes without reading body', async () => {
    const { client, fetchImpl } = setup()
    const json = vi.fn(); const arrayBuffer = vi.fn()
    fetchImpl.mockResolvedValueOnce({ ok: false, status: 304, json, arrayBuffer })
    expect(await client.downloadArtifact(artifact(), { ifNoneMatch: '"' + 'f'.repeat(64) + '"' })).toEqual({ ok: true, status: 304, data: { notModified: true, bytes: null } })
    expect(init(fetchImpl).headers['If-None-Match']).toBe('"' + 'f'.repeat(64) + '"')
    expect(json).not.toHaveBeenCalled(); expect(arrayBuffer).not.toHaveBeenCalled()
  })
  it('R7-33 oversize or late artifact streams refuse without publishing bytes', async () => {
    const { client, fetchImpl } = setup()
    let count = 0
    const cancel = vi.fn()
    const stream = new ReadableStream({ pull(controller) {
      count += 1
      controller.enqueue(new Uint8Array(1024 * 1024))
      if (count === 17) controller.close()
    }, cancel })
    fetchImpl.mockResolvedValueOnce(new Response(stream))
    expect((await client.downloadArtifact(artifact())).reason).toBe('SIP_R7_RESPONSE_INVALID')
    const waiting = deferred()
    const read = vi.fn(() => waiting.promise)
    const reader = { read, cancel: vi.fn(async () => {}), releaseLock: vi.fn() }
    fetchImpl.mockResolvedValueOnce({ ok: true, status: 200, headers: new Headers(), body: { getReader: () => reader } })
    const pending = client.downloadArtifact(artifact())
    await Promise.resolve(); await Promise.resolve(); await Promise.resolve()
    client.setScope({ ...binding, input_version_id: J }, 'session-1')
    waiting.resolve({ done: true })
    const outcome = await pending
    expect(outcome.reason).toBe('SIP_R7_SCOPE_STALE')
    expect(outcome).not.toHaveProperty('data')
  })
})

describe('synchronous project run results', () => {
  const N = '66666666-6666-6666-6666-666666666666'
  const context = { organization_id: O, project_id: P, drawing_id: D, input_version_id: V }
  const terminal = (changes = {}) => ({ ok: true, tool: 'delete-marked-panel', result: { deleted_handle: 'ABCD' },
    project_context: context, version: { version_id: N, org_id: O, project_id: P, drawing_id: D, seq: 2 }, ...changes })
  const run = async (data) => {
    const { client, fetchImpl } = setup(data)
    const prepared = client.prepareRun({ tool: 'delete-marked-panel', params: {}, catalogDigest: digest, idempotencyKey: 'confirm-1' })
    return { outcome: await client.submitRun(prepared), fetchImpl }
  }

  it('accepts a terminal write bound to the captured context and names its output version', async () => {
    const { outcome, fetchImpl } = await run(terminal())
    expect(outcome.ok).toBe(true)
    expect(outcome.data.version.version_id).toBe(N)
    expect(url(fetchImpl)).toBe('https://api.test/api/run')
    expect(JSON.parse(init(fetchImpl).body)).toMatchObject({ tool: 'delete-marked-panel', dwg: V, catalog_digest: digest, params: { drawing_id: D } })
    expect(init(fetchImpl).headers).toMatchObject({ 'X-Org-Id': O, 'X-Project-Id': P, 'Idempotency-Key': 'confirm-1' })
  })

  it('accepts a terminal read that creates no version', async () => {
    const { outcome } = await run(terminal({ version: null, result: { counts: { Panels: 1 }, total: 1 } }))
    expect(outcome.ok).toBe(true)
    expect(outcome.data.result.total).toBe(1)
  })

  it.each([
    ['another tool', terminal({ tool: 'count-by-layer' })],
    ['another project', terminal({ project_context: { ...context, project_id: N } })],
    ['another input version', terminal({ project_context: { ...context, input_version_id: N } })],
    ['no context', terminal({ project_context: undefined })],
    ['a non-boolean ok', terminal({ ok: 'yes' })],
    ['an output version of another drawing', terminal({ version: { version_id: N, org_id: O, project_id: P, drawing_id: N } })],
    ['an output version equal to its input', terminal({ version: { version_id: V, org_id: O, project_id: P, drawing_id: D } })],
    ['a job id beside a terminal result', terminal({ job_id: J })],
  ])('refuses %s', async (_name, data) => {
    const { outcome } = await run(data)
    expect(outcome).toMatchObject({ ok: false, reason: 'SIP_R7_RESPONSE_INVALID' })
  })

  it('still attaches a real queued job', async () => {
    const { outcome } = await run({ job_id: J, status: 'submitted' })
    expect(outcome).toMatchObject({ ok: true, data: { job_id: J, status: 'submitted' } })
  })
})

describe('editor publication under the held project checkout', () => {
  const R = '77777777-7777-4777-8777-777777777777'
  const N = '66666666-6666-4666-8666-666666666666'
  const PRIOR = '88888888-8888-4888-8888-888888888888'
  const published = (changes = {}) => ({ organization_id: O, project_id: P, drawing_id: D, parent_version_id: V,
    request_id: R, source_sha256: 'a'.repeat(64), intake_sha256: 'b'.repeat(64),
    drawing_version: { version_id: N, drawing_id: D, project_id: P, org_id: O, seq: 3 }, ...changes })
  const held = async () => {
    const lane = setup()
    lane.fetchImpl.mockResolvedValueOnce(response(acquired()))
    expect((await lane.client.acquireCheckout()).ok).toBe(true)
    return lane
  }

  it('restores through the exact editor route with the private proof and request id', async () => {
    const { client, fetchImpl } = await held()
    fetchImpl.mockResolvedValueOnce(response(published()))
    const outcome = await client.publishDrawing({ kind: 'restore', versionId: PRIOR, requestId: R })
    expect(outcome.ok).toBe(true)
    expect(outcome.data.drawing_version.version_id).toBe(N)
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawings/${D}/versions/${V}/editor/restore`)
    expect(init(fetchImpl).headers).toMatchObject({ 'Idempotency-Key': R, 'X-Checkout-Capability': token(),
      'X-Org-Id': O, 'X-Project-Id': P })
    expect(JSON.parse(init(fetchImpl).body)).toEqual({ version_id: PRIOR })
    for (const value of [outcome, client.getSnapshot()]) expect(JSON.stringify(value)).not.toContain(token())
    expect(Object.keys(client)).not.toContain('getCapability')
  })

  it('saves the exact bytes as DXF with the private proof', async () => {
    const { client, fetchImpl } = await held()
    const bytes = new Uint8Array([48, 10, 69, 79, 70, 10])
    fetchImpl.mockResolvedValueOnce(response(published()))
    expect((await client.publishDrawing({ kind: 'save', bytes, requestId: R })).ok).toBe(true)
    expect(url(fetchImpl)).toBe(`https://api.test/api/projects/${P}/drawings/${D}/versions/${V}/editor`)
    expect(init(fetchImpl).headers).toMatchObject({ 'Content-Type': 'application/dxf', 'Idempotency-Key': R,
      'X-Checkout-Capability': token() })
    expect(init(fetchImpl).body).toBe(bytes)
  })

  it('sends nothing without a held checkout', async () => {
    const { client, fetchImpl } = setup()
    const outcome = await client.publishDrawing({ kind: 'restore', versionId: PRIOR, requestId: R })
    expect(outcome).toMatchObject({ ok: false, reason: 'SIP_R7_CHECKOUT_NOT_HELD' })
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it.each([
    ['another parent', { parent_version_id: PRIOR }],
    ['another drawing', { drawing_id: PRIOR }],
    ['another request', { request_id: PRIOR }],
    ['an output equal to its input', { drawing_version: { version_id: V, drawing_id: D } }],
  ])('refuses a receipt for %s', async (_name, changes) => {
    const { client, fetchImpl } = await held()
    fetchImpl.mockResolvedValueOnce(response(published(changes)))
    expect(await client.publishDrawing({ kind: 'restore', versionId: PRIOR, requestId: R }))
      .toMatchObject({ ok: false, reason: 'SIP_R7_RESPONSE_INVALID' })
  })

  it('passes a server refusal through and refuses malformed requests locally', async () => {
    const { client, fetchImpl } = await held()
    fetchImpl.mockResolvedValueOnce(response(refusal('SIP_R1_CHECKOUT_DENIED'), 403))
    expect(await client.publishDrawing({ kind: 'restore', versionId: PRIOR, requestId: R }))
      .toMatchObject({ ok: false, status: 403, reason: 'SIP_R1_CHECKOUT_DENIED' })
    const before = fetchImpl.mock.calls.length
    for (const bad of [{ kind: 'delete', requestId: R }, { kind: 'restore', versionId: 'nope', requestId: R },
      { kind: 'save', bytes: new Uint8Array(0), requestId: R }, { kind: 'restore', versionId: PRIOR, requestId: 'r' }]) {
      expect((await client.publishDrawing(bad)).reason).toBe('SIP_R7_REQUEST_INVALID')
    }
    expect(fetchImpl.mock.calls.length).toBe(before)
  })
})

describe('persisted project catalog reads', () => {
  const sha = '1'.repeat(64)
  const context = { organization_id: O, project_id: P, drawing_id: D, input_version_id: V, intake_sha256: sha }
  function record(tool) {
    return { job_id: J, kind: 'run', status: 'complete', tool_name: tool, org_id: O, project_id: P, input_version_id: V,
      execution_context: { ...context, schema: 'leaf.project-read-job.v1', catalog_digest: digest },
      result: { ok: true, tool, version: '1.0.0', project_context: context, result: {}, overlay: null } }
  }
  it.each(['measure-extents', 'list-layers', 'count-faces'])('attaches the completed job for %s', async tool => {
    const { client, fetchImpl, intent } = setup(record(tool), 202)
    const outcome = await client.submitRun(intent({ tool, params: {} }))
    expect(url(fetchImpl)).toBe('https://api.test/api/run')
    expect(init(fetchImpl).headers.Prefer).toBe('respond-async')
    expect(outcome).toMatchObject({ ok: true, data: { job_id: J, status: 'complete' } })
  })
  it.each([
    ['catalog', job => { job.execution_context.catalog_digest = 'sha256:' + '2'.repeat(64) }],
    ['drawing', job => { job.execution_context.drawing_id = J }],
    ['intake', job => { job.result.project_context = { ...context, intake_sha256: '2'.repeat(64) } }],
    ['outer version', job => { job.input_version_id = J }],
    ['inner tool', job => { job.result.tool = 'another-tool' }],
  ])('rejects a wrong %s before attaching the job', async (_label, change) => {
    const tool = 'measure-extents'
    const job = record(tool)
    change(job)
    const { client, intent } = setup(job, 202)
    expect(await client.submitRun(intent({ tool }))).toMatchObject({ ok: false, reason: 'SIP_R7_RESPONSE_INVALID' })
  })
})

describe('project checkout auto-reclaim after session renewal', () => {
  const makeStorage = () => {
    const map = new Map()
    return {
      getItem: (key) => (map.has(key) ? map.get(key) : null),
      setItem: (key, value) => { map.set(key, String(value)) },
      removeItem: (key) => { map.delete(key) },
    }
  }
  const projectScope = { mode: 'project', binding, authorityKey: 'session-1', reason: null }

  it('reclaims the same user lease automatically after verified session renewal without a prompt', async () => {
    const storage = makeStorage()
    stageCheckoutAuthReturn({ storage })
    expect(completeCheckoutAuthReturn({ storage })).toBe(true)
    const renewedLease = { ...lease, fence: '9007199254740994' }
    const renewedToken = 'lco1.' + 'c'.repeat(64)
    const { client, fetchImpl } = setup({ ...identity, checkout: lease }, 200, {
      consumeAuthReclaim: () => consumeProjectCheckoutAuthReclaim({ storage }),
    })
    fetchImpl.mockResolvedValueOnce(response({ ...identity, checkout: lease }))
    fetchImpl.mockResolvedValueOnce(response({
      ...identity, acquired: true, checkout: renewedLease, checkout_capability: renewedToken,
    }))

    const outcome = await client.readCheckout()
    expect(outcome.ok).toBe(true)
    expect(outcome.data).not.toHaveProperty('checkout_capability')
    expect(fetchImpl.mock.calls.map(([, req]) => req.method)).toEqual(['GET', 'POST'])
    expect(JSON.parse(fetchImpl.mock.calls[1][1].body)).toEqual({ ttl_s: 3600, takeover: true })
    expect(client.getSnapshot()).toMatchObject({
      ownsCheckout: true, checkout: renewedLease, pending: false, error: null,
    })
    expect(JSON.stringify(client.getSnapshot())).not.toContain(renewedToken)
    expect(projectSolarCheckoutState({ scope: projectScope, snapshot: client.getSnapshot() })).toMatchObject({
      ownsCheckout: true, canTake: false, canTakeOver: false, canRelease: true, reason: null,
    })
    // Marker was consumed once; a later refresh does not replay takeover.
    expect(storage.getItem(PROJECT_CHECKOUT_AUTH_RECLAIM_KEY)).toBeNull()
    fetchImpl.mockResolvedValueOnce(response({ ...identity, checkout: renewedLease }))
    await client.readCheckout()
    expect(fetchImpl).toHaveBeenCalledTimes(3)
    expect(fetchImpl.mock.calls[2][1].method).toBe('GET')
  })

  it('keeps the held-checkout prompt when another user holds the lease and server refuses takeover with 409', async () => {
    const storage = makeStorage()
    stageCheckoutAuthReturn({ storage })
    expect(completeCheckoutAuthReturn({ storage })).toBe(true)
    const { client, fetchImpl } = setup({ ...identity, checkout: lease }, 200, {
      consumeAuthReclaim: () => consumeProjectCheckoutAuthReclaim({ storage }),
    })
    fetchImpl.mockResolvedValueOnce(response({ ...identity, checkout: lease }))
    fetchImpl.mockResolvedValueOnce(response(refusal('SIP_R1_CHECKOUT_CONFLICT'), 409))

    const outcome = await client.readCheckout()
    expect(outcome.ok).toBe(true)
    expect(fetchImpl.mock.calls.map(([, req]) => req.method)).toEqual(['GET', 'POST'])
    expect(client.getSnapshot()).toMatchObject({
      ownsCheckout: false, checkout: lease, pending: false, error: null,
    })
    expect(projectSolarCheckoutState({ scope: projectScope, snapshot: client.getSnapshot() })).toMatchObject({
      ownsCheckout: false, canTake: false, canTakeOver: true, canRelease: false, reason: 'checkout_held',
    })
    expect(storage.getItem(PROJECT_CHECKOUT_AUTH_RECLAIM_KEY)).toBeNull()
  })

  it('never attempts takeover when auth return was cleared for a different principal', async () => {
    const storage = makeStorage()
    stageCheckoutAuthReturn({ storage })
    clearCheckoutAuthReturn(storage)
    const { client, fetchImpl } = setup({ ...identity, checkout: lease }, 200, {
      consumeAuthReclaim: () => consumeProjectCheckoutAuthReclaim({ storage }),
    })

    const outcome = await client.readCheckout()
    expect(outcome.ok).toBe(true)
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expect(fetchImpl.mock.calls[0][1].method).toBe('GET')
    expect(projectSolarCheckoutState({ scope: projectScope, snapshot: client.getSnapshot() })).toMatchObject({
      ownsCheckout: false, canTakeOver: true, reason: 'checkout_held',
    })
  })

  it('consumes the one-use renewal marker on an unheld drawing and ignores a stale overlapping read', async () => {
    const storage = makeStorage()
    stageCheckoutAuthReturn({ storage })
    expect(completeCheckoutAuthReturn({ storage })).toBe(true)
    const { client, fetchImpl } = setup({ ...identity, checkout: null }, 200, {
      consumeAuthReclaim: () => consumeProjectCheckoutAuthReclaim({ storage }),
    })
    await client.readCheckout()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expect(storage.getItem(PROJECT_CHECKOUT_AUTH_RECLAIM_KEY)).toBeNull()

    // Overlapping StrictMode refresh returning old fence after reclaim must not drop ownership.
    stageCheckoutAuthReturn({ storage })
    expect(completeCheckoutAuthReturn({ storage })).toBe(true)
    const secondRead = deferred()
    const renewedLease = { ...lease, fence: '9007199254740994' }
    fetchImpl.mockResolvedValueOnce(response({ ...identity, checkout: lease }))
    fetchImpl.mockReturnValueOnce(secondRead.promise)
    fetchImpl.mockResolvedValueOnce(response({
      ...identity, acquired: true, checkout: renewedLease, checkout_capability: 'lco1.' + 'd'.repeat(64),
    }))
    const first = client.readCheckout()
    const overlapping = client.readCheckout()
    expect((await first).ok).toBe(true)
    expect(client.getSnapshot().ownsCheckout).toBe(true)
    secondRead.resolve(response({ ...identity, checkout: lease }))
    expect((await overlapping).reason).toBe('SIP_R7_SCOPE_STALE')
    expect(client.getSnapshot()).toMatchObject({ ownsCheckout: true, checkout: renewedLease })
  })
})
