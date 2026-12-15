import React, { forwardRef } from 'react'
import Viewer from '../components/Viewer.jsx'
import { prepareDrawing } from './presentation.js'
import { drawHatches, labelOverlay, wideStroke } from './render.js'

// Keep the renderer and its Three.js extensions out of flag-off exports.
// The existing Viewer still owns the scene, camera, edit state and picking.
const renderer = { prepareDrawing, drawHatches, labelOverlay, wideStroke }

export default forwardRef(function StudioViewer({ drawingFidelity, ...props }, ref) {
  return <Viewer {...props} ref={ref} drawingRenderer={drawingFidelity ? renderer : null} />
})
