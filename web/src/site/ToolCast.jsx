import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  config,
  getCapabilities,
  createOrg,
  createProject,
  getDrawingIntake,
  getDrawingVersions,
  getJob,
  getSession,
  getSessionIdentity,
  isWorkspaceBootstrapRequired,
  getTools,
  listProjects,
  nlPrompt,
  openProject,
  runToolAsync,
  publishStagedAuthor,
  recordToEnvelope,
  restoreDrawingVersion,
  runTool,
} from '../api.js'
import { classifyAgentError } from '../converse.js'
import { describeListState } from '../fetchBudget.js'
import { resumeHref } from '../components/ConversationList.jsx'
import LiveRegion, { HIDE_WITH_CLASS } from '../components/LiveRegion.jsx'
import ConversePanel from '../components/ConversePanel.jsx'
import AuthorPanel from '../components/AuthorPanel.jsx'
import CapabilityCatalog from '../components/CapabilityCatalog.jsx'
import ClaudeAccountPanel from '../components/ClaudeAccountPanel.jsx'
import useTenantMcpRegistry from '../useTenantMcpRegistry.js'
import { useCatalogPublicationRefresh } from '../lib/catalogPublications.js'
import CheckoutControls from '../components/CheckoutControls.jsx'
import DetailsDrawer from '../components/DetailsDrawer.jsx'
import DrawingUploadControl from '../components/DrawingUploadControl.jsx'
import Legend from '../components/Legend.jsx'
import ProjectSwitcher from '../components/ProjectSwitcher.jsx'
import SelectionReadout from '../components/SelectionReadout.jsx'
import RoutePanel from '../components/RoutePanel.jsx'
// Slice 5a: the console's command bar IS the stage's command bar.
import PromptBox from '../components/PromptBox.jsx'
import ResultPanel from '../components/ResultPanel.jsx'
import QuotaCard from '../components/QuotaCard.jsx'
import DegradedBanner from '../components/DegradedBanner.jsx'
// Slice 4a: the ONE shell wrapper both scenes mount. The tabs, the product
// frame, the entitlement gate, the job rail and the toast all mount through
// its slots now, so the stage and the console cannot drift apart again.
import SurfaceFrame from './SurfaceFrame.jsx'
import { stageRunDisabledReason, stageHelpPaletteRow } from './stageRunReasons.js'
import { versionShortcutDecision } from '../lib/actionRegistry.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { useActiveTurnForJob } from '../lib/stopOwner.js'
import SessionGate from '../components/SessionGate.jsx'
import OpsDrawer from '../components/OpsDrawer.jsx'
import WorkspaceSummary from '../components/WorkspaceSummary.jsx'
import WorkspaceBootstrapGate from '../components/WorkspaceBootstrapGate.jsx'
import ProjectLifecyclePanel from '../projects/ProjectLifecyclePanel.jsx'
import { ENV_LIFECYCLE_UI } from '../projects/flag.js'
import CadEditSurface from '../cadedit/CadEditSurface.jsx'
import { ENV_CAD_EDIT } from '../cadedit/flag.js'
import IosSurface from '../ios/IosSurface.jsx'
import { ENV_IOS_SURFACE } from '../ios/flag.js'
import useIosSurface from '../ios/useIosSurface.js'
import { useIosShipController } from '../ios/useIosShipController.js'
import { useWorkspaceControllers } from '../controllers/WorkspaceControllerProvider.jsx'
import useCatalogController from '../controllers/catalog/useCatalogController.js'
import { setCredentialMountAvailable } from '../lib/secretGuardTransport.js'
import { useToastBus } from '../lib/notifications.js'
import { CAM_FOCUS, pushOnOpen, useViewParamSeat } from '../lib/urlState.js'
import { resolvePublishedCatalogTool } from './publishedCatalogTool.js'
import { tourEntry } from '../tourEntry.js'
import { track, setTourStep } from '../telemetry.js'
import useBuildQueue from '../controllers/useBuildQueue.js'
import useJobController from '../controllers/useJobController.js'
import useAuthorStageController from '../controllers/useAuthorStageController.js'
import usePlatformTrustController from '../controllers/platform/usePlatformTrustController.js'
import useWorkspaceController from '../controllers/workspace/useWorkspaceController.js'
import useSessionOrgAdoption from '../controllers/workspace/useSessionOrgAdoption.js'
import useCheckoutController from '../controllers/checkout/useCheckoutController.js'
import { checkoutScopeDrawingId } from '../controllers/checkout/createCheckoutController.js'
import useDrawingUploadController from '../controllers/upload/useDrawingUploadController.js'
import useSessionController from '../controllers/session/useSessionController.js'
import { selectCurrentProjectName } from '../controllers/workspace/createWorkspaceController.js'
import { useDrawingScopeReset } from '../drawing/DrawingIdentityProvider.jsx'
import { matchPrompt } from '../mock/mockNlPrompt.js'
import {
  confirmRunIntent,
  createCatalogRunContext,
  createCatalogToolSnapshot,
  createRunIntentState,
  dismissRunIntent,
  mintCorrelationId,
  prepareCatalogRunParams,
  stageRunIntent,
} from '../runIntent.js'
import VersionList, { VersionPreviewStrip } from '../components/VersionList.jsx'
import { navigate } from './router.js'
import {
  PRODUCT_SURFACES, productSurfaceFromSearch, productSurfaceStates, searchForProductSurface,
} from './productSurfaces.js'
import { useSurfaceContract } from './useSurfaceContract.js'
import { deriveWorkspaceProjectState } from './workspaceProjectState.js'
import { isAccountUploadDrawingId } from '../workspace/createProjectFromDrawing.js'
import {
  iosShipLaunchAffordance,
} from './iosShipReadiness.js'
import { authConfigured, isAuthRedirectCallback, isSignedIn, login, subscribeBeforeLogout } from '../auth.js'
import { agentBannerFor as agentBannerForKind, OPERATOR_AGENT_BANNER_COPY } from '../lib/agentBanner.js'
import { selectEntity } from '../lib/selectEntity.js'
import { countEntitiesByLayer } from '../lib/layerCounts.js'
import { describeLockHolder, getSessionHolderId } from '../checkoutIdentity.js'
import DemoTour from '../demo/DemoTour.jsx'
import DemoConversationPanel, { demoReplyFor } from '../demo/DemoConversationPanel.jsx'
import FirstRunCoach from '../demo/FirstRunCoach.jsx'
import { shouldStartTour } from '../demo/tourEntry.js'
import * as mockVersions from '../mock/mockVersions.js'
import { humanizeError, MSG_GENERIC } from '../errorHumanize.js'

export function panelErrorText(value) {
  if (typeof value !== 'string' && !(value instanceof Error && typeof value.message === 'string' && value.message.trim())) {
    return MSG_GENERIC
  }
  const text = humanizeError(value)
  return text.slice(0, 300)
}

// Unavailable tabs stay in the arrow-key order so their reason is discoverable.
export function moveStageTab(event) {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
  const tabs = [...event.currentTarget.querySelectorAll('[role="tab"]')]
  if (!tabs.length) return
  const current = Math.max(0, tabs.indexOf(document.activeElement))
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
    : (current + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length
  event.preventDefault()
  tabs[next].focus()
  tabs[next].click()
}

// The drawing state a session load seats. Pure, never throws: a versions
// summary is adopted only when head is an integer >= 1 and latest an integer
// >= head (no coercion, "3" is not a head); anything else seats head 1, the
// only honest default when the drawing's real version facts are unknown.
export function sessionDrawingState(drawingId, summary) {
  const head = summary && typeof summary === 'object' ? summary.head : undefined
  const latest = summary && typeof summary === 'object' ? summary.latest : undefined
  if (!Number.isInteger(head) || head < 1 || !Number.isInteger(latest) || latest < head) {
    return { drawing_id: drawingId, version: 1, head: 1, latest: 1 }
  }
  const version = Number.isInteger(summary.version) && summary.version >= 1 ? summary.version : head
  return { drawing_id: drawingId, version, head, latest }
}

const CAT_REQUEST = 'Rearrange the existing panels in this drawing into the shape of a sitting cat. Preserve every panel, create a new version, and show me the proposed change before anything runs.'
// Catalog is browsable with no drawing open (rail row B2: the rail advertises
// "44 tools" before a drawing exists, so the tab must let a signed-in user look);
// only running a tool still needs one.
const CATALOG_NEEDS_DRAWING_NOTE = 'Upload a DWG or DXF to run this tool.'
// Slice 5a: the stage's command bar is the console's PromptBox (components/
// PromptBox.jsx), mounted below where the hand-rolled input row and controls
// row stood. These are the hooks the e2e rows key off, ADDED beside
// PromptBox's own classes on the same nodes (36 assertions across web/e2e
// query .tc-bar-input, .tc-run, .tc-bar-proj, .tc-bar-key and
// aria-label="Command bar"; the scout table is in the PR). Module-scoped so
// the props are referentially stable across renders.
const STAGE_BAR_CLASSES = Object.freeze({ wrap: 'tc-bar-input-row', input: 'tc-bar-input', run: 'tc-run' })
// Static on purpose: staging polish-pins asserts the literal text ⌘K, on a
// Linux runner, where PromptBox's own platform-aware keycap would print
// Ctrl+K. SiteRoot.jsx binds the real chord (metaKey || ctrlKey + K) and
// focuses .tc-bar-input; the cap only names it.
const STAGE_BAR_KEYCAP = <span className="key tc-bar-key">⌘K</span>
const PROOF_MODE =
  import.meta.env.VITE_CAT_PROOF === '1' ||
  new URLSearchParams(window.location.search).get('proof') === '1'
const DEMO_VALUE = new URLSearchParams(window.location.search).get('demo')
// A signed-in user gets the live session and mounted-account path on the same
// CAD surface. Only an anonymous demo remains fully local.
const PUBLIC_DEMO = DEMO_VALUE === '1' && !isSignedIn()
const LIVE_TOUR_REQUESTED = DEMO_VALUE === 'tour'
const LIVE_DEMO = LIVE_TOUR_REQUESTED || (DEMO_VALUE === '1' && isSignedIn())
const MODE_DRAWING_ID = PUBLIC_DEMO
  ? 'demo'
  : PROOF_MODE
    ? 'cat-panels'
    : LIVE_DEMO
      ? 'rooftop_demo'
      : null
const catalogServices = { getTools, getCapabilities, routePrompt: nlPrompt }
// Creation stays on POST /api/projects. The lifecycle factory
// (POST /api/projects/blank) goes through _get_lifecycle_actor, which REQUIRES
// X-Actor-Binding-Id whenever LEAF_AUTH_LIVE is off (the default, platform/
// deps.py auth_live). Nothing in the browser can produce that id, so routing
// creation there breaks project creation in every auth-off deployment, flag on
// or off. POST /api/projects now mints the creator's project membership from
// the VERIFIED subject (platform/store.py _grant_creator_project_membership),
// so a project created here under live auth is fully manageable by the person
// who created it. With auth off no identity is proven, no membership is
// invented, and the lifecycle panel below still reports the server's own 403 -
// a truthful read of the demo seam, not a client-side failure to try.
const workspaceServices = { createOrg, listProjects, createProject, openProject }
const UNIFIED_TOUR_STEPS = [
  {
    id: 'welcome',
    title: 'One operator scene',
    body: 'The drawing, request, approval, job, result, version history, and trust state stay together here.',
    target: '.stage-root',
  },
  {
    id: 'viewer',
    title: 'The resident drawing',
    body: 'This canvas stays mounted while the operator moves between tools and results. Pan, zoom, select, and Fit all act on this drawing.',
    target: '.stage-viewer',
  },
  {
    id: 'request',
    title: 'Ask Claude for the cat edit',
    body: 'The real command bar classifies this request, sends the same text and route hint to Claude, and waits for a proposal.',
    target: '.tc-bar',
    prompt: CAT_REQUEST,
    action: 'version',
  },
  {
    id: 'approval',
    title: 'Approval owns the write boundary',
    body: 'Review the proposed drawing.write action, then select Approve. The tour will wait for the new version.',
    target: '.converse-confirm, .tc-operator-rail',
    action: 'version',
  },
  {
    id: 'versions',
    title: 'The cat is a new version',
    body: 'The result, parent version, preview, Undo, and Redo remain available without leaving the scene.',
    target: '.tc-rail-r',
  },
  {
    id: 'trust',
    title: 'Operational trust stays visible',
    body: 'Backend health, usage, plan gates, platform identity, and the Claude grant stay separate and refreshable.',
    target: '.tc-rail-r',
  },
  {
    id: 'exit',
    title: 'Continue in the same scene',
    body: 'Exit the walkthrough and keep working with the cat version, job receipt, and complete operator surface still in place.',
    target: null,
    action: 'exit',
  },
]

export function phaseLabel(phase) {
  if (phase === 'empty') return 'No drawing yet'
  if (phase === 'loading') return 'Loading drawing'
  if (phase === 'ready') return 'Drawing ready'
  if (phase === 'starting') return 'Starting request'
  if (phase === 'proposal') return PROOF_MODE ? 'Waiting for approval' : 'Assistant response'
  if (phase === 'running') return 'Running request'
  if (phase === 'complete') return 'Drawing updated'
  if (phase === 'tool-complete') return 'Tool run complete'
  if (phase === 'undone') return 'Previous version restored'
  // Pilot round 2 (try-signed-out-reads-as-request-failed): an anonymous
  // visitor made no request, so the 401 is a state, not a failure. 'failed'
  // stays for real failures that carry an error sentence.
  if (phase === 'signed-out') return 'Not signed in'
  if (phase === 'failed') return 'Request failed'
  return 'Workspace state unavailable'
}

// Whether this SPA page load ever saw an ACTIVE platform session. Lives at
// module scope so it survives ToolCast unmounts (route to /sheets or /app and
// back); see the first-run coach gate below.
let sessionWasActiveThisPageLoad = false

function AccountDetailsRefresh() {
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const refresh = async () => {
    if (busy) return
    setBusy(true)
    setStatus('')
    try {
      const response = await fetch(`${config.apiBase}/api/health`, { method: 'GET' })
      if (!response.ok) throw new Error('Health unavailable')
      await response.json()
      setStatus('Up to date')
    } catch {
      setStatus('Refresh unavailable. Try again.')
    } finally {
      setBusy(false)
    }
  }
  return <>
    <button type="button" className="chip-act drawer-act" disabled={busy} onClick={refresh}>Refresh</button>
    <span role="status">{busy ? 'Checking health…' : status}</span>
  </>
}

export default function ToolCast({
  active,
  drawingId,
  onDrawingReady,
  onFitDrawing,
  onViewModeChange,
  onVisibleLayersChange,
  selectedHandle,
  onSelectedHandleChange,
  onResultOverlayChange,
}) {
  const [prompt, setPrompt] = useState(PROOF_MODE ? CAT_REQUEST : '')
  const [activeSurface, setActiveSurface] = useState(() => productSurfaceFromSearch(window.location.search))
  const {
    converse,
    bindConverseProject,
    drawing,
    drawingEvent,
    drawingError,
    instanceId,
  } = useWorkspaceControllers()
  const {
    sessionId,
    turns,
    activeRequests,
    requestStatus,
    startTurn,
    clear: clearConverse,
    resetCached,
  } = converse
  const startTurnRef = useRef(startTurn)
  startTurnRef.current = startTurn
  const platformSession = useSessionController()
  const sessionAuthRequired = platformSession.status === 'required'
  const sessionReady = PUBLIC_DEMO || platformSession.status === 'active'
  const transportMock = PUBLIC_DEMO || !sessionReady
  const sessionReadyRef = useRef(sessionReady)
  sessionReadyRef.current = sessionReady
  // THE SURFACE CONTRACT (standardization slice 2, docs/convergence/
  // SURFACE-CONTRACT.md). Slice 7b: reads the tenant's surface-config overlay
  // through the hook instead of the bare contract; byte-identical to
  // `surfaceContract(id)` for a tenant with no overlay (useSurfaceContract's
  // own contract). `transportMock` must be computed first (it depends on
  // platformSession above), so this sits here rather than beside
  // `activeSurface`.
  const surfaceSlots = useSurfaceContract(activeSurface, transportMock)
  // The stage picks its arm from the DECLARED branch instead of comparing
  // activeSurface to a string literal. Truth table is unchanged: 'cad' for
  // cad, 'ios' for ios, 'frame' for browser AND solar (the stage gives Solar
  // CAD no drafting cockpit; that divergence from the console is documented,
  // and preserved here on purpose, not fixed).
  // src/site/surfaceGates.test.js pins this equal to the old ternary.
  const stageBranch = surfaceSlots.chrome.stageBranch
  // Slice 7a (standardization, D3 close): the workspace rail (Operator /
  // Catalog / Author / Project) used to mount only inside the `stageBranch
  // === 'cad'` arm below, diverging from the console's un-gated AuthorPanel
  // (App.jsx:2735, docs/convergence/SURFACE-CONTRACT.md's D3 row). It now
  // mounts on every surface the CONTRACT declares reachable, the same one
  // `authoring` slot the console's note already calls true on every surface
  // — no second `authoringStage` slot was added. `stageBranch === 'ios'` is
  // checked BEFORE this in the render ternary below (not through this flag),
  // which is what keeps the ios ship lane — its own rail, D1/D2, untouched —
  // the sole content on ios's stage even though ios's own `authoring` stays
  // `true` (it truly is reachable from the console's un-gated rail, so
  // flipping it to `false` would misdeclare the console's own behaviour).
  const authoringOnStage = surfaceSlots.authoring === true
  // Slice 6a: the version tab mounts where the CONTRACT says versions exist
  // (`drawing` today on cad and solar), never on a surface literal. A surface
  // declaring `none` gets no Versions tab and no version panel at all.
  const versionsMounted = surfaceSlots.versions !== 'none'
  // The refusal copy points at the Claude accounts panel only where this shell
  // mounts one. The trust rail does, and the panel self-guards with
  // `if (mock) return null`, so this is the same answer the control gives
  // itself. The transports read it (plain functions, no props to thread).
  useEffect(() => { setCredentialMountAvailable(!transportMock) }, [transportMock])
  // The first-run coach is only for visitors who were never signed in during
  // this page view. An active session that later expires flips status back
  // to 'required' (any subscribed 401 does it), and a first-run hint
  // surfacing mid-session for a returning user is noise, not coaching.
  // Module-scoped (not a ref): navigating through /sheets or /app unmounts
  // ToolCast, and a remount within the same SPA page load must not forget
  // that the visitor was signed in.
  useEffect(() => {
    if (platformSession.status === 'active') sessionWasActiveThisPageLoad = true
  }, [platformSession.status])
  useEffect(() => {
    const restoreSurface = () => setActiveSurface(productSurfaceFromSearch(window.location.search))
    window.addEventListener('popstate', restoreSurface)
    return () => window.removeEventListener('popstate', restoreSurface)
  }, [])
  const requireAuth = platformSession.actions.requireAuth
  const [phase, setPhase] = useState('loading')
  const [error, setError] = useState(null)
  const [linkedJobId, setLinkedJobId] = useState(null)
  const [tenantId, setTenantId] = useState('try-surface')
  const [checkoutHolder, setCheckoutHolder] = useState(() => getSessionHolderId())
  const [guestDrawing, setGuestDrawing] = useState(null)
  const [sessionTier, setSessionTier] = useState(null)
  const [sessionOrg, setSessionOrg] = useState(null)
  const [busy, setBusy] = useState(false)
  const [leftView, setLeftView] = useState('operator')
  const [rightView, setRightView] = useState('execution')
  // Fail closed on a surface switch: if the operator was on the Versions tab
  // and moves to a surface whose contract declares `none`, the tab unmounts,
  // and a tabpanel labelled by a button that no longer exists is a dangling
  // aria reference. Fall back to the tab every surface has.
  useEffect(() => {
    if (!versionsMounted) setRightView((view) => (view === 'versions' ? 'execution' : view))
  }, [versionsMounted])
  const [selectedCatalogTool, setSelectedCatalogTool] = useState(null)
  const [authorSeed, setAuthorSeed] = useState('')
  const [authorSeedSignal, setAuthorSeedSignal] = useState(0)
  const [authorTargetTool, setAuthorTargetTool] = useState(null)
  const [claudeOpen, setClaudeOpen] = useState(false)
  const mcpRegistry = useTenantMcpRegistry({ mock: transportMock, scopeKey: platformSession.generation })
  const [linkServiceOpen, setLinkServiceOpen] = useState(false)
  // The command bar's @ mounts list gains connected registry servers by
  // LABEL, mirroring App.jsx's identical memo.
  const connectedMcpServers = useMemo(
    () => mcpRegistry.servers
      .filter((server) => server.state === 'connected')
      .map((server) => ({ name: server.label, host: server.host })),
    [mcpRegistry.servers],
  )
  const [workspaceBootstrapRequired, setWorkspaceBootstrapRequired] = useState(false)
  const [sessionRetry, setSessionRetry] = useState(0)
  const [sessionError, setSessionError] = useState(null)
  // Slice 13a: the toast is now ONE bus (lib/notifications.js) shared with
  // App.jsx, read through useToastBus.
  const { toast, showToast, onToastDone } = useToastBus()
  const [drawer, setDrawer] = useState(null)
  const jobDetailsRequestRef = useRef(0)
  const closeDetails = useCallback(() => {
    jobDetailsRequestRef.current += 1
    setDrawer(null)
  }, [])
  useEffect(() => () => { jobDetailsRequestRef.current += 1 }, [])
  const [uploadDragActive, setUploadDragActive] = useState(false)
  const [opsOpen, setOpsOpen] = useState(() => !PUBLIC_DEMO && new URLSearchParams(window.location.search).get('ops') === '1')
  const [quotaAt, setQuotaAt] = useState(0)
  const [tourOn, setTourOn] = useState(false)
  const [tourIndex, setTourIndex] = useState(0)
  const [demoTurns, setDemoTurns] = useState([])
  const [focusView, setFocusView] = useState(false)
  const accountSessionObservedRef = useRef(false)
  const tourSeqRef = useRef(0)
  const demoTurnSeqRef = useRef(0)
  const catalogDecisionRef = useRef(null)
  const openedCatalogKeyRef = useRef('')
  const authorPendingRef = useRef(false)
  const scopedDrawingIdRef = useRef(null)
  const activeDrawingIdRef = useRef(null)
  const catalogRunScopeRef = useRef(0)
  const resetJobRef = useRef(() => {})
  const runIntentSessionRef = useRef(null)
  if (!runIntentSessionRef.current) {
    runIntentSessionRef.current = `try-${mintCorrelationId()}`
  }
  const runIntentStateRef = useRef(null)
  const lastConfirmedRunRef = useRef(null)
  if (!runIntentStateRef.current) {
    runIntentStateRef.current = createRunIntentState(runIntentSessionRef.current)
  }
  // W2c: the duplicate-tab claim loop moved INTO useCheckoutController, so both
  // shells run one implementation of the holder protocol. This surface's timing
  // is unchanged — it passes no `bootDrawingId` (the operator stage boots with
  // no drawing until one loads or uploads), so the claim still starts at mount
  // and the reload handoff is still bootstrapped in the authority effect.
  const catalogAdapters = useMemo(() => ({
    onDraftRestored: (text) => setPrompt(text),
    onDraftScopeChanged: () => setPrompt(''),
    previewRoute: matchPrompt,
    commitDecision: (decision) => catalogDecisionRef.current?.(decision),
    dismissDecision: () => {
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    },
    onAuthRequired: () => requireAuth('catalog'),
    openAuthor: (text) => {
      if (!authorPendingRef.current) setAuthorTargetTool(null)
      setAuthorSeed(text || '')
      setAuthorSeedSignal((current) => current + 1)
      setLeftView('author')
    },
    startAgentTurn: async (text, hint, opts) => {
      if (!sessionReadyRef.current) return undefined
      const response = await startTurnRef.current(text, hint, opts)
      setLeftView('operator')
      setPhase('proposal')
      return response
    },
    agentBannerFor: (error) => agentBannerForKind(error, { copy: OPERATOR_AGENT_BANNER_COPY }),
  }), [requireAuth])

  useEffect(() => {
    if (!drawingEvent) return
    setPhase(drawingEvent.event === 'undo' ? 'undone' : drawingEvent.event === 'upload' ? 'ready' : 'complete')
  }, [drawingEvent])

  // P2 wave C-2: the /try?demo=tour walkthrough is its OWN tour surface
  // (review #428 round-1 blocker 3) and reports the same tour funnel as the
  // app tour: started once per activation, step 0 as reached, tour_step
  // context on every organic event while active.
  const tourStartedRef = useRef(false)
  useEffect(() => {
    if (LIVE_TOUR_REQUESTED && platformSession.status === 'active') {
      if (!tourStartedRef.current) {
        tourStartedRef.current = true
        setTourStep(UNIFIED_TOUR_STEPS[0]?.id)
        track('tour.started', tourEntry(window.location, window.navigator))
        track('tour.step_reached', { step_id: UNIFIED_TOUR_STEPS[0]?.id })
      }
      setTourOn(true)
    }
  }, [platformSession.status])

  useEffect(() => {
    if (!drawingError) return
    const { error: cause, context } = drawingError
    if (context?.operation === 'undo') setError('Undo failed. The current drawing version is unchanged.')
    else if (context?.operation === 'redo') setError('Redo failed. The current drawing version is unchanged.')
    // History already owns a visible error and Refresh action in its panel.
    else if (context?.operation !== 'history') setError(humanizeError(cause))
  }, [drawingError])
  const {
    seatIntake,
    seatVersion,
    undo: undoDrawingVersion,
    redo: redoDrawingVersion,
  } = drawing.actions
  const version = drawing.head
  const hasDrawing = Boolean(drawing.shown && drawing.drawingState?.drawing_id)
  const canOperate = sessionReady && hasDrawing
  useEffect(() => {
    closeDetails()
  }, [closeDetails, sessionReady, drawing.drawingState?.drawing_id])
  const sessionTabReason = sessionError ? 'Connection unavailable. Retry the connection below.'
    : sessionAuthRequired ? 'Sign in to open this panel.' : 'Checking your connection. Please wait.'
  const drawingTabReason = !sessionReady ? sessionTabReason : 'Upload a DWG or DXF to open this panel.'
  const { canUndo, canRedo } = drawing
  const panelCount = drawing.shown?.polylines?.length || null
  const selection = useMemo(() => selectEntity(drawing.shown, selectedHandle), [drawing.shown, selectedHandle])
  const sculpture = Number(drawing.previewing?.version ?? version) > 1 && phase !== 'undone'
  const layerCounts = useMemo(() => countEntitiesByLayer(drawing.shown), [drawing.shown])

  useEffect(() => {
    onVisibleLayersChange?.(drawing.visibleLayers)
  }, [drawing.visibleLayers, onVisibleLayersChange])

  useEffect(() => {
    onViewModeChange?.(sculpture ? 'panel-sculpture' : 'flat')
    if (!sculpture) setFocusView(false)
  }, [onViewModeChange, sculpture])

  const toggleLayer = useCallback((layer) => {
    const next = { ...drawing.visibleLayers, [layer]: drawing.visibleLayers[layer] === false }
    drawing.actions.setVisibleLayers(next)
    if (selection?.layer === layer && next[layer] === false) onSelectedHandleChange?.(null)
  }, [drawing.actions, drawing.visibleLayers, onSelectedHandleChange, selection])

  useEffect(() => {
    if (!active) return undefined
    setSessionError(null)
    const requestedDrawingId = MODE_DRAWING_ID || drawingId
    const drawingSource = PROOF_MODE ? 'cat' : PUBLIC_DEMO ? 'rooftop_demo' : requestedDrawingId
    if (drawing.shown && drawing.drawingState?.drawing_id === requestedDrawingId) {
      return undefined
    }
    if (!drawingSource) {
      setWorkspaceBootstrapRequired(false)
      setError(null)
      setPhase('empty')
      if (!isSignedIn()) {
        requireAuth('/api/session')
        return undefined
      }
      // A signed-in user with no drawing yet still needs to learn whether they
      // own a tenant workspace: without this probe the bootstrap-required 403
      // from the identity endpoint never fires on the empty landing, the
      // "Create your Leaf workspace" gate never renders, and their first upload
      // 403s with no path forward (found by the 2026-08-17 staging walk). The
      // probe is drawing-independent: it seats no intake and leaves phase 'empty'.
      let probeLive = true
      // checking() first: the activate guard (createSessionController) only
      // admits a proof from `checking` or `active`, never over a latched gate.
      platformSession.actions.checking()
      getSessionIdentity(false)
        .then((data) => {
          if (!probeLive) return
          setWorkspaceBootstrapRequired(false)
          // A 200 here IS the platform session: the probe proves the verified
          // subject owns a tenant workspace. Without activating, a signed-in
          // visitor who has not uploaded a drawing yet sat at status 'checking'
          // forever, so sessionReady stayed false and the Trust/Jobs tabs
          // rendered permanently disabled against a working API.
          accountSessionObservedRef.current = true
          setSessionTier(data?.tier || null)
          setSessionOrg(data?.org || null)
          platformSession.actions.activate(data)
        })
        .catch((cause) => {
          if (!probeLive) return
          if (cause?.status === 401) { requireAuth('/api/session'); return }
          if (isWorkspaceBootstrapRequired(cause)) { setWorkspaceBootstrapRequired(true); return }
          setSessionError(humanizeError(cause))
          setPhase('failed')
        })
      return () => { probeLive = false }
    }
    let live = true
    platformSession.actions.checking()
    setWorkspaceBootstrapRequired(false)
    setError(null)
    setPhase('loading')
    getSession(PUBLIC_DEMO, drawingSource)
      .then(async (data) => {
        if (!live) return
        // A 200 from /api/session IS the platform session: publish it before
        // the versions read below can report a newer auth failure (App.jsx).
        accountSessionObservedRef.current = true
        platformSession.actions.activate(data)
        if (!PUBLIC_DEMO && platformSession.controller.getSnapshot().status === 'required') return
        // /api/session serves the HEAD intake without its version facts; seat
        // the real head from the versions summary, as App.jsx does. A failed
        // read seats head 1 and never fails a drawing that loaded fine.
        let summary = null
        if (!PUBLIC_DEMO) {
          summary = await getDrawingVersions(false, requestedDrawingId).catch(() => null)
          if (!live) return
        }
        if (PUBLIC_DEMO) mockVersions.seedBase(data.intake)
        seatIntake(data.intake, {
          drawingId: requestedDrawingId,
          drawingState: sessionDrawingState(requestedDrawingId, summary),
          apply: true,
        })
        setTenantId(data.tenant || 'try-surface')
        setGuestDrawing(null)
        setSessionTier(data.tier || null)
        setSessionOrg(data.org || null)
        setPhase('ready')
      })
      .catch((cause) => {
        if (!live) return
        if (cause?.status === 401) {
          requireAuth('/api/session')
          setError(null)
          setPhase('signed-out')
          return
        }
        if (isWorkspaceBootstrapRequired(cause)) {
          setWorkspaceBootstrapRequired(true)
          setError(null)
          setPhase('failed')
          return
        }
        setSessionError(humanizeError(cause))
        setPhase('failed')
      })
    return () => { live = false }
    // `platformSession.recoveries` is the bounded re-entry: the controller
    // re-opens `checking` at most MAX_TOKEN_RECOVERIES times, and only when a
    // token appears that is not the one the refusal latched on. That bump is
    // what re-runs getSession after a post-callback 401 — nothing else in this
    // dep list changes when localStorage gains a token.
  }, [active, drawing.drawingState?.drawing_id, drawing.head, drawing.shown, drawingId, platformSession.actions, platformSession.recoveries, requireAuth, seatIntake, sessionRetry])

  // showToast comes from useToastBus() above (slice 13a).
  // The toast keeps this callback while the current undo eligibility changes.
  const undoActionRef = useRef(null)
  const onUndo = useCallback(() => undoActionRef.current?.(), [])

  const onCompleteVersion = useCallback(async (newVersion, envelope) => {
    const scopeAtStart = activeDrawingIdRef.current
    const drawingId = newVersion?.drawing_id || scopeAtStart || 'cat-panels'
    if (scopeAtStart && drawingId !== scopeAtStart) return
    try {
      if (PUBLIC_DEMO) {
        if (!mockVersions.isSeeded() && drawing.shown) mockVersions.seedBase(drawing.shown)
        mockVersions.applyDelete(envelope?.result?.removed)
      }
      if (envelope?.result?.new_version_readable === false) {
        if (activeDrawingIdRef.current !== scopeAtStart) return
        drawing.actions.recordCommittedUnreadableHead(newVersion)
        showToast({ text: `Version ${newVersion?.version || 'created'} created`, action: { label: 'Undo', undo: true, onClick: onUndo } })
        return
      }
      const view = await getDrawingIntake(PUBLIC_DEMO, drawingId, 'head')
      if (activeDrawingIdRef.current !== scopeAtStart) return
      seatVersion(view, { drawingId, source: 'job', event: 'complete' })
      showToast({ text: `Version ${newVersion?.version || 'created'} created`, action: { label: 'Undo', undo: true, onClick: onUndo } })
    } catch {
      if (activeDrawingIdRef.current !== scopeAtStart) return
      drawing.actions.markRefreshFailure({ drawing_id: drawingId, version: newVersion?.version })
      showToast({ text: `Version ${newVersion?.version || 'created'} created`, action: { label: 'Undo', undo: true, onClick: onUndo } })
    }
  }, [drawing.actions, drawing.shown, onUndo, seatVersion, showToast])

  const onJobNotice = useCallback(({ text }) => {
    showToast({ text, action: { label: 'View', onClick: () => setRightView('execution') } })
  }, [showToast])

  const onUploadReady = useCallback(async ({ receipt, view }) => {
    const previousDrawingId = activeDrawingIdRef.current
    if (previousDrawingId && previousDrawingId !== receipt.drawing_id) {
      activeDrawingIdRef.current = receipt.drawing_id
      catalogRunScopeRef.current += 1
      setPrompt('')
      setSelectedCatalogTool(null)
      setLinkedJobId(null)
      setBusy(false)
      resetJobRef.current({ clearPointer: true })
      lastConfirmedRunRef.current = null
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
      clearConverse()
      resetCached()
    }
    seatVersion(view, { drawingId: receipt.drawing_id, source: 'upload', event: 'upload' })
    onDrawingReady?.(receipt)
    setTenantId(receipt.tenant_id || tenantId)
    setGuestDrawing(receipt.tenant_kind === 'guest' ? {
      drawingId: receipt.drawing_id,
      retentionExpiresAt: receipt.retention_expires_at || null,
    } : null)
    setPhase('ready')
    setError(null)
    // An upload receipt is not an /api/session proof: under the activate
    // guard it can refresh an already-live session's fields but can never
    // clear a latched gate - that takes a re-verified session 200.
    if (receipt.tenant_kind === 'account') platformSession.actions.activate(receipt)
    showToast({ text: `Drawing ready, ${view?.intake?.dwg || receipt.drawing_id}`, action: { label: 'View', onClick: () => setRightView('view') } })
  }, [clearConverse, onDrawingReady, platformSession.actions, resetCached, seatVersion, showToast, tenantId])

  const drawingUpload = useDrawingUploadController({ onReady: onUploadReady })

  useEffect(() => {
    // Preserve the public policy request during the initial signed-out boot,
    // but invalidate an account upload if an active session expires mid-flight.
    if (!sessionAuthRequired || !accountSessionObservedRef.current) return
    accountSessionObservedRef.current = false
    drawingUpload.actions.cancel()
  }, [drawingUpload.actions, sessionAuthRequired])

  const {
    jobs,
    currentJob,
    currentJobId,
    inflight,
    reattaching,
    running: jobRunning,
    result: jobResult,
    error: jobError,
    status: jobStatus,
    progress: jobProgress,
    elapsedMs: jobElapsedMs,
    runJob: runTrackedJob,
    attachJob: attachTrackedJob,
    detachJob,
    reset: resetJob,
    adoptEnvelope,
    refreshJobs,
  } = useJobController({
    mock: transportMock,
    onCompleteVersion,
    onNotice: onJobNotice,
    onAuthRequired: (required) => { if (required) requireAuth('jobs') },
    formatError: (cause) => humanizeError(cause),
  })
  resetJobRef.current = resetJob

  // Slice 11a: the same builds poll App.jsx runs (GET /api/builds, mock mode
  // makes no request), wired here so the stage's job rail stops being an
  // undeclared divergence from the console's (productSurfaces.js `builds.card`
  // says 'job-rail' on every surface this contract declares; the stage was
  // silently mounting the rail with no `builds` prop at all).
  const buildQueue = useBuildQueue({ mock: transportMock, scopeKey: platformSession.generation })

  // Turn-authority provider for the author panel's stage POST: the server
  // fail-closes (409 stage_authority_invalid) without X-Authority-Session-Id/
  // -Turn-Id naming an ACTIVE turn owned by this subject, so every submission
  // mints its own turn from the converse session right before staging. The
  // response's own session_id is authoritative; the state-fed sessionId can
  // lag a render.
  const authorAuthorityProvider = useCallback(async (description, { allowSecretOnce = false } = {}) => {
    let response
    try {
      // `allowSecretOnce` must reach this mint too: it starts a converse turn
      // on the SAME guarded transport, so an AuthorPanel "Send anyway"
      // re-stage with credential-shaped text would otherwise have its
      // authority mint refused here.
      response = await startTurnRef.current(description, { source: 'author_panel', purpose: 'stage_authority' }, { allowSecretOnce, requireImmediateTurn: true })
    } catch (error) {
      // The signed-out demo has no conversation to start, and the controller
      // names that limit. A conversation busy with another turn starts nothing
      // either, and the controller says to wait for that turn. Every other
      // failure is the drafter's to see, so it is thrown on unchanged.
      if (PUBLIC_DEMO) return null
      // A failure whose fields cannot be read is not a busy conversation, and
      // it is still the failure the drafter must see: nothing raised while
      // classifying it may take its place.
      let busy = false
      try { busy = classifyAgentError(error) === 'busy' } catch { /* unreadable: the original failure stands */ }
      if (busy) return null
      throw error
    }
    const mintedSession = response?.session_id
    if (!mintedSession || !response?.turn_id) return null
    return { sessionId: mintedSession, turnId: response.turn_id }
  }, [])

  const authorStage = useAuthorStageController({
    mock: PUBLIC_DEMO,
    enabled: sessionReady,
    authorityProvider: authorAuthorityProvider,
  })
  authorPendingRef.current = !!authorStage.pointer

  useEffect(() => {
    const pending = authorStage.pointer
    if (!pending || !sessionReady) return
    setAuthorTargetTool(pending.target_tool_name || null)
    setAuthorSeed(pending.description || '')
    setAuthorSeedSignal((current) => current + 1)
    setLeftView('author')
  }, [authorStage.pointer?.idempotency_key, sessionReady])

  useEffect(() => {
    onResultOverlayChange?.(drawing.overlayStale ? null : (jobResult?.overlay || null))
  }, [drawing.overlayStale, jobResult, onResultOverlayChange])
  const visibleJobCount = useMemo(() => {
    if (!currentJob) return jobs.length
    return jobs.some((job) => job.job_id === currentJob.job_id) ? jobs.length : jobs.length + 1
  }, [currentJob, jobs])
  const platform = usePlatformTrustController({
    mock: transportMock,
    quotaResult: jobResult,
    quotaAt,
    onAuthRequired: (required, sources) => {
      if (required) requireAuth(`platform:${(sources || []).join(',') || 'unknown'}`)
    },
  })
  useEffect(() => {
    const quota = jobResult?.ok === false && (
      jobResult.quota_kind === 'daily_runs' || jobResult.error?.error_code === 'quota_exceeded'
    )
    setQuotaAt(quota ? Date.now() : 0)
  }, [jobResult])
  const writeEntitled = platform.isEntitled('run_write')
  const checkout = useCheckoutController({
    mock: transportMock,
    // Scope-reset contract (ACCEPTANCE, binding): a tenant switch voids the
    // drawing identity, and the checkout scope goes with it — the version
    // chain does NOT reset, so reading `drawingState` alone would keep
    // addressing the previous tenant's drawing with its capability.
    drawingId: checkoutScopeDrawingId({
      identityDrawingId: MODE_DRAWING_ID || drawingId,
      drawingState: drawing.drawingState,
    }),
    holder: checkoutHolder,
    deferForAuthCallback: isAuthRedirectCallback(),
    onHolderRemint: setCheckoutHolder,
  })
  // Previewing an older version is a READ-ONLY view: the stage and the version
  // panel show v{n} while the head sits elsewhere, so a write tool would commit
  // against a drawing the operator is not looking at. /app's VersionHistory has
  // always locked writes during preview; /try's port carried the preview NOTE
  // and the active-row highlight but not the lock, so the acceptance driver had
  // to drop its read-only assertion (PR #409).
  // `previewing` is non-null only for a NON-head version — previewVersion()
  // clears it on its `isHead` branch (useDrawingVersionController.js) — so
  // "Back to head" is what releases this lock.
  const previewLocked = drawing.previewing != null
  const writeLocked = checkout.writeLocked || drawing.mutationsBlocked || previewLocked
  // Why writes are paused, in the surface's own voice. Ordered most- to
  // least-specific; preview sits last because it is the one the operator can
  // clear themselves, and an unreadable head or another session's checkout is
  // the more actionable thing to say when both are true.
  const writeLockNote = !writeLocked
    ? null
    : drawing.mutationsBlocked
      ? 'the committed drawing head is unreadable; editing is locked until it is readable or you recover a historical version.'
      : checkout.lockedByOther?.holder
        ? `Editing is locked by ${describeLockHolder(checkout.lockedByOther.holder, checkoutHolder)}; this write tool is paused.`
        : previewLocked
          ? `you are viewing v${drawing.previewing.version} read-only. Choose “Back to head” in Version history to edit again.`
          : 'editing is paused while Leaf checks the drawing lock.'
  const takeCheckout = useCallback((...args) => {
    if (!sessionReady) return undefined
    return checkout.actions.take(...args)
  }, [checkout.actions, sessionReady])
  const releaseCheckout = useCallback((...args) => {
    if (!sessionReady) return undefined
    return checkout.actions.release(...args)
  }, [checkout.actions, sessionReady])
  const signInWithCheckoutRelease = useCallback(async () => {
    if (checkout.actions.getCapability()) await checkout.actions.release()
    await login()
  }, [checkout.actions])
  const workspace = useWorkspaceController({ mock: transportMock, services: workspaceServices })
  useEffect(() => { closeDetails() }, [closeDetails, workspace.openProjectId])
  // Scope-reset contract (docs/convergence/ACCEPTANCE.md, binding): document
  // identity persists across interactions, so it must NOT survive a project
  // switch or close — no drawing from the previous project's scope may still
  // be addressed under the next one. Opening the FIRST project of a session
  // is not a switch and keeps the boot seed.
  useDrawingScopeReset(workspace.openProjectId)
  // Live sessions echo the verified subject's org — persist it (leaf.org_id)
  // so a fresh browser lists its projects instead of the create-org bootstrap.
  useSessionOrgAdoption(sessionOrg, workspace.adoptOrgId)
  useLayoutEffect(() => {
    bindConverseProject(workspace.openProjectId || null)
  }, [bindConverseProject, workspace.openProjectId])
  const currentProjectName = selectCurrentProjectName(workspace)
  const activeDrawingId = drawing.drawingState?.drawing_id || null
  // The ONE workspace-project derivation this cast renders (F-9), shared with
  // /app: the header chip, the continuity rail, the surface cards, and the left
  // rail's foot all read THIS instead of each phrasing the state themselves.
  const workspaceProjectState = useMemo(() => deriveWorkspaceProjectState({
    openProjectId: workspace.openProjectId,
    projectName: currentProjectName,
    drawingName: activeDrawingId,
    orgId: workspace.orgId,
    projectsUnavailable: workspace.projectsError,
    mock: transportMock,
    drawingAttachable: activeDrawingId ? isAccountUploadDrawingId(activeDrawingId) : true,
  }), [workspace.openProjectId, workspace.orgId, workspace.projectsError, currentProjectName, activeDrawingId, transportMock])
  const catalogRunContext = useMemo(() => createCatalogRunContext({
    tenantId,
    orgId: workspace.orgId,
    projectId: workspace.openProjectId || null,
    workspace: workspace.workspace,
    selectedVersionId: workspace.canonicalVersionId,
    drawingState: drawing.drawingState,
    fallbackDrawingId: activeDrawingId,
  }), [activeDrawingId, drawing.drawingState, tenantId, workspace.canonicalVersionId, workspace.openProjectId, workspace.orgId, workspace.workspace])

  // A loaded canonical project can converse before it owns a drawing. This
  // admission does not authorize drawing tools or create a conversation store.
  const project = workspace.workspace?.project
  const projectConversationScope = !transportMock && isSignedIn()
    && platform.isEntitled('converse') && workspace.openProjectId && workspace.orgId
    && !workspace.workspaceLoading && !workspace.workspaceError
    && (project?.project_id || project?.id) === workspace.openProjectId
    && project?.org_id === workspace.orgId
      ? `${workspace.orgId}:${workspace.openProjectId}` : null
  const isProjectConversation = useCallback((text) => Boolean(projectConversationScope)
    && !!text.trim() && !text.trim().startsWith('/'), [projectConversationScope])

  const catalog = useCatalogController({
    services: catalogServices,
    adapters: catalogAdapters,
    context: {
      mock: transportMock,
      entitlements: null,
      running: busy || jobRunning,
      agentDisabled: transportMock || !platform.isEntitled('converse'),
    },
  })
  // A build the transcript's AuthoringCard watched publish refreshes the
  // catalog once, so the "/" picker lists the new tool without a page reload.
  useCatalogPublicationRefresh(catalog.controller.consumeCatalogPublication, catalog.actions.refreshCatalog)

  const composerProjectScopeRef = useRef(null)
  const standaloneCatalogDrawingId = workspace.openProjectId || !(MODE_DRAWING_ID || drawingId)
    ? null : catalogRunContext?.drawingId ?? null
  const standaloneCatalogDrawingVersion = standaloneCatalogDrawingId
    ? catalogRunContext.drawingVersion : null
  useLayoutEffect(() => {
    const projectScope = `${workspace.orgId || ''}:${workspace.openProjectId || ''}`
    const projectChanged = composerProjectScopeRef.current !== null && composerProjectScopeRef.current !== projectScope
    composerProjectScopeRef.current = projectScope
    catalog.controller.setContext({
      projectId: workspace.openProjectId || null,
      drawingId: standaloneCatalogDrawingId,
      drawingVersion: standaloneCatalogDrawingVersion,
      projectConversationScope,
      surfaceFamilyIds: PRODUCT_SURFACES.find(surface => surface.id === activeSurface)?.familyIds ?? null,
    })
    if (projectChanged) {
      catalog.actions.setPrompt('')
      setPrompt('')
    }
  }, [activeSurface, catalog.actions, catalog.controller, projectConversationScope, standaloneCatalogDrawingId,
    standaloneCatalogDrawingVersion, workspace.openProjectId, workspace.orgId])

  useLayoutEffect(() => {
    if (!activeDrawingId) return
    const previousDrawingId = scopedDrawingIdRef.current
    scopedDrawingIdRef.current = activeDrawingId
    activeDrawingIdRef.current = activeDrawingId
    if (!previousDrawingId || previousDrawingId === activeDrawingId) return

    catalogRunScopeRef.current += 1
    setPrompt('')
    setSelectedCatalogTool(null)
    setLinkedJobId(null)
    setBusy(false)
    resetJob({ clearPointer: true })
    lastConfirmedRunRef.current = null
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    catalog.actions.dismissRoute()
    setSelectedCatalogTool(null)
    clearConverse()
    resetCached()
  }, [activeDrawingId, catalog.actions, clearConverse, resetCached, resetJob])

  useEffect(() => {
    if (!sessionAuthRequired) return
    setLeftView('operator')
    setRightView('execution')
    setError(null)
    setPhase('signed-out')
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    catalog.actions.dismissRoute()
    clearConverse()
    resetCached()
  }, [catalog.actions, clearConverse, resetCached, sessionAuthRequired])
  useEffect(() => subscribeBeforeLogout(() => {
    setTenantId('try-surface')
    setSessionTier(null)
    setSessionOrg(null)
    setClaudeOpen(false)
    closeDetails()
    if (PUBLIC_DEMO) return
    drawing.actions.reset()
    setLeftView('operator')
    setRightView('execution')
    setError(null)
    setPhase('signed-out')
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    catalog.actions.dismissRoute()
    clearConverse()
    resetCached()
    onResultOverlayChange?.(null)
    onSelectedHandleChange?.(null)
  }), [catalog.actions, clearConverse, closeDetails, drawing.actions, onResultOverlayChange, onSelectedHandleChange, resetCached])
  const {
    tools,
    toolsError,
    catalog: capabilityCatalog,
    catalogError,
    openFamilies,
    route,
    routing,
    routeError,
    agentBanner,
    // Slice 8a round 3: the credential refusal the TRANSPORT raised (the
    // nl-prompt client and the messages client), caught by the controller. This bar
    // has no guard of its own by design — a per-composer guard is what left
    // this surface open through two review rounds — so what it renders is the
    // decision that was actually enforced on the wire.
    secretRefusal,
  } = catalog.state
  useEffect(() => {
    if (capabilityCatalog.families.length === 0) return
    const catalogKey = `${capabilityCatalog.source || 'unknown'}:${capabilityCatalog.families.map((family) => family.family_id).join(',')}`
    if (openedCatalogKeyRef.current === catalogKey) return
    openedCatalogKeyRef.current = catalogKey
    for (const family of capabilityCatalog.families) {
      catalog.actions.setFamilyOpen(family.family_id, true)
    }
  }, [capabilityCatalog.families, catalog.actions])
  const armCatalogDecision = useCallback((decision) => {
    if (decision?.lane !== 'run') return decision
    const refreshedTool = decision.refreshedTool?.name === decision.tool
      ? decision.refreshedTool
      : null
    const tool = refreshedTool || tools.find((candidate) => candidate.name === decision.tool)
    if (!tool) return decision
    if ((tool.capabilities || []).includes('drawing.write') && writeLocked) {
      setError(drawing.mutationsBlocked
        ? 'Editing is locked until the committed drawing head becomes readable or you recover a historical version.'
        : checkout.lockedByOther?.holder
        ? `Editing is locked by ${describeLockHolder(checkout.lockedByOther.holder, checkoutHolder)}. Read tools still run.`
        : previewLocked
        ? `Editing is paused while you view v${drawing.previewing.version} read-only. Choose “Back to head” in Version history to edit again. Read tools still run.`
        : 'Editing is paused while Leaf checks the drawing lock. Read tools still run.')
      return undefined
    }
    const context = catalogRunContext
    if (!context) {
      setError('This project needs a canonical drawing version before a tool can run.')
      return undefined
    }
    const id = mintCorrelationId()
    const effectiveParams = prepareCatalogRunParams(tool, decision.params, context, {}, { complete: decision.paramsComplete === true })
    const staged = stageRunIntent(runIntentStateRef.current, {
      intentId: `try-intent-${id}`,
      toolName: tool.name,
      params: effectiveParams,
      context,
      toolSnapshot: createCatalogToolSnapshot(tool),
    })
    runIntentStateRef.current = staged.state
    const { refreshedTool: _refreshedTool, ...publicDecision } = decision
    return { ...publicDecision, params: staged.intent.params, runIntent: staged.intent }
  }, [catalogRunContext, checkout.lockedByOther, drawing.mutationsBlocked, drawing.previewing, previewLocked, tools, writeLocked])
  catalogDecisionRef.current = armCatalogDecision

  const requestCatalogRun = useCallback((tool, params, { complete = false } = {}) => {
    if (!canOperate) return
    setSelectedCatalogTool(tool)
    setLeftView('catalog')
    catalog.actions.commitDecision({
      lane: 'run',
      tool: tool.name,
      params,
      paramsComplete: complete === true,
      confidence: 1,
      rationale: 'Catalog selection. Confirm the exact tool and parameters before it runs.',
      alternatives: [],
      // P2: provenance excludes this arm from route.outcome (catalog is not
      // the prompt funnel) and attributes run.confirm_shown honestly.
      source: 'catalog',
    })
  }, [canOperate, catalog.actions])

  const runCatalogTool = useCallback(async (intent, tool, params) => {
    if (!canOperate || !tool || busy || jobRunning) {
      catalog.actions.dismissRoute()
      return
    }
    if ((tool.capabilities || []).includes('drawing.write') && writeLocked) {
      setError(drawing.mutationsBlocked
        ? 'Editing is locked until the committed drawing head becomes readable or you recover a historical version. The write did not run.'
        : checkout.lockedByOther?.holder
        ? `Editing is locked by ${describeLockHolder(checkout.lockedByOther.holder, checkoutHolder)}. The write did not run.`
        : previewLocked
        ? `Editing is paused while you view v${drawing.previewing.version} read-only. Choose “Back to head” in Version history to edit again. The write did not run.`
        : 'Editing is paused while Leaf checks the drawing lock. The write did not run.')
      catalog.actions.dismissRoute()
      return
    }
    const confirmed = confirmRunIntent(runIntentStateRef.current, {
      intentId: intent?.intentId,
      sessionId: intent?.sessionId,
      toolName: tool.name,
      params,
      context: catalogRunContext,
      toolSnapshot: createCatalogToolSnapshot(tool),
    })
    runIntentStateRef.current = confirmed.state
    if (!confirmed.ok) {
      setError('That run confirmation is no longer valid. Review the tool again.')
      catalog.actions.dismissRoute()
      return
    }
    lastConfirmedRunRef.current = {
      tool,
      params: { ...confirmed.execution.params },
    }
    setSelectedCatalogTool(tool)
    const runScope = ++catalogRunScopeRef.current
    const runDrawingId = confirmed.execution.context.drawingArtifactId
      || confirmed.execution.context.drawingId
    setBusy(true)
    setError(null)
    setPhase('running')
    setRightView('jobs')
    const envelope = await runTrackedJob({
      toolName: tool.name,
      execute: ({ onSubmit, onStatus }) => PUBLIC_DEMO
        ? runTool(true, tool, confirmed.execution.params, drawing.shown, confirmed.execution.context.drawingId)
        : runToolAsync(
          tool,
          confirmed.execution.params,
          confirmed.execution.context.drawingId,
          {
          orgId: confirmed.execution.context.orgId || undefined,
          projectId: confirmed.execution.context.projectId || undefined,
          idempotencyKey: confirmed.execution.intentId,
          catalogDigest: confirmed.execution.toolSnapshot.catalogDigest || undefined,
          dwgVersion: confirmed.execution.context.drawingVersion ?? undefined,
          checkoutCapability: checkout.actions.getCapability() || undefined,
          onSubmit,
          onStatus,
          },
        ),
    })
    if (
      catalogRunScopeRef.current !== runScope ||
      activeDrawingIdRef.current !== runDrawingId
    ) return
    if (!PUBLIC_DEMO) await workspace.rehydrate()
    if (envelope?.ok) setPhase(envelope.result?.new_version ? 'complete' : 'tool-complete')
    else if (envelope) {
      setPhase('failed')
      setError(null)
    } else {
      setPhase('failed')
      setError('The catalog run did not produce a readable result.')
    }
    setBusy(false)
    catalog.actions.dismissRoute()
    if (!PUBLIC_DEMO) checkout.actions.refresh()
  }, [busy, canOperate, catalog.actions, catalogRunContext, checkout.actions, checkout.lockedByOther, drawing.mutationsBlocked, drawing.previewing, drawing.shown, jobRunning, previewLocked, runTrackedJob, workspace, writeLocked])

  // Restore and unreadable-head recovery share the existing service and
  // VersionList confirmation UI. Guard the effect synchronously as well as
  // the list's pending state so rapid confirmations cannot submit twice.
  // A rejected restore THROWS so the primitive can render the failure on the
  // row the operator pressed.
  const restorePendingRef = useRef(null)
  const recoverHistoricalVersion = useCallback(async (versionToRecover) => {
    // Duplicate confirmations must await the same operation so VersionList
    // cannot clear its pending controls before the request finishes.
    // finally clears the reference on settle, so a failed attempt can be retried
    // and the next confirmation never re-throws a stale rejection.
    if (restorePendingRef.current) return restorePendingRef.current
    const drawingId = drawing.drawingState?.drawing_id
    const currentHead = Number(drawing.head)
    const target = Number(versionToRecover)
    if (
      !sessionReady || drawingId == null ||
      drawing.unreadableHead?.pending ||
      !Number.isFinite(target) || target === currentHead
    ) return
    restorePendingRef.current = (async () => {
      try {
        // In PUBLIC_DEMO, restore uses the local mock exactly like recovery
        // and never issues a server request; refuse any non-mock transport.
        if (PUBLIC_DEMO && transportMock !== true) {
          throw new Error('Guest sandbox restore requires the local mock.')
        }
        const result = await restoreDrawingVersion(
          transportMock,
          drawingId,
          target,
          checkout.actions.getCapability() || undefined,
        )
        await drawing.actions.recordRestore(result)
        await drawing.actions.loadHistory()
      } catch (cause) {
        throw new Error(humanizeError(cause))
      } finally {
        restorePendingRef.current = null
      }
    })()
    return restorePendingRef.current
  }, [checkout.actions, drawing.actions, drawing.drawingState?.drawing_id, drawing.head, drawing.unreadableHead, sessionReady, transportMock])

  const retryCatalogRun = useCallback(() => {
    const last = lastConfirmedRunRef.current
    if (!last || busy || jobRunning) return
    requestCatalogRun(last.tool, { ...last.params }, { complete: true })
  }, [busy, jobRunning, requestCatalogRun])

  const openWorkspaceProject = useCallback(async (projectId, revision = null) => {
    if (!sessionReady) return null
    const opened = await workspace.openProject(projectId, revision)
    if (!opened) return null
    if (!revision) workspace.selectCanonicalVersion(opened.drawing_versions?.[0]?.version_id || null)
    setLeftView('workspace')
    return opened
  }, [sessionReady, workspace])

  const createWorkspaceOrg = useCallback(async (name) => {
    if ((!sessionReady && !workspaceBootstrapRequired) || name == null) return
    const org = await workspace.createOrg(name)
    if (org) {
      // The unbound reads before this org existed left a 403 grant state
      // ("access restricted") and a network banner behind; clear and re-read.
      setSessionError(null)
      setError(null)
      platform.actions.refreshAll()
    }
    if (org && workspaceBootstrapRequired) {
      setWorkspaceBootstrapRequired(false)
      setSessionRetry((current) => current + 1)
    }
    return org
  }, [sessionReady, workspace, workspaceBootstrapRequired, platform.actions])

  const createWorkspaceProject = useCallback(async (name) => {
    if (!sessionReady) return
    if (name == null || !name.trim()) return
    const project = await workspace.createProject(name, { requireCreated: true })
    if (project) setLeftView('workspace')
    return project
  }, [sessionReady, workspace])

  // A deleted project cannot be rehydrated: drop the open workspace and leave
  // the Project tab rather than let the rail render a project the server no
  // longer has. The delete receipt outlives the panel here, because the panel
  // it would have been rendered in is unmounting with the project.
  const forgetDeletedProject = useCallback((projectId, receiptId) => {
    bindConverseProject(null)
    workspace.closeProject()
    setLeftView('operator')
    showToast({ text: receiptId ? `Project deleted. Receipt ${receiptId}` : 'Project deleted.' })
  }, [bindConverseProject, showToast, workspace])

  const authorTool = useCallback((description, targetToolName = null, opts = {}) => {
    if (!sessionReady) return undefined
    // `opts.allowSecretOnce` is the AuthorPanel "Send anyway" authorisation,
    // forwarded as a parameter of this one staging call.
    return authorStage.stage(description, targetToolName, opts)
  }, [authorStage.stage, sessionReady])

  const reviseAuthoredTool = useCallback((tool) => {
    if (!canOperate || !tool?.name || authorStage.pointer) return
    setAuthorTargetTool(tool.name)
    setAuthorSeed('')
    setAuthorSeedSignal((current) => current + 1)
    setLeftView('author')
  }, [authorStage.pointer, canOperate])

  const cancelAuthorRevision = useCallback(() => {
    if (authorStage.pointer) return
    setAuthorTargetTool(null)
    setAuthorSeed('')
    setAuthorSeedSignal((current) => current + 1)
  }, [authorStage.pointer])

  const publishAuthoredTool = useCallback(async (staged) => {
    if (!sessionReady) return undefined
    const published = await publishStagedAuthor(PUBLIC_DEMO, staged)
    const tool = published.tool || staged.tool
    if (published.published) {
      catalog.actions.upsertTool(tool)
      await catalog.actions.loadCatalog()
      const message = `Tool published, ${tool.name}`
      showToast({ text: message, action: { label: 'View', onClick: () => setLeftView('author') } })
      authorStage.completePublication()
    }
    return { ...published, tool }
  }, [authorStage.completePublication, catalog.actions, sessionReady, showToast])

  const useAuthoredTool = useCallback(async (tool) => {
    if (!sessionReady || !tool) return
    const refreshedTools = await catalog.actions.loadTools()
    let runnableTool
    try {
      runnableTool = resolvePublishedCatalogTool(tool, refreshedTools)
    } catch (cause) {
      setError(cause?.message || 'The published tool is not ready to run yet.')
      return
    }
    setSelectedCatalogTool(runnableTool)
    catalog.actions.commitDecision({
      lane: 'run',
      tool: runnableTool.name,
      params: {},
      confidence: 0.99,
      rationale: `Authored just now. Confirm to run ${runnableTool.name}.`,
      alternatives: [],
      refreshedTool: runnableTool,
      // P2: provenance (see requestCatalogRun above); 'authored' is in the
      // run.confirm_shown source vocabulary already.
      source: 'authored',
    })
  }, [catalog.actions, sessionReady])

  const onJobLinked = useCallback((nextJobId) => {
    if (!nextJobId) return
    setLinkedJobId(nextJobId)
    setPhase('running')
    setError(null)
  }, [])

  const attachJob = useCallback(async (nextJobId, toolName) => {
    if (!sessionReady || !nextJobId) return
    onJobLinked(nextJobId)
    const envelope = await attachTrackedJob(nextJobId, {
      toolName: toolName || 'Tool',
      persist: true,
    })
    // S23 agent checkpoints, the same keyed notice /app raises: an agent
    // turn's job that committed a version offers Undo in one place.
    if (envelope?.ok && envelope.result?.new_version) {
      showToast({
        key: 'agent-checkpoint',
        text: 'Checkpoint saved',
        action: { label: 'Undo', undo: true, onClick: onUndo },
      })
    }
    if (envelope && !envelope.ok) {
      setPhase('failed')
      setError(null)
    } else if (!envelope) {
      setPhase('failed')
      setError('The request did not produce a readable drawing version. Try again.')
    }
    await workspace.rehydrate()
    checkout.actions.refresh()
  }, [attachTrackedJob, checkout.actions, onJobLinked, onUndo, sessionReady, showToast, workspace])

  const openResultDetails = useCallback((envelope = jobResult) => {
    if (!envelope) return
    jobDetailsRequestRef.current += 1
    const cost = envelope.cost?.usd_est
    setDrawer({
      title: 'Run details',
      rows: [
        `tool ${envelope.tool || 'unknown'}`,
        `version ${envelope.version || 'unknown'}`,
        `timing ${envelope.timing_ms ?? 'unknown'} ms`,
        `cost ${Number(cost) > 0 ? `$${Number(cost).toFixed(4)}` : 'no cloud cost'}`,
        `degraded ${envelope.degraded_mode ? 'yes, local fallback' : 'no'}`,
        ...(envelope.error ? [
          humanizeError(envelope.error),
          `retryable ${envelope.error.retryable ? 'yes' : 'no'}`,
        ] : []),
      ],
      foot: 'This receipt belongs to one immutable tool run.',
    })
  }, [jobResult])

  const inspectHistoricalJob = useCallback(async (job) => {
    if (!sessionReady || !job?.job_id) return
    const request = ++jobDetailsRequestRef.current
    setDrawer({ title: 'Job details', rows: ['Loading job details.'] })
    try {
      const record = await getJob(job.job_id)
      if (request !== jobDetailsRequestRef.current) return
      const envelope = recordToEnvelope(record)
      setDrawer({
        title: 'Job details',
        rows: [
          `tool ${envelope.tool || job.tool || 'unknown'}`,
          `status ${record.status || 'unknown'}`,
          `timing ${envelope.timing_ms ?? 'unknown'} ms`,
        ],
        action: {
          label: 'Show in result pane',
          onClick: () => {
            adoptEnvelope(envelope, { jobId: job.job_id, toolName: envelope.tool || job.tool })
            setRightView('execution')
            closeDetails()
          },
        },
        foot: 'Selecting details does not rerun the tool.',
      })
    } catch (cause) {
      if (request !== jobDetailsRequestRef.current) return
      setDrawer({
        title: 'Job details',
        rows: [humanizeError(cause)],
        action: { label: 'Retry', onClick: () => inspectHistoricalJob(job) },
      })
    }
  }, [adoptEnvelope, closeDetails, sessionReady])

  // S27: Escape on /try goes through the one owner stack. The details drawer
  // and the ops drawer own their own Escape (DetailsDrawer, OpsDrawer); this
  // shell owns the two rungs below them, and the stack's layer order replaces
  // the selector checks each listener used to make for what sat above it.
  // Proposal layer: dismiss the route proposal and hand the caret back to the bar.
  const dismissProposalOnEscape = useCallback(() => {
    catalog.actions.dismissRoute()
    // #1932: dismissing the proposal also clears the ?tool= key, so a second Escape leaves the scene.
    setSelectedCatalogTool(null)
    requestAnimationFrame(() => document.querySelector('.tc-bar-input')?.focus())
  }, [catalog.actions])
  useEscapeOwner('proposal', active && !!route, dismissProposalOnEscape, { layer: 'proposal' })

  // Run layer: Escape detaches from the running job without the page-close
  // beacon (the job keeps running in Jobs). When the running job belongs to
  // an active assistant turn, ConversePanel's stopOwner owns Escape instead.
  const activeTurnForCurrentJob = useActiveTurnForJob(currentJob?.job_id)
  const onTurnStopped = useCallback(({ stoppedJobIds: ids } = {}) => {
    if (!ids?.length) return
    if ((currentJob?.job_id && ids.includes(currentJob.job_id)) || (linkedJobId && ids.includes(linkedJobId))) {
      detachJob()
      setPhase((prev) => (prev === 'running' ? 'ready' : prev))
    } else {
      refreshJobs()
    }
    buildQueue.resume()
  }, [buildQueue.resume, currentJob?.job_id, detachJob, linkedJobId, refreshJobs])
  const detachOnEscape = useCallback(() => {
    if (!jobRunning) return undefined
    const toolName = currentJob?.tool || selectedCatalogTool?.name || 'job'
    detachJob()
    showToast({ text: `Detached from ${toolName}. The job keeps running in Jobs.` })
    return undefined
  }, [currentJob?.tool, detachJob, jobRunning, selectedCatalogTool?.name, showToast])
  useEscapeOwner('detach', active && jobRunning && !activeTurnForCurrentJob, detachOnEscape, { layer: 'run' })

  const changePrompt = useCallback((value) => {
    setPrompt(value)
    catalog.actions.setPrompt(value)
  }, [catalog.actions])

  // `allowSecretOnce` is the "Send anyway" authorisation for THIS dispatch and
  // nothing stores it, so the precondition short-circuit on the next line —
  // the very short-circuit that stranded round 2's latch above the controller
  // — now simply drops the authorisation with the call.
  const dispatchRequest = useCallback(async (override, { allowSecretOnce = false } = {}) => {
    const text = (typeof override === 'string' ? override : prompt).trim()
    const reason = stageRunDisabledReason({ sessionActive: platformSession.status === 'active', hasDrawing, projectConversation: isProjectConversation(text), busy, jobRunning, routing, loading: phase === 'loading' })
    if (reason) { setError(reason); return }
    if (!text) return
    setError(null)
    setPhase('starting')
    if (text.startsWith('/')) setLeftView('catalog')
    const decision = await catalog.actions.dispatch(text, { allowSecretOnce })
    // `catalog.controller.getState()` (not the render-time `secretRefusal`
    // destructured above) because this closure keeps running after the
    // await regardless of whether React has re-rendered yet; the controller
    // is the one live source. A refusal must never reach the visible demo
    // transcript (it would echo the credential-shaped text back onscreen)
    // and must leave the prompt in place, or "Send anyway" has nothing left
    // to re-issue — the affordance would render but do nothing.
    const refused = !!catalog.controller.getState().secretRefusal
    if (PUBLIC_DEMO && !refused) {
      const id = `demo-turn-${++demoTurnSeqRef.current}`
      setDemoTurns((current) => [...current, { id, text, reply: demoReplyFor(text, decision) }])
      setPrompt('')
      const actionable = decision?.lane !== 'run' || (decision?.tool && Number(decision.confidence) >= 0.7)
      if (!actionable) {
        catalog.actions.dismissRoute()
        setLeftView('operator')
        setPhase('ready')
        return decision
      }
      if (decision?.lane === 'run' || decision?.lane === 'solve') setLeftView('operator')
    }
    if (decision) setPhase('proposal')
    else setPhase('failed')
    return decision
  }, [busy, catalog.actions, catalog.controller, hasDrawing, isProjectConversation, jobRunning, phase, platformSession.status, prompt, routing])

  const runRequest = useCallback(() => dispatchRequest(), [dispatchRequest])

  const runTourPrompt = useCallback(async (text) => {
    const seq = ++tourSeqRef.current
    changePrompt('')
    for (let index = 16; index < text.length + 16; index += 16) {
      if (tourSeqRef.current !== seq) return
      changePrompt(text.slice(0, Math.min(index, text.length)))
      await new Promise((resolve) => setTimeout(resolve, 55))
    }
    if (tourSeqRef.current === seq) await dispatchRequest(text)
  }, [changePrompt, dispatchRequest])

  const moveTour = useCallback((next) => {
    setTourIndex(next)
    const step = UNIFIED_TOUR_STEPS[next]
    setTourStep(step?.id)
    track('tour.step_reached', { step_id: step?.id })
    if (step?.id === 'approval') setLeftView('operator')
    if (step?.id === 'versions') {
      setRightView('versions')
      drawing.actions.loadHistory()
    }
    if (step?.id === 'trust') {
      setRightView('trust')
      platform.actions.refreshAll()
    }
  }, [drawing.actions, platform.actions])

  const exitTour = useCallback(() => {
    track('tour.exited', {
      at_step: UNIFIED_TOUR_STEPS[tourIndex]?.id,
      completed: tourIndex >= UNIFIED_TOUR_STEPS.length - 1,
    })
    setTourStep(null)
    tourSeqRef.current += 1
    setTourOn(false)
  }, [tourIndex])

  const undo = useCallback(async () => {
    if (!sessionReady || busy || jobRunning || !canUndo) return
    setError(null)
    await undoDrawingVersion(checkout.actions.getCapability())
  }, [busy, canUndo, checkout.actions, jobRunning, sessionReady, undoDrawingVersion])
  undoActionRef.current = undo

  const redo = useCallback(async () => {
    if (!sessionReady || busy || jobRunning || !canRedo) return
    setError(null)
    await redoDrawingVersion(checkout.actions.getCapability())
  }, [busy, canRedo, checkout.actions, jobRunning, redoDrawingVersion, sessionReady])

  // S25: Mod+Z / Mod+Shift+Z step the drawing's versions off the drafting
  // surface, through the same handlers the bar's Undo and Redo chips click.
  // The registry's versionShortcutDecision owns the yield rules (an editor,
  // a visible engine document, Alt, an already-consumed key); undo and redo
  // keep their own gates, and the chips' preview and busy gates apply here.
  useEffect(() => {
    if (!active) return undefined
    const onVersionKey = (event) => {
      const kind = versionShortcutDecision(event)
      if (!kind) return
      event.preventDefault()
      if (drawing.versionBusy || previewLocked) return
      if (kind === 'undo') void onUndo()
      else void redo()
    }
    window.addEventListener('keydown', onVersionKey)
    return () => window.removeEventListener('keydown', onVersionKey)
  }, [active, drawing.versionBusy, onUndo, previewLocked, redo])

  // One controller owns readiness, launch, following, and reload recovery.
  const iosShipController = useIosShipController({
    projectId: workspace.openProjectId,
    revision: workspace.canonicalVersionId,
    sessionActive: platformSession.status === 'active',
    enabled: stageBranch === 'ios' && platformSession.status === 'active',
    tenantKey: config.tenant,
  })
  const { readiness: iosShip, busy: iosShipBusy, error: iosShipError,
    execution: iosShipExecution, receipt: iosShipReceipt } = iosShipController
  // Consume-only iOS readiness (ios_surface, cards D-1..D-4): one point-in-time
  // read of GET /api/ios-surface/status per (project, revision), distinct from the
  // ios_ship LAUNCH lane above (this one only ever reads). `enabled` mirrors the
  // render gate below EXACTLY so the hook is inert whenever the panel is not
  // mounted -- otherwise a project switch on a surface where this panel does
  // not render would fetch for nothing. The panel's own render gate never
  // named `stageBranch` (it sat inside the old cad-only arm only because that
  // arm's OUTER condition was `stageBranch === 'cad'`); slice 7a widened the
  // outer condition to `authoringOnStage`, so this drops the same term to
  // keep matching the render gate it mirrors, not to loosen it on purpose.
  // Not a live poll: a build's stage advancing (BUILT -> RECEIPT) is picked up on
  // the next project/revision change or remount, not on a timer. The backend
  // refuses (404) while LEAF_IOS_SURFACE_ENABLED is off regardless.
  const iosSurface = useIosSurface(
    workspace.openProjectId,
    workspace.canonicalVersionId,
    {
      enabled: ENV_IOS_SURFACE && leftView === 'workspace'
        && !PUBLIC_DEMO && !transportMock && canOperate,
    },
  )
  const launchIosShip = useCallback(async () => {
    const response = await iosShipController.launch()
    if (response?.execution) {
      showToast({ text: 'iOS ship launch accepted. Track it in the lane.', action: { label: 'View', onClick: () => setRightView('execution') } })
    }
  }, [iosShipController.launch, setRightView, showToast])

  const statusClass = phase === 'failed' ? 'red' : (phase === 'proposal' || phase === 'empty' || phase === 'signed-out' ? 'hollow' : 'live')
  // Pilot round 2 (try-canvas-shows-rooftop-while-copy-says-no-drawing): with
  // no drawing mounted StageLayer still paints the site's sample rooftop
  // (StageScene.jsx, intakeOverride null), so a signed-out bar that said
  // 'No drawing' contradicted the canvas. Signed in with nothing mounted keeps
  // 'No drawing' (live-service-surface.spec.mjs pins it). The header chip
  // reads workspaceProjectState and stays 'Project None open': that is the
  // workspace-project concept, not the drawing (workspaceProjectState.js).
  const stageDrawingLabel = activeDrawingId || (sessionAuthRequired ? 'Sample rooftop (preview)' : 'No drawing')
  // Pilot round 2 (try-run-chip-primary-while-inert): signed out with no
  // drawing, nothing can run, so the bar carries a strip naming the one
  // enabling action. Same handler as SessionGate's Explore the demo.
  const barInert = sessionAuthRequired && !hasDrawing
  const openSampleRooftop = useCallback(() => { window.location.href = '/try?demo=1' }, [])
  const productStates = productSurfaceStates({
    sessionActive: platformSession.status === 'active',
    hasDrawing,
    apsLive: platform.health?.aps_live,
    iosReady: iosShip.launchable === true,
  })
  const selectProductSurface = useCallback((surfaceId) => {
    if (surfaceId === productSurfaceFromSearch(window.location.search)) return
    const search = searchForProductSurface(window.location.search, surfaceId)
    window.history.pushState({}, '', `${window.location.pathname}${search}${window.location.hash}`)
    setActiveSurface(surfaceId)
  }, [])
  const openAccountDetails = useCallback(() => {
    jobDetailsRequestRef.current += 1
    setDrawer({
    title: 'Account details',
    // S24: the one drawer here the URL may name (`drawer=details`).
    urlKey: 'details',
    rows: [
      `tenant ${tenantId}`,
      `organization ${sessionOrg || workspace.orgId || 'unknown'}`,
      `tier ${sessionTier || platform.entitlements?.tier || 'unknown'}`,
      `authentication ${sessionAuthRequired ? 'sign in required' : 'active'}`,
      <AccountDetailsRefresh key="health-refresh" />,
    ],
    action: isSignedIn() ? { label: 'Sign out', onClick: platformSession.actions.signOut } : null,
    foot: 'Platform identity and Claude account credit are separate.',
    })
  }, [platform.entitlements?.tier, platformSession.actions.signOut, sessionAuthRequired, sessionOrg, sessionTier, tenantId, workspace.orgId])
  // S24 (A14): the URL keeps the open Details drawer, the opened catalog
  // tool, the operator's own selection and the Focus 3D camera preset
  // (lib/urlState.js owns the four keys and preserves every boot flag, Auth0
  // key and the hash byte for byte). Only the ACTIVE scene seats them: this
  // cast stays mounted behind the landing cover. Opening pushes, so Back
  // closes; a selection or a preset change replaces.
  const toolDrawerRef = useRef(drawer)
  toolDrawerRef.current = drawer
  useViewParamSeat('drawer', {
    value: drawer?.urlKey === 'details' ? 'details' : null,
    enabled: active,
    onRestore: (name) => {
      if (name === 'details') { openAccountDetails(); return true }
      if (toolDrawerRef.current?.urlKey === 'details') setDrawer(null)
      return name == null
    },
    mode: pushOnOpen,
  })
  useViewParamSeat('tool', {
    value: selectedCatalogTool?.name ?? null,
    enabled: active,
    // A run owns its tool until it finishes; then a pending URL restore may proceed.
    ready: !busy && !jobRunning && Array.isArray(tools) && tools.length > 0,
    onRestore: (name) => {
      if (name == null) { setSelectedCatalogTool(null); return true }
      const found = tools.find((tool) => tool?.name === name)
      if (!found) return false
      setSelectedCatalogTool(found)
      // A resumed authoring request owns the Author panel, including staged
      // revisions awaiting publication. Restoring its catalog card must not
      // hide that panel after the resume effect has opened it.
      setLeftView(authorStage.pointer ? 'author' : 'catalog')
      return true
    },
    mode: pushOnOpen,
  })
  useViewParamSeat('sel', {
    value: selectedHandle == null ? null : String(selectedHandle),
    enabled: active,
    ready: drawing.shown != null,
    onRestore: (handle) => {
      if (handle == null) { onSelectedHandleChange?.(null); return true }
      if (!selectEntity(drawing.shown, handle)) return false
      onSelectedHandleChange?.(handle)
      return true
    },
    mode: 'replace',
  })
  useViewParamSeat('cam', {
    value: sculpture && focusView ? CAM_FOCUS : null,
    enabled: active,
    ready: sculpture,
    // Another surface's pose value is not this cast's to clear.
    onRestore: (preset) => { setFocusView(preset === CAM_FOCUS); return true },
    mode: 'replace',
  })
  const projectSlot = (
    <ProjectSwitcher
      mock={transportMock}
      projectName={activeDrawingId}
      workspaceProject={workspaceProjectState}
      orgId={workspace.orgId}
      projects={workspace.projects}
      openProjectId={workspace.openProjectId}
      unavailable={workspace.projectsError}
      unavailableStatus={workspace.projectsErrorStatus}
      loading={workspace.projectsLoading}
      orgBusy={workspace.orgBusy}
      projectBusy={workspace.projectBusy}
      projectDraftError={workspace.projectDraftError}
      onCreateOrg={createWorkspaceOrg}
      onCreateProject={createWorkspaceProject}
      onOpenProject={openWorkspaceProject}
      onLoadProjects={workspace.loadProjects}
    />
  )

  const iosShipLane = (
    <div className="tc-ios-ship-lane" role="region" aria-label="iOS ship lane" data-testid="ios-ship-lane">
      {projectSlot}
      <span className="tc-solve" data-testid="ios-ship-status">
        <span className={`dot ${iosShip.launchable ? 'live' : 'hollow'}`} />
        {iosShip.launchable ? 'Ship lane ready' : 'Ship lane setup required'}
      </span>
      <button type="button" className="tc-back" onClick={() => navigate('/')}>Back to the site</button>
      <p className="tc-rail-note">
        Turn an approved project revision into a TestFlight build through the mounted Apple
        ship lane. Apple passwords, two-factor codes, keys, certificates, and profiles never
        enter this browser.
      </p>
      {!iosShip.launchable && (
        <p className="tc-rail-note" data-testid="ios-ship-setup">
          {iosShip.setupAction
            ? `Setup action: ${iosShip.setupAction}`
            : 'The ship lane is not ready. No launch control is available.'}
        </p>
      )}
      {iosShipLaunchAffordance(iosShip, {
        projectId: workspace.openProjectId,
        revision: workspace.canonicalVersionId,
        sessionActive: platformSession.status === 'active',
      }) && (
        <button
          type="button"
          className="tc-run"
          data-testid="ios-ship-launch"
          disabled={iosShipBusy}
          title={iosShipBusy ? 'The build is launching. Please wait.' : undefined}
          onClick={launchIosShip}
        >
          {iosShipBusy ? 'Launching' : 'Launch TestFlight build'}
        </button>
      )}
      {iosShipExecution && (
        <p className="tc-rail-note" data-testid="ios-ship-execution">
          Build {iosShipExecution.build_number} · {iosShipExecution.status}
          {iosShipExecution.failed_stage ? ` at ${iosShipExecution.failed_stage}` : ''}
        </p>
      )}
      {iosShipReceipt && (
        <div className="tc-rail-note" data-testid="ios-ship-receipt">
          <strong>TestFlight receipt</strong>
          <div>{iosShipReceipt.bundle_identifier} · {iosShipReceipt.marketing_version} ({iosShipReceipt.build_number})</div>
          <div>{iosShipReceipt.app_store_connect_result?.status} · {iosShipReceipt.app_store_connect_result?.build_id}</div>
        </div>
      )}
      {iosShipError && <p className="tc-rail-note" data-testid="ios-ship-error">{humanizeError(iosShipError)}</p>}
    </div>
  )

  const stagePaletteActions = [{
    ...stageHelpPaletteRow(),
    disabled: false,
    reason: null,
    kbd: null,
    onSelect: () => {
      jobDetailsRequestRef.current += 1
      setDrawer({
        title: 'Keyboard shortcuts',
        rows: [
          'Ctrl+K or Command+K: focus the command bar.',
          'Shift+Enter: add a new line to your request.',
          'Arrow keys: move between workspace tabs.',
          'Escape: close the current details or proposal.',
        ],
      })
    },
  }]

  // PromptBox has no input-description prop. Associate the stage's explanation
  // with its actual input here, without changing the shared command bar.
  useLayoutEffect(() => {
    const input = document.querySelector('.tc-bar-input')
    if (!input) return undefined
    const previous = input.getAttribute('aria-describedby')
    input.setAttribute('aria-describedby', [previous, 'tc-run-reason'].filter(Boolean).join(' '))
    return () => {
      if (previous) input.setAttribute('aria-describedby', previous)
      else input.removeAttribute('aria-describedby')
    }
  }, [active, stageBranch])

  // Slice 4a: the stage's command well, handed to the frame as its
  // `commandBar` render prop. Slice 5a replaced the hand-rolled rows inside
  // it with the console's PromptBox from this one seat; the wrap, the bar,
  // the strips, RoutePanel and the drop handler are still the stage's.
  const commandBarBlock = (
      <div className={`tc-bar-wrap${focusView ? ' tc-focus-hidden' : ''}`} data-cast="tool" style={{ '--rank': 2 }}>
        <div
          className={`tc-bar ${uploadDragActive ? 'upload-drag-active' : ''}${barInert ? ' tc-bar-inert' : ''}`}
          data-tour="command-bar"
          onDragEnter={(event) => { event.preventDefault(); setUploadDragActive(true) }}
          onDragOver={(event) => { event.preventDefault(); setUploadDragActive(true) }}
          onDragLeave={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget)) setUploadDragActive(false)
          }}
          onDrop={(event) => {
            event.preventDefault()
            setUploadDragActive(false)
            const file = event.dataTransfer?.files?.[0]
            if (file) drawingUpload.actions.upload(file)
          }}
        >
          {uploadDragActive && <div className="tc-upload-drop" role="status">Drop a DWG or DXF to open it here</div>}
          {/* Pilot round 2 (try-run-chip-primary-while-inert): the Run chip
              is already disabled by the session rung, but its accent face
              read as live. This strip names the enabling action; the quiet
              face for .tc-bar-inert .tc-run lives in landing.css (record
              R2B, not this one). */}
          {barInert && (
            <div className="strip-decision enter" role="status" data-testid="tc-bar-inert-strip" data-escape-passive="true">
              <span className="dot hollow" aria-hidden="true" />
              <span className="strip-sentence">Open the sample rooftop to run a request.<span className="dim"> Nothing runs while you are signed out.</span></span>
              <button type="button" className="chip-act" onClick={openSampleRooftop}>Open the sample rooftop</button>
            </div>
          )}
          {routeError && (
            <div className="strip-decision enter error" role="alert">
              <span className="dot red" aria-hidden="true" />
              <span className="strip-sentence">{humanizeError(routeError)}<span className="dim"> The drawing is unchanged.</span></span>
              <button type="button" className="chip-act" onClick={() => { document.querySelector('.tc-bar-input')?.focus(); runRequest() }}>Retry</button>
            </div>
          )}
          {agentBanner && (
            <div className="strip-decision enter" role="status">
              <span className="dot square" aria-hidden="true" />
              <span className="strip-sentence">{agentBanner.message}</span>
              {agentBanner.kind === 'grant' && <button type="button" className="chip-act" onClick={() => { setRightView('trust'); setClaudeOpen(true); platform.actions.loadGrant() }}>Link account</button>}
              <button type="button" className="chip-neutral" onClick={catalog.actions.clearAgentBanner}>Dismiss</button>
            </div>
          )}
          <RoutePanel
            route={route}
            tools={tools}
            running={busy || jobRunning}
            writeEntitled={writeEntitled}
            writeLocked={writeLocked}
            writeLockNote={writeLockNote}
            onConfirmIntent={runCatalogTool}
            onPickAlternative={catalog.actions.pickAlternative}
            onOpenAuthor={() => setLeftView('author')}
            onDismiss={catalog.actions.dismissRoute}
          />
          {/* Standardization slice 8a round 3: the bar has no guard of its
              own. This is the refusal the TRANSPORT raised and the catalog
              controller caught, so what is on screen is the decision that
              was actually enforced. Kept as the stage's own hand-rolled
              notice (its own tc-secret-* testids, its own dispatchRequest
              re-issue) rather than threaded into PromptBox's secretRefusal
              prop: PromptBox already renders this exact notice for the
              console, and passing the same prop here would stack a second,
              redundant one under the stage's own. */}
          {secretRefusal && (
            <div className="tc-secret-notice" role="alert" data-testid="tc-secret-notice">
              <span className="dot red" aria-hidden="true" />
              <span className="strip-sentence" data-testid="tc-secret-notice-reason">{secretRefusal.reason}</span>
              {/* At most a four-character shape prefix behind a fixed bullet run
                  (maskForNotice). This is the ONLY place any character of the
                  pasted credential is rendered, and it is never the entropy. */}
              <span className="dim" data-testid="tc-secret-notice-mask">{secretRefusal.masked}</span>
              {secretRefusal.overridable && (
                <button
                  type="button"
                  className="chip-neutral"
                  data-testid="tc-secret-send-anyway"
                  // Re-issues the SAME dispatch with the override as a call
                  // parameter. There is no latch to strand: this bar's own
                  // preconditions (below) can short-circuit the re-dispatch and
                  // the authorisation simply evaporates with it.
                  disabled={!!stageRunDisabledReason({ sessionActive: platformSession.status === 'active', hasDrawing, projectConversation: isProjectConversation(prompt), busy, jobRunning, routing })}
                  title={stageRunDisabledReason({ sessionActive: platformSession.status === 'active', hasDrawing, projectConversation: isProjectConversation(prompt), busy, jobRunning, routing }) || undefined}
                  onClick={() => dispatchRequest(undefined, { allowSecretOnce: true })}
                >
                  Send anyway
                </button>
              )}
            </div>
          )}
          {/* Slice 5a: ONE PromptBox everywhere. The console's command bar
              (components/PromptBox.jsx) replaces the stage's hand-rolled
              input row and controls row; the strips, RoutePanel and the
              DWG/DXF drop handler above stay the stage's, inside .tc-bar,
              exactly where they stood.
                - RoutePanel stays the resolver. routeActive makes Enter a
                  no-op in the well while a decision is showing (RoutePanel's
                  own window listener confirms it); hintLane colours the
                  scope menu's lane dots off the same route.
                - dispatchRequest is onDispatch: PromptBox hands (override,
                  { images }) and the stage ignores the images, since
                  attachments are off here.
                - The Run ladder is the OLD predicate, rung for rung, as one
                  honest sentence (site/stageRunReasons.js); null is all-clear.
                  There was never an empty-prompt rung on the stage (the
                  public demo's Send is asserted enabled on an empty bar), so
                  disabledReason is passed even when null.
                - dropIngestEnabled={false}: the G2 ingest catcher is OFF on
                  the stage. A drop on .tc-bar already means "open this
                  drawing" (the onDrop above, cat-standards-surface:68), and
                  one gesture cannot honestly carry two meanings. PromptBox
                  registers no drag handlers when it is off, so the event
                  bubbles here untouched.
                - Gained, not replaced: the slash picker with CockpitIcon rows,
                  @ mounts, session-keyed prompt history (keyed by the
                  converse session), the IME guard, Shift+Enter newline and
                  the combobox aria wiring.
                - Retired: the static "Scope · this drawing" chip and the
                  .tc-bar-scopes lane string; PromptBox's live .bar-scope chip
                  replaces both. */}
          <p id="tc-run-reason" className="tc-panel-note">{stageRunDisabledReason({
            sessionActive: platformSession.status === 'active', hasDrawing, projectConversation: isProjectConversation(prompt), busy, jobRunning, routing,
            loading: phase === 'loading',
          }) || 'Press Enter to submit. Use Shift+Enter for a new line.'}</p>
          <PromptBox
            value={prompt}
            onChange={changePrompt}
            onDispatch={dispatchRequest}
            routing={routing}
            hintLane={route?.lane}
            projectName={stageDrawingLabel}
            routeActive={!!route}
            onOpenAuthor={() => setLeftView('author')}
            tools={tools}
            sessionId={sessionId}
            imageAttachmentsEnabled={false}
            dropIngestEnabled={false}
            // BLOCKER 1 (2026-09-04): the stage is public and often
            // signed-out, so the MCP discovery fetch (a tenant-scoped,
            // private endpoint) may never run unconditionally the way the
            // console runs it. Same predicate agentDisabled already uses at
            // line ~768 (transportMock excluded there is not relevant here:
            // discovery is harmless idle in mock mode either way).
            mcpDiscoveryEnabled={isSignedIn() && platform.isEntitled('converse')}
            liveCallsAllowed={isSignedIn() && !transportMock}
            mock={PUBLIC_DEMO}
            drawingId={MODE_DRAWING_ID || drawingId}
            connectedMcpServers={connectedMcpServers}
            paletteActions={stagePaletteActions}
            commandLine
            classNames={STAGE_BAR_CLASSES}
            projectSlot={<span className="bar-proj tc-bar-proj">{stageDrawingLabel}</span>}
            keycap={STAGE_BAR_KEYCAP}
            disabledReason={stageRunDisabledReason({
              sessionActive: platformSession.status === 'active',
              hasDrawing,
              projectConversation: isProjectConversation(prompt),
              busy,
              jobRunning,
              routing,
              loading: phase === 'loading',
            })}
            runLabel={PUBLIC_DEMO ? 'Send' : 'Run'}
            routingLabel="Routing"
            placeholder={PUBLIC_DEMO
              ? 'Message the demo or describe a CAD task.'
              : PROOF_MODE
              ? `Try: ${CAT_REQUEST}`
              : 'Describe a change to this drawing. Nothing runs until you submit it.'}
          />
        </div>
      </div>
  )

  // Standardization slice 8c. Precomputed like commandBarBlock above: the
  // <SurfaceFrame> tag stays compact so the sign-out pin (a bounded 0-2000
  // char span to `signedIn=`) keeps holding as slots accrete.
  const stageProjectSlot = surfaceSlots.chrome.projectSlot === 'ios-surface' ? iosShipLane : projectSlot

  const integrationsBlock = {
    mock: transportMock,
    servers: mcpRegistry.servers,
    loading: mcpRegistry.loading,
    busy: mcpRegistry.busy,
    error: mcpRegistry.error,
    open: linkServiceOpen,
    onToggle: setLinkServiceOpen,
    onRegister: mcpRegistry.register,
    onConnect: mcpRegistry.connect,
    onRefresh: mcpRegistry.refresh,
    onHealth: mcpRegistry.health,
    onUnlink: mcpRegistry.unlink,
  }

  return (
    // Slice 4a: THE SURFACE FRAME (site/SurfaceFrame.jsx). Local names are
    // aliased HERE, at the call boundary (platformSession -> session,
    // capabilityCatalog -> catalog) so the frame never learns the stage's
    // private vocabulary. `scene="stage"` is what tells the frame which scene
    // it is in; `posture` is null only because the stage has no studio rail,
    // and the frame no longer infers anything from that null.
    <SurfaceFrame
      scene="stage"
      mock={transportMock}
      activeSurface={activeSurface}
      states={productStates}
      catalog={capabilityCatalog}
      catalogError={catalogError}
      workspaceProject={workspaceProjectState}
      onSelect={selectProductSurface}
      onCreateProject={createWorkspaceProject}
      projectSlot={stageProjectSlot}
      session={platformSession}
      posture={null}
      entitlement={{
        tier: platform.entitlements?.tier,
        entitlements: platform.entitlements,
        loading: platform.entLoading,
        mock: transportMock,
        // The stage hosts it inline, in the trust panel, on every surface.
        placement: 'inline',
      }}
      commandBar={commandBarBlock}
      // `rightView === 'jobs'` stays OUTSIDE the frame: the stage owns that
      // tab state, and the frame must never assume a rightView exists. Passing
      // null here is how the stage says "no job rail on this view".
      jobRail={rightView === 'jobs' ? {
        mock: transportMock,
        jobs,
        currentJob,
        inflight,
        reattaching,
        onSelectJob: inspectHistoricalJob,
        builds: buildQueue.builds,
        loading: buildQueue.loading && !buildQueue.loaded,
        buildFeed: { status: buildQueue.status, dropped: buildQueue.dropped, errorStatus: buildQueue.errorStatus, onRetry: buildQueue.resume },
      } : null}
      toast={{ toast, onDone: onToastDone }}
      // Slice 6b. Same two facts the console supplies, spelled in the stage's
      // own vocabulary: `sessionId` is the open conversation, and resuming a
      // row for THIS drawing means showing the operator panel that renders it.
      conversations={{
        activeSessionId: sessionId,
        onResume: (resumedId, { scope } = {}) => {
          const href = resumeHref(scope, MODE_DRAWING_ID || drawingId, window.location.href)
          if (href) { window.location.assign(href); return }
          setLeftView('operator')
        },
      }}
      integrations={integrationsBlock}
      signedIn={isSignedIn()}
      onSignOut={platformSession.actions.signOut}
      // Slice 9b: the ladder fields the stage can supply. No engine session
      // is reachable here at all (ACCEPTANCE: the console's CadEditSurface is
      // the ONE consumer), so entity-kind rows read every session field as
      // undefined and answer with the ladder's own "no drawing in the
      // browser engine yet" — true on the stage, not a fabricated gap.
      contextMenuCtx={{
        hasVersions: !!drawing.drawingState,
        canUndo,
        canRedo,
        versionBusy: !!drawing.versionBusy,
        running: busy || jobRunning,
        previewing: !!drawing.previewing,
        mutationsBlocked: !!drawing.mutationsBlocked,
      }}
    >
    <>
      <SurfaceFrame.Tabs />
      {/* Slice 2: the stage's arm is the contract's declared stageBranch. It
          replaces the inline cad-then-ios-then-frame surface-literal ternary
          that spanned this block.
          Slice 7a: ios is checked FIRST, ahead of `authoringOnStage`, so the
          ship lane below (D1/D2, untouched) stays the only thing ios's stage
          renders even though ios's own `authoring` slot is `true`. The
          workspace-rail arm's own condition changed from `stageBranch ===
          'cad'` to `authoringOnStage`, so cad, solar and browser all reach
          it; the two sub-pieces that are genuinely cad-only — the guided
          tour's restart trigger and its DemoTour mount, since
          `tourAnchors.stage` is declared `null` on every surface but cad
          (SURFACE-CONTRACT.md, "the stage walk ... mounts inside the cad arm
          only") — stay additionally keyed on `stageBranch === 'cad'` below.
          Every other element in this arm already reads a contract- or
          state-derived gate (`versionsMounted`, `hasDrawing`, `canOperate`)
          that degrades to an honest empty/disabled state on a surface with
          no open drawing, so no further gating was added to it. */}
      {stageBranch === 'ios' ? (
      <>
      <SurfaceFrame.Frame />
      <SurfaceFrame.Toast />
      </>
      ) : authoringOnStage ? (
      <>
      <div className="tc-topcluster tc-topcluster-product" data-cast="tool" style={{ '--rank': 3 }}>
        {projectSlot}
        <span className="tc-solve" data-testid="operator-phase">
          {sessionAuthRequired && authConfigured && phase === 'signed-out' ? (
            <button type="button" className="tc-back tc-sign-in" onClick={signInWithCheckoutRelease}>Sign in</button>
          ) : (
            <>
              <span className={`dot ${statusClass}${phase === 'running' ? ' pulse' : ''}`} />
              {phaseLabel(phase)}
            </>
          )}
        </span>
        <span className="tc-version" data-testid="version-head">{version == null ? 'No version' : `Version ${version}`}</span>
        {sculpture && (
          <button
            type="button"
            className="tc-back"
            data-testid="focus-3d"
            onClick={() => setFocusView((current) => !current)}
          >
            {focusView ? 'Show controls' : 'Focus 3D'}
          </button>
        )}
        <button type="button" className="tc-back" onClick={() => navigate('/')}>Back to the site</button>
        {stageBranch === 'cad' && LIVE_TOUR_REQUESTED && sessionReady && !tourOn && shouldStartTour(window.location.search) && (
          <button
            type="button"
            className="tc-back"
            onClick={() => {
              setTourStep(UNIFIED_TOUR_STEPS[0]?.id)
              track('tour.started', { entry: 'button' })
              track('tour.step_reached', { step_id: UNIFIED_TOUR_STEPS[0]?.id })
              setTourIndex(0); setTourOn(true)
            }}
          >Restart walk</button>
        )}
        <span className="key">Esc</span>
      </div>

      <aside className={`tc-rail tc-rail-l tc-operator-rail${focusView ? ' tc-focus-hidden' : ''}`} aria-label="Workspace controls" data-cast="tool" data-controller-instance={instanceId} data-checkout-instance={checkout.instanceId} style={{ '--rank': 0 }} data-testid="operator-surface">
        <div className="tc-rail-head">
          <span className="tc-rail-title">Workspace</span>
          <span className="tc-rail-sub">Requests and tools</span>
        </div>
        <div className="tc-rail-tabs" role="tablist" aria-label="Workspace panels" onKeyDown={moveStageTab}>
          <button id="workspace-tab-operator" aria-controls="workspace-tabpanel" type="button" role="tab" tabIndex={leftView === 'operator' ? 0 : -1} aria-selected={leftView === 'operator'} onClick={() => setLeftView('operator')}>Operator</button>
          <button id="workspace-tab-catalog" aria-controls="workspace-tabpanel" type="button" role="tab" tabIndex={leftView === 'catalog' ? 0 : -1} aria-selected={leftView === 'catalog'} aria-disabled={!sessionReady} title={!sessionReady ? sessionTabReason : undefined} onClick={() => { if (sessionReady) setLeftView('catalog'); else setError(sessionTabReason) }}>Catalog <span>{tools.length}</span></button>
          <button id="workspace-tab-author" aria-controls="workspace-tabpanel" type="button" role="tab" tabIndex={leftView === 'author' ? 0 : -1} aria-selected={leftView === 'author'} aria-disabled={!canOperate} title={!canOperate ? drawingTabReason : undefined} onClick={() => { if (canOperate) setLeftView('author'); else setError(drawingTabReason) }}>Author</button>
          <button id="workspace-tab-workspace" aria-controls="workspace-tabpanel" type="button" role="tab" tabIndex={leftView === 'workspace' ? 0 : -1} aria-selected={leftView === 'workspace'} aria-disabled={!canOperate} title={!canOperate ? drawingTabReason : undefined} onClick={() => { if (canOperate) setLeftView('workspace'); else setError(drawingTabReason) }}>Project</button>
        </div>
        <div id="workspace-tabpanel" className="tc-rail-body" role="tabpanel" aria-labelledby={`workspace-tab-${leftView}`} tabIndex={0}>
          {leftView === 'operator' && (PUBLIC_DEMO ? (
            <DemoConversationPanel turns={demoTurns} onSuggestion={dispatchRequest} canSignIn={authConfigured} onSignIn={signInWithCheckoutRelease} />
          ) : workspaceBootstrapRequired ? (
            <WorkspaceBootstrapGate
              busy={workspace.orgBusy}
              error={workspace.projectsError}
              onCreate={createWorkspaceOrg}
            />
          ) : sessionAuthRequired ? (
            <>
              {guestDrawing && (
                <div className="tc-panel-note" role="status" data-testid="guest-view-only">
                  <strong>Guest drawing ready.</strong> Inspect this drawing here. Sign in to load tools or run actions. Guest uploads are view-only.
                </div>
              )}
              <SessionGate
                configured={authConfigured}
                onSignIn={signInWithCheckoutRelease}
                onDemo={openSampleRooftop}
              />
            </>
          ) : sessionId ? (
            <>
            {/* Slice 6b: the list stands beside the panel in the same
                tabpanel, mounted by the frame from the declared scope. */}
            <SurfaceFrame.Conversations />
            <ConversePanel
              sessionId={sessionId}
              userTurns={turns}
              onCatalogChanged={catalog.actions.refreshCatalog}
              consumeCatalogPublication={catalog.controller.consumeCatalogPublication}
              onDismiss={() => {}}
              onLinkClaude={() => { setRightView('trust'); setClaudeOpen(true); platform.actions.loadGrant() }}
              onAttachJob={attachJob}
              onJobLinked={attachJob}
              onTurnStopped={onTurnStopped}
              writeLocked={writeLocked}
            />
            </>
          ) : (
            <div className="tc-operator-empty">
              <span className={`dot ${phase === 'loading' ? 'live pulse' : 'hollow'}`} />
              <span>{phase === 'loading'
                ? 'Loading the drawing backend'
                : phase === 'empty'
                  ? 'No drawing yet. Upload a DWG or DXF to begin.'
                  : 'Type the request in the command bar. The proposal will stay in this rail.'}</span>
            </div>
          ))}
          {leftView === 'catalog' && (
            <CapabilityCatalog
              catalog={capabilityCatalog}
              catalogError={catalogError}
              openFamilies={openFamilies}
              onToggleFamily={catalog.actions.toggleFamily}
              onRetryCatalog={catalog.actions.loadCatalog}
              tools={tools}
              toolsError={toolsError}
              running={busy || jobRunning}
              selectedTool={selectedCatalogTool}
              onRequestRun={(tool, params) => requestCatalogRun(tool, params, { complete: true })}
              onOpenTool={setSelectedCatalogTool}
              onReviseTool={reviseAuthoredTool}
              onRetryTools={catalog.actions.retryTools}
              writeEntitled={writeEntitled}
              writeLocked={writeLocked}
              writeLockNote={writeLockNote}
              runDisabled={!hasDrawing}
              runDisabledNote={CATALOG_NEEDS_DRAWING_NOTE}
            />
          )}
          {leftView === 'workspace' && (
            workspace.workspace ? (
              <>
                <div className="tc-panel-note" data-testid="project-conversation-activity">
                  Conversation work: {activeRequests.queued} queued, {activeRequests.executing} running
                  {requestStatus ? ` (${requestStatus})` : ''}.
                </div>
                <WorkspaceSummary
                  workspace={workspace.workspace}
                  loading={workspace.workspaceLoading}
                  selectedVersionId={workspace.canonicalVersionId}
                  onSelectVersion={workspace.selectCanonicalVersion}
                  onClose={() => {
                    bindConverseProject(null)
                    workspace.closeProject()
                    setLeftView('operator')
                  }}
                />
              </>
            ) : (
              <div className="tc-panel-note">Choose a project from the header to load its drawing versions, jobs, and built tools.</div>
            )
          )}
          {/* Project lifecycle (cards B-U2..B-U6). ENV_LIFECYCLE_UI is the FIRST
              operand on purpose: it is a build-time literal, so with the flag off
              Rollup folds this whole expression away and the panel never reaches
              the bundle (web/src/projects/bundleFence.test.js is the oracle).
              !PUBLIC_DEMO is stated even though !transportMock already implies it
              — the public /try?demo=1 page must stay fenced off even if the
              transportMock definition ever changes. canOperate is the same gate
              the Project tab button itself uses for operator affordances. */}
          {ENV_LIFECYCLE_UI && leftView === 'workspace'
            && !PUBLIC_DEMO && !transportMock && canOperate && workspace.openProjectId && (
            <ProjectLifecyclePanel
              key={workspace.openProjectId}
              projectId={workspace.openProjectId}
              projectName={currentProjectName}
              onProjectDeleted={forgetDeletedProject}
            />
          )}
          {/* Browser CAD editing surface, behind cad_edit. Same shape as the
              lifecycle fence above and for the same reason: ENV_CAD_EDIT is
              the FIRST operand, so a flag-off build folds the whole
              expression away and neither the surface nor the DXF engine it
              pulls in reaches the bundle (web/src/cadedit/bundleFence.test.js
              is the oracle). !PUBLIC_DEMO and !transportMock keep it off the
              public /try demo and off any mock-transport session; canOperate
              and an open project are the same operator gates the lifecycle
              panel uses. */}
          {ENV_CAD_EDIT && leftView === 'workspace'
            && !PUBLIC_DEMO && !transportMock && canOperate && workspace.openProjectId && (
            <CadEditSurface />
          )}
          {/* Consume-only iOS readiness (cards D-1..D-4). Rendered on the
              workspace context (NOT flag-first, unlike the lifecycle fence
              above) so that with the flag off it shows the DORMANT placeholder
              the envelope's negative control requires; enabled={ENV_IOS_SURFACE}
              drives dormant-vs-live, and the backend route refuses (404) while
              off. Passive read only — the ios_ship LAUNCH lane is separate. */}
          {leftView === 'workspace'
            && !PUBLIC_DEMO && !transportMock && canOperate && workspace.openProjectId && (
            <IosSurface enabled={ENV_IOS_SURFACE} contract={iosSurface.contract} />
          )}
          {leftView === 'author' && (
            <AuthorPanel
              onAuthor={authorTool}
              onPublish={publishAuthoredTool}
              onUseAuthored={useAuthoredTool}
              notLinked={platform.grant?.linked === false}
              onLinkClaude={() => setRightView('trust')}
              buildEntitled={platform.isEntitled('build')}
              seed={authorSeed}
              seedSignal={authorSeedSignal}
              targetToolName={authorTargetTool}
              onCancelRevision={cancelAuthorRevision}
              stageActivity={authorStage}
              onResumeAuthor={authorStage.resume}
            />
          )}
          {sessionError && <div className="tc-operator-error" role="alert">
            <span>{sessionError}</span>
            <button type="button" onClick={() => { document.querySelector('.tc-bar-input')?.focus(); setSessionError(null); setError(null); setSessionRetry((current) => current + 1) }}>Retry connection</button>
          </div>}
          {(error || jobError) && <div className="tc-operator-error" role="alert"><span className="dot red" />{humanizeError(error || jobError)}</div>}
          {leftView === 'operator' && (
            <DrawingUploadControl
              policy={drawingUpload.policy}
              policyLoading={drawingUpload.policyLoading}
              busy={drawingUpload.busy}
              phase={drawingUpload.phase}
              error={drawingUpload.error}
              engine={drawingUpload.engine}
              onEngineChange={drawingUpload.actions.setEngine}
              onUpload={drawingUpload.actions.upload}
              onCancel={drawingUpload.actions.cancel}
            />
          )}
        </div>
        <div className="tc-rail-foot">
          <span className="tc-link">{leftView === 'operator' ? 'Drawing operator' : leftView === 'catalog' ? 'Registered catalog' : leftView === 'author' ? 'Tool authoring' : 'Project workspace'}</span>
          <span className="tc-link muted">{leftView === 'operator' ? (PUBLIC_DEMO ? 'Interactive demo' : PROOF_MODE ? 'Deterministic proof' : 'Live services') : leftView === 'catalog' ? `${tools.length} tools` : leftView === 'author' ? 'Stage, review, publish' : workspaceProjectState.kind === 'project' ? workspaceProjectState.label : workspaceProjectState.headline}</span>
        </div>
      </aside>

      <aside className={`tc-rail tc-rail-r${focusView ? ' tc-focus-hidden' : ''}`} data-tour="right-rail" aria-label="Operations controls" data-cast="tool" style={{ '--rank': 1 }}>
        <div className="tc-rail-head">
          <span className="tc-rail-title">Operations</span>
          <span className="tc-rail-sub">Results and history</span>
        </div>
        <div className="tc-rail-tabs" role="tablist" aria-label="Operation panels" onKeyDown={moveStageTab}>
          <button id="operations-tab-execution" aria-controls="operations-tabpanel" type="button" role="tab" tabIndex={rightView === 'execution' ? 0 : -1} aria-selected={rightView === 'execution'} onClick={() => setRightView('execution')}>Execution</button>
          <button id="operations-tab-jobs" aria-controls="operations-tabpanel" type="button" role="tab" tabIndex={rightView === 'jobs' ? 0 : -1} aria-selected={rightView === 'jobs'} aria-disabled={!sessionReady} title={!sessionReady ? sessionTabReason : undefined} onClick={() => { if (sessionReady) setRightView('jobs'); else setError(sessionTabReason) }}>Jobs <span>{visibleJobCount}</span></button>
          {/* Ruling 1 (guest-first sandbox): the Versions tab follows the View
              tab's drawing-only gate (`hasDrawing`), not `canOperate`, so a
              signed-out guest with an uploaded drawing can open version
              history under guest authority. Every write behind this tab
              (restore eligibility, checkout capability) stays gated on
              `sessionReady` separately, see `eligible` below. */}
          {versionsMounted && <button id="operations-tab-versions" aria-controls="operations-tabpanel" type="button" role="tab" tabIndex={rightView === 'versions' ? 0 : -1} aria-selected={rightView === 'versions'} aria-disabled={!hasDrawing} title={!hasDrawing ? 'Upload a DWG or DXF to view versions.' : undefined} onClick={() => { if (!hasDrawing) { setError('Upload a DWG or DXF to view versions.'); return }; setRightView('versions'); drawing.actions.loadHistory() }}>Versions <span>{drawing.latest ?? 0}</span></button>}
          <button id="operations-tab-trust" aria-controls="operations-tabpanel" type="button" role="tab" tabIndex={rightView === 'trust' ? 0 : -1} aria-selected={rightView === 'trust'} aria-disabled={!sessionReady} title={!sessionReady ? sessionTabReason : undefined} onClick={() => { if (!sessionReady) { setError(sessionTabReason); return }; setRightView('trust'); platform.actions.refreshAll() }}>Trust</button>
          <button id="operations-tab-view" aria-controls="operations-tabpanel" type="button" role="tab" tabIndex={rightView === 'view' ? 0 : -1} aria-selected={rightView === 'view'} aria-disabled={!hasDrawing} title={!hasDrawing ? 'Upload a DWG or DXF to view a drawing.' : undefined} onClick={() => { if (hasDrawing) setRightView('view'); else setError('Upload a DWG or DXF to view a drawing.') }}>View</button>
        </div>
        <div id="operations-tabpanel" className="tc-rail-body" role="tabpanel" aria-labelledby={`operations-tab-${rightView}`} tabIndex={0}>
        {rightView === 'execution' && <><div className="tc-events">
          <div className="tc-event current">
            <span className={`dot ${statusClass}${phase === 'running' ? ' pulse' : ''}`} />
            <span className="tc-event-text hot">{phaseLabel(phase)}</span>
            <span className="tc-event-time">now</span>
          </div>
          {/* Pilot round 2 (try-pending-checklist-with-nothing-running): the
              checklist only exists once there is a drawing or a job to report
              on. Before that, one sentence instead of a queue of 'pending'. */}
          {(hasDrawing || currentJobId || linkedJobId) ? (<>
          <div className="tc-event">
            <span className="dot" />
            <span className="tc-event-text">Drawing shapes</span>
            <span className="tc-event-time">{panelCount?.toLocaleString('en-US') || 'pending'}</span>
          </div>
          <div className="tc-event">
            <span className={(currentJobId || linkedJobId) ? 'dot' : 'dot hollow'} />
            <span className="tc-event-text">Tool job</span>
            <span className="tc-event-time">{(currentJobId || linkedJobId) ? 'Recorded' : 'No run yet'}</span>
          </div>
          <div className="tc-event">
            <span className={canUndo ? 'dot' : 'dot hollow'} />
            <span className="tc-event-text">Version head</span>
            <span className="tc-event-time">v{version}</span>
          </div>
          </>) : (
          <div className="tc-event" data-testid="tc-events-empty">
            <span className="dot hollow" />
            <span className="tc-event-text">Your first run will show its steps here</span>
          </div>
          )}
        </div>
        {/* `previewLocked` closes the surface gap PR #409 filed and #410 only
            half-closed: #410 folded preview into `writeLocked`, so a TOOL run
            was refused while previewing, but these two affordances stayed
            live, and /app has disabled them since it shipped. A read-only
            preview must look read-only on both shells, not merely refuse the
            write after the click. e2e/local/version-restore.spec.mjs pins it
            on /app AND /try. */}
        <div className="tc-version-actions">
          <button type="button" className="tc-bar-chip" onClick={undo} disabled={busy || jobRunning || drawing.versionBusy || previewLocked || !canUndo} title={previewLocked ? 'Return to the current version to undo.' : busy || jobRunning || drawing.versionBusy ? 'Wait for the current request to finish.' : !canUndo ? 'There is no earlier version to restore.' : undefined}>Undo</button>
          <button type="button" className="tc-bar-chip" onClick={redo} disabled={busy || jobRunning || drawing.versionBusy || previewLocked || !canRedo} title={previewLocked ? 'Return to the current version to redo.' : busy || jobRunning || drawing.versionBusy ? 'Wait for the current request to finish.' : !canRedo ? 'There is no later version to restore.' : undefined}>Redo</button>
          <CheckoutControls
            lockedByOther={checkout.lockedByOther}
            staleByOther={checkout.staleByOther}
            legacyByOther={checkout.legacyByOther}
            canTake={checkout.canTake}
            heldByUs={checkout.heldByUs}
            unknown={checkout.unknown}
            readFailed={checkout.readFailed}
            busy={checkout.busy}
            disabled={!sessionReady || !activeDrawingId}
            onTake={takeCheckout}
            onRelease={releaseCheckout}
            onRetry={checkout.actions.refresh}
          />
        </div>
        {drawing.unreadableHead && (
          <div
            className="inline-error"
            role="alert"
            data-testid="unreadable-head-lock"
            data-head={drawing.unreadableHead.head}
            data-latest={drawing.unreadableHead.latest}
          >
            {humanizeError(drawing.unreadableHead.message)}
            {!drawing.unreadableHead.pending ? (
              <button type="button" className="chip-act" onClick={drawing.actions.retryUnreadableHead} disabled={drawing.refreshing} title={drawing.refreshing ? 'The drawing is loading. Please wait.' : undefined}>
                {drawing.refreshing ? 'Reading the version chain…' : 'Retry loading'}
              </button>
            ) : null}
          </div>
        )}
        {drawing.refreshFailure && (
          <div className="inline-error tc-refresh-failure" role="alert">
            Couldn’t refresh the viewer. The previous version is still shown.
            <button type="button" className="chip-act" onClick={drawing.actions.retryRefresh} disabled={drawing.refreshing} title={drawing.refreshing ? 'The drawing is loading. Please wait.' : undefined}>
              {drawing.refreshing ? 'Refreshing…' : 'Retry'}
            </button>
          </div>
        )}
        <div className="tc-rail-note">
          <span>The request, approval, job, drawing, and version history remain in this scene.</span>
        </div>
        {jobRunning && (
          <div className="tc-running" role="status">
            <span className="dot live pulse" />
            <span>{jobProgress || jobStatus || 'Running tool'}</span>
            {jobElapsedMs != null && <b>{(jobElapsedMs / 1000).toFixed(1)}s</b>}
          </div>
        )}
        <div data-testid="catalog-run-result">
          {platform.quota.visible && (
            <QuotaCard
              kind={platform.quota.visible.kind}
              message={platform.quota.visible.error?.message}
              remaining={platform.usage?.cap?.remaining}
              tier={jobResult?.tier || platform.entitlements?.tier}
              limit={platform.quota.visible.limit}
              used={platform.quota.visible.used}
              onAction={() => setRightView('trust')}
            />
          )}
          {jobResult?.degraded_mode && (
            <DegradedBanner source="toolcast" reason={jobResult.degraded_reason || jobResult.result?.degraded_reason || jobResult.result?.reason} />
          )}
          <ResultPanel
            running={jobRunning}
            error={jobError}
            result={jobResult}
            tool={selectedCatalogTool}
            onRetry={lastConfirmedRunRef.current ? retryCatalogRun : undefined}
          />
          {jobResult && (
            <div className="tc-result-details">
              <button type="button" className="chip-act" onClick={() => openResultDetails()}>Details</button>
            </div>
          )}
        </div></>}
        {/* The rightView gate lives on the frame's `jobRail` prop above, so
            this slot renders the rail exactly when this tab is showing.
            Slice 13a: JobInbox joins the same right-spine column (`.rail-col`,
            styles.css), gated by the same `frame.jobRail` presence as the
            rail itself — see SurfaceFrame.Inbox. Slice 11a (merged, #1013)
            is already inside this stack too: BuildQueueCard renders as the
            rail's own per-record rows (components/JobRail.jsx), not a
            separate sibling here. */}
        <div className="rail-col">
          <SurfaceFrame.JobRail />
          <SurfaceFrame.Inbox />
        </div>
        {versionsMounted && rightView === 'versions' && (
          <div className="tc-version-panel" role="region" aria-label="Version history">
            <div className="tc-panel-heading">
              <span>Version history</span>
              <button type="button" onClick={drawing.actions.loadHistory}>Refresh</button>
            </div>
            {/* Slice 6a: the preview strip and the rows come from the ONE
                primitive /app's drawer renders (components/VersionList.jsx).
                The `tab` skin is this surface's markup unchanged — same
                testids, same classes — plus the delta and provenance chips
                the drawer already had. */}
            <VersionPreviewStrip
              variant="tab"
              version={drawing.previewing?.version ?? null}
              onBackToHead={drawing.actions.backToHead}
            />
            {(() => {
              const rows = Array.isArray(drawing.history?.versions) ? drawing.history.versions : []
              const versionState = describeListState({
                noun: 'versions',
                loading: drawing.historyLoading,
                loaded: !drawing.historyLoading && !drawing.historyError,
                error: drawing.historyError ? panelErrorText(drawing.historyError) : null,
                errorStatus: drawing.historyErrorStatus,
                totalCount: rows.length,
                visibleCount: rows.length,
                sentences: {
                  loading: 'Loading versions...',
                  noAccess: 'You do not have access to version history for this drawing.',
                  failed: drawing.historyError ? panelErrorText(drawing.historyError) : 'Could not load versions. Try again.',
                  filtered: 'No versions match your filter.',
                  empty: 'No versions yet.',
                },
                actions: {
                  loading: 'Retry',
                  noAccess: 'Retry',
                  failed: 'Retry',
                  filtered: 'Clear filter',
                  empty: 'Refresh',
                },
              })
              if (versionState?.kind === 'loading') {
                return <div className="tc-panel-note" role="status" data-list-state="loading">{versionState.sentence}</div>
              }
              if (versionState?.kind === 'no-access') {
                return (
                  <div className="tc-panel-error" role="alert" data-list-state="no-access">
                    <span>{versionState.sentence}</span>{' '}
                    <button type="button" className="chip-act" onClick={drawing.actions.loadHistory}>{versionState.actionLabel}</button>
                  </div>
                )
              }
              if (versionState?.kind === 'failed') {
                return (
                  <div className="tc-panel-error" role="alert" data-list-state="failed">
                    <span>{versionState.sentence}</span>{' '}
                    <button type="button" className="chip-act" onClick={drawing.actions.loadHistory}>{versionState.actionLabel}</button>
                  </div>
                )
              }
              if (versionState?.kind === 'empty') {
                return (
                  <div className="tc-panel-note" data-list-state="empty">
                    <span>{versionState.sentence}</span>{' '}
                    <button type="button" className="chip-act" onClick={drawing.actions.loadHistory}>{versionState.actionLabel}</button>
                  </div>
                )
              }
              return null
            })()}
            <VersionList
              variant="tab"
              versions={drawing.history?.versions}
              head={drawing.head}
              previewingVersion={drawing.previewing?.version ?? null}
              onPreview={drawing.actions.previewVersion}
              restore={{
                run: recoverHistoricalVersion,
                mode: drawing.unreadableHead ? 'recover' : 'restore',
                // In PUBLIC_DEMO, restore uses the local mock exactly like recovery
                // and never issues a server request, so guests may restore here.
                // Eligibility is a convenience gate only; restore_version's server checkout fence
                // is the authority and denies missing capability with 403: Checkout capability required.
                eligible: (_row, isHead) => sessionReady && !isHead,
                disabled: Boolean(drawing.unreadableHead?.pending),
              }}
              rewind={{
                // S23: an agent-made head gets Rewind, which is the bar's
                // Undo under the same blocks as the bar's Undo chip.
                run: () => undo(),
                disabled: Boolean(busy || jobRunning || drawing.versionBusy || previewLocked || !canUndo),
              }}
            />
          </div>
        )}
        {rightView === 'trust' && (
          <div className="tc-trust-panel">
            <div className="tc-panel-heading">
              <span>Service trust</span>
              <button type="button" onClick={platform.actions.refreshAll} disabled={platform.healthLoading || platform.usageLoading || platform.entLoading || platform.grantLoading} title={platform.healthLoading || platform.usageLoading || platform.entLoading || platform.grantLoading ? 'Account information is refreshing. Please wait.' : undefined}>
                {platform.healthLoading ? 'Refreshing' : 'Refresh'}
              </button>
            </div>
            {platform.healthStatus.degraded && (
              <div className="banner" role="status">
                <b>Backend degraded</b>
                <span className="banner-rest"> {platform.health?.aps_live === false ? 'Cloud execution is unavailable.' : 'The backend health check reports degraded operation.'} Read the result notice before relying on fallback output.</span>
                <span className="banner-since">clears after a healthy refresh</span>
              </div>
            )}
            {!platform.healthLoading && !platform.health && (
              <div className="tc-panel-note" role="status">Health details are unavailable. Existing results remain visible.</div>
            )}
            <div className="tc-trust-row"><span>Backend</span><b>{platform.healthStatus.status}</b></div>
            <div className="tc-trust-row"><span>Claude account</span><b>{platform.grant?.linked ? `linked${platform.grant.kind ? ` · ${platform.grant.kind}` : ''}` : 'not linked'}</b></div>
            {/* The usage LEDGER (showcase #2): /api/usage has always returned
                today/total/cap - the UI rendered one number and dropped the
                rest. Every row below is a field the endpoint already ships;
                absent fields render 'unknown', never a fabricated zero. The
                cap bar is a REAL percentage (house rule: width = real % only).
                The agent-turn sub-ledger lands with the W3 agent-trace work. */}
            {platform.usage ? (
              <div data-testid="usage-ledger">
                <div className="tc-trust-row"><span>Runs today</span><b>{platform.usage.today?.runs ?? 'unknown'}</b></div>
                <div className="tc-trust-row"><span>Spend today</span><b>{typeof platform.usage.today?.usd_est === 'number' ? `$${platform.usage.today.usd_est.toFixed(3)}` : 'unknown'}</b></div>
                <div className="tc-trust-row"><span>Runs total</span><b>{typeof platform.usage.total?.runs === 'number' ? platform.usage.total.runs.toLocaleString() : 'unknown'}</b></div>
                <div className="tc-trust-row"><span>Spend total</span><b>{typeof platform.usage.total?.usd_est === 'number' ? `$${platform.usage.total.usd_est.toFixed(2)}` : 'unknown'}</b></div>
                {platform.usage.cap?.enabled && typeof platform.usage.cap.remaining === 'number' && typeof platform.usage.cap.usd_cap === 'number' && platform.usage.cap.usd_cap > 0 ? (
                  <div className="tc-trust-row tc-usage-cap">
                    <span>Cap ${platform.usage.cap.usd_cap.toFixed(2)}</span>
                    <b>
                      ${platform.usage.cap.remaining.toFixed(2)} left
                      <span className="strip-bar tc-usage-bar" aria-hidden="true">
                        <i style={{ width: `${Math.min(100, Math.max(0, (1 - platform.usage.cap.remaining / platform.usage.cap.usd_cap) * 100))}%` }} />
                      </span>
                    </b>
                  </div>
                ) : (
                  <div className="tc-trust-row"><span>Cap</span><b>{platform.usage.cap?.enabled === false ? 'no cap configured' : (typeof platform.usage.cap?.remaining === 'number' ? `$${platform.usage.cap.remaining.toFixed(2)} left` : 'unknown')}</b></div>
                )}
              </div>
            ) : (
              <>
                <div className="tc-trust-row"><span>Runs today</span><b>unknown</b></div>
                <div className="tc-trust-row"><span>Spend remaining</span><b>unknown</b></div>
              </>
            )}
            <SurfaceFrame.Entitlement at="inline" />
            <ClaudeAccountPanel
              mock={transportMock}
              grant={platform.grant}
              loading={platform.grantLoading}
              busy={platform.grantBusy}
              error={platform.grantErr}
              open={claudeOpen}
              onToggle={setClaudeOpen}
              onLink={platform.actions.linkClaude}
              onRefresh={platform.actions.loadGrant}
              onUnlink={platform.actions.unlinkClaude}
            />
            {/* Standardization slice 8c: the Link-a-service drawer sits in
                the rail column (aside.tc-rail-r), beside the account trigger
                it is modeled on, never inside the drawing window's
                overlay-card region. */}
            <SurfaceFrame.Integrations />
          </div>
        )}
        {rightView === 'view' && (
          <div className="tc-view-panel">
            <div className="tc-panel-heading">
              <span>Drawing view</span>
              <button type="button" onClick={onFitDrawing}>Fit</button>
            </div>
            <Legend
              layers={drawing.shown?.layers || []}
              counts={layerCounts}
              colorForLayer={() => '#96a0ac'}
              visibleLayers={drawing.visibleLayers}
              onToggle={toggleLayer}
              onSetVisibleLayers={drawing.actions.setVisibleLayers}
            />
            <SelectionReadout selection={selection} onDeselect={() => onSelectedHandleChange?.(null)} />
            {sculpture && (
              <div className="tc-camera-controls" data-testid="camera-controls">
                Drag to orbit · right-drag to pan · scroll to zoom
              </div>
            )}
          </div>
        )}
        </div>
        <div className="tc-rail-foot"><span className="tc-link muted">{PROOF_MODE ? (phase === 'complete' || phase === 'undone' ? 'Cat oracle, sitting-v1' : 'Contract proof, no APS claim') : 'Tool results appear here'}</span>
          <button type="button" className="chip-act tc-account-details" onClick={openAccountDetails}>Account details</button>
        </div>
      </aside>

      {/* Slice 4a: the command well is the frame's `commandBar` render
          prop (commandBarBlock above), so slice 5 has one seat to unify.
          Slice 8a round 3 wires the secretRefusal notice + Send-anyway
          override at that same declaration, not here. */}
      <SurfaceFrame.CommandBar />

      <div className={`tc-caption${focusView ? ' tc-focus-hidden' : ''}`} data-cast="tool">
        {PUBLIC_DEMO
          ? 'Interactive local demo: sample drawing and client-side tools. No cloud data changes.'
          : PROOF_MODE
            ? 'Deterministic browser proof. This surface does not claim a live Claude or APS run.'
          : sessionReady ? 'Your drawing and tool results stay together in this workspace.' : 'Sign in to connect your workspace, or explore the sample drawing.'}
      </div>

      {/* The Result panel has its own object-navigation announcements. Keep
          the separate run channel quiet until there is run state to announce. */}
      <LiveRegion
        role="status"
        live={jobRunning || jobResult || jobError ? 'polite' : 'off'}
        visuallyHidden={HIDE_WITH_CLASS}
        atomic
        label="Run status announcements"
      >
        {jobRunning
          ? `Running ${selectedCatalogTool?.name || currentJob?.tool || 'tool'}`
          : jobResult?.ok
            ? `${jobResult.tool || 'Tool'} complete`
            : jobResult?.error ? humanizeError(jobResult.error) : ''}
      </LiveRegion>
      <SurfaceFrame.Toast />
      <SurfaceFrame.ContextMenu />
      <DetailsDrawer data={drawer} onClose={closeDetails} />
      {opsOpen && (
        <div className="drawer-layer tc-ops-layer">
          <OpsDrawer onDismiss={() => setOpsOpen(false)} />
        </div>
      )}
      {stageBranch === 'cad' && tourOn && sessionReady && (
        <DemoTour
          steps={UNIFIED_TOUR_STEPS}
          // Slice 4b: the stage's declared anchors for this surface (step id
          // -> data-tour id), null where the stage declares no tour. The step
          // array above is untouched; the contract carries the anchor map.
          anchors={surfaceSlots.tourAnchors?.stage ?? null}
          index={tourIndex}
          onIndexChange={moveTour}
          onCannedPrompt={runTourPrompt}
          onExit={exitTour}
          landed={UNIFIED_TOUR_STEPS[tourIndex]?.id === 'request'
            ? phase === 'proposal'
            : UNIFIED_TOUR_STEPS[tourIndex]?.id === 'approval'
              ? phase === 'complete'
              : true}
          busy={routing || busy || jobRunning}
          bannerTitle="Leaf operator walkthrough"
          bannerSubtitle="One scene for request, approval, job, drawing, version, and trust."
        />
      )}
      {!tourOn && sessionAuthRequired && !sessionWasActiveThisPageLoad && (
        // Mounted independent of the scene so the data-cast choreography can
        // fade it with the other tool panes (a mount gated on `active` pops
        // in over the fading landing scene and unmounts without the exit
        // fade). The scene CSS + SiteRoot's inert sweep hide it off-scene;
        // sceneActive only gates its document listeners.
        <FirstRunCoach
          signedIn={platformSession.status === 'active'}
          active={!focusView}
          sceneActive={active}
        />
      )}
      </>
      ) : (
        <SurfaceFrame.Frame />
      )}
    </>
    </SurfaceFrame>
  )
}
