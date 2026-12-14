import { expect, it, vi } from 'vitest'
import { consumeIntegrationLink } from './integrationLink.js'

function fixture(hash = '#studio-integrations=abc-123') {
  const location = { pathname: '/app', search: '?keep=1', hash }
  const history = { state: { existing: true }, replaceState: vi.fn(() => { location.hash = '' }) }
  return { location, history }
}

it('waits for authorized workspace visibility, consumes once and keeps history state', () => {
  const win = fixture()
  expect(consumeIntegrationLink(false, 'abc-123', win)).toBeNull()
  expect(consumeIntegrationLink(true, null, win)).toBeNull()
  expect(win.history.replaceState).not.toHaveBeenCalled()
  expect(consumeIntegrationLink(true, 'abc-123', win)).toBe('open')
  expect(win.history.replaceState).toHaveBeenCalledWith(win.history.state, '', '/app?keep=1')
  expect(consumeIntegrationLink(true, 'abc-123', win)).toBeNull()
})

it('never follows a request into another workspace or after a switch', () => {
  const win = fixture()
  expect(consumeIntegrationLink(true, 'other', win)).toBe('mismatch')
  expect(consumeIntegrationLink(true, 'abc-123', win)).toBeNull()
  expect(consumeIntegrationLink(true, 'abc-123', fixture('#studio-integrations=abc-123&next=bad'))).toBe('mismatch')
  expect(consumeIntegrationLink(true, 'abc-123', fixture('#unrelated'))).toBeNull()
})
