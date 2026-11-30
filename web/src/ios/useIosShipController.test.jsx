import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useIosShipController, shipSetupState } from './useIosShipController.js'
import { validateIosShipReadiness, fetchIosShipSources as readSources, requestIosShipApproval as postApproval } from '../site/iosShipReadiness.js'
import { readFileSync } from 'node:fs'

// Transport spies: the hook still calls every real fetch helper and validator.
const fetchIosShipReadiness = vi.fn()
const getIosShipExecution = vi.fn()
const getIosShipReceipt = vi.fn()
const requestIosShipLaunch = vi.fn()
const fetchIosShipSources = vi.fn()
const requestIosShipApproval = vi.fn()
const requestIosImportRetry = vi.fn()

const sourceOne = { source_revision: 'a'.repeat(40), source_sha256: 'b'.repeat(64),
  bundle_identifier: 'com.example.app', marketing_version: '1.0', build_number: '12', catalog_key: 'catalog-one' }
const sourceTwo = { ...sourceOne, source_revision: 'c'.repeat(40), build_number: '11' }
const sourceApproval = (source = sourceOne, overrides = {}) => ({ approval_id: 'approval-one', revision: 'r1',
  source_revision: source.source_revision, consumed_at: null, ...overrides })
const sourceCatalog = (overrides = {}) => ({ ok: true, sources: [sourceOne, sourceTwo], approvals: [sourceApproval(sourceTwo)],
  sync: { status: 'ok', registered: 2, conflicts: [], unpinned: [], refused: [] }, can_approve: true, ...overrides })

const props = { projectId: 'p1', revision: 'r1', tenantKey: 'tenant1', sessionActive: true }
const key = 'leaf.ios-ship.pointer:tenant1:p1'
const approvedReadiness = ({ projectId = 'p1', revision = 'r1', ...overrides } = {}) => validateIosShipReadiness({
  record_kind: 'leaf.ios-ship-readiness.v1', project_id: projectId,
  launchable: true, healthy: true, grant_status: 'healthy', dispatch_available: true,
  approved_launch: { approval_id: 'a1', revision, source_revision: 'source1', source_sha256: 'a'.repeat(64),
    bundle_identifier: 'com.leaf.test', marketing_version: '1.0', build_number: '12' },
  ...overrides,
}, { projectId, revision })
const emptyIosShipReadiness = (reason) => approvedReadiness({ launchable: false, healthy: false, reason })
const transport = async (url, init) => {
  const path = new URL(url, 'http://localhost')
  let data
  if (path.pathname.endsWith('/ios/sources')) {
    data = await fetchIosShipSources({ projectId: decodeURIComponent(path.pathname.split('/')[3]) })
  } else if (path.pathname.endsWith('/retry-import')) {
    data = await requestIosImportRetry(path.pathname, init)
    if (data?.error) return { ok: false, status: data.status || 409, json: async () => data }
  } else if (path.pathname.endsWith('/ios/approvals')) {
    data = await requestIosShipApproval(JSON.parse(init.body))
    if (data?.error) return { ok: false, status: data.status || 409, json: async () => data }
  } else if (path.pathname.endsWith('/readiness')) {
    const readiness = await fetchIosShipReadiness({ projectId: path.searchParams.get('project_id'), revision: path.searchParams.get('revision') })
    data = { readiness: { record_kind: readiness.kind, project_id: readiness.projectId,
      launchable: readiness.launchable, healthy: readiness.healthy, grant_status: readiness.grantStatus,
      dispatch_available: readiness.dispatchAvailable, approved_launch: readiness.approvedLaunch,
      reason: readiness.reason, setup_action: readiness.setupAction } }
  } else if (path.pathname.endsWith('/launch')) {
    const { project_id: projectId, ...approvedLaunch } = JSON.parse(init.body)
    data = { ok: true, ...await requestIosShipLaunch({ projectId, approvedLaunch, idempotencyKey: init.headers['Idempotency-Key'] }) }
  } else if (path.pathname.includes('/executions/')) {
    data = { ok: true, ...await getIosShipExecution({ projectId: path.searchParams.get('project_id'), executionId: decodeURIComponent(path.pathname.split('/').pop()) }) }
  } else if (path.pathname.includes('/receipts/')) {
    data = { ok: true, ...await getIosShipReceipt({ projectId: path.searchParams.get('project_id'), receiptId: decodeURIComponent(path.pathname.split('/').pop()) }) }
  } else throw new Error(`Unexpected request: ${path.pathname}`)
  return { ok: true, status: path.pathname.endsWith('/launch') ? 202 : 200, json: async () => data }
}
const queued = { execution_id: 'e1', status: 'queued' }
const receipt = { kind: 'leaf.ios-testflight-receipt.v1', receipt_id: 'receipt1', build_number: '12' }
const flush = async () => { await act(async () => { await Promise.resolve() }) }
const tick = async (ms = 2000) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
const mount = () => renderHook((input) => useIosShipController(input), { initialProps: props })
const launch = async (result) => { await act(async () => { await result.current.launch() }) }

const nativeReadiness = (source = sourceOne) => approvedReadiness({ revision: source.source_revision,
  approved_launch: { approval_id: 'native-approval', revision: source.source_revision,
    source_revision: source.source_revision, source_sha256: source.source_sha256,
    bundle_identifier: source.bundle_identifier, marketing_version: source.marketing_version, build_number: source.build_number } })

it('F15 explicitly selects and approves an exact native tuple without a drawing', async () => {
  const { result } = renderHook(() => useIosShipController({ ...props, revision: null }))
  await flush()
  expect(result.current.revision).toBeNull()
  expect(result.current.selectedSourceRevision).toBeNull()
  expect(fetchIosShipReadiness).not.toHaveBeenCalled()
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).not.toHaveBeenCalled()
  fetchIosShipReadiness.mockResolvedValue(nativeReadiness())
  act(() => { expect(result.current.selectSource(sourceOne.source_revision)).toBe(true) })
  await flush()
  expect(result.current.revision).toBe(sourceOne.source_revision)
  expect(result.current.selectedSourceAvailable).toBe(true)
  expect(fetchIosShipReadiness).toHaveBeenLastCalledWith({ projectId: 'p1', revision: sourceOne.source_revision })
  expect(requestIosShipApproval).not.toHaveBeenCalled()
  expect(requestIosShipLaunch).not.toHaveBeenCalled()
  const approval = sourceApproval(sourceOne, { revision: sourceOne.source_revision })
  requestIosShipApproval.mockResolvedValueOnce({ ok: true, approval })
  fetchIosShipSources.mockResolvedValue(sourceCatalog({ approvals: [approval] }))
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).toHaveBeenCalledWith({ revision: sourceOne.source_revision,
    source_revision: sourceOne.source_revision, source_sha256: sourceOne.source_sha256,
    bundle_identifier: sourceOne.bundle_identifier, marketing_version: sourceOne.marketing_version, build_number: sourceOne.build_number })
  expect(result.current.approvals).toEqual([approval])
  expect(result.current.phase).toBe('ready')
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
})

it('F15 never selects a missing source or grants approval authority locally', async () => {
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ sources: [] }))
  const { result } = renderHook(() => useIosShipController({ ...props, revision: null }))
  await flush()
  act(() => { expect(result.current.selectSource(sourceOne.source_revision)).toBe(false) })
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(result.current.selectedSourceRevision).toBeNull()
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ can_approve: false }))
  await act(async () => { await result.current.refreshSources() })
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).not.toHaveBeenCalled()
})

it.each([{ projectId: 'p2' }, { tenantKey: 'tenant2' }, { sessionActive: false }])('F15 clears selection on scope change %j', async (patch) => {
  const { result, rerender } = renderHook((input) => useIosShipController(input), { initialProps: { ...props, revision: null } })
  await flush()
  let resolveOld
  fetchIosShipReadiness.mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve }))
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  rerender({ ...props, revision: null, ...patch })
  expect(result.current.selectedSourceRevision).toBeNull()
  expect(result.current.revision).toBeNull()
  await flush()
  await act(async () => { resolveOld(nativeReadiness()) })
  expect(result.current.phase).not.toBe('ready')
  rerender({ ...props, revision: null })
  await flush()
  expect(result.current.selectedSourceRevision).toBeNull()
})

it('F15 changes readiness identity and ignores the previous selection response', async () => {
  const { result } = mount()
  await flush()
  let resolveOld
  fetchIosShipReadiness.mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve }))
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  fetchIosShipReadiness.mockResolvedValue(nativeReadiness(sourceTwo))
  act(() => { result.current.selectSource(sourceTwo.source_revision) })
  expect(result.current.phase).not.toBe('ready')
  await flush()
  await act(async () => { resolveOld(nativeReadiness()) })
  expect(result.current.revision).toBe(sourceTwo.source_revision)
  expect(result.current.readiness.approvedLaunch.source_revision).toBe(sourceTwo.source_revision)
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).not.toHaveBeenCalled()
})

it.each([{ sources: [] }, { sources: [{ ...sourceOne, source_sha256: 'd'.repeat(64) }] }])('F15 fences removed or replaced catalog tuples %j', async ({ sources }) => {
  fetchIosShipReadiness.mockResolvedValue(nativeReadiness())
  const { result } = mount()
  await flush()
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  expect(result.current.phase).toBe('ready')
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ sources }))
  await act(async () => { await result.current.refreshSources() })
  expect(result.current.selectedSourceAvailable).toBe(false)
  expect(result.current.phase).not.toBe('ready')
  await act(async () => { await result.current.approve(sourceOne.source_revision); await result.current.launch() })
  expect(requestIosShipApproval).not.toHaveBeenCalled()
  expect(requestIosShipLaunch).not.toHaveBeenCalled()
})

it('F15 preserves legacy revision and drawing approvals until deliberate native selection', async () => {
  const { result, rerender } = mount()
  await flush()
  expect(result.current.revision).toBe('r1')
  expect(result.current.selectedSourceRevision).toBeNull()
  expect(result.current.approvals).toContainEqual(sourceApproval(sourceTwo))
  fetchIosShipReadiness.mockResolvedValue(nativeReadiness())
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  rerender({ ...props, revision: 'r2' })
  await flush()
  expect(result.current.revision).toBe(sourceOne.source_revision)
  expect(result.current.phase).toBe('ready')
})

it('F15 refuses consumed native approval even if an older readiness read is launchable', async () => {
  fetchIosShipReadiness.mockResolvedValue(nativeReadiness())
  fetchIosShipSources.mockResolvedValue(sourceCatalog({ approvals: [sourceApproval(sourceOne,
    { revision: sourceOne.source_revision, consumed_at: '2026-10-27' })] }))
  const { result } = mount()
  await flush()
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  expect(result.current.phase).not.toBe('ready')
  await act(async () => { await result.current.approve(sourceOne.source_revision); await result.current.launch() })
  expect(requestIosShipApproval).not.toHaveBeenCalled()
  expect(requestIosShipLaunch).not.toHaveBeenCalled()
})

it('F15 recovers a native execution without selecting a source or allowing a source switch', async () => {
  sessionStorage.setItem(key, JSON.stringify({ execution_id: 'e1', revision: sourceOne.source_revision }))
  const { result } = renderHook(() => useIosShipController({ ...props, revision: null }))
  await flush()
  expect(result.current.selectedSourceRevision).toBeNull()
  expect(result.current.execution).toEqual(queued)
  expect(result.current.phase).toBe('running')
  act(() => { expect(result.current.selectSource(sourceTwo.source_revision)).toBe(false) })
})

it('F15 locks selection during approval, submission, execution and an unknown launch outcome', async () => {
  fetchIosShipReadiness.mockResolvedValue(nativeReadiness())
  const { result } = mount()
  await flush()
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  let resolveApproval
  requestIosShipApproval.mockReturnValueOnce(new Promise((resolve) => { resolveApproval = resolve }))
  let pending
  act(() => { pending = result.current.approve(sourceOne.source_revision); expect(result.current.selectSource(sourceTwo.source_revision)).toBe(false) })
  await act(async () => { resolveApproval({ ok: true, approval: sourceApproval(sourceOne, { revision: sourceOne.source_revision }) }); await pending })
  let rejectLaunch
  requestIosShipLaunch.mockReturnValueOnce(new Promise((resolve, reject) => { rejectLaunch = reject }))
  act(() => { pending = result.current.launch(); expect(result.current.selectSource(sourceTwo.source_revision)).toBe(false) })
  await act(async () => { rejectLaunch(new Error('connection lost')); await pending })
  expect(result.current.selectionLocked).toBe(true)
  act(() => { expect(result.current.selectSource(sourceTwo.source_revision)).toBe(false) })
  await launch(result)
  expect(result.current.phase).toBe('running')
  act(() => { expect(result.current.selectSource(sourceTwo.source_revision)).toBe(false) })
  expect(result.current.revision).toBe(sourceOne.source_revision)
})

it('F15 keeps an unknown approval fenced until the catalog can be read back', async () => {
  const { result } = renderHook(() => useIosShipController({ ...props, revision: null }))
  await flush()
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  requestIosShipApproval.mockRejectedValueOnce(new Error('connection lost'))
  fetchIosShipSources.mockRejectedValueOnce(new Error('catalog unavailable'))
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(result.current.selectionLocked).toBe(true)
  act(() => { expect(result.current.selectSource(sourceTwo.source_revision)).toBe(false) })
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  await act(async () => { await result.current.refreshSources() })
  act(() => { expect(result.current.selectSource(sourceTwo.source_revision)).toBe(true) })
  await flush()
  expect(result.current.revision).toBe(sourceTwo.source_revision)
})

it('F15 refuses a readiness tuple that differs from the selected source digest', async () => {
  fetchIosShipReadiness.mockResolvedValue(nativeReadiness({ ...sourceOne, source_sha256: 'd'.repeat(64) }))
  const { result } = mount()
  await flush()
  act(() => { result.current.selectSource(sourceOne.source_revision) })
  await flush()
  expect(result.current.phase).not.toBe('ready')
  await launch(result)
  expect(requestIosShipLaunch).not.toHaveBeenCalled()
})

it('J2 row6 switching the served profile preserves execution ownership and resumes following', async () => {
  const app = readFileSync(`${process.cwd()}/src/App.jsx`, 'utf8')
  expect(app).toContain("const shipControllerLive = ENV_IOS_SURFACE && surfaceSlots.toolbar.profile === 'ship' && !mock && signedIn")
  expect(app).toContain('enabled: shipControllerLive')
  expect(app).toContain('ship={ship}')
  const { result, rerender } = renderHook((input) => useIosShipController(input), { initialProps: { ...props, enabled: true } })
  await flush()
  await launch(result)
  const execution = result.current.execution
  expect(execution.execution_id).toBe('e1')
  rerender({ ...props, enabled: false })
  await flush()
  expect(result.current.phase).toBe('idle')
  expect(result.current.execution).toBe(execution)
  const reads = getIosShipExecution.mock.calls.length
  await tick(4000)
  expect(getIosShipExecution).toHaveBeenCalledTimes(reads)
  rerender({ ...props, enabled: true })
  await flush()
  expect(result.current.phase).toBe('running')
  expect(result.current.execution.execution_id).toBe('e1')
  getIosShipExecution.mockResolvedValue({ execution: { ...queued, status: 'succeeded' } })
  await tick()
  expect(result.current.phase).toBe('succeeded')
})

beforeEach(() => {
  vi.useFakeTimers()
  vi.resetAllMocks()
  sessionStorage.clear()
  vi.stubGlobal('fetch', vi.fn(transport))
  fetchIosShipReadiness.mockResolvedValue(approvedReadiness())
  requestIosShipLaunch.mockResolvedValue({ ok: true, execution: queued })
  getIosShipExecution.mockResolvedValue({ execution: queued })
  getIosShipReceipt.mockResolvedValue({ receipt })
  fetchIosShipSources.mockResolvedValue(sourceCatalog())
  requestIosShipApproval.mockResolvedValue({ ok: true, approval: sourceApproval() })
  requestIosImportRetry.mockResolvedValue({ ok: true, import: { source_revision: sourceOne.source_revision, state: 'uploaded', reason: null } })
})
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); sessionStorage.clear() })

it('W2 exposes imports and defaults an older sources response to an empty list', async () => {
  const imports = [{ source_revision: sourceOne.source_revision, state: 'exporting', reason: null }]
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ imports }))
  const { result } = mount()
  await flush()
  expect(result.current.imports).toEqual(imports)
  await act(async () => { await result.current.refreshSources() })
  expect(result.current.imports).toEqual([])
  expect(result.current.sourcesError).toBeNull()
})

it('W2 posts the exact retry route once and stays pending through the sources refresh', async () => {
  const entry = { source_revision: sourceOne.source_revision, state: 'stalled', reason: null }
  fetchIosShipSources.mockResolvedValue(sourceCatalog({ imports: [entry] }))
  let resolveRetry
  requestIosImportRetry.mockReturnValueOnce(new Promise((resolve) => { resolveRetry = resolve }))
  const { result } = mount()
  await flush()
  let first
  let second
  act(() => { first = result.current.retryImport(entry.source_revision); second = result.current.retryImport(entry.source_revision) })
  expect(await second).toBeNull()
  expect(requestIosImportRetry).toHaveBeenCalledTimes(1)
  expect(requestIosImportRetry).toHaveBeenCalledWith(`/api/projects/p1/ios/sources/${entry.source_revision}/retry-import`,
    expect.objectContaining({ method: 'POST' }))
  expect(result.current.retryingImports).toEqual([entry.source_revision])
  expect(fetchIosShipSources).toHaveBeenCalledTimes(1)
  let resolveSources
  fetchIosShipSources.mockReturnValueOnce(new Promise((resolve) => { resolveSources = resolve }))
  await act(async () => { resolveRetry({ ok: true, import: { ...entry, state: 'uploaded' } }) })
  expect(fetchIosShipSources).toHaveBeenCalledTimes(2)
  expect(result.current.retryingImports).toEqual([entry.source_revision])
  await act(async () => { resolveSources(sourceCatalog({ imports: [{ ...entry, state: 'importing' }] })); await first })
  expect(result.current.imports[0].state).toBe('importing')
  expect(result.current.retryingImports).toEqual([])
})

it.each([
  [409, 'This revision cannot be retried. Refresh imported sources.'],
  [404, 'This revision is unavailable. Refresh imported sources.'],
  [503, 'Could not retry this import. Try again.'],
])('W2 maps retry failure %s to plain text and preserves the row', async (status, expected) => {
  const entry = { source_revision: sourceOne.source_revision, state: 'refused', reason: 'transient' }
  fetchIosShipSources.mockResolvedValue(sourceCatalog({ imports: [entry] }))
  requestIosImportRetry.mockResolvedValueOnce({ status, error: { code: 'retry_not_allowed', message: 'private provider detail' } })
  const { result } = mount()
  await flush()
  await act(async () => { await result.current.retryImport(entry.source_revision) })
  expect(result.current.sourcesError).toBe(expected)
  expect(result.current.imports).toEqual([entry])
  expect(result.current.retryingImports).toEqual([])
  expect(fetchIosShipSources).toHaveBeenCalledTimes(1)
})

it('W2 ignores a retry reply after switching projects', async () => {
  const entry = { source_revision: sourceOne.source_revision, state: 'stalled', reason: null }
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ imports: [entry] }))
  let resolveRetry
  requestIosImportRetry.mockReturnValueOnce(new Promise((resolve) => { resolveRetry = resolve }))
  const { result, rerender } = mount()
  await flush()
  let pending
  act(() => { pending = result.current.retryImport(entry.source_revision) })
  rerender({ ...props, projectId: 'p2' })
  await flush()
  expect(result.current.imports).toEqual([])
  expect(result.current.retryingImports).toEqual([])
  await act(async () => { resolveRetry({ ok: true, import: entry }); await pending })
  expect(fetchIosShipSources).toHaveBeenCalledTimes(2)
  expect(result.current.imports).toEqual([])
  expect(result.current.sourcesError).toBeNull()
})

it('B4D row1 reads the project catalog once across drawing version changes', async () => {
  const { result, rerender } = mount()
  await flush()
  expect(fetchIosShipSources).toHaveBeenCalledTimes(1)
  expect(result.current.sources).toEqual([sourceOne, sourceTwo])
  expect(result.current.approvals).toEqual([sourceApproval(sourceTwo)])
  expect(result.current.sync.status).toBe('ok')
  expect(result.current.canApprove).toBe(true)
  rerender({ ...props, revision: 'r2' })
  await flush()
  expect(fetchIosShipSources).toHaveBeenCalledTimes(1)
  expect(result.current.sources).toEqual([sourceOne, sourceTwo])
})

it('B4D row2 inactive or missing project scopes never read the catalog', async () => {
  for (const patch of [{ enabled: false }, { sessionActive: false }, { projectId: null }]) {
    const hook = renderHook(() => useIosShipController({ ...props, ...patch }))
    await flush()
    expect(hook.result.current).toMatchObject({ sources: [], approvals: [], sync: null, canApprove: false, sourcesError: null })
    hook.unmount()
  }
  expect(fetchIosShipSources).not.toHaveBeenCalled()
})

it('B4D row3 submits only the catalog tuple and refreshes sources and readiness', async () => {
  let resolveApproval
  requestIosShipApproval.mockReturnValueOnce(new Promise((resolve) => { resolveApproval = resolve }))
  const { result } = mount()
  await flush()
  let pending
  act(() => { pending = result.current.approve(sourceOne.source_revision) })
  expect(result.current.approving).toBe(true)
  expect(result.current.busy).toBe(false)
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  expect(requestIosShipApproval).toHaveBeenCalledWith({ revision: 'r1', source_revision: sourceOne.source_revision,
    source_sha256: sourceOne.source_sha256, bundle_identifier: sourceOne.bundle_identifier,
    marketing_version: sourceOne.marketing_version, build_number: sourceOne.build_number })
  await act(async () => {
    resolveApproval({ ok: true, approval: sourceApproval() })
    expect(await pending).toEqual({ approval: sourceApproval(), readBack: false })
  })
  expect(result.current.approving).toBe(false)
  expect(fetchIosShipSources).toHaveBeenCalledTimes(2)
  expect(fetchIosShipReadiness).toHaveBeenCalledTimes(2)
})

it('B4D row4 locks a second synchronous approval before the request settles', async () => {
  let resolveApproval
  requestIosShipApproval.mockReturnValueOnce(new Promise((resolve) => { resolveApproval = resolve }))
  const { result } = mount()
  await flush()
  let first
  let second
  act(() => { first = result.current.approve(sourceOne.source_revision); second = result.current.approve(sourceOne.source_revision) })
  expect(await second).toBeNull()
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  await act(async () => { resolveApproval({ ok: true, approval: sourceApproval() }); await first })
})

it('B4D row5 owner version and catalog membership are required for approval', async () => {
  for (const [canApprove, revision, selected] of [[false, 'r1', sourceOne.source_revision], [true, null, sourceOne.source_revision], [true, 'r1', 'unknown']]) {
    fetchIosShipSources.mockResolvedValue(sourceCatalog({ can_approve: canApprove }))
    const hook = renderHook(() => useIosShipController({ ...props, revision }))
    await flush()
    await act(async () => { expect(await hook.result.current.approve(selected)).toBeUndefined() })
    expect(hook.result.current.approving).toBe(false)
    hook.unmount()
  }
  expect(requestIosShipApproval).not.toHaveBeenCalled()
})

it.each(['approval_consumed', 'approval_tuple_mismatch'])('B4D row6 preserves the %s refusal and rereads sources', async (code) => {
  requestIosShipApproval.mockResolvedValueOnce({ error: { code, message: `Approval refused: ${code}` } })
  const { result } = mount()
  await flush()
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeUndefined() })
  expect(result.current.sourcesError).toBe('Something went wrong. Try again.')
  expect(result.current.approving).toBe(false)
  expect(fetchIosShipSources).toHaveBeenCalledTimes(2)
})

it('B4D row7 reads back a lost approval response before allowing another write', async () => {
  requestIosShipApproval.mockRejectedValueOnce(new Error('connection lost'))
  const { result } = mount()
  await flush()
  fetchIosShipSources.mockResolvedValue(sourceCatalog({ approvals: [sourceApproval()] }))
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toEqual({ approval: null, readBack: true }) })
  expect(result.current.sourcesError).toBeNull()
  expect(result.current.approvals).toEqual([sourceApproval()])
  expect(result.current.approving).toBe(false)
  expect(fetchIosShipReadiness).toHaveBeenCalledTimes(2)
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeUndefined() })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
})

it('B4D row7b permits a retry only after a readback with no matching approval', async () => {
  requestIosShipApproval.mockRejectedValueOnce(new Error('connection lost'))
  const { result } = mount()
  await flush()
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(result.current.sourcesError).toBe('connection lost')
  expect(result.current.approving).toBe(false)
  expect(fetchIosShipSources).toHaveBeenCalledTimes(2)
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(2)
})

it('B4D row8 an old approval reply cannot write into the next project', async () => {
  let rejectApproval
  requestIosShipApproval.mockReturnValueOnce(new Promise((resolve, reject) => { rejectApproval = reject }))
  const { result, rerender } = mount()
  await flush()
  let pending
  act(() => { pending = result.current.approve(sourceOne.source_revision) })
  fetchIosShipSources.mockResolvedValue(sourceCatalog({ sources: [], approvals: [], can_approve: false }))
  rerender({ ...props, projectId: 'p2' })
  await flush()
  await act(async () => { rejectApproval(new Error('old connection lost')); await pending })
  expect(result.current).toMatchObject({ sources: [], approvals: [], canApprove: false, sourcesError: null, approving: false })
  expect(fetchIosShipSources).toHaveBeenCalledTimes(2)
})

it('B4D row9 rejects secret fields and incomplete tuples without exposing their values', async () => {
  const { result } = mount()
  await flush()
  const previous = result.current.sources
  for (const [data, field] of [
    [sourceCatalog({ extra: { api_key: 'do-not-display' } }), 'api_key'],
    [sourceCatalog({ sources: [{ ...sourceOne, build_number: undefined }] }), 'build_number'],
  ]) {
    fetchIosShipSources.mockResolvedValueOnce(data)
    await act(async () => { expect(await result.current.refreshSources()).toBeNull() })
    expect(result.current.sourcesError).not.toContain(field)
    expect(result.current.sourcesError).not.toContain('do-not-display')
    expect(result.current.sources).toBe(previous)
  }
})

it('B4D row10 accepts the original catalog shape without granting approval', async () => {
  fetchIosShipSources.mockResolvedValue({ ok: true, sources: [sourceOne], approvals: [] })
  const { result } = mount()
  await flush()
  expect(result.current).toMatchObject({ sources: [sourceOne], approvals: [], sync: null, canApprove: false, sourcesError: null })
})

it.each([false, true])('B4D row21 holds an unknown approval until a successful readback, recorded %s', async (recorded) => {
  const { result } = mount()
  await flush()
  requestIosShipApproval.mockRejectedValueOnce(new Error('connection lost'))
  fetchIosShipSources.mockRejectedValueOnce(new Error('catalog unavailable'))
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(result.current.approving).toBe(false)
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeUndefined() })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  expect(result.current.sourcesError).toBe("The last approval's outcome is unknown. Refresh the sources to confirm it before approving again.")
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ approvals: recorded ? [sourceApproval()] : [] }))
  await act(async () => { await result.current.refreshSources() })
  expect(result.current.sourcesError).toBeNull()
  expect(result.current.approvals).toEqual(recorded ? [sourceApproval()] : [])
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(recorded ? 1 : 2)
})

it('B4D row22 rejects invalid source grammars by field and retains the previous catalog', async () => {
  const { result } = mount()
  await flush()
  const previousSources = result.current.sources
  const previousApprovals = result.current.approvals
  for (const [field, value] of [
    ['bundle_identifier', '/tmp/build/Example.app'], ['catalog_key', '../../x'],
    ['repository', 'ftp://x'], ['source_revision', 'a'.repeat(41)],
    ['source_sha256', 'g'.repeat(64)], ['marketing_version', '1.0-beta'],
    ['build_number', '12x'], ['imported_at', 'x'.repeat(65)],
    ['source_revision', `${'a'.repeat(40)}\n`], ['repository', 'https://example.test/ bad'],
  ]) {
    const data = sourceCatalog({ sources: [{ ...sourceOne, [field]: value }] })
    fetchIosShipSources.mockResolvedValueOnce(data)
    let failure
    try { await readSources({ projectId: 'p1' }) } catch (cause) { failure = cause }
    expect(failure).toBeInstanceOf(Error)
    expect(failure.message).toContain(field)
    expect(failure.message).not.toContain(value)
    fetchIosShipSources.mockResolvedValueOnce(data)
    await act(async () => { expect(await result.current.refreshSources()).toBeNull() })
    expect(result.current.sourcesError).not.toContain(field)
    expect(result.current.sourcesError).not.toContain(value)
    expect(result.current.sources).toBe(previousSources)
    expect(result.current.approvals).toBe(previousApprovals)
  }
  await expect(readSources({ projectId: 'p1' })).resolves.toMatchObject({ sources: [sourceOne, sourceTwo] })
})

it('B4D row24 a successful POST with failed readback holds retry until sources are confirmed', async () => {
  const { result } = mount()
  await flush()
  fetchIosShipSources.mockRejectedValueOnce(new Error('catalog unavailable'))
  await act(async () => {
    expect(await result.current.approve(sourceOne.source_revision)).toEqual({ approval: sourceApproval(), readBack: false })
  })
  expect(result.current.approving).toBe(false)
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeUndefined() })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  expect(result.current.sourcesError).toBe("The last approval's outcome is unknown. Refresh the sources to confirm it before approving again.")
  await act(async () => { await result.current.refreshSources() })
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(2)
})

it('B4D row25 holds two unknown source tuples independently until a project readback', async () => {
  fetchIosShipSources.mockResolvedValue(sourceCatalog({ approvals: [] }))
  const { result } = mount()
  await flush()
  for (const source of [sourceOne, sourceTwo]) {
    requestIosShipApproval.mockRejectedValueOnce(new Error('connection lost'))
    fetchIosShipSources.mockRejectedValueOnce(new Error('catalog unavailable'))
    await act(async () => { await result.current.approve(source.source_revision) })
  }
  for (const source of [sourceOne, sourceTwo]) {
    await act(async () => { expect(await result.current.approve(source.source_revision)).toBeUndefined() })
    expect(result.current.sourcesError).toBe("The last approval's outcome is unknown. Refresh the sources to confirm it before approving again.")
  }
  expect(requestIosShipApproval).toHaveBeenCalledTimes(2)
  await act(async () => { await result.current.refreshSources() })
  for (const source of [sourceOne, sourceTwo]) {
    await act(async () => { await result.current.approve(source.source_revision) })
  }
  expect(requestIosShipApproval).toHaveBeenCalledTimes(4)
})

it('B4D row26 retains the request revision hold when a pending POST loses its scope', async () => {
  let rejectApproval
  requestIosShipApproval.mockReturnValueOnce(new Promise((resolve, reject) => { rejectApproval = reject }))
  const { result, rerender } = mount()
  await flush()
  let pending
  act(() => { pending = result.current.approve(sourceOne.source_revision) })
  rerender({ ...props, revision: 'r2' })
  await flush()
  await act(async () => { rejectApproval(new Error('connection lost')); await pending })
  rerender(props)
  await flush()
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeUndefined() })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  expect(result.current.sourcesError).toBe("The last approval's outcome is unknown. Refresh the sources to confirm it before approving again.")
  await act(async () => { await result.current.refreshSources() })
  await act(async () => { await result.current.approve(sourceOne.source_revision) })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(2)
})

it('B4D row27 holds a 503 outcome but permits retry after a 409 refusal', async () => {
  for (const status of [503, 409]) {
    requestIosShipApproval.mockClear()
    const { result, unmount } = mount()
    await flush()
    requestIosShipApproval.mockResolvedValue({ status, error: { code: 'approval_unavailable', message: `Approval refused (${status})` } })
    fetchIosShipSources.mockRejectedValueOnce(new Error('catalog unavailable'))
    await act(async () => { await result.current.approve(sourceOne.source_revision) })
    expect(result.current.sourcesError).toBe('Something went wrong. Try again.')
    fetchIosShipSources.mockRejectedValueOnce(new Error('catalog unavailable'))
    await act(async () => { await result.current.approve(sourceOne.source_revision) })
    expect(requestIosShipApproval).toHaveBeenCalledTimes(status === 503 ? 1 : 2)
    expect(result.current.sourcesError).toBe(status === 503
      ? "The last approval's outcome is unknown. Refresh the sources to confirm it before approving again."
      : 'Something went wrong. Try again.')
    unmount()
    fetchIosShipSources.mockReset().mockResolvedValue(sourceCatalog())
  }
})

it('B4D row28 rejects malformed approval request fields before fetching', async () => {
  const fetchImpl = vi.fn()
  for (const [field, value] of [
    ['build_number', '12x'], ['marketing_version', '1'], ['bundle_identifier', '/tmp/x'],
    ['source_revision', 'a'.repeat(39)], ['source_sha256', 'b'.repeat(63)],
    ['bundle_identifier', `com.${'a'.repeat(252)}`], ['marketing_version', `${'1'.repeat(19)}.0`],
    ['build_number', '1'.repeat(19)], ['source_revision', `${sourceOne.source_revision}\n`],
    ['revision', 'r1\n'],
  ]) {
    await expect(postApproval({ projectId: 'p1', revision: field === 'revision' ? value : 'r1',
      source: { ...sourceOne, [field]: value }, fetchImpl })).rejects.toThrow(`approval request field invalid: ${field}`)
  }
  expect(fetchImpl).not.toHaveBeenCalled()
})

it('B4D row29 refuses a trailing newline in sync status and accepts its full match', async () => {
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ sync: { status: 'ok\n', registered: 2 } }))
  await expect(readSources({ projectId: 'p1' })).rejects.toThrow('source catalog field invalid: sync.status')
  await expect(readSources({ projectId: 'p1' })).resolves.toMatchObject({ sync: { status: 'ok' } })
})

it('B4D row30 replaces unreadable server errors with a short sentence', async () => {
  const { result } = mount()
  await flush()
  for (const length of [5000, 100]) {
    const text = 'x'.repeat(length)
    requestIosShipApproval.mockResolvedValueOnce({ status: 409, error: { code: 'approval_unavailable', message: text } })
    await act(async () => { await result.current.approve(sourceOne.source_revision) })
    expect(result.current.sourcesError).toBe('Something went wrong. Try again.')
  }
})

it('B4D row23 validates approval responses and holds retry while their outcome is unknown', async () => {
  const malformed = { ok: true, approval: sourceApproval(sourceOne, { approval_id: 'x'.repeat(4096) }) }
  requestIosShipApproval.mockResolvedValueOnce(malformed)
  let failure
  try { await postApproval({ projectId: 'p1', revision: 'r1', source: sourceOne }) } catch (cause) { failure = cause }
  expect(failure).toBeInstanceOf(Error)
  expect(failure.message).toContain('approval_id')
  expect(failure.message).not.toContain(malformed.approval.approval_id)
  expect(failure.status).toBeUndefined()
  requestIosShipApproval.mockClear()
  const { result } = mount()
  await flush()
  requestIosShipApproval.mockResolvedValueOnce(malformed)
  let rejectReadBack
  fetchIosShipSources.mockReturnValueOnce(new Promise((resolve, reject) => { rejectReadBack = reject }))
  let pending
  act(() => { pending = result.current.approve(sourceOne.source_revision) })
  await flush()
  expect(fetchIosShipSources).toHaveBeenCalledTimes(2)
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeNull() })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  await act(async () => { rejectReadBack(new Error('catalog unavailable')); await pending })
  expect(result.current.sourcesError).toBe('Something went wrong. Try again.')
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeUndefined() })
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  fetchIosShipSources.mockResolvedValueOnce(sourceCatalog({ approvals: [sourceApproval()] }))
  await act(async () => { await result.current.refreshSources() })
  await act(async () => { expect(await result.current.approve(sourceOne.source_revision)).toBeUndefined() })
  expect(result.current.sourcesError).toBeNull()
  expect(requestIosShipApproval).toHaveBeenCalledTimes(1)
  requestIosShipApproval.mockResolvedValueOnce({ ok: true, approval: { ...sourceApproval(), extra: 'discard' } })
  await expect(postApproval({ projectId: 'p1', revision: 'r1', source: sourceOne })).resolves.toEqual(sourceApproval())
})

it('I1 row1 maps named setup states and transport failures', async () => {
  for (const [record, phase, setupState] of [
    [emptyIosShipReadiness('no_approved_project_revision'), 'setup-required', 'no-approved-revision'],
    [emptyIosShipReadiness('provider_unavailable'), 'unavailable', 'executor-unavailable'],
    [validateIosShipReadiness({ record_kind: 'leaf.ios-ship-readiness.v1', healthy: false, launchable: false, reason: 'unhealthy', grant_status: 'expired' }, { projectId: 'p1' }), 'setup-required', 'grant-not-ready'],
    [emptyIosShipReadiness('unreachable'), 'unavailable', 'none'],
  ]) {
    fetchIosShipReadiness.mockResolvedValue(record)
    const { result, unmount } = mount()
    await flush()
    expect(result.current.phase).toBe(phase)
    expect(result.current.readiness.setupState).toBe(setupState)
    unmount()
  }
  expect(shipSetupState({ reason: 'mini_busy' })).toBe('executor-busy')
  expect(shipSetupState({ reason: 'revision_mismatch' })).toBe('no-approved-revision')
  expect(shipSetupState({ setupAction: 'renew-grant' })).toBe('grant-not-ready')
})

it('ios-mini-states row1 setup action mini-busy reads executor-busy ahead of the grant branch', () => {
  expect(shipSetupState({ reason: 'unhealthy', setupAction: 'mini-busy' })).toBe('executor-busy')
  expect(shipSetupState({ reason: 'unhealthy', setup_action: 'mini-busy' })).toBe('executor-busy')
  expect(shipSetupState({ reason: 'unhealthy', setupAction: 'mini-busy', grantStatus: 'unavailable' })).toBe('executor-busy')
  expect(shipSetupState({ reason: 'unhealthy', setup_action: 'mini-busy', grant_status: 'unavailable' })).toBe('executor-busy')
  expect(shipSetupState({ reason: 'no_approved_project_revision', setupAction: 'mini-busy' })).toBe('no-approved-revision')
})

it('ios-mini-states row2 setup action mini-unavailable reads executor-unavailable ahead of the grant branch', () => {
  expect(shipSetupState({ reason: 'unhealthy', setupAction: 'mini-unavailable' })).toBe('executor-unavailable')
  expect(shipSetupState({ reason: 'unhealthy', setup_action: 'mini-unavailable' })).toBe('executor-unavailable')
  expect(shipSetupState({ reason: 'unhealthy', setupAction: 'mini-unavailable', grantStatus: 'unavailable' })).toBe('executor-unavailable')
  expect(shipSetupState({ reason: 'unhealthy', setup_action: 'mini-unavailable', grant_status: 'unavailable' })).toBe('executor-unavailable')
  expect(shipSetupState({ reason: 'no_approved_project_revision', setupAction: 'mini-unavailable' })).toBe('no-approved-revision')
})

it('ios-mini-states row3 a server-shaped mini readiness reaches the hook as its named state', async () => {
  for (const [setupAction, setupState] of [
    ['mini-busy', 'executor-busy'],
    ['mini-unavailable', 'executor-unavailable'],
  ]) {
    fetchIosShipReadiness.mockResolvedValue(validateIosShipReadiness({
      record_kind: 'leaf.ios-ship-readiness.v1', healthy: false, launchable: false,
      reason: 'unhealthy', grant_status: null, setup_action: setupAction,
    }, { projectId: 'p1' }))
    const { result, unmount } = mount()
    await flush()
    expect(result.current.readiness.setupState).toBe(setupState)
    expect(result.current.phase).toBe('setup-required')
    unmount()
  }
})

it('I1 row2 synchronously locks launch before awaiting one request', async () => {
  let resolveLaunch
  requestIosShipLaunch.mockReturnValue(new Promise((resolve) => { resolveLaunch = resolve }))
  const { result } = mount()
  await flush()
  expect(result.current.phase).toBe('ready')
  let first
  act(() => { first = result.current.launch(); result.current.launch() })
  expect(requestIosShipLaunch).toHaveBeenCalledTimes(1)
  expect(result.current.phase).toBe('launching')
  expect(requestIosShipLaunch.mock.calls[0][0].idempotencyKey).toBe('ios-ship:p1:a1')
  await act(async () => { resolveLaunch({ execution: queued }); await first })
  expect(result.current.phase).toBe('running')
  expect(result.current.execution).toEqual(queued)
  expect(JSON.parse(sessionStorage.getItem(key))).toMatchObject({ execution_id: 'e1', revision: 'r1' })
})

it('I1 row3 a slow old project cannot replace the new project or retain its execution', async () => {
  const { result, rerender } = mount()
  await flush()
  requestIosShipLaunch.mockResolvedValue({ execution: { ...queued, status: 'succeeded', receipt_id: 'receipt1' } })
  await launch(result)
  await flush()
  expect(result.current.receipt).toEqual(receipt)
  let resolveOld
  fetchIosShipReadiness.mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve }))
  act(() => { result.current.refresh() })
  fetchIosShipReadiness.mockResolvedValue(approvedReadiness({ projectId: 'p2' }))
  rerender({ ...props, projectId: 'p2' })
  expect(result.current.execution).toBeNull()
  expect(result.current.receipt).toBeNull()
  await flush()
  await act(async () => { resolveOld(approvedReadiness()) })
  expect(result.current.readiness.projectId).toBe('p2')
  expect(result.current.phase).toBe('ready')
})

it('I1 row4 follows to a receipt and preserves execution on a poll error', async () => {
  const { result } = mount()
  await flush()
  await launch(result)
  getIosShipExecution.mockRejectedValueOnce(new Error('temporary outage'))
  await tick()
  expect(result.current.execution).toEqual(queued)
  expect(result.current.error).toBe('temporary outage')
  getIosShipExecution.mockResolvedValueOnce({ execution: { ...queued, status: 'running', stage: 'BUILT' } })
    .mockResolvedValueOnce({ execution: { ...queued, status: 'succeeded', receipt_id: 'receipt1' } })
  await act(async () => { await result.current.refresh() })
  await tick()
  expect(result.current.execution.status).toBe('running')
  await tick()
  expect(result.current.phase).toBe('succeeded')
  expect(result.current.receipt).toEqual(receipt)
  expect(getIosShipReceipt).toHaveBeenCalledTimes(1)
  expect(sessionStorage.getItem(key)).toBeNull()
})

it('I1 row5 recovers only the tenant and project pointer and clears a 404', async () => {
  sessionStorage.setItem('leaf.ios-ship.pointer:tenant1:other', JSON.stringify({ execution_id: 'other' }))
  sessionStorage.setItem('leaf.ios-ship.pointer:other:p1', JSON.stringify({ execution_id: 'other-tenant' }))
  let hook = mount()
  await flush()
  expect(getIosShipExecution).not.toHaveBeenCalled()
  hook.unmount()
  sessionStorage.setItem(key, JSON.stringify({ execution_id: 'e1', revision: 'r1', at: '2026-09-17' }))
  hook = mount()
  await flush()
  expect(getIosShipExecution).toHaveBeenCalledWith({ projectId: 'p1', executionId: 'e1' })
  expect(hook.result.current.phase).toBe('running')
  await tick()
  expect(getIosShipExecution).toHaveBeenCalledTimes(2)
  hook.unmount()
  getIosShipExecution.mockRejectedValueOnce(Object.assign(new Error('missing'), { status: 404 }))
  hook = mount()
  await flush()
  expect(sessionStorage.getItem(key)).toBeNull()
  expect(hook.result.current.error).toBeNull()
  hook.unmount()
  sessionStorage.setItem(key, JSON.stringify({ execution_id: 'e1', revision: 'r1' }))
  getIosShipExecution.mockRejectedValueOnce(new Error('recovery unavailable'))
  hook = mount()
  await flush()
  expect(sessionStorage.getItem(key)).not.toBeNull()
  expect(hook.result.current.error).toBe('recovery unavailable')
})

it('I1 row6 readiness failure keeps a historical receipt', async () => {
  const { result } = mount()
  await flush()
  requestIosShipLaunch.mockResolvedValue({ execution: { ...queued, status: 'succeeded', receipt_id: 'receipt1' } })
  await launch(result)
  await flush()
  expect(result.current.receipt).toEqual(receipt)
  requestIosShipLaunch.mockRejectedValueOnce(new Error('launch unavailable'))
  await launch(result)
  expect(requestIosShipLaunch).toHaveBeenCalledTimes(2)
  expect(result.current.error).toBe('launch unavailable')
  expect(result.current.receipt).toEqual(receipt)
  fetchIosShipReadiness.mockResolvedValue(emptyIosShipReadiness('unreachable'))
  await act(async () => { await result.current.refresh() })
  expect(result.current.readiness.reason).toBe('unreachable')
  expect(result.current.receipt).toEqual(receipt)
  expect(getIosShipReceipt).toHaveBeenCalledTimes(1)
})

it('I1 row7 stops following at thirty minutes and refresh resumes it', async () => {
  const { result } = mount()
  await flush()
  await launch(result)
  await tick(30 * 60 * 1000)
  expect(result.current.error).toBe('Status updates paused. Resume to check the build.')
  const calls = getIosShipExecution.mock.calls.length
  await tick(10000)
  expect(getIosShipExecution).toHaveBeenCalledTimes(calls)
  await act(async () => { await result.current.refresh() })
  await tick()
  expect(getIosShipExecution).toHaveBeenCalledTimes(calls + 1)
})

it('I1 row11 revision ownership clears execution and receipt and ignores old pointers and polls', async () => {
  const { result, rerender } = mount()
  await flush()
  requestIosShipLaunch.mockResolvedValueOnce({ execution: { ...queued, status: 'succeeded', receipt_id: 'receipt1' } })
  await launch(result)
  await flush()
  expect(result.current.receipt).toEqual(receipt)
  fetchIosShipReadiness.mockResolvedValue(approvedReadiness({ revision: 'r2' }))
  rerender({ ...props, revision: 'r2' })
  expect(result.current.execution).toBeNull()
  expect(result.current.receipt).toBeNull()
  await flush()
  fetchIosShipReadiness.mockResolvedValue(approvedReadiness())
  rerender(props)
  await flush()
  await launch(result)
  let resolvePoll
  getIosShipExecution.mockReturnValueOnce(new Promise((resolve) => { resolvePoll = resolve }))
  await tick()
  const pointer = sessionStorage.getItem(key)
  const calls = getIosShipExecution.mock.calls.length
  fetchIosShipReadiness.mockResolvedValue(approvedReadiness({ revision: 'r2' }))
  rerender({ ...props, revision: 'r2' })
  expect(result.current.execution).toBeNull()
  expect(result.current.receipt).toBeNull()
  await flush()
  expect(getIosShipExecution).toHaveBeenCalledTimes(calls)
  expect(sessionStorage.getItem(key)).toBe(pointer)
  await act(async () => { resolvePoll({ execution: { ...queued, status: 'succeeded', receipt_id: 'receipt1' } }) })
  expect(result.current.execution).toBeNull()
  expect(result.current.receipt).toBeNull()
  expect(sessionStorage.getItem(key)).toBe(pointer)
})

it('I1 row12 pending launch locks across disable and reenable until settlement', async () => {
  let resolveLaunch
  requestIosShipLaunch.mockReturnValueOnce(new Promise((resolve) => { resolveLaunch = resolve }))
  const { result, rerender } = mount()
  await flush()
  let first
  act(() => { first = result.current.launch() })
  rerender({ ...props, enabled: false })
  rerender({ ...props, enabled: true })
  await flush()
  expect(result.current.readiness.launchable).toBe(true)
  await act(async () => { expect(await result.current.launch()).toBeNull() })
  expect(requestIosShipLaunch).toHaveBeenCalledTimes(1)
  await act(async () => { resolveLaunch({ execution: queued }); await first })
  expect(result.current.execution).toBeNull()
  await launch(result)
  expect(requestIosShipLaunch).toHaveBeenCalledTimes(2)
  expect(result.current.execution).toEqual(queued)
})

it('I1 row13 refresh during a receipt read does not request it twice or discard its result', async () => {
  let resolveReceipt
  getIosShipReceipt.mockReturnValueOnce(new Promise((resolve) => { resolveReceipt = resolve }))
  const { result, rerender } = mount()
  await flush()
  await launch(result)
  getIosShipExecution.mockResolvedValueOnce({ execution: { ...queued, status: 'succeeded', receipt_id: 'receipt1' } })
  await tick()
  expect(getIosShipReceipt).toHaveBeenCalledTimes(1)
  // Start another settlement while the same receipt read is still pending.
  rerender({ ...props, enabled: false })
  rerender(props)
  await flush()
  await act(async () => { await result.current.refresh() })
  expect(getIosShipReceipt).toHaveBeenCalledTimes(1)
  expect(result.current.receipt).toBeNull()
  await act(async () => { resolveReceipt({ receipt }) })
  expect(result.current.receipt).toEqual(receipt)
  await act(async () => { await result.current.refresh() })
  expect(getIosShipReceipt).toHaveBeenCalledTimes(1)
})

it('I1 row14 busy ends with the launch response while execution is running', async () => {
  let resolveLaunch
  requestIosShipLaunch.mockReturnValueOnce(new Promise((resolve) => { resolveLaunch = resolve }))
  const { result } = mount()
  await flush()
  let pending
  act(() => { pending = result.current.launch() })
  expect(result.current.busy).toBe(true)
  expect(result.current.phase).toBe('launching')
  await act(async () => { resolveLaunch({ execution: queued }); await pending })
  expect(result.current.phase).toBe('running')
  expect(result.current.busy).toBe(false)
})

it('I1 row15 a rejected receipt read is retried on refresh', async () => {
  getIosShipReceipt.mockRejectedValueOnce(new Error('receipt unavailable'))
  const { result } = mount()
  await flush()
  await launch(result)
  getIosShipExecution.mockResolvedValueOnce({ execution: { ...queued, status: 'succeeded', receipt_id: 'receipt1' } })
  await tick()
  expect(result.current.execution.status).toBe('succeeded')
  expect(result.current.error).toBe('receipt unavailable')
  expect(result.current.receipt).toBeNull()
  expect(getIosShipReceipt).toHaveBeenCalledTimes(1)
  await act(async () => { await result.current.refresh() })
  await flush()
  expect(result.current.receipt).toEqual(receipt)
  expect(getIosShipReceipt).toHaveBeenCalledTimes(2)
  expect(getIosShipReceipt.mock.calls.map(([input]) => input.receiptId)).toEqual(['receipt1', 'receipt1'])
})

it('I1 row16 a stale follower rejection cannot restart the current follower or its deadline', async () => {
  const { result, rerender } = mount()
  await flush()
  await launch(result)
  let rejectOldPoll
  getIosShipExecution.mockReturnValueOnce(new Promise((resolve, reject) => { rejectOldPoll = reject }))
  await tick()
  expect(getIosShipExecution).toHaveBeenCalledTimes(1)
  fetchIosShipReadiness.mockResolvedValue(approvedReadiness({ revision: 'r2' }))
  rerender({ ...props, revision: 'r2' })
  await flush()
  const next = { execution_id: 'e2', status: 'running' }
  requestIosShipLaunch.mockResolvedValueOnce({ execution: next })
  getIosShipExecution.mockResolvedValue({ execution: next })
  await launch(result)
  await act(async () => { rejectOldPoll(new Error('old poll failed')) })
  expect(result.current.error).toBeNull()
  await tick()
  expect(getIosShipExecution).toHaveBeenCalledTimes(2)
  expect(getIosShipExecution).toHaveBeenLastCalledWith({ projectId: 'p1', executionId: 'e2' })
  await tick(500)
  await act(async () => { await result.current.refresh() })
  expect(getIosShipExecution).toHaveBeenCalledTimes(2)
  await tick(1499)
  expect(getIosShipExecution).toHaveBeenCalledTimes(2)
  await tick(1)
  expect(getIosShipExecution).toHaveBeenCalledTimes(3)
  await tick(30 * 60 * 1000 - 4000)
  expect(result.current.error).toBe('Status updates paused. Resume to check the build.')
  expect(getIosShipExecution).toHaveBeenCalledTimes(900)
  await tick(4000)
  expect(getIosShipExecution).toHaveBeenCalledTimes(900)
})

it('I1 row17 a rejected relaunch preserves execution receipt and pointer', async () => {
  const previous = { ...queued, status: 'succeeded', receipt_id: 'receipt1' }
  requestIosShipLaunch.mockResolvedValueOnce({ execution: previous })
  const { result } = mount()
  await flush()
  await launch(result)
  await flush()
  expect(result.current.execution).toEqual(previous)
  expect(result.current.receipt).toEqual(receipt)
  const pointer = sessionStorage.getItem(key)
  let rejectLaunch
  requestIosShipLaunch.mockReturnValueOnce(new Promise((resolve, reject) => { rejectLaunch = reject }))
  let pending
  act(() => { pending = result.current.launch() })
  expect(result.current.busy).toBe(true)
  expect(result.current.execution).toEqual(previous)
  expect(result.current.receipt).toEqual(receipt)
  expect(sessionStorage.getItem(key)).toBe(pointer)
  await act(async () => { rejectLaunch(new Error('relaunch unavailable')); await pending })
  expect(result.current.execution).toEqual(previous)
  expect(result.current.receipt).toEqual(receipt)
  expect(sessionStorage.getItem(key)).toBe(pointer)
  expect(result.current.error).toBe('relaunch unavailable')
  expect(result.current.busy).toBe(false)
  expect(requestIosShipLaunch).toHaveBeenCalledTimes(2)
})
