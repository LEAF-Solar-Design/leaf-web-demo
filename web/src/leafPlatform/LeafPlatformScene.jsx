import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createProjectDrawingEditorTransport, getSessionIdentity, getStoredOrgId, setStoredOrgId, listProjects, openProject, requestBindingGrant } from '../api.js'
import * as drawingApi from '../api.js'
import { resolveDrawingStore, pull, publish, bindBridge } from './drawingSync.js'
import { isHostAuthMode, requestHostSignIn } from '../lib/hostAuthSession.js'
import { isSignedIn, login, subscribeBeforeLogout, subscribeTokenStored } from '../auth.js'
import useSessionOrgAdoption from '../controllers/workspace/useSessionOrgAdoption.js'
import { getLeafHostBridge } from './hostBridge.js'
import { sceneForPath } from '../site/routeScene.js'
import { hostCommand, hostFromLocation, hostLabel } from './hostLabel.js'
import { createProjectDrawingEditor } from '../cadedit/projectDrawingEditor.js'
import DiagnosticsDetails from './DiagnosticsDetails.jsx'
import BranchToolsPanel from './BranchToolsPanel.jsx'
import OpenInStudioPanel from './OpenInStudioPanel.jsx'
import { humanizeError } from '../errorHumanize.js'
import { studioFeatureAvailable } from '../site/studioAvailability.js'
import './leafPlatform.css'

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const isUuid = (value) => typeof value === 'string' && UUID.test(value)
const sameId = (a, b) => typeof a === 'string' && typeof b === 'string' && a.toLowerCase() === b.toLowerCase()
const initial = { status: 'unavailable', ready: null, selectedObjectId: null, selectedHandles: null, lastCommand: null, helloSentAt: null }

function drawingName(version, drawings) {
  const name = drawings.find((drawing) => sameId(drawing?.drawing_id, version.drawing_id))?.name
  return typeof name === 'string' && name.trim() ? name : `Drawing ${version.drawing_id.slice(0, 8)}`
}

function versionLabel(version, drawings) {
  const date = typeof version.created_at === 'string' && version.created_at.trim()
    ? new Date(version.created_at) : null
  const suffix = date && !Number.isNaN(date.getTime()) ? `, ${date.toISOString().slice(0, 10)}` : ''
  return `Version ${version.seq ?? '?'}: ${drawingName(version, drawings)}${suffix}`
}

function StudioRecovery({ host = 'autocad', hostName = 'AutoCAD' }) {
  return <p><a href="/app">Open Leaf Automation Studio</a>{host === 'autocad'
    ? `. Then run LEAFPLATFORM again in ${hostName} to come back.`
    : `. Then open ${hostCommand(host)} in ${hostName} to come back.`}</p>
}

function commandMessage(outcome, hostName = 'AutoCAD') {
  if (!outcome || outcome.status === 'superseded') return null
  if (!['select', 'focus'].includes(outcome.action)) return null
  if (outcome.status === 'applied') return outcome.action === 'select'
    ? `Selected in ${hostName}.` : `Zoomed to the selection in ${hostName}.`
  if (outcome.status === 'stale') return `This drawing changed in ${hostName}. Select the objects again.`
  if (outcome.status === 'unknown') return `${hostName} did not answer. Check ${hostName}, then try again.`
  if (outcome.status === 'rejected') return outcome.reason === 'selection_apply_failed'
    ? `${hostName} could not find those objects. Select them again in ${hostName}.`
    : `${hostName} did not run that request (${(outcome.reason || 'unknown reason').replaceAll('_', ' ')}).`
  return null
}

function snapshotMessage(status, hostName = 'AutoCAD') {
  if (status === 'applied') return `Opened the saved version in ${hostName}.`
  if (status === 'unknown' || status === 'superseded') {
    return `${hostName} did not confirm the open. Check the drawing tabs before retrying.`
  }
  return `${hostName} could not open the saved version.`
}

function syncStatus({ cursor, head }, hostName = 'AutoCAD', canPull = true) {
  if (cursor == null) return 'Not published from this drawing yet.'
  if (head == null || head < cursor) return `${hostName} has version ${cursor}.`
  if (head === cursor) return `Up to date with version ${cursor}.`
  if (!canPull) return `Studio has version ${head}. Pulling into ${hostName} is not supported in this version.`
  return `Studio has version ${head}. Pull to update ${hostName}.`
}

function syncMessage(kind, result, hostName = 'AutoCAD') {
  if (result.reason) return typeof result.reason === 'string' ? result.reason.replaceAll('AutoCAD', hostName) : result.reason
  if (kind === 'publish') return `Published as version ${result.cursor}.`
  const versions = result.applied
  if (!versions.length) return 'Already up to date.'
  if (versions.length === 1) return `Pulled version ${versions[0]} into ${hostName}.`
  return `Pulled versions ${versions[0]} to ${versions[versions.length - 1]} into ${hostName}.`
}

export function DrawingSyncRow({ project, ready, bridge, working, setWorking, host = 'autocad', publishRequest = 0, onPublished, onPendingPullChange }) {
  const [sync, setSync] = useState(null)
  const operation = useRef(null)
  const pendingAck = useRef(null)
  const ackInFlight = useRef(false)
  const lastPublishRequest = useRef(publishRequest)
  const onPublishedRef = useRef(onPublished)
  onPublishedRef.current = onPublished
  const hostName = hostLabel(host)
  // Archicad and Revit v1 refuse every apply_plan, so Pull is neither offered nor required there.
  const canPull = host !== 'archicad' && host !== 'revit' && ready?.capabilities?.apply !== false
  const { drawingStoreId, cursor } = sync || {}
  const pendingPull = canPull && !!sync?.pendingPull
  useEffect(() => {
    onPendingPullChange?.(pendingPull)
  }, [onPendingPullChange, pendingPull])

  useEffect(() => {
    let live = true
    operation.current = null
    pendingAck.current = null
    try {
      const { drawingStoreId } = resolveDrawingStore(project, ready)
      const cursor = ready.syncCursor?.drawingStoreId === drawingStoreId ? ready.syncCursor.version : null
      setSync({ drawingStoreId, cursor, head: null, message: '' })
      Promise.resolve().then(() => drawingApi.getDrawingVersions(false, drawingStoreId)).then(({ head }) => {
        if (live) setSync((value) => {
          if (value?.drawingStoreId !== drawingStoreId || value.head != null) return value
          return { ...value, head: value.cursor !== cursor ? Math.max(value.cursor, head ?? 0) : head }
        })
      }).catch(() => {
        if (live) setSync((value) => value?.drawingStoreId === drawingStoreId
          ? { ...value, message: 'Head version could not be loaded.' } : value)
      })
    } catch {
      setSync({ message: 'drawing_store_unmapped' })
    }
    return () => { live = false; operation.current = null }
  }, [project, ready])

  const flushAck = useCallback(async () => {
    const ack = pendingAck.current
    if (!ack || ackInFlight.current) return
    ackInFlight.current = true
    try {
      await drawingApi.ackDrawingSync(ack.drawingStoreId, {
        cursorVersion: ack.cursorVersion, direction: ack.direction,
      })
      if (pendingAck.current === ack) pendingAck.current = null
    } catch {
      // Retain the receipt until a later poll can deliver it.
    } finally {
      ackInFlight.current = false
    }
  }, [])

  const run = useCallback(async (kind) => {
    if (operation.current || !drawingStoreId || working) return
    if (kind === 'publish' && pendingPull) {
      setSync((value) => ({ ...value, message: "Pull Studio's changes before publishing." }))
      return
    }
    const token = {}
    operation.current = token
    setWorking(token)
    setSync((value) => ({ ...value, message: 'Syncing drawing.' }))
    // A session change invalidates subsequent host commands, including a late export/save result.
    const boundBridge = bindBridge(bridge, () => operation.current === token)
    try {
      let pullCursor = cursor
      if (kind === 'pull' && pullCursor == null) {
        const { boundVersion } = resolveDrawingStore(project, ready)
        const plan = await drawingApi.getDrawingVersionPlan(drawingStoreId, boundVersion + 1)
        const base = /^LEAF_MUTATION_PLAN\|[1-3]\r?\nBASE_SHA256\|([a-f0-9]{64})(?:\r?\n|$)/.exec(plan.plan_text || '')
        if (!base) throw new Error('plan_base_missing')
        const exported = await boundBridge.exportDxf()
        // A DWG-backed plan hashes the stored DWG, while exportDxf hashes DXF bytes.
        // The host's document fingerprint and the plan base are both DWG digests.
        const hostSourceSha256 = /^sha256:([a-f0-9]{64})$/.exec(ready.documentFingerprint || '')?.[1]
        if (exported.sha256 !== base[1] && hostSourceSha256 !== base[1]) throw new Error('plan_base_mismatch')
        const adopted = await boundBridge.syncCursor({ drawingStoreId, version: boundVersion, exportSha256: exported.sha256 })
        if (adopted.status !== 'applied') throw new Error(adopted.reason || adopted.status)
        pullCursor = boundVersion
      }
      const args = { api: drawingApi, bridge: boundBridge, drawingStoreId, cursor: pullCursor }
      const artifacts = Array.isArray(project.drawing_artifacts) ? project.drawing_artifacts : []
      const fileName = artifacts.find((row) => row?.drawing_id === drawingStoreId)?.name
      const result = kind === 'pull' ? await pull(args) : await publish({ ...args, fileName, origin: host })
      if (operation.current !== token) return
      if (result.cursor != null && (!result.reason || (kind === 'pull' && result.applied?.length > 0))) {
        pendingAck.current = { drawingStoreId, cursorVersion: result.cursor, direction: kind }
        void flushAck()
        if (kind === 'publish') onPublishedRef.current?.()
      }
      setSync((value) => ({ ...value, cursor: result.cursor ?? value.cursor,
        head: result.cursor != null && !result.reason ? Math.max(value.head ?? 0, result.cursor) : value.head,
        message: syncMessage(kind, result, hostName) }))
      const versions = await drawingApi.getDrawingVersions(false, drawingStoreId).catch(() => null)
      if (versions && operation.current === token) setSync((value) => ({ ...value,
        head: result.cursor != null && !result.reason ? Math.max(result.cursor, versions.head ?? 0) : versions.head }))
    } catch {
      if (operation.current === token) setSync((value) => ({ ...value, message: 'Drawing sync could not be completed.' }))
    } finally {
      if (operation.current === token) {
        operation.current = null
      }
      setWorking((current) => current === token ? false : current)
    }
  }, [bridge, cursor, drawingStoreId, flushAck, host, hostName, pendingPull, project, ready, setWorking, working])

  useEffect(() => {
    if (publishRequest <= lastPublishRequest.current || !drawingStoreId || working || operation.current) return
    lastPublishRequest.current = publishRequest
    void run('publish')
  }, [drawingStoreId, publishRequest, run, working])

  useEffect(() => {
    if (!drawingStoreId || working) return
    let live = true
    let polling = false
    const timer = setInterval(async () => {
      if (document.hidden || operation.current || polling) return
      polling = true
      try {
        await flushAck()
        const status = await drawingApi.getDrawingSyncStatus(drawingStoreId)
        if (!live || document.hidden || operation.current || !Number.isSafeInteger(status?.head)) return
        const requested = status.pull_requested_version
        const pendingPull = canPull && status.pending_pull === true && Number.isSafeInteger(requested) && requested <= status.head
        setSync((value) => ({ ...value, head: status.head, pendingPull }))
        if (pendingPull && (cursor == null || requested > cursor)) {
          void run('pull')
        }
      } catch {
        // Keep manual sync available while the server status is unreachable.
      } finally {
        polling = false
      }
    }, 5000)
    return () => { live = false; clearInterval(timer) }
  }, [canPull, cursor, drawingStoreId, flushAck, ready, run, working])

  return <div className="leaf-platform-summary" aria-label="Drawing sync">
    <h2>Drawing sync</h2>
    {sync?.drawingStoreId && <>
      <p title={sync.drawingStoreId}>{syncStatus(sync, hostName, canPull)}</p>
      <div className="leaf-platform-actions">
        {canPull && <button type="button" disabled={(sync.cursor == null && !pendingPull) || !!working} onClick={() => run('pull')}>Pull</button>}
        <button type="button" disabled={!!working || pendingPull} onClick={() => run('publish')}>{sync.cursor == null ? 'Publish drawing' : 'Publish'}</button>
      </div>
    </>}
    <p aria-live="polite">{sync?.message}</p>
    {pendingPull && sync.cursor == null && <p role="status">Studio requested sync — Pull Studio's changes before publishing.</p>}
  </div>
}

export default function LeafPlatformScene() {
  const [host] = useState(() => hostFromLocation())
  const hostName = hostLabel(host)
  const drawingType = host === 'autocad' ? 'DWG' : 'drawing'
  const [bridge] = useState(getLeafHostBridge)
  const [browserStudio, setBrowserStudio] = useState(null)
  const [state, setState] = useState(initial)
  const [projects, setProjects] = useState([])
  const [projectId, setProjectId] = useState('')
  const [versions, setVersions] = useState([])
  const [drawings, setDrawings] = useState([])
  const [boundDetail, setBoundDetail] = useState(null)
  const [versionId, setVersionId] = useState('')
  const [catalogMessage, setCatalogMessage] = useState('')
  const [versionMessage, setVersionMessage] = useState('')
  const [projectsFailed, setProjectsFailed] = useState(false)
  const [versionsFailed, setVersionsFailed] = useState(false)
  const [projectsAttempt, setProjectsAttempt] = useState(0)
  const [versionsAttempt, setVersionsAttempt] = useState(0)
  const [helloAttempt, setHelloAttempt] = useState(0)
  const [helloTimedOut, setHelloTimedOut] = useState(false)
  const [actionMessage, setActionMessage] = useState('')
  const [snapshotOutcome, setSnapshotOutcome] = useState(null)
  const [binding, setBinding] = useState(false)
  const [grantFailed, setGrantFailed] = useState(false)
  const [awaitingReady, setAwaitingReady] = useState(false)
  const [readyTimedOut, setReadyTimedOut] = useState(false)
  const [, refreshAuth] = useState(0)
  const [tokenGeneration, setTokenGeneration] = useState(0)
  const [sessionOrg, setSessionOrg] = useState(null)
  const grantRequest = useRef(null)
  const grantAttempt = useRef(false)
  const [working, setWorking] = useState(false)
  const [publishPrompt, setPublishPrompt] = useState(null)
  const clearPublishPrompt = useCallback(() => setPublishPrompt(null), [])
  const [publishRequest, setPublishRequest] = useState(0)
  const [pendingPull, setPendingPull] = useState(false)
  const [sending, setSending] = useState(false)
  const [focusConnect, setFocusConnect] = useState(false)
  const headingRef = useRef(null)
  const connectRef = useRef(null)
  const bindingPending = useRef(false)
  const boundRequests = useRef(new Map())
  const actionInFlight = useRef(false)
  const authGeneration = useRef(0)
  const previousConnection = useRef(initial)
  const signedIn = isSignedIn()
  const orgId = getStoredOrgId()
  const otherWorkspace = state.status === 'connected' && signedIn && isUuid(orgId) && !sameId(state.ready.platformTenantId, orgId)
  const boundProject = projects.find((project) => sameId(project.project_id, state.ready?.projectId))
  const chosenProject = projects.find((project) => sameId(project.project_id, projectId))
  const chosenVersion = versions.find((version) => version.version_id === versionId)
  const boundIdentity = state.status === 'connected' && signedIn && isUuid(orgId) && !otherWorkspace
    ? JSON.stringify([orgId, state.ready.projectId, state.ready.drawingId, state.ready.drawingVersionId].map((id) => id.toLowerCase())) : null

  useEffect(() => {
    const unsubscribe = bridge.subscribe(setState)
    bridge.start()
    // Standalone browser only. Never carry drawing or workspace parameters across origins.
    if (!window.chrome?.webview && sceneForPath(window.location.pathname) === 'leaf-platform') {
      if (window.location.origin === 'https://platform-staging.leafdesign.ai') {
        setBrowserStudio('https://studio-staging.leafdesign.ai/')
      } else if (window.location.origin === 'https://platform.leafdesign.ai') {
        setBrowserStudio('https://studio.leafautomation.ai/')
      }
    }
    return () => { grantRequest.current?.abort(); actionInFlight.current = false; unsubscribe(); bridge.stop() }
  }, [bridge])

  useEffect(() => {
    const invalidateSnapshot = () => {
      authGeneration.current += 1
      setSnapshotOutcome(null)
    }
    const tokenChanged = () => {
      invalidateSnapshot()
      setTokenGeneration((value) => value + 1)
      refreshAuth((value) => value + 1)
    }
    const changed = (event) => {
      if (event.key === null || event.key === 'leaf.jwt') tokenChanged()
      else if (event.key === 'leaf.org_id') {
        invalidateSnapshot()
        refreshAuth((value) => value + 1)
      }
    }
    const unsubscribe = subscribeTokenStored(tokenChanged)
    const offLogout = subscribeBeforeLogout(invalidateSnapshot)
    window.addEventListener('storage', changed)
    return () => {
      authGeneration.current += 1
      offLogout()
      unsubscribe()
      window.removeEventListener('storage', changed)
    }
  }, [])

  useEffect(() => {
    let live = true
    setSessionOrg(null)
    if (signedIn) {
      getSessionIdentity(false).then((identity) => {
        if (live && isUuid(identity?.org)) setSessionOrg({ org: identity.org, generation: tokenGeneration })
      }).catch(() => {})
    }
    return () => { live = false }
  }, [signedIn, tokenGeneration])

  const adoptOrgId = useCallback((org) => {
    if (sameId(getStoredOrgId(), org)) return
    setStoredOrgId(org)
    refreshAuth((value) => value + 1)
  }, [])
  useSessionOrgAdoption(signedIn && sessionOrg?.generation === tokenGeneration ? sessionOrg.org : null, adoptOrgId)

  useEffect(() => {
    return () => {
      grantRequest.current?.abort()
      grantRequest.current = null
      actionInFlight.current = false
    }
  }, [signedIn, orgId, state.ready, state.status, state.helloSentAt])

  useEffect(() => {
    if (!grantAttempt.current) return
    bindingPending.current = false
    setBinding(false)
    setGrantFailed(false)
  }, [signedIn, orgId, state.helloSentAt])

  useEffect(() => {
    if (!signedIn || !['unbound', 'connected'].includes(state.status)) return undefined
    if (state.status === 'connected' && (!isUuid(orgId) || !sameId(state.ready.platformTenantId, orgId))) return undefined
    let live = true
    setProjects([])
    setProjectId('')
    setVersions([])
    setVersionId('')
    setProjectsFailed(false)
    if (!isUuid(orgId)) {
      setCatalogMessage('Choose a workspace in Studio, then reopen this palette.')
      return undefined
    }
    setCatalogMessage('Loading projects.')
    Promise.resolve().then(() => listProjects(orgId)).then((items) => {
      if (!live) return
      const available = Array.isArray(items) ? items.filter((item) => isUuid(item?.project_id)) : []
      setProjects(available)
      setCatalogMessage(available.length ? '' : 'This workspace has no projects yet.')
    }).catch(() => {
      if (live) {
        setCatalogMessage('Projects could not be loaded. Please try again.')
        setProjectsFailed(true)
      }
    })
    return () => { live = false }
  }, [state.status, state.ready?.platformTenantId, signedIn, orgId, projectsAttempt])

  useEffect(() => {
    setVersions([])
    setDrawings([])
    setVersionId('')
    setVersionMessage('')
    setVersionsFailed(false)
    if (state.status !== 'unbound' || !signedIn || !isUuid(orgId) || !projectId) return undefined
    let live = true
    setVersionMessage('Loading drawing versions.')
    Promise.resolve().then(() => openProject(projectId, orgId)).then((project) => {
      if (!live) return
      const items = project?.drawing_versions
      const available = Array.isArray(items) ? items.filter((item) =>
        [item?.version_id, item?.drawing_id, item?.project_id, item?.org_id].every(isUuid) &&
        sameId(item.org_id, orgId) && sameId(item.project_id, projectId)) : []
      setVersions(available)
      setDrawings(Array.isArray(project?.drawing_artifacts) ? project.drawing_artifacts : [])
      setVersionMessage(available.length ? '' : 'This project has no drawing versions available to connect.')
    }).catch(() => {
      if (live) {
        setVersionMessage('Drawing versions could not be loaded. Please try again.')
        setVersionsFailed(true)
      }
    })
    return () => { live = false }
  }, [projectId, orgId, signedIn, state.status, versionsAttempt])

  useEffect(() => {
    if (!boundIdentity) return undefined
    let live = true
    const [tenantId, boundProjectId, boundDrawingId, boundVersionId] = JSON.parse(boundIdentity)
    if (!boundRequests.current.has(boundIdentity)) {
      boundRequests.current.set(boundIdentity, Promise.resolve().then(() => openProject(boundProjectId, tenantId)).then((project) => {
        const version = Array.isArray(project?.drawing_versions) && project.drawing_versions.find((item) =>
          sameId(item?.version_id, boundVersionId) && sameId(item?.drawing_id, boundDrawingId) &&
          sameId(item?.project_id, boundProjectId) && sameId(item?.org_id, tenantId))
        return { project, label: version ? drawingName(version, Array.isArray(project.drawing_artifacts) ? project.drawing_artifacts : []) : null }
      }).catch(() => null))
    }
    boundRequests.current.get(boundIdentity).then((detail) => {
      if (live) setBoundDetail({ identity: boundIdentity, ...detail })
    })
    return () => { live = false }
  }, [boundIdentity])

  // Reset the old connection before child effects can acquire the shared command slot.
  useLayoutEffect(() => {
    if (state.ready) { setAwaitingReady(false); setReadyTimedOut(false) }
    setGrantFailed(false)
    if (bindingPending.current && state.status === 'connected') headingRef.current?.focus()
    bindingPending.current = false
    actionInFlight.current = false
    setBinding(false)
    setWorking(false)
  }, [state.ready, state.status])

  useLayoutEffect(() => { setPublishPrompt(null) }, [boundIdentity, state.ready?.sessionId])

  useEffect(() => {
    const previous = previousConnection.current
    previousConnection.current = { status: state.status, fingerprint: state.ready?.documentFingerprint }
    if (state.status === 'connected') {
      setActionMessage(signedIn && isUuid(orgId) && !otherWorkspace
        ? (host === 'autocad' ? 'DWG connected.' : 'Drawing connected.') : '')
    } else if (state.status !== previous.status || state.ready?.documentFingerprint !== previous.fingerprint) {
      setActionMessage('')
    }
  }, [state.status, state.ready, boundProject?.name, signedIn, orgId, otherWorkspace, host])

  useEffect(() => {
    setHelloTimedOut(false)
    if (state.status !== 'connecting') return undefined
    setActionMessage(`Waiting for ${hostName}.`)
    const timer = setTimeout(() => {
      setHelloTimedOut(true)
      setActionMessage(`${hostName} has not answered yet. Check that ${hostName} is open, then try again.`)
    }, Math.max(0, 10_000 - (Date.now() - (state.helloSentAt ?? Date.now()))))
    return () => clearTimeout(timer)
  }, [state.status, state.helloSentAt, helloAttempt, hostName])

  useEffect(() => {
    const message = commandMessage(state.lastCommand, hostName)
    if (message) setActionMessage(message)
  }, [state.lastCommand, hostName])

  useEffect(() => {
    const accepted = state.bindingResult === 'DWG connected. Starting the signed cross-probe session.'
    const waiting = state.bindingResult === 'Waiting for confirmation in AutoCAD.'
    const bindingMessage = host === 'autocad' ? state.bindingResult
      : state.bindingResult?.replace(/^DWG /, 'Drawing ').replaceAll('AutoCAD', hostName)
    if (bindingMessage) setActionMessage(accepted
      ? `Waiting for ${hostName} to confirm the drawing connection.`
      : grantAttempt.current && waiting ? `Confirm in ${hostName}` : bindingMessage)
    if (state.status === 'unbound' && grantAttempt.current && accepted) setAwaitingReady(true)
    if (state.status !== 'unbound' || (state.bindingResult && !waiting)) {
      if (!accepted) {
        if (bindingPending.current && state.status === 'unbound') setFocusConnect(true)
        if (grantAttempt.current && state.status === 'unbound' && state.bindingResult) setGrantFailed(true)
        bindingPending.current = false
      }
      setBinding(false)
    }
  }, [state.status, state.bindingResult, host, hostName])

  useEffect(() => {
    if (!binding) return undefined
    const timer = setTimeout(() => {
      grantRequest.current?.abort()
      if (grantAttempt.current) setAwaitingReady(true)
      actionInFlight.current = false
      bindingPending.current = false
      setFocusConnect(true)
      setBinding(false)
      bridge.retryHello()
      setActionMessage(grantAttempt.current
        ? `The connection outcome is unknown. Check ${hostName}. Waiting for a new ${hostName} connection before retrying.`
        : `${hostName} did not answer. Look for a confirmation window in ${hostName}, then try again.`)
    }, 60_000)
    return () => clearTimeout(timer)
  }, [binding, bridge, hostName])

  useEffect(() => {
    if (!awaitingReady) return undefined
    setReadyTimedOut(false)
    const timer = setTimeout(() => {
      setAwaitingReady(false)
      setReadyTimedOut(true)
      setActionMessage(humanizeError(`${hostName} has not confirmed the drawing connection. Check its status or reopen the palette.`))
    }, 10_000)
    return () => clearTimeout(timer)
  }, [awaitingReady, helloAttempt, hostName])

  useEffect(() => {
    if (!focusConnect || binding) return
    if (connectRef.current && !connectRef.current.disabled) connectRef.current.focus()
    setFocusConnect(false)
  }, [focusConnect, binding])

  async function connect(chosenVersionId) {
    const version = versions.find((item) => item.version_id === chosenVersionId)
    if (!version || binding || sending || actionInFlight.current || awaitingReady || !signedIn || !isUuid(orgId)) return
    const operation = {}
    actionInFlight.current = operation
    bindingPending.current = true
    grantAttempt.current = state.bindingGrantVersion === 1
    setGrantFailed(false)
    setBinding(true)
    setActionMessage(grantAttempt.current ? 'Checking your access in Leaf Automation Studio' : `Waiting for confirmation in ${hostName}.`)
    try {
      if (grantAttempt.current) {
        const controller = new AbortController()
        const channel = bridge.channel
        const ready = bridge.state?.ready
        grantRequest.current = controller
        const { grant } = await requestBindingGrant(version.project_id, version.version_id, {
          pluginSessionId: state.ready.sessionId, documentFingerprint: state.ready.documentFingerprint,
        }, { signal: controller.signal })
        if (controller.signal.aborted || actionInFlight.current !== operation) return
        if (bridge.channel !== channel || bridge.state?.ready !== ready || !isSignedIn() || getStoredOrgId() !== orgId) throw new Error('AutoCAD connection changed')
        setActionMessage(`Confirm in ${hostName}`)
        await bridge.bindDrawingWithGrant(grant)
      } else await bridge.bindDrawing({
        platformTenantId: version.org_id, projectId: version.project_id,
        drawingId: version.drawing_id, drawingVersionId: version.version_id,
      })
    } catch (error) {
      if (actionInFlight.current !== operation) return
      bindingPending.current = false
      setFocusConnect(true)
      setBinding(false)
      setGrantFailed(grantAttempt.current)
      setActionMessage(error?.name === 'BindingGrantError' ? error.userMessage : 'The drawing could not be connected. Please try again.')
    } finally {
      if (actionInFlight.current === operation) {
        grantRequest.current = null
        actionInFlight.current = false
      }
    }
  }

  const signInHint = `Check ${hostName} for a sign-in window. If nothing opens, select Sign in again.`

  function signInFromPalette() {
    if (!isHostAuthMode()) return login()
    requestHostSignIn()
    setActionMessage(signInHint)
  }

  async function runAction(action, name = true) {
    if (actionInFlight.current || working) return
    const operation = {}
    actionInFlight.current = operation
    setWorking(name)
    setActionMessage('')
    try {
      const outcome = await action()
      if (actionInFlight.current !== operation) return
      const message = commandMessage(outcome, hostName)
      if (message) setActionMessage(message)
    } catch {
      if (actionInFlight.current === operation) setActionMessage('The request could not be completed. Please try again.')
    } finally {
      if (actionInFlight.current === operation) {
        actionInFlight.current = false
        setWorking(false)
      }
    }
  }

  function openBoundSnapshot() {
    const ready = state.ready
    if (!boundIdentity || ready?.snapshotOpen !== true) return
    const scope = { organization_id: orgId, project_id: ready.projectId,
      drawing_id: ready.drawingId, input_version_id: ready.drawingVersionId }
    const generation = authGeneration.current
    const stillSignedIn = () => authGeneration.current === generation &&
      isSignedIn() && sameId(getStoredOrgId(), scope.organization_id)
    return runAction(async () => {
      setSnapshotOutcome(null)
      const editor = createProjectDrawingEditor({
        transport: createProjectDrawingEditorTransport(),
        getScope: () => stillSignedIn() && bridge.state.ready === ready ? scope : null,
      })
      const snapshot = await editor.readVersion(scope.input_version_id)
      if (!stillSignedIn()) return
      const outcome = await bridge.openSnapshot(ready.protocolVersion === 'leaf.web-bridge.v2'
        ? { versionId: snapshot.versionId, expectedSha256: snapshot.source_sha256 }
        : snapshot, ready, stillSignedIn)
      if (stillSignedIn()) setSnapshotOutcome({ org: scope.organization_id, status: outcome.status })
    }, 'open_snapshot')
  }

  function handleRunAccepted(tool) {
    const capabilities = tool.capabilities ?? tool.manifest?.capabilities
    if (Array.isArray(capabilities) && capabilities.some((capability) =>
      typeof capability === 'string' && (capability === 'drawing.write' || capability.startsWith('drawing.write:')))) {
      setPublishPrompt(tool.name)
    }
  }

  const selectedTarget = state.selectedObjectId || (state.selectedHandles?.length ? { objectHandles: state.selectedHandles } : null)
  const selectedLabel = state.selectedObjectId || (state.selectedHandles?.length === 1 ? state.selectedHandles[0] : null)
  const selectionMessage = selectedLabel ? `Selected object: ${selectedLabel}` : state.selectedHandles?.length
    ? `${state.selectedHandles.length} objects selected (${state.selectedHandles.slice(0, 3).join(', ')}${state.selectedHandles.length > 3 ? `, and ${state.selectedHandles.length - 3} more` : ''})`
    : ''

  return (
    <main className="leaf-platform" data-leaf-theme="paper" aria-labelledby="leaf-platform-title">
      <header>
        <p className="leaf-platform-context">Studio in {hostName}</p>
        <h1 id="leaf-platform-title" ref={headingRef} tabIndex={-1}>Drawing connection</h1>
      </header>
      <p role="status" aria-live="polite" className="leaf-platform-status">{signedIn && actionMessage === signInHint ? '' : actionMessage}</p>
      {signedIn && sameId(snapshotOutcome?.org, orgId) &&
        <p role="status">{snapshotMessage(snapshotOutcome.status, hostName)}</p>}
      {readyTimedOut && <section>
        <button type="button" onClick={() => {
          setReadyTimedOut(false)
          bridge.retryHello()
          setHelloAttempt((attempt) => attempt + 1)
        }}>Check connection status</button>
        <StudioRecovery host={host} hostName={hostName} />
      </section>}
      <div role="status" aria-live="polite" aria-atomic="true" aria-label="Selection" style={{ position: 'absolute', width: 1, height: 1, padding: 0, margin: -1, overflow: 'hidden', clip: 'rect(0, 0, 0, 0)', whiteSpace: 'nowrap', border: 0 }}>{selectionMessage}</div>
      {state.status === 'unavailable' && <section>
        <p>This page connects {host === 'revit' ? 'a' : 'an'} {hostName} drawing to a drawing version in your Leaf Automation Studio workspace.</p>
        <p>Open this page from {hostName} with {hostCommand(host)}.</p>
        {browserStudio && <a className="leaf-browser-return" href={browserStudio} target="_blank" rel="noopener noreferrer">Open Studio in a new tab</a>}
        <a className="leaf-browser-return" href="/app">{browserStudio ? 'Open the CAD workspace' : 'Back to Studio'}</a>
      </section>}
      {state.status === 'connecting' && helloTimedOut && <button type="button" onClick={() => {
        bridge.retryHello()
        setHelloAttempt((attempt) => attempt + 1)
      }}>Try again</button>}
      {state.status === 'unbound' && <section>
        {!signedIn ? <>
          <p>Sign in to open this drawing in Studio or connect it to your workspace.</p>
          <button type="button" disabled={working} onClick={() => runAction(signInFromPalette)}>Sign in</button>
        </> : <>
          <OpenInStudioPanel key={state.ready?.sessionId} bridge={bridge} hostName={hostName} disabled={binding || awaitingReady} onBusyChange={setSending} />
          <h2>Or connect to a drawing version already in Studio</h2>
          {catalogMessage && <p>{catalogMessage}</p>}
          {(!isUuid(orgId) || catalogMessage === 'This workspace has no projects yet.') && <StudioRecovery host={host} hostName={hostName} />}
          {projectsFailed && <button type="button" disabled={binding} onClick={() => setProjectsAttempt((attempt) => attempt + 1)}>Try again</button>}
          {projects.length > 0 && <label>
            Project
            <select value={projectId} disabled={binding} onChange={(event) => { setProjectId(event.target.value); setVersionId('') }}>
              <option value="">Choose a project</option>
              {projects.map((project) => <option key={project.project_id} value={project.project_id}>{project.name || 'Untitled project'}</option>)}
            </select>
          </label>}
          {versionMessage && <p>{versionMessage}</p>}
          {versionMessage === 'This project has no drawing versions available to connect.' && <StudioRecovery host={host} hostName={hostName} />}
          {versionsFailed && <button type="button" disabled={binding} onClick={() => setVersionsAttempt((attempt) => attempt + 1)}>Try again</button>}
          {versions.length > 0 && <>
            <label>
              Drawing version
              <select value={versionId} disabled={binding} onChange={(event) => setVersionId(event.target.value)}>
                <option value="">Choose a drawing version</option>
                {versions.map((version) => <option key={version.version_id} value={version.version_id}>
                  {versionLabel(version, drawings)}
                </option>)}
              </select>
            </label>
            {chosenVersion && <p className="leaf-platform-summary">Connect this {drawingType} to {typeof chosenProject?.name === 'string' && chosenProject.name.trim() ? chosenProject.name : 'Untitled project'} / {drawingName(chosenVersion, drawings)} / Version {chosenVersion.seq ?? '?'}. You cannot change this from the palette later.</p>}
            <button ref={connectRef} type="button" disabled={!versionId || binding || awaitingReady || sending} onClick={() => connect(versionId)}>Connect drawing</button>
            {grantFailed && <button type="button" disabled={binding || awaitingReady || sending} onClick={() => connect(versionId)}>Try again</button>}
          </>}
        </>}
      </section>}
      {state.status === 'connected' && <section>
        {!signedIn ? <>
          <p>This {drawingType} is connected. Sign in to use this connection.</p>
          <button type="button" disabled={working} onClick={() => runAction(signInFromPalette)}>Sign in</button>
        </> : !isUuid(orgId) ? <><p>Choose a workspace in Studio, then reopen this palette.</p><StudioRecovery host={host} hostName={hostName} /></>
          : otherWorkspace ? <><p>This {drawingType} belongs to another workspace. Open that workspace in Studio to use this connection.</p><StudioRecovery host={host} hostName={hostName} /></> : <>
          <p>{boundProject?.name ? `Connected to ${boundProject.name}.` : 'Drawing connected; project name unavailable.'}</p>
          {!boundProject?.name && <button type="button" onClick={() => setProjectsAttempt((attempt) => attempt + 1)}>Retry project name</button>}
          {boundDetail?.identity === boundIdentity && boundDetail.label && <p>{boundDetail.label}</p>}
          <p>{selectedLabel ? <>Selected object: <span>{selectedLabel}</span></> : state.selectedHandles?.length
            ? selectionMessage
            : `Select objects in your ${hostName} drawing to use these buttons.`}</p>
          <div className="leaf-platform-actions">
            {state.ready?.snapshotOpen === true &&
              <button type="button" disabled={!!working} onClick={openBoundSnapshot}>
                {working === 'open_snapshot' ? 'Opening...' : `Open in ${hostName}`}
              </button>}
            <button type="button" disabled={!selectedTarget || !!working} onClick={() => runAction(() => bridge.focusObject(selectedTarget, 'select'), 'select')}>{working === 'select' ? 'Selecting...' : 'Select'}</button>
            <button type="button" disabled={!selectedTarget || !!working} onClick={() => runAction(() => bridge.focusObject(selectedTarget, 'focus'), 'focus')}>{working === 'focus' ? 'Zooming...' : 'Zoom to'}</button>
          </div>
          {boundDetail?.identity === boundIdentity && boundDetail.project &&
            (studioFeatureAvailable('cad.drawing-sync') && studioFeatureAvailable('profile.cad.drawing-sync')
              ? <>
                {publishPrompt && <div role="status" className="leaf-platform-summary">
                  <p>{publishPrompt} changed the drawing in {hostName}.</p>
                  {pendingPull && <p>Pull the Studio changes first, then publish.</p>}
                  <button type="button" disabled={!!working || pendingPull} onClick={() => setPublishRequest((n) => n + 1)}>Publish changes to Studio</button>
                </div>}
                <DrawingSyncRow key={boundIdentity} project={boundDetail.project} ready={state.ready} bridge={bridge} working={working} setWorking={setWorking} host={host} publishRequest={publishRequest} onPendingPullChange={setPendingPull} onPublished={clearPublishPrompt} />
              </>
              : <div className="leaf-platform-summary" aria-label="Drawing sync"><h2>Drawing sync</h2><p>Sync back to {hostName} is coming soon.</p></div>)}
          {state.ready?.capabilities?.runTool === true &&
            <BranchToolsPanel key={boundIdentity + ':' + state.ready.sessionId} bridge={bridge} working={working} setWorking={setWorking} hostName={hostName} onRunAccepted={handleRunAccepted} />}
        </>}
      </section>}
      <DiagnosticsDetails />
    </main>
  )
}
