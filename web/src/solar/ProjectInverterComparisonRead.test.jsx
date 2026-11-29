import React from 'react'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { afterEach, expect, it, vi } from 'vitest'
import ProjectSolarReadPanel from './ProjectSolarReadPanel.jsx'
import { createSolarProjectClient } from './solarProjectClient.js'

afterEach(cleanup)

const binding = {
  kind: 'project',
  organization_id: '11111111-1111-4111-8111-111111111111',
  project_id: '22222222-2222-4222-8222-222222222222',
  drawing_id: '33333333-3333-4333-8333-333333333333',
  input_version_id: '44444444-4444-4444-8444-444444444444',
}
const authorityKey = 'solar-read-test'
const digest = `sha256:${'c'.repeat(64)}`
const name = 'solar-assignment-report'
const { record } = JSON.parse(readFileSync('../server/solar_tools/solar_assignment_report.json', 'utf8'))
const tool = { name, catalog_digest: digest, params: record.params, availability: { runnable: true } }

function group(ref, total, circuitTag, cold) {
  return {
    capacity: { inverter_ref: ref, total_dc_inputs: total, occupied_inputs: 1, spare_inputs: total - 1 },
    strings: [{
      inverter_ref: ref, string_ref: `string-${ref}`, circuit_tag: circuitTag, module_count: 14,
      cold_dc_limit: cold,
      hot_mppt_window: { status: 'unverified', reason: 'vmp_temperature_model_required' },
    }],
  }
}

const pass = { status: 'pass', voc_v: 730, saved_inverter_max_dc_v: 800 }
const fail = { status: 'fail', voc_v: 821, saved_inverter_max_dc_v: 800 }
const unverified = { status: 'unverified', reason: 'valid_circuit_and_inverter_required' }

async function readComparison(groups, least) {
  const output = {
    schema: 'leaf.solar-assignment-report.v1', status: 'saved', expected_rev: 5, committed: false,
    saved_state: {
      assignments: groups.flatMap(({ strings }) => strings.map(({ string_ref, inverter_ref, circuit_tag }, index) => (
        { string_ref, inverter_ref, circuit_tag, input_number: index + 1 }
      ))),
      unassigned_string_refs: [],
      collector_capacity: groups.map(({ capacity }) => capacity),
    },
    electrical_suitability: { status: 'unknown', reason: 'mppt_voltage_current_limits_not_verified' },
    ...(least ? { inverter_comparison: { design_min_temp_c: -2.7, least_utilized_inverter_refs: least, groups } } : {}),
  }
  const { organization_id, project_id, drawing_id, input_version_id } = binding
  const result = {
    schema: 'leaf.solar-project-read.v1', adapter: 'project-local-graph-read',
    organization_id, project_id, drawing_id, input_version_id,
    head_version_id: input_version_id, is_head: true, current_required: true, drawing_changed: false,
    tool: name, tool_manifest_sha256: digest, graph_project_id: 'graph-test',
    input_intake_sha256: 'a'.repeat(64), graph_sha256: 'b'.repeat(64),
    request_sha256: 'd'.repeat(64), output_sha256: 'e'.repeat(64),
    output_bytes: Buffer.byteLength(JSON.stringify(output)), output,
  }
  const fetchImpl = vi.fn(async () => Response.json({ result }))
  const projectClient = createSolarProjectClient({ fetchImpl })
  projectClient.setScope(binding, authorityKey)
  const projectCatalog = { binding, authorityKey, client: projectClient,
    families: [{ capabilities: [tool] }], isCurrent: () => true }
  const save = vi.fn()
  render(<ProjectSolarReadPanel tool={tool} solarBinding={binding} authorityKey={authorityKey}
    projectClient={projectClient} projectCatalog={projectCatalog} isCurrent={() => true} save={save} />)
  fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '5' } })
  fireEvent.change(screen.getByRole('combobox', { name: 'Mode' }), { target: { value: '0' } })
  const inverterRefs = least ? ['inverter-a', 'inverter-b'] : null
  if (inverterRefs) {
    fireEvent.change(screen.getByRole('textbox', { name: 'Inverter refs' }), {
      target: { value: JSON.stringify(inverterRefs) },
    })
  }
  fireEvent.click(screen.getByRole('button', { name: 'Read project output' }))
  const view = await screen.findByTestId('solar-read-result')
  expect(fetchImpl).toHaveBeenCalledOnce()
  const [url, init] = fetchImpl.mock.calls[0]
  expect(url).toBe(`/api/projects/${project_id}/drawings/${drawing_id}/versions/${input_version_id}/solar-reads`)
  expect(JSON.parse(init.body)).toEqual({ tool: name, catalog_digest: digest, current: true,
    params: { drawing_id, expected_rev: 5, mode: 'saved', ...(inverterRefs ? { inverter_refs: inverterRefs } : {}) } })
  expect(save).not.toHaveBeenCalled()
  return within(view)
}

it('shows both groups when occupied input share is tied', async () => {
  const view = await readComparison([
    group('inverter-a', 4, '+A/1', pass), group('inverter-b', 4, '+B/1', pass),
  ], ['inverter-a', 'inverter-b'])
  const least = view.getByRole('row', { name: 'Least utilized inverters (tie) inverter-a, inverter-b' })
  expect(within(least).getByRole('cell').textContent).toBe('inverter-a, inverter-b')
})

it('identifies the least utilized group by occupied share', async () => {
  const view = await readComparison([
    group('inverter-b', 8, '+B/1', pass), group('inverter-a', 4, '+A/1', pass),
  ], ['inverter-b'])
  const least = view.getByRole('row', { name: 'Least utilized inverter inverter-b' })
  expect(within(least).getByRole('cell').textContent).toBe('inverter-b')
  const capacity = view.getByRole('region', { name: 'DC inputs' })
  expect(within(capacity).getByRole('row', { name: 'inverter-b 1 7 8' })).toBeTruthy()
  expect(within(capacity).getByRole('row', { name: 'inverter-a 1 3 4' })).toBeTruthy()
})

it('shows an out-of-range string and a different string with missing voltage evidence', async () => {
  const view = await readComparison([
    group('inverter-a', 4, '+A/1', fail), group('inverter-b', 4, '+B/1', unverified),
  ], ['inverter-a', 'inverter-b'])
  const voltage = within(view.getByRole('region', { name: 'String voltage' }))
  const failed = voltage.getByRole('row', { name: /\+A\/1/ })
  const missing = voltage.getByRole('row', { name: /\+B\/1/ })
  expect(within(failed).getByText('Out of range · 821 V exceeds 800 V')).toBeTruthy()
  expect(within(missing).getByText('Unverified · valid circuit and inverter evidence required')).toBeTruthy()
  for (const row of [failed, missing]) {
    expect(within(row).getByText('Unverified · MPPT temperature model required')).toBeTruthy()
  }
})

it('keeps the saved assignment display for a read without inverter refs', async () => {
  const view = await readComparison([group('inverter-a', 4, '+A/1', pass)])
  const assignments = within(view.getByRole('region', { name: 'Assignments' }))
  expect(assignments.getByRole('row', { name: 'string-inverter-a inverter-a +A/1 1' })).toBeTruthy()
  expect(view.queryByRole('region', { name: 'DC inputs' })).toBeNull()
})
