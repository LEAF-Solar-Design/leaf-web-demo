import { useCallback, useEffect, useRef, useState } from 'react'
import { get as getPreference, set as setPreference, subscribe as subscribePreferences } from '../lib/preferences.js'
import './authoringGuideDock.css'

// Non-blocking guided exploration dock for the authoring demo profile
// (?profile=authoring). Fixed bottom-right, no backdrop, no focus trap: the
// evaluator can use the canvas, layers, chat and command bar at every step.
// State persists in localStorage; every storage call fails closed (private
// mode, SSR, jsdom) to the in-memory default.

export const GUIDE_STORAGE_KEY = 'leaf.studioAuthoringGuide.v1'
export const EXAMPLE_PROMPT = 'build a tool that highlights panels within 60 inches of the roof edge'
const NARROW_QUERY = '(max-width: 640px)'

export const GUIDE_STEPS = [
  {
    title: 'Open or upload a drawing',
    short: 'Open a drawing',
    hint: 'Download the starter solar rooftop DXF to upload yourself, or jump straight into the sample drawing.',
  },
  {
    title: 'Explore the CAD canvas & properties',
    short: 'Explore the CAD canvas',
    hint: 'Pan, zoom, toggle layers, or click any solar panel or roof edge to inspect its geometry.',
  },
  {
    title: 'Describe a custom CAD tool in chat',
    short: 'Describe a tool in chat',
    hint: 'Tell Leaf Automation Studio what tool you want in plain English, review the plan card, and approve the build.',
  },
  {
    title: 'Run your tool on the drawing',
    short: 'Run your tool',
    hint: 'Type / in the command bar, pick a tool, and run it live on the open drawing.',
  },
  {
    title: 'Inspect versioned edits & undo safely',
    short: 'Inspect edits & undo',
    hint: 'Every drawing edit creates a new version, so you can compare results or undo in one click.',
  },
]
const STEP_COUNT = GUIDE_STEPS.length

function clampStep(value) {
  const n = Number.isInteger(value) ? value : 1
  return Math.min(STEP_COUNT, Math.max(1, n))
}

function readStored() {
  return getPreference('authoringGuide')
}

function writeStored(state) {
  setPreference('authoringGuide', state)
}

function guideParam() {
  try {
    const value = new URLSearchParams(window.location.search).get('guide')
    return value === '1' || value === '0' ? value : null
  } catch {
    return null
  }
}

function isNarrow() {
  try {
    return typeof window.matchMedia === 'function' && window.matchMedia(NARROW_QUERY).matches
  } catch {
    return false
  }
}

function storedState() {
  return readStored() || { step: 1, collapsed: isNarrow(), completed: [] }
}

function initialState() {
  const base = storedState()
  const param = guideParam()
  if (param === '1') return { ...base, collapsed: false }
  if (param === '0') return { ...base, collapsed: true }
  return base
}

function sameGuideState(a, b) {
  if (a === b) return true
  if (!a || !b) return false
  return a.step === b.step
    && a.collapsed === b.collapsed
    && a.completed.length === b.completed.length
    && a.completed.every((step, index) => step === b.completed[index])
}

function focusFirst(selectors) {
  for (const selector of selectors) {
    const el = document.querySelector(selector)
    if (el) {
      el.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
      el.focus?.({ preventScroll: true })
      return true
    }
  }
  return false
}

const CANVAS_SELECTORS = ['.viewer-canvas', '.viewer-canvas canvas', 'canvas']
const COMMAND_SELECTORS = ['[aria-label="Command"]', '.bar input', '.bar textarea']
const CHAT_SELECTORS = ['textarea[aria-label*="hat" i]', '.composer textarea', '.chat textarea', ...COMMAND_SELECTORS]

function focusCanvas() {
  const canvas = document.querySelector('.viewer-canvas')
  if (canvas && !canvas.hasAttribute('tabindex')) canvas.setAttribute('tabindex', '-1')
  return focusFirst(CANVAS_SELECTORS)
}

export default function AuthoringGuideDock({ active = false, hasDrawing = false, onOpenSample, onPrefillPrompt }) {
  const [state, setState] = useState(initialState)
  const { step, collapsed, completed } = state
  const persistedStateRef = useRef(state)

  useEffect(() => {
    if (sameGuideState(state, persistedStateRef.current)) return
    persistedStateRef.current = state
    writeStored(state)
  }, [state])

  useEffect(() => subscribePreferences('authoringGuide', (event) => {
    if (event?.reason !== 'reset' && event?.reason !== 'signout' && event?.reason !== 'scope') return
    const next = storedState()
    persistedStateRef.current = next
    setState((current) => (sameGuideState(current, next) ? current : next))
  }), [])

  useEffect(() => {
    if (!hasDrawing) return
    setState((s) => (s.completed.includes(1) ? s : { ...s, completed: [...s.completed, 1] }))
  }, [hasDrawing])

  const goTo = useCallback((target) => {
    setState((s) => {
      const next = clampStep(target)
      const done = next > s.step && !s.completed.includes(s.step) ? [...s.completed, s.step] : s.completed
      return { ...s, step: next, completed: done, collapsed: false }
    })
  }, [])

  const setCollapsed = useCallback((value) => setState((s) => ({ ...s, collapsed: value })), [])

  const finish = useCallback(() => {
    setState((s) => ({ ...s, collapsed: true, completed: s.completed.includes(STEP_COUNT) ? s.completed : [...s.completed, STEP_COUNT] }))
  }, [])

  const restart = useCallback(() => setState({ step: 1, collapsed: false, completed: hasDrawing ? [1] : [] }), [hasDrawing])

  const returnToCanvas = useCallback(() => {
    // Close open menus the way their own Escape handlers expect, then focus the drawing.
    document.activeElement?.dispatchEvent?.(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    focusCanvas()
  }, [])

  const tryExample = useCallback(() => {
    if (typeof onPrefillPrompt === 'function') onPrefillPrompt(EXAMPLE_PROMPT)
    focusFirst(CHAT_SELECTORS)
  }, [onPrefillPrompt])

  if (!active) return null

  const current = GUIDE_STEPS[step - 1]
  const nextStep = step < STEP_COUNT ? GUIDE_STEPS[step] : null

  if (collapsed) {
    return (
      <button type="button" className="authoring-guide-pill" aria-label={`Guided demo, step ${step} of ${STEP_COUNT}. Expand the guide`}
        onClick={() => setCollapsed(false)}>
        Guided demo · Step {step}/{STEP_COUNT} · Next
      </button>
    )
  }

  const stepReady = step === 1 && (hasDrawing || completed.includes(1))

  return (
    <aside className="authoring-guide-dock" aria-labelledby="authoring-guide-title">
      <header className="authoring-guide-head">
        <span className="authoring-guide-kicker">Guided demo · Step {step}/{STEP_COUNT}</span>
        <button type="button" className="authoring-guide-icon" aria-label="Minimize guide" onClick={() => setCollapsed(true)}>▾</button>
      </header>
      <h2 id="authoring-guide-title" className="authoring-guide-title">Step {step}: {current.title}</h2>
      <p className="authoring-guide-hint">{current.hint}</p>

      <div className="authoring-guide-actions">
        {step === 1 && <>
          <a className="authoring-guide-link" href="/sample.dxf" download="leaf-starter-rooftop.dxf">Download starter CAD (.dxf)</a>
          <button type="button" className="authoring-guide-secondary" onClick={() => onOpenSample?.()}>Open sample drawing</button>
        </>}
        {step === 2 && <button type="button" className="authoring-guide-secondary" onClick={focusCanvas}>Focus drawing</button>}
        {step === 3 && <button type="button" className="authoring-guide-secondary" onClick={tryExample}>Try example prompt</button>}
        {step === 4 && <button type="button" className="authoring-guide-secondary" onClick={() => focusFirst(COMMAND_SELECTORS)}>Focus command bar</button>}
      </div>

      {nextStep ? (
        <button type="button" className={`authoring-guide-primary${stepReady ? ' is-ready' : ''}`} onClick={() => goTo(step + 1)}>
          {stepReady ? `Ready? Next: ${nextStep.short}` : `I'm done exploring → Next: ${nextStep.short}`}
        </button>
      ) : (
        <div className="authoring-guide-finish">
          <button type="button" className="authoring-guide-primary" onClick={finish}>Done, keep exploring</button>
          <button type="button" className="authoring-guide-secondary" onClick={restart}>Restart guide</button>
        </div>
      )}

      <footer className="authoring-guide-foot">
        <nav className="authoring-guide-dots" aria-label="Guide steps">
          {GUIDE_STEPS.map((s, i) => {
            const n = i + 1
            const cls = ['authoring-guide-dot', n === step ? 'is-current' : '', completed.includes(n) ? 'is-done' : ''].filter(Boolean).join(' ')
            return (
              <button key={n} type="button" className={cls} aria-label={`Go to step ${n}: ${s.title}`}
                aria-current={n === step ? 'step' : undefined} onClick={() => goTo(n)}>{n}</button>
            )
          })}
        </nav>
        <div className="authoring-guide-safety">
          {step > 1 && <button type="button" className="authoring-guide-text" onClick={() => goTo(step - 1)}>Back</button>}
          <button type="button" className="authoring-guide-text" onClick={returnToCanvas}>Return to canvas</button>
        </div>
      </footer>
    </aside>
  )
}
