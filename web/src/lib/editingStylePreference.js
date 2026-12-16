import { get as getPreference, set as setPreference } from './preferences.js'

export const EDITING_STYLE_PREFIX = 'leaf.editingStyle.v1:'
export function editingStyleKey(accountScope) {
  return typeof accountScope === 'string' && accountScope.startsWith('account:')
    ? `${EDITING_STYLE_PREFIX}${encodeURIComponent(accountScope)}` : null
}
export function readEditingStyle(accountScope, storage) {
  if (!editingStyleKey(accountScope)) return 'sidebar'
  return getPreference('editingStyle', {
    ...(storage === undefined ? {} : { storage }),
    legacyAccountScope: accountScope,
  })
}
export function writeEditingStyle(accountScope, value, storage) {
  if (!['environment', 'sidebar'].includes(value) || !editingStyleKey(accountScope)) return false
  return setPreference('editingStyle', value, {
    ...(storage === undefined ? {} : { storage }),
    legacyAccountScope: accountScope,
  })
}
