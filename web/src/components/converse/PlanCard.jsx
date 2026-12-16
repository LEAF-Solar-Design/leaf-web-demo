import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { classifyAgentError, resolveApproval } from '../../converse.js'
import { humanizeError } from '../../errorHumanize.js'
import { modChord } from '../../lib/keys.js'
import useEscapeOwner from '../../lib/useEscapeOwner.js'
import { track } from '../../telemetry.js'
import { useCardShortcut } from './cardShortcuts.js'
import './inlineAuthoring.css'

// Shown in place of the decision buttons while a recorded decision's confirm
// message waits for the session's active turn to end (409 turn_in_progress).
export const WAITING_FOR_TURN = 'Waiting for the current reply to finish...'

// A confirm refused with 409 turn_in_progress is sent at most this many times
// in total (the click plus automatic retries), then the card offers Resume.
export const MAX_CONFIRM_SENDS = 3

export const capabilityLabel = (value) => value === 'drawing.write' ? 'Changes your drawing'
  : value === 'drawing.read' ? 'Reads your drawing' : value

function Items({ title, items, ordered, note }) {
  const List = ordered ? 'ol' : 'ul'
  return <div><h5>{title}</h5>{note && <p>{note}</p>}{items?.length
    ? <List>{items.map((item, i) => <li key={i}>{item}</li>)}</List> : <p>None</p>}</div>
}

function decisionErrorText(e) {
  const detail = humanizeError(e?.body?.error?.message || e)
  if (!detail) return 'Could not complete the plan decision. Try again.'
  return detail
}

// confirmGate (ConversePanel's, shared with its decision rows): claim/release
// is the one in-flight guard per confirmation id, countSend the per-id confirm
// send count, mark/waitForTurn park a confirm refused with 409
// turn_in_progress until the active turn ends (resolves false when it never
// may retry). Without a gate a busy refusal falls back to Resume at once.
export default function PlanCard({ sessionId, proposal, replacedBy, expiresAt, resolved, pending, disabled, onResumed, confirmGate, buildFailure = '' }) {
  const { confirmation_id: id, revision, plan } = proposal
  const [editing, setEditing] = useState(false)
  const [feedback, setFeedback] = useState('')
  const [busy, setBusy] = useState(false)
  // Which decision this card's own in-flight request carries; read only while busy.
  const [busyApproved, setBusyApproved] = useState(true)
  const busyRef = useRef(false)
  const [continuing, setContinuing] = useState(false)
  // A recorded decision's confirm parked on 409 turn_in_progress.
  const [waiting, setWaiting] = useState(false)
  const [recorded, setRecorded] = useState(null)
  const [done, setDone] = useState(null)
  const [expired, setExpired] = useState(false)
  const [staleResume, setStaleResume] = useState(false)
  const [error, setError] = useState('')
  const [lastDecision, setLastDecision] = useState(null)
  const lastDeadline = useRef(NaN)
  const suppliedDeadline = typeof expiresAt === 'number'
    ? (expiresAt < 1e12 ? expiresAt * 1000 : expiresAt) : Date.parse(expiresAt)
  if (Number.isFinite(suppliedDeadline)) lastDeadline.current = suppliedDeadline
  const deadline = lastDeadline.current
  useEffect(() => {
    if (!Number.isFinite(deadline)) return
    const remaining = deadline - Date.now()
    if (remaining <= 0) { setExpired(true); return }
    setExpired(false)
    const timer = setTimeout(() => setExpired(true), remaining)
    return () => clearTimeout(timer)
  }, [deadline])
  const live = !replacedBy && !expired
  const currentPlan = useRef({ live, deadline })
  // An in-flight decision must check the latest committed plan before posting.
  useLayoutEffect(() => {
    currentPlan.current = { live, deadline }
    return () => { currentPlan.current = null }
  }, [live, deadline])
  const isCurrent = () => currentPlan.current?.live && !(Date.now() >= currentPlan.current.deadline)
  const resume = recorded || (pending?.resume_required ? { approved: pending.approved } : null)
  const decision = done ?? (!resume ? resolved?.approved : null)
  const expiredReason = 'Expired, ask to re-propose'
  const busyReason = 'Please wait for the current action to finish.'
  // While this card's own request runs, show progress, never a Resume button.
  const inFlightText = busyApproved ? 'Approving and starting the build...' : 'Saving your answer...'
  const state = replacedBy ? `Replaced by revision ${replacedBy}` : decision != null
    ? (decision ? 'Approved' : 'Denied') : expired ? expiredReason : null
  const decide = async (approved, note) => {
    const blocked = state || (Date.now() >= deadline ? expiredReason : '') ||
      (busyRef.current || disabled ? busyReason : '')
    if (blocked) {
      setError(blocked)
      return
    }
    // One decision per confirmation at a time, shared with the panel's rows.
    if (confirmGate && !confirmGate.claim(id)) {
      setError(busyReason)
      return
    }
    busyRef.current = true
    setBusyApproved(approved)
    setBusy(true)
    setError('')
    // A busy refusal can only come from the confirm once the decision is recorded.
    let decisionRecorded = !!resume
    // Posts one confirm attempt. A 409 turn_in_progress after the decision is
    // recorded parks it until the active turn ends and sends it again, at most
    // MAX_CONFIRM_SENDS sends in total, then rethrows so the card offers Resume.
    const sendConfirm = async (attempt) => {
      for (;;) {
        const mark = confirmGate?.mark()
        try {
          return await attempt()
        } catch (e) {
          if (!confirmGate || !decisionRecorded || classifyAgentError(e) !== 'busy') throw e
          if (confirmGate.countSend(id) >= MAX_CONFIRM_SENDS) throw e
          setWaiting(true)
          const retry = await confirmGate.waitForTurn(mark)
          setWaiting(false)
          // A wait that may not retry leaves the recorded decision on Resume.
          if (!retry || !isCurrent()) return { held: true, recorded: true, parked: true }
          attempt = () => resolveApproval(id, sessionId, approved, true, { feedback: note, isCurrent })
        }
      }
    }
    try {
      let result = await sendConfirm(() => resolveApproval(id, sessionId, approved, !!resume, {
        feedback: note,
        onRecorded: () => {
          decisionRecorded = true
          setRecorded({ approved, feedback: note })
        },
        isCurrent,
      }))
      if (result.held && !result.parked && !resume) {
        decisionRecorded = true
        setRecorded({ approved, feedback: note })
        setError('')
        setContinuing(true)
        result = await sendConfirm(() => resolveApproval(id, sessionId, approved, true, { feedback: note, isCurrent }))
      }
      if (result.held) {
        setError('The saved decision could not continue. Try resuming it.')
        return
      }
      setDone(approved)
      if (currentPlan.current?.live && result.turn_id) onResumed?.(result.turn_id, approved)
      if (approved) track('plan.approved', { revision })
      else track(result.planRevised ? 'plan.revised' : 'plan.cancelled')
    } catch (e) {
      if (e.status === 410) setExpired(true)
      else {
        if (decisionRecorded && (classifyAgentError(e) === 'approval_stale' || e.body?.approval_recovered === false)) {
          setStaleResume(true)
        }
        setLastDecision(e.secretRefused ? null : { approved, feedback: note })
        setError(e.secretRefused ? e.message : decisionErrorText(e))
      }
    } finally {
      confirmGate?.release(id)
      busyRef.current = false
      setBusy(false)
      setContinuing(false)
      setWaiting(false)
    }
  }
  const cardRef = useRef(null)
  const approvePendingRef = useRef(false)
  const wasBusyRef = useRef(false)
  useEffect(() => {
    if ((wasBusyRef.current || error) && !busy && !busyRef.current && !state && !resume) {
      approvePendingRef.current = false
    }
    wasBusyRef.current = busy
  }, [busy, error, state, resume])
  const isPendingPlan = !state && !resume
  const decideRef = useRef(decide)
  decideRef.current = decide
  const isShortcutTarget = useCardShortcut('plan', isPendingPlan, cardRef, () => {
    if (editing) return false
    if (busyRef.current || approvePendingRef.current || disabled || state || resume || continuing) {
      return true
    }
    if (Date.now() >= deadline) return false
    approvePendingRef.current = true
    void decideRef.current(true)
    if (!busyRef.current) approvePendingRef.current = false
    return true
  })
  const showShortcutHint = isShortcutTarget && !editing && !busy && !disabled && !continuing
  useEscapeOwner(`plan-feedback-${id}`, !state && !resume && editing, () => setEditing(false), {
    layer: 'edit',
    scope: cardRef,
  })
  return <section ref={cardRef} className="inline-authoring" aria-label="Build plan" data-converse-role="plan">
    <header className="inline-card-header"><small>Plan · Revision {revision}</small><h4>{plan.title}</h4>
      <div className="inline-meta">
        <span>{plan.target === 'archicad' ? 'Runs inside Archicad'
          : plan.target === 'revit' ? 'Runs inside Revit'
            : plan.target === 'branch' ? 'Runs inside AutoCAD' : 'Runs in Studio'}</span>
        <span>{plan.change_kind === 'revise' ? `Revise ${plan.target_tool_name}` : `New tool ${plan.tool_name}`}</span>
      </div>
    </header>
    <p>{plan.summary}</p>
    {plan.target === 'archicad' && <p>Studio stages the package for the Archicad runner.</p>}
    {plan.target === 'revit' && <p>Studio stages a Revit package to download from the build card; it is not published.</p>}
    <Items title="Behavior" items={plan.behavior} ordered />
    <div><h5>Inputs</h5>{plan.inputs?.length ? <div className="inline-table-wrap"><table aria-label="Inputs">
      <thead><tr>{['Name', 'Type', 'Default', 'Description'].map((name) => <th key={name}>{name}</th>)}</tr></thead>
      <tbody>{plan.inputs.map((input) => input.type === 'pick'
        ? <tr key={input.name}><td>{input.name}</td><td colSpan={2}>{`Pick in drawing: ${input.prompt}`}</td><td>{input.description}</td></tr>
        : <tr key={input.name}><td>{input.name}</td><td>{input.type}</td>
          <td>{String(input.default ?? 'none')}</td><td>{input.description}</td></tr>)}</tbody></table></div> : <p>None</p>}</div>
    <div><h5>Output</h5><p>{plan.output}</p></div>
    <Items title="Capabilities" items={plan.capabilities?.map(capabilityLabel)} />
    <div><h5>Undo</h5><p>{plan.undo || 'None specified'}</p></div>
    <Items title="Assumptions" items={plan.assumptions} />
    <Items title={plan.target === 'branch' ? 'What to check after you run it' : 'Acceptance checks'} items={plan.acceptance}
      note={plan.target === 'branch' ? 'Studio compiles this tool but does not run it. Its first run is in AutoCAD, on your drawing.' : undefined} />
    {Object.keys(plan.answers || {}).length > 0 && <Items title="Your answers" items={Object.values(plan.answers).map(answer =>
      answer.other ?? answer.labels?.join(', '))} />}
    {state ? <p className="inline-status" role="status">{state}</p> : continuing && !waiting
      ? <p className="inline-status" role="status">{resume.approved ? 'Approval saved. Continuing...' : 'Denial saved. Continuing...'}</p> : resume && busy
      ? null : resume && staleResume
      ? <p className="inline-status" role="status">This approval can no longer be resumed. Ask to re-propose the plan.</p> : resume
      ? <div className="inline-actions"><button type="button" className="chip-act" disabled={busy || disabled}
        onClick={() => decide(resume.approved, resume.feedback)}>Resume {resume.approved ? 'approval' : 'denial'}</button></div>
      : <div className="inline-actions">
        <button type="button" className="chip-neutral" disabled={busy || disabled} onClick={() => decide(false)}>Cancel</button>
        <button type="button" className="chip-neutral" disabled={busy || disabled} aria-expanded={editing}
          onClick={() => setEditing(!editing)}>Keep planning</button>
        <button type="button" className="chip-act" disabled={busy || disabled}
          aria-keyshortcuts={showShortcutHint ? 'Control+Enter Meta+Enter' : undefined}
          onClick={() => decide(true)}>
          Approve and build{showShortcutHint && <> <kbd className="inline-kbd inline-kbd-on-act" aria-hidden="true">{modChord('Enter')}</kbd></>}
        </button>
        {showShortcutHint && <p className="inline-shortcut-hint" data-testid="plan-shortcut-hint">
          <kbd className="inline-kbd">{modChord('Enter')}</kbd> approves. <kbd className="inline-kbd">Esc</kbd> leaves pending.
        </p>}
        {editing && <div className="inline-comment"><label>What should change?
          <textarea maxLength={1000} value={feedback} disabled={busy || disabled} onChange={(e) => setFeedback(e.target.value)} /></label>
          <div className="inline-actions">
            <button type="button" className="chip-act" disabled={!feedback.trim() || busy || disabled}
              onClick={() => decide(false, feedback.trim())}>Send feedback</button>
          </div>
        </div>}
      </div>}
    {state && decision === true && buildFailure && <p className="inline-alert" role="alert">{buildFailure}</p>}
    {!state && (!continuing || waiting) && !error && (busy || disabled) && <p className="inline-status" role="status">
      {waiting ? WAITING_FOR_TURN : busy ? inFlightText : busyReason}</p>}
    {error && !state && (
      <p className="inline-alert" role="alert">
        {error}
        {lastDecision && !busy && !disabled && !expired && !staleResume && (
          <>
            {' '}
            <button type="button" className="chip-act" onClick={() => decide(lastDecision.approved, lastDecision.feedback)}>
              Retry
            </button>
          </>
        )}
      </p>
    )}
  </section>
}
