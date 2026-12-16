export const DEFAULT_FETCH_TIMEOUT_MS = 15000
export const DEFAULT_MUTATION_TIMEOUT_MS = 30000

export class FetchTimeoutError extends Error {
  constructor(timeoutMs) {
    super(`The service did not respond within ${timeoutMs} ms.`)
    this.name = 'FetchTimeoutError'
    this.timeoutMs = timeoutMs
  }
}

export function isNoAccessError(errorOrStatus) {
  const status = typeof errorOrStatus === 'number'
    ? errorOrStatus
    : Number(errorOrStatus?.status)
  return status === 401 || status === 403
}

export async function fetchWithBudget(fetchImpl, input, init = {}, timeoutMs = 5000) {
  const safeInit = init || {}
  const budgetMs = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : 5000
  const controller = new AbortController()
  const upstream = safeInit.signal
  let timedOut = false
  const abortFromUpstream = () => controller.abort(upstream?.reason)
  if (upstream?.aborted) abortFromUpstream()
  else upstream?.addEventListener('abort', abortFromUpstream, { once: true })
  let timer
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(() => {
      timedOut = true
      controller.abort()
      reject(new FetchTimeoutError(budgetMs))
    }, budgetMs)
  })
  try {
    const request = Promise.resolve(fetchImpl(input, { ...safeInit, signal: controller.signal }))
    request.catch(() => {})
    return await Promise.race([request, timeoutPromise])
  } catch (error) {
    if (timedOut) throw new FetchTimeoutError(budgetMs)
    throw error
  } finally {
    clearTimeout(timer)
    upstream?.removeEventListener('abort', abortFromUpstream)
  }
}

// Tracks one active request per scope (for example orgId or projectId),
// aborting any superseded in-flight request and dropping late responses whose
// generation or captured scope no longer matches.
export function createRequestGuard() {
  let generation = 0
  let currentScope = undefined
  let activeController = null
  return {
    begin(scope = undefined) {
      generation += 1
      currentScope = scope
      activeController?.abort()
      const controller = new AbortController()
      activeController = controller
      const requestGeneration = generation
      const capturedScope = scope
      return {
        generation: requestGeneration,
        scope: capturedScope,
        signal: controller.signal,
        isCurrent: () => (
          generation === requestGeneration
          && Object.is(currentScope, capturedScope)
          && !controller.signal.aborted
        ),
      }
    },
    invalidate(nextScope = undefined) {
      generation += 1
      currentScope = nextScope
      activeController?.abort()
      activeController = null
    },
    abort() {
      generation += 1
      activeController?.abort()
      activeController = null
    },
  }
}

// Resolves a list view into one of five distinct states with one action each
// ('loading' | 'no-access' | 'failed' | 'filtered' | 'empty'), or null when
// items are ready to render. A failed or denied load never falls back to empty.
export function describeListState({
  noun = 'items',
  loading = false,
  loaded = true,
  error = null,
  errorStatus = null,
  noAccess = false,
  totalCount = 0,
  visibleCount = totalCount,
  filtered = false,
  sentences = {},
  actions = {},
} = {}) {
  const hasError = Boolean(error)
  const denied = Boolean(noAccess) || isNoAccessError(errorStatus) || isNoAccessError(error)
  if (loading && visibleCount === 0) {
    return {
      kind: 'loading',
      role: 'status',
      sentence: sentences.loading || `Loading ${noun}...`,
      actionLabel: actions.loading || 'Cancel',
    }
  }
  if (denied && visibleCount === 0) {
    return {
      kind: 'no-access',
      role: 'alert',
      sentence: sentences.noAccess || `You do not have access to ${noun} here.`,
      actionLabel: actions.noAccess || 'Sign in again',
    }
  }
  if (hasError && visibleCount === 0) {
    return {
      kind: 'failed',
      role: 'alert',
      sentence: sentences.failed || `Could not load ${noun}. Try again.`,
      actionLabel: actions.failed || 'Retry',
    }
  }
  if ((filtered || totalCount > 0) && visibleCount === 0) {
    return {
      kind: 'filtered',
      role: 'status',
      sentence: sentences.filtered || `No ${noun} match your current filter.`,
      actionLabel: actions.filtered || 'Clear filter',
    }
  }
  if (loaded && totalCount === 0 && visibleCount === 0) {
    return {
      kind: 'empty',
      role: 'status',
      sentence: sentences.empty || `No ${noun} yet.`,
      actionLabel: actions.empty || `Add ${noun}`,
    }
  }
  return null
}
