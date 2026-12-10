import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { getAuthorStage, getAuthorStageSource, reviewContext } from '../../api.js'
import AuthoringCard from './AuthoringCard.jsx'

vi.mock('../../api.js', () => ({
  authHeaders: vi.fn(),
  config: { apiBase: '', tenant: 'tenant-a' },
  getAuthorStage: vi.fn(),
  getAuthorStageSource: vi.fn(),
  postReview: vi.fn(),
  reviewContext: vi.fn(),
  withdrawAuthorStage: vi.fn(),
}))
vi.mock('../../converse.js', () => ({ postMessage: vi.fn() }))
vi.mock('../../telemetry.js', () => ({ track: vi.fn() }))
vi.mock('../../lib/catalogPublications.js', () => ({ announceCatalogPublication: vi.fn() }))
vi.mock('./DeployTarget.jsx', () => ({ default: () => null }))

afterEach(cleanup)

const changeSetId = 'change-a'
const receipt = { change_set_id: changeSetId, staged_commit: 'a'.repeat(40) }

it('offers Archicad alongside AutoCAD and requests an Archicad plan approval', async () => {
  getAuthorStage.mockResolvedValue({ change_set_id: changeSetId, status: 'staged', plan: { target: 'studio' } })
  const sendTurn = vi.fn().mockResolvedValue({ turn_id: 'turn-a' })
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} sendTurn={sendTurn} />)

  const archicad = await screen.findByRole('button', { name: 'Build it for Archicad' })
  const autocad = screen.getByRole('button', { name: 'Build it for AutoCAD' })
  expect(autocad.parentElement).toBe(archicad.parentElement)
  fireEvent.click(archicad)
  expect(sendTurn).toHaveBeenCalledWith(
    'Build the same tool for Archicad. Re-propose this build plan unchanged except target "archicad", for approval, then build it.',
  )
  expect(autocad).toBeDisabled()
  fireEvent.click(autocad)
  expect(sendTurn).toHaveBeenCalledTimes(1)
  expect(await screen.findByRole('button', { name: 'Archicad build requested' })).toBeDisabled()
  expect(autocad).toBeEnabled()
})

it('requests an Archicad create plan when the Studio stage reports a revision', async () => {
  getAuthorStage.mockResolvedValue({
    change_set_id: changeSetId, status: 'staged', plan: { target: 'studio', change_kind: 'revise' },
  })
  const sendTurn = vi.fn().mockResolvedValue({ turn_id: 'turn-a' })
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} sendTurn={sendTurn} />)

  fireEvent.click(await screen.findByRole('button', { name: 'Build it for Archicad' }))
  expect(sendTurn).toHaveBeenCalledWith(
    'Build the same tool for Archicad. Propose a new create plan with target "archicad", using the current selection where appropriate in place of pick inputs, for approval, then build it.',
  )
  expect(await screen.findByRole('button', { name: 'Archicad build requested' })).toBeDisabled()
})

it('shows the staged Archicad package and opens the commit-bound source view', async () => {
  getAuthorStage.mockResolvedValue({
    change_set_id: changeSetId, status: 'staged', target: 'archicad', receipt,
    result: { branch_package: { name: 'panel-check' } },
    compile: { attempts: [{ n: 1, decision: 'accept', errors: 0, diagnostics: [] }] },
  })
  getAuthorStageSource.mockResolvedValue({
    path: 'archicad-tools/panel-check/main.csx', text: 'return Ctx.Ac.GetSelection();',
  })
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} />)

  expect(await screen.findByText('panel-check')).toBeInTheDocument()
  expect(screen.queryByText('AutoCAD')).not.toBeInTheDocument()
  expect(screen.queryByText('Deploy')).not.toBeInTheDocument()
  expect(reviewContext).not.toHaveBeenCalled()
  expect(screen.getByRole('link', { name: 'Download Archicad package' })).toHaveAttribute(
    'href', '/api/author/stages/change-a?view=package',
  )
  const source = screen.getByRole('link', { name: 'View source' })
  expect(source).toHaveAttribute('href', '/api/author/stages/change-a?view=source')
  fireEvent.click(source)
  expect(getAuthorStageSource).toHaveBeenCalledWith(changeSetId, receipt.staged_commit)
  expect(await screen.findByText('return Ctx.Ac.GetSelection();')).toBeInTheDocument()
})
