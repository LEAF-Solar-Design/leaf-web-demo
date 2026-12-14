// Host mode carries public identity only. Native WebView2 injects the bearer on requests.
const ACCOUNT_KEYS = ['sub', 'iss', 'orgId', 'email', 'expiresAt']
const exact = (value, keys) => value && typeof value === 'object' && !Array.isArray(value) &&
  Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key))

function browserStorage() {
  try { return globalThis.localStorage } catch { return null }
}
const defaultStorage = (storage) => storage === undefined || (storage != null && storage === browserStorage())
const bridgeRoute = () => {
  const path = globalThis.window?.location?.pathname
  return path === '/app/leaf-platform' || path === '/app/leaf-platform/'
}

export function createHostAuthSession({ channel, storage = browserStorage(), now = Date.now, isBridgeRoute = bridgeRoute } = {}) {
  let current = Object.freeze({ mode: false, signedIn: false, account: null, generation: 0 })
  let attached = false
  let purged = false
  let reauthGeneration = -1
  const listeners = new Set()
  const source = () => channel === undefined ? globalThis.window?.chrome?.webview : channel
  const onMessage = ({ data }) => { if (data?.kind === 'host_auth_state') applyHostAuthState(data) }
  const attach = () => {
    try {
      const target = source()
      if (target && !attached) { target.addEventListener('message', onMessage); attached = true }
    } catch { /* browser or SSR */ }
  }
  const applyHostAuthState = (message) => {
    if (!isBridgeRoute()) return false
    if (!exact(message, ['kind', 'signedIn', 'account']) || message.kind !== 'host_auth_state' ||
      typeof message.signedIn !== 'boolean') return false
    const account = message.account
    if (message.signedIn) {
      if (!exact(account, ACCOUNT_KEYS) || typeof account.sub !== 'string' || !account.sub ||
        typeof account.iss !== 'string' || !account.iss ||
        !(account.orgId === null || typeof account.orgId === 'string') ||
        !(account.email === null || typeof account.email === 'string') ||
        !(account.expiresAt === null || (typeof account.expiresAt === 'string' &&
          /(?:Z|\+00:00)$/.test(account.expiresAt) && Number.isFinite(Date.parse(account.expiresAt)) && Date.parse(account.expiresAt) > 0))) return false
    } else if (account !== null) return false
    if (!purged) {
      purged = true
      try { (storage ?? browserStorage())?.removeItem('leaf.jwt') } catch { /* memory still fences host mode */ }
    }
    current = Object.freeze({ mode: true, signedIn: message.signedIn,
      account: message.signedIn ? Object.freeze({ ...account }) : null, generation: current.generation + 1 })
    for (const listener of listeners) { try { listener(current) } catch { /* observer */ } }
    return true
  }
  const post = (kind) => { attach(); try { source()?.postMessage({ kind }) } catch { /* unavailable host */ } }
  attach()
  return {
    applyHostAuthState,
    snapshot() { attach(); return isBridgeRoute() ? current : Object.freeze({ mode: false, signedIn: false, account: null, generation: current.generation }) },
    subscribe(listener) { attach(); listeners.add(listener); return () => listeners.delete(listener) },
    signOut() { post('host_auth_signout') },
    reauth(explicit = false) {
      if (!isBridgeRoute() || !current.mode || (!explicit && reauthGeneration === current.generation)) return
      reauthGeneration = current.generation
      post('host_auth_reauth')
    },
  }
}

const session = createHostAuthSession()
export const applyHostAuthState = (message) => session.applyHostAuthState(message)
export const hostAuthState = () => session.snapshot()
export const isHostAuthMode = () => hostAuthState().mode
export const subscribeHostAuth = (listener) => session.subscribe(listener)
export const hostSignOut = () => session.signOut()
export const hostReauth = () => session.reauth()
// Only a deliberate palette click can repeat a request without a host reply.
export const requestHostSignIn = () => session.reauth(true)

export function readAuthClaims(storage) {
  if (defaultStorage(storage) && isHostAuthMode()) {
    const { signedIn, account } = hostAuthState()
    return signedIn ? { ...account, org_id: account.orgId } : null
  }
  try {
    const token = (storage === undefined ? browserStorage() : storage)?.getItem('leaf.jwt')
    const part = token?.split('.')[1]
    if (!part) return null
    const base64 = part.replace(/-/g, '+').replace(/_/g, '/')
    const bytes = globalThis.atob(base64.padEnd(Math.ceil(base64.length / 4) * 4, '='))
    const claims = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(
      Uint8Array.from(bytes, (char) => char.charCodeAt(0))))
    return typeof claims?.sub === 'string' && claims.sub.trim() ? claims : null
  } catch { return null }
}

export function hostScope(storage) {
  if (!defaultStorage(storage) || !isHostAuthMode()) return null
  const account = hostAuthState().account
  return account ? JSON.stringify([account.iss, account.sub, account.orgId || '']) : null
}

export function hostAuthorityKey(storage) {
  if (!defaultStorage(storage) || !isHostAuthMode()) return null
  const { account, generation } = hostAuthState()
  return account ? `host:${account.iss}:${account.sub}:${account.orgId || ''}:${generation}` : null
}
