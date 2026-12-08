import { useState } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { parse } from '@babel/parser'
import { surfaceContract } from './productSurfaces.js'
import WorkspaceEnvironment, { ENVIRONMENT_OCCLUDERS } from './WorkspaceEnvironment.jsx'
import { STUDIO_DRAWING_OCCLUDERS } from './drawingOccluders.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import * as api from '../api.js'

afterEach(cleanup)
const profiles = ['browser', 'cad', 'solar', 'ios', 'ops', 'lab'].map(id => ({ id, label: id }))
function Host({ scope = 'account/project', content = false, modal = false }) {
  const [profile, setProfile] = useState('browser')
  const [panel, setPanel] = useState('none')
  return <>
    <WorkspaceEnvironment scopeKey={scope} profile={profile} profiles={profiles} onSelect={setProfile}
      panel={panel} onPanel={setPanel} hasContent={content}>
      <label>Project draft<input defaultValue="Initial" /></label>
    </WorkspaceEnvironment>
    <div id="project-workspace-activity" hidden={panel !== 'studio'}>
      <button id="browser-studio-close" onClick={() => setPanel('none')}>Close Studio</button>
      <label>Conversation draft<input defaultValue="Describe a drawing" /></label>
    </div>
    {modal && <Modal />}
  </>
}
function Modal() {
  const [open, setOpen] = useState(true)
  useEscapeOwner('test-modal', open, () => setOpen(false), { layer: 'sheet' })
  return open ? <div role="dialog">Foreground modal</div> : null
}
const environment = container => container.querySelector('.workspace-environment')
const select = profile => fireEvent.change(screen.getByLabelText('Workspace profile'), { target: { value: profile } })

it('offers sign-in without entering and hides and inerts it after entering', () => {
  const onSignIn = vi.fn()
  const onEnter = vi.fn()
  const onPanel = vi.fn()
  const { container } = render(<WorkspaceEnvironment scopeKey="scope" onPanel={onPanel}
    onEnter={onEnter} onSignIn={onSignIn} hasContent />)
  const chooser = container.querySelector('.environment-chooser')
  const signIn = screen.getByRole('button', { name: 'Sign in' })
  expect(chooser.lastElementChild).toBe(signIn)
  expect(signIn.tabIndex).toBe(0)
  expect(chooser.hasAttribute('inert')).toBe(false)
  onPanel.mockClear()
  fireEvent.click(signIn)
  expect(onSignIn).toHaveBeenCalledExactlyOnceWith()
  expect(onEnter).not.toHaveBeenCalled()
  expect(onPanel).not.toHaveBeenCalled()
  expect(environment(container).dataset.entered).toBe('false')
  fireEvent.click(screen.getByRole('button', { name: 'Continue workspace' }))
  expect(environment(container).dataset.entered).toBe('true')
  expect(screen.queryByRole('button', { name: 'Sign in' })).toBeNull()
  expect(chooser.getAttribute('aria-hidden')).toBe('true')
  expect(chooser.hasAttribute('inert')).toBe(true)
  expect(signIn.tabIndex).toBe(-1)
})

const STAGING_ESTIMATOR = 'https://estimator-studio-staging-973968415611.us-central1.run.app/3d/'

it('shows the hosted Estimator as a new-tab link on /app, never a profile choice', () => {
  const originalUrl = window.location.href
  window.history.replaceState({}, '', '/app')
  try {
    const onSelect = vi.fn()
    render(<WorkspaceEnvironment scopeKey="scope" profile="cad" profiles={profiles} onSelect={onSelect} onPanel={vi.fn()} />)
    const link = screen.getByRole('link', { name: /Estimator/ })
    expect(link.getAttribute('href')).toBe(STAGING_ESTIMATOR)
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toBe('noopener noreferrer')
    const profileSelect = screen.getByLabelText('Workspace profile')
    link.addEventListener('click', event => event.preventDefault(), { once: true })
    fireEvent.click(link)
    expect(onSelect).not.toHaveBeenCalled()
    expect(profileSelect.value).toBe('cad')
  } finally {
    window.history.replaceState({}, '', originalUrl)
  }
})

it('renders no Estimator link off the console route', () => {
  render(<WorkspaceEnvironment scopeKey="scope" profile="cad" profiles={profiles} onPanel={vi.fn()} />)
  expect(screen.queryByRole('link', { name: /Estimator/ })).toBeNull()
})

it('keeps the Profile select options exactly the profiles prop, even with the link shown', () => {
  const originalUrl = window.location.href
  window.history.replaceState({}, '', '/app')
  try {
    render(<WorkspaceEnvironment scopeKey="scope" profile="cad" profiles={profiles} onPanel={vi.fn()} />)
    const options = [...screen.getByLabelText('Workspace profile').querySelectorAll('option')].map(option => option.value)
    expect(options).toEqual(profiles.map(item => item.id))
  } finally {
    window.history.replaceState({}, '', originalUrl)
  }
})

it('omits sign-in unless a handler is provided', () => {
  const { rerender } = render(<WorkspaceEnvironment scopeKey="scope" onPanel={vi.fn()} />)
  expect(screen.queryByText('Sign in')).toBeNull()
  rerender(<WorkspaceEnvironment scopeKey="scope" onPanel={vi.fn()} onSignIn={true} />)
  expect(screen.queryByText('Sign in')).toBeNull()
})

it('enters each profile independently and preserves the project input and entered tabs', () => {
  const { container } = render(<Host />)
  for (const profile of profiles) {
    select(profile.id)
    expect(environment(container).dataset.entered).toBe('false')
    expect(screen.queryByRole('button', { name: 'Continue workspace' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Open project or material' }))
    expect(environment(container).dataset.entered).toBe('true')
    const field = screen.getByLabelText('Project draft')
    if (profile.id === 'browser') fireEvent.change(field, { target: { value: 'Keep draft' } })
    expect(field.value).toBe('Keep draft')
    const chooser = container.querySelector('.environment-chooser')
    expect(chooser.hasAttribute('inert')).toBe(true)
    expect([...chooser.querySelectorAll('button')].every(button => button.tabIndex === -1)).toBe(true)
  }
  for (const profile of profiles) {
    select(profile.id)
    expect(environment(container).dataset.entered).toBe('true')
    expect(screen.getByRole('button', { name: 'Project' }).getAttribute('aria-expanded')).toBe('false')
  }
  fireEvent.click(screen.getByRole('button', { name: 'Choose' }))
  expect(environment(container).dataset.entered).toBe('false')
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Open project or material' }))
})

it('resets every profile on authority change, including a return to the old project', () => {
  const { container, rerender } = render(<Host content />)
  fireEvent.click(screen.getByRole('button', { name: 'Continue workspace' }))
  select('cad')
  fireEvent.click(screen.getByRole('button', { name: 'Continue workspace' }))
  rerender(<Host scope="account/other-project" content />)
  expect(environment(container).dataset.entered).toBe('false')
  select('browser')
  expect(environment(container).dataset.entered).toBe('false')
  rerender(<Host content />)
  expect(environment(container).dataset.entered).toBe('false')
})

it('the existing Start request brings the mounted chooser forward without replacing content', () => {
  const enter = vi.fn()
  const props = { scopeKey: 'scope', profile: 'cad', onPanel: vi.fn(), hasContent: true, onEnter: enter }
  const { container, rerender } = render(<WorkspaceEnvironment {...props}><input defaultValue="Working content" /></WorkspaceEnvironment>)
  const chooser = container.querySelector('.environment-chooser')
  const input = container.querySelector('input')
  fireEvent.click(screen.getByRole('button', { name: 'Continue workspace' }))
  expect(enter).toHaveBeenCalledOnce()
  expect(environment(container).dataset.entered).toBe('true')
  rerender(<WorkspaceEnvironment {...props} chooseRequest={1}><input defaultValue="Working content" /></WorkspaceEnvironment>)
  expect(container.querySelector('.environment-chooser')).toBe(chooser)
  expect(container.querySelector('input')).toBe(input)
  expect(environment(container).dataset.entered).toBe('false')
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Open project or material' }))
})

it('enters the requested CAD profile once, and keeps Choose and Start in control afterwards', () => {
  const onEnter = vi.fn()
  const onPanel = vi.fn()
  const props = { scopeKey: 'scope', profile: 'cad', profiles, onPanel, onEnter, hasContent: true }
  const { container, rerender } = render(<WorkspaceEnvironment {...props} />)
  const sampleEntry = { request: 1, profile: 'cad' }
  rerender(<WorkspaceEnvironment {...props} sampleEntry={sampleEntry} />)
  const chooser = container.querySelector('.environment-chooser')
  expect(environment(container).dataset.entered).toBe('true')
  expect(chooser.getAttribute('aria-hidden')).toBe('true')
  expect(chooser.hasAttribute('inert')).toBe(true)
  expect(document.activeElement).toBe(screen.getByRole('region', { name: 'cad workspace' }))
  expect(onEnter).toHaveBeenCalledOnce()
  expect(onPanel).toHaveBeenLastCalledWith('none')

  fireEvent.click(screen.getByRole('button', { name: 'Choose' }))
  rerender(<WorkspaceEnvironment {...props} sampleEntry={{ ...sampleEntry }} />)
  expect(environment(container).dataset.entered).toBe('false')
  expect(chooser.hasAttribute('inert')).toBe(false)
  expect(onEnter).toHaveBeenCalledOnce()

  rerender(<WorkspaceEnvironment {...props} sampleEntry={{ request: 2, profile: 'cad' }} />)
  expect(environment(container).dataset.entered).toBe('true')
  rerender(<WorkspaceEnvironment {...props} sampleEntry={{ request: 2, profile: 'cad' }} chooseRequest={1} />)
  expect(environment(container).dataset.entered).toBe('false')
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Open project or material' }))
  expect(onEnter).toHaveBeenCalledTimes(2)
})

it('consumes an initial sample request without entering other profiles or replaying on scope changes', () => {
  const onEnter = vi.fn()
  const props = { scopeKey: 'scope', profile: 'solar', onPanel: vi.fn(), onEnter,
    sampleEntry: { request: 1, profile: 'solar' } }
  const { container, rerender } = render(<WorkspaceEnvironment {...props} />)
  expect(environment(container).dataset.entered).toBe('true')
  rerender(<WorkspaceEnvironment {...props} profile="cad" />)
  expect(environment(container).dataset.entered).toBe('false')
  rerender(<WorkspaceEnvironment {...props} />)
  expect(environment(container).dataset.entered).toBe('true')
  rerender(<WorkspaceEnvironment {...props} scopeKey="other" />)
  expect(environment(container).dataset.entered).toBe('false')
  expect(onEnter).toHaveBeenCalledOnce()
})

it('uses one edge panel at a time, restores toggle focus, and yields Escape to a foreground modal', () => {
  const { rerender } = render(<Host />)
  const project = screen.getByRole('button', { name: 'Project' })
  fireEvent.click(project)
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close Project' }))
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }))
  expect(project.getAttribute('aria-expanded')).toBe('false')
  rerender(<Host modal />)
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(screen.queryByRole('dialog')).toBeNull()
  const studio = screen.getByRole('button', { name: 'Studio' })
  expect(studio.getAttribute('aria-expanded')).toBe('true')
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(studio.getAttribute('aria-expanded')).toBe('false')
  expect(document.activeElement).toBe(studio)
  const event = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
  act(() => window.dispatchEvent(event))
  expect(event.defaultPrevented).toBe(false)
})

it('wires description to existing controls and has immediate reduced-motion depth changes', () => {
  const describe = vi.fn()
  render(<WorkspaceEnvironment scopeKey="scope" onPanel={vi.fn()} onDescribe={describe} />)
  fireEvent.click(screen.getByRole('button', { name: 'Describe what to create' }))
  expect(describe).toHaveBeenCalledOnce()
  const css = readFileSync(`${process.cwd()}/src/site/workspaceEnvironment.css`, 'utf8')
  expect(css).toMatch(/transition: opacity 210ms ease, transform 210ms ease/)
  expect(css).toMatch(/prefers-reduced-motion: reduce[\s\S]*transition: none !important/)
  expect(css).toContain('scale(.96)')
  expect(css).toContain('calc(100vw - 24px)')
})

it('keeps both panel drafts mounted while toggling and changing profiles', () => {
  const { container } = render(<Host />)
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }))
  const conversation = screen.getByLabelText('Conversation draft')
  fireEvent.change(conversation, { target: { value: 'Keep conversation' } })
  fireEvent.click(screen.getByRole('button', { name: 'Project' }))
  const project = screen.getByLabelText('Project draft')
  fireEvent.change(project, { target: { value: 'Keep project' } })
  select('cad')
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }))
  expect(screen.getByLabelText('Conversation draft')).toBe(conversation)
  expect(conversation.value).toBe('Keep conversation')
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Studio' }))
  expect(container.querySelector('#project-workspace-activity').hidden).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Project' }))
  expect(screen.getByLabelText('Project draft')).toBe(project)
  expect(project.value).toBe('Keep project')
})

it('keeps header control labels whole while bounding account text separately', () => {
  // jsdom parses CSS but cannot measure phone text rectangles; viewport
  // geometry and keyboard scrolling are covered by the staging walk.
  const style = document.createElement('style')
  style.textContent = readFileSync(`${process.cwd()}/src/site/workspaceEnvironment.css`, 'utf8')
  document.head.appendChild(style)
  try {
    const rules = [...style.sheet.cssRules]
    const prefix = '.studio-shell .app[data-environment-panel] header.top .who'
    const declarations = selector => {
      const rule = rules.find(rule => rule.selectorText === selector)
      expect(rule, selector).toBeTruthy()
      return rule.style
    }
    const row = declarations(prefix)
    expect(row.getPropertyValue('min-width')).toBe('0')
    expect(row.getPropertyValue('max-width')).toBe('100%')
    expect(row.getPropertyValue('flex-wrap')).toBe('wrap')
    const children = declarations(`${prefix} > *`)
    expect(children.getPropertyValue('max-width')).toBe('100%')
    expect(children.getPropertyValue('overflow-wrap')).toBe('normal')
    expect(children.getPropertyValue('word-break')).not.toMatch(/break-all|break-word/)
    const controls = declarations(`${prefix} :is(button, .switch)`)
    expect(controls.getPropertyValue('flex-shrink')).toBe('0')
    expect(controls.getPropertyValue('white-space')).toBe('nowrap')
    expect(controls.getPropertyValue('overflow-wrap')).toBe('normal')
    expect(controls.getPropertyValue('word-break')).toBe('normal')
    const account = declarations(`${prefix} .who-id`)
    expect(account.getPropertyValue('min-width')).toBe('0')
    expect(account.getPropertyValue('max-width')).toBe('100%')
    expect(account.getPropertyValue('white-space')).toBe('normal')
    expect(account.getPropertyValue('overflow-wrap')).toBe('anywhere')
  } finally {
    style.remove()
  }
})

it('reserves drawing space for docked instruments and edge panels, never the whole app', () => {
  for (const entry of STUDIO_DRAWING_OCCLUDERS) expect(ENVIRONMENT_OCCLUDERS).toContain(entry)
  expect(ENVIRONMENT_OCCLUDERS).toContainEqual(['#project-workspace-activity', 'right'])
  expect(ENVIRONMENT_OCCLUDERS).toContainEqual(['.environment-strip', 'top'])
  expect(ENVIRONMENT_OCCLUDERS.some(([selector]) => selector.startsWith('.app'))).toBe(false)
})

it('previews header position without remounting content, then clears on close, profile and scope changes', () => {
  const props = { scopeKey: 'tenant/project', profile: 'cad', profiles, onPanel: vi.fn(), hasContent: true }
  const { container, rerender } = render(<WorkspaceEnvironment {...props}><input aria-label="Preserved project" defaultValue="Keep" /></WorkspaceEnvironment>)
  const project = screen.getByLabelText('Preserved project')
  const preview = () => { fireEvent.click(screen.getByRole('button', { name: 'Layout', exact: true })); fireEvent.click(screen.getByRole('button', { name: 'Below tools' })) }
  preview()
  expect(environment(container).dataset.workspaceHeader).toBe('below-tools')
  expect(screen.getByLabelText('Preserved project')).toBe(project)
  fireEvent.click(screen.getByRole('button', { name: 'Close layout' }))
  expect(environment(container).dataset.workspaceHeader).toBe('above-tools')
  preview()
  rerender(<WorkspaceEnvironment {...props} profile="solar"><input aria-label="Preserved project" defaultValue="Keep" /></WorkspaceEnvironment>)
  expect(environment(container).dataset.workspaceHeader).toBe('above-tools')
  expect(screen.queryByRole('region', { name: 'Workspace layout' })).toBeNull()
  preview()
  rerender(<WorkspaceEnvironment {...props} profile="solar" scopeKey="tenant/other"><input aria-label="Preserved project" defaultValue="Keep" /></WorkspaceEnvironment>)
  expect(environment(container).dataset.workspaceHeader).toBe('above-tools')
  expect(screen.getByLabelText('Preserved project')).toBe(project)
})

it('App keeps the Project owner independent of the edge toggle on every Studio profile', () => {
  const source = readFileSync(`${process.cwd()}/src/App.jsx`, 'utf8').replace(/\r\n/g, '\n')
  const tree = parse(source, { sourceType: 'module', plugins: ['jsx'] })
  let owner
  let panelGate
  const walk = node => {
    if (!node || typeof node.type !== 'string') return
    if (node.type === 'VariableDeclarator' && node.id.name === 'boardHostsProject') owner = node.init
    if (node.type === 'JSXAttribute' && node.name.name === 'panel' && node.value?.expression?.type === 'ConditionalExpression') {
      if (source.slice(node.start, node.end).includes('<CampaignPanel')) panelGate = node.value.expression.test
    }
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(walk)
      else if (value && typeof value.type === 'string') walk(value)
    }
  }
  walk(tree)
  expect(owner).toBeTruthy()
  expect(panelGate).toBeTruthy()
  const owns = Function('studioGround', 'surfaceSlots', 'boardVisible', 'browserPanel', `return (${source.slice(owner.start, owner.end)})`)
  const hasPanel = Function('boardHostsProject', `return (${source.slice(panelGate.start, panelGate.end)})`)
  for (const profile of ['browser', 'cad', 'solar', 'ios', 'ops', 'lab']) {
    for (const panel of ['none', 'project', 'studio']) {
      const result = owns({}, surfaceContract(profile), false, panel)
      expect(result).toBe(true)
      expect(hasPanel(result)).toBe(true)
    }
  }
  expect(hasPanel(false)).toBe(false)
})

function AdoptionHost({ scope = 'account/project', profile = 'browser', adoption = null }) {
  const [panel, setPanel] = useState('none')
  return <WorkspaceEnvironment scopeKey={scope} profile={profile} profiles={profiles} panel={panel} onPanel={setPanel}
    projectRequest={adoption}>
    <label>Project draft<input defaultValue="Initial" /></label>
  </WorkspaceEnvironment>
}
const projectSidebarOpen = container => {
  const sidebar = container.querySelector('#environment-project-panel')
  const expanded = screen.getByRole('button', { name: 'Project' }).getAttribute('aria-expanded') === 'true'
  expect(sidebar.hidden).toBe(!expanded)
  return expanded
}

it('opens the Project sidebar once per adoption key, even when the scope changes in the same update', () => {
  const { container, rerender } = render(<AdoptionHost adoption="mounted-version" />)
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(true)
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close Project' }))
  fireEvent.click(screen.getByRole('button', { name: 'Close Project' }))
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost scope="account/new-project" adoption="version-2" />)
  expect(projectSidebarOpen(container)).toBe(true)
  expect(screen.getByLabelText('Project draft').value).toBe('Initial')
})

it('does not open the Project sidebar on a scope or profile change without a new adoption key', () => {
  const { container, rerender } = render(<AdoptionHost adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost scope="account/other" adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost scope="account/other" profile="cad" adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost scope="account/project" profile="cad" adoption={null} />)
  expect(projectSidebarOpen(container)).toBe(false)
})

it('does not reopen the Project sidebar when the same adoption key re-renders, and Close and Escape still close it', () => {
  const { container, rerender } = render(<AdoptionHost />)
  rerender(<AdoptionHost adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Close Project' }))
  expect(projectSidebarOpen(container)).toBe(false)
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Project' }))
  rerender(<AdoptionHost adoption="version-1" />)
  rerender(<AdoptionHost profile="cad" adoption="version-1" />)
  rerender(<AdoptionHost adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost adoption="version-2" />)
  expect(projectSidebarOpen(container)).toBe(true)
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost adoption="version-2" />)
  expect(projectSidebarOpen(container)).toBe(false)
})

it.each([
  { scope: 'account/other-project' },
  { profile: 'cad' },
])('closes a key-driven Project sidebar on the next project or profile change: %j', changed => {
  const { container, rerender } = render(<AdoptionHost />)
  rerender(<AdoptionHost adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(true)
  rerender(<AdoptionHost {...changed} adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(false)
  rerender(<AdoptionHost {...changed} adoption="version-1" />)
  expect(projectSidebarOpen(container)).toBe(false)
})

it('keeps the layout owner mounted through Apply and readback even when Close or Escape is requested', async () => {
  const receipt = { sha256: 'a'.repeat(64), authored_at: '2026-11-01T12:00:00Z' }
  let surfaces = {}
  let resolvePost
  vi.spyOn(api, 'getSurfaceConfig').mockImplementation(async () => ({ surfaces, source: receipt }))
  const submit = vi.spyOn(api, 'submitSurfaceConfig').mockImplementation(next => {
    surfaces = next
    return new Promise(resolve => { resolvePost = resolve })
  })
  const { container } = render(<WorkspaceEnvironment scopeKey="tenant/project" profile="cad" profiles={profiles}
    onPanel={vi.fn()} mock={false} canApplyLayout />)
  fireEvent.click(screen.getByRole('button', { name: 'Layout', exact: true }))
  fireEvent.click(screen.getByRole('button', { name: 'Below tools' }))
  fireEvent.click(screen.getByRole('button', { name: 'Apply layout' }))
  await waitFor(() => expect(submit).toHaveBeenCalledOnce())
  expect(screen.getByRole('button', { name: 'Close layout' })).toBeDisabled()
  fireEvent.keyDown(window, { key: 'Escape' })
  fireEvent.click(screen.getByRole('button', { name: 'Layout', exact: true }))
  expect(screen.getByRole('region', { name: 'Workspace layout' })).toBeTruthy()
  await act(async () => resolvePost(receipt))
  await screen.findByText('Layout saved.')
  fireEvent.click(screen.getByRole('button', { name: 'Close layout' }))
  expect(screen.queryByRole('region', { name: 'Workspace layout' })).toBeNull()
  expect(environment(container).dataset.workspaceHeader).toBe('below-tools')
})

it('in the authoring demo profile drops the Profile picker and Choose, keeping the surface name and Studio', () => {
  const originalUrl = window.location.href
  window.history.replaceState({}, '', '/app?profile=authoring')
  try {
    const cadOnly = [{ id: 'cad', label: 'CAD' }]
    render(<WorkspaceEnvironment scopeKey="scope" profile="cad" profiles={cadOnly} onPanel={vi.fn()} />)
    const strip = screen.getByRole('navigation', { name: 'Workspace controls' })
    expect(screen.queryByLabelText('Workspace profile')).toBeNull()
    expect(strip.textContent).not.toContain('Profile')
    expect(screen.queryByRole('button', { name: 'Choose' })).toBeNull()
    expect(strip.querySelector('.environment-profile-name')?.textContent).toBe('CAD')
    expect(screen.getByRole('button', { name: 'Studio' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Project' })).toBeTruthy()
  } finally {
    window.sessionStorage.removeItem('leaf.demoProfile')
    window.history.replaceState({}, '', originalUrl)
  }
})

it('without a demo profile keeps the Profile picker and Choose exactly as before', () => {
  render(<WorkspaceEnvironment scopeKey="scope" profile="cad" profiles={profiles} onPanel={vi.fn()} />)
  expect(screen.getByLabelText('Workspace profile').value).toBe('cad')
  expect(screen.getByRole('button', { name: 'Choose' })).toBeTruthy()
  expect(document.querySelector('.environment-profile-name')).toBeNull()
})
