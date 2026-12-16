import React from 'react'

// HLP-04: setup checklist reading real project, assistant, drawing, and CAD
// connection state so step 4 (Connect CAD) accurately reflects the live CAD link
// and completes when connected.

export function isCadConnected({ localCadStatus = null, localCadActive = false } = {}) {
  return Boolean(localCadActive || localCadStatus?.status === 'connected')
}

export function deriveSetupChecklist({
  hasProject = false,
  hasAskedAssistant = false,
  hasDrawing = false,
  cadConnected = false,
} = {}) {
  const steps = [
    { id: 'project', stepNumber: 1, label: 'Open or create a project', done: Boolean(hasProject) },
    { id: 'assistant', stepNumber: 2, label: 'Ask the assistant', done: Boolean(hasAskedAssistant) },
    { id: 'drawing', stepNumber: 3, label: 'Open a drawing', done: Boolean(hasDrawing) },
    { id: 'cad', stepNumber: 4, label: 'Connect CAD', done: Boolean(cadConnected) },
  ]
  const completedCount = steps.filter((step) => step.done).length
  const totalCount = steps.length
  return {
    steps,
    completedCount,
    totalCount,
    complete: completedCount === totalCount,
  }
}

function cadStatusNote(status) {
  if (status === 'connecting') return 'Connecting'
  if (status === 'waiting') return 'Waiting for AutoCAD'
  if (status === 'unreachable') return 'AutoCAD not found'
  return null
}

export default function SetupChecklist({
  hasProject = false,
  hasAskedAssistant = false,
  hasDrawing = false,
  cadConnected,
  localCadStatus = null,
  localCadActive = false,
  canConnectCad = false,
  onFocusProject,
  onFocusAssistant,
  onFocusDrawing,
  onConnectCad,
}) {
  const resolvedCadConnected = typeof cadConnected === 'boolean'
    ? cadConnected
    : isCadConnected({ localCadStatus, localCadActive })

  const checklist = deriveSetupChecklist({
    hasProject,
    hasAskedAssistant,
    hasDrawing,
    cadConnected: resolvedCadConnected,
  })

  const statusNote = !resolvedCadConnected ? cadStatusNote(localCadStatus?.status) : null

  const actions = {
    project: onFocusProject ? { label: 'Open', onClick: onFocusProject } : null,
    assistant: onFocusAssistant ? { label: 'Focus', onClick: onFocusAssistant } : null,
    drawing: onFocusDrawing ? { label: 'Open', onClick: onFocusDrawing } : null,
    cad: canConnectCad && onConnectCad ? { label: 'Connect', onClick: onConnectCad } : null,
  }

  return (
    <section
      className="studio-help-section"
      aria-label="Setup checklist"
      data-testid="setup-checklist"
      data-complete={checklist.complete ? 'true' : 'false'}
    >
      <div className="studio-help-section-head">
        <h3 className="studio-help-heading">Setup checklist</h3>
        <span className="studio-help-count" data-testid="setup-checklist-count">
          {checklist.complete
            ? `Setup complete (${checklist.completedCount} of ${checklist.totalCount})`
            : `${checklist.completedCount} of ${checklist.totalCount} complete`}
        </span>
      </div>
      <ol className="studio-checklist">
        {checklist.steps.map((step) => {
          const action = !step.done ? actions[step.id] : null
          return (
            <li
              key={step.id}
              className={`studio-checklist-row${step.done ? ' is-done' : ''}`}
              data-testid={`setup-step-${step.id}`}
              data-step-id={step.id}
              data-complete={step.done ? 'true' : 'false'}
            >
              <span className="studio-checklist-mark" aria-hidden="true">
                {step.done ? '✓' : step.stepNumber}
              </span>
              <span className="studio-checklist-label">
                {step.label}
                {step.id === 'cad' && statusNote && (
                  <span className="studio-checklist-note"> ({statusNote})</span>
                )}
              </span>
              {step.done ? (
                <span className="studio-checklist-status">Done</span>
              ) : action ? (
                <button
                  type="button"
                  className="chip-act studio-checklist-action"
                  onClick={action.onClick}
                >
                  {action.label}
                </button>
              ) : (
                <span className="studio-checklist-status">Pending</span>
              )}
            </li>
          )
        })}
      </ol>
    </section>
  )
}
