// Parity invariant for the shared tool UI control catalog (catalogVersion 1): the copied catalog,
// fixture and expected plan are byte-identical to every other host's copy, and this host's
// planControls returns exactly the expected plan. A drift here means Studio and AutoCAD would
// draw the same tool differently.
import React from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { planControls, resolveWidget } from './controlPlan.js'
import BranchToolsPanel from './BranchToolsPanel.jsx'
import ToolsPanel from '../components/ToolsPanel.jsx'
import SchemaForm, { defaultsOf } from '../components/SchemaForm.jsx'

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

function domWidgetKind(node) {
  if (node.querySelector('input[type="range"]') && node.querySelector('input[type="number"]')) return 'slider'
  if (node.querySelector('[role="radiogroup"]')) return 'radio'
  if (node.querySelector('[role="group"] input[type="checkbox"]')) return 'multiselect'
  if (node.querySelector('input[type="checkbox"]')) return 'checkbox'
  if (node.querySelector('textarea')) return 'multiline'
  if (node.querySelector('select')) return 'select'
  if (node.querySelector('button[disabled]')) return 'path'
  if (node.querySelector('input[inputmode="decimal"]')) return 'length'
  if (node.querySelector('input[type="number"]') && node.querySelector('[title="degrees"]')) return 'angle'
  if (node.querySelector('input[type="number"]')) return 'number'
  if (node.querySelector('input[type="text"]')) return 'text'
  return 'unknown'
}

function rowLabel(node) {
  const first = node.querySelector(':scope > label, :scope > span')
  const titleEl = first?.tagName === 'LABEL' && first.querySelector('select, input:not([type="checkbox"]), textarea')
    ? first.firstElementChild : first
  const raw = titleEl ? titleEl.textContent : ''
  return raw.replace(/\s*\*\s*$/, '').trim()
}

function extractRenderedPlan(root) {
  const rows = []
  const collect = (container, section) => {
    for (const child of container.children) {
      if (child.tagName === 'FIELDSET') {
        const legend = child.querySelector(':scope > legend')?.textContent?.trim() ?? null
        collect(child, legend)
      } else if (child.tagName === 'DIV') {
        rows.push({ section, label: rowLabel(child), widgetKind: domWidgetKind(child) })
      }
    }
  }
  collect(root, null)
  return rows
}

function expectedKind(widget) {
  if (['dropdown', 'color', 'lineweight'].includes(widget)) return 'select'
  if (['layer', 'linetype'].includes(widget)) return 'text'
  return widget
}

describe('ToolsPanel and SchemaForm control-plan parity', () => {
  afterEach(cleanup)

  it('ToolsPanel renders the exact same rows, sections, order and widgets as BranchToolsPanel on the parity fixture', async () => {
    const fixture = JSON.parse(read('fixture').toString('utf8'))
    const expected = JSON.parse(read('expected').toString('utf8'))
    const branchTool = {
      name: fixture.name,
      version: fixture.version,
      packageDigest: 'a'.repeat(64),
      source: 'builtin',
      decision: 'accept',
      runnable: true,
      params: fixture.params,
    }
    const branchView = render(React.createElement(BranchToolsPanel, {
      bridge: { listTools: async () => ({ tools: [branchTool] }), runTool: vi.fn() },
    }))
    await waitFor(() => expect(branchView.container.querySelector('form')).not.toBeNull())
    const branchRows = extractRenderedPlan(branchView.container.querySelector('form'))
    branchView.unmount()

    const onRequestRun = vi.fn()
    const toolsView = render(React.createElement(ToolsPanel, {
      tools: [{ ...fixture, kind: 'script', capabilities: ['drawing.read'] }],
      onRequestRun,
    }))
    fireEvent.click(toolsView.getByRole('button', { name: new RegExp(fixture.name) }))
    const toolsRows = extractRenderedPlan(toolsView.container.querySelector('.params'))

    expect(toolsRows).toEqual(branchRows)
    expect(toolsRows).toEqual(expected.map((row) => ({
      section: row.section,
      label: row.label,
      widgetKind: expectedKind(row.widget),
    })))
    expect(toolsView.container.querySelector('[data-param="target"]')).toBeNull()

    // Interactive edits on slider, length and checkbox flow typed values to onRequestRun.
    const radiusSlider = toolsView.getByRole('slider', { name: 'Radius' })
    expect(radiusSlider.min).toBe('1')
    expect(radiusSlider.max).toBe('50')
    expect(radiusSlider.step).toBe('1')
    fireEvent.change(radiusSlider, { target: { value: '18' } })
    fireEvent.change(toolsView.getByLabelText('Width'), { target: { value: "5'-6\"" } })
    fireEvent.click(toolsView.getByRole('checkbox', { name: 'Fill' }))
    fireEvent.click(toolsView.getByRole('button', { name: /Review & run/i }))
    expect(onRequestRun).toHaveBeenCalledTimes(1)
    expect(onRequestRun.mock.calls[0][1]).toMatchObject({ radius: 18, width: 5.5, fill: false })
  })

  it('ToolsPanel and BranchToolsPanel match on explicit x-leaf-order, x-leaf-sections and slider', async () => {
    const params = {
      type: 'object',
      properties: {
        alpha: { type: 'string', default: 'a' },
        beta: { type: 'integer', 'x-leaf-widget': 'slider', minimum: 2, maximum: 20, default: 8 },
        gamma: { type: 'number', default: 1.5 },
        delta: { type: 'boolean', default: true },
      },
      'x-leaf-order': ['gamma', 'alpha', 'delta', 'beta'],
      'x-leaf-sections': [{ title: 'Sizing', params: ['beta', 'delta'] }],
    }
    const branchTool = {
      name: 'ordered-slider-tool',
      version: '1.0.0',
      packageDigest: 'b'.repeat(64),
      source: 'builtin',
      decision: 'accept',
      runnable: true,
      params,
    }
    const branchView = render(React.createElement(BranchToolsPanel, {
      bridge: { listTools: async () => ({ tools: [branchTool] }), runTool: vi.fn() },
    }))
    await waitFor(() => expect(branchView.container.querySelector('form')).not.toBeNull())
    const branchRows = extractRenderedPlan(branchView.container.querySelector('form'))
    branchView.unmount()

    const toolsView = render(React.createElement(ToolsPanel, {
      tools: [{ name: 'ordered-slider-tool', description: 'Ordered slider test.', kind: 'script', params }],
      onRequestRun: vi.fn(),
    }))
    fireEvent.click(toolsView.getByRole('button', { name: /ordered-slider-tool/ }))
    const toolsRows = extractRenderedPlan(toolsView.container.querySelector('.params'))

    expect(toolsRows).toEqual(branchRows)
    expect(toolsRows).toEqual([
      { section: 'Sizing', label: 'Beta', widgetKind: 'slider' },
      { section: 'Sizing', label: 'Delta', widgetKind: 'checkbox' },
      { section: null, label: 'Gamma', widgetKind: 'number' },
      { section: null, label: 'Alpha', widgetKind: 'text' },
    ])
  })

  it('SchemaForm keeps solar step form validation, JSON object fields and DP-A11 descriptions intact', () => {
    const schema = {
      type: 'object',
      properties: {
        expected_rev: { type: 'integer', minimum: 0, description: 'Current graph revision.' },
        continuous_current_a: { type: 'number', minimum: 0, maximum: 10000, 'x-leaf-unit': 'A' },
        is_continuous: { type: 'boolean' },
        egc_material: { type: 'string', enum: ['Copper', 'Aluminum'] },
        hardware: { type: 'object' },
      },
      required: ['expected_rev', 'continuous_current_a', 'is_continuous', 'egc_material', 'hardware'],
    }
    let latestValues = null
    let latestValid = null
    function Host() {
      const [values, setValues] = React.useState(() => defaultsOf(schema))
      latestValues = values
      return React.createElement(SchemaForm, {
        schema,
        values,
        onChange: (next) => setValues(next),
        onValidityChange: (valid) => { latestValid = valid },
      })
    }
    const view = render(React.createElement(Host))
    expect(latestValues).toEqual({ is_continuous: false })
    expect(latestValid).toBe(false)

    // DP-A11: help and error merge in aria-describedby; unit suffix stays decorative.
    const revInput = view.getByLabelText('Expected rev')
    expect(revInput.id).toBe('sf-expected_rev')
    expect(revInput.getAttribute('aria-describedby')).toBe('sf-expected_rev-help sf-expected_rev-range sf-expected_rev-error')
    const unitEl = view.getByLabelText('Continuous current a').closest('[data-dp-field]').querySelector('.sf-unit')
    expect(unitEl.textContent).toBe('A')
    expect(unitEl.getAttribute('aria-hidden')).toBe('true')

    // Fill valid solar inputs; malformed JSON blocks until valid object is entered.
    fireEvent.change(revInput, { target: { value: '2' } })
    fireEvent.change(view.getByLabelText('Continuous current a'), { target: { value: '125' } })
    fireEvent.click(view.getByRole('checkbox', { name: 'Is continuous' }))
    fireEvent.change(view.getByLabelText('Egc material'), { target: { value: '0' } })
    fireEvent.change(view.getByLabelText('Hardware'), { target: { value: '{bad' } })
    expect(latestValid).toBe(false)
    fireEvent.change(view.getByLabelText('Hardware'), { target: { value: '{"model":"SMA"}' } })
    expect(latestValid).toBe(true)
    expect(latestValues).toEqual({
      expected_rev: 2,
      continuous_current_a: 125,
      is_continuous: true,
      egc_material: 'Copper',
      hardware: { model: 'SMA' },
    })
  })
})
