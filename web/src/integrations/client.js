import { z } from 'zod'
import { authHeaders, noteUnauthorized } from '../api.js'
import { isInvestorToken } from '../investorDemo.js'
import { serviceRequestAuthority, rememberServiceResponse } from '../lib/serviceAuthSession.js'
import { createProjectLogRetentionMethods } from './projectLogRetentionClient.js'
import { DatasetDerivationCapabilitiesV1, DatasetDerivationRequestV1, DatasetDerivationResultV1,
  DatasetDerivationLineageV1 } from '../../../vendor/assistant-contract/src/dataset-derivation'
import { parseScheduleDraftReferencePage } from '../../../vendor/assistant-react/src/actions/workflow-schedule-draft-picker-state'
import { ConnectionV1, DatasetElementV1, DatasetQueryV1, DatasetReadV1, DatasetFieldV1, IntegrationRefV1,
  ConnectorDefinitionV1, DatasetDefinitionV1, TransformMappingV1, IntegrationWorkflowScheduleDraftV1,
  IntegrationActionElementV1, IntegrationActionSubmissionV1, IntegrationActionSubmissionResultV1, IntegrationActionSnapshotV1,
  IntegrationManualWorkflowSnapshotV1, IntegrationManualWorkflowRunV1, IntegrationManualWorkflowDefinitionV1, IntegrationActionCatalogV1,
  IntegrationManualWorkflowSubmissionV1, IntegrationManualWorkflowSubmissionResultV1,
  IntegrationManualWorkflowRunV2, IntegrationManualWorkflowSnapshotV2,
  IntegrationManualWorkflowCancellationRequestV1, IntegrationManualWorkflowCancellationResultV1 } from '../../../vendor/assistant-contract/src/integration'

export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![\s\S])/i
const webhookId = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}(?![\s\S])/)
const webhookDeliveryId = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}(?![\s\S])/)
const webhookReceiptInput = z.strictObject({ registrationId: webhookId, deliveryId: webhookDeliveryId })
const webhookRevision = z.number().int().min(1).max(2147483647)
const webhookReceipt = z.strictObject({
  registrationId: webhookId, registrationRevision: webhookRevision, connectionId: webhookId,
  provider: z.enum(['forgejo', 'github']), deliveryId: webhookDeliveryId,
  payloadSha256: z.string().regex(/^[0-9a-f]{64}(?![\s\S])/),
  byteLength: z.number().int().min(0).max(1048576), connectionRevision: webhookRevision,
  createdBy: z.string().regex(UUID), createdAt: z.string().min(1).max(128),
})
export function validateWebhookReceiptInput(value) { return parse(webhookReceiptInput, value) }
export function validateWebhookReceipt(value, input) {
  const requested = validateWebhookReceiptInput(input)
  const result = parse(webhookReceipt, value)
  if (result.registrationId !== requested.registrationId || result.deliveryId !== requested.deliveryId) throw invalid()
  return result
}
const slug = z.string().regex(/^[a-z0-9]+(?:[-_][a-z0-9]+)*(?![\s\S])/).min(1).max(128)
const operationIds = z.array(slug).min(1).max(100).refine((ids) => new Set(ids).size === ids.length)
const revision = z.number().int().positive().max(Number.MAX_SAFE_INTEGER)
const vercelState = z.string().regex(/^[A-Za-z0-9_-]{43}(?![\s\S])/)
const vercelId = z.string().regex(/^[A-Za-z0-9_-]{1,256}(?![\s\S])/)
const vercelCode = z.string().regex(/^[A-Za-z0-9_-]{1,2048}(?![\s\S])/)
const vercelReadRevision = z.number().int().min(1).max(2147483647)
const vercelWriteRevision = z.number().int().min(1).max(2147483646)
const vercelSearch = z.string().max(100).refine((value) => !/[\x00-\x1f\x7f-\x9f]/.test(value))
const vercelName = z.string().min(1).max(256).refine((value) => value.trim().length > 0 && !/[\x00-\x1f\x7f-\x9f]/.test(value))
const vercelAccount = z.strictObject({ ownerId: vercelId, teamId: vercelId.nullable() })
  .refine((value) => value.teamId === null || value.teamId === value.ownerId)
const vercelProjectList = z.strictObject({ revision: vercelReadRevision, account: vercelAccount,
  projects: z.array(z.strictObject({ id: vercelId, name: vercelName })).max(20)
    .refine((values) => new Set(values.map((value) => value.id)).size === values.length), truncated: z.boolean() })
const vercelDestination = z.strictObject({ projectId: vercelId, accountId: vercelId, name: vercelName })
const vercelDestinationRead = z.strictObject({ revision: vercelReadRevision, account: vercelAccount,
  destination: vercelDestination.nullable() })
  .refine((value) => value.destination === null || value.destination.accountId === value.account.ownerId)
const vercelPreviewPermission = z.strictObject({ enabled: z.boolean(), revision: vercelReadRevision,
  grantRevision: revision, connectorRef: IntegrationRefV1, account: vercelAccount, destination: vercelDestination })
  .refine((value) => value.destination.accountId === value.account.ownerId)
const previewRunId = z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![\s\S])/)
const previewBinding = z.strictObject({ runId: previewRunId, savedRevision: revision })
const previewUrl = z.string().max(2048).refine((value) => {
  if (!/^https:\/\/(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+vercel\.app\/?(?![\s\S])/.test(value)) return false
  try { const url = new URL(value); return url.hostname.length <= 253 && !url.port && !url.username && !url.password }
  catch { return false }
})
const vercelPreviewRun = z.strictObject({ runId: previewRunId, savedRevision: revision,
  status: z.enum(['uploading', 'creating', 'uncertain', 'submitted', 'ready', 'failed', 'failed_not_sent']),
  deploymentId: z.string().regex(/^dpl_[A-Za-z0-9_-]{1,252}(?![\s\S])/).nullable(), url: previewUrl.nullable(),
  reason: z.enum(['creation_unconfirmed', 'upload_unavailable', 'creation_not_sent', 'build_failed', 'build_canceled']).nullable(),
  observation: z.literal('unavailable').optional(),
}).refine((value) => (value.status !== 'ready' || (value.deploymentId !== null && value.url !== null && value.reason === null)) &&
  (value.url === null || value.deploymentId !== null) && (value.status !== 'submitted' || value.deploymentId !== null))
const vercelIssue = z.strictObject({ state: vercelState, expiresAt: z.string().datetime().max(64),
  authorizationUrl: z.string().min(1).max(2048), callbackUri: z.string().min(1).max(2048) })
const vercelCompletion = z.strictObject({ configurationId: vercelId, integrationId: vercelId, userId: vercelId,
  teamId: vercelId.nullable(), ownerId: vercelId, revision,
  cleanup: z.enum(['complete', 'needs-attention']) })
  .refine((value) => value.ownerId === (value.teamId ?? value.userId))
export function validateVercelDestinations(value, studioOrigin) {
  const result = parse(vercelIssue, value)
  try {
    const auth = new URL(result.authorizationUrl)
    const callback = new URL(result.callbackUri)
    if (auth.protocol !== 'https:' || auth.host !== 'vercel.com' || auth.username || auth.password || auth.hash ||
        result.authorizationUrl.includes('#') || auth.href !== result.authorizationUrl ||
        !/^\/integrations\/[a-z0-9]+(?:-[a-z0-9]+)*\/new$/.test(auth.pathname) ||
        [...auth.searchParams.keys()].length !== 1 || auth.searchParams.get('state') !== result.state ||
        result.callbackUri !== `${studioOrigin}/vercel-callback.html` ||
        callback.origin !== studioOrigin || callback.pathname !== '/vercel-callback.html' || callback.search ||
        callback.hash || callback.username || callback.password) throw invalid()
  } catch { throw invalid() }
  return result
}
const scopeSchema = z.object({
  tenantId: z.string().uuid(), projectId: z.string().uuid(), platformUserId: z.string().uuid(),
  bindingId: z.string().uuid(), projectRole: z.enum(['owner', 'editor', 'reviewer', 'read_only']),
  externalAuthority: z.literal('auth0'), externalSubject: z.string().min(1).max(500),
})
const recipeSchema = z.union([DatasetElementV1, IntegrationActionElementV1])
const savedSchema = z.object({ element: recipeSchema, revision })
// The API returns a safe summary, deliberately without credential references.
const connectionSchema = z.object({
  id: ConnectionV1.shape.id, state: ConnectionV1.shape.state, connector_ref: ConnectionV1.shape.connector_ref,
  operation_ids: ConnectionV1.shape.operation_ids.refine((ids) => new Set(ids).size === ids.length),
  grant_revision: ConnectionV1.shape.grant_revision.max(Number.MAX_SAFE_INTEGER),
})
const sameRef = (left, right) => ['id', 'version', 'digest'].every((key) => left[key] === right[key])
export const actionRunMatches = (run, binding) => run.connection_id === binding.connection_id &&
  sameRef(run.connector_ref, binding.connector_ref) && sameRef(run.operation_ref, binding.operation_ref) &&
  run.grant_revision === binding.expected_grant_revision
const page = (record) => z.object({ records: z.array(record).max(100), nextCursor: z.string().max(2048).nullable() })
const workflowCursor = z.string().regex(/^[A-Za-z0-9_-]{1,1024}(?![\s\S])/)
export const ManualWorkflowHistoryPage = z.strictObject({
  items: z.array(IntegrationManualWorkflowRunV1).max(50)
    .refine((items) => new Set(items.map((run) => run.run_id.toLowerCase())).size === items.length),
  next_cursor: workflowCursor.nullable(),
})
export const ManualWorkflowHistoryPageV2 = z.strictObject({
  items: z.array(IntegrationManualWorkflowRunV2).max(50)
    .refine((items) => new Set(items.map((run) => run.run_id.toLowerCase())).size === items.length),
  next_cursor: workflowCursor.nullable(),
})
export function manualWorkflowExport(projectId, selected, value) {
  if (!UUID.test(projectId)) throw invalid()
  const prior = parse(IntegrationManualWorkflowRunV2, selected)
  const snapshot = parse(IntegrationManualWorkflowSnapshotV2, value)
  const run = snapshot.run
  if (!sameRef(prior.workflow_ref, run.workflow_ref) ||
      ['run_id', 'submission_digest', 'authority_binding_digest', 'authority_mode', 'created_at'].some((key) => prior[key] !== run[key]) ||
      run.revision < prior.revision ||
      (prior.requested_at !== undefined && prior.requested_at !== run.requested_at) ||
      (prior.state === 'cancel_requested' && !['cancel_requested', 'cancelled'].includes(run.state)) ||
      (['succeeded', 'cancelled'].includes(prior.state) && prior.state !== run.state) ||
      (run.revision === prior.revision && JSON.stringify(prior) !== JSON.stringify(run))) throw invalid()
  // Strict public evidence schemas exclude connection credentials and raw provider
  // responses. Refuse secret-like saved arguments rather than alter a pinned definition.
  const sensitive = /^(?:authorization|credentials?|credentialrefs?|password|passwd|(?:client|webhooksigning)?secret|apikey|(?:access|refresh|id)?token)$/i
  if (snapshot.definition.steps.some((step) => Object.entries(step.arguments).some(([key, value]) =>
    sensitive.test(key.replace(/_/g, '')) || (typeof value === 'string' && /^Bearer\s+\S+/i.test(value))))) throw invalid()
  return { schema_version: 1, project_id: projectId, workflow_ref: run.workflow_ref, ...snapshot }
}
const scheduleDate = z.string().regex(/^20\d{2}-\d{2}-\d{2}(?![\s\S])/).refine((value) => {
  const date = new Date(`${value}T00:00:00Z`)
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value
})
const scheduleInstant = z.string().regex(/^20\d{2}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,3})?Z(?![\s\S])/)
  .refine((value) => scheduleDate.safeParse(value.slice(0, 10)).success && Number.isFinite(Date.parse(value)))
function canonicalScheduleTimezone(value) {
  try { return new Intl.DateTimeFormat('en-US', { timeZone: value }).resolvedOptions().timeZone } catch { return null }
}
const scheduleTimezone = z.string().min(1).max(100).regex(/^[A-Za-z][A-Za-z0-9._+-]*(?:\/[A-Za-z0-9._+-]+)*(?![\s\S])/).refine((value) =>
  value === value.trim() && canonicalScheduleTimezone(value) !== null)
const scheduleHour = z.number().int().min(0).max(23)
const scheduleMinute = z.number().int().min(0).max(59)
const schedulePreviewInput = z.strictObject({ schema_version: z.literal(1),
  schedule: z.strictObject({ kind: z.literal('daily'), timezone: scheduleTimezone, hour: scheduleHour, minute: scheduleMinute }),
  after: scheduleInstant,
})
const schedulePreviewResponse = z.strictObject({ schema_version: z.literal(1), preview_only: z.literal(true),
  occurrence: z.strictObject({ scheduledLocalDate: scheduleDate, instant: scheduleInstant, timezone: scheduleTimezone,
    hour: scheduleHour, minute: scheduleMinute, occurrenceKey: z.string().max(256) }),
})
export function validateWorkflowSchedulePreviewInput(value) {
  const body = parse(schedulePreviewInput, value)
  boundedIntegrationBody(body, 2048)
  return body
}
export function validateWorkflowSchedulePreview(value, input) {
  const body = validateWorkflowSchedulePreviewInput(input)
  const result = parse(schedulePreviewResponse, value)
  const occurrence = result.occurrence
  if (occurrence.timezone !== canonicalScheduleTimezone(body.schedule.timezone) ||
      canonicalScheduleTimezone(occurrence.timezone) !== occurrence.timezone ||
      occurrence.hour !== body.schedule.hour || occurrence.minute !== body.schedule.minute ||
      Date.parse(occurrence.instant) <= Date.parse(body.after) ||
      occurrence.occurrenceKey !== JSON.stringify(['daily', occurrence.timezone, occurrence.hour, occurrence.minute, occurrence.scheduledLocalDate])) throw invalid()
  return result
}
const materialLineage = z.strictObject({ kind: z.literal('project_material'), material_id: z.string().regex(UUID),
  sha256: z.string().regex(/^[0-9a-f]{64}(?![\s\S])/), byte_length: z.number().int().min(1).max(8388608) })
const forbiddenPointerKeys = new Set(['__proto__', 'prototype', 'constructor'])
export function canonicalRecordsPointer(value) {
  if (typeof value !== 'string' || value.length > 1024 || (value !== '' && !value.startsWith('/')) || /~(?:[^01]|$)/.test(value)) throw invalid()
  const parts = value === '' ? [] : value.slice(1).split('/').map((part) => part.replace(/~1/g, '/').replace(/~0/g, '~'))
  if (parts.length > 32 || parts.some((part) => forbiddenPointerKeys.has(part))) throw invalid()
  return parts.length ? '/' + parts.map((part) => part.replace(/~/g, '~0').replace(/\//g, '~1')).join('/') : ''
}
export function recordsAtOriginal(original, pointer) {
  const canonical = canonicalRecordsPointer(pointer)
  let value = original
  for (const part of canonical === '' ? [] : canonical.slice(1).split('/').map((key) => key.replace(/~1/g, '/').replace(/~0/g, '~'))) {
    if (value === null || typeof value !== 'object' || !Object.hasOwn(value, part)) throw invalid()
    value = value[part]
  }
  return value
}
const selectedMarker = z.strictObject({ schema: z.literal('leaf.selected-records-reference.v1'),
  records_pointer: z.string(), row_count: z.number().int().nonnegative() })
const materialContext = z.strictObject({ schema: z.literal('leaf.project-material-context.v1'), source: materialLineage,
  selection: z.strictObject({ records_pointer: z.string() }), row_count: z.number().int().nonnegative(), envelope: z.unknown() })
  .superRefine((value, ctx) => {
    try {
      boundedIntegrationBody(value)
      const pointer = canonicalRecordsPointer(value.selection.records_pointer)
      if (!pointer || pointer !== value.selection.records_pointer) throw invalid()
      const marker = parse(selectedMarker, recordsAtOriginal(value.envelope, pointer))
      if (marker.records_pointer !== pointer || marker.row_count !== value.row_count) throw invalid()
    } catch { ctx.addIssue({ code: 'custom', message: 'Material context is unavailable or too large.' }) }
  })
const metadataBase = z.object({
  reference: IntegrationRefV1, revision, title: z.string().min(1).max(120),
  fields: z.array(DatasetFieldV1).min(1).max(100).refine((fields) => new Set(fields.map((field) => field.id)).size === fields.length),
  lastAttempt: z.unknown(), freshness: z.unknown(),
  material_context: materialContext.optional(),
})

const title = z.string().min(1).max(120)
const authKind = z.enum(['none', 'bearer', 'api_key'])
const refResult = z.object({ reference: IntegrationRefV1, revision })
const importResult = z.object({ reference: IntegrationRefV1.nullable(), revision: revision.nullable(),
  issues: z.array(z.object({ code: z.string().min(1).max(128), summary: z.string().max(1000) })).max(100),
}).refine((value) => (value.reference === null) === (value.revision === null))
const connectorMetadata = z.object({ id: slug, title, state: z.enum(['draft', 'published', 'retired']),
  reference: IntegrationRefV1, revision, auth_kind: authKind, operation_count: z.number().int().min(1).max(100),
  draft_definition: ConnectorDefinitionV1.optional(),
})
const publishedMetadata = connectorMetadata.omit({ draft_definition: true }).extend({
  definition: ConnectorDefinitionV1,
  operationReferences: z.array(IntegrationRefV1).min(1).max(100)
    .refine((refs) => new Set(refs.map((ref) => ref.id)).size === refs.length),
})
// Owner HTTP summaries are public projections, never the private ConnectionV1 storage object.
const ownerConnection = z.object({ id: slug, title, revision, state: ConnectionV1.shape.state,
  health: ConnectionV1.shape.health, cleanup: z.enum(['complete', 'needs-attention']),
  connector_ref: IntegrationRefV1, origin: ConnectionV1.shape.origin, auth_kind: authKind,
  credential_purposes: z.array(z.enum(['access_token', 'api_key'])).max(2).refine((values) => new Set(values).size === values.length),
  operation_ids: z.array(slug).min(1).max(100).refine((ids) => new Set(ids).size === ids.length),
  grant_revision: revision, owner_id: z.string().uuid(), provider_account_id: z.string().min(1).max(256).nullable(),
  identity_verified: z.boolean(),
}).refine((value) => (!value.identity_verified || value.provider_account_id !== null) &&
  (value.state !== 'revoked' || value.health.code === 'revoked') && value.credential_purposes.every((purpose) =>
    (value.auth_kind === 'bearer' && purpose === 'access_token') || (value.auth_kind === 'api_key' && purpose === 'api_key')))
// No dataset sync receipt is exported by the vendored contract. Project the host's public evidence.
const instant = ConnectionV1.shape.health.shape.checked_at.unwrap()
const syncReceipt = z.object({ id: z.string().uuid(), started_at: instant, finished_at: instant,
  actor_id: z.string().uuid(), binding_id: z.string().uuid(), connector_ref: IntegrationRefV1,
  operation_ref: IntegrationRefV1, dataset_ref: IntegrationRefV1, transform_ref: IntegrationRefV1,
  source_outcome: z.enum(['success', 'failure']), outcome: z.enum(['success', 'failure']),
  row_count: z.number().int().min(0).max(250), failure_code: z.enum(['destination_refused', 'timeout', 'response_too_large',
    'invalid_response', 'auth', 'quota', 'transient', 'cancelled', 'invalid_records', 'materialization_too_large']).nullable(),
  retryAfterMs: z.number().int().min(0).max(Number.MAX_SAFE_INTEGER).optional(),
}).refine((receipt) => {
  const [start, startFraction = ''] = receipt.started_at.slice(0, -1).split('.')
  const [end, endFraction = ''] = receipt.finished_at.slice(0, -1).split('.')
  const width = Math.max(startFraction.length, endFraction.length)
  return (start < end || (start === end && startFraction.padEnd(width, '0') <= endFraction.padEnd(width, '0'))) &&
    (receipt.outcome === 'success' ? receipt.source_outcome === 'success' && receipt.failure_code === null :
      receipt.row_count === 0 && receipt.failure_code !== null)
})
const syncResult = refResult.extend({ receipt: syncReceipt, status: z.enum(['ready', 'empty', 'stale', 'unavailable']) })
  .refine((value) => sameRef(value.reference, value.receipt.dataset_ref) &&
    (value.receipt.outcome === 'success' ? value.status === (value.receipt.row_count ? 'ready' : 'empty') :
      ['stale', 'unavailable'].includes(value.status)))
const derivedMetadata = z.strictObject({
  reference: metadataBase.shape.reference, revision, title: metadataBase.shape.title,
  fields: metadataBase.shape.fields, derivation: DatasetDerivationLineageV1,
  input_freshness: z.array(z.strictObject({ alias: z.enum(['primary', 'events', 'domain']),
    semantic_digest: IntegrationRefV1.shape.digest, freshness: DatasetReadV1.shape.freshness })).min(1).max(2),
  diagnostics: z.strictObject({ excluded_domain_rows: z.number().int().min(0).max(100000),
    null_event_time_rows: z.number().int().min(0).max(100000) }),
  computed_at: instant, freshness: DatasetReadV1.shape.freshness,
  lastAttempt: z.strictObject({ outcome: z.literal('success'), row_count: z.number().int().min(0).max(100000) }),
}).superRefine((value, ctx) => {
  const aliases = value.input_freshness.map(input => input.alias)
  if (value.reference.digest !== value.derivation.derivation_digest
    || new Set(aliases).size !== aliases.length || aliases.length !== value.derivation.inputs.length
    || value.derivation.inputs.some(input => !aliases.includes(input.alias))) {
    ctx.addIssue({ code: 'custom', message: 'Derived metadata evidence does not match its lineage.' })
  }
})
const materialMetadata = z.strictObject({
  reference: metadataBase.shape.reference, revision, title: metadataBase.shape.title,
  fields: metadataBase.shape.fields, material_lineage: materialLineage,
  material_context: materialContext.optional(),
  lastAttempt: z.strictObject({ outcome: z.literal('success'), row_count: z.number().int().min(0).max(100000) }),
  freshness: DatasetReadV1.shape.freshness,
}).superRefine((value, ctx) => {
  const context = value.material_context
  if (context && (context.row_count !== value.lastAttempt.row_count ||
    ['kind', 'material_id', 'sha256', 'byte_length'].some(key => context.source[key] !== value.material_lineage[key]))) {
    ctx.addIssue({ code: 'custom', message: 'Material metadata evidence does not match its lineage.' })
  }
})
function metadataVariant(raw) {
  // Select before parsing: invalid tagged evidence cannot fall back to a raw
  // schema that strips it. Raw connector receipts keep their checks.
  return z.unknown().transform((value, ctx) => {
    const derived = value && typeof value === 'object' && ['derivation', 'input_freshness', 'diagnostics', 'computed_at']
      .some(key => Object.hasOwn(value, key))
    const material = value && typeof value === 'object' && Object.hasOwn(value, 'material_lineage')
    const result = (material ? materialMetadata : derived ? derivedMetadata : raw).safeParse(value)
    if (result.success) return result.data
    ctx.addIssue({ code: 'custom', message: 'Dataset metadata is invalid.' })
    return z.NEVER
  })
}
const metadata = metadataVariant(metadataBase)
const datasetMetadata = metadataVariant(metadataBase.extend({ lastAttempt: syncReceipt.nullable(),
  freshness: DatasetReadV1.shape.freshness.nullable() }))
const registrationSchema = z.strictObject({ definition: DatasetDefinitionV1, mapping: TransformMappingV1 })
  .refine(({ definition, mapping }) => definition.fields.length === mapping.fields.length &&
    definition.fields.every((field) => mapping.fields.some((entry) => entry.field_id === field.id)) &&
    definition.lineage.transform_ref === undefined)

// Host-only lineage branch; safeExtend retains every common public refinement.
const materialDefinition = DatasetDefinitionV1.safeExtend({ lineage: materialLineage })
const materialImport = z.strictObject({ definition: materialDefinition, mapping: TransformMappingV1,
  selection: z.strictObject({ records_pointer: z.string() }).optional() })
  .refine(({ definition, mapping }) => definition.fields.length === mapping.fields.length &&
    definition.fields.every((field) => mapping.fields.some((entry) => entry.field_id === field.id)))
export function validateMaterialImport(value) {
  const body = parse(materialImport, value)
  if (body.selection) {
    const pointer = canonicalRecordsPointer(body.selection.records_pointer)
    if (pointer) body.selection = { records_pointer: pointer }
    else delete body.selection
  }
  boundedIntegrationBody(body, 65536)
  return body
}

export function boundedIntegrationBody(body, limit = 262144) {
  let encoded
  try { encoded = JSON.stringify(body) } catch { throw invalid() }
  if (typeof encoded !== 'string' || new TextEncoder().encode(encoded).byteLength > limit) throw invalid()
  return encoded
}
export function validateDatasetRegistration(value) {
  const body = parse(registrationSchema, value)
  boundedIntegrationBody(body, 163840)
  return body
}

export class IntegrationError extends Error {
  constructor(status = 0, message = 'Integrations are unavailable. Please retry.') {
    super(message)
    this.status = status
    this.dispatched = false
    this.retryable = status === 0 || status === 408 || status === 429 || status >= 500
  }
}
export function integrationRequestError(status, method, path) {
  const resource = path.includes('/elements') ? 'saved view' : path.includes('/connections') ? 'connection' :
    path.includes('workflow') ? 'workflow' : path.includes('/datasets') ? 'dataset' : 'integration'
  const action = method === 'GET' ? 'read' : method === 'DELETE' ? 'remove' : 'save or run'
  return new IntegrationError(status, status === 401 ? 'Sign in again to continue.' :
    status === 403 ? `You do not have permission to ${action} this ${resource}. Ask a project owner for access.` :
    status === 404 ? `This ${resource} could not be found. Check your selection before continuing.` :
    status === 409 ? `This ${resource} conflicts with a saved record. Review the current record before continuing.` :
    status === 400 || status === 422 ? 'Check the entered values before continuing.' :
    status === 429 ? 'Too many requests. Wait a moment before trying again.' :
    status >= 500 || status === 408 ? 'The service is temporarily unavailable. Try again shortly.' :
    'This request cannot be completed. Ask a project owner for help.')
}
const invalid = () => new IntegrationError(0, 'The integration response or request was invalid.')
function parse(schema, value) {
  const result = schema.safeParse(value)
  if (!result.success) throw invalid()
  return result.data
}
export function integrationOrigin(value) {
  if (typeof value !== 'string' || !/^https:\/\/[^/?#@\\\s]+$/.test(value)) return null
  try {
    const url = new URL(value)
    return url.protocol === 'https:' && !url.username && !url.password && url.origin === value ? value : null
  } catch { return null }
}
async function boundedJson(response, signal) {
  if (!response.body?.getReader) throw invalid()
  const reader = response.body.getReader()
  const abort = () => { reader.cancel().catch(() => {}) }
  signal.addEventListener('abort', abort, { once: true })
  const chunks = []
  let size = 0
  try {
    if (!/^application\/(?:json|[a-z0-9.+-]+\+json)(?:\s*;|$)/i.test(response.headers.get('content-type') || '')) throw invalid()
    if (Number(response.headers.get('content-length')) > 262144) throw new IntegrationError(0, 'Integration data is too large to display. The original and last valid dataset are retained.')
    while (true) {
      if (signal.aborted) throw new DOMException('Aborted', 'AbortError')
      const { done, value } = await reader.read()
      if (done) break
      size += value.byteLength
      if (size > 262144) throw new IntegrationError(0, 'Integration data is too large to display. The original and last valid dataset are retained.')
      chunks.push(value)
    }
    if (signal.aborted) throw new DOMException('Aborted', 'AbortError')
    const bytes = new Uint8Array(size)
    let offset = 0
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength }
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
  } catch (error) {
    await reader.cancel().catch(() => {})
    if (error instanceof IntegrationError || error?.name === 'AbortError') throw error
    throw invalid()
  } finally { signal.removeEventListener('abort', abort); reader.releaseLock() }
}

export function createIntegrationsClient({ origin = import.meta.env.VITE_INTEGRATIONS_API_ORIGIN, fetchImpl = globalThis.fetch } = {}) {
  const destination = integrationOrigin(origin)
  async function request(projectId, path, { signal, method = 'GET', body, match, bodyLimit = 262144 } = {}) {
    if (!destination) {
      const error = new IntegrationError(0, 'Integrations are not set up for this site. Ask your administrator to enable them.')
      error.retryable = false
      throw error
    }
    if (!UUID.test(projectId) || !signal) throw invalid()
    if (signal.aborted) throw new DOMException('Aborted', 'AbortError')
    const encoded = body === undefined ? undefined : boundedIntegrationBody(body, bodyLimit)
    const authority = serviceRequestAuthority()
    const service = authority.mode === true
    const auth = authHeaders()
    if (service ? !authority.identity || auth.Authorization !== `LeafServiceSession ${authority.selector}`
      : !/^Bearer \S+(?![\s\S])/.test(auth.Authorization || '')) throw new IntegrationError(401, 'Sign in to view integrations.')
    // Check the bearer we will actually send. Another tab can replace leaf.jwt.
    if (!service && isInvestorToken(auth.Authorization.slice('Bearer '.length))) {
      throw new IntegrationError(403, 'Integrations are unavailable in the view-only demo.')
    }
    try {
      const response = await fetchImpl(`${service ? '' : destination}/api/v1/projects/${projectId}${path}`, {
        method, signal, credentials: service ? 'same-origin' : 'omit', redirect: 'error', cache: 'no-store',
        headers: { ...auth, Accept: 'application/json',
          ...(service ? { 'X-Leaf-Integration-Origin': destination } : {}),
          ...(body ? { 'Content-Type': 'application/json' } : {}), ...(match !== undefined ? { 'If-Match': String(match) } : {}) },
        ...(body ? { body: encoded } : {}),
      })
      if (service) rememberServiceResponse(response, authority)
      noteUnauthorized(response, 'integrations', auth.Authorization, { fatal: false })
      if (!response.ok) {
        const failure = integrationRequestError(response.status, method, path)
        if (method === 'POST' && path === '/integrations/dataset-imports' && [400, 422].includes(response.status)) {
          try {
            const value = await boundedJson(response, signal)
            if (Array.isArray(value?.errors)) {
              const details = value.errors.slice(0, 100).filter(item => item &&
                typeof item.field === 'string' && /^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(item.field) &&
                !['__proto__', 'prototype', 'constructor'].includes(item.field) &&
                Number.isSafeInteger(item.row) && item.row >= 0 &&
                typeof item.reason === 'string' && item.reason.length > 0 && item.reason.length <= 160 &&
                !/[\u0000-\u001f\u007f]/.test(item.reason))
                .map(({ field, row, reason }) => ({ field, row, reason }))
              if (details.length) {
                failure.errors = details
                failure.message = details.map(item => `Field ${item.field}, row ${item.row}: ${item.reason}`).join(' ')
              }
            }
          } catch (error) { if (error?.name === 'AbortError') throw error }
        } else response.body?.cancel?.().catch(() => {})
        throw failure
      }
      return await boundedJson(response, signal)
    } catch (error) {
      const safe = error instanceof IntegrationError || error?.name === 'AbortError' ? error : new IntegrationError()
      safe.dispatched = method !== 'GET'
      throw safe
    }
  }
  async function setupResponse(schema, id, path, options, check = () => true) {
    const value = await request(id, `/integrations/${path}`, options)
    try {
      const result = parse(schema, value)
      if (!check(result)) throw invalid()
      return result
    } catch (error) { error.dispatched = options?.method !== undefined && options.method !== 'GET'; throw error }
  }
  const list = async (projectId, resource, schema, { signal, after, limit = 25 } = {}) => {
    if (!Number.isInteger(limit) || limit < 1 || limit > 100 || (after !== undefined && (typeof after !== 'string' || after.length > 2048))) throw invalid()
    const query = new URLSearchParams({ limit: String(limit) })
    if (after !== undefined) query.set('after', after)
    return parse(page(schema), await request(projectId, `/integrations/${resource}?${query}`, { signal }))
  }
  return {
    available: Boolean(destination),
    ...createProjectLogRetentionMethods(request, invalid),
    async listManualWorkflowRunsV2(id, { signal, after, limit = 25 } = {}) {
      if (!Number.isInteger(limit) || limit < 1 || limit > 50 ||
          (after !== undefined && !workflowCursor.safeParse(after).success)) throw invalid()
      const query = new URLSearchParams({ limit: String(limit) })
      if (after !== undefined) query.set('after', after)
      return setupResponse(ManualWorkflowHistoryPageV2, id, `manual-workflow-runs-v2?${query}`, { signal, method: 'GET' })
    },
    async getManualWorkflowRunV2(id, runId, { signal } = {}) {
      if (!UUID.test(runId)) throw invalid()
      return setupResponse(IntegrationManualWorkflowSnapshotV2, id, `manual-workflow-runs-v2/${runId}`, { signal, method: 'GET' },
        (value) => value.run.run_id === runId)
    },
    async cancelManualWorkflowRun(id, runId, input, { signal } = {}) {
      const body = parse(IntegrationManualWorkflowCancellationRequestV1, input)
      if (!UUID.test(runId) || body.run_id !== runId) throw invalid()
      return setupResponse(IntegrationManualWorkflowCancellationResultV1, id, `manual-workflow-runs-v2/${runId}/cancel`,
        { signal, method: 'POST', body },
        (value) => value.snapshot.run.run_id === runId && value.snapshot.run.revision >= body.expected_revision)
    },
    async reconcileManualWorkflowStepV2(id, runId, stepId, input, { signal } = {}) {
      if (!UUID.test(runId)) throw invalid()
      parse(slug, stepId)
      const body = parse(z.strictObject({}), input)
      return setupResponse(IntegrationActionSnapshotV1, id, `manual-workflow-runs-v2/${runId}/steps/${stepId}/reconcile`,
        { signal, method: 'POST', body })
    },
    async getWebhookReceipt(id, registrationId, deliveryId, { signal } = {}) {
      const input = validateWebhookReceiptInput({ registrationId, deliveryId })
      const value = await request(id, `/integrations/webhook-registrations/${input.registrationId}/deliveries/${input.deliveryId}`, { signal })
      return validateWebhookReceipt(value, input)
    },
    async previewWorkflowSchedule(id, input, { signal } = {}) {
      const body = validateWorkflowSchedulePreviewInput(input)
      const value = await request(id, '/integrations/workflow-schedule-preview', { signal, method: 'POST', body, bodyLimit: 2048 })
      return validateWorkflowSchedulePreview(value, body)
    },
    async listManualWorkflowRuns(id, { signal, after, limit = 25 } = {}) {
      if (!Number.isInteger(limit) || limit < 1 || limit > 50 ||
          (after !== undefined && !workflowCursor.safeParse(after).success)) throw invalid()
      const query = new URLSearchParams({ limit: String(limit) })
      if (after !== undefined) query.set('after', after)
      return setupResponse(ManualWorkflowHistoryPage, id, `manual-workflow-runs?${query}`, { signal, method: 'GET' })
    },
    async getActionCatalog(id, { signal, after, limit = 25 } = {}) {
      if (!Number.isInteger(limit) || limit < 1 || limit > 50 || (after !== undefined &&
          (typeof after !== 'string' || !/^[A-Za-z0-9_-]{1,1024}(?![\s\S])/.test(after)))) throw invalid()
      const query = new URLSearchParams({ limit: String(limit) })
      if (after !== undefined) query.set('after', after)
      return setupResponse(IntegrationActionCatalogV1, id, `action-catalog?${query}`, { signal, method: 'GET' })
    },
    async registerManualWorkflow(id, input, options) {
      const body = parse(IntegrationManualWorkflowDefinitionV1, input)
      return setupResponse(IntegrationRefV1, id, 'manual-workflows', { ...options, method: 'POST', body, bodyLimit: 65536 },
        (value) => value.id === body.id && value.version === body.version)
    },
    async registerWorkflowScheduleDraft(id, input, { signal } = {}) {
      const body = parse(IntegrationWorkflowScheduleDraftV1, input)
      return setupResponse(IntegrationRefV1, id, 'manual-workflow-schedule-drafts', { signal, method: 'POST', body, bodyLimit: 65536 },
        (value) => value.id === body.id && value.version === body.version)
    },
    async getWorkflowScheduleDraft(id, reference, { signal } = {}) {
      const ref = parse(IntegrationRefV1, reference)
      return setupResponse(IntegrationWorkflowScheduleDraftV1, id,
        `manual-workflow-schedule-drafts/${ref.id}/versions/${ref.version}?digest=${encodeURIComponent(ref.digest)}`,
        { signal, method: 'GET' }, (value) => value.id === ref.id && value.version === ref.version)
    },
    async listWorkflowScheduleDrafts(id, { signal, limit = 25, after } = {}) {
      if (!Number.isInteger(limit) || limit < 1 || limit > 25 || (after !== undefined &&
          (typeof after !== 'string' || after.length === 0 || after.length > 2048))) throw invalid()
      const query = new URLSearchParams({ limit: String(limit) })
      if (after !== undefined) query.set('after', after)
      const value = await request(id, `/integrations/manual-workflow-schedule-drafts?${query}`, { signal })
      const result = parseScheduleDraftReferencePage(value, after)
      if (!result || result.references.length > limit) throw invalid()
      return result
    },
    async getManualWorkflowDefinition(id, reference, options) {
      const ref = parse(IntegrationRefV1, reference)
      return setupResponse(IntegrationManualWorkflowDefinitionV1, id,
        `manual-workflows/${ref.id}/versions/${ref.version}?digest=${encodeURIComponent(ref.digest)}`,
        { ...options, method: 'GET', body: undefined },
        (value) => value.id === ref.id && value.version === ref.version)
    },
    async submitManualWorkflow(id, input, options) {
      const body = parse(IntegrationManualWorkflowSubmissionV1, input)
      return setupResponse(IntegrationManualWorkflowSubmissionResultV1, id, 'manual-workflow-runs',
        { ...options, method: 'POST', body },
        (value) => value.status !== 'admitted' || sameRef(value.run.workflow_ref, body.workflow_ref))
    },
    async getManualWorkflowRun(id, runId, options) {
      if (!UUID.test(runId)) throw invalid()
      return setupResponse(IntegrationManualWorkflowSnapshotV1, id, `manual-workflow-runs/${runId}`, { ...options, method: 'GET', body: undefined },
        (value) => value.run.run_id === runId)
    },
    async resumeManualWorkflowRun(id, runId, input, options) {
      if (!UUID.test(runId)) throw invalid()
      const body = parse(z.strictObject({}), input)
      return setupResponse(IntegrationManualWorkflowSnapshotV1, id, `manual-workflow-runs/${runId}/resume`, { ...options, method: 'POST', body },
        (value) => value.run.run_id === runId)
    },
    async reconcileManualWorkflowStep(id, runId, stepId, input, options) {
      if (!UUID.test(runId)) throw invalid()
      parse(slug, stepId)
      const body = parse(z.strictObject({}), input)
      return setupResponse(IntegrationActionSnapshotV1, id, `manual-workflow-runs/${runId}/steps/${stepId}/reconcile`, { ...options, method: 'POST', body })
    },
    async importConnector(id, input, options) {
      const body = parse(z.strictObject({ document: z.record(z.string(), z.unknown()), options: z.strictObject({ id: slug, title,
        origin: ConnectionV1.shape.origin.optional() }) }), input)
      if (!/^3\.(0|1)\.[0-9]+$/.test(body.document.openapi || '')) throw invalid()
      return setupResponse(importResult, id, 'connectors/import', { ...options, method: 'POST', body },
        (result) => result.reference === null || result.reference.id === body.options.id)
    },
    async getConnector(id, connectorId, options) {
      parse(slug, connectorId)
      return setupResponse(connectorMetadata, id, `connectors/${connectorId}`, options,
        (value) => value.id === connectorId && value.reference.id === connectorId && (!value.draft_definition ||
          (value.state === 'draft' && value.draft_definition.state === 'draft' && value.draft_definition.id === connectorId && value.draft_definition.version === value.reference.version &&
           value.draft_definition.operations.length === value.operation_count && value.draft_definition.auth.kind === value.auth_kind)))
    },
    async publishConnector(id, connectorId, input, options) {
      parse(slug, connectorId)
      const body = parse(z.strictObject({ version: revision, expectedRevision: revision, readOperationIds: operationIds }), input)
      return setupResponse(refResult, id, `connectors/${connectorId}/publish`, { ...options, method: 'POST', body },
        (value) => value.reference.id === connectorId && value.reference.version === body.version)
    },
    async getConnectorVersion(id, connectorId, version, options) {
      parse(slug, connectorId); parse(revision, version)
      return setupResponse(publishedMetadata, id, `connectors/${connectorId}/versions/${version}`, options,
        (value) => value.id === connectorId && value.reference.id === connectorId && value.reference.version === version &&
          value.state === 'published' && value.definition.id === connectorId && value.definition.version === version && value.definition.state === 'published' &&
          value.definition.auth.kind === value.auth_kind && value.operation_count === value.definition.operations.length &&
          value.operationReferences.length === value.operation_count && value.definition.operations.every((operation) =>
            value.operationReferences.some((ref) => ref.id === operation.id && ref.version === version)))
    },
    async createConnection(id, input, options) {
      const body = parse(z.strictObject({ id: slug, title, connectorRef: IntegrationRefV1, origin: ConnectionV1.shape.origin,
        operationIds }), input)
      return setupResponse(ownerConnection, id, 'connections', { ...options, method: 'POST', body },
        (value) => value.id === body.id && value.title === body.title && sameRef(value.connector_ref, body.connectorRef) &&
          value.origin === body.origin && value.operation_ids.length === body.operationIds.length &&
          body.operationIds.every((operationId) => value.operation_ids.includes(operationId)))
    },
    async getConnectionSummary(id, connectionId, options) {
      parse(slug, connectionId)
      return setupResponse(ownerConnection, id, `connections/${connectionId}`, options, (value) => value.id === connectionId)
    },
    async issueVercelConnection(id, connectionId, input, options) {
      parse(slug, connectionId)
      const body = parse(z.strictObject({ expectedRevision: revision }), input)
      return setupResponse(vercelIssue, id, `connections/${connectionId}/vercel/attempt`,
        { ...options, method: 'POST', body, bodyLimit: 4096 })
    },
    async completeVercelConnection(id, connectionId, input, options) {
      parse(slug, connectionId)
      const body = parse(z.strictObject({ expectedRevision: revision, state: vercelState, code: vercelCode, configurationId: vercelId }), input)
      return setupResponse(vercelCompletion, id, `connections/${connectionId}/vercel/complete`,
        { ...options, method: 'POST', body, bodyLimit: 4096 },
        (value) => value.configurationId === body.configurationId && value.revision > body.expectedRevision)
    },
    async listVercelProjects(id, connectionId, input, options) {
      parse(slug, connectionId)
      const query = parse(z.strictObject({ expectedRevision: vercelReadRevision, search: vercelSearch.optional() }), input)
      const params = new URLSearchParams({ expectedRevision: String(query.expectedRevision) })
      if (query.search !== undefined) params.set('search', query.search)
      return setupResponse(vercelProjectList, id, `connections/${connectionId}/vercel/projects?${params}`,
        { signal: options?.signal, method: 'GET', bodyLimit: 4096 }, (value) => value.revision === query.expectedRevision)
    },
    async selectVercelProject(id, connectionId, input, options) {
      parse(slug, connectionId)
      const body = parse(z.strictObject({ expectedRevision: vercelWriteRevision, projectId: vercelId, search: vercelSearch.optional() }), input)
      return setupResponse(vercelDestinationRead, id, `connections/${connectionId}/vercel/destination`,
        { signal: options?.signal, method: 'PUT', body, bodyLimit: 4096 },
        (value) => value.revision > body.expectedRevision && value.destination?.projectId === body.projectId)
    },
    async getVercelDestination(id, connectionId, options) {
      parse(slug, connectionId)
      return setupResponse(vercelDestinationRead, id, `connections/${connectionId}/vercel/destination`,
        { signal: options?.signal, method: 'GET', bodyLimit: 4096 })
    },
    async getVercelPreviewPermission(id, connectionId, { signal } = {}) {
      parse(slug, connectionId)
      return setupResponse(vercelPreviewPermission, id, `connections/${connectionId}/vercel/preview-permission`, { signal, method: 'GET' })
    },
    async enableVercelPreviews(id, connectionId, input, { signal } = {}) {
      parse(slug, connectionId)
      const body = parse(z.strictObject({ expectedConnectionRevision: vercelReadRevision, expectedGrantRevision: revision }), input)
      return setupResponse(vercelPreviewPermission, id, `connections/${connectionId}/vercel/preview-permission`,
        { signal, method: 'PUT', body, bodyLimit: 4096 }, (value) => value.enabled &&
          value.revision >= body.expectedConnectionRevision && value.grantRevision >= body.expectedGrantRevision)
    },
    async createVercelPreviewRun(id, input, { signal } = {}) {
      const body = parse(z.strictObject({ runId: previewRunId, connectionId: slug, savedRevision: revision,
        expectedConnectionRevision: vercelReadRevision, expectedGrantRevision: revision }), input)
      return setupResponse(vercelPreviewRun, id, 'vercel-preview-runs', { signal, method: 'POST', body, bodyLimit: 4096 },
        (value) => value.runId === body.runId && value.savedRevision === body.savedRevision)
    },
    async getVercelPreviewRun(id, runId, savedRevision, { signal } = {}) {
      const expected = parse(previewBinding, { runId, savedRevision })
      return setupResponse(vercelPreviewRun, id, `vercel-preview-runs/${expected.runId}`, { signal, method: 'GET' },
        (value) => value.runId === expected.runId && value.savedRevision === expected.savedRevision)
    },
    async observeVercelPreviewRun(id, runId, savedRevision, { signal } = {}) {
      const expected = parse(previewBinding, { runId, savedRevision })
      return setupResponse(vercelPreviewRun, id, `vercel-preview-runs/${expected.runId}/observe`,
        { signal, method: 'POST', body: {}, bodyLimit: 1024 },
        (value) => value.runId === expected.runId && value.savedRevision === expected.savedRevision)
    },
    async revokeConnection(id, connectionId, expectedRevision, options) {
      parse(slug, connectionId); parse(revision, expectedRevision)
      return setupResponse(ownerConnection, id, `connections/${connectionId}`,
        { ...options, method: 'DELETE', match: expectedRevision, body: undefined },
        (value) => value.id === connectionId && value.state === 'revoked' && value.revision >= expectedRevision)
    },
    async setConnectionCredential(id, connectionId, input, options) {
      parse(slug, connectionId)
      const body = parse(z.strictObject({ purpose: z.enum(['access_token', 'api_key']), value: z.string().min(1), expectedRevision: revision }), input)
      if (new TextEncoder().encode(body.value).byteLength > 16384) throw invalid()
      boundedIntegrationBody(body, 131072)
      return setupResponse(ownerConnection, id, `connections/${connectionId}/credential`, { ...options, method: 'PUT', body, bodyLimit: 131072 },
        (value) => value.id === connectionId && value.revision > body.expectedRevision && value.credential_purposes.includes(body.purpose))
    },
    async registerDataset(id, input, options) {
      const body = validateDatasetRegistration(input)
      return setupResponse(refResult, id, 'datasets', { ...options, method: 'POST', body, bodyLimit: 163840 },
        (value) => value.reference.id === body.definition.id && value.reference.version === body.definition.version)
    },
    async importProjectMaterial(id, input, { signal } = {}) {
      const body = validateMaterialImport(input)
      return setupResponse(z.strictObject({ reference: IntegrationRefV1, revision,
        rowCount: z.number().int().nonnegative(), status: z.literal('complete') }), id, 'dataset-imports',
      { signal, method: 'POST', body, bodyLimit: 65536 },
      (value) => value.reference.id === body.definition.id && value.reference.version === body.definition.version)
    },
    async getDatasetDerivationCapabilities(id, options) {
      return setupResponse(DatasetDerivationCapabilitiesV1, id, 'dataset-derivations/capabilities', options)
    },
    async createDatasetDerivation(id, input, options) {
      const body = parse(DatasetDerivationRequestV1, input)
      return setupResponse(DatasetDerivationResultV1, id, 'dataset-derivations',
        { ...options, method: 'POST', body, bodyLimit: 163840 },
        value => value.reference.id === body.output.id && value.reference.version === body.output.version)
    },
    async getDataset(id, reference, { revision: expected, ...options } = {}) {
      const ref = parse(IntegrationRefV1, reference)
      if (expected !== undefined) parse(revision, expected)
      return setupResponse(datasetMetadata, id, `datasets/${ref.id}/versions/${ref.version}${expected === undefined ? '' : `?revision=${expected}`}`, options,
        (value) => sameRef(value.reference, ref) && (expected === undefined || value.revision === expected) &&
          (value.derivation !== undefined || value.material_lineage !== undefined || !value.lastAttempt || sameRef(value.lastAttempt.dataset_ref, ref)))
    },
    async getDatasetVersion(id, datasetId, version, options) {
      parse(slug, datasetId); parse(revision, version)
      return setupResponse(datasetMetadata, id, `datasets/${datasetId}/versions/${version}`, options,
        (value) => value.reference.id === datasetId && value.reference.version === version &&
          (value.derivation !== undefined || value.material_lineage !== undefined || !value.lastAttempt || sameRef(value.lastAttempt.dataset_ref, value.reference)))
    },
    async syncDataset(id, reference, options) {
      const ref = parse(IntegrationRefV1, reference)
      return setupResponse(syncResult, id, `datasets/${ref.id}/versions/${ref.version}/sync`, { ...options, method: 'POST', body: {} },
        (value) => sameRef(value.reference, ref))
    },
    async getScope(projectId, options) {
      const scope = parse(scopeSchema, await request(projectId, '/scope', options))
      if (scope.projectId.toLowerCase() !== projectId.toLowerCase()) throw invalid()
      return scope
    },
    listDatasets: (id, options) => list(id, 'datasets', metadata, options),
    listElements: (id, options) => list(id, 'elements', savedSchema, options),
    async getConnection(id, connectionId, options) {
      parse(ConnectionV1.shape.id, connectionId)
      const connection = parse(connectionSchema, await request(id, `/integrations/connections/${connectionId}`, options))
      if (connection.id !== connectionId) throw invalid()
      return connection
    },
    async submitAction(id, submission, options) {
      const body = parse(IntegrationActionSubmissionV1, submission)
      const result = parse(IntegrationActionSubmissionResultV1, await request(id, '/integrations/actions', { ...options, method: 'POST', body }))
      if (result.status === 'admitted' && !actionRunMatches(result.run, body)) throw invalid()
      return result
    },
    async getAction(id, runId, options) {
      if (!UUID.test(runId)) throw invalid()
      const snapshot = parse(IntegrationActionSnapshotV1, await request(id, `/integrations/actions/${runId}`, options))
      if (snapshot.run.run_id !== runId) throw invalid()
      return snapshot
    },
    async reconcileAction(id, runId, { signal } = {}) {
      if (!UUID.test(runId)) throw invalid()
      const snapshot = parse(IntegrationActionSnapshotV1, await request(id, `/integrations/actions/${runId}/reconcile`, { signal, method: 'POST', body: {} }))
      if (snapshot.run.run_id !== runId) throw invalid()
      return snapshot
    },
    async queryDataset(id, reference, query, options) {
      const ref = parse(IntegrationRefV1, reference)
      const read = parse(DatasetReadV1, await request(id, `/integrations/datasets/${ref.id}/versions/${ref.version}/query`, { ...options, method: 'POST', body: parse(DatasetQueryV1, query) }))
      if (['id', 'version', 'digest'].some((key) => read.dataset_ref[key] !== ref[key])) throw invalid()
      return read
    },
    async saveElement(id, element, { expectedRevision, ...options } = {}) {
      const body = parse(recipeSchema, element)
      if (expectedRevision !== undefined) parse(revision, expectedRevision)
      const saved = parse(savedSchema, await request(id, `/integrations/elements${expectedRevision === undefined ? '' : `/${body.id}`}`, {
        ...options, method: expectedRevision === undefined ? 'POST' : 'PUT', body, match: expectedRevision,
      }))
      if (saved.element.id !== body.id) throw invalid()
      return saved
    },
    async getElement(id, elementId, { revision: version, ...options } = {}) {
      parse(slug, elementId)
      if (version !== undefined) parse(revision, version)
      const saved = parse(savedSchema, await request(id, `/integrations/elements/${elementId}${version === undefined ? '' : `?revision=${version}`}`, options))
      if (saved.element.id !== elementId || (version !== undefined && saved.revision !== version)) throw invalid()
      return saved
    },
  }
}
