import { afterEach, expect, it, vi } from 'vitest'
import { webcrypto } from 'node:crypto'
import golden from './__fixtures__/leaf.web-bridge.v1.golden.json'
import { createLeafHostBridge, PROTOCOL_VERSION_V2 } from './hostBridge.js'
import { pull } from './drawingSync.js'
import { applyHostAuthState, hostAuthState, hostReauth } from '../lib/hostAuthSession.js'
import { authHeaders, noteUnauthorized } from '../api.js'
import { isSignedIn, logout } from '../auth.js'
import { readActiveScope } from '../auth/activeScope.js'
import { readAccountIdentity } from '../auth/accountIdentity.js'
import { authorityKey, serviceHeaders, serviceRequestAuthority, serviceSession, serviceState } from '../lib/serviceAuthSession.js'
import { composerDraftAccountScope, composerDraftKey, createComposerDraft } from '../lib/composerDraft.js'
import { listProjectPhotos } from '../projects/api.js'

const id = '11111111-1111-4111-8111-111111111111'
const versionId = '44444444-4444-4444-4444-444444444444'
const digest = 'a'.repeat(64)
const nonce = 'b'.repeat(64)
const origin = window.location.origin
const channel = () => ({ sent: [], addEventListener() {}, removeEventListener() {}, postMessage(value) { this.sent.push(value) } })
const ready = (protocolVersion = PROTOCOL_VERSION_V2, kind = 'host_bridge_ready') => ({
  kind, protocolVersion, contractVersion: 'leaf.platform.v1alpha1', sessionId: id,
  ...(protocolVersion === PROTOCOL_VERSION_V2 ? { sessionNonce: nonce } : {
    nonce: id, sessionKey: golden.cases.find((row) => row.name === 'ready').wire.match(/"sessionKey":"([^"]+)"/)[1],
  }), origin, connectedAt: new Date().toISOString(), documentFingerprint: `sha256:${digest}`,
  ...(kind === 'host_bridge_ready' ? { platformTenantId: id, projectId: id, drawingId: id,
    drawingVersionId: versionId, snapshotOpen: true } : { drawingRevision: '00000000-0000-0000-0000-000000000000' }),
})
const bridge = (protocolVersion = PROTOCOL_VERSION_V2, kind) => {
  const wire = channel()
  const diagnostics = { reasons: [], record(phase, detail) { if (phase === 'envelope-rejected') this.reasons.push(detail.reason) } }
  const instance = createLeafHostBridge({ channel: wire, location: { origin }, diagnostics })
  instance.start()
  return { instance, wire, diagnostics, handshake: ready(protocolVersion, kind) }
}
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })

it('strips v2 sessionNonce and v1 sessionKey on ready and unbound handshakes', async () => {
  for (const protocol of [PROTOCOL_VERSION_V2, 'leaf.web-bridge.v1']) for (const kind of ['host_bridge_ready', 'host_bridge_unbound']) {
    const value = bridge(protocol, kind)
    await value.instance.receive(value.handshake)
    expect(value.instance.state.ready).not.toHaveProperty('sessionNonce')
    expect(value.instance.state.ready).not.toHaveProperty('sessionKey')
    value.instance.stop()
  }
})

it('advertises v2 then sends strict legacy hellos, cancelling fallbacks after handshake', async () => {
  vi.useFakeTimers()
  const wire = channel()
  const instance = createLeafHostBridge({ channel: wire, location: { origin }, negotiateSnapshotOpen: true })
  instance.start()
  expect(wire.sent[0]).toEqual({ kind: 'host_bridge_hello', contractVersion: 'leaf.platform.v1alpha1',
    protocolVersions: [PROTOCOL_VERSION_V2, 'leaf.web-bridge.v1'], snapshotOpen: true })
  vi.advanceTimersByTime(350)
  expect(wire.sent[1]).toEqual({ kind: 'host_bridge_hello', contractVersion: 'leaf.platform.v1alpha1', snapshotOpen: true })
  vi.advanceTimersByTime(350)
  expect(wire.sent[2]).toEqual({ kind: 'host_bridge_hello', contractVersion: 'leaf.platform.v1alpha1' })
  instance.retryHello()
  await instance.receive(ready())
  vi.advanceTimersByTime(1000)
  expect(wire.sent).toHaveLength(4)
  instance.stop()
})

it('sends staged v1 hellos on a retry after an earlier unbound handshake', async () => {
  vi.useFakeTimers()
  const wire = channel()
  const instance = createLeafHostBridge({ channel: wire, location: { origin }, negotiateSnapshotOpen: true })
  instance.start()
  await instance.receive(ready('leaf.web-bridge.v1', 'host_bridge_unbound'))
  expect(instance.state.status).toBe('unbound')
  instance.retryHello()
  expect(wire.sent).toHaveLength(2)
  vi.advanceTimersByTime(350)
  expect(wire.sent[2]).toEqual({ kind: 'host_bridge_hello', contractVersion: 'leaf.platform.v1alpha1', snapshotOpen: true })
  vi.advanceTimersByTime(350)
  expect(wire.sent[3]).toEqual({ kind: 'host_bridge_hello', contractVersion: 'leaf.platform.v1alpha1' })
  instance.stop()
})

it('attaches nonce without signature on v2 commands and rejects signed, stale, replayed and wrong-session replies', async () => {
  const { instance, wire, diagnostics, handshake } = bridge()
  await instance.receive(handshake)
  const pending = instance.focusObject('object-1')
  await Promise.resolve()
  expect(wire.sent.at(-1).sessionNonce).toBe(nonce)
  expect(wire.sent.at(-1)).not.toHaveProperty('signature')
  const reply = { protocolVersion: PROTOCOL_VERSION_V2, sessionId: id, messageId: 'reply-1',
    issuedAt: new Date().toISOString(), expiresAt: new Date(Date.now() + 60000).toISOString(),
    origin, verb: 'drawing.selection_changed', drawingFingerprint: `sha256:${digest}`,
    drawingRevision: versionId, payload: { kind: 'selection_event', payload: { objectId: 'object-1' } } }
  await instance.receive({ ...reply, signature: digest })
  await instance.receive({ ...reply, sessionId: 'wrong' })
  await instance.receive({ ...reply, expiresAt: new Date(Date.now() - 1000).toISOString() })
  await instance.receive(reply)
  expect(instance.state.selectedObjectId).toBe('object-1')
  await instance.receive(reply)
  expect(diagnostics.reasons).toEqual(['shape', 'session', 'lifetime', 'replay'])
  instance.stop()
  await pending
})

it('keeps v1 HMAC outgoing and accepts the signed golden bind envelope', async () => {
  vi.stubGlobal('crypto', webcrypto)
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-09-25T12:00:01Z'))
  const wire = channel()
  const instance = createLeafHostBridge({ channel: wire, location: { origin: golden.session.origin } })
  instance.start()
  await instance.receive(JSON.parse(golden.cases.find((row) => row.name === 'unbound').wire))
  await instance.bindDrawing({ platformTenantId: id, projectId: id, drawingId: id, drawingVersionId: versionId })
  expect(wire.sent.at(-1).signature).toMatch(/^[a-f0-9]{64}$/)
  expect(wire.sent.at(-1)).not.toHaveProperty('sessionNonce')
  await instance.receive(JSON.parse(golden.cases.find((row) => row.name === 'bind-accepted').wire))
  expect(instance.state.bindingResult).toMatch(/DWG connected/)
  instance.stop()
})

it('sends only references for v2 plan pull and snapshot open', async () => {
  const { instance, wire, handshake } = bridge()
  await instance.receive(handshake)
  const plan = instance.applyPlan({ drawingStoreId: 'drawing-1', parentVersion: 1, resultVersion: 2,
    expectedPlanSha256: digest, expectedResultContentSha256: digest, planText: 'secret plan' })
  await Promise.resolve()
  expect(wire.sent.at(-1).payload.payload).toEqual({ drawingStoreId: 'drawing-1', parentVersion: 1,
    resultVersion: 2, expectedPlanSha256: digest, expectedResultContentSha256: digest })
  const snapshot = instance.openSnapshot({ versionId, expectedSha256: digest, bytes: new Uint8Array([1]) }, instance.state.ready)
  await Promise.resolve()
  expect(wire.sent.at(-1).payload.payload).toEqual({ versionId, expectedSha256: digest })
  instance.stop()
  await Promise.all([plan.catch(() => {}), snapshot.catch(() => {})])
  const applied = vi.fn().mockResolvedValue({ status: 'applied' })
  await pull({ api: { getDrawingVersions: async () => ({ head: 2, versions: [] }),
    getDrawingVersionPlan: async () => ({ plan_grammar: 1, plan_text: 'secret plan', plan_sha256: digest, result_sha256: digest }) },
  bridge: { state: { ready: { protocolVersion: PROTOCOL_VERSION_V2 } }, applyPlan: applied }, drawingStoreId: 'drawing-1', cursor: 1 })
  expect(applied.mock.calls[0][0]).not.toHaveProperty('planText')
})

it('accepts only public host auth state, purges a legacy JWT and coalesces 401 reauth', () => {
  localStorage.clear()
  const native = channel()
  window.chrome = { webview: native }
  localStorage.setItem('leaf.jwt', 'legacy')
  const account = { sub: 'person', iss: 'issuer', orgId: 'org', email: 'p@example.com', expiresAt: null }
  expect(applyHostAuthState({ kind: 'host_auth_state', signedIn: true, account, token: 'secret' })).toBe(false)
  expect(localStorage.getItem('leaf.jwt')).toBe('legacy')
  expect(applyHostAuthState({ kind: 'host_auth_state', signedIn: true, account })).toBe(true)
  expect(localStorage.getItem('leaf.jwt')).toBeNull()
  expect(hostAuthState().account).toEqual(account)
  expect(authHeaders()).toEqual({})
  expect(isSignedIn()).toBe(true)
  expect(readActiveScope()).toBe(JSON.stringify(['issuer', 'person', 'org']))
  expect(readAccountIdentity().email).toBe('p@example.com')
  expect(authorityKey()).toMatch(/^host:issuer:person:org:/)
  noteUnauthorized({ status: 401 })
  noteUnauthorized({ status: 401 })
  expect(native.sent).toEqual([{ kind: 'host_auth_reauth' }])
  hostReauth()
  expect(native.sent).toHaveLength(1)
})

it('uses host auth headers when a verified service session is also active', async () => {
  const service = serviceSession()
  const identity = { subject: 'machine', sub: 'machine', iss: 'issuer', org_id: null,
    tenant_id: 'tenant', principal_type: 'service_admin' }
  service.select(id)
  try {
    await service.probe({ origin, fetchImpl: async () => ({ ok: true, json: async () => ({
      authenticated: true, identity, binding_id: id, expires_at: new Date(Date.now() + 60000).toISOString(),
    }) }) })
    expect(service.snapshot().identity).toEqual(identity)
    expect(applyHostAuthState({ kind: 'host_auth_state', signedIn: true,
      account: { sub: 'person', iss: 'issuer', orgId: 'org', email: null, expiresAt: null } })).toBe(true)
    expect(serviceState().mode).toBe(false)
    expect(authHeaders()).toEqual({})
    noteUnauthorized({ status: 401 }, 'host', `LeafServiceSession ${id}`, { serviceAuthority: service.snapshot() })
    expect(service.snapshot().identity).toEqual(identity)
  } finally { service.human() }
})

it('lets host mode outrank a retained service selector before request guards and project headers', async () => {
  const service = serviceSession()
  service.select(id)
  try {
    expect(applyHostAuthState({ kind: 'host_auth_state', signedIn: true,
      account: { sub: 'host-person', iss: 'host-issuer', orgId: null, email: null, expiresAt: null } })).toBe(true)
    expect(service.snapshot().mode).toBe(true)
    expect(serviceState().mode).toBe(false)
    expect(serviceState(localStorage).mode).toBe(false)
    expect(serviceHeaders()).toEqual({})
    expect(serviceRequestAuthority().mode).toBe(false)
    expect(authHeaders()).toEqual({})
    expect(isSignedIn()).toBe(true)
    const fetchImpl = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ photos: [] }) })
    vi.stubGlobal('fetch', fetchImpl)
    await listProjectPhotos(id)
    expect(fetchImpl).toHaveBeenCalledOnce()
    expect(fetchImpl.mock.calls[0][1].headers).not.toHaveProperty('Authorization')
    applyHostAuthState({ kind: 'host_auth_state', signedIn: false, account: null })
    expect(isSignedIn()).toBe(false)
    expect(serviceRequestAuthority().mode).toBe(false)
  } finally { service.human() }
})

it('keys host composer drafts by account and clears them on host logout', async () => {
  localStorage.clear()
  const native = channel()
  window.chrome = { webview: native }
  const account = { sub: 'host-person', iss: 'host-issuer', orgId: null, email: null, expiresAt: null }
  applyHostAuthState({ kind: 'host_auth_state', signedIn: false, account: null })
  expect(composerDraftAccountScope()).toBe('guest')
  expect(isSignedIn()).toBe(false)
  applyHostAuthState({ kind: 'host_auth_state', signedIn: true, account })
  const scope = `account:${JSON.stringify([account.iss, account.sub])}`
  expect(composerDraftAccountScope()).toBe(scope)
  expect(composerDraftAccountScope({ getItem: () => null })).toBe(scope)
  applyHostAuthState({ kind: 'host_auth_state', signedIn: true, account: { ...account, sub: 'other-person' } })
  expect(composerDraftAccountScope()).not.toBe(scope)
  applyHostAuthState({ kind: 'host_auth_state', signedIn: true, account })
  const key = composerDraftKey(scope, '/host-draft')
  localStorage.setItem(key, 'saved draft')
  const draft = createComposerDraft({ storage: localStorage, accountScope: scope, route: '/pending-draft' })
  draft.update('pending draft')
  await logout()
  expect(localStorage.getItem(key)).toBeNull()
  draft.flush()
  expect(localStorage.getItem(draft.key)).toBeNull()
  expect(native.sent).toContainEqual({ kind: 'host_auth_signout' })
  draft.dispose()
})
