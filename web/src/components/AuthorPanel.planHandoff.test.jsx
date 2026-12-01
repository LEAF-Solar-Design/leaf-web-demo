// @vitest-environment jsdom
// @vitest-environment-options { "url": "http://localhost/" }
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import AuthorPanel from './AuthorPanel.jsx'
import { PLAN_REQUIRED_MESSAGE } from '../errorPresentation.js'

let fetchSpy
beforeEach(() => {
  fetchSpy = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({}) })
  vi.stubGlobal('fetch', fetchSpy)
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function generate(text = 'count panels', name = 'Generate tool') {
  fireEvent.change(screen.getByLabelText('What should the tool do?'), { target: { value: text } })
  fireEvent.click(screen.getByRole('button', { name }))
}

describe('Author panel Plan handoff', () => {
  it('hands Generate to Plan without authoring or a stage request, and clears the receipt on edit', () => {
    const planHandoff = vi.fn(() => true)
    const onAuthor = vi.fn()
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={onAuthor} buildEntitled />)
    expect(screen.getByTestId('author-plan-note')).toBeInTheDocument()
    generate('  count panels  ')
    expect(planHandoff).toHaveBeenCalledExactlyOnceWith('count panels', undefined)
    expect(onAuthor).not.toHaveBeenCalled()
    expect(screen.getByTestId('author-plan-sent')).toHaveAttribute('role', 'status')
    expect(screen.getByRole('button', { name: 'Generate tool' })).toBeEnabled()
    expect(fetchSpy.mock.calls.filter(([url]) => String(url).includes('/api/author/stage'))).toEqual([])
    fireEvent.change(screen.getByLabelText('What should the tool do?'), { target: { value: 'count selected panels' } })
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
  })

  it('includes the revision target in the command bar description', () => {
    const planHandoff = vi.fn(() => true)
    const onAuthor = vi.fn()
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={onAuthor} targetToolName="panel-count" buildEntitled />)
    generate('count selected panels', 'Generate revision')
    expect(planHandoff).toHaveBeenCalledExactlyOnceWith('Revise the panel-count tool: count selected panels', undefined)
    expect(onAuthor).not.toHaveBeenCalled()
  })

  it('keeps the existing Generate path when there is no handoff', async () => {
    const onAuthor = vi.fn().mockResolvedValue({ tool: { name: 'panel-count' }, preview: '' })
    render(<AuthorPanel onAuthor={onAuthor} buildEntitled />)
    await act(async () => { generate() })
    expect(onAuthor).toHaveBeenCalledExactlyOnceWith('count panels', null, { allowSecretOnce: false })
    expect(screen.queryByTestId('author-plan-note')).toBeNull()
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
  })

  it('keeps Generate disabled without the Build entitlement', () => {
    const planHandoff = vi.fn(() => true)
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={vi.fn()} buildEntitled={false} />)
    generate()
    expect(screen.getByRole('button', { name: 'Generate tool' })).toBeDisabled()
    expect(planHandoff).not.toHaveBeenCalled()
    expect(screen.queryByTestId('author-plan-note')).toBeNull()
  })

  it('does not show a sent receipt when the handoff declines the request', () => {
    const planHandoff = vi.fn(() => false)
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={vi.fn()} buildEntitled />)
    generate()
    expect(planHandoff).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
  })

  it('renders the Plan instructions for a plan_required refusal on the existing path', async () => {
    const error = Object.assign(new Error('authoring refused'), { body: {
      reason_code: 'plan_required',
      error: { message: 'Protected tool authoring could not complete. The approved request was not executed.' },
    } })
    render(<AuthorPanel onAuthor={vi.fn().mockRejectedValue(error)} buildEntitled />)
    generate()
    await waitFor(() => expect(document.querySelector('.inline-error')).toHaveTextContent(PLAN_REQUIRED_MESSAGE))
  })
})
