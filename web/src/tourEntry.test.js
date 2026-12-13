import test from 'node:test'
import assert from 'node:assert/strict'
import { tourEntry } from './tourEntry.js'

test('only exact public demo posts contribute a campaign code', () => {
  const url = new URL('https://example.org/try?demo=1&utm_source=linkedin&utm_medium=organic_social&utm_campaign=studio_first_week&utm_content=evan_linkedin-handoff')
  const bare = { entry: 'deeplink' }
  assert.deepEqual(tourEntry(url, {}), { ...bare, studio_first_week: 'evan_linkedin-handoff' })
  for (const privacy of [{doNotTrack:'1'}, {doNotTrack:'yes'}, {globalPrivacyControl:true}])
    assert.deepEqual(tourEntry(url, privacy), bare)
  for (const key of ['utm_source','utm_medium','utm_content','utm_campaign']) {
    const changed = new URL(url)
    changed.searchParams.append(key, changed.searchParams.get(key))
    assert.deepEqual(tourEntry(changed, {}), bare)
    changed.searchParams.set(key, 'other')
    assert.deepEqual(tourEntry(changed, {}), bare)
  }
  url.pathname = '/app'
  assert.deepEqual(tourEntry(url, {}), bare)
})
