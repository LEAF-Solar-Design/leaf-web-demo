// Composer well logic, parsed to DATA — the same split markdown.js/Markdown.jsx
// uses: pure functions live in a .js module so `node --test` can import them
// (a .jsx file cannot be loaded by the node test runner), and the component
// stays responsible only for turning that data into elements.

// Newline-based baseline; PromptBox also measures wrapped rows in the DOM.
// Past the row ceiling the textarea scrolls to preserve the viewport.
export const LINE_PX = 20
export const MAX_ROWS = 8
export const IMAGE_MEDIA_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif'])
export const MAX_IMAGES_PER_MESSAGE = 3
export const MAX_IMAGE_BYTES = 1024 * 1024
export const MAX_IMAGES_BYTES = 1024 * 1024
export const DRAWING_EXTENSIONS = Object.freeze(['.dwg', '.dxf'])
const IMAGE_FORMAT_LABELS = Object.freeze(['PNG', 'JPEG', 'WebP', 'GIF'])

function normalizedDrawingExtensions(accepted) {
  const list = Array.isArray(accepted) && accepted.length ? accepted : DRAWING_EXTENSIONS
  const out = list
    .map((item) => String(item || '').trim().toLowerCase())
    .filter((item) => item.startsWith('.') && item.length > 1)
  return out.length ? out : DRAWING_EXTENSIONS
}

function formatListOr(items) {
  const list = (items || []).filter(Boolean)
  if (list.length <= 1) return list[0] || ''
  if (list.length === 2) return `${list[0]} or ${list[1]}`
  return `${list.slice(0, -1).join(', ')}, or ${list[list.length - 1]}`
}

export function fileExtension(file) {
  const name = typeof file?.name === 'string' ? file.name.trim() : ''
  const dot = name.lastIndexOf('.')
  return dot > 0 && dot < name.length - 1 ? name.slice(dot).toLowerCase() : ''
}

// DWG and DXF files often arrive from the OS with an empty or
// application/octet-stream MIME type, so drawing checks match by extension.
export function isDrawingFile(file, accepted = DRAWING_EXTENSIONS) {
  if (!file) return false
  const ext = fileExtension(file)
  return Boolean(ext) && normalizedDrawingExtensions(accepted).includes(ext)
}

export function clipboardFiles(clipboardData) {
  const out = []
  const seen = new Set()
  const add = (file) => {
    if (!file || seen.has(file)) return
    seen.add(file)
    out.push(file)
  }
  for (const item of clipboardData?.items || []) {
    if (!item || item.kind !== 'file' || typeof item.getAsFile !== 'function') continue
    add(item.getAsFile())
  }
  for (const file of clipboardData?.files || []) add(file)
  return out
}

export function unsupportedComposerDropMessage({
  allowDrawings = false,
  allowImages = false,
  drawingAccepted = DRAWING_EXTENSIONS,
} = {}) {
  const drawingLabels = normalizedDrawingExtensions(drawingAccepted).map((ext) => ext.slice(1).toUpperCase())
  if (allowDrawings && allowImages) {
    return `Only ${formatListOr([...drawingLabels, ...IMAGE_FORMAT_LABELS])} files can be dropped here.`
  }
  if (allowDrawings) {
    return `Only ${formatListOr(drawingLabels)} files can be dropped here.`
  }
  if (allowImages) {
    return `Only ${formatListOr(IMAGE_FORMAT_LABELS)} images can be dropped here.`
  }
  return 'Files cannot be uploaded here. Use the drawing upload control.'
}

export function composerDropHint({
  allowDrawings = false,
  allowImages = false,
  drawingAccepted = DRAWING_EXTENSIONS,
  targetLabel = null,
} = {}) {
  const drawingLabels = normalizedDrawingExtensions(drawingAccepted).map((ext) => ext.slice(1).toUpperCase())
  const dest = targetLabel ? `upload to ${targetLabel}` : 'upload and open it'
  if (allowDrawings && allowImages) {
    return `Drop a ${formatListOr(drawingLabels)} drawing to ${dest}, or drop an image to attach.`
  }
  if (allowDrawings) {
    return `Drop a ${formatListOr(drawingLabels)} drawing to ${dest}.`
  }
  if (allowImages) {
    return 'Drop an image to attach. Upload drawing files with the drawing upload control.'
  }
  return 'Use the drawing upload control to upload a file.'
}

export function classifyComposerFiles(files, {
  allowDrawings = false,
  allowImages = false,
  drawingAccepted = DRAWING_EXTENSIONS,
} = {}) {
  const drawings = []
  const images = []
  const unsupported = []
  for (const file of files || []) {
    if (!file) continue
    if (allowDrawings && isDrawingFile(file, drawingAccepted)) {
      drawings.push(file)
    } else if (allowImages && IMAGE_MEDIA_TYPES.has(file.type)) {
      images.push(file)
    } else {
      unsupported.push(file)
    }
  }
  return {
    drawings,
    images,
    unsupported,
    error: unsupported.length
      ? unsupportedComposerDropMessage({ allowDrawings, allowImages, drawingAccepted })
      : null,
  }
}

export function composerDrawingStatus({
  busy = false,
  phase = 'idle',
  error = null,
  fileName = null,
  targetName = null,
  attachPhase = 'idle',
  attachError = null,
} = {}) {
  const name = typeof fileName === 'string' && fileName.trim() ? fileName.trim() : 'drawing'
  const failed = attachPhase === 'attach-failed' || phase === 'failed' || Boolean(attachError || error)
  if (failed) {
    return {
      kind: 'error',
      text: String(attachError || error || 'Drawing upload failed.'),
      canRetry: attachPhase === 'attach-failed',
    }
  }
  if (attachPhase === 'attaching') {
    return {
      kind: 'busy',
      text: targetName
        ? `Attaching ${name} to ${targetName}. It will open when ready.`
        : `Attaching ${name}. It will open when ready.`,
      canRetry: false,
    }
  }
  if (attachPhase === 'attached') {
    return {
      kind: 'ready',
      text: targetName ? `Attached ${name} to ${targetName}.` : `Attached ${name}.`,
      canRetry: false,
    }
  }
  if (phase === 'preparing') {
    return {
      kind: 'busy',
      text: 'Checking upload settings...',
      canRetry: false,
    }
  }
  if (phase === 'uploading') {
    return {
      kind: 'busy',
      text: targetName
        ? `Uploading ${name} to ${targetName}. It will attach when extraction finishes.`
        : `Uploading ${name}. It will open here when extraction finishes.`,
      canRetry: false,
    }
  }
  if (phase === 'extracting') {
    return {
      kind: 'busy',
      text: targetName
        ? `Extracting ${name} for ${targetName}. It will attach when ready.`
        : `Extracting ${name}. It will open here when ready.`,
      canRetry: false,
    }
  }
  if (phase === 'loading') {
    return {
      kind: 'busy',
      text: targetName ? `Loading ${name} for ${targetName}.` : `Opening ${name}.`,
      canRetry: false,
    }
  }
  if (busy) {
    return {
      kind: 'busy',
      text: targetName
        ? `Uploading ${name} to ${targetName}.`
        : `Uploading ${name}. It will open here when ready.`,
      canRetry: false,
    }
  }
  if (phase === 'ready') {
    return {
      kind: 'ready',
      text: `${name} is ready.`,
      canRetry: false,
    }
  }
  return null
}

export function base64SizeForBytes(bytes) {
  const size = Number(bytes)
  return Number.isFinite(size) && size > 0 ? 4 * Math.ceil(size / 3) : 0
}

// Clipboard parsing stays DOM-free. The component owns object URLs and the
// asynchronous FileReader step; this pure gate mirrors the server's caps.
export function clipboardImagesToAttachments(items, existing = []) {
  const candidates = []
  for (const item of items || []) {
    if (!item || item.kind !== 'file' || !IMAGE_MEDIA_TYPES.has(item.type)) continue
    const file = typeof item.getAsFile === 'function' ? item.getAsFile() : null
    if (!file || !IMAGE_MEDIA_TYPES.has(file.type || item.type)) continue
    candidates.push({ file, media_type: file.type || item.type, bytes: Number(file.size) || 0 })
  }
  if (!candidates.length) return { attachments: [], error: null }
  if ((existing?.length || 0) + candidates.length > MAX_IMAGES_PER_MESSAGE) {
    return { attachments: [], error: `At most ${MAX_IMAGES_PER_MESSAGE} images per message.` }
  }
  let total = (existing || []).reduce((sum, image) => sum + (Number(image.bytes) || 0), 0)
  for (const image of candidates) {
    if (image.bytes > MAX_IMAGE_BYTES) return { attachments: [], error: 'Each image must be 1MB or smaller.' }
    total += image.bytes
    if (total > MAX_IMAGES_BYTES) return { attachments: [], error: 'Images must total 1MB or smaller.' }
  }
  return { attachments: candidates, error: null }
}

export function imageDataUrl(image) {
  if (!image || !IMAGE_MEDIA_TYPES.has(image.media_type) || typeof image.data !== 'string') return null
  if (!image.data || image.data.length > base64SizeForBytes(MAX_IMAGE_BYTES)) return null
  return `data:${image.media_type};base64,${image.data}`
}

export function thumbnailImages(images, max = MAX_IMAGES_PER_MESSAGE) {
  return (images || []).slice(0, max).map(imageDataUrl).filter(Boolean)
}

export function autoGrowHeight(value, { linePx = LINE_PX, maxRows = MAX_ROWS } = {}) {
  const lines = String(value ?? '').split('\n').length
  if (lines <= 1) return undefined // keep the CSS-owned single-line height
  return `${Math.min(lines, maxRows) * linePx}px`
}

// Prompt history stays in the browser for this page lifetime only. The caller
// supplies the active session id, so a conversation can never recall text from
// another session. Keeping this as plain data makes the keyboard contract easy
// to test without a DOM or React renderer.
const DEFAULT_HISTORY_SESSION = '__default__'

function historySessionKey(sessionId) {
  return sessionId == null ? DEFAULT_HISTORY_SESSION : String(sessionId)
}

export function createPromptHistoryState(sessionId = null) {
  return {
    sessionId,
    histories: {},
    historyIndex: null,
    draft: null,
    value: '',
  }
}

export function promptHistoryFor(state, sessionId = state?.sessionId) {
  return state?.histories?.[historySessionKey(sessionId)] || []
}

export function setPromptHistorySession(state, sessionId) {
  if (state.sessionId === sessionId) return state
  return { ...state, sessionId, historyIndex: null, draft: null }
}

export function setPromptHistoryValue(state, value) {
  return { ...state, value: String(value ?? '') }
}

export function appendPromptHistory(state, prompt, sessionId = state.sessionId) {
  const text = String(prompt ?? '')
  const keyed = setPromptHistorySession(state, sessionId)
  if (!text.trim()) return { ...keyed, historyIndex: null, draft: null }
  const key = historySessionKey(sessionId)
  return {
    ...keyed,
    histories: { ...keyed.histories, [key]: [...promptHistoryFor(keyed, sessionId), text] },
    historyIndex: null,
    draft: null,
  }
}

export function caretOnFirstLine(value, selectionStart = String(value ?? '').length) {
  return !String(value ?? '').slice(0, selectionStart).includes('\n')
}

export function caretOnLastLine(value, selectionStart = String(value ?? '').length) {
  return !String(value ?? '').slice(selectionStart).includes('\n')
}

// `event` deliberately accepts the small shape PromptBox needs instead of a
// DOM event: { key, value, selectionStart, sessionId }. A handled result owns
// the arrow key; an unhandled result must fall through to textarea behaviour.
export function historyKeydown(state, event = {}) {
  const sessionId = event.sessionId ?? state.sessionId
  const keyed = setPromptHistorySession(state, sessionId)
  const value = String(event.value ?? keyed.value ?? '')
  const selectionStart = Number.isFinite(event.selectionStart)
    ? Math.max(0, Math.min(event.selectionStart, value.length))
    : value.length
  const current = { ...keyed, value }
  const history = promptHistoryFor(current, sessionId)
  const result = (next, handled) => ({
    handled,
    value: next.value,
    selectionStart: next.value.length,
    state: next,
  })

  if (event.key === 'ArrowUp') {
    if (!history.length || !caretOnFirstLine(value, selectionStart)) return result(current, false)
    const historyIndex = current.historyIndex == null
      ? history.length - 1
      : Math.max(0, current.historyIndex - 1)
    return result({
      ...current,
      value: history[historyIndex],
      historyIndex,
      draft: current.historyIndex == null ? value : current.draft,
    }, true)
  }

  if (event.key === 'ArrowDown') {
    if (current.historyIndex == null || !caretOnLastLine(value, selectionStart)) return result(current, false)
    if (current.historyIndex >= history.length - 1) {
      return result({ ...current, value: current.draft ?? '', historyIndex: null, draft: null }, true)
    }
    const historyIndex = current.historyIndex + 1
    return result({ ...current, value: history[historyIndex], historyIndex }, true)
  }

  return result(current, false)
}

// The CLIENT's own "/" command entries (slice 10a). One action record per
// command, in web/src/lib/actionRegistry.js, so the row the picker lists and
// the handler filterRunnable gates on are two projections of ONE record
// instead of two literals that can drift. Server-declared commands still come
// from the registry endpoint; skills and resources are untouched.
export { slashStaticEntries, slashCommandHandlers } from './lib/actionRegistry.js'

// The slash menu's entry kinds, in the order the picker groups them. Commands
// act on the session, skills author or run a procedure, tools are the tenant's
// registered capabilities — the same three-way split the terminal client shows.
export const REGISTRY_GROUPS = [
  { kind: 'command', label: 'Commands' },
  { kind: 'skill', label: 'Skills' },
  { kind: 'tool', label: 'Tools' },
  { kind: 'resource', label: 'Resources' },
]

// The registry is the richer source when it knows about a skill. The skills
// endpoint fills gaps while its registry projection catches up, without
// changing the source's existing command and tool order.
export function mergeSkillEntries(registryEntries, skills) {
  const merged = Array.isArray(registryEntries) ? [...registryEntries] : []
  const names = new Set(merged
    .filter((entry) => entry && typeof entry.name === 'string' && entry.name)
    .map((entry) => entry.name))
  for (const skill of skills || []) {
    if (!skill || typeof skill.name !== 'string' || !skill.name || names.has(skill.name)) continue
    names.add(skill.name)
    merged.push({ ...skill, kind: 'skill' })
  }
  return merged
}

// Static client commands and server-backed MCP roots both join the same picker
// source. A root is deliberately not a live MCP resource enumeration: that
// needs a harness proxy endpoint. Its insertion text scopes the follow-up.
export function mergePickerEntries(registryEntries, skills, resources, staticEntries = []) {
  const merged = mergeSkillEntries(registryEntries, skills)
  const names = new Set(merged
    .filter((entry) => entry && typeof entry.name === 'string' && entry.name)
    .map((entry) => `${entry.kind || ''}:${entry.name}`))
  for (const entry of staticEntries) {
    if (!entry?.name || names.has(`${entry.kind || ''}:${entry.name}`)) continue
    names.add(`${entry.kind || ''}:${entry.name}`)
    merged.push(entry)
  }
  for (const server of resources || []) {
    if (!server || typeof server.name !== 'string' || !server.name) continue
    const key = `resource:${server.name}`
    if (names.has(key)) continue
    names.add(key)
    merged.push({
      kind: 'resource',
      name: server.name,
      description: server.host || '',
      insertionText: `@${server.name}:`,
    })
  }
  return merged
}

// The slash picker remains a leading command only. Mentions may start at a
// word boundary, but never inside an address such as a@b. Callers pass IME
// state so candidate confirmation cannot open or steal the picker.
export function pickerTrigger(value, selectionStart = String(value ?? '').length, isComposing = false) {
  if (isComposing) return null
  const text = String(value ?? '')
  const caret = Number.isFinite(selectionStart)
    ? Math.max(0, Math.min(selectionStart, text.length))
    : text.length
  const prefix = text.slice(0, caret)
  if (text.startsWith('/') && !/\s/.test(text.slice(1))) {
    return { kind: 'slash', query: prefix.slice(1), start: 0, end: caret }
  }
  const at = prefix.lastIndexOf('@')
  if (at === -1 || (at > 0 && !/\s/.test(prefix[at - 1]))) return null
  const query = prefix.slice(at + 1)
  if (/\s/.test(query)) return null
  return { kind: 'resource', query, start: at, end: caret }
}

export function replacePickerTrigger(value, trigger, insertion) {
  const text = String(value ?? '')
  if (!trigger || !Number.isInteger(trigger.start) || !Number.isInteger(trigger.end)) return text
  const start = Math.max(0, Math.min(trigger.start, text.length))
  const end = Math.max(start, Math.min(trigger.end, text.length))
  return `${text.slice(0, start)}${String(insertion ?? '')}${text.slice(end)}`
}

// A busy text turn may be parked once. Confirmations and ephemeral credential
// grants cannot be queued by the server, so keep that gate pure and explicit.
export function shouldRetryWithQueue(errorKind, { text, confirm, credential_grant, images } = {}) {
  return errorKind === 'busy'
    && typeof text === 'string'
    && text.trim().length > 0
    && confirm == null
    && credential_grant == null
    && (!Array.isArray(images) || images.length === 0)
}

// THE FIRST subsequent user turn resolves a question — never a later one.
// Scanning every later turn let an unrelated message that happened to say
// "Yes" retro-answer an old card on replay, and the renderer then invented a
// historical selection (review round 2). The rule: the turn the user sends
// right after the question IS the answer moment. If its text matches an
// option (trimmed), that option — and only that option — is selected; if it
// does not match, the user moved on and the card is dismissed-inert. Replay
// is authoritative either way.
export function questionChoiceState(events, questionId) {
  const questionAt = (events || []).findIndex((event) => (
    event?.type === 'question_required' && event.data?.question_id === questionId
  ))
  if (questionAt === -1) return { answered: false, selectedLabel: null, dismissed: false }
  const labels = new Set((events[questionAt].data?.options || [])
    .map((option) => typeof option?.label === 'string' ? option.label.trim() : '')
    .filter(Boolean))
  // A prompt QUEUED before the question was authored before the user ever saw
  // it — its later turn_started (correlated by queued_id) is not a reply and
  // must not resolve the card either way (review round 3).
  const preQuestionQueued = new Set((events || []).slice(0, questionAt)
    .filter((event) => event?.type === 'turn_queued' && event.data?.queued_id)
    .map((event) => event.data.queued_id))
  const firstReply = (events || []).slice(questionAt + 1).find(
    (event) => event?.type === 'turn_started'
      && !(event.data?.queued_id && preQuestionQueued.has(event.data.queued_id)),
  )
  if (!firstReply) return { answered: false, selectedLabel: null, dismissed: false }
  // The first subsequent turn OF ANY KIND resolves. A confirm-only turn (no
  // text) is still the user acting past the question — it DISMISSES; skipping
  // it let a later ordinary message retro-answer (review round 3).
  const replyText = typeof firstReply.data?.text === 'string'
    ? firstReply.data.text.trim() : ''
  if (replyText && labels.has(replyText)) {
    return { answered: true, selectedLabel: replyText, dismissed: false }
  }
  return { answered: false, selectedLabel: null, dismissed: true }
}

// A click has one normal send action. The caller keeps this small state only
// while the post is in flight; durable turn_started data decides the final state.
export function chooseQuestionOption(state = { sendingQuestionIds: [] }, events, questionId, optionLabel) {
  const resolved = questionChoiceState(events, questionId)
  if (resolved.answered || resolved.dismissed
    || state.sendingQuestionIds.includes(questionId)) return { action: 'ignore', state }
  return {
    action: 'send',
    text: optionLabel,
    state: { ...state, sendingQuestionIds: [...state.sendingQuestionIds, questionId] },
  }
}

export function clearSendingQuestion(state = { sendingQuestionIds: [] }, questionId) {
  return {
    ...state,
    sendingQuestionIds: state.sendingQuestionIds.filter((id) => id !== questionId),
  }
}

// A queued prompt is identified by the server's queued_id, never by its text.
// Streams can win the race against the 202 response, so retain recent starts
// until the matching response arrives. This is plain data so ConversePanel only
// has to apply the decision and render it.
export const MAX_SEEN_QUEUED_STARTS = 8

export function createQueuedTurnState() {
  return { queuedTurn: null, seenQueuedStarts: [], seenQueuedDrops: [] }
}

function queuedStartFrom(event = {}) {
  if (event.type !== 'turn_started' || !event.turn_id || !event.data?.queued_id) return null
  return {
    queued_id: event.data.queued_id,
    turn_id: event.turn_id,
    text: String(event.data.text ?? ''),
  }
}

function rememberQueuedStart(seenQueuedStarts, start) {
  if (!start) return seenQueuedStarts
  return [...seenQueuedStarts.filter((seen) => seen.queued_id !== start.queued_id), start]
    .slice(-MAX_SEEN_QUEUED_STARTS)
}

function turnFromQueuedStart(start) {
  return { turnId: start.turn_id, text: start.text }
}

// Apply a stream event to queue state. A started turn with no queued_id is
// unrelated to this queue even when its text happens to be identical.
export function reconcileQueuedTurn(state = createQueuedTurnState(), event = {}) {
  const start = queuedStartFrom(event)
  if (start) {
    const seenQueuedStarts = rememberQueuedStart(state.seenQueuedStarts, start)
    if (state.queuedTurn?.queuedId === start.queued_id) {
      return {
        action: 'promote',
        turn: turnFromQueuedStart(start),
        state: { queuedTurn: null, seenQueuedStarts },
      }
    }
    return { action: 'keep', state: { ...state, seenQueuedStarts } }
  }
  if (event.type === 'turn_queue_dropped' && event.data?.queued_id) {
    // Remember the drop even when no note exists yet: the server can drop
    // SYNCHRONOUSLY (entitlement denied at the enqueue-time kick) so this
    // event can beat the 202 — without the memory, the late response would
    // install a note nothing will ever clear (review round 3).
    const seenQueuedDrops = [...(state.seenQueuedDrops ?? []), event.data.queued_id]
      .slice(-MAX_SEEN_QUEUED_STARTS)
    if (event.data.queued_id === state.queuedTurn?.queuedId) {
      return { action: 'clear', state: { ...state, queuedTurn: null, seenQueuedDrops } }
    }
    return { action: 'keep', state: { ...state, seenQueuedDrops } }
  }
  return { action: 'keep', state }
}

// Apply the queued 202 response. If its turn_started event arrived first, use
// that recorded event to render the bubble immediately instead of flashing a
// stale queue note.
export function acceptQueuedTurn(state = createQueuedTurnState(), queuedTurn) {
  if ((state.seenQueuedDrops ?? []).includes(queuedTurn?.queuedId)) {
    // Dropped before the 202 even landed — never install the note.
    return { action: 'drop', state: { ...state, queuedTurn: null } }
  }
  const started = state.seenQueuedStarts.find(
    (seen) => seen.queued_id === queuedTurn?.queuedId,
  )
  if (started) {
    return {
      action: 'promote',
      turn: turnFromQueuedStart(started),
      state: { ...state, queuedTurn: null },
    }
  }
  return {
    action: 'queue',
    state: { ...state, queuedTurn },
  }
}

// Prefix matches rank ahead of substring matches, then the group order above
// decides ties. Entries with no `kind` (today's tools-only payload, which has
// no registry grouping yet) all share one rank, so a stable sort leaves them
// in server order — i.e. wiring this in changes nothing until the registry
// endpoint starts sending `kind`.
export function rankEntries(entries, query) {
  const q = String(query ?? '').toLowerCase()
  const pre = []
  const sub = []
  for (const e of entries || []) {
    const name = (e.name || '').toLowerCase()
    if (name.startsWith(q)) pre.push(e)
    else if (name.includes(q) || (e.description || '').toLowerCase().includes(q)) sub.push(e)
  }
  const groupRank = (e) => {
    const i = REGISTRY_GROUPS.findIndex((g) => g.kind === e.kind)
    return i === -1 ? REGISTRY_GROUPS.length : i
  }
  const byGroup = (a, b) => groupRank(a) - groupRank(b)
  return [...pre.sort(byGroup), ...sub.sort(byGroup)]
}

// A registry entry is only offered when the client can actually run it.
//
// The server DECLARES what exists (commands, skills, tools); the client knows
// which of those it can dispatch. A command whose `client_action` has no
// handler here would be a dead affordance in a menu the user is trusting, so
// it is filtered out rather than listed and then silently ignored. Tools and
// skills go through the existing dispatch path, so they need no handler to be
// runnable.
//
// Wiring a new command is therefore exactly one change: add its handler.
export function filterRunnable(entries, commandActions = {}) {
  const runnable = []
  for (const entry of entries || []) {
    if (!entry || typeof entry.name !== 'string' || !entry.name) continue
    if (entry.kind === 'command') {
      const action = entry.client_action
      if (!action || typeof commandActions[action] !== 'function') continue
    }
    runnable.push(entry)
  }
  return runnable
}
