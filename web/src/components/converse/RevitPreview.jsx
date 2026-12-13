import { useEffect, useRef, useState } from 'react'
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { buildSolids } from './revitSolids.js'

export default function RevitPreview({ delta }) {
  const mount = useRef(null)
  const actions = useRef(null)
  const [selection, select] = useState(null)
  const [note, setNote] = useState('')
  useEffect(() => {
    const host = mount.current
    const { solids, skipped } = buildSolids(delta)
    if (!solids.length) {
      setNote('No supported floor or wall geometry in this run.')
      return
    }
    let renderer
    const dispose = () => solids.forEach(m => { m.geometry.dispose(); m.material.dispose() })
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true })
    } catch {
      dispose()
      setNote('3D preview requires WebGL 2. Your test result is still available.')
      return
    }
    setNote(skipped ? skipped + ' changes omitted from 3D.' : '')
    const canvas = renderer.domElement
    host.appendChild(canvas)
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2))
    const scene = new THREE.Scene()
    scene.background = new THREE.Color(0x18252e)
    const sun = new THREE.DirectionalLight(0xffffff, 2)
    sun.position.set(4, -5, 8)
    scene.add(...solids, sun, new THREE.AmbientLight(0xffffff, 1.3))
    const camera = new THREE.PerspectiveCamera(42, 1, 0.01, 10000)
    camera.up.set(0, 0, 1)
    const controls = new OrbitControls(camera, canvas)
    const draw = () => renderer.render(scene, camera)
    controls.addEventListener('change', draw)
    const fit = () => {
      const box = new THREE.Box3()
      for (const mesh of solids) if (mesh.visible) box.expandByObject(mesh)
      const center = box.getCenter(new THREE.Vector3())
      const radius = Math.max(0.01, box.getSize(new THREE.Vector3()).length() / 2)
      const distance = 1.1 * radius / Math.sin(Math.atan(Math.tan(Math.PI * 42 / 360) * Math.min(1, camera.aspect)))
      camera.near = radius / 1000
      camera.far = distance * 100
      camera.updateProjectionMatrix()
      controls.target.copy(center)
      camera.position.set(1, -1.5, 1).setLength(distance).add(center)
      controls.update()
      draw()
    }
    const size = () => {
      const w = Math.max(1, host.clientWidth)
      renderer.setSize(w, 300)
      camera.aspect = w / 300
      fit()
    }
    size()
    const observer = new ResizeObserver(size)
    observer.observe(host)
    let selected, start
    const pick = mesh => {
      if (selected) selected.material.color.setHex(selected.userData.color)
      selected = mesh
      if (mesh) mesh.material.color.setHex(0xffae45)
      select(mesh?.userData)
      draw()
    }
    canvas.onpointerdown = e => { start = [e.clientX, e.clientY] }
    canvas.onclick = e => {
      if (!start || Math.hypot(e.clientX - start[0], e.clientY - start[1]) > 4) return
      const rect = canvas.getBoundingClientRect()
      const ray = new THREE.Raycaster()
      ray.setFromCamera(new THREE.Vector2(2 * (e.clientX - rect.left) / rect.width - 1,
        1 - 2 * (e.clientY - rect.top) / rect.height), camera)
      const hit = ray.intersectObjects(solids.filter(m => m.visible), false)[0]
      if (hit) pick(hit.object)
    }
    actions.current = {
      isolate() { if (selected) { solids.forEach(m => { m.visible = m === selected }); fit() } },
      reset() { solids.forEach(m => { m.visible = true }); pick(null); fit() },
    }
    return () => {
      actions.current = null
      observer.disconnect()
      controls.dispose()
      dispose()
      renderer.dispose()
      canvas.remove()
    }
  }, [delta])
  return <section aria-label="Revit 3D test preview">
    <strong>3D changes · Studio simulation</strong>
    <div ref={mount} style={{ width: '100%', overflow: 'hidden' }} />
    {note && <p>{note}</p>}
    <p>Drag to orbit, right-drag to pan, scroll to zoom. Pick a wall or floor to inspect it.</p>
    {selection && <p title={selection.uniqueId}>{selection.type} · Level {selection.level} m ·
      {selection.type === 'Floor' ? ' Thickness ' : ' Height '}{selection.depth} m · Footprint {selection.area.toFixed(3)} m²</p>}
    <button type="button" className="chip-act" disabled={!selection} onClick={() => actions.current?.isolate()}>Isolate</button>
    <button type="button" className="chip-act" onClick={() => actions.current?.reset()}>Show all</button>
  </section>
}
