import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Background, Controls, ReactFlow, ReactFlowProvider, useReactFlow } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import Palette, { BLOCK_MIME } from './Palette.jsx'
import Inspector from './Inspector.jsx'
import { OutputActionsContext } from './BlockPanel.jsx'
import NodeCard from './NodeCard.jsx'
import LatencyPipe from './LatencyPipe.jsx'
import { contract, resolveManifest, registry } from './registry.js'
import { addBlock, connectPipe, disconnectPipe, emptyGraph, missingInputs, pipeId, removeBlock, removeOutput, roundTrip, setOutput, updateSettings, validateGraph } from './graphDoc.js'
import { compatibleSources, connectionStatus } from './portCompat.js'
import { createDependencyLayoutRunner } from './dependencyLayout.js'
import { pushRecent } from './libraryCategories.js'
import { graphLayouts } from '../history/labArtifactsClient.js'
import { humanizeError } from '../../errorHumanize.js'

const nodeTypes = { block: NodeCard }
const edgeTypes = { latency: LatencyPipe }
const directionRefusal = 'Connect an output to an input'
const asPipe = connection => ({ from: { node: connection.source, port: connection.sourceHandle }, to: { node: connection.target, port: connection.targetHandle } })

function Editor({ initialDocument, onChange, entries, measurements, runId, upstream, codeEvidence, tools, onLoadTools }) {
  const [document, setDocument] = useState(() => roundTrip(initialDocument || emptyGraph()))
  const [initialLayoutDocument] = useState(document)
  const [layoutRunner] = useState(createDependencyLayoutRunner)
  const current = useRef(document)
  const [positions, setPositions] = useState({})
  const placed = useRef(positions)
  placed.current = positions
  const draft = graph => {
    const next = roundTrip(graph)
    graphLayouts.set(next, { positions: () => Object.fromEntries(graph.blocks.map((block, index) =>
      [block.id, placed.current[block.id] || { x: index * 370, y: 30 }])) })
    return next
  }
  const [selected, setSelected] = useState(null)
  const [armed, setArmed] = useState(null)
  const [pending, setPending] = useState(null)
  const [{ message, rejectedInput, repairSource }, setNotice] = useState({ message: '' })
  const setMessage = useCallback((message, rejectedInput) => setNotice({ message, rejectedInput }), [])
  const [layoutBusy, setLayoutBusy] = useState(false)
  const request = useRef(0)
  const canvas = useRef(null)
  const search = useRef(null)
  const flow = useReactFlow()
  const validation = useMemo(() => validateGraph(document, entries), [document, entries])
  const initialReported = useRef(false)
  useEffect(() => {
    if (initialReported.current) return
    initialReported.current = true
    const { ready, problems } = validation
    onChange?.({ document: draft(document), ready, problems })
  }, [document, onChange, validation])
  const commit = next => {
    // Deliver every draft so the host cannot retain an earlier valid graph.
    contract.schema(next, 'lab-graph.v1.schema.json')
    current.current = roundTrip(next)
    request.current += 1; layoutRunner.cancel(); setLayoutBusy(false)
    setDocument(current.current)
    const { ready, problems } = validateGraph(current.current, entries)
    onChange?.({ document: draft(current.current), ready, problems })
  }
  const connect = pipe => { commit(connectPipe(current.current, pipe, entries)); setMessage('Pipe connected') }
  const statusOfPipe = pipe => {
    try { return connectionStatus(current.current, pipe, entries) }
    catch (error) { return { ok: false, reason: humanizeError(error) } }
  }
  const disconnect = id => { commit(disconnectPipe(current.current, id)); setMessage('Pipe disconnected') }
  const remove = id => { commit(removeBlock(current.current, id)); setSelected(null) }
  const add = (manifest, position) => {
    try {
      if (!Object.values(entries).includes(manifest)) throw new Error('Block kind is not in this canvas registry')
      const bounds = canvas.current.getBoundingClientRect()
      const centre = position || flow.screenToFlowPosition({ x: bounds.left + bounds.width / 2, y: bounds.top + bounds.height / 2 })
      const next = addBlock(current.current, manifest)
      const id = next.blocks.at(-1).id
      setPositions(previous => {
        let placement = centre
        if (!position) {
          for (let index = 0; index < 50; index += 1) {
            placement = { x: centre.x + (index % 4) * 340, y: centre.y + Math.floor(index / 4) * 400 }
            if (!Object.values(previous).some(point =>
              placement.x < point.x + 310 && placement.x + 310 > point.x &&
              placement.y < point.y + 360 && placement.y + 360 > point.y)) break
          }
        }
        return { ...previous, [id]: placement }
      })
      commit(next); setSelected(id); setMessage(`${manifest.title} added`)
      try { pushRecent(globalThis.localStorage, manifest.id) } catch { /* Storage may be unavailable. */ }
    } catch (error) { setMessage(humanizeError(error)) }
  }
  const runLayout = useCallback(async (layoutDocument, dimensions, stored) => {
    const token = ++request.current
    try {
      const [next, saved] = await Promise.all([layoutRunner.run(layoutDocument, dimensions), stored])
      if (token !== request.current) return
      for (const block of layoutDocument.blocks) if (saved?.positions?.[block.id]) next[block.id] = saved.positions[block.id]
      setPositions(next); setMessage('Layout updated')
    } catch (error) { if (token === request.current) setMessage(humanizeError(error)) }
    finally { if (token === request.current) setLayoutBusy(false) }
  }, [layoutRunner, setMessage])
  const relayout = () => {
    setLayoutBusy(true)
    const dimensions = Object.fromEntries(flow.getNodes().map(node => [node.id, node.measured || {}]))
    runLayout(current.current, dimensions)
  }
  useEffect(() => {
    runLayout(initialLayoutDocument, {}, graphLayouts.get(initialDocument)?.load?.())
    return () => { request.current += 1; layoutRunner.cancel() }
    // Initial layout only. Editing never discards user positions.
  }, [initialLayoutDocument, layoutRunner, runLayout])

  const nodes = document.blocks.map((block, index) => {
    const { manifest, problem } = resolveManifest(block, entries)
    let settingsError = problem
    if (!problem) try { contract.validate(block.settings, manifest.settings_schema) } catch (error) { settingsError = error.message }
    const handleAllowed = (direction, name) => {
      if (problem) return { ok: false, reason: problem }
      if (!pending) return { ok: true, reason: '' }
      const pendingProblem = resolveManifest(document.blocks.find(item => item.id === pending.node), entries).problem
      if (pendingProblem) return { ok: false, reason: pendingProblem }
      if (pending.type === 'source' && direction === 'inputs') return connectionStatus(document,
        { from: { node: pending.node, port: pending.port }, to: { node: block.id, port: name } }, entries)
      if (pending.type === 'target' && direction === 'outputs') return connectionStatus(document,
        { from: { node: block.id, port: name }, to: { node: pending.node, port: pending.port } }, entries)
      return { ok: false, reason: directionRefusal }
    }
    return { id: block.id, type: 'block', position: positions[block.id] || { x: index * 370, y: 30 }, selected: selected === block.id,
      data: { manifest, unresolved: problem, missing: missingInputs(document, block, entries), settingsError,
        measurement: measurements.blocks?.[block.id], runId, blockId: block.id, pending, handleAllowed } }
  })
  const edges = document.pipes.map(pipe => {
    const source = resolveManifest(document.blocks.find(block => block.id === pipe.from.node), entries)
    const target = resolveManifest(document.blocks.find(block => block.id === pipe.to.node), entries)
    return { id: pipeId(pipe), type: 'latency',
    source: pipe.from.node, sourceHandle: pipe.from.port, target: pipe.to.node, targetHandle: pipe.to.port,
    data: { measurement: measurements.pipes?.[pipeId(pipe)], budget: source.problem || target.problem ? null : source.manifest.latency_budget_us, disconnect } }
  })
  const repairOptions = rejectedInput ? compatibleSources(document, rejectedInput, entries) : []
  const chosenSource = repairOptions.find(from => JSON.stringify(from) === repairSource)
  return <div className="lab-home lab-canvas-editor" data-canvas-editor tabIndex={-1} onKeyDown={event => {
    if (event.key === 'Escape') setArmed(null)
    if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey ||
      event.target.closest?.('input,textarea,select,[contenteditable="true"]') || event.currentTarget.closest('[hidden]')) return
    event.preventDefault(); search.current?.focus()
  }}>
    <Palette entries={entries} onAdd={add} armed={armed} onArm={setArmed} searchRef={search} tools={tools} onLoadTools={onLoadTools} />
    <section className="lab-canvas-region" aria-label="Dependency canvas">
      <header><h2>Dependency canvas</h2><button type="button" disabled={layoutBusy} title={layoutBusy ? 'Arranging the blocks. Please wait.' : undefined} onClick={relayout}>Relayout</button>
        <button type="button" onClick={() => flow.fitView({ maxZoom: 1, minZoom: 0.65, padding: 0.15 })}>Fit cards</button></header>
      <div className="lab-flow" ref={canvas} onDragOver={event => { event.preventDefault(); event.dataTransfer.dropEffect = 'copy' }}
        onDrop={event => {
          event.preventDefault()
          const manifest = Object.values(entries).find(item => item.id === event.dataTransfer.getData(BLOCK_MIME))
          if (manifest) add(manifest, flow.screenToFlowPosition({ x: event.clientX, y: event.clientY }))
          else setMessage('Block kind is not in this canvas registry')
        }}>
        <ReactFlow nodes={nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes}
          minZoom={0.1} maxZoom={3} fitView fitViewOptions={{ maxZoom: 1, minZoom: 0.65, padding: 0.15 }} nodesConnectable edgesReconnectable={false}
          onNodeClick={(_, node) => setSelected(node.id)} onPaneClick={event => {
            if (armed) { add(armed, flow.screenToFlowPosition({ x: event.clientX, y: event.clientY })); setArmed(null) }
            else setSelected(null)
          }}
          onNodesChange={changes => {
            const removed = changes.filter(change => change.type === 'remove').map(change => change.id)
            if (removed.length) {
              commit(removed.reduce((next, id) => removeBlock(next, id), current.current)); setSelected(null)
            }
            const moved = changes.filter(change => change.type === 'position' && change.position)
            if (moved.length) {
              request.current += 1; layoutRunner.cancel(); setLayoutBusy(false)
              setPositions(previous => ({ ...previous, ...Object.fromEntries(moved.map(change => [change.id, change.position])) }))
            }
            for (const change of changes) if (change.type === 'select' && change.selected) setSelected(change.id)
          }}
          onEdgesChange={changes => {
            const removed = new Set(changes.filter(change => change.type === 'remove').map(change => change.id))
            if (removed.size) commit({ ...current.current, pipes: current.current.pipes.filter(pipe => !removed.has(pipeId(pipe))) })
          }}
          onConnectStart={(_, params) => setPending({ node: params.nodeId, port: params.handleId, type: params.handleType })}
          onConnectEnd={(_, { fromHandle, toHandle, isValid }) => {
            setPending(null)
            if (isValid || !fromHandle || !toHandle) return
            if (fromHandle.type === toHandle.type) {
              if (fromHandle.nodeId !== toHandle.nodeId || fromHandle.id !== toHandle.id) setMessage(directionRefusal)
              return
            }
            // React Flow can skip validation for handles disabled during the drag.
            const [source, target] = fromHandle.type === 'source' ? [fromHandle, toHandle] : [toHandle, fromHandle]
            const pipe = {
              from: { node: source.nodeId, port: source.id },
              to: { node: target.nodeId, port: target.id },
            }
            const status = statusOfPipe(pipe)
            if (!status.ok) setMessage(status.reason, pipe.to)
          }}
          isValidConnection={connection => statusOfPipe(asPipe(connection)).ok}
          onConnect={connection => { try { connect(asPipe(connection)) } catch (error) { setMessage(humanizeError(error)) } }}>
          <Background color="var(--leaf-color-border)" /><Controls />
        </ReactFlow>
      </div>
      {!document.blocks.length && <p>Add a block from the palette to begin.</p>}
      <footer>
        <p role="status">{message}</p>
        {repairOptions.length > 0 && <form onSubmit={event => {
          event.preventDefault()
          if (!chosenSource) return
          try { connect({ from: chosenSource, to: rejectedInput }) }
          catch (error) { setMessage(humanizeError(error), rejectedInput) }
        }}>
          <label>Compatible sources for {rejectedInput.node} / {rejectedInput.port}
            <select value={chosenSource ? repairSource : ''} onChange={event => {
              const value = event.target.value
              setNotice(previous => ({ ...previous, repairSource: value }))
            }}>
              <option value="">Choose output</option>
              {repairOptions.map(from => <option key={`${from.node}/${from.port}`} value={JSON.stringify(from)}>{from.node} / {from.port}</option>)}
            </select>
          </label>
          <button type="submit" disabled={!chosenSource}>Connect pipe</button>
        </form>}
        <p>{validation.ready ? 'Ready' : 'Review the blocks and connections before continuing.'}</p>
      </footer>
    </section>
    <OutputActionsContext.Provider value={{ set: (name, endpoint) => commit(setOutput(current.current, name, endpoint, entries)),
      remove: name => commit(removeOutput(current.current, name)) }}>
    <Inspector block={document.blocks.find(block => block.id === selected)} document={document} entries={entries} upstream={upstream} codeEvidence={codeEvidence}
      onSettings={settings => commit(updateSettings(current.current, selected, settings, entries))}
      onConnect={connect} onDisconnect={disconnect} onRemove={remove} onClose={() => setSelected(null)} />
    </OutputActionsContext.Provider>
  </div>
}

export default function LabCanvas({ initialDocument, onChange, entries = registry, measurements = {}, runId = 'local', upstream = {}, codeEvidence, tools = [], onLoadTools }) {
  return <ReactFlowProvider><Editor initialDocument={initialDocument} onChange={onChange} entries={entries} measurements={measurements} runId={runId} upstream={upstream} codeEvidence={codeEvidence} tools={tools} onLoadTools={onLoadTools} /></ReactFlowProvider>
}
