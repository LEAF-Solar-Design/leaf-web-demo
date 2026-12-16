// Auth0 platform-session sign-in (Concern 1 — the 401 fix).
//
// The SPA client, the API audience, and the backend RS256 verify path are ALL
// already provisioned and live-proven (contract/AUTH.md, server/auth.py,
// docs/auth0-live-login-receipt.json + docs/auth0-live-server-receipt.json).
// This is the one missing leg: a frontend that obtains a token and stores it as
// localStorage['leaf.jwt'] -- which api.js authHeaders() already sends on every
// request. So enabling live sign-in is purely: bake the three VITE_AUTH0_* vars
// into the build AND allow-list the deploy origin (Auth0 callback + backend CORS).
//
// Inert by design when the vars are absent: authConfigured is false, no button
// renders, the SDK is never imported -- the build/deploy behave exactly as today
// (the calm demo gate). Proven end-to-end against the already-allowed
// http://localhost:8080 callback.

import { track, flushNow } from './telemetry.js'
import { clearComposerDrafts } from './lib/composerDraft.js'
import { clearRecentProjects } from './lib/recentProjects.js'
import { clearAccountIdentity, readAccountIdentity, setAccountEmail, setAccountWorkspace } from './auth/accountIdentity.js'
import { createSignOutBroadcast } from './auth/signOutBroadcast.js'
import { clearInvestorWorkspace, INVESTOR_ORG_KEY, isInvestorSession } from './investorDemo.js'
import { serviceSession, serviceState, serviceScope, serviceHeaders, authorityStorage } from './lib/serviceAuthSession.js'
import { isHostAuthMode, hostAuthState, hostReauth, hostSignOut, hostScope, readAuthClaims, subscribeHostAuth } from './lib/hostAuthSession.js'
import {
  stageCheckoutAuthReturn,
  clearCheckoutAuthReturn,
  completeCheckoutAuthReturn,
} from './checkoutIdentity.js'

const DOMAIN = import.meta.env.VITE_AUTH0_DOMAIN || ''
const CLIENT_ID = import.meta.env.VITE_AUTH0_CLIENT_ID || ''
const AUDIENCE = import.meta.env.VITE_AUTH0_AUDIENCE || ''
const API_BASE = import.meta.env?.VITE_API_BASE ?? ''
const JWT_KEY = 'leaf.jwt'
const INFLIGHT_AUTHOR_KEY = 'leaf.inflightAuthor.v1'
const AUTH_SEEN_KEY = 'leaf.auth.completed_before'
const SERVICE_REAUTH_RETURN_KEY = 'leaf.service.reauth_return'
const SERVICE_RENEW_WINDOW = 'leaf-service-renew'
const SERVICE_RENEW_MESSAGE = 'leaf.service.renewed'
// The approval challenge lives 120 s; give the operator that plus slack, then fail closed.
const SERVICE_RENEW_TIMEOUT_MS = 180000

// P2 wave C-2: both outcomes of the redirect callback. The failure branch was
// invisible before (silently swallowed into the signed-out gate); this makes
// it a countable activation-funnel loss. first_time is a browser-local guess
// (this browser has never completed sign-in), honest to its label.
// Delivery (review #428 round-1 blocker 1): the page reloads right after and
// the pagehide beacon carries no auth header, so this flushes IMMEDIATELY via
// keepalive fetch (success: the just-stored bearer rides along) and the event
// is pre-auth allowlisted at the ingest door (failure has no bearer at all).
// Once per page load: a dev StrictMode double-invoke must not double-count
// (the second SDK callback fails on the consumed code).
let authCompletedEmitted = false
function trackAuthCompleted(ok) {
  if (authCompletedEmitted) return
  authCompletedEmitted = true
  let firstTime = true
  try { firstTime = !localStorage.getItem(AUTH_SEEN_KEY) } catch { /* unknown stays true-ish; acceptable */ }
  track('auth.completed', { ok, first_time: firstTime })
  flushNow()
  if (ok) {
    try { localStorage.setItem(AUTH_SEEN_KEY, '1') } catch { /* storage unavailable */ }
  }
}

// Explicit service mode also keeps auth failures on the signed-out gate; it
// must never trigger the unconfigured-human demo fallback.
const humanAuthConfigured = !!(DOMAIN && CLIENT_ID && AUDIENCE)
// True only after a loopback page confirmed start-local's one-time sign-in route.
let localLoginAvailable = false
export let authConfigured = humanAuthConfigured || serviceState().mode || isHostAuthMode()

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]', '::1'])

// Loopback hosts only: production hosts never send this probe. Errors are swallowed.
export async function probeLocalLogin(win = window) {
  try {
    if (!win || !LOOPBACK_HOSTS.has(win.location.hostname)) return false
    const response = await win.fetch(`${API_BASE}/api/local/login`, { cache: 'no-store' })
    if (response.status !== 200) return false
    const body = await response.json()
    if (body?.enabled !== true) return false
    localLoginAvailable = true
    authConfigured = true
    return true
  } catch {
    return false
  }
}

// Token-arrival seam. The `storage` event only fires in OTHER tabs, so a
// same-tab write (the post-callback code exchange below) is invisible to every
// listener that already mounted. Publishing it explicitly lets the session
// controller recover from a 401 that landed in the pre-token window instead of
// stranding the page in `required` until a manual reload (2026-08-17 defect #6).
// Edge-triggered: one notification per stored token, no polling, no timer.
const tokenStoredListeners = new Set()
const beforeLogoutListeners = new Set()

let lastObservedJwt = null
let rememberedHumanPrincipal = null
let lastSignInAt = 0

function readHumanPrincipal(storage) {
  if (storage === undefined && (isHostAuthMode() || serviceState().mode)) return null
  const claims = readAuthClaims(storage)
  if (!claims) return null
  const sub = claims.sub.trim()
  if (!sub) return null
  const iss = typeof claims.iss === 'string' ? claims.iss.trim() : ''
  return iss ? JSON.stringify([iss, sub]) : sub
}

function observeHumanToken({ storage, recordSignIn = false } = {}) {
  if (storage === undefined && (isHostAuthMode() || serviceState().mode)) return null
  let token = null
  try {
    const target = storage === undefined ? globalThis.localStorage : storage
    token = target?.getItem(JWT_KEY) || null
  } catch {
    return null
  }
  if (!token) {
    lastObservedJwt = null
    return null
  }
  const changed = token !== lastObservedJwt
  lastObservedJwt = token
  if (changed || recordSignIn) {
    rememberedHumanPrincipal = readHumanPrincipal(storage)
    lastSignInAt = Date.now()
  }
  return token
}

function currentAuthScope() {
  if (isHostAuthMode()) return 'host'
  if (serviceState().mode) return 'service'
  return 'human'
}

function currentPrincipal(scope) {
  if (scope === 'host') return hostScope()
  if (scope === 'service') return serviceScope()
  return readHumanPrincipal() || rememberedHumanPrincipal
}

if (serviceState().mode && serviceState().identity) {
  lastSignInAt = Date.now()
} else {
  observeHumanToken({ recordSignIn: true })
}

serviceSession().subscribe(() => {
  const state = serviceState()
  authConfigured = humanAuthConfigured || state.mode || isHostAuthMode() || localLoginAvailable
  if (state.mode && state.identity) {
    lastSignInAt = Date.now()
  }
  for (const listener of tokenStoredListeners) {
    try { listener(state.identity ? `service:${state.selector}:${state.generation}` : null) } catch { /* observer */ }
  }
  if (typeof window !== 'undefined') window.dispatchEvent(new window.Event('leaf:active-scope'))
})

subscribeHostAuth(() => {
  authConfigured = humanAuthConfigured || serviceState().mode || isHostAuthMode() || localLoginAvailable
  for (const listener of tokenStoredListeners) {
    try { listener(hostAuthState().signedIn ? `host:${hostAuthState().generation}` : null) } catch { /* observer */ }
  }
  if (typeof window !== 'undefined') window.dispatchEvent(new window.Event('leaf:active-scope'))
})

// The same-origin opener of this window when it is a Renew session popup, else null.
function renewalOpener(win) {
  try {
    if (win.name !== SERVICE_RENEW_WINDOW || !win.opener || win.opener === win) return null
    return win.opener.location.origin === win.location.origin ? win.opener : null
  } catch { return null }
}

export async function bootstrapServiceAuth() {
  if (typeof window === 'undefined') return false
  const url = new URL(window.location.href)
  // A Renew session popup lands here after approval. It only relays the new public selector to
  // the tab that asked (which proves and adopts it itself) and closes; it never boots Studio, so
  // it cannot touch the tab's storage, jobs or checkout.
  const opener = url.searchParams.has('service_session') ? renewalOpener(window) : null
  if (opener) {
    opener.postMessage({ type: SERVICE_RENEW_MESSAGE, selector: url.searchParams.get('service_session') }, window.location.origin)
    window.close()
    return new Promise(() => {})
  }
  if (isAuthRedirectCallback(url.search)) { serviceSession().human(); return false }
  if (url.searchParams.has('service_session')) {
    serviceSession().select(url.searchParams.get('service_session'))
    url.searchParams.delete('service_session')
    window.history.replaceState({}, document.title, `${url.pathname}${url.search}${url.hash}`)
  }
  if (!serviceState().mode) return false
  // A retained demo query must not turn failed service proof into demo authority.
  if (url.searchParams.has('demo')) {
    url.searchParams.delete('demo')
    window.history.replaceState({}, document.title, `${url.pathname}${url.search}${url.hash}`)
  }
  const result = await serviceSession().probe({ apiBase: API_BASE, origin: window.location.origin })
  if (!result) return result
  let record = null
  try {
    const raw = sessionStorage.getItem(SERVICE_REAUTH_RETURN_KEY)
    sessionStorage.removeItem(SERVICE_REAUTH_RETURN_KEY)
    record = JSON.parse(raw)
  } catch { /* missing, malformed, or unavailable storage */ }
  const age = typeof record?.created_at_ms === 'number' ? Date.now() - record.created_at_ms : NaN
  if (record?.v === 1 && Number.isFinite(age) && age >= 0 && age <= 15 * 60 * 1000 &&
      typeof record.scope === 'string' && record.scope === serviceScope()) {
    completeCheckoutAuthReturn()
    window.history.replaceState({}, document.title, safeLocalReturnTo(record.return_to, '/'))
  } else {
    clearCheckoutAuthReturn()
  }
  return result
}

export function serviceReauth({ isCurrent = () => true } = {}) {
  if (!serviceState().mode || !isCurrent()) return false
  try {
    sessionStorage.setItem(SERVICE_REAUTH_RETURN_KEY, JSON.stringify({
      v: 1,
      created_at_ms: Date.now(),
      return_to: `${window.location.pathname}${window.location.search}${window.location.hash}`,
      scope: serviceScope(),
    }))
  } catch { /* storage unavailable; protected login can still proceed */ }
  stageCheckoutAuthReturn()
  window.location.assign('/api/auth/agent/login')
  return true
}

// Renew session, in place. The approval page opens in a popup, so this tab, its route and any
// running solve keep going on the current binding. The popup relays the approved selector back
// (bootstrapServiceAuth above) and the session adopts it only after the server proves the same
// principal. A blocked popup falls back to the full-page serviceReauth. Resolves true when the
// tab is renewed; a refused, abandoned or timed-out renewal resolves false and signs out only if
// the current binding was rejected meanwhile (fail closed).
export function serviceRenew({
  win = window, session = serviceSession(), fallback = serviceReauth,
  timeoutMs = SERVICE_RENEW_TIMEOUT_MS, pollMs = 500,
} = {}) {
  if (!serviceState().mode) return Promise.resolve(false)
  const ticket = session.beginRenewal()
  if (!ticket) return Promise.resolve(false)
  let popup = null
  try { popup = win.open('/api/auth/agent/login', SERVICE_RENEW_WINDOW, 'popup,width=560,height=640') } catch { popup = null }
  if (!popup) {
    session.endRenewal(ticket)
    fallback()
    return Promise.resolve(false)
  }
  return new Promise(resolve => {
    let settled = false
    const finish = (selector) => {
      if (settled) return
      settled = true
      win.removeEventListener('message', onMessage)
      clearInterval(watch)
      clearTimeout(deadline)
      try { if (!popup.closed) popup.close() } catch { /* already gone */ }
      if (selector === undefined) { resolve(session.endRenewal(ticket)); return }
      session.renew(ticket, selector, { apiBase: API_BASE, origin: win.location.origin })
        .then(resolve, () => resolve(session.endRenewal(ticket)))
    }
    const onMessage = (event) => {
      if (event.origin !== win.location.origin || event.source !== popup) return
      if (event.data?.type !== SERVICE_RENEW_MESSAGE) return
      finish(typeof event.data.selector === 'string' ? event.data.selector : null)
    }
    win.addEventListener('message', onMessage)
    const watch = setInterval(() => {
      let closed = true
      try { closed = popup.closed } catch { /* unreadable reads as closed */ }
      if (closed) finish(undefined)
    }, pollMs)
    const deadline = setTimeout(() => finish(undefined), timeoutMs)
  })
}

export function subscribeBeforeLogout(listener) {
  beforeLogoutListeners.add(listener)
  ensureSignOutSubscription()
  return () => {
    beforeLogoutListeners.delete(listener)
    teardownSignOutSubscriptionIfIdle()
  }
}

export function subscribeTokenStored(listener) {
  tokenStoredListeners.add(listener)
  return () => tokenStoredListeners.delete(listener)
}

export function storeToken(token, win = window) {
  if (isHostAuthMode()) return false
  try { win.localStorage.setItem(JWT_KEY, token) } catch { return false }
  serviceSession().human()
  observeHumanToken({ storage: win.localStorage, recordSignIn: true })
  for (const listener of tokenStoredListeners) {
    try { listener(token) } catch { /* observers cannot change the auth result */ }
  }
  return true
}

let _audienceP = null
function resolveAudience() {
  if (!_audienceP) {
    _audienceP = (async () => {
      const controller = new AbortController()
      let timer
      const deadline = new Promise((resolve) => {
        timer = setTimeout(() => {
          resolve(AUDIENCE)
          controller.abort()
        }, 1000)
      })
      try {
        const runtime = (async () => {
          const response = await fetch(`${API_BASE}/api/site/auth-config`, { signal: controller.signal })
          if (!response.ok) return AUDIENCE
          const body = await response.json()
          return typeof body?.audience === 'string' && body.audience.startsWith('https://')
            ? body.audience : AUDIENCE
        })()
        // The deadline covers both the HTTP response and its body parse. Only
        // the race's result is memoized; a late response cannot change it.
        return await Promise.race([runtime, deadline])
      } catch {
        return AUDIENCE
      } finally {
        clearTimeout(timer)
      }
    })()
  }
  return _audienceP
}

let _clientP = null
async function client() {
  if (!humanAuthConfigured) return null
  if (!_clientP) {
    // Dynamic import so a build without the vars never pulls the SDK.
    _clientP = Promise.all([import('@auth0/auth0-spa-js'), resolveAudience()]).then(([{ createAuth0Client }, audience]) =>
      createAuth0Client({
        domain: DOMAIN,
        clientId: CLIENT_ID,
        authorizationParams: { audience, redirect_uri: window.location.origin },
        cacheLocation: 'localstorage',
      })).catch((error) => { _clientP = null; throw error })
  }
  return _clientP
}

export function preloadAuthClient() {
  void client().catch(() => {})
}

export async function loginWithPopupFromClick() {
  if (isHostAuthMode()) { hostReauth(); return { ok: true } }
  if (!humanAuthConfigured) return { ok: false, reason: 'unconfigured' }
  serviceSession().human()
  let popup
  try {
    // Open before the first await so the browser retains the click gesture.
    popup = window.open('', 'leaf-auth', 'popup,width=480,height=680')
    if (!popup) return { ok: false, reason: 'blocked' }
    const c = await client()
    const audience = await resolveAudience()
    await c.loginWithPopup({
      authorizationParams: { audience, redirect_uri: window.location.origin },
    }, { popup, timeoutInSeconds: 120 })
    const token = await c.getTokenSilently({ authorizationParams: { audience } })
    if (!token || !storeToken(token)) throw new Error('Token storage failed')
    return { ok: true }
  } catch (error) {
    try { if (popup && !popup.closed) popup.close() } catch { /* best-effort cleanup */ }
    return { ok: false, reason: error?.error === 'cancelled' || error?.error === 'popup_closed' ? 'cancelled' : 'failed' }
  }
}

// The public landing page has no active drawing to restore. Embedded hosts,
// service sessions and local builds keep their normal workspace entry.
export function canStartLandingLogin() {
  return humanAuthConfigured && !isHostAuthMode() && !serviceState().mode && !isSignedIn()
}

// Kick the Authorization-Code + PKCE redirect to Auth0 Universal Login.
export async function login() {
  // Keep the no-argument declaration used by the checkout wiring checker.
  const { isCurrent = () => true, landingIntent } = arguments[0] || {}
  if (!isCurrent()) return
  if (isHostAuthMode()) { hostReauth(); return }
  serviceSession().human()
  if (!humanAuthConfigured) {
    const { promptLocalLogin } = await import('./localLogin.js')
    if (isCurrent() && await promptLocalLogin() && isCurrent()) window.location.reload()
    return
  }
  const c = await client()
  if (c && isCurrent()) {
    const fromLanding = landingIntent === 'signup' || landingIntent === 'login'
    const returnTo = fromLanding ? '/app' : `${window.location.pathname}${window.location.search}${window.location.hash}`
    stageCheckoutAuthReturn()
    try {
      const authorizationParams = { audience: await resolveAudience() }
      if (landingIntent === 'signup') {
        authorizationParams.screen_hint = 'signup'
        if (window.location.origin === 'https://studio.leafautomation.ai') {
          authorizationParams.signup_source = 'studio'
        }
      }
      await c.loginWithRedirect({ authorizationParams, appState: { returnTo }, openUrl: (url) => {
        if (isCurrent()) window.location.assign(url)
      } })
    } catch (error) {
      if (!isCurrent()) return
      clearCheckoutAuthReturn()
      throw error
    }
  }
}

export function isAuthRedirectCallback(search = window.location.search) {
  try {
    const query = new URLSearchParams(search)
    return query.has('state') && (query.has('code') || query.has('error'))
  } catch {
    return false
  }
}

export function safeLocalReturnTo(value, fallback = '/') {
  if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')) return fallback
  try {
    const resolved = new URL(value, window.location.origin)
    return resolved.origin === window.location.origin
      ? `${resolved.pathname}${resolved.search}${resolved.hash}`
      : fallback
  } catch {
    return fallback
  }
}

// Call once on mount. If we returned from Auth0 (?code=&state=), finish the code
// exchange, stash the api-audience access token as leaf.jwt, strip the query,
// and return true so the caller can reload into an authenticated session.
export async function handleRedirectCallback() {
  const { isCurrent = () => true } = arguments[0] || {}
  if (isHostAuthMode() || !humanAuthConfigured || !isCurrent()) return false
  const q = window.location.search
  if (!isAuthRedirectCallback(q)) return false
  serviceSession().human()
  let returnTo = window.location.pathname
  const clean = () => window.history.replaceState({}, document.title, safeLocalReturnTo(returnTo, '/'))
  try {
    const c = await client()
    if (!c || !isCurrent() || isHostAuthMode()) return false
    const result = await c.handleRedirectCallback()
    if (!isCurrent() || isHostAuthMode()) return false
    returnTo = result?.appState?.returnTo || returnTo
    const audience = await resolveAudience()
    if (!isCurrent() || isHostAuthMode()) return false
    const token = await c.getTokenSilently({ authorizationParams: { audience } })
    if (!isCurrent() || isHostAuthMode()) return false
    if (token) storeToken(token)
    if (token) completeCheckoutAuthReturn()
    clean()
    trackAuthCompleted(!!token)
    if (token) {
      try {
        const user = await c.getUser()
        if (isCurrent() && !isHostAuthMode()) setAccountEmail(user?.email)
      } catch { /* account display must not prevent authentication */ }
    }
    return !isHostAuthMode() && !!token
  } catch (error) {
    if (!isCurrent() || isHostAuthMode()) return false
    // Auth0's authentication error type carries the transaction appState. Restore
    // its exact local target and permit one clean reload so a checkout fallback
    // is not stranded when the user cancels Universal Login.
    const recoverableAuthError =
      typeof error?.state === 'string' && !!error.state &&
      error?.appState && typeof error.appState === 'object'
    if (recoverableAuthError) returnTo = error.appState.returnTo || returnTo
    const reloadForCheckout = recoverableAuthError && completeCheckoutAuthReturn()
    clean()
    trackAuthCompleted(false)
    if (reloadForCheckout) return true
    throw error
  }
}

export function isSignedIn() {
  if (isHostAuthMode()) return hostAuthState().signedIn
  const service = serviceState()
  if (service.mode) return !!service.identity
  return !!observeHumanToken()
}

const signOutBroadcast = createSignOutBroadcast()
const signOutListeners = new Set()
let unsubscribeSignOutBroadcast = null
let tokenStorageBound = false

function onTokenStorage(event) {
  if (!event || event.key !== JWT_KEY) return
  if (event.newValue) {
    observeHumanToken({ recordSignIn: true })
  } else {
    lastObservedJwt = null
  }
}

function handleRemoteSignOut(detail) {
  const scope = currentAuthScope()
  // Host tabs are driven by the WebView host; never cross scopes.
  if (scope === 'host' || detail?.scope !== scope) return
  // Refresh the sign-in clock first: a token written after the message was sent
  // (for example a sign-in queued behind it in a frozen tab) makes it stale.
  if (scope === 'human') observeHumanToken()
  if (typeof detail?.at !== 'number' || !Number.isFinite(detail.at) || detail.at < lastSignInAt) return
  const ownPrincipal = currentPrincipal(scope)
  const senderPrincipal = typeof detail?.principal === 'string' && detail.principal.trim() ? detail.principal.trim() : null
  if (ownPrincipal && senderPrincipal && ownPrincipal !== senderPrincipal) return
  clearCheckoutAuthReturn()
  if (scope === 'service') {
    // Service storage is this tab's own principal partition, not shared: clear it
    // like local sign-out does. Capture it before logout nulls the partition prefix.
    const serviceStorage = authorityStorage()
    serviceSession().logout()
    try { serviceStorage?.removeItem(INFLIGHT_AUTHOR_KEY) } catch { /* storage unavailable */ }
    clearComposerDrafts(serviceStorage)
    clearRecentProjects(serviceStorage)
  } else {
    lastObservedJwt = null
    rememberedHumanPrincipal = null
  }
  // The sender already cleared shared (human) storage before publishing; cancel
  // live draft timers and tear down in-memory state.
  clearComposerDrafts(null)
  const pendingLogout = []
  for (const listener of [...beforeLogoutListeners]) {
    try {
      const result = listener()
      if (result && typeof result.then === 'function') pendingLogout.push(result)
    } catch { /* an observer cannot prevent sign-out */ }
  }
  for (const listener of [...signOutListeners]) {
    try { listener(detail) } catch { /* observer */ }
  }
  readAccountIdentity()
  setAccountWorkspace(null)
  if (typeof window !== 'undefined') {
    try { window.dispatchEvent(new window.Event('leaf:active-scope')) } catch { /* observer */ }
  }
  if (pendingLogout.length) {
    let timer
    Promise.race([
      Promise.allSettled(pendingLogout),
      new Promise(resolve => { timer = setTimeout(resolve, 1500) }),
    ]).finally(() => { clearTimeout(timer) })
  }
}

function ensureSignOutSubscription() {
  observeHumanToken()
  if (!unsubscribeSignOutBroadcast && (beforeLogoutListeners.size > 0 || signOutListeners.size > 0)) {
    unsubscribeSignOutBroadcast = signOutBroadcast.subscribe(handleRemoteSignOut)
  }
  if (!tokenStorageBound && (beforeLogoutListeners.size > 0 || signOutListeners.size > 0) && typeof window !== 'undefined') {
    try {
      window.addEventListener('storage', onTokenStorage)
      tokenStorageBound = true
    } catch { /* storage listener unavailable */ }
  }
}

function teardownSignOutSubscriptionIfIdle() {
  if (unsubscribeSignOutBroadcast && beforeLogoutListeners.size === 0 && signOutListeners.size === 0) {
    unsubscribeSignOutBroadcast()
    unsubscribeSignOutBroadcast = null
  }
  if (tokenStorageBound && beforeLogoutListeners.size === 0 && signOutListeners.size === 0 && typeof window !== 'undefined') {
    try { window.removeEventListener('storage', onTokenStorage) } catch { /* best-effort */ }
    tokenStorageBound = false
  }
}

export function subscribeSignOut(listener) {
  signOutListeners.add(listener)
  ensureSignOutSubscription()
  return () => {
    signOutListeners.delete(listener)
    teardownSignOutSubscriptionIfIdle()
  }
}

// Clear the local token and (best-effort) end the Auth0 session, returning to
// the app origin -- which comes back up in the calm signed-out gate.
export async function logout(hint) {
  if (isHostAuthMode()) {
    for (const listener of beforeLogoutListeners) { try { await listener() } catch { /* observer */ } }
    clearAccountIdentity()
    clearRecentProjects()
    hostSignOut()
    return
  }
  clearCheckoutAuthReturn()
  const service = serviceState()
  const scope = service.mode ? 'service' : 'human'
  const principal = currentPrincipal(scope)
  let investor = !service.mode && (hint?.investor === true || isInvestorSession())
  if (!service.mode && !investor) {
    try { investor = !localStorage.getItem(JWT_KEY) && !!localStorage.getItem(INVESTOR_ORG_KEY) } catch { /* storage unavailable */ }
  }
  const jointHeaders = service.mode ? serviceHeaders(API_BASE) : null
  const serviceStorage = service.mode ? authorityStorage() : null
  const pendingLogout = []
  for (const listener of beforeLogoutListeners) {
    try {
      const result = listener()
      if (result && typeof result.then === 'function') pendingLogout.push(result)
    } catch { /* an observer cannot prevent sign-out */ }
  }
  if (pendingLogout.length) {
    let timer
    try {
      await Promise.race([
        Promise.allSettled(pendingLogout),
        new Promise(resolve => { timer = setTimeout(resolve, 1500) }),
      ])
    } finally { clearTimeout(timer) }
  }
  if (service.mode) {
    readAccountIdentity()
    setAccountWorkspace(null)
    serviceSession().logout()
    try { serviceStorage?.removeItem(INFLIGHT_AUTHOR_KEY) } catch { /* storage unavailable */ }
    clearComposerDrafts(serviceStorage)
    clearRecentProjects(serviceStorage)
    if (jointHeaders?.Authorization) {
      try {
        await fetch(`${API_BASE}/api/auth/agent/logout`, { method: 'POST', credentials: 'same-origin', headers: jointHeaders })
      } catch { /* local authority is already gone */ }
    }
    signOutBroadcast.publish({ scope: 'service', principal })
    window.location.reload()
    return
  }
  try {
    clearAccountIdentity()
    localStorage.removeItem(JWT_KEY)
    localStorage.removeItem(INFLIGHT_AUTHOR_KEY)
    if (investor) clearInvestorWorkspace(localStorage)
  } catch { /* ignore */ }
  clearComposerDrafts()
  clearRecentProjects()
  lastObservedJwt = null
  rememberedHumanPrincipal = null
  signOutBroadcast.publish({ scope: 'human', principal })
  if (investor) {
    window.location.reload()
    return
  }
  const c = await client()
  if (c) {
    try { await c.logout({ logoutParams: { returnTo: window.location.origin } }); return } catch { /* fall through */ }
  }
  window.location.reload()
}
