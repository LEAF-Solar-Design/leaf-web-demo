import { useState } from 'react'
import useFieldValidation from '../lib/useFieldValidation.js'

const validateWorkspaceName = (value) => {
  const trimmed = String(value || '').trim()
  if (!trimmed) return 'Enter a workspace name.'
  if (trimmed.length > 120) return 'Workspace name must be 120 characters or fewer.'
  return null
}

export default function WorkspaceBootstrapGate({ busy, error, onCreate }) {
  const [name, setName] = useState('My workspace')
  const { register, errors, errorId, validateAll, focusFirstInvalid } = useFieldValidation()

  const submit = (event) => {
    event.preventDefault()
    if (busy) return
    if (!validateAll()) {
      focusFirstInvalid()
      return
    }
    onCreate(name.trim())
  }

  return (
    <section className="session-gate" aria-labelledby="workspace-bootstrap-title">
      <h3 id="workspace-bootstrap-title">Create your Leaf workspace</h3>
      <p>You are signed in. Create your tenant workspace to become its owner, then link an Anthropic API key.</p>
      <form className="proj-create" onSubmit={submit} noValidate>
        <label>
          Workspace name
          <input
            value={name}
            disabled={busy}
            {...register('name', validateWorkspaceName, {
              value: name,
              onChange: (event) => setName(event.target.value),
            })}
          />
        </label>
        {errors.name && <div id={errorId('name')} className="field-err" role="alert"><span className="dot red" />{errors.name}</div>}
        <button className="btn primary proj-act" type="submit" disabled={busy}>
          {busy ? 'Creating...' : 'Create workspace'}
        </button>
      </form>
      {error && <div className="field-err" role="alert"><span className="dot red" />{error}</div>}
    </section>
  )
}
