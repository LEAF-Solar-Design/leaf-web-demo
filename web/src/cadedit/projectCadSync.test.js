import { describe, it, expect } from 'vitest'
import {
  hasSyncablePlan,
  cadSyncForm,
  storeRefusalSentence,
  savedStatusSuffix
} from './projectCadSync'

describe('hasSyncablePlan', () => {
  it('returns true for a syncable plan', () => {
    expect(hasSyncablePlan({ mutations: { added: [{}] } })).toBe(true)
  })

  it('returns false for non-syncable plans', () => {
    expect(hasSyncablePlan(null)).toBe(false)
    expect(hasSyncablePlan({})).toBe(false)
    expect(hasSyncablePlan({ mutations: {} })).toBe(false)
    expect(hasSyncablePlan({ mutations: { added: [] } })).toBe(false)
    expect(hasSyncablePlan({ mutations: [] })).toBe(false)
  })
})

describe('cadSyncForm', () => {
  const validBytes = new Uint8Array([1, 2, 3])
  const validDigest = 'a'.repeat(64)
  const validPlan = { mutations: { added: [{}] } }

  it('creates a form with the correct fields', () => {
    const form = cadSyncForm(validBytes, validDigest, validPlan)
    const keys = [...form.keys()]
    expect(keys).toEqual(['file', 'source_digest', 'plan'])
    expect(form.get('source_digest')).toBe(validDigest)
    expect(form.get('plan')).toBe(JSON.stringify({ mutations: validPlan.mutations }))
    
    const file = form.get('file')
    expect(file).toBeInstanceOf(Blob)
    expect(file.type).toBe('application/dxf')
    expect(file.name).toBe('drawing.dxf')
  })

  it('throws TypeError for invalid inputs', () => {
    expect(() => cadSyncForm(new Uint8Array([]), validDigest, validPlan)).toThrow(TypeError)
    expect(() => cadSyncForm(validBytes, 'not-a-hash', validPlan)).toThrow(TypeError)
    expect(() => cadSyncForm(validBytes, validDigest, {})).toThrow(TypeError)
  })
})

describe('storeRefusalSentence', () => {
  it('returns the correct sentence for reason codes', () => {
    expect(storeRefusalSentence('STORE_DIVERGED')).toBe('Not saved: AutoCAD has published changes this drawing does not have, so the edit cannot be sent to AutoCAD.')
    expect(storeRefusalSentence('STORE_LOCKED')).toBe('Not saved: AutoCAD or another tab is publishing this drawing. Try again in a moment.')
    expect(storeRefusalSentence('STORE_UNAVAILABLE')).toBe('Not saved: the drawing store is unavailable. Try again.')
    expect(storeRefusalSentence('STORE_SYNC_FAILED')).toBe('Not saved: the drawing could not be sent to AutoCAD.')
  })

  it('returns null for other codes', () => {
    expect(storeRefusalSentence('OTHER')).toBe(null)
    expect(storeRefusalSentence(undefined)).toBe(null)
  })
})

describe('savedStatusSuffix', () => {
  it('returns the correct suffix for synced receipt', () => {
    expect(savedStatusSuffix({ store: { status: 'synced', version: 7 } })).toBe(' AutoCAD can Pull it as version 7.')
  })

  it('returns empty string for other states', () => {
    expect(savedStatusSuffix({ store: { status: 'unbound' } })).toBe('')
    expect(savedStatusSuffix({ store: { status: 'failed' } })).toBe('')
    expect(savedStatusSuffix({ store: { status: 'synced', version: 0 } })).toBe('')
    expect(savedStatusSuffix(null)).toBe('')
  })
})
