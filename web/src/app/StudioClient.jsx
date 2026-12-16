'use client'

import dynamic from 'next/dynamic'
import { usePathname } from 'next/navigation'
import { Component, useMemo, useState } from 'react'
import GroundSkeleton from '../components/GroundSkeleton.jsx'
import { StudioErrorScreen } from '../ErrorBoundary.jsx'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'

function WorkspaceLoading({ error }) {
  const path = usePathname()
  const demo = path === '/try' || path === '/try/'
  if (error) throw error
  return (
    <div style={{ minHeight: '100dvh', colorScheme: ENV_STUDIO_CONCEPT_C ? 'dark' : undefined, background: ENV_STUDIO_CONCEPT_C ? 'var(--background, Canvas)' : '#131614', color: ENV_STUDIO_CONCEPT_C ? 'var(--muted, CanvasText)' : '#a3aca3', fontFamily: ENV_STUDIO_CONCEPT_C ? 'var(--font-label, system-ui)' : "'Barlow',system-ui,-apple-system,sans-serif" }}>
      {demo ? (
        <div style={{ padding: 'clamp(20px, 8vw, 64px)', maxWidth: 480 }}>
          <div role="status">
            <h1 style={{ color: ENV_STUDIO_CONCEPT_C ? 'var(--foreground)' : '#fff', fontSize: 24, fontFamily: ENV_STUDIO_CONCEPT_C ? 'var(--font-sans)' : undefined }}>Loading the rooftop demo</h1>
            <p style={{ lineHeight: 1.5 }}>Opening a sample drawing with 2,345 solar panels.</p>
          </div>
          {/* A plain link also works before the client bundle has arrived. */}
          <a href="" role="link"
            style={{ display: 'inline-flex', alignItems: 'center', boxSizing: 'border-box', minHeight: 44, marginTop: 16, padding: '10px 18px', border: 0, borderRadius: 6, background: ENV_STUDIO_CONCEPT_C ? 'var(--primary)' : '#31d68a', color: ENV_STUDIO_CONCEPT_C ? 'var(--on-primary)' : '#101713', fontWeight: 600, cursor: 'pointer' }}>
            Reload demo
          </a>
        </div>
      ) : <GroundSkeleton label="workspace" />}
    </div>
  )
}

const createStudioRoot = () => dynamic(() => import('../main.jsx'), {
  ssr: false,
  loading: WorkspaceLoading,
})

class StudioLoadBoundary extends Component {
  state = { failed: false }

  static getDerivedStateFromError(error) {
    return ENV_STUDIO_CONCEPT_C ? { failed: true, error } : { failed: true }
  }

  render() {
    if (ENV_STUDIO_CONCEPT_C && this.state.failed) return <StudioErrorScreen loading error={this.state.error} />
    return this.state.failed ? <div role="alert" className="ground-failed">
      <p>The workspace did not load. Your project and session are unchanged.</p>
      <button type="button" className="btn dp-focus" onClick={this.props.retry}>Retry</button>
    </div> : this.props.children
  }
}

export default function StudioClient() {
  const [generation, setGeneration] = useState(0)
  const StudioRoot = useMemo(createStudioRoot, [generation])
  return <StudioLoadBoundary key={generation} retry={() => setGeneration((value) => value + 1)}>
    <StudioRoot />
  </StudioLoadBoundary>
}
