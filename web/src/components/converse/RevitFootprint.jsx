import { useEffect, useRef, useState } from 'react'
import { humanizeError } from '../../errorHumanize.js'
import { footprintFile, parseFootprint, readOutline } from './revitFootprint.js'

function Diagram({ ring, area }) {
  const xs = ring.map(p => p[0]), ys = ring.map(p => -p[1])
  const x = Math.min(...xs), y = Math.min(...ys)
  const w = Math.max(...xs) - x, h = Math.max(...ys) - y
  const pad = Math.max(w, h) * 0.08
  return <>
    <svg width="100%" height="128" role="img" aria-label="Footprint plan"
      viewBox={[x - pad, y - pad, w + 2 * pad, h + 2 * pad].join(' ')}>
      <polygon points={ring.map(([u, v]) => [u, -v].join(',')).join(' ')}
        fill="currentColor" fillOpacity=".1" stroke="currentColor" strokeWidth="2" vectorEffect="non-scaling-stroke" />
    </svg>
    <p>{ring.length} sides · {Number(area.toPrecision(8))} m²</p>
  </>
}

export default function RevitFootprint({ footprint, setFootprint, fields, values, setValues, busy, setReading }) {
  const [message, setMessage] = useState('')
  const reader = useRef(null)
  useEffect(() => () => reader.current?.abort(), [])
  const withHeights = ['lowerHeight', 'upperHeight'].every(name =>
    fields.some(field => field.name === name && field.type === 'number'))
  let shape, error
  if (footprint.enabled) {
    try { shape = readOutline(footprint) } catch (e) { error = humanizeError(e) }
  }
  function change(patch) {
    setMessage('')
    setFootprint({ ...footprint, ...patch })
  }
  function save() {
    try {
      const json = footprintFile(shape.ring, withHeights ? values : null)
      const link = document.createElement('a')
      link.href = URL.createObjectURL(new Blob([json], { type: 'application/json' }))
      link.download = 'revit-footprint.json'
      link.click()
      setTimeout(() => URL.revokeObjectURL(link.href), 0)
      setMessage('')
    } catch (e) { setMessage(humanizeError(e)) }
  }
  function load(event) {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (!file) return
    if (file.size > 32768) { setMessage('Choose a footprint file up to 32 KB.'); return }
    const next = new FileReader()
    reader.current = next
    setReading(true)
    next.onload = () => {
      try {
        const { text, heights } = parseFootprint(next.result)
        if (withHeights && heights) setValues(previous => ({ ...previous, ...heights }))
        change({ enabled: true, custom: true, text })
        setMessage(withHeights && heights ? 'Loaded outline and both heights.' : 'Loaded outline only.')
      } catch (e) { setMessage(humanizeError(e)) }
    }
    next.onerror = () => setMessage('Could not read the footprint file.')
    next.onloadend = () => setReading(false)
    next.readAsText(file)
  }
  return <fieldset disabled={busy}>
    <legend>Test selection</legend>
    <label><input type="checkbox" checked={footprint.enabled}
      onChange={e => change({ enabled: e.target.checked })} /> Select a footprint</label>
    {footprint.enabled && <>
      <label><input type="checkbox" checked={!!footprint.custom}
        onChange={e => change({ custom: e.target.checked, text: footprint.text ??
          shape?.ring.map(p => p.join(', ')).join('\n') ?? '' })} /> Edit corners</label>
      {footprint.custom ? <label>X,Y in metres, one corner per line. The last side closes automatically.
        <textarea rows={5} maxLength={12000} value={footprint.text}
          onChange={e => change({ text: e.target.value })} /></label>
        : ['width', 'depth'].map(key => <label key={key}>
          {key === 'width' ? 'Width (m)' : 'Depth (m)'}
          <input type="number" step="any" min="0.01" max="10000" value={footprint[key]}
            onChange={e => change({ [key]: e.target.value, text: undefined })} />
        </label>)}
      {shape ? <Diagram {...shape} /> : <p role="alert">{error}</p>}
      <button type="button" className="chip-act" disabled={!shape} onClick={save}>
        {withHeights ? 'Save outline and heights' : 'Save outline'}</button>
    </>}
    <label>Open footprint (.json)<input type="file" accept=".json,application/json" onChange={load} /></label>
    {message && <p role="status">{message}</p>}
  </fieldset>
}
