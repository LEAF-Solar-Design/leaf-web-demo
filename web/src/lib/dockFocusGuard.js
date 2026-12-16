// Focus visibility guard for docked and floating Studio panels (A11-03).
// When keyboard or programmatic focus lands on an element covered by a dock,
// floating panel or minimized tray, scrolls the focused element clear of the
// occluder first and, if still covered by a float, moves the float out of the way.

export function rectsOverlap(a, b, tolerance = 0) {
  if (!a || !b) return false
  if (a.width <= 0 || a.height <= 0 || b.width <= 0 || b.height <= 0) return false
  return (
    a.left < b.right - tolerance
    && a.right > b.left + tolerance
    && a.top < b.bottom - tolerance
    && a.bottom > b.top + tolerance
  )
}

export function intersectionArea(a, b) {
  if (!a || !b) return 0
  const x = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left))
  const y = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top))
  return x * y
}

export function clampFloatPosition(x, y, width, height, viewportWidth, viewportHeight, margin = 12) {
  const vw = Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 1280
  const vh = Number.isFinite(viewportHeight) && viewportHeight > 0 ? viewportHeight : 800
  const maxX = Math.max(margin, vw - width - margin)
  const maxY = Math.max(margin, vh - height - margin)
  return {
    x: Math.round(Math.max(margin, Math.min(maxX, x))),
    y: Math.round(Math.max(margin, Math.min(maxY, y))),
  }
}

export function computeUnoccludedFloatPosition({
  focusRect,
  panelRect,
  viewportWidth,
  viewportHeight,
  margin = 12,
}) {
  const width = Math.max(1, panelRect.width || 360)
  const height = Math.max(1, panelRect.height || 320)
  const curX = Number.isFinite(panelRect.left) ? panelRect.left : margin
  const curY = Number.isFinite(panelRect.top) ? panelRect.top : margin
  const vw = Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 1280
  const vh = Number.isFinite(viewportHeight) && viewportHeight > 0 ? viewportHeight : 800
  const maxX = Math.max(margin, vw - width - margin)
  const maxY = Math.max(margin, vh - height - margin)

  const rawCandidates = [
    { x: focusRect.left - width - margin, y: curY },
    { x: focusRect.right + margin, y: curY },
    { x: curX, y: focusRect.top - height - margin },
    { x: curX, y: focusRect.bottom + margin },
    { x: margin, y: curY },
    { x: maxX, y: curY },
    { x: curX, y: margin },
    { x: curX, y: maxY },
    { x: margin, y: margin },
    { x: maxX, y: margin },
    { x: margin, y: maxY },
    { x: maxX, y: maxY },
  ]

  let best = null
  for (const raw of rawCandidates) {
    const pos = clampFloatPosition(raw.x, raw.y, width, height, vw, vh, margin)
    const candidateRect = {
      left: pos.x,
      top: pos.y,
      right: pos.x + width,
      bottom: pos.y + height,
      width,
      height,
    }
    const overlap = intersectionArea(focusRect, candidateRect)
    const dist = Math.hypot(pos.x - curX, pos.y - curY)
    if (
      !best
      || overlap < best.overlap
      || (overlap === best.overlap && dist < best.dist)
    ) {
      best = { ...pos, overlap, dist }
    }
  }
  return best ? { x: best.x, y: best.y } : clampFloatPosition(curX, curY, width, height, vw, vh, margin)
}

function isScrollableAxis(overflowValue) {
  return overflowValue === 'auto' || overflowValue === 'scroll' || overflowValue === 'overlay'
}

export function findScrollableAncestors(el) {
  const result = []
  if (!el || typeof window === 'undefined') return result
  let node = el.parentElement
  while (node && node !== document.body && node !== document.documentElement) {
    const style = window.getComputedStyle ? window.getComputedStyle(node) : null
    const canY = node.scrollHeight > node.clientHeight + 1
      && (!style || isScrollableAxis(style.overflowY))
    const canX = node.scrollWidth > node.clientWidth + 1
      && (!style || isScrollableAxis(style.overflowX))
    if (canY || canX) result.push({ node, canY, canX })
    node = node.parentElement
  }
  const root = document.scrollingElement || document.documentElement
  if (root && (root.scrollHeight > root.clientHeight + 1 || root.scrollWidth > root.clientWidth + 1)) {
    result.push({
      node: root,
      canY: root.scrollHeight > root.clientHeight + 1,
      canX: root.scrollWidth > root.clientWidth + 1,
    })
  }
  return result
}

export function tryScrollFocusClear(focusedEl, panelRect, margin = 12) {
  if (!focusedEl || typeof focusedEl.getBoundingClientRect !== 'function') return false
  const ancestors = findScrollableAncestors(focusedEl)
  for (const { node, canY, canX } of ancestors) {
    const rect = focusedEl.getBoundingClientRect()
    if (!rectsOverlap(rect, panelRect)) return true
    if (canY) {
      const maxScrollTop = Math.max(0, node.scrollHeight - node.clientHeight)
      // Prefer moving the focused element above the occluder if the occluder is lower,
      // or below the occluder if the occluder is near the top.
      const shiftUpDelta = rect.bottom - (panelRect.top - margin)
      const shiftDownDelta = rect.top - (panelRect.bottom + margin)
      const targetUp = Math.max(0, Math.min(maxScrollTop, node.scrollTop + shiftUpDelta))
      const targetDown = Math.max(0, Math.min(maxScrollTop, node.scrollTop + shiftDownDelta))
      const originalTop = node.scrollTop
      const candidates = Math.abs(targetUp - originalTop) <= Math.abs(targetDown - originalTop)
        ? [targetUp, targetDown]
        : [targetDown, targetUp]
      for (const nextTop of candidates) {
        if (nextTop === originalTop) continue
        node.scrollTop = nextTop
        const after = focusedEl.getBoundingClientRect()
        if (!rectsOverlap(after, panelRect)) return true
      }
      node.scrollTop = originalTop
    }
    if (canX) {
      const maxScrollLeft = Math.max(0, node.scrollWidth - node.clientWidth)
      const shiftLeftDelta = rect.right - (panelRect.left - margin)
      const shiftRightDelta = rect.left - (panelRect.right + margin)
      const targetLeft = Math.max(0, Math.min(maxScrollLeft, node.scrollLeft + shiftLeftDelta))
      const targetRight = Math.max(0, Math.min(maxScrollLeft, node.scrollLeft + shiftRightDelta))
      const originalLeft = node.scrollLeft
      for (const nextLeft of [targetLeft, targetRight]) {
        if (nextLeft === originalLeft) continue
        node.scrollLeft = nextLeft
        const after = focusedEl.getBoundingClientRect()
        if (!rectsOverlap(after, panelRect)) return true
      }
      node.scrollLeft = originalLeft
    }
  }
  if (typeof focusedEl.scrollIntoView === 'function') {
    const before = focusedEl.getBoundingClientRect()
    if (rectsOverlap(before, panelRect)) {
      try {
        focusedEl.scrollIntoView({ block: 'center', inline: 'nearest' })
      } catch {
        focusedEl.scrollIntoView()
      }
      const after = focusedEl.getBoundingClientRect()
      if (!rectsOverlap(after, panelRect)) return true
    }
  }
  return !rectsOverlap(focusedEl.getBoundingClientRect(), panelRect)
}

function isOccluderActive(el) {
  if (!el || !el.isConnected) return false
  if (el.hidden || el.getAttribute('aria-hidden') === 'true' || el.hasAttribute('inert')) return false
  if (el.getAttribute('data-dock-parked') === 'true') return false
  if (typeof window !== 'undefined' && window.getComputedStyle) {
    const style = window.getComputedStyle(el)
    if (style.display === 'none' || style.visibility === 'hidden') return false
  }
  return true
}

export function ensureFocusNotOccluded(focusedEl, occluders, options = {}) {
  if (!focusedEl || typeof focusedEl.getBoundingClientRect !== 'function') return { action: 'none' }
  if (typeof document !== 'undefined' && (focusedEl === document.body || focusedEl === document.documentElement)) {
    return { action: 'none' }
  }
  const margin = Number.isFinite(options.margin) ? options.margin : 12
  const viewportWidth = options.viewportWidth ?? (typeof window !== 'undefined' ? window.innerWidth : 1280)
  const viewportHeight = options.viewportHeight ?? (typeof window !== 'undefined' ? window.innerHeight : 800)

  let lastAction = { action: 'none' }
  for (const occluder of occluders || []) {
    const el = occluder?.element
    if (!isOccluderActive(el)) continue
    if (el.contains(focusedEl) || focusedEl.contains(el)) continue
    const focusRect = focusedEl.getBoundingClientRect()
    const panelRect = el.getBoundingClientRect()
    if (!rectsOverlap(focusRect, panelRect)) continue

    const scrolledClear = tryScrollFocusClear(focusedEl, panelRect, margin)
    if (scrolledClear) {
      lastAction = { action: 'scrolled', panelId: occluder.id }
      continue
    }

    if ((occluder.kind === 'floating' || occluder.kind === 'tray') && typeof occluder.move === 'function') {
      const latestFocusRect = focusedEl.getBoundingClientRect()
      const latestPanelRect = el.getBoundingClientRect()
      if (!rectsOverlap(latestFocusRect, latestPanelRect)) {
        lastAction = { action: 'scrolled', panelId: occluder.id }
        continue
      }
      const next = computeUnoccludedFloatPosition({
        focusRect: latestFocusRect,
        panelRect: latestPanelRect,
        viewportWidth,
        viewportHeight,
        margin,
      })
      occluder.move(next)
      lastAction = { action: 'moved', panelId: occluder.id, position: next }
    }
  }
  return lastAction
}
