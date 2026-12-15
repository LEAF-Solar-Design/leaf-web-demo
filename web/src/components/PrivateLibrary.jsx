import { useState } from 'react'
import { manageStudioLibrary } from '../api.js'

export default function PrivateLibrary() {
  const [installed, setInstalled] = useState(undefined)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const [error, setError] = useState('')
  const [review, setReview] = useState(null)
  const [withdraw, setWithdraw] = useState(false)

  async function run(command, file) {
    if (busy) return
    setBusy(true)
    setNote('')
    setError('')
    setWithdraw(false)
    setReview(null)
    try {
      let raw
      if (command === 'review') {
        if (file.size > 2097152) {
          setError('Choose a JSON pack smaller than 2 MB.')
          return
        }
        raw = await file.text()
      }
      const result = await manageStudioLibrary(command, raw ?? review?.raw,
        command === 'publish' ? review.review : command === 'withdraw' ? installed : undefined)
      if (command === 'review') setReview({ ...result, raw, draft: JSON.parse(raw) })
      if (command === 'publish') setNote('Pack published. Approved projects can use it on their next turn.')
      if (command === 'withdraw') setNote('Pack withdrawn. Private entries are no longer available.')
      setInstalled(command === 'withdraw' ? null : result.installed)
    } catch (e) {
      setInstalled(undefined)
      setError(e.status === 403 ? 'Check workspace ownership and project write access.'
        : e.status === 409 ? 'Check the pack and saved model connection, then review again.'
        : [400, 413].includes(e.status) ? 'Check the JSON format, project list and file size.'
        : 'Could not confirm the current pack. Refresh before trying again.')
    } finally { setBusy(false) }
  }

  return (
    <details className="ca-library"
      onToggle={e => { if (e.currentTarget.open && installed === undefined) run('status') }}>
      <summary style={{ cursor: 'pointer' }}>Private Studio library</summary>
      <div className="ca-library-body">
      {!review && !withdraw && <p className="ca-note">Upload a JSON pack to review which projects and model can use your references. Leave out credentials and confidential examples.</p>}
      {busy && <p role="status">Checking library…</p>}
      {error && <p className="field-err" role="alert">{error}</p>}
      {note && <p role="status">{note}</p>}
      {!busy && installed === undefined && <button type="button" className="chip-neutral" onClick={() => run('status')}>Refresh status</button>}
      {!busy && installed !== undefined && <>
        {review ? <>
          <div className="ca-library-review">
            <strong>{review.entries} {review.entries === 1 ? 'reference' : 'references'} for {review.model}</strong>
            <span>{review.host}</span>
            <span>Expires {new Date(review.draft.expires_at).toLocaleString()}</span>
          </div>
          <details><summary>Projects ({review.draft.project_ids.length})</summary>
            {review.draft.project_ids.map(id => <div key={id}>{id}</div>)}
          </details>
          <details><summary>Review contents</summary>
            <pre style={{ whiteSpace: 'pre-wrap', maxHeight: 160, overflow: 'auto' }}>{JSON.stringify(review.draft.entries, null, 2)}</pre>
          </details>
          <button type="button" className="btn primary" onClick={() => run('publish')}>{installed ? 'Replace current pack' : 'Publish pack'}</button>
          <button type="button" className="chip-neutral" onClick={() => setReview(null)}>Cancel</button>
        </> : withdraw ? <>
          <p>Remove the current pack from all its projects?</p>
          <button type="button" className="chip-danger" onClick={() => run('withdraw')}>Confirm withdrawal</button>
          <button type="button" className="chip-neutral" onClick={() => setWithdraw(false)}>Cancel</button>
        </> : <>
          <p>{installed ? 'A pack is installed.' : 'No pack installed.'}</p>
          <details><summary>Pack format</summary><p className="ca-note">Use project_ids for project UUIDs, expires_at for the UTC expiry and entries for the versioned Studio references.</p></details>
          <label>Choose a pack to review
            <input type="file" accept=".json,application/json" style={{ width: '100%', boxSizing: 'border-box' }}
              onChange={e => { const file = e.target.files?.[0]; if (file) run('review', file) }} />
          </label>
          {installed && <button type="button" className="chip-neutral" onClick={() => setWithdraw(true)}>Withdraw pack</button>}
        </>}
      </>}
      </div>
    </details>
  )
}
