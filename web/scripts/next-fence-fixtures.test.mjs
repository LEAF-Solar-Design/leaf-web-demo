import assert from 'node:assert/strict'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import {
  artifactDigest,
  fenceCacheKey,
  fenceCacheRoot,
  fenceLockPath,
  inputFiles,
  ready,
  receiptSignature,
  stageFiles,
  tryPublishToSharedCache,
  tryRestoreFromSharedCache,
  useSerialLock,
} from './next-fence-fixtures.mjs'
import { MARKER } from './proof-bundle-cache.mjs'

test('useSerialLock and fenceLockPath use per-variant locks on >=4 cores with kill switch', () => {
  assert.equal(useSerialLock({}, 4), false)
  assert.equal(useSerialLock({}, 8), false)
  assert.equal(useSerialLock({}, 3), true)
  assert.equal(useSerialLock({}, 2), true)
  assert.equal(useSerialLock({ LEAF_NEXT_FENCE_SERIAL: '1' }, 16), true)
  assert.equal(useSerialLock({ LEAF_NEXT_FENCE_SERIAL: '0' }, 2), false)

  assert.equal(fenceLockPath('/cache', 'enabled', {}, 4), path.join('/cache', 'build-enabled.lock'))
  assert.equal(fenceLockPath('/cache', 'disabled', {}, 4), path.join('/cache', 'build-disabled.lock'))
  assert.equal(fenceLockPath('/cache', 'enabled', {}, 2), path.join('/cache', 'build.lock'))
  assert.equal(fenceLockPath('/cache', 'disabled', { LEAF_NEXT_FENCE_SERIAL: '1' }, 16), path.join('/cache', 'build.lock'))
})

test('inputFiles skips test specs and excluded dirs while keeping build inputs', (t) => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'leaf-next-fence-inputs-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const write = (rel, body = 'export const x = 1\n') => {
    const full = path.join(root, rel)
    mkdirSync(path.dirname(full), { recursive: true })
    writeFileSync(full, body)
  }
  write('web/src/App.jsx')
  write('web/src/App.test.jsx')
  write('web/src/helper.spec.mjs')
  write('web/src/__tests__/ignored.js')
  write('web/src/__mocks__/ignored.js')
  write('web/src/.env.local', 'SECRET=1')
  write('vendor/assistant-contract/index.js')
  for (const required of [
    'web/package.json', 'web/package-lock.json', 'web/next.config.mjs',
    'web/scripts/next-build.mjs', 'web/scripts/ci-prebuilt.mjs',
    'web/scripts/next-runtime.mjs', 'web/scripts/bundle-assets.mjs',
    'web/scripts/proof-bundle-cache.mjs', 'web/scripts/next-fence-fixtures.mjs',
  ]) write(required, '{}')

  const files = inputFiles(root).map(file => file.replaceAll('\\', '/'))
  assert.ok(files.includes('web/src/App.jsx'))
  assert.ok(files.includes('vendor/assistant-contract/index.js'))
  assert.ok(!files.some(file => file.includes('.test.') || file.includes('.spec.')))
  assert.ok(!files.some(file => file.includes('__tests__') || file.includes('__mocks__')))
  assert.ok(!files.some(file => file.includes('.env')))
})

test('stageFiles preserves contents and source isolation when staged copy is deleted', (t) => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'leaf-next-fence-stage-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const src = path.join(root, 'src')
  const dst = path.join(root, 'dst')
  mkdirSync(path.join(src, 'a/b'), { recursive: true })
  writeFileSync(path.join(src, 'a/b/one.js'), 'console.log(1)\n')
  writeFileSync(path.join(src, 'a/b/two.js'), 'console.log(2)\n')

  stageFiles(['a/b/one.js', 'a/b/two.js'], src, dst)
  assert.equal(readFileSync(path.join(dst, 'a/b/one.js'), 'utf8'), 'console.log(1)\n')
  assert.equal(readFileSync(path.join(dst, 'a/b/two.js'), 'utf8'), 'console.log(2)\n')

  rmSync(dst, { recursive: true, force: true })
  assert.equal(readFileSync(path.join(src, 'a/b/one.js'), 'utf8'), 'console.log(1)\n')
})

test('receiptSignature changes only when receipt.json exists and changes', (t) => {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'leaf-next-fence-receipt-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  assert.equal(receiptSignature(dir), null)
  writeFileSync(path.join(dir, 'receipt.json'), '{"a":1}\n')
  const first = receiptSignature(dir)
  assert.ok(typeof first === 'string' && first.length > 0)
  writeFileSync(path.join(dir, 'receipt.json'), '{"a":1,"b":2}\n')
  const second = receiptSignature(dir)
  assert.notEqual(second, first)
})

test('shared fence cache publishes, restores without leaking marker, and rejects corruption', (t) => {
  const top = mkdtempSync(path.join(os.tmpdir(), 'leaf-next-fence-cache-'))
  t.after(() => rmSync(top, { recursive: true, force: true }))
  const cacheDir = path.join(top, 'ci-cache')
  mkdirSync(cacheDir, { recursive: true })

  assert.equal(fenceCacheRoot({}), null)
  assert.equal(fenceCacheRoot({ LEAF_CI_CACHE_DIR: cacheDir }), path.join(cacheDir, 'next-fences'))
  assert.equal(fenceCacheRoot({ LEAF_CI_CACHE_DIR: cacheDir, LEAF_DEP_CACHE_OFF: '1' }), null)
  assert.notEqual(fenceCacheKey('src-a', 'enabled'), fenceCacheKey('src-a', 'disabled'))
  assert.notEqual(fenceCacheKey('src-a', 'enabled'), fenceCacheKey('src-b', 'enabled'))

  const distDir = path.join(top, 'built', 'web', 'dist')
  mkdirSync(path.join(distDir, '_next/static/chunks'), { recursive: true })
  writeFileSync(path.join(distDir, 'index.html'), '<html></html>')
  writeFileSync(path.join(distDir, '_next/static/chunks/app.js'), 'console.log("ok")')
  const source = 'a'.repeat(64)
  const output = artifactDigest(distDir)

  // Read-only env cannot publish
  assert.equal(tryPublishToSharedCache(distDir, 'enabled', source, output, { LEAF_CI_CACHE_DIR: cacheDir }), false)
  // Writable env publishes cleanly
  const writeEnv = { LEAF_CI_CACHE_DIR: cacheDir, LEAF_CI_CACHE_WRITABLE: '1' }
  assert.equal(tryPublishToSharedCache(distDir, 'enabled', source, output, writeEnv), true)

  // Read-only restore succeeds, verifies digest, and leaves no marker file in web/dist
  const scratch = path.join(top, 'restored')
  assert.equal(tryRestoreFromSharedCache(scratch, 'enabled', source, { LEAF_CI_CACHE_DIR: cacheDir }), true)
  assert.equal(existsSync(path.join(scratch, 'web/dist', MARKER)), false)
  assert.equal(ready(scratch, source, 'enabled'), true)
  assert.equal(statSync(path.join(scratch, 'web/dist/index.html')).isFile(), true)

  // Tampering with a cached file causes fail-open refusal
  const key = fenceCacheKey(source, 'enabled')
  writeFileSync(path.join(cacheDir, 'next-fences', key, 'index.html'), '<html>tampered</html>')
  const scratchCorrupt = path.join(top, 'restored-corrupt')
  assert.equal(tryRestoreFromSharedCache(scratchCorrupt, 'enabled', source, { LEAF_CI_CACHE_DIR: cacheDir }), false)

  // Kill switch file disables cache
  writeFileSync(path.join(cacheDir, '.leaf-dep-cache-off-nf'), 'off')
  assert.equal(fenceCacheRoot({ LEAF_CI_CACHE_DIR: cacheDir }), null)
})
