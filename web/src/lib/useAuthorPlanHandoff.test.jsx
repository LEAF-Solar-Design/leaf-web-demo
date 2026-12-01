// @vitest-environment jsdom
import { StrictMode } from 'react'
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import useAuthorPlanHandoff from './useAuthorPlanHandoff.js'

afterEach(cleanup)

const wrapper = ({ children }) => <StrictMode>{children}</StrictMode>
const inputs = (overrides = {}) => ({
  available: true, planMode: true, enterPlanMode: vi.fn(), setPrompt: vi.fn(), dispatch: vi.fn(), ...overrides,
})

describe('author handoff to the command bar Plan flow', () => {
  it.each([false, undefined, 'true'])('does not expose a handoff when availability is %s', (available) => {
    const { result } = renderHook(() => useAuthorPlanHandoff(inputs({ available })), { wrapper })
    expect(result.current).toBeUndefined()
  })

  it('sets the prompt before dispatching once when Plan is already on', () => {
    const props = inputs()
    const { result } = renderHook(() => useAuthorPlanHandoff(props), { wrapper })
    act(() => { expect(result.current('  count panels  ')).toBe(true) })
    expect(props.enterPlanMode).not.toHaveBeenCalled()
    expect(props.setPrompt).toHaveBeenCalledExactlyOnceWith('count panels')
    expect(props.dispatch).toHaveBeenCalledExactlyOnceWith('count panels', undefined)
    expect(props.setPrompt.mock.invocationCallOrder[0]).toBeLessThan(props.dispatch.mock.invocationCallOrder[0])
  })

  it('waits for Plan to commit and never resends when dispatch changes identity', () => {
    const props = inputs({ planMode: false })
    const { result, rerender } = renderHook(useAuthorPlanHandoff, { initialProps: props, wrapper })
    act(() => { expect(result.current('count panels')).toBe(true) })
    expect(props.enterPlanMode).toHaveBeenCalledTimes(1)
    expect(props.setPrompt).not.toHaveBeenCalled()
    expect(props.dispatch).not.toHaveBeenCalled()
    rerender({ ...props, planMode: true })
    expect(props.setPrompt).toHaveBeenCalledExactlyOnceWith('count panels')
    expect(props.dispatch).toHaveBeenCalledExactlyOnceWith('count panels', undefined)
    const nextDispatch = vi.fn()
    rerender({ ...props, planMode: true, dispatch: nextDispatch })
    expect(props.dispatch).toHaveBeenCalledTimes(1)
    expect(props.setPrompt).toHaveBeenCalledTimes(1)
    expect(nextDispatch).not.toHaveBeenCalled()
  })

  it.each(['', '  \n ', null, undefined, 42])('ignores empty or non-string text %j', (text) => {
    const props = inputs({ planMode: false })
    const { result } = renderHook(() => useAuthorPlanHandoff(props), { wrapper })
    act(() => { expect(result.current(text)).toBe(false) })
    expect(props.enterPlanMode).not.toHaveBeenCalled()
    expect(props.setPrompt).not.toHaveBeenCalled()
    expect(props.dispatch).not.toHaveBeenCalled()
  })

  it('passes per-call options and lets the command bar handle a rejected dispatch', async () => {
    const props = inputs({ dispatch: vi.fn().mockRejectedValue(new Error('command bar failure')) })
    const { result } = renderHook(() => useAuthorPlanHandoff(props), { wrapper })
    await act(async () => {
      expect(result.current('count panels', { allowSecretOnce: true })).toBe(true)
    })
    expect(props.dispatch).toHaveBeenCalledExactlyOnceWith('count panels', { allowSecretOnce: true })
  })

  it('allows a later submission of the same description', () => {
    const props = inputs()
    const { result } = renderHook(() => useAuthorPlanHandoff(props), { wrapper })
    act(() => { result.current('count panels') })
    act(() => { result.current('count panels') })
    expect(props.dispatch).toHaveBeenCalledTimes(2)
  })
})
