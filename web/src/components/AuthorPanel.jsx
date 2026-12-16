import { notYetAvailable } from '../site/studioAvailability.js'
import { useEffect, useRef, useState } from 'react'
import { errorActorLabel, errorPresentation } from '../errorPresentation.js'
import { humanizeError } from '../errorHumanize.js'
import { authorTool } from '../api'
import StagedSourceDownload from './StagedSourceDownload.jsx'
import ProgressStrip from './ProgressStrip.jsx'
import ProviderLimit, { limitMessage, providerFailure } from './ProviderLimit.jsx'
import { authorStartFailureOf } from '../controllers/useAuthorStageController.js'
import { isSecretRefused } from '../lib/secretGuardTransport.js'
import { finiteOrNull, orDash, usageCostLabel } from '../usage.js'

// "Author a tool" — a text description -> POST /api/author -> a generated
// tool card + code preview, added to the tool list so it's immediately
// runnable (CONTRACT §4 /api/author, §6 item 4).
//
// Real authoring runs an agent and takes ~1–2 min, so Generate becomes a calm
// long-running state: plain ticking text ("Authoring with the agent · 34s"),
// NO spinner. On success we surface PROVENANCE — authored-by-agent vs templated,
// derived from the response `source` (sibling contract: top-level
// "harness"|"template"), with an honest "agent unavailable — templated fallback"
// when the harness was configured but unreachable — plus any advisory
// static-scan flags as calm amber square-dot states, and an NT2 toast so a
// completion after minutes of waiting is never invisible.
//
// `seed` (+ `seedSignal`) is the build-lane hook: when the nl-prompt router
// classifies a prompt as lane:"build", App prefills this description here so the
// author flow opens ready to generate. seedSignal bumps on each route so the
// same text can be re-seeded.
const EXAMPLES = [
  'count panels within 24in of the roof edge',
  'measure the total area of all panels',
  'select everything on the Panel Groups layer',
]

// Derive the honest provenance from the /api/author response. The sibling
// contract adds top-level `source` + `static_scan`; until it lands we fall back
// to the signals the current backend already emits (a preview fallback marker +
// tool.provenance.static_scan), so this reads correctly either way.
function readProvenance(res) {
  const preview = res?.preview || ''
  // The templated-fallback marker the backend prepends when the harness was
  // configured but unreachable — the honest "agent unavailable" signal.
  const fallback = /\[harness unreachable|templated fallback/i.test(preview) || res?.fallback === true
  const source = res?.source || null
  // Agent-authored ONLY when the server says source:"harness" and it wasn't a fallback.
  const agent = source === 'harness' && !fallback
  const scan = Array.isArray(res?.static_scan)
    ? res.static_scan
    : (res?.tool?.provenance?.static_scan || [])
  return { source, agent, fallback, scan }
}

// Widget-card spec: an authored (sandboxed) card carries a mono provenance line
// (run · sha · grants · reviewer) — built only from fields that actually exist
// on the response / tool.provenance, absent-safe.
function authoredProvLine(res) {
  const p = res?.tool?.provenance || {}
  const parts = []
  // Author + created lead the block — the two fields the runbook tells the
  // presenter to point at. Absent-safe, so a live response that omits them is
  // rendered exactly as before.
  if (p.author) parts.push(`author ${p.author}`)
  if (p.created) {
    const t = new Date(p.created)
    if (!Number.isNaN(t.getTime())) parts.push(`created ${t.toLocaleTimeString()}`)
  }
  const run = res?.run_id || p.run_id || p.session_id
  if (run) parts.push(`run ${String(run).slice(0, 12)}`)
  const sha = p.sha256 || p.sha || res?.sha256
  if (sha) parts.push(String(sha).slice(0, 12))
  if (p.grants !== undefined && p.grants !== null) {
    const grants = Array.isArray(p.grants) ? (p.grants.length ? p.grants.join(' ') : 'none') : String(p.grants)
    parts.push(`grants ${grants}`)
  }
  if (p.reviewer !== undefined) parts.push(`reviewer ${p.reviewer || 'not set'}`)
  // The params parsed out of the sentence (e.g. `distance_in: 18`) — the proof
  // the description was actually understood. Capped so a many-param live tool
  // can't run the line long; absent-safe for tools with no defaults.
  const props = res?.tool?.params?.properties || {}
  for (const [k, v] of Object.entries(props).slice(0, 3)) {
    if (v && v.default !== undefined && v.default !== '') parts.push(`${k}: ${v.default}`)
  }
  return parts.length ? parts.join(' · ') : null
}

// Calm authoring telemetry chip (3A). The /api/author response OPTIONALLY carries
// `telemetry` on a REAL agent build only — { turns, input_tokens, output_tokens,
// total_cost_usd, models[] }. It is ABSENT for template + fallback authoring, so
// this renders nothing unless genuine agent metrics are present (absent-safe). No
// alarm, no spinner — a quiet receipt of what the agent actually did.
function TelemetryChip({ telemetry }) {
  if (!telemetry || typeof telemetry !== 'object') return null
  const turns = Number(telemetry.turns)
  const tokenCounts = [telemetry.input_tokens, telemetry.output_tokens].map(finiteOrNull).filter((n) => n !== null)
  const tokens = tokenCounts.length ? tokenCounts.reduce((sum, n) => sum + n, 0) : null
  const cost = usageCostLabel(tokens, telemetry.total_cost_usd)
  const model = Array.isArray(telemetry.models) && telemetry.models.length ? telemetry.models[0] : null
  const parts = ['agent']
  if (Number.isFinite(turns)) parts.push(`${turns} turn${turns === 1 ? '' : 's'}`)
  if (cost !== orDash(null)) parts.push(cost)
  if (model) parts.push(model)
  // Nothing beyond the bare "agent" tag -> stay silent (absent-safe).
  if (parts.length <= 1) return null
  const inT = Number(telemetry.input_tokens)
  const outT = Number(telemetry.output_tokens)
  const tokTitle = (Number.isFinite(inT) || Number.isFinite(outT))
    ? `tokens · in ${Number.isFinite(inT) ? inT.toLocaleString() : 'unknown'} · out ${Number.isFinite(outT) ? outT.toLocaleString() : 'unknown'}`
    : 'authoring-agent telemetry'
  return (
    <span className="telemetry-chip" role="status" title={tokTitle}>
      {parts.join(' · ')}
    </span>
  )
}

// Provenance status: dot + sentence-case word, never a pill. Hollow = authored
// but not in play as reviewed/trusted; amber square = the honest fallback
// advisory.
function ProvenanceStatus({ prov }) {
  if (prov.fallback) {
    return (
      <span className="tier-status advisory">
        <span className="dot square" aria-hidden="true" />
        Agent unavailable, templated fallback
      </span>
    )
  }
  if (prov.agent) {
    return (
      <span className="tier-status sandboxed">
        <span className="dot hollow" aria-hidden="true" />
        Authored by agent
      </span>
    )
  }
  return (
    <span className="tier-status sandboxed">
      <span className="dot hollow" aria-hidden="true" />
      Templated
    </span>
  )
}

// The calm authoring gate (CONCERN 2). Shown when the tenant has no linked Claude
// account — proactively (notLinked) or reactively (a grant-required rejection).
// It is a NUDGE, never a red failure: templated authoring stays fully usable, so
// the copy points at the Claude account panel without blocking the Generate flow.
// The gate's own ::before square dot carries the advisory — no label chip.
function AuthorGate({ onLinkClaude }) {
  return (
    <div className="author-gate" role="status">
      <div className="author-gate-body">
        <b>Link your Claude account to author with the agent.</b>{' '}
        Templated authoring still works below without it. Linking an Anthropic API key lets the
        real agent write richer tools.
        {onLinkClaude && (
          <div className="author-gate-act">
            <button className="chip-act" onClick={onLinkClaude}>Link API key</button>
          </div>
        )}
      </div>
    </div>
  )
}

// The REAL build-entitlement gate. Unlike the Claude-account nudge above, this is
// a plan boundary ENFORCED server-side (POST /api/author returns 403 when the
// tier lacks `build`) — so authoring is genuinely unavailable here (Generate is
// disabled), stated in plain words with no fake enforcement claim.
function BuildGate() {
  return (
    <div className="author-gate" role="status">
      <div className="author-gate-body">
        <b>Your plan doesn’t include tool authoring. Upgrade to build.</b>{' '}
        Authoring new tools is a build-lane capability enforced on Leaf. Upgrade your plan to
        generate tools with the agent.
      </div>
    </div>
  )
}

// The daily authoring cap (POST /api/author returns 429 once the tenant has spent
// its authoring attempts for the UTC day). Like BuildGate this is a plan boundary
// enforced server-side, not a failure — so it is stated calmly and says when it
// lifts. The counts come from the server envelope; absent counts just drop out.
function QuotaGate({ limit, used, resetAt }) {
  const counts = Number.isFinite(limit) && Number.isFinite(used) ? ` (${used}/${limit})` : ''
  return (
    <div className="author-gate" role="status">
      <div className="author-gate-body">
        <b>You’ve used your tool authoring for today{counts}.</b>{' '}
        {limitMessage('Studio', { reset_at: resetAt })}
      </div>
    </div>
  )
}

// B2: the authoring agent's harness/broker was unreachable (a 502 / 503 / 504 or
// an explicit BROKER_UNREACHABLE code on POST /api/author). This is a transient
// infrastructure hiccup, not a user error and not a plan boundary — surface it as
// calm "service temporarily unavailable" copy, never a raw red failure.
function isServiceDown(e) {
  if (!e || providerFailure(e)) return false
  if (e.status === 502 || e.status === 503 || e.status === 504) return true
  const code = String((e.body && e.body.error && e.body.error.error_code) || '').toUpperCase()
  if (code === 'BROKER_UNREACHABLE' || code === 'SERVICE_UNAVAILABLE' || code === 'HARNESS_UNREACHABLE') return true
  const msg = String((e.message || '')).toLowerCase()
  return /unreachable|service unavailable|bad gateway|gateway timeout|\b50[234]\b/.test(msg)
}

function ServiceGate() {
  return (
    <div className="author-gate" role="status">
      <div className="author-gate-body">
        <b>Authoring service is temporarily unavailable.</b>{' '}
        The tool-authoring agent couldn’t be reached just now. Nothing was charged, so
        please try Generate again in a moment.
      </div>
    </div>
  )
}

function lifecycleMessage(error) {
  const code = String(error?.body?.reason_code || error?.body?.error?.code || error?.body?.error?.message || error?.message || '').toLowerCase()
  if (/independent_approval_pending|approval.pending/.test(code)) return 'An independent reviewer has not approved this exact staged change yet. It remains staged and is not runnable.'
  if (error?.status === 409 || /conflict|stale/.test(code)) return 'This staged change conflicts with a newer catalog. Stage it again to review the current base.'
  if (error?.status === 410 || /expired/.test(code)) return 'That publish approval expired. Stage the tool again to request a fresh approval.'
  if (error?.status === 503 || /not configured|unavailable|fail.closed/.test(code)) return 'Publishing is unavailable because the protected customization service is not ready. The staged tool was not published.'
  return 'Publish did not complete. The staged tool is not runnable.'
}

export default function AuthorPanel({ onAuthor, planHandoff, onPublish, onUseAuthored, onStageSettled, seed, seedSignal, seedAutoSubmit = false, targetToolName = null, onCancelRevision, stageActivity = null, onResumeAuthor, notLinked, onLinkClaude, buildEntitled: buildEntitledByPolicy = true }) {
  // Availability manifest (site/studioAvailability.js): where the staging walk
  // proved authoring fails, the panel says so and takes Generate away, on the
  // same rung the entitlement gate already uses. Recovery of an existing
  // request stays disabled with it, exactly as it is for an unentitled account.
  // The row records direct staging failure on this host; a Plan handoff does not stage, so it stays available.
  const authorNotYet = typeof planHandoff === 'function' ? null : notYetAvailable('shared.author-tool')
  const buildEntitled = buildEntitledByPolicy && !authorNotYet
  const [desc, setDesc] = useState('')
  const [planState, setPlanState] = useState(null)
  const planRequestSeq = useRef(0)
  const [recoveryId, setRecoveryId] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const [grantGate, setGrantGate] = useState(false) // a grant-required rejection (calm gate, not red)
  const [buildGate, setBuildGate] = useState(false) // a build-entitlement rejection (calm plan gate, not red)
  const [svcGate, setSvcGate] = useState(false) // authoring service unreachable (B2; calm, not red)
  const [quotaGate, setQuotaGate] = useState(null) // daily authoring cap reached ({limit, used}; calm, not red)
  const [authored, setAuthored] = useState(null)
  const [settledSignal, setSettledSignal] = useState(null)
  const [publishing, setPublishing] = useState(false)
  const [publishErr, setPublishErr] = useState(null)
  const [draftMessage, setDraftMessage] = useState(null)
  const focusDraftRef = useRef(false)
  // The credential refusal the TRANSPORT raised (api.stageAuthorTool /
  // api.authorTool, and the author pointer's storage boundary), held only to
  // render it: {id, reason, masked, overridable} or null. This panel evaluates
  // nothing itself. The round-3 review found this textarea reaching the
  // authoring agent with no guard anywhere on the path; the guard now sits on
  // the wire, and this is the notice that says so.
  const [secretNotice, setSecretNotice] = useState(null)
  const lastSignal = useRef(null)
  const previousTargetToolName = useRef(targetToolName)
  const reportedSettledSignal = useRef(null)
  const shownErrorRef = useRef(null)
  const startRef = useRef(null)
  const authoredRef = useRef(null)
  const descRef = useRef(null)

  useEffect(() => {
    // Reset only when switching targets. StrictMode replays mount effects,
    // after the seed signal has already been consumed; clearing on that
    // replay would erase the prefill when the studio reopens this panel.
    if (previousTargetToolName.current !== targetToolName) {
      previousTargetToolName.current = targetToolName
      setDesc('')
      planRequestSeq.current += 1
      setPlanState(null)
    }
    setErr(null)
    setAuthored(null)
    setPublishErr(null)
    if (targetToolName) requestAnimationFrame(() => descRef.current?.focus())
  }, [targetToolName])

  useEffect(() => {
    if (stageActivity?.result) {
      setAuthored(stageActivity.result)
      setErr(null)
    } else if (stageActivity?.draftOnly) {
      setAuthored(null)
    }
  }, [stageActivity?.result, stageActivity?.draftOnly])

  useEffect(() => {
    if (focusDraftRef.current) {
      focusDraftRef.current = false
      descRef.current?.focus()
    }
  }, [stageActivity?.pointer?.idempotency_key, draftMessage])

  useEffect(() => {
    const e = stageActivity?.error
    const arrived = shownErrorRef.current !== e
    shownErrorRef.current = e
    if (!e) {
      if (stageActivity?.active) setErr(null)
      return
    }
    if (isSecretRefused(e)) {
      // A credential refused while the turn was starting never left the browser.
      setSecretNotice(e.refusal)
      setErr(null)
      return
    }
    // A different failure retires the credential notice: that refusal is no
    // longer what happened last.
    if (arrived) setSecretNotice(null)
    if (stageActivity?.failedRequest || stageActivity?.resumable) setErr(e)
    else if (e.entitlementRequired) setBuildGate(true)
    else if (e.grantRequired || authorStartFailureOf(e)?.kind === 'grant') setGrantGate(true)
    else if (e.quotaExceeded) setQuotaGate({ limit: e.limit, used: e.used, resetAt: e.body?.reset_at })
    else if (isServiceDown(e)) setSvcGate(true)
    else setErr(e)
  }, [stageActivity?.error, stageActivity?.resumable, stageActivity?.failedRequest])

  // A run that is under way retires the credential notice the last one left.
  useEffect(() => {
    if (stageActivity?.active) setSecretNotice(null)
  }, [stageActivity?.active])

  useEffect(() => {
    if ((stageActivity?.failedRequest || stageActivity?.draftOnly) && stageActivity.pointer?.description) {
      setDesc((current) => current || stageActivity.pointer.description)
    }
  }, [stageActivity?.failedRequest?.idempotency_key, stageActivity?.draftOnly, stageActivity?.pointer?.description])

  // Prefill from a build-lane route (only when the signal changes, so manual
  // edits are never clobbered by a re-render).
  useEffect(() => {
    if (seedSignal != null && seedSignal !== lastSignal.current) {
      lastSignal.current = seedSignal
      if (seed) {
        setDesc(seed)
        // Tour beat: the differentiator claim is "Leaf writes the tool", so on a
        // guided run the seed authors immediately instead of leaving a prefilled box.
        if (seedAutoSubmit && !stageActivity?.pointer && !stageActivity?.draftOnly) submit(seed)
      }
    }
  }, [seed, seedSignal])

  useEffect(() => {
    if (busy) startRef.current = Date.now()
    else startRef.current = null
  }, [busy])

  // `override` lets a caller submit a description that hasn't round-tripped
  // through state yet (the tour seed). Click handlers pass a MouseEvent, so only
  // a string is honoured — mirroring the existing seed/override pattern.
  // `allowSecretOnce` is the "Send anyway" click's authorisation, carried as a
  // PARAMETER of this one staging call. Nothing here remembers it, so a click
  // that cannot submit (locked, unentitled, empty) authorises nothing at all.
  async function submit(override, { allowSecretOnce = false, newAttempt = false } = {}) {
    const requestSeq = ++planRequestSeq.current
    setPlanState(null)
    const d = (typeof override === 'string' ? override : desc).trim()
    if (!d || !buildEntitled) return
    if (typeof planHandoff === 'function') {
      const text = targetToolName ? `Revise the ${targetToolName} tool: ${d}` : `Build a new tool: ${d}`
      setErr(null); setPublishErr(null); setGrantGate(false); setBuildGate(false); setSvcGate(false); setQuotaGate(null); setSecretNotice(null); setDraftMessage(null)
      try {
        const receipt = planHandoff(text, allowSecretOnce ? { allowSecretOnce: true } : undefined)
        if (receipt === false) return
        setPlanState('sending')
        const accepted = await receipt
        if (planRequestSeq.current === requestSeq) setPlanState(accepted === true ? 'sent' : 'blocked')
      } catch {
        if (planRequestSeq.current === requestSeq) setPlanState('blocked')
      }
      return
    }
    reportedSettledSignal.current = null
    setSettledSignal(null)
    setDraftMessage(null)
    setBusy(true); setErr(null); setPublishErr(null); setGrantGate(false); setBuildGate(false); setSvcGate(false); setQuotaGate(null); setAuthored(null); setSecretNotice(null)
    try {
      const res = await onAuthor(d, targetToolName, { allowSecretOnce, ...(newAttempt ? { newAttempt: true } : {}) })
      setAuthored(res)
    } catch (e) {
      // A credential refusal never left the browser. It is not an outage, not
      // a plan gate and not a red failure: it is this panel's own notice.
      if (isSecretRefused(e)) { setSecretNotice(e.refusal); return }
      // Auth-off demo mode: the R5 stage lane fail-closes with
      // `customization_auth_required` (it hard-requires live auth). The
      // customization contract (§7 Legacy authoring) sanctions the legacy direct
      // /api/author path for exactly this mode, so fall back to it instead of
      // dead-ending the demo behind a "service unavailable" gate. The response
      // is tagged `legacy_demo` so the card states the mode honestly below —
      // never the staged-lifecycle claim, which would be false for this shape.
      if (e && e.body && e.body.reason_code === 'customization_auth_required') {
        try {
          const res = await authorTool(false, d, { allowSecretOnce })
          setAuthored({ ...res, legacy_demo: true })
          return
        } catch (e2) {
          if (isSecretRefused(e2)) { setSecretNotice(e2.refusal); return }
          if (e2 && e2.entitlementRequired) setBuildGate(true)
          else if (e2 && e2.grantRequired) setGrantGate(true)
          else if (isServiceDown(e2)) setSvcGate(true)
          else setErr(e2)
          return
        }
      }
      // Expected "not-an-alarm" rejections surface as calm gates, never red:
      //   entitlementRequired — the plan doesn't include authoring (build).
      //   grantRequired       — no Claude account linked to fund the agent.
      //   serviceDown (B2)    — the authoring agent was unreachable (502/503/504).
      //   quotaExceeded       — the plan's daily authoring cap, lifts at 00:00 UTC.
      if (e && e.entitlementRequired) setBuildGate(true)
      else if (e && e.grantRequired) setGrantGate(true)
      else if (e && e.quotaExceeded) setQuotaGate({ limit: e.limit, used: e.used, resetAt: e.body?.reset_at })
      else if (isServiceDown(e)) setSvcGate(true)
      else setErr(e)
    } finally {
      setBusy(false)
      setSettledSignal(seedSignal)
    }
  }

  async function publish() {
    if (!authored || publishing) return
    setPublishing(true); setPublishErr(null)
    try {
      const published = await onPublish(authored)
      setAuthored(published)
    } catch (e) {
      setPublishErr(e)
    } finally {
      setPublishing(false)
    }
  }

  function reviseDraft() {
    if (busyNow || publishing) return
    const prepared = stageActivity?.reviseDraft(stageActivity.pointer.idempotency_key)
    if (!prepared) return
    setDesc(prepared.description)
    setAuthored(null); setPublishErr(null); setErr(null); setSecretNotice(null)
    focusDraftRef.current = true
    setDraftMessage('Revise the description, then generate a new draft.')
  }

  function discardDraft() {
    if (busyNow || publishing || !stageActivity?.discardDraft(stageActivity.pointer.idempotency_key)) return
    setDesc(''); setAuthored(null); setPublishErr(null); setErr(null); setSecretNotice(null)
    focusDraftRef.current = true
    setDraftMessage('Draft discarded.')
  }

  // X1 mnemonic: R retries a failed Generate (never while typing in a field).
  useEffect(() => {
    if (!err || err.reasonCode === 'signed-out-demo' || busy || stageActivity?.failedRequest) return
    const onKey = (e) => {
      if (e.key !== 'r' && e.key !== 'R') return
      if (e.metaKey || e.ctrlKey || e.altKey) return
      const tag = (e.target?.tagName || '').toLowerCase()
      if (tag === 'input' || tag === 'textarea' || e.target?.isContentEditable) return
      e.preventDefault()
      submit()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  })

  const prov = authored ? readProvenance(authored) : null
  // The link gate already says what a grant refusal would: while it shows, the
  // failure line reads as it did before, so the panel never says it twice.
  const linkGateShown = buildEntitled && !buildGate && !quotaGate && !svcGate && (!!notLinked || grantGate)
  const limit = providerFailure(err)
  const recordedStartFailure = err ? authorStartFailureOf(err) : null
  const startFailure = recordedStartFailure && !(recordedStartFailure.kind === 'grant' && linkGateShown)
    ? recordedStartFailure : null
  // A grant refusal the link gate cannot voice, because a gate above it holds
  // the screen, is said by its sentence. It is read from the controller's
  // current error and lasts only as long as the gate it stands in for.
  const hiddenGrantFailure = !err && grantGate && !linkGateShown ? authorStartFailureOf(stageActivity?.error) : null
  const gatedGrantFailure = hiddenGrantFailure?.kind === 'grant' ? hiddenGrantFailure : null
  const rawAuthorError = err ? errorPresentation(err, 'Tool authoring failed.', err?.body?.reason_code) : null
  const authorError = rawAuthorError ? {
    ...rawAuthorError,
    message: humanizeError(rawAuthorError.message),
    nextAction: rawAuthorError.nextAction ? humanizeError(rawAuthorError.nextAction) : '',
  } : null
  const rawPublicationError = publishErr ? errorPresentation(publishErr, lifecycleMessage(publishErr)) : null
  const publicationError = rawPublicationError ? {
    ...rawPublicationError,
    message: humanizeError(rawPublicationError.message),
    nextAction: rawPublicationError.nextAction ? humanizeError(rawPublicationError.nextAction) : '',
  } : null
  const provLine = authored ? authoredProvLine(authored) : null
  const publicationStatus = authored?.publication_status || null
  const publicationPending = publicationStatus === 'awaiting_approval'
  const publicationDenied = publicationStatus === 'denied'
  const publicationCode = String(publishErr?.body?.reason_code || publishErr?.body?.error?.code || publishErr?.body?.error?.message || publishErr?.message || '').toLowerCase()
  const approvalPendingError = /independent_approval_pending|approval.pending/.test(publicationCode)
  const recoveryOutcome = !publicationPending && !approvalPendingError && !authored?.published
    && (publicationDenied || publishErr?.status === 409 || publishErr?.status === 410)
  const canRecover = recoveryOutcome && stageActivity?.pointer?.terminal_staged
    && stageActivity?.pointer?.staged_result?.receipt && stageActivity?.enabled !== false
    && typeof stageActivity?.reviseDraft === 'function' && typeof stageActivity?.discardDraft === 'function'
  const busyNow = busy || !!stageActivity?.active
  const authorLocked = busyNow || publishing || (!!stageActivity?.pointer && !stageActivity?.failedRequest && !stageActivity?.draftOnly)

  // Let the tour advance only once this submission's card or failure is on screen.
  useEffect(() => {
    if (settledSignal == null || settledSignal !== seedSignal || busyNow) return
    if (reportedSettledSignal.current === settledSignal) return
    if (authored || err || grantGate || buildGate || svcGate || quotaGate || secretNotice) {
      reportedSettledSignal.current = settledSignal
      onStageSettled?.(settledSignal)
    }
  }, [settledSignal, seedSignal, busyNow, authored, err, grantGate, buildGate, svcGate, quotaGate, secretNotice, onStageSettled])

  return (
    <div className="author-panel author-inner">
      <p className="panel-sub">Describe a CAD tool in plain English. Leaf stages it for review before publication.</p>
      {stageActivity?.lookupRequest && !stageActivity.pointer && !authored && (
        <div className="customization-state author-request-recovery">
          <label>Existing authoring request ID
            <input value={recoveryId} onChange={(event) => setRecoveryId(event.target.value)} />
          </label>
          <button type="button" disabled={!recoveryId.trim() || authorLocked || !buildEntitled
            || stageActivity.enabled === false || stageActivity.recoveredRequest?.busy}
            onClick={() => stageActivity.lookupRequest(recoveryId.trim())}>Check existing request</button>
          {stageActivity.recoveredRequest?.busy && <p role="status">Checking request...</p>}
          {stageActivity.recoveredRequest?.message && <p role="status">{stageActivity.recoveredRequest.message}</p>}
          {stageActivity.recoveredRequest?.job && <p role="status">
            Request <code>{stageActivity.recoveredRequest.job.change_set_id}</code>: {stageActivity.recoveredRequest.job.status}.
            {' '}Attempt {stageActivity.recoveredRequest.job.attempt ?? 'unknown'}. No new request was started.
          </p>}
          {stageActivity.recoveredRequest?.job?.status === 'failed'
            && stageActivity.recoveredRequest.job.error?.retryable === true && (
              <button type="button" disabled={authorLocked || !buildEntitled
                || stageActivity.enabled === false || stageActivity.recoveredRequest.busy}
                onClick={() => stageActivity.retryRequest?.()}>Retry this request</button>
            )}
        </div>
      )}
      {draftMessage && <div role="status">{draftMessage}</div>}
      {stageActivity?.previousStagedReceipt && (
        <div className="customization-state" role="status">
          <span>Previous staged receipt</span>
          <code>{stageActivity.previousStagedReceipt.change_set_id}</code>
          {stageActivity.previousStagedReceipt.state && <span>{stageActivity.previousStagedReceipt.state}</span>}
        </div>
      )}
      {targetToolName && (
        <div className="customization-state" role="status">
          <span className="dot square" aria-hidden="true" />
          <div>
            <label className="field-label" htmlFor="author-target">Tool to revise</label>
            <input id="author-target" value={targetToolName} readOnly />
            <p>The target is locked, so this repair updates that tool instead of creating another.</p>
          </div>
          <button type="button" className="chip-act" onClick={onCancelRevision} disabled={authorLocked || !!stageActivity?.pointer}
            title={stageActivity?.pointer ? 'Finish or discard the current request before cancelling the revision.' : undefined}>Cancel revision</button>
        </div>
      )}
      {!buildEntitled && !buildGate && <div className="author-gate" role="status" data-availability={authorNotYet ? 'unavailable' : undefined}>{authorNotYet || 'Tool authoring is unavailable for this account or site. Contact your administrator for access.'}</div>}
      {buildGate
        ? <BuildGate />
        : quotaGate
          ? <QuotaGate {...quotaGate} />
          : svcGate
            ? <ServiceGate />
            : buildEntitled && (notLinked || grantGate)
              ? <AuthorGate onLinkClaude={onLinkClaude} />
              : null}
      {secretNotice && (
        <div className="author-secret-notice" role="alert" data-testid="author-secret-notice">
          <span className="dot red" aria-hidden="true" />
          <span className="strip-sentence" data-testid="author-secret-notice-reason">{secretNotice.reason}</span>
          {/* At most a four-character shape prefix behind a fixed bullet run
              (maskForNotice). This is the ONLY place any character of the
              pasted credential is rendered, and it is never the entropy. */}
          <span className="dim" data-testid="author-secret-notice-mask">{secretNotice.masked}</span>
          {secretNotice.overridable && (
            <button
              type="button"
              className="chip-neutral"
              data-testid="author-secret-send-anyway"
              // Re-issues the SAME staging call with the override as a call
              // parameter. Nothing is armed, so a click that cannot submit
              // authorises nothing rather than latching open.
              disabled={authorLocked || !desc.trim() || !buildEntitled}
              onClick={() => submit(undefined, { allowSecretOnce: true })}
            >
              Send anyway
            </button>
          )}
        </div>
      )}
      {/* F1 anatomy: 12px muted label above the field */}
      {typeof planHandoff === 'function' && buildEntitled && (
        <p className="panel-sub" data-testid="author-plan-note">Plan is on for this workspace. Generate sends your description to the command bar, where you review and approve a plan before the tool is built.</p>
      )}
      <label className="field-label" htmlFor="author-desc">What should the tool do?</label>
      <textarea
        id="author-desc"
        ref={descRef}
        value={desc}
        // An edit retires the refusal, which was about the text that WAS
        // there; a notice outliving its text reads as a stuck error.
        onChange={(e) => { setDesc(e.target.value); setSecretNotice(null); planRequestSeq.current += 1; setPlanState(null) }}
        placeholder={targetToolName ? 'Describe the repair to make to this tool' : 'e.g. count panels within 24in of the roof edge'}
        rows={3}
        disabled={authorLocked}
      />
      <div className="examples">
        {EXAMPLES.map((ex) => (
          <button key={ex} className="chip" onClick={() => { setDesc(ex); planRequestSeq.current += 1; setPlanState(null) }} disabled={authorLocked}>{ex}</button>
        ))}
      </div>
      <button className="btn primary" disabled={authorLocked || planState === 'sending' || !desc.trim() || !buildEntitled} onClick={submit}>
        {busyNow ? 'Authoring…' : targetToolName ? 'Generate revision' : 'Generate tool'}
      </button>
      {planState === 'sent' && (
        <div role="status" data-testid="author-plan-sent">Sent to the command bar with Plan on. Approve the plan in the conversation to build the tool.</div>
      )}
      {planState === 'blocked' && (
        <div role="status" data-testid="author-plan-blocked">The command bar did not start a plan. Check the command bar, then press Enter there to try again.</div>
      )}
      {busyNow && (
        <div className="authoring">
          <ProgressStrip
            active={busyNow}
            phase={stageActivity?.phase === 'reconnecting'
              ? 'Reconnecting to authoring'
              : stageActivity?.phase === 'submitting'
                ? 'Submitting authoring request'
                : 'Authoring with the agent'}
            detail={stageActivity?.progress || 'safe to wait or reload'}
            startedAt={stageActivity?.active ? stageActivity.pointer?.created_at : startRef.current}
            onCancel={stageActivity?.cancel}
            cancelling={!!stageActivity?.cancelling}
            testId="author-progress"
          />
        </div>
      )}
      {gatedGrantFailure && (
        <div className="inline-error" role="alert">
          <span data-testid="author-start-failure">{gatedGrantFailure.message}</span>
        </div>
      )}
      {err && (
        <div className="inline-error" role={startFailure ? 'alert' : undefined}>
          {limit ? <ProviderLimit limit={limit} disabled={busyNow || publishing || !buildEntitled}
            onRetry={() => submit(undefined, { newAttempt: true })} />
            : startFailure ? <span data-testid="author-start-failure">{startFailure.message}</span> : <>
          <span>
            Couldn’t author the tool: {authorError.message}
            {authorError.code && <> <code className="dim">{authorError.code}</code></>}
          </span>
          {authorError.nextAction && <span className="dim">Next: {authorError.nextAction}</span>}
          {authorError.actor && <span className="key">{errorActorLabel(authorError.actor)}</span>}
          </>}
          {stageActivity?.failedRequest ? <>
            <span data-testid="author-failed-request">
              Request {stageActivity.failedRequest.change_set_id || 'not accepted'} is saved for recovery. No new request was started.
            </span>
            {stageActivity.failedRequest.failure?.reason_code && <code>{stageActivity.failedRequest.failure.reason_code}</code>}
            <button type="button" className="chip-act" data-testid="author-failed-check"
              disabled={busyNow || !stageActivity.failedRequest.poll_url}
              onClick={() => stageActivity.checkStatus?.()}>Check status</button>
            <button type="button" className="chip-act" data-testid="author-failed-new-attempt"
              disabled={busyNow || publishing || !buildEntitled}
              onClick={() => submit(undefined, { newAttempt: true })}>Start new attempt</button>
          </> : err.reasonCode !== 'signed-out-demo' && <button className="chip-act" onClick={stageActivity?.resumable ? onResumeAuthor : submit}>
            {stageActivity?.resumable ? 'Resume authoring' : <>Retry <span className="key">R</span></>}
          </button>}
          <span className="err-note">Your description is preserved.</span>
        </div>
      )}

      {authored && (
        <div className="authored" ref={authoredRef}>
          <div className="authored-head">
            <span className="tool-name">{authored.tool.name}</span>
            <ProvenanceStatus prov={prov} />
            <TelemetryChip telemetry={authored.telemetry} />
          </div>
          {provLine && <div className="prov-line">{provLine}</div>}
          {prov.scan.length > 0 && (
            <div className="scan-flags">
              {prov.scan.map((f) => (
                <span key={f} className="scan-flag">{f}</span>
              ))}
            </div>
          )}
          <p className="authored-desc">{authored.preview || authored.tool.description}</p>
          {authored.legacy_demo && (
            <div className="customization-state" role="status">
              <span className="dot square" aria-hidden="true" />
              <span>Authored in local demo mode, registered in this demo workspace only. Not production evidence.</span>
            </div>
          )}
          {!authored.legacy_demo && !authored.published && (
            <div className="customization-state" role="status">
              <span className="dot square" aria-hidden="true" />
              <span>{authored.demo
                ? 'Demo preview staged. Publish to make it available in this demo.'
                : publicationPending
                  ? 'Awaiting independent approval. It remains staged and is not runnable.'
                  : publicationDenied
                    ? 'Publication was denied. The staged tool was not published.'
                    : 'Staged and ready to publish. It is not runnable until publication succeeds.'}</span>
            </div>
          )}
          {authored.published && authored.demo_session_only && (
            <div className="customization-state" role="status">
              <span className="dot square" aria-hidden="true" />
              <span>Published for this demo session only. Reloading restores the seeded demo catalog.</span>
            </div>
          )}
          {authored.validation && (
            <div className="customization-detail"><span>Server validation</span><pre>{typeof authored.validation === 'string' ? authored.validation : JSON.stringify(authored.validation, null, 2)}</pre></div>
          )}
          {(authored.diff_summary || authored.diff) && (
            <div className="customization-detail"><span>Server diff</span><pre>{typeof (authored.diff_summary || authored.diff) === 'string' ? (authored.diff_summary || authored.diff) : JSON.stringify(authored.diff_summary || authored.diff, null, 2)}</pre></div>
          )}
          <pre className="code"><code>{authored.code}</code></pre>
          <StagedSourceDownload staged={authored} disabled={publishing || busyNow || stageActivity?.enabled === false} />
          {!authored.published ? canRecover ? (
            <>
              <button type="button" className="chip-act" onClick={reviseDraft} disabled={publishing || busyNow}>Revise</button>
              <button type="button" className="chip-act" onClick={discardDraft} disabled={publishing || busyNow}>Discard draft</button>
            </>
          ) : !recoveryOutcome && (
            <button className="chip-act" onClick={publish} disabled={publishing || busyNow}>
              {publishing
                  ? (publicationPending ? 'Checking…' : 'Publishing…')
                  : publicationPending
                    ? 'Check approval & resume'
                    : 'Request publication'}
            </button>
          ) : (
            <button className="chip-act" onClick={() => onUseAuthored(authored.tool)}>
              Run it now
            </button>
          )}
          {publishErr && (
            <div className="customization-state error" role="alert">
              <span>{publicationError.message}</span>
              {publicationError.code && <code className="dim">{publicationError.code}</code>}
              {publicationError.nextAction && <span className="dim">Next: {publicationError.nextAction}</span>}
              {publicationError.actor && <span className="key">{errorActorLabel(publicationError.actor)}</span>}
              {!recoveryOutcome && (
                <button type="button" className="chip-act" disabled={publishing || busyNow} onClick={publish}>
                  Retry
                </button>
              )}
            </div>
          )}
        </div>
      )}

    </div>
  )
}
