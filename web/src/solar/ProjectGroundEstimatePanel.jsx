import { useLayoutEffect, useRef, useState } from 'react'
import { createSolarDrawingBinding, sameSolarDrawingBinding, solarDrawingBindingKey } from './solarDrawingBinding.js'

const current = (predicate) => { try { return predicate?.() === true } catch { return false } }
const DIGEST = /^sha256:[0-9a-f]{64}$/
const GRAPH_SHA256 = /^[0-9a-f]{64}$/
const MAX_DECIMAL = 40
const READ_REFUSALS = new Map([
  ['GRAPH_NOT_EMBEDDED', 'This drawing version has no solar graph. Open a version with a solar graph or start a design in Solar settings.'],
  ['SIP_R6_STALE_CURRENT', 'This is an older drawing version. Open the latest saved version and read project quantities again.'],
])

function decimal(token) {
  if (typeof token !== 'string' || token.length > MAX_DECIMAL || !/^\d+(\.\d+)?$/.test(token)) return null
  const [whole, fraction = ''] = token.split('.')
  const scale = 10n ** BigInt(fraction.length)
  const value = BigInt(whole + fraction)
  return value <= 1000000000000n * scale ? { value, scale } : null
}

const ONE = { value: 1n, scale: 1n }
const TERM_SCALE = 10n ** BigInt(MAX_DECIMAL)

function billingQuantity(quantity, increment) {
  if (increment === undefined) return quantity
  let step = decimal(increment)
  if (!step && typeof increment === 'string' && increment.length <= MAX_DECIMAL && /^\d+\/\d+$/.test(increment)) {
    const [value, scale] = increment.split('/').map(BigInt)
    if (scale > 0n && value <= 1000000000000n * scale) step = { value, scale }
  }
  if (!step?.value) return null
  const numerator = quantity.value * step.scale
  const denominator = quantity.scale * step.value
  return { value: ((numerator + denominator - 1n) / denominator) * step.value, scale: step.scale }
}

function quoteCharge(measured, billing, price, terms) {
  if (terms?.tiers === undefined) return { value: billing.value * price.value, scale: billing.scale * price.scale }
  const { tiers, tier_mode: mode } = terms
  if (!Array.isArray(tiers) || !tiers.length || tiers.length > 128 || !['volume', 'marginal'].includes(mode)) return null
  // Tier thresholds and prices are decimal. Scale both once to sum the bands exactly.
  const quantity = billing.value * TERM_SCALE, scale = billing.scale * TERM_SCALE
  let lower = 0n, charge = 0n
  for (const [index, band] of tiers.entries()) {
    const rate = decimal(band?.rate)
    const open = band?.up_to === null
    const bound = open ? null : decimal(typeof band?.up_to === 'number' ? String(band.up_to) : band?.up_to)
    if (!rate || open !== (index === tiers.length - 1) || (!open && !bound)) return null
    const upper = open ? quantity : bound.value * (TERM_SCALE / bound.scale) * billing.scale
    if (!open && upper <= lower) return null
    const last = open || (mode === 'volume' && terms.tier_quantity_basis === 'measured'
      ? measured.value * bound.scale <= bound.value * measured.scale
      : quantity <= upper)
    const scaledRate = rate.value * (TERM_SCALE / rate.scale)
    if (mode === 'marginal') charge += ((last ? quantity : upper) - lower) * scaledRate
    if (last) return { value: mode === 'volume' ? quantity * scaledRate : charge, scale: scale * TERM_SCALE }
    lower = upper
  }
  return null
}

function calendarDate(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000-')) return null
  const date = new Date(value)
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value
    ? value.split('-').map(Number)
    : null
}

function escalationFactor(policy) {
  if (policy === undefined) return ONE
  if (!policy || Object.keys(policy).length !== 5 || policy.compound !== 'anniversary' ||
      policy.rounding !== 'half_even_final_cent' || !Number.isInteger(policy.annual_basis_points) ||
      policy.annual_basis_points < 0 || policy.annual_basis_points > 10000) return null
  const base = calendarDate(policy.base_date), asOf = calendarDate(policy.as_of)
  if (!base || !asOf || policy.as_of < policy.base_date) return null
  const [year, month, day] = asOf
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0)
  const anniversaryDay = !leap && base[1] === 2 && base[2] === 29 ? 28 : base[2]
  const beforeAnniversary = month * 100 + day < base[1] * 100 + anniversaryDay
  const years = year - base[0] - Number(beforeAnniversary)
  if (years > 100) return null
  return { value: BigInt(10000 + policy.annual_basis_points) ** BigInt(years), scale: 10000n ** BigInt(years) }
}

function halfEvenCents(numerator, denominator) {
  const cents = numerator / denominator, remainder = numerator % denominator
  return cents + (remainder * 2n > denominator || (remainder * 2n === denominator && cents % 2n === 1n) ? 1n : 0n)
}

export function estimateLineCents(line, rate, terms, escalation = ONE) {
  if (line?.status !== 'computed' || line.priceable !== true) return null
  const quantity = decimal(line.quantity), price = decimal(rate)
  if (!quantity || !price) return null
  if (terms && terms.unit !== line.unit) return null
  const basis = terms?.price_basis === undefined ? ONE : decimal(terms.price_basis)
  const minimum = terms?.minimum_amount === undefined ? { value: 0n, scale: 1n } : decimal(terms.minimum_amount)
  if (!basis?.value || !minimum) return null
  const billing = billingQuantity(quantity, terms?.increment)
  if (!billing) return null
  const charge = quoteCharge(quantity, billing, price, terms)
  if (!charge || !escalation) return null
  const numerator = charge.value * basis.scale * escalation.value * 100n
  const denominator = charge.scale * basis.value * escalation.scale
  const rounded = halfEvenCents(numerator, denominator)
  const floor = minimum.value * 100n / minimum.scale
  return rounded < floor ? floor : rounded
}

const SHIFT_LABOR_ID = 'estimate.shift_labor'
const OVERTIME_FIELDS = [
  ['worked_minutes', 'Worked minutes', 1000000],
  ['ordinary_hour_cents', 'Ordinary hourly rate (cents)', 1000000000],
  ['threshold_minutes', 'Overtime threshold (minutes)', 1000000],
  ['extra_premium_percent', 'Extra overtime premium (%)', 1000],
]

function shiftLaborCents(policy, escalation) {
  if (!policy || !escalation || !OVERTIME_FIELDS.every(([key, , max]) =>
    Number.isInteger(policy[key]) && policy[key] >= 0 && policy[key] <= max)) return null
  const { worked_minutes, ordinary_hour_cents, threshold_minutes, extra_premium_percent } = policy
  const overtime = Math.max(0, worked_minutes - threshold_minutes)
  const weightedMinutes = BigInt(worked_minutes) * 100n + BigInt(overtime) * BigInt(extra_premium_percent)
  return halfEvenCents(weightedMinutes * BigInt(ordinary_hour_cents) * escalation.value, 6000n * escalation.scale)
}

const MARKUP_ROWS = [['estimate.overhead', 'Overhead'], ['estimate.profit', 'Profit']]
const amountCents = (amount) => typeof amount === 'string' && /^\d+\.\d{2}$/.test(amount)
  ? BigInt(amount.replace('.', '')) : null

function previewMarkup(policy, subtotal) {
  if (!policy || !['additive', 'sequential'].includes(policy.method) ||
      ![policy.overhead_bps, policy.profit_bps].every((bps) => Number.isInteger(bps) && bps >= 0 && bps <= 10000)) return []
  const overhead = halfEvenCents(subtotal * BigInt(policy.overhead_bps), 10000n)
  const profitBasis = policy.method === 'sequential' ? subtotal + overhead : subtotal
  return [overhead, halfEvenCents(profitBasis * BigInt(policy.profit_bps), 10000n)]
}

const money = (cents) => `$${cents / 100n}.${String(cents % 100n).padStart(2, '0')}`
const DEFAULT_CARD = { schema: 'leaf.solar-estimate-rate-card.v1', label: 'TEST RATES', currency: 'USD' }

const UNPRICED_LABELS = {
  RATE_MISSING: 'Missing rates',
  RATE_WINDOW_GAP: 'Dates without a rate',
  RATE_WINDOW_OVERLAP: 'Overlapping rate windows',
  INVALID_RATE: 'Invalid rates',
  QUANTITY_MISSING: 'Unavailable quantities',
  NONCOMPUTED_LINE: 'Not computed',
  NONPRICEABLE_LINE: 'Nonpriceable',
  UNIT_MISMATCH: 'Rate unit mismatches',
  OTHER: 'Unspecified reason',
}

function activeRateWindow(rows, line, asOf) {
  let index = -1
  let scheduled = false
  for (const [position, row] of rows.entries()) {
    if (row.line_id !== line.line_id || row.unit !== line.unit) continue
    scheduled = true
    if (!asOf || asOf < row.start || asOf >= row.end) continue
    if (index !== -1) return { index: -1, reason: 'RATE_WINDOW_OVERLAP' }
    index = position
  }
  return { index, reason: scheduled && index === -1 ? 'RATE_WINDOW_GAP' : 'RATE_MISSING' }
}

function draftReason(line, rate, terms) {
  if (line.status !== 'computed') return 'NONCOMPUTED_LINE'
  if (line.priceable !== true) return 'NONPRICEABLE_LINE'
  if (!decimal(line.quantity)) return 'QUANTITY_MISSING'
  if (rate && terms.unit !== line.unit) return 'UNIT_MISMATCH'
  return rate ? 'INVALID_RATE' : 'RATE_MISSING'
}

function describe(props) {
  const { tool, solarBinding, authorityKey, projectClient, projectCatalog, isCurrent } = props
  try {
    const binding = createSolarDrawingBinding(solarBinding)
    const snapshot = projectClient.getSnapshot()
    const rows = projectCatalog.families.flatMap((family) => family.capabilities)
    const valid = tool?.name === 'solar-takeoff' && DIGEST.test(tool.catalog_digest) &&
      rows.includes(tool) && !rows.some((row) => row.name === tool.name && row.catalog_digest !== tool.catalog_digest) &&
      current(isCurrent) && current(projectCatalog.isCurrent) &&
      typeof authorityKey === 'string' && !!authorityKey.trim() &&
      ['readSolar', 'subscribe', 'captureCatalogScope'].every((key) => typeof projectClient[key] === 'function') &&
      projectCatalog.client === projectClient && projectCatalog.authorityKey === authorityKey &&
      snapshot.authorityKey === authorityKey && sameSolarDrawingBinding(snapshot.binding, binding) &&
      sameSolarDrawingBinding(projectCatalog.binding, binding)
    return { ...props, binding, key: solarDrawingBindingKey(binding), digest: tool.catalog_digest,
      receiptCurrent: projectCatalog.isCurrent, catalogKey: JSON.stringify(projectCatalog.families), valid }
  } catch { return { ...props, valid: false } }
}

function same(left, right) {
  return !!left && ['key', 'authorityKey', 'projectClient', 'projectCatalog', 'tool', 'digest', 'isCurrent',
    'receiptCurrent', 'catalogKey', 'valid']
    .every((key) => left[key] === right[key])
}

function takeoffSource(summary, binding, graphSha256) {
  const source = summary?.source
  if (!source || source.project_id !== binding.project_id || source.drawing_id !== binding.drawing_id ||
      !Number.isSafeInteger(source.drawing_version) || source.drawing_version < 1 ||
      typeof graphSha256 !== 'string' || !GRAPH_SHA256.test(graphSha256) || source.graph_sha256 !== graphSha256) return null
  return { drawingVersion: source.drawing_version, graphSha256 }
}

function previewFrom(outcome, owner) {
  const result = outcome?.ok === true ? outcome.data?.result : null
  const summary = result?.output?.summary
  if (!result || result.tool !== 'solar-takeoff' || result.tool_manifest_sha256 !== owner.digest ||
      !['organization_id', 'project_id', 'drawing_id', 'input_version_id'].every((key) => result[key] === owner.binding[key]) ||
      summary?.schema !== 'leaf.solar-takeoff.v1' || !Array.isArray(summary.lines) || summary.lines.length > 128) {
    throw new TypeError('Invalid takeoff output')
  }
  const ids = new Set()
  const lines = summary.lines.map((line) => {
    if (!line || typeof line.line_id !== 'string' || line.line_id.length > 96 || ids.has(line.line_id) ||
        typeof line.description !== 'string' || line.description.length > 200 ||
        typeof line.unit !== 'string' || line.unit.length > 40) throw new TypeError('Invalid takeoff line')
    ids.add(line.line_id)
    return { line_id: line.line_id, description: line.description, unit: line.unit,
      quantity: decimal(line.quantity) ? line.quantity : null, status: line.status, priceable: line.priceable }
  })
  return { lines, takeoffSource: takeoffSource(summary, owner.binding, result.graph_sha256) }
}

export default function ProjectGroundEstimatePanel(props) {
  const owner = describe(props)
  const latest = useRef(null), operation = useRef(null), presented = useRef(null), generation = useRef(0)
  const mounted = useRef(false), observe = useRef(null)
  const [state, setState] = useState({ phase: 'idle', generation: 0 })
  const [, refresh] = useState(0)
  const [rates, setRates] = useState({})
  const [datedRates, setDatedRates] = useState(null)
  const [cardFields, setCardFields] = useState(DEFAULT_CARD)
  const [rateVersion, setRateVersion] = useState('TEST-1')
  const [checkpoint, setCheckpoint] = useState(null)
  const [notice, setNotice] = useState('')
  const [working, setWorking] = useState(false)
  const [dirty, setDirty] = useState(false)
  const custody = useRef(null), retry = useRef(null), draftSource = useRef(null), source = useRef(null), savedRead = useRef(null)
  if (!source.current || source.current.bindingKey !== owner.key || source.current.authorityKey !== owner.authorityKey ||
      source.current.client !== owner.projectClient) {
    source.current = { bindingKey: owner.key, authorityKey: owner.authorityKey, client: owner.projectClient }
  }
  const sourceKey = source.current
  const sourceChanged = draftSource.current !== sourceKey
  if (sourceChanged) {
    draftSource.current = sourceKey
    retry.current = null
    custody.current?.abort()
    savedRead.current?.abort()
  }
  const invalidate = () => {
    generation.current += 1
    operation.current?.controller.abort()
    operation.current = null
    presented.current = null
    custody.current?.abort()
  }
  if (!same(latest.current, owner) || (presented.current && !current(presented.current))) invalidate()
  latest.current = owner
  const visible = owner.valid && state.generation === generation.current ? state : { phase: 'idle' }
  observe.current = () => {
    if (!same(latest.current, describe(latest.current)) ||
        (operation.current && !operation.current.check()) || (presented.current && !current(presented.current))) invalidate()
    refresh((value) => value + 1)
  }
  useLayoutEffect(() => {
    mounted.current = true
    let unsubscribe
    try { unsubscribe = props.projectClient?.subscribe(() => observe.current()) } catch { /* unavailable */ }
    return () => { mounted.current = false; invalidate(); custody.current?.abort(); try { unsubscribe?.() } catch { /* observer isolation */ } }
  }, [props.projectClient])

  useLayoutEffect(() => {
    setRates({}); setDatedRates(null); setCardFields(DEFAULT_CARD); setRateVersion('TEST-1'); setCheckpoint(null); setDirty(false); setNotice(''); setWorking(false)
  }, [sourceKey])

  useLayoutEffect(() => {
    if (!owner.valid || typeof owner.projectClient.readEstimate !== 'function') return
    const controller = new AbortController()
    savedRead.current = controller
    const key = sourceKey
    const valid = () => mounted.current && !controller.signal.aborted && draftSource.current === key &&
      current(latest.current.isCurrent) && latest.current.valid
    void owner.projectClient.readEstimate({ signal: controller.signal }).then((outcome) => {
      if (!valid()) return
      if (outcome.ok && outcome.data.result.saved) setCheckpoint({ ...outcome.data.result, key })
      else setNotice(outcome.ok ? 'No saved estimate for this version.' : 'Saved estimate read was refused.')
    }).catch(() => { if (valid()) setNotice('Saved estimate read was refused.') })
    return () => controller.abort()
  }, [sourceKey, owner.valid])

  const saved = checkpoint?.key === sourceKey && owner.valid ? checkpoint : null
  const edit = () => { setDirty(true); setNotice('Unsaved changes.') }
  const act = async (kind) => {
    const admitted = describe(latest.current)
    if (!admitted.valid || working || props.busy || !mounted.current) return
    if (kind === 'reopen' && retry.current) return
    savedRead.current?.abort()
    if (kind === 'reopen') invalidate()
    const key = sourceKey, controller = new AbortController()
    custody.current?.abort(); custody.current = controller
    const valid = () => mounted.current && !controller.signal.aborted && draftSource.current === key &&
      same(latest.current, admitted) && same(admitted, describe(admitted))
    setWorking(true)
    try {
      if (kind === 'checkout') {
        const outcome = await admitted.projectClient.acquireCheckout({ signal: controller.signal })
        if (mounted.current && draftSource.current === key) setNotice(outcome.ok ? 'Drawing checked out. Read quantities to save.' : 'Drawing checkout was refused.')
      } else if (kind === 'reopen') {
        const outcome = await admitted.projectClient.readEstimate({ signal: controller.signal })
        if (!valid()) return
        if (!outcome.ok) throw new Error('Saved estimate read was refused.')
        const result = outcome.data.result
        if (!result.saved) { setCheckpoint(null); setNotice('No saved estimate for this version.'); return }
        const estimate = result.estimate
        const { rates: rows, version, ...fields } = estimate.rate_card
        const dated = Object.hasOwn(fields, 'as_of')
        setRates(dated ? {} : Object.fromEntries(rows.map((row) => [row.line_id, row])))
        setDatedRates(dated ? rows : null)
        setCardFields({ ...DEFAULT_CARD, ...fields })
        setRateVersion(version)
        retry.current = null
        setDirty(false); setCheckpoint({ ...result, key })
        presented.current = () => mounted.current && draftSource.current === key &&
          same(latest.current, admitted) && same(admitted, describe(admitted))
        setState({ phase: 'presented', generation: generation.current, lines: estimate.takeoff.lines,
          takeoffSource: takeoffSource(estimate.takeoff, admitted.binding, estimate.source_binding?.graph_sha256),
          savedDigest: estimate.content_sha256 })
        setNotice('Saved estimate reopened.')
      } else if (kind === 'save') {
        if (!admitted.projectClient.getSnapshot().ownsCheckout) { setNotice('Check out drawing before saving an estimate.'); return }
        if (!visible.lines && !retry.current) return
        if (!retry.current) {
          if (datedSaveBlocked) return
          const rows = datedRates ?? visible.lines.map((line) => rates[line.line_id]).filter((row) => row?.rate)
          const rateCard = { ...cardFields, version: rateVersion, rates: rows.map((row) => ({ ...row })) }
          if (rateCard.cost_escalation) rateCard.cost_escalation = Object.freeze({ ...rateCard.cost_escalation })
          if (rateCard.overtime) rateCard.overtime = Object.freeze({ ...rateCard.overtime })
          if (rateCard.retainage) rateCard.retainage = Object.freeze({ ...rateCard.retainage })
          if (rateCard.overhead_profit) {
            rateCard.overhead_profit = Object.freeze({ ...rateCard.overhead_profit,
              order: Object.freeze([...rateCard.overhead_profit.order]) })
          }
          const requestId = props.newProjectIntentKey ? props.newProjectIntentKey() : globalThis.crypto.randomUUID()
          rateCard.rates.forEach(Object.freeze)
          Object.freeze(rateCard.rates)
          retry.current = Object.freeze({ requestId, rateCard: Object.freeze(rateCard), catalogDigest: admitted.digest })
        }
        const outcome = await admitted.projectClient.saveEstimate({ ...retry.current, signal: controller.signal })
        if (!valid()) return
        if (!outcome.ok) {
          const ambiguous = outcome.status >= 500 || (outcome.status == null &&
            ['SIP_R7_TRANSPORT_FAILED', 'SIP_R7_TIMEOUT', 'SIP_R7_ABORTED', 'SIP_R7_RESPONSE_INVALID'].includes(outcome.reason))
          if (!ambiguous) retry.current = null
          setNotice(ambiguous ? 'Save outcome unknown. Retry Save estimate with the unchanged card.' :
            outcome.reason === 'RATE_WINDOW_OVERLAP' ? 'Two or more rate windows apply at the effective date.' :
              'Estimate save was refused. Your rates are retained.')
          return
        }
        retry.current = null
        const result = outcome.data.result
        setCheckpoint({ ...result, key }); setDirty(false)
        const receipt = `Estimate saved as version ${result.publication.drawing_version.version_id}.`
        setNotice(receipt)
        try {
          const seated = await props.onEstimatePublished?.(result.publication, admitted.binding, valid)
          if (valid()) setNotice(seated === true ? receipt : `${receipt} Reopen that saved version to continue; selection was not changed.`)
        } catch { if (valid()) setNotice(`${receipt} Reopen that saved version to continue; selection was not changed.`) }
      } else if (kind === 'export' && saved && !dirty && !retry.current) {
        const outcome = await admitted.projectClient.exportEstimate({ contentSha256: saved.content_sha256,
          signal: controller.signal, isCurrent: valid })
        if (!valid()) return
        if (!outcome.ok) throw new Error('Saved estimate export was refused.')
        const url = URL.createObjectURL(new Blob([outcome.data.bytes], { type: 'application/json' }))
        try {
          if (!valid()) return
          const anchor = document.createElement('a')
          anchor.href = url; anchor.download = 'estimate.json'; anchor.click()
        } finally { URL.revokeObjectURL(url) }
      }
    } catch {
      if (valid()) setNotice(kind === 'save' && retry.current ?
        'Save outcome unknown. Retry Save estimate with the unchanged card.' : 'Estimate operation was refused. Your rates are retained.')
    }
    finally { if (mounted.current && draftSource.current === key && custody.current === controller) setWorking(false) }
  }

  const read = async () => {
    const admitted = describe(latest.current)
    if (props.busy || working || retry.current || !admitted.valid || !same(admitted, latest.current) || operation.current || !mounted.current) return
    invalidate()
    const token = generation.current, controller = new AbortController()
    const active = { controller, check: null }
    operation.current = active
    let captured
    const scopeCurrent = () => same(latest.current, admitted) && same(admitted, describe(admitted)) && current(captured)
    active.check = () => mounted.current && generation.current === token && operation.current === active &&
      !controller.signal.aborted && scopeCurrent()
    try {
      captured = admitted.projectClient.captureCatalogScope()
      if (!active.check()) return
      if (saved) setDirty(true)
      setState({ phase: 'reading', generation: token })
      const outcome = await admitted.projectClient.readSolar({ tool: 'solar-takeoff',
        params: { drawing_id: admitted.binding.drawing_id }, catalogDigest: admitted.digest,
        current: true, signal: controller.signal })
      if (!active.check()) return
      if (outcome?.ok === false) {
        setState({ phase: 'refused', generation: token, message: READ_REFUSALS.get(outcome.reason) })
        return
      }
      const preview = previewFrom(outcome, admitted)
      if (!active.check()) return
      presented.current = scopeCurrent
      setState({ phase: 'presented', generation: token, ...preview })
    } catch {
      if (active.check()) setState({ phase: 'refused', generation: token })
    } finally {
      if (operation.current === active) operation.current = null
    }
  }
  const reasonCounts = new Map()
  const escalation = escalationFactor(cardFields.cost_escalation)
  const reopened = saved && !dirty && visible.savedDigest === saved.content_sha256
  const windows = datedRates && visible.lines?.map((line) => activeRateWindow(datedRates, line, cardFields.as_of))
  const datedSaveBlocked = datedRates !== null && (!cardFields.as_of ||
    windows?.some((window) => window.reason === 'RATE_WINDOW_OVERLAP') ||
    datedRates.some((row) => !decimal(row.rate)))
  const amounts = visible.lines?.map((line, index) => {
    const window = windows?.[index]
    const terms = window ? datedRates[window.index] : rates[line.line_id]
    const rate = terms?.rate ?? ''
    let cents, reason
    if (reopened) {
      const row = saved.estimate.lines.find((entry) => entry.line_id === line.line_id)
      cents = amountCents(row?.amount)
      reason = row?.pricing_reason === 'QUANTITY_INVALID' ? 'QUANTITY_MISSING' : row?.pricing_reason
    } else {
      cents = estimateLineCents(line, rate, terms, escalation)
      if (cents === null) {
        reason = draftReason(line, rate, terms)
        if (window && (reason === 'RATE_MISSING' || window.reason === 'RATE_WINDOW_OVERLAP')) reason = window.reason
      }
    }
    if (cents === null) {
      const key = Object.hasOwn(UNPRICED_LABELS, reason) ? reason : 'OTHER'
      reasonCounts.set(key, (reasonCounts.get(key) ?? 0) + 1)
    }
    return cents
  }) || []
  const overtime = cardFields.overtime
  const draftLabor = shiftLaborCents(overtime, escalation)
  const labor = reopened && draftLabor !== null
    ? amountCents(saved.estimate.lines.find((row) => row.line_id === SHIFT_LABOR_ID)?.amount)
    : draftLabor
  const directSubtotal = amounts.reduce((total, cents) => total + (cents ?? 0n), labor ?? 0n)
  let markup = []
  if (cardFields.overhead_profit && (labor !== null || amounts.some((cents) => cents !== null))) {
    markup = reopened
      ? MARKUP_ROWS.map(([id]) => amountCents(saved.estimate.lines.find((row) => row.line_id === id)?.amount))
      : previewMarkup(cardFields.overhead_profit, directSubtotal)
  }
  const subtotal = markup.reduce((total, cents) => total + (cents ?? 0n), directSubtotal)
  const payment = saved?.estimate.payment
  const hasPayment = payment && [payment.withheld_cents, payment.payable_cents]
    .every((cents) => Number.isSafeInteger(cents) && cents >= 0)
  return <section aria-label="Ground estimate preview">
    <p>Preview quantities and TEST RATES USD. This is an incomplete estimate preview. Full GroundPhysical flow is unavailable.</p>
    <button type="button" disabled={!owner.valid || props.busy || working || !!retry.current || visible.phase === 'reading'} onClick={read}>Read project quantities</button>
    <button type="button" disabled={!owner.valid || working || props.busy} onClick={() => act('checkout')}>Check out drawing</button>
    <button type="button" disabled={!owner.valid || working || props.busy || (!retry.current && (!visible.lines || datedSaveBlocked || (overtime && draftLabor === null)))} onClick={() => act('save')}>Save estimate</button>
    <button type="button" disabled={!owner.valid || working || props.busy || !!retry.current} onClick={() => act('reopen')}>Reopen saved estimate</button>
    <button type="button" disabled={!saved || dirty || working || props.busy || !!retry.current || !!saved.publication} onClick={() => act('export')}>Export saved estimate</button>
    {!owner.projectClient?.getSnapshot()?.ownsCheckout && <p>Check out drawing before saving. Saved estimates can be reopened and exported without checkout.</p>}
    {saved && <p>Saved content hash: {saved.content_sha256}. Saved subtotal: {saved.estimate.priced_subtotal ?? 'Unpriced'} USD.</p>}
    {hasPayment && <p>Saved retainage withheld: {money(BigInt(payment.withheld_cents))}. Saved payable: {money(BigInt(payment.payable_cents))}.</p>}
    <p role="status">{!owner.valid ? 'The drawing or catalog changed. Reopen this preview.' :
      visible.phase === 'reading' ? 'Reading project quantities…' : visible.phase === 'refused' ?
        (visible.message ?? 'The project quantity read was refused.') :
        !sourceChanged ? notice : ''}</p>
    {visible.phase === 'presented' && <>
      {visible.takeoffSource && <p>
        Source drawing version {visible.takeoffSource.drawingVersion}. Graph SHA-256{' '}
        <code style={{ overflowWrap: 'anywhere' }}>{visible.takeoffSource.graphSha256}</code>
      </p>}
      <label>TEST rate card version<input disabled={working || !!retry.current} maxLength={120} value={rateVersion} onChange={(event) => { edit(); setRateVersion(event.target.value.slice(0, 120)) }} /></label>
      {datedRates !== null && <label>Effective date and time (UTC)
        <input type="datetime-local" step="1" required disabled={working || !!retry.current}
          value={cardFields.as_of?.slice(0, -1) ?? ''} onChange={(event) => {
            const value = event.target.value
            const asOf = value && (value.length === 16 ? value + ':00Z' : value + 'Z')
            edit()
            setCardFields((previous) => ({ ...previous, as_of: asOf }))
          }} />
      </label>}
      {overtime ? <fieldset disabled={working || !!retry.current}>
        <legend>Shift labor</legend>
        {OVERTIME_FIELDS.map(([key, label, max]) => <label key={key}>{label}
          <input type="number" step="1" min="0" max={max} value={overtime[key] ?? ''}
            onChange={(event) => {
              const value = event.target.valueAsNumber
              edit()
              setCardFields((previous) => ({ ...previous, overtime: {
                ...previous.overtime, [key]: Number.isFinite(value) ? value : null,
              } }))
            }} />
        </label>)}
        <button type="button" onClick={() => {
          edit()
          setCardFields(({ overtime: _overtime, ...fields }) => fields)
        }}>Remove shift labor</button>
      </fieldset> : <button type="button" disabled={working || !!retry.current} onClick={() => {
        edit()
        setCardFields((previous) => ({ ...previous, overtime: {
          worked_minutes: 0, ordinary_hour_cents: 0, threshold_minutes: 480, extra_premium_percent: 50,
        } }))
      }}>Add shift labor</button>}
      <table><thead><tr>{['Description', 'Unit', 'Quantity', 'TEST rate USD', 'Amount USD'].map((label) => <th key={label}>{label}</th>)}</tr></thead>
        <tbody>{visible.lines.map((line, index) => {
          const window = windows?.[index]
          const row = window ? datedRates[window.index] : rates[line.line_id]
          return <tr key={line.line_id}>
            <td>{line.description}</td><td>{line.unit}</td><td>{line.quantity ?? 'Unavailable'}</td>
            <td><input disabled={working || !!retry.current || window?.index === -1} aria-label={`TEST rate USD ${line.line_id}`} inputMode="decimal" maxLength={MAX_DECIMAL}
              value={row?.rate ?? ''} onChange={(event) => {
                const value = event.target.value.slice(0, MAX_DECIMAL)
                edit()
                if (window) {
                  setDatedRates((previous) => previous.map((entry, position) =>
                    position === window.index ? { ...entry, rate: value } : entry))
                  return
                }
                setRates((previous) => ({ ...previous, [line.line_id]: {
                  line_id: line.line_id, unit: line.unit, ...previous[line.line_id], rate: value,
                } }))
              }} /></td><td>{amounts[index] === null ? 'Unpriced' : money(amounts[index])}</td>
          </tr>
        })}
        {labor !== null && <tr><td>Shift labor</td><td>min</td><td>{overtime.worked_minutes}</td>
          <td>{money(BigInt(overtime.ordinary_hour_cents))} / hour</td><td>{money(labor)}</td></tr>}
        {markup.map((cents, index) => cents === null ? null : <tr key={MARKUP_ROWS[index][0]}>
          <td colSpan={4}>{MARKUP_ROWS[index][1]}</td><td>{money(cents)}</td>
        </tr>)}</tbody></table>
      <p>Priced subtotal (preview): {money(subtotal)}</p>
      {reasonCounts.size > 0 && <ul aria-label="Unpriced line breakdown">
        {Object.entries(UNPRICED_LABELS).filter(([key]) =>
          key === 'RATE_MISSING' || key === 'INVALID_RATE' || reasonCounts.has(key)
        ).map(([key, label]) => <li key={key}>{label}: {reasonCounts.get(key) ?? 0}</li>)}
      </ul>}
      <p>{amounts.filter((amount) => amount === null).length} unpriced lines. {reopened ?
        'Saved checkpoint; TEST rates only.' : 'TEST rates only; preview is not saved.'}</p>
    </>}
  </section>
}
