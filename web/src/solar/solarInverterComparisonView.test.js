// @vitest-environment node
import { expect, it } from 'vitest'
import { inverterComparisonView } from './solarInverterComparisonView.js'

function group(ref, total, strings = []) {
  return {
    capacity: { inverter_ref: ref, total_dc_inputs: total, occupied_inputs: strings.length,
      spare_inputs: total - strings.length },
    strings,
  }
}

function string(cold, hot = { status: 'unverified', reason: 'vmp_temperature_model_required' }) {
  return { inverter_ref: 'a', string_ref: 'S1', circuit_tag: '+A/1', module_count: 14,
    cold_dc_limit: cold, hot_mppt_window: hot }
}

function comparison(groups, least = ['a', 'b'], temperature = -2.7) {
  return { design_min_temp_c: temperature, least_utilized_inverter_refs: least, groups }
}

it('keeps empty inverters tied and lists their different input counts', () => {
  expect(inverterComparisonView(comparison([group('a', 8), group('b', 12)]))).toEqual({
    'least_utilized_inverters_(tie)': ['a', 'b'],
    design_minimum_temperature: '-2.7 °C',
    DC_inputs: [
      { inverter: 'a', occupied: 0, spare: 8, total: 8 },
      { inverter: 'b', occupied: 0, spare: 12, total: 12 },
    ],
    string_voltage: 'No strings on these inverters.',
  })
})

it.each([
  [{ status: 'fail', voc_v: 821, saved_inverter_max_dc_v: 800 }, 'Out of range · 821 V exceeds 800 V'],
  [{ status: 'pass', voc_v: 800, saved_inverter_max_dc_v: 800 }, 'Pass · 800 V (limit 800 V)'],
  [{ status: 'unverified', reason: 'valid_circuit_and_inverter_required' },
    'Unverified · valid circuit and inverter evidence required'],
  [{ status: 'pass', voc_v: 821, saved_inverter_max_dc_v: 800 },
    'Unverified · sufficient cold voltage evidence required'],
])('shows each cold disposition and preserves missing hot evidence', (cold, text) => {
  const view = inverterComparisonView(comparison([group('a', 8, [string(cold)]), group('b', 12)], ['b']))
  expect(view.least_utilized_inverter).toEqual(['b'])
  expect(view.string_voltage).toEqual([{
    inverter: 'a', circuit: '+A/1', modules: 14, cold_DC_limit: text,
    hot_MPPT_window: 'Unverified · MPPT temperature model required',
  }])
})

it('refuses a report that names a least utilized inverter outside the report', () => {
  expect(inverterComparisonView(comparison([group('a', 8), group('b', 12)], ['c'])))
    .toEqual({ comparison_status: 'Saved inverter comparison could not be shown.' })
})
