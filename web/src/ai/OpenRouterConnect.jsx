import React, { useState } from 'react'
import { disconnectOpenRouter, startOpenRouterConnect } from './openrouter.js'

export default function OpenRouterConnect({ ai }) {
  const [confirm, setConfirm] = useState(false)
  const { connected, pending, update } = ai
  async function changeConnection() {
    if (pending || !ai.current()) return
    if (connected && !confirm) {
      setConfirm(true)
      return
    }
    update({ pending: true, notice: null })
    try {
      if (!connected) {
        await startOpenRouterConnect(ai.org)
        return
      }
      await disconnectOpenRouter()
      setConfirm(false)
      update({ connected: false, pending: false, usage: null, budget: null,
        budgetEpoch: (ai.budgetEpoch || 0) + 1,
        models: null, model: '', notice: 'OpenRouter disconnected.' })
    } catch {
      update({ pending: false, notice: connected
        ? 'Could not disconnect OpenRouter. Try again.'
        : 'Could not connect OpenRouter. Try again.' })
    }
  }
  return (
    <section aria-label="OpenRouter">
      <p>{confirm ? 'Disconnect OpenRouter for this workspace?'
        : connected ? 'OpenRouter is connected. Your workspace pays through OpenRouter.'
          : 'Connect OpenRouter to use your own models.'}</p>
      <button className="chip-act" type="button" disabled={pending} onClick={changeConnection}>
        {pending ? 'Working...' : confirm ? 'Confirm disconnect' : connected ? 'Disconnect' : 'Connect OpenRouter'}
      </button>
      {confirm && <button className="chip-neutral" type="button" disabled={pending}
        onClick={() => setConfirm(false)}>Cancel</button>}
      {ai.notice && <p role="status">{ai.notice}</p>}
    </section>
  )
}
