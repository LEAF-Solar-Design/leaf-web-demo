// Pure head comparison for CAD-14 in Leaf Automation Full Studio.
// Compares the local engine head (unsaved edits), the server head (latest saved
// version), and the CAD host head (the version last synced through CADbridge
// when a host binding exists) into one plain status line.

const STORE_ID_RE = /^[a-z0-9][a-z0-9_-]{0,62}$/

export const HEAD_STATUS = Object.freeze({
  UNKNOWN: 'unknown',
  UP_TO_DATE: 'up-to-date',
  UNSAVED_EDITS: 'unsaved-edits',
  SERVER_NEWER: 'server-newer',
  HOST_AHEAD: 'host-ahead',
})

export const HOST_PUBLISH_SOURCES = Object.freeze({
  autocad_publish: 'AutoCAD',
  'autocad-palette': 'AutoCAD',
  autocad: 'AutoCAD',
  archicad_publish: 'Archicad',
  'archicad-companion': 'Archicad',
  archicad: 'Archicad',
  revit_publish: 'Revit',
  'revit-addin': 'Revit',
  revit: 'Revit',
})

function positiveInt(value) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 1 ? value : null
}

function nonNegativeInt(value) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : 0
}

export function isHostPublishSource(source) {
  return typeof source === 'string' && Object.hasOwn(HOST_PUBLISH_SOURCES, source)
}

export function resolveHostName(sourceOrHost) {
  if (typeof sourceOrHost === 'string') {
    const trimmed = sourceOrHost.trim()
    if (Object.hasOwn(HOST_PUBLISH_SOURCES, trimmed)) return HOST_PUBLISH_SOURCES[trimmed]
    const lower = trimmed.toLowerCase()
    if (Object.hasOwn(HOST_PUBLISH_SOURCES, lower)) return HOST_PUBLISH_SOURCES[lower]
  }
  return 'AutoCAD'
}

export function unsavedEditCount({ dirty = false, undoDepth = null, cleanUndoDepth = 0 } = {}) {
  if (!dirty) return 0
  if (!Number.isSafeInteger(undoDepth) || undoDepth < 0) return 1
  const base = nonNegativeInt(cleanUndoDepth)
  return Math.max(1, Math.abs(undoDepth - base))
}

function readStoreSource(provenance) {
  if (!provenance || typeof provenance !== 'object') return null
  if (provenance.schema !== 'leaf.drawing-import.v1') return null
  const source = provenance.source
  if (!source || typeof source !== 'object' || source.kind !== 'account_upload') return null
  const drawingId = typeof source.drawing_id === 'string' ? source.drawing_id : ''
  const version = positiveInt(source.version)
  if (!STORE_ID_RE.test(drawingId) || version == null) return null
  return Object.freeze({ storeDrawingId: drawingId, boundStoreVersion: version })
}

export function resolveProjectStoreBinding(workspace, drawingId, selectedVersionId = null) {
  const rows = Array.isArray(workspace?.drawing_versions) ? workspace.drawing_versions : []
  if (!rows.length || typeof drawingId !== 'string' || !drawingId) return null

  const matching = rows.filter((row) => row && row.deleted_at == null && row.drawing_id === drawingId)
  if (!matching.length) return null

  const selected = selectedVersionId
    ? matching.find((row) => row.version_id === selectedVersionId)
    : null
  const direct = readStoreSource(selected?.provenance)
  if (direct) return direct

  const sorted = matching
    .slice()
    .sort((a, b) => (positiveInt(a.seq) ?? Number.MAX_SAFE_INTEGER) - (positiveInt(b.seq) ?? Number.MAX_SAFE_INTEGER))
  for (const row of sorted) {
    const found = readStoreSource(row.provenance)
    if (found) return found
  }
  return null
}

function extractSyncHost(syncStatus) {
  if (!syncStatus || typeof syncStatus !== 'object') {
    return {
      hostBinding: false,
      hostName: 'AutoCAD',
      hostHead: null,
      hostPublishedVersion: null,
      hostSyncState: null,
      storeHead: null,
      headFromHost: false,
    }
  }
  const storeHead = positiveInt(syncStatus.head)
  const lastPulled = positiveInt(syncStatus.last_pulled_version)
  const lastPublished = positiveInt(syncStatus.last_published_version)
  const pullRequested = positiveInt(syncStatus.pull_requested_version)
  const state = typeof syncStatus.state === 'string' ? syncStatus.state : null
  const headFromHost = isHostPublishSource(syncStatus.head_source)
  const hostBinding = lastPulled != null
    || lastPublished != null
    || pullRequested != null
    || headFromHost
    || state === 'synced'
    || state === 'waiting_for_cad_pull'
    || state === 'diverged'
  const hostHead = lastPulled != null || lastPublished != null
    ? Math.max(lastPulled ?? 0, lastPublished ?? 0)
    : (headFromHost ? storeHead : null)

  return {
    hostBinding,
    hostName: resolveHostName(syncStatus.head_source),
    hostHead,
    hostPublishedVersion: lastPublished,
    hostSyncState: state,
    storeHead,
    headFromHost,
  }
}

export function resolveStandaloneDrawingHeads({
  drawingState = null,
  previewing = null,
  engineCommittedVersion = null,
  engineDocumentOrigin = null,
  remoteServerHead = null,
  syncStatus = null,
} = {}) {
  const sync = extractSyncHost(syncStatus)
  const previewVersion = positiveInt(previewing?.version)
  const stateHead = positiveInt(drawingState?.head)
  const stateVersion = positiveInt(drawingState?.version)
  const engineVersion = engineDocumentOrigin === 'head' || engineDocumentOrigin == null
    ? positiveInt(engineCommittedVersion)
    : null

  // A hand-imported local DXF (documentOrigin === 'import') is not a server version.
  const isLocalImport = engineDocumentOrigin === 'import'
  const viewedVersion = isLocalImport
    ? null
    : (previewVersion ?? engineVersion ?? stateVersion ?? stateHead)

  const serverHead = isLocalImport
    ? null
    : (sync.storeHead ?? positiveInt(remoteServerHead) ?? stateHead)

  return Object.freeze({
    viewedVersion,
    serverHead,
    hostBinding: !isLocalImport && sync.hostBinding,
    hostName: sync.hostName,
    hostHead: !isLocalImport ? sync.hostHead : null,
    hostSyncedBase: serverHead,
    hostSyncState: !isLocalImport ? sync.hostSyncState : null,
    hostAhead: false,
    latestVersionId: null,
    storeDrawingId: typeof drawingState?.drawing_id === 'string' && STORE_ID_RE.test(drawingState.drawing_id)
      ? drawingState.drawing_id
      : null,
  })
}

export function resolveProjectDrawingHeads({
  workspace = null,
  selectedVersionId = null,
  storeSyncStatus = null,
} = {}) {
  const rows = Array.isArray(workspace?.drawing_versions) ? workspace.drawing_versions : []
  if (!selectedVersionId || !rows.length) {
    return Object.freeze({
      viewedVersion: null,
      serverHead: null,
      hostBinding: false,
      hostName: 'AutoCAD',
      hostHead: null,
      hostSyncedBase: null,
      hostSyncState: null,
      hostAhead: false,
      latestVersionId: null,
      storeDrawingId: null,
    })
  }
  const selected = rows.find((row) => row && row.deleted_at == null && row.version_id === selectedVersionId)
  if (!selected || typeof selected.drawing_id !== 'string') {
    return Object.freeze({
      viewedVersion: null,
      serverHead: null,
      hostBinding: false,
      hostName: 'AutoCAD',
      hostHead: null,
      hostSyncedBase: null,
      hostSyncState: null,
      hostAhead: false,
      latestVersionId: null,
      storeDrawingId: null,
    })
  }

  let latestRow = selected
  let highestSeq = positiveInt(selected.seq) ?? 0
  for (const row of rows) {
    if (!row || row.deleted_at != null || row.drawing_id !== selected.drawing_id) continue
    const seq = positiveInt(row.seq)
    if (seq != null && seq > highestSeq) {
      highestSeq = seq
      latestRow = row
    }
  }

  const viewedVersion = positiveInt(selected.seq)
  const serverHead = highestSeq >= 1 ? highestSeq : viewedVersion
  const binding = resolveProjectStoreBinding(workspace, selected.drawing_id, selectedVersionId)
  const sync = binding ? extractSyncHost(storeSyncStatus) : null
  const boundBase = binding?.boundStoreVersion ?? null
  const hostPublishedAhead = !!(sync && boundBase != null && (
    (sync.hostPublishedVersion != null && sync.hostPublishedVersion > boundBase)
    || (sync.headFromHost && sync.storeHead != null && sync.storeHead > boundBase)
  ))

  const hostSyncedBase = hostPublishedAhead
    ? boundBase
    : (boundBase != null || sync?.storeHead != null ? Math.max(boundBase ?? 0, sync?.storeHead ?? 0) : null)

  return Object.freeze({
    viewedVersion,
    serverHead,
    hostBinding: Boolean(binding),
    hostName: sync?.hostName ?? 'AutoCAD',
    hostHead: sync?.hostHead ?? boundBase,
    hostSyncedBase,
    hostSyncState: sync?.hostSyncState ?? null,
    hostAhead: hostPublishedAhead || sync?.hostSyncState === 'diverged',
    latestVersionId: latestRow.version_id !== selected.version_id ? latestRow.version_id : null,
    storeDrawingId: binding?.storeDrawingId ?? null,
  })
}

function formatUnsavedEdits(count) {
  return count === 1 ? '1 unsaved edit' : `${count} unsaved edits`
}

function buildDetail({ viewedVersion, serverHead, unsavedEdits, hostBinding, hostName, hostHead }) {
  const parts = []
  if (viewedVersion != null) parts.push(`Viewing v${viewedVersion}`)
  if (serverHead != null) parts.push(`Server v${serverHead}`)
  if (unsavedEdits > 0) parts.push(formatUnsavedEdits(unsavedEdits))
  if (hostBinding && hostHead != null) parts.push(`${hostName} v${hostHead}`)
  return parts.join(', ')
}

/**
 * Pure head comparison across local engine edits, server head, and CAD host head.
 */
export function compareDrawingHeads(input = {}) {
  const safe = input && typeof input === 'object' ? input : {}
  const viewedVersion = positiveInt(safe.viewedVersion)
  const serverHead = positiveInt(safe.serverHead)
  const localDirty = safe.localDirty === true
  const rawUnsaved = nonNegativeInt(safe.unsavedEdits)
  const unsavedEdits = rawUnsaved > 0 ? rawUnsaved : (localDirty ? 1 : 0)
  const hostBinding = safe.hostBinding === true
  const hostName = resolveHostName(safe.hostName)
  const hostHead = hostBinding ? positiveInt(safe.hostHead) : null
  const hostSyncedBase = hostBinding ? (positiveInt(safe.hostSyncedBase) ?? serverHead ?? viewedVersion) : null
  const hostSyncState = hostBinding && typeof safe.hostSyncState === 'string' ? safe.hostSyncState : null

  const serverNewer = serverHead != null && viewedVersion != null && serverHead > viewedVersion
  const hostIsAhead = hostBinding && (
    safe.hostAhead === true
    || hostSyncState === 'diverged'
    || (hostHead != null && hostSyncedBase != null && hostHead > hostSyncedBase)
  )

  const detail = buildDetail({ viewedVersion, serverHead, unsavedEdits, hostBinding, hostName, hostHead })

  if (serverNewer) {
    const serverLabel = `Newer version on the server (v${serverHead})`
    const requiresDiscardConfirm = unsavedEdits > 0
    const editsLabel = requiresDiscardConfirm ? formatUnsavedEdits(unsavedEdits) : ''
    const label = requiresDiscardConfirm
      ? `${editsLabel}. ${serverLabel}.`
      : serverLabel
    const reloadConfirmPrompt = requiresDiscardConfirm
      ? `Reload v${serverHead} and discard ${editsLabel}?`
      : null
    return Object.freeze({
      status: HEAD_STATUS.SERVER_NEWER,
      label,
      actionLabel: 'Reload',
      text: requiresDiscardConfirm ? `${label} Reload` : `${label}, Reload`,
      canReload: true,
      requiresDiscardConfirm,
      reloadConfirmPrompt,
      unsavedEdits,
      viewedVersion,
      serverHead,
      hostBinding,
      hostHead,
      hostName,
      detail,
    })
  }

  if (hostIsAhead) {
    const label = `${hostName} has changes not in Studio`
    return Object.freeze({
      status: HEAD_STATUS.HOST_AHEAD,
      label,
      actionLabel: null,
      text: label,
      canReload: false,
      requiresDiscardConfirm: false,
      reloadConfirmPrompt: null,
      unsavedEdits,
      viewedVersion,
      serverHead,
      hostBinding,
      hostHead,
      hostName,
      detail,
    })
  }

  if (unsavedEdits > 0) {
    const label = formatUnsavedEdits(unsavedEdits)
    return Object.freeze({
      status: HEAD_STATUS.UNSAVED_EDITS,
      label,
      actionLabel: null,
      text: label,
      canReload: false,
      requiresDiscardConfirm: false,
      reloadConfirmPrompt: null,
      unsavedEdits,
      viewedVersion,
      serverHead,
      hostBinding,
      hostHead,
      hostName,
      detail,
    })
  }

  if (viewedVersion != null || serverHead != null) {
    return Object.freeze({
      status: HEAD_STATUS.UP_TO_DATE,
      label: 'Up to date',
      actionLabel: null,
      text: 'Up to date',
      canReload: false,
      requiresDiscardConfirm: false,
      reloadConfirmPrompt: null,
      unsavedEdits: 0,
      viewedVersion,
      serverHead,
      hostBinding,
      hostHead,
      hostName,
      detail,
    })
  }

  return Object.freeze({
    status: HEAD_STATUS.UNKNOWN,
    label: '',
    actionLabel: null,
    text: '',
    canReload: false,
    requiresDiscardConfirm: false,
    reloadConfirmPrompt: null,
    unsavedEdits: 0,
    viewedVersion: null,
    serverHead: null,
    hostBinding,
    hostHead,
    hostName,
    detail: '',
  })
}
