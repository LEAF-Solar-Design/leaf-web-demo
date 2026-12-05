import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { resolveApproval } from '../../converse.js'
import { track } from '../../telemetry.js'
import './inlineAuthoring.css'

export const capabilityLabel = (value) => value === 'drawing.write' ? 'Changes your drawing'
  : value === 'drawing.read' ? 'Reads your drawing' : value

function Items({ title, items, ordered, note }) {
  const List = ordered ? 'ol' : 'ul'
  return <div><h5>{title}</h5>{note && <p>{note}</p>}{items?.length
    ? <List>{items.map((item, i) => <li key={i}>{item}</li>)}</List> : <p>None</p>}</div>
}

// The server's refusal reason (bounded to 200 chars, whitespace collapsed) and
// HTTP status, rendered as plain text; a failure with no status stays generic.
const REASON_MAX = 200
function decisionErrorText(e) {
  if (typeof e?.status !== 'number') return 'Could not complete the plan decision. Try again.'
  const raw = e.body?.error?.message
  let reason = typeof raw === 'string' ? raw.trim().replace(/\s+/g, ' ') : ''
  if (reason.length > REASON_MAX) reason = reason.slice(0, REASON_MAX) + '...'
  return reason
    ? `Could not complete the plan decision: ${reason} (HTTP ${e.status}).`
    : `Could not complete the plan decision (HTTP ${e.status}). Try again.`
}

export default function PlanCard({ sessionId, proposal, replacedBy, expiresAt, resolved, pending, disabled, onResumed }) {
  const { confirmation_id: id, revision, plan } = proposal
  const [editing, setEditing] = useState(false)
  const [feedback, setFeedback] = useState('')
  const [busy, setBusy] = useState(false)
  // Which decision this card's own in-flight request carries; read only while busy.
  const [busyApproved, setBusyApproved] = useState(true)
  const busyRef = useRef(false)
  const [continuing, setContinuing] = useState(false)
  const [recorded, setRecorded] = useState(null)
  const [done, setDone] = useState(null)
  const [expired, setExpired] = useState(false)
  const [error, setError] = useState('')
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
    busyRef.current = true
    setBusyApproved(approved)
    setBusy(true)
    setError('')
    try {
      let result = await resolveApproval(id, sessionId, approved, !!resume, {
        feedback: note,
        onRecorded: () => setRecorded({ approved, feedback: note }),
        isCurrent,
      })
      if (result.held && !resume) {
        setRecorded({ approved, feedback: note })
        setError('')
        setContinuing(true)
        result = await resolveApproval(id, sessionId, approved, true, { feedback: note, isCurrent })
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
      else setError(e.secretRefused ? e.message : decisionErrorText(e))
    } finally {
      busyRef.current = false
      setBusy(false)
      setContinuing(false)
    }
  }
  return <section className="inline-authoring" aria-label="Build plan" data-converse-role="plan">
    <header><small>Plan · Revision {revision}</small><h4>{plan.title}</h4>
      <p>{plan.target === 'branch' ? 'Runs inside AutoCAD' : 'Runs in Studio'}</p>
      <p>{plan.change_kind === 'revise' ? `Revise ${plan.target_tool_name}` : `New tool ${plan.tool_name}`}</p>
    </header>
    <p>{plan.summary}</p>
    <Items title="Behavior" items={plan.behavior} ordered />
    <div><h5>Inputs</h5>{plan.inputs?.length ? <table aria-label="Inputs">
      <thead><tr>{['Name', 'Type', 'Default', 'Description'].map((name) => <th key={name}>{name}</th>)}</tr></thead>
      <tbody>{plan.inputs.map((input) => input.type === 'pick'
        ? <tr key={input.name}><td>{input.name}</td><td colSpan={2}>{`Pick in drawing: ${input.prompt}`}</td><td>{input.description}</td></tr>
        : <tr key={input.name}><td>{input.name}</td><td>{input.type}</td>
          <td>{String(input.default ?? 'none')}</td><td>{input.description}</td></tr>)}</tbody></table> : <p>None</p>}</div>
    <div><h5>Output</h5><p>{plan.output}</p></div>
    <Items title="Capabilities" items={plan.capabilities?.map(capabilityLabel)} />
    <div><h5>Undo</h5><p>{plan.undo || 'None specified'}</p></div>
    <Items title="Assumptions" items={plan.assumptions} />
    <Items title={plan.target === 'branch' ? 'What to check after you run it' : 'Acceptance checks'} items={plan.acceptance}
      note={plan.target === 'branch' ? 'Studio compiles this tool but does not run it. Its first run is in AutoCAD, on your drawing.' : undefined} />
    {Object.keys(plan.answers || {}).length > 0 && <Items title="Your answers" items={Object.values(plan.answers).map(answer =>
      answer.other ?? answer.labels?.join(', '))} />}
    {state ? <p role="status">{state}</p> : continuing
      ? <p role="status">{resume.approved ? 'Approval saved. Continuing...' : 'Denial saved. Continuing...'}</p> : resume && busy
      ? null : resume
      ? <button type="button" className="chip-act" disabled={busy || disabled}
        onClick={() => decide(resume.approved, resume.feedback)}>Resume {resume.approved ? 'approval' : 'denial'}</button>
      : <div className="inline-actions">
        <button type="button" className="chip-act" disabled={busy || disabled} onClick={() => decide(true)}>Approve and build</button>
        <button type="button" className="chip-neutral" disabled={busy || disabled} aria-expanded={editing}
          onClick={() => setEditing(!editing)}>Keep planning</button>
        <button type="button" className="chip-neutral" disabled={busy || disabled} onClick={() => decide(false)}>Cancel</button>
        {editing && <div className="inline-comment"><label>What should change?
          <textarea maxLength={1000} value={feedback} disabled={busy || disabled} onChange={(e) => setFeedback(e.target.value)} /></label>
          <button type="button" className="chip-act" disabled={!feedback.trim() || busy || disabled}
            onClick={() => decide(false, feedback.trim())}>Send feedback</button>
        </div>}
      </div>}
    {!state && !continuing && !error && (busy || disabled) && <p role="status">{busy ? inFlightText : busyReason}</p>}
    {error && !state && <p role="alert">{error}</p>}
  </section>
}
