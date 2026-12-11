import { describe, it, expect } from 'vitest'
import { bindBridge, pull } from './drawingSync.js'

const SHA = 'a'.repeat(64)
const grammar3Plan = {
  plan_text: 'LEAF_MUTATION_PLAN|3\nBASE_SHA256|' + '0'.repeat(64) + '\nSETCOLOR|H:1F4|1\n',
  plan_sha256: SHA, result_sha256: 'b'.repeat(64),
}

function api() {
  return {
    getDrawingVersions: async () => ({ head: 19, versions: [{ v: 18, parent: 17 }, { v: 19, parent: 18 }] }),
    getDrawingVersionPlan: async () => grammar3Plan,
  }
}

function hostBridge(planGrammarMax) {
  const applied = []
  return {
    applied,
    state: { ready: { capabilities: { planGrammarMax, runTool: true, hostApi: 1 } } },
    applyPlan: async (payload) => { applied.push(payload); return { status: 'applied' } },
    exportDxf: async () => ({}),
    syncCursor: async () => ({ status: 'applied' }),
  }
}

describe('palette pull through the bound bridge (G13)', () => {
  it('applies a grammar-3 plan when the host advertises planGrammarMax 3', async () => {
    const host = hostBridge(3)
    const result = await pull({ api: api(), bridge: bindBridge(host, () => true), drawingStoreId: 'store-1', cursor: 18 })
    expect(result.reason).toBeNull()
    expect(result.cursor).toBe(19)
    expect(host.applied).toHaveLength(1)
    expect(host.applied[0].parentVersion).toBe(18)
  })

  it('still refuses a grammar-3 plan when the host advertises planGrammarMax 2', async () => {
    const host = hostBridge(2)
    const result = await pull({ api: api(), bridge: bindBridge(host, () => true), drawingStoreId: 'store-1', cursor: 18 })
    expect(result.reason).toBe('plugin_grammar_too_old')
    expect(result.hostGrammar).toBe(2)
    expect(host.applied).toHaveLength(0)
  })

  it('reads the live bridge state, not a snapshot', () => {
    const host = hostBridge(2)
    const bound = bindBridge(host, () => true)
    host.state = { ready: { capabilities: { planGrammarMax: 3, runTool: true, hostApi: 1 } } }
    expect(bound.state.ready.capabilities.planGrammarMax).toBe(3)
  })

  it('refuses commands once the operation is stale', () => {
    const bound = bindBridge(hostBridge(3), () => false)
    expect(() => bound.applyPlan({})).toThrow('connection_changed')
  })
})
