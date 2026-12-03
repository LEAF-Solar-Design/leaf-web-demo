// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import SiteRoot from './SiteRoot.jsx'
import { CONSOLE_CONVERSE_DRAWING_ID } from '../controllers/workspaceMount.js'

const lifecycle = vi.hoisted(() => ({ mounts: 0, unmounts: 0, drawingOptions: null }))

vi.mock('../api.js', () => ({
  getDrawingIntake: vi.fn(),
  getDrawingVersions: vi.fn(),
  redoDrawing: vi.fn(),
  undoDrawing: vi.fn(),
}))
vi.mock('./StageScene.jsx', () => ({ default: () => null }))
vi.mock('./LandingCast.jsx', () => ({ enterWorkspace: vi.fn() }))
vi.mock('./ContinuityStore.jsx', () => ({ default: ({ children }) => children }))
vi.mock('./router.js', () => ({
  useRoute: () => ({ path: '/app', hash: '' }),
  navigate: vi.fn(),
}))
vi.mock('../App.jsx', () => ({ default: () => <div data-testid="app-stub" /> }))
vi.mock('../auth.js', () => ({
  isSignedIn: () => false,
  isAuthRedirectCallback: () => false,
  handleRedirectCallback: async () => false,
  login: async () => {},
}))
vi.mock('../drawing/DrawingIdentityProvider.jsx', async () => {
  const { createContext, useContext, useState } = await import('react')
  const IdentityContext = createContext(null)
  return {
    DRAWING_MODE_CONSOLE: 'console',
    DRAWING_MODE_OPERATOR: 'operator',
    DrawingIdentityProvider: ({ children }) => {
      const [drawingId, setDrawingId] = useState(null)
      return (
        <IdentityContext.Provider value={{ drawingId }}>
          <button onClick={() => setDrawingId('drawing-A')}>Open drawing A</button>
          <button onClick={() => setDrawingId('drawing-B')}>Open drawing B</button>
          <button onClick={() => setDrawingId(null)}>Clear drawing</button>
          {children}
        </IdentityContext.Provider>
      )
    },
    useDrawingIdentity: () => useContext(IdentityContext),
  }
})
vi.mock('../controllers/WorkspaceControllerProvider.jsx', async () => {
  const { useEffect, useRef } = await import('react')
  return {
    WorkspaceControllerProvider: ({ drawingId, retryNotFound, drawingOptions, children }) => {
      const instance = useRef({})
      lifecycle.drawingOptions = drawingOptions
      useEffect(() => {
        lifecycle.mounts += 1
        return () => { lifecycle.unmounts += 1 }
      }, [])
      return (
        <div data-testid="workspace-provider" data-drawing-id={drawingId} data-retry={String(retryNotFound)}>
          <span ref={(node) => { if (node) node.workspaceInstance = instance.current }} data-testid="workspace-instance" />
          {children}
        </div>
      )
    },
  }
})

afterEach(() => {
  cleanup()
  lifecycle.mounts = 0
  lifecycle.unmounts = 0
  lifecycle.drawingOptions = null
})

describe('console workspace identity binding', () => {
  it('follows the canvas identity from the sample to A to B and back without remounting the provider', async () => {
    render(<SiteRoot />)
    await screen.findByTestId('app-stub')
    const provider = screen.getByTestId('workspace-provider')
    const instance = screen.getByTestId('workspace-instance').workspaceInstance
    const drawingOptions = lifecycle.drawingOptions
    expect(provider).toHaveAttribute('data-drawing-id', CONSOLE_CONVERSE_DRAWING_ID)
    expect(provider).toHaveAttribute('data-retry', 'true')
    expect(drawingOptions).toEqual({})
    expect(Object.isFrozen(drawingOptions)).toBe(true)
    expect(lifecycle.mounts).toBe(1)

    for (const [name, drawingId] of [
      ['Open drawing A', 'drawing-A'],
      ['Open drawing B', 'drawing-B'],
      ['Clear drawing', CONSOLE_CONVERSE_DRAWING_ID],
    ]) {
      fireEvent.click(screen.getByRole('button', { name }))
      expect(screen.getByTestId('workspace-provider')).toBe(provider)
      expect(provider).toHaveAttribute('data-drawing-id', drawingId)
      expect(provider).toHaveAttribute('data-retry', 'true')
      expect(lifecycle.drawingOptions).toBe(drawingOptions)
      expect(screen.getByTestId('workspace-instance').workspaceInstance).toBe(instance)
      expect(lifecycle.mounts).toBe(1)
      expect(lifecycle.unmounts).toBe(0)
    }
  })
})
