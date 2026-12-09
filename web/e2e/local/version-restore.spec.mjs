import { test } from '@playwright/test'
import { catProofResponse, makeCatProofState } from '../catProofFixture.mjs'
import {
  budget,
  expect,
  isDrawingMutation,
  mountVersionSurface,
  restoreProofDiagnostics,
  saveAndRestoreVersion,
} from './version-restore-helpers.mjs'

// Each test owns its page/context, routes and fixture state; diagnostics are keyed by page.
test.describe.configure({ mode: 'parallel' })
test.use({ video: 'off', trace: 'off', reducedMotion: 'reduce' })

test.afterEach(async ({ page }, testInfo) => {
  if (testInfo.status === testInfo.expectedStatus) return
  if (!['the /app history drawer shows deltas and restores an old version as a new head',
    'an unreadable restored head keeps its warning through history refresh and does not refresh the viewer'].includes(testInfo.title)) return
  const read = restoreProofDiagnostics.get(page)
  if (!read) return
  const body = JSON.stringify({ title: testInfo.title, status: testInfo.status, ...read() })
  console.log(`RESTORE_DIAGNOSTIC ${body}`)
  await testInfo.attach('restore-fixture-diagnostic', { body, contentType: 'application/json' })
})

test.beforeEach(async ({}, testInfo) => { testInfo.setTimeout(budget(30_000)) })

test('the CAD Approve button is uncovered at rest before clicking', async ({ page }) => {
  test.setTimeout(budget(60_000))
  await mountVersionSurface(page, {
    beforeApprove: async (approve) => {
      await expect(page.locator('.app[data-studio-shell="cockpit"][data-surface="cad"] .cad-overview')).toBeVisible()
      await expect(approve).toBeVisible()
      const button = await approve.elementHandle()
      expect(await page.evaluate((button) => {
        const rect = button.getBoundingClientRect()
        const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)
        return hit === button || button.contains(hit)
      }, button)).toBe(true)
    },
  })
})

test('the /app history drawer shows deltas and restores an old version as a new head', async ({ page }) => {
  test.setTimeout(budget(60_000))
  const observed = await mountVersionSurface(page)
  const history = page.getByRole('dialog', { name: 'Version history' })
  const v1 = history.getByTestId('vh-row-v1')

  expect(observed.deltasRequested()).toBe(true)
  await expect(v1.getByTestId('vh-delta')).toHaveCount(0)
  await expect(history.getByTestId('vh-row-v2').getByTestId('vh-delta')).toContainText('~1')
  await expect(history.getByTestId('vh-row-v3').getByTestId('vh-delta')).toContainText('-1')

  await v1.getByRole('button', { name: 'Restore', exact: true }).click()
  await v1.getByRole('button', { name: 'Restore v1' }).click()

  await expect(history).toBeHidden()
  await page.getByRole('button', { name: 'History' }).click()
  const reopened = page.getByRole('dialog', { name: 'Version history' })
  const v4 = reopened.getByTestId('vh-row-v4')
  await expect(v4).toBeVisible()
  await expect(v4).toContainText('head')
  await expect(reopened.getByTestId('vh-row-v1')).toBeVisible()
  expect(observed.restoreCount()).toBe(1)
  await expect.poll(() => observed.intakeReadsAfterRestore()).toBeGreaterThan(0)
})

test('saving an edited version makes it head with its kind, then restores the previous version', async ({ page }) => {
  test.setTimeout(budget(180_000))
  await saveAndRestoreVersion(page, 'edited')
})

test('an unreadable restored head keeps its warning through history refresh and does not refresh the viewer', async ({ page }) => {
  test.setTimeout(budget(60_000))
  const observed = await mountVersionSurface(page, { restoredHeadReadable: false })
  const history = page.getByRole('dialog', { name: 'Version history' })
  const v1 = history.getByTestId('vh-row-v1')

  await v1.getByRole('button', { name: 'Restore', exact: true }).click()
  await v1.getByRole('button', { name: 'Restore v1' }).click()

  await expect(history.getByTestId('vh-row-v4')).toBeVisible()
  await expect(history.getByTestId('vh-head-warning')).toContainText('not readable yet')
  expect(observed.restoreCount()).toBe(1)
  expect(observed.intakeReadsAfterRestore()).toBe(0)

  await history.getByRole('button', { name: 'Close version history' }).click()
  const persistentLock = page.getByTestId('unreadable-head-lock')
  await expect(persistentLock).toContainText('Restored as v4')
  await expect(persistentLock).toHaveAttribute('data-head', '4')
  await expect(persistentLock).toHaveAttribute('data-latest', '4')
  await expect(page.locator('[data-quick="quick-undo"]')).toBeDisabled()
  await expect(page.locator('[data-quick="quick-redo"]')).toBeDisabled()
  // Studio's open overlay already exposes the tool catalog.
  await page.getByRole('button', { name: /Drawing tools/ }).click()
  const writeTool = page.locator('.tool-card').filter({ hasText: 'arrange-panels-as-cat' })
  await writeTool.getByRole('button').first().click()
  await expect(writeTool.getByRole('button', { name: 'Review & run' })).toBeDisabled()

  // Closing and reopening the drawer cannot erase the controller-owned lock.
  await page.getByRole('button', { name: 'History' }).click()
  const reopened = page.getByRole('dialog', { name: 'Version history' })
  await expect(reopened.getByTestId('vh-head-warning')).toBeVisible()
  const recovery = reopened.getByTestId('vh-row-v2')
  await expect(recovery.getByRole('button', { name: 'Recover', exact: true })).toBeEnabled()
  await recovery.getByRole('button', { name: 'Recover', exact: true }).click()
  await recovery.getByRole('button', { name: 'Recover from v2' }).click()

  // Only the historical recovery bypasses the lock. It appends v5 with v4 as
  // parent, seats the coherent new head, and only then re-enables mutations.
  await expect(persistentLock).toBeHidden()
  expect(observed.intakeReadsAfterRestore()).toBe(1)
  expect(observed.restoreCount()).toBe(2)
  await expect(page.locator('[data-quick="quick-undo"]')).toBeEnabled()
})

// STANDARDIZATION SLICE 6a re-pin. This row asserted the ABSENCE of
// `include_deltas` on /try, which encoded the drift the slice removes: /app
// rendered delta chips and /try did not, from the same controller and the same
// endpoint. Both shells now render the ONE VersionList primitive, so /try asks
// for deltas exactly as the drawer does. The assertion is INVERTED on purpose,
// not deleted: the query is still pinned, and a regression that stopped
// requesting deltas would fail here.
test('/try requests deltas like /app and still hides recovery controls while its head is readable', async ({ page }) => {
  const state = makeCatProofState()
  const versionQueries = []
  const mutating = []
  await page.route('**/api/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname.includes('/versions')) versionQueries.push(url.search)
    if (isDrawingMutation(request.method(), url.pathname)) mutating.push(`${request.method()} ${url.pathname}`)
    const body = request.postData() ? request.postDataJSON() : {}
    const result = catProofResponse({
      method: request.method(), path: url.pathname, body,
      query: Object.fromEntries(url.searchParams),
    }, state)
    await route.fulfill({
      status: result.status,
      contentType: result.body == null ? undefined : 'application/json',
      body: result.body == null ? '' : JSON.stringify(result.body),
      headers: { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*' },
    })
  })

  await page.goto('/try?proof=1')
  await expect(page.getByTestId('operator-phase')).toContainText(/ready/i)
  await expect(page.getByRole('button', { name: /^Restore/ })).toHaveCount(0)
  expect(versionQueries.length).toBeGreaterThan(0)

  // Opening the tab is what runs loadHistory, and THAT is the call the slice
  // changed: the controller has always asked for deltas, /try's adapter used
  // to drop the flag on the floor.
  await page.getByRole('tab', { name: /^Versions/ }).click()
  // v2, NOT v1: the proof fixture's head is v1, and previewing the head is the
  // controller's "back to head" branch, which would clear the preview it is
  // supposed to open.
  const olderRow = page.getByTestId('try-version-v2')
  await expect(olderRow).toBeVisible()
  expect(versionQueries.some((query) => query.includes('include_deltas=1'))).toBe(true)

  // READ-ONLY WHILE PREVIEWING, on /try. PR #409 dropped this assertion and
  // #410 only half-closed the gap: a tool RUN was refused while previewing,
  // but Undo/Redo stayed live, where /app has disabled them since it shipped.
  const beforePreview = mutating.length
  await olderRow.getByRole('button').first().click()
  await expect(page.getByTestId('try-preview-write-lock')).toBeVisible()
  // The request log is the load-bearing assertion: a disabled button proves
  // nothing about a surface that greys a control and still fires the write.
  // (/try's Undo/Redo chips live in the Execution tab and are unmounted here;
  // that they carry `previewLocked` is pinned at source in
  // src/site/toolCastPreviewLock.test.js, with a positive control, because in
  // this fixture head is v1 and `canUndo` is false anyway — an e2e assertion
  // on them would pass vacuously.)
  expect(mutating.slice(beforePreview)).toEqual([])

  await page.getByRole('button', { name: 'Back to head' }).click()
  await expect(page.getByTestId('try-preview-write-lock')).toHaveCount(0)
})


// READ-ONLY WHILE PREVIEWING, on /app. The drawer has disabled its write
// controls during a preview since it shipped; nothing pinned it after PR #409
// removed the assertion, so it could have regressed silently.
test('the /app drawer is read-only while previewing an older version and fires no mutating request', async ({ page }) => {
  test.setTimeout(budget(60_000))
  const observed = await mountVersionSurface(page)
  const history = page.getByRole('dialog', { name: 'Version history' })

  // The studio shell (the only shell since W7) hides the viewer toolbar's own
  // Undo and Redo (data-cockpit="ribbon"); the quick-access band serves
  // version undo and redo under the toolbar's exact gates (App.jsx quick-undo).
  const undo = page.locator('[data-quick="quick-undo"]')
  const redo = page.locator('[data-quick="quick-redo"]')
  await expect(undo).toBeEnabled()

  const beforePreview = observed.mutating().length
  await history.getByTestId('vh-row-v1').getByRole('button', { name: /^v1/ }).click()
  await expect(history.getByText(/read-only preview/)).toBeVisible()
  await expect(undo).toBeDisabled()
  await expect(redo).toBeDisabled()
  expect(observed.mutating().slice(beforePreview)).toEqual([])

  await history.getByRole('button', { name: 'Back to head' }).click()
  await expect(history.getByText(/read-only preview/)).toHaveCount(0)
  await expect(undo).toBeEnabled()
  expect(observed.mutating().slice(beforePreview)).toEqual([])
})
