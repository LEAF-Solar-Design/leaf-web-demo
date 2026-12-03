import { lazy, memo, Suspense, useCallback, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { registry, withTools } from './registry.js'
import { fetchLabTools } from './toolNodes.js'
import { addBlock, pipeId, validateGraph } from './graphDoc.js'
import { authHeaders, config } from '../../api.js'
import { subscribeBeforeLogout, subscribeTokenStored } from '../../auth.js'
import { authorityKey, serviceScope, serviceState } from '../../lib/serviceAuthSession.js'
import { fetchWithBudget } from '../../fetchBudget.js'
import { createHostProvider } from '../host/hostProvider.js'
import { evidenceFor } from '../code/hostEvidence.js'
import { validateResidency } from '../host/hostResidency.js'
import { createStudioSources, evaluateGraph, runtimeValue, sourceAge } from '../runtime/index.js'
import LabSaveBar from '../history/LabSaveBar.jsx'
import { labArtifactsClient } from '../history/labArtifactsClient.js'
import AfterSavePanel from '../history/AfterSavePanel.jsx'
import { createAfterSaveClient } from '../history/afterSaveClient.js'
import { canonicalJSON } from '../contract.js'
import { forgetRunReceipt, labValueStore, readRunReceipts, rememberRunReceipt, terminalState, useBlockValue, useRun, useRunStatus } from '../runs/valueStore.js'
import { discoverRuns, newSubmissionId, openRunStream, submitRun } from '../runs/runStream.js'
import RevisionRunAccounting from '../runs/RevisionRunAccounting.jsx'
import { formatLabRoute } from '../labRoute.js'
import { readController } from '../changes/controller.js'
import TestsKeepersRail from '../changes/TestsKeepersRail.jsx'
import { sentence } from '../honesty.js'

// Both mounts pass the values returned by useLiveGraph to LiveValues. Keep
// their display context out of the values and the proposal document itself.
const displayContexts = new WeakMap()

const wallTime = () => Date.now()
const corpusOptionLabel = item => `${item.name} · ${item.sha256.slice(0, 8)}`
// Display partition only. The server verifies authority on every request.
function runAccount() {
  if (serviceState().mode) return serviceScope()
  try {
    const token = authHeaders().Authorization?.split(' ')[1]
    const payload = token?.split('.')[1]
    return payload ? JSON.parse(atob(payload.replaceAll('-', '+').replaceAll('_', '/'))).sub || null : null
  } catch { return null }
}
const tick = () => performance.now()
const projectFor = graph => graph?.blocks.map(block => block.settings?.project_id || block.settings?.drawing?.project_id).find(Boolean) || ''
const summary = value => value.error?.code === 'runs_on_bot' ? sentence('runs_on_bot')
  : value.error?.code === 'browser-execution-refused' ? 'Blocked in browser' : value.error ? `Error: ${String(value.error.code || 'unavailable').replaceAll('_', ' ').replaceAll('-', ' ')}`
  : value.data === null ? 'null' : Array.isArray(value.data) ? `${value.data.length} rows`
    : typeof value.data === 'number' ? String(value.data) : 'text'
const seriesOf = data => Array.isArray(data) ? data.map(item => typeof item === 'number' ? item
  : item && typeof item === 'object' ? Object.values(item).find(Number.isFinite) : undefined) : []

export function useLiveGraph({ provider, registry: base = registry, now = wallTime, clock = tick, revision, artifacts = labArtifactsClient }) {
  const [draft, onChange] = useState(null)
  const [currentTime, setNow] = useState(() => now())
  const [evaluation, setEvaluation] = useState({ result: null, problems: [], count: 0, times: [] })
  const signature = JSON.stringify(provider.entries())
  // The provider is immutable; mounts forward its constructor onChange as a
  // revision so value-only updates also refresh the observed pins and results.
  const entries = useMemo(() => ({ ...base, ...provider.entries() }), [base, provider, signature, revision])
  const validation = useMemo(() => draft ? validateGraph(draft.document, entries) : null, [draft, entries])
  const residency = useMemo(() => draft ? validateResidency(draft.document, entries)
    : { ok: true, problems: [], tainted: [] }, [draft, entries])
  useEffect(() => {
    const publish = update => setEvaluation(previous => ({ ...update(previous), draft, entries }))
    if (!draft) {
      publish(previous => ({ ...previous, result: null, problems: [] }))
      return
    }
    try {
      if (!residency.ok) {
        publish(previous => ({ ...previous, result: null, problems: [] }))
        return
      }
      if (!validation.ready) {
        publish(previous => ({ ...previous, result: null, problems: [] }))
        return
      }
      const result = evaluateGraph(draft.document, entries, { sources: provider.sources(draft.document, entries), now: clock })
      publish(previous => ({ result, problems: [], count: previous.count + 1,
        times: [...previous.times, result.timing.duration_ms].slice(-20) }))
    } catch {
      publish(previous => ({ ...previous, result: null, problems: ['Graph evaluation failed'] }))
    }
  }, [draft, entries, validation, residency, provider, revision, clock])
  const { count, times } = evaluation
  const current = evaluation.draft === draft && evaluation.entries === entries
  const result = current ? evaluation.result : null
  const sorted = [...times].sort((a, b) => a - b)
  const percentile = rank => sorted.length ? sorted[Math.ceil(sorted.length * rank) - 1] * 1000 : null
  const graph_latency = { p50_us: percentile(.5), p99_us: percentile(.99), samples: times.length }
  const latency = { p50_us: null, p99_us: null }
  const measurements = { blocks: {}, pipes: {} }
  const upstream = {}
  const values = []
  const card = (id, port, title, value) => {
    const series = seriesOf(value.data)
    const kind = value.error || value.data === null ? 'empty'
      : typeof value.data === 'string' || typeof value.data === 'boolean' || Number.isFinite(value.data) ? 'value'
        : Array.isArray(value.data) ? series.length > 0 && series.every(Number.isFinite) ? 'chart' : 'rows' : 'empty'
    const display = typeof value.data === 'boolean' ? String(value.data) : value.data
    return { id, port, title, kind, display: kind === 'value' ? display : summary(value), series,
      as_of: value.as_of, age_ms: sourceAge(value, Math.max(currentTime, now())), stale: value.stale, simulated: value.simulated,
      truncated: value.truncated, host_tainted: value.host_tainted, error: value.error, ...latency }
  }
  if (result) {
    for (const [id, outputs] of Object.entries(result.values)) {
      const block = draft.document.blocks.find(item => item.id === id)
      const title = entries[`${block.registry.id}@${block.registry.version}`]?.title || id
      for (const [port, value] of Object.entries(outputs)) {
        upstream[`${id}/${port}`] = value.data
        measurements.blocks[id] = { value: summary(value), error: value.error, count, ...latency }
        values.push(card(id, port, title, value))
      }
    }
    for (const pipe of draft.document.pipes) {
      const value = result.values[pipe.from.node]?.[pipe.from.port]
      if (value) measurements.pipes[pipeId(pipe)] = { value: summary(value), count, ...latency }
    }
    for (const [name, value] of Object.entries(result.outputs)) values.push(card(`output:${name}`, name, name, value))
  }
  const hasValues = values.length > 0
  useEffect(() => {
    labValueStore.setLocal(values, { times, count, measurements, graph_latency })
  }, [result, currentTime, count])
  useEffect(() => {
    if (!hasValues) return undefined
    const timer = setInterval(() => setNow(now()), 1000)
    return () => clearInterval(timer)
  }, [hasValues, now])
  const problems = [...(validation?.problems || []), ...residency.problems, ...(current ? evaluation.problems : [])]
  displayContexts.set(values, { document: draft?.document, ready: Boolean(validation?.ready && residency.ok && !problems.length), artifacts })
  return { entries, draft, result, problems, ready: Boolean(validation?.ready && residency.ok && !problems.length),
    measurements, upstream, badges: values, values, onChange }
}

export function LiveValues({ values, provider, saveBar = true, runId = 'local', store = labValueStore, renderProbe }) {
  const state = provider.state
  const context = displayContexts.get(values)
  const controller = readController(provider)
  return <>
    {context && <AfterSaveDisplay provider={provider} context={context} saveBar={saveBar} />}
    <p data-sources-state>{!state.framed ? 'Studio sources: jobs, capabilities'
      : state.reason === 'Sample' ? 'Dashboard sources: Sample (none announced within 2 seconds)'
        : `Dashboard sources: ${state.sources.join(', ')}`}</p>
    <section aria-label="Values">
      {[...new Set(values.map(value => value.id))].map(id => <StoredBlockValues key={id} id={id} runId={runId}
        store={store} templates={values.filter(value => value.id === id)} renderProbe={renderProbe} />)}
    </section>
    {controller && <TestsKeepersRail controller={controller} collapsed />}
  </>
}

const StoredBlockValues = memo(function StoredBlockValues({ id, runId, store, templates, renderProbe }) {
  renderProbe?.('block:' + id)
  const block = useBlockValue(store, runId, id)
  const values = Object.entries(block?.value || {}).map(([port, raw]) => {
    if (runId === 'local') return raw
    const template = templates.find(value => value.port === port) || templates[0]
    const value = raw && typeof raw === 'object' && 'data' in raw ? raw : { data: raw }
    const series = seriesOf(value.data)
    const kind = value.error || block.error || value.data === null ? 'empty'
      : Array.isArray(value.data) ? series.length && series.every(Number.isFinite) ? 'chart' : 'rows'
        : ['number', 'string', 'boolean'].includes(typeof value.data) ? 'value' : 'empty'
    return { ...template, port, kind, series, display: block.error === 'runs_on_bot' ? sentence('runs_on_bot') : block.error ? `error: ${block.error}`
      : kind === 'value' ? String(value.data) : summary(value),
    as_of: value.as_of, age_ms: Number.isFinite(value.as_of) ? Math.max(0, Date.now() - value.as_of) : null, stale: value.stale, simulated: value.simulated,
    truncated: value.truncated, host_tainted: value.host_tainted }
  })
  return <>
    {block?.error && !values.length && <article data-value-kind="empty"><h3>{templates[0]?.title || id}</h3><p>{block.error === 'runs_on_bot' ? sentence('runs_on_bot') : `error: ${block.error}`}</p></article>}
    {values.map(value => {
        const low = Math.min(...value.series)
        const high = Math.max(...value.series)
        return <article key={`${value.id}/${value.port}`} data-value-kind={value.kind}>
          <h3>{value.title}</h3>
          {value.kind === 'chart' ? <>
            <svg width="240" height="60" viewBox="0 0 240 60" aria-label={`${value.title} chart`}>
              <polyline fill="none" stroke="currentColor" points={value.series.map((number, index) =>
                `${index * 240 / Math.max(1, value.series.length - 1)},${high === low ? 30 : 60 - (number - low) * 60 / (high - low)}`).join(' ')} />
            </svg><p>{new Intl.NumberFormat().format(value.series.at(-1))}</p>
          </> : <p>{typeof value.display === 'number' ? new Intl.NumberFormat().format(value.display) : value.display}</p>}
          <span data-badge>{value.age_ms === null ? 'age unknown' : `as of ${Math.floor(value.age_ms / 1000)}s ago`}</span>
          {['stale', 'simulated', 'truncated'].map(badge => value[badge] && <span data-badge key={badge}>{badge}</span>)}
          {value.host_tainted && <span data-badge>host data</span>}
          <span data-badge>{value.p50_us == null ? sentence('latency_not_measured')
            : `p50 ${value.p50_us / 1000} ms · p99 ${value.p99_us / 1000} ms`}</span>
        </article>
      })}
  </>
})

function AfterSaveDisplay({ provider, context, saveBar }) {
  const { artifacts, document, ready } = context
  const client = useMemo(() => createAfterSaveClient({ provider, artifacts }), [provider, artifacts])
  const [, refresh] = useState(0)
  useEffect(() => client.subscribe(() => refresh(value => value + 1)), [client])
  const view = client.read()
  const pending = ['pending', 'running'].includes(view.status)
  useEffect(() => {
    if (!pending) return undefined
    const timer = setInterval(() => refresh(value => value + 1), 1000)
    return () => clearInterval(timer)
  }, [pending])
  return <>
    {saveBar && <LabSaveBar document={document} ready={ready} client={artifacts} onTakeTheirs={graph => artifacts.takeGraph(graph)} />}
    <AfterSavePanel view={view} document={document} />
  </>
}

const loadLabCanvas = () => import('./LabCanvas.jsx')
let LabCanvas = lazy(loadLabCanvas)

// Inject before mounting. A fresh lazy boundary lets tests observe imports even
// when another test has already loaded the module.
export function setGraphCanvasLoader(loader = loadLabCanvas) {
  LabCanvas = lazy(loader)
}

let loadLabTools = fetchLabTools
export function setLabToolsLoader(loader = fetchLabTools) {
  loadLabTools = loader
}

export default function GraphView({ hidden = false, initialDocument, entries, onRun, provider: supplied, revision, operator = false, client = labArtifactsClient, renderProbe, route }) {
  renderProbe?.('graph')
  const [restored, setRestored] = useState(() => ({ graph: client.state.restoredGraph, key: client.state.restoredKey }))
  const [opened, setOpened] = useState(!hidden)
  const [localRevision, setRevision] = useState(0)
  const [local] = useState(() => createHostProvider({ framed: false, operator, onChange: () => setRevision(value => value + 1) }))
  const provider = supplied || local
  const [tools, setTools] = useState([])
  const [corpusPanel, setCorpusPanel] = useState(false)
  const [corpusCatalog, setCorpusCatalog] = useState(null)
  const [corpusProject, setCorpusProject] = useState('')
  const [corpusMaterial, setCorpusMaterial] = useState('')
  const [corpusSuite, setCorpusSuite] = useState('')
  const [corpusMessage, setCorpusMessage] = useState('')
  const [savedCorpusAdmission, setSavedCorpusAdmission] = useState(null)
  const catalogAuthority = authorityKey()
  const catalogAvailable = !serviceState().mode || Boolean(catalogAuthority)
  const corpusOptions = catalogAvailable && corpusCatalog?.authority === catalogAuthority ? corpusCatalog.options : null
  const authorizedAdmission = catalogAvailable && savedCorpusAdmission?.authority === catalogAuthority ? savedCorpusAdmission : null
  const savedGraph = restored.graph || initialDocument
  const savedCorpusBlock = savedGraph?.blocks?.find(block => block.registry.id === 'corpus-evaluator')
  const currentAdmission = authorizedAdmission?.graph === savedGraph && authorizedAdmission?.key === restored.key
    ? authorizedAdmission : null
  const savedCorpusAdmitted = !savedCorpusBlock || Boolean(currentAdmission?.manifest)
  const corpusRequest = useRef(0)
  const savedCorpusRequest = useRef(0)
  const toolsRequest = useRef(null)
  const toolsActive = useRef(true)
  useEffect(() => {
    toolsActive.current = true
    return () => { toolsActive.current = false }
  }, [])
  const onLoadTools = useCallback(() => {
    if (!toolsRequest.current) {
      const loader = loadLabTools
      toolsRequest.current = Promise.resolve().then(() => loader()).then(result => {
        if (result?.state !== 'on' || !Array.isArray(result.tools)) return { state: 'unavailable' }
        if (toolsActive.current) setTools(result.tools)
        return result
      }).catch(() => ({ state: 'unavailable' }))
    }
    return toolsRequest.current
  }, [])
  const corpusManifest = authorizedAdmission?.manifest || corpusOptions?.manifest
  const toolEntries = useMemo(() => ({ ...withTools(entries || registry, tools),
    ...(corpusManifest ? { 'corpus-evaluator@1.0.0': corpusManifest } : {}) }), [entries, tools, corpusManifest])
  const live = useLiveGraph({ provider, registry: toolEntries, revision: supplied ? revision : localRevision, artifacts: client })
  const [, refreshHead] = useState(0)
  const [runMessage, setRunMessage] = useState('')
  const [confirmation, setConfirmation] = useState(null)
  const [reopenMessage, setReopenMessage] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const submissionPending = useRef(false)
  const streams = useRef(new Set())
  const mounted = useRef(false)
  const submissionIntent = useRef(null)
  const logoutGeneration = useRef(0)
  const explicitlySignedOut = useRef(false)
  const isCatalogAuthorityCurrent = () => !explicitlySignedOut.current && catalogAvailable
    && catalogAuthority === authorityKey() && (!serviceState().mode || Boolean(catalogAuthority))
  const loadCorpusOptions = async (project = '', graph = null) => {
    if (!isCatalogAuthorityCurrent()) return
    const requests = graph ? savedCorpusRequest : corpusRequest
    const request = ++requests.current
    const generation = logoutGeneration.current
    const admission = { graph, key: restored.key, authority: catalogAuthority }
    if (graph) {
      setSavedCorpusAdmission(previous => previous?.graph === graph && previous.key === restored.key
        && previous.authority === catalogAuthority && previous.error ? null : previous)
    } else {
      setCorpusCatalog(previous => previous?.authority === catalogAuthority
        ? { authority: catalogAuthority, options: { ...previous.options, materials: [] } } : null)
      setCorpusMessage('Loading project reference files…')
    }
    const isCurrent = () => request === requests.current && generation === logoutGeneration.current
      && isCatalogAuthorityCurrent()
    try {
      const query = new URLSearchParams(project ? { project_id: project } : {})
      if (graph) query.set('manifest_only', 'true')
      const response = await fetchWithBudget(fetch, `${config.apiBase}/api/lab/runs/corpus-options${query.size ? `?${query}` : ''}`,
        { headers: authHeaders(), cache: 'no-store' })
      if (!response.ok) throw new Error('Corpus evaluation is unavailable for this project.')
      const options = await response.json()
      if (!isCurrent()) return
      if (!options?.manifest) throw new Error('Corpus evaluation is unavailable for this project.')
      if (graph) {
        setSavedCorpusAdmission({ ...admission, manifest: options.manifest })
      } else {
        setCorpusCatalog({ authority: catalogAuthority, options })
        setCorpusMessage(options.limited ? 'Showing the first available projects.' : '')
      }
    } catch (error) {
      if (!isCurrent()) return
      if (graph) {
        setSavedCorpusAdmission({ ...admission, error: error.message })
      } else {
        setCorpusCatalog(null)
        setCorpusMessage(error.message)
      }
    }
  }
  const openCorpus = () => {
    setCorpusPanel(true)
    const existing = live.draft?.document.blocks.find(block => block.registry.id === 'corpus-evaluator')
    const project = existing?.settings.project_id || route?.params?.project_id || ''
    setCorpusProject(project)
    setCorpusMaterial(existing?.settings.corpus.material_id || '')
    setCorpusSuite(existing?.settings.suite.material_id || '')
    void loadCorpusOptions(project)
  }
  const addCorpus = () => {
    if (!isCatalogAuthorityCurrent()) return
    const original = live.draft?.document
    const material = corpusOptions?.materials?.find(item => item.material_id === corpusMaterial && item.media_type === 'application/gzip')
    const suite = corpusOptions?.materials?.find(item => item.material_id === corpusSuite && item.media_type === 'application/json')
    if (!original) { setCorpusMessage('Wait for the graph to finish loading, then add the evaluation.'); return }
    if (!material || !suite || !corpusProject) { setCorpusMessage('Wait for the selected project files to finish loading, then add the evaluation.'); return }
    if (original.blocks.some(block => block.registry.id === 'corpus-evaluator' && block.settings.project_id !== corpusProject)) {
      setCorpusMessage('This graph already uses another project. Select that project to keep its material scope.'); return
    }
    const next = addBlock(original, corpusOptions.manifest)
    const descriptor = value => Object.fromEntries(['material_id', 'sha256', 'byte_size'].map(key => [key, value[key]]))
    next.blocks[next.blocks.length - 1].settings = { project_id: corpusProject, corpus: descriptor(material), suite: descriptor(suite) }
    client.takeGraph(next)
    setCorpusMessage('Corpus evaluation added. Save this graph, then run it to evaluate the complete original.')
  }
  useEffect(() => {
    setSavedCorpusAdmission(previous => catalogAvailable && previous?.authority === catalogAuthority ? previous : null)
    setCorpusCatalog(previous => catalogAvailable && previous?.authority === catalogAuthority ? previous : null)
    if (savedCorpusBlock && !hidden) {
      setCorpusProject(savedCorpusBlock.settings.project_id)
      setCorpusMaterial(savedCorpusBlock.settings.corpus.material_id)
      setCorpusSuite(savedCorpusBlock.settings.suite.material_id)
      void loadCorpusOptions(savedCorpusBlock.settings.project_id, savedGraph)
      if (corpusPanel) void loadCorpusOptions(savedCorpusBlock.settings.project_id)
    } else if (corpusPanel && !hidden) {
      void loadCorpusOptions(corpusProject)
    }
    return () => {
      corpusRequest.current += 1
      savedCorpusRequest.current += 1
    }
  }, [savedGraph, restored.key, hidden, catalogAuthority, catalogAvailable])
  const [outcomeUnknown, setOutcomeUnknown] = useState(false)
  const [recoveredRun, setRecoveredRun] = useState(null)
  // A loaded head does not mean Open has loaded its graph. The default canvas
  // can still be ready while the saved revision (and its project) is in flight.
  const runScopeGraph = client.state.lastSaved?.graph || restored.graph || initialDocument
  const runScopeReady = Boolean(runScopeGraph) && restored.key === client.state.restoredKey
  const projectId = route?.params?.project_id || projectFor(live.draft?.document)
  const reportProjectId = route?.params?.project_id || projectFor(runScopeGraph)
  const activeProject = useRef(projectId)
  activeProject.current = projectId
  const currentRunScope = () => JSON.stringify([config.apiBase, config.tenant, runAccount() || authHeaders().Authorization || '',
    activeProject.current, client.currentDocId(), client.state.head, logoutGeneration.current])
  const account = useRef(runAccount())
  const observedAccount = runAccount()
  if (observedAccount && !explicitlySignedOut.current) account.current = observedAccount
  const receiptScope = account.current ? JSON.stringify([config.apiBase, config.tenant, account.current, projectId, client.currentDocId()]) : null
  const displayScope = JSON.stringify([config.apiBase, config.tenant, account.current, projectId, client.currentDocId(), client.state.head, logoutGeneration.current])
  const reportScope = JSON.stringify([config.apiBase, config.tenant, observedAccount, reportProjectId,
    client.currentDocId(), client.state.head, logoutGeneration.current, restored.key])
  const recoveryKey = JSON.stringify([displayScope, restored.key])
  const activeRecoveryKey = useRef(recoveryKey)
  activeRecoveryKey.current = recoveryKey
  const discovery = useRef(null)
  const [recoveryReady, setRecoveryReady] = useState(null)
  const scopeIdentity = useRef({ key: displayScope, value: {} })
  if (scopeIdentity.current.key !== displayScope) scopeIdentity.current = { key: displayScope, value: {} }
  useEffect(() => {
    const pending = !onRun && !explicitlySignedOut.current ? readRunReceipts(receiptScope).find(row => !row.runId) : null
    submissionIntent.current = pending ? { ...pending, scope: currentRunScope(), unknown: true } : null
    setOutcomeUnknown(Boolean(pending))
    setRecoveredRun(null)
    setRunMessage('')
    streams.current.forEach(stream => { stream.stop(); stream.unsubscribe() })
    streams.current.clear()
  }, [displayScope])
  const latest = useRef(null)
  const saveHintId = useId()
  const draftBaseline = useRef(null)
  const draftDocument = live.draft?.document
  if (draftDocument && draftBaseline.current === null) draftBaseline.current = canonicalJSON(draftDocument)
  const cleanDocument = client.state.lastSaved?.graph || restored.graph || initialDocument
  const dirty = Boolean(draftDocument && canonicalJSON(draftDocument) !== (cleanDocument ? canonicalJSON(cleanDocument) : draftBaseline.current))
  useEffect(() => {
    if (!dirty) return undefined
    const warn = event => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])
  latest.current = { document: live.draft?.document, head: client.state.head, docId: client.currentDocId() }
  useEffect(() => client.subscribe(() => refreshHead(value => value + 1)), [client])
  useEffect(() => {
    // Lab retains its hidden views while logout awaits the provider redirect.
    // Use the explicit lifecycle event, since a 401 must keep renewal possible.
    const offLogout = subscribeBeforeLogout(() => {
      logoutGeneration.current += 1
      explicitlySignedOut.current = true
      corpusRequest.current += 1
      savedCorpusRequest.current += 1
      setCorpusCatalog(null)
      setSavedCorpusAdmission(null)
      setCorpusPanel(false)
      setCorpusProject(''); setCorpusMaterial(''); setCorpusSuite(''); setCorpusMessage('')
      account.current = null
      submissionIntent.current = null
      streams.current.forEach(stream => { stream.stop(); stream.unsubscribe() })
      streams.current.clear()
      setOutcomeUnknown(false)
      setRunMessage('')
      refreshHead(value => value + 1)
    })
    const refreshAuthority = () => {
      if (authorityKey()) explicitlySignedOut.current = false
      refreshHead(value => value + 1)
    }
    const offStored = subscribeTokenStored(refreshAuthority)
    const onStorage = event => {
      if (event.key === null || event.key === 'leaf.jwt') refreshAuthority()
    }
    window.addEventListener('storage', onStorage)
    return () => { offLogout(); offStored(); window.removeEventListener('storage', onStorage) }
  }, [])
  useEffect(() => {
    mounted.current = true
    const resumeOnFocus = () => streams.current.forEach(stream => {
      labValueStore.resumeIfAuthChanged(stream.runId)
    })
    window.addEventListener('focus', resumeOnFocus)
    return () => {
      mounted.current = false
      window.removeEventListener('focus', resumeOnFocus)
      streams.current.forEach(stream => { stream.stop(); stream.unsubscribe() }); streams.current.clear()
    }
  }, [])
  useEffect(() => {
    if (!opened || explicitlySignedOut.current) return
    const reopenGeneration = logoutGeneration.current
    client.reopenRemembered?.().then(result => {
      if (!mounted.current || explicitlySignedOut.current || reopenGeneration !== logoutGeneration.current) return
      if (result.state === 'ready') {
        const pristine = latest.current.document == null || draftBaseline.current === null
          || canonicalJSON(latest.current.document) === draftBaseline.current
        if (pristine && client.isCurrentOperation(result.token)) {
          client.takeGraph(result.graph)
          setReopenMessage(`Reopened ${result.docId} r${result.revision}`)
        } else if (!pristine) {
          setReopenMessage(`Saved graph ${result.docId} r${result.revision} was not reopened because the canvas has edits. Choose Open to load it.`)
        }
      } else if (result.state === 'failed') {
        setReopenMessage(`Could not reopen ${client.currentDocId()}: ${result.detail || 'unavailable'}`)
      }
    })
  }, [client, opened])
  const runSnapshot = () => explicitlySignedOut.current ? '' : labValueStore.getRuns().filter(run => run.id !== 'local' && run.doc_id === client.currentDocId()
    && (run.run_scope === scopeIdentity.current.value || (run.run_scope === undefined && !account.current && !projectId))
    && run.graph_revision === client.state.head).map(run => run.id).join(',')
  const matchingRuns = useSyncExternalStore(labValueStore.subscribeRuns, runSnapshot)
  const valueRunId = matchingRuns.split(',')[0] || 'local'
  const activeRunStatus = useRunStatus(labValueStore, valueRunId)
  const recoveredStatus = useRunStatus(labValueStore, recoveredRun?.runId || '')
  const recoveringRun = recoveredRun?.key === recoveryKey && recoveredStatus && !terminalState(recoveredStatus.split('/')[0])
  const localTiming = useRun(labValueStore, 'local')?.timing
  function followRun(runId, state, docId, graphRevision) {
    labValueStore.upsertRun(runId, { state, graph_revision: graphRevision, doc_id: docId,
      run_scope: scopeIdentity.current.value })
    if ([...streams.current].some(stream => stream.runId === runId)) return
    const stream = openRunStream({ runIds: [runId], store: labValueStore })
    stream.runId = runId
    const stop = stream.stop
    stream.stop = () => { labValueStore.clearStreamControl(runId); stop() }
    labValueStore.setStreamControl(runId, stream)
    stream.unsubscribe = labValueStore.subscribeRun(runId, () => {
      const run = labValueStore.getRun(runId)
      if (!run || (terminalState(run.state) && ['finished', 'missing'].includes(run.transport.status))) {
        labValueStore.clearStreamControl(runId)
        stream.unsubscribe(); streams.current.delete(stream)
      }
    })
    streams.current.add(stream)
  }
  async function recoverRuns() {
    if (!runScopeReady || !savedCorpusAdmitted) return false
    if (!receiptScope) return true
    if (discovery.current?.key === recoveryKey) return discovery.current.promise
    const scope = currentRunScope(), docId = client.currentDocId()
    const current = () => mounted.current && !explicitlySignedOut.current && scope === currentRunScope()
      && activeRecoveryKey.current === recoveryKey
    const task = { key: recoveryKey }
    discovery.current = task
    task.promise = (async () => {
      const result = await discoverRuns({ docId, projectId })
      if (!current()) return false
      if (!result.ok) {
        setRunMessage('Previous runs could not be checked. Recover before starting another run.')
        return false
      }
      for (const row of [...result.runs].reverse()) {
        rememberRunReceipt(receiptScope, { id: row.submission_id, graphRevision: row.graph_revision,
          runId: row.run_id, state: row.state })
        followRun(row.run_id, row.state, docId, row.graph_revision)
        if (!terminalState(row.state)) setRecoveredRun({ key: recoveryKey, runId: row.run_id })
      }
      // A request may have been interrupted before the server received it.
      // Reconcile that exact identity; absence never authorizes a fresh POST.
      const pending = readRunReceipts(receiptScope).filter(row => !row.runId)
      const intent = submissionIntent.current
      if (intent?.unknown && intent.scope === scope && !result.runs.some(row => row.submission_id === intent.id)
        && !pending.some(row => row.id === intent.id)) pending.push(intent)
      for (const receipt of pending) {
        submissionIntent.current = { ...receipt, scope, unknown: true }
        setOutcomeUnknown(true)
        const recovered = await submitRun({ docId, projectId, graphRevision: receipt.graphRevision,
          submissionId: receipt.id, reconcileOnly: true })
        if (!current()) return false
        if (!recovered.ok) {
          setRunMessage(recovered.detail === 'lab_submission_missing'
            ? 'Previous submission was not found. Start a new run explicitly.'
            : 'Run outcome unknown. Retry to recover this submission.')
          return false
        }
        rememberRunReceipt(receiptScope, { ...receipt, runId: recovered.runId, state: recovered.state })
        followRun(recovered.runId, recovered.state, docId, receipt.graphRevision)
        if (!terminalState(recovered.state)) setRecoveredRun({ key: recoveryKey, runId: recovered.runId })
      }
      submissionIntent.current = null
      setOutcomeUnknown(false)
      setRunMessage('')
      setRecoveryReady(recoveryKey)
      return true
    })().catch(() => {
      if (current()) setRunMessage('Previous runs could not be checked. Recover before starting another run.')
      return false
    })
    const ok = await task.promise
    if (!ok && discovery.current === task) discovery.current = null
    return ok
  }
  useEffect(() => {
    if (onRun || hidden || !live.ready || !runScopeReady || !savedCorpusAdmitted || !client.state.headLoaded || client.state.head == null || explicitlySignedOut.current) return
    void recoverRuns()
  }, [recoveryKey, hidden, live.ready, runScopeReady, savedCorpusAdmitted, client.state.headLoaded, onRun])
  async function runSaved(approved = null) {
    if (explicitlySignedOut.current || submissionPending.current || !runScopeReady || !savedCorpusAdmitted || !client.state.headLoaded || client.state.head == null || !live.ready) return
    submissionPending.current = true
    setSubmitting(true); setRunMessage('')
    const { docId, head, document } = latest.current
    const scope = currentRunScope()
    try {
      if (recoveringRun) {
        setRunMessage('Previous run is still running. Its existing execution has been recovered.')
        return
      }
      if (receiptScope && recoveryReady !== recoveryKey) {
        await recoverRuns()
        return
      }
      if (submissionIntent.current?.unknown && receiptScope) {
        discovery.current = null
        await recoverRuns()
        return
      }
      if (!submissionIntent.current?.unknown && !labValueStore.canAddRun()) { setRunMessage('Too many active runs (20). Wait for one to finish.'); return }
      const saved = await client.revision(docId, head)
      if (!mounted.current) return
      if (!saved.ok) {
        setRunMessage(saved.status === 401 ? 'Sign in again' : 'Saved revision unavailable'); return
      }
      if (latest.current.docId !== docId || latest.current.head !== head || !saved.graph
        || canonicalJSON(saved.graph) !== canonicalJSON(document)
        || canonicalJSON(saved.graph) !== canonicalJSON(latest.current.document)) {
        setRunMessage('Save before running'); return
      }
      if (!submissionIntent.current?.unknown && !labValueStore.canAddRun()) { setRunMessage('Too many active runs (20). Wait for one to finish.'); return }
      if (scope !== currentRunScope()) return
      const pairs = saved.graph.blocks.filter(block => block.registry.id === 'corpus-evaluator')
      if (pairs.length && !submissionIntent.current?.unknown) {
        const graphKey = canonicalJSON(saved.graph)
        if (!approved || approved.scope !== scope || approved.graphKey !== graphKey) {
          setConfirmation({ scope, graphKey, head, pairs })
          return
        }
      }
      let intent = submissionIntent.current
      if (!intent || intent.scope !== scope) intent = { scope, id: newSubmissionId(), graphRevision: head, unknown: false }
      submissionIntent.current = intent
      if (!rememberRunReceipt(receiptScope, { id: intent.id, graphRevision: head })) {
        submissionIntent.current = null
        setRunMessage('Enable browser storage before running so interrupted runs can be recovered.')
        return
      }
      const result = await submitRun({ docId, projectId, graphRevision: head, submissionId: intent.id,
        reconcileOnly: intent.unknown })
      if (!mounted.current || scope !== currentRunScope()) return
      if (!result.ok) {
        if (result.outcomeUnknown) {
          intent.unknown = true
          setOutcomeUnknown(true)
          setRunMessage('Run outcome unknown. Retry to recover this submission.')
          return
        }
        if (!intent.unknown) {
          forgetRunReceipt(receiptScope, intent.id)
          submissionIntent.current = null
        }
        setRunMessage(result.status === 401 ? 'Sign in again' : result.detail === 'lab_run_queue_full' ? 'Run queue full'
          : result.detail === 'lab_submission_mismatch' ? 'Submission intent changed. Recovery refused.'
          : result.detail === 'lab_submission_missing' ? 'Previous submission was not found. Start a new run explicitly.'
          : result.detail === 'lab_submission_expired' ? 'Submission recovery expired. Start a new run explicitly.'
          : typeof result.detail === 'string' ? result.detail : result.detail?.code || 'Run unavailable')
        return
      }
      submissionIntent.current = null
      setOutcomeUnknown(false)
      rememberRunReceipt(receiptScope, { id: intent.id, graphRevision: head, runId: result.runId, state: result.state })
      followRun(result.runId, result.state, docId, head)
    } catch {
      if (mounted.current && scope === currentRunScope()) {
        if (submissionIntent.current) {
          submissionIntent.current.unknown = true
          setOutcomeUnknown(true)
        }
        setRunMessage('Run outcome unknown. Retry to recover this submission.')
      }
    }
    finally { submissionPending.current = false; if (mounted.current) setSubmitting(false) }
  }
  useEffect(() => {
    if (hidden || !live.ready) return undefined
    let generation = -1
    const hydrate = () => {
      if (generation === client.currentGeneration()) return
      generation = client.currentGeneration()
      void client.head(client.currentDocId())
    }
    const unsubscribe = client.subscribe(hydrate)
    hydrate()
    return unsubscribe
  }, [client, hidden, live.ready])
  useEffect(() => client.subscribe(() => {
    if (client.state.restoredKey !== restored.key) {
      live.onChange(null)
      setRestored({ graph: client.state.restoredGraph, key: client.state.restoredKey })
    }
  }), [client, restored.key, live.onChange])
  const activeGraph = live.draft?.document || restored.graph || initialDocument
  const waitingForCorpusManifest = !savedCorpusAdmitted
    && activeGraph.blocks.some(block => block.registry.id === 'corpus-evaluator')
  const savedCorpusError = currentAdmission?.error
  const validDocument = !waitingForCorpusManifest && live.ready ? live.draft.document : null
  const showConfirmation = confirmation && !hidden && validDocument && !outcomeUnknown
    && !recoveringRun && confirmation.scope === currentRunScope()
    && confirmation.graphKey === canonicalJSON(validDocument)
  useEffect(() => {
    if (confirmation && !showConfirmation) setConfirmation(null)
  }, [confirmation, showConfirmation])
  const pollers = useRef(new Map())
  const [sources] = useState(() => createStudioSources({
    fetchImpl: (path, init) => fetchWithBudget(globalThis.fetch, `${config.apiBase}${path}`, {
      ...init, headers: { ...init.headers, accept: 'application/json', 'X-Tenant-Id': config.tenant, ...authHeaders() },
    }),
  }))
  const ids = [...new Set((live.draft?.document.blocks || []).map(block => block.registry.id)
    .filter(id => ['studio-jobs', 'studio-capabilities'].includes(id)))].sort().join(',')
  useEffect(() => { if (!supplied) { provider.start(); return () => provider.stop() } }, [provider, supplied])
  useEffect(() => {
    if (supplied) {
      pollers.current.forEach(poller => poller.dispose())
      pollers.current.clear()
      return
    }
    const wanted = ids ? ids.split(',') : []
    for (const [id, poller] of pollers.current) if (!wanted.includes(id)) { poller.dispose(); pollers.current.delete(id) }
    for (const id of wanted) if (!pollers.current.has(id)) {
      const deliver = value => {
        try {
          provider.setStudioValue(id, value?.error || !Array.isArray(value?.data)
            ? runtimeValue([], { host_tainted: true, error: { code: value?.error?.code || 'source-failed' } })
            : value)
        } catch {
          provider.setStudioValue(id, runtimeValue([], { host_tainted: true, error: { code: 'source-refused' } }))
        }
      }
      const poller = sources.poll(id, { onValue: deliver, onError: () => {
        deliver(runtimeValue([], { host_tainted: true, error: { code: 'source-failed' } }))
      } })
      pollers.current.set(id, poller)
      void poller.start()
    }
  }, [ids, provider, sources, supplied])
  useEffect(() => () => { pollers.current.forEach(poller => poller.dispose()); pollers.current.clear() }, [])
  // Remember the first reveal without an effect-triggered render. Keep the editor
  // mounted afterwards so navigating between views preserves the draft.
  if (!hidden && !opened) setOpened(true)
  return (
    <div className="lab-graph-view" hidden={hidden}>
      {opened ? <>
        <div className="lab-toolbar">
        <section className="lab-graph-status" aria-label="Graph readiness">
          {waitingForCorpusManifest ? (
            savedCorpusError ? <div role="alert">
              <p>Saved corpus controls are unavailable. {savedCorpusError}</p>
              {savedCorpusBlock.settings.project_id && <button type="button"
                onClick={() => { void loadCorpusOptions(savedCorpusBlock.settings.project_id, savedGraph) }}>Retry corpus controls</button>}
            </div> : <p role="status">Loading saved corpus controls…</p>
          ) : <>
            <p role="status">{outcomeUnknown ? 'Run outcome unknown' : recoveringRun ? 'Recovering run' : validDocument ? 'Ready' : 'No valid graph'}</p>
            {live.problems.length > 0 && <ul>{live.problems.map((problem, index) => <li key={index}>{problem}</li>)}</ul>}
          </>}
          <button type="button" disabled={!validDocument || (!onRun && (!savedCorpusAdmitted || explicitlySignedOut.current || !client.state.headLoaded || client.state.head == null || submitting))}
            aria-describedby={!onRun && client.state.head == null ? saveHintId : undefined}
            onClick={() => {
              if (!validDocument || (savedCorpusBlock && !isCatalogAuthorityCurrent())) return
              if (onRun) onRun(validDocument)
              else void runSaved()
            }}>
            {outcomeUnknown || recoveringRun || (receiptScope && recoveryReady !== recoveryKey && !onRun && client.state.head != null) ? 'Recover previous run' : onRun || client.state.head == null ? 'Run graph' : `Run saved revision r${client.state.head}`}</button>
          {showConfirmation && <section aria-label="Confirm corpus evaluation">
            <h3>Confirm evaluation of revision r{confirmation.head}</h3>
            <ul>{confirmation.pairs.map(({ id, settings }) => <li key={id}>
              <strong>{id}</strong>
              {['corpus', 'suite'].map(kind => {
                const reference = settings[kind]
                const item = corpusOptions?.materials?.find(row => row.material_id === reference.material_id)
                return <div key={kind}>{kind === 'corpus' ? 'Corpus' : 'Suite'}: {item?.name} {reference.material_id} ({reference.sha256.slice(0, 8)})</div>
              })}
            </li>)}</ul>
            <button type="button" onClick={() => setConfirmation(null)}>Cancel</button>
            <button type="button" disabled={submitting} onClick={() => {
              setConfirmation(null)
              void runSaved(confirmation)
            }}>Confirm evaluation</button>
          </section>}
          {(outcomeUnknown || recoveringRun) && <button type="button" disabled={submitting} onClick={() => {
            if (submissionIntent.current) forgetRunReceipt(receiptScope, submissionIntent.current.id)
            discovery.current = null
            setRecoveredRun(null)
            submissionIntent.current = null; setOutcomeUnknown(false); setRunMessage('')
          }}>Start a new deliberate run</button>}
          <a href={formatLabRoute({ view: 'test-trade', params: route?.params ?? {} })}
            onClick={(event) => {
              if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
              event.preventDefault()
              window.history.pushState(null, '', event.currentTarget.href)
              window.dispatchEvent(new PopStateEvent('popstate'))
            }}>Test trade evidence</a>
          {!onRun && client.state.head == null && <p id={saveHintId}>Save this graph before running it</p>}
          {runMessage && <p role="status" className={outcomeUnknown || /failed|unavailable|could not|full|Sign in|refused|not found|expired/i.test(runMessage) ? 'lab-error' : undefined}>{runMessage}</p>}
          {reopenMessage && <p role="status">{reopenMessage}</p>}
          {activeRunStatus.endsWith('/auth_expired') && <p>Sign in again, then resume <button type="button" onClick={() => labValueStore.resume(valueRunId)}>Resume</button></p>}
        </section>
        <button type="button" onClick={openCorpus}>Evaluate project corpus</button>
        <LabSaveBar document={live.draft?.document} ready={live.ready} client={client} onSaved={() => setReopenMessage('')} onTakeTheirs={graph => client.takeGraph(graph)} />
        </div>
        {corpusPanel && <section aria-label="Project corpus evaluation">
          <label>Project<select value={corpusProject} onChange={event => {
            const project = event.target.value; setCorpusProject(project); setCorpusMaterial(''); setCorpusSuite('');
            void loadCorpusOptions(project)
          }}><option value="">Choose project</option>{(corpusOptions?.projects || []).map(project =>
            <option key={project.project_id} value={project.project_id}>{project.name}</option>)}</select></label>
          <label>Original corpus<select value={corpusMaterial} onChange={event => setCorpusMaterial(event.target.value)}>
            <option value="">Choose original corpus</option>{(corpusOptions?.materials || []).filter(item => item.media_type === 'application/gzip').map(item =>
              <option key={item.material_id} value={item.material_id}>{corpusOptionLabel(item, corpusOptions.materials)}</option>)}</select></label>
          <label>Evaluation suite<select value={corpusSuite} onChange={event => setCorpusSuite(event.target.value)}>
            <option value="">Choose evaluation suite</option>{(corpusOptions?.materials || []).filter(item => item.media_type === 'application/json').map(item =>
              <option key={item.material_id} value={item.material_id}>{corpusOptionLabel(item, corpusOptions.materials)}</option>)}</select></label>
          <button type="button" disabled={!live.draft?.document || !corpusProject || !corpusMaterial || !corpusSuite || !corpusOptions?.manifest} onClick={addCorpus}>Add corpus evaluation</button>
          <p>Original files stay in this project. Running evaluates the complete corpus without starting a model or trade.</p>
          {corpusMessage && <p role="status">{corpusMessage}</p>}
        </section>}
        <details className="lab-telemetry"><summary>Save and run telemetry</summary>
        {!hidden && !onRun && observedAccount && !explicitlySignedOut.current && runScopeReady && client.state.headLoaded && client.state.head != null &&
          <RevisionRunAccounting key={reportScope} client={client}
            docId={client.currentDocId()} projectId={reportProjectId} />}
        <LiveValues values={live.values} provider={provider} saveBar={false} runId={onRun ? 'local' : valueRunId} renderProbe={renderProbe} />
        </details>
        <Suspense fallback={<p role="status" aria-label="Loading dependency canvas">Loading dependency canvas…</p>}>
          <LabCanvas key={restored.key} initialDocument={restored.graph || initialDocument} entries={live.entries} tools={tools} onLoadTools={onLoadTools} measurements={localTiming?.measurements || live.measurements} runId={onRun ? 'local' : valueRunId} upstream={live.upstream} onChange={live.onChange} codeEvidence={block => evidenceFor(provider, block)} />
        </Suspense>
      </> : <p data-graph-placeholder>Open Strategy to load the dependency canvas.</p>}
    </div>
  )
}
