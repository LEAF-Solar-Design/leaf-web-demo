// Unified read-only UsagePanel (BIL-06): merges Full Studio's operating cost
// transparency view (GET /api/cost, GET /api/cost/history) with per-turn usage
// from live conversation turns and GET /api/usage/cost.
// Read-only: no writes, no checkout, no Stripe, no plan changes, no new routes.

import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { createPortal } from 'react-dom'
import { authHeaders, config, getCost, getUsageCost } from '../api.js'
import { subscribeBeforeLogout } from '../auth.js'
import { readActiveScope, subscribeActiveScope } from '../auth/activeScope.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { isCompositionKey } from '../lib/keyComposition.js'
import {
  getTurnUsageSnapshot,
  subscribeTurnUsage,
} from '../lib/turnUsageStore.js'
import {
  DEFAULT_PAGE_SIZE,
  MAX_TURN_ROWS,
  USAGE_COST_API_MAX_LIMIT,
  formatCreditCount,
  formatIntCount,
  formatTokenCount,
  formatTurnTimestamp,
  formatUsdIntl,
  mergeAndBoundTurns,
  moneyDecimal,
  publicationDate,
  quantityText,
  shareDecimal,
  shiftMonth,
  summarizeMonthTotals,
  summarizeSessionTotals,
} from '../lib/usagePanelModel.js'
import { TurnUsageLine } from './TurnUsageLine.jsx'
import './UsagePanel.css'

export { TurnUsageLine }

const TITLE = 'What Leaf Automation costs to operate'
const COPY = 'This page shows what Leaf Automation actually costs to run, your share of it, and your recent turn usage. It is not a bill and does not change your plan, quotas, or limits.'
const dimensions = [['development', 'Development'], ['ci', 'CI'], ['fleet', 'Fleet'], ['unattributed', 'Unattributed']]
const payerLabels = {
  tenant_plan: 'Your Claude plan',
  tenant_api_key: 'Your own API key',
  leaf: 'Leaf Automation',
  mixed: 'Mixed payers',
  unknown: 'Payer unknown',
}
const statusLabels = { MEASURED: 'Measured', ESTIMATED: 'Estimated' }
const historyStatusLabels = { published: 'Published', unpublished: 'Not yet published', unavailable: 'Unavailable' }
const coverageLabels = { complete: 'Complete coverage', partial: 'Some use may be missing', unknown: 'Coverage unknown' }
const unitLabels = {
  'engine-second': 'seconds of design processing',
  'GB-month': 'gigabyte months',
  'gb-month': 'gigabyte months',
  'build-minutes': 'build minutes',
  'instance-hours': 'server hours',
  'usd-by-environment': 'US dollars split by environment',
  share: 'of the total share',
}

const displayLabel = (labels, value, fallback) => (
  Object.prototype.hasOwnProperty.call(labels, value) ? labels[value] : fallback
)
const coverageLabel = (value) => displayLabel(coverageLabels, value, 'Coverage unknown')
const unitLabel = (value) => displayLabel(unitLabels, value, 'Units unavailable')

async function getCostHistory(from, to, { signal } = {}) {
  try {
    const response = await fetch(
      `${config.apiBase}/api/cost/history?from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`,
      { headers: { 'X-Tenant-Id': config.tenant, ...authHeaders() }, signal },
    )
    if (!response.ok) return null
    return await response.json()
  } catch {
    return null
  }
}

function MonthInput({ value, min, max, onCommit, onCancel }) {
  const [draft, setDraft] = useState(value)
  const inputRef = useRef(null)
  const cancelled = useRef(false)
  useEffect(() => { setDraft(value) }, [value])
  // Handle Escape before the panel returns focus and blur can commit the draft.
  useEscapeOwner('cost-month', true, () => {
    cancelled.current = true
    setDraft(value)
    onCancel()
  }, { layer: 'menu', scope: inputRef, scoped: true })
  const commit = () => {
    if (cancelled.current) return
    if (/^\d{4}-(0[1-9]|1[0-2])$/.test(draft) && (!min || draft >= min) && (!max || draft <= max)) {
      onCommit(draft)
    } else {
      setDraft(value)
    }
  }
  return (
    <input
      ref={inputRef}
      type="month"
      value={draft}
      min={min}
      max={max}
      onChange={(event) => { cancelled.current = false; setDraft(event.target.value) }}
      onBlur={commit}
      onKeyDown={(event) => {
        if (event.key === 'Enter' && !isCompositionKey(event)) { event.preventDefault(); commit() }
      }}
    />
  )
}

function HistoryView({ data, loading, from, to, currentMonth, onFrom, onTo, onRetry, onCancel }) {
  if (loading) return <p role="status">Loading cost history...</p>
  if (!data) {
    return (
      <>
        <p role="status">Cost history is unavailable.</p>
        <button type="button" className="chip-neutral" onClick={onRetry}>Retry history</button>
      </>
    )
  }
  const earliestFrom = shiftMonth(to, -23)
  const latestAllowedTo = shiftMonth(from, 23)
  const latestTo = latestAllowedTo < currentMonth ? latestAllowedTo : currentMonth
  return (
    <>
      <div>
        <label>From month <MonthInput value={from} min={earliestFrom} max={to} onCommit={onFrom} onCancel={onCancel} /></label>
        <label>To month <MonthInput value={to} min={from} max={latestTo} onCommit={onTo} onCancel={onCancel} /></label>
      </div>
      <h3>Months</h3>
      <ul aria-label="Cost history months">
        {(data.months || []).map((month) => (
          <li key={month.period}>
            {month.period}: {displayLabel(historyStatusLabels, month.status, 'Status unavailable')}. Your implied amount: {moneyDecimal(month.your_implied_cost_usd)}
            {month.provisional && ' (provisional)'}
          </li>
        ))}
      </ul>
      <h3>Cumulative resource costs</h3>
      <div className="cost-table-scroll" role="region" aria-label="Cumulative resource costs" tabIndex={0}>
        <table>
          <caption>Cumulative resource costs and your implied amounts (USD)</caption>
          <thead>
            <tr>
              <th scope="col">Resource</th>
              <th scope="col">Gross cost</th>
              <th scope="col">Credits</th>
              <th scope="col">Your implied amount</th>
              <th scope="col">Monthly shares</th>
            </tr>
          </thead>
          <tbody>
            {(data.resources || []).map((row) => (
              <tr key={row.resource_id}>
                <th scope="row">{row.display_name}</th>
                <td>{moneyDecimal(row.gross_cost_usd)}</td>
                <td>{moneyDecimal(row.credits_usd)}</td>
                <td>{moneyDecimal(row.your_implied_cost_usd)}</td>
                <td>{(row.monthly_shares || []).map((entry) => <div key={entry.period}>{entry.period}: {shareDecimal(entry.your_share)}</div>)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row">Cumulative totals</th>
              <td>{moneyDecimal(data.totals?.gross_cost_usd)}</td>
              <td>{moneyDecimal(data.totals?.credits_usd)}</td>
              <td>{moneyDecimal(data.totals?.your_implied_cost_usd)}</td>
              <td>Not applicable</td>
            </tr>
          </tfoot>
        </table>
      </div>
    </>
  )
}

function formatSummaryLine({ tokens, credits, usd }) {
  const parts = []
  const tok = formatTokenCount(tokens)
  if (tok) parts.push(tok)
  const cr = formatCreditCount(credits)
  if (cr) parts.push(cr)
  const money = formatUsdIntl(usd, { compact: true })
  if (money) parts.push(money)
  return parts.join(', ')
}

function TotalsSummary({ sessionTotals, monthTotals, usageCostLoading, costLoading }) {
  const sessionAvailable = sessionTotals.available !== false
  const sessionLine = sessionAvailable ? formatSummaryLine(sessionTotals) : ''
  const sessionPrimary = !sessionAvailable
    ? 'Not available'
    : sessionTotals.turnCount === 0
      ? 'No finished turns yet'
      : (sessionLine || 'Not available')
  const sessionPartial = Boolean(
    sessionTotals.partialTokens || sessionTotals.partialCredits || sessionTotals.partialUsd,
  )
  const sessionMeta = !sessionAvailable
    ? 'Tracked for finished turns in this session'
    : `${formatIntCount(sessionTotals.turnCount) ?? '0'} ${sessionTotals.turnCount === 1 ? 'turn' : 'turns'}${sessionPartial ? ' | Some turns unmetered' : ''}`

  const monthLine = formatSummaryLine(monthTotals)
  const monthLoading = !monthLine && (usageCostLoading || costLoading)
  const monthPrimary = monthLoading ? 'Loading...' : (monthLine || 'Unavailable')
  const monthTurnCount = monthTotals.turnCount
  const monthMetaParts = []
  if (monthTurnCount !== null) {
    monthMetaParts.push(`${formatIntCount(monthTurnCount)} ${monthTurnCount === 1 ? 'turn' : 'turns'}`)
  }
  if (monthTotals.coverage === 'partial') monthMetaParts.push('Partial coverage')
  else if (monthTotals.coverage === 'truncated') monthMetaParts.push('Observed subtotal')
  if (monthTotals.impliedShareUsd) {
    const shareText = moneyDecimal(monthTotals.impliedShareUsd)
    if (shareText !== 'Unavailable') monthMetaParts.push(`Implied share: ${shareText}`)
  }

  return (
    <div className="usage-totals-grid" role="region" aria-label="Session and month usage totals">
      <div className="usage-total-card" data-testid="usage-session-total">
        <div className="usage-total-label">This session</div>
        <div className="usage-total-primary">{sessionPrimary}</div>
        <div className="usage-total-meta">{sessionMeta}</div>
      </div>
      <div className="usage-total-card" data-testid="usage-month-total">
        <div className="usage-total-label">This month</div>
        <div className="usage-total-primary">{monthPrimary}</div>
        <div className="usage-total-meta">
          {monthMetaParts.length ? monthMetaParts.join(' | ') : 'Estimated totals, not a bill'}
        </div>
      </div>
    </div>
  )
}

function formatTurnSpend(row) {
  const parts = []
  const creditsText = formatCreditCount(row.credits)
  if (creditsText) parts.push(creditsText)
  const usdText = formatUsdIntl(row.usd, { compact: true })
  if (usdText) {
    parts.push(row.costSource === 'provider' ? `${usdText} reported` : usdText)
  }
  if (parts.length) return parts.join(', ')
  return row.unmetered ? 'Unmetered' : 'Unavailable'
}

function RecentTurnsSection({
  visibleRows,
  totalLoaded,
  capped,
  loading,
  canLoadMore,
  loadingMore,
  onLoadMore,
}) {
  const countLabel = totalLoaded > 0
    ? `Showing ${formatIntCount(visibleRows.length)} of ${formatIntCount(totalLoaded)} ${totalLoaded === 1 ? 'turn' : 'turns'}`
    : null
  const reachedCap = visibleRows.length >= MAX_TURN_ROWS || capped

  return (
    <section className="usage-turns-section" aria-label="Recent turns">
      <div className="usage-turns-head">
        <h3>Recent turns</h3>
        {countLabel && <span className="usage-turns-count" data-testid="usage-turns-count">{countLabel}</span>}
      </div>
      {loading && visibleRows.length === 0 ? (
        <p role="status">Loading recent turns...</p>
      ) : visibleRows.length === 0 ? (
        <p role="status">No recent turns recorded yet.</p>
      ) : (
        <>
          <div className="cost-table-scroll" role="region" aria-label="Recent turn usage" tabIndex={0}>
            <table className="usage-turns-table" data-testid="usage-turns-table">
              <caption>Per-turn usage for this session and recent workspace turns</caption>
              <thead>
                <tr>
                  <th scope="col">Time</th>
                  <th scope="col">Model</th>
                  <th scope="col">Tokens</th>
                  <th scope="col">Cost</th>
                </tr>
              </thead>
              <tbody>
                {visibleRows.map((row) => (
                  <tr key={row.key} data-testid="usage-turn-row">
                    <td>
                      {row.ts ? <time dateTime={row.ts}>{formatTurnTimestamp(row.ts)}</time> : 'This session'}
                      {row.isCurrentSession && <span className="usage-session-badge">Session</span>}
                    </td>
                    <td>{row.modelLabel}</td>
                    <td>{formatTokenCount(row.tokens) ?? 'Unavailable'}</td>
                    <td>{formatTurnSpend(row)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="usage-turns-foot">
            {canLoadMore && (
              <button
                type="button"
                className="chip-neutral usage-load-more"
                data-testid="usage-load-more"
                disabled={loadingMore}
                onClick={onLoadMore}
              >
                {loadingMore ? 'Loading more...' : 'Load more'}
              </button>
            )}
            {reachedCap && (
              <p className="usage-turns-cap-note" role="status">
                Showing the most recent {formatIntCount(MAX_TURN_ROWS)} turns.
              </p>
            )}
          </div>
        </>
      )}
    </section>
  )
}

export default function UsagePanel({
  mock = false,
  readsPaused = false,
  inline = false,
  open: controlledOpen,
  onOpenChange = null,
  sessionId = null,
  turns = null,
  hasMore = false,
  onLoadMore = null,
  loadingMore = false,
}) {
  const currentMonth = new Date().toISOString().slice(0, 7)
  const [period, setPeriod] = useState(currentMonth)
  const [view, setView] = useState('monthly')
  const [historyFrom, setHistoryFrom] = useState(shiftMonth(currentMonth, -2))
  const [historyTo, setHistoryTo] = useState(currentMonth)
  const [history, setHistory] = useState(null)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyRetry, setHistoryRetry] = useState(0)
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(false)
  const [retry, setRetry] = useState(0)

  const [usageCost, setUsageCost] = useState(null)
  const [usageCostLoading, setUsageCostLoading] = useState(false)
  const [usageCostDisabled, setUsageCostDisabled] = useState(false)
  const [apiTurnLimit, setApiTurnLimit] = useState(DEFAULT_PAGE_SIZE)
  const [visibleCount, setVisibleCount] = useState(DEFAULT_PAGE_SIZE)

  const [internalOpen, setInternalOpen] = useState(false)
  const isControlled = typeof controlledOpen === 'boolean'
  const open = inline ? true : (isControlled ? controlledOpen : internalOpen)
  const setOpen = (next) => {
    if (!isControlled) setInternalOpen(next)
    onOpenChange?.(next)
  }

  const trigger = useRef(null)
  const closeButton = useRef(null)
  const panelRef = useRef(null)

  const storeSnapshot = useSyncExternalStore(
    subscribeTurnUsage,
    getTurnUsageSnapshot,
    getTurnUsageSnapshot,
  )

  const [scopeState, setScopeState] = useState(() => ({ scope: readActiveScope(), rev: 0 }))
  const scopeKey = `${scopeState.scope ?? ''}:${scopeState.rev}`

  const costRequestRef = useRef({ token: 0, controller: null })
  const historyRequestRef = useRef({ token: 0, controller: null })
  const usageCostRequestRef = useRef({ token: 0, controller: null })

  const invalidateInFlightRequests = () => {
    for (const ref of [costRequestRef, historyRequestRef, usageCostRequestRef]) {
      ref.current.token += 1
      ref.current.controller?.abort()
      ref.current.controller = null
    }
  }

  useEffect(() => {
    const clearPanelState = () => {
      invalidateInFlightRequests()
      setData(null)
      setLoading(false)
      setHistory(null)
      setHistoryLoading(false)
      setUsageCost(null)
      setUsageCostLoading(false)
      setUsageCostDisabled(false)
      setApiTurnLimit(DEFAULT_PAGE_SIZE)
      setVisibleCount(DEFAULT_PAGE_SIZE)
    }
    const unsubLogout = subscribeBeforeLogout(clearPanelState)
    const unsubScope = subscribeActiveScope(() => {
      clearPanelState()
      setScopeState((prev) => ({ scope: readActiveScope(), rev: prev.rev + 1 }))
    })
    return () => {
      unsubLogout()
      unsubScope()
      invalidateInFlightRequests()
    }
  }, [])

  // A known guest keeps the panel and its button but makes no cost reads.
  useEffect(() => {
    const req = costRequestRef.current
    const token = ++req.token
    req.controller?.abort()
    req.controller = null
    if (mock || readsPaused) {
      setData(null)
      setLoading(false)
      return undefined
    }
    const controller = new AbortController()
    req.controller = controller
    const requestScope = readActiveScope()
    let active = true
    const isCurrent = () => (
      active
      && !controller.signal.aborted
      && req.token === token
      && readActiveScope() === requestScope
    )
    setLoading(true)
    setData(null)
    getCost(period, { signal: controller.signal })
      .then((result) => {
        if (isCurrent()) setData(result)
      })
      .catch(() => {
        if (isCurrent()) setData(null)
      })
      .finally(() => {
        if (req.controller === controller) req.controller = null
        if (isCurrent()) setLoading(false)
      })
    return () => {
      active = false
      if (req.token === token) req.token += 1
      controller.abort()
      if (req.controller === controller) req.controller = null
    }
  }, [mock, readsPaused, period, retry, scopeKey])

  useEffect(() => {
    const req = historyRequestRef.current
    const token = ++req.token
    req.controller?.abort()
    req.controller = null
    if (mock || readsPaused) {
      setHistory(null)
      setHistoryLoading(false)
      return undefined
    }
    if (view !== 'history') return undefined
    const controller = new AbortController()
    req.controller = controller
    const requestScope = readActiveScope()
    let active = true
    const isCurrent = () => (
      active
      && !controller.signal.aborted
      && req.token === token
      && readActiveScope() === requestScope
    )
    setHistoryLoading(true)
    setHistory(null)
    getCostHistory(historyFrom, historyTo, { signal: controller.signal })
      .then((result) => {
        if (isCurrent()) setHistory(result)
      })
      .finally(() => {
        if (req.controller === controller) req.controller = null
        if (isCurrent()) setHistoryLoading(false)
      })
    return () => {
      active = false
      if (req.token === token) req.token += 1
      controller.abort()
      if (req.controller === controller) req.controller = null
    }
  }, [mock, readsPaused, view, historyFrom, historyTo, historyRetry, scopeKey])

  // Read-only per-turn and monthly summary from existing GET /api/usage/cost.
  // Only fetched while the panel is open (or inline) so closed chrome makes no extra reads.
  useEffect(() => {
    const req = usageCostRequestRef.current
    const token = ++req.token
    req.controller?.abort()
    req.controller = null
    if (mock || readsPaused) {
      setUsageCost(null)
      setUsageCostLoading(false)
      return undefined
    }
    if (!open || usageCostDisabled) {
      setUsageCostLoading(false)
      return undefined
    }
    const controller = new AbortController()
    req.controller = controller
    const requestScope = readActiveScope()
    let active = true
    const isCurrent = () => (
      active
      && !controller.signal.aborted
      && req.token === token
      && readActiveScope() === requestScope
    )
    setUsageCostLoading(true)
    getUsageCost({ limit: apiTurnLimit, period: 'month', signal: controller.signal })
      .then((result) => {
        if (!isCurrent()) return
        setUsageCost(result && typeof result === 'object' ? result : null)
      })
      .catch((error) => {
        if (!isCurrent()) return
        if (error?.status === 404) setUsageCostDisabled(true)
        setUsageCost(null)
      })
      .finally(() => {
        if (req.controller === controller) req.controller = null
        if (isCurrent()) setUsageCostLoading(false)
      })
    return () => {
      active = false
      if (req.token === token) req.token += 1
      controller.abort()
      if (req.controller === controller) req.controller = null
    }
  }, [open, mock, readsPaused, usageCostDisabled, apiTurnLimit, retry, scopeKey])

  useEffect(() => {
    if (open && !inline) closeButton.current?.focus()
  }, [open, inline])

  const close = () => {
    setOpen(false)
    const active = document.activeElement
    if (!active || active === document.body || panelRef.current?.contains(active)) trigger.current?.focus()
  }

  useEscapeOwner('cost-panel', open && !inline && !mock, close, { layer: 'menu', scope: panelRef })

  const activeSessionId = sessionId ?? storeSnapshot.activeSessionId
  const sessionTurns = useMemo(
    () => (Array.isArray(turns) ? turns : storeSnapshot.turns),
    [turns, storeSnapshot.turns],
  )
  const serverRecentTurns = useMemo(
    () => (Array.isArray(usageCost?.recent_turns) ? usageCost.recent_turns : []),
    [usageCost],
  )

  const merged = useMemo(
    () => mergeAndBoundTurns({
      sessionTurns,
      recentTurns: serverRecentTurns,
      activeSessionId,
      maxRows: MAX_TURN_ROWS,
    }),
    [sessionTurns, serverRecentTurns, activeSessionId],
  )

  const sessionTotals = useMemo(
    () => summarizeSessionTotals(merged.allRows, { activeSessionId }),
    [merged.allRows, activeSessionId],
  )

  const monthTotals = useMemo(
    () => summarizeMonthTotals({
      costSummary: usageCost,
      costData: period === currentMonth ? data : null,
    }),
    [usageCost, data, period, currentMonth],
  )

  const clampedVisible = Math.min(visibleCount, MAX_TURN_ROWS)
  const visibleRows = merged.rows.slice(0, clampedVisible)
  const serverHasMore = !mock && !readsPaused && !usageCostDisabled
    && serverRecentTurns.length >= apiTurnLimit
    && apiTurnLimit < USAGE_COST_API_MAX_LIMIT
  const canLoadMore = visibleRows.length < MAX_TURN_ROWS && (
    merged.rows.length > visibleRows.length
    || serverHasMore
    || Boolean(hasMore && typeof onLoadMore === 'function')
  )

  const handleLoadMore = () => {
    const nextVisible = Math.min(MAX_TURN_ROWS, visibleCount + DEFAULT_PAGE_SIZE)
    setVisibleCount(nextVisible)
    if (serverHasMore && merged.rows.length < nextVisible) {
      setApiTurnLimit((current) => Math.min(USAGE_COST_API_MAX_LIMIT, Math.max(current + DEFAULT_PAGE_SIZE, nextVisible)))
    }
    if (hasMore && typeof onLoadMore === 'function' && merged.rows.length < nextVisible) {
      onLoadMore()
    }
  }

  if (mock && !inline) return null

  const host = !inline && open ? trigger.current?.closest('.app') : null
  const resources = data?.resources || []
  const own = data?.own_use

  const panel = open && (
    <section
      ref={panelRef}
      className={inline ? 'cost-panel usage-panel-inline' : 'cost-panel'}
      aria-label="What Leaf costs to operate"
      data-testid="usage-panel"
      style={{ fontSize: 'var(--leaf-size-caption)' }}
    >
      {!inline && (
        <button type="button" ref={closeButton} className="chip-neutral cost-close" onClick={close}>
          Close cost panel
        </button>
      )}
      <h2>{TITLE}</h2>
      <p>{COPY}</p>
      {readsPaused ? <p role="status">Sign in to view your costs and cost history.</p> : (
        <>
          <div role="group" aria-label="Cost view">
            <button type="button" className="chip-neutral" aria-pressed={view === 'monthly'} onClick={() => setView('monthly')}>Monthly</button>
            <button type="button" className="chip-neutral" aria-pressed={view === 'history'} onClick={() => setView('history')}>History</button>
          </div>
          {view === 'history' ? (
            <HistoryView
              data={history}
              loading={historyLoading}
              from={historyFrom}
              to={historyTo}
              currentMonth={currentMonth}
              onFrom={(value) => {
                if (/^\d{4}-(0[1-9]|1[0-2])$/.test(value) && value >= shiftMonth(historyTo, -23) && value <= historyTo) {
                  setHistoryFrom(value)
                }
              }}
              onTo={(value) => {
                if (/^\d{4}-(0[1-9]|1[0-2])$/.test(value) && value >= historyFrom && value <= shiftMonth(historyFrom, 23) && value <= currentMonth) {
                  setHistoryTo(value)
                }
              }}
              onRetry={() => setHistoryRetry((value) => value + 1)}
              onCancel={close}
            />
          ) : (
            <>
              <TotalsSummary
                sessionTotals={sessionTotals}
                monthTotals={monthTotals}
                usageCostLoading={usageCostLoading}
                costLoading={loading}
              />

              <RecentTurnsSection
                visibleRows={visibleRows}
                totalLoaded={merged.rows.length}
                capped={merged.capped}
                loading={usageCostLoading}
                canLoadMore={canLoadMore}
                loadingMore={Boolean(loadingMore || (usageCostLoading && merged.rows.length <= visibleRows.length))}
                onLoadMore={handleLoadMore}
              />

              <label>Month <MonthInput value={period} max={currentMonth} onCommit={setPeriod} onCancel={close} /></label>
              {loading ? <p role="status">Loading costs...</p> : !data ? (
                <>
                  <p role="status">Costs are unavailable for this month.</p>
                  <button type="button" className="chip-neutral" onClick={() => setRetry((value) => value + 1)}>Retry costs</button>
                </>
              ) : (
                <>
                  <h3>Your use</h3>
                  {[['llm', 'LLM'], ['cad', 'CAD'], ['marathon', 'Marathon']].map(([key, label]) => own?.[key]?.coverage !== 'complete' && (
                    <p key={key}>{label} use coverage: {own?.[key]?.coverage === 'partial' ? 'partial. Some use may be missing.' : 'unknown. Complete use could not be determined.'}</p>
                  ))}
                  <dl className="cost-use">
                    <dt>LLM turns</dt><dd>{quantityText(own?.llm?.turns)}</dd>
                    <dt>Tokens</dt>
                    <dd>
                      Input: {quantityText(own?.llm?.tokens?.input)} · Output: {quantityText(own?.llm?.tokens?.output)} · Cache read: {quantityText(own?.llm?.tokens?.cache_read)} · Cache write: {quantityText(own?.llm?.tokens?.cache_write)}
                    </dd>
                    <dt>LLM API-equivalent value</dt>
                    <dd>
                      {moneyDecimal(own?.llm?.usd_est)} <span>{own?.llm?.payer === 'tenant_plan' ? 'Covered by your Claude plan' : own?.llm?.payer === 'tenant_api_key' ? 'Paid through your own API key' : 'Payer may vary or is unknown'}</span>
                      {Object.entries(own?.llm?.by_payer || {}).map(([payer, bucket]) => (
                        <div key={payer}>
                          {payerLabels[payer] || payerLabels.unknown}: {quantityText(bucket?.turns)} {bucket?.turns === 1 ? 'turn' : 'turns'} · {moneyDecimal(bucket?.usd_est)} API-equivalent value
                        </div>
                      ))}
                    </dd>
                    <dt>CAD processing time and runs</dt><dd>{quantityText(own?.cad?.engine_seconds)} seconds · {quantityText(own?.cad?.runs)} runs</dd>
                    <dt>Marathon runs</dt><dd>{quantityText(own?.marathon?.runs)} <small>not added to totals</small></dd>
                    <dt>Storage</dt><dd>Unavailable. Direct storage use is not published.</dd>
                  </dl>
                  <h3>Leaf Automation's costs and your share</h3>
                  {data.stale && <p role="status">Cost publication is stale. Recent use may be missing.</p>}
                  {!data.publication_id ? (
                    <p>{data.degraded_mode ? 'Cost data for this month is unreadable. Publication details are unavailable.' : 'The publication for this month has not been made yet.'}</p>
                  ) : (
                    <>
                      <div className="cost-table-scroll" role="region" aria-label="Resource costs" tabIndex={0}>
                        <table>
                          <caption>Monthly resource use and costs (USD)</caption>
                          <thead>
                            <tr>
                              {['Resource', 'Total used', 'Gross cost', 'Credits', 'Your share', 'Your implied amount', "Leaf Automation's own share", 'Other customers combined'].map((heading) => (
                                <th key={heading} scope="col">{heading}</th>
                              ))}
                            </tr>
                          </thead>
                          <tbody>
                            {resources.map((row) => (
                              <tr key={row.resource_id}>
                                <th scope="row">
                                  {row.display_name}
                                  <small>{displayLabel(statusLabels, row.status, 'Status unknown')} · {coverageLabel(row.coverage)}</small>
                                  {row.status === 'ESTIMATED' && <small>{row.unit === 'usd-by-environment' ? 'Split by environment tag and activity' : 'Estimated share, not metered'}</small>}
                                </th>
                                <td>
                                  {row.physical_usage ? (
                                    <>
                                      <div>{quantityText(row.physical_usage.quantity)} {unitLabel(row.physical_usage.unit)}</div>
                                      <small>Physical use coverage: {coverageLabel(row.physical_usage.coverage)}</small>
                                      <small>Allocation basis: {quantityText(row.total_usage)} {unitLabel(row.unit)}</small>
                                    </>
                                  ) : (
                                    <>{quantityText(row.total_usage)} {unitLabel(row.unit)}</>
                                  )}
                                </td>
                                <td>{moneyDecimal(row.gross_cost_usd)}</td>
                                <td>{moneyDecimal(row.credits_usd)}<small>covered by credits</small></td>
                                <td>{shareDecimal(row.your_share)}</td>
                                <td>{moneyDecimal(row.your_implied_cost_usd)}</td>
                                <td>{dimensions.map(([key, label]) => <div key={key}>{label}: {shareDecimal(row.leaf_share?.[key])}</div>)}</td>
                                <td>{shareDecimal(row.other_customers_share)}</td>
                              </tr>
                            ))}
                          </tbody>
                          <tfoot>
                            <tr>
                              <th scope="row">Totals</th>
                              <td>Not applicable</td>
                              <td>{moneyDecimal(data.totals?.gross_cost_usd)}</td>
                              <td>{moneyDecimal(data.totals?.credits_usd)}</td>
                              <td>Not applicable</td>
                              <td>{moneyDecimal(data.your_total_implied_cost_usd)}</td>
                              <td>Not applicable</td>
                              <td>Not applicable</td>
                            </tr>
                          </tfoot>
                        </table>
                      </div>
                      <p className="cost-footnote">
                        Missing sources: {data.missing_sources?.length ? `${data.missing_sources.length} unavailable` : 'None reported'}. Published: {publicationDate(data.published_at)}.
                      </p>
                    </>
                  )}
                </>
              )}
            </>
          )}
        </>
      )}
    </section>
  )

  if (inline) return panel

  return (
    <div className="cost-transparency">
      <button
        type="button"
        className="chip-neutral"
        ref={trigger}
        aria-label="What Leaf costs to operate"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        {TITLE}
      </button>
      {host ? createPortal(panel, host) : panel}
    </div>
  )
}
