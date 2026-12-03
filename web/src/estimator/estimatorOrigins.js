export const ESTIMATOR_ORIGINS = Object.freeze({
  'https://estimator-staging.leafdesign.ai': Object.freeze(['studio-staging', 'staging']),
  'https://estimator-studio-staging-973968415611.us-central1.run.app': Object.freeze(['studio-staging', 'staging']),
})

export function estimatorOriginAllowed(origin, studioOrigin = globalThis.window?.location?.origin) {
  if (typeof origin !== 'string') return false
  const local = studioOrigin === 'http://localhost:3000'
  if (!local && studioOrigin !== 'https://platform-staging.leafdesign.ai') return false
  if (Object.hasOwn(ESTIMATOR_ORIGINS, origin)) return ESTIMATOR_ORIGINS[origin][1] === 'staging'
  const match = /^http:\/\/localhost:([1-9][0-9]{0,4})$/.exec(origin)
  return local && Boolean(match && match[0] === origin && Number(match[1]) <= 65535)
}

const PRODUCTION_ESTIMATOR_LAUNCH_URL = 'https://estimation.leafautomation.ai/3d/'

// Production Studio (both origins) opens the production estimator; unlisted origins (previews, look-alikes) get null so their tab stays hidden.
export const ESTIMATOR_LAUNCH_URLS = Object.freeze({
  'https://platform.leafdesign.ai': PRODUCTION_ESTIMATOR_LAUNCH_URL,
  'https://studio.leafautomation.ai': PRODUCTION_ESTIMATOR_LAUNCH_URL,
  'https://platform-staging.leafdesign.ai': 'https://estimator-studio-staging-973968415611.us-central1.run.app/3d/',
  'http://localhost:3000': 'https://estimator-studio-staging-973968415611.us-central1.run.app/3d/',
})

// No argument reads the current window origin; an explicit argument (even
// undefined) is judged as given, so a missing origin never borrows the window's.
export function estimatorLaunchUrl(...args) {
  const studioOrigin = args.length ? args[0] : globalThis.window?.location?.origin
  return typeof studioOrigin === 'string' && Object.hasOwn(ESTIMATOR_LAUNCH_URLS, studioOrigin)
    ? ESTIMATOR_LAUNCH_URLS[studioOrigin] : null
}

export const canonicalProject = value => typeof value === 'string' && value.length === 36
  && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value)
