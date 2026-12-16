// ---------------------------------------------------------------------------
// THE SURFACE FRAME (standardization slice 4a, docs/convergence/
// SURFACE-CONTRACT.md). ONE component both scenes mount — App.jsx (the
// console) and site/ToolCast.jsx (the stage) — that owns every shell-chrome
// decision the two scenes used to hand-roll twice, each from its own copy of
// the same predicate.
//
// ZERO VISUAL CHANGE is the hard contract of this slice. That is what dictates
// the shape below, so read this before proposing a "simpler" monolith:
//
//   The six shared shell elements do NOT sit next to each other in either
//   scene. In App.jsx today the tabs are inside <main> (App.jsx:2868), the
//   product frame right after it (:2898), the entitlement panel ~480 lines
//   later at the end of <main> (:3376) or inside the properties dock (:3263),
//   the toast in a sibling div (:3502), the job rail a sibling of THAT
//   (:3505), and the drafting toggles inside <footer> (:3578). ToolCast is
//   scattered the same way (:1422, :1759, :1893, :2040, :2139). A single
//   <SurfaceFrame> element that RENDERED all six in one place would move every
//   one of them to a new depth and a new order, which is a DOM rewrite, not a
//   refactor, and the one-shell byte-identity rows would be right to fail it.
//
// Online, SurfaceFrame contributes NO DOM of its own. S6 adds one condition
// banner while offline, docked below the scene's header. It is a provider that each
// scene mounts ONCE around its whole tree, carrying the normalized prop
// contract, plus a set of SLOTS the scene mounts where that element already
// stands. The gates move; the elements do not. What this buys is exactly what
// the slice is for: every chrome decision for both scenes is stated once, in
// this file, read off the Surface Contract, and a seventh consumer gets it
// right by mounting a slot instead of by copying a predicate.
//
// House rule inherited from slice 2 and pinned by src/site/surfaceGates.test.js:
// nothing here compares a surface id to a string literal. Every gate reads a
// declared slot off surfaceContract(activeSurface).
// ---------------------------------------------------------------------------
import { createContext, lazy, Suspense, useContext, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import ConnectionBanner from '../components/ConnectionBanner.jsx'
import ConversationListComponent from '../components/ConversationList.jsx'
import { useDockController } from '../components/DockController.jsx'
import EntitlementGate from '../components/EntitlementGate.jsx'
import JobInboxComponent from '../components/JobInbox.jsx'
import JobRailComponent from '../components/JobRail.jsx'
import LinkServiceDrawer from '../components/LinkServiceDrawer.jsx'
import LinkDeviceDrawer from '../components/LinkDeviceDrawer.jsx'
import ProductSurfaceTabs, { ProductSurfaceFrame } from '../components/ProductSurfaceTabs.jsx'
import { useStoppedJobIds } from '../lib/stopOwner.js'
import ToastComponent from '../components/Toast.jsx'

import { currentJobCountsAsRunning, runningBuildCount } from '../lib/buildQueue.js'

import { StatusToggles } from './DrawingCockpit.jsx'
import { useContinuityPublish } from './continuityStore.js'
import { useSurfaceContract } from './useSurfaceContract.js'

// Undefined (not null) is the "no provider" sentinel: a slot mounted outside a
// frame renders nothing rather than throwing into the scene's tree. Fails
// closed on every slot, by construction, with one branch.
const SurfaceFrameContext = createContext(undefined)

/**
 * The frame's normalized view of its scene. Read by the slots below; exported
 * for the slices that grow this contract (4b's continuity hoist reads
 * `session` and `workspaceProject` from here). Returns undefined outside a
 * provider — every caller must treat that as "render nothing".
 */
export function useSurfaceFrame() {
  return useContext(SurfaceFrameContext)
}

// `scene` is the ONE discriminator the frame reads for console/stage — an
// explicit, required declaration, never inferred from whether some other prop
// happens to be truthy. Inferring it from `posture` (the console passes one,
// the stage passes null) used to fall OPEN: a caller that forgot to pass
// posture, or passed it as `undefined` by a typo, silently read as "stage"
// instead of failing. A wrong scene is a programming error the frame can
// catch on every render of every test that mounts it, so validateScene throws
// instead of guessing.
const VALID_SCENES = new Set(['console', 'stage'])

function validateScene(scene) {
  if (VALID_SCENES.has(scene)) return
  throw new Error(
    `SurfaceFrame: scene must be 'console' or 'stage', got ${JSON.stringify(scene)}. `
    + 'Every mount declares which shell it is; this is not a runtime condition '
    + 'to render around, and console.error-then-continue would let the frame '
    + "resolve every console/stage gate against the WRONG scene's rules.",
  )
}

const isConsole = (frame) => frame?.scene === 'console'

// Fail closed: a slot whose frame is missing, or whose surface record cannot
// be resolved, renders nothing instead of throwing. `surfaceContract` already
// normalizes an unknown id to the default surface, so this only ever catches a
// slot mounted outside a provider.
function useSlot() {
  const frame = useSurfaceFrame()
  if (!frame) return null
  return frame
}

/**
 * SurfaceFrame — mounted ONCE per scene, wrapping that scene's whole tree.
 * Online, renders a context provider and its children: no element, no wrapper
 * div, no fragment boundary that React can observe in the DOM. Offline adds
 * one self-clearing connection banner below the shell header.
 *
 * Prop contract (slice 4a spec §4a). Each scene aliases its local names at
 * this call boundary — ToolCast's `platformSession` -> `session`,
 * `capabilityCatalog` -> `catalog` — so the frame never learns a scene's
 * private vocabulary:
 *
 *   scene             REQUIRED. 'console' | 'stage' — App.jsx passes
 *                     'console', ToolCast.jsx passes 'stage'. The one
 *                     declared discriminator every console/stage gate below
 *                     reads; anything else throws (see validateScene above).
 *   activeSurface     the declared surface id driving every gate below
 *   states            productSurfaceStates() result for the tabs
 *   catalog           the ONE tenant capability catalog (F-7)
 *   catalogError      its load error, or null
 *   workspaceProject  derived project state for the tabs and the frame
 *   onSelect          tab selection handler
 *   onCreateProject   the frame's create affordance
 *   projectSlot       the element a surface's contract.chrome.projectSlot
 *                     mounts inside the frame (the caller builds it, because
 *                     only the caller has the env flags and the contract)
 *   session           the platform session; carried for 4b's continuity hoist,
 *                     read by no slot in 4a (declared, not guessed)
 *   posture           console only: { studio, navExpanded, onNavExpand,
 *                     wideViewport, jobRailExpanded, onJobRailExpand,
 *                     onJobRailCollapse }. NULL on the stage, which is the
 *                     console/stage discriminator. `studio` is the truthiness
 *                     of App's useStudioGround() portal: every console gate
 *                     below is ANDed with it exactly as App.jsx does today,
 *                     so a rail-OFF build renders the old shell untouched.
 *   entitlement       { tier, entitlements, loading, mock, placement } where
 *                     placement is 'inline' | 'docked' — the ONE declaration
 *                     of where the gate renders, replacing the two scenes'
 *                     copies of `studioGround && drafting && wideViewport`
 *   commandBar        render prop (or node): App's PromptBox, ToolCast's
 *                     .tc-bar block, until slice 5 unifies them
 *   jobRail           { mock, jobs, currentJob, inflight, reattaching,
 *                      onSelectJob, builds?, buildFeed?, staleResults?,
 *                      onDismissStale?, pendingRun?, onResumePendingRun?,
 *                      onDiscardPendingRun? } or null. The stage gates its own
 *                      `rightView === 'jobs'` OUTSIDE the frame by passing
 *                      null, so the frame never assumes rightView exists.
 *                      Slice 11a: `builds` is the validated GET /api/builds
 *                      list (useBuildQueue); the rail hosts every lane's
 *                      BuildQueueCard from it, and the Builds slot below
 *                      counts its open work into the toolbar badge.
 *                      W6-E01: `buildFeed` is { status, dropped, onRetry }
 *                      from useBuildQueue; the rail says when that list is
 *                      stale or paused by sign-in. The badge never reads it.
 *                      solar-parity-017: `staleResults`, `onDismissStale`,
 *                      `pendingRun`, `onResumePendingRun` and
 *                      `onDiscardPendingRun` (optional, from useJobController)
 *                      list results that finished after a newer run started
 *                      and the run kept across a sign-in expiry.
 *   toast            { toast, onDone }
 *   conversations     slice 6b. { activeSessionId, onResume, label } or null.
 *                     The CONTRACT decides WHETHER the list mounts
 *                     (contract.conversations.scope !== null); the scene
 *                     supplies only what a scene can know — which conversation
 *                     is open, and what to do when the user resumes another.
 *                     Null means "this scene mounts no conversation list" and
 *                     the slot renders nothing, the same fail-closed posture
 *                     jobRail already has
 *   integrations      standardization slice 8c. { mock, servers, loading,
 *                     busy, error, open, onToggle, onRegister, onConnect,
 *                     onHealth, onUnlink } or null. THE gate is the declared
 *                     slot (`contract.integrations?.link === 'standard-flow'`),
 *                     same posture as `conversations`: null means this scene
 *                     mounts no Link-a-service drawer and the slot renders
 *                     nothing, fail-closed twice in a row (no frame, no
 *                     declared slot) before ever reaching the wiring.
 *   signedIn/onSignOut  the AccountSignOut beside the tabs (the stage passes
 *                     them; the console's sign-out lives in its own header
 *                     today). Slice 4b: published to the ContinuityStore
 *                     with workspaceProject / catalog / activeSurface, never
 *                     handed to the tabs
 *
 * The context value is rebuilt each render, exactly like the props objects it
 * replaces. Its only consumers are the slots below, which are already inside
 * the scene's render, so this adds no work a re-render did not already do.
 */
export default function SurfaceFrame({
  scene,
  activeSurface,
  // Slice 7b: fetches the tenant's surface-config overlay (see `contract`
  // below). Defaults to `true` (no network call) so a test or a bare mount
  // that never learns about the overlay renders byte-identical to before
  // instead of racing an unmocked fetch; both real scenes pass their own
  // live mock flag explicitly (App.jsx `mock`, ToolCast.jsx `transportMock`).
  mock = true,
  states = null,
  catalog = null,
  catalogError = null,
  workspaceProject = null,
  onSelect = null,
  onCreateProject = null,
  projectSlot = null,
  boardPresentation = false,
  studioPresentation = false,
  studioShell = false,
  headingRef = null,
  session = null,
  posture = null,
  entitlement = null,
  commandBar = null,
  jobRail = null,
  toast = null,
  conversations = null,
  integrations = null,
  devices = null,
  signedIn = false,
  onSignOut = null,
  // Slice 9b. Whatever ladder fields the scene can supply for a registry
  // action's `when(ctx)` (hasDrawing, hasVersions, canUndo, ... — see
  // actionRegistry.js). `{}` is a real, honest ctx: every gated row reads
  // its worst-case reason from it rather than a fabricated "available".
  contextMenuCtx = {},
  children = null,
}) {
  validateScene(scene)
  // Slice 4b: the frame is the ONE publisher of the continuity snapshot for
  // its scene. SiteRoot's ContinuityStore renders the rail and the sign-out
  // from what is published here, and the Tabs slot below adopts them into
  // the nav, so neither scene passes those four props any further down. A
  // no-op outside a store (fails closed, never throws).
  useContinuityPublish({ activeSurface, workspaceProject, catalog, signedIn, onSignOut })
  const value = {
    scene,
    activeSurface,
    mock,
    // The declared slots for this surface, resolved once per render and shared
    // by every slot below, so two slots can never read two different records.
    // Slice 7b: reads the tenant's surface-config overlay through the hook;
    // byte-identical to `surfaceContract(activeSurface)` for a tenant with no
    // overlay (useSurfaceContract's own contract).
    contract: useSurfaceContract(activeSurface, mock),
    states,
    catalog,
    catalogError,
    workspaceProject,
    onSelect,
    onCreateProject,
    projectSlot,
    boardPresentation,
    studioPresentation,
    studioShell,
    headingRef,
    session,
    posture,
    entitlement,
    commandBar,
    jobRail,
    toast,
    conversations,
    integrations,
    devices,
    signedIn,
    onSignOut,
    contextMenuCtx,
  }
  return (
    <SurfaceFrameContext.Provider value={value}>
      {children}
      {/* Full Studio (console) routes offline into ConditionBanner via lib/conditions.js.
          Stage (ToolCast) keeps ConnectionBanner directly. */}
      {!isConsole(value) && (
        <ConnectionBanner
          headerSelector=".stage-root .tc-product-nav"
          cast="tool"
        />
      )}
    </SurfaceFrameContext.Provider>
  )
}

// --- slots -----------------------------------------------------------------
// Each slot renders EXACTLY the element its scene renders today, with the same
// props, so the rendered subtree is byte-identical. The line citations are the
// pre-slice-4a source each slot replaces.

/**
 * ProductSurfaceTabs. App.jsx:2868-2873 / ToolCast.jsx:1422-1430.
 *
 * Slice 4b: the rail and the sign-out are no longer props of the tabs. The
 * frame publishes `workspaceProject` / `catalog` / `signedIn` / `onSignOut` to
 * the ContinuityStore (see the useContinuityPublish call in SurfaceFrame),
 * and the tabs adopt the store's host node, so the DOM under the nav is
 * unchanged while its owner now outlives the scene.
 */
function Tabs() {
  const frame = useSlot()
  // Fail closed: the tabs index `states[surface.id]` for all four surfaces, so
  // a missing table is a broken caller, not an empty tab bar to render anyway.
  if (!frame || !frame.states || typeof frame.states !== 'object') return null
  return (
    <ProductSurfaceTabs
      activeSurface={frame.activeSurface}
      states={frame.states}
      onSelect={frame.onSelect}
      mock={frame.mock}
    />
  )
}

/**
 * ProductSurfaceFrame, under its declared slot.
 *
 * The console gate is `contract.chrome.productFrame` (App.jsx:2898). The stage
 * takes the frame for its declared frame branch and for the declared
 * ios-surface project slot when productFrame is true. This closes D1: the
 * stage's iOS ship lane now fills the frame's project slot. Every term is a
 * declared slot, never a surface id.
 */
function Frame() {
  const frame = useSlot()
  if (!frame || !frame.states || typeof frame.states !== 'object') return null
  const declared = isConsole(frame)
    ? frame.contract.chrome.productFrame
    : frame.contract.chrome.stageBranch === 'frame'
      || (frame.contract.chrome.productFrame === true && frame.contract.chrome.projectSlot === 'ios-surface')
  if (!declared) return null
  if (isConsole(frame) && frame.studioShell && frame.contract.chrome.shell === 'cockpit') {
    const project = frame.workspaceProject
    return (
      <section id="product-surface-panel" className="studio-profile-info" role="tabpanel" aria-labelledby={`product-surface-tab-${frame.activeSurface}`}>
        <details>
          <summary>{frame.contract.ground === 'device-stage' ? 'iOS readiness' : 'Project summary'}</summary>
          <p>{project?.kind === 'project' ? project.label : 'No project open'}</p>
          {project?.drawingName && <p>Drawing: {project.drawingName}</p>}
          {frame.projectSlot}
          <Entitlement at="inline" />
          {frame.catalogError && <p role="status">{frame.catalogError}</p>}
        </details>
      </section>
    )
  }
  return (
    <ProductSurfaceFrame
      activeSurface={frame.activeSurface}
      states={frame.states}
      catalog={frame.catalog}
      catalogError={frame.catalogError}
      workspaceProject={frame.workspaceProject}
      onCreateProject={frame.onCreateProject}
      projectSlot={frame.projectSlot}
      boardPresentation={frame.boardPresentation}
      studioPresentation={frame.studioPresentation}
      mock={frame.mock}
      headingRef={frame.headingRef}
    />
  )
}

/**
 * EntitlementGate at the DECLARED placement. `at` names where this mount
 * stands; the gate renders only when the caller declared that placement.
 *
 * Console: the drafting surfaces host it in the properties dock's Plan section
 * (App.jsx:3263-3268) and everywhere else it renders at the end of <main>
 * (App.jsx:3376-3388) — one `studioGround && drafting && wideViewport`
 * predicate, spelled twice, now stated once as `placement`.
 * Stage: always inline, inside the trust panel (ToolCast.jsx:1893-1898).
 */
function Entitlement({ at = 'inline' }) {
  const frame = useSlot()
  const ent = frame?.entitlement
  if (!ent) return null
  if (ent.placement !== at) return null
  return (
    <EntitlementGate
      tier={ent.tier}
      entitlements={ent.entitlements}
      loading={ent.loading}
      mock={ent.mock}
      guest={ent.guest === true}
      studioPresentation={frame.studioPresentation}
    />
  )
}

/**
 * The scene's command bar. A render prop so the scene keeps ownership of its
 * own bar until slice 5 makes it one PromptBox everywhere; the frame's job in
 * 4a is only to own WHERE it stands, not what it is.
 */
function CommandBar() {
  const frame = useSlot()
  const bar = frame?.commandBar
  if (!bar) return null
  return typeof bar === 'function' ? bar() : bar
}

/**
 * JobRail, with the spine posture derived from the contract and the console's
 * posture. App.jsx:3505-3521 spelled this inline; the stage passes no posture
 * at all, so every spine prop resolves to the JobRail defaults and its render
 * is unchanged (ToolCast.jsx:1759-1766).
 *
 * `jobRail === null` renders nothing, which is how the stage keeps its
 * `rightView === 'jobs'` gate outside the frame.
 */
function JobRail() {
  const frame = useSlot()
  const rail = frame?.jobRail
  if (!rail) return null
  const posture = frame.posture
  // contract.rails.right === 'job-spine' is App's `jobSpine` (App.jsx:2314).
  const jobSpine = frame.contract.rails.right === 'job-spine'
  const studio = !!posture && !!posture.studio
  const spined = studio && jobSpine
  return (
    <JobRailComponent
      mock={rail.mock}
      jobs={rail.jobs}
      currentJob={rail.currentJob}
      inflight={rail.inflight}
      reattaching={rail.reattaching}
      onSelectJob={rail.onSelectJob}
      onRetryJob={rail.onRetryJob}
      loading={rail.loading}
      builds={rail.builds}
      buildFeed={rail.buildFeed}
      staleResults={rail.staleResults}
      onDismissStale={rail.onDismissStale}
      pendingRun={rail.pendingRun}
      onResumePendingRun={rail.onResumePendingRun}
      onDiscardPendingRun={rail.onDiscardPendingRun}
      hideWhenEmpty={rail.hideWhenEmpty === true}
      spine={spined && !!posture.wideViewport && !posture.jobRailExpanded}
      onExpand={spined ? posture.onJobRailExpand : undefined}
      onCollapse={spined && posture.jobRailExpanded ? posture.onJobRailCollapse : undefined}
    />
  )
}

/**
 * The running-count badge (slice 11a). Mounted in the console's document
 * band; renders ONLY where the contract declares a build card location
 * (`contract.builds.card`, null on sheets) AND there is open work to count,
 * so an idle shell is byte-identical to today's. The count is the same
 * number the job monitor's spine shows: the live jobs plus every open
 * record `builds` carries from the other lanes. A button when the rail is
 * collapsed to a spine (one click expands it), a status chip otherwise.
 */
function Builds() {
  const frame = useSlot()
  const dockController = useDockController()
  const stoppedJobIds = useStoppedJobIds()
  if (!frame || !frame.jobRail || !frame.contract.builds || !frame.contract.builds.card) return null
  const rail = frame.jobRail
  const jobs = Array.isArray(rail.jobs) ? rail.jobs : []
  const jobIsLive = (j) => (j.status === 'running' || j.status === 'submitted')
    && j.progress !== 'closed' && !stoppedJobIds.has(j.job_id)
  let count = jobs.filter(jobIsLive).length
  if (rail.currentJob && rail.currentJob.progress !== 'closed' && !stoppedJobIds.has(rail.currentJob.job_id)
    && currentJobCountsAsRunning(rail.currentJob, jobs)) count += 1
  count += runningBuildCount(Array.isArray(rail.builds) ? rail.builds.filter((r) => r.lane !== 'broker') : [])
  if (count === 0) return null
  const label = count === 1 ? '1 running' : `${count} running`
  const posture = frame.posture
  const minimizedInDock = dockController?.getPanelState('builds') === 'minimized'
  const spined = !!posture && !!posture.studio && frame.contract.rails.right === 'job-spine'
    && !!posture.wideViewport && !posture.jobRailExpanded && typeof posture.onJobRailExpand === 'function'
  if (spined || minimizedInDock) {
    return (
      <button
        type="button"
        className="builds-badge"
        data-testid="builds-badge"
        aria-label={`${label}: open the job monitor`}
        title="Open the job monitor"
        onClick={() => {
          if (minimizedInDock) dockController.restorePanel('builds')
          if (spined) posture.onJobRailExpand()
        }}
      >
        {label}
      </button>
    )
  }
  return (
    <span className="builds-badge" data-testid="builds-badge" role="status" aria-label={`${label} build${count === 1 ? '' : 's'}`}>
      {label}
    </span>
  )
}

/**
 * JobInbox (standardization slice 13a). Mounted beside SurfaceFrame.JobRail
 * in both scenes (the console's `.rail-stack` column in App.jsx, the stage's
 * `.rail-col` wrapper in ToolCast.jsx — styles.css owns both), gated
 * by the SAME `frame.jobRail` presence the rail itself reads: this slot
 * never invents its own surface predicate, it reads the one the frame
 * already carries. The console always passes a `jobRail` object; the stage
 * passes one only while `rightView === 'jobs'`, so the inbox tracks the
 * rail's own visibility exactly, on both scenes, with no new gate to keep in
 * sync. Reads the notification bus directly (lib/notifications.js) — no
 * prop threading, so it carries no scene-specific data through the frame at
 * all.
 */
function Inbox() {
  const frame = useSlot()
  if (!frame?.jobRail) return null
  const liveSession = frame.signedIn === true || frame.session?.status === 'active'
  // The scene's hide-when-empty choice for the rail column covers the inbox too.
  return (
    <JobInboxComponent
      hideWhenEmpty={frame.jobRail.hideWhenEmpty === true}
      mock={frame.mock === true}
      signedIn={liveSession}
      projectId={frame.devices?.projectId || null}
      workspaceProject={frame.workspaceProject}
      jobs={frame.jobRail.jobs}
      builds={frame.jobRail.builds}
      mcpServers={frame.integrations?.servers}
    />
  )
}

/** Toast. App.jsx:3502 / ToolCast.jsx:2040. */
function FrameToast() {
  const frame = useSlot()
  const toast = frame?.toast
  if (!toast) return null
  return <ToastComponent toast={toast.toast} onDone={toast.onDone} />
}

/**
 * The drafting status toggles. Console only, and only where the contract
 * declares a cockpit: App.jsx:3578 `studioGround && drafting`, where `drafting`
 * IS contract.chrome.cockpit since slice 2 (App.jsx:2309). The stage has no
 * cockpit band at all, so posture === null renders nothing here.
 */
function Cockpit() {
  const frame = useSlot()
  if (!frame || !isConsole(frame)) return null
  if (!frame.posture.studio || !frame.contract.chrome.cockpit) return null
  return <StatusToggles />
}

/**
 * ConversationList, beside the scene's ConversePanel (standardization slice
 * 6b). THE gate is the declared slot and nothing else:
 *
 *   contract.conversations.scope !== null
 *
 * `null` in the Surface Contract means UNDECLARED — the surface has no
 * conversation scope, which today is exactly the sheets arm (productSurfaces
 * `conversations: { scope: null }`, "no ConversePanel is mounted in this arm").
 * Every other surface declares 'drawing', so the list mounts on all of them,
 * on BOTH scenes, from this one predicate. Nothing here compares a surface id
 * to a string literal (the slice-2 house rule, pinned by surfaceGates.test.js).
 *
 * The list itself is UNSCOPED on purpose: the route lists the TENANT's
 * conversations newest-first, and each row carries its own `{kind, handle}`,
 * which is what the resume attaches by. Narrowing the mount to the surface's
 * current handle would reduce a `drawing` scope to the one row the shell is
 * already showing (session identity is UNIQUE per tenant+drawing), which is a
 * list of one. The declared kind is the GATE, not a filter.
 *
 * Fails closed twice, in order: no frame, no `conversations` prop from the
 * scene, no declared scope kind.
 */
function Conversations() {
  const frame = useSlot()
  const wiring = frame?.conversations
  if (!wiring) return null
  const declared = frame.contract.conversations
  if (!declared || declared.scope === null || declared.scope === undefined) return null
  return (
    <ConversationListComponent
      activeSessionId={wiring.activeSessionId || null}
      onResume={wiring.onResume || null}
    />
  )
}

/**
 * LinkServiceDrawer, standardization slice 8c. THE gate is the declared slot
 * and nothing else, the exact house rule Conversations above states:
 *
 *   contract.integrations?.link === 'standard-flow'
 *
 * Fails closed three times, in order: no frame, no `integrations` wiring
 * from the scene, no declared slot value. A surface that has not declared
 * the slot (today: 'sheets', a public chrome-free page with no session to
 * link a service FROM) renders nothing even if a scene mistakenly passed
 * wiring for it.
 */
// The console's activity rail is hidden and inert while Studio is closed.
// Ops needs these controls independently of that panel. Keep their state in
// the shared slot, but seat both triggers in this app's visible header.
function OpsIntegrationsSeat({ children }) {
  const anchor = useRef(null)
  const [host, setHost] = useState(null)
  useLayoutEffect(() => {
    setHost(anchor.current?.closest('.app')?.querySelector('header.top .who') || null)
  }, [])
  return <>
    <span hidden ref={anchor} />
    {host && createPortal(<span className="ops-integrations">{children}</span>, host)}
  </>
}

function Integrations({ triggerOnly = false } = {}) {
  const frame = useSlot()
  const wiring = frame?.integrations
  if (!wiring && !frame?.devices) return null
  const trigger = wiring?.workspaceIntegrationsEnabled === true && wiring.workspaceTrigger
  if (triggerOnly) return trigger ? <button type="button" className="integration-trigger"
    aria-expanded={trigger.open} onClick={trigger.toggle}>Integrations</button> : null
  if (frame.contract.integrations?.link !== 'standard-flow') return null
  // A scene may ask to leave the trigger out while nothing is linked (the
  // authoring demo profile); an open drawer always stays.
  const linkHidden = !!wiring && wiring.hideWhenEmpty === true && !wiring.open
    && !(Array.isArray(wiring.servers) && wiring.servers.length > 0)
  const controls = (
    <>
    {wiring && !linkHidden && <LinkServiceDrawer
      mock={wiring.mock}
      servers={wiring.servers}
      loading={wiring.loading}
      busy={wiring.busy}
      error={wiring.error}
      open={wiring.open}
      onToggle={wiring.onToggle}
      onRegister={wiring.onRegister}
      onConnect={wiring.onConnect}
      onRefresh={wiring.onRefresh}
      onHealth={wiring.onHealth}
      onUnlink={wiring.onUnlink}
    />}
    {frame.devices && <LinkDeviceDrawer
      key={frame.devices.projectId || 'no-project'}
      mock={frame.devices.mock}
      devices={frame.devices.devices}
      loading={frame.devices.loading}
      busy={frame.devices.busy}
      error={frame.devices.error}
      open={frame.devices.open}
      onToggle={frame.devices.onToggle}
      onEnroll={frame.devices.onEnroll}
      onRefresh={frame.devices.onRefresh}
      onCommand={frame.devices.onCommand}
      onGetCommand={frame.devices.onGetCommand}
      onAudit={frame.devices.onAudit}
      onRevoke={frame.devices.onRevoke}
      onRelayToken={frame.devices.onRelayToken}
      catalog={frame.devices.catalog}
      catalogLoading={frame.devices.catalogLoading}
      catalogError={frame.devices.catalogError}
      onLoadCatalog={frame.devices.onLoadCatalog}
    />}
    </>
  )
  return isConsole(frame) && frame.studioShell && frame.contract.ground === 'integrations'
    ? <OpsIntegrationsSeat>{controls}</OpsIntegrationsSeat>
    : controls
}

/**
 * ElementContextMenu (standardization slice 9b). THE gate is the declared
 * slot and nothing else: `contract.contextMenu` is a non-empty array of
 * element kinds. `[]` on a surface (today: every surface until this slice's
 * follow-ups populate it) mounts nothing, exactly the "if a surface declares
 * none, nothing mounts" rule the slice spec states. The mounted component
 * itself does not read `contract.contextMenu` — it answers ANY element
 * carrying `data-element-id` — so the per-surface kind list is enforced
 * HERE, at the one mount gate, not duplicated inside the menu.
 */
// Lazy: Radix's own dependency weight (~34 KB gz) has no place in the shell's
// FIRST paint when the menu itself renders nothing until a real right-click,
// Shift+F10 or long-press fires. `Suspense` falls back to null, never a
// spinner: there is no visible slot for one to occupy, and the trigger
// itself needs no bytes loaded before a pointer or key event asks for it.
const LazyElementContextMenu = lazy(() => import('../components/ElementContextMenu.jsx'))

function ContextMenuSlot() {
  const frame = useSlot()
  if (!frame) return null
  const kinds = frame.contract?.contextMenu
  if (!Array.isArray(kinds) || kinds.length === 0) return null
  return (
    <Suspense fallback={null}>
      <LazyElementContextMenu ctx={frame.contextMenuCtx} />
    </Suspense>
  )
}

// The slots are statics on the frame, not separate named exports: one import
// gives a scene the wrapper AND every slot, and `<SurfaceFrame.Tabs />` reads
// at the mount site as what it is. Each reference is a stable module-level
// function, so a surface switch re-renders these fibers and never remounts
// them — which is the F-8 never-remounts contract the continuity rail and the
// sign-out control beside ProductSurfaceTabs depend on (since slice 4b those
// two are owned by SiteRoot's ContinuityStore and adopted by the tabs, so the
// contract holds across the scene crossing as well).
SurfaceFrame.Tabs = Tabs
SurfaceFrame.Conversations = Conversations
SurfaceFrame.Integrations = Integrations
SurfaceFrame.Frame = Frame
SurfaceFrame.Entitlement = Entitlement
SurfaceFrame.CommandBar = CommandBar
SurfaceFrame.JobRail = JobRail
SurfaceFrame.Builds = Builds
SurfaceFrame.Inbox = Inbox
SurfaceFrame.Toast = FrameToast
SurfaceFrame.Cockpit = Cockpit
SurfaceFrame.ContextMenu = ContextMenuSlot
