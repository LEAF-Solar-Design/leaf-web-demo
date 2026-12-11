// planControls: the JS port of the shared control catalog's reference_plan.py (catalogVersion 1).
// Pure, no UI. Every host must return the same ordered plan for the same schema; the parity
// fixture in __fixtures__/ui-parity pins it. Throws on a schema the reference would throw on
// (slider without a positive numeric span, multiselect without items.enum, step divisor 0),
// so the caller can keep its raw JSON fallback.

export const CONTROL_FIELDS = Object.freeze(['param', 'section', 'label', 'widget', 'fallback', 'valueType', 'required',
  'default', 'minimum', 'maximum', 'step', 'precision', 'unit', 'options', 'optionLabels', 'spec', 'help'])
const NUMERIC_BOUNDS = new Set(['number', 'slider', 'length', 'angle'])
const has = (object, key) => Object.hasOwn(object, key)
const isObject = (value) => !!value && typeof value === 'object' && !Array.isArray(value)
// Python's `or`: None, False, 0, "" and empty containers are falsy.
const pyTruthy = (value) => !(value === undefined || value === null || value === false || value === 0 || value === '' ||
  (Array.isArray(value) && value.length === 0) || (isObject(value) && Object.keys(value).length === 0))
const orNull = (value) => value === undefined ? null : value
// Python str() for the option values a schema can carry.
const pyStr = (value) => value === true ? 'True' : value === false ? 'False' : value === null ? 'None' : String(value)

function inferred(p) {
  const t = p.type
  if (t === 'boolean') return 'checkbox'
  if (has(p, 'enum')) return 'dropdown'
  if (t === 'array' && isObject(p.items) && has(p.items, 'enum')) return 'multiselect'
  if (t === 'number' || t === 'integer') return 'number'
  return 'text'
}

function labelOf(name, p) {
  if (typeof p.title === 'string') return p.title
  const s = name.replaceAll('_', ' ').replaceAll('-', ' ')
  return s.slice(0, 1).toUpperCase() + s.slice(1)
}

function stepOf(widget, p) {
  if (widget !== 'number' && widget !== 'slider') return null
  if (has(p, 'x-leaf-step')) return p['x-leaf-step']
  if (has(p, 'x-leaf-step-divisor')) {
    const divisor = p['x-leaf-step-divisor']
    if (typeof divisor !== 'number' || divisor === 0) throw new Error('planControls: x-leaf-step-divisor must be a non-zero number')
    return 1 / divisor
  }
  if (p.type === 'integer') return 1
  if (widget === 'slider') {
    if (typeof p.maximum !== 'number' || typeof p.minimum !== 'number') throw new Error('planControls: slider needs minimum and maximum')
    const span = p.maximum - p.minimum
    if (!(span > 0)) throw new Error('planControls: slider span must be positive')
    return Math.min(1, 10 ** Math.floor(Math.log10(span / 100)))
  }
  return null
}

function planOne(name, p, section, required) {
  if (!isObject(p)) throw new Error(`planControls: property ${name} is not a schema object`)
  const widget = pyTruthy(p['x-leaf-widget']) ? p['x-leaf-widget'] : inferred(p)
  const chain = []
  for (const w of [...(has(p, 'x-leaf-widget-fallback') ? [p['x-leaf-widget-fallback']] : []), inferred(p), 'text']) {
    if (w !== widget && !chain.includes(w)) chain.push(w)
  }
  let lo = null
  let hi = null
  if (NUMERIC_BOUNDS.has(widget)) { lo = orNull(p.minimum); hi = orNull(p.maximum) } else if (widget === 'color') { lo = 0; hi = 256 }
  let options = null
  if (widget === 'dropdown' || widget === 'radio') options = orNull(p.enum)
  else if (widget === 'multiselect') {
    if (!isObject(p.items) || !has(p.items, 'enum')) throw new Error(`planControls: multiselect ${name} needs items.enum`)
    options = p.items.enum
  }
  let labels = null
  if (options !== null) {
    labels = pyTruthy(p['x-leaf-enum-names']) ? p['x-leaf-enum-names'] : Array.from(options, pyStr)
  }
  const unit = widget === 'length' ? (pyTruthy(p['x-leaf-unit']) ? p['x-leaf-unit'] : 'drawing') : widget === 'angle' ? 'deg' : null
  const row = {
    param: name, section, label: labelOf(name, p), widget, fallback: chain,
    valueType: orNull(p.type), required: required.has(name), default: orNull(p.default),
    minimum: lo, maximum: hi, step: stepOf(widget, p), precision: orNull(p['x-leaf-precision']),
    unit, options, optionLabels: labels,
    spec: widget === 'path' ? orNull(p['x-leaf-path']) : null, help: orNull(p.description),
  }
  return Object.fromEntries(CONTROL_FIELDS.map((key) => [key, row[key]]))
}

export function planControls(params) {
  if (!isObject(params)) throw new Error('planControls: params must be an object')
  const props = has(params, 'properties') ? params.properties : {}
  if (!isObject(props)) throw new Error('planControls: properties must be an object')
  const required = new Set(has(params, 'required') ? params.required : [])
  const order = pyTruthy(params['x-leaf-order']) ? params['x-leaf-order'] : Object.keys(props)
  const form = Array.from(order).filter((n) => typeof n === 'string' && has(props, n) &&
    !(isObject(props[n]) && (has(props[n], 'x-leaf-pick') || has(props[n], 'x-leaf-point'))))
  const out = []
  const seen = new Set()
  for (const sec of has(params, 'x-leaf-sections') ? params['x-leaf-sections'] : []) {
    if (!isObject(sec) || !Array.isArray(sec.params) || !has(sec, 'title')) throw new Error('planControls: each x-leaf-sections entry needs params')
    for (const n of sec.params) {
      if (form.includes(n)) { out.push(planOne(n, props[n], sec.title, required)); seen.add(n) }
    }
  }
  for (const n of form) {
    if (!seen.has(n)) out.push(planOne(n, props[n], null, required))
  }
  return out
}

// First of [widget, ...fallback] that the host can draw; null when none can.
export function resolveWidget(row, supported) {
  const can = (w) => (supported instanceof Set ? supported.has(w) : Array.from(supported).includes(w))
  for (const w of [row.widget, ...(row.fallback ?? [])]) if (can(w)) return w
  return null
}
