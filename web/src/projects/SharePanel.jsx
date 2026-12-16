/**
 * SharePanel (FIL-09): mounts beside Membership on the project lifecycle
 * surface. Shows who has access from the existing membership snapshot, copies
 * the FIL-08 link for the current view, and reuses the existing invite flow.
 *
 * Purely props-driven: owns no fetch and never widens access by itself.
 */
import { useEffect, useRef, useState } from 'react'
import { humanizeError } from '../errorHumanize.js'
import { copyTextToClipboard, formatObjectLink } from '../lib/objectLink.js'
import { ROLES, memberLabel } from './Membership.jsx'
import './sharePanel.css'

function identityText(identity) {
  const label = memberLabel(identity)
  return identity.role && identity.created_at
    ? `${label} · ${identity.role} · joined ${identity.created_at.slice(0, 10)}`
    : label
}

function errorMessage(error, fallback) {
  return humanizeError(typeof error?.body?.detail === 'string' ? error.body.detail : error || fallback)
}

export default function SharePanel({
  projectId,
  projectName = '',
  viewerId,
  authority,
  members,
  identities,
  identitiesBusy = false,
  identitiesError = null,
  onLoadIdentities,
  onInvite,
  getShareUrl,
  defaultOpen = false,
}) {
  const [open, setOpen] = useState(defaultOpen)
  const [copyStatus, setCopyStatus] = useState('idle') // idle | copied | failed
  const [fallbackUrl, setFallbackUrl] = useState('')
  const [inviteOpen, setInviteOpen] = useState(false)
  const [search, setSearch] = useState('')
  const [inviteBinding, setInviteBinding] = useState('')
  const [inviteRole, setInviteRole] = useState('read-only')
  const [inviting, setInviting] = useState(false)
  const [inviteNotice, setInviteNotice] = useState(null)
  const [error, setError] = useState(null)

  const invitingRef = useRef(false)
  const mountedRef = useRef(true)
  const currentProjectRef = useRef(projectId)
  currentProjectRef.current = projectId
  const copyTimerRef = useRef(null)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current)
    }
  }, [])

  useEffect(() => {
    if (copyTimerRef.current) {
      clearTimeout(copyTimerRef.current)
      copyTimerRef.current = null
    }
    setCopyStatus('idle')
    setFallbackUrl('')
    setInviteOpen(false)
    setSearch('')
    setInviteBinding('')
    setInviteRole('read-only')
    setInviting(false)
    invitingRef.current = false
    setInviteNotice(null)
    setError(null)
  }, [projectId])

  if (!authority) return null

  const roster = Array.isArray(members) ? members : []
  const viewerRecord = viewerId ? roster.find((member) => member.member_id === viewerId) : undefined
  if (viewerId && !viewerRecord) return null

  const canInvite = authority.can_invite === true && typeof onInvite === 'function'
  const isOwner = authority.role === 'owner'
  const allowedRoles = isOwner ? ROLES : ROLES.filter((role) => !['owner', 'editor'].includes(role))
  const selectedInviteRole = allowedRoles.includes(inviteRole) ? inviteRole : 'read-only'
  const choices = Array.isArray(identities) ? identities : []
  const filteredChoices = choices.filter((identity) =>
    identityText(identity).toLowerCase().includes(search.trim().toLowerCase()))
  const selected = filteredChoices.find((identity) => identity.binding_id === inviteBinding)

  const resolveShareUrl = () => {
    if (typeof getShareUrl === 'function') {
      const custom = getShareUrl()
      if (typeof custom === 'string' && custom) return custom
    }
    return formatObjectLink({ projectId: projectId || null })
  }

  const handleCopyLink = async () => {
    const startedFor = projectId
    const url = resolveShareUrl()
    setError(null)
    const copied = await copyTextToClipboard(url)
    if (!mountedRef.current || currentProjectRef.current !== startedFor) return
    if (copyTimerRef.current) {
      clearTimeout(copyTimerRef.current)
      copyTimerRef.current = null
    }
    if (copied) {
      setFallbackUrl('')
      setCopyStatus('copied')
      copyTimerRef.current = setTimeout(() => {
        copyTimerRef.current = null
        if (mountedRef.current && currentProjectRef.current === startedFor) setCopyStatus('idle')
      }, 3000)
    } else {
      setCopyStatus('failed')
      setFallbackUrl(url)
    }
  }

  const toggleInvite = () => {
    const next = !inviteOpen
    setInviteOpen(next)
    setInviteNotice(null)
    setError(null)
    if (next && identities == null && !identitiesBusy && typeof onLoadIdentities === 'function') {
      void onLoadIdentities()
    }
  }

  const submitInvite = async (event) => {
    event.preventDefault()
    if (!canInvite || !selected || invitingRef.current) return
    const startedFor = projectId
    invitingRef.current = true
    setInviting(true)
    setError(null)
    setInviteNotice(null)
    try {
      await onInvite(selected.binding_id, selectedInviteRole)
      if (!mountedRef.current || currentProjectRef.current !== startedFor) return
      setInviteBinding('')
      setSearch('')
      setInviteRole('read-only')
      setInviteNotice(`Invited ${memberLabel(selected)} as ${selectedInviteRole}.`)
    } catch (e) {
      if (!mountedRef.current || currentProjectRef.current !== startedFor) return
      setError(errorMessage(e, 'The invite did not go through. Nothing changed.'))
    } finally {
      invitingRef.current = false
      if (mountedRef.current && currentProjectRef.current === startedFor) setInviting(false)
    }
  }

  const accessCount = roster.length === 1 ? '1 person has access' : `${roster.length} people have access`

  return (
    <section className="share-panel" data-testid="share-panel" aria-label="Share project">
      <div className="share-panel-bar">
        <button
          type="button"
          className="chip-act share-panel-trigger"
          data-testid="share-panel-toggle"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          Share
        </button>
        <span className="share-panel-summary">{accessCount}</span>
      </div>

      {open && (
        <div className="share-panel-body" data-testid="share-panel-body">
          <div className="share-panel-head">
            <span className="share-panel-title">
              {projectName ? `Share ${projectName}` : 'Share project'}
            </span>
          </div>

          <div className="share-panel-actions">
            <button
              type="button"
              className="chip-act"
              data-testid="share-copy-link"
              onClick={() => { void handleCopyLink() }}
            >
              Copy link
            </button>
            {canInvite && (
              <button
                type="button"
                className="chip-act"
                data-testid="share-invite-toggle"
                aria-expanded={inviteOpen}
                onClick={toggleInvite}
              >
                Invite
              </button>
            )}
          </div>

          {copyStatus === 'copied' && (
            <p className="share-panel-status" role="status" data-testid="share-copy-status">
              Link copied.
            </p>
          )}
          {copyStatus === 'failed' && fallbackUrl && (
            <div className="share-panel-fallback">
              <p className="share-panel-error" role="alert">
                Clipboard access was blocked. Copy the link below.
              </p>
              <label>
                Share link
                <input
                  type="text"
                  readOnly
                  aria-label="Share link"
                  value={fallbackUrl}
                  onFocus={(event) => event.target.select()}
                />
              </label>
            </div>
          )}

          <p className="share-panel-note">
            Links open for people who already have access to this project.
          </p>

          <ul className="share-access-list" aria-label="Who has access" data-testid="share-access-list">
            {roster.map((member) => {
              const label = memberLabel(member)
              return (
                <li key={member.member_id} className="share-access-row">
                  <span className="share-access-name">
                    {label}
                    {member.member_id === viewerId && ' (you)'}
                  </span>
                  <span className="share-access-role">{member.role}</span>
                </li>
              )
            })}
          </ul>

          {canInvite && inviteOpen && (
            <div className="share-panel-invite" data-testid="share-invite-section">
              {identitiesBusy && (
                <p className="share-panel-status" role="status">Loading organization members...</p>
              )}
              {identitiesError && (
                <p className="share-panel-error" role="alert">{identitiesError}</p>
              )}
              {!identitiesBusy && identities == null && (
                <div>
                  <p className="share-panel-note" role="status">
                    Load organization members to choose someone to invite.
                  </p>
                  {typeof onLoadIdentities === 'function' && (
                    <button type="button" className="chip-act" onClick={() => { void onLoadIdentities() }}>
                      Load organization members
                    </button>
                  )}
                </div>
              )}
              {!identitiesBusy && identities != null && choices.length === 0 && (
                <p className="share-panel-note" role="status">
                  No organization members are available to invite.
                </p>
              )}
              {choices.length > 0 && (
                <form className="share-panel-invite-form" onSubmit={submitInvite}>
                  <label>
                    Search organization members
                    <input
                      type="search"
                      autoComplete="off"
                      enterKeyHint="search"
                      value={search}
                      onChange={(event) => { setSearch(event.target.value); setInviteBinding('') }}
                      disabled={inviting}
                    />
                  </label>
                  <label>
                    Invite member
                    <select
                      aria-label="Share invite member"
                      value={selected ? inviteBinding : ''}
                      onChange={(event) => setInviteBinding(event.target.value)}
                      disabled={inviting || filteredChoices.length === 0}
                      required
                    >
                      <option value="">Choose an organization member</option>
                      {filteredChoices.map((identity) => (
                        <option key={identity.binding_id} value={identity.binding_id}>
                          {identityText(identity)}
                        </option>
                      ))}
                    </select>
                  </label>
                  {filteredChoices.length === 0 && (
                    <p className="share-panel-note" role="status">No organization members match your search.</p>
                  )}
                  <label>
                    Role
                    <select
                      aria-label="Share invite role"
                      value={selectedInviteRole}
                      onChange={(event) => setInviteRole(event.target.value)}
                      disabled={inviting}
                    >
                      {allowedRoles.map((role) => (
                        <option key={role} value={role}>{role}</option>
                      ))}
                    </select>
                  </label>
                  {!isOwner && (
                    <p className="share-panel-note">Only an owner can invite owners or editors.</p>
                  )}
                  <button
                    type="submit"
                    className="chip-act"
                    data-testid="share-invite-submit"
                    disabled={inviting || !selected}
                  >
                    {inviting ? 'Inviting...' : 'Send invite'}
                  </button>
                </form>
              )}
            </div>
          )}

          {inviteNotice && (
            <p className="share-panel-status" role="status" data-testid="share-invite-status">
              {inviteNotice}
            </p>
          )}
          {error && (
            <p className="share-panel-error" role="alert">
              {error}
            </p>
          )}
        </div>
      )}
    </section>
  )
}
