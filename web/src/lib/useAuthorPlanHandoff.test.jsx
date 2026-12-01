// @vitest-environment jsdom
import { StrictMode } from 'react'
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import useAuthorPlanHandoff from './useAuthorPlanHandoff.js'

afterEach(cleanup)

const wrapper = ({ children }) => <StrictMode>{children}</StrictMode>
const inputs = (overrides = {}) => ({
  available: true, planMode: true, enterPlanMode: vi.fn(), setPrompt: vi.fn(), dispatch: vi.fn().mockResolvedValue({ routed: true }), ...overrides,
})

describe('author handoff to the command bar Plan flow', () => {
  it.each([false, undefined, 'true'])('does not expose a handoff when availability is %s', (available) => {
    const { result } = renderHook(() => useAuthorPlanHandoff(inputs({ available })), { wrapper })
    expect(result.current).toBeUndefined()
  })

  it('sets the prompt before dispatching once when Plan is already on', async () => {
    const props = inputs()
    const { result } = renderHook(() => useAuthorPlanHandoff(props), { wrapper })
    let receipt
    act(() => { receipt = result.current('  count panels  ') })
    await expect(receipt).resolves.toBe(true)
    expect(props.enterPlanMode).not.toHaveBeenCalled()
    expect(props.setPrompt).toHaveBeenCalledExactlyOnceWith('count panels')
    expect(props.dispatch).toHaveBeenCalledExactlyOnceWith('count panels', undefined)
    expect(props.setPrompt.mock.invocationCallOrder[0]).toBeLessThan(props.dispatch.mock.invocationCallOrder[0])
  })

  it('waits for Plan to commit and never resends when dispatch changes identity', async () => {
    const props = inputs({ planMode: false })
    const { result, rerender } = renderHook(useAuthorPlanHandoff, { initialProps: props, wrapper })
    let receipt
    act(() => { receipt = result.current('count panels') })
    expect(props.enterPlanMode).toHaveBeenCalledTimes(1)
    expect(props.setPrompt).not.toHaveBeenCalled()
    expect(props.dispatch).not.toHaveBeenCalled()
    rerender({ ...props, planMode: true })
    await expect(receipt).resolves.toBe(true)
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
    let receipt
    act(() => { receipt = result.current('count panels', { allowSecretOnce: true }) })
    await expect(receipt).resolves.toBe(false)
    expect(props.dispatch).toHaveBeenCalledExactlyOnceWith('count panels', { allowSecretOnce: true })
  })

  it.each(['undefined', 'throw'])('reports a dispatch that returns %s as blocked', async (kind) => {
    const dispatch = vi.fn(() => { if (kind === 'throw') throw new Error('blocked') })
    const { result } = renderHook(() => useAuthorPlanHandoff(inputs({ dispatch })), { wrapper })
    let receipt
    act(() => { receipt = result.current('count panels') })
    await expect(receipt).resolves.toBe(false)
  })

  it('resolves a superseded undispatched request as false', async () => {
    const props = inputs({ planMode: false })
    const { result, rerender } = renderHook(useAuthorPlanHandoff, { initialProps: props, wrapper })
    let older, newer
    act(() => { older = result.current('old request') })
    act(() => { newer = result.current('new request') })
    await expect(older).resolves.toBe(false)
    rerender({ ...props, planMode: true })
    await expect(newer).resolves.toBe(true)
    expect(props.dispatch).toHaveBeenCalledExactlyOnceWith('new request', undefined)
  })

  it('resolves an undispatched request as false on unmount', async () => {
    const props = inputs({ planMode: false })
    const { result, unmount } = renderHook(() => useAuthorPlanHandoff(props), { wrapper })
    let receipt
    act(() => { receipt = result.current('count panels') })
    unmount()
    await expect(receipt).resolves.toBe(false)
    expect(props.dispatch).not.toHaveBeenCalled()
  })

  it('allows a later submission of the same description', () => {
    const props = inputs()
    const { result } = renderHook(() => useAuthorPlanHandoff(props), { wrapper })
    act(() => { result.current('count panels') })
    act(() => { result.current('count panels') })
    expect(props.dispatch).toHaveBeenCalledTimes(2)
  })
})
