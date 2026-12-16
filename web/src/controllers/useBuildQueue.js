// The builds poll (standardization slice 11a): GET /api/builds on a bounded
// cadence in live mode, every record validated through lib/buildQueue.js
// before it reaches a host, malformed ones DROPPED and counted, never rendered.
// Mock mode makes no request at all (the rail shows the in-session run only).
//
// Failure posture: a failed poll keeps the last good list and records one
// warning; a 401 stops the poll (the jobs poll already owns the auth gate, so
// this hook never flips it) until `resume()` is called.
//
// `status` (W6-E01) tells the rail how far to trust the list: 'idle' in mock
// mode; 'live' while polling is enabled and no refresh has failed since the
// last good one or since polling started (so it reads live from mount: an
// empty list with no failure is not stale); 'stale' after any non-401
// failure; 'auth' after a 401 stopped the poll. The last good list survives
// both degraded states; `resume()` recovers either one by polling again at once.
import { useCallback, useEffect, useRef, useState } from 'react'

import { listBuilds as defaultListBuilds } from '../api.js'
import { createRequestGuard } from '../fetchBudget.js'
import { isInvestorSession } from '../investorDemo.js'
import { serviceState } from '../lib/serviceAuthSession.js'
import { parseBuildRecords, runningBuildCount } from '../lib/buildQueue.js'

const isUnauthorized = (error) => error?.status === 401 || / -> 401$/.test(String(error?.message || ''))
const isForbidden = (error) => error?.status === 403 || / -> 403$/.test(String(error?.message || ''))

export default function useBuildQueue({
  mock = false,
  pollIntervalMs = 5000,
  limit = 20,
  scopeKey = null,
  services = null,
} = {}) {
  const [builds, setBuilds] = useState([])
  const [warnings, setWarnings] = useState([])
  const [dropped, setDropped] = useState(0)
  const [generation, setGeneration] = useState(0)
  const [status, setStatus] = useState(mock ? 'idle' : 'live')
  const [loading, setLoading] = useState(!mock)
  const [loaded, setLoaded] = useState(mock)
  const [errorStatus, setErrorStatus] = useState(null)
  const listRef = useRef((services && services.listBuilds) || defaultListBuilds)
  listRef.current = (services && services.listBuilds) || defaultListBuilds

  useEffect(() => {
    if (mock || (isInvestorSession() && !serviceState().mode)) {
      setBuilds([])
      setWarnings([])
      setDropped(0)
      setStatus('idle')
      setLoading(false)
      setLoaded(true)
      setErrorStatus(null)
      return undefined
    }
    // Scope or mode changed: clear prior scope's rows and start fresh so a late
    // response from another project cannot populate this view.
    setBuilds([])
    setWarnings([])
    setDropped(0)
    setStatus('live')
    setLoading(true)
    setLoaded(false)
    setErrorStatus(null)
    let alive = true
    let timer = null
    const guard = createRequestGuard()
    // Scope-level guard: invalidated only on scope or project change, resume,
    // or unmount, never on a same-scope poll tick.
    const scopeReq = guard.begin(scopeKey)
    // Out-of-order guard: each request is numbered and scoped, and a result
    // applies only when it is newer than the last applied one for this scope.
    let seq = 0
    let applied = 0
    let paused = false
    let inFlight = false
    const tick = async () => {
      if (inFlight || paused || !alive) return
      inFlight = true
      const mine = ++seq
      const mayApply = () => alive && !paused && scopeReq.isCurrent() && mine > applied
      try {
        let body
        try {
          body = await listRef.current(undefined, limit, { signal: scopeReq.signal })
        } catch (cause) {
          if (!mayApply()) return
          applied = mine
          setLoading(false)
          if (isUnauthorized(cause)) {
            paused = true
            if (timer) {
              clearInterval(timer)
              timer = null
            }
            setStatus('auth')
            setErrorStatus(401)
            setWarnings(['builds: sign-in required'])
            return
          }
          if (isForbidden(cause)) {
            paused = true
            if (timer) {
              clearInterval(timer)
              timer = null
            }
            setStatus('forbidden')
            setErrorStatus(403)
            setWarnings(['builds: access denied'])
            return
          }
          setStatus('stale')
          setErrorStatus(typeof cause?.status === 'number' ? cause.status : null)
          setWarnings(['builds: poll failed'])
          return
        }
        if (!mayApply()) return
        applied = mine
        const { records, dropped: bad } = parseBuildRecords(body && body.builds)
        const serverWarnings = Array.isArray(body && body.warnings)
          ? body.warnings.filter((w) => typeof w === 'string' && w.length <= 200).slice(0, 20)
          : []
        setBuilds(records)
        setDropped(bad.length)
        setStatus('live')
        setLoaded(true)
        setLoading(false)
        setErrorStatus(null)
        setWarnings(bad.length ? [...serverWarnings, `builds: ${bad.length} malformed record(s) dropped`] : serverWarnings)
      } finally {
        inFlight = false
      }
    }
    tick()
    timer = setInterval(tick, pollIntervalMs)
    return () => {
      alive = false
      guard.abort()
      if (timer) clearInterval(timer)
    }
  }, [generation, limit, mock, pollIntervalMs, scopeKey])

  const resume = useCallback(() => setGeneration((g) => g + 1), [])

  return { builds, warnings, dropped, status, loading, loaded, errorStatus, runningCount: runningBuildCount(builds), resume }
}
