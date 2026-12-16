// Calm, token-styled readout of the entity the user picked in the viewport.
// Driven purely by user picking state (not by a Result envelope). Shows the
// DWG handle, entity kind, and layer, with a plain-text deselect affordance.
// No chip badges, no emoji, no animated loader; colors come from the calm
// --cv-* CSS variables (see styles.css).
import './panels.css'
import { format } from '../lib/messages.js'

const KIND_KEY = {
  polyline: 'selection.kindPolyline',
  insert: 'selection.kindInsert',
  '3dface': 'selection.kind3dface',
  entity: 'selection.kindEntity',
}

export default function SelectionReadout({ selection, onDeselect, onCopyLink = null }) {
  if (!selection) {
    return (
      <div className="selection-readout empty">
        <span className="sel-hint">{format('selection.emptyHint')}</span>
      </div>
    )
  }

  const kind = format(KIND_KEY[selection.kind] || 'selection.kindEntity')

  return (
    <div className="selection-readout">
      <div className="sel-head">
        <span className="sel-kind" title={kind}>{kind}</span>
        <span className="sel-actions" style={{ display: 'inline-flex', gap: 6 }}>
          {typeof onCopyLink === 'function' && (
            <button type="button" className="sel-clear" data-testid="selection-copy-link" onClick={onCopyLink}>
              Copy link
            </button>
          )}
          <button type="button" className="sel-clear" onClick={onDeselect}>
            {format('selection.deselect')}
          </button>
        </span>
      </div>
      <dl className="sel-fields">
        <div className="sel-field">
          <dt>{format('selection.fieldHandle')}</dt>
          <dd className="sel-handle" title={selection.handle || undefined}>
            {selection.handle ? <bdi>{selection.handle}</bdi> : selection.handle}
          </dd>
        </div>
        <div className="sel-field">
          <dt>{format('selection.fieldLayer')}</dt>
          <dd title={selection.layer || undefined}>
            {selection.layer ? <bdi>{selection.layer}</bdi> : '·'}
          </dd>
        </div>
        {selection.name && (
          <div className="sel-field">
            <dt>{format('selection.fieldBlock')}</dt>
            <dd title={selection.name}><bdi>{selection.name}</bdi></dd>
          </div>
        )}
      </dl>
    </div>
  )
}
