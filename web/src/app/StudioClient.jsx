'use client'

import dynamic from 'next/dynamic'
import { usePathname } from 'next/navigation'
import { Component, useMemo, useState } from 'react'
import GroundSkeleton from '../components/GroundSkeleton.jsx'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'

function WorkspaceLoading({ error }) {
  const path = usePathname()
  const demo = path === '/try' || path === '/try/'
  if (error) throw error
  return (
    <div style={{ minHeight: '100dvh', background: '#131614', color: '#a3aca3', fontFamily: ENV_STUDIO_CONCEPT_C ? "'Inter',system-ui,sans-serif" : "'Barlow',system-ui,-apple-system,sans-serif" }}>
      {demo ? (
        <div style={{ padding: 'clamp(20px, 8vw, 64px)', maxWidth: 480 }}>
          <div role="status">
            <h1 style={{ color: '#fff', fontSize: 24, fontFamily: ENV_STUDIO_CONCEPT_C ? "'Inter Tight',system-ui,sans-serif" : undefined }}>Loading the rooftop demo</h1>
            <p style={{ lineHeight: 1.5 }}>Opening a sample drawing with 2,345 solar panels.</p>
          </div>
          {/* A plain link also works before the client bundle has arrived. */}
          <a href="" role="link"
            style={{ display: 'inline-flex', alignItems: 'center', boxSizing: 'border-box', minHeight: 44, marginTop: 16, padding: '10px 18px', border: 0, borderRadius: 6, background: ENV_STUDIO_CONCEPT_C ? '#22c55e' : '#31d68a', color: '#101713', fontWeight: 600, cursor: 'pointer' }}>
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

  static getDerivedStateFromError() {
    return { failed: true }
  }

  render() {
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
