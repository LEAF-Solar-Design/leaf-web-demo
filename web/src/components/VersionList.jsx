import { useEffect, useState } from 'react'
import './popovers.css'
import { humanizeError } from '../errorHumanize.js'
import { format } from '../lib/messages.js'
import { absoluteWithZone, relativeTime } from '../lib/railTime.js'
import useRelativeNow from '../lib/useRelativeNow.js'

// THE ONE version-list primitive (standardization slice 6a).
//
// Before this file the version chain was rendered twice, by two files that had
// drifted: /app's VersionHistory.jsx drawer (delta chips, a two-step Restore
// on every non-head row) and /try's inline tab inside ToolCast.jsx (no delta
// chips at all, a Recover action only while the head is unreadable). Two
// renderers meant two answers to the same product question, and a fix landed
// in one was invisible in the other.
//
// This module owns the BEHAVIOUR once: newest-first ordering, the delta chip,
// the authored-tool provenance chip, the two-step restore/recover confirm
// state machine (idle -> confirming -> running -> error), the per-row pending
// label, and the read-only preview strip. It does NOT own shell chrome: each
// surface keeps its own skin, because the drawer and the tab are genuinely
// different furniture and their DOM is pinned by e2e selectors on both sides.
// `variant` selects the skin; every branch below renders the markup that
// surface shipped before this slice, byte for byte, plus the new chips.
//
// HARDENING CONTRACT of this file:
//   * fails closed on bad data — a row with a non-finite `v` is dropped, never
//     rendered with a NaN key or testid;
//   * one restore in flight at a time, enforced here rather than by each
//     caller's own duplicate pending flag (the drift this slice removes);
//   * no allocation per render beyond the single sorted copy of the rows;
//   * `sourceRef` is display-only and is rendered as TEXT, never as a link or
//     an href — it is a digest a server validated, not a URL this file trusts.

// A row whose version number is not a finite number cannot be keyed, cannot be
// previewed and cannot be restored. Dropping it is the fail-closed answer; the
// alternative is a `data-testid="vh-row-vNaN"` that no selector can address.
function usableRows(versions) {
  if (!Array.isArray(versions)) return []
  const rows = []
  for (const row of versions) {
    if (row && Number.isFinite(Number(row.v))) rows.push(row)
  }
  // Newest first. The server returns the chain in ascending manifest order, so
  // this is the same sequence both shells rendered before (the drawer sorted,
  // the tab reversed); sorting is the one that stays correct if the chain ever
  // arrives unordered.
  rows.sort((a, b) => Number(b.v) - Number(a.v))
  return rows
}

// Compact "+a ~m -d" delta chip. Null/undefined `delta` (the root version, or
// a payload either side of the diff failed to parse) renders nothing — the row
// simply carries no chip, per the design note (ship what IS derivable).
export function DeltaChip({ delta }) {
  if (!delta) return null
  const { added = 0, modified = 0, deleted = 0 } = delta
  if (!added && !modified && !deleted) {
    return <span className="vh-delta vh-delta-none" data-testid="vh-delta" title={format('versionList.deltaNoneTitle')}>{format('versionList.deltaNoneText')}</span>
  }
  return (
    <span
      className="vh-delta"
      data-testid="vh-delta"
      title={format('versionList.deltaTitle', { added, modified, deleted })}
    >
      {added > 0 && <span className="vh-delta-add">+{added}</span>}
      {modified > 0 && <span className="vh-delta-mod">~{modified}</span>}
      {deleted > 0 && <span className="vh-delta-del">-{deleted}</span>}
    </span>
  )
}

// Authored-tool provenance. `source_ref` is the sha256 of a
// `leaf.tool-source.v1` receipt over the writing tool's source + manifest; the
// server bounds and charset-validates it before it ships (drawings.py
// `_source_ref`), so anything that reaches here is 64 lowercase hex or null.
// This chip renders ONLY when a row actually carries one — absence means "not
// established", and this file never invents an author for a version.
//
// It says "authored tool", not who or what wrote that tool, because the
// receipt behind the digest carries NO author identity: `ToolSourceReceipt`
// (harness/contract/HARNESS-CONTRACT.md) is exact paths, byte counts and
// digests only. The digest proves "these bytes came from a tool source with
// this digest" and nothing more, so naming a model or a person here would be
// the same invention this surface forbids everywhere else.
export function SourceRefChip({ sourceRef }) {
  if (typeof sourceRef !== 'string' || sourceRef.length === 0) return null
  return (
    <span
      className="vh-source"
      data-testid="vh-source-ref"
      title={format('versionList.sourceRefTitle', { sourceRef })}
    >
      {format('versionList.sourceRefText', { shortRef: sourceRef.slice(0, 8) })}
    </span>
  )
}

// S23 agent checkpoints. A version an agent turn committed carries the id of
// that turn (`turn_id`) in its row. That field is the ONE agent-turn marker
// this file reads; a row without it (every version a person made, and every
// row from a server that does not stamp it yet) is not an agent checkpoint and
// shows no Rewind. Fails closed: anything but a bounded non-empty string is no
// marker, so a malformed row never grows an action.
export const AGENT_TURN_ID_MAX = 128
export const VERSION_LIST_LIMIT = 100
const CHECKPOINT_NAME_MAX = 200
const ASSISTANT_ACTOR_RE = /^(assistant|agent|ai|llm|claude)\b/i
const USER_ACTOR_RE = /^(user|human|person|operator)\b/i

export function isAgentTurnVersion(row) {
  const id = row?.turn_id
  return typeof id === 'string' && id.length > 0 && id.length <= AGENT_TURN_ID_MAX
}

function boundedText(value, maxLen = CHECKPOINT_NAME_MAX) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed) return null
  return trimmed.length > maxLen ? trimmed.slice(0, maxLen) : trimmed
}

export function versionTimestampMs(row) {
  const raw = row?.created ?? row?.created_at ?? row?.when
  if (raw == null) return Number.NaN
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw)) return Number.NaN
    return raw < 1e12 ? raw * 1000 : raw
  }
  if (typeof raw === 'string' && raw.trim()) return Date.parse(raw)
  return Number.NaN
}

export function versionAgentTurn(row) {
  if (!isAgentTurnVersion(row)) return null
  const id = row.turn_id
  const short = id.length > 16 ? id.slice(0, 12) : id
  return { id, short }
}

// Read-only checkpoint name or agent turn derived strictly from fields the
// versions API already returns.
export function versionCheckpointLabel(row) {
  const explicitName = boundedText(row?.name)
    ?? boundedText(row?.checkpoint_name)
    ?? boundedText(row?.label)
  if (explicitName) {
    return { text: explicitName, fullTitle: explicitName, fromTurn: false, source: 'name' }
  }
  const note = boundedText(row?.note)
  if (note) {
    return { text: note, fullTitle: note, fromTurn: false, source: 'note' }
  }
  const turn = versionAgentTurn(row)
  if (turn) {
    return {
      text: `Agent turn ${turn.short}`,
      fullTitle: `Agent turn ${turn.id}`,
      fromTurn: true,
      source: 'turn',
    }
  }
  const tool = boundedText(row?.tool)
  if (tool) {
    return { text: tool, fullTitle: tool, fromTurn: false, source: 'tool' }
  }
  const fallback = `Version ${Number(row?.v)}`
  return { text: fallback, fullTitle: fallback, fromTurn: false, source: 'fallback' }
}

// Who created the version ("Assistant" or "User") derived strictly from fields
// already present on the version row.
export function versionCreator(row) {
  const raw = row?.created_by ?? row?.actor ?? row?.author ?? row?.creator
  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (ASSISTANT_ACTOR_RE.test(trimmed)) return 'Assistant'
    if (USER_ACTOR_RE.test(trimmed)) return 'User'
  }
  if (isAgentTurnVersion(row) && row.turn_id.trim()) return 'Assistant'
  return null
}

// A published version identifies only the matching row.
export function versionPublishState(row, { publishedVersion = null } = {}) {
  if (typeof row?.published === 'boolean') return row.published ? 'Published' : 'Draft'

  const rawStatus = row?.publish_state
  if (typeof rawStatus === 'string') {
    const normalized = rawStatus.trim().toLowerCase()
    if (normalized === 'published') return 'Published'
    if (normalized === 'draft' || normalized === 'unpublished') return 'Draft'
  }

  if (typeof row?.published_at === 'string' && row.published_at.trim().length > 0) return 'Published'
  if (typeof row?.published_at === 'number' && Number.isFinite(row.published_at)) return 'Published'

  const published = typeof publishedVersion === 'string' && publishedVersion.trim()
    ? Number(publishedVersion) : publishedVersion
  const version = typeof row?.v === 'string' && row.v.trim() ? Number(row.v) : row?.v
  if (Number.isInteger(published) && version === published) return 'Published'
  return null
}

export function PublishStateChip({ state }) {
  if (state !== 'Published' && state !== 'Draft') return null
  const cls = state === 'Published' ? 'vh-publish vh-publish-published' : 'vh-publish vh-publish-draft'
  return (
    <span className={cls} data-testid="vh-publish-state">
      {state}
    </span>
  )
}

export function CreatorChip({ creator }) {
  if (creator !== 'User' && creator !== 'Assistant') return null
  const cls = creator === 'Assistant' ? 'vh-creator vh-creator-assistant' : 'vh-creator vh-creator-user'
  return (
    <span className={cls} data-testid="vh-creator">
      {creator}
    </span>
  )
}

export function AgentTurnChip({ turn }) {
  if (!turn?.id) return null
  return (
    <span className="vh-turn" data-testid="vh-turn" title={`Agent turn ${turn.id}`}>
      turn {turn.short}
    </span>
  )
}

// What Rewind does NOT cover, said on the control itself. Rewind is the
// ordinary Undo step: it moves the drawing head back one version and touches
// nothing outside the drawing.
export const REWIND_COVERAGE = format('versionList.rewindCoverage')

// The read-only-preview strip both shells show while an older version is
// seated in the viewer. Renders the 'Back to head' control from messages.js.
export function VersionPreviewStrip({ variant = 'drawer', version, latest, onBackToHead }) {
  if (version == null) return null
  if (variant === 'tab') {
    return (
      <>
        <div className="tc-preview-note">
          {format('versionList.previewTab', { version })}
          <button type="button" onClick={onBackToHead}>{format('versionList.backToHead')}</button>
        </div>
        {/* The lock is real (writeLocked folds previewLocked in). Say so here,
            where the operator already is and where the control that lifts it
            sits. A SIBLING, not a child: .tc-preview-note is a two-item
            space-between flex row, and a third child would spread across it.
            Keeping the note's DOM intact also keeps the acceptance driver's
            `getByText(/Viewing v1 read-only/)` a single match. */}
        <div className="tc-preview-lock" role="status" data-testid="try-preview-write-lock">
          {format('versionList.previewWriteLock')}
        </div>
      </>
    )
  }
  return (
    <div className="vh-previewing">
      <span>
        {latest != null
          ? format('versionList.previewDrawerOfLatest', { version, latest })
          : format('versionList.previewDrawer', { version })}
      </span>
      <button className="chip-act" onClick={onBackToHead}>{format('versionList.backToHead')}</button>
    </div>
  )
}

/**
 * The version chain, rendered.
 *
 * @param {'drawer'|'tab'} variant  which surface's skin to render.
 * @param {Array} versions          rows straight off GET /versions.
 * @param {number|null} head        the current head version.
 * @param {number|null} previewingVersion  the version seated read-only, if any.
 * @param {(v:number)=>void} onPreview     seat a version read-only.
 * @param {(row:any)=>string|undefined} rowTitle  optional hover title (the
 *        drawer's absolute timestamp); the primitive never formats dates, so
 *        each shell keeps its own time presentation.
 * @param {(row:any)=>import('react').ReactNode} rowSub  optional secondary
 *        line (the drawer's note/sha/when row).
 * @param {object|null} restore     the restore affordance, or null for a shell
 *        with none. Shape:
 *          { run(v): Promise, mode: 'restore'|'recover',
 *            eligible(row, isHead): boolean, disabled: boolean }
 *        The primitive owns confirm/pending/error; the shell owns the effect.
 * @param {object|null} rewind      the S23 agent-checkpoint Rewind, or null.
 *        Shape: { run(): Promise|void, disabled: boolean }. `run` is the
 *        shell's existing Undo path and is called with no arguments. It shows
 *        only on the HEAD row and only when that row carries the agent-turn
 *        marker, because Undo steps the head back one version: on any other
 *        row it would undo something other than the row it sits on.
 */
export default function VersionList({
  variant = 'drawer',
  versions,
  head = null,
  publishedVersion = null,
  previewingVersion = null,
  onPreview,
  rowTitle,
  rowSub,
  restore = null,
  rewind = null,
  pageSize = VERSION_LIST_LIMIT,
  hasMore = false,
  loadingOlder = false,
  onLoadOlder = null,
}) {
  const now = useRelativeNow()
  const safePageSize = Number.isFinite(Number(pageSize)) && Number(pageSize) > 0
    ? Math.min(Math.floor(Number(pageSize)), VERSION_LIST_LIMIT)
    : VERSION_LIST_LIMIT
  // The two-step confirm state machine, owned HERE so both shells answer the
  // same way and a fix lands once. `pending` doubles as the single-flight
  // guard: one restore may be in flight across the whole list.
  const [confirming, setConfirming] = useState(null)
  const [pending, setPending] = useState(null)
  const [failure, setFailure] = useState(null) // {version, message} | null
  const [visibleLimit, setVisibleLimit] = useState(safePageSize)
  const [loadingPage, setLoadingPage] = useState(false)
  const [loadOlderError, setLoadOlderError] = useState(null)

  const rows = usableRows(versions)

  // A fresh chain (a real reload, or a drawing switch) retires any stale
  // confirm/error state rather than leaving a confirm prompt pointing at a
  // version that may no longer be in the list.
  useEffect(() => {
    setConfirming(null)
    setFailure(null)
    setLoadOlderError(null)
  }, [versions])

  useEffect(() => {
    if (rows.length <= safePageSize) setVisibleLimit(safePageSize)
  }, [rows.length, safePageSize])

  const visibleRows = rows.length > visibleLimit ? rows.slice(0, visibleLimit) : rows
  const hasLocalMore = rows.length > visibleLimit
  const hasApiMore = Boolean(hasMore && typeof onLoadOlder === 'function')
  const showLoadOlder = hasLocalMore || hasApiMore
  const loadOlderBusy = Boolean(loadingOlder || loadingPage)

  async function handleLoadOlder() {
    if (loadOlderBusy) return
    setLoadOlderError(null)
    if (hasLocalMore) {
      setVisibleLimit((current) => current + safePageSize)
      return
    }
    if (!hasApiMore) return
    setLoadingPage(true)
    try {
      setVisibleLimit((current) => Math.max(current, rows.length) + safePageSize)
      await onLoadOlder()
    } catch (cause) {
      setLoadOlderError(humanizeError(cause))
    } finally {
      setLoadingPage(false)
    }
  }
  // The drawer's controls ship without a `type` attribute and the tab's ship
  // with type="button". Both DOMs are pinned by e2e selectors, so the skin
  // carries the difference rather than the primitive normalizing it.
  const btnType = variant === 'tab' ? 'button' : undefined
  const mode = restore?.mode === 'recover' ? 'recover' : 'restore'
  const verb = format(mode === 'recover' ? 'versionList.recover' : 'versionList.restore')
  const running = format(mode === 'recover' ? 'versionList.recovering' : 'versionList.restoring')

  async function runRestore(v) {
    if (!restore || pending != null || restore.disabled) return
    setPending(v)
    setFailure(null)
    try {
      await restore.run(v)
      setConfirming(null)
    } catch (cause) {
      setFailure({ version: v, kind: 'restore', message: humanizeError(cause), cause })
    } finally {
      setPending(null)
    }
  }

  // Rewind shares the restore single-flight guard: one version mutation in
  // flight across the whole list, whichever control started it.
  async function runRewind(v) {
    if (!rewind || pending != null || rewind.disabled) return
    setPending(v)
    setFailure(null)
    setConfirming(null)
    try {
      await rewind.run()
    } catch (cause) {
      setFailure({ version: v, kind: 'rewind', message: humanizeError(cause), cause })
    } finally {
      setPending(null)
    }
  }

  function rewindControl(v) {
    return (
      <button
        type={btnType}
        className="chip-act"
        data-testid={`version-rewind-v${v}`}
        title={REWIND_COVERAGE}
        disabled={pending != null || rewind.disabled}
        onClick={() => runRewind(v)}
      >
        {format(pending === v ? 'versionList.rewinding' : 'versionList.rewind')}
      </button>
    )
  }

  function restoreControls(v) {
    const isRunning = pending === v
    if (confirming === v) {
      return (
        <>
          {variant === 'drawer' && <span className="confirm-q">{format('versionList.confirmRestore', { version: v })}</span>}
          <button
            type={btnType}
            className="chip-act"
            disabled={isRunning || pending != null || restore.disabled}
            onClick={() => runRestore(v)}
          >
            {isRunning
              ? running
              : format(mode === 'recover' ? 'versionList.confirmRecoverAction' : 'versionList.confirmRestoreAction', { version: v })}
          </button>
          <button
            type={btnType}
            className="chip-neutral"
            disabled={pending != null}
            onClick={() => setConfirming(null)}
          >
            {format('versionList.cancel')}
          </button>
        </>
      )
    }
    return (
      <button
        type={btnType}
        className="chip-act"
        disabled={pending != null || restore.disabled}
        onClick={() => { setFailure(null); setConfirming(v) }}
      >
        {verb}
      </button>
    )
  }

  if (variant === 'tab') {
    return (
      <>
        {failure && (
          <div className="tc-panel-error" role="alert">
            {failure.message}{' '}
            <button
              type={btnType}
              className="chip-act"
              disabled={pending != null || (failure.kind === 'rewind' ? rewind?.disabled : restore?.disabled)}
              onClick={() => (failure.kind === 'rewind' ? runRewind(failure.version) : runRestore(failure.version))}
            >
              Retry
            </button>
          </div>
        )}
        <div className="tc-version-list">
        {visibleRows.map((row) => {
          const v = Number(row.v)
          const isHead = v === Number(head)
          const showRestore = Boolean(restore && restore.eligible(row, isHead))
          const showRewind = Boolean(rewind && isHead && isAgentTurnVersion(row))
          const toolLabel = row.tool || format('versionList.drawingFallback')
          return (
            <div className="tc-version-row" key={v} data-testid={`try-version-v${v}`}>
              <button
                type="button"
                className={previewingVersion === v ? 'active' : ''}
                onClick={() => onPreview(v)}
              >
                <span>{format('versionList.versionTag', { version: v })}</span>
                <span className="tc-version-tool" title={row.tool || undefined}><bdi>{toolLabel}</bdi></span>
                {isHead ? <b>{format('versionList.head')}</b> : null}
                <DeltaChip delta={row.delta} />
                <SourceRefChip sourceRef={row.source_ref} />
              </button>
              {showRestore
                ? (confirming === v
                  ? <span className="tc-version-recovery">{restoreControls(v)}</span>
                  : restoreControls(v))
                : null}
              {showRewind ? rewindControl(v) : null}
            </div>
          )
        })}
        </div>
        {showLoadOlder && (
          <div className="vh-load-older">
            <button
              type="button"
              className="chip-neutral"
              data-testid="vh-load-older"
              disabled={loadOlderBusy}
              onClick={handleLoadOlder}
            >
              {loadOlderBusy ? 'Loading older...' : 'Load older'}
            </button>
          </div>
        )}
        {loadOlderError && <div className="tc-panel-error" role="alert">{loadOlderError}</div>}
      </>
    )
  }

  function renderDefaultDrawerSub(row, meta) {
    const ts = versionTimestampMs(row)
    const absTime = absoluteWithZone(ts)
    const relTime = relativeTime(ts, now)
    const showCheckpoint = meta.checkpoint.source !== 'tool' || !row.tool
    return (
      <span className="vh-row-sub">
        {showCheckpoint && (
          <span
            className="vh-note-txt vh-name"
            data-testid="vh-name"
            title={meta.checkpoint.fullTitle !== meta.checkpoint.text ? meta.checkpoint.fullTitle : undefined}
          >
            {meta.checkpoint.text}
          </span>
        )}
        {meta.agentTurn && !meta.checkpoint.fromTurn && <AgentTurnChip turn={meta.agentTurn} />}
        {row.sha256 && <span className="drawer-mono">{String(row.sha256).slice(0, 12)}</span>}
        <time
          className="vh-when"
          data-testid="vh-when"
          dateTime={Number.isFinite(ts) ? new Date(ts).toISOString() : undefined}
          title={absTime}
        >
          {relTime}
        </time>
      </span>
    )
  }

  return (
    <>
      <ul className="vh-list">
        {visibleRows.map((row) => {
          const v = Number(row.v)
          const isHead = v === Number(head)
          const isPreview = previewingVersion === v
          const showRestore = Boolean(restore && restore.eligible(row, isHead))
          const showRewind = Boolean(rewind && isHead && isAgentTurnVersion(row))
          const creator = versionCreator(row)
          const publishState = versionPublishState(row, { publishedVersion })
          const checkpoint = versionCheckpointLabel(row)
          const agentTurn = versionAgentTurn(row)
          const meta = { isHead, creator, publishState, checkpoint, agentTurn }
          const hoverTitle = rowTitle ? rowTitle(row) : absoluteWithZone(versionTimestampMs(row))
          return (
            <li key={v} data-testid={`vh-row-v${v}`}>
              <div className="vh-row-line">
                <button
                  className={`vh-row${isPreview ? ' active' : ''}`}
                  onClick={() => onPreview(v)}
                  title={hoverTitle}
                >
                  <span className="lbar" />
                  <span className="vh-main">
                    <span className="vh-row-top">
                      <span className="vh-v">{format('versionList.versionTag', { version: v })}</span>
                      {row.tool && <span className="vh-tool" title={row.tool}><bdi>{row.tool}</bdi></span>}
                      {isHead && <span className="vh-mark">{format('versionList.head')}</span>}
                      <PublishStateChip state={publishState} />
                      <CreatorChip creator={creator} />
                      <DeltaChip delta={row.delta} />
                      <SourceRefChip sourceRef={row.source_ref} />
                    </span>
                    {rowSub ? rowSub(row, meta) : renderDefaultDrawerSub(row, meta)}
                  </span>
                  {isPreview && <span className="key hot">{format('versionList.enterKey')}</span>}
                </button>

                {/* Restoring the current head onto itself is a no-op-shaped
                    action the server would still accept; the UI skips it. */}
                {showRestore && (
                  <span className="vh-restore" aria-label={format('versionList.restoreAriaLabel', { version: v })}>
                    {restoreControls(v)}
                  </span>
                )}
                {/* S23: a SIBLING of the .vh-row button, never inside it (no
                    button inside a button), beside where .vh-restore sits. */}
                {showRewind && (
                  <span className="vh-rewind" aria-label={format('versionList.rewindAriaLabel', { version: v })}>
                    {rewindControl(v)}
                  </span>
                )}
              </div>
              {failure?.version === v && (
                <div className="field-err vh-restore-err" role="alert">
                  {failure.message}{' '}
                  <button
                    type={btnType}
                    className="chip-act"
                    disabled={pending != null || (failure.kind === 'rewind' ? rewind?.disabled : restore?.disabled)}
                    onClick={() => (failure.kind === 'rewind' ? runRewind(v) : runRestore(v))}
                  >
                    Retry
                  </button>
                </div>
              )}
            </li>
          )
        })}
      </ul>
      {showLoadOlder && (
        <div className="vh-load-older">
          <button
            type="button"
            className="chip-neutral"
            data-testid="vh-load-older"
            disabled={loadOlderBusy}
            onClick={handleLoadOlder}
          >
            {loadOlderBusy ? 'Loading older...' : 'Load older'}
          </button>
        </div>
      )}
      {loadOlderError && (
        <div className="field-err vh-restore-err" role="alert">{loadOlderError}</div>
      )}
    </>
  )
}
