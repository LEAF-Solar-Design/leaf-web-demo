import { useState } from 'react'
import { submitDemandCapture } from '../api.js'
import { humanizeError } from '../errorHumanize.js'
import useFieldValidation from '../lib/useFieldValidation.js'

const validateEmail = (value) => {
  const trimmed = String(value || '').trim()
  if (!trimmed) return 'Enter your work email.'
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(trimmed)) return 'Enter a valid work email address.'
  return null
}

const validateInterest = (value) => {
  const trimmed = String(value || '').trim()
  if (!trimmed) return 'Tell us what you are trying to automate.'
  if (trimmed.length > 1200) return 'Keep your description to 1200 characters or fewer.'
  return null
}

export function DemandCaptureCard({ compact = false }) {
  const [email, setEmail] = useState('')
  const [interest, setInterest] = useState('')
  const [status, setStatus] = useState('idle')
  const [error, setError] = useState('')
  const { register, errors, errorId, validateAll, focusFirstInvalid } = useFieldValidation()

  async function submit(event) {
    event.preventDefault()
    if (status === 'submitting') return
    if (!validateAll()) {
      focusFirstInvalid()
      return
    }
    setStatus('submitting')
    setError('')
    try {
      await submitDemandCapture({ email: email.trim(), interest: interest.trim(), org: null })
      setStatus('success')
    } catch {
      setStatus('idle')
      setError(humanizeError('Could not save your interest. Please try again.'))
    }
  }

  if (status === 'success') return <p role="status">Thanks, we’ll notify you.</p>

  return (
    <form className="demand-capture-card" data-testid="demand-capture-card" onSubmit={submit} noValidate>
      <h4>{compact ? 'Keep me posted' : 'Need a plan that fits?'}</h4>
      {!compact && <p>Tell us what you need. We’ll contact you when it is available.</p>}
      <label>
        Work email
        <input
          type="email"
          value={email}
          required
          {...register('email', validateEmail, {
            value: email,
            onChange: (event) => setEmail(event.target.value),
          })}
        />
      </label>
      {errors.email && <p id={errorId('email')} role="alert">{errors.email}</p>}
      <label>
        What are you trying to automate?
        <textarea
          value={interest}
          maxLength="1200"
          required
          {...register('interest', validateInterest, {
            value: interest,
            onChange: (event) => setInterest(event.target.value),
          })}
        />
      </label>
      {errors.interest && <p id={errorId('interest')} role="alert">{errors.interest}</p>}
      {error && <p role="alert">{error}</p>}
      <button type="submit" className="chip-act" disabled={status === 'submitting'}>
        {status === 'submitting' ? 'Saving…' : 'Notify me'}
      </button>
    </form>
  )
}

// One filled primary per gate: the demo is the only route to the sample
// rooftop, so it carries chip-act and Sign in stays a quiet chip whenever both
// render. The demand form is folded closed behind a quiet toggle so a stranger
// is not asked for an email before seeing the product.
export default function SessionGate({ configured, onSignIn, onDemo }) {
  const [demandOpen, setDemandOpen] = useState(false)
  const signInClass = onDemo ? 'tc-bar-chip' : 'chip-act'
  return (
    <section className="session-gate" aria-labelledby="session-gate-title">
      <h3 id="session-gate-title">You are not signed in</h3>
      <p>Sign in to load your tools and drawings from the cloud workspace.</p>
      <div>
        {onDemo && <button type="button" className="chip-act" onClick={onDemo}>Explore the demo</button>}
        {configured && <button type="button" className={signInClass} onClick={onSignIn}>Sign in</button>}
      </div>
      <button
        type="button"
        className="tc-bar-chip"
        aria-expanded={demandOpen}
        aria-controls="session-gate-demand"
        onClick={() => setDemandOpen((open) => !open)}
      >
        Need a plan that fits?
      </button>
      {demandOpen && (
        <div id="session-gate-demand">
          <DemandCaptureCard compact />
        </div>
      )}
    </section>
  )
}
