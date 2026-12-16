import {
  hasAnnouncedFeature,
  markFeatureAnnounced,
  readAnnouncedFeatures,
} from './helpPreferences.js'

// HLP-05: feature announcements. Every entry listed here produces one quiet
// toast (at most once per feature per user) plus a matching Help entry.
// Keep copy short, plain, and tied to shipped Full Studio features only.
export const FEATURE_ANNOUNCEMENTS = Object.freeze([
  Object.freeze({
    id: 'autocad-mouse-default-2026-12',
    title: 'AutoCAD mouse controls',
    toastText: 'New: AutoCAD mouse controls are now the default.',
    summary: 'Middle-drag pans and the scroll wheel zooms at the cursor by default. Switch back to Classic anytime in view settings.',
    publishedAt: '2026-12-16',
  }),
])

function validFeature(entry) {
  return Boolean(
    entry
    && typeof entry === 'object'
    && typeof entry.id === 'string' && entry.id.trim().length > 0
    && typeof entry.title === 'string' && entry.title.trim().length > 0
    && typeof entry.toastText === 'string' && entry.toastText.trim().length > 0
    && typeof entry.summary === 'string' && entry.summary.trim().length > 0,
  )
}

export function listHelpFeatureEntries(features = FEATURE_ANNOUNCEMENTS) {
  if (!Array.isArray(features)) return []
  return features.filter(validFeature)
}

export function nextUnannouncedFeature(userScope, features = FEATURE_ANNOUNCEMENTS, storage) {
  if (typeof userScope !== 'string' || !userScope.trim()) return null
  const seen = new Set(readAnnouncedFeatures(userScope, storage))
  for (const feature of listHelpFeatureEntries(features)) {
    if (!seen.has(feature.id)) return feature
  }
  return null
}

/**
 * Announces at most one unseen feature for `userScope` via `showToast`,
 * recording it in both per-user preference storage and `claimedInMemory`
 * so StrictMode double effects or storage failures never emit duplicates
 * within a session or across reloads.
 */
export function announceNextFeature({
  userScope,
  features = FEATURE_ANNOUNCEMENTS,
  storage,
  showToast,
  onOpenHelp,
  claimedInMemory = null,
} = {}) {
  if (typeof userScope !== 'string' || !userScope.trim()) return null
  if (typeof showToast !== 'function') return null
  const scope = userScope.trim()
  const candidate = nextUnannouncedFeature(scope, features, storage)
  if (!candidate) return null

  const memoryKey = `${scope}::${candidate.id}`
  if (claimedInMemory && claimedInMemory.has(memoryKey)) return null
  if (hasAnnouncedFeature(scope, candidate.id, storage)) return null

  claimedInMemory?.add(memoryKey)
  markFeatureAnnounced(scope, candidate.id, storage)

  showToast({
    key: `feature:${candidate.id}`,
    kind: 'info',
    text: candidate.toastText,
    action: {
      label: 'Open Help',
      onClick: () => onOpenHelp?.(candidate.id),
    },
  })
  return candidate
}
