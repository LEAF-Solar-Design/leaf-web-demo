// Quiet per-turn usage line rendered beneath a finished assistant reply (BIL-03).
// Read-only: formats only data the platform already returned on turn.usage.
// Uses its own class (.turn-usage-line) so Full Studio's legacy
// `.studio-shell .converse-usage { display: none; }` rule does not hide it.

import { formatTurnUsageLine, turnUsageTooltip } from '../lib/usagePanelModel.js'
import './UsagePanel.css'

export function TurnUsageLine({
  usage,
  finished = true,
  omitUsd = false,
  className = '',
}) {
  if (!finished || !usage) return null
  const label = formatTurnUsageLine(usage, { omitUsd })
  if (!label) return null
  const classes = className ? `turn-usage-line ${className}` : 'turn-usage-line'
  return (
    <span
      className={classes}
      data-testid="turn-usage-line"
      title={turnUsageTooltip(usage)}
    >
      {label}
    </span>
  )
}

export default TurnUsageLine
