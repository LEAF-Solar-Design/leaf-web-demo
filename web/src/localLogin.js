import { storeToken } from './auth.js'

const API_BASE = import.meta.env?.VITE_API_BASE ?? ''
const LOGIN_PATH = `${API_BASE}/api/local/login`

async function exchangeCode(win, code) {
  const response = await win.fetch(LOGIN_PATH, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code }),
    cache: 'no-store',
    redirect: 'error',
  })
  if (!response.ok) return false
  const { token } = await response.json()
  return typeof token === 'string' && token.length > 0 && storeToken(token, win)
}

export async function consumeLocalLoginHash(win = window) {
  const params = new URLSearchParams(win.location.hash.slice(1))
  if (!params.has('leaf-local-login')) return false
  try {
    return await exchangeCode(win, params.get('leaf-local-login'))
  } catch {
    return false
  } finally {
    win.history.replaceState(win.history.state, '', `${win.location.pathname}${win.location.search}`)
  }
}

export async function promptLocalLogin(win = window) {
  try {
    const status = await win.fetch(LOGIN_PATH, { cache: 'no-store' })
    if (!status.ok || (await status.json()).enabled !== true) return false
    const code = win.prompt('Enter the sign-in code start-local printed')
    return code ? await exchangeCode(win, code) : false
  } catch {
    return false
  }
}
