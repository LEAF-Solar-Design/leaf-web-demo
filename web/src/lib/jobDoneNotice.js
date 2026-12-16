// Standard NOT-04: report completed user-started jobs when the user looked away.
// While document.visibilityState is 'hidden', terminal completions prefix the
// tab title ("Done: " or "Failed: ") and are remembered (bounded to 50). On
// return to 'visible', the title is restored and one toast is pushed through
// the shared notificationBus with an Open action that focuses the job in JobRail.
// Visible-tab completions return false so existing callers behave unchanged.
import { notificationBus } from './notifications.js'

export const MAX_REMEMBERED_JOBS = 50

export const TITLE_PREFIX = Object.freeze({
  done: 'Done: ',
  failed: 'Failed: ',
})

const SUCCEEDED_STATUSES = new Set(['succeeded', 'complete', 'completed', 'done'])
const FAILED_STATUSES = new Set(['failed', 'error'])
const CANCELLED_STATUSES = new Set(['cancelled', 'canceled'])

function defaultDocument() {
  return typeof document !== 'undefined' ? document : null
}

/** Normalizes broker/build terminal status strings to the NOT-04 outcome set. */
export function normalizeJobOutcome(status) {
  if (typeof status !== 'string') return null
  const normalized = status.trim().toLowerCase()
  if (SUCCEEDED_STATUSES.has(normalized)) return 'succeeded'
  if (FAILED_STATUSES.has(normalized)) return 'failed'
  if (CANCELLED_STATUSES.has(normalized)) return 'cancelled'
  return null
}

/** Formats one or more finished jobs into a single toast payload. */
export function formatJobDoneToast(jobs) {
  if (!Array.isArray(jobs) || jobs.length === 0) return null
  const latest = jobs[jobs.length - 1]
  const focusJobId = latest?.id ?? null
  if (jobs.length === 1) {
    const label = typeof latest.name === 'string' && latest.name.trim() ? latest.name.trim() : 'Job'
    const outcome = latest.outcome || 'succeeded'
    const kind = outcome === 'failed' ? 'error' : outcome === 'cancelled' ? 'warn' : 'success'
    return { text: `${label} ${outcome}`, kind, focusJobId }
  }
  const hasFailed = jobs.some((job) => job.outcome === 'failed')
  const hasCancelled = jobs.some((job) => job.outcome === 'cancelled')
  const kind = hasFailed ? 'error' : hasCancelled ? 'warn' : 'success'
  return { text: `${jobs.length} jobs finished`, kind, focusJobId }
}

/**
 * Reveals JobRail if collapsed or inside a hidden Studio sidebar, then focuses
 * the matching job row (or the rail itself if the row is not yet mounted).
 */
export function focusJobInRail(jobId = null, doc = defaultDocument()) {
  if (!doc || typeof doc.querySelector !== 'function') return false

  const focusTarget = () => {
    const rail = doc.querySelector('aside.rail')
    if (!rail) return false
    let target = null
    if (jobId != null && String(jobId).length > 0) {
      const wanted = String(jobId)
      const cards = rail.querySelectorAll('[data-job-id]')
      for (const card of cards) {
        if (card.getAttribute('data-job-id') === wanted) {
          target = card.querySelector('button.rail-row, button, .rail-row') || card
          break
        }
      }
    }
    if (!target) {
      target = rail.querySelector('button.rail-row, .rail-row') || rail
    }
    if (target.tagName !== 'BUTTON' && !target.hasAttribute('tabindex')) {
      target.setAttribute('tabindex', '-1')
    }
    target.scrollIntoView?.({ block: 'nearest' })
    target.focus?.()
    return true
  }

  let revealed = false
  const studioPanel = doc.getElementById?.('project-workspace-activity')
  if (studioPanel?.hidden) {
    const toggle = doc.querySelector('button[aria-controls="project-workspace-activity"][aria-expanded="false"]')
    if (toggle && typeof toggle.click === 'function') {
      toggle.click()
      revealed = true
    }
  }
  const expandSpine = doc.querySelector('aside.rail[data-spine="true"] .spine-expand')
  if (expandSpine && typeof expandSpine.click === 'function') {
    expandSpine.click()
    revealed = true
  }

  if (revealed) {
    setTimeout(() => { focusTarget() }, 0)
    return true
  }
  return focusTarget()
}

function addBounded(set, value, cap) {
  if (set.has(value)) return
  while (set.size >= cap) {
    const oldest = set.values().next().value
    set.delete(oldest)
  }
  set.add(value)
}

/**
 * Tracks terminal job completions while the tab is hidden, signals via the tab
 * title, and flushes one collapsed toast on return to visible.
 */
export function createJobDoneNotice({
  doc = defaultDocument(),
  notify = (notice) => notificationBus.push(notice),
  onOpenJob = null,
  maxRemembered = MAX_REMEMBERED_JOBS,
} = {}) {
  const cap = Number.isInteger(maxRemembered) && maxRemembered > 0
    ? Math.min(maxRemembered, MAX_REMEMBERED_JOBS)
    : MAX_REMEMBERED_JOBS

  const pending = []
  const trackedIds = new Set()
  const notifiedIds = new Set()
  let baseTitle = null
  let appliedTitle = null
  let disposed = false

  function applyTitle() {
    if (!doc || pending.length === 0) return
    if (baseTitle === null) {
      baseTitle = typeof doc.title === 'string' ? doc.title : ''
    }
    const prefix = pending.some((job) => job.outcome === 'failed')
      ? TITLE_PREFIX.failed
      : TITLE_PREFIX.done
    appliedTitle = `${prefix}${baseTitle}`
    doc.title = appliedTitle
  }

  function restoreTitle() {
    if (doc && baseTitle !== null && doc.title === appliedTitle) {
      doc.title = baseTitle
    }
    baseTitle = null
    appliedTitle = null
  }

  function flush() {
    if (disposed || pending.length === 0) return false
    const batch = pending.splice(0)
    restoreTitle()
    const formatted = formatJobDoneToast(batch)
    if (!formatted) return false
    const onClick = () => {
      if (typeof onOpenJob === 'function') onOpenJob(formatted.focusJobId, batch)
      focusJobInRail(formatted.focusJobId, doc)
    }
    notify({
      text: formatted.text,
      kind: formatted.kind,
      action: { label: 'Open', onClick },
    })
    return true
  }

  const onVisibilityChange = () => {
    if (doc?.visibilityState === 'visible') flush()
  }

  if (doc && typeof doc.addEventListener === 'function') {
    doc.addEventListener('visibilitychange', onVisibilityChange)
  }

  return {
    /** Marks a job id as started by the current user (bounded to cap). */
    trackJob(id) {
      if (disposed || id == null || String(id).length === 0) return
      addBounded(trackedIds, String(id), cap)
    },

    /**
     * Records a terminal job completion. Returns true if deferred for return
     * (tab was hidden), or false if visible or non-terminal so callers keep
     * their visible-tab behavior unchanged.
     */
    recordCompletion({ id = null, name = 'Job', status } = {}) {
      if (disposed) return false
      const outcome = normalizeJobOutcome(status)
      if (!outcome) return false
      const key = id != null && String(id).length > 0 ? String(id) : null
      if (key) trackedIds.delete(key)
      if (!doc || doc.visibilityState !== 'hidden') {
        if (key) addBounded(notifiedIds, key, cap)
        return false
      }
      if (key && notifiedIds.has(key)) return true
      if (key) addBounded(notifiedIds, key, cap)
      const label = typeof name === 'string' && name.trim() ? name.trim() : 'Job'
      if (pending.length >= cap) pending.shift()
      pending.push({ id: key, name: label, outcome })
      applyTitle()
      return true
    },

    /** Observes an updated jobs list for any tracked user-started jobs that reached terminal state. */
    observeJobs(jobs) {
      if (disposed || !Array.isArray(jobs) || trackedIds.size === 0) return 0
      let count = 0
      for (const job of jobs) {
        const rawId = job?.job_id ?? job?.id
        if (rawId == null || String(rawId).length === 0) continue
        const key = String(rawId)
        if (!trackedIds.has(key)) continue
        const outcome = normalizeJobOutcome(job.status ?? job.state)
        if (!outcome) continue
        const name = job.tool || job.title || job.name || 'Job'
        if (this.recordCompletion({ id: key, name, status: outcome })) count += 1
      }
      return count
    },

    /** Number of hidden completions currently queued for return. */
    pendingCount() {
      return pending.length
    },

    /** Clears queued completions and restores title without removing listeners. */
    clear() {
      pending.length = 0
      trackedIds.clear()
      notifiedIds.clear()
      restoreTitle()
    },

    /** Restores title, clears state, and removes the visibilitychange listener. */
    dispose() {
      if (disposed) return
      disposed = true
      pending.length = 0
      trackedIds.clear()
      notifiedIds.clear()
      restoreTitle()
      if (doc && typeof doc.removeEventListener === 'function') {
        doc.removeEventListener('visibilitychange', onVisibilityChange)
      }
    },
  }
}
