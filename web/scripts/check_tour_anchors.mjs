import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { PRODUCT_SURFACES } from '../src/site/productSurfaces.js'

describe('tour anchors: the contract names anchors that exist (slice 4b)', () => {
  it('at least one surface declares a stage map and every studio surface declares the console map', () => {
    const stage = PRODUCT_SURFACES.filter((s) => s.contract.tourAnchors.stage !== null).map((s) => s.id)
    assert.deepEqual(stage, ['cad'])
    for (const s of PRODUCT_SURFACES.filter((s) => s.contract.scene === 'app')) {
      assert.ok(s.contract.tourAnchors.console && Object.keys(s.contract.tourAnchors.console).length > 0, `${s.id} console map`)
    }
  })
})
