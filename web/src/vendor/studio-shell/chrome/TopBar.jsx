import React, { useEffect, useState } from 'react'

/**
 * @typedef {Object} TopBarProps
 * @property {string} productLabel
 * @property {string} homeHref
 * @property {string} markSrcDark
 * @property {string} markSrcLight
 * @property {React.ReactNode} [breadcrumb]
 * @property {ReadonlyArray<{id:string, label:string, current?:boolean, onSelect:()=>void}>} [nav]
 * @property {React.ReactNode} [credit]
 * @property {()=>void} [onOpenPalette]
 * @property {React.ReactNode} [profile]
 */

/** @param {TopBarProps} props */
export function TopBar({ productLabel, homeHref, markSrcDark, markSrcLight, breadcrumb, nav = [], credit, onOpenPalette, profile }) {
  const [mac, setMac] = useState(false)
  useEffect(() => { setMac(/Mac|iPhone|iPad/.test(globalThis.navigator?.platform || '')) }, [])
  return (
    <div className="lss-top">
      <a className="lss-brand" href={homeHref} aria-label={`Leaf Automation ${productLabel} home`}>
        <img className="lss-dark" src={markSrcDark} alt="" height="22" />
        <img className="lss-light" src={markSrcLight} alt="" height="22" />
        <span>{productLabel}</span>
      </a>
      {breadcrumb && <nav className="lss-crumb" aria-label="Breadcrumb"><span aria-hidden="true">/</span>{breadcrumb}</nav>}
      <nav className="lss-nav" aria-label="Sections">
        {nav.map(item => <button key={item.id} type="button" aria-current={item.current ? 'page' : undefined}
          onClick={item.onSelect}>{item.label}</button>)}
      </nav>
      <div className="lss-end">
        {credit}
        {onOpenPalette && <button type="button" className="lss-search" aria-haspopup="dialog"
          aria-keyshortcuts={mac ? 'Meta+K' : 'Control+K'} onClick={onOpenPalette}>
          Search <kbd>{mac ? '⌘ K' : 'Ctrl K'}</kbd>
        </button>}
      </div>
      {profile}
    </div>
  )
}
