// Two real Next exports shared by the bundle fences. Each build has its own
// source copy, .next and dist, so it cannot race the ordinary application build.
import { createHash } from 'node:crypto'
import { spawn, spawnSync } from 'node:child_process'
import {
  copyFileSync, existsSync, linkSync, mkdirSync, readFileSync, readdirSync,
  realpathSync, renameSync, rmSync, statSync, symlinkSync, writeFileSync,
} from 'node:fs'
import { cpus, tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { PUBLIC_ENV_KEYS } from './next-runtime.mjs'
import { MARKER, bundleFileManifest, proofCacheWritable, publishToCache, restoreFromCache } from './proof-bundle-cache.mjs'

const WEB = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const REPO = path.dirname(WEB)
const BUILD_TIMEOUT = 300_000
export const NEXT_FENCE_TIMEOUT = 660_000
export const FENCE_CACHE_SCHEMA = 'leaf.next-fence.v1'
export const FENCE_CACHE_SUBDIR = 'next-fences'
const EXCLUDED_DIRS = new Set(['node_modules', '.git', '.next', 'dist', 'out', 'target', '__tests__', '__mocks__', '__snapshots__'])
const TEST_FILE = /\.(?:test|spec)\.[cm]?[jt]sx?$/
const HARDLINK_FALLBACK_CODES = new Set(['EXDEV', 'EPERM', 'ENOTSUP', 'EACCES', 'EMLINK'])
const pending = new Map()
const hash = bytes => createHash('sha256').update(bytes).digest('hex')
const pause = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds))

export function useSerialLock(env = process.env, cpuCount = cpus().length) {
  if (env.LEAF_NEXT_FENCE_SERIAL === '1') return true
  if (env.LEAF_NEXT_FENCE_SERIAL === '0') return false
  return cpuCount < 4
}

export function fenceLockPath(cache, variant, env = process.env, cpuCount = cpus().length) {
  return path.join(cache, useSerialLock(env, cpuCount) ? 'build.lock' : `build-${variant}.lock`)
}

export function fenceCacheRoot(env = process.env) {
  const base = env.LEAF_CI_CACHE_DIR
  if (!base || env.LEAF_DEP_CACHE_OFF === '1') return null
  try {
    if (!statSync(base).isDirectory()) return null
    if (existsSync(path.join(base, '.leaf-dep-cache-off')) || existsSync(path.join(base, '.leaf-dep-cache-off-nf'))) return null
  } catch {
    return null
  }
  return path.join(base, FENCE_CACHE_SUBDIR)
}

export function fenceCacheKey(source, variant, runtime = { platform: process.platform, arch: process.arch }) {
  return hash(JSON.stringify({
    schema: FENCE_CACHE_SCHEMA, source, variant, platform: runtime.platform, arch: runtime.arch,
  })).slice(0, 24)
}

export function receiptSignature(directory) {
  try {
    const info = statSync(path.join(directory, 'receipt.json'))
    return info.isFile() ? `${info.mtimeMs}:${info.size}` : null
  } catch {
    return null
  }
}

export function stageFiles(files, sourceRoot, destRoot) {
  const createdDirs = new Set()
  let canHardlink = true
  for (const relative of files) {
    const destination = path.join(destRoot, relative)
    const dir = path.dirname(destination)
    if (!createdDirs.has(dir)) {
      mkdirSync(dir, { recursive: true })
      createdDirs.add(dir)
    }
    const sourcePath = path.join(sourceRoot, relative)
    if (canHardlink) {
      try {
        linkSync(sourcePath, destination)
        continue
      } catch (error) {
        if (HARDLINK_FALLBACK_CODES.has(error.code)) canHardlink = false
        else throw error
      }
    }
    copyFileSync(sourcePath, destination)
  }
}

export function inputFiles(repoRoot = REPO) {
  const files = []
  function walk(relative) {
    const filename = path.join(repoRoot, relative)
    if (!existsSync(filename)) return
    for (const entry of readdirSync(filename, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
      if (EXCLUDED_DIRS.has(entry.name) || entry.name.startsWith('.env')) continue
      const child = path.join(relative, entry.name)
      if (entry.isSymbolicLink()) throw new Error(`Fixture source must be a regular file: ${child}`)
      if (entry.isDirectory()) walk(child)
      else if (entry.isFile() && !TEST_FILE.test(entry.name)) files.push(child)
    }
  }
  for (const directory of ['web/src', 'web/public', 'web/webpack', 'web/vite-plugins', 'vendor/assistant-contract', 'vendor/assistant-react', 'vendor/acadrust-worker']) walk(directory)
  for (const filename of ['web/package.json', 'web/package-lock.json', 'web/next.config.mjs', 'web/scripts/next-build.mjs', 'web/scripts/ci-prebuilt.mjs', 'web/scripts/next-runtime.mjs', 'web/scripts/bundle-assets.mjs', 'web/scripts/proof-bundle-cache.mjs', 'web/scripts/next-fence-fixtures.mjs']) {
    if (!existsSync(path.join(repoRoot, filename))) throw new Error(`Missing Next fixture input: ${filename}`)
    files.push(filename)
  }
  return files.sort()
}

function sourceFingerprint(files) {
  const digest = createHash('sha256').update(process.version)
  for (const filename of files) digest.update(filename).update('\0').update(readFileSync(path.join(REPO, filename)))
  // The installed compiler is part of the cache identity, not only its lockfile.
  for (const name of ['next', 'react', 'react-dom']) digest.update(readFileSync(path.join(WEB, 'node_modules', name, 'package.json')))
  return digest.digest('hex')
}

export function artifactDigest(directory) {
  const digest = createHash('sha256')
  function walk(folder) {
    for (const entry of readdirSync(folder, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
      const filename = path.join(folder, entry.name)
      if (entry.isSymbolicLink()) throw new Error('Fixture output contains a symbolic link')
      if (entry.isDirectory()) walk(filename)
      else if (entry.isFile()) digest.update(path.relative(directory, filename)).update('\0').update(readFileSync(filename))
    }
  }
  walk(directory)
  return digest.digest('hex')
}

export function ready(directory, source, variant) {
  try {
    const receipt = JSON.parse(readFileSync(path.join(directory, 'receipt.json'), 'utf8'))
    return receipt.source === source && receipt.variant === variant &&
      existsSync(path.join(directory, 'web/dist/_next/static')) &&
      receipt.output === artifactDigest(path.join(directory, 'web/dist'))
  } catch { return false }
}

function relativeFiles(root) {
  const files = []
  function walk(folder) {
    for (const entry of readdirSync(folder, { withFileTypes: true })) {
      const full = path.join(folder, entry.name)
      if (entry.isSymbolicLink()) throw new Error('Fixture output contains a symbolic link')
      if (entry.isDirectory()) walk(full)
      else if (entry.isFile()) files.push(path.relative(root, full))
    }
  }
  walk(root)
  return files
}

export function tryRestoreFromSharedCache(scratch, variant, source, env = process.env) {
  const cacheRoot = fenceCacheRoot(env)
  if (!cacheRoot) return false
  const key = fenceCacheKey(source, variant)
  const distDir = path.join(scratch, 'web/dist')
  try {
    mkdirSync(path.dirname(distDir), { recursive: true })
    const restored = restoreFromCache({
      cacheRoot, key, schema: FENCE_CACHE_SCHEMA, destination: distDir,
      writable: proofCacheWritable(env), log: () => {},
    })
    if (restored.result !== 'hit') return false
    const markerPath = path.join(distDir, MARKER)
    const marker = JSON.parse(readFileSync(markerPath, 'utf8'))
    rmSync(markerPath, { force: true })
    if (marker.source !== source || marker.variant !== variant || typeof marker.output !== 'string') return false
    if (!existsSync(path.join(distDir, '_next/static'))) return false
    const output = artifactDigest(distDir)
    if (output !== marker.output) return false
    writeFileSync(path.join(scratch, 'receipt.json'), JSON.stringify({ source, variant, output }) + '\n')
    return true
  } catch {
    return false
  }
}

export function tryPublishToSharedCache(distDir, variant, source, output, env = process.env) {
  const cacheRoot = fenceCacheRoot(env)
  if (!cacheRoot || !proofCacheWritable(env)) return false
  const key = fenceCacheKey(source, variant)
  const stage = `${distDir}.publish-${process.pid}-${Date.now()}`
  try {
    stageFiles(relativeFiles(distDir), distDir, stage)
    const marker = {
      schema: FENCE_CACHE_SCHEMA, key, source, variant, output,
      files: bundleFileManifest(distDir),
    }
    writeFileSync(path.join(stage, MARKER), JSON.stringify(marker, null, 2) + '\n')
    const published = publishToCache({
      cacheRoot, key, schema: FENCE_CACHE_SCHEMA, source: stage, writable: true,
      keep: 8, maxBytes: 512 * 1024 ** 2, log: () => {},
    })
    return published.result === 'published' || published.result === 'exists'
  } catch {
    return false
  } finally {
    rmSync(stage, { recursive: true, force: true })
  }
}

async function build(directory, files, variant, source) {
  stageFiles(files, REPO, directory)
  const web = path.join(directory, 'web')
  symlinkSync(realpathSync(path.join(WEB, 'node_modules')), path.join(web, 'node_modules'), process.platform === 'win32' ? 'junction' : 'dir')
  const env = { ...process.env }
  for (const key of PUBLIC_ENV_KEYS) delete env[key]
  delete env.LEAF_CAD_ENGINE_PKG_DIR
  delete env.LEAF_WEB_PREBUILT_RECEIPT
  Object.assign(env, {
    NODE_ENV: 'production', NEXT_TELEMETRY_DISABLED: '1', LEAF_ELEMENT_REF_STAMP: '1',
    LEAF_SOURCE_SHA: source, VITE_MOCK: '0', VITE_API_BASE: 'http://leaf-proof.invalid',
    VITE_TENANT_ID: 'next-bundle-fence', VITE_CAD_EDIT: variant === 'enabled' ? '1' : '0',
    VITE_LIFECYCLE_UI: variant === 'enabled' ? '1' : '0', VITE_IOS_SURFACE: variant === 'enabled' ? '1' : '0',
    VITE_SOLAR_FLOW_RAIL: variant === 'enabled' ? '1' : '0', VITE_SOLAR_SETTINGS_FORM: variant === 'enabled' ? '1' : '0',
  })
  await new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ['scripts/next-build.mjs'], { cwd: web, env, detached: process.platform !== 'win32', stdio: ['ignore', 'pipe', 'pipe'] })
    let tail = ''
    const collect = bytes => { tail = (tail + bytes.toString()).slice(-20_000) }
    child.stdout.on('data', collect)
    child.stderr.on('data', collect)
    const timer = setTimeout(() => {
      if (process.platform === 'win32') spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore', timeout: 5000 })
      else { try { process.kill(-child.pid, 'SIGKILL') } catch { /* already exited */ } }
    }, BUILD_TIMEOUT)
    child.on('error', error => { clearTimeout(timer); reject(error) })
    child.on('close', (code, signal) => {
      clearTimeout(timer)
      writeFileSync(path.join(directory, 'build.log'), tail)
      if (code !== 0) reject(new Error(`Next ${variant} fixture failed (${signal || code}); ${path.join(directory, 'build.log')}\n${tail}`))
      else resolve()
    })
  })
  if (sourceFingerprint(inputFiles()) !== source) throw new Error('Source changed while producing the Next fixture; rerun against the settled source')
  const output = artifactDigest(path.join(web, 'dist'))
  writeFileSync(path.join(directory, 'receipt.json'), JSON.stringify({ source, variant, output }) + '\n')
  return output
}

export function nextFenceDirectory(variant = 'enabled') {
  if (!['enabled', 'disabled'].includes(variant)) throw new Error(`Unknown Next fixture: ${variant}`)
  if (pending.has(variant)) return pending.get(variant)
  const result = (async () => {
    const files = inputFiles()
    const source = sourceFingerprint(files)
    const cache = path.join(tmpdir(), 'leaf-next-fences', hash(REPO).slice(0, 16), source)
    const directory = path.join(cache, variant)
    // Per-variant locks allow enabled/disabled builds to overlap on >=4-core hosts;
    // LEAF_NEXT_FENCE_SERIAL=1 (or <4 cores) restores the single shared lock.
    const lock = fenceLockPath(cache, variant)
    mkdirSync(cache, { recursive: true })
    const deadline = Date.now() + NEXT_FENCE_TIMEOUT - 10_000
    if (ready(directory, source, variant)) return path.join(directory, 'web/dist')
    let lastFailedReceipt = receiptSignature(directory)
    for (;;) {
      const currentReceipt = receiptSignature(directory)
      if (currentReceipt !== null && currentReceipt !== lastFailedReceipt) {
        if (ready(directory, source, variant)) break
        lastFailedReceipt = currentReceipt
      }
      let acquired = false
      try { mkdirSync(lock); acquired = true } catch (error) { if (error.code !== 'EEXIST') throw error }
      if (!acquired) {
        if (Date.now() >= deadline) throw new Error(`Next fixture producer is still busy: ${lock}`)
        await pause(250)
        continue
      }
      const scratch = path.join(cache, `${variant}-${process.pid}-${Date.now()}`)
      try {
        if (ready(directory, source, variant)) break
        let restored = tryRestoreFromSharedCache(scratch, variant, source)
        if (!restored) {
          rmSync(scratch, { recursive: true, force: true })
          const output = await build(scratch, files, variant, source)
          tryPublishToSharedCache(path.join(scratch, 'web/dist'), variant, source, output)
        }
        // Only this source-scoped fixture directory is replaced. The app's
        // checkout and its canonical output never enter this path.
        rmSync(directory, { recursive: true, force: true })
        renameSync(scratch, directory)
        if (ready(directory, source, variant)) break
        lastFailedReceipt = receiptSignature(directory)
      } catch (error) {
        if (existsSync(path.join(scratch, 'build.log'))) copyFileSync(path.join(scratch, 'build.log'), path.join(cache, `${variant}-failed.log`))
        throw error
      } finally {
        rmSync(scratch, { recursive: true, force: true })
        rmSync(lock, { recursive: true, force: true })
      }
    }
    return path.join(directory, 'web/dist')
  })()
  pending.set(variant, result)
  return result
}
