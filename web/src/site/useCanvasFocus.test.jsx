import { useState } from 'react'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it } from 'vitest'
import WorkspaceEnvironment from './WorkspaceEnvironment.jsx'
import { canvasFocusStorageKey, isCanvasFocusShortcut, readCanvasFocus, startsMessage, writeCanvasFocus } from './useCanvasFocus.js'

const profiles = ['browser', 'cad', 'solar'].map(id => ({ id, label: id }))
function memoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial))
  return { getItem: key => data.has(key) ? data.get(key) : null, setItem: (key, value) => data.set(key, String(value)), data }
}
// The environment resets the panel on mount, so a test opens Studio with its toggle.
function Host({ initialProfile = 'cad' }) {
  const [profile, setProfile] = useState(initialProfile)
  const [panel, setPanel] = useState('none')
  return <>
    <WorkspaceEnvironment scopeKey="scope" profile={profile} profiles={profiles} onSelect={setProfile} panel={panel} onPanel={setPanel} hasContent />
    <output data-testid="panel">{panel}</output>
    <div id="project-workspace-activity" hidden={panel !== 'studio'}>
      <button id="browser-studio-close" onClick={() => setPanel('none')}>Close Studio</button>
    </div>
    <textarea data-testid="command-bar" aria-label="Command bar" />
  </>
}
const focusButton = () => screen.getByRole('button', { name: 'Focus drawing' })
const environment = () => document.querySelector('.workspace-environment')

beforeEach(() => { window.localStorage.clear() })
afterEach(cleanup)

it('stores the choice per account scope and fails closed on storage errors', () => {
  const storage = memoryStorage()
  expect(readCanvasFocus({ storage, scopeKey: 'a' })).toBe(false)
  expect(writeCanvasFocus(true, { storage, scopeKey: 'a' })).toBe(true)
  expect(storage.data.get(canvasFocusStorageKey('a'))).toBe('on')
  expect(readCanvasFocus({ storage, scopeKey: 'a' })).toBe(true)
  expect(readCanvasFocus({ storage, scopeKey: 'b' })).toBe(false)
  expect(writeCanvasFocus('yes', { storage, scopeKey: 'a' })).toBe(false)
  const broken = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
  expect(readCanvasFocus({ storage: broken })).toBe(false)
  expect(writeCanvasFocus(true, { storage: broken })).toBe(false)
})

it('recognises Alt+Shift+F by physical key and a multi-word command bar entry as a message', () => {
  expect(isCanvasFocusShortcut({ altKey: true, shiftKey: true, code: 'KeyF', key: 'Ï' })).toBe(true)
  expect(isCanvasFocusShortcut({ altKey: true, shiftKey: true, ctrlKey: true, code: 'KeyF' })).toBe(false)
  expect(isCanvasFocusShortcut({ altKey: false, shiftKey: true, code: 'KeyF' })).toBe(false)
  const bar = document.createElement('textarea')
  bar.setAttribute('data-testid', 'command-bar')
  document.body.append(bar)
  bar.value = 'LINE'
  expect(startsMessage(bar)).toBe(false)
  bar.value = '/tool arg'
  expect(startsMessage(bar)).toBe(false)
  bar.value = 'move the array'
  expect(startsMessage(bar)).toBe(true)
  bar.remove()
})

it('Focus drawing closes the open Studio panel, marks the environment, and restores the panel on a second click', () => {
  render(<Host />)
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }))
  expect(screen.getByTestId('panel').textContent).toBe('studio')
  expect(focusButton().getAttribute('aria-pressed')).toBe('false')
  fireEvent.click(focusButton())
  expect(screen.getByTestId('panel').textContent).toBe('none')
  expect(environment().dataset.canvasFocus).toBe('on')
  expect(document.documentElement.getAttribute('data-canvas-focus')).toBe('on')
  expect(focusButton().getAttribute('aria-pressed')).toBe('true')
  fireEvent.click(focusButton())
  expect(environment().dataset.canvasFocus).toBeUndefined()
  expect(screen.getByTestId('panel').textContent).toBe('studio')
})

it('opening a sidebar ends focus, and the choice is remembered across a remount', () => {
  const first = render(<Host />)
  fireEvent.click(focusButton())
  expect(environment().dataset.canvasFocus).toBe('on')
  first.unmount()
  render(<Host />)
  expect(environment().dataset.canvasFocus).toBe('on')
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }))
  expect(screen.getByTestId('panel').textContent).toBe('studio')
  expect(environment().dataset.canvasFocus).toBeUndefined()
})

it('the shortcut toggles focus, and typing a message restores the panel without moving the caret', () => {
  render(<Host />)
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }))
  act(() => { fireEvent.keyDown(document, { key: 'F', code: 'KeyF', altKey: true, shiftKey: true }) })
  expect(environment().dataset.canvasFocus).toBe('on')
  expect(screen.getByTestId('panel').textContent).toBe('none')
  const bar = screen.getByLabelText('Command bar')
  bar.focus()
  fireEvent.input(bar, { target: { value: 'LINE' } })
  expect(environment().dataset.canvasFocus).toBe('on')
  fireEvent.input(bar, { target: { value: 'add a fence' } })
  expect(environment().dataset.canvasFocus).toBeUndefined()
  expect(screen.getByTestId('panel').textContent).toBe('studio')
  expect(document.activeElement).toBe(bar)
  expect(document.documentElement.hasAttribute('data-canvas-focus')).toBe(false)
})

it('offers Focus drawing only on the drawing profiles', () => {
  render(<Host initialProfile="browser" />)
  expect(screen.queryByRole('button', { name: 'Focus drawing' })).toBeNull()
  fireEvent.change(screen.getByLabelText('Workspace profile'), { target: { value: 'solar' } })
  expect(focusButton()).toBeTruthy()
})
