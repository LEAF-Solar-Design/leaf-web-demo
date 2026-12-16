import React, { useEffect, useLayoutEffect, useRef, useState } from 'react'
import useWorkspaceIntegrations from '../useWorkspaceIntegrations.js'
import InlineConfirm, { useInlineConfirm } from './InlineConfirm.jsx'

const methods = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']
const canonical = /^[a-z0-9]+(?:-[a-z0-9]+)*$/
const kinds = { rest_api: 'REST API', mcp_remote: 'Remote MCP Server' }
const bytes = value => new TextEncoder().encode(JSON.stringify(value)).length

function endpoint(fieldset, seen) {
  const read = name => fieldset.elements.namedItem(name).value.trim()
  const tool_id = read('tool')
  const method = read('method')
  const path = read('path')
  const description = read('description')
  if (!canonical.test(tool_id) || tool_id.length > 64 || tool_id === 'catalog' || seen.has(tool_id)
    || !methods.includes(method) || !/^\/(?!\/)[^\\?#\s]*$/.test(path) || path.length > 2048
    || /(?:^|\/)\.{1,2}(?:\/|$)|%(?:2f|5c|2e)/i.test(path) || description.length > 400) throw new Error()
  seen.add(tool_id)
  const result = { tool_id, method, path, description }
  if (read('schema')) {
    const schema = JSON.parse(read('schema'))
    if (schema?.type !== 'object' || bytes(schema) > 2048) throw new Error()
    result.input_schema = schema
  }
  return result
}

// Open synchronously for popup blockers, detach the opener before navigation.
async function authorize(request) {
  let popup
  try {
    popup = window.open('about:blank', '_blank')
    if (popup) popup.opener = null
    const result = await request()
    const url = typeof result === 'string' ? result : result?.authorize_url
    if (!url || !popup || popup.closed) {
      popup?.close()
      return result ? 'Allow popups and select Connect.' : ''
    }
    popup.location.replace(url)
    return ''
  } catch {
    popup?.close()
    return 'Could not open authorization. Select Connect to retry.'
  }
}

function AddIntegration({ model, finish }) {
  const [kind, setKind] = useState('rest_api')
  const [auth, setAuth] = useState('api_key')
  const [slug, setSlug] = useState('')
  const edited = useRef(false)
  const password = useRef(null)
  const [fields, setFields] = useState([0])
  const counter = useRef(0)
  const [invalid, setInvalid] = useState(false)
  const rest = kind === 'rest_api'
  const credential = auth === 'api_key' || auth === 'bearer'
  const clear = () => { if (password.current) password.current.value = '' }
  useLayoutEffect(() => clear, [])

  function submit(event) {
    event.preventDefault()
    const form = event.currentTarget
    const secret = password.current?.value
    clear()
    model.clearError()
    setInvalid(false)
    try {
      const label = form.elements.namedItem('label').value.trim()
      const address = form.elements.namedItem('address').value.trim()
      const url = new URL(address)
      if (!label || label.length > 80 || !canonical.test(slug) || slug.length > 44
        || !/^https:\/\//i.test(address) || address.length > 2048 || /[\\\s?#]/.test(address)
        || url.username || url.password || (credential && (!secret?.trim() || /[\r\n]/.test(secret)))) throw new Error()
      const payload = { kind, label, slug, auth: { type: auth } }
      if (credential) payload.auth.secret = secret
      if (rest) {
        if (auth === 'api_key') payload.auth.header_name = 'X-API-Key'
        payload.base_url = address
        const seen = new Set()
        payload.endpoints = Array.from(form.querySelectorAll('fieldset'), field => endpoint(field, seen))
        if (!payload.endpoints.length || payload.endpoints.length > 20) throw new Error()
      } else payload.url = address
      if (bytes(payload) > 65536) throw new Error()
      const create = () => model.create(payload).then(result => {
        if (result) finish()
        return result
      })
      if (auth === 'oauth2') void authorize(create).then(message => { if (message) finish(message) })
      else void create()
    } catch { setInvalid(true) }
  }

  return <form onSubmit={submit} autoComplete="off" noValidate>
    <label>Connector<select value={kind} onChange={e => {
      clear()
      setKind(e.target.value)
      setAuth(e.target.value === 'rest_api' ? 'api_key' : 'oauth2')
      setFields([0])
    }}>{Object.entries(kinds).map(([id, title]) => <option key={id} value={id}>{title}</option>)}</select></label>
    <label>Label<input name="label" maxLength={80} placeholder="Company ERP" onChange={e => {
      if (!edited.current) setSlug(e.target.value.toLowerCase().replace(/[^a-z0-9]+/g, '-').slice(0, 44).replace(/^-|-$/g, ''))
    }} /></label>
    <label>Slug<input value={slug} maxLength={44} placeholder="company-erp"
      onChange={e => { edited.current = true; setSlug(e.target.value) }} /></label>
    <small>Use lowercase letters, digits and single hyphens.</small>
    <label>{rest ? 'Base URL' : 'Server URL'}<input key={kind} type="url" name="address" maxLength={2048}
      placeholder={rest ? 'https://modules.example.com' : 'https://cad.example.com/mcp'} /></label>
    <label>Authentication<select value={auth} onChange={e => { clear(); setAuth(e.target.value) }}>
      {!rest && <option value="oauth2">OAuth 2.1</option>}
      <option value="api_key">{rest ? 'X-API-Key' : 'API key'}</option>
      <option value="bearer">Bearer</option>
      {!rest && <option value="none">None</option>}
    </select></label>
    {credential && <label>Secret<input type="password" ref={password} autoComplete="new-password" maxLength={65536} /></label>}
    {rest && fields.map((id, index) => <fieldset key={id}>
      <legend>Endpoint {index + 1}</legend>
      <label>Tool ID<input name="tool" maxLength={64} placeholder="get-module-spec" /></label>
      <label>Method<select name="method">{methods.map(m => <option key={m}>{m}</option>)}</select></label>
      <label>Path<input name="path" placeholder="/modules/{sku}" maxLength={2048} /></label>
      <label>Description<input name="description" maxLength={400} placeholder="Look up panel dimensions" /></label>
      <label>Input schema (optional)<textarea name="schema" maxLength={2048} placeholder='{"type":"object"}' /></label>
      {fields.length > 1 && <button type="button" onClick={() => setFields(fields.filter(k => k !== id))}>Remove endpoint</button>}
    </fieldset>)}
    {rest && fields.length < 20 && <button type="button" onClick={() => setFields([...fields, ++counter.current])}>Add endpoint</button>}
    {invalid && <p role="alert">Check the label, slug, HTTPS address and credentials. Use unique tool IDs, relative paths and object schemas.</p>}
    <div className="integration-actions">
      <button type="submit" disabled={model.creating}>{model.creating ? 'Saving...' : 'Save integration'}</button>
      <button type="button" onClick={() => { clear(); finish() }}>Cancel</button>
    </div>
  </form>
}

function WorkspacePanel({ onClose, ...props }) {
  const model = useWorkspaceIntegrations(props)
  const removal = useInlineConfirm()
  const [adding, setAdding] = useState(false)
  const [notice, setNotice] = useState('')
  const panel = useRef(null)
  useLayoutEffect(() => {
    const trigger = document.activeElement
    panel.current.focus()
    return () => trigger?.focus()
  }, [])
  const toolCount = model.integrations.reduce((sum, row) => sum + row.tool_count, 0)
  const pending = model.integrations.some(row => row.auth_type === 'oauth2' && row.state === 'pending')
  useEffect(() => {
    if (!pending) return
    window.addEventListener('focus', model.refresh)
    return () => window.removeEventListener('focus', model.refresh)
  }, [pending, model.refresh])

  return <section id="workspace-integrations" className="integration-sheet" ref={panel} tabIndex={-1}
    aria-label="Workspace integrations" onKeyDown={e => { if (e.key === 'Escape') onClose() }}>
    <div className="integration-actions"><h2>Integrations</h2>
      <button onClick={onClose}>Close</button>
    </div>
    {adding && model.owner ? <AddIntegration model={model} finish={(message = '') => {
      setAdding(false)
      setNotice(message)
    }} /> : <>
      <div className="integration-actions">
        {model.owner && <button disabled={!model.loaded || model.integrations.length >= model.limit}
          onClick={() => { removal.close(); model.clearError(); setNotice(''); setAdding(true) }}>Add integration</button>}
        <button disabled={model.loading} onClick={model.refresh}>{model.loading ? 'Refreshing...' : 'Refresh'}</button>
      </div>
      {model.loaded && model.integrations.length > 0 && <p role="status">
        {model.integrations.filter(row => row.state === 'connected').length} of {model.integrations.length} connected
        {' · '}{toolCount} {toolCount === 1 ? 'tool' : 'tools'} listed
      </p>}
      {model.loaded && !model.integrations.length && <p>No integrations yet. Connect your module database or CAD server for plugins to use.</p>}
      {notice && <p role="status">{notice}</p>}
      {model.integrations.map(row => <article key={row.id}>
        <div className="integration-actions"><strong>{row.label}</strong>
          <span>{kinds[row.kind]}</span><span data-state={row.state}>{row.state}</span>
        </div>
        <button onClick={async () => {
          try { await navigator.clipboard.writeText(row.slug); setNotice('Slug copied.') }
          catch { setNotice('Select the slug to copy it.') }
        }}>Copy <code>{row.slug}</code></button>
        <div>{row.host} {row.last4 && '****' + row.last4}</div>
        <div>{row.last_used_at
          ? <>Last used <time dateTime={row.last_used_at}>{new Date(row.last_used_at).toLocaleString()}</time></>
          : 'No recorded use'}</div>
        {row.tool_count ? <details>
          <summary>{row.tool_count} {row.tool_count === 1 ? 'tool' : 'tools'} · {row.label}</summary>
          <ul>{row.tools.map(tool => <li key={tool.tool_id}>
            <code>{tool.tool_id}</code> · {tool.effect === 'external_write' ? 'External write' : tool.effect === 'external_read' ? 'External read' : 'Read'}
            {tool.description && <p>{tool.description}</p>}
          </li>)}</ul>
        </details> : <p>No tools listed</p>}
        {model.owner && <fieldset disabled={!!model.busyIds[row.id]}>
          <label><input type="checkbox" checked={row.require_approval_for_reads}
            onChange={e => model.toggleApprovalForReads(row.id, e.target.checked)} /> Require approval for reads</label>
          <div className="integration-actions">
            {row.auth_type === 'oauth2' && row.state !== 'connected' &&
              <button onClick={() => authorize(() => model.connect(row.id)).then(setNotice)}>Connect</button>}
            <button onClick={() => model.test(row.id)}>Sync / Test</button>
            {removal.confirmingId === row.id ? (
              <InlineConfirm
                question={`Remove ${row.slug} from this workspace? Plugins will lose access.`}
                confirmLabel="Remove"
                busy={!!model.busyIds[row.id]}
                onCancel={removal.cancel}
                onConfirm={() => { removal.close(); model.remove(row.id) }}
              />
            ) : (
              <button ref={removal.triggerRef(row.id)} onClick={() => removal.open(row.id)}>Remove</button>
            )}
          </div>
        </fieldset>}
      </article>)}
    </>}
    {model.error && <p role="alert">{model.error}</p>}
  </section>
}

export default function IntegrationsPanel(props) {
  if (!props.enabled || !props.account || !props.workspace) return null
  return <WorkspacePanel key={JSON.stringify([props.account, props.workspace, props.entitled])} {...props} />
}
