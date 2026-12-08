// @vitest-environment node
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { Group, OrthographicCamera, Scene } from 'three'
import { drawingOrigin } from '../components/viewerLocalFrame.js'
import { solarGraphOverlay } from './solarGraphOverlay.js'
import { buildSolarGraphOverlayLayer } from './solarGraphOverlayLayer.js'
import {
  focusProjectSolarStrings, projectSolarDrawingView, SOLAR_PROJECT_DRAWING_CODES,
} from './solarProjectDrawingModel.js'

const ids = [
  'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
  'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
  'cccccccc-cccc-cccc-cccc-cccccccccccc',
  'dddddddd-dddd-dddd-dddd-dddddddddddd',
]
const other = 'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee'
const fields = ['organization_id', 'project_id', 'drawing_id', 'input_version_id']
const key = 'project:' + ids.join(':')
const lines = [{ pts: [[1, 2], [3, 4]], color: '#22c55e', route: { id: 'string', kind: 'string' } }]
const codes = [
  'READY', 'GRAPHLESS', 'SCENE_PENDING', 'BINDING_INVALID', 'SCOPE_STALE',
  'CONTEXT_INVALID', 'CONTEXT_MISMATCH', 'GRAPH_PAIR_INVALID',
  'GRAPH_UNREADABLE', 'INVALID_GRAPH', 'INVALID_SCALE', 'OVERLAY_LIMIT',
]

// Projection-valid fixture; hashes are format sentinels, not integrity receipts.
function fixture() {
  const solarBinding = { kind: 'project', ...Object.fromEntries(fields.map((f, i) => [f, ids[i]])) }
  const graph = {
    graph_schema_version: 1,
    project: { units: { compute_units: 'm', meters_per_unit: 2 } },
    frames: [], panels: [{ id: 'panel', centre: [2, 4] }],
    strings: [{ id: 'string', ordered_panel_refs: ['panel'], route: [[2, 4], [6, 8]] }],
    inverters: [], routes: [],
  }
  const intake = {
    entities: [],
    solar_design_graph: graph,
    solar_design_graph_sha256: 'a'.repeat(64),
  }
  const contextView = {
    context: {
      ...Object.fromEntries(fields.map((f, i) => [f, ids[i]])),
      head_version_id: ids[3], is_head: true, intake_sha256: 'b'.repeat(64),
    },
    intake, error: null, degraded_mode: false,
  }
  return { solarBinding, contextView, current: true,
    scene: { intake, drawingKey: key, current: true } }
}

const graphOf = input => input.contextView.intake.solar_design_graph
const boom = () => { throw new Error('unreadable') }
const getter = (object, name) => Object.defineProperty(object, name, {
  configurable: true, enumerable: true, get: boom,
})
// An accessor that returns the valid value: refused for being an accessor, not for throwing.
const held = (object, name) => {
  const value = object[name]
  return Object.defineProperty(object, name, {
    configurable: true, enumerable: true, get: () => value,
  })
}
const revoked = () => {
  const value = Proxy.revocable({}, {})
  value.revoke()
  return value.proxy
}
function freeze(value) {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    for (const child of Object.values(value)) freeze(child)
    Object.freeze(value)
  }
  return value
}
function expectRefused(input, reason) {
  expect(projectSolarDrawingView(input)).toEqual({
    mode: 'refused', intake: null, drawingKey: null, overlay: null, reason,
  })
}
// A ready engine scene as Viewer.getDrawingScene reports it, holding by default the
// frozen projectEngineObservationBinding shape for that document and the fixture key.
function engineScene(intake, ...proof) {
  return {
    intake, drawingKey: `engine:${intake.documentId}`, current: true,
    engineObservationBinding: proof.length ? proof[0]
      : Object.freeze({ documentId: intake.documentId, drawingKey: key }),
  }
}
function expectBase(input, reason) {
  const result = projectSolarDrawingView(input)
  expect(result).toEqual({
    mode: 'ready', intake: input.contextView.intake, drawingKey: key, overlay: null, reason,
  })
  expect(result.intake).toBe(input.contextView.intake)
}

describe('projectSolarDrawingView', () => {
  it('R13E-01 returns the identical exact canonical intake', () => {
    const input = fixture()
    const result = projectSolarDrawingView(input)
    expect(result).toEqual({
      mode: 'ready', intake: input.contextView.intake, drawingKey: key,
      overlay: { intake: input.contextView.intake, drawingKey: key, polylines: lines },
      reason: 'READY',
    })
    expect(result.intake).toBe(input.contextView.intake)
    expect(result.overlay.intake).toBe(input.contextView.intake)
    expect(SOLAR_PROJECT_DRAWING_CODES).toEqual(codes)
    expect(Object.isFrozen(SOLAR_PROJECT_DRAWING_CODES)).toBe(true)
  })

  it.each([['in', .0254], ['ft', .3048], ['m', 1]])(
    'puts a committed native rooftop string over its panel outlines in %s',
    (drawingUnits, scale) => {
      const source = JSON.parse(readFileSync(
        `${process.cwd()}/../data/rooftop_unsplit.intake.json`, 'utf8',
      ))
      const input = fixture()
      const { intake } = input.contextView
      const graph = graphOf(input)
      graph.rev = 6
      graph.project.units = { drawing_units: drawingUnits, meters_per_unit: scale, compute_units: 'm' }
      intake.polylines = ['840B', '8408'].map(handle => {
        const outline = source.polylines.find(polyline => polyline.handle === handle)
        return { ...outline, pts: outline.pts.map(point => point.map(axis => axis * .0254 / scale)) }
      })
      const centres = intake.polylines.map(({ pts }) => [0, 1].map(axis =>
        pts.reduce((sum, point) => sum + point[axis], 0) / pts.length))
      // Mirror the geometry written by solar-panels-from-drawing and solar-commit-solve.
      graph.panels = centres.map((centre, index) => ({
        id: `panel-${index}`, kind: 'panel', centre: centre.map(axis => axis * scale),
        extra: { centre_units: 'm' },
        provenance: { created_by: 'solar-panels-from-drawing', source_handle: intake.polylines[index].handle },
      }))
      const refs = graph.panels.map(panel => panel.id)
      const route = graph.panels.map(panel => [...panel.centre])
      graph.strings = [{
        id: 'string', kind: 'string', circuit_tag: 'S1', circuit_kind: 'String',
        ordered_panel_refs: refs, module_count: refs.length, from_ref: refs[0], to_ref: refs.at(-1),
        route, length_ft: Math.hypot(route[1][0] - route[0][0], route[1][1] - route[0][1]) / .3048,
        extra: { length_provenance: {
          source: 'derived', rule: 'panel-centre-path', point_units: 'm',
          length_units: 'ft', includes_home_runs: false,
        } },
      }]

      const view = projectSolarDrawingView(freeze(input))
      expect(view.reason).toBe('READY')
      expect(view.overlay.polylines).toHaveLength(1)
      // The same saved version opened in the CAD engine: a clean engine copy carrying
      // the App's observation proof draws the same strings over the engine scene.
      const engine = freeze({ source: 'engine', documentId: 'rooftop_unsplit.dxf', polylines: intake.polylines })
      const engineView = projectSolarDrawingView({ ...input, scene: engineScene(engine) })
      expect(engineView.reason).toBe('READY')
      expect(engineView.intake).toBe(intake)
      expect(engineView.drawingKey).toBe(key)
      expect(engineView.overlay.intake).toBe(engine)
      expect(engineView.overlay.drawingKey).toBe('engine:rooftop_unsplit.dxf')
      expect(engineView.overlay.polylines).toEqual(view.overlay.polylines)
      for (const { overlay } of [view, engineView]) drawsOverPanels(overlay, intake, centres, refs)
    },
  )

  // The Viewer line builder places the overlay's string over its panel centres and draws it.
  function drawsOverPanels(overlay, intake, centres, refs) {
    {
      const origin = drawingOrigin(intake.polylines)
      const layer = buildSolarGraphOverlayLayer(overlay.polylines, origin)
      try {
        const scene = new Scene()
        const root = new Group()
        root.position.set(origin.x, origin.y, 0)
        scene.add(root)
        root.add(layer.group)
        scene.updateMatrixWorld(true)
        const [mesh] = layer.group.children
        const vertices = mesh.geometry.getAttribute('position')
        expect(vertices.count).toBe(2)
        for (const [index, [x, y]] of centres.entries()) {
          expect(vertices.getX(index) + origin.x).toBeCloseTo(x, 4)
          expect(vertices.getY(index) + origin.y).toBeCloseTo(y, 4)
        }
        const extent = Math.hypot(centres[1][0] - centres[0][0], centres[1][1] - centres[0][1])
        const camera = new OrthographicCamera(-extent, extent, extent, -extent, 0, 200)
        camera.position.set(origin.x, origin.y, 100)
        camera.updateMatrixWorld(true)
        expect(layer.captureStringDraws(() => mesh.onAfterRender(null, scene, camera))).toEqual([
          { phase: 'saved', stringId: 'string', panelRefs: refs },
        ])
      } finally {
        layer.dispose()
      }
    }
  }

  it('reports a pending overlay when the engine override owns the ready scene', () => {
    const input = fixture()
    const documentId = 'rooftop_unsplit.dxf'
    const intake = { source: 'engine', documentId }
    expect(projectSolarDrawingView(input).reason).toBe('READY')
    expectBase({ ...input, scene: { intake, drawingKey: `engine:${documentId}`, current: true } }, 'SCENE_PENDING')
  })

  it('draws saved strings over the proven clean engine copy of the selected version', () => {
    const input = fixture()
    const engine = { source: 'engine', documentId: 'project.dxf' }
    const scene = engineScene(engine)
    const result = projectSolarDrawingView({ ...input, scene })
    expect(result).toEqual({
      mode: 'ready', intake: input.contextView.intake, drawingKey: key,
      overlay: { intake: engine, drawingKey: 'engine:project.dxf', polylines: lines, proof: scene.engineObservationBinding },
      reason: 'READY',
    })
    expect(result.intake).toBe(input.contextView.intake)
    expect(result.overlay.intake).toBe(engine)
    expect(result.overlay.proof).toBe(scene.engineObservationBinding)
  })

  it('keeps the overlay pending over an engine scene without the exact proof', () => {
    const input = fixture()
    const engine = { source: 'engine', documentId: 'project.dxf' }
    const proof = (patch = {}) => Object.freeze({ documentId: 'project.dxf', drawingKey: key, ...patch })
    const otherVersionKey = 'project:' + [...ids.slice(0, 3), other].join(':')
    const unproven = engineScene(engine)
    delete unproven.engineObservationBinding
    const cases = [
      unproven,
      engineScene(engine, null),
      engineScene(engine, undefined),
      engineScene(engine, proof({ documentId: 'other.dxf' })),
      engineScene(engine, proof({ drawingKey: otherVersionKey })),
      engineScene(engine, proof({ drawingKey: `engine:project.dxf` })),
      engineScene(engine, { documentId: 'project.dxf', drawingKey: key }),
      engineScene(engine, Object.freeze({ documentId: 'project.dxf', drawingKey: key, extra: true })),
      engineScene(engine, Object.freeze(held({ documentId: 'project.dxf', drawingKey: key }, 'documentId'))),
      { ...engineScene(engine), drawingKey: 'engine:other.dxf' },
      { ...engineScene(engine), drawingKey: key },
      { ...engineScene(engine), current: false },
      { ...engineScene(engine), current: 1 },
      engineScene({ ...engine, source: 'canonical' }),
      engineScene({ ...engine, documentId: '' }, proof({ documentId: '' })),
      engineScene({ source: 'engine', documentId: 7 }, proof({ documentId: 7 })),
    ]
    for (const scene of cases) expectBase({ ...input, scene }, 'SCENE_PENDING')
    const accessor = engineScene(engine)
    getter(accessor, 'engineObservationBinding')
    expectBase({ ...input, scene: accessor }, 'SCENE_PENDING')
  })

  it('keeps the canonical scene path unchanged when a proof is also present', () => {
    const input = fixture()
    const proof = Object.freeze({ documentId: 'project.dxf', drawingKey: key })
    const result = projectSolarDrawingView({ ...input, scene: { ...input.scene, engineObservationBinding: proof } })
    expect(result.overlay).toEqual({ intake: input.contextView.intake, drawingKey: key, polylines: lines })
    expect(result.overlay).not.toHaveProperty('proof')
    expectBase({ ...input, scene: { ...input.scene, intake: { ...input.contextView.intake },
      engineObservationBinding: proof } }, 'SCENE_PENDING')
  })

  it('draws a completed group beside saved strings only while the exact preview is present', () => {
    const input = fixture()
    const graph = graphOf(input)
    graph.rev = 3
    graph.frames.push({ id: 'roof' })
    graph.panels[0].frame_ref = 'roof'
    graph.panels.push({ id: 'other', frame_ref: 'roof', centre: [6, 8] })
    freeze(input)
    const saved = projectSolarDrawingView(input)
    const solvePreview = freeze({
      graph_sha256: input.contextView.intake.solar_design_graph_sha256,
      graph_revision: 3, frame_id: 'roof', groups: [['other', 'panel']],
    })
    const shown = projectSolarDrawingView({ ...input, solvePreview })
    expect(shown.intake).toBe(saved.intake)
    expect(shown.overlay.polylines).toEqual([...lines, { pts: [[3, 4], [1, 2]], color: '#60a5fa' }])
    for (const changes of [
      { graph_sha256: 'c'.repeat(64) }, { graph_revision: 2 }, { frame_id: 'other' },
      { groups: [['missing', 'panel']] }, { groups: [['other', 'other']] },
    ]) {
      expect(projectSolarDrawingView({ ...input, solvePreview: { ...solvePreview, ...changes } })).toEqual(saved)
    }
    expect(projectSolarDrawingView(getter({ ...input }, 'solvePreview'))).toEqual(saved)
    expect(projectSolarDrawingView({ ...input, solvePreview: null })).toEqual(saved)
  })

  it('projects terminal groups only when they cover the entire selected frame', () => {
    const input = fixture()
    const graph = graphOf(input)
    graph.rev = 3
    graph.frames.push({ id: 'roof' }, { id: 'adjacent' })
    graph.panels[0].frame_ref = 'roof'
    graph.panels.push({ id: 'second', frame_ref: 'roof', centre: [6, 8] },
      { id: 'adjacent-panel', frame_ref: 'adjacent', centre: [8, 10] })
    freeze(input)
    const saved = projectSolarDrawingView(input)
    const solvePreview = freeze({ terminal: true, job_id: other, frame_id: 'roof', graph_revision: 3,
      graph_sha256: input.contextView.intake.solar_design_graph_sha256, groups: [['second', 'panel']] })
    const shown = projectSolarDrawingView({ ...input, solvePreview })
    expect(shown.intake).toBe(saved.intake)
    expect(shown.overlay.polylines).toEqual([...lines, { pts: [[3, 4], [1, 2]], color: '#60a5fa' }])
    for (const groups of [[['second']], [['second', 'second']], [['second', 'adjacent-panel']]]) {
      expect(projectSolarDrawingView({ ...input, solvePreview: { ...solvePreview, groups } })).toEqual(saved)
    }
    expect(projectSolarDrawingView({ ...input, solvePreview: { ...solvePreview, job_id: null } })).toEqual(saved)
  })

  it('R13E-02 refuses missing or malformed canonical binding', () => {
    const good = fixture().solarBinding
    const cases = [
      undefined, null, [], Object.create(null), {}, { ...good, kind: 'standalone' },
      { ...good, extra: true }, { ...good, [Symbol('extra')]: true },
      getter({ ...good }, 'drawing_id'), revoked(),
      new Proxy(good, { ownKeys: boom }),
    ]
    for (const field of fields) {
      cases.push({ ...good, [field]: other.toUpperCase() })
      cases.push({ ...good, [field]: null })
      const missing = { ...good }
      delete missing[field]
      cases.push(missing)
    }
    for (const solarBinding of cases) {
      expectRefused({ ...fixture(), solarBinding }, 'BINDING_INVALID')
    }
    for (const input of [undefined, null, revoked(), getter(fixture(), 'solarBinding')]) {
      expectRefused(input, 'BINDING_INVALID')
    }
  })

  it('R13E-03 refuses a context from another project drawing or version', () => {
    for (const field of fields) {
      const input = fixture()
      input.contextView.context[field] = other
      expectRefused(input, 'CONTEXT_MISMATCH')
    }
    for (const current of [false, undefined, null, 1, 'true']) {
      expectRefused({ ...fixture(), current }, 'SCOPE_STALE')
    }
    expectRefused(getter(fixture(), 'current'), 'SCOPE_STALE')
    expectRefused(held(fixture(), 'current'), 'SCOPE_STALE')
    for (const contextView of [undefined, null, [], {}, revoked()]) {
      expectRefused({ ...fixture(), contextView }, 'CONTEXT_INVALID')
    }
    const changes = [
      input => getter(input, 'contextView'),
      input => getter(input.contextView, 'context'),
      input => getter(input.contextView, 'intake'),
      input => held(input.contextView, 'intake'),
      input => held(input.contextView.context, 'is_head'),
      input => { input.contextView.intake = [] },
      input => { input.contextView.intake = revoked() },
      input => { input.contextView.context = revoked() },
      input => { input.contextView.context.organization_id = 'bad' },
      input => { input.contextView.context.head_version_id = 'bad' },
      input => { input.contextView.context.is_head = false },
      input => { input.contextView.context.intake_sha256 = null },
      input => { input.contextView.context.intake_sha256 = 'b' },
      input => { input.contextView.context.intake_sha256 = 'b'.repeat(63) },
      input => { input.contextView.context.intake_sha256 = 'b'.repeat(65) },
      // Head consistency in both directions: is_head true with another head refuses too.
      input => { input.contextView.context.head_version_id = other },
      // Exact types: an upper-case digest and a non-boolean head flag refuse too.
      input => { input.contextView.context.intake_sha256 = 'B'.repeat(64) },
      input => { input.contextView.context.is_head = 1 },
      input => { input.contextView.context.is_head = '1' },
      input => {
        input.contextView.context.head_version_id = other
        input.contextView.context.is_head = null
      },
    ]
    for (const change of changes) {
      const input = fixture()
      change(input)
      expectRefused(input, 'CONTEXT_INVALID')
    }
  })

  it('R13E-04 never accepts or returns a standalone intake or graph passed beside the context', () => {
    const input = fixture()
    for (const name of ['intake', 'standaloneIntake', 'graph', 'previousIntake']) getter(input, name)
    input.scene.intake = { entities: [], solar_design_graph: graphOf(fixture()) }
    expectBase(input, 'SCENE_PENDING')
    input.scene.intake = input.contextView.intake
    const result = projectSolarDrawingView(input)
    expect(result.reason).toBe('READY')
    expect(result.intake).toBe(input.contextView.intake)
    expect(result.overlay.polylines).toEqual(lines)
  })

  it('R13E-05 presents graphless canonical intake without a starter fallback', () => {
    const input = fixture()
    input.contextView.intake = { entities: [] }
    input.scene = null
    expectBase(input, 'GRAPHLESS')
  })

  it('R13E-06 presents the exact historical intake without substituting head', () => {
    const input = fixture()
    input.contextView.context.head_version_id = other
    input.contextView.context.is_head = false
    const result = projectSolarDrawingView(input)
    expect(result.reason).toBe('READY')
    expect(result.intake).toBe(input.contextView.intake)
    expect(result.drawingKey).toBe(key)
    expect(result.overlay.polylines).toEqual(lines)
    input.contextView.intake = { entities: [] }
    expectBase(input, 'GRAPHLESS')
  })

  it('R13E-07 hides an unreadable or unpaired graph overlay while retaining exact geometry', () => {
    const cases = [
      [input => { delete input.contextView.intake.solar_design_graph }, 'GRAPH_PAIR_INVALID'],
      [input => { delete input.contextView.intake.solar_design_graph_sha256 }, 'GRAPH_PAIR_INVALID'],
      [input => { input.contextView.intake.solar_design_graph_sha256 = null }, 'GRAPH_PAIR_INVALID'],
      [input => { input.contextView.intake.solar_design_graph_sha256 = 'A'.repeat(64) }, 'GRAPH_PAIR_INVALID'],
      [input => { input.contextView.intake.solar_design_graph_sha256 = 'a' }, 'GRAPH_PAIR_INVALID'],
      [input => { input.contextView.intake.solar_design_graph_sha256 = 'a'.repeat(63) }, 'GRAPH_PAIR_INVALID'],
      [input => { input.contextView.intake.solar_design_graph_sha256 = 'a'.repeat(65) }, 'GRAPH_PAIR_INVALID'],
      [input => { input.contextView.intake.solar_design_graph_sha256 = 'sha256:' + 'a'.repeat(64) }, 'GRAPH_PAIR_INVALID'],
      [input => { input.contextView.intake.solar_design_graph = null }, 'INVALID_GRAPH'],
      [input => { input.contextView.intake.solar_design_graph = undefined }, 'INVALID_GRAPH'],
      [input => { graphOf(input).graph_schema_version = 0 }, 'INVALID_GRAPH'],
      [input => { graphOf(input).strings[0].ordered_panel_refs = ['missing'] }, 'INVALID_GRAPH'],
      [input => { graphOf(input).project.units.meters_per_unit = 0 }, 'INVALID_SCALE'],
      [input => getter(input.contextView.intake, 'solar_design_graph'), 'GRAPH_UNREADABLE'],
      [input => getter(input.contextView.intake, 'solar_design_graph_sha256'), 'GRAPH_UNREADABLE'],
      [input => getter(graphOf(input).project, 'units'), 'GRAPH_UNREADABLE'],
      [input => { input.contextView.intake.solar_design_graph = revoked() }, 'GRAPH_UNREADABLE'],
      [input => getter(graphOf(input), 'panels'), 'INVALID_GRAPH'],
    ]
    for (const [change, reason] of cases) {
      const input = fixture()
      change(input)
      expectBase(input, reason)
    }
  })

  it('R13E-08 attaches overlay only to the matching ready scene', () => {
    const input = fixture()
    const good = input.scene
    const cases = [
      undefined, null, {}, revoked(), { ...good, intake: { ...good.intake } },
      { ...good, drawingKey: 'console:' + ids[2] },
      { ...good, drawingKey: 'engine:' + ids[2] },
      { ...good, drawingKey: key + ':old' },
      { ...good, current: false }, { ...good, current: 1 },
      getter({ ...good }, 'intake'), getter({ ...good }, 'drawingKey'),
      getter({ ...good }, 'current'),
    ]
    for (const scene of cases) expectBase({ ...input, scene }, 'SCENE_PENDING')
    expectBase(getter({ ...input }, 'scene'), 'SCENE_PENDING')
    expect(projectSolarDrawingView(input).overlay.polylines).toEqual(lines)
    expect(projectSolarDrawingView(input).reason).toBe('READY')
  })

  it('R13E-09 preserves inputs and uses the existing bounded graph projector', () => {
    const input = freeze(fixture())
    const before = JSON.stringify(input)
    expect(solarGraphOverlay(graphOf(input), { metersPerUnit: 2 })).toEqual({
      polylines: lines, refusal: null,
    })
    expect(projectSolarDrawingView(input).overlay.polylines).toEqual(lines)
    expect(JSON.stringify(input)).toBe(before)
    expect(solarGraphOverlay(graphOf(input), { metersPerUnit: 1 })).toEqual({
      polylines: [], refusal: 'invalid_graph',
    })
    const malformed = fixture()
    graphOf(malformed).strings[0].ordered_panel_refs = ['missing']
    expect(solarGraphOverlay(graphOf(malformed), { metersPerUnit: 2 })).toEqual({
      polylines: [], refusal: 'invalid_graph',
    })
    const large = fixture()
    graphOf(large).panels = new Array(100001)
    expect(solarGraphOverlay(graphOf(large), { metersPerUnit: 2 })).toEqual({
      polylines: [], refusal: 'overlay_limit',
    })
    expectBase(large, 'OVERLAY_LIMIT')
  })

  it('R13E-10 the module imports only the overlay projector and touches no Viewer, App or transport', () => {
    const source = readFileSync(`${process.cwd()}/src/solar/solarProjectDrawingModel.js`, 'utf8')
    const imports = source.split('\n').filter(line => /^import\s/.test(line))
    expect(imports).toEqual(["import { solarGraphOverlay } from './solarGraphOverlay.js'"])
    expect(/\b(?:Viewer|App|fetch|XMLHttpRequest|WebSocket|React)\b/.test(source)).toBe(false)
    expect(/\b(?:import|require)\s*\(|^export\s+.*\bfrom\s/m.test(source)).toBe(false)
  })
})

describe('focusProjectSolarStrings', () => {
  it.each([
    ['same row', [[1, 1], [2, 1], [3, 1]]],
    ['turn into an adjoining row', [[1, 1], [2, 1], [2, 2], [1, 2]]],
    ['hop across an aisle', [[1, 1], [2, 1], [12, 1], [13, 1]]],
  ])('shows the selected panel sequence for a %s without altering saved routes', (_, points) => {
    const input = fixture()
    const graph = graphOf(input)
    graph.panels.push(...points.map(([x, y], index) => ({ id: `p${index}`, centre: [x * 2, y * 2] })))
    graph.strings.push({
      id: 'roof', ordered_panel_refs: graph.panels.slice(1).map(panel => panel.id),
      route: [[60, 60], [80, 60]],
    })
    const view = projectSolarDrawingView(freeze(input))
    const focus = focusProjectSolarStrings(view, new Set(['roof']))
    expect(focus.unavailable).toBe(false)
    expect(focus.overlay.intake).toBe(view.intake)
    expect(focus.overlay.drawingKey).toBe(view.drawingKey)
    expect(focus.overlay.polylines).toEqual([
      ...view.overlay.polylines, { pts: points, color: '#facc15', route: { id: 'roof', kind: 'string' } },
    ])
    expect(view.overlay.polylines[1].pts).toEqual([[30, 30], [40, 30]])
    expect(focusProjectSolarStrings(view, null).overlay).toBe(view.overlay)
  })

  it('reports missing geometry while showing the available selected strings', () => {
    const input = fixture()
    const graph = graphOf(input)
    graph.strings.push({ id: 'empty', ordered_panel_refs: [], route: [] })
    const view = projectSolarDrawingView(input)
    const focus = focusProjectSolarStrings(view, new Set(['string', 'empty']))
    expect(focus.unavailable).toBe(true)
    expect(focus.overlay.polylines.at(-1)).toEqual({ pts: [
      [0.875, 1.875], [1.125, 1.875], [1.125, 2.125], [0.875, 2.125], [0.875, 1.875],
    ], color: '#facc15' })
    expect(focusProjectSolarStrings(view, new Set(['unknown']))).toEqual({ overlay: view.overlay, unavailable: true })

    graph.strings[0].ordered_panel_refs = ['missing-panel']
    const invalid = projectSolarDrawingView(input)
    expect(invalid.reason).toBe('INVALID_GRAPH')
    expect(focusProjectSolarStrings(invalid, new Set(['string']))).toEqual({ overlay: null, unavailable: true })
  })

  it('does not expose selected geometry while the canvas shows another version', () => {
    const input = fixture()
    const pending = projectSolarDrawingView({ ...input, scene: { ...input.scene, drawingKey: other } })
    expect(pending.reason).toBe('SCENE_PENDING')
    expect(focusProjectSolarStrings(pending, new Set(['string']))).toEqual({ overlay: null, unavailable: true })
  })
})
