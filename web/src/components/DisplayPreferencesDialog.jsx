import React, { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import EscCap from './EscCap.jsx'
import { readCadMousePreset, writeCadMousePreset } from '../lib/cadControls.js'
import { resetPreferences, subscribe as subscribePreferences } from '../lib/preferences.js'
import { readSingleKeyShortcuts, writeSingleKeyShortcuts } from '../lib/singleKeyPreference.js'
import { applyStudioTheme, readStudioTheme, writeStudioTheme } from '../lib/themePreference.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'

const DIALOG_STYLE = {
  width: 'min(26rem, 92vw)',
  boxSizing: 'border-box',
  padding: 20,
  borderRadius: 14,
  background: 'var(--card)',
  color: 'var(--foreground)',
  border: '1px solid var(--border)',
  font: '14px/1.5 var(--font-label)',
}

const SECTION_STYLE = {
  display: 'grid',
  gap: 8,
  paddingTop: 14,
  marginTop: 14,
  borderTop: '1px solid var(--border)',
}

const ROW_STYLE = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: 10,
  flexWrap: 'wrap',
}

const CHOICE_GROUP = {
  display: 'inline-flex',
  gap: 6,
  flexWrap: 'wrap',
}

export default function DisplayPreferencesDialog({ open, onClose }) {
  const dialogRef = useRef(null)
  const openerRef = useRef(null)
  const [theme, setTheme] = useState(() => readStudioTheme())
  const [mousePreset, setMousePreset] = useState(() => readCadMousePreset())
  const [singleKey, setSingleKey] = useState(() => readSingleKeyShortcuts())

  useEffect(() => {
    const sync = () => {
      const nextTheme = readStudioTheme()
      setTheme(nextTheme)
      applyStudioTheme(nextTheme)
      setMousePreset(readCadMousePreset())
      setSingleKey(readSingleKeyShortcuts())
    }
    sync()
    return subscribePreferences(null, sync)
  }, [])

  useEffect(() => {
    if (!open) return undefined
    const dialog = dialogRef.current
    openerRef.current = document.activeElement
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal === 'function') dialog.showModal()
      else dialog.setAttribute('open', '')
    }
    return () => {
      if (dialog?.open) {
        if (typeof dialog.close === 'function') dialog.close()
        else dialog.removeAttribute('open')
      }
      openerRef.current?.focus?.()
    }
  }, [open])

  useEscapeOwner('display-preferences', open, () => onClose?.(), { layer: 'sheet', scope: dialogRef })

  if (!open) return null

  const chooseTheme = (next) => {
    if (writeStudioTheme(next)) {
      setTheme(next)
      applyStudioTheme(next)
    }
  }

  const chooseMouse = (next) => {
    if (writeCadMousePreset(next)) setMousePreset(next)
  }

  const toggleSingleKey = () => {
    const next = !singleKey
    if (writeSingleKeyShortcuts(next)) setSingleKey(next)
  }

  const resetAll = () => {
    resetPreferences()
    const nextTheme = readStudioTheme()
    setTheme(nextTheme)
    applyStudioTheme(nextTheme)
    setMousePreset(readCadMousePreset())
    setSingleKey(readSingleKeyShortcuts())
  }

  return createPortal(
    <dialog
      ref={dialogRef}
      data-testid="display-preferences-dialog"
      aria-labelledby="display-preferences-heading"
      onCancel={(event) => { event.preventDefault(); onClose?.() }}
      style={DIALOG_STYLE}
    >
      <div style={ROW_STYLE}>
        <h2 id="display-preferences-heading" style={{ margin: 0, fontFamily: 'var(--font-sans)', fontSize: 16 }}>
          Display &amp; preferences
        </h2>
        <EscCap type="button" onClick={onClose} label="Close" />
      </div>

      <section style={SECTION_STYLE} aria-label="Appearance">
        <div style={ROW_STYLE}>
          <div>
            <strong>Appearance</strong>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>
              Dark is the default across Studio. Paper restores the classic light bond-paper theme.
            </div>
          </div>
        </div>
        <div style={CHOICE_GROUP} role="radiogroup" aria-label="Studio theme">
          <button
            type="button"
            role="radio"
            aria-checked={theme === 'dark'}
            data-testid="theme-choice-dark"
            className={theme === 'dark' ? 'btn primary' : 'btn ghost'}
            onClick={() => chooseTheme('dark')}
          >
            Dark (default)
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={theme === 'paper'}
            data-testid="theme-choice-paper"
            className={theme === 'paper' ? 'btn primary' : 'btn ghost'}
            onClick={() => chooseTheme('paper')}
          >
            Paper
          </button>
        </div>
      </section>

      <section style={SECTION_STYLE} aria-label="CAD viewport controls">
        <div>
          <strong>CAD mouse controls</strong>
          <div style={{ fontSize: 12, color: 'var(--muted)' }}>
            AutoCAD zooms toward the cursor and pans on middle-drag. Classic keeps middle-drag zoom for trackpads.
          </div>
        </div>
        <div style={CHOICE_GROUP} role="radiogroup" aria-label="CAD mouse preset">
          <button
            type="button"
            role="radio"
            aria-checked={mousePreset === 'autocad'}
            data-testid="mouse-preset-autocad"
            className={mousePreset === 'autocad' ? 'btn primary' : 'btn ghost'}
            onClick={() => chooseMouse('autocad')}
          >
            AutoCAD (default)
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={mousePreset === 'classic'}
            data-testid="mouse-preset-classic"
            className={mousePreset === 'classic' ? 'btn primary' : 'btn ghost'}
            onClick={() => chooseMouse('classic')}
          >
            Classic
          </button>
        </div>
      </section>

      <section style={SECTION_STYLE} aria-label="Keyboard">
        <div style={ROW_STYLE}>
          <div>
            <strong>Single-key shortcuts</strong>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>
              Turn off bare letter keys while keeping modifier shortcuts active.
            </div>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={singleKey}
            data-testid="prefs-single-key-switch"
            className="btn ghost"
            onClick={toggleSingleKey}
          >
            {singleKey ? 'On' : 'Off'}
          </button>
        </div>
      </section>

      <div style={{ ...SECTION_STYLE, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <button type="button" className="btn ghost" data-testid="prefs-reset" onClick={resetAll}>
          Reset defaults
        </button>
        <button type="button" className="btn ghost" onClick={onClose}>
          Done
        </button>
      </div>
    </dialog>,
    document.body,
  )
}
