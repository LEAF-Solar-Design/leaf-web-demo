import ProviderLimit, { isProviderLimit, providerFailure } from './ProviderLimit.jsx'
// The tier-2 conversational surface (agent spine, wire contract §3/§7/§11):
// renders the active drawing's converse session over the durable event stream
// (converse.js openStream — SSE + after_seq replay + transcript poll). The
// panel NEVER executes anything itself: reads run agent-side behind the app
// gate; a write surfaces here as a proposed_run confirm card rendered in the
// SAME visual language as RoutePanel's decision strip, showing the SERVER's
// truth (tool + params + capability from the event, never the model's prose).
// Approve = §7 split turn: record the approval, then post the confirm message
// that starts the resume turn — the deterministic dispatch happens server-side.

import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  openStream,
  approveStandardService,
  postMessage,
  resolveApproval,
  listPendingApprovals,
  cancelTurn,
  classifyAgentError,
} from '../converse.js'
import IntegrationApprovalCard from './IntegrationApprovalCard.jsx'
import { track } from '../telemetry.js'
import {
  acceptQueuedTurn,
  autoGrowHeight,
  classifyComposerFiles,
  clearSendingQuestion,
  chooseQuestionOption,
  clipboardFiles,
  composerDrawingStatus,
  composerDropHint,
  createQueuedTurnState,
  DRAWING_EXTENSIONS,
  isDrawingFile,
  LINE_PX,
  MAX_ROWS,
  questionChoiceState,
  reconcileQueuedTurn,
  shouldRetryWithQueue,
  clipboardImagesToAttachments,
  thumbnailImages,
} from '../composer.js'
import { formatElementId } from '../lib/elementIdentity.js'
import { REASONS } from '../lib/actionRegistry.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { isTerminalStatus, stopOwner, useStopBusy, useStoppedBuildIds, useStoppedJobIds } from '../lib/stopOwner.js'
import { isSecretRefused } from '../lib/secretGuardTransport.js'
import Markdown from './Markdown.jsx'
import QuestionsCard from './converse/QuestionsCard.jsx'
import QuestionCard from './converse/QuestionCard.jsx'
import PlanCard, { MAX_CONFIRM_SENDS, WAITING_FOR_TURN } from './converse/PlanCard.jsx'
import AuthoringCard from './converse/AuthoringCard.jsx'
import useChatPanelSize from './converse/useChatPanelSize.js'
import LiveRegion from './LiveRegion.jsx'
import { fmtDetail, modelBadge, orDash, usageCostLabel } from '../usage.js'
import { errorActorLabel, errorPresentation } from '../errorPresentation.js'
import { listEngineChanges } from '../engineChanges.js'
import { moveRovingTab } from '../lib/roving.js'
import EngineChangesTab from './EngineChangesTab.jsx'
import { isCompositionKey } from '../lib/keyComposition.js'
import { humanizeError } from '../errorHumanize.js'
import { composerDraftAccountScope } from '../lib/composerDraft.js'
import { BUILD_TOOL_STARTER } from '../lib/starterPrompts.js'
import { readAuthClaims } from '../lib/hostAuthSession.js'
import { readActiveScope, subscribeActiveScope } from '../auth/activeScope.js'
import { subscribeBeforeLogout, subscribeTokenStored } from '../auth.js'
import { deliverProjectPageProposal } from '../site/projectPageProposalDelivery.js'
import { getStoredOrgId } from '../api.js'
import { getStoredActorBindingId } from '../projects/api.js'
import { useDockPanelReporter } from './DockController.jsx'
import ChatAction from './ChatAction.jsx'
import { CONDITION_PRIORITY, useCondition } from '../lib/conditions.js'
import { useSurfaceFrame } from '../site/SurfaceFrame.jsx'

const EXAMPLE_PROMPTS = Object.freeze([
  {
    label: 'Offset a selected polyline by 10 ft',
    text: 'Make a tool that draws a 10 ft offset around the selected polyline',
  },
  {
    label: 'Circle each selected block',
    text: 'Build a tool that draws a 3 ft clearance circle around each selected block',
  },
  {
    label: 'Grid a closed boundary',
    text: 'Create a tool that fills a selected closed polyline with a 5 ft grid of lines',
  },
])

function AssistantMark() {
  return (
    <svg viewBox="0 0 16 16" width="12" height="12" fill="none" aria-hidden="true">
      <path d="M13 3C8.5 3 4.5 6 3.5 12.5C6.5 12.5 12 10.5 13 3Z" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" />
      <path d="M3.5 12.5L9 7" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  )
}

// Calm inline parameter summary — the same rendering RoutePanel gives a
// route's params ("layer roofline · n 4"). Always the SERVER-truth dict.
function paramsSummary(params) {
  const entries = Object.entries(params || {})
  if (entries.length === 0) return null
  // Objects must never reach String(): it renders the useless "[object
  // Object]", which on a platform self-edit chip hid the very paths the
  // approver needed to see (sol-critic PR #417 round 1). Everything else keeps
  // String()'s EXACT previous rendering — an array still lists its elements
  // and null still reads "null". Summarizing them (a count, a blank) would
  // conceal the parameters of every existing proposal chip, which is the same
  // blind-approval defect wearing different clothes (round 3).
  const val = (v) => {
    // Array#join renders null and undefined as EMPTY, and this must keep
    // rendering every existing chip byte-identically: only a genuine object,
    // which used to read "[object Object]", may change.
    if (Array.isArray(v)) return v.map((e) => (e == null ? '' : val(e))).join(',')
    if (v !== null && typeof v === 'object') return JSON.stringify(v)
    return String(v)
  }
  return entries.map(([k, v]) => `${k.replace(/_/g, ' ')} ${val(v)}`).join(' · ')
}

// A path is only a control if it renders as EXACTLY what the server holds.
// React escapes HTML, but it happily prints a newline (which collapses a row)
// or a bidi override (which reorders what the eye reads), so one path can be
// made to look like another. The lane rejects both at propose time; this is
// the second barrier, for a record written before that check existed
// (sol-critic PR #417 round 3).
function displayPath(raw) {
  let out = ''
  for (const ch of String(raw ?? '')) {
    // Allowlist, not denylist: the invisible and confusable characters that
    // make one path read as another span half the Unicode table, so each
    // denied class leaves the next. Every tracked path in this repo uses only
    // these characters, so nothing legitimate is ever escaped.
    out += /[A-Za-z0-9._/+@-]/.test(ch)
      ? ch
      : '\\u' + ch.codePointAt(0).toString(16).padStart(4, '0').toUpperCase()
  }
  return out
}

// A platform self-edit chip states, in one calm line, exactly what would be
// written: the op, the title, and EVERY path with its action and size. The
// paths are the control — an edit to a file the user never mentioned is the
// signal that catches an injected proposal.
function customizeChipLines(payload) {
  const p = payload || {}
  if (p.op === 'land') {
    return {
      head: 'Land platform change',
      detail: `${shortId(p.change_id)} · commit ${shortId(p.commit_sha)}`,
      edits: [],
      undisplayed: 0,
    }
  }
  const edits = Array.isArray(p.edits) ? p.edits : []
  const count = Number.isInteger(p.edit_count) ? p.edit_count : edits.length
  return {
    head: 'Edit the platform itself',
    detail: `${p.title || 'untitled'} · ${count} file${count === 1 ? '' : 's'}`,
    edits,
    // Every path the server would accept is displayed, so this is 0 in
    // practice. Non-zero means the chip is INCOMPLETE: say do-not-approve
    // rather than showing a count that reads like a harmless overflow.
    undisplayed: Number(p.edits_undisplayed) || 0,
  }
}

function CustomizeChipBody({ payload }) {
  const { head, detail, edits, undisplayed } = customizeChipLines(payload)
  return (
    <>
      <span className="route-title">{head}</span>
      <span className="dim"> · {detail}</span>
      {edits.length > 0 && (
        <span className="customize-edit-list">
          {edits.map((e, i) => (
            <span key={`${e.path}-${i}`} className="customize-edit">
              <code dir="ltr">{displayPath(e.path)}</code>
              <span className="dim">
                {' '}{e.action === 'delete' ? 'delete' : `write${
                  typeof e.bytes === 'number' ? ` ${e.bytes} bytes` : ''}`}
              </span>
            </span>
          ))}
        </span>
      )}
      {undisplayed > 0 && (
        <span className="customize-incomplete">
          {undisplayed} more file{undisplayed === 1 ? '' : 's'} would change and are NOT
          listed here. Do not approve this. Deny it and ask for a smaller change.
        </span>
      )}
      <span className="dim">
        {': '}this changes the code of the product itself. Landing pushes a review
        branch; nothing goes live until it is reviewed, merged and deployed.
      </span>
    </>
  )
}

const shortId = (s) => String(s || '').slice(0, 8)
const ACTIVE_BUILD_STATUSES = new Set(['queued', 'running'])
const JOB_STARTER_TOOLS = new Set(['run_tool', 'run_capability'])
const LAB_RUN_STARTER_TOOLS = new Set(['lab_run_start', 'start_lab_run', 'submit_lab_run', 'run_lab'])
const BUILD_STARTER_TOOLS = new Set(['author_tool', 'build_start', 'start_build'])
export const LINKABLE_STARTER_TOOLS = new Set([
  ...JOB_STARTER_TOOLS,
  ...LAB_RUN_STARTER_TOOLS,
  ...BUILD_STARTER_TOOLS,
])

function authorBuildStatus(data) {
  if (!data || typeof data !== 'object') return null
  if (data.ok === false) return 'failed'
  const result = data.result && typeof data.result === 'object' && !Array.isArray(data.result) ? data.result : null
  const pubState = typeof result?.publication?.state === 'string' ? result.publication.state.trim().toLowerCase() : ''
  if (pubState === 'published') return 'published'
  const raw = result?.status ?? result?.receipt?.state ?? data.status
  if (typeof raw === 'string' && raw.trim()) return raw.trim().toLowerCase()
  const phase = typeof result?.phase === 'string' ? result.phase.trim().toLowerCase() : ''
  if (phase === 'authoring') return 'running'
  if (phase) return phase
  if (result?.receipt?.staged_commit) return 'staged'
  return null
}

function toolResultStatus(data) {
  if (!data || typeof data !== 'object') return null
  if (data.ok === false) return 'failed'
  const result = data.result && typeof data.result === 'object' && !Array.isArray(data.result) ? data.result : null
  const raw = result?.status ?? result?.state ?? data.status
  if (typeof raw === 'string' && raw.trim()) return raw.trim().toLowerCase()
  const progress = typeof result?.progress === 'string' ? result.progress.trim().toLowerCase() : ''
  if (progress === 'closed') return 'closed'
  return null
}

export function linkTurnWorkFromEvent(env, owner = stopOwner) {
  if (!env || typeof env !== 'object' || !env.turn_id || !env.data) return
  if (env.type === 'job_linked' && typeof env.data.job_id === 'string' && env.data.job_id) {
    const jobStatus = typeof env.data.status === 'string' ? env.data.status : null
    if (!isTerminalStatus(jobStatus)) {
      owner.linkJob(env.turn_id, {
        id: env.data.job_id,
        kind: 'job',
        label: env.data.tool || env.data.job_id,
        status: jobStatus,
      })
    }
    return
  }
  if (env.type !== 'tool_result') return
  const tool = env.data.tool
  const changeSetId = env.data.result?.change_set_id
    || env.data.result?.receipt?.change_set_id
    || env.data.change_set_id
  if (typeof changeSetId === 'string' && changeSetId) {
    const buildStatus = authorBuildStatus(env.data)
    if (BUILD_STARTER_TOOLS.has(tool) && ACTIVE_BUILD_STATUSES.has(buildStatus)) {
      owner.linkJob(env.turn_id, {
        id: changeSetId,
        kind: 'build',
        label: env.data.result?.tool_name || env.data.result?.title || 'Tool build',
        status: buildStatus,
      })
    } else if (
      buildStatus
      && owner.linkedJobs(env.turn_id).some((item) => item.kind === 'build' && item.id === changeSetId)
    ) {
      owner.linkJob(env.turn_id, {
        id: changeSetId,
        kind: 'build',
        status: buildStatus,
      })
    }
  }
  const resultStatus = toolResultStatus(env.data)
  if (typeof env.data.result?.job_id === 'string' && env.data.result.job_id) {
    const jobId = env.data.result.job_id
    if (JOB_STARTER_TOOLS.has(tool) && !isTerminalStatus(resultStatus)) {
      owner.linkJob(env.turn_id, {
        id: jobId,
        kind: 'job',
        label: env.data.result?.tool || tool || jobId,
        status: resultStatus,
      })
    } else if (
      isTerminalStatus(resultStatus)
      && owner.linkedJobs(env.turn_id).some((item) => item.kind === 'job' && item.id === jobId)
    ) {
      owner.linkJob(env.turn_id, {
        id: jobId,
        kind: 'job',
        status: resultStatus,
      })
    }
  }
  if (typeof env.data.result?.run_id === 'string' && env.data.result.run_id) {
    const runId = env.data.result.run_id
    if (LAB_RUN_STARTER_TOOLS.has(tool) && !isTerminalStatus(resultStatus)) {
      owner.linkJob(env.turn_id, {
        id: runId,
        kind: 'lab_run',
        label: tool || runId,
        status: resultStatus,
      })
    } else if (
      isTerminalStatus(resultStatus)
      && owner.linkedJobs(env.turn_id).some((item) => item.kind === 'lab_run' && item.id === runId)
    ) {
      owner.linkJob(env.turn_id, {
        id: runId,
        kind: 'lab_run',
        status: resultStatus,
      })
    }
  }
}

// One agent tool step = one ledger row: a dot AND a word for its state (the
// dot's colour alone is invisible to a screen reader and to a colour-blind
// reader), then the verb (the tool, humanized) and its object (args_summary).
function stepState(chip, turnStopped = false) {
  if (chip.ok === null) {
    if (turnStopped) return { word: 'Stopped', dot: 'dot square', state: 'stopped' }
    return { word: 'Running', dot: 'dot live pulse', state: 'running' }
  }
  return chip.ok
    ? { word: 'Done', dot: 'dot', state: 'done' }
    : { word: 'Failed', dot: 'dot red', state: 'failed' }
}
const stepVerb = (tool) => String(tool || 'tool').replace(/[_-]+/g, ' ').trim() || 'tool'

// A machine summary is marked by the PAYLOAD, never guessed from its prose:
// `written_by: "claude"` or `machine_summary: true`. Anything else is unmarked
// and renders exactly as before.
function writtenByOf(data) {
  if (data?.machine_summary === true) return 'Claude'
  const by = typeof data?.written_by === 'string' ? data.written_by.trim().toLowerCase() : ''
  return by === 'claude' ? 'Claude' : null
}
function WrittenByChip({ by }) {
  return by ? <span className="dim converse-written-by" data-testid="converse-written-by">Written by {by}</span> : null
}

// The log's bottom lock: within this many pixels of the end, new events keep
// the reader pinned; beyond it they are reading history and get the chip.
const NEAR_BOTTOM_PX = 48

// Per-turn spend tick (turn_usage event): cost_tokens is the metered number;
// total_cost_usd is optional and always an estimate (no balance API exists).
// With the cost meter on, the reply's dollar estimate lives in the model badge,
// so the SDK amount is dropped here: no second, conflicting estimate beside it.
function fmtUsage(u, costMeterEnabled = false) {
  const label = usageCostLabel(u.cost_tokens, costMeterEnabled ? null : u.total_cost_usd)
  return label === orDash(null) ? '' : label
}

// One model badge per reply. modelBadge() runs once here; the list-price
// estimate (when the meter is on) rides inside the same badge.
function ReplyModelBadge({ usage, showCost }) {
  const badge = modelBadge(usage, { showCost })
  if (!badge) return null
  return (
    <span
      className={badge.local ? 'converse-model-badge local' : 'converse-model-badge'}
      data-testid="converse-model-badge"
      title="The model that answered this reply"
    >
      {badge.text}
      {badge.costLabel && (
        <span data-testid="converse-reply-cost" title={badge.costLabel.includes('reported') ? 'Reported by the provider' : 'Estimate from list prices, not a bill'}>
          {' · '}{badge.costLabel}
        </span>
      )}
    </span>
  )
}

// Status-strip readings and expanded-chip formatting live in usage.js so they
// are unit-testable and so the EXACT wire-contract field names (models[],
// total_cost_usd) live in one place. Absent values render "—", never a
// fabricated zero: Number(null) is 0, which would otherwise report a confident
// 0% context and ~$0.000 cost for a turn that simply never sent them.

// Honest, calm stop-reason notes (turn_complete). end_turn renders nothing;
// Provider limits appear in the banner.
const STOP_NOTES = {
  awaiting_approval: 'Waiting on your decision above.',
  cap_hit: 'The reply reached its length limit. Ask the assistant to continue.',
  error: 'The assistant could not finish this reply. Try again.',
  timeout: 'The reply took too long. Try again.',
}

// The terminal state of a decision whose approval answered 410: shown in place
// of Approve/Deny on both the Pending approvals row and the timeline card.
const EXPIRED_APPROVAL = 'Expired. Ask the assistant to propose it again.'

// The terminal state of a decision whose approval answered 409 already
// decided: shown in place of Approve/Deny on both surfaces, like Expired.
const STALE_APPROVAL = 'That request was already decided. Ask the assistant to propose it again.'

// WAITING_FOR_TURN and MAX_CONFIRM_SENDS (imported from PlanCard.jsx) are the
// one wait text and send cap for confirms parked on 409 turn_in_progress, on
// the decision rows and on the plan card alike.

// The same object when key is absent, so a no-op update does not re-render.
function withoutKey(map, key) {
  if (!Object.prototype.hasOwnProperty.call(map, key)) return map
  const next = { ...map }
  delete next[key]
  return next
}

// A replayed card's expiry as epoch ms, or null when the event carried none.
// Accepts epoch seconds, epoch ms or an ISO string; anything else is no expiry.
function expiryMs(value) {
  const ms = typeof value === 'number' ? (value < 1e12 ? value * 1000 : value)
    : typeof value === 'string' ? Date.parse(value) : NaN
  return Number.isFinite(ms) ? ms : null
}

// Local send/approve failure -> the same calm degraded copy the App banner uses.
function bannerFor(e) {
  const kind = classifyAgentError(e)
  const limit = providerFailure(e)
  if (limit) return { kind: 'quota', limit: { ...limit, observed: Date.now() } }
  const fallbacks = {
    grant: 'Chat needs a linked Claude account.',
    authentication: 'Your session has expired. Sign in again to continue.',
    workspace: 'Your account cannot access this workspace. Ask your workspace administrator for access.',
    busy: 'The assistant is working. Wait for the reply to finish.',
    entitlement: 'Chat isn’t included in your plan.',
    approval_stale: 'That request was already decided. Ask the assistant to propose it again.',
    confirmation_expired: 'That confirmation expired. Ask the assistant to propose it again.',
    too_large: 'That message is too large. Try fewer or smaller images.',
  }
  const fallback = fallbacks[kind] || 'Couldn’t reach the assistant. Your built tools keep working.'
  return { kind, ...errorPresentation(e, fallback), message: humanizeError(fallback) }
}

const publicationString = (value) =>
  typeof value === 'string' && value.length >= 1 && value.length <= 128 && value.trim() === value

function notifyCatalogPublication(env, openedSession, active, sessionRef, callbackRef, claimRef) {
  if (!active) return
  if (openedSession !== sessionRef.current) return
  if (!env || typeof env !== 'object' || !openedSession || env.session_id !== openedSession) return
  if (env.type !== 'tool_result') return
  const data = env.data
  if (!data || typeof data !== 'object' || Array.isArray(data)) return
  if (data.tool !== 'request_publication') return
  if (data.ok !== true) return
  const result = data.result
  if (!result || typeof result !== 'object' || Array.isArray(result)) return
  if (result.contract !== 'leaf.customization.v1') return
  if (result.status !== 'published') return
  if (!publicationString(result.change_set_id) || !publicationString(result.catalog_digest)) return
  const callback = callbackRef.current
  const claim = claimRef.current
  if (typeof callback !== 'function' || typeof claim !== 'function') return
  const publication = {
    sessionId: env.session_id,
    changeSetId: result.change_set_id,
    catalogDigest: result.catalog_digest,
  }
  try {
    if (claim(publication) === true) callback(publication)
  } catch {
    // Publication owners must not interrupt transcript ingestion.
  }
}

export default function ConversePanel({
  sessionId,
  projectContext = null,
  userTurns = [],            // [{turnId, text}] — turns App dispatched into this session
  onDismiss,                 // hide the panel (the server-side turn is never cancelled)
  // App's one New conversation handler (the Profile ribbon calls the same
  // function); null while starting one is unavailable, which hides the chip.
  onNewConversation = null,
  onLinkClaude,              // grant_required CTA -> open the Claude account panel
  onAttachJob,               // (jobId, tool) -> App's existing §7 job attach affordance
  onJobLinked,               // a job_linked event arrived -> refresh the job rail
  writeLocked = false,
  // The browser engine holds unsaved edits (App's engineDirty); a write
  // approval is held with the one-head sentence.
  engineDirty = false,
  onBeforeWriteApproval = null,
  prepareApprovedProjectRun = null,
  canonicalProjectWriteTools = null,
  onCatalogChanged = null,
  consumeCatalogPublication = null,
  // (envelope) -> App's result state; an authored host tool's Studio test run (leaf.host-run/v1).
  onHostTestResult = null,
  drawingFidelity = false,
  authorDrawing = null,
  selectedHandle = null,
  // Cost meter (server-owned flag). When on, a settled turn calls onTurnSettled(turnId)
  // so the parent refreshes its spend total, and the reply shows its list-price estimate.
  costMeterEnabled = false,
  onTurnSettled = null,
  onTurnStopped = null,
  // FIL-01: optional drawing upload handler and controller status from the existing import path.
  onUploadDrawing = null,
  drawingUpload = null,
  ticketsEnabled = false,
  onReportTicket = null,
}) {
  const [events, setEvents] = useState([])
  const [input, setInput] = useState('')
  const [sending, setSending] = useState(false)
  const [localTurns, setLocalTurns] = useState([]) // panel-sent follow-ups [{turnId, text}]
  const [queuedTurn, setQueuedTurn] = useState(null) // {queuedId, text}, parked behind the active turn
  const [sendErr, setSendErr] = useState(null)     // {kind, message} from a failed send/approve
  const [ticketCue, setTicketCue] = useState({ key: '', text: '' })
  const seenTicketTurnsRef = useRef(new WeakSet())
  const [decidedLocal, setDecidedLocal] = useState({}) // confirmation_id -> approved (optimistic; the confirmation_resolved event reconciles)
  const [deciding, setDeciding] = useState(null)   // confirmation_id with an approve/deny in flight
  const [pendingApprovals, setPendingApprovals] = useState([])
  const [pendingApprovalsError, setPendingApprovalsError] = useState(false)
  // confirmation_id -> true once its decision answered 410 confirmation_expired.
  // Sticky for the session: a stale pending poll or a transcript replay that
  // still carries the id can never bring its Approve/Deny back.
  const [expiredApprovals, setExpiredApprovals] = useState({})
  // confirmation_id -> true once its decision answered 409 already-decided
  // (approval_stale). Sticky for the session like expiredApprovals, so a later
  // poll or replay never restores Approve/Deny; a real confirmation_resolved
  // event still wins on the timeline card.
  const [staleApprovals, setStaleApprovals] = useState({})
  // confirmation_id -> the decide() arguments of a confirm that answered 409
  // turn_in_progress, plus phase 'waiting' (until the active turn ends) or
  // 'retrying' (its one automatic retry is in flight).
  const [waitingConfirms, setWaitingConfirms] = useState({})
  // confirmation_id -> confirm sends so far (the click plus automatic retries);
  // a confirm parked on 409 turn_in_progress is sent at most
  // MAX_CONFIRM_SENDS times in total before the row falls back to Resume.
  const confirmSendsRef = useRef(new Map())
  // Confirmation ids whose confirm succeeded in this session: a pending poll
  // read before that success can never bring their Resume back.
  const confirmedApprovalsRef = useRef(new Set())
  // Bumped on every session switch: a decide() that started under an older
  // lifetime never touches the current session's banner, deciding or rows.
  const sessionLifetimeRef = useRef(0)
  // The current render's turn activity, read by a decide() whose closure is
  // older than the 409 it is handling.
  const modelActiveRef = useRef(false)
  const turnCompletionsRef = useRef(0)
  // Confirmation ids with a decide() in flight: a retry racing a manual click
  // never sends the confirm twice.
  const confirmInFlightRef = useRef(new Set())
  // Completed pending-approval polls; wakes a waiting confirm whose blocking
  // turn the panel had not seen yet.
  const [approvalsPollTick, setApprovalsPollTick] = useState(0)
  const approvalsPollTickRef = useRef(0)
  const [questionChoices, setQuestionChoices] = useState({ sendingQuestionIds: [] })
  const [connectionState, setConnectionState] = useState('connecting')
  const [stoppedTurns, setStoppedTurns] = useState(new Set())
  const [endedTurns, setEndedTurns] = useState(new Set())
  const stoppedJobIds = useStoppedJobIds()
  const stoppedBuildIds = useStoppedBuildIds()
  const onTurnStoppedRef = useRef(onTurnStopped)
  onTurnStoppedRef.current = onTurnStopped
  const streamRef = useRef(null)
  const composerRef = useRef(null)
  const starterSelectionRef = useRef(false)
  useLayoutEffect(() => {
    if (starterSelectionRef.current && input === BUILD_TOOL_STARTER.text) {
      starterSelectionRef.current = false
      composerRef.current?.focus()
      composerRef.current?.setSelectionRange(...BUILD_TOOL_STARTER.select)
    }
  }, [input])
  const composerLineHeightRef = useRef(null)
  const composerMeasureRef = useRef({ length: 0, lines: 1, height: '' })
  useLayoutEffect(() => {
    const field = composerRef.current
    if (!field) return
    if (!input) {
      if (composerMeasureRef.current.height !== '') field.style.height = ''
      composerMeasureRef.current = { length: 0, lines: 1, height: '' }
      return
    }
    const lines = input.split('\n').length
    const baseline = autoGrowHeight(input) || ''
    let lineHeight = composerLineHeightRef.current
    if (!lineHeight) {
      const computedLineHeight = getComputedStyle(field).lineHeight
      const parsedLineHeight = computedLineHeight.endsWith('px') ? Number.parseFloat(computedLineHeight) : NaN
      lineHeight = Number.isFinite(parsedLineHeight) && parsedLineHeight > 0 ? parsedLineHeight : LINE_PX
      composerLineHeightRef.current = lineHeight
    }
    const maxHeight = MAX_ROWS * lineHeight
    const prev = composerMeasureRef.current
    const shrank = input.length < prev.length || lines < prev.lines
    let nextHeight = prev.height
    if (shrank) {
      field.style.height = baseline
      nextHeight = field.scrollHeight > field.clientHeight + 1
        ? `${Math.min(field.scrollHeight, maxHeight)}px`
        : baseline
    } else {
      if (baseline && (!prev.height || Number.parseFloat(baseline) > Number.parseFloat(prev.height))) {
        field.style.height = baseline
        nextHeight = baseline
      }
      if (field.scrollHeight > field.clientHeight + 1) {
        nextHeight = `${Math.min(field.scrollHeight, maxHeight)}px`
      }
    }
    if (field.style.height !== nextHeight) field.style.height = nextHeight
    composerMeasureRef.current = { length: input.length, lines, height: nextHeight }
  }, [input])
  const composerActionRef = useRef(null)
  const wasBusyRef = useRef(false)
  const restoreComposerFocus = () => {
    if (document.activeElement === document.body || document.activeElement === composerActionRef.current) {
      composerRef.current?.focus()
    }
  }
  // S27: the turn an Escape already asked to stop. One Escape action per turn:
  // after it, the next Escape climbs to whatever is under the turn.
  const [escapeStoppedTurn, setEscapeStoppedTurn] = useState(null)
  const [expandedTools, setExpandedTools] = useState({}) // chip key -> expanded (full args/result)
  const [attachments, setAttachments] = useState([])
  const [attachmentError, setAttachmentError] = useState(null)
  const [dragging, setDragging] = useState(false)
  const [dropFallbackNotice, setDropFallbackNotice] = useState(null)
  const [uploadNoticeDismissed, setUploadNoticeDismissed] = useState(false)
  const dragDepthRef = useRef(0)
  const allowDrawings = typeof onUploadDrawing === 'function'
  const drawingAccepted = drawingUpload?.policy?.accepted || DRAWING_EXTENSIONS
  const [assistantTab, setAssistantTab] = useState('conversation')
  const [engineChangesAccess, setEngineChangesAccess] = useState(false)
  const [engineChangesResult, setEngineChangesResult] = useState(null)
  const [engineChangesLoading, setEngineChangesLoading] = useState(false)
  const assistantTabsId = useId()
  const conversationTabRef = useRef(null)
  const engineChangesFlightRef = useRef(null)
  const engineChangesRevisionRef = useRef(0)
  const refreshEngineChangesRef = useRef(null)
  // The credential refusal the TRANSPORT raised, held only to render it:
  // {id, reason, masked, overridable} or null. This composer evaluates nothing
  // itself (round 3) — converse.postMessage refuses and throws, send() catches.
  const [secretNotice, setSecretNotice] = useState(null)
  const writeLockedRef = useRef(writeLocked)
  const engineDirtyRef = useRef(engineDirty)
  const onBeforeWriteApprovalRef = useRef(onBeforeWriteApproval)
  const prepareApprovedProjectRunRef = useRef(prepareApprovedProjectRun)
  const projectContextRef = useRef(projectContext)
  const approvalScopeRef = useRef({ sessionId, projectContext, revision: 0 })
  if (approvalScopeRef.current.sessionId !== sessionId
    || approvalScopeRef.current.projectContext?.project_id !== projectContext?.project_id
    || approvalScopeRef.current.projectContext?.input_version_id !== projectContext?.input_version_id) {
    approvalScopeRef.current = { sessionId, projectContext, revision: approvalScopeRef.current.revision + 1 }
  }
  const sessionIdRef = useRef(sessionId)
  const authoredViewTurns = useRef(new Map())
  const authoredViewReceipts = useRef(new WeakSet())
  // App-dispatched prompts carry ephemeral POST receipts too. Bind each once
  // to the project lifetime that received it; old receipts cannot be rebound.
  for (const receipt of userTurns) {
    if (!receipt || typeof receipt !== 'object' || authoredViewReceipts.current.has(receipt)) continue
    authoredViewReceipts.current.add(receipt)
    if (!sessionId || !projectContext?.project_id) continue
    const key = receipt.status === 'started' ? receipt.turnId
      : receipt.status === 'queued' && receipt.requestId ? `queue:${receipt.requestId}` : null
    if (key) authoredViewTurns.current.set(key, approvalScopeRef.current)
    if (authoredViewTurns.current.size > 32) authoredViewTurns.current.delete(authoredViewTurns.current.keys().next().value)
  }
  const onCatalogChangedRef = useRef(onCatalogChanged)
  const consumeCatalogPublicationRef = useRef(consumeCatalogPublication)
  const onTurnSettledRef = useRef(null)
  const refreshApprovalsRef = useRef(null)
  writeLockedRef.current = writeLocked
  engineDirtyRef.current = engineDirty
  onBeforeWriteApprovalRef.current = onBeforeWriteApproval
  prepareApprovedProjectRunRef.current = prepareApprovedProjectRun
  projectContextRef.current = projectContext
  sessionIdRef.current = sessionId
  onCatalogChangedRef.current = onCatalogChanged
  consumeCatalogPublicationRef.current = consumeCatalogPublication
  onTurnSettledRef.current = costMeterEnabled ? onTurnSettled : null
  useEffect(() => {
    setTicketCue({ key: '', text: '' })
    seenTicketTurnsRef.current = new WeakSet()
  }, [sessionId, ticketsEnabled])
  useEffect(() => {
    if (!ticketsEnabled) return
    let latest = null
    for (const turn of userTurns) {
      if (!turn || typeof turn !== 'object' || seenTicketTurnsRef.current.has(turn)) continue
      seenTicketTurnsRef.current.add(turn)
      if (typeof turn.text === 'string' && turn.text.trim()) latest = turn
    }
    if (latest) {
      setTicketCue({ key: latest.turnId || latest.requestId || String(userTurns.length), text: latest.text })
    }
  }, [ticketsEnabled, userTurns])
  const writeHold = (isWrite) => {
    const held = isWrite && (writeLocked || engineDirty)
    return { held, label: writeLocked ? 'Editing locked' : 'Unsaved browser edits', title: writeLocked ? undefined : REASONS.unsavedEngineEdits }
  }
  const attachmentUrlsRef = useRef(new Set())
  const logRef = useRef(null)
  const [logEl, setLogEl] = useState(null)
  const attachLog = useCallback((el) => {
    logRef.current = el
    setLogEl(el)
  }, [])
  const jobSeenRef = useRef(new Set())
  const queueStateRef = useRef(createQueuedTurnState())
  const setQueueState = (next) => {
    queueStateRef.current = next
    setQueuedTurn(next.queuedTurn)
  }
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
  useEffect(() => () => {
    for (const url of attachmentUrlsRef.current) URL.revokeObjectURL(url)
    attachmentUrlsRef.current.clear()
  }, [])

  // Stream lifecycle: one open stream per session, replay from seq 0 (the
  // transcript is durable — a remount recovers the whole conversation).
  useEffect(() => {
    if (!sessionId) return undefined
    setEvents([]); setLocalTurns([]); setSendErr(null); clearAttachments()
    setDecidedLocal({}); setDeciding(null); setExpiredApprovals({}); setStaleApprovals({})
    setWaitingConfirms({}); confirmSendsRef.current = new Map()
    confirmedApprovalsRef.current = new Set(); sessionLifetimeRef.current += 1
    setConnectionState('connecting'); setStoppedTurns(new Set())
    setEndedTurns(new Set())
    setQuestionChoices({ sendingQuestionIds: [] })
    jobSeenRef.current = new Set()
    setQueueState(createQueuedTurnState())
    track('conversation.opened') // P2: panel opened/reopened a session — no session id in labels (identity is server-stamped)
    let active = true
    const accountScope = composerDraftAccountScope()
    const activeScope = readActiveScope()
    let photoIdentity = null
    let photoTurn = null
    let photoScopeLive = true
    const workspaceId = () => getStoredOrgId() || readAuthClaims()?.org_id
    const org = workspaceId()
    const actor = getStoredActorBindingId()
    const serviceTurns = new Map()
    let proposalScopeLive = true
    const invalidateProposals = () => {
      proposalScopeLive = false
      if (active) setEvents(prev => prev.filter(env => env.type !== 'standard_service_approval_required'))
    }
    const checkProposalScope = () => {
      if (composerDraftAccountScope() !== accountScope || readActiveScope() !== activeScope) invalidateProposals()
      if (photoIdentity && (getStoredOrgId() !== photoIdentity.orgId || getStoredActorBindingId() !== photoIdentity.actorBindingId)) photoScopeLive = false
    }
    const logoutProposals = subscribeBeforeLogout(invalidateProposals)
    const tokenProposals = subscribeTokenStored(checkProposalScope)
    const scopeProposals = subscribeActiveScope(checkProposalScope)
    const currentProposalScope = () => active && proposalScopeLive && sessionIdRef.current === sessionId
      && accountScope && accountScope !== 'guest' && activeScope
      && composerDraftAccountScope() === accountScope && readActiveScope() === activeScope
    const notifyPageProposal = env => {
      try {
        if (env?.type === 'turn_started' && env.session_id === sessionId) {
          // A new turn invalidates prior photo reviews, including repeated ids.
          photoTurn = { id: env.turn_id, seq: env.seq }
          const queueKey = `queue:${env.data?.queued_id}`
          const lifetime = authoredViewTurns.current.get(queueKey)
          if (lifetime === approvalScopeRef.current) {
            authoredViewTurns.current.set(env.turn_id, lifetime)
            authoredViewTurns.current.delete(queueKey)
          }
        }
        const photo = env?.data?.tool === 'propose_project_photo_assignments'
        const view = env?.data?.tool === 'run_capability' && env?.data?.result?.contract === 'leaf.authored-view.v1'
        if (!currentProposalScope() || env?.session_id !== sessionId || env.type !== 'tool_result'
          || !env.data || Array.isArray(env.data) || (!view && !photo && env.data.tool !== 'propose_project_page') || env.data.ok !== true
          || !Number.isSafeInteger(env.seq) || env.seq < 1) return
        if (view) {
          const result = env.data.result
          const turn = photoTurn
          const projectLifetime = authoredViewTurns.current.get(env.turn_id)
          const projectId = projectLifetime?.projectContext?.project_id
          const current = () => currentProposalScope() && approvalScopeRef.current === projectLifetime
            && projectContextRef.current?.project_id === projectId && photoTurn === turn
            && authoredViewTurns.current.get(env.turn_id) === projectLifetime
          if (!current() || !projectId || result.session_id !== sessionId || result.turn_id !== env.turn_id
            || typeof env.turn_id !== 'string' || !env.turn_id.trim() || env.turn_id.length > 200 || /[\p{C}]/u.test(env.turn_id)
            || turn?.id !== env.turn_id || !Number.isSafeInteger(turn.seq) || env.seq <= turn.seq
            || result.kind !== 'view' || result.route !== 'view' || result.tenant_id !== getStoredOrgId()
            || typeof result.tool !== 'string' || !/^[a-z0-9]+(?:-[a-z0-9]+)*(?![\s\S])/.test(result.tool) || result.tool.length > 200
            || typeof result.catalog_commit !== 'string' || !/^[0-9a-f]{40}(?![\s\S])/.test(result.catalog_commit)
            || typeof result.effective_catalog_digest !== 'string' || !/^[0-9a-f]{64}(?![\s\S])/.test(result.effective_catalog_digest)
            || typeof result.tool_manifest_sha256 !== 'string' || !/^sha256:[0-9a-f]{64}(?![\s\S])/.test(result.tool_manifest_sha256)
            || result.catalog_digest !== result.tool_manifest_sha256
            || new TextEncoder().encode(JSON.stringify(env)).length > 16384) return
          const key = JSON.stringify([sessionId, env.turn_id, env.seq, result.tool, result.catalog_commit])
          deliverProjectPageProposal({ accountScope, activeScope, projectId, key,
            result: JSON.parse(JSON.stringify(result)), provenance: { sessionId, turnId: env.turn_id, seq: env.seq }, isCurrent: current })
          return
        }
        const turn = photoTurn
        const turnId = env.turn_id, seq = env.seq
        if (photo && !photoIdentity) photoIdentity = { orgId: getStoredOrgId(), actorBindingId: getStoredActorBindingId() }
        const { orgId, actorBindingId } = photoIdentity || {}
        const current = photo ? () => {
          checkProposalScope()
          return currentProposalScope() && photoScopeLive && photoTurn === turn
            && Boolean(orgId && actorBindingId) && typeof turnId === 'string'
            && turnId.trim().length > 0 && turnId.length <= 200 && turn?.id === turnId
            && Number.isSafeInteger(turn.seq) && turn.seq > 0 && seq > turn.seq
        } : currentProposalScope
        if (!current()) return
        const result = env.data.result
        if (!result || typeof result !== 'object' || Array.isArray(result)
          || (photo && result.schema !== 'leaf.project-photo-assignment-proposal.v1')
          || typeof result.proposed_digest !== 'string' || !/^[0-9a-f]{64}$/.test(result.proposed_digest)
          || new TextEncoder().encode(JSON.stringify(env)).length > 1024 * 1024) return
        const key = JSON.stringify([sessionId, env.seq, result.proposed_digest])
        deliverProjectPageProposal({ accountScope, activeScope, result: JSON.parse(JSON.stringify(result)), key,
          ...(photo ? { provenance: { sessionId, turnId, seq, orgId, actorBindingId } } : {}),
          isCurrent: current })
      } catch { /* rejected proposals never prevent transcript ingestion */ }
    }
    const stream = openStream(sessionId, 0, {
      onStreamDown: () => { if (active) setConnectionState('retrying') },
      onConnectionState: (state) => { if (active) setConnectionState(state) },
      onEvent: (env) => {
        if (!active) return
        if (env?.session_id && env.session_id !== sessionId) {
          // The transcript still settles an open tool step. Keep only its status
          // in this stream's history so the foreign payload cannot drive actions.
          if (env.type === 'tool_result') {
            const status = { type: 'transcript_tool_status', session_id: sessionId, turn_id: env.turn_id,
              data: { tool: env.data?.tool, ok: env.data?.ok !== false } }
            setEvents(prev => [...prev, status])
          }
          return
        }
        notifyCatalogPublication(env, sessionId, active, sessionIdRef, onCatalogChangedRef, consumeCatalogPublicationRef)
        notifyPageProposal(env)
        if (env.type === 'turn_started' && env.turn_id) {
          serviceTurns.set(env.turn_id, approvalScopeRef.current)
          if (serviceTurns.size > 64) serviceTurns.delete(serviceTurns.keys().next().value)
        }
        if (env.type === 'standard_service_approval_required') {
          const lifetime = serviceTurns.get(env.turn_id)
          const current = () => currentProposalScope() && org && workspaceId() === org
            && getStoredActorBindingId() === actor && approvalScopeRef.current === lifetime
          if (env.session_id !== sessionId || !current()) return
          env = { ...env, current }
        }
        const queued = reconcileQueuedTurn(queueStateRef.current, env)
        const queuedViewKey = `queue:${queueStateRef.current.queuedTurn?.queuedId}`
        const queuedViewLifetime = authoredViewTurns.current.get(queuedViewKey)
        setQueueState(queued.state)
        if (queued.action === 'promote') {
          if (queuedViewLifetime === approvalScopeRef.current) authoredViewTurns.current.set(queued.turn.turnId, queuedViewLifetime)
          authoredViewTurns.current.delete(queuedViewKey)
          if (authoredViewTurns.current.size > 32) authoredViewTurns.current.delete(authoredViewTurns.current.keys().next().value)
          setLocalTurns((prev) => [...prev, queued.turn])
        }
        if (env.type === 'job_linked' && env.data?.job_id) {
          linkTurnWorkFromEvent(env)
          if (!jobSeenRef.current.has(env.data.job_id)) {
            jobSeenRef.current.add(env.data.job_id)
            if (onJobLinked) onJobLinked(env.data.job_id, env.data.tool) // the rail shows the agent-dispatched job
          }
        } else if (env.type === 'tool_result' && env.turn_id && env.data) {
          linkTurnWorkFromEvent(env)
        }
        setEvents((prev) => [...prev, env])
      },
    })
    streamRef.current = stream
    return () => {
      active = false; invalidateProposals()
      logoutProposals(); tokenProposals(); scopeProposals()
      streamRef.current = null; stream.close()
    }
  }, [sessionId]) // eslint-disable-line react-hooks/exhaustive-deps

  const waitingConfirmsCountRef = useRef(0)
  waitingConfirmsCountRef.current = Object.keys(waitingConfirms).length
  const pendingApprovalsJsonRef = useRef('[]')
  pendingApprovalsJsonRef.current = JSON.stringify(pendingApprovals ?? null)
  useEffect(() => {
    let closed = false
    const refresh = async () => {
      try {
        const approvals = await listPendingApprovals(sessionId)
        if (!closed) {
          const filtered = Array.isArray(approvals)
            ? approvals.filter((approval) => !confirmedApprovalsRef.current.has(approval?.confirmation_id))
            : approvals
          const serialized = JSON.stringify(filtered ?? null)
          if (serialized !== pendingApprovalsJsonRef.current) {
            pendingApprovalsJsonRef.current = serialized
            setPendingApprovals(filtered)
          }
          setPendingApprovalsError((prev) => (prev ? false : prev))
          approvalsPollTickRef.current += 1
          if (waitingConfirmsCountRef.current > 0 || turnWaitersRef.current.length > 0) {
            setApprovalsPollTick(approvalsPollTickRef.current)
          }
        }
      } catch {
        if (!closed) setPendingApprovalsError((prev) => (prev ? prev : true))
      }
    }
    refreshApprovalsRef.current = refresh
    void refresh()
    const timer = window.setInterval(refresh, 5000)
    return () => { closed = true; window.clearInterval(timer) }
  }, [sessionId])

  useEffect(() => {
    let closed = false
    let forbidden = false
    const refresh = async () => {
      if (closed || forbidden) return
      setEngineChangesLoading(true)
      if (!engineChangesFlightRef.current) {
        engineChangesFlightRef.current = {
          promise: listEngineChanges(), revision: engineChangesRevisionRef.current,
        }
      }
      const flight = engineChangesFlightRef.current
      const result = await flight.promise
      if (engineChangesFlightRef.current === flight) engineChangesFlightRef.current = null
      if (closed) return
      setEngineChangesLoading(false)
      if (result.kind === 'forbidden') {
        forbidden = true
        setEngineChangesAccess(false)
        setEngineChangesResult(null)
        setAssistantTab('conversation')
      } else if (flight.revision === engineChangesRevisionRef.current) {
        setEngineChangesResult((current) => result.kind === 'ok' ? result : {
          ...result, unread_count: current?.unread_count || 0,
          cards: current?.cards || [],
        })
        if (result.kind === 'ok') setEngineChangesAccess(true)
      }
    }
    const refreshVisible = () => { if (document.visibilityState === 'visible') void refresh() }
    refreshEngineChangesRef.current = refresh
    void refresh()
    const timer = window.setInterval(refreshVisible, 30_000)
    document.addEventListener('visibilitychange', refreshVisible)
    return () => {
      closed = true
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refreshVisible)
      if (refreshEngineChangesRef.current === refresh) refreshEngineChangesRef.current = null
    }
  }, [])

  const patchEngineChange = (cardId, patch) => {
    // A poll begun before an optimistic read must not resurrect its unread
    // badge. The next poll reads the server's reconciled receipt.
    engineChangesRevisionRef.current += 1
    setEngineChangesResult((current) => {
      if (!current?.cards) return current
      const previous = current.cards.find((card) => card.card_id === cardId)
      const unreadDelta = previous && typeof patch.unread === 'boolean'
        ? Number(patch.unread) - Number(!!previous.unread) : 0
      return {
        ...current,
        unread_count: Math.max(0, current.unread_count + unreadDelta),
        cards: current.cards.map((card) => card.card_id === cardId ? { ...card, ...patch } : card),
      }
    })
  }
  const openAssistantTab = (tab) => {
    setAssistantTab(tab)
    if (tab === 'engine-changes') void refreshEngineChangesRef.current?.()
  }

  // Keep the log pinned to the newest event while streaming - but ONLY when
  // the reader is already at (or near) the bottom. Yanking a user who
  // scrolled up to re-read mid-stream is the classic streaming-UI defect
  // (W0 craft #21); the ref tracks proximity from their own scrolls.
  const nearBottomRef = useRef(true)
  const lastReaderGestureRef = useRef(-Infinity)
  const pointerDownOnLogRef = useRef(false)
  const onLogReaderGesture = () => { lastReaderGestureRef.current = Date.now() }
  const onLogPointerDown = () => {
    pointerDownOnLogRef.current = true
    onLogReaderGesture()
    const end = () => {
      pointerDownOnLogRef.current = false
      lastReaderGestureRef.current = Date.now()
    }
    window.addEventListener('pointerup', end, { once: true })
    window.addEventListener('pointercancel', end, { once: true })
  }
  const onLogWheel = (e) => {
    onLogReaderGesture()
    const el = logRef.current
    if (e.deltaY < 0 && el && el.scrollHeight > el.clientHeight + 2) {
      nearBottomRef.current = false
      setAwayFromLatest(true)
    }
  }
  const onLogKeyDown = (e) => {
    if (['PageUp', 'PageDown', 'Home', 'End', 'ArrowUp', 'ArrowDown', ' '].includes(e.key)) {
      onLogReaderGesture()
    }
  }
  const pinToBottom = (el) => {
    if (!el) return
    if (el.scrollHeight - el.scrollTop - el.clientHeight > 1) {
      el.scrollTop = el.scrollHeight
    }
  }
  // Mirrors !nearBottomRef as state so the "Jump to latest" chip renders only
  // while the reader is scrolled away (React bails out on an unchanged value,
  // so a scroll storm re-renders only when the lock actually flips).
  const [awayFromLatest, setAwayFromLatest] = useState(false)
  const onLogScroll = () => {
    const el = logRef.current
    if (!el) return
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM_PX
    if (near) {
      nearBottomRef.current = true
      setAwayFromLatest(false)
    } else if (pointerDownOnLogRef.current || Date.now() - lastReaderGestureRef.current < 1500) {
      nearBottomRef.current = false
      setAwayFromLatest(true)
    } else if (nearBottomRef.current) {
      pinToBottom(el)
    }
  }
  const jumpToLatest = () => {
    const el = logRef.current
    if (el) el.scrollTop = el.scrollHeight
    nearBottomRef.current = true
    setAwayFromLatest(false)
  }
  useEffect(() => {
    const el = logRef.current
    // History backfill also follows until the reader's own scroll releases it.
    if (el && nearBottomRef.current) pinToBottom(el)
  }, [events, logEl])
  // A reader's own new turn resumes following, even after the log was re-seated.
  const latestUserTurnId = (localTurns[localTurns.length - 1] || userTurns[userTurns.length - 1])?.turnId
  const seenUserTurnIdsRef = useRef(null)
  useEffect(() => {
    if (seenUserTurnIdsRef.current === null) {
      seenUserTurnIdsRef.current = new Set(latestUserTurnId ? [latestUserTurnId] : [])
      if (latestUserTurnId) jumpToLatest()
      return
    }
    if (!latestUserTurnId || seenUserTurnIdsRef.current.has(latestUserTurnId)) return
    seenUserTurnIdsRef.current.add(latestUserTurnId)
    jumpToLatest()
  }, [latestUserTurnId]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const el = logEl
    if (!el || typeof ResizeObserver === 'undefined') return undefined
    let previousHeight = el.clientHeight
    const observer = new ResizeObserver(() => {
      const height = el.clientHeight
      if (previousHeight === 0 && height > 0) jumpToLatest()
      else if (nearBottomRef.current) pinToBottom(el)
      previousHeight = height
    })
    observer.observe(el)
    return () => observer.disconnect()
  }, [logEl]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const el = logEl
    if (!el || typeof MutationObserver === 'undefined') return undefined
    const observer = new MutationObserver(() => {
      if (nearBottomRef.current) pinToBottom(el)
    })
    observer.observe(el, { childList: true, subtree: true, characterData: true })
    return () => observer.disconnect()
  }, [logEl])
  // The chip's End keycap is live, and only while the chip is shown. It
  // defers to anything nearer that handled the key (the tab strip's roving
  // End) and never steals End from a text field or from outside this panel.
  const cardRef = useRef(null)
  const [chatSizeScope, setChatSizeScope] = useState(() => composerDraftAccountScope())
  useEffect(() => {
    const syncScope = () => setChatSizeScope(composerDraftAccountScope())
    const unsubScope = subscribeActiveScope(syncScope)
    const unsubToken = subscribeTokenStored(syncScope)
    return () => { unsubScope(); unsubToken() }
  }, [])
  const chatSize = useChatPanelSize({ scopeKey: chatSizeScope, cardRef })
  const [inDock, setInDock] = useState(false)
  useLayoutEffect(() => {
    setInDock(Boolean(cardRef.current?.closest?.('.command-transcript-host')))
  }, [logEl, assistantTab])
  useEffect(() => {
    if (assistantTab !== 'conversation' || !awayFromLatest) return undefined
    const onEnd = (e) => {
      if (e.key !== 'End' || e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return
      const target = e.target
      if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName || ''))) return
      if (target !== document.body && !cardRef.current?.contains(target)) return
      e.preventDefault()
      jumpToLatest()
    }
    document.addEventListener('keydown', onEnd)
    return () => document.removeEventListener('keydown', onEnd)
  }, [assistantTab, awayFromLatest]) // eslint-disable-line react-hooks/exhaustive-deps

  // Fold the raw §3 envelopes into renderable turns. Feed items preserve the
  // interleaving (text · tool chips · job links · confirm cards) exactly as
  // the events arrived; confirmation_resolved reconciles cards cross-turn.
  const model = useMemo(() => {
    const turns = []
    const byId = new Map()
    const decisions = new Map() // confirmation_id -> {approved, by}
    const plans = new Map()
    const approvedConfirmTurns = new Map() // confirmation_id -> approved confirm turn
    const planAuthoring = new Map() // plan confirmation_id -> change_set_id
    const changeSets = new Set()
    const authoringById = new Map()
    const serviceCards = new Map()
    const questionCards = new Map()
    let openQuestions = []
    const completed = new Set()
    let quota = false
    let quotaRetry = null
    let grant = false
    let grantRefused = null
    const turnOf = (id) => {
      const key = id || `_${turns.length}`
      let t = byId.get(key)
      if (!t) {
        t = { turnId: key, feed: [], usage: null, stopReason: null, started: false, openCalls: [] }
        byId.set(key, t)
        turns.push(t)
      }
      return t
    }
    for (const env of events) {
      if (env.session_id && env.session_id !== sessionId) continue
      const type = env.type
      const data = env.data || {}
      if (type === 'transcript_tool_status') {
        const open = byId.get(env.turn_id)?.openCalls.find(call => call.tool === data.tool && call.ok === null)
        if (open) {
          open.ok = data.ok
          open.statusOnly = true
        }
        continue
      }
      if (type === 'confirmation_resolved') {
        decisions.set(data.confirmation_id, { approved: !!data.approved, by: data.by || null })
        continue
      }
      if (type === 'session_state') continue
      // Queue bookkeeping events carry NO turn_id — letting them fall through
      // to turnOf() would mint an empty synthetic turn per event (an `_N` key)
      // and render a blank bubble. They are transcript-only records.
      if (type === 'turn_queued' || type === 'turn_queue_dropped') continue
      // T1 overlay lifecycle events likewise carry NO turn_id and are not
      // chat content — useOverlay owns them. Falling through would mint the
      // same blank synthetic bubble the queue events used to.
      if (type === 'overlay_proposed' || type === 'overlay_decided'
          || type === 'overlay_revoked') continue
      const t = turnOf(env.turn_id)
        if (type === 'turn_started') {
          for (const item of openQuestions) {
            if (item.turnId !== t.turnId) item.closed = true
          }
          openQuestions = openQuestions.filter(item => !item.closed)
          const answered = questionCards.get(data.answers?.question_id)
          if (answered) {
            answered.closed = true
            answered.answers = data.answers.answers
          }
          const confirmCid = data.confirm?.confirmation_id || data.confirm?.confirmationId
          if (data.confirm?.approved && confirmCid) {
            t.planId = confirmCid
            approvedConfirmTurns.set(confirmCid, t)
          }
          for (const earlier of turns) {
            if (earlier !== t && earlier.started && !earlier.stopReason) {
              earlier.stopReason = 'superseded'
              completed.add(earlier.turnId)
            }
          }
          t.started = true
          t.canResend = !data.confirm && !data.answers && !data.images?.length
          if (typeof data.text === 'string' && data.text.trim()) t.userText = data.text
          t.images = thumbnailImages(data.images)
          t.imageDescriptors = (data.images || []).filter((image) => !image?.data)
          quota = false; quotaRetry = null; grant = false; grantRefused = null // a fresh turn clears the paused banners
      } else if (type === 'text_delta') {
        const last = t.feed[t.feed.length - 1]
        // A marked machine summary is its own block, so its chip attributes
        // exactly the marked text; unmarked deltas merge exactly as before.
        const writtenBy = writtenByOf(data)
        if (last && last.kind === 'text' && (last.writtenBy || null) === writtenBy) last.text += data.text || ''
        else t.feed.push({ kind: 'text', text: data.text || '', writtenBy })
      } else if (type === 'tool_call') {
        // `args` is OPTIONAL on the wire: when the backend sends it the chip
        // becomes expandable, otherwise the chip is exactly what it is today.
        const chip = { id: data.call_id || env.seq || t.feed.length, tool: data.tool, summary: data.args_summary || '', ok: null, result: null, args: data.args }
        t.openCalls.push(chip)
        t.feed.push({ kind: 'tool', chip })
      } else if (type === 'tool_result') {
        // Pair with the earliest still-open call for the same tool.
        const open = t.openCalls.find((c) => c.tool === data.tool && (c.ok === null || c.statusOnly))
        const writtenBy = writtenByOf(data)
        const result = { ok: data.ok !== false, result: data.summary || '', fullResult: data.result, writtenBy }
        if (open) Object.assign(open, result, { statusOnly: false })
        else t.feed.push({ kind: 'tool', chip: { id: data.call_id || env.seq || t.feed.length, tool: data.tool, summary: '', ...result } })
        if (data.tool === 'author_tool') {
          const id = data.result?.change_set_id || data.result?.receipt?.change_set_id || data.change_set_id
          const buildStatus = authorBuildStatus(data)
          if (typeof id === 'string' && id) {
            if (!changeSets.has(id)) {
              changeSets.add(id)
              const planId = data.result?.plan_confirmation_id || open?.args?.plan_confirmation_id || t.planId
              if (planId) planAuthoring.set(planId, id)
              const authoringItem = { kind: 'authoring', id, planId, status: buildStatus }
              authoringById.set(id, authoringItem)
              t.feed.push(authoringItem)
            } else if (buildStatus && authoringById.has(id)) {
              authoringById.get(id).status = buildStatus
            }
          }
        } else {
          const id = data.result?.change_set_id || data.result?.receipt?.change_set_id || data.change_set_id
          const buildStatus = typeof id === 'string' && authoringById.has(id) ? authorBuildStatus(data) : null
          if (buildStatus) authoringById.get(id).status = buildStatus
        }
      } else if (type === 'job_linked') {
        t.feed.push({
          kind: 'job',
          jobId: data.job_id,
          tool: data.tool || null,
          status: typeof data.status === 'string' ? data.status : null,
        })
      } else if (type === 'proposed_run') {
        t.feed.push({
          kind: 'proposal', id: data.confirmation_id, tool: data.tool,
          params: data.params || {}, capability: data.capability || null,
          rationale: data.rationale || '', expiresAt: expiryMs(data.expires_at),
        })
      } else if (type === 'standard_service_approval_required') {
        const previous = serviceCards.get(data.approval_id)
        if (!previous) {
          const item = { kind: 'integration', approval: data, current: env.current, turn: env.turn_id }
          serviceCards.set(data.approval_id, item)
          t.feed.push(item)
        } else if (previous.approval.argument_digest !== data.argument_digest || previous.turn !== env.turn_id) {
          previous.invalid = true
        }
      } else if (type === 'standard_service_approval_receipt' || type === 'standard_service_approval_status') {
        const card = serviceCards.get(data.approval_id)
        if (card && card.turn === env.turn_id) {
          if (data.status === 'completed' && typeof data.receipt_id === 'string' && /^[a-f0-9]{64}$/.test(data.receipt_id)) card.receipt = data.receipt_id
          if (data.status === 'uncertain') card.uncertain = true
        }
      } else if (type === 'confirmation_required') {
        t.feed.push({ kind: 'confirm', id: data.confirmation_id, confirmKind: data.kind || null, payload: data.payload || null,
          expiresAt: expiryMs(data.expires_at) })
      } else if (type === 'question_required') {
        t.feed.push({ kind: 'question', id: data.question_id, question: data.question || '', options: data.options || [] })
      } else if (type === 'questions_required' && data.question_id && Array.isArray(data.questions)
          && data.questions.length >= 1 && data.questions.length <= 4) {
        const item = { kind: 'questions', id: data.question_id, questions: data.questions, turnId: t.turnId }
        questionCards.set(item.id, item)
        openQuestions.push(item)
        t.feed.push(item)
      } else if (type === 'plan_proposed' && data.confirmation_id && data.plan) {
        const prior = plans.get(data.supersedes)
        if (prior) prior.replacedBy = data.revision
        // The server-stamped expires_at is the effective decision deadline and
        // is authoritative; ts + 30 min is only an estimate for older events.
        const proposedAt = Date.parse(env.ts)
        const stamped = expiryMs(data.expires_at)
        const item = { kind: 'plan', id: data.confirmation_id, proposal: data,
          authoritativeExpiry: stamped != null,
          expiresAt: stamped ?? (Number.isFinite(proposedAt) ? proposedAt + 1800 * 1000 : null) }
        plans.set(item.id, item)
        t.feed.push(item)
      } else if (type === 'turn_usage') {
        t.usage = data
      } else if (type === 'turn_complete') {
        t.stopReason = data.stop_reason || 'end_turn'
        completed.add(t.turnId)
        if (isProviderLimit(t.stopReason)) {
          quota = true
          quotaRetry ??= { ...data, observed: Date.parse(env.ts), turn: t }
        }
      } else if (type === 'error') {
        const code = String(data.error?.error_code || '').toLowerCase()
        if (isProviderLimit(code)) {
          quota = true
          // A terminal provider error may be the last durable event. Finish
          // only its turn; never replay the request or its consumed approval.
          t.stopReason = code
          completed.add(t.turnId)
          quotaRetry = { ...data.error, observed: Date.parse(env.ts), turn: t }
        } else if (code === 'authentication_failed' || code === 'oauth_org_not_allowed') {
          grantRefused = { code, text: t.userText || null }
          t.refused = true
        } else if (code === 'grant_required') grant = true
        else t.feed.push({ kind: 'error', code, message: humanizeError(STOP_NOTES[code] || data.error?.message || 'The assistant could not finish this reply. Try again.') })
        if (typeof data.stop_reason === 'string' && data.stop_reason) {
          if (!t.stopReason) t.stopReason = data.stop_reason
          completed.add(t.turnId)
        }
        if (data.error?.retryable === false) {
          if (!t.stopReason) t.stopReason = code || 'error'
          completed.add(t.turnId)
        }
      }
    }
    // A stop can confirm completion before the terminal event is recovered.
    for (const turnId of endedTurns) {
      const t = turnOf(turnId)
      if (!t.stopReason) t.stopReason = 'end_turn'
      completed.add(turnId)
    }
    // The turn an interrupt would end: started, not yet terminal. Held as the
    // turn ITSELF (not just a boolean) so Stop/Esc can name the exact turn_id
    // — the server refuses a stale one rather than ending its replacement.
    const activeTurn = turns.find((t) => t.started && !t.stopReason && !stoppedTurns.has(t.turnId)) || null
    const active = !!activeTurn
    // Latest usage tick wins the status strip: context% is a running session
    // reading, not a per-turn one, so the newest turn_usage is the truth.
    let latestUsage = null
    for (const t of turns) if (t.usage) latestUsage = t.usage
    return { turns, decisions, plans, approvedConfirmTurns, planAuthoring, completed, quota, quotaRetry, grant, grantRefused, active, latestUsage,
             activeTurnId: activeTurn ? activeTurn.turnId : null }
  }, [sessionId, events, stoppedTurns, endedTurns])
  modelActiveRef.current = model.active
  turnCompletionsRef.current = model.completed.size

  // Durable turn text survives remounts. Current App-dispatched turns and
  // panel-sent follow-ups retain their existing precedence, keyed by turn_id.
  const allUserTurns = useMemo(() => [...userTurns, ...localTurns], [userTurns, localTurns])

  // onTurnSettled(turnId) fires once per turn this panel saw go live and then
  // settle (completed, stopped or failed). A turn sent from this panel or App is
  // live from the send, so a fast turn whose start and end land in one render
  // still notifies. A transcript replay that arrives already settled never
  // qualifies, so history costs no refresh.
  const liveTurnsRef = useRef({ sessionId: null, seen: new Set(), notified: new Set() })
  useEffect(() => {
    const live = liveTurnsRef.current
    if (live.sessionId !== sessionId) {
      live.sessionId = sessionId
      live.seen = new Set()
      live.notified = new Set()
    }
    if (model.activeTurnId) live.seen.add(model.activeTurnId)
    for (const u of allUserTurns) if (u.turnId) live.seen.add(u.turnId)
    for (const turnId of live.seen) {
      if (!model.completed.has(turnId) || live.notified.has(turnId)) continue
      live.notified.add(turnId)
      try { onTurnSettledRef.current?.(turnId) } catch { /* the meter never breaks the transcript */ }
    }
  }, [sessionId, model, allUserTurns])
  const userTextByTurn = useMemo(() => {
    const m = new Map()
    for (const t of model.turns) if (t.userText) m.set(t.turnId, t.userText)
    for (const u of allUserTurns) if (u.turnId && u.text) m.set(u.turnId, u.text)
    return m
  }, [allUserTurns, model.turns])

  const localImagesByTurn = useMemo(() => {
    const m = new Map()
    for (const u of allUserTurns) if (u.turnId && u.images) m.set(u.turnId, thumbnailImages(u.images))
    return m
  }, [allUserTurns])

  // Sent turns whose events haven't streamed in yet — render as pending bubbles.
  const knownTurnIds = useMemo(() => new Set(model.turns.map((t) => t.turnId)), [model])
  const pendingUserTurns = allUserTurns.filter((u) => u.turnId && u.text && !knownTurnIds.has(u.turnId))

  // Keep focus while a turn runs, but prevent edits and duplicate sends.
  const lastUser = allUserTurns[allUserTurns.length - 1] || null
  const awaitingTurn = !!(lastUser && lastUser.turnId && !model.completed.has(lastUser.turnId) && !stoppedTurns.has(lastUser.turnId))
  const busy = sending || model.active || awaitingTurn
  // A plan card waits only on a send or a streaming turn. The awaitingTurn
  // latch is the composer's pre-stream guard; a tracked turn whose events never
  // settle must not keep a newer plan's Approve disabled. PlanCard keeps its
  // own in-flight guard and the 409 turn_in_progress retry.
  const planBusy = sending || model.active

  useEffect(() => {
    if (wasBusyRef.current && !busy) restoreComposerFocus()
    wasBusyRef.current = busy
  }, [busy]) // eslint-disable-line react-hooks/exhaustive-deps

  // The turn Stop/Esc would end. `model.activeTurnId` is the streaming turn;
  // before its first event lands there is still a dispatched turn to
  // interrupt, which is what the awaiting fallback covers.
  const stoppableTurnId = model.activeTurnId
    || (awaitingTurn && lastUser ? lastUser.turnId : null)
  const stopping = useStopBusy(stoppableTurnId)

  const linkedJobsForTurn = useCallback((turnId) => {
    const turn = model.turns.find((item) => item.turnId === turnId)
    if (!turn) return []
    const linked = []
    for (const item of turn.feed) {
      if (item.kind === 'job' && item.jobId) {
        if (!isTerminalStatus(item.status)) {
          linked.push({ id: item.jobId, kind: 'job', label: item.tool || item.jobId, status: item.status ?? null })
        }
      } else if (item.kind === 'authoring' && item.id) {
        if (ACTIVE_BUILD_STATUSES.has(item.status)) {
          const plan = model.plans.get(item.planId)?.proposal
          linked.push({ id: item.id, kind: 'build', label: plan?.title || 'Tool build', status: item.status })
        }
      } else if (item.kind === 'tool' && item.chip?.fullResult && typeof item.chip.fullResult === 'object') {
        const resultStatus = toolResultStatus({ ok: item.chip.ok, result: item.chip.fullResult })
        const jobId = item.chip.fullResult.job_id
        if (typeof jobId === 'string' && jobId && JOB_STARTER_TOOLS.has(item.chip.tool) && !isTerminalStatus(resultStatus)) {
          linked.push({ id: jobId, kind: 'job', label: item.chip.fullResult.tool || item.chip.tool || jobId, status: resultStatus })
        }
        const runId = item.chip.fullResult.run_id
        if (typeof runId === 'string' && runId && LAB_RUN_STARTER_TOOLS.has(item.chip.tool) && !isTerminalStatus(resultStatus)) {
          linked.push({ id: runId, kind: 'lab_run', label: item.chip.tool || runId, status: resultStatus })
        }
      }
    }
    return linked
  }, [model.plans, model.turns])

  const handleStopOutcomeRef = useRef(null)
  handleStopOutcomeRef.current = (outcome) => {
    if (!outcome || outcome.noop) return
    if (sessionIdRef.current !== sessionId) return
    void streamRef.current?.reconcile?.()
    if (outcome.turnError) {
      setSendErr(bannerFor(outcome.turnError))
      // A refused stop leaves the turn running: Escape may ask again.
      setEscapeStoppedTurn(null)
    } else if (outcome.turnStatus === 'already_ended') {
      setEndedTurns((prev) => new Set([...prev, outcome.turnId]))
    } else if (outcome.turnStatus === 'cancelled' || outcome.turnStatus === 'already_stopped') {
      setStoppedTurns((prev) => new Set([...prev, outcome.turnId]))
      track('conversation.truncated', { reason: 'user_stop' }) // P2: interrupt ends the turn's output early
    }
    try { onTurnStoppedRef.current?.(outcome) } catch { /* host cleanup never breaks transcript */ }
  }
  const onStopSettled = useCallback((outcome) => handleStopOutcomeRef.current?.(outcome), [])

  useEffect(() => {
    if (!busy || !stoppableTurnId) return undefined
    stopOwner.registerTurn(stoppableTurnId, {
      sessionId,
      cancelTurn: ({ sessionId: sid, turnId: tid, signal }) => cancelTurn(sid, tid, { signal }),
      onStopped: onStopSettled,
    })
    return () => stopOwner.unregisterTurn(stoppableTurnId)
  }, [busy, onStopSettled, sessionId, stoppableTurnId])

  const stop = () => {
    if (!stoppableTurnId || stopping) return Promise.resolve(null)
    setSendErr(null)
    return stopOwner.stop(stoppableTurnId, {
      sessionId,
      jobs: linkedJobsForTurn(stoppableTurnId),
      cancelTurn: ({ sessionId: sid, turnId: tid, signal }) => cancelTurn(sid, tid, { signal }),
      onStopped: onStopSettled,
    })
  }

  const dockReporter = useDockPanelReporter()
  const stopRef = useRef(stop)
  stopRef.current = stop
  const canDockStop = Boolean(busy && stoppableTurnId)
  useEffect(() => {
    if (!dockReporter) return undefined
    dockReporter.reportStopState({
      canStop: canDockStop,
      stopping,
      label: 'Stop',
      onStop: () => stopRef.current?.(),
    })
    return undefined
  }, [dockReporter, canDockStop, stopping])
  useEffect(() => {
    if (!dockReporter) return undefined
    return () => dockReporter.reportStopState(null)
  }, [dockReporter])

  // Esc interrupts, matching the terminal client, wherever focus is in the page.
  // S27: through the one owner stack at the run layer. Every menu, sheet,
  // drawer, open card or proposal above it closes first, the stack consumes
  // the key so App's ladder never also reads it, and it is an owner only while
  // there is actually a turn to stop that Escape has not already asked to
  // stop; otherwise the key is left alone.
  useEscapeOwner('converse-interrupt',
    assistantTab === 'conversation' && busy && !!stoppableTurnId && escapeStoppedTurn !== stoppableTurnId,
    () => { setEscapeStoppedTurn(stoppableTurnId); void stop() }, { layer: 'run' })

  const attachmentPayloads = async () => Promise.all(attachments.map((image) => new Promise((resolve, reject) => {
    const reader = new FileReader()
    const fail = () => reject(Object.assign(new Error('Could not read the image attachment. Remove it and attach it again.'), { attachmentRead: true }))
    reader.onerror = fail
    reader.onabort = fail
    reader.onload = () => {
      const data = String(reader.result || '').split(',', 2)[1] || ''
      resolve({ media_type: image.media_type, data })
    }
    try { reader.readAsDataURL(image.file) } catch { fail() }
  })))

  const buildTurnContext = () => projectContext ? {
    projectContext: {
      project_id: projectContext.project_id,
      input_version_id: projectContext.input_version_id,
    },
  } : {}
  const sendAuthoringTurn = text => postMessage(sessionId, { text, ...buildTurnContext() })

  // allowSecretOnce is the "Send anyway" click's authorisation, carried as a
  // PARAMETER into the one postMessage it authorises. Nothing here remembers
  // it: a click that lands while the box is busy returns early below and
  // authorises exactly nothing, which is the fail-closed direction and the
  // round-3 fix for the latch two earlier rounds shipped.
  const send = async (nextText = input, { allowSecretOnce = false, includeAttachments = true, clearInput = true } = {}) => {
    const text = String(nextText).trim()
    if ((!text && !(includeAttachments && attachments.length)) || busy) return false
    // Capture before reading image files or waiting for either transport try.
    const turnContext = buildTurnContext()
    const authoredViewLifetime = approvalScopeRef.current
    let delivered = false
    setSending(true); setSendErr(null)
    restoreComposerFocus()
    const accept = (res, images) => {
      if (res.status === 'queued') {
        if (res.queued_id && approvalScopeRef.current === authoredViewLifetime) {
          authoredViewTurns.current.set(`queue:${res.queued_id}`, authoredViewLifetime)
          if (authoredViewTurns.current.size > 32) authoredViewTurns.current.delete(authoredViewTurns.current.keys().next().value)
        }
        const queued = acceptQueuedTurn(queueStateRef.current, {
          queuedId: res.queued_id || null,
          text,
        })
        setQueueState(queued.state)
        if (queued.action === 'promote') {
          if (approvalScopeRef.current === authoredViewLifetime) authoredViewTurns.current.set(queued.turn.turnId, authoredViewLifetime)
          authoredViewTurns.current.delete(`queue:${res.queued_id}`)
          setLocalTurns((prev) => [...prev, queued.turn])
        }
      } else {
        if (approvalScopeRef.current === authoredViewLifetime && sessionIdRef.current === sessionId) {
          authoredViewTurns.current.set(res.turn_id, authoredViewLifetime)
          if (authoredViewTurns.current.size > 32) authoredViewTurns.current.delete(authoredViewTurns.current.keys().next().value)
        }
        setLocalTurns((prev) => [...prev, { turnId: res.turn_id, text, images }])
      }
      if (clearInput) setInput('')
      if (ticketsEnabled && text) {
        setTicketCue({ key: res.turn_id || res.queued_id || String(Date.now()), text })
      }
      if (includeAttachments) {
        clearAttachments()
        setAttachmentError(null)
      }
      // The send landed, so whatever refusal was on screen is spent.
      setSecretNotice(null)
    }
    try {
      const images = includeAttachments ? await attachmentPayloads() : []
      try {
        accept(await postMessage(sessionId, {
          ...(text ? { text } : {}),
          ...(images.length ? { images } : {}),
          ...turnContext,
          allowSecretOnce,
        }), images)
        track('conversation.message_sent', { input_kind: text ? 'typed' : 'image_only', text_len: text.length })
      } catch (e) {
        if (!shouldRetryWithQueue(classifyAgentError(e), { text, images })) throw e
        accept(await postMessage(sessionId, { text, queue: true, allowSecretOnce,
          ...turnContext,
        }), images)
        // P2: the direct post failed (turn busy) and the queued retry landed —
        // the panel recovered the send rather than surfacing an error.
        track('conversation.recovered', { reason: 'busy_retry_queued' })
      }
      delivered = true
    } catch (e) {
      // A credential refusal never left the browser, so it is NOT a send
      // failure banner ("the assistant is unavailable" would be a lie about a
      // client-side decision). It renders as this composer's own notice.
      if (isSecretRefused(e)) setSecretNotice(e.refusal)
      else if (e.attachmentRead) setAttachmentError(humanizeError(e))
      else setSendErr({ ...bannerFor(e), retryText: includeAttachments && attachments.length ? null : text })
    } finally {
      setSending(false)
    }
    return delivered
  }

  const answerQuestion = async (questionId, optionLabel) => {
    const choice = chooseQuestionOption(questionChoices, events, questionId, optionLabel)
    if (choice.action !== 'send') return
    // A refusal raised by an app-supplied choice string has no text of its own
    // for the user to edit, so the reply box's onChange can never retire it.
    // The next choice does instead: picking again is the natural next act on
    // this surface, and it is what that notice was about.
    setSecretNotice(null)
    setQuestionChoices(choice.state)
    if (!await send(choice.text)) {
      setQuestionChoices((state) => clearSendingQuestion(state, questionId))
    }
  }

  useEffect(() => {
    if (drawingUpload?.busy || drawingUpload?.error || drawingUpload?.attachError) {
      setUploadNoticeDismissed(false)
    }
  }, [drawingUpload?.busy, drawingUpload?.error, drawingUpload?.attachError])

  const startDrawingUpload = (file) => {
    if (!allowDrawings || !file) return
    setAttachmentError(null)
    setUploadNoticeDismissed(false)
    if (!drawingUpload) {
      const name = typeof file.name === 'string' && file.name.trim() ? file.name.trim() : 'drawing'
      setDropFallbackNotice(`Uploading ${name}. It will open here when ready.`)
    } else {
      setDropFallbackNotice(null)
    }
    onUploadDrawing(file)
  }
  const attachImageResult = (result) => {
    if (result.error) { setAttachmentError(humanizeError(result.error)); return false }
    if (!result.attachments.length) return false
    setAttachmentError(null)
    setAttachments((current) => [...current, ...result.attachments.map((image) => {
      const thumbnailUrl = URL.createObjectURL(image.file)
      attachmentUrlsRef.current.add(thumbnailUrl)
      return { ...image, id: `${Date.now()}-${Math.random()}`, thumbnailUrl }
    })])
    return true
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
    if (busy) { e.preventDefault(); return }
    const result = clipboardImagesToAttachments(e.clipboardData?.items, attachments)
    if (result.error || result.attachments.length) e.preventDefault()
    attachImageResult(result)
  }
  const acceptsDrag = (dataTransfer) => {
    const types = [...(dataTransfer?.types || [])]
    return types.includes('Files') || !!dataTransfer?.files?.length || types.length === 0
  }
  const onDragEnter = (e) => {
    if (!acceptsDrag(e.dataTransfer)) return
    e.preventDefault()
    dragDepthRef.current += 1
    setDragging(true)
  }
  const onDragOver = (e) => {
    if (!acceptsDrag(e.dataTransfer)) return
    e.preventDefault()
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
  }
  const onDragLeave = () => {
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1)
    if (dragDepthRef.current === 0) setDragging(false)
  }
  const onDrop = (e) => {
    dragDepthRef.current = 0
    setDragging(false)
    const files = [...(e.dataTransfer?.files || [])]
    if (!files.length) return
    e.preventDefault()
    const classified = classifyComposerFiles(files, {
      allowDrawings,
      allowImages: true,
      drawingAccepted,
    })
    if (classified.images.length && !busy) {
      const items = classified.images.map((file) => ({ kind: 'file', type: file.type || '', getAsFile: () => file }))
      attachImageResult(clipboardImagesToAttachments(items, attachments))
    }
    if (classified.drawings.length) startDrawingUpload(classified.drawings[0])
    if (classified.error) {
      setAttachmentError(classified.error)
    } else if (classified.images.length && busy) {
      setAttachmentError('Wait for the current reply to finish, then drop the image again.')
    } else if (classified.drawings.length > 1) {
      setAttachmentError('One drawing imports at a time. Uploading the first dropped file.')
    }
  }
  const removeAttachment = (id) => setAttachments((current) => {
    const found = current.find((image) => image.id === id)
    releaseAttachment(found)
    return current.filter((image) => image.id !== id)
  })
  const uploadNotice = !uploadNoticeDismissed && drawingUpload && drawingUpload.active !== false
    ? composerDrawingStatus(drawingUpload)
    : (!uploadNoticeDismissed && dropFallbackNotice ? { kind: 'busy', text: dropFallbackNotice, canRetry: false } : null)

  // §7 split-turn decision: (a) record the approval, (b) post the confirm
  // message that starts the resume turn. Optimistic local mark; the
  // confirmation_resolved event is the authoritative reconciliation.
  // Retry-safe: when (a) succeeded but (b) failed, a retry click re-enters
  // with the decision already recorded — (a)'s already-decided 409 is
  // non-fatal so (b) can still start the resume before the approval TTL.
  // The confirm payload uses the harness §1 camelCase key (confirmationId):
  // the app forwards req.confirm verbatim, and the harness messages route
  // accepts no other spelling.
  const decide = async (
    confirmationId, ok, blocked = false, owningSessionId = sessionId,
    decisionRecorded = false, isWrite = false, tool = null, isSolve = false, autoRetry = false,
  ) => {
    if (deciding || (ok && blocked)) return
    // One decide() per confirmation at a time: the automatic retry and a
    // manual click can never both post the confirm.
    if (confirmInFlightRef.current.has(confirmationId)) return
    confirmInFlightRef.current.add(confirmationId)
    // A manual decision supersedes any confirm still waiting on the turn.
    if (!autoRetry) setWaitingConfirms((m) => withoutKey(m, confirmationId))
    const requestedContext = projectContext
    const requestedRevision = approvalScopeRef.current.revision
    const lifetime = sessionLifetimeRef.current
    // This request still belongs to the session lifetime it started in. A late
    // answer from an older session never touches the current one's state.
    const live = () => sessionLifetimeRef.current === lifetime && sessionIdRef.current === owningSessionId
    const prepare = prepareApprovedProjectRunRef.current
    const current = () => approvalScopeRef.current.revision === requestedRevision
      && live()
      && projectContextRef.current?.project_id === requestedContext?.project_id
      && projectContextRef.current?.input_version_id === requestedContext?.input_version_id
      && !(ok && isWrite && (writeLockedRef.current || engineDirtyRef.current))
    const completionsAtSend = turnCompletionsRef.current
    confirmSendsRef.current.set(confirmationId, (confirmSendsRef.current.get(confirmationId) || 0) + 1)
    setDeciding(confirmationId); setSendErr(null)
    try {
      if (ok && isWrite && !(writeLockedRef.current || engineDirtyRef.current)) onBeforeWriteApprovalRef.current?.()
      const res = await resolveApproval(
        confirmationId, owningSessionId, ok, decisionRecorded, {
          // A denial confirm is never posted once the panel left the session
          // or scope it was decided in; approvals get the same check from
          // beforeResume below, which resolveApproval runs at the same point.
          ...(ok ? {} : { isCurrent: current }),
          beforeResume: async () => {
            if (!current()) return false
            if (!ok || !(isWrite || isSolve) || !requestedContext
              || (canonicalProjectWriteTools && !canonicalProjectWriteTools.has(tool))) return true
            if (typeof prepare !== 'function') return false
            let grant
            try {
              grant = await prepare({ confirmationId, sessionId: owningSessionId,
                projectContext: requestedContext })
            } catch { return false }
            if (!grant) return false
            if (!current() || !grant.isCurrent()) { await grant.revoke(); return false }
            return true
          },
        })
      if (!live()) return
      if (res.held) {
        await refreshApprovalsRef.current?.()
        return
      }
      confirmedApprovalsRef.current.add(confirmationId)
      setDecidedLocal((m) => ({ ...m, [confirmationId]: ok }))
      setPendingApprovals((current) => current.filter(
        (approval) => approval.confirmation_id !== confirmationId))
      if (owningSessionId === sessionId) {
        setLocalTurns((prev) => [...prev, { turnId: res.turn_id, text: null }])
      }
    } catch (e) {
      if (!live()) return
      const kind = classifyAgentError(e)
      // 409 turn_in_progress: the decision is recorded, only the confirm
      // message was refused while a turn runs. Park it and retry when that
      // turn ends (or on the next approvals poll), up to MAX_CONFIRM_SENDS
      // sends in total, instead of parking the row on Resume. A turn that
      // started AND finished while this request was in flight counts as seen,
      // so the retry fires at once rather than waiting for a poll.
      if (kind === 'busy' && (confirmSendsRef.current.get(confirmationId) || 0) < MAX_CONFIRM_SENDS) {
        const turnEnded = turnCompletionsRef.current > completionsAtSend
        setWaitingConfirms((m) => ({
          ...m,
          [confirmationId]: {
            phase: 'waiting', ok, blocked, owningSessionId, isWrite, tool, isSolve,
            lifetime, revision: requestedRevision,
            sawActive: modelActiveRef.current || turnEnded, armedTick: approvalsPollTickRef.current,
          },
        }))
        return
      }
      setSendErr(bannerFor(e))
      if (kind === 'confirmation_expired') {
        setExpiredApprovals((m) => ({ ...m, [confirmationId]: true }))
      }
      if (kind === 'approval_stale') {
        setStaleApprovals((m) => ({ ...m, [confirmationId]: true }))
      }
      if (kind === 'approval_stale' || kind === 'confirmation_expired' || kind === 'not_found') {
        setPendingApprovals((current) => current.filter(
          (approval) => approval.confirmation_id !== confirmationId))
      }
    } finally {
      confirmInFlightRef.current.delete(confirmationId)
      // Only the request that owns the current state settles it: an older
      // session's late finally never re-enables this session's buttons.
      if (live()) {
        if (autoRetry) {
          setWaitingConfirms((m) => (m[confirmationId]?.phase === 'retrying' ? withoutKey(m, confirmationId) : m))
        }
        setDeciding((d) => (d === confirmationId ? null : d))
      }
    }
  }

  // A parked confirm may only retry for the session lifetime and approval
  // scope it was decided in.
  const parkedIsCurrent = (entry) => entry.lifetime === sessionLifetimeRef.current
    && entry.owningSessionId === sessionIdRef.current
    && entry.revision === approvalScopeRef.current.revision

  // Wakes confirms parked on 409 turn_in_progress. The trigger is the panel's
  // own turn-completion signal (model.active going false) once the blocking
  // turn has been seen, or, when the panel never saw that turn, the next
  // completed 5 s approvals poll. A retry refused again with 409 re-parks
  // until MAX_CONFIRM_SENDS sends; any other failure falls back to the Resume
  // row. An entry from another session lifetime or approval scope is dropped
  // unsent, so its row falls back to Resume in the scope it belongs to.
  useEffect(() => {
    const ids = Object.keys(waitingConfirms)
    if (!ids.length) return
    const stale = ids.filter((id) => waitingConfirms[id].phase === 'waiting' && !parkedIsCurrent(waitingConfirms[id]))
    if (stale.length) {
      setWaitingConfirms((m) => stale.reduce((next, id) => withoutKey(next, id), m))
      return
    }
    if (model.active) {
      if (ids.some((id) => waitingConfirms[id].phase === 'waiting' && !waitingConfirms[id].sawActive)) {
        setWaitingConfirms((m) => {
          const next = { ...m }
          for (const id of Object.keys(next)) {
            if (next[id].phase === 'waiting' && !next[id].sawActive) next[id] = { ...next[id], sawActive: true }
          }
          return next
        })
      }
      return
    }
    if (deciding) return
    const id = ids.find((key) => waitingConfirms[key].phase === 'waiting'
      && !confirmInFlightRef.current.has(key)
      && (waitingConfirms[key].sawActive || approvalsPollTick > waitingConfirms[key].armedTick))
    if (!id) return
    const entry = waitingConfirms[id]
    setWaitingConfirms((m) => (m[id] ? { ...m, [id]: { ...m[id], phase: 'retrying' } } : m))
    void decide(id, entry.ok, entry.blocked, entry.owningSessionId, true,
      entry.isWrite, entry.tool, entry.isSolve, true)
  }, [waitingConfirms, model.active, deciding, approvalsPollTick]) // eslint-disable-line react-hooks/exhaustive-deps

  // PlanCard confirms parked on 409 turn_in_progress. They share the rows'
  // in-flight guard and send count per confirmation id, and wake on the same
  // signals: the blocking turn seen and ended (a turn that ended while the
  // refused request was in flight counts as seen), or the next completed
  // approvals poll. A waiter from an older session lifetime resolves false, so
  // its card falls back to Resume instead of posting into another session.
  const turnWaitersRef = useRef([])
  const [turnWaiterTick, setTurnWaiterTick] = useState(0)
  const planConfirmGate = useMemo(() => ({
    claim: (id) => {
      if (confirmInFlightRef.current.has(id)) return false
      confirmInFlightRef.current.add(id)
      return true
    },
    release: (id) => { confirmInFlightRef.current.delete(id) },
    countSend: (id) => {
      const sends = (confirmSendsRef.current.get(id) || 0) + 1
      confirmSendsRef.current.set(id, sends)
      return sends
    },
    mark: () => turnCompletionsRef.current,
    waitForTurn: (mark) => new Promise((resolve) => {
      turnWaitersRef.current.push({
        resolve, lifetime: sessionLifetimeRef.current,
        sawActive: modelActiveRef.current || turnCompletionsRef.current > mark,
        armedTick: approvalsPollTickRef.current,
      })
      setTurnWaiterTick((n) => n + 1)
    }),
  }), [])
  useEffect(() => {
    if (!turnWaitersRef.current.length) return
    const keep = []
    for (const waiter of turnWaitersRef.current) {
      if (waiter.lifetime !== sessionLifetimeRef.current) waiter.resolve(false)
      else if (model.active) keep.push({ ...waiter, sawActive: true })
      else if (waiter.sawActive || approvalsPollTick > waiter.armedTick) waiter.resolve(true)
      else keep.push(waiter)
    }
    turnWaitersRef.current = keep
  }, [model.active, approvalsPollTick, turnWaiterTick, sessionId])

  // Removes the panel from view (the server-side conversation is untouched —
  // "Hide" is the closest panel-level analog to the server's conversation.deleted).
  const dismiss = () => {
    track('conversation.deleted', { reason: 'user_hide' })
    if (onDismiss) onDismiss()
  }

  const showQuota = model.quota || sendErr?.kind === 'quota' || sendErr?.kind === 'rate_limited'
  const limit = sendErr?.limit || model.quotaRetry
  const limitedTurn = limit?.turn
  // Never replay a consumed confirmation or silently drop attachments.
  const retryText = sendErr?.limit ? sendErr.retryText
    : limitedTurn?.canResend ? limitedTurn.userText : null
  const showGrant = model.grant || sendErr?.kind === 'grant'
  const showOtherErr = sendErr && !['quota', 'rate_limited', 'grant'].includes(sendErr.kind)

  const renderPendingApproval = (approval) => {
    const isWrite = approval.capability === 'drawing.write'
    const hold = writeHold(isWrite)
    const summary = paramsSummary(approval.params)
    const resumeRequired = approval.resume_required === true
    const expired = expiredApprovals[approval.confirmation_id] === true
    const stale = !expired && staleApprovals[approval.confirmation_id] === true
    return (
      <div key={approval.confirmation_id} className="strip-decision converse-confirm" data-converse-role="decision" data-ink={expired || stale ? 'expired' : resumeRequired ? (approval.approved ? 'approved' : 'denied') : 'needs-ok'} data-element-id={formatElementId('approval', approval.confirmation_id) || undefined}>
        <span className="dot square" aria-hidden="true" />
        <span className="strip-sentence">
          {approval.kind === 'customize_platform' ? (
            // A reloaded self-edit chip must carry the SAME facts the live one
            // did; the generic "Run requested tool" line judged nothing.
            <CustomizeChipBody payload={approval.payload} />
          ) : approval.kind === 'propose_build_plan' && !approval.tool ? (
          <>
          Approve <span className="route-tool">build plan</span>
          <span className="dim"> · {approval.rationale || 'waiting for your decision'}</span>
          </>
          ) : (
          <>
          Run <span className="route-tool">{approval.tool || 'requested tool'}</span>
          {approval.capability && <>{' '}<span className={`cap ${isWrite ? 'write' : 'read'}`}>{approval.capability}</span></>}
          {summary && <span className="dim"> · {summary}</span>}
          <span className="dim"> · {approval.rationale || 'waiting for your decision'}</span>
          </>
          )}
        </span>
        {expired ? (
          <span className="dim">{EXPIRED_APPROVAL}</span>
        ) : stale ? (
          <span className="dim">{STALE_APPROVAL}</span>
        ) : waitingConfirms[approval.confirmation_id] ? (
          <span className="dim">{WAITING_FOR_TURN}</span>
        ) : resumeRequired ? (
          <div className="converse-card-actions">
            <button
              type="button"
              className="chip-act"
              disabled={deciding === approval.confirmation_id || (approval.approved && hold.held)}
              title={approval.approved && hold.held ? hold.title : undefined}
              onClick={() => decide(
                approval.confirmation_id,
                !!approval.approved,
                !!approval.approved && hold.held,
                approval.session_id,
                true,
                isWrite,
                approval.tool,
                approval.capability === 'solve',
              )}
            >
              {deciding === approval.confirmation_id
                ? 'Resuming…'
                : (approval.approved ? (hold.held ? hold.label : 'Resume approved request') : 'Complete denial')}
            </button>
          </div>
        ) : (
          <div className="converse-card-actions">
            <button
              type="button"
              className="chip-act"
              disabled={deciding === approval.confirmation_id || hold.held}
              title={hold.held ? hold.title : undefined}
              onClick={() => decide(
                approval.confirmation_id, true, hold.held, approval.session_id, false, isWrite, approval.tool,
                approval.capability === 'solve')}
            >
              {deciding === approval.confirmation_id ? 'Sending…' : (hold.held ? hold.label : 'Approve')}
            </button>
            <button
              type="button"
              className="chip-neutral"
              disabled={deciding === approval.confirmation_id}
              onClick={() => decide(approval.confirmation_id, false, false, approval.session_id)}
            >
              Deny
            </button>
          </div>
        )}
      </div>
    )
  }

  const rememberInlineTurn = (turnId, approvedPlanId = null) => {
    if (sessionIdRef.current === sessionId) {
      setLocalTurns(prev => [...prev, { turnId, text: null, approvedPlanId }])
    }
  }

  // A decision card is expired once its decision answered 410, or when its
  // (replayed) event recorded an expiry that has already passed. An event
  // with no expiry keeps the click-and-410 path.
  // A plan card's deadline: the event's authoritative expiry wins over the
  // pending row's (the longer session deadline) and the ts + 30 min estimate.
  const planDeadline = (item, pending) => (item.authoritativeExpiry
    ? item.expiresAt : (pending?.expires_at ?? item.expiresAt))
  const cardExpired = (item) => {
    if (expiredApprovals[item.id] === true) return true
    const at = item.kind === 'plan'
      ? expiryMs(planDeadline(item, pendingApprovals.find(approval => approval.confirmation_id === item.id)))
      : (item.kind === 'proposal' || item.kind === 'confirm') ? item.expiresAt : null
    return at != null && Date.now() >= at
  }
  // Expired, or answered 409 already decided: either way no decision remains.
  const cardRetired = (item) => cardExpired(item) || staleApprovals[item.id] === true

  const planBuildFailure = (item) => {
    if (model.decisions.get(item.id)?.approved === false) return ''
    const localResume = localTurns.find(turn => turn.approvedPlanId === item.id)
    const confirmTurn = model.approvedConfirmTurns.get(item.id)
      || (localResume ? model.turns.find(turn => turn.turnId === localResume.turnId) : null)
    if (!confirmTurn) return ''
    const turnDone = model.completed.has(confirmTurn.turnId) || stoppedTurns.has(confirmTurn.turnId)
    if (!turnDone) return ''
    if (model.planAuthoring.has(item.id)) return ''
    if (confirmTurn.feed.some(f => f.kind === 'authoring')) return ''
    if (confirmTurn.feed.some(f => f.kind === 'tool' && f.chip.ok === true
      && ['finish_project', 'integration_import_original', 'run_capability'].includes(f.chip.tool))) {
      return ''
    }
    const failedAuthor = [...confirmTurn.feed].reverse()
      .find(f => f.kind === 'tool' && f.chip.tool === 'author_tool' && f.chip.ok === false)
    if (failedAuthor?.chip.result) {
      const detail = String(failedAuthor.chip.result).trim().replace(/\s+/g, ' ').slice(0, 180)
      return `Build did not start: ${detail}. Ask to re-propose the plan to try again.`
    }
    const turnErr = confirmTurn.feed.find(f => f.kind === 'error')
    if (turnErr?.message) {
      return `Build did not start: ${turnErr.message} Ask to re-propose the plan to try again.`
    }
    if (stoppedTurns.has(confirmTurn.turnId) || confirmTurn.stopReason === 'interrupted') {
      return 'Build was stopped before it started. Ask to re-propose the plan to try again.'
    }
    return 'Build did not start after approval. Ask to re-propose the plan to try again.'
  }

  const renderFeedItem = (item, i, turnId, turnStopped = false) => {
    if (item.kind === 'questions') return <QuestionsCard key={`questions-${sessionId}-${item.id}`}
      sessionId={sessionId} questionId={item.id} questions={item.questions}
      closed={item.closed} answers={item.answers} disabled={busy}
      onAnswered={rememberInlineTurn} />
    if (item.kind === 'plan') {
      const pending = pendingApprovals.find(approval => approval.confirmation_id === item.id)
      return <PlanCard key={`plan-${sessionId}-${item.id}`} sessionId={sessionId} proposal={item.proposal}
        resolved={model.decisions.get(item.id)} pending={pending} expiresAt={planDeadline(item, pending)}
        replacedBy={item.replacedBy} disabled={planBusy} confirmGate={planConfirmGate}
        buildFailure={planBuildFailure(item)}
        onResumed={(resumedTurnId, approved) => {
          confirmedApprovalsRef.current.add(item.id)
          setPendingApprovals(prev => prev.filter(approval => approval?.confirmation_id !== item.id))
          rememberInlineTurn(resumedTurnId, approved ? item.id : null)
        }} />
    }
    if (item.kind === 'authoring') {
      const resume = localTurns.find(turn => turn.turnId === turnId && turn.approvedPlanId)
      const tiedToBuild = [...model.plans.values()].find(plan => plan.proposal.change_set_id === item.id)
      const bound = (tiedToBuild ?? model.plans.get(item.planId ?? resume?.approvedPlanId))?.proposal
      return <AuthoringCard key={`authoring-${sessionId}-${item.id}`} sessionId={sessionId} changeSetId={item.id}
        proposal={bound?.change_set_id && bound.change_set_id !== item.id ? undefined : bound}
        disabled={busy} active={assistantTab === 'conversation'} stopped={stoppedBuildIds.has(item.id)}
        sendTurn={sendAuthoringTurn} onRetry={rememberInlineTurn}
        drawingFidelity={drawingFidelity} authorDrawing={authorDrawing} selectedHandle={selectedHandle}
        onHostTestResult={onHostTestResult || undefined} />
    }
    if (item.kind === 'text') {
      // Assistant prose renders through the element-only markdown path
      // (Markdown.jsx / markdown.js): fenced code, lists and links become
      // real elements, and anything HTML-shaped stays literal text.
      if (!item.text) return null
      return (
        <div key={i} className="converse-msg assistant" data-converse-role="assistant">
          <Markdown text={item.text} />
          <WrittenByChip by={item.writtenBy} />
        </div>
      )
    }
    if (item.kind === 'tool') {
      const c = item.chip
      // A chip expands only when the event actually carried the full call —
      // args/result are OPTIONAL on the wire, so a backend that sends only
      // args_summary keeps exactly today's one-line chip (no dead affordance).
      const detail = c.args ?? c.fullResult
      const expandable = detail !== undefined && detail !== null
      const key = JSON.stringify([turnId, c.id, c.tool])
      const open = !!expandedTools[key]
      const st = stepState(c, turnStopped)
      const verb = stepVerb(c.tool)
      // The object is what the call acted on (args_summary); the result, once
      // it lands, follows it rather than replacing it.
      const object = c.summary
      const rawOutcome = c.result && c.result !== c.summary ? c.result : ''
      const structuredOutcome = ['{', '['].includes(String(rawOutcome).trim()[0])
      // A failed chip already says Failed: drop the stacked "error: tool
      // error:" wire prefixes so the chip reads as the reason itself.
      const outcome = st.state === 'failed'
        ? String(rawOutcome).replace(/^(?:\s*(?:tool\s+)?error:\s*)+/i, '')
        : structuredOutcome ? '' : rawOutcome
      return (
        <li key={i} className="converse-tool-chip converse-step" data-state={st.state} title={c.tool || undefined}>
          <span className={st.dot} aria-hidden="true" />
          <span className="converse-step-state">{st.word}</span>
          {expandable ? (
            <button
              type="button"
              className="converse-tool-toggle"
              aria-expanded={open}
              onClick={() => setExpandedTools((prev) => ({ ...prev, [key]: !prev[key] }))}
            >
              <span className="route-tool converse-step-verb">{verb}</span>
              {object && <span className="dim converse-step-object"> {object}</span>}
              {/* the disclosure names what it opens (W0 craft #22): an
                  unlabeled glyph is an affordance nobody finds */}
              <span className="dim">
                {' '}{open ? 'hide ▾'
                  : c.args != null && c.fullResult != null ? 'args · result ▸'
                  : c.args != null ? 'args ▸' : 'result ▸'}
              </span>
            </button>
          ) : (
            <>
              <span className="route-tool converse-step-verb">{verb}</span>
              {object && <span className="dim converse-step-object"> {object}</span>}
            </>
          )}
          {outcome && <span className="dim"> · {outcome}</span>}
          <WrittenByChip by={c.writtenBy} />
          {open && (
            <span className="converse-tool-detail">
              {c.args !== undefined && c.args !== null && (
                <pre className="converse-md-pre"><code>{fmtDetail(c.args)}</code></pre>
              )}
              {c.fullResult !== undefined && c.fullResult !== null && (
                <pre className="converse-md-pre"><code>{fmtDetail(c.fullResult)}</code></pre>
              )}
            </span>
          )}
        </li>
      )
    }
    if (item.kind === 'job') {
      const jobStopped = stoppedJobIds.has(item.jobId)
      return (
        <div key={i} className="converse-jobrow" data-state={jobStopped ? 'stopped' : undefined}>
          <span className={jobStopped ? 'dot square' : 'dot'} aria-hidden="true" />
          <span className="dim">
            job <span className="route-tool">{shortId(item.jobId)}</span>
            {item.tool ? ` · ${item.tool}` : ''}
            {jobStopped ? ' · stopped' : ''}
          </span>
          {!jobStopped && (
            <button
              type="button"
              className="chip-act"
              onClick={() => onAttachJob && onAttachJob(item.jobId, item.tool)}
            >
              Attach
            </button>
          )}
        </div>
      )
    }
    if (item.kind === 'integration') {
      if (item.invalid || !item.current?.()) return null
      const key = item.approval.approval_id
      if (item.receipt) return <p key={key} role="status">Completed. Receipt <code>{item.receipt}</code></p>
      if (item.uncertain) return <p key={key} role="alert">Execution could not be verified. Check the integration before retrying.</p>
      return <IntegrationApprovalCard key={key} approval={item.approval}
        current={item.current} approve={approveStandardService} />
    }
    if (item.kind === 'proposal' || item.kind === 'confirm') {
      if (model.plans.has(item.id)) return null
      const resolved = model.decisions.get(item.id)
      const localPick = decidedLocal[item.id]
      // A confirm that answered 410 is Expired even when the recorded decision's
      // confirmation_resolved event arrives: that decision can never run.
      const confirmExpired = expiredApprovals[item.id] === true
      const settled = !confirmExpired && (resolved || localPick != null)
      const settledOk = resolved ? resolved.approved : localPick
      // A replayed card whose recorded expiry passed is terminal too: no
      // Approve/Deny the decision route would only answer 410 for.
      const expired = confirmExpired || (!settled && cardExpired(item))
      // A decision that answered 409 already decided with no resolved event
      // here: terminal, never Approve/Deny again.
      const stale = !settled && !expired && staleApprovals[item.id] === true
      const waiting = !!waitingConfirms[item.id]
      const isWrite = item.capability === 'drawing.write'
      const hold = writeHold(isWrite)
      const summary = item.kind === 'proposal' ? paramsSummary(item.params) : null
      if (!settled && pendingApprovals.some(
        (approval) => approval.confirmation_id === item.id)) return null
      return (
        <div key={i} className="strip-decision converse-confirm" data-converse-role="decision" data-ink={settled ? (settledOk ? 'approved' : 'denied') : expired || stale ? 'expired' : 'needs-ok'} data-element-id={formatElementId('item', item.id) || undefined}>
          <span className="dot square" aria-hidden="true" />
          <span className="strip-sentence">
            {item.kind === 'proposal' ? (
              <>
                Run <span className="route-tool">{item.tool}</span>
                {item.capability && <> <span className={`cap ${isWrite ? 'write' : 'read'}`}>{item.capability}</span></>}
                {summary && <span className="dim"> · {summary}</span>}
                <span className="dim">
                  {': '}
                  {item.rationale || (isWrite
                    ? 'creates a new version; you confirm before it runs.'
                    : 'you confirm before it runs.')}
                </span>
              </>
            ) : (
              item.confirmKind === 'customize_platform' ? (
                <CustomizeChipBody payload={item.payload} />
              ) : (
              <>
                <span className="route-title">{item.confirmKind || 'Confirmation'}</span>
                {item.payload && <span className="dim"> · {paramsSummary(item.payload) || ''}</span>}
                <span className="dim">. The assistant is asking before it proceeds.</span>
              </>
              )
            )}
          </span>
          {settled ? (
            <span className="dim">{settledOk ? 'Approved' : 'Denied'}{resolved?.by ? ` · ${resolved.by}` : ''}{waiting ? ` · ${WAITING_FOR_TURN}` : ''}</span>
          ) : expired ? (
            <span className="dim">{EXPIRED_APPROVAL}</span>
          ) : stale ? (
            <span className="dim">{STALE_APPROVAL}</span>
          ) : waiting ? (
            <span className="dim">{WAITING_FOR_TURN}</span>
          ) : (
            <div className="converse-card-actions">
              <button
                type="button"
                className="chip-act"
                disabled={deciding === item.id || hold.held}
                title={hold.held ? hold.title : undefined}
                onClick={() => decide(item.id, true, hold.held, sessionId, false, isWrite, item.tool,
                  item.capability === 'solve')}
              >
                {deciding === item.id ? 'Sending…' : (hold.held ? hold.label : 'Approve')}
              </button>
              <button
                type="button"
                className="chip-neutral"
                disabled={deciding === item.id}
                onClick={() => decide(item.id, false)}
              >
                Deny
              </button>
            </div>
          )}
        </div>
      )
    }
    if (item.kind === 'question') {
      return <QuestionCard key={`question-${sessionId}-${item.id ?? i}`} questionId={item.id} question={item.question} options={item.options} resolved={questionChoiceState(events, item.id)} sending={questionChoices.sendingQuestionIds.includes(item.id)} disabled={busy} onAnswer={(label) => answerQuestion(item.id, label)} />
    }
    if (item.kind === 'error') {
      return (
        <div key={i} className="converse-note" data-converse-role="error" role="alert">
          <span className="dot square" aria-hidden="true" />
          <span className="dim">{item.message}</span>
          {item.code && <details><summary>Error details</summary><code>{item.code}</code></details>}
        </div>
      )
    }
    return null
  }

  // The active turn is between visible steps: nothing yet, or its last item is
  // a settled step or a job link. Any other tail (streaming prose, a running
  // step, a card waiting on the user) already shows what is happening.
  const reasoningPending = (t) => {
    if (t.turnId !== model.activeTurnId) return false
    const last = t.feed[t.feed.length - 1]
    return !last || last.kind === 'job' || (last.kind === 'tool' && last.chip.ok !== null)
  }

  const otherPendingApprovals = pendingApprovals.filter(approval => !model.plans.has(approval.confirmation_id))
  const livePendingCount = otherPendingApprovals.filter(approval => expiredApprovals[approval.confirmation_id] !== true
    && staleApprovals[approval.confirmation_id] !== true).length
  const showStopNote = (t) => {
    if (!t.stopReason || !STOP_NOTES[t.stopReason]) return false
    if (t.stopReason !== 'awaiting_approval') return true
    const cards = t.feed.filter(item => ['plan', 'confirm', 'proposal'].includes(item.kind))
    return cards.length === 0 || cards.some(item => !model.decisions.has(item.id) && decidedLocal[item.id] === undefined
      && !cardRetired(item))
  }
  const useSharedBanner = useSurfaceFrame()?.scene === 'console'
  const connectionNoticeText = connectionState !== 'connected' && connectionState !== 'connecting'
    ? humanizeError(connectionState === 'authentication'
        ? 'Your session has expired. Sign in again to continue.'
        : connectionState === 'workspace'
          ? 'Your account cannot access this workspace. Ask your workspace administrator for access.'
          : 'The conversation connection was interrupted. Retrying. You can stop the current reply.')
    : ''
  useCondition(
    'converse-connection',
    useSharedBanner && connectionNoticeText
      ? {
          text: connectionNoticeText,
          priority: connectionState === 'authentication' || connectionState === 'workspace'
            ? CONDITION_PRIORITY.auth
            : CONDITION_PRIORITY.cadHost - 2,
          action: connectionState === 'retrying'
            ? { label: 'Retry connection', onClick: () => { void streamRef.current?.reconcile?.() } }
            : null,
        }
      : null,
  )
  useCondition(
    'converse-grant',
    useSharedBanner && showGrant && !model.grantRefused
      ? {
          text: 'Chat needs a linked Claude account.',
          priority: CONDITION_PRIORITY.account,
          action: onLinkClaude ? { label: 'Link account', onClick: onLinkClaude } : null,
        }
      : null,
  )
  const conversation = (
    <>
      {!useSharedBanner && connectionState !== 'connected' && connectionState !== 'connecting' && (
        <div className="banner converse-banner" role="status">
          <span>{connectionNoticeText}</span>
          {connectionState === 'retrying' && <button type="button" className="chip-neutral" onClick={() => { void streamRef.current?.reconcile?.() }}>Retry connection</button>}
        </div>
      )}
      {showQuota && (
        <div className="banner converse-banner">
          <ProviderLimit key={limitedTurn?.turnId || limit?.observed} chat limit={limit} disabled={busy}
            onRetry={retryText ? () => send(retryText, { includeAttachments: false, clearInput: false }) : null} />
        </div>
      )}
      {model.grantRefused ? (
        <div className="banner converse-banner" role="status">
          <span>{model.grantRefused.code === 'authentication_failed'
            ? 'Claude no longer accepts the linked account. Add a working API key, then resend your message.'
            : "The linked account's organization does not allow it here. Add a different API key, then resend your message."}</span>
          <button type="button" className="chip-act" onClick={onLinkClaude}>Link account</button>
          {typeof model.grantRefused.text === 'string' && model.grantRefused.text.trim() && !input && !busy && (
            <button type="button" className="chip-act" onClick={() => { setSecretNotice(null); setInput(model.grantRefused.text); composerRef.current?.focus() }}>Use my message again</button>
          )}
        </div>
      ) : !useSharedBanner && showGrant && (
        <div className="banner converse-banner">
          <span>Chat needs a linked Claude account.</span>
          <button type="button" className="chip-act" onClick={onLinkClaude}>Link account</button>
        </div>
      )}
      {showOtherErr && (
        <div className="banner converse-banner converse-banner-error">
          <span>{sendErr.message}</span>
          {sendErr.code && <details><summary>Error details</summary><code className="dim">{sendErr.code}</code></details>}
          {sendErr.nextAction && <span className="dim">Next: {humanizeError(sendErr.nextAction)}</span>}
          {sendErr.actor && <span className="key">{errorActorLabel(sendErr.actor)}</span>}
        </div>
      )}

      {(otherPendingApprovals.length > 0 || pendingApprovalsError) && (
        <section className="converse-pending" aria-label="Pending approvals">
          <div className="converse-pending-head">
            <span className="converse-title">Pending approvals</span>
            {livePendingCount > 0 && <span className="converse-count-pill">{livePendingCount}</span>}
            {pendingApprovalsError && <span className="dim">Could not refresh</span>}
          </div>
          {otherPendingApprovals.map(renderPendingApproval)}
        </section>
      )}

      <div className="converse-body">
        <LiveRegion
          className="converse-log"
          ref={attachLog}
          onScroll={onLogScroll}
          onWheel={onLogWheel}
          onTouchStart={onLogReaderGesture}
          onTouchMove={onLogReaderGesture}
          onPointerDown={onLogPointerDown}
          onKeyDown={onLogKeyDown}
          role="log"
          atomic={false}
          label="Assistant conversation"
        >
          {model.turns.length === 0 && pendingUserTurns.length === 0 && (
            <div className="converse-empty">
              <span className="converse-empty-mark" aria-hidden="true"><AssistantMark /></span>
              <p className="converse-empty-title">What would you like to build?</p>
              <p className="converse-empty-sub">Describe a CAD tool or ask about your drawing.</p>
              {!input.trim() && !busy && (
                <div className="converse-starter-list">
                  <button type="button" className="converse-starter-btn" data-testid="converse-starter" onClick={() => {
                    starterSelectionRef.current = true
                    setSecretNotice(null)
                    setInput(BUILD_TOOL_STARTER.text)
                  }}>{BUILD_TOOL_STARTER.label}</button>
                  {EXAMPLE_PROMPTS.map((example) => (
                    <button
                      key={example.label}
                      type="button"
                      className="converse-starter-btn"
                      onClick={() => {
                        setSecretNotice(null)
                        setInput(example.text)
                        composerRef.current?.focus()
                      }}
                    >
                      {example.label}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
          {model.turns.map((t) => {
            const turnStopped = stoppedTurns.has(t.turnId) || t.stopReason === 'interrupted'
            const turnImages = t.images?.length ? t.images : localImagesByTurn.get(t.turnId)
            const hasAssistant = t.feed.length > 0
              || (stoppedTurns.has(t.turnId) && !t.stopReason)
              || (!stoppedTurns.has(t.turnId) && reasoningPending(t))
              || !!t.usage
              || showStopNote(t)
            return (
              <div key={t.turnId} className="converse-turn" data-element-id={formatElementId('turn', t.turnId) || undefined}>
                {userTextByTurn.get(t.turnId) && (
                  <div className="converse-msg user" data-converse-role="user">{userTextByTurn.get(t.turnId)}</div>
                )}
                {turnImages?.length > 0 && (
                  <div className="converse-user-images">
                    {turnImages.map((src, index) => (
                      <img key={`${t.turnId}-image-${index}`} src={src} alt="User attached image" width="96" height="72" />
                    ))}
                  </div>
                )}
                {t.imageDescriptors?.length > 0 && (
                  <div className="converse-note converse-user-note"><span className="dim">{t.imageDescriptors.length} image attachment{t.imageDescriptors.length === 1 ? '' : 's'} sent. Preview is unavailable after reload.</span></div>
                )}
                {hasAssistant && (
                  <div className="converse-assistant-head" aria-hidden="true">
                    <span className="converse-avatar"><AssistantMark /></span>
                    <span className="converse-author">Leaf Automation</span>
                  </div>
                )}
                {t.feed.map((item, i) => {
                  if (item.kind !== 'tool') return renderFeedItem(item, i, t.turnId, turnStopped)
                  if (t.feed[i - 1]?.kind === 'tool') return null
                  const chips = []
                  for (let j = i; j < t.feed.length && t.feed[j].kind === 'tool'; j++) {
                    chips.push(renderFeedItem(t.feed[j], j, t.turnId, turnStopped))
                  }
                  return <ul key={i} className="converse-tool-row" aria-label="Tools used" data-converse-role="tool">{chips}</ul>
                })}
                {stoppedTurns.has(t.turnId) && !t.stopReason && (
                  <div className="converse-note"><span className="dim">Reply stopped.</span></div>
                )}
                {!stoppedTurns.has(t.turnId) && reasoningPending(t) && (
                  // Reasoning between steps collapses to one animated typing row;
                  // a running step carries its own pulse and streaming prose is
                  // its own evidence, so neither shows this row.
                  <div className="converse-note converse-reasoning converse-typing" data-testid="converse-reasoning">
                    <span className="converse-typing-dots" aria-hidden="true">
                      <span className="dot live pulse" />
                      <span className="converse-typing-dot" />
                      <span className="converse-typing-dot" />
                    </span>
                    <span className="dim converse-typing-label">thinking…</span>
                  </div>
                )}
                {(t.usage || showStopNote(t)) && (
                  <div className="converse-turnfoot">
                    {showStopNote(t) && !(t.refused && t.stopReason === 'error') && (
                      <span className="dim">{humanizeError(STOP_NOTES[t.stopReason])}</span>
                    )}
                    {t.usage && <ReplyModelBadge usage={t.usage} showCost={costMeterEnabled} />}
                    {t.usage && <span className="converse-usage">{fmtUsage(t.usage, costMeterEnabled)}</span>}
                  </div>
                )}
              </div>
            )
          })}
          {queuedTurn && (
            <div className="converse-note converse-queued">
              <span className="dot square" aria-hidden="true" />
              <span className="dim">Queued: will run when the current turn finishes</span>
            </div>
          )}
          {pendingUserTurns.map((u) => {
            const pendingThumbs = thumbnailImages(u.images)
            return (
              <div key={u.turnId} className="converse-turn" data-element-id={formatElementId('turn', u.turnId) || undefined}>
                {(u.text || u.images?.length > 0) && <div className="converse-msg user" data-converse-role="user">{u.text}</div>}
                {pendingThumbs.length > 0 && (
                  <div className="converse-user-images">
                    {pendingThumbs.map((src, index) => (
                      <img key={`${u.turnId}-pending-image-${index}`} src={src} alt="Pending image attachment" width="96" height="72" />
                    ))}
                  </div>
                )}
                {stoppedTurns.has(u.turnId) ? (
                  <div className="converse-note"><span className="dim">Reply stopped.</span></div>
                ) : (
                  <>
                    <div className="converse-assistant-head" aria-hidden="true">
                      <span className="converse-avatar"><AssistantMark /></span>
                      <span className="converse-author">Leaf Automation</span>
                    </div>
                    <div className="converse-note converse-typing">
                      <span className="converse-typing-dots" aria-hidden="true">
                        <span className="dot live pulse" />
                        <span className="converse-typing-dot" />
                        <span className="converse-typing-dot" />
                      </span>
                      <span className="dim converse-typing-label">thinking…</span>
                    </div>
                  </>
                )}
              </div>
            )
          })}
        </LiveRegion>

        {awayFromLatest && (
          // Outside the log on purpose: the chip is a control, not transcript,
          // so it is never announced as a new message.
          <div className="converse-note converse-jump">
            <button type="button" className="converse-jump-btn" onClick={jumpToLatest} title="Scroll to the newest message (End)">
              Jump to latest <kbd className="key">End</kbd>
            </button>
          </div>
        )}
      </div>

      {secretNotice && (
        <div className="converse-secret-notice" role="alert" data-testid="converse-secret-notice">
          <span className="dot red" aria-hidden="true" />
          <span className="strip-sentence" data-testid="converse-secret-notice-reason">{secretNotice.reason}</span>
          {/* At most a four-character shape prefix behind a fixed bullet run
              (maskForNotice). This is the ONLY place any character of the
              pasted credential is rendered, and it is never the entropy. */}
          <span className="dim" data-testid="converse-secret-notice-mask">{secretNotice.masked}</span>
          {/* Rendered only when re-sending would actually send something: a
              refusal raised by an app-supplied choice string has no text in the
              box, and a button whose click does nothing is worse than no
              button. Disabled while a turn is in flight for the same reason. */}
          {secretNotice.overridable && !!input.trim() && (
            <button
              type="button"
              className="chip-neutral"
              data-testid="converse-secret-send-anyway"
              disabled={busy}
              onClick={() => send(undefined, { allowSecretOnce: true })}
            >
              Send anyway
            </button>
          )}
        </div>
      )}

      <ChatAction
        enabled={ticketsEnabled && typeof onReportTicket === 'function'}
        message={ticketCue.text}
        cueKey={ticketCue.key}
        onReview={(draft) => onReportTicket?.(draft)}
      />

      <div className="converse-input">
        {uploadNotice && (
          <div
            className={uploadNotice.kind === 'error' ? 'strip-failed enter converse-upload-strip' : 'strip-decision enter converse-upload-strip'}
            role={uploadNotice.kind === 'error' ? 'alert' : 'status'}
            data-testid="converse-upload-status"
          >
            <span className={uploadNotice.kind === 'error' ? 'dot red' : uploadNotice.kind === 'busy' ? 'dot live pulse' : 'dot'} aria-hidden="true" />
            <span className="strip-sentence">{uploadNotice.text}</span>
            {uploadNotice.kind === 'busy' && typeof drawingUpload?.onCancel === 'function' && (
              <button type="button" className="chip-neutral" onClick={() => { setUploadNoticeDismissed(true); setDropFallbackNotice(null); drawingUpload.onCancel(); composerRef.current?.focus() }}>Cancel</button>
            )}
            {uploadNotice.canRetry && typeof drawingUpload?.onRetryAttach === 'function' && (
              <button type="button" className="chip-act" onClick={drawingUpload.onRetryAttach}>Retry</button>
            )}
            {uploadNotice.kind !== 'busy' && (
              <button type="button" className="chip-act" onClick={() => { setUploadNoticeDismissed(true); setDropFallbackNotice(null); drawingUpload?.onDismiss?.(); composerRef.current?.focus() }}>Dismiss</button>
            )}
          </div>
        )}
        <div
          className={dragging ? 'converse-composer-frame drag' : 'converse-composer-frame'}
          data-dragging={dragging ? 'true' : undefined}
          onDragEnter={onDragEnter}
          onDragOver={onDragOver}
          onDragLeave={onDragLeave}
          onDrop={onDrop}
        >
          {dragging && (
            <div className="converse-drop-hint" role="status" data-testid="converse-drop-hint">
              {composerDropHint({
                allowDrawings,
                allowImages: true,
                drawingAccepted,
                targetLabel: drawingUpload?.targetName || null,
              })}
            </div>
          )}
          {(attachmentError || attachments.length > 0) && (
            <div className="converse-composer-attachments" role={attachmentError ? 'alert' : undefined}>
              {attachmentError && <span className="converse-composer-att-err">{attachmentError}</span>}
              {attachments.map((image) => (
                <span key={image.id} className="converse-att-chip">
                  <img src={image.thumbnailUrl} alt="Pending image attachment" width="24" height="24" />
                  <button type="button" className="converse-att-remove" onClick={() => removeAttachment(image.id)} aria-label="Remove image attachment">Remove</button>
                </span>
              ))}
            </div>
          )}
          <div className="converse-composer-row">
            <textarea
              ref={composerRef}
              rows={1}
              className="converse-textarea"
              value={input}
              // Any edit retires the refusal, which was about the text that WAS
              // there; a notice outliving its text reads as a stuck error.
              onChange={(e) => { setInput(e.target.value); setSecretNotice(null) }}
              onKeyDown={(e) => {
                if (isCompositionKey(e)) return
                if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send() }
              }}
              onPaste={onPaste}
              placeholder={busy ? 'Assistant is working…' : 'Ask or describe a CAD tool…'}
              readOnly={busy}
              spellCheck={false}
              aria-label="Reply to the assistant"
            />
            {busy && stoppableTurnId ? (
              // While a turn runs, Send has nothing to do (the input is read-only),
              // so the primary control becomes Stop — the terminal client's Esc,
              // given a visible affordance because a browser has no status line to
              // advertise the shortcut.
              <button
                type="button"
                className="chip-neutral converse-stop-btn"
                ref={composerActionRef}
                onClick={stop}
                disabled={stopping}
                title="Interrupt this turn (Esc)"
              >
                {stopping ? 'Stopping…' : 'Stop'}
              </button>
            ) : (
              // onClick={send} handed the CLICK EVENT to send()'s text parameter,
              // so the button posted the literal string "[object Object]" instead
              // of the typed reply (probed on this branch before the fix:
              // postMessage received {text: "[object Object]"}). Wrapping it is
              // what makes the button send the input at all, and therefore what
              // puts it behind the credential guard.
              <button type="button" className="chip-act converse-send-btn" ref={composerActionRef} onClick={() => send()} disabled={busy || (!input.trim() && !attachments.length)}>
                {sending ? 'Sending…' : 'Send'}
              </button>
            )}
          </div>
        </div>
      </div>
    </>
  )

  const unreadCount = engineChangesResult?.unread_count || 0
  const heightEdge = inDock ? 'top' : 'bottom'
  const cardStyle = {
    '--rank': 3,
    ...(chatSize.width != null ? { '--leaf-chat-width': `${chatSize.width}px` } : {}),
    ...(chatSize.height != null ? { '--leaf-chat-height': `${chatSize.height}px` } : {}),
  }
  return (
    <div
      ref={cardRef}
      className={engineChangesAccess ? 'converse-card enter engine-changes-assistant' : 'converse-card enter'}
      data-resizing={chatSize.resizing ? 'true' : undefined}
      data-resized-width={chatSize.width != null ? 'true' : undefined}
      data-resized-height={chatSize.height != null ? 'true' : undefined}
      style={cardStyle}
    >
      <div
        className="converse-resize-handle converse-resize-w"
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize assistant width"
        title="Drag to resize width (double-click to reset)"
        tabIndex={0}
        data-testid="converse-resize-width"
        onPointerDown={chatSize.startWidthResize}
        onKeyDown={chatSize.onWidthKeyDown}
        onDoubleClick={chatSize.resetWidth}
      />
      <div
        className={`converse-resize-handle converse-resize-h converse-resize-h-${heightEdge}`}
        role="separator"
        aria-orientation="horizontal"
        aria-label="Resize assistant height"
        title="Drag to resize height (double-click to reset)"
        tabIndex={0}
        data-testid="converse-resize-height"
        onPointerDown={(e) => chatSize.startHeightResize(e, heightEdge)}
        onKeyDown={(e) => chatSize.onHeightKeyDown(e, heightEdge)}
        onDoubleClick={chatSize.resetHeight}
      />
      <div className="converse-head">
        <span className={model.active || busy ? 'dot live pulse' : 'dot'} aria-hidden="true" />
        <span className="converse-title">Assistant</span>
        <span className="converse-spacer" />
        {typeof onNewConversation === 'function' && (
          <button type="button" className="chip-neutral converse-new" onClick={onNewConversation}>New conversation</button>
        )}
        <button type="button" className="chip-neutral converse-hide" onClick={dismiss}>Hide</button>
      </div>
      {engineChangesAccess ? (
        <>
          <div className="engine-changes-tabs" role="tablist" aria-label="Assistant tabs" onKeyDown={moveRovingTab}>
            <button type="button" role="tab" className="chip-neutral" ref={conversationTabRef}
              id={`${assistantTabsId}-conversation-tab`} aria-controls={`${assistantTabsId}-conversation-panel`}
              aria-selected={assistantTab === 'conversation'} tabIndex={assistantTab === 'conversation' ? 0 : -1}
              onClick={() => openAssistantTab('conversation')}>Conversation</button>
            <button type="button" role="tab" className="chip-neutral"
              id={`${assistantTabsId}-changes-tab`} aria-controls={`${assistantTabsId}-changes-panel`}
              aria-selected={assistantTab === 'engine-changes'} tabIndex={assistantTab === 'engine-changes' ? 0 : -1}
              aria-label={unreadCount ? `Engine changes, ${unreadCount} unread` : 'Engine changes'}
              onClick={() => openAssistantTab('engine-changes')}>
              Engine changes{unreadCount > 0 && <span className="engine-changes-badge" aria-hidden="true">{unreadCount > 9 ? '9+' : unreadCount}</span>}
            </button>
          </div>
          <div className="engine-changes-conversation" role="tabpanel" id={`${assistantTabsId}-conversation-panel`}
            aria-labelledby={`${assistantTabsId}-conversation-tab`} hidden={assistantTab !== 'conversation'}>
            {conversation}
          </div>
          <div className="engine-changes-panel" role="tabpanel" id={`${assistantTabsId}-changes-panel`}
            aria-labelledby={`${assistantTabsId}-changes-tab`} hidden={assistantTab !== 'engine-changes'}>
            <EngineChangesTab result={engineChangesResult} loading={engineChangesLoading}
              onRetry={() => refreshEngineChangesRef.current?.()} onCardChange={patchEngineChange}
              discussDisabledReason={busy ? 'Wait for the assistant to finish before discussing this change.' : ''}
              onDiscuss={(seed) => {
                setAssistantTab('conversation')
                conversationTabRef.current?.focus()
                void send(seed, { includeAttachments: false, clearInput: false })
              }} />
          </div>
        </>
      ) : conversation}
    </div>
  )
}
