import { defineConfig } from '@playwright/test'
import { gateBrowserResources } from './scripts/gate-browser-resources.mjs'
import { proofWebServer } from './scripts/proof-preview.mjs'

const resources = gateBrowserResources()
const [port] = resources.ports
const baseURL = `http://127.0.0.1:${port}`
// LEAF_PW_PREVIEW=1 serves a shared prebuilt proof export instead of next dev.
const server = proofWebServer({
  port,
  env: {
    ...(resources.isolated ? { LEAF_NEXT_DEV_INSTANCE: resources.instances[0] } : {}),
    VITE_MOCK: '0',
    VITE_CAT_PROOF: '1',
    VITE_API_BASE: 'http://leaf-proof.invalid',
    VITE_INTEGRATIONS_API_ORIGIN: 'https://ops-proof.invalid',
    VITE_TENANT_ID: 'cat-litmus-tenant',
  },
})

export default defineConfig({
  testDir: './e2e',
  testIgnore: ['**/project/**'],
  workers: 1,
  outputDir: `${resources.reportRoot}/test-results`,
  reporter: [['list'], ['html', {
    open: 'never',
    outputFolder: `${resources.reportRoot}/report`,
  }]],
  use: {
    baseURL,
    browserName: 'chromium',
    headless: true,
    video: 'retain-on-failure',
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    viewport: { width: 1600, height: 1000 },
  },
  webServer: {
    command: server.command,
    url: `${baseURL}/app`,
    reuseExistingServer: false,
    timeout: server.timeout,
    env: server.env,
  },
})
