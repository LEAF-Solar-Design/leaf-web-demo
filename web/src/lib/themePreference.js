import { get as getPreference, set as setPreference } from './preferences.js'

export const BOARD_THEME_KEY = 'leaf.boardTheme'
export const BOARD_THEMES = Object.freeze(['dark', 'light'])
export const STUDIO_THEME_KEY = 'leaf.studioTheme'
export const STUDIO_THEMES = Object.freeze(['dark', 'paper'])

export function readBoardTheme(storage) {
  return getPreference('boardTheme', storage === undefined ? undefined : { storage })
}

export function writeBoardTheme(theme, storage) {
  if (!BOARD_THEMES.includes(theme)) return false
  return setPreference('boardTheme', theme, storage === undefined ? undefined : { storage })
}

export function readStudioTheme(storage) {
  return getPreference('studioTheme', storage === undefined ? undefined : { storage })
}

export function writeStudioTheme(theme, storage) {
  if (!STUDIO_THEMES.includes(theme)) return false
  return setPreference('studioTheme', theme, storage === undefined ? undefined : { storage })
}

export function applyStudioTheme(theme, root = typeof document === 'undefined' ? null : document.documentElement) {
  if (!root) return
  if (theme === 'paper') root.dataset.leafTheme = 'paper'
  else delete root.dataset.leafTheme
}
