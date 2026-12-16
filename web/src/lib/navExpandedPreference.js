// S20 (fork F-studio-rollback-storage): the studio nav rail's expanded posture
// is remembered across page loads under ONE key. Every read and write is
// wrapped, so a locked or throwing storage only costs the memory, never the
// render. No stored value (or anything unrecognised) keeps today's default:
// COLLAPSED, which is the spine posture on CAD and Solar.
import { get as getPreference, set as setPreference } from './preferences.js'

export const NAV_EXPANDED_KEY = 'leaf.studio.navExpanded.v1'
export const NAV_EXPANDED_DEFAULT = false

export function readNavExpanded(storage) {
  return getPreference('navExpanded', storage === undefined ? undefined : { storage })
}

export function writeNavExpanded(expanded, storage) {
  if (typeof expanded !== 'boolean') return false
  return setPreference('navExpanded', expanded, storage === undefined ? undefined : { storage })
}
