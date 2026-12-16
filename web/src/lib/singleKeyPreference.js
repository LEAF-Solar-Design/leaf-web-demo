// S25: the off switch for single-key shortcuts (WCAG 2.1.4 Character Key
// Shortcuts). Bare R (retry) and Shift+? (the shortcut sheet) fire on one
// printable key, so a speech-input or one-finger user can trigger them by
// accident; the ShortcutSheet switch turns them off. Mod chords are not
// single-key shortcuts and are never governed here.
//
// Mirrors themePreference.js: storage is read and written inside try/catch, so
// a blocked or absent localStorage fails OPEN to the default (on), which is the
// behavior the shell had before this switch existed. Readers read at keystroke
// time, never at mount, so a flip in the sheet takes effect on the next key
// with no subscription to keep in sync.
import { get as getPreference, set as setPreference } from './preferences.js'

export const SINGLE_KEY_SHORTCUTS_KEY = 'leaf.singleKeyShortcuts'

/** True unless the stored preference is false. Fails open on any storage error. */
export function readSingleKeyShortcuts(storage) {
  return getPreference('singleKeyShortcuts', storage === undefined ? undefined : { storage })
}

/** Persist the switch. Returns false (and changes nothing) on a non-boolean or a storage error. */
export function writeSingleKeyShortcuts(enabled, storage) {
  if (typeof enabled !== 'boolean') return false
  return setPreference('singleKeyShortcuts', enabled, storage === undefined ? undefined : { storage })
}
