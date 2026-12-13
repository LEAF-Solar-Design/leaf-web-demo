import * as THREE from 'three'

// Test-run deltas retain metres even when the drawing overlay uses other units.
export function buildSolids(delta) {
  const solids = []
  let remaining = 16000
  let skipped = 0
  for (const list of [delta?.created, delta?.updated]) {
    if (!Array.isArray(list)) continue
    for (const item of list) {
      const { type, points, level, height, thickness, uniqueId } = item || {}
      const depth = type === 'Floor' ? thickness : height
      if (!['Wall', 'Floor'].includes(type) || typeof uniqueId !== 'string' || !uniqueId ||
          !Number.isFinite(level) || !Number.isFinite(depth) || depth <= 0 ||
          !Array.isArray(points) || points.length < 3 || points.length > Math.min(1024, remaining) ||
          solids.length >= 1000 || !points.every(p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite))) {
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
      const geometry = new THREE.ExtrudeGeometry(new THREE.Shape(outline), { depth, bevelEnabled: false })
      // A floor's reference plane is its top face.
      geometry.translate(0, 0, type === 'Floor' ? level - depth : level)
      const color = type === 'Floor' ? 0x468c90 : 0xd4d9de
      const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ color }))
      mesh.userData = { uniqueId, type, level, depth, area, color }
      solids.push(mesh)
    }
  }
  return { solids, skipped }
}
