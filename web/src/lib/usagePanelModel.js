// Pure formatting, normalization, merging, and aggregation for BIL-03 and BIL-06.
// Read-only: derives display values from payloads the platform already returns.
// Absent values stay null rather than becoming fabricated zeros.

import { finiteOrNull, modelDisplayName } from '../usage.js'

export const MAX_TURN_ROWS = 100
export const DEFAULT_PAGE_SIZE = 20
export const USAGE_COST_API_MAX_LIMIT = 50

const TOKEN_FMT = new Intl.NumberFormat('en-US', {
  maximumFractionDigits: 0,
})

const CREDIT_FMT = new Intl.NumberFormat('en-US', {
  maximumFractionDigits: 2,
})

const USD_COMPACT_FMT = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 3,
})

const USD_STANDARD_FMT = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

function nonNegativeNumber(value) {
  const n = finiteOrNull(value)
  return n !== null && n >= 0 ? n : null
}

/**
 * Extract total tokens from either a live `turn_usage` payload or a
 * `/api/usage/cost` `recent_turns` entry. Returns null when absent.
 */
export function extractTurnTokens(usage) {
  if (!usage || typeof usage !== 'object') return null
  const metered = nonNegativeNumber(usage.cost_tokens)
  if (metered !== null) return metered

  if (usage.tokens && typeof usage.tokens === 'object') {
    const keys = ['input', 'output', 'cache_write', 'cache_read']
    const values = keys.map((key) => nonNegativeNumber(usage.tokens[key])).filter((v) => v !== null)
    if (values.length > 0) return values.reduce((sum, v) => sum + v, 0)
  }

  const parts = [
    nonNegativeNumber(usage.input_tokens ?? usage.tokens_in),
    nonNegativeNumber(usage.output_tokens ?? usage.tokens_out),
    nonNegativeNumber(usage.cache_creation_tokens ?? usage.cache_creation_input_tokens),
    nonNegativeNumber(usage.cache_read_tokens ?? usage.cache_read_input_tokens),
  ].filter((v) => v !== null)

  return parts.length > 0 ? parts.reduce((sum, v) => sum + v, 0) : null
}

/**
 * Extract credit units if the platform returns them on a turn payload.
 */
export function extractTurnCredits(usage) {
  if (!usage || typeof usage !== 'object') return null
  return (
    nonNegativeNumber(usage.credit_units)
    ?? nonNegativeNumber(usage.credits_used)
    ?? nonNegativeNumber(usage.credits)
  )
}

/**
 * Extract per-turn USD amount from either `list_price.cost_usd` (server
 * enriched turn_usage), `cost_usd` (/api/usage/cost recent_turns), or the
 * SDK/ledger estimate fields (`total_cost_usd`, `sdk_total_cost_usd`, `usd_est`).
 */
export function extractTurnUsd(usage) {
  if (!usage || typeof usage !== 'object') return null
  if (usage.unmetered === true) return null
  const listPrice = usage.list_price
  if (listPrice && typeof listPrice === 'object') {
    if (listPrice.unmetered === true) return null
    const priceUsd = nonNegativeNumber(listPrice.cost_usd)
    if (priceUsd !== null) return priceUsd
  }
  const directUsd = nonNegativeNumber(usage.cost_usd)
  if (directUsd !== null) return directUsd
  return (
    nonNegativeNumber(usage.total_cost_usd)
    ?? nonNegativeNumber(usage.sdk_total_cost_usd)
    ?? nonNegativeNumber(usage.usd_est)
  )
}

export function extractTurnModel(usage) {
  if (!usage || typeof usage !== 'object') return null
  if (Array.isArray(usage.models)) {
    const first = usage.models.find((m) => typeof m === 'string' && m.trim())
    if (first) return first.trim()
  }
  if (typeof usage.model === 'string' && usage.model.trim()) return usage.model.trim()
  return null
}

export function formatTokenCount(tokens) {
  const n = nonNegativeNumber(tokens)
  if (n === null) return null
  const rounded = Math.round(n)
  return `${TOKEN_FMT.format(rounded)} ${rounded === 1 ? 'token' : 'tokens'}`
}

export function formatCreditCount(credits) {
  const n = nonNegativeNumber(credits)
  if (n === null) return null
  return `${CREDIT_FMT.format(n)} ${n === 1 ? 'credit' : 'credits'}`
}

export function formatUsdIntl(usd, { compact = true } = {}) {
  const n = nonNegativeNumber(usd)
  if (n === null) return null
  const floor = compact ? 0.001 : 0.01
  if (n > 0 && n < floor) return compact ? '<$0.001' : '<$0.01'
  return compact ? USD_COMPACT_FMT.format(n) : USD_STANDARD_FMT.format(n)
}

export function formatIntCount(value) {
  const n = nonNegativeNumber(value)
  if (n === null) return null
  return TOKEN_FMT.format(Math.round(n))
}

/**
 * Quiet per-turn summary line under a finished assistant reply, e.g.
 * "1,240 tokens, $0.004" (or credit units if returned by the platform).
 */
export function formatTurnUsageLine(usage, { omitUsd = false } = {}) {
  if (!usage || typeof usage !== 'object') return ''
  const parts = []
  const tokensText = formatTokenCount(extractTurnTokens(usage))
  if (tokensText) parts.push(tokensText)

  const creditsText = formatCreditCount(extractTurnCredits(usage))
  if (creditsText) parts.push(creditsText)

  if (!omitUsd) {
    const usdText = formatUsdIntl(extractTurnUsd(usage), { compact: true })
    if (usdText) parts.push(usdText)
  }

  return parts.join(', ')
}

export function turnUsageTooltip(usage) {
  if (!usage || typeof usage !== 'object') return undefined
  const detail = []
  const input = nonNegativeNumber(usage.tokens?.input ?? usage.input_tokens ?? usage.tokens_in)
  const output = nonNegativeNumber(usage.tokens?.output ?? usage.output_tokens ?? usage.tokens_out)
  const cacheRead = nonNegativeNumber(usage.tokens?.cache_read ?? usage.cache_read_tokens ?? usage.cache_read_input_tokens)
  const cacheWrite = nonNegativeNumber(usage.tokens?.cache_write ?? usage.cache_creation_tokens ?? usage.cache_creation_input_tokens)
  if (input !== null) detail.push(`Input: ${TOKEN_FMT.format(Math.round(input))}`)
  if (output !== null) detail.push(`Output: ${TOKEN_FMT.format(Math.round(output))}`)
  if (cacheRead !== null && cacheRead > 0) detail.push(`Cache read: ${TOKEN_FMT.format(Math.round(cacheRead))}`)
  if (cacheWrite !== null && cacheWrite > 0) detail.push(`Cache write: ${TOKEN_FMT.format(Math.round(cacheWrite))}`)
  const source = usage.list_price?.cost_source ?? usage.cost_source
  if (source === 'provider') detail.push('Cost reported by provider')
  else if (extractTurnUsd(usage) !== null) detail.push('Estimated cost, not a bill')
  return detail.length ? detail.join(' | ') : 'Turn usage'
}

export function normalizeTurnRow(raw, { source = 'session', activeSessionId = null } = {}) {
  if (!raw || typeof raw !== 'object') return null
  const usage = raw.usage && typeof raw.usage === 'object' ? raw.usage : raw
  const sessionId = typeof raw.sessionId === 'string' && raw.sessionId.trim()
    ? raw.sessionId.trim()
    : (typeof raw.session_id === 'string' && raw.session_id.trim() ? raw.session_id.trim() : null)
  const activeId = typeof activeSessionId === 'string' && activeSessionId.trim()
    ? activeSessionId.trim()
    : null
  const turnId = typeof raw.turnId === 'string' ? raw.turnId
    : typeof raw.turn_id === 'string' ? raw.turn_id
      : typeof raw.id === 'string' ? raw.id : null
  const ts = typeof raw.ts === 'string' && raw.ts ? raw.ts
    : typeof raw.completedAt === 'string' && raw.completedAt ? raw.completedAt
      : typeof raw.timestamp === 'string' && raw.timestamp ? raw.timestamp : null
  const model = extractTurnModel(usage) || extractTurnModel(raw)
  const modelLabel = modelDisplayName(model) || model || 'Unknown model'
  const tokens = extractTurnTokens(usage)
  const credits = extractTurnCredits(usage)
  const usd = extractTurnUsd(usage)
  const costSource = usage.list_price?.cost_source ?? usage.cost_source ?? raw.cost_source ?? null
  const unmetered = usage.unmetered === true || usage.list_price?.unmetered === true
  const finished = raw.finished !== false
  const isCurrentSession = Boolean(activeId && sessionId && sessionId === activeId)
  const order = Number.isFinite(raw.order) ? raw.order : 0
  const key = sessionId && turnId ? `${sessionId}:${turnId}`
    : turnId ? `turn:${turnId}`
      : `${source}:${ts || 'no-ts'}:${order}`

  return {
    key,
    sessionId,
    turnId,
    ts,
    model,
    modelLabel,
    provider: typeof usage.provider === 'string' ? usage.provider : (typeof raw.provider === 'string' ? raw.provider : null),
    tokens,
    credits,
    usd,
    costSource,
    unmetered,
    finished,
    isCurrentSession,
    source,
    order,
  }
}

function parseTsMs(ts) {
  if (!ts) return null
  const parsed = Date.parse(ts)
  return Number.isFinite(parsed) ? parsed : null
}

function mergeTwoTurnRows(existing, incoming) {
  return {
    ...existing,
    sessionId: existing.sessionId || incoming.sessionId,
    turnId: existing.turnId || incoming.turnId,
    ts: existing.ts || incoming.ts,
    model: existing.model || incoming.model,
    modelLabel: existing.model ? existing.modelLabel : incoming.modelLabel,
    provider: existing.provider || incoming.provider,
    tokens: existing.tokens ?? incoming.tokens,
    credits: existing.credits ?? incoming.credits,
    usd: existing.usd ?? incoming.usd,
    costSource: existing.costSource || incoming.costSource,
    unmetered: existing.unmetered && incoming.unmetered,
    finished: existing.finished || incoming.finished,
    isCurrentSession: existing.isCurrentSession || incoming.isCurrentSession,
    order: Math.max(existing.order, incoming.order),
  }
}

/**
 * Merge live session turns and server recent_turns, deduplicate by session+turn
 * identity, sort newest first, and enforce the hard row cap (default 100).
 */
export function mergeAndBoundTurns({
  sessionTurns = [],
  recentTurns = [],
  activeSessionId = null,
  maxRows = MAX_TURN_ROWS,
} = {}) {
  const byKey = new Map()
  const byTurnId = new Map()

  const insert = (row) => {
    if (!row || !row.finished) return
    if (row.tokens === null && row.credits === null && row.usd === null && !row.unmetered) return
    let targetKey = row.key
    if (byKey.has(targetKey)) {
      byKey.set(targetKey, mergeTwoTurnRows(byKey.get(targetKey), row))
      return
    }
    if (row.turnId && byTurnId.has(row.turnId)) {
      const priorKey = byTurnId.get(row.turnId)
      const prior = byKey.get(priorKey)
      if (!prior.sessionId || !row.sessionId || prior.sessionId === row.sessionId) {
        const merged = mergeTwoTurnRows(prior, row)
        byKey.delete(priorKey)
        const nextKey = merged.sessionId && merged.turnId ? `${merged.sessionId}:${merged.turnId}` : priorKey
        merged.key = nextKey
        byKey.set(nextKey, merged)
        byTurnId.set(row.turnId, nextKey)
        return
      }
    }
    byKey.set(targetKey, row)
    if (row.turnId && !byTurnId.has(row.turnId)) byTurnId.set(row.turnId, targetKey)
  }

  for (let i = 0; i < sessionTurns.length; i += 1) {
    const normalized = normalizeTurnRow(
      { ...sessionTurns[i], order: sessionTurns[i]?.order ?? (i + 1) },
      { source: 'session', activeSessionId },
    )
    insert(normalized)
  }

  for (let i = 0; i < recentTurns.length; i += 1) {
    const normalized = normalizeTurnRow(
      { ...recentTurns[i], order: recentTurns[i]?.order ?? -(i + 1) },
      { source: 'server', activeSessionId },
    )
    insert(normalized)
  }

  const all = [...byKey.values()].sort((a, b) => {
    const aMs = parseTsMs(a.ts)
    const bMs = parseTsMs(b.ts)
    if (aMs !== null && bMs !== null && aMs !== bMs) return bMs - aMs
    if (aMs !== null && bMs === null) return -1
    if (aMs === null && bMs !== null) return 1
    return b.order - a.order
  })

  const boundedLimit = Math.max(1, Math.min(Number(maxRows) || MAX_TURN_ROWS, MAX_TURN_ROWS))
  const rows = all.slice(0, boundedLimit)
  return {
    rows,
    allRows: all,
    totalAvailable: all.length,
    capped: all.length > boundedLimit,
  }
}

/**
 * Aggregate totals for the active session from finished turns.
 * Only rows whose sessionId is known to equal activeSessionId are counted;
 * rows with unknown sessionId never count toward the session total.
 * Returns available: false when the session total cannot be computed exactly.
 */
export function summarizeSessionTotals(turns = [], { activeSessionId = null } = {}) {
  const activeId = typeof activeSessionId === 'string' && activeSessionId.trim()
    ? activeSessionId.trim()
    : null

  if (!activeId) {
    return {
      available: false,
      turnCount: 0,
      tokens: null,
      credits: null,
      usd: null,
      partialTokens: false,
      partialCredits: false,
      partialUsd: false,
    }
  }

  let turnCount = 0
  let unknownSessionCount = 0
  let tokenSum = 0
  let tokenKnownCount = 0
  let creditSum = 0
  let creditKnownCount = 0
  let usdSum = 0
  let usdKnownCount = 0

  for (const raw of turns) {
    const row = raw && typeof raw === 'object' && 'isCurrentSession' in raw
      ? raw
      : normalizeTurnRow(raw, { source: 'session', activeSessionId: activeId })
    if (!row || !row.finished) continue
    const rowSessionId = typeof row.sessionId === 'string' && row.sessionId.trim()
      ? row.sessionId.trim()
      : null
    if (!rowSessionId) {
      unknownSessionCount += 1
      continue
    }
    if (rowSessionId !== activeId) continue

    turnCount += 1
    if (row.tokens !== null) {
      tokenSum += row.tokens
      tokenKnownCount += 1
    }
    if (row.credits !== null) {
      creditSum += row.credits
      creditKnownCount += 1
    }
    if (row.usd !== null) {
      usdSum += row.usd
      usdKnownCount += 1
    }
  }

  const partialTokens = turnCount > 0 && tokenKnownCount < turnCount
  const partialCredits = turnCount > 0 && creditKnownCount > 0 && creditKnownCount < turnCount
  const partialUsd = turnCount > 0 && usdKnownCount < turnCount

  const tokens = turnCount > 0 && tokenKnownCount === turnCount ? tokenSum : null
  const credits = turnCount > 0 && creditKnownCount === turnCount ? creditSum : null
  const usd = turnCount > 0 && usdKnownCount === turnCount ? usdSum : null

  const available = turnCount > 0
    ? (tokens !== null || credits !== null || usd !== null)
    : unknownSessionCount === 0

  return {
    available,
    turnCount,
    tokens,
    credits,
    usd,
    partialTokens,
    partialCredits,
    partialUsd,
  }
}

/**
 * Aggregate month totals from existing platform reads:
 * 1) GET /api/usage/cost (costSummary.month), when available and coverage !== 'unknown'
 * 2) GET /api/cost (costData.own_use.llm), as read-only fallback.
 */
export function summarizeMonthTotals({ costSummary = null, costData = null } = {}) {
  const month = costSummary?.month
  if (month && typeof month === 'object' && month.coverage && month.coverage !== 'unknown') {
    const tokens = extractTurnTokens({ tokens: month.tokens })
    const rawUsd = month.coverage === 'complete' ? month.total_usd : month.observed_usd
    const usd = nonNegativeNumber(rawUsd)
    const turnCount = nonNegativeNumber(month.turns)
    return {
      turnCount,
      tokens,
      usd,
      coverage: month.coverage,
      source: 'usage_cost',
      impliedShareUsd: costData?.your_total_implied_cost_usd ?? null,
    }
  }

  const llm = costData?.own_use?.llm
  if (llm && typeof llm === 'object') {
    const tokens = extractTurnTokens({ tokens: llm.tokens })
    const usd = nonNegativeNumber(llm.usd_est)
    const turnCount = nonNegativeNumber(llm.turns)
    return {
      turnCount,
      tokens,
      usd,
      coverage: llm.coverage || 'unknown',
      source: 'cost_transparency',
      impliedShareUsd: costData?.your_total_implied_cost_usd ?? null,
    }
  }

  return {
    turnCount: null,
    tokens: null,
    usd: null,
    coverage: 'unknown',
    source: null,
    impliedShareUsd: costData?.your_total_implied_cost_usd ?? null,
  }
}

// Decimal-string helpers preserved from CostTransparencyPanel so server
// decimal strings never lose precision through binary floating point.
export function decimal(value) {
  if (typeof value !== 'string' || !/^\d+(\.\d+)?$/.test(value)) return null
  const [whole, fraction = ''] = value.split('.')
  return { n: BigInt(whole + fraction), scale: fraction.length }
}

export function fixed(value, places, shift = 0) {
  const d = decimal(value)
  if (!d) return 'Unavailable'
  const power = places + shift - d.scale
  const divisor = power < 0 ? 10n ** BigInt(-power) : 1n
  const n = power < 0 ? (d.n + divisor / 2n) / divisor : d.n * 10n ** BigInt(power)
  const digits = n.toString().padStart(places + 1, '0')
  return places ? `${digits.slice(0, -places)}.${digits.slice(-places)}` : digits
}

export function moneyDecimal(value) {
  const d = decimal(value)
  if (!d) return 'Unavailable'
  if (d.n > 0n && d.n * 1000n < 10n ** BigInt(d.scale)) return '<$0.001'
  return `$${fixed(value, 3).replace(/(\.\d{2})0$/, '$1')}`
}

export function shareDecimal(value) {
  const d = decimal(value)
  if (!d) return 'Unavailable'
  if (d.n > 0n && d.n * 20000n < 10n ** BigInt(d.scale)) return '<0.01%'
  return `${fixed(value, 2, 2)}%`
}

export function quantityText(value) {
  if (typeof value === 'number' && Number.isFinite(value)) return TOKEN_FMT.format(value)
  if (decimal(value)) return String(value)
  return 'Unavailable'
}

export function shiftMonth(period, delta) {
  const [year, month] = period.split('-').map(Number)
  const date = new Date(Date.UTC(year, month - 1 + delta, 1))
  return date.toISOString().slice(0, 7)
}

export function publicationDate(value) {
  if (!value) return 'Unavailable'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return 'Unavailable'
  return date.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}

export function formatTurnTimestamp(value) {
  if (!value) return 'This session'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return 'Time unknown'
  return date.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}
