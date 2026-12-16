import RevitFootprint from './RevitFootprint.jsx'
import { drawingSeed } from './revitFootprint.js'
import { buildEmulatorDrawingSeed, objectPrompt, resolveInitialPick, resolvePromptPick } from './autoCadSeed.js'
import ProviderLimit, { providerFailure } from '../ProviderLimit.jsx'
import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { authHeaders, config, deleteAuthorStage, getAuthorStage, getAuthorStageSource, postReview, reviewContext, testRunAuthorStage, withdrawAuthorStage } from '../../api.js'
import { postMessage } from '../../converse.js'
import { track } from '../../telemetry.js'
import { announceCatalogPublication } from '../../lib/catalogPublications.js'
import { capabilityLabel } from './PlanCard.jsx'
import DeployTarget from './DeployTarget.jsx'
import './inlineAuthoring.css'

const notReported = 'Not reported'
const notApplicable = 'Not applicable'
const refusalNotes = new Map([
  ['approver_role_denied', 'Your account role cannot approve builds.'],
  ['self_approval_not_allowed', 'This account does not allow approving your own builds.'],
  ['tool_publication_disabled', 'Publishing is turned off for this account.'],
])
const stagedPollWindow = 30 * 60 * 1000
const string = (value) => typeof value === 'string' ? value : ''
const terminalPublicationStates = ['published', 'denied', 'superseded', 'rolled_back']
const closedPublicationStates = [...terminalPublicationStates, 'publishing']
const cadTargets = { branch: 'AutoCAD', archicad: 'Archicad' }
const isCanvasPick = field => Object.hasOwn(field, 'canvasPick')
const publishLabels = {
  rolled_back: 'Rolled back from your plugin catalog',
  superseded: 'Not published: another change was published first',
  denied: 'Not published: changes were requested',
  publishing: 'Publishing...',
  awaiting_approval: 'Waiting for approval',
}
// A superseded publish names its server reason; only reasons listed here replace the generic label.
const supersededReasonLabels = {
  branch_branch_version_conflict: 'Not published: this tool name and version is already published',
}
export function publishLabel(state, reasonCode) {
  const code = string(reasonCode)
  return (state === 'superseded' && Object.hasOwn(supersededReasonLabels, code) && supersededReasonLabels[code])
    || publishLabels[state]
}

// --- Staged package tool.json (leaf.host-run/v1, slice C4) ---
// The package download is a ZIP of `<slug>/<file>` entries, STORED or DEFLATE. This reader
// fails closed: bounded archive, bounded entry count, bounded tool.json, exactly one match.
const PACKAGE_ZIP_LIMIT = 8 * 1024 * 1024
const PACKAGE_ZIP_ENTRIES = 256
const TOOL_JSON_LIMIT = 256 * 1024
const PARAM_FIELD_LIMIT = 64
const PARAM_TEXT_LIMIT = 4096

function packageError(message) {
  const error = new Error(message)
  error.code = 'package_unreadable'
  return error
}

async function inflateRaw(bytes, limit) {
  if (typeof DecompressionStream !== 'function') throw packageError('deflate unsupported')
  const stream = new DecompressionStream('deflate-raw')
  const writer = stream.writable.getWriter()
  writer.write(bytes).catch(() => {})
  writer.close().catch(() => {})
  const reader = stream.readable.getReader()
  const chunks = []
  let total = 0
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    total += value.byteLength
    if (total > limit) {
      reader.cancel().catch(() => {})
      throw packageError('tool.json too large')
    }
    chunks.push(value)
  }
  const out = new Uint8Array(total)
  let at = 0
  for (const chunk of chunks) { out.set(chunk, at); at += chunk.byteLength }
  return out
}

export async function readPackageToolJson(buffer) {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer)
  if (bytes.byteLength < 22 || bytes.byteLength > PACKAGE_ZIP_LIMIT) throw packageError('bad archive size')
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  let end = -1
  for (let i = bytes.byteLength - 22; i >= Math.max(0, bytes.byteLength - 22 - 0xffff); i--) {
    if (view.getUint32(i, true) === 0x06054b50) { end = i; break }
  }
  if (end < 0) throw packageError('no end of central directory')
  const count = view.getUint16(end + 10, true)
  const dirSize = view.getUint32(end + 12, true)
  const dirOffset = view.getUint32(end + 16, true)
  if (count > PACKAGE_ZIP_ENTRIES || dirOffset + dirSize > end) throw packageError('bad central directory')
  const names = new TextDecoder('utf-8', { fatal: true })
  let found = null
  for (let i = 0, at = dirOffset; i < count; i++) {
    if (at + 46 > end || view.getUint32(at, true) !== 0x02014b50) throw packageError('bad central entry')
    const nameLength = view.getUint16(at + 28, true)
    const next = at + 46 + nameLength + view.getUint16(at + 30, true) + view.getUint16(at + 32, true)
    if (next > end) throw packageError('bad central entry')
    const name = names.decode(bytes.subarray(at + 46, at + 46 + nameLength))
    if (/^(?:[^/\\]+\/)?tool\.json$/.test(name)) {
      if (found) throw packageError('more than one tool.json')
      found = {
        method: view.getUint16(at + 10, true), compressed: view.getUint32(at + 20, true),
        size: view.getUint32(at + 24, true), local: view.getUint32(at + 42, true),
      }
    }
    at = next
  }
  if (!found) throw packageError('no tool.json')
  if (found.size > TOOL_JSON_LIMIT || found.compressed > PACKAGE_ZIP_LIMIT) throw packageError('tool.json too large')
  const local = found.local
  if (local + 30 > dirOffset || view.getUint32(local, true) !== 0x04034b50) throw packageError('bad local entry')
  const start = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true)
  if (start + found.compressed > dirOffset) throw packageError('bad local entry')
  const data = bytes.subarray(start, start + found.compressed)
  let raw
  if (found.method === 0) {
    if (found.compressed !== found.size) throw packageError('bad stored entry')
    raw = data
  } else if (found.method === 8) {
    raw = await inflateRaw(data, TOOL_JSON_LIMIT)
    if (raw.byteLength !== found.size) throw packageError('bad deflate entry')
  } else {
    throw packageError('unsupported compression')
  }
  const tool = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(raw))
  if (!tool || typeof tool !== 'object' || Array.isArray(tool)) throw packageError('tool.json is not an object')
  return tool
}

const paramTypes = new Set(['number', 'integer', 'boolean', 'string'])

function paramDefault(type, schema) {
  const declared = schema.default
  const match = typeof declared === 'undefined' && typeof schema.description === 'string'
    ? /\(default:?\s+([^)]{1,64})\)/i.exec(schema.description) : null
  const text = match ? match[1].trim().replace(/^["'`](.*)["'`]$/, '$1') : null
  if (type === 'boolean') {
    if (typeof declared === 'boolean') return declared
    if (text && /^(true|yes|on)$/i.test(text)) return true
    return false
  }
  if (type === 'number' || type === 'integer') {
    const value = typeof declared === 'number' ? declared : text != null ? Number(text) : NaN
    return Number.isFinite(value) && (type === 'number' || Number.isInteger(value)) ? String(value) : ''
  }
  const value = typeof declared === 'string' ? declared : text ?? ''
  return value.slice(0, PARAM_TEXT_LIMIT)
}

// tool.json `params` (a JSON Schema object) -> form fields. Unknown types are kept so a
// required one blocks the run instead of being silently dropped.
export function paramFields(tool) {
  const params = tool?.params
  const properties = params && typeof params === 'object' && !Array.isArray(params) ? params.properties : null
  if (properties == null) return []
  if (typeof properties !== 'object' || Array.isArray(properties)) throw packageError('params.properties is not an object')
  const required = new Set(Array.isArray(params.required) ? params.required.filter(name => typeof name === 'string') : [])
  const entries = Object.entries(properties)
  if (entries.length > PARAM_FIELD_LIMIT) throw packageError('too many params')
  return entries.map(([name, schema]) => {
    if (!/^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(name)) throw packageError('bad param name')
    const spec = schema && typeof schema === 'object' && !Array.isArray(schema) ? schema : {}
    const type = paramTypes.has(spec.type) ? spec.type : null
    return {
      name, type, required: required.has(name),
      description: string(spec.description).slice(0, 300),
      initial: type ? paramDefault(type, spec) : '',
    }
  })
}

// Form values -> the args object; returns { args } or { error } and never sends a partial set.
function paramArgs(fields, values) {
  const args = {}
  for (const field of fields) {
    const value = values[field.name]
    if (!field.type) {
      if (field.required) return { error: `${field.name} cannot be set in Studio yet.` }
      continue
    }
    if (field.type === 'boolean') { args[field.name] = value === true; continue }
    const text = typeof value === 'string' ? value.trim() : ''
    if (!text) {
      if (field.required) return { error: `Enter a value for ${field.name}.` }
      continue
    }
    if (field.type === 'string') { args[field.name] = text.slice(0, PARAM_TEXT_LIMIT); continue }
    const number = Number(text)
    if (!Number.isFinite(number) || (field.type === 'integer' && !Number.isInteger(number))) {
      return { error: `${field.name} must be ${field.type === 'integer' ? 'a whole number' : 'a number'}.` }
    }
    args[field.name] = number
  }
  return { args }
}

function hostRunNote(env) {
  if (!env) return ''
  const counts = env.result?.element_counts
  const summary = counts && typeof counts === 'object' && !Array.isArray(counts)
    ? Object.entries(counts).filter(([, n]) => Number.isInteger(n) && n >= 0).slice(0, 12)
      .map(([kind, n]) => `${n} ${kind}`).join(', ') : ''
  if (!env.ok) {
    const error = env.error
    return `Test run failed${typeof error === 'string' ? `: ${error.slice(0, 300)}`
      : string(error?.message) ? `: ${error.message.slice(0, 300)}` : ''}`
  }
  return ['Test run finished', summary].filter(Boolean).join(': ')
}

function useCardVisibility(ref) {
  const [inView, setInView] = useState(() => typeof IntersectionObserver === 'undefined')
  const [pageVisible, setPageVisible] = useState(() => !document.hidden)
  useEffect(() => {
    const visibility = () => setPageVisible(!document.hidden)
    document.addEventListener('visibilitychange', visibility)
    const observer = typeof IntersectionObserver === 'undefined' ? null
      : new IntersectionObserver(([entry]) => setInView(entry.isIntersecting))
    observer?.observe(ref.current)
    return () => {
      observer?.disconnect()
      document.removeEventListener('visibilitychange', visibility)
    }
  }, [ref])
  return inView && pageVisible
}

function diagnostic(value) {
  if (typeof value === 'string') return value
  const location = [string(value?.file), value?.line].filter(Boolean).join(':')
  return [string(value?.code), location, string(value?.message)].filter(Boolean).join(' ')
}

function resultLabel(report) {
  return string(report) || string(report?.status) || string(report?.decision)
    || (report?.ok === true ? 'passed' : report?.ok === false ? 'refused' : '')
}

function attemptLabel(attempt, { limit } = {}) {
  const diagnostics = Array.isArray(attempt.diagnostics) ? attempt.diagnostics.map(diagnostic).filter(Boolean) : []
  const status = resultLabel(attempt)
  const label = ['failed', 'compile_failed'].includes(status) ? 'did not compile' : status === 'accept' ? 'passed' : status
  const shown = limit == null ? diagnostics : diagnostics.slice(0, limit)
  if (shown.length < diagnostics.length) shown.push(`and ${diagnostics.length - shown.length} more`)
  const entities = attempt.source_decoded?.entities
  const decoded = Number.isInteger(entities) && entities >= 1 ? `, Studio decoded HTML escapes in the source (${entities})` : ''
  return `Attempt ${attempt.attempt}: ${[label || notReported, ...shown].join(', ')}${decoded}`
}

// The stage read reports the plugin's latest receipt as { last_event, at, plugin_version, diagnostics }.
const branchEvents = { synced: 'Synced', compile_failed: 'Compile · refused', ran: 'Ran', run_failed: 'Run failed' }

function branchSummary(report) {
  const lines = []
  const event = branchEvents[string(report?.last_event)]
  if (event) {
    const codes = Array.isArray(report.diagnostics) ? report.diagnostics.map(diagnostic).filter(Boolean) : []
    lines.push([event, ...codes].join(', '))
  }
  if (typeof report?.synced === 'boolean') lines.push(report.synced ? 'Synced' : 'Not synced')
  if (resultLabel(report?.compile)) lines.push(`Compile · ${resultLabel(report.compile)}`)
  const run = report?.ran === true ? 'Ran' : resultLabel(report?.run)
  const summary = string(report?.run?.summary || report?.summary)
  if (run || summary) lines.push([run, summary].filter(Boolean).join(' · '))
  return lines.join(' · ')
}

function ReceiptTime({ at }) {
  const date = new Date(at)
  return at && Number.isFinite(date.getTime()) ? <time dateTime={at}>
    {date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })}</time> : null
}

function ReceiptError({ error }) {
  return error ? <><code>{string(error.code)}</code>, {string(error.message)}</> : null
}

function AutoCADStatus({ report, published, publishedAt, lastPluginCheckAt }) {
  if (report?.arrived_at || report?.verify_failed || report?.last_run) {
    if (report.last_event === 'verify_failed' && report.verify_failed) return <>
      AutoCAD could not load it (<ReceiptTime at={report.verify_failed.at} />): <ReceiptError error={report.verify_failed.error} />
    </>
    const run = report.last_run
    if (run) {
      const drawing = string(run.drawing)
      const file = drawing.split(' | ')[0]
      const duration = Number.isInteger(run.duration_ms)
        ? run.duration_ms < 1000 ? `${run.duration_ms} ms` : `${(run.duration_ms / 1000).toFixed(1)} s` : ''
      return <>
        {run.outcome === 'ok' && report.arrived_at && <>Arrived in AutoCAD <ReceiptTime at={report.arrived_at} />. </>}
        Ran{file && <> on <span title={drawing}>{file}</span></>}: {string(run.outcome)}
        {run.outcome === 'ok' && duration && <> in {duration}</>} (<ReceiptTime at={run.at} />)
        {run.outcome === 'failed' && run.error && <>: <ReceiptError error={run.error} /></>}
      </>
    }
    if (report.arrived_at) return <>Arrived in AutoCAD <ReceiptTime at={report.arrived_at} />. Not run yet.</>
  }
  const legacy = branchSummary(report)
  if (legacy) return legacy
  if (!published) return 'Not deployed yet'
  const stamp = publishedAt == null ? NaN : new Date(publishedAt).getTime()
  if (!report && Date.parse(lastPluginCheckAt) > stamp) {
    return <>AutoCAD checked in at <ReceiptTime at={lastPluginCheckAt} />, no run yet</>
  }
  return !report && Number.isFinite(stamp) && Date.now() - stamp > 10 * 60 * 1000
    ? 'Not seen in AutoCAD yet. Check that the plugin is signed in to this workspace.'
    : 'Deployed. AutoCAD picks it up within a minute.'
}

function DecisionTime({ at }) {
  const date = new Date(at)
  return at && Number.isFinite(date.getTime()) ? <>, <time dateTime={date.toISOString()}>
    {date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit' })}</time></> : null
}

function reviewPlan(stage, proposal) {
  const reported = stage?.plan?.plan || stage?.plan
  for (const plan of [reported, proposal?.plan]) {
    if (string(plan?.summary) && Array.isArray(plan.behavior) && Array.isArray(plan.capabilities)) return plan
  }
  const manifest = stage?.result?.branch_package || stage?.result?.tool
  if (!string(manifest?.name) || !string(manifest.description) || !Array.isArray(manifest.capabilities)) return null
  return {
    title: [manifest.name, string(manifest.version)].filter(Boolean).join(' · '),
    summary: manifest.description,
    capabilities: manifest.capabilities,
    change_kind: stage.change_kind,
    target_tool_name: stage.target_tool_name || manifest.name,
  }
}

function ReviewDetails({ plan, files, source, loadingSource, compile }) {
  const capabilities = plan?.capabilities || []
  const risks = capabilities.filter((cap) => cap === 'drawing.write' || /^(file|network)/.test(cap)).map(capabilityLabel)
  if (plan?.change_kind === 'revise') risks.push(`Revises the existing tool ${plan.target_tool_name}`)
  const lines = source?.text ? source.text.replace(/\r?\n$/, '').split('\n').length : 0
  return <div className="inline-review-details">
    <p>{plan?.summary || 'Build context not reported'}</p>
    {plan?.behavior?.length > 0 && <ol>{plan.behavior.map((step, i) => <li key={i}>{step}</li>)}</ol>}
    <dl><dt>Files</dt><dd>{files.length ? files.join(', ') : notReported}</dd>
      <dt>Capabilities</dt><dd>{capabilities.map(capabilityLabel).join(', ') || notReported}</dd>
      <dt>Compile result</dt><dd>{compile || notReported}</dd>
      <dt>Source</dt><dd>{source ? <details>
        <summary>{source.path} · {lines} {lines === 1 ? 'line' : 'lines'}</summary>
        <pre><code>{source.text}</code></pre>
      </details> : loadingSource ? 'Reading source…' : 'source not available'}</dd>
      <dt>Risk</dt><dd>{risks.join(' · ') || (capabilities.length ? capabilities.join(', ') : notReported)}</dd>
    </dl>
  </div>
}

const RevitPreview = lazy(() => import('./RevitPreview.jsx'))

export default function AuthoringCard({ sessionId, changeSetId, proposal, disabled, active = true, stopped = false, sendTurn, onRetry,
  onHostTestResult, drawingFidelity = false, authorDrawing = null, selectedHandle = null }) {
  const card = useRef(null)
  const inView = useCardVisibility(card)
  const visible = active && inView
  const [stage, setStage] = useState(null)
  const [attempts, setAttempts] = useState([])
  const [context, setContext] = useState(null)
  const [source, setSource] = useState(null)
  const [decision, setDecision] = useState(null)
  const [editing, setEditing] = useState(false)
  const [comment, setComment] = useState('')
  const [busy, setBusy] = useState(false)
  const [retried, setRetried] = useState(false)
  const [targetRequests, setTargetRequests] = useState({})
  const targetRequestsStarted = useRef(new Set())
  const targetRequestInFlight = useRef(false)
  const [readingArchicadSource, setReadingArchicadSource] = useState(false)
  const [readError, setReadError] = useState('')
  const [reviewError, setReviewError] = useState('')
  const [actionError, setActionError] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [withdrawing, setWithdrawing] = useState(false)
  const [withdrawMessage, setWithdrawMessage] = useState('')
  const [withdrawClosed, setWithdrawClosed] = useState(false)
  const [confirmingDelete, setConfirmingDelete] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [deleteMessage, setDeleteMessage] = useState('')
  // Staged host package: tool.json params form and the Studio emulator test run.
  const [toolSpec, setToolSpec] = useState(null) // { commit, fields } | { commit, error }
  const [paramValues, setParamValues] = useState({})
  const [readingFootprint, setReadingFootprint] = useState(false)
  const [footprint, setFootprint] = useState({ enabled: false, width: '10', depth: '8' })
  const [hostRunBusy, setHostRunBusy] = useState(false)
  const [hostRun, setHostRun] = useState(null)
  const [hostRunError, setHostRunError] = useState('')
  const [pickNote, setPickNote] = useState('')
  const hostRunController = useRef(null)
  const pendingPick = useRef(null)
  const selectionVersion = useRef(0)
  const pollAfter = useRef(0)
  const pollUntil = useRef(Infinity)
  const publishedPollUntil = useRef(null)
  const pollStopped = useRef(false)
  const forceStageRead = useRef(false)
  const sawUnpublished = useRef(false)
  const announcedPublication = useRef(false)
  const refreshStage = () => {
    forceStageRead.current = true
    pollAfter.current = 0
    setRefresh(n => n + 1)
  }
  useEffect(() => {
    if (!stopped) return
    hostRunController.current?.abort()
    setWithdrawClosed(true)
    refreshStage()
  }, [stopped])
  const denied = context?.review?.decision === 'request_changes'
  useEffect(() => {
    if (!visible) return
    const controller = new AbortController()
    const { signal } = controller
    let timer
    const poll = async () => {
      if (!forceStageRead.current && (pollStopped.current || denied || Date.now() >= pollUntil.current)) return
      forceStageRead.current = false
      let delay = 2000
      try {
        const next = await getAuthorStage(changeSetId, signal)
        if (signal.aborted) return
        if (next?.change_set_id !== changeSetId || (next.receipt && next.receipt.change_set_id !== changeSetId)) {
          setStage(null)
          setReadError('The stage response did not match this build.')
          return
        }
        setReadError('')
        setStage(next)
        const reported = next.compile_attempts || next.compile?.attempts
        if (Array.isArray(reported)) setAttempts(previous => {
          const merged = new Map(previous.map(row => [row.attempt, row]))
          // The stage read numbers attempts as `n`; older reports used `attempt`.
          for (const row of reported) {
            const number = Number.isInteger(row?.attempt) ? row.attempt : row?.n
            if (Number.isInteger(number)) merged.set(number, { ...row, attempt: number })
          }
          return [...merged.values()].sort((a, b) => a.attempt - b.attempt)
        })
        const published = [next.status, next.publication?.state, decision?.status].includes('published')
        const awaitingRun = published && next.target === 'branch' && !next.branch?.last_run
        pollStopped.current = next.status === 'failed' || next.status === 'deleted' || denied || next.review?.decision === 'request_changes'
          || ((next.target === 'archicad' || next.target === 'revit') && next.status === 'staged')
          || ['denied', 'superseded', 'rolled_back'].includes(next.publication?.state)
          || [next.status, decision?.status].includes('denied')
          || (published && !awaitingRun)
        if (pollStopped.current) return
        if (awaitingRun) {
          if (publishedPollUntil.current == null) {
            const publishedAt = new Date(next.publication?.published_at ?? next.updated_at ?? Date.now()).getTime()
            const since = Number.isFinite(publishedAt) ? Math.min(Date.now(), publishedAt) : Date.now()
            publishedPollUntil.current = since + stagedPollWindow
          }
          pollUntil.current = publishedPollUntil.current
        } else if (next.status === 'staged') {
          const stagedAt = new Date(next.staged_at ?? next.updated_at ?? Date.now()).getTime()
          const since = Number.isFinite(stagedAt) ? Math.min(Date.now(), stagedAt) : Date.now()
          pollUntil.current = Math.min(pollUntil.current, since + stagedPollWindow)
        }
        delay = awaitingRun ? 15000 : Math.max(2000, Number(next.retry_after_ms) || 0)
      } catch (e) {
        if (signal.aborted) return
        setReadError('Could not read build status.')
        if ([401, 403, 404].includes(e.status)) return
      }
      pollAfter.current = Date.now() + delay
      if (pollAfter.current < pollUntil.current) timer = setTimeout(poll, delay)
    }
    const remaining = pollAfter.current - Date.now()
    if (remaining > 0) timer = setTimeout(poll, remaining)
    else void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [changeSetId, visible, denied, decision, refresh])

  const receipt = stage?.receipt
  const reportedReview = stage?.review?.decision
  const reportedPublication = stage?.publication?.state
  const packageHost = [stage?.target, stage?.plan?.target, receipt?.target, proposal?.plan?.target]
    .find(target => target === 'archicad' || target === 'revit')
  const packageBuild = !!packageHost
  const autoCad = drawingFidelity && !packageBuild &&
    [stage?.target, stage?.plan?.target, receipt?.target, stage?.plan?.plan?.target, proposal?.plan?.target]
      .find(Boolean) === 'branch'
  const packageLabel = autoCad ? 'AutoCAD' : packageHost === 'revit' ? 'Revit' : 'Archicad'
  const model = autoCad ? authorDrawing : null
  const pick = autoCad ? selectedHandle : null
  const runStage = autoCad ? stage?.status : null
  useLayoutEffect(() => {
    hostRunController.current?.abort()
    hostRunController.current = null
    pendingPick.current = null
    setHostRunBusy(false)
    setHostRun(null)
    setHostRunError('')
    setPickNote('')
  }, [changeSetId, receipt?.staged_commit, paramValues, footprint, model, runStage])
  // Abort any in-flight test run on unmount without cancelling runs on canvas pick changes.
  useLayoutEffect(() => () => {
    hostRunController.current?.abort()
    hostRunController.current = null
  }, [])
  // Count canvas selection changes so each prompt requires a pick made after that prompt arrived.
  useLayoutEffect(() => {
    selectionVersion.current += 1
  }, [pick])
  useEffect(() => {
    if (!visible || !receipt?.staged_commit || decision || packageBuild) return
    const controller = new AbortController()
    const { signal } = controller
    const read = async () => {
      setContext(null)
      setSource(null)
      try {
        const view = await reviewContext(changeSetId, signal)
        if (signal.aborted) return
        setContext({ ...view, commit: receipt.staged_commit })
        setReviewError('')
        if (view?.viewer_may_approve === true && !view.review && !reportedReview
          && !closedPublicationStates.includes(reportedPublication)) {
          const file = await getAuthorStageSource(changeSetId, receipt.staged_commit, signal).catch(() => null)
          if (signal.aborted) return
          setSource({ commit: receipt.staged_commit, file })
        }
      } catch {
        if (!signal.aborted) {
          setContext(null)
          setReviewError('Could not read review status.')
        }
      }
    }
    void read()
    return () => controller.abort()
  }, [changeSetId, receipt?.staged_commit, visible, decision, refresh, reportedReview, reportedPublication, packageBuild])

  const plan = reviewPlan(stage, proposal)
  const branchBuild = plan?.target === 'branch' || stage?.target === 'branch'
  // A Studio build is a Python tool that runs only in Studio; AutoCAD syncs Branch packages only.
  const studioBuild = !branchBuild && !packageBuild
    && [stage?.target, stage?.plan?.target, plan?.target, proposal?.plan?.target].includes('studio')
  const startedAt = Date.parse(stage?.stage_started_at)
  const elapsed = Date.now() - startedAt
  const runningLabel = Number.isFinite(startedAt) && elapsed >= 0
    ? `Building, ${elapsed < 60000 ? 'under 1' : Math.floor(elapsed / 60000)} min so far (usually 6 to 10)`
    : 'Building (usually 6 to 10 min)'
  const review = decision || (reportedReview ? stage.review : context?.review)
  const mayApprove = context?.viewer_may_approve === true && context.commit === receipt?.staged_commit
    && !review && !!receipt?.catalog_digest && !closedPublicationStates.includes(reportedPublication)
    && !['published', 'denied'].includes(stage?.status)
  const awaitingApprover = context?.viewer_may_approve === false && context.commit === receipt?.staged_commit
    && !review && !!receipt?.catalog_digest && !closedPublicationStates.includes(reportedPublication)
    && !['published', 'denied'].includes(stage?.status)
  const refusalNote = refusalNotes.get(context?.refusal_reason_code) || ''
  const sourceReady = !!source && source.commit === receipt?.staged_commit
  const approvalReady = Boolean(plan && sourceReady)
  const self = context?.approval_kind_if_approved === 'self'
  const latest = attempts.at(-1)
  const cadBuild = branchBuild || packageBuild
  const compile = latest ? attemptLabel(latest) : cadBuild ? '' : notApplicable
  const files = receipt?.package_files || stage?.result?.package_files || [stage?.result?.tool?.entry].filter(Boolean)
  const publicationState = terminalPublicationStates.includes(reportedPublication) ? reportedPublication
    : decision?.status === 'published' ? 'published' : reportedPublication || decision?.status || stage?.status
  const publication = reportedPublication === 'published' ? stage.publication : decision
  const packageDigest = string(publication?.package_digest)
  const packageVersion = string(publication?.version)
  const validPackage = packageDigest.length === 64 && /^[0-9a-f]{64}$/.test(packageDigest)
    && packageVersion.trim() === packageVersion && /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(packageVersion)
  const failedCompile = ['refused', 'failed', 'compile_failed'].includes(resultLabel(latest))
    || /compile/.test(string(stage?.error?.reason_code))
  const published = !packageBuild && publicationState === 'published'
  // Tell the catalog owners (App, ToolCast) when this card sees the tool reach
  // the catalog, so the "/" picker lists it without a page reload. Only a
  // publication watched here, or one younger than the poll window, counts: an
  // old published card replayed from history must not refetch the catalog.
  const publishedAt = Date.parse(publication?.published_at ?? publication?.decided_at ?? stage?.updated_at)
  useEffect(() => {
    if (!stage || announcedPublication.current) return
    if (!published) {
      sawUnpublished.current = true
      return
    }
    const recent = Number.isFinite(publishedAt) && Date.now() - publishedAt < stagedPollWindow
    if (!sawUnpublished.current && !recent) return
    announcedPublication.current = true
    announceCatalogPublication({ sessionId, changeSetId })
  }, [stage, published, publishedAt, sessionId, changeSetId])
  const autoCADRow = lastPluginCheckAt => <>
    <dt>AutoCAD</dt><dd><AutoCADStatus report={stage?.branch} published={published}
      publishedAt={publication?.published_at ?? stage?.updated_at} lastPluginCheckAt={lastPluginCheckAt} /></dd>
  </>
  // A self approval is a one-click deploy: approving publishes the tool to the tenant catalog.
  const selfDeploy = review
    ? review.decision === 'approve' && (review.approval_kind === 'self' || (!!decision && self))
    : mayApprove && self
  const checksPassed = approvalReady && !failedCompile && stage?.status !== 'failed'
  const decide = async (choice) => {
    if (!visible || !mayApprove || busy || (choice === 'approve' && !approvalReady)) return
    setBusy(true)
    setActionError('')
    try {
      const result = await postReview({ change_set_id: changeSetId, staged_commit: receipt.staged_commit,
        catalog_digest: receipt.catalog_digest, decision: choice,
        ...(choice === 'request_changes' && comment.trim() ? { comment: comment.trim() } : {}) })
      if (result?.change_set_id !== changeSetId || result.decision !== choice) throw new Error()
      setDecision(result)
      refreshStage()
      track('review.decided', { decision: choice,
        approval_kind: ['self', 'independent'].includes(result.approval_kind) ? result.approval_kind : undefined })
    } catch (e) {
      setActionError(e.secretRefused ? e.message : 'Could not complete the review. Check the current decision and try again.')
      setContext(null)
      refreshStage()
    } finally {
      setBusy(false)
    }
  }
  const limit = providerFailure({ body: stage })
  const retry = async () => {
    if (busy || retried || disabled) return
    setBusy(true)
    setActionError('')
    try {
      // Plan approvals are single use. A retry requires the same plan digest
      // and a fresh confirmation, even though it names the failed change set.
      const retryTarget = JSON.stringify({ retry_of_change_set_id: changeSetId })
      const text = `Try the same build again. Re-propose the same build plan unchanged for approval, then retry author_tool with the new plan_confirmation_id and ${retryTarget}.`
      const result = await (sendTurn ? sendTurn(text) : postMessage(sessionId, { text }))
      setRetried(true)
      if (result?.turn_id) onRetry?.(result.turn_id)
    } catch (e) {
      setActionError(e.secretRefused ? e.message : 'Could not send the retry. Try again.')
    } finally {
      setBusy(false)
    }
  }
  const requestTarget = async target => {
    if (busy || disabled || targetRequestInFlight.current || targetRequestsStarted.current.has(target)) return
    targetRequestInFlight.current = true
    targetRequestsStarted.current.add(target)
    setBusy(true)
    setTargetRequests(previous => ({ ...previous, [target]: 'sending' }))
    setActionError('')
    const host = cadTargets[target]
    const approvedPlan = stage?.plan?.plan ?? stage?.plan
    const changeKind = approvedPlan?.change_kind ?? plan?.change_kind
    const inputs = approvedPlan?.inputs ?? plan?.inputs ?? proposal?.plan?.inputs
    const needsCreatePlan = target === 'archicad'
      && (changeKind === 'revise' || (Array.isArray(inputs) && inputs.some(input => input?.type === 'pick')))
    const text = needsCreatePlan
      ? 'Build the same tool for Archicad. Propose a new create plan with target "archicad", using the current selection where appropriate in place of pick inputs, for approval, then build it.'
      : `Build the same tool for ${host}. Re-propose this build plan unchanged except target "${target}", for approval, then build it.`
    try {
      const result = await (sendTurn ? sendTurn(text) : postMessage(sessionId, { text }))
      setTargetRequests(previous => ({ ...previous, [target]: 'requested' }))
      if (result?.turn_id) onRetry?.(result.turn_id)
      track(target === 'branch' ? 'build.autocad_requested' : 'build.archicad_requested')
    } catch (e) {
      targetRequestsStarted.current.delete(target)
      setTargetRequests(previous => ({ ...previous, [target]: undefined }))
      setActionError(e.secretRefused ? e.message : `Could not send the ${host} build request. Try again.`)
    } finally {
      targetRequestInFlight.current = false
      setBusy(false)
    }
  }
  const stagedPackageName = string(stage?.result?.branch_package?.name)
    || string(receipt?.package_path).split('/').at(-1)
  const stageArtifactPath = `/api/author/stages/${encodeURIComponent(changeSetId)}`
  const viewArchicadSource = async event => {
    event.preventDefault()
    if (readingArchicadSource) return
    setReadingArchicadSource(true)
    setActionError('')
    try {
      const file = await getAuthorStageSource(changeSetId, receipt.staged_commit)
      if (!file) throw new Error()
      setSource({ commit: receipt.staged_commit, file })
    } catch {
      setActionError(`Could not read the ${packageLabel} source. Try again.`)
    } finally {
      setReadingArchicadSource(false)
    }
  }
  const downloadArchicadPackage = async event => {
    event.preventDefault()
    setActionError('')
    try {
      const response = await fetch(`${config.apiBase}${stageArtifactPath}?view=package`, {
        headers: { 'X-Tenant-Id': config.tenant, ...authHeaders() }, cache: 'no-store', redirect: 'error',
      })
      if (!response.ok || response.headers.get('X-Leaf-Source-Commit') !== receipt.staged_commit) throw new Error()
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = url
      link.download = `${stagedPackageName}.zip`
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 0)
    } catch {
      setActionError(`Could not download the ${packageLabel} package. Try again.`)
    }
  }
  const stagedCommit = receipt?.staged_commit
  useEffect(() => {
    setFootprint({ enabled: false, width: '10', depth: '8' })
    setReadingFootprint(false)
  }, [changeSetId, stagedCommit])
  const hostTestable = (packageBuild || autoCad) && stage?.status === 'staged' && !!stagedCommit
  useEffect(() => {
    if (!visible || !hostTestable || toolSpec?.commit === stagedCommit) return
    const controller = new AbortController()
    const { signal } = controller
    const read = async () => {
      try {
        const response = await fetch(`${config.apiBase}${stageArtifactPath}?view=package`, {
          headers: { 'X-Tenant-Id': config.tenant, ...authHeaders() }, cache: 'no-store', redirect: 'error', signal,
        })
        if (!response.ok || response.headers.get('X-Leaf-Source-Commit') !== stagedCommit) throw new Error()
        const declared = Number(response.headers.get('Content-Length'))
        if (Number.isFinite(declared) && declared > PACKAGE_ZIP_LIMIT) throw new Error()
        const tool = await readPackageToolJson(await response.arrayBuffer())
        const fields = paramFields(tool)
        if (autoCad) {
          for (const field of fields) {
            if (field.name === '__prompts') throw packageError('reserved prompt input')
            const property = tool.params.properties[field.name]
            if (property && Object.hasOwn(property, 'x-leaf-pick')) field.canvasPick = property['x-leaf-pick']
          }
        }
        if (signal.aborted) return
        setToolSpec({ commit: stagedCommit, fields })
        setParamValues(Object.fromEntries(fields.filter(field => field.type).map(field => [field.name, field.initial])))
      } catch {
        if (!signal.aborted) setToolSpec({ commit: stagedCommit, error: true })
      }
    }
    void read()
    return () => controller.abort()
  }, [visible, hostTestable, stagedCommit, stageArtifactPath, toolSpec?.commit, autoCad])
  // Before the stage read both commits are undefined, so the match alone does not prove a spec exists.
  const currentToolSpec = toolSpec && stagedCommit && toolSpec.commit === stagedCommit ? toolSpec : null
  const toolFields = Array.isArray(currentToolSpec?.fields) ? currentToolSpec.fields : null
  const testInStudio = async event => {
    event.preventDefault()
    if (hostRunBusy || hostRunController.current || readingFootprint || !toolFields || !hostTestable) return
    const pending = pendingPick.current
    const pickFields = toolFields.filter(isCanvasPick)
    const pickField = pickFields[0]
    let seed
    let original = null
    let omittedNote = ''
    let answerHandle = null
    if (autoCad) {
      if (pickFields.length > 1) {
        setPickNote('')
        setHostRunError('Studio can fill only one canvas pick input. This tool has multiple pick inputs. Test it in AutoCAD.')
        return
      }
      try {
        seed = buildEmulatorDrawingSeed(model?.intake, model?.visibleLayers)
        if (pending) {
          // Revalidate the original initial binding without applying its type filter to later prompts.
          original = resolveInitialPick(seed, pending.original, pickField).handle
          omittedNote = pending.omittedNote
          if (selectionVersion.current === pending.promptSelectionVersion) {
            setHostRunError('Select a visible model object on the canvas, then choose Test in Studio again.')
            return
          }
          answerHandle = resolvePromptPick(seed, pick)
        } else {
          const resolved = resolveInitialPick(seed, pick, pickField)
          original = resolved.handle
          omittedNote = resolved.note
        }
      } catch (e) {
        if (!pending) setPickNote('')
        setHostRunError(e.message)
        return
      }
      if (pending && !answerHandle) {
        setHostRunError('Select a visible model object on the canvas, then choose Test in Studio again.')
        return
      }
    }
    if (packageHost === 'revit' && footprint.enabled) {
      try { seed = drawingSeed(footprint) } catch (e) {
        setHostRunError(e.message)
        return
      }
    }
    const values = { ...paramValues }
    if (pickField) values[pickField.name] = original ?? ''
    const built = paramArgs(toolFields, values)
    if (built.error) {
      setPickNote('')
      setHostRunError(built.error)
      return
    }
    const controller = new AbortController()
    hostRunController.current = controller
    setHostRunBusy(true)
    setHostRunError('')
    setPickNote(omittedNote)
    setHostRun(null)
    try {
      const answers = { ...pending?.answers }
      const implied = original && (!pickField || pickField.canvasPick.implied) ? [original] : []
      if (pending) {
        const { index, kind } = pending.prompt
        answers[index] = kind === 'selection' ? [answerHandle] : answerHandle
      }
      const prompts = { ...(implied.length ? { implied } : {}), ...answers }
      const args = autoCad && Object.keys(prompts).length
        ? { ...built.args, __prompts: prompts } : built.args
      const env = autoCad ? await testRunAuthorStage(changeSetId, args, controller.signal, seed, true)
        : await testRunAuthorStage(changeSetId, built.args, controller.signal, seed)
      if (controller.signal.aborted) return
      const prompt = autoCad && objectPrompt(env, answers)
      if (prompt) {
        pendingPick.current = {
          answers,
          original,
          omittedNote,
          prompt,
          promptSelectionVersion: selectionVersion.current,
        }
        setHostRunError([string(prompt.message).slice(0, 300),
          'Select a model object on the canvas, then choose Test in Studio again.'].filter(Boolean).join(' '))
        return
      }
      pendingPick.current = null
      if (autoCad && env.result?.error_code === 'prompt_required') {
        setHostRunError('Studio cannot answer this prompt. Run the tool in AutoCAD.')
        return
      }
      setHostRun(env)
      onHostTestResult?.(env)
      track('build.host_test_run', { ok: env.ok === true })
    } catch (e) {
      if (controller.signal.aborted) return
      setHostRunError(e.status === 429 ? 'Too many test runs. Try again in a minute.'
        : 'Could not run the tool in Studio. Try again.')
    } finally {
      if (hostRunController.current === controller) {
        hostRunController.current = null
        setHostRunBusy(false)
      }
    }
  }
  const queue = stage?.status === 'queued' && stage.queue && typeof stage.queue === 'object'
    && !Array.isArray(stage.queue) && Number.isInteger(stage.queue.ahead) && stage.queue.ahead >= 0 ? stage.queue : null
  const waiting = queue ? `Waiting, ${queue.ahead === 0 ? 'next in line' : `${queue.ahead} ahead`}${
    Number.isInteger(queue.estimated_wait_s) && queue.estimated_wait_s > 0
      ? ` · about ${Math.max(1, Math.ceil(queue.estimated_wait_s / 60))} min` : ''}` : ''
  const withdraw = async () => {
    if (withdrawing || withdrawClosed || stage?.status !== 'queued' || stage.withdrawable !== true) return
    setWithdrawing(true)
    setWithdrawMessage('')
    track('build.withdraw_clicked')
    try {
      const result = await withdrawAuthorStage(changeSetId)
      if (result.withdrawn) refreshStage()
      else {
        setWithdrawMessage(result.revoked ? 'Stopped. It will not start again.' : 'This build can no longer be withdrawn.')
        setWithdrawClosed(true)
      }
    } catch {
      setWithdrawMessage('Could not withdraw. Try again.')
    } finally {
      setWithdrawing(false)
    }
  }
  const deleteBuild = async () => {
    if (deleting || stage?.status !== 'staged' || stage.deletable !== true || published) return
    setDeleting(true)
    setDeleteMessage('')
    track('build.delete_clicked')
    try {
      await deleteAuthorStage(changeSetId)
      setConfirmingDelete(false)
      refreshStage()
    } catch (e) {
      const reason = e?.body?.reason_code
      setDeleteMessage(reason === 'tool_published' || reason === 'tool_publication_pending'
        ? 'This tool is published or being published, so it cannot be deleted.'
        : reason === 'tool_in_use' ? 'A project still uses this tool version. Switch the project to another version first.'
          : e?.status === 403 ? 'Only an account owner or editor can delete a tool.'
            : 'Could not delete. Try again.')
    } finally {
      setDeleting(false)
    }
  }
  if (stage?.status === 'deleted') {
    return <section ref={card} className="inline-authoring" aria-label="Tool authoring" data-converse-role="authoring">
      <h4>{plan?.title || 'Tool build'}</h4>
      <dl className="inline-build-rows"><dt>Build</dt><dd>Deleted. It was never published.</dd></dl>
    </section>
  }
  return <section ref={card} className="inline-authoring" aria-label="Tool authoring" data-converse-role="authoring">
    <h4>{plan?.title || 'Tool build'}</h4>
    <dl className="inline-build-rows">
      <dt>Build</dt><dd>{stopped && (!stage || ['queued', 'running'].includes(stage.status)) ? 'Stopped'
        : stage?.status === 'running' ? <><span className="dot live pulse" aria-hidden="true" /> {runningLabel}
        <p>Claude is writing the C# and Studio is compiling it.</p></>
        : stage?.status === 'queued' ? 'Waiting to start' : ['staged', 'published'].includes(stage?.status) ? 'Built'
          : stage?.status === 'failed' ? 'Failed' : string(stage?.status) || notReported}
        {!stopped && waiting && <p>{waiting}</p>}
        {!stopped && stage?.status === 'queued' && stage.withdrawable === true && !withdrawClosed
          && <button type="button" className="chip-neutral" disabled={withdrawing} onClick={withdraw}>Withdraw</button>}
        {withdrawMessage && <p>{withdrawMessage}</p>}
        {stage?.status === 'staged' && stage.deletable === true && !published && (confirmingDelete
          ? <div className="inline-actions" role="group" aria-label="Confirm delete">
            <p>Delete this built tool? It has not been published. This cannot be undone.</p>
            <button type="button" className="chip-act" disabled={deleting} onClick={deleteBuild}>
              {deleting ? 'Deleting...' : 'Delete tool'}</button>
            <button type="button" className="chip-neutral" disabled={deleting}
              onClick={() => { setConfirmingDelete(false); setDeleteMessage('') }}>Cancel</button>
          </div>
          : <button type="button" className="chip-neutral" onClick={() => setConfirmingDelete(true)}>Delete</button>)}
        {deleteMessage && <p role="alert">{deleteMessage}</p>}
        {stage?.status === 'failed' && limit && <ProviderLimit key={changeSetId} limit={limit}
          disabled={busy || retried || disabled || !active} onRetry={retry} />}
        {stage?.status === 'failed' && !limit && <p>{string(stage.error?.message) || `This build did not finish${string(stage.error?.reason_code) ? ` (${stage.error.reason_code})` : ''}.`}</p>}</dd>
      <dt>Compile</dt><dd>{attempts.length > 0 && <ul>{attempts.map(row => <li key={row.attempt} title={attemptLabel(row)}>{attemptLabel(row, { limit: 3 })}</li>)}</ul>}
        {!attempts.length && (!cadBuild ? notApplicable : ['queued', 'running'].includes(stage?.status) ? 'Not yet' : notReported)}
        {stage?.status === 'failed' && (limit || failedCompile || stage.error?.retryable === true) && <div><p>Trying again uses one of your daily builds. Approve the same plan again to start.</p>
          <button type="button" className="chip-neutral" disabled={busy || retried || disabled} onClick={retry}>
            {retried ? 'Retry requested' : 'Try the build again'}</button></div>}</dd>
      {!packageBuild && <>
      <dt>{selfDeploy ? 'Deploy' : 'Review'}</dt><dd>{selfDeploy ? review ? <p>
        {published ? <>{studioBuild ? 'Added to your Studio tools' : 'Deployed to AutoCAD'}<DecisionTime at={publication?.published_at ?? review.decided_at} /></>
          : publicationState === 'rolled_back' ? 'Rolled back'
            : ['superseded', 'denied'].includes(publicationState) ? (studioBuild ? 'Not added' : 'Not deployed')
              : studioBuild ? 'Adding to your Studio tools...' : 'Deploying to AutoCAD...'}</p> : <>
        {checksPassed ? <div className="inline-deploy-block">
          {branchBuild && !autoCad && <p className="inline-note">It compiled. It has not run on a drawing yet. Its first run is in AutoCAD.</p>}
          <div className="inline-actions">
            <button type="button" className="chip-act" disabled={busy || !visible}
              onClick={() => { track('deploy.clicked'); void decide('approve') }}>
              {studioBuild ? (busy ? 'Adding...' : 'Add to Studio tools') : (busy ? 'Deploying...' : 'Deploy to AutoCAD')}</button>
          </div>
        </div> : <p>{branchBuild ? 'Deploy is available once it compiles. It has not run on a drawing yet.'
          : studioBuild ? 'Adding is available once the checks pass.' : 'Deploy is available once the checks pass.'}</p>}
        <details><summary>What will be deployed</summary>
          <ReviewDetails plan={plan} files={files} source={sourceReady && source.file} loadingSource={!sourceReady} compile={compile} />
        </details></> : review ? <p>
        {review.decision === 'approve' ? 'Approved' : 'Changes requested'} by {decision
          ? `you (${review.approver_role})` : review.approver_role}<DecisionTime at={review.decided_at} />
      </p> : mayApprove ? <>
        <ReviewDetails plan={plan} files={files} source={sourceReady && source.file} loadingSource={!sourceReady} compile={compile} />
        <div className="inline-actions">
          <button type="button" className="chip-neutral" disabled={busy} aria-expanded={editing}
            onClick={() => setEditing(!editing)}>Request changes</button>
          <button type="button" className="chip-act" disabled={busy || !approvalReady || !visible} onClick={() => decide('approve')}>
            Approve</button>
          {editing && <div className="inline-comment"><label>Review comment<textarea maxLength={500} value={comment} disabled={busy}
            onChange={e => setComment(e.target.value)} /></label>
            <div className="inline-actions">
              <button type="button" className="chip-act" disabled={busy || !comment.trim()}
                onClick={() => decide('request_changes')}>Send change request</button>
            </div></div>}
        </div></> : awaitingApprover ? <>Waiting for an account owner or reviewer{refusalNote && <p>{refusalNote}</p>}</>
          : ['queued', 'running'].includes(stage?.status) ? 'Not yet' : notReported}</dd>
      <dt>Publish</dt><dd>{published
        ? <>{studioBuild ? 'Published to your Studio tools' : 'Published to your plugin catalog'}<DecisionTime at={publication?.published_at ?? decision?.decided_at
          ?? (stage?.status === 'published' ? stage.updated_at : null)} />
          {validPackage && <span title={packageDigest}> · v{packageVersion} · {packageDigest.slice(0, 12)}{' '}
            <button type="button" className="chip-neutral" aria-label="Copy package digest" title={packageDigest}
              onClick={() => navigator.clipboard?.writeText(packageDigest)?.catch(() => {})}>Copy</button>
          </span>}</>
        : studioBuild && publicationState === 'rolled_back' ? 'Rolled back from your Studio tools'
          : publishLabel(publicationState, stage?.publication?.reason_code)
          || (['queued', 'running', 'staged'].includes(stage?.status) ? 'Not yet' : notReported)}</dd>
      {studioBuild ? <><dt>AutoCAD</dt><dd>Runs in Studio. AutoCAD needs its own build.</dd></>
        : published ? <DeployTarget renderAutoCADRow={autoCADRow} /> : autoCADRow()}
      </>}
      {packageBuild && stage?.status === 'staged' && receipt?.staged_commit && stagedPackageName && <>
        <dt>{packageLabel} package</dt><dd>{stagedPackageName}
          <div className="inline-actions">
            <a href={`${stageArtifactPath}?view=source`} onClick={viewArchicadSource}>View source</a>
            <a href={`${stageArtifactPath}?view=package`} onClick={downloadArchicadPackage}>Download {packageLabel} package</a>
          </div>
          {readingArchicadSource && <p>Reading source…</p>}
          {sourceReady && source.file && <pre><code>{source.file.text}</code></pre>}
        </dd>
      </>}
      {hostTestable && (autoCad || stagedPackageName) && <>
        <dt>Try it</dt><dd>
          {toolFields ? <form className="inline-host-run" aria-label="Tool inputs" noValidate onSubmit={testInStudio}>
            {packageHost === 'revit' && <RevitFootprint key={stagedCommit} footprint={footprint}
              setFootprint={setFootprint} fields={toolFields} values={paramValues} setValues={setParamValues}
              busy={hostRunBusy || readingFootprint} setReading={setReadingFootprint} />}
            {toolFields.filter(field => !isCanvasPick(field)).map(field => field.type === 'boolean'
              ? <label key={field.name} title={field.description || undefined}>
                <input type="checkbox" name={field.name} checked={paramValues[field.name] === true} disabled={hostRunBusy || readingFootprint}
                  onChange={e => setParamValues(previous => ({ ...previous, [field.name]: e.target.checked }))} /> {field.name}
              </label>
              : field.type ? <label key={field.name} title={field.description || undefined}>{field.name}
                <input type={field.type === 'string' ? 'text' : 'number'} name={field.name}
                  step={field.type === 'integer' ? 1 : 'any'} required={field.required} disabled={hostRunBusy || readingFootprint}
                  maxLength={field.type === 'string' ? PARAM_TEXT_LIMIT : undefined}
                  value={typeof paramValues[field.name] === 'string' ? paramValues[field.name] : ''}
                  onChange={e => setParamValues(previous => ({ ...previous, [field.name]: e.target.value }))} />
              </label>
                : <p key={field.name}>{field.name}: set in {packageLabel}{field.required ? ' (required)' : ''}</p>)}
            <div className="inline-actions">
              <button type="submit" className="chip-act" disabled={hostRunBusy || readingFootprint}>
                {hostRunBusy ? 'Testing...' : 'Test in Studio'}</button>
              {!autoCad && <button type="button" className="chip-neutral" onClick={downloadArchicadPackage}>Run in {packageLabel}</button>}
            </div>
          </form> : currentToolSpec?.error ?<p>Could not read the tool's inputs.{' '}
            <button type="button" className="chip-neutral" onClick={() => setToolSpec(null)}>Read again</button></p>
            : <p>Reading the tool's inputs…</p>}
          {pickNote && <p className="inline-note">{pickNote}</p>}
          {hostRun?.result?.emulated === true && <p className="inline-note">Ran in Studio's {packageLabel} emulator</p>}
          {hostRun && <p role="status">{hostRunNote(hostRun)}</p>}
          {packageHost === 'revit' && hostRun?.ok && hostRun.result?.host === 'revit' &&
            hostRun.result.emulated === true && hostRun.result.delta &&
            <Suspense fallback={<p>Loading 3D preview...</p>}>
              <RevitPreview delta={hostRun.result.delta} />
            </Suspense>}
          {hostRunError && <p className="inline-alert" role="alert">{hostRunError}</p>}
        </dd>
      </>}
    </dl>
    {studioBuild && (['staged', 'published'].includes(stage?.status) || published) && <div className="inline-actions">
      <p>Each build requires a new plan approval.</p>
      {Object.entries(cadTargets).map(([target, host]) => <button key={target} type="button" className="chip-neutral"
        disabled={busy || !!targetRequests[target] || disabled} onClick={() => requestTarget(target)}>
        {targetRequests[target] === 'requested' ? `${host} build requested` : `Build it for ${host}`}</button>)}
    </div>}
    {cadBuild && ['staged', 'published'].includes(stage?.status) && Array.isArray(plan?.acceptance) && plan.acceptance.length > 0
      && <details className="inline-review-details"><summary>What to check after you run it</summary>
        <ul>{plan.acceptance.map((check, i) => <li key={i}>{check}</li>)}</ul></details>}
    {(readError || reviewError) && <p className="inline-alert" role="alert">{readError || reviewError} <button type="button" className="chip-neutral"
      onClick={refreshStage}>Check again</button></p>}
    {actionError && <p className="inline-alert" role="alert">{actionError}</p>}
  </section>
}
