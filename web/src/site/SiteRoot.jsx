// Website One Surface — the scene machine over the persistent stage.
// Scenes: site (cover) · tool (recast) · sheets (lazy sibling) · app (the
// untouched console, rendered ALONE — App owns its own Viewer).
//
// BOOT BACK-COMPAT (critical): any of ?demo= ?fixture= ?ops= ?dev= ?drawing=
// or an Auth0 callback (?code= AND ?state=) boots straight into scene 'app'
// regardless of path — every pre-existing deep link keeps working byte-for-
// byte. Checked ONCE at boot; navigate() preserves the search string.
//
// W1 (convergence): DrawingIdentityProvider is mounted ONCE, ABOVE the scene
// branch, in the MODE the current scene implies — console for the /app
// console, operator for the stage — and the stage's casts moved into
// StageScene.jsx so they can READ that provider. Routing, the auth-callback
// deferral, the marketing redirect and the keyboard/inert passes are
// untouched.
//
// WHY ABOVE THE BRANCH (panel W1 finding 1): mounted inside the branches, the
// provider was a different element in the sheets arm, so a /try -> / ->
// /sheets -> /try round trip unmounted it and destroyed an in-progress
// (guest) upload identity — state SiteRoot's own `operatorDrawingId` used to
// carry through that detour. One provider at the root of every arm survives
// it; the provider keeps one identity PER MODE so the hoist cannot serve the
// console's identity to the stage or the reverse.

import React, { Suspense, useCallback, useEffect, useRef, useState } from 'react'
import GroundSkeleton from '../components/GroundSkeleton.jsx'
import { markInstant } from '../lib/instant.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { useRoute, navigate, useRouteTitle } from './router.js'
import { activeCastForScene, sceneAllowsMarketingEject, sceneForPath } from './routeScene.js'
import { StudioGroundContext } from './studioGround.js'
import StageScene from './StageScene.jsx'
import { enterWorkspace } from './LandingCast.jsx'
import { APP_ONLY_HOSTS, MARKETING_ORIGIN } from './appHosts.js'
import ContinuityStore from './ContinuityStore.jsx'
import { WorkspaceControllerProvider } from '../controllers/WorkspaceControllerProvider.jsx'
import { consoleWorkspaceMount } from '../controllers/workspaceMount.js'
import { handleRedirectCallback, isSignedIn, login } from '../auth.js'
import { humanizeError } from '../errorHumanize.js'
import { isHostAuthMode, subscribeHostAuth } from '../lib/hostAuthSession.js'
import { useAsyncScope } from '../lib/urlState.js'
import { armsAuthCallback, bootWantsApp, shouldDeferForAuthCallback } from './authBoot.js'
import {
  DRAWING_MODE_CONSOLE,
  DRAWING_MODE_OPERATOR,
  DrawingIdentityProvider,
  useDrawingIdentity,
} from '../drawing/DrawingIdentityProvider.jsx'
import { classifyDemo } from '../drawing/drawingIdentity.js'
import './landing.css'
// W4e: the reference cockpit's bands, loaded AFTER landing.css so its
// studio-scoped rules supersede the W4c/W4d seating for the same elements.
import './cockpit.css'

const App = React.lazy(() => import('../App.jsx'))
// Built by a sibling agent (src/site/sheets/** is theirs) — referenced only.
const SheetsPage = React.lazy(() => import('./sheets/SheetsPage.jsx'))
const LeafPlatformScene = React.lazy(() => import('../leafPlatform/LeafPlatformScene.jsx'))

const isEditable = (el) =>
  !!el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable)

// App hosts expose the guest-first cover locally. Only the sheets hub
// redirects to the indexable marketing site (contract/FRONT-DOOR.md).
// Callback and legacy deep-link boot decisions remain in authBoot.js.
// Accepted destinations match SheetsPage's SHEET_CODES without eagerly
// importing the lazy sheets component and its rendering dependencies.
const SHEET_TARGETS = new Set(['l-000', 'g-000', 'a-101', 'a-102', 'e-401', 'c-201', 's-501'])

// THE reading of the boot query, made once (ACCEPTANCE route matrix: "one
// reading must serve both consumers"). The same string drives the BOOT
// decision (bootWantsApp) and the drawing SELECTION (classifyDemo, handed to
// the provider rather than re-read there), so the two cannot drift.
// navigate() preserves the search, and nothing else rewrites it.
const BOOT_SEARCH = window.location.search
const DEMO = classifyDemo(BOOT_SEARCH, isSignedIn())
const PUBLIC_DEMO = DEMO.publicDemo

function ConsoleWorkspaceMount({ children }) {
  const { drawingId } = useDrawingIdentity()
  return (
    <WorkspaceControllerProvider {...consoleWorkspaceMount(drawingId)}>
      {children}
    </WorkspaceControllerProvider>
  )
}

export default function SiteRoot() {
  // Evaluated once at boot — deep links into the console never see the site.
  const [bootApp] = useState(() => bootWantsApp(BOOT_SEARCH, window.location.pathname))
  // Auth0 returns to the bare origin; bridge routes use host auth instead.
  const [authCallbackPending, setAuthCallbackPending] = useState(() => armsAuthCallback(BOOT_SEARCH, window.location.pathname))
  // The failure is bound to the path that produced it, so the error page can
  // never outlive its callback route (Back/Forward shows the destination).
  const [authFailure, setAuthFailure] = useState(null)
  const { path, hash } = useRoute()
  const authError = authFailure && authFailure.path === path ? authFailure.message : ''
  const scene = bootApp ? 'app' : sceneForPath(path)
  useRouteTitle({ scene, path, hash }, { merge: scene === 'app' })
  // Sheets leave for the marketing hub on app-only hosts, keeping a valid
  // destination. Like SheetsPage, prefer a recognized path code to the hash.
  useEffect(() => {
    if (scene !== 'sheets') return
    if (!APP_ONLY_HOSTS.has(window.location.hostname)) return
    if (shouldDeferForAuthCallback()) return
    const pathTarget = path.match(/^\/sheets\/([a-z]-\d{3})\/?$/i)?.[1]
    const target = [pathTarget, hash?.replace(/^#/, '')]
      .map((code) => code?.toLowerCase())
      .find((code) => SHEET_TARGETS.has(code))
    window.location.replace(MARKETING_ORIGIN + '/sheets' + (target ? `#${target}` : ''))
  }, [scene, path, hash])
  const stageRef = useRef(null)
  // The studio ground node (W3 one-shell). State, not a ref: App's portal
  // must re-render when the node ATTACHES, and a ref mutation is invisible
  // to React. null until the shell mounts — and null forever with the rail
  // off, which IS the rollback contract (consumers render inline on null).
  const [studioGround, setStudioGround] = useState(null)
  const beginSignIn = useAsyncScope([path])
  const callbackPathRef = useRef(path)

  useEffect(() => {
    const clearForHost = () => {
      if (!isHostAuthMode()) return
      setAuthCallbackPending(false)
      setAuthFailure(null)
    }
    const unsubscribe = subscribeHostAuth(clearForHost)
    clearForHost()
    return unsubscribe
  }, [])

  useEffect(() => {
    if (callbackPathRef.current === path) return
    callbackPathRef.current = path
    setAuthCallbackPending(false)
    setAuthFailure(null)
  }, [path])

  useEffect(() => {
    if (!authCallbackPending) return
    const current = beginSignIn()
    let live = true
    const fail = () => {
      if (!live || !current()) return
      live = false
      clearTimeout(timer)
      if (isHostAuthMode()) {
        setAuthFailure(null)
        setAuthCallbackPending(false)
        return
      }
      setAuthFailure({ message: humanizeError("Sign-in couldn't be completed."), path: callbackPathRef.current })
      setAuthCallbackPending(false)
    }
    const timer = setTimeout(fail, 20000)
    Promise.resolve().then(() => handleRedirectCallback({ isCurrent: () => live && current() })).then((signedIn) => {
      if (!live || !current()) return
      clearTimeout(timer)
      if (signedIn) { live = false; setAuthFailure(null); window.location.reload() }
      else if (isHostAuthMode()) { live = false; setAuthFailure(null); setAuthCallbackPending(false) }
      else fail()
    }).catch(fail)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [authCallbackPending, beginSignIn])

  // Keyboard recasts — ONLY in scenes site|tool (listener not registered in
  // scene app/sheets), and never when focus is in an editable element.
  useEffect(() => {
    if (scene !== 'site' && scene !== 'tool') return undefined
    const onKey = (e) => {
      if (isEditable(e.target)) return
      if (scene === 'tool' && (e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === 'k') {
        // data-instant (W0#7): the focus hotkey lands frame-of-keypress; the
        // scene recasts (Esc/T -> navigate) stay Register III on purpose.
        markInstant()
        e.preventDefault()
        stageRef.current?.querySelector('.tc-bar-input')?.focus()
        return
      }
      if (e.metaKey || e.ctrlKey || e.altKey) return
      if ((e.key === 't' || e.key === 'T') && scene === 'site') enterWorkspace()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [scene])

  // S27: the marketing eject is the BOTTOM rung of the one Escape owner stack
  // (scene layer). Every menu, drawer, proposal and run above it is an owner
  // that closes first, which replaces the selector list this listener used to
  // check. The eject predicate, not a scene literal: console mode must never
  // reach navigate('/') here (ACCEPTANCE; APP_ONLY_HOSTS redirect would
  // discard live console work). See routeScene.js. Never from an editable
  // element or with a modifier, as before.
  const ejectScene = scene === 'site' || scene === 'tool'
  const allowMarketingEject = useCallback((e) => {
    if (!e || isEditable(e.target) || e.metaKey || e.ctrlKey || e.altKey) return false
    // Proposals register above this scene owner. A status/error banner is
    // not an Escape owner and must not strand the operator in the scene.
    return e.key === 'Escape' && sceneAllowsMarketingEject(scene)
  }, [scene])
  useEscapeOwner('marketing-eject', ejectScene && sceneAllowsMarketingEject(scene), () => navigate('/'),
    { layer: 'scene', when: allowMarketingEject })

  // The inactive cast is inert + aria-hidden (pointer-events already die in
  // CSS; this removes it from tab order and the accessibility tree too).
  useEffect(() => {
    const root = stageRef.current
    if (!root) return
    // Mode-aware (named convergence bug a): null means this scene owns no
    // cast, so DO NOT SWEEP — the old 'site' default would inert the whole
    // W3 console the moment the stage stays mounted under it.
    const activeCast = activeCastForScene(scene)
    if (activeCast === null) return
    root.querySelectorAll('[data-cast]').forEach((el) => {
      const cast = el.getAttribute('data-cast')
      const hidden = cast !== 'both' && cast !== activeCast
      el.toggleAttribute('inert', hidden)
      if (hidden) el.setAttribute('aria-hidden', 'true')
      else el.removeAttribute('aria-hidden')
    })
  }, [scene])

  // will-change hygiene: the [data-cast] panes only need a GPU layer during
  // the actual recast (landing.css .stage-root.recasting), never at rest.
  // The window covers exit(870ms) + gap(900ms) + the longer enter transition,
  // the 2250ms filter/focus pull, with slack: 870+900+2250 = 4020ms.
  // Skipped entirely under reduced motion (transitions already collapse to
  // 0s there — see landing.css:733 — so there is nothing to hint about).
  const prevSceneRef = useRef(scene)
  useEffect(() => {
    const root = stageRef.current
    if (!root) return undefined
    if (prevSceneRef.current === scene) return undefined
    prevSceneRef.current = scene
    if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return undefined
    const RECAST_WINDOW_MS = 4100 // exit(870) + gap(900) + enter-filter(2250) + slack
    root.classList.add('recasting')
    const timer = setTimeout(() => root.classList.remove('recasting'), RECAST_WINDOW_MS)
    return () => {
      clearTimeout(timer)
      root.classList.remove('recasting')
    }
  }, [scene])

  // BEFORE every scene, including 'app'. Mounting anything that talks to /api
  // while the code exchange is still in flight is the whole defect: the burst
  // 401s, the session controller latches `required`, and the token that lands
  // 700ms later can no longer be used by this page load.
  if (authError) return <div className="site-auth-callback">
    <p role="alert">{authError}</p>
    <button type="button" onClick={async () => {
      const current = beginSignIn()
      try {
        const url = new URL(window.location.href)
        url.searchParams.delete('code')
        url.searchParams.delete('state')
        window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`)
        await login({ isCurrent: current })
      } catch {
        if (!current()) return
        setAuthFailure({ message: humanizeError("Sign-in couldn't start. Check your connection and try again."), path: callbackPathRef.current })
      }
    }}>Sign in</button>
  </div>
  if (authCallbackPending) return <div className="site-auth-callback" role="status">Completing sign in</div>

  // ONE provider, at the root of every arm, so React reconciles it across
  // scene changes instead of unmounting it. `mode` follows the scene; the
  // provider keeps an identity per mode, so the console and the stage never
  // read each other's.
  //
  // Slice 4b: ONE ContinuityStore inside it, above the scene ternary, for the
  // same reason. It OWNS the F-8 continuity rail and the AccountSignOut
  // control (site/ContinuityStore.jsx) so they survive the /try <-> /app
  // crossing as the same nodes; the active scene's SurfaceFrame publishes the
  // derived state they show, and that scene's tabs adopt them into the nav.
  // It holds a snapshot, never a controller: no second session or catalog
  // controller exists above the scenes, and the ONE EngineSessionProvider
  // stays App's engine mount.
  return (
    <DrawingIdentityProvider
      scene={scene}
      mode={scene === 'app' || scene === 'leaf-platform' ? DRAWING_MODE_CONSOLE : DRAWING_MODE_OPERATOR}
      search={BOOT_SEARCH}
      publicDemo={DEMO.publicDemo}
      liveDemo={DEMO.liveDemo}
    >
      <ContinuityStore search={BOOT_SEARCH}>
      {scene === 'app' ? (
        // W3 one-shell mount (docs/convergence/ACCEPTANCE.md): scene 'app'
        // is STUDIO MODE CONSOLE. The .studio-shell host carries the
        // ground layer at z0 — the node App portals its own shared <Viewer>
        // into (see studioGround.js: the console keeps FULL ownership of
        // the drawing dataflow in W3; only where the element renders moves).
        // Deliberately NOT .stage-root: landing.css re-pins the full dark
        // token set on that class, which would flip the console's ratified
        // paper identity; class adoption is W4's token work.
        // NOT StageScene/StageLayer/ToolCast: each would co-mount a second
        // session/checkout controller, command bar, or operator provider —
        // the exact duplicate-instance defects the ownership specs pin.
        <div className="studio-shell" data-scene="app" data-mode="console">
          <div className="studio-ground" ref={setStudioGround} aria-hidden={studioGround ? undefined : true} />
          <StudioGroundContext.Provider value={studioGround}>
            <ConsoleWorkspaceMount>
              <Suspense fallback={<GroundSkeleton label="Studio" />}>
                <App />
              </Suspense>
            </ConsoleWorkspaceMount>
          </StudioGroundContext.Provider>
        </div>
      ) : scene === 'leaf-platform' ? (
        <Suspense fallback={<GroundSkeleton label="Studio" />}>
          <LeafPlatformScene />
        </Suspense>
      ) : scene === 'sheets' ? (
        <Suspense fallback={<GroundSkeleton label="Sheets" />}>
          <SheetsPage />
        </Suspense>
      ) : (
        <StageScene scene={scene} stageRef={stageRef} publicDemo={PUBLIC_DEMO} />
      )}
      </ContinuityStore>
    </DrawingIdentityProvider>
  )
}
