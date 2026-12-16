'use client';

import { useEffect, useState } from 'react';
import { TICKET_SUBMITTED_EVENT } from './myTickets.js';

/** One in-chat action: a button and an optional italic helper with one linked word. */
export function ChatAction({ offer, turn }) {
  const { action, kind } = offer;
  const [done, setDone] = useState(false);
  // Excerpt preview: open after the first click, the user drops excerpts, then opens the draft.
  const [previewing, setPreviewing] = useState(false);
  const [omit, setOmit] = useState(new Set());

  useEffect(() => {
    if (!action.doneLabel) return;
    const onSubmitted = (event) => {
      const detail = event.detail;
      if (detail?.source === turn.turnId) setDone(true);
    };
    window.addEventListener(TICKET_SUBMITTED_EVENT, onSubmitted);
    return () => window.removeEventListener(TICKET_SUBMITTED_EVENT, onSubmitted);
  }, [action.doneLabel, turn.turnId]);

  const helper = action.helper;
  const excerpts = previewing && action.excerpts ? action.excerpts(turn) : [];
  const kept = excerpts.filter((excerpt) => !omit.has(excerpt.id));
  const start = () => {
    if (action.excerpts && action.excerpts(turn).length > 0) {
      setOmit(new Set());
      setPreviewing(true);
      return;
    }
    action.run(turn, { kind });
  };
  const openDraft = () => {
    setPreviewing(false);
    action.run(turn, { kind, omit });
  };
  return (
    <div className="ticket-chat-action" data-chat-action={action.id}>
      {done ? (
        <span className="ticket-chat-done" role="status">{action.doneLabel}</span>
      ) : previewing ? (
        <div className="ticket-chat-preview" data-testid="chat-action-preview">
          {kept.length === 0 ? <p className="ticket-chat-helper">No excerpts. You can describe the issue in the draft.</p> : null}
          {kept.map((excerpt) => (
            <div key={excerpt.id} className="ticket-chat-excerpt">
              <span className="ticket-chat-excerptText"><b>{excerpt.label}:</b> {excerpt.text}</span>
              <button type="button" className="ticket-chat-link"
                aria-label={`Remove ${excerpt.label.toLowerCase()}`}
                onClick={() => setOmit((prev) => new Set([...prev, excerpt.id]))}>Remove</button>
            </div>
          ))}
          <div className="ticket-chat-previewActions">
            <button type="button" className="ticket-chat-button" onClick={openDraft}>Open draft</button>
            <button type="button" className="ticket-chat-link" onClick={() => setPreviewing(false)}>Cancel</button>
          </div>
        </div>
      ) : (
        <button type="button" className="ticket-chat-button" onClick={start}>
          {action.label}
        </button>
      )}
      {helper && (
        <p className="ticket-chat-helper">
          {helper.before}
          <button type="button" className="ticket-chat-link" onClick={helper.onLink}>{helper.link}</button>
          {helper.after}
        </p>
      )}
    </div>
  );
}

export function ChatActions({ offers, turn }) {
  if (!offers.length) return null;
  return (
    <div className="ticket-chat-list" data-testid="chat-actions">
      {offers.map((offer) => <ChatAction key={offer.action.id} offer={offer} turn={turn} />)}
    </div>
  );
}
