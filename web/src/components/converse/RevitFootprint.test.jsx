import { useState } from 'react'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import RevitFootprint from './RevitFootprint.jsx'
import { drawingSeed, footprintFile, outline, parseFootprint } from './revitFootprint.js'

const points = [[0, 0], [10, 0], [10, 4], [6, 4], [6, 8], [0, 8]]
const values = { lowerHeight: '3.5', upperHeight: '3' }
afterEach(cleanup)

it('restores concave geometry, selection, and both edited heights without adding closing vertices', () => {
  const saved = footprintFile([...points, points[0]], values)
  const { text, heights } = parseFootprint(saved)
  expect(heights).toEqual(values)
  expect(outline(points).area).toBe(64)
  expect(drawingSeed({ custom: true, text })).toEqual({
    selectedIds: ['outline'], polylines: [{ handle: 'outline', points: [...points, points[0]] }],
  })
})

it('keeps the 10 by 8 rectangular selection', () => {
  expect(drawingSeed({ width: '10', depth: '8' }).polylines[0].points)
    .toEqual([[0, 0], [10, 0], [10, 8], [0, 8], [0, 0]])
})

it('rejects intersections, degenerate edges, excessive points and invalid coordinates', () => {
  for (const bad of [[[0, 0], [6, 6], [0, 6], [6, 0]], [[0, 0], [1, 1], [2, 2]],
    [...points, [0, 8]], Array(130).fill([0, 1]), [...points, [0, Infinity]]])
    expect(() => outline(bad)).toThrow()
})

it('refuses wrong units and nonnumeric heights', () => {
  const source = JSON.parse(footprintFile(points, values))
  for (const patch of [{ units: 'ft' }, { lowerHeight: null }, { upperHeight: '3' }, { upperHeight: 101 }])
    expect(() => parseFootprint(JSON.stringify({ ...source, ...patch }))).toThrow()
})

function Editor() {
  const [footprint, setFootprint] = useState({ enabled: false, width: '10', depth: '8' })
  const [params, setParams] = useState({})
  const [busy, setReading] = useState(false)
  return <><RevitFootprint {...{ footprint, setFootprint, busy, setReading }} values={params} setValues={setParams}
    fields={Object.keys(values).map(name => ({ name, type: 'number' }))} />
    <span>{params.lowerHeight} / {params.upperHeight}</span></>
}

it('updates the plan and inputs together and preserves them after a failed import', async () => {
  render(<Editor />)
  const load = text => fireEvent.change(screen.getByLabelText(/Open footprint/),
    { target: { files: [new File([text], 'outline.json')] } })
  load(footprintFile(points, values))
  await screen.findByText('Loaded outline and both heights.')
  expect(screen.getByText('6 sides · 64 m²')).toBeTruthy()
  load('invalid')
  await screen.findByText('Choose a footprint JSON file.')
  expect(screen.getByText('3.5 / 3')).toBeTruthy()
  expect(screen.getByText('6 sides · 64 m²')).toBeTruthy()
})
