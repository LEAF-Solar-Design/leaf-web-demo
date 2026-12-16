import React from 'react'

/**
 * @typedef {Object} CreditChipProps
 * @property {string} label
 * @property {React.ReactNode} amount
 * @property {'ok'|'low'|'out'} [tone]
 * @property {()=>void} onOpen
 * @property {boolean} [expanded]
 */

/** @param {CreditChipProps} props */
export function CreditChip({ label, amount, tone = 'ok', onOpen, expanded }) {
  return (
    <button type="button" className="lss-credit" data-tone={tone} aria-expanded={expanded}
      aria-haspopup="dialog" onClick={onOpen}>
      <span className="lss-dot" aria-hidden="true" />
      <span>{amount}</span>
      <span>{label}</span>
    </button>
  )
}
