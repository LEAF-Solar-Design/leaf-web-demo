// @vitest-environment node
//
// Source pins for the W3 one-shell mount (docs/convergence/ACCEPTANCE.md).
// Each pin names a contract whose loss is silent at build time: the rollback
// arm drifting from the shipped shell, the auth-callback deferral slipping
// below the shell branch, the portal regrowing a null-ground inline Viewer, or
// the studio shell adopting the dark-token .stage-root class before W4's
// re-pin work. Normalized to LF (Windows checkout is CRLF) and pinned on
// COMMENT-STRIPPED source, so a commented-out copy of the required code can
// never satisfy a pin after the live code is deleted (panel finding).
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { STUDIO_DRAWERS } from '../lib/studioDrawers.js'

const raw = (rel) => readFileSync(new URL(rel, import.meta.url), 'utf8').replace(/\r\n/g, '\n')

// Strip block comments, JSX comment braces, and full-line // comments. Not a
// parser: it leaves `//` inside string literals (URLs) alone by only removing
// lines whose first non-space characters are `//`.
export function stripComments(src) {
  return src
    .replace(/\{\s*\/\*[\s\S]*?\*\/\s*\}/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^[ \t]*\/\/.*$/gm, '')
}

const read = (rel) => stripComments(raw(rel))

const viewerPortalPattern = /studioGround\s*\?\s*createPortal\(<div className="studio-ground-viewer"[\s\S]{0,600}?\bhidden=\{effectiveGround !== 'drawing' && leavingGround !== 'drawing'\}[\s\S]{0,600}?>\{viewerEl\}<\/div>,\s*studioGround\)\s*:\s*null/

// The studio-shell JSX block: from the host div to the sheets arm.
function studioArm(src) {
  const start = src.indexOf('<div className="studio-shell"')
  const end = src.indexOf(") : scene === 'sheets'", start)
  expect(start).toBeGreaterThan(-1)
  expect(end).toBeGreaterThan(start)
  return src.slice(start, end)
}

// W7 deleted the rail. The deleted module and constant are spelled by parts
// so this file never carries the retired names verbatim.
const FLAG_MODULE = ['runtime', 'Flags'].join('')
const FLAG_CONST = ['ONE', 'SHELL', 'ENABLED'].join('_')
// Scene 'app' renders the studio shell DIRECTLY: the host div is the arm's
// first element, with no condition between the scene test and the markup.
const directStudioArm = /scene === 'app' \? \(\s*\n\s*<div className="studio-shell" data-scene="app" data-mode="console">/

describe('SiteRoot one-shell branch', () => {
  const src = read('./SiteRoot.jsx')

  it('renders the studio shell for scene app unconditionally: no rail import, no flag', () => {
    expect(raw('./SiteRoot.jsx')).not.toContain(FLAG_MODULE)
    expect(raw('./SiteRoot.jsx')).not.toContain(FLAG_CONST)
    expect(src).toMatch(directStudioArm)
  })

  it('mounts ONE console workspace provider through the identity wrapper', () => {
    const mounts = src.match(/<WorkspaceControllerProvider \{\.\.\.consoleWorkspaceMount\(drawingId\)\}>/g) || []
    expect(mounts).toHaveLength(1)
    expect(src.match(/<ConsoleWorkspaceMount>/g) || []).toHaveLength(1)
    expect(studioArm(src)).toMatch(/<ConsoleWorkspaceMount>/)
  })

  it('the studio shell declares scene and mode for the route-matrix receipts', () => {
    expect(src).toMatch(/className="studio-shell" data-scene="app" data-mode="console"/)
  })

  it('is NOT .stage-root in ANY spelling — the dark token re-pin would flip the console identity', () => {
    // Scoped to the studio arm's JSX (not one literal attribute order): no
    // class expression, clsx call, or reordered attribute may carry the
    // stage class until W4 lands the console-mode token re-pin.
    expect(studioArm(src)).not.toMatch(/stage-root/)
  })

  it('the ground node is a named landmark, hidden only while empty', () => {
    expect(studioArm(src)).toMatch(/className="studio-ground" ref=\{setStudioGround\} role="region" aria-label="Drawing" aria-hidden=\{studioGround \? undefined : true\}/)
  })

  it('keeps the auth-callback deferral ABOVE the shell branch (never regress the deferral)', () => {
    const deferral = src.indexOf('if (authCallbackPending) return')
    const branch = src.indexOf('<div className="studio-shell"')
    expect(deferral).toBeGreaterThan(-1)
    expect(branch).toBeGreaterThan(-1)
    expect(deferral).toBeLessThan(branch)
  })

  it('hands the ground to App as STATE, not a ref (the portal must see attachment)', () => {
    expect(src).toMatch(/const \[studioGround, setStudioGround\] = useState\(null\)/)
    expect(src).toMatch(/<StudioGroundContext\.Provider value=\{studioGround\}>/)
  })
})

describe('App portal wiring', () => {
  const src = read('../App.jsx')

  it('renders the Viewer through the ground portal ONLY when a ground exists', () => {
    expect(src).toMatch(/const studioGround = useStudioGround\(\)/)
    expect(src).toMatch(viewerPortalPattern)
  })

  it('mounts the surface grounds ONLY through the ground portal (rail OFF has no ground, so none of it)', () => {
    // W4a: the project board and device stage are studio-only by
    // construction. One JSX occurrence, and it sits inside the
    // `studioGround && createPortal(` guard — never rendered inline.
    const occurrences = src.match(/<SurfaceGrounds/g) || []
    expect(occurrences).toHaveLength(1)
    expect(src).toMatch(/\{studioGround && createPortal\(\s*\n?\s*<SurfaceGrounds/)
    expect(src).toMatch(/import SurfaceGrounds, \{ groundShowsDrawing \} from '\.\/site\/SurfaceGrounds\.jsx'/)
  })

  it('the grounded viewer goes transparent; the inline viewer keeps its default', () => {
    expect(src).toMatch(/background=\{studioGround \? 'transparent' : undefined\}/)
  })

  it('mounts the cockpit ONLY under the studio ground, and the surface attribute only there', () => {
    // W4b: view cluster and status cluster are studio chrome; the
    // data-surface hook the studio CSS scopes on exists only under the rail,
    // so the old shell's DOM stays byte-for-byte.
    expect((src.match(/<ViewCluster/g) || [])).toHaveLength(1)
    expect((src.match(/<CockpitStatus/g) || [])).toHaveLength(1)
    expect(src).toMatch(/\{studioGround && \(projectMode \? projectDrawing.mode === 'ready' : intake\) && groundShowsDrawing\(activeSurface\) && \(\s*\n?\s*<ViewCluster/)
    expect(src).toMatch(/\{studioGround && groundShowsDrawing\(activeSurface\) && \(\s*\n?\s*<CockpitStatus/)
    // (`data-tour="shell"` after it is slice 4b's console tour anchor; the
    // surface attribute's gate is what this pin guards.)
    expect(src).toContain("const studioShell = !!studioGround && surfaceSlots.chrome.shell === 'cockpit'")
    expect(src).toMatch(/data-studio-shell=\{studioShell \? 'cockpit' : undefined\} data-surface=/)
    expect(src).toMatch(/<div className="app"[^>]*\bdata-surface=\{studioGround \? activeSurface : undefined\} data-start-open=\{studioGround && startOpen \? 'true' : undefined\} data-tour="shell"/)
    expect(src).toContain("data-environment-panel={studioShell ? browserPanel : undefined}")
    expect(src).toContain("inert={studioShell && browserPanel !== 'studio' ? INERT_VALUE : undefined}")
  })

  it('never seeds intake synchronously — the single-mount invariant of the portal', () => {
    // The ground attaches in a pre-paint state flush, before any async intake
    // resolves, so the Viewer's first committed render is already the portal
    // render. An `initialIntake` passed to the version controller would make
    // intake truthy at App's FIRST render, mount the Viewer inline, then
    // remount it into the ground one commit later (WebGL context rebuild,
    // camera pose lost). Pinned here because nothing at runtime would fail.
    expect(src).not.toMatch(/initialIntake/)
  })

  it('keeps the phone drawer state inside the studio shell with a bounded default', () => {
    expect(src).toContain("import { STUDIO_DRAWERS } from './lib/studioDrawers.js'")
    expect(STUDIO_DRAWERS).toEqual(['nav', 'jobs', 'result', 'plan', 'none'])
    expect(Object.isFrozen(STUDIO_DRAWERS)).toBe(true)
    expect(src).toContain("const [studioDrawer, setStudioDrawer] = useState('none')")
    expect(src).toContain("STUDIO_DRAWERS.includes(name) ? name : 'none'")
    expect(src).toContain('data-drawer={studioShell && !browserAssetActive ? studioDrawer : undefined}')
    expect(src).toMatch(/\{studioShell && \(\s*<div className="studio-drawer-tabs"/)
  })
})

describe('rollback contract', () => {
  it('seats desktop CAD navigation and the whole rail without changing other surfaces or phone rules', () => {
    const css = read('./studioShell.css')
    const sharedShell = '.studio-shell .app[data-studio-shell="cockpit"][data-surface]'
    const shell = '.studio-shell .app[data-studio-shell="cockpit"][data-surface="cad"]'
    const desktopBodies = []
    const outsideDesktop = []
    const media = /@media\s*\([^{}]*min-width\s*:\s*1024px[^{}]*\)\s*(?:and\s*\([^{}]*\)\s*)*\{/g
    let previousEnd = 0
    let match
    while ((match = media.exec(css))) {
      const start = media.lastIndex
      let depth = 1
      let end = start
      for (; end < css.length && depth; end++) {
        if (css[end] === '{') depth++
        if (css[end] === '}') depth--
      }
      expect(depth).toBe(0)
      desktopBodies.push(css.slice(start, end - 1))
      outsideDesktop.push(css.slice(previousEnd, match.index))
      previousEnd = media.lastIndex = end
    }
    outsideDesktop.push(css.slice(previousEnd))
    const rules = desktopBodies.flatMap(body => [...body.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g)])
    const bodies = selector => rules.filter(rule => rule[1].trim() === selector).map(rule => rule[2]).join('\n')
    expect(bodies(`${shell} header.top`)).toMatch(/height:\s*auto;/)
    expect(bodies(`${shell} header.top`)).toMatch(/min-height:\s*28px;/)
    expect(bodies(`${shell} header.top`)).toMatch(/flex-wrap:\s*wrap;/)
    expect(bodies(`${shell} header.top`)).toMatch(/overflow:\s*visible;/)
    expect(bodies(`${shell} header.top .who`)).toMatch(/max-width:\s*100%;/)
    expect(bodies(`${shell} header.top .who`)).toMatch(/flex-wrap:\s*wrap;/)
    expect(bodies(`${shell} header.top .cockpit-band`)).toMatch(/max-width:\s*calc\(100% - 24px\);/)
    expect(bodies(`${shell} header.top .cockpit-band`)).toMatch(/overflow-x:\s*auto;/)
    expect(rules.some(rule => rule[1].includes(`${shell} header.top :is(button, .switch)`)
      && /flex-shrink:\s*0;/.test(rule[2]) && /white-space:\s*nowrap;/.test(rule[2]))).toBe(true)
    expect(bodies(`${shell} .tc-product-nav`)).toMatch(/position:\s*relative;/)
    expect(bodies(`${shell} .tc-product-nav`)).toMatch(/height:\s*30px;/)
    expect(bodies(`${shell} .tc-product-nav`)).toMatch(/overflow-x:\s*auto;/)
    expect(bodies(`${shell} .tc-product-nav`)).not.toMatch(/position:\s*fixed|left:\s*max\(/)
    expect(bodies(`${shell} .tc-product-tabs`)).toMatch(/flex-wrap:\s*nowrap;/)
    const gridRules = rules.filter(rule => /grid-template-columns/.test(rule[2])
      && rule[1].split(',\n').some(selector => selector.trim() === shell
        || selector.trim() === `${shell}:has(aside.rail[data-spine])`
        || selector.trim() === `${shell}:has(aside.nav[data-spine="hidden"]):has(aside.rail[data-spine])`))
    expect(gridRules.length).toBeGreaterThan(0)
    for (const rule of gridRules) {
      expect(rule[2]).toMatch(/grid-template-columns:\s*0 minmax\(0,\s*1fr\) var\(--ck-rail-width\);/)
      expect(rule[2]).not.toMatch(/grid-template-columns:\s*0 1fr 0;/)
    }
    expect(bodies(shell)).toMatch(/--ck-rail-width:\s*300px;/)
    expect(bodies(shell)).toMatch(/--ck-overview-reserve:\s*212px;/)
    expect(bodies(`${shell}:has(.cad-overview) .converse-card`)).toMatch(/margin-right:\s*var\(--ck-overview-reserve\);/)
    expect(bodies(`${shell}:has(.cad-overview) .converse-card`)).not.toMatch(/z-index\s*:/)
    expect(bodies(`${shell} > .rail-stack`)).toMatch(/width:\s*var\(--ck-rail-width\);/)
    expect(bodies(`${shell} > .rail-stack`)).toMatch(/min-width:\s*0;/)
    expect(bodies(`${shell} > .rail-stack`)).toMatch(/overflow:\s*auto;/)
    expect(bodies(`${shell} aside.rail:not([data-spine])`)).toMatch(/position:\s*static;/)
    expect(bodies(`${shell} aside.rail:not([data-spine])`)).not.toMatch(/position:\s*fixed;/)
    expect(bodies(`${sharedShell} aside.rail[data-spine]`)).toMatch(/position:\s*fixed;/)
    expect(bodies(`${shell} .job-inbox :is(.rail-note, .rail-ev, .rail-detail)`)).toMatch(/white-space:\s*normal;/)
    const instruments = `${shell} :is(.cad-overview, .cockpit-cube-wrap, .cockpit-cube-wcs)`
    const rightInset = /right:\s*calc\(var\(--ck-rail-width\) \+ 18px\);/
    expect(bodies(instruments)).toMatch(rightInset)
    expect(bodies(`${shell} .cad-overview`)).toMatch(/top:\s*calc\(var\(--ck-canvas-top-live\) \+ 154px\);/)
    expect(outsideDesktop.join('\n')).not.toMatch(rightInset)
    expect(outsideDesktop.join('\n')).not.toMatch(/--ck-rail-width:\s*300px;/)
    expect(outsideDesktop.join('\n')).not.toMatch(/--ck-overview-reserve|margin-right:\s*var\(--ck-overview-reserve\);/)
    const offset = /--ck-canvas-top:\s*calc\(var\(--drawer-top, 28px\) \+ 30px \+ var\(--ck-ribbon\) \+ var\(--ck-doctabs\)\);/
    expect(desktopBodies.join('\n')).toMatch(offset)
    expect(outsideDesktop.join('\n')).not.toMatch(offset)
    expect(bodies(shell)).not.toMatch(/--ck-canvas-top:\s*(?:183|185|241)px;/)
    const u3Rules = rules.filter(rule => /--ck-rail-width|--ck-overview-reserve|--drawer-top|right:\s*calc\(var\(--ck-rail-width\)/.test(rule[2])
      || /header\.top/.test(rule[1]) && /flex-wrap:\s*wrap;|flex-shrink:\s*0;/.test(rule[2]))
    const environmentShell = '.studio-shell .app[data-studio-shell="cockpit"]'
    const environment = `${environmentShell}:is([data-surface="cad"], [data-surface="solar"])`
    const environmentRules = new Set([
      `${environment}[data-environment-panel]`,
      `${environment}[data-environment-panel="studio"]`,
      `${environmentShell}[data-surface="solar"][data-environment-panel]`,
    ])
    expect(bodies(`${environment}[data-environment-panel]`)).toMatch(/--ck-rail-width:\s*0px;/)
    expect(bodies(`${environment}[data-environment-panel="studio"]`)).toMatch(/--ck-rail-width:\s*300px;/)
    expect(bodies(`${environmentShell}[data-surface="solar"][data-environment-panel]`))
      .toMatch(/grid-template-columns:\s*var\(--ck-nav-width\) minmax\(0,\s*1fr\) var\(--ck-rail-width\);/)
    expect(u3Rules.length).toBeGreaterThan(0)
    for (const rule of u3Rules) {
      expect(rule[1].split(',\n').every(selector => selector.trim().startsWith(shell)
        || environmentRules.has(selector.trim()))).toBe(true)
    }
    for (const selector of environmentRules) expect(outsideDesktop.join('\n')).not.toContain(selector)
    expect(bodies(`${sharedShell} .tc-product-nav`)).toMatch(/position:\s*fixed;/)
    expect(bodies(`${sharedShell}:has(aside.rail[data-spine])`)).toMatch(/grid-template-columns:\s*0 1fr 0;/)
    expect(bodies(`${sharedShell} aside.rail:not([data-spine])`)).toMatch(/position:\s*fixed;/)
    const otherShell = `${sharedShell}:not([data-surface="cad"])`
    expect(bodies(otherShell)).toMatch(/--ck-canvas-top:\s*185px;/)
    expect(bodies(otherShell)).toMatch(/--ck-canvas-top:\s*241px;/)
    expect(outsideDesktop.join('\n')).not.toMatch(/grid-template-columns:\s*0 minmax\(0,\s*1fr\) var\(--ck-rail-width\);/)
  })

  it('bounds the project panels above the desktop CAD and Solar workspace', () => {
    const css = read('./studioShell.css')
    const selector = '.studio-shell .app[data-studio-shell="cockpit"]:is([data-surface="cad"], [data-surface="solar"]) main.center-scroll > :is(.campaign-panel, .workspace-summary)'
    const desktopBodies = []
    const outsideDesktop = []
    const media = /@media\s*\([^{}]*min-width\s*:\s*1024px[^{}]*\)\s*(?:and\s*\([^{}]*\)\s*)*\{/g
    let previousEnd = 0
    let match
    while ((match = media.exec(css))) {
      const start = media.lastIndex
      let depth = 1
      let end = start
      for (; end < css.length && depth; end++) {
        if (css[end] === '{') depth++
        if (css[end] === '}') depth--
      }
      expect(depth).toBe(0)
      desktopBodies.push(css.slice(start, end - 1))
      outsideDesktop.push(css.slice(previousEnd, match.index))
      previousEnd = media.lastIndex = end
    }
    outsideDesktop.push(css.slice(previousEnd))
    const rules = desktopBodies.flatMap(body => [...body.matchAll(/([^{}]+)\{([^{}]*)\}/g)])
    const rule = rules.find(rule => rule[1].trim() === selector)
    expect(rule).toBeDefined()
    expect(rule[2]).toMatch(/height:\s*96px;/)
    expect(rule[2]).toMatch(/max-height:\s*96px;/)
    expect(rule[2]).toMatch(/min-height:\s*0;/)
    expect(rule[2]).toMatch(/overflow:\s*auto;/)
    const outsideRules = [...outsideDesktop.join('\n').matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    expect(outsideRules.some(rule => /\.(?:campaign-panel|workspace-summary)\b/.test(rule[1])
      && /max-height:\s*96px/.test(rule[2]))).toBe(false)
    expect(css).toContain('--ck-canvas-top-live: max(var(--ck-canvas-top), var(--cockpit-band-bottom, 0px));')
  })

  it('non-CAD surfaces other than iOS keep the own-row product nav from 1440 px up', () => {
    const css = read('./studioShell.css')
    const selector = '.studio-shell .app[data-studio-shell="cockpit"][data-surface]:not([data-surface="cad"]) .tc-product-nav'
    const wideSelector = '.studio-shell .app[data-studio-shell="cockpit"][data-surface]:not([data-surface="cad"]):not([data-surface="ios"]) .tc-product-nav'
    const mediaBlocks = []
    const media = /@media\s*([^{}]+)\{/g
    let match
    while ((match = media.exec(css))) {
      const start = media.lastIndex
      let depth = 1
      let end = start
      for (; end < css.length && depth; end++) {
        if (css[end] === '{') depth++
        if (css[end] === '}') depth--
      }
      expect(depth).toBe(0)
      mediaBlocks.push({ header: match[0].slice(0, -1).trim(), start, end })
    }
    const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    const enclosingHeader = rule => mediaBlocks
      .filter(block => block.start <= rule.index && rule.index < block.end).pop()?.header
    expect(rules.some(rule => rule[1].trim() === wideSelector
      && /position:\s*relative;/.test(rule[2])
      && enclosingHeader(rule) === '@media (min-width: 1440px)')).toBe(true)
    expect(rules.some(rule => rule[1].trim() === selector
      && enclosingHeader(rule) === '@media (min-width: 1024px) and (max-width: 1439px)')).toBe(true)
  })

  it('puts the Solar surface tabs on their own row from 1440px up', () => {
    const css = read('./studioShell.css')
    const shell = '.studio-shell .app[data-studio-shell="cockpit"][data-surface="solar"]'
    const mediaBlocks = []
    const media = /@media\s*([^{}]+)\{/g
    let match
    while ((match = media.exec(css))) {
      const start = media.lastIndex
      let depth = 1
      let end = start
      for (; end < css.length && depth; end++) {
        if (css[end] === '{') depth++
        if (css[end] === '}') depth--
      }
      expect(depth).toBe(0)
      mediaBlocks.push({ header: match[0].slice(0, -1).trim(), body: css.slice(start, end - 1) })
      media.lastIndex = end
    }
    const block = mediaBlocks.find(block => block.header === '@media (min-width: 1440px)' && block.body.includes(`${shell} .tc-product-nav`))
    expect(block).toBeDefined()
    const rules = [...block.body.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    const nav = rules.find(rule => rule[1].trim() === `${shell} .tc-product-nav`)
    expect(nav).toBeDefined()
    expect(nav[2]).toMatch(/position:\s*relative;/)
    expect(nav[2]).toMatch(/height:\s*30px;/)
    expect(nav[2]).toMatch(/overflow-x:\s*auto;/)
    expect(nav[2]).not.toMatch(/position:\s*fixed/)
    const canvas = rules.find(rule => rule[1].trim() === shell)
    expect(canvas).toBeDefined()
    expect(canvas[2]).toMatch(/--ck-canvas-top:\s*185px;/)
    expect(canvas[2]).toContain('--ck-canvas-top-live: max(var(--ck-canvas-top), var(--cockpit-band-bottom, 0px));')
    for (const rule of rules) {
      expect(rule[1]).not.toMatch(/data-surface="(?:cad|browser|ops)"/)
    }
  })

  it('insets the fixed Find field past the open tool rail only on desktop', () => {
    const css = read('./studioShell.css')
    const shell = '.studio-shell .app[data-studio-shell="cockpit"][data-surface]'
    const selector = `${shell}:has(aside.nav:not([data-spine])) .drawing-navigation`
    const desktopBodies = []
    const outsideDesktop = []
    const media = /@media\s*\(\s*min-width\s*:\s*1024px\s*\)\s*\{/g
    let previousEnd = 0
    let match
    while ((match = media.exec(css))) {
      const bodyStart = media.lastIndex
      let depth = 1
      let end = bodyStart
      for (; end < css.length && depth > 0; end++) {
        if (css[end] === '{') depth++
        if (css[end] === '}') depth--
      }
      expect(depth).toBe(0)
      desktopBodies.push(css.slice(bodyStart, end - 1))
      outsideDesktop.push(css.slice(previousEnd, match.index))
      previousEnd = end
      media.lastIndex = end
    }
    outsideDesktop.push(css.slice(previousEnd))
    const offset = /\bleft\s*:\s*calc\(\s*var\(--ck-nav-width\)\s*\+\s*8px\s*\)\s*;/
    const rules = desktopBodies.flatMap(body => [...body.matchAll(/([^{}]+)\{([^{}]*)\}/g)])
    expect(rules.some(rule => rule[1].trim() === selector && offset.test(rule[2]))).toBe(true)
    expect(outsideDesktop.join('\n')).not.toMatch(offset)
    const rail = css.slice(css.indexOf(`${shell} aside.nav:not([data-spine]) {`))
    expect(rail.slice(0, rail.indexOf('}'))).toContain('width: var(--ck-nav-width);')
  })

  it('the ground context defaults to null — no provider means the old shell', () => {
    const src = read('./studioGround.js')
    expect(src).toMatch(/createContext\(null\)/)
  })

  it('the studio shell styles live in landing.css (dark file), never styles.css', () => {
    expect(raw('./landing.css')).toMatch(/\.studio-shell \{/)
    expect(raw('../styles.css')).not.toMatch(/studio-shell/)
  })

  it('every pointer RESTORE in the studio chain is zero-specificity (:where), every link plain', () => {
    // A restore rule with specificity beats an element's own declared
    // `pointer-events: none` (tour root, drawer layer, .exit) into a click
    // shield, and a `> *` restore out-specifies the next `none` link; both
    // were live defects. Pin the shape: no bare `... > * { pointer-events:
    // auto }` in the block, and each chain link declares `none`.
    const css = stripComments(raw('./landing.css'))
    const block = css.slice(css.indexOf('.studio-shell {'))
    expect(block).not.toMatch(/^[^:\n][^\n]*> \* \{[^}]*pointer-events: auto/m)
    for (const link of ['.studio-shell .app', '.studio-shell .center-col', '.studio-shell main.center-scroll', '.studio-shell .workspace-card', '.studio-shell .viewer-wrap']) {
      const rule = block.slice(block.indexOf(`${link} {`))
      expect(rule.slice(0, rule.indexOf('}')), link).toMatch(/pointer-events: none/)
    }
    for (const restore of ['.app > *', '.center-col > *', 'main.center-scroll > *', '.workspace-card > *', '.viewer-wrap > *']) {
      // Literal rule text, not a regex built from the selector (CodeQL
      // js/incomplete-sanitization on the escape helper, and a literal is
      // the stronger pin anyway).
      expect(block, restore).toContain(`:where(.studio-shell ${restore}) { pointer-events: auto; }`)
    }
  })
})

// Falsification: the pins must FAIL on the shapes they forbid.
describe('falsification', () => {
  it('a studio arm wrapped back in a condition fails the direct-render pin', () => {
    const src = read('./SiteRoot.jsx')
    expect(src).toMatch(directStudioArm)
    const mutated = src.replace('<div className="studio-shell"', 'legacyShell ? (\n          <div className="studio-shell"')
    expect(mutated).not.toBe(src)
    expect(mutated).not.toMatch(directStudioArm)
  })

  it('a portal that regrows the null-ground inline Viewer fails the portal pin', () => {
    const src = read('../App.jsx')
    expect(src).toMatch(viewerPortalPattern)
    // Anchored on the portal's own tail: App.jsx carries many other `: null`.
    const mutated = src.replace(/(>\{viewerEl\}<\/div>,\s*studioGround\)\s*): null/, '$1: viewerEl')
    expect(mutated).not.toBe(src)
    expect(mutated).not.toMatch(viewerPortalPattern)
  })

  it('an inline (unguarded) SurfaceGrounds fails the portal-only pin', () => {
    const mutated = read('../App.jsx').replace(/\{studioGround && createPortal\(\s*\n\s*<SurfaceGrounds/, '{createPortal(\n          <SurfaceGrounds')
    expect(mutated).not.toMatch(/\{studioGround && createPortal\(\s*\n?\s*<SurfaceGrounds/)
  })

  it('a commented-out deferral no longer satisfies the deferral pin', () => {
    const mutated = stripComments(raw('./SiteRoot.jsx').replace('if (authCallbackPending) return', '// if (authCallbackPending) return'))
    expect(mutated.indexOf('if (authCallbackPending) return')).toBe(-1)
  })

  it('a clsx-spelled stage-root on the studio host fails the scoped pin', () => {
    const mutated = read('./SiteRoot.jsx').replace('className="studio-shell"', "className={cx('stage-root', 'studio-shell')}")
    expect(mutated).toMatch(/stage-root/)
    // The scoped pin reads the arm from the host div; a renamed host is the
    // pin's own boundary moving, which the mode/scene pin above catches.
    const start = mutated.indexOf("className={cx('stage-root', 'studio-shell')}")
    const end = mutated.indexOf(') : (', start)
    expect(mutated.slice(start, end)).toMatch(/stage-root/)
  })

  it('a specific restore rule fails the zero-specificity pin', () => {
    const css = stripComments(raw('./landing.css'))
    const block = css.slice(css.indexOf('.studio-shell {')).replace(':where(.studio-shell .app > *) { pointer-events: auto; }', '.studio-shell .app > * { pointer-events: auto; }')
    expect(block).toMatch(/^[^:\n][^\n]*> \* \{[^}]*pointer-events: auto/m)
  })
})
