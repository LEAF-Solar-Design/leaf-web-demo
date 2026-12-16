import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import EscCap from './EscCap.jsx'
import { listSessions } from '../converse.js'
import { isCompositionKey } from '../lib/keyComposition.js'
import { MAX_SEARCH_GROUP_ROWS, searchWorkspace } from '../lib/palette.js'
import { getLoadedSessions, rememberLoadedSessions, resumeConversationRow } from '../lib/conversationResume.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { useDrawingObjects } from '../site/DrawingObjectsContext.jsx'

export default function WorkspaceSearchDialog({
  open,
  onClose,
  mock = false,
  signedIn = false,
  projects = [],
  drawings = [],
  drawingObjectsIndex = null,
  threads = null,
  builds = [],
  onOpenProject = null,
  onOpenDrawing = null,
  onOpenDrawingObject = null,
  onOpenThread = null,
  onResumeConversation = null,
  onOpenBuild = null,
  listSessionsFn = listSessions,
}) {
  const rootRef = useRef(null)
  const inputRef = useRef(null)
  const openerRef = useRef(null)
  const fetchGenRef = useRef(0)
  const drawingObjects = useDrawingObjects()
  const [query, setQuery] = useState('')
  const [activeIndex, setActiveIndex] = useState(0)
  const [loadedThreads, setLoadedThreads] = useState(() => (Array.isArray(threads) ? threads : (getLoadedSessions() || [])))
  const [threadsLoading, setThreadsLoading] = useState(false)
  const [openError, setOpenError] = useState(null)

  const close = useCallback(() => {
    const dialog = rootRef.current
    if (dialog?.open) {
      if (typeof dialog.close === 'function') dialog.close()
      else dialog.removeAttribute('open')
    }
    openerRef.current?.focus()
    onClose?.()
  }, [onClose])

  useEffect(() => {
    if (!open) return undefined
    const dialog = rootRef.current
    const opener = document.activeElement
    openerRef.current = opener
    setQuery('')
    setActiveIndex(0)
    setOpenError(null)
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal === 'function') dialog.showModal()
      else dialog.setAttribute('open', '')
    }
    inputRef.current?.focus()
    return () => {
      if (dialog?.open) {
        if (typeof dialog.close === 'function') dialog.close()
        else dialog.removeAttribute('open')
      }
      opener?.focus()
    }
  }, [open])

  // Load conversation threads once when opened if not already loaded in memory.
  // No new endpoint and no polling: uses the existing GET /api/sessions route.
  useEffect(() => {
    if (!open) return undefined
    if (Array.isArray(threads)) {
      setLoadedThreads(threads)
      setThreadsLoading(false)
      return undefined
    }
    const cached = getLoadedSessions()
    if (Array.isArray(cached)) {
      setLoadedThreads(cached)
      setThreadsLoading(false)
      return undefined
    }
    if (!signedIn || mock) {
      setLoadedThreads([])
      setThreadsLoading(false)
      return undefined
    }
    const generation = ++fetchGenRef.current
    let alive = true
    setThreadsLoading(true)
    listSessionsFn({ limit: 50 })
      .then((page) => {
        if (!alive || generation !== fetchGenRef.current) return
        const sessions = Array.isArray(page?.sessions) ? page.sessions : []
        rememberLoadedSessions(sessions)
        setLoadedThreads(sessions)
      })
      .catch(() => {
        if (!alive || generation !== fetchGenRef.current) return
        setLoadedThreads([])
      })
      .finally(() => {
        if (alive && generation === fetchGenRef.current) setThreadsLoading(false)
      })
    return () => { alive = false }
  }, [open, threads, signedIn, mock, listSessionsFn])

  useEscapeOwner('workspace-search', open, close, { layer: 'sheet', scope: rootRef })

  useEffect(() => {
    if (!open) return undefined
    const onDoc = (event) => {
      if (rootRef.current && !rootRef.current.contains(event.target)) close()
    }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [open, close])

  const resolvedObjectIndex = drawingObjectsIndex ?? drawingObjects?.index ?? null
  const resolvedOpenDrawingObject = useCallback((record) => {
    if (typeof onOpenDrawingObject === 'function') return onOpenDrawingObject(record)
    return drawingObjects?.focus?.(record?.id)
  }, [onOpenDrawingObject, drawingObjects])

  const resolvedOpenThread = useCallback(async (thread) => {
    if (typeof onOpenThread === 'function') return onOpenThread(thread)
    return resumeConversationRow(thread, onResumeConversation)
  }, [onOpenThread, onResumeConversation])

  const resolvedOpenProject = useCallback((project) => {
    const pid = project?.project_id || project?.id
    if (pid) return onOpenProject?.(pid)
    return undefined
  }, [onOpenProject])

  const results = useMemo(() => searchWorkspace({
    query,
    projects,
    drawings,
    drawingObjectsIndex: resolvedObjectIndex,
    threads: Array.isArray(threads) ? threads : loadedThreads,
    builds,
    onOpenProject: resolvedOpenProject,
    onOpenDrawing,
    onOpenDrawingObject: resolvedOpenDrawingObject,
    onOpenThread: resolvedOpenThread,
    onOpenBuild,
    limit: MAX_SEARCH_GROUP_ROWS,
  }), [
    query,
    projects,
    drawings,
    resolvedObjectIndex,
    threads,
    loadedThreads,
    builds,
    resolvedOpenProject,
    onOpenDrawing,
    resolvedOpenDrawingObject,
    resolvedOpenThread,
    onOpenBuild,
  ])

  const flatRows = results.flatRows
  const clampedIndex = Math.min(activeIndex, Math.max(0, flatRows.length - 1))

  useEffect(() => {
    setActiveIndex(0)
  }, [query])

  const activateRow = useCallback(async (row) => {
    if (!row || typeof row.onSelect !== 'function') return
    setOpenError(null)
    try {
      const outcome = await row.onSelect()
      if (outcome && outcome.ok === false) {
        if (!outcome.stale) setOpenError(outcome.error || 'Could not open this item.')
        return
      }
      close()
    } catch {
      setOpenError('Could not open this item.')
    }
  }, [close])

  const onInputKeyDown = (event) => {
    if (isCompositionKey(event)) return
    if (event.key === 'ArrowDown' && flatRows.length > 0) {
      event.preventDefault()
      setActiveIndex((clampedIndex + 1) % flatRows.length)
      return
    }
    if (event.key === 'ArrowUp' && flatRows.length > 0) {
      event.preventDefault()
      setActiveIndex((clampedIndex - 1 + flatRows.length) % flatRows.length)
      return
    }
    if (event.key === 'Home' && flatRows.length > 0) {
      event.preventDefault()
      setActiveIndex(0)
      return
    }
    if (event.key === 'End' && flatRows.length > 0) {
      event.preventDefault()
      setActiveIndex(flatRows.length - 1)
      return
    }
    if (event.key === 'Enter' && !event.shiftKey && flatRows[clampedIndex]) {
      event.preventDefault()
      void activateRow(flatRows[clampedIndex])
    }
  }

  if (!open) return null

  let runningIndex = 0

  return (
    <dialog
      className="resolver workspace-search-dialog"
      role="dialog"
      aria-label="Search workspace"
      ref={rootRef}
      onCancel={(event) => { event.preventDefault(); close() }}
      style={{
        position: 'fixed',
        left: 16,
        right: 16,
        top: 72,
        margin: '0 auto',
        maxWidth: 680,
        maxHeight: 'calc(100dvh - 140px)',
        overflowY: 'auto',
        zIndex: 85,
      }}
    >
      <div className="resolver-header" style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
        <span>Search projects, drawings, threads, and builds</span>
        <EscCap type="button" onClick={close} label="Close" />
      </div>
      <div style={{ padding: '8px 12px' }}>
        <input
          ref={inputRef}
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={onInputKeyDown}
          placeholder="Search projects, drawings, threads, or builds"
          aria-label="Search projects, drawings, threads, and builds"
          role="combobox"
          aria-autocomplete="list"
          aria-expanded="true"
          aria-controls="workspace-search-listbox"
          aria-activedescendant={flatRows[clampedIndex] ? `ws-search-opt-${clampedIndex}` : undefined}
          style={{ width: '100%' }}
        />
      </div>
      {threadsLoading && <div className="resolver-header" role="status">Loading threads…</div>}
      {openError && <div className="resolver-header" role="alert">{openError}</div>}
      <ul
        id="workspace-search-listbox"
        role="listbox"
        aria-label="Workspace search results"
        style={{ listStyle: 'none', margin: 0, padding: 0 }}
      >
        {results.groups.length === 0 && !threadsLoading && (
          <li className="resolver-header" role="presentation">
            {query.trim() ? `No matches for "${query.trim()}"` : 'No items to search yet.'}
          </li>
        )}
        {results.groups.map((group) => (
          <Fragment key={group.kind}>
            <li className="resolver-header" role="presentation" data-search-group={group.kind}>
              {group.label} · {group.countLabel}
            </li>
            {group.rows.map((row) => {
              const rowIndex = runningIndex
              runningIndex += 1
              const active = rowIndex === clampedIndex
              return (
                <li
                  key={row.id}
                  id={`ws-search-opt-${rowIndex}`}
                  className={`resolver-row${active ? ' active' : ''}`}
                  role="option"
                  data-kind={row.kind}
                  aria-selected={active}
                  onMouseEnter={() => setActiveIndex(rowIndex)}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => { void activateRow(row) }}
                >
                  <span className="lbar" aria-hidden="true" />
                  <span className="label">
                    {row.label}
                    {row.description && <span className="dim"> · {row.description}</span>}
                  </span>
                  <span className="count">{row.kind}</span>
                </li>
              )
            })}
          </Fragment>
        ))}
      </ul>
    </dialog>
  )
}
