// Persistent, content-addressed proof-bundle cache under $LEAF_CI_CACHE_DIR.
//
// Contract (fails open everywhere: a cache problem never fails a proof, it
// only costs a local `next build`):
// - Read-through works on read-only PR mounts and writable main mounts alike.
//   A hit is copied into web/.proof-bundles/<key> while every byte is hashed
//   against the entry's per-file SHA-256 manifest. Serving the local copy,
//   never the shared directory, means a concurrent prune on the host cannot
//   pull files out from under a live preview server, and a tampered entry is
//   refused before anything from it is served.
// - Only trusted writable jobs (LEAF_CI_CACHE_WRITABLE=1) publish, through a
//   temp directory plus one rename, so readers see a whole entry or none.
// - Read-only jobs make zero writes to the cache directory (no mtime touch).
// - The namespace is <cache>/proof-bundles/<24 hex>; scripts/ci/dep_cache.py
//   only reads names matching its own ENTRY_RE and never touches this one.
import { randomBytes, createHash } from 'node:crypto'
import {
  closeSync, existsSync, fstatSync, lstatSync, mkdirSync, openSync, readdirSync, readFileSync,
  readSync, renameSync, rmSync, statSync, utimesSync, writeFileSync, writeSync,
} from 'node:fs'
import path from 'node:path'

export const PROOF_CACHE_SUBDIR = 'proof-bundles'
export const MARKER = '.proof-bundle.json'
export const KEY_RE = /^[0-9a-f]{24}$/
// Each export is about 25 to 40 MB, so 12 entries stay near 0.5 GiB of the 8 GiB
// host cache, and still hold a few web/ revisions times the public-env variants.
export const PROOF_CACHE_KEEP = 12
export const PROOF_CACHE_MAX_BYTES = 768 * 1024 ** 2
// Bounds on one entry; anything larger is refused rather than copied.
export const MAX_ENTRY_FILES = 50_000
export const MAX_ENTRY_BYTES = 1024 ** 3
const MAX_MARKER_BYTES = 8 * 1024 ** 2
// Abandoned temp and trash directories older than this are reclaimed by a prune.
const STALE_TEMP_MS = 60 * 60_000
const COPY_BUFFER = 1024 ** 2
const SHA_RE = /^[0-9a-f]{64}$/

class Refused extends Error {}

// Cache location for this job, or null when the cache is off or absent.
export function proofCacheRoot(env = process.env) {
  const base = env.LEAF_CI_CACHE_DIR
  if (!base || env.LEAF_DEP_CACHE_OFF === '1') return null
  try {
    if (!statSync(base).isDirectory()) return null
    if (existsSync(path.join(base, '.leaf-dep-cache-off')) || existsSync(path.join(base, '.leaf-dep-cache-off-pb'))) return null
  } catch {
    return null
  }
  return path.join(base, PROOF_CACHE_SUBDIR)
}

export function proofCacheWritable(env = process.env) {
  return env.LEAF_CI_CACHE_WRITABLE === '1'
}

// Rejects anything a manifest could use to escape the bundle directory.
export function safeRel(rel) {
  if (typeof rel !== 'string' || !rel || rel.length > 1024 || rel.includes('\0') || rel.includes('\\')
      || rel.includes(':') || rel.startsWith('/') || rel === MARKER) return false
  return rel.split('/').every((part) => part && part !== '.' && part !== '..')
}

// Every regular file under dir except the marker, as sorted POSIX paths.
// Symlinks and special files are refused: an export never contains them.
function listFiles(dir) {
  const files = []
  let bytes = 0
  const visit = (directory, prefix) => {
    for (const entry of readdirSync(directory, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))) {
      const rel = prefix ? `${prefix}/${entry.name}` : entry.name
      const full = path.join(directory, entry.name)
      if (entry.isDirectory()) visit(full, rel)
      else if (entry.isFile()) {
        if (rel === MARKER) continue
        if (!safeRel(rel)) throw new Refused(`unsafe file name: ${rel}`)
        files.push(rel)
        bytes += lstatSync(full).size
        if (files.length > MAX_ENTRY_FILES || bytes > MAX_ENTRY_BYTES) throw new Refused('entry bound exceeded')
      } else throw new Refused(`non-regular entry: ${rel}`)
    }
  }
  visit(dir, '')
  return files.sort()
}

function hashFile(filename) {
  const hash = createHash('sha256')
  const buffer = Buffer.allocUnsafe(COPY_BUFFER)
  const fd = openSync(filename, 'r')
  let size = 0
  try {
    for (;;) {
      const read = readSync(fd, buffer, 0, buffer.length, null)
      if (read === 0) break
      size += read
      hash.update(buffer.subarray(0, read))
    }
  } finally {
    closeSync(fd)
  }
  return { sha256: hash.digest('hex'), size }
}

// The per-file manifest a marker carries: { rel: { sha256, size } }.
export function bundleFileManifest(dir) {
  const files = {}
  for (const rel of listFiles(dir)) files[rel] = hashFile(path.join(dir, ...rel.split('/')))
  return files
}

function readMarker(dir) {
  const filename = path.join(dir, MARKER)
  const info = lstatSync(filename)
  if (!info.isFile()) throw new Refused('marker is not a regular file')
  if (info.size > MAX_MARKER_BYTES) throw new Refused('marker too large')
  return JSON.parse(readFileSync(filename, 'utf8'))
}

// Throws Refused unless the marker is a well-formed manifest for this key.
export function validateMarker(marker, { schema, key }) {
  if (!marker || typeof marker !== 'object' || marker.schema !== schema || marker.key !== key) throw new Refused('marker identity')
  const files = marker.files
  if (!files || typeof files !== 'object' || Array.isArray(files)) throw new Refused('marker has no file manifest')
  const names = Object.keys(files)
  if (names.length > MAX_ENTRY_FILES) throw new Refused('manifest too large')
  let bytes = 0
  for (const rel of names) {
    const row = files[rel]
    if (!safeRel(rel) || !row || typeof row !== 'object' || !SHA_RE.test(row.sha256 ?? '')
        || !Number.isSafeInteger(row.size) || row.size < 0) throw new Refused(`manifest row: ${rel}`)
    bytes += row.size
  }
  if (bytes > MAX_ENTRY_BYTES) throw new Refused('manifest bytes exceeded')
  if (!files['index.html']) throw new Refused('manifest has no index.html')
  return { names: names.sort(), bytes }
}

// Copy one file, hashing every byte as it is read; the destination is created
// exclusively so a pre-planted path cannot redirect the write.
function copyVerified(source, destination, expected) {
  mkdirSync(path.dirname(destination), { recursive: true })
  const hash = createHash('sha256')
  const buffer = Buffer.allocUnsafe(COPY_BUFFER)
  const input = openSync(source, 'r')
  let output
  let size = 0
  try {
    if (!fstatSync(input).isFile()) throw new Refused(`non-regular payload: ${source}`)
    output = openSync(destination, 'wx', 0o644)
    for (;;) {
      const read = readSync(input, buffer, 0, buffer.length, null)
      if (read === 0) break
      size += read
      if (expected && size > expected.size) throw new Refused(`size mismatch: ${source}`)
      hash.update(buffer.subarray(0, read))
      let written = 0
      while (written < read) written += writeSync(output, buffer, written, read - written)
    }
  } finally {
    closeSync(input)
    if (output !== undefined) closeSync(output)
  }
  const digest = hash.digest('hex')
  if (expected && (size !== expected.size || digest !== expected.sha256)) throw new Refused(`checksum mismatch: ${source}`)
  return { sha256: digest, size }
}

function tempName(base, tag) {
  return `${base}.${tag}-${process.pid}-${randomBytes(4).toString('hex')}`
}

// Copy a verified entry into a fresh directory, then rename it into place.
// Returns { result: 'hit' | 'miss' | 'corrupt', reason? }. Never throws.
export function restoreFromCache({ cacheRoot, key, schema, destination, writable = false, log = console.log }) {
  if (!cacheRoot || !KEY_RE.test(key)) return { result: 'miss' }
  const entry = path.join(cacheRoot, key)
  let staging
  try {
    let info
    try { info = lstatSync(entry) } catch (error) { if (error.code === 'ENOENT') return { result: 'miss' }; throw error }
    if (!info.isDirectory()) throw new Refused('entry is not a directory')
    const marker = readMarker(entry)
    const { names } = validateMarker(marker, { schema, key })
    const present = listFiles(entry)
    if (present.length !== names.length || present.some((rel, index) => rel !== names[index])) {
      throw new Refused('entry files differ from its manifest')
    }
    staging = tempName(destination, 'restore')
    mkdirSync(staging)
    for (const rel of names) {
      const parts = rel.split('/')
      copyVerified(path.join(entry, ...parts), path.join(staging, ...parts), marker.files[rel])
    }
    writeFileSync(path.join(staging, MARKER), JSON.stringify(marker, null, 2) + '\n', { flag: 'wx' })
    rmSync(destination, { recursive: true, force: true })
    renameSync(staging, destination)
    staging = undefined
    if (writable) {
      // LRU signal for the prune; read-only jobs never write to the cache.
      try { const now = new Date(); utimesSync(entry, now, now) } catch { /* fail open */ }
    }
    return { result: 'hit' }
  } catch (error) {
    const reason = error instanceof Refused ? error.message : `${error.code || 'error'}: ${error.message}`
    log(`proof-preview: cache entry ${key} refused (${reason}); building locally`)
    if (writable) {
      // A trusted job moves the bad entry aside so its own publish replaces it;
      // read-only jobs leave it for the next trusted job.
      try {
        const trash = tempName(entry, 'trash')
        renameSync(entry, trash)
        rmSync(trash, { recursive: true, force: true })
      } catch { /* fail open */ }
    }
    return { result: 'corrupt', reason }
  } finally {
    if (staging) rmSync(staging, { recursive: true, force: true })
  }
}

// Publish a locally built, marker-stamped bundle. Returns
// { result: 'published' | 'exists' | 'lost' | 'refused' | 'error' }. Never throws.
export function publishToCache({ cacheRoot, key, schema, source, writable, log = console.log, keep, maxBytes }) {
  if (!cacheRoot || !writable) return { result: 'refused' }
  let staging
  try {
    const marker = readMarker(source)
    const { names } = validateMarker(marker, { schema, key })
    mkdirSync(cacheRoot, { recursive: true })
    const entry = path.join(cacheRoot, key)
    if (existsSync(entry)) {
      try { const now = new Date(); utimesSync(entry, now, now) } catch { /* fail open */ }
      return { result: 'exists' }
    }
    staging = tempName(entry, 'tmp')
    mkdirSync(staging)
    for (const rel of names) {
      const parts = rel.split('/')
      copyVerified(path.join(source, ...parts), path.join(staging, ...parts), marker.files[rel])
    }
    writeFileSync(path.join(staging, MARKER), JSON.stringify(marker, null, 2) + '\n', { flag: 'wx' })
    try {
      renameSync(staging, entry)
    } catch (error) {
      if (error.code !== 'EEXIST' && error.code !== 'ENOTEMPTY' && error.code !== 'EPERM') throw error
      return { result: 'lost' }
    }
    staging = undefined
    const pruned = pruneCache({ cacheRoot, schema, protect: key, keep, maxBytes })
    if (pruned.length) log(`proof-preview: pruned ${pruned.length} old cache entr${pruned.length === 1 ? 'y' : 'ies'}`)
    return { result: 'published' }
  } catch (error) {
    log(`proof-preview: cache publish for ${key} failed (${error.message}); continuing`)
    return { result: 'error', reason: error.message }
  } finally {
    if (staging) {
      try { rmSync(staging, { recursive: true, force: true }) } catch { /* fail open */ }
    }
  }
}

function entryBytes(dir, schema, key) {
  try {
    const marker = readMarker(dir)
    return validateMarker(marker, { schema, key }).bytes
  } catch {
    return null
  }
}

// Keep the newest entries by mtime within both the count and byte budgets.
// Removal renames first, so no reader can ever see a half-deleted entry as
// whole. Returns the removed keys. Never throws.
export function pruneCache({ cacheRoot, schema, protect, keep = PROOF_CACHE_KEEP, maxBytes = PROOF_CACHE_MAX_BYTES, now = Date.now() }) {
  const removed = []
  let names
  try { names = readdirSync(cacheRoot) } catch { return removed }
  const entries = []
  for (const name of names) {
    const full = path.join(cacheRoot, name)
    let info
    try { info = lstatSync(full) } catch { continue }
    if (KEY_RE.test(name) && info.isDirectory()) {
      entries.push({ name, full, mtime: info.mtimeMs, bytes: entryBytes(full, schema, name) })
    } else if (/^[0-9a-f]{24}\.(?:tmp|trash)-\d+-[0-9a-f]{8}$/.test(name) && now - info.mtimeMs > STALE_TEMP_MS) {
      try { rmSync(full, { recursive: true, force: true }) } catch { /* fail open */ }
    }
  }
  entries.sort((a, b) => b.mtime - a.mtime || (a.name < b.name ? -1 : 1))
  let kept = 0
  let bytes = 0
  for (const entry of entries) {
    const fits = entry.bytes !== null && kept < keep && bytes + entry.bytes <= maxBytes
    if (entry.name === protect || fits) {
      kept += 1
      bytes += entry.bytes ?? 0
      continue
    }
    try {
      const trash = tempName(entry.full, 'trash')
      renameSync(entry.full, trash)
      rmSync(trash, { recursive: true, force: true })
      removed.push(entry.name)
    } catch { /* fail open */ }
  }
  return removed
}
