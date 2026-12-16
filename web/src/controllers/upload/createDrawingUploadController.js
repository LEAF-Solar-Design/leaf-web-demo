import { humanizeError } from '../../errorHumanize.js'
import { fileExtension } from '../../composer.js'

const DEFAULT_POLICY = { enabled: false, accepted: ['.dwg', '.dxf'], max_bytes: 25 * 1024 * 1024 }
const POLICY_RETRY_MS = [2000, 5000]

function effectivePolicy(raw, signedIn) {
  const guest_enabled = (raw.guest_enabled ?? raw.enabled) === true
  const account_enabled = raw.account_enabled === true
  const enabled = guest_enabled || (account_enabled && signedIn === true)
  const sign_in_required = !enabled && account_enabled && signedIn !== true
  return { ...raw, guest_enabled, account_enabled, enabled, sign_in_required }
}

function message(error) {
  const raw = String(error?.message || error || 'Drawing upload failed.')
  return humanizeError(/did not respond within \d+ ms\./i.test(raw) ? 'The connection timed out.' : error)
}

function retryablePoll(error) {
  const status = Number(error?.status || String(error?.message || error).match(/->\s*(\d{3})\b/)?.[1])
  return !status || status === 408 || status === 429 || (status >= 500 && status < 600)
}

// pollMs * maxPolls is the client's patience for a server-side extraction that
// legitimately runs for minutes (the WorkItem ceiling is 600s, the server's own
// budget 900s). 500ms * 1800 = 900s: giving up sooner reports a failure the
// server never declared — the 60s default did exactly that on 2026-08-10.
export function createDrawingUploadController({ services, onReady, pollMs = 500, maxPolls = 1800 } = {}) {
  if (!services) throw new TypeError('createDrawingUploadController requires services')
  let state = { policy: null, policyLoading: false, busy: false, phase: 'idle', error: null, receipt: null, engine: null, fileName: null }
  let snapshot = state
  let sequence = 0
  let policySequence = 0
  let policyTimer = null
  let cancelPolicyWait = null
  let policyPromise = null
  let preparing = false
  let disposed = false
  const listeners = new Set()
  const readyListeners = new Set()
  const publish = (patch) => {
    if (disposed) return
    if (patch.error != null) patch = { ...patch, error: message(patch.error) }
    state = { ...state, ...patch }
    snapshot = state
    listeners.forEach((listener) => listener())
  }

  const isSignedIn = () => {
    try { return services.signedIn?.() === true } catch { return false }
  }

  const clearPolicyWait = () => {
    clearTimeout(policyTimer)
    policyTimer = null
    if (cancelPolicyWait) {
      const resolve = cancelPolicyWait
      cancelPolicyWait = null
      resolve()
    }
  }

  const waitPolicyRetry = (ms) => new Promise((resolve) => {
    clearPolicyWait()
    cancelPolicyWait = resolve
    policyTimer = setTimeout(() => {
      policyTimer = null
      if (cancelPolicyWait === resolve) cancelPolicyWait = null
      resolve()
    }, ms)
  })

  const loadPolicy = async () => {
    if (disposed) return null
    clearPolicyWait()
    const run = ++policySequence
    publish({ policyLoading: true, error: null })
    const request = readPolicy(run, 0)
    policyPromise = request
    try {
      return await request
    } finally {
      if (policyPromise === request) policyPromise = null
    }
  }

  const readPolicy = async (run, startRetry = 0) => {
    for (let retry = startRetry; ; retry += 1) {
      try {
        const policy = await services.policy()
        if (run === policySequence && !disposed) {
          const merged = { ...DEFAULT_POLICY, ...policy }
          // Seed the DWG engine toggle from the server default once; a choice
          // the user already made survives policy refreshes.
          const engine = state.engine || merged.dwg_engine_default || null
          publish({ policy: effectivePolicy(merged, isSignedIn()), policyLoading: false, engine })
          return policy
        }
        return null
      } catch (error) {
        if (run !== policySequence || disposed) return null
        if (retry < POLICY_RETRY_MS.length) {
          await waitPolicyRetry(POLICY_RETRY_MS[retry])
          if (run !== policySequence || disposed) return null
          continue
        }
        publish({ policy: effectivePolicy(DEFAULT_POLICY, isSignedIn()), policyLoading: false, error })
        return null
      }
    }
  }

  const upload = async (file) => {
    if (!file || state.busy || preparing) return null
    const fileName = typeof file.name === 'string' && file.name.trim() ? file.name.trim() : null
    const run = ++sequence
    if (!state.policy) {
      preparing = true
      publish({ busy: true, phase: 'preparing', error: null, receipt: null, fileName })
      try {
        while (!state.policy && !disposed && run === sequence) {
          const pending = policyPromise || loadPolicy()
          await pending
          if (disposed || run !== sequence) return null
          if (!state.policy && !policyPromise) break
        }
      } finally {
        if (run === sequence) preparing = false
      }
      if (disposed || run !== sequence) return null
    }
    const policy = effectivePolicy(state.policy || DEFAULT_POLICY, isSignedIn())
    const ext = fileExtension(file)
    if (!policy.enabled) {
      publish({ policy, busy: false, phase: 'idle', fileName, error: policy.sign_in_required ? 'Sign in to upload drawings.' : 'Drawing uploads are not available on this deployment.' })
      return null
    }
    if (!(policy.accepted || []).map((item) => item.toLowerCase()).includes(ext)) {
      publish({ busy: false, phase: 'idle', fileName, error: `Choose ${policy.accepted.join(' or ')}.` })
      return null
    }
    if (file.size > policy.max_bytes) {
      publish({ busy: false, phase: 'idle', fileName, error: `The file exceeds the ${Math.ceil(policy.max_bytes / 1024 / 1024)} MB upload limit.` })
      return null
    }
    publish({ busy: true, phase: 'uploading', error: null, receipt: null, fileName })
    try {
      const receipt = await services.upload(file, state.engine)
      if (run !== sequence) return null
      publish({ receipt, phase: receipt.status === 'ready' ? 'loading' : 'extracting' })
      let status = receipt
      let failedPolls = 0
      for (let attempt = 0; status.status !== 'ready' && attempt < maxPolls; attempt += 1) {
        if (status.status === 'failed') throw new Error(status.error?.message || status.error || 'Drawing extraction failed.')
        await services.wait(pollMs)
        if (run !== sequence) return null
        try {
          status = await services.status(receipt.drawing_id, receipt.guest_session, receipt.tenant_id)
          failedPolls = 0
        } catch (error) {
          if (run !== sequence) return null
          failedPolls += 1
          if (!retryablePoll(error) || failedPolls >= 3) throw error
        }
        if (run !== sequence) return null
      }
      if (status.status === 'failed') {
        throw new Error(status.error?.message || status.error || 'Drawing extraction failed.')
      }
      if (status.status !== 'ready') {
        throw new Error('Extraction is still running on the server. It has not failed, so reopen the drawing in a few minutes.')
      }
      publish({ phase: 'loading' })
      const view = await services.intake(receipt.drawing_id, receipt.guest_session, receipt.tenant_id)
      if (run !== sequence) return null
      const result = { receipt, status, view }
      await Promise.all([onReady?.(result), ...Array.from(readyListeners, (listener) => listener(result))])
      if (run !== sequence) return null
      publish({ busy: false, phase: 'ready', error: null })
      return { receipt, status, view }
    } catch (error) {
      if (run === sequence) publish({ busy: false, phase: 'failed', error })
      return null
    }
  }

  return {
    getSnapshot: () => snapshot,
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener) },
    subscribeReady(listener) { readyListeners.add(listener); return () => readyListeners.delete(listener) },
    start() { disposed = false },
    dispose() { disposed = true; preparing = false; sequence += 1; policySequence += 1; policyPromise = null; clearPolicyWait(); readyListeners.clear() },
    loadPolicy,
    refreshAccess() {
      if (state.policy && !disposed) publish({ policy: effectivePolicy(state.policy, isSignedIn()) })
    },
    upload,
    setEngine(engine) {
      if (engine === 'local' || engine === 'aps') publish({ engine })
    },
    clearError() {
      if (state.busy || disposed) return
      if (state.error !== null || state.phase === 'failed' || state.phase === 'ready') {
        publish({ error: null, phase: 'idle', fileName: null })
      }
    },
    cancel() { preparing = false; sequence += 1; publish({ busy: false, phase: 'idle', error: null, fileName: null }) },
  }
}

export default createDrawingUploadController
