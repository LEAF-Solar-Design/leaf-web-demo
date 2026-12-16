// The SB3 command bar well (crib §1), docked at the bottom of the center
// column. Two rows — a 40 px input row (accent › caret, 13 px text, placeholder
// "Find, act, or build… ( / for tools)") and a light controls row inside the
// well: the 20 px "+" add chip and ONE "scope ▾" chip left (the chip opens the
// O2 resolver offering the find · act · build scopes, each row carrying its
// lane's live hit dot); project context, the summon keycap (⌘K, swapping to an
// emphasized Enter cap while focused) and a quiet Run chip right (SB3: no
// primary in the well). Enter dispatches; while a route decision is showing
// above the well, Enter belongs to the resolver (routeActive) and typing clears
// the stale route (App-side).
//
// Slash commands: a leading "/" lists the runnable tool catalog as an O2
// resolver menu above the well (same anatomy as the route resolver), filtered
// live by the text after the slash — ↑/↓ move, Tab completes the name into the
// input, Enter completes AND dispatches (the route decision strip still asks
// for confirmation — paid actions never auto-execute). Esc closes just the
// menu; a space after the tool name closes it too (args mode). The menu stands
// down entirely whenever ANOTHER resolver owns the well — a route decision
// (routeActive) or the scope menu — so only one listbox ever owns the keys.
//
// File drops attach images when enabled, or explain where to upload a drawing.
// Text drags retain the textarea's native drop behavior.
//
// S22 image attachments (imageAttachmentsEnabled only): a pasted image, an
// image dropped on that same G2 well, or one picked through the "+ add" chip
// lands as a quiet chip carrying its name and size.

import { Fragment, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import EscCap from './EscCap.jsx'
import ProviderLine from './ProviderLine.jsx'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'
import PlanToggle from './converse/PlanToggle.jsx'
import useExit from '../useExit.js'
import { digest, trackUsage } from '../telemetry.js'
import { byId } from '../lib/actionRegistry.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { authHeaders, config, getDrawingVersions, getStoredOrgId, listProjects, listOperatorSessions, noteUnauthorized, searchIndex } from '../api.js'
import { modChord } from '../lib/keys.js'
import { SECRET_REASONS, SECRET_REASONS_NO_MOUNT } from '../lib/secretPatterns.js'
import { isWriteTool } from '../lib/toolRecord.js'
import { actionPaletteRows, drawingObjectRows, findResultRows, MAX_ARTIFACT_ROWS_PER_KIND, PALETTE_GROUP_LABELS, projectArtifactRows, sessionArtifactRows, toolArtifactRows, versionArtifactRows } from '../lib/palette.js'
import { useDrawingObjects } from '../site/DrawingObjectsContext.jsx'
import CockpitIcon from '../site/CockpitIcon.jsx'
import {
  appendPromptHistory,
  autoGrowHeight,
  LINE_PX,
  MAX_ROWS,
  classifyComposerFiles,
  clipboardFiles,
  composerDrawingStatus,
  composerDropHint,
  createPromptHistoryState,
  DRAWING_EXTENSIONS,
  filterRunnable,
  historyKeydown,
  isDrawingFile,
  mergePickerEntries,
  slashCommandHandlers,
  slashStaticEntries,
  pickerTrigger,
  rankEntries,
  replacePickerTrigger,
  setPromptHistorySession,
  setPromptHistoryValue,
  clipboardImagesToAttachments,
  IMAGE_MEDIA_TYPES,
} from '../composer.js'
import { isCompositionKey } from '../lib/keyComposition.js'
import { humanizeError } from '../errorHumanize.js'
import './promptParity.css'

// The client's own "/" rows, projected from the action registry (slice 10a):
// `mcp` is the one command with no server entry, so this client contributes
// both its row and its handler. Built once at module load, like the registry.
const STATIC_COMMANDS = slashStaticEntries()

// The credential-refusal copy now lives in the pure module beside the patterns
// (lib/secretPatterns.js), because the assistant reply box guards itself with
// the SAME sentences and must not import a React component to get them. Kept
// re-exported here: PromptBox.secretGuard.test.jsx and any consumer that
// already reads it from the bar keep working unchanged.
export { SECRET_REASONS, SECRET_REASONS_NO_MOUNT }

export function shouldSkipPromptFocus(target) {
  if (!(target instanceof Element) || window.matchMedia?.('(pointer: coarse)').matches) return true
  return !!target.closest('button, a, input, textarea, select, label, summary, canvas, '
    + '[tabindex], [contenteditable]:not([contenteditable="false"]), area[href], iframe, object, embed, audio[controls], video[controls], '
    + '[role="dialog"], [role="alertdialog"], [aria-modal="true"], '
    + '[role="button"], [role="option"], [role="listbox"], [role="tab"], [role="menuitem"], '
    + '[role="switch"], [role="checkbox"], [role="radio"], '
    + '.drawer, .vh-pop, .proj-menu, .claude-pop, .ops-drawer, .resolver, .bar')
}

// The bar's scopes, mapped onto the app's lanes (find→run · act→solve ·
// build→author). Selecting find/act returns you to the composer (the router
// still decides the lane from what you type — no fake filter); build opens
// the real author flow, which also makes the "+" add chip an honest action.
const SCOPES = [
  { id: 'find', lane: 'run', desc: 'search drawing objects and projects' },
  { id: 'act', lane: 'solve', desc: 'choose an action or tool' },
  { id: 'build', lane: 'build', desc: 'create a new tool' },
]

// Each scope rests as a hollow dot, filled when it matches the current hint.
function laneDotClass(lane, hit) {
  if (!hit) return 'dot hollow'
  return 'dot'
}

// The attachment chip's size label: bytes under 1 KB, one decimal under
// 10 KB and 10 MB, whole units above. Fails closed to "0 B" on a non-number.
export function formatAttachmentSize(bytes) {
  const n = Number(bytes)
  if (!Number.isFinite(n) || n <= 0) return '0 B'
  if (n < 1024) return `${Math.round(n)} B`
  const kb = n / 1024
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`
  const mb = kb / 1024
  return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`
}

// A pasted screenshot often arrives with no name; the chip still says what it is.
export function attachmentName(image) {
  const name = typeof image?.file?.name === 'string' ? image.file.name.trim() : ''
  return name || 'Pasted image'
}

// Dropped and picked Files reshaped as clipboard items, so all three paths
// pass through the ONE cap gate in composer.js (clipboardImagesToAttachments).
const filesAsItems = (files) => files.map((file) => ({ kind: 'file', type: file?.type || '', getAsFile: () => file }))
const isAttachableImage = (file) => !!file && IMAGE_MEDIA_TYPES.has(file.type)
const IMAGE_ACCEPT = [...IMAGE_MEDIA_TYPES].join(',')

export default function PromptBox({
  lastTurnUsage,
  value, onChange, onDispatch: dispatchWithContext, routing, hintLane, projectName, inputRef, routeActive,
  onOpenAuthor, tools = [], skills = [], sessionId = null,
  planMode = false, onTogglePlanMode,
  // action name -> handler, for registry entries of kind "command". An entry
  // whose action has no handler here is filtered out of the menu entirely
  // (composer.js filterRunnable), so the picker can never offer something this
  // client would silently ignore.
  commandActions = {},
  imageAttachmentsEnabled = false,
  // --- credential refusal (slice 8a round 3) -----------------------------
  // THIS COMPONENT HAS NO GUARD, and that is the fix. The guard is on the wire
  // (lib/secretGuardTransport.js, called by api.nlPrompt); the controller
  // catches its typed refusal and publishes it here. A local copy of the
  // decision is what made rounds 1 and 2 wrong: it made this composer look
  // like the authority while paths it never sees stayed open. Render the
  // verdict that was actually enforced, and nothing else.
  secretRefusal = null,
  starter = null,
  aiControls = null,
  // W4d Slice E: the reference's one-line docked "Command:" prompt. The DOM
  // is the same well; this only adds a class the studio's drafting-surface
  // CSS lays out as one row, and swaps the caret glyph for the prompt word.
  // False (the default, and off the studio's drafting surfaces) renders the
  // plain well.
  commandLine = false,
  armedAsk = '',
  // Standardization slice 5a: the stage (/try, site/ToolCast.jsx) mounts THIS
  // component where its hand-rolled .tc-bar block stood, and 36 e2e rows key
  // off that block's hooks. Everything below is optional and defaults to
  // today's console render, byte for byte (promptBox.stage.test.jsx pins the
  // default element sequence against a capture taken before this slice).
  //
  // classNames: extra class names ADDED beside the box's own, never a rename:
  //   `bar` on the .bar well, `wrap` on the .bar-input row, `input` on the
  //   textarea, `run` on the Run chip. The box's classes stay (its CSS keys
  //   off them); the alias is a second hook on the same node.
  classNames = {},
  // projectSlot: what renders where the `.bar-proj` label stands (a node, or
  //   a render prop receiving projectName). The caller owns its classes, and
  //   `bar-proj` is the one that carries the row's margin-left:auto.
  projectSlot = null,
  // keycap: what renders where the ⌘K / Enter keycap swaps (a node, or a
  //   render prop receiving { focused }). The stage passes a static ⌘K
  //   because staging polish-pins asserts that exact text.
  keycap = null,
  // disabledReason: the caller-owned Run ladder. Left undefined, the box
  //   keeps its own rule (routing, or an empty prompt). A string disables Run
  //   and rides on the chip as its title, the honest reason; null enables it.
  disabledReason,
  // runLabel / routingLabel: the chip's copy at rest and while routing. The
  //   stage says "Send" in the public demo and "Routing" without the ellipsis,
  //   both asserted by e2e rows.
  hideRun = false,
  runLabel = 'Run',
  routingLabel = 'Routing…',
  placeholder,
  // dropIngestEnabled: the G2 drop catcher below. The stage turns it OFF
  //   because a drop on its bar already means "open this DWG or DXF"
  //   (ToolCast's own handler on .tc-bar), and one gesture cannot carry two
  //   meanings. With it off the well registers no drag handlers at all, so
  //   the event bubbles to the stage's handler untouched.
  dropIngestEnabled = true,
  // Slice 10b/10c: the act-scope palette's action rows (App.jsx's ribbon
  // tools, a second flattening — see App.jsx's `paletteActions`) and the
  // drawing the versions artifact index and the find-scope search are
  // scoped to. Both default to the empty/absent shape, so a caller that
  // passes neither (every existing mount) renders byte-identical to before.
  paletteActions = [],
  drawingId = null,
  // Signed-in callers explicitly allow live scope reads and usage events.
  // Demo versions use the same local store as the drawing history.
  liveCallsAllowed = false,
  mock = false,
  // mcpDiscoveryEnabled: gates the tenant-scoped MCP list fetch below.
  //   Default true keeps the console's byte-for-byte behavior (it never
  //   passes this prop). The stage passes signedIn && isEntitled('converse')
  //   because BLOCKER 1 (2026-09-04): mounting this component on the public,
  //   signed-out /try stage made every load call a tenant-scoped private
  //   endpoint the signed-out stage has no business calling, and a tenant
  //   without the converse entitlement could 401 a SIGNED-IN stage user off
  //   a background call the stage never made. A false value skips the fetch
  //   entirely, so a signed-out mount makes NO network call.
  mcpDiscoveryEnabled = true,
  // Slice 8c: the tenant's CONNECTED Link-a-service registry servers, already
  // filtered and mapped to {name: label, host} by the caller (never the raw
  // registry record, never the router's `id`). Joins the same @ mounts list
  // as the broker-discovered `mcpServers` below, through the SAME
  // mcpDiscoveryEnabled gate — a signed-out or non-entitled mount shows
  // neither source, one predicate instead of two.
  connectedMcpServers = [],
  // FIL-01: optional drawing upload callback and controller state from the
  // existing import path. Omitted callers keep default behavior unchanged.
  onUploadDrawing = null,
  drawingUpload = null,
}) {
  // a11y (carried item 2, slice 5a round 2): disabledReason used to ride ONLY
  // on the Run chip's title, which a hover-only tooltip never reaches by
  // keyboard or screen reader. runReasonId names a visually-hidden node
  // (App.jsx's inline-style pattern: no .sr-only utility exists in the
  // sheet) that aria-describedby points the chip at whenever a reason
  // string is present, so the same sentence title= carries reaches both.
  const runReasonId = useId()
  const [focused, setFocused] = useState(false)
  const [scopeOpen, setScopeOpen] = useState(false)
  const [scopePicked, setScopePicked] = useState(false)
  const [scopeIdx, setScopeIdx] = useState(0)
  const [dragging, setDragging] = useState(false)
  const [dropErr, setDropErr] = useState(null)
  const [dropFallbackNotice, setDropFallbackNotice] = useState(null)
  const [uploadNoticeDismissed, setUploadNoticeDismissed] = useState(false)
  const dragDepth = useRef(0) // dragenter/leave pair counter (children re-fire them)
  const allowDrawings = typeof onUploadDrawing === 'function'
  const drawingAccepted = drawingUpload?.policy?.accepted || DRAWING_EXTENSIONS
  const attachAccept = allowDrawings
    ? [...drawingAccepted, ...IMAGE_MEDIA_TYPES].join(',')
    : IMAGE_ACCEPT
  const rootRef = useRef(null)
  const fieldRef = useRef(null)
  const starterSelectionRef = useRef(null)
  useLayoutEffect(() => {
    const pending = starterSelectionRef.current
    if (pending && value === pending.text) {
      starterSelectionRef.current = null
      fieldRef.current?.focus()
      fieldRef.current?.setSelectionRange(...pending.select)
    }
  }, [value])
  const [wrapped, setWrapped] = useState(false)
  const setFieldRef = useCallback((node) => {
    fieldRef.current = node
    if (typeof inputRef === 'function') inputRef(node)
    else if (inputRef) inputRef.current = node
  }, [inputRef])
  const fieldLineHeightRef = useRef(null)
  const fieldMeasureRef = useRef({ length: 0, lines: 1, height: '' })
  useLayoutEffect(() => {
    const field = fieldRef.current
    if (!field) return
    const text = String(value ?? '')
    if (!text) {
      if (fieldMeasureRef.current.height !== '') field.style.height = ''
      fieldMeasureRef.current = { length: 0, lines: 1, height: '' }
      setWrapped(false)
      return
    }
    const lines = text.split('\n').length
    const baseline = autoGrowHeight(text) || ''
    let lineHeight = fieldLineHeightRef.current
    if (!lineHeight) {
      const computedLineHeight = getComputedStyle(field).lineHeight
      const parsedLineHeight = computedLineHeight.endsWith('px') ? Number.parseFloat(computedLineHeight) : NaN
      lineHeight = Number.isFinite(parsedLineHeight) && parsedLineHeight > 0 ? parsedLineHeight : LINE_PX
      fieldLineHeightRef.current = lineHeight
    }
    const maxHeight = MAX_ROWS * lineHeight
    const prev = fieldMeasureRef.current
    const shrank = text.length < prev.length || lines < prev.lines
    let nextHeight = prev.height
    let needsGrowth = false
    if (shrank || !prev.height) {
      field.style.height = baseline
      needsGrowth = Boolean(text.trim()) && field.scrollHeight > field.clientHeight + 1
      nextHeight = needsGrowth ? `${Math.min(field.scrollHeight, maxHeight)}px` : baseline
    } else {
      if (baseline && Number.parseFloat(baseline) > Number.parseFloat(prev.height)) {
        field.style.height = baseline
        nextHeight = baseline
      }
      if (Boolean(text.trim()) && field.scrollHeight > field.clientHeight + 1) {
        needsGrowth = true
        nextHeight = `${Math.min(field.scrollHeight, maxHeight)}px`
      } else {
        needsGrowth = Boolean(nextHeight)
      }
    }
    if (field.style.height !== nextHeight) field.style.height = nextHeight
    fieldMeasureRef.current = { length: text.length, lines, height: nextHeight }
    setWrapped(Boolean(baseline) || needsGrowth)
  }, [value])
  const scopeMenu = useExit(scopeOpen) // 180 ms M1 exit fade
  const [menuIdx, setMenuIdx] = useState(0)
  const [menuDismissed, setMenuDismissed] = useState(false)
  const [caret, setCaret] = useState(() => String(value ?? '').length)
  const [isComposing, setIsComposing] = useState(false)
  const [mcpOpen, setMcpOpen] = useState(false)
  const [mcpServers, setMcpServers] = useState([])
  // Slice 10b/10c: which named scope (find/act) currently owns the well's
  // typed text, or null for the ordinary prompt-draft behaviour every
  // existing mount keeps. Build opens the caller's author flow directly.
  const [activeScope, setActiveScope] = useState(null)
  const [paletteIdx, setPaletteIdx] = useState(0)
  const [versionsData, setVersionsData] = useState(null)
  const [sessionsData, setSessionsData] = useState(null)
  const [findResults, setFindResults] = useState(null)
  const [projectsData, setProjectsData] = useState([])
  const [projectsLoading, setProjectsLoading] = useState(false)
  const [findLoading, setFindLoading] = useState(false)
  const [findError, setFindError] = useState(null)
  const [actLoading, setActLoading] = useState(false)
  const [actError, setActError] = useState(null)
  const [projectsError, setProjectsError] = useState(null)
  const [loadAttempt, setLoadAttempt] = useState(0)
  const focusPrompt = () => rootRef.current?.querySelector('.bar-field')?.focus()
  const drawingObjects = useDrawingObjects()
  const selectionKey = JSON.stringify([drawingObjects?.index?.drawingKey, drawingObjects?.selectedHandles || []])
  const [removedContext, setRemovedContext] = useState({ key: null, ids: [] })
  useEffect(() => { setRemovedContext({ key: selectionKey, ids: [] }) }, [selectionKey])
  // Resolve only the selection in this drawing's index, and send this exact
  // bounded, visible list. A removed chip stays removed until selection changes.
  const uniqueSelected = [...new Set((drawingObjects?.selectedHandles || []).map((handle) =>
    drawingObjects?.index?.byHandle.get(String(handle).replace(/^0x/i, '').toUpperCase()),
  ).filter(Boolean))]
  const isContextVisible = (record) => removedContext.key !== selectionKey || !removedContext.ids.includes(record.id)
  const totalSelectedCount = uniqueSelected.filter(isContextVisible).length
  const contextChips = uniqueSelected.slice(0, MAX_ARTIFACT_ROWS_PER_KIND).filter(isContextVisible)
  const removeContext = (id) => setRemovedContext((current) => ({ key: selectionKey,
    ids: [...(current.key === selectionKey ? current.ids : []), id] }))
  // Enrich the host callback with the visible selection while keeping the
  // credential authorisation a parameter on the existing dispatch call.
  const onDispatch = (override, options) => dispatchWithContext(override, {
    ...options,
    context: contextChips.map((record) => ({ id: record.id, kind: record.kind, label: record.name, handles: [...record.handles] })),
  })
  const [attachments, setAttachments] = useState([])
  const [attachmentError, setAttachmentError] = useState(null)
  const attachmentUrlsRef = useRef(new Set())
  const fileInputRef = useRef(null)
  const historyRef = useRef(createPromptHistoryState(sessionId))

  // A PromptBox instance survives session switches, so retain histories in the
  // ref but reset only navigation state when its active session changes.
  historyRef.current = setPromptHistorySession(historyRef.current, sessionId)

  const releaseAttachment = (image) => {
    if (image?.thumbnailUrl) {
      URL.revokeObjectURL(image.thumbnailUrl)
      attachmentUrlsRef.current.delete(image.thumbnailUrl)
    }
  }
  const clearAttachments = () => setAttachments((current) => {
    for (const image of current) releaseAttachment(image)
    return []
  })
  useEffect(() => {
    clearAttachments()
  }, [sessionId]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => {
    for (const url of attachmentUrlsRef.current) URL.revokeObjectURL(url)
    attachmentUrlsRef.current.clear()
  }, [])

  // Both picker surfaces get the tenant-scoped, redacted list. Full resource
  // enumeration is a follow-up because it needs a harness proxy endpoint.
  // Gated on mcpDiscoveryEnabled (BLOCKER 1): a signed-out mount, or a caller
  // that passes false, makes NO network call — this is a discovery call for
  // the slash picker, never load-bearing, so a 401 off it is marked
  // non-fatal (fatal: false) and never wipes the stored token or fires the
  // unauthorized listeners, even for a signed-in user on a tenant without
  // the converse entitlement.
  useEffect(() => {
    if (!mcpDiscoveryEnabled) {
      setMcpServers([])
      return undefined
    }
    let live = true
    const loadMcp = async () => {
      try {
        const headers = { 'X-Tenant-Id': config.tenant, ...authHeaders() }
        const response = await fetch(`${config.apiBase}/api/converse/mcp`, { headers })
        noteUnauthorized(response, '/api/converse/mcp', headers.Authorization, { fatal: false })
        const body = response.ok ? await response.json().catch(() => null) : null
        if (live) setMcpServers(Array.isArray(body?.servers) ? body.servers : [])
      } catch {
        if (live) setMcpServers([])
      }
    }
    loadMcp()
    return () => { live = false }
  }, [mcpDiscoveryEnabled])

  // Act-scope artifact indexes (slice 10b): fetched ONCE when the scope
  // opens, never per keystroke — filtering happens client-side in
  // lib/palette.js against whatever text is already typed. Each index is
  // isolated so a failed index does not hide the other available actions.
  // Some API wrappers still fold failures into empty payloads; only rejections
  // reaching this component can be reported here.
  useEffect(() => {
    setVersionsData(null)
    setSessionsData(null)
    setActLoading(false)
    setActError(null)
    if (activeScope !== 'act') return undefined
    if (!liveCallsAllowed && !mock) return undefined
    let live = true
    const reads = []
    if (drawingId) {
      reads.push(getDrawingVersions(mock, drawingId).then((data) => { if (live) setVersionsData(data) }))
    }
    if (liveCallsAllowed && !mock) {
      reads.push(listOperatorSessions(false).then((data) => { if (live) setSessionsData(data) }))
    }
    setActLoading(reads.length > 0)
    Promise.allSettled(reads).then((results) => {
      if (!live) return
      setActLoading(false)
      if (results.some((result) => result.status === 'rejected')) {
        setActError(humanizeError('Some saved items could not be loaded. Try again.'))
      }
    })
    return () => { live = false }
  }, [activeScope, drawingId, liveCallsAllowed, mock, loadAttempt])

  // Find-scope search (slice 10c): one request per query, debounced by a
  // short settle delay so arrow-key/backspace bursts while typing don't fan
  // out a request per keystroke. The wrapper itself is bounded (4s client
  // timeout, server-side caps); failures show a retry below.
  useEffect(() => {
    setFindResults(null)
    setFindLoading(false)
    setFindError(null)
    if (activeScope !== 'find' || !liveCallsAllowed || mock) return undefined
    const q = value.trim()
    if (!q) { setFindResults(null); return undefined }
    let live = true
    setFindLoading(true)
    const timer = setTimeout(() => {
      trackUsage('find.query', { query_hash: digest(q) })
      searchIndex(false, q, { drawingId }).then((data) => { if (live) setFindResults(data) })
        .catch(() => { if (live) setFindError(humanizeError('Search could not be completed. Try again.')) })
        .finally(() => { if (live) setFindLoading(false) })
    }, 150)
    return () => { live = false; clearTimeout(timer) }
  }, [activeScope, value, drawingId, liveCallsAllowed, mock, loadAttempt])

  // Use the existing org-scoped project API only on an entitled find mount.
  // Public /try and mounts with no workspace org make no project request.
  const projectOrgId = getStoredOrgId()
  useEffect(() => {
    setProjectsData([])
    setProjectsError(null)
    setProjectsLoading(false)
    if (activeScope !== 'find' || !liveCallsAllowed || mock || !mcpDiscoveryEnabled || !projectOrgId) return undefined
    let live = true
    setProjectsLoading(true)
    listProjects(projectOrgId).then((projects) => { if (live) setProjectsData(projects) })
      .catch(() => { if (live) setProjectsError(humanizeError('Projects could not be loaded. Try again.')) })
      .finally(() => { if (live) setProjectsLoading(false) })
    return () => { live = false }
  }, [activeScope, liveCallsAllowed, mock, mcpDiscoveryEnabled, projectOrgId, loadAttempt])

  // Slice 5a: an alias is appended to the box's own class, never swapped in
  // for it, so the console's selectors and the stage's both resolve.
  const withAlias = (base, alias) => (alias ? `${base} ${alias}` : base)
  // The Run chip's disabled state: the caller's ladder when one was passed
  // (a string is a reason, null is all-clear), else the box's own rule.
  const runDisabled = disabledReason === undefined
    ? (routing || !value.trim())
    : !!disabledReason

  const trigger = pickerTrigger(value, caret, isComposing)
  const afterSlash = trigger?.kind === 'slash' ? trigger.query : null
  const linkedResources = mcpDiscoveryEnabled ? connectedMcpServers : []
  const entrySource = useMemo(
    () => mergePickerEntries(tools, skills, [...mcpServers, ...linkedResources], STATIC_COMMANDS),
    [tools, skills, mcpServers, linkedResources],
  )
  const mountedServices = entrySource.filter((entry) => entry.kind === 'resource')
  const localCommandActions = useMemo(() => ({
    ...commandActions,
    ...slashCommandHandlers(['slash:mcp'], { onOpenMcp: () => setMcpOpen(true) }),
  }), [commandActions])

  // Name-prefix matches rank first (the Tab target reads left-to-right), then
  // name/description substring matches — case-insensitive, like Claude's picker.
  const matches = useMemo(() => {
    if (!trigger) return []
    const source = trigger.kind === 'resource'
      ? entrySource.filter((entry) => entry.kind === 'resource')
      : entrySource.filter((entry) => entry.kind !== 'resource')
    return rankEntries(filterRunnable(source, localCommandActions), trigger.query)
  }, [trigger, entrySource, localCommandActions])

  // While ANOTHER resolver is showing — a route decision, or the scope menu —
  // that resolver owns the surface AND the keys, so this menu stands down
  // entirely (typing clears the route App-side, which brings it straight back).
  // Gate on scopeMenu.shown, NOT scopeOpen: useExit holds the scope resolver
  // mounted for its 180 ms exit fade after scopeOpen flips false, so gating on
  // scopeOpen reopens this menu mid-fade and puts two listboxes on screen at
  // once. scopeMenu.shown covers both the open and the fading state.
  const menuOpen = !!trigger && !menuDismissed && !routeActive && !scopeMenu.shown

  // Slice 10b/10c: the act/find resolver rows, filtered from what is already
  // typed. `trigger` (the "/" and "@" pickers) still owns the well whenever
  // it fires — a leading "/" always means "run a tool", scope or no scope —
  // so this resolver only takes over when no picker trigger is active.
  const paletteRows = useMemo(() => (
    activeScope === 'act' && !trigger ? [
      ...actionPaletteRows(paletteActions, value),
      ...toolArtifactRows(filterRunnable(tools, localCommandActions), value),
      ...versionArtifactRows(versionsData, value),
      ...sessionArtifactRows(sessionsData, value),
    ] : []
  ), [activeScope, trigger, paletteActions, tools, localCommandActions, versionsData, sessionsData, value])
  const objectMatches = drawingObjectRows(drawingObjects?.index, value, MAX_ARTIFACT_ROWS_PER_KIND + 1)
  const projectMatches = projectArtifactRows(projectsData, value, MAX_ARTIFACT_ROWS_PER_KIND + 1)
  const findRows = activeScope === 'find' && !trigger ? [
    ...objectMatches.slice(0, MAX_ARTIFACT_ROWS_PER_KIND),
    ...projectMatches.slice(0, MAX_ARTIFACT_ROWS_PER_KIND),
    ...findResultRows(findResults),
  ] : []
  const deterministicRows = (activeScope === 'act' ? paletteRows : activeScope === 'find' ? findRows : []).map((row) => {
    if (row.kind === 'drawing-object' || row.kind === 'action' || row.kind === 'tool' || row.kind === 'command') return row
    return { ...row, disabled: true, reason: 'Open this item from its project or history view.' }
  })
  const scopeRows = value.trim() && !value.startsWith('/') && !trigger
    ? [...deterministicRows, { kind: 'ask', id: 'ask-opt', label: `Ask Leaf: "${value}"` }]
    : deterministicRows
  // NOT gated on scopeMenu.shown (unlike menuOpen above): activeScope is set
  // in the SAME tick pickScope closes the scope picker, so gating on the
  // picker's own 180 ms exit fade left this palette dark for that whole
  // window — a real defect an assertion caught (std/palette-search-s10bc
  // continuation judgment), not a style choice to preserve. The picker's own
  // render below drops out on `!activeScope` instead, so the two never
  // double-render.
  const scopeMenuOpen = (activeScope === 'find' || activeScope === 'act') && !scopeOpen && !trigger && !menuDismissed && !routeActive

  // Any edit re-arms a dismissed menu and re-anchors the highlight. The
  // credential refusal is retired by the controller's own setPrompt, which the
  // same keystroke reaches, so a notice never outlives the text it was about.
  useEffect(() => { setMenuDismissed(false); setMenuIdx(0); setPaletteIdx(0) }, [value])
  const idx = Math.min(menuIdx, Math.max(0, matches.length - 1))
  const paletteIdxClamped = Math.min(paletteIdx, Math.max(0, scopeRows.length - 1))

  // Tab: complete the name into the input (trailing space closes the menu and
  // starts args mode). Enter: complete and hand off to dispatch in one act.
  const changePrompt = (nextValue, nextCaret = String(nextValue ?? '').length) => {
    setAttachmentError(null)
    historyRef.current = setPromptHistoryValue(historyRef.current, nextValue)
    setCaret(nextCaret)
    onChange(nextValue)
  }
  // allowSecretOnce is the "Send anyway" click's authorisation, carried as a
  // PARAMETER on this one dispatch. Nothing here remembers it, so a click the
  // host short-circuits authorises exactly nothing.
  const dispatchPrompt = (override, { allowSecretOnce = false } = {}) => {
    const sent = typeof override === 'string' ? override : value
    if (sent.trim() && !routing && !runDisabled) {
      historyRef.current = appendPromptHistory(historyRef.current, sent, sessionId)
    }
    const dispatched = onDispatch(override, { images: attachments, allowSecretOnce })
    return Promise.resolve(dispatched).then((result) => {
      if (result?.status === 202) clearAttachments()
      return result
    })
  }
  const startDrawingUpload = (file) => {
    if (!allowDrawings || !file) return
    setDropErr(null)
    setUploadNoticeDismissed(false)
    if (!drawingUpload) {
      const name = typeof file.name === 'string' && file.name.trim() ? file.name.trim() : 'drawing'
      setDropFallbackNotice(`Uploading ${name}. It will open here when ready.`)
    } else {
      setDropFallbackNotice(null)
    }
    onUploadDrawing(file)
  }
  const onPaste = (e) => {
    if (allowDrawings) {
      const pastedDrawing = clipboardFiles(e.clipboardData).find((file) => isDrawingFile(file, drawingAccepted))
      if (pastedDrawing) {
        e.preventDefault()
        startDrawingUpload(pastedDrawing)
        return
      }
    }
    if (!imageAttachmentsEnabled) {
      const items = Array.from(e.clipboardData?.items || [])
      const hasText = !!e.clipboardData?.getData?.('text/plain')?.trim()
      if (!hasText && items.some((item) => item.kind === 'file' && isAttachableImage(item))) {
        e.preventDefault()
        setAttachmentError('Image paste is available in the assistant reply box.')
        return
      }
      setAttachmentError(null)
      return
    }
    const result = clipboardImagesToAttachments(e.clipboardData?.items, attachments)
    if (result.error || result.attachments.length) e.preventDefault()
    attachImages(result)
  }
  // Paste, drop and the "+ add" picker all land here with the cap gate's
  // verdict: an error is shown and nothing is attached, never a partial set.
  const attachImages = (result) => {
    if (result.error) { setAttachmentError(result.error); return }
    if (!result.attachments.length) return
    setAttachmentError(null)
    setAttachments((current) => [...current, ...result.attachments.map((image) => {
      const thumbnailUrl = URL.createObjectURL(image.file)
      attachmentUrlsRef.current.add(thumbnailUrl)
      return { ...image, id: `${Date.now()}-${Math.random()}`, thumbnailUrl }
    })])
  }
  const attachImageFiles = (files) => {
    attachImages(clipboardImagesToAttachments(filesAsItems(files), attachments))
  }
  const onPickFiles = (e) => {
    const files = [...(e.target.files || [])]
    // Clear the input so picking the same file again still fires onChange.
    e.target.value = ''
    if (!files.length) return
    if (allowDrawings) {
      const classified = classifyComposerFiles(files, {
        allowDrawings: true,
        allowImages: imageAttachmentsEnabled,
        drawingAccepted,
      })
      if (classified.images.length) attachImageFiles(classified.images)
      if (classified.drawings.length) startDrawingUpload(classified.drawings[0])
      if (classified.error) setAttachmentError(classified.error)
      else if (classified.drawings.length > 1) setDropErr('One drawing imports at a time. Uploading the first selected file.')
      return
    }
    const images = files.filter(isAttachableImage)
    if (images.length) attachImageFiles(images)
    else setAttachmentError('Only PNG, JPEG, WebP or GIF images can be attached.')
  }
  const removeAttachment = (id) => setAttachments((current) => {
    const found = current.find((image) => image.id === id)
    releaseAttachment(found)
    return current.filter((image) => image.id !== id)
  })
  const complete = (t) => {
    if (!trigger) return
    const insertion = t.kind === 'resource' ? t.insertionText : `/${t.name} `
    const next = replacePickerTrigger(value, trigger, insertion)
    setMenuDismissed(true)
    changePrompt(next, trigger.start + insertion.length)
  }
  const pick = (t) => {
    // A command runs its own handler — it is not a tool, so routing it through
    // onDispatch would send "/stop" to the prompt router as if the tenant had
    // a tool by that name. filterRunnable guarantees the handler exists.
    if (t.kind === 'command') {
      changePrompt('')
      const run = localCommandActions[t.client_action]
      if (typeof run === 'function') run(t)
      return
    }
    if (trigger) {
      const insertion = t.kind === 'resource' ? t.insertionText : `/${t.name} `
      const next = replacePickerTrigger(value, trigger, insertion)
      setMenuDismissed(true)
      changePrompt(next, trigger.start + insertion.length)
      if (t.kind === 'resource') return
      dispatchPrompt(`/${t.name}`)
    }
  }

  const onKeyDown = (e) => {
    if (isCompositionKey(e)) return
    if (onTogglePlanMode && e.key === 'Tab' && e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey) {
      e.preventDefault()
      if (!e.repeat) onTogglePlanMode()
      return
    }
    // Slice 10b/10c: the act/find resolver takes the SAME arrow/Enter/Esc
    // keys the "/" picker uses (menuOpen below) — the two never overlap
    // (scopeMenuOpen stands down the instant `trigger` fires), so this
    // branch only ever runs when the "/" menu isn't already open.
    if (scopeMenuOpen && !menuOpen && !e.isComposing) {
      if (e.key === 'ArrowDown' && scopeRows.length > 0) {
        e.preventDefault(); setPaletteIdx((paletteIdxClamped + 1) % scopeRows.length); return
      }
      if (e.key === 'ArrowUp' && scopeRows.length > 0) {
        e.preventDefault(); setPaletteIdx((paletteIdxClamped - 1 + scopeRows.length) % scopeRows.length); return
      }
      if (e.key === 'Tab' && !e.shiftKey && scopeRows.at(-1)?.kind === 'ask') {
        e.preventDefault(); setPaletteIdx(scopeRows.length - 1); return
      }
      if (e.key === 'Enter' && !e.shiftKey && scopeRows[paletteIdxClamped]) {
        e.preventDefault(); runPaletteRow(scopeRows[paletteIdxClamped]); return
      }
    }
    if (menuOpen && !e.isComposing) { // IME candidate navigation keeps its keys
      if (e.key === 'ArrowDown' && matches.length > 0) {
        e.preventDefault(); setMenuIdx(Math.min(idx + 1, matches.length - 1)); return
      }
      if (e.key === 'ArrowUp' && matches.length > 0) {
        e.preventDefault(); setMenuIdx(Math.max(idx - 1, 0)); return
      }
      if (e.key === 'Tab' && matches[idx]) {
        e.preventDefault(); complete(matches[idx]); return
      }
      if (e.key === 'Enter' && !e.shiftKey && matches[idx]) {
        e.preventDefault(); pick(matches[idx]); return
      }
    }
    // Ctrl+J is the terminal client's newline-in-any-terminal escape hatch;
    // honoured here so the same muscle memory works in the browser well.
    if (e.key === 'j' && e.ctrlKey && !e.isComposing) {
      e.preventDefault()
      insertNewline(e.target)
      return
    }
    if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && !e.isComposing) {
      const result = historyKeydown(historyRef.current, {
        key: e.key,
        value,
        selectionStart: e.target.selectionStart,
        sessionId,
      })
      historyRef.current = result.state
      if (result.handled) {
        e.preventDefault()
        changePrompt(result.value)
        requestAnimationFrame(() => {
          try { e.target.setSelectionRange(result.selectionStart, result.selectionStart) } catch { /* detached */ }
        })
        return
      }
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { // isComposing: IME confirm-Enter must not dispatch
      // The resolver / decision strip owns Enter — but we must still swallow
      // it. An <input> had no default to suppress; a <textarea> inserts a
      // newline, so returning bare would type into the prompt during the
      // resolver's own handoff (including RoutePanel's ~350 ms cooldown, where
      // it also declines the key).
      if (routeActive || scopeOpen) { e.preventDefault(); return }
      e.preventDefault()
      dispatchPrompt()
    }
    // Shift+Enter deliberately falls through: the textarea inserts the newline
    // itself, so the caret lands where the user expects without us rebuilding
    // the value (which would strand the cursor at the end).
  }

  // Ctrl+J has no native newline behavior to fall through to, so splice one in
  // at the caret and restore the selection on the next frame.
  const insertNewline = (el) => {
    if (!el || typeof el.selectionStart !== 'number') { changePrompt(`${value}\n`); return }
    const start = el.selectionStart
    const end = el.selectionEnd
    changePrompt(`${value.slice(0, start)}\n${value.slice(end)}`)
    requestAnimationFrame(() => {
      try { el.setSelectionRange(start + 1, start + 1) } catch { /* detached */ }
    })
  }

  const openScope = (idx) => { setScopePicked(false); setScopeIdx(idx); setScopeOpen(true) }
  const pickScope = (s) => {
    setScopePicked(true)
    setScopeOpen(false)
    if (s.lane === 'build') { setActiveScope(null); focusPrompt(); onOpenAuthor?.({ images: attachments }); return }
    // Slice 10b/10c: find/act now resolve to a real resolver (the palette or
    // the search results) instead of just returning focus to a blank
    // composer. Reselecting the SAME scope while it is already active is a
    // toggle-off, matching the scope chip's own aria-expanded convention.
    setActiveScope((current) => (current === s.id ? null : s.id))
    focusPrompt()
  }
  const runPaletteRow = (row) => {
    if (row.disabled) return
    if (row.kind === 'ask') { dispatchPrompt(); return }
    const labels = {
      scope: activeScope,
      row_kind: row.kind,
      query_hash: digest(value.trim()),
      ...(row.kind === 'action'
        ? (byId(row.id) ? { action_id: row.id } : { action_id: 'unregistered', row_hash: digest(row.id) })
        : { row_hash: digest(row.id) }),
    }
    if (liveCallsAllowed && !mock) trackUsage('palette.pick', labels)
    if (row.kind === 'drawing-object') { drawingObjects?.focus(row.id); return }
    if (row.kind === 'action') { row.onSelect?.(); changePrompt(''); setActiveScope(null); return }
    if (row.kind === 'command') { pick(row.entry); setActiveScope(null); return }
    if (row.kind !== 'tool') return
    changePrompt(`/${row.label} `)
    setActiveScope(null)
  }

  // S27: the bar's three resolvers own Escape through the one owner stack
  // (menu layer). Each closes ONLY itself, and the stack consumes the key so
  // the global ladder never also fires. They never overlap (the act/find
  // palette stands down while the "/" menu or the scope picker is up).
  useEscapeOwner('prompt-slash-menu', menuOpen, () => setMenuDismissed(true), { layer: 'menu', scope: rootRef })
  useEscapeOwner('prompt-palette', scopeMenuOpen && !menuOpen, () => setActiveScope(null), { layer: 'menu', scope: rootRef })
  useEscapeOwner('prompt-scope-menu', scopeOpen, () => { setScopeOpen(false); focusPrompt() }, { layer: 'menu', scope: rootRef })
  useEscapeOwner('prompt-mcp-panel', mcpOpen, () => { setMcpOpen(false); focusPrompt() }, { layer: 'menu', scope: rootRef })

  // Scope resolver keys (capture, so the app's global Enter ladder stands
  // down while the menu is open) + outside-click close — the ProjectSwitcher
  // popover's pattern.
  useEffect(() => {
    if (!scopeOpen) return undefined
    const onDoc = (e) => { if (rootRef.current && !rootRef.current.contains(e.target)) setScopeOpen(false) }
    const onKey = (e) => {
      if (isCompositionKey(e)) return
      if (e.key === 'ArrowDown') { e.preventDefault(); setScopeIdx((i) => Math.min(i + 1, SCOPES.length - 1)); return }
      if (e.key === 'ArrowUp') { e.preventDefault(); setScopeIdx((i) => Math.max(i - 1, 0)); return }
      if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); pickScope(SCOPES[scopeIdx]) }
    }
    document.addEventListener('mousedown', onDoc)
    window.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      window.removeEventListener('keydown', onKey, true)
    }
  }, [scopeOpen, scopeIdx]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (drawingUpload?.busy || drawingUpload?.error || drawingUpload?.attachError) {
      setUploadNoticeDismissed(false)
    }
  }, [drawingUpload?.busy, drawingUpload?.error, drawingUpload?.attachError])

  // --- G2 drop catcher -----------------------------------------------------
  const acceptsDrag = (dataTransfer) => {
    const types = [...(dataTransfer?.types || [])]
    return types.includes('Files') || !!dataTransfer?.files?.length || ((imageAttachmentsEnabled || allowDrawings) && types.length === 0)
  }
  const onDragEnter = (e) => {
    // Some drags withhold file metadata until the drop. Show a hint
    // for those without cancelling the native handling of text selections.
    if (!acceptsDrag(e.dataTransfer)) return
    e.preventDefault()
    dragDepth.current += 1
    setDragging(true)
  }
  const onDragOver = (e) => {
    if (!acceptsDrag(e.dataTransfer)) return
    e.preventDefault()
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
  }
  const onDragLeave = () => {
    dragDepth.current = Math.max(0, dragDepth.current - 1)
    if (dragDepth.current === 0) setDragging(false)
  }
  const onDrop = (e) => {
    dragDepth.current = 0
    setDragging(false)
    const files = [...(e.dataTransfer?.files || [])]
    if (!files.length) return
    e.preventDefault()
    if (!allowDrawings) {
      // S22: with image attachments on, the images in a drop become chips and
      // only the rest reaches G2 ingest. A drop of nothing but images is done.
      const images = imageAttachmentsEnabled ? files.filter(isAttachableImage) : []
      if (images.length) {
        attachImageFiles(images)
        if (images.length === files.length) return
      }
      // This bar has no drawing upload action. Point to the supported control.
      setDropErr(humanizeError('Files cannot be uploaded here. Use the drawing upload control.'))
      return
    }
    const classified = classifyComposerFiles(files, {
      allowDrawings: true,
      allowImages: imageAttachmentsEnabled,
      drawingAccepted,
    })
    if (classified.images.length) attachImageFiles(classified.images)
    if (classified.drawings.length) startDrawingUpload(classified.drawings[0])
    if (classified.error) {
      setDropErr(classified.error)
    } else if (classified.drawings.length > 1) {
      setDropErr('One drawing imports at a time. Uploading the first dropped file.')
    } else if (classified.drawings.length || classified.images.length) {
      setDropErr(null)
    }
  }

  const uploadNotice = !uploadNoticeDismissed && drawingUpload && drawingUpload.active !== false
    ? composerDrawingStatus(drawingUpload)
    : (!uploadNoticeDismissed && dropFallbackNotice ? { kind: 'busy', text: dropFallbackNotice, canRetry: false } : null)

  return (
    <>
      {uploadNotice && (
        <div
          className={uploadNotice.kind === 'error' ? 'strip-failed enter' : 'strip-decision enter'}
          role={uploadNotice.kind === 'error' ? 'alert' : 'status'}
          data-testid="composer-upload-status"
        >
          <span className={uploadNotice.kind === 'error' ? 'dot red' : uploadNotice.kind === 'busy' ? 'dot live pulse' : 'dot'} aria-hidden="true" />
          <span className="strip-sentence">{uploadNotice.text}</span>
          {uploadNotice.kind === 'busy' && typeof drawingUpload?.onCancel === 'function' && (
            <button type="button" className="chip-neutral" onClick={() => { setUploadNoticeDismissed(true); setDropFallbackNotice(null); drawingUpload.onCancel(); focusPrompt() }}>Cancel</button>
          )}
          {uploadNotice.canRetry && typeof drawingUpload?.onRetryAttach === 'function' && (
            <button type="button" className="chip-act" onClick={drawingUpload.onRetryAttach}>Retry</button>
          )}
          {uploadNotice.kind !== 'busy' && (
            <button type="button" className="chip-act" onClick={() => { setUploadNoticeDismissed(true); setDropFallbackNotice(null); drawingUpload?.onDismiss?.(); focusPrompt() }}>Dismiss</button>
          )}
        </div>
      )}
      {dropErr && (
        <div className="strip-failed enter" role="alert" data-testid="composer-drop-error">
          <span className="dot red" aria-hidden="true" />
          <span className="strip-sentence">
            {dropErr}
            {!allowDrawings && <span className="dim"> · nothing was uploaded</span>}
          </span>
          <button type="button" className="chip-act" onClick={() => { setDropErr(null); focusPrompt() }}>Dismiss</button>
        </div>
      )}
      <div
        className={withAlias(`bar${dragging ? ' drag' : ''}${commandLine ? ' bar-command-line' : ''}`, classNames.bar)}
        data-tour="command-bar"
        data-dragging={dragging ? 'true' : undefined}
        data-wrapped={wrapped ? 'true' : undefined}
        ref={rootRef}
        onDragEnter={dropIngestEnabled ? onDragEnter : undefined}
        onDragOver={dropIngestEnabled ? onDragOver : undefined}
        onDragLeave={dropIngestEnabled ? onDragLeave : undefined}
        onDrop={dropIngestEnabled ? onDrop : undefined}
      >
        {dragging && (
          <div className="bar-drop-hint" role="status" data-testid="composer-drop-hint">
            {composerDropHint({
              allowDrawings,
              allowImages: imageAttachmentsEnabled,
              drawingAccepted,
              targetLabel: drawingUpload?.targetName || null,
            })}
          </div>
        )}
        {menuOpen && (
          <ul className="resolver slash-menu" id="slash-menu-listbox" role="listbox" aria-label="Tool commands">
            <li className="resolver-header" role="presentation">
              {matches.length > 0
                ? <>{trigger.kind === 'resource' ? 'MCP servers · Tab inserts · Enter picks' : 'Tools · Tab completes · Enter picks. You still confirm before it runs'}</>
                : <>{trigger.kind === 'resource' ? 'No MCP servers mounted.' : <>No tool matches “/{afterSlash}”. Keep typing, or Esc to close</>}</>}
            </li>
            {matches.map((t, i) => {
              const isWrite = isWriteTool(t)
              return (
                <li
                  key={t.name}
                  id={`slash-opt-${i}`}
                  className={`pb-result resolver-row ${i === idx ? 'active' : ''}`}
                  data-kind={t.kind || 'tool'}
                  role="option"
                  aria-selected={i === idx}
                  onMouseEnter={() => setMenuIdx(i)}
                  onMouseDown={(e) => e.preventDefault()} // keep the input focused
                  onClick={() => pick(t)}
                >
                  {/* The SAME glyph the ribbon shows for this tool (one record,
                      one icon) — decorative, aria-hidden inside CockpitIcon, so
                      the row's accessible name is still the `.label` text
                      below. Resource rows (@mounts) are servers, not tools, and
                      carry no icon. The read/write dot stays exactly where it
                      is: it is the money-relevant signal, not decoration. */}
                  {t.kind !== 'resource' && (
                    <CockpitIcon id={t.icon || ''} fallback={t.name} size="small" />
                  )}
                  <span className={isWrite ? 'dot square' : 'dot'} aria-hidden="true" />
                  <span className="label">
                    <span className="route-tool">{t.kind === 'resource' ? `@${t.name}:` : `/${t.name}`}</span>
                    {t.description && <span className="dim"> · {t.description}</span>}
                  </span>
                  {/* Kind first when the registry supplied one: a picker that
                      mixes commands, skills and tools has to say which is
                      which. Tools keep their read/write reading, which is the
                      money-relevant distinction. */}
                  <span className="count">
                    {/* "server", not "resource": these entries are MCP server
                        roots. Resource enumeration needs a harness proxy that
                        does not exist yet, so labelling them `resource` claimed
                        a capability this release does not ship (review round 2). */}
                    {t.kind === 'resource' ? 'server' : (t.kind && t.kind !== 'tool' ? t.kind : (isWrite ? 'write' : 'read'))}
                  </span>
                  {i === idx && <kbd className="dp-keycap">Tab</kbd>}
                </li>
              )
            })}
          </ul>
        )}
        {scopeMenuOpen && activeScope === 'act' && (
          <ul className="resolver act-palette" id="act-palette-listbox" role="listbox" aria-label="Actions and artifacts">
            <li className="resolver-header" role="presentation">
              {deterministicRows.length > 0
                ? 'Actions · Enter chooses an available item'
                : <>No action or artifact matches {value ? `“${value}”` : 'anything yet. Keep typing'}</>}
            </li>
            {actLoading && <li className="resolver-header" role="status">Loading saved items…</li>}
            {actError && <li className="resolver-header" role="alert">{actError} <button type="button" onClick={() => { setLoadAttempt((n) => n + 1); focusPrompt() }}>Retry</button></li>}
            {scopeRows.map((row, i) => (
              <Fragment key={`${row.kind}:${row.id}`}>
              {row.kind !== 'ask' && (i === 0 || scopeRows[i - 1].kind !== row.kind) && (
                <li className="resolver-header" role="presentation">{PALETTE_GROUP_LABELS[row.kind] || row.kind}</li>
              )}
              <li
                key={`${row.kind}:${row.id}`}
                id={row.kind === 'ask' ? 'ask-opt' : `act-opt-${i}`}
                className={`pb-result resolver-row ${i === paletteIdxClamped ? 'active' : ''}${row.disabled ? ' disabled' : ''}`}
                data-kind={row.kind}
                role="option"
                aria-label={row.kind === 'ask' ? 'Ask Leaf' : undefined}
                aria-description={row.kind === 'ask' ? value : undefined}
                aria-selected={i === paletteIdxClamped}
                aria-disabled={row.disabled || undefined}
                onMouseEnter={() => setPaletteIdx(i)}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => runPaletteRow(row)}
              >
                {row.kind === 'action' && <CockpitIcon id={row.icon || ''} fallback={row.label} size="small" />}
                <span className={row.disabled ? 'dot hollow' : 'dot'} aria-hidden="true" />
                <span className="label">
                  {row.label}
                  {/* Honesty ladder (hard rule 1): a disabled row's exact
                      reason string, never a dash, never silence. */}
                  {row.disabled && <span className="dim"> · unavailable: {row.reason || 'This action is not available right now.'}</span>}
                  {row.kind !== 'action' && row.description && <span className="dim"> · {row.description}</span>}
                </span>
                {row.kind !== 'ask' && <span className="count">{row.kind}</span>}
                {row.kind === 'action' && row.kbd && <kbd className="dp-keycap">{row.kbd}</kbd>}
              </li>
              </Fragment>
            ))}
          </ul>
        )}
        {scopeMenuOpen && activeScope === 'find' && (
          <ul className="resolver find-results" id="find-results-listbox" role="listbox" aria-label="Search results">
            <li className="resolver-header" role="presentation">
              {!liveCallsAllowed || mock
                ? 'Sign in to search your projects.'
                : !value.trim()
                ? 'Type to search drawing objects, projects, versions, sessions and tools'
                : findLoading || projectsLoading ? 'Searching…'
                : findError ? 'Search is unavailable.'
                : deterministicRows.length > 0
                  ? `${deterministicRows.length} result${deterministicRows.length === 1 ? '' : 's'} · Enter chooses an available item`
                  : `No results for “${value}”`}
            </li>
            {(findError || projectsError) && <li className="resolver-header" role="alert">{findError || projectsError} <button type="button" onClick={() => { setLoadAttempt((n) => n + 1); focusPrompt() }}>Retry</button></li>}
            {scopeRows.map((row, i) => (
              <Fragment key={`${row.kind}:${row.id}`}>
              {row.kind !== 'ask' && (i === 0 || scopeRows[i - 1].kind !== row.kind) && (
                <li className="resolver-header" role="presentation">{PALETTE_GROUP_LABELS[row.kind] || row.kind}</li>
              )}
              <li
                key={`${row.kind}:${row.id}`}
                id={row.kind === 'ask' ? 'ask-opt' : `find-opt-${i}`}
                className={`pb-result resolver-row ${i === paletteIdxClamped ? 'active' : ''}`}
                data-kind={row.kind}
                role="option"
                aria-label={row.kind === 'ask' ? 'Ask Leaf' : undefined}
                aria-description={row.kind === 'ask' ? value : undefined}
                aria-selected={i === paletteIdxClamped}
                aria-disabled={row.disabled || undefined}
                onMouseEnter={() => setPaletteIdx(i)}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => runPaletteRow(row)}
              >
                <span className="dot hollow" aria-hidden="true" />
                <span className="label">
                  {row.label}
                  {row.disabled && <span className="dim"> · unavailable: {row.reason}</span>}
                  {row.description && <span className="dim"> · {row.description}</span>}
                </span>
                {row.kind !== 'ask' && <span className="count">{row.kind}</span>}
              </li>
              </Fragment>
            ))}
            {objectMatches.length > MAX_ARTIFACT_ROWS_PER_KIND && <li className="resolver-header" role="presentation">More drawing objects match. Keep typing to narrow the results.</li>}
            {projectMatches.length > MAX_ARTIFACT_ROWS_PER_KIND && <li className="resolver-header" role="presentation">More projects match. Keep typing to narrow the results.</li>}
          </ul>
        )}
        {mcpOpen && (
          <div className="resolver mcp-panel" role="status" aria-label="Mounted MCP servers">
            <div className="resolver-header">Connected services <EscCap type="button" onClick={() => { setMcpOpen(false); focusPrompt() }} label="Close" /></div>
            {mountedServices.length > 0 ? mountedServices.map((server) => (
              <div className="resolver-row" key={server.name}>
                <span className="lbar" aria-hidden="true" />
                <span className="dot hollow" aria-hidden="true" />
                <span className="label"><span className="route-tool">{server.name}</span>{server.description && <span className="dim"> · {server.description}</span>}</span>
              </div>
            )) : <div className="resolver-row"><span className="label">No connected services.</span></div>}
            <div className="resolver-header">You confirm before a tool runs.</div>
          </div>
        )}
        <div className={withAlias('bar-input', classNames.wrap)}>
          <span className="bar-caret" aria-hidden="true">{commandLine ? armedAsk || 'Command:' : '›'}</span>
          {/* A textarea, not an input: Shift+Enter (and Ctrl+J) must be able to
              put a real newline in the buffer — an <input> silently cannot hold
              one, so the existing `!e.shiftKey` dispatch guard was only ever
              half the feature. rows=1 plus the autogrow below keeps the 40 px
              single-line well until the text actually needs a second row. */}
          <textarea
            ref={setFieldRef}
            rows={1}
            // The well's styling hangs off `.bar-input input` (an ELEMENT
            // selector), so a <textarea> matches none of it — width, border
            // reset, background, colour, font and the 16 px mobile zoom guard
            // all vanish without this class. styles.css already carries the
            // `.bar-field` alternate for exactly this swap.
            className={withAlias('bar-field', classNames.input)}
            value={value}
            onChange={(e) => changePrompt(e.target.value, e.target.selectionStart)}
            onSelect={(e) => setCaret(e.target.selectionStart)}
            onCompositionStart={() => setIsComposing(true)}
            onCompositionEnd={() => setIsComposing(false)}
            onPaste={onPaste}
            onKeyDown={onKeyDown}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            placeholder={placeholder !== undefined ? placeholder : commandLine ? armedAsk || 'Command or prompt (/ for tools)' : 'Find, act, or build… ( / for tools)'}
            spellCheck={false}
            aria-label="Command bar"
            data-testid="command-bar"
            role="combobox"
            aria-autocomplete="list"
            aria-expanded={menuOpen || scopeMenuOpen}
            aria-controls={menuOpen
              ? 'slash-menu-listbox'
              : scopeMenuOpen ? (activeScope === 'act' ? 'act-palette-listbox' : 'find-results-listbox') : undefined}
            aria-activedescendant={menuOpen && matches[idx]
              ? `slash-opt-${idx}`
              : scopeMenuOpen && scopeRows[paletteIdxClamped]
                ? scopeRows[paletteIdxClamped].kind === 'ask' ? 'ask-opt' : `${activeScope === 'act' ? 'act-opt' : 'find-opt'}-${paletteIdxClamped}`
                : undefined}
            style={{ resize: 'none', overflowY: 'auto' }}
          />
        </div>
        {aiControls && <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 8, padding: '0 13px 9px',
          color: 'var(--muted)', font: '12px var(--font-label)' }}>{aiControls}</div>}
        {starter && !value.trim() && (
          <button type="button" className="chip-neutral" data-testid="prompt-starter" onClick={() => {
            starterSelectionRef.current = starter
            changePrompt(starter.text)
          }}>{starter.label}</button>
        )}
        {secretRefusal && (
          <div className="bar-secret-notice" role="alert" data-testid="secret-notice">
            <span className="dot red" aria-hidden="true" />
            <span className="strip-sentence" data-testid="secret-notice-reason">{secretRefusal.reason}</span>
            {/* At most a four-character shape prefix behind a fixed bullet run
                (maskForNotice). This is the ONLY place any character of the
                pasted credential is rendered, and it is never the entropy. */}
            <span className="dim" data-testid="secret-notice-mask">{secretRefusal.masked}</span>
            {secretRefusal.overridable && (
              <button
                type="button"
                className="chip-neutral"
                data-testid="secret-send-anyway"
                // Re-issues the SAME dispatch with the override as a call
                // parameter. Nothing is armed, so a click the host
                // short-circuits evaporates instead of latching open for the
                // next unrelated Enter. That is the round-3 fix, and it is why
                // this button needs no disabled set wider than the bar's own.
                disabled={routing}
                onClick={() => dispatchPrompt(undefined, { allowSecretOnce: true })}
              >
                Send anyway
              </button>
            )}
          </div>
        )}
        {(attachmentError || attachments.length > 0) && (
          <div className="converse-note" role={attachmentError ? 'alert' : undefined}>
            {attachmentError && <span className="dim">{humanizeError(attachmentError)}</span>}
            {attachments.map((image) => {
              const name = attachmentName(image)
              const size = formatAttachmentSize(image.bytes)
              return (
                <span
                  key={image.id}
                  className="chip-neutral attachment-chip"
                  data-testid="attachment-chip"
                  title={`${name}, ${size}`}
                  style={{ display: 'inline-flex', alignItems: 'center', gap: 6, marginLeft: 6, cursor: 'default', maxWidth: 260 }}
                >
                  <img src={image.thumbnailUrl} alt="Pending image attachment" width="18" height="18" style={{ objectFit: 'cover', borderRadius: 2 }} />
                  <span data-testid="attachment-name" style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: 0 }}>{name}</span>
                  <span className="dim" data-testid="attachment-size">{size}</span>
                  <button
                    type="button"
                    onClick={() => removeAttachment(image.id)}
                    aria-label={`Remove image attachment ${name}`}
                    title="Remove"
                    style={{ appearance: 'none', background: 'none', border: 0, padding: 0, color: 'inherit', font: 'inherit', cursor: 'pointer', lineHeight: 1 }}
                  >
                    ×
                  </button>
                </span>
              )
            })}
          </div>
        )}
        <div className="bar-controls">
          {onTogglePlanMode && <PlanToggle pressed={planMode} onToggle={onTogglePlanMode} />}
          <button
            type="button"
            className="bar-add"
            style={{ display: 'inline-flex' }}
            onClick={() => openScope(2)}
            aria-label="Add: build a new capability or project source"
            title="Add: build a new capability or project source"
          >
            +
          </button>
          {contextChips.length > 0 && (
            <div className="bar-context-list">
              {totalSelectedCount > 1 && (
                <span className="bar-context-count" data-testid="bar-context-count" title={`${totalSelectedCount} selected`}>
                  {totalSelectedCount} selected
                </span>
              )}
              {contextChips.map((record) => (
                <button type="button" key={record.id} className="chip-neutral bar-context"
                  style={{ background: 'var(--surface-2, rgba(128,128,128,.12))' }}
                  title={record.name}
                  aria-label={`Remove context: ${record.name}`}
                  onClick={() => removeContext(record.id)}
                  onKeyDown={(e) => {
                    if (e.key !== 'Backspace') return
                    e.preventDefault(); e.stopPropagation(); removeContext(record.id)
                    rootRef.current?.querySelector('.bar-field')?.focus()
                  }}
                >{record.name}</button>
              ))}
            </div>
          )}
          <button
            type="button"
            className="bar-scope"
            style={{ display: 'inline-flex' }}
            onClick={() => (scopeOpen ? setScopeOpen(false) : openScope(0))}
            aria-expanded={scopeOpen}
            aria-haspopup="listbox"
          >
            {activeScope || 'scope'} ▾
          </button>
          {imageAttachmentsEnabled && (
            <>
              <button
                type="button"
                className="bar-scope bar-attach"
                style={{ display: 'inline-flex' }}
                onClick={() => fileInputRef.current?.click()}
                aria-label={allowDrawings ? 'Add drawing or image attachment' : 'Add image attachment'}
                title={allowDrawings ? 'Upload a DWG or DXF drawing, or attach a PNG, JPEG, WebP or GIF image' : 'Attach a PNG, JPEG, WebP or GIF image'}
              >
                + add
              </button>
              <input
                ref={fileInputRef}
                type="file"
                accept={attachAccept}
                multiple
                hidden
                data-testid="attachment-input"
                onChange={onPickFiles}
              />
            </>
          )}
          {projectSlot != null
            ? (typeof projectSlot === 'function' ? projectSlot(projectName) : projectSlot)
            : <span className="bar-proj">{projectName}</span>}
          {keycap != null
            ? (typeof keycap === 'function' ? keycap({ focused }) : keycap)
            : (focused ? <span className="key hot">Enter</span> : <span className="key">{modChord('K')}</span>)}
          {!hideRun && <button
            type="button"
            className={withAlias('chip-act', classNames.run)}
            onClick={() => dispatchPrompt()}
            disabled={runDisabled}
            title={disabledReason || undefined}
            aria-describedby={disabledReason ? runReasonId : undefined}
          >
            {routing ? routingLabel : runLabel}
          </button>}
          {disabledReason && (
            <span
              id={runReasonId}
              style={{
                position: 'absolute', width: 1, height: 1, padding: 0, margin: -1,
                overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap', border: 0,
              }}
            >
              {disabledReason}
            </span>
          )}
        </div>
        {scopeMenu.shown && !scopePicked && (scopeOpen || !activeScope) && (
          <div
            className={`resolver${scopeMenu.exiting ? ' exit' : ''}`}
            role="listbox"
            aria-label="Scope"
          >
            <div className="resolver-header">Choose what to do</div>
            {SCOPES.map((s, i) => (
              <div
                key={s.id}
                className={`resolver-row ${i === scopeIdx ? 'active' : ''}`}
                role="option"
                aria-selected={i === scopeIdx}
                onMouseEnter={() => setScopeIdx(i)}
                onClick={() => pickScope(s)}
              >
                <span className="lbar" aria-hidden="true" />
                <span className={laneDotClass(s.lane, hintLane === s.lane)} aria-hidden="true" />
                <span className="label">
                  {s.id}
                  <span className="dim"> · {s.desc}</span>
                </span>
                {i === scopeIdx && <span className="key hot">Enter</span>}
              </div>
            ))}
          </div>
        )}
      </div>
      {ENV_STUDIO_CONCEPT_C && <ProviderLine lastTurnUsage={lastTurnUsage} />}
    </>
  )
}
