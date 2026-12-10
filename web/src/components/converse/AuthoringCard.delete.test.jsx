import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { deleteAuthorStage, getAuthorStage } from '../../api.js'
import AuthoringCard from './AuthoringCard.jsx'

vi.mock('../../api.js', async importOriginal => ({
  ...await importOriginal(),
  getAuthorStage: vi.fn(),
  getAuthorStageSource: vi.fn(() => new Promise(() => {})),
  postReview: vi.fn(),
  reviewContext: vi.fn(() => new Promise(() => {})),
  withdrawAuthorStage: vi.fn(),
  deleteAuthorStage: vi.fn(),
}))
vi.mock('../../converse.js', () => ({ postMessage: vi.fn() }))
vi.mock('../../telemetry.js', () => ({ track: vi.fn() }))
vi.mock('../../lib/catalogPublications.js', () => ({ announceCatalogPublication: vi.fn() }))
vi.mock('./DeployTarget.jsx', () => ({ default: () => null }))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const changeSetId = 'change-del'
const staged = extra => ({
  change_set_id: changeSetId, status: 'staged',
  plan: { title: 'integration-smoke', tool_name: 'integration-smoke', target: 'studio', change_kind: 'create' },
  receipt: { change_set_id: changeSetId, staged_commit: 'a'.repeat(40) },
  ...extra,
})

it('offers Delete with a confirm step on a built, unpublished tool and shows the tombstone', async () => {
  getAuthorStage.mockResolvedValueOnce(staged({ deletable: true }))
    .mockResolvedValue({ change_set_id: changeSetId, status: 'deleted' })
  deleteAuthorStage.mockResolvedValue({ deleted: true })
  render(<AuthoringCard sessionId="s" changeSetId={changeSetId} />)

  fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
  expect(deleteAuthorStage).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Delete tool' }))

  await waitFor(() => expect(deleteAuthorStage).toHaveBeenCalledWith(changeSetId))
  expect(await screen.findByText('Deleted. It was never published.')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull()
})

it('Cancel leaves the tool alone', async () => {
  getAuthorStage.mockResolvedValue(staged({ deletable: true }))
  render(<AuthoringCard sessionId="s" changeSetId={changeSetId} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(screen.getByRole('button', { name: 'Delete' })).toBeInTheDocument()
  expect(deleteAuthorStage).not.toHaveBeenCalled()
})

it('hides Delete when the server does not mark the tool deletable or it is published', async () => {
  getAuthorStage.mockResolvedValue(staged({ publication: { state: 'published' }, deletable: true }))
  render(<AuthoringCard sessionId="s" changeSetId={changeSetId} />)
  await screen.findAllByText('Built')
  expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull()
  cleanup()
  getAuthorStage.mockResolvedValue(staged())
  render(<AuthoringCard sessionId="s" changeSetId={changeSetId} />)
  await screen.findAllByText('Built')
  expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull()
})

it('explains a published refusal from the server', async () => {
  getAuthorStage.mockResolvedValue(staged({ deletable: true }))
  deleteAuthorStage.mockRejectedValue(Object.assign(new Error('409'), {
    status: 409, body: { reason_code: 'tool_published' },
  }))
  render(<AuthoringCard sessionId="s" changeSetId={changeSetId} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
  fireEvent.click(screen.getByRole('button', { name: 'Delete tool' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('cannot be deleted')
})
