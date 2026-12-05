import { useLayoutEffect, useRef, useState } from 'react'
import { createSolarDrawingBinding, sameSolarDrawingBinding, solarDrawingBindingKey } from './solarDrawingBinding.js'
import SolarSettingsForm, { BRANCH_IMPORT_TOOL } from './SolarSettingsForm.jsx'
import { canOpenSolarSettingsForm } from './solarSettingsWire.js'
import ProjectSolarReadPanel, { PROJECT_SOLAR_WORKSPACE_LABELS, projectSolarWorkspaceReason } from './ProjectSolarReadPanel.jsx'
import ProjectSolveReview, { ProjectSolarSchemaForm } from './ProjectSolveReview.jsx'
import ProjectSolarEdgePanel from './ProjectSolarEdgePanel.jsx'
import ProjectGroundEstimatePanel from './ProjectGroundEstimatePanel.jsx'
import { ProjectSolarPreparedSolveForm } from './ProjectSolarPreparedSolveForm.jsx'
import DrawingRoleProposal from './DrawingRoleProposal.jsx'
import X07ProjectProfileReview from './X07ProjectProfileReview.jsx'
import ProjectReconciliationPanel from './ProjectReconciliationPanel.jsx'

const STEP_TOOLS = ['solar-size-strings', 'solar-string-add', 'solar-string-multi-add',
  'solar-string-conductors', 'solar-assign-equipment']
const GRAPH_TOOLS = ['solar-panels-from-drawing', 'solar-panel-groups', 'solar-homeruns', 'solar-schedule', 'solar-feeders']
const READ_TOOLS = ['solar-string-data', 'solar-electrical-schedules', 'solar-cable-export', 'solar-solaredge-tracking-read', 'solar-takeoff', 'solar-assignment-report']
const SOLVE_TOOLS = ['solar-solve-proposal', 'solar-commit-solve', 'solar-correct-string']
// App remounts this workspace when Settings publishes a new drawing version.
// Carry the latest Settings job with a follow-up across that remount.
let settingsFollowupJob = null
const DIGEST = new RegExp('^sha256:[0-9a-f]{64}$')
const TOOL_NAME = new RegExp('^[a-z0-9][a-z0-9-]{0,127}$')
export const PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES = Object.freeze(Object.fromEntries([
  'BUSY', 'NO_INTENT_KEY', 'NO_SUBMIT', 'RETIRED', 'PRESENTATION_STALE', 'TOOL_NOT_OPEN',
  'NOT_ADMITTED', 'ROW_NOT_ADMITTED', 'ROW_MISMATCH', 'PROPOSAL_REQUIRED', 'INTENT_INVALID',
  'OPTIONS_STALE', 'ABORTED', 'SIGNAL_INVALID', 'BINDING_MISMATCH', 'AUTHORITY_MISMATCH',
  'TOOL_MISMATCH', 'CATALOG_STALE', 'SCOPE_STALE', 'NO_RESULT', 'ERROR',
].map((name) => [name, `SIP_R7_WORKSPACE_${name}`])))
const workspaceRefusal = (name) => Promise.resolve({ ok: false, status: null,
  reason: PROJECT_SOLAR_WORKSPACE_SUBMIT_CODES[name], envelope: null })
const plain = (value) => value !== null && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype
const current = (predicate) => {
  try { return typeof predicate === 'function' && predicate() === true } catch { return false }
}

function FocusTrackedEditor({ bindingKey, toolName, onFocusedUnmount, externalClose, children }) {
  const container = useRef(null)
  useLayoutEffect(() => {
    if (!externalClose) return undefined
    // The disabled editor keeps its form mounted, while the workspace owns the usable exit.
    const closes = [...container.current.querySelectorAll('fieldset button')]
      .filter((button) => button.textContent.trim() === PROJECT_SOLAR_WORKSPACE_LABELS.close_action && !button.hidden)
    for (const button of closes) button.hidden = true
    return () => { for (const button of closes) button.hidden = false }
  })
  useLayoutEffect(() => {
    const node = container.current
    return () => {
      const document = node?.ownerDocument
      if (document?.hasFocus() && node.contains(document.activeElement)) {
        onFocusedUnmount({ bindingKey, toolName, document })
      }
    }
  }, [bindingKey, toolName, onFocusedUnmount])
  return <div ref={container} className="project-solar-workspace-editor">{children}</div>
}
// A dense array: only `length` beside the indices, and every index an own data property.
function denseArray(value) {
  if (!Array.isArray(value) || Reflect.ownKeys(value).length !== value.length + 1) return false
  for (let index = 0; index < value.length; index += 1) {
    const descriptor = Object.getOwnPropertyDescriptor(value, String(index))
    if (!descriptor || !Object.hasOwn(descriptor, 'value')) return false
  }
  return true
}

// Compare JSON declarations independent of property order, refusing accessors and sparse arrays.
function declaration(value, seen = new Set(), depth = 0) {
  if (depth > 64) throw new TypeError('Invalid catalog declaration')
  if (value === null || typeof value === 'string' || typeof value === 'boolean') return value
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if ((!Array.isArray(value) && !plain(value)) || seen.has(value)) throw new TypeError('Invalid catalog declaration')
  seen.add(value)
  const result = Array.isArray(value) ? [] : {}
  const keys = Array.isArray(value) ? Array.from({ length: value.length }, (_, index) => String(index))
    : Reflect.ownKeys(value).sort()
  if (Array.isArray(value) && Reflect.ownKeys(value).length !== value.length + 1) throw new TypeError('Invalid catalog array')
  for (const key of keys) {
    const descriptor = Object.getOwnPropertyDescriptor(value, key)
    if (typeof key !== 'string' || !descriptor?.enumerable || !Object.hasOwn(descriptor, 'value')) {
      throw new TypeError('Invalid catalog declaration')
    }
    Object.defineProperty(result, key, { value: declaration(descriptor.value, seen, depth + 1), enumerable: true })
  }
  seen.delete(value)
  return result
}

function rowDeclaration(row) {
  if (!plain(row) || typeof row.name !== 'string' || !TOOL_NAME.test(row.name) || typeof row.catalog_digest !== 'string' ||
      !DIGEST.test(row.catalog_digest)) throw new TypeError('Invalid catalog row')
  // Validate the entire row as JSON before reading its schema or admission claims.
  const copied = declaration(row)
  const schema = copied.params_schema === undefined ? copied.params : copied.params_schema
  if (!plain(schema) || schema.type !== 'object' || !plain(schema.properties) ||
      Object.values(schema.properties).some((property) => !plain(property) ||
        (property.title !== undefined && typeof property.title !== 'string') ||
        (property.description !== undefined && typeof property.description !== 'string')) ||
      (schema.required !== undefined && (!Array.isArray(schema.required) || schema.required.some((key) => typeof key !== 'string'))) ||
      !plain(copied.availability)) throw new TypeError('Invalid catalog schema')
  if (copied.params !== undefined && copied.params_schema !== undefined &&
      JSON.stringify(copied.params) !== JSON.stringify(copied.params_schema)) throw new TypeError('Conflicting catalog schemas')
  const claims = { ...copied }
  for (const key of ['name', 'catalog_digest', 'params', 'params_schema', 'label', 'title', 'description']) delete claims[key]
  return JSON.stringify([copied.catalog_digest, schema, claims])
}

function describeScope(props) {
  const { solarBinding, authorityKey, projectClient, projectCatalog, isCurrent, submissionSignal } = props
  let binding = null, bindingKey = null, receiptCurrent = null, rows = [], catalogKey = null, catalogEmpty = false
  // Validate the caller's binding, then keep its identity so every host receives the object it was given.
  try { createSolarDrawingBinding(solarBinding); binding = solarBinding; bindingKey = solarDrawingBindingKey(solarBinding) } catch { /* refusal */ }
  let reason = binding ? null : 'binding_invalid'
  if (!reason && !current(isCurrent)) reason = 'scope_stale'
  let available = false
  try {
    available = typeof authorityKey === 'string' && !!authorityKey.trim() && new TextEncoder().encode(authorityKey).length <= 256 &&
      !!projectClient && ['getSnapshot', 'subscribe', 'captureCatalogScope'].every((key) => typeof projectClient[key] === 'function')
  } catch { /* refusal */ }
  if (!reason && !available) reason = 'client_unavailable'
  if (!reason) {
    try {
      const snapshot = projectClient.getSnapshot()
      if (!sameSolarDrawingBinding(snapshot?.binding, binding) || snapshot?.authorityKey !== authorityKey) reason = 'scope_stale'
    } catch { reason = 'scope_stale' }
  }
  if (!reason) {
    try {
      receiptCurrent = projectCatalog?.isCurrent
      if (!projectCatalog || !sameSolarDrawingBinding(projectCatalog.binding, binding) ||
          projectCatalog.authorityKey !== authorityKey || projectCatalog.client !== projectClient ||
          !current(receiptCurrent)) throw new TypeError('Invalid catalog receipt')
      // Read each list once and require it dense before any element is read.
      const families = projectCatalog.families
      if (!denseArray(families)) throw new TypeError('Invalid catalog families')
      const collected = []
      for (let index = 0; index < families.length; index += 1) {
        const family = families[index]
        if (!plain(family)) throw new TypeError('Invalid catalog family')
        const capabilities = family.capabilities
        if (!denseArray(capabilities)) throw new TypeError('Invalid catalog family')
        for (let position = 0; position < capabilities.length; position += 1) collected.push(capabilities[position])
      }
      catalogEmpty = collected.length === 0
      rows = collected.filter((row) => {
        if (!plain(row) || typeof row.name !== 'string' || !TOOL_NAME.test(row.name)) throw new TypeError('Invalid catalog row')
        return row.name === BRANCH_IMPORT_TOOL || hostFor(row, props) !== 'unsupported'
      })
      const declarations = new Map()
      const keys = rows.map((row) => {
        const key = rowDeclaration(row)
        if (declarations.has(row.name) && declarations.get(row.name) !== key) throw new TypeError('Conflicting catalog rows')
        declarations.set(row.name, key)
        return [row.name, key]
      })
      catalogKey = JSON.stringify(keys)
    } catch { reason = 'catalog_unavailable'; rows = [] }
  }
  return { binding, bindingKey, authorityKey, projectClient, projectCatalog, isCurrent, submissionSignal,
    receiptCurrent, rows, catalogKey, catalogEmpty, reason }
}

function sameScope(left, right) {
  return !!left && ['bindingKey', 'authorityKey', 'projectClient', 'projectCatalog', 'isCurrent',
    'submissionSignal', 'receiptCurrent', 'catalogKey', 'catalogEmpty', 'reason'].every((key) => left[key] === right[key]) &&
    left.rows.length === right.rows.length && left.rows.every((row, index) => row === right.rows[index])
}

const sameOwner = (left, right) => !!left?.bindingKey && left.bindingKey === right.bindingKey &&
  left.authorityKey === right.authorityKey
const schemaDeclaration = (row) => JSON.stringify(declaration(row.params_schema ?? row.params))

function hostFor(row, props) {
  if (row?.name === 'solar-solaredge-accept') return 'solaredge'
  if (row?.name === 'solar-settings') return 'settings'
  if (SOLVE_TOOLS.includes(row?.name)) return 'solve'
  if (STEP_TOOLS.includes(row?.name)) return props.StepEditor ? 'step' : 'host_unavailable'
  if (GRAPH_TOOLS.includes(row?.name)) return props.GraphForm ? 'graph' : 'host_unavailable'
  if (READ_TOOLS.includes(row?.name)) return 'read'
  return 'unsupported'
}

// A scope token answers for the props of the render that made it; a later committed scope
// retires it. Render writes nothing a later commit depends on: a render React abandons (a
// suspended transition) leaves the committed token, its accepted runs, the props handlers read
// and the presentation exactly as they were.
function scopeToken(owner, renderProps) {
  const token = { owner, alive: true, isCurrent: null }
  token.isCurrent = () => {
    if (!token.alive || owner.reason || !sameScope(owner, describeScope(renderProps))) {
      token.alive = false
      return false
    }
    return true
  }
  return token
}

export default function ProjectSolarWorkspace(props) {
  const { FlowRail, StepEditor, GraphForm, openTool = null, busy = false, newProjectIntentKey,
    projectRunMemory = null, projectPending = null, projectOutcome = null, submissionSignal } = props
  const latest = useRef(props)
  const owner = describeScope(props)
  const scopeRef = useRef(null)
  const presentation = useRef({ row: openTool, retired: false, generation: 0, drafts: new Map() })
  const [, repaint] = useState(0)
  const notifications = useRef([])
  const focusedRemoval = useRef(null)
  const recoveryStatus = useRef(null)
  const recordFocusedRemoval = useRef((removed) => { focusedRemoval.current = removed }).current
  const retainedProposal = useRef(null)
  const [discardedProposal, discardProposal] = useState(null)
  const committed = scopeRef.current
  const replacing = !committed || !committed.alive || !sameScope(committed.owner, owner)
  const scope = replacing ? scopeToken(owner, props) : committed
  function validProposal(receipt) {
    try {
      const meta = receipt?.meta
      return receipt?.outcome?.state === 'proposal' && meta?.tool === 'solar-solve-proposal' &&
        meta.authorityKey === owner.authorityKey && sameSolarDrawingBinding(meta.binding, owner.binding) &&
        !meta.signal?.aborted && current(meta.isCurrent) && scope.isCurrent()
    } catch { return false }
  }
  const incoming = validProposal(projectOutcome) ? projectOutcome : null
  const retained = retainedProposal.current?.scope === scope ? retainedProposal.current.receipt : null
  const proposalReceipt = projectPending?.tool === 'solar-solve-proposal' ? null
    : incoming || (validProposal(retained) ? retained : null)
  const proposal = proposalReceipt?.outcome?.jobId === discardedProposal ? null : proposalReceipt?.outcome
  const base = presentation.current
  let view = base
  if (replacing && committed && !sameOwner(committed.owner, owner)) {
    view = { ...view, retired: true, generation: view.generation + 1, drafts: new Map() }
  }
  if (view.row?.name !== openTool?.name) view = { row: openTool, retired: false, generation: view.generation + 1, drafts: new Map() }
  const currentRow = owner.rows.find((row) => row.name === openTool?.name)
  const availability = currentRow?.availability
  const writeAccessDenied = !owner.reason && availability?.entitled === false &&
    (availability.entitlement_reason === 'entitlement_required' ||
      availability.refusal_reasons?.includes('ENTITLEMENT_REQUIRED')) &&
    ['solar-panel-groups', 'solar-solaredge-accept'].includes(openTool?.name)
  // Value snapshots survive a stale scope without keeping its editor mounted or authorizing a run.
  const keptDraft = view.drafts.get(currentRow?.name)
  if (keptDraft && (!sameOwner(keptDraft, owner) || keptDraft.schemaKey !== schemaDeclaration(currentRow))) {
    view = { ...view, drafts: new Map() }
  }
  if (!view.retired && !view.draftRow && !owner.reason && currentRow) {
    // The validated JSON copy keeps field order as well as values: SchemaForm keys its fields
    // by their declarations, so sorting a retained schema would lose unfinished JSON input.
    view = { ...view, draftRow: JSON.parse(JSON.stringify(currentRow)), schemaKey: schemaDeclaration(currentRow) }
  }
  const generation = view.generation
  useLayoutEffect(() => {
    latest.current = props
    retainedProposal.current = proposalReceipt ? { scope, receipt: proposalReceipt } : null
    if (scopeRef.current !== scope) {
      if (scopeRef.current) scopeRef.current.alive = false
      scopeRef.current = scope
    }
    // A close requested while this commit mounted its editor (a child's layout effect runs first)
    // keeps the row this commit shows, so the next render does not reopen it, and the generation
    // never goes back, so a callback the closed editor kept cannot pass for a later editor.
    if (presentation.current === base) presentation.current = view
    else presentation.current = { ...presentation.current, row: view.row,
      generation: Math.max(presentation.current.generation, view.generation) }
    const queued = notifications.current.splice(0)
    for (const notify of queued) notify()
  })
  useLayoutEffect(() => {
    let unsubscribe
    try { unsubscribe = props.projectClient?.subscribe(() => {
      if (!scopeRef.current.isCurrent()) scopeRef.current.alive = false
      repaint((value) => value + 1)
    }) } catch { /* admission renders the refusal */ }
    return () => { try { unsubscribe?.() } catch { /* observer isolation */ } }
  }, [props.projectClient])

  function retire(flow, changingFlow = false) {
    if (sameSolarDrawingBinding(settingsFollowupJob?.binding, owner.binding) &&
        settingsFollowupJob?.authorityKey === owner.authorityKey) settingsFollowupJob = null
    presentation.current = { ...presentation.current, retired: true, generation: presentation.current.generation + 1, drafts: new Map() }
    const close = latest.current.onClose, change = latest.current.onFlowChange
    notifications.current.push(() => {
      close?.()
      if (changingFlow) change?.(flow)
    })
    repaint((value) => value + 1)
  }
  function admitted(row, settingsAction = false) {
    const next = describeScope(latest.current)
    return scope.alive && sameScope(owner, next) && !next.reason && !!latest.current.FlowRail &&
      next.rows.includes(row) && ((settingsAction && row.name === BRANCH_IMPORT_TOOL) ||
        !['unsupported', 'host_unavailable'].includes(hostFor(row, latest.current)))
  }
  function open(row) {
    if (latest.current.busy || typeof latest.current.onOpenTool !== 'function' || !admitted(row)) return
    presentation.current = { row, retired: false, generation: presentation.current.generation + 1,
      drafts: presentation.current.row?.name === row.name ? presentation.current.drafts : new Map() }
    latest.current.onOpenTool(row)
    repaint((value) => value + 1)
  }
  const selected = view.retired ? null : view.row
  let reason = owner.reason || (!FlowRail ? 'host_unavailable' : null)
  let host = null
  let editorRow = currentRow
  if (selected && view.draftRow && (!reason || reason === 'catalog_unavailable')) {
    if (reason || owner.catalogEmpty) reason = 'catalog_refreshing'
    else if (!currentRow) reason = 'tool_not_admitted'
    else if (schemaDeclaration(currentRow) !== view.schemaKey) reason = 'params_schema_changed'
    if (reason) editorRow = view.draftRow
    else if (JSON.stringify(currentRow.params_schema ?? currentRow.params) !==
        JSON.stringify(view.draftRow.params_schema ?? view.draftRow.params)) {
      editorRow = { ...currentRow, params: view.draftRow.params, params_schema: view.draftRow.params_schema }
    }
    host = hostFor(editorRow, props)
    if (host === 'unsupported' || host === 'host_unavailable') { reason = host; host = null }
  } else if (!reason && selected) {
    reason = hostFor(selected, props) === 'unsupported' ? 'unsupported' : 'catalog_unavailable'
  }
  const canWrite = !busy && typeof newProjectIntentKey === 'function' && typeof props.onProjectSubmit === 'function'
  // A retained callback must still belong to this presentation at handoff. After handoff,
  // observation belongs only to the captured scope, never to this editor or its busy state.
  function submit(prepared, options, runRow = selected) {
    const live = latest.current
    let handoff
    try {
      if (busy || live.busy) return workspaceRefusal('BUSY')
      if (typeof newProjectIntentKey !== 'function' || typeof live.newProjectIntentKey !== 'function') return workspaceRefusal('NO_INTENT_KEY')
      if (typeof props.onProjectSubmit !== 'function' || typeof live.onProjectSubmit !== 'function') return workspaceRefusal('NO_SUBMIT')
      if (presentation.current.retired) return workspaceRefusal('RETIRED')
      if (live.openTool?.name !== selected?.name) return workspaceRefusal('TOOL_NOT_OPEN')
      if (presentation.current.generation !== generation) return workspaceRefusal('PRESENTATION_STALE')
      // Draft rows only describe the visible inputs. Authorization always resolves live rows by name.
      const next = describeScope(live)
      const liveSelected = next.rows.find((row) => row.name === selected?.name)
      const liveRow = next.rows.find((row) => row.name === runRow?.name)
      if (!next.reason && (!liveSelected || !liveRow)) return workspaceRefusal('ROW_NOT_ADMITTED')
      if (!admitted(liveSelected) || schemaDeclaration(liveSelected) !== view.schemaKey) return workspaceRefusal('NOT_ADMITTED')
      const branchImportFromSettings = liveRow.name === BRANCH_IMPORT_TOOL && selected?.name === 'solar-settings'
      if (!admitted(liveRow, branchImportFromSettings)) return workspaceRefusal('ROW_NOT_ADMITTED')
      const crossToolAllowed = (liveRow.name === 'solar-commit-solve' && selected?.name === 'solar-solve-proposal')
        || (liveRow.name === 'solar-size-strings' && selected?.name === 'solar-panel-groups')
        || branchImportFromSettings
      if (liveRow.name !== selected.name && !crossToolAllowed) return workspaceRefusal('ROW_MISMATCH')
      if (runRow.name === 'solar-commit-solve' && (!proposal || !validProposal(proposalReceipt) ||
          prepared?.proposalJobId !== proposal.jobId)) return workspaceRefusal('PROPOSAL_REQUIRED')
      const fields = ['binding', 'authorityKey', 'tool', 'catalogDigest']
      if (!plain(prepared) || fields.some((key) => {
        const descriptor = Object.getOwnPropertyDescriptor(prepared, key)
        return !descriptor || !Object.hasOwn(descriptor, 'value')
      })) return workspaceRefusal('INTENT_INVALID')
      if (!current(options?.isCurrent)) return workspaceRefusal('OPTIONS_STALE')
      if (options?.signal?.aborted) return workspaceRefusal('ABORTED')
      if (options?.signal !== undefined && !(options.signal instanceof AbortSignal)) return workspaceRefusal('SIGNAL_INVALID')
      if (!sameSolarDrawingBinding(options?.binding, owner.binding)) return workspaceRefusal('BINDING_MISMATCH')
      if (options?.authorityKey !== owner.authorityKey) return workspaceRefusal('AUTHORITY_MISMATCH')
      if (!sameSolarDrawingBinding(prepared?.binding, owner.binding)) return workspaceRefusal('BINDING_MISMATCH')
      if (prepared?.authorityKey !== owner.authorityKey) return workspaceRefusal('AUTHORITY_MISMATCH')
      if (prepared?.tool !== runRow.name) return workspaceRefusal('TOOL_MISMATCH')
      if (prepared?.catalogDigest !== liveRow.catalog_digest) return workspaceRefusal('CATALOG_STALE')
      if (live.submissionSignal?.aborted) return workspaceRefusal('ABORTED')
      if (live.submissionSignal !== undefined && !(live.submissionSignal instanceof AbortSignal)) return workspaceRefusal('SIGNAL_INVALID')
      const captured = owner.projectClient.captureCatalogScope()
      const guard = () => scope.isCurrent() && current(captured) && !submissionSignal?.aborted
      if (!guard()) return workspaceRefusal('SCOPE_STALE')
      handoff = { binding: owner.binding, authorityKey: owner.authorityKey, signal: submissionSignal, isCurrent: guard }
      const result = live.onProjectSubmit(prepared, handoff)
      if (presentation.current.generation === generation &&
          ['solar-solve-proposal', 'solar-correct-string'].includes(runRow.name)) {
        presentation.current = { ...presentation.current, drafts: new Map() }
      }
      return result || workspaceRefusal('NO_RESULT')
    } catch { return workspaceRefusal('ERROR') }
  }
  const shared = { solarBinding: owner.binding, authorityKey: owner.authorityKey, projectClient: owner.projectClient,
    catalogDigest: editorRow?.catalog_digest, newProjectIntentKey, onProjectSubmit: canWrite ? submit : undefined,
    busy, onClose: () => retire() }
  const sizingRow = owner.rows.find((row) => row.name === 'solar-size-strings')
  const branchImportRow = owner.rows.find((row) => row.name === BRANCH_IMPORT_TOOL)
  const opening = !owner.reason && !!FlowRail && typeof props.onOpenTool === 'function'
  const panelGroupSizingProps = editorRow?.name === 'solar-panel-groups' ? {
    sizingCatalogDigest: sizingRow?.catalog_digest,
    onConfirmSizing: canWrite && sizingRow ? (prepared, options) => submit(prepared, options, sizingRow) : undefined,
    onOpenSizing: opening && sizingRow ? () => open(sizingRow) : undefined,
  } : {}
  function followSettingsJob(jobId, tool) {
    if (scope.isCurrent()) {
      settingsFollowupJob = { jobId, tool, binding: createSolarDrawingBinding(owner.binding), authorityKey: owner.authorityKey }
    }
  }
  let editor = null
  if (host === 'settings') editor = <SolarSettingsForm {...shared}
    branchImportDigest={branchImportRow?.catalog_digest}
    projectOutcome={projectOutcome}
    onBranchImportSubmit={canWrite && branchImportRow ? (prepared, options) => submit(prepared, options, branchImportRow) : undefined}
    onBranchSeedSubmitted={jobId => followSettingsJob(jobId, 'solar-settings')}
    onMaximumSubmitted={jobId => followSettingsJob(jobId, 'solar-solve-proposal')} />
  if (host === 'step') editor = <StepEditor {...shared} row={editorRow} />
  if (host === 'graph') editor = <GraphForm {...shared} {...panelGroupSizingProps} tool={editorRow} isCurrent={scope.isCurrent}
    projectOutcome={projectOutcome} submissionSignal={submissionSignal} />
  if (host === 'solaredge') editor = <ProjectSolarEdgePanel {...shared} isCurrent={scope.isCurrent}
    submissionSignal={submissionSignal} />
  const readProps = { tool: editorRow, solarBinding: owner.binding, authorityKey: owner.authorityKey,
    projectClient: owner.projectClient, projectCatalog: owner.projectCatalog, isCurrent: scope.isCurrent, busy }
  if (host === 'read') editor = editorRow?.name === 'solar-takeoff'
    ? <ProjectGroundEstimatePanel {...readProps} onEstimatePublished={props.onEstimatePublished}
      newProjectIntentKey={newProjectIntentKey} />
    : <ProjectSolarReadPanel {...readProps} />
  const solveRow = owner.rows.find((row) => row.name === 'solar-solve-proposal')
  const commitRow = owner.rows.find((row) => row.name === 'solar-commit-solve')
  useLayoutEffect(() => {
    const pending = settingsFollowupJob
    const { outcome, meta } = projectOutcome ?? {}
    if (!pending || outcome?.jobId !== pending.jobId || meta?.tool !== 'solar-settings' ||
        meta.authorityKey !== pending.authorityKey || !sameSolarDrawingBinding(meta.binding, pending.binding)) return
    if (outcome.state !== 'succeeded') {
      settingsFollowupJob = null
      return
    }
    const output = { ...pending.binding, input_version_id: outcome.outputVersionId }
    const followup = owner.rows.find((row) => row.name === pending.tool)
    if (busy || pending.authorityKey !== owner.authorityKey || !sameSolarDrawingBinding(output, owner.binding) ||
        !followup || !admitted(followup) ||
        typeof props.onOpenTool !== 'function') return
    settingsFollowupJob = null
    if (!openTool || (openTool.name === 'solar-settings' && pending.tool !== openTool.name)) open(followup)
  })
  if (host === 'solve') {
    if (selected.name === 'solar-correct-string' || (selected.name === 'solar-solve-proposal' && !proposal)) {
      const kept = view.drafts.get(selected.name)
      const Form = selected.name === 'solar-solve-proposal' && editorRow.engine_op === 'solar_solve_proposal' ? ProjectSolarPreparedSolveForm : ProjectSolarSchemaForm
      editor = <Form key={selected.name} {...shared} tool={editorRow} isCurrent={scope.isCurrent}
        onOpenCurrentDrawingVersion={props.onOpenCurrentDrawingVersion}
        projectOutcome={projectOutcome} submissionSignal={submissionSignal}
        draft={kept && sameOwner(kept, owner) && kept.schemaKey === schemaDeclaration(editorRow) ? kept.draft : undefined}
        onDraftChange={(draft) => {
          const state = presentation.current
          const liveOwner = describeScope(latest.current)
          const liveRow = liveOwner.rows.find((row) => row.name === selected.name)
          if (state.retired || state.generation !== generation || !sameOwner(owner, liveOwner) ||
              !liveRow || schemaDeclaration(liveRow) !== view.schemaKey) return
          presentation.current = { ...state, drafts: new Map([[selected.name, {
            bindingKey: owner.bindingKey, authorityKey: owner.authorityKey, schemaKey: view.schemaKey, draft,
          }]]) }
        }} />
    } else if (proposal) {
      editor = <ProjectSolveReview {...shared} proposal={proposal} catalogDigest={commitRow?.catalog_digest}
        isCurrent={scope.isCurrent} projectOutcome={projectOutcome} submissionSignal={submissionSignal}
        onProjectSubmit={canWrite && commitRow ? (prepared, options) => submit(prepared, options, commitRow) : undefined}
        onDiscard={() => discardProposal(proposal.jobId)} onSolveAgain={() => {
          discardProposal(proposal.jobId)
          if (solveRow) open(solveRow)
        }} />
    } else editor = <div><p role="status">{projectSolarWorkspaceReason('proposal_required')}</p>
      {solveRow && <button type="button" disabled={busy} onClick={() => open(solveRow)}>{PROJECT_SOLAR_WORKSPACE_LABELS.run_solve_action}</button>}</div>
  }
  const inspectionRows = owner.rows.filter((row, index, rows) =>
    (GRAPH_TOOLS.includes(row.name) || READ_TOOLS.includes(row.name) || row.name === 'solar-solaredge-accept') &&
      rows.findIndex((item) => item.name === row.name) === index)
  useLayoutEffect(() => {
    const removed = focusedRemoval.current
    focusedRemoval.current = null
    if (!removed?.bindingKey || removed.bindingKey !== owner.bindingKey
        || !['solar-panel-groups', 'solar-solaredge-accept'].includes(removed.toolName)
        || !['scope_stale', 'client_unavailable'].includes(reason)) return
    const document = removed.document
    if (!document.hasFocus() || (document.activeElement && document.activeElement !== document.body)) return
    recoveryStatus.current?.focus()
    recoveryStatus.current?.scrollIntoView?.({ block: 'nearest' })
  })
  return <section className="project-solar-workspace">
    {(!owner.reason || owner.reason === 'catalog_unavailable') && <DrawingRoleProposal
      projectClient={owner.projectClient} solarBinding={owner.binding}
      authorityKey={owner.authorityKey} isCurrent={props.isCurrent} />}
    {(!owner.reason || owner.reason === 'catalog_unavailable') && <X07ProjectProfileReview
      projectClient={owner.projectClient} solarBinding={owner.binding}
      authorityKey={owner.authorityKey} isCurrent={props.isCurrent} />}
    {!owner.reason && <ProjectReconciliationPanel projectClient={owner.projectClient} solarBinding={owner.binding}
      authorityKey={owner.authorityKey} isCurrent={scope.isCurrent} busy={busy} />}
    {writeAccessDenied && <p role="status">{projectSolarWorkspaceReason('write_access_required')}</p>}
    {FlowRail && <FlowRail solarBinding={owner.binding} authorityKey={owner.authorityKey} projectClient={owner.projectClient}
      projectCatalog={owner.reason ? null : owner.projectCatalog} projectRunMemory={projectRunMemory}
      projectPending={projectPending} busy={busy} openName={editor ? selected.name : null}
      openSettingsForm={canOpenSolarSettingsForm}
      onOpenStep={opening && !busy ? open : undefined} onFlowChange={(flow) => retire(flow, true)} />}
    {inspectionRows.map((row) => <button type="button" key={row.name}
      disabled={!opening || busy || hostFor(row, props) === 'host_unavailable'} onClick={() => open(row)}>
      {PROJECT_SOLAR_WORKSPACE_LABELS[row.name]}
    </button>)}
    {(reason || busy) && <p ref={recoveryStatus} tabIndex={-1} role="status"
      data-testid="project-solar-workspace-recovery">{projectSolarWorkspaceReason(reason || 'busy')}</p>}
    {editor && <FocusTrackedEditor key={generation} bindingKey={owner.bindingKey} toolName={selected.name}
      onFocusedUnmount={recordFocusedRemoval} externalClose={host === 'read' || !!reason || busy || !canWrite}>
      <fieldset disabled={!!reason || (host !== 'read' && (busy || !canWrite))}>{editor}</fieldset>
      {(host === 'read' || reason || busy || !canWrite) && <button type="button" onClick={() => retire()}>{PROJECT_SOLAR_WORKSPACE_LABELS.close_action}</button>}
    </FocusTrackedEditor>}
  </section>
}
