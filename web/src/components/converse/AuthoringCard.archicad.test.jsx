import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { config, getAuthorStage, reviewContext } from '../../api.js'
import AuthoringCard from './AuthoringCard.jsx'

vi.mock('../../api.js', async importOriginal => {
  vi.stubEnv('VITE_API_BASE', 'https://api.example.test')
  return {
    ...await importOriginal(),
    getAuthorStage: vi.fn(),
    postReview: vi.fn(),
    reviewContext: vi.fn(),
    withdrawAuthorStage: vi.fn(),
  }
})
vi.mock('../../converse.js', () => ({ postMessage: vi.fn() }))
vi.mock('../../telemetry.js', () => ({ track: vi.fn() }))
vi.mock('../../lib/catalogPublications.js', () => ({ announceCatalogPublication: vi.fn() }))
vi.mock('./DeployTarget.jsx', () => ({ default: () => null }))

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  localStorage.removeItem('leaf.jwt')
})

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

it('reads committed source and saves a commit-bound ZIP from the separate API origin', async () => {
  getAuthorStage.mockResolvedValue({
    change_set_id: changeSetId, status: 'staged', target: 'archicad', receipt,
    result: { branch_package: { name: 'panel-check' } },
    compile: { attempts: [{ n: 1, decision: 'accept', errors: 0, diagnostics: [] }] },
  })
  const apiOrigin = 'https://api.example.test'
  const sourcePath = 'archicad-tools/panel-check/main.csx'
  const sourceText = 'return Ctx.Ac.GetSelection();'
  const zip = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], { type: 'application/zip' })
  const readZip = vi.fn().mockResolvedValue(zip)
  let zipCommit = 'b'.repeat(40)
  const fetchArtifact = vi.fn(async input => {
    const url = new URL(input)
    expect(url.origin).toBe(apiOrigin)
    expect(url.origin).not.toBe(window.location.origin)
    const source = url.searchParams.get('view') === 'source'
    const wireHeaders = new Headers({
      'X-Leaf-Source-Commit': source ? receipt.staged_commit : zipCommit,
      ...(source ? { 'X-Leaf-Source-Path': sourcePath } : {}),
      'Access-Control-Expose-Headers': 'X-Leaf-Source-Commit, X-Leaf-Source-Path',
    })
    // jsdom does not apply the browser's cross-origin response header filter.
    const headers = new Headers()
    for (const name of wireHeaders.get('Access-Control-Expose-Headers').split(', ')) {
      if (wireHeaders.has(name)) headers.set(name, wireHeaders.get(name))
    }
    return { ok: true, headers, text: async () => sourceText, blob: readZip }
  })
  vi.stubGlobal('fetch', fetchArtifact)
  const createObjectURL = vi.fn(() => 'blob:https://studio.example.test/pkg')
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = createObjectURL
    static revokeObjectURL = revokeObjectURL
  })
  const saved = vi.fn()
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function () {
    saved({ url: this.href, filename: this.download })
  })
  localStorage.setItem('leaf.jwt', 'stage-token')
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} />)

  expect(await screen.findByText('panel-check')).toBeInTheDocument()
  expect(screen.queryByText('AutoCAD')).not.toBeInTheDocument()
  expect(screen.queryByText('Deploy')).not.toBeInTheDocument()
  expect(reviewContext).not.toHaveBeenCalled()
  const download = screen.getByRole('link', { name: 'Download Archicad package' })
  expect(download).toHaveAttribute('href', '/api/author/stages/change-a?view=package')
  const source = screen.getByRole('link', { name: 'View source' })
  expect(source).toHaveAttribute('href', '/api/author/stages/change-a?view=source')
  fireEvent.click(source)
  expect(await screen.findByText(sourceText)).toBeInTheDocument()
  const requestOptions = {
    headers: { 'X-Tenant-Id': config.tenant, Authorization: 'Bearer stage-token' },
    cache: 'no-store',
    redirect: 'error',
  }
  expect(fetchArtifact).toHaveBeenCalledWith(
    `${apiOrigin}/api/author/stages/change-a?view=source`, expect.objectContaining(requestOptions),
  )

  fireEvent.click(download)
  expect(await screen.findByText('Could not download the Archicad package. Try again.')).toBeInTheDocument()
  expect(readZip).not.toHaveBeenCalled()
  expect(saved).not.toHaveBeenCalled()

  zipCommit = receipt.staged_commit
  fireEvent.click(download)
  await waitFor(() => expect(saved).toHaveBeenCalledWith({
    url: 'blob:https://studio.example.test/pkg', filename: 'panel-check.zip',
  }))
  expect(fetchArtifact).toHaveBeenLastCalledWith(
    `${apiOrigin}/api/author/stages/change-a?view=package`, requestOptions,
  )
  expect(createObjectURL).toHaveBeenCalledWith(zip)
  await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledWith('blob:https://studio.example.test/pkg'))
})
