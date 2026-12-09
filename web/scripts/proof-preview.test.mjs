import assert from 'node:assert/strict'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  BUILD_SCRIPTS, DEV_SERVER_SUITES, EXTERNAL_BUILD_INPUTS, ensureProofBundle, previewEnabled, proofBuildInputs,
  proofBundleEnv, proofBundleKey, proofBundleRuntime, proofSourceIdentity, proofSourceKey, proofWebServer,
  seedNextCache, withBuildLock,
} from './proof-preview.mjs'

const base = { VITE_MOCK: '0', VITE_CAT_PROOF: '1', VITE_API_BASE: 'http://leaf-proof.invalid', VITE_TENANT_ID: 'cat-litmus-tenant' }

test('preview defaults on in CI, off locally, and respects explicit overrides', () => {
  assert.equal(previewEnabled({}), false)
  assert.equal(previewEnabled({ CI: '0' }), false)
  assert.equal(previewEnabled({ CI: '1' }), true)
  assert.equal(previewEnabled({ CI: 'true' }), true)
  assert.equal(previewEnabled({ LEAF_PW_PREVIEW: '0' }), false)
  assert.equal(previewEnabled({ CI: '1', LEAF_PW_PREVIEW: '0' }), false)
  assert.equal(previewEnabled({ LEAF_PW_PREVIEW: '1' }), true)
  assert.throws(() => previewEnabled({ LEAF_PW_PREVIEW: 'yes' }), /must be 0 or 1/)
})

test('bundle key covers build-time flags and source, never private env', () => {
  const key = proofBundleKey(base, 'a'.repeat(40))
  assert.match(key, /^[0-9a-f]{24}$/)
  assert.equal(proofBundleKey({ ...base, SECRET_TOKEN: 'x', LEAF_NEXT_DEV_INSTANCE: 'gate-a' }, 'a'.repeat(40)), key)
  assert.notEqual(proofBundleKey({ ...base, VITE_LIFECYCLE_UI: '1' }, 'a'.repeat(40)), key)
  assert.notEqual(proofBundleKey({ ...base, VITE_IOS_SURFACE: '0' }, 'a'.repeat(40)), proofBundleKey({ ...base, VITE_IOS_SURFACE: '1' }, 'a'.repeat(40)))
  assert.notEqual(proofBundleKey(base, 'b'.repeat(40)), key)
  assert.deepEqual(Object.keys(proofBundleEnv({ ...base, PATH: '/bin' })).sort(), Object.keys(base).sort())
  assert.throws(() => proofBundleKey(base, ''), /source identity/)
})

test('web server stays on next dev unless preview is enabled', () => {
  const dev = proofWebServer({ port: 15000, env: base, processEnv: {} })
  assert.equal(dev.command, 'npm run dev -- --hostname 127.0.0.1 --port 15000')
  assert.equal(dev.timeout, 120_000)
  assert.equal(dev.env, base)
  const lifecycle = proofWebServer({ port: 15040, env: base, processEnv: {}, devArgs: ['--host', '127.0.0.1', '--strictPort'] })
  assert.equal(lifecycle.command, 'npm run dev -- --host 127.0.0.1 --strictPort --port 15040')
  const preview = proofWebServer({ port: 15010, env: base, processEnv: { LEAF_PW_PREVIEW: '1', LEAF_GATE_BROWSER_SUITE: 'web-author-quota-gate' } })
  assert.equal(preview.command, 'node scripts/proof-preview.mjs --port 15010')
  assert.equal(preview.preview, true)
  assert.ok(preview.timeout >= 300_000)
  const ciPreview = proofWebServer({ port: 15020, env: base, processEnv: { CI: '1', LEAF_GATE_BROWSER_SUITE: 'web-author-quota-gate' } })
  assert.equal(ciPreview.command, 'node scripts/proof-preview.mjs --port 15020')
  assert.equal(ciPreview.preview, true)
  const ciOptOut = proofWebServer({ port: 15020, env: base, processEnv: { CI: '1', LEAF_PW_PREVIEW: '0', LEAF_GATE_BROWSER_SUITE: 'web-author-quota-gate' } })
  assert.equal(ciOptOut.preview, false)
  const panelsPreview = proofWebServer({ port: 15020, env: base, processEnv: { CI: '1', LEAF_GATE_BROWSER_SUITE: 'web-studio-panels-proof' } })
  assert.equal(panelsPreview.preview, true)
  for (const suite of DEV_SERVER_SUITES) {
    assert.equal(proofWebServer({ port: 15000, env: base, processEnv: { CI: '1', LEAF_GATE_BROWSER_SUITE: suite } }).preview, false)
    assert.equal(proofWebServer({ port: 15000, env: base, processEnv: { LEAF_PW_PREVIEW: '1', LEAF_GATE_BROWSER_SUITE: suite } }).preview, false)
  }
  assert.throws(() => proofWebServer({ port: 0, env: base, processEnv: {} }), /Invalid preview port/)
})

test('build lock serializes, then recovers a stale holder', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'proof-lock-'))
  try {
    assert.equal(withBuildLock(root, () => existsSync(path.join(root, '.build.lock', 'owner.json'))), true)
    assert.equal(existsSync(path.join(root, '.build.lock')), false)
    // A held, fresh lock times out instead of building concurrently.
    mkdirSync(path.join(root, '.build.lock'))
    let clock = Date.now()
    assert.throws(() => withBuildLock(root, () => 'built', { now: () => clock, wait: () => { clock += 1000 }, waitMs: 5000 }), /still held/)
    // The same lock, older than the stale bound, is reclaimed.
    const old = new Date(Date.now() - 60 * 60_000)
    utimesSync(path.join(root, '.build.lock'), old, old)
    assert.equal(withBuildLock(root, () => 'built'), 'built')
    assert.equal(existsSync(path.join(root, '.build.lock')), false)
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('a bundle is built once per key and then reused', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'proof-bundle-'))
  try {
    const env = { ...base, LEAF_SOURCE_SHA: 'c'.repeat(40) }
    const builds = []
    const build = ({ env: childEnv, dir }) => {
      builds.push(childEnv)
      mkdirSync(dir, { recursive: true })
      writeFileSync(path.join(dir, 'index.html'), '<!doctype html>')
    }
    const first = ensureProofBundle({ env, root, build })
    assert.equal(first.provenance, 'built')
    assert.equal(builds.length, 1)
    assert.equal(builds[0].LEAF_NEXT_EXPORT_DIR, first.dir)
    assert.equal(builds[0].LEAF_SOURCE_SHA, 'c'.repeat(40))
    const marker = JSON.parse(readFileSync(path.join(first.dir, '.proof-bundle.json'), 'utf8'))
    assert.equal(marker.key, first.key)
    assert.deepEqual(marker.env, base)
    const second = ensureProofBundle({ env, root, build })
    assert.equal(second.provenance, 'reused')
    assert.equal(builds.length, 1)
    const flagged = ensureProofBundle({ env: { ...env, VITE_LIFECYCLE_UI: '1' }, root, build })
    assert.equal(flagged.provenance, 'built')
    assert.notEqual(flagged.dir, first.dir)
    assert.throws(() => ensureProofBundle({ env: { ...env, VITE_TENANT_ID: 'x' }, root, build: () => {} }), /emitted no index.html/)
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')

function put(root, rel, content = rel) {
  const filename = path.join(root, ...rel.split('/'))
  mkdirSync(path.dirname(filename), { recursive: true })
  writeFileSync(filename, content)
}

function fixtureRepo() {
  const root = mkdtempSync(path.join(os.tmpdir(), 'proof-source-'))
  for (const rel of [
    'web/package.json', 'web/package-lock.json', 'web/next.config.mjs', 'web/.env', 'web/index.html',
    'web/src/app/page.jsx', 'web/src/App.jsx', 'web/src/App.test.jsx', 'web/src/flows/flow.spec.mjs',
    'web/src/__tests__/helper.js', 'web/public/robots.txt', 'web/webpack/loader.cjs', 'web/vite-plugins/engineVersion.js',
    'web/scripts/next-build.mjs', 'web/scripts/next-runtime.mjs', 'web/scripts/check_copy.mjs',
    'web/scripts/proof-preview.mjs', 'web/e2e/walk.spec.mjs', 'web/e2e/helpers.mjs', 'web/walk/run.mjs',
    'web/test/setup.js', 'web/playwright.config.mjs', 'web/vitest.config.js',
    'web/.next/cache/webpack/0.pack', 'web/.proof-bundles/abc/index.html', 'web/out/index.html', 'web/dist/index.html',
    'web/node_modules/next/index.js', 'web/test-results/x.json', 'web/playwright-report/index.html',
    'server/app.py', 'server/solar_tools/solar_autofill.json', 'server/write_tools.json',
    'vendor/assistant-contract/src/integration.js', 'vendor/assistant-contract/src/integration.test.js',
    'docs/parity/solar-ledger.json',
  ]) put(root, rel)
  return root
}

test('the content key ignores tests, e2e, unimported server code and outputs, and tracks every build input', () => {
  const root = fixtureRepo()
  try {
    const original = proofSourceKey(root, {})
    assert.match(original, /^[0-9a-f]{64}$/)
    assert.equal(proofSourceKey(root, {}), original, 'stable across calls')
    const inputs = proofBuildInputs(root)
    assert.ok(inputs.includes('web/src/App.jsx'))
    assert.ok(inputs.includes('web/.env'))
    assert.ok(!inputs.includes('web/scripts/check_copy.mjs'))
    for (const rel of [
      'web/e2e/walk.spec.mjs', 'web/e2e/helpers.mjs', 'web/walk/run.mjs', 'web/test/setup.js', 'web/src/App.test.jsx',
      'web/src/flows/flow.spec.mjs', 'web/src/__tests__/helper.js', 'web/scripts/check_copy.mjs', 'web/scripts/proof-preview.mjs',
      'web/playwright.config.mjs', 'web/vitest.config.js', 'web/.next/cache/webpack/0.pack', 'web/.proof-bundles/abc/index.html',
      'web/out/index.html', 'web/dist/index.html', 'web/node_modules/next/index.js', 'web/test-results/x.json',
      'web/playwright-report/index.html', 'server/app.py', 'server/solar_tools/solar_autofill.json', 'server/write_tools.json',
      'vendor/assistant-contract/src/integration.test.js',
      'docs/parity/solar-ledger.json', 'README.md', 'web/.proof-bundles/new/index.html',
    ]) {
      put(root, rel, `changed ${rel}`)
      assert.equal(proofSourceKey(root, {}), original, `${rel} must not change the key`)
    }
    let previous = original
    for (const rel of [
      'web/src/App.jsx', 'web/src/app/page.jsx', 'web/src/new-module.js', 'web/package-lock.json', 'web/package.json',
      'web/next.config.mjs', 'web/.env', 'web/.env.production', 'web/public/robots.txt', 'web/index.html',
      'web/webpack/loader.cjs', 'web/vite-plugins/engineVersion.js', 'web/scripts/next-build.mjs',
      'web/scripts/next-runtime.mjs', 'web/scripts/ci-prebuilt.mjs', 'vendor/assistant-contract/src/integration.js',
    ]) {
      put(root, rel, `changed ${rel} again`)
      const next = proofSourceKey(root, {})
      assert.notEqual(next, previous, `${rel} must change the key`)
      previous = next
    }
    // Renaming a file with identical content is a different input set.
    rmSync(path.join(root, 'web/src/new-module.js'))
    put(root, 'web/src/new-module-renamed.js', 'changed web/src/new-module.js again')
    assert.notEqual(proofSourceKey(root, {}), previous)
    // An engine override outside the repo is hashed too.
    const engine = path.join(root, 'engine-pkg')
    put(engine, 'engine.js', 'one')
    const withEngine = proofSourceKey(root, { LEAF_CAD_ENGINE_PKG_DIR: engine })
    put(engine, 'engine.js', 'two')
    assert.notEqual(proofSourceKey(root, { LEAF_CAD_ENGINE_PKG_DIR: engine }), withEngine)
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('the content identity fails closed to the git identity, never to a shared key', () => {
  const missing = path.join(os.tmpdir(), `proof-missing-${process.pid}`, 'web')
  const warnings = []
  const identity = proofSourceIdentity(missing, { LEAF_SOURCE_SHA: 'd'.repeat(40) }, { log: (line) => warnings.push(line) })
  assert.equal(identity, 'd'.repeat(40))
  assert.equal(warnings.length, 1)
  assert.match(proofSourceIdentity(path.join(repoRoot, 'web'), {}), /^content:[0-9a-f]{64}$/)
  assert.notEqual(proofBundleKey(base, 'content:' + 'd'.repeat(64)), proofBundleKey(base, 'd'.repeat(40)))
})

test('runtime facts outside the public env split bundle keys', () => {
  const sha = 'content:' + 'a'.repeat(64)
  const runtime = (version, extra = {}) => proofBundleRuntime(extra, { version, platform: 'linux', arch: 'x64' })
  const key = proofBundleKey(base, sha, runtime('v22.17.1'))
  assert.equal(proofBundleKey(base, sha, runtime('v22.17.9')), key, 'a Node patch release shares the bundle')
  assert.notEqual(proofBundleKey(base, sha, runtime('v22.18.0')), key)
  assert.notEqual(proofBundleKey(base, sha, runtime('v24.0.0')), key)
  assert.notEqual(proofBundleKey(base, sha, runtime('v22.17.1', { LEAF_ELEMENT_REF_STAMP: '0' })), key)
  assert.equal(proofBundleKey(base, sha, runtime('v22.17.1', { LEAF_ELEMENT_REF_STAMP: '1' })), key)
  assert.notEqual(proofBundleKey(base, sha, proofBundleRuntime({}, { version: 'v22.17.1', platform: 'darwin', arch: 'x64' })), key)
  assert.throws(() => proofBundleRuntime({ LEAF_ELEMENT_REF_STAMP: 'yes' }), /must be 0 or 1/)
})

// Static specifiers only; a computed path is a review item, not something a regex can see.
const SPECIFIER = /(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+|\brequire\s*\(\s*|\bnew\s+URL\s*\(\s*)(['"`])(\.{1,2}\/[^'"`$]+)\1/g
const RESOLVE_SUFFIXES = ['', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.json', '/index.js', '/index.jsx', '/index.mjs', '/index.ts']

test('every import reachable from a build input is itself a build input', () => {
  const inputs = new Set(proofBuildInputs(repoRoot))
  assert.ok(inputs.size > 100)
  assert.ok(![...inputs].some((input) => input.startsWith('server/')), 'server/ is test-only for web; keep it out of the key')
  for (const rel of EXTERNAL_BUILD_INPUTS) assert.ok([...inputs].some((input) => input === rel || input.startsWith(`${rel}/`)), rel)
  for (const name of BUILD_SCRIPTS) assert.ok(inputs.has(`web/scripts/${name}`), name)
  const missing = []
  let scanned = 0
  let reachedVendor = false
  for (const rel of inputs) {
    if (!/\.(?:[mc]?jsx?|tsx?)$/.test(rel)) continue
    const filename = path.join(repoRoot, ...rel.split('/'))
    const code = readFileSync(filename, 'utf8')
    for (const match of code.matchAll(SPECIFIER)) {
      scanned += 1
      const target = path.resolve(path.dirname(filename), match[2].split(/[?#]/)[0])
      const resolved = RESOLVE_SUFFIXES.map((suffix) => target + suffix).find((candidate) => existsSync(candidate) && statSync(candidate).isFile())
      const relTarget = path.relative(repoRoot, resolved ?? target).split(path.sep).join('/')
      if (relTarget.startsWith('..')) continue
      if (rel.startsWith('web/') && relTarget.startsWith('vendor/')) reachedVendor = true
      if (resolved) {
        if (!inputs.has(relTarget)) missing.push(`${rel} -> ${relTarget}`)
      } else if (existsSync(target) && statSync(target).isDirectory()) {
        if (![...inputs].some((input) => input.startsWith(`${relTarget}/`))) missing.push(`${rel} -> ${relTarget}/`)
      }
    }
  }
  assert.ok(scanned > 500, `scanned only ${scanned} specifiers`)
  assert.ok(reachedVendor, 'the scan must see the vendor imports it guards')
  assert.deepEqual(missing, [], 'add the target to EXTERNAL_BUILD_INPUTS or BUILD_SCRIPTS in proof-preview.mjs')
})

test('the nx seed runs the trusted dep_cache helper only when the cache is configured', () => {
  const calls = []
  const run = (command, args) => {
    calls.push([command, ...args])
    return { status: 0, stdout: 'LEAF_DEP_CACHE kind=nx action=seed result=exact next-cache=seeded\n' }
  }
  assert.equal(seedNextCache({ env: {}, run, log: () => {} }), 'skipped')
  assert.equal(seedNextCache({ env: { LEAF_DEP_CACHE_HELPER: '/h/dep_cache.py' }, run, log: () => {} }), 'skipped')
  assert.equal(seedNextCache({ env: { LEAF_DEP_CACHE_HELPER: '/h/dep_cache.py', LEAF_CI_CACHE_DIR: '/cache', LEAF_DEP_CACHE_OFF: '1' }, run, log: () => {} }), 'skipped')
  assert.equal(calls.length, 0)
  const line = seedNextCache({ env: { LEAF_DEP_CACHE_HELPER: '/h/dep_cache.py', LEAF_CI_CACHE_DIR: '/cache', CODEBUILD_BUILD_ID: 'b:1' }, repoRoot: '/repo', run, log: () => {} })
  assert.match(line, /result=exact next-cache=seeded/)
  assert.deepEqual(calls[0].slice(0, 6), ['python', '-I', '-B', '/h/dep_cache.py', 'seed', '--kind'])
  assert.deepEqual(calls[0].slice(6, 17), ['nx', '--repo', '/repo', '--cache-dir', '/cache', '--writable', '0', '--run', 'b:1', '--node-version', process.version])
  seedNextCache({ env: { LEAF_DEP_CACHE_HELPER: '/h', LEAF_CI_CACHE_DIR: '/c', LEAF_CI_CACHE_WRITABLE: '1' }, run, log: () => {} })
  assert.equal(calls[1][calls[1].indexOf('--writable') + 1], '1')
  assert.equal(seedNextCache({ env: { LEAF_DEP_CACHE_HELPER: '/h', LEAF_CI_CACHE_DIR: '/c' }, run: () => { throw new Error('boom') }, log: () => {} }), 'error')
})
