import * as THREE from 'three'
import { solarStringMembershipOf } from './solarGraphOverlay.js'

const clipAxes = ['x', 'y', 'z']

// Intersect the segment with all three clip intervals. Both endpoints can
// be outside the viewport while the segment itself crosses it.
function intersectsClip(a, b) {
  if (a.equals(b)) return false
  let first = 0
  let last = 1
  for (const axis of clipAxes) {
    const start = a[axis]
    const delta = b[axis] - start
    if (!Number.isFinite(start) || !Number.isFinite(delta)) return false
    if (delta === 0) {
      if (start < -1 || start > 1) return false
      continue
    }
    const entry = (-1 - start) / delta
    const exit = (1 - start) / delta
    first = Math.max(first, Math.min(entry, exit))
    last = Math.min(last, Math.max(entry, exit))
    if (first >= last) return false
  }
  return true
}

// Unattached, disposable rendering resources for already projected geometry.
export function buildSolarGraphOverlayLayer(polylines, { x = 0, y = 0 } = {}) {
  const group = new THREE.Group()
  const batches = new Map()
  const resources = []
  const pickBatches = new Map()
  const routes = new Map()
  let frame = null
  // Size each GPU attribute first so there is no temporary number array or
  // second copy of every vertex when the next saved group appears.
  for (const { color, pts } of polylines) {
    if (!batches.has(color)) batches.set(color, { length: 0, offset: 0, routeStarts: new Map(), strings: [] })
    batches.get(color).length += Math.max(0, pts.length - 1) * 6
  }
  for (const batch of batches.values()) {
    batch.positions = new Float32Array(batch.length)
  }
  for (const line of polylines) {
    const { color, pts, route } = line
    const batch = batches.get(color)
    const { positions } = batch
    const start = batch.offset
    let offset = start
    for (let index = 1; index < pts.length; index += 1) {
      const a = pts[index - 1]
      const b = pts[index]
      positions[offset++] = a[0] - x
      positions[offset++] = a[1] - y
      positions[offset++] = 1.5
      positions[offset++] = b[0] - x
      positions[offset++] = b[1] - y
      positions[offset++] = 1.5
    }
    batch.offset = offset
    const membership = solarStringMembershipOf(line)
    if (membership && offset > start) batch.strings.push({ start: start / 3, end: offset / 3, membership })
    if (route && offset > start) {
      // Three reports the segment's first vertex index for non-indexed LineSegments.
      for (let segment = start; segment < offset; segment += 6) batch.routeStarts.set(segment / 3, route.id)
      routes.set(route.id, { positions, start, end: offset })
    }
  }
  for (const [color, { positions, routeStarts, strings }] of batches) {
    const geometry = new THREE.BufferGeometry()
    const attribute = new THREE.BufferAttribute(positions, 3)
    attribute.setUsage(THREE.StaticDrawUsage)
    geometry.setAttribute('position', attribute)
    const material = new THREE.LineBasicMaterial({ color, depthTest: false,
      depthWrite: false, transparent: false, opacity: 1 })
    const mesh = new THREE.LineSegments(geometry, material)
    mesh.renderOrder = 8
    if (strings.length) {
      mesh.onAfterRender = (_renderer, _scene, camera) => {
        if (!frame || !group.parent || !camera.isOrthographicCamera) return
        const { transform, a, b, memberships } = frame
        const { start: first, count } = geometry.drawRange
        if (!Number.isInteger(first) || first < 0 || first % 2 !== 0 || !(count > 0)) return
        transform.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse).multiply(mesh.matrixWorld)
        for (const { start, end, membership } of strings) {
          if (start < first || end > first + count) continue
          for (let vertex = start; vertex < end; vertex += 2) {
            a.fromBufferAttribute(attribute, vertex).applyMatrix4(transform)
            b.fromBufferAttribute(attribute, vertex + 1).applyMatrix4(transform)
            if (intersectsClip(a, b)) {
              memberships.push(membership)
              break
            }
          }
        }
      }
    }
    group.add(mesh)
    resources.push({ geometry, material })
    if (routeStarts.size) pickBatches.set(mesh, routeStarts)
  }
  const pickObjects = [...pickBatches.keys()]
  let selected = null
  let highlight = null
  function disposeHighlight() {
    if (!highlight) return
    highlight.removeFromParent()
    highlight.geometry.dispose()
    highlight.material.dispose()
    highlight = null
  }
  function selectRoute(id) {
    if (disposed || id === selected) return
    disposeHighlight()
    selected = id
    const route = routes.get(id)
    if (!route) return
    const { positions, start, end } = route
    const geometry = new THREE.BufferGeometry()
    geometry.setAttribute('position', new THREE.BufferAttribute(positions.slice(start, end), 3))
    const material = new THREE.LineBasicMaterial({ color: '#fef08a', depthTest: false, depthWrite: false })
    highlight = new THREE.LineSegments(geometry, material)
    highlight.renderOrder = 10
    group.add(highlight)
  }
  let disposed = false
  function captureStringDraws(render) {
    if (disposed || frame) {
      render()
      return null
    }
    frame = { transform: new THREE.Matrix4(), a: new THREE.Vector3(), b: new THREE.Vector3(), memberships: [] }
    try {
      render()
      return Object.freeze(frame.memberships)
    } finally {
      frame = null
    }
  }
  return { group, pickObjects, selectRoute, captureStringDraws, routesFromHits: hits => {
    const ids = new Set()
    for (const hit of hits) {
      const id = pickBatches.get(hit.object)?.get(hit.index)
      if (id != null) ids.add(id)
    }
    return [...ids]
  }, dispose: () => {
    if (disposed) return
    disposed = true
    disposeHighlight()
    group.removeFromParent()
    group.clear()
    for (const { geometry, material } of resources) {
      geometry.dispose()
      material.dispose()
    }
  } }
}
