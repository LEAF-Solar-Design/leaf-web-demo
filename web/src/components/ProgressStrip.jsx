import { useEffect, useRef, useState } from 'react'
import './ProgressStrip.css'

function resolveStartMs(startedAt) {
  if (typeof startedAt === 'number' && Number.isFinite(startedAt)) return startedAt
  if (typeof startedAt === 'string' && startedAt.trim()) {
    const parsed = Date.parse(startedAt)
    if (Number.isFinite(parsed)) return parsed
  }
  return null
}

function secondsSince(startMs) {
  return Math.max(0, Math.floor((Date.now() - startMs) / 1000))
}

/**
 * Shared inline progress line for long-running Leaf Automation operations
 * (builds, test runs, imports). Acknowledges work immediately, ticks elapsed
 * seconds each second, clears its timer on finish, and wires Cancel to the
 * operation's cancel handler.
 */
export default function ProgressStrip({
  active = true,
  phase,
  detail = null,
  startedAt = null,
  onCancel = null,
  cancelling = false,
  cancelLabel = 'Cancel',
  className = '',
  testId = 'progress-strip',
}) {
  const startRef = useRef(null)
  const [elapsedSeconds, setElapsedSeconds] = useState(() => {
    if (!active) return 0
    const provided = resolveStartMs(startedAt)
    return provided != null ? secondsSince(provided) : 0
  })

  useEffect(() => {
    if (!active) {
      startRef.current = null
      setElapsedSeconds(0)
      return undefined
    }
    const provided = resolveStartMs(startedAt)
    const origin = provided != null ? provided : (startRef.current ?? Date.now())
    startRef.current = origin
    const tick = () => setElapsedSeconds(secondsSince(origin))
    tick()
    const timer = setInterval(tick, 1000)
    return () => {
      clearInterval(timer)
    }
  }, [active, startedAt])

  if (!active) return null

  return (
    <div
      className={className ? `progress-strip ${className}` : 'progress-strip'}
      role="status"
      aria-live="polite"
      data-testid={testId}
    >
      <span className="dot live pulse" aria-hidden="true" />
      <span className="progress-strip-phase">{phase}</span>
      <span className="progress-strip-elapsed" data-testid={`${testId}-elapsed`}>
        {elapsedSeconds}s
      </span>
      {detail && <span className="dim progress-strip-detail">{detail}</span>}
      {typeof onCancel === 'function' && (
        <button
          type="button"
          className="chip-neutral progress-strip-cancel"
          disabled={cancelling}
          onClick={onCancel}
        >
          {cancelling ? 'Cancelling...' : cancelLabel}
        </button>
      )}
    </div>
  )
}
