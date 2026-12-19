import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import { planControls, resolveWidget } from '../leafPlatform/controlPlan.js'
import { LINEWEIGHTS, parseLength, WEB_WIDGETS } from '../leafPlatform/branchTools.js'
import catalog from '../leafPlatform/ui-widget-catalog.json'
import { ACI_RGB } from './entityColor.js'
import './schemaFormParity.css'

const NUMERIC_WIDGETS = new Set(['number', 'slider', 'length', 'angle'])
const LINETYPE_SPECIALS = ['ByLayer', 'ByBlock']
const ACI_NAMES = { 1: 'red', 2: 'yellow', 3: 'green', 4: 'cyan', 5: 'blue', 6: 'magenta', 7: 'white' }
const ACI_OPTIONS = Array.from({ length: 257 }, (_, index) => ({
  value: index,
  label: index === 0 ? 'ByBlock' : index === 256 ? 'ByLayer' : ACI_NAMES[index] ? `${index} ${ACI_NAMES[index]}` : String(index),
}))

const rowStyle = { display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }
const unitWrapStyle = { position: 'relative', display: 'flex', alignItems: 'center', minWidth: 0 }
const fullInputStyle = { width: '100%', minWidth: 0, boxSizing: 'border-box' }
const rangeInputStyle = { flex: '1 1 auto', minWidth: 0, padding: 0, border: 0, background: 'transparent', boxShadow: 'none' }
const sliderNumberStyle = { width: '5.5em', flex: 'none' }
const checkInputStyle = { width: 'auto', height: 'auto', minHeight: 0, padding: 0, margin: 0, flex: 'none' }
const checkLabelStyle = { display: 'inline-flex', alignItems: 'center', gap: 6, minWidth: 0 }
const groupStyle = { display: 'flex', flexWrap: 'wrap', gap: '6px 14px' }
const textareaStyle = { height: 'auto', minHeight: 72, padding: '7px 9px', resize: 'vertical' }
const sectionStyle = {
  display: 'grid', gap: 8, margin: 0, padding: '10px 12px', minWidth: 0,
  border: '1px solid var(--border, var(--leaf-ink-muted))', borderRadius: 'var(--leaf-radius-control, 6px)',
}
const swatchStyle = (aci) => ({
  flex: 'none', width: 22, height: 22, border: '1px solid var(--border, var(--leaf-ink-muted))', borderRadius: 4,
  background: Number.isInteger(aci) && aci >= 1 && aci <= 255 ? `#${ACI_RGB[aci].toString(16).padStart(6, '0')}` : 'transparent',
})
const withCurrent = (names, value) => typeof value === 'string' && value !== '' && !names.includes(value) ? [value, ...names] : names

export function schemaTypes(param) {
  return Array.isArray(param?.type) ? param.type : [param?.type]
}

export function valueMatchesSchemaType(value, param) {
  const types = schemaTypes(param)
  return (value === null && types.includes('null'))
    || (Array.isArray(value) && types.includes('array'))
    || (value !== null && !Array.isArray(value) && typeof value === 'object' && types.includes('object'))
    || (typeof value === 'boolean' && types.includes('boolean'))
    || (typeof value === 'string' && types.includes('string'))
    || (typeof value === 'number' && Number.isFinite(value) && types.includes('number'))
    || (typeof value === 'number' && Number.isInteger(value) && types.includes('integer'))
}

function numericRange(property, integer) {
  const lowers = [], uppers = []
  if (typeof property.minimum === 'number') lowers.push([property.minimum, property.exclusiveMinimum === true])
  if (typeof property.maximum === 'number') uppers.push([property.maximum, property.exclusiveMaximum === true])
  if (typeof property.exclusiveMinimum === 'number') lowers.push([property.exclusiveMinimum, true])
  if (typeof property.exclusiveMaximum === 'number') uppers.push([property.exclusiveMaximum, true])
  if (integer) {
    lowers.forEach((bound) => { bound[0] = bound[1] ? Math.floor(bound[0]) + 1 : Math.ceil(bound[0]); bound[1] = false })
    uppers.forEach((bound) => { bound[0] = bound[1] ? Math.ceil(bound[0]) - 1 : Math.floor(bound[0]); bound[1] = false })
  }
  lowers.sort((a, b) => b[0] - a[0] || Number(b[1]) - Number(a[1]))
  uppers.sort((a, b) => a[0] - b[0] || Number(b[1]) - Number(a[1]))
  const [min, lowerStrict] = lowers[0] || []
  const [max, upperStrict] = uppers[0] || []
  const parts = []
  if (lowerStrict && upperStrict) parts.push(`Must be greater than ${min} and less than ${max}.`)
  else {
    if (min !== undefined) parts.push(lowerStrict ? `Must be greater than ${min}.` : `Minimum: ${min}.`)
    if (max !== undefined) parts.push(upperStrict ? `Must be less than ${max}.` : `Maximum: ${max}.`)
  }
  return { min, max, text: parts.join(' '), invalid: (value) => typeof value === 'number'
    && ((integer && !Number.isInteger(value)) || !Number.isFinite(value)
      || (min !== undefined && (lowerStrict ? value <= min : value < min))
      || (max !== undefined && (upperStrict ? value >= max : value > max))) }
}

function enumValuesEqual(left, right, depth = 0) {
  if (depth > 64) return false
  if ((typeof left === 'number' && !Number.isFinite(left))
    || (typeof right === 'number' && !Number.isFinite(right))) return false
  if (left === null || right === null || typeof left !== 'object' || typeof right !== 'object') {
    return left === right
  }
  if (Array.isArray(left) || Array.isArray(right)) {
    if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) return false
    for (let index = 0; index < left.length; index += 1) {
      if (!enumValuesEqual(left[index], right[index], depth + 1)) return false
    }
    return true
  }
  const keys = Object.keys(left)
  return keys.length === Object.keys(right).length && keys.every((key) =>
    Object.prototype.hasOwnProperty.call(right, key) && enumValuesEqual(left[key], right[key], depth + 1))
}

function planSchema(schema) {
  if (!schema || typeof schema !== 'object' || Array.isArray(schema)) return []
  const props = schema.properties
  if (!props || typeof props !== 'object' || Array.isArray(props)) return []
  try {
    return planControls(schema)
  } catch {
    const cleanProps = {}
    for (const [key, prop] of Object.entries(props)) {
      if (prop && typeof prop === 'object' && !Array.isArray(prop)) {
        const { 'x-leaf-widget': _w, 'x-leaf-widget-fallback': _f, 'x-leaf-step-divisor': _d, ...rest } = prop
        cleanProps[key] = rest
      }
    }
    return planControls({ properties: cleanProps, required: Array.isArray(schema.required) ? schema.required : [] })
  }
}

function widgetFits(widget, row) {
  if (!WEB_WIDGETS.has(widget)) return false
  if (widget === 'dropdown' || widget === 'radio') return Array.isArray(row.options) && row.options.length > 0
  if (widget === 'multiselect') return Array.isArray(row.options) && row.options.length > 0 && schemaTypes({ type: row.valueType }).includes('array')
  if (row.valueType === null) return widget === 'text' || widget === 'multiline'
  const types = schemaTypes({ type: row.valueType })
  if (types.includes('object') || types.includes('array')) return false
  return types.some((type) => catalog.widgets[widget].types.includes(type))
}

function resolveFieldWidget(row) {
  const supported = new Set([...WEB_WIDGETS].filter((widget) => widgetFits(widget, row)))
  const chosen = resolveWidget(row, supported)
  if (chosen) return chosen
  if (Array.isArray(row.valueType)) {
    const types = row.valueType
    if (!types.includes('object') && !types.includes('array')) {
      if (types.includes('number') || types.includes('integer')) return 'number'
      if (types.includes('boolean')) return 'checkbox'
      if (types.includes('string')) return 'text'
    }
  }
  return 'json'
}

// Consecutive plan rows with the same section render inside one fieldset; untitled rows render bare.
function sectionsOf(rows) {
  const groups = []
  for (const row of rows) {
    const title = row.section ?? null
    const last = groups[groups.length - 1]
    if (last && last.title === title) last.rows.push(row)
    else groups.push({ title, rows: [row] })
  }
  return groups
}

function optionLabel(row, property, index) {
  const option = row.options[index]
  if (!property?.['x-leaf-enum-names'] && option !== null && typeof option === 'object') return JSON.stringify(option)
  return String(row.optionLabels?.[index] ?? option)
}

function ControlField({ row, property, value, present, onChange, onValidityChange, drawing, hostName }) {
  const id = `sf-${row.param}`
  const input = useRef(null)
  const widget = resolveFieldWidget(row)
  const label = row.label
  const required = row.required
  const types = schemaTypes(property)
  const integerOnly = types.includes('integer') && !types.includes('number')
  const isNumeric = NUMERIC_WIDGETS.has(widget)
  const range = isNumeric ? numericRange(property, integerOnly) : null
  const step = row.step ?? (integerOnly ? 1 : 'any')
  const maxLength = Number.isSafeInteger(property?.maxLength) ? property.maxLength : undefined
  const serialized = widget === 'json'
    ? (present ? JSON.stringify(value) : '')
    : widget === 'length'
      ? (present && typeof value === 'number' && Number.isFinite(value) ? String(value) : '')
      : ''
  const [draft, setDraft] = useState(serialized)
  const [draftError, setDraftError] = useState('')
  const draftRef = useRef(draft)
  draftRef.current = draft
  useEffect(() => {
    if (widget === 'length' && present && typeof value === 'number' && Number.isFinite(value)
        && Object.is(parseLength(draftRef.current, row.unit ?? 'drawing'), value)) return
    setDraft(serialized)
    setDraftError('')
  }, [serialized, widget, row.unit, present, value])

  const declared = types.some((type) => typeof type === 'string')
  const stale = present && (
    (widget === 'dropdown' || widget === 'radio')
      ? !row.options.some((option) => enumValuesEqual(option, value))
      : widget === 'multiselect'
        ? (!Array.isArray(value) || value.some((item) => !row.options.some((option) => enumValuesEqual(option, item))))
        : widget === 'color'
          ? (!Number.isInteger(value) || value < 0 || value > 256)
          : widget === 'lineweight'
            ? (!Number.isInteger(value) || !LINEWEIGHTS.some((option) => option.value === value))
            : declared && !valueMatchesSchemaType(value, property)
  )
  const staleError = stale ? `${label} has a value this tool no longer accepts. Choose or enter a new one.` : ''
  const missing = required && (!present || value === undefined || (typeof value === 'string' && !value.trim()))
  const error = draftError
    || (missing ? `${label} is required.`
      : isNumeric && range.invalid(value) ? `${label} is outside its allowed range.`
        : staleError)

  useEffect(() => {
    input.current?.setCustomValidity(error)
    onValidityChange(row.param, !error)
    return () => onValidityChange(row.param, null)
  }, [row.param, error, onValidityChange])

  const unit = widget === 'length'
    ? (row.unit === 'drawing' ? 'units' : row.unit)
    : widget === 'angle' ? '°' : (property?.['x-leaf-unit'] ?? null)
  const hasUnit = unit !== null && unit !== undefined
  const describedBy = [
    row.help && `${id}-help`,
    isNumeric && range.text && `${id}-range`,
    isNumeric && present && value === null && `${id}-null`,
    error && `${id}-error`,
  ].filter(Boolean).join(' ')
  const attributes = {
    id, ref: input, title: row.help ?? undefined, 'aria-label': label,
    'aria-required': required ? 'true' : undefined, 'aria-invalid': !!error,
    'aria-describedby': describedBy || undefined,
  }

  function changeNumber(text) {
    if (text === '') onChange(undefined, true)
    else onChange(Number(text), false)
  }

  function changeJson(next) {
    setDraft(next)
    if (next.trim() === '') { setDraftError(''); onChange(undefined, true); return }
    let parsed
    try { parsed = JSON.parse(next) } catch { setDraftError(`${label} must contain valid JSON.`); return }
    if (!valueMatchesSchemaType(parsed, property)) {
      const allowed = types.map((type) => type === 'null' ? 'null' : `a JSON ${type}`).join(' or ')
      setDraftError(`${label} must contain ${allowed}.`)
      return
    }
    setDraftError('')
    onChange(parsed, false)
  }

  function changeLength(next) {
    setDraft(next)
    if (next.trim() === '') { setDraftError(''); onChange(undefined, true); return }
    const parsed = parseLength(next, row.unit ?? 'drawing')
    if (!Number.isFinite(parsed)) {
      setDraftError(`Enter a length for ${label}, like 12.5 or 5'-6 1/2".`)
      return
    }
    setDraftError('')
    onChange(parsed, false)
  }

  function renderUnitSuffix() {
    return hasUnit ? <span className="sf-unit" aria-hidden="true" title={widget === 'angle' ? 'degrees' : undefined}>{unit}</span> : null
  }

  function renderControl() {
    switch (widget) {
      case 'checkbox':
        return <label htmlFor={id} style={checkLabelStyle}>
          <input {...attributes} type="checkbox" style={checkInputStyle} checked={value === true}
            onChange={(event) => onChange(event.target.checked, false)} />
          <span>{label}{required && <span aria-hidden="true"> *</span>}</span>
        </label>
      case 'dropdown': {
        const selectedIndex = present ? row.options.findIndex((option) => enumValuesEqual(option, value)) : -1
        return <select {...attributes} value={selectedIndex >= 0 ? String(selectedIndex) : ''}
          onChange={(event) => onChange(row.options[Number(event.target.value)], event.target.value === '')}>
          <option value="">Choose a value</option>
          {row.options.map((option, index) => <option key={index} value={String(index)}>{optionLabel(row, property, index)}</option>)}
        </select>
      }
      case 'radio':
        return <span id={id} role="radiogroup" aria-label={label} title={row.help ?? undefined}
          aria-required={required ? 'true' : undefined} aria-invalid={!!error}
          aria-describedby={describedBy || undefined} style={groupStyle}>
          {row.options.map((option, index) => <label key={index} style={checkLabelStyle}>
            <input type="radio" name={id} style={checkInputStyle}
              checked={present && enumValuesEqual(option, value)}
              onChange={() => onChange(option, false)} />
            <span>{optionLabel(row, property, index)}</span>
          </label>)}
        </span>
      case 'multiselect': {
        const selected = Array.isArray(value) ? value : []
        return <span id={id} role="group" aria-label={label} title={row.help ?? undefined}
          aria-required={required ? 'true' : undefined} aria-invalid={!!error}
          aria-describedby={describedBy || undefined} style={groupStyle}>
          {row.options.map((option, index) => <label key={index} style={checkLabelStyle}>
            <input type="checkbox" style={checkInputStyle}
              checked={selected.some((item) => enumValuesEqual(item, option))}
              onChange={(event) => onChange(event.target.checked
                ? row.options.filter((candidate) => enumValuesEqual(candidate, option)
                  || selected.some((item) => enumValuesEqual(item, candidate)))
                : selected.filter((item) => !enumValuesEqual(item, option)), false)} />
            <span>{optionLabel(row, property, index)}</span>
          </label>)}
        </span>
      }
      case 'multiline':
        return <textarea {...attributes} rows={4} maxLength={maxLength} style={textareaStyle}
          value={value ?? ''} onChange={(event) => onChange(event.target.value, event.target.value === '')} />
      case 'slider':
        return <span style={rowStyle}>
          <input {...attributes} type="range" style={rangeInputStyle}
            min={row.minimum} max={row.maximum} step={step}
            value={typeof value === 'number' && Number.isFinite(value) ? value : row.minimum}
            onChange={(event) => changeNumber(event.target.value)} />
          <input type="number" aria-label={`${label} value`} aria-invalid={!!error}
            aria-describedby={describedBy || undefined} style={sliderNumberStyle}
            min={row.minimum} max={row.maximum} step={step}
            value={value ?? ''} onChange={(event) => changeNumber(event.target.value)} />
        </span>
      case 'length': {
        const parsed = parseLength(draft, row.unit ?? 'drawing')
        const showConverted = draft.trim() !== '' && Number.isFinite(parsed) && String(parsed) !== draft.trim()
        return <>
          <span style={unitWrapStyle}>
            <input {...attributes} type="text" inputMode="decimal" style={fullInputStyle}
              placeholder={`12.5 or 5'-6 1/2"`} value={draft}
              onChange={(event) => changeLength(event.target.value)} />
            {renderUnitSuffix()}
          </span>
          {showConverted && <span>= {Number(parsed.toFixed(row.precision ?? 4))} {unit}</span>}
        </>
      }
      case 'angle':
        return <span style={unitWrapStyle}>
          <input {...attributes} type="number" style={fullInputStyle}
            min={range.min} max={range.max} step="any"
            value={value ?? ''} onChange={(event) => changeNumber(event.target.value)} />
          {renderUnitSuffix()}
        </span>
      case 'number':
        return hasUnit ? <span style={unitWrapStyle}>
          <input {...attributes} type="number" style={fullInputStyle}
            min={range.min} max={range.max} step={step}
            value={value ?? ''} onChange={(event) => changeNumber(event.target.value)} />
          {renderUnitSuffix()}
        </span> : <input {...attributes} type="number"
          min={range.min} max={range.max} step={step}
          value={value ?? ''} onChange={(event) => changeNumber(event.target.value)} />
      case 'color': {
        const validAci = present && Number.isInteger(value) && value >= 0 && value <= 256
        return <span style={rowStyle}>
          <span aria-hidden="true" style={swatchStyle(validAci ? value : null)} />
          <select {...attributes} style={fullInputStyle} value={validAci ? String(value) : ''}
            onChange={(event) => changeNumber(event.target.value)}>
            {!validAci && <option value="">(not set)</option>}
            {ACI_OPTIONS.map((option) => <option key={option.value} value={String(option.value)}>{option.label}</option>)}
          </select>
        </span>
      }
      case 'lineweight': {
        const validLw = present && Number.isInteger(value) && LINEWEIGHTS.some((option) => option.value === value)
        return <select {...attributes} value={validLw ? String(value) : ''}
          onChange={(event) => changeNumber(event.target.value)}>
          {!validLw && <option value="">(not set)</option>}
          {LINEWEIGHTS.map((option) => <option key={option.value} value={String(option.value)}>{option.label}</option>)}
        </select>
      }
      case 'layer': {
        const layers = Array.isArray(drawing?.layers) ? drawing.layers.filter((name) => typeof name === 'string') : []
        const listId = `${id}-layers`
        return <>
          <input {...attributes} type="text" list={layers.length ? listId : undefined}
            value={value ?? ''} onChange={(event) => onChange(event.target.value, event.target.value === '')} />
          {layers.length > 0 && <datalist id={listId}>{layers.map((name) => <option key={name} value={name} />)}</datalist>}
        </>
      }
      case 'linetype': {
        const loaded = Array.isArray(drawing?.linetypes) ? drawing.linetypes.filter((name) => typeof name === 'string') : []
        if (!loaded.length) {
          return <input {...attributes} type="text" value={value ?? ''}
            onChange={(event) => onChange(event.target.value, event.target.value === '')} />
        }
        const names = withCurrent([...LINETYPE_SPECIALS, ...loaded.filter((name) => !LINETYPE_SPECIALS.includes(name))], value)
        return <select {...attributes} value={present && typeof value === 'string' ? value : ''}
          onChange={(event) => onChange(event.target.value, event.target.value === '')}>
          {(!present || value === '') && <option value="">(not set)</option>}
          {names.map((name) => <option key={name} value={name}>{name}</option>)}
        </select>
      }
      case 'path':
        return <>
          <span style={rowStyle}>
            <input {...attributes} type="text" style={fullInputStyle} value={value ?? ''}
              onChange={(event) => onChange(event.target.value, event.target.value === '')} />
            <button type="button" className="chip-act" disabled>Browse…</button>
          </span>
          <span>Files are chosen in {hostName}</span>
        </>
      case 'json':
        return <textarea {...attributes} rows={2} style={textareaStyle}
          value={draft} onChange={(event) => changeJson(event.target.value)} />
      default:
        return hasUnit ? <span style={unitWrapStyle}>
          <input {...attributes} type="text" style={fullInputStyle} maxLength={maxLength}
            value={value ?? ''} onChange={(event) => onChange(event.target.value, event.target.value === '')} />
          {renderUnitSuffix()}
        </span> : <input {...attributes} type="text" maxLength={maxLength}
          value={value ?? ''} onChange={(event) => onChange(event.target.value, event.target.value === '')} />
    }
  }

  const grouped = widget === 'radio' || widget === 'multiselect'
  return <div className={`param${hasUnit ? ' has-unit' : ''}`} data-dp-field data-param={row.param} data-widget={widget}>
    {widget !== 'checkbox' && (grouped
      ? <span>{label}{required && <span aria-hidden="true"> *</span>}</span>
      : <label htmlFor={id}>{label}{required && <span aria-hidden="true"> *</span>}</label>)}
    {renderControl()}
    {row.help && <span id={`${id}-help`}>{row.help}</span>}
    {isNumeric && range.text && <span id={`${id}-range`}>{range.text}</span>}
    {isNumeric && present && value === null && <span id={`${id}-null`}>Current value: null.</span>}
    {error && <span id={`${id}-error`} role="alert">{error}</span>}
  </div>
}

// Renders a JSON-Schema params object from the shared control plan (controlPlan.js).
export default function SchemaForm({ schema, values = {}, onChange, onValidityChange, drawing = null, hostName = 'AutoCAD' }) {
  const props = schema?.properties || {}
  const rows = planSchema(schema)
  const validity = useRef({})
  const callback = useRef(onValidityChange)
  callback.current = onValidityChange
  const report = useCallback((key, valid) => {
    if (valid === null) delete validity.current[key]
    else validity.current[key] = valid
    callback.current?.(Object.values(validity.current).every(Boolean))
  }, [])
  useEffect(() => { callback.current?.(Object.values(validity.current).every(Boolean)) }, [])
  if (rows.length === 0) return <p className="params-none">No parameters.</p>
  return <div className="params">{sectionsOf(rows).map((group, groupIndex) => {
    const fields = group.rows.map((row) => <ControlField
      key={`${row.param}:${JSON.stringify(props[row.param])}`}
      row={row}
      property={props[row.param] || {}}
      value={values[row.param]}
      present={Object.prototype.hasOwnProperty.call(values, row.param)}
      onValidityChange={report}
      drawing={drawing}
      hostName={hostName}
      onChange={(next, remove = false) => {
        const nextValues = { ...values }
        if (remove) delete nextValues[row.param]
        else nextValues[row.param] = next
        onChange(nextValues, { changedKey: row.param })
      }} />)
    return group.title === null
      ? <Fragment key={`bare:${groupIndex}`}>{fields}</Fragment>
      : <fieldset key={`section:${groupIndex}`} style={sectionStyle}><legend>{group.title}</legend>{fields}</fieldset>
  })}</div>
}

export function defaultsOf(schema) {
  const out = {}
  const required = new Set(Array.isArray(schema?.required) ? schema.required : [])
  for (const [key, prop] of Object.entries(schema?.properties || {})) {
    if (!prop || typeof prop !== 'object' || Array.isArray(prop)) continue
    if (Object.hasOwn(prop, 'x-leaf-pick') || Object.hasOwn(prop, 'x-leaf-point')) continue
    if (prop.default !== undefined && valueMatchesSchemaType(prop.default, prop)) out[key] = prop.default
    else if (required.has(key) && prop.type === 'boolean' && !Array.isArray(prop.enum)) out[key] = false
  }
  return out
}

// Sentence-case a description: leading capital, rest untouched (calm rule).
export function sentence(s) {
  if (!s || typeof s !== 'string') return s
  return s.charAt(0).toUpperCase() + s.slice(1)
}
