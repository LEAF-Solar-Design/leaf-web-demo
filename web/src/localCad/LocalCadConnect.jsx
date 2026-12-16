import React, { useEffect, useState } from 'react'
import { humanizeError } from '../errorHumanize.js'
import { CONDITION_PRIORITY, useCondition } from '../lib/conditions.js'
import { useSurfaceFrame } from '../site/SurfaceFrame.jsx'
import { availabilityProps, studioFeatureNote } from '../site/studioAvailability.js'

// LCERR: the browser's own words for "nothing answered on this port" (Chromium, Firefox, Safari). Unreachable already
// says AutoCAD was not found, so these add nothing. Other failures use the shared error copy.
const UNREACHED = /^(?:Failed to fetch|NetworkError when attempting to fetch resource\.?|Load failed)$/

export default function LocalCadConnect({ status = 'stopped', drawing, summary, truncated, error, textPending, onConnect, onDisconnect }) {
  const [denied, setDenied] = useState(false)
  const useSharedBanner = useSurfaceFrame()?.scene === 'console'
  useEffect(() => {
    let live = true
    let permission
    const update = () => { if (live) setDenied(permission?.state === 'denied') }
    ;(async () => {
      try {
        permission = await navigator.permissions.query({ name: 'loopback-network' })
        update()
        if (live) permission.addEventListener?.('change', update)
      } catch { /* Unsupported permission names are normal in other browsers. */ }
    })()
    return () => { live = false; permission?.removeEventListener?.('change', update) }
  }, [status])
  const connect = status === 'stopped'
  // Live view is locked everywhere until a Branch build serves the 8126 live
  // intake endpoint; the authoring demo profile keeps its own note. Disconnect stays.
  const profileLock = availabilityProps('profile.cad.connect-autocad')
  const connectLock = profileLock['aria-disabled'] === true ? profileLock : availabilityProps('cad.connect-autocad')
  const connectLocked = connectLock['aria-disabled'] === true
  const unreachable = status !== 'connected' && status !== 'connecting' && status !== 'waiting' && status !== 'stopped'
  const errorDetail = error && !(status === 'unreachable' && UNREACHED.test(error)) ? humanizeError(error) : ''
  const hostConditionActive = useSharedBanner && (unreachable || (!connect && !!errorDetail))
  const hostConditionText = !hostConditionActive ? '' : [
    unreachable
      ? (denied
          ? "CAD host unlinked. Allow this site to reach apps on this computer in your browser's site settings."
          : 'CAD host unlinked. AutoCAD was not found on this computer.')
      : 'CAD host update failed.',
    errorDetail ? `The last update failed: ${errorDetail}` : '',
  ].filter(Boolean).join(' ')
  useCondition(
    'cad-host',
    hostConditionActive
      ? {
          text: hostConditionText,
          priority: CONDITION_PRIORITY.cadHost,
          action: onConnect && !connectLocked && status !== 'connecting'
            ? { label: 'Retry AutoCAD', onClick: onConnect }
            : null,
        }
      : null,
  )
  const label = status === 'connected' ? `Connected to AutoCAD · ${drawing ?? ''}`
    : status === 'connecting' ? 'AutoCAD: connecting'
      : status === 'waiting' ? 'AutoCAD: waiting for a drawing'
        : status === 'stopped' ? ''
          : useSharedBanner ? ''
            : denied ? "Allow this site to reach apps on this computer in your browser's site settings"
              : 'AutoCAD: not found on this computer'
  return <div className="local-cad-connect" style={{ display: 'inline-flex', order: 3, alignItems: 'center', gap: 6, minWidth: 0, maxWidth: 400, flexShrink: 1, whiteSpace: 'nowrap' }}>
    <button type="button" className="chip-act" data-testid="local-cad-connect"
      style={{ flexShrink: 0 }}
      title={connect ? studioFeatureNote('cad.connect-autocad') || undefined : undefined}
      {...(connect ? connectLock : {})}
      onClick={connect ? (connectLocked ? undefined : onConnect) : onDisconnect}>{connect ? 'AutoCAD live view' : 'Disconnect'}</button>
    <span aria-live={useSharedBanner ? undefined : 'polite'} style={{ fontSize: 'var(--leaf-size-caption)', minWidth: 0, whiteSpace: 'normal', overflowWrap: 'anywhere' }}>
      <span data-testid="local-cad-status" title={connect ? 'AutoCAD: not connected' : undefined}>{label}</span>
      {!useSharedBanner && errorDetail && <span>{`. The last update failed: ${errorDetail}`}</span>}
      {(textPending || (error && /text|font|glyph|label/i.test(error))) && <span> · labels unavailable</span>}
      <span data-testid="local-cad-summary" style={{ marginLeft: summary || truncated ? 6 : 0 }}>{summary ?? ''}{truncated ? ' (showing the first 200,000 points)' : ''}</span>
    </span>
    {!useSharedBanner && error && onConnect && !connectLocked && status !== 'connecting' && <button type="button" className="chip-act" onClick={onConnect}>Retry AutoCAD</button>}
  </div>
}
