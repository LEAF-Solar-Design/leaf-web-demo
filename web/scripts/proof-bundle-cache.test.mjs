import assert from 'node:assert/strict'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs'
import { get } from 'node:http'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { ensureProofBundle, PROOF_BUNDLE_SCHEMA } from './proof-preview.mjs'
import {
  bundleFileManifest, MARKER, proofCacheRoot, pruneCache, publishToCache, restoreFromCache,
} from './proof-bundle-cache.mjs'
import { startPreviewServer } from './next-runtime.mjs'

const base = { VITE_MOCK: '0', VITE_CAT_PROOF: '1', VITE_API_BASE: 'http://leaf-proof.invalid', VITE_TENANT_ID: 'cat-litmus-tenant' }
const quiet = () => {}

function tree(root) {
  if (!existsSync(root)) return {}
  const out = {}
  const visit = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name)
      const info = statSync(full)
      out[path.relative(root, full).split(path.sep).join('/')] = entry.isDirectory()
        ? `dir:${info.mtimeMs}` : `${info.size}:${info.mtimeMs}:${readFileSync(full, 'base64')}`
      if (entry.isDirectory()) visit(full)
    }
  }
  visit(root)
  return out
}

function fakeBuild(builds, body = 'built') {
  return ({ env: childEnv, dir }) => {
    builds.push(childEnv)
    mkdirSync(path.join(dir, '_next/static/chunks'), { recursive: true })
    writeFileSync(path.join(dir, 'index.html'), `<!doctype html>${body}`)
    writeFileSync(path.join(dir, '_next/static/chunks/main.js'), `console.log(${JSON.stringify(body)})`)
  }
}

function sandbox() {
  const top = mkdtempSync(path.join(os.tmpdir(), 'proof-cache-'))
  const cacheDir = path.join(top, 'cache')
  mkdirSync(cacheDir)
  return { top, cacheDir, cacheRoot: path.join(cacheDir, 'proof-bundles'), local: (name) => path.join(top, name, '.proof-bundles') }
}

function ensure(box, name, { writable, build, identity = 'content:' + 'e'.repeat(64), env = base, seeds = [] }) {
  return ensureProofBundle({
    env, root: box.local(name), build, identity: () => identity, cacheRoot: box.cacheRoot, writable,
    seedNext: () => seeds.push(name), log: quiet,
  })
}

test('cache root honours LEAF_CI_CACHE_DIR, the shared kill switches and a missing mount', () => {
  const box = sandbox()
  try {
    assert.equal(proofCacheRoot({}), null)
    assert.equal(proofCacheRoot({ LEAF_CI_CACHE_DIR: path.join(box.top, 'absent') }), null)
    assert.equal(proofCacheRoot({ LEAF_CI_CACHE_DIR: box.cacheDir }), box.cacheRoot)
    assert.equal(proofCacheRoot({ LEAF_CI_CACHE_DIR: box.cacheDir, LEAF_DEP_CACHE_OFF: '1' }), null)
    writeFileSync(path.join(box.cacheDir, '.leaf-dep-cache-off-pb'), '')
    assert.equal(proofCacheRoot({ LEAF_CI_CACHE_DIR: box.cacheDir }), null)
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('a writable main job publishes atomically; a read-only job reuses it with zero cache writes', () => {
  const box = sandbox()
  try {
    const builds = []
    const seeds = []
    const main = ensure(box, 'main', { writable: true, build: fakeBuild(builds), seeds })
    assert.equal(main.provenance, 'built')
    assert.deepEqual(seeds, ['main'], 'a persistent-cache miss warms .next/cache before building')
    const entry = path.join(box.cacheRoot, main.key)
    assert.deepEqual(readdirSync(box.cacheRoot), [main.key], 'no temp directory is left behind')
    const marker = JSON.parse(readFileSync(path.join(entry, MARKER), 'utf8'))
    assert.equal(marker.schema, PROOF_BUNDLE_SCHEMA)
    assert.equal(marker.key, main.key)
    assert.deepEqual(Object.keys(marker.files).sort(), ['_next/static/chunks/main.js', 'index.html'])
    assert.deepEqual(marker.files, bundleFileManifest(entry))

    const before = tree(box.cacheDir)
    const pr = ensure(box, 'pr', { writable: false, build: () => assert.fail('a verified hit must not build'), seeds })
    assert.equal(pr.provenance, 'cached')
    assert.equal(pr.key, main.key)
    assert.deepEqual(seeds, ['main'], 'a hit skips the .next/cache seed')
    assert.equal(readFileSync(path.join(pr.dir, 'index.html'), 'utf8'), '<!doctype html>built')
    assert.deepEqual(bundleFileManifest(pr.dir), marker.files)
    assert.deepEqual(tree(box.cacheDir), before, 'a read-only job writes nothing to the cache')
    assert.ok(!pr.dir.startsWith(box.cacheDir), 'the preview serves a private copy, never the shared entry')

    // Inside one container the restored local copy is then reused as before.
    assert.equal(ensure(box, 'pr', { writable: false, build: () => assert.fail('no rebuild') }).provenance, 'reused')
    assert.equal(builds.length, 1)
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('a corrupt, padded or escaping cache entry fails closed to a local build', () => {
  const box = sandbox()
  try {
    const first = ensure(box, 'main', { writable: true, build: fakeBuild([]) })
    const entry = path.join(box.cacheRoot, first.key)
    const chunk = path.join(entry, '_next/static/chunks/main.js')
    const original = readFileSync(chunk)
    const cases = [
      ['same-size byte flip', () => writeFileSync(chunk, Buffer.from(original.toString().replace('built', 'bxilt')))],
      ['truncated file', () => writeFileSync(chunk, original.subarray(0, 3))],
      ['missing file', () => rmSync(chunk)],
      ['extra unlisted file', () => writeFileSync(path.join(entry, 'evil.js'), 'alert(1)')],
      ['manifest path escape', () => {
        const marker = JSON.parse(readFileSync(path.join(entry, MARKER), 'utf8'))
        marker.files['../escape.js'] = marker.files['index.html']
        writeFileSync(path.join(entry, MARKER), JSON.stringify(marker))
      }],
      ['wrong key in marker', () => {
        const marker = JSON.parse(readFileSync(path.join(entry, MARKER), 'utf8'))
        marker.key = 'f'.repeat(24)
        writeFileSync(path.join(entry, MARKER), JSON.stringify(marker))
      }],
      ['unparseable marker', () => writeFileSync(path.join(entry, MARKER), '{')],
    ]
    for (const [label, tamper] of cases) {
      rmSync(entry, { recursive: true, force: true })
      const fresh = publishToCache({ cacheRoot: box.cacheRoot, key: first.key, schema: PROOF_BUNDLE_SCHEMA, source: first.dir, writable: true, log: quiet })
      assert.equal(fresh.result, 'published', label)
      tamper()
      const before = tree(box.cacheDir)
      const builds = []
      const name = `pr-${label.replace(/\W+/g, '-')}`
      const result = ensure(box, name, { writable: false, build: fakeBuild(builds, 'rebuilt') })
      assert.equal(result.provenance, 'built', label)
      assert.equal(builds.length, 1, label)
      assert.equal(readFileSync(path.join(result.dir, 'index.html'), 'utf8'), '<!doctype html>rebuilt', label)
      assert.ok(!existsSync(path.join(result.dir, 'evil.js')), label)
      assert.ok(!existsSync(path.join(box.local(name), '..', 'escape.js')), label)
      assert.deepEqual(tree(box.cacheDir), before, `${label}: a read-only job leaves even a bad entry alone`)
      assert.deepEqual(readdirSync(box.local(name)).filter((n) => n.includes('.restore-')), [], `${label}: no staging left behind`)
    }
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('a writable job replaces a corrupt entry with its own verified build', () => {
  const box = sandbox()
  try {
    const first = ensure(box, 'main', { writable: true, build: fakeBuild([], 'first') })
    const entry = path.join(box.cacheRoot, first.key)
    writeFileSync(path.join(entry, 'index.html'), '<!doctype html>tampered')
    const builds = []
    const next = ensure(box, 'main-2', { writable: true, build: fakeBuild(builds, 'second') })
    assert.equal(next.provenance, 'built')
    assert.equal(builds.length, 1)
    assert.deepEqual(readdirSync(box.cacheRoot), [first.key])
    assert.equal(readFileSync(path.join(entry, 'index.html'), 'utf8'), '<!doctype html>second')
    assert.equal(ensure(box, 'pr', { writable: false, build: () => assert.fail('hit') }).provenance, 'cached')
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('restore and publish never throw and report a plain miss for an absent entry', () => {
  const box = sandbox()
  try {
    const destination = path.join(box.local('x'), 'a'.repeat(24))
    assert.deepEqual(restoreFromCache({ cacheRoot: box.cacheRoot, key: 'a'.repeat(24), schema: PROOF_BUNDLE_SCHEMA, destination, log: quiet }), { result: 'miss' })
    assert.deepEqual(restoreFromCache({ cacheRoot: box.cacheRoot, key: '../../etc', schema: PROOF_BUNDLE_SCHEMA, destination, log: quiet }), { result: 'miss' })
    assert.equal(publishToCache({ cacheRoot: box.cacheRoot, key: 'a'.repeat(24), schema: PROOF_BUNDLE_SCHEMA, source: path.join(box.top, 'nope'), writable: true, log: quiet }).result, 'error')
    assert.equal(publishToCache({ cacheRoot: box.cacheRoot, key: 'a'.repeat(24), schema: PROOF_BUNDLE_SCHEMA, source: box.top, writable: false, log: quiet }).result, 'refused')
    assert.ok(!existsSync(box.cacheRoot), 'a refused publish creates nothing')
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('a second publisher of the same key reports exists and leaves the first entry intact', () => {
  const box = sandbox()
  try {
    const first = ensure(box, 'a', { writable: true, build: fakeBuild([], 'first') })
    const second = ensure(box, 'b', { writable: true, build: () => assert.fail('hit') })
    assert.equal(second.provenance, 'cached')
    const again = publishToCache({ cacheRoot: box.cacheRoot, key: first.key, schema: PROOF_BUNDLE_SCHEMA, source: first.dir, writable: true, log: quiet })
    assert.equal(again.result, 'exists')
    assert.equal(readFileSync(path.join(box.cacheRoot, first.key, 'index.html'), 'utf8'), '<!doctype html>first')
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('publishing prunes the oldest bundles past the count and byte caps', () => {
  const box = sandbox()
  try {
    const keys = []
    const start = Date.now() - 3 * 60 * 60_000
    for (let index = 0; index < 15; index += 1) {
      const identity = `content:${String(index).padStart(64, '0')}`
      const built = ensure(box, `main-${index}`, { writable: true, build: fakeBuild([], `b${index}`), identity })
      keys.push(built.key)
      const when = new Date(start + index * 60_000)
      utimesSync(path.join(box.cacheRoot, built.key), when, when)
    }
    // Default cap is 12 entries; the three oldest are gone, newest kept.
    const remaining = readdirSync(box.cacheRoot).sort()
    assert.equal(remaining.length, 12)
    assert.deepEqual(remaining, keys.slice(3).sort())

    // A stale temp directory is reclaimed; a fresh one (a live publisher) is not.
    const stale = path.join(box.cacheRoot, `${'c'.repeat(24)}.tmp-1-deadbeef`)
    const live = path.join(box.cacheRoot, `${'d'.repeat(24)}.tmp-2-cafef00d`)
    mkdirSync(stale)
    mkdirSync(live)
    const old = new Date(Date.now() - 2 * 60 * 60_000)
    utimesSync(stale, old, old)
    // The byte cap: each fake bundle is 34 to 36 bytes, so 40 bytes keeps the newest plus the protected key.
    const removed = pruneCache({ cacheRoot: box.cacheRoot, schema: PROOF_BUNDLE_SCHEMA, protect: keys[3], keep: 12, maxBytes: 40 })
    const left = readdirSync(box.cacheRoot).sort()
    assert.ok(!left.includes(path.basename(stale)))
    assert.ok(left.includes(path.basename(live)))
    assert.ok(left.includes(keys[3]), 'the just-published key is never pruned')
    assert.ok(left.includes(keys[14]), 'the newest entry survives')
    assert.equal(left.filter((name) => /^[0-9a-f]{24}$/.test(name)).length, 2)
    assert.equal(removed.length, 10)
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('the preview server only reads its bundle directory', async () => {
  const box = sandbox()
  try {
    const built = ensure(box, 'serve', { writable: false, build: fakeBuild([]) })
    const before = tree(built.dir)
    const port = 20000 + Math.floor(Math.random() * 20000)
    const server = startPreviewServer({ distDir: built.dir, port, label: 'test' })
    await new Promise((resolve) => server.once('listening', resolve))
    try {
      for (const route of ['/', '/_next/static/chunks/main.js', '/app/deep/route', '/missing.js', '/%2e%2e/escape']) {
        await new Promise((resolve, reject) => get({ host: '127.0.0.1', port, path: route }, (response) => {
          response.resume()
          response.on('end', resolve)
        }).on('error', reject))
      }
    } finally {
      await new Promise((resolve) => server.close(resolve))
    }
    assert.deepEqual(tree(built.dir), before)
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})

test('restore accepts bundles with sibling file and directory sharing a prefix (e.g. sheets.html and sheets/l-000.html)', () => {
  const box = sandbox()
  try {
    const buildWithSiblingPrefix = () => ({ dir }) => {
      mkdirSync(path.join(dir, '_next/static/chunks'), { recursive: true })
      mkdirSync(path.join(dir, 'sheets'), { recursive: true })
      writeFileSync(path.join(dir, 'index.html'), '<!doctype html>ok')
      writeFileSync(path.join(dir, 'sheets.html'), '<!doctype html>sheets')
      writeFileSync(path.join(dir, 'sheets/l-000.html'), '<!doctype html>l-000')
      writeFileSync(path.join(dir, '_next/static/chunks/main.js'), 'console.log(1)\n')
    }
    const published = ensure(box, 'main', { writable: true, build: buildWithSiblingPrefix() })
    assert.equal(published.provenance, 'built')
    const restored = ensure(box, 'pr', { writable: false, build: () => assert.fail('must hit cache') })
    assert.equal(restored.provenance, 'cached')
    assert.equal(readFileSync(path.join(restored.dir, 'sheets.html'), 'utf8'), '<!doctype html>sheets')
    assert.equal(readFileSync(path.join(restored.dir, 'sheets/l-000.html'), 'utf8'), '<!doctype html>l-000')
  } finally {
    rmSync(box.top, { recursive: true, force: true })
  }
})
