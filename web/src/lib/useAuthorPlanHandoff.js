// No network call of its own; this only drives the command bar's own dispatch.
import { useCallback, useEffect, useRef, useState } from 'react'

export default function useAuthorPlanHandoff({ available, planMode, enterPlanMode, setPrompt, dispatch }) {
  const [pending, setPending] = useState(null)
  const sequence = useRef(0)
  const lastSent = useRef(0)

  const handOff = useCallback((text, options) => {
    if (typeof text !== 'string' || !text.trim()) return false
    if (planMode !== true) enterPlanMode?.()
    setPending({ text: text.trim(), options, seq: ++sequence.current })
    return true
  }, [planMode, enterPlanMode])

  useEffect(() => {
    if (!pending || planMode !== true || lastSent.current === pending.seq) return
    lastSent.current = pending.seq
    setPending(null)
    setPrompt?.(pending.text)
    Promise.resolve(dispatch(pending.text, pending.options)).catch(() => {})
  }, [pending, planMode, dispatch, setPrompt])

  return available === true ? handOff : undefined
}
