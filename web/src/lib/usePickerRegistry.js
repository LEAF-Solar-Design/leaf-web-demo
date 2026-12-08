import { useEffect, useMemo, useRef, useState } from 'react'
import { fetchRegistry } from '../converse.js'

// Order-independent identity of the catalog's tool list: one row per tool,
// name plus the server-issued catalog digest, which changes with any change to
// the tool's definition. O(n log n) in the tool count, recomputed only when the
// list itself changes.
export function catalogToolsSignature(tools) {
  if (!Array.isArray(tools)) return ''
  const rows = []
  for (const tool of tools) {
    if (!tool || typeof tool.name !== 'string' || !tool.name) continue
    rows.push(`${tool.name}\u0001${typeof tool.catalog_digest === 'string' ? tool.catalog_digest : ''}`)
  }
  return rows.sort().join('\u0002')
}

// The "/" picker's server registry: commands + skills + tools in one
// tenant-scoped list, with internal and QA tools withheld server-side.
//
// It used to be fetched once per page, and because it supersedes the catalog
// lane's tool list whenever it loaded, a tool built and published mid-session
// never reached the picker until a page reload. It now follows the catalog:
// whenever the catalog's tool list changes after its first load (a refresh
// after a publication, an upsert), the registry is fetched again.
//
// fetchRegistry resolves an empty list on any failure. A failed refetch keeps
// the last good list instead of collapsing the menu; only the latest request
// may write, so overlapping refetches cannot land out of order.
export default function usePickerRegistry(enabled, catalogTools) {
  const [entries, setEntries] = useState([])
  const [generation, setGeneration] = useState(0)
  const signature = useMemo(() => catalogToolsSignature(catalogTools), [catalogTools])
  const lastSignature = useRef(signature)
  useEffect(() => {
    const previous = lastSignature.current
    lastSignature.current = signature
    // The first catalog load is not a change: the mount fetch already covers it.
    if (previous && previous !== signature) setGeneration((value) => value + 1)
  }, [signature])
  useEffect(() => {
    if (!enabled) {
      setEntries([])
      return undefined
    }
    let live = true
    Promise.resolve(fetchRegistry()).then((result) => {
      const next = Array.isArray(result?.entries) ? result.entries : []
      if (live && next.length) setEntries(next)
    }).catch(() => {})
    return () => { live = false }
  }, [enabled, generation])
  return entries
}
