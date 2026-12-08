// @vitest-environment jsdom
// vitest.setup.js configures Testing Library only where a DOM exists, so this
// check of that wiring runs in jsdom. The pure parser cases stay in
// testTimeScale.test.js under the node environment.
import { describe, expect, it } from 'vitest'
import { getConfig } from '@testing-library/react'
import { scaleTimeout } from './testTimeScale.js'

describe('scaleTimeout', () => {
  it('scales the Testing Library async default in setup', () => {
    expect(getConfig().asyncUtilTimeout).toBe(scaleTimeout(1000))
  })
})
