import * as THREE from 'three'

const isPoint = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite)
const colors = { Floor: 0x468c90, Wall: 0xd4d9de, Roof: 0x7590ac, Window: 0x243944 }

// Build in the wall's elevation plane, then align it to the host centreline.
// The wall and frame both have actual holes so a cut remains visible in isolation.
function verticalSlab(wall, width, height, level, thickness, opening) {
  const [x, y] = wall.begin
  const dx = wall.end[0] - x
  const dy = wall.end[1] - y
  const shape = new THREE.Shape()
  shape.moveTo(-width / 2, 0)
  shape.lineTo(width / 2, 0)
  shape.lineTo(width / 2, height)
  shape.lineTo(-width / 2, height)
  shape.closePath()
  const left = -opening.width / 2
  const right = opening.width / 2
  const bottom = opening.level - level
  const top = bottom + opening.height
  const hole = new THREE.Path()
  hole.moveTo(left, bottom)
  hole.lineTo(left, top)
  hole.lineTo(right, top)
  hole.lineTo(right, bottom)
  hole.closePath()
  shape.holes.push(hole)
  const geometry = new THREE.ExtrudeGeometry(shape, { depth: thickness, bevelEnabled: false })
  geometry.translate(0, 0, -thickness / 2)
  geometry.rotateX(Math.PI / 2)
  geometry.rotateZ(Math.atan2(dy, dx))
  geometry.translate(x + dx / 2, y + dy / 2, level)
  return geometry
}

function frameGeometry(wall, pane) {
  const inset = Math.min(0.055, pane.width / 5, pane.height / 5)
  const opening = { width: pane.width - 2 * inset, height: pane.height - 2 * inset, level: pane.level + inset }
  const thickness = Math.min(0.12, wall.thickness)
  const frame = verticalSlab(wall, pane.width, pane.height, pane.level, thickness, opening)
  const glass = new THREE.BoxGeometry(opening.width, thickness / 8, opening.height)
  const [x, y] = wall.begin
  const dx = wall.end[0] - x
  const dy = wall.end[1] - y
  glass.rotateZ(Math.atan2(dy, dx))
  glass.translate(x + dx / 2, y + dy / 2, pane.level + pane.height / 2)
  return { frame, glass }
}

// Test-run deltas retain metres even when the drawing overlay uses other units.
export function buildSolids(delta) {
  const items = []
  const walls = new Map()
  const openings = new Map()
  let remaining = 16000
  let skipped = 0
  for (const list of [delta?.created, delta?.updated]) {
    if (!Array.isArray(list)) continue
    for (const item of list) {
      const { type, points, level, height, thickness, uniqueId } = item || {}
      const depth = type === 'Floor' || type === 'Roof' ? thickness : height
      if (typeof type !== 'string' || !Object.hasOwn(colors, type) || typeof uniqueId !== 'string' || !uniqueId ||
          !Number.isFinite(level) || !Number.isFinite(depth) || depth <= 0 ||
          !Array.isArray(points) || points.length < 3 || points.length > Math.min(1024, remaining) ||
          items.length >= 1000 || !points.every(isPoint)) {
        skipped++
        continue
      }
      remaining -= points.length
      const outline = points.map(([x, y]) => new THREE.Vector2(x, y))
      const area = Math.abs(THREE.ShapeUtils.area(outline))
      if (!area || !Number.isFinite(area)) {
        skipped++
        continue
      }
      items.push({ item, outline, area, depth })
      if (type === 'Wall') walls.set(uniqueId, item)
    }
  }

  // Resolve hosts before drawing, even if the windows precede them in the delta.
  for (const { item } of items) {
    if (item.type !== 'Window') continue
    const wall = walls.get(item.hostId)
    if (!wall || !isPoint(wall.begin) || !isPoint(wall.end) ||
        !Number.isFinite(wall.thickness) || wall.thickness <= 0 ||
        !Number.isFinite(item.width) || item.width <= 0 || openings.has(wall) ||
        item.level <= wall.level || item.level + item.height >= wall.level + wall.height) continue
    const length = Math.hypot(wall.end[0] - wall.begin[0], wall.end[1] - wall.begin[1])
    if (Number.isFinite(length) && item.width < length) openings.set(wall, { pane: item, length })
  }

  const solids = []
  for (const { item, outline, area, depth } of items) {
    const { type, uniqueId, level } = item
    let geometry, glass
    if (type === 'Window') {
      const wall = walls.get(item.hostId)
      if (openings.get(wall)?.pane !== item) {
        skipped++
        continue
      }
      const parts = frameGeometry(wall, item)
      geometry = parts.frame
      glass = parts.glass
    } else if (openings.has(item)) {
      const { pane, length } = openings.get(item)
      geometry = verticalSlab(item, length, depth, level, item.thickness, pane)
    } else {
      geometry = new THREE.ExtrudeGeometry(new THREE.Shape(outline), { depth, bevelEnabled: false })
      // The floor reference plane is its top face. A flat roof uses its underside.
      geometry.translate(0, 0, type === 'Floor' ? level - depth : level)
    }
    const color = colors[type]
    const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ color }))
    mesh.userData = { uniqueId, type, level, depth, area, color }
    if (glass) {
      mesh.userData.width = item.width
      mesh.userData.hostId = item.hostId
      mesh.add(new THREE.Mesh(glass, new THREE.MeshStandardMaterial({
        color: 0x72c8ec, roughness: 0.15, transparent: true, opacity: 0.55, depthWrite: false,
      })))
    }
    solids.push(mesh)
  }
  return { solids, skipped }
}
