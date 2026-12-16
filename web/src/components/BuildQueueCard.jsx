// THE BUILD QUEUE CARD (standardization slice 11a). Renders ONE build record
// (web/src/lib/buildQueue.js) as a ledger row, whatever lane ran it. JobRail
// hosts it on the right spine with status, cost, timing and verification.
// The host can supply a measured queue wait from the job summary.
//
// The card never decides a state. It reads `record.state`, `record.status`
// and `record.terminal` as facts the mapper established, and it renders an
// action button ONLY for a verb the record declares AND the host handed a
// handler for: a declared verb with no handler renders nothing, so a host
// that has no cancel route cannot show a cancel button that does nothing.
import './rails.css'
import { formatCostUsd, isTerminalBuild } from '../lib/buildQueue.js'
import { format, formatParts } from '../lib/messages.js'
import { fmtWhen } from '../lib/railTime.js'

/** Dot grammar (contract .dot classes): pulse only on live work, hollow =
 *  not in play, square = advisory/degraded, red = failed. JobRail's dotFor,
 *  spelled on the record's coarse state and tint. */
export function dotClassFor(record) {
  switch (record.state) {
    // A fleet task collapsed to the coarse 'running' state so it stays open
    // work (waiting_human / blocked / stalled), but it is not LIVE work: the
    // amber tint already says so, so it gets the same advisory square 'done'
    // and 'failed' use for a warn tint, never the live pulse.
    case 'running': return record.status.tint === 'warn' ? 'dot square' : 'dot live pulse'
    case 'queued': return 'dot hollow'
    case 'verifying': return 'dot live'
    case 'failed': return record.status.tint === 'warn' ? 'dot square' : 'dot red'
    case 'done': return record.status.tint === 'warn' ? 'dot square' : 'dot'
    default: return 'dot hollow'
  }
}

export function elapsedText(ms) {
  return ms != null ? `${(ms / 1000).toFixed(1)}s` : null
}

const LANE_KEY = Object.freeze({
  broker: 'buildQueue.laneBroker',
  fold: 'buildQueue.laneFold',
  fleet: 'buildQueue.laneFleet',
})
const ACTION_KEY = Object.freeze({
  cancel: 'buildQueue.actionCancel',
  retry: 'buildQueue.actionRetry',
  promote: 'buildQueue.actionPromote',
})

function Stage({ on, name, yes, no, glyph }) {
  return (
    <span
      className={`bq-mark ${name}${on ? ' on' : ''}`}
      role="img"
      aria-label={on ? yes : no}
      title={on ? yes : no}
    >
      {glyph}
    </span>
  )
}

export default function BuildQueueCard({ record, current = false, onSelect, actions = null, queueWaitMs = null }) {
  if (!record) return null
  const terminal = isTerminalBuild(record)
  const when = fmtWhen(record.started)
  const elapsed = elapsedText(record.elapsed_ms)

  // Quiet muted detail after the tinted status word (one line, ellipsized).
  let detail = record.status.detail
  if (current) {
    detail = detail
      ? format('buildQueue.thisSessionDetail', { detail })
      : format('buildQueue.thisSession')
  }

  // Right column: running = elapsed (indeterminate work is pulse dot + verb +
  // elapsed, never a fake progress bar); terminal = clock-only inside the day
  // group, absolute revealed on hover (TM1).
  const tail = record.state === 'running' ? elapsed : ((when && when.clock) || elapsed)

  const wired = actions
    ? record.actions.filter((verb) => typeof actions[verb] === 'function')
    : []
  // A broker row already carries its cost in the detail (JobRail's "$0.0123"
  // after "complete"); the other lanes report spend on the meta line. Fold's
  // figure is a MEASURED spend (spent_usd); fleet's is an opaque pass-through
  // that may be either, so only fold gets the "spent" word: the two must
  // not read identically when one is a fact and the other is not.
  const cost = record.lane !== 'broker' && record.cost_usd != null ? formatCostUsd(record.cost_usd) : null
  const costText = cost && record.lane === 'fold' ? format('buildQueue.spentCost', { cost }) : cost
  // The fold mapper adds one synthesized receipt (kind 'verification', ref
  // `${id}#verified_at`) so the wire's verified-needs-a-receipt rule holds;
  // it is a fact about this record, not an external artifact, so it is
  // counted separately from the "N receipts" a person can actually open.
  const visibleReceipts = record.receipts.filter((r) => r.ref !== `${record.id}#verified_at`)
  const hasMeta = !!record.requested_by || visibleReceipts.length > 0
    || !!record.estimate_ms || !!cost || queueWaitMs != null
  const rowClass = ['rail-row', 'build-queue-card', current ? 'current' : ''].filter(Boolean).join(' ')

  const inner = (
    <>
      <span className={dotClassFor(record)} />
      <span className="rail-ev">
        <b className="rail-tool" title={record.title || undefined}><bdi>{record.title}</bdi></b>
        <span className={`rail-word ${record.status.tint}`}>{record.status.word}</span>
        {detail && <span className="rail-detail">{format('buildQueue.detailPrefix', { detail })}</span>}
      </span>
      {tail && <span className="rail-when" title={when ? when.abs : undefined}>{tail}</span>}
      {terminal && (
        // No aria-label here: an element's aria-label REPLACES its subtree in
        // the accessible-name computation, so a labelled wrapper around the
        // two role="img" Stage marks would erase both their labels from the
        // enclosing button's name (an a11y regression on the exact rows that
        // carry the verified/promoted marks). The marks stand on their own.
        <span className="bq-stages">
          <Stage
            on={record.terminal.verified}
            name="verified"
            glyph="✓"
            yes={format('buildQueue.verifiedYes')}
            no={format('buildQueue.verifiedNo')}
          />
          <Stage
            on={record.terminal.promoted}
            name="promoted"
            glyph="↑"
            yes={format('buildQueue.promotedYes')}
            no={format('buildQueue.promotedNo')}
          />
        </span>
      )}
    </>
  )

  const row = terminal && onSelect
    ? <button type="button" className={rowClass} onClick={() => onSelect(record)}>{inner}</button>
    : <div className={rowClass}>{inner}</div>

  return (
    <div
      className="bq-card"
      data-testid="build-queue-card"
      data-job-id={record.id}
      data-lane={record.lane}
      data-state={record.state}
      data-verified={record.terminal.verified ? '1' : '0'}
      data-promoted={record.terminal.promoted ? '1' : '0'}
    >
      {row}
      {hasMeta && (
        <div className="bq-meta">
          {queueWaitMs != null && <span>{format('buildQueue.queueWait', { elapsed: elapsedText(queueWaitMs) })}</span>}
          <span className="bq-lane">{LANE_KEY[record.lane] ? format(LANE_KEY[record.lane]) : undefined}</span>
          {record.requested_by && (
            <span className="bq-requested" title={format('buildQueue.requestedByTitle')}>
              {formatParts('buildQueue.requestedBy', {
                requester: <b key="requester" title={record.requested_by}><bdi>{record.requested_by}</bdi></b>,
              })}
            </span>
          )}
          {record.estimate_ms != null && <span className="bq-estimate">{format('buildQueue.estimate', { elapsed: elapsedText(record.estimate_ms) })}</span>}
          {costText && <span className="rail-cost">{costText}</span>}
          {visibleReceipts.length > 0 && (
            <span className="bq-receipts" title={visibleReceipts.map((r) => `${r.kind}: ${r.ref}`).join('\n')}>
              {format(visibleReceipts.length === 1 ? 'buildQueue.receiptSingular' : 'buildQueue.receiptPlural', { count: visibleReceipts.length })}
            </span>
          )}
        </div>
      )}
      {wired.length > 0 && (
        <div className="bq-actions">
          {wired.map((verb) => (
            <button
              key={verb}
              type="button"
              className="chip-act"
              data-action={verb}
              onClick={() => actions[verb](record)}
            >
              {ACTION_KEY[verb] ? format(ACTION_KEY[verb]) : verb}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
