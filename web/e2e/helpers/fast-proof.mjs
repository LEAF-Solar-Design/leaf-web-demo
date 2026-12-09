/**
 * Canonical fast-path configuration for mocked-API Playwright proof specs.
 *
 * Disables per-test video and trace encoding (preserving failure screenshots)
 * and enables reduced motion so transitions/animations do not stall assertions.
 *
 * Usage:
 *   import { expect, test } from '@playwright/test'
 *   import { configureFastParallelProof } from './helpers/fast-proof.mjs'
 *
 *   configureFastParallelProof(test)
 */
export const FAST_PROOF_USE = Object.freeze({
  trace: 'off',
  video: 'off',
  reducedMotion: 'reduce',
})

/**
 * Apply FAST_PROOF_USE and parallel execution mode to a Playwright spec file.
 *
 * @param {import('@playwright/test').TestType} test - Playwright `test` object
 * @param {Record<string, unknown>} [overrides] - Optional extra `test.use(...)` overrides
 */
export function configureFastParallelProof(test, overrides = {}) {
  test.use({ ...FAST_PROOF_USE, ...overrides })
  test.describe.configure({ mode: 'parallel' })
}
