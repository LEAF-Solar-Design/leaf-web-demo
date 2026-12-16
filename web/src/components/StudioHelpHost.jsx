import React, { useCallback, useEffect, useState } from 'react'
import FirstRunCoach from '../demo/FirstRunCoach.jsx'
import HelpPanel from './HelpPanel.jsx'
import { deriveSetupChecklist, isCadConnected } from './SetupChecklist.jsx'
import { resolveHelpUserScope } from '../lib/helpPreferences.js'
import { announceNextFeature, FEATURE_ANNOUNCEMENTS } from '../lib/featureAnnouncements.js'
import { availabilityProps } from '../site/studioAvailability.js'
import './studioHelp.css'

// Module-scoped guard so React StrictMode double-effects never emit two toasts
// for the same (userScope, featureId) within one page load.
const claimedAnnouncements = new Set()

function focusFirst(selectors) {
  if (typeof document === 'undefined') return false
  for (const selector of selectors) {
    const el = document.querySelector(selector)
    if (el && typeof el.focus === 'function') {
      el.scrollIntoView?.({ block: 'nearest' })
      el.focus()
      return true
    }
  }
  return false
}

export default function StudioHelpHost({
  signedIn = false,
  mock = false,
  knownGuest = false,
  tourOn = false,
  identityFailure = false,
  investorDemo = false,
  authoringProfile = false,
  accountScope = null,
  storage,
  hasProject = false,
  hasAskedAssistant = false,
  hasDrawing = false,
  localCadStatus = null,
  localCadActive = false,
  localCadEligible = false,
  onConnectLocalCad,
  showToast,
  onOpenShortcuts,
  features = FEATURE_ANNOUNCEMENTS,
}) {
  const [helpOpen, setHelpOpen] = useState(false)
  const [focusedFeatureId, setFocusedFeatureId] = useState(null)

  const userScope = resolveHelpUserScope(accountScope, storage)
  const liveUser = Boolean(signedIn && !mock && !knownGuest && !tourOn && !identityFailure && userScope)
  const coachActive = Boolean(liveUser && !investorDemo && !authoringProfile)
  const launcherVisible = Boolean(liveUser && !authoringProfile)

  const cadConnected = isCadConnected({ localCadStatus, localCadActive })
  const checklist = deriveSetupChecklist({
    hasProject,
    hasAskedAssistant,
    hasDrawing,
    cadConnected,
  })

  const openHelp = useCallback((featureId = null) => {
    setFocusedFeatureId(featureId)
    setHelpOpen(true)
  }, [])

  const closeHelp = useCallback(() => {
    setHelpOpen(false)
    setFocusedFeatureId(null)
  }, [])

  // HLP-05: announce unseen features at most once per feature per user.
  useEffect(() => {
    if (!liveUser || typeof showToast !== 'function') return
    announceNextFeature({
      userScope,
      features,
      storage,
      showToast,
      onOpenHelp: openHelp,
      claimedInMemory: claimedAnnouncements,
    })
  }, [liveUser, userScope, features, storage, showToast, openHelp])

  const profileLock = availabilityProps('profile.cad.connect-autocad')
  const connectLock = profileLock['aria-disabled'] === true ? profileLock : availabilityProps('cad.connect-autocad')
  const canConnectCad = Boolean(
    localCadEligible
    && typeof onConnectLocalCad === 'function'
    && connectLock['aria-disabled'] !== true
    && localCadStatus?.status === 'stopped',
  )

  const onFocusProject = useCallback(() => {
    closeHelp()
    focusFirst(['.proj button', '[aria-label="Workspace projects"] button', '.doc-tab-start'])
  }, [closeHelp])

  const onFocusAssistant = useCallback(() => {
    closeHelp()
    focusFirst(['[data-tour="command-bar"] textarea', '[data-tour="command-bar"] input', '.bar textarea', '.bar input'])
  }, [closeHelp])

  const onFocusDrawing = useCallback(() => {
    closeHelp()
    focusFirst(['.drawing-upload button', '.doc-tab-add'])
  }, [closeHelp])

  const onConnectCad = useCallback(() => {
    closeHelp()
    onConnectLocalCad?.()
  }, [closeHelp, onConnectLocalCad])

  return (
    <>
      <FirstRunCoach
        mode="studio"
        active={coachActive}
        userScope={userScope}
        storage={storage}
        hasProject={hasProject}
        hasAskedAssistant={hasAskedAssistant}
        hasDrawing={hasDrawing}
      />

      {launcherVisible && (
        <button
          type="button"
          className="studio-help-trigger"
          data-testid="studio-help-trigger"
          aria-expanded={helpOpen}
          aria-controls="studio-help-panel"
          onClick={() => (helpOpen ? closeHelp() : openHelp(null))}
        >
          <span>Help</span>
          {!checklist.complete && (
            <span className="studio-help-badge" aria-label={`${checklist.completedCount} of ${checklist.totalCount} setup steps complete`}>
              {checklist.completedCount}/{checklist.totalCount}
            </span>
          )}
        </button>
      )}

      <HelpPanel
        open={helpOpen}
        onClose={closeHelp}
        focusedFeatureId={focusedFeatureId}
        features={features}
        onOpenShortcuts={onOpenShortcuts}
        checklistProps={{
          hasProject,
          hasAskedAssistant,
          hasDrawing,
          cadConnected,
          localCadStatus,
          localCadActive,
          canConnectCad,
          onFocusProject,
          onFocusAssistant,
          onFocusDrawing,
          onConnectCad,
        }}
      />
    </>
  )
}
