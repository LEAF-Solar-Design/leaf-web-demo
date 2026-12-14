// Studio sends only the workspace ID in the fragment. It never selects a tenant
// or grants access. Wait for the regular panel permission check before consuming it.
export function consumeIntegrationLink(visible, tenant, win = window) {
  const { pathname, search, hash } = win.location
  if (!visible || !tenant || pathname !== '/app' || !hash.startsWith('#studio-integrations=')) return null
  const workspace = hash.slice('#studio-integrations='.length)
  win.history.replaceState(win.history.state, '', pathname + search)
  return /^[a-zA-Z0-9_-]{1,128}$/.test(workspace) && workspace === tenant ? 'open' : 'mismatch'
}
