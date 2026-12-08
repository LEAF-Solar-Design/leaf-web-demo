// @vitest-environment node
// The other half of the 2026-08-17 post-callback token race: WHERE the callback
// lands. auth.js sends `redirect_uri: window.location.origin` and the deployed
// acceptance collector asserts that exactly
// (deployed_auth0_spa_origin_acceptance.mjs: `redirect_uri === TARGET_ORIGIN`),
// so Auth0 returns to `/` -- never to `/try`. The old gate armed only for `/try`
// and every other path booted the console immediately, which is what put the
// API burst in front of the token write.

import { describe, expect, it, vi } from 'vitest'

import { bootWantsApp, canonicalDemoUrl, canonicalizeDemoEntry, shouldDeferForAuthCallback } from './authBoot.js'

const CALLBACK = '?code=abc&state=xyz'

describe('canonical demo entry', () => {
  it.each([
    ['?demo=1', '/app', '/try?demo=1'],
    ['?demo=1&x=2', '/app', '/try?demo=1&x=2'],
    ['?x=2&demo=1', '/app', '/try?x=2&demo=1'],
    ['?demo=1', '/try', null],
    ['', '/app', null],
    ['?demo=0', '/app', null],
  ])('canonicalizes %s at %s to %s', (search, pathname, expected) => {
    expect(canonicalDemoUrl(search, pathname)).toBe(expected)
  })

  it('replaces the legacy entry while preserving history state and the hash', () => {
    const win = {
      location: { pathname: '/app', search: '?demo=1', hash: '#x' },
      history: { state: { entry: 'sample' }, replaceState: vi.fn() },
    }

    expect(canonicalizeDemoEntry(win)).toBe('/try?demo=1#x')
    expect(win.history.replaceState).toHaveBeenCalledTimes(1)
    expect(win.history.replaceState).toHaveBeenCalledWith(win.history.state, '', '/try?demo=1#x')
  })

  it('leaves the canonical entry unchanged', () => {
    const win = {
      location: { pathname: '/try', search: '?demo=1', hash: '' },
      history: { state: null, replaceState: vi.fn() },
    }

    expect(canonicalizeDemoEntry(win)).toBeNull()
    expect(win.history.replaceState).not.toHaveBeenCalled()
  })
})

it('removing drawing leaves only the remaining boot overrides', () => {
  expect(bootWantsApp('?drawing=&surface=solar', '/')).toBe(true)
  expect(bootWantsApp('?surface=solar', '/')).toBe(false)
  expect(bootWantsApp('', '/try')).toBe(false)
  expect(bootWantsApp('?dev=1', '/try')).toBe(true)
  expect(bootWantsApp('?demo=1', '/try')).toBe(true)
  expect(bootWantsApp('?ops=1', '/')).toBe(true)
})

describe('auth callback deferral', () => {
  it('defers on the origin landing the SPA actually redirects to', () => {
    expect(shouldDeferForAuthCallback(CALLBACK)).toBe(true)
  })

  it('defers on every path, not just /try', () => {
    // The regression: the console-booting paths are exactly the ones the old
    // /try-only gate left ungated, so those must defer too.
    for (const path of ['/', '/try', '/app', '/sheets']) {
      expect({ path, deferred: shouldDeferForAuthCallback(CALLBACK) })
        .toEqual({ path, deferred: true })
    }
    expect(bootWantsApp(CALLBACK, '/')).toBe(true)
  })

  it('defers on a failed callback so the error branch is not raced either', () => {
    expect(shouldDeferForAuthCallback('?error=access_denied&state=xyz')).toBe(true)
  })

  it('does not defer an ordinary load', () => {
    for (const search of ['', '?demo=1', '?ops=1', '?drawing=cat-panels', '?state=xyz', '?code=abc']) {
      expect(shouldDeferForAuthCallback(search)).toBe(false)
    }
  })
})

describe('console boot back-compat', () => {
  it('keeps every pre-existing deep link booting the console', () => {
    expect(bootWantsApp('?fixture=cat', '/')).toBe(true)
    expect(bootWantsApp('?dev=1', '/')).toBe(true)
    expect(bootWantsApp('?drawing=cat-panels', '/try')).toBe(true)
    expect(bootWantsApp('?demo=1', '/')).toBe(true)
    expect(bootWantsApp('?ops=1', '/')).toBe(true)
    expect(bootWantsApp(CALLBACK, '/')).toBe(true)
  })

  it('keeps /try on the stage for the surface-scoped params', () => {
    // /try?demo=1 is the one exception, pinned under 'one-shell demo entry'.
    expect(bootWantsApp('?ops=1', '/try')).toBe(false)
    expect(bootWantsApp(CALLBACK, '/try')).toBe(false)
  })

  it('falls through to path routing on a malformed search', () => {
    expect(bootWantsApp('%', '/')).toBe(false)
    expect(bootWantsApp('', '/')).toBe(false)
  })
})

describe('one-shell demo entry', () => {
  it('boots the forwarded /try?demo=1 into the cockpit demo', () => {
    expect(bootWantsApp('?demo=1', '/try')).toBe(true)
    // The landing's own Try button target.
    expect(bootWantsApp('?demo=1', '/app')).toBe(true)
  })

  it('only the literal demo=1 on /try counts', () => {
    expect(bootWantsApp('', '/try')).toBe(false)
    expect(bootWantsApp('?demo=0', '/try')).toBe(false)
    expect(bootWantsApp('?demo=tour', '/try')).toBe(false)
    expect(bootWantsApp('?ops=1', '/try')).toBe(false)
    expect(bootWantsApp(CALLBACK, '/try')).toBe(false)
  })

  it('never throws on a malformed search', () => {
    expect(bootWantsApp('%', '/try')).toBe(false)
    expect(bootWantsApp('%', '/')).toBe(false)
  })
})
