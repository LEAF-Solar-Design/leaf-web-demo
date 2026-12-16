// Quiet Activity panel (NOT-03 + VER-03): renders server-backed project
// receipts merged by lib/activityLedger.js in the right-rail Activity column.
// No bell icon, no unread counter, no client-side toast guesses, and no
// polling faster than existing refreshes. Persists only a last-seen marker
// per user and project (never activity content).
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import './rails.css'

import { getStoredOrgId } from '../api.js'
import { subscribeActiveScope } from '../auth/activeScope.js'
import {
  MAX_ACTIVITY_ENTRIES,
  loadActivityLedger,
  loadOlderActivity,
  markActivitySeen,
  mergeLiveReceipts,
  partitionActivityBySeen,
  readLastSeenMarker,
  resolveActivityUserKey,
} from '../lib/activityLedger.js'
import { absoluteWithZone, dayLabel, relativeTime } from '../lib/railTime.js'
import useRelativeNow from '../lib/useRelativeNow.js'
import { navigate } from '../site/router.js'

// A notice can survive its scene. Keep one requested preview until the console
// has mounted and loaded the same drawing, without reloading demo history.
let pendingVersionView = null
export function requestNoticeVersionView(drawingId, version, isCurrent = () => true) {
  pendingVersionView = { drawingId, version, isCurrent }
  navigate('/app')
}
export function peekNoticeVersionView() {
  if (pendingVersionView && !pendingVersionView.isCurrent()) pendingVersionView = null
  return pendingVersionView
}
export function takeNoticeVersionView(drawingId) {
  peekNoticeVersionView()
  if (pendingVersionView?.drawingId !== drawingId) return null
  const request = pendingVersionView
  pendingVersionView = null
  return request
}

const TONE_DOT = Object.freeze({
  ok: 'dot',
  warn: 'dot square',
  err: 'dot red',
  mut: 'dot hollow',
})

const EMPTY_LEDGER = Object.freeze({
  projectId: null,
  entries: [],
  linkedRefs: new Set(),
  cursors: { materials: null, references: null, engineChanges: null },
  hasOlder: false,
  capped: false,
  unavailable: [],
})

function readStoredProjectId(orgId) {
  if (!orgId) return null
  const key = `leaf.project_id:${orgId}`
  try {
    const tab = globalThis.sessionStorage?.getItem(key)
    if (tab) return tab
  } catch { /* storage unavailable */ }
  try {
    return globalThis.localStorage?.getItem(key) || null
  } catch {
    return null
  }
}

function ActivityRow({ entry, now }) {
  const whenRel = relativeTime(entry.at, now)
  const whenAbs = absoluteWithZone(entry.at)
  const iso = Number.isFinite(entry.at) ? new Date(entry.at).toISOString() : undefined
  return (
    <li className="rail-row activity-row" data-activity-id={entry.id} data-activity-kind={entry.kind}>
      <span className={TONE_DOT[entry.tone] || 'dot hollow'} aria-hidden="true" />
      <span className="rail-ev">
        <span className="activity-summary">{entry.summary}</span>
        {entry.detail && <span className="rail-detail">· {entry.detail}</span>}
      </span>
      <time className="rail-when" dateTime={iso} title={whenAbs}>{whenRel}</time>
    </li>
  )
}

function renderDayGroupedRows(entries, now, prefix) {
  const nodes = []
  let lastDay = null
  for (const entry of entries) {
    const d = new Date(entry.at)
    const dayKey = Number.isNaN(d.getTime()) ? null : d.toDateString()
    if (dayKey && dayKey !== lastDay) {
      nodes.push(<li key={`${prefix}-day-${dayKey}`} className="rail-day" role="presentation">{dayLabel(d)}</li>)
      lastDay = dayKey
    }
    nodes.push(<ActivityRow key={entry.id} entry={entry} now={now} />)
  }
  return nodes
}

export default function JobInbox({
  hideWhenEmpty = false,
  mock = false,
  signedIn = false,
  projectId = null,
  orgId = null,
  drawingId = null,
  userId = null,
  workspace = null,
  workspaceProject = null,
  jobs = [],
  builds = [],
  mcpServers = [],
  services = null,
  storage = undefined,
} = {}) {
  const now = useRelativeNow()
  const [expanded, setExpanded] = useState(true)
  const [scopeVersion, setScopeVersion] = useState(0)
  const [ledger, setLedger] = useState(EMPTY_LEDGER)
  const [loading, setLoading] = useState(false)
  const [olderLoading, setOlderLoading] = useState(false)
  const [olderError, setOlderError] = useState(false)
  const [baselineMarker, setBaselineMarker] = useState(null)

  const requestRef = useRef(0)
  const olderLatchRef = useRef(false)
  const abortRef = useRef(null)

  useEffect(() => subscribeActiveScope(() => setScopeVersion((v) => v + 1)), [])

  const effectiveOrgId = orgId || workspace?.project?.org_id || getStoredOrgId() || null
  const effectiveProjectId = projectId
    || workspace?.project?.project_id
    || (!mock && workspaceProject?.kind === 'project' ? readStoredProjectId(effectiveOrgId) : null)
    || null
  const effectiveDrawingId = drawingId || workspaceProject?.drawingName || null
  const effectiveUserId = useMemo(
    () => resolveActivityUserKey(userId, storage),
    [userId, storage, scopeVersion],
  )

  // Read the prior last-seen marker whenever user or project changes.
  useEffect(() => {
    setBaselineMarker(readLastSeenMarker(effectiveUserId, effectiveProjectId, storage))
  }, [effectiveUserId, effectiveProjectId, storage])

  const liveInputsRef = useRef({ workspace, jobs, builds, mcpServers })
  liveInputsRef.current = { workspace, jobs, builds, mcpServers }

  const refresh = useCallback(async () => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const generation = ++requestRef.current
    olderLatchRef.current = false
    setOlderLoading(false)
    setOlderError(false)

    if (mock || (!signedIn && !services)) {
      setLedger({ ...EMPTY_LEDGER, projectId: effectiveProjectId })
      setLoading(false)
      return
    }
    if (!effectiveProjectId && !effectiveDrawingId) {
      setLedger({ ...EMPTY_LEDGER, projectId: null })
      setLoading(false)
      return
    }

    setLoading(true)
    try {
      const live = liveInputsRef.current
      const next = await loadActivityLedger({
        projectId: effectiveProjectId,
        orgId: effectiveOrgId,
        drawingId: effectiveDrawingId,
        workspace: live.workspace,
        liveJobs: live.jobs,
        liveBuilds: live.builds,
        liveMcpServers: live.mcpServers,
        signal: controller.signal,
        services,
        storage,
      })
      if (requestRef.current !== generation || controller.signal.aborted) return
      setLedger(next)
    } catch {
      if (requestRef.current !== generation || controller.signal.aborted) return
      setLedger((current) => ({ ...current, unavailable: ['activity'] }))
    } finally {
      if (requestRef.current === generation) setLoading(false)
    }
  }, [effectiveDrawingId, effectiveOrgId, effectiveProjectId, mock, services, signedIn, storage])

  useEffect(() => {
    void refresh()
    return () => {
      abortRef.current?.abort()
      requestRef.current += 1
    }
  }, [refresh])

  // Fold live refreshes from existing controllers without polling faster.
  const entries = useMemo(() => mergeLiveReceipts(ledger.entries, {
    projectId: effectiveProjectId,
    liveJobs: jobs,
    liveBuilds: builds,
    liveMcpServers: mcpServers,
    linkedRefs: ledger.linkedRefs,
    maxEntries: MAX_ACTIVITY_ENTRIES,
  }), [builds, effectiveProjectId, jobs, ledger.entries, ledger.linkedRefs, mcpServers])

  const { missed, earlier } = useMemo(
    () => partitionActivityBySeen(entries, baselineMarker),
    [baselineMarker, entries],
  )

  // Persist ONLY the last-seen marker (never content) when expanded with receipts.
  useEffect(() => {
    if (!expanded || loading || !effectiveUserId || !effectiveProjectId || entries.length === 0) return
    markActivitySeen(effectiveUserId, effectiveProjectId, entries, storage)
  }, [effectiveProjectId, effectiveUserId, entries, expanded, loading, storage])

  const acknowledgeSeen = useCallback(() => {
    const saved = markActivitySeen(effectiveUserId, effectiveProjectId, entries, storage)
    if (saved) setBaselineMarker(saved)
  }, [effectiveProjectId, effectiveUserId, entries, storage])

  const handleLoadOlder = useCallback(async () => {
    if (!ledger.hasOlder || olderLatchRef.current || loading) return
    olderLatchRef.current = true
    setOlderLoading(true)
    setOlderError(false)
    const generation = requestRef.current
    try {
      const next = await loadOlderActivity({
        projectId: effectiveProjectId,
        state: { ...ledger, entries },
        maxEntries: MAX_ACTIVITY_ENTRIES,
        signal: abortRef.current?.signal,
        services,
      })
      if (requestRef.current !== generation) return
      setLedger(next)
      if (next.unavailable.length > 0 && next.entries.length === entries.length) {
        setOlderError(true)
      }
    } catch {
      if (requestRef.current === generation) setOlderError(true)
    } finally {
      olderLatchRef.current = false
      if (requestRef.current === generation) setOlderLoading(false)
    }
  }, [effectiveProjectId, entries, ledger, loading, services])

  if (hideWhenEmpty && !loading && entries.length === 0) return null

  const emptyMessage = mock
    ? 'Activity receipts appear here when connected to a live workspace.'
    : !signedIn && !services
      ? 'Sign in to see project activity.'
      : !effectiveProjectId
        ? 'Open a project to see server activity receipts.'
        : 'No project activity recorded yet.'

  return (
    <aside className="job-inbox" aria-label="Activity" data-testid="activity-ledger">
      <h2>
        Activity
        {!mock && (signedIn || services) && expanded && (
          <button
            type="button"
            className="chip-act activity-refresh"
            disabled={loading}
            onClick={() => { void refresh() }}
          >
            {loading ? 'Refreshing...' : 'Refresh'}
          </button>
        )}
        <button
          type="button"
          className="inbox-toggle"
          aria-expanded={expanded}
          aria-label={expanded ? 'Collapse activity' : 'Expand activity'}
          title={expanded ? 'Collapse' : 'Expand'}
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? '»' : '«'}
        </button>
      </h2>
      {expanded && (
        <>
          {ledger.unavailable.length > 0 && (
            <div className="rail-note" role="status">
              Some activity sources could not be reached. Refresh to try again.
            </div>
          )}
          {loading && entries.length === 0 ? (
            <div className="rail-note" role="status">Loading activity...</div>
          ) : entries.length === 0 ? (
            <div className="rail-note">{emptyMessage}</div>
          ) : (
            <ol className="rail-ledger activity-list">
              {missed.length > 0 && (
                <>
                  <li className="rail-day activity-divider" role="presentation">
                    <span>Since last visit</span>
                    <button type="button" className="chip-act" onClick={acknowledgeSeen}>
                      Mark caught up
                    </button>
                  </li>
                  {renderDayGroupedRows(missed, now, 'missed')}
                  {earlier.length > 0 && (
                    <li className="rail-day activity-divider" role="presentation">
                      <span>Earlier</span>
                    </li>
                  )}
                </>
              )}
              {renderDayGroupedRows(earlier, now, 'earlier')}
            </ol>
          )}
          {olderError && (
            <div className="rail-note" role="status">Could not load older activity. Try again.</div>
          )}
          {ledger.hasOlder && (
            <div className="activity-foot">
              <button
                type="button"
                className="chip-act"
                disabled={loading || olderLoading}
                onClick={() => { void handleLoadOlder() }}
              >
                {olderLoading ? 'Loading older...' : olderError ? 'Retry loading older' : 'Load older'}
              </button>
            </div>
          )}
          {ledger.capped && (
            <div className="rail-note">Showing the latest {MAX_ACTIVITY_ENTRIES} activity records.</div>
          )}
        </>
      )}
    </aside>
  )
}
