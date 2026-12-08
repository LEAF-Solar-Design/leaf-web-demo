// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { setFlagsFromString } from 'node:v8'
import { runInNewContext } from 'node:vm'
import { createSolarProjectClient } from './solarProjectClient.js'
import { PROJECT_SOLAR_RUN_REASONS } from './solarProjectCompletion.js'
import { createProjectSolarRunController, PROJECT_SOLAR_RUN_POLL_MS, PROJECT_SOLAR_RUN_BUDGET_MS, PROJECT_SOLAR_RUN_FOLLOW_MS } from './createProjectSolarRunController.js'
import workerUnavailable from './__fixtures__/workerUnavailable.json'

const O = '11111111-1111-1111-1111-111111111111'
const P = '22222222-2222-2222-2222-222222222222'
const D = '33333333-3333-3333-3333-333333333333'
const V = '44444444-4444-4444-4444-444444444444'
const J = '55555555-5555-5555-5555-555555555555'
const W = '66666666-6666-6666-6666-666666666666'
const X = '77777777-7777-7777-7777-777777777777'
const T = 'solar-settings'
const B = Object.freeze({ kind: 'project', organization_id: O, project_id: P, drawing_id: D, input_version_id: V })
const authorityKey = 'session-1'
const digest = 'sha256:' + 'a'.repeat(64)
const accepted = { ok: true, status: 202, data: { job_id: J, status: 'submitted' } }
const local = (reason, status = null) => ({ ok: false, status, reason, envelope: null })
const loss = local('SIP_R7_TRANSPORT_FAILED')
const success = { state: 'succeeded', jobId: J, outputVersionId: W, reasonCode: null, message: null }
const interrupted = (state, jobId = J) => ({ state, jobId, outputVersionId: null, reasonCode: null, message: null })
const unknown = (jobId = J) => ({ ...interrupted('outcome_unknown', jobId), message: PROJECT_SOLAR_RUN_REASONS.outcome_unknown })
const unreadable = { ...interrupted('unreadable'), message: PROJECT_SOLAR_RUN_REASONS.unreadable_output }
const job = (changes = {}) => ({ job_id: J, org_id: O, project_id: P, input_version_id: V,
  tool_name: T, execution_context: { schema: 'leaf.solar-project-graph-job.v1', drawing_id: D },
  status: 'complete', output_version_id: W, error: null, result: { output_version_id: W,
    graph_commit: { output_version_id: W } }, ...changes })
const readResponse = (data = job(), status = 200) => ({ ok: true, status, data })
function deferred() {
  let resolve, reject
  const promise = new Promise((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}
async function drain() { for (let i = 0; i < 40; i += 1) await Promise.resolve() }
const cleanups = []
function setup({ isCurrent = () => true, signal, onOutcome = vi.fn(), onProgress = vi.fn(), onPreview } = {}) {
  let snapshot = { binding: B, authorityKey }
  const listeners = new Set()
  const projectClient = {
    submitRun: vi.fn(async () => accepted),
    readJob: vi.fn(async () => readResponse()),
    getSnapshot: vi.fn(() => snapshot),
    subscribe: vi.fn((listener) => { listeners.add(listener); return () => listeners.delete(listener) }),
  }
  const controller = createProjectSolarRunController({ projectClient, onOutcome, onProgress, onPreview })
  cleanups.push(() => controller.dispose())
  const preparedIntent = Object.freeze({ binding: B, authorityKey, tool: T,
    params: Object.freeze({ drawing_id: D, expected_rev: 0 }), catalogDigest: digest, idempotencyKey: 'request-1' })
  const options = { binding: B, authorityKey, signal, isCurrent }
  const change = (binding, key = authorityKey) => {
    snapshot = { binding, authorityKey: key }
    for (const listener of [...listeners]) listener()
  }
  return { controller, projectClient, onOutcome, preparedIntent, options, listeners, change,
    start: () => controller.onProjectSubmit(preparedIntent, options),
    settled: () => controller.whenSettled(B, authorityKey) }
}
function realClient(fetchImpl) {
  const client = createSolarProjectClient({ fetchImpl })
  client.setScope(B, authorityKey)
  cleanups.push(() => client.dispose())
  return client
}
const http = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data })
beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(0) })
afterEach(async () => {
  for (const cleanup of cleanups.splice(0)) cleanup()
  await drain()
  vi.useRealTimers()
})

describe('bounded project Solar run controller', () => {
  it.each(['solar-solve-proposal', 'solar-commit-solve'])('preserves a storage-unavailable 503 for %s as uncertain', async (tool) => {
    for (const recovered of [false, true]) {
      const run = setup()
      const intent = { ...run.preparedIntent, tool, ...(tool === 'solar-solve-proposal'
        ? { solveContext: { frame_ref: 'frame-1', expected_rev: 0 } } : { proposalJobId: J }) }
      if (recovered) run.projectClient.submitRun.mockResolvedValueOnce(loss)
      run.projectClient.submitRun.mockResolvedValueOnce({ ok: false, status: 503,
        reason: 'SIP_R1_STORE_UNAVAILABLE', envelope: { error: {
          reason_code: 'SIP_R1_STORE_UNAVAILABLE', message: 'private-server-prose' } } })
      expect(await run.controller.onProjectSubmit(intent, run.options)).toEqual(local('SIP_R1_STORE_UNAVAILABLE', 503))
      expect(await run.settled()).toEqual({ ...unknown(null), reasonCode: 'SIP_R1_STORE_UNAVAILABLE',
        message: 'Solar storage was briefly unavailable. The server may still finish this step, so check the job before trying again.' })
      expect(run.projectClient.submitRun).toHaveBeenCalledTimes(recovered ? 2 : 1)
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(run.onOutcome).toHaveBeenCalledOnce()
      expect(vi.getTimerCount()).toBe(0)
      run.controller.dispose()
    }
  })
  it.each([null, { error: { reason_code: 'OTHER' } }, { error: {} },
    { error: { reason_code: 503 } }])('keeps other or malformed 503 responses unknown: %j', async (envelope) => {
    const run = setup()
    run.projectClient.submitRun.mockResolvedValueOnce({ ok: false, status: 503,
      reason: 'SIP_R1_STORE_UNAVAILABLE', envelope })
    const intent = { ...run.preparedIntent, tool: 'solar-commit-solve', proposalJobId: J }
    expect(await run.controller.onProjectSubmit(intent, run.options)).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
    expect(await run.settled()).toEqual(unknown(null))
    expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
    expect(run.projectClient.readJob).not.toHaveBeenCalled()
  })
  it('G17 real wire refusal is definite on first submit', async () => {
    for (const [tool, label, suffix] of [
      ['solar-panels-from-drawing', 'Import panels from drawing', ': Refresh preview, then Review & run.'],
      ['solar-settings', 'Solar settings', '.'],
    ]) {
      for (const privateProse of [false, true]) {
        const body = privateProse ? { ...workerUnavailable, error: { ...workerUnavailable.error,
          message: 'private-message-sentinel', next_action: 'private-action-sentinel', actor: 'private-actor-sentinel' } }
          : workerUnavailable
        const fetchImpl = vi.fn(async () => http(body, 503))
        const client = realClient(fetchImpl)
        const readJob = vi.fn(client.readJob)
        const onOutcome = vi.fn()
        const controller = createProjectSolarRunController({ projectClient: { ...client, readJob }, onOutcome })
        cleanups.push(() => controller.dispose())
        const intent = client.prepareRun({ tool, params: { drawing_id: D, expected_rev: 0 },
          catalogDigest: digest, idempotencyKey: 'request-1' })
        expect(await controller.onProjectSubmit(intent, { binding: B, authorityKey, isCurrent: () => true }))
          .toEqual(local('sip_r4_worker_unavailable', 503))
        const result = { state: 'refused', jobId: null, outputVersionId: null,
          reasonCode: 'sip_r4_worker_unavailable', message: `No worker was available to start ${label}. Try again later${suffix}` }
        expect(await controller.whenSettled(B, authorityKey)).toEqual(result)
        expect(onOutcome).toHaveBeenCalledOnce()
        expect(onOutcome.mock.calls[0][0]).toEqual(result)
        expect(JSON.stringify(result)).not.toContain('private-')
        expect(fetchImpl).toHaveBeenCalledOnce()
        expect(fetchImpl.mock.calls[0][0]).toContain('/api/run')
        expect(fetchImpl.mock.calls[0][1].method).toBe('POST')
        expect(readJob).not.toHaveBeenCalled()
        expect(vi.getTimerCount()).toBe(0)
      }
    }
  })
  it('G17 lost submit then worker refusal stays unknown', async () => {
    const fetchImpl = vi.fn().mockRejectedValueOnce(new Error('private lost request'))
      .mockResolvedValueOnce(http(workerUnavailable, 503))
    const client = realClient(fetchImpl)
    const onOutcome = vi.fn()
    const controller = createProjectSolarRunController({ projectClient: client, onOutcome })
    cleanups.push(() => controller.dispose())
    const intent = client.prepareRun({ tool: T, params: {}, catalogDigest: digest, idempotencyKey: 'same-key' })
    expect(await controller.onProjectSubmit(intent, { binding: B, authorityKey, isCurrent: () => true }))
      .toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
    expect(await controller.whenSettled(B, authorityKey)).toEqual(unknown(null))
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expect(fetchImpl.mock.calls[0][1].body).toBe(fetchImpl.mock.calls[1][1].body)
    expect(onOutcome).toHaveBeenCalledOnce()
    expect(onOutcome.mock.calls[0][0].state).toBe('outcome_unknown')
    await vi.advanceTimersByTimeAsync(PROJECT_SOLAR_RUN_BUDGET_MS)
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expect(vi.getTimerCount()).toBe(0)
  })
  it('G17 malformed worker responses and accepted-job read failures stay unknown', async () => {
    let reads = 0
    const refusal = { ok: false, status: 503, reason: 'SIP_R4_WORKER_UNAVAILABLE', envelope: workerUnavailable }
    const invalid = [
      ...[500, 502, '503', undefined].map(status => ({ ...refusal, status })),
      { ...refusal, reason: 'SIP_R1_STORE_UNAVAILABLE' },
      { ...refusal, data: { status: 'submitted', job_id: J } },
      { ...refusal, envelope: { ...workerUnavailable, ok: true } },
      Object.defineProperty({ ...refusal }, 'reason', { get() { reads += 1; return refusal.reason } }),
    ]
    for (const value of invalid) {
      const run = setup()
      run.projectClient.submitRun.mockResolvedValueOnce(value)
      expect(await run.start()).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(await run.settled()).toEqual(unknown(null))
      expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(vi.getTimerCount()).toBe(0)
    }
    expect(reads).toBe(0)
    const acceptedRun = setup()
    acceptedRun.projectClient.readJob.mockResolvedValueOnce(refusal)
    expect(await acceptedRun.start()).toEqual(accepted)
    expect(await acceptedRun.settled()).toEqual(unknown(J))
    expect(acceptedRun.onOutcome.mock.calls[0][0].state).toBe('outcome_unknown')
  })
  it('W1C5 follows proposal success and permits the next commit through the same controller', async () => {
    const run = setup()
    const solve = { ...run.preparedIntent, tool: 'solar-solve-proposal',
      solveContext: { frame_ref: 'frame-1', expected_rev: 0, phase: 'initial' } }
    run.projectClient.readJob.mockResolvedValueOnce(readResponse(job({ tool_name: solve.tool, output_version_id: null,
      result: { schema: 'leaf.solar-solve-proposal.v1', candidate_sha256: 'a'.repeat(64), frame_id: 'frame-1',
        phase: 'initial', candidate_summary: [], request_sha256: 'b'.repeat(64), response_sha256: 'c'.repeat(64),
        execution_provenance: { schema: 'leaf.solar-solve-proposal.v1' } } })))
    expect(await run.controller.onProjectSubmit(solve, run.options)).toEqual(accepted)
    await drain()
    expect(await run.settled()).toMatchObject({ state: 'proposal', jobId: J, outputVersionId: null })
    const commit = { ...run.preparedIntent, tool: 'solar-commit-solve', proposalJobId: J }
    run.projectClient.readJob.mockResolvedValueOnce(readResponse(job({ tool_name: commit.tool })))
    expect(await run.controller.onProjectSubmit(commit, run.options)).toEqual(accepted)
    await drain()
    expect(await run.settled()).toEqual(success)
    expect(run.projectClient.submitRun.mock.calls.map(([intent]) => intent)).toEqual([solve, commit])
  })
  it('opts only proposal job reads into split progress', async () => {
    const fetchImpl = vi.fn(async (url) => http(job({
      tool_name: String(url).includes('?') ? 'solar-solve-proposal' : T, status: 'running',
    })))
    const client = realClient(fetchImpl)
    expect((await client.readJob(J, { tool: T })).ok).toBe(true)
    expect((await client.readJob(J, { tool: 'solar-solve-proposal' })).ok).toBe(true)
    expect(String(fetchImpl.mock.calls[0][0])).toMatch(new RegExp(`/api/jobs/${J}$`))
    expect(String(fetchImpl.mock.calls[1][0])).toContain('?include_solve_progress=true')
  })
  it('reports only increasing valid progress for the bound running solve', async () => {
    const onProgress = vi.fn()
    const run = setup({ onProgress })
    const solve = { ...run.preparedIntent, tool: 'solar-solve-proposal',
      solveContext: { frame_ref: 'frame-1', expected_rev: 0, phase: 'initial' } }
    for (const [completed, total] of [[0, 3], [1, 3], [1, 3], [2, 4], [2, 3], [1, 3], [3, 3]]) {
      run.projectClient.readJob.mockResolvedValueOnce(readResponse(job({ tool_name: solve.tool,
        status: 'running', solve_progress: { completed_pieces: completed, total_pieces: total } })))
    }
    expect(await run.controller.onProjectSubmit(solve, run.options)).toEqual(accepted)
    await drain()
    await vi.advanceTimersByTimeAsync(6 * PROJECT_SOLAR_RUN_POLL_MS)
    expect(onProgress.mock.calls.map(([result]) => result.message)).toEqual([
      'Solved 1 of 3 pieces.', 'Solved 2 of 3 pieces.', 'Solved 3 of 3 pieces.',
    ])
    expect(onProgress.mock.calls.every(([result, meta]) =>
      result.jobId === J && result.state === 'pending' && meta.binding.input_version_id === V &&
      meta.authorityKey === authorityKey)).toBe(true)
    expect(run.onOutcome).not.toHaveBeenCalled()
    run.change({ ...B, input_version_id: X })
    await drain()
    expect(onProgress.mock.calls.at(-1)[1].isCurrent()).toBe(false)
    expect(run.onOutcome).not.toHaveBeenCalled()
  })
  it('accepts completed groups after count progress and clears them on attempt or binding changes', async () => {
    const onPreview = vi.fn()
    const run = setup({ onPreview })
    const solve = { ...run.preparedIntent, tool: 'solar-solve-proposal',
      solveContext: { frame_ref: 'roof', expected_rev: 3 } }
    const snapshot = {
      schema: 'leaf.solar-completed-group-preview.v1', source_sha: 'b'.repeat(40),
      job_id: J, input_version_id: V, graph_sha256: 'a'.repeat(64),
      graph_revision: 3, frame_id: 'roof', attempt: 1, completed_pieces: 2,
      groups: [['a', 'b']],
    }
    const poll = (completed, preview, attempt = 1) => readResponse(job({
      tool_name: solve.tool, status: 'running', attempt,
      solve_progress: { completed_pieces: completed, total_pieces: 4, completed_group_preview: preview },
    }))
    const grown = { ...snapshot, completed_pieces: 3, groups: [...snapshot.groups, ['c']] }
    run.projectClient.readJob.mockResolvedValueOnce(poll(2))
      .mockResolvedValueOnce(poll(2, snapshot))
      .mockResolvedValueOnce(poll(3, { ...grown, groups: [['c'], ['a', 'b']] }))
      .mockResolvedValueOnce(poll(3, grown))
      .mockResolvedValueOnce(poll(3, grown, 2))
      .mockResolvedValueOnce(poll(2, { ...snapshot, attempt: 2 }, 2))
    expect(await run.controller.onProjectSubmit(solve, run.options)).toEqual(accepted)
    await drain()
    expect(onPreview).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(5 * PROJECT_SOLAR_RUN_POLL_MS)
    expect(onPreview.mock.calls.map(([value]) => value?.groups ?? null)).toEqual([
      [['a', 'b']], [['a', 'b'], ['c']], null, [['a', 'b']],
    ])
    const [visible, meta] = onPreview.mock.calls.at(-1)
    expect(visible.attempt).toBe(2)
    expect(meta.isCurrent()).toBe(true)
    run.change({ ...B, input_version_id: X })
    await drain()
    expect(onPreview.mock.calls.at(-1)[0]).toBeNull()
    expect(meta.isCurrent()).toBe(false)
  })

  it('W1C5 enforces the closed tool-matched extra-field rules before dispatch', async () => {
    const run = setup()
    for (const extra of [{ solveContext: { frame_ref: 'f', expected_rev: 0 } }, { proposalJobId: J },
      { tool: 'solar-commit-solve', proposalJobId: 'bad' },
      { tool: 'solar-solve-proposal', solveContext: { frame_ref: 'f', expected_rev: true } },
      { tool: 'solar-commit-solve', proposalJobId: J, extra: 1 }]) {
      expect(await run.controller.onProjectSubmit({ ...run.preparedIntent, ...extra }, run.options))
        .toEqual(local('SIP_R7_REQUEST_INVALID'))
    }
    expect(run.projectClient.submitRun).not.toHaveBeenCalled()
  })
  it('R13B-17 forwards the identical prepared intent', async () => {
    const run = setup()
    run.projectClient.submitRun.mockResolvedValueOnce({ ...accepted,
      data: { ...accepted.data, extra: 'private-submit-sentinel' }, envelope: { extra: 'private-submit-sentinel' } })
    expect(await run.start()).toEqual(accepted)
    expect(run.projectClient.submitRun.mock.calls[0][0]).toBe(run.preparedIntent)
    expect(Object.keys(await run.start()).sort()).toEqual(['envelope', 'ok', 'reason', 'status'])
    await drain()
    expect(await run.settled()).toEqual(success)
    const invalid = setup()
    expect(await invalid.controller.onProjectSubmit({ ...invalid.preparedIntent, authorityKey: 'foreign' }, invalid.options))
      .toEqual(local('SIP_R7_REQUEST_INVALID'))
    expect(invalid.projectClient.submitRun).not.toHaveBeenCalled()
    expect(await invalid.settled()).toBeNull()
    expect(() => createProjectSolarRunController({ projectClient: {} })).toThrow(TypeError)
  })
  it('R13B-18 follows acceptance to one completion', async () => {
    const run = setup()
    run.projectClient.readJob.mockResolvedValueOnce(readResponse(job({ status: 'submitted' })))
      .mockResolvedValueOnce(readResponse(job({ status: 'running' }))).mockResolvedValueOnce(readResponse())
    const submitted = run.start()
    const settled = run.settled()
    expect(await submitted).toEqual(accepted)
    await drain()
    expect(run.onOutcome).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1000)
    await vi.advanceTimersByTimeAsync(1000)
    expect(await settled).toEqual(success)
    expect(run.onOutcome).toHaveBeenCalledOnce()
    expect(run.onOutcome.mock.calls[0][0]).toEqual(success)
    const scope = run.onOutcome.mock.calls[0][1]
    expect(scope.binding).toEqual(B)
    expect(scope.authorityKey).toBe(authorityKey)
    expect(scope.tool).toBe(T)
    expect(scope.isCurrent()).toBe(true)
    for (const [id, options] of run.projectClient.readJob.mock.calls) {
      expect(id).toBe(J)
      expect(options.tool).toBe(T)
      expect(options.signal).toBe(scope.signal)
    }
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(3)
  })
  it('R13B-19 treats acceptance as pending', async () => {
    const run = setup()
    const read = deferred()
    run.projectClient.readJob.mockReturnValueOnce(read.promise)
    expect(await run.start()).toEqual(accepted)
    await drain()
    expect(run.onOutcome).not.toHaveBeenCalled()
    expect(await run.start()).toEqual(local('SIP_R13B_RUN_IN_PROGRESS'))
    read.resolve(readResponse())
    expect(await run.settled()).toEqual(success)
  })
  it('R13B-20 suppresses a second in-flight submit', async () => {
    const run = setup()
    const submit = deferred()
    run.projectClient.submitRun.mockReturnValueOnce(submit.promise)
    const first = run.start()
    const settled = run.settled()
    const second = run.start()
    expect(run.settled()).toBe(settled)
    expect(await second).toEqual(local('SIP_R13B_RUN_IN_PROGRESS'))
    expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
    expect(await run.controller.whenSettled(B, 'foreign')).toBeNull()
    expect(await run.controller.onProjectSubmit(null, run.options)).toEqual(local('SIP_R7_REQUEST_INVALID'))
    expect(run.settled()).toBe(settled)
    submit.resolve(accepted)
    expect(await first).toEqual(accepted)
    expect(await settled).toEqual(success)
  })
  it('R13B-21 aborts before dispatch', async () => {
    const abort = new AbortController()
    abort.abort()
    const run = setup({ signal: abort.signal })
    expect(await run.start()).toEqual(local('SIP_R7_ABORTED'))
    expect(run.projectClient.submitRun).not.toHaveBeenCalled()
    expect(run.projectClient.readJob).not.toHaveBeenCalled()
    expect(run.onOutcome).not.toHaveBeenCalled()
    expect(await run.settled()).toBeNull()
  })
  it('R13B-22 aborts mid-follow', async () => {
    const abort = new AbortController()
    const run = setup({ signal: abort.signal })
    const read = deferred()
    run.projectClient.readJob.mockReturnValueOnce(read.promise)
    await run.start()
    const settled = run.settled()
    await drain()
    abort.abort()
    expect(await settled).toEqual(interrupted('aborted'))
    read.resolve(readResponse())
    await drain()
    expect(run.onOutcome).not.toHaveBeenCalled()
    expect(run.projectClient.readJob).toHaveBeenCalledOnce()
    expect(vi.getTimerCount()).toBe(0)
  })
  it('R13B-23 rejects a binding change mid-follow', async () => {
    const run = setup()
    const read = deferred()
    run.projectClient.readJob.mockReturnValueOnce(read.promise)
    await run.start()
    const settled = run.settled()
    await drain()
    run.change({ ...B, input_version_id: X })
    expect(await settled).toEqual(interrupted('stale'))
    read.resolve(readResponse())
    await drain()
    expect(run.onOutcome).not.toHaveBeenCalled()
    expect(await run.settled()).toBeNull()
  })
  it('R13B-24 rejects authority change and ABA', async () => {
    for (const mode of ['authority', 'binding']) {
      const run = setup()
      const read = deferred()
      run.projectClient.readJob.mockReturnValueOnce(read.promise)
      await run.start()
      const settled = run.settled()
      await drain()
      if (mode === 'authority') run.change(B, 'session-2')
      else run.change({ ...B, input_version_id: X })
      run.change(B)
      expect(await settled).toEqual(interrupted('stale'))
      expect(await run.settled()).toBeNull()
      read.resolve(readResponse())
      await drain()
      expect(run.onOutcome).not.toHaveBeenCalled()
      expect(await run.start()).toEqual(accepted)
      expect(await run.settled()).toEqual(success)
      expect(run.onOutcome).toHaveBeenCalledOnce()
      run.controller.dispose()
    }
  })
  it('R13B-25 checks currentness around each await', async () => {
    for (const stage of ['submit', 'read', 'recovery', 'delay']) {
      let current = true
      const run = setup({ isCurrent: () => current })
      const waiting = deferred()
      if (stage === 'submit') run.projectClient.submitRun.mockReturnValueOnce(waiting.promise)
      if (stage === 'read') run.projectClient.readJob.mockReturnValueOnce(waiting.promise)
      if (stage === 'recovery') run.projectClient.submitRun.mockResolvedValueOnce(loss).mockReturnValueOnce(waiting.promise)
      if (stage === 'delay') run.projectClient.readJob.mockResolvedValueOnce(readResponse(job({ status: 'running' })))
      const submitted = run.start()
      const settled = run.settled()
      await drain()
      const calls = run.projectClient.submitRun.mock.calls.length + run.projectClient.readJob.mock.calls.length
      current = false
      if (stage !== 'delay') waiting.resolve(stage === 'read' ? readResponse() : accepted)
      await vi.advanceTimersByTimeAsync(1000)
      expect(await settled).toEqual(interrupted('stale', stage === 'submit' || stage === 'recovery' ? null : J))
      waiting.resolve(stage === 'read' ? readResponse() : accepted)
      await submitted
      await drain()
      expect(run.projectClient.submitRun.mock.calls.length + run.projectClient.readJob.mock.calls.length).toBe(calls)
      expect(run.onOutcome).not.toHaveBeenCalled()
      run.controller.dispose()
    }
    const throwing = setup({ isCurrent: () => { throw new Error('private callback exception') } })
    expect(await throwing.start()).toEqual(local('SIP_R7_SCOPE_STALE'))
    expect(throwing.projectClient.submitRun).not.toHaveBeenCalled()
  })
  it('R13B-26 recovers a lost submit response once', async () => {
    for (const kind of ['lost', 'rejected']) {
      const run = setup()
      if (kind === 'lost') run.projectClient.submitRun.mockResolvedValueOnce(loss)
      else run.projectClient.submitRun.mockRejectedValueOnce(new Error('private transport exception'))
      expect(await run.start()).toEqual(accepted)
      expect(await run.settled()).toEqual(success)
      expect(run.projectClient.submitRun).toHaveBeenCalledTimes(2)
      for (const [intent] of run.projectClient.submitRun.mock.calls) {
        expect(intent).toBe(run.preparedIntent)
        expect(intent.idempotencyKey).toBe('request-1')
      }
      expect(run.projectClient.readJob).toHaveBeenCalledOnce()
      expect(run.onOutcome).toHaveBeenCalledOnce()
      run.controller.dispose()
    }
  })
  it('R13B-27 reports unknown when submit recovery cannot identify a job', async () => {
    for (const recovery of [loss, local('EQUIPMENT_ASSIGNMENT_REQUIRED', 409)]) {
      const run = setup()
      run.projectClient.submitRun.mockResolvedValueOnce(loss).mockResolvedValueOnce(recovery)
      expect(await run.start()).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(await run.settled()).toEqual(unknown(null))
      expect(run.projectClient.submitRun).toHaveBeenCalledTimes(2)
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(run.onOutcome.mock.calls[0][0]).toEqual(unknown(null))
      run.controller.dispose()
    }
  })
  it('R13B-28 reattaches once using the known job ID', async () => {
    const run = setup()
    run.projectClient.readJob.mockResolvedValueOnce(loss).mockResolvedValueOnce(readResponse())
    expect(await run.start()).toEqual(accepted)
    expect(await run.settled()).toEqual(success)
    expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(2)
    expect(run.projectClient.readJob.mock.calls.map(([id]) => id)).toEqual([J, J])
    expect(run.onOutcome).toHaveBeenCalledOnce()
  })
  it('R13B-29 retains the ID when reattachment fails', async () => {
    const run = setup()
    run.projectClient.readJob.mockResolvedValueOnce(loss).mockResolvedValueOnce(local('HTTP_ERROR', 404))
    await run.start()
    expect(await run.settled()).toEqual(unknown())
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(2)
    expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
    expect(run.onOutcome.mock.calls[0][0]).toEqual(unknown())
  })
  it('R13B-30 shares one recovery allowance across the run', async () => {
    const run = setup()
    run.projectClient.submitRun.mockResolvedValueOnce(loss).mockResolvedValueOnce(accepted)
    run.projectClient.readJob.mockResolvedValueOnce(loss)
    await run.start()
    expect(await run.settled()).toEqual(unknown())
    expect(run.projectClient.submitRun).toHaveBeenCalledTimes(2)
    expect(run.projectClient.readJob).toHaveBeenCalledOnce()
  })
  it('R13B-31 uses the exact poll interval without overlap', async () => {
    expect(PROJECT_SOLAR_RUN_POLL_MS).toBe(1000)
    const run = setup()
    const second = deferred()
    run.projectClient.readJob.mockResolvedValueOnce(readResponse(job({ status: 'submitted' })))
      .mockReturnValueOnce(second.promise)
    await run.start()
    await drain()
    expect(run.projectClient.readJob).toHaveBeenCalledOnce()
    await vi.advanceTimersByTimeAsync(999)
    expect(run.projectClient.readJob).toHaveBeenCalledOnce()
    await vi.advanceTimersByTimeAsync(1)
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(3000)
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(2)
    second.resolve(readResponse())
    expect(await run.settled()).toEqual(success)
  })
  it('R13B-32 keeps the 120 s submit budget and gives accepted jobs a separate 30 min follow budget', async () => {
    expect(PROJECT_SOLAR_RUN_BUDGET_MS).toBe(120000)
    expect(PROJECT_SOLAR_RUN_FOLLOW_MS).toBe(1800000)
    for (const stage of ['follow', 'submit', 'submit-recovery']) {
      const run = setup()
      const waiting = deferred()
      if (stage === 'follow') run.projectClient.readJob.mockReturnValueOnce(waiting.promise)
      else if (stage === 'submit') run.projectClient.submitRun.mockReturnValueOnce(waiting.promise)
      else run.projectClient.submitRun.mockResolvedValueOnce(loss).mockReturnValueOnce(waiting.promise)
      const submitted = run.start()
      const settled = run.settled()
      const observed = vi.fn()
      settled.then(observed)
      await drain()
      const budget = stage === 'follow' ? PROJECT_SOLAR_RUN_FOLLOW_MS : PROJECT_SOLAR_RUN_BUDGET_MS
      await vi.advanceTimersByTimeAsync(budget - 1)
      expect(observed).not.toHaveBeenCalled()
      expect(run.onOutcome).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1)
      expect(await settled).toEqual(unknown(stage === 'follow' ? J : null))
      expect(await submitted).toEqual(stage === 'follow' ? accepted : local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(run.onOutcome).toHaveBeenCalledOnce()
      waiting.resolve(stage === 'follow' ? readResponse() : accepted)
      await drain()
      expect(run.onOutcome).toHaveBeenCalledOnce()
      expect(vi.getTimerCount()).toBe(0)
      run.controller.dispose()
    }
    const boundary = setup()
    boundary.projectClient.readJob.mockImplementationOnce(() => new Promise((done) => setTimeout(() => done(readResponse()), PROJECT_SOLAR_RUN_FOLLOW_MS)))
    await boundary.start()
    const settled = boundary.settled()
    await drain()
    await vi.advanceTimersByTimeAsync(PROJECT_SOLAR_RUN_FOLLOW_MS)
    expect(await settled).toEqual(unknown())
  })
  it('follows an accepted job pending for 300 s through completion and clears all timers', async () => {
    const run = setup()
    run.projectClient.readJob.mockImplementation(async () => readResponse(
      job(Date.now() < 300000 ? { status: 'running' } : {})))
    expect(await run.start()).toEqual(accepted)
    const settled = run.settled()
    await drain()
    await vi.advanceTimersByTimeAsync(299999)
    expect(run.onOutcome).not.toHaveBeenCalled()
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(300)
    await vi.advanceTimersByTimeAsync(1)
    expect(await settled).toEqual(success)
    expect(run.onOutcome).toHaveBeenCalledOnce()
    expect(run.onOutcome.mock.calls[0][0]).toEqual(success)
    expect(vi.getTimerCount()).toBe(0)
  })
  it('times out a polling job 30 min after acceptance even when submission takes 60 s', async () => {
    const run = setup()
    const submit = deferred()
    run.projectClient.submitRun.mockReturnValueOnce(submit.promise)
    run.projectClient.readJob.mockResolvedValue(readResponse(job({ status: 'running' })))
    const submitted = run.start()
    const settled = run.settled()
    await drain()
    await vi.advanceTimersByTimeAsync(60000)
    submit.resolve(accepted)
    expect(await submitted).toEqual(accepted)
    await drain()
    await vi.advanceTimersByTimeAsync(PROJECT_SOLAR_RUN_FOLLOW_MS - 1)
    expect(run.onOutcome).not.toHaveBeenCalled()
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(1800)
    await vi.advanceTimersByTimeAsync(2)
    expect(await settled).toEqual(unknown())
    expect(run.onOutcome).toHaveBeenCalledOnce()
    expect(vi.getTimerCount()).toBe(0)
  })
  it('R13B-33 distinguishes rejection from uncertainty', async () => {
    const refusal = setup()
    refusal.projectClient.submitRun.mockResolvedValueOnce(local('EQUIPMENT_ASSIGNMENT_REQUIRED', 409))
    expect(await refusal.start()).toEqual(local('equipment_assignment_required', 409))
    expect(await refusal.settled()).toEqual({ ...interrupted('refused', null),
      reasonCode: 'equipment_assignment_required', message: 'Assign inverter equipment first' })
    expect(refusal.projectClient.readJob).not.toHaveBeenCalled()
    for (const response of [{ ...accepted, status: 200 }, { ...accepted, data: { job_id: J } },
      local('HTTP_ERROR', 500), { ...accepted, ok: 'true' }, { ...accepted, data: { job_id: J.toUpperCase() + 'A', status: 'submitted' } }]) {
      const run = setup()
      run.projectClient.submitRun.mockResolvedValueOnce(response)
      expect(await run.start()).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(await run.settled()).toEqual(unknown(null))
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      run.controller.dispose()
    }
    const invalid = setup()
    invalid.projectClient.submitRun.mockResolvedValueOnce(local('SIP_R7_REQUEST_INVALID'))
    expect(await invalid.start()).toEqual(local('SIP_R7_REQUEST_INVALID'))
    expect((await invalid.settled()).state).toBe('refused')
  })
  it('R13B-34 handles malformed job reads safely', async () => {
    let getterCalls = 0
    const accessor = { status: 200, data: job() }
    Object.defineProperty(accessor, 'ok', { get() { getterCalls += 1; return true } })
    const proxy = new Proxy({}, { getPrototypeOf() { throw new Error('private proxy exception') } })
    for (const response of [readResponse(null), readResponse(job({ result: {} })),
      local('SIP_R7_RESPONSE_INVALID'), accessor, proxy, readResponse(job(), 201)]) {
      const run = setup()
      run.projectClient.readJob.mockResolvedValueOnce(response)
      await run.start()
      expect(await run.settled()).toEqual(unreadable)
      expect(run.projectClient.readJob).toHaveBeenCalledOnce()
      expect(run.onOutcome.mock.calls[0][0]).toEqual(unreadable)
      run.controller.dispose()
    }
    expect(getterCalls).toBe(0)
  })
  it('R13B-35 handles flat and wrapped records without ambiguity', async () => {
    for (const data of [job(), { job: job() }, { job: job(), job_id: J }, { job: null },
      { job: [] }, { job: job(), job_id: X }, { job: job(), input_version_id: X }]) {
      const run = setup()
      run.projectClient.readJob.mockResolvedValueOnce(readResponse(data))
      await run.start()
      expect(await run.settled()).toEqual(data.job === null || Array.isArray(data.job) ||
        data.job_id === X || data.input_version_id === X ? unreadable : success)
      run.controller.dispose()
    }
    let calls = 0
    const data = {}
    Object.defineProperty(data, 'job', { get() { calls += 1; return job() } })
    const run = setup()
    run.projectClient.readJob.mockResolvedValueOnce(readResponse(data))
    await run.start()
    expect(await run.settled()).toEqual(unreadable)
    expect(calls).toBe(0)
  })
  it('R13B-36 preserves the terminal failure sentence', async () => {
    const run = setup()
    const sentinel = 'private-server-sentinel'
    run.projectClient.readJob.mockResolvedValueOnce(readResponse(job({ status: 'failed', result: null,
      output_version_id: null, progress: sentinel, error: { error_code: 'GRAPH_JOB_FAILED',
        reason_code: 'EQUIPMENT_ASSIGNMENT_REQUIRED', retryable: true, message: sentinel } })))
    await run.start()
    const result = await run.settled()
    expect(result).toEqual({ ...interrupted('failed'), reasonCode: 'equipment_assignment_required',
      message: 'Assign inverter equipment first' })
    expect(run.onOutcome).toHaveBeenCalledOnce()
    expect(run.onOutcome.mock.calls[0][0]).toEqual(result)
    expect(JSON.stringify(result)).not.toContain(sentinel)
    expect(Object.keys(result).sort()).toEqual(['jobId', 'message', 'outputVersionId', 'reasonCode', 'state'])
    expect(run.projectClient.readJob).toHaveBeenCalledOnce()
  })
  it('R13B-37 cleans up and isolates observer failure', async () => {
    const abort = new AbortController()
    const add = vi.spyOn(abort.signal, 'addEventListener')
    const remove = vi.spyOn(abort.signal, 'removeEventListener')
    const onOutcome = vi.fn(() => { throw new Error('private observer exception') })
    const run = setup({ onOutcome, signal: abort.signal })
    await run.start()
    expect(await run.settled()).toEqual(success)
    expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
    expect(run.projectClient.readJob).toHaveBeenCalledOnce()
    expect(onOutcome).toHaveBeenCalledOnce()
    expect(run.listeners.size).toBe(1)
    expect(vi.getTimerCount()).toBe(0)
    expect(remove.mock.calls[0][1]).toBe(add.mock.calls[0][1])
    expect(await run.start()).toEqual(accepted)
    expect(await run.settled()).toEqual(success)
    expect(onOutcome).toHaveBeenCalledTimes(2)
    expect(run.listeners.size).toBe(1)
    run.controller.dispose()
    expect(run.listeners.size).toBe(0)
  })
  it('R13B-38 disposes without late publication', async () => {
    for (const lateKind of ['resolve', 'reject']) {
      const run = setup()
      const read = deferred()
      run.projectClient.readJob.mockReturnValueOnce(read.promise)
      await run.start()
      const settled = run.settled()
      await drain()
      run.controller.dispose()
      run.controller.dispose()
      expect(await settled).toEqual(interrupted('aborted'))
      if (lateKind === 'resolve') read.resolve(readResponse())
      else read.reject(new Error('private late exception'))
      await drain()
      expect(run.onOutcome).not.toHaveBeenCalled()
      expect(await run.start()).toEqual(local('SIP_R7_ABORTED'))
      expect(await run.settled()).toBeNull()
      expect(run.listeners.size).toBe(0)
      expect(vi.getTimerCount()).toBe(0)
    }
  })
  it('R13B-39 keeps the modules unmounted and independent', async () => {
    for (const name of ['solarProjectCompletion.js', 'createProjectSolarRunController.js']) {
      const source = readFileSync(resolve(process.cwd(), 'src/solar', name), 'utf8')
      for (const forbidden of ['solarProjectAppModel', 'useProjectSolarScope', 'createProjectSolarCatalogController',
        'App.jsx', 'fetch(', 'readSolar(', 'downloadArtifact(', 'localStorage', 'sessionStorage',
        'error.message', 'readContext(', 'headVersion', 'selectVersion(', 'rehydrate']) {
        expect(source).not.toContain(forbidden)
      }
    }
    const run = setup()
    await run.start()
    expect(await run.settled()).toEqual(success)
    expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
    expect(run.projectClient.readJob).toHaveBeenCalledOnce()
  })
  it('R13B-46 keeps the original deadline through submit recovery', async () => {
    const run = setup()
    const recovery = deferred()
    run.projectClient.submitRun
      .mockImplementationOnce(() => new Promise((done) => setTimeout(() => done(loss), 60000)))
      .mockReturnValueOnce(recovery.promise)
    const submitted = run.start()
    const observed = vi.fn()
    run.settled().then(observed)
    await drain()
    await vi.advanceTimersByTimeAsync(60000)
    expect(run.projectClient.submitRun).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(59999)
    expect(observed).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(observed).toHaveBeenCalledOnce()
    expect(observed.mock.calls[0][0]).toEqual(unknown(null))
    expect(await submitted).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
    recovery.resolve(accepted)
    await drain()
    expect(run.projectClient.readJob).not.toHaveBeenCalled()
    expect(run.onOutcome).toHaveBeenCalledOnce()
    expect(run.onOutcome.mock.calls[0][0]).toEqual(unknown(null))
    expect(vi.getTimerCount()).toBe(0)
  })
  it('R13B-47 removes only the settled run from the active set', async () => {
    const run = setup()
    const oldRead = deferred()
    const newRead = deferred()
    run.projectClient.readJob.mockReturnValueOnce(oldRead.promise).mockReturnValueOnce(newRead.promise)
    await run.start()
    const oldSettled = run.settled()
    await drain()
    run.change({ ...B, input_version_id: X })
    run.change(B)
    const replacement = run.start()
    await drain()
    expect(await oldSettled).toEqual(interrupted('stale'))
    expect(await replacement).toEqual(accepted)
    expect(run.projectClient.readJob).toHaveBeenCalledTimes(2)
    expect(await run.start()).toEqual(local('SIP_R13B_RUN_IN_PROGRESS'))
    expect(run.projectClient.submitRun).toHaveBeenCalledTimes(2)
    const replacementSettled = run.settled()
    newRead.resolve(readResponse())
    expect(await replacementSettled).toEqual(success)
    oldRead.resolve(readResponse())
    await drain()
    expect(run.onOutcome).toHaveBeenCalledOnce()
  })
  it('R13B-48 keeps a published guard false once its scope changed', async () => {
    for (const mode of ['binding', 'authority']) {
      const run = setup()
      await run.start()
      expect(await run.settled()).toEqual(success)
      const scope = run.onOutcome.mock.calls[0][1]
      run.change(B)
      expect(scope.isCurrent()).toBe(true)
      if (mode === 'authority') run.change(B, 'session-2')
      else run.change({ ...B, input_version_id: X })
      expect(scope.isCurrent()).toBe(false)
      run.change(B)
      expect(scope.isCurrent()).toBe(false)
      expect(await run.start()).toEqual(accepted)
      expect(await run.settled()).toEqual(success)
      expect(run.onOutcome.mock.calls[1][1].isCurrent()).toBe(true)
      expect(scope.isCurrent()).toBe(false)
      run.controller.dispose()
      expect(run.onOutcome.mock.calls[1][1].isCurrent()).toBe(false)
    }
  })
  it('R13B-51 keeps a published guard false after a binding changed in place', async () => {
    const run = setup()
    const mutable = { ...B }
    run.change(mutable)
    await run.start()
    expect(await run.settled()).toEqual(success)
    const scope = run.onOutcome.mock.calls[0][1]
    expect(scope.isCurrent()).toBe(true)
    mutable.input_version_id = X
    run.change(mutable)
    expect(scope.isCurrent()).toBe(false)
    mutable.input_version_id = V
    run.change(mutable)
    expect(scope.isCurrent()).toBe(false)
  })
  it('R13B-49 holds one scope subscription for the controller life', async () => {
    const run = setup()
    expect(run.projectClient.subscribe).not.toHaveBeenCalled()
    for (let index = 0; index < 3; index += 1) {
      await run.start()
      expect(await run.settled()).toEqual(success)
    }
    expect(run.projectClient.subscribe).toHaveBeenCalledOnce()
    expect(run.listeners.size).toBe(1)
    run.controller.dispose()
    run.controller.dispose()
    expect(run.listeners.size).toBe(0)
    const broken = setup()
    broken.projectClient.subscribe.mockReturnValueOnce(undefined)
    expect(() => broken.start()).toThrow(TypeError)
    expect(broken.projectClient.submitRun).not.toHaveBeenCalled()
    expect(await broken.settled()).toBeNull()
    expect(await broken.start()).toEqual(accepted)
    expect(await broken.settled()).toEqual(success)
  })
  it('R13B-50 keeps no raw envelope after settlement', async () => {
    vi.useRealTimers()
    setFlagsFromString('--expose-gc')
    const collect = runInNewContext('gc')
    expect(typeof collect).toBe('function')
    const refs = []
    const projectClient = {
      submitRun: async () => {
        const envelope = { ok: true, status: 202, data: { job_id: J, status: 'submitted' }, sentinel: { bytes: 'x'.repeat(4096) } }
        refs.push(new WeakRef(envelope))
        return envelope
      },
      readJob: async () => {
        const envelope = { ok: true, status: 200, data: job(), sentinel: { bytes: 'y'.repeat(4096) } }
        refs.push(new WeakRef(envelope))
        return envelope
      },
      getSnapshot: () => ({ binding: B, authorityKey }),
      subscribe: () => () => {},
    }
    const controller = createProjectSolarRunController({ projectClient })
    cleanups.push(() => controller.dispose())
    const intent = Object.freeze({ binding: B, authorityKey, tool: T,
      params: Object.freeze({ drawing_id: D, expected_rev: 0 }), catalogDigest: digest, idempotencyKey: 'request-1' })
    expect(await controller.onProjectSubmit(intent, { binding: B, authorityKey, isCurrent: () => true })).toEqual(accepted)
    expect(await controller.whenSettled(B, authorityKey)).toEqual(success)
    expect(refs).toHaveLength(2)
    for (let cycle = 0; cycle < 20 && refs.some((ref) => ref.deref() !== undefined); cycle += 1) {
      await new Promise((done) => setTimeout(done, 0))
      collect()
    }
    expect(refs.map((ref) => ref.deref() === undefined)).toEqual([true, true])
  })
  it('R13B-41 proves R7 needs the explicit 202 guard', async () => {
    const body = { job_id: J, status: 'submitted' }
    const client = realClient(vi.fn(async () => http(body, 200)))
    const intent = client.prepareRun({ tool: T, params: {}, catalogDigest: digest, idempotencyKey: 'request-1' })
    expect(await client.submitRun(intent)).toEqual({ ok: true, status: 200, data: body })
  })
  it('R13B-42 proves R7 leaves output validation to B', async () => {
    const fetchImpl = vi.fn()
    const client = realClient(fetchImpl)
    const missing = job(); delete missing.output_version_id; delete missing.result
    for (const data of [job(), missing, job({ output_version_id: 'head', result: { output_version_id: 'head' } })]) {
      fetchImpl.mockResolvedValueOnce(http(data))
      expect(await client.readJob(J, { tool: T })).toEqual({ ok: true, status: 200, data })
    }
  })
  it('R13B-43 proves a lost submit has no job ID', async () => {
    const client = realClient(vi.fn(async () => { throw new Error('private transport exception') }))
    const intent = client.prepareRun({ tool: T, params: {}, catalogDigest: digest, idempotencyKey: 'request-1' })
    expect(await client.submitRun(intent)).toEqual(loss)
  })
  it('R13B-44 proves R7 rejects a foreign input version', async () => {
    const client = realClient(vi.fn(async () => http(job({ input_version_id: X }))))
    expect(await client.readJob(J, { tool: T })).toEqual(local('SIP_R7_RESPONSE_INVALID'))
  })
  it('R13B-52 answers outcome unknown when the scope changes after the submit request starts', async () => {
    for (const change of ['binding', 'authority', 'current']) {
      let current = true
      const run = setup({ isCurrent: () => current })
      const sending = deferred()
      run.projectClient.submitRun.mockReturnValueOnce(sending.promise)
      const submitted = run.start()
      const settled = run.settled()
      await drain()
      expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
      if (change === 'binding') run.change({ ...B, input_version_id: X })
      else if (change === 'authority') run.change(B, 'session-2')
      else {
        current = false
        await vi.advanceTimersByTimeAsync(PROJECT_SOLAR_RUN_POLL_MS)
      }
      expect(await submitted).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(await settled).toEqual(interrupted('stale', null))
      expect(run.projectClient.submitRun.mock.calls[0][1].signal.aborted).toBe(true)
      sending.resolve(accepted)
      await drain()
      expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(run.onOutcome).not.toHaveBeenCalled()
      run.controller.dispose()
    }
  })
  it('R13B-53 answers outcome unknown when the caller aborts or disposes after the submit request starts', async () => {
    for (const stop of ['abort', 'dispose']) {
      const abort = new AbortController()
      const run = setup({ signal: abort.signal })
      const sending = deferred()
      run.projectClient.submitRun.mockReturnValueOnce(sending.promise)
      const submitted = run.start()
      const settled = run.settled()
      await drain()
      expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
      if (stop === 'abort') abort.abort()
      else run.controller.dispose()
      expect(await submitted).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(await settled).toEqual(interrupted('aborted', null))
      expect(run.projectClient.submitRun.mock.calls[0][1].signal.aborted).toBe(true)
      sending.resolve(accepted)
      await drain()
      expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(run.onOutcome).not.toHaveBeenCalled()
      run.controller.dispose()
    }
  })
  it('R13B-54 reads a sent request the transport answered stale or aborted as outcome unknown', async () => {
    for (const [reason, state] of [['SIP_R7_SCOPE_STALE', 'stale'], ['SIP_R7_ABORTED', 'aborted']]) {
      const run = setup()
      run.projectClient.submitRun.mockResolvedValueOnce(local(reason))
      const submitted = run.start()
      const settled = run.settled()
      expect(await submitted).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(await settled).toEqual(interrupted(state, null))
      await drain()
      expect(run.projectClient.submitRun).toHaveBeenCalledOnce()
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(run.onOutcome).not.toHaveBeenCalled()
      run.controller.dispose()
    }
  })
  it('R13B-55 keeps the nothing-happened answer when no submit request was made', async () => {
    for (const stop of ['binding', 'abort', 'dispose']) {
      const abort = new AbortController()
      const run = setup({ signal: abort.signal })
      const submitted = run.start()
      const settled = run.settled()
      if (stop === 'binding') run.change({ ...B, input_version_id: X })
      else if (stop === 'abort') abort.abort()
      else run.controller.dispose()
      expect(await submitted).toEqual(local(stop === 'binding' ? 'SIP_R7_SCOPE_STALE' : 'SIP_R7_ABORTED'))
      expect(await settled).toEqual(interrupted(stop === 'binding' ? 'stale' : 'aborted', null))
      await drain()
      expect(run.projectClient.submitRun).not.toHaveBeenCalled()
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(run.onOutcome).not.toHaveBeenCalled()
      run.controller.dispose()
    }
  })
  it('R13B-56 keeps outcome unknown when the scope changes or the caller stops during submit recovery', async () => {
    for (const stop of ['binding', 'abort', 'dispose']) {
      const abort = new AbortController()
      const run = setup({ signal: abort.signal })
      const recovering = deferred()
      run.projectClient.submitRun.mockResolvedValueOnce(loss).mockReturnValueOnce(recovering.promise)
      const submitted = run.start()
      let answered = false
      submitted.then(() => { answered = true })
      const settled = run.settled()
      await drain()
      expect(run.projectClient.submitRun).toHaveBeenCalledTimes(2)
      // The stop must land while the submission is still pending, or the row proves nothing.
      expect(answered).toBe(false)
      if (stop === 'binding') run.change({ ...B, input_version_id: X })
      else if (stop === 'abort') abort.abort()
      else run.controller.dispose()
      expect(await submitted).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
      expect(await settled).toEqual(interrupted(stop === 'binding' ? 'stale' : 'aborted', null))
      recovering.resolve(accepted)
      await drain()
      expect(run.projectClient.submitRun).toHaveBeenCalledTimes(2)
      expect(run.projectClient.readJob).not.toHaveBeenCalled()
      expect(run.onOutcome).not.toHaveBeenCalled()
      run.controller.dispose()
    }
  })
  it('R13B-57 keeps outcome unknown at every point between the first answer and the recovery submit', async () => {
    for (const stop of ['binding', 'abort', 'dispose']) {
      const reached = new Set()
      for (let offset = 0; offset <= 24; offset += 1) {
        const abort = new AbortController()
        const run = setup({ signal: abort.signal })
        const first = deferred()
        const recovering = deferred()
        run.projectClient.submitRun.mockReturnValueOnce(first.promise).mockReturnValueOnce(recovering.promise)
        const submitted = run.start()
        let answered = false
        submitted.then(() => { answered = true })
        const settled = run.settled()
        await drain()
        expect(run.projectClient.submitRun).toHaveBeenCalledTimes(1)
        first.resolve(loss)
        for (let i = 0; i < offset; i += 1) await Promise.resolve()
        const callsAtStop = run.projectClient.submitRun.mock.calls.length
        const answeredAtStop = answered
        reached.add(callsAtStop)
        if (stop === 'binding') run.change({ ...B, input_version_id: X })
        else if (stop === 'abort') abort.abort()
        else run.controller.dispose()
        // The first request was made, so no stop after it may answer that nothing happened.
        expect(answeredAtStop).toBe(false)
        expect(await submitted).toEqual(local('SIP_R13B_OUTCOME_UNKNOWN'))
        expect(await settled).toEqual(interrupted(stop === 'binding' ? 'stale' : 'aborted', null))
        recovering.resolve(accepted)
        await drain()
        expect(run.projectClient.submitRun.mock.calls.length).toBe(callsAtStop)
        expect(run.projectClient.readJob).not.toHaveBeenCalled()
        expect(run.onOutcome).not.toHaveBeenCalled()
        run.controller.dispose()
      }
      // The sweep began before the recovery submit and ran past it, so it covered the whole interval.
      expect([...reached].sort()).toEqual([1, 2])
    }
  })
})
