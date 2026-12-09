import { expect as baseExpect, test } from '@playwright/test'
import { REQUEST, catProofResponse, makeCatProofState } from '../catProofFixture.mjs'
import { scaled } from '../timeScale.mjs'

// Device CI workers differ about 4x in browser speed (2026-11-12: zachs and the two WSL workers on one
// laptop fail every fixed 20 s / 60 s deadline here while run-1 and run-2 pass). Budgets are ceilings,
// not waits: a passing test takes the same time at any scale. LEAF_E2E_TIME_SCALE overrides (1 to 10).
export const budget = (ms) => Math.round(scaled(ms))

export const expect = baseExpect.configure({ timeout: budget(20_000) })

// Synthetic fixture diagnostics, emitted only for the two previously failed cases.
export const restoreProofDiagnostics = new WeakMap()

// A DRAWING mutation, which is what "read-only preview" is about. Telemetry is
// a non-GET too, but it carries no drawing write and the surface emits it on
// interaction (including the preview click itself), so counting it makes the
// preview assertion flaky in a way that says nothing about read-only-ness.
// Everything else non-GET still counts, so a real write during a preview
// fails these rows exactly as before.
export const TELEMETRY_PATHS = new Set(['/api/telemetry'])
export const SAVE_DXF = [
  '0', 'SECTION', '2', 'ENTITIES',
  '0', 'LINE', '5', '10', '8', 'Panels',
  '10', '0', '20', '0', '30', '0', '11', '100', '21', '50', '31', '0',
  '0', 'ENDSEC', '0', 'EOF', '',
].join('\n')

export function isDrawingMutation(method, path) {
  return method !== 'GET' && !TELEMETRY_PATHS.has(path)
}

export function versionRows(head) {
  return [
    { v: 1, parent: null, tool: 'base', note: 'Original drawing', delta: null },
    { v: 2, parent: 1, tool: 'move-panel', note: 'Moved A', delta: { added: 0, modified: 1, deleted: 0 } },
    { v: 3, parent: 2, tool: 'delete-panel', note: 'Removed B', delta: { added: 0, modified: 0, deleted: 1 } },
    ...(head >= 4 ? [{
      v: 4, parent: 3, tool: 'restore', note: 'restore of version 1',
      delta: { added: 1, modified: 1, deleted: 0 },
    }] : []),
    ...(head >= 5 ? [{
      v: 5, parent: 4, tool: 'restore', note: 'restore of version 2',
      delta: { added: 0, modified: 1, deleted: 0 },
    }] : []),
  ]
}

export async function mountVersionSurface(page, {
  restoredHeadReadable = true,
  stallHistoryAfterRestore = false,
  failFirstRepairRead = false,
  staleFirstHeadAfterRestore = false,
  splitReadFirstHeadAfterRestore = false,
  undoLandedOnSecondRead = false,
  coverSaves = false,
  beforeApprove,
} = {}) {
  const proofState = makeCatProofState()
  let head = 3
  let restoreCount = 0
  let intakeReadsAfterRestore = 0
  let deltasRequested = false
  const savedRows = versionRows(3)
  const saveRequests = []
  // Every drawing-mutating request the surface makes to the API. A read-only
  // preview must add NOTHING to this list; asserting on disabled buttons alone
  // would pass against a UI that greys a control and still fires the request.
  const mutating = []
  const diagnosticStarted = Date.now()
  const diagnosticRoutes = []
  restoreProofDiagnostics.set(page, () => ({
    head, restoreCount, intakeReadsAfterRestore, deltasRequested,
    mutating: [...mutating], routes: diagnosticRoutes.slice(-24),
  }))
  let releaseHistoryRefresh
  const historyRefreshGate = new Promise((resolve) => { releaseHistoryRefresh = resolve })
  const streamWaiters = new Set()
  const notifyStream = () => {
    for (const wake of streamWaiters) wake()
    streamWaiters.clear()
  }
  const waitForStreamEvents = (afterSeq) => new Promise((resolve) => {
    if (proofState.events.some((event) => event.seq > afterSeq)) { resolve(); return }
    const done = () => {
      clearTimeout(timer)
      streamWaiters.delete(done)
      resolve()
    }
    const timer = setTimeout(done, 1500)
    streamWaiters.add(done)
  })
  page.once('close', notifyStream)

  await page.route('**/api/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const method = request.method()
    const path = url.pathname
    if (path === '/api/sessions/cat-session/stream' && method === 'GET') {
      const afterSeq = Number(url.searchParams.get('after_seq')) || 0
      // Fixture emits at most 11 events (two turns). Once caught up, close
      // immediately so no route handler stays pending during teardown.
      if (afterSeq >= 11 && proofState.events.length >= 11) {
        await route.fulfill({
          status: 204,
          body: '',
          headers: { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*' },
        })
        return
      }
      await waitForStreamEvents(afterSeq)
      const pending = proofState.events.filter((event) => event.seq > afterSeq)
      const sse = pending.length
        ? pending.map((event) => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join('')
        : ': keepalive\n\n'
      try {
        await route.fulfill({
          status: 200,
          contentType: 'text/event-stream',
          body: sse,
          headers: {
            'access-control-allow-origin': '*',
            'access-control-allow-headers': '*',
            'cache-control': 'no-cache',
          },
        })
      } catch { /* page closed while stream waiter was active */ }
      return
    }
    if (path.startsWith('/api/drawings/cat-panels/versions') || path === '/api/drawings/cat-panels/intake') {
      diagnosticRoutes.push({ method, path, elapsedMs: Date.now() - diagnosticStarted })
    }
    const multipart = request.headers()['content-type']?.startsWith('multipart/form-data')
    const body = request.postData() && !multipart ? request.postDataJSON() : {}
    if (isDrawingMutation(method, path)) mutating.push(`${method} ${path}`)
    let result

    if (coverSaves && path === '/api/drawings/cat-panels/dxf' && method === 'GET') {
      await route.fulfill({
        status: 200, contentType: 'application/dxf', body: SAVE_DXF,
        headers: {
          'access-control-allow-origin': '*',
          'access-control-expose-headers': 'x-leaf-version, x-leaf-head',
          'x-leaf-version': String(head), 'x-leaf-head': String(head),
        },
      })
      return
    }
    if (coverSaves && /^\/api\/drawings\/cat-panels\/versions\/(edited|plan)$/.test(path) && method === 'POST') {
      const kind = path.split('/').at(-1)
      saveRequests.push({ kind, multipart, body: request.postDataBuffer().toString('utf8') })
      const parent = head++
      savedRows.push({
        v: head, parent, tool: kind === 'edited' ? 'cad-edit-surface' : 'cad-edit-plan',
        note: 'Saved browser edit', delta: { added: 1, modified: 0, deleted: 0 },
      })
      result = { status: 201, body: {
        drawing_id: 'cat-panels', head, latest: head,
        new_version: { drawing_id: 'cat-panels', version: head, parent },
        ...(kind === 'plan' ? { commit: 'dwg-plan' } : {}),
      } }
    } else if (path === '/api/drawings/cat-panels/versions' && method === 'GET') {
      deltasRequested ||= url.searchParams.get('include_deltas') === '1'
      if (restoreCount && stallHistoryAfterRestore) await historyRefreshGate
      result = {
        status: 200,
        body: {
          drawing_id: 'cat-panels', head, latest: head, checkout: coverSaves ? proofState.checkout : null,
          versions: coverSaves ? savedRows : versionRows(head),
        },
      }
    } else if (/^\/api\/drawings\/cat-panels\/versions\/[123]\/restore$/.test(path) && method === 'POST') {
      const restoredFrom = Number(path.split('/').at(-2))
      restoreCount += 1
      if (coverSaves) {
        const parent = head++
        savedRows.push({ v: head, parent, tool: 'restore', note: `restore of version ${restoredFrom}` })
      } else head = 3 + restoreCount
      result = {
        status: 200,
        body: {
          error: null, restored_from: restoredFrom, head, latest: head,
          restored_head_readable: restoreCount > 1 || restoredHeadReadable,
          new_version: { drawing_id: 'cat-panels', version: head, parent: head - 1 },
        },
      }
    } else if (coverSaves && path === '/api/drawings/cat-panels/intake' && method === 'GET') {
      if (restoreCount) intakeReadsAfterRestore += 1
      const requested = url.searchParams.get('version')
      const version = requested && requested !== 'head' ? Number(requested) : head
      result = { status: 200, body: {
        drawing_id: 'cat-panels', intake: proofState.base, version, head, latest: head,
      } }
    } else if (path === '/api/drawings/cat-panels/intake' && method === 'GET' && restoreCount) {
      intakeReadsAfterRestore += 1
      result = failFirstRepairRead && intakeReadsAfterRestore === 1
        ? { status: 503, body: { detail: 'intake cache is still unavailable' } }
        : (() => {
            if (staleFirstHeadAfterRestore && intakeReadsAfterRestore === 1) {
              // A truly STALE pre-restore response: generated before the
              // restore committed, so it reports the OLD latest too — a
              // pre-restore server cannot know about v4.
              return { status: 200, body: { drawing_id: 'cat-panels', intake: proofState.base, version: 3, head: 3, latest: 3 } }
            }
            if (splitReadFirstHeadAfterRestore && intakeReadsAfterRestore === 1) {
              // A SPLIT read: the intake was resolved at v3 but the manifest
              // reloaded after the restore committed — head/latest are new,
              // the seated geometry is not.
              return { status: 200, body: { drawing_id: 'cat-panels', intake: proofState.base, version: 3, head: 4, latest: 4 } }
            }
            if (undoLandedOnSecondRead && intakeReadsAfterRestore >= 2) {
              // An undo issued around the restore landed AFTER it: head is
              // legitimately BELOW the restored version, latest keeps it.
              return { status: 200, body: { drawing_id: 'cat-panels', intake: proofState.base, version: 3, head: 3, latest: 4 } }
            }
            return { status: 200, body: { drawing_id: 'cat-panels', intake: proofState.base, version: head, head, latest: head } }
          })()
    } else {
      result = catProofResponse({
        method, path, body, query: Object.fromEntries(url.searchParams),
      }, proofState)
      if (path === '/api/sessions/cat-session/messages' && method === 'POST') notifyStream()
      if (coverSaves && path === '/api/jobs/cat-job-0002' && method === 'GET') {
        result.body.result.result.new_version = { drawing_id: 'cat-panels', version: 3, parent: 2 }
      }
    }

    await route.fulfill({
      status: result.status,
      contentType: result.body == null ? undefined : 'application/json',
      body: result.body == null ? '' : JSON.stringify(result.body),
      headers: {
        'access-control-allow-origin': '*',
        'access-control-allow-headers': '*',
      },
    })
  })

  await page.goto('/app?drawing=cat-panels')
  await expect(page.locator('.viewer-title')).toContainText('cat.dwg')
  // Each profile starts with its floating panels closed. Enter through the
  // same Studio control a user opens before giving the drawing a command.
  const studio = page.getByRole('navigation', { name: 'Workspace controls' }).getByRole('button', { name: 'Studio', exact: true })
  await studio.click()
  await expect(studio).toHaveAttribute('aria-expanded', 'true')
  // Seat a real versioned drawing through App's production controller path.
  // The initial session intake alone is intentionally unversioned.
  await page.getByLabel('Command bar', { exact: true }).fill(REQUEST)
  await page.getByRole('button', { name: 'Run' }).click()
  const approval = page.locator('.converse-confirm').filter({ hasText: 'arrange-panels-as-cat' })
  if (beforeApprove) await beforeApprove(approval.getByRole('button', { name: 'Approve' }))
  await approval.getByRole('button', { name: 'Approve' }).click()
  const attach = page.getByRole('button', { name: 'Attach' })
  await expect(attach).toBeVisible()
  await attach.click()
  await expect(page.getByRole('button', { name: 'History' })).toBeVisible()
  await page.getByRole('button', { name: 'History' }).click()
  await expect(page.getByRole('dialog', { name: 'Version history' })).toBeVisible()

  return {
    mutating: () => [...mutating],
    deltasRequested: () => deltasRequested,
    intakeReadsAfterRestore: () => intakeReadsAfterRestore,
    restoreCount: () => restoreCount,
    saveRequests,
    releaseHistoryRefresh,
  }
}

export async function saveAndRestoreVersion(page, kind) {
  const observed = await mountVersionSurface(page, { coverSaves: true })
  const history = page.getByRole('dialog', { name: 'Version history' })
  await expect(history.getByTestId('vh-row-v3').locator('.vh-mark')).toHaveText('head')
  await history.getByRole('button', { name: 'Close version history' }).click()

  // Production control: EngineRibbonClusters.jsx, fileTools/save-version,
  // calls session.actions.save(). App.jsx engineSaveTarget.save chooses
  // saveEditedDrawingVersion for a hand import and saveDrawingVersionPlan
  // for a diff against the loaded head. There are no separate save buttons.
  const ribbon = page.getByTestId('drafting-ribbon')
  await page.getByRole('tab', { name: 'Insert', exact: true }).click()
  const save = ribbon.locator('[data-tool="save-version"]')
  if (await save.count() === 0) {
    test.fail(true, `Missing /app Save version control (data-tool="save-version") for the ${kind}-version save; App.jsx gates EngineRibbonClusters on ENV_CAD_EDIT.`)
    expect(await save.count(), 'the ribbon Save version control must exist').toBe(1)
    return
  }

  await expect(page.locator('.workspace-card[data-engine-document="cat-panels-v3.dxf"]')).toHaveCount(1, { timeout: budget(60_000) })
  if (kind === 'edited') {
    const open = ribbon.locator('[data-tool="import-dxf"]')
    await open.click()
    await page.getByLabel('DXF file', { exact: true }).setInputFiles({
      name: 'history-edit.dxf', mimeType: 'application/dxf', buffer: Buffer.from(SAVE_DXF),
    })
    await expect(page.locator('.workspace-card[data-engine-document="history-edit.dxf"]')).toHaveCount(1, { timeout: budget(60_000) })
    await open.click()
  }

  // Use the cockpit's real LINE operands and Run control, as in the
  // one-shell-mount proof. A hand import has no committed base for a plan.
  await page.getByRole('tab', { name: 'Draw', exact: true }).click()
  await expect(page.getByTestId('cad-edit-entity-count')).toHaveText('1')
  await ribbon.locator('[data-tool="draw:createLine"]').click()
  await page.getByLabel('ribbon x', { exact: true }).fill('0')
  await page.getByLabel('ribbon y', { exact: true }).fill('0')
  await page.getByLabel('ribbon x2', { exact: true }).fill('10')
  await page.getByLabel('ribbon y2', { exact: true }).fill('10')
  await page.getByTestId('cockpit-prompt-run').click()
  await expect(page.getByTestId('cad-edit-entity-count')).toHaveText('2', { timeout: budget(60_000) })
  await page.keyboard.press('Escape')
  await page.getByRole('tab', { name: 'Insert', exact: true }).click()
  await expect(save).toBeEnabled()
  const beforeSave = observed.mutating().length
  await save.click()
  await expect.poll(() => observed.saveRequests.length).toBe(1)
  const submitted = observed.saveRequests[0]
  expect(submitted.kind).toBe(kind)
  expect(submitted.multipart).toBe(true)
  expect(submitted.body).toMatch(/name="parent_version"\r\n\r\n3\r\n/)
  expect(submitted.body.includes('name="plan"')).toBe(kind === 'plan')
  expect(observed.mutating().slice(beforeSave)).toContain(`POST /api/drawings/cat-panels/versions/${kind}`)

  // A success message is not the persistence oracle: reopen server-backed
  // history and require exactly one new head with the actual kind label.
  await expect(save).toBeDisabled()
  await page.getByRole('button', { name: 'History', exact: true }).click()
  const saved = history.getByTestId('vh-row-v4')
  await expect(saved.locator('.vh-mark')).toHaveText('head')
  await expect(saved.locator('.vh-tool')).toHaveText(kind === 'edited' ? 'cad-edit-surface' : 'cad-edit-plan')
  await expect(history.locator('.vh-mark')).toHaveCount(1)
  await expect(history.getByTestId('vh-row-v3').locator('.vh-mark')).toHaveCount(0)

  const previous = history.getByTestId('vh-row-v3')
  await previous.getByRole('button', { name: 'Restore', exact: true }).click()
  await previous.getByRole('button', { name: 'Restore v3', exact: true }).click()
  await expect(history).toBeHidden()
  await page.getByRole('button', { name: 'History', exact: true }).click()
  // Restore appends a copy of v3, rather than moving the head pointer back.
  const restored = history.getByTestId('vh-row-v5')
  await expect(restored.locator('.vh-mark')).toHaveText('head')
  await expect(restored.locator('.vh-tool')).toHaveText('restore')
  await expect(restored).toContainText('restore of version 3')
  await expect(saved.locator('.vh-mark')).toHaveCount(0)
  await expect(history.locator('.vh-mark')).toHaveCount(1)
  expect(observed.restoreCount()).toBe(1)
  await expect.poll(() => observed.intakeReadsAfterRestore()).toBeGreaterThan(0)
  expect(observed.saveRequests).toHaveLength(1)
}
