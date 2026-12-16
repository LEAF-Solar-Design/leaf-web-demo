// Layer legend overlaid on the viewer: color swatch, count, visibility toggle.
import './panels.css'
import { format } from '../lib/messages.js'

export default function Legend({ layers, counts, colorForLayer, visibleLayers, onToggle }) {
  return (
    <div className="legend">
      <div className="legend-title">{format('legend.title')}</div>
      {layers.map((l) => {
        const n = counts[l] || 0
        const on = visibleLayers[l] !== false
        return (
          <button
            key={l}
            className={`legend-row ${on ? '' : 'off'} ${n === 0 ? 'empty' : ''}`}
            onClick={() => onToggle(l)}
            disabled={n === 0}
          >
            <span className="swatch" style={{ background: colorForLayer(l), opacity: on ? 1 : 0.25 }} />
            <span className="legend-name" title={l}><bdi>{l}</bdi></span>
            <span className="legend-count">{n.toLocaleString()}</span>
          </button>
        )
      })}
    </div>
  )
}
