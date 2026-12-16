import { get as getPreference, set as setPreference } from './preferences.js'

export const BOARD_THEME_KEY = 'leaf.boardTheme'
export const BOARD_THEMES = Object.freeze(['dark', 'light'])

export function readBoardTheme(storage) {
  return getPreference('boardTheme', storage === undefined ? undefined : { storage })
}

export function writeBoardTheme(theme, storage) {
  if (!BOARD_THEMES.includes(theme)) return false
  return setPreference('boardTheme', theme, storage === undefined ? undefined : { storage })
}
