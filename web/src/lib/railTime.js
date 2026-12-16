// TM1 time for the rails (slice 11a moved these out of JobRail.jsx so the
// BuildQueueCard can read them without a circular import; JobRail re-exports
// them for WorkspaceSummary and operator/SessionPanel, which import from
// there). Accepts epoch seconds (the server's REAL columns), epoch ms, or ISO
// strings. The rail's absolute clock and day grouping retain their original
// presentation; elapsed-time wording is shared with the other panels.

const formatters = new Map()

function formatter(Type, locale, options) {
  const key = JSON.stringify([Type.name, locale, options])
  if (!formatters.has(key)) {
    const instance = new Type(locale, options)
    if (formatters.size >= 32) formatters.delete(formatters.keys().next().value)
    formatters.set(key, instance)
  }
  return formatters.get(key)
}

function monthDay(d) {
  return formatter(Intl.DateTimeFormat, undefined, { month: 'short', day: 'numeric' }).format(d)
}

function toDate(ts) {
  if (typeof ts !== 'number' && typeof ts !== 'string' && !(ts instanceof Date)) return null
  const d = new Date(typeof ts === 'number' && ts < 1e12 ? ts * 1000 : ts)
  return Number.isNaN(d.getTime()) ? null : d
}

// These shared formatters take epoch milliseconds; callers parsing an API
// timestamp do so at the boundary rather than guessing seconds versus ms.
export function relativeTime(ms, now = Date.now()) {
  if (!Number.isFinite(ms) || !Number.isFinite(now)) return 'Time unavailable'
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return 'Time unavailable'
  const age = now - ms
  if (age < 60_000) return 'now'
  if (age >= 86_400_000) return monthDay(d)
  const relative = formatter(Intl.RelativeTimeFormat, undefined, { style: 'narrow' })
  if (age < 3_600_000) return relative.format(-Math.floor(age / 60_000), 'minute')
  return relative.format(-Math.floor(age / 3_600_000), 'hour')
}

export function absoluteWithZone(ms, options = {}) {
  if (!Number.isFinite(ms)) return undefined
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return undefined
  try {
    const timeZone = options?.timeZone === undefined
      ? formatter(Intl.DateTimeFormat).resolvedOptions().timeZone
      : options.timeZone
    if (typeof timeZone !== 'string') return undefined
    return formatter(Intl.DateTimeFormat, 'en-US', {
      timeZone, month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'shortGeneric',
    }).format(d).replace(/ (?:GMT|UTC)(?:\+0)?$/, ' UTC')
  } catch (error) {
    if (error instanceof RangeError) return undefined
    throw error
  }
}

// A lease horizon counts down, rather than describing an event's age. Keep
// its existing rounding and suppress the horizon once the lease has elapsed.
export function relativeUntil(ms, now = Date.now()) {
  if (!Number.isFinite(ms) || !Number.isFinite(now)) return null
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return null
  const remainingMs = ms - now
  if (remainingMs <= 0) return null
  const mins = Math.max(Math.round(remainingMs / 60_000), 1)
  if (mins >= 1440) return monthDay(d)
  if (mins >= 60) return `~${Math.round(mins / 60)} h`
  return `~${mins} m`
}

export function fmtWhen(ts) {
  const d = toDate(ts)
  if (!d) return null
  const abs = formatter(Intl.DateTimeFormat, undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(d)
  const rel = relativeTime(d.getTime())
  const clock = formatter(Intl.DateTimeFormat, undefined, { hour: '2-digit', minute: '2-digit' }).format(d)
  return { rel, abs, clock, day: d.toDateString(), date: d }
}

// 26px day-boundary label ("Today · Jul 16") for the ledger. Exported so
// other panels rendering the same TM1 day-grouped ledger convention (e.g.
// operator/SessionPanel's transcript) don't reimplement the "Today"/
// "Yesterday" boundary text.
export function dayLabel(d) {
  if (!(d instanceof Date) || !Number.isFinite(d.getTime())) return null
  const md = monthDay(d)
  if (d.toDateString() === new Date().toDateString()) return `Today · ${md}`
  if (d.toDateString() === new Date(Date.now() - 86_400_000).toDateString()) return `Yesterday · ${md}`
  return md
}
