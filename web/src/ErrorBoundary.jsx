// Crash barrier — a React render error must never turn the stage into a white
// screen. Renders a calm paper card (the drafting-studio identity) with a
// Reload button instead; it takes over the full viewport, so it owns its own
// ground regardless of which surface broke beneath it.
//
// Deliberately dependency-light: React only, no JSON imports, no api.js — the
// boundary has to survive whatever broke below it.
import React from 'react'
import { ENV_STUDIO_CONCEPT_C } from './projects/flag.js'

const WRAP = {
  minHeight: '100vh',
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  padding: '24px',
  background: ENV_STUDIO_CONCEPT_C ? 'var(--background)' : '#e9e7e0',
  color: ENV_STUDIO_CONCEPT_C ? 'var(--foreground)' : '#191d1a',
  fontFamily: ENV_STUDIO_CONCEPT_C ? 'var(--font-label)' : "'Barlow', system-ui, -apple-system, sans-serif",
}

const CARD = {
  maxWidth: '420px',
  width: '100%',
  padding: '28px',
  borderRadius: '6px',
  background: ENV_STUDIO_CONCEPT_C ? 'var(--card)' : '#ffffff',
  border: ENV_STUDIO_CONCEPT_C ? '1px solid var(--border)' : '1px solid #d6d4cb',
  boxShadow: ENV_STUDIO_CONCEPT_C ? 'none' : '0 12px 32px rgba(25,29,26,0.16)',
  textAlign: 'center',
}

const DIAMOND = {
  width: '18px',
  height: '18px',
  margin: '0 auto 18px',
  background: ENV_STUDIO_CONCEPT_C ? 'var(--primary)' : '#1e6b45',
  transform: 'rotate(45deg)',
  borderRadius: '4px',
}

const TITLE = { margin: '0 0 8px', fontSize: '18px', fontWeight: 600, letterSpacing: '-0.01em', fontFamily: ENV_STUDIO_CONCEPT_C ? 'var(--font-sans)' : undefined }
const BODY = { margin: '0 0 20px', fontSize: '14px', lineHeight: 1.55, color: ENV_STUDIO_CONCEPT_C ? 'var(--muted)' : '#4f5851' }

const BUTTON = {
  appearance: 'none',
  border: ENV_STUDIO_CONCEPT_C ? '1px solid var(--primary)' : '1px solid #1e6b45',
  background: ENV_STUDIO_CONCEPT_C ? 'var(--primary)' : '#1e6b45',
  color: ENV_STUDIO_CONCEPT_C ? 'var(--on-primary)' : '#f5faf6',
  fontSize: '14px',
  fontWeight: 600,
  padding: '10px 22px',
  borderRadius: '4px',
  cursor: 'pointer',
}

export function StudioErrorScreen({ error, loading = false }) {
  const [status, setStatus] = React.useState('')
  const [time] = React.useState(() => new Date().toISOString())

  // A failed main bundle can skip the shell's normal token import.
  React.useEffect(() => {
    if (ENV_STUDIO_CONCEPT_C) import('./tokens.css').catch(() => {})
  }, [])

  async function copyDetails() {
    try {
      const type = error?.name
      const name = ['TypeError', 'ReferenceError', 'RangeError', 'SyntaxError', 'ChunkLoadError'].includes(type)
        ? type : 'Error'
      await navigator.clipboard.writeText(`Leaf Automation Studio\nWorkspace ${loading ? 'load' : 'render'} failed\n${name}\n${time}`)
      setStatus('Details copied.')
    } catch {
      setStatus('Could not copy details.')
    }
  }

  return (
    <div className="leaf-dark" style={WRAP} role="alert">
      <div style={CARD}>
        <div style={DIAMOND} />
        <h1 style={TITLE}>{loading ? 'The workspace did not load' : 'Something went wrong'}</h1>
        <p style={BODY}>Reload the workspace to try again.</p>
        <div style={{ display: 'flex', justifyContent: 'center', gap: 8, flexWrap: 'wrap' }}>
          <button type="button" style={BUTTON} onClick={() => window.location.reload()}>Reload</button>
          <button type="button" style={{ ...BUTTON, background: 'var(--bar-chip)', borderColor: 'var(--border)', color: 'var(--foreground)' }} onClick={copyDetails}>Copy details</button>
        </div>
        <div role="status">{status}</div>
      </div>
    </div>
  )
}

export default class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props)
    this.state = { hasError: false }
    this.onReload = this.onReload.bind(this)
  }

  static getDerivedStateFromError(error) {
    return ENV_STUDIO_CONCEPT_C ? { hasError: true, error } : { hasError: true }
  }

  componentDidCatch(error, info) {
    // Console only — nothing raw is allowed onto the screen.
    try {
      // eslint-disable-next-line no-console
      console.error('[ErrorBoundary]', error, info && info.componentStack)
    } catch { /* noop */ }
    // P2 crash rate: message CLASS and a stack hash only, never raw text
    // (the boundary stays dependency-light: dynamic import, never throws).
    //
    // The hash comes from telemetry's own `digest`, not a loop copied here.
    // The ingest door requires a digest to be exactly DIGEST_WIDTH characters
    // so the field cannot hold a sentence, and a second hash implementation
    // meant this row's `component_stack_hash` was the wrong width and got
    // dropped at the door -- a whole label lost, silently, on the one event
    // that reports crashes. `message_class` is filtered inside
    // `trackException`, so passing a raw `error.name` here is safe.
    //
    // No cross-emitter coordination: this emits independently of the global
    // handler. React 18's development build ALSO re-throws a render error
    // through a synthetic DOM event, which reaches telemetry's global handler
    // too, so one crash can produce two `client.exception` rows in dev --
    // documented as a known, unsolved gap in telemetry.js (see the comment
    // above `emitGlobalException`). Production React uses a plain try/catch
    // and does not re-throw, so this is a dev-build-only cosmetic, not a
    // production double-count.
    try {
      import('./telemetry.js').then((t) => {
        t.trackException({
          message_class: (error && error.name) || 'Error',
          component_stack_hash: t.digest(String(info?.componentStack || '')),
        }, 'exception_boundary')
      }).catch(() => {})
    } catch { /* noop */ }
  }

  onReload() {
    try { window.location.reload() } catch { /* noop */ }
  }

  render() {
    if (!this.state.hasError) return this.props.children
    if (ENV_STUDIO_CONCEPT_C) return <StudioErrorScreen error={this.state.error} />
    return (
      <div style={WRAP} role="alert">
        <div style={CARD}>
          <div style={DIAMOND} />
          {/* The heading states WHAT HAPPENED; the action is the button below
              it. A heading that ends in the same imperative reads as a
              truncated sentence and says the instruction twice. */}
          <h1 style={TITLE}>Something went wrong</h1>
          <p style={BODY}>
            The workspace hit an unexpected problem. Reloading usually clears it;
            your sample drawing is untouched.
          </p>
          <button type="button" style={BUTTON} onClick={this.onReload}>Reload</button>
        </div>
      </div>
    )
  }
}
