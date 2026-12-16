// @vitest-environment-options {"url":"https://studio.example.test/"}
import React from 'react'
import { consumeIntegrationLink } from '../lib/integrationLink.js'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { readActiveScope } from '../auth/activeScope.js'
import { createIntegration, listIntegrations } from '../api.js'
import { approveStandardService } from '../converse.js'
import useWorkspaceIntegrations from '../useWorkspaceIntegrations.js'
import ConversePanel from './ConversePanel.jsx'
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

it('refuses a reflected credential even in an otherwise successful projection', async () => {
  const secret = 'synthetic-credential'
  fetch.mockResolvedValueOnce(reply({ ...row, label: secret, kind: 'mcp_remote', auth_type: 'bearer' }, 201))
  const failure = await createIntegration({ label: 'Solar', kind: 'mcp_remote', url: 'https://cad.test',
    auth: { type: 'bearer', secret } }).catch(error => error)
  expect(failure).toBeInstanceOf(Error)
  expect(String(failure).includes(secret)).toBe(false)
})

it('deletes an integration only once after explicit confirmation', async () => {
  render(<IntegrationsPanel {...scope} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Remove' }))
  const keep = screen.getByRole('button', { name: 'Keep' })
  expect(document.activeElement).toBe(keep)
  fireEvent.keyDown(keep, { key: 'Escape' })
  expect(scope.onClose).not.toHaveBeenCalled()
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Remove' }))

  click('Remove')
  click('Keep')
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Remove' }))
  click('Remove')
  expect(writes()).toHaveLength(0)

  fetch.mockResolvedValueOnce(new Response(null, { status: 204 }))
  click('Remove')
  await waitFor(() => expect(screen.queryByRole('article')).toBeNull())
  expect(writes()).toHaveLength(1)
  expect(writes()[0][1].method).toBe('DELETE')
})

it('cannot use owner proof from another workspace', async () => {
  fetch.mockResolvedValueOnce(list(row)).mockResolvedValueOnce(reply({ servers: [], tenant_id: 'other' }))
  const { result } = renderHook(() => useWorkspaceIntegrations(scope))
  await waitFor(() => expect(result.current.loaded).toBe(true))
  await result.current.remove(row.id)
  expect(writes()).toHaveLength(0)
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

it('deduplicates streamed chat approvals, sends only the binding and locks uncertainty', async () => {
  localStorage.setItem('leaf.jwt', 'header.' + btoa(JSON.stringify({ iss: 'test', sub: 'owner', org_id: 'workspace' })) + '.signature')
  const approval = pending()
  const request = deferred()
  const events = ['turn_started', 'standard_service_approval_required', 'standard_service_approval_required']
    .map((type, i) => 'data: ' + JSON.stringify({ session_id: 'chat', turn_id: 'turn', seq: i + 1, type,
      data: i ? approval : { text: 'Send' } }) + '\n\n').join('')
  fetch.mockImplementation(async (path, init) => {
    if (path.includes('/stream?')) return new Response(events)
    if (init.method === 'POST') return request.promise
    return reply({ events: [], approvals: [] })
  })
  render(<ConversePanel sessionId="chat" />)
  const button = await screen.findByRole('button', { name: 'Approve' })
  fetch.mockClear()
  act(() => { button.click(); button.click() })
  expect(writes()).toHaveLength(1)
  const [path, options] = writes()[0]
  expect(String(path)).toMatch(/\/api\/mcp\/gateway\/approvals\/execute$/)
  expect(JSON.parse(options.body)).toEqual({ approval_id: approval.approval_id, argument_digest: approval.argument_digest })
  request.resolve(reply({ status: 'uncertain' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: /Approving|Approve/ })).toBeNull())
  expect(writes()).toHaveLength(1)
})

it('refuses to display private approval arguments or submit an expired chat request', () => {
  const approval = pending()
  const view = render(<IntegrationApprovalCard approve={approveStandardService}
    approval={{ ...approval, arguments: { items: [{ url: 'https://private.example' }] } }} />)
  expect(view.container.textContent).not.toContain('private.example')
  expect(screen.queryByRole('button')).toBeNull()
  view.rerender(<IntegrationApprovalCard approve={approveStandardService}
    approval={{ ...approval, expires_at: 1 }} />)
  click('Approve')
  view.rerender(<IntegrationApprovalCard approve={approveStandardService} approval={approval} current={() => false} />)
  click('Approve')
  expect(fetch).not.toHaveBeenCalled()
})

function integrationLinkWindow(hash = '#studio-integrations=abc-123') {
  const location = { pathname: '/app', search: '?keep=1', hash }
  const history = { state: { existing: true }, replaceState: vi.fn(() => { location.hash = '' }) }
  return { location, history }
}

it('waits for authorized workspace visibility, consumes once and keeps history state', () => {
  const win = integrationLinkWindow()
  expect(consumeIntegrationLink(false, 'abc-123', win)).toBeNull()
  expect(consumeIntegrationLink(true, null, win)).toBeNull()
  expect(win.history.replaceState).not.toHaveBeenCalled()
  expect(consumeIntegrationLink(true, 'abc-123', win)).toBe('open')
  expect(win.history.replaceState).toHaveBeenCalledWith(win.history.state, '', '/app?keep=1')
  expect(consumeIntegrationLink(true, 'abc-123', win)).toBeNull()
})

it('never follows a request into another workspace or after a switch', () => {
  const win = integrationLinkWindow()
  expect(consumeIntegrationLink(true, 'other', win)).toBe('mismatch')
  expect(consumeIntegrationLink(true, 'abc-123', win)).toBeNull()
  expect(consumeIntegrationLink(true, 'abc-123', integrationLinkWindow('#studio-integrations=abc-123&next=bad'))).toBe('mismatch')
  expect(consumeIntegrationLink(true, 'abc-123', integrationLinkWindow('#unrelated'))).toBeNull()
})
