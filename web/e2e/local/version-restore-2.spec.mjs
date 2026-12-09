import { test } from '@playwright/test'
import {
  budget,
  expect,
  mountVersionSurface,
  saveAndRestoreVersion,
} from './version-restore-helpers.mjs'

// Each test owns its page/context, routes and fixture state.
test.describe.configure({ mode: 'parallel' })
test.use({ video: 'off', trace: 'off', reducedMotion: 'reduce' })
test.beforeEach(async ({}, testInfo) => { testInfo.setTimeout(budget(30_000)) })

test('saving a plan version makes it head with its kind, then restores the previous version', async ({ page }) => {
  test.setTimeout(budget(180_000))
  await saveAndRestoreVersion(page, 'plan')
})

test('an unreadable committed head locks writes before a stalled history refresh and survives a failed repair', async ({ page }) => {
  test.setTimeout(budget(60_000))
  const observed = await mountVersionSurface(page, {
    restoredHeadReadable: false,
    stallHistoryAfterRestore: true,
    failFirstRepairRead: true,
  })
  const history = page.getByRole('dialog', { name: 'Version history' })
  const v1 = history.getByTestId('vh-row-v1')

  await v1.getByRole('button', { name: 'Restore', exact: true }).click()
  await v1.getByRole('button', { name: 'Restore v1' }).click()

  // The post-commit history GET is still pending, but the committed response
  // must already have moved the controller head and locked every write path.
  const persistentLock = page.getByTestId('unreadable-head-lock')
  await expect(persistentLock).toHaveAttribute('data-head', '4')
  await history.getByRole('button', { name: 'Close version history' }).click()
  await expect(page.locator('[data-quick="quick-undo"]')).toBeDisabled()
  await expect(page.locator('[data-quick="quick-redo"]')).toBeDisabled()

  // A failed intake retry cannot clear the lock. Only a later successful read
  // can seat the committed head and make mutations eligible again.
  await persistentLock.getByRole('button', { name: 'Retry loading' }).click()
  await expect(persistentLock).toBeVisible()
  await expect(page.locator('[data-quick="quick-undo"]')).toBeDisabled()
  await persistentLock.getByRole('button', { name: 'Retry loading' }).click()
  await expect(persistentLock).toBeHidden()
  expect(observed.intakeReadsAfterRestore()).toBe(2)

  observed.releaseHistoryRefresh()
})

test('a stale post-restore head response cannot clear the write lock', async ({ page }) => {
  test.setTimeout(budget(60_000))
  const observed = await mountVersionSurface(page, { staleFirstHeadAfterRestore: true })
  const history = page.getByRole('dialog', { name: 'Version history' })
  const v1 = history.getByTestId('vh-row-v1')

  await v1.getByRole('button', { name: 'Restore', exact: true }).click()
  await v1.getByRole('button', { name: 'Restore v1' }).click()

  const persistentLock = page.getByTestId('unreadable-head-lock')
  await expect(persistentLock).toHaveAttribute('data-head', '4')
  // In the studio shell the open drawer overlays the column's right edge, where the lock's Retry sits; close it first (as the two rows above do).
  await history.getByRole('button', { name: 'Close version history' }).click()
  await expect(persistentLock).not.toHaveAttribute('data-pending', 'true')
  await expect(persistentLock.getByRole('button', { name: 'Retry loading' })).toBeVisible()
  await expect(page.locator('[data-quick="quick-undo"]')).toBeDisabled()
  expect(observed.intakeReadsAfterRestore()).toBe(1)

  await persistentLock.getByRole('button', { name: 'Retry loading' }).click()
  await expect(persistentLock).toBeHidden()
  await expect(page.locator('[data-quick="quick-undo"]')).toBeEnabled()
  expect(observed.intakeReadsAfterRestore()).toBe(2)
})

test('a split head response (new head, old geometry) cannot clear the write lock', async ({ page }) => {
  // Round-3 pin: the server can resolve the intake at v3 and reload the
  // manifest AFTER a restore commits, reporting {intake v3, head 4}. The
  // head field proves nothing about what was seated; the lock must hold
  // until a COHERENT response (version === head) arrives.
  test.setTimeout(budget(60_000))
  const observed = await mountVersionSurface(page, { splitReadFirstHeadAfterRestore: true })
  const history = page.getByRole('dialog', { name: 'Version history' })
  const v1 = history.getByTestId('vh-row-v1')

  await v1.getByRole('button', { name: 'Restore', exact: true }).click()
  await v1.getByRole('button', { name: 'Restore v1' }).click()

  const persistentLock = page.getByTestId('unreadable-head-lock')
  await expect(persistentLock).toHaveAttribute('data-head', '4')
  // In the studio shell the open drawer overlays the column's right edge, where the lock's Retry sits; close it first (as the two rows above do).
  await history.getByRole('button', { name: 'Close version history' }).click()
  await expect(persistentLock).not.toHaveAttribute('data-pending', 'true')
  await expect(persistentLock.getByRole('button', { name: 'Retry loading' })).toBeVisible()
  await expect(page.locator('[data-quick="quick-undo"]')).toBeDisabled()
  expect(observed.intakeReadsAfterRestore()).toBe(1)

  await persistentLock.getByRole('button', { name: 'Retry loading' }).click()
  await expect(persistentLock).toBeHidden()
  await expect(page.locator('[data-quick="quick-undo"]')).toBeEnabled()
  expect(observed.intakeReadsAfterRestore()).toBe(2)
})

test('an undo that landed after the restore releases the lock instead of wedging it', async ({ page }) => {
  // Round-3 pin: head legitimately DECREASES when an in-flight undo lands
  // after the restore. The response {version 3, head 3, latest 4} is
  // coherent AND post-restore (latest watermark), so the lock must release
  // — a >= head rule would wedge with redo disabled forever.
  test.setTimeout(budget(60_000))
  const observed = await mountVersionSurface(page, { failFirstRepairRead: true, undoLandedOnSecondRead: true })
  const history = page.getByRole('dialog', { name: 'Version history' })
  const v1 = history.getByTestId('vh-row-v1')

  await v1.getByRole('button', { name: 'Restore', exact: true }).click()
  await v1.getByRole('button', { name: 'Restore v1' }).click()

  const persistentLock = page.getByTestId('unreadable-head-lock')
  await expect(persistentLock).toHaveAttribute('data-head', '4')
  // In the studio shell the open drawer overlays the column's right edge, where the lock's Retry sits; close it first (as the two rows above do).
  await history.getByRole('button', { name: 'Close version history' }).click()
  await expect(persistentLock).not.toHaveAttribute('data-pending', 'true')
  await expect(persistentLock.getByRole('button', { name: 'Retry loading' })).toBeVisible()
  await expect(page.locator('[data-quick="quick-undo"]')).toBeDisabled()
  expect(observed.intakeReadsAfterRestore()).toBe(1)

  await persistentLock.getByRole('button', { name: 'Retry loading' }).click()
  await expect(persistentLock).toBeHidden()
  // head 3 / latest 4: redo is the operation that makes sense here.
  await expect(page.locator('[data-quick="quick-redo"]')).toBeEnabled()
  expect(observed.intakeReadsAfterRestore()).toBe(2)
})
