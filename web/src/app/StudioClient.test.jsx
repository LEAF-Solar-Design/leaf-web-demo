import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { renderToString } from 'react-dom/server'
import StudioClient from './StudioClient.jsx'

vi.mock('next/dynamic', () => ({ default: (_, options) => options.loading }))
vi.mock('next/navigation', () => ({ usePathname: () => location.pathname }))

afterEach(() => {
  cleanup()
  history.replaceState(null, '', '/')
})

it.each(['/try','/try/'])('renders recovery before hydration at %s and preserves campaign tags', path => {
  history.replaceState(null, '', path + '?demo=1&utm_source=x')
  expect(renderToString(<StudioClient />)).toContain('Loading the rooftop demo')
  render(<StudioClient />)
  expect(screen.getByRole('link', { name: 'Reload demo' }).href).toBe(location.href)
})

it('keeps the normal workspace loading state outside the demo', () => {
  history.replaceState(null, '', '/projects?demo=1')
  render(<StudioClient />)
  expect(screen.queryByRole('link')).toBeNull()
  expect(screen.queryByText('Loading the rooftop demo')).toBeNull()
})
