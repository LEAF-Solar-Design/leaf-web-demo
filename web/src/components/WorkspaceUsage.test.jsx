import React from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import WorkspaceUsage from './WorkspaceUsage.jsx'

afterEach(cleanup)

it('distinguishes zero runs from missing usage and can refresh without navigating', () => {
  const refresh = vi.fn()
  const panel = render(<WorkspaceUsage refresh={refresh} usage={{ today: { runs: 0, usd_est: 0 },
    cap: { enabled: true, remaining: 2, usd_cap: 5 } }} />)
  screen.getByText('0 runs · $0.000')
  screen.getByText('Run count unavailable · Cost unavailable')
  screen.getByText('$2.00 of $5.00')
  fireEvent.click(screen.getByRole('button', { name: 'Refresh usage' }))
  expect(refresh).toHaveBeenCalledOnce()
  panel.rerender(<WorkspaceUsage loading />)
  expect(screen.getByRole('button').disabled).toBe(true)
  panel.rerender(<WorkspaceUsage />)
  screen.getByText(/Usage unavailable/)
})

it('keeps plan and sales destinations in the same environment', () => {
  const panel = render(<WorkspaceUsage origin="https://platform-staging.leafdesign.ai" />)
  expect(screen.getByText('Studio plans and payment').href).toBe('https://staging.leafautomation.ai/pricing#studio')
  panel.rerender(<WorkspaceUsage origin="https://studio.leafautomation.ai" />)
  expect(screen.getByText('Contact enterprise sales').href).toBe('https://www.leafautomation.ai/contact?topic=studio-enterprise')
  panel.rerender(<WorkspaceUsage origin="https://unknown.example" />)
  expect(screen.queryByRole('link')).toBeNull()
})
