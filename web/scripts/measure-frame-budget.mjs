#!/usr/bin/env node

import { spawnSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { createServer as createNetServer } from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { performance } from 'node:perf_hooks'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { DEFAULT_PREVIEW_DIST, startPreviewServer } from './next-runtime.mjs'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const WEB_ROOT = path.resolve(HERE, '..')
const REPO_ROOT = path.resolve(WEB_ROOT, '..')
const BUDGETS_PATH = path.join(WEB_ROOT, 'e2e', 'perf-budgets.json')

const DEFAULT_ENTITIES = 32_000
const MIN_ENTITIES = 30_000
const DEFAULT_PAN_MS = 5_000
const DEFAULT_ZOOM_MS = 5_000
const FRAME_BUDGET_MS = 16.7
const VIEWPORT = { width: 1440, height: 900 }

function usage() {
  return [
    'Usage: node web/scripts/measure-frame-budget.mjs [out.json] [options]',
    '',
    'Advisory PER-02 (pan/zoom 60 fps) and PER-01 (input/INP) measurement harness',
    'for Full Studio. Always exits 0 on a completed measurement (not a CI gate).',
    '',
    'Options:',
    '  --out <path>       JSON output path outside the repo tree (or pass as first positional arg)',
    `  --entities <n>     Total generated entities (default: ${DEFAULT_ENTITIES}, min: ${MIN_ENTITIES})`,
    `  --pan-ms <n>       Pan phase duration in ms (default: ${DEFAULT_PAN_MS})`,
    `  --zoom-ms <n>      Zoom phase duration in ms (default: ${DEFAULT_ZOOM_MS})`,
    '  --rebuild          Rebuild web/dist before measuring',
    '  --headed           Launch headed Chromium',
    '  --software-gl      Disable hardware Metal ANGLE flags on macOS',
    '  --profile          Capture CDP V8 CPU profile during pan and zoom',
    '  --help             Show this help',
  ].join('\n')
}

export function parseArgs(argv) {
  const opts = {
    outPath: null,
    entities: DEFAULT_ENTITIES,
    panMs: DEFAULT_PAN_MS,
    zoomMs: DEFAULT_ZOOM_MS,
    rebuild: false,
    headed: false,
    softwareGl: false,
    profile: false,
    help: false,
  }
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--help' || arg === '-h') {
      opts.help = true
    } else if (arg === '--out' || arg === '-o') {
      opts.outPath = argv[++i] || null
    } else if (arg.startsWith('--out=')) {
      opts.outPath = arg.slice('--out='.length)
    } else if (arg === '--entities') {
      opts.entities = Number(argv[++i])
    } else if (arg.startsWith('--entities=')) {
      opts.entities = Number(arg.slice('--entities='.length))
    } else if (arg === '--pan-ms') {
      opts.panMs = Number(argv[++i])
    } else if (arg.startsWith('--pan-ms=')) {
      opts.panMs = Number(arg.slice('--pan-ms='.length))
    } else if (arg === '--zoom-ms') {
      opts.zoomMs = Number(argv[++i])
    } else if (arg.startsWith('--zoom-ms=')) {
      opts.zoomMs = Number(arg.slice('--zoom-ms='.length))
    } else if (arg === '--rebuild') {
      opts.rebuild = true
    } else if (arg === '--headed') {
      opts.headed = true
    } else if (arg === '--software-gl') {
      opts.softwareGl = true
    } else if (arg === '--profile') {
      opts.profile = true
    } else if (!arg.startsWith('-') && !opts.outPath) {
      opts.outPath = arg
    } else {
      throw new Error(`Unknown argument: ${arg}`)
    }
  }
  if (!Number.isInteger(opts.entities) || opts.entities < MIN_ENTITIES) {
    throw new Error(`--entities must be an integer >= ${MIN_ENTITIES}`)
  }
  if (!Number.isFinite(opts.panMs) || opts.panMs < 500) {
    throw new Error('--pan-ms must be a finite number >= 500')
  }
  if (!Number.isFinite(opts.zoomMs) || opts.zoomMs < 500) {
    throw new Error('--zoom-ms must be a finite number >= 500')
  }
  if (!opts.outPath) {
    opts.outPath = path.join(os.tmpdir(), 'leaf-frame-budget-result.json')
  }
  const resolvedOut = path.resolve(opts.outPath)
  const rel = path.relative(REPO_ROOT, resolvedOut)
  if (!rel.startsWith('..') && !path.isAbsolute(rel)) {
    throw new Error(`Output path must be outside the repo tree (${REPO_ROOT}): got ${resolvedOut}`)
  }
  opts.outPath = resolvedOut
  return opts
}

/** Nearest-rank percentile. Returns null for empty input. */
export function percentile(values, rank) {
  if (!Array.isArray(values) || values.length === 0) return null
  const sorted = values.map(Number).filter(Number.isFinite).sort((a, b) => a - b)
  if (sorted.length === 0) return null
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((rank / 100) * sorted.length) - 1))
  return Number(sorted[idx].toFixed(3))
}

function round3(value) {
  return Number.isFinite(value) ? Number(value.toFixed(3)) : null
}

function summarizeFrames(deltasMs, wallDurationMs) {
  const valid = deltasMs.filter((v) => Number.isFinite(v) && v >= 0)
  const count = valid.length
  const over167 = valid.filter((v) => v > FRAME_BUDGET_MS).length
  const over166 = valid.filter((v) => v > 16.6).length
  const sum = valid.reduce((acc, v) => acc + v, 0)
  const max = count ? Math.max(...valid) : null
  return {
    frame_count: count,
    wall_duration_ms: round3(wallDurationMs),
    fps: wallDurationMs > 0 ? round3(count / (wallDurationMs / 1000)) : null,
    mean_ms: count ? round3(sum / count) : null,
    p50_ms: percentile(valid, 50),
    p95_ms: percentile(valid, 95),
    p99_ms: percentile(valid, 99),
    max_ms: round3(max),
    over_16_7ms_count: over167,
    over_16_7ms_share: count ? round3(over167 / count) : null,
    over_16_7ms_pct: count ? round3((over167 / count) * 100) : null,
    over_16_6ms_count: over166,
    over_16_6ms_pct: count ? round3((over166 / count) * 100) : null,
  }
}

/**
 * Generates a deterministic large CAD drawing intake in memory.
 * Mixes closed panel polylines, open wiring/racking polylines, block inserts,
 * and 3DFACEs across multiple layers so the viewer exercises all primary paths.
 */
export function generateLargeDrawingFixture(totalEntities = DEFAULT_ENTITIES) {
  const layers = [
    '0',
    'Panels',
    'Panel Groups',
    'Wiring',
    'Racking',
    'Blocks',
    'Surfaces',
    'Defpoints',
  ]
  const insertCount = Math.min(400, Math.floor(totalEntities * 0.0125))
  const faceCount = Math.min(200, Math.floor(totalEntities * 0.00625))
  const wiringCount = Math.min(2_000, Math.floor(totalEntities * 0.0625))
  const groupCount = Math.min(1_400, Math.floor(totalEntities * 0.04375))
  const panelCount = totalEntities - insertCount - faceCount - wiringCount - groupCount

  const polylines = []
  const inserts = []
  const faces3d = []

  let handleSeq = 0x10000
  const nextHandle = () => (handleSeq++).toString(16).toUpperCase()

  const cols = Math.ceil(Math.sqrt(panelCount * 1.5))
  const pitchX = 82
  const pitchY = 46
  const panelW = 76
  const panelH = 38
  const baseX = 10_000
  const baseY = 2_000

  for (let i = 0; i < panelCount; i += 1) {
    const col = i % cols
    const row = Math.floor(i / cols)
    const blockGapX = Math.floor(col / 20) * 60
    const blockGapY = Math.floor(row / 10) * 80
    const x0 = baseX + col * pitchX + blockGapX
    const y0 = baseY + row * pitchY + blockGapY
    polylines.push({
      layer: 'Panels',
      closed: true,
      handle: nextHandle(),
      pts: [
        [x0, y0, 0],
        [x0 + panelW, y0, 0],
        [x0 + panelW, y0 + panelH, 0],
        [x0, y0 + panelH, 0],
      ],
      xdata: null,
    })
  }

  const rows = Math.ceil(panelCount / cols)
  const spanX = cols * pitchX + Math.floor(cols / 20) * 60
  const spanY = rows * pitchY + Math.floor(rows / 10) * 80

  for (let i = 0; i < wiringCount; i += 1) {
    const layer = i % 2 === 0 ? 'Wiring' : 'Racking'
    const y = baseY + ((i + 0.5) / wiringCount) * spanY
    const segLen = spanX / 4
    const pts = []
    for (let k = 0; k < 5; k += 1) {
      const jitter = ((i * 17 + k * 31) % 11) - 5
      pts.push([
        Number((baseX + k * segLen).toFixed(2)),
        Number((y + jitter).toFixed(2)),
        0,
      ])
    }
    polylines.push({
      layer,
      closed: false,
      handle: nextHandle(),
      pts,
      xdata: null,
    })
  }

  const groupLayers = ['Panel Groups', '0', 'Defpoints']
  const groupCols = Math.ceil(Math.sqrt(groupCount * 1.5))
  const groupRows = Math.ceil(groupCount / groupCols)
  const cellW = spanX / groupCols
  const cellH = spanY / groupRows

  for (let i = 0; i < groupCount; i += 1) {
    const gc = i % groupCols
    const gr = Math.floor(i / groupCols)
    const x0 = baseX + gc * cellW + 4
    const y0 = baseY + gr * cellH + 4
    const x1 = x0 + Math.max(20, cellW - 8)
    const y1 = y0 + Math.max(20, cellH - 8)
    polylines.push({
      layer: groupLayers[i % groupLayers.length],
      closed: true,
      handle: nextHandle(),
      pts: [
        [Number(x0.toFixed(2)), Number(y0.toFixed(2)), 0],
        [Number(x1.toFixed(2)), Number(y0.toFixed(2)), 0],
        [Number(x1.toFixed(2)), Number(y1.toFixed(2)), 0],
        [Number(x0.toFixed(2)), Number(y1.toFixed(2)), 0],
      ],
      xdata: null,
    })
  }

  const blockNames = ['PV-COMBINER', 'INVERTER', 'CIRCUIT-TAG']
  const insCols = Math.ceil(Math.sqrt(insertCount * 1.5))
  const insRows = Math.ceil(insertCount / insCols)
  for (let i = 0; i < insertCount; i += 1) {
    const ic = i % insCols
    const ir = Math.floor(i / insCols)
    const x = baseX + ((ic + 0.5) / insCols) * spanX
    const y = baseY + ((ir + 0.5) / insRows) * spanY
    inserts.push({
      name: blockNames[i % blockNames.length],
      layer: 'Blocks',
      handle: nextHandle(),
      pt: [Number(x.toFixed(2)), Number(y.toFixed(2)), 0],
      rot: (i % 4) * 90,
      scale: [1, 1, 1],
    })
  }

  const faceCols = Math.ceil(Math.sqrt(faceCount * 1.5))
  const faceRows = Math.ceil(faceCount / faceCols)
  for (let i = 0; i < faceCount; i += 1) {
    const fc = i % faceCols
    const fr = Math.floor(i / faceCols)
    const x0 = baseX + ((fc + 0.3) / faceCols) * spanX
    const y0 = baseY + ((fr + 0.3) / faceRows) * spanY
    const fw = 90
    const fh = 55
    faces3d.push({
      layer: 'Surfaces',
      handle: nextHandle(),
      p1: [Number(x0.toFixed(2)), Number(y0.toFixed(2)), 0],
      p2: [Number((x0 + fw).toFixed(2)), Number(y0.toFixed(2)), 0],
      p3: [Number((x0 + fw).toFixed(2)), Number((y0 + fh).toFixed(2)), 0],
      p4: [Number(x0.toFixed(2)), Number((y0 + fh).toFixed(2)), 0],
    })
  }

  return {
    dwg: `synthetic_large_${totalEntities}.dwg`,
    layers,
    polylines,
    inserts,
    faces3d,
    blockdefs: {},
    geodata: null,
    images: [],
    imageNames: [],
  }
}

async function freePort() {
  return new Promise((resolve, reject) => {
    const srv = createNetServer()
    srv.once('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address()
      srv.close((err) => (err ? reject(err) : resolve(port)))
    })
  })
}

function ensureBuiltDist(rebuild) {
  const indexHtml = path.join(DEFAULT_PREVIEW_DIST, 'index.html')
  if (!rebuild && existsSync(indexHtml)) return false
  process.stderr.write('[measure-frame-budget] Building web/dist via scripts/next-build.mjs...\n')
  const res = spawnSync(process.execPath, [path.join(WEB_ROOT, 'scripts', 'next-build.mjs')], {
    cwd: WEB_ROOT,
    stdio: 'inherit',
    env: process.env,
  })
  if (res.error) throw res.error
  if (res.status !== 0) throw new Error(`web build failed with status ${res.status}`)
  return true
}

function gitSha() {
  const res = spawnSync('git', ['rev-parse', 'HEAD'], { cwd: REPO_ROOT, encoding: 'utf8' })
  return res.status === 0 ? res.stdout.trim() : 'unknown'
}

function loadBudgets() {
  if (!existsSync(BUDGETS_PATH)) return null
  return JSON.parse(readFileSync(BUDGETS_PATH, 'utf8'))
}

function summarizeCpuProfile(profile, topN = 15) {
  if (!profile || !Array.isArray(profile.nodes) || !Array.isArray(profile.samples)) return null
  const nodesById = new Map()
  for (const node of profile.nodes) nodesById.set(node.id, node)
  const timeDeltas = profile.timeDeltas || []
  const selfTimeUs = new Map()
  let totalUs = 0
  for (let i = 0; i < profile.samples.length; i += 1) {
    const id = profile.samples[i]
    const dt = timeDeltas[i] || 0
    totalUs += dt
    selfTimeUs.set(id, (selfTimeUs.get(id) || 0) + dt)
  }
  const byFunction = new Map()
  for (const [id, us] of selfTimeUs.entries()) {
    const node = nodesById.get(id)
    const cf = node?.callFrame
    if (!cf) continue
    const fnName = cf.functionName || '(anonymous)'
    const url = cf.url || '(native)'
    const key = `${fnName}@@${url}:${cf.lineNumber}:${cf.columnNumber}`
    const prev = byFunction.get(key) || {
      function_name: fnName,
      url,
      line: cf.lineNumber,
      column: cf.columnNumber,
      self_ms: 0,
    }
    prev.self_ms += us / 1000
    byFunction.set(key, prev)
  }
  const ranked = [...byFunction.values()]
    .sort((a, b) => b.self_ms - a.self_ms)
    .slice(0, topN)
    .map((item) => ({
      ...item,
      self_ms: round3(item.self_ms),
      share_pct: totalUs > 0 ? round3(((item.self_ms * 1000) / totalUs) * 100) : 0,
    }))
  return {
    total_profiled_ms: round3(totalUs / 1000),
    sample_count: profile.samples.length,
    top_self_functions: ranked,
  }
}

async function sleep(ms) {
  await new Promise((resolve) => setTimeout(resolve, ms))
}

async function runPanPhase(page, box, durationMs) {
  const cx = box.x + box.width * 0.5
  const cy = box.y + box.height * 0.5
  const rx = Math.min(200, box.width * 0.18)
  const ry = Math.min(130, box.height * 0.18)

  const cameraBefore = await page.evaluate(() => {
    const mount = document.querySelector('.viewer-canvas')
    return {
      position: mount?.dataset?.cameraPosition || null,
      target: mount?.dataset?.cameraTarget || null,
    }
  })

  await page.mouse.move(cx, cy)
  await page.mouse.down({ button: 'middle' })

  await page.evaluate(() => { window.__leafPerf.startFrames('pan') })
  const t0 = performance.now()
  let step = 0
  const stepMs = 16
  while (performance.now() - t0 < durationMs) {
    const elapsed = performance.now() - t0
    const theta = (elapsed / durationMs) * Math.PI * 4
    const x = cx + Math.cos(theta) * rx
    const y = cy + Math.sin(theta * 2) * ry
    await page.mouse.move(x, y)
    step += 1
    const nextDue = t0 + step * stepMs
    const wait = nextDue - performance.now()
    if (wait > 1) await sleep(wait)
  }
  const wallMs = performance.now() - t0
  const deltas = await page.evaluate(() => window.__leafPerf.stopFrames())
  await page.mouse.up({ button: 'middle' })

  const cameraAfter = await page.evaluate(() => {
    const mount = document.querySelector('.viewer-canvas')
    return {
      position: mount?.dataset?.cameraPosition || null,
      target: mount?.dataset?.cameraTarget || null,
    }
  })

  return {
    deltas,
    wallMs,
    inputSteps: step,
    cameraMoved: cameraBefore.position !== cameraAfter.position || cameraBefore.target !== cameraAfter.target,
    cameraBefore,
    cameraAfter,
  }
}

async function readViewerScale(page) {
  return page.evaluate(() => {
    const mount = document.querySelector('.viewer-canvas')
    const obs = mount?.__leafViewerObservation
    if (!obs?.project) return null
    const a = obs.project(10_000, 2_000)
    const b = obs.project(11_000, 2_000)
    if (!a || !b) return null
    return Number(Math.hypot(b.x - a.x, b.y - a.y).toFixed(4))
  })
}

async function runZoomPhase(page, box, durationMs) {
  const cx = box.x + box.width * 0.5
  const cy = box.y + box.height * 0.5
  await page.mouse.move(cx, cy)

  const scaleBefore = await readViewerScale(page)
  let scaleMin = scaleBefore
  let scaleMax = scaleBefore

  await page.evaluate(() => { window.__leafPerf.startFrames('zoom') })
  const t0 = performance.now()
  let step = 0
  const stepMs = 16
  const quarter = durationMs / 4
  let prevQuarter = 0
  while (performance.now() - t0 < durationMs) {
    const elapsed = performance.now() - t0
    const q = Math.floor(elapsed / quarter)
    if (q !== prevQuarter) {
      prevQuarter = q
      const sample = await readViewerScale(page)
      if (sample !== null) {
        if (scaleMin === null || sample < scaleMin) scaleMin = sample
        if (scaleMax === null || sample > scaleMax) scaleMax = sample
      }
    }
    const deltaY = q % 2 === 0 ? -90 : 90
    await page.mouse.wheel(0, deltaY)
    step += 1
    const nextDue = t0 + step * stepMs
    const wait = nextDue - performance.now()
    if (wait > 1) await sleep(wait)
  }
  const wallMs = performance.now() - t0
  const deltas = await page.evaluate(() => window.__leafPerf.stopFrames())
  const scaleAfter = await readViewerScale(page)
  if (scaleAfter !== null) {
    if (scaleMin === null || scaleAfter < scaleMin) scaleMin = scaleAfter
    if (scaleMax === null || scaleAfter > scaleMax) scaleMax = scaleAfter
  }
  const zoomRatioRange = scaleMin && scaleMax && scaleMin > 0 ? round3(scaleMax / scaleMin) : null

  return {
    deltas,
    wallMs,
    inputSteps: step,
    zoomChanged: zoomRatioRange !== null && zoomRatioRange > 1.05,
    scaleBefore,
    scaleMin,
    scaleMax,
    scaleAfter,
    zoomRatioRange,
  }
}

async function runInputPhase(page, box) {
  await page.evaluate(() => { window.__leafPerf.markInputPhaseStart() })

  const clickPoints = [
    [0.35, 0.35],
    [0.50, 0.45],
    [0.62, 0.40],
    [0.45, 0.58],
    [0.55, 0.52],
    [0.40, 0.48],
  ]

  let clickCount = 0
  for (const [fx, fy] of clickPoints) {
    await page.mouse.click(box.x + box.width * fx, box.y + box.height * fy)
    clickCount += 1
    await sleep(60)
  }

  const commandBar = page.locator('[data-testid="command-bar"]').first()
  const hasCommandBar = (await commandBar.count()) > 0
  let keystrokeCount = 0

  if (hasCommandBar) {
    await commandBar.click()
    clickCount += 1
    await sleep(60)
    const keys = [
      'p', 'a', 'n', 'e', 'l', 's', ' ', 'c', 'o', 'u', 'n', 't',
      'Backspace', 'Backspace', 'Backspace', 'Backspace', 'Escape',
    ]
    for (const key of keys) {
      await page.keyboard.press(key)
      keystrokeCount += 1
      await sleep(45)
    }
  } else {
    const fallbackKeys = ['Escape', 'z', 'f', 'Escape', 'g', 'g', 'Escape']
    for (const key of fallbackKeys) {
      await page.keyboard.press(key)
      keystrokeCount += 1
      await sleep(45)
    }
  }

  // Final canvas click and brief settle so Event Timing flushes pending entries.
  await page.mouse.click(box.x + box.width * 0.5, box.y + box.height * 0.5)
  clickCount += 1
  await sleep(180)

  const timing = await page.evaluate(() => window.__leafPerf.collectInputTiming())
  return {
    clicks_dispatched: clickCount,
    keystrokes_dispatched: keystrokeCount,
    command_bar_present: hasCommandBar,
    ...timing,
  }
}

function summarizeInputTiming(inputData) {
  const entries = inputData.event_entries || []
  const byInteraction = new Map()
  for (const entry of entries) {
    if (!entry.interactionId) continue
    const prev = byInteraction.get(entry.interactionId)
    if (!prev || entry.duration > prev.duration) {
      byInteraction.set(entry.interactionId, {
        interactionId: entry.interactionId,
        name: entry.name,
        duration: entry.duration,
        inputDelay: entry.inputDelay,
        processingDuration: entry.processingDuration,
        presentationDelay: entry.presentationDelay,
        target: entry.target,
      })
    }
  }
  const interactions = [...byInteraction.values()]
  const observedDurations = interactions.map((item) => item.duration)
  const rafDurations = (inputData.raf_samples || []).map((item) => item.latency_ms)

  // Chromium's Event Timing API clamps durationThreshold to 16 ms, so fast
  // interactions that finish under 16 ms may not emit an event entry. Report
  // both the raw PerformanceObserver INP and the rAF-observed input latency.
  const inpP50 = percentile(observedDurations, 50)
  const inpP75 = percentile(observedDurations, 75)
  const inpP95 = percentile(observedDurations, 95)
  const inpMax = observedDurations.length ? round3(Math.max(...observedDurations)) : null
  const over100Count = observedDurations.filter((d) => d > 100).length
  const over200Count = observedDurations.filter((d) => d > 200).length

  return {
    clicks_dispatched: inputData.clicks_dispatched,
    keystrokes_dispatched: inputData.keystrokes_dispatched,
    total_interactions_dispatched: inputData.clicks_dispatched + inputData.keystrokes_dispatched,
    command_bar_present: inputData.command_bar_present,
    event_timing_entry_count: entries.length,
    observed_interaction_count: interactions.length,
    inp_p50_ms: inpP50,
    inp_p75_ms: inpP75,
    inp_p95_ms: inpP95,
    inp_max_ms: inpMax,
    interactions_over_100ms: over100Count,
    interactions_over_200ms: over200Count,
    raf_input_samples: rafDurations.length,
    raf_input_p50_ms: percentile(rafDurations, 50),
    raf_input_p75_ms: percentile(rafDurations, 75),
    raf_input_p95_ms: percentile(rafDurations, 95),
    raf_input_max_ms: rafDurations.length ? round3(Math.max(...rafDurations)) : null,
    slowest_interactions: [...interactions]
      .sort((a, b) => b.duration - a.duration)
      .slice(0, 8),
  }
}

export async function main(argv = process.argv.slice(2)) {
  const opts = parseArgs(argv)
  if (opts.help) {
    process.stdout.write(`${usage()}\n`)
    return 0
  }

  ensureBuiltDist(opts.rebuild)
  const budgets = loadBudgets()

  const fixture = generateLargeDrawingFixture(opts.entities)
  const fixtureJson = JSON.stringify(fixture)
  const fixtureStats = {
    dwg: fixture.dwg,
    total_entities: fixture.polylines.length + fixture.inserts.length + fixture.faces3d.length,
    polylines: fixture.polylines.length,
    inserts: fixture.inserts.length,
    faces3d: fixture.faces3d.length,
    layers: fixture.layers.length,
    json_bytes: Buffer.byteLength(fixtureJson, 'utf8'),
  }

  const port = await freePort()
  const origin = `http://127.0.0.1:${port}`
  const server = startPreviewServer({
    distDir: DEFAULT_PREVIEW_DIST,
    port,
    host: '127.0.0.1',
    label: 'Frame budget preview',
  })

  const { chromium } = await import('@playwright/test')
  const launchArgs = ['--enable-webgl', '--ignore-gpu-blocklist']
  if (process.platform === 'darwin' && !opts.softwareGl) {
    launchArgs.push('--use-gl=angle', '--use-angle=metal')
  }

  const browser = await chromium.launch({
    headless: !opts.headed,
    args: launchArgs,
  })

  try {
    const context = await browser.newContext({ viewport: VIEWPORT })
    const page = await context.newPage()

    await page.addInitScript(() => {
      const eventEntries = []
      const rafSamples = []
      let inputPhaseStart = Infinity
      let activePhase = null
      let rafId = null
      let prevTs = null
      let frameDeltas = []

      if (typeof PerformanceObserver === 'function') {
        try {
          const observer = new PerformanceObserver((list) => {
            for (const entry of list.getEntries()) {
              if (entry.startTime < inputPhaseStart) continue
              const target = entry.target
              const targetLabel = target
                ? `${target.tagName || 'NODE'}${target.dataset?.testid ? `[data-testid="${target.dataset.testid}"]` : target.className ? `.${String(target.className).trim().split(/\s+/)[0]}` : ''}`
                : null
              eventEntries.push({
                name: entry.name,
                startTime: Number(entry.startTime.toFixed(3)),
                duration: Number(entry.duration.toFixed(3)),
                inputDelay: Number(Math.max(0, entry.processingStart - entry.startTime).toFixed(3)),
                processingDuration: Number(Math.max(0, entry.processingEnd - entry.processingStart).toFixed(3)),
                presentationDelay: Number(Math.max(0, entry.startTime + entry.duration - entry.processingEnd).toFixed(3)),
                interactionId: entry.interactionId || 0,
                target: targetLabel,
              })
            }
          })
          observer.observe({ type: 'event', buffered: true, durationThreshold: 0 })
        } catch {
          // Event Timing unavailable in this runtime.
        }
      }

      const recordRafInput = (type) => (event) => {
        if (performance.now() < inputPhaseStart) return
        const started = event.timeStamp || performance.now()
        requestAnimationFrame((frameTs) => {
          const latency = Math.max(0, frameTs - started)
          rafSamples.push({
            type,
            latency_ms: Number(latency.toFixed(3)),
          })
        })
      }
      window.addEventListener('pointerup', recordRafInput('pointerup'), true)
      window.addEventListener('keydown', recordRafInput('keydown'), true)

      window.__leafPerf = {
        startFrames(phase) {
          if (rafId !== null) cancelAnimationFrame(rafId)
          activePhase = phase
          prevTs = null
          frameDeltas = []
          const tick = (ts) => {
            if (prevTs !== null) frameDeltas.push(Number((ts - prevTs).toFixed(3)))
            prevTs = ts
            rafId = requestAnimationFrame(tick)
          }
          rafId = requestAnimationFrame(tick)
        },
        stopFrames() {
          if (rafId !== null) cancelAnimationFrame(rafId)
          rafId = null
          activePhase = null
          return frameDeltas.slice()
        },
        markInputPhaseStart() {
          inputPhaseStart = performance.now()
          eventEntries.length = 0
          rafSamples.length = 0
        },
        collectInputTiming() {
          return {
            event_entries: eventEntries.slice(),
            raf_samples: rafSamples.slice(),
            active_phase: activePhase,
          }
        },
      }
    })

    let renderedLog = null
    const pageErrors = []
    page.on('console', (msg) => {
      const text = msg.text()
      if (text.includes('[CADViewport] rendered')) renderedLog = text
    })
    page.on('pageerror', (err) => {
      pageErrors.push(err.message)
    })

    await page.route('**/sample.intake.json', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json; charset=utf-8',
        body: fixtureJson,
      })
    })

    const loadStart = performance.now()
    await page.goto(`${origin}/try?demo=1`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('.viewer-canvas canvas', { timeout: 60_000 })
    await page.waitForFunction(() => {
      const mount = document.querySelector('.viewer-canvas')
      return Boolean(mount?.dataset?.cameraPosition)
    }, { timeout: 60_000 })
    const initialReadyMs = performance.now() - loadStart

    // Allow shaders and initial frames to settle before measuring pan/zoom.
    await sleep(600)

    const envInfo = await page.evaluate(() => {
      const mount = document.querySelector('.viewer-canvas')
      const canvas = mount?.querySelector('canvas')
      const gl = canvas?.getContext('webgl2') || canvas?.getContext('webgl')
      const ext = gl?.getExtension('WEBGL_debug_renderer_info')
      const rect = canvas?.getBoundingClientRect()
      const cx = rect ? rect.left + rect.width * 0.5 : 0
      const cy = rect ? rect.top + rect.height * 0.5 : 0
      return {
        webgl_renderer: gl
          ? (ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER))
          : 'none',
        canvas_box: rect ? { x: rect.x, y: rect.y, width: rect.width, height: rect.height } : null,
        center_is_canvas: document.elementFromPoint(cx, cy) === canvas,
        device_pixel_ratio: window.devicePixelRatio,
      }
    })

    if (!envInfo.canvas_box || envInfo.canvas_box.width <= 0 || envInfo.canvas_box.height <= 0) {
      throw new Error('Viewer canvas did not lay out with non-zero dimensions')
    }
    if (!envInfo.center_is_canvas) {
      throw new Error('Viewer canvas center is occluded by another element')
    }

    let cdp = null
    if (opts.profile) {
      cdp = await context.newCDPSession(page)
      await cdp.send('Profiler.enable')
      await cdp.send('Profiler.setSamplingInterval', { interval: 200 })
    }

    if (cdp) await cdp.send('Profiler.start')
    const panRaw = await runPanPhase(page, envInfo.canvas_box, opts.panMs)
    const panProfile = cdp ? summarizeCpuProfile((await cdp.send('Profiler.stop')).profile) : null

    await sleep(300)

    if (cdp) await cdp.send('Profiler.start')
    const zoomRaw = await runZoomPhase(page, envInfo.canvas_box, opts.zoomMs)
    const zoomProfile = cdp ? summarizeCpuProfile((await cdp.send('Profiler.stop')).profile) : null

    await sleep(300)

    const inputRaw = await runInputPhase(page, envInfo.canvas_box)

    const panSummary = summarizeFrames(panRaw.deltas, panRaw.wallMs)
    const zoomSummary = summarizeFrames(zoomRaw.deltas, zoomRaw.wallMs)
    const combinedSummary = summarizeFrames(
      panRaw.deltas.concat(zoomRaw.deltas),
      panRaw.wallMs + zoomRaw.wallMs,
    )
    const inputSummary = summarizeInputTiming(inputRaw)

    const canvasBudgetMs = budgets?.budgets?.canvas_frame_p95_ms ?? 16.6
    const inpBudgetMs = budgets?.budgets?.command_bar_inp_p75_ms ?? 200

    const result = {
      schema: 'leaf.frame-budget-advisory.v1',
      advisory: true,
      measured_at: new Date().toISOString(),
      source_sha: gitSha(),
      budgets_reference: budgets ? {
        path: 'web/e2e/perf-budgets.json',
        schema: budgets.schema,
        canvas_frame_p95_ms: canvasBudgetMs,
        command_bar_inp_p75_ms: inpBudgetMs,
        per02_frame_threshold_ms: FRAME_BUDGET_MS,
        per01_answer_target_ms: 100,
      } : null,
      machine: {
        hostname: os.hostname(),
        platform: os.platform(),
        release: os.release(),
        arch: os.arch(),
        cpu: os.cpus()[0]?.model || 'unknown',
        logical_cpus: os.cpus().length,
        memory_gb: round3(os.totalmem() / (1024 ** 3)),
        node: process.version,
        browser: `Chromium ${browser.version()}`,
        headless: !opts.headed,
        viewport: VIEWPORT,
        device_pixel_ratio: envInfo.device_pixel_ratio,
        webgl_renderer: envInfo.webgl_renderer,
      },
      fixture: {
        ...fixtureStats,
        viewer_rendered_log: renderedLog,
        initial_ready_ms: round3(initialReadyMs),
      },
      frames: {
        combined: combinedSummary,
        pan: {
          ...panSummary,
          input_steps: panRaw.inputSteps,
          camera_moved: panRaw.cameraMoved,
          camera_before: panRaw.cameraBefore,
          camera_after: panRaw.cameraAfter,
        },
        zoom: {
          ...zoomSummary,
          input_steps: zoomRaw.inputSteps,
          zoom_changed: zoomRaw.zoomChanged,
          zoom_ratio_range: zoomRaw.zoomRatioRange,
          px_per_1000u_before: zoomRaw.scaleBefore,
          px_per_1000u_min: zoomRaw.scaleMin,
          px_per_1000u_max: zoomRaw.scaleMax,
          px_per_1000u_after: zoomRaw.scaleAfter,
        },
      },
      input: inputSummary,
      advisory_status: {
        per02_pan_p95_le_16_7ms: panSummary.p95_ms !== null && panSummary.p95_ms <= FRAME_BUDGET_MS,
        per02_zoom_p95_le_16_7ms: zoomSummary.p95_ms !== null && zoomSummary.p95_ms <= FRAME_BUDGET_MS,
        per02_combined_p95_le_16_7ms: combinedSummary.p95_ms !== null && combinedSummary.p95_ms <= FRAME_BUDGET_MS,
        per02_combined_p95_le_budget: combinedSummary.p95_ms !== null && combinedSummary.p95_ms <= canvasBudgetMs,
        per01_inp_p75_le_200ms: inputSummary.inp_p75_ms === null ? true : inputSummary.inp_p75_ms <= inpBudgetMs,
        per01_inp_max_lt_100ms: inputSummary.inp_max_ms === null ? true : inputSummary.inp_max_ms < 100,
      },
      page_errors: pageErrors,
      ...(opts.profile ? { cpu_profile: { pan: panProfile, zoom: zoomProfile } } : {}),
    }

    mkdirSync(path.dirname(opts.outPath), { recursive: true })
    writeFileSync(opts.outPath, `${JSON.stringify(result, null, 2)}\n`, 'utf8')

    const lines = [
      'Full Studio Frame Budget and Input Measurement (Advisory, non-gating)',
      `Machine: ${result.machine.hostname} | ${result.machine.cpu} (${result.machine.logical_cpus} CPUs, ${result.machine.memory_gb} GB) | ${result.machine.browser}`,
      `WebGL: ${result.machine.webgl_renderer}`,
      `Fixture: ${fixtureStats.total_entities} entities (${fixtureStats.polylines} polylines, ${fixtureStats.inserts} inserts, ${fixtureStats.faces3d} faces3d, ${(fixtureStats.json_bytes / (1024 * 1024)).toFixed(2)} MB JSON)`,
      `Viewer: ${renderedLog || 'no [CADViewport] log captured'} (ready in ${result.fixture.initial_ready_ms} ms)`,
      `Pan (${opts.panMs} ms):  frames=${panSummary.frame_count} fps=${panSummary.fps} p50=${panSummary.p50_ms} ms p95=${panSummary.p95_ms} ms over_16.7ms=${panSummary.over_16_7ms_pct}% (${panSummary.over_16_7ms_count}/${panSummary.frame_count}) camera_moved=${panRaw.cameraMoved}`,
      `Zoom (${opts.zoomMs} ms): frames=${zoomSummary.frame_count} fps=${zoomSummary.fps} p50=${zoomSummary.p50_ms} ms p95=${zoomSummary.p95_ms} ms over_16.7ms=${zoomSummary.over_16_7ms_pct}% (${zoomSummary.over_16_7ms_count}/${zoomSummary.frame_count}) zoom_changed=${zoomRaw.zoomChanged} range=${zoomRaw.zoomRatioRange ?? 'n/a'}x`,
      `Combined:    frames=${combinedSummary.frame_count} fps=${combinedSummary.fps} p50=${combinedSummary.p50_ms} ms p95=${combinedSummary.p95_ms} ms over_16.7ms=${combinedSummary.over_16_7ms_pct}% (${combinedSummary.over_16_7ms_count}/${combinedSummary.frame_count})`,
      `Input / INP: dispatched=${inputSummary.total_interactions_dispatched} (clicks=${inputSummary.clicks_dispatched}, keys=${inputSummary.keystrokes_dispatched}) observed_interactions=${inputSummary.observed_interaction_count} INP_p75=${inputSummary.inp_p75_ms ?? 'n/a'} ms INP_max=${inputSummary.inp_max_ms ?? 'n/a'} ms raf_p75=${inputSummary.raf_input_p75_ms ?? 'n/a'} ms`,
      `JSON result: ${opts.outPath}`,
    ]
    process.stdout.write(`${lines.join('\n')}\n`)
    return 0
  } finally {
    await browser.close()
    await new Promise((resolve) => server.close(resolve))
  }
}

if (import.meta.url === pathToFileURL(process.argv[1] || '').href) {
  try {
    process.exitCode = await main()
  } catch (error) {
    process.stderr.write(`[measure-frame-budget] ${error?.message || error}\n`)
    process.exitCode = 1
  }
}
