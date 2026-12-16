/**
 * useProjectLifecycle — ONE GET /api/projects/{id}/lifecycle read, shared by
 * every lifecycle component, refetched after every mutation.
 *
 * Each of Membership / ReceiptPanel / CloneDialog / ExportDialog / DangerZone
 * documents the same contract in its own header: it owns no fetch, and "the
 * parent re-fetches and passes fresh props after any mutation". This hook IS
 * that parent half. A mutation resolves, then `refetch()` runs before the
 * action's promise settles, so a component that re-renders on success is
 * already looking at post-mutation server truth — never at optimistic state
 * this hook invented.
 * Export returns its completed artifact immediately and revalidates in the
 * background so refresh latency cannot cause an export timeout.
 *
 * ADAPTERS, and why they exist: the snapshot's wire shape and the components'
 * prop shapes were built against each other but not identically.
 *   - project_snapshot() ships NO `authority` object. Membership requires one
 *     and refuses to guess a role matrix. The viewer's role is therefore read
 *     verbatim off the server's own member row for this actor binding; only the
 *     can_invite/can_manage booleans are derived here, and they mirror the
 *     server's WRITE_ROLES exactly (project_lifecycle.py:26). The server still
 *     enforces the real gate — these booleans only decide what to render.
 *   - roles cross the wire as `read_only` and render as `read-only`. Both
 *     directions are translated here so neither side has to learn the other's
 *     spelling.
 *   - receipts arrive as {receipt_id, action, input_digest, created_at};
 *     ReceiptPanel reads {kind|action, time, fields}. Mapped, never invented.
 *   - members arrive keyed by `membership_id` with a `binding_id`;
 *     Membership keys rows by `member_id`. member_id === membership_id here,
 *     which is exactly what the revoke route wants back.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { humanizeError } from '../errorHumanize.js'
import { createRequestGuard } from '../fetchBudget.js'
import {
  archiveProject,
  cloneProject,
  renameProject,
  deleteProject,
  exportProject,
  getOrgIdentities,
  getProjectLifecycle,
  inviteMember,
  resetProject,
  restoreProject,
  revokeMember,
  setIdentityDisplayName,
} from './api.js'

export function toUiRole(role) {
  return role === 'read_only' ? 'read-only' : role
}

export function toApiRole(role) {
  return role === 'read-only' ? 'read_only' : role
}

function adaptMembers(members) {
  return (members || []).map((m) => ({
    member_id: m.membership_id,
    binding_id: m.binding_id,
    label: m.label,
    name: m.display_name || m.name,
    email: m.email,
    created_at: m.created_at,
    role: toUiRole(m.role),
  }))
}

function adaptReceipts(receipts) {
  return (receipts || []).map((r) => ({
    receipt_id: r.receipt_id,
    kind: r.action,
    time: r.created_at,
    fields: r.input_digest ? { input_digest: r.input_digest } : {},
  }))
}

// The viewer's own row IS the authority read: absent means revoked, and
// Membership drops the project on exactly that absence.
// Pass-through of the server's own authority read, translated to UI role
// vocabulary. Nothing is computed from role strings here: Membership.jsx
// refuses to render a guessed matrix, and guessing is what a client-side
// derivation would be.
function adaptAuthority(viewer) {
  if (!viewer || !viewer.role) return null
  return {
    role: toUiRole(viewer.role),
    can_invite: viewer.can_invite === true,
    can_manage: viewer.can_manage === true,
    can_label: viewer.can_label_identities === true,
  }
}

const EMPTY = { project: null, members: [], files: [], receipts: [], authority: null, viewerId: null }

/**
 * @param {string|null} projectId   the open project, or null for "no project"
 * @param {{enabled?: boolean}} options  `enabled` false keeps this hook inert
 *        (no fetch, no state churn) so a caller can mount it behind a gate.
 */
export default function useProjectLifecycle(projectId, { enabled = true } = {}) {
  const [status, setStatus] = useState('idle') // idle | loading | ready | error
  const [refreshing, setRefreshing] = useState(false) // post-mutation revalidation
  const [data, setData] = useState(EMPTY)
  const [error, setError] = useState(null)
  const [errorStatus, setErrorStatus] = useState(null)
  const [identities, setIdentities] = useState(null)
  const [identitiesStatus, setIdentitiesStatus] = useState('idle')
  const [identitiesErrorStatus, setIdentitiesErrorStatus] = useState(null)
  const identitiesGenerationRef = useRef(0)
  const lifecycleGuardRef = useRef(null)
  if (!lifecycleGuardRef.current) lifecycleGuardRef.current = createRequestGuard()
  const identitiesGuardRef = useRef(null)
  if (!identitiesGuardRef.current) identitiesGuardRef.current = createRequestGuard()
  // What the COMMITTED hook shows. Written at commit, never during render: a
  // render React abandons (a transition that suspends) reuses these same ref
  // objects, and an assignment made while rendering would outlive it.
  const currentProjectRef = useRef(projectId)
  const enabledRef = useRef(enabled)
  useLayoutEffect(() => {
    currentProjectRef.current = projectId
    enabledRef.current = enabled
  }, [enabled, projectId])
  // Keep sequences across project switches so returning to a project cannot
  // make an older response current again after a newer save was issued.
  const labelSaveSequencesRef = useRef(new Map())

  useEffect(() => {
    identitiesGenerationRef.current += 1
    identitiesGuardRef.current.invalidate(projectId)
    setIdentities(null)
    setIdentitiesStatus('idle')
    setIdentitiesErrorStatus(null)
    return () => {
      identitiesGenerationRef.current += 1
      identitiesGuardRef.current.abort()
    }
  }, [enabled, projectId])

  const loadIdentities = useCallback(async () => {
    const generation = ++identitiesGenerationRef.current
    const req = identitiesGuardRef.current.begin(projectId)
    setIdentitiesStatus('loading')
    setIdentitiesErrorStatus(null)
    try {
      const orgId = data.project?.project_id === projectId ? data.project.org_id : null
      if (!enabled || !projectId || !orgId) throw new Error('Organization unavailable')
      const response = await getOrgIdentities(orgId, { signal: req.signal })
      if (!req.isCurrent() || identitiesGenerationRef.current !== generation || currentProjectRef.current !== projectId) return
      setIdentities(response.identities)
      setIdentitiesStatus('ready')
    } catch (e) {
      if (!req.isCurrent() || identitiesGenerationRef.current !== generation || currentProjectRef.current !== projectId) return
      setIdentitiesErrorStatus(typeof e?.status === 'number' ? e.status : null)
      setIdentitiesStatus('error')
    }
  }, [data.project, enabled, projectId])

  // Bumped on every load and on unmount: a stale response must never overwrite
  // a newer one's state, and a resolved fetch after unmount must not set state.
  const generationRef = useRef(0)
  // True only while this instance is committed. Set and cleared in a LAYOUT
  // effect: React runs a removed component's layout cleanup inside the commit
  // that removes it and its passive cleanup in a later task, so a mutation
  // resolving between the two would still read a passive flag as mounted.
  // StrictMode's cleanup and second setup leave it true for the live instance.
  const mountedRef = useRef(false)
  useLayoutEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      generationRef.current += 1
      lifecycleGuardRef.current.abort()
      identitiesGuardRef.current.abort()
    }
  }, [])
  // A mutation's follow-up read belongs to the instance, project and enabled
  // state it started under. Once any of them is gone the read is skipped: it
  // would be a request nobody shows, and its generation bump would discard the
  // newer project's own load.
  const stillCurrent = useCallback((startedFor) => (
    mountedRef.current && enabledRef.current && currentProjectRef.current === startedFor
  ), [])

  // A REFETCH IS NOT A COLD LOAD. Mutations refetch on success, and dropping
  // status to 'loading' unmounted the very dialog that had just been handed its
  // receipt (clone/export/reset all lost their result and re-offered the
  // action). A refresh keeps the last good snapshot on screen and only reports
  // that it is revalidating.
  const load = useCallback(async ({ refresh = false } = {}) => {
    if (!enabled || !projectId) {
      generationRef.current += 1
      lifecycleGuardRef.current.invalidate(projectId)
      setData(EMPTY)
      setError(null)
      setErrorStatus(null)
      setStatus('idle')
      return null
    }
    const generation = ++generationRef.current
    const req = lifecycleGuardRef.current.begin(projectId)
    if (refresh) setRefreshing(true)
    else setStatus('loading')
    setError(null)
    setErrorStatus(null)
    try {
      const snapshot = await getProjectLifecycle(projectId, { signal: req.signal })
      if (!req.isCurrent() || generationRef.current !== generation || currentProjectRef.current !== projectId) return null
      const members = adaptMembers(snapshot.members)
      // Viewer identity is SERVER truth (platform/project_lifecycle.py
      // project_snapshot emits `viewer`). The browser never learns its own
      // actor binding id any other way, so there is nothing to guess from.
      const viewer = snapshot.viewer || null
      const viewerId = viewer
        ? viewer.membership_id
          || members.find((m) => m.binding_id === viewer.binding_id)?.member_id
          || null
        : null
      setData({
        project: snapshot.project || null,
        members,
        files: snapshot.files || [], // read-only snapshot; no file mutation actions
        receipts: adaptReceipts(snapshot.receipts),
        authority: adaptAuthority(viewer),
        viewerId,
      })
      setStatus('ready')
      return snapshot
    } catch (e) {
      if (!req.isCurrent() || generationRef.current !== generation || currentProjectRef.current !== projectId) return null
      setError(humanizeError(e))
      setErrorStatus(typeof e?.status === 'number' ? e.status : null)
      // A failed REFRESH keeps the last good snapshot readable; only a failed
      // cold load has nothing to show.
      if (!refresh) setStatus('error')
      return null
    } finally {
      if (req.isCurrent() && generationRef.current === generation && refresh) setRefreshing(false)
    }
  }, [enabled, projectId])

  useEffect(() => { load() }, [load])

  // Every mutation refetches BEFORE resolving, so a caller that renders on
  // success renders post-mutation server truth. A failed mutation rethrows
  // untouched — the component that owns the affordance surfaces it.
  const runThenRefetch = useCallback(async (operation) => {
    const startedFor = projectId
    const result = await operation()
    if (stillCurrent(startedFor)) await load({ refresh: true })
    return result
  }, [load, projectId, stillCurrent])

  const bindingFor = useCallback(
    (memberId) => data.members.find((m) => m.member_id === memberId)?.binding_id || null,
    [data.members],
  )

  const actions = useMemo(() => ({
    // Membership hands back whatever the invite field held. The server takes a
    // binding id (there is no binding-by-email lookup route), so a non-UUID is
    // rejected here with a message that says so instead of a blind 422.
    invite: (identifier, uiRole) =>
      runThenRefetch(() => inviteMember(projectId, identifier, toApiRole(uiRole))),
    // A role change is an invite of the SAME binding with a new role
    // (platform/project_lifecycle.py:496-503 updates in place).
    changeRole: (memberId, uiRole) =>
      runThenRefetch(() => inviteMember(projectId, bindingFor(memberId), toApiRole(uiRole))),
    revoke: (memberId) => runThenRefetch(() => revokeMember(projectId, memberId)),
    setLabel: async (memberId, displayName) => {
      const bindingId = bindingFor(memberId)
      const saveKey = `${projectId}:${bindingId}`
      const sequence = (labelSaveSequencesRef.current.get(saveKey) || 0) + 1
      labelSaveSequencesRef.current.set(saveKey, sequence)
      const result = await setIdentityDisplayName(data.project?.org_id, bindingId, displayName)
      if (!stillCurrent(projectId)
        || labelSaveSequencesRef.current.get(saveKey) !== sequence) return result
      // A read started before this saved row must not put its old label back.
      identitiesGenerationRef.current += 1
      setIdentitiesStatus((current) => current === 'loading' ? 'idle' : current)
      const identity = result?.identity
      if (identity?.binding_id) {
        // The PUT row is saved server truth even if the following read fails.
        // Keep project roles intact: the identity row carries an org role.
        setData((current) => current.project?.project_id === projectId
          ? { ...current, members: current.members.map((member) => member.binding_id === identity.binding_id
            ? { ...member, label: identity.label } : member) }
          : current)
        setIdentities((current) => current == null ? current : current.map((member) =>
          member.binding_id === identity.binding_id ? { ...member, label: identity.label } : member))
      }
      await load({ refresh: true })
      return result
    },
    clone: (name) => runThenRefetch(() => cloneProject(projectId, name)),
    rename: async (name) => {
      const result = await renameProject(projectId, name)
      if (!stillCurrent(projectId)) return result
      // The rename is durable once the server answers. Show its name now; a slow
      // or failed refresh must not read as a failed rename.
      if (typeof result?.name === 'string') {
        setData((current) => current.project?.project_id === projectId
          ? { ...current, project: { ...current.project, name: result.name } } : current)
      }
      try { await load({ refresh: true }) } catch { /* the rename already landed */ }
      return result
    },
    export: async (options) => {
      const result = await exportProject(projectId, options)
      // The artifact is ready. A slow or failed refresh must not turn this
      // successful export into a timeout or encourage a duplicate export.
      if (stillCurrent(projectId)) void load({ refresh: true })
      return result
    },
    reset: () => runThenRefetch(() => resetProject(projectId)),
    archive: () => runThenRefetch(() => archiveProject(projectId)),
    restore: () => runThenRefetch(() => restoreProject(projectId)),
    deleteArchived: (confirmName) => deleteProject(projectId, { confirmName }), // no refetch: the project is gone
  }), [bindingFor, data.project?.org_id, load, projectId, runThenRefetch, stillCurrent])

  return { status, refreshing, error, errorStatus, refetch: load, actions, identities, identitiesStatus, identitiesErrorStatus, loadIdentities, ...data }
}
