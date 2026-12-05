// @vitest-environment node
//
// The ribbon's clusters as data (W4d Slice A): every group is a real
// command with honest gating — a disabled tool always carries its reason,
// an unavailable group its note, and no cluster is ever fabricated.
import { describe, expect, it, vi } from 'vitest'
import { readFileSync, readdirSync } from 'node:fs'
import { canOpenSolarSettingsForm } from '../solar/solarSettingsWire.js'
import { SOLAR_REFUSAL_REASONS, routeErrorText, solarRailReason } from './ribbonClusters.js'
import { solarRefusalEnvelope, solarRunRefusal } from './ribbonClusters.js'
import conversionDeclaration from '../../../server/solar_tools/solar_trackers_to_panel_groups.json'

import { DEFERRED_REASONS } from './actionRegistry.js'
import { RIBBON_TABS } from '../site/CockpitTopBand.jsx'
import { hasIcon } from '../site/CockpitIcon.jsx'
import {
  CATALOG_TOOL_NOTE_ALL_PLACED,
  MAX_LAYER_TOOLS,
  PROFILE_REASONS,
  REASONS,
  RIBBON_RATIONALE,
  authorCluster,
  catalogClusters,
  catalogTabClusters,
  dropSurfaceWord,
  humanizeToolName,
  layersCluster,
  profileRibbonTabs,
  profileReason,
  shipApproveRow,
  shipStatusRows,
  shipLaunchReason,
  solarRouteDisplay,
  solarRouteStatus,
  solarStringsControl,
  railCluster,
  referencePanels,
  referencePanelsForTab,
  versionCluster,
  viewCluster,
} from './ribbonClusters.js'

describe('routeErrorText', () => {
  const drawingMessage = 'Leaf does not know which drawing to use. Open a saved drawing, or save this one as a version first, then ask again.'

  it.each([undefined, null, 0, ''])('uses a generic routing message for %s', (value) => {
    expect(routeErrorText(value)).toBe('The request could not be routed.')
  })

  it('renders each solar refusal as a sentence and gives drawing-specific recovery steps', () => {
    for (const [code, reason] of Object.entries(SOLAR_REFUSAL_REASONS)) {
      expect(routeErrorText(code)).toBe(code === 'drawing_context_required' ? drawingMessage : reason + '.')
    }
  })

  it('renders joined refusals in order', () => {
    expect(routeErrorText('drawing_context_required; capability_not_ready')).toBe(
      drawingMessage + ' ' + SOLAR_REFUSAL_REASONS.capability_not_ready + '.')
  })

  it.each(['Could not reach the server; try again.', 'unknown_code', 'toString'])('preserves %s', (message) => {
    expect(routeErrorText(message)).toBe(message)
  })

  it('only processes messages up to 2000 characters', () => {
    const limit = 'drawing_context_required; '.padEnd(2000, 'x')
    expect(routeErrorText(limit)).toBe(drawingMessage + ' ' + limit.split('; ')[1])
    expect(routeErrorText(limit + 'x')).toBe(limit + 'x')
  })
})

describe('humanizeToolName', () => {
  it.each([
    ['string-autofill-opt', 'String autofill opt'],
    ['count-by-layer', 'Count by layer'],
    ['NEC_check', 'NEC check'],
    ['nec_ampacity_correction', 'NEC ampacity correction'],
    ['nec_ac_voltage_drop', 'NEC AC voltage drop'],
    ['solar_pvcase_solve', 'Solar PVcase solve'],
    ['dc_to_ac_ratio', 'DC to AC ratio'],
    ['panel_bom_export', 'Panel BOM export'],
    ['acre_area', 'Acre area'],
    ['kw_target', 'KW target'],
    ['Already Fine', 'Already Fine'],
    ['', ''],
    [undefined, ''],
    ['a--b__c', 'A b c'],
    ['  a   b  ', 'A b'],
  ])('humanizes %j as %j', (name, expected) => {
    expect(humanizeToolName(name)).toBe(expected)
  })
})

describe('dropSurfaceWord', () => {
  it.each([
    ['Solar panels from drawing', 'Panels from drawing'],
    ['solar select by zone', 'Select by zone'],
    ['Solar', 'Solar'],
    ['Solarize roof', 'Solarize roof'],
    ['Measure panel area', 'Measure panel area'],
    ['Solar \t panels from drawing', 'Panels from drawing'],
    ['Solar   ', 'Solar   '],
    [undefined, undefined],
    [42, 42],
  ])('drops the surface word from %j as %j', (text, expected) => {
    expect(dropSurfaceWord(text, 'Solar')).toBe(expected)
  })
})

describe('solar-ui-rail', () => {
  const A = { entitled: true, implemented: true, engine_ready: true, input_ready: false, refusal_reasons: ['graph_seed_required'] }
  const ready = { entitled: true, implemented: true, input_ready: true, engine_ready: true, refusal_reasons: [] }
  const solarRow = (name, overrides = {}) => ({
    name, capabilities: ['drawing.write'],
    params: { properties: { expected_rev: { type: 'integer' }, changes: { type: 'object' } } },
    solar: { schema: 'leaf.solar-tool-view.v1', name, family: 'stringing', wave: 1, order: 10,
      entitlement: 'run_write', interaction: { mode: 'form' } },
    availability: ready,
    ...overrides,
  })
  const familyOf = (rows) => ({ family_id: 'stringing', label: 'Stringing', capabilities: rows })
  const project = (rows, { gate = {}, openName = null, onRun = vi.fn(), onOpenForm = vi.fn() } = {}) => {
    const families = [familyOf(rows)]
    return profileRibbonTabs('solar', { families, onRun, catalogOptions: gate,
      solarRail: { families, openName, onOpenForm } })[1].clusters[1].tools
  }

  it('drops the Solar display prefix while keeping the row accessible label', () => {
    const tool = project([solarRow('solar_select_by_zone')]).find((row) => row.id === 'solar_select_by_zone')
    expect(tool).toMatchObject({ text: 'Select by zone', label: 'solar_select_by_zone' })
  })

  it('SF2 row12 the typed form opens on a seed-eligible settings row', () => {
    const row = solarRow('solar-settings', { availability: A })
    const families = [familyOf([row])]
    const onOpenForm = vi.fn()
    const tools = profileRibbonTabs('solar', { solarTypedForm: canOpenSolarSettingsForm,
      solarRail: { families, onOpenForm }, catalogOptions: { running: false } })[1].clusters[1].tools
    const settings = tools.find((tool) => tool.id === 'solar-settings')
    expect(settings.reason).toBe('')
    expect(settings.disabled).toBe(false)
    settings.onClick()
    expect(onOpenForm).toHaveBeenCalledTimes(1)
    expect(onOpenForm).toHaveBeenCalledWith(row)
    expect(row.availability).toBe(A)
    expect(row.availability.input_ready).toBe(false)
  })

  it('SF2 row13 a running job still disables the settings row', () => {
    const row = solarRow('solar-settings', { availability: A })
    const families = [familyOf([row])]
    const tools = profileRibbonTabs('solar', { solarTypedForm: canOpenSolarSettingsForm,
      solarRail: { families, onOpenForm: vi.fn() }, catalogOptions: { running: true } })[1].clusters[1].tools
    const settings = tools.find((tool) => tool.id === 'solar-settings')
    expect(settings.reason).toBe(REASONS.running)
    expect(settings.disabled).toBe(true)
  })

  it('SF2 row36 without the predicate the settings row keeps its refusal', () => {
    const row = solarRow('solar-settings', { availability: A })
    const families = [familyOf([row])]
    const tools = profileRibbonTabs('solar', {
      solarRail: { families, onOpenForm: vi.fn() }, catalogOptions: { running: false } })[1].clusters[1].tools
    const settings = tools.find((tool) => tool.id === 'solar-settings')
    expect(settings.reason).toBe(SOLAR_REFUSAL_REASONS.graph_seed_required)
    expect(settings.disabled).toBe(true)
  })

  it('a null solarRail leaves the Solar tab byte-identical', () => {
    const rows = [solarRow('solar-settings'), solarRow('solar-size-strings', {
      availability: { ...ready, engine_ready: false, refusal_reasons: ['broker_adapter_unavailable'] },
    })]
    const plainRows = rows.map(({ solar, ...row }) => row)
    const onRun = vi.fn()
    const plainRun = vi.fn()
    const plain = profileRibbonTabs('solar', { families: [familyOf(plainRows)], onRun: plainRun })
    for (const options of [{ solarRail: null }, {}]) {
      const tabs = profileRibbonTabs('solar', { families: [familyOf(rows)], onRun, ...options })
      expect(JSON.stringify(tabs)).toBe(JSON.stringify(plain))
      rows.forEach((row) => {
        tabs[1].clusters[1].tools.find((tool) => tool.id === row.name).onClick()
        expect(onRun).toHaveBeenLastCalledWith(row)
      })
    }
    plainRows.forEach((row) => {
      plain[1].clusters[1].tools.find((tool) => tool.id === row.name).onClick()
      expect(plainRun).toHaveBeenLastCalledWith(row)
    })
    expect(onRun).toHaveBeenCalledTimes(4)
    expect(plainRun).toHaveBeenCalledTimes(2)
  })

  it('a solar row names its own refusal from availability', () => {
    const settings = solarRow('solar-settings')
    const size = solarRow('solar-size-strings', {
      availability: { ...ready, engine_ready: false, refusal_reasons: ['broker_adapter_unavailable'] },
    })
    size.solar = { ...size.solar, order: 20 }
    const tools = project([{ name: 'string-autofill-opt' }, size, settings])
    expect(tools.map((tool) => tool.id)).toEqual(['solar-strings', 'solar-settings', 'solar-size-strings', 'string-autofill-opt'])
    expect(tools[1]).toMatchObject({ disabled: false, reason: '' })
    expect(tools[2]).toMatchObject({ disabled: true, reason: 'No engine runs this solar tool yet' })
    const ordered = solarRow('ordered-refusal', {
      availability: { ...ready, input_ready: false, refusal_reasons: ['valid_settings_required', 'entitlement_required'] },
    })
    expect(project([ordered])[1].reason).toBe('Complete valid Solar settings first; Your plan does not include this solar tool')
    for (const availability of [undefined, null, false, 'ready', []]) {
      expect(project([solarRow('missing-readiness', { availability })])[1])
        .toMatchObject({ disabled: true, reason: 'Tool readiness has not loaded for this drawing' })
    }
    for (const refusal_reasons of [[], null, 'not-an-array']) {
      expect(project([solarRow('empty-refusal', { availability: { ...ready, input_ready: false, refusal_reasons } })])[1])
        .toMatchObject({ disabled: true, reason: 'This solar tool is not ready for this drawing' })
    }
    expect(project([solarRow('invalid-view', { solar: { schema: 'x' } })])[1])
      .toMatchObject({ disabled: true, reason: 'Tool readiness has not loaded for this drawing' })
  })

  it('transient gates keep the Draw catalog reason ahead of availability', () => {
    const row = solarRow('solar-settings', {
      availability: { ...ready, engine_ready: false, refusal_reasons: ['broker_adapter_unavailable'] },
    })
    for (const [gate, expected] of [
      [{ running: true, previewing: true, writeLocked: true, writeEntitled: false, engineDirty: true }, REASONS.running],
      [{ previewing: true, writeLocked: true, writeEntitled: false, engineDirty: true }, REASONS.previewing],
      [{ writeLocked: true, writeEntitled: false, engineDirty: true }, REASONS.writeLocked],
      [{ writeLocked: true, writeLockNote: 'Held by another editor', writeEntitled: false }, 'Held by another editor'],
      [{ writeEntitled: false, engineDirty: true }, REASONS.writeUnentitled],
      [{ engineDirty: true }, REASONS.unsavedEngineEdits],
    ]) {
      const tool = project([row], { gate })[1]
      expect(tool.disabled).toBe(true)
      expect(tool.reason).toBe(expected)
      expect(tool.reason).toBe(catalogClusters([familyOf([row])], gate)[0].tools[0].reason)
    }
    const mcp = { ...row, mcp_source: { server_id: 'abcdef0123456789abcdef01', tool: 'list-items' } }
    expect(project([mcp], { gate: { running: true } })[1])
      .toMatchObject({ disabled: true, reason: REASONS.mcpToolNotWired })
    const readyRow = solarRow('solar-settings')
    expect(project([readyRow], { gate: { running: true } })[1].reason).toBe(REASONS.running)
    expect(project([readyRow], { gate: { writeEntitled: false } })[1].reason).toBe(REASONS.writeUnentitled)
  })

  it('an unlisted refusal code is named, never dropped', () => {
    const row = solarRow('future-refusal', {
      availability: { ...ready, input_ready: false, refusal_reasons: ['constructor'] },
    })
    expect(project([row])[1]).toMatchObject({ disabled: true, reason: 'The server refused this solar tool' })
  })

  it('solar rows sort by wave, order and name inside their C-04B seat', () => {
    const rows = [solarRow('wave-two'), solarRow('later'), solarRow('beta'), solarRow('alpha')]
    rows[0].solar = { ...rows[0].solar, wave: 2, order: 0 }
    rows[1].solar = { ...rows[1].solar, order: 20 }
    const plain = [{ name: 'plain-z' }, { name: 'plain-a' }]
    for (const family_id of ['stringing', 'placement', 'measurement', 'selection']) {
      const familyRows = rows.map((row) => ({ ...row, solar: { ...row.solar, family: family_id } }))
      const families = [{ family_id, label: family_id, capabilities: [plain[0], ...familyRows, plain[1]] }]
      const onRun = vi.fn()
      const tab = profileRibbonTabs('solar', { families, onRun, solarRail: { families, onOpenForm: vi.fn() } })[1]
      const tools = tab.clusters.find((cluster) => cluster.id === family_id).tools
      const local = family_id === 'stringing' ? ['solar-strings'] : family_id === 'selection' ? ['solar-clear-selection'] : []
      expect(tools.map((tool) => tool.id)).toEqual([...local, 'alpha', 'beta', 'later', 'wave-two', 'plain-z', 'plain-a'])
      for (const row of plain) {
        const tool = tools.find((item) => item.id === row.name)
        const original = catalogClusters([{ ...families[0], capabilities: plain }])[0].tools.find((item) => item.id === row.name)
        expect(JSON.stringify(tool)).toBe(JSON.stringify(original))
        tool.onClick()
        expect(onRun).toHaveBeenLastCalledWith(row)
      }
      expect(tab.clusters.map((cluster) => cluster.id)).toEqual(['solar-panels', 'stringing', 'placement', 'measurement', 'selection'])
    }
  })

  it('a family without a C-04B seat appends one cluster after Select', () => {
    const row = solarRow('equipment-extra')
    row.solar = { ...row.solar, family: 'equipment' }
    const stringing = familyOf([solarRow('solar-settings')])
    const equipment = { family_id: 'equipment', label: 'Equipment', capabilities: [row] }
    const ctx = { families: [stringing], solarRail: { families: [stringing, equipment], onOpenForm: vi.fn() } }
    const clusters = profileRibbonTabs('solar', ctx)[1].clusters
    expect(clusters.map((cluster) => cluster.id))
      .toEqual(['solar-panels', 'stringing', 'placement', 'measurement', 'selection', 'solar-rail:equipment'])
    expect(clusters[5]).toMatchObject({ label: 'Equipment', kind: 'group' })
    expect(clusters[5].tools.map((tool) => tool.id)).toEqual(['equipment-extra'])
    expect(clusters.filter((cluster) => cluster.id === 'stringing')).toHaveLength(1)
    expect(clusters.some((cluster) => cluster.id === 'solar-rail:stringing')).toBe(false)
    const later = solarRow('later-extra')
    later.solar = { ...later.solar, family: 'later-family' }
    ctx.solarRail.families.push({ family_id: 'later-family', label: 'Later family', capabilities: [later] })
    expect(profileRibbonTabs('solar', ctx)[1].clusters.slice(5).map((cluster) => cluster.id))
      .toEqual(['solar-rail:equipment', 'solar-rail:later-family'])
  })

  it('a form tool with visible params opens the form, others arm directly', () => {
    const row = solarRow('solar-settings')
    const onOpenForm = vi.fn()
    const onRun = vi.fn()
    const closed = project([row], { onOpenForm, onRun })[1]
    expect(closed).toMatchObject({ expanded: false, controls: 'solar-tool-form' })
    closed.onClick()
    expect(onOpenForm).toHaveBeenLastCalledWith(row)
    expect(onRun).not.toHaveBeenCalled()
    const open = project([row], { onOpenForm, onRun, openName: row.name })[1]
    expect(open.expanded).toBe(true)
    open.onClick()
    expect(onOpenForm).toHaveBeenLastCalledWith(null)
    onOpenForm.mockClear()
    const drawingOnly = solarRow('drawing-only', { params: { properties: { drawing_id: { type: 'string' } } } })
    const none = solarRow('no-form')
    none.solar = { ...none.solar, interaction: { mode: 'none' } }
    const pick = solarRow('pick-mode')
    pick.solar = { ...pick.solar, interaction: { mode: 'pick' } }
    for (const tool of [drawingOnly, none, pick]) {
      const projected = project([tool], { onOpenForm, onRun })[1]
      projected.onClick()
      expect(onRun).toHaveBeenLastCalledWith(tool)
      if (tool !== drawingOnly) {
        expect(projected.expanded).toBeUndefined()
        expect(projected.controls).toBeUndefined()
      }
    }
    expect(onRun).toHaveBeenCalledTimes(3)
    expect(onOpenForm).not.toHaveBeenCalled()
  })
})

const approvalSources = ['a', 'b', 'c'].map((letter) => ({ source_revision: letter.repeat(40) }))
const approvalShip = (overrides = {}) => ({ controllerLive: true, revision: 'r1', canApprove: true,
  sources: approvalSources, approvals: [], approve: vi.fn(), ...overrides })

it('B4D row11 legacy Ship tabs have no approval row or cluster', () => {
  expect(shipApproveRow()).toBeNull()
  expect(shipApproveRow({ controllerLive: false })).toBeNull()
  const ship = { revision: 'r1' }
  expect(profileRibbonTabs('ship', { ship: { ...ship, controllerLive: false, sources: approvalSources, canApprove: true } }))
    .toEqual(profileRibbonTabs('ship', { ship }))
  expect(profileRibbonTabs('ship', { ship })[0].clusters.map((group) => group.id)).toEqual(['revision', 'readiness', 'ship', 'receipts'])
})

it('B4D row31 a live ship without sources preserves the original Ship clusters', () => {
  const ship = { controllerLive: true, revision: 'r1', canApprove: true }
  expect(shipApproveRow(ship)).toBeNull()
  expect(profileRibbonTabs('ship', { ship })[0].clusters.map((group) => group.id))
    .toEqual(['revision', 'readiness', 'ship', 'receipts'])
})

it('B4D row12 approval reasons follow the owner version source approval and busy ladder', () => {
  const approvals = approvalSources.map((source, index) => ({ revision: 'r1', source_revision: source.source_revision,
    consumed_at: index ? '2026-01-01' : null }))
  for (const [overrides, reason] of [
    [{ canApprove: false, revision: null, sources: [], approving: true }, PROFILE_REASONS.shipApproveOwner],
    [{ revision: null, sources: [], approving: true }, PROFILE_REASONS.shipApproveNoRevision],
    [{ sources: [], approving: true }, PROFILE_REASONS.shipApproveNoSource],
    [{ approvals, approving: true }, PROFILE_REASONS.shipApproveApproved],
    [{ approving: true }, PROFILE_REASONS.shipApproveBusy],
    [{ approve: null }, PROFILE_REASONS.shipApproveOwner],
  ]) {
    const row = shipApproveRow(approvalShip(overrides))
    expect(row).toMatchObject({ disabled: true, reason })
    expect(row.onClick).toBeUndefined()
    expect(Object.values(PROFILE_REASONS)).toContain(row.reason)
  }
})

it('B4D row13 selects the first unapproved source in served order', () => {
  const ship = approvalShip({ approvals: [{ revision: 'r1', source_revision: approvalSources[0].source_revision, consumed_at: null }] })
  const row = shipApproveRow(ship)
  expect(row).toMatchObject({ disabled: false, label: 'Approve bbbbbbbb', title: 'Approve bbbbbbbb', reason: PROFILE_REASONS.shipApproveReady })
  row.onClick()
  expect(ship.approve).toHaveBeenCalledTimes(1)
  expect(ship.approve).toHaveBeenCalledWith(approvalSources[1].source_revision)
})

it('B4D row14 live Ship tabs insert approval after readiness with an existing icon', () => {
  const clusters = profileRibbonTabs('ship', { ship: approvalShip() })[0].clusters
  expect(clusters.map((group) => group.id)).toEqual(['revision', 'readiness', 'approve', 'ship', 'receipts'])
  expect(clusters[2].tools).toHaveLength(1)
  expect(clusters[2].tools[0].id).toBe('ship:approve')
  expect(clusters[2].tools[0].icon).toBe(clusters[1].tools[0].icon)
  expect(hasIcon(clusters[2].tools[0].icon)).toBe(true)
})

it('B4D row15 every approval reason survives the profile reason guard', () => {
  const reasons = new Set()
  for (const overrides of [
    { canApprove: false }, { revision: null }, { sources: [] }, { approving: true }, { approve: null }, {},
    { approvals: approvalSources.map((source) => ({ revision: 'r1', source_revision: source.source_revision, consumed_at: null })) },
  ]) {
    const row = shipApproveRow(approvalShip(overrides))
    expect(profileReason(row.reason, 'fallback')).toBe(row.reason)
    reasons.add(row.reason)
  }
  expect(reasons).toEqual(new Set([PROFILE_REASONS.shipApproveOwner, PROFILE_REASONS.shipApproveNoRevision,
    PROFILE_REASONS.shipApproveNoSource, PROFILE_REASONS.shipApproveApproved, PROFILE_REASONS.shipApproveBusy, PROFILE_REASONS.shipApproveReady]))
})

const FAMS = [
  {
    family_id: 'measurement',
    label: 'Measurement',
    capabilities: [
      { name: 'count-by-layer', description: 'Counts entities per layer.', capabilities: ['drawing.read'] },
    ],
  },
  {
    family_id: 'custom',
    label: 'Custom authored tools',
    capabilities: [
      { name: 'delete-marked-panel', description: 'Deletes the marked panel.', capabilities: ['drawing.write'] },
    ],
  },
]

it('J2 row13 the disabled demo controller preserves every contract row and sentence', () => {
  const baseline = profileRibbonTabs('ship', { ship: { contract: null, revision: null, onLaunch: null, onReceipts: null } })
  for (const controllerLive of [false, undefined]) {
    const ship = { controllerLive, phase: 'idle', contract: null, revision: null, onLaunch: null, onReceipts: null }
    ship.launchReason = shipLaunchReason(ship)
    const tabs = profileRibbonTabs('ship', { ship })
    expect(tabs).toEqual(baseline)
    const tools = tabs[0].clusters.flatMap((group) => group.tools)
    expect(tools.find((tool) => tool.id === 'ship:readiness').reason).toBe('Apple readiness is not mounted')
    expect(tools.find((tool) => tool.id === 'ship:launch').reason).toBe(PROFILE_REASONS.testflightBuild)
  }
})

it('J2 row14 live setup controllers retain both reason sentences', () => {
  for (const [setupState, reason] of [
    ['no-approved-revision', PROFILE_REASONS.shipNoRevision],
    ['grant-not-ready', PROFILE_REASONS.shipGrant],
    ['executor-busy', PROFILE_REASONS.shipExecutorBusy],
    ['executor-unavailable', PROFILE_REASONS.shipExecutorUnavailable],
  ]) {
    const ship = { controllerLive: true, phase: 'setup-required', readiness: { setupState } }
    const tools = profileRibbonTabs('ship', { ship })[0].clusters.flatMap((group) => group.tools)
    for (const id of ['ship:readiness', 'ship:launch']) {
      expect(tools.find((tool) => tool.id === id).reason).toBe(reason)
    }
  }
})

it('J2 row15 a live idle controller still supplies both rows', () => {
  const ship = { controllerLive: true, phase: 'idle' }
  const tools = profileRibbonTabs('ship', { ship })[0].clusters.flatMap((group) => group.tools)
  expect(tools.find((tool) => tool.id === 'ship:readiness')).toMatchObject({
    label: 'Ship status: idle', state: 'idle', reason: PROFILE_REASONS.shipIdle,
  })
  expect(tools.find((tool) => tool.id === 'ship:launch').reason).toBe(PROFILE_REASONS.shipIdle)
})

it('J2 row2 a real ready launch is callable and non-ready phases disable the TestFlight tool', () => {
  const launch = vi.fn()
  for (const phase of ['ready', 'idle', 'loading', 'setup-required', 'unavailable', 'launching', 'running', 'succeeded', 'failed']) {
    const ship = { controllerLive: true, phase, onLaunch: phase === 'ready' ? launch : null }
    ship.launchReason = shipLaunchReason(ship)
    const tool = profileRibbonTabs('ship', { ship })[0].clusters.flatMap((group) => group.tools).find((item) => item.id === 'ship:launch')
    expect(tool.disabled).toBe(phase !== 'ready')
    if (phase === 'ready') {
      expect(tool.onClick).toBe(launch)
      tool.onClick()
    } else {
      expect(tool.onClick).toBeUndefined()
      expect(tool.reason.length).toBeGreaterThan(0)
    }
  }
  expect(launch).toHaveBeenCalledOnce()
})

it('J2 row4 the Ship tab rows follow running and terminal controller status', () => {
  for (const phase of ['running', 'succeeded', 'failed']) {
    const ship = { controllerLive: true, phase, execution: { status: phase, stage: 'archive' } }
    const row = profileRibbonTabs('ship', { ship })[0].clusters.flatMap((group) => group.tools).find((item) => item.id === 'ship:readiness')
    expect(row.state).toBe(phase)
    expect(row.label).toBe(`Ship status: ${phase} (archive)`)
  }
})

it('J2 row10 an invented launch reason reaches neither Ship reason site', () => {
  const ship = { controllerLive: true, phase: 'setup-required', readiness: { setupState: 'grant-not-ready' }, launchReason: 'anything at all' }
  const tools = profileRibbonTabs('ship', { ship })[0].clusters.flatMap((group) => group.tools)
  for (const id of ['ship:readiness', 'ship:launch']) {
    const tool = tools.find((item) => item.id === id)
    expect(tool.reason).toBe(PROFILE_REASONS.shipGrant)
    expect(tool.reason).not.toBe(ship.launchReason)
  }
})

it('J2 row11 every legitimate launch reason renders verbatim at both Ship reason sites', () => {
  for (const launchReason of Object.values(PROFILE_REASONS)) {
    const ship = { controllerLive: true, phase: 'running', launchReason }
    const tools = profileRibbonTabs('ship', { ship })[0].clusters.flatMap((group) => group.tools)
    for (const id of ['ship:readiness', 'ship:launch']) {
      expect(tools.find((item) => item.id === id).reason).toBe(launchReason)
    }
  }
})

it('J2 row12 every rendered Ship reason sentence belongs to the profile ladder', () => {
  const sentences = Object.values(PROFILE_REASONS)
  for (const phase of [undefined, 'ready', 'idle', 'loading', 'setup-required', 'unavailable', 'launching', 'running', 'succeeded', 'failed', 'unknown']) {
    for (const setupState of [undefined, 'no-approved-revision', 'grant-not-ready', 'executor-busy', 'executor-unavailable', 'unknown']) {
      for (const launchReason of [undefined, '', 'anything at all', ...sentences]) {
        const ship = { controllerLive: true, phase, readiness: { setupState }, launchReason, onLaunch: phase === 'ready' ? vi.fn() : null }
        const tools = profileRibbonTabs('ship', { ship })[0].clusters.flatMap((group) => group.tools)
        for (const id of ['ship:readiness', 'ship:launch']) {
          const tool = tools.find((item) => item.id === id)
          if (id === 'ship:launch' && phase === 'ready' && !sentences.includes(launchReason)) {
            // A ready launch has no disabled sentence; keep that existing contract.
            expect(tool.disabled).toBe(false)
            expect(tool.reason).toBe('')
          } else {
            expect(sentences).toContain(tool.reason)
          }
        }
      }
    }
  }
})

it('J1 row7 mounted Project upload is enabled while absent handlers retain honest reasons', () => {
  const onUpload = vi.fn()
  const tools = profileRibbonTabs('project', { files: { onUpload } })[0].clusters.flatMap((cluster) => cluster.tools)
  const upload = tools.find((tool) => tool.id === 'files:upload')
  expect(upload.disabled).toBe(false)
  expect(upload.reason).toBe(PROFILE_REASONS.uploadDrawing)
  upload.onClick()
  expect(onUpload).toHaveBeenCalledOnce()
  const create = tools.find((tool) => tool.id === 'project:create')
  expect(create).toMatchObject({ disabled: true, reason: PROFILE_REASONS.createProject })
  expect(create.onClick).toBeUndefined()
  const absent = profileRibbonTabs('project')[0].clusters.flatMap((cluster) => cluster.tools)
    .find((tool) => tool.id === 'files:upload')
  expect(absent).toMatchObject({ disabled: true, reason: PROFILE_REASONS.uploadDrawing })
  expect(absent.onClick).toBeUndefined()
  // Availability comes from the served mount, not a test-only callback.
  const app = readFileSync(`${process.cwd()}/src/App.jsx`, 'utf8')
  expect(app).toContain("files: { onUpload: !mock && (openProjectId ? signedIn : standalonePolicyReady) ? () => setProjectPane('material') : null }")
  expect(app).toContain('<LiveProjectMaterialIntake')
  expect(app).toContain('<StandaloneMaterialUpload')
})

describe('C-05 ship contract status rows', () => {
  const contract = { readiness: { healthy: true, launchable: true }, receipt_id: 'r1', reported_at: '2026-09-16T10:00:00Z' }
  const absent = (rows) => {
    expect(rows.map((tool) => [tool.disabled, tool.reason, tool.onClick])).toEqual([
      [true, PROFILE_REASONS.approvedRevision, undefined],
      [true, PROFILE_REASONS.appleReadiness, undefined],
    ])
  }
  it('C-05 row1 no contract or revision leaves both rows disabled', () => {
    absent(shipStatusRows(null, null, vi.fn()))
  })
  it('C-05 row2 a revision alone is not approved', () => {
    absent(shipStatusRows(null, 'v12', vi.fn()))
  })
  it('C-05 row3 a ready contract opens the same receipt details from both rows', () => {
    const onReceipts = vi.fn()
    const tools = profileRibbonTabs('ship', { ship: { contract, revision: 'v12', onReceipts } })[0].clusters.map((cluster) => cluster.tools[0])
    expect(tools[0]).toMatchObject({ label: 'Approved revision v12', disabled: false, title: `reported ${contract.reported_at}` })
    expect(tools[1]).toMatchObject({ label: 'Apple readiness: ready', disabled: false, state: 'ready', pressed: true })
    for (const tool of tools.slice(0, 2)) {
      expect(tool.reason).toBeUndefined()
      expect(tool.onClick).toBe(tools[3].onClick)
      tool.onClick()
    }
    expect(onReceipts).toHaveBeenCalledTimes(2)
    expect(tools[2]).toMatchObject({ label: 'TestFlight build', disabled: true, reason: PROFILE_REASONS.testflightBuild })
  })
  it('C-05 row4 in progress echoes the reported build stage', () => {
    const rows = shipStatusRows({ ...contract, readiness: { healthy: true, launchable: false }, build_stage: 'archive' }, 'v12', vi.fn())
    expect(rows[1]).toMatchObject({ label: 'Apple readiness: in progress (archive)', disabled: false, state: 'in-progress' })
    expect(shipStatusRows({ ...contract, readiness: { healthy: true, launchable: false } }, 'v12', vi.fn())[1].label).toBe('Apple readiness: in progress')
  })
  it('C-05 row5 an unhealthy device keeps the approved revision enabled', () => {
    for (const launchable of [false, true]) {
      const rows = shipStatusRows({ ...contract, readiness: { healthy: false, launchable } }, 'v12', vi.fn())
      expect(rows[0].disabled).toBe(false)
      expect(rows[1]).toMatchObject({ label: 'Apple readiness: unavailable', disabled: false, state: 'unavailable' })
    }
  })
  it('C-05 row6 malformed readiness fails closed without guessing', () => {
    for (const readiness of [undefined, {}, { healthy: 'yes' }, { healthy: true }, { launchable: true }, { healthy: true, launchable: 'false' }, { healthy: 'true', launchable: true }]) {
      absent(shipStatusRows({ ...contract, readiness }, 'v12', vi.fn()))
    }
  })
  it('C-05 row6 malformed receipt and report fields fail closed without throwing', () => {
    const missingReceipt = { ...contract }
    delete missingReceipt.receipt_id
    for (const malformed of [
      missingReceipt,
      { ...contract, receipt_id: '' },
      { ...contract, reported_at: '' },
      { ...contract, reported_at: 42 },
      { ...contract, reported_at: { toString: 42, valueOf: 42 } },
      { ...contract, build_stage: 42 },
    ]) {
      expect(() => absent(shipStatusRows(malformed, 'v12', vi.fn()))).not.toThrow()
    }
  })
  it('C-05 row6 absent or invalid details openers disable both rows', () => {
    for (const onReceipts of [undefined, null, false, 'open']) {
      absent(shipStatusRows(contract, 'v12', onReceipts))
      const tools = profileRibbonTabs('ship', { ship: { contract, revision: 'v12', onReceipts } })[0].clusters.map((cluster) => cluster.tools[0])
      absent(tools.slice(0, 2))
    }
  })
  it('C-05 row7 long stage and revision labels stay within 64 characters', () => {
    const rows = shipStatusRows({ ...contract, readiness: { healthy: true, launchable: false }, build_stage: 'a'.repeat(2000) }, 'v'.repeat(2000), vi.fn())
    for (const row of rows) {
      expect(row.label.length).toBeLessThanOrEqual(64)
      expect(row.disabled).toBe(false)
    }
    const [revision] = shipStatusRows({ ...contract, reported_at: 'x'.repeat(2000) }, 'v12', vi.fn())
    expect(revision.title.length).toBeLessThanOrEqual(64)
    expect(revision.label).toBe('Approved revision v12')
  })
  it('C-05 row8 the mock context keeps the rows disabled even with a details handler', () => {
    const tools = profileRibbonTabs('ship', { ship: { contract: null, revision: null, onReceipts: vi.fn() } })[0].clusters.map((cluster) => cluster.tools[0])
    absent(tools.slice(0, 2))
  })
  it('C-05 row10 each status row invokes the injected details opener once with no arguments', () => {
    for (const index of [0, 1]) {
      const onReceipts = vi.fn()
      const tools = profileRibbonTabs('ship', { ship: { contract, revision: 'v12', onReceipts } })[0].clusters.map((cluster) => cluster.tools[0])
      tools[index].onClick()
      expect(onReceipts).toHaveBeenCalledTimes(1)
      expect(onReceipts).toHaveBeenCalledWith()
    }
  })
})

describe('profile command icons', () => {
  it('uses installed icons for every project and ship command while retaining reasons', () => {
    for (const profile of ['project', 'ship']) {
      const tools = profileRibbonTabs(profile).flatMap((tab) => tab.clusters.flatMap((cluster) => cluster.tools))
      expect(tools.length).toBeGreaterThan(0)
      for (const tool of tools) {
        expect(hasIcon(tool.icon), tool.id).toBe(true)
        expect(tool.icon, tool.id).not.toBe('toolbox')
        expect(tool.disabled, tool.id).toBe(true)
        expect(typeof tool.reason, tool.id).toBe('string')
        expect(tool.reason.length, tool.id).toBeGreaterThan(0)
      }
    }
  })
})

function toolsOf(cluster) {
  return Object.fromEntries(cluster.tools.map((t) => [t.id, t]))
}

describe('row9 Solar solved-route eligibility', () => {
  const bundle = JSON.parse(readFileSync(new URL('../../public/demo-solve.json', import.meta.url), 'utf8'))
  const routes = bundle.solve.strings.filter((route) => Array.isArray(route.pts) && route.pts.length >= 2)
  const clean = { eligible: true, head: 1, previewing: false, engineDirty: false, documentId: null, solve: 'loaded', shown: true, routes }
  it('row7 shows the 134 drawable solved rooftop routes by default', () => {
    expect(solarRouteDisplay({ ...clean, status: solarRouteStatus(clean) })).toHaveLength(134)
    const onToggle = vi.fn()
    const toggle = profileRibbonTabs('solar', { solar: { status: 'ready', onToggle } })[1].clusters[1].tools[0]
    expect(toggle).toMatchObject({ pressed: true, disabled: false })
    toggle.onClick()
    expect(onToggle).toHaveBeenCalledOnce()
  })
  it('row8 turning the toggle off clears the overlay', () => {
    expect(solarRouteDisplay({ ...clean, status: solarRouteStatus(clean), shown: false })).toBeUndefined()
    expect(profileRibbonTabs('solar', { solar: { status: 'ready', shown: false, onToggle: vi.fn() } })[1].clusters[1].tools[0].pressed).toBe(false)
  })
  it.each([
    ['live tenant', { eligible: false }], ['edit fixture', { eligible: false }],
    ['version preview', { previewing: true }], ['mutated head', { head: 2 }], ['dirty engine', { engineDirty: true }],
  ])('row9 %s has no routes and names the unavailable state', (_, gate) => {
    const status = solarRouteStatus({ ...clean, ...gate })
    expect(status).toBe(gate.eligible === false ? 'ineligible' : 'stale')
    expect(solarRouteDisplay({ ...clean, status })).toBeUndefined()
    const toggle = profileRibbonTabs('solar', { solar: { status, onToggle: vi.fn() } })[1].clusters[1].tools[0]
    expect(toggle).toMatchObject({ disabled: true, pressed: false, reason: 'Solved routes are available only for the unchanged rooftop demo' })
  })
})

describe('Solar displayed-document route states', () => {
  const routes = [{ id: 'route', pts: [[0, 0], [2, 1]] }]
  const clean = { eligible: true, head: 1, engineDirty: false, previewing: false,
    documentId: null, committedVersion: null, headDocumentId: 'demo-v1.dxf', solve: 'loaded', routes }
  it.each([
    ['ineligible', { eligible: false }], ['stale', { previewing: true }],
    ['stale', { head: 2 }], ['stale', { engineDirty: true }],
    ['foreign', { documentId: 'other.dxf' }], ['loading', { solve: null }],
    ['loading', { solve: 'pending' }], ['unavailable', { solve: 'failed' }],
    ['unavailable', { solve: 'empty' }], ['unavailable', { routes: [] }],
    ['ready', {}], ['ready', { documentId: 'demo-v1.dxf', committedVersion: 1 }],
    ['foreign', { documentId: 'demo-v1.dxf', committedVersion: null }],
    ['foreign', { documentId: 'demo-v1.dxf', committedVersion: 2 }],
    ['foreign', { documentId: 'demo-v1.dxf', committedVersion: '1' }],
    ['foreign', { documentId: undefined }], ['foreign', { documentId: 1 }],
    ['foreign', { documentId: false }], ['foreign', { documentId: {} }],
    ['foreign', { documentId: 'solar-starter.dxf', committedVersion: 1 }],
  ])('row13 identifies %s from the displayed document and solve', (status, input) => {
    expect(solarRouteStatus({ ...clean, ...input })).toBe(status)
  })
  it('row14 displays routes only while ready and shown', () => {
    for (const status of ['ineligible', 'stale', 'foreign', 'loading', 'unavailable', 'ready']) {
      for (const shown of [false, true]) {
        expect(solarRouteDisplay({ status, shown, routes })).toBe(status === 'ready' && shown ? routes : undefined)
      }
    }
  })
  it('row15 enables and presses the toggle only with usable routes', () => {
    const onToggle = vi.fn()
    for (const status of ['ineligible', 'stale', 'foreign', 'loading', 'unavailable']) {
      const control = solarStringsControl(status, true, onToggle)
      expect(control).toMatchObject({ disabled: true, pressed: false })
      expect(control.reason.length).toBeGreaterThanOrEqual(12)
      expect(control.onClick).toBeUndefined()
    }
    expect(solarStringsControl('foreign', true, onToggle).reason).toContain('rooftop demo')
    for (const shown of [false, true]) {
      const control = solarStringsControl('ready', shown, onToggle)
      expect(control).toMatchObject({ disabled: false, pressed: shown })
      control.onClick()
    }
    expect(onToggle).toHaveBeenCalledTimes(2)
  })
})

describe('row11 Solar catalog gate parity', () => {
  it.each([
    ['running', { running: true }], ['preview', { previewing: true }],
    ['write lock', { writeLocked: true }], ['entitlement', { writeEntitled: false }],
    ['dirty engine', { engineDirty: true }], ['unwired MCP', {}],
  ])('row11 retains the Draw catalog reason for %s', (name, gate) => {
    for (const family_id of ['stringing', 'placement', 'measurement', 'selection']) {
      const capability = { name: 'catalog-member', capabilities: ['drawing.write'],
        ...(name === 'unwired MCP' ? { mcp_source: { server_id: 'abcdef0123456789abcdef01', tool: 'list-items' } } : {}) }
      const family = { family_id, label: family_id, capabilities: [capability] }
      const draw = catalogClusters([family], gate)[0].tools[0]
      const solar = profileRibbonTabs('solar', { families: [family], catalogOptions: gate })[1].clusters
        .find((cluster) => cluster.id === family_id).tools.find((tool) => tool.id === capability.name)
      expect(solar.disabled).toBe(true)
      expect(solar.reason).toBe(draw.reason)
      expect(solar.reason.length).toBeGreaterThan(0)
    }
  })
  it('clears the console selection only when one exists', () => {
    const onClearSelection = vi.fn()
    const clear = profileRibbonTabs('solar', { selectedHandle: '9', onClearSelection })[1].clusters[4].tools.at(-1)
    expect(clear.disabled).toBe(false)
    clear.onClick()
    expect(onClearSelection).toHaveBeenCalledOnce()
  })
})

describe('profileRibbonTabs', () => {
  it('keeps the drafting tab order and reasons, with caller-owned clusters', () => {
    expect(profileRibbonTabs('drafting')).toEqual(RIBBON_TABS.map((tab) => ({ ...tab, clusters: [] })))
    for (const profile of ['unknown', null, undefined, {}, ['solar'], 7]) {
      expect(profileRibbonTabs(profile)).toEqual(profileRibbonTabs('drafting'))
    }
  })

  it('row10 inserts Solar after Draw with four honest empty families and local seats', () => {
    for (const families of [undefined, [], [{ family_id: 'stringing', capabilities: [] }, { id: 'placement', capabilities: [] }]]) {
      const tabs = profileRibbonTabs('solar', { families })
      expect(tabs.map((tab) => tab.id)).toEqual(['draw', 'solar', 'model', 'insert', 'annotate', 'view', 'manage'])
      expect(tabs.filter((tab) => tab.id !== 'solar')).toEqual(profileRibbonTabs('drafting'))
      expect(tabs[1].clusters.map(({ id, label, kind }) => ({ id, label, kind }))).toEqual([
        { id: 'solar-panels', label: 'Panel placement', kind: 'group' },
        { id: 'stringing', label: 'Stringing', kind: 'group' },
        { id: 'placement', label: 'Equipment placement', kind: 'group' },
        { id: 'measurement', label: 'Measure', kind: 'group' },
        { id: 'selection', label: 'Select', kind: 'group' },
      ])
      expect(tabs[1].clusters[0].tools).toEqual([]) // Filled by the engine consumer.
      for (const cluster of tabs[1].clusters.slice(1)) {
        const empty = cluster.tools.find((tool) => tool.id === `${cluster.id}:empty`)
        expect(empty).toMatchObject({ disabled: true, reason: `No ${cluster.id} tools in this catalog yet` })
        expect(empty.onClick).toBeUndefined()
      }
      expect(tabs[1].clusters[1].tools[0].label).toBe('Show solved rooftop strings')
      expect(tabs[1].clusters[4].tools.at(-1)).toMatchObject({ label: 'Clear selection', disabled: true })
    }
  })

  it('uses the catalog tool projection and gates for real solar families', () => {
    const onRun = vi.fn()
    const read = { name: 'string-panels', label: 'String panels', icon: 'layers', description: 'Read panel strings.', placement: { tab: 'draw', size: 'row' } }
    const write = { name: 'place-inverter', capabilities: ['drawing.write'] }
    const families = [
      { family_id: 'stringing', label: 'Strings', capabilities: [read] },
      { id: 'placement', label: 'Placement', capabilities: [write] },
    ]
    const ctx = { families, onRun, catalogOptions: { writeLocked: true, writeLockNote: 'Held by another editor' } }
    const [, stringing, placement] = profileRibbonTabs('solar', ctx)[1].clusters
    expect(stringing.tools[1]).toMatchObject({ id: read.name, label: read.name, text: read.label, icon: 'layers', size: 'row', title: read.description, disabled: false, reason: '' })
    stringing.tools[1].onClick()
    expect(onRun).toHaveBeenCalledTimes(1)
    expect(onRun).toHaveBeenCalledWith(read)
    expect(placement.tools[0]).toMatchObject({ disabled: true, write: true, reason: 'Held by another editor' })
    expect(profileRibbonTabs('solar', { ...ctx, catalogOptions: { running: true } })[1].clusters[1].tools[1].reason).toBe(REASONS.running)
    // The records are the catalog projection's own: a tool that names its own
    // tab still seats on Solar (the family is the home), and a write tool is
    // gated by the same entitlement rung with the same reason.
    const unentitled = profileRibbonTabs('solar', { families, onRun, catalogOptions: { writeEntitled: false } })[1].clusters
    expect(unentitled[1].tools[1]).toMatchObject({ id: read.name, disabled: false, reason: '' })
    expect(unentitled[2].tools[0]).toMatchObject({ id: write.name, write: true, disabled: true, reason: REASONS.writeUnentitled })
  })

  it('wires project, file, conversation, activity and catalog handlers', () => {
    const handlers = Array.from({ length: 8 }, () => vi.fn())
    const [onOpen, onChange, onCreate, onUpload, onNew, onJobs, onReceipts, onRequestRun] = handlers
    const tabs = profileRibbonTabs('project', {
      project: { onOpen, onChange, onCreate }, files: { onUpload }, conversation: { onNew },
      activity: { onJobs, onReceipts }, families: FAMS, catalogOptions: { onRequestRun },
    })
    expect(tabs.map(({ id, label }) => [id, label])).toEqual([['project', 'Project'], ['tools', 'Tools'], ['activity', 'Activity']])
    expect(tabs[0].clusters.map((cluster) => cluster.label)).toEqual(['Project', 'Files', 'Conversation'])
    expect(tabs[2].clusters.map((cluster) => cluster.label)).toEqual(['Jobs', 'Receipts'])
    const commands = [...tabs[0].clusters, ...tabs[2].clusters].flatMap((cluster) => cluster.tools)
    expect(commands.map((tool) => tool.label)).toEqual(['Open project', 'Change project', 'Create project', 'Upload drawing', 'New conversation', 'Open job monitor', 'Open receipts'])
    commands.forEach((tool) => { expect(tool.disabled).toBe(false); tool.onClick() })
    handlers.slice(0, 7).forEach((handler) => expect(handler).toHaveBeenCalledTimes(1))
    const withoutClicks = (clusters) => clusters.map((cluster) => ({ ...cluster, tools: cluster.tools.map(({ onClick, ...tool }) => tool) }))
    expect(withoutClicks(tabs[1].clusters)).toEqual(withoutClicks(catalogClusters(FAMS, { onRequestRun })))
    tabs[1].clusters[0].tools[0].onClick()
    expect(onRequestRun).toHaveBeenCalledWith(FAMS[0].capabilities[0], null, RIBBON_RATIONALE, 'ribbon')
  })

  it('disables missing or invalid project handlers with the fixed profile reasons', () => {
    const tabs = profileRibbonTabs('project', {
      project: { onOpen: null, onChange: false, onCreate: 'create' },
      files: {}, conversation: { onNew: 7 }, activity: { onJobs: {}, onReceipts: [] }, families: [],
    })
    const tools = [...tabs[0].clusters, ...tabs[2].clusters].flatMap((cluster) => cluster.tools)
    expect(tools.map((tool) => tool.reason)).toEqual([
      PROFILE_REASONS.openProject, PROFILE_REASONS.changeProject, PROFILE_REASONS.createProject,
      PROFILE_REASONS.uploadDrawing, PROFILE_REASONS.newConversation, PROFILE_REASONS.openJobs, PROFILE_REASONS.openReceipts,
    ])
    const expectedIcons = {
      'project:open': 'open',
      'project:change': 'open',
      'project:create': 'new-file',
      'files:upload': 'import',
      'conversation:new': 'leader',
      'activity:jobs': 'history',
      'activity:receipts': 'save',
    }
    for (const tool of tools) {
      expect(tool).toMatchObject({ disabled: true, icon: expectedIcons[tool.id], title: tool.label })
      expect(tool.onClick).toBeUndefined()
    }
    // Reason text is fixed per tool; ctx cannot override it.
    const overridden = profileRibbonTabs('project', { project: { onOpen: null, reasons: { open: 'Custom' } }, files: { reason: 'Custom' } })
    expect(overridden[0].clusters[0].tools[0].reason).toBe(PROFILE_REASONS.openProject)
    expect(overridden[0].clusters[1].tools[0].reason).toBe(PROFILE_REASONS.uploadDrawing)
    expect(overridden[1].clusters).toEqual(catalogClusters([]))
  })

  it('keeps ship statuses honest and enables only real launch and receipt handlers', () => {
    const onLaunch = vi.fn()
    const onReceipts = vi.fn()
    const [tab] = profileRibbonTabs('ship', { ship: { onLaunch, onReceipts } })
    expect([tab.id, tab.label]).toEqual(['ship', 'Ship'])
    expect(tab.clusters.map((cluster) => cluster.label)).toEqual(['Revision', 'Readiness', 'Ship', 'Receipts'])
    const tools = tab.clusters.flatMap((cluster) => cluster.tools)
    expect(tools.map((tool) => tool.label)).toEqual(['Approved revision', 'Mounted Apple readiness', 'TestFlight build', 'Open ship receipts'])
    // The two status rows have no handler to bind yet: disabled, and they say so.
    expect(tools.slice(0, 2).map((tool) => [tool.disabled, tool.reason, tool.onClick])).toEqual([
      [true, PROFILE_REASONS.approvedRevision, undefined], [true, PROFILE_REASONS.appleReadiness, undefined],
    ])
    expect(tools[2].disabled).toBe(false)
    tools[2].onClick()
    expect(onLaunch).toHaveBeenCalledTimes(1)
    tools[3].onClick()
    expect(onReceipts).toHaveBeenCalledTimes(1)
    // No launch handler: no launch path is implied.
    const [, , launch, receipts] = profileRibbonTabs('ship', { ship: { onLaunch: 'go', launchReason: 'ignored' } })[0].clusters.map((cluster) => cluster.tools[0])
    expect(launch).toMatchObject({ disabled: true, reason: PROFILE_REASONS.testflightBuild })
    expect(launch.onClick).toBeUndefined()
    expect(receipts).toMatchObject({ disabled: true, reason: PROFILE_REASONS.shipReceipts })
    expect(receipts.onClick).toBeUndefined()
  })

  it('R2-K disables New conversation while a project is open, with the project reason', () => {
    const onNew = vi.fn()
    const newTool = (conversation) => profileRibbonTabs('project', { conversation, families: [] })[0].clusters
      .flatMap((cluster) => cluster.tools).find((tool) => tool.id === 'conversation:new')
    const open = newTool({ onNew, projectOpen: true })
    expect(open).toMatchObject({ disabled: true, reason: 'Project chats are one continuous conversation' })
    expect(open.reason).toBe(PROFILE_REASONS.projectConversation)
    expect(open.onClick).toBeUndefined()
    expect(onNew).not.toHaveBeenCalled()
    const standalone = newTool({ onNew, projectOpen: false })
    expect(standalone.disabled).toBe(false)
    standalone.onClick()
    expect(onNew).toHaveBeenCalledTimes(1)
    expect(newTool({ onNew: null, projectOpen: 'yes' }).reason).toBe(PROFILE_REASONS.newConversation)
  })

  it('freezes one plain sentence per profile tool', () => {
    expect(Object.isFrozen(PROFILE_REASONS)).toBe(true)
    for (const sentence of Object.values(PROFILE_REASONS)) {
      expect(typeof sentence).toBe('string')
      expect(sentence.length).toBeGreaterThanOrEqual(12)
    }
  })

  it('handles absent and malformed context without inventing enabled commands', () => {
    for (const ctx of [undefined, null, false, 42, 'context', [], {
      project: null, files: [], conversation: false, activity: 'jobs', ship: { onLaunch: true, launchReason: {} },
      catalogOptions: { onRequestRun: 'run', onOpenFamily: true, writeLockNote: {} },
      families: [null, false, [], { id: 'stringing', capabilities: {} }, { id: 'placement', capabilities: [null, {}, false] }],
    }]) {
      for (const profile of ['drafting', 'solar', 'project', 'ship']) {
        const tabs = profileRibbonTabs(profile, ctx)
        for (const tool of tabs.flatMap((tab) => tab.clusters.flatMap((cluster) => cluster.tools))) {
          expect(tool.disabled).toBe(true)
          expect(typeof tool.reason).toBe('string')
          expect(tool.reason.length).toBeGreaterThan(0)
          expect(tool.onClick).toBeUndefined()
        }
      }
    }
  })
})

describe('CAD catalog solar availability', () => {
  const ready = { entitled: true, engine_ready: true, input_ready: true, implemented: true, refusal_reasons: [] }
  const row = (availability) => ({
    name: 'solar-correct-string', capabilities: ['drawing.write'], availability,
    solar: { schema: 'leaf.solar-tool-view.v1', name: 'solar-correct-string', family: 'stringing',
      wave: 1, order: 10, entitlement: 'run_write', interaction: { mode: 'none' } },
  })
  const families = (tool) => [{ family_id: 'stringing', label: 'Stringing', capabilities: [tool] }]
  const cad = (tool, gate = {}) => catalogClusters(families(tool), { solarRail: {}, ...gate })[0].tools[0]
  const rail = (tool, options = {}) => profileRibbonTabs('solar', { ...options, solarRail: { families: families(tool) } })[1]
    .clusters.flatMap((cluster) => cluster.tools).find((item) => item.id === tool.name)

  it('disables a solar tool whose readiness field is missing when the Solar feature is on', () => {
    const tool = row(ready)
    delete tool.availability
    expect(cad(tool)).toMatchObject({ disabled: true, reason: 'Tool readiness has not loaded for this drawing' })
    expect(cad(tool).reason).toBe(rail(tool).reason)
  })

  it('enables the same solar tool without readiness when the Solar feature is off', () => {
    const tool = row(ready)
    delete tool.availability
    for (const solarRail of [null, undefined]) {
      expect(cad(tool, { solarRail })).toMatchObject({ disabled: false, reason: '' })
    }
  })

  it.each([
    ['array', []], ['string', 'ready'], ['null', null],
  ])('disables a solar tool with %s readiness', (_label, availability) => {
    const tool = row(availability)
    expect(cad(tool)).toMatchObject({ disabled: true, reason: 'Tool readiness has not loaded for this drawing' })
    expect(cad(tool).reason).toBe(rail(tool).reason)
  })

  it('disables an invalid Solar view even when its readiness is ready', () => {
    const tool = { ...row(ready), solar: { schema: 'x' } }
    expect(cad(tool)).toMatchObject({ disabled: true, reason: 'Tool readiness has not loaded for this drawing' })
    expect(cad(tool).reason).toBe(rail(tool).reason)
  })

  it('keeps an input-unready form disabled on CAD while the Solar typed-form opener enables it', () => {
    const tool = row({ ...ready, input_ready: false, refusal_reasons: ['strings_required'] })
    tool.solar.interaction = { mode: 'form' }
    const solarTypedForm = vi.fn(() => true)
    expect(cad(tool)).toMatchObject({ disabled: true, reason: SOLAR_REFUSAL_REASONS.strings_required })
    expect(cad(tool).reason).toBe(rail(tool).reason)
    expect(rail(tool, { solarTypedForm })).toMatchObject({ disabled: false, reason: '' })
    expect(solarTypedForm).toHaveBeenCalledWith(tool.name, tool.availability)
  })

  it('disables an input-unready solar tool with the same reason as the Solar rail', () => {
    const tool = row({ ...ready, input_ready: false, refusal_reasons: ['drawing_context_required'] })
    expect(cad(tool)).toMatchObject({ disabled: true, reason: SOLAR_REFUSAL_REASONS.drawing_context_required })
    expect(cad(tool).reason).toBe(rail(tool).reason)
    const placed = { ...tool, placement: { tab: 'manage' } }
    expect(catalogTabClusters(families(placed)).manage[0].tools[0])
      .toMatchObject({ disabled: true, reason: rail(tool).reason })
  })

  it('enables all-four-ready solar tools and keeps their catalog click handler', () => {
    const tool = row(ready)
    const onRequestRun = vi.fn()
    const projected = cad(tool, { onRequestRun })
    expect(projected).toMatchObject({ disabled: false, reason: '' })
    projected.onClick()
    expect(onRequestRun).toHaveBeenCalledWith(tool, null, RIBBON_RATIONALE, 'ribbon')
  })

  it('leaves a generic tool without availability enabled under the existing gates', () => {
    const tool = { name: 'count-by-layer', capabilities: ['drawing.read'] }
    expect(cad(tool)).toMatchObject({ disabled: false, reason: '', write: false })
    expect(cad(tool, { writeLocked: true, writeEntitled: false, engineDirty: true }))
      .toMatchObject({ disabled: false, reason: '' })
    expect(cad(tool, { running: true })).toMatchObject({ disabled: true, reason: REASONS.running })
  })

  it('keeps every existing gate ahead of the availability refusal', () => {
    const tools = [
      row({ ...ready, input_ready: false, refusal_reasons: ['drawing_context_required'] }),
      row(undefined), row([]), row('ready'), row(null), { ...row(ready), solar: { schema: 'x' } },
    ]
    for (const [gate, reason] of [
      [{ running: true, previewing: true, writeLocked: true }, REASONS.running],
      [{ previewing: true, writeLocked: true }, REASONS.previewing],
      [{ writeLocked: true, writeEntitled: false, engineDirty: true }, REASONS.writeLocked],
      [{ writeLocked: true, writeLockNote: 'Held by another editor' }, 'Held by another editor'],
      [{ writeEntitled: false, engineDirty: true }, REASONS.writeUnentitled],
      [{ engineDirty: true }, REASONS.unsavedEngineEdits],
    ]) {
      for (const tool of tools) expect(cad(tool, gate)).toMatchObject({ disabled: true, reason })
    }
    for (const tool of tools) {
      const mcp = { ...tool, mcp_source: { server_id: 'abcdef0123456789abcdef01', tool: 'list-items' } }
      expect(cad(mcp, { running: true })).toMatchObject({ disabled: true, reason: REASONS.mcpToolNotWired })
    }
  })

  it('maps ordered, unknown and absent refusal codes exactly like the Solar rail', () => {
    for (const refusal_reasons of [
      ['valid_settings_required', 'entitlement_required'], ['constructor'], [], null,
    ]) {
      const tool = row({ ...ready, input_ready: false, refusal_reasons })
      const reason = solarRailReason(tool.availability, { openTypedForm: false })
      expect(cad(tool)).toMatchObject({ disabled: true, reason })
      expect(cad(tool).reason).toBe(rail(tool).reason)
    }
  })
})

describe('catalogClusters', () => {
  it('drops the surface word from catalog display text without a Solar rail', () => {
    const families = [{ family_id: 'solar', label: 'Solar', capabilities: [{ name: 'solar_select_by_zone' }] }]
    expect(catalogClusters(families, { surfaceWord: 'Solar' })[0].tools[0])
      .toMatchObject({ text: 'Select by zone', label: 'solar_select_by_zone' })
    expect(catalogClusters(families)[0].tools[0])
      .toMatchObject({ text: 'Solar select by zone', label: 'solar_select_by_zone' })
  })

  it('drops the surface word from placed catalog display text without a Solar rail', () => {
    const families = [{
      family_id: 'solar', label: 'Solar',
      capabilities: [{ name: 'solar_select_by_zone', placement: { tab: 'draw' }, capabilities: [] }],
    }]
    expect(catalogTabClusters(families, { surfaceWord: 'Solar' }).draw[0].tools[0])
      .toMatchObject({ text: 'Select by zone', label: 'solar_select_by_zone' })
    expect(catalogTabClusters(families).draw[0].tools[0])
      .toMatchObject({ text: 'Solar select by zone', label: 'solar_select_by_zone' })
  })

  it('drops the surface word from Solar profile family tools without a Solar rail', () => {
    const families = [{ family_id: 'stringing', label: 'Stringing', capabilities: [{ name: 'solar_commit_solve' }] }]
    const tabs = profileRibbonTabs('solar', { families })
    const stringing = tabs.flatMap((tab) => tab.clusters).find((cluster) => cluster.label === 'Stringing')
    expect(stringing.tools.find((tool) => tool.id === 'solar_commit_solve'))
      .toMatchObject({ text: 'Commit solve', label: 'solar_commit_solve' })
  })

  it.each([
    [true, 'Commit solve'],
    [false, 'Solar commit solve'],
  ])('uses the Solar display prefix only off the Solar surface (solarRail: %j)', (solarRail, text) => {
    const families = [{ family_id: 'solar', label: 'Solar', capabilities: [{ name: 'solar_commit_solve' }] }]
    const tool = catalogClusters(families, { solarRail })[0].tools[0]
    expect(tool).toMatchObject({ text, label: 'solar_commit_solve' })
  })

  it('maps one family cluster per family and arms the catalog run path with ribbon attribution', () => {
    const onRequestRun = vi.fn()
    const clusters = catalogClusters(FAMS, { onRequestRun })
    expect(clusters.map((c) => [c.id, c.kind])).toEqual([['measurement', 'family'], ['custom', 'family']])
    const read = toolsOf(clusters[0])['count-by-layer']
    expect(read.disabled).toBe(false)
    expect(read.write).toBe(false)
    read.onClick()
    expect(onRequestRun).toHaveBeenCalledWith(FAMS[0].capabilities[0], null, RIBBON_RATIONALE, 'ribbon')
  })

  it('disables write tools under the single-writer lock with the reason, and leaves read tools live', () => {
    const clusters = catalogClusters(FAMS, { onRequestRun: () => {}, writeLocked: true })
    const write = toolsOf(clusters[1])['delete-marked-panel']
    expect(write.disabled).toBe(true)
    expect(write.reason).toBe(REASONS.writeLocked)
    expect(toolsOf(clusters[0])['count-by-layer'].disabled).toBe(false)
  })

  it('W4g-2: unsaved browser-engine edits disable write tools with the reason; read tools stay live; the lock outranks it', () => {
    const dirty = catalogClusters(FAMS, { onRequestRun: () => {}, engineDirty: true })
    const write = toolsOf(dirty[1])['delete-marked-panel']
    expect(write.disabled).toBe(true)
    expect(write.reason).toBe(REASONS.unsavedEngineEdits)
    expect(toolsOf(dirty[0])['count-by-layer'].disabled).toBe(false)
    const both = catalogClusters(FAMS, { onRequestRun: () => {}, engineDirty: true, writeLocked: true })
    expect(toolsOf(both[1])['delete-marked-panel'].reason).toBe(REASONS.writeLocked)
    const clean = catalogClusters(FAMS, { onRequestRun: () => {}, engineDirty: false })
    expect(toolsOf(clean[1])['delete-marked-panel'].disabled).toBe(false)
  })

  it('prefers the caller-supplied lock note and names the plan when unentitled', () => {
    const locked = catalogClusters(FAMS, { onRequestRun: () => {}, writeLocked: true, writeLockNote: 'held by ops' })
    expect(toolsOf(locked[1])['delete-marked-panel'].reason).toBe('held by ops')
    const unentitled = catalogClusters(FAMS, { onRequestRun: () => {}, writeEntitled: false })
    expect(toolsOf(unentitled[1])['delete-marked-panel'].reason).toBe(REASONS.writeUnentitled)
  })

  it('disables everything during a run or preview and names the distinct reason', () => {
    const running = catalogClusters(FAMS, { onRequestRun: () => {}, running: true })
    expect(running.flatMap((c) => c.tools).every((t) => t.disabled && t.reason === REASONS.running)).toBe(true)
    const previewing = catalogClusters(FAMS, { onRequestRun: () => {}, previewing: true })
    expect(previewing.flatMap((c) => c.tools).every((t) => t.disabled && t.reason === REASONS.previewing)).toBe(true)
  })

  it('an empty fold is ONE honest cluster with the sentence and zero tools', () => {
    for (const families of [[], null, undefined]) {
      const clusters = catalogClusters(families, { onRequestRun: () => {} })
      expect(clusters).toHaveLength(1)
      expect(clusters[0].tools).toEqual([])
      expect(clusters[0].note).toBe('No tools for this surface yet.')
    }
  })

  // Standardization slice 8c. Nothing is projected onto any real catalog yet
  // (server/mcp_tool_projection.py always returns []), so this is a fixture:
  // no live surface can produce this record today, but the honesty path that
  // will disable it once one does is real and pinned here, not left to be
  // discovered the day the projection stops being empty.
  it('an mcp-sourced tool cannot run on this surface yet, and says so', () => {
    const mcpFams = [{
      family_id: 'measurement',
      label: 'Measurement',
      capabilities: [{
        name: 'list-linked-service-items',
        description: 'Lists items from a connected service.',
        capabilities: ['drawing.read'],
        mcp_source: { server_id: 'abcdef0123456789abcdef01', tool: 'list-items' },
      }],
    }]
    const clusters = catalogClusters(mcpFams, { onRequestRun: () => {} })
    const tool = toolsOf(clusters[0])['list-linked-service-items']
    expect(tool.disabled).toBe(true)
    expect(tool.reason).toBe(REASONS.mcpToolNotWired)
    expect(tool.mcpSource).toEqual({ server_id: 'abcdef0123456789abcdef01', tool: 'list-items' })
  })

  it('a hostile mcp_source is dropped, so the tool runs like an ordinary catalog row', () => {
    const badFams = [{
      family_id: 'measurement',
      label: 'Measurement',
      capabilities: [{
        name: 'count-by-layer',
        description: 'Counts entities per layer.',
        capabilities: ['drawing.read'],
        mcp_source: { server_id: 'not-hex-shaped', tool: 'list-items' },
      }],
    }]
    const clusters = catalogClusters(badFams, { onRequestRun: () => {} })
    const tool = toolsOf(clusters[0])['count-by-layer']
    expect(tool.disabled).toBe(false)
    expect(tool.mcpSource).toBeUndefined()
  })
})

describe('the rail affordances the band carries while the rail is hidden', () => {
  it('a family cluster label opens that family when a handler is given, and is decoration otherwise', () => {
    const onOpenFamily = vi.fn()
    const [cluster] = catalogClusters(FAMS, { onRequestRun: () => {}, onOpenFamily })
    expect(cluster.labelTitle).toBe('Open Measurement in the tool rail (1 tools)')
    cluster.onLabelClick()
    expect(onOpenFamily).toHaveBeenCalledWith(FAMS[0])
    const [plain] = catalogClusters(FAMS, { onRequestRun: () => {} })
    expect(plain.onLabelClick).toBeNull()
  })

  it('railCluster is one real command: expand the hidden rail', () => {
    const onExpand = vi.fn()
    const cluster = railCluster({ onExpand })
    expect(cluster.tools.map((t) => t.id)).toEqual(['rail-expand'])
    cluster.tools[0].onClick()
    expect(onExpand).toHaveBeenCalledTimes(1)
  })
})

describe('viewCluster', () => {
  it('drives the viewer ref surface and is disabled with a reason without a drawing', () => {
    const viewer = { setView: vi.fn(() => true), getPose: () => ({ zoom: 2 }) }
    const on = viewCluster({ viewerRef: { current: viewer }, hasDrawing: true })
    toolsOf(on).fit.onClick()
    expect(viewer.setView).toHaveBeenCalledWith('home')
    toolsOf(on)['zoom-in'].onClick()
    expect(viewer.setView).toHaveBeenLastCalledWith({ zoom: 2.5 })
    const off = viewCluster({ viewerRef: { current: null }, hasDrawing: false })
    expect(off.tools.every((t) => t.disabled && t.reason === REASONS.noDrawing)).toBe(true)
    // A missing viewer is a no-op, never a throw.
    expect(() => toolsOf(off).fit.onClick()).not.toThrow()
  })

  it('S3: Fit calls onBeforeJump once, before setView(home); zoom never calls it', () => {
    const order = []
    const viewer = { setView: vi.fn((pose) => { order.push(['setView', pose]); return true }), getPose: () => ({ zoom: 2 }) }
    const onBeforeJump = vi.fn(() => { order.push(['before']) })
    const tools = toolsOf(viewCluster({ viewerRef: { current: viewer }, hasDrawing: true, onBeforeJump }))
    tools.fit.onClick()
    expect(onBeforeJump).toHaveBeenCalledTimes(1)
    expect(order).toEqual([['before'], ['setView', 'home']])
    tools['zoom-in'].onClick()
    tools['zoom-out'].onClick()
    expect(onBeforeJump).toHaveBeenCalledTimes(1)
    // Without onBeforeJump, Fit behaves exactly as before.
    const plain = { setView: vi.fn(() => true), getPose: () => ({ zoom: 2 }) }
    toolsOf(viewCluster({ viewerRef: { current: plain }, hasDrawing: true })).fit.onClick()
    expect(plain.setView).toHaveBeenCalledTimes(1)
    expect(plain.setView).toHaveBeenCalledWith('home')
  })

  it('carries the Properties pane toggle only when the caller owns the pane, as a pressed-state tool', () => {
    expect(toolsOf(viewCluster({ viewerRef: { current: null }, hasDrawing: true }))['properties-pane']).toBeUndefined()
    const onTogglePane = vi.fn()
    const open = toolsOf(viewCluster({ viewerRef: { current: null }, hasDrawing: false, paneOpen: true, onTogglePane }))['properties-pane']
    expect(open.pressed).toBe(true)
    expect(open.disabled).toBeUndefined()
    open.onClick()
    expect(onTogglePane).toHaveBeenCalledTimes(1)
    const closed = toolsOf(viewCluster({ viewerRef: { current: null }, hasDrawing: true, paneOpen: false, onTogglePane }))['properties-pane']
    expect(closed.pressed).toBe(false)
    expect(closed.title).toMatch(/Open/)
  })
})

describe('versionCluster', () => {
  it('gates undo/redo/history exactly like the toolbar, each with its reason', () => {
    const onUndo = vi.fn(); const onRedo = vi.fn(); const onToggleHistory = vi.fn()
    const live = toolsOf(versionCluster({ hasVersions: true, canUndo: true, canRedo: false, onUndo, onRedo, onToggleHistory, historyOpen: true }))
    expect(live.undo.disabled).toBe(false)
    live.undo.onClick(); expect(onUndo).toHaveBeenCalledTimes(1)
    expect(live.redo.disabled).toBe(true)
    expect(live.redo.reason).toBe(REASONS.nothingToRedo)
    expect(live.history.expanded).toBe(true)
    live.history.onClick(); expect(onToggleHistory).toHaveBeenCalledTimes(1)
  })

  it('the shared reasons win in resolution order: no versions, busy, running, preview, blocked', () => {
    const base = { hasVersions: true, canUndo: true, canRedo: true }
    expect(toolsOf(versionCluster({ ...base, hasVersions: false })).undo.reason).toBe(REASONS.noVersions)
    expect(toolsOf(versionCluster({ ...base, versionBusy: true })).undo.reason).toBe(REASONS.versionBusy)
    expect(toolsOf(versionCluster({ ...base, running: true })).redo.reason).toBe(REASONS.running)
    expect(toolsOf(versionCluster({ ...base, previewing: true })).undo.reason).toBe(REASONS.previewing)
    expect(toolsOf(versionCluster({ ...base, mutationsBlocked: true })).undo.reason).toBe(REASONS.mutationsBlocked)
    // History ignores the mutation gates: reading the chain is never a write.
    expect(toolsOf(versionCluster({ ...base, previewing: true, mutationsBlocked: true })).history.disabled).toBe(false)
  })
})

describe('layersCluster', () => {
  it('one pressed toggle per layer, visible unless the map says false, calling the toggle by name', () => {
    const onToggle = vi.fn()
    const cluster = layersCluster({ layers: ['Panels', 'Roof'], counts: { Panels: 3 }, visibleLayers: { Roof: false }, onToggle })
    expect(cluster.tools.map((t) => [t.label, t.pressed])).toEqual([['Panels', true], ['Roof', false]])
    expect(cluster.tools[0].title).toBe('Hide Panels (3)')
    expect(cluster.tools[1].title).toBe('Show Roof (0)')
    cluster.tools[1].onClick()
    expect(onToggle).toHaveBeenCalledWith('Roof')
    expect(cluster.note).toBeNull()
  })

  it('bounds the strip and names the remainder; no layers is an honest note', () => {
    const layers = Array.from({ length: MAX_LAYER_TOOLS + 4 }, (_, i) => `L${i}`)
    const cluster = layersCluster({ layers, onToggle: () => {} })
    expect(cluster.tools).toHaveLength(MAX_LAYER_TOOLS)
    expect(cluster.note).toBe('+4 more in the Layers palette')
    const empty = layersCluster({ layers: undefined })
    expect(empty.tools).toEqual([])
    expect(empty.note).toBe(REASONS.noDrawing)
  })
})

describe('the tool record carries icon, size and tab (slice 3)', () => {
  // The regression this whole slice must not cause: a catalog whose tools
  // declare NOTHING renders byte-identically to before the record grew fields.
  it('is byte-identical for tools that declare no icon and no placement', () => {
    const onRequestRun = () => {}
    const clusters = catalogClusters(FAMS, { onRequestRun })
    expect(clusters.map((c) => ({
      id: c.id,
      label: c.label,
      kind: c.kind,
      tools: c.tools.map(({ onClick, ...rest }) => rest),
    }))).toEqual([
      {
        id: 'measurement',
        label: 'Measurement',
        kind: 'family',
        tools: [{
          id: 'count-by-layer',
          label: 'count-by-layer',
          text: 'Count by layer',
          icon: 'toolbox',
          size: 'large',
          title: 'Counts entities per layer.',
          write: false,
          disabled: false,
          reason: '',
        }],
      },
      {
        id: 'custom',
        label: 'Custom authored tools',
        kind: 'family',
        tools: [{
          id: 'delete-marked-panel',
          label: 'delete-marked-panel',
          text: 'Delete marked panel',
          icon: 'toolbox',
          size: 'large',
          title: 'Deletes the marked panel.',
          write: true,
          disabled: false,
          reason: '',
        }],
      },
    ])
    expect(catalogTabClusters(FAMS, { onRequestRun })).toEqual({})
  })

  it('reads the icon and the size off the record when it declares them', () => {
    const fams = [{
      family_id: 'measurement',
      label: 'Measurement',
      capabilities: [
        { name: 'count-by-layer', icon: 'layers', placement: { size: 'small' }, capabilities: [] },
        { name: 'measure-panel-area', capabilities: [] },
      ],
    }]
    const tools = toolsOf(catalogClusters(fams, { onRequestRun: () => {} })[0])
    expect([tools['count-by-layer'].icon, tools['count-by-layer'].size]).toEqual(['layers', 'small'])
    expect([tools['measure-panel-area'].icon, tools['measure-panel-area'].size]).toEqual(['toolbox', 'large'])
  })

  it('ignores an unknown size rather than rendering an unknown ribbon shape', () => {
    const fams = [{
      family_id: 'measurement', label: 'Measurement',
      capabilities: [{ name: 'count-by-layer', placement: { size: 'huge' }, capabilities: [] }],
    }]
    expect(toolsOf(catalogClusters(fams, { onRequestRun: () => {} })[0])['count-by-layer'].size).toBe('large')
  })

  it('moves a tool that names a tab OUT of the families panel and into that tab', () => {
    const onRequestRun = vi.fn()
    const fams = [{
      family_id: 'measurement',
      label: 'Measurement',
      capabilities: [
        { name: 'count-by-layer', placement: { tab: 'annotate' }, capabilities: [] },
        { name: 'measure-panel-area', capabilities: [] },
      ],
    }]
    const stay = catalogClusters(fams, { onRequestRun })
    expect(stay.map((c) => c.id)).toEqual(['measurement'])
    expect(Object.keys(toolsOf(stay[0]))).toEqual(['measure-panel-area'])

    const byTab = catalogTabClusters(fams, { onRequestRun })
    expect(Object.keys(byTab)).toEqual(['annotate'])
    expect(byTab.annotate.map((c) => [c.id, c.label])).toEqual([['measurement@annotate', 'Measurement']])
    const placed = toolsOf(byTab.annotate[0])['count-by-layer']
    placed.onClick()
    expect(onRequestRun).toHaveBeenCalledWith(
      fams[0].capabilities[0], null, RIBBON_RATIONALE, 'ribbon')
  })

  it('seats one family on two tabs as two distinct clusters', () => {
    const fams = [{
      family_id: 'measurement',
      label: 'Measurement',
      capabilities: [
        { name: 'a', placement: { tab: 'draw' }, capabilities: [] },
        { name: 'b', placement: { tab: 'view' }, capabilities: [] },
      ],
    }]
    const byTab = catalogTabClusters(fams, { onRequestRun: () => {} })
    expect(byTab.draw[0].id).toBe('measurement@draw')
    expect(byTab.view[0].id).toBe('measurement@view')
    // Every tool moved, so the families panel keeps no empty shell.
    expect(catalogClusters(fams, { onRequestRun: () => {} })).toEqual([
      { id: 'tools', label: 'Tools', kind: 'group', note: CATALOG_TOOL_NOTE_ALL_PLACED, tools: [] },
    ])
  })

  it('an unknown tab leaves the tool exactly where it renders today', () => {
    const fams = [{
      family_id: 'measurement', label: 'Measurement',
      capabilities: [{ name: 'count-by-layer', placement: { tab: 'model' }, capabilities: [] }],
    }]
    expect(Object.keys(toolsOf(catalogClusters(fams, { onRequestRun: () => {} })[0])))
      .toEqual(['count-by-layer'])
    expect(catalogTabClusters(fams, { onRequestRun: () => {} })).toEqual({})
  })

  it('carries the write gating onto a placed tool too', () => {
    const fams = [{
      family_id: 'custom', label: 'Custom authored tools',
      capabilities: [{
        name: 'delete-marked-panel', placement: { tab: 'draw' }, capabilities: ['drawing.write'],
      }],
    }]
    const byTab = catalogTabClusters(fams, { onRequestRun: () => {}, writeLocked: true })
    const tool = toolsOf(byTab.draw[0])['delete-marked-panel']
    expect([tool.write, tool.disabled, tool.reason]).toEqual([true, true, REASONS.writeLocked])
  })
})

describe('authorCluster', () => {
  it('one real command, disabled with the plan reason when authoring is not entitled', () => {
    const onOpen = vi.fn()
    const on = authorCluster({ onOpen, entitled: true })
    on.tools[0].onClick()
    expect(onOpen).toHaveBeenCalledTimes(1)
    const off = authorCluster({ onOpen, entitled: false })
    expect(off.tools[0].disabled).toBe(true)
    expect(off.tools[0].reason).toBe(REASONS.buildUnentitled)
    // Entitled but the authoring stage is off: a different fix, a different sentence.
    const dark = authorCluster({ onOpen, entitled: true, available: false })
    expect(dark.tools[0].disabled).toBe(true)
    expect(dark.tools[0].reason).toBe(REASONS.buildUnavailable)
    // The plan's answer outranks availability when both are false.
    expect(authorCluster({ onOpen, entitled: false, available: false }).tools[0].reason).toBe(REASONS.buildUnentitled)
  })

  it('carries no second tool until something has been published', () => {
    expect(authorCluster({ onOpen: () => {} }).tools.map((t) => t.id)).toEqual(['author-tool'])
    expect(authorCluster({ onOpen: () => {}, authored: null }).tools).toHaveLength(1)
  })

  it('shows a just-published tool with the record icon and runs it through onUseAuthored', () => {
    const onUseAuthored = vi.fn()
    const authored = { name: 'panel-audit', icon: 'layers', catalog_digest: 'sha256:abc' }
    const cluster = authorCluster({ onOpen: () => {}, authored, onUseAuthored })
    const tool = cluster.tools[1]
    expect([tool.id, tool.label, tool.icon, tool.size, tool.disabled, tool.reason])
      .toEqual(['authored:panel-audit', 'panel-audit', 'layers', 'large', false, ''])
    tool.onClick()
    expect(onUseAuthored).toHaveBeenCalledWith(authored)
  })

  it('falls back to the shared toolbox glyph when the published record names no icon', () => {
    const cluster = authorCluster({
      onOpen: () => {}, authored: { name: 'panel-audit', catalog_digest: 'sha256:abc' },
    })
    expect(cluster.tools[1].icon).toBe('toolbox')
  })

  it('says honestly that a digest-less publish is not runnable yet', () => {
    // Exact string, pinned: this is the sentence a user reads, and it is the
    // ribbon's half of publishedCatalogTool.js's fail-closed rule.
    expect(REASONS.publishing).toBe('publishing: not in the runnable catalog yet')
    for (const authored of [
      { name: 'panel-audit' },
      { name: 'panel-audit', catalog_digest: '' },
      { name: 'panel-audit', catalog_digest: 7 },
    ]) {
      const tool = authorCluster({ onOpen: () => {}, authored }).tools[1]
      expect(tool.disabled).toBe(true)
      expect(tool.reason).toBe(REASONS.publishing)
    }
  })

  it('a settled authored tool still yields to a run in flight or a version preview', () => {
    const authored = { name: 'panel-audit', catalog_digest: 'sha256:abc' }
    expect(authorCluster({ onOpen: () => {}, authored, running: true }).tools[1].reason)
      .toBe(REASONS.running)
    expect(authorCluster({ onOpen: () => {}, authored, previewing: true }).tools[1].reason)
      .toBe(REASONS.previewing)
  })

  it('carries the write gating onto an authored write tool, mirroring familyCluster (3c)', () => {
    const authored = { name: 'delete-marked-panel', catalog_digest: 'sha256:abc', capabilities: ['drawing.write'] }
    const locked = authorCluster({ onOpen: () => {}, authored, writeLocked: true })
    expect(locked.tools[1].disabled).toBe(true)
    expect(locked.tools[1].reason).toBe(REASONS.writeLocked)
    const noted = authorCluster({ onOpen: () => {}, authored, writeLocked: true, writeLockNote: 'held by ops' })
    expect(noted.tools[1].reason).toBe('held by ops')
    const unentitled = authorCluster({ onOpen: () => {}, authored, writeEntitled: false })
    expect(unentitled.tools[1].disabled).toBe(true)
    expect(unentitled.tools[1].reason).toBe(REASONS.writeUnentitled)
  })

  it('leaves an authored read tool live under a write lock and without write entitlement', () => {
    const readTool = { name: 'panel-audit', catalog_digest: 'sha256:abc', capabilities: ['drawing.read'] }
    const cluster = authorCluster({ onOpen: () => {}, authored: readTool, writeLocked: true, writeEntitled: false })
    expect(cluster.tools[1].disabled).toBe(false)
    expect(cluster.tools[1].reason).toBe('')
  })
})

// W4g-7b-05c: the flag-off reference panels' census. Dimensions is gone
// (real since 04c); the four deferred controls carry their own reasons, not
// the generic REASONS.notInEngine every other placeholder here still does.
describe('referencePanels (the flag-off placeholders)', () => {
  it('Annotation drops the real Dimensions and Leader placeholders; Text stays generic', () => {
    const [annotation] = referencePanels()
    expect(toolsOf(annotation)).not.toHaveProperty('annotation:dimensions')
    expect(toolsOf(annotation)['annotation:text'].reason).toBe(REASONS.notInEngine)
    expect(toolsOf(annotation)).not.toHaveProperty('annotation:leader')
  })

  it('Block uses the engine-off reason for both real commands', () => {
    const [, block] = referencePanels()
    const create = toolsOf(block)['draw:createBlock']
    expect(create.disabled).toBe(true)
    expect(create.reason).toBe(REASONS.notInEngine)
    expect(toolsOf(block)['block:insert'].reason).toBe(REASONS.notInEngine)
  })

  it('Groups gives Group and Ungroup their own reason', () => {
    const [, , , groups] = referencePanels()
    const group = toolsOf(groups)['groups:group']
    const ungroup = toolsOf(groups)['groups:ungroup']
    expect([group.disabled, group.reason]).toEqual([true, REASONS.notInEngine])
    expect([ungroup.disabled, ungroup.reason]).toEqual([true, REASONS.notInEngine])
  })
})

describe('Insert and Annotate panel routing', () => {
  const appSource = readFileSync(`${process.cwd()}/src/App.jsx`, 'utf8').replaceAll('\r\n', '\n')
  const expressionBetween = (start, end) => {
    const offset = appSource.indexOf(start)
    expect(offset).toBeGreaterThanOrEqual(0)
    const from = offset + start.length
    const to = appSource.indexOf(end, from)
    expect(to).toBeGreaterThan(from)
    return appSource.slice(from, to)
  }
  const completePanel = (panel) => ({
    ...panel,
    tools: panel.tools.map((tool) => ({ ...tool, onClick: expect.any(Function) })),
  })

  it.each([
    ['insert', false, 'block', ['draw:createBlock', 'block:insert']],
    ['insert', true, 'block', ['draw:createBlock', 'block:insert']],
    ['annotate', false, 'annotation', ['annotation:text']],
    ['annotate', true, 'annotation', ['annotation:text']],
    ['unknown', false, null, []],
    ['unknown', true, null, []],
  ])('W21A1-reference-%s-%s', (tab, cadEdit, id, toolIds) => {
    const panels = referencePanelsForTab(tab, cadEdit)
    if (cadEdit || id === null) {
      expect(panels).toEqual([])
      return
    }
    const expected = referencePanels().find((panel) => panel.id === id)
    expect(panels).toEqual([completePanel(expected)])
    expect(referencePanelsForTab(tab)).toEqual([completePanel(expected)])
    expect(panels[0].tools.map((tool) => tool.id)).toEqual(toolIds)
    expect(panels[0].note).toBe('not in the browser engine yet')
    for (const tool of panels[0].tools) {
      expect(tool.disabled).toBe(true)
      expect(tool.reason).toBe('not in the browser engine yet')
    }
  })

  it.each([
    ['insert', ['file', 'block']],
    ['annotate', ['annotation']],
    ['draw', ['draw', 'modify', 'annotation', 'block', 'clipboard', 'properties', 'groups']],
    ['solar', ['solar-panels']],
    ['view', ['script']],
    ['manage', []],
    ['model', []],
    ['unknown', []],
  ])('W21A1-engine-panels-%s', (tab, expected) => {
    const expression = expressionBetween('panels={', '}')
    const selectPanels = new Function('activeRibbonTab', `return (${expression})`)
    expect(selectPanels(tab)).toEqual(expected)
  })

  it('W21A1-app-tab-composition', () => {
    const importLine = appSource.split('\n').find((line) => line.startsWith('import {') && line.endsWith("from './lib/ribbonClusters.js'"))
    expect(importLine).toContain('referencePanelsForTab')
    expect(appSource).toContain('{ENV_CAD_EDIT && drafting && (\n                <EngineRibbonClusters')
    for (const [tab, id] of [['insert', 'block'], ['annotate', 'annotation']]) {
      const expression = expressionBetween(`      ${tab}: `, ',\n')
      const compose = new Function('referencePanelsForTab', 'ENV_CAD_EDIT', 'tabFamilies', `return (${expression})`)
      const sentinel = { id: 'catalog-sentinel', kind: 'group', tools: [] }
      const families = { [tab]: [sentinel] }
      const placeholder = referencePanels().find((panel) => panel.id === id)
      expect(compose(referencePanelsForTab, false, families)).toEqual([completePanel(placeholder), sentinel])
      expect(compose(referencePanelsForTab, true, families)).toEqual([sentinel])
      expect(compose(referencePanelsForTab, false, families)[1]).toBe(sentinel)
      expect(compose(referencePanelsForTab, true, families)[0]).toBe(sentinel)
    }
  })
})

describe('solar refusal copy', () => {
  // Hook builtins that emit codes through error.code.lower(), which no literal
  // scan can see. Measured per builtin; a new dynamic hook must land here.
  const DYNAMIC_HOOK_CODES = Object.freeze({
    'builtins/solar_electrical_schedules.py': Object.freeze([
      'schedules_kernel_refused', 'schedules_mapping_failed',
      'schedules_zone_sizing_unsupported', 'sizing_confirmation_required', 'solar_output_not_current', 'unresolved_units',
    ]),
    'builtins/solar_guardrails_read.py': Object.freeze([
      'guardrails_mixed_inverters', 'guardrails_project_coordinates_required', 'guardrails_sizing_ambiguous',
      'guardrails_sizing_required',
    ]),
  })
  function facetCodes(declarations) {
    const codes = new Set()
    for (const declaration of declarations) {
      if (declaration.readiness?.kind !== 'facets') continue
      for (const facet of declaration.readiness.facets) codes.add(`${facet}_required`)
    }
    return [...codes].sort()
  }
  function hookCodes(declarations, readSource, registry = declarations, trail = []) {
    const codes = new Set()
    const missingDynamic = []
    const empty = []
    const badPath = []
    for (const declaration of declarations) {
      if (declaration.readiness?.kind !== 'hook') continue
      const builtin = declaration.builtin
      if (typeof builtin !== 'string' || !/^builtins\/[a-z0-9_]{1,64}\.py$/.test(builtin)) {
        badPath.push(builtin)
        continue
      }
      if (trail.includes(builtin)) {
        badPath.push(builtin)
        continue
      }
      const source = readSource(builtin)
      const found = new Set()
      for (const match of source.matchAll(/"input_reason":\s*"([a-z][a-z0-9_]{0,63})"/g)) found.add(match[1])
      // A registered hook may reuse another registered builtin's readiness.
      // Follow that literal dependency instead of inventing codes for the wrapper.
      for (const match of source.matchAll(/return\s+solar_local_graph\._load_builtin\([\x22\x27]([a-z0-9-]+)[\x22\x27]\)\.input_readiness\(graph\)/g)) {
        const target = registry.find((row) => row.name === match[1] && row.readiness?.kind === 'hook')
        if (!target) {
          missingDynamic.push(builtin)
          continue
        }
        const inherited = hookCodes([target], readSource, registry, [...trail, builtin])
        for (const code of inherited.codes) found.add(code)
        missingDynamic.push(...inherited.missingDynamic)
        empty.push(...inherited.empty)
        badPath.push(...inherited.badPath)
      }
      if (source.includes('.code.lower()')) {
        if (Object.hasOwn(DYNAMIC_HOOK_CODES, builtin)) {
          for (const code of DYNAMIC_HOOK_CODES[builtin]) found.add(code)
        } else {
          missingDynamic.push(builtin)
        }
      }
      if (found.size === 0) empty.push(builtin)
      for (const code of found) codes.add(code)
    }
    return { codes: [...codes].sort(), missingDynamic, empty, badPath }
  }
  function uncovered(codes) {
    return codes.filter((code) => !Object.hasOwn(SOLAR_REFUSAL_REASONS, code))
  }
  // Every literal code a source raises through GraphValidationError, including a raise whose
  // code sits on a later line (\s matches newlines) or is single-quoted.
  function raisedCodes(source) {
    return [...source.matchAll(/GraphValidationError\(\s*[\x22\x27]([A-Z][A-Z0-9_]{0,63})[\x22\x27]/g)].map((match) => match[1])
  }
  const readSource = (builtin) => readFileSync(new URL(`../../../server/${builtin}`, import.meta.url), 'utf8')
  const NEW_COPY = [
    ['licensed_graph_commit_required', 'This drawing keeps its solar design in AutoCAD, so this tool runs there'],
    ['module_power_required', 'Run Size strings again to record the module power'],
    ['roof_installation_required', 'Panel groups are made on rooftop designs only'],
    ['routing_topology_required', 'Give every string its panels, an inverter and a valid wire size first'],
    ['inverter_assignment_mismatch', 'Assign every string to an input on its inverter first'],
    ['degenerate_route', 'Move each inverter off the panels at either end of its string'],
    ['invalid_route_point', 'A panel or inverter sits outside the range homeruns can route'],
    ['proposal_job_required', 'Run Solve proposal first, then commit its result'],
    ['frames_required', 'Create panel groups first'],
    ['panels_required', 'Add panels to the design first'],
    ['electrical_zones_required', 'Create electrical zones first'],
    ['panels_already_present', 'This design already has its panels'],
    ['panel_layer_filter_required', 'Set Panel layer contains in Solar settings first'],
    ['rooftop_required', 'This solar tool works on rooftop designs only'],
    ['drawing_units_unsupported', 'This solar tool needs drawing units of in, ft, mm, cm or m'],
    ['guardrails_sizing_required', 'Size strings before reading guardrails'],
    ['guardrails_sizing_ambiguous', 'String sizing differs across the design, so guardrails cannot pick one module'],
    ['guardrails_project_coordinates_required', 'Set the project latitude and longitude in Solar settings first'],
    ['guardrails_mixed_inverters', 'Guardrails need every inverter configured the same, and this design\'s inverters differ'],
    ['guardrails_input_unsupported', 'Guardrails cannot read this design yet'],
    ['electrical_zones_unsupported', 'Assign strings works on designs without electrical zones'],
    ['unassigned_strings_required', 'Every string already has an inverter or collector'],
    ['string_collectors_required', 'Add an inverter or collector for the strings to feed first'],
    ['schedules_input_unsupported', 'Electrical schedules cannot read this design yet'],
    ['schedules_kernel_refused', 'Electrical schedules cannot build tables from this design'],
    ['schedules_mapping_failed', 'Electrical schedules cannot match this design to its circuits'],
    ['schedules_optimizers_unsupported', 'Electrical schedules do not cover optimizer designs yet'],
    ['schedules_zone_sizing_unsupported', 'Electrical schedules need one global string sizing, not zone sizing'],
    ['ground_installation_required', 'This solar tool works on Ground designs only'],
    ['ground_conversion_in_use', 'Remove the strings, equipment, panels and other panel groups from this Ground design first'],
    ['ground_physical_state_required', 'Lay out the Ground trackers first, then convert them'],
    ['ground_tracker_rows_required', 'Add tracker rows to the Ground layout first'],
    ['ground_units_mismatch', 'The Ground layout and the solar design use different drawing units'],
    ['ground_layout_invalid', 'The Ground layout cannot be converted into panel groups'],
    ['ground_layout_too_large', 'The Ground layout holds more panel slots, in total or on one tracker, than a design can carry'],
  ]
  const availabilityFor = (code) => ({
    entitled: true, implemented: true, engine_ready: true, input_ready: false, refusal_reasons: [code],
  })
  const ready = { entitled: true, implemented: true, input_ready: true, engine_ready: true, refusal_reasons: [] }
  const solarRow = (name, overrides = {}) => ({
    name, capabilities: ['drawing.write'],
    params: { properties: { expected_rev: { type: 'integer' }, changes: { type: 'object' } } },
    solar: { schema: 'leaf.solar-tool-view.v1', name, family: 'stringing', wave: 1, order: 10,
      entitlement: 'run_write', interaction: { mode: 'form' } },
    availability: ready,
    ...overrides,
  })
  const familyOf = (rows) => ({ family_id: 'stringing', label: 'Stringing', capabilities: rows })
  const project = (rows, { gate = {}, openName = null, onRun = vi.fn(), onOpenForm = vi.fn() } = {}) => {
    const families = [familyOf(rows)]
    return profileRibbonTabs('solar', { families, onRun, catalogOptions: gate,
      solarRail: { families, openName, onOpenForm } })[1].clusters[1].tools
  }
  const declarations = () => {
    const directory = new URL('../../../server/solar_tools/', import.meta.url)
    const files = readdirSync(directory).filter((name) => name.endsWith('.json'))
    expect(files.length).toBeLessThanOrEqual(256)
    expect(files.length).toBeGreaterThanOrEqual(30)
    return files.map((name) => JSON.parse(readFileSync(new URL(name, directory), 'utf8')))
  }

  it.each(NEW_COPY)('RC1 %s renders its sentence', (code, sentence) => {
    expect(SOLAR_REFUSAL_REASONS[code]).toBe(sentence)
    expect(solarRailReason(availabilityFor(code))).toBe(sentence)
  })

  it('RC2 unknown codes keep the fallback', () => {
    expect(solarRailReason(availabilityFor('solar_future_code')))
      .toBe('The server refused this solar tool')
    expect(solarRailReason(availabilityFor('toString')))
      .toBe('The server refused this solar tool')
    expect(solarRailReason({ ...availabilityFor('frames_required'), refusal_reasons: ['frames_required', 'solar_future_code'] }))
      .toBe('Create panel groups first; The server refused this solar tool')
  })

  it('RC3 the rail seat renders the new copy', () => {
    const row = solarRow('solar-panel-groups', { availability: availabilityFor('roof_installation_required') })
    expect(project([row])[1]).toMatchObject({ disabled: true, reason: 'Panel groups are made on rooftop designs only' })
    const combined = solarRow('solar-elevation-zones', {
      availability: { ...availabilityFor('rooftop_required'), refusal_reasons: ['valid_settings_required', 'rooftop_required'] },
    })
    expect(project([combined])[1].reason)
      .toBe('Complete valid Solar settings first; This solar tool works on rooftop designs only')
  })

  it('RC4 every current catalog code has a sentence', () => {
    const SERVER_CODES = [
      'entitlement_required', 'entitlement_policy_unavailable', 'broker_adapter_unavailable',
      'drawing_context_required', 'invalid_drawing_context', 'persisted_graph_unavailable',
      'graph_seed_required', 'not_current_head', 'unresolved_units', 'strings_required',
      'valid_settings_required', 'sizing_confirmation_required', 'sized_panel_groups_required',
      'valid_strings_required', 'equipment_assignment_required', 'complete_routing_required',
      'licensed_graph_commit_required', 'module_power_required', 'roof_installation_required',
      'routing_topology_required', 'inverter_assignment_mismatch', 'degenerate_route',
      'invalid_route_point', 'proposal_job_required', 'frames_required', 'panels_required',
      'electrical_zones_required', 'panels_already_present', 'panel_layer_filter_required',
      'rooftop_required', 'drawing_units_unsupported', 'guardrails_sizing_required',
      'guardrails_sizing_ambiguous', 'guardrails_project_coordinates_required',
      'guardrails_mixed_inverters', 'guardrails_input_unsupported', 'solar_output_not_current',
      'ground_installation_required', 'ground_conversion_in_use', 'ground_physical_state_required',
      'project_name_required', 'project_zip_required', 'invalid_project_zip', 'invalid_project_coordinates',
      'project_units_required',
      'project_execution_disabled', 'project_adapter_unavailable', 'project_request_required',
    ]
    for (const code of SERVER_CODES) {
      expect(Object.hasOwn(SOLAR_REFUSAL_REASONS, code)).toBe(true)
      expect(solarRailReason(availabilityFor(code)).startsWith('The server refused this solar tool')).toBe(false)
    }
  })

  it('RC5 facet declarations keep their copy', () => {
    const codes = facetCodes(declarations())
    expect(uncovered(codes)).toEqual([])
    expect(codes).toEqual(expect.arrayContaining([
      'electrical_zones_required', 'frames_required', 'panels_required', 'strings_required',
    ]))
  })

  it('RC6 hook declarations keep their copy', () => {
    const hooks = declarations().filter((d) => d.readiness?.kind === 'hook')
    expect(hooks.map((d) => d.builtin)).toEqual(expect.arrayContaining([
      'builtins/solar_assign_strings.py', 'builtins/solar_electrical_schedules.py',
      'builtins/solar_elevation_zones.py', 'builtins/solar_guardrails_read.py',
      'builtins/solar_panels_from_drawing.py',
      'builtins/solar_pvcase_convert.py', 'builtins/solar_pvcase_solve.py', 'builtins/solar_pvcase_export.py',
    ]))
    const result = hookCodes(hooks, readSource)
    expect(result.badPath).toEqual([])
    expect(result.missingDynamic).toEqual([])
    expect(result.empty).toEqual([])
    expect(uncovered(result.codes)).toEqual([])
    expect(result.codes).toEqual(expect.arrayContaining([
      'drawing_units_unsupported', 'electrical_zones_unsupported', 'guardrails_input_unsupported',
      'panel_layer_filter_required', 'panels_already_present', 'rooftop_required',
      'schedules_input_unsupported', 'string_collectors_required', 'unassigned_strings_required',
      'ground_installation_required', 'ground_conversion_in_use',
      'pvcase_empty_target_required', 'pvcase_conversion_required', 'pvcase_solve_required', 'pvcase_target_in_use',
    ]))
    expect(result.codes).toEqual(expect.arrayContaining(Object.values(DYNAMIC_HOOK_CODES).flat()))
  })

  it('RC7 every sentence follows the map voice', () => {
    const MAP_KEYS = [
      'branch_graph_not_empty', 'broker_adapter_unavailable', 'capability_availability_unavailable', 'capability_not_ready',
      'complete_routing_required', 'degenerate_route', 'drawing_context_required',
      'drawing_units_unsupported', 'electrical_zones_required', 'electrical_zones_unsupported',
      'entitlement_policy_unavailable', 'entitlement_required', 'equipment_assignment_required',
      'frame_membership_mismatch', 'frame_sequence_mismatch', 'frames_required',
      'graph_already_embedded', 'graph_seed_required', 'ground_conversion_in_use',
      'ground_installation_required', 'ground_layout_invalid', 'ground_layout_too_large',
      'ground_physical_state_required', 'ground_tracker_rows_required', 'ground_units_mismatch',
      'guardrails_input_unsupported', 'guardrails_mixed_inverters', 'guardrails_project_coordinates_required',
      'guardrails_sizing_ambiguous', 'guardrails_sizing_required', 'invalid_drawing_context',
      'invalid_project_coordinates', 'invalid_project_zip', 'invalid_pvcase_convert_request',
      'invalid_pvcase_export_request', 'invalid_pvcase_solve_request', 'invalid_route_point',
      'invalid_seed_request', 'inverter_assignment_mismatch', 'licensed_graph_commit_required',
      'matrix_cell_mismatch', 'matrix_input_mismatch', 'module_power_required',
      'not_current_head', 'panel_layer_filter_required', 'panels_already_present',
      'panels_required', 'persisted_graph_unavailable', 'project_adapter_unavailable',
      'project_execution_disabled', 'project_name_required', 'project_request_required',
      'project_units_required', 'project_zip_required', 'proposal_job_required',
      'pvcase_conversion_required', 'pvcase_empty_target_required', 'pvcase_solve_required',
      'pvcase_source_required', 'pvcase_source_unavailable', 'pvcase_target_in_use',
      'pvg_byte_limit', 'pvg_depth_limit', 'pvg_envelope_fields',
      'pvg_envelope_schema', 'pvg_geometry_range', 'pvg_input_bytes_exceeded',
      'pvg_invalid_intake', 'pvg_invalid_json', 'pvg_invalid_result',
      'pvg_invalid_source', 'pvg_invalid_target', 'pvg_list_limit',
      'pvg_matrix_limit', 'pvg_no_panel_groups', 'pvg_no_usable_panels',
      'pvg_node_limit', 'pvg_target_context', 'pvg_target_not_empty',
      'roof_installation_required', 'rooftop_required', 'routing_topology_required',
      'schedules_input_unsupported', 'schedules_kernel_refused', 'schedules_mapping_failed',
      'schedules_optimizers_unsupported', 'schedules_zone_sizing_unsupported', 'seed_project_scope_unsupported',
      'sized_panel_groups_required', 'sizing_confirmation_required', 'solar_output_not_current',
      'string_collectors_required', 'strings_required', 'unassigned_strings_required',
      'unlisted', 'unresolved_units', 'valid_settings_required',
      'valid_strings_required',
    ]
    expect(Object.isFrozen(SOLAR_REFUSAL_REASONS)).toBe(true)
    expect(Object.keys(SOLAR_REFUSAL_REASONS).sort()).toEqual(MAP_KEYS)
    for (const sentence of Object.values(SOLAR_REFUSAL_REASONS)) {
      expect(typeof sentence).toBe('string')
      expect(sentence.length).toBeGreaterThanOrEqual(12)
      expect(sentence).not.toMatch(/[;\u2013\u2014]/)
      expect(sentence.endsWith('.')).toBe(false)
    }
  })

  it('RC8 the existing entries stay unchanged', () => {
    const BASE_COPY = {
      entitlement_required: 'Your plan does not include this solar tool',
      entitlement_policy_unavailable: 'The plan policy could not be read, so this tool stays off',
      broker_adapter_unavailable: 'No engine runs this solar tool yet',
      drawing_context_required: 'Open a drawing to use this solar tool',
      invalid_drawing_context: 'The open drawing context is not valid for solar tools',
      persisted_graph_unavailable: 'This drawing has no saved solar design yet',
      graph_seed_required: 'Start the solar design with Solar settings first',
      not_current_head: 'Open the latest drawing version to start a solar design',
      seed_project_scope_unsupported: 'A project drawing cannot start a solar design yet',
      invalid_seed_request: 'The solar design start request is not valid',
      graph_already_embedded: 'This drawing already carries a solar design',
      unresolved_units: 'Set the drawing units in Solar settings first',
      strings_required: 'Create strings before correcting one',
      valid_settings_required: 'Complete valid Solar settings first',
      sizing_confirmation_required: 'Confirm the string sizing first',
      sized_panel_groups_required: 'Create sized panel groups first',
      valid_strings_required: 'Solve valid strings first',
      equipment_assignment_required: 'Assign inverter equipment first',
      complete_routing_required: 'Route every homerun first',
      capability_availability_unavailable: 'Tool readiness has not loaded for this drawing',
      capability_not_ready: 'This solar tool is not ready for this drawing',
      unlisted: 'The server refused this solar tool',
    }
    for (const [code, sentence] of Object.entries(BASE_COPY)) {
      expect(SOLAR_REFUSAL_REASONS[code]).toBe(sentence)
    }
  })

  it('P293 a project refusal names the missing field', () => {
    const FIELD_COPY = {
      project_name_required: 'Name the project in Solar settings first',
      project_zip_required: 'Enter the project ZIP code in Solar settings first',
      invalid_project_zip: 'Enter a valid project ZIP code in Solar settings first',
      invalid_project_coordinates: 'Enter a valid project latitude and longitude in Solar settings first',
      project_units_required: 'Set the project drawing units in Solar settings first',
    }
    for (const [code, sentence] of Object.entries(FIELD_COPY)) {
      expect(SOLAR_REFUSAL_REASONS[code]).toBe(sentence)
      expect(solarRailReason(availabilityFor(code))).toBe(sentence)
      expect(sentence).not.toBe(SOLAR_REFUSAL_REASONS.valid_settings_required)
    }
    expect(solarRailReason({ ...availabilityFor('project_zip_required'),
      refusal_reasons: ['project_zip_required', 'entitlement_required'] }))
      .toBe('Enter the project ZIP code in Solar settings first; Your plan does not include this solar tool')
  })

  it('RC9 a stale solar output asks for the earlier steps again', () => {
    const sentence = 'Rerun the earlier Solar steps so the whole design is current first'
    expect(SOLAR_REFUSAL_REASONS.solar_output_not_current).toBe(sentence)
    expect(solarRailReason({
      entitled: true, implemented: true, engine_ready: true, input_ready: false,
      refusal_reasons: ['solar_output_not_current'],
    })).toBe(sentence)
  })

  it('RC10 the dynamic hook table names real dynamic hooks', () => {
    expect(Object.isFrozen(DYNAMIC_HOOK_CODES)).toBe(true)
    expect(Object.keys(DYNAMIC_HOOK_CODES).sort()).toEqual([
      'builtins/solar_electrical_schedules.py', 'builtins/solar_guardrails_read.py',
    ])
    const hookBuiltins = declarations().filter((d) => d.readiness?.kind === 'hook').map((d) => d.builtin)
    for (const [builtin, codes] of Object.entries(DYNAMIC_HOOK_CODES)) {
      expect(hookBuiltins).toContain(builtin)
      expect(readSource(builtin).includes('.lower()')).toBe(true)
      expect(uncovered(codes)).toEqual([])
    }
  })

  it('RC11 the coverage helpers pass mapped codes and fail unmapped ones', () => {
    const inFlight = facetCodes([
      { readiness: { kind: 'facets', facets: ['strings'] } },
      { readiness: { kind: 'facets', facets: [] } },
    ])
    expect(inFlight).toEqual(['strings_required'])
    expect(uncovered(inFlight)).toEqual([])
    expect(uncovered(facetCodes([{ readiness: { kind: 'facets', facets: ['panels'] } }]))).toEqual([])
    expect(uncovered(facetCodes([{ readiness: { kind: 'facets', facets: ['inverters'] } }])))
      .toEqual(['inverters_required'])

    const probe = { readiness: { kind: 'hook' }, builtin: 'builtins/solar_probe.py' }
    const withSource = (source) => hookCodes([probe], () => source)
    const mapped = withSource('return {"input_reason": "rooftop_required"}')
    expect(mapped.codes).toEqual(['rooftop_required'])
    expect(uncovered(mapped.codes)).toEqual([])
    const unmapped = withSource('"input_reason": "solar_future_code"')
    expect(unmapped.codes).toEqual(['solar_future_code'])
    expect(uncovered(unmapped.codes)).toEqual(['solar_future_code'])
    expect(withSource('error.code.lower()').missingDynamic).toEqual(['builtins/solar_probe.py'])
    const literalHook = withSource('installation.lower(); return {"input_reason": "capability_not_ready"}')
    expect(literalHook.missingDynamic).toEqual([])
    expect(literalHook.codes).toEqual(['capability_not_ready'])
    expect(hookCodes([{ readiness: { kind: 'hook' }, builtin: 'server/x.py' }], () => '').badPath)
      .toEqual(['server/x.py'])
    const silent = withSource('return {"input_ready": True}')
    expect(silent.empty).toEqual(['builtins/solar_probe.py'])
    expect(silent.codes).toEqual([])
  })

  it('RC11B delegated readiness retains source coverage through registered chains', () => {
    const rows = ['first', 'second', 'third'].map((name) => ({
      name: `solar-${name}`, builtin: `builtins/solar_${name}.py`, readiness: { kind: 'hook' },
    }))
    const sources = {
      [rows[0].builtin]: 'return solar_local_graph._load_builtin("solar-second").input_readiness(graph)',
      [rows[1].builtin]: "return solar_local_graph._load_builtin('solar-third').input_readiness(graph)",
      [rows[2].builtin]: 'return {"input_reason": "rooftop_required"}',
    }
    const read = (path) => sources[path]
    expect(hookCodes(rows, read)).toEqual({
      codes: ['rooftop_required'], missingDynamic: [], empty: [], badPath: [],
    })
    sources[rows[2].builtin] = 'return {"input_reason": "future_unmapped_reason"}'
    expect(uncovered(hookCodes(rows, read).codes)).toEqual(['future_unmapped_reason'])
    sources[rows[2].builtin] = 'return {"input_ready": True}'
    expect(hookCodes(rows, read).empty).toContain(rows[2].builtin)
  })

  it('RC11C missing, non-hook and cyclic readiness delegates still refuse coverage', () => {
    const rows = ['first', 'second'].map((name) => ({
      name: `solar-${name}`, builtin: `builtins/solar_${name}.py`, readiness: { kind: 'hook' },
    }))
    const sources = {
      [rows[0].builtin]: 'return solar_local_graph._load_builtin("solar-second").input_readiness(graph)',
      [rows[1].builtin]: 'return solar_local_graph._load_builtin("solar-first").input_readiness(graph)',
    }
    const cyclic = hookCodes(rows, (path) => sources[path])
    expect(cyclic.badPath).toContain(rows[0].builtin)
    expect(cyclic.codes).toEqual([])
    const missing = hookCodes([rows[0]], (path) => sources[path])
    expect(missing.missingDynamic).toEqual([rows[0].builtin])
    expect(missing.empty).toEqual([rows[0].builtin])
    const nonHook = hookCodes([rows[0], { ...rows[1], readiness: { kind: 'facets', facets: [] } }],
      (path) => sources[path])
    expect(nonHook.missingDynamic).toEqual([rows[0].builtin])
  })

  it('RC12 the dynamic hook table is pinned to the server source', () => {
    // Raised only while validating a caller request, which readiness never
    // sends because it calls run(graph, {}), so no hook can publish them.
    const REQUEST_ONLY_CODES = Object.freeze([
      'INVALID_SCHEDULES_REQUEST', 'INVALID_GUARDRAILS_REQUEST', 'GUARDRAILS_WINDOW_OUT_OF_RANGE',
    ])
    const serverModule = (name) => {
      try {
        return readFileSync(new URL(`../../../server/${name}.py`, import.meta.url), 'utf8')
      } catch (error) {
        if (error?.code === 'ENOENT') return null
        throw error
      }
    }
    for (const [builtin, codes] of Object.entries(DYNAMIC_HOOK_CODES)) {
      const source = readSource(builtin)
      const modules = new Set()
      for (const match of source.matchAll(/^from\s+([A-Za-z_][A-Za-z0-9_]*)\s+import\b/gm)) modules.add(match[1])
      for (const match of source.matchAll(/^import\s+([A-Za-z_][A-Za-z0-9_]*)\b/gm)) modules.add(match[1])
      const sources = [source]
      for (const name of modules) {
        const text = serverModule(name)
        if (text !== null) sources.push(text)
      }
      // Forward: every table code is a literal the builtin or a module it imports can raise.
      const notRaised = codes.filter((code) => !sources.some((text) => text.includes(`"${code.toUpperCase()}"`)))
      expect(notRaised).toEqual([])
      // Reverse: every code the builtin itself raises is in its table entry, a static reason or request-only.
      const statics = [...source.matchAll(/"input_reason":\s*"([a-z][a-z0-9_]{0,63})"/g)].map((match) => match[1])
      const raised = raisedCodes(source)
      expect(raised.length).toBeGreaterThan(0)
      const unlisted = [...new Set(raised)].filter((code) => !codes.includes(code.toLowerCase())
        && !statics.includes(code.toLowerCase()) && !REQUEST_ONLY_CODES.includes(code))
      expect(unlisted).toEqual([])
      // The basis of the request-only allowlist: readiness runs the tool with an empty request.
      const start = source.indexOf('def input_readiness(')
      expect(start).toBeGreaterThanOrEqual(0)
      const next = source.indexOf('\ndef ', start + 1)
      expect(source.slice(start, next === -1 ? source.length : next)).toContain('run(graph, {})')
    }
  })

  it('RC13 raisedCodes sees a raise however it is split across lines', () => {
    expect(raisedCodes('raise GraphValidationError("SCHEDULES_KERNEL_REFUSED")')).toEqual(['SCHEDULES_KERNEL_REFUSED'])
    expect(raisedCodes('raise GraphValidationError(\n    "SCHEDULES_MAPPING_FAILED")')).toEqual(['SCHEDULES_MAPPING_FAILED'])
    expect(raisedCodes('raise GraphValidationError(\n    "UNRESOLVED_UNITS",\n)\n')).toEqual(['UNRESOLVED_UNITS'])
    expect(raisedCodes('raise GraphValidationError(\'GUARDRAILS_SIZING_REQUIRED\')')).toEqual(['GUARDRAILS_SIZING_REQUIRED'])
    expect(raisedCodes('raise GraphValidationError(code)')).toEqual([])
    expect(raisedCodes('raise GraphValidationError("lowercase")')).toEqual([])
  })
})

describe('conversion surface (sf-w3-conversion-graph-surface)', () => {
  // The catalog row the server serves for the conversion tool: the record plus
  // the leaf.solar-tool-view.v1 projection (server/solar_tools/__init__.py catalog_view).
  const view = Object.fromEntries(['name', 'family', 'wave', 'order', 'maturity', 'engine', 'adapter',
    'entitlement', 'interaction', 'ledger'].map((key) => [key, conversionDeclaration[key]]))
  const conversionRow = {
    name: conversionDeclaration.name, description: conversionDeclaration.record.description,
    capabilities: conversionDeclaration.record.capabilities, params: conversionDeclaration.record.params,
    solar: { schema: 'leaf.solar-tool-view.v1', ...view },
  }
  const error = (code) => ({
    actor: 'user', error_code: 'BAD_PARAMS', message: code,
    next_action: 'Review the inputs, correct them, and submit again.', retry_class: 'after_action', retryable: false,
  })
  // Measured with python -B on 3293e8cd: POST /api/run?wait=1 answers these bodies verbatim, and api.js
  // returns a body that carries `ok` unchanged.
  const syncRefusal = (code, timing) => ({
    cost: null, degraded_mode: false, error: error(code), ok: false, overlay: null, reason_code: code,
    result: null, timing_ms: timing, tool: 'solar-trackers-to-panel-groups', version: null,
  })
  // Measured: POST /api/run (202) then GET /api/jobs/<id>; this is api.js recordToEnvelope of that failed record.
  const jobRefusal = {
    ok: false, tool: 'solar-trackers-to-panel-groups', version: null, result: null, overlay: null, timing_ms: 81,
    cost: null, error: { ...error('GROUND_TRACKER_ROWS_REQUIRED'), reason_code: 'GROUND_TRACKER_ROWS_REQUIRED' },
    degraded_mode: false,
  }
  // Measured: the 409 readiness body has no `ok`, so api.js builds this envelope around body.error.
  const readinessRefusal = {
    ok: false, tool: 'solar-trackers-to-panel-groups', version: null, result: null, overlay: null, timing_ms: 0,
    cost: null, error: error('ground_physical_state_required'), degraded_mode: false,
  }

  it('CS1 solarRunRefusal reads every conversion refusal the server emits as its map sentence', () => {
    expect(solarRunRefusal('GROUND_UNITS_MISMATCH')).toBe('The Ground layout and the solar design use different drawing units')
    expect(solarRunRefusal('GROUND_LAYOUT_INVALID')).toBe('The Ground layout cannot be converted into panel groups')
    expect(solarRunRefusal('GROUND_TRACKER_ROWS_REQUIRED')).toBe('Add tracker rows to the Ground layout first')
    for (const code of ['GROUND_INSTALLATION_REQUIRED', 'GROUND_CONVERSION_IN_USE', 'GROUND_PHYSICAL_STATE_REQUIRED',
      'GROUND_LAYOUT_TOO_LARGE']) {
      expect(solarRunRefusal(code)).toBe(SOLAR_REFUSAL_REASONS[code.toLowerCase()])
    }
    expect(solarRunRefusal('ground_physical_state_required')).toBe('Lay out the Ground trackers first, then convert them')
    expect(solarRunRefusal('UNRESOLVED_UNITS')).toBe('Set the drawing units in Solar settings first')
  })

  it('CS2 solarRunRefusal answers null for anything that is not one map key in one case', () => {
    for (const code of ['STALE_GRAPH_REVISION', 'PHYSICAL_STATE_UNAVAILABLE', 'PHYSICAL_STATE_UNBOUND',
      'INVALID_TRACKER_CONVERSION_REQUEST', 'Ground_Units_Mismatch', 'ground_units_MISMATCH', 'UNLISTED', 'unlisted',
      'CAPABILITY_NOT_READY', 'capability_availability_unavailable', 'constructor', 'CONSTRUCTOR', '__proto__',
      'GROUND_UNITS_MISMATCH ', ' GROUND_UNITS_MISMATCH', '', 'G'.repeat(65)]) {
      expect(solarRunRefusal(code)).toBeNull()
    }
    for (const value of [null, undefined, 42, {}, ['GROUND_UNITS_MISMATCH'], new String('GROUND_UNITS_MISMATCH')]) {
      expect(solarRunRefusal(value)).toBeNull()
    }
  })

  it('CS3 a failed conversion run shows the sentence and keeps every other field', () => {
    const cases = [
      [syncRefusal('GROUND_TRACKER_ROWS_REQUIRED', 142), 'Add tracker rows to the Ground layout first'],
      [syncRefusal('GROUND_UNITS_MISMATCH', 32), 'The Ground layout and the solar design use different drawing units'],
      [syncRefusal('GROUND_LAYOUT_INVALID', 24), 'The Ground layout cannot be converted into panel groups'],
      [jobRefusal, 'Add tracker rows to the Ground layout first'],
      [readinessRefusal, 'Lay out the Ground trackers first, then convert them'],
    ]
    for (const [envelope, sentence] of cases) {
      const before = structuredClone(envelope)
      const shown = solarRefusalEnvelope(envelope, conversionRow)
      expect(shown).toEqual({ ...before, error: { ...before.error, message: sentence } })
      expect(envelope).toEqual(before)
    }
  })

  it('CS4 the top-level reason_code wins over the job record code and the message', () => {
    const envelope = {
      ...syncRefusal('GROUND_LAYOUT_INVALID', 1), reason_code: 'GROUND_UNITS_MISMATCH',
      error: { ...error('GROUND_TRACKER_ROWS_REQUIRED'), reason_code: 'GROUND_LAYOUT_INVALID' },
    }
    expect(solarRefusalEnvelope(envelope, conversionRow).error.message)
      .toBe('The Ground layout and the solar design use different drawing units')
    const job = { ...jobRefusal, error: { ...jobRefusal.error, message: 'job failed' } }
    expect(solarRefusalEnvelope(job, conversionRow).error.message).toBe('Add tracker rows to the Ground layout first')
  })

  it('CS5 everything else comes back as the same envelope object', () => {
    const ok = { ok: true, error: null, tool: 'solar-trackers-to-panel-groups', result: { after_rev: 1 } }
    const stale = syncRefusal('STALE_GRAPH_REVISION', 32)
    const units = syncRefusal('GROUND_UNITS_MISMATCH', 32)
    const { solar, ...plainRow } = conversionRow
    const cases = [
      [ok, conversionRow],
      [{ ...units, ok: true }, conversionRow],
      [stale, conversionRow],
      [units, plainRow],
      [units, { ...conversionRow, solar: { ...solar, schema: 'leaf.solar-tool-view.v0' } }],
      [{ ...units, tool: 'solar-string-add' }, conversionRow],
      [units, null],
      [units, { ...conversionRow, name: 42 }],
      [{ ...units, error: 'GROUND_UNITS_MISMATCH' }, conversionRow],
      [{ ...units, error: ['GROUND_UNITS_MISMATCH'] }, conversionRow],
      [[units], conversionRow],
    ]
    for (const [envelope, tool] of cases) expect(solarRefusalEnvelope(envelope, tool)).toBe(envelope)
    for (const envelope of [null, undefined, 'GROUND_UNITS_MISMATCH']) {
      expect(solarRefusalEnvelope(envelope, conversionRow)).toBe(envelope)
    }
  })
})
