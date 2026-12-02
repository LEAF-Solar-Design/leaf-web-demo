import { useRef } from 'react'

// The http helper's Error message is the request itself ("GET /api/x -> 404",
// api.js). That is a diagnostic, not a sentence for a stranger on /try, so a
// transport-shaped error renders one fixed line and keeps the raw text in the
// title attribute. The controller's own human messages (file type, size
// limit, extraction failure) are already sentences and pass through as they are.
const TRANSPORT_ERROR = /^(GET|POST|PUT|PATCH|DELETE) \/\S* -> \d{3}$/
const UPLOADS_UNAVAILABLE = 'Uploads are unavailable right now.'

function presentError(error) {
  const raw = String(error)
  return TRANSPORT_ERROR.test(raw) ? { text: UPLOADS_UNAVAILABLE, title: raw } : { text: raw, title: undefined }
}

export default function DrawingUploadControl({ policy, policyLoading, busy, phase, error, engine, onEngineChange, onUpload, onCancel, disabled = false }) {
  const inputRef = useRef(null)
  const accepted = (policy?.accepted || ['.dwg', '.dxf']).join(',')
  const maxMb = policy?.max_bytes ? Math.ceil(policy.max_bytes / 1024 / 1024) : null
  const choose = () => inputRef.current?.click()
  const selected = (event) => {
    const file = event.target.files?.[0]
    if (file && !disabled) onUpload(file)
    event.target.value = ''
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
        {busy ? (phase === 'uploading' ? 'Uploading drawing' : 'Extracting drawing') : 'Upload DWG or DXF'}
      </button>
      {busy && <button type="button" className="tc-bar-chip" onClick={onCancel}>Cancel</button>}
      <span className="drawing-upload-note">
        {policyLoading ? 'Checking upload policy' : policy?.sign_in_required === true ? 'Sign in to upload' : policy?.enabled === false ? 'Uploads unavailable' : maxMb ? `${maxMb} MB max` : ''}
      </span>
      {shownError && <span className="drawing-upload-error" role="alert" title={shownError.title}>{shownError.text}</span>}
      {phase === 'ready' && <span className="drawing-upload-ready" role="status">Drawing ready</span>}
    </div>
  )
}
