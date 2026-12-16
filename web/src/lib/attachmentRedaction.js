// Source-side secret scanning and redaction for composer text attachments and
// pasted text (PRV-07).
//
// Reuses `SECRET_PATTERNS`, `AWS_PAIR_WINDOW`, `maskForNotice`, and
// `MASK_BULLETS` from `./secretPatterns.js` and extends them with full PEM
// private key blocks, Bearer tokens, AWS STS key IDs, and common cloud/payment
// API key prefixes.
//
// Invariants:
//   1. Pure and React-free: runs in Node, Vitest, and the browser identically.
//   2. Linear time: every quantifier is explicitly bounded, and inputs larger
//      than `MAX_REDACTION_SCAN_BYTES` are refused rather than partially scanned.
//   3. Redact every hit: `MAX_REDACTION_FINDINGS` caps only how many findings
//      and diff sections are reported in the notice, never how many hits are
//      redacted from the output text.
//   4. Fail closed: any oversize input or scan error blocks the paste/attachment
//      and never returns raw or partially redacted text.
//   5. No raw secret in diff output: every diff entry masks the removed token
//      via `maskForNotice` (shape prefix + fixed bullets) or bullets alone.
//   6. Idempotent replacement: `[REDACTED]` is 10 chars (< 16), so it never
//      re-triggers the generic `key=...` rule in `secretPatterns.js`.

import { AWS_PAIR_WINDOW, MASK_BULLETS, SECRET_PATTERNS, maskForNotice } from './secretPatterns.js'

export const REDACTION_TOKEN = '[REDACTED]'
export const MAX_REDACTION_FINDINGS = 32
export const MAX_REDACTION_SCAN_BYTES = 1024 * 1024
export const MAX_PASTED_TEXT_FILES = 10
export const REDACTION_TOO_LARGE_MESSAGE = 'Pasted text is too large to scan safely (1 MB max), so it was not pasted.'
export const REDACTION_SCAN_ERROR_MESSAGE = 'Could not scan pasted text for secrets, so it was not pasted.'
export const ATTACHMENT_TOO_LARGE_MESSAGE = 'Text attachment is too large to scan safely (1 MB max), so it was blocked.'
export const ATTACHMENT_SCAN_ERROR_MESSAGE = 'Could not scan text attachment for secrets, so it was blocked.'

const BULLETS = '\u2022'.repeat(MASK_BULLETS)
const BOUNDARY = '(^|[^A-Za-z0-9_-])'

// Additional patterns covering PRV-07 shapes not captured as full spans by
// `secretPatterns.js` alone (multi-line private key blocks, opaque Bearer
// tokens, AWS temporary ASIA keys, and Google/Stripe API keys).
const EXTRA_PATTERNS = Object.freeze([
  Object.freeze({
    id: 'private_key_block',
    label: 'private key block',
    shapePrefix: true,
    priority: 100,
    group: 1,
    regex: /(-----BEGIN(?: [A-Z0-9]{1,20}){0,3} PRIVATE KEY-----[\s\S]{0,16384}?-----END(?: [A-Z0-9]{1,20}){0,3} PRIVATE KEY-----)/gd,
  }),
  Object.freeze({
    id: 'bearer_token',
    label: 'bearer token',
    shapePrefix: false,
    priority: 70,
    group: 2,
    regex: new RegExp(`${BOUNDARY}Bearer[ \\t]{1,8}([A-Za-z0-9._~+/=-]{16,2048})`, 'gid'),
  }),
  Object.freeze({
    id: 'aws_sts_key',
    label: 'AWS access key ID',
    shapePrefix: true,
    priority: 85,
    group: 2,
    regex: new RegExp(`${BOUNDARY}(ASIA[A-Z0-9]{16})(?![A-Z0-9])`, 'gd'),
  }),
  Object.freeze({
    id: 'google_api_key',
    label: 'Google API key',
    shapePrefix: true,
    priority: 85,
    group: 2,
    regex: new RegExp(`${BOUNDARY}(AIza[0-9A-Za-z_-]{35})(?![0-9A-Za-z_-])`, 'gd'),
  }),
  Object.freeze({
    id: 'stripe_live_key',
    label: 'Stripe API key',
    shapePrefix: true,
    priority: 85,
    group: 2,
    regex: new RegExp(`${BOUNDARY}((?:sk|rk)_live_[A-Za-z0-9]{16,256})(?![A-Za-z0-9])`, 'gd'),
  }),
])

const PATTERN_PRIORITY = Object.freeze({
  private_key_block: 100,
  anthropic: 90,
  openai: 90,
  github: 90,
  aws_access_key: 90,
  aws_sts_key: 85,
  google_api_key: 85,
  stripe_live_key: 85,
  aws_secret_key: 85,
  slack: 85,
  jwt: 80,
  private_key: 75,
  bearer_token: 70,
  generic: 30,
})

const TEXT_EXTENSIONS = new Set([
  'txt', 'md', 'markdown', 'json', 'csv', 'tsv', 'log', 'env',
  'yaml', 'yml', 'xml', 'ini', 'cfg', 'conf', 'toml', 'properties',
  'js', 'jsx', 'mjs', 'cjs', 'ts', 'tsx', 'py', 'rb', 'go', 'rs',
  'sh', 'bash', 'ps1', 'sql', 'html', 'htm', 'css', 'svg', 'lisp', 'lsp',
])

const TEXT_MIME_PREFIXES = ['text/']
const TEXT_MIME_EXACT = new Set([
  'application/json',
  'application/xml',
  'application/x-yaml',
  'application/yaml',
  'application/javascript',
  'application/x-javascript',
  'application/typescript',
  'application/x-sh',
  'application/x-env',
])

function makeBlockedResult(error) {
  return {
    redactedText: '',
    removedCount: 0,
    changed: false,
    findings: [],
    findingsTruncated: false,
    diff: [],
    diffTruncated: false,
    blocked: true,
    error,
  }
}

function makeEmptyResult(text = '') {
  return {
    redactedText: text,
    removedCount: 0,
    changed: false,
    findings: [],
    findingsTruncated: false,
    diff: [],
    diffTruncated: false,
    blocked: false,
    error: null,
  }
}

function groupSpan(match, group) {
  const at = match.indices && match.indices[group]
  if (Array.isArray(at) && Number.isInteger(at[0]) && Number.isInteger(at[1]) && at[0] >= 0 && at[1] >= at[0]) {
    return { index: at[0], length: at[1] - at[0] }
  }
  const value = match[group] || ''
  const idx = match[0].indexOf(value)
  return { index: match.index + (idx >= 0 ? idx : 0), length: value.length }
}

function collectAnchorIndexes(text, pattern) {
  const out = []
  if (!pattern || !pattern.regex) return out
  const re = pattern.regex
  re.lastIndex = 0
  try {
    let m
    while ((m = re.exec(text)) !== null) {
      const { index } = groupSpan(m, pattern.group)
      out.push(index)
      if (m[0].length === 0) re.lastIndex += 1
    }
  } finally {
    re.lastIndex = 0
  }
  return out
}

function nearAnySorted(index, anchors, windowSize) {
  if (!anchors.length) return false
  let lo = 0
  let hi = anchors.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    const diff = anchors[mid] - index
    if (Math.abs(diff) <= windowSize) return true
    if (diff < 0) lo = mid + 1
    else hi = mid - 1
  }
  return false
}

function scanPatternList(text, patterns, fromBase) {
  const hits = []
  const anchorCache = new Map()
  for (const pattern of patterns) {
    const re = pattern.regex
    re.lastIndex = 0
    try {
      let m
      while ((m = re.exec(text)) !== null) {
        const captured = m[pattern.group]
        const empty = m[0].length === 0
        if (typeof captured !== 'string' || captured.length === 0) {
          if (empty) re.lastIndex += 1
          continue
        }
        const { index, length } = groupSpan(m, pattern.group)
        if (!Number.isInteger(index) || !Number.isInteger(length) || index < 0 || length <= 0 || index + length > text.length) {
          throw new Error('Invalid secret match span.')
        }
        if (pattern.requiresNear) {
          let anchors = anchorCache.get(pattern.requiresNear)
          if (!anchors) {
            const anchorPattern = SECRET_PATTERNS.find((p) => p.id === pattern.requiresNear)
            anchors = collectAnchorIndexes(text, anchorPattern)
            anchorCache.set(pattern.requiresNear, anchors)
          }
          if (!nearAnySorted(index, anchors, AWS_PAIR_WINDOW)) {
            if (empty) re.lastIndex += 1
            continue
          }
        }
        hits.push({
          id: pattern.id,
          label: pattern.label,
          index,
          length,
          shapePrefix: pattern.shapePrefix,
          fromBase,
        })
        if (empty) re.lastIndex += 1
      }
    } finally {
      re.lastIndex = 0
    }
  }
  return hits
}

function mergeOverlappingHits(rawHits) {
  if (rawHits.length <= 1) return rawHits
  const sorted = [...rawHits].sort((a, b) => {
    if (a.index !== b.index) return a.index - b.index
    if (a.length !== b.length) return b.length - a.length
    return (PATTERN_PRIORITY[b.id] || 0) - (PATTERN_PRIORITY[a.id] || 0)
  })
  const merged = []
  for (const hit of sorted) {
    const prev = merged[merged.length - 1]
    if (!prev) {
      merged.push(hit)
      continue
    }
    const prevEnd = prev.index + prev.length
    const hitEnd = hit.index + hit.length
    if (hit.index < prevEnd) {
      // Overlapping spans: keep the union span and the higher-priority label.
      const prevRank = PATTERN_PRIORITY[prev.id] || 0
      const hitRank = PATTERN_PRIORITY[hit.id] || 0
      const winner = hitRank > prevRank ? hit : prev
      merged[merged.length - 1] = {
        ...winner,
        index: Math.min(prev.index, hit.index),
        length: Math.max(prevEnd, hitEnd) - Math.min(prev.index, hit.index),
      }
    } else {
      merged.push(hit)
    }
  }
  return merged
}

function maskHit(text, hit) {
  if (hit.fromBase) return maskForNotice(text, hit)
  if (hit.id === 'private_key_block') {
    const lineCount = text.slice(hit.index, hit.index + hit.length).split(/\r?\n/).length
    return `----${BULLETS} (${lineCount} lines)`
  }
  if (hit.shapePrefix === true) {
    const prefix = text.slice(hit.index, Math.min(text.length, hit.index + 4))
    return `${prefix}${BULLETS}`
  }
  return BULLETS
}

function buildLineStarts(text) {
  const starts = [0]
  for (let i = 0; i < text.length; i += 1) {
    if (text[i] === '\n') starts.push(i + 1)
  }
  return starts
}

function lineNumberAt(lineStarts, offset) {
  let lo = 0
  let hi = lineStarts.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (lineStarts[mid] <= offset) lo = mid + 1
    else hi = mid - 1
  }
  return Math.max(1, hi + 1)
}

function lineRange(text, lineStarts, lineNum) {
  const start = lineStarts[lineNum - 1] ?? 0
  const next = lineStarts[lineNum]
  let end = next !== undefined ? next - 1 : text.length
  if (end > start && text[end - 1] === '\r') end -= 1
  return { start, end }
}

function applyReplacements(text, hits, replacementForHit) {
  let out = ''
  let cursor = 0
  for (const hit of hits) {
    out += text.slice(cursor, hit.index)
    out += replacementForHit(hit)
    cursor = hit.index + hit.length
  }
  out += text.slice(cursor)
  return out
}

function buildDiff(text, hits, maxHunks = MAX_REDACTION_FINDINGS) {
  if (!hits.length) return { diff: [], truncated: false }
  const lineStarts = buildLineStarts(text)
  const ranges = []
  for (const hit of hits) {
    const startLine = lineNumberAt(lineStarts, hit.index)
    const endLine = lineNumberAt(lineStarts, Math.max(hit.index, hit.index + hit.length - 1))
    const prev = ranges[ranges.length - 1]
    if (prev && startLine <= prev.endLine) {
      prev.endLine = Math.max(prev.endLine, endLine)
      prev.hits.push(hit)
      if (!prev.labels.includes(hit.label)) prev.labels.push(hit.label)
    } else {
      ranges.push({ startLine, endLine, hits: [hit], labels: [hit.label] })
    }
  }
  const visibleRanges = ranges.slice(0, maxHunks)
  const diff = visibleRanges.map((entry) => {
    const first = lineRange(text, lineStarts, entry.startLine)
    const last = lineRange(text, lineStarts, entry.endLine)
    const slice = text.slice(first.start, last.end)
    const localHits = entry.hits.map((h) => ({ ...h, index: h.index - first.start }))
    const beforeMasked = applyReplacements(slice, localHits, (h) => maskHit(slice, h))
    const after = applyReplacements(slice, localHits, () => REDACTION_TOKEN)
    return {
      lineNumber: entry.startLine,
      endLineNumber: entry.endLine,
      labels: entry.labels,
      beforeMasked,
      after,
    }
  })
  return { diff, truncated: ranges.length > maxHunks }
}

/**
 * Scan `text` for secret-shaped values and return redacted text plus a safe
 * diff whose original side never contains raw secret characters.
 * Fails closed: oversize input or any scan error returns `blocked: true` with
 * an empty `redactedText` and a plain error message.
 */
export function redactTextAtSource(text) {
  if (text == null || text === '') {
    return makeEmptyResult('')
  }
  if (typeof text !== 'string') {
    return makeBlockedResult(REDACTION_SCAN_ERROR_MESSAGE)
  }
  if (text.length > MAX_REDACTION_SCAN_BYTES || byteLength(text) > MAX_REDACTION_SCAN_BYTES) {
    return makeBlockedResult(REDACTION_TOO_LARGE_MESSAGE)
  }
  try {
    const baseHits = scanPatternList(text, SECRET_PATTERNS, true)
    const extraHits = scanPatternList(text, EXTRA_PATTERNS, false)
    const hits = mergeOverlappingHits([...baseHits, ...extraHits])
    if (!hits.length) {
      return makeEmptyResult(text)
    }
    const redactedText = applyReplacements(text, hits, () => REDACTION_TOKEN)
    const findings = hits.slice(0, MAX_REDACTION_FINDINGS).map((hit) => ({
      id: hit.id,
      label: hit.label,
      masked: maskHit(text, hit),
    }))
    const { diff, truncated: diffTruncated } = buildDiff(text, hits, MAX_REDACTION_FINDINGS)
    return {
      redactedText,
      removedCount: hits.length,
      changed: redactedText !== text,
      findings,
      findingsTruncated: hits.length > MAX_REDACTION_FINDINGS,
      diff,
      diffTruncated,
      blocked: false,
      error: null,
    }
  } catch {
    return makeBlockedResult(REDACTION_SCAN_ERROR_MESSAGE)
  }
}

export function formatRedactionCount(count) {
  const n = Number(count) || 0
  if (n <= 0) return ''
  return n === 1 ? '1 possible key removed' : `${n} possible keys removed`
}

export function fileExtension(name) {
  if (typeof name !== 'string') return ''
  const trimmed = name.trim()
  const dot = trimmed.lastIndexOf('.')
  if (dot <= 0 || dot === trimmed.length - 1) return ''
  return trimmed.slice(dot + 1).toLowerCase()
}

export function isTextAttachmentFile(fileOrItem) {
  if (!fileOrItem) return false
  if (fileOrItem.kind === 'text') return true
  if (typeof fileOrItem.text === 'string' || typeof fileOrItem.content === 'string') return true
  const mime = String(fileOrItem.media_type || fileOrItem.mediaType || fileOrItem.type || fileOrItem.file?.type || '').toLowerCase()
  if (mime.startsWith('image/')) return false
  if (TEXT_MIME_PREFIXES.some((prefix) => mime.startsWith(prefix))) return true
  if (TEXT_MIME_EXACT.has(mime)) return true
  const name = fileOrItem.name || fileOrItem.filename || fileOrItem.file?.name || ''
  const ext = fileExtension(name)
  return ext ? TEXT_EXTENSIONS.has(ext) : false
}

export function readFileText(file) {
  if (!file) return Promise.resolve('')
  if (typeof file.text === 'function') return file.text()
  if (typeof FileReader !== 'undefined') {
    return new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(String(reader.result ?? ''))
      reader.onerror = () => reject(new Error('Could not read text attachment.'))
      reader.readAsText(file)
    })
  }
  return Promise.resolve('')
}

function byteLength(text) {
  if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(text).length
  return text.length
}

/**
 * Scan and redact a text attachment object in place (returning a new immutable
 * attachment with a sanitized File/text payload) before it can be sent.
 * Fails closed: oversize files are not read, and scan/read errors block the
 * attachment.
 */
export async function redactTextAttachment(item) {
  if (!item || !isTextAttachmentFile(item)) {
    return { attachment: item, redaction: null, blocked: false, error: null }
  }
  if (typeof item.text !== 'string' && typeof item.content !== 'string' && item.file) {
    if (Number(item.file.size) > MAX_REDACTION_SCAN_BYTES) {
      const blockedResult = makeBlockedResult(ATTACHMENT_TOO_LARGE_MESSAGE)
      return { attachment: null, redaction: blockedResult, blocked: true, error: ATTACHMENT_TOO_LARGE_MESSAGE }
    }
  }
  try {
    const rawText = typeof item.text === 'string'
      ? item.text
      : typeof item.content === 'string'
        ? item.content
        : item.file
          ? await readFileText(item.file)
          : ''
    const result = redactTextAtSource(rawText)
    if (result.blocked) {
      const error = result.error === REDACTION_TOO_LARGE_MESSAGE
        ? ATTACHMENT_TOO_LARGE_MESSAGE
        : ATTACHMENT_SCAN_ERROR_MESSAGE
      return {
        attachment: null,
        redaction: { ...result, error },
        blocked: true,
        error,
      }
    }
    if (!result.changed) {
      return {
        attachment: { ...item, redaction: item.redaction || null },
        redaction: item.redaction || null,
        blocked: false,
        error: null,
      }
    }
    const fileName = item.name || item.filename || item.file?.name || 'pasted.txt'
    const mime = item.media_type || item.mediaType || item.file?.type || 'text/plain'
    let sanitizedFile = item.file || null
    if (typeof File !== 'undefined' && item.file) {
      sanitizedFile = new File([result.redactedText], fileName, { type: mime })
    } else if (typeof Blob !== 'undefined' && item.file) {
      sanitizedFile = new Blob([result.redactedText], { type: mime })
    }
    const nextBytes = sanitizedFile && typeof sanitizedFile.size === 'number'
      ? sanitizedFile.size
      : byteLength(result.redactedText)
    const attachment = {
      ...item,
      ...(item.file ? { file: sanitizedFile } : {}),
      text: result.redactedText,
      ...(typeof item.content === 'string' ? { content: result.redactedText } : {}),
      bytes: nextBytes,
      size: nextBytes,
      redaction: result,
    }
    return { attachment, redaction: result, blocked: false, error: null }
  } catch {
    const blockedResult = makeBlockedResult(ATTACHMENT_SCAN_ERROR_MESSAGE)
    return { attachment: null, redaction: blockedResult, blocked: true, error: ATTACHMENT_SCAN_ERROR_MESSAGE }
  }
}
