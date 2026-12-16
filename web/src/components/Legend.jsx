import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { isCompositionKey } from '../lib/keyComposition.js'
import { format } from '../lib/messages.js'
import './panels.css'
import './legend.css'

export const MAX_LAYER_ROWS = 200
const MAX_UNDO_ENTRIES = 20

function EyeGlyph({ visible }) {
  return visible ? (
    <svg
      className="legend-glyph"
      data-glyph="eye"
      width="14"
      height="14"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M1.5 8s2.5-4.5 6.5-4.5S14.5 8 14.5 8s-2.5 4.5-6.5 4.5S1.5 8 1.5 8Z" />
      <circle cx="8" cy="8" r="2" />
    </svg>
  ) : (
    <svg
      className="legend-glyph"
      data-glyph="eye-off"
      width="14"
      height="14"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M2 2l12 12" />
      <path d="M6.6 6.6a2 2 0 0 0 2.8 2.8" />
      <path d="M4.2 4.8C2.6 6 1.5 8 1.5 8s2.5 4.5 6.5 4.5c1.3 0 2.5-.4 3.5-1.1" />
      <path d="M7.2 3.6c.3-.1.5-.1.8-.1 4 0 6.5 4.5 6.5 4.5a11.5 11.5 0 0 1-1.7 2.2" />
    </svg>
  )
}

function LockGlyph({ locked }) {
  return locked ? (
    <svg
      className="legend-glyph"
      data-glyph="lock"
      width="13"
      height="13"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <rect x="3.5" y="7.5" width="9" height="6.5" rx="1.2" />
      <path d="M5.5 7.5V5.2a2.5 2.5 0 0 1 5 0v2.3" />
    </svg>
  ) : (
    <svg
      className="legend-glyph"
      data-glyph="unlock"
      width="13"
      height="13"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <rect x="3.5" y="7.5" width="9" height="6.5" rx="1.2" />
      <path d="M5.5 7.5V5.2a2.5 2.5 0 0 1 4.6-1.3" />
    </svg>
  )
}

// Layer list with filter, bounded rendering, keyboard operability, lock state,
// and "Only this layer" isolation with Undo restoring the previous visibility set.
export default function Legend({
  layers = [],
  counts = {},
  colorForLayer = () => '#9fb3c8',
  visibleLayers = {},
  onToggle,
  onSetVisibleLayers = null,
  lockedLayers = {},
  onToggleLock = null,
  canEdit = false,
  onOnlyLayer = null,
  drawingKey = null,
  pageSize = MAX_LAYER_ROWS,
}) {
  const filterId = useId()
  const allLayers = useMemo(() => (Array.isArray(layers) ? layers : []), [layers])
  const effectivePageSize = Math.max(
    1,
    Math.min(MAX_LAYER_ROWS, Number.isInteger(pageSize) ? pageSize : MAX_LAYER_ROWS),
  )

  const [filter, setFilter] = useState('')
  const [limit, setLimit] = useState(effectivePageSize)
  const [activeIndex, setActiveIndex] = useState(0)
  const [undoStack, setUndoStack] = useState([])

  const undoStackRef = useRef(undoStack)
  undoStackRef.current = undoStack
  const nextUndoIdRef = useRef(1)
  const rowRefs = useRef([])
  const latestCallbacksRef = useRef({ onToggle, onSetVisibleLayers })
  latestCallbacksRef.current = { onToggle, onSetVisibleLayers }

  useEffect(() => {
    setLimit(effectivePageSize)
    setActiveIndex(0)
  }, [filter, effectivePageSize])

  useEffect(() => {
    setFilter('')
    setLimit(effectivePageSize)
    setActiveIndex(0)
    undoStackRef.current = []
    setUndoStack([])
  }, [drawingKey, effectivePageSize])

  const trimmedFilter = filter.trim().toLowerCase()
  const filteredLayers = useMemo(() => {
    if (!trimmedFilter) return allLayers
    return allLayers.filter((layer) => String(layer).toLowerCase().includes(trimmedFilter))
  }, [allLayers, trimmedFilter])

  const displayedLayers = useMemo(
    () => filteredLayers.slice(0, limit),
    [filteredLayers, limit],
  )
  const hasMore = displayedLayers.length < filteredLayers.length
  const countTotal = hasMore ? filteredLayers.length : allLayers.length
  const safeActiveIndex = displayedLayers.length > 0
    ? Math.min(activeIndex, displayedLayers.length - 1)
    : 0
  const lockEditable = Boolean(canEdit && typeof onToggleLock === 'function')

  const focusRow = useCallback((index) => {
    if (displayedLayers.length === 0) return
    const clamped = Math.max(0, Math.min(displayedLayers.length - 1, index))
    setActiveIndex(clamped)
    rowRefs.current[clamped]?.focus()
  }, [displayedLayers.length])

  const handleToggleVisibility = useCallback((layer) => {
    if (typeof onToggle === 'function') {
      onToggle(layer)
      return
    }
    if (typeof onSetVisibleLayers === 'function') {
      const current = visibleLayers && typeof visibleLayers === 'object' ? visibleLayers : {}
      onSetVisibleLayers({ ...current, [layer]: current[layer] === false })
    }
  }, [onToggle, onSetVisibleLayers, visibleLayers])

  const restoreUndoById = useCallback((id) => {
    const stack = undoStackRef.current
    const idx = stack.findIndex((entry) => entry.id === id)
    if (idx === -1) return
    const entry = stack[idx]
    const nextStack = stack.slice(0, idx).concat(stack.slice(idx + 1))
    undoStackRef.current = nextStack
    setUndoStack(nextStack)
    const { onSetVisibleLayers: setAll, onToggle: toggleOne } = latestCallbacksRef.current
    if (typeof setAll === 'function') {
      setAll(entry.previous)
    } else if (typeof toggleOne === 'function') {
      for (const name of entry.changedLayers) {
        toggleOne(name)
      }
    }
  }, [])

  const handleUndo = useCallback(() => {
    const stack = undoStackRef.current
    if (stack.length === 0) return
    restoreUndoById(stack[stack.length - 1].id)
  }, [restoreUndoById])

  const handleOnlyLayer = useCallback((targetLayer) => {
    const currentVisible = visibleLayers && typeof visibleLayers === 'object' ? visibleLayers : {}
    const changedLayers = allLayers.filter(
      (name) => (currentVisible[name] !== false) !== (name === targetLayer),
    )
    if (changedLayers.length === 0) return

    const previous = { ...currentVisible }
    if (typeof onSetVisibleLayers === 'function') {
      const next = { ...currentVisible }
      for (const name of allLayers) {
        next[name] = name === targetLayer
      }
      onSetVisibleLayers(next)
    } else if (typeof onToggle === 'function') {
      for (const name of changedLayers) {
        onToggle(name)
      }
    }

    const id = nextUndoIdRef.current++
    const entry = { id, layer: targetLayer, previous, changedLayers }
    const nextStack = [...undoStackRef.current.slice(-(MAX_UNDO_ENTRIES - 1)), entry]
    undoStackRef.current = nextStack
    setUndoStack(nextStack)
    onOnlyLayer?.(targetLayer, () => restoreUndoById(id))
  }, [allLayers, onOnlyLayer, onSetVisibleLayers, onToggle, restoreUndoById, visibleLayers])

  const handleContainerKeyDown = useCallback((event) => {
    if (isCompositionKey(event)) return
    if (event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement) return
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'z') {
      if (undoStackRef.current.length > 0) {
        event.preventDefault()
        event.stopPropagation()
        handleUndo()
      }
    }
  }, [handleUndo])

  const handleFilterKeyDown = useCallback((event) => {
    if (isCompositionKey(event)) return
    if (event.key === 'Escape' && filter) {
      event.preventDefault()
      event.stopPropagation()
      setFilter('')
    } else if (event.key === 'ArrowDown' && displayedLayers.length > 0) {
      event.preventDefault()
      event.stopPropagation()
      focusRow(0)
    }
  }, [displayedLayers.length, filter, focusRow])

  const handleItemKeyDown = useCallback((event, index, layer) => {
    if (isCompositionKey(event)) return
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      event.stopPropagation()
      focusRow(index + 1)
      return
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault()
      event.stopPropagation()
      focusRow(index - 1)
      return
    }
    if (event.key === 'Home') {
      event.preventDefault()
      event.stopPropagation()
      focusRow(0)
      return
    }
    if (event.key === 'End') {
      event.preventDefault()
      event.stopPropagation()
      focusRow(displayedLayers.length - 1)
      return
    }
    if ((event.key === ' ' || event.key === 'Spacebar') && event.target === rowRefs.current[index]) {
      event.preventDefault()
      event.stopPropagation()
      handleToggleVisibility(layer)
      return
    }
    if (!event.ctrlKey && !event.metaKey && !event.altKey && (event.key === 'l' || event.key === 'L')) {
      event.preventDefault()
      event.stopPropagation()
      if (lockEditable) onToggleLock(layer)
    }
  }, [displayedLayers.length, focusRow, handleToggleVisibility, lockEditable, onToggleLock])

  const latestUndo = undoStack.length > 0 ? undoStack[undoStack.length - 1] : null
  rowRefs.current.length = displayedLayers.length

  return (
    <div className="legend" data-testid="layer-list" onKeyDown={handleContainerKeyDown}>
      <div className="legend-title">{format('legend.title')}</div>
      <div className="legend-toolbar">
        <input
          id={filterId}
          type="search"
          className="legend-filter"
          aria-label="Filter layers"
          placeholder="Filter layers"
          value={filter}
          autoComplete="off"
          onChange={(event) => setFilter(event.target.value)}
          onKeyDown={handleFilterKeyDown}
        />
        {filter && (
          <button
            type="button"
            className="legend-filter-clear"
            aria-label="Clear filter"
            title="Clear filter"
            onClick={() => setFilter('')}
          >
            ×
          </button>
        )}
      </div>
      <div className="legend-meta">
        <span data-testid="layer-list-count">{displayedLayers.length} of {countTotal}</span>
        {trimmedFilter && hasMore && <span>{allLayers.length} total</span>}
      </div>
      {latestUndo && (
        <div className="legend-undo-bar" role="status">
          <span className="legend-undo-label" title={`Showing only ${latestUndo.layer}`}>
            Only <bdi>{latestUndo.layer}</bdi>
          </span>
          <button type="button" className="legend-undo" onClick={handleUndo}>
            Undo
          </button>
        </div>
      )}
      {displayedLayers.length === 0 ? (
        <p className="legend-empty" role="status">
          {trimmedFilter ? 'No matching layers.' : 'No layers.'}
        </p>
      ) : (
        <ul className="legend-list" role="list" aria-label="Layers">
          {displayedLayers.map((layer, index) => {
            const n = counts?.[layer] || 0
            const on = visibleLayers?.[layer] !== false
            const locked = Boolean(lockedLayers?.[layer])
            const isActive = index === safeActiveIndex
            const swatchColor = typeof colorForLayer === 'function' ? colorForLayer(layer) : '#9fb3c8'
            const rowAccessibleName = `${layer}, ${n.toLocaleString()}, ${on ? 'Visible' : 'Hidden'}${locked ? ', Locked' : ''}`
            const lockAccessibleName = locked
              ? `${layer}, Locked${lockEditable ? ', unlock layer' : ''}`
              : `${layer}, Unlocked${lockEditable ? ', lock layer' : ''}`

            return (
              <li
                key={layer}
                className={`legend-item${on ? '' : ' is-hidden'}${locked ? ' is-locked' : ''}`}
                data-layer={layer}
                onKeyDown={(event) => handleItemKeyDown(event, index, layer)}
              >
                <button
                  ref={(node) => { rowRefs.current[index] = node }}
                  type="button"
                  className={`legend-row ${on ? '' : 'off'} ${n === 0 ? 'empty' : ''}`}
                  tabIndex={isActive ? 0 : -1}
                  aria-pressed={on}
                  aria-label={rowAccessibleName}
                  title={`${layer} (${on ? 'Visible' : 'Hidden'}${locked ? ', Locked' : ''})`}
                  onFocus={() => setActiveIndex(index)}
                  onClick={() => handleToggleVisibility(layer)}
                >
                  <EyeGlyph visible={on} />
                  <span
                    className="swatch"
                    style={{ background: swatchColor, opacity: on ? 1 : 0.25 }}
                    aria-hidden="true"
                  />
                  <span className="legend-name" title={layer}><bdi>{layer}</bdi></span>
                  <span className="legend-count">{n.toLocaleString()}</span>
                </button>
                <button
                  type="button"
                  className={`legend-lock${locked ? ' is-locked' : ''}`}
                  tabIndex={isActive ? 0 : -1}
                  disabled={!lockEditable}
                  aria-pressed={locked}
                  aria-label={lockAccessibleName}
                  title={locked
                    ? (lockEditable ? `Unlock ${layer} (L)` : `${layer}: Locked`)
                    : (lockEditable ? `Lock ${layer} (L)` : `${layer}: Unlocked`)}
                  onFocus={() => setActiveIndex(index)}
                  onClick={() => { if (lockEditable) onToggleLock(layer) }}
                >
                  <LockGlyph locked={locked} />
                </button>
                <button
                  type="button"
                  className="legend-only"
                  tabIndex={isActive ? 0 : -1}
                  aria-label={`Only this layer: ${layer}`}
                  title={`Only this layer (${layer})`}
                  onFocus={() => setActiveIndex(index)}
                  onClick={() => handleOnlyLayer(layer)}
                >
                  Only
                </button>
              </li>
            )
          })}
        </ul>
      )}
      {hasMore && (
        <button
          type="button"
          className="legend-load-more"
          onClick={() => setLimit((prev) => prev + effectivePageSize)}
        >
          Load more
        </button>
      )}
    </div>
  )
}
