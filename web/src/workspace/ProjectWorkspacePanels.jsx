import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { captureScrollState, restoreScrollState } from '../components/DockController.jsx'
import JobRail from '../components/JobRail.jsx'
import ReportComparison from './ReportComparison.jsx'
import ResultJsonDownload from '../components/ResultJsonDownload.jsx'
import { savedReportBinding, UNVERIFIED_REPORT_VERSION } from '../lib/savedReport.js'
import ReceiptPanel, { deepRedact } from '../projects/ReceiptPanel.jsx'
import ShipReceipts from '../ios/ShipReceipts.jsx'
import ProjectMaterialIntake from './ProjectMaterialIntake.jsx'
import { describeListState } from '../fetchBudget.js'
import '../site/projectBoard.css'

export const BOARD_PANE_REASONS = Object.freeze({
  conversationDemo: 'Conversation is unavailable in this offline demo.',
  annotationsDemo: 'Annotations are unavailable in this offline demo.',
  authoringDemo: 'Tool authoring is unavailable in this offline demo.',
  signIn: 'Sign in to use this pane.',
  project: 'Open a project to use this pane.',
  drawing: 'Mount a drawing to view annotations.',
  session: "Open Conversation to start this project's session.",
  opening: 'Opening conversation.',
  failed: 'Conversation could not be opened.',
  loading: 'Loading annotations.',
  empty: 'No annotations yet.',
})

export function boardPaneReason(pane, { mock, signedIn, projectId, drawingId, sessionId }) {
  if (mock) return BOARD_PANE_REASONS[`${pane}Demo`]
  if (!signedIn) return BOARD_PANE_REASONS.signIn
  if (!projectId) return BOARD_PANE_REASONS.project
  if (pane === 'annotations' && !drawingId) return BOARD_PANE_REASONS.drawing
  if (pane === 'annotations' && !sessionId) return BOARD_PANE_REASONS.session
  return null
}

export function deriveBoardPaneSeats({
  mock, signedIn, sessionStatus, projectId, drawingId, sessionId,
  boardHostsProject, projectPane, canConverse, agentMode, authorOpen,
  conversationSource, conversationDestination, annotationSource,
  annotationDestination, authorSource, authorDestination, authorFallback,
  lifecycleEnabled, settingsDestination,
}) {
  const live = !mock && signedIn && sessionStatus === 'active'
  const boardPaneContext = {
    mock, signedIn: signedIn && sessionStatus === 'active',
    projectId, drawingId, sessionId,
  }
  const boardConversation = boardHostsProject && projectPane === 'conversation'
  const boardAnnotations = boardHostsProject && projectPane === 'annotations'
  const boardAuthor = boardHostsProject && projectPane === 'authoring'
  const conversationEligible = !boardPaneReason('conversation', boardPaneContext) && canConverse
  const authorEligible = !boardPaneReason('authoring', boardPaneContext)
  const lifecycleEligible = Boolean(lifecycleEnabled && !mock && signedIn && sessionStatus === 'active' && projectId)
  const settingsReason = !lifecycleEnabled ? 'Project settings are unavailable in this build.'
    : mock ? 'Project settings are unavailable in this offline demo.'
      : !signedIn ? 'Sign in to use project settings.'
        : sessionStatus !== 'active' ? 'Start an active session to use project settings.'
          : !projectId ? 'Open a project to use project settings.' : null
  return {
    boardPaneContext, boardConversation, boardAnnotations, boardAuthor,
    conversationEligible, authorEligible,
    lifecycleEligible, settingsReason,
    settingsTarget: lifecycleEligible && boardHostsProject && projectPane === 'settings'
      ? settingsDestination || null : null,
    annotationEnabled: Boolean(live && projectId && drawingId && sessionId),
    // The conversation seat follows the session controller, not a stored token: an auth-off console is active with no
    // token, and sign-out or a refused token moves the status off 'active' (createSessionController's `required`).
    conversationMounted: Boolean(!mock && sessionStatus === 'active' && canConverse && agentMode && sessionId),
    // A signed-out or demo console mounts the form only where the rail renders its open section (authorSource), as
    // before #1874; a live session keeps the persistent seat, so a collapsed rail moves it to the fallback. The board
    // pane is gated by its own eligibility, which already requires a live signed-in session.
    authorMounted: Boolean((authorOpen && (live || authorSource)) || (boardAuthor && authorEligible)),
    conversationTarget: boardConversation && conversationEligible
      ? conversationDestination : conversationSource,
    annotationTarget: boardAnnotations ? annotationDestination : annotationSource,
    authorTarget: boardAuthor && authorEligible
      ? authorDestination : authorSource || authorFallback,
  }
}

export function BoardPaneState({ pane, context, onOpenConversation, children }) {
  const reason = boardPaneReason(pane, context)
  if (!reason) return children
  return <div><p>{reason}</p>{reason === BOARD_PANE_REASONS.session &&
    <button type="button" onClick={onOpenConversation}>Open Conversation</button>}</div>
}

// The portal target and React position never change. Only its DOM placement does.
export function PersistentSeat({ destination, id, role, ariaLabel, tabIndex, children }) {
  const [container] = useState(() => document.createElement('div'))
  const scrollStoreRef = useRef(new Map())
  useLayoutEffect(() => {
    if (id) container.id = id
    else container.removeAttribute('id')
    if (role) container.setAttribute('role', role)
    else container.removeAttribute('role')
    if (ariaLabel) container.setAttribute('aria-label', ariaLabel)
    else container.removeAttribute('aria-label')
    if (tabIndex !== undefined) container.setAttribute('tabindex', String(tabIndex))
    else container.removeAttribute('tabindex')
  }, [container, id, role, ariaLabel, tabIndex])
  useLayoutEffect(() => {
    if (container.isConnected) captureScrollState(container, scrollStoreRef.current)
    if (destination && container.parentNode !== destination) destination.appendChild(container)
    if (!destination) container.remove()
    if (destination) restoreScrollState(scrollStoreRef.current)
  }, [container, destination])
  useLayoutEffect(() => () => container.remove(), [container])
  return createPortal(children, container)
}

export function useBoardConversation({ active, eligible, sessionId, context, attach, onOpen }) {
  const [attempt, setAttempt] = useState(null)
  const pending = useRef(null)
  const current = useRef(context)
  current.current = context
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  const retry = () => setAttempt(null)
  useEffect(() => {
    if (sessionId) {
      if (attempt) setAttempt(null)
      return
    }
    if (!active || !eligible || sessionId || (attempt?.context === context)
        || pending.current?.context === context) return
    const request = { context }
    pending.current = request
    setAttempt({ context, status: 'opening' })
    const attachment = attach()
    onOpen()
    attachment.then(() => {
      if (alive.current && current.current === context) setAttempt({ context, status: 'ready' })
    }, () => {
      if (alive.current && current.current === context) setAttempt({ context, status: 'failed' })
    }).finally(() => {
      if (pending.current === request) pending.current = null
    })
  }, [active, eligible, sessionId, context, attach, onOpen, attempt])
  return { status: attempt?.context === context ? attempt.status : 'opening', retry }
}

export function ConversationOpening({ status, onRetry }) {
  return status === 'failed'
    ? <div><p>{BOARD_PANE_REASONS.failed}</p><button type="button" onClick={onRetry}>Retry</button></div>
    : <p>{BOARD_PANE_REASONS.opening}</p>
}

export function AnnotationPaneState({ annotations, children }) {
  if (annotations.annotation) return children
  if (annotations.error) return <div><p role="alert">{annotations.error}</p>
    <button type="button" onClick={annotations.reload}>Retry</button></div>
  return <p>{annotations.loaded ? BOARD_PANE_REASONS.empty : BOARD_PANE_REASONS.loading}</p>
}

export const PANE_NAMES = Object.freeze([
  'material', 'versions', 'conversation', 'tools', 'catalog', 'jobs', 'receipts',
  'annotations', 'authoring', 'settings',
])

const CAPABILITY_PANES = Object.freeze({
  conversation: 'conversation', annotations: 'annotations', authoring: 'authoring',
  approvals: 'annotations', versions: 'versions', receipts: 'receipts',
  marathons: 'jobs', 'one-shot execution': 'jobs',
})

export function paneForCapability(name) {
  return Object.hasOwn(CAPABILITY_PANES, name) ? CAPABILITY_PANES[name] : null
}

function pretty(value) {
  let text
  try {
    text = JSON.stringify(deepRedact(value), null, 2) ?? 'No result yet.'
  } catch {
    return 'Result could not be rendered.'  // a value JSON cannot serialize; never a crash, never [object Object]
  }
  return text.length > 4000 ? `${text.slice(0, 4000)}…` : text
}

const JOB_RESULT_MAX_BYTES = 1024 * 1024

function jobResultJson(value) {
  // Bound the work before redacting or allocating the serialized result.
  let remaining = JOB_RESULT_MAX_BYTES
  function fits(item, depth, key = '') {
    remaining -= key.length + (typeof item === 'string' ? item.length : 8) + 2 * depth + 8
    if (remaining < 0 || depth > 64) return false
    if (item && typeof item === 'object') {
      for (const name in item) {
        if (Object.hasOwn(item, name) && !fits(item[name], depth + 1, name)) return false
      }
    }
    return true
  }
  try {
    if (!fits(value, 0)) return { tooLarge: true }
    const text = JSON.stringify(deepRedact(value), null, 2)
    if (text && new TextEncoder().encode(text).length > JOB_RESULT_MAX_BYTES) return { tooLarge: true }
    return { text }
  } catch {
    return { error: true }
  }
}

function JobDetail({ job, projectId }) {
  const proposal = job.tool_name === 'solar-solve-proposal' && job.status === 'complete' &&
    job.result?.schema === 'leaf.solar-solve-proposal.v1' && !job.output_version_id
  const report = savedReportBinding(job, projectId)
  const result = useMemo(() => report.foreignProject ? {} : jobResultJson(job.result), [report.foreignProject, job.result])
  const preview = result.text && (result.text.length > 4000 ? `${result.text.slice(0, 4000)}…` : result.text)
  return (
    <section className="ground-job-detail" aria-label="Job detail">
      <h3>{job.tool_name || job.kind || 'Job detail'}</h3>
      <dl>
        <dt>Status</dt><dd>{job.status || 'Unknown'}</dd>
        <dt>Created</dt><dd>{job.created_at || 'Not recorded'}</dd>
        <dt>Updated</dt><dd>{job.updated_at || 'Not recorded'}</dd>
        {job.cost_usd != null && <><dt>Cost (USD)</dt><dd>${job.cost_usd}</dd></>}
        <dt>{report.version || report.unverified ? 'Input version' : 'Requested input version'}</dt>
        <dd>{report.version || (report.unverified ? UNVERIFIED_REPORT_VERSION : job.input_version_id || 'Not recorded')}</dd>
        <dt>Output version</dt><dd>{proposal ? 'Proposal ready for review; not published' : job.output_version_id || 'Not recorded'}</dd>
      </dl>
      {result.tooLarge && <p role="status">This saved result is too large to preview or download here.</p>}
      {result.error && <p role="status">Result could not be rendered.</p>}
      {preview && <pre>{preview}</pre>}
      {report.version && preview && <ResultJsonDownload result={job.result} />}
    </section>
  )
}

export default function ProjectWorkspacePanels({
  project, workspace, workspaceLoading = false, workspaceError = null, workspaceErrorStatus = null, onRetryWorkspace = null,
  pane, onSelectPane, onBack, receipts, shipReceipts, slots,
  onOpenVersion, onSelectJob, currentJob, mock,
}) {
  const heading = useRef(null)
  const origin = useRef(null)
  useLayoutEffect(() => {
    if (!PANE_NAMES.includes(pane)) {
      origin.current = null
      return
    }
    const active = document.activeElement
    if (!origin.current || !origin.current.isConnected ||
        (active !== document.body && !heading.current?.closest('section')?.contains(active))) {
      origin.current = active
    }
    heading.current?.focus()
  }, [pane])
  if (!PANE_NAMES.includes(pane)) return null
  const title = pane[0].toUpperCase() + pane.slice(1)
  const versions = [...(workspace?.drawing_versions || [])].sort((a, b) =>
    (Date.parse(b.created_at) || 0) - (Date.parse(a.created_at) || 0) || (b.seq || 0) - (a.seq || 0))
  const tools = workspace?.built_tools || []
  let content
  switch (pane) {
    case 'material':
      content = slots?.material ?? <ProjectMaterialIntake project={project || workspace?.project}
        artifacts={workspace?.drawing_artifacts || []} mock={mock} />
      break
    case 'versions': {
      const versionState = !versions.length ? describeListState({
        noun: 'versions',
        loading: !workspace && workspaceLoading,
        loaded: Boolean(workspace) && !workspaceLoading,
        error: !workspace ? workspaceError : null,
        errorStatus: !workspace ? workspaceErrorStatus : null,
        totalCount: versions.length,
        visibleCount: versions.length,
        sentences: {
          loading: 'Loading versions...',
          noAccess: 'You do not have access to versions in this project.',
          failed: workspaceError || 'Could not load versions. Try again.',
          filtered: 'No versions match your filter.',
          empty: 'No versions yet.',
        },
        actions: {
          loading: 'Back to board',
          noAccess: 'Back to board',
          failed: 'Retry',
          filtered: 'Clear filter',
          empty: 'Add material',
        },
      }) : null
      content = versions.length ? <ul>{versions.map((version) => (
        <li key={version.version_id}>
          {onOpenVersion ? <button type="button" className="ground-row-action" onClick={() => onOpenVersion(version)}>v{version.seq} · {version.version_id}</button>
            : <>v{version.seq} · {version.version_id}</>}
        </li>
      ))}</ul> : versionState?.kind === 'failed' ? (
        <div role="alert" data-list-state="failed">
          <p>{versionState.sentence}</p>
          {onRetryWorkspace && <button type="button" onClick={onRetryWorkspace}>{versionState.actionLabel}</button>}
        </div>
      ) : versionState?.kind === 'no-access' ? (
        <div role="alert" data-list-state="no-access">
          <p>{versionState.sentence}</p>
          {onBack && <button type="button" onClick={onBack}>{versionState.actionLabel}</button>}
        </div>
      ) : versionState?.kind === 'loading' ? (
        <p role="status" data-list-state="loading">{versionState.sentence}</p>
      ) : (
        <div data-list-state="empty">
          <p>{versionState?.sentence || 'No versions yet.'}</p>
          {onSelectPane && <button type="button" onClick={() => onSelectPane('material')}>Add material</button>}
        </div>
      )
      break
    }
    case 'tools':
      content = tools.length ? <ul>{tools.map((tool, index) => (
        <li key={tool.tool_id || tool.name || index}>
          <strong>{tool.name || tool.tool_id}</strong> · {tool.version || 'Version not recorded'}
          {tool.provenance != null && <pre>{pretty(tool.provenance)}</pre>}
        </li>
      ))}</ul> : <p>No built tools yet. Author one from the Manage tab.</p>
      break
    case 'jobs': {
      const projectId = (project || workspace?.project)?.project_id
      const jobsFeed = !workspace && workspaceError ? {
        status: workspaceErrorStatus === 401 ? 'auth' : workspaceErrorStatus === 403 ? 'forbidden' : 'stale',
        errorStatus: workspaceErrorStatus,
        dropped: 0,
        onRetry: onRetryWorkspace,
      } : undefined
      content = <>
        <JobRail
          jobs={[...(workspace?.jobs || [])].reverse()}
          currentJob={currentJob}
          onSelectJob={onSelectJob}
          mock={mock}
          loading={!workspace && workspaceLoading}
          buildFeed={jobsFeed}
        />
        {currentJob && <JobDetail job={currentJob} projectId={projectId} />}
        <ReportComparison key={projectId} jobs={workspace?.jobs || []} projectId={projectId} />
      </>
      break
    }
    case 'receipts':
      content = receipts?.length || shipReceipts?.length ? <>
        {!!receipts?.length && <ReceiptPanel receipts={receipts} />}
        {!!shipReceipts?.length && <ShipReceipts receipts={shipReceipts} />}
      </> : <p>No receipts yet.</p>
      break
    default:
      content = slots?.[pane] ?? <p>{title} is not mounted on this surface.</p>
  }
  return (
    <section className="ground-pane" data-pane={pane} aria-label={title}>
      <header className="ground-pane-head">
        <div><h2 ref={heading} tabIndex={-1}>{title}</h2><p>{(project || workspace?.project)?.name || (project || workspace?.project)?.label || 'No project open'}</p></div>
        <button type="button" onClick={() => {
          const target = origin.current
          origin.current = null
          onBack?.()
          if (target?.isConnected) target.focus()
        }}>Back to board</button>
      </header>
      {content}
    </section>
  )
}
