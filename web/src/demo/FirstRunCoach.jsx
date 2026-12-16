import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { shouldOfferCoach } from './tourEntry.js'
import { modChord } from '../lib/keys.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import {
  isCoachDismissed,
  resolveHelpUserScope,
  writeCoachStatus,
} from '../lib/helpPreferences.js'
import './coach.css'

// HP-01: stage first-run coach mark (signed-out /try visitor hint).
// HLP-02: Full Studio three-act first-run coach (mode="studio").
//
// Stage mode stays additive-only and never touches the ?demo=tour walkthrough.
// Full Studio mode walks a new signed-in user through the first three acts
// once, skippable at every step, persisted per user through helpPreferences,
// and positioned dynamically so it never covers the control it points at.
const STORAGE_KEY = 'leaf.coach.dismissed.v1'

export const STUDIO_COACH_ACTS = Object.freeze([
  Object.freeze({
    id: 'project',
    title: 'Open or create a project',
    body: 'Pick an existing project or start a new one here.',
    selectors: ['.proj', '[aria-label="Workspace projects"]', '[aria-label="Create your workspace"]', '.doc-tab-start'],
  }),
  Object.freeze({
    id: 'assistant',
    title: 'Ask the assistant',
    body: 'Describe what you want in plain English in the command bar.',
    selectors: ['[data-tour="command-bar"]', '.bar', '[aria-label="Command bar"]'],
  }),
  Object.freeze({
    id: 'drawing',
    title: 'Open a drawing',
    body: 'Upload a DWG or DXF file, or open a drawing from the toolbar.',
    selectors: ['.drawing-upload', '.doc-tab-add', '.viewer-toolbar'],
  }),
])

const DEFAULT_CARD_WIDTH = 300
const DEFAULT_CARD_HEIGHT = 156

export function rectsOverlap(a, b) {
  if (!a || !b) return false
  const aRight = a.right ?? (a.left + (a.width || 0))
  const aBottom = a.bottom ?? (a.top + (a.height || 0))
  const bRight = b.right ?? (b.left + (b.width || 0))
  const bBottom = b.bottom ?? (b.top + (b.height || 0))
  if (aRight <= a.left || aBottom <= a.top || bRight <= b.left || bBottom <= b.top) return false
  return a.left < bRight && aRight > b.left && a.top < bBottom && aBottom > b.top
}

function clamp(value, min, max) {
  if (max < min) return min
  return Math.max(min, Math.min(max, value))
}

function normalizeRect(rect, vw, vh) {
  if (!rect) return null
  const left = clamp(Number(rect.left) || 0, 0, vw)
  const top = clamp(Number(rect.top) || 0, 0, vh)
  const rawRight = rect.right != null ? Number(rect.right) : (Number(rect.left) || 0) + (Number(rect.width) || 0)
  const rawBottom = rect.bottom != null ? Number(rect.bottom) : (Number(rect.top) || 0) + (Number(rect.height) || 0)
  const right = clamp(rawRight, 0, vw)
  const bottom = clamp(rawBottom, 0, vh)
  const width = right - left
  const height = bottom - top
  if (width <= 0 || height <= 0) return null
  return { left, top, right, bottom, width, height }
}

function computeStripCandidate(t, w, h, vw, vh, gap, margin) {
  const fullW = vw - margin * 2
  const fullH = vh - margin * 2
  const strips = [
    {
      placement: 'below',
      availW: fullW,
      availH: vh - margin - (t.bottom + gap),
      make: (cw, ch) => ({ left: clamp(t.left, margin, vw - margin - cw), top: t.bottom + gap, width: cw, height: ch }),
    },
    {
      placement: 'above',
      availW: fullW,
      availH: (t.top - gap) - margin,
      make: (cw, ch) => ({ left: clamp(t.left, margin, vw - margin - cw), top: t.top - gap - ch, width: cw, height: ch }),
    },
    {
      placement: 'right',
      availW: vw - margin - (t.right + gap),
      availH: fullH,
      make: (cw, ch) => ({ left: t.right + gap, top: clamp(t.top, margin, vh - margin - ch), width: cw, height: ch }),
    },
    {
      placement: 'left',
      availW: (t.left - gap) - margin,
      availH: fullH,
      make: (cw, ch) => ({ left: t.left - gap - cw, top: clamp(t.top, margin, vh - margin - ch), width: cw, height: ch }),
    },
  ]

  let best = null
  let bestArea = 0
  for (const strip of strips) {
    const availW = Math.floor(strip.availW)
    const availH = Math.floor(strip.availH)
    if (availW <= 0 || availH <= 0) continue
    const cw = Math.min(w, availW)
    const ch = Math.min(h, availH)
    const box = strip.make(cw, ch)
    if (rectsOverlap(box, t)) continue
    const area = cw * ch
    if (area > bestArea) {
      bestArea = area
      best = {
        placement: strip.placement,
        left: Math.round(box.left),
        top: Math.round(box.top),
        width: Math.round(cw),
        height: Math.round(ch),
        maxWidth: Math.round(cw),
        maxHeight: Math.round(ch),
      }
    }
  }
  return best
}

/**
 * Pure placement calculator for the Full Studio coach card.
 * Guarantees the returned box never overlaps `targetRect`.
 */
export function computeCoachPlacement(
  targetRect,
  cardSize = {},
  viewport = {},
  { gap = 12, margin = 12 } = {},
) {
  const vw = Math.max(240, Number(viewport.width) || 1280)
  const vh = Math.max(240, Number(viewport.height) || 800)
  const w = Math.min(Number(cardSize.width) || DEFAULT_CARD_WIDTH, Math.max(180, vw - margin * 2))
  const h = Math.min(Number(cardSize.height) || DEFAULT_CARD_HEIGHT, Math.max(100, vh - margin * 2))
  const t = normalizeRect(targetRect, vw, vh)

  if (!t) {
    const left = Math.round(clamp(vw - w - margin, margin, vw - w - margin))
    const top = Math.round(clamp(vh - h - 72, margin, vh - h - margin))
    return { placement: 'corner', left, top, width: Math.round(w), height: Math.round(h), maxWidth: Math.round(w), maxHeight: Math.round(vh - margin * 2) }
  }

  const candidates = [
    { placement: 'below', left: clamp(t.left, margin, vw - margin - w), top: t.bottom + gap },
    { placement: 'above', left: clamp(t.left, margin, vw - margin - w), top: t.top - gap - h },
    { placement: 'right', left: t.right + gap, top: clamp(t.top, margin, vh - margin - h) },
    { placement: 'left', left: t.left - gap - w, top: clamp(t.top, margin, vh - margin - h) },
  ]

  for (const c of candidates) {
    const box = { left: c.left, top: c.top, width: w, height: h }
    const fits = box.left >= margin
      && box.top >= margin
      && box.left + box.width <= vw - margin
      && box.top + box.height <= vh - margin
    if (fits && !rectsOverlap(box, t)) {
      return {
        placement: c.placement,
        left: Math.round(box.left),
        top: Math.round(box.top),
        width: Math.round(w),
        height: Math.round(h),
        maxWidth: Math.round(w),
        maxHeight: Math.round(vh - margin * 2),
      }
    }
  }

  const tight = computeStripCandidate(t, w, h, vw, vh, gap, margin)
    || computeStripCandidate(t, w, h, vw, vh, 2, 4)
  if (tight) return tight

  return { placement: 'hidden', left: 0, top: 0, width: 0, height: 0, maxWidth: 0, maxHeight: 0 }
}

export function resolveCoachTarget(selectors) {
  if (typeof document === 'undefined' || !Array.isArray(selectors)) return null
  for (const selector of selectors) {
    let nodes
    try {
      nodes = document.querySelectorAll(selector)
    } catch {
      continue
    }
    for (const el of nodes) {
      if (!(el instanceof Element)) continue
      if (el.closest('.coach-root, .studio-coach-card, [hidden], [inert], [aria-hidden="true"]')) continue
      const rect = el.getBoundingClientRect()
      if (rect.width > 0 && rect.height > 0) return { element: el, rect }
    }
  }
  return null
}

function readDismissed() {
  try {
    return globalThis.localStorage?.getItem(STORAGE_KEY) === '1'
  } catch {
    return false
  }
}

function writeDismissed() {
  try {
    globalThis.localStorage?.setItem(STORAGE_KEY, '1')
  } catch {
    // Storage unavailable (private mode, disabled): the coach re-offers next load.
  }
}

// At <=1023px landing.css hands the whole bottom half to the rails, so there
// is no placement for the stage card (coach.css hides it as a belt).
const SMALL_VIEWPORT_QUERY = '(max-width: 1023px)'

function useSmallViewport() {
  const [small, setSmall] = useState(() =>
    typeof window !== 'undefined' && window.matchMedia?.(SMALL_VIEWPORT_QUERY)?.matches === true)
  useEffect(() => {
    const mql = typeof window !== 'undefined' ? window.matchMedia?.(SMALL_VIEWPORT_QUERY) : null
    if (!mql) return undefined
    const onChange = (event) => setSmall(event.matches)
    mql.addEventListener?.('change', onChange)
    return () => mql.removeEventListener?.('change', onChange)
  }, [])
  return small
}

function StageFirstRunCoach({ signedIn = false, active = true, sceneActive = true }) {
  const [dismissed, setDismissed] = useState(readDismissed)
  const [sessionHidden, setSessionHidden] = useState(false)
  const [entering, setEntering] = useState(true)
  const smallViewport = useSmallViewport()

  const visible = active && !smallViewport && !sessionHidden && shouldOfferCoach({
    search: typeof window !== 'undefined' ? window.location.search : '',
    dismissed,
    signedIn,
  })

  const dismiss = useCallback(() => {
    writeDismissed()
    setDismissed(true)
  }, [])

  useEffect(() => {
    if (!visible) return undefined
    setEntering(true)
    let second = 0
    const first = requestAnimationFrame(() => {
      second = requestAnimationFrame(() => setEntering(false))
    })
    return () => { cancelAnimationFrame(first); if (second) cancelAnimationFrame(second) }
  }, [visible])

  useEscapeOwner('first-run-coach', visible && sceneActive, dismiss, { layer: 'proposal' })

  useEffect(() => {
    if (!visible || !sceneActive) return undefined
    const onPointerDown = (event) => {
      if (!(event.target instanceof Element) || !event.target.closest('.coach-root')) {
        setSessionHidden(true)
      }
    }
    document.addEventListener('pointerdown', onPointerDown, true)
    return () => document.removeEventListener('pointerdown', onPointerDown, true)
  }, [visible, sceneActive])

  if (!visible) return null

  return (
    <div
      className="coach-root"
      role="dialog"
      aria-label="Try the command bar"
      data-testid="first-run-coach"
      data-cast="tool"
      data-entering={entering ? '' : undefined}
      inert={sceneActive ? undefined : ''}
      aria-hidden={sceneActive ? undefined : 'true'}
      style={{ '--rank': 4 }}
    >
      <div className="coach-card">
        <div className="coach-title">Type a request, or use a keycap</div>
        <p className="coach-body">
          The command bar turns plain English into a reviewed drawing change. A few keys get you there faster.
        </p>
        <div className="coach-keys">
          <span className="key hot" title="Focus the command bar">{modChord('K')}</span>
          <span className="coach-key-label">focus the bar</span>
          <span className="key hot" title="Dismiss a proposal or panel">Esc</span>
          <span className="coach-key-label">back out</span>
        </div>
        <div className="coach-actions">
          <button type="button" className="chip-act" onClick={dismiss} data-testid="first-run-coach-dismiss">
            Got it
          </button>
        </div>
      </div>
    </div>
  )
}

function StudioFirstRunCoach({
  active = true,
  userScope = null,
  storage,
  hasProject = false,
  hasAskedAssistant = false,
  hasDrawing = false,
  acts = STUDIO_COACH_ACTS,
  onSkip,
  onComplete,
}) {
  const resolvedScope = resolveHelpUserScope(userScope, storage)
  const [closedState, setClosedState] = useState(() => ({
    scope: resolvedScope,
    closed: !resolvedScope || isCoachDismissed(resolvedScope, storage),
  }))
  const [stepIndex, setStepIndex] = useState(0)
  const [layout, setLayout] = useState(null)
  const cardRef = useRef(null)
  const prevActsRef = useRef({ scope: resolvedScope, hasProject, hasAskedAssistant, hasDrawing })

  const closed = closedState.scope === resolvedScope
    ? closedState.closed
    : (!resolvedScope || isCoachDismissed(resolvedScope, storage))

  useEffect(() => {
    const dismissed = !resolvedScope || isCoachDismissed(resolvedScope, storage)
    setClosedState({ scope: resolvedScope, closed: dismissed })
    setStepIndex(0)
    prevActsRef.current = { scope: resolvedScope, hasProject, hasAskedAssistant, hasDrawing }
  }, [resolvedScope, storage])

  const stepList = Array.isArray(acts) && acts.length > 0 ? acts : STUDIO_COACH_ACTS
  const currentIndex = Math.min(stepIndex, stepList.length - 1)
  const step = stepList[currentIndex]
  const visible = Boolean(active && resolvedScope && !closed && step)

  const skip = useCallback(() => {
    if (resolvedScope) writeCoachStatus(resolvedScope, 'skipped', storage)
    setClosedState({ scope: resolvedScope, closed: true })
    onSkip?.(step?.id)
  }, [resolvedScope, storage, onSkip, step?.id])

  const complete = useCallback(() => {
    if (resolvedScope) writeCoachStatus(resolvedScope, 'completed', storage)
    setClosedState({ scope: resolvedScope, closed: true })
    onComplete?.()
  }, [resolvedScope, storage, onComplete])

  const next = useCallback(() => {
    if (currentIndex + 1 >= stepList.length) {
      complete()
    } else {
      setStepIndex(currentIndex + 1)
    }
  }, [currentIndex, stepList.length, complete])

  // Auto-advance when the user completes the current act live.
  useEffect(() => {
    const prev = prevActsRef.current
    prevActsRef.current = { scope: resolvedScope, hasProject, hasAskedAssistant, hasDrawing }
    if (!visible || prev.scope !== resolvedScope) return
    if (step?.id === 'project' && !prev.hasProject && hasProject) {
      setStepIndex((idx) => Math.min(idx + 1, stepList.length - 1))
    } else if (step?.id === 'assistant' && !prev.hasAskedAssistant && hasAskedAssistant) {
      setStepIndex((idx) => Math.min(idx + 1, stepList.length - 1))
    } else if (step?.id === 'drawing' && !prev.hasDrawing && hasDrawing) {
      complete()
    }
  }, [visible, resolvedScope, step?.id, hasProject, hasAskedAssistant, hasDrawing, stepList.length, complete])

  useEscapeOwner('first-run-coach', visible, skip, { layer: 'proposal' })

  const reposition = useCallback(() => {
    if (!visible || !step) return
    const target = resolveCoachTarget(step.selectors)
    const cardRect = cardRef.current?.getBoundingClientRect?.()
    const cardSize = {
      width: cardRect?.width > 0 ? cardRect.width : DEFAULT_CARD_WIDTH,
      height: cardRect?.height > 0 ? cardRect.height : DEFAULT_CARD_HEIGHT,
    }
    const viewport = {
      width: typeof window !== 'undefined' ? window.innerWidth : 1280,
      height: typeof window !== 'undefined' ? window.innerHeight : 800,
    }
    const placement = computeCoachPlacement(target?.rect || null, cardSize, viewport)
    setLayout({
      placement,
      targetRect: target?.rect
        ? {
            left: Math.round(target.rect.left),
            top: Math.round(target.rect.top),
            width: Math.round(target.rect.width),
            height: Math.round(target.rect.height),
          }
        : null,
    })
  }, [visible, step])

  useLayoutEffect(() => {
    if (!visible) return undefined
    reposition()
    if (typeof window === 'undefined') return undefined
    const onFrame = () => reposition()
    window.addEventListener('resize', onFrame)
    window.addEventListener('scroll', onFrame, true)
    let observer = null
    if (typeof ResizeObserver === 'function' && cardRef.current) {
      observer = new ResizeObserver(onFrame)
      observer.observe(cardRef.current)
    }
    return () => {
      window.removeEventListener('resize', onFrame)
      window.removeEventListener('scroll', onFrame, true)
      observer?.disconnect()
    }
  }, [visible, reposition])

  if (!visible) return null
  const placement = layout?.placement || computeCoachPlacement(null)
  if (placement.placement === 'hidden') return null

  const isLast = currentIndex === stepList.length - 1
  const targetRect = layout?.targetRect

  return (
    <>
      {targetRect && (
        <div
          className="studio-coach-ring"
          aria-hidden="true"
          data-testid="first-run-coach-ring"
          style={{
            left: targetRect.left - 4,
            top: targetRect.top - 4,
            width: targetRect.width + 8,
            height: targetRect.height + 8,
          }}
        />
      )}
      <div
        ref={cardRef}
        className="studio-coach-card"
        role="dialog"
        aria-modal="false"
        aria-labelledby="studio-coach-title"
        data-testid="first-run-coach"
        data-coach-step={step.id}
        data-placement={placement.placement}
        style={{
          left: placement.left,
          top: placement.top,
          maxWidth: placement.maxWidth,
          maxHeight: placement.maxHeight,
        }}
      >
        <div className="studio-coach-kicker">
          Step {currentIndex + 1} of {stepList.length}
        </div>
        <div id="studio-coach-title" className="coach-title">{step.title}</div>
        <p className="coach-body">{step.body}</p>
        <div className="studio-coach-actions">
          <button
            type="button"
            className="chip-neutral"
            onClick={skip}
            data-testid="first-run-coach-skip"
          >
            Skip
          </button>
          {isLast ? (
            <button
              type="button"
              className="chip-act"
              onClick={complete}
              data-testid="first-run-coach-done"
            >
              Done
            </button>
          ) : (
            <button
              type="button"
              className="chip-act"
              onClick={next}
              data-testid="first-run-coach-next"
            >
              Next
            </button>
          )}
        </div>
      </div>
    </>
  )
}

export default function FirstRunCoach(props) {
  if (props?.mode === 'studio') return <StudioFirstRunCoach {...props} />
  return <StageFirstRunCoach {...props} />
}
