import { afterEach, describe, expect, it, vi } from 'vitest'
import { absoluteWithZone, dayLabel, fmtWhen, relativeTime, relativeUntil } from './railTime.js'

const instant = Date.UTC(2026, 0, 15, 17, 30)

function viewerZone(timeZone) {
  const options = Intl.DateTimeFormat().resolvedOptions()
  vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions').mockReturnValue({ ...options, timeZone })
}

afterEach(() => vi.restoreAllMocks())

describe('rail timestamps', () => {
  it('uses the resolved viewer zone by default', () => {
    viewerZone('Asia/Tokyo')
    const local = absoluteWithZone(instant)
    expect(local).toBeDefined()
    expect(local).toBe(absoluteWithZone(instant, { timeZone: 'Asia/Tokyo' }))
    expect(local).not.toBe(absoluteWithZone(instant, { timeZone: 'UTC' }))
  })

  it('honors an explicit zone regardless of the viewer zone', () => {
    viewerZone('Asia/Tokyo')
    const expected = new Intl.DateTimeFormat('en-US', {
      timeZone: 'Europe/Paris', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit', timeZoneName: 'shortGeneric',
    }).format(instant)
    expect(absoluteWithZone(instant, { timeZone: 'Europe/Paris' })).toBe(expected)
  })

  it('reuses date and relative formatters across timestamps', () => {
    const { DateTimeFormat, RelativeTimeFormat } = Intl
    const dates = vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(function (...args) {
      return new DateTimeFormat(...args)
    })
    const relative = vi.spyOn(Intl, 'RelativeTimeFormat').mockImplementation(function (...args) {
      return new RelativeTimeFormat(...args)
    })
    for (const ms of [instant, instant + 1000]) {
      absoluteWithZone(ms, { timeZone: 'Australia/Sydney' })
      relativeTime(ms, instant + 120_000)
    }
    expect(dates).toHaveBeenCalledTimes(1)
    expect(relative).toHaveBeenCalledTimes(1)
  })

  it('returns each helper’s fallback for invalid timestamps', () => {
    for (const value of [NaN, Infinity, -Infinity, Number.MAX_VALUE, 'invalid', null]) {
      expect(absoluteWithZone(value)).toBeUndefined()
      expect(relativeTime(value, instant)).toBe('Time unavailable')
      expect(relativeUntil(value, instant)).toBeNull()
      expect(fmtWhen(value)).toBeNull()
      expect(dayLabel(value)).toBeNull()
    }
    expect(dayLabel(new Date(NaN))).toBeNull()
    expect(absoluteWithZone(instant, { timeZone: 'Invalid/Zone' })).toBeUndefined()
  })
})
