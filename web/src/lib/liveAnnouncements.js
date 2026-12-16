// Polite screen-reader announcements (A11-06) for Full Studio.
//
// One polite live region per root (App.jsx mounts LiveAnnouncerProvider and
// renders the single <LiveRegion> from usePoliteAnnouncer). Both job phase
// transitions and finished assistant replies publish into that one region so
// screen readers hear each job phase once and each finished reply once,
// politely, with zero token-by-token or polling chatter.

import { createContext, createElement, useCallback, useContext, useEffect, useRef, useState } from 'react'

const LiveAnnouncerContext = createContext(null)

function cleanText(value) {
  return typeof value === 'string' ? value.replace(/\s+/g, ' ').trim() : ''
}

/**
 * Root announcer state feeding the single polite <LiveRegion> in a shell root.
 * When the exact same string is announced again for a genuinely new event, it
 * clears and re-applies on the next tick so assistive tech observes a mutation.
 */
export function usePoliteAnnouncer() {
  const [announcement, setAnnouncement] = useState('')
  const lastTextRef = useRef('')
  const timerRef = useRef(null)

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }
  }, [])

  useEffect(() => clearTimer, [clearTimer])

  const announce = useCallback((rawMessage) => {
    const message = cleanText(rawMessage)
    if (!message) return
    clearTimer()
    if (message === lastTextRef.current) {
      setAnnouncement('')
      timerRef.current = setTimeout(() => {
        timerRef.current = null
        lastTextRef.current = message
        setAnnouncement(message)
      }, 0)
      return
    }
    lastTextRef.current = message
    setAnnouncement(message)
  }, [clearTimer])

  const clear = useCallback(() => {
    clearTimer()
    lastTextRef.current = ''
    setAnnouncement('')
  }, [clearTimer])

  return { announcement, announce, clear }
}

export function LiveAnnouncerProvider({ announce, children }) {
  return createElement(
    LiveAnnouncerContext.Provider,
    { value: typeof announce === 'function' ? announce : null },
    children,
  )
}

const NOOP_ANNOUNCE = () => {}

/** Returns the root polite announce(message) function, or a no-op outside a provider. */
export function useAnnouncePolite() {
  return useContext(LiveAnnouncerContext) || NOOP_ANNOUNCE
}

// Progress strings that are purely numeric counters/percentages/elapsed times
// should not chatter as distinct job phases.
const NUMERIC_TICK = /^\d+(?:\.\d+)?\s*(?:%|s|ms)$/i

/**
 * Pure derivation of the current job phase announcement from job controller state.
 * Returns { phaseKey, message, terminal } or null when idle.
 */
export function deriveJobPhaseAnnouncement({
  running = false,
  status = null,
  progress = null,
  result = null,
  error = null,
  toolName = null,
  currentJob = null,
} = {}) {
  const tool = cleanText(toolName || currentJob?.tool || result?.tool) || 'Tool'
  const st = cleanText(status || (running ? currentJob?.status : null)).toLowerCase()
  const rawProg = cleanText(progress)
  const progKey = rawProg.toLowerCase()

  if (running) {
    if (st === 'approval_required') {
      return { phaseKey: 'approval_required', message: `${tool} waiting for approval.`, terminal: false }
    }
    if (st === 'submitted' || st === 'queued' || (!st && (!rawProg || progKey === 'queued' || progKey === 'submitted'))) {
      return { phaseKey: 'queued', message: `${tool} queued.`, terminal: false }
    }
    if (st === 'running' || !st) {
      if (rawProg && progKey !== 'running' && progKey !== 'queued' && progKey !== 'submitted' && !NUMERIC_TICK.test(rawProg)) {
        return { phaseKey: `running:${progKey}`, message: `${tool}: ${rawProg}.`, terminal: false }
      }
      return { phaseKey: 'running', message: `Running ${tool}.`, terminal: false }
    }
    return {
      phaseKey: `status:${st}`,
      message: `${tool}: ${st.replace(/[_-]+/g, ' ')}.`,
      terminal: false,
    }
  }

  if (cleanText(currentJob?.status).toLowerCase() === 'approval_required' || st === 'approval_required') {
    return { phaseKey: 'approval_required', message: `${tool} waiting for approval.`, terminal: false }
  }

  const errText = cleanText(error)
  if (errText) {
    return { phaseKey: `failed:${errText}`, message: `${tool} failed: ${errText}`, terminal: true }
  }

  if (result && result.ok === false) {
    const reason = cleanText(typeof result.error === 'string' ? result.error : result.error?.message)
    return {
      phaseKey: `failed:${reason || 'error'}`,
      message: reason ? `${tool} failed: ${reason}` : `${tool} failed.`,
      terminal: true,
    }
  }

  if (result && result.ok) {
    const resultTool = cleanText(result.tool) || tool
    const total = result.result?.total != null
      ? `, total ${Number(result.result.total).toLocaleString()}`
      : ''
    return {
      phaseKey: 'complete',
      message: `${resultTool} complete${total}`,
      terminal: true,
    }
  }

  return null
}

/**
 * Announces each distinct job phase transition once politely via the root
 * live region, ignoring elapsed-time ticks and repeated poll snapshots.
 */
export function useJobPhaseAnnouncements({
  running = false,
  status = null,
  progress = null,
  result = null,
  error = null,
  toolName = null,
  currentJob = null,
  announce = null,
} = {}) {
  const rootAnnounce = useAnnouncePolite()
  const emit = announce || rootAnnounce
  const trackerRef = useRef({
    wasRunning: false,
    runSeq: 0,
    announcedPhases: new Set(),
    lastResult: null,
    lastErrorKey: null,
    lastApprovalKey: null,
  })

  useEffect(() => {
    const tracker = trackerRef.current
    if (running && !tracker.wasRunning) {
      tracker.runSeq += 1
      tracker.announcedPhases = new Set()
      tracker.lastErrorKey = null
      tracker.lastApprovalKey = null
    }
    tracker.wasRunning = Boolean(running)

    const phase = deriveJobPhaseAnnouncement({
      running,
      status,
      progress,
      result,
      error,
      toolName,
      currentJob,
    })
    if (!phase) {
      if (!running && !result) tracker.lastResult = null
      if (!error) tracker.lastErrorKey = null
      return
    }

    if (running) {
      const key = `${tracker.runSeq}:${phase.phaseKey}`
      if (tracker.announcedPhases.has(key)) return
      tracker.announcedPhases.add(key)
      emit(phase.message)
      return
    }

    if (phase.phaseKey === 'approval_required') {
      const key = `${tracker.runSeq}:${currentJob?.job_id || ''}:${phase.phaseKey}`
      if (tracker.lastApprovalKey === key) return
      tracker.lastApprovalKey = key
      emit(phase.message)
      return
    }

    if (phase.phaseKey.startsWith('failed:')) {
      const key = `${tracker.runSeq}:${phase.phaseKey}`
      if (tracker.lastErrorKey === key) return
      tracker.lastErrorKey = key
      emit(phase.message)
      return
    }

    if (phase.phaseKey === 'complete' && result) {
      if (tracker.lastResult === result) return
      tracker.lastResult = result
      emit(phase.message)
    }
  }, [running, status, progress, result, error, toolName, currentJob, emit])
}

export const MAX_REPLY_ANNOUNCEMENT_CHARS = 320

export function stripMarkdownForSpeech(text) {
  if (typeof text !== 'string') return ''
  return text
    .replace(/```[\s\S]*?```/g, ' code block ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/!\[([^\]]*)\]\([^)]+\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/[*_~]+/g, '')
    .replace(/^\s*[-*+]\s+/gm, '')
    .replace(/^\s*\d+\.\s+/gm, '')
    .replace(/\s+/g, ' ')
    .trim()
}

/**
 * Formats one polite announcement for a finished assistant turn.
 * Pure helper; never called while a turn is streaming tokens.
 */
export function formatFinishedReplyAnnouncement(
  turn,
  { stopped = false, maxChars = MAX_REPLY_ANNOUNCEMENT_CHARS } = {},
) {
  if (!turn || typeof turn !== 'object') return ''
  if (stopped || turn.stopReason === 'interrupted') return 'Assistant reply stopped.'

  const feed = Array.isArray(turn.feed) ? turn.feed : []
  const textParts = []
  let firstError = ''
  let hasApproval = false

  for (const item of feed) {
    if (!item || typeof item !== 'object') continue
    if (item.kind === 'text' && typeof item.text === 'string') {
      const clean = stripMarkdownForSpeech(item.text)
      if (clean) textParts.push(clean)
    } else if (item.kind === 'error' && !firstError && typeof item.message === 'string') {
      firstError = cleanText(item.message)
    } else if (
      item.kind === 'proposal'
      || item.kind === 'confirm'
      || item.kind === 'plan'
      || item.kind === 'integration'
    ) {
      hasApproval = true
    }
  }

  let body = textParts.join(' ').replace(/\s+/g, ' ').trim()
  if (body.length > maxChars) {
    const slice = body.slice(0, maxChars)
    const cut = slice.lastIndexOf(' ')
    body = `${(cut > Math.floor(maxChars * 0.6) ? slice.slice(0, cut) : slice).trim()}...`
  }

  if (turn.stopReason === 'awaiting_approval' || (hasApproval && !body)) {
    return body ? `Assistant requested approval: ${body}` : 'Assistant requested approval.'
  }
  if (body) return `Assistant replied: ${body}`
  if (firstError) return `Assistant error: ${firstError}`
  return 'Assistant finished.'
}

/**
 * Hook for ConversePanel: announces each live streaming assistant reply ONCE
 * when it finishes, politely via the root LiveRegion, and never per token or
 * on historical transcript replay.
 */
export function useAssistantReplyAnnouncement({
  sessionId = null,
  model = null,
  userTurns = [],
  stoppedTurns = null,
  announce = null,
} = {}) {
  const rootAnnounce = useAnnouncePolite()
  const emit = announce || rootAnnounce
  const trackerRef = useRef({
    sessionId: null,
    seenLive: new Set(),
    announced: new Set(),
  })

  useEffect(() => {
    const tracker = trackerRef.current
    if (tracker.sessionId !== sessionId) {
      tracker.sessionId = sessionId
      tracker.seenLive = new Set()
      tracker.announced = new Set()
    }
    if (!model) return

    const turns = Array.isArray(model.turns) ? model.turns : []
    const completed = model.completed instanceof Set ? model.completed : new Set()
    const stopped = stoppedTurns instanceof Set ? stoppedTurns : new Set()

    if (model.activeTurnId) tracker.seenLive.add(model.activeTurnId)
    for (const userTurn of userTurns || []) {
      if (userTurn?.turnId) tracker.seenLive.add(userTurn.turnId)
    }
    for (const turn of turns) {
      if (turn?.turnId && turn.started && !turn.stopReason && !stopped.has(turn.turnId)) {
        tracker.seenLive.add(turn.turnId)
      }
    }

    for (const turnId of tracker.seenLive) {
      const isStopped = stopped.has(turnId)
      if ((!completed.has(turnId) && !isStopped) || tracker.announced.has(turnId)) continue
      tracker.announced.add(turnId)
      const turn = turns.find((candidate) => candidate?.turnId === turnId) || { turnId }
      const message = formatFinishedReplyAnnouncement(turn, { stopped: isStopped })
      if (message) emit(message)
    }
  }, [sessionId, model, userTurns, stoppedTurns, emit])
}
