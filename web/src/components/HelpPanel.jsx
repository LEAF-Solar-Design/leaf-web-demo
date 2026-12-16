import React, { useEffect, useRef } from 'react'
import EscCap from './EscCap.jsx'
import SetupChecklist from './SetupChecklist.jsx'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { FEATURE_ANNOUNCEMENTS, listHelpFeatureEntries } from '../lib/featureAnnouncements.js'
import './studioHelp.css'

// HLP-04 & HLP-05: Full Studio Help panel combining the live setup checklist
// and the "What's new" Help entries for announced features.
export default function HelpPanel({
  open = false,
  onClose,
  focusedFeatureId = null,
  features = FEATURE_ANNOUNCEMENTS,
  checklistProps = {},
  onOpenShortcuts,
}) {
  const panelRef = useRef(null)

  useEscapeOwner('studio-help', open, onClose, { layer: 'drawer', scope: panelRef })

  useEffect(() => {
    if (!open || !focusedFeatureId || !panelRef.current) return
    const item = panelRef.current.querySelector(`[data-feature-id="${CSS.escape ? CSS.escape(focusedFeatureId) : focusedFeatureId}"]`)
    item?.scrollIntoView?.({ block: 'nearest' })
  }, [open, focusedFeatureId])

  if (!open) return null

  const entries = listHelpFeatureEntries(features)

  return (
    <aside
      id="studio-help-panel"
      ref={panelRef}
      className="studio-help-panel"
      role="dialog"
      aria-modal="false"
      aria-labelledby="studio-help-title"
      data-testid="studio-help-panel"
    >
      <header className="studio-help-head">
        <h2 id="studio-help-title" className="studio-help-title">Help</h2>
        <EscCap type="button" onClick={onClose} label="Close help" />
      </header>

      <SetupChecklist {...checklistProps} />

      <section
        className="studio-help-section"
        aria-label="What's new"
        data-testid="help-whats-new"
      >
        <div className="studio-help-section-head">
          <h3 className="studio-help-heading">What&apos;s new</h3>
        </div>
        {entries.length === 0 ? (
          <p className="studio-help-empty">No recent updates yet.</p>
        ) : (
          <ul className="studio-help-features">
            {entries.map((entry) => (
              <li
                key={entry.id}
                className={`studio-help-feature${focusedFeatureId === entry.id ? ' is-focused' : ''}`}
                data-testid="help-feature-entry"
                data-feature-id={entry.id}
                data-focused={focusedFeatureId === entry.id ? 'true' : undefined}
              >
                <div className="studio-help-feature-title">{entry.title}</div>
                <p className="studio-help-feature-summary">{entry.summary}</p>
              </li>
            ))}
          </ul>
        )}
      </section>

      {typeof onOpenShortcuts === 'function' && (
        <footer className="studio-help-foot">
          <button
            type="button"
            className="chip-neutral"
            onClick={() => {
              onClose?.()
              onOpenShortcuts()
            }}
          >
            Keyboard shortcuts
          </button>
        </footer>
      )}
    </aside>
  )
}
