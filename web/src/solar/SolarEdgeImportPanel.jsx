import { useEffect, useLayoutEffect, useId, useRef, useState } from 'react'
import ProgressStrip from '../components/ProgressStrip.jsx'
import { SOLAREDGE_PDF_MAX_BYTES, SOLAREDGE_SELECTION_ORDERS, solarEdgeReason } from './solarImportClient.js'
import { acceptParams, parseTolerance, reportSummary } from './solarEdgeImportModel.js'

export const SOLAREDGE_PANEL_REASONS = Object.freeze({
  prerequisite: 'Create panel groups before matching the PDF',
  file_required: 'Choose a SolarEdge layout PDF before uploading.',
  source_required: 'Upload the SolarEdge PDF before building its report.',
  request_pending: 'A SolarEdge request is in progress, so wait for it to finish.',
  staging_pending: 'Tracking acceptance is being staged, so wait for it to finish.',
  not_staged: 'Tracking labels were not staged for acceptance. Try again.',
  accept_unauthenticated: 'Tracking labels were not staged. Sign in again before trying to save.',
  accept_forbidden: 'Tracking labels were not staged. Ask a project owner to review your access before trying again.',
})

// The workspace container will mount this panel; it only hands tracking params to its caller.
export default function SolarEdgeImportPanel({
  drawingId, projectId = null, graphRev, client, onReportReady, onAccept, disabled = false,
  drawingVersion = undefined, acceptDisabledReason = null, onDownloadReport, allowMatchedOnly = false,
}) {
  const [file, setFile] = useState(null)
  const [source, setSource] = useState(null)
  const [report, setReport] = useState(null)
  const [partialChoice, setPartialChoice] = useState(null)
  const matchedOnly = allowMatchedOnly && partialChoice?.report === report && partialChoice.enabled === true
  const [tolerance, setTolerance] = useState('')
  const [order, setOrder] = useState('unknown')
  const [pending, setPending] = useState(null)
  const [outcome, setOutcome] = useState(null)
  const active = useRef(null)
  const mounted = useRef(false)
  const acceptance = useRef(null)
  const acceptedReport = useRef(null)
  const [acceptPending, setAcceptPending] = useState(false)
  const [downloadPending, setDownloadPending] = useState(false)
  const download = useRef(null)
  const downloadButton = useRef(null)
  const token = useRef(0)
  const currentDrawing = useRef(drawingId)
  currentDrawing.current = drawingId
  const current = useRef(null)
  current.current = { drawingId, projectId, drawingVersion, disabled, acceptDisabledReason, graphRev, onAccept, onDownloadReport, matchedOnly }
  const lifetime = useRef(null)
  if (!lifetime.current || lifetime.current.drawingId !== drawingId || lifetime.current.projectId !== projectId
    || lifetime.current.drawingVersion !== drawingVersion) lifetime.current = { drawingId, projectId, drawingVersion }
  const renderedLifetime = lifetime.current
  const renderedToken = token.current
  const uploadButton = useRef(null)
  const reportButton = useRef(null)
  const acceptButton = useRef(null)
  const toleranceHint = useId()
  const acceptHint = useId()

  useLayoutEffect(() => {
    mounted.current = true
    setFile(null)
    setSource(null)
    setReport(null)
    setTolerance('')
    setOrder('unknown')
    setPending(null)
    setAcceptPending(false)
    setDownloadPending(false)
    setOutcome(null)
    return () => {
      mounted.current = false
      token.current += 1
      active.current?.controller.abort()
      active.current = null
      acceptance.current = null
      download.current?.abort()
      download.current = null
    }
  }, [drawingId, projectId])

  useLayoutEffect(() => {
    token.current += 1
    active.current?.controller.abort()
    active.current = null
    acceptance.current = null
    download.current?.abort()
    download.current = null
    setPending(null)
    setAcceptPending(false)
    setDownloadPending(false)
    setOutcome(null)
  }, [drawingVersion])

  useEffect(() => {
    if (!outcome) return
    const button = outcome.step === 'upload' ? uploadButton
      : outcome.step === 'report' ? reportButton : outcome.step === 'download' ? downloadButton : acceptButton
    button.current?.focus()
  }, [outcome])

  const sourceValue = source?.drawingId === drawingId ? source.value : null
  const reportValue = pending === null && report?.drawingId === drawingId ? report.value : null
  const reportPdf = reportValue ? report.pdf : null
  const reportRef = useRef(report)
  reportRef.current = report
  const parsed = parseTolerance(tolerance)
  const params = acceptParams(graphRev, reportValue, drawingId, Boolean(matchedOnly))
  const busy = pending !== null || acceptPending || downloadPending
  const acceptReason = reportValue?.drawing_id !== drawingId
    ? 'This report belongs to another drawing. Build a report for this drawing.'
    : !Number.isInteger(graphRev) || graphRev < 0 || graphRev > 2147483647
      ? 'The current design revision is unavailable. Reopen the drawing before accepting.'
      : 'The report reference is not valid. Build the report again.'

  async function run(step) {
    const captured = current.current
    if (!mounted.current || lifetime.current !== renderedLifetime
      || captured.drawingId !== drawingId || captured.projectId !== projectId
      || captured.drawingVersion !== drawingVersion) return
    if (captured.disabled || download.current) return
    if (acceptance.current) { setOutcome({ step, drawingId, message: SOLAREDGE_PANEL_REASONS.staging_pending }); return }
    if (active.current) { setOutcome({ step, drawingId, message: SOLAREDGE_PANEL_REASONS.request_pending }); return }
    if (step === 'upload' && !file) { setOutcome({ step, drawingId, message: SOLAREDGE_PANEL_REASONS.file_required }); return }
    if (step === 'report' && !sourceValue) { setOutcome({ step, drawingId, message: SOLAREDGE_PANEL_REASONS.source_required }); return }
    if (step === 'report' && !parsed.ok) { setOutcome({ step, drawingId, message: parsed.reason }); return }
    if (step === 'upload' && file.size > SOLAREDGE_PDF_MAX_BYTES) {
      setOutcome({ step, drawingId, message: `Upload failed. Selected file “${file.name}”. ${solarEdgeReason('IMPORT_PDF_TOO_LARGE')}.` })
      return
    }
    const controller = new AbortController()
    const request = { controller, token: ++token.current, drawingId, projectId, drawingVersion }
    active.current = request
    setPending(step)
    setOutcome(null)
    // A new request makes the previous review unavailable while it is built.
    setReport((previous) => previous ? { ...previous, eligible: false } : null)
    let result
    try {
      result = step === 'upload'
        ? await client.uploadPdf({ drawingId, projectId, file, signal: controller.signal })
        : await client.requestReport({ drawingId, projectId, sourceArtifactId: sourceValue.source.artifact_id,
          alignmentTolerance: parsed.value, selectionOrder: order, signal: controller.signal })
    } catch {
      result = { ok: false, code: 'SOLAREDGE_CLIENT_REQUEST_INVALID', retryable: false }
    }
    // Discard every result outside this call's drawing and lifetime, even if a fake ignores abort.
    if (currentDrawing.current !== request.drawingId || token.current !== request.token
      || current.current.projectId !== request.projectId || current.current.drawingVersion !== request.drawingVersion
      || controller.signal.aborted) return
    active.current = null
    setPending(null)
    if (!result.ok) {
      const reason = step === 'report' && result.code === 'REPORT_ASSOCIATIONS_INVALID'
        ? 'The PDF choices do not match these groups. Review or clear association choices, then build the report again'
        : solarEdgeReason(result.code)
      const message = step === 'upload'
        ? `Upload failed. Selected file “${file.name}”. ${reason}.`
        : `Report failed. ${reason}.`
      setOutcome({ step, drawingId, message })
      return
    }
    if (step === 'upload') {
      setSource({ drawingId, value: result.value, filename: file.name })
      setOutcome({ step, drawingId, message: 'Upload succeeded. The PDF is ready for a report.' })
    } else {
      const sourceRef = sourceValue.source
      const pdf = result.value.source_artifact_id === sourceRef.artifact_id
        ? { filename: source.filename, sha256: sourceRef.content_sha256 }
        : null
      setReport({ drawingId, projectId, version: drawingVersion, eligible: true, value: result.value, pdf })
      setOutcome({ step, drawingId, message: 'Report succeeded. Review the tracking labels before accepting.' })
      onReportReady?.(result.value)
    }
  }

  async function saveReport() {
    const captured = current.current
    if (!mounted.current || lifetime.current !== renderedLifetime || token.current !== renderedToken ||
        captured.disabled || active.current || acceptance.current || download.current ||
        typeof captured.onDownloadReport !== 'function' || reportRef.current !== report ||
        report?.version !== captured.drawingVersion || report?.projectId !== captured.projectId ||
        reportValue?.drawing_id !== captured.drawingId || report?.eligible !== true) return
    const controller = new AbortController()
    const generation = token.current
    download.current = controller
    setDownloadPending(true)
    setOutcome(null)
    let result
    try { result = await captured.onDownloadReport(reportValue, { signal: controller.signal }) }
    catch { result = { ok: false } }
    if (!mounted.current || controller.signal.aborted || download.current !== controller ||
        token.current !== generation || reportRef.current !== report) return
    download.current = null
    setDownloadPending(false)
    setOutcome({ step: 'download', drawingId, message: result?.ok === true ? 'Report downloaded.'
      : result?.code === 'SOLAREDGE_CLIENT_ARTIFACT_MISMATCH'
        ? 'Report download failed. The file did not match its saved report.'
        : 'Report download stopped. Reopen the current report and try again.' })
  }

  function accept() {
    const captured = current.current
    if (!mounted.current || lifetime.current !== renderedLifetime || token.current !== renderedToken
      || captured.drawingId !== drawingId || captured.projectId !== projectId
      || captured.drawingVersion !== drawingVersion) return
    if (captured.disabled || captured.acceptDisabledReason || active.current || download.current) return
    if (acceptance.current) {
      setOutcome({ step: 'accept', drawingId, message: SOLAREDGE_PANEL_REASONS.staging_pending })
      return
    }
    const nextParams = acceptParams(captured.graphRev, reportValue, captured.drawingId, Boolean(captured.matchedOnly))
    if (!nextParams || reportRef.current !== report || report?.eligible !== true
      || report?.version !== captured.drawingVersion || report?.projectId !== captured.projectId) return
    if (acceptedReport.current === reportValue) {
      setOutcome({ step: 'accept', drawingId, message: 'Tracking labels sent for acceptance.' })
      return
    }
    const lock = { generation: token.current }
    acceptance.current = lock
    const isCurrent = () => acceptance.current === lock && token.current === lock.generation
      && current.current.drawingId === captured.drawingId && current.current.projectId === captured.projectId
      && current.current.drawingVersion === captured.drawingVersion
      && current.current.matchedOnly === captured.matchedOnly
    const finish = (accepted) => {
      if (!isCurrent()) return
      const typedRefusal = accepted != null && typeof accepted === 'object' && accepted.ok === false
      const staged = accepted !== false && !typedRefusal
      if (staged) acceptedReport.current = reportValue
      acceptance.current = null
      setAcceptPending(false)
      const refusalMessage = typedRefusal && accepted.code === 'UNAUTHENTICATED'
        ? SOLAREDGE_PANEL_REASONS.accept_unauthenticated
        : typedRefusal && accepted.code === 'FORBIDDEN' ? SOLAREDGE_PANEL_REASONS.accept_forbidden
          : SOLAREDGE_PANEL_REASONS.not_staged
      setOutcome({ step: 'accept', drawingId, message: !staged
        ? refusalMessage : captured.matchedOnly
          ? 'Matched tracking sent for a partial save. Unresolved groups still need correction.'
          : 'Tracking labels sent for acceptance.' })
    }
    let result
    try { result = captured.onAccept?.(nextParams) } catch { finish(false); return }
    if (result && typeof result.then === 'function') {
      setAcceptPending(true)
      setOutcome({ step: 'accept', drawingId, message: SOLAREDGE_PANEL_REASONS.staging_pending })
      Promise.resolve(result).then(finish, () => finish(false))
    } else finish(result)
  }

  function cancelRequest() {
    const inflight = active.current
    if (!inflight) return
    token.current += 1
    active.current = null
    inflight.controller.abort()
    setPending(null)
    setOutcome({ step: pending || 'upload', drawingId, message: 'Import cancelled.' })
  }

  return (
    <section aria-label="SolarEdge PDF import">
      <h2>SolarEdge PDF import</h2>
      <h3>1. Upload the PDF</h3>
      <p>{SOLAREDGE_PANEL_REASONS.prerequisite}</p>
      <label>SolarEdge layout PDF<input key={drawingId} type="file" accept=".pdf,application/pdf"
        disabled={disabled || busy} onChange={(event) => setFile(event.target.files?.[0] ?? null)} /></label>
      <button ref={uploadButton} type="button" disabled={disabled || busy || !file}
        onClick={() => run('upload')}>Upload</button>
      {!file && <p>{SOLAREDGE_PANEL_REASONS.file_required}</p>}
      {!sourceValue && <p>{SOLAREDGE_PANEL_REASONS.source_required}</p>}
      <ProgressStrip
        active={pending !== null}
        phase={pending === 'upload' ? 'Uploading SolarEdge PDF' : 'Building SolarEdge report'}
        onCancel={cancelRequest}
        testId="solaredge-progress"
      />
      {sourceValue && <>
        <h3>2. Build the report</h3>
        <p>Uploaded PDF: {sourceValue.page_count} pages. Source version: {sourceValue.input_version_id ?? sourceValue.source_version}.</p>
        <label>Alignment tolerance<input type="text" required value={tolerance}
          aria-describedby={toleranceHint} aria-invalid={!parsed.ok} disabled={disabled || busy}
          onChange={(event) => setTolerance(event.target.value)} /></label>
        <p id={toleranceHint}>{parsed.ok ? 'The alignment tolerance is within the allowed range.' : parsed.reason}</p>
        <label>Selection order<select value={order} disabled={disabled || busy}
          onChange={(event) => setOrder(event.target.value)}>
          {SOLAREDGE_SELECTION_ORDERS.map((value) => <option key={value} value={value}>{value === 'recorded' ? 'Use recorded order' : 'Match automatically'}</option>)}
        </select></label>
        <button ref={reportButton} type="button" disabled={disabled || busy || !parsed.ok}
          onClick={() => run('report')}>Build report</button>
      </>}
      {reportValue && <section aria-label="Report review">
        <h3>3. Review the tracking labels</h3>
        <p>The report labels which panels belong to which SolarEdge string. Accepting records those labels on the design.</p>
        <p>Report source version: {reportValue.input_version_id ?? reportValue.source_version}.</p>
        {reportPdf && <dl>
          <dt>PDF used for this report</dt>
          <dd style={{ overflowWrap: 'anywhere' }}>{reportPdf.filename}</dd>
          <dt>PDF SHA-256</dt>
          <dd style={{ overflowWrap: 'anywhere' }}><code>{reportPdf.sha256}</code></dd>
        </dl>}
        <table aria-label="SolarEdge report counts"><thead><tr><th scope="col">Count</th><th scope="col">Total</th></tr></thead>
          <tbody>{reportSummary(reportValue).map((row) => <tr key={row.key}><th scope="row">{row.label}</th><td>{row.value}</td></tr>)}</tbody>
        </table>
        {reportValue.counts.unassigned_panels > 0 && <p>Review needed: {reportValue.counts.unassigned_panels} panels have no tracking label.</p>}
        {reportValue.counts.partial_strings > 0 && <p>Review needed: {reportValue.counts.partial_strings} {reportValue.counts.partial_strings === 1 ? 'string is' : 'strings are'} partial.</p>}
        {typeof onDownloadReport === 'function'
          ? <button ref={downloadButton} type="button" disabled={disabled || busy || report?.version !== drawingVersion
            || report?.eligible !== true || reportValue.drawing_id !== drawingId}
            onClick={saveReport}>Download report</button>
          : <p>Report download is unavailable in this view.</p>}
        {!params && !acceptDisabledReason && <p id={acceptHint}>{acceptReason}</p>}
        {!acceptDisabledReason && report?.version !== drawingVersion && <p>{solarEdgeReason('SOLAREDGE_REPORT_STALE')}</p>}
        {!acceptDisabledReason && report?.version === drawingVersion && report?.eligible !== true
          && <p>{solarEdgeReason('SOLAREDGE_REPORT_REQUIRED')}</p>}
        {allowMatchedOnly && reportValue.counts.matched_frames > 0
          && reportValue.counts.matched_frames < reportValue.counts.frames && reportValue.counts.strings > 0
          && <label><input type="checkbox" checked={Boolean(matchedOnly)} disabled={disabled || busy || !!acceptDisabledReason}
            onChange={(event) => {
              acceptedReport.current = null
              setPartialChoice({ report, enabled: event.target.checked })
            }} />Save matched tracking and keep unresolved groups for correction</label>}
        {matchedOnly && <p>This saves verified matches only. Unmatched and ambiguous groups remain unresolved. No electrical design is verified.</p>}
        <button ref={acceptButton} type="button" disabled={disabled || busy || !params || !!acceptDisabledReason
          || report?.version !== drawingVersion || report?.eligible !== true}
          aria-describedby={!params && !acceptDisabledReason ? acceptHint : undefined} onClick={accept}>{matchedOnly ? 'Save matched tracking' : 'Accept tracking labels'}</button>
      </section>}
      <p role="status" aria-live="polite" aria-atomic="true">{outcome?.drawingId === drawingId ? outcome.message : ''}</p>
    </section>
  )
}
