import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { approveIntegrationCall, getJob, onJobApprovalChange, resumeJob } from '../api.js'
import { readActiveScope } from '../auth/activeScope.js'

const hex = value => typeof value === 'string' && /^[a-f0-9]{64}$/i.test(value)
const name = (value, max) => typeof value === 'string' && value.length <= max && /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(value)
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value)

const privateText = /\/\/|www\.|\b(?:data|file|mailto|javascript):|\bx-[a-z0-9-]+:|authorization|cookie|header|password|passwd|credential|secret|api[-_ ]?key|token|private[-_ ]?key|\b(?:bearer|basic)\s+|\b(?:sk-|ghp_|AKIA|eyJ)[\w.-]{8,}|-----BEGIN|[\u202a-\u202e\u2066-\u2069]/i
function safe(value, depth = 0) {
  if (depth > 32) return false
  if (typeof value === 'string') return !privateText.test(value)
  if (typeof value === 'number') return Number.isFinite(value) && Math.abs(value) <= Number.MAX_SAFE_INTEGER
  if (value && typeof value === 'object') return Object.entries(value).every(([key, part]) =>
    !/^(?:url|uri|endpoint|host|x-.*|content-type|user-agent|referer|proxy-authorization|__proto__|constructor|prototype)$/i.test(key)
    && !privateText.test(key) && safe(part, depth + 1))
  return value === null || typeof value === 'boolean'
}

function inspect(approval) {
  const { approval_id, argument_digest, effect, integration, tool_id, expires_at, arguments: args } = approval || {}
  if (typeof approval_id !== 'string' || !/^[a-zA-Z0-9_:-]{1,256}$/.test(approval_id) || !hex(argument_digest)
    || !name(integration?.slug, 44) || typeof integration.label !== 'string' || !integration.label.trim()
    || integration.label.length > 80 || !name(tool_id, 64) || tool_id === 'catalog'
    || !['external_read', 'external_write'].includes(effect) || !object(args)) return null
  const expiry = Number.isSafeInteger(expires_at) ? expires_at * 1000
    : typeof expires_at === 'string' && expires_at.length <= 64 && /^\d{4}-\d\d-\d\dT.*(Z|[+-]\d\d:\d\d)$/.test(expires_at)
      ? Date.parse(expires_at) : NaN
  if (!Number.isFinite(expiry) || expiry > 8640000000000000) return null
  try {
    const encoder = new TextEncoder()
    if (encoder.encode(JSON.stringify(args)).length > 65536) return null
    if (!safe(args) || !safe(integration.label) || !safe(integration.slug) || !safe(tool_id)
      || ['vm-ssh', 'desktop-control', 'browser-session', 'cadwalk-elevate', 'mcp-portal'].includes(integration.slug)) return null
    const pretty = JSON.stringify(args, null, 2)
    if (pretty.length > 262144) return null
    return { approval_id, argument_digest, integration, effect, tool_id, expiry, pretty }
  } catch { return null }
}

function Decision({ details, approve, onApproved, onDenied, current }) {
  const { approval_id, argument_digest, integration, effect, tool_id, expiry, pretty } = details
  const [now, setNow] = useState(Date.now)
  const [phase, setPhase] = useState('pending')
  const [receipt, setReceipt] = useState(null)
  const locked = useRef(false)
  const live = useRef(false)
  useLayoutEffect(() => {
    live.current = true
    return () => { live.current = false }
  }, [])
  const remaining = Math.max(0, Math.ceil((expiry - now) / 1000))
  const ticking = phase === 'pending' && remaining > 0
  useEffect(() => {
    if (!ticking) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [ticking])

  async function complete(result) {
    if (!live.current || !current()) return
    setPhase('resuming')
    try {
      await onApproved?.(result)
      if (live.current) setPhase('done')
    } catch {
      if (live.current) {
        locked.current = false
        setPhase('retry')
      }
    }
  }

  async function decide(allow) {
    if (locked.current || !current() || !ticking || Date.now() >= expiry) return
    locked.current = true
    if (!allow) {
      setPhase('denied')
      onDenied?.()
      return
    }
    setPhase('sending')
    try {
      const result = await approve(approval_id, argument_digest)
      if (!live.current || !current()) return
      if (result?.status !== 'completed' || !hex(result.receipt_id)) throw new Error()
      const safe = { status: 'completed', receipt_id: result.receipt_id }
      setReceipt(safe)
      await complete(safe)
    } catch (error) {
      if (live.current) setPhase(error?.status === 409 ? 'consumed' : 'unknown')
    }
  }

  return <section className="integration-sheet integration-decision" aria-label="Integration approval">
    <h2>{integration.label} ({integration.slug})</h2>
    <strong>{tool_id} · {effect}</strong>
    <pre>{pretty}</pre>
    {phase === 'pending' && <p>{remaining ? 'Expires in ' + remaining + 's' : 'Expired'}</p>}
    {['pending', 'sending'].includes(phase) && <div className="integration-actions">
      <button disabled={!ticking} onClick={() => decide(true)}>{phase === 'sending' ? 'Approving...' : 'Approve'}</button>
      <button disabled={!ticking} onClick={() => decide(false)}>Deny</button>
    </div>}
    {phase === 'denied' && <p>Declined here. The request will expire.</p>}
    {phase === 'consumed' && <p role="alert">Already consumed. Check the operation for its result.</p>}
    {phase === 'unknown' && <p role="alert">Could not verify execution. Check the operation before taking further action.</p>}
    {receipt && <p role="status">Completed. Receipt <code>{receipt.receipt_id}</code></p>}
    {phase === 'retry' && <button onClick={() => {
      if (locked.current) return
      locked.current = true
      void complete(receipt)
    }}>Retry resume</button>}
  </section>
}

export default function IntegrationApprovalCard({ approval, approve = approveIntegrationCall, current = () => true, ...callbacks }) {
  const details = useMemo(() => inspect(approval), [approval])
  if (!details) return <p className="integration-sheet" role="alert">Invalid approval details. Execution blocked.</p>
  return <Decision key={details.approval_id} details={details} approve={approve} current={current} {...callbacks} />
}

// Mounted only while this job is paused. The existing subscription owns polling.
export function JobIntegrationApproval({ jobId, account, workspace }) {
  const [pending, setPending] = useState(null)
  const [failed, setFailed] = useState(false)
  const [revision, setRevision] = useState(0)
  const mounted = useRef(false)
  const completedId = useRef(null)
  const current = () => !!account && !!workspace && readActiveScope() === account && mounted.current
  useEffect(() => onJobApprovalChange((id, next) => {
    if (id === jobId && completedId.current && next !== completedId.current && current()) {
      completedId.current = null
      setRevision(n => n + 1)
    }
  }), [jobId, account, workspace])

  useLayoutEffect(() => {
    let active = true
    if (!account || !workspace || readActiveScope() !== account) return
    mounted.current = true
    setFailed(false)
    getJob(jobId, { approvalOnly: true }).then(record => {
      if (!active || !current()) return
      if (record?.job_id !== jobId || (record.tenant_id != null && record.tenant_id !== workspace)) throw new Error()
      if (record.status !== 'approval_required') {
        if (!pending) throw new Error()
        return
      }
      if (!record.pending_approval) throw new Error()
      if (record.pending_approval.approval_id !== completedId.current) completedId.current = null
      setPending(previous => previous && previous.approval_id === record.pending_approval.approval_id
        ? previous : record.pending_approval)
    }).catch(() => { if (active && current()) setFailed(true) })
    return () => { active = false; mounted.current = false }
  }, [jobId, account, workspace, revision])

  return <>
    {failed && <button className="integration-reload" onClick={() => setRevision(n => n + 1)}>Reload approval details</button>}
    {pending && <IntegrationApprovalCard approval={pending} current={current} onApproved={async () => {
      if (!current()) return
      await resumeJob(jobId)
      if (current()) {
        completedId.current = pending.approval_id
        setRevision(n => n + 1)
      }
    }} />}
  </>
}
