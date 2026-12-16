import { useCallback, useEffect, useRef, useState } from 'react'
import { humanizeError } from '../errorHumanize.js'
import { createOrgInvitation, listOrgInvitations, revokeOrgInvitation } from './api.js'
import useFieldValidation from '../lib/useFieldValidation.js'
import { createRequestGuard, describeListState } from '../fetchBudget.js'

function invitationError(error) {
  if (error?.status === 409 && error?.body?.detail === 'too_many_pending') {
    return 'This organization already has 20 pending invitations.'
  }
  return humanizeError(error)
}

function InvitationControls({ orgId, onForbidden }) {
  const [label, setLabel] = useState('')
  const [invitations, setInvitations] = useState([])
  const [loading, setLoading] = useState(true)
  const [loaded, setLoaded] = useState(false)
  const [created, setCreated] = useState(null)
  const [error, setError] = useState(null)
  const [errorStatus, setErrorStatus] = useState(null)
  const [retryAction, setRetryAction] = useState(null)
  const [busy, setBusy] = useState(false)
  const { register, errors, errorId, validateAll, focusFirstInvalid, reset } = useFieldValidation()
  const current = useRef(false)
  const pending = useRef(false)
  const inputRef = useRef(null)
  const listGuardRef = useRef(null)
  if (!listGuardRef.current) listGuardRef.current = createRequestGuard()
  const validateLabel = (value) => (String(value || '').trim().length > 80
    ? 'Invitation label must be 80 characters or fewer.' : null)

  const load = useCallback(async () => {
    const req = listGuardRef.current.begin(orgId)
    setLoading(true)
    setError(null)
    setErrorStatus(null)
    setRetryAction(null)
    try {
      const data = await listOrgInvitations(orgId, { signal: req.signal })
      if (!req.isCurrent()) return
      setInvitations(data.invitations || [])
      setLoaded(true)
    } catch (e) {
      if (!req.isCurrent()) return
      if (e.status === 403) onForbidden(true)
      else {
        setError(invitationError(e))
        setErrorStatus(typeof e?.status === 'number' ? e.status : null)
        setRetryAction(() => () => void load())
      }
    } finally {
      if (req.isCurrent()) setLoading(false)
    }
  }, [orgId, onForbidden])

  useEffect(() => {
    current.current = true
    void load()
    return () => {
      current.current = false
      listGuardRef.current.abort()
    }
  }, [load])

  async function run(action) {
    if (pending.current) return
    pending.current = true
    setBusy(true)
    setError(null)
    setErrorStatus(null)
    setRetryAction(null)
    try { await action() }
    catch (e) {
      if (current.current) {
        setError(invitationError(e))
        setErrorStatus(typeof e?.status === 'number' ? e.status : null)
        setRetryAction(() => () => void run(action))
      }
    }
    finally { pending.current = false; if (current.current) setBusy(false) }
  }

  const link = created ? `${window.location.origin}/app#invite=${created.token}` : null
  return <>
    <form noValidate onSubmit={(event) => {
      event.preventDefault()
      if (!validateAll()) {
        focusFirstInvalid()
        return
      }
      void run(async () => {
        setCreated(null)
        const result = await createOrgInvitation(orgId, label)
        if (!current.current) return
        setCreated(result)
        setLabel('')
        reset()
        const data = await listOrgInvitations(orgId)
        if (current.current) setInvitations(data.invitations || [])
      })
    }}>
      <label>Invitation label (optional)<input
        maxLength={80}
        value={label}
        {...register('label', validateLabel, {
          value: label,
          ref: inputRef,
          onChange: (event) => setLabel(event.target.value),
        })}
      /></label>
      {errors.label && <p id={errorId('label')} role="alert">{errors.label}</p>}
      <button type="submit" disabled={busy}>Create invite link</button>
    </form>
    {link && <div>
      <label>Invite link<input readOnly value={link} /></label>
      <button type="button" disabled={busy} onClick={() => void run(() => navigator.clipboard.writeText(link))}>Copy</button>
      <p>Shown once. Anyone signed in with this link joins as an editor; it expires in 7 days.</p>
    </div>}
    {(() => {
      const listState = describeListState({
        noun: 'invitations',
        loading,
        loaded,
        error,
        errorStatus,
        totalCount: invitations.length,
        visibleCount: invitations.length,
        sentences: {
          loading: 'Loading invitations...',
          noAccess: 'You do not have access to organization invitations.',
          failed: error || 'Could not load invitations. Try again.',
          filtered: 'No invitations match your filter.',
          empty: 'No pending invitations.',
        },
        actions: {
          loading: 'Cancel',
          noAccess: 'Retry',
          failed: 'Retry',
          filtered: 'Clear filter',
          empty: 'Create invite link',
        },
      })
      if (listState?.kind === 'loading') {
        return <p role="status" aria-label="Loading invitations" data-list-state="loading">{listState.sentence}</p>
      }
      if (listState?.kind === 'no-access') {
        return (
          <div role="alert" data-list-state="no-access">
            <p>{listState.sentence}</p>
            <button type="button" className="chip-act" disabled={busy || loading} onClick={retryAction || (() => void load())}>{listState.actionLabel}</button>
          </div>
        )
      }
      if (listState?.kind === 'failed') {
        return (
          <div role="alert" data-list-state="failed">
            <p>{listState.sentence}</p>
            <button type="button" className="chip-act" disabled={busy || loading} onClick={retryAction || (() => void load())}>{listState.actionLabel}</button>
          </div>
        )
      }
      if (listState?.kind === 'empty') {
        return (
          <div data-list-state="empty">
            <p>{listState.sentence}</p>
            <button type="button" onClick={() => inputRef.current?.focus()}>{listState.actionLabel}</button>
          </div>
        )
      }
      return error ? (
        <p role="alert">
          {error}
          {retryAction && (
            <>
              {' '}
              <button type="button" className="chip-act" disabled={busy || loading} onClick={retryAction}>Retry</button>
            </>
          )}
        </p>
      ) : null
    })()}
    <ul aria-label="Pending invitations">
      {invitations.map(invitation => <li key={invitation.invitation_id}>
        <span>{invitation.label || 'Unlabeled invitation'}</span>{' '}
        <span>Created: {invitation.created_at}</span>{' '}
        <span>Expires: {invitation.expires_at}</span>{' '}
        <button type="button" disabled={busy} onClick={() => void run(async () => {
          await revokeOrgInvitation(orgId, invitation.invitation_id)
          if (!current.current) return
          setInvitations(rows => rows.filter(row => row.invitation_id !== invitation.invitation_id))
          if (created?.invitation_id === invitation.invitation_id) setCreated(null)
        })}>Revoke</button>
      </li>)}
    </ul>
  </>
}

export default function OrgInvitations({ orgId }) {
  const [open, setOpen] = useState(false)
  const [forbidden, setForbidden] = useState(false)
  if (!orgId || forbidden) return null
  return <section aria-label="Invite to organization">
    <button type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}>Invite to organization</button>
    {open && <InvitationControls key={orgId} orgId={orgId} onForbidden={setForbidden} />}
  </section>
}
