// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import AuthoringGuideDock, { EXAMPLE_PROMPT, GUIDE_STEPS, GUIDE_STORAGE_KEY } from './AuthoringGuideDock.jsx'

beforeEach(() => { window.localStorage.clear() })
afterEach(() => { cleanup(); window.localStorage.clear() })

const stored = () => JSON.parse(window.localStorage.getItem(GUIDE_STORAGE_KEY))
const title = () => screen.getByRole('heading').textContent

it('renders nothing when inactive', () => {
  const { container } = render(<AuthoringGuideDock active={false} />)
  expect(container.innerHTML).toBe('')
})

it('opens on Step 1 with the starter download and the sample drawing button', () => {
  const onOpenSample = vi.fn()
  render(<AuthoringGuideDock active onOpenSample={onOpenSample} />)
  expect(title()).toBe('Step 1: Open or upload a drawing')
  const link = screen.getByRole('link', { name: 'Download starter CAD (.dxf)' })
  expect(link.getAttribute('href')).toBe('/sample.dxf')
  expect(link.getAttribute('download')).toBe('leaf-starter-rooftop.dxf')
  fireEvent.click(screen.getByRole('button', { name: 'Open sample drawing' }))
  expect(onOpenSample).toHaveBeenCalledTimes(1)
})

it('marks Step 1 done once a drawing is open and walks all five steps by Next and by dots', () => {
  const onPrefillPrompt = vi.fn()
  render(<AuthoringGuideDock active hasDrawing onPrefillPrompt={onPrefillPrompt} />)
  fireEvent.click(screen.getByRole('button', { name: 'Ready? Next: Explore the CAD canvas' }))
  expect(title()).toBe('Step 2: Explore the CAD canvas & properties')
  expect(screen.getByRole('button', { name: 'Focus drawing' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: /I'm done exploring .* Next: Describe a tool in chat/ }))
  expect(title()).toBe('Step 3: Describe a custom CAD tool in chat')
  fireEvent.click(screen.getByRole('button', { name: 'Try example prompt' }))
  expect(onPrefillPrompt).toHaveBeenCalledWith(EXAMPLE_PROMPT)
  fireEvent.click(screen.getByRole('button', { name: /Next: Run your tool/ }))
  expect(title()).toBe('Step 4: Run your tool on the drawing')
  fireEvent.click(screen.getByRole('button', { name: /Next: Inspect edits & undo/ }))
  expect(title()).toBe('Step 5: Inspect versioned edits & undo safely')
  expect(stored().completed).toEqual(expect.arrayContaining([1, 2, 3, 4]))

  fireEvent.click(screen.getByRole('button', { name: /^Go to step 2/ }))
  expect(title()).toBe('Step 2: Explore the CAD canvas & properties')
  fireEvent.click(screen.getByRole('button', { name: 'Back' }))
  expect(title()).toBe('Step 1: Open or upload a drawing')
  expect(screen.queryByRole('button', { name: 'Back' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Return to canvas' })).toBeTruthy()
})

it('minimizes to a pill and expands again, persisting the collapsed state', () => {
  render(<AuthoringGuideDock active />)
  fireEvent.click(screen.getByRole('button', { name: 'Minimize guide' }))
  const pill = screen.getByRole('button', { name: /Expand the guide/ })
  expect(pill.textContent).toBe('Guided demo · Step 1/5 · Next')
  expect(stored()).toMatchObject({ step: 1, collapsed: true })
  fireEvent.click(pill)
  expect(title()).toBe('Step 1: Open or upload a drawing')
  expect(stored().collapsed).toBe(false)
})

it('restores the persisted step, finishes to the pill, and restarts cleanly', () => {
  window.localStorage.setItem(GUIDE_STORAGE_KEY, JSON.stringify({ step: 5, collapsed: false, completed: [1, 2, 3, 4] }))
  render(<AuthoringGuideDock active />)
  expect(title()).toBe('Step 5: Inspect versioned edits & undo safely')
  fireEvent.click(screen.getByRole('button', { name: 'Done, keep exploring' }))
  expect(screen.getByRole('button', { name: /Expand the guide/ }).textContent).toBe('Guided demo · Step 5/5 · Next')
  fireEvent.click(screen.getByRole('button', { name: /Expand the guide/ }))
  fireEvent.click(screen.getByRole('button', { name: 'Restart guide' }))
  expect(title()).toBe('Step 1: Open or upload a drawing')
  expect(stored()).toEqual({ step: 1, collapsed: false, completed: [] })
})

it('survives corrupt storage by starting fresh', () => {
  window.localStorage.setItem(GUIDE_STORAGE_KEY, '{not json')
  render(<AuthoringGuideDock active />)
  expect(title()).toBe('Step 1: Open or upload a drawing')
})

it('keeps copy free of em and en dashes and spells Leaf Automation exactly', () => {
  const copy = GUIDE_STEPS.map((s) => `${s.title} ${s.short} ${s.hint}`).join(' ')
  render(<AuthoringGuideDock active hasDrawing />)
  const rendered = document.body.textContent
  expect(copy + rendered).not.toMatch(/[–—]/)
  expect(copy).toContain('Leaf Automation Studio')
  expect(copy).not.toMatch(/leaf automation/)
})
