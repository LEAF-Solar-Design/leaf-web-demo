// Mocked-API Playwright proofs: one production export per distinct public
// env, built once and served by the static preview server, in place of one
// `next dev --webpack` compiler per suite (1.5 to 2.5 GiB anonymous RSS each).
//
// Default-on under CI (CI=1/true) and opt-in locally via LEAF_PW_PREVIEW=1;
// LEAF_PW_PREVIEW=0 forces `next dev` anywhere. Flags such as VITE_LIFECYCLE_UI and
// VITE_IOS_SURFACE are folded at build time, so the bundle key covers every
// browser-visible env value plus the source identity. Builds serialize on one
// cross-process lock because `next build` shares web/.next and web/out.
//
// The source identity is a content hash of every build input (proofSourceIdentity),
// not the git commit, so a commit that leaves the web build inputs alone reuses the
// bundle. Bundles persist across CI containers in $LEAF_CI_CACHE_DIR/proof-bundles
// (scripts/proof-bundle-cache.mjs): every job reads, only trusted main jobs write.
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { closeSync, existsSync, lstatSync, mkdirSync, openSync, readdirSync, readFileSync, readSync, readlinkSync, rmSync, statSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { PUBLIC_ENV_KEYS, elementRefEnabled, previewPort, sourceIdentity, startPreviewServer } from './next-runtime.mjs'
import { bundleFileManifest, proofCacheRoot, proofCacheWritable, publishToCache, restoreFromCache } from './proof-bundle-cache.mjs'

const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
export const PROOF_BUNDLE_ROOT = path.join(webRoot, '.proof-bundles')
// v2: markers carry a per-file SHA-256 manifest and keys are content-addressed.
export const PROOF_BUNDLE_SCHEMA = 'leaf.proof-bundle.v2'
export const PROOF_SOURCE_SCHEMA = 'leaf.proof-source.v1'

// Build inputs outside web/ that the build imports (vendored contracts, UI and the
// CAD worker). server/ is imported only by tests, so server changes reuse bundles.
// scripts/proof-preview.test.mjs scans every import reachable from a build input
// and fails if one that leaves web/ is not covered here.
export const EXTERNAL_BUILD_INPUTS = Object.freeze(['vendor'])
// web/scripts is mostly checks and proofs; only the build chain is an input.
// The same test checks this list is closed under the build chain's imports.
export const BUILD_SCRIPTS = Object.freeze(['bundle-assets.mjs', 'ci-prebuilt.mjs', 'next-build.mjs', 'next-runtime.mjs'])
// Test-only and generated trees never change the exported bundle.
const EXCLUDED_DIRS = new Set([
  'node_modules', 'e2e', 'walk', 'test', 'tests', '__tests__', '__mocks__', '__snapshots__',
  'out', 'dist', 'test-results', 'playwright-report', 'coverage',
])
const EXCLUDED_WEB_FILES = /^(?:playwright\..*|vitest\..*)$/
const TEST_FILE = /\.(?:test|spec)\.[^/]+$/
// Hashing refuses (and falls back to the git SHA) past these bounds.
const MAX_INPUT_FILES = 50_000
const MAX_INPUT_BYTES = 1024 ** 3
// A build that has not finished in this long is presumed dead (its holder
// crashed). Warm `next build` takes about a minute; cold about three.
export const LOCK_STALE_MS = 15 * 60_000
const LOCK_WAIT_MS = 20 * 60_000
const LOCK_POLL_MS = 500

// Suites whose specs need a development-only runtime hook. Production builds
// strip `import.meta.env.DEV` code, so any listed suite stays on `next dev`.
// (e2e/viewer-grid-toggle.spec.mjs now reads the production-safe
// mount.__leafViewerObservation.project hook, so web-studio-panels-proof runs
// on the shared production preview export too.)
export const DEV_SERVER_SUITES = Object.freeze([])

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

// Pure: build-relevant runtime facts outside the public env. A different Node
// minor, platform or element-ref stamp must never share a bundle.
export function proofBundleRuntime(env, { version = process.version, platform = process.platform, arch = process.arch } = {}) {
  const match = /^v?(\d+)\.(\d+)\./.exec(version)
  return { node: match ? `${match[1]}.${match[2]}` : String(version), platform, arch, element_ref: elementRefEnabled(env) }
}

export function proofBundleKey(env, sourceSha, runtime = proofBundleRuntime(env)) {
  if (typeof sourceSha !== 'string' || !sourceSha) throw new Error('proof bundle needs a source identity')
  const digest = createHash('sha256')
  digest.update(JSON.stringify({ schema: PROOF_BUNDLE_SCHEMA, source: sourceSha, env: proofBundleEnv(env), runtime }))
  return digest.digest('hex').slice(0, 24)
}

function compareNames(a, b) {
  return a < b ? -1 : a > b ? 1 : 0
}

function excludedName(name, isDirectory) {
  if (name.startsWith('.')) return isDirectory || !name.startsWith('.env')
  if (isDirectory) return EXCLUDED_DIRS.has(name) || name.startsWith('.next')
  return TEST_FILE.test(name)
}

// Every build input under repoRoot, as sorted POSIX paths. Bounded and
// symlink-safe: a link is recorded by its target string, never followed.
export function proofBuildInputs(repoRoot) {
  const web = path.join(repoRoot, 'web')
  const inputs = []
  const visit = (absolute, rel) => {
    let info
    try { info = lstatSync(absolute) } catch (error) { if (error.code === 'ENOENT') return; throw error }
    if (info.isSymbolicLink() || info.isFile()) { inputs.push(rel); return }
    if (!info.isDirectory()) return
    for (const entry of readdirSync(absolute, { withFileTypes: true }).sort((a, b) => compareNames(a.name, b.name))) {
      if (excludedName(entry.name, entry.isDirectory())) continue
      visit(path.join(absolute, entry.name), `${rel}/${entry.name}`)
      if (inputs.length > MAX_INPUT_FILES) throw new Error('proof source inputs exceed the file bound')
    }
  }
  for (const entry of readdirSync(web, { withFileTypes: true }).sort((a, b) => compareNames(a.name, b.name))) {
    if (excludedName(entry.name, entry.isDirectory())) continue
    if (entry.name === 'scripts' && entry.isDirectory()) {
      for (const name of BUILD_SCRIPTS) visit(path.join(web, 'scripts', name), `web/scripts/${name}`)
      continue
    }
    if (!entry.isDirectory() && EXCLUDED_WEB_FILES.test(entry.name)) continue
    visit(path.join(web, entry.name), `web/${entry.name}`)
  }
  for (const rel of EXTERNAL_BUILD_INPUTS) visit(path.join(repoRoot, ...rel.split('/')), rel)
  return inputs.sort(compareNames)
}

function hashInput(filename, digest, budget) {
  const info = lstatSync(filename)
  if (info.isSymbolicLink()) { digest.update(`link\0${readlinkSync(filename)}\0`); return 0 }
  if (info.size > budget) throw new Error('proof source inputs exceed the byte bound')
  const file = createHash('sha256')
  const buffer = Buffer.allocUnsafe(1024 ** 2)
  const fd = openSync(filename, 'r')
  let size = 0
  try {
    for (;;) {
      const read = readSync(fd, buffer, 0, buffer.length, null)
      if (read === 0) break
      size += read
      if (size > budget) throw new Error('proof source inputs exceed the byte bound')
      file.update(buffer.subarray(0, read))
    }
  } finally {
    closeSync(fd)
  }
  digest.update(`file\0${size}\0${file.digest('hex')}\0`)
  return size
}

// Content identity of every input `next build` reads, plus the CAD engine the
// build stamps in (LEAF_CAD_ENGINE_PKG_DIR can point outside the repo). Throws
// on any failure; callers use proofSourceIdentity, which falls back to git.
export function proofSourceKey(repoRoot, env = process.env) {
  const digest = createHash('sha256')
  digest.update(`${PROOF_SOURCE_SCHEMA}\n`)
  let budget = MAX_INPUT_BYTES
  for (const rel of proofBuildInputs(repoRoot)) {
    digest.update(`${rel}\0`)
    budget -= hashInput(path.join(repoRoot, ...rel.split('/')), digest, budget)
  }
  // vite-plugins/engineVersion.js reads vendor/*/pkg-web (hashed above) unless
  // LEAF_CAD_ENGINE_PKG_DIR points elsewhere; hash the files it would stamp.
  const override = env.LEAF_CAD_ENGINE_PKG_DIR
  if (typeof override === 'string' && override.length > 0) {
    for (const name of ['engine.js', 'engine_bg.wasm']) {
      const filename = path.join(path.resolve(override), name)
      digest.update(`engine\0${name}\0`)
      if (existsSync(filename)) budget -= hashInput(filename, digest, budget)
      else digest.update('absent\0')
    }
  }
  return digest.digest('hex')
}

// The source identity a proof bundle is keyed on: a content hash of the build
// inputs, so commits that do not touch them reuse the bundle. Fails closed to the
// git SHA (sourceIdentity), which never collides with a content identity.
export function proofSourceIdentity(root = webRoot, env = process.env, { log = console.warn } = {}) {
  try {
    return `content:${proofSourceKey(path.resolve(root, '..'), env)}`
  } catch (error) {
    log(`proof-preview: content hash failed (${error.message}); keying on the git source identity`)
    return sourceIdentity(root, env)
  }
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

// On a persistent-cache miss, warm web/.next/cache from dep_cache's `nx` entry
// before building. ci.sh seeds it only on shard 0 (its web bundle step), so
// browser shards 1..n otherwise compile cold. Uses the trusted helper ci.sh
// extracted; fails open, and dep_cache leaves an existing .next/cache alone.
export function seedNextCache({ env = process.env, repoRoot = path.resolve(webRoot, '..'), run = spawnSync, log = console.log } = {}) {
  const helper = env.LEAF_DEP_CACHE_HELPER
  if (!helper || !env.LEAF_CI_CACHE_DIR || env.LEAF_DEP_CACHE_OFF === '1') return 'skipped'
  try {
    const result = run('python', ['-I', '-B', helper, 'seed', '--kind', 'nx', '--repo', repoRoot,
      '--cache-dir', env.LEAF_CI_CACHE_DIR, '--writable', proofCacheWritable(env) ? '1' : '0',
      '--run', env.CODEBUILD_BUILD_ID || 'local', '--node-version', process.version], {
      encoding: 'utf8', timeout: 90_000, stdio: ['ignore', 'pipe', 'pipe'],
    })
    const line = (result.stdout || '').trim().split('\n').pop() || `LEAF_DEP_CACHE kind=nx action=seed result=error status=${result.status}`
    log(`proof-preview: ${line}`)
    return line
  } catch (error) {
    log(`proof-preview: nx seed failed (${error.message}); building cold`)
    return 'error'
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

export function ensureProofBundle({
  env = process.env, root = PROOF_BUNDLE_ROOT, build = runBuild,
  identity = () => proofSourceIdentity(webRoot, env),
  cacheRoot = proofCacheRoot(env), writable = proofCacheWritable(env),
  seedNext = () => seedNextCache({ env }), log = console.log,
} = {}) {
  const sourceIdentityValue = identity()
  const key = proofBundleKey(env, sourceIdentityValue)
  const dir = path.join(root, key)
  if (bundleReady(dir, key)) return { dir, key, provenance: 'reused' }
  return withBuildLock(root, () => {
    // Another server may have published the same bundle while we waited.
    if (bundleReady(dir, key)) return { dir, key, provenance: 'reused' }
    if (cacheRoot) {
      const restored = restoreFromCache({ cacheRoot, key, schema: PROOF_BUNDLE_SCHEMA, destination: dir, writable, log })
      if (restored.result === 'hit' && bundleReady(dir, key)) return { dir, key, provenance: 'cached' }
      rmSync(dir, { recursive: true, force: true })
      seedNext()
    }
    // The git commit is still what the bundle reports as its build (__BUILD_HASH__).
    const sourceSha = sourceIdentity(webRoot, env)
    build({ env: { ...env, LEAF_SOURCE_SHA: sourceSha, LEAF_NEXT_EXPORT_DIR: dir }, dir })
    if (!existsSync(path.join(dir, 'index.html'))) throw new Error(`proof bundle build emitted no index.html: ${dir}`)
    writeFileSync(path.join(dir, '.proof-bundle.json'), JSON.stringify({
      schema: PROOF_BUNDLE_SCHEMA, key, source_identity: sourceIdentityValue, source_sha: sourceSha,
      env: proofBundleEnv(env), runtime: proofBundleRuntime(env), built_at: new Date().toISOString(),
      files: bundleFileManifest(dir),
    }, null, 2) + '\n')
    if (cacheRoot && writable) {
      const published = publishToCache({ cacheRoot, key, schema: PROOF_BUNDLE_SCHEMA, source: dir, writable, log })
      log(`proof-preview: cache publish ${key} result=${published.result}`)
    }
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
