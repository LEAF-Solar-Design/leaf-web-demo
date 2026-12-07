/**
 * The ribbon's engine panels (W4d Slice A/B, re-seated in W4e): File (open a
 * DXF, save as a version), Draw (four primitives), Modify (the six real
 * entity operations the compiled engine already performs), read from the
 * ONE engine session through context.
 *
 * This is a CONSUMER. It constructs no boundary, spawns nothing, and names
 * no worker path (license fence; engineOwnership.test.js counts both shapes).
 * It renders behind ENV_CAD_EDIT at the call site, like every cadedit
 * surface, so a flag-off build folds it away with the provider.
 *
 * W4e SEATING: the ribbon shows one tab's panels at a time (`panels`), the
 * quick-access Open/Save buttons live in the top band (a portal into
 * CockpitTopBand's slot, because only this consumer may read the session),
 * and a tool's operands are PROMPTED FOR on the command line (slice H): a
 * click on Line ARMS the command, the line above the command input reads
 * "LINE  Specify first point:" with the fields, Enter runs it, Esc cancels,
 * a second click on the tool cancels too. A tool with no operands (delete)
 * runs on click, as ERASE does on a picked selection. Where a slot does not
 * exist (unit tests, no cockpit) the prompt renders inline in the band.
 *
 * HONEST GATING, stated so nobody "fixes" it into a lie: the engine edits an
 * IMPORTED DXF only — the console's server-loaded drawing never enters it
 * (engine reach is chipped). So on the console's own drawing these groups
 * are unavailable, and they SAY SO: the panel note and every tool's reason
 * read "no drawing in the browser engine yet" (or, since W4g-1b, what the
 * head opener is doing about it) until a document is open, then name the
 * next thing missing (a selection, a busy engine, a crashed worker). The
 * reference's tools this engine has no operation for (rectangle, copy,
 * mirror, ...) are present, disabled, with "not in the browser engine yet".
 */
import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { isCompositionKey } from '../lib/keyComposition.js'

import { RibbonCluster, RibbonTool, RibbonWidget } from '../site/DraftingRibbon.jsx'
import { QuickButton, QUICK_FILE_SLOT_ID } from '../site/CockpitTopBand.jsx'

import { DEFERRED_REASONS, DRAW_REASONS, MODIFY_REASONS, PROPERTY_REASONS, byId, clipboardReason, drawReason, forGroup as registeredForGroup, modifyOpReason, modifyReason, propertyReason, propertyControlReason, ribbonTool } from '../lib/actionRegistry.js'

import { ACI_NAMES, LINEWEIGHT_VALUES, SESSION_ERROR, admissibleBlockName, admissibleServerName, buildCreatePayload, buildEditPayload, buildSelectionEditPayload, cadMessage, formatLineweight, readNumber } from './engineSession.js'
import { PENDING_INPUT_KEY, PENDING_WORD, REACH_STATE, useEngineSessionContext } from './EngineSessionProvider.jsx'
import { PROMPTS, humanizeRefusal } from './promptKeys.js'
import { isPointExpression } from './pointExpression.js'
import { parseDimension } from './numericExpression.js'
import { resolvePromptInputs } from './promptInputs.js'
import ObjectSnapMenu from './ObjectSnapMenu.jsx'
import { availabilityEnv, notYetAvailable } from '../site/studioAvailability.js'
import ScriptPanel from './ScriptPanel.jsx'

// W4f-6: the store's own number reading (a field the store would take as a
// number), so the outline and the sentence agree; W4f-9 made that reading
// strict ("10abc" is outlined, not read as 10).
const readsAsNumber = (raw) => readNumber(raw) !== null

// S26: a dimension field (mode 'decimal' or 'decimal-default') takes typed
// units and @ arithmetic beside the point grammar. "@" then +, -, * or / with
// no ',' or '<' is arithmetic on the field's own value; every other '@' form,
// and any pair or polar text, stays a point expression and reaches
// promptInputs.js unchanged.
const DIMENSION_MODES = new Set(['decimal', 'decimal-default'])
const DRAWING_UNITS = new Set(['mm', 'cm', 'm', 'in', 'ft'])
// Angles, ratios and factors take arithmetic but never a length unit.
const UNITLESS_KEYS = new Set(['a0', 'a1', 'rot', 'deg', 'totalDeg', 'ratio', 'factor', 'sx', 'sy'])
const ARITHMETIC = /^\s*@\s*[-+*/]/
// Pixels of horizontal label drag per step.
export const SCRUB_PX = 4
const isDimensionArithmetic = (raw) => typeof raw === 'string' && ARITHMETIC.test(raw) && !/[,<]/.test(raw)

/** The drawing's length unit when the engine session names one, else null (unknown). */
export function drawingUnitOf(session) {
  const unit = session?.drawingUnit ?? session?.entities?.drawingUnit
  return typeof unit === 'string' && DRAWING_UNITS.has(unit) ? unit : null
}

/**
 * One dimension field's raw text judged by parseDimension: `{ value }` (the
 * canonical number as a string) or `{ reason }`, or null when the text is not
 * this grammar's to judge (empty, a plain number the store already reads, a
 * point expression, or a word with no digit, which keeps the store's own
 * sentence). `current` is the field's value before this edit, the operand of
 * @ arithmetic. With no drawing unit (or a unitless field) the text must mean
 * the same number in any unit, so a typed unit is refused, never guessed.
 * Bounded: at most two parses of at most 64 characters.
 */
export function evaluateDimension(raw, { current, unit = null, unitless = false } = {}) {
  if (typeof raw !== 'string' || !raw.trim() || readNumber(raw) !== null) return null
  const arithmetic = isDimensionArithmetic(raw)
  if (!arithmetic && (isPointExpression(raw) || !/\d/.test(raw))) return null
  const base = readNumber(current)
  const options = base === null ? {} : { current: base }
  if (unit && !unitless) {
    const result = parseDimension(raw, { ...options, unit })
    return result.ok ? { value: result.canonical } : { reason: result.reason }
  }
  const asMm = parseDimension(raw, { ...options, unit: 'mm' })
  if (!asMm.ok) return { reason: asMm.reason }
  const asIn = parseDimension(raw, { ...options, unit: 'in' })
  if (!asIn.ok || asIn.value !== asMm.value) {
    return { reason: unitless
      ? 'A length unit does not apply here; type a plain number or @ arithmetic.'
      : 'The drawing unit is unknown, so a typed unit cannot be converted; type a plain number.' }
  }
  return { value: asMm.canonical }
}

// An arrow step or a scrub lands on a decimal without float noise.
const stepValue = (v) => {
  const r = Math.round(v * 1e6) / 1e6
  return String(Object.is(r, -0) ? 0 : r)
}

// The bar-dock's slot the prompt portals into, and the prompt's own id (the
// armed tool's aria-controls target).
export const PROMPT_SLOT_ID = 'cockpit-prompt-slot'
export const PROMPT_ID = 'cockpit-prompt'

// S1 (Apply boundary): where an Escape cancels a staged property change (the
// Properties cluster, its slot, the strip), the strip's own marker, and the
// widget id each staged op's combo carries.
const PENDING_STRIP_SELECTOR = '[data-property-apply-strip]'
const PENDING_ESC_SCOPE = `#cockpit-properties-slot, [data-group="properties"], ${PENDING_STRIP_SELECTOR}`
const PENDING_WIDGET_ID = Object.freeze({ setColor: 'prop-color', setLinetype: 'prop-linetype', setLineweight: 'prop-lineweight' })

function pendingWidgetSelect(op) {
  if (typeof document === 'undefined' || !PENDING_WIDGET_ID[op]) return null
  return document.querySelector(`#cockpit-properties-slot [data-widget="${PENDING_WIDGET_ID[op]}"] select`)
}

// Studio's words for an entity: its kind and its handle, as the selection
// readout names it.
const entityLabel = (entity) => `${entity.type || 'entity'} handle ${entity.handle || entity.id}`

export function armedToolElement(group, op) {
  if (typeof document === 'undefined') return null
  const exact = document.querySelector(`.drafting-ribbon [data-tool="${group}:${op}"]`)
  if (exact) return exact
  const matches = document.querySelectorAll(`.drafting-ribbon [data-tool$=":${op}"]`)
  return matches.length === 1 ? matches[0] : null
}

// W4g-7b-03c-f: the four Modify ops seated in the Properties panel (the
// registry's own `panel === 'properties'` records), the armed prompt's cue
// to read the property ladder instead of the full Modify one.
const PROPERTY_OPS = new Set(registeredForGroup('modify').filter((a) => a.panel === 'properties').map((a) => a.op))

// S27: a layer that leaves focus on the button that opened it claims Esc
// through the one owner stack (useEscapeOwner.js), which also yields to a
// visible [data-escape-owner] layer it does not hold; the guided tour is a
// dialog but deliberately does not claim Esc.

// The Draw and Modify vocabulary and their reason ladders moved to the action
// registry with slice 10a (one record behind the ribbon, the engine ops, the
// slash picker and the key ladder). Re-exported unchanged: every importer and
// every pinned assertion in engineSessionProvider.test.jsx reads the same
// frozen objects and the same pure functions it always did. SAVE_REASONS stays
// here — the File panel's save is not an action record (see the registry's
// header for what is deliberately absent).
export { DRAW_REASONS, MODIFY_REASONS, drawReason, modifyReason, historyStepReason } from '../lib/actionRegistry.js'

export const SAVE_REASONS = Object.freeze({
  noDocument: 'Open a drawing first.',
  nothingEdited: 'Make a change first.',
  noTarget: 'Download the drawing to keep your changes.',
  busy: 'Wait for the current change to finish.',
})

const NOT_IN_ENGINE = 'not in the browser engine yet'

// W4d Slice B: the Draw group. Each button creates ONE primitive from the
// numeric operands (no canvas rubber-banding in this slice; that is a later
// interaction wave). The engine validates again and refuses with a typed
// reason; the selection lands on what was just drawn. The four ops are
// registry records now (`forGroup('draw')`), not a literal table here.
// W4g-4b: the reference's small Draw column is engine-backed now (RECTANG,
// ELLIPSE, POINT are registry records); nothing in the Draw panel is a
// placeholder any more.
const DRAW_OFF = Object.freeze([])

// The entity operations the compiled engine performs are registry records
// too (`forGroup('modify')`): the six original ones, COPY, MIRROR, ROTATE,
// SCALE and EXPLODE (W4g-4), OFFSET (W4g-5a), ARRAY's two forms (W4g-5b)
// and the intersection verbs TRIM, EXTEND, FILLET and CHAMFER (W4g-6).
// Nothing in the reference's Modify panel is a placeholder any more.
// Annotation's TEXT, dimensions and MLEADER are real registry records (W4g-7c-3c);
// Create Block is real too (W4g-7c-2c), so no engine panel keeps a placeholder here.
const ANNOTATION_OFF = Object.freeze([])
// The datalist id the INSERT name field's `list` attribute points at.
const BLOCK_CATALOGUE_ID = 'cockpit-block-catalogue'

// Shared with the provider so arming resets inputs from this exact grammar.
export { PROMPTS, promptKeys } from './promptKeys.js'

/** Why "save as a version" is unavailable right now, or '' when it is live. */
export function saveReason(session, canSave) {
  if (!session || !session.engineParsed) return SAVE_REASONS.noDocument
  if (!session.savedBytes) return SAVE_REASONS.nothingEdited
  if (session.busy) return SAVE_REASONS.busy
  if (canSave && session.dirty === false) return 'All changes are saved.'
  return ''
}

// A DOM slot by id, resolved after mount (the band and the bar-dock render
// before the card in App's tree, so the node exists by then); null when the
// cockpit is not mounted, which makes the caller render inline.
function useSlot(id) {
  const [node, setNode] = useState(null)
  // No dependency list on purpose. A slot that lives inside the tab-switched
  // cluster list (the Clipboard seat, W4g-5c) is unmounted and re-created as
  // a NEW node on every switch away from its tab and back, and a lookup
  // keyed on the id alone kept portaling into the detached original: the
  // panel rendered empty after the first tab switch and the proof's copy
  // click found nothing to click. Resolving after every render and bailing
  // out on the same node costs one getElementById per render and no extra
  // commit; the band and prompt slots are stable nodes and behave as before.
  useEffect(() => {
    if (typeof document === 'undefined') return undefined
    const found = document.getElementById(id) || null
    setNode((prev) => (prev === found ? prev : found))
    return undefined
  })
  return node
}

const offTool = ({ id, label, icon, reason = NOT_IN_ENGINE }, size = 'small') => ({
  id, label, text: label, icon, size, title: label, disabled: true, reason, onClick: () => {},
})

// The authoring demo profile's two File locks (studioAvailability.js rows
// profile.cad.open-dxf and profile.cad.save-version). A reasons map, so the
// honesty ladder reads each sentence; keep every value identical to its row's
// disclaimer. Whether the lock applies stays the manifest's answer.
const PROFILE_LOCK_REASONS = Object.freeze({
  openDxf: 'Coming soon: opening your own DXF drawing in the demo.',
  saveVersion: 'Coming soon: saving your edits as a new version of the drawing.',
})

// The one reason the download tool is ever disabled for. A reasons map, so the honesty ladder reads it.
const PROJECT_DXF_DOWNLOAD_REASONS = Object.freeze({
  unsaved: 'Save your edits as a version first, then download the saved version.',
})

// Characters a file name cannot carry. A string and a loop, not a regular expression: the honesty
// ladder's scanner masks quoted strings but not regular expression literals, so a quote inside a
// regex character class would read as the start of a string and unbalance its brace count.
const UNSAFE_FILENAME_CHARS = '\\/:*?"<>|'

function safeFilenameText(text) {
  let out = ''
  let previousWasUnsafe = false
  for (const ch of text) {
    const unsafe = ch.charCodeAt(0) < 32 || UNSAFE_FILENAME_CHARS.includes(ch)
    if (!unsafe) out += ch
    else if (!previousWasUnsafe) out += '_'
    previousWasUnsafe = unsafe
  }
  return out
}

// The file name for a downloaded project drawing: the document's own name with a .dxf extension.
export function projectDxfFilename(documentId) {
  const base = typeof documentId === 'string' ? safeFilenameText(documentId.trim()) : ''
  if (!base) return 'project.dxf'
  return base.toLowerCase().endsWith('.dxf') ? base : `${base}.dxf`
}

// projectDownload, when a project's saved version is open: { key, versionId, read(versionId) } where
// key names the project scope and version and read is the project editor's verified readVersion.
export default function EngineRibbonClusters({ importOpen = false, onToggleImport, panels = ['draw', 'modify'], projectDownload = null }) {
  const { session, inputs, setInput, canSave, armed, setArmed, ortho, setOrtho, osnap, setOsnap, snapModes, setSnapMode, snapLimited, reach, selectGroup, refuse, pending = null, setPending } = useEngineSessionContext()
  const held = reach?.state === REACH_STATE.HELD ? reach.sentence : ''
  // Keep the registry's ordinary ladders (including moved-head STALE) intact.
  // A held document retains its parsed data for Save, but offers no edits.
  const forGroup = (group) => registeredForGroup(group).map((action) => held
    ? { ...action, when: () => held, title: () => held, run: () => refuse(held) }
    : action)
  // The Modify panel's note is the reason every tool in it shares. With several
  // objects selected only the document rungs are shared: each tool states its own
  // multi-selection rule (modifyOpReason), so the panel never says "select one".
  const modify = held || ((session?.selectedIds?.length ?? 0) > 1 ? drawReason(session, reach) : modifyReason(session, reach))
  // W4g-7b-03c-f: the Properties panel's own ladder, which waives the
  // INSERT-reference rung `modify` still refuses (a property is not
  // geometry; see actionRegistry.js's propertyReason).
  const property = held || propertyReason(session, reach)
  const draw = held || drawReason(session, reach)
  const save = saveReason(session, canSave)
  // The authoring demo profile (read once per mount): Open DXF would make tools
  // read a different drawing than the one shown, and Save version would
  // overwrite the shared default drawing. Both null outside the profile.
  const [profileLocks] = useState(() => {
    const env = availabilityEnv()
    return {
      openDxf: notYetAvailable('profile.cad.open-dxf', env) !== null,
      saveVersion: notYetAvailable('profile.cad.save-version', env) !== null,
    }
  })
  const [downloading, setDownloading] = useState(false)
  const projectDownloadRef = useRef(projectDownload)
  projectDownloadRef.current = projectDownload
  const downloadBlocked = !!projectDownload && session?.dirty === true
  const downloadSavedVersion = async () => {
    const started = projectDownloadRef.current
    if (!started || downloading || session?.dirty === true) return
    setDownloading(true)
    try {
      const result = await started.read(started.versionId)
      if (projectDownloadRef.current?.key !== started.key) {
        refuse(cadMessage('The project drawing changed. Open the version and try again.'))
        return
      }
      let url
      let link
      try {
        url = URL.createObjectURL(new Blob([result.bytes], { type: 'application/dxf' }))
        link = document.createElement('a')
        link.href = url
        link.download = projectDxfFilename(result.documentId)
        document.body.appendChild(link)
        link.click()
      } finally {
        link?.remove()
        if (url) setTimeout(() => URL.revokeObjectURL(url), 0)
      }
    } catch (error) {
      refuse(cadMessage(error?.message || 'The drawing could not be downloaded. Try again.'))
    } finally {
      setDownloading(false)
    }
  }
  const { applyEdit, create, copyToClipboard, pasteFromClipboard } = session.actions
  const pendingRef = useRef(pending)
  const refocusOpRef = useRef(null)
  const cancellingPropertyRef = useRef(false)
  pendingRef.current = pending
  const quickSlot = useSlot(QUICK_FILE_SLOT_ID)
  const promptSlot = useSlot(PROMPT_SLOT_ID)
  // W4g-5c: the reference puts Clipboard LAST, and the ribbon renders these
  // engine children BEFORE App's cluster list, so a cluster rendered here
  // would sit third and push the row (it did: the prompt seat moved 148px).
  // App renders the panel at the end and this fills it with the real tools.
  const clipboardSlot = useSlot('cockpit-clipboard-slot')
  // W4g-7a: the View tab's Script seat, an App cluster the panel portals into.
  const scriptSlot = useSlot('cockpit-script-slot')
  // W4g-4b: the reference's Properties panel sits after Layers and Block;
  // App renders it there (its ByLayer fields still honest placeholders) with
  // a slot the real Match tool is portaled into, the Clipboard idiom.
  const propertiesSlot = useSlot('cockpit-properties-slot')
  const groupsSlot = useSlot('cockpit-groups-slot')
  const solarPanelsSlot = useSlot('cockpit-solar-panels-slot')
  const show = new Set(Array.isArray(panels) ? panels : [])

  // The armed command (provider state, so it outlives the ribbon's tab
  // remounts). A second click on the armed tool cancels it: a toggle, like
  // the import pane's button. The prompt takes the group's own reason
  // ladder: "select an entity" keeps the FIELDS live (type the operands,
  // pick an entity, run) and gates only Run; busy / no document / crashed
  // disable fields and Run alike, with the sentence. (kimi, #965 review:
  // the first cut disabled the fields for every reason, against this
  // comment; engineSessionProvider.test pins the split.)
  const armedOp = armed ? armed.op : ''
  const [commandState, setCommandState] = useState(null)
  useEffect(() => {
    const onArmed = (event) => {
      setCommandState(event.detail)
    }
    window.addEventListener('cockpit:armed', onArmed)
    window.dispatchEvent(new CustomEvent('cockpit:armed-request'))
    return () => window.removeEventListener('cockpit:armed', onArmed)
  }, [])
  const armedGroup = armed ? armed.group : ''
  const prompt = armedOp ? PROMPTS[armedOp] : null
  // W4g-7b-04c-8: every prompt field shares the provider's bounds and arm reset.
  const promptInputs = inputs
  const setPromptInput = setInput
  // W4g-5c: a clipboard arm (PASTE, typed or clicked) reads the clipboard
  // ladder, so the prompt says "nothing on the clipboard yet" with Run held
  // exactly as the ribbon button is held, rather than a live Run that the
  // store then refuses.
  const promptReason = held || (armedGroup === 'draw' || armedGroup === 'groups'
    ? draw
    : armedGroup === 'modify'
      ? (PROPERTY_OPS.has(armedOp) ? property : modifyOpReason(armedOp, session, reach))
      : armedGroup === 'clipboard' ? clipboardReason(session, reach) : '')
  const promptOff = !!promptReason
  const fieldsOff = promptOff && promptReason !== MODIFY_REASONS.noSelection
  // W4f-6: live validation. The store's own payload builders judge the
  // operands as they are typed, with the same sentence a run would refuse
  // with, so Run lights only when the command would go through and the
  // drafter never learns of a bad operand from a refused run. Only while
  // the group itself is live (its reason ladder comes first); the store
  // judges again when the command runs.
  // A numeric operand not yet given (an empty field: the next point of a
  // chained LINE, a cleared radius) is a step still waiting, not a mistake:
  // Run waits quietly with that step's ask as its title, no sentence, no
  // outline, as the reference's prompt simply keeps asking.
  // W4f-8: a point step's FIRST field may hold the command line's point
  // grammar ("x,y", "@dx,dy", "dist<angle", "@dist<angle") instead of a
  // number. It resolves against the step's anchor (the previous point: the
  // chain point for a first point, the first point for a next point, the
  // origin for a displacement) into both fields' EFFECTIVE values, which is
  // what validation and the run read; the typed text stays in the field
  // until the run commits the numbers, so the record and the chain carry
  // plain numbers, as a pick would. A step is a point step when it asks for
  // exactly two decimal operands.
  // W4g-7a: the resolution lives in promptInputs.js, shared with the script
  // runner, so a script line and a typed prompt read the same numbers.
  // S26: a dimension field's typed units and @ arithmetic resolve to their
  // number BEFORE the point grammar and the store judge the inputs, so Run
  // lights for "12 ft" or "@+2" while the field still shows what was typed.
  // `dimensionBaseRef` holds each field's value from before the current edit
  // (the @ operand), recorded on its first keystroke and dropped once a
  // commit stores a number. A refusal is shown once the field is committed
  // (Enter, blur) and cleared by the next keystroke.
  const drawingUnit = drawingUnitOf(session)
  const dimensionBaseRef = useRef({})
  const [refusedDimensions, setRefusedDimensions] = useState(() => new Set())
  const dimension = {}
  let typedInputs = promptInputs
  for (const step of prompt?.steps || []) {
    for (const [key, label, mode = 'decimal'] of step.fields) {
      if (!DIMENSION_MODES.has(mode) || dimension[key]) continue
      const result = evaluateDimension(promptInputs[key], { current: dimensionBaseRef.current[key], unit: drawingUnit, unitless: UNITLESS_KEYS.has(key) })
      if (!result) continue
      dimension[key] = { ...result, label }
      if (result.value !== undefined) {
        if (typedInputs === promptInputs) typedInputs = { ...promptInputs }
        typedInputs[key] = result.value
      }
    }
  }
  const refusedKey = Object.keys(dimension).find((key) => dimension[key].reason && refusedDimensions.has(key))
  const dimensionRefusal = refusedKey ? `${prompt.verb} refused: ${dimension[refusedKey].label}: ${dimension[refusedKey].reason}` : ''
  const resolvedInputs = armedOp === 'group'
    ? { ...typedInputs, members: [...new Set([...(session.selectedIds || []), ...String(typedInputs.members || '').split(/\s+/)].filter(Boolean))].join(' ') }
    : typedInputs
  const { effective, expressionRefusal, failedExpression, waitingStep, pointSteps } = resolvePromptInputs(prompt, resolvedInputs, armed && armed.from ? armed.from : null)
  const gatheringMembers = (armedOp === 'group' && !inputs.groupName || armedOp === 'createBlock') && !inputs.membersDone
  const liveRefusal = prompt && !promptReason && !gatheringMembers
    ? (dimensionRefusal || (waitingStep ? '' : (expressionRefusal || (armedGroup === 'draw'
      ? buildCreatePayload(armedOp, effective, session.entities.blocks, session.entities.dimstyles, session, session.entities.mlstyles)
      : session.selectedIds?.length > 1 && armedOp !== 'group' && armedOp !== 'ungroup'
        ? buildSelectionEditPayload(armedOp, session.selectedIds, effective, session.entities)
        : buildEditPayload(armedOp, session.selectedId, armedOp === 'group'
          ? { ...effective, members: [...new Set([...(session.selectedIds || []), ...String(effective.members || '').split(/\s+/)].filter(Boolean))] }
          : effective, session.entities.linetypes, session.entities)).refusal || '')))
    : ''
  const runOff = promptOff || !!liveRefusal || (!!waitingStep && !gatheringMembers)
  const runReason = held || humanizeRefusal(promptReason || (liveRefusal ? cadMessage(liveRefusal) : ''), prompt)
  const runHold = runReason || (waitingStep ? waitingStep.ask : '')
  const toggleArmed = (group, op) => setArmed(armedOp === op ? null : { group, op }, { rearm: true })
  // The one context the Draw and Modify records read: the session their reason
  // ladders judge, and the single activation handler they name. Arming vs.
  // running is the CONSUMER's decision (a tool with operands opens the command
  // prompt; one without runs on click), which is why the record hands the op
  // back rather than dispatching itself.
  const engineCtx = {
    session,
    // W4g-1b: the reach state, so a record's reason says what the panel
    // note says while the console's own drawing is opening (or failed to).
    reach,
    onActivate: (group, op) => {
      if (held) { refuse(held); return }
      if (PROMPTS[op]) { toggleArmed(group, op); return }
      if (group === 'draw') create(op, inputs)
      // W4g-5c: CUT and COPY touch no engine op at all, so they are neither
      // a create nor an edit; PASTE arms its base-point prompt above.
      else if (op === 'copyClip' || op === 'cutClip') copyToClipboard(op === 'cutClip')
      else applyEdit(op, inputs)
    },
  }
  // W4f-3: LINE chains. A run remembers where the segment ends; once the
  // engine has drawn it, that end becomes the next segment's first point.
  const chainRef = useRef(null)
  const submissionRef = useRef(null)
  useEffect(() => {
    if (submissionRef.current?.armed !== armed || !session.busy) {
      submissionRef.current = null
    } else if (submissionRef.current) {
      submissionRef.current.confirmed = true
    }
  }, [armed, session.status, session.busy])
  const run = () => {
    if (!prompt || runOff) return
    if (gatheringMembers) {
      setInput('membersDone', 'true')
      promptRef.current?.querySelector(armedOp === 'createBlock' ? '[aria-label="ribbon x"]' : '[aria-label="ribbon group name"]')?.focus()
      return
    }
    // Commit resolved expressions as numbers before the engine sees them:
    // the fields, the record and the chain all carry what was drawn.
    for (const key of Object.keys(dimension)) {
      if (dimension[key].value === undefined) continue
      setInput(key, dimension[key].value)
      delete dimensionBaseRef.current[key]
    }
    for (const step of pointSteps) {
      const [[kx], [ky]] = step.fields
      if (isPointExpression(inputs[kx])) { setInput(kx, effective[kx]); setInput(ky, effective[ky]) }
    }
    chainRef.current = armedOp === 'createLine' ? { x: effective.x2, y: effective.y2 } : null
    submissionRef.current = { armed, confirmed: false }
    if (armedGroup === 'draw') create(armedOp, effective)
    else if (armedOp === 'pasteClip') pasteFromClipboard(effective)
    else applyEdit(armedOp, effective)
  }
  const runRef = useRef(null)
  runRef.current = { armed, run }
  useEffect(() => {
    const onRun = (event) => {
      if (event.detail?.armed === runRef.current.armed) runRef.current.run()
    }
    window.addEventListener('cockpit:run', onRun)
    return () => window.removeEventListener('cockpit:run', onRun)
  }, [])
  const cancel = () => {
    setArmed(null)
    if (armed) {
      const verb = PROMPTS[armed.op]?.verb || 'Command'
      refuse(session.busy
        ? submissionRef.current?.armed === armed && submissionRef.current.confirmed
          ? `${verb} prompt closed; the edit already sent will still finish.`
          : `${verb} cancelled; nothing was sent, and the current engine step will still finish.`
        : `${verb} cancelled.`)
    }
    submissionRef.current = null
    // Focus returns to the tool that armed the command, where the pointer
    // or Tab was before the prompt took it.
    if (armed) armedToolElement(armed.group, armed.op)?.focus()
  }
  const promptRef = useRef(null)
  const focusPrompt = (fallback) => {
    const detail = { handled: false }
    window.dispatchEvent(new CustomEvent('cockpit:focus-step', { detail }))
    // Standalone ribbon consumers have no command-bar cursor.
    if (!detail.handled) promptRef.current?.querySelector(fallback)?.focus()
  }
  const blockArm = armedOp === 'createBlock' ? armed : null
  useEffect(() => {
    // A new command starts every dimension field's edit afresh.
    dimensionBaseRef.current = {}
    setRefusedDimensions((prev) => (prev.size ? new Set() : prev))
  }, [armedOp])
  useEffect(() => {
    // Arming puts the caret in the first field the way the reference's
    // command line takes typing the moment a command starts.
    chainRef.current = null
    if (!armedOp) return undefined
    focusPrompt(armedOp === 'group' || armedOp === 'createBlock' ? '[aria-label="ribbon members"]' : 'input:not([disabled])')
    return undefined
  }, [armedOp, blockArm])
  useEffect(() => {
    // W4f-2: a run makes the engine busy, which disables Run and the fields,
    // and the browser drops focus to the body. When the engine answers, the
    // caret comes back to the prompt so the next command (or Esc) is one
    // keystroke away. Only when nothing else took the focus in between (the
    // Command bar, a ribbon tool): those keep it.
    if (refocusOpRef.current || !armedOp || session.busy || typeof document === 'undefined') return undefined
    // W4f-3: LINE chains, as the reference's LINE keeps asking "Specify next
    // point:" until Esc. After a segment is drawn its end becomes the next
    // segment's first point (the fields and the picker's rubber band alike,
    // through the armed command's chain point) and the caret waits in the
    // next-point field. A refused edit chains nothing.
    const chain = chainRef.current
    chainRef.current = null
    let nextField = armedOp === 'group' || armedOp === 'createBlock' ? '[aria-label="ribbon members"]' : 'input:not([disabled])'
    if (chain && armedOp === 'createLine' && session.errorKind === null) {
      const x = Number.parseFloat(chain.x)
      const y = Number.parseFloat(chain.y)
      if (Number.isFinite(x) && Number.isFinite(y)) {
        setInput('x', chain.x)
        setInput('y', chain.y)
        // The next point is not given yet: empty fields, so the prompt keeps
        // asking "Specify next point:" instead of calling the leftover end a
        // degenerate line (W4f-6 live validation).
        setInput('x2', '')
        setInput('y2', '')
        setArmed({ group: 'draw', op: 'createLine', from: [x, y] })
        nextField = '[aria-label="ribbon x2"]:not([disabled])'
      }
    }
    const active = document.activeElement
    if (active && active !== document.body && !promptRef.current?.contains(active)) return undefined
    focusPrompt(nextField)
    return undefined
  }, [armedOp, session.busy])
  const cancelRef = useRef(cancel)
  cancelRef.current = cancel
  // W4f-2: Esc cancels the armed command from ANYWHERE, as the reference's
  // command line drops a command on Esc wherever the pointer is (the drawing,
  // a ribbon tool, the body after a run, the prompt's own fields). S27: it is
  // the command layer of the one owner stack, so a menu, sheet, drawer, the
  // version history or a staged property change above it closes first, and
  // App's window-level Esc rung never also fires for the same key. Esc inside
  // a text field OUTSIDE the prompt keeps that field's own meaning (the
  // Command bar clears itself), and a dialog the stack does not hold (a drawer
  // layer that parks focus on its own button) keeps its own Esc.
  const armedOwnsEscape = useCallback((event) => {
    const target = event?.target
    if (target instanceof Node && promptRef.current?.contains(target)) return true
    // S1: while a property change is staged, an Esc in the Properties
    // cluster or its strip cancels that change, not the armed command.
    if (pendingRef.current && target instanceof Element && target.closest(PENDING_ESC_SCOPE)) return false
    if (target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return false
    return !(target instanceof Element && target.closest('[role="dialog"], [aria-modal="true"], dialog, .drawer-layer'))
  }, [])
  useEscapeOwner('armed-command', !!armedOp, () => cancelRef.current(), { layer: 'command', when: armedOwnsEscape })
  const onPromptKeyDown = (event) => {
    if (isCompositionKey(event)) return
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent?.isComposing) {
      // Enter on Run or Cancel keeps the button's own activation (one
      // click, one action); the row's Enter is for the fields only. Without
      // this the row swallowed the keydown and ran the command the operator
      // was cancelling (kimi, #965).
      if (event.target instanceof HTMLButtonElement) return
      event.preventDefault()
      if (armedOp === 'createBlock' && inputs.membersDone && !waitingStep && !inputs.name) {
        promptRef.current?.querySelector('[aria-label="ribbon block name"]')?.focus()
        return
      }
      run()
    }
    // Esc in the prompt is the armed-command owner's (above): one handler,
    // and it never also climbs to App's window-level Esc rung.
  }
  // The armed tool exposes the prompt it opened; only a tool this table
  // knows can be expanded, so an out-of-contract op never leaves a dangling
  // aria-controls on a button.
  const armedAttrs = (op) => (PROMPTS[op]
    ? { expanded: prompt !== null && armedOp === op, controls: prompt !== null && armedOp === op ? PROMPT_ID : undefined }
    : {})

  // W4g-7b-03c: the Properties panel's three combos. S1 (Apply boundary): a
  // pick no longer runs at once; it STAGES one change on the selected entity
  // and the strip under the cluster applies or cancels it. "index..."
  // is the one value that still needs typed input (1..255), so it arms the
  // COLOR word's own prompt instead of guessing a number. buildEditPayload's
  // parseAci/parseLinetype/parseLineweight are the same validators the typed
  // words and MATCHPROP already go through, so a bad pick refuses the same
  // sentence a bad typed value would.
  const selectedEntity = (session.entities || []).find((entity) => entity.id === session.selectedId) || null
  // W4g-7b-03c-g F4 (declared residual, unchanged): this is the browser's
  // LTYPE table, the drafter's own drawing. The server admits only names an
  // entity already uses plus the three standard names (mutation_plan.py
  // ~56-84); a save the server refuses for a name off that list surfaces its
  // sentence unchanged. The select still offers the full table (honest about
  // what is IN the drawing); the title says what the server accepts.
  const linetypeCatalogue = Array.isArray(session.entities?.linetypes) && session.entities.linetypes.length
    ? session.entities.linetypes
    : ['ByLayer', 'ByBlock', 'Continuous']
  const LINETYPE_TITLE = session.entities?.linetypesTruncated === true
    ? "first 200 of the drawing's linetypes; type another name with LT"
    : 'Linetype (this drawing\'s table; a save may still be refused for a name the server does not yet admit)'
  // W4g-7b-03c-g F8/F9: a head value outside the offered options (an ACI in
  // 8..255, a lineweight off the standard mm grid) must still be its OWN
  // option, or the select's `value` matches no `<option>` and the browser
  // shows the first option selected instead — ByLayer becomes unreachable
  // from there, since picking the option that is already (visually) selected
  // fires no change. Every combo's option list gets the current value added
  // when it is not already one of the standard choices.
  const withCurrentOption = (options, current) => (options.includes(current) ? options : [...options, current])
  // W4g-7b-03c-h D2: a true-coloured entity's current value is its own
  // `rgb(r,g,b)` string (formatColor's own reading, no space) — no standard
  // option carries it, so withCurrentOption below adds it as the SELECTED
  // option and every standard option, the nearest index's own name
  // included, becomes a real change that posts setColor and clears the 420.
  // S1: one entity's three readings, keyed by the op that sets each. The
  // combos read the SELECTED entity, or, while a change is staged, the staged
  // TARGET (the strip names it; the live selection may have moved on).
  const actualValues = (entity) => {
    const trueColor = entity && Array.isArray(entity.trueColor) && entity.trueColor.length === 3
      ? entity.trueColor
      : null
    return {
      setColor: !entity ? 'ByLayer'
        : trueColor ? `rgb(${trueColor[0]},${trueColor[1]},${trueColor[2]})`
          : entity.aci === 256 ? 'ByLayer'
            : entity.aci === 0 ? 'ByBlock'
              : ACI_NAMES[entity.aci] || `index ${entity.aci}`,
      setLinetype: !entity ? 'ByLayer'
        : linetypeCatalogue.find((name) => name.toLowerCase() === String(entity.linetype ?? 'ByLayer').toLowerCase())
          || entity.linetype || 'ByLayer',
      setLineweight: !entity ? 'ByLayer' : formatLineweight(Number.isFinite(entity.lineweight) ? entity.lineweight : -1),
    }
  }
  const pendingTarget = pending ? (session.entities || []).find((entity) => entity.id === pending.targetId) || null : null
  const actual = actualValues(pending ? pendingTarget : selectedEntity)
  const colorValue = pending?.op === 'setColor' ? pending.value : actual.setColor
  const linetypeValue = pending?.op === 'setLinetype' ? pending.value : actual.setLinetype
  const lineweightValue = pending?.op === 'setLineweight' ? pending.value : actual.setLineweight
  // Apply is judged against the staged TARGET plus the engine's own state
  // (crashed, no document, busy, which a save in flight also sets), never the
  // live selection's ladder: the target was chosen when the change was staged.
  const applyRung = !pending ? '' : held ? 'held'
    : session.errorKind === SESSION_ERROR.CRASHED ? 'crashed'
      : !session.engineParsed ? 'noDocument'
        : session.busy ? 'busy'
          : !pendingTarget ? 'noSelection' : ''
  const applyHold = held || (applyRung ? MODIFY_REASONS[applyRung] : '')
  // The staged combo stays live (another value replaces the staged one); the
  // other two wait with the pendingChange sentence. No staged change: the
  // property ladder, exactly as before.
  const widgetOff = (op) => (pending ? (pending.op === op ? !!applyRung : true) : !!property)
  const widgetReason = (op) => (pending
    ? (pending.op === op ? (applyRung ? PROPERTY_REASONS[applyRung] || applyHold : '') : PROPERTY_REASONS.pendingChange)
    : propertyControl)
  // A pick STAGES the change on the entity selected now; only Apply posts it.
  // Picking again in the same combo replaces the value and keeps the target;
  // picking the target's own current value drops the staged change.
  // Blur commits follow those same rules: the select shows the walked value,
  // so Apply applies what the user sees, and Cancel then discards it.
  const stageFocusRef = useRef(null)
  const stageProperty = (op, value) => {
    if (held) return
    if (cancellingPropertyRef.current) return
    if (pending && pending.op !== op) return
    const entity = pending ? pendingTarget : (property ? null : selectedEntity)
    if (!entity) return
    if (value === actualValues(entity)[op]) {
      if (pending) setPending?.(null)
      return
    }
    stageFocusRef.current = op
    setPending?.({ op, value, targetId: entity.id, label: entityLabel(entity) })
  }
  // W4g-7b-03c-g F5: `disabled` already follows the whole ladder (noDocument
  // / crashed / busy / readOnlyKind / noSelection); the displayed sentence
  // must be the SAME rung, not a hardcoded noSelection that lies on every
  // other one. The honesty-ladder gate (check_honesty_ladder.mjs) can only
  // verify a plain string or a literal REASONS.key; a per-rung sentence is a
  // computed value, same class as the Draw/Modify/Clipboard/Annotation/
  // Properties/Block clusters' own `reason = action.when(engineCtx)` above,
  // and like them counts as one more unverifiable-but-budgeted expression.
  const propertyControl = held || propertyControlReason(session, reach)
  const propertyWidgets = [
    {
      id: 'prop-color', label: 'Color', value: colorValue,
      options: withCurrentOption(withCurrentOption(['ByLayer', 'ByBlock', ...Object.values(ACI_NAMES), 'index...'], actual.setColor), colorValue),
      disabled: widgetOff('setColor'), reason: widgetReason('setColor'),
      onChange: (value) => {
        if (cancellingPropertyRef.current) return
        if (value === 'index...') {
          // A staged change must survive every commit path, including blur
          // before an Apply/Cancel click, without arming or toggling a prompt.
          if (!pending) toggleArmed('modify', 'setColor')
        }
        else stageProperty('setColor', value)
      },
    },
    {
      id: 'prop-linetype', label: 'Linetype', value: linetypeValue, title: LINETYPE_TITLE,
      options: withCurrentOption(withCurrentOption(linetypeCatalogue, actual.setLinetype), linetypeValue),
      disabled: widgetOff('setLinetype'), reason: widgetReason('setLinetype'),
      onChange: (value) => stageProperty('setLinetype', value),
    },
    {
      id: 'prop-lineweight', label: 'Lineweight', value: lineweightValue,
      options: withCurrentOption(withCurrentOption(['ByLayer', 'ByBlock', 'Default', ...LINEWEIGHT_VALUES.map(formatLineweight)], actual.setLineweight), lineweightValue),
      disabled: widgetOff('setLineweight'), reason: widgetReason('setLineweight'),
      onChange: (value) => stageProperty('setLineweight', value),
    },
  ]

  // S1: Apply posts the staged change to its pinned target, whatever the live
  // selection is now, and clears it first (so the edit it causes is never read
  // as "another edit got there first"). Cancel drops it: nothing is posted.
  const applyButtonRef = useRef(null)
  const stripRef = useRef(null)
  const applyPending = () => {
    if (!pending || applyRung) return
    const staged = pending
    refocusOpRef.current = staged.op
    setPending?.(null)
    applyEdit(staged.op, { [PENDING_INPUT_KEY[staged.op]]: staged.value }, { targetId: staged.targetId })
  }
  const cancelPending = () => {
    if (!pending) return
    const staged = pending
    const select = pendingWidgetSelect(staged.op)
    // Blur clears the buffered walk; suppress its commit, including index...
    // arming a prompt. Refocusing resets the select's keyboard walk state.
    cancellingPropertyRef.current = true
    try {
      if (select && typeof document !== 'undefined' && document.activeElement === select) select.blur()
      setPending?.(null)
      refuse(`${PENDING_WORD[staged.op]} change cancelled; ${staged.label} was not changed.`)
      select?.focus()
    } finally {
      cancellingPropertyRef.current = false
    }
  }
  const cancelPendingRef = useRef(cancelPending)
  cancelPendingRef.current = cancelPending
  const hasPending = !!pending
  // Esc in the Properties cluster or the strip cancels the staged change and
  // is swallowed there, like the prompt's Esc. S27: the edit layer of the one
  // owner stack, above the armed command, so App's window key ladder
  // (selection, then project) never also reads it.
  useEscapeOwner('staged-property', hasPending, () => cancelPendingRef.current(), {
    layer: 'edit',
    when: (event) => event?.target instanceof Element && !!event.target.closest(PENDING_ESC_SCOPE),
  })
  useEffect(() => {
    // A pick that staged while its combo kept focus leaves focus there. A
    // keyboard walk committed on blur (Tab) would leave it on a sibling combo
    // that staging just disabled, so it goes to Apply instead.
    const op = stageFocusRef.current
    stageFocusRef.current = null
    if (!op || !pending || typeof document === 'undefined') return
    if (document.activeElement !== pendingWidgetSelect(op)) applyButtonRef.current?.focus()
  }, [pending])
  useEffect(() => {
    // After Apply, focus returns to the combo once the edit settles, unless
    // the operator has since moved it to another control (the W4f-2 rule).
    const op = refocusOpRef.current
    if (!op || pending || session.busy || typeof document === 'undefined') return
    refocusOpRef.current = null
    const active = document.activeElement
    // The Apply button itself is gone with the strip; that is not a move.
    if (active && active !== document.body && active.isConnected && !stripRef.current?.contains(active)) return
    pendingWidgetSelect(op)?.focus()
  }, [pending, session.busy])
  const pendingWord = pending ? PENDING_WORD[pending.op] : ''
  const pendingElsewhere = !!pending && !(session.selectedIds?.length === 1 && session.selectedId === pending.targetId)
  const onStripKeyDown = (event) => {
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent?.isComposing) return
    // Enter on Apply or Cancel keeps the button's own activation.
    if (event.target instanceof HTMLButtonElement) return
    event.preventDefault()
    applyPending()
  }
  // Placement: a fixed layer under the Properties cluster (or the ribbon when
  // the cluster is on another tab or in the overflow), so the band's height,
  // grid and width never move and the ribbon's clipping never hides it.
  const [stripAt, setStripAt] = useState(null)
  useLayoutEffect(() => {
    if (!pending || typeof window === 'undefined') return undefined
    const place = () => {
      const cluster = document.getElementById('cockpit-properties-slot')?.closest('.ribbon-cluster') || null
      const clusterShown = cluster && !cluster.closest('[hidden]') && cluster.getBoundingClientRect().width > 0
      const anchor = clusterShown ? cluster : document.querySelector('.drafting-ribbon')
      const rect = anchor ? anchor.getBoundingClientRect() : null
      const next = rect ? { x: Math.round(rect.left), y: Math.round(rect.bottom + 4) } : null
      setStripAt((prev) => (prev && next && prev.x === next.x && prev.y === next.y ? prev : next))
    }
    place()
    window.addEventListener('resize', place)
    window.addEventListener('scroll', place, true)
    return () => {
      window.removeEventListener('resize', place)
      window.removeEventListener('scroll', place, true)
    }
  }, [pending, panels])
  const pendingStrip = pending ? (
    <div
      ref={stripRef}
      className="strip-decision property-apply-strip"
      data-property-apply-strip=""
      data-testid="property-apply-strip"
      data-op={pending.op}
      role="status"
      onKeyDown={onStripKeyDown}
      style={stripAt ? { '--strip-x': `${stripAt.x}px`, '--strip-y': `${stripAt.y}px` } : undefined}
    >
      <span className="dot square" aria-hidden="true" />
      <span className="strip-sentence" data-testid="property-apply-sentence">
        {`${pendingWord} ${pending.value} is waiting for Apply on ${pending.label}.`}
        {pendingElsewhere ? ` ${pending.label} is not the current selection.` : ''}
      </span>
      <button
        type="button"
        ref={applyButtonRef}
        className="chip-act"
        data-testid="property-apply"
        onClick={applyPending}
        disabled={!!applyRung}
        title={applyRung ? applyHold : `Apply ${pendingWord} ${pending.value} to ${pending.label} (Enter)`}
        aria-label={applyRung ? `Apply ${pendingWord} change (unavailable: ${applyHold})` : `Apply ${pendingWord} change`}
      >
        Apply <kbd className="key">Enter</kbd>
      </button>
      <button
        type="button"
        className="chip-act"
        data-testid="property-cancel"
        onClick={cancelPending}
        title={`Cancel the ${pendingWord} change (Esc)`}
        aria-label={`Cancel ${pendingWord} change`}
      >
        Cancel <kbd className="key">Esc</kbd>
      </button>
    </div>
  ) : null

  const fileTools = [
    {
      id: 'import-dxf',
      label: 'import-dxf',
      text: 'Open DXF',
      icon: 'open',
      size: 'large',
      title: 'Open a DXF in the browser engine',
      expanded: !!importOpen,
      controls: 'cockpit-import-pane',
      onClick: () => onToggleImport?.(),
      ...(profileLocks.openDxf ? { disabled: true, reason: PROFILE_LOCK_REASONS.openDxf, onClick: () => {} } : {}),
    },
    {
      id: 'save-version',
      label: 'save-version',
      text: canSave ? 'Save version' : 'Download DXF',
      icon: 'save',
      size: 'large',
      title: !canSave ? 'Download the drawing to keep your changes' : held ? 'Save the edits to the previous drawing as a new version' : 'Save the drawing to the project as a new version',
      disabled: !!save,
      reason: save,
      onClick: () => {
        if (canSave) { session.actions.save(); return }
        if (!session.savedBytes) return
        let url
        let link
        try {
          url = URL.createObjectURL(new Blob([session.savedBytes], { type: 'application/dxf' }))
          link = document.createElement('a')
          link.href = url
          link.download = session.documentId || 'edited.dxf'
          document.body.appendChild(link)
          link.click()
        } catch {
          refuse(cadMessage('The download could not start. Try again.'))
        } finally {
          link?.remove()
          if (url) setTimeout(() => URL.revokeObjectURL(url), 0)
        }
      },
      // The authoring demo profile takes Save version (and the download that
      // stands in for it) away: it would overwrite the shared default drawing.
      ...(profileLocks.saveVersion ? { disabled: true, reason: PROFILE_LOCK_REASONS.saveVersion, onClick: () => {} } : {}),
    },
    ...(projectDownload ? [{
      id: 'download-dxf',
      label: 'download-dxf',
      text: 'Download DXF',
      icon: 'save',
      size: 'large',
      title: downloading ? 'Preparing the download…' : 'Download the saved version of this drawing as a DXF file',
      disabled: downloadBlocked,
      reason: PROJECT_DXF_DOWNLOAD_REASONS.unsaved,
      onClick: () => { void downloadSavedVersion() },
    }] : []),
  ]
  // W4f slice F: the engine's own Undo / Redo (a bytes-snapshot stack,
  // distinct from the console's version undo on the View tab), each disabled
  // with its reason when there is nothing to step to. They ride the File
  // panel inline and the top band as quick-access buttons, like Open/Save.
  const undoTool = ribbonTool(byId('engine:undo'), { session }, { id: 'undo-edit' })
  const redoTool = ribbonTool(byId('engine:redo'), { session }, { id: 'redo-edit' })
  const undoReason = held || undoTool.reason
  const redoReason = held || redoTool.reason
  fileTools.push(
    { ...undoTool, disabled: !!undoReason, reason: undoReason },
    { ...redoTool, disabled: !!redoReason, reason: redoReason },
  )
  // The same commands as quick-access buttons in the top band (data-tool
  // "quick-<id>", the band's locator contract).
  const quick = fileTools.filter((tool) => tool.id !== 'download-dxf')
    .map((tool) => ({ ...tool, id: `quick-${tool.id}`, dataTool: `quick-${tool.id}`, label: tool.text }))

  // S26: a dimension field's edit, commit, arrow step and label scrub.
  const dropRefusedDimension = (key) => setRefusedDimensions((prev) => {
    if (!prev.has(key)) return prev
    const next = new Set(prev)
    next.delete(key)
    return next
  })
  const editDimension = (key, raw) => {
    if (!(key in dimensionBaseRef.current)) dimensionBaseRef.current[key] = String(typedInputs[key] ?? '')
    dropRefusedDimension(key)
    setPromptInput(key, raw)
  }
  // Enter or blur: a resolved text becomes its number; a refused one keeps
  // the text, the outline and the sentence until the next keystroke.
  const commitDimension = (key) => {
    const result = dimension[key]
    if (result?.reason) {
      setRefusedDimensions((prev) => (prev.has(key) ? prev : new Set(prev).add(key)))
      return
    }
    // Any other commit ends the edit: the next @ measures from what is stored.
    delete dimensionBaseRef.current[key]
    if (result) setPromptInput(key, result.value)
  }
  // The number an arrow step or a scrub starts from: the field's resolved
  // value, zero for an empty field, null for text that is not a number
  // (a point expression, a refusal), which neither gesture touches.
  const dimensionStart = (key) => {
    const value = readNumber(typedInputs[key])
    if (value !== null) return value
    return String(promptInputs[key] ?? '').trim() === '' ? 0 : null
  }
  const setDimension = (key, value) => {
    delete dimensionBaseRef.current[key]
    dropRefusedDimension(key)
    setPromptInput(key, stepValue(value))
  }
  const stepSize = (event) => (event.shiftKey ? 10 : event.altKey ? 0.1 : 1)
  const onDimensionKeyDown = (key, event) => {
    if (isCompositionKey(event)) return
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent?.isComposing) { commitDimension(key); return }
    if ((event.key !== 'ArrowUp' && event.key !== 'ArrowDown') || event.ctrlKey || event.metaKey) return
    const start = dimensionStart(key)
    if (start === null) return
    event.preventDefault()
    setDimension(key, start + (event.key === 'ArrowUp' ? 1 : -1) * stepSize(event))
  }
  // A horizontal drag on a one-field step's label scrubs its value: one step
  // per SCRUB_PX, Shift for 10, Alt for 0.1, fixed at the press. Window
  // listeners live only for the drag; an unmount mid-drag removes them.
  const scrubStopRef = useRef(null)
  useEffect(() => () => scrubStopRef.current?.(), [])
  const startScrub = (key, event) => {
    if (event.button !== 0 || fieldsOff || typeof window === 'undefined') return
    const start = dimensionStart(key)
    if (start === null) return
    event.preventDefault()
    scrubStopRef.current?.()
    const originX = event.clientX
    const size = stepSize(event)
    let steps = 0
    const onMove = (move) => {
      const next = Math.trunc((move.clientX - originX) / SCRUB_PX)
      if (!Number.isFinite(next) || next === steps) return
      steps = next
      setDimension(key, start + steps * size)
    }
    const stop = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', stop)
      window.removeEventListener('pointercancel', stop)
      if (scrubStopRef.current === stop) scrubStopRef.current = null
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', stop)
    window.addEventListener('pointercancel', stop)
    scrubStopRef.current = stop
  }
  const scrubKey = (step) => {
    if (step.fields.length !== 1) return null
    const [key, , mode = 'decimal'] = step.fields[0]
    return DIMENSION_MODES.has(mode) ? key : null
  }

  // One field of the prompt: the SAME operator record the pane's fields bind
  // to (provider `inputs`), named `ribbon <label>` for the locator contract.
  const field = (definition) => {
    const [key, label, mode = 'decimal', wide = false] = definition
    const shown = definition.shown ?? label
    const accessibleLabel = ['x', 'y', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy', 'dx', 'dy'].includes(key)
      ? key : key === 'a0' ? 'start' : key === 'a1' ? 'end' : key === 'r' && armedOp !== 'fillet' ? 'r' : label
    if (key === 'members') return <span key={key} className="cp-field" tabIndex={0} aria-label="ribbon members">{new Set([...(session.selectedIds || [session.selectedId]), ...String(inputs.members || '').split(/\s+/)].filter(Boolean)).size} objects</span>
    if (key === 'style') {
      return (
        <select
          key={`${key}:${label}`}
          className="cp-input"
          value={promptInputs[key]}
          onChange={(event) => setPromptInput(key, event.target.value)}
          aria-label={`ribbon ${accessibleLabel}`}
          disabled={fieldsOff}
        >
          <option value="">Standard (default)</option>
          {(armedOp === 'createMleader' ? (session.entities.mlstyles || []).map((style) => style.name).filter(admissibleServerName) : (session.entities.dimstyles || [])).map((name) => <option key={name} value={name}>{name}</option>)}
        </select>
      )
    }
    if (mode === 'checkbox') {
      return (
        <label key={`${key}:${label}`} className="cp-field">
          <input
            type="checkbox"
            checked={promptInputs[key] === 'true'}
            onChange={(event) => setPromptInput(key, event.target.checked ? 'true' : 'false')}
            aria-label={`ribbon ${accessibleLabel}`}
            disabled={fieldsOff}
          />
          {label}
        </label>
      )
    }
    // A numeric field that does not read as a number while the command is
    // refused is the one to fix: outlined, and named by the note. A
    // 'decimal-default' field (INSERT's scale and rotation) is blamed only
    // once something was actually typed: empty is its default, not a mistake.
    // S26: a committed dimension refusal stays outlined even while another
    // step is still waiting.
    const dimensional = DIMENSION_MODES.has(mode)
    const dimensionRefused = dimensional && refusedDimensions.has(key) && !!dimension[key]?.reason
    const invalid = dimensionRefused || (!!liveRefusal && !waitingStep && (mode === 'decimal'
      ? (failedExpression.has(key) || !readsAsNumber(effective[key]))
      : mode === 'decimal-default' && String(promptInputs[key] ?? '').trim() !== '' && !readsAsNumber(effective[key])))
    const input = (
      <input
        key={`${key}:${label}`}
        className={`cp-input${wide ? ' wide' : ''}`}
        type="text"
        inputMode={mode === 'edge' || mode === 'decimal-default' ? (mode === 'decimal-default' ? 'decimal' : 'text') : mode}
        list={key === 'name' && armedOp === 'createInsert' ? BLOCK_CATALOGUE_ID : key === 'groupName' && armedOp === 'ungroup' ? 'cockpit-group-names' : undefined}
        maxLength={key === 'groupName' ? 255 : undefined}
        value={promptInputs[key]}
        onChange={(event) => (dimensional ? editDimension(key, event.target.value) : setPromptInput(key, event.target.value))}
        onKeyDown={dimensional ? (event) => onDimensionKeyDown(key, event) : undefined}
        onBlur={dimensional ? () => commitDimension(key) : undefined}
        aria-label={`ribbon ${accessibleLabel}`}
        aria-invalid={invalid ? 'true' : undefined}
        placeholder={shown}
        title={dimensionRefused ? `${shown}: ${dimension[key].reason}` : shown}
        disabled={fieldsOff}
      />
    )
    // The drawing unit beside a length field, when the session names one.
    if (!dimensional || !drawingUnit || UNITLESS_KEYS.has(key)) return input
    return (
      <Fragment key={`${key}:${label}`}>
        {input}
        <span className="cp-unit" data-unit-for={key} aria-hidden="true">{drawingUnit}</span>
      </Fragment>
    )
  }

  const promptRow = prompt ? (
    <div
      id={PROMPT_ID}
      ref={promptRef}
      className="cockpit-prompt"
      data-testid="cockpit-prompt"
      data-op={armedOp}
      role="group"
      aria-label={`${prompt.verb} command`}
      onKeyDown={onPromptKeyDown}
    >
      <span className="cp-verb">{prompt.verb}</span>
      {commandState?.op === armedOp && <span className="cp-ask" data-testid="cockpit-active-ask" aria-live="polite">{commandState.ask}</span>}
      {armedOp === 'ungroup' && <datalist id="cockpit-group-names">{(session.entities.groups || []).map((group) => <option key={group.name} value={group.name} />)}</datalist>}
      {prompt.verb === 'INSERT' && (
        <datalist id={BLOCK_CATALOGUE_ID}>
          {/* W4g-7b-02c-e: offer only names the store would admit (its own
              rule, admissibleBlockName), trimmed the way it would compare
              them — never a name a typed selection would then be refused for. */}
          {(session.entities.blocks || [])
            .filter((b) => b?.complete === true && b.baseUnknown !== true)
            .map((b) => admissibleBlockName(b?.name))
            .filter((name) => name !== null)
            .map((name) => <option key={name} value={name} />)}
        </datalist>
      )}
      {prompt.steps.map((step) => {
        const scrub = scrubKey(step)
        return (
          <span key={step.ask} className="cp-step">
            {scrub
              ? <span className="cp-ask" data-scrub={scrub} style={{ cursor: 'ew-resize', touchAction: 'none' }} onPointerDown={(event) => startScrub(scrub, event)}>{step.ask}</span>
              : <span className="cp-ask">{step.ask}</span>}
            {step.fields.map(field)}
          </span>
        )
      })}
      {runReason ? <span className="cp-note" data-testid="cockpit-prompt-note">{runReason}</span> : null}
      <span className="cp-actions">
        {/* W4f-4: the drafting mode the picks obey, the reference's F8. A
            pressed toggle on the prompt (the picker owns the key). */}
        <button
          type="button"
          className="cp-mode"
          data-testid="cockpit-ortho"
          aria-pressed={ortho}
          onClick={() => setOrtho(!ortho)}
          title={ortho ? 'Ortho on: picks snap to the horizontal or vertical axis through the previous point (F8).' : 'Ortho off: picks are not constrained to the horizontal or vertical axis through the previous point (F8).'}
        >
          ORTHO
        </button>
        {/* W4f-5: object snap, the reference's F3: picks land on the
            document's geometry within reach. B1b: which kinds of geometry is
            the menu beside it, shared with the status bar's. */}
        <button
          type="button"
          className="cp-mode"
          data-testid="cockpit-osnap"
          aria-pressed={osnap}
          onClick={() => setOsnap(!osnap)}
          title={osnap ? 'Object snap on: picks land on the selected nearby geometry (F3).' : 'Object snap off: picks do not snap to the selected nearby geometry (F3).'}
        >
          OSNAP
        </button>
        <ObjectSnapMenu snapModes={snapModes} snapLimited={snapLimited} onSetMode={setSnapMode} />
        <button
          type="button"
          className="cp-run"
          data-testid="cockpit-prompt-run"
          onClick={run}
          disabled={runOff}
          title={runOff ? runHold : `Run ${prompt.verb.toLowerCase()} (Enter)`}
          aria-label={runOff ? `Run (unavailable: ${runHold})` : 'Run'}
        >
          Run <kbd className="key">Enter</kbd>
        </button>
        <button type="button" className="cp-cancel" onClick={cancel} title="Cancel the command (Esc)" aria-label="Cancel">
          Cancel <kbd className="key">Esc</kbd>
        </button>
      </span>
    </div>
  ) : null

  const groupTools = () => (
    <>
        {forGroup('groups').map((action) => (
          <RibbonTool key={action.id} tool={ribbonTool(action, engineCtx, { write: action.write, ...armedAttrs(action.op) })} />
        ))}
        <label>Select group <select aria-label="Select group" title={draw || 'Highlight every member of a named group'} disabled={!!draw} value="" onChange={(event) => selectGroup(event.target.value)}>
          <option value="">Select group</option>
          {(session.entities.groups || []).map((group) => <option key={group.name} value={group.name}>{group.name}</option>)}
        </select></label>
    </>
  )
  return (
    <>
      {show.has('solar-panels') && solarPanelsSlot && createPortal(
        [...forGroup('draw'), ...forGroup('modify')].filter((action) => action.panel === 'solar-panels').map((action) => (
          <RibbonTool key={action.id} tool={ribbonTool(action, engineCtx, { write: action.write, ...armedAttrs(action.op) })} />
        )), solarPanelsSlot,
      )}
      {show.has('groups') && (groupsSlot ? createPortal(groupTools(), groupsSlot) : <RibbonCluster id="groups" label="Groups" note={draw || null}>{groupTools()}</RibbonCluster>)}
      {quickSlot
        ? createPortal(quick.map((tool) => <QuickButton key={tool.id} tool={tool} />), quickSlot)
        : null}
      {(show.has('file') || !quickSlot) && (
        <RibbonCluster id="drawing" label="File">
          {fileTools.map((tool) => <RibbonTool key={tool.id} tool={tool} />)}
        </RibbonCluster>
      )}
      {show.has('draw') && (
        <RibbonCluster id="draw" label="Draw" note={draw || null}>
          {forGroup('draw').filter((action) => action.panel === 'draw').map((action) => {
            // The record's reason, read ONCE per record per render: it is the
            // disabled flag and the sentence both.
            const reason = action.when(engineCtx)
            return (
              <RibbonTool
                key={action.op}
                tool={{
                  id: action.id,
                  label: action.label,
                  text: action.text,
                  icon: action.icon,
                  size: action.size,
                  title: action.title(engineCtx),
                  write: action.write,
                  disabled: !!reason,
                  reason,
                  ...armedAttrs(action.op),
                  onClick: () => action.run(engineCtx),
                }}
              />
            )
          })}
          {DRAW_OFF.map((tool) => <RibbonTool key={tool.id} tool={offTool(tool)} />)}
        </RibbonCluster>
      )}
      {show.has('modify') && (
        <RibbonCluster id="modify" label="Modify" note={modify || null}>
          {forGroup('modify').filter((action) => action.panel === 'modify').map((action) => {
            // The record's reason, read ONCE per record per render: it is the
            // disabled flag and the sentence both.
            const reason = action.when(engineCtx)
            return (
              <RibbonTool
                key={action.op}
                tool={{
                  id: action.id,
                  label: action.label,
                  text: action.text,
                  icon: action.icon,
                  size: action.size,
                  title: action.title(engineCtx),
                  write: action.write,
                  disabled: !!reason,
                  reason,
                  ...armedAttrs(action.op),
                  onClick: () => action.run(engineCtx),
                }}
              />
            )
          })}
        </RibbonCluster>
      )}
      {show.has('annotation') && (
        <RibbonCluster id="annotation" label="Annotation" note={draw || null}>
          {forGroup('draw').filter((action) => action.panel === 'annotation').map((action) => {
            const reason = action.when(engineCtx)
            return (
              <RibbonTool
                key={action.op}
                tool={{
                  id: action.id,
                  label: action.label,
                  text: action.text,
                  icon: action.icon,
                  size: action.size,
                  title: action.title(engineCtx),
                  write: action.write,
                  disabled: !!reason,
                  reason,
                  ...armedAttrs(action.op),
                  onClick: () => action.run(engineCtx),
                }}
              />
            )
          })}
          {ANNOTATION_OFF.map((tool) => <RibbonTool key={tool.id} tool={offTool(tool)} />)}
        </RibbonCluster>
      )}
      {show.has('block') && (
        <RibbonCluster id="block" label="Block" note={draw || null}>
          {forGroup('draw').filter((action) => action.panel === 'block').map((action) => {
            const reason = action.when(engineCtx)
            return (
              <RibbonTool
                key={action.op}
                tool={{
                  id: action.id,
                  label: action.label,
                  text: action.text,
                  icon: action.icon,
                  size: action.size,
                  title: action.title(engineCtx),
                  write: action.write,
                  disabled: !!reason,
                  reason,
                  ...armedAttrs(action.op),
                  onClick: () => action.run(engineCtx),
                }}
              />
            )
          })}
        </RibbonCluster>
      )}
      {show.has('clipboard') && clipboardSlot && createPortal(
        forGroup('clipboard').map((action) => {
          const reason = action.when(engineCtx)
          return (
            <RibbonTool
              key={action.op}
              tool={{
                id: action.id,
                label: action.label,
                text: action.text,
                icon: action.icon,
                size: action.size,
                title: action.title(engineCtx),
                write: action.write,
                disabled: !!reason,
                reason,
                ...armedAttrs(action.op),
                onClick: () => action.run(engineCtx),
              }}
            />
          )
        }),
        clipboardSlot,
      )}
      {show.has('properties') && propertiesSlot && createPortal(
        <>
          {forGroup('modify').filter((action) => action.panel === 'properties' && action.op === 'matchprop').map((action) => {
            const reason = action.when(engineCtx)
            return (
              <RibbonTool
                key={action.op}
                tool={{
                  id: action.id,
                  label: action.label,
                  text: action.text,
                  icon: action.icon,
                  size: action.size,
                  title: action.title(engineCtx),
                  write: action.write,
                  disabled: !!reason,
                  reason,
                  ...armedAttrs(action.op),
                  onClick: () => action.run(engineCtx),
                }}
              />
            )
          })}
          {/* W4g-7b-03c: the three property combos sit on the SAME tools row
              (the #1059 lesson: a portaled seat's controls must be on the
              band, not the separate .ribbon-widgets row under it). */}
          {propertyWidgets.map((widget) => <RibbonWidget key={widget.id} widget={widget} />)}
        </>,
        propertiesSlot,
      )}
      {show.has('script') && scriptSlot && createPortal(<ScriptPanel />, scriptSlot)}
      {promptRow && (promptSlot ? createPortal(promptRow, promptSlot) : promptRow)}
      {pendingStrip && typeof document !== 'undefined' && createPortal(pendingStrip, document.body)}
    </>
  )
}
