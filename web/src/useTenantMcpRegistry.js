import { useCallback, useEffect, useRef, useState } from 'react'
import { humanizeError } from './errorHumanize.js'
import { createRequestGuard } from './fetchBudget.js'
import {
  connectTenantMcpServer,
  healthTenantMcpServer,
  listTenantMcpServers,
  registerTenantMcpServer,
  unlinkTenantMcpServer,
} from './api.js'

// Transport for LinkServiceDrawer.jsx (standardization slice 8c), shared by
// both scenes (App.jsx console, site/ToolCast.jsx stage) so the registry has
// ONE fetch/mutate path rather than two copies that can drift. Mirrors the
// generation-guard discipline of createPlatformTrustController.js (a stale
// in-flight read must never clobber a newer one) at hook scale, since this
// registry has exactly one resource, not four.
//
// `mock` renders the drawer inert (no network at all): the registry has no
// mock backend, the same posture ClaudeAccountPanel takes for the Claude
// grant (`if (mock) return null`).
export default function useTenantMcpRegistry({ mock = false, scopeKey = null } = {}) {
  const [servers, setServers] = useState([])
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [listError, setListError] = useState(null)
  const [listErrorStatus, setListErrorStatus] = useState(null)
  const generation = useRef(0)
  const listGuardRef = useRef(null)
  if (!listGuardRef.current) listGuardRef.current = createRequestGuard()
  const mutationRefreshGuardRef = useRef(null)
  if (!mutationRefreshGuardRef.current) mutationRefreshGuardRef.current = createRequestGuard()
  const scope = `${mock ? 'mock' : 'live'}:${scopeKey || ''}`
  // Read after an await: a mutation that settles after the switch to mock acts on the current mode.
  const mockRef = useRef(mock)
  mockRef.current = mock

  const runListRefresh = useCallback(async (guard) => {
    if (mock) {
      generation.current += 1
      listGuardRef.current.invalidate(scope)
      mutationRefreshGuardRef.current.invalidate(scope)
      setServers([])
      setLoading(false)
      setError(null)
      setListError(null)
      setListErrorStatus(null)
      return []
    }
    const gen = ++generation.current
    const req = guard.begin(scope)
    setLoading(true)
    setError(null)
    try {
      const list = await listTenantMcpServers({ signal: req.signal })
      if (!req.isCurrent() || gen !== generation.current) return list
      setServers(list)
      setListError(null)
      setListErrorStatus(null)
      return list
    } catch (e) {
      if (req.isCurrent() && gen === generation.current) {
        setListError(humanizeError(e))
        setListErrorStatus(typeof e?.status === 'number' ? e.status : null)
      }
      return null
    } finally {
      if (req.isCurrent() && gen === generation.current) setLoading(false)
    }
  }, [mock, scope])

  const refresh = useCallback(() => runListRefresh(listGuardRef.current), [runListRefresh])
  const refreshAfterMutation = useCallback(() => runListRefresh(mutationRefreshGuardRef.current), [runListRefresh])
  const refreshAfterMutationRef = useRef(refreshAfterMutation)
  refreshAfterMutationRef.current = refreshAfterMutation

  useEffect(() => {
    setServers([])
    setListError(null)
    setListErrorStatus(null)
    refresh()
    return () => {
      generation.current += 1
      listGuardRef.current.abort()
      mutationRefreshGuardRef.current.abort()
    }
  }, [mock, scope, refresh])

  const register = useCallback(async (url, label) => {
    if (mock) return null
    setBusy(true)
    setError(null)
    try {
      const record = await registerTenantMcpServer(url, label)
      await refreshAfterMutationRef.current()
      return record
    } catch (e) {
      if (!mockRef.current) setError(e?.body?.error?.message || humanizeError(e))
      throw e
    } finally {
      setBusy(false)
    }
  }, [mock])

  // Connect and health each mint their OWN error, keyed by server id, rather
  // than the shared `error` field: a failed health ping on one row must never
  // blank out a registration error on another, or vice-versa.
  const connect = useCallback(async (id) => {
    if (mock) return null
    setBusy(true)
    try {
      const result = await connectTenantMcpServer(id)
      await refreshAfterMutationRef.current()
      return result
    } finally {
      setBusy(false)
    }
  }, [mock])

  const health = useCallback(async (id) => {
    if (mock) return null
    return healthTenantMcpServer(id)
  }, [mock])

  const unlink = useCallback(async (id) => {
    if (mock) return null
    setBusy(true)
    setError(null)
    try {
      const result = await unlinkTenantMcpServer(id)
      await refreshAfterMutationRef.current()
      return result
    } catch (e) {
      if (!mockRef.current) setError(e?.body?.error?.message || humanizeError(e))
      throw e
    } finally {
      setBusy(false)
    }
  }, [mock])

  // SurfaceFrame forwards error unchanged; carry retry and status here without changing scene wiring.
  const visibleError = listError
    ? { kind: 'list', message: listError, status: listErrorStatus, retry: refresh, mutationError: error }
    : error
  return { servers, loading, busy, error: visibleError, refresh, register, connect, health, unlink }
}
