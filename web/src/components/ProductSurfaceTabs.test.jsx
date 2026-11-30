/**
 * Card F-7 acceptance: every surface's own frame content consumes the LIVE
 * tenant capability catalog — the same fold the CAD rail renders — never
 * hardcoded capability strings. The load-bearing assertion is change
 * detection: when the tenant catalog changes, each tab's rendered content
 * changes with it.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import ProductSurfaceTabs, { ProductSurfaceFrame } from './ProductSurfaceTabs.jsx'
import ContinuityStore from '../site/ContinuityStore.jsx'
import SurfaceFrame from '../site/SurfaceFrame.jsx'
import { DEFAULT_PRODUCT_SURFACE, PRODUCT_SURFACES, productSurfaceFromSearch, productSurfaceStates, setLabSurfaceStatus, setEstimatorSurfaceStatus, surfaceRailState } from '../site/productSurfaces.js'
import * as labSurfaceStatus from '../lab/useLabSurfaceStatus.js'
import * as estimatorSurfaceStatus from '../estimator/useEstimatorSurfaceStatus.js'
import * as surfaceOverlay from '../site/useSurfaceContract.js'
import { deriveWorkspaceProjectState } from '../site/workspaceProjectState.js'
import { AccountSignOut } from './ProductSurfaceTabs.jsx'
import { clearAccountIdentity, setAccountEmail, setAccountWorkspace } from '../auth/accountIdentity.js'

describe('account identity next to Sign out', () => {
  afterEach(() => { cleanup(); clearAccountIdentity(); localStorage.removeItem('leaf.jwt') })

  it('shows the signed-in account and workspace', () => {
    clearAccountIdentity()
    localStorage.setItem('leaf.jwt', `header.${btoa(JSON.stringify({ sub: 'account-a' }))}.signature`)
    setAccountEmail('a@example.com')
    setAccountWorkspace({ id: '1b60bef6-1234', name: 'Leaf Automation' })
    render(<AccountSignOut signedIn onSignOut={() => {}} />)
    expect(screen.getByTestId('account-identity').textContent).toBe('a@example.com · Leaf Automation (1b60bef6)')
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeVisible()
  })

  it('keeps Sign out when no account identity is available', () => {
    clearAccountIdentity()
    render(<AccountSignOut signedIn onSignOut={() => {}} />)
    expect(screen.queryByTestId('account-identity')).toBeNull()
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeVisible()
  })

  it('renders nothing when signed out even with account identity set', () => {
    localStorage.setItem('leaf.jwt', `header.${btoa(JSON.stringify({ sub: 'account-a' }))}.signature`)
    setAccountEmail('a@example.com')
    setAccountWorkspace({ id: '1b60bef6-1234', name: 'Leaf Automation' })
    const { container } = render(<AccountSignOut signedIn={false} onSignOut={() => {}} />)
    expect(container.innerHTML).toBe('')
  })
})

afterEach(cleanup)

it('ignores Estimator overlays and renders it as a new-tab link on the console only', () => {
  const originalUrl = window.location.href
  window.history.replaceState({}, '', '/app')
  const probe = vi.spyOn(estimatorSurfaceStatus, 'useEstimatorSurfaceStatus').mockReturnValue(null)
  const overlay = vi.spyOn(surfaceOverlay, 'useSurfaceConfigOverlay').mockReturnValue({ estimator: { chrome: { tab: true, rail: null } } })
  const onSelect = vi.fn()
  const expectLink = () => {
    const link = screen.getByRole('link', { name: /Estimator/ })
    expect(link).toBeVisible()
    expect(link).toHaveAttribute('href', 'https://estimator-studio-staging-973968415611.us-central1.run.app/3d/')
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    expect(link).not.toHaveAttribute('role')
    expect(screen.queryByRole('tab', { name: /Estimator/ })).toBeNull()
    return link
  }
  setEstimatorSurfaceStatus(null)
  try {
    const { rerender } = render(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={onSelect} />)
    expectLink()
    setEstimatorSurfaceStatus({ state: 'on', bindings: [{ project_id: 'bound' }] })
    rerender(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={onSelect} />)
    expectLink()
    overlay.mockReturnValue({ estimator: { chrome: { tab: false } } })
    rerender(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={onSelect} />)
    const link = expectLink()
    // The click must never select a surface. Default is cancelled only so
    // jsdom does not log its unimplemented-navigation notice.
    link.addEventListener('click', (event) => event.preventDefault(), { once: true })
    fireEvent.click(link)
    expect(onSelect).not.toHaveBeenCalled()
    overlay.mockReturnValue({ estimator: { chrome: { tab: true } } })
    window.history.replaceState({}, '', '/try')
    rerender(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={onSelect} />)
    expect(screen.queryByRole('link', { name: /Estimator/ })).toBeNull()
    expect(screen.queryByRole('tab', { name: /Estimator/ })).toBeNull()
    expect(productSurfaceFromSearch('?surface=estimator')).toBe(DEFAULT_PRODUCT_SURFACE)
  } finally {
    probe.mockRestore(); overlay.mockRestore(); setEstimatorSurfaceStatus(null)
    window.history.replaceState({}, '', originalUrl)
  }
})

it('hides the tabs only for a framed Lab embed route', () => {
  const originalUrl = window.location.href
  try {
    window.history.replaceState({}, '', '/app/lab?embed=1')
    const { rerender } = render(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={() => {}} />)
    expect(screen.getByRole('navigation', { name: 'Product workspace' })).toBeVisible()
    const self = vi.spyOn(window, 'self', 'get').mockReturnValue({})
    rerender(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={() => {}} />)
    expect(screen.queryByRole('navigation', { name: 'Product workspace' })).toBeNull()
    window.history.replaceState({}, '', '/app/lab?embed=0')
    rerender(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={() => {}} />)
    expect(screen.getByRole('navigation', { name: 'Product workspace' })).toBeVisible()
    self.mockRestore()
  } finally { window.history.replaceState({}, '', originalUrl) }
})

it.each([
  ['console', '/app', true],
  ['stage', '/try', false],
  ['stage', '/app', false],
])('gates a live Lab tab to its mounted ground: %s at %s', (scene, path, visible) => {
  const originalUrl = window.location.href
  const status = { state: 'on', posture: 'local' }
  const probe = vi.spyOn(labSurfaceStatus, 'useLabSurfaceStatus').mockReturnValue(status)
  window.history.replaceState({}, '', `${path}?surface=lab`)
  setLabSurfaceStatus(status)
  try {
    render(<SurfaceFrame scene={scene} activeSurface="cad" states={states} onSelect={() => {}} mock={false}>
      <SurfaceFrame.Tabs />
    </SurfaceFrame>)
    expect(Boolean(screen.queryByRole('tab', { name: 'Lab' }))).toBe(visible)
    expect(probe).toHaveBeenCalledWith(false)
    if (path === '/try') {
      expect(productSurfaceFromSearch(window.location.search)).toBe(DEFAULT_PRODUCT_SURFACE)
      expect(productSurfaceFromSearch(window.location.search)).toBe(productSurfaceFromSearch('?surface=unknown'))
    }
  } finally {
    cleanup()
    probe.mockRestore()
    setLabSurfaceStatus(null)
    window.history.replaceState({}, '', originalUrl)
  }
})

it('puts the studio demo creation limit at the board heading and associates one reason', () => {
  const workspaceProject = deriveWorkspaceProjectState({ drawingName: 'demo', mock: true })
  const { container } = render(<ProductSurfaceFrame activeSurface="browser" states={states} workspaceProject={workspaceProject} boardPresentation studioPresentation mock />)
  const heading = screen.getByRole('heading', { level: 1, name: 'Project board' })
  expect(heading.nextElementSibling.textContent).toBe('Offline demo: workspace project creation is unavailable.')
  const action = screen.getByTestId('surface-project-action')
  expect(action).toBeDisabled()
  expect(action).toHaveAttribute('aria-describedby', 'surface-project-reason')
  expect(container.querySelectorAll('#surface-project-reason')).toHaveLength(1)
  expect(document.getElementById('surface-project-reason').textContent).toBe('Creating a workspace project is unavailable in this offline demo.')
  expect(heading.nextElementSibling.compareDocumentPosition(action) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
})

const states = productSurfaceStates({ sessionActive: true, hasDrawing: true, apsLive: true, iosReady: false })

const catalogA = {
  families: [
    { family_id: 'measurement', label: 'Measurement', capabilities: [{ name: 'count-by-layer', label: 'Count by layer' }] },
    { family_id: 'custom', label: 'Custom authored tools', capabilities: [{ name: 'roof-pitch', label: 'Roof pitch' }] },
    { family_id: 'stringing', label: 'Stringing', capabilities: [{ name: 'string-autofill-opt', label: 'String autofill' }] },
  ],
}
const catalogB = {
  families: [
    { family_id: 'measurement', label: 'Measurement', capabilities: [{ name: 'measure-panel-area', label: 'Panel area' }] },
    { family_id: 'custom', label: 'Custom authored tools', capabilities: [{ name: 'setback-check', label: 'Setback check' }] },
    { family_id: 'stringing', label: 'Stringing', capabilities: [{ name: 'autofill-string-targets', label: 'String targets' }] },
  ],
}

// Slice 4b: the rail and the sign-out are rendered by SiteRoot's
// ContinuityStore from what the scene's SurfaceFrame publishes, and the tabs
// adopt them. `nav()` below mounts that whole path, the way a scene does,
// so every F-8 / sign-out pin here exercises the shipped wiring rather
// than props the tabs no longer take (site/continuityHoist.test.jsx pins
// the markup byte-identical to the pre-4b render).
function navInStore({ surface, workspaceProject = null, catalog = null, signedIn = false, onSignOut = null, scene = 'stage' }) {
  return (
    <ContinuityStore search={`?surface=${surface}`}>
      <SurfaceFrame
        scene={scene} activeSurface={surface} states={states} onSelect={() => {}}
        workspaceProject={workspaceProject} catalog={catalog} signedIn={signedIn} onSignOut={onSignOut}
      >
        <SurfaceFrame.Tabs />
      </SurfaceFrame>
    </ContinuityStore>
  )
}

function frame(surface, catalog, catalogError = null) {
  return (
    <ProductSurfaceFrame
      activeSurface={surface}
      states={states}
      catalog={catalog}
      catalogError={catalogError}
      projectSlot={<span>slot</span>}
      onOpenCad={() => {}}
    />
  )
}

describe('F-7: surface frames render the live tenant catalog', () => {
  it('presents one Project board heading and owns the project slot once when opted in', () => {
    const headingRef = { current: null }
    render(<ProductSurfaceFrame activeSurface="browser" states={states} catalog={catalogA}
      boardPresentation headingRef={headingRef} projectSlot={<span data-testid="caller-project-slot">Project controls</span>}
      workspaceProject={deriveWorkspaceProjectState({ openProjectId: 'p1', projectName: 'North Yard', orgId: 'o1' })} />)
    const heading = screen.getByRole('heading', { level: 1, name: 'Project board' })
    expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1)
    expect(headingRef.current).toBe(heading)
    expect(heading).toHaveAttribute('tabindex', '-1')
    expect(screen.getAllByTestId('caller-project-slot')).toHaveLength(1)
    expect(screen.getAllByTestId('surface-project-state')).toHaveLength(1)
    expect(screen.getByTestId('surface-project-state')).toHaveTextContent('North Yard')
  })

  it.each(['browser', 'solar', 'ios'])('%s content changes when the tenant catalog changes', (surface) => {
    const { rerender } = render(frame(surface, catalogA))
    const live = screen.getByTestId('surface-capabilities-live')
    const before = live.textContent
    expect(before).toContain('live tenant catalog')
    rerender(frame(surface, catalogB))
    const after = screen.getByTestId('surface-capabilities-live').textContent
    expect(after).not.toBe(before)
  })

  it('solar features the stringing, placement, measurement and selection families', () => {
    render(frame('solar', catalogA))
    const live = screen.getByTestId('surface-capabilities-live')
    expect(live.textContent).toContain('String autofill')
    // C-04B adds measurement and selection to Solar's featured families.
    expect(live.textContent).toContain('Count by layer')
  })

  it('ios presents the whole tenant catalog (a build ships the full tool set)', () => {
    render(frame('ios', catalogA))
    const live = screen.getByTestId('surface-capabilities-live')
    expect(live.textContent).toContain('Count by layer')
    expect(live.textContent).toContain('String autofill')
  })

  it('an empty featured set says so honestly and still reports the live catalog', () => {
    // C-04B includes measurement and selection in Solar, so only a non-Solar family leaves this set empty.
    const noSolar = { families: [
      { family_id: 'custom', label: 'Custom', capabilities: [{ name: 'custom-tool', label: 'Custom tool' }] },
    ] }
    render(frame('solar', noSolar))
    const live = screen.getByTestId('surface-capabilities-live')
    expect(live.textContent).toContain('No stringing or placement or measurement or selection tools are registered')
    expect(live.textContent).toContain('1 family · 1 capabilities live')
  })

  it('a catalog error degrades to an honest note, never a fake list', () => {
    render(frame('browser', null, 'families unavailable'))
    expect(screen.getByTestId('surface-capabilities-error').textContent).toContain('families unavailable')
    expect(screen.queryByTestId('surface-capabilities-live')).toBeNull()
  })

  it('an absent catalog renders a loading state, not hardcoded capabilities', () => {
    render(frame('browser', null))
    expect(screen.getByTestId('surface-capabilities-loading')).toBeTruthy()
    expect(screen.queryByTestId('surface-capabilities-live')).toBeNull()
  })

  it('F-8: the continuity rail is the SAME node across profile switches, and pulses instead of remounting', () => {
    const openProject = deriveWorkspaceProjectState({
      openProjectId: 'p-1', projectName: 'rooftop_demo', orgId: 'org-1',
    })
    const nav = (surface) => navInStore({ surface, workspaceProject: openProject, catalog: catalogA })
    const { rerender } = render(nav('browser'))
    const rail = screen.getByTestId('continuity-rail')
    expect(rail.dataset.pulse).toBe('false')
    expect(rail.textContent).toContain('rooftop_demo')
    expect(rail.textContent).toContain('3 families / 3 tools')
    rerender(nav('solar'))
    expect(screen.getByTestId('continuity-rail')).toBe(rail)
    expect(rail.dataset.pulse).toBe('true')
  })

  it('F-8: the rail renders only live data — no catalog, no counts', () => {
    render(navInStore({ surface: 'browser' }))
    const rail = screen.getByTestId('continuity-rail')
    expect(rail.textContent).toContain('no project open')
    expect(rail.textContent).not.toContain('families')
  })

  // --- F-9: the mounted drawing vs the workspace project ------------------
  // Regression guard for the 2026-09-01 production contradiction: the header
  // read "Project rooftop_demo · 2345 polylines · 4 layers" while the rail and
  // the Browser / Solar CAD cards said "No project open". Every one of them now
  // reads the SAME derivation, so the three cannot disagree again.
  const drawingOnly = deriveWorkspaceProjectState({
    openProjectId: null, projectName: null, drawingName: 'rooftop_demo', orgId: 'org-1',
  })

  it('F-9: the rail names the mounted drawing instead of claiming nothing is open', () => {
    render(navInStore({ surface: 'browser', workspaceProject: drawingOnly, catalog: catalogA }))
    const rail = screen.getByTestId('continuity-rail')
    expect(rail.dataset.projectState).toBe('drawing-only')
    expect(rail.textContent).toContain('rooftop_demo')
    expect(rail.textContent).toContain('no workspace project')
    // The exact string a pilot user read as a contradiction, gone.
    expect(rail.textContent).not.toContain('no project open')
  })

  it.each(['browser', 'solar'])('F-9: the %s card explains the split and offers the create action', (surface) => {
    const created = []
    render(
      <ProductSurfaceFrame
        activeSurface={surface}
        states={states}
        catalog={catalogA}
        catalogError={null}
        workspaceProject={drawingOnly}
        onCreateProject={(n) => created.push(n)}
      />,
    )
    const slot = screen.getByTestId('surface-project-state')
    expect(slot.dataset.projectState).toBe('drawing-only')
    expect(slot.textContent).toContain('No workspace project')
    expect(slot.textContent).toContain('open and editable in CAD')
    expect(screen.queryByTestId('surface-project-reason')).toBeNull()
    const action = screen.getByTestId('surface-project-action')
    expect(action.disabled).toBe(false)
    fireEvent.click(action)
    // The action creates a project NAMED FOR the drawing, so the two stay
    // visibly connected rather than the user having to invent a name.
    expect(created).toEqual(['rooftop_demo'])
  })

  it('F-9: a blocked create says why, instead of a silent dead-end button', () => {
    const noOrg = deriveWorkspaceProjectState({ drawingName: 'rooftop_demo', orgId: null })
    render(
      <ProductSurfaceFrame
        activeSurface="browser" states={states} catalog={catalogA} catalogError={null}
        workspaceProject={noOrg} onCreateProject={() => {}}
      />,
    )
    const action = screen.getByTestId('surface-project-action')
    const reason = screen.getByTestId('surface-project-reason')
    expect(action.disabled).toBe(true)
    expect(reason.textContent).toContain('Create a workspace first')
    // The reason must be ASSOCIATED with the control, not merely adjacent: a
    // disabled button's title is not reliably announced.
    expect(action.getAttribute('aria-describedby')).toBe(reason.id)
    expect(reason.id).toBeTruthy()
  })

  it('F-9: an open workspace project renders as the plain project name, no action', () => {
    const open = deriveWorkspaceProjectState({
      openProjectId: 'p-1', projectName: 'Maple St retrofit', drawingName: 'rooftop_demo', orgId: 'org-1',
    })
    render(
      <ProductSurfaceFrame
        activeSurface="browser" states={states} catalog={catalogA} catalogError={null}
        workspaceProject={open} onCreateProject={() => {}}
      />,
    )
    const slot = screen.getByTestId('surface-project-state')
    expect(slot.dataset.projectState).toBe('project')
    expect(slot.textContent).toBe('Maple St retrofit')
    expect(screen.queryByTestId('surface-project-action')).toBeNull()
  })

  it.each(['browser', 'solar'])(
    'F-9: the %s frame renders the state ITSELF, alongside any caller slot',
    (surface) => {
      // sol-critic RED on #888: /try passed its header switcher as projectSlot,
      // so its cards lost the explainer and the action entirely. The frame owns
      // the state now, so a caller slot composes WITH it and cannot displace it.
      render(
        <ProductSurfaceFrame
          activeSurface={surface} states={states} catalog={catalogA} catalogError={null}
          workspaceProject={drawingOnly} onCreateProject={() => {}}
          projectSlot={<span data-testid="caller-slot">switcher</span>}
        />,
      )
      expect(screen.getByTestId('caller-slot')).toBeTruthy()
      expect(screen.getByTestId('surface-project-state').textContent).toContain('No workspace project')
      expect(screen.getByTestId('surface-project-action')).toBeTruthy()
    },
  )

  it('F-9: iOS keeps its own project line — the ship lane owns that slot', () => {
    render(
      <ProductSurfaceFrame
        activeSurface="ios" states={states} catalog={catalogA} catalogError={null}
        workspaceProject={drawingOnly} onCreateProject={() => {}}
        projectSlot={<span data-testid="ios-lane">ship lane</span>}
      />,
    )
    expect(screen.getByTestId('ios-lane')).toBeTruthy()
    expect(screen.queryByTestId('surface-project-state')).toBeNull()
  })

  it('F-9: BOTH shells hand the frame the derivation — no call-site can opt out', () => {
    // The finding was a composition defect invisible to a component test, so
    // this binds the two real call sites: /app (App.jsx) and /try (ToolCast).
    //
    // Slice 4a moved the <ProductSurfaceFrame> element itself into
    // site/SurfaceFrame.jsx, so the call site each scene owns is now its ONE
    // <SurfaceFrame> mount. Same two assertions, same regex shape, pointed at
    // where the props are actually passed — plus the third leg the move
    // created: the frame must forward them, or both scenes could pass them
    // into a black hole and this pin would still read green.
    // Anchor on the MOUNT — the opening tag of the one <SurfaceFrame ...> a
    // scene renders once, whether its attributes start on the same line
    // (`<SurfaceFrame `) or wrap to the next (`<SurfaceFrame\n`) — never on a
    // slot. `src.indexOf('<SurfaceFrame')` alone also matches
    // `<SurfaceFrame.Tabs`, `<SurfaceFrame.Frame`, `<SurfaceFrame.JobRail`
    // etc. Today the mount happens to be the FIRST match in both files
    // (App.jsx mount at 2606, first slot at 2869; ToolCast.jsx mount at
    // 1502, first slot at 1539), so a bare indexOf would land correctly by
    // accident of ordering. The anchor makes mount-vs-slot an ASSERTION:
    // if a slot ever moves above the mount, an unanchored scan would slice
    // from the slot and read the mount's own props as absent; this one fails
    // loudly instead.
    // The next character after `SurfaceFrame` is what tells a mount
    // (` ` or a line break, before its attributes) from a slot (`.`, before
    // `Tabs`, `Frame`, `JobRail`...): the character class IS the assertion
    // that this is the mount, not a `<SurfaceFrame.Tabs`-shaped false anchor.
    // App.jsx is CRLF, ToolCast.jsx is LF, so match `\r` too.
    const mountAnchor = (src) => {
      const at = /<SurfaceFrame[ \r\n]/.exec(src)
      expect(at, 'no <SurfaceFrame> mount found (only slots, or none at all)').toBeTruthy()
      return at.index
    }
    for (const file of ['../App.jsx', '../site/ToolCast.jsx']) {
      const src = readFileSync(`${process.cwd()}/src/components/${file}`.replace('/components/../', '/'), 'utf8')
      const frame = src.slice(mountAnchor(src))
      expect(frame).toContain('workspaceProject={workspaceProjectState}')
      expect(frame).toContain('onCreateProject=')
    }
    const surfaceFrame = readFileSync(`${process.cwd()}/src/site/SurfaceFrame.jsx`, 'utf8')
    const forwarded = surfaceFrame.slice(surfaceFrame.indexOf('<ProductSurfaceFrame'))
    expect(forwarded).toContain('workspaceProject={frame.workspaceProject}')
    expect(forwarded).toContain('onCreateProject={frame.onCreateProject}')
  })

  it('F-9: the rail CONSUMES the derivation and never performs one', () => {
    // sol-critic finding 2: the rail used to synthesize a literal 'legacy'
    // openProjectId from a legacy prop — fabricating an identifier inside the
    // fix for fabricated state. It reads the shared frozen resting state now.
    const src = readFileSync(`${process.cwd()}/src/components/ProductSurfaceTabs.jsx`, 'utf8')
    expect(src).not.toContain('deriveWorkspaceProjectState')
    expect(src).not.toContain("'legacy'")
    render(navInStore({ surface: 'browser' }))
    expect(screen.getByTestId('continuity-rail').dataset.projectState).toBe('empty')
  })

  it('F-9: an omitted workspaceProject degrades to the honest empty state, not to nothing', () => {
    // sol-critic finding 2: the prop defaulted to null and the frame then
    // rendered NO state, so a call site could silently drop it. Omission is a
    // stated empty state now; it can never be silence.
    render(
      <ProductSurfaceFrame
        activeSurface="browser" states={states} catalog={catalogA} catalogError={null}
      />,
    )
    const slot = screen.getByTestId('surface-project-state')
    expect(slot.dataset.projectState).toBe('empty')
    expect(slot.textContent).toContain('No project open')
  })

  it('F-9: a create with no handler is disabled WITH a stated blocker', () => {
    // sol-critic finding 3: `disabled` counted the missing handler but the
    // reason did not, so this rendered a dead button with no explanation —
    // the exact dead end this slot replaced.
    render(
      <ProductSurfaceFrame
        activeSurface="browser" states={states} catalog={catalogA} catalogError={null}
        workspaceProject={drawingOnly}
      />,
    )
    const action = screen.getByTestId('surface-project-action')
    expect(action.disabled).toBe(true)
    const reason = screen.getByTestId('surface-project-reason')
    expect(reason.textContent).toContain('not wired to create projects')
    expect(action.getAttribute('aria-describedby')).toBe(reason.id)
  })

  // Regression guard: PR #888 fixed the header/rail/card contradiction over
  // "is a project open" but left this note (just below the WorkspaceProjectSlot
  // explainer) asserting project-scoped capabilities were already live no
  // matter what the slot above it said. It must never claim "are live" while
  // state.kind is 'drawing-only' or 'empty' — only while a project is open.
  it.each([
    ['empty', deriveWorkspaceProjectState({})],
    ['drawing-only', drawingOnly],
  ])('F-9: the browser note never claims project-scoped capabilities are live while state is %s', (_kind, state) => {
    render(
      <ProductSurfaceFrame
        activeSurface="browser" states={states} catalog={catalogA} catalogError={null}
        workspaceProject={state} onCreateProject={() => {}}
      />,
    )
    const note = screen.getByTestId('browser-composition-note')
    expect(note.textContent).not.toContain('are live')
    expect(note.textContent).toContain('Create a workspace project')
  })

  it('F-9: the browser note reads present-tense once a workspace project is open', () => {
    const open = deriveWorkspaceProjectState({
      openProjectId: 'p-1', projectName: 'Maple St retrofit', drawingName: 'rooftop_demo', orgId: 'org-1',
    })
    render(
      <ProductSurfaceFrame
        activeSurface="browser" states={states} catalog={catalogA} catalogError={null}
        workspaceProject={open} onCreateProject={() => {}}
      />,
    )
    const note = screen.getByTestId('browser-composition-note')
    expect(note.textContent).toContain('are available together in this project')
    expect(note.textContent).not.toContain('Create a workspace project')
  })

  it('F-9: rail and card agree — one derivation, never two answers on one screen', () => {
    render(
      <>
        {navInStore({ surface: 'browser', workspaceProject: drawingOnly, catalog: catalogA })}
        <ProductSurfaceFrame
          activeSurface="browser" states={states} catalog={catalogA} catalogError={null}
          workspaceProject={drawingOnly} onCreateProject={() => {}}
        />
      </>,
    )
    expect(screen.getByTestId('continuity-rail').dataset.projectState)
      .toBe(screen.getByTestId('surface-project-state').dataset.projectState)
  })

  it('F-8: every new motion rule is disabled under prefers-reduced-motion', () => {
    const css = readFileSync(`${process.cwd()}/src/site/landing.css`, 'utf8')
    const reduced = css.split('@media (prefers-reduced-motion: reduce)')[1] || ''
    expect(reduced).toContain('.tc-product-morph { animation: none; }')
    expect(reduced).toContain('.tc-continuity[data-pulse="true"] .tc-continuity-item { animation: none; }')
    expect(reduced).toContain('.tc-product-tabs button { transition: none; }')
    for (const selector of [
      '.studio-ground > [data-ground-phase="leaving"]',
      '.studio-ground > [data-ground-phase="entering"]',
      '.studio-shell .app[data-studio-transition="out"]',
      '.studio-shell .app[data-studio-transition="in"]',
    ]) {
      const start = reduced.indexOf(selector)
      expect(start).toBeGreaterThanOrEqual(0)
      expect(reduced.slice(start, reduced.indexOf('}', start))).toContain('animation: none;')
    }
  })

  it('F-8: the frame morph wrapper keys on the surface so switches animate', () => {
    const src = readFileSync(`${process.cwd()}/src/components/ProductSurfaceTabs.jsx`, 'utf8')
    expect(src).toContain('key={surface.id} className="tc-product-morph"')
  })

  // --- persistent sign-out affordance ---------------------------------
  // 2026-09-02 reconciliation (row B11): the deployed /try console had no
  // reachable sign-out control, only a toast buried behind Trust panel ->
  // Account details. The nav is the ONE always-mounted element that never
  // remounts across a surface switch (same F-8 node-identity contract as
  // the continuity rail), so it is the persistent home for the control.
  it('renders no sign-out control when signed out', () => {
    render(navInStore({ surface: 'browser', signedIn: false, onSignOut: () => {} }))
    expect(screen.queryByRole('button', { name: /sign out/i })).toBeNull()
  })

  it('renders no sign-out control when signed in but no handler is wired', () => {
    render(navInStore({ surface: 'browser', signedIn: true }))
    expect(screen.queryByRole('button', { name: /sign out/i })).toBeNull()
  })

  it('renders a persistent sign-out control when signed in, and invokes signOut on click', () => {
    const signOut = []
    render(navInStore({ surface: 'browser', signedIn: true, onSignOut: () => signOut.push(true) }))
    const btn = screen.getByRole('button', { name: /sign out/i })
    fireEvent.click(btn)
    expect(signOut).toEqual([true])
  })

  it('the sign-out control survives a surface switch on the same always-mounted nav', () => {
    const onSignOut = () => {}
    const nav = (surface) => navInStore({ surface, signedIn: true, onSignOut })
    const { rerender } = render(nav('browser'))
    const before = screen.getByRole('button', { name: /sign out/i })
    rerender(nav('solar'))
    expect(screen.getByRole('button', { name: /sign out/i })).toBe(before)
  })

  it('no hardcoded per-surface capability strings survive in the sources', () => {
    const tabs = readFileSync(`${process.cwd()}/src/components/ProductSurfaceTabs.jsx`, 'utf8')
    const surfaces = readFileSync(`${process.cwd()}/src/site/productSurfaces.js`, 'utf8')
    for (const src of [tabs, surfaces]) {
      expect(src).not.toContain('additions')
      expect(src).not.toContain('Solar automations')
      expect(src).not.toContain('Browser artifacts')
      expect(src).not.toContain('not loaded yet')
    }
  })
})

// ---------------------------------------------------------------------------
// Slice 5b: the band renders one tab per surface that DECLARES one, and Sheets
// declares none. Sheets remains absent alongside the five studio profiles.
// ---------------------------------------------------------------------------
describe('slice 5b: the tab band renders only tab-declaring surfaces', () => {
  it('renders exactly the five studio tabs, in default order, and no Sheets tab', () => {
    render(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={() => {}} />)
    const tabs = screen.getAllByRole('tab')
    expect(tabs.map((tab) => tab.dataset.surface)).toEqual(['browser', 'cad', 'solar', 'ios', 'ops'])
    expect(tabs).toHaveLength(5)
    expect(screen.queryByRole('tab', { name: 'Sheets' })).toBeNull()
    expect(document.querySelector('[data-surface="sheets"]')).toBeNull()
  })

  it('renders one tab per tab-declaring record, derived, not a hardcoded five', () => {
    // Derive the default band with the same pending-rail visibility rule.
    const declared = PRODUCT_SURFACES.filter(({ id, contract }) => contract.chrome.tab && surfaceRailState(id, null))
    render(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={() => {}} />)
    expect(screen.getAllByRole('tab').map((tab) => tab.dataset.surface))
      .toEqual(declared.map(({ id }) => id))
    // Not vacuous: the manifest really does ship a record the band skips.
    expect(declared.length).toBeLessThan(PRODUCT_SURFACES.length)
    expect(PRODUCT_SURFACES.some(({ id }) => id === 'sheets')).toBe(true)
  })

  it('every rendered tab reads a real status row (no undefined label)', () => {
    render(<ProductSurfaceTabs activeSurface="cad" states={states} onSelect={() => {}} />)
    for (const tab of screen.getAllByRole('tab')) {
      expect(tab.querySelector('small').textContent.trim()).not.toBe('')
    }
  })
})
