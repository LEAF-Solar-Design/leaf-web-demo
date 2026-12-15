// Mock version chain (CONTRACT-ADDENDUM §11, demo side) — a PURE in-memory
// APPEND-ONLY chain for drawing_id 'demo'. No React, no import.meta, no JSON
// import: `node` must be able to import this module headless.
//
// v1 is the base intake seated at load; every `drawing.write` run (delete-
// marked-panel) appends a NEW version computed from the CURRENT HEAD — never
// recomputed from the base — so a second delete produces v3 rather than
// silently replacing v2 (which resurrected the first deleted panel and made
// the receipt and the header disagree). undo()/redo() walk the chain
// deterministically; a write after an undo truncates the redo tail first.
// list() returns the LIVE shape VersionHistory.jsx consumes
// ({head, latest, versions:[{v, tool, note, created, sha256}]}).

import { humanizeError } from '../errorHumanize.js'

export const DRAWING_ID = 'demo'

// Deterministic content digest stand-in (FNV-1a, 64 hex chars by mixing four
// lanes) so history rows carry a stable provenance string without node:crypto.
function digest(str) {
  const s = String(str)
  let out = ''
  for (let lane = 0; lane < 4; lane++) {
    let h = 0x811c9dc5 ^ (lane * 0x9e3779b9)
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i)
      h = Math.imul(h, 0x01000193) >>> 0
    }
    out += ('00000000' + h.toString(16)).slice(-8)
  }
  return (out + out).slice(0, 64)
}

function fingerprint(intake) {
  const pls = intake?.polylines || []
  return digest(`${pls.length}|${pls.map((p) => p.handle).join(',')}`)
}

// Shallow clone of the intake with a replaced polyline list — the previous
// intake object (layers, meta, ...) is never mutated.
function withPolylines(intake, polylines) {
  return { ...intake, polylines }
}

// --------------------------------------------------------------------------- #
// ruling-4 (lane S5): delta chips + restore-to-version, mock-side parity with
// server/routers/drawings.py. `list()` computes each row's delta the SAME way
// the live route does (diffed against the parent, at read time) so the two
// surfaces agree on shape; `restore()` mirrors POST .../versions/{v}/restore.
// --------------------------------------------------------------------------- #

// A stable identity for one polyline across two versions: its handle when
// present, else a content hash (a handle-less entity still matches when
// unchanged; an edited one reads as one delete + one add — the same honest
// limit the server's `_entity_identity` documents).
function entityIdentity(entity) {
  const handle = entity && typeof entity.handle === 'string' && entity.handle
  return handle ? `h:${handle}` : `c:${digest(JSON.stringify(entity))}`
}

function entityMap(intake) {
  const map = new Map()
  for (const entity of intake?.polylines || []) {
    if (entity && typeof entity === 'object') map.set(entityIdentity(entity), entity)
  }
  return map
}

/** `{added, modified, deleted}` between two stored intake payloads, or `null`
 * when either side is unavailable (mirrors the server's null-on-root /
 * null-on-unparseable rule; the mock never fails to parse its own objects, so
 * only the "no parent" case applies in practice). */
function versionDelta(parentIntake, childIntake) {
  if (!parentIntake || !childIntake) return null
  const parentMap = entityMap(parentIntake)
  const childMap = entityMap(childIntake)
  let added = 0
  let modified = 0
  let deleted = 0
  for (const [ident, entity] of childMap) {
    const prior = parentMap.get(ident)
    if (prior === undefined) added += 1
    else if (JSON.stringify(prior) !== JSON.stringify(entity)) modified += 1
  }
  for (const ident of parentMap.keys()) {
    if (!childMap.has(ident)) deleted += 1
  }
  return { added, modified, deleted }
}

const chain = {
  intakes: [],    // index 0 = v1, index n-1 = vn
  removed: null,  // handle removed by the most recent write
  head: 1,
  latest: 1,
  versions: [],   // [{v, parent, tool, note, created, sha256}]
}

function nowIso() {
  return new Date().toISOString()
}

/** Reset the chain and seat `intake` as v1 (the base). Idempotent per intake. */
export function seedBase(intake) {
  chain.intakes = intake ? [intake] : []
  chain.removed = null
  chain.head = 1
  chain.latest = 1
  chain.versions = intake
    ? [{
        v: 1,
        parent: null,
        tool: 'base',
        note: 'Original drawing',
        created: nowIso(),
        sha256: fingerprint(intake),
      }]
    : []
  return chain.intakes[0] || null
}

/** Drop the whole chain (mode change / re-running the demo clean). */
export function reset() {
  seedBase(null)
}

export function isSeeded() {
  return chain.intakes.length > 0
}

/** The intake currently at head (the one a write is computed against). */
function headOrNull() {
  return chain.intakes[chain.head - 1] || null
}

/** Legacy suggestion for callers that explicitly choose a panel. */
export function defaultHandle() {
  const pls = headOrNull()?.polylines || []
  return pls.length ? pls[pls.length - 1].handle : null
}

/**
 * Append a new version = CURRENT HEAD minus the explicitly targeted polyline.
 * Any redo tail above head is discarded first, so the
 * chain stays a single append-only line of history.
 * Returns {drawing_id, version, parent, removed, intake}.
 */
export function applyDelete(handle) {
  const cur = headOrNull()
  if (!cur) throw new Error(humanizeError('Open a drawing before deleting a panel.'))
  const pls = cur.polylines || []
  const target = requireDeleteHandle(cur, handle)
  const next = withPolylines(cur, pls.filter((p) => p.handle !== target))

  // Truncate the redo tail (a write after an undo forks from head), then append.
  chain.intakes = chain.intakes.slice(0, chain.head)
  chain.versions = chain.versions.slice(0, chain.head)
  chain.intakes.push(next)
  chain.head = chain.latest = chain.intakes.length
  chain.removed = target
  chain.versions.push({
    v: chain.head,
    parent: chain.head - 1,
    tool: 'delete-marked-panel',
    note: `Deleted panel ${target}`,
    created: nowIso(),
    sha256: fingerprint(next),
  })

  return {
    drawing_id: DRAWING_ID,
    version: chain.head,
    parent: chain.head - 1,
    removed: target,
    intake: next,
  }
}

/** Validate before either a preview or a version write can remove geometry. */
export function requireDeleteHandle(intake, handle) {
  if (typeof handle !== 'string' || !handle.trim()) {
    throw new Error(humanizeError('Select a panel before deleting it.'))
  }
  if (!(intake.polylines || []).some((p) => p.handle === handle)) {
    throw new Error(humanizeError('That panel is not in this drawing. Select a panel and try again.'))
  }
  return handle
}

/** The intake at a version ('head' | 1 | 2 | ...). */
export function intakeAt(version) {
  const v = version === 'head' || version == null ? chain.head : Number(version)
  const it = chain.intakes[v - 1]
  if (!it) throw new Error(`mockVersions: version ${v} does not exist`)
  return it
}

/** The intake at head. */
export function headIntake() {
  return intakeAt('head')
}

// The bundled rooftop DXF is the immutable base. Mock versions only remove
// panels or restore earlier snapshots. Keep the original header, tables,
// handles and coordinates for every entity still present in the selected head.
export function sampleVersionDxf(base, version) {
  if (version === 1) return base
  const panels = new Set(intakeAt(version).polylines.map(panel => panel.handle))
  const original = new Set(intakeAt(1).polylines.map(panel => panel.handle))
  const text = new TextDecoder().decode(base.bytes)
  const filtered = text.replace(/^0\r?\nLWPOLYLINE\r?\n5\r?\n([A-F0-9]+)\r?\n[\s\S]*?(?=^0\r?\n[A-Z])/gm,
    (record, handle) => {
      if (!original.delete(handle)) throw new Error('Unexpected panel in the sample drawing.')
      return panels.delete(handle) ? record : ''
    })
  if (original.size || panels.size) throw new Error('The sample drawing and its version do not match.')
  return { ...base, bytes: new TextEncoder().encode(filtered), version, head: version, source: 'sample-version' }
}

/** LIVE /intake shape: {intake, version, head, latest}. */
export function view(version) {
  const v = version === 'head' || version == null ? chain.head : Number(version)
  return {
    drawing_id: DRAWING_ID,
    intake: intakeAt(v),
    version: v,
    head: chain.head,
    latest: chain.latest,
  }
}

/** Step head back along the PARENT LINK (not numeric adjacency: after a
 * restore, v4's parent is wherever head stood when it was restored, so undo
 * from v4 must land there — live parity). Returns the LIVE undo shape. */
export function undo() {
  const current = chain.versions[chain.head - 1]
  if (current && current.parent != null) chain.head = current.parent
  return view('head')
}

/** Step head forward one hop along LATEST's lineage: walk from `latest` back
 * along parent pointers until the version whose parent IS the current head
 * (the exact live rule, da/store.py `redo`; numeric +1 diverges after a
 * restore). No such child means head is not on latest's lineage — no-op. */
export function redo() {
  let cursor = chain.versions[chain.latest - 1]
  while (cursor && cursor.parent != null && cursor.parent !== chain.head) {
    cursor = chain.versions[cursor.parent - 1]
  }
  if (cursor && cursor.parent === chain.head) chain.head = cursor.v
  return view('head')
}

/**
 * Restore-as-new-head: append a new version whose intake equals `intakeAt`'s
 * resolution of `version`, with parent = the CURRENT head. Mirrors the live
 * POST .../versions/{v}/restore route — history is APPENDED to, never
 * rewritten, and the redo tail is PRESERVED (only a write-after-undo via
 * `applyDelete` forks and truncates). Throws if
 * `version` does not exist (`intakeAt`), matching the live route's 404.
 * Returns the LIVE restore shape: {drawing_id, restored_from, new_version:
 * {drawing_id, version, parent}, head, latest}.
 */
export function restore(version) {
  const source = intakeAt(version) // throws for an unknown version
  const resolved = version === 'head' || version == null ? chain.head : Number(version)
  const parent = chain.head

  // Live parity: restore APPENDS, numbered past EVERY existing version, with
  // parent = the current head — and, unlike a write after an undo, it never
  // truncates the redo tail (the live store keeps all versions; only the
  // write-after-undo fork discards). After v1..v3 with head undone to v2,
  // restoring v1 yields v4 (parent 2) and v3 survives.
  const newV = chain.versions.length + 1
  chain.intakes.push({ ...source })
  chain.versions.push({
    v: newV,
    parent,
    tool: 'restore',
    note: `Restored version ${resolved}`,
    created: nowIso(),
    sha256: fingerprint(source),
  })
  chain.head = chain.latest = newV

  return {
    drawing_id: DRAWING_ID,
    restored_from: resolved,
    new_version: { drawing_id: DRAWING_ID, version: newV, parent },
    head: chain.head,
    latest: chain.latest,
  }
}

/** LIVE /versions shape consumed by VersionHistory.jsx. `delta` is computed
 * HERE, at read time, from the intake chain (never stamped at write time) —
 * the same rule the live route follows. */
export function list({ includeDeltas = false } = {}) {
  // Wire parity with GET /versions: `delta` appears ONLY when requested
  // (?include_deltas=1) — the default shape matches the pre-feature contract.
  return {
    drawing_id: DRAWING_ID,
    head: chain.head,
    latest: chain.latest,
    checkout: null,
    versions: chain.versions.map((r) => (includeDeltas
      ? {
        ...r,
        delta: r.parent == null ? null : versionDelta(chain.intakes[r.parent - 1], chain.intakes[r.v - 1]),
      }
      : { ...r })),
  }
}
