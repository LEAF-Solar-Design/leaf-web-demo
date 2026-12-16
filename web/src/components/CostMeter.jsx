import { useEffect, useRef } from 'react'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'
import EscCap from './EscCap.jsx'
import { formatEstimatedUsd } from '../usage.js'
import './CostMeter.css'

// Studio API spend chip and panel. Reads the summary shape from
// GET /api/usage/cost (plan section 7). Money is an estimate from list prices,
// never a bill. A null amount means unknown, never zero.

const PERIODS = [
  { key: 'today', label: 'Today' },
  { key: 'month', label: 'This month' },
  { key: 'all_time', label: 'All time' },
]

const CREDENTIAL_LABELS = {
  byok: 'Stored API key',
  own_key: 'Linked account or own key',
  trial: 'Leaf trial',
}

const COVERAGE_NOTES = {
  partial: 'Partial. Some turns could not be fully measured, so this is an observed subtotal.',
  truncated: 'Truncated. The ledger is larger than the read limit, so this is an observed subtotal.',
  unknown: 'Unknown. The ledger could not be read for this period.',
}

// Quality counters from the summary. Each is shown only when it is a positive
// number, and a missing counter is skipped rather than shown as zero.
const QUALITY_LABELS = [
  ['unmetered_turns', 'turns with no metered usage'],
  ['alias_turns', 'turns priced using a model family alias'],
  ['token_conflicts', 'turns with conflicting token counts'],
  ['credential_conflicts', 'turns with conflicting credential sources'],
  ['partial_turns', 'turns only partly measured'],
  ['unknown_model_turns', 'turns priced at the highest rate because the model is unknown'],
  ['unknown_credential_turns', 'turns with an unknown credential'],
  ['sdk_mismatch_turns', 'turns where the SDK cost disagrees with the estimate'],
  ['mixed_model_turns', 'mixed turns priced at the highest reported rate for each token class'],
  ['prompt_tier_turns', 'Haiku turns priced at the higher tier using combined prompt tokens'],
  ['unpriced_provider_turns', 'turns from a provider with no list price'],
]

function toNumber(value) {
  if (value === null || value === undefined || typeof value === 'boolean') return null
  if (typeof value === 'string' && value.trim() === '') return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

// Human money text. Tiny positive spend reads "<$0.01", never "$0.00".
function money(value) {
  const n = toNumber(value)
  if (n === null) return null
  if (n > 0 && n < 0.01) return '<$0.01'
  return formatEstimatedUsd(n)
}

// Coverage decides which number is honest. Complete periods show their total.
// Partial or truncated periods show only the labeled observed subtotal.
function periodAmount(period) {
  if (!period || typeof period !== 'object') return { text: null, coverage: 'unknown' }
  const coverage = period.coverage
  if (coverage === 'complete') {
    return { text: money(period.total_usd), coverage }
  }
  if (coverage === 'partial' || coverage === 'truncated') {
    return { text: money(period.observed_usd), coverage }
  }
  return { text: null, coverage: 'unknown' }
}

// "claude-sonnet-5-5" becomes "Sonnet 5.5". Unrecognized ids pass through.
function readableModel(model) {
  if (typeof model !== 'string' || !model.trim()) return 'Unknown model'
  const core = model.trim().toLowerCase().replace(/^claude-/, '').replace(/-\d{8}$/, '')
  const parts = core.split('-').filter(Boolean)
  const family = parts.find((p) => !/^\d+$/.test(p))
  if (!family) return model
  const version = parts.filter((p) => /^\d+$/.test(p)).join('.')
  const name = family.charAt(0).toUpperCase() + family.slice(1)
  return version ? `${name} ${version}` : name
}

function readableCredential(credential) {
  if (typeof credential !== 'string' || !credential.trim()) return 'Unknown credential'
  return CREDENTIAL_LABELS[credential] ?? credential
}

// Every timestamp is shown in UTC, matching the server's accounting periods.
function utcStamp(iso) {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return 'time unknown'
  return `${d.toISOString().slice(0, 16).replace('T', ' ')} UTC`
}

function tokenTotal(tokens) {
  if (!tokens || typeof tokens !== 'object') return null
  const parts = ['input', 'output', 'cache_write', 'cache_read'].map((k) => toNumber(tokens[k]))
  if (parts.some((p) => p === null)) return null
  return parts.reduce((sum, p) => sum + p, 0).toLocaleString('en-US')
}

function summaryFor(meter) {
  const summary = meter?.summary
  return summary && typeof summary === 'object' ? summary : null
}

function chipText(meter) {
  if (!meter) return { full: 'API spend: unavailable', short: 'API unavailable', suffix: '' }
  const summary = summaryFor(meter)
  if (!summary) {
    if (meter.loading) return { full: 'API spend: loading', short: 'API ...', suffix: '' }
    return { full: 'API spend: unavailable', short: 'API unavailable', suffix: '' }
  }
  const { text, coverage } = periodAmount(summary.month)
  if (text === null) {
    return { full: 'API spend: unavailable', short: 'API unavailable', suffix: '' }
  }
  const suffix = coverage === 'partial' || coverage === 'truncated' ? ` (${coverage})` : ''
  return {
    full: `API spend: ${text} this month${suffix}`,
    short: `API ${text}`,
    suffix,
    fullLabel: `API spend this month: ${text}${suffix}`,
  }
}

export function CostMeterChip({ meter, onOpen, open = false, compact = false }) {
  if (!meter || meter.enabled === false) return null
  const label = chipText(meter)

  return (
    <button
      type="button"
      data-testid="cost-meter-chip"
      className={compact ? 'cost-meter-chip cost-meter-chip--compact' : 'cost-meter-chip'}
      aria-haspopup="dialog"
      aria-expanded={open ? 'true' : 'false'}
      aria-controls="cost-meter-panel"
      aria-label={label.full}
      title="Estimate from list prices, not a bill"
      onClick={() => onOpen?.()}
    >
      <span className="cost-long">{label.full}</span>
      <span className="cost-short">{label.short}{label.suffix ? '*' : ''}</span>
    </button>
  )
}

function PeriodCard({ label, period }) {
  const { text, coverage } = periodAmount(period)
  const turns = toNumber(period?.turns)
  const tokens = tokenTotal(period?.tokens)
  return (
    <div className="cost-meter-card" data-coverage={coverage}>
      <div className="cost-meter-card-label">{label}</div>
      <div className="cost-meter-card-amount">{text ?? 'unavailable'}</div>
      <div className="cost-meter-card-meta">
        {turns === null ? 'turns unknown' : `${turns.toLocaleString('en-US')} turns`}
        {tokens !== null ? ` · ${tokens} tokens` : ''}
      </div>
      {coverage !== 'complete' && (
        <div className="cost-meter-card-note">{COVERAGE_NOTES[coverage] ?? COVERAGE_NOTES.unknown}</div>
      )}
    </div>
  )
}

function BreakdownRow({ name, turns, usd }) {
  const amount = money(usd)
  const turnCount = toNumber(turns)
  return (
    <li className="cost-meter-row">
      <span className="cost-meter-row-name">{name}</span>
      <span className="cost-meter-row-meta">
        {turnCount === null ? '' : `${turnCount.toLocaleString('en-US')} turns`}
      </span>
      <span className="cost-meter-row-amount">{amount ?? 'unavailable'}</span>
    </li>
  )
}

export function CostMeterPanel({ meter, onClose }) {
  const dialogRef = useRef(null)

  // Focus returns to whatever opened the panel, and the native dialog gives
  // Escape dismissal plus a focus trap while it is open.
  useEffect(() => {
    const opener = typeof document !== 'undefined' ? document.activeElement : null
    const dialog = dialogRef.current
    if (dialog && typeof dialog.showModal === 'function' && !dialog.open) {
      dialog.showModal()
    } else if (dialog) {
      dialog.setAttribute('open', '')
    }
    return () => {
      if (opener && typeof opener.focus === 'function') opener.focus()
    }
  }, [])

  const summary = summaryFor(meter)
  const period = meter?.period ?? 'month'
  const selected = summary?.[period] ?? null
  const byModel = Array.isArray(summary?.by_model) ? summary.by_model : null
  const byCredential = Array.isArray(summary?.by_credential) ? summary.by_credential : null
  const recent = Array.isArray(summary?.recent_turns) ? summary.recent_turns : null
  const quality = summary?.quality && typeof summary.quality === 'object' ? summary.quality : {}
  const qualityNotes = QUALITY_LABELS.filter(([key]) => {
    const n = toNumber(quality[key])
    return n !== null && n > 0
  })
  const priceTable = summary?.price_table ?? null
  const unavailable = !summary || meter?.unavailable === true

  return (
    <dialog
      ref={dialogRef}
      id="cost-meter-panel"
      data-testid="cost-meter-panel"
      className="cost-meter-panel"
      aria-labelledby="cost-meter-title"
      aria-describedby="cost-meter-description"
      onClose={() => onClose?.()}
      onClick={(event) => {
        if (event.target === dialogRef.current) onClose?.()
      }}
    >
      <div className="cost-meter-header">
        <h2 id="cost-meter-title" className="cost-meter-title">API spend</h2>
        {ENV_STUDIO_CONCEPT_C ? (
          <label className="cost-meter-close">
            Close <EscCap label="Close API spend" onClick={() => onClose?.()} />
          </label>
        ) : (
          <button type="button" className="cost-meter-close" aria-label="Close API spend" onClick={() => onClose?.()}>
            ×
          </button>
        )}
      </div>

      <p id="cost-meter-description" className="cost-meter-disclaimer">
        Estimate from list prices, not a bill
        <br />Studio conversations and Branch builds. Periods are UTC.
      </p>

      {meter.loading && <p role="status">Loading spend...</p>}
      {unavailable && !meter.loading && (
        <p role="status" className="cost-meter-unavailable">
          API spend is unavailable. Try again shortly.
        </p>
      )}

      {!unavailable && (
        <>
          <div className="cost-meter-cards">
            {PERIODS.map((p) => (
              <PeriodCard key={p.key} label={p.label} period={summary[p.key]} />
            ))}
          </div>

          <div className="cost-meter-period-controls" role="group" aria-label="Breakdown period">
            {PERIODS.map((p) => (
              <button
                key={p.key}
                type="button"
                className="cost-meter-period"
                aria-pressed={period === p.key ? 'true' : 'false'}
                onClick={() => meter?.setPeriod?.(p.key)}
              >
                {p.label}
              </button>
            ))}
          </div>

          {selected && periodAmount(selected).coverage !== 'complete' && (
            <p className="cost-meter-note">
              Breakdown below covers only the measured turns for {PERIODS.find((p) => p.key === period)?.label.toLowerCase()}.
            </p>
          )}

          <section className="cost-meter-section" aria-labelledby="cost-meter-by-model">
            {!!meter.summary?.by_provider?.length && <>
              <h3>By provider</h3>
              <ul className="cost-meter-list">
                {meter.summary.by_provider.map(row => <li key={row.provider}>
                  {row.provider} {formatEstimatedUsd(row.total_usd) ?? 'Cost unknown'}
                </li>)}
              </ul>
            </>}
            <h3 id="cost-meter-by-model">By model</h3>
            {byModel === null && <p className="cost-meter-note">Unavailable for this period.</p>}
            {byModel !== null && byModel.length === 0 && <p className="cost-meter-note">No model usage in this period.</p>}
            {byModel !== null && byModel.length > 0 && (
              <ul className="cost-meter-list">
                {byModel.map((row, i) => (
                  <BreakdownRow
                    key={`${row?.model ?? 'model'}:${i}`}
                    name={readableModel(row?.model)}
                    turns={row?.turns}
                    usd={row?.total_usd ?? row?.observed_usd}
                  />
                ))}
              </ul>
            )}
          </section>

          <section className="cost-meter-section" aria-labelledby="cost-meter-by-credential">
            <h3 id="cost-meter-by-credential">By credential</h3>
            {byCredential === null && <p className="cost-meter-note">Unavailable for this period.</p>}
            {byCredential !== null && byCredential.length === 0 && <p className="cost-meter-note">No credential usage in this period.</p>}
            {byCredential !== null && byCredential.length > 0 && (
              <ul className="cost-meter-list">
                {byCredential.map((row, i) => (
                  <BreakdownRow
                    key={`${row?.credential ?? 'credential'}:${i}`}
                    name={readableCredential(row?.credential)}
                    turns={row?.turns}
                    usd={row?.total_usd ?? row?.observed_usd}
                  />
                ))}
              </ul>
            )}
          </section>

          <section className="cost-meter-section" aria-labelledby="cost-meter-recent">
            <h3 id="cost-meter-recent">Recent turns</h3>
            {recent === null && <p className="cost-meter-note">Unavailable for this period.</p>}
            {recent !== null && recent.length === 0 && <p className="cost-meter-note">No turns in this period.</p>}
            {recent !== null && recent.length > 0 && (
              <ol className="cost-meter-recent-list">
                {recent.map((turn, i) => {
                  const tokens = tokenTotal(turn?.tokens)
                  const cost = formatEstimatedUsd(turn?.cost_usd, { compact: true })
                  return (
                    <li key={`${turn?.session_id ?? 's'}:${turn?.turn_id ?? 't'}:${i}`} className="cost-meter-turn">
                      <time dateTime={turn?.ts ?? undefined}>{utcStamp(turn?.ts)}</time>
                      <span className="cost-meter-turn-model">{readableModel(turn?.model)}</span>
                      <span className="cost-meter-turn-credential">{readableCredential(turn?.credential)}</span>
                      <span className="cost-meter-turn-tokens">{tokens === null ? 'tokens unknown' : `${tokens} tokens`}</span>
                      <span className="cost-meter-turn-cost">
                        {turn?.cost_source === 'provider' ? `$${turn.cost_usd} reported` : cost ?? 'unavailable'}
                        {turn?.unmetered === true ? ' (unmetered)' : ''}
                      </span>
                    </li>
                  )
                })}
              </ol>
            )}
          </section>

          {(qualityNotes.length > 0 || quality.truncated === true) && (
            <section className="cost-meter-section" aria-labelledby="cost-meter-quality">
              <h3 id="cost-meter-quality">Estimate quality</h3>
              <ul className="cost-meter-notes">
                {quality.truncated === true && (
                  <li>The ledger read is incomplete. Truncated periods show only observed spend.</li>
                )}
                {qualityNotes.map(([key, label]) => (
                  <li key={key}>
                    {toNumber(quality[key]).toLocaleString('en-US')} {label}
                  </li>
                ))}
              </ul>
            </section>
          )}

          <footer className="cost-meter-footer">
            <span>Updated {summary?.updated_at ? utcStamp(summary.updated_at) : 'time unknown'}</span>
            {priceTable && (
              <span>
                {' · '}Prices {priceTable.version ?? 'unknown version'}
                {priceTable.as_of ? `, as of ${priceTable.as_of}` : ''}
              </span>
            )}
          </footer>
        </>
      )}
    </dialog>
  )
}
