import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { getByokSettings, getClaudeGrant, getModelRoute, setModelRoute } from '../api.js'

const providers = { claude: 'Claude', openai: 'OpenAI', local_mini: 'Qwen on Mac mini', custom: 'Custom provider' }

export function isProviderLimit(code) {
  return ['llm_rate_limited', 'llm_quota_exhausted', 'billing_error'].includes(String(code).toLowerCase())
}

export function providerFailure(error) {
  const body = error?.body
  const detail = body?.error || body
  const code = [detail?.provider_limit, detail?.error_code, body?.reason_code, error?.errorCode].find(isProviderLimit)
  if (!code) return null
  return {
    error_code: code,
    reset_at: detail?.reset_at ?? body?.reset_at,
    retry_after_s: detail?.retry_after_s ?? body?.retry_after_s,
    without_services: detail?.without_services,
  }
}

export function limitMessage(provider, limit, observed) {
  const seconds = limit?.retry_after_s
  const reset = typeof limit?.reset_at === 'string' ? Date.parse(limit.reset_at)
    : Number.isFinite(seconds) && seconds >= 0 ? observed + seconds * 1000 : NaN
  const date = new Date(reset)
  const title = provider + ' usage limit reached for this workspace.'
  if (limit?.error_code === 'billing_error') return title + ' Check your provider credits before retrying.'
  if (!Number.isFinite(date.getTime())) return title + ' Try again later.'
  const day = date.toLocaleDateString('en-US', { weekday: 'long' })
  const time = date.toLocaleTimeString('en-US', {
    hour: 'numeric', minute: '2-digit', hour12: true, timeZoneName: 'short',
  })
  return title + ' It resets ' + day + ' at ' + time + '. Try again after the reset.'
}

// The harness gates available on isStagingDeployment and the tenant's key.
// OpenAI handles chat only. Author requests on that route still use Claude.
function providerFor(choice, chat) {
  return !chat && choice === 'openai' ? 'claude' : choice
}

export function alternative(route, linked, chat = false, byok) {
  if (!Array.isArray(route?.options)) return null
  const current = providerFor(route.choice, chat)
  if (!Object.hasOwn(providers, current)) return null
  return route.options.find(option => option?.available === true && option.id !== current && (
    (option.id === 'local_mini' && current !== 'custom' && option.health === 'up')
    || (option.id === 'openai' && chat && byok === false)
    || (option.id === 'claude' && linked === true)
  ))?.id || null
}

async function readRoute(chat) {
  const route = await getModelRoute()
  const provider = providerFor(route.choice, chat)
  const checkByok = chat && provider !== 'openai' && route.options?.some(o => o?.id === 'openai' && o.available === true)
  const [grant, settings] = await Promise.all([
    provider !== 'claude' && getClaudeGrant().catch(() => null),
    checkByok && getByokSettings().catch(() => null),
  ])
  return { choice: route.choice, provider, next: alternative(route, grant?.linked, chat, settings?.configured) }
}

export default function ProviderLimit({ limit, onRetry, disabled, chat = false }) {
  const [route, setRoute] = useState(null)
  const [pending, setPending] = useState(false)
  const [note, setNote] = useState('')
  const [observed] = useState(Date.now)
  const action = useRef(null)
  useLayoutEffect(() => {
    action.current = disabled ? null : onRetry
    return () => { action.current = null }
  }, [disabled, onRetry])
  const live = useRef(false)
  useEffect(() => {
    live.current = true
    let cancelled = false
    readRoute(chat).then(value => { if (!cancelled) setRoute(value) }, () => {})
    return () => { cancelled = true; live.current = false }
  }, [chat])
  const next = route?.next
  async function retry() {
    if (pending || disabled || !next) return
    setPending(true)
    try {
      const current = await readRoute(chat)
      if (!live.current || !action.current) return
      if (current.choice !== route.choice || current.next !== next) {
        setRoute(current)
        setNote('The workspace model changed. Check the selection before retrying.')
        return
      }
      const result = await setModelRoute(next)
      if (!live.current) return
      if (result?.choice !== next) throw new Error()
      setRoute({ ...route, next: null })
      setNote('Workspace model changed to ' + providers[next] + '.')
      await action.current?.()
    } catch {
      setNote('Check the workspace model and try again.')
    } finally {
      if (live.current) setPending(false)
    }
  }
  return <span role="status">
    {limitMessage(providers[route?.provider] || 'Model', limit, limit?.observed ?? observed)}
    {limit?.error_code === 'billing_error' && route?.provider === 'claude' &&
      <a href="https://platform.claude.com/settings/billing" target="_blank" rel="noreferrer"> Add credit in Claude Console</a>}
    {limit?.without_services && ' This build ran without connected services.'}
    {next && onRetry && <>
      {' '}{route.choice === 'custom'
        ? 'This removes the custom workspace configuration and changes future requests too.'
        : 'This changes the workspace model for future requests too.'}{' '}
      <button type="button" className="chip-act" disabled={pending || disabled} onClick={retry}>
        {chat ? 'Resend with ' : 'Run this build with '}{providers[next]}
      </button>
    </>}
    {note && ' ' + note}
  </span>
}
