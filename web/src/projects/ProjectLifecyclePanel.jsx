/**
 * ProjectLifecyclePanel — the operator's project-lifecycle surface, mounted in
 * the /try workspace's "Project" tab (web/src/site/ToolCast.jsx) for a project
 * that is already open. It is NOT a project list: ProjectSwitcher owns
 * list/create/open, and this panel owns what you can do to the one open project.
 *
 * Composition, per the ratified graft:
 *   inline           Membership (roster + invite/role/revoke), ReceiptPanel
 *   behind a button  CloneDialog, ExportDialog, DangerZone
 * All five are props-driven and own no fetch. The single
 * GET /api/projects/{id}/lifecycle read lives in useProjectLifecycle.js and is
 * refetched after every mutation, which is the contract each of those
 * components' own header comment already documents.
 *
 * `enabled` defaults to the build flag so this component is inert if it is ever
 * rendered unguarded, but that default is a backstop, NOT the fence: the fence
 * is `ENV_LIFECYCLE_UI && ...` at the ToolCast call site, which is what keeps
 * this whole subtree out of a flag-off bundle (see flag.js, bundleFence.test.js).
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { humanizeError } from '../errorHumanize.js'

import CloneDialog from './CloneDialog.jsx'
import DangerZone from './DangerZone.jsx'
import ExportDialog from './ExportDialog.jsx'
import Membership from './Membership.jsx'
import SharePanel from './SharePanel.jsx'
import OrgInvitations from './OrgInvitations.jsx'
import ReceiptPanel from './ReceiptPanel.jsx'
import ProjectOptimizerCoverage from './ProjectOptimizerCoverage.jsx'
import { ENV_LIFECYCLE_UI } from './flag.js'
import useProjectLifecycle from './useProjectLifecycle.js'
import useFieldValidation from '../lib/useFieldValidation.js'
import { describeListState, isNoAccessError } from '../fetchBudget.js'

// The export artifact is JSON (leaf.project-export.v1), already sanitized
// server-side. Named from the server's project name so a downloaded file is
// identifiable without opening it.
function exportFilename(name) {
  const slug = String(name || 'project').trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')
  return `${slug || 'project'}-export.json`
}

// Rename keeps the project and everything in it; only the name changes. The
// result line is the server's answer for THIS project, never a carried-over one.
function RenameProject({ projectId, name, onRename }) {
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState(null)
  const { register, errors, errorId, validateAll, focusFirstInvalid, reset } = useFieldValidation()
  const current = useRef(projectId)
  current.current = projectId
  useEffect(() => { setDraft(''); setBusy(false); setMessage(null); reset() }, [projectId, reset])
  const proposed = draft.trim()
  const validateName = (value) => {
    const trimmed = String(value || '').trim()
    if (!trimmed) return 'Enter a new project name.'
    if (trimmed === name) return 'Enter a name different from the current project name.'
    if (trimmed.length > 200) return 'Project name must be 200 characters or fewer.'
    return null
  }
  const submit = async (event) => {
    event.preventDefault()
    if (busy) return
    if (!validateAll()) {
      focusFirstInvalid()
      return
    }
    const startedFor = projectId
    setBusy(true)
    setMessage(null)
    try {
      const result = await onRename(proposed)
      if (current.current !== startedFor) return
      setMessage({ ok: true, text: `Renamed to ${result?.name ?? proposed}.` })
      setDraft('')
      reset()
    } catch (error) {
      if (current.current !== startedFor) return
      setMessage({ ok: false, text: humanizeError(error) })
    } finally {
      if (current.current === startedFor) setBusy(false)
    }
  }
  return (
    <form className="project-lifecycle-rename" aria-label="Rename project" onSubmit={submit} noValidate>
      <p>Current name: <span data-testid="project-current-name">{name}</span></p>
      <label>
        New project name
        <input
          type="text"
          value={draft}
          maxLength={200}
          disabled={busy}
          {...register('name', validateName, {
            value: draft,
            onChange: (event) => setDraft(event.target.value),
          })}
        />
      </label>
      {errors.name && <p id={errorId('name')} role="alert">{errors.name}</p>}
      <button type="submit" disabled={busy}>
        {busy ? 'Renaming…' : 'Rename project'}
      </button>
      {message && (
        <p role={message.ok ? 'status' : 'alert'}>
          {message.text}
          {!message.ok && proposed && proposed !== name && (
            <>
              {' '}
              <button type="submit" className="chip-act" disabled={busy}>Retry</button>
            </>
          )}
        </p>
      )}
    </form>
  )
}

export default function ProjectLifecyclePanel({
  projectId,
  projectName,
  enabled = ENV_LIFECYCLE_UI,
  onProjectDeleted,
  identities,
  onLoadIdentities,
  getShareUrl,
}) {
  const [openTool, setOpenTool] = useState(null) // null | 'clone' | 'export'
  const [results, setResults] = useState([])
  const [loadingIdentities, setLoadingIdentities] = useState(false)
  const [identityError, setIdentityError] = useState(null)
  const currentProjectRef = useRef(projectId)
  currentProjectRef.current = projectId
  const lifecycle = useProjectLifecycle(projectId, { enabled: enabled && !!projectId })

  const { actions } = lifecycle
  const name = lifecycle.project?.name || projectName || ''
  const ownsIdentities = identities === undefined && onLoadIdentities === undefined
  const availableIdentities = ownsIdentities ? lifecycle.identities : identities
  const identityLoader = ownsIdentities ? lifecycle.loadIdentities : onLoadIdentities
  const identitiesBusy = ownsIdentities ? lifecycle.identitiesStatus === 'loading' : loadingIdentities
  const identitiesNoAccess = ownsIdentities && lifecycle.identitiesStatus === 'error'
    && isNoAccessError(lifecycle.identitiesErrorStatus)
  const identitiesError = ownsIdentities
    ? lifecycle.identitiesStatus === 'error' && (identitiesNoAccess
      ? 'You do not have access to organization members.'
      : 'Organization members could not be loaded. Try again.')
    : identityError

  useEffect(() => {
    setResults((previous) => {
      const remaining = previous.filter((result) => result.projectId !== projectId
        || !lifecycle.receipts.some((receipt) => receipt.receipt_id === result.receipt.receipt_id)).slice(-20)
      return remaining.length === previous.length ? previous : remaining
    })
  }, [lifecycle.receipts, projectId, results])

  // Retain server receipts outside dialogs, including when a refresh fails.
  const remember = useCallback((result) => {
    if (result?.receipt?.receipt_id) {
      setResults((previous) => [...previous, { projectId, receipt: result.receipt }].slice(-20))
    }
    return result
  }, [projectId])
  const receipts = [...lifecycle.receipts]
  for (const result of results) {
    const receipt = result.receipt
    if (result.projectId === projectId && !receipts.some((r) => r.receipt_id === receipt.receipt_id)) {
      receipts.push({ receipt_id: receipt.receipt_id, kind: receipt.action,
        time: receipt.created_at, fields: {} })
    }
  }

  // The hook owns the on-demand read unless a parent supplies either override.
  const loadIdentities = async () => {
    if (identitiesBusy || !identityLoader) return
    const startedFor = projectId
    setLoadingIdentities(true)
    setIdentityError(null)
    try { await identityLoader() }
    catch (failure) {
      if (currentProjectRef.current === startedFor) {
        setIdentityError(isNoAccessError(failure)
          ? 'You do not have access to organization members.'
          : 'Organization members could not be loaded. Try again.')
      }
    }
    finally {
      if (currentProjectRef.current === startedFor) setLoadingIdentities(false)
    }
  }

  const runExport = useCallback(async ({ signal }) => {
    const result = remember(await actions.export({ signal }))
    const artifact = result?.export
    return {
      receiptId: result?.receipt?.receipt_id,
      blob: artifact ? new Blob([JSON.stringify(artifact, null, 2)], { type: 'application/json' }) : undefined,
      filename: exportFilename(name),
    }
  }, [actions, name, remember])

  // Delete is the one action whose own receipt this panel cannot display: the
  // project is gone, so the panel goes with it. The receipt id is handed to the
  // parent instead, which is where it stays visible after the unmount.
  const removeProject = useCallback(async (confirmName) => {
    const result = remember(await actions.deleteArchived(confirmName))
    onProjectDeleted?.(projectId, result?.receipt?.receipt_id || null)
    return result
  }, [actions, onProjectDeleted, projectId, remember])

  if (!enabled || !projectId) return null

  const coldListState = lifecycle.status !== 'ready' ? describeListState({
    noun: 'project members',
    loading: lifecycle.status === 'loading',
    loaded: lifecycle.status === 'ready',
    error: lifecycle.error,
    errorStatus: lifecycle.errorStatus,
    totalCount: lifecycle.members.length,
    visibleCount: lifecycle.members.length,
    sentences: {
      loading: 'Loading project members and settings...',
      noAccess: lifecycle.error || 'You do not have access to this project.',
      failed: lifecycle.error || 'Could not load project members. Try again.',
    },
    actions: {
      loading: 'Reload',
      noAccess: 'Try again',
      failed: 'Try again',
    },
  }) : null

  return (
    <section className="project-lifecycle" data-testid="projects-surface" aria-label="Project lifecycle">
      {coldListState?.kind === 'loading' && (
        <div className="project-lifecycle-loading" role="status" aria-label="Loading project lifecycle" data-list-state="loading">
          <p>{coldListState.sentence}</p>
          <div className="skeleton-stack" aria-hidden="true">
            <div className="skeleton-row" />
            <div className="skeleton-row" />
          </div>
        </div>
      )}

      {/* A failed REFRESH keeps the surface mounted and shows the staleness
          inline; only a failed cold load replaces the surface entirely. */}
      {lifecycle.error && (
        <div
          className={lifecycle.status === 'error' ? 'project-lifecycle-error' : 'project-lifecycle-stale'}
          role="alert"
          data-list-state={coldListState?.kind || (isNoAccessError(lifecycle.errorStatus) ? 'no-access' : 'failed')}
        >
          <p>{coldListState?.sentence || lifecycle.error}</p>
          <button type="button" className="chip-act" onClick={() => lifecycle.refetch({ refresh: lifecycle.status === 'ready' })}>
            {coldListState?.actionLabel || 'Try again'}
          </button>
        </div>
      )}

      {lifecycle.status === 'ready' && (
        <>
          {lifecycle.refreshing && (
            <div className="project-lifecycle-refreshing" role="status">Updating…</div>
          )}
          <div data-testid="membership-panel">
            <SharePanel
              projectId={projectId}
              projectName={name}
              viewerId={lifecycle.viewerId}
              authority={lifecycle.authority}
              members={lifecycle.members}
              identities={availableIdentities}
              identitiesBusy={identitiesBusy}
              identitiesError={identitiesError}
              onLoadIdentities={identityLoader ? loadIdentities : undefined}
              onInvite={actions.invite}
              getShareUrl={getShareUrl}
            />
            <Membership
              viewerId={lifecycle.viewerId}
              authority={lifecycle.authority}
              members={lifecycle.members}
              onInvite={actions.invite}
              onChangeRole={actions.changeRole}
              onRevoke={actions.revoke}
              onSetLabel={actions.setLabel}
              identities={availableIdentities}
            />
            {lifecycle.authority?.can_invite && identityLoader && (
              <button type="button" disabled={identitiesBusy} onClick={loadIdentities}>
                {identitiesBusy ? 'Loading organization members…' : 'Load organization members'}
              </button>
            )}
            {identitiesError && <p role="alert">{identitiesError}</p>}
            {lifecycle.project?.org_id && (
              <OrgInvitations key={lifecycle.project?.org_id} orgId={lifecycle.project?.org_id} />
            )}
          </div>

          {lifecycle.authority?.can_manage && (
            <RenameProject projectId={projectId} name={name}
              onRename={async (proposed) => remember(await actions.rename(proposed))} />
          )}

          <div className="project-lifecycle-tools">
            <button type="button" className="chip-act" onClick={() => setOpenTool('clone')}>Clone project</button>
            <button type="button" className="chip-act" onClick={() => setOpenTool('export')}>Export project</button>
          </div>

          {openTool === 'clone' && (
            <CloneDialog
              open
              project={{ project_id: projectId, name }}
              // CloneDialog asks for the clone by project id; the server names
              // the copy, so the name is derived here and echoed back from the
              // server's own `project` in the response.
              onClone={async () => {
                const result = remember(await actions.clone(`${Array.from(name).slice(0, 193).join('')} (copy)`))
                return {
                  receipt_id: result?.receipt?.receipt_id,
                  project_id: result?.project?.project_id,
                  name: result?.project?.name,
                }
              }}
              onClose={() => setOpenTool(null)}
            />
          )}

          {openTool === 'export' && (
            <ExportDialog onExport={runExport} onDismiss={() => setOpenTool(null)} />
          )}

          {lifecycle.project?.project_id === projectId && lifecycle.project.org_id && lifecycle.viewerId && (
            <ProjectOptimizerCoverage
              key={JSON.stringify([lifecycle.project.org_id, projectId, lifecycle.viewerId])}
              orgId={lifecycle.project.org_id}
              projectId={projectId}
              viewerId={lifecycle.viewerId}
            />
          )}
          <ReceiptPanel receipts={receipts} />

          <DangerZone
            key={projectId}
            projectName={name}
            projectStatus={lifecycle.project?.status}
            archivedAt={lifecycle.project?.archived_at}
            restoreUntil={lifecycle.project?.restore_until}
            onReset={async () => remember(await actions.reset())}
            onArchive={async () => remember(await actions.archive())}
            onRestore={async () => remember(await actions.restore())}
            onDelete={removeProject}
          />
        </>
      )}
    </section>
  )
}
