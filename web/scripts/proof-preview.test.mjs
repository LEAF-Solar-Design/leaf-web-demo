import assert from 'node:assert/strict'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, utimesSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import {
  DEV_SERVER_SUITES, ensureProofBundle, previewEnabled, proofBundleEnv, proofBundleKey, proofWebServer, withBuildLock,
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
