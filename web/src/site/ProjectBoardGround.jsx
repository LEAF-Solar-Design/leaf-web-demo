import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { BOARD_THEME_KEY, readBoardTheme, writeBoardTheme } from '../lib/themePreference.js'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'
import WorldSpaceBoard from './WorldSpaceBoard.jsx'
import { BoardTiles } from './BoardTiles.jsx'
import { START_BOARD_COPY } from './startBoardCopy.js'
import { EMPTY_WORKSPACE_PROJECT } from './workspaceProjectState.js'
import { WorkspaceProjectSlot } from '../components/ProductSurfaceTabs.jsx'
import { NO_OCCLUDERS, useGroundWindow, windowStyle } from './groundWindow.js'

export function ProjectBoardGround({
  active = false, workspaceProject = null, workspace = null, drawing = null, catalog = null, mock = false,
  leavingGround = null,
  contained = false, onReturnToDrawing = null, headingRef = null, startFocusRequest = 0,
  themeable = !contained,
  onCreateProject = null,
  occluders = NO_OCCLUDERS,
  studioPresentation = false, studioShell = false,
  actions, panel,
  worldSpace = import.meta.env.VITE_WORLD_SPACE_BOARD === '1', store,
}) {
  const state = workspaceProject || EMPTY_WORKSPACE_PROJECT
  const [theme, setTheme] = useState(() => readBoardTheme())
  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onStorage = (event) => {
      if (event.key === BOARD_THEME_KEY || event.key === null) setTheme(readBoardTheme())
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])
  const lightBoard = themeable && theme === 'light'
  const themeToggle = themeable && (
    <button
      type="button"
      className="ground-theme-toggle"
      aria-pressed={theme === 'light'}
      title={theme === 'light' ? 'Switch the board back to the dark theme' : ENV_STUDIO_CONCEPT_C ? 'Switch the board to the light theme' : 'Switch the board to the light paper theme'}
      onClick={() => {
        const next = theme === 'light' ? 'dark' : 'light'
        setTheme(next)
        writeBoardTheme(next)
      }}
    >Light board</button>
  )
  const boardRef = useRef(null)
  const leaving = leavingGround === 'board'
  const win = useGroundWindow(active || leaving, contained, boardRef, occluders)
  const localHeadingRef = useRef(null)
  const containedHeadingRef = headingRef || localHeadingRef
  const lastFocusRequest = useRef(0)
  useLayoutEffect(() => {
    if (!active || !contained || !win || startFocusRequest <= lastFocusRequest.current) return
    lastFocusRequest.current = startFocusRequest
    containedHeadingRef.current?.focus()
  }, [active, contained, win, startFocusRequest, containedHeadingRef])
  // In the shared shell the board owns its heading and measured window.
  // Outside it the legacy product frame still supplies Browser's heading.
  return (
    <div
      className={`studio-ground-board${lightBoard ? ' leaf-light' : ''}`}
      data-board-theme={lightBoard ? 'light' : undefined}
      data-leaf-theme={lightBoard && !ENV_STUDIO_CONCEPT_C ? 'paper' : undefined}
      ref={boardRef}
      data-ground="browser"
      data-studio-shell={studioShell ? 'cockpit' : undefined}
      data-board-layout={contained ? 'contained' : undefined}
      data-studio-presentation={studioPresentation ? 'true' : undefined}
      data-project-state={state.kind}
      hidden={!active && !leaving}
      data-ground-phase={leaving ? 'leaving' : active && leavingGround ? 'entering' : undefined}
      aria-hidden={leaving ? 'true' : undefined}
      inert={leaving ? '' : undefined}
      role="region"
      aria-label="Project workspace"
    >
      <div className="ground-desk" style={windowStyle(win)} data-measured={win ? 'true' : 'false'}>
        {!contained && themeToggle}
        {contained && (
          <header className="ground-board-header">
            <div>
              <h1 ref={containedHeadingRef} tabIndex={-1}>{START_BOARD_COPY.heading}</h1>
              {state.kind !== 'project' && <p>{drawing?.name || state.drawingName}</p>}
              <WorkspaceProjectSlot state={state} onCreateProject={onCreateProject} studioPresentation={studioPresentation} mock={mock} />
            </div>
            {onReturnToDrawing && <button type="button" onClick={onReturnToDrawing}>{START_BOARD_COPY.returnToDrawing}</button>}
            {themeToggle}
          </header>
        )}
        {typeof actions?.onOpenSettings === 'function' && (
          <button type="button" onClick={actions.onOpenSettings}>Project settings</button>
        )}
        {typeof actions?.onOpenPhotos === 'function' && (
          <button type="button" onClick={actions.onOpenPhotos}>Material</button>
        )}
        {panel}
        {worldSpace ? (
          <WorldSpaceBoard key={workspaceProject?.project_id || 'anonymous'} scopeId={workspaceProject?.project_id || 'anonymous'} viewport={win} store={store}>
            {(renderTile) => <BoardTiles workspace={workspace} drawing={drawing} catalog={catalog} renderTile={renderTile} studioPresentation={studioPresentation} actions={actions} />}
          </WorldSpaceBoard>
        ) : (
          <div className="ground-tiles">
            <BoardTiles workspace={workspace} drawing={drawing} catalog={catalog} studioPresentation={studioPresentation} actions={actions} />
          </div>
        )}
        {mock && <p className="ground-note">Offline demo build: no workspace service stands behind this board.</p>}
      </div>
    </div>
  )
}
