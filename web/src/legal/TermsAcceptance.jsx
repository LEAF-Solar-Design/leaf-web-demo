import React, { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import {
  acceptTerms,
  buildTrialDisclaimerBody,
  COMBINED_CHECKBOX_LABEL,
  getLegalStatus,
  hasReceiptField,
  needsCombinedAcceptance,
  PRIVACY_URL,
  TERMS_CHECKBOX_LABEL,
  TERMS_URL,
  TRIAL_DISCLAIMER_SUMMARY,
  TRIAL_DISCLAIMER_TITLE,
} from './legal.js'

const unavailable = { unavailable: true }
const linkStyle = { color: 'inherit' }

export default function TermsAcceptance({ onSignOut }) {
  const dialog = useRef(null)
  const request = useRef(null)
  const [status, setStatus] = useState(null)
  const [checked, setChecked] = useState(false)
  const [signerName, setSignerName] = useState('')
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const open = needsCombinedAcceptance(status)
  const combined = Boolean(status && !status.unavailable && hasReceiptField(status))
  const canAccept = checked && !busy && (!combined || signerName.trim().length >= 2)

  useEscapeOwner('terms', open, () => {}, { layer: 'sheet' })
  useEffect(() => {
    if (!open) return
    const element = dialog.current
    // A modal dialog makes the rest of the workspace inert, including portals.
    element.showModal()
    return () => element.close()
  }, [open])

  async function recheck() {
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setChecked(false)
    setFailed(false)
    try {
      const next = await getLegalStatus(controller.signal)
      if (!controller.signal.aborted) setStatus(next)
    } catch {
      if (!controller.signal.aborted) setStatus(unavailable)
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  useEffect(() => {
    void recheck()
    return () => request.current?.abort()
  }, [])

  async function accept() {
    if (!canAccept) return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setFailed(false)
    try {
      if (combined) {
        const disclaimer = buildTrialDisclaimerBody(signerName)
        try {
          await acceptTerms(status, controller.signal, disclaimer)
        } catch (error) {
          if (error.status !== 422) throw error
          await acceptTerms(status, controller.signal)
        }
      } else {
        await acceptTerms(status, controller.signal)
      }
      if (!controller.signal.aborted) setStatus(null)
    } catch (error) {
      if (controller.signal.aborted) return
      // The versions moved. Require fresh consent even if the checkbox was checked.
      if (error.status === 409) return recheck()
      if ([401, 403, 503].includes(error.status)) setStatus(unavailable)
      else setFailed(true)
    } finally {
      if (request.current === controller && !controller.signal.aborted) setBusy(false)
    }
  }

  if (!open) return null
  return createPortal(
    <dialog ref={dialog} data-testid="terms-acceptance-modal" aria-modal="true"
      aria-labelledby="terms-acceptance-heading" aria-describedby="terms-acceptance-prompt"
      onCancel={(event) => event.preventDefault()}
      onKeyDown={(event) => {
        event.stopPropagation()
        if (event.key === 'Escape') event.preventDefault()
      }}
      style={{ width: 'min(480px, 92vw)', boxSizing: 'border-box', padding: 24, borderRadius: 16,
        border: '1px solid var(--border)', background: 'var(--card)', color: 'var(--foreground)',
        font: '14px/1.5 var(--font-label)' }}>
      <div style={{ display: 'grid', gap: 12 }}>
        <h2 id="terms-acceptance-heading" style={{ margin: 0, fontFamily: 'var(--font-sans)' }}>
          Terms of Service and Privacy Policy
        </h2>
        <p id="terms-acceptance-prompt" style={{ margin: 0 }}>
          Before you continue, please read and accept the Leaf Automation Studio Terms of Service and Privacy Policy.
        </p>
        <div>
          <a style={linkStyle} href={TERMS_URL} target="_blank" rel="noopener noreferrer">Terms of Service</a>
          {' and '}
          <a style={linkStyle} href={PRIVACY_URL} target="_blank" rel="noopener noreferrer">Privacy Policy</a>
          {' (open in a new tab)'}
        </div>
        {combined && (
          <>
            <h3 style={{ margin: 0, fontSize: 14, fontFamily: 'var(--font-sans)' }}>{TRIAL_DISCLAIMER_TITLE}</h3>
            <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>{TRIAL_DISCLAIMER_SUMMARY}</p>
          </>
        )}
        {status.unavailable ? (
          <div role="alert">We can&apos;t record your acceptance right now. Try again in a minute.</div>
        ) : (
          <>
            {combined && (
              <div style={{ display: 'grid', gap: 4 }}>
                <label htmlFor="trial-disclaimer-signer" style={{ fontSize: 12, fontWeight: 600 }}>
                  Full name or initials (signature)
                </label>
                <input
                  id="trial-disclaimer-signer"
                  data-testid="trial-disclaimer-signer"
                  type="text"
                  autoComplete="name"
                  placeholder="e.g. Jane Smith"
                  value={signerName}
                  onChange={(event) => setSignerName(event.target.value)}
                  disabled={busy}
                  required
                  minLength={2}
                  maxLength={120}
                  style={{
                    padding: '8px 10px',
                    borderRadius: 8,
                    border: '1px solid var(--border)',
                    background: 'var(--bg-subtle, var(--background))',
                    color: 'var(--foreground)',
                    font: 'inherit',
                  }}
                />
              </div>
            )}
            <label style={{ display: 'flex', alignItems: 'flex-start', gap: 8 }}>
              <input type="checkbox" checked={checked} disabled={busy} style={{ accentColor: 'var(--primary)' }}
                onChange={(event) => setChecked(event.target.checked)} />
              <span>{combined ? COMBINED_CHECKBOX_LABEL : TERMS_CHECKBOX_LABEL}</span>
            </label>
          </>
        )}
        {failed && <div role="alert">Could not record your acceptance. Try again.</div>}
        <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'flex-end', gap: 8 }}>
          <button type="button" className="btn ghost" disabled={busy} onClick={() => onSignOut()}>Sign out</button>
          {status.unavailable ? (
            <button type="button" className="btn" disabled={busy} onClick={recheck}>Retry</button>
          ) : (
            <button type="button" className="btn primary" disabled={!canAccept} onClick={accept}>
              Accept and continue
            </button>
          )}
        </div>
      </div>
    </dialog>,
    document.body,
  )
}
