// turn_usage readings for the status strip, parsed to DATA (same split as
// markdown.js / composer.js so `node --test` can import them).
//
// Field names are the EXACT wire contract (harness/src/ports/index.ts,
// ConverseTurnUsage): `models?: string[]` and `total_cost_usd?: number`.
// `context_used_tokens` / `context_window_tokens` are NOT on the contract yet
// — the strip therefore reads them defensively and shows "unknown" until the
// backend ships them, which is the honest rendering, not a placeholder zero.

/**
 * Absent-or-number. The whole point of this helper: `Number(null)`,
 * `Number('')` and `Number([])` are all 0, so a naive `Number.isFinite(Number(x))`
 * turns a MISSING value into a confident `0%` / `~$0.000`. Only real, finite
 * numerics (or numeric strings) survive; everything else is absent.
 */
export function finiteOrNull(value) {
  if (value === null || value === undefined) return null
  if (typeof value === 'boolean') return null
  if (typeof value === 'string' && value.trim() === '') return null
  if (Array.isArray(value)) return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

/** Percent of the context window used, or null when either side is unknown. */
export function contextPct(usage) {
  const used = finiteOrNull(usage?.context_used_tokens)
  const window = finiteOrNull(usage?.context_window_tokens)
  if (used === null || window === null || window <= 0) return null
  return Math.max(0, Math.min(100, Math.round((used / window) * 100)))
}

/**
 * The model label. The contract carries `models` (an ARRAY — a turn can touch
 * more than one), so join them; a bare `model` string is tolerated for
 * forward/backward compatibility but never invented.
 */
export function usageModel(usage) {
  const models = usage?.models
  if (Array.isArray(models)) {
    const named = models.filter((m) => typeof m === 'string' && m.trim())
    if (named.length) return named.join(' · ')
    return null
  }
  if (typeof usage?.model === 'string' && usage.model.trim()) return usage.model
  return null
}

/** Session cost in USD, or null when the contract field is absent. */
export function usageCost(usage) {
  return finiteOrNull(usage?.total_cost_usd)
}

/** Metered tokens first, with any API-rate dollar value labelled as an estimate. */
export function usageCostLabel(tokens, usd) {
  const tokenCount = finiteOrNull(tokens)
  const cost = finiteOrNull(usd)
  const parts = []
  if (tokenCount !== null && tokenCount >= 0) parts.push(`${tokenCount.toLocaleString()} tokens`)
  if (cost !== null && cost >= 0) {
    const usdText = cost > 0 && cost < 0.01 ? cost.toFixed(4) : cost.toFixed(3)
    parts.push(`~$${usdText} est`)
  }
  return parts.length ? parts.join(' · ') : orDash(null)
}

/** Render helper: a known reading, or the honest em dash. */
export function orDash(value, format = (v) => String(v)) {
  return value === null || value === undefined ? '·' : format(value)
}

// Full tool args/result for an expanded chip. Objects pretty-print; strings
// pass through. Bounded because a tool result can be large and the transcript
// must stay scrollable.
export const DETAIL_MAX_CHARS = 2000

export function fmtDetail(value) {
  let text
  if (typeof value === 'string') text = value
  else {
    try {
      text = JSON.stringify(value, null, 2)
    } catch {
      text = String(value) // circular / non-serialisable: show what we can
    }
  }
  if (text === undefined) text = String(value) // JSON.stringify(undefined) === undefined
  if (text.length <= DETAIL_MAX_CHARS) return text
  return `${text.slice(0, DETAIL_MAX_CHARS)}\n… ${text.length - DETAIL_MAX_CHARS} more characters`
}

// A display name for one model id. Known families read as people say them
// ("claude-sonnet-5-5" -> "Claude Sonnet 5.5", "qwen3.8-27b" -> "Qwen3.8-27B");
// anything else is shown as the id itself, never guessed.
export function modelDisplayName(id) {
  if (typeof id !== 'string' || !id.trim()) return null
  const value = id.trim()
  const claude = /^claude-([a-z]+)-(\d+(?:-\d+)*)$/i.exec(value)
  if (claude) return `Claude ${claude[1][0].toUpperCase()}${claude[1].slice(1).toLowerCase()} ${claude[2].replace(/-/g, '.')}`
  const qwen = /^qwen(\d+(?:\.\d+)*)-(.+)$/i.exec(value)
  if (qwen) {
    // Size and active-parameter tokens read upper case: 27b -> 27B, a3b -> A3B.
    const rest = qwen[2].split('-').map((t) => (/^a?\d+(?:\.\d+)?b$/i.test(t) ? t.toUpperCase() : t)).join('-')
    return `Qwen${qwen[1]}-${rest}`
  }
  return value
}

const BADGE_LABEL_MAX = 64

/**
 * Which model answered a turn, from that turn's own turn_usage (the runner's
 * real provider and model, never a constant). `where` names the path: "API"
 * for Anthropic (a turn with no reported model still reads "Claude · API"),
 * "local" for a self-hosted Anthropic- or OpenAI-compatible provider (its
 * reported provider_label rides along as `title`), or "OpenAI". Returns null
 * when the turn reported neither a usable model nor the Anthropic provider.
 * Anthropic turns with a known effort show that level in place of "API".
 */
function badgeFor(usage) {
  const models = Array.isArray(usage?.models) ? usage.models : (usage?.model ? [usage.model] : [])
  const provider = typeof usage?.provider === 'string' ? usage.provider : null
  if (provider === 'anthropic' && ['low', 'medium', 'high', 'xhigh', 'max'].includes(usage.effort)) {
    const model = typeof usage.model === 'string' && usage.model.trim() ? usage.model : null
    const name = modelDisplayName(model || models[0]) || 'Claude'
    return { name, where: usage.effort, local: false, title: model, text: `${name} · ${usage.effort}` }
  }
  const reported = modelDisplayName(models.find((m) => typeof m === 'string' && m.trim()))
  const name = reported || (provider === 'anthropic' ? 'Claude' : null)
  if (!name) return null
  const label = typeof usage?.provider_label === 'string' ? usage.provider_label.trim().slice(0, BADGE_LABEL_MAX) : ''
  const local = provider === 'anthropic_compatible' || provider === 'openai_compatible'
  const where = local ? 'local' : provider === 'anthropic' ? 'API' : provider === 'openai' ? 'OpenAI'
    : provider === 'gateway' ? (usage.gateway_preset === 'opencode_zen' ? 'OpenCode Zen' : 'OpenRouter') : null
  return { name, where, local, title: label || null, text: where ? `${name} · ${where}` : name }
}

/**
 * This turn's server list-price estimate in USD, or null. Reads ONLY
 * usage.list_price.cost_usd (a decimal string from the server). It never falls
 * back to total_cost_usd, the SDK amount on a different schedule, and keeps
 * the original price version for cached replies.
 */
export function replyCost(usage) {
  const price = usage?.list_price
  if (!price || typeof price !== 'object' || price.unmetered === true) return null
  const cost = finiteOrNull(price.cost_usd)
  return cost !== null && cost >= 0 ? cost : null
}

/**
 * "$12.48" (2 decimals) or "$0.012" when compact (3 decimals). A positive amount
 * that rounds to zero reads "<$0.01" or "<$0.001", never a misleading "$0.00".
 * Returns null for absent or negative input.
 */
export function formatEstimatedUsd(value, { compact = false } = {}) {
  const amount = finiteOrNull(value)
  if (amount === null || amount < 0) return null
  const decimals = compact ? 3 : 2
  const floor = 10 ** -decimals
  if (amount > 0 && amount < floor) return `<$${floor.toFixed(decimals)}`
  const digits = { minimumFractionDigits: decimals, maximumFractionDigits: decimals }
  return `$${amount.toLocaleString('en-US', digits)}`
}

/**
 * The model badge (text, local, title, where, name) plus `costLabel`. When
 * showCost is set, costLabel is the compact list-price estimate, else null.
 */
export function modelBadge(usage, { showCost = false } = {}) {
  const badge = badgeFor(usage)
  if (!badge) return null
  const cost = showCost ? replyCost(usage) : null
  if (showCost && ['openai', 'gateway'].includes(usage?.provider)) {
    const reported = usage.list_price?.cost_source === 'provider'
    const amount = cost === null ? null : cost.toLocaleString('en-US', { maximumFractionDigits: 9 })
    return { ...badge, costLabel: amount === null ? 'Cost unknown' : `$${amount} ${reported ? 'reported' : 'estimated'}` }
  }
  return { ...badge, costLabel: cost === null ? null : formatEstimatedUsd(cost, { compact: true }) }
}
