// The drafting ribbon (W4c-V1, generalized in W4d, re-seated in W4e): a
// strip of tool panels across the top of the drawing window, in the
// reference CAD grammar. STUDIO-ONLY by construction — App mounts it behind
// `studioGround && groundShowsDrawing`, so the old shell's DOM is
// byte-for-byte without it.
//
// This component RENDERS an ordered cluster list; it decides nothing. The
// clusters are built by web/src/lib/ribbonClusters.js (View, Version,
// Layers, the catalog's families, Author, the reference's panels) and by the
// engine's own consumer (web/src/cadedit/EngineRibbonClusters.jsx, passed as
// children so it can read the ONE engine session through context). Every
// enabled button is a REAL command wired to a handler App already owns.
//
// GRAMMAR (W4e, the reference's own constants, ROW_H = 26): a panel is a
// 3-row column-flow grid of tools with its label on the row underneath. A
// `large` tool is a 39px icon over a two-line 10px label and spans the three
// rows; a `small` tool is an 18px icon in a 26px square and carries its
// label on the title and accessible name; a `row` tool (layers) is a 150px
// row with a bulb, a swatch, and the name. Icons are CockpitIcon keys
// (icons8, one sprite); a key the sprite lacks renders a two-letter glyph.
//
// Honesty: a disabled tool carries its reason on the title AND in the
// accessible name ("(unavailable: …)"); a panel that is unavailable as a
// whole keeps the sentence in the DOM (.ribbon-note, read by tests and
// assistive tech) and shows it as the amber label's title. A greyed control
// with no reason is the gap ToolsPanel's lock-note closed, and the ribbon
// must not reopen it.
//
// Catalog tools still arm the exact run-decision path the rail's "Review &
// run" uses (onRequestRun -> commitCatalogDecision, source 'ribbon'). NEVER
// dispatchSlash here: that stamps slash provenance into the P2 funnel and
// silently no-ops on gated writes.
import { Children, cloneElement, createContext, isValidElement, useContext, useLayoutEffect, useRef, useState } from 'react'

import { accessibleName, reasonCode } from '../lib/actionRegistry.js'
import useEscapeOwner from '../lib/useEscapeOwner.js'
import { formatElementId } from '../lib/elementIdentity.js'
import { familyMonogram } from '../lib/surfaceRails.js'
import { DEFAULT_TOOL_ICON, studioToolIcon } from '../lib/toolRecord.js'
import CockpitIcon, { hasIcon } from './CockpitIcon.jsx'

// The band's measured height, published on the workspace card as a CSS
// variable so the floating import pane clears it (landing.css). jsdom has no
// ResizeObserver; the one-shot measurement still runs there, so the variable
// always exists.
export const RIBBON_HEIGHT_VAR = '--cockpit-ribbon-h'
const CompactStudioRibbon = createContext(false)

function useBandHeight(ref) {
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return undefined
    const host = el.closest('.workspace-card') || el.parentElement
    if (!host) return undefined
    const shell = el.closest('.studio-shell')
    const app = el.closest('.app')
    let bandToolbar = host.querySelector('.viewer-toolbar') || app?.querySelector('.viewer-toolbar') || shell?.querySelector('.viewer-toolbar') || null
    let bandObserved = false
    const publish = () => {
      if (!bandToolbar) bandToolbar = host.querySelector('.viewer-toolbar') || app?.querySelector('.viewer-toolbar') || shell?.querySelector('.viewer-toolbar') || null
      observeBand()
      host.style.setProperty(RIBBON_HEIGHT_VAR, `${Math.round(el.offsetHeight)}px`)
      // The narrow ground is a sibling of the app. Publish its real band
      // edge on their shared shell, including the document tabs and nav.
      if (shell && bandToolbar && window.innerWidth <= 1023 && window.innerHeight >= 500) {
        shell.style.setProperty('--cockpit-stack-top', `${bandToolbar.getBoundingClientRect().bottom}px`)
      } else shell?.style.removeProperty('--cockpit-stack-top')
      // Desktop canvas top follows a pushed-down band bottom; overlays never move up.
      if (shell && bandToolbar && window.innerWidth >= 1024) {
        shell.style.setProperty('--cockpit-band-bottom', `${Math.floor(bandToolbar.getBoundingClientRect().bottom)}px`)
      } else shell?.style.removeProperty('--cockpit-band-bottom')
    }
    let frame = null
    let scheduled = false
    const schedulePublish = () => {
      if (scheduled) return
      if (typeof window.requestAnimationFrame !== 'function') {
        publish()
        return
      }
      scheduled = true
      const id = window.requestAnimationFrame(() => {
        scheduled = false
        frame = null
        publish()
      })
      if (scheduled) frame = id
    }
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(schedulePublish)
    observer?.observe(el)
    for (const band of app?.querySelectorAll('header.top, .tc-product-nav') || []) observer?.observe(band)
    const mutations = typeof MutationObserver === 'undefined' ? null : new MutationObserver(records => {
      for (const record of records) {
        for (const child of record.addedNodes) {
          if (child.nodeType === 1) observer?.observe(child)
        }
        for (const child of record.removedNodes) {
          if (child.nodeType === 1) observer?.unobserve(child)
        }
      }
      schedulePublish()
    })
    const observeBand = () => {
      if (!bandToolbar || bandObserved) return
      bandObserved = true
      observer?.observe(bandToolbar)
      if (shell) {
        for (let ancestor = bandToolbar.parentElement; ancestor; ancestor = ancestor.parentElement) {
          mutations?.observe(ancestor, { childList: true })
          for (const child of ancestor.children) observer?.observe(child)
          if (ancestor === shell) break
        }
      }
    }
    publish()
    window.addEventListener('resize', publish)
    return () => {
      mutations?.disconnect()
      observer?.disconnect()
      if (frame !== null) window.cancelAnimationFrame?.(frame)
      window.removeEventListener('resize', publish)
      host.style.removeProperty(RIBBON_HEIGHT_VAR)
      shell?.style.removeProperty('--cockpit-stack-top')
      shell?.style.removeProperty('--cockpit-band-bottom')
    }
  }, [ref])
}

export function RibbonTool({ tool }) {
  const {
    id, label, text = '', icon = '', size = 'small', swatch = '',
    title = '', reason = '', disabled = false, pressed, write = false, expanded, controls, onClick,
  } = tool
  const unavailable = disabled && reason
  return (
    <button
      type="button"
      className={`ribbon-tool${write ? ' write' : ''}`}
      data-text-only={!hasIcon(icon) ? 'true' : undefined}
      data-tool={id}
      data-element-id={formatElementId('tool', id) || undefined}
      data-size={size}
      data-state={typeof tool.state === 'string' ? tool.state : undefined}
      disabled={disabled}
      title={unavailable ? reason : (title || label)}
      aria-label={accessibleName(label, unavailable ? reason : '')}
      data-reason-code={unavailable ? (reasonCode(reason) || undefined) : undefined}
      aria-pressed={typeof pressed === 'boolean' ? pressed : undefined}
      aria-expanded={typeof expanded === 'boolean' ? expanded : undefined}
      aria-controls={controls || undefined}
      onClick={onClick}
    >
      {hasIcon(icon) && <CockpitIcon id={icon} fallback={text || label} size={size} />}
      {swatch ? <span className="ribbon-swatch" style={{ background: swatch }} aria-hidden="true" /> : null}
      <span className="ribbon-tool-label">{text || label}</span>
    </button>
  )
}

// A panel widget that is not a command: the reference's ByLayer combos.
// Disabled widgets say why on their title, like disabled tools.
export function RibbonWidget({ widget }) {
  const { id, label, value = '', options = [], disabled = false, reason = '', title = '', onChange } = widget
  const unavailable = disabled && reason
  // W4g-7b-03c-g F7: a native closed <select> fires `change` once per
  // ArrowUp/ArrowDown while it holds keyboard focus, so applying every
  // change turned one keyboard walk into one engine write per option
  // passed. A mouse/pointer pick still applies at once; once an arrow key
  // is seen since focus, `change` only buffers the value, and it applies
  // ONCE, on Enter or on blur, with whatever the last buffered value was.
  // W4g-7b-03c-h D1: the select is CONTROLLED (`value` below), so the buffer
  // must live in STATE, not a ref — React restores a controlled select to
  // its `value` prop after every change event, so a ref-only buffer could
  // never move the displayed value past the option adjacent to `value`, and
  // the value that applied on Enter/blur was never the one shown. `walk`
  // renders in place of `value` while a keyboard walk is in progress; Escape
  // clears it with no commit, matching the reference's own Esc-abandons.
  const keyboardWalkRef = useRef(false)
  const [walk, setWalk] = useState(null)
  const commitWalk = () => {
    if (walk === null) return
    const next = walk
    setWalk(null)
    onChange?.(next)
  }
  // S27: Escape in the select abandons a keyboard walk through the one owner
  // stack, scoped to the select, only while a walk is buffered. Command layer,
  // UNDER a staged property change (edit layer): cancelling that change blurs
  // the select, and the blur already drops the buffered walk.
  const selectRef = useRef(null)
  useEscapeOwner('ribbon-widget-walk', walk !== null, () => { keyboardWalkRef.current = false; setWalk(null) },
    { layer: 'command', scope: selectRef, scoped: true })
  return (
    <label className="ribbon-widget" data-widget={id} title={unavailable ? reason : (title || label)}>
      <span className="ribbon-note">{label}</span>
      <select
        ref={selectRef}
        aria-label={accessibleName(label, unavailable ? reason : '')}
        data-reason-code={unavailable ? (reasonCode(reason) || undefined) : undefined}
        value={walk ?? value}
        disabled={disabled}
        onFocus={() => { keyboardWalkRef.current = false; setWalk(null) }}
        onKeyDown={(event) => {
          if (event.key === 'ArrowUp' || event.key === 'ArrowDown') keyboardWalkRef.current = true
          else if (event.key === 'Enter' && keyboardWalkRef.current) commitWalk()
        }}
        onChange={(event) => {
          if (keyboardWalkRef.current) { setWalk(event.target.value); return }
          onChange?.(event.target.value)
        }}
        onBlur={() => {
          if (keyboardWalkRef.current) commitWalk()
          keyboardWalkRef.current = false
        }}
      >
        {(options.length ? options : [value]).map((opt) => <option key={opt} value={opt}>{opt}</option>)}
      </select>
    </label>
  )
}

export function RibbonCluster({ id, label, kind = 'group', note = null, extra = null, widgets = [], onLabelClick = null, labelTitle = '', children }) {
  const compact = useContext(CompactStudioRibbon)
  const seen = new Set()
  const disabled = []
  const visible = Children.toArray(children).flatMap((child) => {
    if (!compact || !isValidElement(child) || child.type !== RibbonTool) return [child]
    const tool = child.props.tool
    if (tool.disabled) {
      disabled.push(<div key={child.key}>
        {cloneElement(child, { tool: { ...tool, icon: '' } })}
        {tool.reason && <p className="ribbon-tool-reason">{tool.reason}</p>}
      </div>)
      return []
    }
    const studioIcon = studioToolIcon({ ...tool, name: tool.name || tool.id, icon: tool.icon === DEFAULT_TOOL_ICON ? '' : tool.icon })
    const icon = seen.has(studioIcon) ? '' : studioIcon
    if (icon) seen.add(icon)
    return [cloneElement(child, { tool: { ...tool, icon } })]
  })
  const attrs = kind === 'family' ? { 'data-family': id } : { 'data-group': id }
  if (note) attrs['data-note'] = 'true'
  const labelBody = (
    <>
      <span className="ribbon-monogram">{familyMonogram(label)}</span>
      {label}
    </>
  )
  const title = note ? `${label}: ${note}` : (labelTitle || (onLabelClick ? `Open ${label} in the tool rail` : ''))
  return (
    <div className="ribbon-cluster" role="group" aria-label={label} {...attrs}>
      <div className="ribbon-cluster-tools">
        {visible}
        {disabled.length > 0 && <details className="ribbon-disabled-more"><summary>More</summary>{disabled}</details>}
        {/* W4g-4b: a seat's slot (the Clipboard, Script and Properties seats
            the engine consumer portals into) sits ON the tools row, between
            the tools and the widgets. Rendered after the row it was a third
            grid item under the panel label, off the band. */}
        {extra}
        {widgets.length > 0 && (
          <div className="ribbon-widgets">
            {widgets.map((widget) => <RibbonWidget key={widget.id} widget={widget} />)}
          </div>
        )}
      </div>
      {/* The panel label sits on the row under the tools, the reference
          grammar. A family label is a real command (open that family in
          the rail); a fixed group's label is decoration, hidden from
          assistive tech because the group already carries the name. The
          note is the sentence that says why a whole panel is unavailable. */}
      {onLabelClick ? (
        <button
          type="button"
          className="ribbon-cluster-label as-button"
          title={title || `Open ${label} in the tool rail`}
          aria-label={labelTitle || `Open ${label} in the tool rail`}
          onClick={onLabelClick}
        >
          {labelBody}
        </button>
      ) : (
        <span className="ribbon-cluster-label" aria-hidden="true" title={title || undefined}>{labelBody}</span>
      )}
      {note && <span className="ribbon-note">{note}</span>}
    </div>
  )
}

export default function DraftingRibbon({ clusters = [], tab = 'draw', children = null, visiblePanelCount = null, catalogError = null, onRetryCatalog = null }) {
  const list = Array.isArray(clusters) ? clusters : []
  const ref = useRef(null)
  const panelsRef = useRef(null)
  const moreRef = useRef(null)
  const measuredWidthRef = useRef(0)
  const [overflow, setOverflow] = useState(false)
  const [open, setOpen] = useState(false)
  const [compact, setCompact] = useState(false)
  const [drawOpen, setDrawOpen] = useState(false)
  useLayoutEffect(() => {
    setCompact(!!ref.current?.closest('.app[data-studio-shell="cockpit"]:is([data-surface="cad"], [data-surface="solar"])'))
  }, [clusters, children, tab])
  useLayoutEffect(() => { setOpen(false) }, [tab])
  useLayoutEffect(() => {
    const ribbon = ref.current
    const panels = panelsRef.current
    const more = moreRef.current
    if (!ribbon || !panels || !more) return undefined
    // A display:none descendant receives no focus event. Route direct
    // command-cancel focus calls before the browser discards them.
    const focusMethods = new Map()
    const guardFocus = () => {
      panels.querySelectorAll('button, input, select, textarea, [tabindex]').forEach((control) => {
        if (focusMethods.has(control)) return
        const descriptor = Object.getOwnPropertyDescriptor(control, 'focus')
        const focus = control.focus
        focusMethods.set(control, descriptor)
        control.focus = function (options) {
          if (control.closest('.ribbon-cluster[hidden]')) more.focus(options)
          else focus.call(control, options)
        }
      })
    }
    const measure = () => {
      guardFocus()
      if (open) {
        if (ribbon.clientWidth !== measuredWidthRef.current) {
          more.focus()
          setOpen(false)
        }
        return
      }
      measuredWidthRef.current = ribbon.clientWidth
      const groups = [...panels.querySelectorAll('.ribbon-cluster')]
      groups.forEach((group) => { group.hidden = false })
      more.hidden = false
      // Keep catalog recovery on the band, including when tool panels overflow.
      const statusWidth = ribbon.querySelector('.ribbon-catalog-error')?.getBoundingClientRect().width || 0
      const available = ribbon.clientWidth - 4 - statusWidth
      const widths = groups.map((group) => group.getBoundingClientRect().width)
      const total = widths.reduce((sum, width) => sum + width, 0)
      const needsOverflow = visiblePanelCount !== null
        ? groups.length > visiblePanelCount
        : available > 0 && total > available
      let used = 0
      const limit = available - more.getBoundingClientRect().width
      groups.forEach((group, index) => {
        const hide = needsOverflow && (visiblePanelCount !== null ? index >= visiblePanelCount : used + widths[index] > limit)
        if (!hide) used += widths[index]
        if (hide && group.contains(document.activeElement)) more.focus()
        group.hidden = hide
      })
      if (!needsOverflow && document.activeElement === more) panels.querySelector('.ribbon-tool:not(:disabled)')?.focus()
      more.hidden = !needsOverflow
      setOverflow(needsOverflow)
    }
    measure()
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure)
    observer?.observe(ribbon)
    const mutations = new MutationObserver(measure)
    mutations.observe(panels, { childList: true, subtree: true })
    window.addEventListener('resize', measure)
    return () => {
      observer?.disconnect(); mutations.disconnect(); window.removeEventListener('resize', measure)
      focusMethods.forEach((descriptor, control) => {
        if (descriptor) Object.defineProperty(control, 'focus', descriptor)
        else delete control.focus
      })
    }
  }, [clusters, children, tab, visiblePanelCount, open, catalogError])
  useLayoutEffect(() => {
    if (!open) return
    panelsRef.current?.querySelectorAll('.ribbon-cluster').forEach((group) => { group.hidden = false })
    panelsRef.current?.querySelector('.ribbon-tool:not(:disabled)')?.focus()
  }, [open])
  // S27: Escape from inside the ribbon closes the open overflow and hands
  // focus back to More, through the one owner stack (menu layer, scoped to
  // the ribbon as the old toolbar handler was).
  useEscapeOwner('ribbon-overflow', open, () => {
    moreRef.current?.focus()
    setOpen(false)
  }, { layer: 'menu', scope: ref, scoped: true })
  useBandHeight(ref)
  return (
    <div
      ref={ref}
      id="drafting-ribbon"
      className="drafting-ribbon"
      role="toolbar"
      tabIndex={-1}
      aria-label="Drafting tools"
      data-testid="drafting-ribbon"
      data-tab={tab}
      data-collapsed={compact && !drawOpen ? 'true' : undefined}
      data-overflow-open={open ? 'true' : undefined}
      onBlur={(event) => {
        if (open && !event.currentTarget.contains(event.relatedTarget)) setOpen(false)
      }}
    >
      {compact && <button type="button" className="ribbon-draw-toggle" aria-label="Draw" aria-expanded={drawOpen} aria-controls="drafting-ribbon-panels" onClick={() => setDrawOpen((value) => !value)}>{tab === 'solar' ? 'Solar tools' : 'Drafting tools'}</button>}
      {catalogError && (
        <div className="ribbon-catalog-error" role="status">
          <span>Couldn't load tools: {catalogError}</span>
          <button type="button" className="chip-act" onClick={onRetryCatalog}>Retry</button>
        </div>
      )}
      <div
        id="drafting-ribbon-panels"
        className="ribbon-panels"
        ref={panelsRef}
        // Activating an enabled tool from the open overflow closes it, so the form or prompt the tool opens is not
        // left under the overflow. Focus moving between tools fires no click, so keyboard navigation keeps it open;
        // a disabled tool, a widget, a label and More panels itself are not tools and change nothing here. A tool is
        // a RibbonTool, which always carries data-tool: a panel's own controls (Script's Choose script and Run
        // script wear the ribbon-tool class for styling) are not tools, so the feedback they show stays visible.
        onClickCapture={(event) => {
          if (!open) return
          const button = event.target instanceof Element ? event.target.closest('button.ribbon-tool[data-tool]') : null
          if (button && event.currentTarget.contains(button) && !button.disabled) setOpen(false)
        }}
      >
      <CompactStudioRibbon.Provider value={compact}>
      {children}
      {list.length === 0 && !children && !catalogError && (
        // Honest empty: a sentence, never a fabricated cluster.
        <span className="ribbon-empty">No tools for this surface yet.</span>
      )}
      {list.map((cluster) => (
        <RibbonCluster
          key={cluster.id}
          id={cluster.id}
          label={cluster.label}
          kind={cluster.kind}
          note={cluster.note}
          widgets={cluster.widgets || []}
          onLabelClick={cluster.onLabelClick || null}
          labelTitle={cluster.labelTitle || ''}
          extra={cluster.extra || null}
        >
          {(cluster.tools || []).map((tool) => <RibbonTool key={tool.id} tool={tool} />)}
        </RibbonCluster>
      ))}
      </CompactStudioRibbon.Provider>
      </div>
      <button
        ref={moreRef}
        type="button"
        className="ribbon-more"
        hidden={!overflow}
        aria-label="More panels"
        aria-expanded={open}
        aria-controls="drafting-ribbon-panels"
        onClick={() => setOpen((value) => !value)}
      >
        More panels
      </button>
    </div>
  )
}
