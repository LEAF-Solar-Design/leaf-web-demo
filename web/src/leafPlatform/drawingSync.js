const reasonFor = (error) => error?.reason || error?.message || 'sync_failed'

const planGrammar = (plan) => {
  if (Number.isInteger(plan.plan_grammar) && plan.plan_grammar >= 1 && plan.plan_grammar <= 3) return plan.plan_grammar
  const header = typeof plan.plan_text === 'string' && /^LEAF_MUTATION_PLAN\|([1-3])(?:\r?\n|$)/.exec(plan.plan_text)
  return header ? Number(header[1]) : 1
}

// The bridge handed to pull/publish for one operation. Commands refuse once the operation is stale, and
// `state` reads through to the live bridge so pull sees the host's advertised capabilities (planGrammarMax);
// without it every host read as grammar 2 and grammar-3 plans stopped at plugin_grammar_too_old (G13).
export function bindBridge(bridge, isCurrent) {
  const bound = Object.fromEntries(['applyPlan', 'exportDxf', 'syncCursor'].map((name) => [name, (...args) => {
    if (!isCurrent()) throw new Error('connection_changed')
    return bridge[name](...args)
  }]))
  Object.defineProperty(bound, 'state', { get: () => bridge.state, enumerable: true })
  return bound
}

export function resolveDrawingStore(project, ready) {
  const row = Array.isArray(project?.drawing_versions)
    ? project.drawing_versions.find((item) => item?.version_id === ready?.drawingVersionId) : null
  const source = row?.provenance?.source
  if (typeof source?.drawing_id !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,62}$/.test(source.drawing_id) ||
      !Number.isSafeInteger(source.version) || source.version < 1) throw new Error('drawing_store_unmapped')
  return { drawingStoreId: source.drawing_id, boundVersion: source.version }
}

const MAX_PULL_VERSIONS = 50

// The versions to replay, oldest first: the head's parent chain back to the
// cursor, never a version off that chain. An Undo leaves its undone version
// behind (v5 under head v6 whose parent is v4), so walking the numbers
// cursor+1..head read that orphan's missing plan and reported `no_plan` for a
// head that had one (G12). The host applies a plan only onto its cursor and
// only as parent+1 (Branch2025 LeafMutationPlan.cs, HostSyncCursor.cs), so a
// chain step that skips a number stops the pull with `history_branched`
// before any plan is read for it. Bounded: at most head - cursor steps, and
// each step must move to a strictly smaller version. A versions payload with
// no rows keeps the older numeric walk.
function pullChain(head, cursor, versions) {
  if (!Array.isArray(versions) || versions.length === 0) {
    const chain = []
    for (let version = cursor + 1; version <= Math.min(head, cursor + MAX_PULL_VERSIONS); version++) chain.push(version)
    return { chain, reason: null }
  }
  const parentOf = new Map()
  for (const row of versions) if (Number.isSafeInteger(row?.v)) parentOf.set(row.v, row.parent)
  const reversed = []
  let version = head
  while (version > cursor) {
    const parent = parentOf.get(version)
    if (!Number.isSafeInteger(parent) || parent >= version) return { chain: [], reason: 'history_branched' }
    reversed.push({ version, parent })
    version = parent
  }
  if (version !== cursor) return { chain: [], reason: 'history_branched' }
  const chain = []
  for (const step of reversed.reverse().slice(0, MAX_PULL_VERSIONS)) {
    if (step.parent !== step.version - 1) return { chain, reason: 'history_branched' }
    chain.push(step.version)
  }
  return { chain, reason: null }
}

export async function pull({ api, bridge, drawingStoreId, cursor }) {
  const applied = []
  if (cursor == null) return { cursor: null, applied, reason: 'publish_first' }
  try {
    const { head, versions } = await api.getDrawingVersions(false, drawingStoreId)
    if (!Number.isSafeInteger(head) || head < 1) throw new Error('invalid_head_version')
    const walk = head > cursor ? pullChain(head, cursor, versions) : { chain: [], reason: null }
    const pending = []
    let reason = walk.reason
    for (const version of walk.chain) {
      let plan
      try { plan = await api.getDrawingVersionPlan(drawingStoreId, version) }
      catch (error) {
        if (error?.status === 404) { reason = 'no_plan'; break }
        throw error
      }
      if (typeof plan.result_sha256 !== 'string' || plan.result_sha256.length !== 64 || !/^[a-f0-9]{64}$/.test(plan.result_sha256)) {
        reason = 'no_result_digest'
        break
      }
      pending.push({ version, plan })
    }
    const advertisedGrammar = bridge.state?.ready?.capabilities?.planGrammarMax
    const hostGrammar = Number.isInteger(advertisedGrammar) && advertisedGrammar >= 1 ? advertisedGrammar : 2
    const neededGrammar = pending.reduce((max, { plan }) => Math.max(max, planGrammar(plan)), 1)
    if (neededGrammar > hostGrammar) {
      return { cursor, applied, reason: 'plugin_grammar_too_old', neededGrammar, hostGrammar }
    }
    for (const { version, plan } of pending) {
      const reference = bridge.state?.ready?.protocolVersion === PROTOCOL_VERSION_V2
      const outcome = await bridge.applyPlan(reference ? {
        drawingStoreId, parentVersion: version - 1, resultVersion: version,
        expectedPlanSha256: plan.plan_sha256, expectedResultContentSha256: plan.result_sha256,
      } : {
        planText: plan.plan_text, planSha256: plan.plan_sha256,
        parentVersion: version - 1, resultVersion: version, drawingStoreId,
        resultContentSha256: plan.result_sha256,
      })
      if (outcome.status !== 'applied') return { cursor, applied, reason: outcome.reason || outcome.status }
      cursor = version
      applied.push(version)
    }
    return { cursor, applied, reason }
  } catch (error) { return { cursor, applied, reason: reasonFor(error) } }
}

export async function publish({ api, bridge, drawingStoreId, cursor, fileName, origin = 'autocad' }) {
  try {
    const { head } = await api.getDrawingVersions(false, drawingStoreId)
    if (!Number.isSafeInteger(head) || head < 1) throw new Error('invalid_head_version')
    if (cursor != null && head !== cursor) return { reason: 'pull_first' }
    const checkout = await api.takeCheckout(drawingStoreId)
    if (!checkout.acquired) return { reason: 'checkout_locked' }
    let exported, saved
    try {
      if (!checkout.checkout_capability) throw new Error('checkout_capability_missing')
      exported = await bridge.exportDxf()
      saved = await api.saveEditedDrawingVersion(drawingStoreId, exported.bytes, head, exported.sha256, checkout.checkout_capability,
        { origin, fileName })
    } finally { await api.releaseCheckout(drawingStoreId, checkout.checkout_capability) }
    const version = saved?.new_version?.version
    if (!Number.isSafeInteger(version) || version < 1) throw new Error('invalid_saved_version')
    const outcome = await bridge.syncCursor({ drawingStoreId, version, exportSha256: exported.sha256 })
    if (outcome.status !== 'applied') return { reason: outcome.reason || outcome.status }
    return { cursor: version }
  } catch (error) { return { reason: reasonFor(error) } }
}
import { PROTOCOL_VERSION_V2 } from './hostBridge.js'
