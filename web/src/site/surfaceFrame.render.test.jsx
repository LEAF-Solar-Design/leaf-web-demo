// @vitest-environment jsdom
//
// SLICE 4a's ZERO-VISUAL-CHANGE PROOF.
//
// The claim: every shell element SurfaceFrame's slots render is byte-identical
// — same tag, same class names, same testids, same depth-first order — to what
// App.jsx (the console) and ToolCast.jsx (the stage) hand-rolled before this
// slice. The frame moved the GATES; it moved no DOM.
//
// How this test avoids grading its own homework:
//
//   1. `todayConsole()` / `todayStage()` below are a LITERAL transcription of
//      the pre-slice-4a mount sites, prop for prop, each cited to the line it
//      came from on origin/main 1a6d6630. They import the same leaf components
//      the scenes import; they are not a paraphrase of SurfaceFrame.
//   2. `surfaceFrame.today-fixture.json` was captured by rendering THOSE
//      transcriptions on the untouched worktree, BEFORE App.jsx or
//      ToolCast.jsx were edited, and committed. It is the frozen artifact.
//   3. Both the transcription AND SurfaceFrame are asserted equal to that
//      fixture. If the transcription drifts, test 1 fails and the fixture is
//      no longer vouched for; if the frame drifts, test 2 fails. Agreement
//      between the two alone can never carry the claim.
//
// What it deliberately does NOT cover, because a jsdom render cannot: the
// PLACEMENT of each slot inside the scene's tree. That is the e2e one-shell
// byte-identity rows' job (web/e2e/local/one-shell-mount.spec.mjs), and it is
// why the slot mounts stayed exactly where the elements already stood.
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { useState } from 'react'

import { act, cleanup, fireEvent, render, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import EntitlementGate from '../components/EntitlementGate.jsx'
import JobRail from '../components/JobRail.jsx'
import ProductSurfaceTabs, { ProductSurfaceFrame } from '../components/ProductSurfaceTabs.jsx'
import Toast from '../components/Toast.jsx'
import { validateBuildRecord } from '../lib/buildQueue.js'

import ContinuityStore from './ContinuityStore.jsx'
import { CONTINUITY_HOST_CLASS, useContinuityPublish } from './continuityStore.js'
import { StatusToggles } from './DrawingCockpit.jsx'
import SurfaceFrame from './SurfaceFrame.jsx'
import { surfaceContract } from './productSurfaces.js'
import { EMPTY_WORKSPACE_PROJECT, deriveWorkspaceProjectState } from './workspaceProjectState.js'

// Read from the web root (Vitest runs from web/): import.meta.url need not be
// a file URL under Vitest.
const FIXTURE_PATH = join(process.cwd(), 'src/site/surfaceFrame.today-fixture.json')
// Regeneration is a deliberate, out-of-band act, never something a failing run
// can do for itself: SURFACE_FRAME_CAPTURE=1 npx vitest run src/site/surfaceFrame.render.test.jsx
// rewrites the fixture from the transcription and asserts nothing. The
// committed fixture was captured that way on the UNTOUCHED worktree at
// origin/main 1a6d6630, before App.jsx or ToolCast.jsx were edited, which is
// what makes it evidence rather than a restatement of the new code.
const CAPTURE = process.env.SURFACE_FRAME_CAPTURE === '1'
const FIXTURE = CAPTURE ? null : JSON.parse(readFileSync(FIXTURE_PATH, 'utf8'))

afterEach(cleanup)

// --- the shared scene data both renderings receive ------------------------
// Fixed, small and deterministic: mock job data (JobRail's live branch arms a
// 4 s settle timer; mock skips it), a two-family catalog so the frame's
// per-surface familyIds filter actually filters, and the honest EMPTY project
// state every surface falls back to.
const CATALOG = Object.freeze({
  source: 'server',
  families: [
    {
      family_id: 'measurement',
      label: 'Measurement',
      description: 'Measure the drawing',
      capabilities: [{ name: 'count_panels', label: 'Count panels' }],
    },
    {
      family_id: 'stringing',
      label: 'Stringing',
      description: 'Solve strings',
      capabilities: [{ name: 'solve_strings' }, { name: 'route_home_runs' }],
    },
  ],
})

const STATES = Object.freeze({
  browser: { state: 'available', label: 'Ready' },
  cad: { state: 'available', label: 'Ready' },
  solar: { state: 'beta', label: 'Beta' },
  ios: { state: 'setup', label: 'Setup required' },
  ops: { state: 'available', label: 'Ready' },
})

const ENTITLEMENTS = Object.freeze({
  tier: 'pro',
  entitlements: { tier: 'pro', entitlements: { run_read: true, run_write: true, build: false, converse: true }, source: 'auth0' },
  loading: false,
  mock: false,
})

const JOBS = Object.freeze({
  mock: true, jobs: [], currentJob: null, inflight: null, reattaching: false, onSelectJob: noop,
})

const TOAST = Object.freeze({ toast: { id: 't1', text: 'Version 4 saved' }, onDone: noop })

// The command bar is a RENDER PROP: the frame's only contract is that it emits
// whatever the scene hands it, untouched, so a sentinel proves the pass-through
// exactly where the real PromptBox / .tc-bar block would prove nothing extra.
const COMMAND_BAR = () => <div className="cb-sentinel" data-testid="command-bar-sentinel">bar</div>
const PROJECT_SLOT = <div className="ios-slot-sentinel" data-testid="ios-project-slot">ship lane</div>

function noop() {}

function studioFrame(surface) {
  return <SurfaceFrame scene="console" activeSurface={surface} states={STATES}
    workspaceProject={EMPTY_WORKSPACE_PROJECT} studioShell
    projectSlot={surfaceContract(surface).chrome.projectSlot === 'ios-surface' ? PROJECT_SLOT : null}>
    <SurfaceFrame.Frame />
  </SurfaceFrame>
}

it.each([true, false])('keeps Ops Devices reachable with the Studio rail hidden=%s', (railHidden) => {
  // Use the actual App parent structure: the slot is mounted inside the
  // activity rail, whose hidden/inert state must not hide the Ops controls.
  const cockpitCss = readFileSync(join(process.cwd(), 'src/site/cockpit.css'), 'utf8')
  const rules = cockpitCss.match(/\.studio-shell \.app\[data-surface\] (?:\.ops-integrations|header\.top:has\(\.ops-integrations)[^{}]*\{[^{}]*\}/g)
  expect(rules).toHaveLength(4)
  // Keep the heartbeat stable across shell rerenders and earlier than the
  // drawer's initial clock, so opening it cannot make the device look future-dated.
  const devices = [{
    device_id: 'd1', label: 'Mac mini', hostname: 'mini.local',
    last_seen_at: new Date(Date.now() - 5000).toISOString(),
    packages: [{ package: 'homeassistant', version: 'v1', status: 'running' }],
  }]
  function OpsShell() {
    const [open, onToggle] = useState(false)
    return <SurfaceFrame scene="console" activeSurface="ops" studioShell states={STATES}
      integrations={{ servers: [], open: false, onToggle: noop }}
      devices={{ projectId: 'p1', open, onToggle, devices }}>
      <div className="studio-shell">
        <style>{rules.join('\n')}</style>
        <div className="app" data-surface="ops" data-studio-shell="cockpit" data-environment-panel="none">
          <header className="top"><div className="who" /></header>
          <div className="rail-stack" id="project-workspace-activity" hidden={railHidden}
            inert={railHidden ? '' : undefined} aria-hidden={railHidden || undefined}>
            <SurfaceFrame.Integrations />
          </div>
        </div>
      </div>
    </SurfaceFrame>
  }
  const { container, getAllByRole, getByRole, queryByRole } = render(<OpsShell />)
  const header = container.querySelector('header.top .who')
  const trigger = within(header).getByRole('button', { name: /Devices/ })
  expect(getAllByRole('button', { name: /Devices/ })).toHaveLength(1)
  expect(within(header).getByRole('button', { name: /Linked services/ }).parentElement.nextElementSibling).toBe(trigger.parentElement)
  expect(trigger).toBeVisible()
  expect(trigger.closest('[hidden], [inert], [aria-hidden="true"]')).toBeNull()
  // jsdom does not lay out boxes. Assert real CSS's positive size floor
  // instead of mocking getBoundingClientRect and pretending to measure it.
  expect(getComputedStyle(trigger).minWidth).toBe('44px')
  expect(getComputedStyle(trigger).minHeight).toBe('44px')
  expect(queryByRole('dialog', { name: 'Devices' })).toBeNull()
  fireEvent.click(trigger)
  expect(trigger).toHaveAttribute('aria-expanded', 'true')
  const drawer = getByRole('dialog', { name: 'Devices' })
  expect(drawer).toBeVisible()
  expect(drawer.closest('[hidden], [inert], [aria-hidden="true"]')).toBeNull()
  expect(getComputedStyle(drawer).position).toBe('fixed')
  expect(getComputedStyle(drawer).overflowY).toBe('auto')
  expect(within(drawer).getAllByText('Mac mini')).toHaveLength(1)
  expect(within(drawer).getByRole('region', { name: 'Home Assistant setup' })).toBeVisible()
  expect(within(drawer).getByRole('button', { name: 'Load light entities' })).toBeVisible()
  fireEvent.click(within(drawer).getByRole('button', { name: 'Close devices panel' }))
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  expect(queryByRole('region', { name: 'Home Assistant setup' })).toBeNull()
  expect(trigger).toHaveFocus()
})

if (!CAPTURE) it.each(['browser', 'ios'])('%s uses a compact inspector in the cockpit and retains the paper frame outside it', (surface) => {
  const { container, rerender } = render(studioFrame(surface))
  expect(sequence(container)).toEqual(FIXTURE[`console:${surface}`].studioFrame)
  expect(container.querySelector('.tc-product-frame')).toBeNull()
  expect(container.querySelector('#product-surface-panel').getAttribute('aria-labelledby')).toBe(`product-surface-tab-${surface}`)
  expect(container.querySelector('details').open).toBe(false)
  rerender(<SurfaceFrame scene="console" activeSurface={surface} states={STATES} workspaceProject={EMPTY_WORKSPACE_PROJECT}>
    <SurfaceFrame.Frame />
  </SurfaceFrame>)
  expect(container.querySelector('.tc-product-frame')).not.toBeNull()
  expect(container.querySelector('.studio-profile-info')).toBeNull()
})

it('forwards studio presentation and explicit demo state to plan and project slots', () => {
  const workspaceProject = deriveWorkspaceProjectState({ drawingName: 'demo', mock: true })
  const { container } = render(
    <SurfaceFrame scene="console" activeSurface="browser" states={STATES} workspaceProject={workspaceProject} boardPresentation studioPresentation mock entitlement={{ mock: true, placement: 'inline' }}>
      <SurfaceFrame.Frame />
      <SurfaceFrame.Entitlement />
    </SurfaceFrame>,
  )
  expect(container.querySelector('.ent-head').textContent).toContain('Offline demo')
  expect(container.querySelector('h1').nextElementSibling.textContent).toBe('Offline demo: workspace project creation is unavailable.')
  expect(container.querySelectorAll('#surface-project-reason')).toHaveLength(1)
  expect(container.querySelector('#surface-project-reason').textContent).toBe('Creating a workspace project is unavailable in this offline demo.')
})

it('forwards the opt-in board presentation and heading ref through the frame slot', () => {
  const headingRef = { current: null }
  const { container } = render(
    <SurfaceFrame scene="console" activeSurface="browser" states={STATES} workspaceProject={EMPTY_WORKSPACE_PROJECT} boardPresentation headingRef={headingRef}>
      <SurfaceFrame.Frame />
    </SurfaceFrame>,
  )
  expect(container.querySelectorAll('h1')).toHaveLength(1)
  expect(container.querySelector('h1').textContent).toBe('Project board')
  expect(headingRef.current).toBe(container.querySelector('h1'))
  expect(headingRef.current.tabIndex).toBe(-1)
})

// Console posture. `studio` is App's useStudioGround() truthiness; the rest are
// App.jsx:2257/2264/2284 postures. wide + collapsed is the shipped default.
const POSTURE = Object.freeze({
  studio: true,
  navExpanded: false,
  onNavExpand: noop,
  wideViewport: true,
  jobRailExpanded: false,
  onJobRailExpand: noop,
  onJobRailCollapse: noop,
})

// --- depth-first element sequence -----------------------------------------
// tag + className + testid, in document order. Text is deliberately excluded:
// this pin is about STRUCTURE and identity hooks, which is what a CSS rule, a
// screenshot row and a Playwright locator all key off.
//
// Slice 4b, the ONE named exclusion: the continuity HOST. SiteRoot's
// ContinuityStore renders the rail and the sign-out into a host <div> the
// nav adopts right after the tablist, and landing.css gives that host
// `display: contents`, so it generates no box: the rail and the button are
// the nav's flex items exactly as when the tabs rendered them inline. The
// walker flattens it (its children are walked in place; the host itself is
// not emitted), which is the same view the browser's box tree has, and the
// fixture captured before 4a stays the oracle. site/continuityHoist.test.jsx
// pins the host's class, its CSS rule, and the byte-identical markup inside.
function sequence(node) {
  const out = []
  const walk = (el) => {
    for (const child of el.children) {
      if (child.classList.contains(CONTINUITY_HOST_CLASS)) { walk(child); continue }
      out.push([
        child.tagName.toLowerCase(),
        child.getAttribute('class') || '',
        child.getAttribute('data-testid') || '',
      ].join('|'))
      walk(child)
    }
  }
  walk(node)
  return out
}

// The scene's publish, transcribed: SurfaceFrame calls useContinuityPublish
// with these five fields (SurfaceFrame.jsx); this stand-in does the same so
// the transcription of today's TABS mount carries the same data through the
// same store path without mounting a frame (which would be testing the
// subject with itself).
function Published({ activeSurface, workspaceProject = null, catalog = null, signedIn = false, onSignOut = null, children }) {
  useContinuityPublish({ activeSurface, workspaceProject, catalog, signedIn, onSignOut })
  return children
}

// Every slot renders inside ONE store, the way SiteRoot mounts every scene
// (slice 4b). The store adds no element to the slot's subtree; the rail and
// the sign-out appear where the tabs adopt the host and nowhere else.
function slotSequence(element) {
  const { container, unmount } = render(<div><ContinuityStore>{element}</ContinuityStore></div>)
  const seq = sequence(container.firstChild)
  unmount()
  return seq
}

// ---------------------------------------------------------------------------
// TODAY, transcribed. Every branch below is the pre-slice-4a source; the
// citation is the line on origin/main 1a6d6630.
// ---------------------------------------------------------------------------

/** App.jsx's console mounts. `studioGround`/`drafting`/`wideViewport` are the
 *  scene locals the gates read; `drafting` is contract.chrome.cockpit
 *  (App.jsx:2309) and `jobSpine` is rails.right === 'job-spine' (App.jsx:2314). */
function todayConsole(activeSurface) {
  const slots = surfaceContract(activeSurface)
  const studioGround = POSTURE.studio
  const drafting = slots.chrome.cockpit
  const jobSpine = slots.rails.right === 'job-spine'
  const { wideViewport, jobRailExpanded } = POSTURE
  return {
    // App.jsx:2868-2873. Slice 4b: the rail's data and the sign-out are
    // PUBLISHED (App passes no signedIn, so no sign-out), and the tabs adopt
    // the store's host; the element sequence is the pre-4b one.
    tabs: (
      <Published activeSurface={activeSurface} workspaceProject={EMPTY_WORKSPACE_PROJECT} catalog={CATALOG}>
        <ProductSurfaceTabs
          activeSurface={activeSurface}
          states={STATES}
          onSelect={noop}
        />
      </Published>
    ),
    // App.jsx:2898-2910
    frame: slots.chrome.productFrame ? (
      <ProductSurfaceFrame
        activeSurface={activeSurface}
        states={STATES}
        catalog={CATALOG}
        catalogError={null}
        workspaceProject={EMPTY_WORKSPACE_PROJECT}
        onCreateProject={noop}
        projectSlot={slots.chrome.projectSlot === 'ios-surface' ? PROJECT_SLOT : null}
      />
    ) : null,
    // App.jsx:3376-3388 — the inline mount, null on a wide drafting surface.
    entitlementInline: studioGround && drafting && wideViewport ? null : (
      <EntitlementGate {...ENTITLEMENTS} />
    ),
    // App.jsx:3263-3268 — the properties dock's Plan section, reached only
    // under studioGround && dockSections && wideViewport (App.jsx:3251).
    entitlementDocked: studioGround && slots.rails.dock && wideViewport ? (
      <EntitlementGate {...ENTITLEMENTS} />
    ) : null,
    // App.jsx:3457 — the PromptBox stands here (sentinel; see COMMAND_BAR).
    commandBar: COMMAND_BAR(),
    // App.jsx:3505-3521
    jobRail: (
      <JobRail
        mock={JOBS.mock}
        jobs={JOBS.jobs}
        currentJob={JOBS.currentJob}
        inflight={JOBS.inflight}
        reattaching={JOBS.reattaching}
        onSelectJob={JOBS.onSelectJob}
        spine={!!studioGround && jobSpine && wideViewport && !jobRailExpanded}
        onExpand={studioGround && jobSpine ? noop : undefined}
        onCollapse={studioGround && jobSpine && jobRailExpanded ? noop : undefined}
      />
    ),
    // App.jsx:3502
    toast: <Toast toast={TOAST.toast} onDone={TOAST.onDone} />,
    // App.jsx:3578
    cockpit: studioGround && drafting ? <StatusToggles /> : null,
  }
}

/** ToolCast.jsx's stage mounts. No posture, no cockpit band; the frame covers
 *  the declared frame branch and the ios-surface project slot (D1). */
function todayStage(activeSurface) {
  const slots = surfaceContract(activeSurface)
  return {
    // ToolCast.jsx:1422-1430 — the stage passes signedIn/onSignOut (slice
    // 4b: published to the store, adopted by the tabs; see todayConsole).
    tabs: (
      <Published activeSurface={activeSurface} workspaceProject={EMPTY_WORKSPACE_PROJECT} catalog={CATALOG} signedIn onSignOut={noop}>
        <ProductSurfaceTabs
          activeSurface={activeSurface}
          states={STATES}
          onSelect={noop}
        />
      </Published>
    ),
    // ToolCast.jsx:2138-2147
    frame: (slots.chrome.stageBranch === 'frame'
      || (slots.chrome.productFrame && slots.chrome.projectSlot === 'ios-surface')) ? (
      <ProductSurfaceFrame
        activeSurface={activeSurface}
        states={STATES}
        catalog={CATALOG}
        catalogError={null}
        workspaceProject={EMPTY_WORKSPACE_PROJECT}
        onCreateProject={noop}
        projectSlot={null}
      />
    ) : null,
    // ToolCast.jsx:1893-1898 — always inline, inside the trust panel.
    entitlementInline: <EntitlementGate {...ENTITLEMENTS} />,
    entitlementDocked: null,
    // ToolCast.jsx:1954 — the .tc-bar block (sentinel; see COMMAND_BAR).
    commandBar: COMMAND_BAR(),
    // ToolCast.jsx:1759-1766 — no spine props at all.
    jobRail: (
      <JobRail
        mock={JOBS.mock}
        jobs={JOBS.jobs}
        currentJob={JOBS.currentJob}
        inflight={JOBS.inflight}
        reattaching={JOBS.reattaching}
        onSelectJob={JOBS.onSelectJob}
      />
    ),
    // ToolCast.jsx:2040
    toast: <Toast toast={TOAST.toast} onDone={TOAST.onDone} />,
    // The stage has no drafting status band.
    cockpit: null,
  }
}

// --- the same six elements, through the frame ------------------------------

function framed(activeSurface, { console: isConsole }) {
  const common = {
    scene: isConsole ? 'console' : 'stage',
    activeSurface,
    states: STATES,
    catalog: CATALOG,
    catalogError: null,
    workspaceProject: EMPTY_WORKSPACE_PROJECT,
    onSelect: noop,
    onCreateProject: noop,
    session: null,
    entitlement: null,
    commandBar: COMMAND_BAR,
    jobRail: JOBS,
    toast: TOAST,
  }
  const slots = surfaceContract(activeSurface)
  const props = isConsole
    ? {
      ...common,
      posture: POSTURE,
      projectSlot: slots.chrome.projectSlot === 'ios-surface' ? PROJECT_SLOT : null,
      // App declares the ONE placement its two mounts used to spell twice.
      entitlement: {
        ...ENTITLEMENTS,
        placement: POSTURE.studio && slots.chrome.cockpit && POSTURE.wideViewport ? 'docked' : 'inline',
      },
    }
    : {
      ...common,
      posture: null,
      projectSlot: null,
      signedIn: true,
      onSignOut: noop,
      entitlement: { ...ENTITLEMENTS, placement: 'inline' },
    }
  const wrap = (child) => <SurfaceFrame {...props}>{child}</SurfaceFrame>
  return {
    tabs: wrap(<SurfaceFrame.Tabs />),
    frame: wrap(<SurfaceFrame.Frame />),
    entitlementInline: wrap(<SurfaceFrame.Entitlement at="inline" />),
    entitlementDocked: wrap(<SurfaceFrame.Entitlement at="docked" />),
    commandBar: wrap(<SurfaceFrame.CommandBar />),
    jobRail: wrap(<SurfaceFrame.JobRail />),
    toast: wrap(<SurfaceFrame.Toast />),
    cockpit: wrap(<SurfaceFrame.Cockpit />),
  }
}

const SLOTS = [
  'tabs', 'frame', 'entitlementInline', 'entitlementDocked',
  'commandBar', 'jobRail', 'toast', 'cockpit',
]
const SURFACES = ['browser', 'cad', 'solar', 'ios']
const CASES = [
  ...SURFACES.map((id) => ({ key: `console:${id}`, surface: id, console: true })),
  ...SURFACES.map((id) => ({ key: `stage:${id}`, surface: id, console: false })),
]

function capture(built) {
  const out = {}
  for (const slot of SLOTS) out[slot] = slotSequence(built[slot])
  return out
}

// A plain `if`, not describe.runIf: runIf registers a SKIPPED suite when the
// env var is unset, and the web-vitest gate fails closed on any skip outside
// its allowlist. With `if`, nothing is registered on an ordinary run.
if (CAPTURE) {
  describe('fixture capture (SURFACE_FRAME_CAPTURE=1)', () => {
    it('writes the transcription of today to disk', () => {
      const out = {}
      for (const testCase of CASES) {
        out[testCase.key] = capture(
          testCase.console ? todayConsole(testCase.surface) : todayStage(testCase.surface),
        )
      }
      for (const surface of ['browser', 'ios']) out[`console:${surface}`].studioFrame = slotSequence(studioFrame(surface))
      writeFileSync(FIXTURE_PATH, `${JSON.stringify(out, null, 2)}\n`)
    })
  })
}

// ---------------------------------------------------------------------------
// DELIBERATE DIVERGENCES from the frozen fixture.
//
// The fixture is EVIDENCE: bytes captured on the untouched worktree at
// origin/main 1a6d6630, before slice 4a edited anything. Regenerating it to
// clear a failure would destroy exactly the property that makes it evidence,
// and would re-capture every OTHER row from today's code at the same time.
//
// So a slice that changes the shell ON PURPOSE records the change here, one
// scene:surface:slot at a time, with the reason. Every row not listed is
// still compared against the frozen bytes, unchanged.
const DIVERGENCES = {
  // D1, ios-shell-convergence: the stage now renders the declared iOS frame.
  // Real render of the declared iOS product frame captured on this tree; the frozen fixture stays evidence from the untouched worktree.
  'stage:ios': { frame: [
    'section|tc-product-frame|',
    'div|tc-product-morph|',
    'div|tc-product-frame-head|',
    'span||',
    'strong||',
    'h1||',
    'p||',
    'div|tc-product-project|',
    'div|tc-product-columns|',
    'div||',
    'h2||',
    'ul||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'div||',
    'h2||',
    'div||surface-capabilities-live',
    'p|tc-product-catalog-count|',
    'ul||',
    'li||',
    'strong||',
    'span||',
    'li||',
    'strong||',
    'span||',
    'p|tc-product-note|',
  ] },
  // P1 studio-shell pass: solar declared chrome.productFrame TRUE, which put
  // a 450px opaque marketing card in the console's flow over solar's OWN
  // ribbon, document band and canvas (measured y=28..478 at 1512x950; ground
  // top y=155; document band pushed from y~123 to y=585). Solar IS the CAD
  // workspace on the solar tool set (operator directive 2026-09-01), so the
  // contract now says false and this slot renders nothing — the same empty
  // sequence console:cad has always had. See productSurfaces.js's solar
  // record and surfaceGates.test.js's own DIVERGENCES table.
  'console:solar': { frame: [] },
  // C-04B added measurement and selection to Solar's familyIds. This
  // catalog has measurement, so the stage frame lists one more featured
  // family than the frozen fixture: one li with a strong and a span.
  // The fixture remains evidence from the untouched worktree.
  'stage:solar': { frame: [
    'section|tc-product-frame|',
    'div|tc-product-morph|',
    'div|tc-product-frame-head|',
    'span||',
    'strong||',
    'h1||',
    'p||',
    'div|tc-product-project|',
    'div|tc-product-project-state|surface-project-state',
    'strong||',
    'p||',
    'div|tc-product-columns|',
    'div||',
    'h2||',
    'ul||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'li||',
    'div||',
    'h2||',
    'div||surface-capabilities-live',
    'p|tc-product-catalog-count|',
    'ul||',
    'li||',
    'strong||',
    'span||',
    'li||',
    'strong||',
    'span||',
    'p|tc-product-note|',
  ] },
}

// Ops intentionally adds one tab after the four captured profiles in each
// historical case. Assert that exact prefix before inserting at its boundary;
// keep the captured continuity rail, sign-out and every other slot untouched.
if (!CAPTURE) {
  const capturedTabPrefix = [
    'nav|tc-product-nav|',
    'div|tc-product-tabs|',
    'button||', 'span||', 'small||',
    'button||', 'span||', 'small||',
    'button||', 'span||', 'small||',
    'button||', 'span||', 'small||',
  ]
  for (const { key } of CASES) {
    const tabs = FIXTURE[key].tabs
    expect(tabs.slice(0, capturedTabPrefix.length)).toEqual(capturedTabPrefix)
    expect(tabs[capturedTabPrefix.length]).toBe('div|tc-continuity|continuity-rail')
    DIVERGENCES[key] = {
      ...DIVERGENCES[key],
      tabs: [
        ...tabs.slice(0, capturedTabPrefix.length),
        'button||', 'span||', 'small||',
        // Estimator tab is an external link on the console (scene 'app') only.
        ...(key.startsWith('console:') ? ['a|tc-product-tab-link|', 'span||', 'span||', 'small||'] : []),
        ...tabs.slice(capturedTabPrefix.length),
      ],
    }
  }
}

/** The expectation for one slot: the frozen fixture, unless this slot is a
 *  recorded divergence. Never falls back silently — a key that names a slot
 *  the fixture does not have would be a typo that quietly disabled a row. */
function expected(key, slot) {
  const override = DIVERGENCES[key]
  if (override && slot in override) return override[slot]
  return FIXTURE[key][slot]
}

/** Every slot of one case, divergences applied. */
function expectedCase(key) {
  const out = {}
  for (const slot of SLOTS) out[slot] = expected(key, slot)
  return out
}

describe.skipIf(CAPTURE)('SurfaceFrame — zero visual change against the captured shell', () => {
  it('the fixture covers every scene x surface case', () => {
    expect(Object.keys(FIXTURE).sort()).toEqual(CASES.map((c) => c.key).sort())
  })

  describe('1. the transcription still matches the frozen fixture', () => {
    for (const testCase of CASES) {
      it(`${testCase.key} renders today's captured element sequence`, () => {
        const originalHref = window.location.href
        try {
          // The console transcription is App's tab band, which renders at /app (jsdom starts at '/').
          if (testCase.console) window.history.replaceState({}, '', '/app')
          const built = testCase.console ? todayConsole(testCase.surface) : todayStage(testCase.surface)
          expect(capture(built)).toEqual(expectedCase(testCase.key))
        } finally {
          window.history.replaceState({}, '', originalHref)
        }
      })
    }
  })

  describe('2. SurfaceFrame reproduces it slot for slot', () => {
    for (const testCase of CASES) {
      const built = () => framed(testCase.surface, { console: testCase.console })
      for (const slot of SLOTS) {
        it(`${testCase.key} · ${slot}`, () => {
          expect(slotSequence(built()[slot])).toEqual(expected(testCase.key, slot))
        })
      }
    }
  })

  it('every recorded divergence names a real case and slot, and actually diverges', () => {
    // A divergence table is dangerous in exactly two ways: a typo'd key that
    // silently overrides nothing, and an entry left behind after the shell
    // moved back, which would then be pinning the fixture's own value while
    // claiming to be an exception. Both are caught here.
    for (const [key, slots] of Object.entries(DIVERGENCES)) {
      expect(Object.keys(FIXTURE)).toContain(key)
      for (const [slot, value] of Object.entries(slots)) {
        expect(SLOTS).toContain(slot)
        expect(value).not.toEqual(FIXTURE[key][slot])
      }
    }
    // And the one we expect today, by name, so silently emptying the table
    // (which would make every row above compare to the frozen bytes again,
    // and fail) cannot be mistaken for "the divergence was reverted".
    expect(DIVERGENCES['console:solar'].frame).toEqual([])
    expect(FIXTURE['console:solar'].frame.length).toBeGreaterThan(0)
  })

  it('the sequence probe would catch a changed class name (positive control)', () => {
    // Without this a serializer that returned [] for everything would report
    // GREEN for every row above.
    const a = slotSequence(<div className="x"><span className="y" /></div>)
    const b = slotSequence(<div className="x"><span className="z" /></div>)
    expect(a).not.toEqual(b)
    expect(a).toEqual(['div|x|', 'span|y|'])
  })
})

describe.skipIf(CAPTURE)('SurfaceFrame — the gates it now owns', () => {
  it('D1 stage ios renders the declared product frame with the ios project slot inside it', () => {
    const { container, getByTestId } = render(
      <SurfaceFrame scene="stage" activeSurface="ios" states={STATES}
        catalog={CATALOG} workspaceProject={EMPTY_WORKSPACE_PROJECT} projectSlot={PROJECT_SLOT}>
        <SurfaceFrame.Frame />
      </SurfaceFrame>,
    )
    const frame = container.querySelector('.tc-product-frame')
    expect(frame).not.toBeNull()
    expect(frame).toContainElement(getByTestId('ios-project-slot'))
  })

  it('a slot mounted outside a frame renders nothing instead of throwing', () => {
    // Fail closed. The alternative is a ReferenceError inside a scene's tree.
    for (const Slot of [
      SurfaceFrame.Tabs, SurfaceFrame.Frame, SurfaceFrame.Entitlement,
      SurfaceFrame.CommandBar, SurfaceFrame.JobRail, SurfaceFrame.Toast,
      SurfaceFrame.Cockpit,
    ]) {
      expect(slotSequence(<Slot />)).toEqual([])
    }
  })

  it('the stage never renders the cockpit toggles, on any surface', () => {
    for (const id of SURFACES) {
      expect(slotSequence(framed(id, { console: false }).cockpit)).toEqual([])
    }
  })

  it('the console renders the cockpit toggles exactly where the contract declares one', () => {
    for (const id of SURFACES) {
      const rendered = slotSequence(framed(id, { console: true }).cockpit).length > 0
      expect(rendered).toBe(surfaceContract(id).chrome.cockpit)
    }
  })

  it('the job rail is spined exactly where rails.right declares a spine', () => {
    for (const id of SURFACES) {
      const { container, unmount } = render(
        <div>{framed(id, { console: true }).jobRail}</div>,
      )
      const spined = !!container.querySelector('[data-spine="true"], .job-spine')
        || container.innerHTML.includes('job-rail-spine')
      expect(spined).toBe(surfaceContract(id).rails.right === 'job-spine')
      unmount()
    }
  })

  it('the entitlement gate renders at exactly one declared placement', () => {
    for (const id of SURFACES) {
      const built = framed(id, { console: true })
      const inline = slotSequence(built.entitlementInline).length > 0
      const docked = slotSequence(built.entitlementDocked).length > 0
      expect(inline !== docked).toBe(true)
    }
  })

  it('the command bar slot emits the scene node untouched', () => {
    const node = <section className="scene-owned" data-testid="scene-bar"><b className="inner" /></section>
    const asNode = slotSequence(
      <SurfaceFrame scene="console" activeSurface="cad" states={STATES} commandBar={node}>
        <SurfaceFrame.CommandBar />
      </SurfaceFrame>,
    )
    const asRenderProp = slotSequence(
      <SurfaceFrame scene="console" activeSurface="cad" states={STATES} commandBar={() => node}>
        <SurfaceFrame.CommandBar />
      </SurfaceFrame>,
    )
    expect(asNode).toEqual(['section|scene-owned|scene-bar', 'b|inner|'])
    expect(asRenderProp).toEqual(asNode)
  })

  // isConsole() used to infer console-vs-stage from whether `posture` was
  // null, which falls OPEN: a caller that forgot posture, or typo'd a surface
  // id into the wrong prop, silently resolved to "stage" and every
  // console-only gate below (Cockpit, the docked entitlement placement, the
  // job-rail spine) would go quiet instead of the mount failing. `scene` is
  // now a required, explicit two-value contract, validated once at the
  // provider, so a wrong scene is loud on the FIRST render, not a silently
  // wrong gate three components deep.
  describe('scene is a required, explicit contract — a wrong one throws, never falls open', () => {
    const expectInvalidScene = (element) => {
      const error = vi.spyOn(console, 'error').mockImplementation(() => {})
      try {
        expect(() => render(element)).toThrow(/scene must be 'console' or 'stage'/)
        expect(error).toHaveBeenCalled()
        for (const args of error.mock.calls) {
          expect(args.map(String).join(' ')).toMatch(/SurfaceFrame: scene must be 'console' or 'stage'|The above error occurred in the <SurfaceFrame> component/)
        }
      } finally {
        error.mockRestore()
      }
    }

    it('throws when scene is not passed at all', () => {
      expectInvalidScene(
        <SurfaceFrame activeSurface="cad" states={STATES}>
          <SurfaceFrame.Tabs />
        </SurfaceFrame>,
      )
    })

    it('throws when scene is a garbage value (e.g. a surface id typoed into it)', () => {
      expectInvalidScene(
        <SurfaceFrame scene="cad" activeSurface="cad" states={STATES}>
          <SurfaceFrame.Tabs />
        </SurfaceFrame>,
      )
    })

    it('accepts exactly "console" and "stage", nothing else', () => {
      for (const scene of ['console', 'stage']) {
        expect(() => render(
          <SurfaceFrame scene={scene} activeSurface="cad" states={STATES}>
            <SurfaceFrame.Tabs />
          </SurfaceFrame>,
        )).not.toThrow()
        cleanup()
      }
    })
  })
})

// W6-E01: the frame hands the builds feed through to the rail; the badge
// never reads it.
describe.skipIf(CAPTURE)('SurfaceFrame, the builds feed', () => {
  const queued = (id) => validateBuildRecord({
    id, lane: 'fleet', state: 'queued', title: `task ${id}`, requested_by: null, started: null,
    elapsed_ms: null, estimate_ms: null, cost_usd: null, receipts: [],
    terminal: { verified: false, promoted: false }, actions: [], status: { word: 'queued', tint: 'mut', detail: null },
  })
  const BUILDS = [queued('f1'), queued('f2')]
  const mount = (jobRail) => render(
    <SurfaceFrame scene="console" activeSurface="browser" states={STATES} jobRail={jobRail}>
      <SurfaceFrame.Builds />
      <SurfaceFrame.JobRail />
    </SurfaceFrame>,
  )

  it('passes failed-job Retry and refetch loading through to the rail in both scenes', () => {
    const job = { job_id: 'job-retry', tool: 'count-by-layer', status: 'failed', created_at: 1725400000 }
    for (const scene of ['console', 'stage']) {
      const onRetryJob = vi.fn()
      const onSelectJob = vi.fn()
      const { container, unmount } = render(
        <SurfaceFrame scene={scene} activeSurface="browser" states={STATES}
          jobRail={{ ...JOBS, jobs: [job], onSelectJob, onRetryJob, loading: true }}>
          <SurfaceFrame.JobRail />
        </SurfaceFrame>,
      )
      const retry = container.querySelector('.rail [data-action="retry"]')
      expect(retry?.textContent).toBe('Retry')
      fireEvent.click(retry)
      expect(onRetryJob).toHaveBeenCalledTimes(1)
      expect(onRetryJob.mock.calls[0][0]).toBe(job)
      expect(onSelectJob).not.toHaveBeenCalled()
      expect(getComputedStyle(container.querySelector('.rail-ledger')).opacity).toBe('0.6')
      unmount()
    }
  })

  it('E01 row14 a stale buildFeed renders its sentence inside the frame and leaves the badge count alone', () => {
    const plain = mount({ ...JOBS, builds: BUILDS })
    const badge = plain.container.querySelector('[data-testid="builds-badge"]')?.textContent
    expect(badge).toBe('2 running')
    expect(plain.container.querySelector('[data-feed="stale"]')).toBeNull()
    cleanup()

    const onRetry = vi.fn()
    const stale = mount({ ...JOBS, builds: BUILDS, buildFeed: { status: 'stale', dropped: 0, onRetry } })
    const note = stale.container.querySelector('.rail .rail-feed[data-feed="stale"]')
    expect(note?.textContent).toContain('Build list may be out of date: the last refresh failed.')
    expect(stale.container.querySelector('[data-testid="builds-badge"]')?.textContent).toBe(badge)
    expect(stale.container.querySelectorAll('.bq-card')).toHaveLength(BUILDS.length)
    fireEvent.click(note.querySelector('button'))
    expect(onRetry).toHaveBeenCalledTimes(1)
  })

  // A source read, not a render: both scenes build their own jobRail object,
  // and a host that forgets the field silently hides every feed note. The
  // workspace panel's JobRail lists workspace jobs, not the builds feed, so it
  // correctly receives no buildFeed and is not a host here. Comments are
  // blanked first, so a commented-out field fails the row.
  it('E01 row18 App and ToolCast pass buildFeed to their JobRail hosts', () => {
    const FEED = 'buildFeed: { status: buildQueue.status, dropped: buildQueue.dropped, onRetry: buildQueue.resume }'
    for (const rel of [['src', 'App.jsx'], ['src', 'site', 'ToolCast.jsx']]) {
      const source = codeOnly(readFileSync(join(process.cwd(), ...rel), 'utf8'))
      const start = source.indexOf('jobRail={')
      expect(start, rel.join('/')).toBeGreaterThan(-1)
      expect(source.indexOf('jobRail={', start + 1), rel.join('/')).toBe(-1)
      const end = source.indexOf('toast={', start)
      expect(end, rel.join('/')).toBeGreaterThan(start)
      expect(source.slice(start, end), rel.join('/')).toContain(FEED)
    }
  })
})

// B1b: the object snap mode menu is LIVE-only. Offline, the cockpit slot is
// the frozen fixture byte for byte; a live engine publication adds exactly
// the menu and its limitation line beside the OSNAP master, and going
// offline again restores the frozen sequence.
describe.skipIf(CAPTURE)('SurfaceFrame, the live object snap menu (B1b)', () => {
  const drafting = SURFACES.filter((id) => surfaceContract(id).chrome.cockpit)
  const publish = (detail) => act(() => { window.dispatchEvent(new CustomEvent('cockpit:modes', { detail })) })

  it('B1B-F01 offline status fixture preserved', () => {
    expect(drafting.length).toBeGreaterThan(0)
    for (const id of drafting) {
      const key = `console:${id}`
      const rows = slotSequence(framed(id, { console: true }).cockpit)
      expect(rows).toEqual(expected(key, 'cockpit'))
      expect(rows.length).toBeGreaterThan(0)
      expect(FIXTURE[key].cockpit.some((row) => row.includes('object-snap'))).toBe(false)
    }
  })

  it('B1B-F02 live status adds mode trigger', () => {
    for (const id of drafting) {
      const key = `console:${id}`
      const { container, unmount } = render(<div><ContinuityStore>{framed(id, { console: true }).cockpit}</ContinuityStore></div>)
      const root = container.firstChild
      expect(sequence(root)).toEqual(expected(key, 'cockpit'))
      publish({ live: true, ortho: false, osnap: true, snapModes: 23, snapLimited: false })
      const osnap = root.querySelector('[data-toggle="osnap"]')
      const menu = osnap.nextElementSibling
      expect(menu.className).toBe('object-snap')
      const trigger = menu.querySelector('button')
      expect(trigger.getAttribute('aria-label')).toBe('Object snap modes')
      expect(trigger.getAttribute('aria-haspopup')).toBe('menu')
      expect(trigger.getAttribute('aria-expanded')).toBe('false')
      expect(menu.nextElementSibling.getAttribute('data-testid')).toBe('cockpit-osnap-limited')
      // Without the two additions, the live slot is the frozen sequence.
      const stripped = root.cloneNode(true)
      for (const el of stripped.querySelectorAll('.object-snap, [data-testid="cockpit-osnap-limited"]')) el.remove()
      expect(sequence(stripped)).toEqual(expected(key, 'cockpit'))
      expect(sequence(root).length).toBe(expected(key, 'cockpit').length + sequence(menu).length + 2)
      publish({ live: false })
      expect(root.querySelector('.object-snap')).toBeNull()
      expect(sequence(root)).toEqual(expected(key, 'cockpit'))
      unmount()
    }
  })
})

// Copied from web/src/app-wiring.test.mjs: blanks comment bodies (keeping
// offsets and line breaks) and steps over string and template literals.
function codeOnly(src) {
  const chars = src.split('')
  let i = 0
  while (i < src.length) {
    const quote = src[i]
    if (quote === "'" || quote === '"' || quote === '`') {
      i++
      while (i < src.length) {
        if (src[i] === '\\') i += 2
        else if (src[i++] === quote) break
      }
    } else if (src[i] === '/' && src[i + 1] === '/') {
      i += 2
      while (i < src.length && src[i] !== '\n' && src[i] !== '\r') chars[i++] = ' '
    } else if (src[i] === '/' && src[i + 1] === '*') {
      i += 2
      while (i < src.length && !(src[i] === '*' && src[i + 1] === '/')) {
        if (src[i] !== '\n' && src[i] !== '\r') chars[i] = ' '
        i++
      }
      i += 2
    } else {
      i++
    }
  }
  return chars.join('')
}
