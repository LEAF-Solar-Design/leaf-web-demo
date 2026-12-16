// Right-rail inbox (slice 13a + NOT-03 + VER-03): renders actionable
// notifications from the notification bus (lib/notifications.js) alongside a
// separate quiet Activity section built from server-backed project receipts
// (lib/activityLedger.js). No bell icon, no unread counter, no client-side
// toast guesses in Activity, and no polling faster than existing refreshes.
// Persists only a last-seen marker per user and project (never activity content).
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import './rails.css'

import { getStoredOrgId } from '../api.js'
import { subscribeActiveScope } from '../auth/activeScope.js'
import {
  MAX_ACTIVITY_ENTRIES,
  activityScopeKey,
  loadActivityLedger,
  loadOlderActivity,
  markActivitySeen,
  mergeLiveReceipts,
  partitionActivityBySeen,
  readLastSeenMarker,
  resolveActivityUserKey,
} from '../lib/activityLedger.js'
import { useNotices } from '../lib/notifications.js'
import { absoluteWithZone, dayLabel, fmtWhen, relativeTime } from '../lib/railTime.js'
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

const KIND_DOT = { error: 'dot red', warn: 'dot square', success: 'dot' }

// Every disabled Retry carries a REAL reason in prose (the honesty ladder):
// a notice that never recorded an action truthfully has nothing to retry.
const NO_ACTION_REASON = 'This notice recorded no follow-up action, so there is nothing here to retry.'

function InboxRow({ notice, onDismiss }) {
  const when = fmtWhen(notice.time)
  const hasAction = !!(notice.action && typeof notice.action.onClick === 'function')
  const reason = hasAction ? notice.action.disabledReason?.() : NO_ACTION_REASON
  return (
    <div className="inbox-row">
      <div className="inbox-row-top">
        <span className={KIND_DOT[notice.kind] || 'dot hollow'} />
        <span className="rail-ev">
          <span className="rail-detail">{notice.text}</span>
        </span>
        {when && <span className="rail-when" title={when.abs}>{when.clock}</span>}
      </div>
      <div className="inbox-row-actions">
        <button
          type="button"
          className="chip-act"
          disabled={!hasAction || !!reason}
          onClick={hasAction ? () => { if (!notice.action.disabledReason?.()) notice.action.onClick() } : undefined}
        >
          {notice.action?.label || 'Retry'}
        </button>
        <button type="button" className="chip-act" onClick={() => onDismiss(notice.id)}>
          Dismiss
        </button>
      </div>
      {reason && <p className="lock-note">{reason}</p>}
    </div>
  )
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

const MIN_ACTIVITY_VISIBLE_MS = 2000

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
  bus,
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
  const notices = useNotices(bus)
  const now = useRelativeNow()
  const [expanded, setExpanded] = useState(true)
  // Dismiss only hides a notice from THIS view; the bus ring is never mutated.
  const [dismissedIds, setDismissedIds] = useState(() => new Set())
  const visible = notices.filter((n) => !dismissedIds.has(n.id))
  const dismiss = (id) => setDismissedIds((prev) => new Set(prev).add(id))
  const [scopeVersion, setScopeVersion] = useState(0)
  const [ledger, setLedger] = useState(EMPTY_LEDGER)
  const [loading, setLoading] = useState(false)
  const [olderLoading, setOlderLoading] = useState(false)
  const [olderError, setOlderError] = useState(false)
  const [baselineMarker, setBaselineMarker] = useState(null)

  const requestRef = useRef(0)
  const olderLatchRef = useRef(false)
  const abortRef = useRef(null)
  const visibleSinceRef = useRef(null)
  const seenContextRef = useRef({
    userId: null,
    projectId: null,
    entries: [],
    loading: false,
    storage: undefined,
  })

  useEffect(() => subscribeActiveScope(() => setScopeVersion((v) => v + 1)), [])

  const effectiveOrgId = orgId || workspace?.project?.org_id || getStoredOrgId() || null
  const effectiveProjectId = projectId
    || workspace?.project?.project_id
    || (!mock && workspaceProject?.kind === 'project' ? readStoredProjectId(effectiveOrgId) : null)
    || null
  const effectiveDrawingId = drawingId || workspaceProject?.drawingName || null

  // Keep mutable caller objects (services, storage, live arrays) in a ref so
  // refresh depends solely on the stable scopeKey and never loops on new refs.
  const liveInputsRef = useRef(null)
  liveInputsRef.current = {
    projectId: effectiveProjectId,
    orgId: effectiveOrgId,
    drawingId: effectiveDrawingId,
    mock,
    signedIn,
    workspace,
    jobs,
    builds,
    mcpServers,
    services,
    storage,
  }

  const effectiveUserId = useMemo(
    () => resolveActivityUserKey(userId, liveInputsRef.current.storage),
    [userId, scopeVersion],
  )

  // Read the prior last-seen marker whenever user or project changes.
  useEffect(() => {
    setBaselineMarker(readLastSeenMarker(effectiveUserId, effectiveProjectId, liveInputsRef.current.storage))
  }, [effectiveUserId, effectiveProjectId])

  const scopeKey = activityScopeKey({
    projectId: effectiveProjectId,
    orgId: effectiveOrgId,
    drawingId: effectiveDrawingId,
    mock,
    signedIn,
    hasServices: Boolean(services),
  })

  const refresh = useCallback(async () => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const generation = ++requestRef.current
    olderLatchRef.current = false
    setOlderLoading(false)
    setOlderError(false)

    const live = liveInputsRef.current
    if (live.mock || (!live.signedIn && !live.services)) {
      setLedger({ ...EMPTY_LEDGER, projectId: live.projectId })
      setLoading(false)
      return
    }
    if (!live.projectId && !live.drawingId) {
      setLedger({ ...EMPTY_LEDGER, projectId: null })
      setLoading(false)
      return
    }

    setLedger((current) => (current.projectId === live.projectId
      ? current
      : { ...EMPTY_LEDGER, projectId: live.projectId }))
    setLoading(true)
    try {
      const next = await loadActivityLedger({
        projectId: live.projectId,
        orgId: live.orgId,
        drawingId: live.drawingId,
        workspace: live.workspace,
        liveJobs: live.jobs,
        liveBuilds: live.builds,
        liveMcpServers: live.mcpServers,
        signal: controller.signal,
        services: live.services,
        storage: live.storage,
      })
      if (requestRef.current !== generation || controller.signal.aborted) return
      setLedger(next)
    } catch {
      if (requestRef.current !== generation || controller.signal.aborted) return
      setLedger((current) => ({ ...current, unavailable: ['activity'] }))
    } finally {
      if (requestRef.current === generation) setLoading(false)
    }
  }, [scopeKey])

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

  // Keep the latest committed view context for leave/collapse flush without
  // overwriting the prior scope before its cleanup runs.
  useEffect(() => {
    seenContextRef.current = {
      userId: effectiveUserId,
      projectId: effectiveProjectId,
      entries,
      loading,
      storage: liveInputsRef.current.storage,
    }
  }, [effectiveProjectId, effectiveUserId, entries, loading])

  // Start the visibility clock once the panel is expanded with loaded entries.
  // Live merges never advance the last-seen marker on their own.
  const hasEntries = entries.length > 0
  useEffect(() => {
    if (!expanded || loading || !hasEntries || !effectiveUserId || !effectiveProjectId) return
    if (visibleSinceRef.current === null && document.visibilityState !== 'hidden') {
      visibleSinceRef.current = Date.now()
    }
  }, [effectiveProjectId, effectiveUserId, expanded, hasEntries, loading])

  // Advance the last-seen marker only when the user collapses or leaves the
  // panel after it was visible for at least MIN_ACTIVITY_VISIBLE_MS (2s).
  useEffect(() => {
    if (!expanded || !effectiveUserId || !effectiveProjectId) {
      visibleSinceRef.current = null
      return undefined
    }
    const flushIfDwelt = (updateBaseline) => {
      const since = visibleSinceRef.current
      visibleSinceRef.current = null
      if (since === null || Date.now() - since < MIN_ACTIVITY_VISIBLE_MS) return
      const ctx = seenContextRef.current
      if (ctx.userId !== effectiveUserId || ctx.projectId !== effectiveProjectId) return
      if (ctx.entries.length === 0) return
      const saved = markActivitySeen(ctx.userId, ctx.projectId, ctx.entries, ctx.storage)
      if (updateBaseline && saved) setBaselineMarker(saved)
    }
    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        flushIfDwelt(true)
      } else {
        const ctx = seenContextRef.current
        if (!ctx.loading && ctx.entries.length > 0 && visibleSinceRef.current === null) {
          visibleSinceRef.current = Date.now()
        }
      }
    }
    const onPageHide = () => flushIfDwelt(false)
    document.addEventListener?.('visibilitychange', onVisibilityChange)
    window.addEventListener?.('pagehide', onPageHide)
    return () => {
      document.removeEventListener?.('visibilitychange', onVisibilityChange)
      window.removeEventListener?.('pagehide', onPageHide)
      flushIfDwelt(false)
    }
  }, [effectiveProjectId, effectiveUserId, expanded])

  const handleToggleExpanded = useCallback(() => {
    if (expanded) {
      const since = visibleSinceRef.current
      visibleSinceRef.current = null
      if (
        since !== null
        && Date.now() - since >= MIN_ACTIVITY_VISIBLE_MS
        && effectiveUserId
        && effectiveProjectId
        && entries.length > 0
      ) {
        const saved = markActivitySeen(
          effectiveUserId,
          effectiveProjectId,
          entries,
          liveInputsRef.current.storage,
        )
        if (saved) setBaselineMarker(saved)
      }
    }
    setExpanded((v) => !v)
  }, [effectiveProjectId, effectiveUserId, entries, expanded])

  const acknowledgeSeen = useCallback(() => {
    const saved = markActivitySeen(
      effectiveUserId,
      effectiveProjectId,
      entries,
      liveInputsRef.current.storage,
    )
    if (saved) setBaselineMarker(saved)
    visibleSinceRef.current = Date.now()
  }, [effectiveProjectId, effectiveUserId, entries])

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
        services: liveInputsRef.current.services,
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
  }, [effectiveProjectId, entries, ledger, loading])

  if (hideWhenEmpty && visible.length === 0 && !loading && entries.length === 0) return null

  const emptyMessage = mock
    ? 'Activity receipts appear here when connected to a live workspace.'
    : !signedIn && !services
      ? 'Sign in to see project activity.'
      : !effectiveProjectId
        ? 'Open a project to see server activity receipts.'
        : 'No project activity recorded yet.'

  return (
    <aside className="job-inbox" role="complementary" aria-label="Notifications">
      <h2>
        Notifications
        <span className="n">{visible.length}</span>
        {/* Its own class, NOT `.spine-btn .spine-collapse`: those are the
            studio spine's furniture (JobRail / NavRail collapse-to-spine), and
            the inbox renders wherever the job rail slot is passed, so it must
            never wear a studio-only marker. The look is shared by
            selector in landing.css (`.spine-btn, .inbox-toggle`). */}
        <button
          type="button"
          className="inbox-toggle"
          aria-expanded={expanded}
          aria-label={expanded ? 'Collapse the notification inbox' : 'Expand the notification inbox'}
          title={expanded ? 'Collapse' : 'Expand'}
          onClick={handleToggleExpanded}
        >
          {expanded ? '»' : '«'}
        </button>
      </h2>
      {expanded && (
        <>
          {visible.length === 0 ? (
            <div className="rail-note">
              No notices yet. Run results and alerts appear here.
            </div>
          ) : (
            <div className="rail-ledger">
              {visible.map((n) => <InboxRow key={n.id} notice={n} onDismiss={dismiss} />)}
            </div>
          )}
          <section className="activity-section" aria-label="Activity" data-testid="activity-ledger">
            <h3 className="activity-head">
              Activity
              {!mock && (signedIn || services) && (
                <button
                  type="button"
                  className="chip-act activity-refresh"
                  disabled={loading}
                  onClick={() => { void refresh() }}
                >
                  {loading ? 'Refreshing...' : 'Refresh'}
                </button>
              )}
            </h3>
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
          </section>
        </>
      )}
    </aside>
  )
}
