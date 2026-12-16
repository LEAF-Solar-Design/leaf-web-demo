import { Children } from 'react'
import './projectBoard.css'
import { START_BOARD_COPY } from './startBoardCopy.js'
import { isWriteTool } from '../lib/toolRecord.js'
import { formatElementId } from '../lib/elementIdentity.js'
import { format, formatParts } from '../lib/messages.js'
import { SHARED_WORKSPACE_CAPABILITIES } from './productSurfaces.js'
import { shortId } from './groundWindow.js'
import { BOARD_TRANSFER_TYPE, encodeVersionRef } from '../lib/boardTransfer.js'
import { savedReportBinding, UNVERIFIED_REPORT_VERSION } from '../lib/savedReport.js'

const listCount = (list) => (Array.isArray(list) ? list.length : 0)

function capabilityTotal(families) {
  return families.reduce((count, family) => count + listCount(family.capabilities), 0)
}

function coldVoltageEvaluated(report) {
  if (!Array.isArray(report?.rows)) return false
  if (report.schema === 'leaf.solar-string-voltage.v1') {
    return report.rows.length > 0 && report.rows.every(row =>
      ['pass', 'fail'].includes(row?.cold_dc_limit?.status))
  }
  const verdicts = report.rows.filter(row => row?.type === 'verdict' && row.rule_id === 'NEC-690.7-VOC-COLD')
  return verdicts.length > 0 && verdicts.every(row => ['pass', 'warning', 'critical'].includes(row.status))
}

function currentElectricalReports(jobs, projectId, versionId) {
  if (!projectId || !versionId) return []
  return jobs.filter(job => {
    const schema = job.result?.result?.schema
    return (schema === 'leaf.solar-guardrails.v1' || schema === 'leaf.solar-string-voltage.v1')
      && savedReportBinding(job, projectId).version === versionId
  }).map(job => job.result.result)
}

// ---------------------------------------------------------------------------
// Browser: the open-project board. Tiles are the project's real objects —
// the mounted drawing, its versions, jobs, built tools, the live tenant
// catalog — plus the capabilities every surface shares. `workspace` is the
// same GET /api/projects/:id/workspace payload WorkspaceSummary renders;
// null (no project open, or the offline demo) renders the honest empties.
// ---------------------------------------------------------------------------
export function BoardTiles({ workspace, drawing, catalog, renderTile, studioPresentation = false, actions }) {
  const action = (kind, id, callback, value, text, label, buttonProps) => callback || buttonProps
    ? <button type="button" className="ground-row-action" data-action={kind} data-id={id} aria-label={label} onClick={() => callback?.(value)} {...buttonProps}>{text}</button>
    : text
  const canTransferVersion = typeof actions?.onTransferVersion === 'function'
  const drawingTransferProps = canTransferVersion ? {
    'data-drop-target': 'version',
    onDragOver: (event) => {
      if (Array.from(event.dataTransfer.types).includes(BOARD_TRANSFER_TYPE)) {
        event.preventDefault()
        event.dataTransfer.dropEffect = 'copy'
      }
    },
    onDrop: (event) => {
      if (!Array.from(event.dataTransfer.types).includes(BOARD_TRANSFER_TYPE)) return
      event.preventDefault()
      actions.onTransferVersion(event.dataTransfer.getData(BOARD_TRANSFER_TYPE))
    },
  } : {}
  const versions = workspace?.drawing_versions || []
  const savedJobs = [...(workspace?.jobs || [])].reverse() // newest first
  const jobs = savedJobs.slice(0, 5)
  const projectId = workspace?.project?.project_id
  const electricalReports = currentElectricalReports(savedJobs, projectId, drawing?.version_id)
  const electricalReviewIncomplete = projectId && drawing?.version_id && (drawing.solar || electricalReports.length > 0)
    && (electricalReports.length === 0 || electricalReports.some(report => !coldVoltageEvaluated(report)))
  const tools = workspace?.built_tools || []
  const families = catalog?.families || []
  const tiles = (
    <>
          <section className="ground-tile" data-tile="drawing" aria-label={format('board.drawingHeading')} {...drawingTransferProps}>
            <h3>{format('board.drawingHeading')}</h3>
            {drawing ? (
              <>
                {actions?.onOpenDrawing
                  ? <button type="button" className="ground-row-action" data-action="drawing" data-id={drawing.drawing_id} title={drawing.name} onClick={() => actions.onOpenDrawing()}><bdi className="i18n-name-trunc" title={drawing.name}>{drawing.name}</bdi></button>
                  : <strong title={drawing.name}><bdi className="i18n-name-trunc" title={drawing.name}>{drawing.name}</bdi></strong>}
                {drawing.version_id && <p>{formatParts('board.drawingVersion', { versionId: <code key="versionId">{drawing.version_id}</code> })}</p>}
                {drawing.pending
                  ? <p className="ground-empty">{format('board.drawingFactsPending')}</p>
                  : <p>{format('board.drawingCounts', { polylines: drawing.polylines, layers: drawing.layers })}</p>}
                {electricalReviewIncomplete && <p role="status">{format('board.electricalIncomplete')}</p>}
              </>
            ) : <p className="ground-empty">{format('board.noDrawing')}</p>}
            {canTransferVersion && typeof actions.transferStatus === 'string' && actions.transferStatus && <p role="status" data-testid="board-transfer-status">{actions.transferStatus}</p>}
          </section>
          <section className="ground-tile" data-tile="versions" aria-label={format('board.versionsHeading')}>
            <h3>{format('board.versionsHeading')}</h3>
            {versions.length ? (
              <>
                <strong>{format(versions.length === 1 ? 'workspace.drawingVersionSingular' : 'workspace.drawingVersionPlural', { count: versions.length })}</strong>
                <ul>
                  {[...versions].slice(-3).reverse().map((version) => {
                    const ref = canTransferVersion ? encodeVersionRef({ projectId: actions.transferProjectId, drawingId: version.drawing_id, versionId: version.version_id, seq: version.seq }) : null
                    const dragProps = canTransferVersion ? {
                      draggable: true,
                      onDragStart: (event) => {
                        if (ref === null) { event.preventDefault(); return }
                        event.dataTransfer.setData(BOARD_TRANSFER_TYPE, ref)
                        event.dataTransfer.effectAllowed = 'copy'
                      },
                    } : undefined
                    return (
                      <li key={version.version_id} data-element-id={formatElementId('version', version.version_id) || undefined}>
                        {action('version', version.version_id, actions?.onOpenVersion, version, format('board.versionRow', { seq: version.seq, shortId: shortId(version.drawing_id) }), undefined, dragProps)}
                        {canTransferVersion && ref !== null && <button type="button" className="ground-row-action" aria-label={format('board.previewVersionLabel', { seq: version.seq })} onClick={() => actions.onTransferVersion(ref)}>{format('board.previewInDrawing')}</button>}
                      </li>
                    )
                  })}
                </ul>
              </>
            ) : <p className="ground-empty">{format(workspace ? 'board.noVersions' : 'board.versionsNeedProject')}</p>}
          </section>
          <section className="ground-tile" data-tile="jobs" aria-label={format('board.jobsHeading')}>
            <h3>{format('board.jobsHeading')}</h3>
            {jobs.length ? (
              <ul>
                {jobs.map((job) => {
                  const report = savedReportBinding(job, projectId)
                  const jobName = job.tool_name || job.kind
                  return (
                    <li key={job.job_id} data-element-id={formatElementId('job', job.job_id) || undefined}>
                      {action('job', job.job_id, actions?.onOpenJob, job, <>
                        <strong title={jobName}><bdi className="i18n-name-trunc" title={jobName}>{jobName}</bdi></strong> · {job.status || format('board.jobPending')}
                        {report.version && <> · {formatParts('board.jobInputVersion', { version: <code key="version">{report.version}</code> })}</>}
                        {report.unverified && <> · {UNVERIFIED_REPORT_VERSION}</>}
                      </>)}
                    </li>
                  )
                })}
              </ul>
            ) : <p className="ground-empty">{format(workspace ? 'board.noJobs' : 'board.jobsNeedProject')}</p>}
          </section>
          <section className="ground-tile" data-tile="tools" aria-label={format('board.builtToolsHeading')}>
            <h3>{format('board.builtToolsHeading')}</h3>
            {tools.length ? (
              <ul>{tools.map((tool, i) => {
                const realId = tool.tool_id || tool.name || ''
                const toolName = tool.name || tool.tool_id
                return (
                  <li key={realId || i} data-element-id={(realId && formatElementId('tool', realId)) || undefined}>
                    {action('tool', realId, actions?.onOpenTool, tool, <bdi className="i18n-name-trunc" title={toolName}>{toolName}</bdi>, undefined, actions?.onOpenTool ? { title: toolName } : undefined)}
                  </li>
                )
              })}</ul>
            ) : (
              <>
                <p className="ground-empty">{format(workspace ? 'board.noBuiltTools' : 'board.builtToolsNeedProject')}</p>
                {workspace && typeof actions?.onOpenTool === 'function' && <button type="button" className="ground-row-action" onClick={() => actions.onOpenTool()}>{format('board.openTools')}</button>}
              </>
            )}
          </section>
          <section className="ground-tile" data-tile="catalog" aria-label={format('board.catalogHeading')}>
            <h3>{format('board.catalogHeading')}</h3>
            {families.length ? (
              <>
                <strong>{format(families.length === 1 ? 'board.catalogFamilySingular' : 'board.catalogFamilyPlural', { families: families.length, tools: capabilityTotal(families) })}</strong>
                <ul>{families.map((family) => (
                  <li key={family.family_id} data-element-id={formatElementId('family', family.family_id) || undefined}>{action('family', family.family_id, actions?.onOpenFamily, family, <bdi className="i18n-name-trunc" title={family.label}>{family.label}</bdi>, undefined, actions?.onOpenFamily ? { title: family.label } : undefined)}
                    {studioPresentation && <ul className="ground-catalog-tools">
                      {(family.capabilities || []).map((tool) => {
                        const capName = tool.label || tool.name
                        return (
                          <li key={tool.name} className="ground-catalog-tool">
                            <strong title={capName}><bdi className="i18n-name-trunc" title={capName}>{capName}</bdi></strong>
                            <p>{tool.description || START_BOARD_COPY.missingDescription}</p>
                            <p>{isWriteTool(tool) ? START_BOARD_COPY.changesDrawing
                              : Array.isArray(tool.capabilities) && tool.capabilities.includes('drawing.read')
                                ? START_BOARD_COPY.readsDrawing : START_BOARD_COPY.unspecifiedDrawingEffect}</p>
                          </li>
                        )
                      })}
                    </ul>}
                  </li>
                ))}</ul>
              </>
            ) : <p className="ground-empty">{format('board.catalogLoading')}</p>}
          </section>
          <section className="ground-tile" data-tile="shared" aria-label={format('board.sharedHeading')}>
            <h3>{format('board.sharedHeading')}</h3>
            <ul>{SHARED_WORKSPACE_CAPABILITIES.map((capability) => <li key={capability}>{action('capability', capability, actions?.onOpenCapability, capability, capability, format('board.openCapability', { capability }))}</li>)}</ul>
          </section>
    </>
  )
  return renderTile ? Children.toArray(tiles.props.children).map((tile) => renderTile(tile.props['data-tile'], tile)) : tiles
}
