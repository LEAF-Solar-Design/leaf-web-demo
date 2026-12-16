// Exact-once disposal for Three.js geometries, materials (single or array) and textures.
// Deduplication is scoped per teardown so shared resources are disposed once per pass
// without permanently blocking disposal if a resource is later reused.

export function disposeResourceOnce(resource, seen = null) {
  if (!resource || typeof resource.dispose !== 'function') return false
  if (seen) {
    if (seen.has(resource)) return false
    seen.add(resource)
  }
  resource.dispose()
  return true
}

function disposeMaterialResources(material, counts, seen) {
  if (!material) return
  if (Array.isArray(material)) {
    for (let i = 0; i < material.length; i += 1) {
      disposeMaterialResources(material[i], counts, seen)
    }
    return
  }
  for (const key of Object.keys(material)) {
    const value = material[key]
    if (value && value.isTexture && disposeResourceOnce(value, seen)) {
      counts.textures += 1
    }
  }
  if (disposeResourceOnce(material, seen)) {
    counts.materials += 1
  }
}

export function disposeObjectResources(root, seen = new Set()) {
  const counts = { geometries: 0, materials: 0, textures: 0 }
  if (!root) return counts
  const visit = (node) => {
    if (!node) return
    if (node.geometry && disposeResourceOnce(node.geometry, seen)) {
      counts.geometries += 1
    }
    if (node.material) {
      disposeMaterialResources(node.material, counts, seen)
    }
  }
  if (typeof root.traverse === 'function') root.traverse(visit)
  else visit(root)
  if (root.background?.isTexture && disposeResourceOnce(root.background, seen)) {
    counts.textures += 1
  }
  if (root.environment?.isTexture && disposeResourceOnce(root.environment, seen)) {
    counts.textures += 1
  }
  return counts
}

export function disposeGroupChildren(group, seen = new Set()) {
  const counts = { geometries: 0, materials: 0, textures: 0 }
  if (!group) return counts
  const children = Array.isArray(group.children) ? [...group.children] : []
  for (let i = 0; i < children.length; i += 1) {
    const sub = disposeObjectResources(children[i], seen)
    counts.geometries += sub.geometries
    counts.materials += sub.materials
    counts.textures += sub.textures
  }
  if (typeof group.clear === 'function') group.clear()
  return counts
}
