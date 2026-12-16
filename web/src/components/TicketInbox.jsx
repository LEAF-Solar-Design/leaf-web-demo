import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { createStudioTicket, listStudioTickets, submitStudioTicketFeedback } from '../api.js'
import { classifyFeedbackIntent } from '../lib/feedbackIntent.js'
import { isSecretRefused } from '../lib/secretGuardTransport.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { ChatAction } from './ChatAction.jsx'
import './TicketInbox.css'

export { ChatAction }

export const TICKET_LABELS = Object.freeze({
  open: 'Awaiting review',
  working: 'In progress',
  submitted: 'Fix submitted',
  ready: 'Ready to test',
  closed: 'Confirmed fixed',
  goal: 'Awaiting review',
  planned: 'Accepted for planning',
  deferred: 'Set aside',
})

const GOAL_STATUSES = new Set(['goal', 'planned', 'deferred'])
const POLL_INTERVAL_MS = 120000

function isGoal(ticket) {
  return GOAL_STATUSES.has(ticket.status)
}

function generateRequestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID()
  const bytes = new Uint8Array(16)
  if (globalThis.crypto?.getRandomValues) {
    globalThis.crypto.getRandomValues(bytes)
  } else {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256)
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

// Single active opener registered by the mounted, enabled TicketInbox so any
// help, settings, or shell entry point can open My tickets or a blank report
// without threading shell state through top-bar or profile menu files.
let activeOpener = null

export function openTicketInbox(report = null) {
  if (typeof activeOpener !== 'function') return false
  activeOpener(report)
  return true
}

export function openReportProblem() {
  return openTicketInbox('')
}

function showDialogElement(dialog) {
  if (!dialog || dialog.open) return
  if (typeof dialog.showModal === 'function') dialog.showModal()
  else dialog.setAttribute('open', '')
}

function closeDialogElement(dialog) {
  if (!dialog) return
  if (dialog.open) {
    if (typeof dialog.close === 'function') dialog.close()
    else dialog.removeAttribute('open')
  }
}

export const TicketInbox = forwardRef(function TicketInbox(
  { enabled = false, showBar = false, onReadyCountChange = null },
  ref,
) {
  const dialogRef = useRef(null)
  const openerRef = useRef(null)
  const requestIdRef = useRef('')
  const sequenceRef = useRef(0)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [cue, setCue] = useState(null)
  const [draft, setDraft] = useState(null)
  const [tickets, setTickets] = useState([])
  const [comments, setComments] = useState({})
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [loadFailed, setLoadFailed] = useState(false)

  const refresh = useCallback(async () => {
    if (!enabled) return
    const read = ++sequenceRef.current
    try {
      const list = await listStudioTickets()
      if (read !== sequenceRef.current) return
      setTickets(list)
      setLoadFailed(false)
    } catch (error) {
      if (read !== sequenceRef.current) return
      if (error && (error.status === 401 || error.status === 403)) setTickets([])
      setLoadFailed(true)
    }
  }, [enabled])

  const close = useCallback(() => {
    closeDialogElement(dialogRef.current)
    setDialogOpen(false)
    setDraft(null)
    const target = openerRef.current
    openerRef.current = null
    if (target?.isConnected && typeof target.focus === 'function') target.focus()
  }, [])

  const open = useCallback((report = null) => {
    if (!enabled) return
    openerRef.current = document.activeElement
    setDraft(typeof report === 'string' ? report.slice(0, 2000) : null)
    setCue(null)
    setNotice('')
    requestIdRef.current = ''
    setDialogOpen(true)
    showDialogElement(dialogRef.current)
    void refresh()
  }, [enabled, refresh])

  const consider = useCallback((input) => {
    if (!enabled) return
    setCue(classifyFeedbackIntent(input))
  }, [enabled])

  useImperativeHandle(ref, () => ({
    open,
    openInbox: () => open(null),
    openBlank: () => open(''),
    close,
    consider,
    refresh,
  }), [open, close, consider, refresh])

  useEffect(() => {
    if (!enabled) {
      ++sequenceRef.current
      setTickets([])
      setCue(null)
      setDraft(null)
      setNotice('')
      setLoadFailed(false)
      setDialogOpen(false)
      closeDialogElement(dialogRef.current)
      return undefined
    }
    const opener = (report = null) => open(report)
    activeOpener = opener
    return () => {
      if (activeOpener === opener) activeOpener = null
    }
  }, [enabled, open])

  useEffect(() => {
    if (!enabled) return undefined
    const check = () => {
      if (typeof document === 'undefined' || !document.hidden) void refresh()
    }
    check()
    const timer = window.setInterval(check, POLL_INTERVAL_MS)
    document.addEventListener('visibilitychange', check)
    return () => {
      ++sequenceRef.current
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', check)
    }
  }, [enabled, refresh])

  const ready = tickets.filter((ticket) => ticket.status === 'ready')

  useEffect(() => {
    onReadyCountChange?.(enabled ? ready.length : 0)
  }, [enabled, ready.length, onReadyCountChange])

  useEscapeOwner('tickets', enabled && dialogOpen, close, { layer: 'sheet', scope: dialogRef })

  if (!enabled) return null

  async function save(ticket = null, worked = false) {
    if (busy) return
    setBusy(true)
    setNotice('')
    try {
      // A retry after a lost response must not create a second ticket.
      if (!ticket && !requestIdRef.current) requestIdRef.current = generateRequestId()
      const saved = ticket
        ? await submitStudioTicketFeedback(ticket.id, {
            version: ticket.version,
            worked,
            comment: (comments[ticket.id] ?? '').trim(),
          })
        : await createStudioTicket({
            requestId: requestIdRef.current,
            report: draft ?? '',
          })
      if (!saved?.id || !Object.hasOwn(TICKET_LABELS, saved.status)) {
        throw new Error('Invalid ticket response')
      }
      ++sequenceRef.current
      setTickets((prev) => [saved, ...prev.filter((item) => item.id !== saved.id)])
      if (ticket) {
        setComments((prev) => ({ ...prev, [ticket.id]: '' }))
        setNotice(worked ? 'Thanks for confirming the fix.' : 'Ticket reopened for another review.')
      } else {
        requestIdRef.current = ''
        setDraft(null)
        setNotice(
          isGoal(saved)
            ? 'Saved as a long-term goal for review. Delivery is not guaranteed.'
            : 'Report submitted. Check My tickets here for updates.',
        )
      }
    } catch (error) {
      if (isSecretRefused(error)) {
        setNotice('Remove API keys, tokens, or credentials before submitting a support report.')
      } else if (error?.drawingContentRefused) {
        setNotice('Remove drawing contents before submitting a support report.')
      } else if (error?.status === 409) {
        setNotice('This ticket changed. Check its latest status before trying again.')
        void refresh()
      } else if (error?.status === 422) {
        setNotice('Describe the action you took in Leaf Automation Studio, what you expected, and what actually happened.')
      } else if (error?.status === 429) {
        setNotice('Too many requests. Try again in an hour.')
      } else if (error?.status === 503) {
        setNotice('Ticket service unavailable. Please try again later.')
      } else {
        setNotice('Could not save. Please try again.')
      }
    } finally {
      setBusy(false)
    }
  }

  const ordered = [...ready, ...tickets.filter((ticket) => !isGoal(ticket) && ticket.status !== 'ready')]
  const goals = tickets.filter(isGoal)

  return (
    <>
      {showBar && (
        <div className="ticket-inbox-bar" data-testid="ticket-inbox-bar">
          {cue ? (
            <>
              <span role="status">{cue.bug ? 'Report a possible bug?' : 'Suggest a Studio feature?'}</span>
              <div className="ticket-inbox-actions">
                <button type="button" className="chip-act" onClick={() => open(cue.message)}>
                  Review report
                </button>
                <button type="button" className="chip-neutral" onClick={() => setCue(null)}>
                  Dismiss
                </button>
              </div>
            </>
          ) : (
            <button type="button" className="chip-neutral" onClick={() => open('')}>
              Report a problem
            </button>
          )}
          <button type="button" className="chip-neutral" onClick={() => open(null)}>
            My tickets
            <span role="status" className="ticket-inbox-highlight">
              {ready.length > 0 ? ` · ${ready.length} ready to test` : ''}
            </span>
          </button>
        </div>
      )}
      <dialog
        ref={dialogRef}
        className="ticket-inbox-dialog"
        aria-label="My tickets"
        data-testid="ticket-inbox-dialog"
        onKeyDown={(event) => event.stopPropagation()}
        onCancel={(event) => {
          event.preventDefault()
          close()
        }}
        onClose={() => {
          setDialogOpen(false)
          setDraft(null)
        }}
      >
        <div className="ticket-inbox-row">
          <h2>My tickets</h2>
          <div className="ticket-inbox-actions">
            {draft === null && (
              <button
                type="button"
                className="chip-act"
                data-testid="ticket-report-problem"
                onClick={() => {
                  setDraft('')
                  setNotice('')
                  requestIdRef.current = ''
                }}
              >
                Report a problem
              </button>
            )}
            <button type="button" className="chip-neutral" onClick={close}>
              Close
            </button>
          </div>
        </div>

        {draft !== null && (
          <form
            data-testid="ticket-report-form"
            onSubmit={(event) => {
              event.preventDefault()
              void save()
            }}
          >
            <label>
              What went wrong or what would you like Leaf Automation Studio to do?
              <textarea
                rows={5}
                maxLength={2000}
                disabled={busy}
                value={draft}
                onChange={(event) => {
                  requestIdRef.current = ''
                  setDraft(event.target.value)
                }}
              />
            </label>
            <p className="ticket-inbox-hint">
              Only this report goes to Leaf Automation support under your account. Remove sensitive details, API keys, and drawing contents before submitting.
            </p>
            <div className="ticket-inbox-row">
              <button type="submit" className="chip-act" disabled={busy || !draft.trim()}>
                Submit report
              </button>
              <button
                type="button"
                className="chip-neutral"
                disabled={busy}
                onClick={() => {
                  setDraft(null)
                  requestIdRef.current = ''
                }}
              >
                Cancel
              </button>
            </div>
          </form>
        )}

        <div role="status" className="ticket-inbox-notice">{notice}</div>

        {loadFailed ? (
          <p>
            Could not load tickets.{' '}
            <button type="button" className="chip-neutral" onClick={() => void refresh()}>
              Retry
            </button>
          </p>
        ) : !tickets.length && draft === null ? (
          <p>No reports yet.</p>
        ) : null}

        {ordered.length > 0 && <h3>Bug reports</h3>}
        {ordered.map((ticket) => (
          <article key={ticket.id} className="ticket-inbox-card">
            <div className="ticket-inbox-row">
              <strong>{TICKET_LABELS[ticket.status]}</strong>
              <small>
                #{ticket.id.slice(0, 8)} · {new Date(ticket.updated_at * 1000).toLocaleDateString()}
              </small>
            </div>
            <p>{ticket.report}</p>
            {ticket.comment && <p>Your feedback: {ticket.comment}</p>}
            {ticket.status === 'ready' && (
              <>
                <strong className="ticket-inbox-highlight">How to test the fix</strong>
                <p>{ticket.instructions}</p>
                <label>
                  Did this solve your problem? Add a note if useful.
                  <textarea
                    rows={2}
                    maxLength={1000}
                    disabled={busy}
                    value={comments[ticket.id] ?? ''}
                    onChange={(event) => setComments((prev) => ({ ...prev, [ticket.id]: event.target.value }))}
                  />
                </label>
                <div className="ticket-inbox-row">
                  <button type="button" className="chip-act" disabled={busy} onClick={() => void save(ticket, true)}>
                    Yes, close ticket
                  </button>
                  <button type="button" className="chip-neutral" disabled={busy} onClick={() => void save(ticket, false)}>
                    No, reopen ticket
                  </button>
                </div>
              </>
            )}
          </article>
        ))}

        {goals.length > 0 && (
          <section aria-label="Long-term goals">
            <h3>Long-term goals</h3>
            <p>Leaf Automation Studio reviews these requests separately. There is no promised release date.</p>
            {goals.map((goal) => (
              <article key={goal.id} className="ticket-inbox-card">
                <div className="ticket-inbox-row">
                  <strong>{TICKET_LABELS[goal.status]}</strong>
                  <small>
                    #{goal.id.slice(0, 8)} · {new Date(goal.updated_at * 1000).toLocaleDateString()}
                  </small>
                </div>
                <p>{goal.report}</p>
              </article>
            ))}
          </section>
        )}
      </dialog>
    </>
  )
})

export default TicketInbox
