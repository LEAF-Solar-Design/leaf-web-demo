// @vitest-environment jsdom
import React from 'react'
import { webcrypto } from 'node:crypto'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createProjectDrawingEditorTransport, getSessionIdentity, getStoredOrgId, setStoredOrgId, listProjects, openProject, requestBindingGrant, getDrawingVersions } from '../api.js'
import { pull, publish } from './drawingSync.js'
import { isSignedIn, login, subscribeTokenStored } from '../auth.js'
import { getLeafHostBridge } from './hostBridge.js'
import LeafPlatformScene from './LeafPlatformScene.jsx'
import { studioFeature, studioFeatureAvailable } from '../site/studioAvailability.js'

vi.mock('../api.js', () => ({ createProjectDrawingEditorTransport: vi.fn(), getSessionIdentity: vi.fn(), getStoredOrgId: vi.fn(), setStoredOrgId: vi.fn(), listProjects: vi.fn(), openProject: vi.fn(), requestBindingGrant: vi.fn(), getDrawingVersions: vi.fn() }))
vi.mock('./drawingSync.js', async (importOriginal) => ({ ...await importOriginal(), pull: vi.fn(), publish: vi.fn() }))
vi.mock('../auth.js', () => ({ isSignedIn: vi.fn(), login: vi.fn(), subscribeBeforeLogout: () => () => {}, subscribeTokenStored: vi.fn() }))
vi.mock('./hostBridge.js', () => ({ getLeafHostBridge: vi.fn() }))
vi.mock('../site/studioAvailability.js', async (importOriginal) => ({
  ...await importOriginal(), studioFeatureAvailable: vi.fn(),
}))

const FAKE_ACCESS_TOKEN = 'test-bearer'
const orgId = '11111111-1111-4111-8111-111111111111'
const projectId = '22222222-2222-4222-8222-222222222222'
const drawingId = '33333333-3333-4333-8333-333333333333'
const versionId = '44444444-4444-4444-8444-444444444444'
const sessionKey = 'secret-session-key-never-render-this'
const ready = { platformTenantId: orgId, projectId, drawingId, drawingVersionId: versionId, sessionKey }
const version = { org_id: orgId, project_id: projectId, drawing_id: drawingId, version_id: versionId, seq: 3 }

let bridge, listener, state
function setBridgeState(next) {
  act(() => { state = next; listener(next) })
}

beforeEach(() => {
  vi.resetAllMocks()
  studioFeatureAvailable.mockImplementation((id, env) => studioFeature(id, env).available)
  state = { status: 'unavailable', ready: null, selectedObjectId: null, selectedHandles: null, lastCommand: null, helloSentAt: null }
  bridge = {
    get state() { return state },
    subscribe: vi.fn((fn) => { listener = fn; fn(state); return vi.fn() }),
    start: vi.fn(), stop: vi.fn(), bindDrawing: vi.fn().mockResolvedValue(undefined),
    bindDrawingWithGrant: vi.fn().mockResolvedValue(undefined),
    focusObject: vi.fn().mockResolvedValue(undefined),
    openSnapshot: vi.fn(),
    listTools: vi.fn().mockResolvedValue({ tools: [] }),
    retryHello: vi.fn(() => { state = { ...state, helloSentAt: Date.now() }; listener(state) }),
  }
  getLeafHostBridge.mockReturnValue(bridge)
  getStoredOrgId.mockReturnValue(orgId)
  setStoredOrgId.mockImplementation((org) => getStoredOrgId.mockReturnValue(org))
  getSessionIdentity.mockResolvedValue({ org: null })
  subscribeTokenStored.mockReturnValue(vi.fn())
  isSignedIn.mockReturnValue(true)
  login.mockResolvedValue(undefined)
  listProjects.mockResolvedValue([{ project_id: projectId, name: 'Roof project' }])
  openProject.mockResolvedValue({ drawing_versions: [version] })
  requestBindingGrant.mockResolvedValue({ grant: 'opaque-grant', expiresAt: '2026-09-26T12:00:00Z' })
})
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals() })

function mountUnbound() {
  state = { status: 'unbound', ready: { sessionKey }, selectedObjectId: null, bindingResult: null }
  return render(<LeafPlatformScene />)
}

function getActionStatus() {
  return screen.getAllByRole('status').find((region) => region.className === 'leaf-platform-status')
}

function expectStudioRecovery() {
  expect(screen.getByRole('link', { name: 'Open Leaf Automation Studio' }).getAttribute('href')).toBe('/app')
  expect(screen.getByText(/Then run LEAFPLATFORM again in AutoCAD to come back\./)).toBeTruthy()
}

describe('AutoCAD palette scene in Studio', () => {
  it.each([null, '55555555-5555-4555-8555-555555555555'])(
    'adopts the verified session org over stored org %s and lists its projects', async storedOrg => {
      getStoredOrgId.mockReturnValue(storedOrg)
      getSessionIdentity.mockResolvedValue({ org: orgId })
      mountUnbound()
      expect(await screen.findByRole('option', { name: 'Roof project' })).toBeTruthy()
      await waitFor(() => {
        expect(setStoredOrgId).toHaveBeenCalledTimes(1)
        expect(setStoredOrgId).toHaveBeenCalledWith(orgId)
        expect(listProjects).toHaveBeenLastCalledWith(orgId)
        expect(getSessionIdentity).toHaveBeenCalledTimes(1)
        expect(getSessionIdentity).toHaveBeenCalledWith(false)
      })
    })

  it.each(['null', 'invalid', 'rejected'])('keeps the Studio message for %s identity', async kind => {
    getStoredOrgId.mockReturnValue(null)
    if (kind === 'rejected') getSessionIdentity.mockRejectedValue(new Error('identity unavailable'))
    else getSessionIdentity.mockResolvedValue({ org: kind === 'null' ? null : 'not-a-uuid' })
    mountUnbound()
    await act(async () => {})
    expect(screen.getByText('Choose a workspace in Studio, then reopen this palette.')).toBeTruthy()
    expect(setStoredOrgId).not.toHaveBeenCalled()
    expect(listProjects).not.toHaveBeenCalled()
  })

  it('does not fetch identity while signed out', async () => {
    isSignedIn.mockReturnValue(false)
    mountUnbound()
    await act(async () => {})
    expect(getSessionIdentity).not.toHaveBeenCalled()
    expect(setStoredOrgId).not.toHaveBeenCalled()
  })

  it('offers Open in Studio above the legacy connect controls only when signed in (M3 S4)', async () => {
    mountUnbound()
    await act(async () => {})
    const open = screen.getByRole('button', { name: 'Open in Studio' })
    const heading = screen.getByRole('heading', { name: 'Or connect to a drawing version already in Studio' })
    expect(open.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    cleanup()
    isSignedIn.mockReturnValue(false)
    mountUnbound()
    await act(async () => {})
    expect(screen.queryByRole('button', { name: 'Open in Studio' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeTruthy()
  })

  it('does not rewrite a matching org or refetch identity on org storage events', async () => {
    const storedOrg = 'abcdef12-1111-4111-8111-111111111111'
    getStoredOrgId.mockReturnValue(storedOrg)
    getSessionIdentity.mockResolvedValue({ org: storedOrg.toUpperCase() })
    mountUnbound()
    await act(async () => {})
    act(() => window.dispatchEvent(new StorageEvent('storage', { key: 'leaf.org_id' })))
    await act(async () => {})
    expect(setStoredOrgId).not.toHaveBeenCalled()
    expect(getSessionIdentity).toHaveBeenCalledTimes(1)
  })

  it.each(['leaf.jwt', null, 'same-tab'])('drops a late identity after token change via %s', async key => {
    let finish
    getStoredOrgId.mockReturnValue(null)
    getSessionIdentity.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
      .mockResolvedValue({ org: null })
    mountUnbound()
    act(() => {
      if (key === 'same-tab') subscribeTokenStored.mock.calls[0][0]()
      else window.dispatchEvent(new StorageEvent('storage', { key }))
    })
    await act(async () => finish({ org: orgId }))
    expect(getSessionIdentity).toHaveBeenCalledTimes(2)
    expect(setStoredOrgId).not.toHaveBeenCalled()
    expect(screen.getByText('Choose a workspace in Studio, then reopen this palette.')).toBeTruthy()
  })

  it('clears the held org when a new token arrives', async () => {
    getStoredOrgId.mockReturnValue(null)
    getSessionIdentity.mockResolvedValueOnce({ org: orgId }).mockResolvedValue({ org: null })
    mountUnbound()
    await screen.findByRole('option', { name: 'Roof project' })
    setStoredOrgId.mockClear()
    getStoredOrgId.mockReturnValue(null)
    act(() => subscribeTokenStored.mock.calls[0][0]())
    await act(async () => {})
    expect(setStoredOrgId).not.toHaveBeenCalled()
    expect(screen.getByText('Choose a workspace in Studio, then reopen this palette.')).toBeTruthy()
  })

  it.each(['sign-out', 'unmount'])('drops a late identity after %s', async action => {
    let finish
    getStoredOrgId.mockReturnValue(null)
    getSessionIdentity.mockReturnValue(new Promise(resolve => { finish = resolve }))
    const view = mountUnbound()
    if (action === 'unmount') view.unmount()
    else {
      isSignedIn.mockReturnValue(false)
      act(() => window.dispatchEvent(new StorageEvent('storage', { key: 'leaf.jwt' })))
    }
    await act(async () => finish({ org: orgId }))
    expect(setStoredOrgId).not.toHaveBeenCalled()
    if (action === 'unmount') expect(subscribeTokenStored.mock.results[0].value).toHaveBeenCalledTimes(1)
  })

  it('never adopts the bridge or URL org when verified identity has no org', async () => {
    getStoredOrgId.mockReturnValue(null)
    window.history.replaceState({}, '', `/?org_id=${orgId}`)
    try {
      state = { status: 'connected', ready }
      render(<LeafPlatformScene />)
      await act(async () => {})
      expect(setStoredOrgId).not.toHaveBeenCalled()
      expect(listProjects).not.toHaveBeenCalled()
      expect(screen.getByText('Choose a workspace in Studio, then reopen this palette.')).toBeTruthy()
    } finally { window.history.replaceState({}, '', '/') }
  })

  it.each([true, false])('opens only digest-verified bytes for the bound version (%s)', async (valid) => {
    vi.stubGlobal('crypto', webcrypto)
    const bound = { ...ready, snapshotOpen: true }
    state = { status: 'connected', ready: bound }
    const bytes = new Uint8Array([97, 98, 99])
    const digest = valid ? 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad' : '0'.repeat(64)
    const read = vi.fn().mockResolvedValue({ bytes, source_sha256: digest })
    createProjectDrawingEditorTransport.mockReturnValue({ read, save: vi.fn(), restore: vi.fn() })
    bridge.openSnapshot.mockResolvedValue({ status: 'applied' })
    render(<LeafPlatformScene />)
    fireEvent.click(screen.getByRole('button', { name: 'Open in AutoCAD' }))
    expect(read).toHaveBeenCalledWith({ organization_id: orgId, project_id: projectId,
      drawing_id: drawingId, input_version_id: versionId })
    if (valid) {
      expect(await screen.findByText('Opened the saved version in AutoCAD.')).toBeTruthy()
      expect(bridge.openSnapshot).toHaveBeenCalledWith({ bytes, source_sha256: digest, versionId,
        documentId: 'project.dxf' }, bound, expect.any(Function))
    } else {
      await waitFor(() => expect(getActionStatus().textContent).toMatch(/request could not be completed/))
      expect(bridge.openSnapshot).not.toHaveBeenCalled()
    }
  })

  it('refuses a snapshot when the login changes while its bytes are being read', async () => {
    vi.stubGlobal('crypto', webcrypto)
    state = { status: 'connected', ready: { ...ready, snapshotOpen: true } }
    let finish
    const read = vi.fn(() => new Promise(resolve => { finish = resolve }))
    createProjectDrawingEditorTransport.mockReturnValue({ read, save: vi.fn(), restore: vi.fn() })
    render(<LeafPlatformScene />)
    fireEvent.click(screen.getByRole('button', { name: 'Open in AutoCAD' }))
    await act(async () => {
      window.dispatchEvent(new StorageEvent('storage', { key: 'leaf.jwt' }))
      finish({ bytes: new Uint8Array([97, 98, 99]),
        source_sha256: 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad' })
    })
    expect(bridge.openSnapshot).not.toHaveBeenCalled()
  })

  it.each([undefined, false, true])('mounts Branch tools only with runTool true (%s)', async (runTool) => {
    state = { status: 'connected', ready: { ...ready, ...(runTool === undefined ? {} : { capabilities: { planGrammarMax: 2, runTool, hostApi: 1 } }) } }
    render(<LeafPlatformScene />)
    if (runTool === true) {
      expect(await screen.findByRole('region', { name: 'Branch tools' })).toBeTruthy()
      await waitFor(() => expect(bridge.listTools).toHaveBeenCalledTimes(1))
    } else {
      expect(screen.queryByRole('region', { name: 'Branch tools' })).toBeNull()
      expect(bridge.listTools).not.toHaveBeenCalled()
    }
  })

  it('shows the production sync notice without controls or a version request', async () => {
    studioFeatureAvailable.mockImplementation((id, env) => id === 'cad.drawing-sync' ? false : studioFeature(id, env).available)
    state = { status: 'connected', ready, selectedObjectId: null }
    openProject.mockResolvedValue({ drawing_versions: [{ ...version, provenance: { source: { drawing_id: 'roof-1', version: 3 } } }] })
    render(<LeafPlatformScene />)
    expect(await screen.findByText('Sync back to AutoCAD is coming soon.')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Drawing sync' }).parentElement).toHaveAttribute('aria-label', 'Drawing sync')
    expect(screen.queryByRole('button', { name: 'Pull' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Publish/ })).not.toBeInTheDocument()
    expect(getDrawingVersions).not.toHaveBeenCalled()
    expect(pull).not.toHaveBeenCalled()
    expect(publish).not.toHaveBeenCalled()
  })

  it('shows the drawing sync row and publishes the first version', async () => {
    state = { status: 'connected', ready, selectedObjectId: null }
    openProject.mockResolvedValue({ drawing_versions: [{ ...version, provenance: { source: { drawing_id: 'roof-1', version: 3 } } }],
      drawing_artifacts: [{ drawing_id: 'other', name: 'other.dwg' }, { drawing_id: 'roof-1', name: 'roof-site.dwg' }] })
    getDrawingVersions.mockResolvedValue({ head: 3 })
    let finish
    publish.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    render(<LeafPlatformScene />)
    const button = await screen.findByRole('button', { name: 'Publish drawing' })
    expect(screen.getByTitle('roof-1').textContent).toBe('Not published from this drawing yet.')
    expect(screen.getByRole('button', { name: 'Pull' }).disabled).toBe(true)
    fireEvent.click(button)
    fireEvent.click(button)
    expect(publish).toHaveBeenCalledTimes(1)
    expect(publish).toHaveBeenCalledWith({ api: expect.any(Object), bridge: expect.any(Object), drawingStoreId: 'roof-1', cursor: null, fileName: 'roof-site.dwg' })
    expect(button.disabled).toBe(true)
    await act(async () => { finish({ cursor: 4 }) })
    expect(screen.getByRole('button', { name: 'Publish' }).disabled).toBe(false)
    expect(screen.getByRole('button', { name: 'Pull' }).disabled).toBe(false)
    expect(screen.getByText('Published as version 4.')).toBeTruthy()
    expect(screen.getByTitle('roof-1').textContent).toBe('Up to date with version 4.')
  })

  it('keeps drawing sync disabled until the mount tool list finishes', async () => {
    state = { status: 'connected', ready: { ...ready, capabilities: { planGrammarMax: 2, runTool: true, hostApi: 1 },
      syncCursor: { drawingStoreId: 'roof-1', version: 2 } } }
    openProject.mockResolvedValue({ drawing_versions: [{ ...version, provenance: { source: { drawing_id: 'roof-1', version: 3 } } }] })
    getDrawingVersions.mockResolvedValue({ head: 3 })
    let finishList
    bridge.listTools.mockImplementation(() => new Promise((resolve) => { finishList = resolve }))
    render(<LeafPlatformScene />)
    const publishButton = await screen.findByRole('button', { name: 'Publish' })
    expect(publishButton.disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Pull' }).disabled).toBe(true)
    await act(async () => { finishList({ tools: [] }) })
    expect(publishButton.disabled).toBe(false)
  })

  it.each(['pull', 'publish'])('excludes tool runs and refresh from drawing %s in both directions', async (kind) => {
    state = { status: 'connected', ready: { ...ready, capabilities: { planGrammarMax: 2, runTool: true, hostApi: 1 },
      syncCursor: { drawingStoreId: 'roof-1', version: 2 } } }
    openProject.mockResolvedValue({ drawing_versions: [{ ...version, provenance: { source: { drawing_id: 'roof-1', version: 3 } } }] })
    getDrawingVersions.mockResolvedValue({ head: 3 })
    bridge.listTools.mockResolvedValue({ tools: [{ name: 'panel-gap-check', version: '1.0.0', packageDigest: 'a'.repeat(64),
      source: 'downloaded', decision: 'accept', runnable: true, params: { type: 'object', properties: {} } }] })
    let finishRun, finishSync, finishList
    bridge.runTool = vi.fn(() => new Promise((resolve) => { finishRun = resolve }))
    const syncCommand = kind === 'pull' ? pull : publish
    syncCommand.mockImplementation(() => new Promise((resolve) => { finishSync = resolve }))
    render(<LeafPlatformScene />)
    const run = await screen.findByRole('button', { name: 'Run panel-gap-check' })
    const syncButton = await screen.findByRole('button', { name: kind === 'pull' ? 'Pull' : 'Publish' })
    const refresh = screen.getByRole('button', { name: 'Refresh tools' })
    await waitFor(() => expect(run.disabled || syncButton.disabled).toBe(false))
    fireEvent.click(syncButton)
    expect(run.disabled).toBe(true)
    expect(refresh.disabled).toBe(true)
    fireEvent.click(run)
    fireEvent.click(refresh)
    expect(bridge.runTool).not.toHaveBeenCalled()
    expect(bridge.listTools).toHaveBeenCalledTimes(1)
    await act(async () => { finishSync({ cursor: 3, applied: [3] }) })
    fireEvent.click(run)
    expect(screen.getByRole('button', { name: 'Pull' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Publish' }).disabled).toBe(true)
    fireEvent.click(syncButton)
    expect(syncCommand).toHaveBeenCalledTimes(1)
    await act(async () => { finishRun({ decision: 'accept', result: {}, resultTruncated: false }) })
    bridge.listTools.mockImplementationOnce(() => new Promise((resolve) => { finishList = resolve }))
    fireEvent.click(refresh)
    await waitFor(() => expect(bridge.listTools).toHaveBeenCalledTimes(2))
    expect(screen.getByRole('button', { name: 'Pull' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Publish' }).disabled).toBe(true)
    await act(async () => { finishList({ tools: [] }) })
    expect(screen.getByRole('button', { name: 'Publish' }).disabled).toBe(false)
  })

  it.each([
    [[], 2, 'Already up to date.'],
    [[3], 3, 'Pulled version 3 into AutoCAD.'],
    [[3, 4], 4, 'Pulled versions 3 to 4 into AutoCAD.'],
  ])('starts from the matching native cursor and reports applied versions %j', async (applied, cursor, message) => {
    state = { status: 'connected', ready: { ...ready, syncCursor: { drawingStoreId: 'roof-1', version: 2 } } }
    openProject.mockResolvedValue({ drawing_versions: [{ ...version, provenance: { source: { drawing_id: 'roof-1', version: 3 } } }] })
    getDrawingVersions.mockResolvedValue({ head: 3 })
    pull.mockResolvedValue({ cursor, applied, reason: null })
    render(<LeafPlatformScene />)
    const button = await screen.findByRole('button', { name: 'Pull' })
    expect(button.disabled).toBe(false)
    await screen.findByText('Studio has version 3. Pull to update AutoCAD.')
    fireEvent.click(button)
    await screen.findByText(message)
    expect(pull).toHaveBeenCalledWith({ api: expect.any(Object), bridge: expect.any(Object), drawingStoreId: 'roof-1', cursor: 2 })
  })

  it('ignores a cursor for a different drawing store', async () => {
    state = { status: 'connected', ready: { ...ready, syncCursor: { drawingStoreId: 'other', version: 2 } } }
    openProject.mockResolvedValue({ drawing_versions: [{ ...version, provenance: { source: { drawing_id: 'roof-1', version: 3 } } }] })
    getDrawingVersions.mockResolvedValue({ head: 3 })
    render(<LeafPlatformScene />)
    expect((await screen.findByRole('button', { name: 'Pull' })).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Publish drawing' })).toBeTruthy()
  })

  async function chooseGrantVersion() {
    state = { status: 'unbound', bindingGrantVersion: 1,
      ready: { sessionKey, sessionId: 'native-session', documentFingerprint: `sha256:${'a'.repeat(64)}` }, bindingResult: null }
    const view = render(<LeafPlatformScene />)
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    fireEvent.change(await screen.findByLabelText('Drawing version'), { target: { value: versionId } })
    return view
  }

  it('requests a grant only on Connect, shows both pending states and ignores duplicate clicks', async () => {
    let finish
    requestBindingGrant.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    await chooseGrantVersion()
    expect(requestBindingGrant).not.toHaveBeenCalled()
    const button = screen.getByRole('button', { name: 'Connect drawing' })
    fireEvent.click(button)
    fireEvent.click(button)
    expect(requestBindingGrant).toHaveBeenCalledTimes(1)
    expect(requestBindingGrant).toHaveBeenCalledWith(projectId, versionId, {
      pluginSessionId: state.ready.sessionId, documentFingerprint: state.ready.documentFingerprint,
    }, { signal: expect.any(AbortSignal) })
    expect(getActionStatus().textContent).toBe('Checking your access in Leaf Automation Studio')
    const grant = 'private-opaque-grant-never-render'
    await act(async () => { finish({ grant, expiresAt: '2026-09-26T12:00:00Z' }) })
    expect(getActionStatus().textContent).toBe('Confirm in AutoCAD')
    fireEvent.click(button)
    expect(requestBindingGrant).toHaveBeenCalledTimes(1)
    expect(bridge.bindDrawingWithGrant).toHaveBeenCalledWith(grant)
    expect(bridge.bindDrawing).not.toHaveBeenCalled()
    expect(document.body.innerHTML).not.toContain(grant)
    expect(JSON.stringify(localStorage)).not.toContain(grant)
    expect(JSON.stringify(sessionStorage)).not.toContain(grant)
  })

  it.each(['sign-out', 'workspace', 'reconnect', 'hello', 'unmount'])('aborts issuance on %s and discards a late grant', async (change) => {
    let finish
    requestBindingGrant.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    const view = await chooseGrantVersion()
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    const { signal } = requestBindingGrant.mock.calls[0][3]
    if (change === 'unmount') view.unmount()
    else if (change === 'reconnect') setBridgeState({ ...state, ready: { ...state.ready, sessionId: 'new-session' } })
    else if (change === 'hello') act(() => bridge.retryHello())
    else {
      if (change === 'sign-out') isSignedIn.mockReturnValue(false)
      else getStoredOrgId.mockReturnValue(projectId)
      view.rerender(<LeafPlatformScene />)
    }
    expect(signal.aborted).toBe(true)
    await act(async () => { finish({ grant: 'late-grant', expiresAt: 'later' }) })
    expect(bridge.bindDrawingWithGrant).not.toHaveBeenCalled()
    expect(bridge.bindDrawing).not.toHaveBeenCalled()
  })

  it.each([401, 403, 404, 422, 429, 503])('announces a typed %s failure, retains selections and retries with a fresh grant', async (status) => {
    const { BindingGrantError } = await vi.importActual('../api.js')
    const error = new BindingGrantError(status, status === 429 ? '42' : null)
    requestBindingGrant.mockRejectedValueOnce(error)
    await chooseGrantVersion()
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await waitFor(() => expect(getActionStatus().textContent).toBe(error.userMessage))
    if (status === 429) expect(error.userMessage).toContain('42 seconds')
    expect(screen.getByLabelText('Project').value).toBe(projectId)
    expect(screen.getByLabelText('Drawing version').value).toBe(versionId)
    expect(bridge.bindDrawing).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(bridge.bindDrawingWithGrant).toHaveBeenCalledWith('opaque-grant'))
    expect(requestBindingGrant).toHaveBeenCalledTimes(2)
    expect(bridge.bindDrawing).not.toHaveBeenCalled()
  })

  it('blocks retry after grant timeout until a new native ready arrives', async () => {
    await chooseGrantVersion()
    vi.useFakeTimers()
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await act(async () => {})
    await act(async () => { vi.advanceTimersByTime(60_000) })
    expect(getActionStatus().textContent).toContain('outcome is unknown')
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(true)
    expect(bridge.retryHello).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    expect(requestBindingGrant).toHaveBeenCalledTimes(1)
    setBridgeState({ ...state, ready: { ...state.ready }, bindingResult: null })
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(false)
    expect(screen.getByLabelText('Drawing version').value).toBe(versionId)
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await act(async () => {})
    expect(requestBindingGrant).toHaveBeenCalledTimes(2)
  })

  it('waits for ready after native acceptance and requests a fresh grant after native rejection', async () => {
    await chooseGrantVersion()
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await act(async () => {})
    setBridgeState({ ...state, bindingResult: 'DWG connection was not changed (cancelled).' })
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await act(async () => {})
    expect(requestBindingGrant).toHaveBeenCalledTimes(2)
    setBridgeState({ ...state, bindingResult: 'DWG connected. Starting the signed cross-probe session.' })
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    expect(requestBindingGrant).toHaveBeenCalledTimes(2)
  })

  it('offers a status check when accepted binding never sends ready, without binding twice', async () => {
    await chooseGrantVersion()
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await act(async () => {})
    vi.useFakeTimers()
    setBridgeState({ ...state, bindingResult: 'DWG connected. Starting the signed cross-probe session.' })
    act(() => vi.advanceTimersByTime(10_000))
    expect(getActionStatus().textContent).toContain('AutoCAD has not confirmed')
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Check connection status' }))
    expect(bridge.retryHello).toHaveBeenCalledTimes(1)
    expect(requestBindingGrant).toHaveBeenCalledTimes(1)
    expect(bridge.bindDrawingWithGrant).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(false)
    expect(screen.queryByRole('button', { name: 'Check connection status' })).toBeNull()
    setBridgeState({ ...state, status: 'connected', ready })
    expect(getActionStatus().textContent).toBe('DWG connected.')
    act(() => vi.advanceTimersByTime(10_000))
    expect(screen.queryByRole('button', { name: 'Check connection status' })).toBeNull()
  })

  it('retries a missing connected project name without displaying a drawing id as its name', async () => {
    listProjects.mockRejectedValueOnce(new Error('GET /api/projects -> 503'))
    state = { ...state, status: 'connected', ready }
    render(<LeafPlatformScene />)
    await act(async () => {})
    expect(screen.getByText('Drawing connected; project name unavailable.')).toBeTruthy()
    expect(screen.queryByText(`Connected to ${drawingId.slice(0, 8)}.`)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Retry project name' }))
    expect(await screen.findByText('Connected to Roof project.')).toBeTruthy()
    expect(listProjects).toHaveBeenCalledTimes(2)
  })

  it('separates the Studio recovery link from the next sentence', async () => {
    listProjects.mockResolvedValue([])
    mountUnbound()
    const link = await screen.findByRole('link', { name: 'Open Leaf Automation Studio' })
    expect(link.parentElement.textContent).toBe('Open Leaf Automation Studio. Then run LEAFPLATFORM again in AutoCAD to come back.')
  })

  it.each([401, 403, 404, 422, 429, 503])('maps HTTP %s to a safe typed grant error', async (status) => {
    const api = await vi.importActual('../api.js')
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: false, status, headers: new Headers(), json: async () => ({ grant: 'private-grant-error' }),
    })
    try {
      await expect(api.requestBindingGrant(projectId, versionId, {
        pluginSessionId: 'native-session', documentFingerprint: 'fingerprint',
      })).rejects.toMatchObject({ name: 'BindingGrantError', status, userMessage: expect.any(String) })
      expect(api.recentRequestFailures()).not.toEqual(expect.arrayContaining([expect.objectContaining({ grant: 'private-grant-error' })]))
    } finally { fetchMock.mockRestore() }
  })

  it('uses the authenticated grant endpoint with only host context and maps Retry-After', async () => {
    const api = await vi.importActual('../api.js')
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true, status: 200, json: async () => ({ grant: 'opaque', expiresAt: 'later' }),
    }).mockResolvedValueOnce({ ok: false, status: 429, headers: new Headers({ 'Retry-After': '17' }) })
    localStorage.setItem('leaf.jwt', FAKE_ACCESS_TOKEN)
    const controller = new AbortController()
    try {
      const context = { pluginSessionId: 'native-session', documentFingerprint: 'fingerprint' }
      expect(await api.requestBindingGrant(projectId, versionId, context, { signal: controller.signal })).toEqual({ grant: 'opaque', expiresAt: 'later' })
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain(`/api/projects/${projectId}/drawing-versions/${versionId}/binding-grants`)
      expect(options.headers.Authorization).toBe(`Bearer ${FAKE_ACCESS_TOKEN}`)
      expect(options.signal).toBe(controller.signal)
      expect(JSON.parse(options.body)).toEqual(context)
      expect(options.redirect).toBe('error')
      await expect(api.requestBindingGrant(projectId, versionId, context)).rejects.toMatchObject({ name: 'BindingGrantError', status: 429, message: 'Too many connection requests. Try again in 17 seconds.' })
    } finally {
      fetchMock.mockRestore()
      localStorage.removeItem('leaf.jwt')
    }
  })

  it.each([true, false])('keeps collapsed connection details in every connection state when signed in is %s', async (signedIn) => {
    isSignedIn.mockReturnValue(signedIn)
    render(<LeafPlatformScene />)
    const summary = screen.getByText('Connection details', { selector: 'summary' })
    const details = summary.closest('details')
    expect(details.open).toBe(false)
    for (const next of [
      { status: 'connecting', ready: null, helloSentAt: Date.now() },
      { status: 'unbound', ready: { sessionKey } },
      { status: 'connected', ready },
      { status: 'unavailable', ready: null },
    ]) {
      setBridgeState(next)
      await act(async () => {})
      expect(screen.getAllByText('Connection details', { selector: 'summary' })).toEqual([summary])
      expect(details.open).toBe(false)
    }
  })

  it('announces signed bridge selection updates separately from command outcomes', async () => {
    state = { status: 'connected', ready, selectedObjectId: null, selectedHandles: null }
    render(<LeafPlatformScene />)
    await screen.findByText('Connected to Roof project.', { selector: 'section p' })
    const selection = screen.getByRole('status', { name: 'Selection' })
    const action = getActionStatus()
    expect(selection.getAttribute('aria-live')).toBe('polite')
    expect(selection.getAttribute('aria-atomic')).toBe('true')
    expect(selection.textContent).toBe('')
    expect(action.textContent).toBe('DWG connected.')
    setBridgeState({ ...state, selectedObjectId: '4A5' })
    expect(selection.textContent).toBe('Selected object: 4A5')
    expect(action.textContent).toBe('DWG connected.')
    setBridgeState({ ...state, lastCommand: { action: 'focus', status: 'applied' } })
    expect(action.textContent).toBe('Zoomed to the selection in AutoCAD.')
    expect(selection.textContent).toBe('Selected object: 4A5')
    setBridgeState({ ...state, selectedObjectId: null, selectedHandles: ['4A6', '4A7'] })
    expect(screen.getByRole('status', { name: 'Selection' })).toBe(selection)
    expect(selection.textContent).toBe('2 objects selected (4A6, 4A7)')
    expect(action.textContent).toBe('Zoomed to the selection in AutoCAD.')
    setBridgeState({ ...state, selectedHandles: null })
    expect(selection.textContent).toBe('')
    expect(action.textContent).toBe('Zoomed to the selection in AutoCAD.')
  })

  it('explains how to open the palette when WebView is unavailable', () => {
    render(<LeafPlatformScene />)
    expect(screen.getByText('This page connects an AutoCAD drawing to a drawing version in your Leaf Automation Studio workspace.')).toBeTruthy()
    expect(screen.getByText(/LEAFPLATFORM command/)).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Back to Studio' }).getAttribute('href')).toBe('/app')
    expect(bridge.start).toHaveBeenCalledTimes(1)
  })

  it('shows a connecting status', () => {
    state = { status: 'connecting', ready: null, selectedObjectId: null }
    render(<LeafPlatformScene />)
    expect(getActionStatus().textContent).toBe('Waiting for AutoCAD.')
  })

  it('offers sign in for an unbound DWG when signed out', async () => {
    isSignedIn.mockReturnValue(false)
    mountUnbound()
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await waitFor(() => expect(login).toHaveBeenCalledTimes(1))
    expect(listProjects).not.toHaveBeenCalled()
    expect(document.body.innerHTML).not.toContain(sessionKey)
  })

  it('waits for Connect drawing before sending one binding request with the chosen UUIDs', async () => {
    mountUnbound()
    const project = await screen.findByLabelText('Project')
    expect(listProjects).toHaveBeenCalledWith(orgId)
    fireEvent.change(project, { target: { value: projectId } })
    const versions = await screen.findByLabelText('Drawing version')
    expect(openProject).toHaveBeenCalledWith(projectId, orgId)
    fireEvent.change(versions, { target: { value: versionId } })
    await act(async () => {})
    expect(bridge.bindDrawing).not.toHaveBeenCalled()
    const connect = screen.getByRole('button', { name: 'Connect drawing' })
    expect(connect.disabled).toBe(false)
    fireEvent.click(connect)
    fireEvent.click(connect)
    await waitFor(() => expect(bridge.bindDrawing).toHaveBeenCalledTimes(1))
    expect(bridge.bindDrawing).toHaveBeenCalledWith({ platformTenantId: orgId, projectId, drawingId, drawingVersionId: versionId })
    expect(requestBindingGrant).not.toHaveBeenCalled()
    setBridgeState({ ...state, bindingResult: 'Waiting for confirmation in AutoCAD.' })
    expect(screen.getByText('Waiting for confirmation in AutoCAD.')).toBeTruthy()
    expect(connect.disabled).toBe(true)
    screen.getByRole('heading', { level: 1 }).focus()
    setBridgeState({ ...state, bindingResult: 'DWG connection was not changed (cancelled).' })
    expect(screen.getByText('DWG connection was not changed (cancelled).')).toBeTruthy()
    expect(connect.disabled).toBe(false)
    expect(document.activeElement).toBe(connect)
    expect(document.body.innerHTML).not.toContain(sessionKey)
  })

  it('offers only complete UUID versions in the selected workspace and project', async () => {
    openProject.mockResolvedValue({ drawing_versions: [
      version, { ...version, version_id: 'not-a-uuid' },
      { ...version, drawing_id: undefined },
      { ...version, org_id: projectId }, { ...version, project_id: orgId },
    ] })
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    const picker = await screen.findByLabelText('Drawing version')
    expect(picker.options.length).toBe(2)
    expect(picker.options[1].value).toBe(versionId)
  })

  it.each([
    ['Roof plan', '2026-09-25T12:34:56Z', 'Roof plan, 2026-09-25'],
    ['Roof plan', undefined, 'Roof plan'],
    [undefined, '2026-09-25T12:34:56Z', 'Drawing 33333333, 2026-09-25'],
    [undefined, undefined, 'Drawing 33333333'],
    [42, 'invalid-date', 'Drawing 33333333'],
    ['', null, 'Drawing 33333333'],
  ])('labels versions with drawing name %s and date %s', async (name, created_at, label) => {
    openProject.mockResolvedValue({
      drawing_versions: [{ ...version, created_at }],
      drawing_artifacts: [{ drawing_id: projectId, name: 'Other drawing' }, { drawing_id: drawingId, name }],
    })
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    const picker = await screen.findByLabelText('Drawing version')
    expect(picker.options[1].textContent).toBe(`Version 3: ${label}`)
    expect(picker.options[1].value).toBe(versionId)
  })

  it.each([
    ['Roof project', 'Roof plan', 'Roof project / Roof plan'],
    [null, null, 'Untitled project / Drawing 33333333'],
  ])('summarizes the chosen connection with project %s and drawing %s', async (name, drawing, summary) => {
    listProjects.mockResolvedValue([{ project_id: projectId, name }])
    openProject.mockResolvedValue({ drawing_versions: [version], drawing_artifacts: [{ drawing_id: drawingId, name: drawing }] })
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    const picker = await screen.findByLabelText('Drawing version')
    expect(screen.queryByText(/You cannot change this from the palette later/)).toBeNull()
    fireEvent.change(picker, { target: { value: versionId } })
    const text = screen.getByText(`Connect this DWG to ${summary} / Version 3. You cannot change this from the palette later.`)
    expect(text.nextElementSibling).toBe(screen.getByRole('button', { name: 'Connect drawing' }))
    fireEvent.change(picker, { target: { value: '' } })
    expect(screen.queryByText(/You cannot change this from the palette later/)).toBeNull()
  })

  it('loads the bound drawing identity once and does not move focus for selection or catalog updates', async () => {
    let finish
    openProject.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    state = { status: 'connected', ready, selectedObjectId: 'panel:A1' }
    render(<LeafPlatformScene />)
    const select = screen.getByRole('button', { name: 'Select' })
    select.focus()
    await screen.findByText('Connected to Roof project.', { selector: 'section p' })
    expect(document.activeElement).toBe(select)
    await act(async () => { finish({
      drawing_versions: [{ ...version, version_id: orgId, seq: 9 }, version],
      drawing_artifacts: [{ drawing_id: drawingId, name: 'Roof plan' }],
    }) })
    expect(screen.getByText('Roof plan')).toBeTruthy()
    expect(document.activeElement).toBe(select)
    setBridgeState({ ...state, ready: { ...ready }, selectedObjectId: 'panel:A2' })
    await act(async () => {})
    expect(document.activeElement).toBe(select)
    expect(openProject).toHaveBeenCalledTimes(1)
    expect(openProject).toHaveBeenCalledWith(projectId, orgId)
  })

  it.each(['failure', 'missing'])('omits the bound version line quietly on %s', async (result) => {
    if (result === 'failure') openProject.mockRejectedValue(new Error('private catalog error'))
    else openProject.mockResolvedValue({ drawing_versions: [{ ...version, version_id: orgId }] })
    state = { status: 'connected', ready, selectedObjectId: null }
    render(<LeafPlatformScene />)
    await act(async () => {})
    expect(screen.queryByText('Drawing 33333333')).toBeNull()
    expect(getActionStatus().textContent).toBe('DWG connected.')
    expect(document.body.textContent).not.toContain('private catalog error')
  })

  it('focuses the heading only after a user-initiated bind becomes connected', async () => {
    mountUnbound()
    const region = getActionStatus()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    fireEvent.change(await screen.findByLabelText('Drawing version'), { target: { value: versionId } })
    const heading = screen.getByRole('heading', { level: 1 })
    expect(heading.getAttribute('tabindex')).toBe('-1')
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await act(async () => {})
    setBridgeState({ ...state, bindingResult: 'DWG connected. Starting the signed cross-probe session.' })
    expect(document.activeElement).not.toBe(heading)
    setBridgeState({ status: 'connected', ready, selectedObjectId: null })
    expect(document.activeElement).toBe(heading)
    await act(async () => {})
    expect(document.activeElement).toBe(heading)
    expect(screen.getAllByText('Connected to Roof project.')).toHaveLength(1)
    expect(getActionStatus()).toBe(region)
    expect(region.textContent).toBe('DWG connected.')
  })

  it('disables selection actions until an object is selected', async () => {
    state = { status: 'connected', ready, selectedObjectId: null }
    render(<LeafPlatformScene />)
    expect(screen.getByRole('button', { name: 'Select' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Zoom to' }).disabled).toBe(true)
    setBridgeState({ ...state, selectedObjectId: 'panel:A1' })
    expect(screen.getByText('panel:A1')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Select' }))
    await waitFor(() => expect(bridge.focusObject).toHaveBeenCalledWith('panel:A1', 'select'))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Zoom to' }).disabled).toBe(false))
    fireEvent.click(screen.getByRole('button', { name: 'Zoom to' }))
    await waitFor(() => expect(bridge.focusObject).toHaveBeenCalledWith('panel:A1', 'focus'))
    expect(document.body.innerHTML).not.toContain(sessionKey)
  })

  it.each([
    [['2F4A'], 'Selected object: 2F4A'],
    [['2F4A', '2F4B', '2F4C'], '3 objects selected (2F4A, 2F4B, 2F4C)'],
    [['2F4A', '2F4B', '2F4C', '2F4D', '2F4E'], '5 objects selected (2F4A, 2F4B, 2F4C, and 2 more)'],
  ])('shows handle selection %j and sends handles for drawing actions', async (objectHandles, label) => {
    state = { status: 'connected', ready, selectedObjectId: null, selectedHandles: objectHandles }
    render(<LeafPlatformScene />)
    expect(screen.getByText((_, element) => element.tagName === 'P' && element.textContent === label)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Select' }).disabled).toBe(false)
    expect(screen.getByRole('button', { name: 'Zoom to' }).disabled).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Zoom to' }))
    await waitFor(() => expect(bridge.focusObject).toHaveBeenCalledWith({ objectHandles }, 'focus'))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Select' }).disabled).toBe(false))
    fireEvent.click(screen.getByRole('button', { name: 'Select' }))
    await waitFor(() => expect(bridge.focusObject).toHaveBeenCalledWith({ objectHandles }, 'select'))
    setBridgeState({ ...state, selectedHandles: null })
    expect(screen.getByText('Select objects in your AutoCAD drawing to use these buttons.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Select' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Zoom to' }).disabled).toBe(true)
  })

  it('offers no actions for a DWG in another workspace', () => {
    state = { status: 'connected', ready: { ...ready, platformTenantId: projectId }, selectedObjectId: 'panel:A1' }
    render(<LeafPlatformScene />)
    expect(screen.getByText(/belongs to another workspace/)).toBeTruthy()
    expectStudioRecovery()
    expect(openProject).not.toHaveBeenCalled()
    for (const name of ['Select', 'Zoom to', 'Connect drawing', 'Try again']) {
      expect(screen.queryByRole('button', { name })).toBeNull()
    }
    const copy = screen.getByRole('button', { name: 'Copy connection details' })
    expect(screen.getAllByRole('button')).toEqual([copy])
    expect(copy.closest('details')).toBe(screen.getByText('Connection details', { selector: 'summary' }).closest('details'))
    expect(document.body.innerHTML).not.toContain(sessionKey)
  })

  it.each([null, orgId, projectId])('offers sign in for a connected DWG when signed out with stored org %s', async (storedOrgId) => {
    isSignedIn.mockReturnValue(false)
    getStoredOrgId.mockReturnValue(storedOrgId)
    state = { status: 'connected', ready, selectedObjectId: 'panel:A1' }
    render(<LeafPlatformScene />)
    expect(screen.getByText('This DWG is connected. Sign in to use this connection.')).toBeTruthy()
    expect(screen.queryByText(/belongs to another workspace/)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Select' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Zoom to' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await waitFor(() => expect(login).toHaveBeenCalledTimes(1))
    expect(listProjects).not.toHaveBeenCalled()
    expect(bridge.focusObject).not.toHaveBeenCalled()
    expect(openProject).not.toHaveBeenCalled()
    expect(document.body.innerHTML).not.toContain(sessionKey)
  })

  it.each([null, '', 'invalid'])('asks for a workspace for a connected DWG with invalid stored org %s', (storedOrgId) => {
    getStoredOrgId.mockReturnValue(storedOrgId)
    state = { status: 'connected', ready, selectedObjectId: 'panel:A1' }
    render(<LeafPlatformScene />)
    expect(screen.getByText('Choose a workspace in Studio, then reopen this palette.')).toBeTruthy()
    expectStudioRecovery()
    expect(openProject).not.toHaveBeenCalled()
    expect(screen.queryByText(/belongs to another workspace/)).toBeNull()
    for (const name of ['Select', 'Zoom to', 'Connect drawing', 'Try again']) {
      expect(screen.queryByRole('button', { name })).toBeNull()
    }
    const copy = screen.getByRole('button', { name: 'Copy connection details' })
    expect(screen.getAllByRole('button')).toEqual([copy])
    expect(copy.closest('details')).toBe(screen.getByText('Connection details', { selector: 'summary' }).closest('details'))
    expect(listProjects).not.toHaveBeenCalled()
    expect(document.body.innerHTML).not.toContain(sessionKey)
  })

  it('loads the bound project name for a connected DWG in the current workspace', async () => {
    state = { status: 'connected', ready, selectedObjectId: null }
    render(<LeafPlatformScene />)
    expect(await screen.findByText('Connected to Roof project.', { selector: 'section p' })).toBeTruthy()
    expect(listProjects).toHaveBeenCalledWith(orgId)
    expect(openProject).toHaveBeenCalledTimes(1)
    expect(openProject).toHaveBeenCalledWith(projectId, orgId)
    expect(document.body.innerHTML).not.toContain(sessionKey)
  })

  it('explains a missing project name and offers a lookup retry', async () => {
    listProjects.mockResolvedValue([{ project_id: orgId, name: 'Another project' }])
    state = { status: 'connected', ready, selectedObjectId: null }
    render(<LeafPlatformScene />)
    await act(async () => {})
    expect(listProjects).toHaveBeenCalledWith(orgId)
    expect(screen.getByText('Drawing connected; project name unavailable.', { selector: 'section p' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Retry project name' })).toBeTruthy()
    expect(screen.queryByText(`Connected to ${drawingId.slice(0, 8)}.`)).toBeNull()
    expect(screen.queryByText('Connected to Another project.')).toBeNull()
  })

  it('explains a missing workspace without requesting projects', () => {
    getStoredOrgId.mockReturnValue(null)
    mountUnbound()
    expect(screen.getByText(/Choose a workspace in Studio/)).toBeTruthy()
    expectStudioRecovery()
    expect(listProjects).not.toHaveBeenCalled()
  })

  it.each([[[]], [null]])('handles an empty or missing project list', async (projects) => {
    listProjects.mockResolvedValue(projects)
    mountUnbound()
    expect(await screen.findByText('This workspace has no projects yet.')).toBeTruthy()
    expectStudioRecovery()
  })

  it('keeps API error details out of the palette', async () => {
    listProjects.mockRejectedValue(new Error('private raw stack detail'))
    mountUnbound()
    expect(await screen.findByText(/Projects could not be loaded/)).toBeTruthy()
    expect(document.body.textContent).not.toContain('private raw stack detail')
  })

  it.each([{}, { drawing_versions: [] }])('handles missing or empty versions', async (result) => {
    openProject.mockResolvedValue(result)
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    expect(await screen.findByText(/no drawing versions available/)).toBeTruthy()
    expectStudioRecovery()
  })

  it('handles version request failure without raw errors', async () => {
    openProject.mockRejectedValue(new Error('private response'))
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    expect(await screen.findByText(/Drawing versions could not be loaded/)).toBeTruthy()
    expect(document.body.textContent).not.toContain('private response')
  })

  it('retains the version and allows retry after a failed bind', async () => {
    bridge.bindDrawing.mockRejectedValue(new Error('private host error'))
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    fireEvent.change(await screen.findByLabelText('Drawing version'), { target: { value: versionId } })
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    expect(await screen.findByText(/drawing could not be connected/)).toBeTruthy()
    expect(screen.getByLabelText('Drawing version').value).toBe(versionId)
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(false)
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Connect drawing' }))
    expect(document.body.textContent).not.toContain('private host error')
  })

  it('unsubscribes and stops when the scene leaves', () => {
    const unsubscribe = vi.fn()
    bridge.subscribe.mockImplementation((fn) => { fn(state); return unsubscribe })
    const { unmount } = render(<LeafPlatformScene />)
    unmount()
    expect(unsubscribe).toHaveBeenCalledTimes(1)
    expect(bridge.stop).toHaveBeenCalledTimes(1)
  })

  it('keeps the command status region mounted through every connection state', async () => {
    render(<LeafPlatformScene />)
    const region = getActionStatus()
    expect(region.tagName).toBe('P')
    expect(region.className).toBe('leaf-platform-status')
    expect(region.getAttribute('aria-live')).toBe('polite')
    expect(region.textContent).toBe('')
    for (const next of [
      { status: 'connecting', ready: null, helloSentAt: Date.now() },
      { status: 'unbound', ready: { sessionKey }, bindingResult: null },
      { status: 'connected', ready, selectedObjectId: null },
      { status: 'unavailable', ready: null },
    ]) {
      setBridgeState(next)
      await act(async () => {})
      expect(screen.getAllByRole('status').filter((region) => region.getAttribute('aria-live') === 'polite')).toHaveLength(2)
      expect(getActionStatus()).toBe(region)
    }
    expect(region.textContent).toBe('')
  })

  it('times out hello after ten seconds and restarts the timer on Try again', async () => {
    vi.useFakeTimers()
    state = { status: 'connecting', ready: null, helloSentAt: Date.now() }
    render(<LeafPlatformScene />)
    await act(async () => { vi.advanceTimersByTime(9999) })
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    await act(async () => { vi.advanceTimersByTime(1) })
    expect(getActionStatus().textContent).toBe('AutoCAD has not answered yet. Check that AutoCAD is open, then try again.')
    expect(screen.getByText('Connection details', { selector: 'summary' }).closest('details').open).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(bridge.retryHello).toHaveBeenCalledTimes(1)
    expect(getActionStatus().textContent).toBe('Waiting for AutoCAD.')
    await act(async () => { vi.advanceTimersByTime(9999) })
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    await act(async () => { vi.advanceTimersByTime(1) })
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
    setBridgeState({ status: 'connected', ready, selectedObjectId: null })
    await act(async () => { vi.advanceTimersByTime(10_000) })
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    expect(getActionStatus().textContent).toBe('DWG connected.')
  })

  it('retries projects after a catalog error', async () => {
    listProjects.mockRejectedValueOnce(new Error('offline'))
    mountUnbound()
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }))
    expect(await screen.findByLabelText('Project')).toBeTruthy()
    expect(listProjects).toHaveBeenCalledTimes(2)
    expect(listProjects).toHaveBeenLastCalledWith(orgId)
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    expect(screen.getAllByRole('status').filter((region) => region.getAttribute('aria-live') === 'polite')).toHaveLength(2)
  })

  it('retries versions for the selected project without toggling the select', async () => {
    openProject.mockRejectedValueOnce(new Error('offline'))
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }))
    expect(await screen.findByLabelText('Drawing version')).toBeTruthy()
    expect(screen.getByLabelText('Project').value).toBe(projectId)
    expect(openProject).toHaveBeenCalledTimes(2)
    expect(openProject).toHaveBeenLastCalledWith(projectId, orgId)
    expect(listProjects).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it('times out a bind, retains the choice and resyncs once without repeating the bind', async () => {
    bridge.bindDrawing.mockImplementation(() => new Promise(() => {}))
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    fireEvent.change(await screen.findByLabelText('Drawing version'), { target: { value: versionId } })
    vi.useFakeTimers()
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await act(async () => { vi.advanceTimersByTime(59_999) })
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(true)
    expect(bridge.retryHello).not.toHaveBeenCalled()
    screen.getByRole('heading', { level: 1 }).focus()
    await act(async () => { vi.advanceTimersByTime(1) })
    expect(getActionStatus().textContent).toBe('AutoCAD did not answer. Look for a confirmation window in AutoCAD, then try again.')
    expect(screen.getByRole('button', { name: 'Connect drawing' }).disabled).toBe(false)
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Connect drawing' }))
    expect(screen.getByLabelText('Project').disabled).toBe(false)
    expect(screen.getByLabelText('Drawing version').value).toBe(versionId)
    expect(bridge.retryHello).toHaveBeenCalledTimes(1)
    setBridgeState({ ...state, ready: { ...state.ready }, bindingResult: null })
    expect(getActionStatus().textContent).toBe('AutoCAD did not answer. Look for a confirmation window in AutoCAD, then try again.')
    await act(async () => { vi.advanceTimersByTime(120_000) })
    expect(bridge.retryHello).toHaveBeenCalledTimes(1)
    expect(bridge.bindDrawing).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    expect(bridge.bindDrawing).toHaveBeenCalledTimes(2)
  })

  it('cancels the bind timeout when a result arrives', async () => {
    mountUnbound()
    fireEvent.change(await screen.findByLabelText('Project'), { target: { value: projectId } })
    fireEvent.change(await screen.findByLabelText('Drawing version'), { target: { value: versionId } })
    vi.useFakeTimers()
    fireEvent.click(screen.getByRole('button', { name: 'Connect drawing' }))
    await act(async () => {})
    setBridgeState({ ...state, bindingResult: 'DWG connection was not changed (cancelled).' })
    await act(async () => { vi.advanceTimersByTime(60_000) })
    expect(bridge.retryHello).not.toHaveBeenCalled()
    expect(getActionStatus().textContent).toBe('DWG connection was not changed (cancelled).')
  })

  it.each([
    ['applied', null, 'Zoomed to the selection in AutoCAD.'],
    ['stale', 'stale_document', 'This drawing changed in AutoCAD. Select the objects again.'],
    ['rejected', 'selection_apply_failed', 'AutoCAD could not find those objects. Select them again in AutoCAD.'],
    ['rejected', 'no_active_document', 'AutoCAD did not run that request (no active document).'],
    ['unknown', 'timeout', 'AutoCAD did not answer. Check AutoCAD, then try again.'],
    ['superseded', null, ''],
  ])('keeps Zoom pending until the %s outcome and announces the result', async (status, reason, message) => {
    let finish
    bridge.focusObject.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    state = { status: 'connected', ready, selectedObjectId: 'panel:A1' }
    render(<LeafPlatformScene />)
    await screen.findByText('Connected to Roof project.', { selector: 'section p' })
    fireEvent.click(screen.getByRole('button', { name: 'Zoom to' }))
    expect(screen.getByRole('button', { name: 'Zooming...' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Select' }).disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Zooming...' }))
    expect(bridge.focusObject).toHaveBeenCalledTimes(1)
    await act(async () => { finish({ action: 'focus', status, reason }) })
    expect(getActionStatus().textContent).toBe(message)
    expect(screen.getByRole('button', { name: 'Zoom to' }).disabled).toBe(false)
    expect(screen.getByRole('button', { name: 'Select' }).disabled).toBe(false)
    expect(screen.getAllByRole('status').filter((region) => region.getAttribute('aria-live') === 'polite')).toHaveLength(2)
  })

  it.each([
    ['Roof project', 'Connected to Roof project.'],
    [null, 'Drawing connected; project name unavailable.'],
  ])('keeps the connection label visible after rejected Zoom with project name %s', async (name, connectionText) => {
    listProjects.mockResolvedValue([{ project_id: projectId, name }])
    bridge.focusObject.mockResolvedValue({ action: 'focus', status: 'rejected', reason: 'selection_apply_failed' })
    state = { status: 'connected', ready, selectedObjectId: 'panel:A1' }
    render(<LeafPlatformScene />)
    await act(async () => {})
    const connection = screen.getByText(connectionText, { selector: 'section p' })
    const region = getActionStatus()
    fireEvent.click(screen.getByRole('button', { name: 'Zoom to' }))
    await waitFor(() => expect(region.textContent).toBe('AutoCAD could not find those objects. Select them again in AutoCAD.'))
    expect(screen.getByText(connectionText)).toBe(connection)
    const detail = name ? connection.nextElementSibling : screen.getByRole('button', { name: 'Retry project name' }).nextElementSibling
    expect(detail.textContent).toBe('Drawing 33333333')
    expect(detail.nextElementSibling.textContent).toBe('Selected object: panel:A1')
    expect(region).not.toBe(connection)
    for (const element of [connection, region]) {
      expect(element.hidden).toBe(false)
      expect(getComputedStyle(element).display).not.toBe('none')
      expect(getComputedStyle(element).visibility).toBe('visible')
    }
    expect(screen.getAllByRole('status').filter((region) => region.getAttribute('aria-live') === 'polite')).toHaveLength(2)
  })

  it('shows Selecting until the host applies selection', async () => {
    let finish
    bridge.focusObject.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    state = { status: 'connected', ready, selectedHandles: ['2F4A'] }
    render(<LeafPlatformScene />)
    await screen.findByText('Connected to Roof project.', { selector: 'section p' })
    fireEvent.click(screen.getByRole('button', { name: 'Select' }))
    expect(screen.getByRole('button', { name: 'Selecting...' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Zoom to' }).disabled).toBe(true)
    await act(async () => { finish({ action: 'select', status: 'applied', reason: null }) })
    expect(getActionStatus().textContent).toBe('Selected in AutoCAD.')
  })

  it('reports action errors in the persistent region and releases the controls', async () => {
    bridge.focusObject.mockRejectedValue(new Error('private signing error'))
    state = { status: 'connected', ready, selectedObjectId: 'panel:A1' }
    render(<LeafPlatformScene />)
    await screen.findByText('Connected to Roof project.', { selector: 'section p' })
    fireEvent.click(screen.getByRole('button', { name: 'Zoom to' }))
    await waitFor(() => expect(getActionStatus().textContent).toBe('The request could not be completed. Please try again.'))
    expect(screen.getByRole('button', { name: 'Zoom to' }).disabled).toBe(false)
    expect(document.body.textContent).not.toContain('private signing error')
  })
})
