import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import PlanCard from './PlanCard.jsx'

afterEach(cleanup)

it('identifies the Archicad runner on the plan approval card', () => {
  render(<PlanCard sessionId="session-a" proposal={{
    confirmation_id: 'plan-a',
    revision: 1,
    plan: {
      target: 'archicad',
      change_kind: 'create',
      title: 'Check panel gaps',
      tool_name: 'panel-gap-check',
      summary: 'Flag panels with narrow gaps.',
      behavior: ['Read the panel gaps.'],
      inputs: [],
      output: 'Panel gaps',
      capabilities: ['drawing.read'],
    },
  }} />)

  expect(screen.getByText('Runs inside Archicad')).toBeInTheDocument()
  expect(screen.getByText('Studio stages the package for the Archicad runner.')).toBeInTheDocument()
  expect(screen.getByText('New tool panel-gap-check')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Approve and build' })).toBeEnabled()
  expect(screen.queryByText('Runs in Studio')).not.toBeInTheDocument()
})
