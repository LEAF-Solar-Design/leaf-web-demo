import React, { useState } from 'react'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as drawingApi from '../../api.js'
import { DrawingSyncRow } from '../LeafPlatformScene.jsx'

vi.mock('../../api.js', async (importOriginal) => ({
  ...await importOriginal(),
  getDrawingVersions: vi.fn(),
  getDrawingSyncStatus: vi.fn(),
  getDrawingVersionPlan: vi.fn(),
  ackDrawingSync: vi.fn(),
  takeCheckout: vi.fn(),
  releaseCheckout: vi.fn(),
  saveEditedDrawingVersion: vi.fn(),
}))

const drawingStoreId = 'store-drawing'
const drawingVersionId = 'project-drawing-version'
const project = { drawing_versions: [
  { version_id: drawingVersionId, provenance: { source: { drawing_id: drawingStoreId, version: 1 } } },
] }
const digest = 'a'.repeat(64)

async function renderSyncRow(cursor, documentFingerprint = null) {
  const ready = { drawingVersionId, documentFingerprint,
    syncCursor: cursor == null ? null : { drawingStoreId, version: cursor } }
  const bridge = {
    applyPlan: vi.fn().mockResolvedValue({ status: 'applied' }),
    exportDxf: vi.fn().mockResolvedValue({ bytes: new Uint8Array([1]), sha256: digest }),
    syncCursor: vi.fn().mockResolvedValue({ status: 'applied' }),
  }
  function Harness() {
    const [working, setWorking] = useState(false)
    return <DrawingSyncRow {...{ project, ready, bridge, working, setWorking }} />
  }
  await act(async () => { render(<Harness />) })
  return bridge
}

describe('DrawingSyncRow', () => {
  let hidden
  beforeEach(() => {
    vi.clearAllMocks()
    vi.useFakeTimers()
    hidden = false
    vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden)
    drawingApi.getDrawingVersions.mockResolvedValue({ head: 2, versions: [{ v: 2, parent: 1 }] })
    drawingApi.getDrawingSyncStatus.mockResolvedValue({ head: 2, pending_pull: true, pull_requested_version: 2 })
    drawingApi.getDrawingVersionPlan.mockResolvedValue({
      plan_text: `LEAF_MUTATION_PLAN|1\nBASE_SHA256|${digest}\n`, plan_sha256: digest, result_sha256: digest,
    })
    drawingApi.ackDrawingSync.mockResolvedValue({})
    drawingApi.takeCheckout.mockResolvedValue({ acquired: true, checkout_capability: 'checkout-token' })
    drawingApi.releaseCheckout.mockResolvedValue({})
    drawingApi.saveEditedDrawingVersion.mockResolvedValue({ new_version: { version: 3 } })
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
  })

  it('applies and acknowledges the queued pull once', async () => {
    const bridge = await renderSyncRow(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(drawingApi.getDrawingSyncStatus).toHaveBeenCalledWith(drawingStoreId)
    expect(bridge.applyPlan).toHaveBeenCalledWith(expect.objectContaining({ parentVersion: 1, resultVersion: 2 }))
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledWith(drawingStoreId, { cursorVersion: 2, direction: 'pull' })
    expect(screen.getByText('Up to date with version 2.')).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(bridge.applyPlan).toHaveBeenCalledTimes(1)
  })

  it('adopts a matching base and pulls before allowing Publish when Studio requested sync', async () => {
    const bridge = await renderSyncRow(null)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(bridge.exportDxf).toHaveBeenCalledTimes(1)
    expect(bridge.syncCursor).toHaveBeenCalledWith({ drawingStoreId, version: 1, exportSha256: digest })
    expect(bridge.applyPlan).toHaveBeenCalledWith(expect.objectContaining({ parentVersion: 1, resultVersion: 2 }))
    expect(bridge.syncCursor.mock.invocationCallOrder[0]).toBeLessThan(bridge.applyPlan.mock.invocationCallOrder[0])
    expect(drawingApi.saveEditedDrawingVersion).not.toHaveBeenCalled()
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledWith(drawingStoreId, { cursorVersion: 2, direction: 'pull' })
  })

  it('adopts a DWG-backed base using the host DWG fingerprint rather than its DXF export digest', async () => {
    const dwgDigest = 'b'.repeat(64)
    drawingApi.getDrawingVersionPlan.mockResolvedValue({
      plan_text: `LEAF_MUTATION_PLAN|1\nBASE_SHA256|${dwgDigest}\n`,
      plan_sha256: digest, result_sha256: digest,
    })
    const bridge = await renderSyncRow(null, `sha256:${dwgDigest}`)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(bridge.exportDxf).toHaveBeenCalledTimes(1)
    expect(bridge.syncCursor).toHaveBeenCalledWith({ drawingStoreId, version: 1, exportSha256: digest })
    expect(bridge.applyPlan).toHaveBeenCalledWith(expect.objectContaining({ parentVersion: 1, resultVersion: 2 }))
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledWith(drawingStoreId, { cursorVersion: 2, direction: 'pull' })
  })

  it('acknowledges an applied requested version even when the next head has no plan', async () => {
    drawingApi.getDrawingSyncStatus.mockResolvedValue({ head: 3, pending_pull: true, pull_requested_version: 2 })
    drawingApi.getDrawingVersions.mockResolvedValue({ head: 3, versions: [
      { v: 2, parent: 1 }, { v: 3, parent: 2 },
    ] })
    drawingApi.getDrawingVersionPlan.mockImplementation(async (_id, version) => {
      if (version === 3) throw Object.assign(new Error('no_plan'), { status: 404 })
      return { plan_text: `LEAF_MUTATION_PLAN|1\nBASE_SHA256|${digest}\n`,
        plan_sha256: digest, result_sha256: digest }
    })
    const bridge = await renderSyncRow(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(bridge.applyPlan).toHaveBeenCalledWith(expect.objectContaining({ resultVersion: 2 }))
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledWith(drawingStoreId, { cursorVersion: 2, direction: 'pull' })
    expect(screen.getByText('no_plan')).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(bridge.applyPlan).toHaveBeenCalledTimes(1)
  })

  it('retries a failed pull ack on a later poll after the cursor already reached the request', async () => {
    const bridge = await renderSyncRow(1)
    drawingApi.ackDrawingSync.mockRejectedValueOnce(new Error('unreachable'))
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(bridge.applyPlan).toHaveBeenCalledTimes(1)
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledTimes(2)
    expect(drawingApi.ackDrawingSync).toHaveBeenLastCalledWith(drawingStoreId, { cursorVersion: 2, direction: 'pull' })
    expect(bridge.applyPlan).toHaveBeenCalledTimes(1)
  })

  it('suppresses automatic Pull while the palette is hidden', async () => {
    hidden = true
    const bridge = await renderSyncRow(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(drawingApi.getDrawingSyncStatus).not.toHaveBeenCalled()
    expect(bridge.applyPlan).not.toHaveBeenCalled()
  })

  it('acknowledges a manual Pull after AutoCAD applies the plan', async () => {
    await renderSyncRow(1)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Pull' })) })
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledWith(drawingStoreId, { cursorVersion: 2, direction: 'pull' })
  })

  it('acknowledges a manual Publish after AutoCAD stamps its cursor', async () => {
    const bridge = await renderSyncRow(null)
    drawingApi.ackDrawingSync.mockRejectedValueOnce(new Error('unreachable'))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Publish drawing' })) })
    expect(bridge.syncCursor).toHaveBeenCalledWith({ drawingStoreId, version: 3, exportSha256: digest })
    expect(drawingApi.ackDrawingSync).toHaveBeenCalledWith(drawingStoreId, { cursorVersion: 3, direction: 'publish' })
    expect(screen.getByText('Published as version 3.')).toBeInTheDocument()
  })
})
