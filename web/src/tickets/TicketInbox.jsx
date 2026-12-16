import { useCallback, useEffect, useRef, useState } from 'react'
import { announceTicketSubmitted, MY_TICKETS_EVENT, TICKET_DRAFT_EVENT, requestTickets, supportEmail } from './myTickets.js'

const labels = {
  open: 'Awaiting review',
  working: 'In progress',
  submitted: 'Fix submitted',
  ready: 'Ready to test',
  closed: 'Confirmed fixed',
  goal: 'Awaiting review',
  planned: 'Accepted for planning',
  deferred: 'Set aside',
};

function announceStatusChanges(seen, list, notify) {
  if (!seen || !notify) return;
  for (const ticket of list) {
    const before = seen.get(ticket.id);
    if (before === undefined || before === ticket.status) continue;
    notify({
      text: `Ticket #${ticket.id.slice(0, 8)}: ${labels[ticket.status] ?? ticket.status}`,
      tone: ticket.status === 'ready' ? 'success' : 'info',
    });
  }
}

function isGoal(ticket) {
  return ['goal', 'planned', 'deferred'].includes(ticket.status);
}

export function TicketInbox({ notify }) {
  const dialog = useRef(null);
  const draftSource = useRef(undefined);
  const [draft, setDraft] = useState(null);
  const requestId = useRef('');
  const [tickets, setTickets] = useState([]);
  const [comments, setComments] = useState({});
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [loadFailed, setLoadFailed] = useState(false);
  // 401, 403 or 404 from the ticket service: background polling stops until the user acts.
  const [denied, setDenied] = useState(null);
  const deniedRef = useRef(false);
  const [loaded, setLoaded] = useState(false);
  const sequence = useRef(0);
  // Last statuses seen this session; null until the first load so opening Studio never toasts.
  const seenStatus = useRef(null);

  const refresh = useCallback(async () => {
    const read = ++sequence.current;
    try {
      const list = await requestTickets();
      if (read !== sequence.current) return;
      if (!Array.isArray(list)) throw new Error('Invalid ticket list');
      announceStatusChanges(seenStatus.current, list, notify);
      seenStatus.current = new Map(list.map((ticket) => [ticket.id, ticket.status]));
      setTickets(list);
      setLoadFailed(false);
      deniedRef.current = false;
      setDenied(null);
      setLoaded(true);
    } catch (error) {
      if (read !== sequence.current) return;
      if ([401, 403, 404].includes(error?.status)) {
        setTickets([]);
        deniedRef.current = true;
        setDenied(error.status);
      }
      setLoadFailed(true);
      setLoaded(true);
    }
  }, [notify]);

  useEffect(() => {
    const check = () => {
      // A rejected sign-in will not fix itself; never retry it in the background.
      if (!document.hidden && !deniedRef.current) void refresh();
    };
    check();
    const timer = window.setInterval(check, 120000);
    document.addEventListener('visibilitychange', check);
    return () => {
      ++sequence.current;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', check);
    };
  }, [refresh]);

  // Shared entry points (chat actions, header) open this dialog by event.
  const openRef = useRef(() => {});
  useEffect(() => {
    const onOpen = () => openRef.current(null);
    const onDraft = (event) => {
      const detail = event.detail;
      if (typeof detail?.report === 'string') openRef.current(detail.report.slice(0, 2000), detail.source);
    };
    window.addEventListener(MY_TICKETS_EVENT, onOpen);
    window.addEventListener(TICKET_DRAFT_EVENT, onDraft);
    return () => {
      window.removeEventListener(MY_TICKETS_EVENT, onOpen);
      window.removeEventListener(TICKET_DRAFT_EVENT, onDraft);
    };
  }, []);

  function open(report, source) {
    draftSource.current = report === null ? undefined : source;
    setDraft(report);
    setNotice('');
    requestId.current = '';
    dialog.current?.showModal();
    void refresh();
  }

  useEffect(() => { openRef.current = open; });

  async function save(ticket, worked = false) {
    if (busy || denied || (!ticket && !draft?.trim())) return;
    setBusy(true);
    setNotice('');
    try {
      // A retry after a lost response must not create a second ticket.
      if (!ticket && !requestId.current) requestId.current = crypto.randomUUID();
      const saved = ticket
        ? await requestTickets({ version: ticket.version, worked, comment: (comments[ticket.id] ?? '').trim() }, ticket.id)
        : await requestTickets({ request_id: requestId.current, report: draft.trim() });
      if (!saved?.id || !Object.hasOwn(labels, saved.status)) throw new Error('Invalid ticket response');
      ++sequence.current;
      seenStatus.current?.set(saved.id, saved.status);
      setLoaded(true);
      setTickets((prev) => [saved, ...prev.filter((item) => item.id !== saved.id)]);
      if (ticket) {
        setComments((prev) => ({ ...prev, [ticket.id]: '' }));
        setNotice(worked ? 'Thanks for confirming the fix.' : 'Ticket reopened for another review.');
      } else {
        setDraft(null);
        announceTicketSubmitted({ source: draftSource.current, ticketId: saved.id, goal: isGoal(saved) });
        draftSource.current = undefined;
        setNotice(isGoal(saved)
          ? 'Saved as a long-term goal for review. Delivery is not guaranteed.'
          : 'Report submitted. Check My tickets here for updates.');
      }
    } catch (error) {
      if ([401, 403, 404].includes(error?.status)) {
        ++sequence.current;
        setTickets([]);
        deniedRef.current = true;
        setDenied(error.status);
        setLoadFailed(true);
      } else if (error?.status === 409) {
        setNotice('This ticket changed. Check its latest status before trying again.');
        void refresh();
      } else if (error?.status === 422) {
        setNotice('Describe the action you took in Studio, what you expected and what actually happened.');
      } else if (error?.status === 429) {
        setNotice('Too many requests. Try again in an hour.');
      } else if (error?.status === 503) {
        setNotice('Ticket service unavailable. Please try again later.');
      } else {
        setNotice('Could not save. Please try again.');
      }
    } finally {
      setBusy(false);
    }
  }

  const ready = tickets.filter((ticket) => ticket.status === 'ready');
  const ordered = [...ready, ...tickets.filter((ticket) => !isGoal(ticket) && ticket.status !== 'ready')];
  const goals = tickets.filter(isGoal);
  return (
    <>
      <style>{ticketStyles}</style>
      <dialog ref={dialog} onKeyDown={(event) => event.stopPropagation()} className="ticket-inbox" aria-label="My tickets" onCancel={event => { if (busy) event.preventDefault() }} onClose={() => setDraft(null)}>
        <div className="ticket-row">
          <h2>My tickets</h2>
          <div className="ticket-actions">
            {draft === null && !denied && (
              <button type="button" className="ticket-primary" onClick={() => { draftSource.current = undefined; requestId.current = ''; setNotice(''); setDraft(''); }}>New report</button>
            )}
            <button type="button" className="ticket-secondary" disabled={busy} onClick={() => dialog.current?.close()}>
              Close <kbd className="ticket-kc">Esc</kbd>
            </button>
          </div>
        </div>
        {draft !== null && (
          <form onSubmit={(event) => { event.preventDefault(); void save(); }}>
            <label>
              What went wrong or what would you like Studio to do?
              <textarea rows={5} maxLength={2000} disabled={busy} value={draft}
                onChange={(event) => { requestId.current = ''; setDraft(event.target.value); }} />
            </label>
            <p>Only this report goes to support under your account. Remove sensitive details before submitting.</p>
            <div className="ticket-row">
              {!denied && <button type="submit" className="ticket-primary" disabled={busy || !draft.trim()}>Submit report</button>}
              <button type="button" className="ticket-secondary" disabled={busy} onClick={() => setDraft(null)}>Cancel</button>
            </div>
          </form>
        )}
        <div role="status">{notice}</div>
        {denied ? (
          <div className="ticket-denied" role="alert">
            <p>Tickets are unavailable for this session. You can send your report by email.</p>
            <a href={supportEmail(draft || '')}>Email hello@leafautomation.ai</a>
          </div>
        ) : loadFailed ? (
          <p role="alert">Could not load tickets. <button type="button" onClick={refresh}>Retry</button></p>
        ) : !loaded ? (
          <p role="status">Loading tickets...</p>
        ) : !tickets.length && draft === null ? (
          <p>No reports yet.</p>
        ) : null}
        {ordered.length > 0 && <h3>Bug reports</h3>}
        {ordered.map((ticket) => (
          <article key={ticket.id} className="ticket-entry">
            <div className="ticket-row">
              <strong>{labels[ticket.status]}</strong>
              <small>#{ticket.id.slice(0, 8)} · {new Date(ticket.updated_at * 1000).toLocaleDateString()}</small>
            </div>
            <p>{ticket.report}</p>
            {ticket.comment && <p>Your feedback: {ticket.comment}</p>}
            {ticket.status === 'ready' && (
              <>
                <strong className="ticket-highlight">How to test the fix</strong>
                <p>{ticket.instructions}</p>
                <label>
                  Did this solve your problem? Add a note if useful.
                  <textarea rows={2} maxLength={1000} disabled={busy} value={comments[ticket.id] ?? ''}
                    onChange={(event) => setComments({ ...comments, [ticket.id]: event.target.value })} />
                </label>
                <div className="ticket-row">
                  <button type="button" className="ticket-primary" disabled={busy} onClick={() => void save(ticket, true)}>Yes, close ticket</button>
                  <button type="button" className="ticket-secondary" disabled={busy} onClick={() => void save(ticket, false)}>No, reopen ticket</button>
                </div>
              </>
            )}
          </article>
        ))}
        {goals.length > 0 && (
          <section aria-label="Long-term goals">
            <h3>Long-term goals</h3>
            <p>Studio reviews these requests separately. There is no promised release date.</p>
            {goals.map((goal) => (
              <article key={goal.id} className="ticket-entry">
                <div className="ticket-row">
                  <strong>{labels[goal.status]}</strong>
                  <small>#{goal.id.slice(0, 8)} · {new Date(goal.updated_at * 1000).toLocaleDateString()}</small>
                </div>
                <p>{goal.report}</p>
              </article>
            ))}
          </section>
        )}
      </dialog>
    </>
  );
}

const ticketStyles = `
html[data-studio-concept="c"] :is(.ticket-inbox, .ticket-chat-list) { color: var(--foreground); font: 14px/1.45 var(--font-label); overflow-wrap: anywhere; }
html[data-studio-concept="c"] .ticket-inbox { width: min(92vw, 490px); max-height: 80vh; margin: auto; padding: 18px; background: var(--card); border: 1px solid var(--border); border-radius: 10px; }
html[data-studio-concept="c"] .ticket-inbox::backdrop { background: color-mix(in srgb, var(--leaf-canvas) 60%, transparent); }
html[data-studio-concept="c"] .ticket-inbox h2 { font: 600 20px var(--font-sans); margin: 0; }
html[data-studio-concept="c"] .ticket-inbox p { white-space: pre-wrap; margin: 8px 0 12px; }
html[data-studio-concept="c"] .ticket-inbox :is(form, article) { padding-top: 14px; margin-top: 14px; border-top: 1px solid var(--border); }
html[data-studio-concept="c"] .ticket-inbox textarea { display: block; resize: vertical; box-sizing: border-box; margin: 6px 0 10px; width: 100%; padding: 8px; background: var(--background); color: inherit; font: inherit; border: 1px solid var(--border); border-radius: 6px; }
html[data-studio-concept="c"] .ticket-inbox :is(small, form p, kbd) { color: var(--muted); font-size: 12px; }
html[data-studio-concept="c"] .ticket-inbox :is(a, .ticket-highlight) { color: var(--primary); }
html[data-studio-concept="c"] :is(.ticket-actions, .ticket-row, .ticket-chat-previewActions) { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
html[data-studio-concept="c"] .ticket-row { justify-content: space-between; }
html[data-studio-concept="c"] :is(.ticket-inbox button, .ticket-chat-button) { padding: 5px 10px; min-height: var(--hit); font: 500 12px var(--font-label); color: var(--foreground); background: var(--bar-chip); border: 1px solid var(--border); border-radius: 6px; cursor: pointer; }
html[data-studio-concept="c"] .ticket-inbox button.ticket-primary { background: var(--primary); color: var(--on-primary); }
html[data-studio-concept="c"] :is(.ticket-inbox button, .ticket-chat-button):hover { border-color: var(--primary); }
html[data-studio-concept="c"] .ticket-inbox button:disabled { opacity: .6; cursor: default; }
html[data-studio-concept="c"] .ticket-chat-list { max-width: 92%; font-size: 12px; }
html[data-studio-concept="c"] .ticket-chat-helper { color: var(--muted); font-style: italic; margin: 4px 0; }
html[data-studio-concept="c"] .ticket-chat-link { padding: 0; font: inherit; color: inherit; text-decoration: underline; background: none; border: 0; cursor: pointer; }
html[data-studio-concept="c"] .ticket-chat-preview { padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; }
html[data-studio-concept="c"] .ticket-chat-excerpt { display: flex; align-items: flex-start; gap: 8px; margin-bottom: 6px; }
html[data-studio-concept="c"] .ticket-chat-excerptText { flex: 1; min-width: 0; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
`
