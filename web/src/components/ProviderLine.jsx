import React from 'react'
import { AI_DISCLOSURE_TEXT, PRIVACY_URL, TERMS_URL } from '../legal/legal.js'

function label(value) {
  return typeof value === 'string' ? value.trim().slice(0, 64) : ''
}

export default function ProviderLine({ lastTurnUsage: usage }) {
  const provider = label(usage?.provider_label) || label(usage?.provider)
  const model = label(usage?.model) || (Array.isArray(usage?.models) && label(usage.models[0]))
  return (
    <div style={{ color: 'var(--muted)', font: 'var(--label-size)/1.5 var(--font-label)', textAlign: 'center', overflowWrap: 'anywhere' }}>
      {provider && model ? `AI by ${provider}, ${model}. ` : null}
      {AI_DISCLOSURE_TEXT}{' '}
      <a style={{ color: 'inherit' }} href={TERMS_URL} target="_blank" rel="noopener noreferrer">Terms</a>
      {' and '}
      <a style={{ color: 'inherit' }} href={PRIVACY_URL} target="_blank" rel="noopener noreferrer">Privacy</a>
    </div>
  )
}
