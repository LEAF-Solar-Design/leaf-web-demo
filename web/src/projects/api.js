// Project-lifecycle transport (cards B-U1..B-U6) — the ONLY module that talks
// to platform/api.py's `/api/projects/{id}/...` lifecycle routes.
//
// IDENTITY CONTRACT (platform/api.py `_get_lifecycle_actor`, deps.py:100-160):
// every lifecycle route resolves an actor from three request headers.
//   Authorization: Bearer <jwt>   — the only thing that counts under
//                                   LEAF_AUTH_LIVE=1; the two below are ignored.
//   X-Org-Id                      — REQUIRED with auth off, else 400.
//   X-Actor-Binding-Id            — REQUIRED with auth off, else 400.
// Both dev-seam headers are sent whenever a value exists: harmless under live
// auth (the server discards them). The bearer alone is what made the previous
// revision 400 on every call.
//
// HONEST LIMIT, do not paper over it: nothing in the browser can learn its own
// actor binding id - no route echoes one - so X-Actor-Binding-Id is absent in
// practice and the lifecycle routes are reachable only under LEAF_AUTH_LIVE=1,
// where the server derives the binding from the verified subject and ignores
// these headers. With auth off the routes answer 400 and the panel says so.
// The viewer's identity comes back in the snapshot's `viewer` field, which is
// why no client-side binding store is consulted for authority any more.
//
// X-Org-Id reads the same localStorage key as web/src/api.js orgHeaders()
// (`leaf.org_id`, WORKSPACE_ORG_KEY in controllers/workspace/
// createWorkspaceController.js) so there is one org of record, not two.
//
// EVERY id that reaches a URL path is validated as a UUID here before the
// fetch, and every mutation carries a fresh Idempotency-Key. Failures surface
// as plain-English messages that survive errorHumanize.js verbatim — a 403 must
// not be laundered into "temporary problem, try again", which is a lie the
// caller will retry forever.
import { config, noteUnauthorized } from '../api.js'
import { DEFAULT_FETCH_TIMEOUT_MS, fetchWithBudget } from '../fetchBudget.js'
import { WORKSPACE_ORG_KEY } from '../controllers/workspace/createWorkspaceController.js'
import { readActiveScope } from '../auth/activeScope.js'
import { serviceState, serviceHeaders, serviceRequestAuthority } from '../lib/serviceAuthSession.js'

const AUTH_KEY = 'leaf.jwt'
// The actor's platform identity binding. platform/api.py has NO
// binding-by-email lookup route (see web/e2e/lifecycle.spec.mjs:40-43), so the
// binding id is the only actor handle the demo seam can present.
export const ACTOR_BINDING_KEY = 'leaf.actor_binding_id'

const UUID_SHAPE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

// The server's exact role vocabulary (platform/project_lifecycle.py
// PROJECT_ROLES). Note `read_only`, NOT the UI's `read-only`: the two spellings
// are translated in useProjectLifecycle.js, and this set is the wire side.
export const API_ROLES = new Set(['owner', 'editor', 'reviewer', 'read_only'])

function readStored(key) {
  try { return localStorage.getItem(key) || null } catch { return null }
}

export function getStoredActorBindingId() {
  if (serviceState().mode) return null
  return readStored(ACTOR_BINDING_KEY)
}

export function setStoredActorBindingId(id) {
  if (serviceState().mode) return
  try {
    if (id) localStorage.setItem(ACTOR_BINDING_KEY, id)
    else localStorage.removeItem(ACTOR_BINDING_KEY)
  } catch { /* lifecycle identity persistence is best effort */ }
}

// Fails closed on a malformed id rather than letting it reach a URL path,
// where it would come back as an opaque 422 with no hint of which id was bad.
function requireUuid(value, label) {
  const id = String(value ?? '').trim()
  if (!UUID_SHAPE.test(id)) {
    const e = new Error(`That ${label} is not a valid id, so nothing was sent.`)
    e.status = 0
    e.invalidField = label
    throw e
  }
  return id
}

// Read at call time (not module load) so a sign-in mid-session is picked up.
function identityHeaders(orgId) {
  const service = serviceState()
  if (service.mode) {
    return { ...serviceHeaders(config.apiBase), ...(service.identity?.org_id ? { 'X-Org-Id': service.identity.org_id } : {}) }
  }
  const headers = {}
  const tok = readStored(AUTH_KEY)
  if (tok) headers.Authorization = `Bearer ${tok}`
  const org = orgId || readStored(WORKSPACE_ORG_KEY)
  if (org) headers['X-Org-Id'] = org
  const binding = readStored(ACTOR_BINDING_KEY)
  if (binding) headers['X-Actor-Binding-Id'] = binding
  return headers
}

// Fresh per call — a retried submit must never collide with an id already
// used, which would replay the wrong receipt instead of acting anew.
function idempotencyKey() {
  const uuid = globalThis.crypto?.randomUUID?.()
  return uuid || `k-${Date.now()}-${Math.random().toString(16).slice(2)}`
}

// Status -> a plain-English sentence. Deliberately free of an HTTP verb, an
// /api/ path, and a "-> NNN" arrow so errorHumanize.js's isPlainEnglish()
// passes it through instead of collapsing it to the generic service line.
// The server's own `detail` wins when it is already a plain sentence, because
// it is more specific than anything this table can say.
const STATUS_MESSAGE = {
  400: 'Project lifecycle needs a signed-in identity: this deployment is running with live auth off, so membership, clone, export and reset are unavailable here.',
  401: 'Your session is not signed in for this project any more.',
  403: 'You do not have permission to do that in this project.',
  404: 'That project is no longer available to you.',
  409: 'That change collided with another update. Reload the project and try again.',
  422: 'Some of that input was not accepted.',
}

function detailOf(body) {
  const detail = body?.detail
  if (typeof detail !== 'string') return null
  const text = detail.trim()
  if (!text || text.length > 160) return null
  // Never promote a raw transport/path/status string into the message.
  if (/\/api\/|->\s*\d{3}\b|[{}<>]/.test(text)) return null
  return text
}

async function request(path, opts = {}) {
  const { responseType, expectedScope, timeoutMs, ...options } = opts
  if (expectedScope !== undefined && readActiveScope() !== expectedScope) {
    throw new Error('Your account changed. Open the project again.')
  }
  const headers = { ...(options.headers || {}), ...identityHeaders(options.orgId) }
  const { orgId: _ignored, ...init } = options
  const serviceAuthority = serviceRequestAuthority()
  const res = timeoutMs == null
    ? await fetch(`${config.apiBase}${path}`, { ...init, headers })
    : await fetchWithBudget(fetch, `${config.apiBase}${path}`, { ...init, headers }, timeoutMs)
  if (res.status === 401) noteUnauthorized(res, path, headers.Authorization, { serviceAuthority })
  if (!res.ok) {
    let body = null
    try { body = await res.clone().json() } catch { /* non-JSON error body */ }
    const message =
      detailOf(body)
      || STATUS_MESSAGE[res.status]
      || 'That project action did not go through. Nothing changed.'
    const e = new Error(message)
    e.status = res.status // callers gate on status without string-matching
    e.body = body
    // Kept OFF `message`/`error` on purpose: errorHumanize.js reads only those
    // two, so the raw route stays available for logs without ever reaching a user.
    e.transport = `${init.method || 'GET'} ${path}`
    throw e
  }
  if (res.status === 204) return {}
  if (responseType === 'blob') return res.blob()
  return res.json()
}

export function listProjectPhotos(projectId, { cursor, signal, expectedScope } = {}) {
  const id = requireUuid(projectId, 'project')
  return request(`/api/projects/${id}/materials${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`, { signal, expectedScope })
}

export function uploadProjectPhoto(projectId, file, { signal, expectedScope } = {}) {
  const id = requireUuid(projectId, 'project')
  if (!file || !file.size || file.size > 16 * 1024 * 1024) throw new Error('Choose a photo smaller than 16 MB.')
  return request(`/api/projects/${id}/materials/images?filename=${encodeURIComponent(file.name)}`, {
    method: 'POST', body: file, headers: { 'Content-Type': file.type || 'application/octet-stream' }, signal, expectedScope,
  })
}

export function readProjectPhotoPreview(projectId, materialId, { signal, expectedScope } = {}) {
  const id = requireUuid(projectId, 'project')
  const material = requireUuid(materialId, 'photo')
  return request(`/api/projects/${id}/materials/${material}/content?variant=preview`, {
    signal, expectedScope, responseType: 'blob', cache: 'no-store',
  })
}

export function listProjectReferences(projectId, { cursor, signal, expectedScope } = {}) {
  const id = requireUuid(projectId, 'project')
  const after = cursor ? requireUuid(cursor, 'reference cursor') : null
  return request(`/api/projects/${id}/reference-files${after ? `?cursor=${encodeURIComponent(after)}` : ''}`, {
    signal, expectedScope, cache: 'no-store',
  })
}

export function uploadProjectReference(projectId, file, { signal, expectedScope } = {}) {
  const id = requireUuid(projectId, 'project')
  const name = String(file?.name || '').toLowerCase()
  const extension = name.endsWith('.jsonl.gz') ? 'jsonl.gz' : name.split('.').pop()
  const mediaType = { mov: 'video/quicktime', txt: 'text/plain', json: 'application/json', 'jsonl.gz': 'application/gzip' }[extension]
  const maximum = ['mov', 'jsonl.gz'].includes(extension) ? 64 * 1024 * 1024 : 8 * 1024 * 1024
  if (!mediaType || !file?.size || file.size > maximum) {
    throw new Error('Choose an original MOV or gzip JSONL up to 64 MiB, or UTF-8 TXT/JSON up to 8 MiB.')
  }
  const declaredType = file.type?.split(';')[0].toLowerCase()
  const gzipAlias = extension === 'jsonl.gz' && declaredType === 'application/x-gzip'
  if (file.type && file.type !== 'application/octet-stream' && declaredType !== mediaType && !gzipAlias) {
    throw new Error('The file extension and content type must agree (MOV, UTF-8 TXT/JSON or gzip JSONL).')
  }
  return request(`/api/projects/${id}/reference-files?filename=${encodeURIComponent(file.name)}`, {
    method: 'POST', body: file, headers: { 'Content-Type': mediaType }, signal, expectedScope,
  })
}

export function readProjectReferenceOriginal(projectId, materialId, { signal, expectedScope } = {}) {
  const id = requireUuid(projectId, 'project')
  const material = requireUuid(materialId, 'reference')
  return request(`/api/projects/${id}/reference-files/${material}/content`, {
    signal, expectedScope, responseType: 'blob', cache: 'no-store',
  })
}

export async function registerProjectArloInput(projectId, materialId, { orgId, key, signal, expectedScope }) {
  const project = requireUuid(projectId, 'project')
  const material = requireUuid(materialId, 'reference')
  const org = requireUuid(orgId, 'organization')
  const result = await request(`/api/projects/${project}/reference-files/${material}/arlo-input`, {
    method: 'POST', orgId: org, signal, expectedScope,
    headers: { 'Idempotency-Key': key },
  })
  requireUuid(result?.input_version_id, 'ARLO input version')
  return result
}

function mutation(method, body) {
  const opts = {
    method,
    headers: { 'Idempotency-Key': idempotencyKey() },
  }
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json'
    opts.body = JSON.stringify(body)
  }
  return opts
}

export function readProjectArloInput(projectId, inputId, { orgId, signal, expectedScope } = {}) {
  const project = requireUuid(projectId, 'project')
  const input = requireUuid(inputId, 'ARLO input version')
  return request(`/api/projects/${project}/arlo-inputs/${input}`, { orgId, signal, expectedScope, cache: 'no-store' })
}

export function activateProjectArloInput(projectId, originalId, inputId, { orgId, signal, expectedScope } = {}) {
  const project = requireUuid(projectId, 'project')
  const original = requireUuid(originalId, 'original ARLO input')
  const input = requireUuid(inputId, 'ARLO input version')
  const org = requireUuid(orgId, 'organization')
  return request(`/api/projects/${project}/arlo-inputs/${original}/activate`, {
    ...mutation('POST', { input_version_id: input }), orgId: org, signal, expectedScope,
  })
}

export function reviseProjectArloInput(projectId, inputId, patch, { orgId, key, signal, expectedScope } = {}) {
  const project = requireUuid(projectId, 'project')
  const input = requireUuid(inputId, 'ARLO input version')
  const opts = mutation('POST', { patch })
  if (key) opts.headers['Idempotency-Key'] = key
  // Match only submitted fields and the rules in arlo_lab._patch_constraints.
  // Capture the serialized patch so later caller edits cannot widen this allowlist.
  const messages = new Set()
  for (const [group, fields] of Object.entries(JSON.parse(opts.body).patch || {})) {
    if (!['requirements', 'budget'].includes(group) || !fields || typeof fields !== 'object' || Array.isArray(fields)) continue
    for (const name of Object.keys(fields)) {
      if (!/^[a-z][a-z0-9_]*$/.test(name)) continue
      const label = `${group}.${name}`
      const positive = group === 'budget' || ['diameter_m', 'max_support_span_m'].includes(name)
      for (const rule of ['is not an editable numeric constraint.', 'must be a finite number.',
        positive ? 'must be greater than zero.' : 'must be nonnegative.',
        ...(group === 'budget' && name !== 'timeout_seconds' ? ['must be a whole number.'] : [])]) {
        const text = `${label} ${rule}`
        if (text.length <= 160) messages.add(text)
      }
    }
  }
  return request(`/api/projects/${project}/arlo-inputs/${input}/revisions`, { ...opts, orgId, signal, expectedScope }).catch(error => {
    const structured = error.body?.error
    if (error.status === 422 && !detailOf(error.body) && structured?.error_code === 'BAD_PARAMS'
        && messages.has(structured.message)) error.message = structured.message
    throw error
  })
}

export function restoreProjectArloInput(projectId, inputId, { orgId, key, signal, expectedScope } = {}) {
  const project = requireUuid(projectId, 'project')
  const input = requireUuid(inputId, 'ARLO input version')
  const opts = mutation('POST')
  if (key) opts.headers['Idempotency-Key'] = key
  return request(`/api/projects/${project}/arlo-inputs/${input}/restore`, { ...opts, orgId, signal, expectedScope })
}

// POST /api/projects/blank {name} -> {project:{project_id,name,status,profile},
// receipt, replayed}. The idempotent blank-browser-entry factory
// (platform/project_lifecycle.py create_blank_project) and the ONE project
// creation route this surface uses. The generic /api/projects
// (get_or_create_project) mints no lifecycle receipt; it DOES now write the
// creator's membership binding under live auth, so a project made through it is
// no longer invisible to the routes below, but it is still receipt-less.
export async function createBlankProject(name, orgId) {
  const trimmed = String(name ?? '').trim()
  if (!trimmed) throw new Error('A project needs a name before it can be created.')
  const data = await request('/api/projects/blank', { ...mutation('POST', { name: trimmed }), orgId })
  return data.project
}

// GET /api/orgs/{id}/identities returns existing organization bindings.
export async function getOrgIdentities(orgId, { signal } = {}) {
  const id = requireUuid(orgId, 'organization')
  return request(`/api/orgs/${id}/identities`, { orgId: id, signal, timeoutMs: DEFAULT_FETCH_TIMEOUT_MS })
}

export function createOrgInvitation(orgId, label) {
  const id = requireUuid(orgId, 'organization')
  return request(`/api/orgs/${id}/invitations`, {
    ...mutation('POST', { label: String(label ?? '').trim() || undefined }), orgId: id,
  })
}

export function listOrgInvitations(orgId, { signal } = {}) {
  const id = requireUuid(orgId, 'organization')
  return request(`/api/orgs/${id}/invitations`, { orgId: id, signal, timeoutMs: DEFAULT_FETCH_TIMEOUT_MS })
}

export function revokeOrgInvitation(orgId, invitationId) {
  const id = requireUuid(orgId, 'organization')
  const invitation = requireUuid(invitationId, 'invitation')
  return request(`/api/orgs/${id}/invitations/${invitation}`, { ...mutation('DELETE'), orgId: id })
}

export function acceptOrgInvitation(token) {
  return request('/api/invitations/accept', mutation('POST', { token }))
}

// PUT an owner-entered label on an existing organization binding.
export async function setIdentityDisplayName(orgId, bindingId, displayName) {
  const org = requireUuid(orgId, 'organization')
  const binding = requireUuid(bindingId, 'member binding')
  const trimmed = String(displayName ?? '').trim()
  if (Array.from(trimmed).length > 100) {
    throw new Error('A display name can be at most 100 characters.')
  }
  const display_name = trimmed || null
  return request(`/api/orgs/${org}/identities/${binding}/label`, {
    ...mutation('PUT', { display_name }), orgId: org,
  })
}

// GET /api/projects/{id}/lifecycle -> {project, members, files, receipts}.
// The single read every lifecycle component is fed from; see
// useProjectLifecycle.js for the one-fetch/refetch-after-mutation contract.
export async function getProjectLifecycle(projectId, { signal } = {}) {
  const id = requireUuid(projectId, 'project')
  return request(`/api/projects/${id}/lifecycle`, { signal, timeoutMs: DEFAULT_FETCH_TIMEOUT_MS })
}

// POST /api/projects/{id}/members {binding_id, role} -> {member, receipt}.
// Also the ROLE-CHANGE route: platform/project_lifecycle.py:496-503 updates the
// role in place when that binding is already an active member, so an invite of
// an existing member with a new role IS the demotion/promotion. There is no
// separate PATCH route to call.
export async function inviteMember(projectId, bindingId, role) {
  const id = requireUuid(projectId, 'project')
  const binding = requireUuid(bindingId, 'member binding')
  if (!API_ROLES.has(role)) {
    throw new Error('Pick one of owner, editor, reviewer, or read-only for that member.')
  }
  return request(`/api/projects/${id}/members`, mutation('POST', { binding_id: binding, role }))
}

// DELETE /api/projects/{id}/members/{membership_id} -> {member, receipt}.
export async function revokeMember(projectId, membershipId) {
  const id = requireUuid(projectId, 'project')
  const membership = requireUuid(membershipId, 'membership')
  return request(`/api/projects/${id}/members/${membership}`, mutation('DELETE'))
}

// POST /api/projects/{id}/clone {name} -> {project, source_project_id,
// copied_file_count, receipt}. The clone is a NEW project the caller is bound
// to; the response's `project` is the server's answer to "what did you create".
export async function cloneProject(projectId, name) {
  const id = requireUuid(projectId, 'project')
  const trimmed = String(name ?? '').trim()
  if (!trimmed) throw new Error('A clone needs a name before it can be created.')
  return request(`/api/projects/${id}/clone`, mutation('POST', { name: trimmed }))
}

// POST /api/projects/{id}/rename {name} -> {project_id, status, name,
// previous_name, receipt, replayed}. The project keeps its id and everything in
// it; a name another live project holds is refused with 409 and nothing changes.
export async function renameProject(projectId, name) {
  const id = requireUuid(projectId, 'project')
  const trimmed = String(name ?? '').trim()
  if (!trimmed) throw new Error('A project needs a name before it can be renamed.')
  return request(`/api/projects/${id}/rename`, mutation('POST', { name: trimmed }))
}

// POST /api/projects/{id}/export -> {export, export_sha256, file_count,
// member_count, receipt}. `export` is the sanitized artifact itself
// (leaf.project-export.v1), already stripped of draft/working state server-side.
// `signal` is honored so a caller's own timeout bound (ExportDialog's
// ExportTimeoutError) actually cancels the in-flight request instead of leaving
// it running behind a dismissed dialog.
export async function exportProject(projectId, { signal } = {}) {
  const id = requireUuid(projectId, 'project')
  return request(`/api/projects/${id}/export`, { ...mutation('POST'), signal })
}

// POST /api/projects/{id}/reset -> {..., receipt}. Deletes every file; the
// project, its members, and its receipt history survive. TERMINAL: the server
// mints no restore token, so no undo affordance may be offered for it.
export async function resetProject(projectId) {
  const id = requireUuid(projectId, 'project')
  return request(`/api/projects/${id}/reset`, mutation('POST'))
}

export async function archiveProject(projectId, key) {
  const id = requireUuid(projectId, 'project')
  const opts = mutation('POST')
  if (key) opts.headers['Idempotency-Key'] = key
  return request(`/api/projects/${id}/archive`, opts)
}

export async function restoreProject(projectId, key) {
  const id = requireUuid(projectId, 'project')
  const opts = mutation('POST')
  if (key) opts.headers['Idempotency-Key'] = key
  return request(`/api/projects/${id}/restore`, opts)
}

// DELETE is permanent and only accepted for an archived project.
export async function deleteProject(projectId, { confirmName }, key) {
  const id = requireUuid(projectId, 'project')
  const opts = mutation('DELETE', { confirm_name: confirmName })
  if (key) opts.headers['Idempotency-Key'] = key
  return request(`/api/projects/${id}`, opts)
}
