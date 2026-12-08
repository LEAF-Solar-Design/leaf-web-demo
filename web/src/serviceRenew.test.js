// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { bootstrapServiceAuth, serviceRenew } from './auth.js'
import { invalidateServiceResponse, rememberServiceResponse, serviceSession, serviceState } from './lib/serviceAuthSession.js'

// Film bug 2026-12-07: "Renew session" during a long solve signed the user out. Renew navigated
// the whole tab to the service approval page (the running solve's page was torn down and the
// user landed on a sign-in screen), and nothing stopped a 401 on the old binding, caused by the
// approval replacing the browser-wide session cookie, from invalidating the tab before it could
// adopt the new binding. Renewal now happens in place and a racing 401 is deferred, not fatal.

const OLD_SELECTOR = '11111111-1111-4111-8111-111111111111'
const NEW_SELECTOR = '22222222-2222-4222-8222-222222222222'
const identity = {
  iss: 'https://leafautomation.us.auth0.com/',
  subject: 'machine@clients',
  sub: 'machine@clients',
  org_id: 'service-org',
  tenant_id: 'tenant',
  principal_type: 'service_admin',
}

function proofFetch(principal = identity, { ok = true, binding } = {}) {
  const fetcher = vi.fn(async (_url, init) => ({
    ok,
    status: ok ? 200 : 401,
    json: async () => ({
      authenticated: true,
      binding_id: binding ?? Object.values(init.headers)[0].split(' ')[1],
      expires_at: new Date(Date.now() + 15 * 60000).toISOString(),
      identity: principal,
    }),
  }))
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

async function signIn() {
  window.history.replaceState({}, '', `/?service_session=${OLD_SELECTOR}`)
  proofFetch()
  expect(await bootstrapServiceAuth()).toBe(true)
  expect(serviceState().identity).not.toBeNull()
  return serviceState()
}

// A browser window double: records listeners so a test can deliver the popup's message.
function fakeWindow({ popup = { closed: false, close: vi.fn(function close() { this.closed = true }) } } = {}) {
  const listeners = new Set()
  return {
    popup,
    location: { origin: window.location.origin },
    open: vi.fn(() => popup),
    addEventListener: vi.fn((type, listener) => { if (type === 'message') listeners.add(listener) }),
    removeEventListener: vi.fn((type, listener) => { if (type === 'message') listeners.delete(listener) }),
    deliver(event) { for (const listener of [...listeners]) listener(event) },
    get listening() { return listeners.size },
  }
}
const renewed = (win, selector = NEW_SELECTOR, extra = {}) => win.deliver({
  origin: window.location.origin, source: win.popup, data: { type: 'leaf.service.renewed', selector }, ...extra,
})
// The 401 a solve poll gets once the approval has replaced the cookie under the old binding.
function oldBinding401(authority) {
  const response = rememberServiceResponse({ status: 401 }, authority)
  return invalidateServiceResponse(response, `LeafServiceSession ${authority.selector}`)
}

// jsdom has no settable opener; give this window one for the popup tests.
const setOpener = value => Object.defineProperty(window, 'opener', { configurable: true, get: () => value })

let originalAddress
beforeEach(() => {
  serviceSession().human()
  sessionStorage.clear()
  originalAddress = window.location.pathname + window.location.search + window.location.hash
})
afterEach(() => {
  delete window.opener
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
  serviceSession().human()
  sessionStorage.clear()
  window.history.replaceState({}, '', originalAddress)
})

it('renews in place: the tab never navigates and a racing 401 on the old binding does not sign out', async () => {
  const before = await signIn()
  const win = fakeWindow()
  const fallback = vi.fn()
  const pending = serviceRenew({ win, fallback })
  expect(win.open).toHaveBeenCalledExactlyOnceWith('/api/auth/agent/login', 'leaf-service-renew', expect.any(String))
  expect(fallback).not.toHaveBeenCalled()
  // The solve's poll races the approval: its 401 must not tear the tab down.
  expect(oldBinding401(before)).toBe(false)
  expect(serviceState().identity).toEqual(identity)
  expect(serviceState().selector).toBe(OLD_SELECTOR)
  const fetcher = proofFetch()
  renewed(win)
  expect(await pending).toBe(true)
  expect(Object.values(fetcher.mock.calls[0][1].headers)[0].split(' ')).toEqual(['LeafServiceSession', NEW_SELECTOR])
  const after = serviceState()
  expect(after.selector).toBe(NEW_SELECTOR)
  expect(after.identity).toEqual(identity)
  expect(after.expiresAt).toBeGreaterThan(before.expiresAt)
  expect(sessionStorage.getItem('leaf.service.selector')).toBe(NEW_SELECTOR)
  expect(win.popup.close).toHaveBeenCalled()
  expect(win.listening).toBe(0)
  // A straggler 401 from the old binding after adoption is stale and ignored.
  expect(oldBinding401(before)).toBe(false)
  expect(serviceState().selector).toBe(NEW_SELECTOR)
})

it('fails closed when the renewal proof is refused after the old binding was rejected', async () => {
  const before = await signIn()
  const win = fakeWindow()
  const pending = serviceRenew({ win, fallback: vi.fn() })
  oldBinding401(before)
  proofFetch(identity, { ok: false })
  renewed(win)
  expect(await pending).toBe(false)
  expect(serviceState().identity).toBeNull()
  expect(serviceState().selector).toBeNull()
})

it.each([
  ['a different principal', { ...identity, sub: 'other@clients', subject: 'other@clients' }, {}],
  ['a different tenant', { ...identity, tenant_id: 'other-tenant' }, {}],
  ['a different organization', { ...identity, org_id: 'other-org' }, {}],
  ['a proof for another binding', identity, { binding: '33333333-3333-4333-8333-333333333333' }],
])('never adopts %s; the session it replaced signs out once rejected', async (_name, principal, options) => {
  const before = await signIn()
  const win = fakeWindow()
  const pending = serviceRenew({ win, fallback: vi.fn() })
  oldBinding401(before)
  proofFetch(principal, options)
  renewed(win)
  expect(await pending).toBe(false)
  expect(serviceState().identity).toBeNull()
  expect(serviceState().selector).toBeNull()
})

it('keeps the current session when the popup is abandoned and the old binding still works', async () => {
  vi.useFakeTimers()
  const before = await signIn()
  const win = fakeWindow()
  const pending = serviceRenew({ win, fallback: vi.fn(), pollMs: 100 })
  win.popup.closed = true
  await vi.advanceTimersByTimeAsync(100)
  expect(await pending).toBe(false)
  expect(serviceState().selector).toBe(OLD_SELECTOR)
  expect(serviceState().identity).toEqual(identity)
  expect(serviceState().generation).toBe(before.generation)
  expect(win.listening).toBe(0)
})

it('signs out when the renewal times out after the old binding was rejected', async () => {
  vi.useFakeTimers()
  const before = await signIn()
  const win = fakeWindow()
  const pending = serviceRenew({ win, fallback: vi.fn(), timeoutMs: 1000, pollMs: 100 })
  oldBinding401(before)
  expect(serviceState().identity).toEqual(identity)
  await vi.advanceTimersByTimeAsync(1000)
  expect(await pending).toBe(false)
  expect(serviceState().identity).toBeNull()
  expect(win.popup.close).toHaveBeenCalled()
})

it('ignores messages from another origin, another window or of another type', async () => {
  await signIn()
  const win = fakeWindow()
  const pending = serviceRenew({ win, fallback: vi.fn() })
  const fetcher = proofFetch()
  renewed(win, NEW_SELECTOR, { origin: 'https://evil.invalid' })
  renewed(win, NEW_SELECTOR, { source: {} })
  win.deliver({ origin: window.location.origin, source: win.popup, data: { type: 'other', selector: NEW_SELECTOR } })
  await Promise.resolve()
  expect(fetcher).not.toHaveBeenCalled()
  expect(win.listening).toBe(1)
  renewed(win)
  expect(await pending).toBe(true)
})

it('an explicit sign-out during a renewal is never deferred', async () => {
  await signIn()
  const win = fakeWindow()
  const pending = serviceRenew({ win, fallback: vi.fn() })
  serviceSession().logout()
  expect(serviceState().identity).toBeNull()
  proofFetch()
  renewed(win)
  expect(await pending).toBe(false)
  expect(serviceState().selector).toBeNull()
})

it('falls back to the full-page reauth when the popup is blocked', async () => {
  const before = await signIn()
  const win = fakeWindow({ popup: null })
  const fallback = vi.fn()
  expect(await serviceRenew({ win, fallback })).toBe(false)
  expect(fallback).toHaveBeenCalledOnce()
  // The abandoned ticket must not leave later 401s deferred.
  expect(oldBinding401(before)).toBe(true)
})

it('does nothing in human mode or before identity is verified', async () => {
  const win = fakeWindow()
  expect(await serviceRenew({ win, fallback: vi.fn() })).toBe(false)
  serviceSession().select(OLD_SELECTOR)
  expect(await serviceRenew({ win, fallback: vi.fn() })).toBe(false)
  expect(win.open).not.toHaveBeenCalled()
})

it('a renewal popup relays the approved selector to its opener and never boots Studio', async () => {
  const postMessage = vi.fn()
  const close = vi.spyOn(window, 'close').mockImplementation(() => {})
  const opener = { location: { origin: window.location.origin }, postMessage }
  setOpener(opener)
  const name = window.name
  window.name = 'leaf-service-renew'
  const fetcher = proofFetch()
  try {
    window.history.replaceState({}, '', `/?service_session=${NEW_SELECTOR}`)
    let settled = false
    bootstrapServiceAuth().then(() => { settled = true })
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(postMessage).toHaveBeenCalledExactlyOnceWith(
      { type: 'leaf.service.renewed', selector: NEW_SELECTOR }, window.location.origin)
    expect(close).toHaveBeenCalledOnce()
    expect(settled).toBe(false)
    expect(fetcher).not.toHaveBeenCalled()
    expect(sessionStorage.getItem('leaf.service.selector')).toBeNull()
  } finally {
    window.name = name
  }
})

it('a window with the popup name but a foreign opener boots normally', async () => {
  setOpener({ get location() { throw new Error('cross-origin') }, postMessage: vi.fn() })
  const name = window.name
  window.name = 'leaf-service-renew'
  try {
    window.history.replaceState({}, '', `/?service_session=${OLD_SELECTOR}`)
    proofFetch()
    expect(await bootstrapServiceAuth()).toBe(true)
    expect(serviceState().selector).toBe(OLD_SELECTOR)
  } finally {
    window.name = name
  }
})
