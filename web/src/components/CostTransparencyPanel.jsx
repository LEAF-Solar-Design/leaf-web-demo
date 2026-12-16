// Thin compatibility wrapper delegating to the unified read-only UsagePanel
// (BIL-06). Preserves the existing CostTransparencyPanel import path and props.

import UsagePanel from './UsagePanel.jsx'

export default function CostTransparencyPanel(props) {
  return <UsagePanel {...props} />
}
