import { useCallback, useEffect, useRef, useState } from 'react'
import { get as getPreference, set as setPreference, subscribe as subscribePreferences } from '../lib/preferences.js'

// Focus drawing (operator 2026-12-09: "Studio's CAD environment is too small and
// hard to see"). One switch collapses the Studio sidebar, the Project sidebar and
// the side rails (properties pane, overview) so the drawing takes the workspace.
// The ribbon, navigation and command line stay: the drafter keeps every tool.
// The choice is remembered per account, like the chat panel's size.
export const CANVAS_FOCUS_KEY = 'leaf.canvasFocus'
export const CANVAS_FOCUS_SHORTCUT_LABEL = 'Alt+Shift+F'

export function canvasFocusStorageKey(scopeKey) {
  const scope = typeof scopeKey === 'string' ? scopeKey.trim() : ''
  return scope ? `${CANVAS_FOCUS_KEY}:${scope}` : CANVAS_FOCUS_KEY
}

/** True only when the stored preference is true. Fails closed (off) on any storage error. */
export function readCanvasFocus({ storage, scopeKey = '' } = {}) {
  return getPreference('canvasFocus', {
    ...(storage === undefined ? {} : { storage }),
    legacyAccountScope: scopeKey,
  })
}

/** Persists the switch. False, and nothing written, on a non-boolean or a storage error. */
export function writeCanvasFocus(on, { storage, scopeKey = '' } = {}) {
  if (typeof on !== 'boolean') return false
  return setPreference('canvasFocus', on, {
    ...(storage === undefined ? {} : { storage }),
    legacyAccountScope: scopeKey,
  })
}

/** Alt+Shift+F, read by physical key so macOS Option characters still match. */
export function isCanvasFocusShortcut(event) {
  return !!event && event.altKey === true && event.shiftKey === true && !event.ctrlKey && !event.metaKey
    && !event.repeat && !event.isComposing && (event.code === 'KeyF' || event.key === 'F' || event.key === 'f')
}

/**
 * Whether an input event means the user started writing a message, which
 * restores the chat. The command bar takes CAD commands too, so a single
 * token (LINE, MOVE, 12,4) keeps focus; a second word is a message. Any
 * conversation composer restores at once.
 */
export function startsMessage(target) {
  if (!target || typeof target.closest !== 'function') return false
  if (target.closest('.converse-card') && (target.tagName === 'TEXTAREA' || target.isContentEditable)) return true
  if (target.getAttribute?.('data-testid') !== 'command-bar') return false
  const value = typeof target.value === 'string' ? target.value.trim() : ''
  return /\S\s+\S/.test(value) && !value.startsWith('/')
}

/**
 * [focused, setFocused, toggle]. `enabled` false (a profile without a drawing
 * canvas) reads as off and ignores the shortcut, but keeps the stored choice.
 */
export default function useCanvasFocus({ enabled = true, scopeKey = '', storage } = {}) {
  const storageOptions = storage === undefined ? {} : { storage }
  const [state, setState] = useState(() => ({ scopeKey, on: readCanvasFocus({ ...storageOptions, scopeKey }) }))
  const current = state.scopeKey === scopeKey ? state : { scopeKey, on: readCanvasFocus({ ...storageOptions, scopeKey }) }
  if (current !== state) setState(current)
  const focused = enabled && current.on
  const storageRef = useRef(storageOptions)
  storageRef.current = storageOptions
  const setFocused = useCallback((on) => {
    setState((previous) => {
      const base = previous.scopeKey === scopeKey ? previous.on : readCanvasFocus({ ...storageRef.current, scopeKey })
      const next = typeof on === 'function' ? !!on(base) : !!on
      if (next !== base) writeCanvasFocus(next, { ...storageRef.current, scopeKey })
      return previous.scopeKey === scopeKey && previous.on === next ? previous : { scopeKey, on: next }
    })
  }, [scopeKey])
  const toggle = useCallback(() => setFocused((on) => !on), [setFocused])
  useEffect(() => {
    if (storage !== undefined) return undefined
    return subscribePreferences('canvasFocus', () => {
      setState((previous) => {
        const next = readCanvasFocus({ ...storageRef.current, scopeKey })
        return previous.scopeKey === scopeKey && previous.on === next ? previous : { scopeKey, on: next }
      })
    })
  }, [scopeKey, storage])
  useEffect(() => {
    if (!enabled || typeof document === 'undefined') return undefined
    const onKeyDown = (event) => {
      if (!isCanvasFocusShortcut(event)) return
      event.preventDefault()
      toggle()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [enabled, toggle])
  useEffect(() => {
    if (!focused || typeof document === 'undefined') return undefined
    const onInput = (event) => { if (startsMessage(event.target)) setFocused(false) }
    document.addEventListener('input', onInput, true)
    return () => document.removeEventListener('input', onInput, true)
  }, [focused, setFocused])
  return [focused, setFocused, toggle]
}
