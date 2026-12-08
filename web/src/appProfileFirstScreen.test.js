// @vitest-environment node
// The authoring demo profile's first screen is wired in App.jsx, which no unit
// test renders. Pin each gate in the source: every one reads
// profileHidesChrome (inert with no profile), so the default app is unchanged.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { expect, it } from 'vitest'

const app = readFileSync(resolve(process.cwd(), 'src/App.jsx'), 'utf8')

it('gates the banner, the empty-canvas line and the welcome card on the profile', () => {
  expect(app).toContain("const profileWelcome = profileHidesChrome('signed-out.welcome', demoEnv)")
  expect(app).toMatch(/signedOut && authConfigured && !identityFailure && !profileWelcome && \(\s*<SignedOutGate\b/)
  // The empty-canvas line keeps its pinned bytes; profileWelcome.css hides it under the card.
  expect(app).toContain('{signedOut && !localCadActive && <div className="overlay-msg">')
  const css = readFileSync(resolve(process.cwd(), 'src/site/profileWelcome.css'), 'utf8')
  expect(css).toContain('body:has(.profile-welcome) .viewer-wrap > .overlay-msg { display: none; }')
  expect(app).toMatch(/profileWelcome && signedOut && [^\n]*\n\s*&& createPortal\(<ProfileWelcome onSignIn=\{authConfigured \? onGateSignIn : null\}/)
})

it('gates the ribbon tabs, the project switcher, the empty sidebar and the empty drawing pane on the profile', () => {
  expect(app).toContain('.filter((tab) => !profileHidesChrome(`ribbon.${tab.id}`, demoEnv))')
  expect(app).toContain("{!profileHidesChrome('header.projects', demoEnv) && <ProjectSwitcher")
  expect(app).toContain("const emptySidebarHidden = profileHidesChrome('empty.sidebar', demoEnv)")
  expect(app.match(/hideWhenEmpty: emptySidebarHidden/g)).toHaveLength(2)
  expect(app).toContain('hideEmptyCatalog={emptySidebarHidden}')
  expect(app).toContain("return paneOpen && !(emptyDrawingHidden && !(projectMode ? projectDrawing.mode === 'ready' : intake)) ? (")
})
