import { useState } from 'react'
import { listProjects, manageStudioLibrary } from '../api.js'
import useFieldValidation from '../lib/useFieldValidation.js'

const hostNames = { studio: 'Studio', archicad: 'Archicad', revit: 'Revit', autocad: 'AutoCAD' }
const newRule = () => ({ schema: 'studio.project-standard.v1', project: '', component: '', title: '', rule: '', version: '1.0.0' })

function Standards({ editor, setEditor, templates, onReview }) {
  const { entries, projects, expiry } = editor
  const { register, errors, errorId, summaryText, validateAll, focusFirstInvalid, clearErrors } = useFieldValidation()
  const change = (i, values) => setEditor({ ...editor, entries: entries.map((e, j) => j === i ? { ...e, ...values } : e) })
  const ready = entries.every(e => e.project && templates.some(t => t.ref === e.component) && e.title.trim() && e.rule.trim() &&
    /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(e.version))
  const submit = (event) => {
    event.preventDefault()
    if (!validateAll()) {
      focusFirstInvalid()
      return
    }
    const until = new Date(expiry)
    onReview({ entries, expires_at: until.toISOString(), project_ids: [...new Set(entries.map(e => e.project))] })
  }
  return <form noValidate onSubmit={submit}>
    {summaryText && <p className="field-err" role="alert">{summaryText}</p>}
    {entries.map((entry, i) => <fieldset key={i} className="ca-standard">
      <legend>Standard {i + 1}</legend>
      <label>Project<select
        value={entry.project}
        {...register(`entry-${i}-project`, (v) => (!v ? 'Choose a project.' : null), {
          value: entry.project,
          onChange: e => change(i, { project: e.target.value }),
        })}
      >
        <option value="">Choose a project</option>
        {projects.map(p => <option key={p.project_id} value={p.project_id}>{p.name}</option>)}
      </select></label>
      {errors[`entry-${i}-project`] && <p id={errorId(`entry-${i}-project`)} className="field-err" role="alert">{errors[`entry-${i}-project`]}</p>}
      <label>Component<select
        value={entry.component}
        {...register(`entry-${i}-component`, (v) => (!templates.some(t => t.ref === v) ? 'Choose a component.' : null), {
          value: entry.component,
          onChange: e => change(i, { component: e.target.value }),
        })}
      >
        <option value="">Choose a component</option>
        {templates.map(t => <option key={t.ref} value={t.ref}>{t.title} · {t.ref.split('@')[1]}</option>)}
      </select></label>
      {errors[`entry-${i}-component`] && <p id={errorId(`entry-${i}-component`)} className="field-err" role="alert">{errors[`entry-${i}-component`]}</p>}
      <label>Standard name<input
        maxLength={64}
        value={entry.title}
        {...register(`entry-${i}-title`, (v) => {
          const text = String(v || '').trim()
          if (!text) return 'Enter a standard name.'
          if (text.length > 64) return 'Standard name must be 64 characters or fewer.'
          return null
        }, {
          value: entry.title,
          onChange: e => change(i, { title: e.target.value }),
        })}
      /></label>
      {errors[`entry-${i}-title`] && <p id={errorId(`entry-${i}-title`)} className="field-err" role="alert">{errors[`entry-${i}-title`]}</p>}
      <label>Project rule<textarea
        rows={3}
        maxLength={240}
        value={entry.rule}
        placeholder="Keep a 1 m setback from roof edges."
        {...register(`entry-${i}-rule`, (v) => {
          const text = String(v || '').trim()
          if (!text) return 'Enter a project rule.'
          if (text.length > 240) return 'Project rule must be 240 characters or fewer.'
          return null
        }, {
          value: entry.rule,
          onChange: e => change(i, { rule: e.target.value.replace(/[\r\n\t]/g, ' ') }),
        })}
      /></label>
      {errors[`entry-${i}-rule`] && <p id={errorId(`entry-${i}-rule`)} className="field-err" role="alert">{errors[`entry-${i}-rule`]}</p>}
      <label>Version<input
        value={entry.version}
        {...register(`entry-${i}-version`, (v) => (!/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(String(v || '').trim())
          ? 'Enter a semantic version such as 1.0.0.' : null), {
          value: entry.version,
          onChange: e => change(i, { version: e.target.value }),
        })}
      /></label>
      {errors[`entry-${i}-version`] && <p id={errorId(`entry-${i}-version`)} className="field-err" role="alert">{errors[`entry-${i}-version`]}</p>}
      {entries.length > 1 && <button type="button" className="chip-neutral"
        onClick={() => { clearErrors(); setEditor({ ...editor, entries: entries.filter((_, j) => i !== j) }) }}>Remove standard</button>}
    </fieldset>)}
    <button type="button" className="chip-neutral" disabled={!ready || entries.length >= 256}
      onClick={() => setEditor({ ...editor, entries: [...entries, newRule()] })}>Add another standard</button>
    <label className="ca-expiry">Access expires (local time)<input
      type="datetime-local"
      value={expiry}
      {...register('expiry', (v) => {
        if (!v) return 'Choose an expiration date and time.'
        if (!(new Date(v).getTime() > Date.now())) return 'Choose a future expiration date and time.'
        return null
      }, {
        value: expiry,
        onChange: e => setEditor({ ...editor, expiry: e.target.value }),
      })}
    /></label>
    {errors.expiry && <p id={errorId('expiry')} className="field-err" role="alert">{errors.expiry}</p>}
    <button type="submit" className="btn primary">Review standards</button>
    <button type="button" className="chip-neutral" onClick={() => setEditor(null)}>Discard draft</button>
  </form>
}

export default function PrivateLibrary() {
  const [installed, setInstalled] = useState(undefined)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const [error, setError] = useState('')
  const [review, setReview] = useState(null)
  const [withdraw, setWithdraw] = useState(false)

  const [templates, setTemplates] = useState([])
  const [editor, setEditor] = useState(null)

  async function start() {
    setBusy(true)
    setNote('')
    setError('')
    try {
      const projects = await listProjects()
      if (projects.length) setEditor({ projects, entries: [newRule()], expiry: '' })
      else setError('Create a project before adding standards.')
    } catch { setError('Could not load workspace projects. Try again.') }
    finally { setBusy(false) }
  }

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
      if (command === 'status') setTemplates(result.templates || [])
      if (command === 'publish') setEditor(null)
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
      {!review && !withdraw && <p className="ca-note">Create project guidance or upload a pack. Standards guide the model and grant no drawing access. Leave out credentials and confidential examples.</p>}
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
          {installed && <p role="alert">Replacing this pack removes every previous entry, including standards for other projects.</p>}
          {editor && review.draft.entries.map((entry, i) => <div key={i} className="ca-library-review">
            <strong>{entry.title} · {entry.version}</strong>
            <span>{editor.projects.find(p => p.project_id === entry.project)?.name}</span>
            <span>{templates.find(t => t.ref === entry.component)?.title}</span>
            <span>{entry.component}</span>
            <span>Available in {[...new Set(['studio', ...(templates.find(t => t.ref === entry.component)?.hosts || [])])].map(host => hostNames[host] || host).join(', ')}</span>
            <p>{entry.rule}</p>
          </div>)}
          <details><summary>Projects ({review.draft.project_ids.length})</summary>
            {review.draft.project_ids.map(id => <div key={id}>{id}</div>)}
          </details>
          <details><summary>Review contents</summary>
            <pre style={{ whiteSpace: 'pre-wrap', maxHeight: 160, overflow: 'auto' }}>{JSON.stringify(review.draft.entries, null, 2)}</pre>
          </details>
          <button type="button" className="btn primary" onClick={() => run('publish')}>{installed ? 'Replace current pack' : 'Publish pack'}</button>
          <button type="button" className="chip-neutral" onClick={() => setReview(null)}>{editor ? 'Edit standards' : 'Cancel'}</button>
        </> : editor ? <Standards editor={editor} setEditor={setEditor} templates={templates}
          onReview={draft => run('review', new Blob([JSON.stringify(draft)]))} /> : withdraw ? <>
          <p>Remove the current pack from all its projects?</p>
          <button type="button" className="chip-danger" onClick={() => run('withdraw')}>Confirm withdrawal</button>
          <button type="button" className="chip-neutral" onClick={() => setWithdraw(false)}>Cancel</button>
        </> : <>
          <p>{installed ? 'A pack is installed.' : 'No pack installed.'}</p>
          {templates.length > 0 && <button type="button" className="btn primary" onClick={start}>Create project standards</button>}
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
