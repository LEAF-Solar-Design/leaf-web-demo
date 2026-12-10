// G15: a project-editor save that carries the engine's plan goes to cad-sync (so AutoCAD can
// Pull it); one without a plan keeps the plain /editor route.
import { describe, expect, it } from 'vitest'
import { createProjectDrawingEditorTransport } from '../api.js'
import { createProjectDrawingEditor } from './projectDrawingEditor.js'

const SCOPE = Object.freeze({
  organization_id: '11111111-1111-4111-8111-111111111111',
  project_id: '22222222-2222-4222-8222-222222222222',
  drawing_id: '33333333-3333-4333-8333-333333333333',
  input_version_id: '44444444-4444-4444-8444-444444444444',
})
const REQUEST = '55555555-5555-4555-8555-555555555555'
const CAP = `lco1.${'a'.repeat(64)}`
const PLAN = { mutations: { added: [{ kind: 'LWPOLYLINE', layer: 'KEEP-OUT', pts: [[0, 0], [1, 0], [1, 1]] }] } }

function recordingFetch() {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'content-type': 'application/json' } })
  }
  return { calls, fetchImpl }
}

// A plain Uint8Array of the same realm as api.js's instanceof check ("0\nEOF\n").
const dxfBytes = () => Uint8Array.from([48, 10, 69, 79, 70, 10])

async function sha256Hex(bytes) {
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes)
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('')
}

describe('project editor transport (G15)', () => {
  it('posts a save with a plan to cad-sync as multipart, with no JSON or DXF content type', async () => {
    const { calls, fetchImpl } = recordingFetch()
    const transport = createProjectDrawingEditorTransport({ fetchImpl })
    const bytes = dxfBytes()
    await transport.save(SCOPE, bytes, { requestId: REQUEST, capability: CAP, plan: PLAN, sourceDigest: await sha256Hex(bytes) })
    expect(calls).toHaveLength(1)
    expect(calls[0].url).toMatch(/\/versions\/44444444-4444-4444-8444-444444444444\/editor\/cad-sync$/)
    expect(calls[0].init.body).toBeInstanceOf(FormData)
    expect(Object.keys(calls[0].init.headers).map((h) => h.toLowerCase())).not.toContain('content-type')
    expect(calls[0].init.headers['Idempotency-Key']).toBe(REQUEST)
    expect(JSON.parse(calls[0].init.body.get('plan'))).toEqual({ mutations: PLAN.mutations })
  })

  it('keeps the plain editor route when the save has no plan', async () => {
    const { calls, fetchImpl } = recordingFetch()
    const transport = createProjectDrawingEditorTransport({ fetchImpl })
    const bytes = dxfBytes()
    await transport.save(SCOPE, bytes, { requestId: REQUEST, capability: CAP, plan: null, sourceDigest: await sha256Hex(bytes) })
    expect(calls[0].url).toMatch(/\/editor$/)
    expect(calls[0].init.headers['Content-Type']).toBe('application/dxf')
  })
})

describe('project drawing editor (G15)', () => {
  it('hands the engine plan and the digest to the transport', async () => {
    const seen = []
    const transport = {
      read: async () => ({}), restore: async () => ({}),
      save: async (scope, bytes, options) => { seen.push(options); throw Object.assign(new Error('stop'), { status: 409 }) },
    }
    const editor = createProjectDrawingEditor({ getScope: () => SCOPE, transport, getCapability: () => CAP,
      newRequestId: () => REQUEST })
    const bytes = dxfBytes()
    const digest = await sha256Hex(bytes)
    await expect(editor.getSaveTarget().save(bytes, SCOPE.input_version_id, digest, PLAN)).rejects.toThrow('stop')
    expect(seen[0]).toMatchObject({ plan: PLAN, sourceDigest: digest, requestId: REQUEST, capability: CAP })
  })
})
