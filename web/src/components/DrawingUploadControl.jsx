import { useRef } from 'react'
import { humanizeError } from '../errorHumanize.js'
import ProgressStrip from './ProgressStrip.jsx'

function presentError(error) {
  return humanizeError(error)
}

function uploadPhaseLabel(phase) {
  if (phase === 'preparing') return 'Checking upload settings...'
  if (phase === 'uploading') return 'Uploading drawing'
  if (phase === 'loading') return 'Loading drawing'
  return 'Extracting drawing'
}

export default function DrawingUploadControl({ policy, policyLoading, busy, phase, error, engine, onEngineChange, onUpload, onCancel, disabled = false }) {
  const inputRef = useRef(null)
  const lastFileRef = useRef(null)
  const accepted = (policy?.accepted || ['.dwg', '.dxf']).join(',')
  const maxMb = policy?.max_bytes ? Math.ceil(policy.max_bytes / 1024 / 1024) : null
  const choose = () => inputRef.current?.click()
  const selected = (event) => {
    const file = event.target.files?.[0]
    if (file && !disabled) {
      lastFileRef.current = file
      onUpload(file)
    }
    event.target.value = ''
  }
  const retryLastFile = () => {
    if (lastFileRef.current && !disabled && !busy) onUpload(lastFileRef.current)
  }
  // The DWG extraction-engine toggle (operator mandate 2026-08-10): plainly
  // visible AT the point of upload, never buried in settings. Rendered from
  // the policy payload so the choices shown always match what the server
  // enforces; hidden only when the server predates the engine field.
  const engines = policy?.dwg_engines
  const localOk = policy?.dwg_local_ok !== false
  const shownError = error ? presentError(error) : null
  return (
    <div className="drawing-upload">
      {Array.isArray(engines) && engines.length > 0 && (
        <div className="drawing-upload-engine" role="radiogroup" aria-label="DWG extraction engine">
          <span className="drawing-upload-engine-label">DWG engine</span>
          <button
            type="button"
            role="radio"
            aria-checked={engine === 'local'}
            className={`chip-act drawing-upload-engine-opt${engine === 'local' ? ' selected' : ''}`}
            disabled={busy || policyLoading || !localOk}
            title={localOk ? 'Convert and read DWG locally with dwg2dxf: no APS cloud call' : 'Local conversion is not available on this deployment'}
            onClick={() => onEngineChange?.('local')}
          >
            Local (APS-free)
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={engine === 'aps'}
            className={`chip-act drawing-upload-engine-opt${engine === 'aps' ? ' selected' : ''}`}
            disabled={busy || policyLoading}
            title="Extract through the APS cloud service (full fidelity, paid run)"
            onClick={() => onEngineChange?.('aps')}
          >
            APS cloud
          </button>
        </div>
      )}
      <input ref={inputRef} type="file" accept={accepted} onChange={selected} aria-label="Drawing file" disabled={disabled} />
      <button type="button" className="chip-act" onClick={choose} disabled={disabled || policyLoading || busy || policy?.enabled === false}>
        {busy ? uploadPhaseLabel(phase) : 'Upload DWG or DXF'}
      </button>
      <ProgressStrip active={Boolean(busy)} phase={uploadPhaseLabel(phase)} onCancel={onCancel} testId="upload-progress" />
      <span className="drawing-upload-note">
        {policyLoading ? 'Checking upload policy' : policy?.sign_in_required === true ? 'Sign in to upload' : policy?.enabled === false ? 'Uploads unavailable' : maxMb ? `${maxMb} MB max` : ''}
      </span>
      {shownError && (
        <span className="drawing-upload-error" role="alert">
          {shownError}
          {lastFileRef.current && !busy && !disabled && (
            <>
              {' '}
              <button type="button" className="chip-act" onClick={retryLastFile}>Retry</button>
            </>
          )}
        </span>
      )}
      {phase === 'ready' && <span className="drawing-upload-ready" role="status">Drawing ready</span>}
    </div>
  )
}
