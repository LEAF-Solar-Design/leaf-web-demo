import React, { useEffect, useId, useRef, useState } from 'react'
import { buildFormModel, describeDecision, formArgs, LINEWEIGHTS, parseLength } from './branchTools.js'
import { ACI_RGB } from '../components/entityColor.js'

const fieldStyle = { boxSizing: 'border-box', width: '100%', minWidth: 0, minHeight: 44,
  padding: '9px 12px', border: '1px solid var(--leaf-ink-muted)', borderRadius: 'var(--leaf-radius-control)',
  background: 'var(--leaf-surface)', color: 'var(--leaf-ink)', font: 'inherit' }
const rowStyle = { display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }
const suffixStyle = { flex: 'none', color: 'var(--leaf-ink-muted)' }
const helpStyle = { display: 'block', marginTop: 4, color: 'var(--leaf-ink-muted)', fontSize: '0.85em' }
const sectionStyle = { display: 'grid', gap: 14, margin: 0, padding: '12px 14px', minWidth: 0,
  border: '1px solid var(--leaf-ink-muted)', borderRadius: 'var(--leaf-radius-control)' }
const groupStyle = { display: 'flex', flexWrap: 'wrap', gap: '6px 16px' }
const ACI_NAMES = { 1: 'red', 2: 'yellow', 3: 'green', 4: 'cyan', 5: 'blue', 6: 'magenta', 7: 'white' }
const ACI_OPTIONS = Array.from({ length: 257 }, (_, index) => ({ value: index,
  label: index === 0 ? 'ByBlock' : index === 256 ? 'ByLayer' : ACI_NAMES[index] ? `${index} ${ACI_NAMES[index]}` : String(index) }))
const swatchOf = (aci) => Number.isInteger(aci) && aci >= 1 && aci <= 255 ? `#${ACI_RGB[aci].toString(16).padStart(6, '0')}` : 'transparent'
const LINETYPE_SPECIALS = ['ByLayer', 'ByBlock']
const optionLabel = (field, index) => String(field.optionLabels?.[index] ?? field.options[index])
// A select must hold the current value even when the drawing's list does not.
const withCurrent = (names, value) => typeof value === 'string' && value !== '' && !names.includes(value) ? [value, ...names] : names

// Renders one control from its control-plan field; the catalog `web` column fixes each widget's look.
function ControlInput({ field, value, busy, onChange, drawing, hostName, describedBy, uid }) {
  const common = { disabled: busy, title: field.help ?? undefined, 'aria-describedby': describedBy }
  const numberStep = field.step ?? 'any'
  const toNumber = (text) => text === '' ? '' : Number(text)
  switch (field.widget) {
    case 'checkbox':
      return <input type="checkbox" {...common} checked={value === true} onChange={(event) => onChange(event.target.checked)} />
    case 'dropdown':
      return <select style={fieldStyle} {...common} required={field.required}
        value={field.options.findIndex((option) => Object.is(option, value))}
        onChange={(event) => onChange(field.options[Number(event.target.value)])}>
        {field.options.map((option, index) => <option key={index} value={index}>{optionLabel(field, index)}</option>)}
      </select>
    case 'radio':
      return <span role="radiogroup" aria-label={field.label} style={groupStyle} title={common.title} aria-describedby={describedBy}>
        {field.options.map((option, index) => <label key={index} style={rowStyle}>
          <input type="radio" name={`${uid}-${field.name}`} disabled={busy} checked={Object.is(option, value)} onChange={() => onChange(option)} />
          {optionLabel(field, index)}
        </label>)}
      </span>
    case 'multiselect':
      return <span role="group" aria-label={field.label} style={groupStyle} title={common.title} aria-describedby={describedBy}>
        {field.options.map((option, index) => <label key={index} style={rowStyle}>
          <input type="checkbox" disabled={busy} checked={value.includes(option)}
            onChange={(event) => onChange(event.target.checked
              ? field.options.filter((candidate) => candidate === option || value.includes(candidate))
              : value.filter((candidate) => candidate !== option))} />
          {optionLabel(field, index)}
        </label>)}
      </span>
    case 'multiline':
      return <textarea style={fieldStyle} {...common} rows={4} value={value} required={field.required}
        maxLength={field.maxLength ?? undefined} onChange={(event) => onChange(event.target.value)} />
    case 'number':
      return <input type="number" style={fieldStyle} {...common} value={value} required={field.required}
        min={field.minimum ?? undefined} max={field.maximum ?? undefined} step={numberStep} onChange={(event) => onChange(event.target.value)} />
    case 'slider':
      return <span style={rowStyle}>
        <input type="range" {...common} aria-label={field.label} style={{ flex: '1 1 auto', minWidth: 0 }}
          value={value === '' ? field.minimum : value} min={field.minimum} max={field.maximum} step={numberStep}
          onChange={(event) => onChange(toNumber(event.target.value))} />
        <input type="number" style={{ ...fieldStyle, width: '7em', flex: 'none' }} {...common} value={value} required={field.required}
          min={field.minimum} max={field.maximum} step={numberStep} onChange={(event) => onChange(event.target.value)} />
      </span>
    case 'length': {
      const parsed = parseLength(value, field.unit)
      const showConverted = value !== '' && Number.isFinite(parsed) && String(parsed) !== String(value).trim()
      return <span style={{ display: 'block' }}>
        <span style={rowStyle}>
          <input type="text" inputMode="decimal" style={fieldStyle} {...common} value={value} required={field.required}
            placeholder={`12.5 or 5'-6 1/2"`} aria-invalid={value !== '' && !Number.isFinite(parsed)} onChange={(event) => onChange(event.target.value)} />
          <span style={suffixStyle}>{field.unit === 'drawing' ? 'units' : field.unit}</span>
        </span>
        {showConverted && <small style={helpStyle}>= {Number(parsed.toFixed(field.precision ?? 4))} {field.unit === 'drawing' ? 'units' : field.unit}</small>}
      </span>
    }
    case 'angle':
      return <span style={rowStyle}>
        <input type="number" style={fieldStyle} {...common} value={value} required={field.required}
          min={field.minimum ?? undefined} max={field.maximum ?? undefined} step="any" onChange={(event) => onChange(event.target.value)} />
        <span style={suffixStyle} title="degrees">°</span>
      </span>
    case 'color':
      return <span style={rowStyle}>
        <span aria-hidden="true" style={{ flex: 'none', width: 22, height: 22, border: '1px solid var(--leaf-ink-muted)',
          borderRadius: 4, background: swatchOf(value) }} />
        <select style={fieldStyle} {...common} required={field.required} value={value === '' ? '' : String(value)}
          onChange={(event) => onChange(toNumber(event.target.value))}>
          {value === '' && <option value="">(not set)</option>}
          {ACI_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
        </select>
      </span>
    case 'lineweight':
      return <select style={fieldStyle} {...common} required={field.required} value={value === '' ? '' : String(value)}
        onChange={(event) => onChange(toNumber(event.target.value))}>
        {(value === '' || !LINEWEIGHTS.some((option) => option.value === value)) &&
          <option value={value === '' ? '' : String(value)}>{value === '' ? '(not set)' : String(value)}</option>}
        {LINEWEIGHTS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    case 'layer': {
      const layers = Array.isArray(drawing?.layers) ? drawing.layers.filter((name) => typeof name === 'string') : []
      const listId = `${uid}-layers`
      return <>
        <input type="text" style={fieldStyle} {...common} value={value} required={field.required}
          list={layers.length ? listId : undefined} onChange={(event) => onChange(event.target.value)} />
        {layers.length > 0 && <datalist id={listId}>{layers.map((name) => <option key={name} value={name} />)}</datalist>}
      </>
    }
    case 'linetype': {
      const loaded = Array.isArray(drawing?.linetypes) ? drawing.linetypes.filter((name) => typeof name === 'string') : []
      if (!loaded.length) {
        return <input type="text" style={fieldStyle} {...common} value={value} required={field.required} onChange={(event) => onChange(event.target.value)} />
      }
      const names = withCurrent([...LINETYPE_SPECIALS, ...loaded.filter((name) => !LINETYPE_SPECIALS.includes(name))], value)
      return <select style={fieldStyle} {...common} required={field.required} value={value} onChange={(event) => onChange(event.target.value)}>
        {value === '' && <option value="">(not set)</option>}
        {names.map((name) => <option key={name} value={name}>{name}</option>)}
      </select>
    }
    case 'path':
      return <span style={{ display: 'block' }}>
        <span style={rowStyle}>
          <input type="text" style={fieldStyle} {...common} value={value} required={field.required} onChange={(event) => onChange(event.target.value)} />
          <button type="button" disabled>Browse…</button>
        </span>
        <small style={helpStyle}>Files are chosen in {hostName}</small>
      </span>
    case 'json':
      return <textarea style={fieldStyle} {...common} value={value} required={field.required} onChange={(event) => onChange(event.target.value)} />
    default:
      return <input type="text" style={fieldStyle} {...common} value={value} required={field.required}
        maxLength={field.maxLength ?? undefined} onChange={(event) => onChange(event.target.value)} />
  }
}

function ControlField({ field, value, busy, onChange, drawing, hostName, fieldError }) {
  const id = useId()
  const helpId = field.help ? `${id}-help` : undefined
  const marker = field.required && <span aria-hidden="true" style={{ color: 'var(--leaf-danger, #b42318)' }}> *</span>
  const control = <ControlInput field={field} value={value} busy={busy} onChange={onChange} drawing={drawing} hostName={hostName} describedBy={helpId} uid={id} />
  const grouped = ['radio', 'multiselect', 'slider'].includes(field.widget)
  const after = <>
    {field.help && <small id={helpId} style={helpStyle}>{field.help}</small>}
    {fieldError?.field === field.name && <span role="alert">{fieldError.message}</span>}
  </>
  if (field.widget === 'checkbox') {
    return <div><label style={rowStyle}>{control}{field.label}{marker}</label>{after}</div>
  }
  if (grouped) {
    return <div><span style={{ display: 'block', marginBottom: 4 }}>{field.label}{marker}</span>{control}{after}</div>
  }
  return <div><label style={{ display: 'block' }}><span style={{ display: 'block', marginBottom: 4 }}>{field.label}{marker}</span>{control}</label>{after}</div>
}

// Consecutive plan rows with the same section render inside one fieldset; untitled rows render bare.
function sectionsOf(model) {
  const groups = []
  for (const field of model) {
    const title = field.section ?? null
    const last = groups[groups.length - 1]
    if (last && last.title === title) last.fields.push(field)
    else groups.push({ title, fields: [field] })
  }
  return groups
}

function decisionMessage(code, hostName) {
  const message = describeDecision(code)
  return typeof message === 'string' ? message.replaceAll('AutoCAD', hostName) : message
}

function ToolForm({ bridge, tool, busy, onBusy, hostName, onRunAccepted, drawing }) {
  const [model] = useState(() => buildFormModel(tool.params ?? tool.manifest?.params))
  const [values, setValues] = useState(() => Object.fromEntries(model.map((field) => [field.name, field.initial])))
  const [outcome, setOutcome] = useState(null)
  const [fieldError, setFieldError] = useState(null)
  const inFlight = useRef(false)
  const active = useRef(true)
  useEffect(() => { active.current = true; return () => { active.current = false } }, [])
  async function run(event) {
    event.preventDefault()
    if (inFlight.current || busy) return
    setFieldError(null)
    setOutcome(null)
    let args
    try { args = formArgs(model, values) } catch (error) {
      if (error.field) setFieldError(error)
      else setOutcome({ reason: error.message })
      return
    }
    const operation = {}
    inFlight.current = operation
    onBusy(operation)
    try {
      const result = await bridge.runTool({ name: tool.name, version: tool.version, packageDigest: tool.packageDigest, args })
      if (active.current) {
        setOutcome(result.decision === 'accept'
          ? { result: JSON.stringify(result.result, null, 2), truncated: result.resultTruncated }
          : { reason: result.reason })
        if (result.decision === 'accept') onRunAccepted?.(tool)
      }
    } catch (error) {
      if (active.current) setOutcome({ reason: error.message })
    } finally {
      inFlight.current = false
      onBusy((current) => current === operation ? false : current)
    }
  }
  function update(field, value) { setValues((previous) => ({ ...previous, [field.name]: value })) }
  return <article>
    <h3>{tool.name} <small>{tool.version}</small></h3>
    <p>{decisionMessage(tool.decision, hostName)}</p>
    <form onSubmit={run} style={{ display: 'grid', gap: 14 }}>
      {sectionsOf(model).map((group, groupIndex) => {
        const fields = group.fields.map((field) => <ControlField key={field.name} field={field} value={values[field.name]} busy={busy}
          onChange={(value) => update(field, value)} drawing={drawing} hostName={hostName} fieldError={fieldError} />)
        return group.title === null ? <React.Fragment key={`bare:${groupIndex}`}>{fields}</React.Fragment>
          : <fieldset key={`section:${groupIndex}`} style={sectionStyle}><legend>{group.title}</legend>{fields}</fieldset>
      })}
      <button type="submit" disabled={busy || !tool.runnable || tool.decision !== 'accept'}>Run {tool.name}</button>
    </form>
    {outcome && <div role="status">{outcome.reason ? decisionMessage(outcome.reason, hostName) : <>
      <pre style={{ maxHeight: 320, overflow: 'auto' }}>{outcome.result}</pre>{outcome.truncated && <p>The result was truncated by the host.</p>}
    </>}</div>}
  </article>
}

// `drawing` ({ layers, linetypes }: name arrays from the current drawing) is optional; without it the
// layer and linetype controls take free text.
export default function BranchToolsPanel({ bridge, working, setWorking, hostName = 'AutoCAD', onRunAccepted, drawing = null }) {
  const [tools, setTools] = useState([])
  const [error, setError] = useState(null)
  const [localWorking, setLocalWorking] = useState(false)
  const busy = working ?? localWorking
  const setBusy = setWorking ?? setLocalWorking
  const [loadRequested, setLoadRequested] = useState(true)
  const [attempt, setAttempt] = useState(0)
  const active = useRef(false)
  const listing = useRef(false)
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [bridge])
  useEffect(() => {
    if (busy || !loadRequested || listing.current) return
    const operation = {}
    listing.current = operation
    setLoadRequested(false)
    setBusy(operation)
    setError(null)
    setTools([])
    Promise.resolve().then(() => bridge.listTools()).then((result) => {
      if (active.current) setTools(result.tools)
    }).catch((failure) => { if (active.current) setError(failure.message) })
      .finally(() => {
        listing.current = false
        setBusy((current) => current === operation ? false : current)
      })
  }, [bridge, busy, loadRequested, setBusy])
  const heading = hostName === 'AutoCAD' ? 'Branch tools' : `${hostName} tools`
  return <section aria-label={heading}>
    <h2>{heading}</h2>
    <button type="button" disabled={busy || loadRequested} onClick={() => { setAttempt((value) => value + 1); setLoadRequested(true) }}>Refresh tools</button>
    {error && <p role="status">{decisionMessage(error, hostName)}</p>}
    {busy && <p role="status">Waiting for {hostName}…</p>}
    {!busy && !error && tools.length === 0 && <p>No tools are installed.</p>}
    {tools.map((tool) => <ToolForm key={`${attempt}:${tool.name}:${tool.version}:${tool.packageDigest}`} bridge={bridge} tool={tool} busy={busy} onBusy={setBusy} hostName={hostName} onRunAccepted={onRunAccepted} drawing={drawing} />)}
  </section>
}
