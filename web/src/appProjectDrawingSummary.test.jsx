import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { boardDrawingFacts, headerDrawingMetadata } from './App.jsx'
import { BoardTiles } from './site/BoardTiles.jsx'
import WorkspaceSummary from './components/WorkspaceSummary.jsx'

const VERSION = 'bf18c7ad-4777-4849-be8c-98ea6fc62afe'
const DRAWING = '7a3b7a56-1111-4222-8333-444444444444'
const version = { version_id: VERSION, drawing_id: DRAWING, project_id: 'p1', org_id: 'o1', seq: 1 }
const binding = { input_version_id: VERSION, drawing_id: DRAWING }
// The standalone demo drawing that used to leak onto a project's board.
const standalone = { polylines: Array.from({ length: 2345 }, () => ({})), layers: ['a', 'b', 'c', 'd'] }
const projectIntake = { dwg: 'distinctive-panel.dxf', polylines: [{}], layers: ['Panels'] }
const facts = (changes = {}) => boardDrawingFacts({ projectMode: true, shown: standalone, standaloneName: 'rooftop_demo',
  selectedVersion: version, binding, projectIntake, ...changes })

function board(drawing) {
  const view = render(<BoardTiles workspace={{ project: { project_id: version.project_id }, drawing_versions: [version] }}
    drawing={drawing} catalog={null} />)
  return within(view.container.querySelector('[data-tile="drawing"]'))
}

describe('project board drawing facts', () => {
  it('shows the selected project version, never the standalone drawing', () => {
    const tile = board(facts())
    expect(tile.getByText('distinctive-panel.dxf')).toBeTruthy()
    expect(tile.getByText('1 polylines · 1 layers')).toBeTruthy()
    expect(tile.getByText(VERSION)).toBeTruthy()
    expect(tile.queryByText(/Electrical review incomplete/)).toBeNull()
    expect(tile.queryByText('rooftop_demo')).toBeNull()
    expect(tile.queryByText('2345 polylines · 4 layers')).toBeNull()
  })

  it('reports a missing cold-voltage check for the selected solar revision', () => {
    const solarIntake = { ...projectIntake, solar_design_graph_sha256: 'a'.repeat(64), solar_design_graph: {
      graph_schema_version: 1, project: { units: { compute_units: 'm', meters_per_unit: 1 } },
      frames: [], panels: [], strings: [], inverters: [], routes: [],
    } }
    const tile = board(facts({ projectIntake: solarIntake }))
    expect(tile.getByRole('status').textContent).toMatch(/Cold-voltage check is missing or unverified/)
    const staleTile = board(facts({ projectIntake: solarIntake, binding: { ...binding, input_version_id: DRAWING } }))
    expect(staleTile.queryByText(/Electrical review incomplete/)).toBeNull()
  })

  it('says so when the selected version has no projection yet', () => {
    const tile = board(facts({ projectIntake: null }))
    expect(tile.getByText("This version's drawing facts are not available yet.")).toBeTruthy()
    expect(tile.getByText(VERSION)).toBeTruthy()
    expect(tile.queryByText(/polylines ·/)).toBeNull()
    expect(tile.queryByText('rooftop_demo')).toBeNull()
  })

  it('drops the tile when no version is selected or the binding names another version', () => {
    expect(facts({ selectedVersion: undefined })).toBeNull()
    expect(facts({ binding: { ...binding, input_version_id: DRAWING } })).toBeNull()
    expect(facts({ binding: null })).toBeNull()
    expect(board(null).getByText('No drawing mounted')).toBeTruthy()
  })

  it('keeps the standalone tile unchanged outside a project', () => {
    const drawing = facts({ projectMode: false })
    expect(drawing).toEqual({ name: 'rooftop_demo', polylines: 2345, layers: 4 })
    const tile = board(drawing)
    expect(tile.getByText('2345 polylines · 4 layers')).toBeTruthy()
    expect(tile.queryByText(/^Version/)).toBeNull()
  })

  it('header summary reports the project intake, never the standalone drawing', () => {
    const shown = { polylines: [{}, {}], layers: ['a', 'b'] }
    const intake = { polylines: Array.from({ length: 44 }, () => ({})), layers: ['a', 'b', 'c', 'd'] }
    const sourceSummary = { entityCount: 9, countsByLayer: { a: 4, b: 5 } }
    expect(headerDrawingMetadata({ projectMode: true, shown, projectIntake: intake })).toBe('44 polylines · 4 layers')
    expect(headerDrawingMetadata({ projectMode: true, shown, projectIntake: null })).toBe('')
    expect(headerDrawingMetadata({ projectMode: true, shown })).toBe('')
    expect(headerDrawingMetadata({ projectMode: false, shown, projectIntake: intake })).toBe('2 polylines · 2 layers')
    expect(headerDrawingMetadata({ projectMode: false, shown: null })).toBe('')
    for (const projectMode of [true, false]) {
      expect(headerDrawingMetadata({ projectMode, sourceSummary, shown, projectIntake: intake })).toBe('9 entities · 2 layers')
    }
  })

  it('labels the canonical version selector with the version id the CAD tab shows', () => {
    render(<WorkspaceSummary workspace={{ project: { name: 'P' }, drawing_versions: [version], jobs: [], built_tools: [] }}
      selectedVersionId={VERSION} onSelectVersion={() => {}} onClose={() => {}} />)
    const option = screen.getByRole('option', { name: 'bf18c7ad · v1' })
    expect(option.value).toBe(VERSION)
    expect(screen.queryByRole('option', { name: '7a3b7a56 · v1' })).toBeNull()
  })
})
