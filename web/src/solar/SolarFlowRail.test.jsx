import React from 'react'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import SolarFlowRail from './SolarFlowRail.jsx'
import { recordProjectSolarFlowRun } from './solarFlowModel.js'

afterEach(cleanup)

// Staging re-walk B (12-06): Homeruns committed rev 3 to 4, yet the rail kept 'Homeruns Blocked' and
// 'Equipment Review inputs Resume here', because the head's ordinary catalog lists every row unadmitted.
it('a committed Homeruns run updates the project rail on the new graph revision', () => {
  const ids = { kind: 'project', organization_id: '11111111-1111-1111-1111-111111111111',
    project_id: '22222222-2222-2222-2222-222222222222', drawing_id: '33333333-3333-3333-3333-333333333333' }
  const before = { ...ids, input_version_id: '44444444-4444-4444-4444-444444444444' }
  const after = { ...ids, input_version_id: '55555555-5555-5555-5555-555555555555' }
  const unadmitted = { entitled: true, implemented: true, engine_ready: true, input_ready: false, runnable: false,
    admission_checked: false, admission: null, refusal_reasons: ['project_request_required'] }
  const families = () => [{ capabilities: ['solar-assign-equipment', 'solar-homeruns'].map((name, index) => ({ name,
    catalog_digest: 'sha256:' + 'a'.repeat(64), params: { type: 'object', properties: {} },
    solar: { schema: 'leaf.solar-tool-view.v1', name, family: 'electrical', wave: 1, order: 70 + index * 10,
      entitlement: 'run_write', interaction: { mode: 'form' } }, availability: { ...unadmitted } })) }]
  let scope = before
  const client = { getSnapshot: () => ({ binding: scope, authorityKey: 'session-1' }), subscribe: () => () => {} }
  const propsFor = (binding, projectRunMemory = null) => ({ solarBinding: binding, authorityKey: 'session-1', projectClient: client,
    projectCatalog: { binding, authorityKey: 'session-1', client, families: families(), isCurrent: () => true },
    projectRunMemory, onOpenStep: vi.fn() })
  const step = (name) => document.getElementById(`solar-step-${name}`)
  const view = render(<SolarFlowRail {...propsFor(before)} />)
  expect(step('solar-homeruns').textContent).toBe('HomerunsBlocked')
  expect(step('solar-assign-equipment').getAttribute('aria-current')).toBe('step')

  const memory = recordProjectSolarFlowRun(null, { binding: before, authorityKey: 'session-1', tool: 'solar-homeruns' },
    { terminal: true, ok: true })
  scope = after
  view.rerender(<SolarFlowRail {...propsFor(after, memory)} />)
  const homeruns = step('solar-homeruns')
  expect(homeruns.closest('li').getAttribute('data-status')).toBe('done')
  expect(homeruns.textContent).toBe('HomerunsDone')
  expect(homeruns.closest('li').querySelector('.solar-flow-reason')).toBeNull()
  const equipment = step('solar-assign-equipment')
  expect(equipment.textContent).not.toMatch(/Blocked|Resume here/)
  expect(equipment.getAttribute('aria-current')).toBeNull()
  expect(equipment.disabled).toBe(false)
  expect(screen.queryByText('Resume here')).toBeNull()

  // Re-assigning equipment afterwards replaces the graph Homeruns routed, so Homeruns is no longer done.
  const reassigned = recordProjectSolarFlowRun(memory, { binding: after, authorityKey: 'session-1', tool: 'solar-assign-equipment' },
    { terminal: true, ok: true })
  view.rerender(<SolarFlowRail {...propsFor(after, reassigned)} />)
  expect(step('solar-homeruns').textContent).toBe('HomerunsBlocked')
  expect(step('solar-assign-equipment').closest('li').getAttribute('data-status')).toBe('done')
})
it('opens canonical SolarEdge import and tracking review from the selected project rail', () => {
  const binding = { kind: 'project', organization_id: '11111111-1111-1111-1111-111111111111',
    project_id: '22222222-2222-2222-2222-222222222222', drawing_id: '33333333-3333-3333-3333-333333333333',
    input_version_id: '44444444-4444-4444-4444-444444444444' }
  const rows = ['solar-solaredge-accept', 'solar-solaredge-tracking-read'].map((name) => ({ name,
    catalog_digest: 'sha256:' + 'a'.repeat(64), params: { type: 'object', properties: {} },
    solar: { schema: 'leaf.solar-tool-view.v1', name, family: 'imports', wave: 4, order: 1,
      entitlement: name === 'solar-solaredge-accept' ? 'run_write' : 'run_read', interaction: { mode: 'form' } },
    availability: { entitled: true, implemented: true, engine_ready: true, input_ready: false, runnable: false,
      admission_checked: false, admission: null, refusal_reasons: ['project_request_required'] } }))
  const client = { getSnapshot: () => ({ binding, authorityKey: 'session-1' }), subscribe: () => () => {} }
  const props = { solarBinding: binding, authorityKey: 'session-1', projectClient: client,
    projectCatalog: { binding, authorityKey: 'session-1', client, families: [{ capabilities: rows }], isCurrent: () => true },
    onOpenStep: vi.fn() }
  const view = render(<SolarFlowRail {...props} />)
  fireEvent.change(screen.getByLabelText('Solar flow'), { target: { value: 'solaredge-import' } })
  const buttons = screen.getAllByRole('button')
  expect(buttons).toHaveLength(2)
  fireEvent.click(buttons[0]); fireEvent.click(buttons[1])
  expect(props.onOpenStep.mock.calls.map(([row]) => row)).toEqual(rows)
  view.rerender(<SolarFlowRail {...props} projectCatalog={{ ...props.projectCatalog, isCurrent: () => false }} />)
  expect(screen.getAllByRole('button').every((button) => button.disabled)).toBe(true)
})
