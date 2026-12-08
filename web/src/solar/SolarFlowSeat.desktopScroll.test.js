// @vitest-environment node
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

// Film bug 2026-12-07: at 1440x900 the seat (max-height 437px) held a toggle plus a
// content scroller whose own max-height was 453px, so the content's bottom 57px sat
// below the seat's fold and `overscroll-behavior: contain` kept the wheel from ever
// scrolling the seat to it. The saved-design totals table was in the DOM but never
// fully on screen. One scrollbar must own the seat: the seat clips, the content
// flexes into exactly the space left under the toggle and scrolls.
const css = readFileSync(new URL('../site/cockpit.css', import.meta.url), 'utf8')
  .replace(/\r\n/g, '\n')
  .replace(/\/\*[\s\S]*?\*\//g, '')

// Every top-level `@media (min-width: 1024px)` block, with balanced braces.
function desktopBlocks(source) {
  const blocks = []
  for (const match of source.matchAll(/@media \(min-width: 1024px\) \{/g)) {
    let depth = 0
    for (let i = match.index + match[0].length - 1; i < source.length; i++) {
      if (source[i] === '{') depth++
      if (source[i] === '}' && --depth === 0) {
        blocks.push(source.slice(match.index + match[0].length, i))
        break
      }
    }
  }
  return blocks.join('\n')
}

const rule = (block, selector) => {
  const bodies = [...block.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(match => match[1].trim() === selector).map(match => match[2])
  expect(bodies).toHaveLength(1)
  return bodies[0]
}
const declaration = (body, property) => body.match(
  new RegExp(`(?:^|;)\\s*${property}\\s*:\\s*([^;]+)(?:;|$)`))?.[1].trim()

describe('desktop Solar flow seat scrolling', () => {
  const block = desktopBlocks(css)
  const seat = () => rule(block, '.studio-shell .app[data-surface="solar"] .solar-flow-seat')
  const content = () => rule(block, '.studio-shell .app[data-surface="solar"] .solar-flow-seat-content')

  it('keeps the seat bounded and non-scrolling so nothing hides below its fold', () => {
    expect(declaration(seat(), 'max-height')).toBe('calc(100dvh - var(--ck-canvas-top-live) - 156px - 122px)')
    expect(declaration(seat(), 'display')).toBe('flex')
    expect(declaration(seat(), 'flex-direction')).toBe('column')
    expect(declaration(seat(), 'overflow')).toBe('hidden')
    expect(declaration(seat(), 'overflow-y')).toBeUndefined()
  })

  it('lets the content fill the space under the toggle and own the one scrollbar', () => {
    expect(declaration(content(), 'flex')).toBe('1 1 auto')
    expect(declaration(content(), 'min-height')).toBe('0')
    expect(declaration(content(), 'overflow-y')).toBe('auto')
    // A fixed content max-height larger than the seat is what clipped the totals table.
    expect(declaration(content(), 'max-height')).toBeUndefined()
  })
})
