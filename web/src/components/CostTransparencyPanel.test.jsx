import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import CostTransparencyPanel from './CostTransparencyPanel.jsx'
import { config, getCost, getUsage } from '../api.js'
import { registerEscapeOwner } from '../lib/useEscapeOwner.js'
import { RibbonWidget } from '../site/DraftingRibbon.jsx'

const title = 'What Leaf costs to operate'
const copy = 'This page shows what Leaf Automation actually costs to run and your share of it. It is not a bill and does not change your plan, quotas, or limits.'
const fixture = {
  period: '2026-09', publication_id: 'pub-1', published_at: '2026-09-28T12:00:00Z',
  missing_sources: ['aws-storage'],
  your_total_implied_cost_usd: '0.300009', stale: false, stale_reason: null,
  own_use: {
    tenant_id: 'my-tenant',
    llm: { turns: 12, tokens: { input: 100, output: 50, cache_read: 25, cache_write: 5 }, payer: 'tenant_plan', usd_est: '0.1234567' },
    cad: { runs: 3, engine_seconds: '24.50' },
    marathon: { runs: 2, additive: false },
  },
  totals: { gross_cost_usd: '100.30', credits_usd: '10.00' },
  resources: [
    { resource_id: 'aps:engine', display_name: 'APS engine', unit: 'engine-second', total_usage: '245', gross_cost_usd: '100.10', credits_usd: '10', your_share: '0.123456789012', your_implied_cost_usd: '0.1000004', status: 'MEASURED', coverage: 'complete', leaf_share: { development: '0.1', ci: '0.2', fleet: '0.3', unattributed: '0.05' }, other_customers_share: '0.226543210988' },
    { resource_id: 'aws:s3', display_name: 'Storage', unit: 'GB-month', total_usage: null, gross_cost_usd: '0.20', credits_usd: '0', your_share: '0.2', your_implied_cost_usd: '0.2000004', status: 'ESTIMATED', coverage: 'partial', leaf_share: { development: '0', ci: '0', fleet: '0', unattributed: '0.3' }, other_customers_share: '0.5' },
  ],
  // Deliberately ignored: the UI projects only its public fields.
  tenants: [{ tenant_id: 'other-private-tenant', share: '0.9' }],
}

const historyFixture = {
  from: '2026-07', to: '2026-09',
  months: [
    { period: '2026-07', publication_id: 'pub-jul', status: 'published', provisional: false, your_implied_cost_usd: '1.000000' },
    { period: '2026-08', publication_id: null, status: 'unpublished', provisional: false, your_implied_cost_usd: '0.000000' },
    { period: '2026-09', publication_id: 'pub-sep', status: 'published', provisional: true, your_implied_cost_usd: '2.000000' },
  ],
  totals: { gross_cost_usd: '30.00', credits_usd: '3.00', your_implied_cost_usd: '3.000001' },
  resources: [{
    resource_id: 'aps:engine', display_name: 'APS engine', gross_cost_usd: '30.00', credits_usd: '3.00',
    your_implied_cost_usd: '3.000000', monthly_shares: [
      { period: '2026-07', your_share: '0.100000000000' },
      { period: '2026-09', your_share: '0.200000000000' },
    ],
  }],
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  localStorage.removeItem('leaf.jwt')
})

function respond(body = fixture) {
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), { status: 200 }))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}
async function openPanel() {
  render(<CostTransparencyPanel />)
  fireEvent.click(await screen.findByRole('button', { name: title }))
  await waitFor(() => expect(screen.queryByText('Loading costs…')).not.toBeInTheDocument())
  return screen.getByRole('region', { name: title })
}

async function openPanelInAppRoot() {
  const { container } = render(<div className="app"><header className="top"><div className="who">
    <CostTransparencyPanel />
  </div></header></div>)
  const trigger = screen.getByRole('button', { name: title })
  fireEvent.click(trigger)
  await waitFor(() => expect(screen.queryByText('Loading costs…')).not.toBeInTheDocument())
  return { app: container.querySelector('.app'), header: container.querySelector('header'),
    trigger, panel: screen.getByRole('region', { name: title }) }
}

describe('cost transparency', () => {
  it.each(['ready', 'failed-load'])('the open panel is a direct child of the app root in the %s state', async (state) => {
    const fetchMock = respond()
    if (state === 'failed-load') fetchMock.mockRejectedValueOnce(new TypeError('offline'))
    const { app, header, trigger, panel } = await openPanelInAppRoot()
    expect(panel.parentElement).toBe(app)
    expect(header).not.toContainElement(panel)
    expect(header).toContainElement(trigger)
    expect(trigger).toHaveAttribute('aria-expanded', 'true')
    expect(panel.style.fontSize).toBe('var(--leaf-size-caption)')
    expect(screen.getByRole('button', { name: 'Close cost panel' })).toHaveFocus()
    if (state === 'failed-load') expect(screen.getByRole('button', { name: 'Retry costs' })).toBeInTheDocument()
  })

  it('a panel in the app root closes from Close and returns focus to the trigger', async () => {
    respond()
    const { trigger } = await openPanelInAppRoot()
    fireEvent.click(screen.getByRole('button', { name: 'Close cost panel' }))
    expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
  })

  it('Escape closes a panel in the app root from inside and returns focus to the trigger', async () => {
    respond()
    const { trigger } = await openPanelInAppRoot()
    const close = screen.getByRole('button', { name: 'Close cost panel' })
    expect(close).toHaveFocus()
    fireEvent.keyDown(close, { key: 'Escape' })
    expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
  })

  it('with no app root the panel renders in place', async () => {
    respond()
    const panel = await openPanel()
    expect(panel.parentElement).toHaveClass('cost-transparency')
  })

  it.each(['success', 'failure-with-retry', 'unpublished', 'unreadable'])('has no button name matching run in the %s state', async (state) => {
    const fetchMock = respond(state === 'unpublished' || state === 'unreadable'
      ? { ...fixture, publication_id: null, resources: [], degraded_mode: state === 'unreadable' }
      : fixture)
    if (state === 'failure-with-retry') fetchMock.mockRejectedValueOnce(new TypeError('offline'))
    await openPanel()
    expect(screen.getByRole('button', { name: title })).toBeInTheDocument()
    if (state === 'failure-with-retry') expect(screen.getByRole('button', { name: 'Retry costs' })).toBeInTheDocument()
    expect(screen.queryAllByRole('button', { name: /run/i })).toHaveLength(0)
  })

  it('shows only the caller’s use and aggregate shares with non-billing copy', async () => {
    respond()
    const panel = await openPanel()
    expect(within(panel).getByText(copy)).toBeInTheDocument()
    expect(screen.getByText('Covered by your Claude plan')).toBeInTheDocument()
    expect(screen.getByText('LLM API-equivalent value')).toBeInTheDocument()
    expect(screen.getByText(/Input: 100 · Output: 50/)).toBeInTheDocument()
    expect(screen.getByText('24.50 seconds · 3 runs')).toBeInTheDocument()
    expect(screen.getByText('not added to totals')).toBeInTheDocument()
    expect(screen.getByText('Unavailable. Direct storage use is not published.')).toBeInTheDocument()
    const table = screen.getByRole('table')
    expect(within(table).getByText('12.35%')).toBeInTheDocument()
    expect(within(table).getByText('Development: 10.00%')).toBeInTheDocument()
    expect(within(table).getByText('CI: 20.00%')).toBeInTheDocument()
    expect(within(table).getByText('Fleet: 30.00%')).toBeInTheDocument()
    expect(within(table).getByText('Unattributed: 5.00%')).toBeInTheDocument()
    expect(within(table).getByText('22.65%')).toBeInTheDocument()
    expect(within(table).getByText('Measured · Complete coverage')).toBeInTheDocument()
    expect(within(table).getByText('Estimated · Some use may be missing')).toBeInTheDocument()
    expect(within(table).getAllByText('covered by credits')).toHaveLength(2)
    const totals = within(table).getByRole('rowheader', { name: 'Totals' }).closest('tr')
    expect(within(totals).getByText('$100.30')).toBeInTheDocument()
    expect(within(totals).getByText('$10.00')).toBeInTheDocument()
    // The API total is authoritative, even when it differs from the row sum.
    expect(within(totals).getByText('$0.30')).toBeInTheDocument()
    expect(within(table).getByText('Estimated share, not metered')).toBeInTheDocument()
    expect(screen.queryByText(/Cost publication is stale/)).not.toBeInTheDocument()
    const published = new Date(fixture.published_at).toLocaleString(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
    expect(screen.getByText(`Missing sources: 1 unavailable. Published: ${published}.`)).toBeInTheDocument()
    expect(panel.textContent).not.toContain(fixture.published_at)
    expect(panel.textContent).not.toContain('other-private-tenant')
    expect(panel.textContent).not.toContain('my-tenant')
    expect(panel.textContent).not.toMatch(/[\u2013\u2014]/)
    expect(screen.getByRole('region', { name: 'Resource costs' })).toHaveAttribute('tabindex', '0')
  })

  it.each([
    ['321714', 'build-minutes', 'complete', 'share', 'build minutes', 'Complete coverage', 'of the total share'],
    ['5003.04', 'instance-hours', 'partial', 'usd-by-environment', 'server hours', 'Some use may be missing', 'US dollars split by environment'],
    ['0', 'gb-month', 'unknown', 'share', 'gigabyte months', 'Coverage unknown', 'of the total share'],
  ])('shows physical use %s %s separately from the allocation basis', async (amount, unit, coverage, allocationUnit, unitText, coverageText, allocationText) => {
    respond({ ...fixture, resources: [{ ...fixture.resources[0], total_usage: '1', unit: allocationUnit,
      physical_usage: { quantity: amount, unit, coverage } }] })
    const panel = await openPanel()
    const row = screen.getByRole('rowheader', { name: /APS engine/ }).closest('tr')
    const cell = within(row).getAllByRole('cell')[0]
    expect(within(cell).getByText(`${amount} ${unitText}`)).toBeInTheDocument()
    expect(within(cell).getByText(`Physical use coverage: ${coverageText}`)).toBeInTheDocument()
    expect(within(cell).getByText(`Allocation basis: 1 ${allocationText}`)).toBeInTheDocument()
    expect(cell.textContent).not.toContain(unit)
    expect(cell.textContent).not.toContain(`1 ${allocationUnit}`)
    expect(screen.queryAllByRole('button', { name: /run/i })).toHaveLength(0)
    expect(panel.textContent).not.toMatch(/[\u2013\u2014]/)
  })

  it.each([null, undefined])('preserves allocation-only cells when physical usage is %s', async (physical_usage) => {
    respond({ ...fixture, resources: fixture.resources.map((row) => ({ ...row, physical_usage })) })
    await openPanel()
    const engine = screen.getByRole('rowheader', { name: /APS engine/ }).closest('tr')
    const storage = screen.getByRole('rowheader', { name: /Storage/ }).closest('tr')
    expect(within(engine).getAllByRole('cell')[0]).toHaveTextContent(/^245 seconds of design processing$/)
    expect(within(storage).getAllByRole('cell')[0]).toHaveTextContent(/^Unavailable gigabyte months$/)
    expect(screen.queryByText(/Physical use coverage:|Allocation basis:/)).not.toBeInTheDocument()
  })

  it('uses readable fallbacks for unknown publication labels and an invalid publication date', async () => {
    respond({ ...fixture, published_at: 'invalid-publication-date', resources: [{
      ...fixture.resources[0], status: 'INTERNAL_STATUS', coverage: 'INTERNAL_COVERAGE', unit: 'internal-allocation-unit',
      physical_usage: { quantity: '12', unit: 'internal-physical-unit', coverage: 'INTERNAL_PHYSICAL_COVERAGE' },
    }] })
    const panel = await openPanel()
    expect(screen.getByText('Status unknown · Coverage unknown')).toBeInTheDocument()
    expect(screen.getByText('12 Units unavailable')).toBeInTheDocument()
    expect(screen.getByText('Physical use coverage: Coverage unknown')).toBeInTheDocument()
    expect(screen.getByText('Allocation basis: 245 Units unavailable')).toBeInTheDocument()
    expect(screen.getByText('Missing sources: 1 unavailable. Published: Unavailable.')).toBeInTheDocument()
    expect(panel.textContent).not.toMatch(/INTERNAL_|internal-|invalid-publication-date|Invalid Date/)
  })

  it('uses readable fallbacks for missing labels in an allocation-only publication', async () => {
    respond({ ...fixture, published_at: null, resources: [{ ...fixture.resources[0], status: null, coverage: null, unit: null }] })
    const panel = await openPanel()
    expect(screen.getByText('Status unknown · Coverage unknown')).toBeInTheDocument()
    expect(screen.getByText('245 Units unavailable')).toBeInTheDocument()
    expect(screen.getByText('Missing sources: 1 unavailable. Published: Unavailable.')).toBeInTheDocument()
    expect(panel.textContent).not.toContain('Invalid Date')
  })

  it('shows each payer bucket without adding tenant-funded value to Leaf totals', async () => {
    respond({ ...fixture, own_use: { ...fixture.own_use, llm: { ...fixture.own_use.llm,
      payer: 'mixed', usd_est: '1020.1534567', by_payer: {
        tenant_plan: { turns: 4, usd_est: '1000.1234567' },
        tenant_api_key: { turns: 3, usd_est: '20.00' },
        leaf: { turns: 2, usd_est: '0.03' },
        unknown: { turns: 1, usd_est: null },
        mixed: { turns: 2, usd_est: '0' },
      },
    } } })
    const panel = await openPanel()
    const breakdown = screen.getByText('LLM API-equivalent value').nextElementSibling
    for (const line of [
      'Your Claude plan: 4 turns · $1000.123 API-equivalent value',
      'Your own API key: 3 turns · $20.00 API-equivalent value',
      'Leaf Automation: 2 turns · $0.03 API-equivalent value',
      'Payer unknown: 1 turn · Unavailable API-equivalent value',
      'Mixed payers: 2 turns · $0.00 API-equivalent value',
    ]) expect(within(breakdown).getByText(line)).toBeInTheDocument()
    expect(breakdown.querySelectorAll('div')).toHaveLength(5)
    const totals = screen.getByRole('rowheader', { name: 'Totals' }).closest('tr')
    expect(within(totals).getAllByRole('cell').map((cell) => cell.textContent)).toEqual([
      'Not applicable', '$100.30', '$10.00', 'Not applicable', '$0.30', 'Not applicable', 'Not applicable',
    ])
    expect(screen.queryAllByRole('button', { name: /run/i })).toHaveLength(0)
    expect(panel.textContent).not.toMatch(/[\u2013\u2014]/)
  })

  it('shows stale publication details and the environment estimate basis', async () => {
    respond({ ...fixture, stale: true, stale_reason: 'This publication is more than 36 hours old.',
      resources: fixture.resources.map((row) => ({ ...row, unit: 'usd-by-environment' })) })
    const panel = await openPanel()
    expect(screen.getByText('Cost publication is stale. Recent use may be missing.')).toBeInTheDocument()
    expect(screen.getAllByText('Split by environment tag and activity')).toHaveLength(1)
    expect(screen.queryAllByRole('button', { name: /run/i })).toHaveLength(0)
    expect(panel.textContent).not.toMatch(/[\u2013\u2014]/)
  })

  it.each([['0.001000', '$0.001'], ['0.000001', '<$0.001'], ['0.000999', '<$0.001'], ['0.000000', '$0.00'], ['3.000001', '$3.00']])('displays the API total %s precisely', async (amount, displayed) => {
    respond({ ...fixture, your_total_implied_cost_usd: amount })
    await openPanel()
    const totals = screen.getByRole('rowheader', { name: 'Totals' }).closest('tr')
    expect(within(totals).getByText(displayed)).toBeInTheDocument()
  })

  it.each([['0.000001', '<0.01%'], ['0.000049999', '<0.01%'], ['0.00005', '0.01%']])('displays the nonzero share %s without hiding it', async (value, displayed) => {
    respond({ ...fixture, resources: [{ ...fixture.resources[0], your_share: value }] })
    await openPanel()
    const row = screen.getByRole('rowheader', { name: /APS engine/ }).closest('tr')
    expect(within(row).getAllByRole('cell')[3]).toHaveTextContent(displayed)
  })

  it('displays true zero costs and shares as zero', async () => {
    respond({ ...fixture, resources: [{ ...fixture.resources[0], your_implied_cost_usd: '0.000000', your_share: '0.000000' }] })
    await openPanel()
    const row = screen.getByRole('rowheader', { name: /APS engine/ }).closest('tr')
    const cells = within(row).getAllByRole('cell')
    expect(cells[3]).toHaveTextContent(/^0\.00%$/)
    expect(cells[4]).toHaveTextContent(/^\$0\.00$/)
  })

  it('does not infer a missing API total from resource rows', async () => {
    respond({ ...fixture, your_total_implied_cost_usd: undefined })
    await openPanel()
    const totals = screen.getByRole('rowheader', { name: 'Totals' }).closest('tr')
    expect(within(totals).getByText('Unavailable')).toBeInTheDocument()
  })

  it('preserves large decimal amounts without floating-point loss', async () => {
    respond({ ...fixture, totals: { gross_cost_usd: '9007199254740993.1234567', credits_usd: '0' } })
    await openPanel()
    expect(screen.getByText('$9007199254740993.123')).toBeInTheDocument()
  })

  it('shows the empty publication and requests a previous month', async () => {
    const fetchMock = respond({ ...fixture, publication_id: null, resources: [] })
    await openPanel()
    expect(screen.getByText('The publication for this month has not been made yet.')).toBeInTheDocument()
    expect(screen.queryByText(/first|unreadable/i)).not.toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Month')).toHaveValue(new Date().toISOString().slice(0, 7))
    fireEvent.change(screen.getByLabelText('Month'), { target: { value: '2025-01' } })
    fireEvent.blur(screen.getByLabelText('Month'))
    await waitFor(() => expect(fetchMock).toHaveBeenLastCalledWith(
      `${config.apiBase}/api/cost?period=2025-01`, expect.any(Object),
    ))
    await screen.findByText('The publication for this month has not been made yet.')
    fireEvent.keyDown(screen.getByLabelText('Month'), { key: 'Escape' })
    expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: title })).toHaveFocus()
  })

  it.each(['Month', 'From month', 'To month'])('discards a valid %s draft on Escape without requesting costs', async (label) => {
    const fetchMock = vi.fn(async (url) => new Response(JSON.stringify(
      String(url).includes('/api/cost/history?') ? historyFixture : fixture,
    ), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await openPanel()
    if (label !== 'Month') {
      fireEvent.click(screen.getByRole('button', { name: 'History' }))
    }
    const month = await screen.findByLabelText(label)
    const committed = month.value
    const previous = new Date(`${committed}-01T00:00:00Z`)
    previous.setUTCMonth(previous.getUTCMonth() - 1)
    const draft = previous.toISOString().slice(0, 7)
    const requestCount = fetchMock.mock.calls.length
    // Also exercise browsers where month inputs fall back to editable text.
    month.setAttribute('type', 'text')
    act(() => month.focus())
    fireEvent.change(month, { target: { value: draft } })
    expect(month).toHaveValue(draft)
    await act(async () => { fireEvent.keyDown(month, { key: 'Escape' }) })
    expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
    const trigger = screen.getByRole('button', { name: title })
    expect(trigger).toHaveFocus()
    expect(fetchMock).toHaveBeenCalledTimes(requestCount)
    fireEvent.click(trigger)
    expect(await screen.findByLabelText(label)).toHaveValue(committed)
    expect(fetchMock).toHaveBeenCalledTimes(requestCount)
  })

  it('KEYS-B12 the open cost panel owns Escape from its own trigger and from the page, above a lower owner', async () => {
    respond()
    const below = vi.fn()
    const later = vi.fn()
    let unregisterLater = () => {}
    // VersionHistory registers a global history-layer owner; the open panel is
    // a menu-layer overlay above it wherever focus sits.
    const unregister = registerEscapeOwner('version-history', below, { layer: 'history' })
    try {
      await openPanel()
      const trigger = screen.getByRole('button', { name: title })
      trigger.focus()
      fireEvent.keyDown(trigger, { key: 'Escape' })
      expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
      expect(below).not.toHaveBeenCalled()
      expect(trigger).toHaveFocus()
      // Closed: the next press belongs to the owner below.
      fireEvent.keyDown(trigger, { key: 'Escape' })
      expect(below).toHaveBeenCalledTimes(1)
      below.mockClear()
      // Reopened, with the key coming from the page rather than the panel. A
      // history-layer owner that opens AFTER the panel is newer on the stack, so
      // the panel wins by its layer, never by being the most recent owner.
      fireEvent.click(trigger)
      await screen.findByRole('region', { name: title })
      unregisterLater = registerEscapeOwner('version-history-later', later, { layer: 'history' })
      fireEvent.keyDown(document.body, { key: 'Escape' })
      expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
      expect(below).not.toHaveBeenCalled()
      expect(later).not.toHaveBeenCalled()
    } finally {
      unregisterLater()
      unregister()
    }
  })

  it('KEYS-B15 Escape from a control outside the open panel closes it and leaves that control alone', async () => {
    respond()
    const applied = vi.fn()
    // The ribbon's Color select buffers a keyboard walk and applies it on Enter or on blur (RibbonWidget).
    render(<RibbonWidget widget={{ id: 'color', label: 'Color', value: 'ByLayer',
      options: ['ByLayer', 'Red', 'Blue'], onChange: applied }} />)
    await openPanel()
    const select = document.querySelector('[data-widget="color"] select')
    act(() => select.focus())
    fireEvent.keyDown(select, { key: 'ArrowDown' })
    fireEvent.change(select, { target: { value: 'Red' } })
    expect(select).toHaveValue('Red')
    // First press: the panel is the menu-layer owner and closes. Focus stays in the select, so its walk is
    // neither committed by a blur nor discarded.
    fireEvent.keyDown(select, { key: 'Escape' })
    expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
    expect(select).toHaveFocus()
    expect(select).toHaveValue('Red')
    expect(applied).not.toHaveBeenCalled()
    // Second press: the select's own owner abandons the walk.
    fireEvent.keyDown(select, { key: 'Escape' })
    expect(select).toHaveValue('ByLayer')
    expect(applied).not.toHaveBeenCalled()
  })

  it('KEYS-B16 the open panel is a menu-layer owner, and a close from nowhere returns focus to its trigger', async () => {
    respond()
    const sheet = vi.fn()
    await openPanel()
    const trigger = screen.getByRole('button', { name: title })
    // A sheet opened after the panel is newer on the stack and one layer lower: it waits its turn.
    const unregister = registerEscapeOwner('later-sheet', sheet, { layer: 'sheet' })
    try {
      act(() => document.activeElement.blur())
      expect(document.activeElement).toBe(document.body)
      fireEvent.keyDown(document.body, { key: 'Escape' })
      expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
      expect(sheet).not.toHaveBeenCalled()
      expect(trigger).toHaveFocus()
      fireEvent.keyDown(document.body, { key: 'Escape' })
      expect(sheet).toHaveBeenCalledTimes(1)
    } finally {
      unregister()
    }
  })

  it('KEYS-B17 Escape with focus on a panel control other than Close returns focus to the trigger', async () => {
    respond()
    await openPanel()
    const trigger = screen.getByRole('button', { name: title })
    const month = screen.getByLabelText('Month')
    // Opening focuses Close; this press comes from a different control inside the panel.
    act(() => month.focus())
    expect(month).toHaveFocus()
    fireEvent.keyDown(month, { key: 'Escape' })
    expect(screen.queryByRole('region', { name: title })).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('shows three-month history with month states, cumulative rows and totals', async () => {
    const fetchMock = vi.fn(async (url) => new Response(JSON.stringify(
      String(url).includes('/api/cost/history?') ? historyFixture : fixture,
    ), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    const panel = await openPanel()
    fireEvent.click(within(panel).getByRole('button', { name: 'History' }))
    const historyRegion = await screen.findByRole('region', { name: 'Cumulative resource costs' })
    const expectedTo = new Date().toISOString().slice(0, 7)
    const expectedFromDate = new Date(`${expectedTo}-01T00:00:00Z`)
    expectedFromDate.setUTCMonth(expectedFromDate.getUTCMonth() - 2)
    const expectedFrom = expectedFromDate.toISOString().slice(0, 7)
    expect(screen.getByLabelText('From month')).toHaveValue(expectedFrom)
    expect(screen.getByLabelText('To month')).toHaveValue(expectedTo)
    expect(screen.getByText('2026-08: Not yet published. Your implied amount: $0.00')).toBeInTheDocument()
    expect(screen.getByText(/2026-09: Published.*provisional/)).toBeInTheDocument()
    expect(within(historyRegion).getByText('2026-07: 10.00%')).toBeInTheDocument()
    expect(within(historyRegion).getByText('2026-09: 20.00%')).toBeInTheDocument()
    const totals = within(historyRegion).getByRole('rowheader', { name: 'Cumulative totals' }).closest('tr')
    expect(within(totals).getByText('$30.00')).toBeInTheDocument()
    expect(within(totals).getAllByRole('cell')[1]).toHaveTextContent(/^\$3\.00$/)
    expect(within(totals).getAllByRole('cell')[2]).toHaveTextContent(/^\$3\.00$/)
    expect(fetchMock.mock.calls.some(([url]) => String(url) === `${config.apiBase}/api/cost/history?from=${expectedFrom}&to=${expectedTo}`)).toBe(true)
    expect(screen.queryAllByRole('button', { name: /run/i })).toHaveLength(0)
  })

  it.each(['null', 'offline', '503'])('keeps the entry and retries after %s', async (failure) => {
    const fetchMock = respond()
    if (failure === 'offline') fetchMock.mockRejectedValueOnce(new TypeError('offline'))
    else fetchMock.mockResolvedValueOnce(new Response(failure === 'null' ? 'null' : '{}', { status: failure === '503' ? 503 : 200 }))
    await openPanel()
    expect(screen.getByRole('button', { name: title })).toBeInTheDocument()
    expect(screen.getByText('Costs are unavailable for this month.')).toBeInTheDocument()
    expect(screen.queryByText(/has not been made yet/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry costs' }))
    await screen.findByRole('table')
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(fetchMock.mock.calls[1][0]).toBe(fetchMock.mock.calls[0][0])
    expect(screen.queryByRole('button', { name: 'Retry costs' })).not.toBeInTheDocument()
  })

  it('distinguishes an unreadable publication from an unpublished month', async () => {
    respond({ ...fixture, publication_id: null, degraded_mode: true, resources: [] })
    const panel = await openPanel()
    expect(screen.getByText('Cost data for this month is unreadable. Publication details are unavailable.')).toBeInTheDocument()
    expect(screen.queryByText(/has not been made yet/)).not.toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    expect(panel.textContent).not.toMatch(/[\u2013\u2014]/)
  })

  it.each(['tenant_api_key', 'unknown', 'mixed', null])('labels payer %s without claiming plan coverage', async (payer) => {
    respond({ ...fixture, own_use: { ...fixture.own_use, llm: { ...fixture.own_use.llm, payer } } })
    await openPanel()
    expect(screen.queryByText('Covered by your Claude plan')).not.toBeInTheDocument()
    expect(screen.getByText(payer === 'tenant_api_key' ? 'Paid through your own API key' : 'Payer may vary or is unknown')).toBeInTheDocument()
  })

  it.each(['partial', 'unknown', 'complete'])('shows incomplete own-use coverage: %s', async (coverage) => {
    const own_use = Object.fromEntries(['llm', 'cad', 'marathon'].map((key) => [key, { ...fixture.own_use[key], coverage }]))
    respond({ ...fixture, own_use })
    await openPanel()
    for (const label of ['LLM', 'CAD', 'Marathon']) {
      if (coverage === 'complete') expect(screen.queryByText(new RegExp(`${label} use coverage:`))).not.toBeInTheDocument()
      else expect(screen.getByText(new RegExp(`${label} use coverage: ${coverage}`))).toBeInTheDocument()
    }
  })

  it('shows unknown coverage when own use is unavailable', async () => {
    respond({ ...fixture, own_use: null, degraded_mode: true })
    await openPanel()
    expect(screen.getAllByText(/use coverage: unknown/)).toHaveLength(3)
    expect(screen.getByRole('table')).toBeInTheDocument()
  })

  it('clears signed-in history when reads pause', async () => {
    const history = { ...historyFixture, months: [historyFixture.months[0]] }
    const fetchMock = vi.fn(async (url) => new Response(JSON.stringify(
      String(url).includes('/api/cost/history?') ? history : fixture,
    ), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    const { rerender } = render(<CostTransparencyPanel />)
    fireEvent.click(screen.getByRole('button', { name: title }))
    fireEvent.click(screen.getByRole('button', { name: 'History' }))
    const monthLabel = '2026-07: Published. Your implied amount: $1.00'
    expect(await screen.findByText(monthLabel)).toBeInTheDocument()

    rerender(<CostTransparencyPanel readsPaused />)

    expect(screen.queryByText(monthLabel)).not.toBeInTheDocument()
  })

  it('keeps the guest button and sign-in explanation without monthly or history reads', async () => {
    const fetchMock = respond()
    await act(async () => { render(<CostTransparencyPanel readsPaused />) })
    expect(screen.getByRole('button', { name: title })).toBeInTheDocument()
    expect(fetchMock).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: title }))
    expect(screen.getByText('Sign in to view your costs and cost history.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'History' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Retry/ })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Month')).not.toBeInTheDocument()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('hides mock mode without making a request', async () => {
    const fetchMock = respond()
    await act(async () => { render(<CostTransparencyPanel mock />) })
    expect(fetchMock).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: title })).not.toBeInTheDocument()
  })

  it('forwards the period and the same tenant and auth headers as usage', async () => {
    const fakeJwt = 'test-token'
    localStorage.setItem('leaf.jwt', fakeJwt)
    const fetchMock = respond()
    await expect(getCost('2026-08')).resolves.toEqual(fixture)
    await getUsage()
    const [costUrl, costInit] = fetchMock.mock.calls[0]
    const [, usageInit] = fetchMock.mock.calls[1]
    expect(costUrl).toBe(`${config.apiBase}/api/cost?period=2026-08`)
    expect(costInit.headers).toEqual(usageInit.headers)
    expect(Object.values(costInit.headers).join(' ')).toContain(fakeJwt)
  })

  it.each([404, 503])('returns null for HTTP %s', async (status) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status })))
    await expect(getCost('2026-08')).resolves.toBeNull()
  })

  it('returns null when unreachable', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline') }))
    await expect(getCost('2026-08')).resolves.toBeNull()
  })
})
