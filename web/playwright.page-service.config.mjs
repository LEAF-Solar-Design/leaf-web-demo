import { defineConfig } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { resolve } from 'node:path'
import { proofWebServer } from './scripts/proof-preview.mjs'

const worker = process.env.LEAF_NATIVE_GATE_WORKER ?? '0'
if (!/^[0-7]$/.test(worker)) throw new Error('Invalid native gate worker')
const port = 5189 + 100 * Number(worker)
const apiPort = 8189 + 100 * Number(worker)
const baseURL = `http://127.0.0.1:${port}`
// Inherit the runner's per-attempt directory; direct invocations get their own UUID.
const directory = process.env.LEAF_PAGE_SMOKE_DIR ||= resolve(`../artifacts/page-service-smoke/w${worker}-${randomUUID()}`)
const quote = value => `'${value.replaceAll("'", "'\\''")}'`
const python = process.env.LEAF_PAGE_SMOKE_PYTHON || 'python3'
// The worker already retains this namespace on failure. Keep textual reports
// before optional binary attachments within its existing per-job size limits.
const reports = `/tmp/gate-results/page-service-smoke/w${worker}-${randomUUID()}`
// The browser still talks to the real Python service above; only the web
// shell changes. LEAF_PW_PREVIEW=1 serves the shared prebuilt proof export.
const web = proofWebServer({
  port,
  env: {
    VITE_MOCK: '0', VITE_CAT_PROOF: '1',
    VITE_API_BASE: 'http://leaf-proof.invalid',
    VITE_INTEGRATIONS_API_ORIGIN: 'https://ops-proof.invalid',
    VITE_TENANT_ID: 'cat-litmus-tenant',
  },
})

export default defineConfig({
  testDir: './e2e',
  testMatch: 'project-page.service.mjs',
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 120_000,
  outputDir: `${reports}/test-results`,
  reporter: [['list'], ['json', { outputFile: `${reports}/report.json` }]],
  use: {
    baseURL, browserName: 'chromium', headless: true,
    actionTimeout: 10_000,
    viewport: { width: 1600, height: 1000 },
    video: 'off', screenshot: 'only-on-failure', trace: 'off',
    reducedMotion: 'reduce',
    serviceWorkers: 'block',
  },
  webServer: [{
    command: `${quote(python)} ../scripts/page_editor_service_smoke.py --port ${apiPort} --ready-file ${quote(`${directory}/ready.json`)} --log-file ${quote(`${directory}/server.log`)}`,
    port: apiPort,
    timeout: 120_000,
    stdout: 'ignore', stderr: 'pipe', reuseExistingServer: false,
    gracefulShutdown: { signal: 'SIGTERM', timeout: 15_000 },
  }, {
    command: web.command,
    url: `${baseURL}/app`,
    timeout: web.timeout,
    stdout: 'ignore', stderr: 'pipe', reuseExistingServer: false,
    gracefulShutdown: { signal: 'SIGTERM', timeout: 15_000 },
    env: web.env,
  }],
})
