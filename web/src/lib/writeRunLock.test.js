import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  ensureProjectWriteCheckout,
  ensureWriteCheckout,
  runFailureMessage,
  writeLockRefusalMessage,
} from './writeRunLock.js'
import { runToolAsync } from '../api.js'

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('ensureWriteCheckout (standalone auto-lock-then-run)', () => {
  it('auto-takes the edit lock when nobody holds it and returns the new capability', async () => {
    let cap = null
    const take = vi.fn(async () => {
      cap = 'lco1.' + 'a'.repeat(64)
      return { acquired: true, checkout_capability: cap }
    })
    const checkout = {
      lockedByOther: null,
      unknown: false,
      actions: { getCapability: () => cap, take },
    }
    const result = await ensureWriteCheckout({ checkout, lock: checkout, ownHolder: 'tab-1' })
    expect(take).toHaveBeenCalledTimes(1)
    expect(result).toEqual({ ok: true, capability: cap })
  })

  it('skips taking the lock when this tab already holds the capability', async () => {
    const cap = 'lco1.' + 'b'.repeat(64)
    const take = vi.fn()
    const checkout = {
      lockedByOther: null,
      unknown: false,
      actions: { getCapability: () => cap, take },
    }
    const result = await ensureWriteCheckout({ checkout, lock: checkout, ownHolder: 'tab-1' })
    expect(take).not.toHaveBeenCalled()
    expect(result).toEqual({ ok: true, capability: cap })
  })

  it('refuses without calling take() when another session holds the edit lock', async () => {
    const take = vi.fn()
    const lock = {
      lockedByOther: { holder: 'alice-browser', expires: '2099-01-01T00:00:00Z' },
      unknown: false,
    }
    const checkout = { actions: { getCapability: () => null, take } }
    const result = await ensureWriteCheckout({ checkout, lock, ownHolder: 'tab-1' })
    expect(take).not.toHaveBeenCalled()
    expect(result.ok).toBe(false)
    expect(result.message).toContain('alice-browser')
  })

  it('surfaces a clear message when take() loses a race or fails', async () => {
    const take = vi.fn(async () => ({ acquired: false, locked_by: 'bob-tab' }))
    const checkout = {
      lockedByOther: null,
      unknown: false,
      actions: { getCapability: () => null, take },
    }
    const result = await ensureWriteCheckout({ checkout, lock: checkout, ownHolder: 'tab-1' })
    expect(result.ok).toBe(false)
    expect(result.message).toContain('bob-tab')

    const failing = {
      lockedByOther: null,
      unknown: false,
      actions: { getCapability: () => null, take: vi.fn(async () => { throw new Error('network down') }) },
    }
    const failed = await ensureWriteCheckout({ checkout: failing, lock: failing, ownHolder: 'tab-1' })
    expect(failed.ok).toBe(false)
    expect(failed.message).toMatch(/network|reach|down/i)
  })
})

describe('ensureProjectWriteCheckout (project auto-lock-then-run)', () => {
  it('auto-acquires project checkout when unlocked and skips when already owned', async () => {
    const acquireCheckout = vi.fn(async () => ({ ok: true }))
    const unlockedClient = {
      getSnapshot: () => ({ ownsCheckout: false, checkout: null }),
      acquireCheckout,
    }
    expect(await ensureProjectWriteCheckout({ client: unlockedClient })).toEqual({ ok: true })
    expect(acquireCheckout).toHaveBeenCalledTimes(1)

    const ownedClient = {
      getSnapshot: () => ({ ownsCheckout: true, checkout: { holder: 'me', expires: '2099-01-01T00:00:00Z' } }),
      acquireCheckout: vi.fn(),
    }
    expect(await ensureProjectWriteCheckout({ client: ownedClient })).toEqual({ ok: true })
    expect(ownedClient.acquireCheckout).not.toHaveBeenCalled()
  })

  it('refuses without stealing when another live lease is active, and surfaces acquire refusal messages', async () => {
    const lockedClient = {
      getSnapshot: () => ({
        ownsCheckout: false,
        checkout: { holder: 'carol-editor', expires: '2099-01-01T00:00:00Z' },
      }),
      acquireCheckout: vi.fn(),
    }
    const refused = await ensureProjectWriteCheckout({ client: lockedClient, ownHolder: 'tab-1' })
    expect(refused.ok).toBe(false)
    expect(refused.message).toContain('carol-editor')
    expect(lockedClient.acquireCheckout).not.toHaveBeenCalled()

    const rejectedClient = {
      getSnapshot: () => ({ ownsCheckout: false, checkout: null }),
      acquireCheckout: vi.fn(async () => ({
        ok: false,
        reason: 'BAD_PARAMS',
        envelope: { error_code: 'BAD_PARAMS', message: 'an active checkout is required to publish a version' },
      })),
    }
    const rejected = await ensureProjectWriteCheckout({ client: rejectedClient })
    expect(rejected.ok).toBe(false)
    expect(rejected.message).toBe('an active checkout is required to publish a version')
  })
})

describe('runFailureMessage & api.js runToolAsync error preservation', () => {
  it('never swallows a server 400 { error_code, message } response from POST /api/run', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: false,
      status: 400,
      headers: { get: () => 'application/json' },
      json: async () => ({
        error_code: 'BAD_PARAMS',
        message: 'an active checkout is required to publish a version',
      }),
    })))

    const envelope = await runToolAsync({ name: 'delete-marked-panel' }, {}, 'demo-dwg')
    expect(envelope).toMatchObject({
      ok: false,
      tool: 'delete-marked-panel',
      error: {
        error_code: 'BAD_PARAMS',
        message: 'an active checkout is required to publish a version',
        retryable: false,
      },
    })
    expect(runFailureMessage(envelope)).toContain('an active checkout is required to publish a version')
    expect(runFailureMessage({ ok: true, result: {} })).toBeNull()
    expect(writeLockRefusalMessage({ unknown: true })).toMatch(/verify the edit lock/i)
  })
})
