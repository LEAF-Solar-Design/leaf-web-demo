import { useEffect, useLayoutEffect, useRef, useState, version } from 'react'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { STUDIO_DRAWING_OCCLUDERS } from './drawingOccluders.js'
import WorkspaceLayoutAsk from '../components/WorkspaceLayoutAsk.jsx'
import { applyChatWidthCssVar, readStoredChatSize } from '../components/converse/useChatPanelSize.js'
import { composerDraftAccountScope } from '../lib/composerDraft.js'
import { useSurfaceContract } from './useSurfaceContract.js'
import { headerPosition, layoutProfile } from './workspaceLayout.js'
import { PRODUCT_SURFACES, externalSurfaceHref, profileSurfaceDisclaimer, surfaceRailState } from './productSurfaces.js'
import { availabilityEnv, profileHidesChrome } from './studioAvailability.js'
import './workspaceEnvironment.css'
import './workspaceLayout.css'

// Next supplies React 19 while standalone consumers still use React 18.
export const INERT_VALUE = Number(version.split('.')[0]) >= 19 ? true : ''

export const ENVIRONMENT_OCCLUDERS = Object.freeze([
  ...STUDIO_DRAWING_OCCLUDERS,
  ['.browser-project-panel', 'left'], ['#project-workspace-activity', 'right'],
  ['.environment-strip', 'top'],
])

// Session memory belongs to this mounted authority scope, never to storage.
export default function WorkspaceEnvironment({ scopeKey, profile = 'browser', profiles = [], onSelect,
  panel = 'none', onPanel, hasContent = false, activation = 0, sampleEntry, chooseRequest = 0, projectRequest, onEnter, onDescribe, onSignIn,
  mock = true, canApplyLayout = false, children }) {
  const contract = useSurfaceContract(profile, mock)
  const env = availabilityEnv()
  const externalLinks = PRODUCT_SURFACES.flatMap(item => {
    const href = externalSurfaceHref(item.id)
    // The authoring demo profile hides an external link it marks coming soon (#4121 walk D1).
    return typeof href === 'string' && href && surfaceRailState(item.id) && !profileSurfaceDisclaimer(item.id, env)
      ? [{ id: item.id, label: item.label, href }] : []
  })
  // The authoring demo profile drops the Profile picker (its one choice shows as
  // plain text) and the Choose button (studioAvailability.js PROFILE_HIDDEN_CHROME).
  const hideProfileSelect = profileHidesChrome('strip.profile-select', env)
  const hideChoose = profileHidesChrome('strip.choose', env)
  const profileLabel = profiles.find(item => item.id === profile)?.label || profile
  const committedHeader = headerPosition(contract?.toolbar?.workspaceHeader)
  const layoutScope = JSON.stringify([scopeKey, profile])
  const [layout, setLayout] = useState(() => ({ scope: layoutScope, open: false, preview: null }))
  const activeLayout = layout.scope === layoutScope ? layout : { open: false, preview: null }
  const effectiveHeader = headerPosition(activeLayout.preview ?? committedHeader)
  const closeLayout = () => setLayout(current => current.scope === layoutScope && current.busy
    ? current : { scope: layoutScope, open: false, preview: null })
  useLayoutEffect(closeLayout, [layoutScope])
  // The ribbon's existing resize listener republishes its moved band edge.
  useLayoutEffect(() => { window.dispatchEvent(new Event('resize')) }, [effectiveHeader])
  useEscapeOwner('workspace-layout', activeLayout.open, closeLayout, { layer: 'sheet' })
  const [memory, setMemory] = useState(() => ({ scopeKey, entered: {} }))
  if (memory.scopeKey !== scopeKey) setMemory({ scopeKey, entered: {} })
  const entered = memory.scopeKey === scopeKey && memory.entered[profile] === true
  const projectToggle = useRef(null)
  const studioToggle = useRef(null)
  const viewport = useRef(null)
  const chooser = useRef(null)
  const [focusChooser, setFocusChooser] = useState(0)
  const previousActivation = useRef(activation)
  const previousSampleEntry = useRef(0)
  const pendingViewportFocus = useRef(null)
  const close = () => {
    onPanel('none')
    ;(panel === 'project' ? projectToggle : studioToggle).current?.focus()
  }
  useEscapeOwner('workspace-environment', panel !== 'none', close, { layer: 'drawer' })
  useLayoutEffect(() => {
    onPanel('none')
  }, [profile, scopeKey])
  useEffect(() => {
    const stored = readStoredChatSize({ scopeKey: composerDraftAccountScope() })
    applyChatWidthCssVar(stored.width)
  }, [scopeKey])
  // Declared after the reset above, so a new adoption key opens the Project sidebar even
  // when the scope changes in the same update. Consumed by value: mounts and repeats never open it.
  const previousProjectRequest = useRef(projectRequest)
  useLayoutEffect(() => {
    if (!projectRequest || projectRequest === previousProjectRequest.current) return
    previousProjectRequest.current = projectRequest
    onPanel('project')
  }, [projectRequest])
  useLayoutEffect(() => {
    if (focusChooser) chooser.current?.querySelector('button')?.focus()
  }, [focusChooser])
  useLayoutEffect(() => {
    if (!chooseRequest) return
    setMemory(current => ({ ...current, entered: { ...current.entered, [profile]: false } }))
    onPanel('none')
    setFocusChooser(value => value + 1)
  }, [chooseRequest])
  useLayoutEffect(() => {
    if (panel === 'project') document.querySelector('.browser-project-panel .browser-panel-heading button')?.focus()
    if (panel === 'studio') document.getElementById('browser-studio-close')?.focus()
  }, [panel])
  const enter = (destination = 'none') => {
    onEnter?.()
    setMemory(current => ({ scopeKey, entered: { ...(current.scopeKey === scopeKey ? current.entered : {}), [profile]: true } }))
    onPanel(destination)
    if (destination === 'none') pendingViewportFocus.current = profile
  }
  useLayoutEffect(() => {
    if (activation !== previousActivation.current) {
      previousActivation.current = activation
      setMemory(current => ({ scopeKey, entered: { ...(current.scopeKey === scopeKey ? current.entered : {}), browser: true } }))
      onPanel('none')
      pendingViewportFocus.current = 'browser'
    }
  }, [activation, profile, scopeKey])
  useLayoutEffect(() => {
    // Consume by request value, so Choose, profile and scope changes cannot replay it.
    if (!sampleEntry?.request || sampleEntry.request === previousSampleEntry.current) return
    previousSampleEntry.current = sampleEntry.request
    const target = sampleEntry.profile
    if (!target) return
    onEnter?.()
    setMemory(current => ({ scopeKey, entered: { ...(current.scopeKey === scopeKey ? current.entered : {}), [target]: true } }))
    onPanel('none')
    pendingViewportFocus.current = target
  }, [sampleEntry, scopeKey])
  useLayoutEffect(() => {
    if (!entered || panel !== 'none' || pendingViewportFocus.current !== profile) return
    pendingViewportFocus.current = null
    viewport.current?.focus()
  }, [entered, panel, profile])
  return <>
    <section className="workspace-environment" data-profile={profile} data-workspace-header={effectiveHeader} data-entered={entered ? 'true' : 'false'} aria-label={`${profile} environment`}>
      <div ref={viewport} tabIndex={-1} role="region" className="environment-focus" aria-label={`${profile} workspace`} />
      <div className="environment-backdrop" aria-hidden="true">{profile === 'ios' && <div className="environment-phone" />}</div>
      <div ref={chooser} className="environment-chooser" aria-hidden={entered ? 'true' : undefined} inert={entered ? INERT_VALUE : undefined}>
        <p>{profileLabel}</p>
        <h1>What would you like to work on?</h1>
        <button type="button" tabIndex={entered ? -1 : undefined} onClick={() => enter('project')}>Open project or material</button>
        <button type="button" tabIndex={entered ? -1 : undefined} onClick={() => { onDescribe?.(); enter('studio') }}>Describe what to create</button>
        {hasContent && <button type="button" tabIndex={entered ? -1 : undefined} onClick={() => enter()}>Continue workspace</button>}
        {typeof onSignIn === 'function' && <button type="button" className="environment-signin" tabIndex={entered ? -1 : undefined} onClick={() => onSignIn()}>Sign in</button>}
      </div>
      <nav className="environment-strip" aria-label="Workspace controls">
        <button ref={projectToggle} type="button" aria-expanded={panel === 'project'} aria-controls="environment-project-panel"
          onClick={() => panel === 'project' ? close() : enter('project')}>Project</button>
        {hideProfileSelect ? <span className="environment-profile-name">{profileLabel}</span>
          : <label>Profile<select aria-label="Workspace profile" value={profile} onChange={event => onSelect?.(event.target.value)}>
            {profiles.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
          </select></label>}
        {externalLinks.map(link => <a key={link.id} className="environment-external-link" data-surface={link.id}
          href={link.href} target="_blank" rel="noopener noreferrer"
          title={`Opens the ${link.label} in a new tab`} aria-label={`${link.label} (opens in a new tab)`}>
          {link.label} <span aria-hidden="true">&#8599;</span>
        </a>)}
        {!hideChoose && <button type="button" onClick={() => {
          setMemory(current => ({ ...current, entered: { ...current.entered, [profile]: false } }))
          onPanel('none')
          setFocusChooser(value => value + 1)
        }}>Choose</button>}
        <button ref={studioToggle} type="button" aria-expanded={panel === 'studio'} aria-controls="project-workspace-activity"
          onClick={() => panel === 'studio' ? close() : enter('studio')}>Studio</button>
        <span className="environment-strip-end">
          {layoutProfile(profile) && <button type="button" aria-expanded={activeLayout.open} onClick={() => activeLayout.open ? closeLayout() : setLayout({ scope: layoutScope, open: true, preview: null })}>Layout</button>}
        </span>
      </nav>
      {layoutProfile(profile) && activeLayout.open && <WorkspaceLayoutAsk key={layoutScope} scopeKey={scopeKey} profile={profile}
        mock={mock} canApplyLayout={canApplyLayout} position={committedHeader} onClose={closeLayout}
        onBusyChange={busy => setLayout(current => current.scope === layoutScope ? { ...current, busy } : current)}
        onPreview={preview => setLayout(current => current.scope === layoutScope ? { ...current, preview } : current)} />}
    </section>
    <div id="environment-project-panel" className="browser-project-panel" hidden={panel !== 'project'}
      inert={panel !== 'project' ? INERT_VALUE : undefined} role="region" aria-label="Project sidebar">
      <div className="browser-panel-heading"><strong>Project</strong><button type="button" onClick={close}>Close Project</button></div>
      {children}
    </div>
  </>
}
