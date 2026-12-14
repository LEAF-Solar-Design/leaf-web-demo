import { drawingSeed, footprintFile, outline, parseFootprint } from '../components/converse/revitFootprint.js'
import footprintDelta from './__fixtures__/revit-footprint.json'
import assert from 'node:assert/strict'
import { Raycaster, Vector3 } from 'three'
import { buildSolids } from '../components/converse/revitSolids.js'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { webcrypto } from 'node:crypto'
import golden from './__fixtures__/leaf.web-bridge.v1.golden.json'
import { createLeafHostBridge, PROTOCOL_VERSION_V2 } from './hostBridge.js'
import { pull } from './drawingSync.js'
import { applyHostAuthState, createHostAuthSession, hostAuthState, hostReauth, isHostAuthMode, readAuthClaims } from '../lib/hostAuthSession.js'
import { authHeaders, noteUnauthorized } from '../api.js'
import { isSignedIn } from '../auth.js'
import { isInvestorSession } from '../investorDemo.js'
import { armsAuthCallback, bootWantsApp } from '../site/authBoot.js'
import { readActiveScope } from '../auth/activeScope.js'
import { readAccountIdentity } from '../auth/accountIdentity.js'
import { authorityKey, serviceHeaders, serviceRequestAuthority, serviceSession, serviceState } from '../lib/serviceAuthSession.js'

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
beforeEach(() => { window.history.replaceState({}, '', '/app/leaf-platform') })
afterEach(() => {
  window.history.replaceState({}, '', '/')
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  vi.doUnmock('@auth0/auth0-spa-js')
})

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

it('allows a user retry after silence but still coalesces background requests', () => {
  const native = channel()
  let onRoute = true
  const session = createHostAuthSession({ channel: native, storage: null, isBridgeRoute: () => onRoute })
  session.reauth(true)
  expect(native.sent).toHaveLength(0)
  session.applyHostAuthState({ kind: 'host_auth_state', signedIn: false, account: null })
  session.reauth(true)
  session.reauth()
  session.reauth(true)
  session.reauth()
  onRoute = false
  session.reauth(true)
  expect(native.sent).toEqual([{ kind: 'host_auth_reauth' }, { kind: 'host_auth_reauth' }])
})

it('accepts host auth only on the exact bridge route, including its trailing slash', () => {
  let path = '/app/leaf-platform'
  const storage = { removeItem: vi.fn() }
  const session = createHostAuthSession({ channel: channel(), storage,
    isBridgeRoute: () => path === '/app/leaf-platform' || path === '/app/leaf-platform/' })
  const state = { kind: 'host_auth_state', signedIn: false, account: null }
  path = '/app/leaf-platform/other'
  expect(session.applyHostAuthState(state)).toBe(false)
  expect(storage.removeItem).not.toHaveBeenCalled()
  path = '/app/leaf-platform/'
  expect(session.applyHostAuthState(state)).toBe(true)
  expect(session.snapshot().mode).toBe(true)
  path = '/app'
  expect(session.snapshot().mode).toBe(false)
  expect(session.applyHostAuthState(state)).toBe(false)
  window.history.replaceState({}, '', '/app')
  expect(isHostAuthMode()).toBe(false)
  expect(applyHostAuthState(state)).toBe(false)
})

it('does not read the default JWT storage for investor status in host mode', () => {
  expect(applyHostAuthState({ kind: 'host_auth_state', signedIn: false, account: null })).toBe(true)
  const read = vi.spyOn(Storage.prototype, 'getItem')
  expect(isInvestorSession()).toBe(false)
  expect(isInvestorSession(localStorage)).toBe(false)
  expect(read).not.toHaveBeenCalled()
  read.mockRestore()
})

it('decodes UTF-8 browser JWT claims', () => {
  window.history.replaceState({}, '', '/app')
  const claims = { sub: 'person', email: 'josÃ©@example.com' }
  const payload = btoa(String.fromCharCode(...new TextEncoder().encode(JSON.stringify(claims))))
  localStorage.setItem('leaf.jwt', `header.${payload}.signature`)
  expect(readAuthClaims()).toEqual(claims)
})

it('keeps every bridge query on the bridge shell', () => {
  for (const path of ['/app/leaf-platform', '/app/leaf-platform/']) {
    for (const search of ['?drawing=123', '?demo=1', '?ops=1', '?code=abc&state=xyz']) {
      expect(bootWantsApp(search, path)).toBe(false)
    }
  }
})

it('arms the Auth0 callback gate on browser routes but never on either bridge route', () => {
  for (const path of ['/app/leaf-platform', '/app/leaf-platform/']) {
    expect(armsAuthCallback('?code=abc&state=xyz', path)).toBe(false)
  }
  expect(armsAuthCallback('?code=abc&state=xyz', '/')).toBe(true)
  expect(armsAuthCallback('?code=abc&state=xyz', '/app')).toBe(true)
  expect(armsAuthCallback('?code=abc', '/')).toBe(false)
})

it('discards redirect callbacks that enter or become host mode', async () => {
  vi.stubEnv('VITE_AUTH0_DOMAIN', 'auth.example.com')
  vi.stubEnv('VITE_AUTH0_CLIENT_ID', 'client')
  vi.stubEnv('VITE_AUTH0_AUDIENCE', 'https://api.example.com/')
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ audience: 'https://api.example.com/' }) }))
  let finishCallback
  const authClient = { handleRedirectCallback: vi.fn(() => new Promise(resolve => { finishCallback = resolve })),
    getTokenSilently: vi.fn().mockResolvedValue('browser-token') }
  const createAuth0Client = vi.fn(() => authClient)
  vi.doMock('@auth0/auth0-spa-js', () => ({ createAuth0Client }))
  vi.resetModules()
  const host = await import('../lib/hostAuthSession.js')
  const { handleRedirectCallback } = await import('../auth.js')
  window.history.replaceState({}, '', '/app/leaf-platform?code=abc&state=xyz')
  expect(host.applyHostAuthState({ kind: 'host_auth_state', signedIn: false, account: null })).toBe(true)
  expect(await handleRedirectCallback()).toBe(false)
  expect(createAuth0Client).not.toHaveBeenCalled()

  window.history.replaceState({}, '', '/app?code=abc&state=xyz')
  const pending = handleRedirectCallback()
  await vi.waitFor(() => expect(authClient.handleRedirectCallback).toHaveBeenCalledOnce())
  window.history.replaceState({}, '', '/app/leaf-platform?code=abc&state=xyz')
  expect(host.applyHostAuthState({ kind: 'host_auth_state', signedIn: false, account: null })).toBe(true)
  finishCallback({ appState: { returnTo: '/app' } })
  expect(await pending).toBe(false)
  expect(authClient.getTokenSilently).not.toHaveBeenCalled()
  expect(localStorage.getItem('leaf.jwt')).toBeNull()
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

it('lets host mode outrank a retained service selector before request guards', async () => {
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
    applyHostAuthState({ kind: 'host_auth_state', signedIn: false, account: null })
    expect(isSignedIn()).toBe(false)
    expect(serviceRequestAuthority().mode).toBe(false)
  } finally { service.human() }
})

it('keeps metre elevations and identity when previewing updated Revit floors', () => {
  const floor = { type: 'Floor', points: [[0, 0], [10, 0], [10, 8], [0, 8]], level: 3, thickness: 0.25, uniqueId: 'floor' }
  const { solids, skipped } = buildSolids({ updated: [floor, { ...floor, thickness: -1 }] })
  expect(skipped).toBe(1)
  expect(solids).toHaveLength(1)
  expect(solids[0].userData).toMatchObject({ area: 80, uniqueId: 'floor' })
  solids[0].geometry.computeBoundingBox()
  expect(solids[0].geometry.boundingBox.min.z).toBe(2.75)
  expect(solids[0].geometry.boundingBox.max.z).toBe(3)
})

it('selected 10 x 8 footprint becomes two levels of measurable solids', () => {
  const { solids, skipped } = buildSolids(footprintDelta)
  assert.equal(skipped, 0)
  assert.equal(solids.length, 10)
  assert.deepEqual(solids.map(m => m.userData.uniqueId), footprintDelta.created.map(e => e.uniqueId))
  const floors = solids.filter(m => m.userData.type === 'Floor')
  assert.deepEqual(floors.map(m => m.userData.area), [80, 80])
  const ranges = solids.map(({ geometry }) => {
    geometry.computeBoundingBox()
    return [geometry.boundingBox.min.z, geometry.boundingBox.max.z].map(v => +v.toFixed(4))
  })
  assert.deepEqual(ranges, [[-0.2, 0], ...Array(4).fill([0, 3.2]), [3, 3.2], ...Array(4).fill([3.2, 6.2])])
})

it('cuts a hosted opening and keeps the frame and glass under one window identity', () => {
  const wall = footprintDelta.created.find(e => e.type === 'Wall')
  const pane = { uniqueId: 'window', type: 'Window', hostId: wall.uniqueId, level: 0.9,
    width: 1.2, height: 1.2, points: [[4.4, -0.1], [5.6, -0.1], [5.6, 0.1], [4.4, 0.1]] }
  const roof = { ...footprintDelta.created[0], uniqueId: 'roof', type: 'Roof', level: 6.2, thickness: 0.2 }
  const { solids, skipped } = buildSolids({ created: [pane, roof], updated: [wall] })
  expect(skipped).toBe(0)
  const [windowMesh, roofMesh, wallMesh] = solids
  expect(windowMesh.userData).toMatchObject({ uniqueId: pane.uniqueId, hostId: wall.uniqueId, width: pane.width })
  const hits = (x, z, mesh) => new Raycaster(new Vector3(x, -2, z), new Vector3(0, 1, 0)).intersectObject(mesh)
  expect(hits(5, 1.5, wallMesh)).toHaveLength(0)
  expect(hits(5, 0.8, wallMesh).length).toBeGreaterThan(0)
  expect(hits(5, 2.2, wallMesh).length).toBeGreaterThan(0)
  expect(hits(4.42, 1.5, windowMesh)[0].object).toBe(windowMesh)
  const glass = hits(5, 1.5, windowMesh)[0].object
  expect(glass.parent).toBe(windowMesh)
  expect(glass.material.transparent).toBe(true)
  roofMesh.geometry.computeBoundingBox()
  expect(roofMesh.geometry.boundingBox.min.z).toBeCloseTo(6.2)
  expect(roofMesh.geometry.boundingBox.max.z).toBeCloseTo(6.4)
  expect(roofMesh.userData.area).toBe(80)
})

it('orients window openings along an angled wall and omits unhosted or oversized windows', () => {
  const wall = { uniqueId: 'wall', type: 'Wall', begin: [1, 2], end: [4, 6],
    thickness: 0.2, level: 3, height: 3, points: [[0.92, 2.06], [3.92, 6.06], [4.08, 5.94], [1.08, 1.94]] }
  const pane = { uniqueId: 'win', type: 'Window', hostId: wall.uniqueId, level: 3.9,
    width: 1.2, height: 1.2, points: [[2.06, 3.58], [2.78, 4.54], [2.94, 4.42], [2.22, 3.46]] }
  const { solids, skipped } = buildSolids({ created: [wall, { ...pane, hostId: 'missing' },
    { ...pane, width: 6 }, { ...pane, level: 5.9 }, pane] })
  expect(skipped).toBe(3)
  expect(solids).toHaveLength(2)
  const ray = new Raycaster(new Vector3(1.7, 4.6, 4.5), new Vector3(0.8, -0.6, 0))
  expect(ray.intersectObject(solids[0])).toHaveLength(0)
  expect(ray.intersectObject(solids[1])[0].object.parent).toBe(solids[1])
})

it('round-trips a concave Revit footprint without changing its area, heights or selection', () => {
  const points = [[0, 0], [10, 0], [10, 4], [6, 4], [6, 8], [0, 8]]
  const values = { lowerHeight: '3.5', upperHeight: '3' }
  const saved = footprintFile([...points, points[0]], values)
  const { text, heights } = parseFootprint(saved)
  expect(heights).toEqual(values)
  const seed = drawingSeed({ custom: true, text })
  expect(seed.selectedIds).toEqual(['outline'])
  expect(seed.polylines[0]).toEqual({ handle: 'outline', points: [...points, points[0]] })
  expect(outline(seed.polylines[0].points).area).toBe(64)
  expect(() => parseFootprint(JSON.stringify({ ...JSON.parse(saved), units: 'ft' }))).toThrow()
})
