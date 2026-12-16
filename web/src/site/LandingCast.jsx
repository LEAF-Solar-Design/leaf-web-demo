// Site-scene overlays: copy VERBATIM from the "Website One Surface" mock,
// EXCEPT numbers that describe the live demo solve: those come from
// loadDemoSolve() (the same data animating the stage) so the page can never
// claim what the data doesn't show.
// Every pane carries data-cast (site | both) + a --rank custom property; the
// dissolve/condense choreography lives entirely in landing.css, keyed off the
// stage-root's data-scene attribute.

import { useEffect, useState } from 'react'
import { PricingContact } from './PricingContact.jsx'
import { navigate } from './router.js'
import { loadDemoSolve } from './intakeCache.js'
import { humanizeError } from '../errorHumanize.js'
import { canStartLandingLogin, isSignedIn, login } from '../auth.js'
import { notYetAvailable } from './studioAvailability.js'

export function enterWorkspace() {
  navigate(isSignedIn() ? '/app' : '/try')
}

let pendingAccount = false
export async function enterAccount(intent) {
  if (pendingAccount) return
  if (!canStartLandingLogin()) return navigate('/app')
  const page = window.location.href
  const isCurrent = () => window.location.href === page && canStartLandingLogin()
  pendingAccount = true
  try {
    await login({ landingIntent: intent === 'signup' ? 'signup' : 'login', isCurrent })
  } catch {
    // Keep the existing in-workspace sign-in available if the redirect fails.
    if (isCurrent()) navigate('/app')
  } finally {
    pendingAccount = false
  }
}

export function enterDemo() {
  // Full navigation, not the SPA router: the demo flag is read once at boot
  // (demoState.js, drawingIdentity.js), so a client-side route change leaves
  // the signed-out live shell mounted with the query ignored.
  // Lands in the cockpit demo (the one shell: sample rooftop, guided tour,
  // the four profiles), not the ToolCast stage; the website's forwarded
  // /try?demo=1 reaches the same console via authBoot.js under ONE_SHELL.
  window.location.assign('/try?demo=1')
}

const SHEETS = [
  { code: '02', target: 'a-101', label: '02 The problem' },
  { code: '03', target: 'a-102', label: '03 How Branch works' },
  { code: '04', target: 'e-401', label: '04 Proof' },
  { code: '05', target: 'c-201', label: '05 Pricing' },
  { code: '06', target: 's-501', label: '06 Docs' },
]

export default function LandingCast({ onTryTool = enterWorkspace, onTryDemo = enterDemo, onAccount = enterAccount }) {
  // Availability manifest (site/studioAvailability.js). On an app-only host
  // the sheet tabs leave for the marketing hub, whose sheets 02 to 06 are not
  // drawn yet, so the tabs are disabled with the manifest's sentence instead
  // of sending the visitor to an index of pages that do not exist. Anywhere
  // the sheets render locally (every other host) the tabs keep working.
  const sheetsReason = notYetAvailable('site.sheets')
  const pricingReason = notYetAvailable('site.pricing')
  const [solve, setSolve] = useState(null)
  const [solveError, setSolveError] = useState('')
  const [solveAttempt, setSolveAttempt] = useState(0)
  const signedIn = isSignedIn()
  useEffect(() => {
    let live = true
    setSolveError('')
    loadDemoSolve()
      .then((d) => {
        if (d?.ok === false || d?.electrical?.max_modules_per_string == null) {
          throw new Error('String length unavailable')
        }
        if (live) setSolve(d)
      })
      .catch(() => {
        if (live) setSolveError(humanizeError('Could not load the string length. Please retry.'))
      })
    return () => { live = false }
  }, [solveAttempt])
  const maxString = solve?.electrical?.max_modules_per_string

  return (
    <>
      {/* Top bar: persistent chrome shell (never recasts); the right-hand
          site cluster dissolves with the site cast. */}
      <div className="lp-topbar" data-cast="both">
        <img className="lp-lockup" src="/brand/leaf-automation-horizontal-on-dark.svg" alt="Leaf Automation" height="24" />
        <span className="lp-brandsub">/ Leaf Automation Studio</span>
        <div className="lp-top-slot">
          <div className="lp-top-site" data-cast="site" style={{ '--rank': 0 }}>
            <span className="lp-sheetno">Sheet 01 of {String(SHEETS.length + 1).padStart(2, '0')}, Cover</span>
            <button type="button" className="lp-trial" onClick={() => onAccount('login')}>{signedIn ? 'Open workspace' : 'Sign in / Create account'}</button>
          </div>
        </div>
      </div>

      {/* Statement block */}
      <div className="lp-stmt" data-cast="site" style={{ '--rank': 0 }}>
        <span className="lp-kicker">We do the drafting. You do the engineering.</span>
        <h1 className="lp-headline">
          Three decades of <span className="lp-headline-accent">manual drafting</span>, dressed up as engineering.
        </h1>
        <div className="lp-sub">
          Leaf Automation Studio builds CAD tools from plain English and runs them on your drawing.
          Explore a sample rooftop and its stringing results. This preview can show saved sample results instead of a new calculation.
        </div>
        <div className="lp-cta-row">
          <button type="button" className="lp-cta" onClick={onTryDemo}>Try Branch on the sample rooftop</button>
          <span className="lp-price">{pricingReason ? `Free to try. ${pricingReason}` : 'Free to try.'}</span>
        </div>
        {!signedIn && (
          <div className="lp-account-row">
            <button type="button" className="lp-cta lp-account" aria-describedby="studio-signup-help" onClick={() => onAccount('signup')}>Create your Studio account</button>
            <span className="lp-price" id="studio-signup-help">
              {typeof window !== 'undefined' && window.location.origin === 'https://studio.leafautomation.ai' && canStartLandingLogin()
                ? 'Studio uses Leaf Web Platform for sign-in. Continue with Google or email.'
                : 'Sign in with Google or email. Your workspace is set up for you.'}
            </span>
          </div>
        )}
        <PricingContact />
        <div className="lp-stats">
          <div>
            <div className="lp-stat-big">25 hrs <span className="lp-stat-accent">→ 3 min</span></div>
            <div className="lp-stat-sub">Stringing · this rooftop</div>
          </div>
          <div>
            <div className="lp-stat-mid">0 of 12k</div>
            <div className="lp-stat-sub">NEC violations · 18 projects surveyed</div>
          </div>
        </div>
      </div>

      {/* String-solver widget card */}
      <div className="lp-solver" data-cast="site" style={{ '--rank': 1 }}>
        <div className="lp-solver-head">
          <span className="dot live" />
          <span className="lp-solver-title">Sample stringing results</span>
        </div>
        <div className="lp-solver-row">
          <span>Q.Peak 425</span>
          <button type="button" className="lp-solver-open" onClick={onTryTool}>Open in workspace</button>
        </div>
        <div className="lp-solver-out">
          <span className="lp-solver-label">Max string · NEC 690.7</span>
          {solveError
            ? <><span role="alert">{solveError}</span><button type="button" className="lp-solver-open" onClick={() => setSolveAttempt((attempt) => attempt + 1)}>Retry</button></>
            : maxString == null
            ? <span className="lp-solver-pending"><span className="lp-pulse" /> Solving</span>
            : <span className="lp-solver-big">{maxString} <span className="lp-solver-unit">modules</span></span>}
        </div>
      </div>

      {/* Sheet-index footer */}
      <div className="lp-index" data-cast="site" style={{ '--rank': 0 }}>
        <span className="lp-tab active">01 Cover</span>
        {SHEETS.map((s) => (
          <button
            key={s.code}
            type="button"
            className="lp-tab"
            aria-disabled={sheetsReason ? true : undefined}
            aria-describedby={sheetsReason ? 'lp-sheets-note' : undefined}
            title={sheetsReason || undefined}
            data-availability={sheetsReason ? 'unavailable' : undefined}
            onClick={sheetsReason ? undefined : () => navigate(`/sheets#${s.target}`)}
          >
            {s.label}
          </button>
        ))}
        {sheetsReason && <span id="lp-sheets-note" className="lp-index-note">{sheetsReason}</span>}
        <span className="lp-index-meta">
          Leaf Automation · drawing set <span className="lp-mono">R2026.07</span> · Columbus, OH
        </span>
      </div>
    </>
  )
}
