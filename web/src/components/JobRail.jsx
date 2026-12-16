// Right-rail live events ledger (22g). Renders every async state
// (submitted / running / complete / degraded / failed) as 32px hairline ledger
// rows: leading status dot (grammar: solid green = done, pulse = running,
// hollow = queued, amber square = advisory/degraded, red = failed), 12.5px
// event text, mono 11px clock column (day-grouped, clock-only inside groups —
// TM1; hover reveals the absolute time). LIVE: the recent cloud jobs list
// for the demo tenant + a re-attach chip for the durable in-flight job pointer
// (localStorage). Clicking a terminal row asks the parent to re-render its
// stored envelope; the row showing in the center carries the SL1 current mark.
// MOCK: no /api calls — shows the current in-session run only.
//
// Slice 11a: the rail is the HOST of the BuildQueueCard. Every row is one
// build record (lib/buildQueue.js): a job row maps through fromBrokerJob,
// which carries this file's former stateTag / costUsd / dot vocabulary
// and shows queue wait from the job timestamps once known. `builds` (optional,
// GET /api/builds records already parsed) adds terminal receipts to matching
// broker rows and adds records that the recent-jobs list does not carry.
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import './rails.css'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'

import QueueCard from './BuildQueueCard.jsx'
import { useDockController, useDockPanelReporter } from './DockController.jsx'
import { currentJobCountsAsRunning, fromBrokerJob, runningBuildCount, toEpochMs } from '../lib/buildQueue.js'
import { dayLabel, fmtWhen } from '../lib/railTime.js'
import { useLoadingPhase } from '../lib/loadingTiming.js'
import { describeListState, isNoAccessError } from '../fetchBudget.js'
import { useStoppedJobIds } from '../lib/stopOwner.js'

// TM1 time helpers moved to lib/railTime.js (slice 11a); re-exported so
// WorkspaceSummary and operator/SessionPanel keep importing from here.
export { dayLabel, fmtWhen }

function BuildQueueCard(props) {
  const host = useRef(null)
  useLayoutEffect(() => {
    const name = host.current?.querySelector('.rail-tool')
    if (!name) return
    name.title = props.record.title
    Object.assign(name.style, { display: 'block', minWidth: '0', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' })
  }, [props.record.title])
  return <div ref={host} title={props.record.title} style={{ display: 'contents' }}><QueueCard {...props} /></div>
}

// The empty-state action chip focuses the composer directly (the docked bar's
// input, falling back to the legacy prompt textarea) — no parent wiring needed.
function focusComposer() {
  const el = document.querySelector('.bar textarea') || document.querySelector('.bar input')
    || document.querySelector('.prompt textarea')
  if (el) el.focus()
}

function isJobStopped(job, stoppedJobIds) {
  if (!job || (job.status !== 'running' && job.status !== 'submitted')) return false
  return job.progress === 'closed' || (!!job.job_id && stoppedJobIds.has(job.job_id))
}

function stoppedBrokerRecord(record) {
  return Object.freeze({
    ...record,
    state: 'failed',
    actions: Object.freeze([]),
    status: Object.freeze({ word: 'stopped', tint: 'warn', detail: null }),
  })
}

function JobRow({ job, buildRecord, current, stopped = false, onSelect, onRetry }) {
  const mapped = fromBrokerJob(job)
  // A job whose status this rail has no word for renders nothing rather than
  // a guessed row (fromBrokerJob fails closed on an unknown status).
  if (!mapped) return null
  // GET /api/builds adds the terminal receipt that proves verification. Use
  // that record only when it describes the same job state, so an older build
  // poll cannot replace a newer jobs poll with stale status.
  const baseRecord = buildRecord && buildRecord.lane === 'broker'
    && buildRecord.id === mapped.id && buildRecord.state === mapped.state
    ? buildRecord
    : mapped
  const record = stopped ? stoppedBrokerRecord(baseRecord) : baseRecord
  const createdAt = toEpochMs(job.created_at)
  const startedAt = toEpochMs(job.started_at)
  const queueWaitMs = createdAt != null && startedAt != null && startedAt >= createdAt
    ? startedAt - createdAt
    : null
  const canRetry = !stopped && job.status === 'failed' && typeof onRetry === 'function'
  return (
    <BuildQueueCard
      record={canRetry && !record.actions.includes('retry')
        ? { ...record, actions: [...record.actions, 'retry'] }
        : record}
      current={current}
      queueWaitMs={queueWaitMs}
      onSelect={!stopped && onSelect ? () => onSelect(job) : undefined}
      actions={canRetry ? { retry: () => onRetry(job) } : undefined}
    />
  )
}

// The records `builds` adds below the live jobs: every non-broker lane plus
// older broker records absent from the recent-jobs list, newest first.
function extraBuilds(builds, knownJobIds) {
  if (!Array.isArray(builds) || builds.length === 0) return []
  return builds
    .filter((r) => r && (r.lane !== 'broker' || !knownJobIds.has(r.id)))
    .sort((a, b) => (b.started || 0) - (a.started || 0))
}

// W6-E01: what the rail says about the builds feed (useBuildQueue's status and
// dropped count). A stale or paused feed never removes a card; it adds one
// note above the ledger with its recovery button. Absent, or live/idle with
// nothing dropped, renders nothing.
const FEED_NOTE = {
  stale: { text: 'Build list may be out of date: the last refresh failed.', action: 'Retry' },
  auth: { text: 'Build updates are paused until you sign in again.', action: 'Resume' },
  forbidden: { text: 'You do not have access to builds in this workspace.', action: 'Retry' },
}

function BuildFeedNotes({ buildFeed, showFeedNote = true }) {
  if (!buildFeed || typeof buildFeed !== 'object') return null
  const note = showFeedNote ? FEED_NOTE[buildFeed.status] : null
  const dropped = Number.isInteger(buildFeed.dropped) && buildFeed.dropped > 0 ? buildFeed.dropped : 0
  if (!note && dropped === 0) return null
  return (
    <>
      {note && (
        <div className="rail-note rail-feed" role="status" data-feed={buildFeed.status}>
          {note.text}{' '}
          <button type="button" className="chip-act" onClick={buildFeed.onRetry}>{note.action}</button>
        </div>
      )}
      {dropped > 0 && (
        <div className="rail-note" data-feed-dropped={dropped}>
          {dropped === 1
            ? '1 build record could not be read and is not shown.'
            : `${dropped} build records could not be read and are not shown.`}
        </div>
      )}
    </>
  )
}

// solar-parity-017: a result that finished after its view context changed is
// listed here and never loaded into the view (the server already committed it),
// and a run kept across a sign-in expiry waits behind 'Review and run'. Absent
// or empty props render nothing.
function StaleResultNotes({ staleResults, onDismissStale }) {
  if (!Array.isArray(staleResults) || staleResults.length === 0) return null
  return staleResults.map((row) => (
    <div key={row.job_id} className="rail-note rail-stale" role="status" data-stale-job={row.job_id}>
      <span>{`${row.tool} finished after this view changed. Its result was not loaded into this view.`}</span>{' '}
      <button type="button" className="chip-act" onClick={() => onDismissStale?.(row.job_id)}>Dismiss</button>
    </div>
  ))
}

function PendingRunNote({ pendingRun, onResumePendingRun, onDiscardPendingRun }) {
  if (!pendingRun || typeof pendingRun.tool !== 'string') return null
  return (
    <div className="rail-note rail-pending-run" role="status" data-pending-run={pendingRun.tool}>
      <span>{`Your sign-in expired before ${pendingRun.tool} was submitted. Your inputs were kept.`}</span>{' '}
      <button type="button" className="chip-act" onClick={() => onResumePendingRun?.()}>Review and run</button>{' '}
      <button type="button" className="chip-act" onClick={() => onDiscardPendingRun?.()}>Discard</button>
    </div>
  )
}

// W4d Slice D seating: `spine` renders the rail as a 44px strip (the live
// count and one expand button); `onCollapse` adds the collapse control to the
// expanded rail's header. Both undefined = the rail exactly as before (rail
// OFF is byte-identical by construction).
export default function JobRail({ mock, jobs, currentJob, inflight, reattaching, onSelectJob, onRetryJob, loading, builds, buildFeed, filterQuery = '', onClearFilter = null, totalCount = null, spine = false, onExpand, onCollapse, staleResults, onDismissStale, pendingRun, onResumePendingRun, onDiscardPendingRun, hideWhenEmpty = false }) {
  const inDock = Boolean(useDockController())
  const dockReporter = useDockPanelReporter()
  const toggleRef = useRef(null)
  const restoreToggleFocus = useRef(false)
  const ledgerRef = useRef(null)
  const savedLedgerScrollRef = useRef(0)
  useLayoutEffect(() => {
    const ledger = ledgerRef.current
    if (inDock && !spine && ledger && savedLedgerScrollRef.current > 0) {
      ledger.scrollTop = savedLedgerScrollRef.current
    }
    if (restoreToggleFocus.current) {
      toggleRef.current?.focus()
      restoreToggleFocus.current = false
    }
  }, [inDock, spine])
  const stoppedJobIds = useStoppedJobIds()
  const list = jobs || []
  const knownIds = new Set(list.map((j) => j.job_id))
  const showCurrent = currentJob && (!currentJob.job_id || !knownIds.has(currentJob.job_id))
  const brokerBuilds = new Map(
    (Array.isArray(builds) ? builds : [])
      .filter((record) => record && record.lane === 'broker')
      .map((record) => [record.id, record]),
  )
  const extra = extraBuilds(builds, knownIds)
  // The same number the toolbar badge shows (SurfaceFrame.jsx's Builds()):
  // open jobs, open records from the other lanes, plus the current-session
  // job when it is not already one of `jobs` — one shared definition
  // (currentJobCountsAsRunning) so the badge and this spine cannot drift.
  const liveCount = list.filter((j) => (j.status === 'running' || j.status === 'submitted') && !isJobStopped(j, stoppedJobIds)).length
    + runningBuildCount(extra)
    + (currentJob && !isJobStopped(currentJob, stoppedJobIds) && currentJobCountsAsRunning(currentJob, list) ? 1 : 0)
  useEffect(() => {
    if (!dockReporter) return undefined
    dockReporter.reportStatusText(liveCount > 0 ? `${liveCount} live` : '')
    return undefined
  }, [dockReporter, liveCount])
  useEffect(() => {
    if (!dockReporter) return undefined
    return () => dockReporter.reportStatusText(null)
  }, [dockReporter])
  // SL1: the row whose envelope the center pane is showing carries `current`.
  const selectedId = currentJob && currentJob.job_id

  // First-fetch grace: in live mode an empty list means "still loading" until
  // ~two poll ticks have passed. An explicit loading prop takes precedence;
  // cached rows stay visible while the host refetches them.
  const [settled, setSettled] = useState(false)
  useEffect(() => {
    if (mock) return undefined
    const t = setTimeout(() => setSettled(true), 4000)
    return () => clearTimeout(t)
  }, [mock])
  const hasRows = !!showCurrent || list.length > 0 || extra.length > 0
  const feedStatus = buildFeed?.status || null
  const feedNoAccess = feedStatus === 'auth' || feedStatus === 'forbidden' || isNoAccessError(buildFeed?.errorStatus)
  const feedFailed = !feedNoAccess && (feedStatus === 'stale' || feedStatus === 'error')
  const loaded = typeof loading === 'boolean' ? !loading : mock || settled || hasRows || feedFailed || feedNoAccess
  const phase = useLoadingPhase(!loaded)
  const showSkeleton = !hasRows && !feedFailed && !feedNoAccess && (phase === 'shown' || phase === 'long')
  const emptyListState = !hasRows ? describeListState({
    noun: 'builds',
    loading: !loaded,
    loaded,
    error: feedFailed ? FEED_NOTE.stale.text : null,
    errorStatus: buildFeed?.errorStatus ?? (feedStatus === 'auth' ? 401 : feedStatus === 'forbidden' ? 403 : null),
    noAccess: feedNoAccess,
    totalCount: totalCount != null ? totalCount : 0,
    visibleCount: 0,
    filtered: Boolean(filterQuery),
    sentences: {
      loading: 'Loading jobs and builds...',
      noAccess: feedStatus === 'auth' ? FEED_NOTE.auth.text : FEED_NOTE.forbidden.text,
      failed: 'Could not load builds. Try again.',
      filtered: 'No jobs or builds match your filter.',
      empty: 'Jobs you dispatch will appear here.',
    },
    actions: {
      loading: 'Retry',
      noAccess: feedStatus === 'auth' ? 'Resume' : 'Retry',
      failed: 'Retry',
      filtered: 'Clear filter',
      empty: 'Dispatch a prompt',
    },
  }) : null
  // hideWhenEmpty (the authoring demo profile): no live job, no row and no
  // pending, stale, or failure note means the monitor would only say "nothing yet".
  if (hideWhenEmpty && !hasRows && liveCount === 0 && !feedFailed && !feedNoAccess
    && !(reattaching && inflight)
    && !(pendingRun && typeof pendingRun.tool === 'string')
    && !(Array.isArray(staleResults) && staleResults.length > 0)) return null

  // Day-grouped ledger rows (list arrives newest-first from the server).
  const rows = []
  let lastDay = null
  for (const job of list) {
    const w = fmtWhen(job.created_at)
    if (w && w.day !== lastDay) {
      rows.push(<div key={`day-${w.day}`} className="rail-day">{dayLabel(w.date)}</div>)
      lastDay = w.day
    }
    rows.push(
      <JobRow
        key={job.job_id}
        job={job}
        buildRecord={brokerBuilds.get(job.job_id)}
        current={selectedId != null && job.job_id === selectedId}
        stopped={isJobStopped(job, stoppedJobIds)}
        onSelect={onSelectJob}
        onRetry={onRetryJob}
      />,
    )
  }
  if (extra.length > 0) {
    rows.push(<div key="builds-group" className="rail-day rail-builds-group">Other builds and autonomous tasks</div>)
    // Day-grouped exactly like the jobs ledger above (TM1): a clock-only
    // tail is only honest inside a day boundary, so a week-old run must get
    // one too, not just the live jobs list.
    let lastExtraDay = null
    for (const record of extra) {
      const w = fmtWhen(record.started)
      if (w && w.day !== lastExtraDay) {
        rows.push(<div key={`extra-day-${w.day}`} className="rail-day">{dayLabel(w.date)}</div>)
        lastExtraDay = w.day
      }
      rows.push(<BuildQueueCard key={`${record.lane}:${record.id}`} record={record} />)
    }
  }

  const spineToolbar = (
    <div className="rail-spine" role="toolbar" aria-label="Job monitor" aria-orientation="vertical">
      <button
        type="button"
        className="spine-btn spine-expand"
        ref={toggleRef}
        aria-label={`Expand the job monitor (${liveCount} live)`}
        title="Expand the job monitor"
        onClick={(event) => { restoreToggleFocus.current = document.activeElement === event.currentTarget; onExpand?.() }}
      >
        «
      </button>
      <span className="rail-spine-count" title={`${liveCount} live jobs`} aria-hidden="true">{liveCount}</span>
    </div>
  )

  const railContent = (
    <>
      <h2>
        Job monitor
        <span className="n">{mock ? 'session' : `${liveCount} live`}</span>
        {onCollapse && (
          <button
            type="button"
            className="spine-btn spine-collapse"
            ref={spine ? undefined : toggleRef}
            aria-label="Collapse the job monitor"
            title="Collapse the job monitor"
            onClick={(event) => {
              if (inDock && ledgerRef.current) savedLedgerScrollRef.current = ledgerRef.current.scrollTop
              restoreToggleFocus.current = document.activeElement === event.currentTarget
              onCollapse()
            }}
          >
            »
          </button>
        )}
      </h2>

      {mock && (
        <div className="rail-note">
          This demo shows jobs from your current session. Sign in to see your recent cloud jobs.
        </div>
      )}

      {reattaching && inflight && (
        <div className="reattach">
          <span>Re-attaching to in-flight job: {inflight.tool}</span>
        </div>
      )}

      <BuildFeedNotes buildFeed={buildFeed} showFeedNote={hasRows} />

      <PendingRunNote
        pendingRun={pendingRun}
        onResumePendingRun={onResumePendingRun}
        onDiscardPendingRun={onDiscardPendingRun}
      />

      <StaleResultNotes staleResults={staleResults} onDismissStale={onDismissStale} />

      <div
        className="rail-ledger"
        ref={inDock ? ledgerRef : undefined}
        onScroll={inDock ? (event) => {
          if (!spine) savedLedgerScrollRef.current = event.currentTarget.scrollTop
        } : undefined}
        style={!loaded && hasRows ? { opacity: 0.6 } : undefined}
      >
        {showCurrent && (
          <JobRow
            job={currentJob}
            buildRecord={currentJob.job_id ? brokerBuilds.get(currentJob.job_id) : undefined}
            current
            stopped={isJobStopped(currentJob, stoppedJobIds)}
            onSelect={onSelectJob}
            onRetry={onRetryJob}
          />
        )}
        {rows}
      </div>

      {emptyListState?.kind === 'loading' && (
        <div data-list-state="loading">
          <div className="rail-note" role="status">{emptyListState.sentence}</div>
          {showSkeleton && (
            <div className="rail-ske">
              <div className="skeleton-row" />
              <div className="skeleton-row" />
            </div>
          )}
        </div>
      )}

      {emptyListState?.kind === 'no-access' && (
        <div className="rail-note rail-feed" role="alert" data-feed={feedStatus || 'no-access'} data-list-state="no-access">
          {emptyListState.sentence}{' '}
          {buildFeed?.onRetry && (
            <button type="button" className="chip-act" onClick={buildFeed.onRetry}>{emptyListState.actionLabel}</button>
          )}
        </div>
      )}

      {emptyListState?.kind === 'failed' && (
        <div className="rail-note rail-feed" role="alert" data-feed={feedStatus || 'stale'} data-list-state="failed">
          {emptyListState.sentence}{' '}
          {buildFeed?.onRetry && (
            <button type="button" className="chip-act" onClick={buildFeed.onRetry}>{emptyListState.actionLabel}</button>
          )}
        </div>
      )}

      {emptyListState?.kind === 'filtered' && (
        <div className="rail-empty" data-list-state="filtered">
          <div className="rail-note" role="status">{emptyListState.sentence}</div>
          {onClearFilter && (
            <button type="button" className="chip-act" onClick={onClearFilter}>{emptyListState.actionLabel}</button>
          )}
        </div>
      )}

      {emptyListState?.kind === 'empty' && (
        <div className="rail-empty" data-list-state="empty">
          <div className="rail-note">{emptyListState.sentence}</div>
          <button type="button" className="chip-act" onClick={focusComposer}>{emptyListState.actionLabel}</button>
        </div>
      )}
    </>
  )

  if (!inDock) {
    if (spine) {
      return (
        <aside id="job-rail" className="rail" role="complementary" aria-label="Job monitor" tabIndex={-1} data-spine="true" data-job-rail={ENV_STUDIO_CONCEPT_C || undefined}>
          {spineToolbar}
        </aside>
      )
    }
    return (
      <aside id="job-rail" className="rail" role="complementary" aria-label="Job monitor" tabIndex={-1} data-job-rail={ENV_STUDIO_CONCEPT_C || undefined} style={{ minWidth: 240 }}>
        {railContent}
      </aside>
    )
  }

  return (
    <aside
      id="job-rail"
      className="rail"
      role="complementary"
      aria-label="Job monitor"
      tabIndex={-1}
      data-spine={spine ? 'true' : undefined}
      data-job-rail={ENV_STUDIO_CONCEPT_C || undefined}
      data-live-count={liveCount}
      style={spine ? undefined : { minWidth: 240 }}
    >
      {spine && spineToolbar}
      <div className="rail-body" hidden={spine} aria-hidden={spine ? 'true' : undefined}>
        {railContent}
      </div>
    </aside>
  )
}
