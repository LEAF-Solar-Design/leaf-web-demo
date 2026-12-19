import { catalogToolDisclaimer } from '../site/studioAvailability.js'
import { Fragment, useId, useState } from 'react'
import ToolHistory from './ToolHistory.jsx'
import ToolExplanation from './ToolExplanation.jsx'
import { isWriteTool } from '../lib/toolRecord.js'
import { format, formatParts } from '../lib/messages.js'
import { humanizeError } from '../errorHumanize.js'
import SchemaForm, { defaultsOf, sentence } from './SchemaForm.jsx'
import './panels.css'

// Widget-card spec: agent-authored/sandboxed cards always carry a mono
// provenance line (run · sha · grants · reviewer), built only from fields that
// actually exist on tool.provenance, absent-safe.
function provenanceParts(t) {
  const p = t?.provenance
  if (!p || p.author !== 'agent') return null
  const parts = []
  const run = p.run_id || p.run || p.session_id
  if (run) parts.push(format('tools.provRun', { run: String(run).slice(0, 12) }))
  const sha = p.sha256 || p.sha || p.hash
  if (sha) parts.push(String(sha).slice(0, 12))
  if (p.grants !== undefined && p.grants !== null) {
    const grants = Array.isArray(p.grants) ? (p.grants.length ? p.grants.join(' ') : format('tools.provGrantsNone')) : String(p.grants)
    parts.push(format('tools.provGrants', { grants }))
  }
  if (p.reviewer !== undefined) {
    parts.push(p.reviewer
      ? formatParts('tools.provReviewer', { reviewer: <bdi key="reviewer" title={p.reviewer}>{p.reviewer}</bdi> })
      : format('tools.provReviewer', { reviewer: format('tools.provReviewerNotSet') }))
  }
  return parts.length ? parts : null
}

// `retryKey` (App's R ladder): the R keycap renders only while this row is the
// ladder's active rung: a shown cap is never inert, never double-firing.
export default function ToolsPanel({ tools, error, running, selectedTool, onRequestRun, onOpenTool, onReviseTool, onCatalogChanged, onRetry, retryKey, subtitle, writeLocked, writeLockNote = null, writeEntitled = true, runDisabled = false, runDisabledNote = null, drawing = null, hostName = 'AutoCAD' }) {
  const [openName, setOpenName] = useState(null)
  const regionPrefix = useId()
  const [paramsByTool, setParamsByTool] = useState({})
  const [validByTool, setValidByTool] = useState({})

  return (
    <div className="tools-inner">
      <p className="panel-sub">{subtitle || format('tools.defaultSubtitle')}</p>
      {error && (
        <div className="inline-error" role="alert">
          <span>{format('tools.loadError', { error: humanizeError(error) })}</span>
          <button className="chip-act" onClick={onRetry || (() => window.location.reload())}>{format('tools.retry')}</button>
          {retryKey && <span className="key" aria-hidden="true">R</span>}
        </div>
      )}
      <div className="tool-list">
        {tools.map((t) => {
          const regionId = `${regionPrefix}-${encodeURIComponent(t.name)}`
          const open = openName === t.name
          const toolSchema = t.params ?? t.manifest?.params
          const params = paramsByTool[t.name] ?? defaultsOf(toolSchema)
          const isRunningThis = running && selectedTool?.name === t.name
          const isWrite = isWriteTool(t)
          const locked = !!writeLocked && isWrite
          // Real plan gate: a write tool the tenant's plan doesn't include.
          const entBlocked = isWrite && !writeEntitled
          const agentAuthored = (t.provenance?.author || 'agent') === 'agent'
          const prov = provenanceParts(t)
          return (
            <div key={t.name} className={`tool-card ${open ? 'open' : ''}`}>
              <button
                className="tool-head"
                aria-expanded={open}
                aria-controls={regionId}
                onClick={() => {
                  const next = open ? null : t.name
                  setOpenName(next)
                  if (next) setValidByTool((s) => ({ ...s, [next]: true }))
                  onOpenTool?.(next ? t : null)
                }}
              >
                <div className="tool-head-main">
                  <span className="tool-name" title={t.name}><bdi>{t.name}</bdi></span>
                  {/* tier status: dot + sentence-case word; hollow for
                      agent-authored (not in play until reviewed), never a pill */}
                  <span className={`tier-status ${agentAuthored ? 'sandboxed' : 'trusted'}`}>
                    <span className={`dot ${agentAuthored ? 'hollow' : ''}`} aria-hidden="true" />
                    {format(agentAuthored ? 'tools.tierAgent' : 'tools.tierUser')}
                  </span>
                </div>
                <span className="tool-desc">{sentence(t.description)}</span>
                <div className="tool-tags">
                  {(t.capabilities || []).map((c) => (
                    <span key={c} className={`cap ${c.includes('write') ? 'write' : 'read'}`}>{c}</span>
                  ))}
                  <span className="cap kind">{t.kind}</span>
                </div>
                {prov && (
                  <span className="prov-line">
                    {prov.map((part, idx) => (
                      <Fragment key={idx}>{idx > 0 ? ' · ' : null}{part}</Fragment>
                    ))}
                  </span>
                )}
              </button>
              {open && (
                <div className="tool-body" id={regionId}>
                  <ToolExplanation tool={t} />
                  <SchemaForm
                    schema={toolSchema}
                    values={params}
                    drawing={drawing}
                    hostName={hostName}
                    onChange={(v) => setParamsByTool((s) => ({ ...s, [t.name]: v }))}
                    onValidityChange={(valid) => setValidByTool((s) => s[t.name] === valid ? s : ({ ...s, [t.name]: valid }))}
                  />
                  {/* catalog runs are the secondary path: a quiet accent chip,
                      never a second haloed primary in the pane */}
                  <button
                    className="chip-act tool-run"
                    disabled={running || locked || entBlocked || runDisabled || validByTool[t.name] === false || !!catalogToolDisclaimer(t.name)}
                    title={catalogToolDisclaimer(t.name) || (runDisabled ? runDisabledNote || undefined : undefined)}
                    data-availability={catalogToolDisclaimer(t.name) ? 'unavailable' : undefined}
                    onClick={() => { if (!running && !locked && !entBlocked && !runDisabled && validByTool[t.name] !== false && !catalogToolDisclaimer(t.name)) onRequestRun(t, params) }}
                  >
                    {format(isRunningThis ? 'tools.running' : 'tools.reviewAndRun')}
                  </button>
                  {catalogToolDisclaimer(t.name) && <span className="dim" role="note">{catalogToolDisclaimer(t.name)}</span>}
                  {onReviseTool && (
                    <button
                      type="button"
                      className="chip-act"
                      disabled={running || runDisabled}
                      title={runDisabled ? runDisabledNote || undefined : undefined}
                      onClick={() => onReviseTool(t)}
                    >
                      {format('tools.revise')}
                    </button>
                  )}
                  {onReviseTool && <ToolHistory tool={t} onCatalogChanged={onCatalogChanged} />}
                  {/* runDisabled (no drawing open yet) is the more fundamental
                      gate, so it wins over the write-entitlement notes below:
                      those describe why a *tool* can't run, this describes why
                      *nothing* can run yet. */}
                  {runDisabled && runDisabledNote ? (
                    <p className="lock-note">{runDisabledNote}</p>
                  ) : (
                    <>
                      {entBlocked && !locked && (
                        <p className="lock-note">{format('tools.planLocked')}</p>
                      )}
                      {/* A disabled run chip with no reason is the gap this closes.
                          The note is written mid-sentence for RoutePanel, so lift
                          the first letter for this standalone line. */}
                      {locked && writeLockNote && (
                        <p className="lock-note">
                          {writeLockNote.charAt(0).toUpperCase() + writeLockNote.slice(1)}
                        </p>
                      )}
                    </>
                  )}
                </div>
              )}
            </div>
          )
        })}
        {tools.length === 0 && !error && (
          <div className="skeleton-stack" aria-hidden="true">
            <div className="skeleton-row" />
            <div className="skeleton-row" />
            <div className="skeleton-row" />
          </div>
        )}
      </div>
    </div>
  )
}
