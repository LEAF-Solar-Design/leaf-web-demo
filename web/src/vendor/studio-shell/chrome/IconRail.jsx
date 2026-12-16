import React from 'react'

/**
 * @typedef {{id:string, label:string, icon:React.ReactNode, active?:boolean, badge?:React.ReactNode, onSelect:()=>void}} RailItem
 * @typedef {{mode?:'icons'|'labels', groups:ReadonlyArray<ReadonlyArray<RailItem>>}} IconRailProps
 */

/** @param {IconRailProps} props */
export function IconRail({ mode = 'icons', groups }) {
  return (
    <nav className="lss-rail" data-mode={mode} aria-label="Workspace">
      {groups.filter(group => group.length).map(group => (
        <div className="lss-group" key={group[0].id}>
          {group.map(({ id, label, icon, active, badge, onSelect }) => (
            <button key={id} type="button" className="lss-tool" aria-label={label} title={label}
              aria-pressed={!!active} onClick={onSelect}>
              {typeof icon === 'string'
                ? <svg viewBox="0 0 24 24" aria-hidden="true"><path d={icon} /></svg>
                : icon}
              {mode === 'labels' && <span>{label}</span>}
              {badge != null && <span className="lss-badge">{badge}</span>}
            </button>
          ))}
        </div>
      ))}
    </nav>
  )
}
