import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, renderHook } from '@testing-library/react'
import { createJobDoneNotice, MAX_REMEMBERED_JOBS } from './jobDoneNotice.js'
import { createNotificationBus, notificationBus } from './notifications.js'
import useJobController from '../controllers/useJobController.js'

function setVisibility(state) {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: state,
  })
}

function dispatchVisibility(state) {
  setVisibility(state)
  document.dispatchEvent(new Event('visibilitychange'))
}

function mountJobRailDom(jobIds = []) {
  document.body.innerHTML = `
    <aside class="rail">
      <div class="rail-ledger">
        ${jobIds.map((id) => `
          <div class="bq-card" data-job-id="${id}">
            <button type="button" class="rail-row build-queue-card">${id}</button>
          </div>
        `).join('')}
      </div>
    </aside>
  `
}

describe('jobDoneNotice (NOT-04)', () => {
  afterEach(() => {
    cleanup()
    document.body.innerHTML = ''
    document.title = 'Leaf Automation Studio'
    setVisibility('visible')
    notificationBus.clearVisible()
  })

  it('prefixes tab title on hidden completion and restores + fires one toast with Open focus on return', () => {
    document.title = 'Leaf Automation Studio'
    setVisibility('hidden')
    mountJobRailDom(['job-1', 'job-2'])

    const bus = createNotificationBus()
    const notice = createJobDoneNotice({ notify: (entry) => bus.push(entry) })

    expect(notice.recordCompletion({ id: 'job-2', name: 'takeoff-build', status: 'succeeded' })).toBe(true)
    expect(document.title).toBe('Done: Leaf Automation Studio')
    expect(bus.getSnapshot().ring).toHaveLength(0)

    dispatchVisibility('visible')

    expect(document.title).toBe('Leaf Automation Studio')
    const { ring, visibleId } = bus.getSnapshot()
    expect(ring).toHaveLength(1)
    expect(visibleId).toBe(ring[0].id)
    expect(ring[0].text).toBe('takeoff-build succeeded')
    expect(ring[0].action?.label).toBe('Open')

    ring[0].action.onClick()
    const targetButton = document.querySelector('[data-job-id="job-2"] button.rail-row')
    expect(document.activeElement).toBe(targetButton)

    notice.dispose()
  })

  it('collapses three hidden completions into one counted toast and preserves Failed prefix', () => {
    document.title = 'Leaf Automation Studio'
    setVisibility('hidden')

    const toasts = []
    const notice = createJobDoneNotice({ notify: (entry) => toasts.push(entry) })

    notice.recordCompletion({ id: 'j1', name: 'build-a', status: 'succeeded' })
    expect(document.title).toBe('Done: Leaf Automation Studio')

    notice.recordCompletion({ id: 'j2', name: 'test-b', status: 'failed' })
    expect(document.title).toBe('Failed: Leaf Automation Studio')

    notice.recordCompletion({ id: 'j3', name: 'import-c', status: 'cancelled' })
    expect(document.title).toBe('Failed: Leaf Automation Studio')
    expect(toasts).toHaveLength(0)

    dispatchVisibility('visible')

    expect(document.title).toBe('Leaf Automation Studio')
    expect(toasts).toHaveLength(1)
    expect(toasts[0].text).toBe('3 jobs finished')
    expect(toasts[0].kind).toBe('error')
    expect(toasts[0].action?.label).toBe('Open')

    notice.dispose()
  })

  it('bounds remembered jobs to 50 and removes listeners on dispose', () => {
    document.title = 'Leaf Automation Studio'
    setVisibility('hidden')

    const toasts = []
    const notice = createJobDoneNotice({ notify: (entry) => toasts.push(entry) })

    for (let i = 1; i <= MAX_REMEMBERED_JOBS + 15; i += 1) {
      notice.recordCompletion({ id: `job-${i}`, name: `job-${i}`, status: 'succeeded' })
    }
    expect(notice.pendingCount()).toBe(MAX_REMEMBERED_JOBS)

    dispatchVisibility('visible')
    expect(toasts).toHaveLength(1)
    expect(toasts[0].text).toBe(`${MAX_REMEMBERED_JOBS} jobs finished`)

    setVisibility('hidden')
    notice.recordCompletion({ id: 'after-1', name: 'build-x', status: 'failed' })
    expect(document.title).toBe('Failed: Leaf Automation Studio')

    notice.dispose()
    expect(document.title).toBe('Leaf Automation Studio')

    dispatchVisibility('visible')
    expect(toasts).toHaveLength(1)
  })

  it('keeps visible-tab completions unchanged and wires hidden runJob completions through useJobController', async () => {
    document.title = 'Leaf Automation Studio'
    setVisibility('visible')

    const onNotice = vi.fn()
    const services = {
      listJobs: vi.fn(async () => []),
      getJob: vi.fn(async () => null),
      attachToJob: vi.fn(async () => null),
      closeJobBeacon: vi.fn(() => true),
      recordToEnvelope: vi.fn((r) => r),
    }

    const { result, unmount } = renderHook(() => useJobController({
      mock: true,
      services,
      onNotice,
    }))

    await act(async () => {
      await result.current.runJob({
        toolName: 'panel-count',
        execute: async () => ({ ok: true, tool: 'panel-count', result: {} }),
      })
    })
    expect(onNotice).toHaveBeenCalledTimes(1)
    expect(document.title).toBe('Leaf Automation Studio')

    setVisibility('hidden')
    await act(async () => {
      await result.current.runJob({
        toolName: 'dxf-import',
        execute: async ({ onSubmit }) => {
          onSubmit('job-99')
          return { ok: false, tool: 'dxf-import', error: { message: 'bad layer' } }
        },
      })
    })
    expect(onNotice).toHaveBeenCalledTimes(1)
    expect(document.title).toBe('Failed: Leaf Automation Studio')

    const beforeId = notificationBus.getSnapshot().visibleId
    act(() => { dispatchVisibility('visible') })

    expect(document.title).toBe('Leaf Automation Studio')
    const { ring, visibleId } = notificationBus.getSnapshot()
    expect(visibleId).not.toBe(beforeId)
    expect(ring[0].text).toBe('dxf-import failed')
    expect(ring[0].action?.label).toBe('Open')

    unmount()
  })
})
