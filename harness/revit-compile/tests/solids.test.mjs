import test from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { buildSolids } from '../../../web/src/components/converse/revitSolids.js'

test('selected 10 x 8 footprint becomes two levels of measurable solids', () => {
  const result = JSON.parse(execFileSync('dotnet', [
    'bin/Release/net8.0/linux-x64/revit-check.dll', 'run', 'fixtures/footprint-storeys',
    '--emulate', '--seed', 'tests/footprint.json',
  ], { cwd: new URL('../', import.meta.url), encoding: 'utf8' }))
  assert.equal(result.ok, true)
  const { solids, skipped } = buildSolids(result.delta)
  assert.equal(skipped, 0)
  assert.equal(solids.length, 10)
  assert.deepEqual(solids.map(m => m.userData.uniqueId), result.returned.elements)
  const floors = solids.filter(m => m.userData.type === 'Floor')
  assert.deepEqual(floors.map(m => m.userData.area), [80, 80])
  const ranges = solids.map(({ geometry }) => {
    geometry.computeBoundingBox()
    return [geometry.boundingBox.min.z, geometry.boundingBox.max.z].map(v => +v.toFixed(4))
  })
  assert.deepEqual(ranges, [[-0.2, 0], ...Array(4).fill([0, 3.2]), [3, 3.2], ...Array(4).fill([3.2, 6.2])])
})
