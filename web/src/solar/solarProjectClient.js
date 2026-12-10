import { createRunSubmissionRequest, projectSolarIntentExtras, projectSolarRequestExtras } from '../runIntent.js'
import { CAD_SYNC_SUFFIX, cadSyncForm, hasSyncablePlan } from '../cadedit/projectCadSync.js'
import { consumeProjectCheckoutAuthReclaim } from '../checkoutIdentity.js'
import { createSolarDrawingBinding, sameSolarDrawingBinding, sameSolarCheckoutBinding } from './solarDrawingBinding.js'
import { engineeringTotalsPath, createEngineeringTotalsRecord, parseEngineeringTotalsRecord } from './projectReconciliation.js'

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const HEX = /^[0-9a-f]{64}$/
const DIGEST = /^sha256:[0-9a-f]{64}$/
const TOOL = /^[a-z0-9][a-z0-9-]{0,127}$/
const CAPABILITY = /^lco1\.[0-9a-f]{64}$/
const CONTAINS_CAPABILITY = /lco1\.[0-9a-f]{64}/
// A server reason is a closed code; anything else (prose, a dot, a capability) reads as HTTP_ERROR.
const REASON = /^[A-Za-z][A-Za-z0-9_]{0,127}$/
const MAX_RESPONSE_DEPTH = 128
const MAX_BODY = 262144
const ESTIMATE_CARD_FIELDS = new Set(['schema', 'label', 'currency', 'version', 'rates',
  'as_of', 'cost_escalation', 'retainage', 'overhead_profit', 'overtime'])
const ESTIMATE_RATE_FIELDS = new Set(['line_id', 'unit', 'rate', 'start', 'end',
  'minimum_amount', 'minimum_semantics', 'price_basis', 'basis_unit', 'increment',
  'increment_semantics', 'tiers', 'tier_mode', 'tier_quantity_basis'])
const UTC_SECOND = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/
const MAX_ARTIFACT = 16777216
const REF_KEYS = ['organization_id', 'project_id', 'drawing_id', 'source_version_id',
  'source_intake_sha256', 'graph_sha256', 'artifact_id', 'media_type', 'filename',
  'byte_length', 'content_sha256', 'schema', 'download']
const SOLAREDGE_COUNTS = ['pdf_matrices', 'pdf_panels', 'matchable_grids', 'bridge_grids', 'frames',
  'matched_frames', 'group_strings', 'bridge_strings', 'strings', 'assigned_panels', 'unassigned_panels', 'partial_strings']
const edgeHash = (value) => typeof value === 'string' && value.length === 64 && HEX.test(value)
const local = (reason) => ({ ok: false, status: null, reason, envelope: null })
const utf8 = (value) => new TextEncoder().encode(value).byteLength
const plain = (value) => value !== null && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype
const assert = (condition) => { if (!condition) throw new TypeError('Invalid Solar request') }

function validSavedCablePage(data, binding, before, after, offset) {
  const page = data?.result
  if (page?.schema !== 'leaf.solar-project-saved-cable-length-comparison.v1' ||
      page.organization_id !== binding.organization_id || page.project_id !== binding.project_id ||
      page.drawing_id !== binding.drawing_id || page.offset !== offset) return false
  const source = (receipt, version) => receipt?.source_version_id === version &&
    edgeHash(receipt.source_intake_sha256) && edgeHash(receipt.graph_sha256)
  const { total_changes: total, next_offset: next, changes } = page
  const end = offset + 250
  if (!source(page.before, before) || !source(page.after, after) ||
      !Number.isSafeInteger(total) || total < 0 || next !== (end < total ? end : null) ||
      !Array.isArray(changes) || changes.length !== Math.max(0, Math.min(total, end) - offset)) return false
  const readable = (row) => row && ['feeder', 'start homerun', 'end homerun'].includes(row.route_kind) &&
    typeof row.schedule_label === 'string' && !!row.schedule_label &&
    Number.isFinite(row.length_ft) && row.length_ft >= 0
  const routes = new Set()
  return changes.every((row) => {
    if (typeof row?.route_id !== 'string' || !row.route_id || routes.has(row.route_id)) return false
    routes.add(row.route_id)
    if (row.change === 'added') return row.before === null && readable(row.after)
    if (row.change === 'removed') return readable(row.before) && row.after === null
    return row.change === 'changed' && readable(row.before) && readable(row.after) &&
      row.before.length_ft !== row.after.length_ft
  })
}

async function engineeringContentHash(content) {
  // Integrity is mandatory, including on browsers without SubtleCrypto.
  assert(typeof globalThis.crypto?.subtle?.digest === 'function')
  const bytes = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(content))
  assert(Object.prototype.toString.call(bytes) === '[object ArrayBuffer]' && bytes.byteLength === 32)
  return Array.from(new Uint8Array(bytes), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

function engineeringFile(file, path) {
  return plain(file) && typeof file.file_id === 'string' && UUID.test(file.file_id) &&
    file.path === path && file.media_type === 'application/json' && edgeHash(file.content_sha256) &&
    Number.isInteger(file.revision) && file.revision >= 1 && file.revision <= 2147483647
}

function copyJson(value, seen = new Set()) {
  if (value === null || typeof value === 'boolean' || typeof value === 'string') {
    assert(typeof value !== 'string' || !CONTAINS_CAPABILITY.test(value))
    return value
  }
  if (typeof value === 'number') { assert(Number.isFinite(value)); return Object.is(value, -0) ? 0 : value }
  assert((Array.isArray(value) || plain(value)) && !seen.has(value))
  seen.add(value)
  const keys = Reflect.ownKeys(value)
  const result = Array.isArray(value) ? [] : {}
  if (Array.isArray(value)) {
    assert(keys.length === value.length + 1)
    for (let i = 0; i < value.length; i += 1) {
      const descriptor = Object.getOwnPropertyDescriptor(value, String(i))
      assert(descriptor && Object.hasOwn(descriptor, 'value'))
      result.push(copyJson(descriptor.value, seen))
    }
  } else {
    assert(keys.every((key) => typeof key === 'string'))
    for (const key of keys.sort()) {
      assert(!/authorization|capability|bearer|access[_-]?token/i.test(key) && !CONTAINS_CAPABILITY.test(key))
      const descriptor = Object.getOwnPropertyDescriptor(value, key)
      assert(descriptor && Object.hasOwn(descriptor, 'value') && descriptor.enumerable)
      Object.defineProperty(result, key, { value: copyJson(descriptor.value, seen), enumerable: true })
    }
  }
  seen.delete(value)
  return Object.freeze(result)
}

function parameters(value, binding) {
  assert(plain(value))
  const copied = copyJson(value)
  assert(!Object.hasOwn(copied, 'drawing_id') || copied.drawing_id === binding.drawing_id)
  return copyJson({ ...copied, drawing_id: binding.drawing_id })
}

function matches(data, binding, version = true) {
  return data?.organization_id === binding.organization_id && data?.project_id === binding.project_id &&
    data?.drawing_id === binding.drawing_id && (!version || data?.input_version_id === binding.input_version_id)
}

function solarEdgeResult(data, binding, report = false) {
  if (!plain(data) || !matches(data, binding) ||
      data.schema !== (report ? 'leaf.solar-project-solaredge-report-result.v1' : 'leaf.solar-project-import-source.v1') ||
      data.kind !== (report ? 'solaredge-report' : 'solaredge-pdf') ||
      !['source_intake_sha256', 'graph_sha256'].every((key) => edgeHash(data[key])) ||
      typeof data.graph_project_id !== 'string' || !data.graph_project_id.trim() || data.graph_project_id.length > 255) return false
  const ref = data[report ? 'report' : 'source']
  if (!plain(ref) || Reflect.ownKeys(ref).length !== REF_KEYS.length || !REF_KEYS.every((key) => Object.hasOwn(ref, key)) ||
      ref.schema !== 'leaf.solar-project-artifact-ref.v1' ||
      !matches({ ...ref, input_version_id: ref.source_version_id }, binding) ||
      ref.source_intake_sha256 !== data.source_intake_sha256 || ref.graph_sha256 !== data.graph_sha256 ||
      !['artifact_id', 'content_sha256'].every((key) => edgeHash(ref[key])) ||
      ref.media_type !== (report ? 'application/json' : 'application/pdf') ||
      ref.filename !== (report ? 'solaredge-report.json' : 'solaredge-source.pdf') ||
      !Number.isInteger(ref.byte_length) || ref.byte_length < 1 || ref.byte_length > MAX_ARTIFACT ||
      ref.download !== `/api/projects/${binding.project_id}/drawings/${binding.drawing_id}/solar-artifacts/${ref.artifact_id}`) return false
  return report ? edgeHash(data.source_artifact_id) &&
    plain(data.counts) && SOLAREDGE_COUNTS.every((key) => Number.isSafeInteger(data.counts[key]) && data.counts[key] >= 0)
    : Number.isInteger(data.page_count) && data.page_count >= 1 && data.page_count <= 50
}

function validCheckout(data, binding) {
  const lease = data?.checkout
  return matches(data, binding, false) && (lease === null ||
    (plain(lease) && typeof lease.holder === 'string' && typeof lease.fence === 'string' &&
      /^[0-9]+$/.test(lease.fence) && Number.isFinite(Date.parse(lease.acquired)) &&
      Number.isFinite(Date.parse(lease.expires))))
}

function estimateMaterial(value, binding) {
  return plain(value) && value.schema === 'leaf.solar-estimate.v1' &&
    edgeHash(value.content_sha256) && matches(value.source_binding, binding, false) &&
    UUID.test(value.source_binding.input_version_id) &&
    ['graph_sha256', 'intake_sha256'].every((key) => edgeHash(value.source_binding[key])) &&
    value.takeoff?.schema === 'leaf.solar-takeoff.v1' && Array.isArray(value.takeoff.lines) &&
    value.takeoff.lines.length <= 128 && value.rate_card?.schema === 'leaf.solar-estimate-rate-card.v1' &&
    Array.isArray(value.rate_card.rates) && value.rate_card.rates.length <= 128
}

// Reads a parsed response body exactly once into frozen plain data. Each property value is read
// one time, so nothing a caller-visible value does can run after the scope checks that follow;
// a non-plain prototype, a non-finite number or a tree deeper than MAX_RESPONSE_DEPTH is refused.
function responseSnapshot(value, depth = 0) {
  if (value === null || typeof value === 'boolean' || typeof value === 'string') return value
  if (typeof value === 'number') { assert(Number.isFinite(value)); return value }
  assert(depth < MAX_RESPONSE_DEPTH)
  if (Array.isArray(value)) {
    assert(Object.getPrototypeOf(value) === Array.prototype)
    const length = value.length
    const result = []
    for (let i = 0; i < length; i += 1) result.push(responseSnapshot(value[i], depth + 1))
    return Object.freeze(result)
  }
  assert(plain(value))
  const result = {}
  for (const key of Object.keys(value)) {
    Object.defineProperty(result, key, { value: responseSnapshot(value[key], depth + 1), enumerable: true })
  }
  return Object.freeze(result)
}

const reasonOf = (envelope) => {
  const reason = envelope?.error?.reason_code || envelope?.reason_code
  return typeof reason === 'string' && REASON.test(reason) ? reason : 'HTTP_ERROR'
}

// Never expose transport credentials through outcomes or external-store state.
function publicData(value) {
  if (typeof value === 'string' && CONTAINS_CAPABILITY.test(value)) return null
  if (Array.isArray(value)) return Object.freeze(value.map(publicData))
  if (!plain(value)) return value
  const result = {}
  for (const [key, child] of Object.entries(value)) {
    if (CONTAINS_CAPABILITY.test(key) || ['checkout_capability', 'x-checkout-capability', 'authorization'].includes(key.toLowerCase()) ||
        (typeof child === 'string' && CONTAINS_CAPABILITY.test(child))) continue
    Object.defineProperty(result, key, { value: publicData(child), enumerable: true })
  }
  return Object.freeze(result)
}

export function createSolarProjectClient({ fetchImpl = (...args) => globalThis.fetch(...args),
  apiBase = '', authHeaders = () => ({}), onUnauthorized, timeoutMs = 30000,
  consumeAuthReclaim = consumeProjectCheckoutAuthReclaim } = {}) {
  assert(typeof fetchImpl === 'function' && typeof authHeaders === 'function' && typeof apiBase === 'string' &&
    typeof timeoutMs === 'number' && Number.isFinite(timeoutMs) && timeoutMs > 0 &&
    typeof consumeAuthReclaim === 'function')
  let binding = null
  let authorityKey = null
  let bindingGeneration = 0
  let checkoutGeneration = 0
  let leaseRevision = 0
  let capability = null
  let checkout = null
  let pending = false
  let error = null
  let disposed = false
  let expiryTimer = null
  let mutation = null
  const listeners = new Set()
  const operations = new Set()
  const delegations = new Map()
  let custodyGeneration = 0
  const custodyPath = (confirmationId) => `/api/agent/approvals/${confirmationId}/checkout-custody`
  async function revokeDelegation(entry) {
    clearTimeout(entry.timer)
    if (delegations.get(entry.delegationId) === entry) delegations.delete(entry.delegationId)
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      // Captured issuance headers preserve the original subject on an auth change.
      // A new identity must never be borrowed to clean up an old grant.
      await fetchImpl(`${apiBase}${custodyPath(entry.confirmationId)}`, {
        method: 'DELETE', cache: 'no-store', signal: controller.signal,
        headers: entry.headers,
        body: JSON.stringify({ session_id: entry.sessionId, delegation_id: entry.delegationId }),
      })
    } catch { /* Server expiry remains the final bound if transport is unavailable. */ }
    finally { clearTimeout(timer) }
  }
  const revokeDelegations = () => {
    custodyGeneration += 1
    for (const entry of delegations.values()) void revokeDelegation(entry)
  }
  let snapshot
  const publish = () => {
    snapshot = Object.freeze({ binding, authorityKey, checkout, ownsCheckout: !!capability,
      pending, error, leaseRevision })
    for (const listener of listeners) { try { listener() } catch { /* observer isolation */ } }
  }
  const abort = (predicate) => {
    for (const operation of operations) if (predicate(operation)) operation.controller.abort()
  }
  const rotate = (token, lease = checkout) => {
    revokeDelegations()
    clearTimeout(expiryTimer)
    expiryTimer = null
    capability = token
    checkout = publicData(lease)
    leaseRevision += 1
    abort((operation) => operation.preview)
    if (token) {
      const scheduleExpiry = () => {
        const remaining = Date.parse(lease.expires) - Date.now()
        if (remaining <= 0) rotate(null)
        else expiryTimer = setTimeout(scheduleExpiry, Math.min(remaining, 2147483647))
      }
      if (Date.parse(lease.expires) <= Date.now()) { capability = null; leaseRevision += 1 }
      else scheduleExpiry()
    }
    publish()
  }
  const capture = (checkoutScope = false, preview = false) => ({ binding, authorityKey,
    generation: checkoutScope ? checkoutGeneration : bindingGeneration, checkoutScope, preview,
    revision: leaseRevision })
  const current = (scope) => !disposed && !!binding && scope.authorityKey === authorityKey &&
    scope.generation === (scope.checkoutScope ? checkoutGeneration : bindingGeneration) &&
    (!scope.preview || scope.revision === leaseRevision)

  async function request(path, { method = 'GET', body, headers = {}, signal,
    scope = capture(), validate, consume, observeResponse } = {}) {
    if (!scope.binding) return local('SIP_R7_BINDING_INVALID')
    if (!current(scope)) return local('SIP_R7_SCOPE_STALE')
    if (signal !== undefined && (!signal || typeof signal.aborted !== 'boolean' ||
        typeof signal.addEventListener !== 'function' || typeof signal.removeEventListener !== 'function')) {
      return local('SIP_R7_REQUEST_INVALID')
    }
    const controller = new AbortController()
    const operation = { ...scope, controller }
    operations.add(operation)
    let timedOut = false
    const callerAbort = () => controller.abort()
    signal?.addEventListener('abort', callerAbort, { once: true })
    if (signal?.aborted) controller.abort()
    const timer = setTimeout(() => { timedOut = true; controller.abort() }, timeoutMs)
    let rejectAbort
    const aborted = new Promise((resolve, reject) => { rejectAbort = reject })
    const rejectInterrupted = () => rejectAbort(new Error('Solar operation interrupted'))
    controller.signal.addEventListener('abort', rejectInterrupted, { once: true })
    const wait = (promise) => Promise.race([promise, aborted])
    const interrupted = () => !current(scope) ? local('SIP_R7_SCOPE_STALE') :
      timedOut ? local('SIP_R7_TIMEOUT') : controller.signal.aborted ? local('SIP_R7_ABORTED') : null
    let consuming = false
    try {
      if (interrupted()) return interrupted()
      const b = scope.binding
      const sentHeaders = { ...authHeaders(), 'X-Org-Id': b.organization_id,
        'X-Project-Id': b.project_id, 'X-Tenant-Id': b.organization_id,
        // A multipart body (G15 cad-sync) carries its own boundary in the browser-set type.
        ...(body !== undefined && !(body instanceof FormData) ? { 'Content-Type': 'application/json' } : {}), ...headers }
      const response = await wait(Promise.resolve(fetchImpl(`${apiBase}${path}`, { method, headers: sentHeaders,
        cache: 'no-store', signal: controller.signal, ...(body !== undefined ? { body } : {}) }))
        .then(async (response) => {
          // This observer also settles a late response after the caller was aborted.
          if (observeResponse) await observeResponse(response, sentHeaders, interrupted)
          return response
        }))
      if (interrupted()) return interrupted()
      consuming = true
      if (!response.ok && response.status !== 304) {
        const envelope = await wait(response.json().then((body) => responseSnapshot(body)).catch(() => null))
        if (interrupted()) return interrupted()
        if (response.status === 401) {
          try { onUnauthorized?.(response, sentHeaders.Authorization ?? sentHeaders.authorization) }
          catch { /* observer isolation */ }
        }
        if (interrupted()) return interrupted()
        return { ok: false, status: response.status, reason: reasonOf(envelope), envelope: publicData(envelope) }
      }
      const data = await wait(consume ? consume(response, interrupted, controller.signal)
        : response.json().then((body) => responseSnapshot(body)).catch(() => { throw new TypeError('Invalid Solar response') }))
      if (interrupted()) return interrupted()
      if (validate && !validate(data, scope.binding)) return local('SIP_R7_RESPONSE_INVALID')
      return { ok: true, status: response.status, data: consume ? data : publicData(data) }
    } catch (failure) {
      return interrupted() || local(consuming ? 'SIP_R7_RESPONSE_INVALID' : 'SIP_R7_TRANSPORT_FAILED')
    } finally {
      clearTimeout(timer)
      controller.signal.removeEventListener('abort', rejectInterrupted)
      signal?.removeEventListener('abort', callerAbort)
      operations.delete(operation)
    }
  }

  const guarded = (action, checkoutScope = false, preview = false) => {
    if (!binding || disposed) return Promise.resolve(local('SIP_R7_BINDING_INVALID'))
    const scope = capture(checkoutScope, preview)
    try { return Promise.resolve(action(scope))
      .catch(() => local('SIP_R7_REQUEST_INVALID'))
      .then((outcome) => current(scope) ? outcome : local('SIP_R7_SCOPE_STALE')) }
    catch { return Promise.resolve(local('SIP_R7_REQUEST_INVALID')) }
  }
  const checkoutPath = (b) => `/api/projects/${b.project_id}/drawings/${b.drawing_id}/checkout`
  const proof = () => capability ? { 'X-Checkout-Capability': capability } : {}
  const checkIntent = (intent) => {
    assert(plain(intent))
    const extras = projectSolarIntentExtras(Object.getOwnPropertyDescriptor(intent, 'tool')?.value, intent)
    assert(Reflect.ownKeys(intent).length === 6 + Object.keys(extras).length &&
      ['binding', 'authorityKey', 'tool', 'params', 'catalogDigest', 'idempotencyKey'].every((key) => {
        const descriptor = Object.getOwnPropertyDescriptor(intent, key)
        return descriptor && Object.hasOwn(descriptor, 'value')
      }))
    assert(intent && sameSolarDrawingBinding(intent.binding, binding) && intent.authorityKey === authorityKey)
    const normalized = prepareRun(intent)
    assert(JSON.stringify(normalized.params) === JSON.stringify(copyJson(intent.params)))
    return normalized
  }
  function prepareRun(request) {
    const { tool, params, catalogDigest, idempotencyKey } = request
    const extras = projectSolarIntentExtras(tool, request)
    assert(binding && !disposed && typeof tool === 'string' && TOOL.test(tool) &&
      typeof catalogDigest === 'string' && DIGEST.test(catalogDigest) &&
      typeof idempotencyKey === 'string' && idempotencyKey.trim().length > 0 && utf8(idempotencyKey) <= 256 && !CONTAINS_CAPABILITY.test(idempotencyKey))
    return Object.freeze({ binding, authorityKey, tool, params: parameters(params, binding), catalogDigest, idempotencyKey, ...extras })
  }
  async function mutate(kind, options, scope, { silentRefusal = false } = {}) {
    if (!binding || disposed) return local('SIP_R7_BINDING_INVALID')
    if (mutation) return local('SIP_R7_CHECKOUT_BUSY')
    if (!plain(options)) return local('SIP_R7_REQUEST_INVALID')
    let body
    try {
      if (kind === 'take') {
        const { holder, ttlS = 3600, takeover } = options
        assert(typeof ttlS === 'number' && Number.isFinite(ttlS) && ttlS > 0 && ttlS <= 86400)
        assert(holder === undefined || (typeof holder === 'string' && Array.from(holder).length >= 1 && Array.from(holder).length <= 200 && !CONTAINS_CAPABILITY.test(holder)))
        // An explicit same-user takeover of a lease whose capability was lost (closed tab).
        assert(takeover === undefined || takeover === true)
        body = JSON.stringify({ ...(holder !== undefined ? { holder } : {}), ttl_s: ttlS,
          ...(takeover === true ? { takeover: true } : {}) })
      }
    } catch { return local('SIP_R7_REQUEST_INVALID') }
    revokeDelegations()
    const lock = {}
    mutation = lock
    pending = true
    error = null
    publish()
    const outcome = await request(checkoutPath(scope.binding), { scope, signal: options.signal,
      method: kind === 'take' ? 'POST' : 'DELETE', body, headers: proof(),
      validate: (data, b) => validCheckout(data, b) && (kind === 'take'
        ? data.acquired === true && data.checkout !== null && CAPABILITY.test(data.checkout_capability)
        : typeof data.released === 'boolean' && data.checkout === null),
      consume: async (response) => responseSnapshot(await response.json()) })
    if (!current(scope)) {
      if (mutation === lock) { mutation = null; pending = false; publish() }
      return local('SIP_R7_SCOPE_STALE')
    }
    if (current(scope)) {
      if (outcome.ok) {
        rotate(kind === 'take' ? outcome.data.checkout_capability : null, outcome.data.checkout)
        outcome.data = publicData(outcome.data)
      } else if (!silentRefusal) error = outcome.reason
    }
    if (mutation === lock) { mutation = null; pending = false; publish() }
    return current(scope) ? outcome : local('SIP_R7_SCOPE_STALE')
  }

  function downloadArtifact(ref, options, scope, sourceBinding = scope.binding) {
    assert(plain(options))
    const { current: required = false, ifNoneMatch, signal } = options
    assert(plain(ref) && Reflect.ownKeys(ref).length === REF_KEYS.length && REF_KEYS.every((key) => {
      const descriptor = Object.getOwnPropertyDescriptor(ref, key)
      return descriptor && Object.hasOwn(descriptor, 'value')
    }))
    assert(ref.schema === 'leaf.solar-project-artifact-ref.v1' && matches({ ...ref, input_version_id: ref.source_version_id }, sourceBinding) &&
      ['artifact_id', 'content_sha256', 'source_intake_sha256', 'graph_sha256'].every((key) => typeof ref[key] === 'string' && HEX.test(ref[key])) &&
      Number.isInteger(ref.byte_length) && ref.byte_length >= 1 && ref.byte_length <= MAX_ARTIFACT &&
      typeof ref.media_type === 'string' && ref.media_type.length > 0 && typeof ref.filename === 'string' && ref.filename.length > 0 &&
      typeof required === 'boolean')
    const path = `/api/projects/${sourceBinding.project_id}/drawings/${sourceBinding.drawing_id}/solar-artifacts/${ref.artifact_id}`
    assert(ref.download === path && (ifNoneMatch === undefined || (typeof ifNoneMatch === 'string' && /^"[0-9a-f]{64}"$/.test(ifNoneMatch))))
    return request(`${path}?current=${required}`, { scope, signal, headers: ifNoneMatch === undefined ? {} : { 'If-None-Match': ifNoneMatch },
      consume: async (response, interrupted) => {
        if (response.status === 304) return { notModified: true, bytes: null }
        assert(response.status === 200)
        const length = response.headers?.get('Content-Length')
        assert(length === null || length === undefined || (Number.isFinite(Number(length)) && Number(length) <= MAX_ARTIFACT))
        const chunks = []
        let total = 0
        if (response.body?.getReader) {
          const reader = response.body.getReader()
          try {
            while (true) {
              const { done, value } = await reader.read()
              if (interrupted()) { await reader.cancel(); throw new TypeError('Stale artifact') }
              if (done) break
              assert(ArrayBuffer.isView(value))
              const intrinsic = Object.getPrototypeOf(Uint8Array.prototype)
              const size = Object.getOwnPropertyDescriptor(intrinsic, 'byteLength').get.call(value)
              const offset = Object.getOwnPropertyDescriptor(intrinsic, 'byteOffset').get.call(value)
              const buffer = Object.getOwnPropertyDescriptor(intrinsic, 'buffer').get.call(value)
              total += size
              assert(total <= MAX_ARTIFACT)
              chunks.push(new Uint8Array(new Uint8Array(buffer, offset, size)))
            }
          } catch (failure) { await reader.cancel().catch(() => {}); throw failure }
          finally { reader.releaseLock() }
        } else {
          const buffer = await response.arrayBuffer()
          assert(buffer.byteLength <= MAX_ARTIFACT)
          chunks.push(new Uint8Array(buffer)); total = buffer.byteLength
        }
        const bytes = new Uint8Array(total)
        let offset = 0
        for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength }
        const headers = {}
        for (const key of ['Content-Type', 'Content-Length', 'ETag', 'X-Leaf-Artifact-Id', 'Content-Disposition', 'X-Content-Type-Options']) {
          const value = response.headers?.get(key)
          if (typeof value === 'string' && !CONTAINS_CAPABILITY.test(value)) headers[key] = value
        }
        return { notModified: false, bytes, headers: Object.freeze(headers) }
      } })
  }

  const client = {
    setScope(value, key) {
      let next = null
      if (value !== null) {
        next = createSolarDrawingBinding(value)
        assert(typeof key === 'string' && utf8(key) >= 1 && utf8(key) <= 256)
      } else assert(key === null)
      assert(!disposed)
      if ((next === null && binding === null) || (sameSolarDrawingBinding(next, binding) && key === authorityKey)) return
      const checkoutChanged = !sameSolarCheckoutBinding(next, binding) || key !== authorityKey
      revokeDelegations()
      bindingGeneration += 1
      if (checkoutChanged) checkoutGeneration += 1
      abort((operation) => !operation.checkoutScope || checkoutChanged)
      binding = next
      authorityKey = key
      error = null
      if (checkoutChanged) { checkout = null; rotate(null, null) }
      else publish()
    },
    getSnapshot: () => snapshot,
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener) },
    loadEngineeringTotals: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { graphSha256, signal } = options
      assert(edgeHash(graphSha256))
      const path = engineeringTotalsPath(scope.binding)
      return request(`/api/projects/${scope.binding.project_id}/files/by-path?path=${encodeURIComponent(path)}`, {
        scope, signal,
        consume: async (response) => {
          const data = responseSnapshot(await response.json())
          assert(data?.organization_id === scope.binding.organization_id && data?.project_id === scope.binding.project_id &&
            typeof data.can_write === 'boolean')
          if (data.file === null) return { record: null, revision: 0, canWrite: data.can_write }
          assert(engineeringFile(data.file, path))
          const record = parseEngineeringTotalsRecord(data.file.content, scope.binding, graphSha256)
          assert(record !== null && await engineeringContentHash(data.file.content) === data.file.content_sha256)
          return { record, revision: data.file.revision, canWrite: data.can_write }
        },
      })
    }),
    saveEngineeringTotals: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { graphSha256, drafts, expectedRevision, idempotencyKey, signal } = options
      const record = createEngineeringTotalsRecord(scope.binding, graphSha256, drafts)
      assert(record !== null && Number.isInteger(expectedRevision) && expectedRevision >= 0 && expectedRevision <= 2147483646 &&
        typeof idempotencyKey === 'string' && idempotencyKey.trim().length > 0 && utf8(idempotencyKey) <= 256 &&
        !CONTAINS_CAPABILITY.test(idempotencyKey))
      const path = engineeringTotalsPath(scope.binding), content = JSON.stringify(record)
      return request(`/api/projects/${scope.binding.project_id}/files`, {
        scope, signal, method: 'PUT', headers: { 'Idempotency-Key': idempotencyKey },
        body: JSON.stringify({ path, media_type: 'application/json', content, expected_revision: expectedRevision }),
        consume: async (response) => {
          const data = responseSnapshot(await response.json())
          assert(engineeringFile(data?.file, path) && data.file.revision === expectedRevision + 1 &&
            data.receipt?.project_id === scope.binding.project_id && data.receipt?.action === 'file_put' &&
            typeof data.replayed === 'boolean')
          assert(await engineeringContentHash(content) === data.file.content_sha256)
          return { record, revision: data.file.revision, canWrite: true }
        },
      })
    }),
    readRoleProfile: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const b = scope.binding
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/role-profile`, {
        scope, signal: options.signal, validate: (data) => data?.customer_key === b.organization_id &&
          data?.project_key === b.project_id && data?.drawing_key === b.drawing_id && data?.input_version_id === b.input_version_id,
      })
    }),
    confirmRoleProfile: (selection, options = {}) => guarded((scope) => {
      assert(plain(selection) && plain(options))
      const b = scope.binding
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/role-profile`, {
        scope, signal: options.signal, method: 'POST',
        body: JSON.stringify(copyJson({ block: selection.block, layer: selection.layer,
          design_window: selection.design_window, expected_version: options.expected_version })),
        validate: (data) => data?.ok === true && data?.customer_key === b.organization_id &&
          data?.project_key === b.project_id && data?.drawing_key === b.drawing_id && data?.input_version_id === b.input_version_id,
      })
    }),
    saveRoleProfile: (roles, options = {}) => guarded((scope) => {
      assert(plain(roles) && plain(options))
      const b = scope.binding
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/role-profile`, {
        scope, signal: options.signal, method: 'PUT',
        body: JSON.stringify(copyJson({ roles, expected_version: options.expected_version })),
        validate: (data) => data?.customer_key === b.organization_id && data?.project_key === b.project_id &&
          data?.drawing_key === b.drawing_id && data?.input_version_id === b.input_version_id,
      })
    }),
    readContext: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { signal, prepareSolve = false, solveFrame } = options
      assert(typeof prepareSolve === 'boolean')
      assert(solveFrame === undefined || (typeof solveFrame === 'string' && solveFrame.length > 0 && solveFrame.length <= 255))
      const query = new URLSearchParams({ drawing_id: binding.drawing_id })
      if (prepareSolve) query.set('prepare_solve', 'true')
      if (solveFrame !== undefined) query.set('solve_frame', solveFrame)
      return request(
      `/api/projects/${binding.project_id}/drawing-versions/${binding.input_version_id}/context?${query}`,
      { scope, signal, validate: (data, b) => {
        if (!matches(data?.context, b) || !UUID.test(data.context.head_version_id) || typeof data.context.is_head !== 'boolean') return false
        if (!prepareSolve && solveFrame === undefined) return true
        const prepared = data.solve_preparation, graph = data.intake?.solar_design_graph
        if (!plain(prepared) || prepared.schema !== 'leaf.project-solve-preparation.v1' || typeof prepared.available !== 'boolean') return false
        if (!prepared.available) return typeof prepared.reason === 'string' && /^[A-Z][A-Z0-9_]{0,127}$/.test(prepared.reason)
        return data.context.is_head === true && prepared.graph_revision === graph?.rev &&
          prepared.graph_sha256 === data.intake?.solar_design_graph_sha256 && Array.isArray(prepared.frames) &&
          prepared.frames.every((frame) => plain(frame) && typeof frame.id === 'string' && frame.id.length > 0 && frame.id.length <= 255 &&
            typeof frame.name === 'string' && Number.isSafeInteger(frame.panel_count) && frame.panel_count >= 0) &&
          (solveFrame === undefined || (prepared.frame_ref === solveFrame &&
            prepared.frames.some((frame) => frame.id === solveFrame) && plain(prepared.request) && plain(prepared.request.grid)))
      } })
    }),
    readCheckout: (options = {}) => guarded(async (scope) => {
      assert(plain(options))
      const { signal } = options
      const outcome = await request(checkoutPath(scope.binding), { scope, signal, validate: validCheckout })
      if (outcome.ok && current(scope)) {
        // Ignore a status read that began before a newer checkout mutation completed.
        if (scope.revision !== leaseRevision) return local('SIP_R7_SCOPE_STALE')
        error = null
        const lease = outcome.data.checkout
        const shouldReclaim = Boolean(consumeAuthReclaim())
        if (shouldReclaim && !capability && !mutation && lease !== null && Date.parse(lease.expires) > Date.now()) {
          checkout = lease
          const reclaimed = await mutate('take',
            { takeover: true, ...(signal !== undefined ? { signal } : {}) },
            scope, { silentRefusal: true })
          if (!current(scope)) return local('SIP_R7_SCOPE_STALE')
          if (reclaimed.ok) return reclaimed
          publish()
          return outcome
        }
        if (capability && (!lease || lease.fence !== checkout?.fence || Date.parse(lease.expires) <= Date.now())) rotate(null, lease)
        else { checkout = lease; publish() }
      }
      return current(scope) ? outcome : local('SIP_R7_SCOPE_STALE')
    }, true),
    acquireCheckout: (options = {}) => guarded((scope) => mutate('take', options, scope), true),
    releaseCheckout: (options = {}) => guarded((scope) => mutate('release', options, scope), true),
    delegateApprovedRun: (options = {}) => guarded(async (scope) => {
      assert(plain(options))
      const { confirmationId, sessionId, inputVersionId, signal } = options
      assert(typeof confirmationId === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(confirmationId) &&
        typeof sessionId === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(sessionId) &&
        inputVersionId === scope.binding.input_version_id)
      if (!capability || mutation || !checkout || Date.parse(checkout.expires) <= Date.now()) {
        return local('SIP_R7_CHECKOUT_REQUIRED')
      }
      let issued
      const revision = leaseRevision
      const custodyRevision = custodyGeneration
      const valid = (data) => plain(data) && Object.keys(data).length === 4 &&
        data.delegated === true && UUID.test(data.delegation_id) &&
        String(data.fence) === checkout?.fence && Number.isFinite(Date.parse(data.expires_at)) &&
        Date.parse(data.expires_at) > Date.now()
      const outcome = await request(custodyPath(confirmationId), {
        method: 'POST', scope, signal, headers: proof(),
        body: JSON.stringify({ session_id: sessionId, input_version_id: inputVersionId }),
        observeResponse: async (response, sentHeaders, interrupted) => {
          if (!response.ok) return
          issued = responseSnapshot(await response.json())
          if (!plain(issued) || issued.delegated !== true || !UUID.test(issued.delegation_id)) return
          const { 'X-Checkout-Capability': ignored, ...cleanupHeaders } = sentHeaders
          const entry = { confirmationId, sessionId, delegationId: issued.delegation_id, headers: cleanupHeaders }
          if (interrupted() || mutation || custodyRevision !== custodyGeneration
            || revision !== leaseRevision || !valid(issued)) await revokeDelegation(entry)
          else {
            clearTimeout(delegations.get(entry.delegationId)?.timer)
            delegations.set(entry.delegationId, entry)
            const expire = () => {
              const remaining = Date.parse(issued.expires_at) - Date.now()
              if (remaining <= 0) void revokeDelegation(entry)
              else entry.timer = setTimeout(expire, Math.min(remaining, 2147483647))
            }
            expire()
          }
        },
        consume: async () => issued,
        validate: valid,
      })
      if (!outcome.ok || mutation || custodyRevision !== custodyGeneration || revision !== leaseRevision || signal?.aborted) {
        const entry = delegations.get(issued?.delegation_id)
        if (entry) await revokeDelegation(entry)
        return outcome.ok ? local('SIP_R7_SCOPE_STALE') : outcome
      }
      return outcome
    }, false, true),
    revokeApprovedRun({ confirmationId, sessionId, delegationId } = {}) {
      const entry = delegations.get(delegationId)
      return entry && entry.confirmationId === confirmationId && entry.sessionId === sessionId
        ? revokeDelegation(entry) : Promise.resolve()
    },
    prepareRun,
    captureCatalogScope: () => {
      const scope = capture(false, true)
      return () => current(scope)
    },
    catalog: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { intents = [], signal } = options
      assert(Array.isArray(intents))
      const entries = {}
      for (const supplied of intents) {
        const intent = checkIntent(supplied)
        assert(!Object.hasOwn(entries, intent.tool))
        Object.defineProperty(entries, intent.tool, { enumerable: true, value: {
          params: intent.params, catalog_digest: intent.catalogDigest, idempotency_key: intent.idempotencyKey,
          ...projectSolarRequestExtras(intent.tool, intent) } })
      }
      const body = intents.length ? JSON.stringify({ project_runs: entries }) : undefined
      assert(body === undefined || utf8(body) <= MAX_BODY)
      const b = binding
      const query = `drawing_id=${b.drawing_id}&project_id=${b.project_id}&input_version_id=${b.input_version_id}`
      return request(`/api/capabilities?${query}`, { method: intents.length ? 'POST' : 'GET', body,
        signal, scope, headers: intents.length ? proof() : {},
        validate: (data) => plain(data) && Array.isArray(data.families) })
    }, false, true),
    submitRun: (supplied, options = {}) => guarded((scope) => {
      assert(plain(options))
      const { signal } = options
      const intent = checkIntent(supplied)
      const built = createRunSubmissionRequest(intent.tool, intent.params, binding.input_version_id, {
        orgId: binding.organization_id, projectId: binding.project_id, catalogDigest: intent.catalogDigest,
        idempotencyKey: intent.idempotencyKey, checkoutCapability: capability,
        ...projectSolarIntentExtras(intent.tool, intent) })
      return request('/api/run', { scope, method: 'POST', body: JSON.stringify(built.body),
        headers: { ...built.headers, Prefer: 'respond-async' }, signal,
        // A queued run answers with its real job; a synchronous project run answers with a terminal
        // envelope, accepted only when it is bound to this exact captured context and tool.
        validate: (data, selected) => (typeof data?.job_id === 'string' && UUID.test(data.job_id) && data.status === 'submitted')
          || persistedProjectRead(data, selected, intent) || terminalRun(data, selected, intent.tool) })
    }),
    // Editor Save and Undo restore under the checkout this client already holds. The proof is
    // attached here and never leaves the client. No held checkout answers locally, sending nothing.
    publishDrawing: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { kind, bytes, versionId, requestId, signal, plan = null, sourceDigest = null } = options
      assert((kind === 'save' || kind === 'restore') && typeof requestId === 'string' && UUID.test(requestId))
      if (!capability) return local('SIP_R7_CHECKOUT_NOT_HELD')
      const b = scope.binding
      const path = `/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/editor`
      const headers = { 'Idempotency-Key': requestId, ...proof() }
      const validate = (data, selected) => plain(data) && plain(data.drawing_version)
        && data.organization_id === selected.organization_id && data.project_id === selected.project_id
        && data.drawing_id === selected.drawing_id && data.parent_version_id === selected.input_version_id
        && data.request_id === requestId && UUID.test(data.drawing_version.version_id)
        && data.drawing_version.version_id !== selected.input_version_id
        && data.drawing_version.drawing_id === selected.drawing_id
      if (kind === 'save') {
        assert(Object.prototype.toString.call(bytes) === '[object Uint8Array]'
          && bytes.byteLength > 0 && bytes.byteLength <= MAX_ARTIFACT)
        // G15: a save carrying the engine's plan also commits to the drawing store AutoCAD pulls from.
        if (hasSyncablePlan(plan) && /^[0-9a-f]{64}$/.test(sourceDigest || '')) {
          return request(`${path.slice(0, -'/editor'.length)}${CAD_SYNC_SUFFIX}`, { scope, signal, method: 'POST',
            body: cadSyncForm(bytes, sourceDigest, plan), headers, validate })
        }
        return request(path, { scope, signal, method: 'POST', body: bytes,
          headers: { ...headers, 'Content-Type': 'application/dxf' }, validate })
      }
      assert(typeof versionId === 'string' && UUID.test(versionId))
      return request(`${path}/restore`, { scope, signal, method: 'POST',
        body: JSON.stringify({ version_id: versionId }), headers, validate })
    }),
    readEstimate: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const b = scope.binding
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/estimates`,
        { scope, signal: options.signal, validate: (data, selected) => {
          const result = data?.result
          return result?.schema === 'leaf.project-estimate.v1' && matches(result, selected) &&
            (result.saved === false || (result.saved === true && estimateMaterial(result.estimate, selected) &&
              result.content_sha256 === result.estimate.content_sha256))
        } })
    }),
    saveEstimate: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { requestId, catalogDigest, signal } = options
      assert(typeof requestId === 'string' && UUID.test(requestId) && typeof catalogDigest === 'string' && DIGEST.test(catalogDigest))
      if (!capability || mutation || !checkout || Date.parse(checkout.expires) <= Date.now()) return local('SIP_R7_CHECKOUT_NOT_HELD')
      const card = copyJson(options.rateCard)
      assert(plain(card) && Object.keys(card).every((key) => ESTIMATE_CARD_FIELDS.has(key)) &&
        card.schema === 'leaf.solar-estimate-rate-card.v1' && card.label === 'TEST RATES' &&
        card.currency === 'USD' && typeof card.version === 'string' && card.version.trim() && card.version.length <= 120 &&
        Array.isArray(card.rates) && card.rates.length <= 128)
      const dated = Object.hasOwn(card, 'as_of')
      assert(!dated || (typeof card.as_of === 'string' && UTC_SECOND.test(card.as_of)))
      const ids = new Set()
      assert(card.rates.every((row) => {
        const valid = plain(row) && Object.keys(row).every((key) => ESTIMATE_RATE_FIELDS.has(key)) &&
          (dated ? typeof row.start === 'string' && UTC_SECOND.test(row.start) &&
            typeof row.end === 'string' && UTC_SECOND.test(row.end) && row.start < row.end :
            !Object.hasOwn(row, 'start') && !Object.hasOwn(row, 'end') && !ids.has(row.line_id)) &&
          typeof row.line_id === 'string' && row.line_id.trim() && row.line_id.length <= 96 &&
          typeof row.unit === 'string' && row.unit.trim() && row.unit.length <= 120 &&
          typeof row.rate === 'string' && row.rate.length <= 40 && /^\d+(\.\d+)?$/.test(row.rate) && Number(row.rate) <= 1000000000000
        ids.add(row.line_id)
        return valid
      }))
      const body = JSON.stringify({ rate_card: card, catalog_digest: catalogDigest })
      assert(utf8(body) <= MAX_BODY)
      const b = scope.binding, revision = leaseRevision
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/estimates`,
        { scope, signal, method: 'POST', body, headers: { ...proof(), 'Idempotency-Key': requestId },
          validate: (data, selected) => {
            const r = data?.result, p = r?.publication, v = p?.drawing_version
            return revision === leaseRevision && !!capability && Date.parse(checkout?.expires) > Date.now() &&
              r?.schema === 'leaf.project-estimate.v1' && r.saved === true && estimateMaterial(r.estimate, selected) &&
              matches(r.estimate.source_binding, selected) && r.content_sha256 === r.estimate.content_sha256 &&
              matches(p, selected, false) && p.parent_version_id === selected.input_version_id && p.request_id === requestId &&
              UUID.test(v?.version_id) && v.version_id !== selected.input_version_id &&
              v.org_id === selected.organization_id && v.project_id === selected.project_id && v.drawing_id === selected.drawing_id
          } })
    }, false, true),
    exportEstimate: (options = {}) => guarded((scope) => {
      assert(plain(options) && edgeHash(options.contentSha256))
      const { signal, contentSha256, isCurrent = () => true } = options
      assert(typeof isCurrent === 'function' && isCurrent() === true)
      const b = scope.binding
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/estimates/export`,
        { scope, signal, consume: async (response, interrupted, transportSignal) => {
          const check = () => assert(!interrupted() && isCurrent() === true)
          check()
          assert(response.status === 200 && response.headers?.get('ETag') === `"${contentSha256}"`)
          const length = response.headers?.get('Content-Length')
          assert(length == null || (/^\d+$/.test(length) && Number(length) <= MAX_BODY))
          const chunks = []
          let total = 0
          if (response.body?.getReader) {
            const reader = response.body.getReader()
            const cancel = () => { void reader.cancel().catch(() => {}) }
            transportSignal.addEventListener('abort', cancel, { once: true })
            try {
              while (true) {
                const { done, value } = await reader.read()
                check()
                if (done) break
                assert(ArrayBuffer.isView(value))
                const intrinsic = Object.getPrototypeOf(Uint8Array.prototype)
                const size = Object.getOwnPropertyDescriptor(intrinsic, 'byteLength').get.call(value)
                const offset = Object.getOwnPropertyDescriptor(intrinsic, 'byteOffset').get.call(value)
                const buffer = Object.getOwnPropertyDescriptor(intrinsic, 'buffer').get.call(value)
                total += size
                assert(total <= MAX_BODY)
                chunks.push(new Uint8Array(new Uint8Array(buffer, offset, size)))
              }
            } catch (failure) { await reader.cancel().catch(() => {}); throw failure }
            finally { transportSignal.removeEventListener('abort', cancel); reader.releaseLock() }
          } else {
            const buffer = await response.arrayBuffer()
            check(); assert(buffer.byteLength <= MAX_BODY)
            total = buffer.byteLength; chunks.push(new Uint8Array(buffer))
          }
          const bytes = new Uint8Array(total)
          let offset = 0
          for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength }
          const estimate = responseSnapshot(JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)))
          assert(estimateMaterial(estimate, b) && estimate.content_sha256 === contentSha256)
          check()
          return { bytes, contentSha256 }
        }, validate: () => isCurrent() === true })
    }),
    uploadSolarEdgePdf: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { file, signal } = options
      assert(file instanceof Blob)
      const size = Object.getOwnPropertyDescriptor(Blob.prototype, 'size').get.call(file)
      assert(size > 0 && size <= MAX_ARTIFACT)
      const b = scope.binding
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/imports/solaredge-pdf`,
        { scope, signal, method: 'POST', body: file, headers: { 'Content-Type': 'application/pdf' },
          validate: (data, selected) => solarEdgeResult(data, selected) })
    }),
    reportSolarEdgePdf: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { sourceArtifactId, alignmentTolerance, selectionOrder = 'unknown', associations, matchingPolicy, signal } = options
      assert(edgeHash(sourceArtifactId) &&
        typeof alignmentTolerance === 'number' && Number.isFinite(alignmentTolerance) &&
        alignmentTolerance >= 0.000001 && alignmentTolerance <= 1000000 &&
        ['unknown', 'recorded'].includes(selectionOrder))
      assert(matchingPolicy === undefined || ['atomic-v1', 'whole-matrix-v1', 'ranked-review-v1'].includes(matchingPolicy))
      if (associations !== undefined) {
        assert(plain(associations) && Object.keys(associations).length <= 10_000 &&
          Object.entries(associations).every(([ref, grid]) => ref.length > 0 && ref.length <= 100 &&
            Number.isSafeInteger(grid) && grid >= 0 && grid <= 1000000) &&
          new Set(Object.values(associations)).size === Object.keys(associations).length)
      }
      const body = JSON.stringify({ source_artifact_id: sourceArtifactId,
          alignment_tolerance: alignmentTolerance, selection_order: selectionOrder,
          ...(matchingPolicy === undefined ? {} : { matching_policy: matchingPolicy }),
          ...(associations === undefined ? {} : { associations }) })
      assert(new TextEncoder().encode(body).byteLength <= 4096)
      const b = scope.binding
      return request(`/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${b.input_version_id}/imports/solaredge-pdf/report`,
        { scope, signal, method: 'POST', body,
        validate: (data, selected) => solarEdgeResult(data, selected, true) && data.source_artifact_id === sourceArtifactId })
    }),
    searchSizingModules: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { q, limit = 20, grantRef, signal } = options
      assert(typeof q === 'string' && Array.from(q.trim()).length >= 2 && Array.from(q.trim()).length <= 64 &&
        Number.isInteger(limit) && limit >= 1 && limit <= 50 && typeof grantRef === 'string' &&
        /^[a-zA-Z0-9_-]{1,64}(?![\s\S])/.test(grantRef))
      const query = new URLSearchParams({ q: q.trim(), limit: String(limit), grant_ref: grantRef })
      return request(`/api/solar/sizing-modules?${query}`, { scope, signal, validate: (data) => {
        const numericKeys = ['stc_w', 'n_s', 'v_oc_ref', 'length_m', 'width_m']
        return data?.schema_version === 1 && plain(data.catalog) && data.catalog.source === 'pvlib.CeCMod' &&
          typeof data.catalog.pvlib_version === 'string' && Number.isInteger(data.catalog.count) && data.catalog.count >= 0 &&
          typeof data.catalog.sha256 === 'string' && /^[0-9a-f]{64}(?![\s\S])/.test(data.catalog.sha256) &&
          typeof data.truncated === 'boolean' && Array.isArray(data.modules) && data.modules.length <= 50 &&
          data.modules.every((module) => plain(module) && typeof module.key === 'string' &&
            Object.keys(module).every((key) => key === 'key' || numericKeys.includes(key)) &&
            numericKeys.every((key) => module[key] === null || Number.isFinite(module[key])))
      } })
    }),
    readJob: (jobId, options = {}) => guarded((scope) => {
      assert(plain(options))
      const { tool, signal } = options
      assert(typeof jobId === 'string' && UUID.test(jobId) && typeof tool === 'string' && TOOL.test(tool))
      const progress = tool === 'solar-solve-proposal' ? '?include_solve_progress=true' : ''
      return request(`/api/jobs/${jobId}${progress}`, { scope, signal,
        validate: (data, b) => validJob(data?.job || data, b, jobId, tool) })
    }),
    async observeJob(jobId, options = {}) {
      if (!plain(options)) return local('SIP_R7_REQUEST_INVALID')
      const { tool, onStatus, signal, intervalMs = 1000 } = options
      if (onStatus !== undefined && typeof onStatus !== 'function') return local('SIP_R7_REQUEST_INVALID')
      if (!Number.isFinite(intervalMs) || intervalMs < 250 || intervalMs > 30000) return local('SIP_R7_REQUEST_INVALID')
      const scope = capture()
      if (!scope.binding || disposed) return local('SIP_R7_BINDING_INVALID')
      while (current(scope)) {
        const outcome = await client.readJob(jobId, { tool, signal })
        if (!current(scope)) return local('SIP_R7_SCOPE_STALE')
        if (!outcome.ok) return outcome
        if (signal?.aborted) return local('SIP_R7_ABORTED')
        try { onStatus?.(outcome.data) } catch { /* observer isolation */ }
        if (!current(scope)) return local('SIP_R7_SCOPE_STALE')
        if (signal?.aborted) return local('SIP_R7_ABORTED')
        const status = (outcome.data.job || outcome.data).status
        if (['completed', 'complete', 'succeeded', 'failed', 'cancelled', 'canceled', 'error'].includes(status)) return outcome
        if (signal?.aborted) return local('SIP_R7_ABORTED')
        await new Promise((resolve) => {
          const controller = new AbortController()
          const operation = { ...scope, controller }
          operations.add(operation)
          const done = () => { clearTimeout(timer); signal?.removeEventListener('abort', done); operations.delete(operation); resolve() }
          const timer = setTimeout(done, intervalMs)
          controller.signal.addEventListener('abort', done, { once: true })
          signal?.addEventListener('abort', done, { once: true })
        })
        if (signal?.aborted) return local('SIP_R7_ABORTED')
      }
      return local('SIP_R7_SCOPE_STALE')
    },
    compareSavedCableLengths: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { beforeVersionId, afterVersionId, offset = 0, signal } = options
      assert(typeof beforeVersionId === 'string' && UUID.test(beforeVersionId) &&
        typeof afterVersionId === 'string' && UUID.test(afterVersionId) &&
        Number.isSafeInteger(offset) && offset >= 0 && offset <= 9999999999)
      const b = scope.binding
      const path = `/api/projects/${b.project_id}/drawings/${b.drawing_id}/versions/${beforeVersionId}/solar-schedule-comparison`
      const query = new URLSearchParams({ compare_version_id: afterVersionId, cable_offset: offset })
      return request(`${path}?${query}`, { scope, signal,
        validate: (data) => validSavedCablePage(data, b, beforeVersionId, afterVersionId, offset) })
    }),
    readSolar: (options = {}) => guarded((scope) => {
      assert(plain(options))
      const { tool, params = {}, catalogDigest, current: required = false, signal } = options
      assert(typeof tool === 'string' && TOOL.test(tool) && typeof catalogDigest === 'string' && DIGEST.test(catalogDigest) && typeof required === 'boolean')
      const body = JSON.stringify({ tool, params: parameters(params, binding), catalog_digest: catalogDigest, current: required })
      assert(utf8(body) <= MAX_BODY)
      return request(`/api/projects/${binding.project_id}/drawings/${binding.drawing_id}/versions/${binding.input_version_id}/solar-reads`,
        { scope, method: 'POST', body, signal, validate: (data, b) => {
          const result = data?.result
          return matches(result, b) && result.schema === 'leaf.solar-project-read.v1' && result.adapter === 'project-local-graph-read' &&
            result.tool === tool && result.tool_manifest_sha256 === catalogDigest && result.current_required === required && result.drawing_changed === false
        } })
    }),
    downloadArtifact: (ref, options = {}) => guarded((scope) => downloadArtifact(ref, options, scope)),
    comparisonReportClient(suppliedSourceBinding) {
      const scope = capture(false, true)
      const sourceBinding = createSolarDrawingBinding(suppliedSourceBinding)
      if (!current(scope) || !sameSolarCheckoutBinding(sourceBinding, scope.binding)) return null
      return Object.freeze({
        getSnapshot: () => ({ binding: current(scope) ? sourceBinding : null, authorityKey: scope.authorityKey }),
        captureCatalogScope: () => () => current(scope),
        subscribe: client.subscribe,
        downloadArtifact: (ref, options = {}) => guarded(() => {
          if (!current(scope)) return local('SIP_R7_SCOPE_STALE')
          assert(plain(options) && options.current === false &&
            Object.getOwnPropertyDescriptor(ref, 'media_type')?.value === 'application/json')
          return downloadArtifact(ref, options, scope, sourceBinding)
        }, false, true),
      })
    },
    dispose() {
      disposed = true
      bindingGeneration += 1
      checkoutGeneration += 1
      abort(() => true)
      binding = null; authorityKey = null; checkout = null
      mutation = null; pending = false; error = null
      rotate(null, null)
      listeners.clear()
    },
  }
  publish()
  return Object.freeze(client)
}

// Canonical project reads finish inside their submission transaction. Only attach
// a terminal job if both the stored execution context and its result match the intent.
function persistedProjectRead(job, binding, intent) {
  if (!plain(job) || !UUID.test(job.job_id) || !['complete', 'failed'].includes(job.status)
    || job.kind !== 'run' || job.tool_name !== intent.tool || job.org_id !== binding.organization_id
    || job.project_id !== binding.project_id || job.input_version_id !== binding.input_version_id) return false
  const context = job.execution_context
  const result = job.result
  return plain(context) && context.schema === 'leaf.project-read-job.v1'
    && context.catalog_digest === intent.catalogDigest && HEX.test(context.intake_sha256)
    && ['organization_id', 'project_id', 'drawing_id', 'input_version_id'].every(key => context[key] === binding[key])
    && terminalRun(result, binding, intent.tool) && result.ok === (job.status === 'complete')
    && result.project_context.intake_sha256 === context.intake_sha256
}

// A synchronous project run result: never a job, and bound to the captured project context.
// An output version, when the server names one, is a new version of the same project drawing.
function terminalRun(data, binding, tool) {
  const context = data?.project_context
  if (!plain(data) || Object.hasOwn(data, 'job_id') || typeof data.ok !== 'boolean' || data.tool !== tool
    || !plain(context) || context.organization_id !== binding.organization_id
    || context.project_id !== binding.project_id || context.drawing_id !== binding.drawing_id
    || context.input_version_id !== binding.input_version_id) return false
  const version = data.version
  if (version === undefined || version === null || typeof version !== 'object') return true
  return plain(version) && typeof version.version_id === 'string' && UUID.test(version.version_id)
    && version.version_id !== binding.input_version_id && version.org_id === binding.organization_id
    && version.project_id === binding.project_id && version.drawing_id === binding.drawing_id
}

function validJob(data, binding, jobId, tool) {
  return typeof jobId === 'string' && UUID.test(jobId) && data?.job_id === jobId &&
    data.org_id === binding.organization_id && data.project_id === binding.project_id &&
    data.input_version_id === binding.input_version_id && data.tool_name === tool &&
    data.execution_context?.drawing_id === binding.drawing_id &&
    data.execution_context?.schema === 'leaf.solar-project-graph-job.v1'
}
