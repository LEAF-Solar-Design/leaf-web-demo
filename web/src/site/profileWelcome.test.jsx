// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import ProfileWelcome from './ProfileWelcome.jsx'

afterEach(cleanup)

it('shows the welcome title, the one sentence and both buttons wired to their handlers', () => {
  const onSignIn = vi.fn()
  const onDemo = vi.fn()
  render(<ProfileWelcome onSignIn={onSignIn} onDemo={onDemo} />)
  expect(screen.getByRole('heading', { name: 'Build CAD tools by describing them' })).toBeTruthy()
  expect(screen.getByText('Open a drawing, ask for a tool, and run it on the drawing, right in your browser.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
  expect(onSignIn).toHaveBeenCalledTimes(1)
  fireEvent.click(screen.getByRole('button', { name: 'Explore the demo' }))
  expect(onDemo).toHaveBeenCalledTimes(1)
})

it('offers only the demo, as the primary button, when there is no sign-in handler', () => {
  render(<ProfileWelcome onDemo={vi.fn()} />)
  expect(screen.queryByRole('button', { name: 'Sign in' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Explore the demo' }).className).toContain('primary')
})
