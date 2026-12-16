import { useCallback, useEffect, useRef, useState } from 'react'
import { isMockConversation } from '../api.js'
import {
  classifyAgentError,
  ensureSession,
  postMessage,
  projectActivityProjection,
  resetSession,
} from '../converse.js'
import { stopOwner } from '../lib/stopOwner.js'

const EMPTY_ACTIVITY = Object.freeze({ queued: 0, executing: 0, total: 0 })

export function createRequestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID()
  const bytes = new Uint8Array(16)
  if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(bytes)
  else for (let index = 0; index < bytes.length; index += 1) bytes[index] = Math.floor(Math.random() * 256)
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

export default function useConverseSessionController({ drawingId, retryNotFound = false }) {
  const [sessionId, setSessionId] = useState(null)
  const [turns, setTurns] = useState([])
  const [activeRequests, setActiveRequests] = useState(EMPTY_ACTIVITY)
  const [requestStatus, setRequestStatus] = useState(null)
  const sessionRef = useRef(null)
  const drawingRef = useRef(drawingId)
  const projectRef = useRef(null)
  const projectContextRef = useRef(null)
  const generationRef = useRef(0)
  const attachmentRef = useRef(null)

  useEffect(() => () => { generationRef.current += 1 }, [])

  useEffect(() => {
    const previousDrawingId = drawingRef.current
    drawingRef.current = drawingId
    if (previousDrawingId === drawingId) return
    generationRef.current += 1
    attachmentRef.current = null
    resetSession(previousDrawingId)
    sessionRef.current = null
    setSessionId(null)
    setTurns([])
    setActiveRequests(EMPTY_ACTIVITY)
    setRequestStatus(null)
  }, [drawingId])

  const setProjectContext = useCallback((projectId, inputVersionId = null) => {
    const nextProjectId = projectId || null
    // The selected version belongs to this request, not conversation identity.
    projectContextRef.current = nextProjectId && inputVersionId
      ? { project_id: nextProjectId, input_version_id: inputVersionId }
      : null
    if (projectRef.current === nextProjectId) return
    generationRef.current += 1
    attachmentRef.current = null
    projectRef.current = nextProjectId
    sessionRef.current = null
    setSessionId(null)
    setTurns([])
    setActiveRequests(EMPTY_ACTIVITY)
    setRequestStatus(null)
    stopOwner.reset()
  }, [])

  const attach = useCallback(() => {
    if (sessionRef.current) return Promise.resolve(sessionRef.current)
    if (attachmentRef.current) return attachmentRef.current
    const generation = generationRef.current
    const requestedDrawingId = drawingId
    const requestedProjectId = projectRef.current
    const assertCurrent = () => {
      if (generationRef.current !== generation || drawingRef.current !== requestedDrawingId || projectRef.current !== requestedProjectId) {
        throw new Error('Project or drawing changed while starting the conversation')
      }
    }
    const pending = Promise.resolve().then(() => {
      assertCurrent()
      return ensureSession(requestedDrawingId, requestedProjectId)
    }).then((next) => {
      assertCurrent()
      sessionRef.current = next.session_id
      setSessionId(next.session_id)
      if (next.active_requests && typeof next.active_requests === 'object') {
        setActiveRequests(projectActivityProjection(next.active_requests))
      }
      setRequestStatus(next.status || null)
      return next.session_id
    }).finally(() => {
      if (attachmentRef.current === pending) attachmentRef.current = null
    })
    attachmentRef.current = pending
    return pending
  }, [drawingId])

  const clear = useCallback(() => {
    generationRef.current += 1
    attachmentRef.current = null
    sessionRef.current = null
    setSessionId(null)
    setTurns([])
    setActiveRequests(EMPTY_ACTIVITY)
    setRequestStatus(null)
  }, [])

  const resetCached = useCallback(() => {
    resetSession(drawingId, projectRef.current)
  }, [drawingId])

  // `allowSecretOnce` is a per-call authorisation for an OVERRIDABLE credential
  // refusal, handed straight to the live or mock transport's guard.
  // Nothing here stores it, so a retry that never reaches the transport
  // authorises nothing.
  const startTurn = useCallback(async (text, classifierHint, {
    allowSecretOnce = false, requireImmediateTurn = false, existingSessionOnly = false,
    plan_mode,
  } = {}) => {
    // Only mock author staging needs local authority. Do not attach these ids
    // to the live session cache or load the mint for ordinary/live turns.
    if (isMockConversation() && classifierHint?.purpose === 'stage_authority') {
      const generation = generationRef.current
      const { startMockStageAuthority } = await import('../mock/mockStageAuthority.js')
      if (!isMockConversation() || generationRef.current !== generation) {
        throw new Error('Conversation changed while starting tool building')
      }
      return startMockStageAuthority(text, classifierHint, { allowSecretOnce })
    }
    const existingSession = sessionRef.current
    if (existingSessionOnly && !existingSession) throw new Error('Open the project conversation before staging native source.')
    const generation = generationRef.current
    const requestedProjectId = projectRef.current
    const requestedProjectContext = projectContextRef.current
      ? { ...projectContextRef.current } : null
    const requestId = requestedProjectId ? createRequestId() : null
    const assertCurrent = (id, turnGeneration) => {
      if (generationRef.current !== turnGeneration || sessionRef.current !== id) {
        throw new Error('Conversation changed while starting the request')
      }
    }
    const send = async (id, turnGeneration) => {
      assertCurrent(id, turnGeneration)
      const payload = { text, classifier_hint: classifierHint, allowSecretOnce,
        ...(plan_mode !== undefined ? { plan_mode } : {}) }
      if (requestedProjectContext) payload.projectContext = requestedProjectContext
      if (requestedProjectId) {
        payload.queue = !requireImmediateTurn
        payload.request_id = requestId
      }
      const response = existingSessionOnly
        ? await postMessage(id, payload, { rejectRedirect: true })
        : await postMessage(id, payload)
      assertCurrent(id, turnGeneration)
      if (requireImmediateTurn && (!response.turn_id || response.status === 'queued')) {
        throw new Error('The conversation has not started this request. Wait for the current turn to finish, then try again.')
      }
      if (requireImmediateTurn && response.status === 'completed') {
        throw new Error('The conversation already finished this request, so it cannot authorize this step. Try again.')
      }
      if (response.active_requests && typeof response.active_requests === 'object') {
        setActiveRequests(projectActivityProjection(response.active_requests))
      }
      setRequestStatus(response.status || null)
      setTurns((current) => [...current, {
        turnId: response.turn_id || null,
        requestId,
        status: response.status || null,
        text,
      }])
      return { ...response, session_id: id }
    }

    // The response carries the session id the turn actually ran under, so a
    // caller that needs (session, turn) authority in the same continuation
    // never has to race the sessionId state update through a re-render.
    const current = existingSession || (await attach())
    try {
      return await send(current, generation)
    } catch (error) {
      if (existingSessionOnly || !retryNotFound || classifyAgentError(error) !== 'not_found') throw error
      assertCurrent(current, generation)
      const retryGeneration = ++generationRef.current
      resetCached()
      sessionRef.current = null
      setSessionId(null)
      return await send(await attach(), retryGeneration)
    }
  }, [attach, resetCached, retryNotFound])

  return {
    sessionId,
    turns,
    activeRequests,
    requestStatus,
    startTurn,
    attach,
    clear,
    resetCached,
    setProjectContext,
  }
}
