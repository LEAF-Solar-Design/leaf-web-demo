import React, { useEffect, useRef, useState } from 'react'
import { getGatewayModels, getModelRoute, setModelRoute } from '../api.js'
import EscCap from '../components/EscCap.jsx'
import { openStream } from '../converse.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { formatEstimatedUsd, replyCost, usageCost } from '../usage.js'
import { creditLine, keyConfigured, loadBudget, loadUsage } from './openrouter.js'
import OpenRouterConnect from './OpenRouterConnect.jsx'

function eligibleModel(row) {
  return typeof row?.id === 'string' && row.id.trim() && row.supports_tools !== false
    && !/anthropic|claude|\blocal\b|local_mini/i.test(row.id + ' ' + (row.label || ''))
}

// A single settings state backs the header, dialog and prompt. Never carry a
// pending write or an old account's readings across an identity change.
export function useStudioAi(identity, sessionId, takeCallback) {
  const [state, setState] = useState(null)
  const ai = identity && state?.identity === identity ? state : null
  useEffect(() => {
    if (!identity?.current()) {
      setState(null)
      return
    }
    const controller = new AbortController()
    const { signal } = controller
    const current = () => !signal.aborted && identity.current()
    const update = patch => {
      if (current()) setState(prev => prev?.identity === identity ? { ...prev, ...patch } : prev)
    }
    const exchange = takeCallback()
    setState({ identity, current, update, org: identity.org, budget: identity.budget,
      connected: undefined, open: !!exchange, pending: true, model: '', localDevice: null, budgetEpoch: 0 })
    async function initialize() {
      if (exchange) {
        const ok = await exchange(identity.org).catch(() => false)
        if (!current()) return
        update({ notice: ok ? 'OpenRouter connected.' : 'Could not connect OpenRouter. Try again.' })
        if (ok) {
          update({ connected: true, pending: false, budget: null })
          return
        }
      }
      const connected = await keyConfigured(signal).catch(() => null)
      update({ connected, initialConnection: connected, pending: false })
    }
    void initialize()
    return () => controller.abort()
  }, [identity, takeCallback])

  const update = ai?.update
  const connected = ai?.connected
  useEffect(() => {
    if (!update || connected === undefined || !identity.current()) return
    let active = true
    const catalogPromise = connected ? getGatewayModels('openrouter').catch(() => null) : Promise.resolve(null)
    Promise.all([catalogPromise, getModelRoute().catch(() => null)]).then(([catalog, route]) => {
      if (!active) return
      const localDevice = route?.choice === 'local_device' && route.local_device ? route.local_device : null
      if (!connected) {
        update({ localDevice })
        return
      }
      const models = Array.isArray(catalog?.models) ? catalog.models.filter(eligibleModel) : []
      const selected = route?.choice === 'gateway' ? route.gateway?.model : null
      update({ models, model: models.some(row => row.id === selected) ? selected : '', localDevice })
    }).catch(() => { if (active && connected) update({ models: [] }) })
    return () => { active = false }
  }, [identity, connected, update])

  useEffect(() => {
    if (!update || !sessionId || !identity.current()) return
    let active = true
    const costs = new Map()
    const stream = openStream(sessionId, 0, {
      onEvent(event) {
        if (!active || !event.turn_id || (event.session_id && event.session_id !== sessionId)) return
        if (event.type === 'turn_usage') {
          const cost = event.data?.list_price ? replyCost(event.data) : usageCost(event.data)
          costs.set(event.turn_id, formatEstimatedUsd(cost, { compact: true }))
        } else if (event.type === 'turn_complete') {
          update({ last: { sessionId, cost: costs.get(event.turn_id) } })
          costs.delete(event.turn_id)
        }
      },
    })
    return () => { active = false; stream.close() }
  }, [identity, sessionId, update])

  const last = ai?.last
  const initialConnection = ai?.initialConnection
  const budgetEpoch = ai?.budgetEpoch || 0
  useEffect(() => {
    if (!update || connected === undefined || !identity.current()) return
    if (!connected && identity.budget && !last && !budgetEpoch && connected === initialConnection) return
    const controller = new AbortController()
    const { signal } = controller
    const refresh = connected ? loadUsage(signal) : loadBudget(signal, identity.org)
    refresh.catch(() => null).then(value => {
      if (!signal.aborted) update(connected ? { usage: value } : { budget: value })
    })
    return () => controller.abort()
  }, [connected, update, identity, last, initialConnection, budgetEpoch])

  if (!ai) return null
  async function select(model) {
    if (!ai.current() || ai.pending || !connected || !ai.models?.some(row => row.id === model)) return
    update({ pending: true, saveError: null })
    try {
      const route = await setModelRoute({ choice: 'gateway', preset: 'openrouter', model })
      if (route?.choice !== 'gateway' || route.gateway?.model !== model) throw new Error()
      update({ pending: false, model, localDevice: null })
    } catch {
      update({ pending: false, saveError: 'Could not save this model. Try again.' })
    }
  }
  return { ...ai, select, line: creditLine(ai.budget, connected, ai.usage, ai.localDevice),
    lastCost: last?.sessionId === sessionId ? last?.cost : null }
}

export function ModelPicker({ ai, compact = false }) {
  const { connected, models, budget, localDevice } = ai
  if (localDevice && typeof localDevice === 'object') {
    const label = localDevice.model ? `Local model: ${localDevice.model}` : 'Local model active'
    return (
      <span style={{ fontSize: 12, color: 'var(--muted)' }} data-testid="local-model-route-label">
        {label}
      </span>
    )
  }
  const free = !connected && budget?.source === 'free_grant'
  if (!free && !connected) return null
  return (
    <>
      <select aria-label="AI model" value={free ? 'free' : ai.model}
        style={{ maxWidth: compact ? 'min(15rem, 38vw)' : '100%', minWidth: 0, font: 'inherit',
          color: 'var(--foreground)', background: 'var(--bar-chip)', border: '1px solid var(--border)',
          borderRadius: 8, minHeight: 'var(--hit)', paddingInline: 6 }}
        disabled={ai.pending || free || !models?.length} onChange={event => ai.select(event.target.value)}>
        {free ? <option value="free">DeepSeek V4.1 Flash ({budget.exhausted ? 'free credit used up' : 'free credit'})</option>
          : <>
            <option disabled value="">{!models ? 'Loading models...' : models.length ? 'Choose OpenRouter model' : 'Models unavailable'}</option>
            {models?.map(row => {
              const price = formatEstimatedUsd(row.price_per_turn_usd ?? row.cost_per_turn_usd ?? row.price_usd, { compact: true })
              return <option key={row.id} value={row.id}>
                {row.label || row.id}{price && ' · ' + price + ' per turn'}
              </option>
            })}
          </>}
      </select>
      {ai.saveError && <span role="alert">{ai.saveError}</span>}
    </>
  )
}

export default function AiPanel({ ai, onOpenLocalSettings = null }) {
  const dialog = useRef(null)
  const close = () => ai.update({ open: false })
  useEscapeOwner('ai-panel', true, close, { layer: 'sheet', scope: dialog })
  useEffect(() => {
    const element = dialog.current
    element.showModal()
    return () => element.close()
  }, [])
  return (
    <dialog ref={dialog} aria-label="AI and credit" onCancel={(event) => { event.preventDefault(); close() }}
      style={{ width: 'min(24rem, 90vw)', boxSizing: 'border-box', padding: 20, borderRadius: 16,
        background: 'var(--card, var(--leaf-canvas))', color: 'var(--foreground)', border: '1px solid var(--border)',
        font: '14px/1.5 var(--font-label)' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
        <h2 style={{ margin: 0, fontFamily: 'var(--font-sans)' }}>AI and credit</h2>
        <EscCap type="button" onClick={close} label="Close" />
      </div>
      {ai.line && <p>{ai.line.amount} {ai.line.label} {ai.usage?.period}
        {ai.usage?.remaining && ' · ' + ai.usage.remaining + ' remaining'}</p>}
      {ai.localDevice && (
        <p style={{ fontSize: 13, color: 'var(--muted)' }} data-testid="ai-panel-local-device">
          Using your local model{ai.localDevice.model ? ` (${ai.localDevice.model})` : ''}
          {ai.localDevice.label ? ` on ${ai.localDevice.label}` : ''}.
          {onOpenLocalSettings && (
            <>
              {' '}
              <button type="button" className="btn ghost" onClick={() => { close(); onOpenLocalSettings() }}>
                Manage local model
              </button>
            </>
          )}
        </p>
      )}
      <OpenRouterConnect ai={ai} />
      <div style={{ marginTop: 16 }}><ModelPicker ai={ai} /></div>
    </dialog>
  )
}
