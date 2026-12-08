import { describeLockHolder } from '../checkoutIdentity.js'
import { humanizeError } from '../errorHumanize.js'

export function writeLockRefusalMessage(lock, ownHolder = null) {
  if (lock?.lockedByOther) {
    const holder = describeLockHolder(lock.lockedByOther.holder, ownHolder)
    return `Editing is locked by ${holder}. Wait for the lock or take it before running this tool.`
  }
  if (lock?.unknown) {
    return 'Could not verify the edit lock. Retry reading the edit lock before running this tool.'
  }
  return 'Editing is locked right now. Take the edit lock before running this tool.'
}

export async function ensureWriteCheckout({
  checkout,
  lock = null,
  ownHolder = null,
  formatError = humanizeError,
} = {}) {
  const effectiveLock = lock || checkout || null
  if (effectiveLock?.lockedByOther || effectiveLock?.unknown) {
    return { ok: false, message: writeLockRefusalMessage(effectiveLock, ownHolder) }
  }
  const existing = checkout?.actions?.getCapability?.() || null
  if (existing) return { ok: true, capability: existing }
  if (typeof checkout?.actions?.take !== 'function') {
    return { ok: true, capability: undefined }
  }
  let acquired
  try {
    acquired = await checkout.actions.take()
  } catch (cause) {
    return { ok: false, message: formatError(cause) }
  }
  const capability = acquired?.checkout_capability || checkout.actions.getCapability?.() || null
  if ((acquired?.acquired !== false) && capability) {
    return { ok: true, capability }
  }
  const holder = acquired?.locked_by || acquired?.checkout?.holder || null
  if (holder) {
    return {
      ok: false,
      message: `Editing is locked by ${describeLockHolder(holder, ownHolder)}. Wait for the lock or take it before running this tool.`,
    }
  }
  if (acquired?.error) {
    return { ok: false, message: formatError(acquired.error) }
  }
  const checkoutErr = checkout?.error || null
  if (checkoutErr) {
    return { ok: false, message: formatError(checkoutErr) }
  }
  return {
    ok: false,
    message: 'The edit lock could not be taken. Another tab or editor may be using it.',
  }
}

export async function ensureProjectWriteCheckout({
  client,
  signal,
  ownHolder = null,
} = {}) {
  const snapshot = client?.getSnapshot?.()
  if (snapshot?.ownsCheckout) return { ok: true }
  const lease = snapshot?.checkout
  if (lease && Date.parse(lease.expires) > Date.now()) {
    return {
      ok: false,
      reason: 'CHECKOUT_LOCKED',
      message: writeLockRefusalMessage({ lockedByOther: lease }, ownHolder),
    }
  }
  if (typeof client?.acquireCheckout !== 'function') return { ok: true }
  const acquired = await client.acquireCheckout(signal !== undefined ? { signal } : {})
  if (acquired?.ok) return { ok: true }
  const detail = acquired?.envelope?.error?.message || acquired?.envelope?.message
  if (typeof detail === 'string' && detail) {
    return { ok: false, reason: acquired?.reason || 'CHECKOUT_LOCKED', message: detail }
  }
  const holder = acquired?.envelope?.locked_by || acquired?.envelope?.checkout?.holder || null
  if (holder) {
    return {
      ok: false,
      reason: acquired?.reason || 'CHECKOUT_LOCKED',
      message: `Editing is locked by ${describeLockHolder(holder, ownHolder)}. Wait for the lock or take it before running this tool.`,
    }
  }
  return {
    ok: false,
    reason: acquired?.reason || 'CHECKOUT_LOCKED',
    message: 'The edit lock could not be taken. Another tab or editor may be using it.',
  }
}

export function runFailureMessage(envelope, formatError = humanizeError) {
  if (!envelope || envelope.ok !== false) return null
  if (envelope.error) {
    const formatted = formatError(envelope.error)
    if (formatted) return formatted
  }
  return 'The run failed without reporting a reason.'
}
