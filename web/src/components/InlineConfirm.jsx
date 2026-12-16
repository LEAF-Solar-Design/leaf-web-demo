import React, { useRef, useState } from 'react'

export function useInlineConfirm() {
  const [confirmingId, setConfirmingId] = useState(null)
  const restoreId = useRef(null)

  return {
    confirmingId,
    open: setConfirmingId,
    close: () => setConfirmingId(null),
    cancel() {
      restoreId.current = confirmingId
      setConfirmingId(null)
    },
    triggerRef: id => button => {
      if (button && restoreId.current === id) {
        restoreId.current = null
        button.focus()
      }
    },
  }
}

export default function InlineConfirm({ question, confirmLabel, cancelLabel = 'Keep', onConfirm, onCancel, busy }) {
  const submitted = useRef(false)
  function confirm() {
    if (busy || submitted.current) return
    submitted.current = true
    onConfirm()
  }

  return (
    <span role="group" aria-label={question} onKeyDown={event => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopPropagation()
      if (!busy && !submitted.current) onCancel()
    }}>
      <span aria-live="polite">{question}</span>{' '}
      <button type="button" className="chip-act" autoFocus disabled={busy} onClick={onCancel}>{cancelLabel}</button>{' '}
      <button type="button" className="chip-act" disabled={busy} onClick={confirm}>{confirmLabel}</button>
    </span>
  )
}
