// @vitest-environment-options {"url":"https://studio.example.test/"}
import React from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { readActiveScope } from '../auth/activeScope.js'
import { createIntegration, listIntegrations } from '../api.js'
import useWorkspaceIntegrations from '../useWorkspaceIntegrations.js'
import IntegrationsPanel from './IntegrationsPanel.jsx'
import IntegrationApprovalCard, { JobIntegrationApproval } from './IntegrationApprovalCard.jsx'

const row = {
  id: '11111111-2222-4333-8444-555555555555', slug: 'erp', label: 'Solar ERP', kind: 'rest_api',
  auth_type: 'api_key', host: 'erp.example.com', last4: '1234', state: 'connected', error_code: null,
  tool_count: 0, tools: [], require_approval_for_reads: false, last_used_at: null,
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
}
const pending = () => ({
  approval_id: 'approval-1', argument_digest: 'a'.repeat(64), effect: 'external_write',
  integration: { slug: 'erp', label: 'Solar ERP' }, tool_id: 'send-bom', arguments: { sku: 42 },
  expires_at: new Date(Date.now() + 60000).toISOString(),
})
const completed = { status: 'completed', receipt_id: 'b'.repeat(64), data: { ignored: 'private-result' } }
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status })
const list = (...integrations) => reply({ integrations, limit: 25 })
const deferred = () => {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}
const signIn = sub => {
  localStorage.setItem('leaf.jwt', 'header.' + btoa(JSON.stringify({ sub, org_id: 'workspace' })) + '.signature')
  return { enabled: true, entitled: true, workspace: 'workspace', account: readActiveScope(), onClose: vi.fn() }
}
const change = (label, value) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const click = name => fireEvent.click(screen.getByRole('button', { name }))
const writes = () => fetch.mock.calls.filter(([, init]) => init.method !== 'GET')
let scope
beforeEach(() => {
  scope = signIn('owner')
  vi.stubGlobal('fetch', vi.fn(async path => path.endsWith('mcp-servers') ? reply({ servers: [], tenant_id: 'workspace' }) : list(row)))
})
afterEach(() => {
  cleanup()
  localStorage.clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

async function addForm() {
  const panel = render(<IntegrationsPanel {...scope} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Add integration' }))
  change('Label', 'Module DB')
  change('Base URL', 'https://modules.example.com')
  change('Tool ID', 'get-module')
  change('Path', '/modules/{sku}')
  change('Description', 'Module lookup')
  return panel
}

it('clears the password before settlement and drops reflected error material across rerenders', async () => {
  const panel = await addForm()
  const request = deferred()
  fetch.mockReturnValueOnce(request.promise)
  const secret = 'synthetic-1234'
  const input = screen.getByLabelText('Secret')
  change('Secret', secret)
  click('Save integration')
  expect(input.value).toBe('')
  expect(writes()).toHaveLength(1)
  const init = writes()[0][1]
  expect(init).toMatchObject({ redirect: 'error', cache: 'no-store' })
  expect(JSON.parse(init.body).auth).toEqual({ secret, type: 'api_key', header_name: 'X-API-Key' })
  request.resolve(reply({ detail: secret }, 422))
  await screen.findByRole('alert')
  panel.rerender(<IntegrationsPanel {...scope} />)
  expect(document.body.innerHTML.includes(secret)).toBe(false)
  expect(input.value).toBe('')
  click('Save integration')
  expect(writes()).toHaveLength(1)
  click('Cancel')
  click('Add integration')
  expect(screen.getByLabelText('Secret').value).toBe('')
})

it('limits connector kinds and discards credentials on connector and auth changes', async () => {
  await addForm()
  expect(Array.from(screen.getByLabelText('Connector').options, o => o.value)).toEqual(['rest_api', 'mcp_remote'])
  change('Secret', 'synthetic')
  change('Connector', 'mcp_remote')
  expect(screen.queryByLabelText('Secret')).toBeNull()
  change('Authentication', 'bearer')
  expect(screen.getByLabelText('Secret').value).toBe('')
  change('Secret', 'synthetic')
  change('Authentication', 'none')
  change('Server URL', 'https://cad.example.com/mcp')
  fetch.mockResolvedValueOnce(reply({}, 422))
  click('Save integration')
  expect(JSON.parse(writes()[0][1].body).auth).toEqual({ type: 'none' })
  await screen.findByRole('alert')
})

it('refuses unsafe targets, invalid tool identifiers and oversized requests before fetch', async () => {
  await addForm()
  for (const [field, invalid, valid] of [['Base URL', 'http://cad.test', 'https://cad.test'],
    ['Tool ID', 'catalog', 'modules'], ['Slug', 'a--b', 'erp'], ['Path', '//other.test', '/bom']]) {
    change(field, invalid)
    change('Secret', 'synthetic')
    click('Save integration')
    change(field, valid)
  }
  await expect(createIntegration({ label: 'ERP', kind: 'rest_api', base_url: 'https://cad.test', auth: { type: 'none' },
    endpoints: Array(21).fill({}) })).rejects.toThrow()
  await expect(createIntegration({ label: 'ERP', kind: 'mcp_remote', url: 'https://cad.test',
    auth: { type: 'bearer', secret: 'x'.repeat(65536) } })).rejects.toThrow()
  expect(writes()).toHaveLength(0)
})

it('rejects excess rows and oversized response streams', async () => {
  fetch.mockResolvedValueOnce(list(...Array(26).fill(row)))
  await expect(listIntegrations()).rejects.toThrow()
  fetch.mockResolvedValueOnce(new Response(' '.repeat(3145729) + JSON.stringify({ integrations: [], limit: 25 })))
  await expect(listIntegrations()).rejects.toThrow()
})

it('refuses a reflected credential even in an otherwise successful projection', async () => {
  const secret = 'synthetic-credential'
  fetch.mockResolvedValueOnce(reply({ ...row, label: secret, kind: 'mcp_remote', auth_type: 'bearer' }, 201))
  const failure = await createIntegration({ label: 'Solar', kind: 'mcp_remote', url: 'https://cad.test',
    auth: { type: 'bearer', secret } }).catch(error => error)
  expect(failure).toBeInstanceOf(Error)
  expect(String(failure).includes(secret)).toBe(false)
})

it('cannot use owner proof from another workspace', async () => {
  fetch.mockResolvedValueOnce(list(row)).mockResolvedValueOnce(reply({ servers: [], tenant_id: 'other' }))
  const { result } = renderHook(() => useWorkspaceIntegrations(scope))
  await waitFor(() => expect(result.current.loaded).toBe(true))
  await result.current.remove(row.id)
  expect(writes()).toHaveLength(0)
})

it('drops OAuth navigation after account changes and refuses embedded credentials', async () => {
  const { result } = renderHook(() => useWorkspaceIntegrations(scope))
  await waitFor(() => expect(result.current.owner).toBe(true))
  fetch.mockResolvedValueOnce(reply({ authorize_url: 'https://user:pass@cad.example.com/' }))
  await act(async () => { expect(await result.current.connect(row.id)).toBeNull() })
  const slow = deferred()
  fetch.mockReturnValueOnce(slow.promise)
  await act(async () => {
    const connection = result.current.connect(row.id)
    signIn('different')
    slow.resolve(reply({ authorize_url: 'https://cad.example.com/' }))
    expect(await connection).toBeNull()
  })
})

it('requires confirmation and accepts a single empty 204 deletion', async () => {
  render(<IntegrationsPanel {...scope} />)
  const remove = await screen.findByRole('button', { name: 'Remove' })
  vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValue(true)
  fireEvent.click(remove)
  expect(writes()).toHaveLength(0)
  fetch.mockResolvedValueOnce(new Response(null, { status: 204 }))
  fireEvent.click(remove)
  await waitFor(() => expect(remove).not.toBeInTheDocument())
  expect(writes().map(([, init]) => init.method)).toEqual(['DELETE'])
})

it('fences older reads even when they resolve last', async () => {
  const slow = deferred()
  fetch.mockReturnValueOnce(slow.promise)
  const { result } = renderHook(() => useWorkspaceIntegrations(scope))
  await act(async () => { await result.current.refresh() })
  await act(async () => { slow.resolve(list()) })
  expect(result.current.integrations).toEqual([row])
})

it('fences stale mutations and locks a row synchronously', async () => {
  const { result, rerender } = renderHook(props => useWorkspaceIntegrations(props), { initialProps: scope })
  await waitFor(() => expect(result.current.owner).toBe(true))
  const slow = deferred()
  fetch.mockReturnValueOnce(slow.promise)
  act(() => { void result.current.remove(row.id); void result.current.remove(row.id) })
  expect(writes()).toHaveLength(1)
  rerender(signIn('next'))
  await waitFor(() => expect(result.current.loaded).toBe(true))
  await act(async () => { slow.resolve(new Response(null, { status: 204 })) })
  expect(result.current.integrations).toEqual([row])
})

it('denies disabled, unentitled and non-owner mutation attempts', async () => {
  const { result, rerender } = renderHook(props => useWorkspaceIntegrations(props),
    { initialProps: { ...scope, enabled: false } })
  await result.current.remove(row.id)
  expect(fetch).not.toHaveBeenCalled()
  rerender({ ...scope, entitled: false })
  await waitFor(() => expect(result.current.loaded).toBe(true))
  await result.current.remove(row.id)
  fetch.mockResolvedValueOnce(list(row)).mockResolvedValueOnce(reply({}, 403))
  rerender(scope)
  await waitFor(() => expect(result.current.loaded).toBe(true))
  await result.current.remove(row.id)
  expect(writes()).toHaveLength(0)
})

it('binds one approval to the supplied digest and retries only resume', async () => {
  const approval = pending()
  const job = { job_id: 'j1', status: 'approval_required', pending_approval: approval }
  const slow = deferred()
  fetch.mockResolvedValueOnce(reply(job)).mockReturnValueOnce(slow.promise)
    .mockResolvedValueOnce(reply({}, 502)).mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(reply({ ...job, pending_approval: { ...approval, approval_id: 'approval-2' } }))
  render(<JobIntegrationApproval {...scope} jobId="j1" />)
  const button = await screen.findByRole('button', { name: 'Approve' })
  act(() => { button.click(); button.click() })
  expect(writes()).toHaveLength(1)
  expect(JSON.parse(writes()[0][1].body)).toEqual({ approval_id: approval.approval_id, argument_digest: approval.argument_digest })
  slow.resolve(reply(completed))
  fireEvent.click(await screen.findByRole('button', { name: 'Retry resume' }))
  await screen.findByRole('button', { name: 'Approve' })
  expect(writes().map(([path]) => path)).toEqual(['/api/integrations/tool-call/approve', '/api/jobs/j1/resume', '/api/jobs/j1/resume'])
  expect(writes().slice(1).every(([, init]) => init.body === '{}')).toBe(true)
})

it('never resumes a replacement job after a late approval', async () => {
  const slow = deferred()
  fetch.mockResolvedValueOnce(reply({ job_id: 'j1', status: 'approval_required', pending_approval: pending() }))
    .mockReturnValueOnce(slow.promise).mockResolvedValueOnce(reply({}, 404))
  const view = render(<JobIntegrationApproval key="j1" {...scope} jobId="j1" />)
  fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))
  view.rerender(<JobIntegrationApproval key="j2" {...scope} jobId="j2" />)
  await act(async () => slow.resolve(reply(completed)))
  expect(writes()).toHaveLength(1)
})

it('blocks invalid, oversized, declined and expired approvals', () => {
  vi.useFakeTimers()
  const approval = pending()
  const resume = vi.fn()
  const view = render(<IntegrationApprovalCard approval={approval} onApproved={resume} />)
  click('Deny')
  for (const overrides of [{ effect: 'read' }, { argument_digest: 'bad' }, { arguments: { data: 'x'.repeat(65536) } }]) {
    view.rerender(<IntegrationApprovalCard approval={{ ...approval, ...overrides }} onApproved={resume} />)
    expect(screen.queryByRole('button')).toBeNull()
  }
  view.rerender(<IntegrationApprovalCard approval={approval} onApproved={resume} />)
  act(() => vi.advanceTimersByTime(61000))
  click('Approve')
  expect(fetch).not.toHaveBeenCalled()
  expect(resume).not.toHaveBeenCalled()
})

it.each([409, 502, 200])('never retries or resumes an unverified approval (%i)', async status => {
  const resume = vi.fn()
  fetch.mockResolvedValueOnce(reply({ status: 'completed', receipt_id: 'bad', data: {} }, status))
  render(<IntegrationApprovalCard approval={pending()} onApproved={resume} />)
  click('Approve')
  await screen.findByRole('alert')
  expect(screen.queryByRole('button')).toBeNull()
  expect(fetch).toHaveBeenCalledTimes(1)
  expect(resume).not.toHaveBeenCalled()
})
