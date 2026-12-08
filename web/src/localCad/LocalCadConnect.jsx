import React, { useEffect, useState } from 'react'
import { humanizeError } from '../errorHumanize.js'
import { availabilityProps, profileHidesChrome, studioFeatureNote } from '../site/studioAvailability.js'

// LCERR: the browser's own words for "nothing answered on this port" (Chromium, Firefox, Safari). Unreachable already
// says AutoCAD was not found, so these add nothing. Other failures use the shared error copy.
const UNREACHED = /^(?:Failed to fetch|NetworkError when attempting to fetch resource\.?|Load failed)$/

export default function LocalCadConnect({ status = 'stopped', drawing, summary, truncated, error, textPending, onConnect, onDisconnect }) {
  const [denied, setDenied] = useState(false)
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
  // The authoring demo profile takes Connect AutoCAD away with its note (an
  // empty object everywhere else, so the button is untouched). Disconnect stays.
  const connectLock = availabilityProps('profile.cad.connect-autocad')
  const connectLocked = connectLock['aria-disabled'] === true
  // The authoring demo profile leaves the locked tab out entirely while it is
  // not connected (PROFILE_HIDDEN_CHROME 'cad.live-view'); Disconnect stays.
  if (connect && profileHidesChrome('cad.live-view')) return null
  const label = status === 'connected' ? `Connected to AutoCAD · ${drawing ?? ''}`
    : status === 'connecting' ? 'AutoCAD: connecting'
      : status === 'waiting' ? 'AutoCAD: waiting for a drawing'
        : status === 'stopped' ? ''
          : denied ? "Allow this site to reach apps on this computer in your browser's site settings"
            : 'AutoCAD: not found on this computer'
  return <div className="local-cad-connect" style={{ display: 'inline-flex', order: 3, alignItems: 'center', gap: 6, minWidth: 0, maxWidth: 400, flexShrink: 1, whiteSpace: 'nowrap' }}>
    <button type="button" className="chip-act" data-testid="local-cad-connect"
      style={{ flexShrink: 0 }}
      title={connect ? studioFeatureNote('cad.connect-autocad') || undefined : undefined}
      {...(connect ? connectLock : {})}
      onClick={connect ? (connectLocked ? undefined : onConnect) : onDisconnect}>{connect ? 'AutoCAD live view' : 'Disconnect'}</button>
    <span aria-live="polite" style={{ fontSize: 'var(--leaf-size-caption)', minWidth: 0, whiteSpace: 'normal', overflowWrap: 'anywhere' }}>
      <span data-testid="local-cad-status" title={connect ? 'AutoCAD: not connected' : undefined}>{label}</span>
      {error && !(status === 'unreachable' && UNREACHED.test(error)) && <span>{`. The last update failed: ${humanizeError(error)}`}</span>}
      {(textPending || (error && /text|font|glyph|label/i.test(error))) && <span> · labels unavailable</span>}
      <span data-testid="local-cad-summary" style={{ marginLeft: summary || truncated ? 6 : 0 }}>{summary ?? ''}{truncated ? ' (showing the first 200,000 points)' : ''}</span>
    </span>
    {error && onConnect && !connectLocked && status !== 'connecting' && <button type="button" className="chip-act" onClick={onConnect}>Retry AutoCAD</button>}
  </div>
}
