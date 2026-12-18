import { authHeaders, config } from '../api.js'
import { formatEstimatedUsd } from '../usage.js'

const STORAGE_KEY = 'leaf_studio_openrouter_pkce_v1'
const BYOK = '/api/studio/byok/openrouter'
const MIN_TURN_MICROS = 50_000

function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

export async function startOpenRouterConnect(org) {
  const code_verifier = base64url(crypto.getRandomValues(new Uint8Array(48)))
  const state = base64url(crypto.getRandomValues(new Uint8Array(24)))
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(code_verifier))
  const callback = new URL(window.location.pathname, window.location.origin)
  callback.searchParams.set('openrouter_state', state)
  const params = new URLSearchParams({
    callback_url: callback.href,
    code_challenge: base64url(new Uint8Array(digest)),
    code_challenge_method: 'S256',
  })
  sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ state, code_verifier, org }))
  window.location.assign('https://openrouter.ai/auth?' + params)
}

// Strip the callback before startup reads. Keep the one-shot exchange private
// until Full has proved the same workspace that initiated the redirect.
export function consumeOpenRouterCallback() {
  if (typeof window === 'undefined') return null
  const url = new URL(window.location.href)
  if (!url.searchParams.has('openrouter_state')) return null
  const state = url.searchParams.get('openrouter_state')
  const code = url.searchParams.get('code')
  url.searchParams.delete('openrouter_state')
  url.searchParams.delete('code')
  window.history.replaceState(window.history.state, '', url.pathname + url.search + url.hash)
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY)
    sessionStorage.removeItem(STORAGE_KEY)
    const saved = JSON.parse(raw)
    if (state && code && saved?.state === state && typeof saved.code_verifier === 'string'
        && /^[A-Za-z0-9_-]{43,128}$/.test(saved.code_verifier)) {
      return async org => {
        if (!org || saved.org !== org) return false
        const result = await request(BYOK + '/exchange', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code, code_verifier: saved.code_verifier }),
        })
        return result?.configured === true
      }
    }
  } catch { /* A missing or unreadable verifier cannot authorize an exchange. */ }
  return async () => false
}

async function request(path, options = {}) {
  const response = await fetch(config.apiBase + path, {
    ...options, cache: 'no-store', redirect: 'error',
    headers: { ...authHeaders(), ...options.headers },
  })
  if (!response.ok) throw new Error('AI settings unavailable')
  return response.json()
}

export async function keyConfigured(signal) {
  const status = await request(BYOK, { signal })
  return typeof status?.configured === 'boolean' ? status.configured : null
}

export async function disconnectOpenRouter() {
  const status = await request(BYOK, { method: 'DELETE' })
  if (status?.configured !== false) throw new Error('Disconnect failed')
}

export async function loadBudget(signal, org) {
  // getSessionIdentity currently projects away ai_budget.
  const data = await request('/api/session/identity', { signal })
  return data.org_id === org ? data.ai_budget : null
}

export async function loadUsage(signal) {
  const data = await request(BYOK + '/usage', { signal })
  if (data?.connected !== true || data.available !== true || !Number.isFinite(data.usage_usd)) return null
  if (!(data.limit_usd === null && data.limit_remaining_usd === null)
      && !(Number.isFinite(data.limit_usd) && Number.isFinite(data.limit_remaining_usd))) return null
  return {
    amount: formatEstimatedUsd(data.usage_usd),
    remaining: formatEstimatedUsd(data.limit_remaining_usd),
    period: typeof data.period === 'string' ? data.period.trim().slice(0, 40) : '',
  }
}

export function creditLine(budget, connected, usage, localDevice = null) {
  if (localDevice && typeof localDevice === 'object') {
    const model = typeof localDevice.model === 'string' ? localDevice.model.trim() : ''
    return {
      amount: '$0.00',
      label: model ? `Local model · ${model}` : 'Local model',
      tone: 'ok',
    }
  }
  if (connected) {
    return { amount: usage?.amount ?? 'Unavailable', label: 'OpenRouter usage',
      tone: usage?.amount ? 'ok' : 'low' }
  }
  if (budget?.source !== 'free_grant') return null
  const match = /^\s*(\d{1,12})(?:\.(\d*))?\s*$/.exec(budget.remaining_usd)
  if (!match) return null
  const micros = Number(match[1]) * 1_000_000 + Number((match[2] || '').padEnd(6, '0').slice(0, 6))
  const cents = Math.floor((micros + 5000) / 10000)
  return {
    amount: '$' + Math.floor(cents / 100) + '.' + String(cents % 100).padStart(2, '0'),
    label: 'free credit',
    tone: micros === 0 ? 'out' : micros < MIN_TURN_MICROS ? 'low' : 'ok',
  }
}
