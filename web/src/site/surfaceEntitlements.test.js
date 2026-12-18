// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { PRODUCT_SURFACES, surfaceContract } from './productSurfaces.js'
import { familiesForSurface, PENDING_UPSTREAM_ENTITLEMENT_EXEMPTIONS } from '../lib/surfaceRails.js'
import fixture from './familyCapabilities.json'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'
import { applyStudioTheme, readStudioTheme, writeStudioTheme } from '../lib/themePreference.js'
import { resetPreferences } from '../lib/preferences.js'
import { sceneForPath } from './routeScene.js'
import { bootWantsApp } from './authBoot.js'
import {
  captureViewRecordToken,
  clearPendingViewRecordToken,
  isViewRecordEntry,
  parseRedeemedViewRecord,
  peekPendingViewRecordToken,
  redeemViewRecordOnce,
  resetViewRecordRedemptionCache,
  viewRecordCameraPose,
} from '../lib/viewRecord.js'
import {
  buildTrialDisclaimerBody,
  needsCombinedAcceptance,
  parseTrialDisclaimerReceipt,
  TRIAL_DISCLAIMER_VERSION,
} from '../legal/legal.js'
import { creditLine } from '../ai/openrouter.js'

const families = Object.keys(fixture).map((family_id) => ({ family_id }))

function catalogCapabilities(id) {
  return familiesForSurface(families, id).flatMap(({ family_id }) => Object.values(fixture[family_id]))
}

describe('surface entitlement declarations', () => {
  it('removes the pending-upstream exemption when Lab joins the shared build lane', () => {
    expect(PENDING_UPSTREAM_ENTITLEMENT_EXEMPTIONS).toEqual({ lab: 'lab' })
    for (const [id, rail] of Object.entries(PENDING_UPSTREAM_ENTITLEMENT_EXEMPTIONS)) {
      expect(PRODUCT_SURFACES.some((surface) => surface.id === id)).toBe(true)
      const contract = surfaceContract(id)
      expect(contract.chrome.rail).toBe(rail)
      expect(contract.authoring).toBe(true)
      expect(contract.entitlements, 'Remove the exemption once build is declared').not.toContain('build')
      expect(contract.builds.routes, 'Remove the exemption once build routes land').toEqual([])
    }
  })
  it('every tool fixture value is a supported capability', () => {
    for (const tools of Object.values(fixture)) {
      for (const capability of Object.values(tools)) {
        expect(['run_read', 'run_write', 'solve']).toContain(capability)
      }
    }
  })

  for (const { id } of PRODUCT_SURFACES) {
    it(`${id} declares its catalog fold, authoring and integration capabilities`, () => {
      const contract = surfaceContract(id)
      const required = new Set(catalogCapabilities(id))
      const pendingUpstream = Boolean(contract.chrome.rail)
        && PENDING_UPSTREAM_ENTITLEMENT_EXEMPTIONS[id] === contract.chrome.rail
      if (contract.authoring === true && !pendingUpstream) required.add('build')
      if (id === 'ops') {
        required.add('run_read')
        required.add('run_write')
      }
      expect(contract.entitlements).toEqual([...required].sort())
      expect(Object.isFrozen(contract.entitlements)).toBe(true)
      expect(contract.entitlements).toEqual([...contract.entitlements].sort())
      expect(new Set(contract.entitlements).size).toBe(contract.entitlements.length)
    })
  }

  it('sheets computes an empty declaration from no families and no authoring', () => {
    expect(familiesForSurface(families, 'sheets')).toEqual([])
    expect(surfaceContract('sheets').authoring).toBe(false)
    expect(surfaceContract('sheets').entitlements).toEqual([])
  })

  it('ignoring authoring would omit a required browser capability', () => {
    const withoutAuthoring = [...new Set(catalogCapabilities('browser'))].sort()
    expect(withoutAuthoring).toEqual(['run_read', 'run_write'])
    expect(withoutAuthoring).not.toEqual(surfaceContract('browser').entitlements)
  })

  it('the catalog-only fold omits the Ops integration read/write requirements', () => {
    const catalogOnly = [...new Set(catalogCapabilities('ops'))].sort()
    expect(familiesForSurface(families, 'ops')).toEqual([])
    expect(catalogOnly).toEqual([])
    expect(catalogOnly).not.toContain('run_read')
    expect(catalogOnly).not.toContain('run_write')
    expect(surfaceContract('ops').entitlements).toEqual(['build', 'run_read', 'run_write'])
    expect(catalogOnly).not.toEqual(surfaceContract('ops').entitlements)
  })
})

function memoryStorage() {
  const map = new Map()
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => { map.set(key, String(value)) },
    removeItem: (key) => { map.delete(key) },
  }
}

describe('Concept C shell defaults and opt-in Paper theme', () => {
  it('enables Concept C dark shell by default and toggles opt-in paper cleanly', () => {
    expect(ENV_STUDIO_CONCEPT_C).toBe(true)
    const storage = memoryStorage()
    expect(readStudioTheme(storage)).toBe('dark')
    expect(writeStudioTheme('invalid', storage)).toBe(false)
    expect(writeStudioTheme('paper', storage)).toBe(true)
    expect(readStudioTheme(storage)).toBe('paper')

    const root = { dataset: {} }
    applyStudioTheme('paper', root)
    expect(root.dataset.leafTheme).toBe('paper')
    applyStudioTheme('dark', root)
    expect(root.dataset.leafTheme).toBeUndefined()

    expect(resetPreferences({ storage })).toBe(true)
    expect(readStudioTheme(storage)).toBe('dark')
  })
})

describe('Lite-to-Full one-use view-record handoff (#4566)', () => {
  const token = 'A'.repeat(43)
  const projectId = '11111111-2222-4333-8444-555555555555'

  it('routes /open and 43-char view/record tokens without hijacking route views', () => {
    expect(sceneForPath('/open')).toBe('app')
    expect(isViewRecordEntry(`?view=${token}`, '/open')).toBe(true)
    expect(isViewRecordEntry(`?record=${token}`, '/')).toBe(true)
    expect(isViewRecordEntry('?view=cad', '/')).toBe(false)
    expect(bootWantsApp(`?view=${token}`, '/')).toBe(true)
    expect(bootWantsApp('', '/open')).toBe(true)
    expect(bootWantsApp('?view=cad', '/')).toBe(false)
  })

  it('captures and scrubs the token into sessionStorage and canonicalizes /open to /app', () => {
    const storage = memoryStorage()
    const historyCalls = []
    const win = {
      location: { href: `https://platform-staging.leafdesign.ai/open?view=${token}&keep=1#sec`, search: `?view=${token}&keep=1`, pathname: '/open' },
      history: { state: null, replaceState: (_s, _t, next) => historyCalls.push(next) },
    }
    expect(captureViewRecordToken(win, storage)).toBe(token)
    expect(peekPendingViewRecordToken(storage)).toBe(token)
    expect(historyCalls).toEqual(['/app?keep=1#sec'])
    clearPendingViewRecordToken(storage)
    expect(peekPendingViewRecordToken(storage)).toBeNull()
  })

  it('deduplicates StrictMode redemption to one POST, forces review mode, and allows retry after 401', async () => {
    resetViewRecordRedemptionCache()
    let calls = 0
    const fetch401 = async () => {
      calls += 1
      return { ok: false, status: 401, json: async () => ({ detail: 'Sign in' }) }
    }
    const authRes = await redeemViewRecordOnce(token, { fetchImpl: fetch401, apiBase: '', headers: {} })
    expect(authRes).toEqual({ ok: false, status: 401, reason: 'auth_required' })

    const fetch200 = async () => {
      calls += 1
      return {
        ok: true,
        status: 200,
        json: async () => ({
          project_id: projectId,
          drawing_id: 'drw-1',
          version_id: 'ver-2',
          view: { mode: '3d', camera: { x: 12.5, y: -4, zoom: 2 } },
          open_mode: 'edit', // even a forged edit field is coerced to review
        }),
      }
    }
    const [a, b] = await Promise.all([
      redeemViewRecordOnce(token, { fetchImpl: fetch200, apiBase: '', headers: { Authorization: 'Bearer x' } }),
      redeemViewRecordOnce(token, { fetchImpl: fetch200, apiBase: '', headers: { Authorization: 'Bearer x' } }),
    ])
    expect(calls).toBe(2) // 1 for 401 + 1 single-flight for the two concurrent 200 calls
    expect(a.ok).toBe(true)
    expect(b).toEqual(a)
    expect(a.record.openMode).toBe('review')
    expect(a.record.view.mode).toBe('3d')
    expect(viewRecordCameraPose(a.record.view.camera)).toEqual({ center: { x: 12.5, y: -4 }, zoom: 2 })
    expect(viewRecordCameraPose({ x: 3, y: 4 })).toEqual({ center: { x: 3, y: 4 } })
    expect(viewRecordCameraPose({ zoom: 0 })).toBeNull()
    expect(parseRedeemedViewRecord({ project_id: 'not-a-uuid' })).toBeNull()
    resetViewRecordRedemptionCache()
  })
})

describe('Combined legal receipt (#4563) and AI credit/LocalLink readout', () => {
  it('stays closed when Terms and current D11 receipt exist, and opens when either is missing', () => {
    const receipt = {
      disclaimer_version: TRIAL_DISCLAIMER_VERSION,
      signed_name: 'Alex Rivera',
      accepted_at: '2026-12-18T12:00:00Z',
    }
    expect(parseTrialDisclaimerReceipt(receipt)?.signerName).toBe('Alex Rivera')
    expect(needsCombinedAcceptance({ needs_acceptance: false, receipt })).toBe(false)
    expect(needsCombinedAcceptance({ needs_acceptance: false, receipt: null })).toBe(true)
    expect(needsCombinedAcceptance({ needs_acceptance: false, receipt: { ...receipt, disclaimer_version: '2025-01-01' } })).toBe(true)
    expect(needsCombinedAcceptance({ needs_acceptance: false })).toBe(false) // legacy server without receipt field
    expect(buildTrialDisclaimerBody('  Alex Rivera  ', '2026-12-18T12:00:00Z')).toEqual({
      version: TRIAL_DISCLAIMER_VERSION,
      signed_name: 'Alex Rivera',
      signed_at: '2026-12-18T12:00:00Z',
    })
  })

  it('surfaces LocalLink local_device, OpenRouter BYOK, and remaining free credit clearly', () => {
    expect(creditLine({ source: 'free_grant', remaining_usd: '4.50' }, false, null, { model: 'qwen3-coder' })).toEqual({
      amount: '$0.00',
      label: 'Local model · qwen3-coder',
      tone: 'ok',
    })
    expect(creditLine(null, true, { amount: '$1.25' }, null)).toEqual({
      amount: '$1.25',
      label: 'OpenRouter usage',
      tone: 'ok',
    })
    expect(creditLine({ source: 'free_grant', remaining_usd: '0.00' }, false, null, null)).toEqual({
      amount: '$0.00',
      label: 'free credit',
      tone: 'out',
    })
  })
})
