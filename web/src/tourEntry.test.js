import { describe, expect, it } from 'vitest'
import { tourEntry } from './tourEntry.js'

describe('Studio launch attribution', () => {
  const plain = { entry: 'deeplink' }
  it.each([
    ['x', 'evan_x-nested'],
    ['linkedin', 'evan_linkedin-finishes'],
    ['threads', 'evan_threads-setback'],
  ])('recognizes the public %s exercise only with an unambiguous matching source', (source, code) => {
    const params = new URLSearchParams({
      utm_campaign: 'studio_first_week', utm_medium: 'organic_social',
      utm_source: source, utm_content: code,
    })
    const run = (privacy = {}) => tourEntry({ pathname: '/try', search: params.toString() }, privacy)
    expect(run()).toEqual({ ...plain, studio_first_week: code })
    expect(run({ doNotTrack: '1' })).toEqual(plain)
    expect(run({ globalPrivacyControl: true })).toEqual(plain)
    params.set('utm_medium', 'outreach')
    expect(run()).toEqual(plain)
    params.set('utm_medium', 'organic_social')
    params.set('utm_source', 'other')
    expect(run()).toEqual(plain)
    params.set('utm_source', source)
    params.append('utm_content', 'other')
    expect(run()).toEqual(plain)
  })
})
