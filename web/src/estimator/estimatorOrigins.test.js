import { describe, expect, it } from 'vitest'
import { ESTIMATOR_LAUNCH_URLS, estimatorLaunchUrl } from './estimatorOrigins.js'

const STAGING_ESTIMATOR = 'https://estimator-studio-staging-973968415611.us-central1.run.app/3d/'

describe('estimatorLaunchUrl', () => {
  it('maps the staging and local Studio origins to the hosted staging estimator', () => {
    expect(estimatorLaunchUrl('https://platform-staging.leafdesign.ai')).toBe(STAGING_ESTIMATOR)
    expect(estimatorLaunchUrl('http://localhost:3000')).toBe(STAGING_ESTIMATOR)
  })

  it('returns null for production, preview, empty and look-alike origins', () => {
    for (const origin of [
      'https://platform.leafdesign.ai',
      'https://app.leafdesign.ai',
      'https://leaf-platform-web.vercel.app',
      undefined,
      '',
      'https://platform-staging.leafdesign.ai.evil.test',
    ]) {
      expect(estimatorLaunchUrl(origin), String(origin)).toBeNull()
    }
  })

  it('defaults to the window origin (jsdom serves http://localhost:3000)', () => {
    expect(window.location.origin).toBe('http://localhost:3000')
    expect(estimatorLaunchUrl()).toBe(STAGING_ESTIMATOR)
  })

  it('keeps the launch table frozen', () => {
    expect(Object.isFrozen(ESTIMATOR_LAUNCH_URLS)).toBe(true)
  })
})
