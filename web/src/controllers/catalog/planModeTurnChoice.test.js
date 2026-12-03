import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('../../api.js', () => ({
  config: { apiBase: '', tenant: 'tenant-a' },
  authHeaders: () => ({}),
  noteUnauthorized: vi.fn(),
  isMockConversation: () => false,
}))
vi.mock('../../telemetry.js', () => ({
  track: vi.fn(), trackErrorShown: vi.fn(), trackStreamDown: vi.fn(),
}))

import { createCatalogController } from './createCatalogController.js'
import useConverseSessionController from '../useConverseSessionController.js'
import { resetSession } from '../../converse.js'

afterEach(() => {
  cleanup()
  resetSession('plan-choice-drawing')
  vi.unstubAllGlobals()
})

describe('composer Plan choice at the converse transport', () => {
  it.each([
    [true, true],
    [undefined, false],
    [false, false],
  ])('sends plan_mode %s as %s', async (planMode, expected) => {
    const fetchSpy = vi.fn(async url => ({
      ok: true,
      status: String(url).endsWith('/messages') ? 202 : 200,
      json: async () => String(url).endsWith('/messages')
        ? { status: 'started', turn_id: 'turn-a' }
        : { session_id: 'session-a' },
    }))
    vi.stubGlobal('fetch', fetchSpy)
    const hook = renderHook(() => useConverseSessionController({ drawingId: 'plan-choice-drawing' }))
    const startAgentTurn = vi.fn((...args) => hook.result.current.startTurn(...args))
    const controller = createCatalogController({
      services: {
        getTools: vi.fn(async () => []),
        getCapabilities: vi.fn(async () => ({ families: [] })),
        routePrompt: vi.fn(async () => ({ lane: 'build', confidence: 0.9 })),
      },
      adapters: { draftStorage: null, startAgentTurn },
      context: { agentDisabled: false, planMode },
    })

    await act(async () => { await controller.actions.dispatch('help write a tool') })

    expect(startAgentTurn).toHaveBeenCalledOnce()
    const messages = fetchSpy.mock.calls.filter(([url]) => String(url).endsWith('/messages'))
    expect(messages).toHaveLength(1)
    expect(messages[0][0]).toBe('/api/sessions/session-a/messages')
    expect(JSON.parse(messages[0][1].body)).toMatchObject({
      text: 'help write a tool', plan_mode: expected,
    })
  })
})
