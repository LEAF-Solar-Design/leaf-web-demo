// Workspace summary card: the hydration payload for an open project
// (GET /api/projects/{id} -> {project, drawing_versions[], jobs[], built_tools[]}).
// ONE big number (the job count) with the version/tool counts demoted to a
// muted stats line, then the project's job list as 22g ledger rows (32px
// hairline rows: status dot + event text, mono cost/time columns, TM1 relative
// times with the absolute on hover). Runs made with this project open land
// here (X-Org-Id + X-Project-Id on /api/run), so jobs[] visibly grows after
// each terminal run.
//
// Calm vocabulary: dot-grammar states (no pills), no emoji, no spinners. Job
// status vocabulary is the platform's own (queued|running|succeeded|failed|
// cancelled). Close = the Esc cap (never a ✕ glyph).
import './rails.css'
import { fmtWhen } from './JobRail.jsx'
import EscCap from './EscCap.jsx'
import ArloProjectJob from './ArloProjectJob.jsx'
import { humanizeError } from '../errorHumanize.js'
import { format } from '../lib/messages.js'
import { describeListState } from '../fetchBudget.js'

const JOB_STATE = {
  succeeded: { dot: 'dot', tint: 'ok', labelKey: 'workspace.jobStateSucceeded' },
  running: { dot: 'dot live pulse', tint: 'ok', labelKey: 'workspace.jobStateRunning' },
  queued: { dot: 'dot hollow', tint: 'mut', labelKey: 'workspace.jobStateQueued' },
  failed: { dot: 'dot red', tint: 'err', labelKey: 'workspace.jobStateFailed' },
  cancelled: { dot: 'dot hollow', tint: 'mut', labelKey: 'workspace.jobStateCancelled' },
}

export default function WorkspaceSummary({
  workspace, loading, error, errorStatus = null, onRetry, selectedVersionId, onSelectVersion, onClose,
}) {
  if (!workspace && (loading || error)) {
    const state = describeListState({
      noun: 'project',
      loading,
      loaded: false,
      error,
      errorStatus,
      totalCount: 0,
      visibleCount: 0,
      sentences: {
        loading: format('workspace.openingStatus'),
        noAccess: format('workspace.openNoAccess'),
        failed: format('workspace.openFailed', { reason: error || humanizeError(null) }),
      },
      actions: {
        loading: format('workspace.close'),
        noAccess: format('workspace.close'),
        failed: format('workspace.retry'),
      },
    })
    return (
      <section className="card workspace-summary" aria-label={format('workspace.openingLabel')} data-list-state={state?.kind}>
        {state?.kind === 'loading' ? <p role="status">{state.sentence}</p> : state?.kind === 'no-access' ? <>
          <p role="alert">{state.sentence}</p>
          <button type="button" onClick={onClose}>{state.actionLabel}</button>
        </> : <>
          <p role="alert">{state?.sentence || format('workspace.openFailed', { reason: humanizeError(null) })}</p>
          <p>{format('workspace.openRetryHint')}</p>
          <button type="button" onClick={onRetry}>{state?.actionLabel || format('workspace.retry')}</button>
        </>}
        <EscCap type="button" onClick={onClose} label={format('workspace.close')} />
      </section>
    )
  }
  if (!workspace) return null
  const project = workspace.project || {}
  const projectName = project.name || format('workspace.fallbackProject')
  const versions = workspace.drawing_versions || []
  const jobs = workspace.jobs || []
  const tools = workspace.built_tools || []
  const rows = [...jobs].reverse() // newest first (list_jobs returns created ASC)

  return (
    <section className="card workspace-summary">
      <div className="ws-head">
        <div className="ws-title">
          <span className="tag">{format('workspace.tag')}</span>
          <b title={project.name || undefined}><bdi>{projectName}</bdi></b>
          {loading && <span className="dim">{format('workspace.refreshing')}</span>}
        </div>
        {onClose && (
          <EscCap onClick={onClose} label={format('workspace.closeWorkspace')} />
        )}
      </div>

      <div className="ws-metrics">
        <div className="ws-metric">
          <span className="ws-n">{jobs.length}</span>
          <span className="ws-k">{format(jobs.length === 1 ? 'workspace.jobSingular' : 'workspace.jobPlural')}</span>
        </div>
        <div className="ws-stats">
          {format(versions.length === 1 ? 'workspace.drawingVersionSingular' : 'workspace.drawingVersionPlural', { count: versions.length })}
          {' · '}
          {format(tools.length === 1 ? 'workspace.builtToolSingular' : 'workspace.builtToolPlural', { count: tools.length })}
        </div>
      </div>

      {versions.length > 0 && onSelectVersion && (
        <label className="ws-note">
          {format('workspace.canonicalDrawingVersion')}
          <select
            value={selectedVersionId || ''}
            onChange={(event) => onSelectVersion(event.target.value || null)}
          >
            <option value="">{format('workspace.selectDrawingVersion')}</option>
            {versions.map((version) => (
              <option key={version.version_id} value={version.version_id}
                title={format('workspace.versionTitle', { versionId: version.version_id, drawingId: version.drawing_id })}>
                {format('workspace.versionOption', { shortId: String(version.version_id).slice(0, 8), seq: version.seq })}
              </option>
            ))}
          </select>
        </label>
      )}

      <div className="ws-jobs">
        <div className="ws-jobs-head">{format('workspace.jobsHeading')}</div>
        {rows.length === 0 ? (
          <div className="ws-note">{format('workspace.noJobs')}</div>
        ) : (
          <div className="rail-ledger">
            {rows.map((j) => {
              const st = JOB_STATE[j.status] || { dot: 'dot hollow', tint: 'mut', label: j.status || format('workspace.jobStatePending') }
              const stateLabel = st.labelKey ? format(st.labelKey) : st.label
              const toolLabel = j.tool_name || j.kind || ''
              const w = fmtWhen(j.updated_at || j.created_at)
              return (
                <div key={j.job_id}>
                <div className="rail-row">
                  <span className={st.dot} />
                  <span className="rail-ev">
                    <b className="rail-tool" title={toolLabel || undefined}><bdi>{toolLabel}</bdi></b>
                    <span className={`rail-word ${st.tint}`}>{stateLabel}</span>
                    {j.tool_name && j.kind && <span className="rail-detail">{format('workspace.jobKindDetail', { kind: j.kind })}</span>}
                  </span>
                  {typeof j.cost_usd === 'number' && <span className="rail-cost">{format('workspace.jobCost', { cost: j.cost_usd.toFixed(4) })}</span>}
                  {w && <span className="rail-when" title={w.abs}>{w.rel}</span>}
                </div>
                {j.tool_name === 'arlo-design' && j.status === 'succeeded' && (
                  <ArloProjectJob key={`${project.org_id}/${project.project_id}/${j.job_id}`} project={project} job={j} />
                )}
                </div>
              )
            })}
          </div>
        )}
      </div>
    </section>
  )
}
