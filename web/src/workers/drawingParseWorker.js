// Module Web Worker for pure off-thread drawing preparation and engine intake conversion.
// Returns geometry coordinates in transferable TypedArrays (ArrayBuffer transfer list).
import { prepareDrawingData } from '../drawingCanvas/presentation.js'
import { engineIntake } from '../cadedit/engineIntake.js'
import { packEngineIntake, packPreparedDrawing } from './drawingPrepareCodec.js'

self.addEventListener('message', (event) => {
  const msg = event.data
  if (!msg || typeof msg !== 'object') return
  const { id, op } = msg
  try {
    if (op === 'prepareDrawing') {
      const prepared = prepareDrawingData(msg.raw, msg.supplement ?? null)
      const { payload, transferables } = packPreparedDrawing(prepared)
      self.postMessage({ id, ok: true, result: payload }, transferables)
      return
    }
    if (op === 'engineIntake') {
      const entityList = msg.entities
      if (Array.isArray(entityList) && Array.isArray(msg.groups) && msg.groups.length) {
        entityList.groups = msg.groups
      }
      const intake = engineIntake(
        entityList,
        msg.documentId ?? '',
        msg.catalogue,
        msg.sourceEntityCount ?? null,
      )
      const { payload, transferables } = packEngineIntake(intake)
      self.postMessage({ id, ok: true, result: payload }, transferables)
      return
    }
    self.postMessage({ id, ok: false, error: `Unknown worker op: ${String(op)}` })
  } catch (err) {
    self.postMessage({ id, ok: false, error: err?.message || 'Drawing preparation failed' })
  }
})
