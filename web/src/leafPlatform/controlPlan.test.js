// Parity invariant for the shared tool UI control catalog (catalogVersion 1): the copied catalog,
// fixture and expected plan are byte-identical to every other host's copy, and this host's
// planControls returns exactly the expected plan. A drift here means Studio and AutoCAD would
// draw the same tool differently.
import { describe, expect, it } from 'vitest'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { planControls, resolveWidget } from './controlPlan.js'

const here = dirname(fileURLToPath(import.meta.url))
const files = {
  catalog: join(here, 'ui-widget-catalog.json'),
  fixture: join(here, '__fixtures__', 'ui-parity', 'tool.json'),
  expected: join(here, '__fixtures__', 'ui-parity', 'expected.json'),
}
const SHA256 = {
  catalog: '53bd9d7270fca63077800061ed80f5c71e89dceaa48e9303eb9707d740e92141',
  fixture: 'ecaf6d7e8020eaa6c11defca4056e9c3ce0ede35304f9130f9cd7155b4e041e6',
  expected: '6eef12ef2799656436f602d461bdcf3004aa9c9aaa2796ee9e483cbb4b0072d3',
}
const read = (key) => readFileSync(files[key])

describe('ui control catalog parity', () => {
  it.each(Object.keys(SHA256))('%s matches the frozen contract sha256', (key) => {
    expect(createHash('sha256').update(read(key)).digest('hex')).toBe(SHA256[key])
  })

  it('planControls(fixture.params) equals the expected plan', () => {
    const fixture = JSON.parse(read('fixture').toString('utf8'))
    const expected = JSON.parse(read('expected').toString('utf8'))
    // JSON.parse yields one number type, so 5 and 5.0 already compare equal.
    expect(planControls(fixture.params)).toEqual(expected)
  })

  it('resolveWidget takes the first supported widget in [widget, ...fallback]', () => {
    const row = { widget: 'slider', fallback: ['number', 'text'] }
    expect(resolveWidget(row, new Set(['slider', 'number', 'text']))).toBe('slider')
    expect(resolveWidget(row, ['number', 'text'])).toBe('number')
    expect(resolveWidget(row, ['checkbox'])).toBe(null)
  })
})
