// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ReadableStream } from 'node:stream/web'
import { TextEncoder, TextDecoder } from 'node:util'
import { createIntegrationsClient, integrationOrigin, validateDatasetRegistration, validateWorkflowSchedulePreview, validateWebhookReceipt, validateWebhookReceiptInput, validateVercelDestinations } from './client.js'

vi.mock('../api.js', () => ({ authHeaders: vi.fn(), noteUnauthorized: vi.fn() }))
import { authHeaders, noteUnauthorized } from '../api.js'
const invalidResponseMessage = 'The integration response or request was invalid.'
const oversizedResponseMessage = 'Integration data is too large to display. The original and last valid dataset are retained.'
const projectId = '11111111-1111-4111-8111-111111111111'
const scope = { tenantId: projectId, projectId, platformUserId: projectId, bindingId: projectId,
  projectRole: 'owner', externalAuthority: 'auth0', externalSubject: 'auth0|user' }
const ref = { id: 'orders', version: 1, digest: 'a'.repeat(64) }
const element = { schema_version: 1, id: 'orders-table', title: 'Orders', dataset_ref: ref,
  query: { fields: ['count'], limit: 100 }, kind: 'dataset.table', props: { columns: ['count'], row_limit: 100 } }
const action = { schema_version: 1, id: 'send-order', title: 'Send order', kind: 'integration.action',
  connection_id: 'orders-connection', connector_ref: ref, operation_ref: { ...ref, id: 'send' },
  form: { fields: [], submit_label: 'Send' } }
const submission = { schema_version: 1, connection_id: action.connection_id, connector_ref: ref,
  operation_ref: action.operation_ref, expected_grant_revision: 7, arguments: { count: 0, enabled: false }, idempotency_key: projectId }
const run = { schema_version: 1, run_id: projectId, revision: 1, connection_id: action.connection_id,
  connector_ref: ref, operation_ref: action.operation_ref, grant_revision: 7, submission_digest: 'b'.repeat(64),
  authority_binding_digest: 'c'.repeat(64), created_at: '2026-10-20T00:00:00Z', updated_at: '2026-10-20T00:00:00Z',
  state: 'accepted', effect_outcome: 'not_dispatched' }
const connection = { id: action.connection_id, state: 'active', connector_ref: ref, operation_ids: ['send'], grant_revision: 7 }
const workflow = {
  definition: { schema_version: 1, id: 'orders', version: 1, title: 'Order workflow', trigger: 'manual', authority_mode: 'caller_bound',
    steps: [{ id: 'send', kind: 'action', connection_id: action.connection_id, connector_ref: ref, operation_ref: action.operation_ref, arguments: {} }] },
  run: { schema_version: 1, run_id: projectId, revision: 1, workflow_ref: ref, submission_digest: 'b'.repeat(64),
    authority_binding_digest: 'c'.repeat(64), authority_mode: 'caller_bound', created_at: run.created_at, updated_at: run.updated_at, state: 'accepted' },
  steps: [{ run_id: projectId, step_id: 'send', state: 'pending' }],
}
function response(value, { status = 200, type = 'application/json', raw, length } = {}) {
  const bytes = new TextEncoder().encode(raw ?? JSON.stringify(value))
  return { status, ok: status >= 200 && status < 300,
    headers: { get: (name) => name === 'content-type' ? type : name === 'content-length' ? length ?? null : null },
    body: new ReadableStream({ start(controller) { controller.enqueue(bytes); controller.close() } }) }
}
beforeEach(() => {
  vi.stubGlobal('TextDecoder', TextDecoder)
  vi.stubGlobal('TextEncoder', TextEncoder)
  authHeaders.mockReturnValue({ Authorization: 'Bearer first' })
})

const operation = { schema_version: 1, id: 'get-normalized-orders', title: 'Read orders', method: 'GET', path: '/orders', effect: 'read',
  pagination: { kind: 'none', records_pointer: '' }, limits: { timeout_ms: 1000, max_response_bytes: 131072, max_records: 250, max_pages: 1 }, idempotency: { kind: 'read' } }
const connectorDefinition = { schema_version: 1, id: 'orders', title: 'Orders', version: 1, state: 'draft', protocol: 'https-rest',
  origins: ['https://source.example'], auth: { kind: 'bearer' }, operations: [operation] }
const connector = { id: 'orders', title: 'Orders', state: 'draft', reference: ref, revision: 1, auth_kind: 'bearer', operation_count: 1, draft_definition: connectorDefinition }
const operationRef = { ...ref, id: operation.id }
const ownerSummary = { ...connection, title: 'Orders connection', revision: 1, origin: 'https://source.example', auth_kind: 'bearer',
  credential_purposes: [], health: { checked_at: null, code: 'unknown' }, cleanup: 'complete', owner_id: projectId, provider_account_id: null, identity_verified: false,
  operation_ids: [operation.id] }
const registration = { definition: { schema_version: 1, id: ref.id, title: 'Orders', version: 1,
  fields: [{ id: 'key', label: 'Key', type: { kind: 'identifier' }, nullable: false, sensitivity: 'internal' }],
  key_fields: ['key'], reporting_time_zone: 'UTC', retention_days: 30, lineage: { connection_id: connection.id, operation_ref: operationRef } },
  mapping: { schema_version: 1, fields: [{ field_id: 'key', pointer: '/id', conversion: 'identity' }] } }
const receipt = { id: projectId, actor_id: projectId, binding_id: projectId,
  started_at: '2026-10-20T00:00:00Z', finished_at: '2026-10-20T00:00:01Z',
  connector_ref: ref, operation_ref: operationRef, dataset_ref: ref, transform_ref: { ...ref, id: 'orders-transform' },
  source_outcome: 'success', outcome: 'success', row_count: 2, failure_code: null }
describe('inert schedule draft HTTP contract', () => {
  const draft = { schema_version: 1, id: 'schedule-draft-orders', version: 1, title: 'Order workflow', workflow_ref: ref,
    schedule: { kind: 'daily', timezone: 'US/Eastern', hour: 9, minute: 0,
      gap_policy: 'next_valid_minute', fold_policy: 'first_occurrence' }, state: 'draft' }
  const saved = { ...ref, id: draft.id }
  it('uses a direct bounded POST and exact digest GET with safe authenticated transport', async () => {
    const { client, fetchImpl, options } = setup(saved)
    expect(await client.registerWorkflowScheduleDraft(projectId, draft, { ...options, match: 9 })).toEqual(saved)
    fetchImpl.mockResolvedValueOnce(response(draft))
    expect(await client.getWorkflowScheduleDraft(projectId, saved, { ...options, body: {}, match: 9 })).toEqual(draft)
    const base = `https://ops.example/api/v1/projects/${projectId}/integrations/manual-workflow-schedule-drafts`
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([base, `${base}/${saved.id}/versions/1?digest=${saved.digest}`])
    const [post, get] = fetchImpl.mock.calls.map(([, value]) => value)
    expect(post.method).toBe('POST')
    expect(post.body).toBe(JSON.stringify(draft))
    expect(get.method).toBe('GET')
    expect(get).not.toHaveProperty('body')
    for (const request of [post, get]) {
      expect(request).toMatchObject({ signal: options.signal, credentials: 'omit', redirect: 'error', cache: 'no-store',
        headers: { Authorization: 'Bearer first', Accept: 'application/json' } })
      expect(request.headers).not.toHaveProperty('If-Match')
    }
  })
  it('enforces the 65536 byte request bound before dispatch', async () => {
    const { client, fetchImpl, options } = setup(saved)
    const encode = vi.spyOn(TextEncoder.prototype, 'encode').mockReturnValueOnce(new Uint8Array(65537))
    try {
      await expect(client.registerWorkflowScheduleDraft(projectId, draft, options)).rejects.toMatchObject({ dispatched: false })
      expect(fetchImpl).not.toHaveBeenCalled()
    } finally { encode.mockRestore() }
  })
  it.each([{ id: 'wrong' }, { version: 2 }, { digest: 'private' }, { extra: true }])('rejects malformed or unbound POST acknowledgements %j', async (patch) => {
    const { client, options } = setup({ ...saved, ...patch })
    await expect(client.registerWorkflowScheduleDraft(projectId, draft, options)).rejects.toMatchObject({ dispatched: true })
  })
  it.each([{ id: 'wrong' }, { version: 2 }, { state: 'active' }, { schedule: { ...draft.schedule, fold_policy: 'both' } }])('validates GET schema and requested identity %j', async (patch) => {
    const { client, options } = setup({ ...draft, ...patch })
    await expect(client.getWorkflowScheduleDraft(projectId, saved, options)).rejects.toThrow('invalid')
  })
  it.each([400, 401, 403, 409, 503])('keeps status %s safe and phase-specific', async (status) => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValueOnce(response({ message: 'private sentinel' }, { status }))
    await expect(client.registerWorkflowScheduleDraft(projectId, draft, options)).rejects.toMatchObject({ status, dispatched: true })
    fetchImpl.mockResolvedValueOnce(response({ message: 'private sentinel' }, { status }))
    await expect(client.getWorkflowScheduleDraft(projectId, saved, options)).rejects.toMatchObject({ status, dispatched: false })
  })
  it('rejects malformed drafts, references, missing auth and aborted requests without dispatch', async () => {
    const { client, fetchImpl, options } = setup(saved)
    await expect(client.registerWorkflowScheduleDraft(projectId, { ...draft, state: 'active' }, options)).rejects.toThrow('invalid')
    await expect(client.getWorkflowScheduleDraft(projectId, { ...saved, digest: 'bad' }, options)).rejects.toThrow('invalid')
    authHeaders.mockReturnValue({})
    await expect(client.registerWorkflowScheduleDraft(projectId, draft, options)).rejects.toMatchObject({ status: 401 })
    const controller = new AbortController(); controller.abort()
    await expect(client.getWorkflowScheduleDraft(projectId, saved, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
})

describe('saved schedule draft discovery HTTP contract', () => {
  it('preserves opaque cursors and uses only the bounded GET query and safe request options', async () => {
    const after = ' opaque +/&?=雪\n' + 'x'.repeat(1100)
    const value = { references: [ref], nextCursor: 'next' }
    const { client, fetchImpl, options } = setup(value)
    expect(await client.listWorkflowScheduleDrafts(projectId, { ...options, after, limit: 1, body: {}, match: 9 })).toEqual(value)
    const [url, request] = fetchImpl.mock.calls[0]
    const query = new URL(url).searchParams
    expect([...query.keys()]).toEqual(['limit', 'after'])
    expect(query.get('after')).toBe(after)
    expect(query.get('limit')).toBe('1')
    expect(new URL(url).pathname).toBe(`/api/v1/projects/${projectId}/integrations/manual-workflow-schedule-drafts`)
    expect(request).toEqual({ method: 'GET', signal: options.signal, credentials: 'omit', redirect: 'error', cache: 'no-store',
      headers: { Authorization: 'Bearer first', Accept: 'application/json' } })
    fetchImpl.mockResolvedValueOnce(response({ references: [], nextCursor: null }))
    await client.listWorkflowScheduleDrafts(projectId, options)
    expect(fetchImpl.mock.calls[1][0]).toMatch(/\?limit=25$/)
  })
  it.each([{ limit: 0 }, { limit: 26 }, { limit: 1.5 }, { limit: '25' }, { after: '' }, { after: null },
    { after: 'x'.repeat(2049) }])('rejects invalid discovery query %j before dispatch', async (query) => {
    const { client, fetchImpl, options } = setup()
    await expect(client.listWorkflowScheduleDrafts(projectId, { ...options, ...query })).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([
    { records: [ref], nextCursor: null }, { page: { references: [ref], nextCursor: null } },
    { references: [ref], nextCursor: null, extra: true }, { references: [{ ...ref, extra: true }], nextCursor: null },
    { references: [{ ...ref, digest: 'bad' }], nextCursor: null }, { references: [ref], nextCursor: '' },
    { references: [ref], nextCursor: 'x'.repeat(2049) }, { references: [ref], nextCursor: 'same' },
    { references: Array(26).fill(ref), nextCursor: null },
  ])('rejects complete invalid discovery pages', async (value) => {
    const { client, options } = setup(value)
    await expect(client.listWorkflowScheduleDrafts(projectId, { ...options, after: 'same' })).rejects.toThrow('invalid')
  })
  it('enforces requested row count and accepts the maximum cursor unchanged', async () => {
    const { client, fetchImpl, options } = setup({ references: [ref, ref], nextCursor: null })
    await expect(client.listWorkflowScheduleDrafts(projectId, { ...options, limit: 1 })).rejects.toThrow('invalid')
    const after = 'x'.repeat(2048)
    fetchImpl.mockResolvedValueOnce(response({ references: [], nextCursor: null }))
    await client.listWorkflowScheduleDrafts(projectId, { ...options, after })
    expect(new URL(fetchImpl.mock.calls[1][0]).searchParams.get('after')).toBe(after)
  })
})

describe('stored webhook admission receipt HTTP contract', () => {
  const input = { registrationId: 'Forge.Reg_1', deliveryId: 'Delivery:AbC-1' }
  const result = { ...input, registrationRevision: 1, connectionId: 'Forge.Conn_1', provider: 'forgejo',
    payloadSha256: 'a'.repeat(64), byteLength: 1048576, connectionRevision: 2147483647,
    createdBy: '22222222-2222-4222-8222-222222222222', createdAt: '2026-10-23 09:30:00+00' }
  it('sends one authenticated no-store GET with exact case and literal delivery colon, no query or body', async () => {
    const { client, fetchImpl, options } = setup(result)
    expect(await client.getWebhookReceipt(projectId, input.registrationId, input.deliveryId, options)).toEqual(result)
    expect(fetchImpl).toHaveBeenCalledOnce()
    const [url, request] = fetchImpl.mock.calls[0]
    expect(url).toBe(`https://ops.example/api/v1/projects/${projectId}/integrations/webhook-registrations/Forge.Reg_1/deliveries/Delivery:AbC-1`)
    expect(request).toMatchObject({ method: 'GET', signal: options.signal, cache: 'no-store', redirect: 'error', credentials: 'omit',
      headers: { Authorization: 'Bearer first', Accept: 'application/json' } })
    expect(request).not.toHaveProperty('body')
  })
  it.each(['', 'a'.repeat(129), 'a\n', ':a', 'a/b', 'a%3Ab', ' a', 'é', 'a?b', 'a#b'])('rejects unsafe IDs before transport: %j', async (id) => {
    const { client, fetchImpl, options } = setup(result)
    await expect(client.getWebhookReceipt(projectId, id, input.deliveryId, options)).rejects.toThrow('invalid')
    await expect(client.getWebhookReceipt(projectId, input.registrationId, id, options)).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('enforces registration colon exclusion and accepts exact endpoint bounds', async () => {
    const { client, fetchImpl, options } = setup(result)
    await expect(client.getWebhookReceipt(projectId, 'a:b', 'a:b', options)).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
    expect(validateWebhookReceiptInput({ registrationId: 'A', deliveryId: 'B' })).toEqual({ registrationId: 'A', deliveryId: 'B' })
    const maximum = { registrationId: 'A'.repeat(128), deliveryId: 'B'.repeat(128) }
    expect(validateWebhookReceipt({ ...result, ...maximum, connectionId: 'C'.repeat(128), byteLength: 0,
      connectionRevision: 1, registrationRevision: 2147483647, createdAt: 'x'.repeat(128) }, maximum).byteLength).toBe(0)
  })
  it.each([
    null, {}, { extra: true }, { schema_version: 1 }, { provider: 'gitlab' }, { provider: null },
    { registrationId: 'forge.Reg_1' }, { deliveryId: 'Delivery:abc-1' }, { connectionId: 'a:b' },
    { connectionId: 'a\n' }, { connectionId: 'x'.repeat(129) },
    { registrationRevision: 0 }, { registrationRevision: 2147483648 }, { registrationRevision: 1.5 },
    { connectionRevision: 0 }, { connectionRevision: 2147483648 }, { connectionRevision: '1' },
    { byteLength: -1 }, { byteLength: 1048577 }, { byteLength: 0.5 },
    { payloadSha256: 'A'.repeat(64) }, { payloadSha256: 'a'.repeat(63) }, { payloadSha256: 'a'.repeat(64) + '\n' },
    { createdBy: 'not-a-uuid' }, { createdBy: projectId + '\n' }, { createdAt: '' }, { createdAt: 'x'.repeat(129) }, { createdAt: null },
  ])('rejects malformed, extra or mismatched receipt fields: %j', async (patch) => {
    const value = patch === null ? null : Object.keys(patch).length ? { ...result, ...patch } : {}
    const { client, options } = setup(value)
    await expect(client.getWebhookReceipt(projectId, input.registrationId, input.deliveryId, options)).rejects.toThrow('invalid')
    expect(() => validateWebhookReceipt(value, input)).toThrow('invalid')
  })
  it('rejects each missing public field', () => {
    for (const key of Object.keys(result)) {
      const value = { ...result }; delete value[key]
      expect(() => validateWebhookReceipt(value, input)).toThrow('invalid')
    }
  })
  it.each([401, 403, 404, 409])('retains safe HTTP %s without exposing response content', async (status) => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValueOnce(response({ secret: 'private payload' }, { status }))
    await expect(client.getWebhookReceipt(projectId, input.registrationId, input.deliveryId, options)).rejects.toMatchObject({ status, dispatched: false })
  })
  it('uses bounded parsing and honors cancellation', async () => {
    const { client, fetchImpl, options } = setup()
    for (const [extra, message] of [[{ raw: 'null' }, invalidResponseMessage], [{ raw: '{' }, invalidResponseMessage],
      [{ length: '262145' }, oversizedResponseMessage], [{ raw: ' '.repeat(262145) }, oversizedResponseMessage], [{ type: 'text/plain' }, invalidResponseMessage]]) {
      fetchImpl.mockResolvedValueOnce(response(result, extra))
      await expect(client.getWebhookReceipt(projectId, input.registrationId, input.deliveryId, options)).rejects.toThrow(message)
    }
    const controller = new AbortController(); controller.abort()
    const calls = fetchImpl.mock.calls.length
    await expect(client.getWebhookReceipt(projectId, input.registrationId, input.deliveryId, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchImpl).toHaveBeenCalledTimes(calls)
  })
})
describe('daily schedule preview HTTP contract', () => {
  const input = { schema_version: 1, schedule: { kind: 'daily', timezone: 'UTC', hour: 9, minute: 30 }, after: '2026-01-01T00:00:00Z' }
  const occurrence = { scheduledLocalDate: '2026-01-01', instant: '2026-01-01T09:30:00Z', timezone: 'UTC', hour: 9, minute: 30,
    occurrenceKey: JSON.stringify(['daily', 'UTC', 9, 30, '2026-01-01']) }
  const result = { schema_version: 1, preview_only: true, occurrence }
  it('sends one exact bounded authenticated POST and binds the public preview', async () => {
    const { client, fetchImpl, options } = setup(result)
    expect(await client.previewWorkflowSchedule(projectId, input, options)).toEqual(result)
    expect(fetchImpl).toHaveBeenCalledOnce()
    expect(fetchImpl.mock.calls[0]).toEqual([`https://ops.example/api/v1/projects/${projectId}/integrations/workflow-schedule-preview`,
      expect.objectContaining({ method: 'POST', body: JSON.stringify(input), signal: options.signal,
        cache: 'no-store', redirect: 'error', credentials: 'omit', headers: expect.objectContaining({ Authorization: 'Bearer first' }) })])
  })
  it.each([
    { extra: true }, { schema_version: 2 }, { after: '2026-02-30T00:00:00Z' }, { after: '2100-01-01T00:00:00Z' },
    { after: '1999-12-31T00:00:00Z' }, { after: '2026-01-01T00:00Z' }, { after: '2026-01-01T00:00:00+00:00' },
    { after: '2026-01-01T24:00:00Z' }, { after: '2026-01-01T00:00:00.1234Z' }, { after: '2026-01-01T00:00:00Z\n' },
    ...[{ hour: 24 }, { hour: 1.5 }, { minute: -1 }, { minute: '30' }, { timezone: ' UTC' }, { timezone: '+01:00' }, { timezone: 'Invalid/Zone' },
      { timezone: 'x'.repeat(101) }, { extra: true }, { kind: 'weekly' }].map((patch) => ({ schedule: { ...input.schedule, ...patch } })),
  ])('rejects invalid inputs before transport %j', async (patch) => {
    const { client, fetchImpl, options } = setup(result)
    await expect(client.previewWorkflowSchedule(projectId, { ...input, ...patch }, options)).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([
    { preview_only: false }, { extra: true }, { schema_version: 2 },
    ...[{ scheduledLocalDate: '2026-02-30' }, { instant: input.after }, { instant: '2026-01-01T00:00:00+00:00' },
      { instant: '2026-02-30T09:30:00Z' }, { instant: '2100-01-01T09:30:00Z' }, { timezone: 'Etc/UTC' },
      { hour: 10 }, { minute: 31 }, { occurrenceKey: 'private' }, { extra: true }].map((patch) => ({ occurrence: { ...occurrence, ...patch } })),
  ])('rejects malformed or unbound previews at both boundaries %j', async (patch) => {
    const value = { ...result, ...patch }
    const { client, options } = setup(value)
    await expect(client.previewWorkflowSchedule(projectId, input, options)).rejects.toThrow('invalid')
    expect(() => validateWorkflowSchedulePreview(value, input)).toThrow('invalid')
  })
  it('accepts real leap dates, fractional cursors and recognized timezone aliases without changing the request', () => {
    const leapInput = { ...input, schedule: { ...input.schedule, timezone: 'Etc/UTC' }, after: '2028-02-29T00:00:00.001Z' }
    const leapResult = { ...result, occurrence: { ...occurrence, scheduledLocalDate: '2028-02-29', instant: '2028-02-29T09:30:00.000Z',
      occurrenceKey: JSON.stringify(['daily', 'UTC', 9, 30, '2028-02-29']) } }
    expect(validateWorkflowSchedulePreview(leapResult, leapInput)).toEqual(leapResult)
  })
  it('keeps response limits, fixed failures, authorization and abort handling without retry', async () => {
    const { client, fetchImpl, options } = setup(result)
    for (const [settings, message] of [[{ raw: 'private' }, invalidResponseMessage], [{ type: 'text/html' }, invalidResponseMessage],
      [{ length: '262145' }, oversizedResponseMessage], [{ raw: 'x'.repeat(262145) }, oversizedResponseMessage]]) {
      fetchImpl.mockResolvedValueOnce(response(result, settings))
      await expect(client.previewWorkflowSchedule(projectId, input, options)).rejects.toThrow(message)
    }
    for (const status of [401, 403, 404, 503]) {
      fetchImpl.mockResolvedValueOnce(response({ private: 'secret' }, { status }))
      await expect(client.previewWorkflowSchedule(projectId, input, options)).rejects.toMatchObject({ status })
    }
    fetchImpl.mockRejectedValueOnce(new Error('private credential'))
    await expect(client.previewWorkflowSchedule(projectId, input, options)).rejects.toThrow('Integrations are unavailable. Please retry.')
    const controller = new AbortController(); controller.abort()
    await expect(client.previewWorkflowSchedule(projectId, input, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchImpl).toHaveBeenCalledTimes(9)
  })
})

describe('first organization setup HTTP contract', () => {
  it('revokes only the exact connection with DELETE, fresh If-Match and no body', async () => {
    const revoked = { ...ownerSummary, state: 'revoked', revision: 8, health: { checked_at: null, code: 'revoked' } }
    const { client, fetchImpl, options } = setup(revoked)
    expect(await client.revokeConnection(projectId, connection.id, 7, { ...options, body: { ignored: true }, method: 'POST' })).toEqual(revoked)
    const [url, request] = fetchImpl.mock.calls[0]
    expect(url).toMatch(new RegExp(`/api/v1/projects/${projectId}/integrations/connections/${connection.id}$`))
    expect(request).toMatchObject({ method: 'DELETE', signal: options.signal, credentials: 'omit', redirect: 'error',
      headers: { Authorization: 'Bearer first', 'If-Match': '7' } })
    expect(request).not.toHaveProperty('body')
    expect(request.headers).not.toHaveProperty('Content-Type')
    await expect(client.revokeConnection(projectId, connection.id, 0, options)).rejects.toMatchObject({ dispatched: false })
    fetchImpl.mockResolvedValueOnce(response({ ...revoked, id: 'different-connection' }))
    await expect(client.revokeConnection(projectId, connection.id, 7, options)).rejects.toMatchObject({ dispatched: true })
    expect(fetchImpl).toHaveBeenCalledTimes(2)
  })
  it('uses normalized IDs, exact refs, revision bodies and safe owner projections through the complete flow', async () => {
    const { client, fetchImpl, options } = setup({ reference: ref, revision: 1, issues: [] })
    const imported = { document: { openapi: '3.1.0', paths: {} }, options: { id: 'orders', title: 'Orders' } }
    await client.importConnector(projectId, imported, options)
    expect(JSON.parse(fetchImpl.mock.calls[0][1].body)).toEqual(imported)
    fetchImpl.mockResolvedValueOnce(response(connector))
    expect((await client.getConnector(projectId, 'orders', options)).draft_definition.operations[0].id).toBe(operation.id)
    await client.publishConnector(projectId, 'orders', { version: 1, expectedRevision: 1, readOperationIds: [operation.id] }, options)
    expect(JSON.parse(fetchImpl.mock.calls[2][1].body)).toEqual({ version: 1, expectedRevision: 1, readOperationIds: [operation.id] })
    fetchImpl.mockResolvedValueOnce(response({ ...connector, state: 'published', definition: { ...connectorDefinition, state: 'published' }, operationReferences: [operationRef] }))
    const published = await client.getConnectorVersion(projectId, 'orders', 1, options)
    expect(published.draft_definition).toBeUndefined()
    fetchImpl.mockResolvedValueOnce(response({ ...ownerSummary, secret: 'must be dropped', credential_refs: ['private'] }))
    const created = await client.createConnection(projectId, { id: connection.id, title: ownerSummary.title, connectorRef: ref, origin: ownerSummary.origin, operationIds: [operation.id] }, options)
    expect(created).toEqual(ownerSummary)
    fetchImpl.mockResolvedValueOnce(response({ ...ownerSummary, revision: 2, credential_purposes: ['access_token'] }))
    await client.setConnectionCredential(projectId, connection.id, { purpose: 'access_token', value: 'transient', expectedRevision: 1 }, options)
    expect(fetchImpl.mock.calls[5][1]).toMatchObject({ method: 'PUT', signal: options.signal })
    fetchImpl.mockResolvedValueOnce(response(ownerSummary))
    await client.getConnectionSummary(projectId, connection.id, options)
    await client.registerDataset(projectId, registration, options)
    expect(JSON.parse(fetchImpl.mock.calls[7][1].body)).toEqual(registration)
    fetchImpl.mockResolvedValueOnce(response({ reference: ref, revision: 2, receipt, status: 'ready' }))
    expect((await client.syncDataset(projectId, ref, options)).receipt).toEqual(receipt)
    expect(fetchImpl.mock.calls[8][1]).toMatchObject({ method: 'POST', body: '{}' })
    fetchImpl.mockResolvedValueOnce(response({ reference: ref, revision: 2, title: 'Orders', fields: registration.definition.fields, lastAttempt: receipt,
      freshness: { source_updated_at: null, synced_at: null, fetched_at: '2026-10-20T00:00:00Z' } }))
    await client.getDataset(projectId, ref, { ...options, revision: 2 })
    expect(fetchImpl.mock.calls[9][0]).toContain('/datasets/orders/versions/1?revision=2')
    expect(fetchImpl.mock.calls.every(([, request]) => request.credentials === 'omit' && request.cache === 'no-store' && request.redirect === 'error')).toBe(true)
  })
  it('rejects invalid and UTF-8 oversized public, credential and mapping inputs before fetch', async () => {
    const { client, fetchImpl, options } = setup()
    await expect(client.importConnector(projectId, { document: { openapi: '3.0.3', description: 'é'.repeat(140000) }, options: { id: 'orders', title: 'Orders' } }, options)).rejects.toThrow('invalid')
    await expect(client.importConnector(projectId, { document: { openapi: '2.0' }, options: { id: 'orders', title: 'Orders' } }, options)).rejects.toThrow('invalid')
    await expect(client.setConnectionCredential(projectId, connection.id, { purpose: 'access_token', value: 'é'.repeat(8193), expectedRevision: 1 }, options)).rejects.toThrow('invalid')
    await expect(client.setConnectionCredential(projectId, connection.id, { purpose: 'refresh_token', value: 'private', expectedRevision: 1 }, options)).rejects.toThrow('invalid')
    await expect(client.registerDataset(projectId, { ...registration, mapping: { schema_version: 1, fields: [{ field_id: 'other', pointer: '/id', conversion: 'identity' }] } }, options)).rejects.toThrow('invalid')
    const fields = Array.from({ length: 100 }, (_, index) => ({ ...registration.definition.fields[0], id: `f${index}` }))
    await expect(client.registerDataset(projectId, { definition: { ...registration.definition, fields, key_fields: ['f0'] },
      mapping: { schema_version: 1, fields: fields.map((field) => ({ field_id: field.id, pointer: `/${'é'.repeat(900)}`, conversion: 'identity' })) } }, options)).rejects.toThrow('invalid')
    expect(() => validateDatasetRegistration({ ...registration, definition: { ...registration.definition, key_fields: [] } })).toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('rejects unbound resources and malformed evidence after a mutation as unknown dispatch', async () => {
    const { client, fetchImpl, options } = setup({ reference: { ...ref, id: 'wrong' }, revision: 1 })
    await expect(client.registerDataset(projectId, registration, options)).rejects.toMatchObject({ dispatched: true })
    fetchImpl.mockResolvedValueOnce(response({ ...ownerSummary, connector_ref: { ...ref, digest: 'b'.repeat(64) } }))
    await expect(client.createConnection(projectId, { id: connection.id, title: ownerSummary.title, connectorRef: ref, origin: ownerSummary.origin, operationIds: [operation.id] }, options)).rejects.toMatchObject({ dispatched: true })
    fetchImpl.mockResolvedValueOnce(response({ reference: ref, revision: 1, status: 'ready', receipt: { ...receipt, row_count: 251 } }))
    await expect(client.syncDataset(projectId, ref, options)).rejects.toMatchObject({ dispatched: true })
    fetchImpl.mockRejectedValueOnce(new Error('provider credential private'))
    await expect(client.setConnectionCredential(projectId, connection.id, { purpose: 'access_token', value: 'private', expectedRevision: 1 }, options)).rejects.toMatchObject({ dispatched: true, message: 'Integrations are unavailable. Please retry.' })
    expect(fetchImpl).toHaveBeenCalledTimes(4)
  })
  it.each([
    { dataset_ref: { ...ref, digest: 'b'.repeat(64) } },
    { actor_id: 'invalid' }, { binding_id: 'invalid' }, { operation_ref: null },
    { finished_at: '2026-10-19T00:00:00Z' }, { source_outcome: 'ok' },
    { failure_code: 'timeout' }, { outcome: 'failure', failure_code: 'timeout', row_count: 0 },
  ])('rejects malformed or inconsistent sync evidence %j', async (patch) => {
    const { client, options } = setup({ reference: ref, revision: 2, receipt: { ...receipt, ...patch }, status: 'ready' })
    await expect(client.syncDataset(projectId, ref, options)).rejects.toMatchObject({ dispatched: true })
  })
  it('accepts exact host operation reference arrays and rejects missing, duplicate and wrong-version references', async () => {
    for (const refs of [[], [operationRef, operationRef], [{ ...operationRef, version: 2 }], { [operation.id]: operationRef }]) {
      const { client, options } = setup({ ...connector, state: 'published',
        definition: { ...connectorDefinition, state: 'published' }, operationReferences: refs })
      await expect(client.getConnectorVersion(projectId, ref.id, 1, options)).rejects.toThrow('invalid')
    }
  })
  it('reads an unsynchronized dataset with null freshness and rejects another dataset receipt', async () => {
    const { client, fetchImpl, options } = setup({ reference: ref, revision: 1, title: 'Orders',
      fields: registration.definition.fields, lastAttempt: null, freshness: null })
    expect(await client.getDataset(projectId, ref, options)).toMatchObject({ lastAttempt: null, freshness: null })
    fetchImpl.mockResolvedValueOnce(response({ reference: ref, revision: 2, title: 'Orders', fields: registration.definition.fields,
      lastAttempt: { ...receipt, dataset_ref: { ...ref, id: 'other' } }, freshness: null }))
    await expect(client.getDatasetVersion(projectId, ref.id, ref.version, options)).rejects.toThrow('invalid')
  })
})
afterEach(() => vi.unstubAllGlobals())
function setup(value = scope) {
  const fetchImpl = vi.fn().mockImplementation(async () => response(value))
  return { client: createIntegrationsClient({ origin: 'https://ops.example', fetchImpl }), fetchImpl,
    options: { signal: new AbortController().signal } }
}

describe('project material import validation detail', () => {
  const input = { ...registration, definition: { ...registration.definition,
    lineage: { kind: 'project_material', material_id: projectId, sha256: 'b'.repeat(64), byte_length: 100 } } }
  it.each([400, 422])('retains only bounded field, absolute row and reason for status %i', async status => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValueOnce(response({ message: 'private response', errors: [
      { field: 'key', row: 12345, reason: 'duplicate key', value: 'private row', record: { secret: true } },
      { field: 'draft', row: 10, reason: 'expected boolean' },
    ] }, { status }))
    const failure = await client.importProjectMaterial(projectId, input, options).catch(error => error)
    expect(failure).toMatchObject({ status, dispatched: true, retryable: false,
      errors: [{ field: 'key', row: 12345, reason: 'duplicate key' }, { field: 'draft', row: 10, reason: 'expected boolean' }] })
    expect(failure.message).toBe('Field key, row 12345: duplicate key Field draft, row 10: expected boolean')
    expect(JSON.stringify(failure)).not.toContain('private')
    expect(JSON.stringify(failure)).not.toContain('secret')
  })
  it.each([
    {}, { errors: [] }, { errors: 'private row' },
    { errors: [{ field: 'key', row: -1, reason: 'duplicate key' }] },
    { errors: [{ field: 'key', row: 1.5, reason: 'duplicate key' }] },
    { errors: [{ field: 'key', row: '1', reason: 'duplicate key' }] },
    { errors: [{ field: '__proto__', row: 1, reason: 'duplicate key' }] },
    { errors: [{ field: 'key', row: 1, reason: 'x'.repeat(161) }] },
    { errors: [{ field: 'key', row: 1, reason: 'unsafe\nreason' }] },
  ])('falls back to generic validation copy for missing or malformed detail %j', async body => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValueOnce(response(body, { status: 400 }))
    await expect(client.importProjectMaterial(projectId, input, options)).rejects.toMatchObject({
      status: 400, message: 'Check the entered values before continuing.', dispatched: true,
    })
  })
  it.each([{ raw: '{broken' }, { type: 'text/html' }, { length: '262145' }, { raw: 'x'.repeat(262145) }])('preserves the generic status when the error body cannot be safely read: %j', async patch => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValueOnce(response({}, { status: 400, ...patch }))
    await expect(client.importProjectMaterial(projectId, input, options)).rejects.toMatchObject({ status: 400, message: 'Check the entered values before continuing.' })
  })
  it('does not render import detail on other endpoints', async () => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValueOnce(response({ errors: [{ field: 'key', row: 0, reason: 'private detail' }] }, { status: 400 }))
    await expect(client.registerDataset(projectId, registration, options)).rejects.toMatchObject({ status: 400, message: 'Check the entered values before continuing.' })
  })
})

describe('multi-operation connector grants', () => {
  it.each([2, 100])('publishes and creates a connection with %i distinct operations', async (count) => {
    const ids = Array.from({ length: count }, (_, index) => `operation-${index}`)
    const { client, fetchImpl, options } = setup({ reference: ref, revision: 2 })
    const publish = { version: 1, expectedRevision: 1, readOperationIds: ids }
    await client.publishConnector(projectId, ref.id, publish, options)
    expect(JSON.parse(fetchImpl.mock.calls[0][1].body)).toEqual(publish)
    fetchImpl.mockResolvedValueOnce(response({ ...ownerSummary, operation_ids: [...ids].reverse() }))
    const create = { id: connection.id, title: ownerSummary.title, connectorRef: ref, origin: ownerSummary.origin, operationIds: ids }
    expect((await client.createConnection(projectId, create, options)).operation_ids).toEqual([...ids].reverse())
    expect(JSON.parse(fetchImpl.mock.calls[1][1].body)).toEqual(create)
  })

  it.each([[], ['read', 'read'], [''], [' '], ['read', 1], Array.from({ length: 101 }, (_, index) => `operation-${index}`)].map((ids) => [ids]))(
    'refuses invalid operation lists before dispatch: %j', async (ids) => {
      const { client, fetchImpl, options } = setup()
      await expect(client.publishConnector(projectId, ref.id,
        { version: 1, expectedRevision: 1, readOperationIds: ids }, options)).rejects.toThrow('invalid')
      await expect(client.createConnection(projectId,
        { id: connection.id, title: ownerSummary.title, connectorRef: ref, origin: ownerSummary.origin, operationIds: ids }, options)).rejects.toThrow('invalid')
      expect(fetchImpl).not.toHaveBeenCalled()
    },
  )

  it('rejects a connection response with different granted operations', async () => {
    const { client, options } = setup({ ...ownerSummary, operation_ids: ['read', 'other'] })
    await expect(client.createConnection(projectId,
      { id: connection.id, title: ownerSummary.title, connectorRef: ref, origin: ownerSummary.origin, operationIds: ['read', 'write'] }, options)).rejects.toThrow('invalid')
  })
})
describe('scoped Vercel authorization HTTP contract', () => {
  const state = 's'.repeat(43)
  const issued = { state, expiresAt: '2026-10-28T12:00:00Z', authorizationUrl: `https://vercel.com/integrations/leaf/new?state=${state}`,
    callbackUri: 'https://studio.example/vercel-callback.html' }
  const input = { expectedRevision: 3, state, code: 'code_123', configurationId: 'icfg_123' }
  const completed = { configurationId: 'icfg_123', integrationId: 'oac_123', userId: 'user_123', teamId: null,
    ownerId: 'user_123', revision: 4, cleanup: 'complete' }
  it.each([null, 'team_123'])('accepts the producer provider owner for team %s independently of Studio ownership', async (teamId) => {
    const value = { ...completed, teamId, ownerId: teamId ?? completed.userId }
    const { client, options } = setup(value)
    expect(await client.completeVercelConnection(projectId, 'vercel-account', input, options)).toEqual(value)
  })
  it('uses authenticated bounded POSTs with the existing project and connection routing', async () => {
    const { client, fetchImpl, options } = setup(issued)
    expect(await client.issueVercelConnection(projectId, 'vercel-account', { expectedRevision: 3 }, options)).toEqual(issued)
    fetchImpl.mockResolvedValueOnce(response(completed))
    expect(await client.completeVercelConnection(projectId, 'vercel-account', input, options)).toEqual(completed)
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual(['attempt', 'complete'].map((part) =>
      `https://ops.example/api/v1/projects/${projectId}/integrations/connections/vercel-account/vercel/${part}`))
    expect(fetchImpl.mock.calls.map(([, request]) => JSON.parse(request.body))).toEqual([{ expectedRevision: 3 }, input])
    for (const [, request] of fetchImpl.mock.calls) expect(request).toMatchObject({ method: 'POST', credentials: 'omit', redirect: 'error',
      cache: 'no-store', signal: options.signal, headers: { Authorization: 'Bearer first' } })
  })
  it.each([{ expectedRevision: 0 }, { ...input, state: 'short' }, { ...input, code: 'x'.repeat(2049) },
    { ...input, configurationId: '../bad' }, { ...input, token: 'secret' }])('rejects malformed completion before dispatch', async (body) => {
    const { client, fetchImpl, options } = setup(completed)
    await expect(client.completeVercelConnection(projectId, 'vercel-account', body, options)).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([{ ...completed, revision: 3 }, { ...completed, configurationId: 'other' }, { ...completed, token: 'secret' },
    { ...completed, teamId: undefined }, { ...completed, ownerId: 'provider-user' },
    { ...completed, ownerId: projectId }, { ...completed, teamId: 'team_123' }])('rejects unsafe completion acknowledgements', async (value) => {
    const { client, options } = setup(value)
    await expect(client.completeVercelConnection(projectId, 'vercel-account', input, options)).rejects.toMatchObject({ dispatched: true })
  })
  it('fails closed on the older issue response', async () => {
    const { client, options } = setup({ state, expiresAt: issued.expiresAt })
    await expect(client.issueVercelConnection(projectId, 'vercel-account', { expectedRevision: 3 }, options)).rejects.toMatchObject({ dispatched: true })
  })
  it.each([
    { authorizationUrl: `https://vercel.com.evil.test/integrations/leaf/new?state=${state}` },
    { authorizationUrl: `http://vercel.com/integrations/leaf/new?state=${state}` },
    { authorizationUrl: `${issued.authorizationUrl}&next=https://evil.test` },
    { authorizationUrl: `${issued.authorizationUrl}&state=${state}` },
    { authorizationUrl: `${issued.authorizationUrl}#fragment` },
    { authorizationUrl: 'https://vercel.com/integrations/leaf/new?state=other' },
    { callbackUri: 'https://other.example/vercel-callback.html' },
    { callbackUri: 'https://studio.example/vercel-callback.html?next=evil' },
    { callbackUri: 'https://studio.example/other' },
  ])('rejects untrusted authorization destinations', (patch) => {
    expect(() => validateVercelDestinations({ ...issued, ...patch }, 'https://studio.example')).toThrow('invalid')
  })
  it('accepts the exact host-issued destinations', () => {
    expect(validateVercelDestinations(issued, 'https://studio.example')).toEqual(issued)
  })
})
describe('Vercel saved preview HTTP contract', () => {
  const permission = { enabled: true, revision: 4, grantRevision: 2, connectorRef: ref,
    account: { ownerId: 'user_123', teamId: null }, destination: { projectId: 'prj_123', accountId: 'user_123', name: 'Saved page' } }
  const input = { runId: projectId, connectionId: 'vercel-account', savedRevision: 17,
    expectedConnectionRevision: 4, expectedGrantRevision: 2 }
  const submitted = { runId: projectId, savedRevision: 17, status: 'submitted', deploymentId: 'dpl_saved', url: null, reason: null }
  it('uses all five scoped methods, current auth, exact bodies, and truthful projections', async () => {
    const { client, fetchImpl, options } = setup(permission)
    expect(await client.getVercelPreviewPermission(projectId, input.connectionId, options)).toEqual(permission)
    authHeaders.mockReturnValue({ Authorization: 'Bearer refreshed' })
    const enable = { expectedConnectionRevision: 3, expectedGrantRevision: 1 }
    expect(await client.enableVercelPreviews(projectId, input.connectionId, enable, options)).toEqual(permission)
    fetchImpl.mockResolvedValueOnce(response(submitted))
    expect(await client.createVercelPreviewRun(projectId, input, options)).toEqual(submitted)
    fetchImpl.mockResolvedValueOnce(response(submitted))
    expect(await client.getVercelPreviewRun(projectId, projectId, 17, options)).toEqual(submitted)
    const ready = { ...submitted, status: 'ready', url: 'https://saved.vercel.app/' }
    fetchImpl.mockResolvedValueOnce(response(ready))
    expect(await client.observeVercelPreviewRun(projectId, projectId, 17, options)).toEqual(ready)
    const root = `https://ops.example/api/v1/projects/${projectId}/integrations`
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([
      `${root}/connections/vercel-account/vercel/preview-permission`, `${root}/connections/vercel-account/vercel/preview-permission`,
      `${root}/vercel-preview-runs`, `${root}/vercel-preview-runs/${projectId}`, `${root}/vercel-preview-runs/${projectId}/observe`,
    ])
    expect(fetchImpl.mock.calls.map(([, request]) => request.method)).toEqual(['GET', 'PUT', 'POST', 'GET', 'POST'])
    expect(fetchImpl.mock.calls.map(([, request]) => request.body && JSON.parse(request.body))).toEqual([undefined, enable, input, undefined, {}])
    for (const [, request] of fetchImpl.mock.calls) expect(request).toMatchObject({ signal: options.signal, credentials: 'omit', redirect: 'error', cache: 'no-store' })
    expect(fetchImpl.mock.calls[4][1].headers.Authorization).toBe('Bearer refreshed')
  })
  it.each([{ runId: projectId.toUpperCase().replace('11111111', 'AAAAAAAA') }, { runId: `${projectId}\n` },
    { savedRevision: 0 }, { savedRevision: Number.MAX_SAFE_INTEGER + 1 }, { expectedConnectionRevision: 2147483648 },
    { expectedGrantRevision: 0 }, { connectionId: '../other' }, { url: 'https://evil.test' }, { teamId: 'team_other' },
    { source: 'bytes' }, { token: 'private' }, { target: 'production' }])('rejects submission input before dispatch: %j', async (patch) => {
    const { client, fetchImpl, options } = setup(submitted)
    await expect(client.createVercelPreviewRun(projectId, { ...input, ...patch }, options)).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([{ extra: true }, { savedRevision: 18 }, { runId: '22222222-2222-4222-8222-222222222222' },
    { deploymentId: 'invalid' }, { deploymentId: `dpl_${'a'.repeat(253)}` }, { status: 'ready', url: null },
    { status: 'ready', deploymentId: null, url: 'https://safe.vercel.app' }, { observation: 'ready' },
    ...['http://safe.vercel.app', 'https://vercel.app', 'https://vercel.app.evil.test', 'https://safe.vercel.app:443',
      'https://user@safe.vercel.app', 'https://safe.vercel.app/path', 'https://safe.vercel.app?x=1',
      'https://safe.vercel.app#', 'https://safe.vercel.app\n', 'https://127.0.0.1', 'https://safe.vercel.app\\evil', 'https://-bad.vercel.app'].map((url) => ({ status: 'ready', url }))])(
    'rejects malformed, foreign, or unsafe run projections: %j', async (patch) => {
      const { client, fetchImpl, options } = setup({ ...submitted, ...patch })
      await expect(client.createVercelPreviewRun(projectId, input, options)).rejects.toMatchObject({ dispatched: true })
      fetchImpl.mockResolvedValueOnce(response({ ...submitted, ...patch }))
      await expect(client.getVercelPreviewRun(projectId, projectId, 17, options)).rejects.toMatchObject({ dispatched: false })
    })
  it.each([{ extra: 'private' }, { revision: 2147483648 }, { grantRevision: Number.MAX_SAFE_INTEGER + 1 },
    { destination: null }, { account: { ownerId: 'foreign', teamId: null } }, { connectorRef: { ...ref, digest: 'bad' } }])(
    'strictly validates preview permission: %j', async (patch) => {
      const { client, options } = setup({ ...permission, ...patch })
      await expect(client.getVercelPreviewPermission(projectId, 'vercel-account', options)).rejects.toMatchObject({ dispatched: false })
      await expect(client.enableVercelPreviews(projectId, 'vercel-account', { expectedConnectionRevision: 3, expectedGrantRevision: 1 }, options))
        .rejects.toMatchObject({ dispatched: true })
    })
  it('requires signals, bounds streamed responses, and retains dispatched uncertainty', async () => {
    const { client, fetchImpl, options } = setup(submitted)
    await expect(client.createVercelPreviewRun(projectId, input)).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
    fetchImpl.mockRejectedValueOnce(new Error('lost'))
    await expect(client.createVercelPreviewRun(projectId, input, options)).rejects.toMatchObject({ dispatched: true })
    fetchImpl.mockResolvedValueOnce(response(null, { raw: ' '.repeat(262145) }))
    await expect(client.getVercelPreviewRun(projectId, projectId, 17, options)).rejects.toMatchObject({ dispatched: false })
    const controller = new AbortController()
    controller.abort()
    await expect(client.observeVercelPreviewRun(projectId, projectId, 17, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchImpl).toHaveBeenCalledTimes(2)
  })
})

describe('Vercel destination HTTP contract', () => {
  const account = { ownerId: 'team_123', teamId: 'team_123' }
  const destination = { projectId: 'prj_123', accountId: account.ownerId, name: '<Jessica & studio>' }
  const list = { revision: 3, account, projects: [{ id: destination.projectId, name: destination.name }], truncated: false }
  const saved = { revision: 4, account, destination }
  it('uses exact authenticated bounded requests, encoded search, and caller cancellation', async () => {
    const { client, fetchImpl, options } = setup(list)
    const search = 'Jessica & + studio'
    expect(await client.listVercelProjects(projectId, 'vercel-account', { expectedRevision: 3, search }, options)).toEqual(list)
    fetchImpl.mockResolvedValueOnce(response(saved))
    expect(await client.selectVercelProject(projectId, 'vercel-account', { expectedRevision: 3, projectId: destination.projectId, search }, options)).toEqual(saved)
    fetchImpl.mockResolvedValueOnce(response({ ...saved, destination: null }))
    expect(await client.getVercelDestination(projectId, 'vercel-account', options)).toEqual({ ...saved, destination: null })
    const root = `https://ops.example/api/v1/projects/${projectId}/integrations/connections/vercel-account/vercel`
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([
      `${root}/projects?${new URLSearchParams({ expectedRevision: '3', search })}`, `${root}/destination`, `${root}/destination`,
    ])
    expect(fetchImpl.mock.calls.map(([, request]) => request.method)).toEqual(['GET', 'PUT', 'GET'])
    expect(JSON.parse(fetchImpl.mock.calls[1][1].body)).toEqual({ expectedRevision: 3, projectId: 'prj_123', search })
    expect(fetchImpl.mock.calls[0][1].body).toBeUndefined()
    expect(fetchImpl.mock.calls[2][1].body).toBeUndefined()
    for (const [, request] of fetchImpl.mock.calls) expect(request).toMatchObject({ signal: options.signal,
      credentials: 'omit', cache: 'no-store', redirect: 'error', headers: { Authorization: 'Bearer first' } })
  })
  it.each([{ expectedRevision: 0 }, { expectedRevision: 2147483648 }, { expectedRevision: 3, search: 'x'.repeat(101) },
    { expectedRevision: 3, search: '\n' }, { expectedRevision: 3, search: '\u0085' }, { expectedRevision: 3, teamId: 'team_123' }])('rejects invalid list input locally', async (input) => {
    const { client, fetchImpl, options } = setup(list)
    await expect(client.listVercelProjects(projectId, 'vercel-account', input, options)).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([{ expectedRevision: 2147483647, projectId: 'prj_123' }, { expectedRevision: 3, projectId: 'prj_123\n' },
    { expectedRevision: 3, projectId: 'x'.repeat(257) }, { expectedRevision: 3, projectId: 'prj_123', name: 'invented' },
    { expectedRevision: 3, projectId: 'prj_123', accountId: 'foreign' }])('rejects invalid mutation input locally', async (input) => {
    const { client, fetchImpl, options } = setup(saved)
    await expect(client.selectVercelProject(projectId, 'vercel-account', input, options)).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([{ ...list, revision: 4 }, { ...list, projects: [...list.projects, ...list.projects] },
    { ...list, projects: Array.from({ length: 21 }, (_, i) => ({ id: `prj_${i}`, name: 'Project' })) },
    { ...list, projects: [{ id: 'prj_123', name: '  ' }] }, { ...list, projects: [{ id: 'prj_123', name: 'x\n' }] },
    { ...list, account: { ownerId: 'foreign', teamId: account.teamId } }, { ...list, extra: 'unsafe' }])('rejects invalid list responses', async (value) => {
    const { client, options } = setup(value)
    await expect(client.listVercelProjects(projectId, 'vercel-account', { expectedRevision: 3 }, options)).rejects.toMatchObject({ dispatched: false })
  })
  it.each([{ ...saved, revision: 3 }, { ...saved, revision: 2147483648 }, { ...saved, destination: null },
    { ...saved, destination: { ...destination, projectId: 'other' } },
    { ...saved, destination: { ...destination, accountId: 'foreign' } }])('rejects unsafe PUT acknowledgements with dispatched metadata', async (value) => {
    const { client, options } = setup(value)
    await expect(client.selectVercelProject(projectId, 'vercel-account', { expectedRevision: 3, projectId: 'prj_123' }, options)).rejects.toMatchObject({ dispatched: true })
  })
  it('accepts maximum read revision and personal identity but rejects inconsistent GET identity', async () => {
    const value = { revision: 2147483647, account: { ownerId: 'user_123', teamId: null }, destination: null }
    const { client, fetchImpl, options } = setup(value)
    expect(await client.getVercelDestination(projectId, 'vercel-account', options)).toEqual(value)
    fetchImpl.mockResolvedValueOnce(response({ ...value, projects: [], truncated: false, destination: undefined }))
    expect((await client.listVercelProjects(projectId, 'vercel-account', { expectedRevision: 2147483647 }, options)).revision).toBe(2147483647)
    fetchImpl.mockResolvedValueOnce(response({ ...saved, destination: { ...destination, accountId: 'foreign' } }))
    await expect(client.getVercelDestination(projectId, 'vercel-account', options)).rejects.toMatchObject({ dispatched: false })
  })
  it('does not dispatch pre-aborted requests and propagates in-flight cancellation', async () => {
    const { client, fetchImpl } = setup(list)
    const controller = new AbortController()
    controller.abort()
    await expect(client.listVercelProjects(projectId, 'vercel-account', { expectedRevision: 3 }, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchImpl).not.toHaveBeenCalled()
    const active = new AbortController()
    fetchImpl.mockImplementationOnce((url, request) => new Promise((resolve, reject) => {
      request.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    }))
    const pending = client.selectVercelProject(projectId, 'vercel-account', { expectedRevision: 3, projectId: 'prj_123' }, { signal: active.signal })
    active.abort()
    await expect(pending).rejects.toMatchObject({ name: 'AbortError', dispatched: true })
  })
})
describe('manual workflow history HTTP contract', () => {
  it('uses a bounded, authenticated, uncached collection GET with the caller signal', async () => {
    const page = { items: [workflow.run], next_cursor: 'page_2' }
    const { client, fetchImpl, options } = setup(page)
    expect(fetchImpl).not.toHaveBeenCalled()
    expect(await client.listManualWorkflowRuns(projectId, options)).toEqual(page)
    expect(fetchImpl.mock.calls[0][0]).toBe(`https://ops.example/api/v1/projects/${projectId}/integrations/manual-workflow-runs?limit=25`)
    authHeaders.mockReturnValue({ Authorization: 'Bearer second' })
    await client.listManualWorkflowRuns(projectId, { ...options, limit: 50, after: 'page_2' })
    expect(fetchImpl.mock.calls[1][0]).toContain('?limit=50&after=page_2')
    expect(fetchImpl.mock.calls[1][1]).toMatchObject({ method: 'GET', signal: options.signal, cache: 'no-store',
      redirect: 'error', credentials: 'omit', headers: { Authorization: 'Bearer second' } })
    expect(fetchImpl.mock.calls[1][1]).not.toHaveProperty('body')
  })
  it.each([{ limit: 0 }, { limit: 51 }, { limit: 1.5 }, { after: '' }, { after: 'bad=' }, { after: 'a\n' },
    { after: 'a'.repeat(1025) }, { after: null }])('rejects invalid history queries before I/O: %j', async (query) => {
    const { client, fetchImpl, options } = setup()
    await expect(client.listManualWorkflowRuns(projectId, { ...options, ...query })).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([
    { records: [], nextCursor: null }, { items: [], next_cursor: null, private: 'secret' },
    { items: [{ ...workflow.run, arguments: { private: true } }], next_cursor: null },
    { items: [workflow.run, workflow.run], next_cursor: null }, { items: Array(51).fill(workflow.run), next_cursor: null },
    { items: [{}], next_cursor: null }, ...['', 'bad=', 'a\n', 'a'.repeat(1025)].map((next_cursor) => ({ items: [], next_cursor })),
  ])('rejects unverified history pages: %j', async (value) => {
    const { client, options } = setup(value)
    await expect(client.listManualWorkflowRuns(projectId, options)).rejects.toMatchObject({ dispatched: false })
  })
  it.each([401, 403, 500])('uses safe HTTP %s errors', async (status) => {
    const fetchImpl = vi.fn().mockResolvedValue(response({ secret: 'private provider detail' }, { status }))
    const client = createIntegrationsClient({ origin: 'https://ops.example', fetchImpl })
    await expect(client.listManualWorkflowRuns(projectId, { signal: new AbortController().signal })).rejects.toMatchObject({ status, dispatched: false })
    expect(noteUnauthorized).toHaveBeenCalled()
  })
  it('rejects oversized responses and aborted or unauthenticated reads', async () => {
    const fetchImpl = vi.fn().mockImplementation(async () => response({}, { raw: ' '.repeat(262145) }))
    const client = createIntegrationsClient({ origin: 'https://ops.example', fetchImpl })
    const controller = new AbortController()
    await expect(client.listManualWorkflowRuns(projectId, { signal: controller.signal })).rejects.toThrow(oversizedResponseMessage)
    controller.abort()
    await expect(client.listManualWorkflowRuns(projectId, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    authHeaders.mockReturnValue({})
    await expect(client.listManualWorkflowRuns(projectId, { signal: new AbortController().signal })).rejects.toMatchObject({ status: 401 })
    expect(fetchImpl).toHaveBeenCalledOnce()
  })
})
describe('manual workflow definition HTTP contract', () => {
  const entry = { connection_id: action.connection_id, connection_title: 'Orders', connector_ref: ref,
    operation_ref: action.operation_ref, title: 'Send', form: action.form }
  it('reads canonical bounded catalog pages only on request', async () => {
    const catalog = { actions: [entry], next_cursor: 'page_2' }
    const { client, fetchImpl, options } = setup(catalog)
    expect(await client.getActionCatalog(projectId, options)).toEqual(catalog)
    expect(fetchImpl.mock.calls[0][0]).toBe(`https://ops.example/api/v1/projects/${projectId}/integrations/action-catalog?limit=25`)
    await client.getActionCatalog(projectId, { ...options, after: 'page_2', limit: 50 })
    expect(fetchImpl.mock.calls[1][0]).toContain('?limit=50&after=page_2')
    expect(fetchImpl.mock.calls[1][1]).toMatchObject({ method: 'GET', credentials: 'omit', cache: 'no-store', signal: options.signal })
  })
  it.each([{ limit: 0 }, { limit: 51 }, { limit: 1.5 }, { after: '' }, { after: 'a=' }, { after: 'a\n' }, { after: 'a'.repeat(1025) }])('rejects catalog parameters before I/O: %j', async (query) => {
    const { client, fetchImpl, options } = setup()
    await expect(client.getActionCatalog(projectId, { ...options, ...query })).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([{ records: [], nextCursor: null }, { actions: [], next_cursor: 'bad=' }, { actions: Array(51).fill(entry), next_cursor: null },
    { actions: [{ ...entry, operation_ref: {} }], next_cursor: null }])('rejects malformed catalog: %j', async (value) => {
    const { client, options } = setup(value)
    await expect(client.getActionCatalog(projectId, options)).rejects.toMatchObject({ dispatched: false })
  })
  it('registers a plain definition and accepts only its plain immutable reference', async () => {
    const { client, fetchImpl, options } = setup(ref)
    expect(await client.registerManualWorkflow(projectId, workflow.definition, options)).toEqual(ref)
    expect(fetchImpl.mock.calls[0]).toEqual([`https://ops.example/api/v1/projects/${projectId}/integrations/manual-workflows`,
      expect.objectContaining({ method: 'POST', body: JSON.stringify(workflow.definition), signal: options.signal, credentials: 'omit', redirect: 'error' })])
  })
  it.each([{ reference: ref }, { ...ref, id: 'other' }, { ...ref, version: 2 }, { ...ref, digest: 'invalid' }])('marks invalid dispatched registration responses ambiguous: %j', async (value) => {
    const { client, options } = setup(value)
    await expect(client.registerManualWorkflow(projectId, workflow.definition, options)).rejects.toMatchObject({ dispatched: true })
  })
  it('bounds UTF-8 bytes before registration even when character counts fit', async () => {
    const { client, fetchImpl, options } = setup(ref)
    const input = { ...workflow.definition, steps: [{ ...workflow.definition.steps[0], arguments:
      Object.fromEntries(Array.from({ length: 9 }, (_, index) => [`field_${index}`, 'é'.repeat(4096)])) }] }
    expect(JSON.stringify(input).length).toBeLessThan(65536)
    expect(new TextEncoder().encode(JSON.stringify(input)).length).toBeGreaterThan(65536)
    await expect(client.registerManualWorkflow(projectId, input, options)).rejects.toMatchObject({ dispatched: false })
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('rejects duplicate step IDs and unsafe versions before registration', async () => {
    const { client, fetchImpl, options } = setup(ref)
    for (const input of [{ ...workflow.definition, version: Number.MAX_SAFE_INTEGER + 1 },
      { ...workflow.definition, steps: [workflow.definition.steps[0], workflow.definition.steps[0]] }]) {
      await expect(client.registerManualWorkflow(projectId, input, options)).rejects.toMatchObject({ dispatched: false })
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })
})
describe('manual workflow start HTTP contract', () => {
  const input = { schema_version: 1, workflow_ref: ref, idempotency_key: projectId,
    step_grants: [{ step_id: 'send', expected_grant_revision: 7 }] }
  it('loads only an exact definition and submits canonical identical bodies with private transport', async () => {
    const { client, fetchImpl, options } = setup(workflow.definition)
    expect(await client.getManualWorkflowDefinition(projectId, ref, options)).toEqual(workflow.definition)
    expect(fetchImpl.mock.calls[0]).toEqual([
      `https://ops.example/api/v1/projects/${projectId}/integrations/manual-workflows/orders/versions/1?digest=${ref.digest}`,
      expect.objectContaining({ method: 'GET', signal: options.signal, cache: 'no-store', credentials: 'omit', redirect: 'error', headers: expect.objectContaining({ Authorization: 'Bearer first' }) }),
    ])
    fetchImpl.mockImplementation(async () => response({ status: 'admitted', run: workflow.run, replayed: false }))
    await client.submitManualWorkflow(projectId, input, options)
    await client.submitManualWorkflow(projectId, input, options)
    expect(fetchImpl.mock.calls[1][0]).toBe(`https://ops.example/api/v1/projects/${projectId}/integrations/manual-workflow-runs`)
    expect(fetchImpl.mock.calls[1][1]).toMatchObject({ method: 'POST', signal: options.signal, credentials: 'omit', redirect: 'error', cache: 'no-store', body: JSON.stringify(input) })
    expect(fetchImpl.mock.calls[2][1].body).toBe(fetchImpl.mock.calls[1][1].body)
  })
  it.each([{ arguments: {} }, { authority: {} }, { children: [] }, { step_grants: [{ step_id: 'send', expected_grant_revision: 0 }] }])('rejects invalid submissions before fetch: %j', async (patch) => {
    const { client, fetchImpl, options } = setup()
    await expect(client.submitManualWorkflow(projectId, { ...input, ...patch }, options)).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([{ id: '../bad' }, { version: 0 }, { digest: 'bad' }])('rejects invalid references before fetch: %j', async (patch) => {
    const { client, fetchImpl, options } = setup()
    await expect(client.getManualWorkflowDefinition(projectId, { ...ref, ...patch }, options)).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([{ id: 'another' }, { version: 2 }, { credentials: 'private' }])('binds strict definition identity: %j', async (patch) => {
    const { client, options } = setup({ ...workflow.definition, ...patch })
    await expect(client.getManualWorkflowDefinition(projectId, ref, options)).rejects.toThrow('invalid')
  })
  it('marks admitted reference mismatches as dispatched and preserves conflict privacy', async () => {
    const { client, fetchImpl, options } = setup({ status: 'admitted', run: { ...workflow.run, workflow_ref: { ...ref, digest: 'd'.repeat(64) } }, replayed: false })
    await expect(client.submitManualWorkflow(projectId, input, options)).rejects.toMatchObject({ dispatched: true })
    fetchImpl.mockImplementation(async () => response({ status: 'refused', code: 'idempotency_conflict' }))
    expect(await client.submitManualWorkflow(projectId, input, options)).toEqual({ status: 'refused', code: 'idempotency_conflict' })
    fetchImpl.mockImplementation(async () => response({ status: 'refused', code: 'idempotency_conflict', run_id: projectId }))
    await expect(client.submitManualWorkflow(projectId, input, options)).rejects.toThrow('invalid')
  })
  it('never retries lost submissions or dispatches an aborted intent', async () => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockRejectedValue(new Error('private'))
    await expect(client.submitManualWorkflow(projectId, input, options)).rejects.toMatchObject({ dispatched: true })
    const controller = new AbortController()
    controller.abort()
    await expect(client.submitManualWorkflow(projectId, input, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchImpl).toHaveBeenCalledOnce()
  })
})

describe('V2 workflow cancellation HTTP contract', () => {
  const v2 = { ...workflow, run: { ...workflow.run, schema_version: 2 } }
  const request = { schema_version: 1, run_id: projectId, expected_revision: workflow.run.revision }
  const cancelled = { status: 'recorded', snapshot: { ...v2, run: { ...v2.run,
    revision: workflow.run.revision + 1, state: 'cancelled', requested_at: workflow.run.updated_at } } }
  it('uses only the explicit V2 routes, canonical bodies, current bearer and caller signal', async () => {
    const { client, fetchImpl, options } = setup({ items: [v2.run], next_cursor: null })
    await client.listManualWorkflowRunsV2(projectId, { ...options, limit: 50, after: 'page_2' })
    fetchImpl.mockResolvedValueOnce(response(v2))
    expect(await client.getManualWorkflowRunV2(projectId, projectId, options)).toEqual(v2)
    fetchImpl.mockResolvedValueOnce(response(cancelled))
    expect(await client.cancelManualWorkflowRun(projectId, projectId, request, options)).toEqual(cancelled)
    fetchImpl.mockResolvedValueOnce(response({ run, receipts: [] }))
    await client.reconcileManualWorkflowStepV2(projectId, projectId, 'send', {}, options)
    const base = `https://ops.example/api/v1/projects/${projectId}/integrations/manual-workflow-runs-v2`
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([
      `${base}?limit=50&after=page_2`, `${base}/${projectId}`, `${base}/${projectId}/cancel`, `${base}/${projectId}/steps/send/reconcile`,
    ])
    expect(JSON.parse(fetchImpl.mock.calls[2][1].body)).toEqual(request)
    expect(fetchImpl.mock.calls[3][1].body).toBe('{}')
    for (const [, optionsSent] of fetchImpl.mock.calls) {
      expect(optionsSent).toMatchObject({ signal: options.signal, credentials: 'omit', redirect: 'error', cache: 'no-store',
        headers: { Authorization: 'Bearer first' } })
      expect(optionsSent.headers).not.toHaveProperty('If-Match')
    }
  })
  it.each([{ limit: 0 }, { limit: 51 }, { limit: 1.5 }, { after: '' }, { after: 'bad=' }, { after: null }])('rejects invalid V2 queries: %j', async (query) => {
    const { client, fetchImpl, options } = setup()
    await expect(client.listManualWorkflowRunsV2(projectId, { ...options, ...query })).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([
    { items: [workflow.run], next_cursor: null }, { items: [v2.run, v2.run], next_cursor: null },
    { items: [], next_cursor: null, extra: true }, { items: [{ ...v2.run, state: 'cancelled' }], next_cursor: null },
  ])('rejects noncanonical V2 history: %j', async (value) => {
    const { client, options } = setup(value)
    await expect(client.listManualWorkflowRunsV2(projectId, options)).rejects.toThrow('invalid')
  })
  it.each([{ expected_revision: 0 }, { schema_version: 2 }, { run_id: '22222222-2222-4222-8222-222222222222' }, { extra: true }])('rejects unbound cancellation intent before transport: %j', async (patch) => {
    const { client, fetchImpl, options } = setup(cancelled)
    await expect(client.cancelManualWorkflowRun(projectId, projectId, { ...request, ...patch }, options)).rejects.toThrow('invalid')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('retains safe dispatch ambiguity without retrying lost or regressive cancellation responses', async () => {
    const { client, fetchImpl, options } = setup(cancelled)
    fetchImpl.mockRejectedValueOnce(new Error('private provider text'))
    await expect(client.cancelManualWorkflowRun(projectId, projectId, request, options)).rejects.toMatchObject({ dispatched: true })
    expect(fetchImpl).toHaveBeenCalledOnce()
    await expect(client.cancelManualWorkflowRun(projectId, projectId, { ...request, expected_revision: 10 }, options)).rejects.toMatchObject({ dispatched: true })
    fetchImpl.mockResolvedValueOnce(response({ ...cancelled, snapshot: workflow }))
    await expect(client.cancelManualWorkflowRun(projectId, projectId, request, options)).rejects.toMatchObject({ dispatched: true })
  })
})

describe('existing manual workflow HTTP contract', () => {
  it('uses exact canonical GET, explicit resume and persisted-step reconcile with current bearer and empty bodies', async () => {
    const { client, fetchImpl, options } = setup(workflow)
    expect(await client.getManualWorkflowRun(projectId, projectId, options)).toEqual(workflow)
    authHeaders.mockReturnValue({ Authorization: 'Bearer second' })
    expect(await client.resumeManualWorkflowRun(projectId, projectId, {}, options)).toEqual(workflow)
    fetchImpl.mockResolvedValueOnce(response({ run, receipts: [] }))
    expect(await client.reconcileManualWorkflowStep(projectId, projectId, 'send', {}, options)).toEqual({ run, receipts: [] })
    const base = `https://ops.example/api/v1/projects/${projectId}/integrations/manual-workflow-runs/${projectId}`
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([base, `${base}/resume`, `${base}/steps/send/reconcile`])
    expect(fetchImpl.mock.calls[0][1]).toMatchObject({ method: 'GET', headers: { Authorization: 'Bearer first' } })
    expect(fetchImpl.mock.calls[0][1].body).toBeUndefined()
    for (const [, request] of fetchImpl.mock.calls.slice(1)) expect(request).toMatchObject({ method: 'POST', body: '{}', headers: { Authorization: 'Bearer second' } })
    for (const [, request] of fetchImpl.mock.calls) expect(request).toMatchObject({ credentials: 'omit', cache: 'no-store', redirect: 'error', signal: options.signal })
  })
  it('rejects invalid run/step identities and all caller authority or child fields before transport', async () => {
    const { client, fetchImpl, options } = setup()
    for (const id of ['', '../run', `${projectId}\n`]) {
      await expect(client.getManualWorkflowRun(projectId, id, options)).rejects.toThrow('invalid')
      await expect(client.resumeManualWorkflowRun(projectId, id, {}, options)).rejects.toThrow('invalid')
      await expect(client.reconcileManualWorkflowStep(projectId, id, 'send', {}, options)).rejects.toThrow('invalid')
    }
    for (const step of ['../send', '', 'send\n', 'x'.repeat(129)]) await expect(client.reconcileManualWorkflowStep(projectId, projectId, step, {}, options)).rejects.toThrow('invalid')
    for (const body of [undefined, null, { child_run_id: projectId }, { authority_binding_digest: 'c'.repeat(64) }]) {
      await expect(client.resumeManualWorkflowRun(projectId, projectId, body, options)).rejects.toThrow('invalid')
      await expect(client.reconcileManualWorkflowStep(projectId, projectId, 'send', body, options)).rejects.toThrow('invalid')
    }
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each(['get', 'resume', 'reconcile'])('bounds and parses every %s response without leaking response details', async (operation) => {
    const { client, fetchImpl, options } = setup()
    const call = () => operation === 'get' ? client.getManualWorkflowRun(projectId, projectId, options) : operation === 'resume'
      ? client.resumeManualWorkflowRun(projectId, projectId, {}, options) : client.reconcileManualWorkflowStep(projectId, projectId, 'send', {}, options)
    for (const [result, message] of [[response({ secret: 'private' }), invalidResponseMessage], [response(null, { raw: '{' }), invalidResponseMessage],
      [response(null, { raw: 'x'.repeat(262145) }), oversizedResponseMessage], [response(null, { length: '262145' }), oversizedResponseMessage],
      [response(workflow, { type: 'text/html' }), invalidResponseMessage]]) {
      fetchImpl.mockResolvedValueOnce(result)
      await expect(call()).rejects.toMatchObject({ message, dispatched: operation !== 'get' })
    }
    for (const status of [401, 403, 409, 500]) {
      fetchImpl.mockResolvedValueOnce(response({ secret: 'private' }, { status }))
      await expect(call()).rejects.toMatchObject({ status, dispatched: operation !== 'get' })
    }
  })
  it.each(['get', 'resume'])('rejects canonical but different requested run on %s', async (operation) => {
    const { client, options } = setup(workflow)
    const different = '22222222-2222-4222-8222-222222222222'
    await expect(operation === 'get' ? client.getManualWorkflowRun(projectId, different, options) :
      client.resumeManualWorkflowRun(projectId, different, {}, options)).rejects.toMatchObject({ dispatched: operation !== 'get' })
  })
})
describe('fixed integration destination and bounded authenticated transport', () => {
  it.each([undefined, '', 'http://ops.example', 'https://ops.example/', 'https://user@ops.example', 'https://ops.example/path', 'https://ops.example?q=1', 'https://ops.example#x', 'https://ops.example\\evil'])('rejects origin %s', async (origin) => {
    expect(integrationOrigin(origin)).toBeNull()
    const fetchImpl = vi.fn()
    const client = createIntegrationsClient({ origin: origin ?? '', fetchImpl })
    await expect(client.getScope(projectId, { signal: new AbortController().signal })).rejects.toThrow(/not set up/)
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it('uses only the deployment origin, caller signal, and fresh bearer on each request', async () => {
    const { client, fetchImpl, options } = setup()
    await client.getScope(projectId, options)
    authHeaders.mockReturnValue({ Authorization: 'Bearer rotated' })
    await client.getScope(projectId, options)
    expect(fetchImpl.mock.calls[0][0]).toBe(`https://ops.example/api/v1/projects/${projectId}/scope`)
    expect(fetchImpl.mock.calls[0][1]).toMatchObject({ signal: options.signal, credentials: 'omit', redirect: 'error', cache: 'no-store', headers: { Authorization: 'Bearer first' } })
    expect(fetchImpl.mock.calls[1][1].headers.Authorization).toBe('Bearer rotated')
    authHeaders.mockReturnValue({})
    await expect(client.getScope(projectId, options)).rejects.toMatchObject({ status: 401 })
    expect(fetchImpl).toHaveBeenCalledTimes(2)
  })
  it.each([{ ...scope, projectId: '22222222-2222-4222-8222-222222222222' }, { ...scope, projectRole: 'admin' }, { ...scope, bindingId: null }])('rejects unverified scope fields', async (value) => {
    const { client, options } = setup(value)
    await expect(client.getScope(projectId, options)).rejects.toThrow('invalid')
  })
  it.each([[{ type: 'text/html' }, invalidResponseMessage], [{ raw: 'secret not json' }, invalidResponseMessage],
    [{ raw: 'x'.repeat(262145) }, oversizedResponseMessage], [{ length: '262145' }, oversizedResponseMessage]])('bounds and validates JSON without reflecting bodies', async (settings, message) => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValue(response(scope, settings))
    await expect(client.getScope(projectId, options)).rejects.toThrow(message)
  })
  it('keeps service 401 nonfatal and errors sanitized', async () => {
    const { client, fetchImpl, options } = setup()
    const unauthorized = response(null, { status: 401, raw: 'bearer-secret' })
    fetchImpl.mockResolvedValue(unauthorized)
    await expect(client.getScope(projectId, options)).rejects.toMatchObject({ status: 401 })
    expect(noteUnauthorized).toHaveBeenCalledWith(unauthorized, 'integrations', 'Bearer first', { fatal: false })
    fetchImpl.mockRejectedValue(new Error('https://secret.example/token'))
    await expect(client.getScope(projectId, options)).rejects.toThrow('Integrations are unavailable. Please retry.')
  })
  it('uses finite dataset, pagination, create, and revision-aware update routes', async () => {
    const { client, fetchImpl, options } = setup({ records: [], nextCursor: null })
    await client.listDatasets(projectId, { ...options, after: 'opaque&cursor' })
    expect(fetchImpl.mock.calls[0][0]).toContain('/integrations/datasets?limit=25&after=opaque%26cursor')
    await client.listElements(projectId, options)
    expect(fetchImpl.mock.calls[1][0]).toContain('/integrations/elements?limit=25')
    fetchImpl.mockImplementation(async () => response({ element, revision: 2 }))
    await client.saveElement(projectId, element, options)
    expect(fetchImpl.mock.calls[2][1].method).toBe('POST')
    expect(JSON.parse(fetchImpl.mock.calls[2][1].body)).toEqual(element)
    await client.saveElement(projectId, element, { ...options, expectedRevision: 1 })
    expect(fetchImpl.mock.calls[3][1]).toMatchObject({ method: 'PUT', headers: { 'If-Match': '1' } })
    expect(fetchImpl.mock.calls[3][0]).toContain('/elements/orders-table')
    fetchImpl.mockImplementation(async () => response({ element, revision: 1 }))
    await client.getElement(projectId, element.id, { ...options, revision: 1 })
    expect(fetchImpl.mock.calls[4][0]).toContain('/elements/orders-table?revision=1')
    await expect(client.getElement(projectId, '../escape', options)).rejects.toThrow('invalid')
    await expect(client.listDatasets(projectId, { ...options, limit: 101 })).rejects.toThrow('invalid')
  })
  it('validates query and exact returned reference', async () => {
    const read = { schema_version: 1, dataset_ref: ref, fields: [{ id: 'count', label: 'Count', type: { kind: 'count' }, nullable: false, sensitivity: 'public' }],
      rows: [], next_cursor: null, status: 'empty', freshness: { source_updated_at: null, synced_at: null, fetched_at: '2026-10-20T00:00:00Z' } }
    const { client, fetchImpl, options } = setup(read)
    await client.queryDataset(projectId, ref, element.query, options)
    expect(fetchImpl.mock.calls[0][0]).toContain('/datasets/orders/versions/1/query')
    expect(JSON.parse(fetchImpl.mock.calls[0][1].body)).toEqual(element.query)
    fetchImpl.mockImplementation(async () => response({ ...read, dataset_ref: { ...ref, digest: 'b'.repeat(64) } }))
    await expect(client.queryDataset(projectId, ref, element.query, options)).rejects.toThrow('invalid')
    await expect(client.queryDataset(projectId, ref, { ...element.query, execute: true }, options)).rejects.toThrow('invalid')
  })
  it('uses the same strict saved recipe service for actions and datasets', async () => {
    const { client, fetchImpl, options } = setup({ records: [{ element, revision: 1 }, { element: action, revision: 2 }], nextCursor: null })
    expect((await client.listElements(projectId, options)).records).toHaveLength(2)
    fetchImpl.mockImplementation(async () => response({ element: action, revision: 2 }))
    await client.saveElement(projectId, action, options)
    await client.saveElement(projectId, action, { ...options, expectedRevision: 1 })
    expect(JSON.parse(fetchImpl.mock.calls[1][1].body)).toEqual(action)
    await client.getElement(projectId, action.id, { ...options, revision: 2 })
    await expect(client.getElement(projectId, action.id, { ...options, revision: 1 })).rejects.toThrow('invalid')
    await expect(client.getElement(projectId, element.id, options)).rejects.toThrow('invalid')
    await expect(client.saveElement(projectId, { ...action, execute: true }, options)).rejects.toThrow('invalid')
  })
  it('parses only safe connection controls, binds IDs, and preserves the signal', async () => {
    const { client, fetchImpl, options } = setup({ ...connection, title: 'Orders', cleanup: null, credential_purposes: ['api_key'] })
    expect(await client.getConnection(projectId, connection.id, options)).toEqual(connection)
    expect(fetchImpl.mock.calls[0][0]).toContain('/integrations/connections/orders-connection')
    expect(fetchImpl.mock.calls[0][1].signal).toBe(options.signal)
    fetchImpl.mockImplementation(async () => response({ ...connection, id: 'another' }))
    await expect(client.getConnection(projectId, connection.id, options)).rejects.toThrow('invalid')
    await expect(client.getConnection(projectId, '../escape', options)).rejects.toThrow('invalid')
  })
  it('serializes the identical key and arguments only on explicit submission calls; status is GET', async () => {
    const { client, fetchImpl, options } = setup({ status: 'admitted', run, replayed: false })
    await client.submitAction(projectId, Object.freeze(submission), options)
    await client.submitAction(projectId, submission, options)
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expect(fetchImpl.mock.calls[0][0]).toContain('/integrations/actions')
    expect(fetchImpl.mock.calls[0][1].method).toBe('POST')
    expect(JSON.parse(fetchImpl.mock.calls[0][1].body)).toEqual(submission)
    expect(fetchImpl.mock.calls[1][1].body).toBe(fetchImpl.mock.calls[0][1].body)
    fetchImpl.mockImplementation(async () => response({ run, receipts: [] }))
    await client.getAction(projectId, run.run_id, options)
    expect(fetchImpl.mock.calls[2][0]).toContain(`/integrations/actions/${run.run_id}`)
    expect(fetchImpl.mock.calls[2][1]).toMatchObject({ method: 'GET', signal: options.signal })
    expect(fetchImpl.mock.calls[2][1].body).toBeUndefined()
    await expect(client.getAction(projectId, '22222222-2222-4222-8222-222222222222', options)).rejects.toThrow('invalid')
  })
  it('reconciles only the existing run with an empty authenticated POST and caller signal', async () => {
    const snapshot = { run, receipts: [] }
    const { client, fetchImpl, options } = setup(snapshot)
    expect(await client.reconcileAction(projectId, run.run_id, options)).toEqual(snapshot)
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    expect(fetchImpl).toHaveBeenCalledWith(`https://ops.example/api/v1/projects/${projectId}/integrations/actions/${run.run_id}/reconcile`, {
      method: 'POST', signal: options.signal, credentials: 'omit', redirect: 'error', cache: 'no-store',
      headers: { Authorization: 'Bearer first', Accept: 'application/json', 'Content-Type': 'application/json' }, body: '{}',
    })
  })
  it.each(['../escape', '', `${projectId}\n`, 'not-a-uuid'])('refuses invalid reconciliation run IDs before dispatch: %j', async (runId) => {
    const { client, fetchImpl, options } = setup()
    await expect(client.reconcileAction(projectId, runId, options)).rejects.toThrow('The integration response or request was invalid.')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
  it.each([
    { run: { ...run, run_id: '22222222-2222-4222-8222-222222222222' }, receipts: [] },
    { run: { ...run, secret: 'private' }, receipts: [] },
    { run, receipts: [], secret: 'private' },
    { run: { ...run, state: 'succeeded', effect_outcome: 'applied' }, receipts: [] },
  ])('rejects malformed or cross-run reconciliation snapshots: %j', async (snapshot) => {
    const { client, fetchImpl, options } = setup(snapshot)
    await expect(client.reconcileAction(projectId, run.run_id, options)).rejects.toThrow('The integration response or request was invalid.')
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it.each([403, 404, 503])('sanitizes reconciliation HTTP %s failures without retrying', async (status) => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockResolvedValue(response({ secret: 'private provider payload' }, { status }))
    await expect(client.reconcileAction(projectId, run.run_id, options)).rejects.toMatchObject({ status,
      message: status === 403 ? 'You do not have permission to save or run this integration. Ask a project owner for access.' : status === 404 ?
        'This integration could not be found. Check your selection before continuing.' : 'The service is temporarily unavailable. Try again shortly.' })
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it('sanitizes reconciliation transport failures and refuses canceled or unauthenticated dispatch', async () => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockRejectedValue(new Error('private provider payload'))
    await expect(client.reconcileAction(projectId, run.run_id, options)).rejects.toThrow('Integrations are unavailable. Please retry.')
    const controller = new AbortController()
    controller.abort()
    await expect(client.reconcileAction(projectId, run.run_id, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    authHeaders.mockReturnValue({})
    await expect(client.reconcileAction(projectId, run.run_id, options)).rejects.toMatchObject({ status: 401 })
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it.each([
    { ...run, connection_id: 'another' }, { ...run, connector_ref: { ...ref, version: 2 } },
    { ...run, operation_ref: ref }, { ...run, grant_revision: 8 }, { ...run, secret: 'do not display' },
    { ...run, state: 'succeeded' },
  ])('rejects malformed or unbound action results without leaking the payload', async (value) => {
    const { client, fetchImpl, options } = setup({ status: 'admitted', run: value, replayed: false })
    await expect(client.submitAction(projectId, submission, options)).rejects.toThrow('The integration response or request was invalid.')
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it('does not retry failed action writes or dispatch an aborted caller', async () => {
    const { client, fetchImpl, options } = setup()
    fetchImpl.mockRejectedValue(new Error('private provider payload'))
    await expect(client.submitAction(projectId, submission, options)).rejects.toThrow('Integrations are unavailable. Please retry.')
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    const controller = new AbortController()
    controller.abort()
    await expect(client.submitAction(projectId, submission, { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })
  it.each([
    { run: { ...run, extra: 'private' }, receipts: [] },
    { run, receipts: [], extra: 'private' },
    { run: { ...run, state: 'succeeded', effect_outcome: 'applied' }, receipts: [] },
  ])('rejects noncanonical status evidence %j', async (snapshot) => {
    const { client, options } = setup(snapshot)
    await expect(client.getAction(projectId, run.run_id, options)).rejects.toThrow('The integration response or request was invalid.')
  })
})
