// @vitest-environment node
import { describe, expect, it, vi } from 'vitest'
import { resolveDrawingStore, pull, publish } from './drawingSync.js'

const drawingStoreId = 'roof-1'
const resultDigest = (version) => version.toString(16).padStart(64, '0')
const ready = { drawingVersionId: 'bound-version' }
const mappedProject = (source) => ({ drawing_versions: [{ version_id: ready.drawingVersionId, provenance: { source } }] })
function dependencies(head = 4) {
  return {
    api: {
      getDrawingVersions: vi.fn().mockResolvedValue({ head }),
      getDrawingVersionPlan: vi.fn(async (_, version) => ({ plan_text: `plan ${version}`, plan_sha256: `sha ${version}`, result_sha256: resultDigest(version) })),
      takeCheckout: vi.fn().mockResolvedValue({ acquired: true, checkout_capability: 'capability' }),
      releaseCheckout: vi.fn().mockResolvedValue({ released: true }),
      saveEditedDrawingVersion: vi.fn().mockResolvedValue({ new_version: { version: head + 1 } }),
    },
    bridge: {
      applyPlan: vi.fn().mockResolvedValue({ status: 'applied' }),
      exportDxf: vi.fn().mockResolvedValue({ bytes: new Uint8Array([1, 2]), sha256: 'digest' }),
      syncCursor: vi.fn().mockResolvedValue({ status: 'applied' }),
    }, drawingStoreId,
  }
}

describe('drawing store mapping', () => {
  it('uses the bound platform version provenance', () => {
    expect(resolveDrawingStore(mappedProject({ drawing_id: drawingStoreId, version: 3 }), ready))
      .toEqual({ drawingStoreId, boundVersion: 3 })
  })
  it.each([undefined, {}, { drawing_versions: [] }, mappedProject({}),
    mappedProject({ drawing_id: '../bad', version: 1 }), mappedProject({ drawing_id: 'Upper', version: 1 }),
    mappedProject({ drawing_id: 'a'.repeat(64), version: 1 }), mappedProject({ drawing_id: drawingStoreId, version: 0 }),
    mappedProject({ drawing_id: drawingStoreId, version: 1.5 }), mappedProject({ drawing_id: drawingStoreId, version: '1' }),
  ])('rejects an unmapped or invalid source %#', (project) => {
    expect(() => resolveDrawingStore(project, ready)).toThrow('drawing_store_unmapped')
  })
  it('does not use a different platform version', () => {
    expect(() => resolveDrawingStore(mappedProject({ drawing_id: drawingStoreId, version: 1 }), { drawingVersionId: 'other' }))
      .toThrow('drawing_store_unmapped')
  })
})

describe('pull', () => {
  it('applies three consecutive plans and advances only after each applied reply', async () => {
    const deps = dependencies()
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 4, applied: [2, 3, 4], reason: null })
    expect(deps.bridge.applyPlan.mock.calls.map(([args]) => args)).toEqual([2, 3, 4].map((version) => ({
      drawingStoreId, planText: `plan ${version}`, planSha256: `sha ${version}`, parentVersion: version - 1, resultVersion: version,
      resultContentSha256: resultDigest(version),
    })))
  })
  it('requires a first publish without reading the head', async () => {
    const deps = dependencies()
    expect(await pull({ ...deps, cursor: null })).toEqual({ cursor: null, applied: [], reason: 'publish_first' })
    expect(deps.api.getDrawingVersions).not.toHaveBeenCalled()
  })
  it('refuses a later grammar-3 plan before applying any version on a grammar-2 host', async () => {
    const deps = dependencies()
    deps.bridge.state = { ready: { capabilities: { planGrammarMax: 2 } } }
    deps.api.getDrawingVersionPlan.mockImplementation(async (_, version) => ({
      plan_text: `plan ${version}`, plan_grammar: version === 3 ? 3 : 2, result_sha256: resultDigest(version),
    }))
    expect(await pull({ ...deps, cursor: 1 })).toEqual({
      cursor: 1, applied: [], reason: 'plugin_grammar_too_old', neededGrammar: 3, hostGrammar: 2,
    })
    expect(deps.api.getDrawingVersionPlan).toHaveBeenCalledTimes(3)
    expect(deps.bridge.applyPlan).not.toHaveBeenCalled()
  })
  it('applies all pending plans on a grammar-3 host after fetching them all', async () => {
    const deps = dependencies()
    deps.bridge.state = { ready: { capabilities: { planGrammarMax: 3 } } }
    deps.api.getDrawingVersionPlan.mockImplementation(async (_, version) => ({
      plan_text: `LEAF_MUTATION_PLAN|3\nplan ${version}`, result_sha256: resultDigest(version),
    }))
    deps.bridge.applyPlan.mockImplementation(async () => {
      expect(deps.api.getDrawingVersionPlan).toHaveBeenCalledTimes(3)
      return { status: 'applied' }
    })
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 4, applied: [2, 3, 4], reason: null })
    expect(deps.bridge.applyPlan.mock.calls.map(([args]) => args.resultVersion)).toEqual([2, 3, 4])
  })
  it.each([2, 3])('defaults absent capabilities to grammar 2 for a grammar-%s plan', async (grammar) => {
    const deps = dependencies(2)
    deps.api.getDrawingVersionPlan.mockResolvedValue({ plan_grammar: grammar, result_sha256: resultDigest(2) })
    const result = await pull({ ...deps, cursor: 1 })
    if (grammar === 2) {
      expect(result).toEqual({ cursor: 2, applied: [2], reason: null })
      expect(deps.bridge.applyPlan).toHaveBeenCalledTimes(1)
    } else {
      expect(result).toEqual({ cursor: 1, applied: [], reason: 'plugin_grammar_too_old', neededGrammar: 3, hostGrammar: 2 })
      expect(deps.bridge.applyPlan).not.toHaveBeenCalled()
    }
  })
  it.each([[2, 3], [3, 1]])('prefers plan_grammar %s over header grammar %s', async (field, header) => {
    const deps = dependencies(2)
    deps.api.getDrawingVersionPlan.mockResolvedValue({
      plan_grammar: field, plan_text: `LEAF_MUTATION_PLAN|${header}\n`, result_sha256: resultDigest(2),
    })
    const result = await pull({ ...deps, cursor: 1 })
    expect(result.reason).toBe(field === 3 ? 'plugin_grammar_too_old' : null)
    expect(deps.bridge.applyPlan).toHaveBeenCalledTimes(field === 3 ? 0 : 1)
  })
  it.each([undefined, null, 0, 4, 2.5, '2'])('uses the first-line header for invalid or absent plan_grammar %s', async (plan_grammar) => {
    const deps = dependencies(2)
    deps.api.getDrawingVersionPlan.mockResolvedValue({
      plan_grammar, plan_text: 'LEAF_MUTATION_PLAN|3\r\nplan', result_sha256: resultDigest(2),
    })
    expect(await pull({ ...deps, cursor: 1 })).toEqual({
      cursor: 1, applied: [], reason: 'plugin_grammar_too_old', neededGrammar: 3, hostGrammar: 2,
    })
    expect(deps.bridge.applyPlan).not.toHaveBeenCalled()
  })
  it('applies two good versions before returning the missing-plan gap', async () => {
    const deps = dependencies(5)
    deps.api.getDrawingVersionPlan.mockResolvedValueOnce({ plan_text: 'plan 2', result_sha256: resultDigest(2) })
      .mockResolvedValueOnce({ plan_text: 'plan 3', result_sha256: resultDigest(3) })
      .mockRejectedValueOnce(Object.assign(new Error('missing'), { status: 404 }))
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 3, applied: [2, 3], reason: 'no_plan' })
    expect(deps.bridge.applyPlan.mock.calls.map(([args]) => args.resultVersion)).toEqual([2, 3])
    expect(deps.api.getDrawingVersionPlan).toHaveBeenCalledTimes(3)
  })
  it('stops at a missing plan and retains progress', async () => {
    const deps = dependencies()
    deps.api.getDrawingVersionPlan.mockResolvedValueOnce({ plan_text: 'plan', plan_sha256: 'sha', result_sha256: resultDigest(2) })
      .mockRejectedValueOnce(Object.assign(new Error('missing'), { status: 404 }))
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 2, applied: [2], reason: 'no_plan' })
    expect(deps.bridge.applyPlan).toHaveBeenCalledTimes(1)
  })
  it.each([null, undefined, '', 'a'.repeat(63), 'a'.repeat(65), 'A'.repeat(64), 'g'.repeat(64), `${'a'.repeat(64)}\n`, 123])(
    'stops before a second plan with an invalid result digest and retains progress %#', async (result_sha256) => {
      const deps = dependencies()
      deps.api.getDrawingVersionPlan.mockResolvedValueOnce({ plan_text: 'plan 2', plan_sha256: 'sha 2', result_sha256: resultDigest(2) })
        .mockResolvedValueOnce({ plan_text: 'plan 3', plan_sha256: 'sha 3', result_sha256 })
      expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 2, applied: [2], reason: 'no_result_digest' })
      expect(deps.bridge.applyPlan).toHaveBeenCalledTimes(1)
      expect(deps.bridge.applyPlan).toHaveBeenCalledWith({
        drawingStoreId, planText: 'plan 2', planSha256: 'sha 2', parentVersion: 1, resultVersion: 2,
        resultContentSha256: resultDigest(2),
      })
      expect(deps.api.getDrawingVersionPlan).toHaveBeenCalledTimes(2)
    })
  it('stops on a stale callback', async () => {
    const deps = dependencies()
    deps.bridge.applyPlan.mockResolvedValueOnce({ status: 'stale', reason: 'sync_cursor_mismatch' })
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 1, applied: [], reason: 'sync_cursor_mismatch' })
    expect(deps.api.getDrawingVersionPlan).toHaveBeenCalledTimes(3)
    expect(deps.bridge.applyPlan).toHaveBeenCalledTimes(1)
  })
  it('caps one pull at fifty versions', async () => {
    const deps = dependencies(100)
    const result = await pull({ ...deps, cursor: 1 })
    expect(result.cursor).toBe(51)
    expect(result.applied).toHaveLength(50)
    expect(deps.bridge.applyPlan).toHaveBeenCalledTimes(50)
  })
})

// G12 (staging roof-t store 045031e5, 2026-12-09): AutoCAD published v2..v4
// (cursor 4), a Studio run wrote v5 without a plan, Undo moved head back to 4,
// and the next Studio run wrote v6 (parent 4) WITH a plan. The old numeric walk
// read v5's plan, got 404 and reported no_plan for a head that had one.
const g12Rows = (...extra) => [
  { v: 1, parent: null }, { v: 2, parent: 1 }, { v: 3, parent: 2 }, { v: 4, parent: 3 },
  { v: 5, parent: 4 }, { v: 6, parent: 4 }, ...extra,
]

describe('pull follows the head parent chain', () => {
  it('never reads the undone version and names the branch instead of no_plan', async () => {
    const deps = dependencies()
    deps.api.getDrawingVersions.mockResolvedValue({ head: 6, latest: 6, versions: g12Rows() })
    expect(await pull({ ...deps, cursor: 4 })).toEqual({ cursor: 4, applied: [], reason: 'history_branched' })
    expect(deps.api.getDrawingVersionPlan).not.toHaveBeenCalled()
    expect(deps.bridge.applyPlan).not.toHaveBeenCalled()
  })
  it('applies the run made after a fresh publish on the same drawing, skipping the orphans', async () => {
    const deps = dependencies()
    deps.api.getDrawingVersions.mockResolvedValue({
      head: 8, latest: 8, versions: g12Rows({ v: 7, parent: 4 }, { v: 8, parent: 7 }),
    })
    expect(await pull({ ...deps, cursor: 7 })).toEqual({ cursor: 8, applied: [8], reason: null })
    expect(deps.api.getDrawingVersionPlan.mock.calls).toEqual([[drawingStoreId, 8]])
    expect(deps.bridge.applyPlan.mock.calls[0][0]).toMatchObject({ parentVersion: 7, resultVersion: 8 })
  })
  it('refuses when the cursor is not an ancestor of the head', async () => {
    const deps = dependencies()
    deps.api.getDrawingVersions.mockResolvedValue({ head: 6, versions: g12Rows() })
    expect(await pull({ ...deps, cursor: 5 })).toEqual({ cursor: 5, applied: [], reason: 'history_branched' })
    expect(deps.api.getDrawingVersionPlan).not.toHaveBeenCalled()
  })
  it('applies consecutive versions before a branch step and stops there', async () => {
    const deps = dependencies()
    deps.api.getDrawingVersions.mockResolvedValue({
      head: 6, versions: [{ v: 1, parent: null }, { v: 2, parent: 1 }, { v: 3, parent: 2 }, { v: 4, parent: 2 },
        { v: 5, parent: 3 }, { v: 6, parent: 5 }],
    })
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 3, applied: [2, 3], reason: 'history_branched' })
    expect(deps.api.getDrawingVersionPlan.mock.calls.map(([, v]) => v)).toEqual([2, 3])
  })
  it('keeps the linear case identical when rows are present', async () => {
    const deps = dependencies()
    deps.api.getDrawingVersions.mockResolvedValue({
      head: 4, versions: [{ v: 1, parent: null }, { v: 2, parent: 1 }, { v: 3, parent: 2 }, { v: 4, parent: 3 }],
    })
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 4, applied: [2, 3, 4], reason: null })
  })
  it('refuses a malformed parent link without looping', async () => {
    const deps = dependencies()
    deps.api.getDrawingVersions.mockResolvedValue({ head: 3, versions: [{ v: 2, parent: 1 }, { v: 3, parent: 3 }] })
    expect(await pull({ ...deps, cursor: 1 })).toEqual({ cursor: 1, applied: [], reason: 'history_branched' })
  })
})

describe('publish', () => {
  it('requires pull before checkout when the head differs', async () => {
    const deps = dependencies()
    expect(await publish({ ...deps, cursor: 2 })).toEqual({ reason: 'pull_first' })
    expect(deps.api.takeCheckout).not.toHaveBeenCalled()
    expect(deps.bridge.exportDxf).not.toHaveBeenCalled()
  })
  it.each(['export', 'save'])('releases the exact capability after %s failure', async (failure) => {
    const deps = dependencies()
    if (failure === 'export') deps.bridge.exportDxf.mockRejectedValue(new Error('export_failed'))
    else deps.api.saveEditedDrawingVersion.mockRejectedValue(new Error('save_failed'))
    expect(await publish({ ...deps, cursor: 4 })).toEqual({ reason: `${failure}_failed` })
    expect(deps.api.releaseCheckout).toHaveBeenCalledTimes(1)
    expect(deps.api.releaseCheckout).toHaveBeenCalledWith(drawingStoreId, 'capability')
    expect(deps.bridge.syncCursor).not.toHaveBeenCalled()
  })
  it.each([null, 4])('publishes from cursor %s and syncs only after checkout release', async (cursor) => {
    const deps = dependencies()
    deps.bridge.syncCursor.mockImplementation(async () => {
      expect(deps.api.releaseCheckout).toHaveBeenCalledWith(drawingStoreId, 'capability')
      return { status: 'applied' }
    })
    expect(await publish({ ...deps, cursor, fileName: 'roof-site.dwg' })).toEqual({ cursor: 5 })
    expect(deps.api.saveEditedDrawingVersion).toHaveBeenCalledWith(drawingStoreId, new Uint8Array([1, 2]), 4, 'digest', 'capability',
      { origin: 'autocad', fileName: 'roof-site.dwg' })
    expect(deps.bridge.syncCursor).toHaveBeenCalledWith({ drawingStoreId, version: 5, exportSha256: 'digest' })
  })
  it('leaves the cursor unchanged if native cursor update is stale', async () => {
    const deps = dependencies()
    deps.bridge.syncCursor.mockResolvedValue({ status: 'stale', reason: 'document_changed' })
    expect(await publish({ ...deps, cursor: 4 })).toEqual({ reason: 'document_changed' })
  })
  it('does not export when checkout is held elsewhere', async () => {
    const deps = dependencies()
    deps.api.takeCheckout.mockResolvedValue({ acquired: false })
    expect((await publish({ ...deps, cursor: null })).reason).toBe('checkout_locked')
    expect(deps.bridge.exportDxf).not.toHaveBeenCalled()
    expect(deps.api.releaseCheckout).not.toHaveBeenCalled()
  })
})
