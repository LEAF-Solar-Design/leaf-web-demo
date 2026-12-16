// AttachmentTray (AI-11, PRV-07): renders under a composer to show every
// pending item the next message will carry (images, drawings, text, and files)
// with name, size, image thumbnail + openable preview, Remove, and source-side
// secret redaction with "View diff" for pasted text and text attachments.

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { adaptComposerAttachments, formatAttachmentBytes } from '../lib/attachmentTrayAdapter.js'
import {
  ATTACHMENT_SCAN_ERROR_MESSAGE,
  MAX_PASTED_TEXT_FILES,
  MAX_REDACTION_SCAN_BYTES,
  REDACTION_SCAN_ERROR_MESSAGE,
  formatRedactionCount,
  isTextAttachmentFile,
  readFileText,
  redactTextAtSource,
  redactTextAttachment,
} from '../lib/attachmentRedaction.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import './AttachmentTray.css'

const FOCUSABLE_SELECTOR = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

function spliceText(current, start, end, insertion) {
  const base = String(current ?? '')
  const from = Number.isInteger(start) && start >= 0 ? Math.min(start, base.length) : base.length
  const to = Number.isInteger(end) && end >= from ? Math.min(end, base.length) : from
  const next = `${base.slice(0, from)}${insertion}${base.slice(to)}`
  return { next, caret: from + insertion.length }
}

function byteSizeOfText(text) {
  const s = String(text ?? '')
  if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(s).length
  return s.length
}

function partitionClipboardFiles(clipboardData) {
  if (!clipboardData) return { textFiles: [], nonTextFiles: [] }
  const textFiles = []
  const nonTextFiles = []
  const seen = new Set()
  const classify = (file) => {
    if (!file || seen.has(file)) return
    seen.add(file)
    const mime = String(file.type || '').toLowerCase()
    if (!mime.startsWith('image/') && isTextAttachmentFile(file)) {
      textFiles.push(file)
    } else {
      nonTextFiles.push(file)
    }
  }
  for (const item of Array.from(clipboardData.items || [])) {
    if (item && item.kind === 'file') {
      const file = typeof item.getAsFile === 'function' ? item.getAsFile() : null
      if (file) classify(file)
      else nonTextFiles.push(item)
    }
  }
  for (const file of Array.from(clipboardData.files || [])) {
    classify(file)
  }
  return { textFiles, nonTextFiles }
}

function formatPastedAttachmentBlock(name, redactedText) {
  return `[File: ${name}]\n${redactedText}`
}

function stripSnippetFromText(current, snippet) {
  const base = String(current ?? '')
  if (!snippet || !base.includes(snippet)) return base
  const idx = base.indexOf(snippet)
  let before = base.slice(0, idx)
  let after = base.slice(idx + snippet.length)
  if (before.endsWith('\n\n')) before = before.slice(0, -2)
  else if (before.endsWith('\n') && after.startsWith('\n')) after = after.slice(1)
  else if (!before && after.startsWith('\n\n')) after = after.slice(2)
  return `${before}${after}`
}

export default function AttachmentTray({
  attachments = [],
  images = [],
  drawings = [],
  files = [],
  onRemove,
  onAttachmentsChange,
  error = null,
  text,
  onChangeText,
  composerRef,
  draftKey = null,
  disabled = false,
  className = '',
}) {
  const resolvedDraftKey = draftKey != null ? String(draftKey) : '__default__'
  const [pastedRedactionsByDraft, setPastedRedactionsByDraft] = useState({})
  const [pastedTextItemsByDraft, setPastedTextItemsByDraft] = useState({})
  const [itemRedactions, setItemRedactions] = useState({})
  const [localError, setLocalError] = useState(null)
  const [openDiffKey, setOpenDiffKey] = useState(null)
  const [previewId, setPreviewId] = useState(null)

  const mountedRef = useRef(true)
  const scannedRawRef = useRef(new WeakSet())
  const ownedUrlsRef = useRef(new Map())
  const previewDialogRef = useRef(null)
  const previewTriggerRef = useRef(null)
  const textRef = useRef(text)
  textRef.current = text
  const onChangeTextRef = useRef(onChangeText)
  onChangeTextRef.current = onChangeText
  const disabledRef = useRef(disabled)
  disabledRef.current = disabled
  const draftKeyRef = useRef(resolvedDraftKey)
  draftKeyRef.current = resolvedDraftKey
  const prevTextRef = useRef(text)

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const adaptedItems = useMemo(
    () => adaptComposerAttachments({ attachments, images, drawings, files }),
    [attachments, images, drawings, files],
  )

  // Lazily create object URLs for any image attachment carrying a File without
  // an existing thumbnailUrl, and revoke URLs when items leave or on unmount.
  const resolvedThumbnails = useMemo(() => {
    const urls = new Map()
    const activeFiles = new Set()
    for (const item of adaptedItems) {
      if (item.kind !== 'image') continue
      if (item.thumbnailUrl) {
        urls.set(item.id, item.thumbnailUrl)
        continue
      }
      const file = item.raw?.file
      if (file && typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function') {
        activeFiles.add(file)
        let url = ownedUrlsRef.current.get(file)
        if (!url) {
          url = URL.createObjectURL(file)
          ownedUrlsRef.current.set(file, url)
        }
        urls.set(item.id, url)
      }
    }
    for (const [file, url] of ownedUrlsRef.current.entries()) {
      if (!activeFiles.has(file)) {
        if (typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
          URL.revokeObjectURL(url)
        }
        ownedUrlsRef.current.delete(file)
      }
    }
    return urls
  }, [adaptedItems])

  useEffect(() => () => {
    for (const url of ownedUrlsRef.current.values()) {
      if (typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
        URL.revokeObjectURL(url)
      }
    }
    ownedUrlsRef.current.clear()
  }, [])

  // Reset transient tray UI when switching drafts or composers.
  useEffect(() => {
    setOpenDiffKey(null)
    setLocalError(null)
    setPreviewId(null)
  }, [resolvedDraftKey])

  // Prune pasted-file chips and pasted-text notices whenever the active draft
  // changes in a way that no longer contains their snippet or clears the draft.
  const activeText = String(text ?? '')
  useEffect(() => {
    const prev = String(prevTextRef.current ?? '')
    prevTextRef.current = text

    setPastedTextItemsByDraft((currentMap) => {
      const current = currentMap[resolvedDraftKey]
      if (!current || current.length === 0) return currentMap
      const kept = current.filter((item) => item.snippet && activeText.includes(item.snippet))
      if (kept.length === current.length) return currentMap
      const next = { ...currentMap }
      if (kept.length > 0) next[resolvedDraftKey] = kept
      else delete next[resolvedDraftKey]
      return next
    })

    setPastedRedactionsByDraft((currentMap) => {
      const current = currentMap[resolvedDraftKey]
      if (!current || current.length === 0) return currentMap
      if (!activeText.trim()) {
        const next = { ...currentMap }
        delete next[resolvedDraftKey]
        return next
      }
      const kept = current.filter((notice) => !notice.insertedText || activeText.includes(notice.insertedText))
      if (kept.length === current.length) return currentMap
      const next = { ...currentMap }
      if (kept.length > 0) next[resolvedDraftKey] = kept
      else delete next[resolvedDraftKey]
      return next
    })

    if (prev.trim() && !activeText.trim()) {
      setOpenDiffKey(null)
      setLocalError(null)
    }
  }, [activeText, resolvedDraftKey, text])

  // Scan text attachments present in composer attachment state and replace them
  // at source with redacted copies before they can be sent. Fail closed on
  // oversize files or scan errors by removing the unscanned attachment.
  useEffect(() => {
    let active = true
    const pending = adaptedItems.filter((item) => (
      item.kind === 'text'
      && item.raw
      && !scannedRawRef.current.has(item.raw)
    ))
    if (!pending.length) return undefined

    for (const item of pending) {
      scannedRawRef.current.add(item.raw)
      if (item.raw.file) scannedRawRef.current.add(item.raw.file)
    }

    const rejectUnscannedItem = (item, message) => {
      setLocalError(message)
      if (typeof onAttachmentsChange === 'function' && item.sourceKey === 'attachments') {
        onAttachmentsChange((current) => (
          Array.isArray(current)
            ? current.filter((entry) => entry !== item.raw && !(entry?.id != null && String(entry.id) === item.id))
            : current
        ))
      } else {
        onRemove?.(item.raw?.id ?? item.id, item)
      }
    }

    ;(async () => {
      for (const item of pending) {
        try {
          const { attachment: sanitized, redaction, blocked, error: scanError } = await redactTextAttachment(item.raw)
          if (!active) return
          if (blocked) {
            rejectUnscannedItem(item, scanError || ATTACHMENT_SCAN_ERROR_MESSAGE)
            continue
          }
          if (redaction && redaction.removedCount > 0) {
            if (sanitized && typeof sanitized === 'object') {
              scannedRawRef.current.add(sanitized)
              if (sanitized.file) scannedRawRef.current.add(sanitized.file)
            }
            setItemRedactions((prev) => ({ ...prev, [item.id]: redaction }))
            if (typeof onAttachmentsChange === 'function' && item.sourceKey === 'attachments') {
              onAttachmentsChange((current) => (
                Array.isArray(current)
                  ? current.map((entry) => (
                    entry === item.raw || (entry?.id != null && String(entry.id) === item.id)
                      ? sanitized
                      : entry
                  ))
                  : current
              ))
            }
          }
        } catch {
          if (!active) return
          rejectUnscannedItem(item, ATTACHMENT_SCAN_ERROR_MESSAGE)
        }
      }
    })()

    return () => { active = false }
  }, [adaptedItems, onAttachmentsChange, onRemove])

  // Intercept paste on the composer textarea so secret-shaped values in pasted
  // plain text and pasted text files are redacted at source before entering state.
  useEffect(() => {
    const node = composerRef?.current
    if (!node || typeof node.addEventListener !== 'function') return undefined

    const handlePaste = (event) => {
      if (disabledRef.current || typeof onChangeTextRef.current !== 'function') return
      const clipboard = event.clipboardData
      if (!clipboard) return

      const { textFiles, nonTextFiles } = partitionClipboardFiles(clipboard)
      const hasNonTextFiles = nonTextFiles.length > 0

      if (textFiles.length > 0) {
        event.preventDefault()
        if (!hasNonTextFiles) event.stopPropagation()

        if (textFiles.length > MAX_PASTED_TEXT_FILES) {
          setLocalError(`You can paste up to ${MAX_PASTED_TEXT_FILES} text files at once.`)
          return
        }
        if (textFiles.some((file) => Number(file?.size) > MAX_REDACTION_SCAN_BYTES)) {
          setLocalError('Each pasted text file must be 1 MB or smaller.')
          return
        }

        const pasteDraftKey = draftKeyRef.current
        ;(async () => {
          const nextItems = []
          const snippets = []
          for (const file of textFiles) {
            try {
              const rawText = await readFileText(file)
              if (!mountedRef.current || draftKeyRef.current !== pasteDraftKey) return
              const redaction = redactTextAtSource(rawText)
              if (redaction.blocked) {
                setLocalError(redaction.error || REDACTION_SCAN_ERROR_MESSAGE)
                return
              }
              const name = (typeof file.name === 'string' && file.name.trim()) ? file.name.trim() : 'pasted.txt'
              const snippet = formatPastedAttachmentBlock(name, redaction.redactedText)
              snippets.push(snippet)
              const bytes = byteSizeOfText(redaction.redactedText)
              const id = `pasted-file-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
              nextItems.push({
                id,
                kind: 'text',
                name,
                bytes,
                sizeLabel: formatAttachmentBytes(bytes),
                badge: 'TXT',
                thumbnailUrl: null,
                redaction: redaction.removedCount > 0 ? redaction : null,
                snippet,
                draftKey: pasteDraftKey,
                sourceKey: 'pasted-file',
                raw: null,
              })
            } catch {
              if (!mountedRef.current || draftKeyRef.current !== pasteDraftKey) return
              setLocalError(REDACTION_SCAN_ERROR_MESSAGE)
              return
            }
          }
          if (!mountedRef.current || draftKeyRef.current !== pasteDraftKey || snippets.length === 0) return
          let combined = String(textRef.current ?? '')
          for (const snippet of snippets) {
            combined = combined.trim()
              ? `${combined}${combined.endsWith('\n') ? '\n' : '\n\n'}${snippet}`
              : snippet
          }
          textRef.current = combined
          onChangeTextRef.current?.(combined)
          setLocalError(null)
          setPastedTextItemsByDraft((prev) => ({
            ...prev,
            [pasteDraftKey]: [...(prev[pasteDraftKey] || []), ...nextItems],
          }))
        })()
        return
      }

      if (hasNonTextFiles) return

      const pasted = typeof clipboard.getData === 'function' ? clipboard.getData('text/plain') : ''
      if (!pasted) return

      let redaction
      try {
        redaction = redactTextAtSource(pasted)
      } catch {
        event.preventDefault()
        event.stopPropagation()
        setLocalError(REDACTION_SCAN_ERROR_MESSAGE)
        return
      }

      if (redaction.blocked) {
        event.preventDefault()
        event.stopPropagation()
        setLocalError(redaction.error || REDACTION_SCAN_ERROR_MESSAGE)
        return
      }

      if (!redaction.changed) {
        setLocalError(null)
        return
      }

      event.preventDefault()
      event.stopPropagation()
      const pasteDraftKey = draftKeyRef.current
      const currentText = String(textRef.current ?? '')
      const { next, caret } = spliceText(currentText, node.selectionStart, node.selectionEnd, redaction.redactedText)
      textRef.current = next
      onChangeTextRef.current?.(next)
      setLocalError(null)
      if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => {
          try { node.setSelectionRange(caret, caret) } catch { /* detached */ }
        })
      }
      const id = `pasted-text-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
      setPastedRedactionsByDraft((prev) => ({
        ...prev,
        [pasteDraftKey]: [
          ...(prev[pasteDraftKey] || []),
          { id, sourceLabel: 'Pasted text', redaction, insertedText: redaction.redactedText },
        ],
      }))
    }

    node.addEventListener('paste', handlePaste, true)
    return () => node.removeEventListener('paste', handlePaste, true)
  }, [composerRef])

  // Keep itemRedactions pruned to active attachment ids.
  const adaptedIdSet = useMemo(() => new Set(adaptedItems.map((item) => item.id)), [adaptedItems])
  useEffect(() => {
    setItemRedactions((prev) => {
      const keys = Object.keys(prev)
      if (keys.every((k) => adaptedIdSet.has(k))) return prev
      const next = {}
      for (const k of keys) if (adaptedIdSet.has(k)) next[k] = prev[k]
      return next
    })
  }, [adaptedIdSet])

  const pastedTextItems = useMemo(() => {
    const items = pastedTextItemsByDraft[resolvedDraftKey] || []
    return items.filter((item) => item.snippet && activeText.includes(item.snippet))
  }, [pastedTextItemsByDraft, resolvedDraftKey, activeText])

  const pastedRedactions = useMemo(() => {
    const notices = pastedRedactionsByDraft[resolvedDraftKey] || []
    if (!activeText.trim()) return []
    return notices.filter((notice) => !notice.insertedText || activeText.includes(notice.insertedText))
  }, [pastedRedactionsByDraft, resolvedDraftKey, activeText])

  const allItems = useMemo(() => [
    ...adaptedItems.map((item) => ({
      ...item,
      thumbnailUrl: item.kind === 'image' ? (resolvedThumbnails.get(item.id) || item.thumbnailUrl) : null,
      redaction: item.redaction || itemRedactions[item.id] || null,
    })),
    ...pastedTextItems,
  ], [adaptedItems, resolvedThumbnails, itemRedactions, pastedTextItems])

  const previewItem = useMemo(
    () => allItems.find((item) => item.id === previewId && item.kind === 'image' && item.thumbnailUrl) || null,
    [allItems, previewId],
  )
  const previewOpenId = previewItem?.id || null

  useEffect(() => {
    if (previewId && !previewItem) setPreviewId(null)
  }, [previewId, previewItem])

  useEffect(() => {
    if (!previewOpenId) return undefined
    const dialog = previewDialogRef.current
    const focusables = dialog ? Array.from(dialog.querySelectorAll(FOCUSABLE_SELECTOR)) : []
    focusables[0]?.focus?.()
    return () => {
      const prev = previewTriggerRef.current
      previewTriggerRef.current = null
      if (prev && prev.isConnected && typeof prev.focus === 'function') {
        prev.focus()
      } else {
        composerRef?.current?.focus?.()
      }
    }
  }, [previewOpenId, composerRef])

  const openPreview = useCallback((id) => {
    if (typeof document !== 'undefined' && typeof HTMLElement !== 'undefined' && document.activeElement instanceof HTMLElement) {
      previewTriggerRef.current = document.activeElement
    } else {
      previewTriggerRef.current = null
    }
    setPreviewId(id)
  }, [])

  const handlePreviewKeyDown = useCallback((e) => {
    if (e.key !== 'Tab') return
    const dialog = previewDialogRef.current
    if (!dialog) return
    const focusables = Array.from(dialog.querySelectorAll(FOCUSABLE_SELECTOR))
    if (focusables.length === 0) {
      e.preventDefault()
      return
    }
    const first = focusables[0]
    const last = focusables[focusables.length - 1]
    const active = typeof document !== 'undefined' ? document.activeElement : null
    if (e.shiftKey) {
      if (active === first || !dialog.contains(active)) {
        e.preventDefault()
        last.focus()
      }
    } else if (active === last || !dialog.contains(active)) {
      e.preventDefault()
      first.focus()
    }
  }, [])

  const diffEntries = useMemo(() => {
    const entries = []
    for (const item of allItems) {
      if (item.redaction && item.redaction.removedCount > 0) {
        entries.push({ key: `item:${item.id}`, sourceLabel: item.name, redaction: item.redaction })
      }
    }
    for (const notice of pastedRedactions) {
      if (notice.redaction && notice.redaction.removedCount > 0) {
        entries.push({ key: `paste:${notice.id}`, sourceLabel: notice.sourceLabel, redaction: notice.redaction })
      }
    }
    return entries
  }, [allItems, pastedRedactions])

  const activeDiff = useMemo(
    () => diffEntries.find((entry) => entry.key === openDiffKey) || null,
    [diffEntries, openDiffKey],
  )

  useEffect(() => {
    if (openDiffKey && !activeDiff) setOpenDiffKey(null)
  }, [openDiffKey, activeDiff])

  useEscapeOwner('attachment-image-preview', !!previewItem, () => setPreviewId(null), { layer: 'sheet' })
  useEscapeOwner('attachment-redaction-diff', !!activeDiff && !previewItem, () => setOpenDiffKey(null), { layer: 'menu' })

  const handleRemove = useCallback((item) => {
    if (item.sourceKey === 'pasted-file') {
      const targetDraftKey = item.draftKey || draftKeyRef.current
      setPastedTextItemsByDraft((prev) => {
        const current = prev[targetDraftKey]
        if (!current) return prev
        const kept = current.filter((entry) => entry.id !== item.id)
        const next = { ...prev }
        if (kept.length > 0) next[targetDraftKey] = kept
        else delete next[targetDraftKey]
        return next
      })
      if (
        targetDraftKey === draftKeyRef.current
        && typeof onChangeTextRef.current === 'function'
        && item.snippet
        && String(textRef.current ?? '').includes(item.snippet)
      ) {
        const stripped = stripSnippetFromText(textRef.current, item.snippet)
        textRef.current = stripped
        onChangeTextRef.current(stripped)
      }
      if (openDiffKey === `item:${item.id}`) setOpenDiffKey(null)
      return
    }
    if (previewId === item.id) setPreviewId(null)
    if (openDiffKey === `item:${item.id}`) setOpenDiffKey(null)
    onRemove?.(item.raw?.id ?? item.id, item)
  }, [onRemove, openDiffKey, previewId])

  const dismissPastedRedaction = useCallback((id) => {
    const key = draftKeyRef.current
    setPastedRedactionsByDraft((prev) => {
      const current = prev[key]
      if (!current) return prev
      const kept = current.filter((entry) => entry.id !== id)
      const next = { ...prev }
      if (kept.length > 0) next[key] = kept
      else delete next[key]
      return next
    })
    if (openDiffKey === `paste:${id}`) setOpenDiffKey(null)
  }, [openDiffKey])

  const combinedError = error && localError && error !== localError
    ? `${error} ${localError}`
    : (error || localError)
  const hasContent = Boolean(combinedError) || allItems.length > 0 || pastedRedactions.length > 0
  if (!hasContent) return null

  return (
    <div
      className={className ? `att-tray ${className}` : 'att-tray'}
      data-testid="attachment-tray"
      role="region"
      aria-label="Pending attachments"
    >
      {combinedError && (
        <div className="att-tray-error" role="alert" data-testid="attachment-error">
          {combinedError}
        </div>
      )}

      {allItems.length > 0 && (
        <ul className="att-tray-list" aria-label="Attachments to send">
          {allItems.map((item) => {
            const redaction = item.redaction && item.redaction.removedCount > 0 ? item.redaction : null
            const diffKey = `item:${item.id}`
            const diffOpen = openDiffKey === diffKey
            return (
              <li
                key={item.id}
                className="att-tray-item attachment-chip"
                data-testid="attachment-chip"
                data-attachment-kind={item.kind}
                title={`${item.name}, ${item.sizeLabel}`}
              >
                {item.kind === 'image' && item.thumbnailUrl ? (
                  <button
                    type="button"
                    className="att-tray-thumb-btn"
                    onClick={() => openPreview(item.id)}
                    aria-label={`Preview image ${item.name}`}
                    title={`Preview ${item.name}`}
                    data-testid="attachment-thumb-btn"
                  >
                    <img src={item.thumbnailUrl} alt={item.name} width="24" height="24" />
                  </button>
                ) : (
                  <span className="att-tray-badge" data-kind={item.kind} aria-hidden="true">
                    {item.badge}
                  </span>
                )}

                <span className="att-tray-meta">
                  <span className="att-tray-name" data-testid="attachment-name">{item.name}</span>
                  <span className="att-tray-size" data-testid="attachment-size">{item.sizeLabel}</span>
                </span>

                {item.kind === 'image' && item.thumbnailUrl && (
                  <button
                    type="button"
                    className="att-tray-btn"
                    onClick={() => openPreview(item.id)}
                    aria-label={`Open preview for ${item.name}`}
                    data-testid="attachment-preview-btn"
                  >
                    Preview
                  </button>
                )}

                {redaction && (
                  <>
                    <span className="att-tray-redaction-pill" data-testid="attachment-redaction-notice">
                      {formatRedactionCount(redaction.removedCount)}
                    </span>
                    <button
                      type="button"
                      className="att-tray-btn"
                      aria-expanded={diffOpen}
                      onClick={() => setOpenDiffKey(diffOpen ? null : diffKey)}
                      data-testid="attachment-view-diff"
                    >
                      {diffOpen ? 'Hide diff' : 'View diff'}
                    </button>
                  </>
                )}

                <button
                  type="button"
                  className="att-tray-btn"
                  onClick={() => handleRemove(item)}
                  disabled={disabled}
                  aria-label={`Remove attachment ${item.name}`}
                  title="Remove"
                  data-testid="attachment-remove"
                >
                  Remove
                </button>
              </li>
            )
          })}
        </ul>
      )}

      {pastedRedactions.map((notice) => {
        const diffKey = `paste:${notice.id}`
        const diffOpen = openDiffKey === diffKey
        return (
          <div key={notice.id} className="att-tray-redaction-row" role="status" data-testid="attachment-redaction-row">
            <span className="att-tray-redaction-pill" data-testid="attachment-redaction-notice">
              {formatRedactionCount(notice.redaction.removedCount)}
            </span>
            <span className="att-tray-redaction-source">{notice.sourceLabel}</span>
            <button
              type="button"
              className="att-tray-btn"
              aria-expanded={diffOpen}
              onClick={() => setOpenDiffKey(diffOpen ? null : diffKey)}
              data-testid="attachment-view-diff"
            >
              {diffOpen ? 'Hide diff' : 'View diff'}
            </button>
            <button
              type="button"
              className="att-tray-btn"
              onClick={() => dismissPastedRedaction(notice.id)}
              aria-label="Dismiss redaction notice"
            >
              Dismiss
            </button>
          </div>
        )
      })}

      {activeDiff && (
        <div
          className="att-tray-diff"
          role="region"
          aria-label={`Redaction diff for ${activeDiff.sourceLabel}`}
          data-testid="attachment-redaction-diff"
        >
          <div className="att-tray-diff-head">
            <span>
              {activeDiff.sourceLabel}: {formatRedactionCount(activeDiff.redaction.removedCount)}
            </span>
            <button
              type="button"
              className="att-tray-btn"
              onClick={() => setOpenDiffKey(null)}
              aria-label="Close redaction diff"
            >
              Close
            </button>
          </div>
          {activeDiff.redaction.diff.map((hunk, index) => (
            <div key={`${hunk.lineNumber}-${index}`} className="att-tray-diff-hunk">
              <div className="att-tray-diff-meta">
                {hunk.endLineNumber > hunk.lineNumber
                  ? `Lines ${hunk.lineNumber}-${hunk.endLineNumber}`
                  : `Line ${hunk.lineNumber}`}
                {hunk.labels.length > 0 ? ` (${hunk.labels.join(', ')})` : ''}
              </div>
              <pre className="att-tray-diff-line removed">{`- ${hunk.beforeMasked}`}</pre>
              <pre className="att-tray-diff-line added">{`+ ${hunk.after}`}</pre>
            </div>
          ))}
          {activeDiff.redaction.diffTruncated && (
            <div className="att-tray-diff-meta">
              Showing the first {activeDiff.redaction.diff.length} sections; all {activeDiff.redaction.removedCount} matches were removed.
            </div>
          )}
        </div>
      )}

      {previewItem && (
        <div
          className="att-preview-backdrop"
          onClick={(e) => { if (e.target === e.currentTarget) setPreviewId(null) }}
          onKeyDown={handlePreviewKeyDown}
          data-testid="attachment-image-preview"
          role="dialog"
          aria-modal="true"
          aria-label={`Image preview: ${previewItem.name}`}
        >
          <div className="att-preview-dialog" ref={previewDialogRef}>
            <div className="att-preview-header">
              <div>
                <div className="att-preview-title">{previewItem.name}</div>
                <div className="att-preview-sub">
                  {previewItem.sizeLabel}{previewItem.mediaType ? ` · ${previewItem.mediaType}` : ''}
                </div>
              </div>
              <button
                type="button"
                className="att-tray-btn"
                onClick={() => setPreviewId(null)}
                aria-label="Close image preview"
              >
                Close
              </button>
            </div>
            <div className="att-preview-body">
              <img src={previewItem.thumbnailUrl} alt={previewItem.name} />
            </div>
            <div className="att-preview-footer">
              <button
                type="button"
                className="att-tray-btn"
                onClick={() => handleRemove(previewItem)}
                disabled={disabled}
              >
                Remove
              </button>
              <button
                type="button"
                className="att-tray-btn"
                onClick={() => setPreviewId(null)}
              >
                Done
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
