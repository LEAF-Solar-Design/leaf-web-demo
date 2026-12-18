import './structural.css'
import { useCostMeter } from './useCostMeter.js'
import { CostMeterChip, CostMeterPanel } from './components/CostMeter.jsx'
import InviteAccept from './invites/InviteAccept.jsx'
import { projectEngineObservationBinding } from './lib/projectDrawingObservation.js'
import { planLabel } from './lib/planLabel.js'
import { useSolarGraphOverlay, SOLAR_OVERLAY_REASONS } from './solar/useSolarGraphOverlay.js'
import { solarOverlayCanvasIntake } from './solar/solarGraphOverlay.js'
import { withHiddenLayerDefaults } from './lib/hiddenLayers.js'
import './site/studioShell.css'
import './site/cadReview.css'
import './site/mobileSheet.css'
import './site/cadStatusBar.css'
import React, { useEffect, useLayoutEffect, useMemo, useRef, useState, useCallback, Suspense } from 'react'
import { createPortal, flushSync } from 'react-dom'
import { tourEntry } from './tourEntry.js'
import { track, setTourStep } from './telemetry.js'
import { useStudioGround } from './site/studioGround.js'
import useDrawingViewport from './site/useDrawingViewport.js'
import { STUDIO_DRAWING_OCCLUDERS } from './site/drawingOccluders.js'
import { ENVIRONMENT_OCCLUDERS, INERT_VALUE } from './site/WorkspaceEnvironment.jsx'
import { DrawingObjectsProvider, useDrawingObjects } from './site/DrawingObjectsContext.jsx'
import DrawingNavigationTools from './site/DrawingNavigationTools.jsx'
import DrawingOriginBridge from './site/DrawingOriginBridge.jsx'
import CadOverview from './site/CadOverview.jsx'
import { buildDrawingObjectIndex } from './lib/drawingObjectIndex.js'
import EngineObjectBridge from './cadedit/EngineObjectBridge.jsx'
import { useLeavingGround, useStudioTransition } from './site/useStudioTransition.js'
import SurfaceGrounds, { groundShowsDrawing } from './site/SurfaceGrounds.jsx'
import { useLabSurfaceStatus } from './lab/useLabSurfaceStatus.js'
import { useEstimatorSurfaceStatus } from './estimator/useEstimatorSurfaceStatus.js'
import { parseLabRoute } from './lab/labRoute.js'
import { cleanDrawingTitle, useRoute, useRouteTitle } from './site/router.js'
import { LiveAnnouncerProvider, useJobPhaseAnnouncements, usePoliteAnnouncer } from './lib/liveAnnouncements.js'
import { START_BOARD_COPY } from './site/startBoardCopy.js'
import { CockpitStatus, DraftingStatus, FootRegion, StatusTabs, ViewCluster, ViewerMeasure, drawingLayerNames, useViewNavigation } from './site/DrawingCockpit.jsx'
import { createViewHistory } from './lib/viewHistory.js'
// Slice 4a: the ONE shell wrapper both scenes mount, and the console nav
// rail it used to spell inline. Every shared chrome gate lives there now.
import SurfaceFrame from './site/SurfaceFrame.jsx'
import { useToastBus } from './lib/notifications.js'
import { requestNoticeVersionView, peekNoticeVersionView, takeNoticeVersionView } from './components/JobInbox.jsx'
import { createPreviewRunner, resolveVersionTransfer, MAX_TRANSFER_CHARS } from './lib/boardTransfer.js'
import NavRail from './site/NavRail.jsx'
import CockpitTopBand from './site/CockpitTopBand.jsx'
import DraftingRibbon from './site/DraftingRibbon.jsx'
import PropertiesDock, { drawingExtents, drawingPropertyName } from './site/PropertiesDock.jsx'
import { drawingHeaderName, drawingHeaderSource, editedDrawingFileName } from './site/drawingHeaderName.js'
import { familiesForSurface, familyMonogram } from './lib/surfaceRails.js'
import { byId, ladderListener, slashCommandHandlers } from './lib/actionRegistry.js'
import useEscapeOwner, { closeTopEscapeOwner, topEscapeOwnerId } from './lib/useEscapeOwner.js'
import { stopOwner, useStoppedBuildIds, useStoppedJobIds } from './lib/stopOwner.js'
import { reconcileBuildsFeed } from './lib/buildRecord.js'
import usePhoneDrawerEscape from './lib/usePhoneDrawerEscape.js'
import useDockRise from './lib/useDockRise.js'
import { REASONS, PROFILE_REASONS, RIBBON_RATIONALE, profileRibbonTabs, profileEntryTab, solarRouteStatus, solarRouteDisplay, solarRefusalEnvelope, routeErrorText, authorCluster, catalogClusters, catalogTabClusters, layersCluster, railCluster, versionCluster, viewCluster, referencePanels, referencePanelsForTab } from './lib/ribbonClusters.js'
import { isWriteTool } from './lib/toolRecord.js'
import { consumeIntegrationLink } from './lib/integrationLink.js'
import { STUDIO_DRAWERS } from './lib/studioDrawers.js'
import { formatCamParam, parse, pushOnOpen, readViewParam, useAsyncScope, useCameraViewParam, useStudioRoute, useViewParam, useViewParamSeat, writeRoute, writeViewParams } from './lib/urlState.js'
import { MISSING_OBJECT_MESSAGE, copyTextToClipboard, formatObjectLink, parseObjectLink, resolveObjectInDrawing } from './lib/objectLink.js'
import { readNavExpanded, writeNavExpanded } from './lib/navExpandedPreference.js'
import { get as getPreference, set as setPreference, subscribe as subscribePreferences } from './lib/preferences.js'
import { applyStudioTheme, readStudioTheme } from './lib/themePreference.js'
import { clearPendingViewRecordToken, peekPendingViewRecordToken, redeemViewRecordOnce, viewRecordCameraPose } from './lib/viewRecord.js'
import { useLoadingPhase } from './lib/loadingTiming.js'
import SolarToolForm from './solar/SolarToolForm.jsx'
import SolarSettingsForm from './solar/SolarSettingsForm.jsx'
import { ENV_SOLAR_SETTINGS_FORM } from './solar/flag.js'
import { canOpenSolarSettingsForm, catalogRunOverlays, solarSettingsFormChoice, solarSettingsLoaders, solarSettingsRunFeedback, solarSettingsScope } from './solar/solarSettingsWire.js'
import { ENV_SOLAR_FLOW_RAIL } from './solar/flag.js'
import { SOLAR_SETTINGS_TOOL_NAME } from './solar/solarSettingsWire.js'
import SolarFlowRail from './solar/SolarFlowRail.jsx'
import SolarFlowSeat from './solar/SolarFlowSeat.jsx'
import SolarWorkspaceTools, { ProjectLayoutPublicationTools } from './solar/SolarWorkspaceTools.jsx'
import { solarPublicationReceiptMatches } from './solar/solarProjectMaterializationClient.js'
import SolarStepEditor from './solar/SolarStepEditor.jsx'
import { DEFAULT_SOLAR_FLOW, MAX_FLOW_STEPS, admittedOverlays, solarFlowId, solarFlowRecordRun, solarFlowRunOutcome, solarFlowRunStatus, solarFlowRunsFor } from './solar/solarFlowModel.js'
import { resolvePublishedCatalogTool } from './site/publishedCatalogTool.js'
import { entityGeometry } from './lib/entityMetrics.js'
import { setCredentialMountAvailable } from './lib/secretGuardTransport.js'
import { loadDemoSolve } from './site/intakeCache.js'
import usePickerRegistry from './lib/usePickerRegistry.js'
import { useCatalogPublicationRefresh } from './lib/catalogPublications.js'
const DRAWER_FRAME_QUERY = '(max-width: 599px), (max-width: 1023px) and (min-height: 500px)'
const COARSE_PHONE_QUERY = '(max-width: 639px) and (pointer: coarse)'
// The 3D viewer drags in `three`; loading it lazily (mirroring the auth.js
// dynamic-import pattern) keeps first paint off the critical path.
const Viewer = React.lazy(() => import.meta.env.VITE_FULL_STUDIO_DWG_FIDELITY === '1'
  ? import('./drawingCanvas/StudioViewer.jsx')
  : import('./components/Viewer.jsx'))
const WORKSPACE_QUICK_BEFORE = Object.freeze([
  { id: 'new', label: 'New drawing', icon: 'new-file', disabled: true, reason: "Start a new drawing from the project board's Start button" },
  { id: 'quick-import-dxf', dataTool: 'quick-import-dxf', label: 'Open DXF', icon: 'open' },
  { id: 'quick-save-version', dataTool: 'quick-save-version', label: 'Save version', icon: 'save', disabled: true, reason: REASONS.noVersions },
  { id: 'quick-undo-edit', dataTool: 'quick-undo-edit', label: 'Undo edit', icon: 'undo', disabled: true, reason: REASONS.noVersions },
  { id: 'quick-redo-edit', dataTool: 'quick-redo-edit', label: 'Redo edit', icon: 'redo', disabled: true, reason: REASONS.noVersions },
])
const WORKSPACE_QUICK_AFTER = Object.freeze([
  { id: 'print', label: 'Print', icon: 'print', disabled: true, reason: "Printing isn't available yet" },
  { id: 'sep-1', kind: 'sep' },
  { id: 'quick-undo', label: 'Undo version', icon: 'undo', disabled: true, reason: REASONS.noVersions },
  { id: 'quick-redo', label: 'Redo version', icon: 'redo', disabled: true, reason: REASONS.noVersions },
])
import Legend from './components/Legend.jsx'
import ResultPanel from './components/ResultPanel.jsx'
import { requiresReconciliation } from './errorPresentation.js'
import DrawingDependencyReport from './components/DrawingDependencyReport.jsx'
import SelectionReadout from './components/SelectionReadout.jsx'
import ObjectProperties from './components/ObjectProperties.jsx'
import PromptBox, { shouldSkipPromptFocus } from './components/PromptBox.jsx'
import TermsAcceptance from './legal/TermsAcceptance.jsx'
import { DOCS_URL, PRIVACY_URL, TERMS_URL } from './legal/legal.js'
import DisplayPreferencesDialog from './components/DisplayPreferencesDialog.jsx'
import { BUILD_TOOL_STARTER } from './lib/starterPrompts.js'
import RoutePanel from './components/RoutePanel.jsx'
import ConditionBanner from './components/ConditionBanner.jsx'
import OperatorEntry from './components/operator/OperatorEntry.jsx'
import { EntitlementNotice } from './components/EntitlementGate.jsx'
import { CONDITION_PRIORITY, useCondition, useOnlineCondition } from './lib/conditions.js'
import OverlayDecisionCard from './components/OverlayDecisionCard.jsx'
import { useOverlay } from './useOverlay.js'
import AnnotationDecisionCard from './components/AnnotationDecisionCard.jsx'
import AnnotationPinsOverlay from './components/AnnotationPinsOverlay.jsx'
import AnnotationPinsPanel from './components/AnnotationPinsPanel.jsx'
import { useAnnotations } from './useAnnotations.js'
import { useAnnotationPins } from './useAnnotationPins.js'
import VersionHistory from './components/VersionHistory.jsx'
import * as mockVersions from './mock/mockVersions.js'
import ProjectSwitcher from './components/ProjectSwitcher.jsx'
import WorkspaceSummary from './components/WorkspaceSummary.jsx'
import CampaignPanel from './campaigns/CampaignPanel.jsx'
import ProjectWorkspaceControls, { useProjectWorkspaceLayout } from './components/ProjectWorkspaceControls.jsx'
import OpsDrawer from './components/OpsDrawer.jsx'
import CustomizePanel from './components/CustomizePanel.jsx'
import CheckoutControls from './components/CheckoutControls.jsx'
import CheckoutChip from './components/CheckoutChip.jsx'
import EscCap from './components/EscCap.jsx'
import ClaudeAccountPanel from './components/ClaudeAccountPanel.jsx'
import AddonsPanel from './components/AddonsPanel.jsx'
import CostTransparencyPanel from './components/CostTransparencyPanel.jsx'
import useTenantMcpRegistry from './useTenantMcpRegistry.js'
import useDeviceRegistry from './useDeviceRegistry.js'
import DirtyLeavePrompt from './components/DirtyLeavePrompt.jsx'
import { dirtyRegistry } from './lib/dirtyRegistry.js'
import { AccountSignOut } from './components/ProductSurfaceTabs.jsx'
import { deriveWorkspaceProjectState } from './site/workspaceProjectState.js'
import IosSurface from './ios/IosSurface.jsx'
import { useIosShipController } from './ios/useIosShipController.js'
import { shipLaunchReason, shipErrorSentence } from './lib/ribbonClusters.js'
import { ENV_IOS_SURFACE } from './ios/flag.js'
import CadEditSurface from './cadedit/CadEditSurface.jsx'
import EngineSessionProvider, { useEngineSessionContext, useEngineSessionOptional, REACH_STATE } from './cadedit/EngineSessionProvider.jsx'
import EngineRibbonClusters from './cadedit/EngineRibbonClusters.jsx'
// W4g-7b-03c-d: the dock's Color/Linetype/Lineweight rows portal into the
// slot below from a consumer INSIDE the provider (App itself sits outside
// it, so a hook call in App's own body always read null — the PR #1121
// proof finding this record fixes).
import EngineDockProperties from './cadedit/EngineDockProperties.jsx'
import CommandLineArmer from './cadedit/CommandLineArmer.jsx'
import CockpitEngineStatus from './site/CockpitEngineStatus.jsx'
import StatusModesBridge from './cadedit/StatusModesBridge.jsx'
import EngineDocumentView from './cadedit/EngineDocumentView.jsx'
import EngineHeadOpener, { holdsHeadDocument } from './cadedit/EngineHeadOpener.jsx'
import { createProjectDrawingEditor, projectDrawingEditorScopeKey } from './cadedit/projectDrawingEditor.js'
import { createProjectDrawingEditorTransport } from './api.js'
import SolarStarterOpener, { SOLAR_STARTER_EMPTY_INTAKE } from './cadedit/SolarStarterOpener.jsx'
import CanvasPointPicker from './cadedit/CanvasPointPicker.jsx'
import { COCKPIT_COMMAND_EVENT, parseDrawingCommand } from './lib/commandWords.js'
import { parsePointExpression } from './cadedit/pointExpression.js'
import { markInstant } from './lib/instant.js'
import { agentBannerFor } from './lib/agentBanner.js'
import { selectEntity } from './lib/selectEntity.js'
import { useSelectedObjectProperties } from './lib/useSelectedObjectProperties.js'
import { countEntitiesByLayer } from './lib/layerCounts.js'
import { countDrawingEntities, evaluateLargeDrawing } from './workers/drawingPrepareCodec.js'
import { ENV_CAD_EDIT } from './cadedit/flag.js'
import {
  DEFAULT_PRODUCT_SURFACE,
  PRODUCT_SURFACES,
  productSurfaceStates,
  productSurfaceFromSearch,
  searchForProductSurface,
  surfaceContract,
  surfaceGround,
  surfaceRailState,
  EXTERNAL_SURFACE_LINKS,
  profileSurfaceDisclaimer,
} from './site/productSurfaces.js'
import { useSurfaceContract } from './site/useSurfaceContract.js'
import { availabilityEnv, notYetAvailable, profileHidesChrome } from './site/studioAvailability.js'
import ProfileWelcome from './site/ProfileWelcome.jsx'
const AuthoringGuideDock = React.lazy(() => import('./demo/AuthoringGuideDock.jsx'))
import { fetchIosSurfaceStatus } from './ios/iosSurfaceStatus.js'
// `logout` is no longer imported here: the session controller owns ending a
// session (useSessionController defaults endSession to auth.js logout).
import { authConfigured, login as authLogin, isSignedIn, handleRedirectCallback, isAuthRedirectCallback, subscribeBeforeLogout } from './auth.js'
import { readActiveScope, subscribeActiveScope } from './auth/activeScope.js'
import IntegrationsPanel from './components/IntegrationsPanel.jsx'
import { JobIntegrationApproval } from './components/IntegrationApprovalCard.jsx'
import { consumeInvestorNotice, isInvestorSession } from './investorDemo.js'
import { serviceState } from './lib/serviceAuthSession.js'
import { shouldAutoDemo, explicitDemo } from './demoState.js'
import { humanizeError } from './errorHumanize.js'
import { classifyDrawingLoadFailure } from './drawing/loadFailure.js'
import { composeDiagnostics, collectRefusals, taskRevisionOf } from './diagnostics.js'
import { recentRequestFailures } from './api.js'
import { cadTimingRows } from './cadTimingPresentation.js'
import { describeLockHolder, getSessionHolderId } from './checkoutIdentity.js'
import { ensureProjectWriteCheckout, ensureWriteCheckout, runFailureMessage, writeLockRefusalMessage } from './lib/writeRunLock.js'
import {
  confirmRunIntent, createCatalogRunContext, createCatalogToolSnapshot, createRunIntentState,
  dismissRunIntent, drawingVersionForRun, mintCorrelationId, prepareCatalogRunParams, stageRunIntent,
} from './runIntent.js'
import useExit from './useExit.js'
import WorkspaceUsage from './components/WorkspaceUsage.jsx'
import DetailsDrawer, { ServiceStatus } from './components/DetailsDrawer.jsx'
import ShortcutSheet from './components/ShortcutSheet.jsx'
import WorkspaceSearchDialog from './components/WorkspaceSearchDialog.jsx'
import { modChord } from './lib/keys.js'
import TicketInbox, { openTicketInbox, openReportProblem } from './components/TicketInbox.jsx'
import StudioHelpHost from './components/StudioHelpHost.jsx'
import {
  config, authHeaders, getSessionIdentity, getSession, getTools, getCapabilities, runTool, runToolAsync, attachToJob,
  getJob, recordToEnvelope, publishStagedAuthor, getDrawingIntake, fetchInlineAuthoringFlags,
  getDrawingVersions, undoDrawing, redoDrawing, takeCheckout, releaseCheckout, nlPrompt,
  createOrg, listProjects, createProject, openProject, subscribeUnauthorized,
  saveEditedDrawingVersion,
  saveDrawingVersionPlan,
  fetchDrawingDxf,
  fetchSampleDxf,
  importUploadedDrawingVersion,
} from './api.js'
import { matchPrompt } from './mock/mockNlPrompt.js'
import { shouldStartTour } from './demo/tourEntry.js'
import DemoTour from './demo/DemoTour.jsx'
import { TOUR_STEPS, tourStepsForBuildAccess } from './demo/tourScript.js'
import { editFixture, pendingEditDemo, editFixtureV2 } from './mock/editFixture.js'
import { resumeHref } from './components/ConversationList.jsx'
import LiveRegion, { HIDE_WITH_STYLE } from './components/LiveRegion.jsx'
import ConversePanel from './components/ConversePanel.jsx'
import DockController, { DockPanel } from './components/DockController.jsx'
import { conversationDestination as resolveConversationDestination } from './site/conversationDestination.js'
import AuthorPanel from './components/AuthorPanel.jsx'
import useProjectSourceController from './site/useProjectSourceController.js'
import ProjectSourceCandidateReview from './site/ProjectSourceCandidateReview.jsx'
import ProjectLifecyclePanel from './projects/ProjectLifecyclePanel.jsx'
import { ENV_LIFECYCLE_UI, ENV_STUDIO_CONCEPT_C } from './projects/flag.js'
import { formatEstimatedUsd } from './usage.js'
import { TopBar } from './vendor/studio-shell/chrome/TopBar.jsx'
import { IconRail } from './vendor/studio-shell/chrome/IconRail.jsx'
import { ProfileMenu } from './vendor/studio-shell/chrome/ProfileMenu.jsx'
import { CreditChip } from './vendor/studio-shell/chrome/CreditChip.jsx'
import AiPanel, { ModelPicker, useStudioAi } from './ai/AiPanel.jsx'
import { consumeOpenRouterCallback } from './ai/openrouter.js'
import './vendor/studio-shell/chrome/chrome.css'
import './site/conceptC.css'
import './site/contrastC.css'
import {
  PLAN_MODE_CONTEXT_KEY, THRESHOLDS, classifyAgentError, fetchSkills, listPendingApprovals,
} from './converse.js'
import { useWorkspaceControllers } from './controllers/WorkspaceControllerProvider.jsx'
import { entitlementAllowed } from './controllers/platform/index.js'
import useBuildQueue from './controllers/useBuildQueue.js'
import useJobController from './controllers/useJobController.js'
import { useOnlineJobReattach } from './lib/streamResume.js'
import useAuthorStageController from './controllers/useAuthorStageController.js'
import useAuthorPlanHandoff from './lib/useAuthorPlanHandoff.js'
import useDrawingVersionController from './controllers/useDrawingVersionController.js'
import usePlatformTrustController from './controllers/platform/usePlatformTrustController.js'
import useWorkspaceController from './controllers/workspace/useWorkspaceController.js'
import useDrawingUploadController from './controllers/upload/useDrawingUploadController.js'
import DrawingUploadControl from './components/DrawingUploadControl.jsx'
import LocalCadConnect from './localCad/LocalCadConnect.jsx'
import { createLocalCadBridge } from './localCad/localCadBridge.js'
import ProjectWorkspacePanels, { paneForCapability, deriveBoardPaneSeats, BoardPaneState, PersistentSeat, useBoardConversation, ConversationOpening, AnnotationPaneState } from './workspace/ProjectWorkspacePanels.jsx'
import ProjectMaterialIntake from './workspace/ProjectMaterialIntake.jsx'
import PhotoMaterialIntake from './workspace/PhotoMaterialIntake.jsx'
import useMaterialIntake from './workspace/useMaterialIntake.js'
import ProjectStartPanel from './workspace/ProjectStartPanel.jsx'
import { mountedDrawingSource, createProjectFromDrawing, isAccountUploadDrawingId } from './workspace/createProjectFromDrawing.js'
import useCatalogController from './controllers/catalog/useCatalogController.js'
import useSessionController from './controllers/session/useSessionController.js'
import { consoleAuthRequired, consoleSignedOut, consoleKnownGuest } from './controllers/session/consoleGate.js'
import useCheckoutController from './controllers/checkout/useCheckoutController.js'
import { useProjectCheckoutController } from './controllers/useProjectCheckoutController.js'
import { PROJECT_SOLAR_APP_REASONS, projectSolarAppReason } from './solar/solarProjectAppModel.js'
import { sameSolarDrawingBinding } from './solar/solarDrawingBinding.js'
import { useProjectSolarScope } from './solar/useProjectSolarScope.js'
import { useAppProjectSolarRuntime } from './solar/useAppProjectSolarRuntime.js'
import { focusProjectSolarStrings, projectSolarDrawingView } from './solar/solarProjectDrawingModel.js'
import { ProjectStringFocus } from './solar/SolarConductorForm.jsx'
import ProjectSolarWorkspace from './solar/ProjectSolarWorkspace.jsx'
import ProjectSolarGraphForm from './solar/ProjectSolarGraphForm.jsx'
import { createProjectSolarClient } from './api.js'
import { composerDraftAccountScope } from './lib/composerDraft.js'
const LabWidgetsPreview = import.meta.env.DEV
  ? React.lazy(() => import('./lab/LabWidgetsPreview.jsx'))
  : null
import { labPreviewEnabled } from './lab/labPreview.js'
import { checkoutScopeDrawingId, deriveCheckout } from './controllers/checkout/createCheckoutController.js'
import { useDrawingIdentity, useDrawingScopeReset } from './drawing/DrawingIdentityProvider.jsx'
import SentCopyLine, { useLandOnQueryDrawing } from './drawing/SentCopyHeader.jsx'
import { queryDrawingVersionId } from './drawing/sentCopyHeader.js'
import DrawingHeadsLine from './drawing/DrawingHeadsLine.jsx'
import { hasDrawingSelection } from './drawing/drawingIdentity.js'

// Calm layer palette, re-derived at higher lightness for the DARK CADViewport
// canvas (--cv-bg #0f0f11) — same hue spacing as the retired light-paper set so
// the legend swatches stay distinguishable.
const PALETTE = ['#6b9fd4', '#8fbf9c', '#b49bd1', '#d4af6e', '#cf8fa6', '#79bcc7']

// Suspense fallback while the lazy viewer chunk arrives — L1 indeterminate:
// pulse dot + verb, top-left (the centered position is reserved for X3 failures).
function solarOverlayStatusOf(reason) {
  switch (reason) {
    case 'invalid_graph': return SOLAR_OVERLAY_REASONS.invalid_graph
    case 'invalid_scale': return SOLAR_OVERLAY_REASONS.invalid_scale
    case 'overlay_limit': return SOLAR_OVERLAY_REASONS.overlay_limit
    case 'drawing_mismatch': return SOLAR_OVERLAY_REASONS.drawing_mismatch
    default: return null
  }
}

function ViewerSkeleton() {
  // Material follows the host: --viewer-skeleton-bg is re-pinned by the
  // studio ground (landing.css) so the fallback sheet matches whichever
  // surface it paints over; the var's fallback is the card material
  // (W4c-0 debt, ACCEPTANCE deferred list).
  return (
    <div className="viewer-skeleton" aria-hidden="true" style={{ position: 'absolute', inset: 0, background: 'var(--viewer-skeleton-bg, #0f0f11)' }}>
      <div className="loading-line dim" style={{ position: 'absolute', top: 14, left: 14 }}>
        <span className="dot live pulse" aria-hidden="true" /> Preparing the viewer
      </div>
    </div>
  )
}

// Durable pointer to the one in-flight live job, so a closed/reloaded tab can
// re-attach instead of orphaning the UI (CONTRACT-ADDENDUM §7, MATRIX gap #1).
// Elapsed wall-clock for the running strip: "4.2s" under a minute, "2:41" after.
const fmtElapsed = (ms) => {
  if (ms == null) return null
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  const m = Math.floor(ms / 60000)
  const s = Math.floor((ms % 60000) / 1000)
  return `${m}:${String(s).padStart(2, '0')}`
}

let openRouterCallback = ENV_STUDIO_CONCEPT_C ? consumeOpenRouterCallback() : null
if (openRouterCallback && !isSignedIn()) openRouterCallback = null
function takeOpenRouterCallback() {
  const exchange = openRouterCallback
  openRouterCallback = null
  return exchange
}

// `?fixture=edit` (mock only) loads the synthetic edit fixture that exercises
// inserts + 3DFACEs + picking + the pending/version flow.
const fixtureParam = new URLSearchParams(window.location.search).get('fixture')

// `?demo=degraded` is a DEV-only demo hook to show the §10 degraded banner
// without a real APS_LIVE=1 fallback (degraded_mode is only true when a cloud
// run falls back; at APS_LIVE=0 it never trips). It only forces the banner's
// visibility — it fabricates no result numbers.
const demoDegraded = new URLSearchParams(window.location.search).get('demo') === 'degraded'

// `?ops=1` reveals the INTERNAL ops drawer (tenant kill-switch surface). Absent
// by default — the tenant-facing app never shows it.
const opsFlag = new URLSearchParams(window.location.search).get('ops') === '1'

// `?customize=1` reveals the R7 admin self-edit drawer. Like ?ops=1 it is
// absent by default and never reachable from a public demo build; unlike ops
// the mount ALSO requires the policy read to carry platform_customize: true
// (strict — see platformCustomizeEntitled), so non-admins never see it even
// with the flag.
const customizeFlag = new URLSearchParams(window.location.search).get('customize') === '1'

// `?demo=locked` is a DEV-only hook that injects a synthetic single-writer
// checkout (held by another session) so the checkout chip + write-Run
// suppression can be exercised without touching the demo drawing's real
// manifest. It fabricates no result numbers — only a lock display.
const demoLocked = new URLSearchParams(window.location.search).get('demo') === 'locked'

// Engineering-only header controls (the Mock switch). The demo build is served
// from dist-demo with no backend, so a stray click on "Mock" in front of a cold
// audience points every call at the PROSPECT's own localhost:8130 — a dead port
// whose TypeError carries no .status, so the 401 auto-demo fallback never
// fires — and simultaneously reveals the Anthropic-credential panel. Keep the
// toggle for `npm run dev` and `?dev=1`; hide it on the demo build.
const devControls = (() => {
  try {
    if (import.meta.env?.DEV) return true
  } catch { /* no import.meta in a non-vite host */ }
  return new URLSearchParams(window.location.search).get('dev') === '1'
})()

// Live-mode landing when there is no session: instead of a wall of red 401s with
// no way forward, a calm gate — sign-in for the live surface is coming; the demo
// is one click away. Shown only when a 401 was actually observed (not offline).
function plural(n, w) { return `${n} ${w}${n === 1 ? '' : 's'}` }

function SignedOutGate({ onDemo, onSignIn }) {
  const [investorNotice] = useState(() => consumeInvestorNotice())
  return (
    <div className="card enter" style={{ margin: '0 0 16px' }}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        {investorNotice && <p className="panel-sub" style={{ margin: 0 }}>This demo link has expired or is no longer valid. Sign in to continue.</p>}
        <div style={{ fontSize: 15, fontWeight: 600, color: 'var(--foreground)' }}>You’re not signed in</div>
        <p className="panel-sub" style={{ margin: 0 }}>
          {onSignIn
            ? 'Sign in to load your tools and drawings from the cloud workspace, or explore the interactive demo on sample data.'
            : 'This is a live preview of Leaf against the cloud workspace. Explore the interactive demo to try the prompt lanes, tool catalog, and viewer on a sample rooftop drawing.'}
        </p>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          {onSignIn && <button type="button" className="btn primary" onClick={onSignIn}>Sign in</button>}
          <button type="button" className={onSignIn ? 'btn ghost' : 'btn primary'} onClick={onDemo}>Explore the demo</button>
          <span className="dim" style={{ fontSize: 12 }}>No sign-in needed · sample data</span>
        </div>
      </div>
    </div>
  )
}


const SOLAR_SETTINGS_LOADERS = ENV_SOLAR_SETTINGS_FORM ? solarSettingsLoaders({ getDrawingIntake, getDrawingVersions }) : null
const PROJECT_SOLAR_INTENTS = Object.freeze([])

function ProjectSolarCheckoutControls({ projectClient, checkout, isCurrent, statusOnly }) {
  const { actions } = useProjectCheckoutController(projectClient)

  useEffect(() => {
    actions.refresh()
  }, [actions])

  return React.createElement('div',
    { role: 'group', 'aria-label': 'Project checkout', className: 'checkout-controls project-checkout' },
    statusOnly && checkout.reason === 'checkout_held'
      ? React.createElement(CheckoutChip, { checkout: checkout.checkout })
      : React.createElement('p', { role: 'status', title: projectSolarAppReason(checkout.reason) },
        projectSolarAppReason(checkout.reason)),
    !statusOnly && React.createElement('button', {
      type: 'button',
      className: 'btn ghost',
      disabled: !checkout.canTake,
      onClick: () => {
        if (!isCurrent() || !checkout.canTake) return
        return actions.take()
      },
    }, 'Take'),
    // A live lease this tab cannot prove, e.g. one left by a closed tab. The server
    // grants the takeover only to the same signed-in user.
    !statusOnly && checkout.canTakeOver && React.createElement('button', {
      type: 'button',
      className: 'btn ghost',
      onClick: () => {
        if (!isCurrent() || !checkout.canTakeOver) return
        return actions.take({ takeover: true })
      },
    }, 'Take over'),
    !statusOnly && React.createElement('button', {
      type: 'button',
      className: 'btn ghost',
      disabled: !checkout.canRelease,
      onClick: () => {
        if (!isCurrent() || !checkout.canRelease) return
        return actions.release()
      },
    }, 'Release'),
    React.createElement('button', {
      type: 'button',
      className: 'btn ghost',
      disabled: checkout.pending,
      onClick: () => {
        if (!isCurrent() || checkout.pending) return
        return actions.refresh()
      },
    }, 'Retry'),
  )
}

// Reuse the shared workspace upload and material intake controllers so the
// Material pane and composer drop well share one drawing upload path.
function LiveProjectMaterialIntake({ project, upload, intake, artifacts, onStartUpload, onRunArlo }) {
  return <ProjectMaterialIntake project={project} upload={upload}
    intake={intake} artifacts={artifacts} onStartUpload={onStartUpload}
    onRetry={intake?.retry} mock={false} onRunArlo={onRunArlo}
    photos={<PhotoMaterialIntake projectId={project?.project_id} />} />
}

export async function seatProjectDrawingPublication(controller, receipt, isCurrent = () => true, canSelect = () => true) {
  if (!isCurrent()) return false
  const version = receipt?.drawing_version
  const before = controller.getSnapshot()
  if (!version || before.openProjectId !== version.project_id || before.orgId !== version.org_id) return false
  const workspace = await controller.rehydrate()
  const after = controller.getSnapshot()
  if (!isCurrent() || after.openProjectId !== version.project_id || after.orgId !== version.org_id
    || after.canonicalVersionId !== before.canonicalVersionId
    || !canSelect(workspace, after)
    || !workspace?.drawing_versions?.some((row) => row.version_id === version.version_id
      && row.drawing_id === version.drawing_id && row.project_id === version.project_id && row.org_id === version.org_id)) return false
  controller.selectCanonicalVersion(version.version_id)
  return true
}

// Both snapshots are controller-shaped: selection is captured when the upload begins,
// state contains the freshly hydrated workspace. Never substitute a head or a sequence.
export function selectionForAttachedDrawing(attachedRow, state, selection) {
  const refuse = (reason) => ({ ok: false, reason })
  if (!selection?.orgId || !selection.openProjectId || state?.mock
    || state?.orgId !== selection.orgId || state?.openProjectId !== selection.openProjectId) {
    return refuse('project-changed')
  }
  if ((state.canonicalVersionId ?? null) !== (selection.canonicalVersionId ?? null)) return refuse('selection-changed')
  const workspace = state.workspace
  if (workspace?.project?.project_id !== state.openProjectId || workspace.project.org_id !== state.orgId
    || (workspace.org_id != null && workspace.org_id !== state.orgId)) return refuse('workspace-mismatch')
  if (!attachedRow || !['version_id', 'drawing_id', 'project_id', 'org_id'].every((key) =>
    typeof attachedRow[key] === 'string' && attachedRow[key].length > 0)
    || attachedRow.project_id !== state.openProjectId || attachedRow.org_id !== state.orgId
    || !Number.isSafeInteger(attachedRow.seq) || attachedRow.seq <= 0) return refuse('invalid-reference')
  if (!workspace.drawing_versions?.some((row) => row.version_id === attachedRow.version_id
    && row.drawing_id === attachedRow.drawing_id && row.project_id === attachedRow.project_id
    && row.org_id === attachedRow.org_id && row.seq === attachedRow.seq)) return refuse('stale-version')
  return { ok: true, versionId: attachedRow.version_id }
}

export function captureProjectMaterialSelection(controller, sessionController) {
  const selection = controller.getSnapshot()
  const scope = readActiveScope()
  const generation = sessionController.getSnapshot().generation
  let live = true
  const unchanged = () => {
    const next = controller.getSnapshot()
    return next.orgId === selection.orgId && next.openProjectId === selection.openProjectId
      && next.canonicalVersionId === selection.canonicalVersionId && !next.mock
  }
  // Latch invalidation so switching away and back cannot revive an old upload.
  const unsubscribe = controller.subscribe(() => { if (!unchanged()) live = false })
  return {
    selection,
    isCurrent: () => live && unchanged() && readActiveScope() === scope
      && sessionController.getSnapshot().status === 'active'
      && sessionController.getSnapshot().generation === generation,
    dispose: () => { live = false; unsubscribe() },
  }
}

export async function seatAttachedProjectDrawing(controller, attachedRow, capture) {
  if (!capture) return false
  try {
    return await seatProjectDrawingPublication(controller, { drawing_version: attachedRow }, capture.isCurrent,
      (workspace, state) => selectionForAttachedDrawing(attachedRow, { ...state, workspace }, capture.selection).ok)
  } finally { capture.dispose() }
}

export function selectionForProjectDrawingPreview(raw, state) {
  const workspace = state?.workspace
  if (!state?.orgId || !state.openProjectId || state.mock
    || workspace?.project?.project_id !== state.openProjectId || workspace.project.org_id !== state.orgId
    || (workspace.org_id != null && workspace.org_id !== state.orgId)) {
    return { ok: false, reason: 'workspace-mismatch', message: 'Refresh the current project before previewing a version.' }
  }
  // Keep the board transfer format and its complete identity checks. Project previews
  // can select another drawing, so membership determines the drawing, not the legacy canvas.
  let ref
  if (typeof raw === 'string' && raw.length <= MAX_TRANSFER_CHARS) {
    try { ref = JSON.parse(raw) } catch { /* the transfer validator supplies the refusal */ }
  }
  return resolveVersionTransfer(raw, { projectId: state.openProjectId, drawingId: ref?.drawingId,
    versions: workspace.drawing_versions?.filter((row) => row.org_id === state.orgId && row.project_id === state.openProjectId) })
}

// A confirmed catalog run inside a project goes through the project's own client, which holds the
// project checkout proof privately. The result is the real queued job or the bound terminal envelope.
export async function runProjectCatalogTool({ projectSolar, tool, params, context, catalogDigest, idempotencyKey,
  onSubmit, onStatus, signal, attach = attachToJob }) {
  const refused = (code, message) => ({ ok: false, tool: tool.name, version: null, result: null, overlay: null,
    timing_ms: 0, cost: null, degraded_mode: false, error: { error_code: code, message, retryable: false } })
  const client = projectSolar?.ready ? projectSolar.projectClient : null
  const binding = client?.getSnapshot().binding
  if (!binding || binding.project_id !== context.projectId || binding.organization_id !== context.orgId
    || binding.input_version_id !== context.drawingId) {
    return refused('project_request_required', 'This project drawing changed. Review the run again.')
  }
  if (isWriteTool(tool)) {
    const acquired = await ensureProjectWriteCheckout({ client, signal })
    if (!acquired.ok) {
      const reason = acquired.reason || 'CHECKOUT_LOCKED'
      return { ...refused(reason, acquired.message), reason_code: reason }
    }
  }
  const { drawing_id: _legacyDrawing, ...bound } = params || {}
  let intent
  try {
    intent = client.prepareRun({ tool: tool.name, params: bound, catalogDigest,
      idempotencyKey: idempotencyKey || crypto.randomUUID() })
  } catch {
    return refused('project_request_invalid', 'This run could not be prepared for the project. Review it again.')
  }
  const outcome = await client.submitRun(intent, { signal })
  if (!outcome.ok) {
    const reason = outcome.reason || 'HTTP_ERROR'
    const detail = outcome.envelope?.error?.message || outcome.envelope?.message
    return { ...refused(reason, typeof detail === 'string' && detail ? detail
      : `The project refused this run (${reason}).`), reason_code: reason }
  }
  const data = outcome.data
  if (typeof data.job_id === 'string') {
    onSubmit?.(data.job_id)
    onStatus?.({ status: 'submitted', progress: 'queued', elapsed_ms: null, job_id: data.job_id })
    return attach(data.job_id, { onStatus, signal })
  }
  return data
}

// The board's Drawing tile. In a project it reports only the selected project version and its
// current scoped projection; it never falls back to the standalone drawing's name or counts.
export function boardDrawingFacts({ projectMode, shown, standaloneName, selectedVersion, binding, projectIntake }) {
  if (!projectMode) {
    return shown ? { name: standaloneName, polylines: shown.polylines.length, layers: shown.layers.length } : null
  }
  if (!selectedVersion || !binding || binding.input_version_id !== selectedVersion.version_id
    || binding.drawing_id !== selectedVersion.drawing_id) return null
  const facts = { project: true, version_id: selectedVersion.version_id, drawing_id: selectedVersion.drawing_id,
    name: (typeof projectIntake?.dwg === 'string' && projectIntake.dwg) || selectedVersion.name || 'Project drawing' }
  if (projectIntake?.solar_design_graph) facts.solar = true
  return Array.isArray(projectIntake?.polylines) && Array.isArray(projectIntake?.layers)
    ? { ...facts, polylines: projectIntake.polylines.length, layers: projectIntake.layers.length }
    : { ...facts, pending: true }
}

// The header's drawing summary. In a project it reports only the project's own intake and
// never reads the standalone drawing.
export function headerDrawingMetadata({ projectMode, sourceSummary, projectIntake, shown }) {
  if (sourceSummary) {
    return `${sourceSummary.entityCount} entities · ${Object.keys(sourceSummary.countsByLayer).length} layers`
  }
  if (projectMode) {
    return Array.isArray(projectIntake?.polylines) && Array.isArray(projectIntake?.layers)
      ? `${projectIntake.polylines.length} polylines · ${drawingLayerNames(projectIntake).length} layers` : ''
  }
  return shown ? `${shown.polylines.length} polylines · ${drawingLayerNames(shown).length} layers` : ''
}

// The version buttons' first gate. In a project it is the selected project drawing version;
// the standalone drawing's version state says nothing about a project.
export function versionsAvailable({ projectMode, projectVersion, drawingState }) {
  return projectMode ? !!projectVersion : !!drawingState
}

// Empty manifest families enable project conversation fallback; null leaves
// named-tool admission intact. Unknown surfaces must also clear the prior list.
export function catalogContextForSurface(surface, previous = {}) {
  return { ...previous, surfaceFamilyIds: surface?.familyIds ?? null }
}

export async function seatSolarProjectPublication(controller, receipt, captured, isCurrent) {
  const current = controller.getSnapshot()
  const selected = current.workspace?.drawing_versions?.find(row => row.version_id === current.canonicalVersionId)
  if (!solarPublicationReceiptMatches(receipt, captured) || typeof isCurrent !== 'function' || !isCurrent()
    || current.orgId !== captured?.organization_id || current.openProjectId !== captured?.project_id
    || (current.canonicalVersionId ?? null) !== captured?.input_version_id
    || (selected?.drawing_id ?? null) !== captured?.drawing_id) return false
  return seatProjectDrawingPublication(controller, receipt, isCurrent)
}

export async function openCurrentSolarDrawingVersion(controller, client, captured, isCurrent) {
  const refused = (reason) => ({ ok: false, reason })
  let invalidated = false
  const matches = () => {
    const state = controller.getSnapshot()
    const selected = state.workspace?.drawing_versions?.find(row => row.version_id === state.canonicalVersionId)
    return !invalidated && isCurrent() && state.orgId === captured.organization_id &&
      state.openProjectId === captured.project_id && state.canonicalVersionId === captured.input_version_id &&
      selected?.drawing_id === captured.drawing_id
  }
  if (!matches()) return refused('The drawing selection changed. Open Solve again for the selected revision.')
  const unsubscribe = controller.subscribe(() => { if (!matches()) invalidated = true })
  try {
    const workspace = await controller.rehydrate()
    if (!matches()) return refused('The drawing selection changed. Open Solve again for the selected revision.')
    if (!workspace) return refused('The workspace could not be refreshed. Your saved revision remains selected.')
    const response = await client.readContext()
    if (!matches()) return refused('The drawing selection changed. Open Solve again for the selected revision.')
    if (controller.getSnapshot().workspace !== workspace) return refused('The workspace changed during refresh. Try opening the current drawing version again.')
    const context = response?.ok ? response.data?.context : null
    const head = context?.head_version_id
    const rows = workspace.drawing_versions?.filter(row => row.org_id === captured.organization_id &&
      row.project_id === captured.project_id && row.drawing_id === captured.drawing_id && row.version_id === head)
    const contextBinding = context && { kind: 'project', organization_id: context.organization_id,
      project_id: context.project_id, drawing_id: context.drawing_id, input_version_id: context.input_version_id }
    if (!sameSolarDrawingBinding(contextBinding, captured) || typeof head !== 'string' ||
        head === captured.input_version_id || context.is_head !== false || rows?.length !== 1) {
      return refused('The current drawing head could not be established in this workspace. Your saved revision remains selected.')
    }
    controller.selectCanonicalVersion(head)
    return { ok: true, binding: { ...captured, input_version_id: head } }
  } finally { unsubscribe() }
}

export function projectEditorScope({ enabled, orgId, projectId, workspace, versionId }) {
  if (!enabled || !orgId || !projectId || workspace?.project?.project_id !== projectId
    || workspace.project.org_id !== orgId) return null
  const version = workspace.drawing_versions?.find((row) => row.version_id === versionId)
  if (versionId && (!version || version.org_id !== orgId || version.project_id !== projectId)) return null
  return { organization_id: orgId, project_id: projectId,
    drawing_id: version?.drawing_id ?? null, input_version_id: version?.version_id ?? null }
}

// This mounted project adapter reuses the existing upload/adoption controller.
// Opening a file cannot silently retain the standalone drawing's save target.
// Editor Save and Undo restore go through the project checkout the project client already holds.
// Resolves null when that client holds none for this exact scope, so the editor takes its own.
export function publishThroughProjectClient(client) {
  return async (kind, scope, value, { requestId, plan = null, sourceDigest = null }) => {
    const snapshot = client?.getSnapshot?.()
    const binding = snapshot?.binding
    if (!snapshot?.ownsCheckout || !binding || binding.organization_id !== scope.organization_id
      || binding.project_id !== scope.project_id || binding.drawing_id !== scope.drawing_id
      || binding.input_version_id !== scope.input_version_id) return null
    const outcome = await client.publishDrawing({ kind, requestId,
      ...(kind === 'save' ? { bytes: value, plan, sourceDigest } : { versionId: value }) })
    if (outcome.ok) return outcome.data
    if (outcome.reason === 'SIP_R7_CHECKOUT_NOT_HELD') return null
    // A local failure may have reached the server: keep the request for an idempotent retry.
    throw Object.assign(new Error(outcome.envelope?.error?.message
      || `The project drawing was not saved (${outcome.reason || 'HTTP_ERROR'}).`),
    Number.isInteger(outcome.status) ? { status: outcome.status, code: outcome.reason }
      : { outcomeUnknown: true, code: outcome.reason })
  }
}

export function ProjectDrawingEditorBridge({ scope, onTarget, transport: suppliedTransport = null, projectClient = null }) {
  const projectClientRef = useRef(projectClient)
  projectClientRef.current = projectClient
  const scopeRef = useRef(scope)
  scopeRef.current = scope
  const attachedRef = useRef(null)
  const upload = useDrawingUploadController()
  const intake = useMaterialIntake({ upload, onAttached: (drawing) => { attachedRef.current = drawing } })
  const uploadRef = useRef(upload), intakeRef = useRef(intake)
  uploadRef.current = upload
  intakeRef.current = intake
  const transport = useMemo(() => suppliedTransport || createProjectDrawingEditorTransport(), [suppliedTransport])
  const editor = useMemo(() => createProjectDrawingEditor({
    getScope: () => scopeRef.current,
    transport,
    acquireCheckout: transport.acquireCheckout,
    releaseCheckout: transport.releaseCheckout,
    publishHeld: (...args) => publishThroughProjectClient(projectClientRef.current)(...args),
    importFile: async (file, captured) => {
      attachedRef.current = null
      const material = intakeRef.current
      if (!material.begin({ projectId: captured.project_id, fileName: file.name })) {
        throw new Error('Wait for the current drawing upload to finish.')
      }
      uploadRef.current.actions.setEngine('local')
      const result = await uploadRef.current.actions.upload(file)
      const drawing = attachedRef.current
      if (!result || !drawing) throw new Error('The drawing could not be attached to this project. Try again.')
      return { drawing_version: drawing }
    },
  }), [transport])
  const scopeKey = projectDrawingEditorScopeKey(scope)
  useLayoutEffect(() => {
    scopeRef.current = scope
    if (!scope) { onTarget(null); return }
    onTarget(editor.getSaveTarget())
  }, [editor, scopeKey, onTarget])
  useLayoutEffect(() => {
    scopeRef.current = scope
    return () => {
      scopeRef.current = null
      uploadRef.current.actions.cancel()
      intakeRef.current.reset()
      onTarget(null)
    }
  }, [scope?.organization_id, scope?.project_id, onTarget])
  return null
}

function ProjectDrawingEngineOpener({ scope, target }) {
  const { session, setReach } = useEngineSessionContext()
  const scopeKey = projectDrawingEditorScopeKey(scope)
  const [failure, setFailure] = useState(false)
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    let alive = true
    if (!scope?.input_version_id || target?.scopeKey !== scopeKey) return undefined
    setFailure(false)
    setReach({ state: REACH_STATE.OPENING, sentence: 'Opening the saved project drawing.' })
    Promise.resolve(session.actions.openProjectVersion(scope.input_version_id)).then((result) => {
      if (!alive) return
      if (result === false || result === null) { setFailure(true); return }
      setReach({ state: REACH_STATE.OPEN, sentence: '' })
    }, () => { if (alive) setFailure(true) })
    return () => { alive = false }
  }, [scopeKey, target?.scopeKey, retry, session.actions, setReach])
  return failure ? <button className="btn ghost" onClick={() => setRetry((value) => value + 1)}>Retry saved drawing</button> : null
}

function promoteStandaloneUpload({ receipt }, attempt, current, setFromUpload) {
  if (!attempt || current.token !== attempt.token || current.pane !== 'material'
    || current.selection !== attempt.selection) return
  if (typeof receipt?.drawing_id !== 'string' || !receipt.drawing_id) return
  // No asynchronous work between the current-context check and promotion.
  setFromUpload(receipt)
}

function StandaloneMaterialUploadView({ upload, token, pane, onPolicy, onStart, onCancel, onBack }) {
  const origin = useRef(null)
  const heading = useRef(null)
  useLayoutEffect(() => {
    if (pane !== 'material' || typeof document === 'undefined') return
    origin.current = document.activeElement
    heading.current?.focus()
    return () => {
      const target = origin.current
      origin.current = null
      if (target?.isConnected) target.focus()
    }
  }, [pane])
  const policyReady = upload.policyLoading === false && upload.policy?.enabled === true
  useLayoutEffect(() => { onPolicy(token, policyReady) }, [token, policyReady, onPolicy])
  if (pane !== 'material') return null
  return <section className="project-material-intake">
    <h2 tabIndex={-1} ref={heading}>Material</h2>
    <button type="button" className="btn ghost" onClick={() => { onCancel(); onBack() }}>Back to board</button>
    {!policyReady && <p>{PROFILE_REASONS.uploadDrawing}</p>}
    <DrawingUploadControl policy={upload.policy} policyLoading={upload.policyLoading}
      busy={upload.busy} phase={upload.phase} error={upload.error} engine={upload.engine}
      disabled={!policyReady || upload.busy} onUpload={onStart} onCancel={onCancel}
      onEngineChange={upload.actions.setEngine} />
  </section>
}

function StandaloneMaterialUploadOwned({ token, pane, selection, getContext, onPolicy, onReady, onBack }) {
  const lifetime = useRef(false)
  const attempt = useRef(null)
  // Render-time context changes invalidate callbacks before passive cleanup.
  const current = getContext()
  if (attempt.current && (current.token !== token || pane !== 'material'
    || selection !== attempt.current.selection)) attempt.current.valid = false
  const upload = useDrawingUploadController({ onReady: (result) => {
    const pending = attempt.current
    if (!lifetime.current || !pending?.valid) return
    const context = getContext()
    if (context.token !== pending.token || context.pane !== 'material' || context.selection !== pending.selection) {
      pending.valid = false
      return
    }
    attempt.current = null
    onReady(result, pending)
  } })
  useLayoutEffect(() => {
    lifetime.current = true
    return () => { lifetime.current = false; attempt.current = null }
  }, [])
  useLayoutEffect(() => {
    if (attempt.current && !attempt.current.valid) {
      attempt.current = null
      upload.actions.cancel()
    }
  }, [pane, selection, token, upload.actions])
  const cancel = () => { attempt.current = null; upload.actions.cancel() }
  const start = (file) => {
    const snapshot = upload.getSnapshot()
    const context = getContext()
    if (!lifetime.current || context.token !== token || context.pane !== 'material'
      || snapshot.busy || snapshot.policyLoading !== false || snapshot.policy?.enabled !== true) return
    attempt.current = { token, selection: context.selection, valid: true }
    return upload.actions.upload(file)
  }
  return <StandaloneMaterialUploadView upload={upload} token={token} pane={pane}
    onPolicy={onPolicy} onStart={start} onCancel={cancel} onBack={onBack} />
}

export function StandaloneMaterialUpload(props) {
  if (props.upload) return <StandaloneMaterialUploadView {...props} />
  return <StandaloneMaterialUploadOwned {...props} />
}

// The engine view mounts one layout pass after the standalone Viewer does. A standalone Viewer mount
// (the first render, or a project closing) clears any override in its first effect, so an engine
// document already parsed is applied after that clear instead of before it (R13-G2a read, finding 1).
const PROJECT_SOLAR_SUPPORTED_TOOLS = new Set([
  'solar-solve-proposal', 'solar-commit-solve', 'solar-correct-string',
  'solar-settings', 'solar-size-strings', 'solar-string-add', 'solar-string-multi-add',
  'solar-string-conductors', 'solar-assign-equipment', 'solar-panels-from-drawing', 'solar-panel-groups',
  'solar-homeruns', 'solar-schedule', 'solar-feeders', 'solar-string-data',
  'solar-electrical-schedules', 'solar-cable-export', 'solar-takeoff', 'solar-assignment-report',
  'solar-solaredge-accept', 'solar-solaredge-tracking-read',
])

function useEngineViewArmed(projectMode) {
  const [armed, setArmed] = useState(false)
  useLayoutEffect(() => { setArmed(!projectMode) }, [projectMode])
  return armed
}

function ConsoleDrawingObjects({ index, selectedHandle }) {
  const { publish, publishSelection } = useDrawingObjects()
  useEffect(() => index ? publish('console', { index }) : undefined, [index, publish])
  useEffect(() => { publishSelection('console', selectedHandle == null ? [] : [selectedHandle]) }, [index, selectedHandle, publishSelection])
  return null
}

function CancelDrawingCommand() {
  const { setArmed, setPending } = useEngineSessionContext()
  useLayoutEffect(() => {
    setArmed(null)
    setPending(null)
  }, [setArmed, setPending])
  return null
}

const LOCAL_CAD_EDIT_REASON = 'AutoCAD is connected. Disconnect to edit this drawing.'
function LocalCadEngineHold({ active }) {
  const { reach, setReach, setArmed } = useEngineSessionContext()
  useLayoutEffect(() => {
    if (!active) return undefined
    setArmed(null)
    setReach({ state: REACH_STATE.HELD, sentence: LOCAL_CAD_EDIT_REASON })
    return () => setReach(reach)
  }, [active, setReach, setArmed])
  return null
}

function EngineObjectPropertiesMount({ intake, selectedHandle, selection }) {
  const engine = useEngineSessionOptional()
  const objectProps = useSelectedObjectProperties({
    intake,
    selectedHandle,
    selection,
    engine,
    editable: true,
  })
  return <ObjectProperties {...objectProps} />
}

function ReadOnlyObjectPropertiesMount({ intake, selectedHandle, selection }) {
  const objectProps = useSelectedObjectProperties({
    intake,
    selectedHandle,
    selection,
    engine: null,
    editable: false,
  })
  return <ObjectProperties {...objectProps} />
}

// A Lab deep link selects Lab unless the authoring demo profile hides it: the
// search normalizer answers, with Lab's rail counted on (the path is its
// evidence), so only the profile can turn the link to the default.
function appSurfaceFromLocation(location, labStatus) {
  return location.pathname.startsWith('/app/lab') && parseLabRoute(location.pathname, location.search)
    && productSurfaceFromSearch('?surface=lab', { state: 'on' }) === 'lab'
    ? 'lab' : productSurfaceFromSearch(location.search, labStatus)
}

// The authoring demo profile's locks on the board quick bar
// (studioAvailability.js rows): Open DXF would make tools read a different
// drawing than the one shown, Save version would overwrite the shared default.
const PROFILE_QUICK_ROWS = Object.freeze({
  'quick-import-dxf': 'profile.cad.open-dxf',
  'quick-save-version': 'profile.cad.save-version',
})
function profileLockedQuickTool(tool, env) {
  const note = Object.hasOwn(PROFILE_QUICK_ROWS, tool.id) ? notYetAvailable(PROFILE_QUICK_ROWS[tool.id], env) : null
  return note ? { ...tool, disabled: true, reason: note, onClick: undefined } : tool
}

export function RunningJobStrip({ jobId, runProgress, runStatus, toolName, runElapsedMs, onStop }) {
  return (
    <div className="strip-running enter" data-job-id={jobId || undefined}>
      <span className="dot live pulse" aria-hidden="true" />
      <span className="verb">
        {(runProgress || runStatus || 'running')}
        {toolName ? `: ${toolName}` : ''}
        {runElapsedMs != null ? ` · ${fmtElapsed(runElapsedMs)}` : ''}
      </span>
      <span className="key hot">Esc</span>
      <button type="button" className="chip-act" onClick={onStop}>Stop</button>
    </div>
  )
}

export function headerChromeFor({ studioGround, surface, profileLocked = false }) {
  // The drafting toolbar marks the CAD drawing surface (surface contract, never a surface-id literal).
  const drawing = studioGround && surfaceContract(surface).toolbar.profile === 'drafting'
  // The Claude accounts control stays on every surface: after a link it is the user's
  // confirmation ("1 linked") and the way to add or remove accounts (rehearsal issue 26).
  // The authoring demo profile alone takes both away (profile.account-panels).
  return { cost: !drawing && !profileLocked, accounts: !profileLocked }
}

function storedPlanMode(sessionId) {
  if (!sessionId) return null
  try {
    const stored = localStorage.getItem(`leaf.planMode.${sessionId}`)
    return stored === null ? null : stored === '1'
  } catch { return null }
}

export function useComposerPlanMode(sessionId, live, catalogController, startAgentTurn) {
  const [available, setAvailable] = useState(false)
  useEffect(() => {
    if (!live) {
      setAvailable(false)
      return
    }
    let active = true
    // Defer the read so a StrictMode mount replay makes one tenant request.
    Promise.resolve().then(async () => {
      if (!active) return
      try {
        const flags = await fetchInlineAuthoringFlags()
        if (active) setAvailable(flags?.plan_mode === true)
      } catch {
        if (active) setAvailable(false)
      }
    })
    return () => { active = false }
  }, [live])

  const [choice, setChoice] = useState(() => ({ sessionId, on: storedPlanMode(sessionId) }))
  if (choice.sessionId !== sessionId) {
    setChoice({ sessionId, on: storedPlanMode(sessionId) })
  }
  const visible = live && available
  const planMode = visible && choice.on === true
  useEffect(() => {
    if (!visible || !choice.sessionId || choice.on === null) return
    try {
      localStorage.setItem(`leaf.planMode.${choice.sessionId}`, choice.on ? '1' : '0')
    } catch { /* Keep the choice for this conversation while mounted. */ }
  }, [choice, visible])

  useLayoutEffect(() => {
    if (!planMode) return
    catalogController.setContext({ [PLAN_MODE_CONTEXT_KEY]: true })
    // setContext merges patches. Clear the previous value when leaving Plan.
    return () => catalogController.setContext({ [PLAN_MODE_CONTEXT_KEY]: undefined })
  }, [catalogController, planMode])
  return {
    planMode,
    planAvailable: visible,
    enterPlanMode: visible ? () => setChoice({ sessionId, on: true }) : undefined,
    onTogglePlanMode: visible ? () => setChoice({ sessionId, on: !planMode }) : undefined,
    startComposerTurn: !sessionId && planMode ? async (...args) => {
      const turn = await startAgentTurn(...args)
      const sentSessionId = turn?.session_id
      if (sentSessionId) {
        // An attachment alone never inherits the draft. Match the actual turn's
        // receipt and preserve a choice made while the send was in flight.
        setChoice(current => {
          const attachedWithoutChoice = current.sessionId === sentSessionId && current.on === null
          if (current !== choice && !attachedWithoutChoice) return current
          return { sessionId: sentSessionId, on: storedPlanMode(sentSessionId) ?? true }
        })
      }
      return turn
    } : startAgentTurn,
  }
}

export default function App() {
  // W1 (convergence): the console's drawing identity is now owned by
  // DrawingIdentityProvider, seeded from the SAME rule these two module
  // constants encoded — the bundled rooftop is an intake source named
  // `rooftop_demo`, while default writes and checkout state use the server's
  // well-known `demo` store drawing, and `?drawing=` names its own. Uploaded
  // drawings retain their own id across both surfaces.
  //
  // The local names are preserved DELIBERATELY: every call site below (and
  // web/src/app-wiring.test.mjs's pins) reads exactly as it did before, so
  // this change moves ownership and nothing else. The console keeps its
  // module-const behavior — the seed is frozen at mount and nothing in this
  // shell promotes an upload only through the standalone adapter below.
  const { drawingId: REQUESTED_DRAWING_ID, source: DRAWING_SOURCE, setFromUpload, selectNoticeDrawing, isScopeCurrent } = useDrawingIdentity()
  const requestedDrawingIdRef = useRef(REQUESTED_DRAWING_ID)
  // The same load fence carries local-source ownership and its generation.
  requestedDrawingIdRef.current = REQUESTED_DRAWING_ID
  // W3 one-shell: the studio ground node, which the Viewer portals into.
  // null only until SiteRoot's ground attaches on the first render
  // (studioGround.js); there is no old shell.
  const studioGround = useStudioGround()
  // The authoring demo profile (studioAvailability.js), read once per mount.
  // Presentation only: the server still decides what runs.
  const [demoEnv] = useState(availabilityEnv)
  const [activeSurface, setActiveSurface] = useState(() => {
    try { return appSurfaceFromLocation(window.location) } catch { return 'cad' }
  })
  const committedSurfaceRef = useRef(activeSurface)
  committedSurfaceRef.current = activeSurface
  // Explicit sample opens and guided tours enter once, after the fenced intake load succeeds.
  const sampleEntryPending = useRef(shouldStartTour(window.location.search))
  const [sampleEntry, setSampleEntry] = useState(null)
  const onCommit = useCallback((requested) => {
    // A surface the authoring demo profile hides commits as the default, so it
    // never reaches the address bar (Lab's rail counted on: only the profile refuses it).
    const id = new URLSearchParams(searchForProductSurface('', requested, { state: 'on' })).get('surface')
    committedSurfaceRef.current = id
    setActiveSurface(id)
    try {
      const labPath = /^\/app\/lab(?:\/|$)/.test(window.location.pathname)
      const pathname = id === 'lab' ? (labPath ? window.location.pathname : '/app/lab')
        : labPath ? '/app' : window.location.pathname
      const next = id === 'lab' ? (() => {
        const params = new URLSearchParams(window.location.search)
        params.delete('surface')
        params.delete('view')
        const query = params.toString()
        return query ? `?${query}` : ''
      })() : searchForProductSurface(window.location.search, id)
      window.history.pushState(null, '', `${pathname}${next}${window.location.hash}`)
    } catch { /* URL sync is a convenience; state alone still switches the tab */ }
  }, [])
  const { phase, request, settle, exitPending } = useStudioTransition({
    committed: activeSurface, onCommit, isDrafting: groundShowsDrawing,
    reducedMotion: studioGround ? undefined : true,
  })
  const drawingViewportRef = useRef(null)
  const [startOpen, setStartOpen] = useState(false)
  const [startFocusRequest, setStartFocusRequest] = useState(0)
  const startOpenRef = useRef(false)
  const startOpenerRef = useRef(null)
  const boardHeadingRef = useRef(null)
  const onOpenStart = useCallback((event) => {
    if (startOpenRef.current) return
    startOpenerRef.current = event?.currentTarget || document.activeElement
    startOpenRef.current = true
    setStartFocusRequest((request) => request + 1)
    setStartOpen(true)
  }, [])
  const returnToDrawing = useCallback((restoreFocus = false) => {
    if (!startOpenRef.current) return
    startOpenRef.current = false
    flushSync(() => setStartOpen(false))
    if (restoreFocus) {
      const opener = startOpenerRef.current
      if (opener?.isConnected && opener.getClientRects().length) opener.focus()
      else barInputRef.current?.focus()
    }
  }, [])
  const closeStartForChange = useCallback(() => {
    settle()
    if (!startOpenRef.current) return
    startOpenRef.current = false
    setStartOpen(false)
  }, [settle])
  const onBeforeArm = useCallback(() => {
    if (exitPending()) return false
    settle()
    return true
  }, [exitPending, settle])
  const onReturnToDrawing = useCallback(() => returnToDrawing(true), [returnToDrawing])
  const [mock, setMock] = useState(() => config.mockDefault
    || explicitDemo({ search: typeof window !== 'undefined' ? window.location.search : '', signedIn: isSignedIn() }))
  const labStatus = useLabSurfaceStatus(mock)
  useEstimatorSurfaceStatus(mock)
  const { path: surfacePath } = useRoute()
  useEffect(() => {
    const cancelSurfaceSwitch = () => request(committedSurfaceRef.current)
    const restoreSurface = () => {
      // Requesting the committed tab clears the transition timer without a commit.
      cancelSurfaceSwitch()
      const value = new URLSearchParams(window.location.search).get('surface')
      const surface = appSurfaceFromLocation(window.location, labStatus)
      if (value && value !== surface) return
      setActiveSurface(surface)
    }
    window.addEventListener('popstate', restoreSurface)
    window.addEventListener('leaf:navigate', cancelSurfaceSwitch)
    return () => {
      window.removeEventListener('popstate', restoreSurface)
      window.removeEventListener('leaf:navigate', cancelSurfaceSwitch)
    }
  }, [labStatus, request])
  useEffect(() => { setActiveSurface(appSurfaceFromLocation(window.location, labStatus)) }, [labStatus, surfacePath])
  const [loadErr, setLoadErr] = useState(null)
  const [drawingLoad, setDrawingLoad] = useState({ drawingId: REQUESTED_DRAWING_ID, state: 'pending' })
  const [intakeRetryKey, setIntakeRetryKey] = useState(0) // X3 Retry — bumping re-runs the intake load effect
  const [selectedTool, setSelectedTool] = useState(null)
  const [solarFormTool, setSolarFormTool] = useState(null)
  const projectModeRef = useRef(false),
    [localCadActive, setLocalCadActive] = React.useState(false)
  const localCadBridgeRef = useRef(null)
  const localCadSnapshotRef = useRef(null)
  const localCadRestoreRef = useRef(null)
  const localCadStartedRef = useRef(false)
  const localCadLoadGenerationRef = useRef(0)
  const localCadEpochRef = useRef(null)
  const localCadHistoryRestoredRef = useRef(false)
  const [localCadStatus, setLocalCadStatus] = useState({ status: 'stopped' })
  const stopLocalCad = useCallback(({ discard = false, clear = false, forget = false } = {}) => {
    const seated = !!localCadSnapshotRef.current
    if (discard) {
      localCadSnapshotRef.current = null
      localCadEpochRef.current = null
    }
    localCadBridgeRef.current?.stop()
    if (!discard || (seated && clear)) localCadRestoreRef.current?.({ discard })
    setLocalCadActive(false)
    localCadStartedRef.current = false
    if (forget) {
      setPreference('localCadConnect', false)
    }
  }, [])
  const connectLocalCad = useCallback(() => {
    localCadStartedRef.current = true
    localCadLoadGenerationRef.current = requestedDrawingIdRef.loadGeneration ?? 0
    setPreference('localCadConnect', true)
    localCadBridgeRef.current?.start()
  }, [])
  // The drawing loader's existing selection fence also hands ownership back
  // from a running local source. It never invalidates a pending drawing read.
  requestedDrawingIdRef.onDrawingLoad = (generation = (requestedDrawingIdRef.loadGeneration ?? 0) + 1) => {
    if (localCadBridgeRef.current?.snapshot().running) {
      if (generation <= localCadLoadGenerationRef.current) return false
      stopLocalCad({ discard: true })
    }
    return true
  }
  const settingsRunRef = useRef(null)
  const [settingsRunResult, setSettingsRunResult] = useState(null)
  // The settings run result belongs to one open form: any change of the open Solar form (a close from the ribbon,
  // Escape, the form's own Close, or opening another tool) drops it before paint.
  useLayoutEffect(() => {
    if (!ENV_SOLAR_SETTINGS_FORM) return
    settingsRunRef.current = null
    setSettingsRunResult(null)
  }, [solarFormTool])
  // Guided Solar step rail (ENV_SOLAR_FLOW_RAIL): the open step editor, the one step run waiting on its
  // confirm or settle, the settled outcomes for the open drawing, and each step's last submitted inputs
  // (at most MAX_FLOW_STEPS entries) so a failed run keeps them.
  const [solarFlowEditor, setSolarFlowEditor] = useState(null)
  const [solarFlow, setSolarFlow] = useState(DEFAULT_SOLAR_FLOW)
  const solarFlowRunRef = useRef(null)
  const [solarFlowPending, setSolarFlowPending] = useState(null)
  const [solarFlowRuns, setSolarFlowRuns] = useState(null)
  const solarFlowRetainedRef = useRef(new Map())
  // The drawing the capability families were loaded for (what the catalog controller was last handed).
  const [solarFlowFamiliesDrawingId, setSolarFlowFamiliesDrawingId] = useState(null)
  // A step run that ends without running (dismissed confirm, refused confirm) is no longer pending.
  const clearSolarFlowStaged = useCallback((intentId = null) => {
    const staged = solarFlowRunRef.current
    if (!staged || staged.confirmed || (intentId !== null && staged.intentId !== intentId)) return
    solarFlowRunRef.current = null
    setSolarFlowPending(null)
  }, [])
  const [selectedHandle, setSelectedHandle] = useState(null)
  const canvasPickRef = useRef(null)
  const registerCanvasPick = useCallback((fn) => { canvasPickRef.current = fn }, [])
  const canvasMarqueeRef = useRef(null)
  const registerCanvasMarquee = useCallback((fn) => { canvasMarqueeRef.current = fn }, [])
  const [activeIntake, setActiveIntake] = useState(null)
  const [engineDocument, setEngineDocument] = useState(null)
  // The Viewer's own intake override (an engine document, a previewed or re-seated version) and the
  // base it sits over, as the Viewer reports them. The Solar overlay binds to what is on the canvas,
  // never to a remembered engine intake: a version replacement leaves that one behind.
  const [viewerOverride, setViewerOverride] = useState(null)
  const onViewerIntakeOverride = useCallback((override, base) => {
    setViewerOverride(override == null ? null : { base, intake: override })
  }, [])
  const [studioLargeWarning, setStudioLargeWarning] = useState('')
  const [engineHistory, setEngineHistory] = useState(null)
  const [resultCandidate, setResultCandidate] = useState(null)
  const [offscreenResult, setOffscreenResult] = useState(null)
  const [pendingEdit, setPendingEdit] = useState(null)
  // Write-loop (§11, live mode): the current drawing/version chain from the last
  // drawing response and an undo/redo-in-flight guard. Version-completed events
  // surface as NT2 toasts (showToast), never as a persistent amber note.

  // --- platform session state ---
  const [tenant, setTenant] = useState(null)             // identity tenant echo (else "demo")
  const [tier, setTier] = useState(null)                 // real tier from the session echo (auth-live)
  const [org, setOrg] = useState(null)                   // org_id from the session echo (auth-live)
  // Real entitlements (GET /api/entitlements): drives the write-tool + build gates.
  // null in mock, or when the endpoint isn't deployed -> treated as full access.
  // Version-history browser (§ version chain) + read-only preview state.
  // W2b (convergence): the console's session gate is the SHARED controller, not
  // a hand-rolled twin. `authRequired` used to be a local latch that only ever
  // went true; it is now the controller's `required` status, so /app and /try
  // read ONE state machine and the console inherits the bounded post-callback
  // recovery the twin never had (D1a defect #6, createSessionController.js).
  //
  // ONE INSTANCE PER PAGE: SiteRoot renders scene 'app' (this component) and
  // scene site|tool (StageScene -> ToolCast, which mounts the other instance)
  // in mutually exclusive arms of one ternary, so the console mounting its own
  // controller keeps exactly one live instance per page load. SiteRoot itself
  // mounts none, and hoisting one there would hand the console and the stage a
  // shared latch neither owns — the opposite of the per-mode isolation
  // DrawingIdentityProvider had to grow (see its header).
  const session = useSessionController()
  const rawSessionActions = session.actions
  // SAV-03: ask once through an inline prompt before leaving dirty work
  // (project switch, project close, or sign-out). Never block when clean.
  const [pendingLeave, setPendingLeave] = useState(null)
  const pendingLeaveRef = useRef(null)
  pendingLeaveRef.current = pendingLeave
  useEffect(() => () => {
    pendingLeaveRef.current?.resolve(false)
    pendingLeaveRef.current = null
  }, [])
  const guardLeaveAction = useCallback((meta, proceed) => {
    dirtyRegistry.notify()
    if (!dirtyRegistry.isDirty()) return proceed()
    if (pendingLeaveRef.current?.busy) return Promise.resolve(false)
    if (pendingLeaveRef.current) pendingLeaveRef.current.resolve(false)
    const caps = dirtyRegistry.capabilities()
    return new Promise((resolve) => {
      const entry = {
        ...meta,
        canSave: caps.canSave,
        canKeepDraft: caps.canKeepDraft,
        labels: caps.labels,
        busy: false,
        error: '',
        proceed,
        resolve,
      }
      pendingLeaveRef.current = entry
      setPendingLeave(entry)
    })
  }, [])
  const onLeaveChoice = useCallback(async (choice) => {
    const current = pendingLeaveRef.current
    if (!current || current.busy) return
    if (choice === 'stay') {
      pendingLeaveRef.current = null
      setPendingLeave(null)
      current.resolve(false)
      return
    }
    const busyEntry = { ...current, busy: true, error: '' }
    pendingLeaveRef.current = busyEntry
    setPendingLeave(busyEntry)
    if (choice === 'save') {
      const outcome = await dirtyRegistry.saveAll()
      if (pendingLeaveRef.current !== busyEntry) return
      if (!outcome.ok) {
        const failed = { ...busyEntry, busy: false, error: outcome.error || 'Could not save your changes.' }
        pendingLeaveRef.current = failed
        setPendingLeave(failed)
        return
      }
    } else if (choice === 'keep-draft') {
      const outcome = await dirtyRegistry.keepDraftAll()
      if (pendingLeaveRef.current !== busyEntry) return
      if (!outcome.ok) {
        const failed = { ...busyEntry, busy: false, error: outcome.error || 'Could not keep a draft.' }
        pendingLeaveRef.current = failed
        setPendingLeave(failed)
        return
      }
    } else if (choice === 'discard') {
      await dirtyRegistry.discardAll()
      if (pendingLeaveRef.current !== busyEntry) return
    } else {
      pendingLeaveRef.current = null
      setPendingLeave(null)
      current.resolve(false)
      return
    }
    pendingLeaveRef.current = null
    setPendingLeave(null)
    try {
      const result = await current.proceed()
      current.resolve(result)
    } catch {
      current.resolve(false)
    }
  }, [])
  const sessionActions = useMemo(() => ({
    ...rawSessionActions,
    signOut: () => guardLeaveAction(
      {
        kind: 'sign-out',
        title: 'Leave unsaved changes?',
        actionLabel: 'signing out',
      },
      () => rawSessionActions.signOut(),
    ),
  }), [rawSessionActions, guardLeaveAction])
  // Byte-identical to the retired boolean: "live mode with no session: 401s
  // observed -> polls stop, footer says so".
  const authRequired = consoleAuthRequired(session.status)
  // NOT the session gate: this mirrors TOKEN PRESENCE (auth.js localStorage),
  // which is a different truth from "the platform session resolved". It is true
  // at boot before identity has answered, and the three surfaces below
  // (converse mount, Customize entry, CustomizePanel) all want the token, not
  // the session. The controller publishes no token-presence signal, so folding
  // these into `status` would change three truth tables; they stay here.
  const [signedIn, setSignedIn] = useState(() => isSignedIn())
  const investorDemo = signedIn && !serviceState().mode && isInvestorSession()
  // Pause authenticated reads for guests before the session response arrives.
  const knownGuest = consoleKnownGuest({ mock, authConfigured, isSignedIn, authCallback: isAuthRedirectCallback() })
  const is401 = (e) => e?.status === 401 || / -> 401$/.test(String(e?.message || ''))
  const [toolsOpen, setToolsOpen] = useState(false)      // left catalog collapsed by default
  const [authorOpen, setAuthorOpenState] = useState(false)    // author flow (opens on build lane)
  const revealProjectToolsRef = useRef(null)
  const setAuthorOpen = useCallback((next) => {
    if (next === true) revealProjectToolsRef.current?.()
    setAuthorOpenState(next)
  }, [])
  const [authorSeed, setAuthorSeed] = useState('')       // build-lane prefill text
  const [authorSignal, setAuthorSignal] = useState(0)    // bump to re-seed the author flow
  const [authorTargetTool, setAuthorTargetTool] = useState(null)
  // The tool the author card published most recently. The ribbon's Author
  // cluster carries it so "run the one I just made" is a ribbon command too,
  // and says honestly while it has no catalog digest yet.
  const [lastAuthoredTool, setLastAuthoredTool] = useState(null)

  // --- projects / orgs workspace (UI wave 2, item 1) ---

  // --- single-writer checkout lock (item 3) ---
  // W2c (convergence): the lock, the bearer capability, the reload handoff, the
  // Web-Lock authority and the duplicate-tab claim are ALL the shared
  // controller's now (controllers/checkout/). The holder id stays here, in the
  // shell, exactly as it does on /try — it is this surface's session identity,
  // and the controller consumes it.
  const [ownHolder, setOwnHolder] = useState(() => getSessionHolderId())
  // Read at render so a write-path call site can reach the capability without
  // waiting for the controller mount below (drawingAdapters is built first, and
  // the controller needs `drawingState` from the version controller it feeds).
  // Same render-phase ref assignment `catalogUiRef` already uses in this file.
  const checkoutCapabilityRef = useRef(() => null)

  // --- ops drawer (item 2) ---
  const [opsDismissed, setOpsDismissed] = useState(false)
  const [customizeOpen, setCustomizeOpen] = useState(customizeFlag)

  // --- NT2 toast (one slot — newest replaces) + DT2 details drawer ---
  // Slice 13a: the toast is now ONE bus (lib/notifications.js) shared with
  // ToolCast.jsx, read through useToastBus — this closure no longer owns the
  // {id, text, action?} state itself.
  const { toast, showToast, onToastDone, clearToast } = useToastBus()
  const [drawer, setDrawer] = useState(null) // {title, rows[], action?, foot?}

  // --- slice 10b: the shortcut sheet (Shift+? / bar:shortcuts) ---
  const [shortcutsOpen, setShortcutsOpen] = useState(false)
  const [workspaceSearchOpen, setWorkspaceSearchOpen] = useState(false)

  useEffect(() => {
    const onSearchShortcut = (event) => {
      if ((event.metaKey || event.ctrlKey) && event.shiftKey && (event.key === 'k' || event.key === 'K')) {
        event.preventDefault()
        setWorkspaceSearchOpen((open) => !open)
      }
    }
    window.addEventListener('keydown', onSearchShortcut)
    return () => window.removeEventListener('keydown', onSearchShortcut)
  }, [])

  // CAD-12: read-only viewer Measure tool mode (never mutates drawing or history).
  const [measureActive, setMeasureActive] = useState(false)
  const measureActiveRef = useRef(false)
  measureActiveRef.current = measureActive
  const [cockpitPicking, setCockpitPicking] = useState(false)
  const cockpitPickingRef = useRef(false)
  cockpitPickingRef.current = cockpitPicking
  const [commandArmed, setCommandArmed] = useState(false)
  const commandArmedRef = useRef(false)
  commandArmedRef.current = commandArmed
  const onToggleMeasure = useCallback(() => {
    if (measureActiveRef.current) {
      setMeasureActive(false)
      return
    }
    if (topEscapeOwnerId() === 'armed-command') closeTopEscapeOwner()
    setMeasureActive(true)
  }, [])
  const onToggleMeasureKey = useCallback(() => {
    if (measureActiveRef.current) {
      setMeasureActive(false)
      return
    }
    if (cockpitPickingRef.current || commandArmedRef.current
        || workspaceCardRef.current?.dataset.cockpitPicking === '1'
        || topEscapeOwnerId() === 'armed-command') return
    setMeasureActive(true)
  }, [])

  // --- Claude account grant (Concern 2 — the user's Claude login) ---
  // Kept strictly apart from the platform identity above (AUTH.md §0). The token
  // is write-only: we hold linkage status only, never the token itself.
  const [claudeOpen, setClaudeOpen] = useState(false) // header Claude-account popover open
  const [addonsOpen, setAddonsOpen] = useState(false)

  // --- Tenant MCP server registry (standardization slice 8c) ---
  const mcpRegistry = useTenantMcpRegistry({ mock: mock || knownGuest, scopeKey: session.generation })
  const [linkServiceOpen, setLinkServiceOpen] = useState(false)
  // The command bar's @ mounts list gains connected registry servers by
  // LABEL, never by host or any upstream tool name — mergePickerEntries'
  // `resource` shape only ever reads `.name`/`.host` off what we hand it, so
  // the label IS the resource's identity here, the same field the drawer
  // shows, never the router's internal `id`.
  const connectedMcpServers = useMemo(
    () => mcpRegistry.servers
      .filter((server) => server.state === 'connected')
      .map((server) => ({ name: server.label, host: server.host })),
    [mcpRegistry.servers],
  )
  // M5 guided tour: opened ONLY by the ?demo=tour (or ?demo=1) deep-link, and
  // only while mock is active. Exiting clears the tour and leaves you in mock.
  const [tourOn, setTourOn] = useState(() => {
    try { return shouldStartTour(typeof window !== 'undefined' ? window.location.search : '') } catch { return false }
  })
  const [tourLanded, setTourLanded] = useState(true) // did the current beat's real effect land?
  // Was this session deep-linked into the tour? Latched once so exiting the tour
  // still leaves a way back in (the tour re-enters at beat 1).
  const tourAvailable = useRef(false)
  if (tourOn) tourAvailable.current = true
  // P2 wave C-2: the tour funnel. tourStepRef mirrors DemoTour's (uncontrolled)
  // index so exit can say where; setTourStep stamps `tour_step` onto every
  // organic event while the tour is active (design: tour beats ride the REAL
  // handlers, so organic events carry the step instead of tour.* duplicates).
  // The started emit requires the tour to actually RENDER (mock && tourOn:
  // a ?demo=tour deep link in live mode shows no tour and counts nothing,
  // review #428 round-1 blocker 3); step 0 is emitted as reached so per-step
  // dropout starts at the first step.
  const tourStepRef = useRef(0)
  const tourVersionStartRef = useRef(null)
  const [tourEdit, setTourEdit] = useState(null)
  const onTourVersionSeated = useCallback(({ drawingState: seated }) => {
    const start = tourVersionStartRef.current
    if (mock && tourOn && TOUR_STEPS[tourStepRef.current]?.id === 'version'
      && start && start.seq === cannedSeq.current
      && start.drawingId != null && seated?.drawing_id === start.drawingId
      && start.head != null && Number.isFinite(Number(start.head))
      && Number.isFinite(Number(seated.head)) && Number(seated.head) > Number(start.head)
      && Number(seated.version) === Number(seated.head)) {
      setTourLanded(true)
    }
  }, [mock, tourOn])
  const tourStartedRef = useRef(false)
  useEffect(() => {
    if (tourOn && mock && !tourStartedRef.current) {
      tourStartedRef.current = true
      tourStepRef.current = 0
      setTourStep(TOUR_STEPS[0]?.id)
      track('tour.started', tourEntry(window.location, window.navigator))
      track('tour.step_reached', { step_id: TOUR_STEPS[0]?.id })
    }
  }, [tourOn, mock])

  // --- agent tier (two-tier dispatch, wire §11; LIVE only — mock has no harness) ---
  // instanceId: the provider mints one per mount for exactly this proof —
  // the footer stamps it (W4c-0 debt) so e2e can assert ONE workspace
  // controller (= one converse session) the same way it proves one checkout.
  const { converse, instanceId: workspaceInstanceId } = useWorkspaceControllers()
  const {
    sessionId: agentSessionId,
    turns: agentTurns,
    startTurn: startAgentTurn,
    attach: attachAgentSession,
    clear: clearAgentSession,
    setProjectContext,
  } = converse
  // T1 runtime overlay. Reads on load and applies the tenant's colour/copy
  // tokens as CSS custom properties, so an approved change is on screen
  // without a build or a deploy. LIVE only, like the agent tier: mock mode has
  // no tenant to read for, and applying a theme there would be theatre.
  const themeOverlay = useOverlay(agentSessionId, { enabled: !mock && !knownGuest })
  const [pendingApprovalCount, setPendingApprovalCount] = useState(0)
  const [pendingApprovalsUnavailable, setPendingApprovalsUnavailable] = useState(false)
  useEffect(() => {
    if (mock || !agentSessionId) {
      setPendingApprovalCount(0)
      setPendingApprovalsUnavailable(false)
      return undefined
    }
    let closed = false
    const refresh = async () => {
      try {
        const approvals = await listPendingApprovals(agentSessionId)
        if (!closed) {
          setPendingApprovalCount(approvals.length)
          setPendingApprovalsUnavailable(false)
        }
      } catch {
        if (!closed) setPendingApprovalsUnavailable(true)
      }
    }
    void refresh()
    const timer = window.setInterval(refresh, 5000)
    return () => {
      closed = true
      window.clearInterval(timer)
    }
  }, [agentSessionId, mock])

  const viewerRef = useRef(null)
  const [drawingViewerRevision, setDrawingViewerRevision] = useState(0)
  const onDrawingSceneReady = useCallback(() => setDrawingViewerRevision((n) => n + 1), [])
  // S3 Back and Up: ONE bounded navigation history for this viewer (never the
  // operator stage's), plus a size counter so every consumer re-renders when
  // it changes. Cleared on every drawing scope change.
  const viewHistoryRef = useRef(null)
  if (!viewHistoryRef.current) viewHistoryRef.current = createViewHistory()
  const [viewHistorySize, setViewHistorySize] = useState(0)
  const clearViewHistory = useCallback(() => {
    viewHistoryRef.current.clear()
    setViewHistorySize(0)
  }, [])
  const [, setSolarStarterViewerMounted] = useState(false)
  const solarStarterViewerRef = useCallback((viewer) => {
    viewerRef.current = viewer
    // A lazy Viewer can arrive after the engine parsed. Notify App once so
    // EngineDocumentView's onShown effect sees the newly attached viewer.
    if (viewer) setSolarStarterViewerMounted(true)
  }, [])
  const drawingErrorRef = useRef(null)
  const refuseProjectSolar = useCallback((name, context = null) => {
    if (typeof name !== 'string'
      || !name.trim().toLowerCase().startsWith('solar-')
      || !(projectModeRef.current || context?.projectId != null)) return false
    drawingErrorRef.current?.(projectSolarAppReason('project_unavailable'))
    return true
  }, [])
  const catalogUiRef = useRef({})
  const authorSectionRef = useRef(null)
  const authorPendingRef = useRef(false)
  const lastRunRef = useRef(null)       // {tool, params} for the retry affordance
  const barInputRef = useRef(null)      // ⌘K focuses the command bar input

  // Slash-menu skills, fetched once. The registry (commands + skills + tools)
  // is usePickerRegistry below, which follows the catalog's tool list.
  const [catalogSkills, setCatalogSkills] = useState([])
  useEffect(() => {
    if (mock || knownGuest) { setCatalogSkills([]); return undefined }
    let live = true
    fetchSkills().then((r) => { if (live) setCatalogSkills(r.skills || []) })
    return () => { live = false }
  }, [mock, knownGuest])

  const resultBlockRef = useRef(null)   // toast "View" scroll target (result)
  const workspaceCardRef = useRef(null) // toast "View" scroll target (viewer)
  const cannedSeq = useRef(0)           // supersedes an in-flight tour beat (typing + dispatch)
  const runIntentSessionRef = useRef(null)
  if (!runIntentSessionRef.current) {
    runIntentSessionRef.current = `catalog-${mintCorrelationId()}`
  }
  const runIntentStateRef = useRef(null)
  if (!runIntentStateRef.current) {
    runIntentStateRef.current = createRunIntentState(runIntentSessionRef.current)
  }
  const runIntentSeqRef = useRef(0)

  const isEditFixture = mock && fixtureParam === 'edit'
  const applyDrawingIntake = useCallback((nextIntake) => {
    if (!projectModeRef.current) viewerRef.current?.applyVersion(nextIntake)
  }, [])
  const applySelectedDrawingIntake = useCallback((nextIntake) => {
    if (nextIntake?.source !== 'bridge' && localCadBridgeRef.current?.snapshot().running) stopLocalCad({ discard: true })
    applyDrawingIntake(nextIntake)
  }, [applyDrawingIntake, stopLocalCad])
  const resetDrawingSelection = useCallback(() => {
    setSelectedHandle(null)
    setPendingEdit(null)
    clearViewHistory()
  }, [clearViewHistory])
  const reportDrawingError = useCallback((error, { operation } = {}) => {
    if (operation === 'undo' || operation === 'redo') drawingErrorRef.current?.(error)
  }, [])
  const drawingAdapters = useMemo(() => ({
    loadHead: (drawingId) => getDrawingIntake(mock, drawingId, 'head'),
    loadVersion: (drawingId, version) => getDrawingIntake(mock, drawingId, version),
    loadVersions: (drawingId, options) => getDrawingVersions(mock, drawingId, options),
    undoVersion: (drawingId) => undoDrawing(mock, drawingId, checkoutCapabilityRef.current()),
    redoVersion: (drawingId) => redoDrawing(mock, drawingId, checkoutCapabilityRef.current()),
  }), [mock])
  const drawing = useDrawingVersionController({
    ...drawingAdapters,
    formatError: humanizeError,
    onApplyIntake: applySelectedDrawingIntake,
    onResetSelection: resetDrawingSelection,
    onError: reportDrawingError,
    onVersionEvent: onTourVersionSeated,
  })
  const {
    intake,
    versionIntake,
    shown,
    visibleLayers: standaloneVisibleLayers,
    drawingState,
    canUndo: standaloneCanUndo,
    canRedo: standaloneCanRedo,
    versionBusy,
    overlayStale,
    historyOpen,
    history,
    historyError: historyErr,
    historyErrorStatus,
    historyLoading,
    previewing,
    refreshFailure: refreshFail,
    unreadableHead,
    mutationsBlocked: versionMutationsBlocked,
    actions: drawingActions,
  } = drawing
  const {
    reset: resetDrawing,
    seatIntake,
    seatVersion: seatDrawingVersion,
    setVisibleLayers: setStandaloneVisibleLayers,
    setOverlayStale,
    undo: undoDrawingVersion,
    redo: redoDrawingVersion,
    loadHistory,
    toggleHistory: onToggleHistory,
    closeHistory,
    previewVersion: onPreviewVersion,
    backToHead: onBackToHead,
    markRefreshFailure,
    retryRefresh: onRetryViewerRefreshRaw,
    recordRestore: onRestoreCommitted,
    recordCommittedUnreadableHead,
    retryUnreadableHead: retryUnreadableHeadRaw,
  } = drawingActions
  const onRetryViewerRefresh = useCallback((...args) => {
    closeStartForChange()
    return onRetryViewerRefreshRaw(...args)
  }, [onRetryViewerRefreshRaw, closeStartForChange])
  const retryUnreadableHead = useCallback((...args) => {
    closeStartForChange()
    return retryUnreadableHeadRaw(...args)
  }, [retryUnreadableHeadRaw, closeStartForChange])
  const platform = usePlatformTrustController({ mock, guestReadsPaused: knownGuest || session.reason === 'signed_out' })
  const {
    usage,
    usageAt,
    health,
    healthError,
    healthLoading,
    usageLoading,
    entitlements,
    entLoading,
    grant,
    grantLoading,
    grantBusy,
    grantErr,
    actions: platformActions,
  } = platform
  const {
    loadUsage,
    loadHealth,
    linkClaude: onLinkClaude,
    unlinkClaude: onUnlinkClaude,
  } = platformActions
  const workspaceServices = useMemo(() => ({
    createOrg,
    listProjects,
    createProject,
    openProject,
    // A 409 on first-workspace create adopts the org the verified session resolves to.
    resolveOrgId: async () => (await getSessionIdentity(false)).org,
  }), [])
  // First sign-in creates the caller's workspace without a prompt; the
  // handler (assigned below, once identity state exists) re-reads tenant
  // state in place so no reload is needed.
  const autoProvisionEnabled = !mock && !knownGuest && authConfigured && signedIn
  const workspaceProvisionedRef = useRef(null)
  const bootLinkRef = useRef(null)
  if (bootLinkRef.current === null) {
    bootLinkRef.current = parseObjectLink(typeof window === 'undefined' ? '' : window.location.search)
  }
  const workspaceController = useWorkspaceController({
    initialProjectId: bootLinkRef.current.projectId,
    mock,
    readsPaused: knownGuest || session.reason === 'signed_out',
    services: workspaceServices,
    readRouteProjectId: () => parse().projectId,
    readRouteDrawingId: () => parse().drawingId,
    formatError: humanizeError,
    autoProvision: {
      enabled: autoProvisionEnabled,
      onProvisioned: (org) => workspaceProvisionedRef.current?.(org),
    },
  })
  const {
    orgId,
    projects,
    projectsError: projectsErr,
    openReason,
    projectsLoading,
    openProjectId,
    workspace,
    canonicalVersionId,
    workspaceLoading: wsLoading,
    workspaceError: wsError,
    orgBusy,
    projectBusy,
    adoptOrgId,
    openProject: rawOpenProject,
    createOrg: createWorkspaceOrg,
    createProject: createWorkspaceProjectRequest,
    rehydrate,
    closeProject: rawCloseProject,
    selectCanonicalVersion,
  } = workspaceController
  const onOpenProject = useCallback((projectId, ...rest) => {
    const snap = workspaceController.getSnapshot()
    const binding = rest[0]
    const sameTarget = projectId === snap.openProjectId
      && (!binding?.input_version_id || binding.input_version_id === snap.canonicalVersionId)
    if (sameTarget) return rawOpenProject(projectId, ...rest)
    return guardLeaveAction(
      {
        kind: 'project-switch',
        title: 'Leave unsaved changes?',
        actionLabel: 'switching projects',
      },
      () => rawOpenProject(projectId, ...rest),
    )
  }, [workspaceController, rawOpenProject, guardLeaveAction])
  const onCloseProject = useCallback((...args) => (
    guardLeaveAction(
      {
        kind: 'project-close',
        title: 'Leave unsaved changes?',
        actionLabel: 'closing this project',
      },
      () => rawCloseProject(...args),
    )
  ), [rawCloseProject, guardLeaveAction])
  const createWorkspaceProject = useCallback((name) => {
    if (typeof name !== 'string' || !name.trim()) return null
    return guardLeaveAction(
      {
        kind: 'project-switch',
        title: 'Leave unsaved changes?',
        actionLabel: 'creating a new project',
      },
      () => createWorkspaceProjectRequest(name, { requireCreated: true }),
    )
  }, [createWorkspaceProjectRequest, guardLeaveAction])
  const deviceRegistry = useDeviceRegistry({ mock: mock || knownGuest, projectId: openProjectId })
  const [linkDeviceOpen, setLinkDeviceOpen] = useState(false)
  useDrawingScopeReset(openProjectId)
  useLayoutEffect(() => {
    // A project or drawing change retires any queued product-tab switch.
    request(committedSurfaceRef.current)
  }, [openProjectId, REQUESTED_DRAWING_ID, labStatus, request])
  const [projectPane, setProjectPane] = useState(null)
  const [conversationSource, setConversationSource] = useState(null)
  const [commandTranscriptHost, setCommandTranscriptHost] = useState(null)
  const [cadCommandHost, setCadCommandHost] = useState(null)
  const [conversationDestination, setConversationDestination] = useState(null)
  const [annotationSource, setAnnotationSource] = useState(null)
  const [annotationDestination, setAnnotationDestination] = useState(null)
  const [authorSource, setAuthorSource] = useState(null)
  const [authorDestination, setAuthorDestination] = useState(null)
  const [authorFallback, setAuthorFallback] = useState(null)
  const [settingsDestination, setSettingsDestination] = useState(null)
  const [labDestination, setLabDestination] = useState(null)
  const [boardJob, setBoardJob] = useState(null)
  const [boardTransferStatus, setBoardTransferStatus] = useState('')
  const boardPreviewRunRef = useRef(null)
  const boardTransferScopeRef = useRef(null)
  const beginBoardTransfer = useAsyncScope([openProjectId, drawingState?.drawing_id, REQUESTED_DRAWING_ID, activeSurface])
  useLayoutEffect(() => {
    const previous = boardTransferScopeRef.current
    if (!previous || previous.projectId !== openProjectId || previous.drawingId !== drawingState?.drawing_id
      || previous.requestedDrawingId !== REQUESTED_DRAWING_ID || previous.surface !== activeSurface || (previous.previewing && !previewing)) {
      boardTransferScopeRef.current = { projectId: openProjectId, drawingId: drawingState?.drawing_id,
        requestedDrawingId: REQUESTED_DRAWING_ID, surface: activeSurface, previewing }
      boardPreviewRunRef.current = null
      setBoardTransferStatus('')
    } else previous.previewing = previewing
  }, [openProjectId, drawingState?.drawing_id, REQUESTED_DRAWING_ID, activeSurface, previewing])
  useEffect(() => {
    const retireBoardTransfer = () => {
      boardTransferScopeRef.current = { ...boardTransferScopeRef.current }
      boardPreviewRunRef.current = null
      setBoardTransferStatus('')
    }
    window.addEventListener('popstate', retireBoardTransfer)
    window.addEventListener('leaf:navigate', retireBoardTransfer)
    return () => {
      window.removeEventListener('popstate', retireBoardTransfer)
      window.removeEventListener('leaf:navigate', retireBoardTransfer)
      boardTransferScopeRef.current = null
      boardPreviewRunRef.current = null
    }
  }, [])
  useEffect(() => {
    setProjectPane(null)
    setBoardJob(null)
  }, [openProjectId])
  const onLifecycleProjectDeleted = useCallback((projectId, receiptId) => {
    if (projectId && workspaceController.getSnapshot().openProjectId === projectId) {
      rawCloseProject()
      setProjectPane(null)
      setBoardJob(null)
    }
    showToast({
      text: receiptId
        ? `Project deleted. Receipt: ${receiptId}`
        : 'Project deleted.',
    })
    void workspaceController.loadProjects()
  }, [workspaceController, rawCloseProject, showToast])
  // What the panels/legend/selection reflect: a read-only version PREVIEW wins,
  // else the applied write-loop version, else the base intake.
  // The MOUNTED DRAWING's own name — deliberately NOT called a project. It is
  // null when nothing is mounted, so the workspace-project derivation can tell
  // "a drawing is open, no project" apart from "nothing is open at all".
  const drawingName = drawingHeaderName(shown, activeIntake, engineDocument)
  // Prose fallback for the "What should Leaf do to <em>…</em>?" headline only.
  const projectName = drawingName || 'your project'
  // Honest identity: tenant id and tier are DISTINCT. tenant defaults to "demo"
  // off-auth; tier is only known when the session echo carries it (auth live).
  const tenantLabel = tenant || 'demo'
  const tierDisplay = entitlements?.tier || tier || 'not available'
  // Entitlement tier prefers the policy read (authoritative) over the session echo.
  const entTier = entitlements?.tier || tier || 'demo'
  const gateTier = entTier

  // Real entitlement gates. Unknown capability (mock, or endpoint undeployed ->
  // entitlements null) resolves permissive (true) — byte-identical to today's
  // ungated demo. When a policy IS present, a false value genuinely disables the
  // affordance (the server enforces it too, so this only mirrors reality).
  const entOf = useCallback((key) => {
    const e = entitlements && entitlements.entitlements
    if (!e || typeof e[key] === 'undefined' || e[key] === null) return true
    return e[key] !== false
  }, [entitlements])
  const canRunWrite = entOf('run_write')
  // Platform self-edit is the ONE capability that never falls back permissive:
  // entOf treats unknown as allowed (demo parity), but an admin-only lane must
  // read as absent unless the policy read explicitly grants it. Strict `=== true`
  // keeps the drawer unreachable in mock and on tiers below admin even with
  // ?customize=1 in the URL (the server enforces the same gate regardless).
  const platformCustomizeEntitled = entitlements?.entitlements?.platform_customize === true
  const canOpenCustomize = !mock && signedIn && platformCustomizeEntitled
  // Build routes through the SHARED helper (platformTrustModel) so every
  // surface — this legacy /app shell and ToolCast's /try — applies the same
  // entitlement-AND-availability rule: a tier may hold `build` while the R5
  // authoring stage is off, and Generate must not render enabled then.
  const canBuild = entitlementAllowed(entitlements, 'build')
  // Agent tier gate: LIVE only (mock has no harness — behavior stays exactly
  // today's), and only when the plan doesn't explicitly exclude `converse`
  // (unknown/undeployed policy resolves permissive, like every other gate).
  const canConverse = entOf('converse')
  const agentDisabled = mock || !canConverse
  const surfaceSlots = useSurfaceContract(activeSurface, mock)
  const catalogRunContext = useMemo(() => createCatalogRunContext({
    tenantId: tenant || config.tenant,
    orgId,
    projectId: openProjectId || null,
    workspace,
    selectedVersionId: canonicalVersionId,
    drawingState,
    fallbackDrawingId: REQUESTED_DRAWING_ID,
  }), [tenant, orgId, openProjectId, workspace, canonicalVersionId, drawingState])
  const catalogRunContextRef = useRef(catalogRunContext)
  catalogRunContextRef.current = catalogRunContext
  const projectMode = !mock && !!openProjectId
  projectModeRef.current = projectMode
  const [projectEditorTarget, setProjectEditorTarget] = useState(null)
  const [projectEditorEngine, setProjectEditorEngine] = useState(null)
  const projectEditorBinding = projectEditorScope({ enabled: projectMode && session.status === 'active',
    orgId, projectId: openProjectId, workspace, versionId: canonicalVersionId })
  const projectEditorKey = projectDrawingEditorScopeKey(projectEditorBinding)
  const projectSelectedDrawingVersion = workspace?.drawing_versions?.find((row) => row.version_id === canonicalVersionId)
  useLandOnQueryDrawing({ mock, openProjectId, workspace, canonicalVersionId, selectCanonicalVersion })
  useStudioRoute({
    mock,
    projectId: openProjectId,
    drawingId: openProjectId ? (projectSelectedDrawingVersion?.drawing_id ?? null) : DRAWING_SOURCE,
    canonicalVersionId,
    surface: activeSurface,
    pane: projectPane,
    workspace,
    openReason,
    openProject: onOpenProject,
    closeProject: onCloseProject,
    selectDrawingVersion: selectCanonicalVersion,
    selectSurface: setActiveSurface,
    selectPane: setProjectPane,
    selectStandaloneDrawing: selectNoticeDrawing,
  })
  const landedLinkDrawingRef = useRef(new Set())
  useEffect(() => {
    const targetDrawingId = bootLinkRef.current?.drawingId
    if (!targetDrawingId || mock || !openProjectId || !workspace) return
    const key = JSON.stringify([openProjectId, targetDrawingId.toLowerCase()])
    if (landedLinkDrawingRef.current.has(key)) return
    const currentDrawingId = projectSelectedDrawingVersion?.drawing_id
    if (typeof currentDrawingId === 'string' && currentDrawingId.toLowerCase() === targetDrawingId.toLowerCase()) {
      landedLinkDrawingRef.current.add(key)
      return
    }
    const versionId = queryDrawingVersionId({ workspace, openProjectId, drawingId: targetDrawingId })
    if (versionId == null) return
    landedLinkDrawingRef.current.add(key)
    if (versionId !== canonicalVersionId) selectCanonicalVersion(versionId)
  }, [mock, openProjectId, workspace, projectSelectedDrawingVersion, canonicalVersionId, selectCanonicalVersion])
  const canUndo = projectMode ? !!projectSelectedDrawingVersion && !!projectEditorTarget?.restoreVersion
    && workspace.drawing_versions.some((row) => row.drawing_id === projectSelectedDrawingVersion.drawing_id
      && row.seq < projectSelectedDrawingVersion.seq) : standaloneCanUndo
  const canRedo = !projectMode && standaloneCanRedo
  // The File panel's Download DXF: the selected SAVED project version's verified bytes, only while the
  // editor target is for exactly that version. Standalone has no such source.
  const projectDxfDownload = useMemo(() => projectMode && projectSelectedDrawingVersion && projectEditorTarget?.readVersion
    && projectEditorTarget.headVersion === projectSelectedDrawingVersion.version_id
    ? { key: projectEditorTarget.scopeKey, versionId: projectSelectedDrawingVersion.version_id, read: projectEditorTarget.readVersion }
    : null, [projectMode, projectSelectedDrawingVersion, projectEditorTarget])
  const hasVersions = versionsAvailable({ projectMode, projectVersion: projectSelectedDrawingVersion, drawingState })
  const projectSolarAccountScope = composerDraftAccountScope()
  const projectSolarSession = {
    authenticated: !mock && session.status === 'active',
    actorId: projectSolarAccountScope && projectSolarAccountScope !== 'guest' ? projectSolarAccountScope : null,
    generation: session.generation,
  }
  // Discovery names the loaded empty project, never a retained standalone drawing.
  const catalogDiscovery = useMemo(() => projectMode && signedIn
    && projectSolarSession.authenticated && projectSolarSession.actorId && !wsLoading && !wsError
    && orgId && workspace?.project?.project_id === openProjectId
    && [workspace?.org_id, workspace?.project?.org_id].every((id) => id == null || id === orgId)
    && Array.isArray(workspace?.drawing_versions) && workspace.drawing_versions.length === 0
    && canonicalVersionId == null && ['project', 'ship'].includes(surfaceSlots.toolbar.profile)
    ? { projectId: openProjectId, orgId, actorId: projectSolarSession.actorId,
      generation: projectSolarSession.generation, profile: surfaceSlots.toolbar.profile } : null,
  [projectMode, signedIn, projectSolarSession.authenticated, projectSolarSession.actorId,
    projectSolarSession.generation, wsLoading, wsError, orgId, workspace, openProjectId,
    canonicalVersionId, surfaceSlots.toolbar.profile])
  const projectSolarClientRef = useRef(null)
  const createProjectSolarScopeClient = useCallback(() => {
    const client = createProjectSolarClient()
    projectSolarClientRef.current = client
    return client
  }, [])
  const projectSolar = useProjectSolarScope(
    { projectMode, runContext: catalogRunContext, session: projectSolarSession },
    { createClient: createProjectSolarScopeClient },
  )
  useEffect(() => {
    const controller = session.controller
    let generation = controller.getSnapshot().generation
    return controller.subscribe(() => {
      const next = controller.getSnapshot()
      if (mock || next.status !== 'active' || next.generation !== generation) {
        projectSolarClientRef.current?.setScope(null, null)
      }
      generation = next.generation
    })
  }, [session.controller, mock])
  const projectSolarLoginRef = useRef(null)
  projectSolarLoginRef.current = {
    projectSolar,
    generation: session.generation,
    controller: session.controller,
  }
  const catalogServices = useMemo(() => ({
    getTools,
    getCapabilities,
    routePrompt: nlPrompt,
    get projectSolarClient() { return projectSolarClientRef.current },
  }), [])
  const labEnabled = import.meta.env.DEV && labPreviewEnabled()
  const labContext = {
    enabled: labEnabled, mock, session, accountScope: projectSolarAccountScope,
    tenant, orgId, openProjectId, workspace, wsLoading,
  }
  const engineViewArmed = useEngineViewArmed(projectMode)
  const catalogAdapters = useMemo(() => ({
    humanizeError,
    isUnauthorized: (error) => error?.status === 401 || / -> 401$/.test(String(error?.message || '')),
    thresholds: THRESHOLDS,
    previewRoute: matchPrompt,
    commitDecision: (decision) => catalogUiRef.current.armDecision?.(decision),
    dismissDecision: () => {
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    },
    openAuthor: (text) => {
      if (!authorPendingRef.current) setAuthorTargetTool(null)
      setAuthorSeed(text)
      setAuthorSignal((value) => value + 1)
      setAuthorOpen(true)
      setTimeout(() => authorSectionRef.current?.scrollIntoView({ block: 'nearest' }), 0)
    },
    startAgentTurn: (...args) => catalogUiRef.current.startAgentTurn?.(...args),
    openProjectSource: (...args) => catalogUiRef.current.openProjectSource?.(...args),
    agentBannerFor,
    // W2b: same edge, same source name /try already uses. The controller
    // records WHICH surface refused (`sources`) instead of collapsing every
    // observer onto one shared boolean.
    onAuthRequired: () => sessionActions.requireAuth('catalog'),
    // W4f slice B: a bare CAD command word on a drafting surface (LINE, C,
    // MOVE ...) is handed to the engine's CommandLineArmer through ONE window
    // event instead of the router. The surface gate rides a ref written each
    // render (drawingCommandOnRef) so this memo stays stable.
    drawingCommand: (text) => {
      if (!drawingCommandOnRef.current) return false
      const command = parseDrawingCommand(text)
      if (!command) {
        const point = { text, handled: false }
        window.dispatchEvent(new CustomEvent('cockpit:point', { detail: point }))
        if (point.handled) return true
        if (parsePointExpression(text) !== null) {
          showToast({ text: 'Start a drawing command before entering a point.' })
          return true
        }
        return false
      }
      // W4g-7b-05c: a deferred word (LEADER, BLOCK, GROUP, UNGROUP) carries
      // its frozen reason through the same event, so the Armer can surface it
      // instead of silently dropping the word.
      const detail = command.reason
        ? { group: command.group, op: command.op, reason: command.reason }
        : { group: command.group, op: command.op }
      returnToDrawing()
      window.dispatchEvent(new CustomEvent(COCKPIT_COMMAND_EVENT, { detail }))
      return true
    },
  }), [sessionActions, showToast, returnToDrawing])
  const drawingCommandOnRef = useRef(false)
  const [armedPromptAsk, setArmedPromptAsk] = useState('')
  useEffect(() => {
    const beforeArmedAction = () => {
      if (armedPromptAsk) returnToDrawing()
    }
    window.addEventListener('cockpit:point', beforeArmedAction, true)
    window.addEventListener('cockpit:run', beforeArmedAction, true)
    return () => {
      window.removeEventListener('cockpit:point', beforeArmedAction, true)
      window.removeEventListener('cockpit:run', beforeArmedAction, true)
    }
  }, [armedPromptAsk, returnToDrawing])
  useEffect(() => {
    const onArmed = (event) => {
      const hasArmed = event.detail !== null && event.detail !== undefined
      commandArmedRef.current = hasArmed
      setCommandArmed(hasArmed)
      setArmedPromptAsk(typeof event.detail?.ask === 'string' ? event.detail.ask : '')
    }
    window.addEventListener('cockpit:armed', onArmed)
    window.dispatchEvent(new CustomEvent('cockpit:armed-request'))
    return () => window.removeEventListener('cockpit:armed', onArmed)
  }, [])
  // The refusal copy's closing sentence points at the Claude accounts panel
  // only where that panel exists. It is mounted under `{!mock && ...}` below
  // and self-guards with `if (mock) return null`, so this is the same answer
  // the control gives itself. The transports read it (they are plain functions
  // with no props to thread), and it fails honest: false until answered.
  useEffect(() => { setCredentialMountAvailable(!mock) }, [mock])

  const { state: catalogState, actions: catalogActions, controller: catalogController } = useCatalogController({
    services: catalogServices,
    adapters: catalogAdapters,
    context: { mock, entitlements, running: false, agentDisabled,
      guestReadsPaused: knownGuest,
      ...(projectMode ? {
        solarBinding: projectSolar.ready ? projectSolar.scope.binding : null,
        authorityKey: projectSolar.ready ? projectSolar.scope.authorityKey : null,
        projectIntents: PROJECT_SOLAR_INTENTS,
        catalogDiscovery,
        drawingId: null, drawing_id: null, drawingVersion: null, drawing_version: null,
      } : {}),
    },
  })
  const { planMode, planAvailable, enterPlanMode, onTogglePlanMode, startComposerTurn } = useComposerPlanMode(
    agentSessionId, !mock && !knownGuest, catalogController, startAgentTurn,
  )
  const {
    tools,
    toolsError: toolsErr,
    catalog,
    catalogError: catalogErr,
    openFamilies,
    openTool,
    prompt,
    route,
    routing,
    routeError: routeErr,
    agentMode,
    agentBanner,
    secretRefusal,
    hintLane,
    runnableTools: slashTools,
    capabilityCount: capCount,
  } = catalogState
  // Slash-menu registry: commands + skills + tools in one tenant-scoped
  // catalog. Refetched whenever the catalog's tool list changes, so a tool
  // published mid-session reaches the picker without a page reload. Resolves
  // to [] on any failure, in which case the picker falls back to the catalog
  // lane's runnable tools, so a registry outage costs the menu nothing.
  // The demo never asks the server for the registry; the picker falls back to the catalog lane as on a registry outage.
  const registryEntries = usePickerRegistry(!mock && !knownGuest, tools)
  // Initialize before the catalog's passive startup, and follow every manifest
  // surface change. An empty family list admits project conversation fallback;
  // null keeps the surface's normal named-tool admission.
  useLayoutEffect(() => {
    catalogController.setContext(catalogContextForSurface(
      PRODUCT_SURFACES.find(surface => surface.id === activeSurface),
    ))
  }, [activeSurface, catalogController])
  const composerProjectRef = useRef({ orgId, openProjectId })
  useLayoutEffect(() => {
    const previous = composerProjectRef.current
    composerProjectRef.current = { orgId, openProjectId }
    if (previous.orgId !== orgId || previous.openProjectId !== openProjectId) {
      catalogActions.resetTransient()
      catalogActions.setPrompt('')
    }
  }, [orgId, openProjectId, catalogActions])
  const {
    retryTools,
    // The awaitable catalog refetch. `loadCatalog` regroups families; this is
    // the flat runnable list the published-tool resolver needs.
    loadTools: loadCatalogTools,
    loadCatalog,
    refreshCatalog,
    upsertTool,
    toggleFamily,
    setFamilyOpen,
    openTool: setOpenTool,
    resetTransient: resetCatalogTransient,
    openAgentMode,
    clearAgentMode,
    clearAgentBanner,
    setPrompt: onPromptChange,
    dismissRoute,
    commitDecision: commitCatalogDecision,
    pickAlternative: onPickAlternative,
    clearRouteError,
  } = catalogActions
  // A build the transcript's AuthoringCard watched publish (its Deploy click or
  // the stage read) refreshes the catalog once; the controller's claim dedupes
  // it against ConversePanel's request_publication path.
  useCatalogPublicationRefresh(catalogController.consumeCatalogPublication, refreshCatalog)

  // Claude account (Concern 2) authoring gate. Only fires when we DEFINITELY know
  // the tenant has no linked Claude grant (live + grant read + linked === false).
  // Unknown linkage (mock, or the endpoint undeployed -> grant === null) never
  // gates — authoring stays byte-identical to today (template path unaffected).
  const claudeNotLinked = !mock && !!grant && grant.linked === false

  // Handlers for registry entries of kind "command". This map IS the gate:
  // composer.js filterRunnable drops any command whose action is missing here,
  // so the picker cannot list something that would do nothing. A command
  // becomes visible the moment its handler lands — `/stop` stays hidden until
  // the composer can reach the converse panel's interrupt, which is the next
  // chip rather than a promise made in a menu.
  //
  // Placed after the catalog-controller destructuring that binds
  // `onPromptChange` (the canonical way to set the well's text — it also
  // invalidates a stale route) and before the JSX that reads this map.
  const slashCommandActions = useMemo(() => slashCommandHandlers(['slash:help'], {
    // The menu IS the help: reopen it on a bare slash and put the caret back
    // in the well so the next keystroke filters.
    onHelp: () => {
      onPromptChange('/')
      barInputRef.current?.focus()
    },
  }), [onPromptChange])

  // --- single-writer checkout (item 3) ---
  // W2c: the SHARED controller. It owns the /versions read and its sequence
  // fence, the fail-closed `unknown` state, the derived lock (including the
  // unproven-own-lock correction this shell used to compute inline), the bearer
  // capability, take/release, the beforeunload reload handoff, the Web-Lock
  // authority and the duplicate-tab holder claim.
  //
  // ONE INSTANCE PER PAGE, the same argument W2b made for the session
  // controller: SiteRoot renders scene 'app' (this component) and scenes
  // site|tool (StageScene -> ToolCast, which mounts the other instance) in
  // mutually exclusive arms of ONE ternary, and SiteRoot itself mounts none. So
  // the console mounting its own is exactly one live instance per page load,
  // and appCheckoutWiring.test.js pins that this file contains exactly one
  // mount. Hoisting a shared instance into SiteRoot was rejected for the same
  // reason: it would hand the console and the stage one lock — one capability,
  // one holder id, one authority — that neither owns.
  const checkout = useCheckoutController({
    mock,
    // Scope-reset contract (ACCEPTANCE, binding). While the identity stands,
    // this is byte-identical to the retired `resolveCheckoutDrawingId` call:
    // the version chain wins, the booted identity is the fallback. A tenant
    // switch voids the identity and the scope goes with it — see
    // checkoutScopeDrawingId for why abandoning beats releasing.
    drawingId: knownGuest ? null : checkoutScopeDrawingId({
      identityDrawingId: projectMode ? null : REQUESTED_DRAWING_ID,
      drawingState,
      requestedDrawingId: REQUESTED_DRAWING_ID,
    }),
    holder: ownHolder,
    // The console knows its boot drawing (DrawingIdentityProvider seeds console
    // mode unconditionally), so the handoff is bootstrapped in the render phase
    // and the claim deferral is decided before the first effect runs — the
    // ordering the retired block got from its own render-phase bootstrap.
    bootDrawingId: projectMode ? null : REQUESTED_DRAWING_ID,
    deferForAuthCallback: isAuthRedirectCallback(),
    onHolderRemint: setOwnHolder,
  })
  checkoutCapabilityRef.current = checkout.actions.getCapability
  const reviewFirst = ENV_STUDIO_CONCEPT_C && !!studioGround && surfaceSlots.chrome.cockpit
    && (activeSurface === 'cad' || activeSurface === 'solar')
  // `?demo=locked` (DEV-only) fabricates ANOTHER session's lock so the chip and
  // the write suppression can be exercised without touching the demo drawing's
  // real manifest. It replaces the DERIVED state only — the controller's scope,
  // capability and server reads are untouched — which is exactly where the
  // retired block applied it (on top of lockState, never on the fetched record).
  const lock = demoLocked
    ? deriveCheckout(
      { holder: 'another-session', acquired: new Date().toISOString(), expires: new Date(Date.now() + 3600e3).toISOString() },
      ownHolder,
      Date.now(),
      // The REAL unknown, never a synthetic one: `?demo=locked` fabricates a
      // holder, never an answer. A read still in flight or failed keeps
      // suppressing writes exactly as it does without the hook.
      checkout.unknown,
      mock && !reviewFirst,
      !!checkout.actions.getCapability(),
    )
    : checkout
  const otherHeldCheckout = lock.lockedByOther
  const heldByUs = lock.heldByUs
  // A retained checkout alone never opts a newly opened document into editing.
  const cadDocument = useMemo(() => ({}), [reviewFirst, mock, openProjectId, ownHolder,
    REQUESTED_DRAWING_ID, drawingState?.drawing_id, projectSelectedDrawingVersion?.drawing_id,
    activeIntake?.documentId, session.generation])
  const [editingDocument, setEditingDocument] = useState(null)
  const [coarsePhone, setCoarsePhone] = useState(() => {
    try { return window.matchMedia(COARSE_PHONE_QUERY).matches } catch { return false }
  })
  useEffect(() => {
    let mq
    try { mq = window.matchMedia(COARSE_PHONE_QUERY) } catch { return undefined }
    const sync = () => setCoarsePhone(mq.matches)
    mq.addEventListener?.('change', sync)
    return () => mq.removeEventListener?.('change', sync)
  }, [])
  const ownsDrawing = mock ? !demoLocked : projectMode
    ? projectSolar.ready && projectSolar.checkout.ownsCheckout : heldByUs
  const cadReview = reviewFirst && (coarsePhone || editingDocument !== cadDocument || !ownsDrawing
    || !!previewing || localCadActive || knownGuest)
  // Keep the same read-only tour if the phone rotates before the last step.
  const [phoneTour, setPhoneTour] = useState(false)
  useEffect(() => {
    if (!tourOn || coarsePhone) setPhoneTour(tourOn && coarsePhone)
  }, [tourOn, coarsePhone])
  const demoSteps = tourStepsForBuildAccess(canBuild && !notYetAvailable('shared.author-tool'), coarsePhone || phoneTour)
  const drawingMutationsBlocked = versionMutationsBlocked || cadReview || coarsePhone
  const writeLocked = lock.writeLocked || drawingMutationsBlocked

  // Current open project's display name (from the hydration payload, else the list).
  const currentProjectName = openProjectId
    ? (workspace?.project?.name
        || projects.find((p) => (p.project_id || p.id) === openProjectId)?.name
        || null)
    : null

  // The ONE workspace-project derivation this shell renders (F-9). Header chip,
  // continuity rail, and the Browser / Solar CAD cards all read THIS — before,
  // each derived its own answer and they contradicted each other in production.
  const workspaceProjectState = useMemo(() => deriveWorkspaceProjectState({
    openProjectId,
    workspace,
    workspaceLoading: wsLoading,
    workspaceError: wsError,
    projectName: currentProjectName,
    drawingName,
    orgId,
    projectsUnavailable: projectsErr,
    mock,
    // Only a known non-upload id (the sample drawing) takes the action away.
    drawingAttachable: drawingState?.drawing_id ? isAccountUploadDrawingId(drawingState.drawing_id) : true,
  }), [openProjectId, workspace, wsLoading, wsError, currentProjectName, drawingName, orgId, projectsErr, mock, drawingState?.drawing_id])

  // color-by-layer, stable across renders (keyed to base intake identity)
  const colorForLayer = useMemo(() => {
    const layers = intake?.layers || []
    const map = {}
    layers.forEach((l, i) => { map[l] = PALETTE[i % PALETTE.length] })
    return (layer) => map[layer] || '#9fb3c8'
  }, [intake])

  // Either session route proves sign-in; identity also covers empty workspaces
  // and canonical project deep links. Share reply fences and publish only the
  // first proof, so an old token/project cannot publish into a new one.
  const sessionAuthorization = authHeaders().Authorization
  const [identityFailure, setIdentityFailure] = useState(null)
  const sessionProofScope = useMemo(() => ({}), [mock, orgId, openProjectId,
    sessionAuthorization, session.tokenRevision, session.recoveries, intakeRetryKey])
  const [meterScope, setMeterScope] = useState(null)
  const [aiIdentity, setAiIdentity] = useState(null)
  const [openMeterScope, setOpenMeterScope] = useState(null)
  const [ticketsScope, setTicketsScope] = useState(null)
  const [ticketReadyCount, setTicketReadyCount] = useState(0)
  const ticketInboxRef = useRef(null)
  const ticketsEnabled = !mock && !knownGuest && ticketsScope === sessionProofScope && session.status === 'active'
  const openTickets = useCallback((draft = null) => {
    ticketInboxRef.current?.open(draft)
  }, [])
  const meter = useCostMeter({
    enabled: meterScope === sessionProofScope && session.status === 'active',
    tenantId: tenant, sessionScope: sessionProofScope, mock, knownGuest,
  })
  const meterOpen = meter.enabled && openMeterScope === sessionProofScope
  const sessionProofScopeRef = useRef(sessionProofScope)
  sessionProofScopeRef.current = sessionProofScope
  const sessionProof = useMemo(() => {
    let proven = false
    // A 401 may arrive after the transport cleared its rejected token. A
    // different stored token always belongs to a new proof.
    const current = (allowClearedToken = false) => sessionProofScopeRef.current === sessionProofScope
      && (mock || (session.controller.getSnapshot().tokenRevision === session.tokenRevision
        && session.controller.getSnapshot().recoveries === session.recoveries
        && session.controller.getSnapshot().reason !== 'signed_out'
        && (authHeaders().Authorization === sessionAuthorization
          || (allowClearedToken && !authHeaders().Authorization))))
    const activate = ({ tenant: t, tier: ti, org: o }) => {
      if (mock || proven || !current()) return
      sessionActions.activate({ tenant: t, tier: ti, org: o })
      if (session.controller.getSnapshot().status !== 'active') return
      proven = true
      setTenant(t); setTier(ti); setOrg(o)
      setSignedIn(isSignedIn())
      if (o) adoptOrgId(o)
    }
    return { current, activate }
  }, [mock, sessionProofScope, sessionAuthorization, session.tokenRevision, session.recoveries,
      session.controller, sessionActions, adoptOrgId])
  useEffect(() => {
    let alive = true
    const current = () => alive && sessionProof.current(true)
    setIdentityFailure(null)
    setTenant(null); setTier(null); setOrg(null)
    if (mock) return () => { alive = false }
    if (session.controller.getSnapshot().reason === 'signed_out') return () => { alive = false }
    sessionActions.checking()
    getSessionIdentity(false)
      .then((identity) => {
        if (!current()) return
        setMeterScope(identity.costMeterEnabled ? sessionProofScope : null)
        setTicketsScope(identity.ticketsEnabled ? sessionProofScope : null)
        sessionProof.activate(identity)
        if (ENV_STUDIO_CONCEPT_C && identity.org && isSignedIn()) {
          setAiIdentity({ scope: sessionProofScope, org: identity.org, budget: identity.ai_budget,
            current: () => sessionProof.current() && isSignedIn() && session.controller.getSnapshot().status === 'active' })
        }
      })
      .catch((e) => {
        if (!current()) return
        if (is401(e)) {
          setLoadErr(humanizeError(e))
          // Only the transport can invalidate a token; this reports the gate.
          sessionActions.requireAuth('/api/session/identity')
          if (shouldAutoDemo({ authRequired: true, authConfigured, mock, signedIn: isSignedIn() })) setMock(true)
        } else if (session.controller.getSnapshot().status !== 'active') {
          setIdentityFailure({ scope: sessionProofScope, message: humanizeError(e) })
        }
      })
    return () => { alive = false }
  }, [mock, sessionProof, session.recoveries,
      session.controller, sessionActions, intakeRetryKey])

  // load session (intake + sign-in proof) and reset transient state on mode/fixture change
  useEffect(() => {
    let alive = true
    const loadDrawingId = REQUESTED_DRAWING_ID
    const current = () => alive
      && loadDrawingId === requestedDrawingIdRef.current
      && isScopeCurrent()
      && sessionProof.current(true)
    if (knownGuest || !current()) return undefined
    const loadGeneration = (requestedDrawingIdRef.loadGeneration ?? 0) + 1
    requestedDrawingIdRef.loadGeneration = loadGeneration
    requestedDrawingIdRef.onDrawingLoad?.(loadGeneration)
    resetDrawing(); setLoadErr(null)
    if (!hasDrawingSelection({ drawingId: loadDrawingId, source: DRAWING_SOURCE })) {
      setDrawingLoad({ drawingId: null, state: 'idle' })
      return () => { alive = false }
    }
    setDrawingLoad({ drawingId: loadDrawingId, state: 'pending' })
    resetCatalogTransient()
    clearToast(); setDrawer(null)
    clearAgentSession()
    mockVersions.reset()
    const seat = (d, options = {}) => {
      if (!current()) return
      if (requestedDrawingIdRef.onDrawingLoad?.(loadGeneration) === false) return
      seatIntake(d, options)
      setDrawingLoad({ drawingId: loadDrawingId, state: d != null ? 'seated' : 'absent' })
      if (d != null && DRAWING_SOURCE === 'rooftop_demo' && !isEditFixture && sampleEntryPending.current) {
        sampleEntryPending.current = false
        setSampleEntry({ request: 1, profile: committedSurfaceRef.current })
      }
      // MOCK write loop (M3): v1 of the 'demo' chain is the intake just seated,
      // so re-running the demo always starts from a clean v1.
      if (mock && !isEditFixture) mockVersions.seedBase(d)
    }
    if (isEditFixture) {
      seat(editFixture) // synchronous local fixture — no backend
      return () => { alive = false }
    }
    getSession(mock, DRAWING_SOURCE)
      .then(async ({ intake: d, tenant: t, tier: ti, org: o }) => {
        if (!current()) return
        // Either route proves the same authority, before secondary drawing I/O.
        sessionProof.activate({ tenant: t, tier: ti, org: o })
        if (!mock && session.controller.getSnapshot().status === 'required') return
        let drawingSummary = null
        if (!mock) {
          try {
            drawingSummary = await getDrawingVersions(false, loadDrawingId)
          } catch {
            // Keep the intake readable, but leave its version unknown. The
            // run-intent gate below refuses live legacy writes in this state.
          }
        }
        if (!current()) return
        if (!mock && session.controller.getSnapshot().status === 'required') return
        seat(d, {
          drawingId: loadDrawingId,
          ...(drawingSummary ? { drawingState: drawingSummary } : {}),
        })
      })
      .catch((e) => {
        if (!current()) return
        if (requestedDrawingIdRef.onDrawingLoad?.(loadGeneration) === false) return
        setDrawingLoad({ drawingId: loadDrawingId, state: e?.status === 404 ? 'absent' : 'failed', failure: classifyDrawingLoadFailure(e) })
        setLoadErr(humanizeError(e))
        if (!mock && is401(e)) {
          sessionActions.requireAuth('/api/session')
          if (shouldAutoDemo({ authRequired: true, authConfigured, mock, signedIn: isSignedIn() })) setMock(true)
        }
      })
    return () => { alive = false }
    // Both proofs share token, recovery and workspace fencing.
  }, [mock, isEditFixture, intakeRetryKey, REQUESTED_DRAWING_ID, DRAWING_SOURCE, isScopeCurrent, resetCatalogTransient, resetDrawing, seatIntake,
      session.recoveries, sessionProof, sessionActions, knownGuest])

  // After the first workspace exists, drop the unbound reads' 403 state and
  // re-read identity, intake and the platform trust state (Claude accounts).
  workspaceProvisionedRef.current = () => {
    setIdentityFailure(null)
    setIntakeRetryKey((key) => key + 1)
    platformActions.refreshAll()
  }
  // While the first workspace is being set up, the setup card explains the
  // unbound identity 403; the identity card would only repeat it.
  useEffect(() => {
    if (autoProvisionEnabled && workspaceController.autoProvision !== 'idle') setIdentityFailure(null)
  }, [autoProvisionEnabled, workspaceController.autoProvision])

  // App owns the transport; controls only express the user's choice.
  const localCadUpdateRef = useRef(null)
  localCadRestoreRef.current = ({ discard = false } = {}) => {
    if (discard) {
      // Keep a neutral base for an incoming engine document. Closing that
      // document must never reveal a discarded, frozen bridge drawing.
      seatIntake({ ...SOLAR_STARTER_EMPTY_INTAKE, dwg: null }, { apply: true })
      setActiveIntake(null)
      return
    }
    const snapshot = localCadSnapshotRef.current
    if (!snapshot) return
    localCadSnapshotRef.current = null
    localCadEpochRef.current = null
    setLocalCadActive(false)
    drawing.restoreSnapshot(snapshot.controller)
    applyDrawingIntake(snapshot.activeIntake || snapshot.controller.previewIntake
      || snapshot.controller.versionIntake || snapshot.controller.intake)
    setActiveIntake(snapshot.activeIntake)
    setLoadErr(snapshot.loadErr)
    setDrawingLoad(snapshot.drawingLoad)
    setSelectedHandle(snapshot.selectedHandle)
    setPendingEdit(snapshot.pendingEdit)
    setEngineHistory(snapshot.engineHistory)
    setResultCandidate(snapshot.resultCandidate)
    setOffscreenResult(snapshot.offscreenResult)
    viewHistoryRef.current = snapshot.viewHistory
    setViewHistorySize(snapshot.viewHistory.size())
    localCadHistoryRestoredRef.current = true
    setLocalCadStatus(status => ({ ...status, truncated: false }))
  }
  localCadUpdateRef.current = (update) => {
    if (!localCadEligible || localCadBridgeRef.current?.snapshot().status === 'stopped') return
    if (!localCadSnapshotRef.current) {
      // The first seat also clears load errors, selection/pending edits,
      // navigation history and the engine view's history/result annotations.
      localCadSnapshotRef.current = { controller: drawing.captureSnapshot(), activeIntake, loadErr,
        drawingLoad: !shown && !loadErr ? { ...drawingLoad, state: 'idle' } : drawingLoad,
        selectedHandle, pendingEdit, engineHistory, resultCandidate, offscreenResult,
        viewHistory: viewHistoryRef.current }
      viewHistoryRef.current = createViewHistory()
      // Invalidate reads started against the suspended drawing before seating.
      drawing.restoreSnapshot(localCadSnapshotRef.current.controller)
    }
    setLocalCadActive(true)
    setActiveIntake(null)
    setLoadErr(null)
    closeStartForChange()
    if (localCadEpochRef.current === null || localCadEpochRef.current !== (update.epoch ?? '')) {
      seatIntake(update.intake, { apply: true })
    } else drawing.updateIntake(update.intake)
    localCadEpochRef.current = update.epoch ?? ''
    setLocalCadStatus(status => ({ ...status, truncated: !!update.intake.truncated,
      textPending: !!update.intake.textPending }))
  }
  useEffect(() => {
    const bridge = createLocalCadBridge({
      onStatus: (status) => {
        setLocalCadStatus(previous => ({ ...status, truncated: status.status === 'connected' ? previous.truncated : false }))
        if (status.status === 'stopped') localCadRestoreRef.current?.()
      },
      onUpdate: (update) => localCadUpdateRef.current(update),
      onLoss: () => localCadRestoreRef.current?.(),
    })
    localCadBridgeRef.current = bridge
    return () => {
      bridge.stop()
      if (localCadBridgeRef.current === bridge) localCadBridgeRef.current = null
    }
  }, [])
  const localCadSelectionRef = useRef({ mock, drawingId: REQUESTED_DRAWING_ID, source: DRAWING_SOURCE,
    projectId: openProjectId, versionId: canonicalVersionId })
  useLayoutEffect(() => {
    const next = { mock, drawingId: REQUESTED_DRAWING_ID, source: DRAWING_SOURCE,
      projectId: openProjectId, versionId: canonicalVersionId }
    const previous = localCadSelectionRef.current
    if (Object.keys(next).some(key => next[key] !== previous[key])) stopLocalCad({ discard: true })
    localCadSelectionRef.current = next
  }, [mock, REQUESTED_DRAWING_ID, DRAWING_SOURCE, openProjectId, canonicalVersionId, stopLocalCad])

  // Auth0 return leg: if we came back from Universal Login (?code=&state=),
  // finish the exchange + store leaf.jwt, then reload so the fresh loads send
  // the token and land a 200 session (no gate). No-op in mock / when unconfigured.
  const beginSignIn = useAsyncScope([openProjectId, REQUESTED_DRAWING_ID, drawingState?.drawing_id, activeSurface, projectMode])
  useEffect(() => {
    if (mock || !isAuthRedirectCallback()) return
    const current = beginSignIn()
    let live = true
    const fail = () => {
      if (!live || !current()) return
      live = false
      clearTimeout(timer)
      showToast({ text: humanizeError("Sign-in couldn't be completed."), action: { label: 'Sign in', onClick: onLogin } })
    }
    const timer = setTimeout(fail, 20000)
    Promise.resolve().then(() => handleRedirectCallback({ isCurrent: () => live && current() })).then((stored) => {
      if (!live || !current()) return
      clearTimeout(timer)
      if (stored) { live = false; window.location.reload() }
      else fail()
    }).catch(fail)
    return () => { live = false; clearTimeout(timer) }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // A 401 clears leaf.jwt in api.js. Mirror that transport event into render
  // state so privileged browser surfaces disappear in the same turn, including
  // when the rejected request originated inside the customization drawer.
  useEffect(() => subscribeUnauthorized(() => {
    setSignedIn(false)
    setCustomizeOpen(false)
  }), [])

  // Per-tenant spend chip: poll GET /api/usage on load (live only). null hides
  // the chip (mock, or the sibling endpoint not deployed yet) — no fake numbers.
  // Real entitlements (live only): fetch on load so the write-tool + build gates
  // reflect the tenant's actual plan. null in mock (full access, all true) or when
  // the sibling endpoint isn't deployed yet (degrades to ungated — honest demo).
  // Real backend diagnostics for the footer chips (live only). Mock keeps the
  // static footer (setHealth(null)); any error -> null -> calm static fallback.
  // Claude account grant (Concern 2): read linkage status on load (live only).
  // null in mock (panel hidden) or when the sibling endpoint isn't deployed yet
  // (the affordance then degrades to today's ungated authoring — no gate, no
  // fabricated "linked" claim). Never fetches or holds the token itself.
  // Projects workspace (item 1): fetch the org's projects (live only). No org
  // stored -> empty list + no error (the switcher offers "create workspace org").
  // Platform down (no DATABASE_URL / 500) -> projectsErr drives the graceful
  // "projects unavailable" note. Mock -> zero /api calls (no surface).
  // Checkout lock (item 3): the controller reads the current drawing's version
  // manifest and picks up its `checkout` (the sibling contract adds it to
  // /versions). Unknown and failed reads stay fail-closed, and its sequence
  // fence stops a stale response re-enabling writes after the drawing changes.
  // All of that is createCheckoutController.js now, proven by its own suites
  // rather than re-derived here.

  // Prefer ending checkout authority before leaving this origin for Auth0. If
  // the release cannot complete, login still proceeds and the marked, one-use
  // auth-return handoff preserves the capability behind the Web Lock.
  //
  // The retired copy also converged the rendered lock state by hand
  // (setCheckout(null) + setCheckoutUnknown(false)) so a REJECTED redirect
  // could not leave a stale "You hold the edit lock" control behind a dead
  // capability. The controller's release does better than that: it re-reads
  // /versions, so the control shows the SERVER's answer, and a read that 401s
  // on the way to sign-in lands unknown + read-failed, which is fail-closed.
  // Like /try's signInWithCheckoutRelease, release before starting Auth0.
  const onLogin = useCallback(async () => {
    const current = beginSignIn()
    const login = () => authLogin({ isCurrent: current })
    try {
    if (projectModeRef.current) {
      const captured = projectSolarLoginRef.current
      const owner = captured.projectSolar
      const client = owner.projectClient
      // The client publishes a new binding object on every scope change and
      // keeps that object across a checkout release, so identity records the
      // history a value comparison cannot: a scope that moved and came back
      // (A, B, A) holds a different binding object than the one seen here.
      const clientBinding = owner.ready ? client.getSnapshot().binding : null

      const stillCurrent = () => {
        const current = projectSolarLoginRef.current
        const next = current.projectSolar

        if (!projectModeRef.current
          || current.controller !== captured.controller
          || current.generation !== captured.generation
          || captured.controller.getSnapshot().generation !== captured.generation
          || next.ready !== owner.ready
          || next.projectClient !== client
          || next.scope.authorityKey !== owner.scope.authorityKey) return false

        if (!owner.ready) return next.scope.binding === owner.scope.binding

        const snapshot = client.getSnapshot()
        return sameSolarDrawingBinding(next.scope.binding, owner.scope.binding)
          && snapshot.binding === clientBinding
          && sameSolarDrawingBinding(snapshot.binding, owner.scope.binding)
          && snapshot.authorityKey === owner.scope.authorityKey
      }

      if (!stillCurrent()) throw new Error('Sign-in scope changed')
      if (owner.ready && owner.checkout.canRelease) {
        try {
          await client.releaseCheckout()
        } catch {
          if (!current() || !stillCurrent()) return
          showToast({ text: humanizeError("Sign-in couldn't start. Check your connection and try again.") })
          return
        }
      }
      if (!current() || !stillCurrent()) return
    } else if (checkout.actions.getCapability()) {
      try {
        await checkout.actions.release()
      } catch {
        if (!current()) return
        showToast({ text: humanizeError("Sign-in couldn't start. Check your connection and try again.") })
        return
      }
    }

    // ONE sign-in path: both branches end their checkout authority above, then log in here.
    if (!current()) return
    await login()
    } catch {
      if (!current()) return
      showToast({ text: humanizeError("Sign-in couldn't start. Check your connection and try again.") })
    }
  }, [checkout.actions, showToast, beginSignIn])

  // Tab-close reap beacon: on pagehide / tab-hidden, if a durable in-flight job
  // pointer exists, sendBeacon POST /api/jobs/{id}/close so the backend flags the
  // abandoned WorkItem closable (orphan reaper fails it) instead of billing until
  // the heartbeat window. Live only (mock has no server job). Idempotent
  // server-side; the localStorage re-attach path is untouched — if the user
  // returns quickly the re-attach still re-fetches the record (which may have
  // completed before the reaper swept). Absolute URL respects VITE_API_BASE.
  // Refresh the live job rail on demand (after a run completes, so the job shows
  // immediately rather than waiting for the next poll). No-op in mock.
  // Poll the recent-jobs list (live only; zero /api calls in mock). A 401 means
  // there is NO session — polling forever would just hammer the API with error
  // traffic, so the poll STOPS on the first 401 and resumes only when the mode
  // flips (the effect re-runs). Transient non-auth errors keep polling.
  // A live job entered 'running' — begin (or resume) the wall-clock, using the
  // server's started_at when known (localhost clocks match) so a re-attach
  // continues the real elapsed time instead of restarting at zero.
  // Tick the calm "running · N.Ns" clock while a live job runs (no animated loader).
  // --- NT2 toast plumbing (one slot — newest replaces; Toast auto-fades ~5s) --
  // showToast / onToastDone now come from useToastBus() above (slice 13a).
  // The result lives in the Studio sidebar host, which is hidden and inert until its panel is open. View
  // opens that panel (and the phone Result drawer) first, then scrolls once the host is visible.
  const revealResultRef = useRef(null)
  const viewResult = useCallback(() => {
    revealResultRef.current?.()
    setTimeout(() => resultBlockRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' }), 0)
  }, [])
  const viewViewer = useCallback(() => {
    workspaceCardRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
  }, [])

  const completedVersionRef = useRef(null)
  // W4g-2 (one head): true while the browser engine holds edits nobody
  // saved (EngineSessionProvider reports the change). A catalog write tool
  // would move the server head under them, so it is refused with the reason
  // until the drafter saves or discards.
  const [engineDirty, setEngineDirty] = useState(false)
  const localCadEngineDocumentRef = useRef(engineDocument?.documentId)
  useLayoutEffect(() => {
    const documentId = engineDocument?.documentId
    if (documentId && documentId !== localCadEngineDocumentRef.current && localCadBridgeRef.current?.snapshot().running) {
      stopLocalCad({ discard: true, clear: true })
    }
    localCadEngineDocumentRef.current = documentId
  }, [engineDocument?.documentId, stopLocalCad])
  const [solarStarterRetryKey, setSolarStarterRetryKey] = useState(0)
  const [solarStarter, setSolarStarter] = useState('idle')
  // The same fact as a ref, for the EXECUTION-time check in onRun: a confirm
  // that awaited the catalog refetch holds the onRun it started with, so a
  // closure read there could be older than the edit that made the engine
  // dirty (kimi on #1008, finding 1). The state drives the ribbon's reasons;
  // the ref drives the refusal.
  const engineDirtyRef = useRef(false)
  const [resultDrawingKey, setResultDrawingKey] = useState(null)
  const pendingSavesRef = useRef(new Map())
  const onEngineDirtyChange = useCallback((dirty) => {
    engineDirtyRef.current = !!dirty
    setEngineDirty(!!dirty)
  }, [])
  const {
    jobs,
    currentJobId,
    currentJob,
    inflight: inflightPtr,
    reattaching,
    running,
    status: runStatus,
    progress: runProgress,
    elapsedMs: runElapsedMs,
    result,
    error: runErr,
    runJob,
    attachJob: attachSharedJob,
    detachJob: interruptRun,
    reportError: setRunErr,
    clearError: clearRunErr,
    adoptEnvelope,
    refreshJobs,
    staleResults,
    dismissStaleResult,
    pendingRun,
    preparePendingRun,
    discardPendingRun,
  } = useJobController({
    mock,
    readsPaused: knownGuest,
    drawingKey: resultDrawingKey,
    resetKey: `${isEditFixture}:${intakeRetryKey}`,
    formatError: humanizeError,
    // W2b: the RISING edge only, exactly as /try wires it. useJobController
    // publishes a two-way boolean (`setAuth(false)` on every successful jobs
    // read), and feeding that `false` back in was the console's last-writer-
    // wins hazard: a jobs 200 racing a /api/session 401 silently dismissed the
    // gate over a session that never loaded. Leaving `required` is now the
    // controller's alone — a /api/session 200 (activate) or the bounded token
    // recovery, both of which RE-VERIFY instead of guessing.
    onAuthRequired: (required) => { if (required) sessionActions.requireAuth('jobs') },
    onNotice: ({ text }) => showToast({ text, action: { label: 'View', onClick: viewResult } }),
    onCompleteVersion: (...args) => completedVersionRef.current?.(...args),
  })
  const onlineJobReattach = useOnlineJobReattach({
    mock,
    readsPaused: knownGuest,
    running,
    currentJobId,
    currentJobTool: currentJob?.tool || selectedTool?.name || null,
    inflight: inflightPtr,
    result,
    error: runErr,
    resetKey: `${isEditFixture}:${intakeRetryKey}`,
    attachJob: attachSharedJob,
  })
  drawingErrorRef.current = setRunErr
  const projectSolarRuntime = useAppProjectSolarRuntime({
    projectMode,
    projectSolar,
    projectCatalog: catalogState.projectCatalog,
    workspaceController,
    sessionController: session.controller,
    completedVersionRef,
    hostEnabled: ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM
      && surfaceSlots.chrome.cockpit && surfaceSlots.toolbar.profile === 'solar',
    externalBusy: !!running || projectBusy || wsLoading || versionBusy,
    writeBlockedReason: engineDirty ? REASONS.unsavedEngineEdits
      : previewing ? REASONS.previewing
      : drawingMutationsBlocked ? REASONS.writeLocked
      : !canRunWrite ? REASONS.writeUnentitled
      : null,
  })

  // Turn-authority provider for the author panel's stage POST (server fail-
  // closes without it: X-Authority-Session-Id/-Turn-Id naming an ACTIVE turn
  // whose subject matches the caller). Every submission mints its own turn:
  // nothing here learns when an earlier turn ended, so reusing one could hand
  // the server a turn id that has already finished.
  const authorProjectRef = useRef(openProjectId || null)
  authorProjectRef.current = openProjectId || null
  const conversationProjectContext = useMemo(() => openProjectId && canonicalVersionId
    ? { project_id: openProjectId, input_version_id: canonicalVersionId }
    : null, [openProjectId, canonicalVersionId])
  const assistantCheckoutRef = useRef(null)
  const assistantCheckoutBinding = projectSolar.ready ? projectSolar.projectClient.getSnapshot().binding : null
  assistantCheckoutRef.current = { projectSolar, controller: session.controller,
    generation: session.generation, sessionId: agentSessionId, projectContext: conversationProjectContext }
  const prepareApprovedProjectRun = useCallback(async ({ confirmationId, sessionId: owningSessionId, projectContext }) => {
    const owner = projectSolar
    const client = owner.projectClient
    if (!owner.ready || !client) return null
    const stillCurrent = () => {
      const live = assistantCheckoutRef.current
      const next = live.projectSolar
      const snapshot = client.getSnapshot()
      return projectModeRef.current && owner.ready && next.ready && owner.isCurrent()
        && live.controller === session.controller && live.generation === session.generation
        && session.controller.getSnapshot().generation === session.generation
        && live.sessionId === owningSessionId && agentSessionId === owningSessionId
        && next.projectClient === client && next.scope.authorityKey === owner.scope.authorityKey
        && snapshot.binding === assistantCheckoutBinding
        && snapshot.authorityKey === owner.scope.authorityKey
        && sameSolarDrawingBinding(snapshot.binding, owner.scope.binding)
        && live.projectContext?.project_id === projectContext?.project_id
        && live.projectContext?.input_version_id === projectContext?.input_version_id
        && projectContext?.project_id === owner.scope.binding?.project_id
        && projectContext?.input_version_id === owner.scope.binding?.input_version_id
    }
    if (!stillCurrent()) return null
    const outcome = await client.delegateApprovedRun({ confirmationId, sessionId: owningSessionId,
      inputVersionId: projectContext.input_version_id })
    if (!outcome.ok) return null
    const revoke = () => client.revokeApprovedRun({ confirmationId, sessionId: owningSessionId,
      delegationId: outcome.data.delegation_id })
    if (!stillCurrent()) { await revoke(); return null }
    return { isCurrent: stillCurrent, revoke }
  }, [projectSolar.projectClient, projectSolar.ready, projectSolar.isCurrent, projectSolar.scope.binding,
    projectSolar.scope.authorityKey, assistantCheckoutBinding, session.controller, session.generation, agentSessionId])
  const conversationOrgRef = useRef(orgId)
  useLayoutEffect(() => {
    if (conversationOrgRef.current !== orgId) {
      converse.resetCached()
      clearAgentSession()
    }
    conversationOrgRef.current = orgId
    setProjectContext(openProjectId || null, canonicalVersionId || null)
  }, [orgId, openProjectId, canonicalVersionId, setProjectContext, clearAgentSession, converse.resetCached])
  const authorAuthorityProvider = useCallback(async (description, { allowSecretOnce = false, projectId } = {}) => {
    // No entitlement pre-check here: entitlements load async, and a stage
    // click can beat them (proven by the e2e). A mint against a tenant that
    // truly cannot converse fails, and the controller stops before submitting
    // an authoring request.
    const requestedProjectId = projectId === undefined ? authorProjectRef.current : projectId || null
    if (requestedProjectId !== authorProjectRef.current) return null
    let response
    try {
      // `allowSecretOnce` must reach this mint too: it starts a converse turn
      // on the SAME guarded transport (startTurn -> the wire), so an
      // AuthorPanel "Send anyway" re-stage with credential-shaped text would
      // otherwise have its authority mint refused here.
      response = await startAgentTurn(description, { source: 'author_panel', purpose: 'stage_authority' }, { allowSecretOnce, requireImmediateTurn: true })
    } catch (error) {
      // A project switched away from gets nothing, as after a successful
      // start. The signed-out demo has no conversation to start, and the
      // controller names that limit. A conversation busy with another turn
      // starts nothing either, and the controller says to wait for that
      // turn. Every other failure is the drafter's to see, so it is thrown
      // on unchanged.
      if (mock || requestedProjectId !== authorProjectRef.current) return null
      // A failure whose fields cannot be read is not a busy conversation, and
      // it is still the failure the drafter must see: nothing raised while
      // classifying it may take its place.
      let busy = false
      try { busy = classifyAgentError(error) === 'busy' } catch { /* unreadable: the original failure stands */ }
      if (busy) return null
      throw error
    }
    if (requestedProjectId !== authorProjectRef.current) return null
    // The response's own session id, never the state-fed ref alone: the
    // first mint resolves before React has re-rendered the fresh sessionId.
    const sessionId = response?.session_id
    if (!sessionId || !response?.turn_id) return null
    return { sessionId, turnId: response.turn_id }
  }, [mock, startAgentTurn])

  const authorStage = useAuthorStageController({ mock, authorityProvider: authorAuthorityProvider })
  authorPendingRef.current = !!authorStage.pointer

  useEffect(() => {
    const pending = authorStage.pointer
    if (!pending) return
    const targetToolName = pending.target_tool_name || null
    const description = pending.description || ''
    // Restoring a different request re-seeds the panel. The pointer created by
    // its own seeded submission must retain that signal: onStageSettled reports
    // it after either a staged card or a failure becomes visible.
    if (description !== authorSeed || targetToolName !== authorTargetTool) {
      setAuthorTargetTool(targetToolName)
      setAuthorSeed(description)
      setAuthorSignal((value) => value + 1)
    }
    setAuthorOpen(true)
    // Restore only on a new request key: a later route's seed must survive
    // while this pointer remains pending. The current render supplies the
    // comparison above without making seed edits trigger restoration.
  }, [authorStage.pointer?.idempotency_key])

  // Tab-close survivability: on load in live mode, if a durable in-flight job
  // pointer exists, re-attach. Terminal already -> render its envelope; still
  // running -> resume calm progress + final render. The rail shows a re-attach
  // chip while this runs. Clear the pointer either way.
  /* Legacy reattach is disabled; useJobController owns this lifecycle.
  useEffect(() => {
    if (mock) { setInflightPtr(null); setReattaching(false); return }
    const saved = readInflight()
    if (!saved || !saved.job_id) return
    setInflightPtr(saved)
    let alive = true
    const seq = runSeqRef.current // Esc-interrupt / a new run bumps this to detach us
    const attached = () => alive && runSeqRef.current === seq
    ;(async () => {
      let rec
      try {
        rec = await getJob(saved.job_id)
      } catch {
        clearInflight(); setInflightPtr(null) // 404 / unreachable -> stale pointer
        return
      }
      if (!attached()) return
      setSelectedTool((t) => t || { name: saved.tool })
      setCurrentJobId(saved.job_id)
      if (rec.status === 'complete' || rec.status === 'failed') {
        setResult(recordToEnvelope(rec))
        if (rec.status === 'complete') {
          showToast({
            text: `${saved.tool || rec.tool || 'job'} complete`,
            action: { label: 'View', onClick: viewResult },
          })
        }
        clearInflight(); setInflightPtr(null)
        return
      }
      // still in flight — resume progress and await the terminal envelope
      setRunning(true); setRunErr(null); setResult(null); setReattaching(true)
      if (rec.status === 'running') markRunning(rec.started_at)
      else setRunStatus(rec.status || 'submitted')
      try {
        const env = await attachToJob(saved.job_id, {
          onStatus: (st) => {
            if (!attached()) return
            setRunProgress(st.progress || null)
            if (st.status === 'running') markRunning()
            else setRunStatus(st.status || 'running')
          },
        })
        if (attached()) {
          setResult(env)
          if (env?.ok) {
            showToast({
              text: `${saved.tool || env.tool || 'job'} complete`,
              action: { label: 'View', onClick: viewResult },
            })
          }
        }
      } catch (e) {
        if (attached()) setRunErr(humanizeError(e))
      } finally {
        if (attached()) {
          setRunning(false); setRunStatus(null); setRunProgress(null); setRunElapsedMs(null); runningSinceRef.current = null
          setReattaching(false); setInflightPtr(null)
        }
        clearInflight()
        refreshJobs()
      }
    })()
    return () => { alive = false }
  }, [mock, markRunning, refreshJobs, showToast, viewResult])
  */

  // Count ALL entity kinds per layer (polylines + inserts + 3DFACEs) so
  // insert/face-only layers (e.g. the ?fixture=edit Blocks/Surfaces layers)
  // stop reading 0 in the legend.
  const projectScene = viewerRef.current?.getDrawingScene?.()
  const projectDrawingBinding = projectSolar.scope.binding
  const projectContextView = projectSolarRuntime.contextView
  const projectSolvePreview = projectSolarRuntime.solvePreview
  const projectContextCurrent = projectMode && projectSolarRuntime.contextCurrent()
  const projectSceneIntake = projectScene?.intake
  const projectSceneKey = projectScene?.drawingKey
  const projectSceneReady = projectScene?.ready === true
  const projectDrawing = useMemo(() => projectSolarDrawingView({
    solarBinding: projectDrawingBinding,
    contextView: projectContextView,
    solvePreview: projectSolvePreview,
    current: projectContextCurrent,
    // engineObservationBinding (below) as the Viewer holds it: the proof that an engine
    // scene is the clean engine copy of the selected canonical version.
    scene: { intake: projectSceneIntake, drawingKey: projectSceneKey, current: projectSceneReady,
      engineObservationBinding: projectScene?.engineObservationBinding ?? null },
  }), [projectDrawingBinding, projectContextView, projectSolvePreview, projectContextCurrent,
    projectSceneIntake, projectSceneKey, projectSceneReady, projectScene?.engineObservationBinding])
  const drawingFidelity = import.meta.env.VITE_FULL_STUDIO_DWG_FIDELITY === '1' && !!studioGround
  const fidelitySource = useMemo(() => {
    if (!drawingFidelity || mock) return null
    if (projectMode) return projectDrawing.mode === 'ready'
      ? { intake: projectDrawing.intake, identity: projectDrawingBinding } : null
    if (previewing || unreadableHead || drawingState?.drawing_id !== REQUESTED_DRAWING_ID) return null
    return { intake: versionIntake || intake, identity: { kind: 'head', sourceKey: 'live',
      drawingId: drawingState.drawing_id, version: drawingState.version } }
  }, [drawingFidelity, mock, projectMode, projectDrawing.mode, projectDrawing.intake,
    projectDrawingBinding, previewing, unreadableHead, drawingState, versionIntake, intake, REQUESTED_DRAWING_ID])
  const [projectStringFocus, setProjectStringFocus] = useState(null)
  const currentStringIds = projectContextCurrent && projectStringFocus
    && projectStringFocus.authorityKey === projectSolar.scope.authorityKey
    && projectStringFocus.client === projectSolar.projectClient
    && sameSolarDrawingBinding(projectStringFocus.binding, projectDrawingBinding)
    ? projectStringFocus.ids : null
  const projectStringFocusView = useMemo(() => focusProjectSolarStrings(projectDrawing, currentStringIds),
    [projectDrawing, currentStringIds])
  const projectEngineIntake = projectEditorEngine?.scopeKey === projectEditorKey ? projectEditorEngine.intake : null
  const engineObservationBinding = useMemo(() => projectEngineObservationBinding({
    projectMode, scopeKey: projectEditorEngine?.scopeKey, currentScopeKey: projectEditorKey,
    engineIntake: projectEngineIntake, engineDocument, engineDirty, canonicalVersionId,
    drawingKey: projectDrawing.drawingKey,
  }), [projectMode, projectEditorEngine?.scopeKey, projectEditorKey, projectEngineIntake,
    engineDocument, engineDirty, canonicalVersionId, projectDrawing.drawingKey])
  const drawingIntake = projectMode ? projectEngineIntake || projectDrawing.intake : activeIntake || shown
  const largeDrawingWarning = useMemo(() => {
    if (!drawingFidelity) return ''
    if (studioLargeWarning) return studioLargeWarning
    if (drawingIntake?.largeDrawing?.message) return drawingIntake.largeDrawing.message
    return evaluateLargeDrawing(countDrawingEntities(drawingIntake))?.message || ''
  }, [drawingFidelity, studioLargeWarning, drawingIntake])
  const projectDrawingName = projectDrawing.intake?.dwg || projectSolar.scope.binding?.drawing_id || ''
  const projectHiddenLayers = projectMode ? projectDrawing.intake?.hidden_layers : undefined
  const visibleLayers = projectMode ? projectSolarRuntime.visibleLayers : standaloneVisibleLayers
  // GAPS 51: what the canvas and the layer list show; the drawing's own frozen
  // or off layers start hidden until the user toggles them (identity-stable,
  // memoised inside the helper).
  const shownLayers = withHiddenLayerDefaults(visibleLayers, projectHiddenLayers)
  const setVisibleLayers = projectMode ? projectSolarRuntime.setVisibleLayers : setStandaloneVisibleLayers
  // Context reads can briefly hide the drawing during checkout refresh. Retire
  // selection for a canonical identity change, not that read's pending state.
  const projectDrawingScopeKey = projectMode && projectSolar.scope.binding
    ? 'project:' + [projectSolar.scope.binding.organization_id, projectSolar.scope.binding.project_id,
      projectSolar.scope.binding.drawing_id, projectSolar.scope.binding.input_version_id].join(':')
    : null
  const previousProjectDrawing = useRef({ projectMode: false, drawingKey: null })
  useLayoutEffect(() => {
    const previous = previousProjectDrawing.current
    if ((projectMode || previous.projectMode)
      && (previous.projectMode !== projectMode || previous.drawingKey !== projectDrawingScopeKey)) {
      setSelectedHandle(null)
      clearViewHistory()
    }
    previousProjectDrawing.current = { projectMode, drawingKey: projectDrawingScopeKey }
  }, [projectMode, projectDrawingScopeKey, clearViewHistory])
  const consoleDrawingKey = `console:${drawingLoad.drawingId}`
  const authorDrawing = useMemo(() => {
    if (!drawingFidelity || !drawingIntake || mock) return null
    if (projectMode && projectDrawing.mode !== 'ready') return null
    const engine = drawingIntake.source === 'engine'
    if (engine && drawingIntake.documentId !== engineDocument?.documentId) return null
    if (!projectMode && (!activeIntake || (engine && engineDocument?.documentOrigin === 'head'))) {
      if (unreadableHead || drawingLoad.drawingId !== REQUESTED_DRAWING_ID
        || (engine && !holdsHeadDocument(engineDocument, REQUESTED_DRAWING_ID))) return null
    }
    return { intake: drawingIntake, visibleLayers: shownLayers,
      key: projectMode ? projectDrawingScopeKey : activeIntake?.documentId || consoleDrawingKey,
      version: engine ? engineDocument?.committedVersion : drawingState?.version }
  }, [drawingFidelity, drawingIntake, mock, projectMode, projectDrawing.mode, activeIntake,
    unreadableHead, drawingLoad.drawingId, REQUESTED_DRAWING_ID, shownLayers, projectDrawingScopeKey,
    consoleDrawingKey, engineDocument, drawingState?.version])
  const consoleObjectIndex = useMemo(() => projectMode
    ? projectDrawing.mode === 'ready' ? buildDrawingObjectIndex({
        drawingKey: projectDrawing.drawingKey, intake: projectDrawing.intake,
        solarGraph: projectDrawing.intake.solar_design_graph ? {
          drawingKey: projectDrawing.drawingKey, graph: projectDrawing.intake.solar_design_graph,
        } : null,
      }) : null
    : intake && drawingLoad.drawingId === REQUESTED_DRAWING_ID ? buildDrawingObjectIndex({
    drawingKey: consoleDrawingKey, intake,
    solarGraph: intake.solar_design_graph ? { drawingKey: consoleDrawingKey, graph: intake.solar_design_graph } : null,
  }) : null, [projectMode, projectDrawing.mode, projectDrawing.drawingKey, projectDrawing.intake,
    consoleDrawingKey, intake, drawingLoad.drawingId, REQUESTED_DRAWING_ID])
  const layerCounts = useMemo(() => countEntitiesByLayer(drawingIntake), [drawingIntake])

  // resolve the picked handle to an entity descriptor for the readout
  const selection = useMemo(() => selectEntity(drawingIntake, selectedHandle, {
    onUnresolved: (handle) => ({ handle, kind: 'entity', layer: null }),
  }), [selectedHandle, drawingIntake])
  // S3 Back and Up over App's viewer. Every navigation jump (cockpit Fit, the
  // ribbon Fit to bounds, the View cluster Fit, Show result, Up) pushes a
  // snapshot first; wheel, pan, zoom steps, selection and layer toggles do not.
  const navigationSourceRef = useRef(null)
  const viewNavigation = useViewNavigation({
    viewerRef, history: viewHistoryRef.current, setHistorySize: setViewHistorySize,
    selectedHandle, selectedLayer: selection?.layer ?? null, setSelectedHandle,
    visibleLayers: shownLayers, setVisibleLayers, intake: drawingIntake,
    navigationSource: navigationSourceRef,
  })
  const {
    pushView: pushViewSnapshot, fit: fitWithHistory, back: viewBack, up: viewUp, announcement: viewAnnouncement,
  } = viewNavigation
  const annotationUiActiveRef = useRef(false)
  const annotationPinScope = useMemo(() => {
    if (!projectMode || !openProjectId) return null
    const drawingId = projectDrawingBinding?.drawing_id || projectSelectedDrawingVersion?.drawing_id || null
    if (!drawingId) return null
    return {
      orgId: projectDrawingBinding?.organization_id || orgId || null,
      projectId: projectDrawingBinding?.project_id || openProjectId,
      drawingId,
    }
  }, [
    projectMode,
    openProjectId,
    orgId,
    projectDrawingBinding?.organization_id,
    projectDrawingBinding?.project_id,
    projectDrawingBinding?.drawing_id,
    projectSelectedDrawingVersion?.drawing_id,
  ])
  const annotationPins = useAnnotationPins({
    scope: annotationPinScope,
    enabled: Boolean(annotationPinScope && signedIn && session.status === 'active'),
    objectIndex: consoleObjectIndex,
    viewerRef,
    onSelectHandle: setSelectedHandle,
    onBeforeFrame: pushViewSnapshot,
  })
  // An engine document opened, closed or swapped is a new drawing scope: the
  // CAD engine path sets activeIntake without resetDrawingSelection.
  useEffect(() => {
    if (localCadActive) return
    if (localCadHistoryRestoredRef.current) {
      localCadHistoryRestoredRef.current = false
      return
    }
    clearViewHistory()
  }, [activeIntake?.documentId, localCadActive, clearViewHistory])
  // W4c-V2: the raw intake entity behind the selection, resolved in place -
  // selectEntity deliberately drops geometry and its descriptor shape is
  // pinned by exact-shape tests, so the dock derives from the intake here.
  // Scope-reset for free: a drawing/tenant switch clears selectedHandle and
  // replaces `shown`, so no stale geometry can survive the switch.
  const selectedEntityGeometry = useMemo(() => {
    if (!selectedHandle || !drawingIntake) return null
    const entity = (drawingIntake.polylines || []).find((e) => e.handle === selectedHandle)
      || (drawingIntake.inserts || []).find((e) => e.handle === selectedHandle)
      || (drawingIntake.faces3d || []).find((e) => e.handle === selectedHandle)
    if (!entity) return null
    return entityGeometry(entity, selection?.kind)
  }, [drawingIntake, selectedHandle, selection])

  const resultBounds = useMemo(() => {
    if (!resultCandidate || !activeIntake || resultCandidate.documentId !== activeIntake.documentId) return null
    return drawingExtents((activeIntake.polylines || []).filter((entity) => entity.handle === resultCandidate.handle))
  }, [activeIntake, resultCandidate])
  useEffect(() => {
    setOffscreenResult(null)
    if (resultCandidate && !resultBounds) setResultCandidate(null)
    if (!resultBounds || !studioGround) return undefined
    let frame
    // Stop after 600 consecutive invalid frames, about ten seconds at 60 fps.
    const maxInvalidFrames = 600
    let invalidFrames = 0
    // applyVersion rebuilds and refits the scene. Measure after that layout,
    // then watch the candidate until a pan, zoom or Show result reveals it.
    const measure = () => {
      const viewer = viewerRef.current
      const canvasRect = studioGround.querySelector('.viewer-canvas canvas')?.getBoundingClientRect()
      const safe = drawingViewportRef.current
      const rect = canvasRect && safe ? {
        left: canvasRect.left + safe.left, top: canvasRect.top + safe.top,
        right: canvasRect.left + safe.left + safe.width, bottom: canvasRect.top + safe.top + safe.height,
        width: safe.width, height: safe.height,
      } : canvasRect
      const points = [
        viewer?.project?.(resultBounds.minX, resultBounds.minY),
        viewer?.project?.(resultBounds.minX, resultBounds.maxY),
        viewer?.project?.(resultBounds.maxX, resultBounds.minY),
        viewer?.project?.(resultBounds.maxX, resultBounds.maxY),
      ]
      if (rect?.width > 0 && rect.height > 0 && points.every((p) => Number.isFinite(p?.x) && Number.isFinite(p?.y))) {
        invalidFrames = 0
        const outside = points.some((p) => p.x < rect.left || p.x > rect.right || p.y < rect.top || p.y > rect.bottom)
        const tiny = Math.max(Math.max(...points.map((p) => p.x)) - Math.min(...points.map((p) => p.x)), Math.max(...points.map((p) => p.y)) - Math.min(...points.map((p) => p.y))) < 8
        if (!outside && !tiny) {
          setOffscreenResult(null)
          setResultCandidate(null)
          return
        }
        setOffscreenResult((current) => current === resultCandidate ? current : resultCandidate)
      } else if (++invalidFrames >= maxInvalidFrames) {
        setResultCandidate(null)
        setOffscreenResult(null)
        return
      }
      frame = requestAnimationFrame(measure)
    }
    frame = requestAnimationFrame(() => { frame = requestAnimationFrame(measure) })
    return () => cancelAnimationFrame(frame)
  }, [resultBounds, resultCandidate, studioGround])
  const showCreatedResult = useCallback(() => {
    if (!resultBounds) return
    pushViewSnapshot()
    const viewer = viewerRef.current
    if (drawingViewportRef.current && typeof viewer?.frame === 'function') {
      viewer.frame({ minX: resultBounds.minX, minY: resultBounds.minY, maxX: resultBounds.maxX, maxY: resultBounds.maxY }, 0.4)
      return
    }
    const rect = studioGround?.querySelector('.viewer-canvas canvas')?.getBoundingClientRect()
    const pose = viewer?.getPose?.()
    const points = [
      viewer?.project?.(resultBounds.minX, resultBounds.minY),
      viewer?.project?.(resultBounds.minX, resultBounds.maxY),
      viewer?.project?.(resultBounds.maxX, resultBounds.minY),
      viewer?.project?.(resultBounds.maxX, resultBounds.maxY),
    ]
    if (!pose || !points.every((p) => Number.isFinite(p?.x) && Number.isFinite(p?.y)) || !(rect?.width > 0 && rect.height > 0)) return
    // Viewer.setView uses applyViewPose's center object and absolute zoom.
    // Projected spans account for the current camera tilt and aspect ratio.
    const span = Math.max((Math.max(...points.map((p) => p.x)) - Math.min(...points.map((p) => p.x))) / rect.width, (Math.max(...points.map((p) => p.y)) - Math.min(...points.map((p) => p.y))) / rect.height)
    const zoom = span > 0 ? pose.zoom * 0.4 / span : pose.zoom
    viewer.setView({ center: { x: (resultBounds.minX + resultBounds.maxX) / 2, y: (resultBounds.minY + resultBounds.maxY) / 2 }, zoom })
  }, [resultBounds, studioGround, pushViewSnapshot])

  // Ribbon Undo follows the current version; retained notices also check their original target.
  const undoActionRef = useRef(null)
  const onUndo = useCallback(() => undoActionRef.current?.(), [])
  const noticeTargetRef = useRef(null)
  noticeTargetRef.current = { drawingId: drawingState?.drawing_id, version: drawingState?.head,
    blocked: !canUndo || versionBusy || running || previewing || drawingMutationsBlocked }
  const noticeMountedRef = useRef(false)
  useEffect(() => {
    noticeMountedRef.current = true
    return () => { noticeMountedRef.current = false }
  }, [])
  const versionUndoAction = useCallback((drawingId, version) => {
    const disabledReason = () => {
      const current = noticeTargetRef.current
      if (!noticeMountedRef.current || !isScopeCurrent() || current?.drawingId !== drawingId)
        return 'Open the original drawing to undo this change.'
      if (version == null || current.version !== version)
        return 'This is no longer the current version. Open version history to review it.'
      if (current.blocked) return 'Undo is unavailable while the drawing is busy or being previewed.'
      return null
    }
    return { label: 'Undo', undo: true, disabledReason,
      onClick: () => { if (!disabledReason()) return onUndo() } }
  }, [isScopeCurrent, onUndo])
  const noticeViewRef = useRef(null)
  noticeViewRef.current = { preview: onPreviewVersion, show: viewViewer }
  const versionViewAction = useCallback((drawingId, version) => {
    const disabledReason = () => !drawingId || version == null
      ? 'This notice has no saved drawing or version to view.' : null
    return { label: 'View', disabledReason, onClick: () => {
      if (disabledReason() || !isScopeCurrent()) return
      if (!noticeMountedRef.current || noticeTargetRef.current?.drawingId !== drawingId) {
        requestNoticeVersionView(drawingId, version, isScopeCurrent)
        if (noticeMountedRef.current) selectNoticeDrawing(drawingId)
        return
      }
      void noticeViewRef.current.preview(version)
      noticeViewRef.current.show()
    } }
  }, [isScopeCurrent, selectNoticeDrawing])
  useEffect(() => {
    const pending = peekNoticeVersionView()
    if (!pending) return
    if (REQUESTED_DRAWING_ID !== pending.drawingId) {
      selectNoticeDrawing(pending.drawingId)
      return
    }
    if (drawingState?.drawing_id !== pending.drawingId || versionBusy) return
    const request = takeNoticeVersionView(drawingState.drawing_id)
    if (!request) return
    void onPreviewVersion(request.version)
    viewViewer()
  }, [REQUESTED_DRAWING_ID, selectNoticeDrawing, drawingState, versionBusy, onPreviewVersion, viewViewer])

  // Swap the viewer + panels to a drawing version (§11). The completed event
  // ("Version 2 created" / "Reverted to version 1") fires the NT2 toast.
  const seatVersion = useCallback((view, drawingId, note, envelope) => {
    // Opening the edited DXF clears job results tied to the old document.
    // Keep just this sample edit for the tour, scoped to the newly seated head.
    const start = tourVersionStartRef.current
    if (mock && tourOn && start && start.seq === cannedSeq.current && start.drawingId === drawingId
      && view.head > start.head && envelope?.ok && envelope.tool === 'delete-marked-panel') {
      setTourEdit({ intake: view.intake, envelope })
    }
    seatDrawingVersion(view, { drawingId, source: 'version' })
    if (note) showToast({ text: note, action: versionUndoAction(drawingId, view.head) })
  }, [versionUndoAction, seatDrawingVersion, showToast, mock, tourOn])

  const seatCompletedVersion = useCallback(async (newVersion, envelope, options) => {
    let canonical = false
    try {
      canonical = Object.prototype.hasOwnProperty.call(options ?? {}, 'projectSolarCompletion')
    } catch {
      canonical = false
    }
    if (canonical) {
      if (!projectModeRef.current) return false
      let metadata
      try {
        metadata = options.projectSolarCompletion
      } catch {
        return false
      }
      return projectSolarRuntime.complete(envelope, metadata)
    }
    if (projectModeRef.current) {
      const solarIdentity = [() => envelope?.tool, () => envelope?.result?.tool].some((read) => {
        try {
          const value = read()
          return typeof value === 'string' && Boolean(value.trim())
            && value.trim().toLowerCase().startsWith('solar-')
        } catch {
          return false
        }
      })
      if (solarIdentity) return false
    }
    const scopeCurrent = isScopeCurrent
    const current = () => scopeCurrent()
      && (typeof options?.isCurrent !== 'function' || options.isCurrent())
    if (!current()) return false
    let version = newVersion?.version
    if (mock) {
      try {
        if (!mockVersions.isSeeded() && intake) mockVersions.seedBase(intake)
        const commit = mockVersions.applyDelete(envelope?.result?.removed)
        version = commit.version
      } catch {
        if (!current()) return false
        if (options?.announce !== false) showToast({ text: `Version ${version} created`, action: versionUndoAction(newVersion.drawing_id, version) })
        markRefreshFailure({ drawing_id: newVersion.drawing_id, version })
        return false
      }
    }
    if (envelope?.result?.new_version_readable === false) {
      if (!current()) return false
      recordCommittedUnreadableHead(newVersion)
      if (options?.announce !== false) showToast({ text: `Version ${version} created`, action: versionUndoAction(newVersion.drawing_id, version) })
      return false
    }
    try {
      const view = await getDrawingIntake(mock, newVersion.drawing_id, 'head')
      if (!current()) return false
      seatVersion(view, newVersion.drawing_id, options?.announce === false ? null : `Version ${version} created`, envelope)
      return true
    } catch {
      if (!current()) return false
      if (options?.announce !== false) showToast({ text: `Version ${version} created`, action: versionUndoAction(newVersion.drawing_id, version) })
      markRefreshFailure({ drawing_id: newVersion.drawing_id, version })
      return false
    }
  }, [intake, isScopeCurrent, markRefreshFailure, mock, versionUndoAction, recordCommittedUnreadableHead, seatVersion, showToast, projectSolarRuntime.complete])
  completedVersionRef.current = seatCompletedVersion

  // P2 wave C-2: engagement depth (real CAD work). ONE event for the four
  // version-navigation gestures; action is the closed vocabulary
  // undo/redo/history/preview, counted only when the navigation happened.
  const undoCurrentVersion = useCallback(async () => {
    if (projectModeRef.current) {
      const current = workspaceController.getSnapshot()
      const selected = current.workspace?.drawing_versions?.find((row) => row.version_id === current.canonicalVersionId)
      const previous = current.workspace?.drawing_versions?.filter((row) => row.drawing_id === selected?.drawing_id && row.seq < selected.seq)
        .sort((a, b) => b.seq - a.seq)[0]
      if (!previous || !projectEditorTarget?.restoreVersion) return null
      try {
        const receipt = await projectEditorTarget.restoreVersion(previous.version_id)
        if (await seatProjectDrawingPublication(workspaceController, receipt)) showToast({ text: 'Previous project drawing restored.' })
        return receipt
      } catch (error) { showToast({ text: humanizeError(error) }); return null }
    }
    const view = await undoDrawingVersion()
    if (view) {
      track('drawing.version_navigated', { action: 'undo' })
      showToast({ text: `Reverted to version ${view.head}`, action: versionViewAction(drawingState?.drawing_id, view.head) })
    }
  }, [drawingState, showToast, undoDrawingVersion, versionViewAction, workspaceController, projectEditorTarget])
  undoActionRef.current = cadReview ? null : undoCurrentVersion

  const onRedo = useCallback(async () => {
    if (projectModeRef.current) return null
    const view = await redoDrawingVersion()
    if (view) {
      track('drawing.version_navigated', { action: 'redo' })
      showToast({ text: `Advanced to version ${view.head}`, action: versionViewAction(drawingState?.drawing_id, view.head) })
    }
  }, [drawingState, redoDrawingVersion, showToast, versionViewAction])

  const onToggleHistoryTracked = useCallback(() => {
    if (projectModeRef.current) {
      setProjectPane('versions')
      setBrowserPanel('project')
      return
    }
    returnToDrawing()
    if (!historyOpen) track('drawing.version_navigated', { action: 'history' })
    onToggleHistory()
  }, [historyOpen, onToggleHistory, returnToDrawing])

  const onPreviewVersionTracked = useCallback((...args) => {
    closeStartForChange()
    track('drawing.version_navigated', { action: 'preview' })
    return onPreviewVersion(...args)
  }, [onPreviewVersion, closeStartForChange])

  const onBackToHeadTracked = useCallback((...args) => {
    // Retire the drop immediately, even if its preview has not loaded yet.
    boardTransferScopeRef.current = { ...boardTransferScopeRef.current }
    boardPreviewRunRef.current = null
    setBoardTransferStatus('')
    closeStartForChange()
    return onBackToHead(...args)
  }, [onBackToHead, closeStartForChange])

  const onRestoredTracked = useCallback((...args) => {
    closeStartForChange()
    return onRestoreCommitted(...args)
  }, [onRestoreCommitted, closeStartForChange])

  // --- version-history browser + read-only preview -------------------------
  // --- projects / orgs workspace handlers (item 1) -------------------------
  // Re-hydrate the open project (after a terminal run so jobs[] visibly grows).
  // Both creators take the name from an inline field (ProjectSwitcher, the
  // board slot) and never open a native dialog. A caller with no name (an
  // event object, no argument) is ignored; the ribbon's Create project opens
  // the switcher's inline field instead (projectCreateRequest).
  const onCreateOrg = useCallback(async (givenName) => {
    if (typeof givenName !== 'string') return
    return createWorkspaceOrg(givenName)
  }, [createWorkspaceOrg])

  const onCreateProject = useCallback(async (givenName) => {
    if (typeof givenName !== 'string' || !givenName.trim()) return
    return createWorkspaceProject(givenName)
  }, [createWorkspaceProject])

  const mountedDrawingRef = useRef(null)
  const drawingAttachProjectRef = useRef(openProjectId)
  drawingAttachProjectRef.current = openProjectId
  const onCreateProjectFromDrawing = useCallback(async (givenName) => {
    if (typeof givenName !== 'string' || !givenName.trim()) return
    // Capture drawing custody at the click, before creating opens another project.
    const mounted = mountedDrawingRef.current
    const source = mounted?.mounted ? mountedDrawingSource(mounted) : null
    const result = await createProjectFromDrawing({ name: givenName, source,
      createProject: createWorkspaceProject, importUpload: importUploadedDrawingVersion })
    if (!result) return
    const projectId = result.project.project_id ?? result.project.id
    if (result.attached) {
      if (drawingAttachProjectRef.current === projectId) await rehydrate()
    } else if (result.reason === 'attach-failed') {
      const notifyAttachFailure = (error) => showToast({
        text: `Project created, but this drawing was not added: ${humanizeError(error)}`,
        kind: 'error',
        action: { label: 'Retry', onClick: async () => {
          try {
            // Retry only the attach, retaining the project, drawing and key.
            await result.retry()
            if (drawingAttachProjectRef.current === projectId) await rehydrate()
            showToast({ text: 'Drawing added to the project.' })
          } catch (retryError) {
            notifyAttachFailure(retryError)
          }
        } },
      })
      notifyAttachFailure(result.error)
    } else if (mounted?.mounted) {
      showToast({ text: 'Project created. This drawing is not saved to your account, so it was not added.' })
    }
    return result.project
  }, [createWorkspaceProject, rehydrate, showToast])

  const prepareRunParams = useCallback((tool, params, options) => {
    const isWrite = (tool.capabilities || []).includes('drawing.write')
    const overlays = admittedOverlays(tool?.params, catalogRunOverlays({ enabled: ENV_SOLAR_SETTINGS_FORM, toolName: tool?.name, selectedHandle, isWrite }))
    return prepareCatalogRunParams(tool, params, catalogRunContextRef.current, overlays, options)
  }, [selectedHandle])

  const confirmEmitRef = useRef(null) // P2: run.confirm_shown de-dupe (tour double-arm)
  const tourDispatchRef = useRef(false) // P2: true only while a tour beat's dispatch is in flight
  // P2: committed snapshot for the Esc-interrupt emit. Assigned in an effect
  // (post-commit), not during render, so an abandoned concurrent render can
  // never tear a wrong tool/elapsed pair into the handler; kept out of the
  // Esc listener's deps because elapsed ticks every 1s (useJobController).
  const interruptSnapshotRef = useRef({ tool: null, elapsedMs: null })
  useEffect(() => {
    interruptSnapshotRef.current = { tool: selectedTool?.name || null, elapsedMs: runElapsedMs }
  })
  const armDecision = useCallback((decision) => {
    if (decision?.lane !== 'run') {
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
      return decision
    }
    if (refuseProjectSolar(decision.tool, catalogRunContextRef.current)) {
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
      return
    }
    // Family catalog entries are presentation-normalized. Resolve the canonical
    // flat-catalog record before snapshotting so confirmation compares the same
    // server-sourced definition that RoutePanel will execute.
    // A caller that already refetched (the authored "Run it now" path) hands
    // its resolved record over: `tools` in this closure is the PRE-refetch
    // list, so trusting it would snapshot the provisional record the resolver
    // just rejected. Same preference ToolCast's armCatalogDecision applies.
    const refreshedTool = decision.refreshedTool?.name === decision.tool
      ? decision.refreshedTool
      : null
    const catalogTool = refreshedTool || tools.find((candidate) => candidate.name === decision.tool)
    if (!catalogTool) {
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
      // A defined adapter result publishes the unresolved route for RoutePanel.
      if (decision.slash === true) return decision
      setRunErr('This tool is no longer in your catalog. Choose another tool to run.')
      return
    }
    // A resolved platform session is the authority gate. Off-auth local stacks
    // intentionally omit the auth-only tenant echo and use config.tenant for
    // their X-Tenant-Id stub, so `tenant` itself cannot be the live-run gate.
    if (!mock && session.status !== 'active') {
      setRunErr('Sign in to run tools.', { local: true })
      return
    }
    if (!catalogRunContextRef.current) {
      setRunErr('This workspace has no drawing yet. Import a drawing first.')
      return
    }
    const isWrite = isWriteTool(catalogTool)
    if (
      !mock
      && isWrite
      && catalogRunContextRef.current.projectId == null
      && catalogRunContextRef.current.drawingVersion == null
    ) {
      setRunErr('The drawing is not ready. Refresh it before running tools that change it.')
      return
    }
    if (running) {
      setRunErr('Another run is in progress. Wait for it to finish, then try again.')
      return
    }
    if (previewing) {
      setRunErr("You're viewing an older version. Return to the latest version to run tools.")
      return
    }
    if (isWrite && (writeLocked || !canRunWrite)) {
      setRunErr("This drawing is locked for editing, so tools that change it can't run right now.")
      return
    }
    // W4g-2 (one head): every run path (ribbon, rail, slash, the natural-
    // language route, the tour) arms through here, so this is the one place
    // a write tool is refused while the browser engine holds unsaved edits.
    if (isWrite && engineDirty) {
      setRunErr(`Save or discard your drawing edits before running ${catalogTool.label || 'this tool'}.`)
      return
    }
    const prepared = prepareRunParams(catalogTool, decision.params, { complete: decision.paramsComplete === true })
    const staged = stageRunIntent(runIntentStateRef.current, {
      intentId: `${runIntentSessionRef.current}:${++runIntentSeqRef.current}`,
      toolName: catalogTool.name,
      params: prepared,
      context: catalogRunContextRef.current,
      toolSnapshot: createCatalogToolSnapshot(catalogTool),
    })
    runIntentStateRef.current = staged.state
    const { refreshedTool: _refreshedTool, ...publicDecision } = decision
    const armed = {
      ...publicDecision,
      tool: catalogTool.name,
      params: staged.intent.params,
      runIntent: staged.intent,
    }
    // P2: confirm-to-run conversion top. `source` comes from the decision's
    // own construction site (catalog/tour stamp source; slash decisions
    // carry slash:true; the NL route is 'prompt'). A tour beat's FIRST arm
    // comes through the dispatch route, which knows nothing of the tour, so
    // the in-flight flag reattributes it; the tour's catalog re-arm is then
    // the de-duped duplicate (review #427 round-2 warn 5 + round-3 warn 1).
    const emitKey = `${catalogTool.name}`
    const nowTs = Date.now()
    const last = confirmEmitRef.current
    if (!(last && last.key === emitKey && nowTs - last.ts < 2000)) {
      const source = decision.source
        || (tourDispatchRef.current ? 'tour' : decision.slash ? 'slash' : 'prompt')
      // `source` rides the ref so run.confirmed can report the SAME
      // provenance and ms_since_shown without re-deriving either.
      confirmEmitRef.current = { key: emitKey, ts: nowTs, source }
      track('run.confirm_shown', {
        tool: catalogTool.name,
        is_write: isWrite,
        source,
      })
    }
    return armed
  }, [tools, mock, session.status, prepareRunParams, running, previewing, writeLocked, canRunWrite, catalogRunContext, engineDirty, refuseProjectSolar])
  const projectSource = useProjectSourceController({ projectId: openProjectId, orgId, signedIn, mock, startAgentTurn,
    sourceContext: activeSurface === 'ios' ? 'native' : 'browser' })
  catalogUiRef.current = { armDecision, startAgentTurn: startComposerTurn, running,
    openProjectSource: (text, options) => ['browser', 'ios'].includes(activeSurface) ? projectSource.open(text, options) : false }

  const onRequestCatalogRun = useCallback((tool, params, rationale = null, source = 'catalog', { complete = false } = {}) => {
    if (!tool) return
    if (refuseProjectSolar(tool.name, catalogRunContextRef.current)) return
    return commitCatalogDecision({
      lane: 'run', tool: tool.name, params, confidence: 1,
      paramsComplete: complete === true,
      rationale: rationale || 'Catalog selection. Confirm the exact tool and parameters before it runs.',
      alternatives: [],
      source, // P2: run.confirm_shown attribution (catalog by default, tour from the tour beat)
    })
  }, [commitCatalogDecision, refuseProjectSolar])

  /* Legacy inline run lifecycle is disabled; useJobController owns it.
  const onRun = useCallback(async (tool, params, {
    intentConfirmed = false, runContext = null, idempotencyKey = null,
  } = {}) => {
    // Read-only version preview never mutates head — Run is disabled while previewing.
    if (previewing) return
    // Single-writer lock (item 3): write tools are suppressed while another
    // session holds the checkout; read tools are unaffected. Defensive guard —
    // the Run buttons for write tools are already disabled while locked.
    if (writeLocked && (tool.capabilities || []).includes('drawing.write')) return
    const seq = ++runSeqRef.current // Esc-interrupt detaches this run's handlers
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    setRoute(null); setRouteErr(null) // the decision strip is consumed by the run
    // Race tier (wire §11): taking the chip makes the deterministic run the
    // answer — stop RENDERING the agent stream. The turn itself may complete
    // server-side and stays persisted in the transcript; it is never cancelled.
    setAgentMode((m) => (m === 'race' ? null : m))
    setSelectedTool(tool)
    setRunning(true); setRunErr(null); setResult(null)
    setRunStatus(null); setRunProgress(null); setRunElapsedMs(null); runningSinceRef.current = null
    setOverlayStale(false); setCurrentJobId(null); setRefreshFail(null)
    const merged = intentConfirmed ? params : prepareRunParams(tool, params)
    const executionContext = runContext || catalogRunContext
    lastRunRef.current = { tool, params: merged }
    // feed the picked entity to the tool so an edit tool can target it. A write
    // tool (delete-marked-panel) reads `handle`, so map the selection onto it
    // too — that makes the pending ghost's previewed deletion the real target.
    try {
      let env
      if (mock) {
        // Mock stays fully client-side — no jobs API, no progress phases.
        env = await runTool(mock, tool, merged, shown)
      } else {
        env = await runToolAsync(tool, merged, executionContext.drawingId, {
          // When a project is open, link the run so a platform Job row is recorded
          // (X-Org-Id + X-Project-Id) and the workspace jobs[] grows.
          orgId: executionContext.orgId || undefined,
          projectId: executionContext.projectId || undefined,
          dwgVersion: executionContext.drawingVersion ?? undefined,
          idempotencyKey: idempotencyKey || undefined,
          catalogDigest: (runContext?.toolSnapshot?.catalogDigest
            || createCatalogToolSnapshot(tool).catalogDigest || undefined),
          onSubmit: (job_id) => { saveInflight(job_id, tool.name); setCurrentJobId(job_id) },
          onStatus: (st) => {
            // Richer progress string (e.g. 'executing' · 'storing version' ·
            // 'extracting') when the backend emits it; null falls back to status.
            setRunProgress(st.progress || null)
            if (st.status === 'running') markRunning()
            else setRunStatus(st.status || 'running')
          },
        })
      }
      if (runSeqRef.current !== seq) return // interrupted — the rail keeps the job
      setResult(env)
      // Completed event -> NT2 toast (bottom-center, quiet View action).
      if (env?.ok) {
        showToast({ text: `${tool.name} complete`, action: { label: 'View', onClick: viewResult } })
      }
      // Write loop (§11): a drawing.write run stamps result.new_version. Fetch
      // the fresh head intake and swap the viewer to the new version.
      if (!mock && env?.ok && env.result?.new_version) {
        const nv = env.result.new_version
        try {
          const view = await getDrawingIntake(mock, nv.drawing_id, 'head')
          seatVersion(view, nv.drawing_id, `Version ${nv.version} created`)
        } catch {
          // Completed act -> plain NT2 toast; the failed refresh surfaces as an
          // X1 red row at the viewer card (a failed act is never a toast).
          showToast({ text: `Version ${nv.version} created`, action: { label: 'Undo', undo: true, onClick: onUndo } })
          setRefreshFail({ drawing_id: nv.drawing_id, version: nv.version })
        }
      }
      // MOCK write loop (M3): the same beat, served by the in-memory chain —
      // commit v2 locally, then seat it through the identical seatVersion path
      // so Undo / Redo / History light up in the demo.
      if (mock && env?.ok && env.result?.new_version) {
        const nv = env.result.new_version
        // The engine's `new_version.version` is hardcoded to 2; only the chain
        // knows the real appended version, so a SECOND delete must read v3 here.
        let commit = null
        try {
          if (!mockVersions.isSeeded() && intake) mockVersions.seedBase(intake)
          commit = mockVersions.applyDelete(env.result.removed)
          const view = await getDrawingIntake(mock, nv.drawing_id, 'head')
          seatVersion(view, nv.drawing_id, `Version ${commit.version} created`, env)
        } catch {
          // Completed act -> plain NT2 toast; the failed refresh surfaces as an
          // X1 red row at the viewer card (a failed act is never a toast).
          showToast({ text: `Version ${commit?.version ?? nv.version} created`, action: { label: 'Undo', undo: true, onClick: onUndo } })
          setRefreshFail({ drawing_id: nv.drawing_id, version: commit?.version ?? nv.version })
        }
      }
    } catch (e) {
      if (runSeqRef.current === seq) setRunErr(humanizeError(e))
    } finally {
      if (runSeqRef.current === seq) {
        setRunning(false)
        setRunStatus(null); setRunProgress(null); setRunElapsedMs(null); runningSinceRef.current = null
      }
      if (!mock) {
        clearInflight(); refreshJobs(); loadUsage(); loadCheckout()
        // re-hydrate the open project so its jobs[] reflects the just-finished run
        if (openProjectId) rehydrate()
      }
    }
  }, [mock, shown, intake, selectedHandle, markRunning, seatVersion, refreshJobs, previewing, loadUsage,
      loadCheckout, writeLocked, openProjectId, rehydrate, showToast, viewResult, prepareRunParams, catalogRunContext])
  */

  const onRun = useCallback(async (tool, params, {
    intentConfirmed = false, runContext = null, idempotencyKey = null,
  } = {}) => {
    if (refuseProjectSolar(tool?.name, runContext || catalogRunContextRef.current)) return null
    if (previewing) return null
    const isWrite = isWriteTool(tool)
    if (writeLocked && isWrite) {
      setRunErr(writeLockRefusalMessage(lock, ownHolder))
      return null
    }
    closeStartForChange()
    // W4g-2 (one head), held at EXECUTION time. armDecision refuses the click
    // that stages a run, but the confirm strip stays open while the drafter
    // keeps drawing (engine tools never touch the run intent), so an edit
    // made between arming and confirming reaches here with the engine dirty.
    // Every path to a run ends in this call (the confirm click, the mock
    // path, the tour), and the ref carries the current fact, not a closure's.
    if (isWrite && engineDirtyRef.current) {
      setRunErr(`Save or discard your drawing edits before running ${tool.label || 'this tool'}.`)
      return null
    }
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    // ranTool lets the controller resolve a shown route honestly: this run IS
    // the routed tool -> accepted; a different tool -> invalidated.
    dismissRoute({ ranTool: tool.name })
    if (agentMode === 'race') clearAgentMode()
    setSelectedTool(tool)
    setOverlayStale(false); markRefreshFailure(null)
    const merged = intentConfirmed ? params : prepareRunParams(tool, params)
    const executionContext = runContext || catalogRunContext
    lastRunRef.current = { tool, params: merged }
    if (isWrite && !mock && !executionContext.projectId && !checkout.actions.getCapability()) {
      const taken = await ensureWriteCheckout({ checkout, lock, ownHolder, formatError: humanizeError })
      if (!taken.ok) {
        setRunErr(taken.message)
        return null
      }
    }

    const envelope = await runJob({
      toolName: tool.name,
      submission: { params: merged },
      execute: ({ onSubmit, onStatus, signal }) => (mock
        ? runTool(mock, tool, merged, shown)
        : executionContext.projectId ? runProjectCatalogTool({
          projectSolar, tool, params: merged, context: executionContext,
          catalogDigest: (runContext?.toolSnapshot?.catalogDigest
            || createCatalogToolSnapshot(tool).catalogDigest || undefined),
          idempotencyKey, onSubmit, onStatus, signal })
        : runToolAsync(tool, merged, executionContext.drawingId, {
          orgId: executionContext.orgId || undefined,
          projectId: executionContext.projectId || undefined,
          dwgVersion: drawingVersionForRun(tool, executionContext, health?.aps_live),
          idempotencyKey: idempotencyKey || undefined,
          catalogDigest: (runContext?.toolSnapshot?.catalogDigest
            || createCatalogToolSnapshot(tool).catalogDigest || undefined),
          checkoutCapability: checkout.actions.getCapability() || undefined,
          onSubmit,
          onStatus,
          signal,
        })),
    })

    if (refuseProjectSolar(tool?.name, runContext || catalogRunContextRef.current)) return null

    const failureMessage = runFailureMessage(envelope, humanizeError)
    if (failureMessage) setRunErr(failureMessage)

    if (!mock) {
      loadUsage(); checkout.actions.refresh()
      // A project write names its new canonical version: reconcile once and select it, so CAD,
      // the board and Undo all read the written version. Any other run only reconciles.
      const written = executionContext.projectId && envelope?.ok === true
        && envelope.version && typeof envelope.version === 'object' ? envelope.version : null
      if (written) await seatProjectDrawingPublication(workspaceController, { drawing_version: written })
      else if (openProjectId) rehydrate()
    }
    return envelope
  }, [agentMode, catalogRunContext, checkout, clearAgentMode, dismissRoute, loadUsage, lock, mock, ownHolder, projectSolar,
    workspaceController, health?.aps_live, openProjectId, prepareRunParams, markRefreshFailure, previewing, rehydrate,
    runJob, setRunErr, shown, writeLocked, closeStartForChange, refuseProjectSolar])

  const onRunArloReference = useCallback(async (input, { scope, signal, idempotencyKey }) => {
    const currentProject = () => {
      const current = workspaceController.getSnapshot()
      return readActiveScope() === scope && current.openProjectId === input.project_id
        && current.workspace?.project?.org_id === input.organization_id
    }
    const refused = message => ({ ok: false, error: { message } })
    if (!signedIn || mock || !currentProject()) return refused('The account or project changed. Open the project and choose Run ARLO again.')
    if (signal.aborted) return refused('The ARLO run was cancelled. Choose Run ARLO again when ready.')
    if (running) return { ok: false, error: { message: 'Wait for the current tool run to finish before starting ARLO.' } }

    let tools
    try {
      tools = await getTools(false)
    } catch {
      return refused('The ARLO tool catalog could not be loaded. Try Run ARLO again.')
    }
    if (signal.aborted) return refused('The ARLO run was cancelled. Choose Run ARLO again when ready.')
    if (!currentProject()) return refused('The account or project changed. Open the project and choose Run ARLO again.')
    const arloTool = Array.isArray(tools) ? tools.find(tool => tool.name === 'arlo-design') : null
    if (typeof arloTool?.catalog_digest !== 'string' || !arloTool.catalog_digest.trim()) {
      return refused('ARLO is unavailable or its catalog confirmation is missing. Refresh tools and choose Run ARLO again.')
    }

    const envelope = await runJob({
      toolName: 'arlo-design',
      execute: async ({ onSubmit, onStatus, signal: jobSignal }) => {
        if (signal.aborted || jobSignal.aborted || !currentProject()) return null
        const output = await runToolAsync('arlo-design', input.request, input.input_version_id, {
          orgId: input.organization_id, projectId: input.project_id, idempotencyKey,
          catalogDigest: arloTool.catalog_digest,
          signal: jobSignal,
          onSubmit: id => { if (currentProject()) onSubmit(id) },
          onStatus: status => { if (currentProject()) onStatus(status) },
        })
        return currentProject() ? output : null
      },
    })
    if (!currentProject()) return null
    await rehydrate()
    return currentProject() ? envelope : null
  }, [mock, rehydrate, runJob, running, signedIn, workspaceController])

  const onConfirmCatalogRun = useCallback(async (intent, tool, params) => {
    if (refuseProjectSolar(intent?.toolName || tool?.name, intent?.context)) {
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current, intent?.intentId)
      dismissRoute({ outcome: 'invalidated' })
      if (ENV_SOLAR_FLOW_RAIL) clearSolarFlowStaged(intent?.intentId ?? null)
      return
    }
    let currentTool = tool
    let toolSnapshot
    try {
      if (!mock) {
        const latestTools = await getTools(false)
        if (refuseProjectSolar(intent?.toolName || tool?.name, intent?.context)) {
          runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current, intent?.intentId)
          dismissRoute({ outcome: 'invalidated' })
          if (ENV_SOLAR_FLOW_RAIL) clearSolarFlowStaged(intent?.intentId ?? null)
          return
        }
        currentTool = latestTools.find((candidate) => candidate.name === intent?.toolName) || null
      }
      if (currentTool) toolSnapshot = createCatalogToolSnapshot(currentTool)
    } catch (cause) {
      setRunErr(humanizeError(cause))
      return
    }
    if (!currentTool) {
      runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current, intent?.intentId)
      dismissRoute({ outcome: 'invalidated' })
      setRunErr('That catalog tool changed or is no longer available. Choose Run again to review it.')
      if (ENV_SOLAR_FLOW_RAIL) clearSolarFlowStaged(intent?.intentId ?? null)
      return
    }
    const confirmed = confirmRunIntent(runIntentStateRef.current, {
      intentId: intent?.intentId,
      sessionId: intent?.sessionId,
      toolName: currentTool?.name,
      params,
      context: catalogRunContextRef.current,
      toolSnapshot,
    })
    runIntentStateRef.current = confirmed.state
    if (!confirmed.ok) {
      dismissRoute({ outcome: 'invalidated' })
      setRunErr(confirmed.code === 'changed_tool_snapshot' || confirmed.code === 'changed_tool'
        ? 'That catalog tool changed or is no longer available. Choose Run again to review it.'
        : 'That run confirmation is no longer valid. Choose Run again to review it.')
      if (ENV_SOLAR_FLOW_RAIL) clearSolarFlowStaged(intent?.intentId ?? null)
      return
    }
    // P2 wave C-2: trust-gate friction. This is THE confirm click (the only
    // path from an armed intent to onRun with intentConfirmed). source and
    // ms_since_shown come from the confirm_shown emit's own record; when the
    // ref names a different tool (2s window expired edge), both are omitted
    // rather than guessed.
    {
      const shownRec = confirmEmitRef.current
      const matches = shownRec && shownRec.key === currentTool?.name
      track('run.confirmed', {
        tool: currentTool?.name,
        ...(matches && shownRec.source ? { source: shownRec.source } : {}),
        ...(matches ? { ms_since_shown: Date.now() - shownRec.ts } : {}),
      })
    }
    const runPromise = onRun(currentTool, confirmed.execution.params, {
      intentConfirmed: true,
      runContext: { ...confirmed.execution.context, toolSnapshot: confirmed.execution.toolSnapshot },
      idempotencyKey: confirmed.execution.intentId,
    })
    if (ENV_SOLAR_SETTINGS_FORM && settingsRunRef.current?.intentId === confirmed.execution.intentId) {
      const intentId = confirmed.execution.intentId
      runPromise.then((envelope) => {
        if (envelope && settingsRunRef.current?.intentId === intentId) {
          setSettingsRunResult({ ...settingsRunRef.current, envelope })
        }
      }, () => {})
    }
    if (ENV_SOLAR_FLOW_RAIL) {
      // The step rail learns a run's outcome only from this confirmed run's own settle, matched by intent.
      const intentId = confirmed.execution.intentId
      const staged = solarFlowRunRef.current
      const flowRun = staged?.intentId === intentId ? { ...staged, confirmed: true }
        : settingsRunRef.current?.intentId === intentId
          ? { intentId, tool: SOLAR_SETTINGS_TOOL_NAME, drawingId: settingsRunRef.current.drawingId ?? null, confirmed: true }
          : null
      // Another intent confirmed: a step intent still waiting on its confirm was replaced, so it is no longer pending.
      if (flowRun || !staged?.confirmed) {
        solarFlowRunRef.current = flowRun
        setSolarFlowPending(flowRun ? flowRun.tool : null)
      }
      if (flowRun) {
        const settle = (envelope) => {
          if (solarFlowRunRef.current !== flowRun) return
          solarFlowRunRef.current = null
          setSolarFlowPending(null)
          if (solarFlowRunOutcome(envelope).ok) solarFlowRetainedRef.current.delete(flowRun.tool)
          setSolarFlowRuns((previous) => solarFlowRecordRun(previous, flowRun, envelope))
        }
        runPromise.then(settle, () => settle(null))
      }
    }
    return runPromise
  }, [dismissRoute, mock, onRun, refuseProjectSolar, clearSolarFlowStaged])

  // Retry the last run (plain affordance for retryable failures / transport hiccups).
  const onRetry = useCallback(() => {
    if (requiresReconciliation(runErr) || requiresReconciliation(result?.error)) return
    const last = lastRunRef.current
    if (refuseProjectSolar(last?.tool?.name)) return
    if (last) onRequestCatalogRun(last.tool, last.params, null, 'catalog', { complete: true })
  }, [onRequestCatalogRun, refuseProjectSolar, runErr, result])

  // S20: a failed job row's Retry in the rail re-dispatches that job's tool
  // through the same confirm path as onRetry (never a silent run). The row
  // that IS the last run keeps its inputs; any other failed row re-arms the
  // tool with its defaults, because the jobs list carries no params.
  const onRetryJob = useCallback((job) => {
    if (!job || job.status !== 'failed' || typeof job.tool !== 'string') return
    if (refuseProjectSolar(job.tool)) return
    const last = lastRunRef.current
    const sameRun = !!last && last.tool?.name === job.tool && currentJob?.job_id === job.job_id
    const tool = sameRun ? last.tool : tools.find((candidate) => candidate.name === job.tool)
    if (!tool) {
      setRunErr(`${job.tool} cannot be retried: it is no longer in the catalog.`)
      return
    }
    onRequestCatalogRun(tool, sameRun ? last.params : {}, null, 'catalog', { complete: sameRun })
  }, [currentJob, onRequestCatalogRun, setRunErr, tools, refuseProjectSolar])

  // Guided Solar step rail: Solar settings opens its typed form; every other step opens the step editor.
  const onOpenSolarFlowStep = useCallback((row) => {
    if (!row || typeof row.name !== 'string') return
    if (refuseProjectSolar(row.name)) return
    if (row.name === SOLAR_SETTINGS_TOOL_NAME) {
      setSolarFlowEditor(null)
      setSolarFormTool(row)
      return
    }
    setSolarFormTool(null)
    setSolarFlowEditor(row)
  }, [refuseProjectSolar])

  const onOpenSolarForm = useCallback((row) => {
    if (refuseProjectSolar(row?.name || SOLAR_SETTINGS_TOOL_NAME)) return
    setSolarFormTool(row)
  }, [refuseProjectSolar])

  // A step submit arms the same confirm path as the ribbon; the rail never runs a tool itself.
  const catalogDigestOf = useCallback((name) => {
    const row = tools.find((tool) => tool.name === name)
    if (!row) return null
    try { return createCatalogToolSnapshot(row).catalogDigest } catch { return null }
  }, [tools])
  const onRunCombinerPlacement = useCallback((params) => {
    if (refuseProjectSolar('solar-combiners')) return false
    const row = tools.find((tool) => tool.name === 'solar-combiners')
    if (!row) {
      setRunErr('Combiner placement is not in this catalog.')
      return false
    }
    return Boolean(onRequestCatalogRun(row, params, RIBBON_RATIONALE, 'ribbon', { complete: true })?.runIntent?.intentId)
  }, [onRequestCatalogRun, tools, refuseProjectSolar])

  const onStageSolarEdgeAccept = useCallback((params) => {
    if (refuseProjectSolar('solar-solaredge-accept')) return false
    const row = tools.find((tool) => tool.name === 'solar-solaredge-accept')
    if (!row) {
      setRunErr('Tracking label acceptance is not in this catalog.')
      return false
    }
    return Boolean(onRequestCatalogRun(row, params, RIBBON_RATIONALE, 'ribbon', { complete: true })?.runIntent?.intentId)
  }, [onRequestCatalogRun, tools, refuseProjectSolar])

  const onSubmitSolarFlowStep = useCallback((row, params) => {
    if (refuseProjectSolar(row?.name || SOLAR_SETTINGS_TOOL_NAME)) return
    const drawingId = catalogRunContextRef.current?.drawingId ?? null
    const retained = solarFlowRetainedRef.current
    if (!retained.has(row.name) && retained.size >= MAX_FLOW_STEPS) retained.delete(retained.keys().next().value)
    retained.set(row.name, { drawingId, values: params })
    const armed = onRequestCatalogRun(row, params, RIBBON_RATIONALE, 'ribbon', { complete: true })
    const intentId = armed?.runIntent?.intentId
    if (!intentId) return
    solarFlowRunRef.current = { intentId, tool: row.name, drawingId }
    setSolarFlowPending(row.name)
  }, [onRequestCatalogRun, refuseProjectSolar])

  // Closing the editor before the confirm clears the pending mark; a later confirm of that intent restores it.
  const onCloseSolarFlowStep = useCallback(() => {
    if (solarFlowRunRef.current && !solarFlowRunRef.current.confirmed) setSolarFlowPending(null)
    setSolarFlowEditor(null)
  }, [])

  const onSolarFlowChange = useCallback((next) => {
    setSolarFlow(solarFlowId(next))
    onCloseSolarFlowStep()
    setSolarFormTool(null)
  }, [onCloseSolarFlowStep])

  // Dismissing the confirm strip ends a step run that never ran, so the rail stops showing it pending.
  const onDismissSolarFlowRoute = useCallback(() => {
    clearSolarFlowStaged()
    dismissRoute()
  }, [clearSolarFlowStaged, dismissRoute])

  // Any other way the armed step intent leaves the confirm strip unconfirmed (typed over, replaced,
  // a drawing change) also ends it: pending holds only while the strip still carries that intent.
  useEffect(() => {
    if (!ENV_SOLAR_FLOW_RAIL) return
    const staged = solarFlowRunRef.current
    if (staged && !staged.confirmed && route?.runIntent?.intentId !== staged.intentId) clearSolarFlowStaged(staged.intentId)
  }, [route, solarFlowPending, clearSolarFlowStaged])

  // solar-parity-017: the run kept across a sign-in expiry goes back through
  // the same confirm ladder as a catalog pick, so nothing runs on its own. The
  // catalog loads before arming; only an armed run releases the saved inputs.
  const onResumePendingRun = useCallback(async () => {
    if (mock) return
    // Refuse a saved project Solar run before loading its catalog.
    if (refuseProjectSolar(pendingRun?.tool)) return
    let prepared
    try {
      prepared = await preparePendingRun(() => getTools(false))
    } catch {
      setRunErr('The saved run could not be prepared, so your inputs were kept.')
      return
    }
    if (!prepared) return
    const { pending, tool } = prepared
    if (refuseProjectSolar(tool?.name || pending.tool)) return
    if (tool) {
      const armed = onRequestCatalogRun(tool, pending.params, null, 'catalog', { complete: true })
      if (armed?.runIntent?.intentId) prepared.complete?.()
    } else setRunErr('This tool is no longer in your catalog. Your saved inputs were kept.')
  }, [mock, onRequestCatalogRun, pendingRun, preparePendingRun, setRunErr, refuseProjectSolar])

  // An agent-dispatched job (job_linked event) -> the SAME §7 attach
  // affordance the tab-close re-attach uses: subscribe to the job, stream
  // progress into the result pane, toast on completion. Never re-submits.
  /* Legacy inline attach lifecycle is disabled; useJobController owns it.
  const onAttachAgentJob = useCallback(async (jobId, toolName) => {
    if (!jobId || mock) return
    const seq = ++runSeqRef.current // Esc-interrupt detaches, like any run
    setSelectedTool({ name: toolName || 'job' })
    setCurrentJobId(jobId)
    setRunning(true); setRunErr(null); setResult(null)
    setRunStatus(null); setRunProgress(null); setRunElapsedMs(null); runningSinceRef.current = null
    try {
      const env = await attachToJob(jobId, {
        onStatus: (st) => {
          if (runSeqRef.current !== seq) return
          setRunProgress(st.progress || null)
          if (st.status === 'running') markRunning()
          else setRunStatus(st.status || 'running')
        },
      })
      if (runSeqRef.current === seq) {
        setResult(env)
        if (env?.ok) {
          showToast({ text: `${toolName || env.tool || 'job'} complete`, action: { label: 'View', onClick: viewResult } })
        }
        // Agent-dispatched writes use the same immutable version contract as
        // catalog runs. Attaching must seat the new head, otherwise the receipt
        // says the write completed while the viewer still shows its parent.
        if (env?.ok && env.result?.new_version) {
          const nv = env.result.new_version
          try {
            const view = await getDrawingIntake(false, nv.drawing_id, 'head')
            seatVersion(view, nv.drawing_id, `Version ${nv.version} created`)
          } catch {
            showToast({ text: `Version ${nv.version} created`, action: { label: 'Undo', undo: true, onClick: onUndo } })
            setRefreshFail({ drawing_id: nv.drawing_id, version: nv.version })
          }
        }
      }
    } catch (e) {
      if (runSeqRef.current === seq) setRunErr(String(e.message || e))
    } finally {
      if (runSeqRef.current === seq) {
        setRunning(false)
        setRunStatus(null); setRunProgress(null); setRunElapsedMs(null); runningSinceRef.current = null
      }
      refreshJobs()
    }
  }, [mock, markRunning, refreshJobs, seatVersion, showToast, viewResult])
  */

  const onAttachAgentJob = useCallback(async (jobId, toolName) => {
    if (!jobId || mock) return null
    if (refuseProjectSolar(toolName)) return null
    // P2 wave C-2: agent-to-deterministic-run conversion, at the one seam
    // where a chat-dispatched job enters the run pane.
    track('agent.job_linked', { tool: toolName || 'job' })
    setSelectedTool({ name: toolName || 'job' })
    const envelope = await attachSharedJob(jobId, { toolName: toolName || 'job', persist: true })
    // An agent link may carry no tool name, or a wrong one: the envelope names
    // the job's own tool, so a project Solar job is refused here as well.
    if (refuseProjectSolar(toolName) || refuseProjectSolar(envelope?.tool)) return null
    // S23 agent checkpoints: an agent turn whose job committed a drawing
    // version raises one keyed notice (S1 keyed push, so a second checkpoint
    // updates it in place) whose Undo is the ribbon's own onUndo.
    if (envelope?.ok && envelope.result?.new_version) {
      showToast({
        key: 'agent-checkpoint',
        text: 'Checkpoint saved',
        action: { label: 'Undo', onClick: () => { void onUndo() } },
      })
    }
    return envelope
  }, [attachSharedJob, mock, onUndo, showToast, refuseProjectSolar])

  // X1 Retry for a failed post-write viewer refresh — re-fetch head and seat it.
  const onAuthor = useCallback(async (description, targetToolName = null, opts = {}) => {
    // R5 only stages bytes. It must not place a tool in the runnable catalog.
    // `opts.allowSecretOnce` is the AuthorPanel "Send anyway" authorisation,
    // forwarded as a parameter of this one staging call.
    return authorStage.stage(description, targetToolName, opts)
  }, [authorStage.stage])

  const refreshAuthorCost = useRef(null)
  refreshAuthorCost.current = meter.enabled ? meter.refresh : null
  const onTourAuthorSettled = useCallback((signal) => {
    refreshAuthorCost.current?.()
    if (mock && tourOn && demoSteps[tourStepRef.current]?.id === 'author' && signal === authorSignal) {
      setTourLanded(true)
    }
  }, [mock, tourOn, authorSignal, demoSteps])

  const onReviseAuthoredTool = useCallback((tool) => {
    if (!tool?.name || authorPendingRef.current) return
    setAuthorTargetTool(tool.name)
    setAuthorSeed('')
    setAuthorSignal((value) => value + 1)
    setAuthorOpen(true)
    setTimeout(() => authorSectionRef.current?.scrollIntoView({ block: 'nearest' }), 0)
  }, [])

  const onCancelAuthorRevision = useCallback(() => {
    if (authorPendingRef.current) return
    setAuthorTargetTool(null)
    setAuthorSeed('')
    setAuthorSignal((value) => value + 1)
  }, [])

  const onPublishAuthor = useCallback(async (staged) => {
    const res = await publishStagedAuthor(mock, staged)
    const tool = res.tool || staged.tool
    if (res.published) {
      upsertTool(tool)
      // The ribbon's Author cluster shows this tool from here on, and says
      // honestly that it is not runnable until the catalog issues its digest.
      setLastAuthoredTool(tool)
      // Re-group the catalog so the new tool lands in "Custom authored tools"
      // (visible re-fetch of the grouped capabilities).
      loadCatalog()
      // Authoring is a ~1-2 min agent run — surface completion as an NT2 toast so
      // it is visible even when the author section is collapsed / scrolled away.
      showToast({
        text: `Tool published: ${tool.name}`,
        action: {
          label: 'View',
          onClick: () => {
            setAuthorOpen(true)
            setTimeout(() => authorSectionRef.current?.scrollIntoView({ block: 'nearest' }), 0)
          },
        },
      })
      authorStage.completePublication()
    }
    return { ...res, tool }
  }, [authorStage.completePublication, mock, loadCatalog, showToast, upsertTool])

  // "Run it now" from the author card — prefill the RUN lane (RoutePanel) with
  // the just-authored tool so the user confirms before it runs (paid actions
  // never auto-execute). The tool is already in `tools` (onAuthor added it), so
  // RoutePanel resolves it and shows a single Run.
  // ONE honest path, the same one ToolCast.useAuthoredTool walks: refetch the
  // runnable catalog, resolve the published tool through the single oracle
  // (site/publishedCatalogTool.js, pinned by publishedCatalogTool.test.mjs),
  // and surface its sentence instead of arming a run against a record the
  // catalog has not issued a digest for. This shell used to trust the
  // provisional publish response and arm regardless.
  const onUseAuthored = useCallback(async (tool) => {
    if (!tool) return
    const refreshedTools = await loadCatalogTools()
    let runnableTool
    try {
      runnableTool = resolvePublishedCatalogTool(tool, refreshedTools)
    } catch (cause) {
      showToast({ text: humanizeError(cause) })
      return
    }
    setLastAuthoredTool(runnableTool)
    const armed = commitCatalogDecision({
      lane: 'run', tool: runnableTool.name, params: {}, confidence: 0.99,
      rationale: `Authored just now. Confirm to run “${runnableTool.name}”.`,
      alternatives: [],
      // The refetched record, so armDecision snapshots what the catalog just
      // issued rather than this render's stale `tools`.
      refreshedTool: runnableTool,
      // P2 parity with ToolCast: 'authored' is already in the
      // run.confirm_shown source vocabulary.
      source: 'authored',
    })
    if (!armed?.runIntent?.intentId) return
    setTimeout(() => document.querySelector('main')?.scrollIntoView({ block: 'start', behavior: 'smooth' }), 0)
  }, [commitCatalogDecision, loadCatalogTools, showToast])

  // --- prompt-first dispatch (§12) -----------------------------------------
  // Live preview of which lane the text will route to (lights the hero's dots).
  // The slash-completable catalog: every runnable tool the CURRENT plan allows
  // (write tools drop out when the plan lacks run_write — the menu only offers
  // what the end user can actually complete and run).
  // `override` is an optional explicit string — the guided tour's canned prompt,
  // or the menu-picked "/tool" (state hasn't flushed yet). Click handlers pass
  // an event object, which is NOT a string, so the normal "dispatch what's in
  // the bar" path is untouched.
  /* Legacy inline catalog dispatch is disabled; useCatalogController owns it.
  const onDispatch = useCallback(async (override) => {
    const text = (typeof override === 'string' ? override : prompt).trim()
    if (!text || routing || running) return // no new decision while a run is in flight (Esc interrupts first)
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    // Slash fast-path: "/name" is an EXPLICIT invocation — no NL router call.
    // The route decision strip still asks for confirmation before anything runs.
    if (text.startsWith('/')) {
      const name = text.slice(1).split(/\s+/)[0]
      if (!name) return
      setRoute(null); setRouteErr(null)
      const t = tools.find((x) => (x.name || '').toLowerCase() === name.toLowerCase())
      if (t) {
        armDecision({
          lane: 'run', tool: t.name, params: {}, confidence: 1,
          rationale: `Explicit /${t.name} — you picked this tool.`,
          alternatives: [], slash: true,
        })
      } else {
        // Unknown name -> the resolver rows offer the nearest catalog matches:
        // substring hits first, else longest-common-prefix ≥ 3 (catches
        // trailing typos like /count-by-layre -> count-by-layer).
        const q = name.toLowerCase()
        const lcp = (a, b) => {
          let n = 0
          while (n < a.length && n < b.length && a[n] === b[n]) n++
          return n
        }
        const near = tools
          .map((x) => {
            const nm = (x.name || '').toLowerCase()
            return { x, score: nm.includes(q) ? 1000 + q.length : lcp(nm, q) }
          })
          .filter((s) => s.score >= 3)
          .sort((a, b) => b.score - a.score)
          .slice(0, 3)
          .map((s) => ({ tool: s.x.name, description: s.x.description }))
        setRoute({ lane: 'run', tool: name, params: {}, confidence: 0, alternatives: near, slash: true })
      }
      return
    }
    setRouting(true); setRoute(null); setRouteErr(null)
    try {
      const r = await nlPrompt(mock, text, tools)
      // Two-tier dispatch (wire contract §11). Tier 1 (the deterministic §12
      // classifier above) never changes; the agent tier is ADDITIVE and only
      // exists in live mode with the converse entitlement (agentDisabled).
      const conf = Number(r.confidence) || 0
      const openAuthorFlow = () => {
        setAuthorSeed(text)
        setAuthorSignal((n) => n + 1)
        setAuthorOpen(true)
        // bring the (left-rail) author flow into view
        setTimeout(() => authorSectionRef.current?.scrollIntoView({ block: 'nearest' }), 0)
      }
      const chipOnly = agentDisabled ||
        (r.lane === 'run' && !!r.tool && conf >= THRESHOLDS.CHIP_ONLY)
      if (chipOnly) {
        // Today's behavior verbatim (also the whole story when the agent tier
        // is disabled: mock, or a plan without converse).
        armDecision(r)
        if (r.lane === 'build') openAuthorFlow()
      } else {
        const hint = { lane: r.lane, tool: r.tool || null, confidence: conf, rationale: r.rationale || null }
        setAgentBanner(null)
        if (r.lane === 'run' && !!r.tool && conf >= THRESHOLDS.RACE_MIN) {
          // RACE band: today's chip stays primary AND an agent turn starts
          // alongside. A failed agent start never degrades the chip.
          armDecision(r)
          try {
            await startAgentTurn(text, hint)
            setAgentMode('race')
          } catch (e) {
            setAgentBanner(agentBannerFor(e))
          }
        } else {
          // AGENT primary: low confidence, build/solve lane, or no match.
          try {
            await startAgentTurn(text, hint)
            setAgentMode('primary')
          } catch (e) {
            // Degraded fallback: EXACTLY today's Tier-1 rendering + calm banner.
            armDecision(r)
            if (r.lane === 'build') openAuthorFlow()
            setAgentBanner(agentBannerFor(e))
          }
        }
      }
      // main made onDispatch return the routed decision to its callers; the
      // agent tier above is additive, so the return contract is preserved.
      return r
    } catch (e) {
      // A failed routing call is a FAILED act — it rides the red strip above
      // the well (with Retry + its key), never a fake confidence-0 route card.
      setRouteErr(humanizeError(e))
    } finally {
      setRouting(false)
    }
  }, [prompt, routing, running, mock, tools, agentDisabled, startAgentTurn, armDecision])

  // Typing invalidates a shown route/failure — the decision must match the text.
  const onPromptChange = useCallback((v) => {
    setPrompt(v)
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    setRoute((r) => (r ? null : r))
    setRouteErr((e) => (e ? null : e))
  }, [])

  // Pick an alternative from a low-confidence / live-only route -> a user-picked
  // (high-confidence) run route for that capability.
  const onPickAlternative = useCallback((name) => {
    const prev = route
    armDecision({
      lane: 'run', tool: name, params: {}, confidence: 0.99,
      rationale: 'You picked this capability from the alternatives.',
      alternatives: (prev?.alternatives || []).filter((a) => a.tool !== name),
      stub: prev?.stub, stubReason: prev?.stubReason,
    })
  }, [armDecision, route])
  */

  // `options` carries the composer's per-call flags, including the
  // "Send anyway" authorisation (`allowSecretOnce`). It MUST be forwarded: the
  // override is a parameter on this one dispatch and nothing stores it, so a
  // dropped option means the click silently does nothing rather than silently
  // arming something. The `running` short-circuit above is exactly the
  // short-circuit that stranded round 2's latch; with a parameter it is safe.
  const onDispatch = useCallback((override, options) => {
    const text = (typeof override === 'string' ? override : prompt).trim()
    const name = text.startsWith('/') ? text.slice(1).split(new RegExp('\\s+'))[0] : null
    if (refuseProjectSolar(name)) return undefined
    if (running) return undefined
    return catalogActions.dispatch(override, options)
  }, [catalogActions, running, prompt, refuseProjectSolar])

  const onOpenAuthor = useCallback((options) => {
    if (catalogUiRef.current.openProjectSource?.(prompt, options)) return
    if (!authorPendingRef.current) setAuthorTargetTool(null)
    setAuthorOpen(true)
    setTimeout(() => authorSectionRef.current?.scrollIntoView({ block: 'nearest' }), 0)
  }, [prompt])

  const authorPlanHandoff = useAuthorPlanHandoff({
    available: planAvailable, planMode, enterPlanMode, setPrompt: onPromptChange, dispatch: onDispatch,
  })

  // --- M5 guided tour: canned prompts ride the REAL handlers ----------------
  // The tour types its beat into the real command bar, dispatches it through the
  // real nl-prompt router (onDispatch), and — for a read-only run beat — runs it
  // through the same guarded intent path. NOTHING here fabricates a result.
  // Write beats (the versioned delete) deliberately stop at the confirm card;
  // paid/destructive actions never auto-execute, tour or not.
  const onCannedPrompt = useCallback(async (text, step) => {
    if (!text) return
    // Cancellation token: Exit/Skip must stop the bar mid-character instead of
    // typing on after the tour is gone, and a rapid Back must supersede the
    // in-flight beat rather than interleave two typing loops.
    const seq = (cannedSeq.current += 1)
    setTourLanded(false)
    setTourEdit(null)
    // The version beat lands when a NEWER head is seated. The demo opens the
    // sample drawing with no version head (drawingState.head stays null until
    // the first write seats one), and a null baseline used to keep Next locked
    // forever after the delete committed. In mock the in-memory chain is the
    // version authority, and an unseeded chain starts at v1.
    const versionBaseHead = drawingState?.head ?? (mock
      ? (mockVersions.isSeeded() ? mockVersions.view('head').head : 1)
      : null)
    tourVersionStartRef.current = step?.action === 'version'
      ? { seq, drawingId: drawingState?.drawing_id ?? (mock ? mockVersions.DRAWING_ID : null), head: versionBaseHead }
      : null
    // self-type into the real bar so the audience sees the sentence being written
    runIntentStateRef.current = dismissRunIntent(runIntentStateRef.current)
    // A leftover route at a tour beat's start was superseded, not user-dismissed.
    dismissRoute({ outcome: 'invalidated' })
    for (let i = 1; i <= text.length; i += 1) {
      if (cannedSeq.current !== seq) return
      onPromptChange(text.slice(0, i))
      // eslint-disable-next-line no-await-in-loop
      await new Promise((res) => setTimeout(res, 22))
    }
    if (cannedSeq.current !== seq) return
    let r = null
    try {
      // The dispatch route arms the decision itself; the flag makes that arm
      // (the one that actually emits) say 'tour' instead of 'prompt'.
      tourDispatchRef.current = true
      try {
        r = await onDispatch(text)
      } finally {
        tourDispatchRef.current = false
      }
      if (cannedSeq.current !== seq) return
      if (step?.action === 'run') {
        const toolObj = tools.find((t) => t.name === r?.tool)
        const isWrite = (toolObj?.capabilities || []).includes('drawing.write')
        if (r?.lane !== 'run' || !toolObj || isWrite) throw new Error('The guided tour could not select a read-only tool for this step.')
        const armed = onRequestCatalogRun(toolObj, r.params || {}, 'Guided tour selection. Confirm before it runs.', 'tour')
        if (!armed?.runIntent) throw new Error('The guided tour could not prepare this run. Try the request again.')
        await onConfirmCatalogRun(armed.runIntent, toolObj, armed.runIntent.params)
      }
    } catch (e) {
      if (cannedSeq.current === seq) setRunErr(humanizeError(e))
    } finally {
      // AuthorPanel reports staging only after its card or failure is rendered.
      if (cannedSeq.current === seq && step?.action !== 'version' && !(step?.action === 'author' && r?.lane === 'build')) setTourLanded(true)
    }
  }, [dismissRoute, onDispatch, onPromptChange, onRequestCatalogRun, onConfirmCatalogRun, setRunErr, tools, drawingState, mock])

  const onTourStepChange = useCallback((index) => {
    tourStepRef.current = index
    const stepId = demoSteps[index]?.id
    if (stepId === 'author') onOpenAuthor()
    setTourStep(stepId)
    track('tour.step_reached', { step_id: stepId })
  }, [onOpenAuthor, demoSteps])

  const onTourExit = useCallback(() => {
    // Leaving the tour keeps you exactly where you are — in mock, on the same
    // drawing, with your last real result on screen.
    track('tour.exited', {
      at_step: demoSteps[Math.min(tourStepRef.current, demoSteps.length - 1)]?.id,
      completed: tourStepRef.current >= demoSteps.length - 1,
    })
    setTourStep(null)
    cannedSeq.current += 1   // kills any in-flight typing / dispatch
    setTourOn(false)
    setTourLanded(true)
  }, [demoSteps])

  // Click a terminal job in the rail -> open its DT2 provenance drawer (over
  // the rail — the center pane's current result stays untouched; "Show in
  // result pane" is the drawer's one quiet action).
  const onSelectJob = useCallback(async (job) => {
    if (!job || (job.status !== 'complete' && job.status !== 'failed')) return
    try {
      const rec = await getJob(job.job_id)
      const env = recordToEnvelope(rec)
      const rows = [
        `job ${job.job_id}`,
        `tool ${rec.tool || job.tool || 'not set'}`,
        `status ${rec.status}`,
        // On the mock path the engine's new_version.version is a hardcoded 2 —
        // the chain owns the real head, so read it there.
        `version ${env?.result?.new_version
          ? (mockVersions.isSeeded() ? mockVersions.list().head : env.result.new_version.version)
          : (env?.version ?? 'unknown')}`,
        `timing ${rec.elapsed_ms != null ? `${rec.elapsed_ms} ms` : (env?.timing_ms != null ? `${env.timing_ms} ms` : '·')}`,
        `cost ${env?.cost && env.cost.usd_est != null ? `$${Number(env.cost.usd_est).toFixed(4)}` : '·'}`,
        `Processing: ${(env?.degraded_mode || rec.degraded_mode) ? 'Local backup' : 'Normal'}`,
      ]
      // A mock envelope can carry a bare string error — don't render a blank row.
      if (env?.error) rows.push(`Error: ${humanizeError(env.error)}`)
      rows.push(...cadTimingRows(env))
      setDrawer({
        title: `${rec.tool || job.tool || 'Job'} details`,
        rows,
        action: {
          label: 'Show in result pane',
          onClick: () => {
            setSelectedTool({ name: rec.tool || job.tool })
            adoptEnvelope(env, { jobId: job.job_id, toolName: rec.tool || job.tool })
            setOverlayStale(false)
            setDrawer(null)
            setTimeout(() => resultBlockRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' }), 0)
          },
        },
        foot: 'Run details are read-only.',
      })
    } catch (e) {
      setRunErr(humanizeError(e))
    }
  }, [adoptEnvelope, setRunErr])

  // An authored host tool's Studio test run (leaf.host-run/v1, AuthoringCard "Test in Studio")
  // lands in the same result state as a catalog run, so the canvas overlay and result panel show it.
  const onHostTestResult = useCallback((env) => {
    if (!env || typeof env !== 'object' || Array.isArray(env)) return
    const toolName = typeof env.tool === 'string' && env.tool ? env.tool : 'tool'
    setSelectedTool({ name: toolName })
    adoptEnvelope(env, { toolName })
    setOverlayStale(false)
    viewResult()
  }, [adoptEnvelope, setOverlayStale, viewResult])

  // "Details" in the result receipt area -> the run's DT2 provenance drawer.
  const openRunDetails = useCallback(() => {
    if (!result) return
    const env = result
    const rows = [
      `job ${currentJobId || 'not set'}`,
      `tool ${env.tool || selectedTool?.name || 'not set'}`,
      // Mock path: the engine hardcodes new_version.version to 2; the chain
      // (seeded only in mock) owns the real head.
      `version ${env.result?.new_version
        ? (mockVersions.isSeeded() ? mockVersions.list().head : env.result.new_version.version)
        : (env.version ?? 'unknown')}`,
      `timing ${env.timing_ms != null ? `${env.timing_ms} ms` : '·'}`,
      `cost ${env.cost && env.cost.usd_est != null ? `$${Number(env.cost.usd_est).toFixed(4)}` : '·'}`,
      `Processing: ${env.degraded_mode ? 'Local backup' : 'Normal'}`,
    ]
    if (env.error) rows.push(`Error: ${humanizeError(env.error)}`)
    rows.push(...cadTimingRows(env))
    setDrawer({
      title: 'Run details',
      rows,
      action: currentJobId
        ? { label: 'Copy job id', copyText: String(currentJobId) }
        : null,
      foot: 'Run details are read-only.',
    })
  }, [result, currentJobId, selectedTool])

  // A failed Solar tool run reads as its refusal sentence in the result card;
  // the Details drawer also humanizes errors from the original result.
  const shownResult = useMemo(() => (ENV_CAD_EDIT ? solarRefusalEnvelope(result, selectedTool) : result),
    [result, selectedTool])

  // Header "Details" -> session identity/spend drawer (metadata demoted from
  // the permanent header chrome per the standard).
  const openSessionDetails = useCallback(() => {
    setDrawer({ urlKey: 'details', title: 'Session details' })
  }, [])
  const accountPanelsLocked = notYetAvailable('profile.account-panels', demoEnv) !== null
  const sessionDetails = useMemo(() => {
    if (drawer?.urlKey !== 'details') return drawer
    const rows = [
      `Account: ${org || 'Guest'}`,
      `Workspace: ${tenantLabel}`,
      `Plan: ${tierDisplay}`,
      mock ? 'Demo (sample data)' : healthError ? 'Service unreachable' : health ? 'Service connected' : 'Checking service...',
    ]
    return {
      title: 'Session details',
      account: !mock && !knownGuest && signedIn && !accountPanelsLocked
        ? <WorkspaceUsage usage={usage} checkedAt={usageAt} loading={usageLoading} refresh={loadUsage} />
        : null,
      // S24: the one DT2 drawer the URL may name (`drawer=details`).
      urlKey: 'details',
      rows,
      diagnostics: composeDiagnostics({
        buildHash: __BUILD_HASH__, mode: mock ? 'sample data' : 'live',
        servedSourceSha: mock ? null : (health?.source_sha ?? null),
        taskRevision: mock ? null : taskRevisionOf(health?.task_definition_arn),
        pathname: window.location.pathname, at: new Date().toISOString(),
        sessionState: mock ? 'demo' : (isSignedIn() ? 'signed in' : 'signed out'),
        editLock: mock ? null : {
          state: checkout.readFailed ? 'read failed' : lock.unknown ? 'checking' : heldByUs ? 'held by you' : otherHeldCheckout ? 'held by another editor' : 'free',
          ...checkout.failure,
        },
        failures: recentRequestFailures(), refusals: collectRefusals(document),
      }),
      // W2b: the controller owns sign-out, exactly as /try does. Its signOut
      // still calls auth.js logout(), and additionally tells the state machine
      // the refusal reason is `signed_out` — the ONE reason the bounded token
      // recovery refuses to re-open. Ending a session through raw logout() left
      // a deliberate sign-out indistinguishable from an expiry.
      action: mock ? null : isSignedIn()
        ? { label: 'Sign out', onClick: sessionActions.signOut }
        : { label: healthLoading || usageLoading ? 'Refreshing...' : 'Refresh', disabled: healthLoading || usageLoading,
          onClick: () => Promise.all([knownGuest ? null : loadUsage(), loadHealth()]) },
      foot: 'Your account and usage.',
    }
  }, [drawer, org, tenantLabel, tierDisplay, accountPanelsLocked, mock, usage, usageAt, loadUsage, loadHealth, sessionActions, health, healthError, healthLoading, usageLoading, checkout.readFailed, checkout.failure, lock.unknown, heldByUs, otherHeldCheckout, knownGuest, signedIn])

  // Esc while a live run is in flight: detach this session from the job (the
  // rail keeps tracking it; the close beacon flags it reap-able server-side).
  /* Legacy interrupt is disabled; useJobController owns it.
  const interruptRun = useCallback(() => {
    runSeqRef.current += 1
    if (!mock && currentJobId) closeJobBeacon(currentJobId)
    clearInflight(); setInflightPtr(null); setReattaching(false)
    setRunning(false); setRunStatus(null); setRunProgress(null); setRunElapsedMs(null)
    runningSinceRef.current = null
    refreshJobs()
  }, [mock, currentJobId, refreshJobs])
  */

  const onStopRun = useCallback(() => {
    const linkedTurn = currentJob?.job_id ? stopOwner.activeTurnForJob(currentJob.job_id) : null
    if (linkedTurn) {
      void stopOwner.stop(linkedTurn)
      return
    }
    track('run.interrupted', {
      ...(interruptSnapshotRef.current.tool ? { tool: interruptSnapshotRef.current.tool } : {}),
      ...(interruptSnapshotRef.current.elapsedMs != null
        ? { elapsed_ms: interruptSnapshotRef.current.elapsedMs } : {}),
    })
    onlineJobReattach.clear()
    interruptRun()
    const tool = selectedTool?.label || selectedTool?.name || 'the run'
    showToast(result != null
      ? { text: `Stopped waiting for the drawing to refresh after ${tool}.` }
      : { text: mock
        ? `Stopped waiting for ${tool}.`
        : currentJob?.job_id
          ? `Stopped following ${tool}. It keeps running; find it in Jobs.`
          : `Stopped waiting for ${tool} to be accepted. If the server accepts it, it will appear in Jobs.` })
  }, [interruptRun, onlineJobReattach.clear, selectedTool?.label, selectedTool?.name, currentJob?.job_id, result, mock, showToast])

  // R ladder (item D): every displayed R keycap must be live, and only the
  // HIGHEST-PRIORITY visible error responds — one keypress, one retry, never
  // two. ResultPanel owns R for run/result errors via its own window listener
  // (rung 1 — the global ladder stands down for it); the rungs below cover the
  // routing strip, the history takeover, the tools-catalog row, the families
  // row, and the post-write refresh row. Rows render their R keycap only when
  // they are the active rung (rTarget), so a shown cap is never inert.
  const anyFamilyOpen = useMemo(
    () => catalog.families.some((f) => openFamilies[f.family_id]),
    [catalog, openFamilies],
  )
  // Mirrors ResultPanel's own canRetryKey condition (its listener is authoritative).
  const resultOwnsR = !running && !requiresReconciliation(runErr) && !requiresReconciliation(result?.error) && (!!runErr ||
    !!(result && result.error && !result.entitlement_required && result.error.retryable))
  const rTarget = useMemo(() => {
    if (running) return null
    if (resultOwnsR) return 'result' // ResultPanel's listener handles it
    if (routeErr) return 'route'
    if (historyOpen && historyErr && !historyLoading) return 'history'
    if (toolsErr && (catalogErr ? toolsOpen : anyFamilyOpen)) return 'tools'
    if (catalogErr && !(!mock && authRequired)) return 'catalog'
    if (refreshFail) return 'refresh'
    return null
  }, [running, resultOwnsR, routeErr, historyOpen, historyErr, historyLoading,
      toolsErr, catalogErr, toolsOpen, anyFamilyOpen, mock, authRequired, refreshFail])

  // Click-to-fall-through (operator rule): a click anywhere on the surface that
  // doesn't otherwise take an action activates the prompt bar. Real
  // interactions (buttons, links, fields, the viewer canvas — a click there
  // selects an entity) and popover/drawer interiors keep their clicks, and an
  // in-flight text selection is never stolen from.
  useEffect(() => {
    const onClick = (e) => {
      const t = e.target
      if (shouldSkipPromptFocus(t)) return
      const sel = window.getSelection && window.getSelection()
      if (sel && sel.toString()) return
      barInputRef.current?.focus()
    }
    window.addEventListener('click', onClick)
    return () => window.removeEventListener('click', onClick)
  }, [])

  const toggleLayer = useCallback((layer) => {
    setVisibleLayers((v) => ({
      ...v,
      [layer]: (projectMode ? withHiddenLayerDefaults(v, projectHiddenLayers)?.[layer] : v?.[layer]) === false,
    }))
  }, [projectMode, setVisibleLayers, projectHiddenLayers])

  const canEditLayers = ENV_CAD_EDIT && !writeLocked && canRunWrite
  const [lockedLayers, setLockedLayers] = useState({})
  const layerDrawingScope = projectMode ? projectDrawingScopeKey : (activeIntake?.documentId || consoleDrawingKey)
  useEffect(() => { setLockedLayers({}) }, [layerDrawingScope])
  const shownLockedLayers = useMemo(() => {
    const defaults = Array.isArray(drawingIntake?.locked_layers) ? drawingIntake.locked_layers : []
    if (defaults.length === 0) return lockedLayers
    const out = { ...lockedLayers }
    for (const name of defaults) {
      if (typeof name === 'string' && !Object.prototype.hasOwnProperty.call(out, name)) out[name] = true
    }
    return out
  }, [lockedLayers, drawingIntake?.locked_layers])
  const toggleLayerLock = useCallback((layer) => {
    if (!canEditLayers) return
    setLockedLayers((prev) => {
      const defaultLocked = Array.isArray(drawingIntake?.locked_layers) && drawingIntake.locked_layers.includes(layer)
      const wasLocked = Object.prototype.hasOwnProperty.call(prev, layer) ? !!prev[layer] : defaultLocked
      return { ...prev, [layer]: !wasLocked }
    })
  }, [canEditLayers, drawingIntake?.locked_layers])
  const handleOnlyLayer = useCallback((layer, undo) => {
    showToast({ text: `Showing only ${layer}`, action: { label: 'Undo', undo: true, onClick: undo } })
  }, [showToast])

  const applyVersion = useCallback(() => {
    seatDrawingVersion({ intake: editFixtureV2 }, { source: 'fixture' })
  }, [seatDrawingVersion])

  // The last run's overlay only describes the version it produced; once the user
  // undoes/redoes to a different version, suppress it so the viewer never shows a
  // stale "deleted" marker over restored geometry (the result receipt still shows).
  const resultDrawingMismatch = !!(typeof result?.origin?.drawingKey === 'string' && result.origin.drawingKey.length > 0 && resultDrawingKey && result.origin.drawingKey !== resultDrawingKey)
  const overlay = (result && !overlayStale) ? (resultDrawingMismatch && result.overlay
    ? { ...result.overlay, highlight_handles: [] } : (result.overlay || null)) : null
  const applied = versionIntake != null

  // Pending-edit ghost (live, §11 nicety): when an open write tool + a picked
  // handle line up, preview the deletion before Run.
  const writeGhost = useMemo(() => {
    if (mock || !selectedHandle) return null
    const caps = openTool?.capabilities || []
    return caps.includes('drawing.write') ? { removed: [selectedHandle] } : null
  }, [mock, selectedHandle, openTool])

  const degraded = !!result?.degraded_mode || demoDegraded

  // A run rejected by the hard SPEND cap (§ broker 402) -> calm amber quota card,
  // not a red failure. The backend's message is authoritative. The coarse DAILY
  // run-count limit (429) shares the quota_exceeded code but carries a distinct
  // `quota_kind` — it renders its OWN card below, so exclude it here.
  const quotaError = (result && !result.ok && result.error &&
    result.error.error_code === 'quota_exceeded' && result.quota_kind !== 'daily_runs')
    ? result.error : null

  // A run rejected by the coarse per-tenant DAILY run limit (HTTP 429) -> calm
  // amber "daily limit reached" card (distinct from the spend cap). Nothing ran.
  const runQuotaError = (result && !result.ok && result.quota_kind === 'daily_runs')
    ? result : null

  // NT2 self-clearing: an ongoing quota condition derives from LIVE usage, not
  // the envelope that first raised it. While one shows, re-poll GET /api/usage
  // every 60s; the banner clears itself only when a poll STRICTLY FRESHER than
  // the condition shows headroom again (cap raised / day rolled). It is never
  // user-dismissed, and a stale pre-error poll can never suppress first paint
  // (suppression requires quotaAt > 0 AND usageAt > quotaAt).
  const [quotaAt, setQuotaAt] = useState(0)
  useEffect(() => {
    setQuotaAt(quotaError || runQuotaError ? Date.now() : 0)
  }, [quotaError, runQuotaError])
  useEffect(() => {
    if (mock || knownGuest || (!quotaError && !runQuotaError)) return undefined
    loadUsage()
    const id = setInterval(loadUsage, 60_000)
    return () => clearInterval(id)
  }, [mock, knownGuest, quotaError, runQuotaError, loadUsage])
  const freshUsage = quotaAt > 0 && usageAt > quotaAt ? usage : null
  const spendCapCleared = !!(quotaError && freshUsage?.cap?.enabled &&
    typeof freshUsage.cap.remaining === 'number' && freshUsage.cap.remaining > 0)
  const dailyRunsCleared = !!(runQuotaError && freshUsage?.today &&
    Number.isFinite(Number(runQuotaError.limit)) &&
    Number(freshUsage.today.runs || 0) < Number(runQuotaError.limit))
  const quotaShown = quotaError && !spendCapCleared ? quotaError : null
  const runQuotaShown = runQuotaError && !dailyRunsCleared ? runQuotaError : null

  // A run rejected by a plan boundary (HTTP 403 entitlement_required) -> calm
  // amber plan notice, also not a red failure. Nothing ran / was billed.
  const entitlementError = (result && result.entitlement_required) ? result : null

  // NR: the active ongoing conditions, docked at the result pane. Two or more
  // collapse to ONE line with a count instead of stacking banners.
  // live, no session -> calm gate, hush the 401 red. A 401 on a SIGNED-IN
  // session of an auth-unconfigured build is different: the token was rejected
  // and there is no way to re-auth, so it is a real failure — fall through to
  // the pane-fail surface (Retry + Back to the demo), never the inert overlay
  // (round-2 review F1: that state was an unrecoverable blank).
  // W2b: the same expression, now a named contract over the shared
  // controller's `required` status (consoleGate.js proves its truth table).
  // Every console surface below (the gate, the hushed 401 red, the viewer
  // overlay, the product-surface enablement) reads THIS, so there is one
  // derivation and one state machine behind it. `isSignedIn` is handed in as a
  // function so the storage read keeps its short circuit.
  const signedOut = consoleSignedOut({ mock, authRequired, authConfigured, isSignedIn })
  const aiEnabled = ENV_STUDIO_CONCEPT_C && signedIn && !signedOut && !knownGuest && !mock
    && session.status === 'active' && aiIdentity?.scope === sessionProofScope && aiIdentity.org === org
  const ai = useStudioAi(aiEnabled ? aiIdentity : null, agentSessionId, takeOpenRouterCallback)
  // A signed-out visitor's catalog read can only 401; SignedOutGate already tells them to sign in.
  const visibleCatalogErr = signedOut ? null : catalogErr
  // Take-3 film cleanup: which account chips the CAD drawing header keeps (see headerChromeFor).
  // The authoring demo profile takes the account panels (Claude accounts, Costs,
  // session Details) and Add-ons away; both null outside the profile.
  const addonsLocked = notYetAvailable('profile.addons', demoEnv) !== null
  const headerChrome = headerChromeFor({ studioGround, surface: activeSurface, grant, signedOut, grantLoading, grantErr, profileLocked: accountPanelsLocked })
  // The authoring demo profile's first screen (studioAvailability.js
  // PROFILE_HIDDEN_CHROME): pieces it leaves out, all false outside the profile.
  const profileWelcome = profileHidesChrome('signed-out.welcome', demoEnv)
  const emptySidebarHidden = profileHidesChrome('empty.sidebar', demoEnv)
  const emptyDrawingHidden = profileHidesChrome('empty.drawing', demoEnv)

  // Product-surface navigation (Browser / CAD / Solar CAD / iOS). 'cad' is the
  // module default, so the drawing workspace renders exactly as before unless
  // the user picks another tab (or arrives with ?surface=). The tabs, frame,
  // IosSurface, and EditSurface existed fully built and tested but were never
  // mounted (2026-08-30 finding); this is the mount, not new surface behavior.
  const projectLayout = useProjectWorkspaceLayout({ mock, projectId: openProjectId, surface: activeSurface })
  const drawingViewport = useDrawingViewport(studioGround && groundShowsDrawing(activeSurface) ? studioGround : null, surfaceSlots.chrome.shell === 'cockpit' ? ENVIRONMENT_OCCLUDERS : STUDIO_DRAWING_OCCLUDERS)
  drawingViewportRef.current = drawingViewport
  const onSelectSurface = useCallback((id) => {
    returnToDrawing()
    request(id)
  }, [returnToDrawing, request])
  // W4c-V1: the nav rail's spine posture on drafting surfaces under the
  // studio. REMEMBERED under fork F-studio-rollback-storage (S20), which
  // overrides the W4c rollback contract's no-new-storage-keys rule for this
  // ONE key (lib/navExpandedPreference.js, every access in try/catch). The
  // same fork (S24) admits exactly four allow-listed URL keys
  // (lib/urlState.js): the open drawer rides `drawer`, seated both ways
  // below, so a reload reopens it and Back closes it. No
  // stored value keeps the default COLLAPSED on CAD/Solar — the drafting
  // ribbon carries the tool set there and an expanded catalog beside it is
  // exactly the duplication ACCEPTANCE deferred the ribbon to avoid.
  const [studioDrawer, setStudioDrawer] = useState('none')
  const [navExpanded, setNavExpandedState] = useState(() => readNavExpanded())
  useEffect(() => subscribePreferences('navExpanded', () => setNavExpandedState(readNavExpanded())), [])
  const setNavExpanded = useCallback((open) => {
    setNavExpandedState(open)
    writeNavExpanded(!!open)
    setStudioDrawer((current) => open ? 'nav' : current === 'nav' ? 'none' : current)
  }, [])
  // S20: the header's drawing line waits out the loading grace before it says
  // anything, then shows a hollow dot and "Loading drawing" (A8 timing). Only
  // a pending load counts: no selection, an absent or a failed drawing never
  // claims to be loading.
  const drawingLoading = !shown && drawingLoad.state === 'pending'
  const drawingLoadPhase = useLoadingPhase(drawingLoading)
  const drawingLoadShown = drawingLoading && (drawingLoadPhase === 'shown' || drawingLoadPhase === 'long')
  // W4c-C: the DXF import surface is a floating cockpit pane on drafting
  // surfaces (it was a full-width page block across the drawing); the ribbon
  // opens it.
  const [importOpen, setImportOpen] = useState(false)
  // W4d Slice D: the job monitor's posture on drafting surfaces (spine by
  // default; in-memory only, like the nav posture).
  const [jobRailExpanded, setJobRailExpandedState] = useState(false)
  const setJobRailExpanded = useCallback((open) => {
    setJobRailExpandedState(open)
    setStudioDrawer((current) => open ? 'jobs' : current === 'jobs' ? 'none' : current)
  }, [])
  const toggleStudioDrawer = useCallback((name) => {
    const next = STUDIO_DRAWERS.includes(name) ? name : 'none'
    setStudioDrawer((current) => current === next ? 'none' : next)
    if (next === 'nav') setNavExpandedState(true)
    if (next === 'jobs') setJobRailExpandedState(true)
    if (next === 'plan') {
      const details = document.querySelector('.app[data-studio-shell="cockpit"] .studio-profile-info details')
      if (details) details.open = true
    }
  }, [])
  // S24 (A14): the URL keeps the open drawer, the opened tool, the operator's
  // own selection and the camera view (lib/urlState.js owns the four keys and
  // preserves every boot flag, Auth0 key and the hash byte for byte). Opening
  // a drawer or a tool pushes, so Back closes it; a close, a selection and a
  // camera move replace. A reload restores each one once its data is ready.
  const studioDrawerRef = useRef(studioDrawer)
  studioDrawerRef.current = studioDrawer
  const detailsDrawerRef = useRef(drawer)
  detailsDrawerRef.current = drawer
  const restoreUrlDrawer = useCallback((name) => {
    if (name === 'details') { openSessionDetails(); return true }
    if (detailsDrawerRef.current?.urlKey === 'details') setDrawer(null)
    const current = studioDrawerRef.current
    if (name == null) {
      if (current === 'nav') setNavExpanded(false)
      else if (current === 'jobs') setJobRailExpanded(false)
      else setStudioDrawer('none')
      return true
    }
    if (!STUDIO_DRAWERS.includes(name) || name === 'none') return false
    if (name === 'nav') setNavExpanded(true)
    else if (name === 'jobs') setJobRailExpanded(true)
    else if (current !== name) toggleStudioDrawer(name)
    return true
  }, [openSessionDetails, setNavExpanded, setJobRailExpanded, toggleStudioDrawer])
  useViewParamSeat('drawer', {
    value: drawer?.urlKey === 'details' ? 'details' : studioDrawer === 'none' ? null : studioDrawer,
    onRestore: restoreUrlDrawer,
    // Closing Details back onto an open studio drawer is a close, not a commit.
    mode: (previous, next) => (previous === 'details' ? 'replace' : pushOnOpen(previous, next)),
  })
  useViewParamSeat('tool', {
    value: openTool?.name ?? null,
    ready: Array.isArray(tools) && tools.length > 0,
    onRestore: (name) => {
      if (name == null) { setOpenTool(null); return true }
      const found = tools.find((tool) => tool?.name === name)
      if (!found) return false
      setOpenTool(found)
      return true
    },
    mode: pushOnOpen,
  })
  useViewParamSeat('sel', {
    value: selectedHandle == null ? null : String(selectedHandle),
    ready: drawingIntake != null,
    onRestore: (handle) => {
      if (handle != null && !selectEntity(drawingIntake, handle)) return false
      setSelectedHandle(handle ?? null)
      return true
    },
    mode: 'replace',
  })
  useCameraViewParam(viewerRef, { ready: drawingIntake != null })
  const selectDrawingEntity = useCallback((handle, gesture) => {
    if (annotationPins.placingPoint) return
    if (workspaceCardRef.current?.dataset.cockpitMeasuring === '1') return
    if (!projectMode && workspaceCardRef.current?.dataset.cockpitPicking === '1') return
    if (!projectMode && canvasPickRef.current?.(handle, { additive: !!gesture?.additive })) return
    if (projectMode && !gesture?.additive) viewerRef.current?.setHighlight?.([], { nativeHandles: true })
    setSelectedHandle(handle)
  }, [annotationPins.placingPoint, projectMode])
  const selectedHandleRef = useRef(selectedHandle)
  selectedHandleRef.current = selectedHandle
  const urlObjectHandle = useViewParam('object')
  const missingObjectAnnouncedRef = useRef(new Set())
  const framedObjectLinksRef = useRef(new Set())
  const landedObjectRef = useRef(null)
  const objectLinkScopeKey = projectMode
    ? projectDrawing.drawingKey || projectDrawingScopeKey || null
    : drawingLoad.drawingId ? consoleDrawingKey : null
  const objectLinkReady = useMemo(() => {
    if (!urlObjectHandle || !drawingIntake || !objectLinkScopeKey) return false
    const link = parseObjectLink(typeof window === 'undefined' ? '' : window.location.search)
    if (!mock && link.projectId) {
      if (openProjectId !== link.projectId || projectDrawing.mode !== 'ready') return false
      if (link.drawingId) {
        const currentDrawingId = projectSelectedDrawingVersion?.drawing_id || projectSolar.scope.binding?.drawing_id || ''
        const targetVersion = queryDrawingVersionId({ workspace, openProjectId, drawingId: link.drawingId })
        if (targetVersion != null && currentDrawingId.toLowerCase() !== link.drawingId.toLowerCase()) return false
      }
      return true
    }
    if (projectMode) return projectDrawing.mode === 'ready'
    if (!mock && link.drawingId) {
      const loadedId = drawingState?.drawing_id || drawingLoad.drawingId || ''
      if (drawingLoad.state === 'pending') return false
      if (loadedId && loadedId.toLowerCase() !== link.drawingId.toLowerCase()
        && loadedId.toLowerCase() !== (REQUESTED_DRAWING_ID || '').toLowerCase()) {
        return false
      }
    }
    return true
  }, [
    urlObjectHandle, drawingIntake, objectLinkScopeKey, mock, openProjectId, projectMode,
    projectDrawing.mode, projectSelectedDrawingVersion, projectSolar.scope.binding,
    workspace, drawingState, drawingLoad.drawingId, drawingLoad.state, REQUESTED_DRAWING_ID,
  ])
  useEffect(() => {
    if (!objectLinkReady || !urlObjectHandle || !drawingIntake || !objectLinkScopeKey) return undefined
    const attemptKey = `${objectLinkScopeKey}|${urlObjectHandle}`
    const resolved = resolveObjectInDrawing(drawingIntake, consoleObjectIndex, urlObjectHandle)
    if (!resolved) {
      landedObjectRef.current = null
      if (!missingObjectAnnouncedRef.current.has(attemptKey)) {
        missingObjectAnnouncedRef.current.add(attemptKey)
        showToast({ text: MISSING_OBJECT_MESSAGE })
        writeViewParams({ object: null }, { mode: 'replace' })
      }
      return undefined
    }
    if (framedObjectLinksRef.current.has(attemptKey)) return undefined
    landedObjectRef.current = { scopeKey: objectLinkScopeKey, handle: resolved.handle, confirmed: selectedHandleRef.current === resolved.handle }
    if (selectedHandleRef.current !== resolved.handle) {
      selectDrawingEntity(resolved.handle)
    }
    if (!resolved.bounds || readViewParam('cam') != null) {
      framedObjectLinksRef.current.add(attemptKey)
      return undefined
    }
    let cancelled = false
    let frameId = 0
    let tries = 0
    const tryFrame = () => {
      if (cancelled) return
      const viewer = viewerRef.current
      if (viewer && typeof viewer.frame === 'function') {
        const scene = typeof viewer.getDrawingScene === 'function' ? viewer.getDrawingScene() : { ready: true }
        if (scene?.ready && (!scene.intake || scene.intake === drawingIntake)) {
          if (viewer.frame(resolved.bounds)) {
            framedObjectLinksRef.current.add(attemptKey)
            return
          }
        }
      }
      tries += 1
      if (tries < 600 && typeof requestAnimationFrame === 'function') {
        frameId = requestAnimationFrame(tryFrame)
      }
    }
    tryFrame()
    return () => {
      cancelled = true
      if (frameId && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(frameId)
    }
  }, [objectLinkReady, urlObjectHandle, drawingIntake, objectLinkScopeKey, consoleObjectIndex, selectDrawingEntity, showToast])
  useEffect(() => {
    const landed = landedObjectRef.current
    if (!landed || !urlObjectHandle || landed.scopeKey !== objectLinkScopeKey) return
    if (selectedHandle === landed.handle) {
      landed.confirmed = true
      return
    }
    if (landed.confirmed) {
      landedObjectRef.current = null
      writeViewParams({ object: null }, { mode: 'replace' })
    }
  }, [selectedHandle, urlObjectHandle, objectLinkScopeKey])
  const currentLinkDrawingId = projectMode
    ? (projectSelectedDrawingVersion?.drawing_id || projectSolar.scope.binding?.drawing_id || null)
    : (drawingState?.drawing_id || REQUESTED_DRAWING_ID || null)
  const buildCurrentShareUrl = useCallback(({ includeLivePose = true, objectHandle = selectedHandle } = {}) => {
    const cam = includeLivePose
      ? (formatCamParam(viewerRef.current?.getPose?.()) || readViewParam('cam'))
      : readViewParam('cam')
    return formatObjectLink({
      href: typeof window !== 'undefined' ? window.location.href : 'http://localhost/app',
      projectId: openProjectId || null,
      drawingId: currentLinkDrawingId,
      objectHandle: objectHandle || null,
      cam,
      surface: activeSurface,
    })
  }, [openProjectId, currentLinkDrawingId, selectedHandle, activeSurface])
  const copyObjectLink = useCallback(async (handleOverride) => {
    const targetHandle = handleOverride !== undefined ? handleOverride : selectedHandle
    const url = buildCurrentShareUrl({ includeLivePose: false, objectHandle: targetHandle })
    const copied = await copyTextToClipboard(url)
    showToast({ text: copied ? 'Object link copied.' : 'Could not copy link.' })
    return copied
  }, [buildCurrentShareUrl, selectedHandle, showToast])
  // Slice 11a: the builds poll (GET /api/builds, validated records from
  // every lane). Mock mode makes no request; the rail hosts one
  // BuildQueueCard per record and the toolbar badge counts the open ones.
  const buildQueue = useBuildQueue({ mock: mock || knownGuest, scopeKey: `${orgId || ''}:${openProjectId || ''}` })
  const stoppedJobIds = useStoppedJobIds()
  const stoppedBuildIds = useStoppedBuildIds()
  const buildsFeed = useMemo(
    () => reconcileBuildsFeed({
      jobs,
      currentJob,
      builds: buildQueue.builds,
      authorStages: [authorStage],
      stoppedJobIds,
      stoppedBuildIds,
    }),
    [jobs, currentJob, buildQueue.builds, authorStage, stoppedJobIds, stoppedBuildIds],
  )
  const onTurnStopped = useCallback(({ stoppedJobIds: ids } = {}) => {
    if (!ids?.length) return
    if (currentJobId && ids.includes(currentJobId)) interruptRun()
    else refreshJobs()
    buildQueue.resume()
  }, [buildQueue.resume, currentJobId, interruptRun, refreshJobs])
  // W4e: the ribbon shows ONE tab's panels at a time (the reference's
  // Draw / Insert / Annotate / View / Manage); the top band switches it.
  // Slice 2: the opening tab is the contract's declared home tab, not a
  // literal. This is console-GLOBAL state (one ribbon, switched by the top
  // band), so a surface that declares no home tab because its ribbon never
  // mounts (toolbar.home null on browser/ios) falls back to the default
  // surface's home. That fallback is what makes this equal to today's
  // useState('draw') on all four ids, and it is what keeps the ribbon from
  // mounting with no tab selected after a browser -> cad switch.
  // Reads the STATIC contract, not useSurfaceContract: a useState lazy
  // initializer runs exactly once at mount, before hooks can be called
  // inside it, and before the overlay fetch (slice 7b) could possibly have
  // settled — so an overlay's toolbar.home override was never reachable here
  // even if this read the hook's result instead.
  const [ribbonTab, setRibbonTab] = useState(() => (
    surfaceContract(activeSurface).toolbar.home
    ?? surfaceContract(DEFAULT_PRODUCT_SURFACE).toolbar.home
  ))
  // W4e round 3: the properties pane closes from its own title row and the
  // View tab's Properties tool reopens it; while closed the canvas takes the
  // column (cockpit.css keys off the pane's absence, never a root attribute).
  const [paneOpen, setPaneOpen] = useState(true)
  const cadBusy = projectMode ? projectSolar.checkout?.pending : checkout.busy
  const currentCadDocument = useRef(null)
  useLayoutEffect(() => {
    if (!reviewFirst) return
    currentCadDocument.current = cadDocument
    return () => { currentCadDocument.current = null }
  }, [reviewFirst, cadDocument])
  const changeCadMode = async () => {
    if (coarsePhone || cadBusy || (projectMode && (!projectSolar.ready || !projectSolar.isCurrent()))) return
    const current = () => currentCadDocument.current === cadDocument
    try {
      if (cadReview && !ownsDrawing) {
        if (projectMode) {
          await projectSolar.projectClient.acquireCheckout()
          if (!projectSolar.isCurrent() || !projectSolar.projectClient.getSnapshot().ownsCheckout) return
        } else if (!(await checkout.actions.take())?.acquired) {
          if (current()) showToast({ text: 'Could not take the edit lock. Try again.' })
          return
        }
      } else if (!cadReview && !mock) {
        if (projectMode) {
          await projectSolar.projectClient.releaseCheckout()
          if (projectSolar.projectClient.getSnapshot().ownsCheckout) throw new Error()
        } else if (await checkout.actions.release() === null) throw new Error()
      }
      if (!current()) return
      setEditingDocument(cadReview ? cadDocument : null)
      if (cadReview) setPaneOpen(true)
      return true
    } catch {
      if (current()) showToast({ text: 'Could not update the edit lock. Try again.' })
    }
  }
  const closeCadView = async (event) => {
    const currentTarget = event.currentTarget
    if (cadBusy || (!cadReview && !(await changeCadMode()))) return
    onOpenStart({ currentTarget })
  }
  // <=1023px the shell stacks into one column (styles.css) — a 44px spine
  // there is a full-width sliver, so the posture neutralizes to expanded.
  const [wideViewport, setWideViewport] = useState(() => {
    try { return window.matchMedia('(min-width: 1024px)').matches } catch { return true }
  })
  const [drawerViewport, setDrawerViewport] = useState(() => {
    try { return window.matchMedia(DRAWER_FRAME_QUERY).matches } catch { return false }
  })
  useEffect(() => {
    let mq
    try { mq = window.matchMedia(DRAWER_FRAME_QUERY) } catch { return undefined }
    const sync = () => setDrawerViewport(mq.matches)
    mq.addEventListener?.('change', sync)
    return () => mq.removeEventListener?.('change', sync)
  }, [])
  useEffect(() => {
    let mq
    try { mq = window.matchMedia('(min-width: 1024px)') } catch { return undefined }
    const sync = () => setWideViewport(mq.matches)
    mq.addEventListener?.('change', sync)
    return () => mq.removeEventListener?.('change', sync)
  }, [])
  // THE SURFACE CONTRACT (standardization slice 2, docs/convergence/
  // SURFACE-CONTRACT.md). Every chrome gate below this line reads a declared
  // slot instead of comparing activeSurface to a string literal, so what the
  // shell renders is the manifest, not a set of inline opinions that can drift
  // apart. `activeSurface` is ALWAYS one of the four declared ids
  // (productSurfaceFromSearch normalizes at :2201, and the tabs only ever emit
  // a declared id), so surfaceContract's fail-closed normalization is a
  // backstop here, never the live path. Identity-stable per id: the record is
  // a frozen literal, so `surfaceSlots` is a safe useMemo dependency.
  // Behaviour is IDENTICAL: src/site/surfaceGates.test.js pins each derived
  // value equal to the literal predicate it replaced, on all four ids.
  // Slice 7b: reads the tenant's surface-config overlay through the hook
  // instead of the bare contract; byte-identical to `surfaceContract(id)`
  // for a tenant with no overlay (useSurfaceContract's own contract).
  const standaloneMounted = !!studioGround && surfaceSlots.ground === 'board' && !mock && !openProjectId
  const standaloneToken = useMemo(() => standaloneMounted ? {} : null, [standaloneMounted, studioGround])
  const standaloneSelection = useMemo(() => ({}), [REQUESTED_DRAWING_ID, DRAWING_SOURCE])
  const standaloneContextRef = useRef(null)
  standaloneContextRef.current = { token: standaloneToken, pane: projectPane, selection: standaloneSelection }
  const standaloneAliveRef = useRef(true)
  const [standalonePolicy, setStandalonePolicy] = useState(null)
  const getStandaloneContext = useCallback(() => standaloneContextRef.current, [])
  const publishStandalonePolicy = useCallback((token, ready) => {
    if (!standaloneAliveRef.current || token !== standaloneContextRef.current.token || !token) return
    setStandalonePolicy({ token, ready })
  }, [])
  const onStandaloneReady = useCallback((result, attempt) => {
    if (standaloneAliveRef.current) promoteStandaloneUpload(result, attempt, standaloneContextRef.current, setFromUpload)
  }, [setFromUpload])
  useLayoutEffect(() => {
    standaloneAliveRef.current = true
    return () => { standaloneAliveRef.current = false }
  }, [])
  // Guest-upload policy fails closed for every standalone caller, including signed-in accounts.
  const standalonePolicyReady = standaloneToken !== null && standalonePolicy?.token === standaloneToken && standalonePolicy.ready === true
  useEffect(() => {
    if (projectMode) {
      catalogController.setContext({
        solarBinding: projectSolar.ready ? projectSolar.scope.binding : null,
        authorityKey: projectSolar.ready ? projectSolar.scope.authorityKey : null,
        projectIntents: PROJECT_SOLAR_INTENTS,
        catalogDiscovery,
        drawingId: null, drawing_id: null, drawingVersion: null, drawing_version: null,
      })
      return
    }
    // Leaving a project restores standalone scope in one write, so the controller never loads the
    // previous drawing's catalog between clearing the binding and naming the new drawing.
    catalogController.setContext({
      solarBinding: undefined,
      authorityKey: undefined,
      catalogDiscovery: null,
      projectIntents: undefined,
      ...(ENV_SOLAR_SETTINGS_FORM ? solarSettingsScope({ enabled: ENV_SOLAR_SETTINGS_FORM, mock, profile: surfaceSlots.toolbar.profile, context: catalogRunContext }) : {}),
    })
  }, [catalogController, projectMode, catalogDiscovery, projectSolar.ready, projectSolar.scope.binding, projectSolar.scope.authorityKey, mock, surfaceSlots.toolbar.profile, catalogRunContext?.drawingId, catalogRunContext?.drawingVersion, catalogRunContext?.projectId])
  // Guided Solar step rail: record the drawing the effect above just handed the catalog controller, so the
  // rail knows which drawing its families belong to and never files one drawing's readiness under another.
  useEffect(() => {
    if (projectMode) {
      setSolarFlowFamiliesDrawingId(null)
      return
    }
    if (!ENV_SOLAR_FLOW_RAIL) return
    const scope = solarSettingsScope({ enabled: ENV_SOLAR_SETTINGS_FORM, mock, profile: surfaceSlots.toolbar.profile, context: catalogRunContext })
    setSolarFlowFamiliesDrawingId(scope.drawingId ?? null)
  }, [projectMode, mock, surfaceSlots.toolbar.profile, catalogRunContext?.drawingId, catalogRunContext?.drawingVersion, catalogRunContext?.projectId])
  const boardVisible = !!studioGround && (startOpen || surfaceSlots.ground === 'board')
  const [browserPanel, setBrowserPanel] = useState('none')
  const [displayPrefsOpen, setDisplayPrefsOpen] = useState(false)
  const [cadViewMode, setCadViewMode] = useState('2d')
  const [pendingViewRecordTarget, setPendingViewRecordTarget] = useState(null)
  const pendingViewRecordCameraRef = useRef(null)

  useEffect(() => {
    if (!ENV_STUDIO_CONCEPT_C) return undefined
    const sync = () => applyStudioTheme(readStudioTheme())
    sync()
    return subscribePreferences('studioTheme', sync)
  }, [])

  // One-use Lite-to-Full view-record handoff (#4566): redeem once, open the exact
  // project/drawing/view strictly in read-only Review mode (never acquire checkout).
  useEffect(() => {
    if (mock || knownGuest || signedOut || !signedIn || session.status !== 'active') return undefined
    const token = peekPendingViewRecordToken()
    if (!token) return undefined
    let active = true
    redeemViewRecordOnce(token).then((res) => {
      if (!active) return
      if (res.ok) {
        clearPendingViewRecordToken()
        const { record } = res
        setEditingDocument(null)
        setActiveSurface('cad')
        setStartOpen(false)
        setProjectPane(null)
        setBrowserPanel('none')
        setCadViewMode(record.view.mode)
        pendingViewRecordCameraRef.current = viewRecordCameraPose(record.view.camera)
        setPendingViewRecordTarget(record)
        void onOpenProject(record.projectId, null, { reason: 'route' })
        showToast({ text: 'Opened in Review mode. Choose Edit drawing when you are ready to make changes.' })
        return
      }
      if (res.status === 404 || res.status === 410 || res.reason === 'invalid' || res.reason === 'invalid_payload') {
        clearPendingViewRecordToken()
        showToast({ text: 'This handoff link has expired or was already used. Open your project from Projects.' })
      } else if (res.status !== 401) {
        clearPendingViewRecordToken()
        showToast({ text: 'Could not open that view link right now. Open your project from Projects.' })
      }
    }).catch(() => {
      if (!active) return
      clearPendingViewRecordToken()
    })
    return () => { active = false }
  }, [mock, knownGuest, signedOut, signedIn, session.status, session.tokenRevision, onOpenProject, showToast])

  useEffect(() => {
    const target = pendingViewRecordTarget
    if (!target || mock || openProjectId !== target.projectId || !workspace) return
    const wsProjectId = workspace.project?.project_id ?? workspace.project?.id ?? null
    if (wsProjectId !== target.projectId) return
    const versions = Array.isArray(workspace.drawing_versions) ? workspace.drawing_versions : []
    const exactVersion = target.versionId
      && versions.some((row) => row.deleted_at == null && row.version_id === target.versionId)
      ? target.versionId
      : null
    const resolvedVersionId = exactVersion
      || (target.drawingId ? queryDrawingVersionId({ workspace, openProjectId: target.projectId, drawingId: target.drawingId }) : null)
    setEditingDocument(null)
    if (resolvedVersionId && resolvedVersionId !== canonicalVersionId) {
      selectCanonicalVersion(resolvedVersionId)
    }
    const resolvedDrawingId = target.drawingId
      || versions.find((row) => row.version_id === resolvedVersionId)?.drawing_id
      || null
    writeRoute({ projectId: target.projectId, drawingId: resolvedDrawingId, view: 'cad' }, { mode: 'replace' })
    setPendingViewRecordTarget(null)
  }, [pendingViewRecordTarget, mock, openProjectId, workspace, canonicalVersionId, selectCanonicalVersion])

  useEffect(() => {
    const pose = pendingViewRecordCameraRef.current
    if (!pose || !projectMode || projectDrawing.mode !== 'ready') return
    const viewer = viewerRef.current
    if (!viewer?.setView) return
    if (viewer.setView(pose)) {
      pendingViewRecordCameraRef.current = null
    }
  }, [projectMode, projectDrawing.mode, projectDrawing.drawingKey, drawingViewerRevision])
  // One key per seated adoption (the adopted version id), set only after rehydrate and version
  // selection resolve. WorkspaceEnvironment consumes it as projectRequest and opens the Project
  // sidebar, which holds the version picker; it is the only opener for an adoption.
  const [projectAdoption, setProjectAdoption] = useState(null)
  const standaloneUploadAttemptRef = useRef(null)
  const projectUploadAttachmentRef = useRef(null)
  const [composerUploadError, setComposerUploadError] = useState(null)
  const [composerUploadSource, setComposerUploadSource] = useState(null)
  const uploadScopeRef = useRef({ mock, openProjectId })
  uploadScopeRef.current = { mock, openProjectId }
  const studioUpload = useDrawingUploadController({
    autoLoadPolicy: false,
    onReady: (result) => {
      const pending = standaloneUploadAttemptRef.current
      if (!pending?.valid) return
      if (pending.origin === 'pane') {
        const context = standaloneContextRef.current
        if (!standaloneAliveRef.current || context.token !== pending.token
          || context.pane !== 'material' || context.selection !== pending.selection) {
          pending.valid = false
          return
        }
        standaloneUploadAttemptRef.current = null
        promoteStandaloneUpload(result, pending, context, setFromUpload)
        return
      }
      if (!standaloneAliveRef.current || uploadScopeRef.current.mock || uploadScopeRef.current.openProjectId
        || standaloneContextRef.current?.selection !== pending.selection) {
        pending.valid = false
        return
      }
      standaloneUploadAttemptRef.current = null
      if (typeof result?.receipt?.drawing_id === 'string' && result.receipt.drawing_id) {
        setFromUpload(result.receipt)
      }
    },
  })
  const projectMaterialIntake = useMaterialIntake({
    upload: studioUpload,
    onAttached: (row) => {
      const seated = seatAttachedProjectDrawing(workspaceController, row, projectUploadAttachmentRef.current)
      Promise.resolve(seated).then((ok) => { if (ok === true) setProjectAdoption(row.version_id) }, () => {})
      return seated
    },
  })
  useEffect(() => () => projectUploadAttachmentRef.current?.dispose(), [])
  const shouldPreloadUploadPolicy = !mock && (standaloneMounted || (signedIn && openProjectId && projectPane === 'material'))
  useEffect(() => {
    if (shouldPreloadUploadPolicy && !studioUpload.policy && !studioUpload.policyLoading) {
      void studioUpload.actions.refreshPolicy()
    }
  }, [shouldPreloadUploadPolicy, studioUpload.policy, studioUpload.policyLoading, studioUpload.actions])
  const prevUploadScopeRef = useRef({ orgId, openProjectId, mock })
  useEffect(() => {
    const prev = prevUploadScopeRef.current
    prevUploadScopeRef.current = { orgId, openProjectId, mock }
    if (prev.orgId === orgId && prev.openProjectId === openProjectId && prev.mock === mock) return
    standaloneUploadAttemptRef.current = null
    projectUploadAttachmentRef.current?.dispose()
    projectUploadAttachmentRef.current = null
    projectMaterialIntake.reset()
    setComposerUploadError(null)
    setComposerUploadSource(null)
    studioUpload.actions.cancel()
  }, [orgId, openProjectId, mock, projectMaterialIntake.reset, studioUpload.actions])
  useLayoutEffect(() => {
    const pending = standaloneUploadAttemptRef.current
    if (!pending) return
    if (pending.origin === 'pane' && (standaloneContextRef.current?.token !== pending.token
      || projectPane !== 'material' || standaloneSelection !== pending.selection)) {
      pending.valid = false
      standaloneUploadAttemptRef.current = null
      studioUpload.actions.cancel()
    } else if (pending.origin === 'composer' && standaloneSelection !== pending.selection) {
      pending.valid = false
      standaloneUploadAttemptRef.current = null
      studioUpload.actions.cancel()
    }
  }, [projectPane, standaloneSelection, standaloneToken, studioUpload.actions])
  const cancelStandalonePaneUpload = useCallback(() => {
    standaloneUploadAttemptRef.current = null
    studioUpload.actions.cancel()
  }, [studioUpload.actions])
  const startStandalonePaneUpload = useCallback((file) => {
    const snapshot = studioUpload.getSnapshot()
    const context = standaloneContextRef.current
    if (!standaloneAliveRef.current || context.token !== standaloneToken || context.pane !== 'material'
      || snapshot.busy || snapshot.policyLoading !== false || snapshot.policy?.enabled !== true) return null
    setComposerUploadError(null)
    setComposerUploadSource('pane')
    projectMaterialIntake.reset()
    standaloneUploadAttemptRef.current = { origin: 'pane', token: standaloneToken, selection: context.selection, valid: true }
    return studioUpload.actions.upload(file)
  }, [standaloneToken, projectMaterialIntake.reset, studioUpload.getSnapshot, studioUpload.actions])
  const startProjectMaterialUpload = useCallback((file, { origin = 'pane' } = {}) => {
    if (!file) return null
    if (!workspace?.project?.project_id) {
      if (origin === 'composer') {
        setComposerUploadSource('composer')
        setComposerUploadError('Wait for the project to finish loading, then drop the drawing again.')
      }
      return null
    }
    setComposerUploadError(null)
    standaloneUploadAttemptRef.current = null
    if (!projectMaterialIntake.begin({
      projectId: workspace.project.project_id,
      projectName: workspace.project.name,
      fileName: file.name,
    })) return null
    setComposerUploadSource(origin)
    projectUploadAttachmentRef.current?.dispose()
    projectUploadAttachmentRef.current = captureProjectMaterialSelection(workspaceController, session.controller)
    return studioUpload.actions.upload(file)
  }, [workspace?.project?.project_id, workspace?.project?.name, projectMaterialIntake.begin, workspaceController, session.controller, studioUpload.actions])
  const startComposerDrawingUpload = useCallback((file) => {
    if (!file) return null
    if (mock) {
      setComposerUploadSource('composer')
      setComposerUploadError('Drawing uploads are unavailable in this demo.')
      return null
    }
    setComposerUploadError(null)
    if (openProjectId) {
      if (!signedIn) {
        setComposerUploadSource('composer')
        setComposerUploadError('Sign in to upload drawings.')
        return null
      }
      return startProjectMaterialUpload(file, { origin: 'composer' })
    }
    projectMaterialIntake.reset()
    setComposerUploadSource('composer')
    standaloneUploadAttemptRef.current = {
      origin: 'composer',
      selection: standaloneContextRef.current?.selection ?? standaloneSelection,
      valid: true,
    }
    return studioUpload.actions.upload(file)
  }, [mock, openProjectId, signedIn, startProjectMaterialUpload, projectMaterialIntake.reset, standaloneSelection, studioUpload.actions])
  const composerDrawingUpload = useMemo(() => ({
    active: composerUploadSource === 'composer',
    policy: studioUpload.policy,
    busy: studioUpload.busy,
    phase: studioUpload.phase,
    error: composerUploadError || studioUpload.error,
    fileName: studioUpload.fileName || projectMaterialIntake.target?.fileName || null,
    targetName: openProjectId ? (currentProjectName || workspace?.project?.name || 'this project') : null,
    attachPhase: openProjectId ? projectMaterialIntake.phase : 'idle',
    attachError: openProjectId ? projectMaterialIntake.error : null,
    onCancel: () => {
      standaloneUploadAttemptRef.current = null
      projectUploadAttachmentRef.current?.dispose()
      projectUploadAttachmentRef.current = null
      projectMaterialIntake.reset()
      studioUpload.actions.cancel()
      setComposerUploadError(null)
      setComposerUploadSource(null)
    },
    onRetryAttach: openProjectId ? projectMaterialIntake.retry : null,
    onDismiss: () => {
      setComposerUploadError(null)
      setComposerUploadSource(null)
      studioUpload.actions.clearError()
      if (projectMaterialIntake.phase === 'attached' || projectMaterialIntake.phase === 'attach-failed') {
        projectMaterialIntake.reset()
      }
    },
  }), [
    composerUploadSource, studioUpload.policy, studioUpload.busy, studioUpload.phase, studioUpload.error, studioUpload.fileName,
    studioUpload.actions, composerUploadError, openProjectId, currentProjectName, workspace?.project?.name,
    projectMaterialIntake.target?.fileName, projectMaterialIntake.phase, projectMaterialIntake.error,
    projectMaterialIntake.retry, projectMaterialIntake.reset,
  ])
  const [browserHeaderActionsOpen, setBrowserHeaderActionsOpen] = useState(false)
  const transcriptDestination = resolveConversationDestination({
    hasDockHost: Boolean(commandTranscriptHost), agentMode, sessionId: agentSessionId,
  })
  const latestAgentTurn = agentTurns.at(-1)
  const latestAgentTurnId = latestAgentTurn?.turnId || latestAgentTurn?.requestId
  const lastTranscriptTurn = useRef(null)
  useEffect(() => {
    if (!agentSessionId || !latestAgentTurnId) return
    const previous = lastTranscriptTurn.current
    if (previous?.sessionId === agentSessionId && previous?.turnId === latestAgentTurnId) return
    // Record dock turns too: moving an existing turn to the rail must not reopen it.
    lastTranscriptTurn.current = { sessionId: agentSessionId, turnId: latestAgentTurnId }
    if (transcriptDestination === 'rail') setBrowserPanel('studio')
  }, [agentSessionId, latestAgentTurnId, transcriptDestination])
  // One persistent Project subtree owns campaigns and pane seats across all Studio profiles.
  const boardHostsProject = (!!studioGround && surfaceSlots.chrome.shell === 'cockpit') || (boardVisible && surfaceSlots.ground === 'board')
  const paneSeats = deriveBoardPaneSeats({
    mock, signedIn, sessionStatus: session.status, projectId: openProjectId,
    drawingId: drawingState?.drawing_id, sessionId: agentSessionId,
    boardHostsProject, projectPane, canConverse, agentMode, authorOpen,
    conversationSource, conversationDestination, annotationSource,
    annotationDestination, authorSource, authorDestination, authorFallback,
    lifecycleEnabled: ENV_LIFECYCLE_UI,
    settingsDestination,
  })
  const {
    boardPaneContext, boardConversation, boardAnnotations, boardAuthor,
    conversationEligible, authorEligible, annotationEnabled,
  } = paneSeats
  const annotations = useAnnotations(agentSessionId, { enabled: annotationEnabled })
  const conversationContext = useMemo(() => ({}), [mock, signedIn, session.status, openProjectId, drawingState?.drawing_id])
  const conversationOpening = useBoardConversation({
    active: boardConversation, eligible: conversationEligible, sessionId: agentSessionId,
    context: conversationContext, attach: attachAgentSession, onOpen: openAgentMode,
  })
  useLayoutEffect(() => {
    if (mock || session.status !== 'active') clearAgentSession()
  }, [mock, session.status, clearAgentSession])
  useLayoutEffect(() => subscribeBeforeLogout(() => {
    setSignedIn(false)
    setTenant(null)
    setTier(null)
    setOrg(null)
    setDrawer(null)
    setCustomizeOpen(false)
    setClaudeOpen(false)
    setAddonsOpen(false)
    setLinkServiceOpen(false)
    setLinkDeviceOpen(false)
    if (mock) return
    setIdentityFailure(null)
    setMeterScope(null)
    setOpenMeterScope(null)
    setLoadErr(null)
    setDrawingLoad({ drawingId: null, state: 'idle' })
    resetDrawing()
    setActiveIntake(null)
    setEngineDocument(null)
    setViewerOverride(null)
    setSelectedHandle(null)
    setPendingEdit(null)
    setResultCandidate(null)
    setOffscreenResult(null)
    setEngineHistory(null)
    clearToast()
    clearAgentSession()
    resetCatalogTransient()
    setAuthorOpen(false)
    setStudioDrawer('none')
    setProjectPane(null)
    setBoardJob(null)
    setBoardTransferStatus('')
    setPendingApprovalCount(0)
    setPendingApprovalsUnavailable(false)
    setCatalogSkills([])
    setLastAuthoredTool(null)
    setStartOpen(false)
    setBrowserPanel('none')
    setProjectAdoption(null)
    setProjectEditorTarget(null)
    setProjectEditorEngine(null)
    setSolarFlowEditor(null)
    setSolarFlowPending(null)
    setSolarFlowRuns(null)
  }), [clearAgentSession, clearToast, mock, resetCatalogTransient, resetDrawing, setAuthorOpen])
  useEffect(() => {
    if (boardConversation && conversationEligible && agentSessionId) openAgentMode()
  }, [boardConversation, conversationEligible, agentSessionId, openAgentMode])
  useEffect(() => {
    if (boardAuthor && authorEligible) {
      setAuthorOpenState(true)
      setNavExpanded(true)
    }
  }, [boardAuthor, authorEligible])
  useLayoutEffect(() => {
    if (boardAuthor && authorDestination) authorSectionRef.current = authorDestination
    else authorSectionRef.current = authorSource || authorFallback
  }, [boardAuthor, authorDestination, authorSource, authorFallback])
  const effectiveGround = studioGround ? (surfaceSlots.chrome.shell === 'cockpit' ? surfaceGround(activeSurface) : boardVisible ? 'board' : surfaceGround(activeSurface)) : null
  const leavingGround = useLeavingGround(effectiveGround)
  // Keeps its name: ~20 sites read `studioGround && drafting`, and the App
  // wiring pin (src/app-wiring.test.mjs) guards that exact shape against the
  // white screen it was written for. Was groundShowsDrawing(activeSurface).
  const drafting = surfaceSlots.chrome.cockpit
  const { solarOverlay, reason: solarOverlayReason } = useSolarGraphOverlay({
    enabled: Boolean(!projectMode && studioGround && drafting && surfaceSlots.toolbar.profile === 'solar'),
    shown: shown ?? null,
    drawingKey: consoleDrawingKey,
    sceneCurrent: Boolean(isScopeCurrent() && drawingLoad.state === 'seated' && drawingLoad.drawingId === REQUESTED_DRAWING_ID),
    refreshPending: Boolean(refreshFail || unreadableHead),
    activeIntake: solarOverlayCanvasIntake(viewerOverride, intake ?? SOLAR_STARTER_EMPTY_INTAKE),
    engineDocument: engineDocument ?? null,
    engineDirty,
    activeVersion: drawing.activeVersion,
    requestedDrawingId: REQUESTED_DRAWING_ID ?? null,
  })
  const localCadEligible = !!studioGround && drafting && !projectMode
  useEffect(() => {
    if (!localCadEligible) {
      if (localCadBridgeRef.current?.snapshot().running) stopLocalCad()
      return undefined
    }
    let cancelled = false
    // Defer until the StrictMode setup/cleanup replay has finished. Only the
    // live setup may honor a remembered choice, once per mount.
    Promise.resolve().then(() => {
      if (cancelled || localCadStartedRef.current) return
      try {
        if (getPreference('localCadConnect') && notYetAvailable('cad.connect-autocad') === null) connectLocalCad()
      } catch { /* reconnect is optional when storage is unavailable */ }
    })
    return () => { cancelled = true }
  }, [localCadEligible, connectLocalCad, stopLocalCad])
  // A refusal belongs to the project scope it was raised in. It shows only while that scope, its
  // client and its catalog receipt are still the ones on screen, so a scope or receipt change
  // retires it during render. Clearing it from a layout effect keyed on render-time objects took
  // part in a nested-update loop when a project opened (R13-G2b CI, "Maximum update depth").
  const [projectSolarRefusalRecord, setProjectSolarRefusalRecord] = useState(null)
  const projectSolarRefusal = projectMode && projectSolarRefusalRecord
    && projectSolarRefusalRecord.authorityKey === projectSolar.scope.authorityKey
    && projectSolarRefusalRecord.client === projectSolar.projectClient
    && projectSolarRefusalRecord.catalog === catalogState.projectCatalog
    && (projectSolarRefusalRecord.binding === projectSolar.scope.binding
      || sameSolarDrawingBinding(projectSolarRefusalRecord.binding, projectSolar.scope.binding))
    ? projectSolarRefusalRecord.refusal : null
  const solarOverlayStatus = projectMode
    ? projectSolarRefusal?.reason || solarOverlayStatusOf(projectDrawing.reason === 'INVALID_SCALE' ? 'invalid_scale'
      : projectDrawing.reason === 'OVERLAY_LIMIT' ? 'overlay_limit'
      : ['GRAPH_PAIR_INVALID', 'GRAPH_UNREADABLE', 'INVALID_GRAPH'].includes(projectDrawing.reason) ? 'invalid_graph'
      : null) || (projectStringFocusView.unavailable && projectDrawing.reason !== 'SCENE_PENDING'
      ? 'Selected string panel geometry is unavailable for this drawing.' : null)
    : solarOverlayStatusOf(solarOverlayReason)
  const solarFlowSeated = ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting && surfaceSlots.toolbar.profile === 'solar'
  const projectSolarHostEnabled = projectMode && solarFlowSeated
  const projectSolarWorkspaceRef = useRef(null)
  const projectSolarOpenerRef = useRef(null)
  const [projectSolarFocusRequest, setProjectSolarFocusRequest] = useState(0)
  const [solarHeadRecovery, setSolarHeadRecovery] = useState(null)
  const projectSolarRows = (() => {
    const receipt = catalogState.projectCatalog
    try {
      if (!projectMode || !projectSolar.ready || !projectSolar.isCurrent()
        || receipt?.client !== projectSolar.projectClient
        || receipt?.authorityKey !== projectSolar.scope.authorityKey
        || !sameSolarDrawingBinding(receipt?.binding, projectSolar.scope.binding)
        || receipt.isCurrent() !== true) return []
      return receipt.families.flatMap(family => family.capabilities)
        .filter(row => typeof row?.name === 'string' && row.name.startsWith('solar-'))
        .filter((row, index, rows) => rows.findIndex(item => item.name === row.name) === index)
    } catch { return [] }
  })()
  function onOpenProjectSolarTool(row) {
    if (!projectSolarHostEnabled || !projectModeRef.current
      || !projectSolarRows.includes(row) || !PROJECT_SOLAR_SUPPORTED_TOOLS.has(row.name)
      || !projectSolarRuntime.onOpenTool(row)) {
      if (projectSolarHostEnabled && projectModeRef.current) {
        setProjectSolarRefusalRecord({ refusal: { reason: projectSolarAppReason('project_tools_unavailable') },
          authorityKey: projectSolar.scope.authorityKey, binding: projectSolar.scope.binding,
          client: projectSolar.projectClient, catalog: catalogState.projectCatalog })
      }
      return false
    }
    projectSolarOpenerRef.current = document.activeElement
    setProjectSolarFocusRequest(value => value + 1)
    setProjectSolarRefusalRecord(null)
    returnToDrawing()
    if (drawerViewport) setStudioDrawer('none')
    return true
  }
  function onCloseProjectSolarTool() {
    if (!projectSolarHostEnabled || !projectSolar.isCurrent()) return
    projectSolarRuntime.onClose()
    const opener = projectSolarOpenerRef.current
    projectSolarOpenerRef.current = null
    if (opener?.isConnected) opener.focus()
    else projectSolarWorkspaceRef.current?.focus()
  }
  useLayoutEffect(() => {
    if (!projectSolarHostEnabled || !projectSolarRuntime.openTool) return
    const host = projectSolarWorkspaceRef.current
    const field = host?.querySelector('.project-solar-workspace-editor input:not([disabled]), .project-solar-workspace-editor select:not([disabled]), .project-solar-workspace-editor textarea:not([disabled]), .project-solar-workspace-editor button:not([disabled])')
    ;(field || host)?.focus()
  }, [projectSolarHostEnabled, projectSolarRuntime.openTool, projectSolarFocusRequest])
  useEscapeOwner('project-solar-form', projectSolarHostEnabled && !!projectSolarRuntime.openTool,
    onCloseProjectSolarTool, { layer: 'edit', scope: projectSolarWorkspaceRef, scoped: true })
  useEffect(() => {
    if (!solarHeadRecovery) return undefined
    const check = () => {
      const state = workspaceController.getSnapshot(), binding = solarHeadRecovery.binding
      if (state.orgId !== binding.organization_id || state.openProjectId !== binding.project_id ||
          state.canonicalVersionId !== binding.input_version_id) setSolarHeadRecovery(null)
    }
    check()
    return workspaceController.subscribe(check)
  }, [solarHeadRecovery, workspaceController.subscribe, workspaceController.getSnapshot])
  useEffect(() => {
    if (!solarHeadRecovery) return
    if (!projectSolar.ready) return
    if (solarHeadRecovery.authorityKey !== projectSolar.scope.authorityKey) {
      setSolarHeadRecovery(null)
      return
    }
    const state = workspaceController.getSnapshot(), binding = solarHeadRecovery.binding
    if (state.orgId !== binding.organization_id || state.openProjectId !== binding.project_id ||
        state.canonicalVersionId !== binding.input_version_id) return
    const row = projectSolarRows.find(item => item.name === 'solar-solve-proposal')
    if (row && sameSolarDrawingBinding(projectSolar.scope.binding, binding) &&
        projectSolarRuntime.onOpenTool(row)) setSolarHeadRecovery(null)
  })
  useEffect(() => {
    if (!(ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting && surfaceSlots.toolbar.profile === 'solar')) {
      setSolarFlow(DEFAULT_SOLAR_FLOW)
    }
  }, [drafting, surfaceSlots.toolbar.profile])
  const studioShell = !!studioGround && surfaceSlots.chrome.shell === 'cockpit'
  const integrationAccount = React.useSyncExternalStore(subscribeActiveScope, readActiveScope, () => null)
  const workspaceIntegrationsEnabled = catalogState.catalog?.workspace_integrations_enabled === true
  const integrationsVisible = !!(workspaceIntegrationsEnabled && studioShell && signedIn && !mock && !knownGuest && !signedOut && !investorDemo && !serviceState().mode
    && integrationAccount && tenant && session.status === 'active')
  const integrationsOpen = integrationsVisible && studioDrawer === 'integrations'
  useEffect(() => {
    const intent = consumeIntegrationLink(integrationsVisible, tenant)
    if (intent === 'open') setStudioDrawer('integrations')
    if (intent === 'mismatch') showToast({ text: 'This is a different workspace. Return to Studio and check which workspace you are using.' })
  }, [integrationsVisible, tenant, showToast])
  useEffect(() => {
    if (!integrationsVisible && studioDrawer === 'integrations') setStudioDrawer('none')
  }, [integrationsVisible, studioDrawer])
  // The rail lives in the Studio sidebar on the studio shell, so opening it opens that panel.
  const openToolRail = useCallback(() => {
    setNavExpanded(true)
    if (studioShell) setBrowserPanel('studio')
  }, [studioShell, setNavExpanded, setBrowserPanel])
  revealResultRef.current = () => {
    if (!studioShell) return
    setBrowserPanel('studio')
    if (drawerViewport) setStudioDrawer('result')
  }
  const toggleStudioToolRail = useCallback(() => {
    if (browserPanel === 'studio' && (drawerViewport ? studioDrawer === 'nav' : navExpanded)) {
      setBrowserPanel('none')
      setNavExpanded(false)
    } else openToolRail()
  }, [browserPanel, drawerViewport, studioDrawer, navExpanded, setBrowserPanel, setNavExpanded, openToolRail])
  const browserAssetActive = studioShell && surfaceSlots.ground === 'board'
  useDockRise(projectLayout.appRef, studioShell)
  // Build routing and "Open author flow" both use setAuthorOpen. The studio
  // must reveal the catalog too: its collapsed
  // spine omits the author section and therefore the persistent panel's seat.
  revealProjectToolsRef.current = () => {
    projectLayout.revealTools()
    if (studioShell) setNavExpanded(true)
  }
  // Global key ladder, TABLE-DRIVEN from the action registry (slice 10a):
  // ⌘K summons the bar; Esc closes the topmost surface (drawer > history >
  // route/failed strip > running run > selection > open project); R retries the
  // highest-priority visible error (outside text inputs); any OTHER bare
  // printable keystroke falls into the prompt bar (type-to-fall-through).
  //
  // The ORDER and the SKIP RULES are the registry's `ladderDecision`, a pure
  // function actionRegistry.test.js walks against the old if/else as literals,
  // and the listener is the registry's `ladderListener`. What stays here is
  // what only this shell can supply: the shell state and the handlers.
  const drawingHasContent = projectMode ? projectDrawing.mode === 'ready' : !!drawingIntake
  const canMeasureDrawing = !!studioGround && groundShowsDrawing(activeSurface) && drawingHasContent
  const measureDrawingKey = projectMode ? projectDrawing.drawingKey : consoleDrawingKey
  useEffect(() => {
    setMeasureActive(false)
  }, [canMeasureDrawing, measureDrawingKey])
  useEffect(() => {
    const el = workspaceCardRef.current
    if (!el) return undefined
    if (measureActive && canMeasureDrawing) el.dataset.cockpitMeasuring = '1'
    else delete el.dataset.cockpitMeasuring
    return () => { delete el.dataset.cockpitMeasuring }
  }, [measureActive, canMeasureDrawing])

  useEffect(() => {
    // The plain shell state the decision reads, built ONCE per subscription
    // (this effect re-runs when any of it changes), never per keystroke: a key
    // that is not the ladder's allocates nothing here, as the pre-slice
    // if/else chain allocated nothing.
    const shell = {
      startOpen,
      drawer,
      phoneViewport: drawerViewport,
      studioDrawer: studioShell ? studioDrawer : 'none',
      historyOpen,
      route,
      routeErr,
      runErr,
      running,
      selectedHandle,
      openProjectId,
      rTarget,
      hasDrawing: drawingHasContent,
      canMeasure: canMeasureDrawing,
      measureActive,
      picking: cockpitPicking,
      armedCommand: commandArmed,
      // S25: the version undo / redo records' own gates, so Mod+Z off the
      // drafting surface answers to exactly the ribbon's Undo and Redo.
      hasVersions,
      canUndo,
      canRedo,
      versionBusy: !!versionBusy,
      previewing: !!previewing,
      mutationsBlocked: !!drawingMutationsBlocked,
    }
    // The handlers the record names, built only once a decision came back.
    const ladderHandlers = (state) => ({
      ...state,
      focusBar: () => barInputRef.current?.focus(),
      onCloseDrawer: () => {
        if (drawer && drawer !== 'none') setDrawer(null)
        else setStudioDrawer('none')
      },
      onCloseHistory: () => closeHistory(),
      onCloseStart: onReturnToDrawing,
      onDismissRoute: () => (ENV_SOLAR_FLOW_RAIL ? onDismissSolarFlowRoute() : dismissRoute()),
      onClearErrors: () => { clearRouteError(); clearRunErr() },
      onInterruptRun: onStopRun,
      onClearSelection: () => setSelectedHandle(null),
      onCloseProject: () => onCloseProject(),
      onRetryRoute: () => onDispatch(),
      onRetryHistory: () => loadHistory(),
      onRetryTools: () => retryTools(),
      onRetryCatalog: () => loadCatalog(),
      onRetryRefresh: () => onRetryViewerRefresh(),
      onOpenShortcuts: () => setShortcutsOpen(true),
      onToggleMeasure: onToggleMeasureKey,
      onUndo: () => { void onUndo() },
      onRedo: () => { void onRedo() },
    })
    // Hotkey-driven changes land frame-of-keypress (data-instant, W0#7). The
    // listener stamps only a branch that will handle the key: type-to-fall-
    // through must keep normal motion, and so must an inactive retry rung.
    const onKey = ladderListener(shell, ladderHandlers, markInstant)
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [startOpen, onReturnToDrawing, drawer, drawerViewport, studioShell, studioDrawer, historyOpen, route, routeErr, runErr, running, selectedHandle,
      onStopRun, onDispatch, openProjectId, onCloseProject, rTarget, drawingHasContent, canMeasureDrawing, measureActive, cockpitPicking, commandArmed, onToggleMeasureKey,
      closeHistory, loadHistory, retryTools, loadCatalog, onRetryViewerRefresh, dismissRoute, clearRouteError,
      onDismissSolarFlowRoute, drawingState, hasVersions, canUndo, canRedo, versionBusy, previewing, drawingMutationsBlocked, onUndo, onRedo])
  // S27: Escape from inside the typed Solar settings form closes it through
  // the one owner stack (edit layer, scoped to the form's wrapper; while the
  // wrapper is not mounted the owner claims nothing).
  const solarSettingsFormRef = useRef(null)
  useEscapeOwner('solar-tool-form', !!solarFormTool, () => {
    settingsRunRef.current = null
    setSettingsRunResult(null)
    setSolarFormTool(null)
  }, { layer: 'edit', scope: solarSettingsFormRef, scoped: true })
  // KEYS-b: an open phone Studio drawer is an Escape owner at the drawer
  // layer, so it closes before an armed command, the version history or a
  // running turn below it, and still yields to a menu or a sheet above it
  // (lib/usePhoneDrawerEscape.js). The ladder's own drawer rung stays for a
  // key the stack hands back.
  usePhoneDrawerEscape({ studioShell, phoneViewport: drawerViewport, studioDrawer }, () => setStudioDrawer('none'))
  const [studioRibbonHost, setStudioRibbonHost] = useState(null)
  const [studioActivityHost, setStudioActivityHost] = useState(null)
  const [activityFallback, setActivityFallback] = useState(null)
  const seatStudioActivity = content => studioShell
    ? (studioActivityHost ? createPortal(content, studioActivityHost) : null)
    : content
  const projectSwitcherRef = useRef(null)
  const conceptPanelsRef = useRef(null)
  const openProjects = useCallback(() => {
    const button = projectSwitcherRef.current?.querySelector('button.proj-chip')
    flushSync(() => { if (button?.getAttribute('aria-expanded') !== 'true') button?.click() })
    button?.focus()
  }, [])
  // Each bump opens the header switcher on its inline create field.
  const [projectCreateRequest, setProjectCreateRequest] = useState(0)
  // Every studio profile shares the status regions at the wide breakpoint.
  // Below it the flat footer rules still own the segments, and each
  // FootRegion is a fragment.
  const footRegions = studioShell && wideViewport
  // The properties dock's declared sections; null off a drafting surface. Its
  // TRUTHINESS is the mount gate (paneOpen is the second gate, below).
  const dockSections = surfaceSlots.rails.dock
  // The job monitor's declared posture. Was `drafting` inline at the JobRail.
  const jobSpine = surfaceSlots.rails.right === 'job-spine'
  // Slice 6a: the version history button + drawer mount where the CONTRACT
  // says versions exist (`drawing` today on cad and solar), never on a surface
  // literal, and the same predicate now gates /try's version tab.
  const versionsMounted = surfaceSlots.versions !== 'none'
  // Typed command words arm the engine only where the cockpit is: the studio's
  // drafting surfaces with the engine built in (ENV_CAD_EDIT first, so a
  // flag-off build folds the whole feature to false). Slice 2 keeps this and
  // the three ENV_CAD_EDIT mounts on the SAME predicate as the cockpit gate
  // (W4f cockpit owner's request), so the armer and its surfaces cannot split.
  drawingCommandOnRef.current = ENV_CAD_EDIT && !!studioGround && !!drafting
  const navSpine = !studioShell && !!studioGround && surfaceSlots.rails.left === 'spine' && !navExpanded && wideViewport
  // The per-application fold (operator directive): under the studio each
  // tab's rail carries the families its application calls for; before the
  // ground attaches on the first render the whole catalog shows.
  const railFamilies = useMemo(
    () => (studioGround ? familiesForSurface(catalog.families, activeSurface) : catalog.families),
    [studioGround, catalog.families, activeSurface],
  )

  // W4c-V3: the Solar tab's ground material. Under the studio on the solar
  // surface, the Panels layer takes the solar accent and every other layer
  // keeps its palette - every other surface (and a ground not attached yet)
  // returns the SAME colorForLayer reference.
  const surfaceColorForLayer = useMemo(() => {
    if (!(studioGround && surfaceSlots.groundMaterial.layerAccent === 'solar')) return colorForLayer
    return (layer) => (layer === 'Panels' ? '#7fd6a6' : colorForLayer(layer))
    // surfaceSlots is a frozen per-id literal, so its identity changes exactly
    // when activeSurface does: same memo invalidation as before.
  }, [studioGround, surfaceSlots, colorForLayer])
  const surfaceColorForLayerRef = useRef(surfaceColorForLayer)
  surfaceColorForLayerRef.current = surfaceColorForLayer
  const studioColorForLayer = useCallback((layer) => surfaceColorForLayerRef.current(layer), [])

  // W4c-V3: the 135 REAL solved string routes over the bundled rooftop
  // sample, on the Solar tab only. Honesty gates, all structural:
  //  - mock only: the live demo drawing is mutable and the bundled solve
  //    was computed against these exact bytes, nothing else;
  //  - the demo sample only, with the edit fixture excluded before its
  //    synthetic geometry can inherit the demo source identity, and the
  //    seated intake itself bound to the bundled sample drawing;
  //  - never over a version preview or a mutated head (StageLayer:107
  //    precedent) - a delete-panel run makes v2 and the routes go stale.
  const [demoSolveRoutes, setDemoSolveRoutes] = useState(null)
  const [demoSolveState, setDemoSolveState] = useState('pending')
  const [showSolarStrings, setShowSolarStrings] = useState(true)
  const intakeIsRooftopSample = String(intake?.dwg || '').replace(/\\/g, '/').endsWith('/rooftop_demo.dwg')
  const solarStringsEligible = !!studioGround && surfaceSlots.groundMaterial.solarStrings && mock
    && !isEditFixture && DRAWING_SOURCE === 'rooftop_demo' && intakeIsRooftopSample
  useEffect(() => {
    if (!solarStringsEligible || demoSolveState !== 'pending') return undefined
    let live = true
    loadDemoSolve().then((solve) => {
      if (!live) return
      const routes = (Array.isArray(solve?.strings) ? solve.strings : [])
        .filter((route) => Array.isArray(route.pts) && route.pts.length >= 2)
        .map((route) => ({ id: route.id, pts: route.pts }))
      setDemoSolveRoutes(routes)
      setDemoSolveState(routes.length ? 'loaded' : 'empty')
    }).catch(() => {
      if (live) setDemoSolveState('failed')
    })
    return () => { live = false }
  }, [solarStringsEligible, demoSolveState])
  const solarRoutesStatus = solarRouteStatus({
    eligible: solarStringsEligible, previewing, head: drawingState?.head ?? 1,
    engineDirty,
    documentId: activeIntake?.documentId ?? null,
    committedVersion: engineDocument?.committedVersion ?? null,
    headDocumentId: `${REQUESTED_DRAWING_ID}-v1.dxf`,
    solve: demoSolveState, routes: demoSolveRoutes,
  })
  const solarStringRoutes = useMemo(() => solarRouteDisplay({
    status: solarRoutesStatus, shown: showSolarStrings, routes: demoSolveRoutes,
  }), [solarRoutesStatus, showSolarStrings, demoSolveRoutes])
  // iOS ship-lane readiness contract (leaf.ios-ship-surface.v1). Fetched only
  // with the surface flag baked on and a concrete project + revision; every
  // other case stays null, which IosSurface renders truthfully as
  // "Not yet configured" and the tab label shows as "Setup required".
  const [iosContract, setIosContract] = useState(null)
  useEffect(() => {
    if (!ENV_IOS_SURFACE || mock || !openProjectId || !canonicalVersionId) {
      setIosContract(null)
      return undefined
    }
    let live = true
    fetchIosSurfaceStatus({ projectId: openProjectId, revision: canonicalVersionId })
      .then((contract) => { if (live) setIosContract(contract) })
      .catch(() => { if (live) setIosContract(null) })
    return () => { live = false }
  }, [mock, openProjectId, canonicalVersionId])
  const shipControllerLive = ENV_IOS_SURFACE && surfaceSlots.toolbar.profile === 'ship' && !mock && signedIn
  const iosShipController = useIosShipController({
    projectId: openProjectId,
    revision: canonicalVersionId || null,
    sessionActive: !mock && signedIn,
    enabled: shipControllerLive,
    tenantKey: tenant || config.tenant,
  })
  const ship = useMemo(() => ({
    ...iosShipController,
    controllerLive: shipControllerLive,
    contract: iosContract,
    revision: iosShipController.revision,
    error: shipErrorSentence(iosShipController.error),
    onLaunch: iosShipController.phase === 'ready' ? iosShipController.launch : null,
    launchReason: shipLaunchReason(iosShipController),
    onReceipts: iosContract?.receipt_id ? () => {
      const details = document.querySelector('.studio-profile-info details')
      if (details) { details.open = true; details.querySelector('summary')?.focus() }
    } : null,
  }), [iosShipController, shipControllerLive, iosContract, canonicalVersionId])
  // Readiness follows the engine projection that reached the canvas, not openBytes.
  const solarReady = surfaceSlots.toolbar.profile === 'solar' && !!activeIntake
    && engineDocument?.documentId === activeIntake.documentId
    && (engineDocument.documentOrigin === 'starter' || engineDocument.documentOrigin === 'head')
  const surfaceStates = useMemo(() => productSurfaceStates({
    sessionActive: mock || !signedOut,
    hasDrawing: !!shown,
    apsLive: health ? !!health.aps_live : undefined,
    iosReady: iosShipController.phase === 'ready',
    solarReady,
  }), [mock, signedOut, shown, health, iosShipController.phase, solarReady])

  const online = useOnlineCondition()
  const degradedTrackedRef = useRef(false)
  useEffect(() => {
    if (!degraded) { degradedTrackedRef.current = false; return }
    if (degradedTrackedRef.current) return
    degradedTrackedRef.current = true
    track('degraded.shown', { source: 'workspace' })
  }, [degraded])
  useEffect(() => {
    if ((agentBanner?.kind === 'grant' && grant?.linked) || (agentBanner?.kind === 'authentication' && signedIn && !signedOut)) {
      clearAgentBanner()
    }
  }, [agentBanner, grant?.linked, signedIn, signedOut, clearAgentBanner])
  useCondition('service-health', online && !mock && !signedOut && healthError ? {
    text: 'Service unavailable. Leaf Automation could not reach the backend service.',
    priority: CONDITION_PRIORITY.maintenance,
    action: { label: 'Retry', onClick: loadHealth },
  } : null)
  const spendRemaining = usage?.cap?.remaining
  useCondition('spend-cap', quotaShown ? {
    text: `Spend cap reached. ${quotaShown.message || 'Nothing ran on the cloud.'}${typeof spendRemaining === 'number' && Number.isFinite(spendRemaining) ? ` $${spendRemaining.toFixed(2)} left under the cap.` : ''} Clears when spend falls under the cap.`,
    priority: CONDITION_PRIORITY.credit,
    action: { label: 'View usage', onClick: openSessionDetails },
  } : null)
  const dailyCounts = runQuotaShown && Number.isFinite(Number(runQuotaShown.used)) && Number.isFinite(Number(runQuotaShown.limit))
  useCondition('daily-limit', runQuotaShown ? {
    text: `Daily limit reached${dailyCounts ? ` (${runQuotaShown.used}/${runQuotaShown.limit} runs used)` : ''}${runQuotaShown.tier ? ` on the ${runQuotaShown.tier} tier` : ''}. ${runQuotaShown.error?.message || 'Nothing was charged.'} Resets at 00:00 UTC.`,
    priority: CONDITION_PRIORITY.quota,
    action: { label: 'View usage', onClick: openSessionDetails },
  } : null)
  const entNeed = entitlementError?.required === 'build' ? 'authoring tools (build)'
    : entitlementError?.required === 'run_write' ? 'editing tools (write)'
      : entitlementError?.required === 'run_read' ? 'read tools'
        : (entitlementError?.required || 'this capability')
  useCondition('entitlement', entitlementError ? {
    text: `Plan limit: ${entitlementError.error?.message || `your ${entitlementError.tier || entTier || 'current'} plan does not include ${entNeed}`}. Clears when the plan includes it.`,
    priority: CONDITION_PRIORITY.entitlement,
  } : null)
  useCondition('degraded', degraded ? {
    text: 'Degraded mode. This result used the local solver because the cloud path was unavailable. Clears on the next cloud run.',
    priority: CONDITION_PRIORITY.degraded,
  } : null)
  const agentConditionActive = !!(agentBanner && !running && !(agentBanner.kind === 'grant' && grant?.linked))
  const agentPriority = agentBanner?.kind === 'authentication' || agentBanner?.kind === 'workspace' ? CONDITION_PRIORITY.auth
    : agentBanner?.kind === 'quota' ? CONDITION_PRIORITY.credit
      : agentBanner?.kind === 'grant' ? CONDITION_PRIORITY.account
        : agentBanner?.kind === 'entitlement' ? CONDITION_PRIORITY.entitlement
          : CONDITION_PRIORITY.degraded + 5
  useCondition('agent-advisory', agentConditionActive ? {
    text: agentBanner.message,
    priority: agentPriority,
    action: agentBanner.kind === 'grant'
      ? { label: 'Link account', onClick: () => setClaudeOpen(true) }
      : agentBanner.kind === 'authentication' && authConfigured
        ? { label: 'Sign in', onClick: onLogin }
        : null,
    dismissible: true,
    onDismiss: clearAgentBanner,
  } : null)
  useCondition('readonly-preview', !mock && previewing ? {
    text: `Read-only preview of v${previewing.version}. Return to head to edit.`,
    priority: CONDITION_PRIORITY.readonly,
    action: { label: 'Back to head', onClick: onBackToHeadTracked },
  } : null)
  useCondition('project-solar', projectMode && (projectSolarRuntime.notice || projectDrawing.mode !== 'ready') ? {
    text: `${projectSolarRuntime.notice || projectSolarAppReason(projectSolar.scope.reason || 'scope_pending')}${projectSolarRuntime.publishedVersionId ? ` (${projectSolarRuntime.publishedVersionId})` : ''}`,
    priority: CONDITION_PRIORITY.project,
    action: projectSolarRuntime.canRetryReadback && !projectSolarRuntime.busy
      ? { label: 'Retry', onClick: projectSolarRuntime.retryReadback }
      : null,
  } : null)
  useCondition('demo-mode', mock && !tourOn && !studioShell ? {
    text: 'Guided demo: sample rooftop. Type what you want to run a real CAD tool on this sample.',
    priority: CONDITION_PRIORITY.info,
  } : null)

  // Publish the MEASURED chrome heights that structural.css's drawer offsets
  // read. The header wraps on a phone (~95px, not the hardcoded 49px fallback),
  // so without this the DT2 drawer paints over the header; on desktop it fixes a
  // latent 7px gap under a 42px header. ResizeObserver keeps it live on rotate.
  useLayoutEffect(() => {
    const h = document.querySelector('header.top')
    const f = document.querySelector('footer.foot-bar')
    const commandDock = document.querySelector('.bar-dock')
    if (!h || !f) return undefined
    const sync = () => {
      const r = document.documentElement.style
      r.setProperty('--drawer-top', `${Math.round(h.getBoundingClientRect().height)}px`)
      r.setProperty('--drawer-bottom', `${Math.round(f.getBoundingClientRect().height)}px`)
      if (commandDock) r.setProperty('--environment-controls-bottom', `${Math.max(Math.round(f.getBoundingClientRect().height), Math.ceil(window.innerHeight - commandDock.getBoundingClientRect().top))}px`)
    }
    sync()
    if (typeof ResizeObserver === 'undefined') return undefined
    const ro = new ResizeObserver(sync)
    ro.observe(h); ro.observe(f)
    if (commandDock) ro.observe(commandDock)
    window.addEventListener('resize', sync)
    return () => { ro.disconnect(); window.removeEventListener('resize', sync) }
  }, [])

  // M1 exit fades for the parent-mounted panels: hold the mount through the
  // 180 ms .exit fade (useExit follows Toast.jsx's pattern).
  const historyExit = useExit(historyOpen)
  // The internal ops / tenant kill-switch drawer must never be reachable from a
  // public demo build — `?ops=1` is a no-op in mock.
  const opsExit = useExit(opsFlag && !mock && !opsDismissed)
  const customizeExit = useExit(customizeOpen && canOpenCustomize)

  // W4d Slice A: the ribbon's clusters as DATA (View, Version, Layers, the
  // active surface's catalog fold, Author) — each a REAL command this
  // component already owns, each disabled control carrying its reason. The
  // engine's own clusters (Drawing, Modify) render as the ribbon's children
  // so they can read the ONE engine session through context. Studio-only:
  // off a studio drafting surface the ribbon never mounts and this list is
  // never read.
  // The one New conversation handler: the Profile ribbon and the assistant
  // head both call it, so the two controls share one set of guards (null
  // while the agent is unavailable, signed out, running or routing).
  const startNewConversation = useMemo(() => (!agentDisabled && signedIn && !running && !routing
    ? () => { clearAgentSession(); openAgentMode(); barInputRef.current?.focus() } : null),
  [agentDisabled, signedIn, running, routing, clearAgentSession, openAgentMode])
  // One profile ribbon over the same project, catalog and conversation owners.
  const profileTabs = useMemo(() => {
    const openJobs = () => setJobRailExpanded(true)
    return profileRibbonTabs(surfaceSlots.toolbar.profile, {
      families: railFamilies,
      solar: { status: solarRoutesStatus, shown: showSolarStrings, onToggle: () => setShowSolarStrings((shown) => !shown) },
      solarRail: ENV_CAD_EDIT && drafting ? {
        families: catalog.families, openName: solarFormTool?.name ?? null, onOpenForm: onOpenSolarForm,
      } : null,
      solarTypedForm: ENV_SOLAR_SETTINGS_FORM && !mock && catalogRunContext?.projectId === null ? canOpenSolarSettingsForm : undefined,
      selectedHandle, onClearSelection: () => setSelectedHandle(null),
      onRun: (tool) => onRequestCatalogRun(tool, null, RIBBON_RATIONALE, 'ribbon'),
      catalogOptions: {
        onRequestRun: onRequestCatalogRun,
        onOpenFamily: (family) => { openToolRail(); setFamilyOpen(family.family_id, true) },
        running: !!running, previewing: !!previewing, writeLocked,
        writeEntitled: canRunWrite, engineDirty,
      },
      project: {
        onOpen: !mock && signedIn && !projectsErr ? openProjects : null,
        onChange: !mock && signedIn && !projectsErr ? openProjects : null,
        onCreate: !mock && signedIn && orgId && !projectsErr && !projectBusy
          ? () => setProjectCreateRequest((count) => count + 1) : null,
      },
      files: { onUpload: !mock && (openProjectId ? signedIn : standalonePolicyReady) ? () => setProjectPane('material') : null },
      conversation: {
        onNew: startNewConversation,
        // R2-K: a project's chat is one continuous conversation.
        projectOpen: !!openProjectId,
      },
      activity: { onJobs: openJobs, onReceipts: jobs.length ? openJobs : null },
      ship,
    }).filter((tab) => !profileHidesChrome(`ribbon.${tab.id}`, demoEnv))
  }, [surfaceSlots.toolbar.profile, railFamilies, onRequestCatalogRun, setFamilyOpen, openProjects,
    running, previewing, writeLocked, canRunWrite, engineDirty, mock, signedIn, projectsErr,
    orgId, openProjectId, standalonePolicyReady, projectBusy, startNewConversation, jobs.length, ship, openToolRail, setJobRailExpanded,
    solarRoutesStatus, showSolarStrings, selectedHandle, drafting, catalog.families, solarFormTool, catalogRunContext?.projectId, onOpenSolarForm])
  const previousRibbonProfile = useRef(null)
  const entryRibbonTab = profileEntryTab(previousRibbonProfile.current, surfaceSlots.toolbar.profile, ribbonTab, surfaceSlots.toolbar.home)
  const activeRibbonTab = profileTabs.some((tab) => tab.id === entryRibbonTab)
    ? entryRibbonTab : surfaceSlots.toolbar.home
  useEffect(() => {
    previousRibbonProfile.current = surfaceSlots.toolbar.profile
    if (ribbonTab !== activeRibbonTab) setRibbonTab(activeRibbonTab)
  }, [ribbonTab, activeRibbonTab, surfaceSlots.toolbar.profile])

  const ribbon = useMemo(() => {
    if (!studioShell) {
      return { clusters: [], quickBefore: [], quickAfter: [], view: null, version: null, rail: [], author: null }
    }
    if (!drafting) {
      const upload = profileTabs.flatMap((tab) => tab.clusters).flatMap((cluster) => cluster.tools || [])
        .find((tool) => tool.id === 'files:upload')
      return { clusters: profileTabs.find((tab) => tab.id === activeRibbonTab)?.clusters || [],
        quickBefore: WORKSPACE_QUICK_BEFORE.map((tool) => tool.id === 'quick-import-dxf'
          ? { ...tool, disabled: upload?.disabled ?? true, reason: upload?.reason ?? PROFILE_REASONS.uploadDrawing, onClick: upload?.onClick }
          : tool), quickAfter: [
          ...WORKSPACE_QUICK_AFTER,
          { id: 'quick-rail', dataTool: 'rail-expand', label: 'Tool rail', icon: 'sidebar',
            expanded: studioShell ? browserPanel === 'studio' && (drawerViewport ? studioDrawer === 'nav' : navExpanded) : drawerViewport ? studioDrawer === 'nav' : navExpanded,
            onClick: () => studioShell
              ? toggleStudioToolRail()
              : drawerViewport ? toggleStudioDrawer('nav') : setNavExpanded(!navExpanded) },
        ], view: null, version: null, rail: [], author: null }
    }
    const view = viewCluster({
      viewerRef, hasDrawing: projectMode ? projectDrawing.mode === 'ready' : !!shown, paneOpen: drawerViewport ? studioDrawer === 'plan' : paneOpen,
      onTogglePane: () => drawerViewport ? toggleStudioDrawer('plan') : setPaneOpen((open) => !open),
      measureActive,
      onToggleMeasure,
      onBeforeJump: pushViewSnapshot,
    })
    const version = versionCluster({
      hasVersions,
      canUndo,
      canRedo,
      versionBusy: !!versionBusy,
      running: !!running,
      previewing: !!previewing,
      mutationsBlocked: !!drawingMutationsBlocked,
      historyOpen,
      onUndo,
      onRedo,
      onToggleHistory: onToggleHistoryTracked,
    })
    const layers = layersCluster({
      layers: projectMode ? drawingIntake?.layers : shown?.layers, counts: layerCounts, visibleLayers: shownLayers, onToggle: toggleLayer, colorFor: colorForLayer,
    })
    // Seating (Slice D): the tool rail hides behind the band on drafting
    // surfaces, so the band carries the rail's two affordances: `expand`
    // (only while the rail is hidden) and every family label opening
    // that family in the rail.
    const rail = navSpine ? [railCluster({ onExpand: () => setNavExpanded(true) })] : []
    const families = catalogClusters(railFamilies, {
      onRequestRun: onRequestCatalogRun,
      onOpenFamily: (fam) => {
        openToolRail()
        setFamilyOpen(fam.family_id, true)
      },
      running: !!running,
      previewing: !!previewing,
      writeLocked,
      writeEntitled: canRunWrite,
      engineDirty,
      surfaceWord: surfaceSlots.toolbar.profile === 'solar' ? 'Solar' : null,
    })
    const author = authorCluster({
      // The plan's own answer, then the folded entitlement-AND-availability
      // rule (R5 stage off): two reasons, two fixes.
      entitled: entOf('build'),
      available: canBuild,
      onOpen: () => {
        setNavExpanded(true)
        setAuthorOpen(true)
        authorSectionRef.current?.scrollIntoView?.({ block: 'nearest' })
      },
      authored: lastAuthoredTool,
      onUseAuthored,
      running: !!running,
      previewing: !!previewing,
      writeLocked,
      writeEntitled: canRunWrite,
    })
    // Per-tool placement: a tool whose record names a ribbon tab is grouped
    // into a cluster for THAT tab instead of the Manage families panel. A
    // catalog where nothing declares a placement returns {} and every tab below
    // is byte-identical to before.
    const tabFamilies = catalogTabClusters(railFamilies, {
      onRequestRun: onRequestCatalogRun,
      onOpenFamily: (fam) => {
        openToolRail()
        setFamilyOpen(fam.family_id, true)
      },
      running: !!running,
      previewing: !!previewing,
      writeLocked,
      writeEntitled: canRunWrite,
      engineDirty,
      surfaceWord: surfaceSlots.toolbar.profile === 'solar' ? 'Solar' : null,
    })
    // W4g-5c: the Clipboard panel is REAL now and the engine consumer
    // renders it, so referencePanels no longer supplies a placeholder.
    const [annotation, block, properties, groups, clipboardOff] = referencePanels()
    const clipboardSeat = {
      id: 'clipboard', label: 'Clipboard', kind: 'group', tools: [],
      extra: <div id="cockpit-clipboard-slot" className="ribbon-slot" />,
    }
    const groupsSeat = {
      id: 'groups', label: 'Groups', kind: 'group', tools: [],
      extra: <div id="cockpit-groups-slot" className="ribbon-slot" />,
    }
    // W4g-7a: the View tab's Script seat (the reference's SCRIPT): an empty
    // cluster carrying a slot div the engine consumer portals the panel into,
    // present only with the flag on (the panel drives the engine session).
    const scriptSeat = {
      id: 'script', label: 'Script', kind: 'group', tools: [],
      extra: <div id="cockpit-script-slot" className="ribbon-slot ribbon-slot-panel" />,
    }
    // W4g-4b: the Properties panel keeps its reference seat (after Layers and
    // Block); with the flag on, Match and the three combos are real and the
    // engine consumer portals them into this slot. W4g-7b-03c: `widgets` is
    // dropped here (not just left at `tools: []`) so the flag-on build shows
    // ONLY the portaled real combos, never the static disabled ByLayer
    // placeholders alongside them; referencePanels()'s own widgets stay for
    // the flag-off build, which never reaches this seat.
    const propertiesSeat = {
      ...properties, tools: [], widgets: [],
      extra: <div id="cockpit-properties-slot" className="ribbon-slot" />,
    }
    // The reference's Draw tab: Draw, Modify, Clipboard (engine children,
    // rendered first), then Annotation, Layers, Block, Properties, Groups.
    // NOTE: the reference puts Clipboard LAST. The ribbon renders engine
    // children before this list, so a real Clipboard panel cannot sit at
    // the end without a portal; the deviation is deliberate and named in
    // the W4g-5c PR, with the parity re-measure owed.
    const byTab = {
      solar: (profileTabs.find((tab) => tab.id === 'solar')?.clusters || []).map((cluster) => cluster.id === 'solar-panels'
        ? { ...cluster, extra: ENV_CAD_EDIT ? <div id="cockpit-solar-panels-slot" className="ribbon-slot" /> : null,
          note: ENV_CAD_EDIT ? null : 'Panel placement needs the drawing editor' }
        : cluster),
      // The Clipboard panel stays LAST, where the reference puts it. With
      // the flag ON it is an EMPTY cluster carrying a slot div, and the
      // engine consumer portals the real tools into it; with the flag off
      // it is the honest placeholder. Either way the row's shape is the
      // same, which is what the prompt seat and the band height depend on.
      // W4g-5d: the engine renders a REAL Annotation panel (TEXT live, the
      // rest honest) third, where the reference seats it; the placeholder is
      // for the flag-off build, as with Clipboard.
      // W4g-7b-02c: the engine renders a REAL Block panel (INSERT BLOCK live,
      // CREATE BLOCK still honest) where the reference seats it, the same
      // annotation-panel idiom as W4g-5d's TEXT: the static placeholder is
      // for the flag-off build only.
      draw: [...(ENV_CAD_EDIT ? [] : [annotation]), layers, ...(ENV_CAD_EDIT ? [] : [block]),
        ENV_CAD_EDIT ? propertiesSeat : properties, ENV_CAD_EDIT ? groupsSeat : groups,
        ENV_CAD_EDIT ? clipboardSeat : clipboardOff, ...(tabFamilies.draw || [])],
      insert: [...referencePanelsForTab('insert', ENV_CAD_EDIT), ...(tabFamilies.insert || [])],
      annotate: [...referencePanelsForTab('annotate', ENV_CAD_EDIT), ...(tabFamilies.annotate || [])],
      view: [view, version, layers, ...(ENV_CAD_EDIT ? [scriptSeat] : []), ...(tabFamilies.view || [])],
      manage: [...rail, ...families, ...(tabFamilies.manage || []), author],
    }
    const [undo, redo] = version.tools
    return {
      clusters: byTab[activeRibbonTab] || profileTabs.find((tab) => tab.id === activeRibbonTab)?.clusters || byTab.draw,
      // Slice 10b: the palette (below) reads these FOUR straight off this
      // one computation rather than calling their builders a second time —
      // the ONE authorCluster call this file may carry
      // (appCheckoutWiring.test.js "3c": a second, independently-built call
      // is exactly the drift hazard that guard exists to catch), and one
      // fewer set of live builder calls to keep in sync generally.
      view, version, rail, author,
      quickBefore: [
        { id: 'new', label: 'New drawing', icon: 'new-file', disabled: true, reason: "Start a new drawing from the project board's Start button" },
      ],
      quickAfter: [
        { id: 'print', label: 'Print', icon: 'print', disabled: true, reason: "Printing isn't available yet" },
        { id: 'sep-1', kind: 'sep' },
        { ...undo, id: 'quick-undo', label: 'Undo version' },
        { ...redo, id: 'quick-redo', label: 'Redo version' },
        // The tool rail's expand affordance rides the band on every tab
        // (the Manage tab carries it as a panel too), so the catalog is
        // always one click away while the rail hides behind the cockpit.
        ...((navSpine || drawerViewport) ? [
          { id: 'sep-2', kind: 'sep' },
          { id: 'quick-rail', dataTool: 'rail-expand', label: 'Tool rail', icon: 'sidebar', title: 'Expand the tool rail',
            expanded: studioShell ? browserPanel === 'studio' && (drawerViewport ? studioDrawer === 'nav' : navExpanded) : drawerViewport ? studioDrawer === 'nav' : navExpanded,
            onClick: () => studioShell
              ? toggleStudioToolRail()
              : drawerViewport ? toggleStudioDrawer('nav') : setNavExpanded(true) },
        ] : []),
      ],
    }
  }, [projectMode, projectDrawing.mode, drawingIntake, studioShell, browserPanel, openToolRail, toggleStudioToolRail, drafting, profileTabs, surfaceSlots.toolbar.profile, activeRibbonTab, navExpanded, navSpine, setNavExpanded, toggleStudioDrawer, drawerViewport, studioDrawer,
    shown, drawingState, hasVersions, canUndo, canRedo, versionBusy, running, previewing,
    drawingMutationsBlocked, historyOpen, onUndo, onRedo, onToggleHistoryTracked, layerCounts, shownLayers,
    toggleLayer, railFamilies, onRequestCatalogRun, writeLocked, canRunWrite, canBuild, entOf, ribbonTab, colorForLayer, paneOpen,
    measureActive, onToggleMeasure,
    pushViewSnapshot, lastAuthoredTool, onUseAuthored, setFamilyOpen, engineDirty])
  const ribbonClusters = (() => {
    if (!projectMode) return ribbon.clusters
    const presented = new Set()
    const projectTool = (row, fallback) => {
      const tool = { ...fallback, id: row?.name || fallback.id,
        label: row?.label || fallback.label, text: row?.label || fallback.text,
        controls: 'solar-tool-form', expanded: !!row && projectSolarRuntime.openTool === row,
        onClick: undefined }
      if (!row) return { ...tool, disabled: true, reason: PROJECT_SOLAR_APP_REASONS.project_tools_unavailable }
      if (!PROJECT_SOLAR_SUPPORTED_TOOLS.has(row.name)) {
        return { ...tool, disabled: true, reason: PROJECT_SOLAR_APP_REASONS.unsupported_form }
      }
      if (!projectSolarHostEnabled) {
        return { ...tool, disabled: true, reason: PROJECT_SOLAR_APP_REASONS.project_unavailable }
      }
      if (projectSolarRuntime.busy) return { ...tool, disabled: true, reason: REASONS.running }
      return { ...tool, disabled: false, reason: '', onClick: () => onOpenProjectSolarTool(row) }
    }
    const clusters = ribbon.clusters.map(cluster => ({ ...cluster,
      tools: (cluster.tools || []).filter(tool => tool.id !== 'solar-strings').map(tool => {
        if (typeof tool.id !== 'string' || !tool.id.startsWith('solar-')
          || tool.id === 'solar-clear-selection') return tool
        const row = projectSolarRows.find(item => item.name === tool.id)
        if (row) presented.add(row.name)
        return projectTool(row, tool)
      }),
    }))
    if (projectSolarHostEnabled && activeRibbonTab === 'solar') {
      const missing = projectSolarRows.filter(row => !presented.has(row.name))
      if (missing.length) clusters.push({ id: 'project-solar-tools', label: 'Solar', kind: 'group',
        tools: missing.map(row => projectTool(row, {
          id: row.name, label: row.name, text: row.label || row.name, size: 'small',
        })),
      })
    }
    return clusters
  })()

  // Slice 10b: the palette's action rows, read straight off `ribbon`'s own
  // view/version/rail/author fields — NOT a second ctx or a second reason
  // ladder, and not a second call to any cluster builder (appCheckoutWiring
  // "3c" pins authorCluster to exactly one call site; a second, independently
  // -built call is precisely the drift hazard that guard exists to catch).
  // Flattened across every tab (ribbon.clusters is tab-filtered); the
  // palette must find "undo" whether or not the Draw tab is on screen.
  // Catalog/layers/reference-panel tools are left out of this pass: they are
  // per-drawing dynamic data, already reachable through the tools artifact
  // index below, and folding them in here would duplicate that list rather
  // than add to it.
  const paletteActions = useMemo(() => {
    const { view, version, rail, author } = ribbon
    if (!view) return []
    const tools = [...view.tools, ...version.tools, ...rail.flatMap((c) => c.tools), ...author.tools]
    const shortcuts = byId('bar:shortcuts')
    return [
      ...tools.map((t) => ({
        id: t.id, label: t.label, icon: t.icon, kbd: null,
        disabled: !!t.disabled, reason: t.reason || '', onSelect: t.onClick,
      })),
      // The one 'bar' action honest about a real palette row (slice 10b):
      // Enter runs it, a click or tap runs it, its own kbd cap is real.
      {
        id: shortcuts.id, label: shortcuts.label, icon: shortcuts.icon, kbd: shortcuts.kbd,
        disabled: false, reason: '', onSelect: () => setShortcutsOpen(true),
      },
      {
        id: 'bar:workspace-search',
        label: 'Search projects, drawings, threads, and builds',
        icon: '',
        kbd: modChord('Shift+K'),
        disabled: false,
        reason: '',
        onSelect: () => setWorkspaceSearchOpen(true),
      },
    ]
  }, [ribbon])
  // W4e round 2: the pane's Drawing section, the document's own facts from
  // the intake (counts) and one pass over its vertices (extents). Studio
  // drafting surfaces only; null everywhere else so the dock renders as before.
  // Named apart from the version bootstrap's `drawingSummary`: a shadowing
  // name makes the build transform rename one of them and the App wiring
  // pins (src/app-wiring.test.mjs) then miss the bootstrap's pattern.
  // A hand import's id is its filename; a head copy's id is internal. The mounted drawing names only this drawing's head.
  const mountedDrawingFile = drawingName && (/\.dxf$/i.test(drawingHeaderSource(shown, activeIntake, engineDocument) || '') ? `${drawingName}.dxf` : `${drawingName}.dwg`)
  const activeDocumentIsHead = !!activeIntake && engineDocument?.documentId === activeIntake.documentId
    && holdsHeadDocument(engineDocument, REQUESTED_DRAWING_ID)
  const activeDrawingName = projectMode ? projectDrawingName
    : activeIntake ? drawingPropertyName(activeDocumentIsHead ? mountedDrawingFile : '', activeIntake.documentId)
      : shown ? mountedDrawingFile || `${projectName}.dwg` : ''
  mountedDrawingRef.current = { drawingState, requestedDrawingId: REQUESTED_DRAWING_ID,
    name: activeDrawingName, mounted: Boolean(shown) && !projectMode }
  const sourceDrawingSummary = drawingIntake?.sourceSummary
  const drawingMetadata = signedIn && !signedOut && drafting
    ? headerDrawingMetadata({ projectMode, sourceSummary: sourceDrawingSummary, projectIntake: drawingIntake, shown }) : ''
  const paneDrawingFacts = useMemo(() => {
    if (!(studioGround && drafting && drawingIntake)) return null
    const source = drawingIntake.sourceSummary
    const layers = source ? Object.keys(source.countsByLayer)
      : Array.isArray(drawingIntake.layers) ? drawingIntake.layers : []
    const polylines = source ? (source.countsByType.LWPOLYLINE || 0) + (source.countsByType.POLYLINE || 0)
      : Array.isArray(drawingIntake.polylines) ? drawingIntake.polylines.length : 0
    const inserts = source ? source.countsByType.INSERT || 0
      : Array.isArray(drawingIntake.inserts) ? drawingIntake.inserts.length : 0
    const faces = source ? source.countsByType['3DFACE'] || source.countsByType.FACE3D || 0
      : Array.isArray(drawingIntake.faces3d) ? drawingIntake.faces3d.length : 0
    return {
      // Same gate and value as the document tab and the footer.
      name: activeDrawingName,
      entities: source ? source.entityCount : polylines + inserts + faces,
      polylines,
      inserts,
      faces,
      layers: layers.length,
      layersShown: layers.filter((l) => shownLayers[l] !== false).length,
      extents: drawingExtents(drawingIntake.polylines),
      source: projectMode ? 'project drawing' : activeIntake ? 'browser drawing' : mock ? 'sample data' : 'project drawing',
      ...(!projectMode && activeIntake && engineHistory ? engineHistory : {}),
    }
  }, [projectMode, activeDrawingName, studioGround, drafting, drawingIntake, activeIntake, engineHistory, shownLayers, mock])

  // W4d Slice A: the ONE engine-session mount wraps the drawing workspace,
  // so the ribbon's engine clusters and the import pane consume the same
  // session (a second useEngineSession call is a second worker, forbidden by
  // the store's contract). ENV_CAD_EDIT is deliberately the FIRST operand so
  // a flag-off build folds the provider, the store and the worker chunk away
  // exactly as the surface's own call site does (bundleFence.test.js).
  //
  // F-3 persistence leg: live (non-mock) sessions can save edited bytes as a
  // NEW VERSION of the open drawing. The engine supplies its committed
  // parent; the server's compare-and-set still guards the race. Mock/demo
  // stays download-only, honestly.
  const engineSaveTarget = !mock && !projectMode && intake ? {
    drawingId: REQUESTED_DRAWING_ID,
    headVersion: null,
    // W4g-3b (one head): a save that carries a `plan` (the store's diff of
    // the head document, present only when the engine holds the head) goes
    // to the plan route, where the SERVER picks the commit leg and says so
    // in the receipt; a hand-imported document keeps the F-3 sidecar route.
    save: async (bytes, parent, digest, plan = null, onStatus = null) => {
      // Retained save callbacks may resume after Connect seats a drawing.
      if (localCadSnapshotRef.current) throw new Error(LOCAL_CAD_EDIT_REASON)
      const fileName = editedDrawingFileName(mountedDrawingRef.current?.name)
      // A hand import has no committed head, so fetch the chain head at save
      // time; a head document always carries its committed version.
      if (parent == null) parent = (await getDrawingVersions(false, REQUESTED_DRAWING_ID)).head
      if (localCadSnapshotRef.current) throw new Error(LOCAL_CAD_EDIT_REASON)
      // The store publishes ONLY under a live single-writer checkout (the
      // postgres authority fails closed without one — staging's exact
      // first-save refusal). Use the session's held capability when there
      // is one; otherwise take a checkout for exactly this save and release
      // it after, the same acquire→save→release discipline the acceptance
      // prover runs. A refused acquire surfaces the real holder instead of
      // the store's opaque 400.
      const held = checkout.actions.getCapability()
      // A lease taken for a save whose outcome is unknown is retained for the
      // next save of the same drawing, never re-acquired and never leaked past
      // a terminal outcome.
      const retained = pendingSavesRef.current.get(REQUESTED_DRAWING_ID)
      let acquired = null
      if (!held && retained) {
        acquired = { checkout_capability: retained.cap }
      } else if (!held) {
        acquired = await takeCheckout(REQUESTED_DRAWING_ID, 'cad-edit-save')
        if (!acquired.acquired) {
          const e = new Error('drawing is checked out by '
            + describeLockHolder(acquired.locked_by, ownHolder)
            + '. Try again when the lock clears')
          e.status = 409
          throw e
        }
      }
      const cap = held || acquired.checkout_capability
      let keepLock = false
      try {
        if (localCadSnapshotRef.current) throw new Error(LOCAL_CAD_EDIT_REASON)
        if (plan && plan.mutations) {
          return await saveDrawingVersionPlan(
            REQUESTED_DRAWING_ID, bytes, parent, digest, plan.mutations, cap, { onStatus, fileName })
        }
        return await saveEditedDrawingVersion(
          REQUESTED_DRAWING_ID, bytes, parent, digest, cap, { fileName })
      } catch (error) {
        keepLock = error?.outcomeUnknown === true
        if (acquired && keepLock) {
          pendingSavesRef.current.set(REQUESTED_DRAWING_ID, { cap, jobId: error.jobId ?? null })
        }
        throw error
      } finally {
        if (acquired && !keepLock) {
          releaseCheckout(REQUESTED_DRAWING_ID, cap).catch(() => {})
          pendingSavesRef.current.delete(REQUESTED_DRAWING_ID)
        }
      }
    },
  } : null
  const onEngineSaved = (receipt) => {
    if (receipt?.drawing_version) {
      return seatProjectDrawingPublication(workspaceController, receipt)
    }
    if (receipt?.new_version) {
      completedVersionRef.current?.(receipt.new_version, { result: {} })
    }
  }
  const engineScope = (node) => (ENV_CAD_EDIT ? (
    <EngineSessionProvider saveTarget={localCadActive ? null : projectMode ? projectEditorTarget : engineSaveTarget} onSaved={onEngineSaved} onDirtyChange={onEngineDirtyChange} onDocumentChange={setEngineDocument} onBeforeEdit={closeStartForChange} onBeforeArm={cadReview ? () => false : onBeforeArm}>
      <LocalCadEngineHold active={localCadActive} />
      {cadReview && <CancelDrawingCommand />}
      {projectMode && <ProjectDrawingEditorBridge key={session.generation} scope={projectEditorBinding} onTarget={setProjectEditorTarget} projectClient={projectSolar.projectClient} />}
      {projectMode && <ProjectDrawingEngineOpener scope={projectEditorBinding} target={projectEditorTarget} />}
      {node}
    </EngineSessionProvider>
  ) : node)
  // The profile welcome card's signed-out choice: the banner's two handlers,
  // same telemetry (the banner keeps its own inline copy, pinned by tests).
  const onGateDemo = () => {
    // P2 (pre-auth allowlisted): the stranger split at the front door.
    track('gate.choice', { choice: 'demo' })
    setMock(true)
  }
  const onGateSignIn = () => {
    // The redirect to Auth0 follows; the pagehide beacon carries this.
    track('gate.choice', { choice: 'sign_in' })
    onLogin()
  }
  const onResumeConversation = useCallback((sessionId, { scope } = {}) => {
    const href = resumeHref(scope, REQUESTED_DRAWING_ID, window.location.href)
    if (href) { window.location.assign(href); return }
    openAgentMode()
  }, [openAgentMode])
  const onOpenSearchDrawing = useCallback((drawing) => {
    if (drawing?.version_id) { selectCanonicalVersion(drawing.version_id); return }
    returnToDrawing()
  }, [selectCanonicalVersion, returnToDrawing])
  const onOpenSearchBuild = useCallback((record) => {
    if (!record) return
    const id = record.id || record.job_id
    const matchedJob = (buildsFeed.jobs || []).find((job) => job.job_id === id)
    const candidate = matchedJob || (record.lane === 'broker' || record.job_id
      ? {
          job_id: id,
          tool: record.tool || record.tool_name || record.title,
          status: record.state === 'done' ? 'complete' : (record.state || record.status),
        }
      : null)
    if (candidate && (candidate.status === 'complete' || candidate.status === 'failed')) {
      onSelectJob(candidate)
      return
    }
    setJobRailExpanded(true)
  }, [buildsFeed.jobs, onSelectJob, setJobRailExpanded])
  const searchDrawings = useMemo(() => {
    const items = []
    if (shown && activeDrawingName) {
      items.push({ drawing_id: REQUESTED_DRAWING_ID, name: activeDrawingName })
    }
    for (const version of workspace?.drawing_versions || []) {
      items.push({
        version_id: version.version_id,
        drawing_id: version.drawing_id,
        seq: version.seq,
        name: version.filename || version.name || version.drawing_id,
      })
    }
    return items
  }, [shown, activeDrawingName, workspace?.drawing_versions])
  const searchBuilds = useMemo(() => [
    ...(buildsFeed.builds || []),
    ...(buildsFeed.jobs || []),
  ], [buildsFeed.builds, buildsFeed.jobs])

  const projectCrumb = (
    <>
      {projectMode && (
        <>
          {projectSolarRuntime.canRetryReadback && !projectSolarRuntime.busy && <button type="button" className="chip-act" disabled={projectSolarRuntime.busy} onClick={projectSolarRuntime.retryReadback}>Refresh</button>}
        </>
      )}
      <div className="proj" ref={projectSwitcherRef}>
        {!profileHidesChrome('header.projects', demoEnv) && <ProjectSwitcher
          mock={mock}
          projectName={projectName}
          orgId={orgId}
          projects={projects}
          openProjectId={openProjectId}
          workspaceProject={signedIn && !signedOut && drafting || workspaceProjectState.kind !== 'drawing-only' ? workspaceProjectState : deriveWorkspaceProjectState()}
          unavailable={projectsErr}
          unavailableStatus={workspaceController.projectsErrorStatus}
          loading={projectsLoading}
          orgBusy={orgBusy}
          projectBusy={projectBusy}
          projectDraftError={workspaceController.projectDraftError}
          createRequest={projectCreateRequest}
          onCreateOrg={onCreateOrg}
          onCreateProject={onCreateProject}
          onOpenProject={onOpenProject}
          onLoadProjects={workspaceController.loadProjects}
        />}
        <span className="meta">
          {drawingMetadata
            ? drawingMetadata
            : signedIn && !signedOut && drafting && drawingLoadShown && (
              <span className="meta-loading" role="status">
                <span className="dot hollow" aria-hidden="true" />Loading drawing
              </span>
            )}
        </span>
        {mock && <span className="tag amber">Demo</span>}
      </div>
      {investorDemo && <span className="tag amber">View-only demo</span>}
      <ProjectWorkspaceControls {...projectLayout} active={!studioShell && projectLayout.active} />
    </>
  )
  const accountPanels = (
    <>
      {headerChrome.cost && <CostTransparencyPanel mock={mock} readsPaused={knownGuest} />}
      {!mock && headerChrome.accounts && (
        <ClaudeAccountPanel
          mock={mock}
          signedOut={signedOut}
          grant={grant}
          loading={grantLoading}
          busy={grantBusy}
          error={grantErr}
          open={claudeOpen}
          onToggle={setClaudeOpen}
          onLink={onLinkClaude}
          onRefresh={platformActions.loadGrant}
          onUnlink={onUnlinkClaude}
        />
      )}
      {!addonsLocked && (
        <>{!mock && !knownGuest && !signedOut && signedIn && <AddonsPanel mock={mock} orgId={orgId} open={addonsOpen} onToggle={setAddonsOpen} />}</>
      )}
    </>
  )
  const mockSwitch = devControls && (
    <label className="switch">
      <input
        type="checkbox"
        checked={mock}
        disabled={tourOn}
        onChange={(e) => setMock(e.target.checked)}
        aria-label="Use mock data (off = live backend)"
      />
      <span>Mock</span>
    </label>
  )
  let conceptBar = null
  let conceptRail = null
  if (ENV_STUDIO_CONCEPT_C) {
    const account = mock ? 'Demo' : signedIn && !knownGuest && !accountPanelsLocked ? tenantLabel : 'Guest'
    const words = (account || '').split(/[\s@._-]+/).filter(Boolean)
    const initials = (words.length > 1 ? words[0][0] + words[1][0] : words[0]?.slice(0, 2) || 'LA').toUpperCase()
    const sections = [
      ai && { id: 'ai', label: 'AI and credit', onOpen: () => ai.update({ open: true }) },
      { id: 'display-preferences', label: 'Display & preferences', onOpen: () => setDisplayPrefsOpen(true) },
      !accountPanelsLocked && { id: 'details', label: 'Details', onOpen: openSessionDetails,
        title: `Session details · plan and usage · build ${__BUILD_HASH__}` },
      canOpenCustomize && { id: 'customize', label: 'Customize', onOpen: () => setCustomizeOpen(true) },
      !mock && agentSessionId && {
        id: 'approvals', onOpen: openAgentMode, ariaLabel: `Pending approvals ${pendingApprovalCount}`,
        title: pendingApprovalsUnavailable ? 'Pending approvals could not be refreshed. Open the inbox to retry.' : 'Open pending approvals',
        label: <>Approvals
          {pendingApprovalCount > 0 && !pendingApprovalsUnavailable && <span className="dot approvals-dot" aria-hidden="true" />}
          {pendingApprovalsUnavailable && <span className="dot red approvals-dot" aria-hidden="true" />}
        </>,
      },
      integrationsVisible && (!drawerViewport || browserAssetActive) && {
        id: 'integrations', label: 'Integrations', onOpen: () => toggleStudioDrawer('integrations'),
      },
      !mock && headerChrome.cost && { id: 'cost', label: 'What Leaf costs to operate',
        onOpen: () => conceptPanelsRef.current?.querySelector('.chip-neutral')?.click() },
      !mock && headerChrome.accounts && { id: 'claude', label: 'Claude accounts', onOpen: () => setClaudeOpen(true) },
      !addonsLocked && !mock && !knownGuest && !signedOut && signedIn && {
        id: 'addons', label: 'Add-ons', onOpen: () => setAddonsOpen(true),
      },
      ticketsEnabled && { id: 'my-tickets', label: 'My tickets', onOpen: () => openTicketInbox() },
    ].filter(Boolean)
    const helpItems = [
      { id: 'docs', label: 'Docs', onOpen: () => window.open(DOCS_URL, '_blank', 'noopener,noreferrer') },
      { id: 'shortcuts', label: 'Keyboard shortcuts', onOpen: () => setShortcutsOpen(true) },
      ticketsEnabled && { id: 'report-problem', label: 'Report a problem', onOpen: openReportProblem },
    ].filter(Boolean)

    const projectAction = !mock && !profileHidesChrome('header.projects', demoEnv) && {
      id: 'projects', label: 'Projects', icon: 'M3 6h7l2 2h9v12H3z M3 10h18', onSelect: openProjects,
    }
    const builds = (!emptySidebarHidden || jobs.length || currentJob || buildQueue.builds?.length ||
      (reattaching && inflightPtr) || pendingRun || staleResults?.length) && {
      id: 'builds', label: 'Builds', icon: 'M4 5h16v14H4z M10 9l5 3-5 3z',
      active: jobRailExpanded && (!studioShell || browserPanel === 'studio'),
      onSelect: () => {
        if (studioShell) setBrowserPanel('studio')
        else if (projectLayout.active && !projectLayout.activityOpen) projectLayout.toggleActivity()
        setJobRailExpanded(true)
      },
    }
    const home = studioGround && { id: 'home', label: 'Home', current: boardVisible, onSelect: () => {
      setProjectPane(null)
      setBrowserPanel('none')
      onOpenStart()
    } }
    // Match CostMeterChip. Partial coverage only supports an observed subtotal.
    const month = meter.summary?.month
    const partial = ['partial', 'truncated'].includes(month?.coverage)
    const value = partial ? month.observed_usd : month?.coverage === 'complete' ? month.total_usd : null
    const usd = (typeof value === 'number' || (typeof value === 'string' && value.trim())) ? Number(value) : NaN
    const amount = Number.isFinite(usd) ? (usd > 0 && usd < 0.01 ? '<$0.01' : formatEstimatedUsd(usd))
      : meter.loading && !meter.summary ? 'Loading' : 'Unavailable'
    conceptBar = (
      <TopBar productLabel="Studio" homeHref="/"
        markSrcDark="/brand/leaf-automation-horizontal-on-dark.svg"
        markSrcLight="/brand/leaf-automation-horizontal-on-light.svg"
        breadcrumb={projectCrumb}
        nav={[home, projectAction, builds].filter(Boolean)}
        onOpenPalette={() => barInputRef.current?.focus()}
        credit={ai?.line ? <CreditChip {...ai.line} expanded={ai.open}
          onOpen={() => ai.update({ open: true })} /> : meter.enabled && <CreditChip amount={amount}
          label={`API spend this month${partial ? ` (${month.coverage})` : ''}`}
          tone={partial || !Number.isFinite(usd) ? 'low' : 'ok'} expanded={meterOpen}
          onOpen={() => setOpenMeterScope(meterOpen ? null : sessionProofScope)} />}
        profile={<ProfileMenu initials={initials} accountName={account} compact={drawerViewport}
          sections={sections} help={helpItems}
          legal={[
            { label: 'Terms', href: TERMS_URL },
            { label: 'Privacy', href: PRIVACY_URL },
          ]}
          footer={<>{mockSwitch}<AccountSignOut signedIn={isSignedIn()} onSignOut={sessionActions.signOut} /></>} />}
      />
    )
    conceptRail = (
      <IconRail mode="icons" groups={[
        [
          projectAction,
          boardHostsProject && { id: 'drawings', label: 'Drawings', icon: 'M5 3h10l4 4v14H5z M14 3v5h5 M8 17l3-5 2 3 2-2 2 4z',
            active: projectPane === 'material' && browserPanel === 'project',
            onSelect: () => { setProjectPane('material'); setBrowserPanel('project') } },
          builds,
        ].filter(Boolean),
        [
          drawingIntake?.layers?.length > 0 && { id: 'layers', label: 'Layers', icon: 'M2 8l10-5 10 5-10 5z M2 12l10 5 10-5 M2 16l10 5 10-5',
            onSelect: () => {
              returnToDrawing()
              flushSync(() => {
                setPaneOpen(true)
                if (drawerViewport) setStudioDrawer('plan')
              })
              const app = projectLayout.appRef.current
              const layers = Array.from(app?.querySelectorAll('.dock-section-head') || [])
                .find(button => button.textContent.startsWith('Layers'))
              if (layers?.getAttribute('aria-expanded') === 'false') flushSync(() => layers.click())
              const target = app?.querySelector('.legend-row:not(:disabled)') || layers
              target?.focus()
              target?.scrollIntoView?.({ block: 'nearest' })
            } },
          (projectMode || drawingState) && !versionBusy && { id: 'versions', label: 'Versions',
            icon: 'M3 4v6h6 M3 10a9 9 0 1 1 2 8 M12 7v5l4 2', active: projectMode ? projectPane === 'versions' && browserPanel === 'project' : historyOpen,
            onSelect: onToggleHistoryTracked },
          (!emptySidebarHidden || railFamilies.length || (catalogErr && !signedOut) || canBuild) && { id: 'tools', label: 'Tools',
            icon: 'M14 4a6 6 0 0 0-7 7l-5 6 4 4 6-6a6 6 0 0 0 8-7l-4 4-4-4z',
            active: navExpanded && (!studioShell || browserPanel === 'studio') && (toolsOpen || authorOpen),
            onSelect: () => {
              openToolRail()
              projectLayout.revealTools()
              if (catalogErr && !signedOut) setToolsOpen(true)
              else if (canBuild) setAuthorOpen(true)
            } },
        ].filter(Boolean),
        !accountPanelsLocked ? [{ id: 'settings', label: 'Settings', icon: 'M3 7h5m4 0h9M3 17h10m4 0h4 M8 4h4v6H8z M13 14h4v6h-4z',
          active: drawer?.urlKey === 'details', onSelect: openSessionDetails }] : [],
      ]} />
    )
  }
  useRouteTitle({
    scene: 'app',
    surface: activeSurface,
    project: currentProjectName,
    drawing: activeDrawingName,
    boardVisible,
    path: surfacePath,
  }, { merge: true })

  const politeAnnouncer = usePoliteAnnouncer()
  useJobPhaseAnnouncements({
    running,
    status: runStatus,
    progress: runProgress,
    result,
    error: runErr,
    toolName: selectedTool?.name || currentJob?.tool || result?.tool || null,
    currentJob,
    announce: politeAnnouncer.announce,
  })
  const drawingTitleForRegion = cleanDrawingTitle(activeDrawingName)
  const drawingCanvasLabel = drawingTitleForRegion
    ? `Drawing canvas: ${drawingTitleForRegion}`
    : 'Drawing canvas'
  const viewerPortaled = Boolean(
    studioGround && (projectMode ? projectDrawing.mode === 'ready' : (intake || solarStarter === 'open')),
  )

  return (
    // Slice 4a: THE SURFACE FRAME (site/SurfaceFrame.jsx). One wrapper both
    // scenes mount, carrying the normalized shell contract; its slots below
    // render each shared element exactly where it already stood, so this adds
    // no DOM. Local names are aliased HERE, at the call boundary, so the frame
    // never learns App's private vocabulary.
    <LiveAnnouncerProvider announce={politeAnnouncer.announce}>
    <DrawingObjectsProvider viewerRef={viewerRef}>
    <DrawingOriginBridge onChange={setResultDrawingKey} />
    <ConsoleDrawingObjects index={consoleObjectIndex} selectedHandle={selectedHandle} />
    <SurfaceFrame
      scene="console"
      mock={mock}
      activeSurface={activeSurface}
      states={surfaceStates}
      catalog={catalog}
      catalogError={visibleCatalogErr}
      workspaceProject={workspaceProjectState}
      boardPresentation={boardVisible}
      studioPresentation={Boolean(studioGround)}
      studioShell={studioShell}
      headingRef={boardHeadingRef}
      onSelect={onSelectSurface}
      onCreateProject={onCreateProjectFromDrawing}
      projectSlot={surfaceSlots.chrome.projectSlot === 'ios-surface'
        ? <IosSurface enabled={ENV_IOS_SURFACE} contract={iosContract} ship={ship} onLaunch={ship.onLaunch} />
        : null}
      session={session}
      // Slice 9b: the ladder fields the console can supply today. Entity-kind
      // rows (canvas selection) read `ctx.session`/`ctx.reach`, which live
      // inside the workspace card's own EngineSessionProvider subtree (a
      // narrower scope than this mount) — an honest, named gap rather than a
      // second provider reaching up to here; those rows read every session
      // field as undefined and answer with the ladder's own "no drawing in
      // the browser engine yet", never a fabricated availability.
      contextMenuCtx={{
        hasVersions,
        canUndo,
        canRedo,
        versionBusy: !!versionBusy,
        running: !!running,
        previewing: !!previewing,
        mutationsBlocked: !!drawingMutationsBlocked,
        onCopyObjectLink: (handle) => { void copyObjectLink(handle) },
      }}
      posture={{
        studio: !!studioGround,
        navExpanded: studioShell || navExpanded,
        onNavExpand: () => setNavExpanded(true),
        wideViewport,
        jobRailExpanded: studioShell || jobRailExpanded,
        onJobRailExpand: () => setJobRailExpanded(true),
        onJobRailCollapse: studioShell ? undefined : () => setJobRailExpanded(false),
      }}
      entitlement={{
        tier: entTier,
        entitlements,
        loading: entLoading,
        mock,
        guest: knownGuest,
        // The ONE declaration of where the gate renders. Both mounts used to
        // spell `studioGround && drafting && wideViewport` themselves: the
        // dock hosts it on a wide drafting surface, main hosts it everywhere
        // else. Unchanged, stated once.
        placement: studioGround && drafting && wideViewport ? 'docked' : 'inline',
      }}
      // Slice 6b. The scene supplies only what a scene can know: which
      // conversation is open, and what resuming another one means HERE. A
      // row for another drawing is addressed the way this shell has always
      // addressed one, `?drawing=<id>` (resumeHref); a row for the drawing
      // already on screen just opens the panel on the attached session.
      conversations={{
        activeSessionId: agentSessionId,
        onResume: onResumeConversation,
      }}
      commandBar={() => (
        <PromptBox
          value={prompt}
          onChange={onPromptChange}
          onDispatch={onDispatch}
          routing={routing}
          hintLane={hintLane}
          projectName={currentProjectName || projectName}
          inputRef={barInputRef}
          routeActive={!!route}
          hideRun={mock && tourOn && route?.tool === 'delete-marked-panel'}
          mcpDiscoveryEnabled={!mock && !knownGuest}
          liveCallsAllowed={signedIn && !mock && !knownGuest && !signedOut}
          aiControls={ai && (ai.connected || ai.budget?.source === 'free_grant' || ai.lastCost) && <>
            <ModelPicker ai={ai} compact />
            {ai.lastCost && <span role="status">Last turn {ai.lastCost}</span>}
          </>}
          starter={signedIn && !mock && !knownGuest && !signedOut && drafting ? BUILD_TOOL_STARTER : null}
          mock={mock}
          onOpenAuthor={onOpenAuthor}
          // Slice 8a round 3: the bar has no guard of its own. This is the
          // refusal the TRANSPORT raised (api.nlPrompt / converse.postMessage)
          // and the controller caught, so what is on screen is the decision
          // that was actually enforced.
          secretRefusal={secretRefusal}
          // The registry supersedes the tools-only list when it loaded (its
          // entries carry `kind`, which is what groups the picker); a failed
          // fetch falls back to exactly today's list.
          tools={registryEntries.length ? registryEntries : slashTools}
          skills={catalogSkills}
          commandActions={slashCommandActions}
          sessionId={agentSessionId}
          planMode={planMode}
          onTogglePlanMode={onTogglePlanMode}
          // Slice 10b/10c: the act-scope palette's action rows (the ribbon's
          // own live tools, a second time) and the drawing the versions
          // artifact index and the find-scope search are scoped to.
          paletteActions={paletteActions}
          onOpenShortcuts={() => setShortcutsOpen(true)}
          drawingId={REQUESTED_DRAWING_ID}
          imageAttachmentsEnabled={false}
          // W4d Slice E seating: on drafting surfaces under the studio the
          // well is the reference's one-line docked "Command:" prompt.
          // Before the ground attaches (and on every non-drafting surface)
          // the prop is false and the well renders its plain form.
          commandLine={!!studioGround && surfaceSlots.commandLine}
          armedAsk={armedPromptAsk}
          // Slice 8c: connected Link-a-service servers join the @ mounts
          // list by label, through the same mcpDiscoveryEnabled gate.
          connectedMcpServers={connectedMcpServers}
          onUploadDrawing={startComposerDrawingUpload}
          drawingUpload={composerDrawingUpload}
        />
      )}
      jobRail={{
        mock,
        jobs: buildsFeed.jobs,
        currentJob: buildsFeed.currentJob,
        inflight: inflightPtr,
        reattaching,
        onSelectJob,
        onRetryJob,
        builds: buildsFeed.builds,
        loading: buildQueue.loading && !buildQueue.loaded,
        buildFeed: { status: buildQueue.status, dropped: buildQueue.dropped, errorStatus: buildQueue.errorStatus, onRetry: buildQueue.resume },
        staleResults,
        onDismissStale: dismissStaleResult,
        pendingRun,
        onResumePendingRun,
        onDiscardPendingRun: discardPendingRun,
        hideWhenEmpty: emptySidebarHidden,
      }}
      toast={{ toast, onDone: onToastDone }}
      integrations={{
        mock,
        workspaceIntegrationsEnabled,
        workspaceTrigger: integrationsVisible && (!drawerViewport || browserAssetActive) ? {
          open: integrationsOpen, toggle: () => toggleStudioDrawer('integrations'),
        } : null,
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
        hideWhenEmpty: emptySidebarHidden,
      }}
      devices={!mock && (knownGuest || !openProjectId) ? null : {
        mock,
        projectId: openProjectId,
        devices: deviceRegistry.devices,
        loading: deviceRegistry.loading,
        busy: deviceRegistry.busy,
        error: deviceRegistry.error,
        catalog: deviceRegistry.catalog,
        catalogLoading: deviceRegistry.catalogLoading,
        catalogError: deviceRegistry.catalogError,
        onLoadCatalog: deviceRegistry.loadCatalog,
        open: linkDeviceOpen,
        onToggle: setLinkDeviceOpen,
        onEnroll: deviceRegistry.enroll,
        onRefresh: deviceRegistry.refresh,
        onCommand: deviceRegistry.command,
        onGetCommand: deviceRegistry.getCommand,
        onAudit: deviceRegistry.audit,
        onRevoke: deviceRegistry.revoke,
        onRelayToken: deviceRegistry.relayToken,
      }}
    >
    <div className="app" ref={projectLayout.appRef} data-project-workspace={!studioShell && projectLayout.active ? 'results' : undefined} data-project-tools={projectLayout.toolsOpen ? 'open' : 'closed'} data-project-activity={projectLayout.activityOpen ? 'open' : 'closed'} data-studio-transition={studioGround && phase !== 'idle' ? phase : undefined} data-drawer={studioShell && !browserAssetActive ? studioDrawer : undefined} data-studio-shell={studioShell ? 'cockpit' : undefined} data-surface={studioGround ? activeSurface : undefined} data-start-open={studioGround && startOpen ? 'true' : undefined} data-tour="shell"
      data-cad-mode={reviewFirst ? (cadReview ? 'review' : 'edit') : undefined}
      data-environment-panel={studioShell ? browserPanel : undefined}
      onClickCapture={(event) => {
        if (cadReview && event.target instanceof Element && event.target.closest('.cad-edit-workbench-ops, .cad-edit-workbench-save')) {
          event.preventDefault()
          event.stopPropagation()
          return
        }
        if (event.target instanceof Element && event.target.closest('.ribbon-tool:not(:disabled), .cockpit-quick button:not(:disabled), .cp-run:not(:disabled)')) {
          if (exitPending()) { event.preventDefault(); event.stopPropagation(); return }
          settle()
          returnToDrawing()
        }
      }}
      onChangeCapture={(event) => {
        if (event.target?.type === 'file' && Array.from(event.target.files || []).some(file => /\.(dwg|dxf)$/i.test(file.name))) stopLocalCad({ discard: true, clear: true })
        if (event.target instanceof Element && event.target.closest('.drafting-ribbon, .cockpit-quick, #cockpit-import-pane input[type="file"]')) returnToDrawing()
      }}
    >
      <DockController enabled={studioShell} projectKey={`${orgId || ''}:${openProjectId || ''}`}>
      <InviteAccept signedIn={signedIn} onAccepted={async ({ org_id }) => { adoptOrgId(org_id); await workspaceController.loadProjects() }} />
      <header className="top">
        {ENV_STUDIO_CONCEPT_C ? conceptBar : (
          <div className="mark" role="img" aria-label="Leaf Automation"><img className="mark-lockup mark-lockup-light" src="/brand/leaf-automation-horizontal-on-light.svg" alt="" aria-hidden="true" height="20" /><img className="mark-lockup mark-lockup-dark" src="/brand/leaf-automation-horizontal-on-dark.svg" alt="" aria-hidden="true" height="20" /></div>
        )}
        {studioShell && surfaceSlots.toolbar.ribbon && !cadReview && (
          <CockpitTopBand tabs={profileTabs} tab={activeRibbonTab} onTab={setRibbonTab} before={ribbon.quickBefore.map((tool) => profileLockedQuickTool(tool, demoEnv))} after={ribbon.quickAfter} />
        )}
        {ENV_STUDIO_CONCEPT_C ? (
          <div className="concept-panels" ref={conceptPanelsRef}>{accountPanels}</div>
        ) : (
          <>
            {projectCrumb}
            <div className="spacer" />
            <div className="who">
              <CostMeterChip meter={meter} open={meterOpen} onOpen={() => setOpenMeterScope(sessionProofScope)} />
              <SurfaceFrame.Integrations triggerOnly />
              <AccountSignOut signedIn={isSignedIn()} onSignOut={sessionActions.signOut} />
              {browserAssetActive && (
                <button type="button" className="chip-act browser-header-actions-toggle"
                  aria-expanded={browserHeaderActionsOpen} aria-controls="studio-header-actions"
                  onClick={() => setBrowserHeaderActionsOpen(open => !open)}>
                  Workspace actions
                </button>
              )}
              <div id="studio-header-actions" className="studio-header-actions">
                {/* Header metadata (org · tenant · tier · spend · API base) is demoted
                    behind Details -> the DT2 session drawer, per the standard. */}
                {canOpenCustomize && (
                  <button type="button" className="chip-act" onClick={() => setCustomizeOpen(true)}>Customize</button>
                )}
                {!mock && agentSessionId && (
                  <button
                    type="button"
                    className="chip-act"
                    onClick={openAgentMode}
                    aria-label={`Pending approvals ${pendingApprovalCount}`}
                    title={pendingApprovalsUnavailable
                      ? 'Pending approvals could not be refreshed. Open the inbox to retry.'
                      : 'Open pending approvals'}
                  >
                    Approvals
                    {/* S20 (F-studio-nt2-count): a dot, never a visible number, while
                        items wait; the count lives in the aria-label above. */}
                    {pendingApprovalCount > 0 && !pendingApprovalsUnavailable && <span className="dot approvals-dot" aria-hidden="true" />}
                    {pendingApprovalsUnavailable && <span className="dot red approvals-dot" aria-hidden="true" />}
                  </button>
                )}
                {!accountPanelsLocked && <button type="button" className="chip-act" onClick={openSessionDetails} title={`Session details · plan and usage · build ${__BUILD_HASH__}`}>Details</button>}
                {mockSwitch}
                {accountPanels}
              </div>
            </div>
          </>
        )}
      </header>
      {ai?.open && <AiPanel ai={ai} onOpenLocalSettings={!mock && headerChrome.accounts ? () => setClaudeOpen(true) : null} />}
      {ENV_STUDIO_CONCEPT_C && conceptRail}
      {meterOpen && <CostMeterPanel meter={meter} onClose={() => setOpenMeterScope(null)} />}

      {/* Slice 4a: the rail's DOM moved to site/NavRail.jsx byte-identically.
          Its three folds stay CONTROLLED from here, because App drives all
          three from outside the rail: seven build-lane paths call
          setAuthorOpen(true), and rTarget / anyFamilyOpen read toolsOpen and
          openFamilies to pick the R-key retry rung. A rail that owned them
          would have silently cut those wires. */}
      {seatStudioActivity(<NavRail
        activeSurface={activeSurface}
        studio={studioGround}
        navSpine={navSpine}
        railFamilies={railFamilies}
        catalogFamilyCount={catalog.families.length}
        capCount={capCount}
        catalogSource={catalog.source}
        catalogErr={catalogErr}
        signedOut={signedOut}
        hideEmptyCatalog={emptySidebarHidden}
        onRetryCatalog={loadCatalog}
        retryTarget={rTarget}
        tools={tools}
        toolsErr={toolsErr}
        onRetryTools={retryTools}
        writeLocked={writeLocked}
        writeEntitled={canRunWrite}
        running={running || !!previewing}
        selectedTool={selectedTool}
        onRequestRun={(tool, params) => onRequestCatalogRun(tool, params, null, 'catalog', { complete: true })}
        onOpenTool={setOpenTool}
        onReviseTool={onReviseAuthoredTool}
        toolsOpen={toolsOpen}
        onToggleTools={() => setToolsOpen((o) => !o)}
        openFamilies={openFamilies}
        onToggleFamily={toggleFamily}
        authorOpen={authorOpen}
        onToggleAuthor={() => {
          if (boardAuthor) { setProjectPane(null); setAuthorOpen(false) }
          else setAuthorOpen((o) => !o)
        }}
        onCollapse={() => setNavExpanded(false)}
        authorSectionRef={authorSectionRef}
        authorContent={<div ref={setAuthorSource} />}
        onAuthor={onAuthor}
        onPublish={onPublishAuthor}
        onUseAuthored={onUseAuthored}
        authorSeed={authorSeed}
        authorSignal={authorSignal}
        authorAutoSubmit={tourOn}
        authorTargetTool={authorTargetTool}
        onCancelAuthorRevision={onCancelAuthorRevision}
        authorStage={authorStage}
        onResumeAuthor={authorStage.resume}
        claudeNotLinked={claudeNotLinked}
        onLinkClaude={() => setClaudeOpen(true)}
        buildEntitled={canBuild}
      />)}

      <div className="center-col">
        <ConditionBanner />
        <main id="workspace" className="center-scroll" aria-label="Workspace" tabIndex={-1}>
        {/* Guided demo condition routes through ConditionBanner (NOT-02). */}
        {/* There is a way back IN: leaving the tour (Skip / Exit) used to be
            one-way, with a hard reload the only re-entry — forbidden on stage. */}
        {mock && !tourOn && tourAvailable.current && !studioShell && (
          <button
            type="button"
            className="chip-neutral"
            onClick={() => {
              tourStartedRef.current = true
              tourStepRef.current = 0
              setTourStep(TOUR_STEPS[0]?.id)
              track('tour.started', { entry: 'button' })
              track('tour.step_reached', { step_id: TOUR_STEPS[0]?.id })
              setTourLanded(true); setTourOn(true)
            }}
          >
            Restart guided tour
          </button>
        )}
        {autoProvisionEnabled && workspaceController.autoProvision === 'creating' && (
          <div className="card enter workspace-setup" role="status">Setting up your workspace…</div>
        )}
        {autoProvisionEnabled && workspaceController.autoProvision === 'failed' && (
          <div className="card enter workspace-setup">
            <p role="alert">{workspaceController.autoProvisionError}</p>
            <button type="button" className="btn primary" onClick={() => {
              void workspaceController.retryAutoProvision()
            }}>Retry</button>
          </div>
        )}
        {!mock && identityFailure?.scope === sessionProofScope && session.status !== 'active' && (
          <div className="card enter">
            <p role="alert">{identityFailure.message}</p>
            <button type="button" className="btn primary" onClick={() => {
              setIdentityFailure(null)
              setIntakeRetryKey(key => key + 1)
            }}>Retry</button>
            {authConfigured && <button type="button" className="btn ghost" onClick={onLogin}>Sign in</button>}
            <button type="button" className="btn ghost" onClick={() => setMock(true)}>Explore the demo</button>
          </div>
        )}
        {signedOut && (authConfigured || session.reason === 'signed_out') && !identityFailure && !profileWelcome && (
          <SignedOutGate
            onDemo={() => {
              // P2 (pre-auth allowlisted): the stranger split at the front door.
              track('gate.choice', { choice: 'demo' })
              setMock(true)
            }}
            onSignIn={authConfigured ? () => {
              // The redirect to Auth0 follows; the pagehide beacon carries this.
              track('gate.choice', { choice: 'sign_in' })
              onLogin()
            } : null}
          />
        )}
        {!boardVisible && (!mock && openProjectId ? <h1 className="home-q">{currentProjectName}</h1> : <>
        <div className="kicker">Home · one prompt, two lanes</div>
        <h1 className="home-q">What should Leaf do to <em>{projectName}</em>?</h1>
        <div className="hint">
          Try <b>count panels per layer</b>: one prompt, routed across <b>Run</b> ·{' '}
          <b>Build</b>. You confirm before anything runs, and paid actions never auto-execute.
        </div>

        </>)}

        <SurfaceFrame.Tabs />
        {surfaceSlots.ground !== 'integrations' && !boardHostsProject && !mock && openProjectId && (
          <CampaignPanel projectId={openProjectId} projectName={currentProjectName} signedIn={signedIn} authorityProvider={authorAuthorityProvider} />
        )}

        {surfaceSlots.ground !== 'integrations' && !boardHostsProject && !mock && openProjectId && (
          <WorkspaceSummary
            workspace={workspace}
            loading={wsLoading}
            error={wsError}
            errorStatus={workspaceController.workspaceErrorStatus}
            onRetry={() => onOpenProject(openProjectId)}
            selectedVersionId={canonicalVersionId}
            onSelectVersion={selectCanonicalVersion}
            onClose={onCloseProject}
          />
        )}

        {/* W4a surface grounds (site/SurfaceGrounds.jsx): under the studio
            shell the ground IS each tab's workspace — the project board for
            Browser, the device stage for iOS; CAD and Solar CAD keep the
            drawing (portaled above). ONLY through the ground portal: before
            the ground attaches on the first render none of this renders. */}
        {studioGround && createPortal(
          <SurfaceGrounds
            canApplyLayout={canOpenCustomize}
            projectId={openProjectId || null}
            session={session}
            signedIn={signedIn}
            accountScope={projectSolarAccountScope}
            occluders={STUDIO_DRAWING_OCCLUDERS}
            studioPresentation={Boolean(studioGround)}
            studioShell={studioShell}
            browserPanel={browserPanel}
            onBrowserPanel={setBrowserPanel}
            onSelectSurface={onSelectSurface}
            environmentProfiles={PRODUCT_SURFACES.filter(item => item.contract.scene === 'app' && item.contract.chrome.shell === 'cockpit' && item.contract.chrome.tab && surfaceRailState(item.id, labStatus, 'app') && !Object.hasOwn(EXTERNAL_SURFACE_LINKS, item.id) && !profileSurfaceDisclaimer(item.id, demoEnv))}
            onDescribe={() => { setTimeout(() => barInputRef.current?.focus(), 0) }}
            onEnterWorkspace={returnToDrawing}
            sampleEntry={sampleEntry}
            tourActive={mock && tourOn}
            projectRequest={projectAdoption}
            surface={activeSurface}
            boardVisible={boardVisible}
            leavingGround={leavingGround}
            startFocusRequest={startFocusRequest}
            onReturnToDrawing={drafting ? onReturnToDrawing : null}
            onCreateProject={onCreateProjectFromDrawing}
            headingRef={boardHeadingRef}
            workspaceProject={workspaceProjectState}
            actions={boardHostsProject ? {
              transferProjectId: openProjectId || '',
              transferStatus: boardTransferStatus,
              onTransferVersion: workspace && (openProjectId || drawingState?.drawing_id) ? async (raw) => {
                if (openProjectId) {
                  const state = workspaceController.getSnapshot()
                  const currentSession = session.controller.getSnapshot()
                  if (state.orgId !== orgId || state.openProjectId !== openProjectId
                    || currentSession.status !== 'active' || currentSession.generation !== session.generation) return
                  const result = selectionForProjectDrawingPreview(raw, state)
                  if (result.ok) {
                    closeStartForChange()
                    selectCanonicalVersion(result.versionId)
                    track('drawing.version_navigated', { action: 'preview' })
                    setBoardTransferStatus('Project drawing version selected.')
                  } else setBoardTransferStatus(result.message)
                  return
                }
                // A declined drop must not retire the preview already loading.
                if (boardPreviewRunRef.current?.isPending()) return
                const current = beginBoardTransfer()
                const scope = boardTransferScopeRef.current
                const result = await resolveVersionTransfer(raw, {
                  projectId: openProjectId,
                  drawingId: drawingState.drawing_id,
                  versions: workspace.drawing_versions || [],
                })
                if (!current() || boardTransferScopeRef.current !== scope) return
                if (result.ok) {
                  boardPreviewRunRef.current ??= createPreviewRunner()
                  boardPreviewRunRef.current(result.seq, (seq) => {
                    if (current() && boardTransferScopeRef.current === scope) return onPreviewVersionTracked(seq)
                  }, (message) => {
                    if (current() && boardTransferScopeRef.current === scope) setBoardTransferStatus(message)
                  })
                } else {
                  setBoardTransferStatus(result.message)
                }
              } : undefined,
              onOpenDrawing: () => setProjectPane('material'),
              onOpenPhotos: !mock && signedIn && openProjectId ? () => setProjectPane('material') : null,
              onOpenVersion: () => setProjectPane('versions'),
              onOpenJob: (job) => { setBoardJob(job); setProjectPane('jobs') },
              onOpenTool: () => setProjectPane('tools'),
              onOpenFamily: (family) => { setFamilyOpen(family.family_id, true); setNavExpanded(true); setProjectPane('catalog') },
              onOpenCapability: (capability) => setProjectPane(paneForCapability(capability)),
              onOpenSettings: paneSeats.lifecycleEligible
                ? () => setProjectPane('settings')
                : undefined,
            } : undefined}
            panel={boardHostsProject ? <>
              {labEnabled && <div className="lab-preview-destination" ref={setLabDestination} />}
              {!mock && signedIn && !openProjectId && <ProjectStartPanel
                bootstrapState={workspaceController.bootstrapState}
                projects={projects}
                projectsLoaded={workspaceController.projectsLoaded}
                projectsLoading={projectsLoading}
                openProjectId={openProjectId}
                orgId={orgId}
                projectsError={projectsErr}
                projectsErrorStatus={workspaceController.projectsErrorStatus}
                orgBusy={orgBusy}
                projectBusy={projectBusy}
                orgDraftError={workspaceController.orgDraftError}
                projectDraftError={workspaceController.projectDraftError}
                orgConflict={workspaceController.orgConflict}
                drawingMounted={Boolean(shown)}
                onCreateOrg={createWorkspaceOrg}
                onCreateProject={createWorkspaceProject}
                onOpenProject={onOpenProject}
                onLoadProjects={workspaceController.loadProjects}
                onOpenSearch={() => setWorkspaceSearchOpen(true)}
              />}
              <ProjectWorkspacePanels
                project={workspace?.project}
                workspace={workspace}
                workspaceLoading={wsLoading}
                workspaceError={wsError}
                workspaceErrorStatus={workspaceController.workspaceErrorStatus}
                onRetryWorkspace={() => onOpenProject(openProjectId)}
                pane={standaloneMounted && projectPane === 'material' ? null : projectPane}
                onSelectPane={setProjectPane}
                onBack={() => setProjectPane(null)}
                receipts={workspace?.receipts}
                shipReceipts={workspace?.ship_receipts}
                slots={{
                  material: mock || !signedIn || !openProjectId
                    ? <ProjectMaterialIntake project={null} mock={mock} artifacts={[]} />
                    : workspace ? <LiveProjectMaterialIntake
                      key={`${orgId}:${openProjectId}`}
                      project={workspace.project}
                      upload={studioUpload}
                      intake={projectMaterialIntake}
                      artifacts={workspace.drawing_artifacts || []}
                      onStartUpload={(file) => startProjectMaterialUpload(file, { origin: 'pane' })}
                      onRunArlo={onRunArloReference}
                    /> : <p>Material will be available after the project opens.</p>,
                  catalog: <ul>{railFamilies.map((family) => <li key={family.family_id}>{family.label}</li>)}</ul>,
                  conversation: <BoardPaneState pane="conversation" context={boardPaneContext}>
                    {!canConverse ? <EntitlementNotice required="converse" tier={entTier} />
                      : agentSessionId ? <div ref={setConversationDestination} />
                        : <ConversationOpening status={conversationOpening.status} onRetry={conversationOpening.retry} />}
                  </BoardPaneState>,
                  annotations: <>
                    <BoardPaneState pane="annotations" context={boardPaneContext} onOpenConversation={() => setProjectPane('conversation')}>
                      <AnnotationPaneState annotations={annotations}><div ref={setAnnotationDestination} /></AnnotationPaneState>
                    </BoardPaneState>
                    <AnnotationPinsPanel
                      controller={annotationPins}
                      objectIndex={consoleObjectIndex}
                      selectedHandle={selectedHandle}
                      hasDrawing={Boolean(annotationPins.hasScope)}
                      variant="board"
                      onAfterFrame={() => setProjectPane(null)}
                    />
                  </>,
                  authoring: <BoardPaneState pane="authoring" context={boardPaneContext}><div ref={setAuthorDestination} /></BoardPaneState>,
                  settings: paneSeats.settingsReason
                    ? <p>{paneSeats.settingsReason}</p>
                    : <div ref={setSettingsDestination} />,
                }}
                onOpenVersion={(version) => selectCanonicalVersion(version.version_id)}
                onSelectJob={setBoardJob}
                currentJob={boardJob}
                mock={mock}
              />
              {standaloneMounted && <StandaloneMaterialUpload
                upload={studioUpload}
                token={standaloneToken} pane={projectPane} selection={standaloneSelection}
                getContext={getStandaloneContext} onPolicy={publishStandalonePolicy}
                onStart={startStandalonePaneUpload} onCancel={cancelStandalonePaneUpload}
                onReady={onStandaloneReady} onBack={() => setProjectPane(null)}
              />}
              {!mock && openProjectId && (
                <CampaignPanel projectId={openProjectId} projectName={currentProjectName} signedIn={signedIn} authorityProvider={authorAuthorityProvider} />
              )}
              {!mock && openProjectId && (
                <WorkspaceSummary
                  workspace={workspace}
                  loading={wsLoading}
                  error={wsError}
                  errorStatus={workspaceController.workspaceErrorStatus}
                  onRetry={() => onOpenProject(openProjectId)}
                  selectedVersionId={canonicalVersionId}
                  onSelectVersion={selectCanonicalVersion}
                  onClose={onCloseProject}
                />
              )}
            </> : undefined}
            workspace={!mock && openProjectId ? workspace : null}
            drawing={boardDrawingFacts({ projectMode, shown, standaloneName: projectName,
              selectedVersion: projectSelectedDrawingVersion, binding: projectSolar.scope.binding,
              projectIntake: projectDrawing.intake })}
            catalog={catalog}
            mock={mock}
            iosEnabled={ENV_IOS_SURFACE}
            iosContract={iosContract}
            revision={canonicalVersionId}
            ship={ship}
            onLaunch={ship.onLaunch}
          />,
          studioGround,
        )}
        {/* Slice 2 read contract.chrome.productFrame here; slice 4a moved that
            read into the frame, which owns it for BOTH scenes now. Solar still
            renders it over the shown workspace card, today's quirk, preserved
            deliberately, not fixed. */}
        {studioShell && <div className="studio-chrome-host" data-ribbon-context={drafting ? 'drawing' : 'workspace'} ref={setStudioRibbonHost} />}
        {!studioShell && <SurfaceFrame.Frame />}
        {/* The CAD workspace hides (not unmounts) on other tabs so live
            drawing, lock, and job state survive tab switches untouched.
            Solar shows it too: that tab IS the CAD workspace on the solar
            tool set, opened inline by the tab itself (no "Open ..." button;
            operator directive 2026-09-01). */}
        {engineScope(
        <div
          className="workspace-card enter"
          style={{ '--rank': 1, display: surfaceSlots.chrome.workspaceCard ? undefined : 'none' }}
          ref={workspaceCardRef}
          id={studioGround && drafting ? 'cockpit-import-pane' : undefined}
          data-import-open={studioGround && drafting && importOpen ? 'true' : undefined}
        >
          {unreadableHead && unreadableHead.pending && (
            // The routine post-restore load: calm progress, not a failure —
            // no alert role, no retry (the load is already in flight).
            <div
              className="strip-running"
              role="status"
              data-testid="unreadable-head-lock"
              data-head={unreadableHead.head}
              data-latest={unreadableHead.latest}
              data-pending="true"
            >
              <span className="dot square" aria-hidden="true" />
              <span className="strip-sentence">{unreadableHead.message}</span>
            </div>
          )}
          {unreadableHead && !unreadableHead.pending && (
            <div
              className="strip-failed"
              role="alert"
              aria-atomic="true"
              data-testid="unreadable-head-lock"
              data-head={unreadableHead.head}
              data-latest={unreadableHead.latest}
            >
              <span className="dot red" aria-hidden="true" />
              <span className="strip-sentence">{unreadableHead.message}</span>
              <button type="button" className="chip-act" onClick={retryUnreadableHead} disabled={drawing.refreshing}>
                Retry loading
              </button>
              {unreadableHead.retryAttempts > 0 && (
                <span>Retry {unreadableHead.retryAttempts} failed. {humanizeError(unreadableHead.error)}</span>
              )}
            </div>
          )}
          <SolarFlowSeat seated={solarFlowSeated}>
          {solarOverlayStatus && (
            <p role="status" aria-live="polite" aria-atomic="true"
              className="solar-workspace-announce" data-testid="solar-graph-overlay-status">
              {solarOverlayStatus}
            </p>
          )}
          {projectMode ? (
            solarFlowSeated ? (
              <div id="solar-tool-form" ref={projectSolarWorkspaceRef} tabIndex={-1}
                style={drawerViewport ? { maxHeight: '40dvh', overflowY: 'auto', flexShrink: 0 } : undefined}>
                <ProjectStringFocus.Provider value={setProjectStringFocus}>
                  <ProjectSolarWorkspace
                    key={JSON.stringify([projectSolar.scope.authorityKey, projectSolar.scope.binding])}
                    solarBinding={projectSolar.scope.binding}
                    authorityKey={projectSolar.scope.authorityKey}
                    projectClient={projectSolar.projectClient}
                    projectCatalog={catalogState.projectCatalog}
                    isCurrent={projectSolar.isCurrent}
                    FlowRail={SolarFlowRail}
                    StepEditor={SolarStepEditor}
                    GraphForm={ProjectSolarGraphForm}
                    newProjectIntentKey={mintCorrelationId}
                    onProjectSubmit={projectSolarRuntime.onProjectSubmit}
                    onOpenCurrentDrawingVersion={async (captured, isCurrent) => {
                      const authorityKey = projectSolar.scope.authorityKey
                      const result = await openCurrentSolarDrawingVersion(
                        workspaceController, projectSolar.projectClient, captured, isCurrent)
                      if (result.ok) setSolarHeadRecovery({ binding: result.binding, authorityKey })
                      return result
                    }}
                    onEstimatePublished={(receipt, captured, isCurrent) => seatProjectDrawingPublication(workspaceController, receipt,
                      () => isCurrent() && workspaceController.getSnapshot().canonicalVersionId === captured.input_version_id)}
                    submissionSignal={projectSolarRuntime.submissionSignal}
                    openTool={projectSolarRuntime.openTool}
                    onOpenTool={onOpenProjectSolarTool}
                    onClose={onCloseProjectSolarTool}
                    busy={projectSolarRuntime.busy}
                    projectRunMemory={projectSolarRuntime.projectRunMemory}
                    projectPending={projectSolarRuntime.projectPending}
                    projectOutcome={projectSolarRuntime.projectOutcome}
                  />
                </ProjectStringFocus.Provider>
                {projectEditorBinding && (
                  <ProjectLayoutPublicationTools
                    drawingId={projectEditorBinding.drawing_id}
                    projectId={projectEditorBinding.project_id}
                    busy={!!running || projectSolarRuntime.busy}
                    projectScope={projectEditorBinding}
                    getProjectScope={() => {
                      const current = workspaceController.getSnapshot()
                      return projectEditorScope({
                        enabled: projectModeRef.current && sessionProof.current() && session.controller.getSnapshot().status === 'active',
                        orgId: current.orgId, projectId: current.openProjectId,
                        workspace: current.workspace, versionId: current.canonicalVersionId,
                      })
                    }}
                    onProjectDrawingPublished={(receipt, captured, isCurrent) => seatSolarProjectPublication(workspaceController, receipt, captured, isCurrent)}
                  />
                )}
              </div>
            ) : <p role="status" aria-live="polite">
              {projectSolarAppReason('project_unavailable')}
            </p>
          ) : (
            <>
          {ENV_CAD_EDIT && drafting && surfaceSlots.toolbar.profile === 'solar' && solarFormTool && (
            ENV_SOLAR_SETTINGS_FORM && solarSettingsFormChoice({ enabled: ENV_SOLAR_SETTINGS_FORM, mock, toolName: solarFormTool.name, context: catalogRunContext }) === 'typed' ? (
              <div id="solar-tool-form" key={solarFormTool.name} ref={solarSettingsFormRef}>
                <SolarSettingsForm
                  context={catalogRunContext}
                  readIntake={SOLAR_SETTINGS_LOADERS.readIntake}
                  readVersions={SOLAR_SETTINGS_LOADERS.readVersions}
                  checkoutHeld={heldByUs && !cadReview}
                  busy={!!running}
                  onSubmit={(params) => {
                    const armed = onRequestCatalogRun(solarFormTool, params, RIBBON_RATIONALE, 'ribbon', { complete: true })
                    settingsRunRef.current = armed?.runIntent?.intentId ? {
                      intentId: armed.runIntent.intentId,
                      drawingId: catalogRunContext.drawingId,
                      drawingVersion: catalogRunContext.drawingVersion,
                    } : null
                    setSettingsRunResult(null)
                  }}
                  onClose={() => {
                    settingsRunRef.current = null
                    setSettingsRunResult(null)
                    setSolarFormTool(null)
                  }}
                  runMessage={solarSettingsRunFeedback({ association: settingsRunResult, context: catalogRunContext })}
                />
              </div>
            ) : (
            ENV_SOLAR_SETTINGS_FORM && ['conductors', 'sizing', 'strings'].includes(solarSettingsFormChoice({ enabled: ENV_SOLAR_SETTINGS_FORM, mock, toolName: solarFormTool.name, context: catalogRunContext })) ? (
              <SolarStepEditor
                key={`${catalogRunContext?.drawingId ?? ''}:${solarFormTool.name}`}
                row={solarFormTool}
                drawingId={catalogRunContext?.drawingId ?? null}
                drawingVersion={catalogRunContext?.drawingVersion ?? null}
                projectId={catalogRunContext?.projectId ?? null}
                readIntake={SOLAR_SETTINGS_LOADERS.readIntake}
                onSubmit={(tool, params) => onRequestCatalogRun(tool, params, RIBBON_RATIONALE, 'ribbon', { complete: true })}
                onClose={() => setSolarFormTool(null)}
              />
            ) : <SolarToolForm
              key={solarFormTool.name}
              tool={solarFormTool}
              readIntake={SOLAR_SETTINGS_LOADERS?.readIntake}
              drawingId={catalogRunContext?.drawingId ?? null}
              drawingVersion={catalogRunContext?.drawingVersion ?? null}
              onSubmit={(tool, params) => onRequestCatalogRun(tool, params, RIBBON_RATIONALE, 'ribbon', { complete: true })}
              onClose={() => setSolarFormTool(null)}
            />
            )
          )}
          {ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting && surfaceSlots.toolbar.profile === 'solar' && (
            <div className="solar-flow-host">
              <SolarFlowRail
                families={catalog.families}
                familiesDrawingId={solarFlowFamiliesDrawingId}
                workspacePanelsByFlow={
                  !mock && catalogRunContext?.drawingId
                    ? SolarWorkspaceTools.workspacePanelsByFlow
                    : undefined
                }
                drawingId={catalogRunContext?.drawingId ?? null}
                openSettingsForm={ENV_SOLAR_SETTINGS_FORM && !mock && catalogRunContext?.projectId === null ? canOpenSolarSettingsForm : undefined}
                pendingTool={solarFlowPending}
                runs={solarFlowRunsFor(solarFlowRuns, catalogRunContext?.drawingId)}
                openName={solarFlowEditor?.name ?? solarFormTool?.name ?? null}
                onOpenStep={onOpenSolarFlowStep}
                onFlowChange={onSolarFlowChange}
                demo={mock || knownGuest}
                onSignIn={(mock || knownGuest) && authConfigured && !signedIn ? onLogin : undefined}
              />
              {!mock && (
                <SolarWorkspaceTools
                  drawingId={catalogRunContext?.drawingId ?? null}
                  projectId={catalogRunContext?.projectId ?? null}
                  drawingVersion={catalogRunContext?.drawingVersion ?? null}
                  flow={solarFlow}
                  checkoutHeld={heldByUs && !cadReview}
                  busy={!!running}
                  getCheckoutCapability={() => {
                    if (cadReview || refuseProjectSolar(SOLAR_SETTINGS_TOOL_NAME)) return undefined
                    return checkoutCapabilityRef.current?.()
                  }}
                  onPhysicalHeadChanged={() => loadCatalog()}
                  onDrawingVersionChanged={(...args) => {
                    if (refuseProjectSolar(SOLAR_SETTINGS_TOOL_NAME)) return false
                    return seatCompletedVersion(...args)
                  }}
                  onRunPlacement={onRunCombinerPlacement}
                  onStageSolarEdgeAccept={onStageSolarEdgeAccept}
                  catalogDigestOf={catalogDigestOf}
                />
              )}
              {solarFlowEditor && (
                <SolarStepEditor
                  key={`${catalogRunContext?.drawingId ?? ''}:${solarFlowEditor.name}`}
                  row={solarFlowEditor}
                  drawingId={catalogRunContext?.drawingId ?? null}
                  drawingVersion={catalogRunContext?.drawingVersion ?? null}
                  projectId={catalogRunContext?.projectId ?? null}
                  readIntake={SOLAR_SETTINGS_LOADERS?.readIntake}
                  retained={solarFlowRetainedRef.current.get(solarFlowEditor.name)?.drawingId === (catalogRunContext?.drawingId ?? null)
                    ? solarFlowRetainedRef.current.get(solarFlowEditor.name).values : null}
                  status={solarFlowRunStatus(solarFlowEditor.name, solarFlowPending, solarFlowRunsFor(solarFlowRuns, catalogRunContext?.drawingId))}
                  failureCode={solarFlowRunsFor(solarFlowRuns, catalogRunContext?.drawingId)[solarFlowEditor.name]?.code ?? null}
                  onSubmit={onSubmitSolarFlowStep}
                  onClose={onCloseSolarFlowStep}
                />
              )}
            </div>
          )}
            </>
          )}
          </SolarFlowSeat>
          {/* W4c-V1: the drafting ribbon — the drawing window's command
              strip, in the cockpit grammar. Studio-only (nothing renders
              before the ground attaches); tools are the ACTIVE SURFACE's fold, wired through
              the same run-decision path as the rail (source 'ribbon'). */}
          {/* Keep the band observer measuring the document row in review, without mounting edit tools. */}
          {studioShell && surfaceSlots.toolbar.ribbon && studioRibbonHost && createPortal(cadReview || coarsePhone ?
            <DraftingRibbon clusters={[]} tab={activeRibbonTab} /> :
            <DraftingRibbon
              clusters={ribbonClusters}
              tab={activeRibbonTab}
              catalogError={navSpine || (drawerViewport && studioDrawer !== 'nav') ? visibleCatalogErr : null}
              onRetryCatalog={loadCatalog}
            >
              {/* The engine's own panels (File, Draw, Modify) read the ONE
                  session through context; ENV_CAD_EDIT first so a flag-off
                  build folds them away with the provider. Always mounted so
                  the quick-access Open/Save and the operand line exist on
                  every tab; the tab picks which panels the band shows. */}
              {ENV_CAD_EDIT && drafting && (
                <EngineRibbonClusters
                  projectDownload={projectDxfDownload}
                  importOpen={importOpen}
                  onToggleImport={() => { returnToDrawing(); setImportOpen((o) => !o) }}
                  panels={activeRibbonTab === 'solar' ? ['solar-panels'] : activeRibbonTab === 'insert' ? ['file', 'block'] : activeRibbonTab === 'annotate' ? ['annotation'] : activeRibbonTab === 'draw' ? ['draw', 'modify', 'annotation', 'block', 'clipboard', 'properties', 'groups'] : activeRibbonTab === 'view' ? ['script'] : []}
                />
              )}
              {/* W4f slice B: the command line's typed words (LINE, C, MOVE ...)
                  reach the engine through this consumer; renders nothing. */}
              {ENV_CAD_EDIT && drafting && <CommandLineArmer />}
              {ENV_CAD_EDIT && studioGround && drafting && <CockpitEngineStatus importOpen={importOpen} slotId="cockpit-engine-status-slot" />}
              {ENV_CAD_EDIT && drafting && <StatusModesBridge />}
              {/* W4f slice A1: a click on the drawing answers the armed
                  prompt's point steps; while a point command is live the
                  card carries data-cockpit-picking and the console's
                  click-to-select stands aside (the Viewer callback below). */}
              {ENV_CAD_EDIT && drafting && !projectMode && (
                <CanvasPointPicker
                  viewerRef={viewerRef}
                  ground={studioGround}
                  canvasSelector=".viewer-canvas"
                  onPicking={(live) => {
                    const active = !!live
                    cockpitPickingRef.current = active
                    setCockpitPicking(active)
                    const el = workspaceCardRef.current
                    if (!el) return
                    if (active) el.dataset.cockpitPicking = '1'
                    else delete el.dataset.cockpitPicking
                  }}
                />
              )}
            </DraftingRibbon>, studioRibbonHost,
          )}
          {/* W4f slice A0: while a DXF is open in the engine, the canvas
              shows the ENGINE document through the viewer's own
              applyVersion seam (the console drawing returns on close);
              the card carries data-engine-document for the pins. */}
          {ENV_CAD_EDIT && <EngineObjectBridge active={!projectMode && !!studioGround && groundShowsDrawing(activeSurface)} intake={activeIntake} />}
          {!localCadActive && <>
          {ENV_CAD_EDIT && studioGround && (projectMode ? !!projectEditorBinding?.input_version_id : engineViewArmed) && (
            <EngineDocumentView
              viewerRef={viewerRef}
              consoleIntake={intake}
              fidelitySource={fidelitySource}
              selectedHandle={selectedHandle}
              onSelectedHandleChange={setSelectedHandle}
              registerCanvasPick={registerCanvasPick}
              registerCanvasMarquee={registerCanvasMarquee}
              onShown={(intake, history) => {
                if (projectMode) {
                  setProjectEditorEngine(intake ? { scopeKey: projectEditorKey, intake } : null)
                }
                setActiveIntake(intake)
                setEngineHistory(history ? { undoDepth: history.undoDepth, redoDepth: history.redoDepth } : null)
                if (!intake || (resultCandidate && resultCandidate.documentId !== intake.documentId)) {
                  setResultCandidate(null)
                  setOffscreenResult(null)
                }
                if (intake && history?.createdResult?.documentId === intake.documentId) {
                  setOffscreenResult(null)
                  setResultCandidate(history.createdResult)
                }
                const el = workspaceCardRef.current
                if (!el) return
                if (intake) el.dataset.engineDocument = intake.documentId
                else delete el.dataset.engineDocument
              }}
              onHidden={() => {
                if (projectMode) setProjectEditorEngine(null)
                setActiveIntake(null)
                setEngineHistory(null)
                setResultCandidate(null)
                setOffscreenResult(null)
              }}
            />
          )}
          {/* W4g-1b: the console's OWN drawing opens in the engine at
              mount (GET .../dxf), so Draw/Modify are live without an
              import; a moved head (a tool run, undo/redo, restore)
              re-opens a clean engine copy. The studio's drafting surfaces
              only (no fetch, no engine view, no card stamp outside the
              cockpit). W4g-1c:
              the public demo (mock) has no server head, so its head is
              the static /sample.dxf, the synthesis of the very intake it
              draws, at version 1; the Draw tools go live there too, and
              Save stays honestly off (no target). The opener is mounted for the whole studio so a trip to Browser or iOS keeps its one-attempt key and never re-opens the head. */}
          {ENV_CAD_EDIT && studioGround && (
            <EngineHeadOpener
              drawingId={REQUESTED_DRAWING_ID}
              enabled={!projectMode && !!studioGround && !!drafting && !!intake}
              standDown={projectMode}
              headKey={drawingState?.head ?? (mock ? 1 : null)}
              fetchDxf={!mock ? fetchDrawingDxf : DRAWING_SOURCE === 'rooftop_demo' && !isEditFixture && drawingState?.head > 1
                ? async id => mockVersions.sampleVersionDxf(await fetchSampleDxf(id), drawingState.head)
                : fetchSampleDxf}
              sourceKey={mock ? 'sample' : 'live'}
            />
          )}
          {ENV_CAD_EDIT && studioGround && (
            <SolarStarterOpener
              enabled={!mock && drawingLoad.drawingId === REQUESTED_DRAWING_ID && drawingLoad.state === 'absent' && surfaceSlots.toolbar.profile === 'solar'}
              fetchDxf={fetchSampleDxf}
              drawingSeated={drawingLoad.drawingId === REQUESTED_DRAWING_ID && drawingLoad.state === 'seated'}
              retryKey={solarStarterRetryKey}
              onStarterState={setSolarStarter}
            />
          )}
          </>}
          <div className="viewer-toolbar">
            {/* W4e: the toolbar is the reference's document-tab band. Start
                is the project board (the Browser tab, a real surface switch);
                the drawing is the active tab; + opens a DXF in the engine.

                ONE DOCUMENT, and that is on purpose, stated so nobody has to
                re-derive it: this shell has no multi-document state anywhere
                — no open-drawings collection, no per-document tab list, and
                DrawingIdentityProvider exposes a single `drawingId`. The band
                is therefore a SINGLE-document band wearing the reference's
                tab shape, not a tab strip with one tab in it. Real
                multi-document is a lane of its own (per-drawing viewer,
                checkout lease, job and converse scope, all of which are
                singular today), explicitly OUT of the P1 studio-shell pass.
                What P1 owed the reader was this sentence instead of a shape
                that implies capability the app does not have; every control
                below already names what it actually does, and none of them
                claims role="tab" or aria-selected. */}
            {studioGround && drafting && (
              <button type="button" className="doc-tab-start" onClick={onOpenStart}>Start</button>
            )}
            <div className="viewer-title" data-empty={!activeDrawingName}>
              {projectMode ? <>{projectDrawingName || 'No drawing'}</> : <>
              {/* Loading is announced in the viewer; the tab names its empty state. */}
              {activeDrawingName || 'No drawing'}
              {drawingMetadata && (
                <span className="dim">
                  {' · '}{drawingMetadata}
                  {!projectMode && !sourceDrawingSummary && shown?.inserts?.length ? ` · ${shown.inserts.length} inserts` : ''}
                  {!projectMode && !sourceDrawingSummary && shown?.faces3d?.length ? ` · ${shown.faces3d.length} faces` : ''}
                </span>
              )}
              </>}
            </div>
            <SentCopyLine mock={mock} workspace={workspace} shownDrawingId={projectMode ? projectSelectedDrawingVersion?.drawing_id : REQUESTED_DRAWING_ID} />
            {reviewFirst && activeDrawingName && (
              <>
                <button type="button" className="doc-tab-close" onClick={closeCadView}>Close</button>
                <EscCap className="doc-tab-esc" label="Close the drawing view and return to Start" onClick={closeCadView} />
                <button type="button" className="doc-tab-edit dp-focus" hidden={coarsePhone} onClick={changeCadMode}
                  disabled={coarsePhone || cadBusy || signedOut || knownGuest || localCadActive || !!previewing || demoLocked
                    || (!mock && !projectMode && lock.unknown)
                    || (projectMode && (!projectSolar.ready || (!ownsDrawing && !projectSolar.checkout.canTake)))}>
                  {cadReview ? 'Edit drawing' : 'Done editing'}
                </button>
              </>
            )}
            {!reviewFirst && studioGround && drafting && shown && (
              <button
                type="button"
                className="doc-tab-close"
                aria-label="Close the drawing view and return to Start"
                title="Close (back to Start)"
                onClick={onOpenStart}
              >
                ×
              </button>
            )}
            {ENV_CAD_EDIT && studioGround && drafting && !coarsePhone && (
              <button
                type="button"
                className="doc-tab-add"
                aria-label="Open a DXF in the browser engine"
                title="Open a DXF"
                aria-expanded={importOpen}
                aria-controls="cockpit-import-pane"
                onClick={() => { returnToDrawing(); setImportOpen((o) => !o) }}
              >
                +
              </button>
            )}
            {localCadEligible && <LocalCadConnect {...localCadStatus} onConnect={connectLocalCad} onDisconnect={() => stopLocalCad({ forget: true })} />}
            <div className="viewer-actions">
              {/* Slice 11a: the running-count badge. Renders nothing at zero
                  and where the contract declares no build card, so the idle
                  band is byte-identical; one click expands the job spine. */}
              <SurfaceFrame.Builds />
              <DrawingHeadsLine
                mock={mock}
                signedOut={signedOut}
                knownGuest={knownGuest}
                localCadActive={localCadActive}
                projectMode={projectMode}
                drawingState={drawingState}
                previewing={previewing}
                checkoutServerHead={checkout.serverHead}
                checkoutRefreshSeq={checkout.serverHeadSeq}
                workspace={workspace}
                canonicalVersionId={canonicalVersionId}
                engineDirty={engineDirty}
                engineHistory={engineHistory}
                engineDocument={engineDocument}
                onReload={async ({ projectMode: inProject, latestVersionId, serverHead, confirmedDiscard }) => {
                  if (engineDirtyRef.current && !confirmedDiscard) return
                  if (inProject) {
                    if (latestVersionId) selectCanonicalVersion(latestVersionId)
                    else await rehydrate()
                    return
                  }
                  if (previewing && drawingState?.head != null && serverHead === drawingState.head) {
                    await onBackToHeadTracked()
                    return
                  }
                  closeStartForChange()
                  const view = await drawingActions.refreshHead()
                  if (view) checkout.actions.refresh()
                }}
              />
              {/* Version-completed events surface as NT2 toasts; read-only preview routes through ConditionBanner. */}
              {reviewFirst && mock && otherHeldCheckout && <CheckoutChip checkout={otherHeldCheckout} />}
              {!mock && !signedOut && (
                projectMode ? (
                  projectSolar.ready ? (
                    <ProjectSolarCheckoutControls
                      statusOnly={reviewFirst}
                      projectClient={projectSolar.projectClient}
                      checkout={projectSolar.checkout}
                      isCurrent={projectSolar.isCurrent}
                    />
                  ) : (
                    <p role="status">
                      {projectSolarAppReason(projectSolar.scope.reason || 'scope_pending')}
                    </p>
                  )
                ) : reviewFirst && !lock.unknown ? (
                  otherHeldCheckout && <CheckoutChip checkout={otherHeldCheckout} />
                ) : (
                  <CheckoutControls
                    lockedByOther={otherHeldCheckout}
                    staleByOther={lock.staleByOther}
                    legacyByOther={lock.legacyByOther}
                    canTake={lock.canTake}
                    heldByUs={heldByUs}
                    unknown={lock.unknown}
                    readFailed={checkout.readFailed}
                    failure={checkout.failure}
                    busy={checkout.busy}
                    onTake={checkout.actions.take}
                    onRelease={checkout.actions.release}
                    onRetry={checkout.actions.refresh}
                  />
                )
              )}
              {drawingState && (
                <>
                  <button
                    className="btn ghost"
                    data-cockpit="ribbon"
                    onClick={onUndo}
                    disabled={versionBusy || running || !!previewing || drawingMutationsBlocked || !canUndo}
                  >
                    Undo
                  </button>
                  <button
                    className="btn ghost"
                    data-cockpit="ribbon"
                    onClick={onRedo}
                    disabled={versionBusy || running || !!previewing || drawingMutationsBlocked || !canRedo}
                  >
                    Redo
                  </button>
                  {versionsMounted && <div className="vh-anchor">
                    <button
                      className="btn ghost"
                      onClick={onToggleHistoryTracked}
                      aria-expanded={historyOpen}
                      disabled={versionBusy}
                    >
                      History{previewing ? ` · v${previewing.version}` : ''}
                    </button>
                    {!projectMode && historyExit.shown && (
                      <VersionHistory
                        data={history}
                        error={historyErr}
                        errorStatus={historyErrorStatus}
                        loading={historyLoading}
                        previewingVersion={previewing?.version ?? null}
                        onPreview={onPreviewVersionTracked}
                        onBackToHead={onBackToHeadTracked}
                        onClose={closeHistory}
                        onRetry={loadHistory}
                        retryKey={rTarget === 'history'}
                        exiting={historyExit.exiting}
                        mock={mock}
                        capability={checkout.actions.getCapability()}
                        onRestored={onRestoredTracked}
                        onBeforeRestore={closeStartForChange}
                        headWarning={unreadableHead}
                        mutationBlocked={drawingMutationsBlocked}
                        onUndo={onUndo}
                        undoDisabled={versionBusy || running || !canUndo}
                      />
                    )}
                  </div>}
                </>
              )}
              {isEditFixture && !cadReview && (
                <>
                  <button
                    className="btn ghost"
                    onClick={() => setPendingEdit((p) => (p ? null : pendingEditDemo))}
                    disabled={applied}
                  >
                    {pendingEdit ? 'Hide pending edit' : 'Preview pending edit'}
                  </button>
                  <button className="btn ghost" onClick={applyVersion} disabled={applied}>
                    {applied ? 'Version applied' : 'Apply version'}
                  </button>
                </>
              )}
              <button className="btn ghost" data-cockpit="ribbon" onClick={() => { pushViewSnapshot(); viewerRef.current?.fit() }}>Fit to bounds</button>
            </div>
          </div>
          {/* X1: a failed post-write viewer refresh — red row + Retry + honest
              fallback note (the completion itself already toasted plainly). */}
          {refreshFail && (
            <div className="inline-error" style={{ margin: '0 0 8px' }} role="alert" aria-atomic="true">
              <span>Could not refresh the drawing. Showing the previous version. {humanizeError(refreshFail.error)}</span>
              {refreshFail.retryAttempts > 0 && <span>Retry {refreshFail.retryAttempts} failed.</span>}
              <button type="button" className="chip-act" onClick={onRetryViewerRefresh} disabled={drawing.refreshing}>Retry</button>
              {rTarget === 'refresh' && <span className="key" aria-hidden="true">R</span>}
            </div>
          )}
          {/* cad_edit surface: ENV_CAD_EDIT is deliberately the FIRST operand
              so a flag-off build folds the whole cadedit module away (the
              module's own documented call-site contract). The engine fence
              stands: the only /cad/ contact stays engineWorker, inside
              cadedit/, never from here. */}
          {ENV_CAD_EDIT && !coarsePhone && (
            <CadEditSurface
              // F-4: the engine attribution NOTICE arrives from the tenant
              // capability contract at runtime (web source may not name the
              // engine — license fence). The session itself (and the save
              // target) come from the EngineSessionProvider wrapping this
              // workspace (W4d Slice A).
              notice={catalog?.cad_engine?.notice || ''}
              viewerRef={viewerRef}
            />
          )}
          {/* W4g-7b-03c-d: mounted unconditionally on studioGround (the dock
              rows render in both shells), the same way CadEditSurface above
              is. Portals into the cockpit-dock-properties-slot div rendered
              further down, wherever propertyRowsEl sits. */}
          {ENV_CAD_EDIT && !projectMode && !cadReview && !coarsePhone && <EngineDockProperties />}
          <div
            className="viewer-wrap"
            id={!viewerPortaled ? 'drawing-canvas' : undefined}
            role={!viewerPortaled ? 'region' : undefined}
            aria-label={!viewerPortaled ? drawingCanvasLabel : undefined}
            tabIndex={!viewerPortaled ? -1 : undefined}
          >
            {projectMode ? null : <>
            {!mock && drawingLoad.drawingId === REQUESTED_DRAWING_ID && drawingLoad.state === 'absent' && surfaceSlots.toolbar.profile === 'solar' && solarStarter === 'failed' && (
              <div className="loading-line dim" role="status">
                <span>The rooftop starter could not be opened. Retry or import a DXF.</span>
                <button className="chip-act" onClick={() => setSolarStarterRetryKey((k) => k + 1)}>Retry rooftop starter</button>
              </div>
            )}
            {/* X3 whole-pane takeover: red dot + what failed + quiet reason + Retry. */}
            {!localCadActive && <>
            {loadErr && !signedOut && (
              <div className="pane-fail" role="alert" style={{ position: 'absolute', inset: 0 }}>
                <span className="pane-fail-title"><span className="dot red" aria-hidden="true" />Couldn’t load drawing</span>
                <span className="pane-fail-reason">{drawingLoad.failure === 'permanent' ? 'This drawing could not be found or opened.' : loadErr}</span>
                {drawingLoad.failure !== 'permanent' && (
                  <button className="chip-act" onClick={() => setIntakeRetryKey((k) => k + 1)}>Retry</button>
                )}
                {/* There is always a way home: in live mode a dead backend makes
                    Retry unwinnable, so offer the same demo escape the
                    SignedOutGate already gives. */}
                {!mock && (
                  <button className="chip-act" onClick={() => setMock(true)}>Back to the demo</button>
                )}
              </div>
            )}
            </>}
            {signedOut && !localCadActive && <div className="overlay-msg">Sign in or explore the demo to load a drawing.</div>}
            {!intake && !loadErr && !signedOut && !localCadActive && drawingLoad.state === 'pending' && (
              // Indeterminate load: content-shaped pulse dot + verb, top-left —
              // the centered takeover position is reserved for failures (X3).
              <div className="loading-line dim" style={{ position: 'absolute', top: 14, left: 14 }}>
                <span className="dot live pulse" aria-hidden="true" /> Loading drawing
              </div>
            )}
            </>}
            {(projectMode ? projectDrawing.mode === 'ready' : (intake || solarStarter === 'open')) && (() => {
              // W3 one-shell: the console OWNS this element — every prop, the
              // ref, the version/undo/redo imperative path. The drawing
              // renders ONLY inside the ground layer (z0, under the floating
              // console), through the portal. Before the ground attaches on
              // the first render there is no Viewer at all: one Viewer, one
              // WebGL context, never an inline-then-portal remount (a lost
              // camera and a second context). The ground viewer goes
              // transparent so the studio void reads through.
              const viewerEl = (
                <Suspense fallback={<ViewerSkeleton />}>
                <Viewer
                  key={projectMode ? projectDrawing.drawingKey : 'standalone'}
                  drawingFidelity={drawingFidelity}
                  onLargeDrawingWarning={drawingFidelity ? setStudioLargeWarning : undefined}
                  ref={projectMode ? viewerRef : intake ? viewerRef : solarStarterViewerRef}
                  intake={projectMode ? projectDrawing.intake : intake ?? SOLAR_STARTER_EMPTY_INTAKE}
                  drawingKey={projectMode ? projectDrawing.drawingKey : consoleDrawingKey}
                  engineObservationBinding={engineObservationBinding}
                  solarOverlay={projectMode ? projectStringFocusView.overlay : solarOverlay}
                  onIntakeOverride={onViewerIntakeOverride}
                  onSceneReady={onDrawingSceneReady}
                  rotateEnabled={cadViewMode === '3d'}
                  reportCadCursor={reviewFirst}
                  colorForLayer={studioGround ? studioColorForLayer : surfaceColorForLayer}
                  paletteRevision={studioGround ? (surfaceSlots.groundMaterial.layerAccent === 'solar' ? 'solar' : 'base') : undefined}
                  stringRoutes={projectMode ? undefined : solarStringRoutes}
                  visibleLayers={shownLayers}
                  highlightHandles={projectMode ? undefined : overlay?.highlight_handles}
                  markers={projectMode ? undefined : overlay?.markers}
                  overlayPolylines={projectMode ? undefined : overlay?.polylines}
                  selectedHandle={selectedHandle}
                  // W4f slice A1: a click that answers an armed point prompt
                  // is not a selection (the picker stamps the card while a
                  // point command is live).
                  onSelectEntity={selectDrawingEntity}
                  marqueeGate={() => !annotationPins.placingPoint && !annotationUiActiveRef.current
                    && (projectMode || typeof canvasMarqueeRef.current === 'function')
                    && workspaceCardRef.current?.dataset.cockpitPicking !== '1'
                    && workspaceCardRef.current?.dataset.cockpitMeasuring !== '1'}
                  onMarqueeSelect={(handles, gesture) => {
                    if (workspaceCardRef.current?.dataset.cockpitPicking === '1'
                      || workspaceCardRef.current?.dataset.cockpitMeasuring === '1') return
                    if (projectMode) {
                      if (gesture?.subtract) {
                        if (!handles.length) return
                        setSelectedHandle(current => handles.includes(current) ? null : current)
                        viewerRef.current?.setHighlight?.(handles, { nativeHandles: true, subtract: true })
                        return
                      }
                      if (!gesture?.additive) setSelectedHandle(null)
                      viewerRef.current?.setHighlight?.(handles, { nativeHandles: true, additive: !!gesture?.additive })
                      return
                    }
                    canvasMarqueeRef.current?.(handles, { additive: !!gesture?.additive })
                  }}
                  pendingEdit={projectMode ? null : pendingEdit || writeGhost}
                  background={studioGround ? 'transparent' : undefined}
                  safeRect={studioGround ? drawingViewport : null}
                  annotationOverlay={annotationPins.hasScope ? (
                    <AnnotationPinsOverlay
                      controller={annotationPins}
                      viewerRef={projectMode ? viewerRef : intake ? viewerRef : solarStarterViewerRef}
                      objectIndex={consoleObjectIndex}
                      selectedHandle={selectedHandle}
                      safeRect={studioGround ? drawingViewport : null}
                      drawingKey={projectMode ? projectDrawing.drawingKey : consoleDrawingKey}
                      hasDrawing={Boolean(annotationPins.hasScope)}
                      onUiInteractChange={(active) => { annotationUiActiveRef.current = active }}
                    />
                  ) : null}
                />
                </Suspense>
              )
              // W4a: the drawing is the ground for CAD and Solar CAD only;
              // on Browser/iOS it stays mounted (WebGL, lock, job state
              // survive) but hidden while that surface's own ground shows.
              return studioGround
                ? createPortal(<div
                    id="drawing-canvas"
                    className="studio-ground-viewer"
                    role="region"
                    aria-label={drawingCanvasLabel}
                    tabIndex={-1}
                    hidden={effectiveGround !== 'drawing' && leavingGround !== 'drawing'}
                    data-ground-phase={leavingGround === 'drawing' ? 'leaving' : effectiveGround === 'drawing' && leavingGround ? 'entering' : undefined}
                    aria-hidden={leavingGround === 'drawing' ? 'true' : undefined}
                    inert={leavingGround === 'drawing' ? '' : undefined}
                  >{viewerEl}{largeDrawingWarning && (
                    <div role="status" data-testid="large-drawing-warning" style={{
                      position: 'absolute', top: 12, left: '50%', transform: 'translateX(-50%)',
                      zIndex: 12, maxWidth: 'min(520px, calc(100% - 24px))', padding: '6px 12px',
                      borderRadius: 6, background: 'var(--leaf-raised)',
                      border: '1px solid var(--leaf-line)', color: 'var(--leaf-ink)',
                      fontSize: 12, lineHeight: 1.4, pointerEvents: 'auto',
                    }}>{largeDrawingWarning}</div>
                  )}</div>, studioGround)
                : null
            })()}
            {/* W4c-V2: under the studio the Legend and the readout live in
                the right palette (the SAME elements - one source of truth
                for every field); otherwise (no ground yet, a narrow
                viewport, no dock) they render inline.
                Geometry is client-derived from the intake entity in place. */}
            {(() => {
              const legendEl = drawingIntake ? (
                <Legend
                  layers={drawingIntake.layers}
                  counts={layerCounts}
                  colorForLayer={surfaceColorForLayer}
                  visibleLayers={shownLayers}
                  onToggle={toggleLayer}
                  onSetVisibleLayers={setVisibleLayers}
                  lockedLayers={shownLockedLayers}
                  onToggleLock={toggleLayerLock}
                  canEdit={canEditLayers}
                  onOnlyLayer={handleOnlyLayer}
                  drawingKey={layerDrawingScope}
                />
              ) : null
              // W4g-7b-03c-d: an empty SLOT only (ENV_CAD_EDIT first, the
              // bundle-fence contract every cadedit call site uses). The real
              // <dl>, from the ENGINE'S OWN selection, portals in from
              // EngineDockProperties.jsx, a consumer mounted INSIDE the
              // provider — App itself mounts EngineSessionProvider and so
              // sits OUTSIDE it, which is why a hook read here always saw
              // null (the PR #1121 proof finding). SelectionReadout.jsx reads
              // the console's server-drawing selection, which has none of
              // these three fields, so this slot sits beside it rather than
              // inside it.
              const propertyRowsEl = ENV_CAD_EDIT && !projectMode
                ? <div id="cockpit-dock-properties-slot" className="dock-properties-slot" />
                : null
              const objectPropsEl = ENV_CAD_EDIT
                ? <EngineObjectPropertiesMount intake={drawingIntake} selectedHandle={selectedHandle} selection={selection} />
                : <ReadOnlyObjectPropertiesMount intake={drawingIntake} selectedHandle={selectedHandle} selection={selection} />
              const readoutEl = (projectMode ? projectDrawing.mode === 'ready' : intake) ? (
                <>
                  <SelectionReadout
                    selection={selection}
                    onDeselect={() => setSelectedHandle(null)}
                    onCopyLink={() => { void copyObjectLink(selection?.handle) }}
                  />
                  {objectPropsEl}
                  {propertyRowsEl}
                </>
              ) : null
              // wideViewport: <=1023px stacks the console; the dock's
              // floating placement has no home there, so the inline arm
              // (today's placement) renders instead of hiding the tools.
              // The Plan section is useful before a drawing or intake exists.
              // Keep the dock mounted on every wide drafting surface so the
              // entitlement controls never disappear in that honest-empty state.
              // Slice 2: `dockSections` (contract.rails.dock) replaces
              // `drafting` here: a surface declares its dock, or declares
              // none. paneOpen below is the SECOND gate, unchanged.
              if (cadReview) return null
              if (studioGround && dockSections && wideViewport) {
                // Closed by its own control: nothing renders here until the View
                // tab's Properties tool reopens it (the condition above stays
                // literal for the App wiring pin).
                // The authoring demo profile closes it while no drawing is open.
                return paneOpen && !(emptyDrawingHidden && !(projectMode ? projectDrawing.mode === 'ready' : intake)) ? (
                  <PropertiesDock
                    layers={legendEl}
                    selection={readoutEl}
                    geometry={selectedEntityGeometry}
                    drawing={paneDrawingFacts}
                    offscreenResult={projectMode ? null : offscreenResult}
                    onShowResult={showCreatedResult}
                    onClose={() => setPaneOpen(false)}
                    plan={<SurfaceFrame.Entitlement at="docked" />}
                  />
                ) : null
              }
              return <>{legendEl}{readoutEl}</>
            })()}
            {/* W4b cockpit: view snaps on the drawing (studio only). */}
            <DrawingNavigationTools
              viewerRef={viewerRef}
              navigationSourceRef={navigationSourceRef}
              navigation={viewNavigation}
              layerPanelProps={drawingIntake ? {
                layers: drawingIntake.layers,
                counts: layerCounts,
                colorForLayer: surfaceColorForLayer,
                visibleLayers: shownLayers,
                onToggle: toggleLayer,
                onSetVisibleLayers: setVisibleLayers,
                lockedLayers: shownLockedLayers,
                onToggleLock: toggleLayerLock,
                canEdit: canEditLayers,
                onOnlyLayer: handleOnlyLayer,
                drawingKey: layerDrawingScope,
              } : null}
            />
            {studioGround && groundShowsDrawing(activeSurface) && <CadOverview viewerRef={viewerRef} />}
            {studioGround && (projectMode ? projectDrawing.mode === 'ready' : intake) && groundShowsDrawing(activeSurface) && (
              <ViewCluster
                viewerRef={viewerRef}
                onFit={fitWithHistory}
                canBack={viewHistorySize > 0}
                onBack={viewBack}
                onUp={viewUp}
                measureActive={measureActive}
                onToggleMeasure={onToggleMeasure}
                announcement={viewAnnouncement}
              />
            )}
            {canMeasureDrawing && (
              <ViewerMeasure
                active={measureActive}
                onActiveChange={setMeasureActive}
                ground={studioGround}
                viewerRef={viewerRef}
                intake={drawingIntake}
                visibleLayers={shownLayers}
                canvasSelector=".viewer-canvas"
              />
            )}
          </div>
        </div>,
        )}

        <div className="environment-activity-fallback" ref={setActivityFallback} />
        <PersistentSeat destination={studioShell ? studioActivityHost : activityFallback}>
        <div className="result-block enter" style={{ '--rank': 2 }} ref={resultBlockRef}>
          <DrawingDependencyReport key={resultDrawingKey}
            report={(projectMode ? projectDrawing.intake : intake)?.dependency_report} />
          <ResultPanel
            navigation={viewNavigation}
            running={running}
            runStatus={runStatus}
            runProgress={runProgress}
            runElapsedMs={runElapsedMs}
            error={runErr}
            result={shownResult}
            tool={selectedTool}
            onSelectModuleSet={selectedTool?.name === 'count-modules' &&
              result?.origin?.drawingKey && result.origin.drawingKey === resultDrawingKey
              ? (setIds, region) => onRequestCatalogRun(selectedTool, {
                set_ids: setIds,
                ...(region ? { region: region } : {}),
              }, null, 'catalog', { complete: true })
              : undefined}
            onRetry={onRetry}
          />
          {/* Quiet Details -> the run's DT2 provenance drawer (receipt area). */}
          {result && !running && (
            <div className="result-details-row">
              <button type="button" className="chip-act" onClick={openRunDetails}>Details</button>
            </div>
          )}
        </div>

        </PersistentSeat>
        {/* Agent tier (wire §11): the conversational surface for this drawing's
            session. LIVE only — never rendered in mock. 'race' keeps the chip
            primary; taking the chip unmounts this (onRun) without cancelling
            the server-side turn. */}
        {/* T1 operator decision card. Rendered whenever this session has a
            pending overlay, independent of agentMode: a proposal outlives the
            panel that produced it, and an operator who dismissed the panel
            must still be able to decide. */}
        {!mock && themeOverlay.pendingProposalId && (
          <OverlayDecisionCard
            proposal={{ proposal_id: themeOverlay.pendingProposalId,
                        tokens: themeOverlay.tokens }}
            documentVersion={themeOverlay.documentVersion}
            onDecide={(proposalId, opts) => themeOverlay.decide(proposalId, opts)}
          />
        )}

        <div ref={setAnnotationSource} />
        {annotationEnabled && annotations.annotation && paneSeats.annotationTarget && createPortal(
          <AnnotationDecisionCard
            annotation={annotations.annotation}
            busy={annotations.busy}
            error={annotations.error}
            confirmation={annotations.confirmation}
            onPreview={annotations.preview}
            onAccept={annotations.accept}
            onReject={annotations.reject}
            onRetry={annotations.retry}
            onUndo={annotations.undo}
          />,
          paneSeats.annotationTarget,
        )}

        <PersistentSeat destination={studioShell ? studioActivityHost : activityFallback}>
        <div ref={setConversationSource} />
        {paneSeats.conversationMounted && (() => {
          const chatTarget = transcriptDestination === 'dock' ? commandTranscriptHost : paneSeats.conversationTarget
          const converseEl = (
            <ConversePanel
              costMeterEnabled={meter.enabled}
              onTurnSettled={meter.onTurnSettled}
              onTurnStopped={onTurnStopped}
              sessionId={agentSessionId}
              ticketsEnabled={ticketsEnabled}
              onReportTicket={ticketsEnabled ? openTickets : null}
              projectContext={conversationProjectContext}
              userTurns={agentTurns}
              onCatalogChanged={refreshCatalog}
              consumeCatalogPublication={catalogController.consumeCatalogPublication}
              onHostTestResult={onHostTestResult}
              drawingFidelity={drawingFidelity}
              authorDrawing={authorDrawing}
              selectedHandle={drawingFidelity ? selectedHandle : null}
              onDismiss={() => { clearAgentMode(); if (boardConversation) setProjectPane(null) }}
              onNewConversation={startNewConversation}
              onLinkClaude={() => setClaudeOpen(true)}
              onAttachJob={onAttachAgentJob}
              onJobLinked={refreshJobs}
              onBeforeWriteApproval={closeStartForChange}
              prepareApprovedProjectRun={prepareApprovedProjectRun}
              canonicalProjectWriteTools={PROJECT_SOLAR_SUPPORTED_TOOLS}
              engineDirty={engineDirty}
              onUploadDrawing={startComposerDrawingUpload}
              drawingUpload={composerDrawingUpload}
            />
          )
          return studioShell ? (
            <DockPanel
              panelId="chat"
              title="Assistant"
              detectStop
              dockTarget={chatTarget ?? null}
              hostHidden={!chatTarget || (transcriptDestination !== 'dock' && !boardConversation && browserPanel !== 'studio')}
              id="conversation"
              role="region"
              ariaLabel="Conversation"
              tabIndex={-1}
            >
              {converseEl}
            </DockPanel>
          ) : (
            <PersistentSeat
              destination={chatTarget}
              id="conversation"
              role="region"
              ariaLabel="Conversation"
              tabIndex={-1}
            >
              {converseEl}
            </PersistentSeat>
          )
        })()}

        <div ref={setAuthorFallback} />
        {labEnabled && (
          <PersistentSeat destination={labDestination}>
            <Suspense fallback={<div role="status" aria-live="polite">Loading Lab widgets…</div>}>
              <LabWidgetsPreview context={labContext} />
            </Suspense>
          </PersistentSeat>
        )}
        {paneSeats.authorMounted && (
          <PersistentSeat destination={paneSeats.authorTarget}>
            <AuthorPanel
              onAuthor={onAuthor}
              planHandoff={authorPlanHandoff}
              onStageSettled={onTourAuthorSettled}
              onPublish={onPublishAuthor}
              onUseAuthored={onUseAuthored}
              seed={authorSeed}
              seedSignal={authorSignal}
              seedAutoSubmit={tourOn}
              targetToolName={authorTargetTool}
              onCancelRevision={onCancelAuthorRevision}
              stageActivity={authorStage}
              onResumeAuthor={authorStage.resume}
              notLinked={claudeNotLinked}
              onLinkClaude={() => setClaudeOpen(true)}
              buildEntitled={canBuild}
            />
          </PersistentSeat>
        )}

        {ENV_LIFECYCLE_UI && paneSeats.lifecycleEligible && (
          <PersistentSeat key={openProjectId} destination={paneSeats.settingsTarget}>
            <ProjectLifecyclePanel
              projectId={openProjectId}
              projectName={currentProjectName}
              onProjectDeleted={onLifecycleProjectDeleted}
              getShareUrl={() => buildCurrentShareUrl({ includeLivePose: true })}
            />
          </PersistentSeat>
        )}

        </PersistentSeat>
        {/* Studio drafting surfaces host it in the dock (see the dock's Plan
            section); everywhere else it renders here, unchanged. Slice 4a: the
            choice is the frame's `entitlement.placement`, declared once. */}
        {(!studioShell || drafting) && <SurfaceFrame.Entitlement at="inline" />}
        </main>

        <div
          className="bar-dock"
          id={!paneSeats.conversationMounted ? 'conversation' : undefined}
          role="region"
          aria-label={paneSeats.conversationMounted ? 'Command bar' : 'Conversation'}
          tabIndex={!paneSeats.conversationMounted ? -1 : undefined}
        >
          <div className="command-transcript-host" data-testid="command-transcript-host" ref={setCommandTranscriptHost} />
          {boardVisible && <p className="start-board-gloss">{START_BOARD_COPY.gloss}{mock && <> {START_BOARD_COPY.mockGloss}</>}</p>}
          {/* W4e slice H: the engine's command prompt ("LINE  Specify first
              point:") portals here, the line above the command input, on the
              studio's drafting surfaces (empty otherwise). */}
          {studioGround && drafting && <div id="cockpit-prompt-slot" className="cockpit-prompt-slot" />}
          {/* SB3 state strips ride above the well: running / failed. Decisions
              (the route) attach as resolver rows / decision strips below. */}
          {running && (
            <RunningJobStrip jobId={currentJobId} runProgress={runProgress} runStatus={runStatus}
              toolName={selectedTool?.name} runElapsedMs={runElapsedMs} onStop={onStopRun} />
          )}
          {(runErr || routeErr) && (
            <div className="strip-failed enter" role="alert">
              <span className="dot red" aria-hidden="true" />
              <span className="strip-sentence">
                {routeErr
                  ? routeErrorText(routeErr)
                  : runErr}
                <span className="dim"> · your last good result is unchanged</span>
              </span>
              {(routeErr || !requiresReconciliation(runErr)) && <>
                <button
                  type="button"
                  className="chip-act"
                  onClick={routeErr ? onDispatch : onRetry}
                >
                  Retry
                </button>
                <span className="key">R</span>
              </>}
            </div>
          )}
          {/* Agent-tier ongoing advisories route through ConditionBanner (NOT-02). */}
          <RoutePanel
            guidedSample={mock && tourOn}
            route={route}
            tools={tools}
            running={running || !!previewing}
            writeLocked={writeLocked}
            writeEntitled={canRunWrite}
            onConfirmIntent={onConfirmCatalogRun}
            onPickAlternative={onPickAlternative}
            onOpenAuthor={onOpenAuthor}
            onDismiss={ENV_SOLAR_FLOW_RAIL ? onDismissSolarFlowRoute : dismissRoute}
          />
          {/* Slice 4a: the command well is the frame's `commandBar` render
              prop (declared at the SurfaceFrame call above), so slice 5 has one
              seat to unify. The element and its props are unchanged. Slice 8a
              round 3 wires secretRefusal at that same declaration (the bar has
              no guard of its own; the transport raises the refusal), not here. */}
          {reviewFirst
            ? <div className="cad-command-host" ref={setCadCommandHost} />
            : <SurfaceFrame.CommandBar />}
          {ENV_CAD_EDIT && studioGround && drafting && <div id="cockpit-engine-status-slot" />}
        </div>

        {/* The golden path's payoff (result numbers) and the running strip are
            both silent to a screen reader. One PERMANENTLY-mounted polite region
            announces the mutation; styles inline because no .sr-only utility
            exists in the sheet. */}
        <LiveRegion role="status" atomic visuallyHidden={HIDE_WITH_STYLE}>
          {politeAnnouncer.announcement}
        </LiveRegion>

        <SurfaceFrame.Toast />
        <SurfaceFrame.ContextMenu />
      </div>

      {/* The right rail column (aside.rail's grid seat, styles.css). Slice 6b
          moved the conversation list here (off the ground: it used to mount
          inside <main>, in the same normal-flow subtree as the workspace
          card, where the studio pointer chain's `main.center-scroll > *`
          restore made its painted head a click shield over the card window —
          e2e receipt one-shell-mount.spec.mjs "the pointer chain punches
          through"). Gate is the contract, not a surface literal, and not
          `agentMode` — the list is how you get BACK to a conversation, so
          hiding it until one is open would hide it exactly when it is
          needed. It stacks ABOVE the job monitor rather than inventing a
          second layout: `.rail-stack` takes over the grid seat `aside.rail`
          held alone, the list gets a bounded, scrollable share of it, and the
          job monitor keeps its own spine/expand posture untouched
          (W4d Slice D: 44px spine on drafting surfaces, full rail
          otherwise). Slice 13a: JobInbox joins the same column below the
          job monitor; it renders whenever the job rail slot would (the same
          `frame.jobRail` gate, read off the frame, see SurfaceFrame.Inbox).
          Slice 11a (merged, #1013) is already the rail's own row content:
          BuildQueueCard renders per-record inside SurfaceFrame.JobRail
          (components/JobRail.jsx), not as a separate sibling here. */}

      {studioShell && (
        <div className={integrationsVisible ? 'studio-drawer-tabs has-integrations' : 'studio-drawer-tabs'} role="group" aria-label="Workspace panels">
          <button type="button" aria-expanded={studioDrawer === 'nav'} onClick={() => toggleStudioDrawer('nav')}>Catalog</button>
          <button type="button" aria-expanded={studioDrawer === 'jobs'} onClick={() => toggleStudioDrawer('jobs')}>Jobs</button>
          <button type="button" aria-expanded={studioDrawer === 'result'} onClick={() => toggleStudioDrawer('result')}>Result</button>
          <button type="button" aria-expanded={studioDrawer === 'plan'} onClick={() => toggleStudioDrawer('plan')}>Plan</button>
          {integrationsVisible && <button type="button" aria-expanded={integrationsOpen}
            onClick={() => toggleStudioDrawer('integrations')}>Integrations</button>}
        </div>
      )}
      {/* The authoring demo profile's signed-out first screen: one card over
          the canvas instead of the banner and the empty-canvas line. Portaled
          to the body, because the workspace card's enter animation would
          trap a fixed card inside it. */}
      {profileWelcome && signedOut && !identityFailure && !localCadActive && studioGround && groundShowsDrawing(activeSurface)
        && createPortal(<ProfileWelcome onSignIn={authConfigured ? onGateSignIn : null} onDemo={() => {
          onGateDemo()
          // Straight into the demo drawing, past the workspace chooser.
          setSampleEntry((current) => ({ request: (current?.request || 0) + 1, profile: committedSurfaceRef.current }))
        }} />, document.body)}
      {/* The authoring profile's non-blocking guide dock (lazy chunk, no modal). */}
      {demoEnv.demoProfile === 'authoring' && !signedOut && !tourOn && !identityFailure && !localCadActive && studioGround && groundShowsDrawing(activeSurface)
        && createPortal(
          <Suspense fallback={null}>
            <AuthoringGuideDock
              active
              hasDrawing={Boolean(shown)}
              onOpenSample={() => setSampleEntry((current) => ({ request: (current?.request || 0) + 1, profile: committedSurfaceRef.current }))}
              onPrefillPrompt={onPromptChange}
            />
          </Suspense>,
          document.body,
        )}
      <div className="rail-stack"
        id={studioShell ? 'project-workspace-activity' : undefined}
        role={studioShell ? 'region' : undefined}
        aria-label={studioShell ? 'Studio sidebar' : undefined}
        hidden={studioShell && browserPanel !== 'studio'}
        inert={studioShell && browserPanel !== 'studio' ? INERT_VALUE : undefined}
        aria-hidden={studioShell && browserPanel !== 'studio' ? 'true' : undefined}>
        {studioShell && <>
          <div className="browser-panel-heading"><strong>Studio</strong><button id="browser-studio-close" type="button" onClick={() => {
            setBrowserPanel('none')
            document.querySelector('.environment-strip button[aria-controls="project-workspace-activity"]')?.focus()
          }}>Close Studio</button></div>
          <div className="environment-activity-host" ref={setStudioActivityHost} />
          <SurfaceFrame.Frame />
        </>}
        {!mock && !knownGuest && <SurfaceFrame.Conversations />}
        {studioShell ? (
          <DockPanel
            panelId="builds"
            title="Builds"
            detectEmpty
            hostHidden={browserPanel !== 'studio'}
          >
            <SurfaceFrame.JobRail />
          </DockPanel>
        ) : (
          <SurfaceFrame.JobRail />
        )}
        <SurfaceFrame.Inbox />
        {/* Standardization slice 8c: the Link-a-service drawer sits in the
            rail column beside the job monitor, never inside <main>'s
            overlay-card region — the same #1029 lesson the conversation
            list note above already states for this column. */}
        <SurfaceFrame.Integrations />
      </div>
      {integrationsOpen && <IntegrationsPanel enabled account={integrationAccount} workspace={tenant}
        entitled={entitlements?.entitlements?.link_service === true} onClose={() => setStudioDrawer('none')} />}
      {integrationsVisible && currentJobId && currentJob?.status === 'approval_required'
        && <JobIntegrationApproval key={JSON.stringify([integrationAccount, tenant, currentJobId])}
          jobId={currentJobId} workspace={tenant} account={integrationAccount} />}

      <footer className="foot-bar" data-checkout-instance={checkout.instanceId} data-controller-instance={workspaceInstanceId}>
        {reviewFirst ? (
          <DraftingStatus
            ground={studioGround}
            viewerRef={viewerRef}
            review={cadReview}
            commandLine={cadCommandHost && createPortal(<SurfaceFrame.CommandBar />, cadCommandHost)}
            modes={<SurfaceFrame.Cockpit />}
            localCad={localCadStatus}
            eligible={localCadEligible}
            onConnect={connectLocalCad}
            onDisconnect={() => stopLocalCad({ forget: true })}
          />
        ) : <>
        {/* P1: on the studio's drafting surfaces the bar is three REGIONS —
            documents, our honesty band, the drawing instruments — each a real
            element, so the boundary between a coordinate readout and a build
            hash is a region edge and not one more cell in a strip. `footRegions`
            is the ONE gate; off, every FootRegion is a fragment and this
            footer's DOM is the flat strip. */}
        <FootRegion on={footRegions} name="docs">
        {/* W4e: on the studio's drafting surfaces the status bar opens with
            the reference's Model tab, the drawing's name, and + (the project
            board). Every other surface: nothing here. */}
        {studioShell && (drafting ? (
          <StatusTabs name={activeDrawingName} onStart={onOpenStart} />
        ) : (
          <span className="cockpit-status-tabs" data-testid="cockpit-status-tabs">
            <span className="foot-model-tab">{surfaceSlots.ground === 'device-stage' ? 'Revision' : 'Project'}</span>
            <span className="foot-doc-tab">{surfaceSlots.ground === 'device-stage'
              ? canonicalVersionId || 'No approved revision'
              : workspaceProjectState.kind === 'project' ? workspaceProjectState.label : 'No project open'}</span>
          </span>
        ))}
        </FootRegion>
        <FootRegion on={footRegions} name="system">
        {/* Traversal left: a named "← Parent" link while a project is open. */}
        {!mock && openProjectId && (
          <button type="button" className="chip-act" onClick={onCloseProject}>← All projects</button>
        )}
        {/* Real statuses get the 6px dot + tinted sentence-case word; counts and
            spend are muted metadata (green is reserved for genuine states). */}
        <ServiceStatus mock={mock} health={health} healthError={healthError} authRequired={authRequired} />
        {/* One census per surface: under the studio the footer counts the same surface-scoped families the rail shows. */}
        <span className="dim">Tools: {studioGround ? railFamilies.reduce((n, f) => n + f.capabilities.length, 0) : capCount} available · Plan: {planLabel(gateTier) || gateTier}</span>
        {!mock && !knownGuest && signedIn && !accountPanelsLocked && (
          <button type="button" className="chip-act" onClick={openSessionDetails} aria-haspopup="dialog">
            Usage{Number.isSafeInteger(usage?.today?.runs) && ` · ${usage.today.runs} ${usage.today.runs === 1 ? 'run' : 'runs'} today`}
          </button>
        )}
        {mock && !tourOn && tourAvailable.current && studioShell && (
          <button
            type="button"
            className="chip-neutral"
            onClick={() => {
              tourStartedRef.current = true
              tourStepRef.current = 0
              setTourStep(TOUR_STEPS[0]?.id)
              track('tour.started', { entry: 'button' })
              track('tour.step_reached', { step_id: TOUR_STEPS[0]?.id })
              setTourLanded(true); setTourOn(true)
            }}
          >
            Restart guided tour
          </button>
        )}
        <span style={{ marginLeft: 'auto' }}>Build <span style={{ fontFamily: 'var(--font-mono)' }}>{__BUILD_HASH__.slice(0, 7)}</span></span>
        </FootRegion>
        {/* The drawing instruments, anchored at the right edge like the
            reference's. They moved BELOW the build hash in the DOM so the
            regions read left-to-right without a single `order:` — and that
            move is a no-op off the studio, where both render null (the
            CockpitStatus gate below, and SurfaceFrame.Cockpit's own
            posture.studio gate). */}
        <FootRegion on={footRegions} name="instruments">
        {/* W4b cockpit: live cursor coordinates, scale, counts, selection
            (studio only; DOM-written at rAF rate, never React state). */}
        {studioGround && groundShowsDrawing(activeSurface) && (
          <CockpitStatus ground={studioGround} viewerRef={viewerRef} shown={drawingIntake}
            canvasIntake={solarOverlayCanvasIntake(viewerOverride, projectMode ? projectDrawing.intake : intake ?? SOLAR_STARTER_EMPTY_INTAKE)}
            selectedHandle={selectedHandle} canvasSelector=".viewer-canvas" />
        )}
        {/* W4e: ORTHO and OSNAP real through StatusModesBridge; the rest honestly off, plus fullscreen. */}
        <SurfaceFrame.Cockpit />
        </FootRegion>
        </>}
      </footer>

      {opsExit.shown && <OpsDrawer onDismiss={() => setOpsDismissed(true)} exiting={opsExit.exiting} />}

      {signedIn && customizeExit.shown && <CustomizePanel tenant={tenant} onDismiss={() => setCustomizeOpen(false)} exiting={customizeExit.exiting} />}

      {/* Details stays over the events list; the header control closes it. */}
      <DetailsDrawer data={sessionDetails} onClose={() => setDrawer(null)} />

      <ShortcutSheet
        open={shortcutsOpen}
        onClose={() => setShortcutsOpen(false)}
        onOpenTickets={ticketsEnabled ? () => openTickets(null) : null}
        ticketReadyCount={ticketsEnabled ? ticketReadyCount : 0}
      />
      <DisplayPreferencesDialog
        open={displayPrefsOpen}
        onClose={() => setDisplayPrefsOpen(false)}
      />
      <WorkspaceSearchDialog
        open={workspaceSearchOpen}
        onClose={() => setWorkspaceSearchOpen(false)}
        mock={mock}
        signedIn={signedIn && !knownGuest && !signedOut}
        projects={projects}
        drawings={searchDrawings}
        builds={searchBuilds}
        onOpenProject={onOpenProject}
        onOpenDrawing={onOpenSearchDrawing}
        onResumeConversation={onResumeConversation}
        onOpenBuild={onOpenSearchBuild}
      />
      <DirtyLeavePrompt prompt={pendingLeave} onChoice={onLeaveChoice} />
      <TicketInbox
        key={tenant || 'none'}
        ref={ticketInboxRef}
        enabled={ticketsEnabled}
        onReadyCountChange={setTicketReadyCount}
      />
      <StudioHelpHost
        signedIn={signedIn && !signedOut}
        mock={mock}
        knownGuest={knownGuest}
        tourOn={tourOn}
        identityFailure={Boolean(identityFailure)}
        investorDemo={investorDemo}
        authoringProfile={demoEnv.demoProfile === 'authoring'}
        accountScope={projectSolarAccountScope}
        hasProject={Boolean(openProjectId)}
        hasAskedAssistant={Boolean(agentTurns.length > 0 || route)}
        hasDrawing={Boolean(drawingIntake)}
        localCadStatus={localCadStatus}
        localCadActive={localCadActive}
        localCadEligible={localCadEligible}
        onConnectLocalCad={connectLocalCad}
        showToast={showToast}
        onOpenShortcuts={() => setShortcutsOpen(true)}
      />
      <ProjectSourceCandidateReview controller={projectSource} />

      {/* M5: the ?demo=tour walkthrough. Mock-only — the tour drives real mock
          handlers, so it must never point at a live/paid backend. */}
      {mock && tourOn && (
        <DemoTour
          // Slice 4b: the console's declared anchors for this surface (step id
          // -> data-tour id). TOUR_STEPS is untouched; the contract carries it.
          steps={demoSteps}
          anchors={surfaceSlots.tourAnchors?.console ?? null}
          onCannedPrompt={onCannedPrompt}
          onIndexChange={onTourStepChange}
          onExit={onTourExit}
          decisionVisible={route?.tool === 'delete-marked-panel'}
          landed={tourLanded && !running && !routing}
          busy={running || routing}
          result={tourEdit && tourEdit.intake === shown ? tourEdit.envelope : result}
        />
      )}
      {/* Lane E operator console entry: renders nothing unless a single
          probe of GET /api/operator/sessions says the operator surface is
          mounted (LEAF_OPERATOR_ENABLED=1) AND this caller holds a grant.
          Tenant deployments never see it and never re-probe.
          The demo has no operator grant, so the probe would only produce the 404 the campaign counted. */}
      {!mock && !knownGuest && signedIn && <OperatorEntry />}
      {ENV_STUDIO_CONCEPT_C && signedIn && session.status === 'active' && !mock && !knownGuest
        && !signedOut && !investorDemo && !serviceState().mode && (
          <TermsAcceptance key={`${session.tokenRevision}:${org}`} onSignOut={sessionActions.signOut} />
        )}
      </DockController>
    </div>
    </SurfaceFrame>
    </DrawingObjectsProvider>
    </LiveAnnouncerProvider>
  )
}
