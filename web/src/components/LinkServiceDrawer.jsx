import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import EscCap from './EscCap.jsx'
import './popovers.css'
import useExit from '../useExit.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { isCompositionKey } from '../lib/keyComposition.js'
import { humanizeError } from '../errorHumanize.js'
import useFieldValidation from '../lib/useFieldValidation.js'
import { describeListState } from '../fetchBudget.js'

// Standardization slice 8c. Reuses ClaudeAccountPanel.jsx's isolated-field
// discipline verbatim: single-purpose fields (a URL and a label, nothing
// else), no free-text secret paste, fields cleared after submit, a
// reassurance line. It intentionally carries NO masked API-key field: the
// router (server/routers/tenant_mcp.py RegisterRequest) accepts only
// {url, label} today — there is no key-kind wire shape to mount a field
// for, so adding one here would be a client-invented affordance the server
// cannot honor. It also reuses the trigger+popover CHROME classes
// (.claude-acct/.claude-pop/.ca-*) byte-for-byte, and the trigger's look by selector (.link-svc-trigger beside .claude-trigger): those
// rules in styles.css/popovers.css are a generic popover primitive, not
// Claude-specific, so a second consumer costs zero new CSS.
//
// State chips use the registry's authorization state as their source of truth.
// Health checks report reachability separately and can downgrade a row to
// unreachable, but can never upgrade a row to connected. The router's list/health routes never project an error
// reason (tenant_mcp.py `_project()` — id/label/host/state/linked_at only),
// so "error" never claims a cause it was not given; the one place a reason
// IS available is a connect call's own synchronous failure response, shown
// inline and only until the next refresh.
//
// Nothing here ever reads a field beyond {id, label, host, state, linked_at}
// off a server record — never a spread, never a raw dump — so an upstream
// tool name or a credentialed URL riding along in a hostile payload has no
// path to the DOM even if a record carried one.
const authorizationState = (server) => (
  server.state === 'connected' ? 'connected'
    : server.state === 'error' ? 'sign-in-failed'
      : server.state === 'connecting' ? 'sign-in-pending'
      : 'sign-in-needed'
)
const reachabilityState = (result) => (result?.state === 'error' ? 'unreachable' : 'reachable')
const VERCEL_HOST = 'mcp.vercel.com'
const isAllowedAuthorizationUrl = (url) => (
  url.protocol === 'https:'
  || (url.protocol === 'http:' && ['localhost', '127.0.0.1', '::1', '[::1]'].includes(url.hostname))
)

export default function LinkServiceDrawer({
  mock,
  servers,
  loading,
  busy,
  error,
  open,
  onToggle,
  onRegister,
  onConnect,
  onRefresh,
  onHealth,
  onUnlink,
}) {
  const [url, setUrl] = useState('')
  const [label, setLabel] = useState('')
  const [confirmUnlink, setConfirmUnlink] = useState(null)
  const [connectErrors, setConnectErrors] = useState({})
  const [healthResults, setHealthResults] = useState({})
  const [registerError, setRegisterError] = useState(null)
  const [refreshedServers, setRefreshedServers] = useState(null)
  const [connecting, setConnecting] = useState(null)
  const { register, errors, errorId, validateAll, focusFirstInvalid, reset: resetValidation } = useFieldValidation()
  const connectLock = useRef(false)
  const activeAuthorizations = useRef(new Map())
  // Retain a successful registration for retry even if the hook's list refresh fails.
  const registeredVercel = useRef(null)
  const rootRef = useRef(null)
  const triggerRef = useRef(null)
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  const labelInputRef = useRef(null)
  const wasOpen = useRef(false)
  const healthGeneration = useRef({})
  const automaticallyCheckedIds = useRef(new Set())
  const drawerOpenRef = useRef(open)
  const authorizationTabOpened = useRef(false)
  const authorizationRefreshInFlight = useRef(false)
  const registryRefreshRef = useRef(onRefresh)
  const pop = useExit(open)
  const list = Array.isArray(refreshedServers) ? refreshedServers : Array.isArray(servers) ? servers : []
  const serverIdsKey = JSON.stringify([...new Set(list.map((server) => server.id))].sort())
  const listFailed = error?.kind === 'list'
  const mutationError = listFailed ? error.mutationError : error
  const vercelServer = list.find((server) => server.host === VERCEL_HOST)
  const serviceBusy = busy || connecting !== null
  const shownState = (server) => {
    if (server.state === 'error') return authorizationState(server)
    const result = healthResults[server.id]
    if (result?.sourceState === server.state && result.reachability === 'unreachable') return 'unreachable'
    return authorizationState(server)
  }
  const healthContext = useRef(null)
  healthContext.current = { list, onHealth }
  drawerOpenRef.current = open
  registryRefreshRef.current = onRefresh

  const reconcileRegistry = (records) => {
    if (!Array.isArray(records)) return // A failed refresh is not an empty registry.
    if (!records.some((record) => record.id === registeredVercel.current && record.host === VERCEL_HOST)) {
      registeredVercel.current = null
    }
    for (const [id, authorization] of activeAuthorizations.current) {
      const record = records.find((row) => row.id === id)
      if (!record || record.state === 'connected' || record.state === 'error' || authorization.popup.closed) {
        activeAuthorizations.current.delete(id)
      }
    }
  }

  useEffect(() => {
    reconcileRegistry(servers)
    setRefreshedServers(null)
  }, [servers])

  useLayoutEffect(() => {
    if (mock) return
    if (open) closeRef.current?.focus()
    else if (wasOpen.current && (document.activeElement === document.body || dialogRef.current?.contains(document.activeElement))) triggerRef.current?.focus()
    wasOpen.current = open
  }, [open, mock])

  useEffect(() => {
    if (!open || mock) {
      automaticallyCheckedIds.current.clear()
      return undefined
    }
    const currentIds = new Set(healthContext.current.list.map((server) => server.id))
    automaticallyCheckedIds.current.forEach((id) => {
      if (!currentIds.has(id)) automaticallyCheckedIds.current.delete(id)
    })
    const check = async (server) => {
      const generation = (healthGeneration.current[server.id] || 0) + 1
      healthGeneration.current[server.id] = generation
      try {
        const result = await healthContext.current.onHealth?.(server.id)
        if (!drawerOpenRef.current || generation !== healthGeneration.current[server.id]) return
        if (!result?.state) return
        setHealthResults((current) => ({
          ...current,
          [server.id]: { reachability: reachabilityState(result), sourceState: server.state },
        }))
      } catch (e) {
        if (drawerOpenRef.current && generation === healthGeneration.current[server.id]) {
          setHealthResults((current) => ({
            ...current,
            [server.id]: { reachability: 'unreachable', sourceState: server.state },
          }))
          setConnectErrors((current) => ({ ...current, [server.id]: humanizeError(e) }))
        }
      }
    }
    const refreshHealth = () => {
      healthContext.current.list.forEach((server) => { void check(server) })
    }
    const refreshAfterAuthorization = async () => {
      if (!authorizationTabOpened.current || authorizationRefreshInFlight.current) return
      authorizationTabOpened.current = false
      authorizationRefreshInFlight.current = true
      refreshHealth()
      try {
        const nextServers = await registryRefreshRef.current?.()
        if (drawerOpenRef.current && Array.isArray(nextServers)) {
          reconcileRegistry(nextServers)
          setRefreshedServers(nextServers)
        }
      } catch (e) {
        if (drawerOpenRef.current) setRegisterError(humanizeError(e))
      } finally {
        authorizationRefreshInFlight.current = false
      }
    }
    // Check each row once when it first appears, including rows loaded after opening.
    healthContext.current.list.forEach((server) => {
      if (automaticallyCheckedIds.current.has(server.id)) return
      automaticallyCheckedIds.current.add(server.id)
      void check(server)
    })
    // Refresh authorization and reachability when returning from service sign-in.
    const onFocus = () => { void refreshAfterAuthorization() }
    const onVisible = () => { if (document.visibilityState === 'visible') void refreshAfterAuthorization() }
    window.addEventListener('focus', onFocus)
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      window.removeEventListener('focus', onFocus)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [open, mock, serverIdsKey])

  // S27: Escape is the owner stack's (menu layer: this is an anchored popover).
  useEscapeOwner('link-service', !!open && !mock, () => onToggle(false), { layer: 'menu', scope: rootRef })
  useEffect(() => {
    if (!open) return undefined
    const onDoc = (event) => {
      if (rootRef.current && !rootRef.current.contains(event.target)) onToggle(false)
    }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [open, onToggle])

  useEffect(() => {
    if (!open) {
      setConfirmUnlink(null)
      resetValidation()
    }
  }, [open, resetValidation])

  if (mock) return null

  const validateLabel = (value) => {
    const trimmed = String(value || '').trim()
    if (!trimmed) return 'Enter a service label.'
    if (trimmed.length > 80) return 'Service label must be 80 characters or fewer.'
    return null
  }
  const validateUrl = (value) => {
    const trimmed = String(value || '').trim()
    if (!trimmed) return 'Enter a service URL.'
    let parsed
    try { parsed = new URL(trimmed) } catch { return 'Enter a valid HTTPS address, such as https://mcp.example.com/sse.' }
    if (parsed.protocol !== 'https:') return 'Use a secure HTTPS address.'
    return null
  }

  const submit = async (event) => {
    event?.preventDefault?.()
    if (serviceBusy || connectLock.current) return
    if (!validateAll()) {
      focusFirstInvalid()
      return
    }
    const u = url.trim()
    const l = label.trim()
    setRegisterError(null)
    try {
      const result = await onRegister(u, l)
      if (!result) {
        setRegisterError('The service was not linked. Sign in to your workspace and try again.')
        return
      }
      setUrl('')
      setLabel('')
      resetValidation()
    } catch (e) {
      setRegisterError(humanizeError(e))
      // onRegister's caller (useTenantMcpRegistry) already recorded `error`;
      // fields are deliberately LEFT FILLED on failure so a rejected label
      // or URL is not silently discarded.
    }
  }

  const runConnect = async (id, vercel = false) => {
    if (busy || connectLock.current) return
    if (vercel && !id) id = registeredVercel.current
    const pendingAuthorization = id && activeAuthorizations.current.get(id)
    if (pendingAuthorization && !pendingAuthorization.popup.closed) {
      pendingAuthorization.popup.focus?.()
      authorizationTabOpened.current = true
      return
    }
    if (id) activeAuthorizations.current.delete(id)
    connectLock.current = true
    setConnecting(vercel && !id ? 'Registering Vercel…' : 'Opening sign-in…')
    setRegisterError(null)
    if (id) setConnectErrors((current) => ({ ...current, [id]: null }))
    // Reserve during the click, before either registration or authorization awaits.
    let popup
    try {
      popup = window.open('about:blank', '_blank')
      if (popup) popup.opener = null
      if (vercel && (!popup || popup.closed)) {
        throw new Error('The sign-in tab was blocked or closed. Allow pop-ups and try Connect again.')
      }
      if (vercel && !id) {
        id = registeredVercel.current
        if (!id) {
          const record = await onRegister(`https://${VERCEL_HOST}`, 'Vercel')
          if (!record?.id || record.host !== VERCEL_HOST) {
            throw new Error('Vercel was not linked. Refresh linked services and try again.')
          }
          id = record.id
          registeredVercel.current = id
          const projected = { id, label: record.label, host: record.host, state: record.state, linked_at: record.linked_at }
          setRefreshedServers((current) => [...(current || list).filter((row) => row.id !== id), projected])
        }
      }
      setConnectErrors((current) => ({ ...current, [id]: null }))
      setConnecting('Opening sign-in…')
      const result = await onConnect(id)
      const startUrl = result?.authorize_url
      if (typeof startUrl === 'string' && startUrl.trim()) {
        if (!popup || popup.closed) {
          setConnectErrors((current) => ({ ...current, [id]: 'The sign-in tab was blocked or closed. Allow pop-ups and try Connect again.' }))
        } else {
          const authorizationUrl = new URL(startUrl, window.location.href)
          if (!isAllowedAuthorizationUrl(authorizationUrl)) {
            popup.close()
            setConnectErrors((current) => ({ ...current, [id]: 'The service provided an unsafe sign-in link. Try Connect again.' }))
            return
          }
          popup.location.replace(authorizationUrl.toString())
          activeAuthorizations.current.set(id, { popup })
          authorizationTabOpened.current = true
        }
      } else {
        popup?.close()
        setConnectErrors((current) => ({ ...current, [id]: 'The service did not provide a sign-in link. Try Connect again.' }))
      }
    } catch (e) {
      popup?.close()
      const reason = humanizeError(e?.body?.error?.message || e)
      if (id) setConnectErrors((current) => ({ ...current, [id]: reason }))
      else setRegisterError(reason)
    } finally {
      connectLock.current = false
      setConnecting(null)
    }
  }

  const runHealth = async (id) => {
    const generation = (healthGeneration.current[id] || 0) + 1
    healthGeneration.current[id] = generation
    try {
      const result = await onHealth(id)
      if (generation !== healthGeneration.current[id]) return
      if (!result?.state) throw new Error('Connection status is unavailable. Try Health again.')
      setHealthResults((current) => ({
        ...current,
        [id]: {
          reachability: reachabilityState(result),
          sourceState: list.find((server) => server.id === id)?.state,
        },
      }))
      setConnectErrors((current) => ({ ...current, [id]: null }))
    } catch (e) {
      if (generation === healthGeneration.current[id]) {
        setHealthResults((current) => ({
          ...current,
          [id]: { reachability: 'unreachable', sourceState: list.find((server) => server.id === id)?.state },
        }))
        setConnectErrors((current) => ({ ...current, [id]: humanizeError(e) }))
      }
    }
  }

  const runUnlink = async (id) => {
    try {
      await onUnlink(id)
      activeAuthorizations.current.delete(id)
      if (registeredVercel.current === id) registeredVercel.current = null
      healthGeneration.current[id] = (healthGeneration.current[id] || 0) + 1
      automaticallyCheckedIds.current.delete(id)
      setConnectErrors((current) => { const next = { ...current }; delete next[id]; return next })
      setHealthResults((current) => { const next = { ...current }; delete next[id]; return next })
    } catch (e) {
      const reason = humanizeError(e?.body?.error?.message || e)
      setConnectErrors((current) => ({ ...current, [id]: reason }))
    } finally {
      setConfirmUnlink(null)
    }
  }

  const chipClass = (state) => (
    state === 'connected' ? 'done'
      : state === 'unreachable' || state === 'sign-in-failed' ? 'fail'
        : 'sub'
  )
  const chipWord = (state) => (
    state === 'connected' ? 'Connected'
      : state === 'unreachable' ? 'Unreachable'
        : state === 'sign-in-failed' ? 'Sign-in failed, try again'
        : state === 'sign-in-pending' ? 'Sign-in pending'
        : 'Sign in needed'
  )

  return (
    <span className="claude-acct link-svc" ref={rootRef}>
      <button
        // Its OWN class, not `.claude-trigger`: the trust-state e2e row locates
        // the account panel's trigger by that class (panel.locator('.claude-trigger'),
        // web/e2e/local/trust-state.spec.mjs:98) and strict mode needs it alone.
        // The look is shared by selector (`.claude-trigger, .link-svc-trigger` in
        // styles.css and landing.css), never by wearing the account's class.
        className="link-svc-trigger"
        ref={triggerRef}
        onClick={() => onToggle(!open)}
        aria-expanded={open}
        aria-haspopup="dialog"
        title="Manage linked services for your workspace"
      >
        <span className="ca-k">Linked services</span>
        <span className={`ca-state ${list.some((s) => shownState(s) === 'connected') ? 'on' : ''}`}>
          {loading ? 'checking' : listFailed ? 'Unavailable' : `${list.length} linked`}
        </span>
      </button>

      {pop.shown && (
        <div ref={dialogRef} inert={!open ? '' : undefined} aria-hidden={!open || undefined} title={busy ? 'Please wait for the service update.' : undefined} className={`claude-pop${pop.exiting ? ' exit' : ''}`} role="dialog" aria-label="Linked services">
          <div className="ca-head">
            <span>Link a service</span>
            <EscCap ref={closeRef} onClick={() => onToggle(false)} label="Close linked services panel" />
          </div>

          <div className="ca-setup" role="group" aria-label="Vercel setup">
            <b>Vercel</b>
            <p className="ca-copy">Host your app in your own Vercel account. Connecting does not publish your site.</p>
            <p className="ca-copy"><a href="https://vercel.com/signup" target="_blank" rel="noopener noreferrer">Create Vercel account</a></p>
            <button className="btn primary ca-act" onClick={() => runConnect(vercelServer?.id, true)}
              disabled={serviceBusy || loading || listFailed || vercelServer?.state === 'connected'}>
              {vercelServer?.state === 'connected' ? 'Vercel connected' : 'Connect Vercel'}
            </button>
            {connecting && <p className="ca-copy" role="status">{connecting}</p>}
          </div>

          <div className="ca-linked">
            {(() => {
              const listState = describeListState({
                noun: 'linked services',
                loading,
                loaded: !loading && !listFailed,
                error: listFailed ? error : null,
                errorStatus: listFailed ? error.status : null,
                totalCount: list.length,
                visibleCount: list.length,
                sentences: {
                  loading: 'Loading linked services...',
                  noAccess: 'You do not have access to linked services in this workspace.',
                  failed: 'Linked services could not be loaded.',
                  filtered: 'No linked services match your filter.',
                  empty: 'No services linked yet.',
                },
                actions: {
                  loading: 'Retry',
                  noAccess: 'Retry',
                  failed: 'Retry',
                  filtered: 'Clear filter',
                  empty: 'Link service',
                },
              })
              if (listState?.kind === 'loading') {
                return <p className="ca-copy" role="status" data-list-state="loading">{listState.sentence}</p>
              }
              if (listState?.kind === 'no-access') {
                return (
                  <div className="field-err" role="alert" data-list-state="no-access">
                    <p>{listState.sentence}</p>
                    <button type="button" className="chip-act" onClick={error.retry} disabled={loading} title={loading ? 'Checking linked services.' : undefined}>
                      {listState.actionLabel}
                    </button>
                  </div>
                )
              }
              if (listState?.kind === 'failed') {
                return (
                  <div className="field-err" role="alert" data-list-state="failed">
                    <p>{listState.sentence}</p>
                    <p>{humanizeError(error)}</p>
                    <button type="button" className="chip-act" onClick={error.retry} disabled={loading} title={loading ? 'Checking linked services.' : undefined}>
                      {listState.actionLabel}
                    </button>
                  </div>
                )
              }
              if (listState?.kind === 'empty') {
                return (
                  <div data-list-state="empty">
                    <p className="ca-copy">{listState.sentence}</p>
                    <button type="button" className="chip-act" onClick={() => labelInputRef.current?.focus()}>
                      {listState.actionLabel}
                    </button>
                  </div>
                )
              }
              if (listFailed) {
                return (
                  <div className="field-err" role="alert" data-list-state="failed">
                    <p>Linked services could not be loaded.</p>
                    <p>{humanizeError(error)}</p>
                    <button type="button" className="chip-act" onClick={error.retry} disabled={loading} title={loading ? 'Checking linked services.' : undefined}>Retry</button>
                  </div>
                )
              }
              return null
            })()}
            <div className="ca-account-list">
              {list.map((server) => {
                const connectErr = connectErrors[server.id]
                const result = healthResults[server.id]
                const health = result && result.sourceState === server.state ? result.reachability : null
                const state = shownState(server)
                return (
                  <div className="ca-account" key={server.id}>
                    <div className="ca-account-main">
                      <b>{server.label}</b>
                      <span className={`state ${chipClass(state)}`}>{chipWord(state)}</span>
                    </div>
                    <div className="ca-account-meta">
                      {server.host && <span>{server.host}</span>}
                      {health && <span>Connection checked: {health === 'unreachable' ? 'Unreachable' : 'Reachable'}</span>}
                    </div>
                    {server.state === 'connecting' && <p className="ca-copy">Finish sign-in in the service tab. Connect resumes the current attempt.</p>}
                    {connectErr && (
                      <div className="field-err" role="alert"><span className="dot red" />{connectErr}</div>
                    )}
                    <div className="ca-account-actions">
                      <button className="chip-act" onClick={() => runConnect(server.id)} disabled={serviceBusy}>Connect</button>
                      <button className="chip-neutral" onClick={() => runHealth(server.id)} disabled={serviceBusy}>Health</button>
                      {confirmUnlink !== server.id ? (
                        <button className="chip-danger" onClick={() => setConfirmUnlink(server.id)} disabled={serviceBusy}>Unlink</button>
                      ) : (
                        <>
                          <button className="chip-danger-confirm" onClick={() => runUnlink(server.id)} disabled={serviceBusy}>
                            {busy ? 'Unlinking…' : 'Unlink'}
                          </button>
                          <button className="chip-neutral" onClick={() => setConfirmUnlink(null)} disabled={serviceBusy}>Keep</button>
                        </>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          </div>

          <form className="ca-setup" noValidate onSubmit={submit}>
            <p className="ca-copy">Link a service by its secure <b>HTTPS</b> address. You may be asked to sign in to the service.</p>
            <label className={`ca-field${errors.label ? ' field-invalid' : ''}`}>
              <span className="ca-field-k">Service label</span>
              <input
                type="text"
                value={label}
                placeholder="Billing tool"
                maxLength={80}
                disabled={serviceBusy}
                {...register('label', validateLabel, {
                  value: label,
                  ref: labelInputRef,
                  onChange: (event) => setLabel(event.target.value),
                })}
              />
            </label>
            {errors.label && <div id={errorId('label')} className="field-err" role="alert">{errors.label}</div>}
            <label className={`ca-field${errors.url ? ' field-invalid' : ''}`}>
              <span className="ca-field-k">Service URL</span>
              <input
                type="text"
                value={url}
                onKeyDown={(event) => {
                  if (isCompositionKey(event)) return
                  if (event.key === 'Enter') { event.preventDefault(); void submit() }
                }}
                placeholder="https://mcp.example.com/sse"
                autoComplete="off"
                spellCheck={false}
                disabled={serviceBusy}
                {...register('url', validateUrl, {
                  value: url,
                  onChange: (event) => setUrl(event.target.value),
                })}
              />
            </label>
            {errors.url && <div id={errorId('url')} className="field-err" role="alert">{errors.url}</div>}
            <button type="submit" className="btn primary ca-act" disabled={serviceBusy} title={serviceBusy ? 'Please wait for the service update.' : undefined}>
              {busy ? 'Linking…' : 'Link service'}
            </button>
            <p className="ca-note">Your sign-in details are stored securely and are hidden in this panel.</p>
          </form>
          {registerError && <div className="field-err" role="alert">{registerError}</div>}
          {mutationError && <div className="field-err" role="alert"><span className="dot red" />{humanizeError(mutationError)}</div>}
        </div>
      )}
    </span>
  )
}
