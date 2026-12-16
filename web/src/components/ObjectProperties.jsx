// Pure CAD-08 selected object properties panel (props in, events out).
//
// Displays the selected object's type, layer, color, linetype, lineweight,
// and read-only key geometry formatted with drawing units. When CAD editing
// is enabled, layer and color expose controls that emit onChangeLayer and
// onChangeColor so the caller can dispatch them through engine history.
//
// Exported as both default and named export so PropertiesDock in the rework
// lane can adopt it directly without changing the component contract.

import { Fragment, useEffect, useState } from 'react'

import './ObjectProperties.css'

const NEW_LAYER_OPTION = '__leaf_new_layer__'

export const DEFAULT_COLOR_OPTIONS = Object.freeze([
  Object.freeze({ value: 'ByLayer', label: 'ByLayer' }),
  Object.freeze({ value: 'ByBlock', label: 'ByBlock' }),
  Object.freeze({ value: 'red', label: 'red (1)' }),
  Object.freeze({ value: 'yellow', label: 'yellow (2)' }),
  Object.freeze({ value: 'green', label: 'green (3)' }),
  Object.freeze({ value: 'cyan', label: 'cyan (4)' }),
  Object.freeze({ value: 'blue', label: 'blue (5)' }),
  Object.freeze({ value: 'magenta', label: 'magenta (6)' }),
  Object.freeze({ value: 'white', label: 'white (7)' }),
])

function normalizeColorOptions(colorOptions, currentValue, currentLabel) {
  const raw = Array.isArray(colorOptions) && colorOptions.length > 0
    ? colorOptions
    : DEFAULT_COLOR_OPTIONS
  const normalized = raw.map((opt) => (
    typeof opt === 'string'
      ? { value: opt, label: opt }
      : { value: String(opt.value), label: String(opt.label ?? opt.value) }
  ))
  if (currentValue && !normalized.some((opt) => opt.value === currentValue)) {
    normalized.push({ value: currentValue, label: currentLabel || currentValue })
  }
  return normalized
}

function normalizeLayerOptions(layers, currentLayer) {
  const seen = new Set()
  const out = []
  const add = (value) => {
    if (typeof value !== 'string') return
    const trimmed = value.trim()
    if (!trimmed || seen.has(trimmed)) return
    seen.add(trimmed)
    out.push(trimmed)
  }
  if (Array.isArray(layers)) {
    for (const layer of layers) add(layer)
  }
  add(currentLayer)
  return out
}

export function ObjectProperties({
  object = null,
  layers = [],
  colorOptions = DEFAULT_COLOR_OPTIONS,
  editable = false,
  canEditLayer = editable,
  canEditColor = editable,
  busy = false,
  showEmpty = false,
  onChangeLayer = null,
  onChangeColor = null,
}) {
  const [addingLayer, setAddingLayer] = useState(false)
  const [layerDraft, setLayerDraft] = useState('')

  const objectKey = object ? `${object.id ?? ''}:${object.handle ?? ''}:${object.layer ?? ''}` : ''
  useEffect(() => {
    setAddingLayer(false)
    setLayerDraft('')
  }, [objectKey])

  if (!object) {
    if (!showEmpty) return null
    return (
      <section className="object-properties" aria-label="Object properties" data-testid="object-properties">
        <p className="object-properties-empty">Select an object to inspect its properties.</p>
      </section>
    )
  }

  if (Number.isFinite(object.multiCount) && object.multiCount > 1) {
    const label = `${object.multiCount} objects selected`
    return (
      <section className="object-properties" aria-label="Object properties" data-testid="object-properties">
        <dl className="object-properties-list">
          <dt>Selection</dt>
          <dd>
            <span className="object-properties-value" title={label}>{label}</span>
          </dd>
        </dl>
      </section>
    )
  }

  const layerEditable = Boolean(canEditLayer && typeof onChangeLayer === 'function')
  const colorEditable = Boolean(canEditColor && typeof onChangeColor === 'function')
  const layerList = normalizeLayerOptions(layers, object.layer)
  const colorValue = object.colorValue || object.color || 'ByLayer'
  const colorLabel = object.color || colorValue
  const resolvedColors = normalizeColorOptions(colorOptions, colorValue, colorLabel)
  const geometryRows = Array.isArray(object.geometry) ? object.geometry : []

  const commitCustomLayer = () => {
    const trimmed = layerDraft.trim()
    setAddingLayer(false)
    setLayerDraft('')
    if (trimmed && trimmed !== object.layer) {
      onChangeLayer?.(trimmed)
    }
  }

  const handleLayerSelect = (event) => {
    const next = event.target.value
    if (next === NEW_LAYER_OPTION) {
      setAddingLayer(true)
      setLayerDraft('')
      return
    }
    if (next && next !== object.layer) {
      onChangeLayer?.(next)
    }
  }

  const handleColorSelect = (event) => {
    const next = event.target.value
    if (next && next !== colorValue) {
      onChangeColor?.(next)
    }
  }

  return (
    <section
      className="object-properties"
      aria-label="Object properties"
      data-testid="object-properties"
    >
      <dl className="object-properties-list">
        <dt>Type</dt>
        <dd>
          <span className="object-properties-value" data-testid="object-prop-type" title={object.type || ''}>
            {object.type || 'Entity'}
          </span>
        </dd>

        <dt>Layer</dt>
        <dd>
          {layerEditable ? (
            addingLayer ? (
              <div className="object-properties-custom-layer">
                <input
                  type="text"
                  className="object-properties-input"
                  aria-label="New layer name"
                  data-testid="object-prop-layer-input"
                  value={layerDraft}
                  disabled={busy}
                  autoFocus
                  onChange={(event) => setLayerDraft(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter') {
                      event.preventDefault()
                      commitCustomLayer()
                    } else if (event.key === 'Escape') {
                      event.preventDefault()
                      setAddingLayer(false)
                      setLayerDraft('')
                    }
                  }}
                />
                <button
                  type="button"
                  className="object-properties-apply"
                  disabled={busy || !layerDraft.trim()}
                  onClick={commitCustomLayer}
                >
                  Set
                </button>
              </div>
            ) : (
              <select
                className="object-properties-select"
                aria-label="Layer"
                data-testid="object-prop-layer"
                value={object.layer || '0'}
                disabled={busy}
                onChange={handleLayerSelect}
              >
                {layerList.map((name) => (
                  <option key={name} value={name}>{name}</option>
                ))}
                <option value={NEW_LAYER_OPTION}>New layer...</option>
              </select>
            )
          ) : (
            <span className="object-properties-value" data-testid="object-prop-layer" title={object.layer || ''}>
              {object.layer || '0'}
            </span>
          )}
        </dd>

        <dt>Color</dt>
        <dd>
          {colorEditable ? (
            <select
              className="object-properties-select"
              aria-label="Color"
              data-testid="object-prop-color"
              value={colorValue}
              disabled={busy}
              onChange={handleColorSelect}
            >
              {resolvedColors.map((opt) => (
                <option key={opt.value} value={opt.value}>{opt.label}</option>
              ))}
            </select>
          ) : (
            <span className="object-properties-value" data-testid="object-prop-color" title={colorLabel}>
              {colorLabel}
            </span>
          )}
        </dd>

        <dt>Linetype</dt>
        <dd>
          <span className="object-properties-value" data-testid="object-prop-linetype" title={object.linetype || 'ByLayer'}>
            {object.linetype || 'ByLayer'}
          </span>
        </dd>

        <dt>Lineweight</dt>
        <dd>
          <span className="object-properties-value" data-testid="object-prop-lineweight" title={object.lineweight || 'ByLayer'}>
            {object.lineweight || 'ByLayer'}
          </span>
        </dd>
      </dl>

      {geometryRows.length > 0 && (
        <>
          <div className="object-properties-group-head">Geometry</div>
          <dl className="object-properties-list" data-testid="object-prop-geometry">
            {geometryRows.map((row) => (
              <Fragment key={row.key}>
                <dt title={row.label}>{row.label}</dt>
                <dd>
                  <span
                    className="object-properties-value"
                    data-testid={`object-prop-geo-${row.key}`}
                    title={row.title || row.value}
                  >
                    {row.value}
                  </span>
                </dd>
              </Fragment>
            ))}
          </dl>
        </>
      )}
    </section>
  )
}

export default ObjectProperties
