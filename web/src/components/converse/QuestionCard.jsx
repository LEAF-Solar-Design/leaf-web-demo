import { useEffect, useRef, useState } from 'react'
import { readSingleKeyShortcuts } from '../../lib/singleKeyPreference.js'
import { useCardShortcut } from './cardShortcuts.js'
import './inlineAuthoring.css'

function normalizeOptions(options) {
  if (!Array.isArray(options)) return []
  return options.map((option) => {
    if (typeof option === 'string') return { label: option.trim(), description: '' }
    const label = typeof option?.label === 'string' ? option.label.trim() : ''
    const description = typeof option?.description === 'string' ? option.description.trim() : ''
    return { label, description }
  })
}

export default function QuestionCard({
  questionId,
  question = '',
  options = [],
  resolved = null,
  sending = false,
  disabled = false,
  onAnswer,
}) {
  const cardRef = useRef(null)
  const otherInputRef = useRef(null)
  const lockedRef = useRef(false)
  const wasSendingRef = useRef(false)
  const [localPending, setLocalPending] = useState(false)
  const [pickedLabel, setPickedLabel] = useState(null)
  const [otherOpen, setOtherOpen] = useState(false)
  const [otherText, setOtherText] = useState('')

  const normalizedOptions = normalizeOptions(options)
  const inert = Boolean(resolved?.answered || resolved?.dismissed)
  const isSending = sending || (localPending && !inert)

  useEffect(() => {
    lockedRef.current = false
    wasSendingRef.current = false
    setLocalPending(false)
    setPickedLabel(null)
    setOtherOpen(false)
    setOtherText('')
  }, [questionId])

  useEffect(() => {
    if (wasSendingRef.current && !sending && !inert) {
      lockedRef.current = false
      setLocalPending(false)
      setPickedLabel(null)
    }
    wasSendingRef.current = sending
  }, [sending, inert])

  useEffect(() => {
    if (otherOpen && !inert) {
      otherInputRef.current?.focus()
    }
  }, [otherOpen, inert])

  const unlock = () => {
    lockedRef.current = false
    setLocalPending(false)
    setPickedLabel(null)
  }

  const submitAnswer = (rawText) => {
    const text = String(rawText ?? '').trim()
    if (!text || inert || sending || disabled || lockedRef.current) return false
    lockedRef.current = true
    setPickedLabel(text)
    setLocalPending(true)
    setOtherOpen(false)
    try {
      const result = onAnswer?.(text)
      if (result && typeof result.then === 'function') {
        result.then(
          (ok) => {
            if (ok === false) unlock()
          },
          () => {
            unlock()
          },
        )
      } else if (result === false) {
        unlock()
        return false
      }
    } catch {
      unlock()
      return false
    }
    return true
  }

  const submitRef = useRef(submitAnswer)
  submitRef.current = submitAnswer
  const optionsRef = useRef(normalizedOptions)
  optionsRef.current = normalizedOptions

  const isShortcutTarget = useCardShortcut('question', !inert, cardRef, (digit) => {
    const index = digit - 1
    const choice = optionsRef.current[index]
    if (!choice || !choice.label) return false
    // Swallow duplicate digits while an answer is already in flight or disabled
    // so a second keypress never re-sends and never falls back to an older card.
    if (lockedRef.current || isSending || disabled) return true
    return submitRef.current(choice.label)
  })

  // Resolution is first-subsequent-turn (composer.js): only a matching preset
  // option reads selected on replay; a live custom Other reply shows its text.
  const selectedLabel = resolved?.answered ? resolved.selectedLabel : null
  const presetLabels = new Set(normalizedOptions.map((option) => option.label).filter(Boolean))
  const customSelected = inert && !selectedLabel && pickedLabel && !presetLabels.has(pickedLabel)
    ? pickedLabel
    : null
  const maxDigit = Math.min(normalizedOptions.length, 9)
  const showDigitHint = !inert && !isSending && !disabled && isShortcutTarget && maxDigit > 0 && readSingleKeyShortcuts()

  return (
    <section
      ref={cardRef}
      className="inline-authoring inline-question-card"
      aria-label="Clarifying question"
      data-converse-role="question"
      data-ink={inert ? 'answered' : 'question'}
    >
      <header className="inline-card-header">
        <small>{inert ? 'Answered' : 'Clarifying question'}</small>
        <h4>{question}</h4>
      </header>

      <div className="inline-question-options" role="group" aria-label="Question options">
        {normalizedOptions.map((option, index) => {
          const digit = index < 9 ? index + 1 : null
          const isSelected = Boolean(selectedLabel && selectedLabel === option.label)
          return (
            <button
              key={`${questionId ?? 'q'}-${index}`}
              type="button"
              className="inline-option-btn"
              aria-pressed={isSelected}
              aria-keyshortcuts={digit && showDigitHint ? String(digit) : undefined}
              disabled={!option.label || inert || isSending || disabled}
              onClick={() => submitAnswer(option.label)}
              title={option.description || undefined}
            >
              {digit !== null && (
                <kbd className="inline-kbd" aria-hidden="true">{digit}</kbd>
              )}
              <span className="inline-option-body">
                <span className="inline-option-label">
                  {option.label}
                  {isSelected && <span className="inline-option-picked"> selected</span>}
                </span>
                {option.description && <small>{option.description}</small>}
              </span>
            </button>
          )
        })}

        {!inert && (
          <button
            type="button"
            className="inline-option-btn inline-option-other"
            aria-expanded={otherOpen}
            aria-pressed={otherOpen}
            disabled={isSending || disabled}
            onClick={() => setOtherOpen((open) => !open)}
          >
            <span className="inline-option-body">
              <span className="inline-option-label">Other</span>
              <small>Type a custom answer</small>
            </span>
          </button>
        )}
      </div>

      {!inert && otherOpen && (
        <form
          className="inline-other-form"
          onSubmit={(e) => {
            e.preventDefault()
            submitAnswer(otherText)
          }}
        >
          <label>
            Other answer
            <input
              ref={otherInputRef}
              type="text"
              maxLength={500}
              value={otherText}
              disabled={isSending || disabled}
              placeholder="Type your answer..."
              onChange={(e) => setOtherText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  e.preventDefault()
                  e.stopPropagation()
                  setOtherOpen(false)
                }
              }}
            />
          </label>
          <div className="inline-actions">
            <button
              type="button"
              className="chip-neutral"
              disabled={isSending || disabled}
              onClick={() => setOtherOpen(false)}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="chip-act"
              disabled={!otherText.trim() || isSending || disabled}
            >
              {isSending ? 'Sending...' : 'Send answer'}
            </button>
          </div>
        </form>
      )}

      {customSelected && (
        <p className="inline-status" role="status">Your answer: {customSelected}</p>
      )}
      {!inert && isSending && (
        <p className="inline-status" role="status">Sending answer...</p>
      )}
      {showDigitHint && (
        <p className="inline-shortcut-hint" data-testid="question-shortcut-hint">
          Press <kbd className="inline-kbd">{maxDigit === 1 ? '1' : `1-${maxDigit}`}</kbd> to pick an option
        </p>
      )}
    </section>
  )
}
