import { deflateRawSync } from 'node:zlib'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { authHeaders, config, getAuthorStage } from '../../api.js'
import AuthoringCard from './AuthoringCard.jsx'

vi.mock('../../api.js', async importOriginal => {
  vi.stubEnv('VITE_API_BASE', 'https://api.example.test')
  return {
    ...await importOriginal(),
    getAuthorStage: vi.fn(),
    postReview: vi.fn(),
    reviewContext: vi.fn(),
    withdrawAuthorStage: vi.fn(),
  }
})
vi.mock('../../converse.js', () => ({ postMessage: vi.fn() }))
vi.mock('../../telemetry.js', () => ({ track: vi.fn() }))
vi.mock('../../lib/catalogPublications.js', () => ({ announceCatalogPublication: vi.fn() }))
vi.mock('./DeployTarget.jsx', () => ({ default: () => null }))

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  localStorage.removeItem('leaf.jwt')
})

const apiOrigin = 'https://api.example.test'
const changeSetId = 'change-a'
const commit = 'a'.repeat(40)
const toolJson = {
  name: 'panel-check', version: '1.0.0', entry: 'main.csx',
  params: {
    type: 'object',
    properties: {
      width: { type: 'number', description: 'Wall length in metres (default 2.5)' },
      count: { type: 'integer', description: 'Panels along the wall (default 4)' },
      mirrored: { type: 'boolean', description: 'Mirror the layout (default true)' },
      height: { type: 'number', description: 'Wall height in metres' },
    },
    required: ['width'],
  },
}
const envelope = {
  ok: true, tool: 'panel-check', version: '1.0.0', timing_ms: 12,
  result: {
    host: 'archicad', emulated: true, returned: { walls: 1 }, element_counts: { Wall: 1 },
    fidelity: [{ code: 'emulated_host', message: 'Ran against the Studio Archicad emulator, not Archicad.' }],
    archicad_calls: 2,
  },
  overlay: { polylines: [{ pts: [[0, 0], [2.5, 0], [2.5, 0.3], [0, 0.3], [0, 0]], color: '#c9a227' }] },
  error: null,
}

// A real ZIP in the server's `<slug>/<file>` layout: tool.json DEFLATE (as zipfile.ZIP_DEFLATED
// writes it) beside a STORED entry the reader must walk past.
function packageZip(files) {
  const encoder = new TextEncoder()
  const locals = []
  const centrals = []
  let offset = 0
  for (const [name, text, method] of files) {
    const nameBytes = encoder.encode(name)
    const raw = encoder.encode(text)
    const data = method === 8 ? new Uint8Array(deflateRawSync(raw)) : raw
    const local = new Uint8Array(30 + nameBytes.length + data.length)
    const lv = new DataView(local.buffer)
    lv.setUint32(0, 0x04034b50, true); lv.setUint16(4, 20, true); lv.setUint16(8, method, true)
    lv.setUint32(18, data.length, true); lv.setUint32(22, raw.length, true); lv.setUint16(26, nameBytes.length, true)
    local.set(nameBytes, 30); local.set(data, 30 + nameBytes.length)
    const central = new Uint8Array(46 + nameBytes.length)
    const cv = new DataView(central.buffer)
    cv.setUint32(0, 0x02014b50, true); cv.setUint16(4, 20, true); cv.setUint16(6, 20, true)
    cv.setUint16(10, method, true); cv.setUint32(20, data.length, true); cv.setUint32(24, raw.length, true)
    cv.setUint16(28, nameBytes.length, true); cv.setUint32(42, offset, true)
    central.set(nameBytes, 46)
    locals.push(local)
    centrals.push(central)
    offset += local.length
  }
  const dirSize = centrals.reduce((n, c) => n + c.length, 0)
  const end = new Uint8Array(22)
  const ev = new DataView(end.buffer)
  ev.setUint32(0, 0x06054b50, true); ev.setUint16(8, files.length, true); ev.setUint16(10, files.length, true)
  ev.setUint32(12, dirSize, true); ev.setUint32(16, offset, true)
  const out = new Uint8Array(offset + dirSize + 22)
  let at = 0
  for (const part of [...locals, ...centrals, end]) { out.set(part, at); at += part.length }
  return out
}

function stageArchicad() {
  getAuthorStage.mockResolvedValue({
    change_set_id: changeSetId, status: 'staged', target: 'archicad',
    receipt: { change_set_id: changeSetId, staged_commit: commit },
    result: { branch_package: { name: 'panel-check' } },
    compile: { attempts: [{ n: 1, decision: 'accept', errors: 0, diagnostics: [] }] },
  })
}

function stubApi() {
  const zip = packageZip([
    ['panel-check/main.csx', 'return Ctx.Ac.GetSelection();', 0],
    ['panel-check/tool.json', JSON.stringify(toolJson), 8],
  ])
  const zipBlob = new Blob([zip], { type: 'application/zip' })
  const fetchStub = vi.fn(async input => {
    const url = new URL(input)
    expect(url.origin).toBe(apiOrigin)
    if (url.pathname === `/api/author/stages/${changeSetId}/test-run`) {
      return { ok: true, status: 200, headers: new Headers(), json: async () => envelope }
    }
    expect(url.searchParams.get('view')).toBe('package')
    return {
      ok: true, status: 200, headers: new Headers({ 'X-Leaf-Source-Commit': commit }),
      arrayBuffer: async () => zip.buffer.slice(0), blob: async () => zipBlob,
    }
  })
  vi.stubGlobal('fetch', fetchStub)
  return { fetchStub, zipBlob }
}

it('builds the inputs form from the staged package tool.json, with defaults', async () => {
  stageArchicad()
  stubApi()
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} />)

  expect(await screen.findByRole('spinbutton', { name: 'width' })).toHaveValue(2.5)
  expect(screen.getByRole('spinbutton', { name: 'count' })).toHaveValue(4)
  expect(screen.getByRole('spinbutton', { name: 'height' })).toHaveValue(null)
  expect(screen.getByRole('checkbox', { name: 'mirrored' })).toBeChecked()
  expect(screen.getByRole('button', { name: 'Test in Studio' })).toBeEnabled()
  expect(screen.getByRole('button', { name: 'Run in Archicad' })).toBeEnabled()
})

it('Test in Studio posts the args and hands the envelope up, labelled as emulated', async () => {
  stageArchicad()
  const { fetchStub } = stubApi()
  localStorage.setItem('leaf.jwt', 'stage-token')
  const onHostTestResult = vi.fn()
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} onHostTestResult={onHostTestResult} />)

  fireEvent.change(await screen.findByRole('spinbutton', { name: 'height' }), { target: { value: '0.6' } })
  fireEvent.click(screen.getByRole('checkbox', { name: 'mirrored' }))
  fireEvent.click(screen.getByRole('button', { name: 'Test in Studio' }))

  await waitFor(() => expect(onHostTestResult).toHaveBeenCalledWith(envelope))
  const call = fetchStub.mock.calls.find(([input]) => String(input).endsWith('/test-run'))
  expect(call[0]).toBe(`${apiOrigin}/api/author/stages/${changeSetId}/test-run`)
  expect(call[1].method).toBe('POST')
  expect(call[1].headers).toMatchObject({
    'Content-Type': 'application/json', 'X-Tenant-Id': config.tenant, Authorization: 'Bearer stage-token',
  })
  expect(JSON.parse(call[1].body)).toEqual({ args: { width: 2.5, count: 4, mirrored: false, height: 0.6 } })
  expect(await screen.findByText("Ran in Studio's Archicad emulator")).toBeInTheDocument()
  expect(onHostTestResult).toHaveBeenCalledTimes(1)
})

it('refuses a non-integer count without posting', async () => {
  stageArchicad()
  const { fetchStub } = stubApi()
  const onHostTestResult = vi.fn()
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} onHostTestResult={onHostTestResult} />)

  fireEvent.change(await screen.findByRole('spinbutton', { name: 'count' }), { target: { value: '2.5' } })
  fireEvent.click(screen.getByRole('button', { name: 'Test in Studio' }))

  expect(await screen.findByText('count must be a whole number.')).toBeInTheDocument()
  expect(fetchStub.mock.calls.some(([input]) => String(input).endsWith('/test-run'))).toBe(false)
  expect(onHostTestResult).not.toHaveBeenCalled()
})

it('Run in Archicad still downloads the commit-bound package', async () => {
  stageArchicad()
  const { fetchStub, zipBlob } = stubApi()
  const createObjectURL = vi.fn(() => 'blob:https://studio.example.test/pkg')
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = createObjectURL
    static revokeObjectURL = vi.fn()
  })
  const saved = vi.fn()
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function () {
    saved({ url: this.href, filename: this.download })
  })
  render(<AuthoringCard sessionId="session-a" changeSetId={changeSetId} />)

  fireEvent.click(await screen.findByRole('button', { name: 'Run in Archicad' }))
  await waitFor(() => expect(saved).toHaveBeenCalledWith({
    url: 'blob:https://studio.example.test/pkg', filename: 'panel-check.zip',
  }))
  expect(fetchStub).toHaveBeenLastCalledWith(`${apiOrigin}/api/author/stages/${changeSetId}?view=package`, {
    headers: { 'X-Tenant-Id': config.tenant, ...authHeaders() }, cache: 'no-store', redirect: 'error',
  })
  expect(createObjectURL).toHaveBeenCalledWith(zipBlob)
})
