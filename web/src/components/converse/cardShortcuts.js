// Shared keyboard shortcut registry for inline converse cards (KEY-07 / AI-09).
//
// QuestionCard registers as kind 'question' (digits 1 to 9 pick an option on
// the newest unanswered visible card when focus is outside text fields and the
// single-key shortcuts preference is enabled).
//
// PlanCard registers as kind 'plan' (Mod+Enter approves the newest pending
// visible plan card; Mod+Enter is a modified chord, never gated by the
// single-key shortcuts switch).
//
// Mirrors useEscapeOwner.js: one window capture-phase listener attaches only
// while at least one card is active, and detaches when none are active.

import { useLayoutEffect, useRef, useState } from 'react'
import { isCompositionKey } from '../../lib/keyComposition.js'
import { readSingleKeyShortcuts } from '../../lib/singleKeyPreference.js'

const NON_TEXT_INPUT_TYPES = new Set([
  'button',
  'submit',
  'reset',
  'checkbox',
  'radio',
  'file',
  'image',
])

const TEXT_ROLE_SELECTOR = [
  '[contenteditable="true"]',
  '[contenteditable=""]',
  '[role="textbox"]',
  '[role="combobox"]',
  '[role="searchbox"]',
  '[role="spinbutton"]',
  '.cad-cmdline-input',
  '.cad-prompt-input',
].join(', ')

export function isTextInputTarget(el) {
  if (!el || typeof el !== 'object') return false
  if (el.isContentEditable) return true
  const tag = String(el.tagName || '').toUpperCase()
  if (tag === 'TEXTAREA' || tag === 'SELECT') return true
  if (tag === 'INPUT') {
    const type = String(el.type || 'text').toLowerCase()
    return !NON_TEXT_INPUT_TYPES.has(type)
  }
  if (typeof el.closest === 'function' && el.closest(TEXT_ROLE_SELECTOR)) {
    return true
  }
  return false
}

function hasBlockingTextFocus(target, activeElement) {
  for (const el of [target, activeElement]) {
    if (!isTextInputTarget(el)) continue
    // Never approve a plan while focus is in an inline card input/textarea
    // (such as PlanCard's feedback box or QuestionCard's Other input).
    if (typeof el.closest === 'function' && el.closest('.inline-authoring')) return true
    if (typeof el.value === 'string' && el.value.trim().length > 0) return true
    if (el.isContentEditable && String(el.textContent || '').trim().length > 0) return true
  }
  return false
}

function isCardVisible(node) {
  if (!node || typeof node !== 'object') return false
  if (typeof node.isConnected === 'boolean' && !node.isConnected) return false
  if (typeof node.closest === 'function' && node.closest('[hidden], [inert], [aria-hidden="true"]')) {
    return false
  }
  if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
    const style = window.getComputedStyle(node)
    if (style.display === 'none' || style.visibility === 'hidden') return false
  }
  if (typeof document !== 'undefined') {
    const dialogs = document.querySelectorAll('dialog[open]')
    for (const dialog of dialogs) {
      if (typeof dialog.contains === 'function' && !dialog.contains(node)) return false
    }
  }
  return true
}

// True when entry `a` appears after entry `b` in document order (newer card).
function isAfter(a, b) {
  const na = a.nodeRef?.current
  const nb = b.nodeRef?.current
  if (na && nb && na !== nb && typeof na.compareDocumentPosition === 'function') {
    const pos = na.compareDocumentPosition(nb)
    if (pos & 2) return true // nb precedes na
    if (pos & 4) return false // nb follows na
  }
  return a.seq > b.seq
}

const entries = []
let seqCounter = 0
let listening = false

function newestEntry(kind) {
  let best = null
  for (const entry of entries) {
    if (entry.kind !== kind) continue
    const node = entry.nodeRef?.current
    if (node && !isCardVisible(node)) continue
    if (!best || isAfter(entry, best)) best = entry
  }
  return best
}

function notifyWinners() {
  const questionWinner = newestEntry('question')
  const planWinner = newestEntry('plan')
  for (const entry of entries) {
    const next = entry === questionWinner || entry === planWinner
    if (entry.isWinner !== next) {
      entry.isWinner = next
      entry.setWinner(next)
    }
  }
}

function onWindowKeyDown(event) {
  if (!event || event.defaultPrevented || isCompositionKey(event)) return

  // Mod+Enter approves the newest pending PlanCard.
  // Modified chords are not single-key shortcuts and ignore the single-key off switch.
  if (
    event.key === 'Enter'
    && (event.metaKey || event.ctrlKey)
    && !event.altKey
    && !event.shiftKey
  ) {
    if (event.repeat) return
    const activeEl = typeof document !== 'undefined' ? document.activeElement : null
    if (hasBlockingTextFocus(event.target, activeEl)) return
    const winner = newestEntry('plan')
    if (!winner) return
    const handled = winner.handlerRef.current?.(event)
    if (handled !== false) {
      event.preventDefault()
      event.stopPropagation()
    }
    return
  }

  // Bare digits 1 to 9 pick an option on the newest unanswered QuestionCard.
  // Respects the single-key shortcuts off switch and never fires in a text field.
  if (
    !event.metaKey
    && !event.ctrlKey
    && !event.altKey
    && !event.shiftKey
    && typeof event.key === 'string'
    && /^[1-9]$/.test(event.key)
  ) {
    if (event.repeat) return
    const activeEl = typeof document !== 'undefined' ? document.activeElement : null
    if (isTextInputTarget(event.target) || isTextInputTarget(activeEl)) return
    if (!readSingleKeyShortcuts()) return
    const winner = newestEntry('question')
    if (!winner) return
    const digit = Number(event.key)
    const handled = winner.handlerRef.current?.(digit, event)
    if (handled) {
      event.preventDefault()
      event.stopPropagation()
    }
  }
}

function syncListener() {
  if (typeof window === 'undefined') return
  if (entries.length > 0 && !listening) {
    window.addEventListener('keydown', onWindowKeyDown, true)
    listening = true
  } else if (entries.length === 0 && listening) {
    window.removeEventListener('keydown', onWindowKeyDown, true)
    listening = false
  }
}

/**
 * Register a converse card as a keyboard shortcut candidate while `active` is true.
 * Returns true while this card is the newest visible active card of its kind.
 */
export function useCardShortcut(kind, active, nodeRef, onTrigger) {
  const [winner, setWinner] = useState(false)
  const handlerRef = useRef(onTrigger)
  handlerRef.current = onTrigger
  const entryRef = useRef(null)
  if (!entryRef.current) {
    entryRef.current = {
      kind,
      seq: 0,
      nodeRef,
      handlerRef,
      setWinner,
      isWinner: false,
    }
  }
  const entry = entryRef.current
  entry.kind = kind
  entry.nodeRef = nodeRef
  entry.setWinner = setWinner

  useLayoutEffect(() => {
    if (!active) {
      if (entry.isWinner) {
        entry.isWinner = false
        setWinner(false)
      }
      return undefined
    }
    entry.seq = ++seqCounter
    entries.push(entry)
    syncListener()
    notifyWinners()
    return () => {
      const idx = entries.indexOf(entry)
      if (idx >= 0) entries.splice(idx, 1)
      entry.isWinner = false
      syncListener()
      notifyWinners()
    }
  }, [active, entry])

  return active && winner
}
