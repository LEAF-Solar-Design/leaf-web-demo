// No network call of its own; this only drives the command bar's own dispatch.
import { useCallback, useEffect, useRef, useState } from 'react'

export default function useAuthorPlanHandoff({ available, planMode, enterPlanMode, setPrompt, dispatch }) {
  const [pending, setPending] = useState(null)
  const sequence = useRef(0)
  const lastSent = useRef(0)
  const waiting = useRef(null)

  const handOff = useCallback((text, options) => {
    if (typeof text !== 'string' || !text.trim()) return false
    if (planMode !== true) enterPlanMode?.()
    waiting.current?.resolve(false)
    return new Promise((resolve) => {
      const request = { text: text.trim(), options, seq: ++sequence.current, resolve }
      waiting.current = request
      setPending(request)
    })
  }, [planMode, enterPlanMode])

  useEffect(() => {
    if (!pending || planMode !== true || lastSent.current === pending.seq) return
    lastSent.current = pending.seq
    waiting.current = null
    setPending(null)
    try {
      setPrompt?.(pending.text)
      Promise.resolve(dispatch(pending.text, pending.options)).then(
        (result) => pending.resolve(Boolean(result)),
        () => pending.resolve(false),
      )
    } catch {
      pending.resolve(false)
    }
  }, [pending, planMode, dispatch, setPrompt])

  useEffect(() => () => {
    waiting.current?.resolve(false)
    waiting.current = null
  }, [])

  return available === true ? handOff : undefined
}
