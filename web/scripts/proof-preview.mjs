// Mocked-API Playwright proofs: one production export per distinct public
// env, built once and served by the static preview server, in place of one
// `next dev --webpack` compiler per suite (1.5 to 2.5 GiB anonymous RSS each).
//
// Default-on under CI (CI=1/true) and opt-in locally via LEAF_PW_PREVIEW=1;
// LEAF_PW_PREVIEW=0 forces `next dev` anywhere. Flags such as VITE_LIFECYCLE_UI and
// VITE_IOS_SURFACE are folded at build time, so the bundle key covers every
// browser-visible env value plus the source identity. Builds serialize on one
// cross-process lock because `next build` shares web/.next and web/out.
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { PUBLIC_ENV_KEYS, previewPort, sourceIdentity, startPreviewServer } from './next-runtime.mjs'

const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
export const PROOF_BUNDLE_ROOT = path.join(webRoot, '.proof-bundles')
export const PROOF_BUNDLE_SCHEMA = 'leaf.proof-bundle.v1'
// A build that has not finished in this long is presumed dead (its holder
// crashed). Warm `next build` takes about a minute; cold about three.
export const LOCK_STALE_MS = 15 * 60_000
const LOCK_WAIT_MS = 20 * 60_000
const LOCK_POLL_MS = 500

// Suites whose specs need a development-only runtime hook. Production builds
// strip `import.meta.env.DEV` code, so these stay on `next dev`:
//   web-studio-panels-proof: e2e/viewer-grid-toggle.spec.mjs reads
//   mount.__cadviewer (src/components/Viewer.jsx, DEV-only test hook).
export const DEV_SERVER_SUITES = Object.freeze(['web-studio-panels-proof'])

export function previewEnabled(env = process.env) {
  const raw = env.LEAF_PW_PREVIEW
  if (raw === undefined || raw === '') return env.CI === '1' || env.CI === 'true'
  if (raw === '0') return false
  if (raw === '1') return true
  throw new Error('LEAF_PW_PREVIEW must be 0 or 1')
}

// Pure: the env a bundle is built from. Only keys the browser can observe.
export function proofBundleEnv(env) {
  return Object.fromEntries(PUBLIC_ENV_KEYS.filter((key) => env[key] !== undefined).map((key) => [key, String(env[key])]))
}

export function proofBundleKey(env, sourceSha) {
  if (typeof sourceSha !== 'string' || !sourceSha) throw new Error('proof bundle needs a source identity')
  const digest = createHash('sha256')
  digest.update(JSON.stringify({ schema: PROOF_BUNDLE_SCHEMA, source: sourceSha, env: proofBundleEnv(env) }))
  return digest.digest('hex').slice(0, 24)
}

// The Playwright webServer entry for one proof server. Preview only when the
// operator or CI opted in and the suite does not need a dev-only hook.
export function proofWebServer({ port, env: serverEnv, processEnv = process.env, devArgs = ['--hostname', '127.0.0.1'] }) {
  previewPort(port)
  const suite = processEnv.LEAF_GATE_BROWSER_SUITE
  if (previewEnabled(processEnv) && !DEV_SERVER_SUITES.includes(suite)) {
    return {
      command: `node scripts/proof-preview.mjs --port ${port}`,
      // A cold build plus a wait behind another suite's build.
      timeout: 600_000,
      env: serverEnv,
      preview: true,
    }
  }
  return {
    command: `npm run dev -- ${[...devArgs, '--port', String(port)].join(' ')}`,
    timeout: 120_000,
    env: serverEnv,
    preview: false,
  }
}

function sleep(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)
}

function bundleReady(dir, key) {
  try {
    const marker = JSON.parse(readFileSync(path.join(dir, '.proof-bundle.json'), 'utf8'))
    return marker.schema === PROOF_BUNDLE_SCHEMA && marker.key === key && existsSync(path.join(dir, 'index.html'))
  } catch {
    return false
  }
}

// mkdir is atomic on every supported filesystem; the directory is the lock.
export function withBuildLock(root, fn, { now = Date.now, wait = sleep, staleMs = LOCK_STALE_MS, waitMs = LOCK_WAIT_MS } = {}) {
  mkdirSync(root, { recursive: true })
  const lock = path.join(root, '.build.lock')
  const deadline = now() + waitMs
  for (;;) {
    try {
      mkdirSync(lock)
      break
    } catch (error) {
      if (error.code !== 'EEXIST') throw error
      let age = 0
      try { age = now() - statSync(lock).mtimeMs } catch (statError) { if (statError.code !== 'ENOENT') throw statError }
      if (age > staleMs) { rmSync(lock, { recursive: true, force: true }); continue }
      if (now() > deadline) throw new Error(`proof bundle build lock still held after ${waitMs} ms: ${lock}`)
      wait(LOCK_POLL_MS)
    }
  }
  try {
    writeFileSync(path.join(lock, 'owner.json'), JSON.stringify({ pid: process.pid, at: new Date(now()).toISOString() }) + '\n')
    return fn()
  } finally {
    rmSync(lock, { recursive: true, force: true })
  }
}

export function ensureProofBundle({ env = process.env, root = PROOF_BUNDLE_ROOT, build = runBuild } = {}) {
  const sourceSha = sourceIdentity(webRoot, env)
  const key = proofBundleKey(env, sourceSha)
  const dir = path.join(root, key)
  if (bundleReady(dir, key)) return { dir, key, provenance: 'reused' }
  return withBuildLock(root, () => {
    // Another server may have published the same bundle while we waited.
    if (bundleReady(dir, key)) return { dir, key, provenance: 'reused' }
    build({ env: { ...env, LEAF_SOURCE_SHA: sourceSha, LEAF_NEXT_EXPORT_DIR: dir }, dir })
    if (!existsSync(path.join(dir, 'index.html'))) throw new Error(`proof bundle build emitted no index.html: ${dir}`)
    writeFileSync(path.join(dir, '.proof-bundle.json'), JSON.stringify({
      schema: PROOF_BUNDLE_SCHEMA, key, source_sha: sourceSha, env: proofBundleEnv(env), built_at: new Date().toISOString(),
    }, null, 2) + '\n')
    return { dir, key, provenance: 'built' }
  })
}

function runBuild({ env }) {
  const result = spawnSync(process.execPath, [path.join(webRoot, 'scripts/next-build.mjs')], {
    cwd: webRoot, stdio: 'inherit', env, timeout: LOCK_STALE_MS - 60_000,
  })
  if (result.error) throw result.error
  if (result.status !== 0) throw new Error(`proof bundle build failed (exit ${result.status})`)
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const portIndex = process.argv.indexOf('--port')
  if (portIndex === -1) throw new Error('proof-preview needs --port')
  const port = previewPort(process.argv[portIndex + 1])
  const started = Date.now()
  const bundle = ensureProofBundle()
  console.log(`proof-preview: ${bundle.provenance} bundle ${bundle.key} in ${Date.now() - started} ms`)
  startPreviewServer({ distDir: bundle.dir, port, label: `Proof preview ${bundle.key}` })
}
