import { useEffect, useRef, useState } from 'react'

import {
  ANNOTATION_PIN_REASONS,
  MAX_PIN_TEXT,
  describePinAnchor,
  formatDrawingCoord,
  resolveObjectAnchor,
} from '../lib/annotationPins.js'
import LiveRegion, { HIDE_WITH_STYLE } from './LiveRegion.jsx'
import './annotationPins.css'

function formatTime(iso) {
  if (!iso) return ''
  const parsed = Date.parse(iso)
  if (!Number.isFinite(parsed)) return ''
  try {
    return new Date(parsed).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  } catch {
    return ''
  }
}

export default function AnnotationPinsPanel({
  controller,
  objectIndex = null,
  selectedHandle = null,
  hasDrawing = false,
  variant = 'canvas',
  onClose = null,
  onAfterFrame = null,
  maxHeight = null,
}) {
  const {
    hasScope,
    filteredPins,
    counts,
    nextCursor,
    filter,
    setFilter,
    activePinId,
    activePin,
    placingPoint,
    draftAnchor,
    loading,
    loadingMore,
    loaded,
    loadError,
    actionError,
    pendingAction,
    busy,
    canResolve,
    announcement,
    reload,
    loadMore,
    startPointPin,
    cancelPlacing,
    startObjectPin,
    createPinFromDraft,
    replyToPin,
    resolvePin,
    reopenPin,
    deletePin,
    deleteReply,
    focusAndFramePin,
  } = controller

  const [draftText, setDraftText] = useState('')
  const [replyText, setReplyText] = useState('')
  const draftInputRef = useRef(null)
  const itemRefs = useRef(new Map())

  useEffect(() => {
    if (draftAnchor) {
      setDraftText('')
      draftInputRef.current?.focus()
    }
  }, [draftAnchor])

  useEffect(() => {
    setReplyText('')
  }, [activePinId])

  const drawingReady = Boolean(hasDrawing && hasScope)
  const objectAnchor = selectedHandle ? resolveObjectAnchor(objectIndex, selectedHandle) : null
  const pinObjectReason = !drawingReady
    ? ANNOTATION_PIN_REASONS.noDrawing
    : !selectedHandle
      ? ANNOTATION_PIN_REASONS.noSelectedObject
      : !objectAnchor
        ? ANNOTATION_PIN_REASONS.objectUnindexed
        : ''
  const pinPointReason = !drawingReady ? ANNOTATION_PIN_REASONS.noDrawing : ''

  const handleSelectPin = (pinId) => {
    focusAndFramePin(pinId)
    onAfterFrame?.(pinId)
  }

  const handleListKeyDown = (event, index) => {
    if (!filteredPins.length) return
    let nextIndex = null
    if (event.key === 'ArrowDown') nextIndex = (index + 1) % filteredPins.length
    else if (event.key === 'ArrowUp') nextIndex = (index - 1 + filteredPins.length) % filteredPins.length
    else if (event.key === 'Home') nextIndex = 0
    else if (event.key === 'End') nextIndex = filteredPins.length - 1
    if (nextIndex === null) return
    event.preventDefault()
    const target = filteredPins[nextIndex]
    itemRefs.current.get(target.id)?.focus()
    handleSelectPin(target.id)
  }

  const handleCreateSubmit = async (event) => {
    event.preventDefault()
    if (busy) return
    const result = await createPinFromDraft(draftText)
    if (result?.ok) setDraftText('')
  }

  const handleReplySubmit = async (event) => {
    event.preventDefault()
    if (!activePin || busy) return
    const result = await replyToPin(activePin.id, replyText)
    if (result?.ok) setReplyText('')
  }

  const isCreating = pendingAction === 'create'
  const isReplying = activePin && pendingAction === `reply:${activePin.id}`
  const isTogglingStatus = activePin
    && (pendingAction === `resolve:${activePin.id}` || pendingAction === `reopen:${activePin.id}`)
  const isDeletingPin = activePin && pendingAction === `delete:${activePin.id}`

  return (
    <section
      className="annotation-pins-panel"
      data-variant={variant}
      data-testid="annotation-pins-panel"
      aria-label="Drawing comment pins"
      style={maxHeight ? { maxHeight } : undefined}
    >
      <div className="annotation-pins-head">
        <h3 className="annotation-pins-title">Drawing pins</h3>
        <div className="annotation-pins-actions">
          {drawingReady && (
            <button
              type="button"
              className="annotation-pins-btn"
              disabled={loading}
              data-testid="annotation-pins-refresh"
              onClick={() => { void reload() }}
            >
              {loading ? 'Loading...' : 'Refresh'}
            </button>
          )}
          {onClose && (
            <button
              type="button"
              className="annotation-pins-btn"
              onClick={onClose}
              aria-label="Close drawing pins panel"
            >
              Close
            </button>
          )}
        </div>
      </div>

      {!drawingReady ? (
        <p className="annotation-pins-note" data-testid="annotation-pins-unavailable">
          Open a project drawing to view and add shared drawing pins.
        </p>
      ) : (
        <>
          <div className="annotation-pins-actions">
            <button
              type="button"
              className="annotation-pins-btn"
              aria-pressed={placingPoint}
              disabled={!!pinPointReason || busy}
              title={pinPointReason || 'Click a point on the drawing to place a pin'}
              data-reason={pinPointReason || undefined}
              data-testid="annotation-pin-point-btn"
              onClick={() => (placingPoint ? cancelPlacing() : startPointPin())}
            >
              {placingPoint ? 'Cancel pin placement' : 'Pin point'}
            </button>
            <button
              type="button"
              className="annotation-pins-btn"
              disabled={!!pinObjectReason || busy}
              title={pinObjectReason || `Pin a comment to selected object handle ${objectAnchor.handle}`}
              data-reason={pinObjectReason || undefined}
              data-testid="annotation-pin-object-btn"
              onClick={() => startObjectPin(selectedHandle)}
            >
              {objectAnchor ? `Pin handle ${objectAnchor.handle}` : 'Pin selected object'}
            </button>
          </div>

          {placingPoint && (
            <p className="annotation-pins-banner" role="status" data-testid="annotation-placing-banner">
              Click on the drawing to place a pin in drawing coordinates. Press Esc to cancel.
            </p>
          )}

          {draftAnchor && (
            <form
              className="annotation-pins-composer"
              onSubmit={handleCreateSubmit}
              data-testid="annotation-pin-composer"
            >
              <p className="annotation-pin-meta">
                {draftAnchor.kind === 'object'
                  ? `Pinned to handle ${draftAnchor.handle} (${formatDrawingCoord(draftAnchor.x)}, ${formatDrawingCoord(draftAnchor.y)})`
                  : `Pinned at (${formatDrawingCoord(draftAnchor.x)}, ${formatDrawingCoord(draftAnchor.y)})`}
              </p>
              <textarea
                ref={draftInputRef}
                className="annotation-pins-input"
                rows={2}
                maxLength={MAX_PIN_TEXT}
                disabled={isCreating}
                value={draftText}
                onChange={(event) => setDraftText(event.target.value)}
                onKeyDown={(event) => {
                  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
                    event.preventDefault()
                    if (!busy && draftText.trim()) {
                      void createPinFromDraft(draftText).then((result) => {
                        if (result?.ok) setDraftText('')
                      })
                    }
                  }
                }}
                aria-label="New comment pin"
                placeholder="Add a comment for this location..."
                data-testid="annotation-pin-body-input"
              />
              <div className="annotation-pins-actions">
                <button
                  type="submit"
                  className="annotation-pins-btn annotation-pins-btn-primary"
                  disabled={!draftText.trim() || busy}
                  data-testid="annotation-pin-submit"
                >
                  {isCreating ? 'Posting...' : 'Post pin'}
                </button>
                <button
                  type="button"
                  className="annotation-pins-btn"
                  disabled={isCreating}
                  onClick={cancelPlacing}
                  data-testid="annotation-pin-cancel"
                >
                  Cancel
                </button>
              </div>
            </form>
          )}

          {actionError && (
            <p className="annotation-pins-error" role="alert" data-testid="annotation-pin-error">
              {actionError}
            </p>
          )}

          <div className="annotation-pins-filters" role="group" aria-label="Filter drawing pins">
            {[
              { id: 'open', label: `Open (${counts.open})` },
              { id: 'resolved', label: `Resolved (${counts.resolved})` },
              { id: 'all', label: `All (${counts.all})` },
            ].map((option) => (
              <button
                key={option.id}
                type="button"
                className="annotation-pins-btn"
                aria-pressed={filter === option.id}
                data-testid={`annotation-filter-${option.id}`}
                onClick={() => setFilter(option.id)}
              >
                {option.label}
              </button>
            ))}
          </div>

          {loading && filteredPins.length === 0 ? (
            <div className="annotation-pins-state" role="status" data-testid="annotation-pins-loading">
              <p className="annotation-pins-note">Loading drawing pins...</p>
            </div>
          ) : loadError && filteredPins.length === 0 ? (
            <div className="annotation-pins-state" role="alert" data-testid="annotation-pins-load-error">
              <p className="annotation-pins-error">{loadError}</p>
              <button
                type="button"
                className="annotation-pins-btn"
                data-testid="annotation-pins-retry"
                onClick={() => { void reload() }}
              >
                Retry
              </button>
            </div>
          ) : filteredPins.length > 0 ? (
            <>
              <ul
                className="annotation-pins-list"
                aria-label="Drawing pins list. Use arrow keys or Enter to focus and frame each pin."
                data-testid="annotation-pins-list"
              >
                {filteredPins.map((pin, index) => {
                  const selected = pin.id === activePinId
                  const replyCount = pin.replies.length
                  return (
                    <li key={pin.id}>
                      <button
                        ref={(node) => {
                          if (node) itemRefs.current.set(pin.id, node)
                          else itemRefs.current.delete(pin.id)
                        }}
                        type="button"
                        className="annotation-pin-row"
                        aria-current={selected ? 'true' : undefined}
                        data-testid="annotation-pin-item"
                        data-pin-id={pin.id}
                        data-pin-status={pin.status}
                        onClick={() => handleSelectPin(pin.id)}
                        onKeyDown={(event) => handleListKeyDown(event, index)}
                      >
                        <span className="annotation-pin-row-head">
                          <span>#{pin.number} · {pin.status === 'resolved' ? 'Resolved' : 'Open'}</span>
                          <span>{replyCount} {replyCount === 1 ? 'reply' : 'replies'}</span>
                        </span>
                        <span className="annotation-pin-row-body">{pin.body}</span>
                        <span className="annotation-pin-row-meta">{describePinAnchor(pin, objectIndex)}</span>
                      </button>
                    </li>
                  )
                })}
              </ul>
              {nextCursor && (
                <button
                  type="button"
                  className="annotation-pins-btn"
                  disabled={loadingMore}
                  data-testid="annotation-pins-load-more"
                  onClick={() => { void loadMore() }}
                >
                  {loadingMore ? 'Loading more...' : 'Load more pins'}
                </button>
              )}
            </>
          ) : loaded ? (
            <div className="annotation-pins-state" role="status" data-testid="annotation-pins-empty">
              <p className="annotation-pins-note">
                {filter === 'open'
                  ? 'No open pins on this drawing.'
                  : filter === 'resolved'
                    ? 'No resolved pins on this drawing.'
                    : 'No pins on this drawing yet.'}
              </p>
              {filter === 'open' && counts.resolved > 0 && (
                <button
                  type="button"
                  className="annotation-pins-btn"
                  onClick={() => setFilter('resolved')}
                >
                  Show resolved ({counts.resolved})
                </button>
              )}
              {filter === 'resolved' && counts.open > 0 && (
                <button
                  type="button"
                  className="annotation-pins-btn"
                  onClick={() => setFilter('open')}
                >
                  Show open ({counts.open})
                </button>
              )}
            </div>
          ) : null}

          {activePin && (
            <div className="annotation-pin-thread" data-testid="annotation-pin-thread">
              <div className="annotation-pins-head">
                <strong>
                  Pin #{activePin.number} ({activePin.status === 'resolved' ? 'Resolved' : 'Open'})
                </strong>
                <div className="annotation-pins-actions">
                  <button
                    type="button"
                    className="annotation-pins-btn"
                    data-testid="annotation-pin-frame-btn"
                    onClick={() => handleSelectPin(activePin.id)}
                  >
                    Frame
                  </button>
                  {canResolve && (activePin.status === 'resolved' ? (
                    <button
                      type="button"
                      className="annotation-pins-btn"
                      disabled={busy}
                      data-testid="annotation-pin-reopen-btn"
                      onClick={() => { void reopenPin(activePin.id) }}
                    >
                      {isTogglingStatus ? 'Reopening...' : 'Reopen'}
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="annotation-pins-btn"
                      disabled={busy}
                      data-testid="annotation-pin-resolve-btn"
                      onClick={() => { void resolvePin(activePin.id) }}
                    >
                      {isTogglingStatus ? 'Resolving...' : 'Resolve'}
                    </button>
                  ))}
                  {activePin.mine && (
                    <button
                      type="button"
                      className="annotation-pins-btn annotation-pins-btn-danger"
                      disabled={busy}
                      data-testid="annotation-pin-delete-btn"
                      onClick={() => { void deletePin(activePin.id) }}
                    >
                      {isDeletingPin ? 'Deleting...' : 'Delete'}
                    </button>
                  )}
                </div>
              </div>

              <p className="annotation-pin-meta">
                {describePinAnchor(activePin, objectIndex)} · {activePin.author}
                {formatTime(activePin.createdAt) ? ` · ${formatTime(activePin.createdAt)}` : ''}
              </p>
              <p className="annotation-pin-comment">{activePin.body}</p>
              {activePin.status === 'resolved' && activePin.resolvedBy && (
                <p className="annotation-pin-meta" data-testid="annotation-pin-resolved-meta">
                  Resolved by {activePin.resolvedBy}
                  {formatTime(activePin.resolvedAt) ? ` at ${formatTime(activePin.resolvedAt)}` : ''}
                </p>
              )}

              {activePin.replies.length > 0 && (
                <ul className="annotation-pin-replies" aria-label="Replies" data-testid="annotation-pin-replies">
                  {activePin.replies.map((reply) => {
                    const isDeletingReply = pendingAction === `delete-reply:${reply.id}`
                    return (
                      <li key={reply.id} className="annotation-pin-reply" data-testid="annotation-pin-reply">
                        <div className="annotation-pin-reply-head">
                          <span className="annotation-pin-meta">
                            {reply.author}
                            {formatTime(reply.createdAt) ? ` · ${formatTime(reply.createdAt)}` : ''}
                          </span>
                          {reply.mine && (
                            <button
                              type="button"
                              className="annotation-pins-btn annotation-pins-btn-danger"
                              disabled={busy}
                              data-testid="annotation-reply-delete-btn"
                              onClick={() => { void deleteReply(activePin.id, reply.id) }}
                            >
                              {isDeletingReply ? 'Deleting...' : 'Delete'}
                            </button>
                          )}
                        </div>
                        <span className="annotation-pin-comment">{reply.body}</span>
                      </li>
                    )
                  })}
                </ul>
              )}

              <form
                className="annotation-pin-reply-form"
                onSubmit={handleReplySubmit}
                data-testid="annotation-pin-reply-form"
              >
                <input
                  type="text"
                  className="annotation-pins-input"
                  maxLength={MAX_PIN_TEXT}
                  disabled={isReplying}
                  value={replyText}
                  onChange={(event) => setReplyText(event.target.value)}
                  aria-label="Reply to comment pin"
                  placeholder="Write a reply..."
                  data-testid="annotation-pin-reply-input"
                />
                <button
                  type="submit"
                  className="annotation-pins-btn annotation-pins-btn-primary"
                  disabled={!replyText.trim() || busy}
                  data-testid="annotation-pin-reply-submit"
                >
                  {isReplying ? 'Sending...' : 'Reply'}
                </button>
              </form>
            </div>
          )}
        </>
      )}

      <LiveRegion role="status" visuallyHidden={HIDE_WITH_STYLE} data-testid="annotation-pins-live">
        {announcement}
      </LiveRegion>
    </section>
  )
}
