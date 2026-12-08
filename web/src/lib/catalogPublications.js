import { useEffect, useRef } from 'react'

// One in-page channel for "a tool was just published to this tenant's catalog".
//
// The transcript's AuthoringCard is where a build is seen to publish (its own
// Deploy click, or the stage read reporting publication.state=published), but
// it sits deep inside ConversePanel with no catalog callback. The shells that
// own the catalog (App, ToolCast) subscribe here and refresh, so the "/"
// picker lists the new tool without a page reload.
//
// Fails closed on malformed input; a throwing listener never reaches the
// announcer or the other listeners.
const listeners = new Set()

const bounded = (value, max) =>
  typeof value === 'string' && value.length >= 1 && value.length <= max && value.trim() === value

export function announceCatalogPublication(publication) {
  const sessionId = publication?.sessionId
  const changeSetId = publication?.changeSetId
  if (!bounded(sessionId, 256) || !bounded(changeSetId, 128)) return false
  const event = Object.freeze({ sessionId, changeSetId })
  for (const listener of [...listeners]) {
    try {
      listener(event)
    } catch {
      // A subscriber's failure must not interrupt the card that announced.
    }
  }
  return true
}

export function subscribeCatalogPublications(listener) {
  if (typeof listener !== 'function') return () => {}
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

// Refresh the catalog once per publication. `consume` is the catalog
// controller's consumeCatalogPublication, the same claim ConversePanel's
// request_publication path uses, so one publication seen by both refreshes once.
export function useCatalogPublicationRefresh(consume, refresh) {
  const latest = useRef({ consume, refresh })
  latest.current = { consume, refresh }
  useEffect(() => subscribeCatalogPublications((publication) => {
    const { consume: claim, refresh: run } = latest.current
    if (typeof claim !== 'function' || typeof run !== 'function') return
    if (claim(publication) !== true) return
    Promise.resolve(run(publication)).catch(() => {})
  }), [])
}
