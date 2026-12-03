import { useEffect, useId, useRef, useState } from 'react'
import { useSubmission, Feedback } from './ProjectSolveReview.jsx'
import { deriveProjectSolarGraphFormState } from './solarProjectGraphFormModel.js'
import { PROJECT_SOLAR_WORKSPACE_LABELS } from './ProjectSolarReadPanel.jsx'

const current = (guard) => { try { return guard?.() === true } catch { return false } }
const code = (value) => typeof value === 'string' && /^[A-Za-z][A-Za-z0-9_]{0,127}$/.test(value) ? value : null

function hasSavedCoverage(frame) {
  const { committed_panel_count: committed, remaining_panel_count: remaining } = frame
  return Number.isSafeInteger(committed) && committed >= 0 &&
    Number.isSafeInteger(remaining) && remaining >= 0 &&
    committed <= frame.panel_count && remaining === frame.panel_count - committed
}

const solveHistoryLabels = new Map([
  ['queued', 'Queued'],
  ['running', 'Running'],
  ['failed', 'Failed'],
  ['cancelled', 'Cancelled'],
  ['succeeded', 'Proposal finished'],
])

function latestSolveLabel(history, available) {
  if (!available) return 'Unavailable'
  const label = solveHistoryLabels.get(history?.status)
  if (!label) return 'No matching solve'
  return label
}

const recommendationReasons = [
  'Review the finished proposal.',
  'Check why the last solve failed.',
  'Continue the partly covered group.',
  'Start the group with no saved strings.',
]

function recommendGroups(frames) {
  const recommendations = []
  for (const frame of frames) {
    if (!hasSavedCoverage(frame) || frame.remaining_panel_count === 0) continue
    const status = frame.latest_solve?.status
    if (status === 'queued' || status === 'running') continue
    let priority = frame.committed_panel_count > 0 ? 2 : 3
    if (status === 'succeeded') priority = 0
    if (status === 'failed') priority = 1
    recommendations.push({ frame, priority })
  }
  return recommendations.sort((left, right) =>
    left.priority - right.priority || right.frame.remaining_panel_count - left.frame.remaining_panel_count)
}

export function ProjectSolarPreparedSolveForm(props) {
  const { projectClient, solarBinding, authorityKey, isCurrent, onClose, draft, onDraftChange, onOpenCurrentDrawingVersion } = props
  const [connection, setConnection] = useState(draft?.params?.grant_ref ?? '')
  const [frame, setFrame] = useState(draft?.context?.frame_ref ?? '')
  const [phase, setPhase] = useState(draft?.context?.phase ?? 'initial')
  const [loaded, setLoaded] = useState(null)
  const [recovery, setRecovery] = useState(null)
  const recovering = useRef(false)
  const recommendationsId = useId()
  const readinessId = useId()
  const run = useSubmission(props, 'solar-solve-proposal')
  useEffect(() => {
    const controller = new AbortController()
    let alive = true
    setLoaded(null)
    setRecovery(null)
    const captured = projectClient.captureCatalogScope()
    const update = (value) => {
      if (!alive || !current(isCurrent) || !current(captured)) return
      setLoaded({ projectClient, solarBinding, authorityKey, isCurrent, value })
    }
    projectClient.readContext({ prepareSolve: true, signal: controller.signal }).then((response) => {
      if (response.ok && response.data.solve_preparation?.available === false &&
          response.data.solve_preparation.reason === 'STALE_VERSION') return response.data.solve_preparation
      const state = deriveProjectSolarGraphFormState({ binding: solarBinding, contextView: response.ok ? response.data : null })
      return state.mode === 'edit' ? response.data.solve_preparation : { available: false }
    }).catch(() => ({ available: false })).then(update)
    return () => { alive = false; controller.abort() }
  }, [projectClient, solarBinding, authorityKey, isCurrent])
  const preparation = loaded?.projectClient === projectClient && loaded.solarBinding === solarBinding &&
    loaded.authorityKey === authorityKey && loaded.isCurrent === isCurrent && current(isCurrent) ? loaded.value : null
  const frames = preparation?.available ? preparation.frames : []
  const showHistory = typeof preparation?.solve_history_available === 'boolean'
  const historyAvailable = preparation?.solve_history_available === true
  const recommendations = historyAvailable ? recommendGroups(frames) : []
  const save = (nextConnection, nextFrame, nextPhase) => onDraftChange?.({
    params: { grant_ref: nextConnection }, context: { frame_ref: nextFrame, phase: nextPhase } })
  const references = preparation?.solver_connection_refs
  const listed = Array.isArray(references)
  const selectedConnection = listed
    ? references.includes(connection) ? connection : references.length === 1 ? references[0] : ''
    : connection
  let disabledReason
  if (preparation?.available) {
    if (listed && references.length === 0) {
      disabledReason = 'No solver connection is available for this organization. Contact your workspace administrator.'
    } else if (!/^[a-zA-Z0-9_-]{1,64}$/.test(selectedConnection)) {
      disabledReason = listed ? 'Choose a solver connection.' : 'Enter a valid solver connection reference.'
    } else if (!frames.some((item) => item.id === frame)) {
      disabledReason = 'Choose a saved panel group.'
    }
  }
  const ready = preparation?.available === true && !disabledReason
  return <form aria-label="Solve" onSubmit={(event) => {
    event.preventDefault()
    if (ready) void run.submit({ grant_ref: selectedConnection }, {
      prepareFromGraph: true, solveContext: { frame_ref: frame, phase } })
  }}>
    <h3>Solve</h3>
    <p>Use the saved panel groups and confirmed string length. Review the proposal before saving strings.</p>
    {!preparation && <p role="status" id={readinessId}>Reading saved panel groups and solver connections.</p>}
    {preparation?.available === false && <>
      <p role="status" id={readinessId}>{preparation.reason === 'STALE_VERSION'
        ? 'The selected revision is saved and older than the current drawing head. You can keep viewing it or open the current drawing version to prepare Solve.'
        : 'This saved drawing cannot be prepared for Solve.'}</p>
      {preparation.reason === 'STALE_VERSION' && typeof onOpenCurrentDrawingVersion === 'function' &&
        <button type="button" disabled={recovery?.pending || run.locked} onClick={async () => {
          if (recovering.current || !current(isCurrent)) return
          recovering.current = true
          setRecovery({ pending: true })
          try {
            const result = await onOpenCurrentDrawingVersion(solarBinding, isCurrent)
            if (current(isCurrent)) setRecovery({ reason: result?.ok ? null : result?.reason || 'The current drawing head could not be established. Your saved revision remains selected.' })
          } catch {
            if (current(isCurrent)) setRecovery({ reason: 'The current drawing head could not be read. Your saved revision remains selected.' })
          } finally { recovering.current = false }
        }}>Open current drawing version</button>}
      {recovery?.pending && <p role="status">Reading the current drawing version.</p>}
      {recovery?.reason && <p role="status">{recovery.reason}</p>}
      {code(preparation.reason) && <details><summary>{PROJECT_SOLAR_WORKSPACE_LABELS.technical_details}</summary><code>{code(preparation.reason)}</code></details>}
    </>}
    {frames.some(hasSavedCoverage) && <div className="table-scroll"><table>
      <caption>Saved panel group progress</caption>
      <thead><tr><th scope="col">Panel group</th><th scope="col">In saved strings</th><th scope="col">Remaining</th>
        {showHistory && <th scope="col">Latest solve</th>}</tr></thead>
      <tbody>{frames.map((item) => {
        const known = hasSavedCoverage(item)
        return <tr key={item.id}><th scope="row">{item.name}</th>
          <td>{known ? item.committed_panel_count : 'Unavailable'}</td>
          <td>{known ? item.remaining_panel_count : 'Unavailable'}</td>
          {showHistory && <td>{latestSolveLabel(item.latest_solve, preparation.solve_history_available)}
            {historyAvailable && item.latest_solve?.status === 'failed' && code(item.latest_solve.reason_code) &&
              <details><summary>{PROJECT_SOLAR_WORKSPACE_LABELS.technical_details}</summary><code>{code(item.latest_solve.reason_code)}</code></details>}
          </td>}</tr>
      })}</tbody>
    </table></div>}
    {recommendations.length > 0 && <>
      <h4 id={recommendationsId}>Recommended panel groups</h4>
      <ol aria-labelledby={recommendationsId}>
        {recommendations.map(({ frame, priority }) => <li key={frame.id}>
          <strong>{frame.name}.</strong> {recommendationReasons[priority]}
        </li>)}
      </ol>
    </>}
    {historyAvailable && frames.some((item) => !hasSavedCoverage(item)) &&
      <p>Some groups have no recommendation because their saved coverage is unavailable.</p>}
    {preparation?.solve_history_available === false &&
      frames.some((item) => !hasSavedCoverage(item) || item.remaining_panel_count > 0) &&
      <p>Recommendations are unavailable because solve history is unavailable.</p>}
    <fieldset disabled={run.locked}>
      <label>Solver connection{!preparation ? <select value="" disabled>
        <option value="">Loading connections…</option>
      </select> : listed ? <select value={selectedConnection} disabled={references.length === 0}
        onChange={(event) => {
          setConnection(event.target.value); save(event.target.value, frame, phase)
        }}>
        <option value="">Choose a solver connection</option>
        {references.map((reference) => <option key={reference} value={reference}>{reference}</option>)}
      </select> : <input value={connection} autoComplete="off" onChange={(event) => {
        setConnection(event.target.value); save(event.target.value, frame, phase)
      }} />}</label>
      {preparation && !listed && <p>Use an existing connection verified for this project.</p>}
      <label>Panel group<select aria-label="Panel group" value={frame} onChange={(event) => {
        setFrame(event.target.value); save(selectedConnection, event.target.value, phase)
      }}><option value="">Choose a panel group</option>{frames.map((item) => <option key={item.id} value={item.id}>
        {item.name} ({item.panel_count} panels)
      </option>)}</select></label>
      <label>Solve stage<select aria-label="Solve stage" value={phase} onChange={(event) => {
        setPhase(event.target.value); save(selectedConnection, frame, event.target.value)
      }}><option value="initial">Initial search</option><option value="background">Background search</option></select></label>
      {disabledReason && <p role="status" id={readinessId}>{disabledReason}</p>}
      <button type="submit" disabled={!ready} aria-describedby={!ready ? readinessId : undefined}>Run solve</button>
    </fieldset>
    <Feedback value={run.feedback} />
    <button type="button" onClick={onClose}>Close</button>
  </form>
}
