import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { readActiveScope } from './auth/activeScope.js'
import { createRequestGuard, FetchTimeoutError } from './fetchBudget.js'
import {
  connectIntegration,
  createIntegration,
  deleteIntegration,
  listIntegrations,
  isIntegrationOwner,
  testIntegration,
  updateIntegration,
} from './api.js'

// Transport for IntegrationsPanel.jsx: the workspace's connected REST APIs and
// remote MCP servers. Modeled on useTenantMcpRegistry.js: ONE fetch/mutate
// path, and a generation guard so a stale in-flight response (a slow list read
// that settles after a newer read or a mutation) can never overwrite newer
// state.
//
// The hook exposes a SAFE error string only. A server body, a status line, a
// request payload (which may carry a secret once) and an exception message
// never reach state: errors are mapped from the HTTP status to a closed set
// of plain sentences.

const FALLBACK = 'Integrations are unavailable right now. Try again.'
const STATUS_TEXT = Object.freeze({
  400: 'Integrations need a secure https address.',
  401: 'Sign in again to manage integrations.',
  403: 'Only the workspace owner on a plan with linked services can change integrations.',
  404: 'That integration no longer exists. Refresh the list.',
  409: 'That slug is already in use. Choose another.',
  422: 'Check the highlighted fields and try again.',
  429: 'Too many integrations or requests. Remove one or try again later.',
  502: 'The service could not be reached. Try again.',
  503: 'The service could not be reached. Try again.',
  504: 'The service took too long to answer. Try again.',
})

/** Closed status -> sentence map. Never reads a message, a body or a payload. */
export function integrationErrorText(error) {
  if (error instanceof FetchTimeoutError) return STATUS_TEXT[504]
  const status = Number(error?.status)
  if (Number.isInteger(status) && STATUS_TEXT[status]) return STATUS_TEXT[status]
  if (error instanceof TypeError) return 'Could not reach the service. Check the connection and retry.'
  return FALLBACK
}

const initial = { integrations: [], loading: false, loaded: false, busyIds: {}, error: null, errorStatus: null, owner: false }

export default function useWorkspaceIntegrations({ enabled = false, account, workspace, entitled = false } = {}) {
  const scope = useMemo(() => ({ account, workspace, enabled, entitled }), [account, workspace, enabled, entitled])
  const active = useRef(null)
  const refreshGuardRef = useRef(null)
  if (!refreshGuardRef.current) refreshGuardRef.current = createRequestGuard()
  const ownerGuardRef = useRef(null)
  if (!ownerGuardRef.current) ownerGuardRef.current = createRequestGuard()
  const [state, setState] = useState(initial)
  const view = state.scope === scope ? state : initial
  const current = useCallback(() => active.current?.scope === scope && readActiveScope() === scope.account, [scope])

  const refresh = useCallback(async () => {
    if (!current()) return
    const session = active.current
    const seq = ++session.sequence
    const req = refreshGuardRef.current.begin(scope)
    const latest = () => req.isCurrent() && current() && session === active.current && seq === session.sequence
    setState(prev => ({ ...prev, loading: true, error: null, errorStatus: null }))
    try {
      const { integrations } = await listIntegrations({ signal: req.signal })
      if (latest()) setState(prev => ({ ...prev, integrations, loaded: true, loading: false, errorStatus: null }))
    } catch (error) {
      if (latest()) {
        setState(prev => ({
          ...prev,
          loading: false,
          loaded: prev.integrations.length > 0 ? prev.loaded : false,
          error: integrationErrorText(error),
          errorStatus: typeof error?.status === 'number' ? error.status : null,
        }))
      }
    }
  }, [current, scope])

  useLayoutEffect(() => {
    refreshGuardRef.current.invalidate(scope)
    ownerGuardRef.current.invalidate(scope)
    setState({ ...initial, scope })
    if (!enabled || !account || !workspace || readActiveScope() !== account) return
    const session = { scope, sequence: 0, locks: new Set(), owner: false }
    active.current = session
    refresh()
    if (entitled) {
      const ownerReq = ownerGuardRef.current.begin(scope)
      isIntegrationOwner(workspace, { signal: ownerReq.signal }).then(owner => {
        if (ownerReq.isCurrent() && current() && active.current === session) {
          session.owner = owner
          setState(prev => ({ ...prev, owner }))
        }
      }).catch(error => {
        if (ownerReq.isCurrent() && current() && active.current === session && error.status !== 403) {
          setState(prev => ({
            ...prev,
            error: integrationErrorText(error),
            errorStatus: typeof error?.status === 'number' ? error.status : null,
          }))
        }
      })
    }
    return () => {
      active.current = null
      refreshGuardRef.current.abort()
      ownerGuardRef.current.abort()
    }
  }, [scope, current, refresh, enabled, account, workspace, entitled])

  async function mutate(id, action, call) {
    const session = active.current
    if (!current() || !session.owner || session.locks.has(id)) return null
    session.locks.add(id)
    const valid = () => current() && active.current === session
    setState(prev => ({ ...prev, error: null, busyIds: { ...prev.busyIds, [id]: true } }))
    try {
      const result = await call()
      if (!valid()) return null
      if (action === 'connect') return result.authorize_url
      session.sequence++
      const row = result.integration || result
      setState(prev => {
        const rows = prev.integrations
        const integrations = action === 'remove' ? rows.filter(item => item.id !== id)
          : action === 'create' ? [...rows.filter(item => item.id !== row.id), row]
            : rows.map(item => item.id === id ? row : item)
        return { ...prev, integrations, loading: false }
      })
      if (action === 'create') return { integration: row, authorize_url: result.authorize_url }
      return action === 'remove' ? true : row
    } catch (error) {
      if (valid()) setState(prev => ({ ...prev, error: error.status === 409 && action !== 'create'
        ? 'Refresh the integration and try again.' : integrationErrorText(error) }))
      return null
    } finally {
      session.locks.delete(id)
      if (valid()) setState(prev => {
        const busyIds = { ...prev.busyIds }
        delete busyIds[id]
        return { ...prev, busyIds }
      })
    }
  }

  return {
    ...view, limit: 25, creating: !!view.busyIds.create, refresh,
    create: payload => mutate('create', 'create', () => createIntegration(payload)),
    connect: id => mutate(id, 'connect', () => connectIntegration(id)),
    test: id => mutate(id, 'test', () => testIntegration(id)),
    toggleApprovalForReads: (id, value) => mutate(id, 'toggle', () =>
      updateIntegration(id, { require_approval_for_reads: value })),
    remove: id => mutate(id, 'remove', () => deleteIntegration(id)),
    clearError: () => setState(prev => ({ ...prev, error: null })),
  }
}
