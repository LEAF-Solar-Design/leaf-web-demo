// English message catalog groundwork (I18-01).
// Holds UI strings for components updated in I18-04. Placeholders use {name}.
// Missing keys return the key and log once in development.

export const messages = Object.freeze({
  // WorkspaceSummary
  'workspace.openingLabel': 'Project opening',
  'workspace.openingStatus': 'Opening project...',
  'workspace.openNoAccess': 'You do not have access to this project.',
  'workspace.openFailed': 'Could not open this project. {reason}',
  'workspace.openRetryHint': 'Retry to open the project, or close it and choose another.',
  'workspace.retry': 'Retry',
  'workspace.close': 'Close',
  'workspace.tag': 'Workspace',
  'workspace.fallbackProject': 'project',
  'workspace.refreshing': ' · refreshing',
  'workspace.closeWorkspace': 'Close workspace',
  'workspace.jobSingular': 'job',
  'workspace.jobPlural': 'jobs',
  'workspace.drawingVersionSingular': '{count} drawing version',
  'workspace.drawingVersionPlural': '{count} drawing versions',
  'workspace.builtToolSingular': '{count} built tool',
  'workspace.builtToolPlural': '{count} built tools',
  'workspace.canonicalDrawingVersion': 'Canonical drawing version',
  'workspace.selectDrawingVersion': 'Select a drawing version',
  'workspace.versionTitle': 'Version {versionId} of drawing {drawingId}',
  'workspace.versionOption': '{shortId} · v{seq}',
  'workspace.jobsHeading': 'Jobs',
  'workspace.noJobs': 'No jobs yet. Run a tool with this project open and it appears here.',
  'workspace.jobStateSucceeded': 'succeeded',
  'workspace.jobStateRunning': 'running',
  'workspace.jobStateQueued': 'queued',
  'workspace.jobStateFailed': 'failed',
  'workspace.jobStateCancelled': 'cancelled',
  'workspace.jobStatePending': 'pending',
  'workspace.jobKindDetail': '· {kind}',
  'workspace.jobCost': '~${cost}',

  // CloneDialog
  'clone.ariaLabel': 'Clone {name}',
  'clone.title': 'Clone "{name}"',
  'clone.close': 'Close',
  'clone.copyBody': 'This creates a new project you own, copied from "{name}".',
  'clone.cloningStatus': 'Cloning "{name}"…',
  'clone.failedFallback': 'The clone did not go through. Nothing changed.',
  'clone.complete': 'Clone complete: "{name}", owned by {owner}.',
  'clone.ownerFallback': 'you',
  'clone.receiptLabel': 'Receipt: {id}',
  'clone.retry': 'Retry clone',
  'clone.start': 'Clone project',

  // ProjectDiscrepancyRanking
  'discrepancy.sectionLabel': 'Engineering discrepancies across projects',
  'discrepancy.heading': 'Engineering discrepancies',
  'discrepancy.checking': 'Checking saved revisions…',
  'discrepancy.refresh': 'Refresh discrepancies',
  'discrepancy.checkMore': 'Check more projects',
  'discrepancy.rank': 'Rank engineering discrepancies',
  'discrepancy.progress': '{checked} of {total} projects checked.',
  'discrepancy.unavailableCount': ' {count} unavailable.',
  'discrepancy.unreadableCount': ' {count} revisions lack complete comparison evidence.',
  'discrepancy.timeoutError': 'The project scan timed out. Retry this page.',
  'discrepancy.openError': 'This saved revision could not be opened.',
  'discrepancy.projectRevision': '{name}, revision {seq}',
  'discrepancy.noneFound': 'No verified discrepancy found',

  // ProjectOptimizerCoverage
  'optimizer.sectionLabel': 'Optimizer measurement coverage',
  'optimizer.heading': 'Optimizer measurement coverage',
  'optimizer.refresh': 'Refresh optimizer coverage',
  'optimizer.check': 'Check optimizer coverage',
  'optimizer.loading': 'Checking saved drawing revisions…',
  'optimizer.loadError': 'Optimizer measurement coverage could not be read. Try again.',
  'optimizer.empty': 'No saved drawing revisions.',
  'optimizer.checkedCount': 'Checked {checked} of {total} saved drawings.',
  'optimizer.tableCaption': 'Optimizer evidence on current saved revisions',
  'optimizer.colDrawing': 'Drawing',
  'optimizer.colRevision': 'Revision',
  'optimizer.colCount': 'Optimizer count',
  'optimizer.measuredCount': '{count} measured',
  'optimizer.checkMore': 'Check more drawings',
  'optimizer.statusMissing': 'Missing measured optimizer count',
  'optimizer.statusStale': 'Saved optimizer measurement is for an earlier or different graph revision',
  'optimizer.statusInvalid': 'Missing verified optimizer count (saved measurement is invalid)',
  'optimizer.statusUnavailable': 'Saved design unavailable',
  'optimizer.statusChanged': 'Saved revision changed. Refresh to check the current revision.',

  // BoardTiles
  'board.drawingHeading': 'Drawing',
  'board.drawingVersion': 'Version {versionId}',
  'board.drawingFactsPending': "This version's drawing facts are not available yet.",
  'board.drawingCounts': '{polylines} polylines · {layers} layers',
  'board.electricalIncomplete': 'Electrical review incomplete. Cold-voltage check is missing or unverified for this drawing version.',
  'board.noDrawing': 'No drawing mounted',
  'board.versionsHeading': 'Versions',
  'board.versionRow': 'v{seq} · {shortId}',
  'board.previewVersionLabel': 'Preview v{seq} in the drawing',
  'board.previewInDrawing': 'Preview in drawing',
  'board.noVersions': 'No versions yet',
  'board.versionsNeedProject': 'Versions live with a workspace project',
  'board.jobsHeading': 'Jobs',
  'board.jobPending': 'pending',
  'board.jobInputVersion': 'Input version {version}',
  'board.noJobs': 'No jobs yet',
  'board.jobsNeedProject': 'Runs appear here with a project open',
  'board.builtToolsHeading': 'Built tools',
  'board.noBuiltTools': 'No built tools yet',
  'board.builtToolsNeedProject': 'Authored tools attach to the project',
  'board.openTools': 'Open tools',
  'board.catalogHeading': 'Catalog',
  'board.catalogFamilySingular': '{families} family · {tools} tools',
  'board.catalogFamilyPlural': '{families} families · {tools} tools',
  'board.catalogLoading': 'Loading the live catalog',
  'board.sharedHeading': 'Shared everywhere',
  'board.openCapability': 'Open {capability}',

  // VersionList
  'versionList.deltaNoneTitle': 'No entity changes from the parent version',
  'versionList.deltaNoneText': '±0',
  'versionList.deltaTitle': '{added} added · {modified} modified · {deleted} removed (vs. the parent version)',
  'versionList.sourceRefTitle': 'Authored tool receipt {sourceRef}',
  'versionList.sourceRefText': 'authored tool · {shortRef}',
  'versionList.rewindCoverage': "Rewind undoes this agent turn's drawing change only; server side effects and published tools stay as they are.",
  'versionList.previewTab': 'Viewing v{version} read-only',
  'versionList.backToHead': 'Back to head',
  'versionList.previewWriteLock': 'Editing is paused until you return to head.',
  'versionList.previewDrawer': 'Viewing v{version}, read-only preview',
  'versionList.previewDrawerOfLatest': 'Viewing v{version} of {latest}, read-only preview',
  'versionList.recover': 'Recover',
  'versionList.restore': 'Restore',
  'versionList.recovering': 'Recovering…',
  'versionList.restoring': 'Restoring…',
  'versionList.rewindFailed': 'Rewind failed.',
  'versionList.rewinding': 'Rewinding…',
  'versionList.rewind': 'Rewind',
  'versionList.confirmRestore': 'Restore v{version} as the new head?',
  'versionList.confirmRecoverAction': 'Recover from v{version}',
  'versionList.confirmRestoreAction': 'Restore v{version}',
  'versionList.cancel': 'Cancel',
  'versionList.drawingFallback': 'drawing',
  'versionList.head': 'head',
  'versionList.versionTag': 'v{version}',
  'versionList.enterKey': 'Enter',
  'versionList.restoreAriaLabel': 'Restore version {version}',
  'versionList.rewindAriaLabel': 'Rewind version {version}',

  // BuildQueueCard
  'buildQueue.laneBroker': 'tool run',
  'buildQueue.laneFold': 'autonomous run',
  'buildQueue.laneFleet': 'fleet task',
  'buildQueue.actionCancel': 'Cancel',
  'buildQueue.actionRetry': 'Retry',
  'buildQueue.actionPromote': 'Promote',
  'buildQueue.thisSession': 'this session',
  'buildQueue.thisSessionDetail': 'this session · {detail}',
  'buildQueue.spentCost': 'spent {cost}',
  'buildQueue.detailPrefix': '· {detail}',
  'buildQueue.verifiedYes': "Verified: this lane's own terminal artifact exists",
  'buildQueue.verifiedNo': 'Not verified: no terminal artifact for this build',
  'buildQueue.promotedYes': 'Promoted: a promotion receipt exists',
  'buildQueue.promotedNo': 'Not promoted: no promotion receipt',
  'buildQueue.queueWait': 'Queue wait {elapsed}',
  'buildQueue.requestedByTitle': 'Who asked for this build',
  'buildQueue.requestedBy': 'requested by {requester}',
  'buildQueue.estimate': 'est. {elapsed}',
  'buildQueue.receiptSingular': '1 receipt',
  'buildQueue.receiptPlural': '{count} receipts',

  // CheckoutChip
  'checkout.lockedBy': 'Editing locked by {holder}',
  'checkout.until': ' until {horizon}',
  'checkout.readToolsStillRun': 'Read tools still run',

  // Legend
  'legend.title': 'Layers',

  // SelectionReadout
  'selection.kindPolyline': 'Polyline',
  'selection.kindInsert': 'Block insert',
  'selection.kind3dface': '3D face',
  'selection.kindEntity': 'Entity',
  'selection.emptyHint': 'Click an entity to select it',
  'selection.deselect': 'Deselect',
  'selection.fieldHandle': 'Handle',
  'selection.fieldLayer': 'Layer',
  'selection.fieldBlock': 'Block',

  // ToolsPanel
  'tools.defaultSubtitle': 'The classic catalog: click one, set params, run on Leaf. The prompt box above is the primary path.',
  'tools.loadError': 'Couldn’t load tools: {error}',
  'tools.retry': 'Retry',
  'tools.tierAgent': 'Agent',
  'tools.tierUser': 'User',
  'tools.running': 'Running on Leaf…',
  'tools.reviewAndRun': 'Review & run',
  'tools.revise': 'Revise',
  'tools.planLocked': 'Your plan doesn’t include editing tools. Upgrade to run write tools. Read tools still run.',
  'tools.provRun': 'run {run}',
  'tools.provGrants': 'grants {grants}',
  'tools.provGrantsNone': 'none',
  'tools.provReviewer': 'reviewer {reviewer}',
  'tools.provReviewerNotSet': 'not set',
})

const warnedMissingKeys = new Set()
const PLACEHOLDER_RE = /\{([a-zA-Z0-9_]+)\}/g
const PLACEHOLDER_SPLIT_RE = /(\{[a-zA-Z0-9_]+\})/g

function isDevelopment() {
  if (typeof import.meta !== 'undefined' && import.meta.env && typeof import.meta.env.DEV === 'boolean') {
    return import.meta.env.DEV
  }
  if (typeof process !== 'undefined' && process.env && process.env.NODE_ENV) {
    return process.env.NODE_ENV !== 'production'
  }
  return false
}

function lookupTemplate(key) {
  if (Object.hasOwn(messages, key)) return messages[key]
  if (isDevelopment() && !warnedMissingKeys.has(key)) {
    warnedMissingKeys.add(key)
    console.warn(`[messages] Missing message key: ${key}`)
  }
  return null
}

/**
 * Format a catalog message with `{name}` placeholders.
 * Missing keys return the key itself and log once in development.
 */
export function format(key, params) {
  const template = lookupTemplate(key)
  if (template === null) return String(key)
  if (!params) return template
  return template.replace(PLACEHOLDER_RE, (match, name) => (
    Object.hasOwn(params, name) && params[name] != null ? String(params[name]) : match
  ))
}

/**
 * Format a catalog message into an array of strings and React nodes,
 * allowing callers to interpolate `<bdi>` elements inside sentences.
 */
export function formatParts(key, params) {
  const template = lookupTemplate(key)
  if (template === null) return [String(key)]
  if (!params) return [template]
  const parts = []
  for (const segment of template.split(PLACEHOLDER_SPLIT_RE)) {
    if (!segment) continue
    if (segment.startsWith('{') && segment.endsWith('}')) {
      const name = segment.slice(1, -1)
      if (Object.hasOwn(params, name) && params[name] != null) {
        parts.push(params[name])
        continue
      }
    }
    parts.push(segment)
  }
  return parts
}
