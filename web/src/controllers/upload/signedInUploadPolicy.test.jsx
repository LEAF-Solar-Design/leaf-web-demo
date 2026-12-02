import React, { useSyncExternalStore } from 'react'
import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import DrawingUploadControl from '../../components/DrawingUploadControl.jsx'
import { createDrawingUploadController } from './createDrawingUploadController.js'
import useDrawingUploadController from './useDrawingUploadController.js'
import { getGuestUploadPolicy, uploadDrawing } from '../../api.js'

const session = vi.hoisted(() => ({
  signedIn: true,
  unauthorizedListener: null,
  unsubscribeUnauthorized: vi.fn(),
  unsubscribeTokenStored: vi.fn(),
}))

vi.mock('../../api.js', () => ({
  getGuestUploadPolicy: vi.fn(),
  getDrawingUploadStatus: vi.fn(),
  getUploadedDrawingIntake: vi.fn(),
  uploadDrawing: vi.fn(),
  subscribeUnauthorized: vi.fn((listener) => {
    session.unauthorizedListener = listener
    return session.unsubscribeUnauthorized
  }),
}))

vi.mock('../../auth.js', () => ({
  isSignedIn: () => session.signedIn,
  subscribeTokenStored: vi.fn(() => session.unsubscribeTokenStored),
}))

const file = { name: 'roof.dxf', size: 10 }
const accountPolicy = { enabled: false, guest_enabled: false, account_enabled: true, accepted: ['.dxf'], max_bytes: 1024 }
const controllers = []

function UploadControl({ controller }) {
  const { policy, policyLoading, busy, phase, error } = useSyncExternalStore(controller.subscribe, controller.getSnapshot)
  return <DrawingUploadControl policy={policy} policyLoading={policyLoading} busy={busy} phase={phase} error={error} onUpload={controller.upload} />
}

function HookUploadControl() {
  const { policy, policyLoading, busy, phase, error, actions } = useDrawingUploadController()
  return <DrawingUploadControl policy={policy} policyLoading={policyLoading} busy={busy} phase={phase} error={error} onUpload={actions.upload} />
}

function setup({ policy = accountPolicy, signedIn } = {}) {
  const services = {
    policy: vi.fn().mockResolvedValue(policy),
    upload: vi.fn().mockResolvedValue({ drawing_id: 'd1', status: 'ready' }),
    status: vi.fn().mockResolvedValue({ status: 'ready' }),
    intake: vi.fn().mockResolvedValue({}),
    wait: vi.fn(),
    ...(signedIn ? { signedIn } : {}),
  }
  const controller = createDrawingUploadController({ services })
  controllers.push(controller)
  render(<UploadControl controller={controller} />)
  return { controller, services }
}

afterEach(() => {
  controllers.splice(0).forEach((controller) => controller.dispose())
  cleanup()
})

describe('signed-in upload policy', () => {
  it('enables account uploads for a signed-in user when guest uploads are off', async () => {
    const { controller, services } = setup({ signedIn: () => true })
    await act(async () => { await controller.loadPolicy() })
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeEnabled()
    await act(async () => { await controller.upload(file) })
    expect(services.upload).toHaveBeenCalledTimes(1)
  })

  it('asks a guest to sign in and refuses their upload', async () => {
    const { controller, services } = setup({ signedIn: () => false })
    await act(async () => { await controller.loadPolicy() })
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeDisabled()
    expect(screen.getByText('Sign in to upload')).toBeInTheDocument()
    await act(async () => { await controller.upload(file) })
    expect(services.upload).not.toHaveBeenCalled()
    expect(controller.getSnapshot().error).toContain('Sign in')
  })

  it('disables uploads when both deployment switches are off even when signed in', async () => {
    const { controller } = setup({ policy: { ...accountPolicy, account_enabled: false }, signedIn: () => true })
    await act(async () => { await controller.loadPolicy() })
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeDisabled()
    expect(screen.getByText('Uploads unavailable')).toBeInTheDocument()
  })

  it('keeps uploads enabled for an older server without a sign-in service', async () => {
    const { controller } = setup({ policy: { enabled: true, accepted: ['.dxf'], max_bytes: 1024 } })
    await act(async () => { await controller.loadPolicy() })
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeEnabled()
  })

  it('refreshes access after sign-in and rechecks sign-out before uploading', async () => {
    let signed = false
    const { controller, services } = setup({ signedIn: () => signed })
    await act(async () => { await controller.loadPolicy() })
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeDisabled()
    signed = true
    act(() => controller.refreshAccess())
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeEnabled()
    expect(services.policy).toHaveBeenCalledTimes(1)
    signed = false
    await act(async () => { await controller.upload(file) })
    expect(services.upload).not.toHaveBeenCalled()
    expect(controller.getSnapshot().error).toContain('Sign in')
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeDisabled()
    expect(screen.getByText('Sign in to upload')).toBeInTheDocument()
  })

  it('disables uploads on session expiry without an upload attempt', async () => {
    session.signedIn = true
    getGuestUploadPolicy.mockResolvedValue(accountPolicy)
    const { unmount } = render(<HookUploadControl />)
    expect(await screen.findByText('1 MB max')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeEnabled()

    session.signedIn = false
    act(() => session.unauthorizedListener())

    expect(screen.getByRole('button', { name: 'Upload DWG or DXF' })).toBeDisabled()
    expect(screen.getByText('Sign in to upload')).toBeInTheDocument()
    expect(uploadDrawing).not.toHaveBeenCalled()

    unmount()
    expect(session.unsubscribeUnauthorized).toHaveBeenCalledTimes(1)
    expect(session.unsubscribeTokenStored).toHaveBeenCalledTimes(1)
  })
})
