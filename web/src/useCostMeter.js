import { useEffect, useMemo, useRef, useState } from 'react'
import { getUsageCost } from './api.js'

export function useCostMeter({ enabled, tenantId, sessionScope, mock, knownGuest }) {
  const active = Boolean(enabled && tenantId && !mock && !knownGuest)
  const scope = useMemo(() => ({}), [active, tenantId, sessionScope])
  const [period, setPeriod] = useState('month')
  const [result, setResult] = useState(null)
  const actions = useRef(null)
  const current = result?.scope === scope ? result : null
  const visible = active && !current?.disabled

  useEffect(() => {
    if (!visible) return
    const controller = new AbortController()
    const { signal } = controller
    let pending
    let timer
    function refresh() {
      if (pending) return pending
      pending = getUsageCost({ period, signal }).then(summary => {
        if (signal.aborted) return
        if (summary?.tenant_id !== tenantId || !summary.month) throw new Error('Invalid spend summary')
        setResult({ scope, summary, unavailable: summary.month.coverage === 'unknown' })
        return summary
      }).catch(error => {
        if (!signal.aborted) setResult({ scope, disabled: error.status === 404, unavailable: true })
      }).finally(() => { pending = null })
      return pending
    }
    function onTurnSettled(turnId) {
      clearTimeout(timer)
      timer = setTimeout(async () => {
        const summary = await refresh()
        if (!signal.aborted && !summary?.recent_turns?.some(t => t.turn_id === turnId)) {
          timer = setTimeout(refresh, 1200)
        }
      }, 500)
    }
    actions.current = { refresh, onTurnSettled }
    const whenVisible = () => { if (document.visibilityState === 'visible') refresh() }
    refresh()
    const interval = setInterval(whenVisible, 60000)
    document.addEventListener('visibilitychange', whenVisible)
    return () => {
      actions.current = null
      controller.abort()
      clearTimeout(timer)
      clearInterval(interval)
      document.removeEventListener('visibilitychange', whenVisible)
    }
  }, [visible, scope, tenantId, period])

  const summary = current?.summary?.period === period ? current.summary : null
  return {
    enabled: visible, summary, period, setPeriod,
    loading: visible && !summary && !current?.unavailable,
    unavailable: Boolean(current?.unavailable),
    refresh: () => actions.current?.refresh(),
    onTurnSettled: id => actions.current?.onTurnSettled(id),
  }
}
