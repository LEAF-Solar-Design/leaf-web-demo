import { ensureSession, normalizeScope } from '../converse.js'
import { readActiveScope, subscribeActiveScope } from '../auth/activeScope.js'
import { subscribeBeforeLogout } from '../auth.js'

const MAX_CACHED_SESSIONS = 100
let cache = { scope: null, sessions: null }

export function rememberLoadedSessions(sessions, scope = readActiveScope()) {
  if (!scope || !Array.isArray(sessions)) return
  const seen = new Set()
  const bounded = []
  for (const row of sessions) {
    const id = row?.id || row?.session_id
    if (!id || seen.has(id)) continue
    seen.add(id)
    bounded.push(row)
    if (bounded.length >= MAX_CACHED_SESSIONS) break
  }
  cache = { scope, sessions: bounded }
}

export function getLoadedSessions(scope = readActiveScope()) {
  if (!scope || cache.scope !== scope || !Array.isArray(cache.sessions)) return null
  return cache.sessions
}

export function clearLoadedSessions() {
  cache = { scope: null, sessions: null }
}

subscribeBeforeLogout(() => {
  clearLoadedSessions()
})
subscribeActiveScope(() => {
  clearLoadedSessions()
})

// Shared resume handler used by both ConversationList clicks and workspace
// search selection (click or Enter). Attaches idempotently via ensureSession
// before invoking the caller's onResume callback.
export async function resumeConversationRow(row, onResume, { isCurrent = () => true } = {}) {
  if (!row || !row.id) return { ok: false, error: 'Resume failed.' }
  const scope = normalizeScope(row.scope)
  const drawingId = row.drawing_id ?? (scope?.kind === 'drawing' ? scope.handle : null)
  const hasLegacyScopeIdentity =
    scope?.kind === 'project' || (scope?.kind === 'entity' && scope.drawingId)
  if (!drawingId && !hasLegacyScopeIdentity) {
    return { ok: false, error: 'Resume failed.' }
  }
  const attached = drawingId
    ? await ensureSession(drawingId, row.project_id ?? null)
    : await ensureSession(scope)
  if (!isCurrent()) return { ok: false, stale: true }
  if (attached?.session_id !== row.id) {
    return { ok: false, error: 'Resume failed.' }
  }
  onResume?.(row.id, {
    scope: row.scope,
    afterSeq: Number(row.last_seq) || 0,
  })
  return { ok: true }
}
