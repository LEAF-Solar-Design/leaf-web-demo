import { describe, expect, it, vi } from 'vitest'
import { createWorkspaceController, WORKSPACE_ORG_KEY } from './createWorkspaceController.js'
import { serviceSession, authorityStorage } from '../../lib/serviceAuthSession.js'
import { createProject as apiCreateProject } from '../../api.js'
import { createProjectFromDrawing } from '../../workspace/createProjectFromDrawing.js'
import { openCurrentSolarDrawingVersion } from '../../App.jsx'

describe('explicit current Solar drawing recovery', () => {
  const id = (digit) => `${digit.repeat(8)}-${digit.repeat(4)}-4${digit.repeat(3)}-8${digit.repeat(3)}-${digit.repeat(12)}`
  const binding = { kind: 'project', organization_id: id('1'), project_id: id('2'),
    drawing_id: id('3'), input_version_id: id('4') }
  const head = id('5')
  const row = (version_id, seq, changes = {}) => ({ version_id, seq, org_id: binding.organization_id,
    project_id: binding.project_id, drawing_id: binding.drawing_id, ...changes })
  const workspace = (rows) => ({ project: { project_id: binding.project_id, org_id: binding.organization_id }, drawing_versions: rows })
  async function recoveryFixture() {
    const callbacks = { onCanonicalVersionSelected: vi.fn() }
    const h = setup({ storage: mapStorage([[WORKSPACE_ORG_KEY, binding.organization_id]]), callbacks })
    h.services.openProject.mockResolvedValue(workspace([row(binding.input_version_id, 4)]))
    await h.controller.openProject(binding.project_id)
    h.services.openProject.mockResolvedValue(workspace([row(binding.input_version_id, 4), row(head, 5),
      row(id('6'), 999, { drawing_id: id('7') })]))
    h.client = { readContext: vi.fn(async () => ({ ok: true, data: { context: {
      organization_id: binding.organization_id, project_id: binding.project_id, drawing_id: binding.drawing_id,
      input_version_id: binding.input_version_id, head_version_id: head, is_head: false } } })),
      submitRun: vi.fn(), commit: vi.fn() }
    h.callbacks = callbacks
    callbacks.onCanonicalVersionSelected.mockClear()
    return h
  }

  it('recovers a committed head after an ambiguous publication using only reads and selection', async () => {
    const h = await recoveryFixture()
    expect(h.controller.getSnapshot().canonicalVersionId).toBe(binding.input_version_id)
    const result = await openCurrentSolarDrawingVersion(h.controller, h.client, binding, () => true)
    expect(result).toEqual({ ok: true, binding: { ...binding, input_version_id: head } })
    expect(h.controller.getSnapshot().canonicalVersionId).toBe(head)
    expect(h.callbacks.onCanonicalVersionSelected).toHaveBeenCalledExactlyOnceWith(head)
    expect(h.client.readContext).toHaveBeenCalledExactlyOnceWith()
    expect(h.client.submitRun).not.toHaveBeenCalled()
    expect(h.client.commit).not.toHaveBeenCalled()
    expect(h.services.createProject).not.toHaveBeenCalled()
  })

  it('refreshes a saved historical open without opting into recovery', async () => {
    const h = await recoveryFixture()
    await h.controller.rehydrate()
    expect(h.controller.getSnapshot().canonicalVersionId).toBe(binding.input_version_id)
    expect(h.callbacks.onCanonicalVersionSelected).not.toHaveBeenCalled()
    expect(h.client.readContext).not.toHaveBeenCalled()
  })

  it('preserves an explicit historical open even after the current head was selected', async () => {
    const h = await recoveryFixture()
    await openCurrentSolarDrawingVersion(h.controller, h.client, binding, () => true)
    await h.controller.openProject(binding.project_id, binding)
    expect(h.controller.getSnapshot().canonicalVersionId).toBe(binding.input_version_id)
    await h.controller.rehydrate()
    expect(h.controller.getSnapshot().canonicalVersionId).toBe(binding.input_version_id)
  })

  it('does not override a selection changed while the workspace refresh is pending', async () => {
    const h = await recoveryFixture()
    const pending = deferred()
    const refreshed = await h.services.openProject()
    h.services.openProject.mockReturnValue(pending.promise)
    const recovery = openCurrentSolarDrawingVersion(h.controller, h.client, binding, () => true)
    h.controller.selectCanonicalVersion(id('6'))
    h.callbacks.onCanonicalVersionSelected.mockClear()
    pending.resolve(refreshed)
    expect((await recovery).ok).toBe(false)
    expect(h.controller.getSnapshot().canonicalVersionId).toBe(id('6'))
    expect(h.client.readContext).not.toHaveBeenCalled()
    expect(h.callbacks.onCanonicalVersionSelected).not.toHaveBeenCalled()
  })

  it.each(['missing', 'foreign drawing', 'foreign org', 'foreign project', 'unreadable', 'failed refresh'])(
    'retains history when the authoritative head is %s', async (variant) => {
      const h = await recoveryFixture()
      if (variant === 'failed refresh') h.services.openProject.mockRejectedValue(new Error('offline'))
      else if (variant === 'unreadable') h.client.readContext.mockResolvedValue({ ok: false })
      else {
        const changes = variant === 'foreign drawing' ? { drawing_id: id('7') }
          : variant === 'foreign org' ? { org_id: id('7') }
            : variant === 'foreign project' ? { project_id: id('7') } : { version_id: id('7') }
        h.services.openProject.mockResolvedValue(workspace([row(binding.input_version_id, 4), row(head, 5, changes)]))
      }
      const result = await openCurrentSolarDrawingVersion(h.controller, h.client, binding, () => true)
      expect(result.ok).toBe(false)
      expect(result.reason).toMatch(/could not/)
      expect(h.controller.getSnapshot().canonicalVersionId).toBe(binding.input_version_id)
      expect(h.callbacks.onCanonicalVersionSelected).not.toHaveBeenCalled()
      expect(h.client.submitRun).not.toHaveBeenCalled()
      expect(h.client.commit).not.toHaveBeenCalled()
    })

  it.each(['project', 'organization', 'drawing', 'selection', 'selection round trip', 'scope'])(
    'invalidates recovery after a %s change during the asynchronous read', async (variant) => {
      const h = await recoveryFixture()
      const pending = deferred()
      const answer = await h.client.readContext()
      h.client.readContext.mockReturnValue(pending.promise)
      let current = true
      const recovery = openCurrentSolarDrawingVersion(h.controller, h.client, binding, () => current)
      // Wait until rehydration has settled and the authoritative context read is pending.
      await Promise.resolve()
      await Promise.resolve()
      if (variant === 'project') await h.controller.openProject(id('8'))
      if (variant === 'organization') h.controller.adoptOrgId(id('8'))
      if (variant === 'drawing' || variant === 'selection' || variant === 'selection round trip') {
        h.controller.selectCanonicalVersion(id('6'))
        if (variant === 'selection round trip') h.controller.selectCanonicalVersion(binding.input_version_id)
      }
      if (variant === 'scope') current = false
      const selected = h.controller.getSnapshot().canonicalVersionId
      h.callbacks.onCanonicalVersionSelected.mockClear()
      pending.resolve(answer)
      expect((await recovery).ok).toBe(false)
      expect(h.controller.getSnapshot().canonicalVersionId).toBe(selected)
      expect(h.callbacks.onCanonicalVersionSelected).not.toHaveBeenCalled()
      expect(h.client.submitRun).not.toHaveBeenCalled()
      expect(h.client.commit).not.toHaveBeenCalled()
    })
})

describe('fresh project creation', () => {
  const project = { project_id: 'p1', name: 'Maple' }
  const response = (created) => new Response(JSON.stringify({ project, created }), { status: 200 })

  it.each([
    ['exact duplicate', 'Maple', [project]],
    ['normalized spelling', '  MAPLE  ', [project]],
    ['server replay absent from the list', 'Maple', []],
  ])('rejects %s before opening, importing, persisting or reporting success', async (_case, name, projects) => {
    const onProjectCreated = vi.fn()
    const onWorkspaceOpened = vi.fn()
    const { controller, services, storage } = setup({
      callbacks: { onProjectCreated, onWorkspaceOpened }, formatError: () => 'Generic error.',
    })
    services.listProjects.mockResolvedValue(projects)
    await controller.loadProjects()
    await controller.openProject('current')
    services.openProject.mockClear()
    onWorkspaceOpened.mockClear()
    storage.setItem.mockClear()
    const before = controller.getSnapshot()
    const importUpload = vi.fn()
    services.createProject.mockImplementation(apiCreateProject)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response(false)))
    try {
      expect(await createProjectFromDrawing({ name,
        source: { drawingId: 'u-0123456789', version: 1, name: 'site.dwg' }, importUpload,
        createProject: (draft) => controller.createProject(draft, { requireCreated: true }),
      })).toBeNull()
      expect(services.createProject).toHaveBeenCalledWith(name.trim(), 'stored-org', { requireCreated: true })
      expect(controller.getSnapshot()).toMatchObject({ openProjectId: before.openProjectId,
        workspace: before.workspace, projects, projectBusy: false,
        projectDraftError: expect.stringMatching(/Choose a different name.*open the existing project/),
      })
      expect(services.openProject).not.toHaveBeenCalled()
      expect(importUpload).not.toHaveBeenCalled()
      expect(storage.setItem).not.toHaveBeenCalled()
      expect(onProjectCreated).not.toHaveBeenCalled()
      expect(onWorkspaceOpened).not.toHaveBeenCalled()
    } finally { controller.dispose(); vi.unstubAllGlobals() }
  })

  it.each([true, false])('opens and reports success for an allowed create (created:%s)', async (created) => {
    const onProjectCreated = vi.fn()
    const { controller, services } = setup({ callbacks: { onProjectCreated } })
    services.createProject.mockImplementation(apiCreateProject)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response(created)))
    try {
      expect(await controller.createProject('Maple', { requireCreated: created })).toEqual(project)
      expect(services.openProject).toHaveBeenCalledWith('p1', 'stored-org')
      expect(onProjectCreated).toHaveBeenCalledWith(project)
    } finally { controller.dispose(); vi.unstubAllGlobals() }
  })

  it('opens only the winner when concurrent fresh creates receive the same server project', async () => {
    const first = setup()
    const second = setup()
    const winner = deferred()
    const replay = deferred()
    first.services.createProject.mockImplementation(apiCreateProject)
    second.services.createProject.mockImplementation(apiCreateProject)
    vi.stubGlobal('fetch', vi.fn().mockReturnValueOnce(winner.promise).mockReturnValueOnce(replay.promise))
    try {
      const creating = first.controller.createProject('Maple', { requireCreated: true })
      const colliding = second.controller.createProject('Maple', { requireCreated: true })
      expect(second.controller.getSnapshot().projects).toEqual([])
      winner.resolve(response(true))
      replay.resolve(response(false))
      expect(await creating).toEqual(project)
      expect(await colliding).toBeNull()
      expect(first.services.openProject).toHaveBeenCalledTimes(1)
      expect(second.services.openProject).not.toHaveBeenCalled()
      expect(second.controller.getSnapshot()).toMatchObject({ projects: [], openProjectId: null,
        projectBusy: false, projectDraftError: expect.stringContaining('Choose a different name'),
      })
    } finally { first.controller.dispose(); second.controller.dispose(); vi.unstubAllGlobals() }
  })

  it.each([true, false])('ignores a stale fresh-create result after an org change (created:%s)', async (created) => {
    const { controller, services } = setup()
    const pending = deferred()
    services.createProject.mockImplementation(apiCreateProject)
    vi.stubGlobal('fetch', vi.fn().mockReturnValue(pending.promise))
    try {
      const creating = controller.createProject('Maple', { requireCreated: true })
      controller.adoptOrgId('new-org')
      const before = controller.getSnapshot()
      pending.resolve(response(created))
      expect(await creating).toBeNull()
      expect(controller.getSnapshot()).toBe(before)
      expect(services.openProject).not.toHaveBeenCalled()
    } finally { controller.dispose(); vi.unstubAllGlobals() }
  })
})

it('resolves default storage at operation time and fences a service open that finishes after human selection', async () => {
  const service = serviceSession()
  const selector = '11111111-1111-4111-8111-111111111111'
  localStorage.setItem(WORKSPACE_ORG_KEY, 'peer-org')
  localStorage.setItem('leaf.project_id:peer-org', 'peer-project')
  const opened = deferred()
  const controller = createWorkspaceController({ services: { openProject: () => opened.promise } })
  try {
    service.select(selector)
    await service.probe({ origin: window.location.origin, fetchImpl: async () => ({ ok: true, json: async () => ({
      authenticated: true, binding_id: selector, expires_at: new Date(Date.now() + 60000).toISOString(),
      identity: { subject: 'machine', sub: 'machine', iss: 'issuer', org_id: 'service-org', tenant_id: 'tenant', principal_type: 'service_admin' },
    }) }) })
    controller.adoptOrgId('service-org')
    expect(authorityStorage().getItem(WORKSPACE_ORG_KEY)).toBe('service-org')
    const pending = controller.openProject('service-project')
    service.human()
    opened.resolve({ project: { project_id: 'service-project' } })
    expect(await pending).toBeNull()
    expect(localStorage.getItem(WORKSPACE_ORG_KEY)).toBe('peer-org')
    expect(localStorage.getItem('leaf.project_id:peer-org')).toBe('peer-project')
    controller.adoptOrgId('new-human-org')
    expect(localStorage.getItem(WORKSPACE_ORG_KEY)).toBe('new-human-org')
  } finally {
    controller.dispose(); service.human()
    localStorage.removeItem(WORKSPACE_ORG_KEY)
    localStorage.removeItem('leaf.project_id:peer-org')
  }
})

function setup(options = {}) {
  const storage = { getItem: vi.fn(() => 'stored-org'), setItem: vi.fn(), removeItem: vi.fn() }
  const services = {
    listProjects: vi.fn().mockResolvedValue([{ project_id: 'p1', name: 'Maple' }]),
    createOrg: vi.fn().mockResolvedValue({ org: { org_id: 'o1' } }),
    createProject: vi.fn().mockResolvedValue({ project_id: 'p1', name: 'Maple' }),
    openProject: vi.fn().mockResolvedValue({ project: { project_id: 'p1' } }),
  }
  const controller = createWorkspaceController({ services, storage, ...options })
  return { controller, services, storage }
}

function mapStorage(entries = []) {
  const values = new Map(entries)
  return {
    getItem: vi.fn((key) => values.get(key) ?? null),
    setItem: vi.fn((key, value) => { values.set(key, String(value)) }),
    removeItem: vi.fn((key) => { values.delete(key) }),
  }
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

describe('tab-local project pointer (W1)', () => {
  const key = 'leaf.project_id:o1'
  const projects = [{ project_id: 'p1', name: 'Maple' }, { project_id: 'p2', name: 'Birch' }]
  function tab(storage, tabStorage) {
    const result = setup({ storage, tabStorage })
    result.services.listProjects.mockResolvedValue(projects)
    return result
  }

  it('a storage event from another tab does not change the open project', async () => {
    const storage = mapStorage([[WORKSPACE_ORG_KEY, 'o1']])
    const first = tab(storage, mapStorage())
    const second = tab(storage, mapStorage())
    try {
      await first.controller.openProject('p1')
      await second.controller.openProject('p2')
      expect(storage.getItem(key)).toBe('p2')
      window.dispatchEvent(new StorageEvent('storage', { key, newValue: 'p2' }))
      await first.controller.loadProjects()
      expect(first.controller.getSnapshot().openProjectId).toBe('p1')
      expect(first.services.openProject).not.toHaveBeenCalledWith('p2', 'o1')
    } finally { first.controller.dispose(); second.controller.dispose() }
  })

  it("reload restores the tab's own project, not another tab's", async () => {
    const storage = mapStorage([[WORKSPACE_ORG_KEY, 'o1']])
    const tabStorage = mapStorage()
    const first = tab(storage, tabStorage)
    const second = tab(storage, mapStorage())
    const fresh = tab(storage, mapStorage())
    let reloaded
    try {
      await first.controller.openProject('p1')
      await second.controller.openProject('p2')
      window.dispatchEvent(new StorageEvent('storage', { key, newValue: 'p2' }))
      await fresh.controller.loadProjects()
      expect(fresh.services.openProject).toHaveBeenCalledExactlyOnceWith('p2', 'o1')
      first.controller.dispose()
      reloaded = tab(storage, tabStorage)
      await reloaded.controller.loadProjects()
      expect(reloaded.services.openProject).toHaveBeenCalledExactlyOnceWith('p1', 'o1')
      expect(reloaded.controller.getSnapshot().openProjectId).toBe('p1')
    } finally {
      first.controller.dispose(); second.controller.dispose(); fresh.controller.dispose()
      reloaded?.controller.dispose()
    }
  })

  it("an explicit close in this tab is not undone by another tab's default", async () => {
    const storage = mapStorage([[WORKSPACE_ORG_KEY, 'o1']])
    const tabStorage = mapStorage()
    const first = tab(storage, tabStorage)
    const second = tab(storage, mapStorage())
    let reloaded
    try {
      await first.controller.openProject('p1')
      first.controller.closeProject()
      expect(tabStorage.getItem(key)).toBe('')
      expect(storage.getItem(key)).toBeNull()
      await second.controller.openProject('p2')
      expect(storage.getItem(key)).toBe('p2')
      first.controller.dispose()
      reloaded = tab(storage, tabStorage)
      await reloaded.controller.loadProjects()
      expect(reloaded.services.openProject).not.toHaveBeenCalled()
      expect(reloaded.controller.getSnapshot().openProjectId).toBeNull()
    } finally {
      first.controller.dispose(); second.controller.dispose(); reloaded?.controller.dispose()
    }
  })

  it('default browser tab store', async () => {
    let controller
    try {
      localStorage.setItem(WORKSPACE_ORG_KEY, 'o1')
      sessionStorage.removeItem(key)
      const result = setup({ storage: undefined })
      controller = result.controller
      result.services.listProjects.mockResolvedValue(projects)
      await controller.openProject('p1')
      expect(sessionStorage.getItem(key)).toBe('p1')
      expect(localStorage.getItem(key)).toBe('p1')
    } finally {
      controller?.dispose()
      sessionStorage.removeItem(key)
      localStorage.removeItem(key)
      localStorage.removeItem(WORKSPACE_ORG_KEY)
    }
  })
})

describe('remembered project selection', () => {
  const selectionKey = (orgId) => `leaf.project_id:${orgId}`
  const rememberedStorage = () => mapStorage([
    [WORKSPACE_ORG_KEY, 'o1'], [selectionKey('o1'), 'p1'],
  ])

  it.each(['open', 'create'])('restores a successful %s in a new controller after listing', async (action) => {
    const storage = mapStorage([[WORKSPACE_ORG_KEY, 'o1']])
    const first = setup({ storage })
    if (action === 'create') await first.controller.createProject('Maple')
    else await first.controller.openProject('p1')
    expect(storage.getItem(selectionKey('o1'))).toBe('p1')
    expect(storage.setItem.mock.calls).toEqual([[selectionKey('o1'), 'p1']])

    const second = setup({ storage })
    expect(second.controller.getSnapshot().openProjectId).toBeNull()
    expect(second.services.openProject).not.toHaveBeenCalled()
    await second.controller.loadProjects()
    expect(second.services.openProject).toHaveBeenCalledExactlyOnceWith('p1', 'o1')
    expect(second.controller.getSnapshot()).toMatchObject({ openProjectId: 'p1',
      workspace: { project: { project_id: 'p1' } }, workspaceLoading: false })
    await second.controller.loadProjects()
    expect(second.services.openProject).toHaveBeenCalledTimes(1)
  })

  it('keeps an explicit close across controller replacement', async () => {
    const storage = rememberedStorage()
    const first = setup({ storage })
    await first.controller.openProject('p1')
    first.controller.closeProject()
    expect(storage.getItem(selectionKey('o1'))).toBeNull()
    const second = setup({ storage })
    await second.controller.loadProjects()
    expect(second.services.openProject).not.toHaveBeenCalled()
    expect(second.controller.getSnapshot().openProjectId).toBeNull()
  })

  it('never requests an unlisted remembered project', async () => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    services.listProjects.mockResolvedValue([{ project_id: 'p2' }])
    await controller.loadProjects()
    expect(services.openProject).not.toHaveBeenCalled()
    expect(controller.getSnapshot().openProjectId).toBeNull()
  })

  it.each(['open', 'create'])('does not remember a failed %s hydration', async (action) => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    services.openProject.mockRejectedValue(new Error('Offline'))
    services.createProject.mockResolvedValue({ project_id: 'p2' })
    if (action === 'create') await controller.createProject('Birch')
    else await controller.openProject('p2')
    expect(storage.getItem(selectionKey('o1'))).toBe('p1')
    expect(storage.setItem).not.toHaveBeenCalled()
  })

  it('does not store an unscoped selection or restore it in another org', async () => {
    const storage = mapStorage()
    const { controller, services } = setup({ storage, authLive: true })
    await controller.openProject('p1')
    expect(storage.setItem).not.toHaveBeenCalled()
    controller.closeProject()
    controller.adoptOrgId('o1')
    await controller.loadProjects()
    expect(services.openProject.mock.calls).toEqual([['p1', null]])
  })

  it('uses each organization\'s own authorized selection', async () => {
    const storage = rememberedStorage()
    storage.setItem(selectionKey('o2'), 'p2')
    const { controller, services } = setup({ storage })
    services.listProjects.mockResolvedValue([{ id: 'p1' }, { id: 'p2' }])
    await controller.loadProjects()
    controller.adoptOrgId('o2')
    await controller.loadProjects()
    expect(services.openProject.mock.calls).toEqual([['p1', 'o1'], ['p2', 'o2']])
    controller.closeProject()
    expect(storage.getItem(selectionKey('o1'))).toBe('p1')
    expect(storage.getItem(selectionKey('o2'))).toBeNull()
    controller.adoptOrgId('o3')
    await controller.loadProjects()
    expect(services.openProject).toHaveBeenCalledTimes(2)
  })

  it.each(['open', 'close', 'org'])('respects manual %s while the list awaits', async (action) => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    const list = deferred()
    services.listProjects.mockReturnValueOnce(list.promise)
    const loading = controller.loadProjects()
    if (action === 'open') await controller.openProject('p2')
    if (action === 'close') controller.closeProject()
    if (action === 'org') controller.adoptOrgId('o2')
    list.resolve([{ project_id: 'p1' }])
    await loading
    expect(services.openProject.mock.calls).toEqual(action === 'open' ? [['p2', 'o1']] : [])
    expect(controller.getSnapshot().openProjectId).toBe(action === 'open' ? 'p2' : null)
    expect(storage.getItem(selectionKey('o1'))).toBe(action === 'open' ? 'p2' : action === 'close' ? null : 'p1')
  })

  it.each(['open', 'close', 'org'])('does not persist a late auto-open after manual %s', async (action) => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    const open = deferred()
    services.openProject.mockReturnValueOnce(open.promise)
    const loading = controller.loadProjects()
    await Promise.resolve()
    expect(services.openProject).toHaveBeenCalledExactlyOnceWith('p1', 'o1')
    if (action === 'open') await controller.openProject('p2')
    if (action === 'close') controller.closeProject()
    if (action === 'org') controller.adoptOrgId('o2')
    const snapshot = controller.getSnapshot()
    const writes = storage.setItem.mock.calls.length
    open.resolve({ project: { project_id: 'p1' } })
    await loading
    expect(controller.getSnapshot()).toBe(snapshot)
    expect(storage.setItem).toHaveBeenCalledTimes(writes)
    expect(storage.getItem(selectionKey('o1'))).toBe(action === 'open' ? 'p2' : action === 'close' ? null : 'p1')
  })

  it('respects a synchronous close when the authorized list is published', async () => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    const unsubscribe = controller.subscribe(() => {
      if (controller.getSnapshot().projectsLoaded) {
        unsubscribe()
        controller.closeProject()
      }
    })
    await controller.loadProjects()
    expect(services.openProject).not.toHaveBeenCalled()
  })

  it('does not repersist after a synchronous close on successful open publication', async () => {
    const storage = rememberedStorage()
    const { controller } = setup({ storage })
    const unsubscribe = controller.subscribe(() => {
      if (controller.getSnapshot().workspace) {
        unsubscribe()
        controller.closeProject()
      }
    })
    await controller.openProject('p1')
    expect(storage.getItem(selectionKey('o1'))).toBeNull()
    expect(controller.getSnapshot().openProjectId).toBeNull()
  })

  it('retains preference through list and open errors without duplicate resume loops', async () => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    services.listProjects.mockRejectedValueOnce(new Error('Offline'))
    await controller.loadProjects()
    expect(storage.getItem(selectionKey('o1'))).toBe('p1')
    const open = deferred()
    services.openProject.mockReturnValueOnce(open.promise)
    const loading = controller.loadProjects()
    await Promise.resolve()
    await controller.loadProjects()
    expect(services.openProject).toHaveBeenCalledTimes(1)
    open.reject(new Error('Offline'))
    await loading
    await controller.loadProjects()
    expect(services.openProject).toHaveBeenCalledTimes(1)
    expect(storage.getItem(selectionKey('o1'))).toBe('p1')
    const next = setup({ storage })
    await next.controller.loadProjects()
    expect(next.services.openProject).toHaveBeenCalledExactlyOnceWith('p1', 'o1')
  })

  it.each(['open', 'close', 'org', 'mock', 'dispose'])('never remembers a stale manual open after %s', async (action) => {
    const storage = mapStorage([[WORKSPACE_ORG_KEY, 'o1']])
    const { controller, services } = setup({ storage })
    const open = deferred()
    services.openProject.mockReturnValueOnce(open.promise)
    const opening = controller.openProject('p1')
    if (action === 'open') await controller.openProject('p2')
    if (action === 'close') controller.closeProject()
    if (action === 'org') controller.adoptOrgId('o2')
    if (action === 'mock') controller.setMock(true)
    if (action === 'dispose') controller.dispose()
    open.resolve({ project: { project_id: 'p1' } })
    expect(await opening).toBeNull()
    expect(storage.getItem(selectionKey('o1'))).toBe(action === 'open' ? 'p2' : null)
  })

  it.each(['open', 'close'])('respects manual %s while creation awaits', async (action) => {
    const storage = mapStorage([[WORKSPACE_ORG_KEY, 'o1']])
    const { controller, services } = setup({ storage })
    const create = deferred()
    services.createProject.mockReturnValueOnce(create.promise)
    const creating = controller.createProject('Maple')
    if (action === 'open') await controller.openProject('p2')
    else controller.closeProject()
    create.resolve({ project_id: 'p1' })
    await creating
    expect(services.openProject.mock.calls).toEqual(action === 'open' ? [['p2', 'o1']] : [])
    expect(storage.getItem(selectionKey('o1'))).toBe(action === 'open' ? 'p2' : null)
    expect(controller.getSnapshot().projectBusy).toBe(false)
  })

  it('does not remember a created project whose opening was superseded', async () => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    const open = deferred()
    services.openProject.mockReturnValueOnce(open.promise)
    const creating = controller.createProject('Maple')
    await Promise.resolve()
    controller.closeProject()
    open.resolve({ project: { project_id: 'p1' } })
    await creating
    expect(storage.getItem(selectionKey('o1'))).toBeNull()
  })

  it('does not restore preference from a late refresh after closing', async () => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage })
    await controller.openProject('p1')
    const open = deferred()
    services.openProject.mockReturnValueOnce(open.promise)
    const refreshing = controller.rehydrate()
    controller.closeProject()
    open.resolve({ project: { project_id: 'p1' } })
    expect(await refreshing).toBeNull()
    expect(storage.getItem(selectionKey('o1'))).toBeNull()
  })

  it('does not restore or change real selection in mock mode', async () => {
    const storage = rememberedStorage()
    const { controller, services } = setup({ storage, mock: true })
    await controller.loadProjects()
    expect(services.openProject).not.toHaveBeenCalled()
    await controller.openProject('p2')
    await controller.rehydrate()
    await controller.createProject('Mock')
    controller.closeProject()
    expect(storage.getItem(selectionKey('o1'))).toBe('p1')
    expect(storage.setItem).not.toHaveBeenCalled()
    expect(storage.removeItem).not.toHaveBeenCalled()
  })

  it.each(['read', 'write', 'remove', 'all', 'absent'])('keeps normal use working with %s storage failure', async (failure) => {
    const storage = failure === 'absent' ? null : rememberedStorage()
    const unavailable = () => { throw new Error('Storage unavailable') }
    if (failure === 'read' || failure === 'all') storage.getItem.mockImplementation(unavailable)
    if (failure === 'write' || failure === 'all') storage.setItem.mockImplementation(unavailable)
    if (failure === 'remove' || failure === 'all') storage.removeItem.mockImplementation(unavailable)
    const { controller } = setup({ storage, authLive: true })
    await controller.loadProjects()
    expect(await controller.openProject('p2')).toEqual({ project: { project_id: 'p1' } })
    controller.closeProject()
    await controller.loadProjects()
    expect(controller.getSnapshot().openProjectId).toBeNull()
    await controller.createProject('Maple')
    expect(controller.getSnapshot()).toMatchObject({ openProjectId: 'p1', workspaceLoading: false })
  })
})

describe('workspace open hydration', () => {
  it('joins an in-flight open without publishing or issuing another read', async () => {
    const callbacks = { onWorkspaceOpened: vi.fn(), onWorkspaceRehydrated: vi.fn() }
    const { controller, services } = setup({ callbacks })
    let resolveOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveOpen = resolve }))
    const opening = controller.openProject('p1')
    const snapshot = controller.getSnapshot()
    const rehydrating = controller.rehydrate()
    expect(controller.getSnapshot()).toBe(snapshot)
    expect(services.openProject).toHaveBeenCalledExactlyOnceWith('p1', 'stored-org')

    const workspace = { project: { project_id: 'p1' } }
    resolveOpen(workspace)
    expect(await opening).toBe(workspace)
    expect(await rehydrating).toBe(workspace)
    expect(controller.getSnapshot()).toMatchObject({ workspace, workspaceLoading: false })
    expect(callbacks.onWorkspaceOpened).toHaveBeenCalledExactlyOnceWith({ projectId: 'p1', orgId: 'stored-org', workspace })
    expect(callbacks.onWorkspaceRehydrated).not.toHaveBeenCalled()
  })

  it('joins an open from a synchronous publication subscriber', async () => {
    const { controller, services } = setup()
    let rehydrating
    const unsubscribe = controller.subscribe(() => {
      if (controller.getSnapshot().workspaceLoading) rehydrating = controller.rehydrate()
    })
    const workspace = await controller.openProject('p1')
    expect(await rehydrating).toBe(workspace)
    expect(services.openProject).toHaveBeenCalledTimes(1)
    unsubscribe()
  })

  it('shares a failed open while preserving its error handling', async () => {
    const callbacks = { onWorkspaceOpened: vi.fn(), onWorkspaceRehydrated: vi.fn() }
    const { controller, services } = setup({ callbacks })
    let rejectOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve, reject) => { rejectOpen = reject }))
    const opening = controller.openProject('p1')
    const rehydrating = controller.rehydrate()
    rejectOpen(new Error('Open failed.'))
    expect(await opening).toBeNull()
    expect(await rehydrating).toBeNull()
    expect(services.openProject).toHaveBeenCalledTimes(1)
    expect(controller.getSnapshot()).toMatchObject({ openProjectId: 'p1', workspace: null,
      workspaceLoading: false, projectsError: null, workspaceError: 'Something went wrong. Try again.' })
    expect(callbacks.onWorkspaceOpened).not.toHaveBeenCalled()
    expect(callbacks.onWorkspaceRehydrated).not.toHaveBeenCalled()
    const workspace = { project: { project_id: 'p1' } }
    services.openProject.mockResolvedValueOnce(workspace)
    expect(await controller.rehydrate()).toBe(workspace)
    expect(services.openProject).toHaveBeenCalledTimes(2)
  })

  it('refreshes after an open settles and retains hydration on refresh failure', async () => {
    const { controller, services } = setup()
    await controller.openProject('p1')
    const workspace = { project: { project_id: 'p1', name: 'Refreshed' } }
    services.openProject.mockResolvedValueOnce(workspace)
    expect(await controller.rehydrate()).toBe(workspace)
    expect(services.openProject).toHaveBeenCalledTimes(2)
    services.openProject.mockRejectedValueOnce(new Error('Refresh failed.'))
    expect(await controller.rehydrate()).toBeNull()
    expect(services.openProject).toHaveBeenCalledTimes(3)
    expect(controller.getSnapshot()).toMatchObject({ workspace, workspaceLoading: false, projectsError: null })
  })

  it('joins the superseding open and ignores the older late response', async () => {
    const { controller, services } = setup()
    let resolveFirst
    let resolveSecond
    services.openProject
      .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve }))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve }))
    const first = controller.openProject('p1')
    const second = controller.openProject('p2')
    const rehydrating = controller.rehydrate()
    expect(services.openProject.mock.calls).toEqual([['p1', 'stored-org'], ['p2', 'stored-org']])
    resolveFirst({ project: { project_id: 'p1' } })
    const snapshot = controller.getSnapshot()
    expect(await first).toBeNull()
    expect(controller.getSnapshot()).toBe(snapshot)
    const workspace = { project: { project_id: 'p2' } }
    resolveSecond(workspace)
    expect(await second).toBe(workspace)
    expect(await rehydrating).toBe(workspace)
    expect(controller.getSnapshot()).toMatchObject({ openProjectId: 'p2', workspace, workspaceLoading: false })
    expect(services.openProject).toHaveBeenCalledTimes(2)
  })
})

describe('workspace null-to-org adoption', () => {
  function setupUnbound() {
    const storage = { getItem: vi.fn(() => null), setItem: vi.fn(), removeItem: vi.fn() }
    const callbacks = { onWorkspaceOpened: vi.fn(), onWorkspaceRehydrated: vi.fn() }
    return { ...setup({ authLive: true, storage, callbacks }), storage, callbacks }
  }

  it.each([
    { project: { project_id: 'p1' } },
    { project: { project_id: 'p1', org_id: 'o1' } },
    { org_id: 'o1', project: { project_id: 'p1' } },
  ])('promotes an in-flight open to the adopted org: %j', async (workspace) => {
    const { controller, services, storage, callbacks } = setupUnbound()
    await controller.loadProjects()
    let resolveOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveOpen = resolve }))
    const opening = controller.openProject('p1')
    controller.selectCanonicalVersion('v1')

    expect(controller.adoptOrgId('o1')).toBe(true)
    expect(storage.setItem).toHaveBeenCalledExactlyOnceWith(WORKSPACE_ORG_KEY, 'o1')
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: 'p1', workspace: null,
      canonicalVersionId: 'v1', workspaceLoading: true, bootstrapState: 'unknown', projectsLoaded: false,
      projects: [], projectsError: null, projectsLoading: false, orgBusy: false, projectBusy: false })
    const snapshot = controller.getSnapshot()
    const rehydrating = controller.rehydrate()
    expect(controller.getSnapshot()).toBe(snapshot)
    expect(services.openProject).toHaveBeenCalledExactlyOnceWith('p1', null)

    resolveOpen(workspace)
    expect(await opening).toBe(workspace)
    expect(await rehydrating).toBe(workspace)
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: 'p1', workspace,
      canonicalVersionId: 'v1', workspaceLoading: false })
    expect(callbacks.onWorkspaceOpened).toHaveBeenCalledExactlyOnceWith({ projectId: 'p1', orgId: 'o1', workspace })
    expect(callbacks.onWorkspaceRehydrated).not.toHaveBeenCalled()
  })

  it.each([
    { project: { project_id: 'p1', org_id: 'other-org' } },
    { org_id: 'other-org', project: { project_id: 'p1' } },
    { org_id: 'o1', project: { project_id: 'p1', org_id: 'other-org' } },
  ])('drops a promoted open whose payload names another org: %j', async (workspace) => {
    const { controller, services, callbacks } = setupUnbound()
    let resolveOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveOpen = resolve }))
    const opening = controller.openProject('p1')
    controller.adoptOrgId('o1')
    controller.selectCanonicalVersion('v1')
    expect(services.openProject).toHaveBeenCalledExactlyOnceWith('p1', null)

    resolveOpen(workspace)
    expect(await opening).toBeNull()
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: null, workspace: null,
      canonicalVersionId: null, workspaceLoading: false })
    expect(callbacks.onWorkspaceOpened).not.toHaveBeenCalled()
    expect(callbacks.onWorkspaceRehydrated).not.toHaveBeenCalled()
  })

  it('retains a completed open and rehydrates with the adopted org', async () => {
    const { controller, services, callbacks } = setupUnbound()
    let resolveOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveOpen = resolve }))
    const opening = controller.openProject('p1')
    const workspace = { project: { project_id: 'p1' } }
    resolveOpen(workspace)
    expect(await opening).toBe(workspace)
    controller.selectCanonicalVersion('v1')

    controller.adoptOrgId('o1')
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: 'p1', workspace,
      canonicalVersionId: 'v1', workspaceLoading: false })
    const refreshed = { project: { project_id: 'p1', org_id: 'o1' } }
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveOpen = resolve }))
    const rehydrating = controller.rehydrate()
    expect(services.openProject.mock.calls).toEqual([['p1', null], ['p1', 'o1']])
    resolveOpen(refreshed)
    expect(await rehydrating).toBe(refreshed)
    expect(callbacks.onWorkspaceOpened).toHaveBeenCalledExactlyOnceWith({ projectId: 'p1', orgId: null, workspace })
    expect(callbacks.onWorkspaceRehydrated).toHaveBeenCalledExactlyOnceWith({ projectId: 'p1', orgId: 'o1', workspace: refreshed })
  })

  it('publishes a promoted open failure under the adopted org', async () => {
    const { controller, services, callbacks } = setupUnbound()
    let rejectOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve, reject) => { rejectOpen = reject }))
    const opening = controller.openProject('p1')
    controller.adoptOrgId('o1')
    expect(services.openProject).toHaveBeenCalledExactlyOnceWith('p1', null)

    rejectOpen(new Error('Open failed.'))
    expect(await opening).toBeNull()
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: 'p1', workspace: null,
      canonicalVersionId: null, workspaceLoading: false, projectsError: null, workspaceError: 'Something went wrong. Try again.' })
    expect(callbacks.onWorkspaceOpened).not.toHaveBeenCalled()
    expect(callbacks.onWorkspaceRehydrated).not.toHaveBeenCalled()
  })

  it('promotes an in-flight rehydrate and reports the adopted org', async () => {
    const { controller, services, callbacks } = setupUnbound()
    const previous = await controller.openProject('p1')
    controller.selectCanonicalVersion('v1')
    let resolveRefresh
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveRefresh = resolve }))
    const rehydrating = controller.rehydrate()
    controller.adoptOrgId('o1')
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: 'p1', workspace: previous,
      canonicalVersionId: 'v1', workspaceLoading: true })

    const workspace = { project: { project_id: 'p1', org_id: 'o1' } }
    resolveRefresh(workspace)
    expect(await rehydrating).toBe(workspace)
    expect(services.openProject.mock.calls).toEqual([['p1', null], ['p1', null]])
    expect(controller.getSnapshot()).toMatchObject({ workspace, workspaceLoading: false })
    expect(callbacks.onWorkspaceOpened).toHaveBeenCalledTimes(1)
    expect(callbacks.onWorkspaceRehydrated).toHaveBeenCalledExactlyOnceWith({ projectId: 'p1', orgId: 'o1', workspace })
  })

  it('drops a promoted rehydrate that names another org', async () => {
    const { controller, services, callbacks } = setupUnbound()
    await controller.openProject('p1')
    controller.selectCanonicalVersion('v1')
    let resolveRefresh
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveRefresh = resolve }))
    const rehydrating = controller.rehydrate()
    controller.adoptOrgId('o1')
    resolveRefresh({ org_id: 'other-org', project: { project_id: 'p1' } })

    expect(await rehydrating).toBeNull()
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: null, workspace: null,
      canonicalVersionId: null, workspaceLoading: false })
    expect(callbacks.onWorkspaceOpened).toHaveBeenCalledTimes(1)
    expect(callbacks.onWorkspaceRehydrated).not.toHaveBeenCalled()
  })

  it('retains the last hydration when a promoted rehydrate fails', async () => {
    const { controller, services, callbacks } = setupUnbound()
    const workspace = await controller.openProject('p1')
    let rejectRefresh
    services.openProject.mockImplementationOnce(() => new Promise((resolve, reject) => { rejectRefresh = reject }))
    const rehydrating = controller.rehydrate()
    controller.adoptOrgId('o1')
    rejectRefresh(new Error('Refresh failed.'))

    expect(await rehydrating).toBeNull()
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', openProjectId: 'p1', workspace,
      workspaceLoading: false, projectsError: null })
    expect(callbacks.onWorkspaceOpened).toHaveBeenCalledTimes(1)
    expect(callbacks.onWorkspaceRehydrated).not.toHaveBeenCalled()
  })

  it('ignores an old promoted response after a second org switch and a new open', async () => {
    const { controller, services, callbacks } = setupUnbound()
    let resolveFirst
    let resolveSecond
    services.openProject
      .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve }))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve }))
    const first = controller.openProject('p1')
    controller.adoptOrgId('o1')
    controller.adoptOrgId('o2')
    const second = controller.openProject('p1')
    const snapshot = controller.getSnapshot()
    resolveFirst({ project: { project_id: 'p1', org_id: 'other-org' } })
    expect(await first).toBeNull()
    expect(controller.getSnapshot()).toBe(snapshot)

    const workspace = { project: { project_id: 'p1', org_id: 'o2' } }
    resolveSecond(workspace)
    expect(await second).toBe(workspace)
    expect(services.openProject.mock.calls).toEqual([['p1', null], ['p1', 'o2']])
    expect(callbacks.onWorkspaceOpened).toHaveBeenCalledExactlyOnceWith({ projectId: 'p1', orgId: 'o2', workspace })
  })

  it('invalidates pending org creation on first adoption', async () => {
    const { controller, services, storage } = setupUnbound()
    let resolveOrg
    services.createOrg.mockImplementationOnce(() => new Promise((resolve) => { resolveOrg = resolve }))
    const creating = controller.createOrg('Old workspace')
    expect(controller.getSnapshot().orgBusy).toBe(true)
    controller.adoptOrgId('o1')
    resolveOrg({ org: { org_id: 'old-org' } })

    expect(await creating).toBeNull()
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o1', orgBusy: false })
    expect(storage.setItem).toHaveBeenCalledExactlyOnceWith(WORKSPACE_ORG_KEY, 'o1')
  })

  it('leaves the workspace untouched for repeated or blank adoption', async () => {
    const { controller, storage } = setupUnbound()
    await controller.openProject('p1')
    controller.adoptOrgId('o1')
    const snapshot = controller.getSnapshot()

    expect(controller.adoptOrgId('o1')).toBe(true)
    expect(controller.adoptOrgId('')).toBe(false)
    expect(controller.adoptOrgId('   ')).toBe(false)
    expect(controller.getSnapshot()).toBe(snapshot)
    expect(storage.setItem).toHaveBeenCalledExactlyOnceWith(WORKSPACE_ORG_KEY, 'o1')
  })

  it('still invalidates an open when switching between non-null orgs', async () => {
    const callbacks = { onWorkspaceOpened: vi.fn() }
    const { controller, services } = setup({ authLive: true, callbacks })
    let resolveOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveOpen = resolve }))
    const opening = controller.openProject('p1')
    controller.adoptOrgId('o2')
    resolveOpen({ project: { project_id: 'p1' } })

    expect(await opening).toBeNull()
    expect(services.openProject).toHaveBeenCalledExactlyOnceWith('p1', 'stored-org')
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o2', openProjectId: null, workspace: null,
      canonicalVersionId: null, workspaceLoading: false })
    expect(callbacks.onWorkspaceOpened).not.toHaveBeenCalled()
  })
})

describe('server workspace bootstrap', () => {
  it('readsPaused publishes the empty snapshot and makes no projects read', async () => {
    const services = { listProjects: vi.fn(async () => []) }
    const { controller } = setup({ authLive: true, services })
    controller.setReadsPaused(true)
    await controller.loadProjects()
    expect(services.listProjects).not.toHaveBeenCalled()
    expect(controller.getSnapshot()).toMatchObject({ projectsError: null, projectsLoading: false, projectsLoaded: false })

    controller.setReadsPaused(false)
    await controller.loadProjects()
    expect(services.listProjects).toHaveBeenCalledTimes(1)
  })

  const bindingError = { status: 403, message: 'Create a workspace to continue.', body: { detail: 'verified subject has no active platform identity binding' } }
  const oldOrgStorage = () => {
    let id = 'old-org'
    return { getItem: vi.fn(() => id), setItem: vi.fn((key, value) => { id = value }), removeItem: vi.fn(() => { id = null }) }
  }

  it('B1-d row1: consecutive binding failures clear the cache without publishing an error', async () => {
    const storage = oldOrgStorage()
    const { controller, services } = setup({ authLive: true, storage })
    services.listProjects.mockRejectedValue(bindingError)
    for (let attempt = 0; attempt < 2; attempt += 1) {
      await controller.loadProjects()
      expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'unbound', orgId: null,
        projectsError: null, bootstrapMessage: bindingError.message, projectsLoading: false })
      expect(storage.getItem(WORKSPACE_ORG_KEY)).toBeNull()
    }
    expect(services.listProjects.mock.calls).toEqual([['old-org'], [null]])
  })

  it('B1-d row2: an unbound list settles an open before its stale rejection', async () => {
    const { controller, services } = setup({ authLive: true, storage: oldOrgStorage() })
    let rejectOpen
    services.openProject.mockImplementationOnce(() => new Promise((resolve, reject) => { rejectOpen = reject }))
    const opening = controller.openProject('p1')
    expect(controller.getSnapshot().workspaceLoading).toBe(true)
    services.listProjects.mockRejectedValue(bindingError)
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ workspaceLoading: false, openProjectId: null, workspace: null,
      canonicalVersionId: null, orgBusy: false, projectBusy: false })
    rejectOpen(new Error('Old workspace failed.'))
    await opening
    expect(controller.getSnapshot()).toMatchObject({ workspaceLoading: false, openProjectId: null, workspace: null, projectsError: null })
  })

  it('B1-d row3: an unbound list releases pending creation and its single-flight guard', async () => {
    const { controller, services } = setup({ authLive: true, storage: oldOrgStorage() })
    let rejectCreate
    services.createProject.mockImplementationOnce(() => new Promise((resolve, reject) => { rejectCreate = reject }))
    const creating = controller.createProject('First')
    expect(controller.getSnapshot().projectBusy).toBe(true)
    services.listProjects.mockRejectedValue(bindingError)
    await controller.loadProjects()
    expect(controller.getSnapshot().projectBusy).toBe(false)
    rejectCreate(new Error('Old creation failed.'))
    await creating
    expect(controller.getSnapshot()).toMatchObject({ projectBusy: false, projectsError: null })
    await controller.createProject('Later')
    expect(services.createProject).toHaveBeenCalledTimes(2)
    expect(services.createProject).toHaveBeenLastCalledWith('Later', null)
    expect(controller.getSnapshot().projectBusy).toBe(false)
  })

  it('B1-d row4: a server failure retains the org cache and publishes only an error', async () => {
    const storage = oldOrgStorage()
    const { controller, services } = setup({ authLive: true, storage })
    services.listProjects.mockRejectedValue({ status: 500, message: 'Service unavailable.' })
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'unavailable', orgId: 'old-org',
      projectsError: 'Service unavailable.', bootstrapMessage: null, projectsLoading: false })
    expect(storage.getItem(WORKSPACE_ORG_KEY)).toBe('old-org')
    expect(storage.removeItem).not.toHaveBeenCalled()
  })

  it.each([undefined, false])('refuses a list without an org when authLive is %s', async (authLive) => {
    const storage = { getItem: vi.fn(() => null), setItem: vi.fn(), removeItem: vi.fn() }
    const { controller, services } = setup({ storage, ...(authLive === undefined ? {} : { authLive }) })
    expect(await controller.loadProjects()).toEqual([])
    expect(services.listProjects).not.toHaveBeenCalled()
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'unbound', projectsLoading: false, projectsLoaded: false })
  })

  it('reads only projects from a list envelope while a workspace opens', async () => {
    const { controller, services } = setup({ authLive: true })
    let resolveOpen
    services.openProject.mockImplementation(() => new Promise((resolve) => { resolveOpen = resolve }))
    const opening = controller.openProject('p1')
    services.listProjects.mockResolvedValue({ org_id: 'different-org', projects: [{ project_id: 'p1', name: 'Maple' }] })
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'stored-org', bootstrapState: 'bound', workspaceLoading: true })
    const workspace = { project: { project_id: 'p1' } }
    resolveOpen(workspace)
    expect(await opening).toEqual(workspace)
    expect(controller.getSnapshot()).toMatchObject({ workspace, workspaceLoading: false })
  })

  it('keeps the adopted org when persistence fails and mock mode changes', () => {
    const storage = {
      getItem: vi.fn(() => 'o1'),
      setItem: vi.fn(() => { throw new Error('Storage unavailable') }),
      removeItem: vi.fn(),
    }
    const { controller } = setup({ authLive: false, storage })
    expect(controller.adoptOrgId('o2')).toBe(true)
    controller.setMock(true)
    expect(controller.getSnapshot().orgId).toBe('o2')
    expect(storage.getItem).toHaveBeenCalledTimes(1)
    expect(storage.setItem).toHaveBeenCalledExactlyOnceWith(WORKSPACE_ORG_KEY, 'o2')
    expect(storage.removeItem).not.toHaveBeenCalled()
  })

  it('persists an adopted org in live mode', () => {
    const { controller, storage } = setup({ authLive: true })
    controller.adoptOrgId('o2')
    expect(controller.getSnapshot().orgId).toBe('o2')
    expect(storage.setItem).toHaveBeenCalledWith(WORKSPACE_ORG_KEY, 'o2')
  })

  it('allows only Alpha to create a workspace while its request is pending', async () => {
    const { controller, services } = setup({ authLive: true })
    let resolveOrg
    services.createOrg.mockImplementationOnce(() => new Promise((resolve) => { resolveOrg = resolve }))
      .mockRejectedValue({ status: 409, body: { detail: 'Already bound to Alpha.' } })
    const alpha = controller.createOrg('Alpha')
    expect(await controller.createOrg('Beta')).toBeNull()
    expect(services.createOrg).toHaveBeenCalledExactlyOnceWith('Alpha')
    resolveOrg({ org: { org_id: 'alpha' } })
    await alpha
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'alpha', bootstrapState: 'bound', orgBusy: false, orgConflict: false, orgDraftError: null, projectsError: null })
  })

  it('keeps project creation single-flight across listing and hydration', async () => {
    const { controller, services } = setup({ authLive: true })
    let resolveProject
    let resolveOpen
    services.createProject.mockImplementationOnce(() => new Promise((resolve) => { resolveProject = resolve }))
    services.openProject.mockImplementationOnce(() => new Promise((resolve) => { resolveOpen = resolve }))
    const creating = controller.createProject('Alpha')
    expect(await controller.createProject('Beta')).toBeNull()
    services.listProjects.mockResolvedValue({ org_id: 'different-org', projects: [] })
    await controller.loadProjects()
    resolveProject({ project_id: 'p2', name: 'Alpha' })
    await Promise.resolve()
    expect(await controller.createProject('Gamma')).toBeNull()
    expect(services.createProject).toHaveBeenCalledExactlyOnceWith('Alpha', 'stored-org')
    resolveOpen({ project: { project_id: 'p2' } })
    await creating
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'stored-org', projectBusy: false, workspaceLoading: false })
  })

  it('lists projects without a stored org in live mode', async () => {
    const storage = { getItem: vi.fn(() => null), setItem: vi.fn(), removeItem: vi.fn() }
    const { controller, services } = setup({ authLive: true, storage })
    expect(controller.getSnapshot().bootstrapState).toBe('unknown')
    await controller.loadProjects()
    expect(services.listProjects).toHaveBeenCalledWith(null)
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'bound', projectsLoaded: true, orgId: null })
    expect(controller.getSnapshot().projects).toHaveLength(1)
    expect(storage.getItem).toHaveBeenCalledWith(WORKSPACE_ORG_KEY)
  })

  it('recognizes an unbound verified identity', async () => {
    const { controller, services, storage } = setup({ authLive: true })
    services.listProjects.mockRejectedValue({ status: 403, body: { detail: 'verified subject has no active platform identity binding' } })
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'unbound', orgId: null, projects: [], projectsLoaded: false })
    expect(storage.removeItem).toHaveBeenCalledWith(WORKSPACE_ORG_KEY)
  })

  it('explains other service failures', async () => {
    const formatError = vi.fn(() => 'Project storage is unavailable.')
    const { controller, services, storage } = setup({ authLive: true, formatError })
    const error = { status: 500, body: { detail: 'raw service failure' } }
    services.listProjects.mockRejectedValue(error)
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'unavailable', projectsError: 'Project storage is unavailable.' })
    expect(formatError).toHaveBeenCalledWith(error)
    expect(controller.getSnapshot().orgId).toBe('stored-org')
    expect(storage.setItem).not.toHaveBeenCalled()
    expect(storage.removeItem).not.toHaveBeenCalled()
  })

  it.each([
    { detail: 'verified subject has no active platform tenant authority' },
    { error: { message: 'verified subject has no active platform identity binding' } },
    { error: { message: 'verified subject has no active platform tenant authority' } },
    { detail: 'access denied', error: { message: 'verified subject has no active platform tenant authority' } },
  ])('recognizes bootstrap details independently of formatting: %j', async (body) => {
    const { controller, services } = setup({ formatError: () => 'A human sentence.' })
    services.listProjects.mockRejectedValue({ status: 403, body })
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'unbound', projects: [], projectsLoaded: false })
  })

  it.each([
    { status: 403, body: { detail: 'access denied' } },
    { status: 403, body: { detail: 'verified subject has no active platform identity binding elsewhere' } },
    { status: 500, body: { detail: 'verified subject has no active platform identity binding' } },
  ])('does not treat unrelated failures as unbound: %j', async (error) => {
    const { controller, services } = setup({ formatError: () => 'Please try again.' })
    services.listProjects.mockRejectedValue(error)
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'unavailable', projectsError: 'Please try again.' })
  })

  it.each([true, false])('consults the injected bootstrap predicate: %s', async (required) => {
    const isBootstrapRequired = vi.fn(() => required)
    const { controller, services } = setup({ isBootstrapRequired })
    const error = { status: 403, body: { detail: 'verified subject has no active platform identity binding' } }
    services.listProjects.mockRejectedValue(error)
    await controller.loadProjects()
    expect(isBootstrapRequired).toHaveBeenCalledTimes(1)
    expect(isBootstrapRequired).toHaveBeenCalledWith(error)
    expect(controller.getSnapshot().bootstrapState).toBe(required ? 'unbound' : 'unavailable')
  })

  it('reads and writes the org cache during live creation', async () => {
    const { controller, storage } = setup({ authLive: true })
    await controller.createOrg('My workspace')
    await controller.loadProjects()
    expect(storage.getItem).toHaveBeenCalledWith(WORKSPACE_ORG_KEY)
    expect(storage.setItem).toHaveBeenCalledWith(WORKSPACE_ORG_KEY, 'o1')
    expect(storage.removeItem).not.toHaveBeenCalled()
  })

  it('preserves the auth-off org header seam', async () => {
    const { controller, services, storage } = setup({ authLive: false })
    await controller.loadProjects()
    expect(storage.getItem).toHaveBeenCalledWith(WORKSPACE_ORG_KEY)
    expect(services.listProjects).toHaveBeenCalledWith('stored-org')
    await controller.createOrg('My workspace')
    expect(storage.setItem).toHaveBeenCalledWith(WORKSPACE_ORG_KEY, 'o1')
  })

  it('retains the org error without adopting an org on failure', async () => {
    const { controller, services } = setup()
    services.createOrg.mockRejectedValue(new Error('Workspace creation failed.'))
    expect(await controller.createOrg('Draft workspace')).toBeNull()
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'stored-org', orgDraftError: 'Workspace creation failed.', projectsError: 'Workspace creation failed.', orgBusy: false })
    services.createOrg.mockResolvedValue({ org: { org_id: 'o2' } })
    await controller.createOrg('Draft workspace')
    expect(controller.getSnapshot()).toMatchObject({ orgId: 'o2', orgDraftError: null, projectsError: null, orgConflict: false })
  })

  it('surfaces the conflict verbatim and recovers through a list read', async () => {
    const { controller, services } = setup({ formatError: () => 'A formatted conflict.' })
    const sentence = 'This identity is already bound to a differently named workspace.'
    services.createOrg.mockRejectedValue({ status: 409, body: { detail: sentence } })
    await controller.createOrg('Retained name')
    expect(controller.getSnapshot()).toMatchObject({ orgDraftError: sentence, projectsError: sentence, orgConflict: true })
    await controller.loadProjects()
    expect(controller.getSnapshot()).toMatchObject({ bootstrapState: 'bound', orgDraftError: null, orgConflict: false })
    expect(services.createOrg).toHaveBeenCalledTimes(1)
  })

  it('publishes the failed project draft error', async () => {
    const formatError = vi.fn(() => 'Project creation failed.')
    const { controller, services } = setup({ formatError })
    const error = { status: 500, body: { detail: 'raw project failure' } }
    services.createProject.mockRejectedValue(error)
    expect(await controller.createProject('Retained project')).toBeNull()
    expect(controller.getSnapshot()).toMatchObject({ projectDraftError: 'Project creation failed.', projectsError: 'Project creation failed.', projectBusy: false })
    expect(formatError).toHaveBeenCalledWith(error)
    services.createProject.mockResolvedValue({ project_id: 'p2', name: 'Retained project' })
    await controller.createProject('Retained project')
    expect(controller.getSnapshot()).toMatchObject({ projectDraftError: null, projectsError: null, projectBusy: false })
  })

  it('formats non-conflict workspace creation failures', async () => {
    const formatError = vi.fn(() => 'Workspace creation is unavailable. Please retry.')
    const { controller, services } = setup({ formatError })
    const error = { status: 500, body: { detail: 'raw workspace failure' } }
    services.createOrg.mockRejectedValue(error)
    await controller.createOrg('Retained workspace')
    expect(controller.getSnapshot()).toMatchObject({
      orgId: 'stored-org', orgDraftError: 'Workspace creation is unavailable. Please retry.', orgConflict: false, orgBusy: false,
    })
    expect(formatError).toHaveBeenCalledWith(error)
  })

  it.each([
    [{ error: { message: 'This identity already has a workspace.' } }, 'This identity already has a workspace.'],
    [{}, 'A formatted conflict.'],
  ])('uses the conflict envelope or explained fallback: %j', async (body, sentence) => {
    const { controller, services } = setup({ formatError: () => 'A formatted conflict.' })
    services.createOrg.mockRejectedValue({ status: 409, body })
    await controller.createOrg('Retained workspace')
    expect(controller.getSnapshot()).toMatchObject({ orgDraftError: sentence, orgConflict: true })
  })
})

describe('default canonical version on open', () => {
  const versionKey = 'leaf.canonical_version:o1:p1'
  const row = (version_id, seq, changes = {}) => ({ version_id, drawing_id: 'd1', org_id: 'o1', project_id: 'p1', seq, ...changes })
  const workspaceWith = (rows) => ({ project: { project_id: 'p1', org_id: 'o1' }, drawing_versions: rows })
  const versioned = () => workspaceWith([row('v2', 2), row('v3', 3), row('v1', 1),
    row('foreign-org', 9, { org_id: 'o2' }), row('foreign-project', 9, { project_id: 'p2' })])
  function setupVersioned(entries = [], workspace = versioned()) {
    const storage = mapStorage([[WORKSPACE_ORG_KEY, 'o1'], ...entries])
    const callbacks = { onWorkspaceOpened: vi.fn(), onCanonicalVersionSelected: vi.fn() }
    const result = setup({ storage, callbacks })
    result.services.openProject.mockResolvedValue(workspace)
    return { ...result, storage, callbacks }
  }

  it('selects the latest scoped version when opened without a revision', async () => {
    const { controller, callbacks } = setupVersioned()
    await controller.openProject('p1')
    expect(controller.getSnapshot()).toMatchObject({ openProjectId: 'p1', canonicalVersionId: 'v3', workspaceLoading: false })
    expect(callbacks.onCanonicalVersionSelected).toHaveBeenCalledExactlyOnceWith('v3')
    expect(callbacks.onWorkspaceOpened.mock.invocationCallOrder[0])
      .toBeLessThan(callbacks.onCanonicalVersionSelected.mock.invocationCallOrder[0])
  })

  it('accepts unscoped rows of the opened project and breaks seq ties by the later row', async () => {
    const rows = [{ version_id: 'a', seq: 4 }, { version_id: 'b', seq: 4 }, { version_id: 'c', seq: 2 }]
    const { controller } = setupVersioned([], workspaceWith(rows))
    await controller.openProject('p1')
    expect(controller.getSnapshot().canonicalVersionId).toBe('b')
  })

  it('prefers a remembered version that is still present, else falls back to the latest', async () => {
    const remembered = setupVersioned([[versionKey, 'v1']])
    await remembered.controller.openProject('p1')
    expect(remembered.controller.getSnapshot().canonicalVersionId).toBe('v1')
    expect(remembered.callbacks.onCanonicalVersionSelected).toHaveBeenCalledExactlyOnceWith('v1')

    const stale = setupVersioned([[versionKey, 'deleted-version']])
    await stale.controller.openProject('p1')
    expect(stale.controller.getSnapshot().canonicalVersionId).toBe('v3')

    const foreign = setupVersioned([[versionKey, 'foreign-org']])
    await foreign.controller.openProject('p1')
    expect(foreign.controller.getSnapshot().canonicalVersionId).toBe('v3')
  })

  it('selects the latest version when a reload resumes the remembered project', async () => {
    const { controller, services, callbacks } = setupVersioned([['leaf.project_id:o1', 'p1']])
    await controller.loadProjects()
    expect(services.openProject).toHaveBeenCalledExactlyOnceWith('p1', 'o1')
    expect(controller.getSnapshot()).toMatchObject({ openProjectId: 'p1', canonicalVersionId: 'v3' })
    expect(callbacks.onCanonicalVersionSelected).toHaveBeenCalledExactlyOnceWith('v3')
  })

  it.each([
    ['no rows', workspaceWith([])],
    ['no versions field', { project: { project_id: 'p1', org_id: 'o1' } }],
    ['only foreign rows', workspaceWith([row('x', 1, { org_id: 'o2' }), row('y', 2, { project_id: 'p2' })])],
  ])('leaves the selection empty with %s', async (_case, workspace) => {
    const { controller, callbacks } = setupVersioned([], workspace)
    await controller.openProject('p1')
    expect(controller.getSnapshot()).toMatchObject({ workspace, canonicalVersionId: null })
    expect(callbacks.onCanonicalVersionSelected).not.toHaveBeenCalled()
  })

  it('never overrides a selection made while the open was in flight', async () => {
    const { controller, services, callbacks, storage } = setupVersioned()
    const open = deferred()
    services.openProject.mockReturnValueOnce(open.promise)
    const opening = controller.openProject('p1')
    controller.selectCanonicalVersion('v1')
    open.resolve(versioned())
    await opening
    expect(controller.getSnapshot().canonicalVersionId).toBe('v1')
    expect(callbacks.onCanonicalVersionSelected).toHaveBeenCalledExactlyOnceWith('v1')
    expect(storage.getItem(versionKey)).toBe('v1')
  })

  it('applies no default in mock mode', async () => {
    const { controller, callbacks, storage } = setupVersioned()
    controller.setMock(true)
    await controller.openProject('p1')
    expect(controller.getSnapshot().canonicalVersionId).toBeNull()
    expect(callbacks.onCanonicalVersionSelected).not.toHaveBeenCalled()
    controller.selectCanonicalVersion('v2')
    expect(storage.getItem(versionKey)).toBeNull()
  })

  it('remembers the chosen version per org and project and forgets a cleared one', async () => {
    const { controller, storage } = setupVersioned()
    await controller.openProject('p1')
    controller.selectCanonicalVersion('v2')
    expect(storage.setItem).toHaveBeenCalledWith(versionKey, 'v2')
    expect(storage.getItem(versionKey)).toBe('v2')

    const next = setupVersioned([[versionKey, storage.getItem(versionKey)]])
    await next.controller.openProject('p1')
    expect(next.controller.getSnapshot().canonicalVersionId).toBe('v2')

    controller.selectCanonicalVersion(null)
    expect(storage.removeItem).toHaveBeenCalledWith(versionKey)
    expect(storage.getItem(versionKey)).toBeNull()
  })

  it('does not write a version without a settled org and project', () => {
    const storage = mapStorage()
    const { controller } = setup({ storage })
    controller.selectCanonicalVersion('v1')
    expect(storage.setItem).not.toHaveBeenCalled()
  })

  it('remembers a selected revision and keeps the revision branch unchanged', async () => {
    const { controller, callbacks, storage } = setupVersioned()
    const revision = { organization_id: 'o1', project_id: 'p1', drawing_id: 'd1', input_version_id: 'v2' }
    await controller.openProject('p1', revision)
    expect(controller.getSnapshot().canonicalVersionId).toBe('v2')
    expect(callbacks.onCanonicalVersionSelected).toHaveBeenCalledExactlyOnceWith('v2')
    expect(storage.getItem(versionKey)).toBe('v2')

    const unmatched = setupVersioned()
    expect(await unmatched.controller.openProject('p1', { ...revision, input_version_id: 'missing' })).toBeNull()
    expect(unmatched.controller.getSnapshot().canonicalVersionId).toBeNull()
    expect(unmatched.callbacks.onCanonicalVersionSelected).not.toHaveBeenCalled()
  })
})
