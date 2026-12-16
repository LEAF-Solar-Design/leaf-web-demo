// Exact-once disposal for Three.js geometries, materials (single or array) and textures.
// A WeakSet prevents double-disposal when resources are shared across meshes or when
// both a scene teardown and an overlay effect cleanup run on drawing or project switch.
const disposedResources = new WeakSet()

export function disposeResourceOnce(resource) {
  if (!resource || typeof resource.dispose !== 'function') return false
  if (disposedResources.has(resource)) return false
  disposedResources.add(resource)
  resource.dispose()
  return true
}

function disposeMaterialResources(material, counts) {
  if (!material) return
  if (Array.isArray(material)) {
    for (let i = 0; i < material.length; i += 1) {
      disposeMaterialResources(material[i], counts)
    }
    return
  }
  for (const key of Object.keys(material)) {
    const value = material[key]
    if (value && value.isTexture && disposeResourceOnce(value)) {
      counts.textures += 1
    }
  }
  if (disposeResourceOnce(material)) {
    counts.materials += 1
  }
}

export function disposeObjectResources(root) {
  const counts = { geometries: 0, materials: 0, textures: 0 }
  if (!root) return counts
  const visit = (node) => {
    if (!node) return
    if (node.geometry && disposeResourceOnce(node.geometry)) {
      counts.geometries += 1
    }
    if (node.material) {
      disposeMaterialResources(node.material, counts)
    }
  }
  if (typeof root.traverse === 'function') root.traverse(visit)
  else visit(root)
  if (root.background?.isTexture && disposeResourceOnce(root.background)) {
    counts.textures += 1
  }
  if (root.environment?.isTexture && disposeResourceOnce(root.environment)) {
    counts.textures += 1
  }
  return counts
}

export function disposeGroupChildren(group) {
  const counts = { geometries: 0, materials: 0, textures: 0 }
  if (!group) return counts
  const children = Array.isArray(group.children) ? [...group.children] : []
  for (let i = 0; i < children.length; i += 1) {
    const sub = disposeObjectResources(children[i])
    counts.geometries += sub.geometries
    counts.materials += sub.materials
    counts.textures += sub.textures
  }
  if (typeof group.clear === 'function') group.clear()
  return counts
}
