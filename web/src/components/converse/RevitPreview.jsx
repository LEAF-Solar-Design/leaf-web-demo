import { useEffect, useRef, useState } from 'react'
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { buildSolids } from './revitSolids.js'

export default function RevitPreview({ delta }) {
  const mount = useRef(null)
  const actions = useRef(null)
  const [measurement, setMeasurement] = useState(null)
  const [selection, select] = useState(null)
  const [note, setNote] = useState('')
  const [roofVisible, setRoofVisible] = useState(null)
  const [isolated, setIsolated] = useState(false)
  useEffect(() => {
    select(null)
    setMeasurement(null)
    setRoofVisible(null)
    setIsolated(false)
    const host = mount.current
    const { solids, skipped } = buildSolids(delta)
    if (!solids.length) {
      setNote('No supported geometry in this run.')
      return
    }
    let renderer
    const dispose = () => solids.forEach(mesh => mesh.traverse(part => {
      part.geometry.dispose()
      part.material.dispose()
    }))
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true })
    } catch {
      dispose()
      setNote('3D preview requires WebGL 2. Your test result is still available.')
      return
    }
    const roofs = solids.filter(m => m.userData.type === 'Roof')
    if (roofs.length) setRoofVisible(true)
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
    const dimension = new THREE.BufferGeometry()
    const marker = new THREE.Points(dimension, new THREE.PointsMaterial({
      color: 0xffcc55, size: 9, sizeAttenuation: false, depthTest: false,
    }))
    const line = new THREE.Line(dimension, new THREE.LineBasicMaterial({ color: 0xffcc55, depthTest: false }))
    marker.renderOrder = 3
    line.renderOrder = 2
    marker.visible = line.visible = false
    scene.add(marker, line)
    const draw = () => renderer.render(scene, camera)
    let anchors = null
    const mark = (points) => {
      marker.visible = points.length > 0
      line.visible = points.length === 2
      if (points.length) {
        dimension.setFromPoints([points[0], points[1] || points[0]])
        dimension.attributes.position.needsUpdate = true
        dimension.computeBoundingSphere()
      }
      draw()
    }
    const measure = points => {
      anchors = points
      setMeasurement(points)
      canvas.style.cursor = points ? 'crosshair' : ''
      mark(points || [])
    }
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
    // Snap in screen pixels, then measure in model space. Check visibility at each
    // candidate so a back corner cannot win through a wall at shallow angles.
    const vertices = new Map()
    for (const mesh of solids) {
      const position = mesh.geometry.attributes.position
      const corners = new Map()
      for (let i = 0; i < position.count; i++) {
        const point = new THREE.Vector3().fromBufferAttribute(position, i)
        corners.set(point.toArray().join(','), point)
      }
      vertices.set(mesh, [...corners.values()])
    }
    const nearest = e => {
      const rect = canvas.getBoundingClientRect()
      const candidates = []
      const projected = new THREE.Vector3()
      for (const [mesh, points] of vertices) {
        if (!mesh.visible) continue
        for (const point of points) {
          projected.copy(point).project(camera)
          if (Math.abs(projected.z) > 1) continue
          const distance = Math.hypot((projected.x + 1) * rect.width / 2 + rect.left - e.clientX,
            (1 - projected.y) * rect.height / 2 + rect.top - e.clientY)
          if (distance <= 12) candidates.push({ point, distance })
        }
      }
      const visible = solids.filter(mesh => mesh.visible)
      for (const { point } of candidates.sort((a, b) => a.distance - b.distance).slice(0, 8)) {
        const ray = new THREE.Raycaster(camera.position, point.clone().sub(camera.position).normalize())
        const hit = ray.intersectObjects(visible, false)[0]
        if (!hit || hit.distance + 0.0001 >= point.distanceTo(camera.position)) return point
      }
      return null
    }
    canvas.onpointermove = e => {
      if (!anchors || anchors.length === 2 || e.buttons) return
      const point = nearest(e)
      mark(point ? [...anchors, point] : anchors)
    }
    canvas.onpointerleave = () => { if (anchors) mark(anchors) }
    canvas.onpointerdown = e => { start = [e.clientX, e.clientY] }
    canvas.onclick = e => {
      if (!start || Math.hypot(e.clientX - start[0], e.clientY - start[1]) > 4) return
      if (anchors) {
        const point = nearest(e)
        if (point) measure(anchors.length === 1 ? [anchors[0], point] : [point])
        return
      }
      const rect = canvas.getBoundingClientRect()
      const ray = new THREE.Raycaster()
      ray.setFromCamera(new THREE.Vector2(2 * (e.clientX - rect.left) / rect.width - 1,
        1 - 2 * (e.clientY - rect.top) / rect.height), camera)
      const hit = ray.intersectObjects(solids.filter(m => m.visible), true)[0]
      // The glass and its frame belong to a single window element.
      if (hit) pick(hit.object.parent === scene ? hit.object : hit.object.parent)
    }
    actions.current = {
      toggleMeasure() { measure(anchors ? null : []) },
      isolate() {
        measure(null)
        if (!selected) return
        solids.forEach(m => { m.visible = m === selected })
        setIsolated(true)
        fit()
      },
      toggleRoof() {
        measure(null)
        if (!roofs.length) return
        const visible = !roofs[0].visible
        roofs.forEach(m => { m.visible = visible })
        setRoofVisible(visible)
        if (!visible && selected?.userData.type === 'Roof') pick(null)
        draw()
      },
      reset() {
        measure(null)
        solids.forEach(m => { m.visible = true })
        if (roofs.length) setRoofVisible(true)
        setIsolated(false)
        pick(null)
        fit()
      },
    }
    return () => {
      actions.current = null
      observer.disconnect()
      controls.dispose()
      marker.material.dispose()
      line.material.dispose()
      dimension.dispose()
      dispose()
      renderer.dispose()
      canvas.remove()
    }
  }, [delta])
  return <section aria-label="Revit 3D test preview">
    <strong>3D changes · Studio simulation</strong>
    <div ref={mount} style={{ width: '100%', overflow: 'hidden' }} />
    {note && <p>{note}</p>}
    <p>Drag to orbit, right-drag to pan, scroll to zoom. Pick an element to inspect it.</p>
    {selection && <p title={selection.uniqueId}>{selection.type} · Level {selection.level} m ·
      {selection.type === 'Window' && <> Width {selection.width} m ·</>}
      {['Floor', 'Roof'].includes(selection.type) ? ' Thickness ' : ' Height '}{selection.depth} m · Footprint {selection.area.toFixed(3)} m²</p>}
    {measurement && <p role="status">{measurement.length === 2
      ? `Distance ${measurement[0].distanceTo(measurement[1]).toFixed(3)} m · Pick another corner to restart.`
      : `Snap to the ${measurement.length ? 'second' : 'first'} visible corner.`}</p>}
    <button type="button" className="chip-act" aria-pressed={!!measurement}
      onClick={() => actions.current?.toggleMeasure()}>{measurement ? 'Finish measuring' : 'Measure'}</button>
    {roofVisible !== null && !isolated &&
      <button type="button" className="chip-act" onClick={() => actions.current?.toggleRoof()}>
        {roofVisible ? 'Hide roof' : 'Show roof'}</button>}
    <button type="button" className="chip-act" disabled={!selection || isolated} onClick={() => actions.current?.isolate()}>Isolate</button>
    <button type="button" className="chip-act" onClick={() => actions.current?.reset()}>Show all</button>
  </section>
}
