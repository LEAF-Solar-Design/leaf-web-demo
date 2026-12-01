// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'
import { stageAuthorTool } from './api.js'
import { PLAN_REQUIRED_MESSAGE } from './errorPresentation.js'

afterEach(() => { vi.unstubAllGlobals() })

it('presents the plan_required stage refusal with the Plan instructions', async () => {
  const body = {
    error: { code: 'BAD_PARAMS', message: 'Protected tool authoring could not complete. The approved request was not executed.' },
    reason_code: 'plan_required',
  }
  const fetchSpy = vi.fn().mockResolvedValue({ ok: false, status: 409, json: async () => body })
  vi.stubGlobal('fetch', fetchSpy)

  await expect(stageAuthorTool(false, 'count panels')).rejects.toMatchObject({
    message: PLAN_REQUIRED_MESSAGE, status: 409, body: { reason_code: 'plan_required' },
  })
  expect(fetchSpy).toHaveBeenCalledTimes(1)
  expect(String(fetchSpy.mock.calls[0][0])).toContain('/api/author/stage')
})
