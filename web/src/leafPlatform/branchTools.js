import catalog from './ui-widget-catalog.json'
import { planControls, resolveWidget } from './controlPlan.js'

export const MAX_TOOL_ARGS_BYTES = 64 * 1024
const plain = (value) => !!value && typeof value === 'object' &&
  [Object.prototype, null].includes(Object.getPrototypeOf(value))
const exact = (value, keys) => plain(value) && Reflect.ownKeys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key))
const semver = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$/
export const TOOL_DECISIONS = {
  accept: 'Ready to run.',
  malformed: 'The tool package is malformed.',
  unknown_key: 'The package signing key is unknown.',
  signature_invalid: 'The package signature is invalid.',
  identity_mismatch: 'The package identity does not match this tool.',
  revoked: 'This tool has been revoked.',
  stale_revocation_list: 'The host needs an updated revocation list.',
  unreviewed: 'This tool has not been reviewed.',
  unentitled: 'Your account does not have access to this tool.',
  host_api_too_low: 'This tool requires a newer host API.',
  capability_violation: 'The tool requested a capability it is not allowed to use.',
  timeout: 'The tool exceeded its time limit.',
  compile_failed: 'The tool could not be compiled.',
  script_error: 'The tool encountered a script error.',
  revocation_invalid: 'The revocation information is invalid.',
  invalid_command: 'The tool request is invalid.',
  tool_not_installed: 'This tool is not installed.',
  digest_mismatch: 'The installed package does not match this tool.',
  version_not_current: 'This tool version is no longer current. Refresh the tool list.',
  confirmation_declined: 'Confirmation was declined in AutoCAD.',
  pick_cancelled: 'Cancelled in AutoCAD: no object was picked. Nothing changed.',
  run_tool_unavailable: 'This host cannot run tools.',
  args_too_large: 'Arguments exceed the 64 KiB limit.',
  invalid_response: 'The host returned an invalid tool response.',
}
const hostRefusals = new Set(['invalid_command', 'tool_not_installed', 'digest_mismatch',
  'version_not_current', 'confirmation_declined', 'pick_cancelled', 'run_tool_unavailable',
  'malformed', 'unknown_key', 'signature_invalid', 'identity_mismatch', 'revoked',
  'stale_revocation_list', 'unreviewed', 'unentitled', 'host_api_too_low',
  'capability_violation', 'timeout', 'compile_failed', 'script_error', 'revocation_invalid'])
export function describeDecision(code) {
  return TOOL_DECISIONS[code] ?? `Tool refused: ${String(code).replaceAll('_', ' ')}.`
}
export function serializeArgs(args) {
  let json
  try {
    if (!plain(args)) throw new Error()
    json = JSON.stringify(args)
    if (!json || !plain(JSON.parse(json))) throw new Error()
  } catch { throw new Error('invalid_command') }
  if (new TextEncoder().encode(json).byteLength > MAX_TOOL_ARGS_BYTES) throw new Error('args_too_large')
  return json
}
export function validateToolPayload(payload) {
  if (!exact(payload, ['name', 'version', 'packageDigest', 'args']) ||
      typeof payload.name !== 'string' || payload.name !== payload.name.trim() || !/^[a-z][a-z0-9]*(-[a-z0-9]+)*$/.test(payload.name) ||
      typeof payload.version !== 'string' || payload.version !== payload.version.trim() || !semver.test(payload.version) ||
      typeof payload.packageDigest !== 'string' || payload.packageDigest.length !== 64 || !/^[a-f0-9]{64}$/.test(payload.packageDigest)) throw new Error('invalid_command')
  serializeArgs(payload.args)
}
export function isToolIdentity(value) {
  try { validateToolPayload({ name: value.name, version: value.version, packageDigest: value.packageDigest, args: {} }); return true } catch { return false }
}
export function isToolResponse(action, value) {
  if (action === 'list_tools') return exact(value, ['tools']) && Array.isArray(value.tools) && value.tools.every((tool) =>
    plain(tool) && Object.keys(tool).every((key) => ['name', 'version', 'packageDigest', 'source', 'decision', 'runnable', 'params', 'manifest'].includes(key)) &&
    isToolIdentity(tool) && ['downloaded', 'builtin', 'local'].includes(tool.source) &&
    (tool.decision === 'accept' || hostRefusals.has(tool.decision)) && typeof tool.runnable === 'boolean' &&
    (tool.decision === 'accept' || !tool.runnable))
  if (!exact(value, ['decision', 'reason', 'result', 'resultTruncated', 'generation', 'durationMs']) ||
      !['accept', 'refused'].includes(value.decision) || typeof value.resultTruncated !== 'boolean' ||
      !Number.isSafeInteger(value.generation) || value.generation < 0 ||
      !Number.isFinite(value.durationMs) || value.durationMs < 0) return false
  try {
    return (value.decision === 'accept' ? value.reason === null && plain(value.result)
      : hostRefusals.has(value.reason) && value.result === null) &&
      new TextEncoder().encode(JSON.stringify(value.result)).byteLength <= 256 * 1024
  } catch { return false }
}
// Every widget in the shared control catalog has a web rendering in BranchToolsPanel.
export const WEB_WIDGETS = Object.freeze(new Set(Object.keys(catalog.widgets)))
export const LINEWEIGHTS = Object.freeze(catalog.widgets.lineweight.values.map((value) => Object.freeze({
  value, label: catalog.widgets.lineweight.names[String(value)] ?? `${(value / 100).toFixed(2)} mm` })))
const LENGTH_PER_INCH = { drawing: 1, in: 1, ft: 1 / 12, mm: 25.4, cm: 2.54, m: 0.0254 }
// Parses a length typed as a decimal in the stored unit (12.5) or as feet-inches (5'-6 1/2", 5', 6 1/2",
// 5'6). Feet-inches convert to the stored unit; "drawing" units take inches, as AutoCAD's architectural
// input does. Returns NaN for anything else; never throws.
export function parseLength(text, unit = 'drawing') {
  const s = String(text ?? '').trim()
  if (s === '') return NaN
  if (/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(s)) return Number(s)
  const m = s.match(/^([-+])?\s*(?:(\d+(?:\.\d*)?|\.\d+)\s*'\s*-?\s*)?(?:(\d+(?:\.\d*)?|\.\d+)?\s*(?:(\d+)\s*\/\s*(\d+))?\s*"?)$/)
  if (!m || (m[2] === undefined && m[3] === undefined && m[4] === undefined)) return NaN
  if (m[2] === undefined && !s.endsWith('"')) return NaN // bare "6 1/2" is ambiguous; inches need the mark
  if (m[4] !== undefined && Number(m[5]) === 0) return NaN
  const inches = Number(m[2] ?? 0) * 12 + Number(m[3] ?? 0) + (m[4] === undefined ? 0 : Number(m[4]) / Number(m[5]))
  const factor = LENGTH_PER_INCH[unit] ?? 1
  const value = (m[1] === '-' ? -1 : 1) * inches * factor
  return Number.isFinite(value) ? value : NaN
}
const warnedWidgets = new Set()
// The widget's catalog types must hold the param's value; dropdown and radio carry their enum's own values.
const fits = (widget, field) => WEB_WIDGETS.has(widget) && (
  ['dropdown', 'radio'].includes(widget) ? Array.isArray(field.options) && field.options.length > 0
    : catalog.widgets[widget].types.includes(field.valueType) &&
      (widget !== 'multiselect' || (Array.isArray(field.options) && field.options.length > 0)))
function widgetFor(row) {
  const chosen = resolveWidget(row, WEB_WIDGETS)
  const widget = [row.widget, ...row.fallback].find((candidate) => fits(candidate, row)) ?? null
  if ((chosen !== row.widget || widget !== row.widget) && !warnedWidgets.has(`${row.param}:${row.widget}`)) {
    warnedWidgets.add(`${row.param}:${row.widget}`)
    console.warn(`Leaf tool form: ${row.param} asks for widget ${JSON.stringify(row.widget)}; drawing ${widget ?? 'raw JSON'} instead.`)
  }
  return widget
}
function fieldFromRow(row, schema) {
  const widget = widgetFor(row)
  const type = widget === null ? 'json'
    : widget === 'checkbox' ? 'boolean'
      : ['dropdown', 'radio'].includes(widget) ? 'enum'
        : widget === 'multiselect' ? 'array'
          : widget === 'length' ? 'length'
            : row.valueType
  const base = { ...row, name: row.param, widget: widget ?? 'json', type, maxLength: Number.isSafeInteger(schema.maxLength) ? schema.maxLength : null }
  const fallbackDefault = row.default ?? null
  let initial
  if (type === 'json') initial = Object.hasOwn(schema, 'default') ? JSON.stringify(schema.default) : ''
  else if (type === 'enum') initial = row.options.some((option) => Object.is(option, row.default)) ? row.default : row.options[0]
  else if (type === 'boolean') initial = typeof row.default === 'boolean' ? row.default : false
  else if (type === 'array') initial = Array.isArray(row.default) ? row.options.filter((option) => row.default.includes(option)) : []
  else if (type === 'length') initial = typeof row.default === 'number' ? String(row.default) : ''
  else if (widget === 'slider') initial = fallbackDefault ?? row.minimum ?? ''
  else initial = fallbackDefault ?? ''
  return { ...base, initial }
}
export function buildFormModel(params) {
  const wholeArgs = [{ name: '$args', label: 'Arguments JSON', type: 'json', widget: 'json', initial: '{}', wholeArgs: true }]
  if (!plain(params) || params.type !== 'object' || !plain(params.properties) ||
      Object.keys(params).some((key) => !['type', 'properties', 'required', 'additionalProperties', 'title', 'description', '$schema',
        'x-leaf-order', 'x-leaf-sections'].includes(key))) return wholeArgs
  let plan
  try { plan = planControls(params) } catch { return wholeArgs }
  // R2-11: AutoCAD asks the user to pick an x-leaf-pick (or click an x-leaf-point) input in the drawing,
  // so the form never shows one; planControls already skips both.
  return plan.filter((row) => !(plain(params.properties[row.param]) && Object.hasOwn(params.properties[row.param], 'x-leaf-pick')))
    .map((row) => fieldFromRow(row, plain(params.properties[row.param]) ? params.properties[row.param] : {}))
}
export function formArgs(model, values) {
  function parseJson(value, field) {
    try { return JSON.parse(value) } catch {
      const error = new Error(`Invalid JSON in ${field.label}`)
      error.field = field.name
      throw error
    }
  }
  if (model.length === 1 && model[0].wholeArgs === true) {
    const args = parseJson(values.$args, model[0])
    serializeArgs(args)
    return args
  }
  const args = Object.create(null)
  for (const field of model) {
    const value = values[field.name]
    if (value === '' && !field.required) continue
    if (field.type === 'array') {
      if (!Array.isArray(value)) throw new Error('invalid_command')
      if (value.length === 0 && !field.required) continue
      args[field.name] = value
    } else if (field.type === 'length') {
      const length = parseLength(value, field.unit)
      if (!Number.isFinite(length) || (typeof field.minimum === 'number' && length < field.minimum) ||
          (typeof field.maximum === 'number' && length > field.maximum)) {
        const error = new Error(`Enter a length for ${field.label}, like 12.5 or 5'-6 1/2"` +
          (typeof field.minimum === 'number' ? `, at least ${field.minimum}` : '') +
          (typeof field.maximum === 'number' ? `, at most ${field.maximum}` : '') + '.')
        error.field = field.name
        throw error
      }
      args[field.name] = length
    } else if (field.type === 'integer' || field.type === 'number') {
      const number = Number(value)
      if ((typeof value === 'string' && value.trim() === '') || !Number.isFinite(number) || (field.type === 'integer' && !Number.isSafeInteger(number))) throw new Error('invalid_command')
      args[field.name] = number
    } else args[field.name] = field.type === 'json' ? parseJson(value, field) : value
  }
  serializeArgs(args)
  return args
}
