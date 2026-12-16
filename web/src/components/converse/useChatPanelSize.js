import { useCallback, useEffect, useRef, useState } from 'react'
import { get as getPreference, set as setPreference, subscribe as subscribePreferences } from '../../lib/preferences.js'

export const CHAT_PANEL_SIZE_KEY = 'leaf.chatPanelSize'
export const MIN_CHAT_WIDTH = 320
export const MIN_CHAT_HEIGHT = 240
export const DEFAULT_CHAT_WIDTH = 640
export const MAX_CHAT_WIDTH_RATIO = 0.45
export const MAX_CHAT_HEIGHT_RATIO = 0.8
export const KEYBOARD_RESIZE_STEP = 24

function viewportWidthOf(fallback = 1440) {
  return typeof window !== 'undefined' && Number.isFinite(window.innerWidth) && window.innerWidth > 0
    ? window.innerWidth
    : fallback
}

function viewportHeightOf(fallback = 900) {
  return typeof window !== 'undefined' && Number.isFinite(window.innerHeight) && window.innerHeight > 0
    ? window.innerHeight
    : fallback
}

export function chatSizeStorageKey(scopeKey) {
  const scope = typeof scopeKey === 'string' ? scopeKey.trim() : ''
  return scope ? `${CHAT_PANEL_SIZE_KEY}:${scope}` : CHAT_PANEL_SIZE_KEY
}

export function clampChatWidth(width, viewportWidth = viewportWidthOf()) {
  const vw = Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 1440
  const maxByViewport = Math.max(0, Math.floor(vw - 24))
  const maxByRatio = Math.floor(vw * MAX_CHAT_WIDTH_RATIO)
  const maxWidth = Math.min(maxByViewport, Math.max(MIN_CHAT_WIDTH, maxByRatio))
  const minWidth = Math.min(MIN_CHAT_WIDTH, maxWidth)
  const numeric = Number(width)
  if (!Number.isFinite(numeric)) return Math.round(Math.max(minWidth, Math.min(maxWidth, DEFAULT_CHAT_WIDTH)))
  return Math.round(Math.max(minWidth, Math.min(maxWidth, numeric)))
}

export function defaultChatWidth(viewportWidth = viewportWidthOf()) {
  return clampChatWidth(DEFAULT_CHAT_WIDTH, viewportWidth)
}

export function clampChatHeight(height, viewportHeight = viewportHeightOf()) {
  const vh = Number.isFinite(viewportHeight) && viewportHeight > 0 ? viewportHeight : 900
  const maxHeight = Math.max(MIN_CHAT_HEIGHT, Math.floor(vh * MAX_CHAT_HEIGHT_RATIO))
  const minHeight = Math.min(MIN_CHAT_HEIGHT, maxHeight)
  const numeric = Number(height)
  if (!Number.isFinite(numeric)) return null
  return Math.round(Math.max(minHeight, Math.min(maxHeight, numeric)))
}

export function readStoredChatSize({
  storage,
  scopeKey = '',
  viewportWidth = viewportWidthOf(),
  viewportHeight = viewportHeightOf(),
} = {}) {
  try {
    const stored = getPreference('chatPanelSize', {
      ...(storage === undefined ? {} : { storage }),
      legacyAccountScope: scopeKey,
    })
    if (!stored || typeof stored !== 'object') return { width: null, height: null }
    const width = stored.width != null && Number.isFinite(Number(stored.width))
      ? clampChatWidth(stored.width, viewportWidth)
      : null
    const height = stored.height != null && Number.isFinite(Number(stored.height))
      ? clampChatHeight(stored.height, viewportHeight)
      : null
    return { width, height }
  } catch {
    return { width: null, height: null }
  }
}

export function writeStoredChatSize(size, { storage, scopeKey = '' } = {}) {
  try {
    const width = size?.width != null && Number.isFinite(Number(size.width)) ? Math.round(Number(size.width)) : null
    const height = size?.height != null && Number.isFinite(Number(size.height)) ? Math.round(Number(size.height)) : null
    return setPreference('chatPanelSize', { width, height }, {
      ...(storage === undefined ? {} : { storage }),
      legacyAccountScope: scopeKey,
    })
  } catch {
    return false
  }
}

export function applyChatWidthCssVar(width) {
  if (typeof document === 'undefined' || !document.documentElement) return
  if (width != null && Number.isFinite(Number(width))) {
    document.documentElement.style.setProperty('--leaf-chat-width', `${Math.round(Number(width))}px`)
  } else {
    document.documentElement.style.removeProperty('--leaf-chat-width')
  }
}

export default function useChatPanelSize({ scopeKey = '', cardRef = null } = {}) {
  const [size, setSize] = useState(() => readStoredChatSize({ scopeKey }))
  const [resizing, setResizing] = useState(false)
  const sizeRef = useRef(size)
  sizeRef.current = size
  const scopeRef = useRef(scopeKey)
  scopeRef.current = scopeKey
  const dragCleanupRef = useRef(null)

  useEffect(() => {
    const sync = () => {
      const stored = readStoredChatSize({ scopeKey })
      setSize((current) => (current.width === stored.width && current.height === stored.height ? current : stored))
      applyChatWidthCssVar(stored.width)
    }
    sync()
    return subscribePreferences('chatPanelSize', sync)
  }, [scopeKey])

  useEffect(() => {
    applyChatWidthCssVar(size.width)
  }, [size.width])

  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onWindowResize = () => {
      setSize((current) => {
        const nextWidth = current.width != null ? clampChatWidth(current.width) : null
        const nextHeight = current.height != null ? clampChatHeight(current.height) : null
        if (nextWidth === current.width && nextHeight === current.height) return current
        return { width: nextWidth, height: nextHeight }
      })
    }
    window.addEventListener('resize', onWindowResize)
    return () => window.removeEventListener('resize', onWindowResize)
  }, [])

  useEffect(() => () => {
    dragCleanupRef.current?.()
    dragCleanupRef.current = null
  }, [])

  const commitSize = useCallback((next) => {
    sizeRef.current = next
    setSize(next)
    applyChatWidthCssVar(next.width)
    writeStoredChatSize(next, { scopeKey: scopeRef.current })
  }, [])

  const measureCurrentWidth = useCallback(() => {
    const card = cardRef?.current
    const host = card?.closest?.('#project-workspace-activity') || card
    const measured = host?.getBoundingClientRect?.().width
    if (Number.isFinite(measured) && measured > 0) return measured
    return sizeRef.current.width ?? defaultChatWidth()
  }, [cardRef])

  const measureCurrentHeight = useCallback(() => {
    const measured = cardRef?.current?.getBoundingClientRect?.().height
    if (Number.isFinite(measured) && measured > 0) return measured
    return sizeRef.current.height ?? 420
  }, [cardRef])

  const startDrag = useCallback((event, computeNext) => {
    if (event.button != null && event.button !== 0) return
    event.preventDefault()
    dragCleanupRef.current?.()
    const target = event.currentTarget
    const pointerId = event.pointerId
    if (pointerId != null && typeof target?.setPointerCapture === 'function') {
      try { target.setPointerCapture(pointerId) } catch { /* synthetic events may have no active pointer */ }
    }
    let frame = null
    let latest = sizeRef.current
    setResizing(true)
    const flush = (next) => {
      latest = next
      if (frame != null) cancelAnimationFrame(frame)
      const apply = () => {
        frame = null
        sizeRef.current = latest
        setSize(latest)
        applyChatWidthCssVar(latest.width)
      }
      if (typeof requestAnimationFrame === 'function') frame = requestAnimationFrame(apply)
      else apply()
    }
    const onMove = (moveEvent) => {
      const next = computeNext(moveEvent)
      if (next.width === latest.width && next.height === latest.height) return
      flush(next)
    }
    const finish = () => {
      if (frame != null) {
        cancelAnimationFrame(frame)
        frame = null
      }
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
      if (pointerId != null && typeof target?.releasePointerCapture === 'function') {
        try { target.releasePointerCapture(pointerId) } catch { /* already released */ }
      }
      dragCleanupRef.current = null
      setResizing(false)
      commitSize(latest)
    }
    dragCleanupRef.current = () => {
      if (frame != null) cancelAnimationFrame(frame)
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', finish)
    window.addEventListener('pointercancel', finish)
  }, [commitSize])

  const startWidthResize = useCallback((event) => {
    const startX = event.clientX
    const startWidth = measureCurrentWidth()
    startDrag(event, (moveEvent) => ({
      ...sizeRef.current,
      width: clampChatWidth(startWidth + (startX - moveEvent.clientX)),
    }))
  }, [measureCurrentWidth, startDrag])

  const startHeightResize = useCallback((event, edge = 'bottom') => {
    const startY = event.clientY
    const startHeight = measureCurrentHeight()
    startDrag(event, (moveEvent) => {
      const delta = edge === 'top' ? (startY - moveEvent.clientY) : (moveEvent.clientY - startY)
      return {
        ...sizeRef.current,
        height: clampChatHeight(startHeight + delta),
      }
    })
  }, [measureCurrentHeight, startDrag])

  const resetWidth = useCallback(() => {
    commitSize({ ...sizeRef.current, width: null })
  }, [commitSize])

  const resetHeight = useCallback(() => {
    commitSize({ ...sizeRef.current, height: null })
  }, [commitSize])

  const onWidthKeyDown = useCallback((event) => {
    if (event.key === 'Home') {
      event.preventDefault()
      resetWidth()
      return
    }
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return
    event.preventDefault()
    const current = sizeRef.current.width ?? measureCurrentWidth()
    const delta = event.key === 'ArrowLeft' ? KEYBOARD_RESIZE_STEP : -KEYBOARD_RESIZE_STEP
    commitSize({ ...sizeRef.current, width: clampChatWidth(current + delta) })
  }, [commitSize, measureCurrentWidth, resetWidth])

  const onHeightKeyDown = useCallback((event, edge = 'bottom') => {
    if (event.key === 'Home') {
      event.preventDefault()
      resetHeight()
      return
    }
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
    event.preventDefault()
    const current = sizeRef.current.height ?? measureCurrentHeight()
    const growOnUp = edge === 'top'
    const delta = (event.key === 'ArrowUp' ? 1 : -1) * (growOnUp ? KEYBOARD_RESIZE_STEP : -KEYBOARD_RESIZE_STEP)
    commitSize({ ...sizeRef.current, height: clampChatHeight(current + delta) })
  }, [commitSize, measureCurrentHeight, resetHeight])

  return {
    width: size.width,
    height: size.height,
    resizing,
    startWidthResize,
    startHeightResize,
    resetWidth,
    resetHeight,
    onWidthKeyDown,
    onHeightKeyDown,
  }
}
