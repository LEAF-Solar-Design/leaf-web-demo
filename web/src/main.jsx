// FIRST import on purpose: importing this module installs the global error +
// unhandledrejection listeners, and ES module evaluation runs in declaration
// order. Anything that throws while the app's own modules evaluate is then
// already covered. Every other importer of telemetry.js (api.js, converse.js,
// ErrorBoundary's dynamic import) is reached only after the app is running,
// and the marketing pages may never reach one at all.
import './telemetry.js'
import React from 'react'
import { useEffect, useState } from 'react'
import { bootstrapServiceAuth, probeLocalLogin } from './auth.js'
import { consumeLocalLoginHash } from './localLogin.js'
import { bootstrapInvestorLink } from './investorDemo.js'
import { takeInvestorLink } from './lib/investorLinkCapture.js'
import ErrorBoundary from './ErrorBoundary.jsx'
import './standard/leaf-standard.css'
import './styles.css'
import './standard/parity-foundation.css'
import { installSurfaceConfigProofBridge } from './proofBridge.js'
import { getSession, getSurfaceConfig, submitSurfaceConfig } from './api.js'
import { canonicalizeDemoEntry } from './site/authBoot.js'
import { ENV_STUDIO_CONCEPT_C } from './projects/flag.js'
import { captureViewRecordToken } from './lib/viewRecord.js'
import { applyStudioTheme, readStudioTheme } from './lib/themePreference.js'

if (typeof window !== 'undefined') {
  canonicalizeDemoEntry()
  captureViewRecordToken()
  if (ENV_STUDIO_CONCEPT_C) applyStudioTheme(readStudioTheme())
}
const link = typeof window !== 'undefined' ? takeInvestorLink() : undefined

const siteRootPromise = consumeLocalLoginHash().catch(() => false)
  .then(() => probeLocalLogin().catch(() => false))
  .then(() => bootstrapServiceAuth())
  .then(() => bootstrapInvestorLink({ link, apiBase: import.meta.env?.VITE_API_BASE ?? '' }))
  .then(() => import('./site/SiteRoot.jsx'))
  // App is lazy. Establish the shell cascade before showing any scene.
  .then(ENV_STUDIO_CONCEPT_C ? async module => {
    await import('./site/studioShell.css')
    await import('./tokens.css')
    return { Component: module.default }
  } : module => ({ Component: module.default }))
  .catch(error => ({ error }))

// Next owns the root and development StrictMode. This module is imported
// exclusively by the ssr:false island, after telemetry has been installed.
export default function StudioRoot() {
  const [SiteRoot, setSiteRoot] = useState(null)
  const [bootError, setBootError] = useState(null)
  useEffect(() => {
    let mounted = true
    siteRootPromise.then(result => {
      if (!mounted) return
      if (result.error) setBootError(result.error)
      else setSiteRoot(() => result.Component)
    })
    return () => { mounted = false }
  }, [])
  useEffect(() => {
    if (!SiteRoot) return
    installSurfaceConfigProofBridge(window, {
      hostname: window.location.hostname,
      env: import.meta.env,
      clients: { getSession, getSurfaceConfig, submitSurfaceConfig },
    })
  }, [SiteRoot])
  return (
    <ErrorBoundary>
      {bootError ? <p role="alert">{bootError.message}</p> : SiteRoot ? <SiteRoot /> : null}
    </ErrorBoundary>
  )
}
