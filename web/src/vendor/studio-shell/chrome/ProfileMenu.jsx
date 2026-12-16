import React, { useEffect, useRef, useState } from 'react'

/**
 * @typedef {{id:string, label:React.ReactNode, hint?:React.ReactNode, ariaLabel?:string, title?:string, onOpen:()=>void}} ProfileMenuSection
 * @typedef {Object} ProfileMenuProps
 * @property {string} initials
 * @property {string|null} [accountName]
 * @property {React.ReactNode} [detail]
 * @property {ReadonlyArray<ProfileMenuSection>} sections
 * @property {ReadonlyArray<ProfileMenuSection>} [help]
 * @property {ReadonlyArray<{label:string, href:string}>} [legal]
 * @property {React.ReactNode} [footer]
 * @property {React.ReactNode} [fullStudioEntry]
 * @property {boolean} [compact]
 */

const controls = 'button:not(:disabled), a[href], input:not(:disabled), [role="menuitem"][tabindex]'

/** @param {ProfileMenuProps} props */
export function ProfileMenu({ initials, accountName, detail, sections, help = [], legal = [], footer, fullStudioEntry, compact = false }) {
  const [open, setOpen] = useState(false)
  const root = useRef(/** @type {HTMLDivElement|null} */ (null))
  const tile = useRef(/** @type {HTMLButtonElement|null} */ (null))
  const menu = useRef(/** @type {HTMLDivElement|null} */ (null))

  useEffect(() => {
    if (!open) return
    const first = /** @type {HTMLElement|null|undefined} */ (menu.current?.querySelector(controls))
    const target = first || menu.current
    target?.focus()
    /** @param {PointerEvent} event */
    function outside(event) {
      if (event.target instanceof Node && !root.current?.contains(event.target)) setOpen(false)
    }
    document.addEventListener('pointerdown', outside)
    return () => document.removeEventListener('pointerdown', outside)
  }, [open])

  /** @param {React.KeyboardEvent<HTMLDivElement>} event */
  function navigate(event) {
    if (!open) return
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      setOpen(false)
      tile.current?.focus()
      return
    }
    const items = /** @type {HTMLElement[]} */ (Array.from(menu.current?.querySelectorAll(controls) || []))
    if (!items.length) return
    const current = items.findIndex(item => item === document.activeElement)
    let next
    switch (event.key) {
      case 'Home': next = 0; break
      case 'End': next = items.length - 1; break
      case 'ArrowDown': next = (current + 1) % items.length; break
      case 'ArrowUp': next = current <= 0 ? items.length - 1 : current - 1; break
      default: return
    }
    event.preventDefault()
    event.stopPropagation()
    items[next].focus()
  }

  /** @param {ProfileMenuSection} item */
  function row(item) {
    return (
      <button key={item.id} type="button" role="menuitem" className="lss-row" title={item.title}
        aria-label={item.ariaLabel} onClick={() => { setOpen(false); tile.current?.focus(); item.onOpen() }}>
        <span>{item.label}</span>
        {item.hint && <small>{item.hint}</small>}
      </button>
    )
  }

  return (
    <div className="lss-profile" ref={root} onKeyDown={navigate}
      onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false) }}>
      <button type="button" className="lss-tile" ref={tile} aria-haspopup="menu" aria-expanded={open}
        aria-label={accountName ? `Account: ${accountName}` : 'Account'} onClick={() => setOpen(!open)}>
        {initials}
      </button>
      {open && (
        <div className="lss-menu" ref={menu} role="menu" aria-label="Account" tabIndex={-1}>
          {accountName && <div className="lss-account">{accountName}{detail && <small>{detail}</small>}</div>}
          {sections.map(row)}
          {!compact && help.length > 0 && <div className="lss-help" role="group" aria-label="Help">
            <small>Help</small>{help.map(row)}
          </div>}
          {!compact && legal.length > 0 && <div className="lss-legal">
            {legal.map(link => <a key={link.href} role="menuitem" href={link.href}>{link.label}</a>)}
          </div>}
          {footer && <div className="lss-footer">{footer}</div>}
          {!compact && fullStudioEntry && <div className="lss-entry">{fullStudioEntry}</div>}
        </div>
      )}
    </div>
  )
}
