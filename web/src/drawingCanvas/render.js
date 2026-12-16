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

function linearHatchColors(gradient, positions) {
  if (gradient?.enabled !== true || gradient.name !== 'LINEAR' || gradient.single_color !== false ||
      gradient.shift !== 0 || !Number.isFinite(gradient.angle) ||
      (gradient.reserved !== undefined && gradient.reserved !== 0) ||
      (gradient.tint !== undefined && !Number.isFinite(gradient.tint)) ||
      !Array.isArray(gradient.colors) || gradient.colors.length !== 2) return null

  const [a, b] = gradient.colors
  const [start, end] = a?.position === 1 ? [b, a] : [a, b]
  if (start?.position !== 0 || end?.position !== 1 || start.rgb === end.rgb) return null
  for (const { rgb, aci } of gradient.colors) {
    if (!Number.isInteger(rgb) || rgb < 0 || rgb > 0xffffff ||
        (aci !== undefined && (!Number.isInteger(aci) || aci < 0 || aci > 256))) return null
  }

  // Use one projection range across all triangles and islands in the local frame.
  const dx = Math.cos(gradient.angle), dy = Math.sin(gradient.angle)
  const project = i => (positions[i] - positions[0]) * dx + (positions[i + 1] - positions[1]) * dy
  let min = Infinity, max = -Infinity
  for (let i = 0; i < positions.length; i += 3) {
    const p = project(i)
    min = Math.min(min, p)
    max = Math.max(max, p)
  }
  const span = max - min
  if (!Number.isFinite(span) || span <= 0) return null

  // Three converts packed sRGB hex colors to linear RGB before interpolation.
  const from = new THREE.Color(start.rgb), to = new THREE.Color(end.rgb)
  const color = new THREE.Color()
  const colors = new Float32Array(positions.length)
  for (let i = 0; i < positions.length; i += 3) {
    color.lerpColors(from, to, (project(i) - min) / span).toArray(colors, i)
  }
  return new THREE.BufferAttribute(colors, 3)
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
      if (fill && hatch.solid === true) {
        const colors = linearHatchColors(hatch.gradient, geometry.attributes.position.array)
        if (colors) {
          geometry.setAttribute('color', colors)
          material.vertexColors = true
          material.color = 0xffffff
        }
      }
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
  let disposed = false
  return {
    dispose: () => {
      if (disposed) return
      disposed = true
      canvas.width = 0
      canvas.height = 0
      canvas.remove()
    },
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
