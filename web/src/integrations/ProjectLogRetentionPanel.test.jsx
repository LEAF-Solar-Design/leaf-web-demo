import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { ProjectLogRetentionPanel } from './ProjectLogRetentionPanel.jsx'
import { RETENTION_SETTINGS_LIMITS } from './projectLogRetentionClient.js'

const _UA_NONE = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'HEAD', 'TITLE', 'META', 'LINK', 'NOSCRIPT', 'PARAM', 'SOURCE', 'TRACK', 'DATALIST'])
const _EMPTY_PSEUDO = { content: '', display: '', visibility: 'visible', opacity: '1', getPropertyValue: () => '' }
let _restoreDomFastPaths
beforeAll(() => {
  const origGCS = window.getComputedStyle.bind(window)
  window.getComputedStyle = (el, pseudo) => {
    if (!el || el.nodeType !== 1 || document.styleSheets.length > 0) return origGCS(el, pseudo)
    if (pseudo) return _EMPTY_PSEUDO
    const style = el.style
    const display = style.display || (el.hasAttribute('hidden') || _UA_NONE.has(el.tagName)
      || (el.tagName === 'INPUT' && el.type === 'hidden')
      || (el.tagName === 'DIALOG' && !el.hasAttribute('open')) ? 'none' : 'block')
    let visibility = style.visibility
    if (!visibility) {
      let parent = el.parentElement
      while (parent && !(visibility = parent.style.visibility)) parent = parent.parentElement
      if (!visibility) visibility = 'visible'
    }
    const opacity = style.opacity || '1'
    return {
      display, visibility, opacity,
      getPropertyValue(prop) {
        if (prop === 'display') return display
        if (prop === 'visibility') return visibility
        if (prop === 'opacity') return opacity
        return style.getPropertyValue(prop)
      },
    }
  }
  let forMap = null
  const labelObserver = new window.MutationObserver(() => { forMap = null })
  labelObserver.observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ['for'] })
  const getForMap = () => {
    if (forMap && labelObserver.takeRecords().length === 0) return forMap
    forMap = new Map()
    const stack = [document.body]
    while (stack.length) {
      const node = stack.pop()
      if (!node) continue
      if (node.tagName === 'LABEL') {
        const htmlFor = node.getAttribute('for')
        if (htmlFor) {
          const arr = forMap.get(htmlFor)
          if (arr) arr.push(node)
          else forMap.set(htmlFor, [node])
        }
      }
      const ch = node.children
      for (let i = ch.length - 1; i >= 0; i -= 1) stack.push(ch[i])
    }
    return forMap
  }
  const origLabelDescs = []
  for (const Ctor of [window.HTMLInputElement, window.HTMLSelectElement, window.HTMLTextAreaElement,
    window.HTMLButtonElement, window.HTMLOutputElement, window.HTMLMeterElement, window.HTMLProgressElement]) {
    if (!Ctor) continue
    const desc = Object.getOwnPropertyDescriptor(Ctor.prototype, 'labels')
    if (!desc?.get) continue
    origLabelDescs.push([Ctor.prototype, desc])
    const origGet = desc.get
    Object.defineProperty(Ctor.prototype, 'labels', {
      configurable: true,
      get() {
        if (!this.isConnected) return []
        if (this.tagName === 'INPUT' && this.type === 'hidden') return []
        if (this.getRootNode() !== document) return origGet.call(this)
        const enclosing = this.closest('label')
        const id = this.id
        const byFor = id ? getForMap().get(id) : undefined
        if (!byFor) return enclosing && enclosing.getAttribute('for') === null && enclosing.control === this ? [enclosing] : []
        if (!enclosing || enclosing.getAttribute('for') !== null || enclosing.control !== this) return byFor
        return byFor.includes(enclosing) ? byFor : [...byFor, enclosing]
      },
    })
  }
  _restoreDomFastPaths = () => {
    labelObserver.disconnect()
    window.getComputedStyle = origGCS
    for (const [proto, desc] of origLabelDescs) Object.defineProperty(proto, 'labels', desc)
  }
})
afterAll(() => { _restoreDomFastPaths?.() })

const projectId = '11111111-1111-4111-8111-111111111111'
const execution = `retention-execution:${'a'.repeat(64)}`, table = `retention-table:${'b'.repeat(64)}`
const deletionReview = `retention-review:${'c'.repeat(64)}`, restoreReview = `retention-review:${'d'.repeat(64)}`
const definition = { resourceId: 'retention-definition:logs:v1', revision: 1, definition: {
  kind: 'project_log_retention_definition_v1', external_activation: false, default_mode: 'dry_run', title: 'Synthetic log retention', settings: { batchSize: 100, maxBatchesPerClass: 2 } } }
const dataset = { reference: { id: 'original-logs', version: 1, digest: 'e'.repeat(64) }, revision: 7, title: '<img src=x>',
  material_context: { material_id: 'original-material' }, fields: [{ id: 'record_id', label: 'Record ID' }, { id: 'origin', label: 'Origin' }, { id: 'severity', label: 'Severity' }, { id: 'recorded_at', label: 'Recorded at' }] }
const audit = { resourceId: execution, revision: 1, intent: { schedule: { resourceId: 'retention-schedule:daily:v1', revision: 1 }, definition: { resourceId: definition.resourceId, revision: 1 }, prepared: { resourceId: table, revision: 1 } },
  admittedAt: '2031-01-01T09:45:00.000Z', parentDeadlineAt: '2031-01-01T09:49:00.000Z', expired: false,
  checkpoint: { phase: 'admitted', batches: 0 }, counters: { input: 152, active: 152, archived: 0, deletedBuild: 0, deletedOther: 0, restored: 0, batchesBuild: 0, batchesOther: 0 }, archiveDigest: 'f'.repeat(64) }
const plan = { mode: 'dry_run', expired: false, active_count: 152, retained_count: 2, retentionClock: '2031-01-01T00:00:00.000Z', settings: { batchSize: 100, maxBatchesPerClass: 2 },
  build: { eligible_count: 150, retentionCutoff: '2030-12-18T00:00:00.000Z', archive_count: 151 }, other: { eligible_count: 0, retentionCutoff: '2030-10-03T00:00:00.000Z', archive_count: 0 } }
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no }); return { promise, resolve, reject } }
function setup() {
  const controller = new AbortController()
  const client = {
    retentionRegisterDefinition: vi.fn().mockResolvedValue(definition), retentionGetDefinition: vi.fn().mockResolvedValue(definition),
    retentionExportDefinition: vi.fn().mockResolvedValue({ schema_version: 1, kind: 'project_resource', definition: { id: 'logs', version: 1, payload: definition.definition } }),
    listDatasets: vi.fn().mockResolvedValue({ records: [dataset], nextCursor: null }), retentionPrepare: vi.fn().mockResolvedValue({ tableId: table, revision: 1 }),
    retentionRegisterSchedule: vi.fn().mockResolvedValue({ resourceId: 'retention-schedule:daily:v1', revision: 1 }),
    retentionAdmit: vi.fn().mockResolvedValue(audit), retentionAudit: vi.fn().mockResolvedValue(audit),
    retentionRows: vi.fn().mockImplementation(async (_project, id, options) => ({ resourceId: id, revision: 1, view: options.view, total: 0, items: [], nextCursor: null })),
    retentionPlan: vi.fn().mockResolvedValue(plan), retentionReview: vi.fn().mockImplementation(async (_project, _id, input) => ({ reviewId: input.mode === 'restore' ? restoreReview : deletionReview, mode: input.mode, archive_count: 151, archive_digest: 'f'.repeat(64) })),
    retentionApply: vi.fn().mockResolvedValue({ changed_count: 0, stop_reason: 'complete' }),
    retentionAdmitRestore: vi.fn().mockResolvedValue({ authorityId: `retention-execution:${'e'.repeat(64)}`, targetId: execution }),
    retentionRestore: vi.fn().mockResolvedValue({ changed_count: 150, revision: 4 }),
    retentionRecover: vi.fn().mockResolvedValue({ changed_count: 0, revision: 4, stop_reason: 'paused' }),
  }
  const props = { client, projectId, signal: controller.signal, guard: vi.fn().mockResolvedValue(), onForbidden: vi.fn() }
  return { props, client, controller }
}
const click = name => fireEvent.click(screen.getByRole('button', { name }))
const change = (label, value) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const idle = async () => waitFor(() => expect(screen.getByRole('button', { name: 'Save definition' })).toBeEnabled())
async function saveDefinition() { change('Definition slug', 'logs'); change('Definition title', 'Synthetic log retention'); change('Batch size', '100'); change('Maximum batches per class', '2'); click('Save definition'); await idle() }
async function openRun() { change('Execution ID', execution); click('Open run'); await screen.findByRole('region', { name: 'Actual run audit' }); await screen.findByText('No records in this view.') }
async function previewAndReview() { click('Preview retention'); await screen.findByRole('region', { name: 'Retention preview' }); click('Review deletion'); await idle() }
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('D-O5 retention settings bounds', () => {
  it('shows the shared server bounds and selects prefilled settings on focus', () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />)
    for (const [label, limits] of [['Batch size', RETENTION_SETTINGS_LIMITS.batchSize], ['Maximum batches per class', RETENTION_SETTINGS_LIMITS.maxBatchesPerClass]]) {
      const input = screen.getByLabelText(label), select = vi.spyOn(input, 'select')
      expect(input).toHaveAttribute('min', String(limits.min))
      expect(input).toHaveAttribute('max', String(limits.max))
      expect(input).toHaveAttribute('step', '1')
      expect(input).toHaveAttribute('aria-invalid', 'false')
      fireEvent.focus(input); expect(select).toHaveBeenCalledTimes(1)
    }
  })
  it.each([
    ['Batch size', '10', 'Batch size must be a whole number from 100 to 20000.'],
    ['Batch size', '20001', 'Batch size must be a whole number from 100 to 20000.'],
    ['Batch size', '100.5', 'Batch size must be a whole number from 100 to 20000.'],
    ['Batch size', '', 'Batch size must be a whole number from 100 to 20000.'],
    ['Maximum batches per class', '5000', 'Maximum batches per class must be a whole number from 1 to 2000.'],
    ['Maximum batches per class', '0', 'Maximum batches per class must be a whole number from 1 to 2000.'],
    ['Maximum batches per class', '1.5', 'Maximum batches per class must be a whole number from 1 to 2000.'],
  ])('blocks invalid %s value %s before dispatch', async (label, value, message) => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />)
    change(label, value); click('Save definition'); await idle()
    expect(screen.getByRole('alert')).toHaveTextContent(message)
    expect(screen.getByLabelText(label)).toHaveAttribute('aria-invalid', 'true')
    expect(h.client.retentionRegisterDefinition).not.toHaveBeenCalled()
  })
  it('reports batch size first when both settings are invalid', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />)
    change('Batch size', '10'); change('Maximum batches per class', '5000'); click('Save definition'); await idle()
    expect(screen.getByRole('alert')).toHaveTextContent('Batch size must be a whole number from 100 to 20000.')
    expect(h.client.retentionRegisterDefinition).not.toHaveBeenCalled()
  })
  it('shows the returned settings and title and explains server-adjusted values', async () => {
    const h = setup()
    h.client.retentionRegisterDefinition.mockResolvedValue({ ...definition, definition: { ...definition.definition,
      title: 'Stored title', settings: { batchSize: 250, maxBatchesPerClass: 3 } } })
    render(<ProjectLogRetentionPanel {...h.props} />)
    change('Definition slug', 'logs'); change('Definition title', 'Submitted title')
    change('Batch size', '300'); change('Maximum batches per class', '4'); click('Save definition'); await idle()
    expect(h.client.retentionRegisterDefinition).toHaveBeenCalledWith(projectId,
      expect.objectContaining({ settings: { batchSize: 300, maxBatchesPerClass: 4 } }), expect.any(Object))
    expect(screen.getByLabelText('Batch size')).toHaveValue(250)
    expect(screen.getByLabelText('Maximum batches per class')).toHaveValue(3)
    expect(screen.getByLabelText('Definition title')).toHaveValue('Stored title')
    expect(screen.getByRole('status')).toHaveTextContent('The server stored batch size 250 and maximum batches per class 3.')
    expect(screen.getByRole('button', { name: 'Export definition' })).toBeEnabled()
  })
  it('keeps the original notice when the server returns the submitted settings', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />)
    await saveDefinition()
    expect(screen.getByRole('status').textContent).toBe('Definition saved as an immutable version.')
  })
})

describe('O03 standalone retention controls, inert client only', () => {
  it.each([
    '2026-10-17T09:45:00.000Z',
    '1970-01-01T00:00:00.000Z',
    '1969-12-31T23:59:59.999Z',
  ])('shows the exact UTC instant returned by the dry run (%s)', async retentionClock => {
    const h = setup()
    h.client.retentionPlan.mockResolvedValue({ ...plan, retentionClock })
    render(<ProjectLogRetentionPanel {...h.props} />)
    await openRun()
    click('Preview retention')
    const preview = within(await screen.findByRole('region', { name: 'Retention preview' }))
    expect(preview.getByText(retentionClock, { selector: 'time' })).toHaveAttribute('datetime', retentionClock)
  })
  it('opens a stored table by reference without preparing or scheduling', async () => {
    const h = setup()
    h.client.retentionGetPreparedTable = vi.fn().mockResolvedValue({ tableId: table, revision: 1 })
    render(<ProjectLogRetentionPanel {...h.props} />)
    change('Prepared table reference', table)
    expect(h.client.retentionGetPreparedTable).not.toHaveBeenCalled()
    click('Open prepared table')
    expect(await screen.findByText('Prepared table revision: 1.')).toBeInTheDocument()
    expect(h.client.retentionGetPreparedTable).toHaveBeenCalledWith(projectId, table, { signal: expect.any(AbortSignal) })
    expect(h.client.retentionPrepare).not.toHaveBeenCalled()
    expect(h.client.retentionRegisterSchedule).not.toHaveBeenCalled()
    change('Prepared table reference', '')
    expect(screen.queryByText('Prepared table revision: 1.')).not.toBeInTheDocument()
  })
  it.each(['instant', 'text', 'number'])('inspects only the selected revision on click and shows %s fields', async kind => {
    const h = setup()
    h.client.getDataset = vi.fn().mockResolvedValue({ ...dataset, fields: [{ id: 'event_value', type: { kind } }] })
    render(<ProjectLogRetentionPanel {...h.props} />)
    expect(screen.getByRole('button', { name: 'Inspect schema' })).toBeDisabled()
    click('Load datasets'); await screen.findByRole('option', { name: dataset.title })
    change('Imported dataset', JSON.stringify([dataset.reference, dataset.revision]))
    expect(h.client.getDataset).not.toHaveBeenCalled()
    click('Inspect schema')
    const panel = within(await screen.findByRole('region', { name: 'Imported dataset schema' }))
    expect(h.client.getDataset).toHaveBeenCalledExactlyOnceWith(projectId, dataset.reference, { revision: dataset.revision, signal: expect.any(AbortSignal) })
    for (const value of ['original-logs, version 1, revision 7', dataset.reference.digest, 'event_value', kind]) expect(panel.getByText(value)).toBeInTheDocument()
    expect(panel.queryByText('original-material')).not.toBeInTheDocument()
    change('Imported dataset', '')
    expect(screen.queryByRole('region', { name: 'Imported dataset schema' })).not.toBeInTheDocument()
  })
  it.each(['selection', 'project'])('cancels pending inspection on %s change', async reason => {
    const h = setup(), held = deferred()
    h.client.getDataset = vi.fn().mockReturnValue(held.promise)
    const rendered = render(<ProjectLogRetentionPanel {...h.props} />)
    click('Load datasets'); await screen.findByRole('option', { name: dataset.title })
    change('Imported dataset', JSON.stringify([dataset.reference, dataset.revision])); click('Inspect schema')
    await waitFor(() => expect(h.client.getDataset).toHaveBeenCalledTimes(1))
    if (reason === 'selection') change('Imported dataset', '')
    else rendered.rerender(<ProjectLogRetentionPanel {...h.props} projectId="22222222-2222-4222-8222-222222222222" />)
    expect(h.client.getDataset.mock.calls[0][2].signal.aborted).toBe(true)
    held.resolve({ ...dataset, fields: [] }); await Promise.resolve()
    expect(screen.queryByRole('region', { name: 'Imported dataset schema' })).not.toBeInTheDocument()
  })
  it('saves editable immutable definition, reopens actual settings and exports actual payload', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await saveDefinition()
    expect(h.client.retentionRegisterDefinition).toHaveBeenCalledWith(projectId, { id: 'logs', version: 1, title: 'Synthetic log retention', settings: { batchSize: 100, maxBatchesPerClass: 2 } }, expect.objectContaining({ signal: expect.any(AbortSignal) }))
    click('Open definition'); await waitFor(() => expect(h.client.retentionGetDefinition).toHaveBeenCalled())
    click('Export definition'); expect(await screen.findByText('Exported definition')).toBeInTheDocument()
    expect(screen.getByText(/"schema_version": 1/)).toBeInTheDocument()
  })
  it.each([
    ['1792230300000', '2026-10-17T09:45:00.000Z'],
    ['2031-01-01T00:00:00.000Z', '2031-01-01T00:00:00.000Z'],
    ['-1', '1969-12-31T23:59:59.999Z'],
    ['0', '1970-01-01T00:00:00.000Z'],
  ])('prepares the imported revision with explicit field mapping and clock %s', async (input, retentionClock) => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); click('Load datasets')
    await screen.findByRole('option', { name: '<img src=x>' }); change('Imported dataset', JSON.stringify([dataset.reference, dataset.revision]))
    change('Logical table ID', 'my-original-logs'); change('Retention clock (UTC milliseconds)', input)
    change('Record ID field', 'record_id'); change('Source field', 'origin'); change('Level field', 'severity'); change('Timestamp field', 'recorded_at')
    click('Prepare records'); await idle()
    expect(h.client.retentionPrepare).toHaveBeenCalledWith(projectId, { datasetRef: dataset.reference, expectedDatasetRevision: 7, tableId: 'my-original-logs', retentionClock, fields: { id: 'record_id', source: 'origin', level: 'severity', timestamp: 'recorded_at' } }, expect.any(Object))
    expect(screen.getByText(`Prepared table: ${table}.`)).toBeInTheDocument()
    expect(document.querySelector('img')).toBeNull()
  })
  it.each(['', '1.5', '1e6', '2031-02-29T00:00:00.000Z', '253402300800000', '9007199254740992'])('rejects invalid clock "%s" locally', async input => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); click('Load datasets')
    await screen.findByRole('option', { name: '<img src=x>' }); change('Imported dataset', JSON.stringify([dataset.reference, 7]))
    change('Logical table ID', 'my-original-logs'); change('Retention clock (UTC milliseconds)', input); click('Prepare records')
    expect(await screen.findByRole('alert')).toHaveTextContent('whole epoch milliseconds or a UTC timestamp')
    expect(h.client.retentionPrepare).not.toHaveBeenCalled()
  })
  it('downloads only actual exported definition and redacted audit objects and revokes object URLs', async () => {
    const createObjectURL = vi.fn().mockReturnValue('blob:synthetic'), revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', { createObjectURL, revokeObjectURL })
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await saveDefinition()
    click('Export definition'); await screen.findByRole('button', { name: 'Download definition' }); click('Download definition'); await idle()
    await openRun(); click('Export audit'); await screen.findByRole('button', { name: 'Download audit' }); click('Download audit'); await idle()
    expect(createObjectURL).toHaveBeenCalledTimes(2); expect(anchorClick).toHaveBeenCalledTimes(2); expect(revokeObjectURL).toHaveBeenCalledTimes(2)
    const text = blob => new Promise(resolve => { const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.readAsText(blob) })
    expect(JSON.parse(await text(createObjectURL.mock.calls[0][0]))).toEqual(await h.client.retentionExportDefinition.mock.results[0].value)
    expect(JSON.parse(await text(createObjectURL.mock.calls[1][0]))).toEqual(audit)
    expect(document.querySelector('a[download]')).toBeNull()
  })
  it('does not download an already displayed export after guard revocation', async () => {
    const createObjectURL = vi.fn(), revokeObjectURL = vi.fn(); vi.stubGlobal('URL', { createObjectURL, revokeObjectURL })
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await saveDefinition()
    click('Export definition'); await screen.findByRole('button', { name: 'Download definition' })
    h.props.guard.mockRejectedValue(Object.assign(new Error('denied'), { status: 403 })); click('Download definition')
    await screen.findByRole('alert'); expect(createObjectURL).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: 'Download definition' })).not.toBeInTheDocument()
  })
  it('does not enable preparation for a dataset without imported material context', async () => {
    const h = setup(); h.client.listDatasets.mockResolvedValue({ records: [{ ...dataset, material_context: undefined }], nextCursor: null })
    render(<ProjectLogRetentionPanel {...h.props} />); click('Load datasets'); await screen.findByRole('option', { name: '<img src=x>' })
    expect(screen.getByRole('button', { name: 'Prepare records' })).toBeDisabled()
  })
  it('saves fixed internal schedule against actual resources and admits explicit canonical due date', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await saveDefinition()
    click('Load datasets'); await screen.findByRole('option', { name: '<img src=x>' }); change('Imported dataset', JSON.stringify([dataset.reference, 7]))
    change('Logical table ID', 'logs-table'); change('Retention clock (UTC milliseconds)', '2031-01-01T00:00:00.000Z'); click('Prepare records'); await idle()
    change('Schedule slug', 'daily'); click('Save internal schedule'); await idle()
    expect(h.client.retentionRegisterSchedule).toHaveBeenCalledWith(projectId, { id: 'daily', version: 1, definition: { resourceId: definition.resourceId, revision: 1 }, preparedTableId: table }, expect.any(Object))
    change('Occurrence due date', '2031-01-02'); click('Admit internal run'); await idle()
    expect(h.client.retentionAdmit).toHaveBeenCalledWith(projectId, expect.objectContaining({ dueAt: '2031-01-02T09:45:00.000Z', preparedTableId: table }), expect.any(Object))
    expect(screen.getByText(/External activation is disabled/)).toBeInTheDocument()
  })
  it('preview dispatches no review, apply or restore writes', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await openRun()
    click('Preview retention'); await screen.findByRole('region', { name: 'Retention preview' })
    expect(h.client.retentionPlan).toHaveBeenCalledWith(projectId, execution, {}, expect.any(Object))
    expect(h.client.retentionReview).not.toHaveBeenCalled(); expect(h.client.retentionApply).not.toHaveBeenCalled(); expect(h.client.retentionRestore).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Apply reviewed retention' })).toBeDisabled()
  })
  it('uses the same explicit review across bounded acknowledged batches and refreshes actual receipts', async () => {
    const h = setup(); h.client.retentionApply.mockResolvedValueOnce({ changed_count: 100, stop_reason: 'paused' }).mockResolvedValueOnce({ changed_count: 50, stop_reason: 'complete' }).mockResolvedValue({ changed_count: 0, stop_reason: 'complete' })
    render(<ProjectLogRetentionPanel {...h.props} />); await openRun(); await previewAndReview(); click('Apply reviewed retention'); await idle()
    expect(h.client.retentionApply.mock.calls.map(call => call[2])).toEqual([{ reviewId: deletionReview, class: 'build' }, { reviewId: deletionReview, class: 'build' }])
    expect(h.client.retentionReview).toHaveBeenCalledTimes(1); expect(h.client.retentionAudit.mock.calls.length).toBeGreaterThan(1)
  })
  it('stops only after current batch receipt without aborting or retrying it', async () => {
    const h = setup(), held = deferred(); h.client.retentionApply.mockReturnValueOnce(held.promise)
    render(<ProjectLogRetentionPanel {...h.props} />); await openRun(); await previewAndReview(); click('Apply reviewed retention')
    await waitFor(() => expect(h.client.retentionApply).toHaveBeenCalledTimes(1)); click('Stop after current batch')
    expect(h.client.retentionApply.mock.calls[0][3].signal.aborted).toBe(false)
    held.resolve({ changed_count: 100, stop_reason: 'paused' }); await idle()
    expect(h.client.retentionApply).toHaveBeenCalledTimes(1); expect(screen.getByText('Stopped after the last acknowledged batch.')).toBeInTheDocument()
  })
  it('continues the other class when a resumed build class already reached its batch cap', async () => {
    const h = setup()
    h.client.retentionAudit.mockResolvedValue({ ...audit, counters: { ...audit.counters, input: 272, active: 172,
      archived: 271, deletedBuild: 100, batchesBuild: 1 } })
    h.client.retentionPlan.mockResolvedValue({ ...plan, active_count: 172, retained_count: 2,
      settings: { batchSize: 100, maxBatchesPerClass: 1 }, build: { ...plan.build, eligible_count: 50 },
      other: { ...plan.other, eligible_count: 120, archive_count: 120 } })
    h.client.retentionApply.mockResolvedValueOnce({ changed_count: 0, stop_reason: 'max_batches' })
      .mockResolvedValueOnce({ changed_count: 100, revision: 7, stop_reason: 'max_batches' })
    render(<ProjectLogRetentionPanel {...h.props} />); await openRun(); await previewAndReview(); click('Apply reviewed retention'); await idle()
    expect(h.client.retentionApply.mock.calls.map(call => call[2])).toEqual([
      { reviewId: deletionReview, class: 'build' }, { reviewId: deletionReview, class: 'other' },
    ])
    expect(h.client.retentionReview).toHaveBeenCalledTimes(1)
  })
  it('clears review and never retries an uncertain dispatched apply failure', async () => {
    const h = setup(); h.client.retentionApply.mockRejectedValue(Object.assign(new Error('private'), { dispatched: true }))
    render(<ProjectLogRetentionPanel {...h.props} />); await openRun(); await previewAndReview(); click('Apply reviewed retention'); await idle()
    expect(h.client.retentionApply).toHaveBeenCalledTimes(1); expect(screen.getByRole('alert')).toHaveTextContent('Refresh run')
    expect(screen.getByRole('button', { name: 'Apply reviewed retention' })).toBeDisabled(); expect(screen.getByRole('alert')).not.toHaveTextContent('private')
  })
  it('manual restore uses one generated invocation and actual authority while preserving original run ID', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await openRun(); click('Review restore'); await idle(); click('Restore archived records'); await idle()
    expect(h.client.retentionAdmitRestore).toHaveBeenCalledWith(projectId, execution, { reviewId: restoreReview, invocationId: expect.stringMatching(/^[a-f0-9]{64}$/) }, expect.any(Object))
    expect(h.client.retentionRestore).toHaveBeenCalledWith(projectId, execution, { authorityId: `retention-execution:${'e'.repeat(64)}` }, expect.any(Object))
    expect(screen.getByLabelText('Execution ID')).toHaveValue(execution)
  })
  it('explicit recovery is metadata-only and never resumes apply', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await openRun(); click('Recover expired batch metadata'); await idle()
    expect(h.client.retentionRecover).toHaveBeenCalledWith(projectId, execution, expect.any(Object)); expect(h.client.retentionApply).not.toHaveBeenCalled()
  })
  it('pages current/archive records with cursor stack and escapes supplied row values', async () => {
    const h = setup(); h.client.retentionRows.mockImplementation(async (_p, id, options) => ({ resourceId: id, revision: 1, view: options.view, total: 2,
      items: [{ id: options.after ? 'second' : '<script>private</script>' }], nextCursor: options.after ? null : 'next-page' }))
    render(<ProjectLogRetentionPanel {...h.props} />); change('Execution ID', execution); click('Open run'); await screen.findByText('<script>private</script>')
    expect(document.querySelector('script')).toBeNull(); click('Next records'); await screen.findByText('second')
    expect(h.client.retentionRows).toHaveBeenLastCalledWith(projectId, execution, expect.objectContaining({ view: 'current', after: 'next-page', limit: 25 }))
    click('Previous records'); await screen.findByText('<script>private</script>'); click('Archive records')
    await waitFor(() => expect(h.client.retentionRows).toHaveBeenLastCalledWith(projectId, execution, expect.objectContaining({ view: 'archive', limit: 25 })))
  })
  it('failed row read clears previous rows and exposes explicit retry', async () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />); await openRun(); h.client.retentionRows.mockRejectedValue(new Error('unreadable'))
    click('Archive records'); await screen.findByRole('alert'); expect(screen.getByRole('button', { name: 'Retry rows' })).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })
  it('sets busy before first await so duplicate save clicks dispatch once', async () => {
    const h = setup(), held = deferred(); h.client.retentionRegisterDefinition.mockReturnValue(held.promise)
    render(<ProjectLogRetentionPanel {...h.props} />); change('Definition slug', 'logs'); change('Definition title', 'Logs')
    click('Save definition'); click('Save definition'); await waitFor(() => expect(h.client.retentionRegisterDefinition).toHaveBeenCalledTimes(1))
    held.resolve(definition); await idle()
  })
  it('checks guard before dispatch and refuses adopting data after guard revocation', async () => {
    const h = setup(); h.props.guard.mockRejectedValue(Object.assign(new Error('denied'), { status: 403 }))
    render(<ProjectLogRetentionPanel {...h.props} />); click('Load datasets'); await screen.findByRole('alert')
    expect(h.client.listDatasets).not.toHaveBeenCalled(); expect(h.props.onForbidden).toHaveBeenCalled()
  })
  it('revalidates after a read and never adopts returned rows when access is revoked', async () => {
    const h = setup(); h.props.guard.mockResolvedValueOnce().mockRejectedValue(Object.assign(new Error('revoked'), { status: 403 }))
    render(<ProjectLogRetentionPanel {...h.props} />); click('Load datasets'); await screen.findByRole('alert')
    expect(h.client.listDatasets).toHaveBeenCalledTimes(1); expect(h.props.onForbidden).toHaveBeenCalled()
    expect(screen.queryByRole('option', { name: '<img src=x>' })).not.toBeInTheDocument()
  })
  it('unmount aborts a pending read and prevents any late readback adoption', async () => {
    const h = setup(), held = deferred(); h.client.listDatasets.mockReturnValue(held.promise)
    const rendered = render(<ProjectLogRetentionPanel {...h.props} />); click('Load datasets')
    await waitFor(() => expect(h.client.listDatasets).toHaveBeenCalledTimes(1)); rendered.unmount()
    expect(h.client.listDatasets.mock.calls[0][1].signal.aborted).toBe(true)
    held.resolve({ records: [dataset], nextCursor: null }); await Promise.resolve()
    expect(screen.queryByRole('region', { name: 'Ops log retention' })).not.toBeInTheDocument()
  })
  it('ignores late readback after signal abort and removes private state', async () => {
    const h = setup(), held = deferred(); h.client.listDatasets.mockReturnValue(held.promise)
    render(<ProjectLogRetentionPanel {...h.props} />); click('Load datasets'); await waitFor(() => expect(h.client.listDatasets).toHaveBeenCalled())
    h.controller.abort(); held.resolve({ records: [dataset], nextCursor: null })
    await screen.findByRole('alert'); expect(screen.queryByRole('option', { name: '<img src=x>' })).not.toBeInTheDocument()
  })
  it('context replacement and unmount retire clients that ignore abort; callback rerenders do not reset state', async () => {
    const h = setup(), held = deferred(); h.client.listDatasets.mockReturnValue(held.promise)
    const rendered = render(<ProjectLogRetentionPanel {...h.props} />); change('Definition title', 'Local title'); rendered.rerender(<ProjectLogRetentionPanel {...h.props} guard={vi.fn().mockResolvedValue()} />)
    expect(screen.getByLabelText('Definition title')).toHaveValue('Local title')
    click('Load datasets'); await waitFor(() => expect(h.client.listDatasets).toHaveBeenCalled())
    rendered.rerender(<ProjectLogRetentionPanel {...h.props} projectId="22222222-2222-4222-8222-222222222222" />)
    expect(screen.getByLabelText('Definition title')).toHaveValue(''); held.resolve({ records: [dataset], nextCursor: null })
    await waitFor(() => expect(screen.queryByRole('option', { name: '<img src=x>' })).not.toBeInTheDocument()); rendered.unmount()
    expect(h.client.listDatasets.mock.calls[0][1].signal.aborted).toBe(true)
  })
})


describe('stored internal schedule and bounded run navigation', () => {
  const storedDefinition = { resourceId: 'retention-definition:logs:v3', revision: 1, definition: {
    kind: 'project_log_retention_definition_v1', external_activation: false, default_mode: 'dry_run',
    title: 'Stored retention definition', settings: { batchSize: 250, maxBatchesPerClass: 3 } } }
  const storedSchedule = { resourceId: 'retention-schedule:daily:v2', revision: 1, schedule: {
    kind: 'project_log_retention_schedule_v1', external_activation: false, daily_utc: '09:45',
    definition_id: storedDefinition.resourceId, definition_revision: 1, prepared_table_id: table } }
  const bound = resourceId => ({ resourceId, revision: 1, digest: 'e'.repeat(64) })
  const historyItem = { resourceId: execution, revision: 1, admittedAt: audit.admittedAt, parentDeadlineAt: audit.parentDeadlineAt,
    expired: false, dueAt: '2031-01-01T09:45:00.000Z', schedule: bound(storedSchedule.resourceId),
    definition: bound(storedDefinition.resourceId), prepared: bound(table), checkpoint: { phase: 'admitted', batches: 0 },
    counters: null, archiveDigest: null }
  const historyPage = (item = historyItem, nextCursor = null) => ({ items: [item], nextCursor, asOf: '2031-01-01T09:45:02.000Z' })
  function navigationSetup() {
    const h = setup()
    h.client.retentionGetSchedule = vi.fn().mockResolvedValue(storedSchedule)
    h.client.retentionGetDefinition.mockResolvedValue(storedDefinition)
    h.client.retentionHistory = vi.fn().mockResolvedValue(historyPage())
    return h
  }
  function enterSchedule() { change('Schedule slug', 'daily'); change('Schedule version', '2'); click('Open internal schedule') }
  const historyGroup = () => within(screen.getByRole('group', { name: 'Run history' }))
  function expectNoWrites(h) {
    for (const method of ['retentionRegisterDefinition', 'retentionPrepare', 'retentionRegisterSchedule', 'retentionAdmit', 'retentionReview',
      'retentionApply', 'retentionAdmitRestore', 'retentionRestore', 'retentionRecover']) expect(h.client[method]).not.toHaveBeenCalled()
  }
  it('opens actual stored schedule and definition bindings without preparing or registering anything', async () => {
    const h = navigationSetup(); render(<ProjectLogRetentionPanel {...h.props} />); enterSchedule()
    await screen.findByText(/Stored internal schedule opened/)
    expect(h.client.retentionGetSchedule).toHaveBeenCalledWith(projectId, 'daily', 2, expect.objectContaining({ signal: expect.any(AbortSignal) }))
    expect(h.client.retentionGetDefinition).toHaveBeenCalledWith(projectId, 'logs', 3, expect.objectContaining({ signal: expect.any(AbortSignal) }))
    expect(screen.getByLabelText('Definition slug')).toHaveValue('logs'); expect(screen.getByLabelText('Definition version')).toHaveValue(3)
    expect(screen.getByLabelText('Definition title')).toHaveValue('Stored retention definition')
    expect(screen.getByLabelText('Batch size')).toHaveValue(250); expect(screen.getByLabelText('Maximum batches per class')).toHaveValue(3)
    expect(screen.getByLabelText('Retention clock (UTC milliseconds)')).toHaveValue('')
    expect(screen.getByLabelText('Record ID field')).toHaveValue(''); expect(screen.getByLabelText('Imported dataset')).toHaveValue('')
    expect(screen.getByText('Prepared table: ' + table + '.')).toBeInTheDocument(); expectNoWrites(h)
    change('Occurrence due date', '2031-01-02'); click('Admit internal run'); await idle()
    expect(h.client.retentionAdmit).toHaveBeenCalledWith(projectId, { schedule: { resourceId: storedSchedule.resourceId, revision: 1 },
      definition: { resourceId: storedDefinition.resourceId, revision: 1 }, preparedTableId: table, dueAt: '2031-01-02T09:45:00.000Z' }, expect.any(Object))
  })
  it('refuses stored definition revision mismatch and leaves prior bindings unavailable', async () => {
    const h = navigationSetup(); h.client.retentionGetDefinition.mockResolvedValue({ ...storedDefinition, revision: 2 })
    render(<ProjectLogRetentionPanel {...h.props} />); enterSchedule(); await screen.findByRole('alert')
    expect(screen.getByRole('button', { name: 'Save internal schedule' })).toBeDisabled()
    expect(screen.queryByText('Prepared table: ' + table + '.')).not.toBeInTheDocument(); expectNoWrites(h)
  })
  it('rechecks authority between stored schedule and definition reads', async () => {
    const h = navigationSetup(); h.props.guard.mockResolvedValueOnce().mockRejectedValue(Object.assign(new Error('revoked'), { status: 403 }))
    render(<ProjectLogRetentionPanel {...h.props} />); enterSchedule(); await screen.findByRole('alert')
    expect(h.client.retentionGetSchedule).toHaveBeenCalledTimes(1); expect(h.client.retentionGetDefinition).not.toHaveBeenCalled()
    expect(h.props.onForbidden).toHaveBeenCalled(); expectNoWrites(h)
  })
  it('retires a schedule read when slug/version changes before its response', async () => {
    const h = navigationSetup(), held = deferred(); h.client.retentionGetSchedule.mockReturnValue(held.promise)
    render(<ProjectLogRetentionPanel {...h.props} />); enterSchedule()
    await waitFor(() => expect(h.client.retentionGetSchedule).toHaveBeenCalledTimes(1)); change('Schedule slug', 'another')
    expect(h.client.retentionGetSchedule.mock.calls[0][3].signal.aborted).toBe(true)
    held.resolve(storedSchedule); await Promise.resolve(); await Promise.resolve()
    expect(h.client.retentionGetDefinition).not.toHaveBeenCalled(); expect(screen.getByLabelText('Schedule slug')).toHaveValue('another')
    expect(screen.queryByText('Prepared table: ' + table + '.')).not.toBeInTheDocument(); expectNoWrites(h)
  })
  it('loads projected actual run history with explicit unknown counts and opens its actual audit without writes', async () => {
    const h = navigationSetup(); render(<ProjectLogRetentionPanel {...h.props} />); click('Load run history')
    await historyGroup().findByText('Counts are not yet committed.')
    expect(h.client.retentionHistory).toHaveBeenCalledWith(projectId, expect.objectContaining({ signal: expect.any(AbortSignal), limit: 25 }))
    expect(historyGroup().getAllByText(historyItem.admittedAt)).toHaveLength(2)
    expect(historyGroup().queryByText(/Active 0/)).not.toBeInTheDocument()
    click('Open run ' + execution); await screen.findByRole('region', { name: 'Actual run audit' })
    expect(screen.getByLabelText('Execution ID')).toHaveValue(execution)
    expect(h.client.retentionAudit).toHaveBeenCalledWith(projectId, execution, expect.any(Object)); expectNoWrites(h)
  })
  it('pages history by exact cursor stack and shows stored counters only when present', async () => {
    const h = navigationSetup(), secondId = 'retention-execution:' + '9'.repeat(64)
    h.client.retentionHistory.mockImplementation(async (_project, options) => options.after
      ? historyPage({ ...historyItem, resourceId: secondId, counters: audit.counters, archiveDigest: audit.archiveDigest })
      : historyPage(historyItem, 'history-next'))
    render(<ProjectLogRetentionPanel {...h.props} />); click('Load run history')
    await historyGroup().findByText('Counts are not yet committed.'); click('Next history')
    await historyGroup().findByRole('button', { name: 'Open run ' + secondId })
    expect(historyGroup().queryByRole('button', { name: 'Open run ' + execution })).not.toBeInTheDocument()
    expect(h.client.retentionHistory).toHaveBeenLastCalledWith(projectId, expect.objectContaining({ limit: 25, after: 'history-next' }))
    expect(historyGroup().getByText(/Active 152 of 152/)).toBeInTheDocument(); click('Previous history')
    await historyGroup().findByRole('button', { name: 'Open run ' + execution })
    expect(h.client.retentionHistory.mock.calls.at(-1)[1]).not.toHaveProperty('after'); expectNoWrites(h)
  })
  it('clears old history on failed next page and retries that exact requested cursor', async () => {
    const h = navigationSetup()
    h.client.retentionHistory.mockResolvedValueOnce(historyPage(historyItem, 'history-next')).mockRejectedValueOnce(new Error('unreadable')).mockResolvedValue(historyPage())
    render(<ProjectLogRetentionPanel {...h.props} />); click('Load run history'); await historyGroup().findByRole('button', { name: 'Open run ' + execution })
    click('Next history'); await historyGroup().findByRole('button', { name: 'Retry run history' })
    expect(historyGroup().queryByRole('button', { name: 'Open run ' + execution })).not.toBeInTheDocument()
    click('Retry run history'); await historyGroup().findByRole('button', { name: 'Open run ' + execution })
    expect(h.client.retentionHistory).toHaveBeenLastCalledWith(projectId, expect.objectContaining({ after: 'history-next', limit: 25 }))
  })
  it('aborts superseded history loads and rejects late readback after context replacement', async () => {
    const h = navigationSetup(), first = deferred(), second = deferred()
    h.client.retentionHistory.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const mounted = render(<ProjectLogRetentionPanel {...h.props} />); click('Load run history')
    await waitFor(() => expect(h.client.retentionHistory).toHaveBeenCalledTimes(1)); click('Load run history')
    await waitFor(() => expect(h.client.retentionHistory).toHaveBeenCalledTimes(2))
    expect(h.client.retentionHistory.mock.calls[0][1].signal.aborted).toBe(true)
    first.resolve(historyPage()); await Promise.resolve()
    expect(historyGroup().queryByRole('button', { name: 'Open run ' + execution })).not.toBeInTheDocument()
    mounted.rerender(<ProjectLogRetentionPanel {...h.props} projectId="22222222-2222-4222-8222-222222222222" />)
    second.resolve(historyPage()); await Promise.resolve()
    expect(historyGroup().queryByRole('button', { name: 'Open run ' + execution })).not.toBeInTheDocument()
    expect(h.client.retentionHistory.mock.calls[1][1].signal.aborted).toBe(true)
  })
  it('clears private history on parent abort and does not adopt unmounted pending history', async () => {
    const h = navigationSetup(); const mounted = render(<ProjectLogRetentionPanel {...h.props} />)
    click('Load run history'); await historyGroup().findByRole('button', { name: 'Open run ' + execution })
    h.controller.abort(); await screen.findByRole('alert')
    expect(historyGroup().queryByRole('button', { name: 'Open run ' + execution })).not.toBeInTheDocument()
    mounted.unmount()
    const next = navigationSetup(), held = deferred(); next.client.retentionHistory.mockReturnValue(held.promise)
    const late = render(<ProjectLogRetentionPanel {...next.props} />); click('Load run history')
    await waitFor(() => expect(next.client.retentionHistory).toHaveBeenCalledTimes(1)); late.unmount()
    expect(next.client.retentionHistory.mock.calls[0][1].signal.aborted).toBe(true)
    held.resolve(historyPage()); await Promise.resolve()
    expect(screen.queryByRole('group', { name: 'Run history' })).not.toBeInTheDocument()
  })
  it('leaves older clients usable with history explicitly unavailable', () => {
    const h = setup(); render(<ProjectLogRetentionPanel {...h.props} />)
    expect(screen.getByRole('button', { name: 'Load run history' })).toBeDisabled()
    expect(screen.getByText('Run history is unavailable with this client.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Save definition' })).toBeEnabled()
  })
  it('rejects malformed projected history and malformed state strings without rendering markup', async () => {
    const h = navigationSetup(); h.client.retentionHistory.mockResolvedValueOnce({ items: 'not-a-page', nextCursor: null, asOf: audit.admittedAt })
      .mockResolvedValueOnce(historyPage({ ...historyItem, checkpoint: { phase: '<img src=x>', batches: 0 } }))
    render(<ProjectLogRetentionPanel {...h.props} />); click('Load run history'); await historyGroup().findByRole('button', { name: 'Retry run history' })
    click('Retry run history'); await waitFor(() => expect(h.client.retentionHistory).toHaveBeenCalledTimes(2))
    await historyGroup().findByRole('button', { name: 'Retry run history' })
    expect(historyGroup().queryByRole('button', { name: 'Open run ' + execution })).not.toBeInTheDocument()
    expect(document.querySelector('img')).toBeNull(); expectNoWrites(h)
  })
})
