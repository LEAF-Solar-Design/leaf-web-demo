export const CAD_SYNC_SUFFIX = '/editor/cad-sync'

export function hasSyncablePlan(plan) {
  if (!plan || typeof plan !== 'object' || Array.isArray(plan)) return false
  const mutations = plan.mutations
  if (!mutations || typeof mutations !== 'object' || Array.isArray(mutations)) return false

  const keys = Object.keys(mutations)
  if (keys.length === 0) return false

  for (const key of keys) {
    const value = mutations[key]
    if (Array.isArray(value) && value.length > 0) return true
  }

  return false
}

export function cadSyncForm(bytes, digest, plan) {
  if (!(bytes instanceof Uint8Array) || bytes.length === 0) {
    throw new TypeError('Invalid bytes')
  }
  if (typeof digest !== 'string' || !/^[0-9a-f]{64}$/.test(digest)) {
    throw new TypeError('Invalid digest')
  }
  if (!hasSyncablePlan(plan)) {
    throw new TypeError('Invalid plan')
  }

  const form = new FormData()
  form.append('file', new Blob([bytes], { type: 'application/dxf' }), 'drawing.dxf')
  form.append('source_digest', digest)
  form.append('plan', JSON.stringify({ mutations: plan.mutations }))
  return form
}

export function storeRefusalSentence(reasonCode) {
  switch (reasonCode) {
    case 'STORE_DIVERGED':
      return 'Not saved: AutoCAD has published changes this drawing does not have, so the edit cannot be sent to AutoCAD.'
    case 'STORE_LOCKED':
      return 'Not saved: AutoCAD or another tab is publishing this drawing. Try again in a moment.'
    case 'STORE_UNAVAILABLE':
      return 'Not saved: the drawing store is unavailable. Try again.'
    case 'STORE_SYNC_FAILED':
      return 'Not saved: the drawing could not be sent to AutoCAD.'
    default:
      return null
  }
}

export function savedStatusSuffix(receipt) {
  if (
    receipt &&
    receipt.store &&
    receipt.store.status === 'synced' &&
    Number.isSafeInteger(receipt.store.version) &&
    receipt.store.version >= 1
  ) {
    return ` AutoCAD can Pull it as version ${receipt.store.version}.`
  }
  // The server answers a store failure after the project commit with an error status, so
  // this is defence in depth: a receipt that reaches here must still say AutoCAD missed it.
  if (receipt && receipt.store && receipt.store.status === 'failed') {
    return ' Not sent to AutoCAD.'
  }
  return ''
}
