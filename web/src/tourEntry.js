// Public Studio Growth posts only. Never send the URL, a recipient tag or
// arbitrary query text. No persistence or extra events.
const posts = [
  ['seo', 'leaf_seo-solar-dxf'],
  ['x', 'evan_x-revision'],
  ['linkedin', 'evan_linkedin-handoff'],
  ['threads', 'evan_threads-profile'],
  ['autocad', 'evan_forum-dxf'],
  ['x', 'evan_x-dxf-check'],
  ['linkedin', 'leaf_leaf-proof'],
  ['autocad', 'evan_forum-lisp'],
  ['threads', 'evan_threads-tool'],
  ['seo', 'leaf_seo-block-count'],
  ['linkedin', 'evan_linkedin-enterprise'],
  ['x', 'evan_x-nested'],
  ['linkedin', 'evan_linkedin-finishes'],
  ['threads', 'evan_threads-setback'],
]

export function tourEntry(location, privacy) {
  const entry = { entry: 'deeplink' }
  if (location?.pathname !== '/try' || privacy?.globalPrivacyControl ||
      privacy?.doNotTrack === '1' || privacy?.doNotTrack === 'yes') return entry
  const params = new URLSearchParams(location.search)
  const single = key => {
    const values = params.getAll(key)
    return values.length === 1 ? values[0] : null
  }
  if (single('utm_campaign') !== 'studio_first_week' ||
      single('utm_medium') !== 'organic_social') return entry
  const source = single('utm_source')
  const content = single('utm_content')
  const post = posts.find(([s, c]) => source === s && content === c)
  return post ? { ...entry, studio_first_week: post[1] } : entry
}
