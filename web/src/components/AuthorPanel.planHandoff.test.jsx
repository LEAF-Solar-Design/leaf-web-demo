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
  it('hands Generate to Plan without authoring or a stage request, and clears the receipt on edit', async () => {
    const planHandoff = vi.fn(() => Promise.resolve(true))
    const onAuthor = vi.fn()
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={onAuthor} buildEntitled />)
    expect(screen.getByTestId('author-plan-note')).toBeInTheDocument()
    await act(async () => { generate('  count panels  ') })
    expect(planHandoff).toHaveBeenCalledExactlyOnceWith('Build a new tool: count panels', undefined)
    expect(onAuthor).not.toHaveBeenCalled()
    expect(screen.getByTestId('author-plan-sent')).toHaveAttribute('role', 'status')
    expect(screen.getByRole('button', { name: 'Generate tool' })).toBeEnabled()
    expect(fetchSpy.mock.calls.filter(([url]) => String(url).includes('/api/author/stage'))).toEqual([])
    fireEvent.change(screen.getByLabelText('What should the tool do?'), { target: { value: 'count selected panels' } })
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
  })

  it('includes the revision target in the command bar description', async () => {
    const planHandoff = vi.fn(() => Promise.resolve(true))
    const onAuthor = vi.fn()
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={onAuthor} targetToolName="panel-count" buildEntitled />)
    await act(async () => { generate('count selected panels', 'Generate revision') })
    expect(planHandoff).toHaveBeenCalledExactlyOnceWith('Revise the panel-count tool: count selected panels', undefined)
    expect(onAuthor).not.toHaveBeenCalled()
  })

  it('wraps slash commands in an explicit authoring request', async () => {
    const planHandoff = vi.fn().mockResolvedValue(true)
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={vi.fn()} buildEntitled />)
    await act(async () => { generate('/count-by-layer Panels') })
    expect(planHandoff).toHaveBeenCalledExactlyOnceWith('Build a new tool: /count-by-layer Panels', undefined)
  })

  it('waits for acceptance before showing a receipt and disables Generate while waiting', async () => {
    let resolve
    const planHandoff = vi.fn(() => new Promise((done) => { resolve = done }))
    render(<AuthorPanel planHandoff={planHandoff} onAuthor={vi.fn()} buildEntitled />)
    generate()
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
    expect(screen.getByRole('button', { name: 'Generate tool' })).toBeDisabled()
    await act(async () => { resolve(true) })
    expect(screen.getByTestId('author-plan-sent')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Generate tool' })).toBeEnabled()
  })

  it('shows a blocked receipt when the command bar does not start a plan', async () => {
    render(<AuthorPanel planHandoff={vi.fn().mockResolvedValue(false)} onAuthor={vi.fn()} buildEntitled />)
    await act(async () => { generate() })
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
    expect(screen.getByTestId('author-plan-blocked')).toBeInTheDocument()
  })

  it('clears the receipt on an example click and a revision target change', async () => {
    const props = { planHandoff: vi.fn().mockResolvedValue(true), onAuthor: vi.fn(), buildEntitled: true }
    const { container, rerender } = render(<AuthorPanel {...props} />)
    await act(async () => { generate() })
    expect(screen.getByTestId('author-plan-sent')).toBeInTheDocument()
    fireEvent.click(container.querySelector('.examples .chip'))
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Generate tool' })) })
    expect(screen.getByTestId('author-plan-sent')).toBeInTheDocument()
    rerender(<AuthorPanel {...props} targetToolName="panel-count" />)
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
  })

  it('does not restore a receipt for text edited while the command bar was pending', async () => {
    let resolve
    render(<AuthorPanel planHandoff={() => new Promise((done) => { resolve = done })} onAuthor={vi.fn()} buildEntitled />)
    generate()
    fireEvent.change(screen.getByLabelText('What should the tool do?'), { target: { value: 'a different request' } })
    await act(async () => { resolve(true) })
    expect(screen.queryByTestId('author-plan-sent')).toBeNull()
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
