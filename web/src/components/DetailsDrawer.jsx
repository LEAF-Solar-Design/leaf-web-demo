// DT2 right drawer (crib §3): every quiet "Details" opens this panel sliding
// over the events rail — hairline left edge + deep shadow, title + Esc cap
// header, provenance in mono, ONE quiet action. Rendered at App level inside
// .drawer-layer (structural.css) so the rail behind never re-flows. Esc closes
// (the Escape owner stack, drawer layer) and the header cap mirrors it.
// The diagnostics block sanctions a second control for support near the top band.

import { useEffect, useRef, useState } from 'react'
import EscCap from './EscCap.jsx'
import useExit from '../useExit.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import './detailsDrawerSheet.css'
import './detailsTopLayer.css'

const PHONE_QUERY = '(max-width: 639px)'

export function ServiceStatus({ mock, health, healthError, authRequired }) {
  const [label, tone] = mock ? ['Demo (sample data)', 'dim']
    : authRequired ? ['Sign-in required', 'warn-txt']
      : healthError ? ['Service unreachable', 'warn-txt']
        : !health ? ['Checking service...', 'dim']
          : health.aps_live ? ['Service live', 'ok-txt'] : ['Local only', 'warn-txt']
  return <span className="foot-stat"><span className={tone === 'ok-txt' ? 'dot' : 'dot square'} aria-hidden="true" /><span className={tone}>{label}</span></span>
}

export default function DetailsDrawer({ data, onClose }) {
  // M1 exit: hold the last payload through the 180 ms .exit fade (useExit
  // follows Toast.jsx's pattern), then unmount.
  const { shown, exiting } = useExit(data)
  const drawerRef = useRef(null)
  const closeRef = useRef(null)
  const restoreRef = useRef(null)
  const regionRef = useRef(null)
  const open = !!data
  const [phone, setPhone] = useState(() => window.matchMedia?.(PHONE_QUERY).matches ?? false)
  const [detent, setDetent] = useState('medium')
  const dragRef = useRef(null)
  const suppressHandleClickRef = useRef(null)
  const modal = phone && detent === 'large'
  const [copyLabel, setCopyLabel] = useState('Copy diagnostics')
  const copyTimer = useRef(null)
  const copyGeneration = useRef(0)
  const [jobCopyLabel, setJobCopyLabel] = useState(null)
  const jobCopyGeneration = useRef(0)
  useEffect(() => {
    setJobCopyLabel(null)
    return () => { jobCopyGeneration.current += 1 }
  }, [data?.action?.copyText, open])

  const copyJob = async () => {
    const generation = ++jobCopyGeneration.current
    setJobCopyLabel('Copying...')
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable')
      await navigator.clipboard.writeText(shown.action.copyText)
      if (generation === jobCopyGeneration.current) setJobCopyLabel('Copied')
    } catch {
      if (generation === jobCopyGeneration.current) setJobCopyLabel('Copy failed')
    }
  }

  useEffect(() => {
    const media = window.matchMedia?.(PHONE_QUERY)
    if (!media) return undefined
    const update = () => { setPhone(media.matches); dragRef.current = null }
    update()
    media.addEventListener?.('change', update)
    return () => media.removeEventListener?.('change', update)
  }, [])

  const clearHandleSuppression = () => {
    clearTimeout(suppressHandleClickRef.current)
    suppressHandleClickRef.current = null
  }
  useEffect(() => {
    if (!open) { setDetent('medium'); dragRef.current = null }
    return clearHandleSuppression
  }, [open])

  const changeDetent = (next) => {
    setDetent(next)
    if (next === 'large') closeRef.current?.focus()
  }
  const startDrag = (event) => {
    clearHandleSuppression()
    if (!phone || event.isPrimary === false || event.button !== 0 || event.target.closest('button:not(.drawer-sheet-handle)')) return
    dragRef.current = { id: event.pointerId, y: event.clientY, captured: false, fromHandle: !!event.target.closest('.drawer-sheet-handle') }
  }
  const moveDrag = (event) => {
    const drag = dragRef.current
    if (!drag || drag.id !== event.pointerId || drag.captured) return
    if (Math.abs(event.clientY - drag.y) >= 8) {
      drag.captured = true
      event.currentTarget.setPointerCapture?.(event.pointerId)
    }
  }
  const endDrag = (event) => {
    const drag = dragRef.current
    if (!drag || drag.id !== event.pointerId) return
    dragRef.current = null
    if (drag.captured && event.currentTarget.hasPointerCapture?.(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId)
    }
    const distance = event.clientY - drag.y
    if (Math.abs(distance) < 40) return
    const next = distance < 0 ? 'large' : 'medium'
    if (next === detent) {
      if (distance >= 72) onClose?.()
      return
    }
    if (drag.fromHandle) {
      suppressHandleClickRef.current = setTimeout(() => { suppressHandleClickRef.current = null }, 300)
    }
    changeDetent(next)
  }

  useEffect(() => {
    setCopyLabel('Copy diagnostics')
    return () => {
      clearTimeout(copyTimer.current)
      copyGeneration.current += 1
    }
  }, [data?.diagnostics])

  const copy = async () => {
    const generation = ++copyGeneration.current
    clearTimeout(copyTimer.current)
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable')
      await navigator.clipboard.writeText(shown.diagnostics)
      if (generation !== copyGeneration.current) return
      setCopyLabel('Copied')
      copyTimer.current = setTimeout(() => setCopyLabel('Copy diagnostics'), 1500)
    } catch {
      if (generation === copyGeneration.current) setCopyLabel('Copy failed, select the text above')
    }
  }

  useEffect(() => {
    if (!open) return undefined
    restoreRef.current = document.activeElement
    regionRef.current = restoreRef.current?.closest?.('[role="region"], section, main, header, nav')
    const dialog = drawerRef.current
    return () => {
      if (dialog?.open) {
        if (typeof dialog.close === 'function') dialog.close()
        else dialog.removeAttribute('open')
      }
      const target = restoreRef.current
      if (target?.isConnected && typeof target.focus === 'function') target.focus()
      else if (regionRef.current?.isConnected) {
        const fallback = regionRef.current.querySelector('button:not(:disabled), [href], h1, h2, h3')
        if (fallback) {
          if (!fallback.matches('button, [href]')) fallback.tabIndex = -1
          fallback.focus()
        }
      }
    }
  }, [open])

  useEffect(() => {
    const dialog = drawerRef.current
    if (!open || !dialog) return undefined
    if (modal && typeof dialog.showModal === 'function') dialog.showModal()
    else if (!modal && typeof dialog.show === 'function') dialog.show()
    else dialog.setAttribute('open', '')
    closeRef.current?.focus()
    return () => {
      if (!dialog.open) return
      if (typeof dialog.close === 'function') dialog.close()
      else dialog.removeAttribute('open')
    }
  }, [open, modal])

  // S27: Escape is the owner stack's (drawer layer), from anywhere on the
  // page, not only from focus inside the drawer; a sheet or menu above it
  // closes first. The keydown handler below keeps only the Tab trap.
  useEscapeOwner('details', open, () => onClose?.(), { layer: 'drawer', scope: drawerRef })

  const ownKeyboard = (event) => {
    if (event.key !== 'Tab' || !modal) return
    const focusable = [...(drawerRef.current?.querySelectorAll('button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])') || [])]
      .filter((element) => element.getClientRects().length > 0)
    if (!focusable.length) return
    const first = focusable[0]
    const last = focusable[focusable.length - 1]
    if (focusable.length === 1 || (!event.shiftKey && document.activeElement === last)) {
      event.preventDefault()
      first.focus()
    } else if (event.shiftKey && document.activeElement === first) {
      event.preventDefault()
      last.focus()
    }
  }
  if (!shown) return null
  const { title, rows = [], action, foot, diagnostics } = shown
  const drawerActions = <>
    {typeof diagnostics === 'string' && <button type="button" className="chip-act drawer-act" data-testid="copy-diagnostics" onClick={copy}>{copyLabel}</button>}
    {action && (
      <button type="button" className="chip-act drawer-act" disabled={action.disabled || jobCopyLabel === 'Copying...'} onClick={action.copyText != null ? copyJob : action.onClick} aria-live="polite">
        {action.copyText != null ? jobCopyLabel || action.label : action.label}
      </button>
    )}
  </>
  return (
    <div className={`drawer-layer${phone ? ' drawer-sheet-layer' : ''}`}>
      <dialog ref={drawerRef} className={`drawer ${exiting ? 'exit' : 'enter'}${phone ? ' drawer-sheet' : ''} details-dialog`} data-detent={phone ? detent : undefined} aria-modal={modal ? 'true' : undefined} aria-label={title} onKeyDown={ownKeyboard} onCancel={event => event.preventDefault()}>
        <div className="drawer-head" onPointerDown={startDrag} onPointerMove={moveDrag} onPointerUp={endDrag} onPointerCancel={() => { dragRef.current = null }}>
          {phone && (
            <button
              type="button"
              className="drawer-sheet-handle"
              aria-label={detent === 'medium' ? 'Expand details' : 'Condense details'}
              aria-expanded={detent === 'large'}
              onClick={event => {
                if (event.detail > 0 && suppressHandleClickRef.current !== null) {
                  clearHandleSuppression()
                  return
                }
                changeDetent(detent === 'medium' ? 'large' : 'medium')
              }}
            >
              <span aria-hidden="true" />
            </button>
          )}
          <span className="drawer-title">{title}</span>
          {phone ? (
            <button ref={closeRef} type="button" className="key hot esc-cap dp-focus drawer-sheet-close" onClick={onClose} aria-label="Close details">Close</button>
          ) : (
            <EscCap ref={closeRef} type="button" onClick={onClose} label="Close details" />
          )}
        </div>
        <div className="drawer-body">
          {rows.map((r, i) => (
            <div className="drawer-mono" key={i}>{r}</div>
          ))}
          {shown.account}
          {typeof diagnostics === 'string' && <>
            <pre className="drawer-mono drawer-diag" data-testid="diagnostics-block" tabIndex={0}
              style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', userSelect: 'text', margin: '8px 0' }}>{diagnostics}</pre>
          </>}
          {!phone && drawerActions}
        </div>
        {(foot || (phone && (action || typeof diagnostics === 'string'))) && <div className="drawer-foot">{phone && <div className="drawer-sheet-actions">{drawerActions}</div>}{foot}</div>}
      </dialog>
    </div>
  )
}
