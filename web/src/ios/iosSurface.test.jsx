/**
 * IosSurface. Card D-2 acceptance oracle:
 *   Renders setup status strictly from the contract; every state (ready,
 *   in-progress, unavailable, never-configured) has a distinct truthful
 *   view; no state fabricates progress. With ios_surface off: dormant
 *   placeholder.
 *
 * The contract is D-1's leaf.ios-ship-surface.v1 (server-validated in
 * server/routers/ios_surface.py): readiness = { healthy, launchable }
 * booleans, build_stage from the published 14-word vocabulary or null,
 * receipt_id, reported_at. The four views are derivations of those fields —
 * no invented state/detail/progress fields exist anywhere in this suite.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'

import IosSurface from './IosSurface.jsx'
import { DeviceGround } from './DeviceGround.jsx'
import { useIosShipController } from './useIosShipController.js'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const importedSources = ['a', 'b'].map((letter) => ({ source_revision: letter.repeat(40), source_sha256: 'c'.repeat(64),
  bundle_identifier: 'com.example.app', marketing_version: '1.0', build_number: '12' }))
const importedShip = (overrides = {}) => ({ phase: 'setup-required', readiness: { setupState: 'no-approved-revision' },
  revision: 'r1', sources: importedSources, approvals: [], canApprove: false, ...overrides })

it.each([
  ['exporting', null, 'Sending to build service', false],
  ['uploaded', null, 'Sending to build service', false],
  ['importing', null, 'Importing', false],
  ['imported', null, 'Ready to approve', false],
  ['stalled', null, 'Import failed: the build service did not respond', true],
  ['refused', 'bundle_unavailable', 'Import failed: the build service could not read this revision', true],
  ['refused', 'transient', 'Import failed: the build service could not read this revision', true],
  ...['receipt_digest_mismatch', 'path_binding_mismatch', 'tree_digest_mismatch', 'bundle_identity_mismatch', 'catalog_conflict', null]
    .map((reason) => ['refused', reason, 'Import failed: this revision cannot be imported', false]),
  ['future_state', null, 'Import status unavailable', false],
])('W2 renders the exact import label and Retry for %s %s', (state, reason, label, canRetry) => {
  const source_revision = importedSources[0].source_revision
  const retryImport = vi.fn()
  const refreshSources = vi.fn()
  render(<IosSurface enabled ship={importedShip({ sources: [], imports: [{ source_revision, state, reason }], retryImport, refreshSources })} />)
  const row = screen.getByTestId('ios-ship-import')
  expect(screen.getByRole('heading', { name: 'iOS project source' })).toBeInTheDocument()
  expect(within(row).getByText(label, { exact: true })).toBeInTheDocument()
  expect(row).toHaveTextContent(source_revision.slice(0, 12))
  expect(row).not.toHaveTextContent(source_revision)
  const retry = within(row).queryByRole('button', { name: `Retry import ${source_revision.slice(0, 12)}` })
  if (canRetry) {
    expect(retry).toBeEnabled()
    fireEvent.click(retry)
    expect(retryImport).toHaveBeenCalledWith(source_revision)
  } else expect(retry).not.toBeInTheDocument()
  expect(screen.queryByTestId('ios-ship-approve')).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Refresh imported sources' }))
  expect(refreshSources).toHaveBeenCalledTimes(1)
})

function ImportSurface() {
  const ship = useIosShipController({ projectId: 'p1', tenantKey: 'import-test', revision: null, sessionActive: true })
  return <IosSurface enabled ship={ship} />
}

it('W2 disables only the pending revision Retry and refreshes imports after the exact POST', async () => {
  const imports = importedSources.map((source) => ({ source_revision: source.source_revision, state: 'stalled', reason: null }))
  const catalog = { ok: true, sources: [], approvals: [], imports, can_approve: false }
  let resolveRetry
  const fetch = vi.fn(async (url, init) => {
    const path = new URL(url, 'http://localhost').pathname
    if (init.method === 'POST') return new Promise((resolve) => { resolveRetry = resolve })
    expect(path).toBe('/api/projects/p1/ios/sources')
    return { ok: true, json: async () => catalog }
  })
  vi.stubGlobal('fetch', fetch)
  render(<ImportSurface />)
  const retry = await screen.findByRole('button', { name: 'Retry import aaaaaaaaaaaa' })
  fireEvent.click(retry)
  expect(retry).toBeDisabled()
  expect(screen.getByRole('button', { name: 'Retry import bbbbbbbbbbbb' })).toBeEnabled()
  expect(new URL(fetch.mock.calls[1][0], 'http://localhost').pathname).toBe(`/api/projects/p1/ios/sources/${imports[0].source_revision}/retry-import`)
  expect(fetch.mock.calls[1][1].method).toBe('POST')
  await act(async () => { resolveRetry({ ok: true, json: async () => ({ ok: true, import: imports[0] }) }) })
  expect(fetch).toHaveBeenCalledTimes(3)
  expect(retry).toBeEnabled()
})

it('W2 keeps the import row and shows a plain message after a retry conflict', async () => {
  const entry = { source_revision: importedSources[0].source_revision, state: 'stalled', reason: null }
  const fetch = vi.fn(async (url, init) => init.method === 'POST'
    ? { ok: false, status: 409, json: async () => ({ error: { code: 'retry_not_allowed', message: 'private provider detail' } }) }
    : { ok: true, json: async () => ({ ok: true, sources: [], approvals: [], imports: [entry] }) })
  vi.stubGlobal('fetch', fetch)
  render(<ImportSurface />)
  fireEvent.click(await screen.findByRole('button', { name: 'Retry import aaaaaaaaaaaa' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('This revision cannot be retried. Refresh imported sources.')
  expect(screen.getByTestId('ios-ship-import')).toHaveTextContent('Import failed: the build service did not respond')
  expect(screen.getByRole('button', { name: 'Retry import aaaaaaaaaaaa' })).toBeEnabled()
  expect(document.body).not.toHaveTextContent('private provider detail')
})

it('W2 renders no import rows or error for an older sources response', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ ok: true, sources: [], approvals: [] }) })))
  await act(async () => { render(<ImportSurface />) })
  expect(screen.getByRole('button', { name: 'Refresh imported sources' })).toBeInTheDocument()
  expect(screen.queryByTestId('ios-ship-import')).not.toBeInTheDocument()
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})

it('F15 visibly selects a native source before offering approval without a drawing', () => {
  const selectSource = vi.fn()
  const approve = vi.fn()
  const ship = importedShip({ revision: null, selectSource, approve, canApprove: true })
  const view = render(<IosSurface enabled ship={ship} />)
  expect(screen.queryByTestId('ios-ship-approve')).not.toBeInTheDocument()
  expect(screen.getAllByRole('button', { name: 'Select native source' })).toHaveLength(2)
  fireEvent.click(screen.getAllByRole('button', { name: 'Select native source' })[1])
  expect(selectSource).toHaveBeenCalledWith(importedSources[1].source_revision)
  expect(approve).not.toHaveBeenCalled()
  const selected = { ...ship, revision: importedSources[1].source_revision,
    selectedSourceRevision: importedSources[1].source_revision, selectedSourceAvailable: true }
  view.rerender(<IosSurface enabled ship={selected} />)
  expect(screen.getByTestId('ios-selected-source')).toHaveTextContent(importedSources[1].source_revision)
  expect(screen.getByRole('button', { name: 'Native source selected' })).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getAllByTestId('ios-ship-approve')).toHaveLength(1)
  fireEvent.click(screen.getByTestId('ios-ship-approve'))
  expect(approve).toHaveBeenCalledWith(importedSources[1].source_revision)
  view.rerender(<IosSurface enabled ship={{ ...selected, selectionLocked: true }} />)
  expect(screen.getByRole('button', { name: 'Select native source' })).toBeDisabled()
  expect(screen.getByTestId('ios-ship-approve')).toBeDisabled()
  view.rerender(<IosSurface enabled ship={{ ...selected, sources: [], selectedSourceAvailable: false }} />)
  expect(screen.getByTestId('ios-selected-source')).toHaveTextContent(/no longer available/i)
  expect(screen.queryByTestId('ios-ship-approve')).not.toBeInTheDocument()
})

it('B4D row16 catalog metadata without sources leaves both legacy renders byte identical', () => {
  const ship = { phase: 'setup-required', readiness: { setupState: 'no-approved-revision' } }
  const metadata = { ...ship, approvals: [], sync: { status: 'unavailable' }, canApprove: true }
  const view = render(<IosSurface enabled ship={ship} />)
  const html = view.container.innerHTML
  view.rerender(<IosSurface enabled ship={metadata} />)
  expect(view.container.innerHTML).toBe(html)
  view.unmount()
  const ground = render(<DeviceGround active enabled ship={ship} />)
  const groundHtml = ground.container.innerHTML
  ground.rerender(<DeviceGround active enabled ship={metadata} />)
  expect(ground.container.innerHTML).toBe(groundHtml)
  expect(screen.queryByTestId('ios-ship-sources')).not.toBeInTheDocument()
})

it('B4D row17 shows catalog tuples states sync trouble and the empty list', () => {
  const ship = importedShip({ approvals: [{ revision: 'r1', source_revision: importedSources[0].source_revision, consumed_at: null }],
    sync: { status: 'provider_unavailable' } })
  const view = render(<IosSurface enabled ship={ship} />)
  const items = screen.getAllByTestId('ios-ship-source')
  expect(items).toHaveLength(2)
  expect(items[0]).toHaveTextContent('com.example.app · 1.0 (12) · aaaaaaaaaaaa')
  expect(items[1]).toHaveTextContent('com.example.app · 1.0 (12) · bbbbbbbbbbbb')
  expect(items[0]).toHaveAttribute('data-state', 'approved')
  expect(items[1]).toHaveAttribute('data-state', 'unapproved')
  expect(items[0]).toHaveAttribute('data-revision', importedSources[0].source_revision)
  expect(screen.getByTestId('ios-ship-sync')).toHaveTextContent('Source updates are unavailable. Showing saved versions. Check again shortly.')
  view.rerender(<IosSurface enabled ship={{ ...ship, sync: { status: 'ok' } }} />)
  expect(screen.queryByTestId('ios-ship-sync')).not.toBeInTheDocument()
  view.rerender(<IosSurface enabled ship={{ ...ship, sources: [] }} />)
  expect(screen.getByText('No imported source revision yet.')).toBeInTheDocument()
})

it('B4D row18 owner controls use the source revision and explain busy or missing authority', () => {
  const approve = vi.fn()
  const ship = importedShip({ sources: [importedSources[0]], canApprove: true, approve })
  const view = render(<IosSurface enabled ship={ship} />)
  fireEvent.click(screen.getByTestId('ios-ship-approve'))
  expect(approve).toHaveBeenCalledTimes(1)
  expect(approve).toHaveBeenCalledWith(importedSources[0].source_revision)
  view.rerender(<IosSurface enabled ship={{ ...ship, approving: true }} />)
  expect(screen.getByTestId('ios-ship-approve')).toBeDisabled()
  expect(screen.getByTestId('ios-ship-approve')).toHaveAttribute('title', 'The approval is being recorded.')
  view.rerender(<IosSurface enabled ship={{ ...ship, canApprove: false }} />)
  expect(screen.queryByTestId('ios-ship-approve')).not.toBeInTheDocument()
  expect(screen.getByText('Only the project owner can approve a source revision')).toBeInTheDocument()
  view.rerender(<IosSurface enabled ship={{ ...ship, revision: null }} />)
  expect(screen.queryByTestId('ios-ship-approve')).not.toBeInTheDocument()
  expect(screen.getByText('Select an imported native source before approving')).toBeInTheDocument()
})

it('B4D row19 approved and consumed sources have status text and no approval button', () => {
  render(<IosSurface enabled ship={importedShip({ canApprove: true, approve: vi.fn(), approvals: importedSources.map((source, index) => ({
    revision: 'r1', source_revision: source.source_revision, consumed_at: index ? '2026-01-01' : null,
  })) })} />)
  expect(screen.getByText('approved for the selected version')).toBeInTheDocument()
  expect(screen.getByText('approval consumed')).toBeInTheDocument()
  expect(screen.getAllByTestId('ios-ship-source')[1]).toHaveAttribute('data-state', 'consumed')
  expect(screen.queryByTestId('ios-ship-approve')).not.toBeInTheDocument()
})

it('B4D row20 reports catalog errors in an alert', () => {
  render(<IosSurface enabled ship={importedShip({ sourcesError: 'catalog unavailable' })} />)
  expect(screen.getByTestId('ios-ship-sources-error')).toHaveAttribute('role', 'alert')
  expect(screen.getByRole('alert')).toHaveTextContent('catalog unavailable')
})

it('I1 row8 absent ship preserves the existing surface and device render', () => {
  const contract = contractWith({ healthy: true, launchable: false }, 'MAC_ALLOCATED')
  const view = render(<IosSurface enabled contract={contract} />)
  const html = view.container.innerHTML
  expect(screen.getByText('iOS app')).toBeInTheDocument()
  expect(screen.getByText('Setting up: Build computer ready')).toBeInTheDocument()
  expect(screen.queryByTestId('ios-stage-ladder')).not.toBeInTheDocument()
  view.rerender(<IosSurface enabled contract={contract} ship={undefined} />)
  expect(view.container.innerHTML).toBe(html)
  view.unmount()
  const ground = render(<DeviceGround active enabled contract={contract} revision="r1" />)
  const groundHtml = ground.container.innerHTML
  expect(screen.getByText('TestFlight lane')).toBeInTheDocument()
  expect(screen.getByText('Apple account connected')).toBeInTheDocument()
  expect(screen.getByText('Approved revision')).toBeInTheDocument()
  expect(screen.getByTestId('device-state')).toHaveTextContent(/^Setting up$/)
  expect(screen.queryByTestId('ios-stage-ladder')).not.toBeInTheDocument()
  ground.rerender(<DeviceGround active enabled contract={contract} revision="r1" ship={undefined} />)
  expect(ground.container.innerHTML).toBe(groundHtml)
})

it('I1 row9 renders setup, provider progress, receipt and launch reason from ship', () => {
  const ship = { phase: 'setup-required', readiness: { setupState: 'no-approved-revision', setupAction: 'Approve revision r1' }, execution: null, receipt: null }
  const view = render(<IosSurface enabled ship={ship} onLaunch={() => {}} />)
  expect(view.container.querySelector('[data-rung="source"]')).toHaveAttribute('data-state', 'missing')
  expect(screen.getByText('Select an imported native source and ask the project owner to approve it.')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Launch TestFlight build' })).toBeDisabled()
  expect(screen.getByText('Finish setup before starting a build.')).toBeInTheDocument()
  const running = { ...ship, phase: 'running', readiness: { setupState: 'none' }, execution: { status: 'running', stage: 'BUILT', updated_at: '2026-09-17T12:00:00Z' } }
  view.rerender(<IosSurface enabled ship={running} />)
  expect(screen.getByText('App built')).toBeInTheDocument()
  expect(screen.getByText('2026-09-17T12:00:00Z')).toBeInTheDocument()
  expect(screen.queryByRole('button')).not.toBeInTheDocument()
  const succeeded = { ...running, phase: 'succeeded', execution: { status: 'succeeded' }, receipt: { kind: 'leaf.ios-testflight-receipt.v1', receipt_id: 'receipt1', bundle_identifier: 'com.leaf.test' } }
  view.rerender(<IosSurface enabled ship={succeeded} />)
  expect(screen.getByText('This build has succeeded.')).toBeInTheDocument()
  expect(screen.getByText('com.leaf.test')).toBeInTheDocument()
  view.unmount()
  const ground = render(<DeviceGround active enabled ship={ship} onLaunch={() => {}} />)
  expect(screen.getByText('Build and delivery status')).toBeInTheDocument()
  expect(screen.getByTestId('ios-stage-ladder')).toBeInTheDocument()
  expect(ground.container.querySelector('[data-rung="source"]')).toHaveAttribute('data-state', 'missing')
})

function contractWith(readiness, buildStage = null) {
  return {
    schema: 'leaf.ios-ship-surface.v1',
    project_id: 'proj-1',
    revision: 'rev-1',
    reported_at: '2026-08-19T18:00:00+00:00',
    readiness,
    build_stage: buildStage,
    receipt_id: null,
  }
}

describe('ios_surface flag off: dormant placeholder', () => {
  it('renders a neutral placeholder and no readiness detail, even when a contract is supplied', () => {
    render(<IosSurface enabled={false} contract={contractWith({ healthy: true, launchable: true })} />)
    expect(screen.getByLabelText('iOS readiness')).toHaveAttribute('data-state', 'dormant')
    expect(screen.queryByText(/ready/i)).not.toBeInTheDocument()
  })

  it('stays dormant with no contract prop at all', () => {
    render(<IosSurface enabled={false} />)
    expect(screen.getByLabelText('iOS readiness')).toHaveAttribute('data-state', 'dormant')
  })
})

describe('each derived state has a distinct truthful view', () => {
  it('ready: healthy && launchable', () => {
    render(<IosSurface enabled contract={contractWith({ healthy: true, launchable: true }, 'RECEIPT')} />)
    const el = screen.getByLabelText('iOS readiness')
    expect(el).toHaveAttribute('data-state', 'ready')
    expect(screen.getByText('Ready')).toBeInTheDocument()
  })

  it('in-progress: healthy && !launchable, signal is the contract build_stage word', () => {
    render(<IosSurface enabled contract={contractWith({ healthy: true, launchable: false }, 'MAC_ALLOCATED')} />)
    const el = screen.getByLabelText('iOS readiness')
    expect(el).toHaveAttribute('data-state', 'in-progress')
    expect(screen.getByText(/Setting up: Build computer ready/)).toBeInTheDocument()
  })

  it('in-progress with a null build_stage: plain label, no invented stage text', () => {
    render(<IosSurface enabled contract={contractWith({ healthy: true, launchable: false }, null)} />)
    expect(screen.getByLabelText('iOS readiness')).toHaveAttribute('data-state', 'in-progress')
    expect(screen.getByText('Setting up')).toBeInTheDocument()
    expect(screen.queryByText(/—/)).not.toBeInTheDocument()
  })

  it('unavailable: healthy === false wins regardless of launchable', () => {
    render(<IosSurface enabled contract={contractWith({ healthy: false, launchable: true }, 'BUILT')} />)
    const el = screen.getByLabelText('iOS readiness')
    expect(el).toHaveAttribute('data-state', 'unavailable')
    expect(el).toHaveAttribute('role', 'alert')
    expect(screen.getByText('Unavailable')).toBeInTheDocument()
  })

  it('never-configured: no contract published (null)', () => {
    render(<IosSurface enabled contract={null} />)
    const el = screen.getByLabelText('iOS readiness')
    expect(el).toHaveAttribute('data-state', 'never-configured')
    expect(screen.getByText('Not yet configured')).toBeInTheDocument()
  })

  it('all four states render distinctly', () => {
    const seen = new Set()
    for (const [readiness, stage] of [
      [{ healthy: true, launchable: true }, null],
      [{ healthy: true, launchable: false }, 'BUILT'],
      [{ healthy: false, launchable: false }, null],
    ]) {
      const { unmount } = render(<IosSurface enabled contract={contractWith(readiness, stage)} />)
      seen.add(screen.getByLabelText('iOS readiness').getAttribute('data-state'))
      unmount()
    }
    const { unmount } = render(<IosSurface enabled contract={null} />)
    seen.add(screen.getByLabelText('iOS readiness').getAttribute('data-state'))
    unmount()
    expect(seen).toEqual(new Set(['ready', 'in-progress', 'unavailable', 'never-configured']))
  })
})

describe('no fabrication', () => {
  it('never renders a percentage: the contract has no progress field to show', () => {
    for (const [readiness, stage] of [
      [{ healthy: true, launchable: false }, 'UPLOADED'],
      [{ healthy: true, launchable: true }, 'RECEIPT'],
      [{ healthy: false, launchable: false }, null],
    ]) {
      const { unmount } = render(<IosSurface enabled contract={contractWith(readiness, stage)} />)
      expect(screen.queryByText(/%/)).not.toBeInTheDocument()
      unmount()
    }
  })

  it('a malformed contract (readiness missing booleans) renders nothing rather than a guessed state', () => {
    for (const bad of [
      contractWith({ healthy: true }),
      contractWith({ launchable: true }),
      contractWith('healthy'),
      contractWith(undefined),
    ]) {
      const { container, unmount } = render(<IosSurface enabled contract={bad} />)
      expect(container).toBeEmptyDOMElement()
      unmount()
    }
  })

  it('renders strictly from props: no fetch is issued', () => {
    const calls = []
    const realFetch = globalThis.fetch
    globalThis.fetch = (...args) => { calls.push(args); return Promise.reject(new Error('no')) }
    try {
      const { unmount } = render(<IosSurface enabled contract={contractWith({ healthy: true, launchable: true })} />)
      unmount()
    } finally {
      globalThis.fetch = realFetch
    }
    expect(calls).toEqual([])
  })
})
