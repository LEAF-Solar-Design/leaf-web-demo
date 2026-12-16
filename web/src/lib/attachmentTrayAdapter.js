// Pure adapter mapping composer pending attachment state (images, drawings,
// text/files) onto the uniform item list rendered by AttachmentTray (AI-11).
//
// Invariant: nothing is silently dropped or capped. Every pending item passed
// in from a composer is normalized with name, formatted size, kind, preview
// source (for images), and removal identity.

import { IMAGE_MEDIA_TYPES, imageDataUrl } from '../composer.js'
import { fileExtension, isTextAttachmentFile } from './attachmentRedaction.js'

const DRAWING_EXTENSIONS = new Set(['dwg', 'dxf', 'dwf', 'dgn'])
const IMAGE_EXTENSIONS = new Set(['png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'avif'])

export function formatAttachmentBytes(bytes) {
  const n = Number(bytes)
  if (!Number.isFinite(n) || n <= 0) return '0 B'
  if (n < 1024) return `${Math.round(n)} B`
  const kb = n / 1024
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`
  const mb = kb / 1024
  return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`
}

export function classifyAttachmentKind(item, hintKind = null) {
  if (!item) return hintKind || 'file'
  const explicit = String(item.kind || hintKind || '').toLowerCase()
  if (explicit === 'image' || explicit === 'drawing' || explicit === 'text' || explicit === 'file') {
    return explicit
  }
  const mime = String(item.media_type || item.mediaType || item.type || item.file?.type || '').toLowerCase()
  const name = item.name || item.filename || item.file?.name || ''
  const ext = fileExtension(name)
  if (IMAGE_MEDIA_TYPES.has(mime) || mime.startsWith('image/') || IMAGE_EXTENSIONS.has(ext)) {
    return 'image'
  }
  if (
    DRAWING_EXTENSIONS.has(ext)
    || mime.includes('dwg')
    || mime.includes('dxf')
    || mime.includes('acad')
    || item.drawingId != null
    || item.drawing_id != null
  ) {
    return 'drawing'
  }
  if (isTextAttachmentFile(item)) return 'text'
  return 'file'
}

export function deriveAttachmentName(item, kind) {
  const candidates = [item?.name, item?.filename, item?.file?.name, item?.label]
  for (const candidate of candidates) {
    if (typeof candidate === 'string' && candidate.trim()) return candidate.trim()
  }
  if (kind === 'image') return 'Pasted image'
  if (kind === 'drawing') return 'Drawing attachment'
  if (kind === 'text') return 'Pasted text'
  return 'Attached file'
}

export function deriveAttachmentBytes(item) {
  if (!item) return 0
  const numeric = [item.bytes, item.size, item.file?.size]
  for (const value of numeric) {
    const n = Number(value)
    if (Number.isFinite(n) && n >= 0) return n
  }
  const text = typeof item.text === 'string' ? item.text : typeof item.content === 'string' ? item.content : null
  if (text != null) {
    if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(text).length
    return text.length
  }
  return 0
}

export function deriveImagePreviewUrl(item) {
  if (!item) return null
  if (typeof item.thumbnailUrl === 'string' && item.thumbnailUrl) return item.thumbnailUrl
  if (typeof item.previewUrl === 'string' && item.previewUrl) return item.previewUrl
  if (typeof item.dataUrl === 'string' && item.dataUrl) return item.dataUrl
  if (typeof item.url === 'string' && item.url) return item.url
  return imageDataUrl(item)
}

export function badgeForAttachment(item, kind, ext) {
  if (kind === 'drawing') return (ext || 'DWG').toUpperCase().slice(0, 4)
  if (kind === 'text') return (ext || 'TXT').toUpperCase().slice(0, 4)
  if (ext) return ext.toUpperCase().slice(0, 4)
  return 'FILE'
}

function normalizeEntry(item, index, sourceKey, hintKind) {
  const kind = classifyAttachmentKind(item, hintKind)
  const name = deriveAttachmentName(item, kind)
  const bytes = deriveAttachmentBytes(item)
  const ext = fileExtension(name)
  const id = item?.id != null ? String(item.id) : `${sourceKey}-${index}-${name}`
  const mediaType = String(item?.media_type || item?.mediaType || item?.type || item?.file?.type || '')
  return {
    id,
    kind,
    name,
    bytes,
    sizeLabel: formatAttachmentBytes(bytes),
    mediaType,
    extension: ext,
    badge: badgeForAttachment(item, kind, ext),
    thumbnailUrl: kind === 'image' ? deriveImagePreviewUrl(item) : null,
    redaction: item?.redaction || null,
    sourceKey,
    raw: item,
  }
}

/**
 * Normalize pending composer attachment collections into one ordered list for
 * AttachmentTray. Deduplicates only by exact reference or explicit id if the
 * same list is passed through both `attachments` and a typed slot.
 */
export function adaptComposerAttachments({
  attachments = [],
  images = [],
  drawings = [],
  files = [],
} = {}) {
  const out = []
  const seenIds = new Set()
  const groups = [
    { list: attachments, sourceKey: 'attachments', hintKind: null },
    { list: images, sourceKey: 'images', hintKind: 'image' },
    { list: drawings, sourceKey: 'drawings', hintKind: 'drawing' },
    { list: files, sourceKey: 'files', hintKind: 'file' },
  ]
  for (const { list, sourceKey, hintKind } of groups) {
    if (!Array.isArray(list) || list.length === 0) continue
    list.forEach((item, index) => {
      if (!item || typeof item !== 'object') return
      const normalized = normalizeEntry(item, index, sourceKey, hintKind)
      if (seenIds.has(normalized.id)) return
      seenIds.add(normalized.id)
      out.push(normalized)
    })
  }
  return out
}
