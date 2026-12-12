import React from 'react'

const websites = new Map([
  ['https://platform.leafdesign.ai', 'https://www.leafautomation.ai'],
  ['https://studio.leafautomation.ai', 'https://www.leafautomation.ai'],
  ['https://platform-staging.leafdesign.ai', 'https://staging.leafautomation.ai'],
  ['http://localhost:3000', 'https://staging.leafautomation.ai'],
])

function runSummary(period) {
  const { runs, usd_est: estimate } = period || {}
  const count = Number.isSafeInteger(runs) && runs >= 0
    ? `${runs.toLocaleString()} ${runs === 1 ? 'run' : 'runs'}` : 'Run count unavailable'
  const cost = Number.isFinite(estimate) && estimate >= 0
    ? estimate > 0 && estimate < 0.001 ? '<$0.001' : `$${estimate.toFixed(3)}`
    : 'Cost unavailable'
  return `${count} · ${cost}`
}

export default function WorkspaceUsage({ usage, loading, checkedAt, refresh, origin = globalThis.window?.location?.origin }) {
  const website = websites.get(origin)
  const cap = usage?.cap
  return <section className="workspace-usage" aria-label="Workspace usage">
    <strong>Workspace usage</strong>
    <div role="status">
      {usage ? <>
        <dl>
          <dt>Today</dt><dd>{runSummary(usage.today)}</dd>
          <dt>Total</dt><dd>{runSummary(usage.total)}</dd>
          {cap?.enabled && Number.isFinite(cap.remaining) && <>
            <dt>Budget left</dt>
            <dd>${cap.remaining.toFixed(2)}{Number.isFinite(cap.usd_cap) && ` of $${cap.usd_cap.toFixed(2)}`}</dd>
          </>}
        </dl>
        <p>Costs are estimates. {checkedAt > 0 && `Checked ${new Date(checkedAt).toLocaleString()}.`}</p>
      </> : loading ? 'Loading usage...' : 'Usage unavailable. Try refreshing.'}
    </div>
    <button type="button" className="chip-act" disabled={loading} onClick={refresh}>
      {loading ? 'Refreshing...' : 'Refresh usage'}
    </button>
    {website && <nav aria-label="Studio plans">
      <a href={website + '/pricing#studio'} target="_blank" rel="noreferrer">Studio plans and payment</a>
      <a href={website + '/contact?topic=studio-enterprise'} target="_blank" rel="noreferrer">Contact enterprise sales</a>
    </nav>}
  </section>
}
