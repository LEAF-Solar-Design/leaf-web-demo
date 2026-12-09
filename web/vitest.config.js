/**
 * Component test runner for the web workspace.
 *
 * This workspace previously had NO unit test infrastructure — only Playwright
 * e2e specs, which cannot exercise a component's failure branches (a rejected
 * decision, an empty proposal, untrusted text) without standing up a whole app
 * and a backend. Those branches are exactly where the T1 operator card's
 * safety lives, so they need a runner that can drive them directly.
 *
 * Deliberately narrow: `include` covers unit specs colocated with source only.
 * The e2e/ directory stays Playwright's — pointing vitest at it would collect
 * specs written for a different runner and fail confusingly.
 */
import { readFileSync, statSync } from 'node:fs'
import { defineConfig } from 'vitest/config'
import { scaleTimeout } from './src/testTimeScale.js'

// Specs that import scripts/next-fence-fixtures.mjs share two real `next build`
// exports through one per-machine cache. Vitest's default sharding hashes file
// paths, which put the five fence specs on four of the six --shard=k/6 runs, and
// every one of those CI shards paid for its own builds. Keep all of them on one
// shard; every other spec keeps Vitest's own hash partition. Each shard process
// computes the same partition from the same file list, so the union of shards
// still covers every spec exactly once.
export const NEXT_FENCE_SHARD = 1
const NEXT_FENCE_IMPORT = /['"][./]*(?:scripts\/)?next-fence-fixtures\.mjs['"]/
const specPath = spec => (Array.isArray(spec) ? spec[1] : spec.moduleId)
function importsNextFence(spec) {
  try {
    return NEXT_FENCE_IMPORT.test(readFileSync(specPath(spec), 'utf8'))
  } catch {
    return false // an unreadable spec keeps Vitest's own placement
  }
}
function specWeight(spec) {
  const path = specPath(spec)
  let bytes = 4096
  try { bytes = statSync(path).size } catch { /* fallback weight */ }
  // .test.jsx specs boot jsdom + RTL + React; weight both startup and test volume.
  return bytes + (path.endsWith('.jsx') ? 12_000 : 2_000)
}
const NEXT_FENCE_BUILD_WEIGHT = 180_000
// vitest/node loads only when Vitest actually sorts or shards, so importing
// this config (src/testTimeScale.test.js does) stays cheap inside a worker.
async function baseSequencer(ctx) {
  const { BaseSequencer } = await import('vitest/node')
  return new BaseSequencer(ctx)
}
export class NextFenceShardSequencer {
  constructor(ctx) {
    this.ctx = ctx
  }

  async sort(files) {
    return (await baseSequencer(this.ctx)).sort(files)
  }

  async shard(files) {
    const { index, count } = this.ctx.config.shard
    const fences = files.filter(importsNextFence)
    const rest = files.filter(spec => !fences.includes(spec))
    const buckets = Array.from({ length: count }, () => [])
    const loads = new Array(count).fill(0)
    if (fences.length > 0 && NEXT_FENCE_SHARD >= 1 && NEXT_FENCE_SHARD <= count) {
      buckets[NEXT_FENCE_SHARD - 1].push(...fences)
      loads[NEXT_FENCE_SHARD - 1] += NEXT_FENCE_BUILD_WEIGHT
    } else if (fences.length > 0) {
      rest.push(...fences)
    }
    const weighted = rest
      .map(spec => ({ spec, weight: specWeight(spec), key: specPath(spec) }))
      .sort((a, b) => (b.weight - a.weight) || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0))
    for (const item of weighted) {
      let best = 0
      for (let i = 1; i < count; i += 1) {
        if (loads[i] < loads[best]) best = i
      }
      buckets[best].push(item.spec)
      loads[best] += item.weight
    }
    return buckets[index - 1] ?? []
  }
}

// Vitest 3 checks these globs against every related input, including the
// wrapper's always-included readers. Only the wrapper has already checked the
// actual diff against these boundaries; direct CLI invocations keep the globs.
const verifiedRelated = process.env.LEAF_VITEST_VERIFIED_RELATED === '1'
  && process.env.LEAF_CI_FULL !== '1' && process.argv.includes('related')

export default defineConfig({
  resolve: { dedupe: ['react', 'react-dom', 'zod', 'recharts'] },
  // The automatic JSX runtime, matching how vite builds the app. Without it
  // JSX compiles to React.createElement and every spec dies on "React is not
  // defined" — a failure about the runner, not the component.
  esbuild: { jsx: 'automatic' },
  test: {
    // LEAF_TEST_TIME_SCALE scales harness ceilings for slower CI workers.
    testTimeout: scaleTimeout(5_000),
    hookTimeout: scaleTimeout(10_000),
    environment: 'jsdom',
    // Worker threads avoid a separate Node process for each worker while keeping file isolation.
    pool: 'threads',
    globals: false, // explicit imports; a global `expect` hides where it came from
    include: ['src/**/*.test.{js,jsx}'],
    exclude: ['e2e/**', 'node_modules/**', 'dist/**'],
    setupFiles: ['./vitest.setup.js'],
    // The Python wrapper also enforces these boundaries before graph selection.
    forceRerunTriggers: verifiedRelated ? [] : [
      '**/vitest.config.*', '**/vite.config.*', '**/*config*', '**/*setup*',
      '**/package.json', '**/*lock*', '**/fixtures/**', '**/__fixtures__/**',
      '**/mocks/**', '**/__mocks__/**', '**/public/**', '**/vendor/**',
      '**/generated/**', '**/__generated__/**', '**/*generated*', '**/wasm/**',
      '**/test-utils/**', '**/testing/**', '**/*fixture*', '**/*mock*',
      '**/testTimeScale.*', '**/*testHarness*', '../contract/**', '../scripts/**',
    ],
    restoreMocks: true,
    sequence: { sequencer: NextFenceShardSequencer },
  },
})
