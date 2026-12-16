// NOT-02 ongoing-condition banner for Full Studio.
//
// Renders all active ongoing conditions from lib/conditions.js in one
// normal-flow banner at the top of the work area. Highest priority shows
// first; two or more active conditions collapse to one line with a count
// ("Offline and 2 more"), expandable to the full priority-ordered list.
//
// Accessibility and keyboard contract:
// - Exactly ONE permanently-mounted polite live region announces condition
//   changes.
// - Ongoing conditions clear themselves when the condition ends and Escape
//   never dismisses them. Conditions that declare dismissible: true render a
//   Dismiss button that invokes their onDismiss handler.
import { useEffect, useId, useState } from 'react'
import { conditionRegistry, useConditions } from '../lib/conditions.js'
import LiveRegion, { HIDE_WITH_STYLE } from './LiveRegion.jsx'

export function collapsedLead(text) {
  const trimmed = String(text || '').trim()
  const sentenceEnd = trimmed.search(/\.\s/)
  const first = sentenceEnd > 0 ? trimmed.slice(0, sentenceEnd) : trimmed
  return first.replace(/\.+$/, '')
}

export function conditionSummary(conditions) {
  if (!Array.isArray(conditions) || conditions.length === 0) return ''
  const top = conditions[0]
  if (conditions.length === 1) return top.text
  return `${collapsedLead(top.text)} and ${conditions.length - 1} more`
}

const DOT_STYLE = Object.freeze({
  width: 6,
  height: 6,
  borderRadius: '1.5px',
  background: 'var(--status-warning)',
  flex: '0 0 auto',
})

export default function ConditionBanner({ registry = conditionRegistry }) {
  const conditions = useConditions(registry)
  const [expanded, setExpanded] = useState(false)
  const listId = useId()

  const count = conditions.length
  const top = count > 0 ? conditions[0] : null
  const multi = count > 1
  const isExpanded = multi && expanded
  const summary = conditionSummary(conditions)

  useEffect(() => {
    if (!multi && expanded) setExpanded(false)
  }, [multi, expanded])

  const handleDismiss = (item) => {
    if (!item?.dismissible) return
    registry.clear(item.id)
    if (typeof item.onDismiss === 'function') item.onDismiss()
  }

  return (
    <>
      <LiveRegion
        role="status"
        live="polite"
        atomic={true}
        visuallyHidden={HIDE_WITH_STYLE}
        data-testid="condition-banner-live"
      >
        {summary}
      </LiveRegion>
      {top && (
        <div
          className="condition-banner"
          data-testid="condition-banner"
          data-count={count}
          data-top-condition={top.id}
          role="region"
          aria-label="Ongoing conditions"
          style={{
            flex: '0 0 auto',
            minWidth: 0,
            boxSizing: 'border-box',
            margin: 0,
            padding: '8px 16px',
            borderBottom: '1px solid var(--border)',
            background: 'color-mix(in oklab, var(--status-warning) 7%, var(--sheet))',
            color: 'var(--muted)',
            fontSize: '12.5px',
            transition: 'none',
            transform: 'none',
            filter: 'none',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0 }}>
            <span className="dot square" aria-hidden="true" style={DOT_STYLE} />
            <span
              className="condition-banner-summary"
              style={{ flex: '1 1 auto', minWidth: 0, color: 'var(--foreground)' }}
            >
              {summary}
            </span>
            {!isExpanded && top.action && (
              <button type="button" className="chip-act" onClick={top.action.onClick}>
                {top.action.label}
              </button>
            )}
            {!isExpanded && top.dismissible && (
              <button
                type="button"
                className="chip-neutral"
                onClick={() => handleDismiss(top)}
              >
                Dismiss
              </button>
            )}
            {multi && (
              <button
                type="button"
                className="chip-neutral"
                aria-expanded={isExpanded}
                aria-controls={listId}
                onClick={() => setExpanded((open) => !open)}
              >
                {isExpanded ? 'Hide' : 'Show all'}
              </button>
            )}
          </div>
          {isExpanded && (
            <ul
              id={listId}
              className="condition-banner-list"
              data-testid="condition-banner-list"
              style={{
                listStyle: 'none',
                margin: '6px 0 0',
                padding: '6px 0 0',
                borderTop: '1px solid var(--border)',
                display: 'flex',
                flexDirection: 'column',
                gap: 6,
                maxHeight: '40vh',
                overflowY: 'auto',
                boxSizing: 'border-box',
              }}
            >
              {conditions.map((item) => (
                <li
                  key={item.id}
                  data-condition-id={item.id}
                  style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0, flex: '0 0 auto' }}
                >
                  <span className="dot square" aria-hidden="true" style={DOT_STYLE} />
                  <span style={{ flex: '1 1 auto', minWidth: 0 }}>{item.text}</span>
                  {item.action && (
                    <button type="button" className="chip-act" onClick={item.action.onClick}>
                      {item.action.label}
                    </button>
                  )}
                  {item.dismissible && (
                    <button
                      type="button"
                      className="chip-neutral"
                      onClick={() => handleDismiss(item)}
                    >
                      Dismiss
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </>
  )
}
