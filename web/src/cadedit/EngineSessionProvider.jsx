/**
 * EngineSessionProvider — the ONE mount of the engine session (W4d Slice A).
 *
 * Before this, CadEditSurface both named the engine worker path and called
 * useEngineSession, so the import pane was the engine's only consumer. The
 * ribbon's Modify group needs the same session, and a second
 * useEngineSession call is a second worker, which engineSession.js forbids.
 * So the ONE call lives here, and every cockpit surface (the import pane,
 * the ribbon's engine clusters, later the dock's engine-truth line)
 * CONSUMES it through context, exactly the shape the frozen contract names
 * (docs/convergence/ACCEPTANCE.md, "Engine-session ownership": "The
 * PropertiesDock and every other cockpit surface CONSUME that store").
 *
 * LICENSE FENCE (docs/CAD-ENGINE-LICENSE-FENCE.md, deny rule 3): this file
 * is now the ONE non-test module under web/src that names the engine worker
 * path, in the one legal spawn shape. CadEditSurface dropped its literal;
 * engineSession.js still takes the factory as an injected argument and never
 * names the path. web/src/cadedit/engineOwnership.test.js counts the spawn
 * shape and the boundary construction BY SHAPE, so "exactly one" holds by
 * construction after the move rather than by naming this file.
 *
 * FLAG: App mounts this behind ENV_CAD_EDIT as the FIRST operand, the same
 * call-site contract CadEditSurface carries, so a flag-off build folds this
 * module, engineSession.js and the worker chunk it spawns out of the bundle
 * (web/src/cadedit/bundleFence.test.js is the oracle).
 *
 * OPERATOR INPUTS (dx, dy, vertex, layer) live here too, as ONE bounded
 * record: the ribbon's Modify group and the import pane's fields must agree
 * on what was typed. They are UI state, not session state, so they sit
 * beside the store rather than inside it, and every write is type- and
 * length-checked (fails closed: an unknown key or a non-string is dropped).
 *
 * THE ARMED COMMAND (W4e slice H) sits beside them for the same reason: the
 * ribbon tool the command line is prompting for is part of what the
 * operator is doing, not of the document, and it must outlive the ribbon's
 * tab remounts. Bounded the same way (a group from the fixed pair and a
 * short op token, or null), and it disarms itself when the document goes.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'

import { useDrawingIdentityOptional } from '../drawing/DrawingIdentityProvider.jsx'
import { byId } from '../lib/actionRegistry.js'
import { dirtyRegistry } from '../lib/dirtyRegistry.js'

import useEngineSession, { SESSION_ERROR } from './engineSession.js'
import { PROMPTS, promptKeys } from './promptKeys.js'
import { DEFAULT_SNAP_MODES, snapModeBit } from './snapModes.js'

const EngineSessionContext = createContext(null)
const DRAWING_EDIT_ACTIONS = Object.freeze(new Set(['create', 'applyEdit', 'pasteFromClipboard', 'undo', 'redo']))

function defaultCreateWorker() {
  // The one legal spawn shape, and the only place this repo's web tree names
  // the engine worker's path (license fence deny rule 3). It stays at the
  // ONE mount: the store takes this factory as an argument so there is
  // exactly one such site to bless, never two.
  return new Worker(
    new URL('../../../vendor/acadrust-worker/worker-browser.mjs', import.meta.url),
    { type: 'module' },
  )
}

export const DEFAULT_EDIT_INPUTS = Object.freeze({
  members: '', groupName: '', membersDone: '',
  // Modify operands.
  dx: '10', dy: '0', vertexIndex: '0', layer: '',
  // Draw operands (W4d Slice B): a point, a second point, a radius, an
  // angle span in degrees, a point list, and the closed flag as a string
  // (every input is a string; the store parses and refuses).
  x: '0', y: '0', x2: '100', y2: '0', r: '10', a0: '0', a1: '90', pts: '0,0 100,0 100,50', closed: 'false',
  // W4g-4 Modify verbs: the mirror line's two points and the keep flag, the
  // base point, the rotation angle (degrees) and the scale factor.
  x1: '0', y1: '0', keep: 'true', cx: '0', cy: '0', deg: '90', factor: '2',
  // W4g-5 OFFSET: how far the parallel copy sits from its source; the SIDE
  // is the point clicked (x, y), so the verb needs no side operand of its own.
  dist: '5',
  // W4g-5b ARRAY: a 2 x 3 grid ten apart, and four items round a full
  // turn. Every default is a command the store accepts, so a fresh
  // prompt shows no refusal sentence.
  rows: '2', cols: '3', rowGap: '10', colGap: '10', count: '4', totalDeg: '360',
  // W4g-5d TEXT: a readable height, no rotation, a value the store accepts.
  height: '2.5', rot: '0', text: 'TEXT',
  // W4g-6: the second entity an intersection verb names (its id and the
  // point clicked on it), empty until picked so the step waits; the
  // chamfer distances default to the reference's D1=0 D2=0 (a corner).
  edge: '', ex: '', ey: '', d1: '0', d2: '0',
  // The world aperture of the last canvas click on TRIM's removal point; empty once x or y is typed.
  etol: '',
  // W4g-4b: ELLIPSE's minor-to-major ratio (a step still waiting until typed).
  ratio: '',
  // W4g-7b-02c: INSERT's block name and its x/y scale factors (rot reuses
  // `rot` above). sx and sy default at the store when left empty (1, then
  // sx), so they start empty rather than pre-filled with a value that would
  // never actually get typed.
  name: '', sx: '', sy: '',
  // Every prompt key participates in the shared bounds and arm reset.
  style: '', aci: '', linetype: '', lineweight: '',
})

const INPUT_KEYS = new Set(Object.keys(DEFAULT_EDIT_INPUTS))
// A typed delta or a layer name never needs more; a paste of a whole file
// into the dx field costs a slice, not a render of 16 MB of text. The point
// list is the one field that legitimately runs long.
export const MAX_INPUT_CHARS = 64
export const MAX_POINT_LIST_CHARS = 4096
// Style keeps the plan contract's DIMSTYLE name bound, mutation_plan.py.
const INPUT_LIMITS = Object.freeze({ pts: MAX_POINT_LIST_CHARS, text: 1024, style: 255, members: MAX_POINT_LIST_CHARS, groupName: 255, name: 255 })

// The two ribbon groups whose tools prompt for operands, and the op token's
// shape (a JS identifier the clusters own; the engine validates the op
// again when it runs).
// W4g-5c: the clipboard is the third engine group whose commands take a
// prompt (PASTE asks where). A group missing here is dropped SILENTLY by
// setArmed, which is the bound doing its job against an unknown group;
// the fourth proof of the clipboard slice found Paste clicked and no
// prompt opened, because this line still knew two groups.
const ARMED_GROUPS = new Set(['draw', 'modify', 'clipboard', 'groups'])
const ARMED_OP = /^[a-zA-Z]{1,32}$/
const sameFrom = (a, b) => (!a && !b) || (!!a && !!b && a[0] === b[0] && a[1] === b[1])

// S1: the three ops a ribbon pick stages, the input key each one's value
// rides on, and the word the strip and the discard sentence use for it.
export const PENDING_INPUT_KEY = Object.freeze({ setColor: 'aci', setLinetype: 'linetype', setLineweight: 'lineweight' })
export const PENDING_WORD = Object.freeze({ setColor: 'Color', setLinetype: 'Linetype', setLineweight: 'Lineweight' })
// The raw fields one property reads from an entity, as one comparable
// string: a change here after staging means another edit got there first.
function propertySnapshot(op, entity) {
  if (op === 'setColor') return JSON.stringify([entity.aci ?? null, Array.isArray(entity.trueColor) ? entity.trueColor : null])
  if (op === 'setLinetype') return JSON.stringify(entity.linetype ?? null)
  return JSON.stringify(entity.lineweight ?? null)
}

/**
 * W4g-1b: engine reach, the state of opening the console's own drawing in
 * the engine (EngineHeadOpener writes it, the ribbon's reason ladder reads
 * it). A closed vocabulary; `sentence` is what the ribbon shows while the
 * engine holds no document. HELD preserves a previous drawing for Save while
 * refusing edits under a project's title; STALE still means a moved head.
 */
export const REACH_STATE = Object.freeze({
  IDLE: 'idle',
  OPENING: 'opening',
  OPEN: 'open',
  FAILED: 'failed',
  STALE: 'stale',
  HELD: 'held',
})
const REACH_STATES = new Set(Object.values(REACH_STATE))
const MAX_REACH_SENTENCE = 300
export const REACH_IDLE = Object.freeze({ state: REACH_STATE.IDLE, sentence: '' })

export default function EngineSessionProvider({
  createWorker = defaultCreateWorker,
  saveTarget = null,
  onSaved = null,
  // W4g-2 (one head): the host learns when the engine holds edits nobody
  // saved (session.dirty), so a catalog write tool that would move the
  // server head under them can be refused with the reason. Called only on
  // a change, with a boolean.
  onDirtyChange = null,
  onDocumentChange = null,
  onBeforeEdit = null,
  // Called once before a valid non-null command is stored; return false to refuse it (nothing is stored).
  onBeforeArm = null,
  children,
}) {
  // No identity provider means no drawing identity, which is a real state
  // (a standalone embed). With one, a drawing switch resets the session.
  const identity = useDrawingIdentityOptional()
  const session = useEngineSession({
    createWorker,
    saveTarget,
    onSaved,
    drawingId: identity?.drawingId ?? null,
  })
  const [reach, setReachState] = useState(REACH_IDLE)
  // A hold must also stop callbacks captured before the next consumer render.
  const reachRef = useRef(reach)

  const [{ inputs, armed, lastArmedCommand }, setEditState] = useState({ inputs: DEFAULT_EDIT_INPUTS, armed: null, lastArmedCommand: null })
  const [highlightedGroup, setHighlightedGroup] = useState(null)
  const currentGroup = highlightedGroup?.document === session.documentLoadIdentity && session.engineParsed
    ? (session.entities.groups || []).find((item) => item.name.toUpperCase() === highlightedGroup.name)
    : null
  const highlightedIds = useMemo(() => new Set(armed?.op === 'createBlock'
    ? [session.selectedId, ...String(inputs.members || '').split(/\s+/)].filter(Boolean)
    : session.selectedIds.length > 1 ? session.selectedIds
      : currentGroup?.memberIds || []), [currentGroup, armed, session.selectedId, session.selectedIds, inputs.members])
  const selectGroup = useCallback((name) => {
    const group = (session.entities.groups || []).find((item) => item.name.toUpperCase() === String(name).trim().toUpperCase())
    const ids = group?.memberIds || []
    setHighlightedGroup(group ? { name: group.name.toUpperCase(), document: session.documentLoadIdentity } : null)
    if (ids.length) session.actions.select(ids[0])
  }, [session.entities, session.actions, session.documentLoadIdentity])
  useEffect(() => { if (!currentGroup) setHighlightedGroup(null) }, [currentGroup])
  const setInput = useCallback((key, value) => {
    if (!INPUT_KEYS.has(key) || typeof value !== 'string') return
    const limit = INPUT_LIMITS[key] ?? MAX_INPUT_CHARS
    const bounded = value.length > limit ? value.slice(0, limit) : value
    setEditState((current) => {
      const clearsTolerance = key === 'x' || key === 'y'
      if (current.inputs[key] === bounded && (!clearsTolerance || current.inputs.etol === '')) return current
      return { ...current, inputs: Object.freeze({ ...current.inputs, [key]: bounded, ...(clearsTolerance ? { etol: '' } : {}) }) }
    })
  }, [])

  // The armed command: null, or { group, op }. Fails closed on any other
  // shape (a consumer bug never leaves the prompt pointing at a non-command).
  const onBeforeArmRef = useRef(onBeforeArm)
  onBeforeArmRef.current = onBeforeArm
  const setArmedState = useCallback((next) => {
    setEditState((current) => current.armed === next ? current : { ...current, armed: next })
  }, [])
  const setArmed = useCallback((next, { rearm = false } = {}) => {
    if (next === null) { setArmedState(null); return }
    if (!next || typeof next !== 'object') return
    const { group, op } = next
    if (!ARMED_GROUPS.has(group) || typeof op !== 'string' || !ARMED_OP.test(op)) return
    if (reachRef.current.state === REACH_STATE.HELD) {
      setRefusalState(reachRef.current.sentence)
      return
    }
    // W4f-3: an optional chain point `from` ([x, y], two finite numbers): the
    // command continues from there (LINE's next segment starts where the
    // last one ended). Any other shape is dropped, never stored.
    const from = Array.isArray(next.from) && next.from.length === 2
      && next.from.every((v) => typeof v === 'number' && Number.isFinite(v))
      ? Object.freeze([next.from[0], next.from[1]])
      : null
    if (onBeforeArmRef.current?.() === false) return
    setEditState((current) => {
      const previous = current.armed
      if (!rearm && previous && previous.group === group && previous.op === op && sameFrom(previous.from, from)) return current
      // W4g-7b-04c-8: a prompt speaks only to the keys it shows. Publish
      // the arm and hidden-key defaults together; a LINE chain's `from`
      // stays on the armed record; same-op updates keep inputs.
      let nextInputs = current.inputs
      const resetGesture = previous?.op !== op || rearm
      if (resetGesture) {
        const shown = promptKeys(op)
        nextInputs = Object.freeze(Object.fromEntries(Object.entries(DEFAULT_EDIT_INPUTS)
          .map(([key, value]) => [key, shown.has(key) ? current.inputs[key] : value])))
      }
      if (resetGesture && op === 'group') nextInputs = Object.freeze({ ...nextInputs, members: '', groupName: '', membersDone: '' })
      if (resetGesture && op === 'createBlock') nextInputs = Object.freeze({ ...nextInputs, members: '', membersDone: '', name: '', x: '', y: '' })
      const action = byId(`${group}:${op}`)
      const remembered = PROMPTS[op] && action?.group === group && action.op === op
        ? Object.freeze({ group, op }) : current.lastArmedCommand
      return { inputs: nextInputs, armed: Object.freeze(from ? { group, op, from } : { group, op }), lastArmedCommand: remembered }
    })
  }, [setArmedState])
  // No parsed document (closed, or the worker died): nothing to prompt for,
  // so a stale prompt never outlives its drawing. A NEW document disarms
  // too (openDocument keeps engineParsed while it loads, so the identity is
  // the signal): opening a file cancels the running command, as in the
  // reference.
  const documentGone = !session.engineParsed || session.errorKind === SESSION_ERROR.CRASHED
  const clearDocumentCommand = useCallback(() => {
    setEditState((current) => !current.armed && !current.lastArmedCommand ? current
      : { ...current, armed: null, lastArmedCommand: null })
  }, [])
  useEffect(() => { if (documentGone) clearDocumentCommand() }, [documentGone, clearDocumentCommand])
  useEffect(() => { clearDocumentCommand() }, [session.documentId, session.documentLoadIdentity, clearDocumentCommand])

  // W4f-4: the drafting mode a pick obeys. ORTHO constrains a picked point
  // (and the rubber band) to the axis of the larger delta from the last
  // point, as the reference's F8 does. A boolean, nothing else is stored.
  const [ortho, setOrthoState] = useState(false)
  const setOrtho = useCallback((next) => { setOrthoState(next === true) }, [])
  // W4f-5: OSNAP (F3) snaps a pick to the document's endpoints, midpoints
  // and centres within a pixel tolerance. W4f-7: ON by default, the
  // convention a drafter arrives with (AutoCAD's OSMODE initial value 4133
  // and BricsCAD's 4135 both leave running object snap on); the reference
  // itself starts suppressed, so this is a deliberate departure for flow,
  // decided 2026-09-04 (askall w4fnext). F3 or the prompt's chip turns it off.
  const [osnap, setOsnapState] = useState(true)
  const setOsnap = useCallback((next) => { setOsnapState(next === true) }, [])
  // B1b: WHICH object snaps a pick looks for, a snapModes.js mask. OSNAP
  // above stays the master switch; turning it off keeps this selection. Set
  // one mode at a time by its kind (an absolute value, never a toggle), so
  // an unknown kind or a non-boolean is dropped. Zero modes is allowed. The
  // selection lives as long as this provider (edits, loads and presentation
  // changes keep it) and is never persisted.
  const [snapModes, setSnapModesState] = useState(DEFAULT_SNAP_MODES)
  const setSnapMode = useCallback((kind, enabled) => {
    const bit = typeof kind === 'string' ? snapModeBit(kind) : 0
    if (!bit || typeof enabled !== 'boolean') return
    setSnapModesState((current) => (enabled ? current | bit : current & ~bit))
  }, [])
  // B1b: the picker's last query near the cursor met a bound (a truncated
  // index or more nearby geometry than one query examines). The picker
  // writes it only when it changes; a non-boolean is dropped.
  const [snapLimited, setSnapLimitedState] = useState(false)
  const setSnapLimited = useCallback((next) => {
    if (typeof next !== 'boolean') return
    setSnapLimitedState(next)
  }, [])

  // W4g-7b-05c: a typed deferred word (LEADER, BLOCK, GROUP, UNGROUP) arms
  // nothing, so CommandLineArmer has no prompt or run refusal to carry its
  // sentence. `refuse` patches the session the consumers read with the
  // sentence as its status, the same live-region surface a real refusal
  // (engineSession's own REFUSED patches) already reaches; the next real
  // status the store reports clears it, so a stale refusal never survives
  // an actual edit. Bounded the same way `reach`'s sentence is.
  const [refusal, setRefusalState] = useState('')
  const refuse = useCallback((sentence) => {
    setRefusalState(typeof sentence === 'string' ? sentence.slice(0, MAX_REACH_SENTENCE) : '')
  }, [])
  useEffect(() => { setRefusalState('') }, [session.status])

  // S1 (Apply boundary): the ribbon's staged property change. A Color,
  // Linetype or Lineweight pick no longer dispatches; it stages ONE change
  // pinned to the entity selected at staging, and only Apply posts it. It
  // lives here, beside `armed`, so a ribbon tab remount neither applies nor
  // drops it. Bounded like every other record here: a known op, short
  // strings, an entity id the document holds; anything else is dropped.
  const [pending, setPendingState] = useState(null)
  const sessionRef = useRef(session)
  sessionRef.current = session
  const setPending = useCallback((next) => {
    if (next === null) { setPendingState(null); return }
    if (!next || typeof next !== 'object' || !Object.prototype.hasOwnProperty.call(PENDING_INPUT_KEY, next.op)) return
    const { op, value, targetId, label } = next
    if (typeof value !== 'string' || !value || value.length > MAX_INPUT_CHARS) return
    if (typeof targetId !== 'string' || !targetId || typeof label !== 'string') return
    const current = sessionRef.current
    const entity = (current.entities || []).find((candidate) => candidate.id === targetId)
    if (!entity) return
    setPendingState(Object.freeze({
      op, value, targetId, label: label.slice(0, MAX_INPUT_CHARS),
      document: current.documentLoadIdentity, baseline: propertySnapshot(op, entity),
    }))
  }, [])
  // Declared after the refusal reset above, so in a commit where both run
  // (a reload changes the status too) the discard sentence is the one kept.
  useEffect(() => {
    if (!pending) return
    const entity = session.engineParsed && session.errorKind !== SESSION_ERROR.CRASHED
      ? (session.entities || []).find((candidate) => candidate.id === pending.targetId)
      : null
    const why = session.documentLoadIdentity !== pending.document
      ? (entity ? 'the drawing was reloaded' : `${pending.label} is no longer in the drawing`)
      : !entity ? `${pending.label} is no longer in the drawing`
        : propertySnapshot(pending.op, entity) !== pending.baseline ? `another edit changed ${pending.label} first` : ''
    if (!why) return
    setPendingState(null)
    setRefusalState(`${PENDING_WORD[pending.op]} ${pending.value} was not applied: ${why}.`)
  }, [pending, session.documentLoadIdentity, session.entities, session.engineParsed, session.errorKind])
  const onBeforeEditRef = useRef(onBeforeEdit)
  onBeforeEditRef.current = onBeforeEdit
  const actions = useMemo(() => Object.fromEntries(Object.entries(session.actions).map(([name, action]) => [
    name,
    (...args) => {
      const editsDrawing = DRAWING_EDIT_ACTIONS.has(name) || (name === 'copyToClipboard' && args[0] === true)
      if (editsDrawing && reachRef.current.state === REACH_STATE.HELD) {
        setRefusalState(reachRef.current.sentence)
        return false
      }
      setRefusalState('')
      if (editsDrawing) onBeforeEditRef.current?.()
      return action(...args)
    },
  ])), [session.actions])

  // W4g-1b: engine reach. Fails closed on any shape outside the vocabulary
  // (a consumer bug never puts a non-sentence on the ribbon); bounded text.
  const setReach = useCallback((next) => {
    if (!next || typeof next !== 'object' || !REACH_STATES.has(next.state)) return
    const sentence = typeof next.sentence === 'string' ? next.sentence.slice(0, MAX_REACH_SENTENCE) : ''
    const version = Number.isInteger(next.version) && next.version > 0 ? next.version : null
    const head = Number.isInteger(next.head) && next.head > 0 ? next.head : null
    const source = typeof next.source === 'string' ? next.source.slice(0, 32) : ''
    const previous = reachRef.current
    const bounded = Object.freeze({ state: next.state, sentence, version, head, source })
    reachRef.current = bounded
    if (previous.state === REACH_STATE.HELD && next.state !== REACH_STATE.HELD) {
      setRefusalState((current) => current === previous.sentence ? '' : current)
    }
    setReachState((current) => (
      current.state === next.state && current.sentence === sentence
        && current.version === version && current.head === head && current.source === source
        ? current
        : bounded
    ))
  }, [])

  const dirty = session.dirty === true
  const onDirtyChangeRef = useRef(onDirtyChange)
  onDirtyChangeRef.current = onDirtyChange
  useEffect(() => { onDirtyChangeRef.current?.(dirty) }, [dirty])
  // Unmount: the host must not keep a stale "dirty" over a provider that is gone.
  useEffect(() => () => { onDirtyChangeRef.current?.(false) }, [])

  const onDocumentChangeRef = useRef(onDocumentChange)
  onDocumentChangeRef.current = onDocumentChange
  useEffect(() => {
    onDocumentChangeRef.current?.({
      documentId: session.documentId,
      documentOrigin: session.documentOrigin,
      committedVersion: session.committedVersion,
      entityCount: session.entityCount,
    })
  }, [session.documentId, session.documentOrigin, session.committedVersion, session.entityCount])
  useEffect(() => () => { onDocumentChangeRef.current?.(null) }, [])

  const canSave = saveTarget !== null && saveTarget !== undefined
  // SAV-03: register in-browser CAD edits with the shared dirty registry so
  // beforeunload is attached only while dirty and removed on clean or unmount.
  const dirtyRef = useRef(dirty)
  dirtyRef.current = dirty
  const canSaveRef = useRef(canSave)
  canSaveRef.current = canSave
  useEffect(() => {
    const unregister = dirtyRegistry.register({
      id: 'cad-engine',
      label: 'drawing edits',
      isDirty: () => dirtyRef.current,
      canSave: () => canSaveRef.current && sessionRef.current.engineParsed && !sessionRef.current.busy,
      save: async () => {
        if (!canSaveRef.current) {
          return { ok: false, error: 'No save target is open for these drawing edits.' }
        }
        const receipt = await sessionRef.current.actions.save()
        if (!receipt) {
          const status = sessionRef.current.status
          return {
            ok: false,
            error: typeof status === 'string' && /^Save\b/i.test(status)
              ? status
              : 'The drawing edits could not be saved. Review the status bar or discard to leave.',
          }
        }
        dirtyRef.current = false
        dirtyRegistry.notify()
        return { ok: true }
      },
      discard: () => {
        dirtyRef.current = false
        sessionRef.current.actions.reset()
        dirtyRegistry.notify()
      },
    })
    return () => { unregister() }
  }, [])
  useEffect(() => {
    dirtyRef.current = dirty
    dirtyRegistry.notify()
  }, [dirty, canSave, session.engineParsed, session.busy])
  // A live refusal overrides only the status a consumer READS; every other
  // field (engineParsed, busy, errorKind, entities...) stays the real
  // session's own, so the reason ladders above never see a phantom refusal.
  const sessionForConsumers = useMemo(() => ({ ...session, actions, ...(refusal ? { status: refusal } : {}) }), [session, actions, refusal])
  const value = useMemo(
    () => ({
      session: sessionForConsumers, inputs, setInput, canSave, armed, setArmed, lastArmedCommand, ortho, setOrtho, osnap, setOsnap,
      snapModes, setSnapMode, snapLimited, setSnapLimited,
      reach, setReach, refuse, highlightedIds, selectGroup, pending, setPending,
    }),
    [sessionForConsumers, inputs, setInput, canSave, armed, setArmed, lastArmedCommand, ortho, setOrtho, osnap, setOsnap, snapModes, setSnapMode, snapLimited, setSnapLimited, reach, setReach, refuse, highlightedIds, selectGroup, pending, setPending],
  )
  return <EngineSessionContext.Provider value={value}>{children}</EngineSessionContext.Provider>
}

/**
 * The engine session, or null when no provider is mounted above. Null is an
 * honest state for a surface that can render without an engine (a flag-off
 * page, a standalone embed); a consumer that NEEDS the engine uses
 * useEngineSessionContext and fails loudly instead.
 */
export function useEngineSessionOptional() {
  return useContext(EngineSessionContext)
}

/** The engine session; throws when no provider is mounted (a wiring bug, never a silent second session). */
export function useEngineSessionContext() {
  const value = useContext(EngineSessionContext)
  if (!value) {
    throw new Error('useEngineSessionContext requires an EngineSessionProvider above it (the ONE engine-session mount)')
  }
  return value
}
