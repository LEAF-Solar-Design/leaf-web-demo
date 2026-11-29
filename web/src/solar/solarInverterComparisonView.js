const COLD_REASONS = Object.freeze({
  conventional_direct_string_required: 'conventional direct string required',
  global_module_voltage_required: 'one global module sizing record required',
  invalid_module_voltage: 'module voltage evidence is invalid',
  inverter_binding_required: 'string has no saved inverter binding',
  inverter_dc_voltage_limit_required: 'saved inverter DC voltage limit required',
  sizing_confirmation_required: 'confirmed module sizing required',
  valid_circuit_and_inverter_required: 'valid circuit and inverter evidence required',
})

const isRef = (value) => typeof value === 'string' && value.trim().length > 0
const isCount = (value) => Number.isSafeInteger(value) && value >= 0
const isVoltage = (value) => Number.isFinite(value) && value > 0
const volts = (value) => `${value} V`

function coldCheck(check) {
  const { status, reason, voc_v: voc, saved_inverter_max_dc_v: limit } = check ?? {}
  if (status === 'unverified' && Object.hasOwn(COLD_REASONS, reason)) {
    return `Unverified · ${COLD_REASONS[reason]}`
  }
  if (isVoltage(voc) && isVoltage(limit)) {
    if (status === 'fail' && voc > limit) return `Out of range · ${volts(voc)} exceeds ${volts(limit)}`
    if (status === 'pass' && voc <= limit) return `Pass · ${volts(voc)} (limit ${volts(limit)})`
  }
  return 'Unverified · sufficient cold voltage evidence required'
}

function hotCheck(check) {
  return check?.status === 'unverified' && check.reason === 'vmp_temperature_model_required'
    ? 'Unverified · MPPT temperature model required'
    : 'Unverified · sufficient hot voltage evidence required'
}

// Shape the saved report into fields and table rows for the standard read result renderer.
export function inverterComparisonView(report) {
  const unavailable = { comparison_status: 'Saved inverter comparison could not be shown.' }
  const { design_min_temp_c: temperature, least_utilized_inverter_refs: least, groups } = report ?? {}
  if (!Array.isArray(groups) || groups.length < 2 || !Array.isArray(least) || !least.length ||
      new Set(least).size !== least.length) return unavailable

  const inverterRefs = new Set()
  const dcInputs = []
  const stringVoltage = []
  for (const group of groups) {
    const { inverter_ref: inverter, occupied_inputs: occupied, spare_inputs: spare,
      total_dc_inputs: total } = group?.capacity ?? {}
    if (!isRef(inverter) || inverterRefs.has(inverter) || !isCount(occupied) || !isCount(spare) ||
        !isCount(total) || total === 0 || occupied + spare !== total || !Array.isArray(group.strings)) {
      return unavailable
    }
    inverterRefs.add(inverter)
    dcInputs.push({ inverter, occupied, spare, total })
    for (const string of group.strings) {
      if (string?.inverter_ref !== inverter || !isRef(string.string_ref) ||
          typeof string.circuit_tag !== 'string' || !isCount(string.module_count)) return unavailable
      stringVoltage.push({
        inverter,
        circuit: string.circuit_tag || string.string_ref,
        modules: string.module_count,
        cold_DC_limit: coldCheck(string.cold_dc_limit),
        hot_MPPT_window: hotCheck(string.hot_mppt_window),
      })
    }
  }
  if (!least.every((ref) => inverterRefs.has(ref))) return unavailable
  return {
    [least.length === 1 ? 'least_utilized_inverter' : 'least_utilized_inverters_(tie)']: least,
    design_minimum_temperature: Number.isFinite(temperature) ? `${temperature} °C` : 'Unverified',
    DC_inputs: dcInputs,
    ...(stringVoltage.length ? { string_voltage: stringVoltage } : { string_voltage: 'No strings on these inverters.' }),
  }
}
