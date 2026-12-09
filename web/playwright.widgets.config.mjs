import { defineConfig } from '@playwright/test'
import { build, preview } from 'vite'
import react from '@vitejs/plugin-react'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('.', import.meta.url))
const fixture = '/e2e/widgets/harness.html'
const vite = {
  configFile: false, envFile: false, root, publicDir: false,
  plugins: [react()], resolve: { dedupe: ['react', 'react-dom'] },
  build: { outDir: '../artifacts/widget-regression-bundle', emptyOutDir: true,
    rollupOptions: { input: fileURLToPath(new URL(`.${fixture}`, import.meta.url)) } },
  preview: { host: '127.0.0.1', port: 5197, strictPort: true },
}
if (process.argv.includes('--serve')) {
  const portIndex = process.argv.indexOf('--port')
  const requestedPort = portIndex !== -1 ? Number(process.argv[portIndex + 1]) : 5197
  const serveConfig = requestedPort === 0
    ? { ...vite, preview: { host: '127.0.0.1', port: 0, strictPort: false } }
    : { ...vite, preview: { host: '127.0.0.1', port: requestedPort, strictPort: true } }
  await build(serveConfig)
  const server = await preview(serveConfig)
  const address = server.httpServer.address()
  if (address && typeof address !== 'string') {
    console.log(`LEAF_WIDGET_SERVER_URL=http://127.0.0.1:${address.port}`)
  }
  for (const signal of ['SIGTERM', 'SIGINT']) process.once(signal, () => {
    server.httpServer.close(() => process.exit(0))
  })
}

const externalServerUrl = process.env.LEAF_WIDGET_SERVER_URL
if (externalServerUrl && !/^http:\/\/127\.0\.0\.1:\d+$/.test(externalServerUrl)) {
  throw new Error(`LEAF_WIDGET_SERVER_URL must be an IPv4 loopback origin: ${externalServerUrl}`)
}

export default defineConfig({
  testDir: './e2e/widgets', testMatch: '*.spec.mjs', workers: 1, retries: 0,
  timeout: 60000, outputDir: '../artifacts/widget-regression',
  use: { baseURL: externalServerUrl || 'http://127.0.0.1:5197', browserName: 'chromium',
    viewport: { width: 1600, height: 1000 }, screenshot: 'only-on-failure',
    trace: 'off', video: 'off', reducedMotion: 'reduce' },
  ...(externalServerUrl ? {} : {
    webServer: { command: 'node playwright.widgets.config.mjs --serve', cwd: root,
      url: `http://127.0.0.1:5197${fixture}`, reuseExistingServer: false, timeout: 180000 },
  }),
})
