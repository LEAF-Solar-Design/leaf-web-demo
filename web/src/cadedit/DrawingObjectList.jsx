import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { hexHandle } from './engineIntake.js'
import { clickIntent, isToggleKey, LONG_PRESS_MS, LONG_PRESS_SLOP_PX, rangeIds } from './selection.js'
import { buildDrawingObjectIndex, filterDrawingObjectIndex, validObjectBounds } from '../lib/drawingObjectIndex.js'
import { useDrawingObjects } from '../site/DrawingObjectsContext.jsx'
import LiveRegion, { HIDE_WITH_STYLE } from '../components/LiveRegion.jsx'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { isCompositionKey } from '../lib/keyComposition.js'
import { humanizeError } from '../errorHumanize.js'
import './drawingObjectList.css'

export const OBJECT_PAGE_SIZE = 200
export const OBJECT_FILTER_DEBOUNCE_MS = 100
const PAGE_JUMP_ROWS = 20

const DRAWING_OBJECT_REASONS = Object.freeze({
  readOnly: 'This object is read-only and cannot be selected for editing.',
  missing: 'Focus is unavailable because this object has no navigation record for this drawing.',
  bounds: 'Focus is unavailable because this object has no drawing bounds.',
  refused: 'Focus is unavailable because the viewer could not frame this object.',
})
const fmt = (n) => Number.isInteger(n) ? String(n) : n.toFixed(2)
const formatCount = (n) => Number(n).toLocaleString('en-US')

export function objectGeometryDescription(entity) {
  const count = entity.vertices?.length ?? 0
  if (['CIRCLE', 'ARC', 'ELLIPSE'].includes(entity.type)) return 'Center point'
  if (entity.type === 'INSERT') return 'Insertion point'
  if (['TEXT', 'MTEXT', 'POINT', 'DIMENSION', 'MLEADER'].includes(entity.type)) return 'Anchor point'
  return `${count} ${count === 1 ? 'vertex' : 'vertices'}`
}

function focusFailure(reason) {
  if (reason === 'viewer not ready' || reason === "scene not showing this index's drawing") {
    return humanizeError('The drawing view is still loading. Try Focus again in a moment.')
  }
  if (reason === 'unknown id') return humanizeError(DRAWING_OBJECT_REASONS.missing)
  if (reason === 'no bounds') return humanizeError(DRAWING_OBJECT_REASONS.bounds)
  return humanizeError(DRAWING_OBJECT_REASONS.refused)
}

function rowLabel(row) {
  if (row.record?.name) return row.record.name
  const kind = row.entity?.type || 'Object'
  return `${kind} on layer ${row.layer}`
}

function focusCanvasElement(viewerRef, onEscapeToCanvas) {
  if (typeof onEscapeToCanvas === 'function') {
    onEscapeToCanvas()
    return true
  }
  if (typeof viewerRef?.current?.focusCanvas === 'function') {
    viewerRef.current.focusCanvas()
    return true
  }
  if (typeof document === 'undefined') return false
  const target = document.querySelector('.viewer-canvas') || document.querySelector('canvas')
  if (!target || typeof target.focus !== 'function') return false
  if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1')
  target.focus()
  return true
}

// Keyboard-operable object explorer over the existing drawing object index.
// Arrow keys move roving focus, Enter selects via the same path as a click,
// Space or X toggles selection, Shift selects a range, Esc returns focus to
// the canvas, inline filtering runs debounced over the existing index, and the
// list stays bounded at 200 rows per page with a Load more footer.
export default function DrawingObjectList({ session, announce, viewerRef = null, onEscapeToCanvas = null }) {
  const objects = useDrawingObjects()
  const [focusResult, setFocusResult] = useState(null)
  const [filterInput, setFilterInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const [windowStart, setWindowStart] = useState(0)
  const [visibleLimit, setVisibleLimit] = useState(OBJECT_PAGE_SIZE)
  const [activeId, setActiveId] = useState(null)
  const [localAnnouncement, setLocalAnnouncement] = useState('')

  const prefix = useId()
  const filterId = `${prefix}-filter`
  const listId = `${prefix}-listbox`
  const focusReasonId = `${prefix}-active-focus-reason`

  const explorerRef = useRef(null)
  const listRef = useRef(null)
  const rowRefs = useRef(new Map())
  const pendingFocusIdRef = useRef(null)
  const pendingScrollIdRef = useRef(null)
  const anchor = useRef(null)
  const press = useRef(null)
  const lastPointer = useRef(null)
  const swallowClick = useRef(false)
  const touchSelecting = useRef(false)
  const live = useRef(null)
  const internalSelectionRef = useRef(false)
  const prevSelectionKeyRef = useRef(null)

  const speak = useCallback((text) => {
    if (!text) return
    if (typeof announce === 'function') {
      announce(text)
      return
    }
    setLocalAnnouncement('')
    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => setLocalAnnouncement(text))
    } else {
      setLocalAnnouncement(text)
    }
  }, [announce])

  // Debounce inline filter queries by 100 ms.
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedQuery(filterInput)
      setWindowStart(0)
      setVisibleLimit(OBJECT_PAGE_SIZE)
    }, OBJECT_FILTER_DEBOUNCE_MS)
    return () => clearTimeout(timer)
  }, [filterInput])

  // Reset filter and paging when switching documents.
  useEffect(() => {
    setFilterInput('')
    setDebouncedQuery('')
    setWindowStart(0)
    setVisibleLimit(OBJECT_PAGE_SIZE)
    setActiveId(null)
    anchor.current = null
  }, [session.documentId])

  useEffect(() => () => { if (press.current) clearTimeout(press.current.timer) }, [])

  // Reuse the published drawing object index whenever it matches this document.
  // Only build a memoized fallback once per document/entities change if rendered standalone.
  const expectedKey = `engine:${session.documentId}`
  const contextIndex = objects?.index?.drawingKey === expectedKey ? objects.index : null
  const fallbackIndex = useMemo(() => (
    contextIndex ? null : buildDrawingObjectIndex({
      drawingKey: expectedKey,
      entities: session.entities,
    })
  ), [contextIndex, expectedKey, session.entities])
  const activeIndex = contextIndex || fallbackIndex

  const entityLookups = useMemo(() => {
    const byId = new Map()
    const byHandle = new Map()
    for (const entity of session.entities || []) {
      if (!entity) continue
      const id = String(entity.id)
      byId.set(id, entity)
      const handle = hexHandle(entity.id).toUpperCase()
      if (handle && !byHandle.has(handle)) byHandle.set(handle, entity)
      if (entity.handle != null) {
        const rawHandle = String(entity.handle).replace(/^0x/i, '').toUpperCase()
        if (rawHandle && !byHandle.has(rawHandle)) byHandle.set(rawHandle, entity)
      }
    }
    return { byId, byHandle }
  }, [session.entities])

  // Filtering runs over the existing index, never a fresh geometry walk.
  const matchedRecords = useMemo(
    () => filterDrawingObjectIndex(activeIndex, debouncedQuery),
    [activeIndex, debouncedQuery],
  )

  const filteredRows = useMemo(() => {
    const rows = []
    const seen = new Set()
    const pushEntity = (entity, record) => {
      const identity = String(entity.id)
      if (seen.has(identity)) return
      seen.add(identity)
      rows.push({
        identity,
        entity,
        record,
        handle: record.handles?.[0] || hexHandle(entity.id),
        layer: record.layer || entity.layer || '0',
        readOnly: entity.editable === false,
      })
    }
    for (const record of matchedRecords) {
      if (record.engineIds?.length) {
        for (const engineId of record.engineIds) {
          const entity = entityLookups.byId.get(engineId)
          if (entity) pushEntity(entity, record)
        }
      } else if (record.handles?.length) {
        for (const handle of record.handles) {
          const entity = entityLookups.byHandle.get(handle)
          if (entity) pushEntity(entity, record)
        }
      }
    }
    return rows
  }, [matchedRecords, entityLookups])

  const selectedIds = session.selectedIds || []
  const selected = useMemo(() => new Set(selectedIds.map(String)), [selectedIds])
  live.current = { selected }

  const totalCount = filteredRows.length
  const safeWindowStart = totalCount === 0 ? 0 : Math.min(windowStart, Math.max(0, totalCount - 1))
  const visibleRows = useMemo(
    () => filteredRows.slice(safeWindowStart, safeWindowStart + visibleLimit),
    [filteredRows, safeWindowStart, visibleLimit],
  )

  const resolvedActiveId = useMemo(() => {
    if (visibleRows.length === 0) return null
    if (activeId !== null && visibleRows.some((row) => row.identity === activeId)) return activeId
    for (let i = selectedIds.length - 1; i >= 0; i -= 1) {
      const id = String(selectedIds[i])
      if (visibleRows.some((row) => row.identity === id)) return id
    }
    return visibleRows[0].identity
  }, [activeId, visibleRows, selectedIds])

  const activeRow = useMemo(
    () => visibleRows.find((row) => row.identity === resolvedActiveId) || null,
    [visibleRows, resolvedActiveId],
  )

  const latestViewRef = useRef(null)
  latestViewRef.current = { filteredRows, safeWindowStart, visibleLimit, speak }

  // Scroll the matching row into view whenever selection changes (including canvas clicks).
  const selectionKey = selectedIds.map(String).join(',')
  useEffect(() => {
    const previousKey = prevSelectionKeyRef.current
    if (previousKey === selectionKey) return
    const changed = previousKey !== null
    prevSelectionKeyRef.current = selectionKey
    const wasInternal = internalSelectionRef.current
    internalSelectionRef.current = false
    if (!selectionKey) return
    const ids = selectionKey.split(',')
    const targetId = ids[ids.length - 1]
    const { filteredRows: rows, safeWindowStart: start, visibleLimit: limit, speak: announceSelection } = latestViewRef.current
    const matchIndex = rows.findIndex((row) => row.identity === targetId)
    if (matchIndex < 0) return
    if (matchIndex < start || matchIndex >= start + limit) {
      setWindowStart(Math.max(0, matchIndex - Math.floor(OBJECT_PAGE_SIZE / 2)))
      setVisibleLimit(OBJECT_PAGE_SIZE)
    }
    setActiveId(targetId)
    const existingNode = rowRefs.current.get(targetId)
    if (existingNode?.isConnected) {
      pendingScrollIdRef.current = null
      existingNode.scrollIntoView?.({ block: 'nearest' })
    } else {
      pendingScrollIdRef.current = targetId
    }
    if (changed && !wasInternal) {
      const row = rows[matchIndex]
      if (row) announceSelection(`Selected ${rowLabel(row)}`)
    }
  }, [selectionKey])

  useLayoutEffect(() => {
    const scrollTarget = pendingScrollIdRef.current
    if (scrollTarget) {
      const node = rowRefs.current.get(scrollTarget)
      if (node?.isConnected) {
        pendingScrollIdRef.current = null
        node.scrollIntoView?.({ block: 'nearest' })
      }
    }
    const focusTarget = pendingFocusIdRef.current
    if (focusTarget) {
      const node = rowRefs.current.get(focusTarget)
      if (node?.isConnected) {
        pendingFocusIdRef.current = null
        node.focus()
        node.scrollIntoView?.({ block: 'nearest' })
      }
    }
  })

  const returnFocusToCanvas = useCallback(() => {
    if (focusCanvasElement(viewerRef, onEscapeToCanvas)) {
      speak('Returned focus to drawing canvas')
    }
  }, [viewerRef, onEscapeToCanvas, speak])

  // Claim Escape while focus is inside the explorer so the global ladder does not intercept it.
  useEscapeOwner('drawing-object-explorer', true, returnFocusToCanvas, {
    layer: 'menu',
    scope: explorerRef,
    scoped: true,
  })

  const focusOption = useCallback((identity) => {
    if (identity == null) return
    setActiveId(identity)
    const node = rowRefs.current.get(identity)
    if (node?.isConnected) {
      node.focus()
      node.scrollIntoView?.({ block: 'nearest' })
    } else {
      pendingFocusIdRef.current = identity
    }
  }, [])

  const cancelPress = () => {
    if (press.current) clearTimeout(press.current.timer)
    press.current = null
  }

  const selectSingleRow = (row) => {
    if (row.readOnly) {
      speak(DRAWING_OBJECT_REASONS.readOnly)
      return
    }
    anchor.current = row.identity
    internalSelectionRef.current = true
    session.actions.selectReplace([row.entity.id])
    speak(`Selected ${rowLabel(row)}`)
  }

  const toggleRow = (row) => {
    if (row.readOnly) {
      speak(DRAWING_OBJECT_REASONS.readOnly)
      return
    }
    const wasSelected = selected.has(row.identity)
    anchor.current = row.identity
    internalSelectionRef.current = true
    session.actions.selectToggle(row.entity.id)
    speak(wasSelected ? `Deselected ${rowLabel(row)}` : `Selected ${rowLabel(row)}`)
  }

  // The anchor is the last row selected alone or toggled; failing that, the
  // newest visible selected row; failing that, the target row itself.
  const anchorFor = (identity) => {
    const visibleIds = new Set(filteredRows.map((row) => row.identity))
    if (anchor.current !== null && visibleIds.has(anchor.current)) return anchor.current
    for (let i = selectedIds.length - 1; i >= 0; i -= 1) {
      if (visibleIds.has(String(selectedIds[i]))) return String(selectedIds[i])
    }
    return identity
  }

  const selectRange = (row, add) => {
    if (row.readOnly) {
      speak(DRAWING_OBJECT_REASONS.readOnly)
      return
    }
    const from = anchorFor(row.identity)
    anchor.current = from
    const ids = rangeIds(filteredRows.map((item) => item.entity), from, row.identity)
    const nextIds = add ? [...selectedIds, ...ids] : ids
    internalSelectionRef.current = true
    session.actions.selectReplace(nextIds)
    const count = new Set(nextIds.map(String)).size
    speak(`${count} ${count === 1 ? 'object' : 'objects'} selected`)
  }

  const activeRecord = activeRow?.record || null
  const canFocusActive = !!activeRecord && validObjectBounds(activeRecord.bounds) && typeof objects?.focus === 'function'
  const focusActiveObject = () => {
    const report = (text) => {
      setFocusResult({ documentId: session.documentId, text })
      speak(text)
    }
    if (!canFocusActive) {
      report(humanizeError(activeRecord ? DRAWING_OBJECT_REASONS.bounds : DRAWING_OBJECT_REASONS.missing))
      return
    }
    const result = objects.focus(activeRecord.id)
    if (result?.ok) report(`Focused ${activeRecord.name}`)
    else report(focusFailure(result?.reason))
  }

  const shownCount = visibleRows.length
  const remainingAfter = Math.max(0, totalCount - (safeWindowStart + shownCount))
  const nextBatch = Math.min(OBJECT_PAGE_SIZE, remainingAfter)

  return (
    <div ref={explorerRef} className="drawing-object-explorer" data-testid="drawing-object-explorer">
      <div className="drawing-object-toolbar">
        <div className="drawing-object-filter">
          <label htmlFor={filterId} className="drawing-object-filter-label">Filter objects</label>
          <input
            id={filterId}
            type="search"
            className="drawing-object-filter-input"
            value={filterInput}
            placeholder="Type, layer, handle, or label"
            autoComplete="off"
            aria-controls={listId}
            onChange={(event) => setFilterInput(event.target.value)}
            onKeyDown={(event) => {
              if (isCompositionKey(event) || event.nativeEvent?.isComposing) return
              if (event.key === 'ArrowDown' && visibleRows.length > 0) {
                event.preventDefault()
                focusOption(resolvedActiveId ?? visibleRows[0].identity)
              } else if (event.key === 'Escape') {
                event.preventDefault()
                event.stopPropagation()
                returnFocusToCanvas()
              }
            }}
          />
        </div>
        {activeRow && (
          <div className="drawing-object-actions">
            <button
              type="button"
              data-object-action="focus"
              onClick={focusActiveObject}
              aria-disabled={!canFocusActive || undefined}
              aria-describedby={!canFocusActive ? focusReasonId : undefined}
            >
              Focus
            </button>
          </div>
        )}
      </div>

      {focusResult?.documentId === session.documentId && (
        <p className="drawing-object-reason">{focusResult.text}</p>
      )}
      {activeRow && !canFocusActive && (
        <span id={focusReasonId} className="drawing-object-reason">
          {activeRecord ? DRAWING_OBJECT_REASONS.bounds : DRAWING_OBJECT_REASONS.missing}
        </span>
      )}

      {visibleRows.length === 0 ? (
        <p className="drawing-object-empty" role="status">
          {debouncedQuery.trim() ? 'No matching objects.' : 'No drawing objects are loaded.'}
        </p>
      ) : (
        <ul
          ref={listRef}
          id={listId}
          role="listbox"
          className="drawing-object-list"
          aria-label="Drawing objects"
          aria-multiselectable="true"
        >
          {visibleRows.map((row, index) => {
            const { identity, entity, record, handle, layer, readOnly } = row
            const inSelection = selected.has(identity)
            const focused = !!record && objects?.focusId === record.id
            const isActive = identity === resolvedActiveId
            const selectionReasonId = `${prefix}-${identity}-selection`
            return (
              <li
                key={identity}
                ref={(node) => {
                  if (node) rowRefs.current.set(identity, node)
                  else rowRefs.current.delete(identity)
                }}
                id={`${prefix}-opt-${identity}`}
                role="option"
                tabIndex={isActive ? 0 : -1}
                aria-selected={inSelection ? 'true' : 'false'}
                aria-disabled={readOnly ? 'true' : undefined}
                aria-describedby={readOnly ? selectionReasonId : undefined}
                data-object-id={identity}
                data-selected={inSelection ? 'true' : undefined}
                data-focused={focused ? 'true' : undefined}
                onFocus={() => setActiveId(identity)}
                onClick={(event) => {
                  const pointer = lastPointer.current
                  lastPointer.current = null
                  if (swallowClick.current) {
                    // The release that ends a long press is not a second tap.
                    swallowClick.current = false
                    event.preventDefault()
                    return
                  }
                  setActiveId(identity)
                  event.currentTarget.focus()
                  // Touch selection ends once the selection is empty again.
                  if (selected.size === 0) touchSelecting.current = false
                  const intent = clickIntent(event)
                  const touchTap = !intent && pointer === 'touch' && touchSelecting.current
                  if (intent === 'range' || intent === 'rangeAdd') {
                    event.preventDefault()
                    selectRange(row, intent === 'rangeAdd')
                  } else if (intent === 'toggle' || touchTap) {
                    event.preventDefault()
                    toggleRow(row)
                  } else {
                    selectSingleRow(row)
                  }
                }}
                onKeyDown={(event) => {
                  swallowClick.current = false
                  if (isCompositionKey(event) || event.nativeEvent?.isComposing) return
                  if (event.key === 'ArrowDown') {
                    event.preventDefault()
                    const next = visibleRows[Math.min(index + 1, visibleRows.length - 1)]
                    if (next) focusOption(next.identity)
                    return
                  }
                  if (event.key === 'ArrowUp') {
                    event.preventDefault()
                    const prev = visibleRows[Math.max(index - 1, 0)]
                    if (prev) focusOption(prev.identity)
                    return
                  }
                  if (event.key === 'Home') {
                    event.preventDefault()
                    if (visibleRows[0]) focusOption(visibleRows[0].identity)
                    return
                  }
                  if (event.key === 'End') {
                    event.preventDefault()
                    const last = visibleRows[visibleRows.length - 1]
                    if (last) focusOption(last.identity)
                    return
                  }
                  if (event.key === 'PageDown') {
                    event.preventDefault()
                    const next = visibleRows[Math.min(index + PAGE_JUMP_ROWS, visibleRows.length - 1)]
                    if (next) focusOption(next.identity)
                    return
                  }
                  if (event.key === 'PageUp') {
                    event.preventDefault()
                    const prev = visibleRows[Math.max(index - PAGE_JUMP_ROWS, 0)]
                    if (prev) focusOption(prev.identity)
                    return
                  }
                  if (event.key === 'Enter') {
                    event.preventDefault()
                    if (event.shiftKey) selectRange(row, !!(event.ctrlKey || event.metaKey))
                    else if (event.ctrlKey || event.metaKey) toggleRow(row)
                    else selectSingleRow(row)
                    return
                  }
                  if (event.key === ' ' || isToggleKey(event.nativeEvent)) {
                    event.preventDefault()
                    toggleRow(row)
                    return
                  }
                  if (event.key === 'Escape') {
                    event.preventDefault()
                    event.stopPropagation()
                    returnFocusToCanvas()
                  }
                }}
                onPointerDown={(event) => {
                  lastPointer.current = event.pointerType || null
                  swallowClick.current = false
                  cancelPress()
                  if (event.pointerType !== 'touch') return
                  const timer = setTimeout(() => {
                    press.current = null
                    swallowClick.current = true
                    if (readOnly) { speak(DRAWING_OBJECT_REASONS.readOnly); return }
                    touchSelecting.current = true
                    anchor.current = identity
                    if (!live.current.selected.has(identity)) {
                      internalSelectionRef.current = true
                      session.actions.selectToggle(entity.id)
                      speak(`Selected ${rowLabel(row)}`)
                    }
                  }, LONG_PRESS_MS)
                  press.current = { timer, x: event.clientX, y: event.clientY }
                }}
                onPointerMove={(event) => {
                  const start = press.current
                  if (start && Math.hypot(event.clientX - start.x, event.clientY - start.y) > LONG_PRESS_SLOP_PX) cancelPress()
                }}
                onPointerUp={cancelPress}
                onPointerCancel={cancelPress}
                onContextMenu={(event) => { if (swallowClick.current) event.preventDefault() }}
              >
                <strong>{record?.name || `${entity.type} · handle ${handle}`}</strong>
                {record?.path && <span className="drawing-object-path">{record.path}</span>}
                <span className="drawing-object-meta">
                  {entity.type} on layer {layer} · #{handle} · {objectGeometryDescription(entity)}
                  {entity.closed ? ' · closed' : ''}
                  {entity.vertices?.length > 0 && (
                    <span className="cad-edit-entity-verts">
                      {' '}({entity.vertices.slice(0, 2).map((v) => `${fmt(v[0])},${fmt(v[1])}`).join(' -> ')}
                      {entity.vertices.length > 2 ? ' ...' : ''})
                    </span>
                  )}
                </span>
                <span className="drawing-object-state">
                  {inSelection && <span>Selected</span>}
                  {focused && <span>Focused</span>}
                  {readOnly && <span>Read-only</span>}
                </span>
                {readOnly && (
                  <span id={selectionReasonId} className="drawing-object-reason">
                    {DRAWING_OBJECT_REASONS.readOnly}
                  </span>
                )}
              </li>
            )
          })}
        </ul>
      )}

      <div className="drawing-object-footer" data-testid="drawing-object-footer">
        <span className="drawing-object-count">
          {formatCount(shownCount)} of {formatCount(totalCount)} {totalCount === 1 ? 'object' : 'objects'}
        </span>
        <div className="drawing-object-pager">
          {safeWindowStart > 0 && (
            <button
              type="button"
              className="drawing-object-load-more"
              onClick={() => {
                setWindowStart(0)
                setVisibleLimit(OBJECT_PAGE_SIZE)
              }}
            >
              Show from start
            </button>
          )}
          {remainingAfter > 0 && (
            <button
              type="button"
              className="drawing-object-load-more"
              onClick={() => setVisibleLimit((limit) => limit + OBJECT_PAGE_SIZE)}
            >
              Load {formatCount(nextBatch)} more
            </button>
          )}
        </div>
      </div>

      {typeof announce !== 'function' && (
        <LiveRegion role="status" atomic visuallyHidden={HIDE_WITH_STYLE}>
          {localAnnouncement}
        </LiveRegion>
      )}
    </div>
  )
}

export { DrawingObjectList as ObjectExplorer }
