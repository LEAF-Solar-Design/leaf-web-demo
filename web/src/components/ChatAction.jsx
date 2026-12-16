import { useEffect, useMemo, useState } from 'react'
import { classifyFeedbackIntent } from '../lib/feedbackIntent.js'
import './TicketInbox.css'

// Inline chat suggestion to review and file a Leaf Automation support ticket.
// Hidden whenever tickets are disabled or the latest user message does not
// suggest a bug or Studio capability request. Never auto-submits.
export function ChatAction({ enabled = false, message = '', cueKey = null, onReview, onDismiss }) {
  const cue = useMemo(() => (enabled ? classifyFeedbackIntent(message) : null), [enabled, message])
  const token = cue ? `${cueKey ?? ''}:${cue.message}` : ''
  const [dismissedToken, setDismissedToken] = useState('')

  useEffect(() => {
    if (!enabled) setDismissedToken('')
  }, [enabled])

  if (!enabled || !cue || dismissedToken === token) return null

  const review = () => {
    setDismissedToken(token)
    onReview?.(cue.message)
  }

  const dismiss = () => {
    setDismissedToken(token)
    onDismiss?.()
  }

  return (
    <div className="ticket-chat-action" data-testid="ticket-chat-action">
      <span role="status" className="ticket-chat-action-label">
        {cue.bug ? 'Report a possible bug?' : 'Suggest a Studio feature?'}
      </span>
      <div className="ticket-chat-action-buttons">
        <button type="button" className="chip-act" onClick={review}>
          Review report
        </button>
        <button type="button" className="chip-neutral" onClick={dismiss}>
          Dismiss
        </button>
      </div>
    </div>
  )
}

export default ChatAction
