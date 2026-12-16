#!/usr/bin/env node
// Advisory contrast measurement for Full Studio (Standard A11-07).
// Checks rendered contrast for every visible text node (>= 4.5:1) and
// focusable UI control (>= 3.0:1) across Home, project workspace with a
// drawing open, conversation panel, and Builds rail in the default theme.
//
// Advisory only: writes JSON to an output path outside the repo, prints a
// grouped summary, and exits 0 even when findings exist.
//
// Usage:
//   node web/scripts/check-contrast.mjs /tmp/fsf-contrast.json
//   npm --prefix web run check:contrast -- /tmp/fsf-contrast.json

import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import net from 'node:net'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from '@playwright/test'
import { PNG } from 'pngjs'
import { startPreviewServer } from './next-runtime.mjs'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const WEB_ROOT = path.resolve(HERE, '..')
const REPO_ROOT = path.resolve(WEB_ROOT, '..')

const TEXT_THRESHOLD = 4.5
const CONTROL_THRESHOLD = 3.0
const VIEWPORT = { width: 1440, height: 900 }

const FULL_REWORK_FILES = new Set([
  'tokens.css',
  'cockpit.css',
  'styles.css',
  'landing.css',
])

const SERVICE_SELECTOR = '11111111-1111-4111-8111-111111111111'
const DEMO_ORG_ID = '22222222-2222-4222-8222-222222222222'
const DEMO_PROJ_ID = '33333333-3333-4333-8333-333333333333'
const DEMO_DWG_ID = '44444444-4444-4444-8444-444444444444'
const DEMO_VER_ID = '55555555-5555-4555-8555-555555555555'
const DEMO_INTAKE_SHA = 'a'.repeat(64)

function parseCliArgs(argv) {
  let outPath = null
  let port = null
  let preferDev = false
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--out' || arg === '-o') {
      outPath = argv[++i]
    } else if (arg.startsWith('--out=')) {
      outPath = arg.slice('--out='.length)
    } else if (arg === '--port') {
      port = Number(argv[++i])
    } else if (arg.startsWith('--port=')) {
      port = Number(arg.slice('--port='.length))
    } else if (arg === '--prefer-dev') {
      preferDev = true
    } else if (arg === '--help' || arg === '-h') {
      printUsage()
      process.exit(0)
    } else if (!arg.startsWith('-') && !outPath) {
      outPath = arg
    } else {
      console.error(`Unknown argument: ${arg}`)
      printUsage()
      process.exit(2)
    }
  }
  if (!outPath) {
    console.error('Error: missing required output JSON path outside the repo.')
    printUsage()
    process.exit(2)
  }
  const resolvedOut = path.resolve(process.cwd(), outPath)
  const rel = path.relative(REPO_ROOT, resolvedOut)
  if (!rel.startsWith('..') && !path.isAbsolute(rel)) {
    console.error(`Error: output path must be outside the repo (${REPO_ROOT}), got ${resolvedOut}`)
    process.exit(2)
  }
  if (port !== null && (!Number.isInteger(port) || port < 1 || port > 65535)) {
    console.error(`Error: invalid --port value: ${port}`)
    process.exit(2)
  }
  return { outPath: resolvedOut, port, preferDev }
}

function printUsage() {
  console.log('Usage: node web/scripts/check-contrast.mjs <output-json-path> [--port <n>] [--prefer-dev]')
  console.log('  <output-json-path> must resolve outside the repository root.')
}

function findFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer()
    srv.unref()
    srv.on('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address()
      const chosen = typeof addr === 'object' && addr ? addr.port : 5195
      srv.close(() => resolve(chosen))
    })
  })
}

async function waitForHttp(url, timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs
  let lastError = null
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url, { redirect: 'manual' })
      if (res.status >= 200 && res.status < 500) return
      lastError = new Error(`HTTP ${res.status}`)
    } catch (err) {
      lastError = err
    }
    await new Promise((r) => setTimeout(r, 250))
  }
  throw new Error(`Timed out waiting for ${url}: ${lastError?.message || 'no response'}`)
}

async function startStudioServer({ port, preferDev }) {
  const distDir = path.join(WEB_ROOT, 'dist')
  const hasBuild = existsSync(path.join(distDir, 'index.html'))
  const agentsMdPath = path.join(WEB_ROOT, 'AGENTS.md')
  const agentsMdExisted = existsSync(agentsMdPath)

  if (hasBuild && !preferDev) {
    const server = startPreviewServer({
      distDir,
      port,
      host: '127.0.0.1',
      label: 'Full Studio contrast preview',
    })
    const baseUrl = `http://127.0.0.1:${port}`
    await waitForHttp(baseUrl, 15_000)
    return {
      mode: 'preview',
      baseUrl,
      stop: () => new Promise((resolve) => server.close(() => resolve())),
    }
  }

  const devScript = path.join(HERE, 'next-dev.mjs')
  const child = spawn(process.execPath, [devScript, '--port', String(port)], {
    cwd: WEB_ROOT,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env },
  })
  let stderrTail = ''
  child.stderr.on('data', (chunk) => {
    stderrTail = (stderrTail + chunk.toString()).slice(-4000)
  })
  const baseUrl = `http://localhost:${port}`
  try {
    await waitForHttp(baseUrl, 90_000)
  } catch (err) {
    child.kill('SIGTERM')
    throw new Error(`${err.message}\n${stderrTail}`)
  }

  return {
    mode: 'dev',
    baseUrl,
    stop: async () => {
      if (child.exitCode === null) {
        child.kill('SIGTERM')
        await new Promise((resolve) => {
          const timer = setTimeout(() => {
            try { child.kill('SIGKILL') } catch { /* ignore */ }
            resolve()
          }, 4000)
          child.once('exit', () => {
            clearTimeout(timer)
            resolve()
          })
        })
      }
      if (!agentsMdExisted && existsSync(agentsMdPath)) {
        rmSync(agentsMdPath, { force: true })
      }
    },
  }
}

// ---------------------------------------------------------------------------
// Source CSS indexer (maps matched CSSStyleRules back to web/src/**/*.css)
// ---------------------------------------------------------------------------

function walkCssFiles(dir, out = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) walkCssFiles(full, out)
    else if (entry.isFile() && entry.name.endsWith('.css')) out.push(full)
  }
  return out
}

function stripCssCommentsPreserveLines(css) {
  let out = ''
  let i = 0
  let inStr = null
  while (i < css.length) {
    const ch = css[i]
    if (inStr) {
      out += ch
      if (ch === '\\' && i + 1 < css.length) {
        out += css[i + 1]
        i += 2
        continue
      }
      if (ch === inStr) inStr = null
      i += 1
      continue
    }
    if (ch === '"' || ch === "'") {
      inStr = ch
      out += ch
      i += 1
      continue
    }
    if (ch === '/' && css[i + 1] === '*') {
      const end = css.indexOf('*/', i + 2)
      const stop = end === -1 ? css.length : end + 2
      const slice = css.slice(i, stop)
      out += slice.replace(/[^\n]/g, ' ')
      i = stop
      continue
    }
    out += ch
    i += 1
  }
  return out
}

function splitTopLevel(text, delimiter) {
  const parts = []
  let start = 0
  let paren = 0
  let bracket = 0
  let inStr = null
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i]
    if (inStr) {
      if (ch === '\\') { i += 1; continue }
      if (ch === inStr) inStr = null
      continue
    }
    if (ch === '"' || ch === "'") { inStr = ch; continue }
    if (ch === '(') paren += 1
    else if (ch === ')') paren = Math.max(0, paren - 1)
    else if (ch === '[') bracket += 1
    else if (ch === ']') bracket = Math.max(0, bracket - 1)
    else if (ch === delimiter && paren === 0 && bracket === 0) {
      parts.push(text.slice(start, i))
      start = i + 1
    }
  }
  parts.push(text.slice(start))
  return parts
}

function normalizeSelector(selector) {
  return String(selector || '')
    .replace(/\s+/g, ' ')
    .replace(/\s*([>+~,])\s*/g, '$1')
    .replace(/\(\s+/g, '(')
    .replace(/\s+\)/g, ')')
    .replace(/\[\s+/g, '[')
    .replace(/\s+\]/g, ']')
    .replace(/\s*=\s*/g, '=')
    .replace(/"([^"\\]*)"/g, "'$1'")
    .trim()
}

function normalizeValue(val) {
  return String(val || '').replace(/\s+/g, ' ').trim().toLowerCase()
}

function parseDeclarations(blockText) {
  const decls = new Map()
  for (const part of splitTopLevel(blockText, ';')) {
    const idx = part.indexOf(':')
    if (idx === -1) continue
    const prop = part.slice(0, idx).trim().toLowerCase()
    const val = part.slice(idx + 1).trim()
    if (prop && val) decls.set(prop, val)
  }
  return decls
}

function indexCssSource(srcDir) {
  const files = walkCssFiles(srcDir).sort()
  const rulesByNormSelector = new Map()
  const tokensByName = new Map()

  function addRule(entry) {
    const list = rulesByNormSelector.get(entry.normalizedSelector) || []
    list.push(entry)
    rulesByNormSelector.set(entry.normalizedSelector, list)
  }

  for (const absFile of files) {
    const relFile = path.relative(REPO_ROOT, absFile).split(path.sep).join('/')
    const raw = readFileSync(absFile, 'utf8')
    const clean = stripCssCommentsPreserveLines(raw)

    // Precompute newline indices for fast 1-based line lookup
    const lineStarts = [0]
    for (let i = 0; i < clean.length; i += 1) {
      if (clean[i] === '\n') lineStarts.push(i + 1)
    }
    const lineOf = (offset) => {
      let lo = 0
      let hi = lineStarts.length - 1
      while (lo <= hi) {
        const mid = (lo + hi) >> 1
        if (lineStarts[mid] <= offset) lo = mid + 1
        else hi = mid - 1
      }
      return hi + 1
    }

    function parseChunk(text, baseOffset) {
      let i = 0
      const len = text.length
      while (i < len) {
        while (i < len && /[\s;]/.test(text[i])) i += 1
        if (i >= len) break
        const headerStart = i
        let inStr = null
        let brace = -1
        let semi = -1
        let paren = 0
        while (i < len) {
          const ch = text[i]
          if (inStr) {
            if (ch === '\\') { i += 2; continue }
            if (ch === inStr) inStr = null
            i += 1
            continue
          }
          if (ch === '"' || ch === "'") { inStr = ch; i += 1; continue }
          if (ch === '(') paren += 1
          else if (ch === ')') paren = Math.max(0, paren - 1)
          else if (ch === ';' && paren === 0) { semi = i; i += 1; break }
          else if (ch === '{' && paren === 0) { brace = i; i += 1; break }
          i += 1
        }
        if (semi !== -1 || brace === -1) continue

        // Find matching closing brace
        let depth = 1
        const bodyStart = i
        while (i < len && depth > 0) {
          const ch = text[i]
          if (inStr) {
            if (ch === '\\') { i += 2; continue }
            if (ch === inStr) inStr = null
            i += 1
            continue
          }
          if (ch === '"' || ch === "'") { inStr = ch; i += 1; continue }
          if (ch === '{') depth += 1
          else if (ch === '}') depth -= 1
          i += 1
        }
        const bodyEnd = depth === 0 ? i - 1 : i
        const header = text.slice(headerStart, brace).trim()
        const body = text.slice(bodyStart, bodyEnd)
        const line = lineOf(baseOffset + headerStart)

        if (!header) continue
        if (header.startsWith('@')) {
          const atName = header.slice(1).split(/[\s(]/)[0].toLowerCase()
          if (atName === 'media' || atName === 'supports' || atName === 'layer' || atName === 'container' || atName === 'scope') {
            parseChunk(body, baseOffset + bodyStart)
          }
          continue
        }

        const decls = parseDeclarations(body)
        for (const [prop, val] of decls.entries()) {
          if (prop.startsWith('--')) {
            const list = tokensByName.get(prop) || []
            list.push({ file: relFile, line, selector: header.replace(/\s+/g, ' ').trim(), value: val })
            tokensByName.set(prop, list)
          }
        }
        for (const selRaw of splitTopLevel(header, ',')) {
          const selector = selRaw.replace(/\s+/g, ' ').trim()
          if (!selector) continue
          addRule({
            file: relFile,
            line,
            selector,
            normalizedSelector: normalizeSelector(selector),
            declarations: decls,
          })
        }
      }
    }

    parseChunk(clean, 0)
  }

  return { rulesByNormSelector, tokensByName, fileCount: files.length }
}

function propMatchesDeclaration(prop, decls) {
  if (decls.has(prop)) return prop
  if (prop === 'background-color' && decls.has('background')) return 'background'
  if (prop === 'background-image' && decls.has('background')) return 'background'
  if (prop.startsWith('border-') && prop.endsWith('-color')) {
    if (decls.has('border-color')) return 'border-color'
    if (decls.has('border')) return 'border'
    const side = prop.replace('-color', '')
    if (decls.has(side)) return side
  }
  return null
}

function resolveCssSource(cssRuleInfo, cssIndex) {
  if (!cssRuleInfo) return null
  if (cssRuleInfo.inline) {
    return {
      file: '<inline-style>',
      line: null,
      rule: cssRuleInfo.selector || 'style=""',
      property: cssRuleInfo.property,
      value: cssRuleInfo.value,
      ownership: 'inline',
    }
  }
  const norm = normalizeSelector(cssRuleInfo.selector)
  const candidates = cssIndex.rulesByNormSelector.get(norm) || []
  const matching = []
  for (const cand of candidates) {
    const matchedProp = propMatchesDeclaration(cssRuleInfo.property, cand.declarations)
    if (!matchedProp) continue
    matching.push({ cand, matchedProp, rawValue: cand.declarations.get(matchedProp) })
  }
  let chosen = null
  if (matching.length === 1) {
    chosen = matching[0]
  } else if (matching.length > 1) {
    const wantedVal = normalizeValue(cssRuleInfo.value)
    chosen = matching.find((m) => normalizeValue(m.rawValue) === wantedVal)
      || matching.find((m) => wantedVal && normalizeValue(m.rawValue).includes(wantedVal))
      || matching[matching.length - 1]
  } else if (candidates.length > 0) {
    // Fallback if shorthand or custom property changed syntax
    const last = candidates[candidates.length - 1]
    chosen = { cand: last, matchedProp: cssRuleInfo.property, rawValue: cssRuleInfo.value }
  }
  if (!chosen) {
    return {
      file: '<unmapped>',
      line: null,
      rule: cssRuleInfo.selector,
      property: cssRuleInfo.property,
      value: cssRuleInfo.value,
      ownership: 'unmapped',
    }
  }
  const tokens = []
  const varMatches = String(chosen.rawValue || '').matchAll(/var\(\s*(--[a-zA-Z0-9-_]+)/g)
  for (const m of varMatches) {
    const defs = cssIndex.tokensByName.get(m[1]) || []
    tokens.push({
      name: m[1],
      definedIn: [...new Set(defs.map((d) => d.file))],
    })
  }
  return {
    file: chosen.cand.file,
    line: chosen.cand.line,
    rule: chosen.cand.selector,
    property: chosen.matchedProp,
    value: chosen.rawValue,
    ownership: classifyOwnership(chosen.cand.file),
    ...(tokens.length ? { tokens } : {}),
  }
}

function classifyOwnership(filePath) {
  if (!filePath || filePath === '<unmapped>') return 'unmapped'
  if (filePath === '<inline-style>') return 'inline'
  const base = path.basename(filePath)
  if (FULL_REWORK_FILES.has(base)) return 'full-rework'
  return 'panel'
}

// ---------------------------------------------------------------------------
// WCAG 2.1 Color Math & Pixel Sampling
// ---------------------------------------------------------------------------

function clampByte(n) {
  return Math.max(0, Math.min(255, Math.round(n)))
}

function toHex({ r, g, b }) {
  return '#' + [r, g, b].map((v) => clampByte(v).toString(16).padStart(2, '0')).join('')
}

function compositeOver(fg, bg) {
  const fa = fg.a ?? 1
  const ba = bg.a ?? 1
  const outA = fa + ba * (1 - fa)
  if (outA <= 0) return { r: 0, g: 0, b: 0, a: 0 }
  return {
    r: (fg.r * fa + bg.r * ba * (1 - fa)) / outA,
    g: (fg.g * fa + bg.g * ba * (1 - fa)) / outA,
    b: (fg.b * fa + bg.b * ba * (1 - fa)) / outA,
    a: outA,
  }
}

function srgbLinear(c8) {
  const c = clampByte(c8) / 255
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function relativeLuminance(rgb) {
  return 0.2126 * srgbLinear(rgb.r) + 0.7152 * srgbLinear(rgb.g) + 0.0722 * srgbLinear(rgb.b)
}

function contrastRatio(c1, c2) {
  const l1 = relativeLuminance(c1)
  const l2 = relativeLuminance(c2)
  const hi = Math.max(l1, l2)
  const lo = Math.min(l1, l2)
  return (hi + 0.05) / (lo + 0.05)
}

function colorDist(a, b) {
  const dr = a.r - b.r
  const dg = a.g - b.g
  const db = a.b - b.b
  return Math.sqrt(dr * dr + dg * dg + db * db)
}

function medianChannel(values) {
  values.sort((a, b) => a - b)
  const mid = values.length >> 1
  return values.length % 2 === 1 ? values[mid] : Math.round((values[mid - 1] + values[mid]) / 2)
}

function sampleBoxPixels(png, rect, excludeRgb = null) {
  const x0 = Math.max(0, Math.floor(rect.x))
  const y0 = Math.max(0, Math.floor(rect.y))
  const x1 = Math.min(png.width - 1, Math.ceil(rect.x + rect.width) - 1)
  const y1 = Math.min(png.height - 1, Math.ceil(rect.y + rect.height) - 1)
  if (x1 < x0 || y1 < y0) return null

  const w = x1 - x0 + 1
  const h = y1 - y0 + 1
  const stepX = Math.max(1, Math.floor(w / 24))
  const stepY = Math.max(1, Math.floor(h / 16))
  const rs = []
  const gs = []
  const bs = []
  const allRs = []
  const allGs = []
  const allBs = []

  for (let y = y0; y <= y1; y += stepY) {
    for (let x = x0; x <= x1; x += stepX) {
      const idx = (y * png.width + x) << 2
      const r = png.data[idx]
      const g = png.data[idx + 1]
      const b = png.data[idx + 2]
      allRs.push(r)
      allGs.push(g)
      allBs.push(b)
      if (!excludeRgb || colorDist({ r, g, b }, excludeRgb) > 36) {
        rs.push(r)
        gs.push(g)
        bs.push(b)
      }
    }
  }
  if (rs.length >= 3) {
    return { r: medianChannel(rs), g: medianChannel(gs), b: medianChannel(bs), a: 1 }
  }
  if (allRs.length > 0) {
    return { r: medianChannel(allRs), g: medianChannel(allGs), b: medianChannel(allBs), a: 1 }
  }
  return null
}

function sampleOuterRingPixels(png, rect) {
  const x0 = Math.max(0, Math.floor(rect.x) - 2)
  const y0 = Math.max(0, Math.floor(rect.y) - 2)
  const x1 = Math.min(png.width - 1, Math.ceil(rect.x + rect.width) + 1)
  const y1 = Math.min(png.height - 1, Math.ceil(rect.y + rect.height) + 1)
  const ix0 = Math.floor(rect.x)
  const iy0 = Math.floor(rect.y)
  const ix1 = Math.ceil(rect.x + rect.width) - 1
  const iy1 = Math.ceil(rect.y + rect.height) - 1
  if (x1 < x0 || y1 < y0) return null

  const rs = []
  const gs = []
  const bs = []
  const stepX = Math.max(1, Math.floor((x1 - x0 + 1) / 28))
  const stepY = Math.max(1, Math.floor((y1 - y0 + 1) / 20))
  const pushPx = (x, y) => {
    const idx = (y * png.width + x) << 2
    rs.push(png.data[idx])
    gs.push(png.data[idx + 1])
    bs.push(png.data[idx + 2])
  }

  for (let x = x0; x <= x1; x += stepX) {
    if (y0 < iy0) pushPx(x, y0)
    if (y1 > iy1) pushPx(x, y1)
  }
  for (let y = y0; y <= y1; y += stepY) {
    if (x0 < ix0) pushPx(x0, y)
    if (x1 > ix1) pushPx(x1, y)
  }
  if (!rs.length) return null
  return { r: medianChannel(rs), g: medianChannel(gs), b: medianChannel(bs), a: 1 }
}

// ---------------------------------------------------------------------------
// Browser-side DOM collection & CSS cascade attribution
// ---------------------------------------------------------------------------

function collectPageCandidates() {
  const vw = window.innerWidth
  const vh = window.innerHeight

  // 1x1 canvas color resolver for any CSS Color 4 format (oklch, color-mix, etc.)
  const resolverCanvas = document.createElement('canvas')
  resolverCanvas.width = 1
  resolverCanvas.height = 1
  const resolverCtx = resolverCanvas.getContext('2d', { willReadFrequently: true })
  const colorCache = new Map()

  function parseColor(raw) {
    if (!raw || raw === 'transparent' || raw === 'none') return { r: 0, g: 0, b: 0, a: 0 }
    if (colorCache.has(raw)) return colorCache.get(raw)
    const m = /^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)$/i.exec(raw)
    if (m) {
      let a = 1
      if (m[4] !== undefined) {
        a = m[4].endsWith('%') ? parseFloat(m[4]) / 100 : parseFloat(m[4])
      }
      const parsed = { r: Number(m[1]), g: Number(m[2]), b: Number(m[3]), a: Number.isFinite(a) ? a : 1 }
      colorCache.set(raw, parsed)
      return parsed
    }
    try {
      resolverCtx.clearRect(0, 0, 1, 1)
      resolverCtx.fillStyle = 'rgba(0,0,0,0)'
      resolverCtx.fillStyle = raw
      resolverCtx.fillRect(0, 0, 1, 1)
      const [r, g, b, a8] = resolverCtx.getImageData(0, 0, 1, 1).data
      const parsed = { r, g, b, a: a8 / 255 }
      colorCache.set(raw, parsed)
      return parsed
    } catch {
      const fallback = { r: 0, g: 0, b: 0, a: 0 }
      colorCache.set(raw, fallback)
      return fallback
    }
  }

  function composite(fg, bg) {
    const outA = fg.a + bg.a * (1 - fg.a)
    if (outA <= 0) return { r: 0, g: 0, b: 0, a: 0 }
    return {
      r: (fg.r * fg.a + bg.r * bg.a * (1 - fg.a)) / outA,
      g: (fg.g * fg.a + bg.g * bg.a * (1 - fg.a)) / outA,
      b: (fg.b * fg.a + bg.b * bg.a * (1 - fg.a)) / outA,
      a: outA,
    }
  }

  // Collect all active CSSStyleRules in cascade order
  const styleRules = []
  let ruleOrder = 0
  function visitRuleList(rules) {
    if (!rules) return
    for (const rule of rules) {
      if (rule.type === CSSRule.STYLE_RULE) {
        const style = rule.style
        const props = {}
        for (const p of ['color', 'background-color', 'background', 'background-image', 'border-color', 'border-top-color', 'border', 'stroke', 'fill', 'outline-color']) {
          const val = style.getPropertyValue(p)
          if (val) {
            props[p] = { value: val.trim(), important: style.getPropertyPriority(p) === 'important' }
          }
        }
        if (Object.keys(props).length > 0) {
          styleRules.push({ selectorText: rule.selectorText, props, order: ruleOrder++ })
        }
      } else if (rule.type === CSSRule.MEDIA_RULE) {
        try {
          if (window.matchMedia(rule.conditionText).matches) visitRuleList(rule.cssRules)
        } catch { /* ignore unsupported media */ }
      } else if (rule.cssRules) {
        visitRuleList(rule.cssRules)
      }
    }
  }
  for (const sheet of document.styleSheets) {
    try { visitRuleList(sheet.cssRules) } catch { /* cross-origin sheet */ }
  }

  function splitSelectors(selectorText) {
    const out = []
    let start = 0
    let paren = 0
    let bracket = 0
    for (let i = 0; i < selectorText.length; i += 1) {
      const ch = selectorText[i]
      if (ch === '(') paren += 1
      else if (ch === ')') paren = Math.max(0, paren - 1)
      else if (ch === '[') bracket += 1
      else if (ch === ']') bracket = Math.max(0, bracket - 1)
      else if (ch === ',' && paren === 0 && bracket === 0) {
        out.push(selectorText.slice(start, i).trim())
        start = i + 1
      }
    }
    out.push(selectorText.slice(start).trim())
    return out.filter(Boolean)
  }

  function specificity(sel) {
    const clean = sel.replace(/:where\([^)]*\)/g, '').replace(/"[^"]*"|'[^']*'/g, '')
    const ids = (clean.match(/#[a-zA-Z0-9_-]+/g) || []).length
    const attrs = (clean.match(/\[[^\]]+\]/g) || []).length
    const classes = (clean.match(/\.[a-zA-Z0-9_-]+/g) || []).length
    const pseudoClasses = (clean.match(/(?<!:):[a-zA-Z-]+/g) || []).filter((p) => !/^:(where|not|is|has)$/.test(p)).length
    const stripped = clean
      .replace(/#[a-zA-Z0-9_-]+/g, ' ')
      .replace(/\.[a-zA-Z0-9_-]+/g, ' ')
      .replace(/\[[^\]]+\]/g, ' ')
      .replace(/:{1,2}[a-zA-Z-]+(\([^)]*\))?/g, ' ')
    const tags = (stripped.match(/\b[a-zA-Z][a-zA-Z0-9-]*\b/g) || []).length
    return [ids, classes + attrs + pseudoClasses, tags]
  }

  function compareSpec(a, b) {
    if (a.important !== b.important) return a.important ? 1 : -1
    for (let i = 0; i < 3; i += 1) {
      if (a.spec[i] !== b.spec[i]) return a.spec[i] - b.spec[i]
    }
    return a.order - b.order
  }

  function findWinningRule(el, propList, walkAncestors = false) {
    let cur = el
    while (cur && cur.nodeType === 1) {
      for (const prop of propList) {
        const inlineVal = cur.style?.getPropertyValue(prop)
        if (inlineVal) {
          return { inline: true, selector: describeElement(cur), property: prop, value: inlineVal.trim() }
        }
      }
      let best = null
      for (const entry of styleRules) {
        let matchedProp = null
        let propInfo = null
        for (const prop of propList) {
          if (entry.props[prop]) {
            matchedProp = prop
            propInfo = entry.props[prop]
            break
          }
        }
        if (!matchedProp) continue
        for (const singleSel of splitSelectors(entry.selectorText)) {
          if (singleSel.includes('::')) continue
          let ok = false
          try { ok = cur.matches(singleSel) } catch { ok = false }
          if (!ok) continue
          const candidate = {
            inline: false,
            selector: singleSel,
            property: matchedProp,
            value: propInfo.value,
            important: propInfo.important,
            spec: specificity(singleSel),
            order: entry.order,
          }
          if (!best || compareSpec(candidate, best) > 0) best = candidate
        }
      }
      if (best) {
        return {
          inline: false,
          selector: best.selector,
          property: best.property,
          value: best.value,
        }
      }
      if (!walkAncestors) break
      cur = cur.parentElement
    }
    return null
  }

  function describeElement(el) {
    const parts = []
    for (let node = el; node && node.nodeType === 1 && parts.length < 4; node = node.parentElement) {
      let part = node.tagName.toLowerCase()
      if (node.id) {
        parts.unshift(`${part}#${CSS.escape(node.id)}`)
        break
      }
      const testid = node.getAttribute('data-testid')
      if (testid) {
        parts.unshift(`${part}[data-testid="${testid}"]`)
        break
      }
      const cls = Array.from(node.classList).slice(0, 2).map((c) => `.${CSS.escape(c)}`).join('')
      part += cls
      parts.unshift(part)
    }
    return parts.join(' > ')
  }

  function isHiddenOrInert(el) {
    for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
      if (cur.hasAttribute('inert') || cur.hasAttribute('hidden')) return true
      const st = getComputedStyle(cur)
      if (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse') return true
      if (st.clip === 'rect(0px, 0px, 0px, 0px)' || st.clipPath === 'inset(50%)') return true
      if (parseFloat(st.opacity) <= 0.05) return true
      const r = cur.getBoundingClientRect()
      if (r.width <= 1 && r.height <= 1 && (st.overflow === 'hidden' || st.overflowX === 'hidden' || st.overflowY === 'hidden')) {
        return true
      }
    }
    return false
  }

  function isDisabled(el) {
    for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
      if (cur.matches?.(':disabled') || cur.getAttribute('aria-disabled') === 'true') return true
    }
    return false
  }

  function clipRectToViewportAndAncestors(el, rawRect) {
    let left = Math.max(rawRect.left, 0)
    let top = Math.max(rawRect.top, 0)
    let right = Math.min(rawRect.right, vw)
    let bottom = Math.min(rawRect.bottom, vh)
    for (let cur = el.parentElement; cur && right > left && bottom > top; cur = cur.parentElement) {
      const st = getComputedStyle(cur)
      if (st.overflowX !== 'visible' || st.overflowY !== 'visible') {
        const pr = cur.getBoundingClientRect()
        const pl = pr.left + cur.clientLeft
        const pt = pr.top + cur.clientTop
        if (st.overflowX !== 'visible') {
          left = Math.max(left, pl)
          right = Math.min(right, pl + cur.clientWidth)
        }
        if (st.overflowY !== 'visible') {
          top = Math.max(top, pt)
          bottom = Math.min(bottom, pt + cur.clientHeight)
        }
      }
    }
    const width = Math.max(0, right - left)
    const height = Math.max(0, bottom - top)
    return { x: left, y: top, width, height }
  }

  function isOccludedAtBox(el, box) {
    const cx = Math.min(vw - 1, Math.max(0, box.x + box.width / 2))
    const cy = Math.min(vh - 1, Math.max(0, box.y + box.height / 2))
    const stack = document.elementsFromPoint(cx, cy)
    for (const top of stack) {
      if (top === el || el.contains(top) || top.contains(el)) return false
      const st = getComputedStyle(top)
      const bg = parseColor(st.backgroundColor)
      const op = parseFloat(st.opacity)
      if ((bg.a * op >= 0.9) || top.tagName === 'CANVAS' || top.tagName === 'IMG') {
        return true
      }
    }
    return false
  }

  function effectiveOpacity(el, stopAt = null) {
    let op = 1
    for (let cur = el; cur && cur.nodeType === 1 && cur !== stopAt; cur = cur.parentElement) {
      op *= parseFloat(getComputedStyle(cur).opacity)
    }
    return op
  }

  function resolveBackgroundChain(startEl, box) {
    const layers = []
    let needsPixelSample = false
    let bgElement = null
    let opaqueAncestor = null

    for (let cur = startEl; cur && cur.nodeType === 1; cur = cur.parentElement) {
      const st = getComputedStyle(cur)
      const op = parseFloat(st.opacity)
      const bgImg = st.backgroundImage
      const backdrop = st.backdropFilter || st.webkitBackdropFilter
      if ((bgImg && bgImg !== 'none') || (backdrop && backdrop !== 'none') ||
          (st.mixBlendMode && st.mixBlendMode !== 'normal') ||
          (st.filter && st.filter !== 'none')) {
        needsPixelSample = true
        if (!bgElement) bgElement = cur
      }
      const c = parseColor(st.backgroundColor)
      const effA = c.a * op
      if (effA > 0.001) {
        layers.push({ r: c.r, g: c.g, b: c.b, a: effA })
        if (!bgElement) bgElement = cur
        if (effA >= 0.999) {
          opaqueAncestor = cur
          break
        }
      }
    }

    // Check paint stack between startEl and opaqueAncestor for sibling canvas, image,
    // gradient, backdrop-filter, or another opaque layer painted behind startEl.
    if (opaqueAncestor !== startEl && box && box.width > 0 && box.height > 0) {
      const cx = Math.min(vw - 1, Math.max(0, box.x + box.width / 2))
      const cy = Math.min(vh - 1, Math.max(0, box.y + box.height / 2))
      const stack = document.elementsFromPoint(cx, cy)
      let passedStart = !startEl
      for (const node of stack) {
        if (node === opaqueAncestor) break
        if (!passedStart) {
          if (node === startEl || startEl.contains(node)) passedStart = true
          continue
        }
        if (startEl && startEl.contains(node)) continue
        if (node.tagName === 'CANVAS' || node.tagName === 'IMG' || node.tagName === 'VIDEO' || node.tagName === 'SVG') {
          needsPixelSample = true
          break
        }
        const st = getComputedStyle(node)
        if ((st.backgroundImage && st.backgroundImage !== 'none') ||
            (st.backdropFilter && st.backdropFilter !== 'none') ||
            (st.webkitBackdropFilter && st.webkitBackdropFilter !== 'none')) {
          needsPixelSample = true
          break
        }
        const c = parseColor(st.backgroundColor)
        const effA = c.a * parseFloat(st.opacity)
        if (effA >= 0.999) {
          if (!startEl || !node.contains(startEl)) {
            // Non-ancestor opaque surface sits visually between startEl and opaqueAncestor
            needsPixelSample = true
          }
          break
        }
      }
    }

    // Composite from bottom to top; fallback base is white (browser default canvas)
    let acc = opaqueAncestor ? { r: 0, g: 0, b: 0, a: 0 } : { r: 255, g: 255, b: 255, a: 1 }
    for (let i = layers.length - 1; i >= 0; i -= 1) {
      acc = composite(layers[i], acc)
    }
    return {
      cssBg: { r: acc.r, g: acc.g, b: acc.b, a: 1 },
      needsPixelSample,
      bgRule: bgElement ? findWinningRule(bgElement, ['background-color', 'background', 'background-image'], false) : null,
      bgElementSelector: bgElement ? describeElement(bgElement) : null,
    }
  }

  const items = []
  const seenTextElements = new Set()

  // 1. Collect every visible text node
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  let textNode = walker.nextNode()
  while (textNode) {
    const rawText = textNode.nodeValue
    if (rawText && rawText.trim()) {
      const el = textNode.parentElement
      if (el && !['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'TITLE', 'OPTION'].includes(el.tagName)) {
        if (!isHiddenOrInert(el)) {
          const range = document.createRange()
          range.selectNodeContents(textNode)
          const rawRect = range.getBoundingClientRect()
          if (rawRect.width >= 1 && rawRect.height >= 1) {
            const box = clipRectToViewportAndAncestors(el, rawRect)
            if (box.width >= 1 && box.height >= 1 && !isOccludedAtBox(el, box)) {
              // Deduplicate multiple text nodes directly inside the same parent element
              if (!seenTextElements.has(el)) {
                seenTextElements.add(el)
                const st = getComputedStyle(el)
                const fgRaw = parseColor(st.color)
                const op = effectiveOpacity(el)
                const fg = { r: fgRaw.r, g: fgRaw.g, b: fgRaw.b, a: fgRaw.a * op }
                const bgInfo = resolveBackgroundChain(el, box)
                const fontSize = parseFloat(st.fontSize) || 0
                const fontWeight = parseInt(st.fontWeight, 10) || 400
                items.push({
                  kind: 'text',
                  disabled: isDisabled(el),
                  selector: describeElement(el),
                  text: (el.innerText || rawText).replace(/\s+/g, ' ').trim().slice(0, 80),
                  fontSize,
                  fontWeight,
                  box,
                  fg,
                  cssBg: bgInfo.cssBg,
                  needsPixelSample: bgInfo.needsPixelSample,
                  fgRule: findWinningRule(el, ['color'], true),
                  bgRule: bgInfo.bgRule,
                })
              }
            }
          }
        }
      }
    }
    textNode = walker.nextNode()
  }

  // 2. Collect every visible focusable control
  const FOCUSABLE_SELECTOR = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'select',
    'textarea',
    'summary',
    '[tabindex]:not([tabindex="-1"])',
    '[role="button"]',
    '[role="link"]',
    '[role="tab"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="switch"]',
    '[role="combobox"]',
    '[role="menuitem"]',
    '[role="slider"]',
  ].join(',')

  const controls = document.querySelectorAll(FOCUSABLE_SELECTOR)
  for (const el of controls) {
    if (isDisabled(el) || isHiddenOrInert(el)) continue
    const rawRect = el.getBoundingClientRect()
    if (rawRect.width < 2 || rawRect.height < 2) continue
    const box = clipRectToViewportAndAncestors(el, rawRect)
    if (box.width < 2 || box.height < 2) continue
    if (isOccludedAtBox(el, box)) continue

    const st = getComputedStyle(el)
    const tag = el.tagName.toLowerCase()
    const op = effectiveOpacity(el)
    const label = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder') || tag)
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 80)

    // Placeholder text check for empty inputs/textareas
    if ((tag === 'input' || tag === 'textarea') && el.getAttribute('placeholder') && !el.value) {
      const phStyle = getComputedStyle(el, '::placeholder')
      const phRaw = parseColor(phStyle.color)
      const phOp = parseFloat(phStyle.opacity)
      const phFg = { r: phRaw.r, g: phRaw.g, b: phRaw.b, a: phRaw.a * (Number.isFinite(phOp) ? phOp : 1) * op }
      const innerBg = resolveBackgroundChain(el, box)
      items.push({
        kind: 'text',
        subkind: 'placeholder',
        disabled: false,
        selector: `${describeElement(el)}::placeholder`,
        text: el.getAttribute('placeholder').slice(0, 80),
        fontSize: parseFloat(st.fontSize) || 0,
        fontWeight: parseInt(st.fontWeight, 10) || 400,
        box,
        fg: phFg,
        cssBg: innerBg.cssBg,
        needsPixelSample: innerBg.needsPixelSample,
        fgRule: findWinningRule(el, ['color'], true),
        bgRule: innerBg.bgRule,
      })
    }

    // Icon-only control check (focusable control with visible SVG and no visible text)
    const hasVisibleText = seenTextElements.has(el) || Array.from(el.querySelectorAll('*')).some((child) => seenTextElements.has(child))
    const svg = !hasVisibleText ? el.querySelector('svg') : null
    if (svg) {
      const svgRect = svg.getBoundingClientRect()
      if (svgRect.width >= 2 && svgRect.height >= 2) {
        const innerBg = resolveBackgroundChain(el, box)
        const shapes = Array.from(svg.querySelectorAll('path, rect, circle, line, polyline, polygon, ellipse'))
        const svgColors = []
        const targets = shapes.length ? shapes : [svg]
        for (const node of targets) {
          const nst = getComputedStyle(node)
          if (nst.display === 'none' || nst.visibility === 'hidden') continue
          const nOp = parseFloat(nst.opacity) * op
          const strokeOp = parseFloat(nst.strokeOpacity)
          const fillOp = parseFloat(nst.fillOpacity)
          if (nst.stroke && nst.stroke !== 'none') {
            const c = parseColor(nst.stroke)
            const a = c.a * (Number.isFinite(strokeOp) ? strokeOp : 1) * nOp
            if (a > 0.05) svgColors.push({ node, prop: 'stroke', color: { r: c.r, g: c.g, b: c.b, a } })
          }
          if (nst.fill && nst.fill !== 'none') {
            const c = parseColor(nst.fill)
            const a = c.a * (Number.isFinite(fillOp) ? fillOp : 1) * nOp
            // Skip UA default rgb(0,0,0) on <svg> when explicit stroke is present
            const isDefaultBlack = node === svg && c.r === 0 && c.g === 0 && c.b === 0 && svgColors.length > 0
            if (a > 0.05 && !isDefaultBlack) svgColors.push({ node, prop: 'fill', color: { r: c.r, g: c.g, b: c.b, a } })
          }
        }
        if (!svgColors.length) {
          const c = parseColor(getComputedStyle(svg).color)
          svgColors.push({ node: svg, prop: 'color', color: { r: c.r, g: c.g, b: c.b, a: c.a * op } })
        }
        // Pick the highest-contrast graphic element in the SVG against innerBg
        const lumOf = (rgb) => {
          const ch = (v) => { const s = v / 255; return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4) }
          return 0.2126 * ch(rgb.r) + 0.7152 * ch(rgb.g) + 0.0722 * ch(rgb.b)
        }
        const bgLum = lumOf(innerBg.cssBg)
        let bestSvg = svgColors[0]
        let bestRatio = -1
        for (const cand of svgColors) {
          const comp = composite(cand.color, innerBg.cssBg)
          const l = lumOf(comp)
          const ratio = (Math.max(l, bgLum) + 0.05) / (Math.min(l, bgLum) + 0.05)
          if (ratio > bestRatio) {
            bestRatio = ratio
            bestSvg = cand
          }
        }
        items.push({
          kind: 'control-icon',
          disabled: false,
          selector: describeElement(el),
          text: label,
          box,
          fg: bestSvg.color,
          cssBg: innerBg.cssBg,
          needsPixelSample: innerBg.needsPixelSample,
          fgRule: findWinningRule(bestSvg.node, [bestSvg.prop, 'stroke', 'fill', 'color'], true),
          bgRule: innerBg.bgRule,
        })
      }
    }

    // Control boundary / surface contrast against outer background
    const outerBg = resolveBackgroundChain(el.parentElement, box)
    const fillRaw = parseColor(st.backgroundColor)
    const fillEff = { r: fillRaw.r, g: fillRaw.g, b: fillRaw.b, a: fillRaw.a * op }
    const hasBgImage = st.backgroundImage && st.backgroundImage !== 'none'
    const bw = Math.max(
      parseFloat(st.borderTopWidth) || 0,
      parseFloat(st.borderRightWidth) || 0,
      parseFloat(st.borderBottomWidth) || 0,
      parseFloat(st.borderLeftWidth) || 0,
    )
    const borderRaw = parseColor(st.borderTopColor)
    const borderEff = { r: borderRaw.r, g: borderRaw.g, b: borderRaw.b, a: borderRaw.a * op }
    const hasVisibleBorder = bw >= 0.5 && borderEff.a > 0.05
    const hasFill = fillEff.a > 0.05 || hasBgImage
    const isFormInput = tag === 'input' || tag === 'select' || tag === 'textarea'

    if (hasVisibleBorder || hasFill || isFormInput) {
      items.push({
        kind: 'control-boundary',
        disabled: false,
        selector: describeElement(el),
        text: label,
        box,
        hasVisibleBorder,
        hasFill,
        hasBgImage,
        isFormInput,
        borderColor: borderEff,
        fillColor: fillEff,
        outerCssBg: outerBg.cssBg,
        needsPixelSample: outerBg.needsPixelSample || hasBgImage,
        borderRule: hasVisibleBorder ? findWinningRule(el, ['border-top-color', 'border-color', 'border'], false) : null,
        fillRule: hasFill ? findWinningRule(el, ['background-color', 'background', 'background-image'], false) : null,
        outerBgRule: outerBg.bgRule,
      })
    }
  }

  return {
    items,
    stats: {
      totalItems: items.length,
      textCount: items.filter((i) => i.kind === 'text').length,
      controlBoundaryCount: items.filter((i) => i.kind === 'control-boundary').length,
      controlIconCount: items.filter((i) => i.kind === 'control-icon').length,
    },
  }
}

function evaluateItems(rawItems, png, cssIndex, viewName) {
  const failures = []
  const disabledLowContrast = []
  let checkedText = 0
  let checkedControls = 0
  let pixelSampledCount = 0

  for (const item of rawItems) {
    if (item.kind === 'text') {
      if (item.disabled) {
        const bg = item.needsPixelSample ? (sampleBoxPixels(png, item.box, item.fg) || item.cssBg) : item.cssBg
        const fg = compositeOver(item.fg, bg)
        const ratio = contrastRatio(fg, bg)
        if (ratio < TEXT_THRESHOLD) {
          disabledLowContrast.push({
            view: viewName,
            kind: 'text-disabled',
            selector: item.selector,
            text: item.text,
            fg: toHex(fg),
            bg: toHex(bg),
            ratio: Number(ratio.toFixed(2)),
            threshold: TEXT_THRESHOLD,
          })
        }
        continue
      }
      checkedText += 1
      let bg = item.cssBg
      let bgMethod = 'css-walk'
      if (item.needsPixelSample) {
        const sampled = sampleBoxPixels(png, item.box, item.fg)
        if (sampled) {
          bg = sampled
          bgMethod = 'pixel-sample'
          pixelSampledCount += 1
        }
      }
      const fg = compositeOver(item.fg, bg)
      const ratio = contrastRatio(fg, bg)
      if (ratio < TEXT_THRESHOLD) {
        const fgSource = resolveCssSource(item.fgRule, cssIndex)
        const bgSource = resolveCssSource(item.bgRule, cssIndex)
        const primary = (fgSource && fgSource.file !== '<unmapped>') ? fgSource : (bgSource || fgSource)
        failures.push({
          view: viewName,
          kind: item.subkind === 'placeholder' ? 'placeholder-text' : 'text',
          selector: item.selector,
          text: item.text,
          fg: toHex(fg),
          bg: toHex(bg),
          ratio: Number(ratio.toFixed(2)),
          threshold: TEXT_THRESHOLD,
          bgMethod,
          fontSize: item.fontSize,
          fontWeight: item.fontWeight,
          sourceFile: primary?.file || '<unmapped>',
          sourceLine: primary?.line ?? null,
          cssRule: primary?.rule || null,
          cssProperty: primary?.property || null,
          cssValue: primary?.value || null,
          ownership: primary?.ownership || 'unmapped',
          fgSource,
          bgSource,
        })
      }
    } else if (item.kind === 'control-icon') {
      checkedControls += 1
      let bg = item.cssBg
      let bgMethod = 'css-walk'
      if (item.needsPixelSample) {
        const sampled = sampleBoxPixels(png, item.box, item.fg)
        if (sampled) {
          bg = sampled
          bgMethod = 'pixel-sample'
          pixelSampledCount += 1
        }
      }
      const fg = compositeOver(item.fg, bg)
      const ratio = contrastRatio(fg, bg)
      if (ratio < CONTROL_THRESHOLD) {
        const fgSource = resolveCssSource(item.fgRule, cssIndex)
        const bgSource = resolveCssSource(item.bgRule, cssIndex)
        const primary = (fgSource && fgSource.file !== '<unmapped>') ? fgSource : (bgSource || fgSource)
        failures.push({
          view: viewName,
          kind: 'control-icon',
          selector: item.selector,
          text: item.text,
          fg: toHex(fg),
          bg: toHex(bg),
          ratio: Number(ratio.toFixed(2)),
          threshold: CONTROL_THRESHOLD,
          bgMethod,
          sourceFile: primary?.file || '<unmapped>',
          sourceLine: primary?.line ?? null,
          cssRule: primary?.rule || null,
          cssProperty: primary?.property || null,
          cssValue: primary?.value || null,
          ownership: primary?.ownership || 'unmapped',
          fgSource,
          bgSource,
        })
      }
    } else if (item.kind === 'control-boundary') {
      checkedControls += 1
      let outerBg = item.outerCssBg
      let bgMethod = 'css-walk'
      if (item.needsPixelSample) {
        const sampledOuter = sampleOuterRingPixels(png, item.box)
        if (sampledOuter) {
          outerBg = sampledOuter
          bgMethod = 'pixel-sample'
          pixelSampledCount += 1
        }
      }
      const candidates = []
      if (item.hasVisibleBorder) {
        const borderComp = compositeOver(item.borderColor, outerBg)
        candidates.push({
          part: 'border',
          color: borderComp,
          ratio: contrastRatio(borderComp, outerBg),
          rule: item.borderRule,
        })
      }
      if (item.hasFill) {
        let fillComp = compositeOver(item.fillColor, outerBg)
        if (item.hasBgImage) {
          const sampledFill = sampleBoxPixels(png, item.box, null)
          if (sampledFill) {
            fillComp = sampledFill
            bgMethod = 'pixel-sample'
          }
        }
        candidates.push({
          part: 'fill',
          color: fillComp,
          ratio: contrastRatio(fillComp, outerBg),
          rule: item.fillRule,
        })
      }
      if (!candidates.length) {
        candidates.push({
          part: 'fill',
          color: outerBg,
          ratio: 1.0,
          rule: item.fillRule || item.borderRule,
        })
      }
      // Best boundary indicator (either border or fill distinguishes the control)
      candidates.sort((a, b) => b.ratio - a.ratio)
      const best = candidates[0]
      if (best.ratio < CONTROL_THRESHOLD) {
        const fgSource = resolveCssSource(best.rule, cssIndex)
        const bgSource = resolveCssSource(item.outerBgRule, cssIndex)
        const primary = (fgSource && fgSource.file !== '<unmapped>') ? fgSource : (bgSource || fgSource)
        failures.push({
          view: viewName,
          kind: `control-${best.part}`,
          selector: item.selector,
          text: item.text,
          fg: toHex(best.color),
          bg: toHex(outerBg),
          ratio: Number(best.ratio.toFixed(2)),
          threshold: CONTROL_THRESHOLD,
          bgMethod,
          sourceFile: primary?.file || '<unmapped>',
          sourceLine: primary?.line ?? null,
          cssRule: primary?.rule || null,
          cssProperty: primary?.property || null,
          cssValue: primary?.value || null,
          ownership: primary?.ownership || 'unmapped',
          fgSource,
          bgSource,
        })
      }
    }
  }

  return {
    checkedText,
    checkedControls,
    pixelSampledCount,
    failureCount: failures.length,
    disabledLowContrastCount: disabledLowContrast.length,
    failures,
    disabledLowContrast,
  }
}

// ---------------------------------------------------------------------------
// API Route Stubs for signed-in Full Studio project workspace + conversation + builds
// ---------------------------------------------------------------------------

function buildDemoIntake() {
  const polylines = Array.from({ length: 24 }, (_, i) => {
    const col = i % 6
    const row = Math.floor(i / 6)
    const x = col * 20
    const y = row * 12
    return {
      handle: `P${String(i).padStart(4, '0')}`,
      layer: 'PANELS',
      closed: true,
      pts: [[x, y, 0], [x + 18, y, 0], [x + 18, y + 10, 0], [x, y + 10, 0]],
    }
  })
  return {
    dwg: 'rooftop_sample.dwg',
    layers: ['0', 'PANELS', 'ROOF_OUTLINE'],
    inserts: [],
    faces3d: [],
    blockdefs: {},
    polylines,
  }
}

async function installStudioApiStubs(page) {
  const nowMs = Date.now()
  const nowIso = new Date(nowMs).toISOString()
  const expiresIso = new Date(nowMs + 3600_000).toISOString()
  const intake = buildDemoIntake()

  await page.route('**/api/**', async (route) => {
    const req = route.request()
    const u = new URL(req.url())
    const p = u.pathname
    const m = req.method()
    const ok = (body, status = 200) => route.fulfill({
      status,
      contentType: 'application/json',
      body: JSON.stringify(body),
    })

    if (p === '/api/auth/agent/session') {
      return ok({
        authenticated: true,
        binding_id: SERVICE_SELECTOR,
        expires_at: expiresIso,
        identity: {
          sub: 'contrast-audit-user',
          subject: 'contrast-audit-user',
          iss: 'https://local.leaf.test',
          org_id: DEMO_ORG_ID,
          tenant_id: 'tenant-contrast',
          principal_type: 'service',
        },
      })
    }
    if (p === '/api/session') {
      return ok({ intake, tenant_id: 'tenant-contrast', tier: 'pro', org_id: DEMO_ORG_ID, drawing_id: DEMO_DWG_ID })
    }
    if (p === '/api/session/identity') {
      return ok({ authenticated: true, tenant_id: 'tenant-contrast', org_id: DEMO_ORG_ID, tier: 'pro' })
    }
    if (p === '/api/entitlements') {
      return ok({
        tier: 'pro',
        entitlements: { run_read: true, run_write: true, build: true, converse: true, customize: true },
      })
    }
    if (p === '/api/projects' && m === 'GET') {
      return ok({
        projects: [{ project_id: DEMO_PROJ_ID, name: 'Rooftop Solar A', status: 'active', updated_at: nowIso }],
      })
    }
    if (p === `/api/projects/${DEMO_PROJ_ID}` && m === 'GET') {
      return ok({
        project: { project_id: DEMO_PROJ_ID, name: 'Rooftop Solar A', status: 'active' },
        drawing_versions: [{
          version_id: DEMO_VER_ID,
          drawing_id: DEMO_DWG_ID,
          seq: 1,
          org_id: DEMO_ORG_ID,
          project_id: DEMO_PROJ_ID,
          name: 'rooftop_sample.dwg',
        }],
        jobs: [
          { job_id: 'job-1', kind: 'run', tool: 'count-panels', tool_name: 'count-panels', status: 'complete', elapsed_ms: 420, created_at: nowIso },
          { job_id: 'job-2', kind: 'run', tool: 'check-setbacks', tool_name: 'check-setbacks', status: 'running', elapsed_ms: 1100, created_at: nowIso },
          { job_id: 'job-3', kind: 'run', tool: 'export-bom', tool_name: 'export-bom', status: 'failed', error: 'Layer missing', created_at: nowIso },
        ],
        built_tools: [],
      })
    }
    if (p === `/api/projects/${DEMO_PROJ_ID}/drawing-versions/${DEMO_VER_ID}/context`) {
      return ok({
        context: {
          organization_id: DEMO_ORG_ID,
          project_id: DEMO_PROJ_ID,
          drawing_id: DEMO_DWG_ID,
          input_version_id: DEMO_VER_ID,
          head_version_id: DEMO_VER_ID,
          is_head: true,
          intake_sha256: DEMO_INTAKE_SHA,
        },
        intake,
      })
    }
    if (p === `/api/drawings/${DEMO_DWG_ID}/intake`) {
      return ok({ drawing_id: DEMO_DWG_ID, intake, version: 1, head: 1, latest: 1 })
    }
    if (p === `/api/drawings/${DEMO_DWG_ID}/versions` || p === '/api/drawings/demo/versions') {
      return ok({
        drawing_id: DEMO_DWG_ID,
        head: 1,
        latest: 1,
        checkout: null,
        versions: [{ v: 1, parent: null, tool: 'upload', note: 'Initial rooftop layout' }],
      })
    }
    if (p === '/api/jobs') {
      return ok({
        jobs: [
          { job_id: 'job-1', status: 'complete', tool: 'count-panels', elapsed_ms: 420, created_at: nowIso },
          { job_id: 'job-2', status: 'running', tool: 'check-setbacks', elapsed_ms: 1100, created_at: nowIso },
          { job_id: 'job-3', status: 'failed', tool: 'export-bom', error: 'Layer missing', created_at: nowIso },
        ],
      })
    }
    if (p === '/api/builds') {
      return ok({
        builds: [
          {
            id: 'fold-1',
            lane: 'fold',
            state: 'running',
            title: 'Generate setback audit tool',
            requested_by: 'contrast-audit-user',
            started: nowMs - 12_000,
            elapsed_ms: 12_000,
            cost_usd: 0.04,
            receipts: [],
            terminal: { verified: false, promoted: false },
            actions: ['cancel'],
            status: { word: 'running', tint: 'ok', detail: 'Round 2 of 3' },
          },
          {
            id: 'fleet-1',
            lane: 'fleet',
            state: 'done',
            title: 'Verify rooftop stringing table',
            requested_by: 'contrast-audit-user',
            started: nowMs - 90_000,
            elapsed_ms: 4500,
            cost_usd: 0.012,
            receipts: [{ kind: 'verification', ref: 'receipt/verify-1', at: nowMs - 85_000 }],
            terminal: { verified: true, promoted: false },
            actions: [],
            status: { word: 'verified', tint: 'ok', detail: 'All checks passed' },
          },
        ],
      })
    }
    if (p === '/api/tools') {
      return ok({
        tools: [{
          name: 'count-panels',
          version: '1.0.0',
          description: 'Count panels per layer.',
          kind: 'script',
          capabilities: ['drawing.read'],
          params: { type: 'object', properties: {} },
        }],
      })
    }
    if (p === '/api/capabilities') {
      return ok({
        families: [{
          family_id: 'measurement',
          label: 'Measurement',
          description: 'Inspect drawing geometry.',
          capabilities: [{
            name: 'count-panels',
            version: '1.0.0',
            description: 'Count panels per layer.',
            kind: 'script',
            capabilities: ['drawing.read'],
            params: { type: 'object', properties: {} },
          }],
        }],
        source: 'endpoint',
      })
    }
    if (p === '/api/sessions' && m === 'POST') {
      return ok({ session_id: 'sess-contrast-1', status: 'idle', created_at: nowIso })
    }
    if (p === '/api/sessions' && m === 'GET') {
      return ok({ sessions: [] })
    }
    if (p === '/api/sessions/sess-contrast-1/transcript') {
      return ok({
        events: [
          { v: 1, session_id: 'sess-contrast-1', turn_id: 't1', seq: 1, type: 'turn_started', data: {} },
          { v: 1, session_id: 'sess-contrast-1', turn_id: 't1', seq: 2, type: 'text_delta', data: { text: 'I counted 24 panels on layer PANELS. Ready to check rooftop setbacks.' } },
          { v: 1, session_id: 'sess-contrast-1', turn_id: 't1', seq: 3, type: 'proposed_run', data: { confirmation_id: 'conf-1', tool: 'count-panels', params: {}, capability: 'drawing.read', rationale: 'Verifies current panel count.' } },
          { v: 1, session_id: 'sess-contrast-1', turn_id: 't1', seq: 4, type: 'turn_complete', data: { stop_reason: 'awaiting_approval' } },
        ],
      })
    }
    if (p === '/api/sessions/sess-contrast-1/messages' && m === 'POST') {
      return ok({ turn_id: 't1', status: 'started' }, 202)
    }
    if (p === '/api/nl-prompt' && m === 'POST') {
      return ok({ lane: 'build', tool: null, params: {}, confidence: 0.2, rationale: 'Use assistant conversation.', alternatives: [] })
    }
    if (p === '/api/health') return ok({ ok: true, aps_live: false, n_tools: 1, n_authored: 0 })
    if (p === '/api/usage') return ok({ today: { runs: 2, usd_est: 0.04 }, total: { runs: 12, usd_est: 0.25 }, cap: { usd_cap: 10, remaining: 9.75, enabled: true } })
    if (p === '/api/tenant/claude-grant') return ok({ linked: true, kind: 'oauth', linked_at: nowIso })
    if (p === '/api/overlay') return ok({ tokens: {}, document_version: 0, pending_proposal_id: null })
    if (p === '/api/converse/mcp') return ok({ servers: [] })
    if (p === '/api/converse/registry') return ok({ entries: [], counts: {} })
    if (p === '/api/tenant/mcp-servers') return ok({ servers: [] })
    if (p === '/api/skills') return ok({ skills: [] })
    if (p === '/api/agent/approvals/pending') return ok({ approvals: [] })
    if (p === '/api/devices') return ok({ devices: [] })
    if (p.endsWith('/stream') || p === '/api/telemetry') return route.fulfill({ status: 204, body: '' })
    return ok({})
  })
}

async function auditCurrentView(page, cssIndex, viewName, metadata = {}) {
  const pngBuffer = await page.screenshot({ type: 'png' })
  const png = PNG.sync.read(pngBuffer)
  const collected = await page.evaluate(collectPageCandidates)
  const evaluated = evaluateItems(collected.items, png, cssIndex, viewName)
  return {
    view: viewName,
    url: page.url(),
    ...metadata,
    ...evaluated,
  }
}

function summarizeResults(views) {
  // Deduplicate unique failures across views by element/rule/category, keeping the worst ratio
  const uniqueMap = new Map()
  for (const v of views) {
    for (const f of v.failures) {
      const category = (f.kind === 'text' || f.kind === 'placeholder-text') ? f.kind : 'control'
      const key = `${category}|${f.selector}|${f.sourceFile}|${f.cssRule || ''}`
      const existing = uniqueMap.get(key)
      if (existing) {
        if (!existing.views.includes(v.view)) existing.views.push(v.view)
        if (f.ratio < existing.ratio) {
          const mergedViews = existing.views
          uniqueMap.set(key, { ...f, views: mergedViews })
        }
      } else {
        uniqueMap.set(key, { ...f, views: [v.view] })
      }
    }
  }
  const uniqueFailures = Array.from(uniqueMap.values()).sort((a, b) => a.ratio - b.ratio)

  const byFileMap = new Map()
  for (const f of uniqueFailures) {
    const file = f.sourceFile || '<unmapped>'
    let entry = byFileMap.get(file)
    if (!entry) {
      entry = {
        file,
        ownership: f.ownership || classifyOwnership(file),
        total: 0,
        textFailures: 0,
        controlFailures: 0,
        worstRatio: Infinity,
        rules: new Map(),
      }
      byFileMap.set(file, entry)
    }
    entry.total += 1
    if (f.kind === 'text' || f.kind === 'placeholder-text') entry.textFailures += 1
    else entry.controlFailures += 1
    if (f.ratio < entry.worstRatio) entry.worstRatio = f.ratio
    const ruleKey = `${f.cssRule || '<unknown>'}${f.sourceLine ? `:${f.sourceLine}` : ''}`
    const r = entry.rules.get(ruleKey) || { rule: f.cssRule || '<unknown>', line: f.sourceLine, count: 0, worstRatio: Infinity, sample: `${f.fg} on ${f.bg} (${f.ratio}:1)` }
    r.count += 1
    if (f.ratio < r.worstRatio) {
      r.worstRatio = f.ratio
      r.sample = `${f.fg} on ${f.bg} (${f.ratio}:1)`
    }
    entry.rules.set(ruleKey, r)
  }

  const byFile = Array.from(byFileMap.values())
    .map((entry) => ({
      file: entry.file,
      ownership: entry.ownership,
      total: entry.total,
      textFailures: entry.textFailures,
      controlFailures: entry.controlFailures,
      worstRatio: Number(entry.worstRatio.toFixed(2)),
      topRules: Array.from(entry.rules.values())
        .sort((a, b) => b.count - a.count || a.worstRatio - b.worstRatio)
        .slice(0, 8),
    }))
    .sort((a, b) => b.total - a.total || a.file.localeCompare(b.file))

  const ownershipTotals = { 'full-rework': 0, panel: 0, inline: 0, unmapped: 0 }
  for (const row of byFile) {
    ownershipTotals[row.ownership] = (ownershipTotals[row.ownership] || 0) + row.total
  }

  return { uniqueFailures, byFile, ownershipTotals }
}

function printSummary(report, outPath) {
  console.log(`\nA11-07 Advisory Contrast Report (${report.serverMode} @ ${report.baseUrl})`)
  console.log(`Thresholds: text >= ${TEXT_THRESHOLD}:1, UI controls >= ${CONTROL_THRESHOLD}:1`)
  console.log(`JSON output: ${outPath}\n`)

  console.log('Per-view results:')
  for (const v of report.views) {
    console.log(
      `  - ${v.view}: ${v.failureCount} failures ` +
      `(checked ${v.checkedText} text, ${v.checkedControls} controls; ${v.pixelSampledCount} pixel-sampled; ${v.disabledLowContrastCount} exempt disabled)`,
    )
  }

  console.log(`\nUnique failures across all views: ${report.uniqueFailures.length}`)
  console.log(
    `Ownership split: full-rework=${report.ownershipTotals['full-rework']}, ` +
    `panel=${report.ownershipTotals.panel}, inline=${report.ownershipTotals.inline}, unmapped=${report.ownershipTotals.unmapped}\n`,
  )

  console.log('Grouped by source CSS file:')
  for (const row of report.byFile) {
    console.log(
      `  [${row.ownership}] ${row.file}: ${row.total} ` +
      `(text=${row.textFailures}, controls=${row.controlFailures}, worst=${row.worstRatio}:1)`,
    )
    for (const r of row.topRules.slice(0, 3)) {
      const loc = r.line ? `L${r.line}` : ''
      console.log(`      ${loc} ${r.rule} (x${r.count}, worst ${r.sample})`)
    }
  }
}

async function main() {
  const { outPath, port: requestedPort, preferDev } = parseCliArgs(process.argv.slice(2))
  const port = requestedPort || await findFreePort()
  const cssIndex = indexCssSource(path.join(WEB_ROOT, 'src'))
  const server = await startStudioServer({ port, preferDev })

  let browser = null
  try {
    browser = await chromium.launch({ headless: true })
    const views = []

    // View 1: Home (/)
    {
      const context = await browser.newContext({ viewport: VIEWPORT, deviceScaleFactor: 1 })
      const page = await context.newPage()
      await page.goto(`${server.baseUrl}/`, { waitUntil: 'load', timeout: 60_000 })
      await page.waitForSelector('.lp-headline, h1, button', { timeout: 30_000 })
      await page.waitForTimeout(1500)
      views.push(await auditCurrentView(page, cssIndex, 'home'))
      await context.close()
    }

    // Views 2, 3, 4: Project workspace with drawing open, Conversation panel, Builds rail
    {
      const context = await browser.newContext({ viewport: VIEWPORT, deviceScaleFactor: 1 })
      const page = await context.newPage()
      await installStudioApiStubs(page)

      await page.goto(
        `${server.baseUrl}/app?service_session=${SERVICE_SELECTOR}&surface=cad&drawing=${DEMO_DWG_ID}`,
        { waitUntil: 'load', timeout: 60_000 },
      )
      await page.waitForSelector('.environment-strip', { timeout: 30_000 })
      await page.waitForTimeout(800)

      // Open project from chooser -> select Rooftop Solar A -> enter workspace with drawing open
      const openProjBtn = page.locator('.environment-chooser button', { hasText: 'Open project or material' })
      if (await openProjBtn.isVisible().catch(() => false)) {
        await openProjBtn.click()
        await page.waitForTimeout(600)
      } else {
        const projToggle = page.locator('.environment-strip button', { hasText: 'Project' })
        if (await projToggle.isVisible().catch(() => false)) {
          await projToggle.click()
          await page.waitForTimeout(600)
        }
      }
      const projBtn = page.locator('.browser-project-panel button', { hasText: 'Rooftop Solar A' }).first()
      if (await projBtn.isVisible().catch(() => false)) {
        await projBtn.click()
        await page.waitForTimeout(1200)
      }
      const contBtn = page.locator('.environment-chooser button', { hasText: 'Continue workspace' })
      if (await contBtn.isVisible().catch(() => false)) {
        await contBtn.click()
        await page.waitForTimeout(1000)
      }
      const closeProjBtn = page.locator('.browser-project-panel button', { hasText: 'Close Project' })
      if (await closeProjBtn.isVisible().catch(() => false)) {
        await closeProjBtn.click()
        await page.waitForTimeout(500)
      }
      await page.waitForSelector('canvas', { timeout: 15_000 }).catch(() => {})
      await page.waitForTimeout(800)

      const drawingReady = await page.evaluate(() => ({
        hasCanvas: !!document.querySelector('canvas'),
        buildsBadge: document.querySelector('[data-testid="builds-badge"]')?.innerText || null,
      }))
      views.push(await auditCurrentView(page, cssIndex, 'workspace-drawing', drawingReady))

      // View 3: Conversation panel
      const promptInput = page.locator('.bar textarea, .bar input').first()
      await promptInput.waitFor({ state: 'visible', timeout: 15_000 })
      await promptInput.fill('Check rooftop setbacks and explain the layout')
      await promptInput.press('Enter')
      await page.waitForSelector('.converse-card', { state: 'visible', timeout: 15_000 })
      await page.waitForTimeout(1000)
      const converseReady = await page.evaluate(() => ({
        converseVisible: !!document.querySelector('.converse-card') &&
          document.querySelector('.converse-card').getBoundingClientRect().width > 0,
      }))
      views.push(await auditCurrentView(page, cssIndex, 'conversation-panel', converseReady))

      // Hide conversation card so Studio / Builds rail is unobstructed when audited
      const hideConv = page.locator('.converse-card button', { hasText: 'Hide' }).first()
      if (await hideConv.isVisible().catch(() => false)) {
        await hideConv.click({ force: true })
        await page.waitForTimeout(400)
      }

      // View 4: Builds rail (Studio activity panel with Job monitor / Builds rail)
      const studioBtn = page.locator('.environment-strip button', { hasText: 'Studio' }).first()
      if ((await studioBtn.getAttribute('aria-expanded')) !== 'true') {
        await studioBtn.click()
      }
      await page.waitForSelector('aside.rail', { state: 'visible', timeout: 15_000 })
      await page.waitForTimeout(1000)
      const railReady = await page.evaluate(() => {
        const rail = document.querySelector('aside.rail')
        const rect = rail ? rail.getBoundingClientRect() : null
        return {
          railVisible: !!rect && rect.width > 0 && rect.height > 0,
          railRows: document.querySelectorAll('aside.rail .rail-row, aside.rail .bq-card, aside.rail button').length,
        }
      })
      views.push(await auditCurrentView(page, cssIndex, 'builds-rail', railReady))

      await context.close()
    }

    const { uniqueFailures, byFile, ownershipTotals } = summarizeResults(views)
    const report = {
      schema: 'leaf.a11-07.contrast-report.v1',
      advisory: true,
      generatedAt: new Date().toISOString(),
      serverMode: server.mode,
      baseUrl: server.baseUrl,
      viewport: VIEWPORT,
      thresholds: { text: TEXT_THRESHOLD, control: CONTROL_THRESHOLD },
      indexedCssFiles: cssIndex.fileCount,
      ownershipTotals,
      byFile,
      views: views.map(({ disabledLowContrast, ...rest }) => rest),
      uniqueFailures,
      exemptDisabled: views.flatMap((v) => v.disabledLowContrast),
    }

    mkdirSync(path.dirname(outPath), { recursive: true })
    writeFileSync(outPath, JSON.stringify(report, null, 2) + '\n', 'utf8')
    printSummary(report, outPath)
  } finally {
    if (browser) await browser.close().catch(() => {})
    await server.stop().catch(() => {})
  }
}

main().catch((err) => {
  console.error('check-contrast failed:', err)
  process.exit(1)
})
