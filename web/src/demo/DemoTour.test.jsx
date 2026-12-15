import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import DemoTour from './DemoTour.jsx'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it.each([
  ['count-by-layer', { counts: { Panels: 27 }, total: 31 }, '31'],
  ['highlight-panels-near-edge', { panels_near_edge: 4, panels_total: 27 }, '4 of 27'],
  ['measure-panel-area', { total_area_sqft: 234, panels: 27 }, '234.0 sq ft'],
  ['delete-marked-panel', { removed: '7FA3', panels_before: 27, panels_after: 26 }, '27 before, 26 after'],
])('shows the computed %s result before opening More', (tool, result, value) => {
  vi.stubGlobal('innerWidth', 390)
  const props = { steps: [{ id: 'sample', title: 'Sample', tool }], landed: true, result: { ok: true, tool, result } }
  const { rerender } = render(<DemoTour {...props} />)
  expect(screen.getByText(value)).toBeTruthy()
  expect(screen.queryByText('Computed live on this drawing')).toBeNull()
  fireEvent.click(screen.getByText('More'))
  expect(screen.getByText('Computed live on this drawing')).toBeTruthy()
  if (result.removed) expect(screen.getByText(result.removed)).toBeTruthy()
  fireEvent.click(screen.getByText('Less'))
  rerender(<DemoTour {...props} busy />)
  expect(screen.queryByText(value)).toBeNull()
})
