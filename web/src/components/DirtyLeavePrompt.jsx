import { useEffect, useId, useRef } from 'react'
import useEscapeOwner from '../lib/useEscapeOwner.js'

/**
 * Inline SAV-03 prompt shown when leaving dirty work (project switch,
 * project close, or sign-out). Offers Save, Discard, and Stay, plus
 * Keep draft only when a draft store exists (`prompt.canKeepDraft`).
 */
export default function DirtyLeavePrompt({ prompt, onChoice }) {
  const rootRef = useRef(null)
  const stayRef = useRef(null)
  const previousFocusRef = useRef(null)
  const titleId = useId()
  const descId = useId()
  const open = Boolean(prompt)

  useEscapeOwner(
    'dirty-leave-prompt',
    open && !prompt?.busy,
    () => onChoice?.('stay'),
    { layer: 'sheet', scope: rootRef },
  )

  useEffect(() => {
    if (!open || typeof document === 'undefined') return undefined
    previousFocusRef.current = document.activeElement
    stayRef.current?.focus()
    return () => {
      const target = previousFocusRef.current
      previousFocusRef.current = null
      if (target && typeof target.focus === 'function' && target.isConnected) {
        target.focus()
      }
    }
  }, [open])

  if (!prompt) return null

  const {
    title = 'Leave unsaved changes?',
    actionLabel = 'leaving',
    canSave = false,
    canKeepDraft = false,
    labels = [],
    busy = false,
    error = '',
  } = prompt

  const workLabel = labels.length > 0 ? labels.join(', ') : 'unsaved edits'

  return (
    <div
      ref={rootRef}
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={descId}
      data-testid="dirty-leave-prompt"
      data-escape-owner="true"
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 'var(--leaf-layer-modal, 60)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: 16,
        background: 'rgba(23, 27, 24, 0.36)',
      }}
    >
      <div
        style={{
          width: '100%',
          maxWidth: 440,
          background: 'var(--card, #ffffff)',
          color: 'var(--foreground, #191d1a)',
          border: '1px solid var(--border, #d6d4cb)',
          borderRadius: 'var(--leaf-radius-card, 6px)',
          padding: '18px 20px',
          boxShadow: '0 12px 32px rgba(25, 29, 26, 0.18)',
        }}
      >
        <h2 id={titleId} style={{ margin: '0 0 8px', fontSize: 17, fontWeight: 600 }}>
          {title}
        </h2>
        <p id={descId} style={{ margin: '0 0 12px', fontSize: 14, lineHeight: 1.45, color: 'var(--muted, #4f5851)' }}>
          You have unsaved {workLabel}. Choose what to do before {actionLabel}.
        </p>
        {!canSave && (
          <p style={{ margin: '0 0 12px', fontSize: 13, lineHeight: 1.4, color: 'var(--muted, #4f5851)' }}>
            Direct save is not available for this drawing. Discard your changes to continue, or stay to export or keep editing.
          </p>
        )}
        {error && (
          <p role="alert" style={{ margin: '0 0 12px', fontSize: 13, lineHeight: 1.4, color: 'var(--status-danger, #b42318)' }}>
            {error}
          </p>
        )}
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'flex-end', marginTop: 14 }}>
          <button
            ref={stayRef}
            type="button"
            className="btn ghost"
            disabled={busy}
            onClick={() => onChoice?.('stay')}
          >
            Stay
          </button>
          <button
            type="button"
            className="chip-danger"
            disabled={busy}
            onClick={() => onChoice?.('discard')}
          >
            Discard
          </button>
          {canKeepDraft && (
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => onChoice?.('keep-draft')}
            >
              Keep draft
            </button>
          )}
          <button
            type="button"
            className="btn primary"
            disabled={busy || !canSave}
            title={canSave ? undefined : 'No save target is open for these edits'}
            onClick={() => onChoice?.('save')}
          >
            {busy ? 'Saving...' : 'Save'}
          </button>
        </div>
      </div>
    </div>
  )
}
