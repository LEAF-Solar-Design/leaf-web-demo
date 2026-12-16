import { useEffect, useId, useRef, useState } from 'react'
import { listLinkDevices, requestLinkDetect, setLocalDeviceRoute } from '../api.js'
import { relativeTime } from '../lib/railTime.js'
import useRelativeNow from '../lib/useRelativeNow.js'

const SCAN_POLL_MS = 5000
const SCAN_MAX_MS = 60000
const LOCAL_AI_DOWNLOAD = '/api/locallink/local-ai'

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

// The server error `code` is the text the user sees; a transport failure has none.
function codeText(exc) {
  const code = exc?.body?.code ?? exc?.body?.error?.error_code
  return typeof code === 'string' && code ? code : exc?.status ? `request_failed_${exc.status}` : 'request_failed'
}

function portOf(endpoint) {
  if (endpoint?.port != null && endpoint.port !== '') return String(endpoint.port)
  const url = endpoint?.base_url ?? endpoint?.url ?? endpoint?.address
  const match = typeof url === 'string' ? url.match(/:(\d{2,5})(?:\/|$)/) : null
  return match ? match[1] : null
}

// Endpoint rows come from the device heartbeat. Read them defensively: only the
// model list is contractually typed on the server.
function normalizeEndpoints(raw) {
  if (!Array.isArray(raw)) return []
  return raw.filter((endpoint) => endpoint && typeof endpoint === 'object').map((endpoint, index) => {
    const models = Array.isArray(endpoint.models) ? endpoint.models.filter((m) => typeof m === 'string') : []
    const state = String(endpoint.status ?? endpoint.state ?? '').toLowerCase()
    const running = typeof endpoint.running === 'boolean' ? endpoint.running
      : typeof endpoint.found === 'boolean' ? endpoint.found
        : state ? ['found', 'running', 'ok', 'up'].includes(state) : models.length > 0
    const name = [endpoint.preset_name, endpoint.name, endpoint.preset, endpoint.id].find((v) => typeof v === 'string' && v) || 'Custom'
    return { key: String(index), name, port: portOf(endpoint), models, running }
  })
}

function probeOk(probe) {
  if (!probe || typeof probe !== 'object') return null
  for (const key of ['ok', 'tool_call', 'tool_call_ok', 'tools_ok']) {
    if (typeof probe[key] === 'boolean') return probe[key]
  }
  const state = String(probe.status ?? probe.result ?? '').toLowerCase()
  return state ? state === 'ok' || state === 'pass' || state === 'passed' : null
}

function localAiVersion(device) {
  const modules = Array.isArray(device?.modules) ? device.modules : []
  const module = modules.find((m) => m?.id === 'ai.local')
  return module ? (typeof module.version === 'string' && module.version ? module.version : 'installed') : null
}

// Settings > AI "Use my local model". The page cannot reach localhost, so Scan asks
// the device to detect and the result arrives on its next heartbeat.
export default function LocalModelPanel({ saved, onSaved, onCancel }) {
  const name = useId()
  const now = useRelativeNow()
  const [devices, setDevices] = useState(null)
  const [loadError, setLoadError] = useState(null)
  const [deviceId, setDeviceId] = useState(saved?.device_id ?? null)
  const [epKey, setEpKey] = useState(null)
  const [model, setModel] = useState(saved?.model ?? null)
  const [policy, setPolicy] = useState(saved?.offline_policy === 'credit_model' ? 'credit_model' : 'ask')
  const [scanning, setScanning] = useState(false)
  const [scanNote, setScanNote] = useState(null)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState(null)
  const [note, setNote] = useState(null)
  const live = useRef(true)
  const scanRun = useRef(0)

  useEffect(() => {
    live.current = true
    listLinkDevices().then(
      (result) => { if (live.current) setDevices(Array.isArray(result?.devices) ? result.devices : []) },
      (exc) => { if (live.current) { setDevices([]); setLoadError(codeText(exc)) } },
    )
    return () => { live.current = false; scanRun.current += 1 }
  }, [])

  if (devices === null) return <p className="ca-note" role="status" style={{ paddingLeft: 22 }}>Looking for your computers...</p>

  const usableDevices = devices.filter((d) => d && typeof d.device_id === 'string' && d.revoked !== true)
  if (usableDevices.length === 0) {
    return (
      <div className="ca-model" style={{ display: 'grid', gap: 8, paddingLeft: 22 }}>
        {loadError && <p className="field-err" role="alert">{loadError}</p>}
        <div className="ca-setup">
          <p className="ca-copy">LocalLink is not on this account&apos;s computers yet.</p>
          <p className="ca-copy">It is the same small app CADbridge uses. If CADbridge is installed, this only adds the LLMBridge module.</p>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <a className="btn ca-act" href={LOCAL_AI_DOWNLOAD}>Download Local AI for Windows</a>
            <span className="ca-note">macOS (soon)</span>
          </div>
        </div>
        <p className="ca-note">Local turns are free on every plan. They still appear in Usage.</p>
      </div>
    )
  }

  const device = usableDevices.find((d) => d.device_id === deviceId)
    || usableDevices.find((d) => d.online === true) || usableDevices[0]
  const endpoints = normalizeEndpoints(device.endpoints)
  const usable = endpoints.filter((e) => e.running && e.models.length > 0)
  const chosen = usable.find((e) => e.key === epKey) || usable.find((e) => model && e.models.includes(model)) || usable[0] || null
  const modelValue = chosen ? (model && chosen.models.includes(model) ? model : chosen.models[0]) : ''
  const version = localAiVersion(device)
  const ok = probeOk(device.tool_call_probe)
  const lastSeen = device.last_seen ? Date.parse(device.last_seen) : NaN

  const refresh = async () => {
    const result = await listLinkDevices()
    if (live.current && Array.isArray(result?.devices)) setDevices(result.devices)
    return Array.isArray(result?.devices) ? result.devices : []
  }

  const scan = async () => {
    if (scanning) return
    const run = ++scanRun.current
    const before = JSON.stringify(device.endpoints ?? null)
    setScanning(true)
    setScanNote(null)
    setSaveError(null)
    try {
      await requestLinkDetect(device.device_id)
      const started = Date.now()
      let received = false
      while (live.current && run === scanRun.current && Date.now() - started < SCAN_MAX_MS) {
        await sleep(SCAN_POLL_MS)
        if (!live.current || run !== scanRun.current) return
        const list = await refresh()
        const row = list.find((d) => d.device_id === device.device_id)
        if (row && JSON.stringify(row.endpoints ?? null) !== before) { received = true; break }
      }
      if (live.current && run === scanRun.current) {
        setScanNote(received ? 'Scan result received.' : 'No new result yet. Is the computer on, and is LocalLink running?')
      }
    } catch (exc) {
      if (live.current && run === scanRun.current) setSaveError(codeText(exc))
    } finally {
      if (live.current && run === scanRun.current) setScanning(false)
    }
  }

  const save = async () => {
    if (saving || !modelValue) return
    setSaving(true)
    setNote(null)
    setSaveError(null)
    try {
      const result = await setLocalDeviceRoute({
        deviceId: device.device_id, model: modelValue, label: device.label || 'My computer', offlinePolicy: policy,
      })
      onSaved?.(result, { device_id: device.device_id, model: modelValue, label: device.label || 'My computer', offline_policy: policy })
      if (live.current) setNote('Takes effect on your next message.')
    } catch (exc) {
      if (live.current) setSaveError(codeText(exc))
    } finally { if (live.current) setSaving(false) }
  }

  const cancel = () => {
    setDeviceId(saved?.device_id ?? null)
    setEpKey(null)
    setModel(saved?.model ?? null)
    setPolicy(saved?.offline_policy === 'credit_model' ? 'credit_model' : 'ask')
    setSaveError(null)
    setNote(null)
    onCancel?.()
  }

  return (
    <div className="ca-model" style={{ display: 'grid', gap: 8, paddingLeft: 22 }}>
      {loadError && <p className="field-err" role="alert">{loadError}</p>}
      <label className="ca-field">
        LocalLink on
        <select value={device.device_id} disabled={saving || scanning} onChange={(e) => { setDeviceId(e.target.value); setEpKey(null); setModel(null) }}>
          {usableDevices.map((d) => <option key={d.device_id} value={d.device_id}>{d.label || d.device_id}</option>)}
        </select>
      </label>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <span className="ca-note" style={{ border: '1px solid currentColor', borderRadius: 12, padding: '1px 7px', whiteSpace: 'nowrap' }}>
          {version ? `LLMBridge module ${version}` : 'LLMBridge module not installed'}
        </span>
        <span className={`ca-state ${device.online === true ? 'on' : ''}`}>{device.online === true ? 'online' : 'offline'}</span>
        {Number.isFinite(lastSeen) && <span className="ca-note">last seen {relativeTime(lastSeen, now)}</span>}
      </div>

      <div className="ca-kindline">1. Detect</div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <button type="button" className="chip-neutral" onClick={scan} disabled={scanning || saving}>
          {scanning ? 'Scanning...' : 'Scan this computer'}
        </button>
        {scanning && <span className="ca-note" role="status">Waiting for the computer to report. This can take up to a minute.</span>}
      </div>
      {scanNote && <p className="ca-note" role="status">{scanNote}</p>}
      {endpoints.length === 0 && <p className="ca-note">No local model servers reported yet. Scan this computer.</p>}
      {endpoints.map((e) => (
        <div key={e.key} className="ca-note" style={{ display: 'flex', gap: 10 }}>
          <span style={{ minWidth: 90 }}>{e.name}</span>
          <span>127.0.0.1{e.port ? `:${e.port}` : ''}</span>
          <span>{e.running ? `found ${e.models.length} ${e.models.length === 1 ? 'model' : 'models'}` : 'not running'}</span>
        </div>
      ))}

      <div className="ca-kindline">2. Pick</div>
      {!chosen && <p className="ca-note">Scan this computer to find a model.</p>}
      {chosen && (
        <>
          {usable.length > 1 && (
            <label className="ca-field">
              Server
              <select value={chosen.key} disabled={saving} onChange={(e) => { setEpKey(e.target.value); setModel(null) }}>
                {usable.map((e) => <option key={e.key} value={e.key}>{e.name}{e.port ? ` 127.0.0.1:${e.port}` : ''}</option>)}
              </select>
            </label>
          )}
          <label className="ca-field">
            Model
            <select value={modelValue} disabled={saving} onChange={(e) => setModel(e.target.value)}>
              {chosen.models.map((id) => <option key={id} value={id}>{id}</option>)}
            </select>
          </label>
        </>
      )}

      <div className="ca-kindline">3. Test</div>
      <p className={`ca-note${ok === false ? ' field-err' : ''}`} role="status">
        {ok === true ? 'Tool call ok (needed for CAD actions)'
          : ok === false ? 'Tool call failed: chat only'
            : 'No test result from this computer yet.'}
      </p>

      <div role="radiogroup" aria-label="If my computer is offline" style={{ display: 'grid', gap: 4 }}>
        <div className="ca-kindline">If my computer is offline</div>
        <label className="ca-field" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <input type="radio" name={name} value="ask" checked={policy === 'ask'} disabled={saving} onChange={() => setPolicy('ask')} />
          <span>Stop and ask me</span>
        </label>
        <label className="ca-field" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <input type="radio" name={name} value="credit_model" checked={policy === 'credit_model'} disabled={saving} onChange={() => setPolicy('credit_model')} />
          <span>Use the credit model for that turn</span>
        </label>
      </div>

      <p className="ca-note">Local turns are free on every plan. They still appear in Usage.</p>
      <div style={{ display: 'flex', gap: 8 }}>
        <button type="button" className="chip-neutral" onClick={cancel} disabled={saving}>Cancel</button>
        <button type="button" className="chip-neutral" onClick={save} disabled={saving || !modelValue}>Save</button>
      </div>
      {note && <p className="ca-note" role="status">{note}</p>}
      {saveError && <p className="field-err" role="alert">{saveError}</p>}
    </div>
  )
}
