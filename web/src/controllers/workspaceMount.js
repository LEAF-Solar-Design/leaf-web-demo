// The ONE definition of what each mode mounts into WorkspaceControllerProvider
// (convergence bug (c), docs/convergence/ACCEPTANCE.md; sol finding: the two
// call sites had drifted structurally and merging them blind would change the
// console's version/undo/redo wiring).
//
// Every divergence between the modes is a NAMED DECISION here, not an
// accident of two files:
//
//   * retryNotFound is the CONSOLE's alone. The console's converse attach
//     retries a not_found once through the cache reset (App's original
//     `retryNotFound: true`, commit 146da651); the operator stage never did,
//     because its drawing can legitimately be absent (empty operator session)
//     and a retry loop against a drawing that does not exist is just latency.
//
//   * The W3-tail decision is made by the console binding program
//     (studio-console-binding-p3-1202): the console's converse session follows
//     the canvas drawing identity, falling back to CONSOLE_CONVERSE_DRAWING_ID
//     when absent. Version, undo and redo wiring is unchanged.
//
//   * drawingOptions are the OPERATOR's alone. The stage binds its loaders to
//     the public-demo flag (the one reading SiteRoot made of `?demo`) and
//     wires the intake/selection callbacks into StageScene's local state. The
//     console passes NO options: useDrawingVersionController's defaults are
//     the authenticated api.js loaders the console has always used.
//
// The W3 one-shell mount calls these with its mode and moves the mount point;
// the shapes themselves are already converged here.
import {
  getDrawingIntake,
  getDrawingVersions,
  redoDrawing,
  undoDrawing,
} from '../api.js'
import { humanizeError } from '../errorHumanize.js'

export const CONSOLE_CONVERSE_DRAWING_ID = 'rooftop_demo'

// One frozen options object keeps the provider's onVersionEvent/onError
// callbacks stable across drawing changes. Mounts are memoized per drawing,
// with the oldest entry evicted once the cache exceeds 32 drawings.
const CONSOLE_DRAWING_OPTIONS = Object.freeze({})
const CONSOLE_MOUNTS = new Map()
const CONSOLE_MOUNT_CACHE_LIMIT = 32

export function consoleWorkspaceMount(drawingId) {
  const id = typeof drawingId === 'string' && drawingId ? drawingId : CONSOLE_CONVERSE_DRAWING_ID
  if (!CONSOLE_MOUNTS.has(id)) {
    CONSOLE_MOUNTS.set(id, Object.freeze({
      drawingId: id,
      retryNotFound: true,
      drawingOptions: CONSOLE_DRAWING_OPTIONS,
    }))
    if (CONSOLE_MOUNTS.size > CONSOLE_MOUNT_CACHE_LIMIT) {
      CONSOLE_MOUNTS.delete(CONSOLE_MOUNTS.keys().next().value)
    }
  }
  return CONSOLE_MOUNTS.get(id)
}

export function operatorWorkspaceMount({
  drawingId,
  publicDemo = false,
  onApplyIntake,
  onResetSelection,
} = {}) {
  return {
    drawingId,
    retryNotFound: false,
    drawingOptions: {
      formatError: humanizeError,
      loadHead: (id) => getDrawingIntake(publicDemo, id, 'head'),
      loadVersion: (id, version) => getDrawingIntake(publicDemo, id, version),
      // Slice 6a: /try now renders the SAME VersionList primitive /app's
      // drawer does, delta chips included, so it forwards the controller's
      // options (`{ includeDeltas: true }`) instead of dropping them. This is
      // the deliberate re-pin of
      // e2e/local/version-restore.spec.mjs:326, which asserted the ABSENCE of
      // include_deltas on this surface.
      loadVersions: (id, options) => getDrawingVersions(publicDemo, id, options),
      undoVersion: (id, capability) => undoDrawing(publicDemo, id, capability),
      redoVersion: (id, capability) => redoDrawing(publicDemo, id, capability),
      onApplyIntake,
      onResetSelection,
    },
  }
}
