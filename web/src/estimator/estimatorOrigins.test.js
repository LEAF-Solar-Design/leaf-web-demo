import { describe, expect, it } from 'vitest'
import { ESTIMATOR_LAUNCH_URLS, estimatorLaunchUrl } from './estimatorOrigins.js'

const STAGING_ESTIMATOR = 'https://estimator-studio-staging-973968415611.us-central1.run.app/3d/'

describe('estimatorLaunchUrl', () => {
  it('maps the staging and local Studio origins to the hosted staging estimator', () => {
    expect(estimatorLaunchUrl('https://platform-staging.leafdesign.ai')).toBe(STAGING_ESTIMATOR)
    expect(estimatorLaunchUrl('http://localhost:3000')).toBe(STAGING_ESTIMATOR)
  })

  it('maps both production Studio origins to the production estimator', () => {
    expect(estimatorLaunchUrl('https://platform.leafdesign.ai')).toBe('https://estimation.leafautomation.ai/3d/')
    expect(estimatorLaunchUrl('https://studio.leafautomation.ai')).toBe('https://estimation.leafautomation.ai/3d/')
  })

  it('keeps staging on the staging estimator and production off it', () => {
    expect(estimatorLaunchUrl('https://platform-staging.leafdesign.ai')).toBe(STAGING_ESTIMATOR)
    expect(estimatorLaunchUrl('https://platform.leafdesign.ai')).not.toBe(STAGING_ESTIMATOR)
    expect(estimatorLaunchUrl('https://studio.leafautomation.ai')).not.toBe(STAGING_ESTIMATOR)
    for (const url of Object.values(ESTIMATOR_LAUNCH_URLS)) {
      expect(url.startsWith('https://')).toBe(true)
      expect(url.endsWith('/3d/')).toBe(true)
    }
  })

  it('returns null for preview, empty and look-alike origins', () => {
    for (const origin of [
      'https://app.leafdesign.ai',
      'https://leaf-platform-web.vercel.app',
      undefined,
      '',
      'https://platform-staging.leafdesign.ai.evil.test',
      'https://platform.leafdesign.ai.evil.test',
      'http://platform.leafdesign.ai',
      'https://studio.leafautomation.ai:8443',
      'https://estimation.leafautomation.ai',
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
