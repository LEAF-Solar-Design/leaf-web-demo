import { useRef, useState } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen } from '@testing-library/react'
import { fetchRegistry } from '../converse.js'
import { announceCatalogPublication, subscribeCatalogPublications, useCatalogPublicationRefresh } from './catalogPublications.js'
import usePickerRegistry, { catalogToolsSignature } from './usePickerRegistry.js'

vi.mock('../converse.js', () => ({ fetchRegistry: vi.fn() }))

const command = { kind: 'command', name: 'mcp', client_action: 'open_mcp' }
const roofEntry = { kind: 'tool', name: 'roof-labels', client_action: 'run_tool' }
const builtEntry = { kind: 'tool', name: 'setback-check', client_action: 'run_tool' }
const roofTool = { name: 'roof-labels', catalog_digest: 'sha256:roof' }
const builtTool = { name: 'setback-check', catalog_digest: 'sha256:setback' }

// The shell's wiring, as App.jsx does it: the catalog refreshes once per
// announced publication, and the registry follows the catalog's tool list.
let refreshCatalog
function Picker({ enabled = true, consume, firstTools = [roofTool], nextTools = [roofTool, builtTool] }) {
  const [tools, setTools] = useState(firstTools)
  const refresh = useRef(null)
  if (!refresh.current) refresh.current = vi.fn(async () => { setTools(nextTools) })
  refreshCatalog = refresh.current
  const entries = usePickerRegistry(enabled, tools)
  useCatalogPublicationRefresh(consume, refreshCatalog)
  return <ul>{entries.map((entry) => <li key={`${entry.kind}:${entry.name}`}>{entry.name}</li>)}</ul>
}

const claims = () => {
  const seen = new Set()
  return vi.fn(({ sessionId, changeSetId }) => {
    const key = `${sessionId}:${changeSetId}`
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
}
const names = () => screen.queryAllByRole('listitem').map((row) => row.textContent)
const publish = () => act(async () => { announceCatalogPublication({ sessionId: 'session', changeSetId: 'change' }) })

beforeEach(() => {
  fetchRegistry.mockResolvedValueOnce({ entries: [command, roofEntry] })
})
afterEach(() => { cleanup(); vi.resetAllMocks() })

// Studio demo 2026-12-07: the registry was fetched once per page and
// supersedes the catalog lane's list, so a freshly built tool never reached
// the "/" picker without a page reload.
it('lists a tool published mid-session without a page reload', async () => {
  fetchRegistry.mockResolvedValueOnce({ entries: [command, roofEntry, builtEntry] })
  await act(async () => { render(<Picker consume={claims()} />) })
  expect(names()).toEqual(['mcp', 'roof-labels'])
  await publish()
  expect(refreshCatalog).toHaveBeenCalledTimes(1)
  expect(fetchRegistry).toHaveBeenCalledTimes(2)
  expect(names()).toEqual(['mcp', 'roof-labels', 'setback-check'])
})

it('refreshes once per publication, however many observers report it', async () => {
  fetchRegistry.mockResolvedValue({ entries: [command, roofEntry, builtEntry] })
  await act(async () => { render(<Picker consume={claims()} />) })
  await act(async () => {
    announceCatalogPublication({ sessionId: 'session', changeSetId: 'change' })
    announceCatalogPublication({ sessionId: 'session', changeSetId: 'change' })
  })
  expect(refreshCatalog).toHaveBeenCalledTimes(1)
  expect(fetchRegistry).toHaveBeenCalledTimes(2)
})

it('does not refetch the registry when the catalog refresh changed nothing', async () => {
  await act(async () => { render(<Picker consume={claims()} nextTools={[{ ...roofTool }]} />) })
  await publish()
  expect(refreshCatalog).toHaveBeenCalledTimes(1)
  expect(fetchRegistry).toHaveBeenCalledTimes(1)
})

it('does not count the first catalog load as a change', async () => {
  fetchRegistry.mockResolvedValue({ entries: [command, roofEntry] })
  await act(async () => { render(<Picker consume={claims()} firstTools={[]} nextTools={[roofTool]} />) })
  await publish()
  expect(fetchRegistry).toHaveBeenCalledTimes(1)
})

it('keeps the last good list when a refetch fails', async () => {
  fetchRegistry.mockResolvedValueOnce({ entries: [] })
  await act(async () => { render(<Picker consume={claims()} />) })
  await publish()
  expect(fetchRegistry).toHaveBeenCalledTimes(2)
  expect(names()).toEqual(['mcp', 'roof-labels'])
})

it.each([null, {}, { sessionId: 'session' }, { sessionId: ' session', changeSetId: 'change' },
  { sessionId: 'session', changeSetId: 'c'.repeat(129) }])('ignores a malformed publication %j', async (publication) => {
  await act(async () => { render(<Picker consume={claims()} />) })
  await act(async () => { expect(announceCatalogPublication(publication)).toBe(false) })
  expect(refreshCatalog).not.toHaveBeenCalled()
  expect(fetchRegistry).toHaveBeenCalledTimes(1)
})

it('makes no registry call while disabled', async () => {
  fetchRegistry.mockReset()
  await act(async () => { render(<Picker enabled={false} consume={claims()} />) })
  await publish()
  expect(fetchRegistry).not.toHaveBeenCalled()
  expect(names()).toEqual([])
})

it('contains a throwing subscriber', async () => {
  const unsubscribe = subscribeCatalogPublications(() => { throw new Error('subscriber') })
  await act(async () => { render(<Picker consume={claims()} />) })
  try {
    await publish()
  } finally {
    unsubscribe()
  }
  expect(refreshCatalog).toHaveBeenCalledTimes(1)
})

it('signs the tool list by name and digest, in any order', () => {
  expect(catalogToolsSignature([builtTool, roofTool])).toBe(catalogToolsSignature([roofTool, builtTool]))
  expect(catalogToolsSignature([roofTool])).not.toBe(catalogToolsSignature([{ ...roofTool, catalog_digest: 'sha256:other' }]))
  expect(catalogToolsSignature(null)).toBe('')
  expect(catalogToolsSignature([null, { name: '' }])).toBe('')
})
