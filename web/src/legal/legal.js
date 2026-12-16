import { authHeaders, noteUnauthorized } from '../api.js'

const production = ['platform.leafdesign.ai', 'studio.leafautomation.ai'].includes(globalThis.location?.hostname)
const site = production ? 'https://www.leafautomation.ai' : 'https://staging.leafautomation.ai'
export const TERMS_URL = site + '/studio/terms'
export const PRIVACY_URL = site + '/studio/privacy'
export const AI_DISCLOSURE_TEXT =
  'Responses and tools are AI-generated. Review every output before using it on real drawings.'

async function legalRequest(path, signal, body) {
  const headers = authHeaders()
  const response = await fetch(path, {
    method: body ? 'POST' : 'GET',
    headers: body ? { ...headers, 'Content-Type': 'application/json' } : headers,
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store', redirect: 'error', signal,
  })
  if (signal.aborted) throw signal.reason
  if (!response.ok) {
    noteUnauthorized(response, path, headers.Authorization)
    throw Object.assign(new Error('Legal request failed'), { status: response.status })
  }
  return response.json()
}

export async function getLegalStatus(signal) {
  const data = await legalRequest('/api/studio/legal/status', signal)
  const status = data?.terms ?? data
  if (typeof status?.needs_acceptance !== 'boolean'
    || (status.unavailable !== undefined && typeof status.unavailable !== 'boolean')) {
    throw new Error('Invalid Terms status')
  }
  for (const key of ['current_terms_version', 'current_privacy_version', 'accepted_terms_version', 'accepted_privacy_version', 'accepted_at']) {
    const value = status[key]
    if (value != null && (typeof value !== 'string' || !value.trim())) throw new Error('Invalid Terms status')
  }
  return status
}

export function acceptTerms(status, signal) {
  return legalRequest('/api/studio/legal/accept', signal, {
    context: 'signup',
    terms_accepted: true,
    terms_version: status.current_terms_version || '2026-12-launch',
    privacy_version: status.current_privacy_version || '2026-12-launch',
  })
}
