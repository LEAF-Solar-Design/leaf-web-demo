// @vitest-environment node
// Slice 13b (theming tokens): the --leaf-* namespace is aliases ONLY. Every
// --leaf-* declaration in the site stylesheets must be a var() reference to
// a token declared in the very same selector scope (this slice never spans
// scopes), never a re-typed literal. The cockpit inherits --leaf-ink,
// --leaf-warn, --leaf-glass-band, --leaf-glass-panel and --leaf-glass-dock
// from the vendored v1 package instead of aliasing them back.
import { readFileSync } from 'node:fs'
import { describe, it, expect } from 'vitest'

const read = (p) => readFileSync(`${process.cwd()}/${p}`, 'utf8')
const stripComments = (css) => css.replace(/\/\*[\s\S]*?\*\//g, '')

// Every occurrence of `selector { ... }`, brace-depth balanced so a selector
// that recurs (e.g. inside an @media block elsewhere in the file) is
// captured whole rather than cut off at its first nested close-brace.
function declsFor(css, selector) {
  const text = stripComments(css)
  const decls = {}
  let idx = 0
  for (;;) {
    const i = text.indexOf(selector, idx)
    if (i === -1) break
    const j = text.indexOf('{', i)
    if (j === -1) break
    if (!/^\s*$/.test(text.slice(i + selector.length, j))) { idx = i + 1; continue }
    let depth = 1
    let k = j + 1
    while (depth && k < text.length) {
      if (text[k] === '{') depth += 1
      else if (text[k] === '}') depth -= 1
      k += 1
    }
    const body = text.slice(j + 1, k - 1)
    const declRe = /(--[a-zA-Z0-9-]+)\s*:\s*([^;]+);/g
    let m
    while ((m = declRe.exec(body))) decls[m[1]] = m[2].trim()
    idx = k
  }
  return decls
}

function allLeafDecls(css) {
  const text = stripComments(css)
  const out = []
  const declRe = /(--leaf-[a-zA-Z0-9-]+)\s*:\s*([^;]+);/g
  let m
  while ((m = declRe.exec(text))) out.push([m[1], m[2].trim()])
  return out
}

const landing = read('src/site/landing.css')
const cockpit = read('src/site/cockpit.css')

const SCOPES = [
  { file: 'landing.css', css: landing, selector: '.leaf-light' },
  { file: 'landing.css', css: landing, selector: '.stage-root' },
  { file: 'cockpit.css', css: cockpit, selector: '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"])' },
]

it('SSD1-24E light tokens read the v1 Paper roles', () => {
  const light = declsFor(landing, '.leaf-light')
  const roles = {
    '--background': 'var(--leaf-ground)',
    '--foreground': 'var(--leaf-ink)',
    '--card': 'var(--leaf-surface)',
    '--border': 'var(--leaf-line)',
    '--primary': 'var(--leaf-accent-text)',
    '--primary-hover': 'var(--leaf-accent)',
    '--on-accent': 'var(--leaf-surface)',
    '--muted': 'var(--leaf-ink-muted)',
    '--muted-2': 'var(--leaf-ink-muted)',
  }
  for (const [name, value] of Object.entries(roles)) {
    expect(light[name], name).toBe(value)
  }
  expect(light).not.toHaveProperty('--leaf-on-accent')
})

it('SSD1-24E light text and tile boundaries meet WCAG contrast', () => {
  const light = declsFor(landing, '.leaf-light')
  const paper = declsFor(read('src/standard/leaf-standard.css'), '[data-leaf-theme="paper"]')
  const resolve = (value) => {
    if (/^#[0-9a-f]{6}$/i.test(value)) return value
    const ref = value.match(/^var\((--leaf-[\w-]+)\)$/)
    if (ref) {
      expect(paper[ref[1]], ref[1]).toMatch(/^#[0-9a-f]{6}$/i)
      return paper[ref[1]]
    }
    const mix = value.match(/^color-mix\(in srgb, (var\(--leaf-[\w-]+\)) (\d+(?:\.\d+)?)%, (var\(--leaf-[\w-]+\))\)$/)
    expect(mix, value).not.toBeNull()
    const a = resolve(mix[1]).slice(1).match(/../g)
    const b = resolve(mix[3]).slice(1).match(/../g)
    const weight = Number(mix[2]) / 100
    return `#${a.map((channel, index) => Math.round(
      parseInt(channel, 16) * weight + parseInt(b[index], 16) * (1 - weight),
    ).toString(16).padStart(2, '0')).join('')}`
  }
  const luminance = (hex) => {
    const channels = hex.slice(1).match(/../g).map((value) => {
      const srgb = parseInt(value, 16) / 255
      return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4
    })
    return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722
  }
  const contrast = (a, b) => {
    const values = [a, b].map((name) => luminance(resolve(light[`--${name}`]))).sort((x, y) => y - x)
    return (values[0] + 0.05) / (values[1] + 0.05)
  }
  for (const [a, b] of [['foreground', 'background'], ['foreground', 'card'], ['muted', 'card'], ['primary', 'card'], ['on-accent', 'primary'], ['on-accent', 'primary-hover']]) {
    expect(contrast(a, b), `${a}/${b}`).toBeGreaterThanOrEqual(4.5)
  }
  expect(contrast('muted', 'card')).toBeGreaterThanOrEqual(3)
  expect(contrast('border', 'card')).toBeLessThan(3)
})

it('cockpit accent backgrounds use dark text from the vendored v1 root', () => {
  const root = declsFor(read('src/standard/leaf-standard.css'), ':root')
  expect(root['--leaf-on-accent']).toBe('#050706')
  expect(root['--leaf-accent']).toBe('#28d66f')
  expect(root['--leaf-accent-hover']).toBe('#3edb7e')

  const luminance = (hex) => {
    const channels = hex.slice(1).match(/../g).map((value) => {
      const srgb = parseInt(value, 16) / 255
      return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4
    })
    return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722
  }
  const contrast = (a, b) => {
    const values = [a, b].map(luminance).sort((x, y) => y - x)
    return (values[0] + 0.05) / (values[1] + 0.05)
  }
  expect(contrast(root['--leaf-on-accent'], root['--leaf-accent'])).toBeGreaterThanOrEqual(4.5)
  expect(contrast(root['--leaf-on-accent'], root['--leaf-accent-hover'])).toBeGreaterThanOrEqual(4.5)

  for (const [css, selector] of [
    [cockpit, '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"])'],
    [read('src/site/studioShell.css'), '.studio-shell .app[data-studio-shell="cockpit"][data-surface]'],
  ]) {
    const decls = declsFor(css, selector)
    expect(decls['--primary-hover'], selector).toBe('var(--leaf-accent-hover)')
    expect(decls['--on-accent'], selector).toBe('var(--leaf-on-accent)')
  }

  for (const [file, css] of [['cockpit.css', cockpit], ['studioShell.css', read('src/site/studioShell.css')]]) {
    const text = stripComments(css)
    expect(text, `${file} must inherit --leaf-on-accent`).not.toMatch(/--leaf-on-accent\s*:/)
    for (const [, selector, body] of text.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
      if (!/(?:^|;)\s*background\s*:\s*var\(--ck-(?:active|cmd)\)\s*(?:;|$)/.test(body)) continue
      const context = `${file} ${selector.trim()}`
      const colors = [...body.matchAll(/(?:^|;)\s*color\s*:\s*([^;]+)/g)].map((match) => match[1].trim())
      // Accent dots without a color declaration carry no text and are out of scope.
      if (colors.length === 0) continue
      for (const color of colors) {
        expect(color, context).not.toMatch(/#fff\b|rgba\(\s*255\s*,\s*255\s*,\s*255\b/i)
        if (color === 'var(--leaf-on-accent)') continue
        expect(color, `${context} must use --leaf-on-accent or a dark literal`).toMatch(/^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i)
        const hex = color.length === 4 ? `#${[...color.slice(1)].map((channel) => channel.repeat(2)).join('')}` : color
        expect(luminance(hex), context).toBeLessThan(luminance(root['--leaf-accent']))
        expect(contrast(hex, root['--leaf-accent']), context).toBeGreaterThanOrEqual(4.5)
      }
    }
  }
})

it('shell declarations use v1 roles instead of the mapped old cockpit palette', () => {
  const oldHex = /#(?:fff|ffffff|e6e6e6|d8d8d8|d4d4d4|d0d0d0|cfcfcf|9a9a9a|bdbdbd|8a8a8a|7a7a7a|6a6a6a|4a4a4a|444|424242|3f3f3f|3a3a3a|383838|2e2e2e|323232|2a2a2a|5a5a5a|2aa3de|1390cc|0b1a22|8fbf9f|c9a86a|d9a441|e24947)\b/i
  const oldRgba = /rgba\(\s*240\s*,\s*242\s*,\s*240\s*,\s*0?\.72\s*\)/i
  const palettes = [
    ['cockpit.css', cockpit, '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"])'],
    ['studioShell.css', read('src/site/studioShell.css'), '.studio-shell .app[data-studio-shell="cockpit"][data-surface]'],
  ]
  for (const [file, css, paletteSelector] of palettes) {
    const rules = [...stripComments(css).matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    expect(rules.length, file).toBeGreaterThan(0)
    for (const [, selector, body] of rules) {
      const palette = selector.trim() === paletteSelector && /--ck-font\s*:/.test(body)
      for (const [, property, value] of body.matchAll(/(?:^|;)\s*([\w-]+)\s*:\s*([^;]+)(?=;|$)/g)) {
        // Only the two original palette blocks may retain literal definitions.
        if (palette && property.startsWith('--')) continue
        if (/^(?:box-shadow|text-shadow)$/i.test(property) || /\b[\w-]*gradient\s*\(/i.test(value)) continue
        const context = `${file} ${selector.trim()} ${property}: ${value.trim()}`
        expect(value, context).not.toMatch(oldHex)
        expect(value, context).not.toMatch(oldRgba)
      }
    }
  }
})

it('shell palette declares every non-viewer paper color using Stage roles and tints', () => {
  const paper = declsFor(read('src/styles.css'), ':root')
  const shell = declsFor(read('src/site/studioShell.css'), '.studio-shell .app[data-studio-shell="cockpit"][data-surface]')
  const paperColors = Object.entries(paper).filter(([name, value]) =>
    !name.startsWith('--cv-') && /#[0-9a-f]{3,8}\b|\brgba?\(|\b[\w-]*gradient\s*\(/i.test(value),
  )
  expect(paperColors.length).toBeGreaterThan(0)
  for (const [name] of paperColors) {
    expect(shell, `${name} must be declared in the shell palette`).toHaveProperty(name)
  }
  for (const name of [
    '--card-grad', '--muted-2', '--status-success', '--status-warning', '--status-danger', '--status-info',
    '--bar-well', '--bar-chip', '--bar-focus-ring', '--keycap', '--hairline', '--rail', '--input',
    '--accent-tint', '--accent-tint-hover', '--warn-tint', '--danger-tint', '--sheet', '--code-bg',
    '--grid-line', '--rule-strong', '--hover-tint', '--hover-tint-strong', '--shadow-pop',
    '--well', '--well-border', '--well-chip', '--well-text', '--well-dim', '--well-faint',
    '--well-accent', '--well-accent-tint',
  ]) {
    expect(shell, `${name} must be declared in the shell palette`).toHaveProperty(name)
    expect(shell[name], `${name} must use a Stage role or tint`).not.toMatch(/#[0-9a-f]{3,8}\b/i)
  }
})

it('shell palette re-declares root aliases that reference shell tokens', () => {
  const paper = declsFor(read('src/styles.css'), ':root')
  const selector = '.studio-shell .app[data-studio-shell="cockpit"][data-surface]'
  const palette = [...stripComments(read('src/site/studioShell.css')).matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .find(([, selectors, body]) => selectors.trim() === selector && /--ck-font\s*:/.test(body))
  expect(palette).toBeDefined()
  expect(palette[2]).toMatch(/(?:^|;)\s*color\s*:\s*var\(--ck-ink\)\s*;/)
  const shell = declsFor(palette[0], selector)
  const aliases = Object.entries(paper).filter(([, value]) =>
    [...value.matchAll(/var\(\s*(--[a-zA-Z0-9-]+)/g)].some(([, target]) => target in shell),
  )
  expect(aliases.length).toBeGreaterThan(0)
  for (const [name] of aliases) {
    expect(shell, `${name} must be re-declared in the shell palette`).toHaveProperty(name)
  }
})

it('SSD1-24E light hover text', () => {
  const css = stripComments(read('src/site/landing.css'))
  const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
  const scope = '.studio-ground-board[data-ground="browser"][data-board-theme="light"]'
  for (const action of ['.ground-row-action:hover *', '.ground-theme-toggle:hover *']) {
    expect(rules.some(([, selectors, declarations]) =>
      selectors.split(',').some((selector) => selector.trim() === `${scope} ${action}`)
      && /(?:^|;)\s*color\s*:\s*var\(--leaf-on-accent\)\s*;/.test(declarations),
    ), action).toBe(true)
  }
})

describe('the --leaf-* token namespace is alias-only (slice 13b)', () => {
  it('inherits cockpit ink and warning roles from the vendored v1 root', () => {
    const root = declsFor(read('src/standard/leaf-standard.css'), ':root')
    for (const [css, selector] of [
      [cockpit, '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"])'],
      [read('src/site/studioShell.css'), '.studio-shell .app[data-studio-shell="cockpit"][data-surface]'],
    ]) {
      const decls = declsFor(css, selector)
      for (const role of ['ink', 'warn', 'glass-band', 'glass-panel', 'glass-dock']) {
        expect(root).toHaveProperty(`--leaf-${role}`)
        expect(decls).not.toHaveProperty(`--leaf-${role}`)
        expect(decls[`--ck-${role}`]).toBe(`var(--leaf-${role})`)
      }
    }
  })

  it('has no custom property cycles through plain var() references in the same scope', () => {
    const scopes = [
      ...SCOPES,
      { file: 'cockpit.css', css: cockpit, selector: '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"])' },
      { file: 'studioShell.css', css: read('src/site/studioShell.css'), selector: '.studio-shell .app[data-studio-shell="cockpit"][data-surface]' },
    ]
    for (const { file, css, selector } of scopes) {
      const decls = declsFor(css, selector)
      const references = Object.fromEntries(Object.entries(decls).map(([name, value]) => [
        name, [...value.matchAll(/var\(\s*(--[a-zA-Z0-9-]+)\s*\)/g)].map((match) => match[1]),
      ]))
      for (const name of Object.keys(decls)) {
        const pending = [...references[name]]
        const visited = new Set()
        while (pending.length) {
          const target = pending.pop()
          expect(target, `${file} ${selector}: ${name} reaches itself`).not.toBe(name)
          if (visited.has(target) || !(target in references)) continue
          visited.add(target)
          pending.push(...references[target])
        }
      }
    }
  })

  it('declares no --leaf-* literal colour or length, only var() references', () => {
    const literalRe = /#[0-9a-fA-F]{3,8}\b|\b\d+(\.\d+)?(px|em|rem|vh|vw|%)\b|rgba?\(|hsla?\(/
    for (const [file, css] of [['landing.css', landing], ['cockpit.css', cockpit]]) {
      for (const [name, value] of allLeafDecls(css)) {
        expect(value.startsWith('var('), `${file} ${name}: "${value}" is not a var() reference`).toBe(true)
        expect(literalRe.test(value), `${file} ${name}: "${value}" carries a literal value`).toBe(false)
      }
    }
  })

  it('resolves every --leaf-* alias to a token declared in its own scope', () => {
    for (const { file, css, selector } of SCOPES) {
      const decls = declsFor(css, selector)
      const leafNames = Object.keys(decls).filter((k) => k.startsWith('--leaf-'))
      expect(leafNames.length, `${file} ${selector}: no --leaf-* declarations found`).toBeGreaterThan(0)
      for (const name of leafNames) {
        const value = decls[name]
        const ref = value.match(/^var\((--[a-zA-Z0-9-]+)\)$/)
        expect(ref, `${file} ${selector} ${name}: "${value}" is not a plain var() reference`).not.toBeNull()
        const target = ref[1]
        expect(target in decls, `${file} ${selector} ${name} -> ${target}: target not declared in this scope`).toBe(true)
      }
    }
  })
})
