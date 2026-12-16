import { useEffect, useMemo, useRef, useState } from 'react'
import { humanizeError } from '../errorHumanize.js'
import { isCompositionKey } from '../lib/keyComposition.js'
import { describeListState } from '../fetchBudget.js'
import { format, isPlainLeftClick, isRouteSurface, parse } from '../lib/urlState.js'
import { subscribeBeforeLogout } from '../auth.js'
import {
  addRecentProject,
  groupProjectsByPins,
  readProjectPrincipal,
  readRecentProjects,
  subscribeRecentProjects,
  togglePinnedProject,
  writeRecentProjects,
} from '../lib/recentProjects.js'

// First-run project entry for the board. The workspace controller owns all IO.
export function ProjectStartPanel({
  bootstrapState = 'unknown', projects = [], projectsLoaded = false,
  projectsLoading = false, openProjectId, projectsError, projectsErrorStatus = null,
  orgId = null, storage, principalId,
  orgBusy = false, projectBusy = false, orgDraftError, projectDraftError,
  orgConflict = false, drawingMounted = false,
  onCreateOrg, onCreateProject, onOpenProject, onLoadProjects, onAttachDrawing, onOpenSearch = null,
}) {
  const [orgName, setOrgName] = useState('My workspace')
  const [projectName, setProjectName] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState(null)
  const [syncTick, setSyncTick] = useState(0)
  const [openMenuId, setOpenMenuId] = useState(null)
  const inFlight = useRef(false)
  const rows = useRef([])
  const listRef = useRef(null)
  const busy = pending || orgBusy || projectBusy

  useEffect(() => {
    const bump = () => setSyncTick((tick) => tick + 1)
    const offRecent = subscribeRecentProjects(bump)
    const offLogout = subscribeBeforeLogout(() => {
      setOpenMenuId(null)
      bump()
    })
    return () => { offRecent(); offLogout() }
  }, [])

  const resolvedPrincipal = useMemo(
    () => (principalId !== undefined ? principalId : readProjectPrincipal(storage, orgId)),
    [principalId, storage, orgId, syncTick],
  )
  const storedHistory = useMemo(
    () => readRecentProjects(resolvedPrincipal, storage),
    [resolvedPrincipal, storage, syncTick],
  )
  const [historyState, setHistoryState] = useState(() => ({ principalId: resolvedPrincipal, value: storedHistory }))
  useEffect(() => {
    setHistoryState({ principalId: resolvedPrincipal, value: storedHistory })
  }, [resolvedPrincipal, storedHistory])
  const history = historyState.principalId === resolvedPrincipal ? historyState.value : storedHistory

  const grouped = useMemo(
    () => groupProjectsByPins(projects, history, resolvedPrincipal),
    [projects, history, resolvedPrincipal],
  )
  const orderedProjects = grouped.ordered
  const pinnedIds = useMemo(() => new Set(grouped.pinned.map((project) => project.project_id || project.id)), [grouped.pinned])

  useEffect(() => {
    if (!openMenuId) return undefined
    const onDocClick = (event) => {
      if (listRef.current && !listRef.current.contains(event.target)) setOpenMenuId(null)
    }
    const onKeyDown = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        setOpenMenuId(null)
      }
    }
    document.addEventListener('mousedown', onDocClick)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onDocClick)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [openMenuId])

  const remember = (nextValue) => {
    if (!resolvedPrincipal) return
    writeRecentProjects(resolvedPrincipal, nextValue, storage)
    setHistoryState({ principalId: resolvedPrincipal, value: nextValue })
  }

  const openProjectRow = (pid) => {
    remember(addRecentProject(history, pid))
    setOpenMenuId(null)
    onOpenProject(pid)
  }

  const submitOnEnter = (event) => {
    if (isCompositionKey(event)) return
    if (event.key !== 'Enter' || event.nativeEvent.isComposing) return
    event.preventDefault()
    event.currentTarget.form?.requestSubmit()
  }
  const submit = async (kind, attach = false) => {
    const name = (kind === 'org' ? orgName : projectName).trim()
    if (!name || busy || inFlight.current) return
    inFlight.current = true
    setPending(true)
    setError(null)
    try {
      const result = await (kind === 'org' ? onCreateOrg(name) : onCreateProject(name))
      if (!result) return
      if (kind === 'org') setOrgName('My workspace')
      else {
        setProjectName('')
        const id = result.project_id || result.id
        if (attach && id && onAttachDrawing) await onAttachDrawing(id)
      }
    } catch (failure) { setError(humanizeError(failure)) }
    finally { inFlight.current = false; setPending(false) }
  }
  const retry = async () => {
    try { await onLoadProjects?.() }
    catch (failure) { setError(humanizeError(failure)) }
  }

  if (openProjectId) return null
  if (bootstrapState === 'unavailable') {
    const unavailableMessage = error || (projectsError ? humanizeError(projectsError) : 'Workspace projects are unavailable. Please retry.')
    const failedState = describeListState({
      noun: 'projects',
      loading: false,
      loaded: false,
      error: unavailableMessage,
      errorStatus: projectsErrorStatus,
      totalCount: 0,
      visibleCount: 0,
      sentences: {
        noAccess: 'You do not have access to projects in this workspace.',
        failed: unavailableMessage,
      },
      actions: { noAccess: 'Retry', failed: 'Retry' },
    })
    return (
      <section aria-label="Workspace projects" data-list-state={failedState.kind}>
        <p role={failedState.role}>{failedState.sentence}</p>
        <button type="button" onClick={retry}>{failedState.actionLabel}</button>
      </section>
    )
  }
  if (bootstrapState === 'unknown') return <p role="status">Loading workspace projects…</p>
  if (bootstrapState === 'unbound') return (
    <section aria-label="Create your workspace">
      <h2>Create your workspace</h2>
      <form onSubmit={(event) => { event.preventDefault(); submit('org') }}>
        <label>Workspace name<input value={orgName} onChange={(event) => setOrgName(event.target.value)} onKeyDown={submitOnEnter} required /></label>
        <button type="submit" aria-disabled={busy} title={busy ? 'Workspace creation is in progress.' : undefined}>
          {busy ? 'Creating…' : 'Create workspace'}
        </button>
        {(orgDraftError || error) && <p role="alert">{orgDraftError || error}</p>}
      </form>
      {orgConflict && <button type="button" onClick={retry}>Use my existing workspace</button>}
    </section>
  )
  return (
    <section aria-label="Workspace projects">
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
        <h2>Open a project</h2>
        {typeof onOpenSearch === 'function' && (
          <button type="button" className="chip-act" onClick={onOpenSearch}>Search workspace</button>
        )}
      </div>
      {projectsLoading && <p role="status">Loading projects...</p>}
      {!projectsLoading && projectsError && (() => {
        const failedState = describeListState({
          noun: 'projects',
          loading: false,
          loaded: false,
          error: projectsError,
          errorStatus: projectsErrorStatus,
          totalCount: 0,
          visibleCount: 0,
          sentences: {
            noAccess: 'You do not have access to projects in this workspace.',
            failed: humanizeError(projectsError),
          },
          actions: { noAccess: 'Retry', failed: 'Retry' },
        })
        return (
          <div role={failedState.role} data-list-state={failedState.kind}>
            <p>{failedState.sentence}</p>
            <button type="button" onClick={retry}>{failedState.actionLabel}</button>
          </div>
        )
      })()}
      {!projectsLoading && !projectsError && projectsLoaded && orderedProjects.length === 0 && <p>No projects yet.</p>}
      <ul aria-label="Projects" ref={listRef}>
        {orderedProjects.map((project, index) => {
          const pid = project.project_id || project.id
          const isPinned = pinnedIds.has(pid)
          const menuOpen = openMenuId === pid
          const currentBase = typeof window !== 'undefined' ? window.location.href : undefined
          const currentPath = typeof window !== 'undefined' ? window.location.pathname : '/app'
          const currentView = currentBase ? parse(currentBase).view : null
          const href = format(
            { projectId: pid, drawingId: null, view: isRouteSurface(currentView) ? currentView : null },
            currentBase ? { base: currentBase, pathname: currentPath === '/' ? '/app' : currentPath } : undefined,
          )
          return (
            <li
              key={pid}
              data-project-id={pid}
              data-pinned={isPinned ? 'true' : undefined}
              style={{ display: 'flex', alignItems: 'center', gap: 6, position: 'relative' }}
            >
              <a
                href={href}
                ref={(node) => { rows.current[index] = node }}
                onClick={(event) => {
                  if (!isPlainLeftClick(event)) return
                  event.preventDefault()
                  openProjectRow(pid)
                }}
                onKeyDown={(event) => {
                  if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
                  event.preventDefault()
                  rows.current[(index + (event.key === 'ArrowDown' ? 1 : orderedProjects.length - 1)) % orderedProjects.length]?.focus()
                }}
              >
                {project.name}
              </a>
              {isPinned && <span className="dim" data-pinned-badge="true">Pinned</span>}
              {resolvedPrincipal && (
                <>
                  <button
                    type="button"
                    className="chip-act"
                    aria-haspopup="menu"
                    aria-expanded={menuOpen}
                    aria-label={`Actions for ${project.name}`}
                    onClick={() => setOpenMenuId((current) => (current === pid ? null : pid))}
                  >
                    More
                  </button>
                  {menuOpen && (
                    <div role="menu" aria-label={`${project.name} actions`}>
                      <button
                        type="button"
                        role="menuitem"
                        aria-label={`${isPinned ? 'Unpin' : 'Pin'} ${project.name}`}
                        onClick={() => {
                          remember(togglePinnedProject(history, pid))
                          setOpenMenuId(null)
                        }}
                      >
                        {isPinned ? 'Unpin' : 'Pin'}
                      </button>
                    </div>
                  )}
                </>
              )}
            </li>
          )
        })}
      </ul>
      <form onSubmit={(event) => { event.preventDefault(); submit('project') }}>
        <label>Project name<input value={projectName} onChange={(event) => setProjectName(event.target.value)} onKeyDown={submitOnEnter} required /></label>
        <button type="submit" aria-disabled={busy} title={busy ? 'Project creation is in progress.' : undefined}>
          {busy ? 'Creating…' : 'Create project'}
        </button>
        {drawingMounted && onAttachDrawing && (
          <button type="button" aria-disabled={busy} title={busy ? 'Project creation is in progress.' : undefined}
            onClick={() => submit('project', true)}>Create project from this drawing</button>
        )}
        {(projectDraftError || error) && <p role="alert">{projectDraftError || error}</p>}
      </form>
    </section>
  )
}

export default ProjectStartPanel
