import * as THREE from 'three'
import { LineSegments2 } from 'three/examples/jsm/lines/LineSegments2.js'
import { LineSegmentsGeometry } from 'three/examples/jsm/lines/LineSegmentsGeometry.js'
import { LineMaterial } from 'three/examples/jsm/lines/LineMaterial.js'
import { localPositions } from '../components/viewerLocalFrame.js'
import { fontResolver } from './fonts.js'
import { paintLabels } from './labels.js'

// Keep the thin line geometry and its segment attribution for Full Studio
// picking. WebGL's native line primitive does not support portable wide strokes.
export function wideStroke(lines, width, color, fixedColor = true) {
  const geometry = new LineSegmentsGeometry()
  geometry.setPositions(lines.geometry.attributes.position.array)
  const material = new LineMaterial({ color, linewidth: width, transparent: true, opacity: 0.9 })
  const wide = new LineSegments2(geometry, material)
  wide.userData.fixedColor = fixedColor
  lines.material.visible = false
  return wide
}

export function drawHatches(drawing, origin, groupFor, fallback) {
  for (const hatch of drawing.hatches) {
    const group = groupFor(hatch.layer)
    const color = drawing.ink(hatch, fallback(hatch.layer))
    for (const [data, fill] of [[hatch.triangles, true], [hatch.segments, false]]) {
      if (!data.length) continue
      const geometry = new THREE.BufferGeometry()
      geometry.setAttribute('position', new THREE.Float32BufferAttribute(localPositions(data, origin), 3))
      const material = { color, transparent: true, depthWrite: false }
      const object = fill
        ? new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ ...material, opacity: 0.15, side: THREE.DoubleSide }))
        : new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({ ...material, opacity: 0.55 }))
      object.userData = { kind: 'hatch', fixedColor: true }
      object.renderOrder = -1
      group.add(object)
    }
  }
}

// Like Lite, screen labels are orthographic only. Project with the world-space
// camera. Only WebGL buffers have already subtracted the drawing origin.
export function labelOverlay(mount, drawing, fallback) {
  if (!drawing?.blocks.labels.length) return null
  const canvas = document.createElement('canvas')
  canvas.setAttribute('aria-hidden', 'true')
  Object.assign(canvas.style, { position: 'absolute', inset: '0', width: '100%', height: '100%', pointerEvents: 'none' })
  const ctx = canvas.getContext('2d')
  if (!ctx) return null
  const resolveFont = fontResolver(ctx, drawing.styles)
  mount.appendChild(canvas)
  let lastKey, lastLayers
  return {
    dispose: () => canvas.remove(),
    invalidate() { lastKey = undefined },
    paint(camera, layers, width, height, ratio) {
      const { left, right, top, bottom, zoom, position, matrixWorld } = camera
      const e = matrixWorld.elements
      const key = [left, right, top, bottom, zoom, position.x, position.y, e[0], e[1], e[10], width, height, ratio].join(',')
      if (lastKey === key && lastLayers === layers) return
      lastKey = key
      lastLayers = layers
      const w = Math.round(width * ratio), h = Math.round(height * ratio)
      if (w !== canvas.width || h !== canvas.height) { canvas.width = w; canvas.height = h }
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0)
      ctx.clearRect(0, 0, width, height)
      if (e[10] < 0.99999) return
      const view = { left, right, top, bottom, zoom, posX: 0, posY: 0, originX: 0, originY: 0 }
      const roll = Math.atan2(e[1], e[0]) * 180 / Math.PI
      const labels = []
      const toView = point => {
        const x = point[0] - position.x, y = point[1] - position.y
        return [x * e[0] + y * e[1], x * e[4] + y * e[5]]
      }
      const windows = new Map()
      const viewPolygon = polygon => {
        if (!windows.has(polygon)) windows.set(polygon, polygon.map(toView))
        return windows.get(polygon)
      }
      for (const label of drawing.blocks.labels) {
        if (layers?.[label.layer] === false) continue
        labels.push({ ...label, pt: toView(label.pt), fitEnd: label.fitEnd && toView(label.fitEnd),
          clipPolygons: label.clipPolygons?.map(viewPolygon), rotDeg: label.rotDeg - roll })
      }
      paintLabels(ctx, labels, view, width, height, (name, row) => drawing.ink(row, fallback(name)), resolveFont)
    },
  }
}
