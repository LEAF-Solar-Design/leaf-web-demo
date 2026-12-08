// JobInbox (standardization slice 13a): the right rail column's "what you
// missed" card. Reads the ONE notification bus (lib/notifications.js)
// directly — no props threaded from either scene — so mounting it needs
// nothing beyond the SurfaceFrame.Inbox slot (site/SurfaceFrame.jsx) both
// scenes already call beside SurfaceFrame.JobRail (the console's `.rail-stack`
// column in App.jsx, the stage's `.rail-col` wrapper in ToolCast.jsx).
//
// Row grammar borrows JobRail's own ledger classes (.rail-row, .rail-ledger,
// .rail-note, TM1's fmtWhen — imported, not re-typed) since a notice and a
// job row already read the same way: a dot, a line of text, a time. The one
// thing a notice row adds is retry, and the one thing it can take away is
// itself — both are plain native <button>s, so keyboard (Tab + Enter/Space),
// mouse and touch all work without any bespoke key handling.
import { useState } from 'react'
import './rails.css'

import { fmtWhen } from './JobRail.jsx'
import { useNotices } from '../lib/notifications.js'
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

export default function JobInbox({ bus, hideWhenEmpty = false } = {}) {
  const notices = useNotices(bus)
  const [expanded, setExpanded] = useState(true)
  // Dismiss only hides a notice from THIS view — the bus is the kept history
  // (lib/notifications.js's ring), never mutated here, so a later mount (or
  // the other scene, over the same singleton bus) still sees the full ring.
  const [dismissedIds, setDismissedIds] = useState(() => new Set())
  const visible = notices.filter((n) => !dismissedIds.has(n.id))
  const dismiss = (id) => setDismissedIds((prev) => new Set(prev).add(id))
  // hideWhenEmpty (the authoring demo profile): no heading for zero notices.
  if (hideWhenEmpty && visible.length === 0) return null

  return (
    <aside className="job-inbox">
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
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? '»' : '«'}
        </button>
      </h2>
      {expanded && (
        visible.length === 0 ? (
          <div className="rail-note">
            No notices yet. Run results and alerts appear here.
          </div>
        ) : (
          <div className="rail-ledger">
            {visible.map((n) => <InboxRow key={n.id} notice={n} onDismiss={dismiss} />)}
          </div>
        )
      )}
    </aside>
  )
}
