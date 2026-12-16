/**
 * CloneDialog — clone a project into a new one owned by the cloner.
 *
 * Card B-U3 acceptance:
 *   Clone produces a new project owned by the cloner; progress and failure
 *   states surfaced; receipt id shown on completion.
 *
 * Purely props-driven (Membership.jsx pattern): this component owns no
 * fetch. `onClone` is the parent's real server call; the receipt it resolves
 * with is the server's answer to "what did you create and who owns it" —
 * ownership and the receipt id are read off that response, never guessed
 * client-side. Cloning/failed/done are internal UI state only, not server
 * truth, because they describe this one in-flight request.
 */
import { useLayoutEffect, useRef, useState } from 'react'
import '../components/panels.css'
import { humanizeError } from '../errorHumanize.js'
import { format, formatParts } from '../lib/messages.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'

function errorMessage(e, fallback) {
  if (Array.isArray(e?.body?.detail)) {
    return e.body.detail.map((detail) => humanizeError(
      typeof detail?.msg === 'string' ? detail.msg : fallback,
    )).join(' ') || humanizeError(fallback)
  }
  return humanizeError(typeof e?.body?.detail === 'string' ? e.body.detail : e || fallback)
}

export function useLifecycleDialog(open, onClose, id) {
  const root = useRef(null)
  useEscapeOwner(id, open, onClose, { layer: 'sheet', scope: root })
  useLayoutEffect(() => {
    if (!open || !root.current) return undefined
    const previous = document.activeElement
    const node = root.current
    const focusable = () => [...node.querySelectorAll('button:not(:disabled), input:not(:disabled), a[href], [tabindex="0"]')]
    const focusFirst = () => (focusable()[0] || node).focus()
    const contain = (event) => {
      if (!node.contains(event.target)) focusFirst()
    }
    const cycle = (event) => {
      if (event.key !== 'Tab') return
      const items = focusable()
      const index = items.indexOf(document.activeElement)
      if (!items.length || index < 0 || (event.shiftKey ? index === 0 : index === items.length - 1)) {
        event.preventDefault()
        ;(event.shiftKey ? items.at(-1) || node : items[0] || node).focus()
      }
    }
    focusFirst()
    document.addEventListener('focusin', contain)
    node.addEventListener('keydown', cycle)
    return () => {
      document.removeEventListener('focusin', contain)
      node.removeEventListener('keydown', cycle)
      if (previous?.isConnected) previous.focus()
    }
  }, [open])
  return root
}

export default function CloneDialog({
  open,
  project,       // { project_id, name } — the project being cloned
  onClone,       // async (projectId) => receipt: { receipt_id, project_id, name, owner_id, owner_name }
  onClose,
}) {
  const [status, setStatus] = useState('idle') // idle | cloning | done | failed
  const [error, setError] = useState(null)
  const [receipt, setReceipt] = useState(null)

  const startClone = async () => {
    if (status === 'cloning') return
    setStatus('cloning')
    setError(null)
    setReceipt(null)
    dialogRef.current?.focus()
    try {
      const result = await onClone(project.project_id)
      setReceipt(result)
      setStatus('done')
    } catch (e) {
      setError(errorMessage(e, format('clone.failedFallback')))
      setStatus('failed')
    }
  }

  const closeAndReset = () => {
    if (status === 'cloning') return
    setStatus('idle')
    setError(null)
    setReceipt(null)
    onClose?.()
  }

  const dialogRef = useLifecycleDialog(!!open && !!project, closeAndReset, 'clone-project')

  if (!open || !project) return null

  const bdiName = (key, value) => (
    <bdi key={key} className="i18n-name" title={value}>{value}</bdi>
  )
  const clonedName = receipt?.name || project.name
  const ownerLabel = receipt?.owner_name || receipt?.owner_id || format('clone.ownerFallback')

  return (
    <div className="clone-dialog-backdrop" role="presentation">
      <section ref={dialogRef} tabIndex={-1} className="clone-dialog" role="dialog" aria-modal="true" aria-label={format('clone.ariaLabel', { name: project.name })}>
        <div className="clone-dialog-head">
          <span className="clone-dialog-title" title={format('clone.title', { name: project.name })}>
            {formatParts('clone.title', { name: bdiName('name', project.name) })}
          </span>
          <button
            type="button"
            className="chip-act clone-dialog-close"
            onClick={closeAndReset}
            disabled={status === 'cloning'}
          >
            {format('clone.close')}
          </button>
        </div>

        {status === 'idle' && (
          <p className="clone-dialog-body">
            {formatParts('clone.copyBody', { name: bdiName('name', project.name) })}
          </p>
        )}

        {status === 'cloning' && (
          <p className="clone-dialog-progress" role="status">
            {formatParts('clone.cloningStatus', { name: bdiName('name', project.name) })}
          </p>
        )}

        {status === 'failed' && (
          <p className="clone-dialog-error" role="alert">{error}</p>
        )}

        {status === 'done' && receipt && (
          <div className="clone-dialog-done" role="status">
            <p className="clone-dialog-success">
              {formatParts('clone.complete', {
                name: bdiName('name', clonedName),
                owner: bdiName('owner', ownerLabel),
              })}
            </p>
            <p className="clone-dialog-receipt">
              {formatParts('clone.receiptLabel', {
                id: <span key="id" className="clone-dialog-receipt-id">{receipt.receipt_id}</span>,
              })}
            </p>
          </div>
        )}

        {(status === 'idle' || status === 'failed') && (
          <button type="button" className="chip-act clone-dialog-start" onClick={startClone}>
            {format(status === 'failed' ? 'clone.retry' : 'clone.start')}
          </button>
        )}
      </section>
    </div>
  )
}
