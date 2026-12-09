import { test, expect } from '@playwright/test'
import { execFile, spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { writeFile } from 'node:fs/promises'
import { promisify } from 'node:util'
import { fileURLToPath } from 'node:url'

const execute = promisify(execFile)
const web = fileURLToPath(new URL('../../', import.meta.url))
const cli = fileURLToPath(new URL('../../node_modules/@playwright/test/cli.js', import.meta.url))
const config = fileURLToPath(new URL('../../playwright.widgets.config.mjs', import.meta.url))
const staticConfig = fileURLToPath(new URL('../../playwright.widget-static.config.mjs', import.meta.url))
const inputConfig = fileURLToPath(new URL('../../playwright.widget-input.config.mjs', import.meta.url))

// Build the widget fixture bundle once and run all three child Playwright suites
// concurrently against the shared preview server (eliminating 2 redundant Vite
// builds and overlapping the 11s static-clock observation with the other cases).
let childRuns = null

function startSharedWidgetServer() {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [config, '--serve', '--port', '0'], {
      cwd: web,
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    let stdout = ''
    let stderr = ''
    let settled = false
    const timer = setTimeout(() => {
      if (settled) return
      settled = true
      try { child.kill('SIGKILL') } catch {}
      reject(new Error(`Shared widget server timed out:\n${stdout}\n${stderr}`))
    }, 180_000)
    const close = () => new Promise((done) => {
      if (child.exitCode !== null || child.killed) { done(); return }
      const force = setTimeout(() => { try { child.kill('SIGKILL') } catch {}; done() }, 5_000)
      child.once('close', () => { clearTimeout(force); done() })
      try { child.kill('SIGTERM') } catch { clearTimeout(force); done() }
    })
    child.stdout.on('data', (chunk) => {
      stdout += String(chunk)
      const match = stdout.match(/LEAF_WIDGET_SERVER_URL=(http:\/\/127\.0\.0\.1:\d+)/)
      if (match && !settled) {
        settled = true
        clearTimeout(timer)
        resolve({ url: match[1], close })
      }
    })
    child.stderr.on('data', (chunk) => { stderr += String(chunk) })
    child.once('error', (error) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      reject(error)
    })
    child.once('close', (code) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      reject(new Error(`Shared widget server exited early (${code}):\n${stdout}\n${stderr}`))
    })
  })
}

function runWidgetChild(configPath, workers, serverUrl) {
  return execute(process.execPath, [
    cli, 'test', '--config', configPath, '--reporter=json', `--workers=${workers}`, '--global-timeout=120000',
  ], {
    cwd: web,
    env: { ...process.env, LEAF_WIDGET_SERVER_URL: serverUrl },
    windowsHide: true,
    timeout: 160000,
    maxBuffer: 16 * 1024 * 1024,
  })
}

async function verifyWidgetChild(settled, testInfo, { reportName, logName, expected, schema }) {
  if (settled.status === 'rejected') throw settled.reason
  const { stdout, stderr } = settled.value
  const report = JSON.parse(stdout)
  const reportPath = testInfo.outputPath(reportName)
  await writeFile(reportPath, stdout)
  await testInfo.attach(reportName, { path: reportPath, contentType: 'application/json' })
  if (stderr) {
    const logPath = testInfo.outputPath(logName)
    await writeFile(logPath, stderr)
    await testInfo.attach(logName, { path: logPath, contentType: 'text/plain' })
  }
  expect(report.errors).toEqual([])
  expect(report.stats).toMatchObject({ expected, unexpected: 0, skipped: 0, flaky: 0 })
  // Green device jobs retain their log, but discard attachment files.
  console.log('LEAF_WIDGET_BROWSER ' + JSON.stringify({
    schema,
    expected: report.stats.expected, unexpected: report.stats.unexpected,
    skipped: report.stats.skipped, flaky: report.stats.flaky,
    errors: report.errors.length, report_sha256: createHash('sha256').update(stdout).digest('hex'),
  }))
}

test.beforeAll(async () => {
  test.setTimeout(240000)
  const server = await startSharedWidgetServer()
  try {
    const [journey, staticClock, input] = await Promise.allSettled([
      runWidgetChild(config, 2, server.url),
      runWidgetChild(staticConfig, 1, server.url),
      runWidgetChild(inputConfig, 2, server.url),
    ])
    childRuns = { journey, staticClock, input }
  } finally {
    await server.close()
  }
})

// The existing studio-walk-regressions native gate discovers this bridge.
// The child owns its fixture cases; all six cases must actually pass.
test('widget browser journey executes all six fixture regressions without skips', async ({}, testInfo) => {
  test.setTimeout(180000)
  await verifyWidgetChild(childRuns.journey, testInfo, {
    reportName: 'widget-browser-report.json',
    logName: 'widget-browser-build.log',
    expected: 6,
    schema: 'leaf.widget-browser.v1',
  })
})

// Separate child keeps the original six recovery assertions/count unchanged.
test('saved literal preview clock stays idle without skips', async ({}, testInfo) => {
  test.setTimeout(180000)
  await verifyWidgetChild(childRuns.staticClock, testInfo, {
    reportName: 'widget-static-clock-report.json',
    logName: 'widget-static-clock-build.log',
    expected: 1,
    schema: 'leaf.widget-static-clock.v1',
  })
})

// Input journeys run separately from the settled recovery and idle-clock counts.
test('keyboard, Unicode and text-boundary widget journeys pass without skips', async ({}, testInfo) => {
  test.setTimeout(180000)
  await verifyWidgetChild(childRuns.input, testInfo, {
    reportName: 'widget-input-report.json',
    logName: 'widget-input-build.log',
    expected: 3,
    schema: 'leaf.widget-input.v1',
  })
})
