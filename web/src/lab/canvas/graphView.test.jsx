import { useEffect, useState } from 'react'
import { readFileSync } from 'node:fs'
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import GraphView, { LiveValues, useLiveGraph } from './GraphView.jsx'
import BlockPanel from './BlockPanel.jsx'
import LabWorkbench from '../LabWorkbench.jsx'
import { createHostProvider } from '../host/hostProvider.js'
import * as hostProviderModule from '../host/hostProvider.js'
import * as runtime from '../runtime/index.js'
import { config } from '../../api.js'
import { addBlock, emptyGraph } from './graphDoc.js'
import { registry } from './registry.js'
import { setLayoutEngineLoader } from './dependencyLayout.js'
import { createLabArtifactsClient, labArtifactsClient } from '../history/labArtifactsClient.js'
import { createValueStore, labValueStore } from '../runs/valueStore.js'
import { canonicalJSON } from '../contract.js'
import { colorLiteralsIn, replacedWordsIn } from '../standardsChecks.js'
import { sentence } from '../honesty.js'
import { serviceSession } from '../../lib/serviceAuthSession.js'

const elkImport = vi.hoisted(() => vi.fn())
const authLifecycle = vi.hoisted(() => ({ logouts: new Set(), stored: new Set() }))
vi.mock('../../auth.js', async importOriginal => ({
  ...await importOriginal(),
  subscribeBeforeLogout: fn => { authLifecycle.logouts.add(fn); return () => authLifecycle.logouts.delete(fn) },
  subscribeTokenStored: fn => { authLifecycle.stored.add(fn); return () => authLifecycle.stored.delete(fn) },
}))
vi.mock('elkjs/lib/elk.bundled.js', () => {
  elkImport()
  throw new Error('Real ELK is forbidden under Vitest')
})
vi.mock('@xyflow/react', () => ({
  ReactFlowProvider: ({ children }) => children,
  useReactFlow: () => ({ screenToFlowPosition: point => point, getNodes: () => [], fitView: () => {} }),
  ReactFlow: ({ nodes, edges, nodeTypes, edgeTypes, onNodeClick, onNodesChange, onConnect, onEdgesChange, children }) => <div data-testid="flow">
    {nodes.length > 1 && <button onClick={() => onConnect({ source: nodes[0].id, sourceHandle: 'result', target: nodes[1].id, targetHandle: 'value' })}>Connect first pair</button>}
    {edges.length > 0 && <button onClick={() => onEdgesChange([{ type: 'remove', id: edges[0].id }])}>Delete first pipe</button>}
    {nodes.map(node => { const Card = nodeTypes[node.type]; return <div key={node.id} data-testid={node.id} data-position={JSON.stringify(node.position)}>
      <button onClick={() => onNodeClick(null, node)}>Select {node.id}</button>
      <button onClick={() => onNodesChange([{ type: 'position', id: node.id, position: { x: 777, y: 888 } }])}>Move {node.id}</button>
      <Card {...node} />
    </div> })}<span data-testid="pipe-count">{edges.length}</span>
    {edges.map(edge => { const Pipe = edgeTypes[edge.type]; return <div key={edge.id} data-testid={`budget-${edge.id}`}>
      {JSON.stringify(edge.data.budget)}<Pipe {...edge} />
    </div> })}{children}
  </div>,
  Background: () => null, Controls: () => null, Handle: props => <span data-testid="handle" aria-label={props['aria-label']} />,
  Position: { Top: 'top', Bottom: 'bottom' }, BaseEdge: () => null,
  EdgeLabelRenderer: ({ children }) => children, getBezierPath: () => ['', 0, 0],
}))

const now = 1800000000000
const fixedClock = () => 1
const placementFixture = JSON.parse(readFileSync(`${process.cwd()}/../server/tests/fixtures/lab-placement-cases.v1.json`, 'utf8'))
const configManifest = placementFixture.cases.find(item => item.name === 'settings-digest').manifest
const rows = [{ source: 'markets', as_of: now, data: { price: 42, marker: 'CANARY-5e1d' } }]
const pipe = (from, port, to) => ({ from: { node: from, port }, to: { node: to, port: 'value' } })
function graphOf(provider, ids) {
  const entries = { ...registry, ...provider.entries() }
  let document = emptyGraph()
  for (const id of ids) document = addBlock(document, entries[`${id}@1.0.0`])
  document.blocks = document.blocks.map(block => ({ ...block, settings: block.registry.id === 'host-source'
    ? { source: 'markets' } : block.registry.id === 'field' ? { field: 'price' } : block.settings }))
  document.pipes = document.blocks.slice(1).map((block, index) => pipe(document.blocks[index].id,
    index === 0 ? 'rows' : 'result', block.id))
  const last = document.blocks.at(-1)
  document.outputs = { answer: { node: last.id, port: ids.length === 1 ? 'rows' : 'result' } }
  return document
}
const hostProvider = () => {
  const provider = createHostProvider({ framed: true })
  provider.announce(rows)
  return provider
}
function openTelemetry() {
  const summary = screen.getByText('Save and run telemetry')
  expect(summary.closest('details')).not.toHaveAttribute('open')
  fireEvent.click(summary)
  expect(summary.closest('details')).toHaveAttribute('open')
}

const cards = () => within(screen.getByRole('region', { name: 'Values' }))
const cardNamed = title => cards().getByRole('heading', { name: title }).closest('article')

const _UA_NONE = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'HEAD', 'TITLE', 'META', 'LINK', 'NOSCRIPT', 'PARAM', 'SOURCE', 'TRACK', 'DATALIST'])
const _EMPTY_PSEUDO = { content: '', display: '', visibility: 'visible', opacity: '1', getPropertyValue: () => '' }
let _restoreDomFastPaths
beforeAll(() => {
  const origGCS = window.getComputedStyle.bind(window)
  window.getComputedStyle = (el, pseudo) => {
    if (!el || el.nodeType !== 1 || document.styleSheets.length > 0) return origGCS(el, pseudo)
    if (pseudo) return _EMPTY_PSEUDO
    const style = el.style
    const display = style.display || (el.hasAttribute('hidden') || _UA_NONE.has(el.tagName)
      || (el.tagName === 'INPUT' && el.type === 'hidden')
      || (el.tagName === 'DIALOG' && !el.hasAttribute('open')) ? 'none' : 'block')
    let visibility = style.visibility
    if (!visibility) {
      let parent = el.parentElement
      while (parent && !(visibility = parent.style.visibility)) parent = parent.parentElement
      if (!visibility) visibility = 'visible'
    }
    const opacity = style.opacity || '1'
    return { display, visibility, opacity,
      getPropertyValue(prop) { return prop === 'display' ? display : prop === 'visibility' ? visibility : prop === 'opacity' ? opacity : style.getPropertyValue(prop) } }
  }
  let forMap = null
  const mo = new window.MutationObserver(() => { forMap = null })
  mo.observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ['for'] })
  const getForMap = () => {
    if (forMap && mo.takeRecords().length === 0) return forMap
    forMap = new Map()
    const stack = [document.body]
    while (stack.length) {
      const node = stack.pop()
      if (!node) continue
      if (node.tagName === 'LABEL') {
        const htmlFor = node.getAttribute('for')
        if (htmlFor) { const arr = forMap.get(htmlFor); if (arr) arr.push(node); else forMap.set(htmlFor, [node]) }
      }
      const ch = node.children
      for (let i = ch.length - 1; i >= 0; i -= 1) stack.push(ch[i])
    }
    return forMap
  }
  const origDescs = []
  for (const Ctor of [window.HTMLInputElement, window.HTMLSelectElement, window.HTMLTextAreaElement,
    window.HTMLButtonElement, window.HTMLOutputElement, window.HTMLMeterElement, window.HTMLProgressElement]) {
    if (!Ctor) continue
    const desc = Object.getOwnPropertyDescriptor(Ctor.prototype, 'labels')
    if (!desc?.get) continue
    origDescs.push([Ctor.prototype, desc])
    const origGet = desc.get
    Object.defineProperty(Ctor.prototype, 'labels', {
      configurable: true,
      get() {
        if (!this.isConnected || (this.tagName === 'INPUT' && this.type === 'hidden')) return []
        if (this.getRootNode() !== document) return origGet.call(this)
        const enclosing = this.closest('label')
        const byFor = this.id ? getForMap().get(this.id) : undefined
        if (!byFor) return enclosing && enclosing.getAttribute('for') === null && enclosing.control === this ? [enclosing] : []
        if (!enclosing || enclosing.getAttribute('for') !== null || enclosing.control !== this) return byFor
        return byFor.includes(enclosing) ? byFor : [...byFor, enclosing]
      },
    })
  }
  _restoreDomFastPaths = () => {
    mo.disconnect(); window.getComputedStyle = origGCS
    for (const [proto, desc] of origDescs) Object.defineProperty(proto, 'labels', desc)
  }
})
afterAll(() => { _restoreDomFastPaths?.() })
beforeEach(() => {
  vi.spyOn(Date, 'now').mockReturnValue(now)
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  setLayoutEngineLoader(() => ({
    layout: graph => Promise.resolve({ ...graph, children: graph.children.map((node, index) => ({ ...node, x: index * 50, y: 0 })) }),
    terminateWorker: vi.fn(),
  }))
})
afterEach(async () => {
  cleanup()
  await act(async () => {})
  expect(elkImport).not.toHaveBeenCalled()
  setLayoutEngineLoader()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('project corpus evaluation flow', () => {
  const project = '11111111-2222-4333-8444-555555555555'
  const corpusId = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
  const suiteId = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
  const material = { material_id: corpusId, name: 'Original market corpus.jsonl.gz',
    sha256: 'a'.repeat(64), byte_size: 12345, media_type: 'application/gzip' }
  const suite = { material_id: suiteId, name: 'Registered evaluation suite.json',
    sha256: 'b'.repeat(64), byte_size: 456, media_type: 'application/json' }
  function options() {
    const manifest = JSON.parse(JSON.stringify(registry['constant@1.0.0']))
    manifest.id = 'corpus-evaluator'; manifest.title = 'Evaluate project corpus'
    manifest.version = { semver: '1.0.0', code_sha256: 'c'.repeat(64) }
    manifest.inputs = {}; manifest.outputs = { result: { mode: 'scalar', schema: { type: 'string' },
      unit: 'none', nullable: false, required: false, has_default: false } }
    const reference = { type: 'object', additionalProperties: false,
      required: ['material_id', 'sha256', 'byte_size'], properties: {
        material_id: { type: 'string', minLength: 36, maxLength: 36 },
        sha256: { type: 'string', minLength: 64, maxLength: 64 },
        byte_size: { type: 'integer', minimum: 1, maximum: 67108864 } } }
    manifest.settings_schema = { type: 'object', additionalProperties: false,
      required: ['project_id', 'corpus', 'suite'], properties: {
        project_id: { type: 'string', minLength: 36, maxLength: 36 }, corpus: reference, suite: reference } }
    manifest.sample_input = {}; manifest.sample_output = { result: '{}' }
    manifest.effect = 'read'; manifest.residency = 'tenant'; manifest.ui_schema = {}
    return { projects: [{ project_id: project, name: 'Shared research project' }],
      materials: [material, suite], manifest }
  }
  function clientFor(graph, saved) {
    const client = createLabArtifactsClient({ fetchImpl: async (url, init = {}) => {
      if (init.method === 'POST') {
        saved.graph = JSON.parse(init.body).graph
        return { ok: true, status: 200, json: async () => ({ revision: 2, graph: saved.graph, sha256: 'd'.repeat(64) }) }
      }
      return { ok: true, status: 200, json: async () => ({ revision: 1, graph, sha256: 'e'.repeat(64) }) }
    } })
    client.setDocId('shared-corpus-graph')
    return client
  }

  it.each([
    [1, project, 200],
    [3, project, 200],
    [2, '22222222-3333-4444-8555-666666666666', 200],
    [1, project, 422],
    [0, '', 200],
  ])('waits for saved scope hydration before Runs discovery (%i corpus blocks, project %s, status %i)', async (count, savedProject, status) => {
    // A confirmed submission creates a real stream and retains its run. Give
    // this mounted view its own store so later capacity tests start clean.
    const store = createValueStore()
    for (const key of Object.keys(store)) {
      if (typeof store[key] === 'function') vi.spyOn(labValueStore, key).mockImplementation(store[key])
    }
    const response = options()
    let graph = emptyGraph()
    for (let i = 0; i < count; i += 1) graph = addBlock(graph, response.manifest)
    if (!count) {
      graph = addBlock(graph, registry['constant@1.0.0'])
      graph.blocks[0].settings = { value: 7 }
    }
    for (const block of count ? graph.blocks : []) block.settings = { project_id: savedProject,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } }
    const json = (body, code = 200) => ({ ok: code < 400, status: code, json: async () => body })
    let releaseGraph, releaseManifest, revisionRequested = false
    const graphReply = new Promise(resolve => { releaseGraph = resolve })
    const manifestReply = new Promise(resolve => { releaseManifest = resolve })
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => {
      if (url.endsWith('/head')) return json({ revision: 4 })
      if (url.endsWith('/revisions/4')) { revisionRequested = true; return graphReply }
      return json({})
    }) })
    const docId = `scope-hydration-${count}-${savedProject}-${status}`
    client.setDocId(docId)
    const discoveries = []
    const fetchImpl = vi.fn(async (url, init = {}) => {
      const parsed = new URL(url, window.location.origin)
      if (parsed.pathname.endsWith('/corpus-options')) return manifestReply
      if (parsed.pathname.endsWith('/runs')) {
        if (init.method === 'POST') return json({ run_id: `${docId}-run`, state: 'finished' }, 202)
        discoveries.push(Object.fromEntries(parsed.searchParams))
        return json(status === 200 ? { runs: [] } : { detail: 'lab_run_project_mismatch' }, status)
      }
      return json({})
    })
    vi.stubGlobal('fetch', fetchImpl)
    const previousToken = localStorage.getItem('leaf.jwt')
    localStorage.setItem('leaf.jwt', `e30.${btoa(JSON.stringify({ sub: 'scope-hydration-owner' }))}.test`)
    let view
    try {
      view = render(<GraphView client={client} />)
      await waitFor(() => expect(client.state.headLoaded).toBe(true))
      expect(discoveries).toEqual([])
      fireEvent.click(screen.getByRole('button', { name: 'Open', exact: true }))
      await waitFor(() => expect(revisionRequested).toBe(true))
      expect(discoveries).toEqual([])
      await act(async () => { releaseGraph(json({ revision: 4, graph })) })
      if (count) {
        await waitFor(() => expect(fetchImpl.mock.calls.some(([url]) => String(url).includes('/corpus-options'))).toBe(true))
        expect(discoveries).toEqual([])
        await act(async () => { releaseManifest(json(response)) })
      }
      await waitFor(() => expect(discoveries.length).toBeGreaterThan(0))
      expect(discoveries.every(query => query.doc_id === docId && query.project_id === savedProject)).toBe(true)
      if (status === 422) expect(await screen.findByText('Previous runs could not be checked. Recover before starting another run.')).toBeVisible()
      else expect(await screen.findByRole('button', { name: 'Run saved revision r4' })).toBeEnabled()
      expect(fetchImpl.mock.calls.every(([, init = {}]) => (init.method || 'GET') === 'GET')).toBe(true)
      expect(client.state.restoredGraph).toEqual(graph)
      if (count && status === 200) {
        const run = screen.getByRole('button', { name: 'Run saved revision r4' })
        const posts = () => fetchImpl.mock.calls.filter(([, init]) => init?.method === 'POST')
        fireEvent.click(run)
        let panel = await screen.findByRole('region', { name: 'Confirm corpus evaluation' })
        expect(within(panel).getAllByRole('listitem')).toHaveLength(count)
        for (const row of within(panel).getAllByRole('listitem')) {
          expect(row).toHaveTextContent(corpusId)
          expect(row).toHaveTextContent(suiteId)
        }
        fireEvent.click(within(panel).getByRole('button', { name: 'Cancel' }))
        expect(posts()).toHaveLength(0)
        fireEvent.click(run)
        panel = await screen.findByRole('region', { name: 'Confirm corpus evaluation' })
        fireEvent.click(within(panel).getByRole('button', { name: 'Confirm evaluation' }))
        await waitFor(() => expect(posts()).toHaveLength(1))
        expect(JSON.parse(posts()[0][1].body)).toMatchObject({ graph_revision: 4, project_id: savedProject })
      }
    } finally {
      view?.unmount()
      if (previousToken === null) localStorage.removeItem('leaf.jwt')
      else localStorage.setItem('leaf.jwt', previousToken)
    }
  })

  it.each([[1, false], [3, false], [3, true]])('L03 cold saved corpus Open waits for %i pinned blocks with a second reveal %s', async (blockCount, revealAgain) => {
    const response = options()
    response.manifest.settings_schema.properties.parameters = {
      type: 'object', additionalProperties: false,
      properties: { seed: { type: 'integer', minimum: 0, maximum: 4294967295 } },
    }
    response.manifest.ui_schema.labels = { parameters: 'Evaluation policy overrides' }
    let graph = emptyGraph()
    for (let i = 0; i < blockCount; i += 1) graph = addBlock(graph, response.manifest)
    for (const block of graph.blocks) block.settings = { project_id: project,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } }
    const saved = {}
    const client = clientFor(graph, saved)
    const pending = []
    const fetchImpl = vi.fn(async url => {
      const result = { ok: true, status: 200,
        json: async () => String(url).includes('/corpus-options') ? response : { runs: [] } }
      return String(url).includes('/corpus-options')
        ? new Promise(resolve => pending.push(() => resolve(result))) : result
    })
    vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView client={client} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Open', exact: true }))
    await waitFor(() => expect(pending).toHaveLength(1))
    const readiness = within(screen.getByRole('region', { name: 'Graph readiness' }))
    const expectLoading = () => {
      expect(readiness.getByRole('status')).toHaveTextContent('Loading saved corpus controls')
      expect(readiness.queryByText('No valid graph')).not.toBeInTheDocument()
      expect(readiness.queryByText(/unknown block/i)).not.toBeInTheDocument()
      expect(readiness.getByRole('button', { name: /^Run/ })).toBeDisabled()
    }
    expectLoading()
    if (revealAgain) {
      view.rerender(<GraphView client={client} hidden />)
      view.rerender(<GraphView client={client} />)
      await waitFor(() => expect(pending).toHaveLength(2))
      await act(async () => { pending[0]() })
      expectLoading()
    }
    await act(async () => { pending.at(-1)() })
    await waitFor(() => expect(readiness.getByRole('status')).toHaveTextContent('Ready'))
    fireEvent.click(await screen.findByRole('button', { name: 'Select corpus-evaluator-1' }))
    const field = await screen.findByLabelText('Evaluation policy overrides (optional)')
    expect(field).toHaveValue('')
    expect(fetchImpl.mock.calls.some(([url]) => String(url).includes(`/corpus-options?project_id=${project}`))).toBe(true)
    expect(fetchImpl.mock.calls.every(([, init = {}]) => (init.method || 'GET') === 'GET')).toBe(true)
    expect(client.state.restoredGraph).toEqual(graph)
    expect(saved).toEqual({})
  })

  it('L03 cold saved corpus Open uses the ordinary workbench and singleton client', async () => {
    const response = options()
    response.manifest.settings_schema.properties.parameters = {
      type: 'object', additionalProperties: false,
      properties: { seed: { type: 'integer', minimum: 0, maximum: 4294967295 } },
    }
    response.manifest.ui_schema.labels = { parameters: 'Evaluation policy overrides' }
    const graph = addBlock(emptyGraph(), response.manifest)
    graph.blocks[0].settings = { project_id: project,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } }
    const previousDoc = labArtifactsClient.currentDocId()
    const fetchImpl = vi.fn(async url => {
      const path = String(url).split('?')[0]
      const body = path.endsWith('/corpus-options') ? response : path.includes('/layout/') ? { layout: null }
        : path.endsWith('/runs') ? { runs: [] } : { revision: 2, graph, sha256: 'e'.repeat(64) }
      return { ok: true, status: 200, json: async () => body }
    })
    vi.stubGlobal('fetch', fetchImpl)
    labArtifactsClient.setDocId('l03-cold-workbench')
    try {
      render(<LabWorkbench status={{ state: 'on' }} route={{ view: 'graph', params: {} }} />)
      fireEvent.click(await screen.findByRole('button', { name: 'Open', exact: true }))
      fireEvent.click(await screen.findByRole('button', { name: 'Select corpus-evaluator-1' }))
      expect(await screen.findByLabelText('Evaluation policy overrides (optional)')).toHaveValue('')
      expect(fetchImpl.mock.calls.some(([url]) => String(url).includes(`/corpus-options?project_id=${project}`))).toBe(true)
      expect(fetchImpl.mock.calls.every(([, init = {}]) => (init.method || 'GET') === 'GET')).toBe(true)
    } finally {
      cleanup()
      labArtifactsClient.setDocId(previousDoc)
    }
  })

  it('L03 cold saved corpus manifest projection avoids a catalog request that exhausts the fetch budget', async () => {
    const response = options()
    response.manifest.settings_schema.properties.parameters = { type: 'object', additionalProperties: false,
      properties: { seed: { type: 'integer', minimum: 0, maximum: 4294967295 } } }
    response.manifest.ui_schema.labels = { parameters: 'Evaluation policy overrides' }
    const graph = addBlock(emptyGraph(), response.manifest)
    graph.blocks[0].settings = { project_id: project,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } }
    let fullCatalogAborted = 0
    const fetchImpl = vi.fn(async (url, init = {}) => {
      const request = new URL(String(url), 'https://fixture.invalid')
      if (request.pathname.endsWith('/corpus-options') && request.searchParams.get('manifest_only') !== 'true') {
        return new Promise((resolve, reject) => init.signal.addEventListener('abort', () => {
          fullCatalogAborted += 1
          reject(new DOMException('Aborted', 'AbortError'))
        }, { once: true }))
      }
      return { ok: true, status: 200, json: async () => request.pathname.endsWith('/corpus-options')
        ? { manifest: response.manifest, projects: [], materials: [], limited: false } : { runs: [] } }
    })
    vi.stubGlobal('fetch', fetchImpl)
    const client = clientFor(graph, {})
    render(<GraphView client={client} />)
    await screen.findByRole('button', { name: 'Open', exact: true })
    await screen.findByTestId('flow')
    vi.useFakeTimers()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Open', exact: true })) })
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    fireEvent.click(screen.getByRole('button', { name: 'Select corpus-evaluator-1' }))
    expect(screen.getByLabelText('Evaluation policy overrides (optional)')).toHaveValue('')
    expect(fullCatalogAborted).toBe(0)
    expect(fetchImpl.mock.calls.some(([url]) => String(url).includes('manifest_only=true'))).toBe(true)
    expect(fetchImpl.mock.calls.every(([, init = {}]) => (init.method || 'GET') === 'GET')).toBe(true)
    vi.useRealTimers()
  })

  it('L03 cold saved corpus offers an explicit read-only retry when manifest admission fails', async () => {
    const response = options()
    response.manifest.settings_schema.properties.parameters = { type: 'object', additionalProperties: false,
      properties: { seed: { type: 'integer', minimum: 0, maximum: 4294967295 } } }
    response.manifest.ui_schema.labels = { parameters: 'Evaluation policy overrides' }
    const graph = addBlock(emptyGraph(), response.manifest)
    graph.blocks[0].settings = { project_id: project,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } }
    let attempts = 0
    const fetchImpl = vi.fn(async url => {
      if (String(url).includes('/corpus-options')) {
        attempts += 1
        return { ok: attempts > 1, status: attempts > 1 ? 200 : 503,
          json: async () => ({ manifest: response.manifest, projects: [], materials: [], limited: false }) }
      }
      return { ok: true, status: 200, json: async () => ({ runs: [] }) }
    })
    vi.stubGlobal('fetch', fetchImpl)
    const client = clientFor(graph, {})
    render(<GraphView client={client} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Open', exact: true }))
    const retry = await screen.findByRole('button', { name: 'Retry corpus controls' })
    const readiness = within(screen.getByRole('region', { name: 'Graph readiness' }))
    expect(screen.getAllByRole('alert').some(node => node.textContent.includes('Saved corpus controls are unavailable.'))).toBe(true)
    expect(readiness.queryByText('No valid graph')).not.toBeInTheDocument()
    expect(readiness.getByRole('button', { name: /^Run/ })).toBeDisabled()
    expect(attempts).toBe(1)
    fireEvent.click(retry)
    fireEvent.click(await screen.findByRole('button', { name: 'Select corpus-evaluator-1' }))
    expect(await screen.findByLabelText('Evaluation policy overrides (optional)')).toHaveValue('')
    expect(attempts).toBe(2)
    expect(fetchImpl.mock.calls.filter(([url]) => String(url).includes('/corpus-options'))
      .every(([url]) => String(url).includes('manifest_only=true'))).toBe(true)
    expect(fetchImpl.mock.calls.every(([, init = {}]) => (init.method || 'GET') === 'GET')).toBe(true)
    expect(client.state.restoredGraph).toEqual(graph)
  })

  it.each(['accepted', 'refused', 'superseded'])('waits for the current saved corpus admission when it is %s', async outcome => {
    const response = options()
    const nextProject = '22222222-2222-4333-8444-555555555555'
    const makeGraph = (projectId, count) => {
      let graph = emptyGraph()
      for (let i = 0; i < count; i += 1) graph = addBlock(graph, response.manifest)
      for (const block of graph.blocks) block.settings = {
        project_id: projectId,
        corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
        suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size },
      }
      return graph
    }
    const first = makeGraph(project, 1)
    // Opening a different revision needs its own response even within one project.
    const second = makeGraph(outcome === 'accepted' ? project : nextProject, 3)
    const client = clientFor(first, {})
    const pending = []
    vi.stubGlobal('fetch', vi.fn(async url => {
      const request = new URL(String(url), 'https://fixture.invalid')
      if (!request.pathname.endsWith('/corpus-options')) return { ok: true, json: async () => ({ runs: [] }) }
      expect(request.searchParams.get('manifest_only')).toBe('true')
      return new Promise(resolve => pending.push({
        projectId: request.searchParams.get('project_id'),
        settle: status => resolve({ status, ok: status === 200, json: async () => response }),
      }))
    }))
    const open = (docId, graph) => act(() => {
      client.setDocId(docId)
      client.takeGraph(graph)
    })
    const onRun = vi.fn()
    render(<GraphView client={client} onRun={onRun} />)
    open('warm-first', first)
    await waitFor(() => expect(pending).toHaveLength(1))
    await act(async () => { pending[0].settle(200) })
    const readiness = within(screen.getByRole('region', { name: 'Graph readiness' }))
    await readiness.findByText('Ready', { exact: true })
    const run = () => readiness.getByRole('button', { name: 'Run graph' })
    expect(run()).toBeEnabled()

    open('warm-second', second)
    await waitFor(() => expect(pending).toHaveLength(2))
    expect(pending[1].projectId).toBe(second.blocks[0].settings.project_id)
    expect(readiness.getByRole('status')).toHaveTextContent('Loading saved corpus controls')
    fireEvent.click(run())
    expect(run()).toBeDisabled()
    expect(onRun).not.toHaveBeenCalled()

    if (outcome === 'refused') {
      await act(async () => { pending[1].settle(403) })
      expect(await readiness.findByRole('alert')).toHaveTextContent('Saved corpus controls are unavailable')
      expect(run()).toBeDisabled()
      expect(client.state.restoredGraph).toEqual(second)
      return
    }
    if (outcome === 'superseded') {
      const third = makeGraph(project, 2)
      open('warm-third', third)
      await waitFor(() => expect(pending).toHaveLength(3))
      await act(async () => { pending[2].settle(200) })
      await readiness.findByText('Ready', { exact: true })
      await act(async () => { pending[1].settle(403) })
      expect(readiness.queryByRole('alert')).not.toBeInTheDocument()
      expect(client.state.restoredGraph).toEqual(third)
    } else {
      await act(async () => { pending[1].settle(200) })
      await readiness.findByText('Ready', { exact: true })
      expect(client.state.restoredGraph).toEqual(second)
    }
    expect(run()).toBeEnabled()
    expect(onRun).not.toHaveBeenCalled()
  })

  it.each([
    { change: 'a warm account switch', subject: 'second', warm: true, crossTab: false },
    { change: 'an account switch with a pending old response', subject: 'second', warm: false, crossTab: false },
    { change: 'a cross-tab role change for the same account', subject: 'first', warm: true, crossTab: true },
  ])('checks the current saved catalog after $change', async ({ subject, warm, crossTab }) => {
    const previousToken = localStorage.getItem('leaf.jwt')
    const token = (sub, role) => `e30.${btoa(JSON.stringify({ sub, role }))}.test`
    const firstToken = token('first', 'editor')
    const nextToken = token(subject, 'viewer')
    const response = options()
    const graph = addBlock(emptyGraph(), response.manifest)
    graph.blocks[0].settings = { project_id: project,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } }
    const client = clientFor(graph, {})
    const pending = []
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (!String(url).includes('/corpus-options?')) return { ok: true, json: async () => ({ runs: [] }) }
      return new Promise(resolve => pending.push({
        auth: new Headers(init.headers).get('Authorization'),
        settle: status => resolve({ status, ok: status === 200, json: async () => response }),
      }))
    }))
    localStorage.setItem('leaf.jwt', firstToken)
    try {
      render(<GraphView client={client} onRun={vi.fn()} />)
      act(() => client.takeGraph(graph))
      await waitFor(() => expect(pending).toHaveLength(1))
      const readiness = within(screen.getByRole('region', { name: 'Graph readiness' }))
      const run = () => readiness.getByRole('button', { name: 'Run graph' })
      if (warm) {
        await act(async () => { pending[0].settle(200) })
        await readiness.findByText('Ready', { exact: true })
        expect(run()).toBeEnabled()
      }

      act(() => {
        localStorage.setItem('leaf.jwt', nextToken)
        if (crossTab) window.dispatchEvent(new StorageEvent('storage', { key: 'leaf.jwt', newValue: nextToken }))
        else authLifecycle.stored.forEach(listener => listener())
      })
      await waitFor(() => expect(pending).toHaveLength(2))
      expect(pending.map(request => request.auth)).toEqual([`Bearer ${firstToken}`, `Bearer ${nextToken}`])
      if (!warm) await act(async () => { pending[0].settle(200) })
      expect(run()).toBeDisabled()
      await act(async () => { pending[1].settle(403) })
      expect(await readiness.findByRole('alert')).toHaveTextContent('Saved corpus controls are unavailable')
      expect(run()).toBeDisabled()
      fireEvent.click(readiness.getByRole('button', { name: 'Retry corpus controls' }))
      await waitFor(() => expect(pending).toHaveLength(3))
      expect(pending[2].auth).toBe(`Bearer ${nextToken}`)
      await act(async () => { pending[2].settle(200) })
      await readiness.findByText('Ready', { exact: true })
      expect(run()).toBeEnabled()
      expect(client.state.restoredGraph).toEqual(graph)
    } finally {
      cleanup()
      if (previousToken === null) localStorage.removeItem('leaf.jwt')
      else localStorage.setItem('leaf.jwt', previousToken)
    }
  })

  it('restores ordinary readiness when the last unresolved corpus block is removed from the draft', async () => {
    const { manifest } = options()
    const graph = addBlock(addBlock(emptyGraph(), registry['constant@1.0.0']), manifest)
    graph.blocks[0].settings = { value: 2 }
    graph.blocks[1].settings = { project_id: project,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } }
    const client = clientFor(graph, {})
    const fetchImpl = vi.fn(async url => String(url).includes('/corpus-options')
      ? { ok: false, status: 403 }
      : { ok: true, json: async () => ({ runs: [] }) })
    vi.stubGlobal('fetch', fetchImpl)
    const onRun = vi.fn()
    render(<GraphView client={client} onRun={onRun} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Open', exact: true }))
    const readiness = within(screen.getByRole('region', { name: 'Graph readiness' }))
    await readiness.findByRole('button', { name: 'Retry corpus controls' })
    expect(readiness.getByRole('button', { name: /^Run/ })).toBeDisabled()

    fireEvent.click(await screen.findByRole('button', { name: 'Select corpus-evaluator-1' }))
    fireEvent.click(screen.getByRole('button', { name: 'Remove block' }))
    await readiness.findByText('Ready', { exact: true })
    expect(readiness.queryByRole('alert')).not.toBeInTheDocument()
    fireEvent.click(readiness.getByRole('button', { name: /^Run/ }))
    expect(onRun).toHaveBeenCalledOnce()
    expect(onRun.mock.calls[0][0].blocks).toEqual([graph.blocks[0]])
    expect(client.state.restoredGraph).toEqual(graph)
    expect(fetchImpl.mock.calls.every(([, init = {}]) => (init.method || 'GET') === 'GET')).toBe(true)
  })

  // Retry once after observed 5s parallel CI timeouts to avoid expensive whole-job reruns.
  it('selects named project originals and saves/reloads immutable descriptors with existing graph links', { retry: 1 }, async () => {
    let graph = addBlock(emptyGraph(), registry['constant@1.0.0'])
    graph = addBlock(graph, registry['constant@1.0.0'])
    graph.blocks[0].settings = { value: 2 }; graph.blocks[1].settings = { value: 3 }
    graph = addBlock(graph, registry['add@1.0.0'])
    graph.pipes = [{ from: { node: 'constant-1', port: 'result' }, to: { node: 'add-1', port: 'value' } },
      { from: { node: 'constant-2', port: 'result' }, to: { node: 'add-1', port: 'auxiliary' } }]
    const saved = {}
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => options() })))
    const client = clientFor(graph, saved)
    const takeGraph = vi.spyOn(client, 'takeGraph')
    const view = render(<GraphView initialDocument={graph} client={client} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Evaluate project corpus' }))
    await screen.findByRole('option', { name: 'Shared research project' })
    fireEvent.change(screen.getByLabelText('Project'), { target: { value: project } })
    await screen.findByRole('option', { name: `${material.name} · ${material.sha256.slice(0, 8)}` })
    fireEvent.change(screen.getByLabelText('Original corpus'), { target: { value: corpusId } })
    fireEvent.change(screen.getByLabelText('Evaluation suite'), { target: { value: suiteId } })
    expect(screen.getByLabelText('Project')).toHaveValue(project)
    expect(screen.getByLabelText('Original corpus')).toHaveValue(corpusId)
    expect(screen.getByLabelText('Evaluation suite')).toHaveValue(suiteId)
    const add = screen.getByRole('button', { name: 'Add corpus evaluation' })
    await waitFor(() => expect(add).toBeEnabled())
    fireEvent.click(add)
    expect(screen.queryByText(/Wait for .*finish loading/)).toBeNull()
    expect(takeGraph).toHaveBeenCalledOnce()
    expect(client.state.restoredGraph.blocks.at(-1).registry.id).toBe('corpus-evaluator')
    await screen.findByTestId('corpus-evaluator-1')
    const block = () => saved.graph?.blocks.find(item => item.registry.id === 'corpus-evaluator')
    const save = screen.getByRole('button', { name: 'Save', exact: true })
    await waitFor(() => expect(save).toBeEnabled())
    fireEvent.click(save)
    await waitFor(() => expect(block()).toBeTruthy())
    expect(saved.graph.pipes).toEqual(graph.pipes)
    expect(block().settings).toEqual({ project_id: project,
      corpus: { material_id: corpusId, sha256: material.sha256, byte_size: material.byte_size },
      suite: { material_id: suiteId, sha256: suite.sha256, byte_size: suite.byte_size } })
    view.unmount()
    render(<GraphView initialDocument={saved.graph} client={clientFor(saved.graph, {})} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Evaluate project corpus' }))
    await waitFor(() => expect(screen.getByLabelText('Original corpus')).toHaveDisplayValue(`${material.name} · ${material.sha256.slice(0, 8)}`))
    expect(screen.getByLabelText('Evaluation suite')).toHaveDisplayValue(`${suite.name} · ${suite.sha256.slice(0, 8)}`)
    expect(screen.getByTestId('pipe-count')).toHaveTextContent('2')
    expect(screen.queryByRole('textbox', { name: /uuid/i })).toBeNull()
  })

  it('distinguishes same-name originals and retains the selected content descriptor', async () => {
    const data = options(), saved = {}, graph = emptyGraph()
    const second = { ...material, material_id: 'cccccccc-dddd-4eee-8fff-aaaaaaaaaaaa', sha256: 'f'.repeat(64) }
    data.materials.push(second)
    const fetchImpl = vi.fn(async () => ({ ok: true, json: async () => data }))
    vi.stubGlobal('fetch', fetchImpl)
    const client = clientFor(graph, saved)
    render(<GraphView initialDocument={graph} client={client} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Evaluate project corpus' }))
    await screen.findByRole('option', { name: 'Shared research project' })
    fireEvent.change(screen.getByLabelText('Project'), { target: { value: project } })
    const firstLabel = `${material.name} · ${material.sha256.slice(0, 8)}`
    const secondLabel = `${second.name} · ${second.sha256.slice(0, 8)}`
    await screen.findByRole('option', { name: firstLabel })
    expect(screen.getByRole('option', { name: secondLabel })).toHaveValue(second.material_id)
    fireEvent.change(screen.getByLabelText('Original corpus'), { target: { value: second.material_id } })
    fireEvent.change(screen.getByLabelText('Evaluation suite'), { target: { value: suiteId } })
    expect(screen.getByLabelText('Original corpus')).toHaveDisplayValue(secondLabel)
    fireEvent.click(screen.getByRole('button', { name: 'Add corpus evaluation' }))
    await waitFor(() => expect(client.state.restoredGraph.blocks.at(-1).registry.id).toBe('corpus-evaluator'))
    expect(client.state.restoredGraph.blocks.at(-1).settings.corpus).toEqual({ material_id: second.material_id, sha256: second.sha256, byte_size: second.byte_size })
    expect(fetchImpl.mock.calls.every(([, init = {}]) => (init.method || 'GET') === 'GET')).toBe(true)
  })

  it('drops pending project material replies on explicit logout', async () => {
    let deliver
    vi.stubGlobal('fetch', vi.fn(() => new Promise(resolve => { deliver = resolve })))
    render(<GraphView initialDocument={emptyGraph()} client={clientFor(emptyGraph(), {})} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Evaluate project corpus' }))
    await waitFor(() => expect(deliver).toBeTypeOf('function'))
    act(() => authLifecycle.logouts.forEach(logout => logout()))
    await act(async () => deliver({ ok: true, json: async () => options() }))
    expect(screen.queryByRole('region', { name: 'Project corpus evaluation' })).toBeNull()
    expect(screen.queryByRole('option', { name: `${material.name} · ${material.sha256.slice(0, 8)}` })).toBeNull()
  })
})

describe('durable run recovery', () => {
  const token = sub => `e30.${btoa(JSON.stringify({ sub }))}.test`
  const json = (body, status = 200) => ({ ok: status < 400, status, json: async () => body })
  const receiptId = () => `v1.${now}.${crypto.randomUUID().replaceAll('-', '')}`
  let previousToken
  beforeEach(() => {
    previousToken = localStorage.getItem('leaf.jwt')
    localStorage.setItem('leaf.jwt', token('recovery-owner'))
  })
  afterEach(() => {
    cleanup()
    serviceSession().human()
    if (previousToken === null) localStorage.removeItem('leaf.jwt')
    else localStorage.setItem('leaf.jwt', previousToken)
    Object.keys(localStorage).filter(key => key.startsWith('leaf.lab.run-receipts.v1:')).forEach(key => localStorage.removeItem(key))
    labValueStore.getRuns().filter(run => run.id.startsWith('durable-')).forEach(run => labValueStore.upsertRun(run.id, { state: 'finished' }))
  })
  function clientFor(docId, graph) {
    const client = createLabArtifactsClient({ fetchImpl: async url => json(url.endsWith('/head')
      ? { revision: 9 } : { revision: 9, graph }) })
    client.setDocId(docId)
    return client
  }
  function finalEvents(value) {
    return { events: [
      { seq: 0, kind: 'value', block_id: 'count-1', payload: { result: { data: value } } },
      { seq: 1, kind: 'finished', payload: {} },
    ] }
  }

  async function serviceIdentity(subject, issuer = 'https://service.example.test') {
    const session = serviceSession()
    const binding = '11111111-2222-4333-8444-555555555555'
    session.select(binding)
    expect(await session.probe({ origin: window.location.origin, fetchImpl: async () => json({
      authenticated: true, binding_id: binding, expires_at: new Date(now + 60000).toISOString(),
      identity: { sub: subject, subject, iss: issuer, tenant_id: 'service-tenant',
        org_id: 'service-org', principal_type: 'service' },
    }) })).toBe(true)
  }

  it('reconciles a service-session interrupted receipt after reload instead of executing twice', async () => {
    localStorage.removeItem('leaf.jwt')
    await serviceIdentity('service-recovery-owner')
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const docId = 'durable-service-interrupted', runId = `${docId}-run`, posts = []
    const fetchImpl = vi.fn(async (url, init) => {
      if (url.includes('/runs?')) return json({ runs: [] })
      if (init.method === 'POST') {
        posts.push(JSON.parse(init.body))
        if (posts.length === 1) throw new Error('Response lost after admission')
        return json({ run_id: runId, state: 'finished' }, 202)
      }
      if (url.includes('/events?')) return json(finalEvents(337))
      return json({ run_id: runId, state: 'finished', graph_revision: 9 })
    })
    vi.stubGlobal('fetch', fetchImpl)
    let view = render(<GraphView client={clientFor(docId, graph)} provider={provider} initialDocument={graph} />)
    openTelemetry()
    const run = await screen.findByRole('button', { name: 'Run saved revision r9' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    await screen.findByText('Run outcome unknown. Retry to recover this submission.')
    const key = Object.keys(localStorage).find(key => key.startsWith('leaf.lab.run-receipts.v1:') && key.includes(docId))
    expect(key).toBeTruthy()
    expect(JSON.parse(localStorage.getItem(key))).toContainEqual({ id: posts[0].submission_id, graphRevision: 9 })
    view.unmount()
    view = render(<GraphView client={clientFor(docId, graph)} provider={provider} initialDocument={graph} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Count')).getByText('337')).toBeVisible())
    expect(posts).toHaveLength(2)
    expect(posts[1]).toEqual({ ...posts[0], reconcile_only: true })
    expect(posts.filter(body => !body.reconcile_only)).toHaveLength(1)
    view.unmount()
  })

  it.each(['subject', 'issuer'])('isolates service-session retained evidence after the %s changes', async boundary => {
    localStorage.removeItem('leaf.jwt')
    await serviceIdentity('service-recovery-owner')
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const docId = `durable-service-${boundary}`, runId = `${docId}-run`
    let first = true
    const fetchImpl = vi.fn(async (url, init) => {
      if (url.includes('/runs?')) {
        const runs = first ? [{ run_id: runId, state: 'finished', graph_revision: 9,
          doc_id: docId, project_id: '', submission_id: receiptId() }] : []
        return json({ runs })
      }
      if (url.includes('/events?')) return json(finalEvents(349))
      return json({ run_id: runId, state: 'finished', graph_revision: 9 })
    })
    vi.stubGlobal('fetch', fetchImpl)
    const props = { client: clientFor(docId, graph), provider, initialDocument: graph }
    const view = render(<GraphView {...props} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Count')).getByText('349')).toBeVisible())
    first = false
    await act(async () => serviceIdentity(boundary === 'subject' ? 'other-owner' : 'service-recovery-owner',
      boundary === 'issuer' ? 'https://other-service.example.test' : undefined))
    view.rerender(<GraphView {...props} />)
    await screen.findByRole('button', { name: 'Run saved revision r9' })
    expect(within(cardNamed('Count')).queryByText('349')).toBeNull()
    expect(fetchImpl.mock.calls.some(([, init]) => init.method === 'POST')).toBe(false)
  })

  it.each(['reload', 'graph restoration'])('reconciles a persisted interrupted identity after %s before another execution', async recovery => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const docId = `durable-${recovery.replaceAll(' ', '-')}`, runId = `${docId}-run`
    let client = clientFor(docId, graph)
    const posts = []
    const fetchImpl = vi.fn(async (url, init) => {
      if (url.includes('/runs?')) return json({ runs: [] })
      if (init.method === 'POST') {
        const body = JSON.parse(init.body)
        posts.push(body)
        if (posts.length === 1) throw new Error('Response lost after admission')
        return json({ run_id: runId, state: 'finished' }, 202)
      }
      if (url.includes('/events?')) return json(finalEvents(137))
      return json({ run_id: runId, state: 'finished', graph_revision: 9 })
    })
    vi.stubGlobal('fetch', fetchImpl)
    let view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    openTelemetry()
    const run = await screen.findByRole('button', { name: 'Run saved revision r9' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    await screen.findByText('Run outcome unknown. Retry to recover this submission.')
    const receiptKey = Object.keys(localStorage).find(key => key.startsWith('leaf.lab.run-receipts.v1:') && key.includes(docId))
    expect(JSON.parse(localStorage.getItem(receiptKey))).toContainEqual({ id: posts[0].submission_id, graphRevision: 9 })
    if (recovery === 'reload') {
      view.unmount()
      client = clientFor(docId, graph)
      view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
      openTelemetry()
    } else {
      act(() => { client.setDocId(`${docId}-away`); client.takeGraph(graph) })
      await waitFor(() => expect(fetchImpl.mock.calls.some(([url]) => url.includes(`doc_id=${docId}-away`))).toBe(true))
      expect(posts).toHaveLength(1)
      act(() => { client.setDocId(docId); client.takeGraph(graph) })
    }
    await waitFor(() => expect(within(cardNamed('Count')).getByText('137')).toBeVisible())
    expect(posts).toHaveLength(2)
    expect(posts[1]).toEqual({ ...posts[0], reconcile_only: true })
    expect(posts.filter(body => !body.reconcile_only)).toHaveLength(1)
    expect(JSON.parse(localStorage.getItem(receiptKey))).toContainEqual({ id: posts[0].submission_id,
      graphRevision: 9, runId, state: 'finished' })
    expect(fetchImpl.mock.calls.some(([url]) => url.includes('/stream/runs'))).toBe(false)
    view.unmount()
  })

  it.each(['account', 'project'])('discovers a finished run without browser receipts and isolates a different %s', async boundary => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const docId = `durable-discover-${boundary}`, runId = `${docId}-run`, submission = receiptId()
    const client = clientFor(docId, graph)
    let project = 'project-one'
    const props = () => ({ client, provider, initialDocument: graph, route: { params: { project_id: project } } })
    const fetchImpl = vi.fn(async (url, init) => {
      if (url.includes('/runs?')) {
        const own = init.headers.Authorization === `Bearer ${token('recovery-owner')}` && url.includes('project_id=project-one')
        return json({ runs: own ? [{ run_id: runId, state: 'finished', graph_revision: 9,
          doc_id: docId, project_id: project, submission_id: submission }] : [] })
      }
      if (url.includes('/events?')) return json(finalEvents(241))
      return json({ run_id: runId, state: 'finished', graph_revision: 9 })
    })
    vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView {...props()} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Count')).getByText('241')).toBeVisible())
    const beforeSwitch = fetchImpl.mock.calls.length
    if (boundary === 'account') localStorage.setItem('leaf.jwt', token('different-owner'))
    else project = 'project-two'
    view.rerender(<GraphView {...props()} />)
    await screen.findByRole('button', { name: 'Run saved revision r9' })
    expect(within(cardNamed('Count')).queryByText('241')).toBeNull()
    expect(fetchImpl.mock.calls.slice(beforeSwitch).every(([url]) => url.includes('/runs?'))).toBe(true)
    expect(fetchImpl.mock.calls.some(([, init]) => init.method === 'POST')).toBe(false)
  })

  it.each(['account', 'project'])('does not reconcile another %s\'s persisted pending identity', async boundary => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = clientFor(`durable-pending-${boundary}`, graph), posts = []
    let project = 'project-one'
    const props = () => ({ client, provider, initialDocument: graph, route: { params: { project_id: project } } })
    const fetchImpl = vi.fn(async (url, init) => {
      if (url.includes('/runs?')) return json({ runs: [] })
      posts.push(JSON.parse(init.body))
      throw new Error('Submission response lost')
    })
    vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView {...props()} />)
    const run = await screen.findByRole('button', { name: 'Run saved revision r9' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    await screen.findByText('Run outcome unknown. Retry to recover this submission.')
    if (boundary === 'account') localStorage.setItem('leaf.jwt', token('different-owner'))
    else project = 'project-two'
    view.rerender(<GraphView {...props()} />)
    await screen.findByRole('button', { name: 'Run saved revision r9' })
    expect(posts).toHaveLength(1)
    expect(posts[0].reconcile_only).toBe(false)
    expect(screen.queryByRole('button', { name: 'Recover previous run' })).toBeNull()
  })

  it('keeps an absent interrupted identity unresolved across retries instead of submitting a replacement', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = clientFor('durable-missing', graph), posts = []
    const fetchImpl = vi.fn(async (url, init) => {
      if (url.includes('/runs?')) return json({ runs: [] })
      posts.push(JSON.parse(init.body))
      if (posts.length === 1) throw new Error('Connection interrupted')
      return json({ detail: 'lab_submission_missing' }, 409)
    })
    vi.stubGlobal('fetch', fetchImpl)
    render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    const run = await screen.findByRole('button', { name: 'Run saved revision r9' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    await screen.findByText('Run outcome unknown. Retry to recover this submission.')
    for (let retry = 0; retry < 2; retry++) {
      const recover = screen.getByRole('button', { name: 'Recover previous run' })
      await waitFor(() => expect(recover).toBeEnabled())
      fireEvent.click(recover)
      await waitFor(() => expect(posts).toHaveLength(retry + 2))
      expect(await screen.findByText('Previous submission was not found. Start a new run explicitly.')).toBeVisible()
    }
    expect(posts.slice(1)).toEqual([{ ...posts[0], reconcile_only: true }, { ...posts[0], reconcile_only: true }])
    expect(posts.filter(body => !body.reconcile_only)).toHaveLength(1)
  })

  it('reconnects an existing pending run on retry without starting another execution', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const docId = 'durable-active', runId = `${docId}-run`
    const client = clientFor(docId, graph)
    const fetchImpl = vi.fn(async url => {
      if (url.startsWith(`${config.apiBase}/api/lab/runs?`)) return json({ runs: [{ run_id: runId, state: 'running', graph_revision: 9,
        doc_id: docId, project_id: '', submission_id: receiptId() }] })
      return { ok: true, status: 200, body: new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode(`event: run\ndata: ${JSON.stringify({ run_id: runId,
          seq: 0, kind: 'value', block_id: 'count-1', payload: { result: { data: 193 } } })}\n\n`))
      } }) }
    })
    vi.stubGlobal('fetch', fetchImpl)
    render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Count')).getByText('193')).toBeVisible())
    const recover = screen.getByRole('button', { name: 'Recover previous run' })
    await waitFor(() => expect(recover).toBeEnabled())
    fireEvent.click(recover)
    expect(await screen.findByText('Previous run is still running. Its existing execution has been recovered.')).toBeVisible()
    expect(within(cardNamed('Count')).getByText('193')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Start a new deliberate run' })).toBeEnabled()
    expect(fetchImpl.mock.calls.some(([, init]) => init.method === 'POST')).toBe(false)
    expect(fetchImpl.mock.calls.filter(([url]) => url.includes('/stream/runs'))).toHaveLength(1)
  })

  it.each(['account', 'project'])('discards a late discovery response after the %s changes', async boundary => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const docId = `durable-late-${boundary}`, runId = `${docId}-run`
    const client = clientFor(docId, graph)
    let project = 'project-one', resolveDiscovery
    const props = () => ({ client, provider, initialDocument: graph, route: { params: { project_id: project } } })
    const fetchImpl = vi.fn().mockImplementationOnce(() => new Promise(resolve => { resolveDiscovery = resolve }))
      .mockResolvedValue(json({ runs: [] }))
    vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView {...props()} />)
    await waitFor(() => expect(resolveDiscovery).toBeTypeOf('function'))
    if (boundary === 'account') localStorage.setItem('leaf.jwt', token('different-owner'))
    else project = 'project-two'
    view.rerender(<GraphView {...props()} />)
    await screen.findByRole('button', { name: 'Run saved revision r9' })
    await act(async () => resolveDiscovery(json({ runs: [{ run_id: runId, state: 'finished', graph_revision: 9,
      doc_id: docId, project_id: 'project-one', submission_id: receiptId() }] })))
    expect(labValueStore.getRun(runId)).toBeUndefined()
    expect(fetchImpl.mock.calls.every(([url]) => url.includes('/runs?'))).toBe(true)
  })
})

describe('first-click live graph', () => {
  it('keeps graph timing apart from every card, block and pipe measurement', () => {
    const provider = hostProvider()
    let tick = 0
    const clock = () => tick++
    const { result } = renderHook(() => useLiveGraph({ provider, clock }))
    expect(labValueStore.getRun('local').timing.graph_latency).toEqual({ p50_us: null, p99_us: null, samples: 0 })
    act(() => result.current.onChange({ document: graphOf(provider, ['host-source', 'count']) }))
    const timing = labValueStore.getRun('local').timing
    expect(timing.graph_latency).toEqual({ p50_us: 1000, p99_us: 1000, samples: 1 })
    expect(timing.times).toEqual([1])
    expect(Object.keys(timing.measurements.pipes)).toHaveLength(1)
    for (const value of [...result.current.values, ...Object.values(timing.measurements.blocks), ...Object.values(timing.measurements.pipes)]) {
      expect(value.p50_us).toBeNull()
      expect(value.p99_us).toBeNull()
    }
    render(<LiveValues values={result.current.values} provider={provider} />)
    expect(within(cardNamed('Count')).getByText(sentence('latency_not_measured'))).toHaveAttribute('data-badge')
  })

  it('shows the bot sentence on an empty placeholder value card', () => {
    const provider = hostProvider()
    const { result } = renderHook(() => useLiveGraph({ provider, clock: fixedClock }))
    act(() => result.current.onChange({ document: addBlock(emptyGraph(), registry['adjust-none@1.0.0']) }))
    expect(result.current.values[0]).toMatchObject({ kind: 'empty', display: sentence('runs_on_bot') })
    render(<LiveValues values={result.current.values} provider={provider} />)
    expect(cards().getByText(sentence('runs_on_bot'))).toBeVisible()
    expect(cards().getByText(sentence('latency_not_measured'))).toBeVisible()
  })

  it.each(['placeholder', 'transform', 'settings'])('shows placement and Data out apart from the %s sample', kind => {
    const manifest = kind === 'placeholder' ? registry['adjust-none@1.0.0']
      : kind === 'transform' ? hostProvider().entries()['count@1.0.0'] : configManifest
    const graph = addBlock(emptyGraph(), manifest)
    const block = graph.blocks[0]
    if (kind === 'settings') block.settings = { k_min: 4 }
    const entries = { [`${manifest.id}@${manifest.version.semver}`]: manifest }
    const port = Object.keys(manifest.outputs)[0]
    const data = kind === 'placeholder' ? null : kind === 'transform' ? 0
      : runtime.evaluateGraph(graph, entries).values[block.id][port].data
    render(<BlockPanel block={block} document={graph} entries={entries} upstream={{ [`${block.id}/${port}`]: data }} />)
    fireEvent.click(screen.getByRole('tab', { name: 'Test' }))
    const panel = screen.getByRole('tabpanel')
    const view = within(panel)
    const placement = kind === 'placeholder' ? sentence('runs_on_bot') : kind === 'transform'
      ? sentence('browser_only_block') : 'Runs here as you edit and on the Lab server when you press Run.'
    expect(view.getAllByText(placement).length).toBe(kind === 'placeholder' ? 2 : 1)
    const dataOut = view.getByRole('heading', { name: 'Data out' }).nextElementSibling
    expect(within(dataOut).getByText(data === null ? sentence('runs_on_bot') : canonicalJSON(data))).toBeVisible()
    expect(view.getByRole('heading', { name: 'Declared sample, not a measurement' }).nextElementSibling)
      .toHaveTextContent(canonicalJSON(manifest.sample_output))
    if (kind === 'placeholder') expect(view.getByText(sentence('placeholder_block'))).toBeVisible()
    const text = [...panel.children].filter(child => !child.hidden).map(child => child.textContent).join(' ')
    expect(replacedWordsIn(text)).toEqual([])
  })

  it.each([false, null, undefined, { count: 2 }])('shows Data out %j without substituting its declared sample', data => {
    const manifest = configManifest
    const graph = addBlock(emptyGraph(), manifest)
    const block = { ...graph.blocks[0], settings: { k_min: 4 } }
    render(<BlockPanel block={block} document={graph} entries={{ 'kashbot2-config@1.0.0': manifest }}
      upstream={{ [`${block.id}/config-hash`]: data }} />)
    fireEvent.click(screen.getByRole('tab', { name: 'Test' }))
    const dataOut = screen.getByRole('heading', { name: 'Data out' }).nextElementSibling
    expect(within(dataOut).getByText(data == null ? 'No value' : canonicalJSON(data))).toBeVisible()
  })

  it.each(['canvas/GraphView.jsx', 'canvas/BlockPanel.jsx', 'runtime/placement.js', 'runtime/sha256.js'])('keeps color literals out of %s', path => {
    expect(colorLiteralsIn(readFileSync(`${process.cwd()}/src/lab/${path}`, 'utf8'))).toEqual([])
  })

  it('mounts a collapsed report-only rail beside Live values only when a controller is present', () => {
    const provider = hostProvider()
    const view = render(<LiveValues values={[]} provider={provider} />)
    expect(screen.queryByRole('complementary', { name: 'Tests and Keepers' })).toBeNull()
    provider.announce([{ source: 'evidence', as_of: now, data: { kind: 'controller', report_only: true,
      received_at: new Date(now).toISOString(), screen_trials: [], keepers: [],
      versions: { champion_digest: 'a'.repeat(64), latest: null } } }])
    view.rerender(<LiveValues values={[]} provider={provider} />)
    const rail = screen.getByRole('complementary', { name: 'Tests and Keepers' })
    expect(rail.previousElementSibling).toBe(screen.getByRole('region', { name: 'Values' }))
    expect(within(rail).getByText('Tests / Keepers').closest('details')).not.toHaveAttribute('open')
    expect(within(rail).getByText('Report only. Keep, Undo and combine run in the champion rule controller, not here.')).toBeVisible()
    expect(within(rail).queryAllByRole('button')).toHaveLength(0)
  })

  it('links to Test trade evidence preserving the supplied route parameters', async () => {
    const original = window.location.href
    const view = render(<GraphView route={{ view: 'graph', params: { embed: '1', channel: 'retained' } }} />)
    try {
      await screen.findByRole('region', { name: 'Strategy palette' })
      const link = screen.getByRole('link', { name: 'Test trade evidence' })
      expect(link).toHaveAttribute('href', '/app/lab/test-trade?embed=1&channel=retained')
      fireEvent.click(link)
      expect(window.location.pathname).toBe('/app/lab/test-trade')
      expect(window.location.search).toBe('?embed=1&channel=retained')
    } finally {
      view.unmount()
      window.history.replaceState({}, '', original)
    }
  })
  it('F2 renders only the affected memoised block for a value event without rendering GraphView', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: async () => ({ ok: true, json: async () => ({ revision: 4, graph }) }) })
    client.setDocId('render-isolation')
    labValueStore.upsertRun('render-isolation', { state: 'running', doc_id: 'render-isolation', graph_revision: 4 })
    const renderProbe = vi.fn()
    const view = render(<GraphView client={client} provider={provider} initialDocument={graph} renderProbe={renderProbe} />)
    openTelemetry()
    try {
      await waitFor(() => expect(screen.getByRole('button', { name: 'Run saved revision r4' })).toBeEnabled())
      await act(async () => {})
      renderProbe.mockClear()
      act(() => labValueStore.apply('render-isolation', { seq: 0, kind: 'value', block_id: 'count-1', payload: { result: { data: 81 } } }))
      expect(within(cardNamed('Count')).getByText('81')).toBeVisible()
      expect(renderProbe.mock.calls).toEqual([['block:count-1']])
    } finally {
      view.unmount()
      labValueStore.upsertRun('render-isolation', { state: 'finished' })
    }
  })

  it.each(['failed', 'suspended'])('F4 renders a first %s block event without a value', async kind => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: async () => ({ ok: true, json: async () => ({ revision: 4, graph }) }) })
    const runId = `first-error-${kind}`
    client.setDocId(runId)
    labValueStore.upsertRun(runId, { state: 'running', doc_id: runId, graph_revision: 4 })
    const view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    openTelemetry()
    try {
      await waitFor(() => expect(screen.getByRole('button', { name: 'Run saved revision r4' })).toBeEnabled())
      act(() => labValueStore.apply(runId, { seq: 0, kind, block_id: 'count-1', payload: { reason: 'worker-refused' } }))
      expect(within(cardNamed('Count')).getByText('error: worker-refused')).toBeVisible()
      expect(cardNamed('Count')).toHaveAttribute('data-value-kind', 'empty')
    } finally {
      view.unmount()
      labValueStore.upsertRun(runId, { state: 'finished' })
    }
  })

  it('F5 serialises concurrent clicks at 19 active runs and admits another after one finishes', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: async () => ({ ok: true, json: async () => ({ revision: 4, graph }) }) })
    client.setDocId('concurrent-runs')
    labValueStore.getRuns().filter(run => run.id !== 'local').forEach(run => labValueStore.upsertRun(run.id, { state: 'finished' }))
    for (let n = 0; n < 19; n++) labValueStore.upsertRun(`concurrent-${n}`, { state: 'running' })
    let accept
    const fetchImpl = vi.fn((url, init) => init.method === 'POST'
      ? new Promise(resolve => { accept = resolve })
      : Promise.resolve({ ok: true, status: 200, body: new ReadableStream({ start() {} }) }))
    vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    try {
      const run = await screen.findByRole('button', { name: 'Run saved revision r4' })
      await waitFor(() => expect(run).toBeEnabled())
      act(() => { fireEvent.click(run); fireEvent.click(run) })
      await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(1))
      expect(run).toBeDisabled()
      await act(async () => accept({ ok: true, status: 202, json: async () => ({ run_id: 'concurrent-19', state: 'queued' }) }))
      await waitFor(() => expect(run).toBeEnabled())
      expect(fetchImpl).toHaveBeenCalledTimes(2)
      act(() => labValueStore.upsertRun('concurrent-0', { state: 'finished' }))
      fireEvent.click(run)
      await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(3))
      await act(async () => accept({ ok: true, status: 202, json: async () => ({ run_id: 'concurrent-20', state: 'queued' }) }))
      await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(4))
      for (const id of ['concurrent-19', 'concurrent-20']) {
        expect(labValueStore.getRun(id)).toBeDefined()
        expect(fetchImpl.mock.calls.some(([url]) => url.includes(`runs=${id}&`))).toBe(true)
      }
    } finally {
      view.unmount()
      labValueStore.getRuns().filter(run => run.id.startsWith('concurrent-')).forEach(run => labValueStore.upsertRun(run.id, { state: 'finished' }))
    }
  })

  it('F5 refuses to submit at the hard cap and explains the active run limit', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: async () => ({ ok: true, json: async () => ({ revision: 4, graph }) }) })
    client.setDocId('hard-cap')
    labValueStore.getRuns().filter(run => run.id !== 'local').forEach(run => labValueStore.upsertRun(run.id, { state: 'finished' }))
    for (let n = 0; n < 20; n++) labValueStore.upsertRun(`hard-cap-${n}`, { state: 'running' })
    const fetchImpl = vi.fn(); vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    try {
      const run = await screen.findByRole('button', { name: 'Run saved revision r4' })
      await waitFor(() => expect(run).toBeEnabled())
      fireEvent.click(run)
      expect(screen.getByText('Too many active runs (20). Wait for one to finish.')).toBeVisible()
      expect(fetchImpl).not.toHaveBeenCalled()
      expect(run).toBeEnabled()
      for (let n = 0; n < 20; n++) expect(labValueStore.getRun(`hard-cap-${n}`).state).toBe('running')
    } finally {
      view.unmount()
      for (let n = 0; n < 20; n++) labValueStore.upsertRun(`hard-cap-${n}`, { state: 'finished' })
    }
  })

  it.each(['button', 'focus', 'focus-race'])('resumes a 401-paused stream via %s with fresh authority and its cursor', async method => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const runId = `canvas-resume-${method}`
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => ({ ok: true,
      json: async () => url.endsWith('/head') ? { revision: 4 } : { revision: 4, graph } })) })
    client.setDocId(`resume-${method}`)
    const previousToken = localStorage.getItem('leaf.jwt')
    const originalToken = ['fixture', 'before', method].join('-'), renewedToken = ['fixture', 'after', method].join('-')
    localStorage.setItem('leaf.jwt', originalToken)
    labValueStore.apply(runId, { seq: 7, kind: 'value', block_id: 'count-1', payload: { result: { data: 73 } } })
    let resolveUnauthorized
    const fetchImpl = vi.fn().mockResolvedValueOnce({ ok: true, status: 202, json: async () => ({ run_id: runId, state: 'running' }) })
      .mockImplementationOnce(() => method === 'focus-race'
        ? new Promise(resolve => { resolveUnauthorized = resolve }) : Promise.resolve({ ok: false, status: 401 }))
      .mockResolvedValueOnce({ ok: true, status: 200, body: new ReadableStream({ start() {} }) })
    vi.stubGlobal('fetch', fetchImpl)
    const register = vi.spyOn(labValueStore, 'setStreamControl')
    const view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    try {
      const run = await screen.findByRole('button', { name: 'Run saved revision r4' })
      await waitFor(() => expect(run).toBeEnabled())
      fireEvent.click(run)
      if (method === 'focus-race') {
        await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(2))
        localStorage.setItem('leaf.jwt', renewedToken)
        await act(async () => resolveUnauthorized({ ok: false, status: 401 }))
      }
      expect(await screen.findByText('Sign in again, then resume')).toBeVisible()
      expect(register).toHaveBeenCalledWith(runId, expect.objectContaining({ retry: expect.any(Function), stop: expect.any(Function) }))
      const control = register.mock.calls.find(([id]) => id === runId)[1]
      const retry = vi.spyOn(control, 'retry')
      if (method !== 'focus-race') {
        localStorage.setItem('leaf.jwt', originalToken)
        fireEvent(window, new Event('focus'))
        expect(retry).not.toHaveBeenCalled()
      } else expect(localStorage.getItem('leaf.jwt')).toBe(renewedToken)
      expect(fetchImpl).toHaveBeenCalledTimes(2)
      localStorage.setItem('leaf.jwt', renewedToken)
      if (method === 'button') fireEvent.click(screen.getByRole('button', { name: 'Resume' }))
      else {
        fireEvent(window, new Event('focus'))
        fireEvent(window, new Event('focus'))
      }
      await waitFor(() => expect(labValueStore.getRun(runId).transport.status).toBe('connected'))
      expect(retry).toHaveBeenCalledTimes(1)
      expect(fetchImpl).toHaveBeenCalledTimes(3)
      expect(fetchImpl.mock.calls[1][1].headers.Authorization).toBe(['Bearer', originalToken].join(' '))
      expect(fetchImpl.mock.calls[2][1].headers.Authorization).toBe(['Bearer', renewedToken].join(' '))
      expect(fetchImpl.mock.calls[2][1].headers['Last-Event-ID']).toBe(`${runId}:7`)
      expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull()
      view.unmount()
      labValueStore.setTransport(runId, { status: 'auth_expired' })
      expect(labValueStore.resume(runId)).toBe(false)
      fireEvent(window, new Event('focus'))
      expect(retry).toHaveBeenCalledTimes(1)
    } finally {
      view.unmount()
      labValueStore.upsertRun(runId, { state: 'finished' })
      if (previousToken === null) localStorage.removeItem('leaf.jwt')
      else localStorage.setItem('leaf.jwt', previousToken)
    }
  })

  it('keeps Run disabled until a saved head has loaded', async () => {
    let resolveHead
    const client = createLabArtifactsClient({ fetchImpl: () => new Promise(resolve => { resolveHead = resolve }) })
    const provider = hostProvider()
    render(<GraphView client={client} provider={provider} initialDocument={graphOf(provider, ['host-source', 'count'])} />)
    openTelemetry()
    await waitFor(() => expect(cardNamed('Count')).toBeVisible())
    expect(screen.getByRole('button', { name: 'Run graph' })).toBeDisabled()
    await act(async () => resolveHead({ ok: false, status: 404, json: async () => ({}) }))
    expect(screen.getByRole('button', { name: 'Run graph' })).toBeDisabled()
  })

  it('shows Save before running and submits nothing when the draft differs from the saved revision', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const saved = { ...graph, outputs: {} }
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => ({ ok: true,
      json: async () => url.endsWith('/head') ? { revision: 3 } : { revision: 3, graph: saved } })) })
    client.setDocId('run-different')
    const fetchImpl = vi.fn(); vi.stubGlobal('fetch', fetchImpl)
    render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    const run = await screen.findByRole('button', { name: 'Run saved revision r3' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    expect(await screen.findByText('Save before running')).toBeVisible()
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it('submits the matching saved revision and streams its block values into LiveValues', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => ({ ok: true,
      json: async () => url.endsWith('/head') ? { revision: 4 } : { revision: 4, graph } })) })
    client.setDocId('run-matching')
    const events = [
      { run_id: 'canvas-stream', seq: 0, kind: 'value', block_id: 'count-1', at: now, payload: { result: { data: 73, as_of: now } } },
      { run_id: 'canvas-stream', seq: 1, kind: 'finished', at: now, payload: {} },
    ].map(value => `event: run\ndata: ${JSON.stringify(value)}\n\n`).join('')
    const fetchImpl = vi.fn().mockResolvedValueOnce({ ok: true, status: 202, json: async () => ({ run_id: 'canvas-stream', state: 'queued' }) })
      .mockResolvedValueOnce({ ok: true, status: 200, body: new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode(events)); controller.close()
      } }) })
    vi.stubGlobal('fetch', fetchImpl)
    render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    openTelemetry()
    const run = await screen.findByRole('button', { name: 'Run saved revision r4' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    await waitFor(() => expect(within(cardNamed('Count')).getByText('73')).toBeVisible())
    expect(fetchImpl.mock.calls[0][0]).toBe(`${config.apiBase}/api/lab/runs`)
    expect(JSON.parse(fetchImpl.mock.calls[0][1].body)).toEqual({ doc_id: 'run-matching', graph_revision: 4,
      submission_id: expect.stringMatching(/^v1\.[0-9]{13}\.[0-9a-f]{32}$/), reconcile_only: false })
    expect(labValueStore.getBlock('canvas-stream', 'count-1').value.result.data).toBe(73)
  })

  it('recovers a lost response with the same intent and streams the existing run, then allows a new deliberate run', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => ({ ok: true,
      json: async () => url.endsWith('/head') ? { revision: 6 } : { revision: 6, graph } })) })
    client.setDocId('recover-lost')
    const fetchImpl = vi.fn().mockRejectedValueOnce(new Error('lost response'))
      .mockResolvedValueOnce({ ok: true, status: 202, json: async () => ({ run_id: 'recovered-lost', state: 'queued' }) })
      .mockResolvedValueOnce({ ok: true, status: 200, body: new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode('event: run\ndata: {"run_id":"recovered-lost","seq":0,"kind":"finished","payload":{}}\n\n'))
        controller.close()
      } }) })
      .mockResolvedValueOnce({ ok: true, status: 202, json: async () => ({ run_id: 'deliberate-next', state: 'finished' }) })
    vi.stubGlobal('fetch', fetchImpl)
    render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    const run = await screen.findByRole('button', { name: 'Run saved revision r6' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    const recover = await screen.findByRole('button', { name: 'Recover previous run' })
    await waitFor(() => expect(recover).toBeEnabled())
    fireEvent.click(recover)
    await waitFor(() => expect(labValueStore.getRun('recovered-lost')?.state).toBe('finished'))
    const first = JSON.parse(fetchImpl.mock.calls[0][1].body)
    const retry = JSON.parse(fetchImpl.mock.calls[1][1].body)
    expect(retry).toEqual({ ...first, reconcile_only: true })
    expect(fetchImpl.mock.calls[2][0]).toContain('/stream/runs?runs=recovered-lost')
    fireEvent.click(screen.getByRole('button', { name: 'Run saved revision r6' }))
    await waitFor(() => expect(labValueStore.getRun('deliberate-next')).toBeDefined())
    expect(JSON.parse(fetchImpl.mock.calls[3][1].body).submission_id).not.toBe(first.submission_id)
  })

  it('discards an in-flight run result after the signed-in account changes', async () => {
    const token = sub => `e30.${btoa(JSON.stringify({ sub }))}.test`
    localStorage.setItem('leaf.jwt', token('first-account'))
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => ({ ok: true,
      json: async () => url.endsWith('/head') ? { revision: 7 } : { revision: 7, graph } })) })
    client.setDocId('account-change')
    let resolveSubmission
    const fetchImpl = vi.fn((url, init) => init.method === 'GET'
      ? Promise.resolve({ ok: true, status: 200, json: async () => ({ runs: [] }) })
      : new Promise(resolve => { resolveSubmission = resolve }))
    vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    const run = await screen.findByRole('button', { name: 'Run saved revision r7' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    await waitFor(() => expect(resolveSubmission).toBeTypeOf('function'))
    localStorage.setItem('leaf.jwt', token('second-account'))
    view.rerender(<GraphView client={client} provider={provider} initialDocument={graph} />)
    await act(async () => resolveSubmission({ ok: true, status: 202,
      json: async () => ({ run_id: 'must-not-expose', state: 'queued' }) }))
    expect(labValueStore.getRun('must-not-expose')).toBeUndefined()
    expect(fetchImpl.mock.calls.filter(([, init]) => init.method === 'POST')).toHaveLength(1)
    localStorage.removeItem('leaf.jwt')
  })

  it.each(['active', 'unknown', 'pending'])('fences %s run state synchronously on explicit logout before provider navigation', async mode => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => ({ ok: true,
      json: async () => url.endsWith('/head') ? { revision: 8 } : { revision: 8, graph } })) })
    client.setDocId(`logout-${mode}`)
    const runId = `logout-${mode}-run`
    let resolveSubmission
    const cancelled = vi.fn()
    const fetchImpl = vi.fn(mode === 'pending' ? () => new Promise(resolve => { resolveSubmission = resolve })
      : mode === 'unknown' ? async () => { throw new Error('response lost') }
        : async url => url.includes('/stream/runs') ? { ok: true, status: 200,
          body: new ReadableStream({ start(controller) {
            controller.enqueue(new TextEncoder().encode(`event: run\ndata: ${JSON.stringify({ run_id: runId,
              seq: 0, kind: 'value', block_id: 'count-1', payload: { result: { data: 81 } } })}\n\n`))
          }, cancel: cancelled }) }
          : { ok: true, status: 202, json: async () => ({ run_id: runId, state: 'queued' }) })
    vi.stubGlobal('fetch', fetchImpl)
    const view = render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    openTelemetry()
    const run = await screen.findByRole('button', { name: 'Run saved revision r8' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    if (mode === 'active') await waitFor(() => expect(within(cardNamed('Count')).getByText('81')).toBeVisible())
    else if (mode === 'unknown') await screen.findByRole('button', { name: 'Recover previous run' })
    else await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(1))
    // auth.js publishes this before removing the token or awaiting its provider.
    act(() => { for (const listener of authLifecycle.logouts) listener() })
    expect(screen.queryByRole('button', { name: 'Recover previous run' })).toBeNull()
    expect(screen.queryByText('Run outcome unknown. Retry to recover this submission.')).toBeNull()
    expect(screen.getByRole('button', { name: 'Run saved revision r8' })).toBeDisabled()
    if (mode === 'active') {
      expect(within(cardNamed('Count')).queryByText('81')).toBeNull()
      await waitFor(() => expect(cancelled).toHaveBeenCalledTimes(1))
    }
    if (mode === 'pending') {
      await act(async () => resolveSubmission({ ok: true, status: 202,
        json: async () => ({ run_id: runId, state: 'queued' }) }))
      expect(labValueStore.getRun(runId)).toBeUndefined()
    }
    view.unmount()
    act(() => { for (const listener of authLifecycle.stored) listener() })
    if (mode === 'active') expect(cancelled).toHaveBeenCalledTimes(1)
    if (labValueStore.getRun(runId)) labValueStore.upsertRun(runId, { state: 'finished' })
  })

  it('renders a worker refusal code from a 422', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: vi.fn(async url => ({ ok: true,
      json: async () => url.endsWith('/head') ? { revision: 5 } : { revision: 5, graph } })) })
    client.setDocId('run-refused')
    const fetchImpl = vi.fn().mockResolvedValue({ ok: false, status: 422, json: async () => ({ detail: 'lab_graph_host_refused' }) })
    vi.stubGlobal('fetch', fetchImpl)
    render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    const run = await screen.findByRole('button', { name: 'Run saved revision r5' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    expect(await screen.findByText('lab_graph_host_refused')).toBeVisible()
    expect(fetchImpl).toHaveBeenCalledTimes(1)
  })

  it('reads local block displays and budget measurements from the shared local run', async () => {
    const provider = hostProvider(), graph = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: vi.fn().mockResolvedValue({ ok: false, status: 404 }) })
    render(<GraphView client={client} provider={provider} initialDocument={graph} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Count')).getByText('1')).toBeVisible())
    const original = labValueStore.getBlock('local', 'count-1').value.result
    expect(labValueStore.getRun('local').timing.times.length).toBeGreaterThan(0)
    act(() => labValueStore.setLocal([{ ...original, display: 91 }], labValueStore.getRun('local').timing))
    await waitFor(() => expect(within(cardNamed('Count')).getByText('91')).toBeVisible())
  })

  it.each(['matching', 'other kind', 'other version', 'malformed'])('reads %s host Code evidence through the selected inspector', async scenario => {
    const provider = createHostProvider({ framed: true })
    const digest = 'a'.repeat(64)
    const checks = Object.fromEntries(['builds', 'safety', 'contract', 'tests', 'speed', 'corpus']
      .map(name => [name, { status: 'pass' }]))
    checks.corpus.difference_count = 0
    checks.tests = { status: 'pass', passed: 12, total: 12 }
    checks.speed = { status: 'pass', p99_us: 0 }
    const identity = { kind: scenario === 'other kind' ? 'adjust-none' : 'count',
      version: scenario === 'other version' ? '2.0.0' : '1.0.0' }
    provider.announce([
      { source: 'block-checks', data: { ...identity, checks, digest,
        draftDigest: scenario === 'malformed' ? 'invalid' : digest } },
      { source: 'block-versions', data: { ...identity, versions: [
        { state: 'active', version: 'v2', restart_required: false },
        { state: 'pending', version: 'v3', restart_required: scenario === 'malformed' ? 'yes' : true },
      ] } },
    ])
    const entries = { ...registry, ...provider.entries() }
    const document = addBlock(emptyGraph(), entries['count@1.0.0'])
    const client = createLabArtifactsClient({ fetchImpl: vi.fn().mockResolvedValue({ ok: false, status: 404 }) })
    const view = render(<GraphView client={client} provider={provider} revision={1} initialDocument={document} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Select count-1' }))
    fireEvent.click(screen.getByRole('tab', { name: 'Code' }))
    const code = within(screen.getByRole('region', { name: 'Block code' }))
    const checkRows = within(code.getByRole('region', { name: 'Checks before it can be used' })).getAllByRole('listitem')
    expect(checkRows).toHaveLength(6)
    for (const row of checkRows) expect(row).toHaveAttribute('data-status', ['matching', 'malformed'].includes(scenario) ? 'pass' : 'pending')
    expect(globalThis.document.body).not.toHaveTextContent('request-use')
    if (scenario === 'matching') {
      expect(code.getByText('0 differ')).toBeVisible()
      expect(code.getByText(/v2.*live/)).toBeVisible()
      expect(code.getByText(/v3.*pending restart/)).toBeVisible()
      expect(code.getByText('Takes effect at the next restart')).toBeVisible()
      fireEvent.click(code.getByRole('button', { name: 'Use as a Change' }))
      expect(code.getByText(/python .*request-use/)).toHaveTextContent('request-use --manifest ./studio-block-check.json')
      expect(code.getByText(/Evidence digest:/)).toHaveTextContent(digest)
      act(() => provider.announce([{ source: 'block-checks', data: { ...identity, checks, digest: 'b'.repeat(64), draftDigest: digest } }]))
      view.rerender(<GraphView client={client} provider={provider} revision={2} initialDocument={document} />)
      expect(code.getByRole('button', { name: 'Use as a Change' })).toBeDisabled()
      expect(globalThis.document.body).not.toHaveTextContent('request-use')
    } else {
      expect(code.getByRole('button', { name: 'Use as a Change' })).toBeDisabled()
      if (scenario === 'malformed') expect(code.getByText('0 differ')).toBeVisible()
      else expect(code.queryByText('0 differ')).not.toBeInTheDocument()
      expect(code.queryByText(/v3.*pending restart/)).not.toBeInTheDocument()
      if (scenario !== 'malformed') expect(code.getByText('No version history supplied by the host.')).toBeVisible()
    }
  })

  it('P2-e hydrates the selected document head before enabling its first Save', async () => {
    let resolveHead
    const head = new Promise(resolve => { resolveHead = resolve })
    const fetchImpl = vi.fn((url, init) => init.method === 'GET' ? head : Promise.resolve({ ok: true,
      json: async () => ({ revision: 8, graph: JSON.parse(init.body).graph }) }))
    const client = createLabArtifactsClient({ fetchImpl })
    client.setDocId('selected')
    const provider = createHostProvider({ framed: true })
    const document = graphOf(hostProvider(), ['host-source', 'count'])
    const view = render(<GraphView client={client} provider={provider} revision={1} initialDocument={document} />)
    await screen.findByRole('region', { name: 'Strategy palette' })
    const save = screen.getByRole('button', { name: 'Save', exact: true })
    expect(fetchImpl).not.toHaveBeenCalled()
    expect(save).toBeDisabled()
    expect(save).not.toHaveAttribute('title', 'Loading head')
    act(() => provider.announce(rows))
    view.rerender(<GraphView client={client} provider={provider} revision={2} initialDocument={document} />)
    await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(1))
    expect(fetchImpl.mock.calls[0][0]).toBe(`${config.apiBase}/api/lab/docs/selected/head`)
    expect(save).toBeDisabled()
    expect(save).toHaveAttribute('title', 'Loading head')
    await act(async () => resolveHead({ ok: true, json: async () => ({ revision: 7 }) }))
    await waitFor(() => expect(save).toBeEnabled())
    fireEvent.click(save)
    await waitFor(() => expect(client.state.head).toBe(8))
    expect(JSON.parse(fetchImpl.mock.calls.find(([url]) => url.endsWith('/save'))[1].body).expected_head).toBe(7)
  })

  it('uses the Studio base, tenant and current bearer token for each source request', async () => {
    const scheme = 'Bearer'
    const auth = token => [scheme, token].join(' ')
    const authHeaderName = ['Author', 'ization'].join('')
    const originalBase = config.apiBase
    const originalToken = localStorage.getItem('leaf.jwt')
    config.apiBase = 'https://studio.example.test'
    localStorage.setItem('leaf.jwt', 'first-token')
    const fetchImpl = vi.fn(async url => ({ ok: true, json: async () =>
      url.endsWith('/api/jobs') ? { jobs: [], as_of: now } : { families: [], as_of: now } }))
    vi.stubGlobal('fetch', fetchImpl)
    const provider = createHostProvider({ framed: false })
    const document = graphOf(provider, ['studio-jobs'])
    document.blocks.push(...graphOf(provider, ['studio-capabilities']).blocks)
    const view = render(<GraphView initialDocument={document} />)
    openTelemetry()
    try {
      await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(3))
      for (const path of ['/api/jobs', '/api/capabilities']) {
        expect(fetchImpl).toHaveBeenCalledWith(`${config.apiBase}${path}`, expect.objectContaining({
          headers: expect.objectContaining({ accept: 'application/json', 'X-Tenant-Id': config.tenant, [authHeaderName]: auth('first-token') }),
        }))
      }
      await waitFor(() => expect(cardNamed('Jobs')).toBeVisible())
      localStorage.setItem('leaf.jwt', 'renewed-token')
      await act(async () => { globalThis.document.dispatchEvent(new Event('visibilitychange')) })
      await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(5))
      expect(fetchImpl.mock.calls.slice(3).every(([, init]) => init.headers[authHeaderName] === auth('renewed-token'))).toBe(true)
    } finally {
      view.unmount()
      config.apiBase = originalBase
      if (originalToken === null) localStorage.removeItem('leaf.jwt')
      else localStorage.setItem('leaf.jwt', originalToken)
    }
  })

  it('revalidates a restored draft after its source arrives without another canvas report', () => {
    const provider = createHostProvider({ framed: true })
    const document = graphOf(hostProvider(), ['host-source', 'count'])
    const { result, rerender } = renderHook(({ revision }) => useLiveGraph({ provider, revision, clock: fixedClock }),
      { initialProps: { revision: 1 } })
    const draft = { document, ready: false, problems: ['unknown block host-source@1.0.0'] }
    act(() => result.current.onChange(draft))
    expect(result.current.ready).toBe(false)
    expect(result.current.problems).toContain('unknown block host-source@1.0.0')
    act(() => provider.announce(rows))
    rerender({ revision: 2 })
    expect(result.current.draft).toBe(draft)
    expect(result.current.ready).toBe(true)
    expect(result.current.problems).toEqual([])
    render(<LiveValues values={result.current.values} provider={provider} />)
    expect(within(cardNamed('Count')).getByText('1')).toBeVisible()
  })

  it('observes supplied provider revisions when row values change with the same schema', async () => {
    const provider = hostProvider()
    const document = graphOf(provider, ['host-source', 'latest', 'field'])
    const view = render(<GraphView provider={provider} revision={1} initialDocument={document} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Field')).getByText('42')).toBeVisible())
    act(() => provider.announce([{ ...rows[0], data: { price: 73, marker: 'updated' } }]))
    view.rerender(<GraphView provider={provider} revision={2} initialDocument={document} />)
    await waitFor(() => expect(within(cardNamed('Field')).getByText('73')).toBeVisible())
    expect(within(cardNamed('Field')).queryByText('42')).toBeNull()
  })

  it('disposes local pollers when switching to a supplied provider', async () => {
    const dispose = vi.fn()
    const start = vi.fn().mockResolvedValue(undefined)
    vi.spyOn(runtime, 'createStudioSources').mockReturnValue({ poll: vi.fn(() => ({ start, dispose })) })
    const document = graphOf(createHostProvider({ framed: false }), ['studio-jobs'])
    const view = render(<GraphView initialDocument={document} />)
    await waitFor(() => expect(start).toHaveBeenCalledOnce())
    view.rerender(<GraphView provider={hostProvider()} initialDocument={document} />)
    expect(dispose).toHaveBeenCalledOnce()
  })

  it('replaces a successful Studio value with a source refusal for primitive rows', async () => {
    let sourceCalls = 0
    const fetchImpl = vi.fn(async url => url.endsWith('/head')
      ? { ok: false, status: 404, json: async () => ({}) }
      : { ok: true, json: async () => ({ jobs: ++sourceCalls === 1 ? [{ a: 7 }] : [123], as_of: now }) })
    vi.stubGlobal('fetch', fetchImpl)
    render(<GraphView initialDocument={graphOf(createHostProvider({ framed: false }), ['studio-jobs'])} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Jobs')).getByText('7')).toBeVisible())
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    await waitFor(() => expect(within(cardNamed('Jobs')).getByText('Error: source refused')).toBeVisible())
    expect(within(cardNamed('Jobs')).queryByText('7')).toBeNull()
  })

  it('advances source age every second and clears the ticker on unmount', () => {
    vi.spyOn(Date, 'now').mockRestore()
    vi.useFakeTimers()
    vi.setSystemTime(now)
    const provider = hostProvider()
    const { result, unmount } = renderHook(() => useLiveGraph({ provider, clock: fixedClock }))
    act(() => result.current.onChange({ document: graphOf(provider, ['host-source']), ready: true, problems: [] }))
    const view = render(<LiveValues values={result.current.values} provider={provider} />)
    expect(within(cardNamed('Dashboard source')).getByText('as of 0s ago')).toBeVisible()
    const count = result.current.measurements.blocks['host-source-1'].count
    act(() => vi.advanceTimersByTime(1000))
    view.rerender(<LiveValues values={result.current.values} provider={provider} />)
    expect(within(cardNamed('Dashboard source')).getByText('as of 1s ago')).toBeVisible()
    expect(result.current.measurements.blocks['host-source-1'].count).toBe(count)
    unmount()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('renders boolean fields as value cards', async () => {
    const provider = createHostProvider({ framed: true })
    provider.announce([{ source: 'markets', as_of: now, data: { active: true } }])
    const document = graphOf(provider, ['host-source', 'latest', 'field'])
    document.blocks.at(-1).settings.field = 'active'
    render(<GraphView provider={provider} initialDocument={document} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Field')).getByText('true')).toBeVisible())
    expect(cardNamed('Field')).toHaveAttribute('data-value-kind', 'value')
  })

  it('offers Studio reads and transforms, four inspector tabs, and Save', async () => {
    render(<GraphView />)
    openTelemetry()
    const palette = within(await screen.findByRole('region', { name: 'Strategy palette' }))
    for (const title of ['Jobs', 'Capabilities', 'Count', 'Latest', 'Field']) expect(palette.getByRole('button', { name: title })).toBeVisible()
    fireEvent.click(palette.getByRole('button', { name: 'Count' }))
    for (const name of ['Setup', 'Configure', 'Test', 'Code']) expect(screen.getByRole('tab', { name })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeVisible()
    expect(screen.getByText('Studio sources: jobs, capabilities')).toBeVisible()
  })

  it('remounts the canvas on a ledger restore and on taking or recovering edits', async () => {
    const provider = hostProvider()
    const mine = graphOf(provider, ['host-source', 'latest', 'field'])
    const theirs = graphOf(provider, ['host-source', 'count'])
    const client = createLabArtifactsClient({ fetchImpl: async () => ({ ok: true, json: async () => ({
      revision: 3, graph: theirs, sha256: 'a'.repeat(64), created_at: now / 1000,
    }) }) })
    render(<GraphView client={client} provider={provider} initialDocument={mine} />)
    openTelemetry()
    await waitFor(() => expect(cardNamed('Field')).toBeVisible())
    const originalFlow = screen.getByTestId('flow')
    await act(async () => { await client.restore('strategy', 1, 2) })
    await waitFor(() => expect(cardNamed('Count')).toBeVisible())
    expect(screen.getByTestId('flow')).not.toBe(originalFlow)
    expect(screen.queryByTestId('field-1')).not.toBeInTheDocument()
    act(() => client.takeGraph(mine))
    await waitFor(() => expect(cardNamed('Field')).toBeVisible())
    act(() => client.takeGraph(theirs))
    await waitFor(() => expect(cardNamed('Count')).toBeVisible())
  })

  it('starts exactly one jobs poller on adding Jobs and disposes it on removal', async () => {
    const fetchImpl = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ jobs: [{ a: 1 }, { a: 2 }], as_of: now }) })
    vi.stubGlobal('fetch', fetchImpl)
    const removeListener = vi.spyOn(document, 'removeEventListener')
    const view = render(<GraphView />)
    const palette = within(await screen.findByRole('region', { name: 'Strategy palette' }))
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([`${config.apiBase}/api/lab/docs/strategy/head`])
    fireEvent.click(palette.getByRole('button', { name: 'Jobs' }))
    await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(2))
    fireEvent.click(screen.getByRole('button', { name: 'Select studio-jobs-1' }))
    fireEvent.click(screen.getByRole('button', { name: 'Move studio-jobs-1' }))
    expect(fetchImpl).toHaveBeenCalledTimes(2)
    expect(fetchImpl.mock.calls[1][0]).toBe(`${config.apiBase}/api/jobs`)
    fireEvent.click(screen.getByRole('button', { name: 'Remove block' }))
    expect(removeListener).toHaveBeenCalledWith('visibilitychange', expect.any(Function))
    view.unmount()
  })

  it.each([[0, false], [60000, true]])('evaluates Jobs to Count with source age %s and latency', async (age, stale) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true,
      json: async () => ({ jobs: [{ a: 1 }, { a: 2 }], as_of: now - age }) }))
    const provider = createHostProvider({ framed: false })
    render(<GraphView initialDocument={graphOf(provider, ['studio-jobs', 'count'])} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Count')).getByText('2')).toBeVisible())
    expect(within(cardNamed('Count')).getByText(`as of ${age / 1000}s ago`)).toHaveAttribute('data-badge')
    expect(within(cardNamed('Count')).getByText(sentence('latency_not_measured'))).toHaveAttribute('data-badge')
    expect(within(cardNamed('Count')).queryByText('stale') !== null).toBe(stale)
  })

  it('shows a failed source as an empty card without exposing response text', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('private response')))
    const document = graphOf(createHostProvider({ framed: false }), ['studio-jobs'])
    const createProvider = vi.spyOn(hostProviderModule, 'createHostProvider')
    render(<GraphView initialDocument={document} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Jobs')).getByText('Error: source failed')).toBeVisible())
    expect(cardNamed('Jobs')).toHaveAttribute('data-value-kind', 'empty')
    const provider = createProvider.mock.results[0].value
    expect(provider.sources(document)[document.blocks[0].id].error.code).toBe('source-failed')
    expect(screen.queryByText(/private response/)).toBeNull()
  })

  it('offers Dashboard source and evaluates its row count locally', async () => {
    const provider = hostProvider()
    render(<GraphView provider={provider} initialDocument={graphOf(provider, ['host-source', 'count'])} />)
    openTelemetry()
    expect(await screen.findByRole('button', { name: 'Dashboard source' })).toBeVisible()
    await waitFor(() => expect(within(cardNamed('Count')).getByText('1')).toBeVisible())
    expect(screen.getByText('Dashboard sources: markets')).toBeVisible()
    expect(screen.queryByLabelText('Host source rows')).toBeNull()
  })

  it('renders latest price as a Value card retaining host provenance', async () => {
    const provider = hostProvider()
    render(<GraphView provider={provider} initialDocument={graphOf(provider, ['host-source', 'latest', 'field'])} />)
    openTelemetry()
    await waitFor(() => expect(within(cardNamed('Field')).getByText('42')).toBeVisible())
    expect(cardNamed('Field')).toHaveAttribute('data-value-kind', 'value')
    expect(within(cardNamed('Field')).getByText('host data')).toHaveAttribute('data-badge')
    expect(cards().queryByText('CANARY-5e1d')).toBeNull()
  })

  it('renders numeric row results with an inline Chart and the last value', async () => {
    const provider = hostProvider()
    render(<GraphView provider={provider} initialDocument={graphOf(provider, ['host-source'])} />)
    openTelemetry()
    await waitFor(() => expect(cardNamed('Dashboard source')).toHaveAttribute('data-value-kind', 'chart'))
    expect(cardNamed('Dashboard source').querySelector('svg')).toHaveAttribute('width', '240')
    expect(within(cardNamed('Dashboard source')).getByText('42')).toBeVisible()
  })

  it('lists the residency refusal and disables Run for a host to custom Strategy pipe', async () => {
    const provider = hostProvider()
    const onRun = vi.fn()
    render(<GraphView provider={provider} initialDocument={graphOf(provider, ['host-source', 'count', 'custom-strategy'])} onRun={onRun} />)
    expect(await screen.findByText(/host data cannot reach Strategy \(custom-strategy\)/)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Run graph' })).toBeDisabled()
    expect(onRun).not.toHaveBeenCalled()
  })

  it('refuses a new host to custom Strategy pipe in every render of the same act flush', () => {
    const provider = hostProvider()
    const renders = []
    const { result } = renderHook(() => {
      const live = useLiveGraph({ provider, clock: fixedClock })
      renders.push(live)
      return live
    })
    act(() => result.current.onChange({
      document: graphOf(provider, ['host-source', 'count']), ready: true, problems: [],
    }))
    expect(result.current.ready).toBe(true)

    const draft = { document: graphOf(provider, ['host-source', 'count', 'custom-strategy']), ready: true, problems: [] }
    const firstRender = renders.length
    act(() => result.current.onChange(draft))

    const changedRenders = renders.slice(firstRender)
    expect(changedRenders.length).toBeGreaterThan(0)
    for (const live of changedRenders) {
      expect(live.draft).toBe(draft)
      expect(live.ready).toBe(false)
      expect(live.problems).toEqual([
        'host data cannot reach Strategy (custom-strategy): it does not run in the browser',
      ])
      expect(live.result).toBeNull()
    }
  })

  it('re-evaluates provider announcements, keeps measurements summarized, and skips invalid drafts', async () => {
    let announce
    let invalidate
    let latest
    function Harness() {
      const [revision, setRevision] = useState(0)
      const [provider] = useState(() => createHostProvider({ framed: true, onChange: () => setRevision(value => value + 1) }))
      const live = useLiveGraph({ provider, revision, now: () => now, clock: fixedClock })
      latest = live
      useEffect(() => {
        provider.announce(rows)
        live.onChange({ document: graphOf(provider, ['host-source', 'count']), ready: true, problems: [] })
        announce = next => provider.announce(next)
        invalidate = () => {
          const document = graphOf(provider, ['host-source', 'count'])
          document.pipes = []
          live.onChange({ document, ready: false, problems: ['Input required'] })
        }
      }, [provider, live.onChange])
      return <LiveValues values={live.values} provider={provider} />
    }
    render(<Harness />)
    await waitFor(() => expect(within(cardNamed('Count')).getByText('1')).toBeVisible())
    const count = latest.measurements.blocks['count-1'].count
    act(() => announce([...rows, ...rows]))
    await waitFor(() => expect(within(cardNamed('Count')).getByText('2')).toBeVisible())
    expect(latest.measurements.blocks['count-1'].count).toBeGreaterThan(count)
    expect(latest.upstream['count-1/result']).toBe(2)
    expect(JSON.stringify(latest.measurements)).not.toContain('CANARY-5e1d')
    act(() => invalidate())
    expect(latest.result).toBeNull()
    expect(latest.ready).toBe(false)
  })

  it('keeps canary row values out of drafts proposed and run through the embedded bridge', async () => {
    let callbacks
    const bridge = { start: vi.fn(async () => { callbacks.onAdmitted() }), stop: vi.fn(),
      proposal: vi.fn().mockResolvedValue(true), run: vi.fn().mockResolvedValue(true) }
    const createHostBridge = next => { callbacks = next; return bridge }
    render(<LabWorkbench route={{ view: 'graph', params: {} }} status={{ state: 'on' }} embedded createHostBridge={createHostBridge} />)
    await screen.findByRole('region', { name: 'Dependency canvas' })
    act(() => callbacks.onSource(rows))
    const provider = hostProvider()
    let restored
    act(() => { restored = callbacks.onRestore({ document: graphOf(provider, ['host-source', 'latest', 'field']) }) })
    await act(async () => { await restored })
    await waitFor(() => expect(within(cardNamed('Field')).getByText('42')).toBeVisible())
    const run = screen.getByRole('button', { name: 'Run graph' })
    expect(run).toBeEnabled()
    fireEvent.click(run)
    await waitFor(() => expect(bridge.run).toHaveBeenCalledOnce())
    const draft = bridge.proposal.mock.calls.at(-1)[0]
    expect(draft.document.blocks).toHaveLength(3)
    expect(JSON.stringify(draft)).not.toContain('42')
    expect(JSON.stringify(draft)).not.toContain('CANARY-5e1d')
    expect(JSON.stringify(draft)).not.toContain('host_tainted')
  })
})
