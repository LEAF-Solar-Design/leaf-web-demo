// DockController (RES-04, A11-03): renders each managed Studio panel (Chat, Builds)
// ONCE inside a stable portal container and reparents its DOM node across docked,
// floating, maximized, and minimized hosts so React state, drafts, scroll positions,
// and live streams survive every dock transition. Keeps Stop reachable in every
// dock state (including minimized) and keeps keyboard focus uncovered by floats or docks.
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  version,
} from 'react'
import { createPortal } from 'react-dom'
import { subscribeBeforeLogout } from '../auth.js'
import { clampFloatPosition, ensureFocusNotOccluded } from '../lib/dockFocusGuard.js'
import './dockController.css'

const INERT_VALUE = Number(version.split('.')[0]) >= 19 ? true : ''

export const DOCK_STATES = Object.freeze(['docked', 'floating', 'maximized', 'minimized'])

const DockControllerContext = createContext(null)
const DockPanelReporterContext = createContext(null)

export function useDockController() {
  return useContext(DockControllerContext)
}

export function useDockPanelReporter() {
  return useContext(DockPanelReporterContext)
}

const SCROLL_CANDIDATE_SELECTOR = '.converse-log, .rail-ledger, aside.rail, textarea, [data-dock-scroll]'
const FOCUSABLE_SELECTOR = [
  'button:not(:disabled)',
  'a[href]',
  'input:not(:disabled):not([type="hidden"])',
  'select:not(:disabled)',
  'textarea:not(:disabled)',
  '[tabindex]:not([tabindex="-1"])',
].join(', ')

function isElementInert(el) {
  return Boolean(el && el.nodeType === 1 && (el.hasAttribute('inert') || el.inert === true))
}

function setElementInert(el, active) {
  if (!el || el.nodeType !== 1) return
  if (active) {
    el.setAttribute('inert', '')
    if ('inert' in el) el.inert = true
  } else {
    el.removeAttribute('inert')
    if ('inert' in el) el.inert = false
  }
}

function getFocusableElements(container) {
  if (!container || typeof container.querySelectorAll !== 'function') return []
  const result = []
  for (const el of container.querySelectorAll(FOCUSABLE_SELECTOR)) {
    if (el.closest('[hidden], [inert], [aria-hidden="true"]')) continue
    if (typeof window !== 'undefined' && window.getComputedStyle) {
      const style = window.getComputedStyle(el)
      if (style.display === 'none' || style.visibility === 'hidden') continue
    }
    result.push(el)
  }
  return result
}

export function captureScrollState(root, store = new Map()) {
  if (!root || typeof root.querySelectorAll !== 'function') return store
  const consider = (el) => {
    if (!el || el.nodeType !== 1) return
    const top = Number(el.scrollTop) || 0
    const left = Number(el.scrollLeft) || 0
    if (top > 0 || left > 0 || store.has(el)) {
      store.set(el, { scrollTop: top, scrollLeft: left })
    }
  }
  for (const el of Array.from(store.keys())) {
    if (!el || !el.isConnected) {
      store.delete(el)
    } else if (root === el || root.contains(el)) {
      consider(el)
    }
  }
  consider(root)
  for (const el of root.querySelectorAll(SCROLL_CANDIDATE_SELECTOR)) {
    consider(el)
  }
  return store
}

export function restoreScrollState(store) {
  if (!store || typeof store.entries !== 'function') return
  for (const [el, pos] of Array.from(store.entries())) {
    if (!el || !el.isConnected) {
      store.delete(el)
      continue
    }
    if (pos.scrollTop != null && el.scrollTop !== pos.scrollTop) {
      el.scrollTop = pos.scrollTop
    }
    if (pos.scrollLeft != null && el.scrollLeft !== pos.scrollLeft) {
      el.scrollLeft = pos.scrollLeft
    }
  }
}

function defaultFloatPosition(panelId) {
  const vw = typeof window !== 'undefined' && window.innerWidth > 0 ? window.innerWidth : 1280
  const vh = typeof window !== 'undefined' && window.innerHeight > 0 ? window.innerHeight : 800
  if (panelId === 'builds') {
    return clampFloatPosition(vw - 416, Math.round(vh * 0.2), 380, 480, vw, vh, 12)
  }
  return clampFloatPosition(vw - 464, Math.round(vh * 0.14), 440, 560, vw, vh, 12)
}

function defaultPanelEntry(panelId) {
  return {
    state: 'docked',
    previousState: 'docked',
    floatPos: null,
    id: panelId,
  }
}

function normalizeState(next) {
  return DOCK_STATES.includes(next) ? next : 'docked'
}

export function DockController({ children, enabled = true, initialStates = null, projectKey = null }) {
  const [panelStates, setPanelStates] = useState(() => {
    const seed = {}
    if (initialStates && typeof initialStates === 'object') {
      for (const [id, value] of Object.entries(initialStates)) {
        const normalized = normalizeState(typeof value === 'string' ? value : value?.state)
        seed[id] = {
          ...defaultPanelEntry(id),
          state: normalized,
          previousState: normalized === 'minimized' ? 'docked' : normalized,
          floatPos: value && typeof value === 'object' && value.floatPos ? value.floatPos : null,
        }
      }
    }
    return seed
  })
  const [panelMeta, setPanelMeta] = useState({})
  const [trayPos, setTrayPos] = useState(null)

  const floatingHostsRef = useRef(new Map())
  const maximizedHostsRef = useRef(new Map())
  const parkedHostsRef = useRef(new Map())
  const dockedHostsRef = useRef(new Map())
  const hostRefCallbacksRef = useRef(new Map())
  const overlayRootRef = useRef(null)
  const trayRef = useRef(null)
  const stopHandlersRef = useRef(new Map())
  const [hostVersion, setHostVersion] = useState(0)
  const draggingRef = useRef(false)
  const pendingFocusRef = useRef(null)
  const activeMaximizedHostRef = useRef(null)

  const bumpHosts = useCallback(() => setHostVersion((v) => v + 1), [])

  const resetAll = useCallback(() => {
    pendingFocusRef.current = null
    setTrayPos(null)
    setPanelStates((current) => (Object.keys(current).length === 0 ? current : {}))
  }, [])

  // Reset all panel states to docked on sign-out so a new session starts docked.
  useLayoutEffect(() => {
    if (!enabled) return undefined
    return subscribeBeforeLogout(resetAll)
  }, [enabled, resetAll])

  // Reset all panel states to docked on project switch so a new project starts docked.
  const prevProjectKeyRef = useRef(projectKey)
  useLayoutEffect(() => {
    if (prevProjectKeyRef.current === projectKey) return
    prevProjectKeyRef.current = projectKey
    if (!enabled) return
    resetAll()
  }, [enabled, projectKey, resetAll])

  // Clear transient dock state whenever the controller is disabled.
  useLayoutEffect(() => {
    if (!enabled) {
      resetAll()
      stopHandlersRef.current.clear()
      dockedHostsRef.current.clear()
      floatingHostsRef.current.clear()
      maximizedHostsRef.current.clear()
      parkedHostsRef.current.clear()
      setPanelMeta((current) => (Object.keys(current).length === 0 ? current : {}))
    }
  }, [enabled, resetAll])

  const setPanelState = useCallback((panelId, nextState) => {
    const normalized = normalizeState(nextState)
    setPanelStates((current) => {
      const prev = current[panelId] || defaultPanelEntry(panelId)
      if (prev.state === normalized) return current
      const previousState = prev.state !== 'minimized' ? prev.state : prev.previousState
      const floatPos = normalized === 'floating'
        ? (prev.floatPos || defaultFloatPosition(panelId))
        : prev.floatPos
      return {
        ...current,
        [panelId]: {
          ...prev,
          state: normalized,
          previousState,
          floatPos,
        },
      }
    })
  }, [])

  const minimizePanel = useCallback((panelId) => {
    pendingFocusRef.current = { kind: 'chip', panelId }
    setPanelState(panelId, 'minimized')
  }, [setPanelState])

  const maximizePanel = useCallback((panelId) => {
    pendingFocusRef.current = { kind: 'panel', panelId }
    setPanelState(panelId, 'maximized')
  }, [setPanelState])

  const floatPanel = useCallback((panelId) => {
    pendingFocusRef.current = { kind: 'panel', panelId }
    setPanelState(panelId, 'floating')
  }, [setPanelState])

  const redockPanel = useCallback((panelId) => {
    pendingFocusRef.current = { kind: 'panel', panelId }
    setPanelState(panelId, 'docked')
  }, [setPanelState])

  const restorePanel = useCallback((panelId) => {
    pendingFocusRef.current = { kind: 'panel', panelId }
    setPanelStates((current) => {
      const prev = current[panelId] || defaultPanelEntry(panelId)
      const target = prev.previousState && prev.previousState !== 'minimized' ? prev.previousState : 'docked'
      if (prev.state === target) return current
      return {
        ...current,
        [panelId]: {
          ...prev,
          state: target,
          floatPos: target === 'floating' ? (prev.floatPos || defaultFloatPosition(panelId)) : prev.floatPos,
        },
      }
    })
  }, [])

  const moveFloat = useCallback((panelId, nextPos) => {
    if (!nextPos || !Number.isFinite(nextPos.x) || !Number.isFinite(nextPos.y)) return
    setPanelStates((current) => {
      const prev = current[panelId] || defaultPanelEntry(panelId)
      if (prev.floatPos && prev.floatPos.x === nextPos.x && prev.floatPos.y === nextPos.y) return current
      return {
        ...current,
        [panelId]: {
          ...prev,
          floatPos: { x: Math.round(nextPos.x), y: Math.round(nextPos.y) },
        },
      }
    })
  }, [])

  const registerMeta = useCallback((panelId, meta, stopHandler) => {
    if (stopHandler) stopHandlersRef.current.set(panelId, stopHandler)
    else stopHandlersRef.current.delete(panelId)
    setPanelMeta((current) => {
      const prev = current[panelId]
      if (
        prev
        && prev.mounted === meta.mounted
        && prev.title === meta.title
        && prev.hasContent === meta.hasContent
        && prev.hostHidden === meta.hostHidden
        && prev.canStop === meta.canStop
        && prev.stopping === meta.stopping
        && prev.stopLabel === meta.stopLabel
        && prev.statusText === meta.statusText
      ) {
        return current
      }
      return { ...current, [panelId]: meta }
    })
  }, [])

  const unregisterPanel = useCallback((panelId) => {
    stopHandlersRef.current.delete(panelId)
    dockedHostsRef.current.delete(panelId)
    setPanelMeta((current) => {
      if (!Object.hasOwn(current, panelId)) return current
      const next = { ...current }
      delete next[panelId]
      return next
    })
  }, [])

  const setDockedHostRef = useCallback((panelId, node) => {
    if (node) dockedHostsRef.current.set(panelId, node)
    else dockedHostsRef.current.delete(panelId)
  }, [])

  const getHostRef = useCallback((kind, mapRef, panelId) => {
    const key = `${kind}:${panelId}`
    let fn = hostRefCallbacksRef.current.get(key)
    if (!fn) {
      fn = (node) => {
        const prev = mapRef.current.get(panelId) || null
        if (prev === node) return
        if (node) mapRef.current.set(panelId, node)
        else mapRef.current.delete(panelId)
        bumpHosts()
      }
      hostRefCallbacksRef.current.set(key, fn)
    }
    return fn
  }, [bumpHosts])

  const getHostForState = useCallback((panelId, state) => {
    if (state === 'floating') return floatingHostsRef.current.get(panelId) || null
    if (state === 'maximized') return maximizedHostsRef.current.get(panelId) || null
    if (state === 'minimized') return parkedHostsRef.current.get(panelId) || null
    return null
  }, [])

  const getParkedHost = useCallback((panelId) => parkedHostsRef.current.get(panelId) || null, [])

  const panelIds = useMemo(() => {
    const ids = new Set([...Object.keys(panelMeta), ...Object.keys(panelStates)])
    return Array.from(ids)
  }, [panelMeta, panelStates])

  // Re-clamp any open floating panels when viewport resizes.
  useEffect(() => {
    if (!enabled || typeof window === 'undefined') return undefined
    const onResize = () => {
      setPanelStates((current) => {
        let changed = false
        const next = { ...current }
        for (const [id, entry] of Object.entries(current)) {
          if (entry.state !== 'floating' || !entry.floatPos) continue
          const host = floatingHostsRef.current.get(id)
          const rect = host?.getBoundingClientRect?.()
          const width = rect?.width > 0 ? rect.width : (id === 'builds' ? 380 : 440)
          const height = rect?.height > 0 ? rect.height : (id === 'builds' ? 480 : 560)
          const clamped = clampFloatPosition(entry.floatPos.x, entry.floatPos.y, width, height, window.innerWidth, window.innerHeight, 12)
          if (clamped.x !== entry.floatPos.x || clamped.y !== entry.floatPos.y) {
            next[id] = { ...entry, floatPos: clamped }
            changed = true
          }
        }
        return changed ? next : current
      })
    }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [enabled])

  // Build active occluder list for A11-03 focus visibility.
  const collectOccluders = useCallback(() => {
    const occluders = []
    for (const [id, host] of floatingHostsRef.current.entries()) {
      if (!host) continue
      occluders.push({
        id: `float-${id}`,
        element: host,
        kind: 'floating',
        move: (pos) => moveFloat(id, pos),
      })
    }
    if (trayRef.current) {
      occluders.push({
        id: 'dock-minimized-tray',
        element: trayRef.current,
        kind: 'tray',
        move: (pos) => setTrayPos({ x: Math.round(pos.x), y: Math.round(pos.y) }),
      })
    }
    for (const [id, host] of dockedHostsRef.current.entries()) {
      if (!host) continue
      occluders.push({ id: `dock-${id}`, element: host, kind: 'dock' })
    }
    if (typeof document !== 'undefined') {
      const commandDock = document.querySelector('.bar-dock')
      if (commandDock) occluders.push({ id: 'bar-dock', element: commandDock, kind: 'dock' })
    }
    return occluders
  }, [moveFloat])

  const maximizedPanelId = useMemo(() => {
    if (!enabled) return null
    let activeId = null
    for (const id of panelIds) {
      const meta = panelMeta[id]
      if (!meta || !meta.mounted) continue
      if (panelStates[id]?.state === 'maximized') activeId = id
    }
    return activeId
  }, [enabled, panelIds, panelMeta, panelStates])

  const activeMaximizedHost = enabled && maximizedPanelId
    ? (maximizedHostsRef.current.get(maximizedPanelId) || null)
    : null
  activeMaximizedHostRef.current = activeMaximizedHost

  // While a panel is maximized, mark the background inert and trap Tab/Shift+Tab inside
  // the maximized window so keyboard focus never lands behind it; restore everything on exit.
  useLayoutEffect(() => {
    if (!enabled || !activeMaximizedHost || typeof document === 'undefined') return undefined
    const prevFocused = document.activeElement instanceof Element && !activeMaximizedHost.contains(document.activeElement)
      ? document.activeElement
      : null
    const inertNodes = []
    const overlayRoot = overlayRootRef.current
    if (overlayRoot) {
      let current = overlayRoot
      while (current && current.parentElement && current !== document.body) {
        const parent = current.parentElement
        for (let sibling = parent.firstElementChild; sibling; sibling = sibling.nextElementSibling) {
          if (sibling === current || isElementInert(sibling)) continue
          setElementInert(sibling, true)
          inertNodes.push(sibling)
        }
        current = parent
      }
    }

    const onKeyDown = (event) => {
      if (event.key !== 'Tab' || event.altKey || event.ctrlKey || event.metaKey) return
      if (!activeMaximizedHost.isConnected) return
      const focusables = getFocusableElements(activeMaximizedHost)
      if (focusables.length === 0) {
        event.preventDefault()
        activeMaximizedHost.focus?.()
        return
      }
      const first = focusables[0]
      const last = focusables[focusables.length - 1]
      const active = document.activeElement
      if (!activeMaximizedHost.contains(active)) {
        event.preventDefault()
        ;(event.shiftKey ? last : first).focus?.()
        return
      }
      if (event.shiftKey && (active === first || active === activeMaximizedHost)) {
        event.preventDefault()
        last.focus?.()
      } else if (!event.shiftKey && active === last) {
        event.preventDefault()
        first.focus?.()
      }
    }
    document.addEventListener('keydown', onKeyDown, true)

    const currentActive = document.activeElement
    if (
      !activeMaximizedHost.contains(currentActive)
      && !(trayRef.current && trayRef.current.contains(currentActive))
    ) {
      const first = getFocusableElements(activeMaximizedHost)[0] || activeMaximizedHost
      first.focus?.()
    }

    return () => {
      document.removeEventListener('keydown', onKeyDown, true)
      for (const el of inertNodes) {
        setElementInert(el, false)
      }
      if (
        !pendingFocusRef.current
        && prevFocused
        && prevFocused.isConnected
        && !isElementInert(prevFocused)
        && (
          !document.activeElement
          || document.activeElement === document.body
          || document.activeElement === document.documentElement
          || activeMaximizedHost.contains(document.activeElement)
        )
      ) {
        prevFocused.focus?.()
      }
    }
  }, [enabled, activeMaximizedHost])

  // A11-03: never hide a focused element behind a floating panel or dock.
  useEffect(() => {
    if (!enabled || typeof document === 'undefined') return undefined
    const onFocusIn = (event) => {
      if (draggingRef.current) return
      const target = event.target
      if (!target || target.nodeType !== 1) return
      const maxHost = activeMaximizedHostRef.current
      if (
        maxHost
        && maxHost.isConnected
        && !maxHost.contains(target)
        && !(trayRef.current && trayRef.current.contains(target))
      ) {
        const first = getFocusableElements(maxHost)[0] || maxHost
        first.focus?.()
        return
      }
      ensureFocusNotOccluded(target, collectOccluders())
    }
    document.addEventListener('focusin', onFocusIn, true)
    return () => document.removeEventListener('focusin', onFocusIn, true)
  }, [enabled, collectOccluders])

  // Keep keyboard focus valid across minimize/restore transitions and guard active focus.
  useLayoutEffect(() => {
    if (!enabled || typeof document === 'undefined') return
    const pending = pendingFocusRef.current
    if (pending) {
      if (pending.kind === 'chip') {
        pendingFocusRef.current = null
        const restoreBtn = trayRef.current?.querySelector(`[data-testid="dock-chip-restore-${pending.panelId}"]`)
        restoreBtn?.focus?.()
      } else if (pending.kind === 'panel') {
        const pendingState = panelStates[pending.panelId]?.state || 'docked'
        if ((pendingState === 'floating' || pendingState === 'maximized') && !getHostForState(pending.panelId, pendingState)) {
          return
        }
        pendingFocusRef.current = null
        const panelRoot = document.querySelector(`.dock-panel-surface[data-dock-panel="${pending.panelId}"]`)
        if (panelRoot && !panelRoot.closest('[inert]')) {
          const focusBtn = panelRoot.querySelector('.dock-chrome-bar button:not(:disabled)')
          focusBtn?.focus?.()
        }
      }
      return
    }
    if (draggingRef.current) return
    const active = document.activeElement
    if (active && active !== document.body && active !== document.documentElement) {
      ensureFocusNotOccluded(active, collectOccluders())
    }
  }, [enabled, panelStates, hostVersion, collectOccluders, getHostForState])

  const trayItems = useMemo(() => {
    const items = []
    for (const id of panelIds) {
      const meta = panelMeta[id]
      if (!meta || !meta.mounted) continue
      const entry = panelStates[id] || defaultPanelEntry(id)
      const minimized = entry.state === 'minimized'
      const hiddenRunningStop = entry.state === 'docked' && meta.hostHidden && meta.canStop
      if (!minimized && !hiddenRunningStop) continue
      items.push({
        id,
        title: meta.title || id,
        minimized,
        previousState: entry.previousState || 'docked',
        canStop: Boolean(meta.canStop),
        stopping: Boolean(meta.stopping),
        stopLabel: meta.stopLabel || 'Stop',
        statusText: meta.statusText || '',
      })
    }
    return items
  }, [panelIds, panelMeta, panelStates])

  const contextValue = useMemo(() => ({
    panelStates,
    hostVersion,
    getPanelState: (panelId) => (panelStates[panelId]?.state || 'docked'),
    setPanelState,
    minimizePanel,
    maximizePanel,
    floatPanel,
    redockPanel,
    restorePanel,
    resetPanels: resetAll,
    moveFloat,
    setDragging: (flag) => { draggingRef.current = Boolean(flag) },
    registerMeta,
    unregisterPanel,
    setDockedHostRef,
    getHostForState,
    getParkedHost,
  }), [
    panelStates,
    hostVersion,
    setPanelState,
    minimizePanel,
    maximizePanel,
    floatPanel,
    redockPanel,
    restorePanel,
    resetAll,
    moveFloat,
    registerMeta,
    unregisterPanel,
    setDockedHostRef,
    getHostForState,
    getParkedHost,
  ])

  return (
    <DockControllerContext.Provider value={enabled ? contextValue : null}>
      {children}
      {enabled && (
      <div ref={overlayRootRef} className="dock-overlay-root" data-testid="dock-overlay-root">
        {panelIds.map((id) => {
          const entry = panelStates[id] || defaultPanelEntry(id)
          const meta = panelMeta[id]
          if (!meta || !meta.mounted) return null
          return (
            <div
              key={`park-${id}`}
              className="dock-parked-host"
              data-dock-parked="true"
              data-dock-panel-host={id}
              aria-hidden="true"
              inert={INERT_VALUE}
              ref={getHostRef('park', parkedHostsRef, id)}
            />
          )
        })}

        {panelIds.map((id) => {
          const entry = panelStates[id] || defaultPanelEntry(id)
          const meta = panelMeta[id]
          if (!meta || !meta.mounted || entry.state !== 'floating') return null
          const pos = entry.floatPos || defaultFloatPosition(id)
          return (
            <section
              key={`float-${id}`}
              className="dock-floating-window"
              data-testid={`dock-floating-${id}`}
              data-dock-host={id}
              data-dock-state="floating"
              role="region"
              aria-label={`Floating ${meta.title || id}`}
              inert={maximizedPanelId ? INERT_VALUE : undefined}
              style={{ left: `${pos.x}px`, top: `${pos.y}px` }}
              ref={getHostRef('float', floatingHostsRef, id)}
            />
          )
        })}

        {panelIds.map((id) => {
          const entry = panelStates[id] || defaultPanelEntry(id)
          const meta = panelMeta[id]
          if (!meta || !meta.mounted || entry.state !== 'maximized') return null
          return (
            <section
              key={`max-${id}`}
              className="dock-maximized-window"
              data-testid={`dock-maximized-${id}`}
              data-dock-host={id}
              data-dock-state="maximized"
              role="region"
              aria-label={`Maximized ${meta.title || id}`}
              tabIndex={-1}
              inert={id !== maximizedPanelId ? INERT_VALUE : undefined}
              ref={getHostRef('max', maximizedHostsRef, id)}
            />
          )
        })}

        {trayItems.length > 0 && (
          <div
            ref={trayRef}
            className="dock-minimized-tray"
            data-testid="dock-minimized-tray"
            role="region"
            aria-label="Minimized panels"
            style={trayPos ? { left: `${trayPos.x}px`, top: `${trayPos.y}px`, right: 'auto', bottom: 'auto' } : undefined}
          >
            {trayItems.map((item) => (
              <div
                key={item.id}
                className="dock-minimized-chip"
                data-testid={`dock-chip-${item.id}`}
                data-dock-chip-panel={item.id}
              >
                <span className="dock-minimized-chip-label">
                  {item.canStop && <span className="dock-live-dot" aria-hidden="true" />}
                  <span>{item.title}</span>
                  {item.statusText && <span className="dock-minimized-chip-meta">{item.statusText}</span>}
                </span>
                {item.canStop && (
                  <button
                    type="button"
                    className="dock-chip-btn dock-stop-btn"
                    data-testid={`dock-chip-stop-${item.id}`}
                    disabled={item.stopping}
                    onClick={() => stopHandlersRef.current.get(item.id)?.()}
                    aria-label={item.stopping ? `Stopping ${item.title}` : `Stop ${item.title}`}
                    title="Interrupt running turn"
                  >
                    {item.stopping ? 'Stopping...' : item.stopLabel}
                  </button>
                )}
                {item.minimized && (
                  <>
                    <button
                      type="button"
                      className="dock-chip-btn"
                      data-testid={`dock-chip-restore-${item.id}`}
                      onClick={() => restorePanel(item.id)}
                      aria-label={`Restore ${item.title}`}
                      title={`Restore ${item.title}`}
                    >
                      Restore
                    </button>
                    {item.previousState !== 'docked' && (
                      <button
                        type="button"
                        className="dock-chip-btn"
                        data-testid={`dock-chip-redock-${item.id}`}
                        onClick={() => redockPanel(item.id)}
                        aria-label={`Redock ${item.title}`}
                        title={`Redock ${item.title}`}
                      >
                        Dock
                      </button>
                    )}
                    <button
                      type="button"
                      className="dock-chip-btn"
                      data-testid={`dock-chip-float-${item.id}`}
                      onClick={() => floatPanel(item.id)}
                      aria-label={`Float ${item.title}`}
                      title={`Float ${item.title}`}
                    >
                      Float
                    </button>
                    <button
                      type="button"
                      className="dock-chip-btn"
                      data-testid={`dock-chip-maximize-${item.id}`}
                      onClick={() => maximizePanel(item.id)}
                      aria-label={`Maximize ${item.title}`}
                      title={`Maximize ${item.title}`}
                    >
                      Maximize
                    </button>
                  </>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
      )}
    </DockControllerContext.Provider>
  )
}

export function DockPanel({
  panelId,
  title,
  dockTarget,
  hostHidden = false,
  detectStop = false,
  detectEmpty = false,
  id,
  role,
  ariaLabel,
  tabIndex,
  children,
}) {
  const controller = useDockController()
  const [inlineSlot, setInlineSlot] = useState(null)
  const [portalContainer] = useState(() => {
    const node = document.createElement('div')
    node.className = 'dock-portal-node'
    node.dataset.dockPortal = panelId
    return node
  })

  useLayoutEffect(() => {
    if (id) portalContainer.id = id
    else portalContainer.removeAttribute('id')
    if (role) portalContainer.setAttribute('role', role)
    else portalContainer.removeAttribute('role')
    if (ariaLabel) portalContainer.setAttribute('aria-label', ariaLabel)
    else portalContainer.removeAttribute('aria-label')
    if (tabIndex !== undefined) portalContainer.setAttribute('tabindex', String(tabIndex))
    else portalContainer.removeAttribute('tabindex')
  }, [portalContainer, id, role, ariaLabel, tabIndex])

  const bodyRef = useRef(null)
  const scrollMapRef = useRef(new Map())
  const reparentingRef = useRef(false)
  const rafRestoreRef = useRef(null)
  const dragCleanupRef = useRef(null)

  const state = controller ? controller.getPanelState(panelId) : 'docked'
  const stateRef = useRef(state)
  stateRef.current = state
  const prevVisibleRef = useRef(state !== 'minimized')

  const [hasContent, setHasContent] = useState(true)
  const [stopState, setStopState] = useState(() => ({ canStop: false, stopping: false, label: 'Stop' }))
  const [statusText, setStatusText] = useState('')
  const directStopReportedRef = useRef(false)
  const directStopHandlerRef = useRef(null)
  const directStatusReportedRef = useRef(false)

  const reportStopState = useCallback((next) => {
    if (!next) {
      directStopReportedRef.current = false
      directStopHandlerRef.current = null
      setStopState((prev) => (
        !prev.canStop && !prev.stopping && prev.label === 'Stop'
          ? prev
          : { canStop: false, stopping: false, label: 'Stop' }
      ))
      return
    }
    directStopReportedRef.current = true
    directStopHandlerRef.current = typeof next.onStop === 'function' ? next.onStop : null
    const canStop = Boolean(next.canStop)
    const stopping = Boolean(next.stopping)
    const label = next.label || 'Stop'
    setStopState((prev) => (
      prev.canStop === canStop && prev.stopping === stopping && prev.label === label
        ? prev
        : { canStop, stopping, label }
    ))
  }, [])

  const reportStatusText = useCallback((nextText) => {
    if (nextText == null) {
      directStatusReportedRef.current = false
      setStatusText((prev) => (prev === '' ? prev : ''))
      return
    }
    directStatusReportedRef.current = true
    const value = String(nextText)
    setStatusText((prev) => (prev === value ? prev : value))
  }, [])

  const reporterValue = useMemo(
    () => ({ reportStopState, reportStatusText }),
    [reportStopState, reportStatusText],
  )

  const triggerStop = useCallback(() => {
    if (typeof directStopHandlerRef.current === 'function') {
      directStopHandlerRef.current()
      return
    }
    const btn = bodyRef.current?.querySelector('.converse-stop-btn, [data-dock-stop-source]')
    if (!btn || btn.disabled) return
    btn.click()
  }, [])

  // Observe only direct panel containers needed for empty state and fallback stop/rail detection.
  // Never observe the transcript subtree or characterData; coalesce updates with requestAnimationFrame.
  const hasController = Boolean(controller)
  useLayoutEffect(() => {
    if (!hasController) return undefined
    const body = bodyRef.current
    if (!body) return undefined

    let rafId = null
    let observedStopContainer = null
    let observedStopBtn = null
    let observedRail = null

    const findStopTarget = () => {
      const composerRow = body.querySelector('.converse-composer-row')
      if (composerRow) {
        return {
          container: composerRow,
          btn: composerRow.querySelector(':scope > .converse-stop-btn, :scope > [data-dock-stop-source]'),
        }
      }
      const btn = body.querySelector('.converse-stop-btn, [data-dock-stop-source]')
      return {
        container: btn?.parentElement && body.contains(btn.parentElement) ? btn.parentElement : null,
        btn,
      }
    }

    const findRail = () => {
      for (let child = body.firstElementChild; child; child = child.nextElementSibling) {
        if (child.matches('aside.rail[data-live-count]')) return child
      }
      return null
    }

    const inspect = () => {
      if (detectEmpty) {
        const nextHasContent = body.childElementCount > 0
        setHasContent((prev) => (prev === nextHasContent ? prev : nextHasContent))
      }
      if (detectStop && !directStopReportedRef.current) {
        const { btn } = findStopTarget()
        const canStop = Boolean(btn)
        const stopping = Boolean(btn?.disabled)
        const label = btn?.textContent?.trim() || 'Stop'
        setStopState((prev) => (
          prev.canStop === canStop && prev.stopping === stopping && prev.label === label
            ? prev
            : { canStop, stopping, label }
        ))
      }
      if (!directStatusReportedRef.current) {
        const rail = findRail()
        if (rail) {
          const count = Number(rail.getAttribute('data-live-count'))
          const nextStatus = Number.isFinite(count) && count > 0 ? `${count} live` : ''
          setStatusText((prev) => (prev === nextStatus ? prev : nextStatus))
        } else {
          setStatusText((prev) => (prev === '' ? prev : ''))
        }
      }
    }

    inspect()
    if (typeof MutationObserver === 'undefined') return undefined

    let observer = null
    const bindTargets = () => {
      if (!observer) return
      const nextStop = detectStop && !directStopReportedRef.current
        ? findStopTarget()
        : { container: null, btn: null }
      const nextStopContainer = nextStop.container && nextStop.container !== body ? nextStop.container : null
      const nextStopBtn = nextStop.btn || null
      const nextRail = !directStatusReportedRef.current ? findRail() : null

      if (
        observedStopContainer === nextStopContainer
        && observedStopBtn === nextStopBtn
        && observedRail === nextRail
      ) {
        return
      }
      observer.disconnect()
      observer.observe(body, { childList: true })
      if (nextStopContainer) {
        observer.observe(nextStopContainer, { childList: true })
      }
      if (nextStopBtn) {
        observer.observe(nextStopBtn, { attributes: true, attributeFilter: ['disabled'] })
      }
      if (nextRail) {
        observer.observe(nextRail, { attributes: true, attributeFilter: ['data-live-count'] })
      }
      observedStopContainer = nextStopContainer
      observedStopBtn = nextStopBtn
      observedRail = nextRail
    }

    observer = new MutationObserver(() => {
      if (rafId != null) return
      if (typeof requestAnimationFrame === 'function') {
        rafId = requestAnimationFrame(() => {
          rafId = null
          inspect()
          bindTargets()
        })
      } else {
        inspect()
        bindTargets()
      }
    })

    observer.observe(body, { childList: true })
    bindTargets()

    return () => {
      if (rafId != null && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(rafId)
        rafId = null
      }
      observer.disconnect()
    }
  }, [hasController, detectEmpty, detectStop])

  // Register panel metadata with controller so minimized tray and stop chip stay synchronized.
  const registerMeta = controller?.registerMeta
  useEffect(() => {
    if (!registerMeta) return undefined
    registerMeta(
      panelId,
      {
        mounted: true,
        title,
        hasContent,
        hostHidden,
        canStop: stopState.canStop,
        stopping: stopState.stopping,
        stopLabel: stopState.label,
        statusText,
      },
      triggerStop,
    )
    return undefined
  }, [registerMeta, panelId, title, hasContent, hostHidden, stopState, statusText, triggerStop])

  // Unregister only on true unmount, never on dock transitions or context updates.
  const controllerRef = useRef(controller)
  controllerRef.current = controller
  const panelIdRef = useRef(panelId)
  panelIdRef.current = panelId
  useEffect(() => () => {
    controllerRef.current?.unregisterPanel(panelIdRef.current)
  }, [])

  // Track user scroll positions continuously while panel is visible.
  useEffect(() => {
    const onScroll = (event) => {
      if (reparentingRef.current || stateRef.current === 'minimized') return
      const target = event.target
      if (!target || target.nodeType !== 1 || !portalContainer.contains(target)) return
      if (rafRestoreRef.current != null) {
        cancelAnimationFrame(rafRestoreRef.current)
        rafRestoreRef.current = null
      }
      scrollMapRef.current.set(target, {
        scrollTop: target.scrollTop,
        scrollLeft: target.scrollLeft,
      })
    }
    portalContainer.addEventListener('scroll', onScroll, { capture: true, passive: true })
    return () => portalContainer.removeEventListener('scroll', onScroll, { capture: true })
  }, [portalContainer])

  // Reparent the ONE portal container DOM node only when its resolved host target or dock mode changes.
  // When dockTarget is passed explicitly as null while docked, keep the portal detached and hidden
  // (matching PersistentSeat) rather than falling back to an inline .dock-slot.
  const usesInlineSlot = dockTarget === undefined
  const effectiveDockTarget = usesInlineSlot ? inlineSlot : dockTarget
  const setDockedHostRef = controller?.setDockedHostRef
  const resolvedOverlayHost = controller ? controller.getHostForState(panelId, state) : null
  const resolvedParkedHost = controller ? controller.getParkedHost(panelId) : null
  const resolvedDestination = !controller
    ? null
    : state === 'docked'
      ? (effectiveDockTarget || null)
      : state === 'minimized'
        ? resolvedParkedHost
        : (resolvedOverlayHost || resolvedParkedHost)
  const isDestinationVisible = Boolean(
    controller
    && resolvedDestination
    && resolvedDestination !== resolvedParkedHost
    && state !== 'minimized'
  )

  useLayoutEffect(() => {
    if (!setDockedHostRef) {
      if (portalContainer.parentNode) portalContainer.remove()
      prevVisibleRef.current = false
      return undefined
    }
    setDockedHostRef(panelId, state === 'docked' ? effectiveDockTarget : null)
    const needsMove = resolvedDestination
      ? portalContainer.parentNode !== resolvedDestination
      : Boolean(portalContainer.parentNode)
    if (needsMove) {
      if (prevVisibleRef.current) {
        captureScrollState(portalContainer, scrollMapRef.current)
      }
      reparentingRef.current = true
      if (resolvedDestination) {
        resolvedDestination.appendChild(portalContainer)
      } else if (portalContainer.parentNode) {
        portalContainer.remove()
      }
      restoreScrollState(scrollMapRef.current)
      reparentingRef.current = false

      if (rafRestoreRef.current != null) {
        cancelAnimationFrame(rafRestoreRef.current)
        rafRestoreRef.current = null
      }
      if (isDestinationVisible && typeof requestAnimationFrame === 'function') {
        rafRestoreRef.current = requestAnimationFrame(() => {
          rafRestoreRef.current = null
          reparentingRef.current = true
          restoreScrollState(scrollMapRef.current)
          reparentingRef.current = false
        })
      }
    }
    prevVisibleRef.current = isDestinationVisible
    return undefined
  }, [setDockedHostRef, panelId, state, effectiveDockTarget, resolvedDestination, isDestinationVisible, portalContainer])

  useLayoutEffect(() => () => {
    if (rafRestoreRef.current != null) {
      cancelAnimationFrame(rafRestoreRef.current)
      rafRestoreRef.current = null
    }
    dragCleanupRef.current?.()
    dragCleanupRef.current = null
    portalContainer.remove()
  }, [portalContainer])

  const onFloatDragStart = useCallback((event) => {
    const activeController = controllerRef.current
    if (!activeController || stateRef.current !== 'floating') return
    if (event.button != null && event.button !== 0) return
    if (event.target instanceof Element && event.target.closest('button, a, input, select, textarea')) return
    const host = activeController.getHostForState(panelId, 'floating')
    if (!host) return
    event.preventDefault()
    dragCleanupRef.current?.()
    const rect = host.getBoundingClientRect()
    const startX = event.clientX
    const startY = event.clientY
    const originX = rect.left
    const originY = rect.top
    const width = rect.width || 440
    const height = rect.height || 520
    activeController.setDragging(true)

    const onMove = (moveEvent) => {
      const vw = typeof window !== 'undefined' ? window.innerWidth : 1280
      const vh = typeof window !== 'undefined' ? window.innerHeight : 800
      const next = clampFloatPosition(
        originX + (moveEvent.clientX - startX),
        originY + (moveEvent.clientY - startY),
        width,
        height,
        vw,
        vh,
        12,
      )
      controllerRef.current?.moveFloat(panelId, next)
    }
    const finish = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
      dragCleanupRef.current = null
      controllerRef.current?.setDragging(false)
    }
    dragCleanupRef.current = finish
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', finish)
    window.addEventListener('pointercancel', finish)
  }, [panelId])

  if (!controller) {
    if (usesInlineSlot) return children
    return createPortal(children, dockTarget || portalContainer)
  }

  const surface = (
    <div
      className="dock-panel-surface"
      data-dock-panel={panelId}
      data-dock-state={state}
      data-dock-empty={hasContent ? undefined : 'true'}
    >
      {hasContent && (
        <div
          className="dock-chrome-bar"
          data-testid={`dock-chrome-${panelId}`}
          onPointerDown={state === 'floating' ? onFloatDragStart : undefined}
        >
          <span className="dock-chrome-title">
            {stopState.canStop && <span className="dock-live-dot" aria-hidden="true" />}
            <span>{title}</span>
          </span>
          <span className="dock-chrome-actions" role="group" aria-label={`${title} dock controls`}>
            {stopState.canStop && (
              <button
                type="button"
                className="dock-chrome-btn dock-stop-btn"
                data-testid={`dock-stop-${panelId}`}
                disabled={stopState.stopping}
                onClick={triggerStop}
                aria-label={stopState.stopping ? `Stopping ${title}` : `Stop ${title}`}
                title="Interrupt running turn"
              >
                {stopState.stopping ? 'Stopping...' : stopState.label}
              </button>
            )}
            {state !== 'minimized' && (
              <button
                type="button"
                className="dock-chrome-btn"
                data-testid={`dock-minimize-${panelId}`}
                onClick={() => controller.minimizePanel(panelId)}
                aria-label={`Minimize ${title}`}
                title={`Minimize ${title}`}
              >
                Minimize
              </button>
            )}
            {state !== 'floating' && (
              <button
                type="button"
                className="dock-chrome-btn"
                data-testid={`dock-float-${panelId}`}
                onClick={() => controller.floatPanel(panelId)}
                aria-label={`Float ${title}`}
                title={`Float ${title}`}
              >
                Float
              </button>
            )}
            {state !== 'maximized' && (
              <button
                type="button"
                className="dock-chrome-btn"
                data-testid={`dock-maximize-${panelId}`}
                onClick={() => controller.maximizePanel(panelId)}
                aria-label={`Maximize ${title}`}
                title={`Maximize ${title}`}
              >
                Maximize
              </button>
            )}
            {state !== 'docked' && (
              <button
                type="button"
                className="dock-chrome-btn dock-redock-btn"
                data-testid={`dock-redock-${panelId}`}
                onClick={() => controller.redockPanel(panelId)}
                aria-label={`Redock ${title}`}
                title={`Redock ${title}`}
              >
                Dock
              </button>
            )}
          </span>
        </div>
      )}
      <div className="dock-panel-body" ref={bodyRef}>
        <DockPanelReporterContext.Provider value={reporterValue}>
          {children}
        </DockPanelReporterContext.Provider>
      </div>
    </div>
  )

  return (
    <>
      {usesInlineSlot && <div className="dock-slot" data-dock-slot={panelId} ref={setInlineSlot} />}
      {createPortal(surface, portalContainer)}
    </>
  )
}

export default DockController
