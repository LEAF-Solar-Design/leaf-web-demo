// Guard against a declaration being swallowed by a comment.
//
// App.jsx carries a ~140-line commented-out legacy block
// ("Legacy inline catalog dispatch is disabled; useCatalogController owns
// it."). Inserting a hook just inside it is easy, silent, and fatal: the JSX
// still references the binding, so the component throws ReferenceError on its
// FIRST render — and `npm run build` passes, because commented-out code is
// still valid syntax. Unit tests over pure modules miss it too, since they
// never render App.
//
// esbuild strips comments, so "does this declaration survive the transform"
// is a direct, cheap answer. Verified to fail on the exact commit where the
// declaration sat inside that block.
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { readdirSync, readFileSync } from 'node:fs'
import { describe, it } from 'node:test'

import esbuild from 'esbuild'
import React, { useId, useState } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { parse as parseJs } from '@babel/parser'
import {
  prepareCatalogRunParams, createRunIntentState, createCatalogToolSnapshot,
  stageRunIntent, confirmRunIntent, dismissRunIntent,
} from './runIntent.js'
import { slashDecision, alternativeDecision } from './controllers/catalog/catalogRouting.js'
import { createCatalogController } from './controllers/catalog/createCatalogController.js'
import { createWorkspaceController } from './controllers/workspace/createWorkspaceController.js'
import { solarSettingsScope } from './solar/solarSettingsWire.js'
import { drawingHeaderSource } from './site/drawingHeaderName.js'
import { SOLAR_SETTINGS_TOOL_NAME } from './solar/solarSettingsWire.js'
import { projectSolarAppReason } from './solar/solarProjectAppModel.js'
import { requiresReconciliation } from './errorPresentation.js'
import { humanizeError } from './errorHumanize.js'
import { ensureWriteCheckout, runFailureMessage, writeLockRefusalMessage } from './lib/writeRunLock.js'

it('every solar panel module is mounted from App or explicitly API-only or tutorial-only', () => {
  const exceptions = {
    'SolarPvcasePanel.jsx': 'tutorial-only: PVcase parity is a tutorial flow without a workspace mount',
  }
  const solarDirectory = new URL('./solar/', import.meta.url)
  const panels = readdirSync(solarDirectory).filter((name) => name.endsWith('Panel.jsx'))
  const mounted = new Set()
  const visited = new Set()
  function inspect(url) {
    if (visited.has(url.href)) return
    visited.add(url.href)
    const tree = parseJs(readFileSync(url, 'utf8'), { sourceType: 'module', plugins: ['jsx'] })
    const imports = new Map()
    const dependencies = []
    for (const node of tree.program.body) {
      if (node.type !== 'ImportDeclaration' || !node.source.value.startsWith('.')) continue
      const dependency = new URL(node.source.value, url)
      if (!/\.(?:jsx|js|mjs)$/.test(dependency.pathname)) continue
      dependencies.push(dependency)
      for (const specifier of node.specifiers) imports.set(specifier.local.name, dependency.href)
    }
    function walk(node) {
      if (!node || typeof node !== 'object') return
      if (node.type === 'JSXOpeningElement' && node.name.type === 'JSXIdentifier') {
        const module = imports.get(node.name.name)
        if (module) mounted.add(module)
      }
      for (const value of Object.values(node)) {
        if (Array.isArray(value)) value.forEach(walk)
        else if (value && typeof value.type === 'string') walk(value)
      }
    }
    walk(tree)
    dependencies.forEach(inspect)
  }
  inspect(new URL('./App.jsx', import.meta.url))
  for (const [name, reason] of Object.entries(exceptions)) {
    assert.ok(panels.includes(name), `stale panel exception: ${name}`)
    assert.match(reason, /^(?:API-only|tutorial-only): .+/)
    assert.ok(!mounted.has(new URL(name, solarDirectory).href), `remove the exception for mounted ${name}`)
  }
  for (const name of panels) {
    assert.ok(mounted.has(new URL(name, solarDirectory).href) || Object.hasOwn(exceptions, name),
      `${name} needs an App-reachable JSX mount or a documented API-only/tutorial-only exception`)
  }
})

it('Studio hides only the activity region and leaves command and header chrome outside it', () => {
  const source = readFileSync(new URL('./App.jsx', import.meta.url), 'utf8')
  const tree = parseJs(source, { sourceType: 'module', plugins: ['jsx'] })
  const elements = []
  function walk(node) {
    if (!node || typeof node !== 'object') return
    if (node.type === 'JSXElement') elements.push(node)
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(walk)
      else if (value && typeof value.type === 'string') walk(value)
    }
  }
  walk(tree)
  const attribute = (node, name) => node.openingElement.attributes.find(item => item.name?.name === name)
  const app = elements.find(node => attribute(node, 'className')?.value?.value === 'app')
  const rail = elements.find(node => attribute(node, 'className')?.value?.value === 'rail-stack')
  assert.ok(app && rail)
  for (const name of ['inert', 'hidden', 'aria-hidden']) assert.equal(attribute(app, name), undefined)
  for (const name of ['inert', 'hidden', 'aria-hidden', 'id']) assert.ok(attribute(rail, name), name)
  const activity = source.slice(rail.start, rail.end)
  assert.ok(activity.includes('project-workspace-activity'))
  assert.ok(activity.includes('setStudioActivityHost'))
  assert.ok(activity.includes('<SurfaceFrame.Conversations'))
  assert.ok(activity.includes('<SurfaceFrame.JobRail'))
  for (const landmark of ['header className="top"', 'className="bar-dock"', 'footer className="foot-bar"']) {
    assert.ok(source.includes(landmark))
    assert.ok(!activity.includes(landmark))
  }
  assert.ok(source.includes('destination={studioShell ? studioActivityHost : activityFallback}'))
  const dock = elements.find(node => attribute(node, 'className')?.value?.value === 'bar-dock')
  const firstChild = dock.children.find(node => node.type !== 'JSXText' || node.value.trim())
  assert.equal(attribute(firstChild, 'className')?.value?.value, 'command-transcript-host')
  assert.equal(attribute(firstChild, 'data-testid')?.value?.value, 'command-transcript-host')
  assert.equal(attribute(firstChild, 'ref')?.value?.expression?.name, 'setCommandTranscriptHost')
  const conversePanels = elements.filter(node => node.openingElement.name.name === 'ConversePanel')
  assert.equal(conversePanels.length, 1)
  const seat = elements.find(node => node.children.includes(conversePanels[0]))
  assert.equal(seat.openingElement.name.name, 'PersistentSeat')
  const destination = attribute(seat, 'destination').value.expression
  assert.equal(source.slice(destination.start, destination.end),
    "transcriptDestination === 'dock' ? commandTranscriptHost : paneSeats.conversationTarget")
})

it('main keeps telemetry first and installs the proof bridge once after render using the existing API clients', () => {
  const source = readFileSync(new URL('./main.jsx', import.meta.url), 'utf8')
  const body = parseJs(source, { sourceType: 'module', plugins: ['jsx'] }).program.body
  const imports = body.filter((node) => node.type === 'ImportDeclaration')
  assert.equal(imports[0].source.value, './telemetry.js')
  assert.match(source, /const link = typeof window !== 'undefined' \? takeInvestorLink\(\) : undefined\s*const siteRootPromise = bootstrapServiceAuth\(\)\s*\.then\(\(\) => bootstrapInvestorLink\(\x7b link, apiBase:[^\n]+\)\)\s*\.then\(\(\) => import\('\.\/site\/SiteRoot\.jsx'\)\)/)
  const bridgeImport = imports.find((node) => node.source.value === './proofBridge.js')
  assert.ok(bridgeImport, 'main imports the proof bridge installer')
  assert.deepEqual(bridgeImport.specifiers.map((node) => [node.imported?.name, node.local.name]), [
    ['installSurfaceConfigProofBridge', 'installSurfaceConfigProofBridge'],
  ])
  const apiImport = imports.find((node) => node.source.value === './api.js')
  assert.ok(apiImport, 'main imports the existing API clients')
  assert.deepEqual(apiImport.specifiers.map((node) => [node.imported?.name, node.local.name]), [
    ['getSession', 'getSession'], ['getSurfaceConfig', 'getSurfaceConfig'], ['submitSurfaceConfig', 'submitSurfaceConfig'],
  ])
  assert.equal(imports.some(node => node.source.value === 'react-dom/client'), false, 'Next owns the root')
  const root = body.find(node => node.type === 'ExportDefaultDeclaration').declaration
  assert.equal(root.id.name, 'StudioRoot')
  const effects = root.body.body
    .filter(node => node.type === 'ExpressionStatement' && node.expression.type === 'CallExpression' && node.expression.callee.name === 'useEffect')
    .map(node => node.expression)
  const bridgeEffects = effects.filter(effect => effect.arguments[0].body.body.some(node =>
    node.type === 'ExpressionStatement' && node.expression.type === 'CallExpression' && node.expression.callee.name === 'installSurfaceConfigProofBridge'))
  assert.equal(bridgeEffects.length, 1)
  const effect = bridgeEffects[0]
  assert.equal(effect.callee.name, 'useEffect')
  assert.equal(effect.arguments[1].type, 'ArrayExpression')
  assert.deepEqual(effect.arguments[1].elements.map(node => [node.type, node.name]), [['Identifier', 'SiteRoot']], 'install once SiteRoot is ready')
  const statements = effect.arguments[0].body.body
  assert.equal(statements.length, 2)
  const guard = statements[0]
  assert.equal(guard.type, 'IfStatement')
  assert.equal(guard.test.type, 'UnaryExpression')
  assert.equal(guard.test.operator, '!')
  assert.equal(guard.test.argument.type, 'Identifier')
  assert.equal(guard.test.argument.name, 'SiteRoot')
  assert.equal(guard.alternate, null)
  const returns = guard.consequent.type === 'BlockStatement' ? guard.consequent.body : [guard.consequent]
  assert.equal(returns.length, 1)
  assert.equal(returns[0].type, 'ReturnStatement')
  assert.equal(returns[0].argument, null)
  assert.equal(statements[1].type, 'ExpressionStatement')
  const calls = [statements[1].expression]
  assert.equal(calls[0].type, 'CallExpression')
  assert.equal(calls[0].callee.name, 'installSurfaceConfigProofBridge')
  const installerCalls = []
  function walk(node) {
    if (!node || typeof node !== 'object') return
    if (node.type === 'CallExpression' && node.callee.type === 'Identifier' && node.callee.name === 'installSurfaceConfigProofBridge') installerCalls.push(node)
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(walk)
      else if (value && typeof value.type === 'string') walk(value)
    }
  }
  body.forEach(walk)
  assert.equal(installerCalls.length, 1)
  const text = (node) => source.slice(node.start, node.end)
  assert.equal(calls[0].arguments.length, 2)
  assert.equal(text(calls[0].arguments[0]), 'window')
  const properties = calls[0].arguments[1].properties
  assert.deepEqual(properties.map((node) => node.key.name), ['hostname', 'env', 'clients'])
  assert.deepEqual(properties.map((node) => text(node.value)), [
    'window.location.hostname', 'import.meta.env', '{ getSession, getSurfaceConfig, submitSurfaceConfig }',
  ])
})

const appSource = readFileSync(new URL('./App.jsx', import.meta.url), 'utf8')

it('S1-143 refresh failures show the real humanized error and announce each failed retry', () => {
  const start = appSource.indexOf('{refreshFail && (')
  assert.notEqual(start, -1)
  const strip = appSource.slice(start, appSource.indexOf('</div>', start))
  assert.match(strip, /role="alert"/)
  assert.match(strip, /aria-atomic="true"/)
  assert.match(strip, /humanizeError\(refreshFail\.error\)/)
  assert.match(strip, /Retry \{refreshFail\.retryAttempts\} failed\./)
  assert.match(strip, /onClick=\{onRetryViewerRefresh\} disabled=\{drawing\.refreshing\}>Retry<\/button>/)
})

it('S1-143 unreadable drawing failures announce the retry error and keep the recovery control', () => {
  const start = appSource.indexOf('{unreadableHead && !unreadableHead.pending && (')
  assert.notEqual(start, -1)
  const strip = appSource.slice(start, appSource.indexOf('</div>', start))
  assert.match(strip, /role="alert"/)
  assert.match(strip, /aria-atomic="true"/)
  assert.match(strip, /humanizeError\(unreadableHead\.error\)/)
  assert.match(strip, /Retry \{unreadableHead\.retryAttempts\} failed\./)
  assert.match(strip, /onClick=\{retryUnreadableHead\} disabled=\{drawing\.refreshing\}/)
  assert.match(strip, /Retry loading/)
  assert.match(strip, /unreadableHead\.message/)
})

const r13Tree = parseJs(appSource, { sourceType: 'module', plugins: ['jsx'] })
function r13Find(predicate, tree = r13Tree) {
  const found = []
  csuWalk(tree, (node) => { if (predicate(node)) found.push(node) })
  return found
}
function r13One(predicate, tree = r13Tree) {
  const found = r13Find(predicate, tree)
  assert.equal(found.length, 1, 'one executable production expression')
  return found[0]
}
function r13Callback(name) {
  return r13One((node) => node.type === 'VariableDeclarator' && node.id.name === name
    && node.init?.callee?.name === 'useCallback').init.arguments[0]
}
function r13Evaluate(node, env) {
  return formBEvaluate(appSource, node, env)
}
const r13Text = (node) => appSource.slice(node.start, node.end).replace(/\r\n/g, '\n')
const r13Hash = (value) => createHash('sha256').update(value).digest('hex')

// Inspect the mounted engine, not a particular spelling of its project branch.
function assertEngineDocumentGate() {
  const engine = r13One(node => node.type === 'JSXElement' && node.openingElement.name.name === 'EngineDocumentView')
  const guards = r13Find(node => node.type === 'LogicalExpression' && node.operator === '&&'
    && node.right === engine)
  assert.equal(guards.length, 1)
  for (const ENV_CAD_EDIT of [false, true]) for (const studioGround of [false, true]) {
    for (const projectMode of [false, true]) for (const engineViewArmed of [false, true]) {
      for (const projectEditorBinding of [null, { input_version_id: 'project-version' }]) {
        assert.equal(Boolean(r13Evaluate(guards[0].left, {
          ENV_CAD_EDIT, studioGround, projectMode, engineViewArmed, projectEditorBinding,
        })), ENV_CAD_EDIT && studioGround && (projectMode ? !!projectEditorBinding : engineViewArmed))
      }
    }
  }
}

function assertShownDocumentCustody() {
  const engine = r13One(node => node.type === 'JSXOpeningElement' && node.name.name === 'EngineDocumentView')
  const callback = name => engine.attributes.find(attr => attr.name?.name === name).value.expression
  for (const projectMode of [false, true]) for (const intake of [null, { documentId: 'engine.dxf' }]) {
    const writes = { project: [], active: [], history: [] }, dataset = {}
    const env = {
      projectMode, projectEditorKey: 'project-scope', resultCandidate: null,
      workspaceCardRef: { current: { dataset } },
      setProjectEditorEngine: value => writes.project.push(value),
      setActiveIntake: value => writes.active.push(value),
      setEngineHistory: value => writes.history.push(value),
      setResultCandidate: () => {}, setOffscreenResult: () => {},
    }
    r13Evaluate(callback('onShown'), env)(intake, { undoDepth: 2, redoDepth: 1 })
    assert.deepEqual(writes.active, [intake])
    assert.deepEqual(writes.history, [{ undoDepth: 2, redoDepth: 1 }])
    assert.deepEqual(writes.project, projectMode ? [intake ? { scopeKey: 'project-scope', intake } : null] : [])
    assert.equal(dataset.engineDocument, intake?.documentId)
    r13Evaluate(callback('onHidden'), env)()
    assert.deepEqual(writes.active, [intake, null])
    assert.deepEqual(writes.history, [{ undoDepth: 2, redoDepth: 1 }, null])
    assert.deepEqual(writes.project, projectMode ? [intake ? { scopeKey: 'project-scope', intake } : null, null] : [])
  }
}

function assertCanonicalSaveCustody() {
  const target = r13One(node => node.type === 'VariableDeclarator' && node.id.name === 'engineSaveTarget').init
  for (const mock of [false, true]) for (const projectMode of [false, true]) for (const intake of [null, {}]) {
    const value = r13Evaluate(target, { mock, projectMode, intake, REQUESTED_DRAWING_ID: 'standalone' })
    if (mock || projectMode || !intake) assert.equal(value, null)
    else { assert.equal(value.drawingId, 'standalone'); assert.equal(typeof value.save, 'function') }
  }
  const provider = r13One(node => node.type === 'JSXOpeningElement' && node.name.name === 'EngineSessionProvider')
  const expression = provider.attributes.find(attr => attr.name?.name === 'saveTarget').value.expression
  const standalone = {}, project = {}
  for (const localCadActive of [false, true]) for (const projectMode of [false, true]) {
    for (const projectEditorTarget of [null, project]) {
      assert.equal(r13Evaluate(expression, { localCadActive, projectMode, projectEditorTarget,
        engineSaveTarget: standalone }), localCadActive ? null : projectMode ? projectEditorTarget : standalone)
    }
  }
  const calls = [], controller = {}, receipt = { drawing_version: {}, new_version: {} }, result = {}
  const saved = r13One(node => node.type === 'VariableDeclarator' && node.id.name === 'onEngineSaved').init
  const complete = r13Evaluate(saved, { workspaceController: controller,
    seatProjectDrawingPublication: (...args) => { calls.push(['project', ...args]); return result },
    completedVersionRef: { current: (...args) => calls.push(['standalone', ...args]) } })
  assert.equal(complete(receipt), result)
  assert.deepEqual(calls, [['project', controller, receipt]], 'canonical receipt never falls through to demo')
  calls.length = 0
  complete({ new_version: receipt.new_version })
  assert.deepEqual(calls, [['standalone', receipt.new_version, { result: {} }]])
  calls.length = 0
  complete(null)
  assert.deepEqual(calls, [])
}

it('S1-68 retained Undo refuses a different version or drawing', () => {
  let calls = 0
  const noticeTargetRef = { current: { drawingId: 'roof', version: 2, blocked: false } }
  const makeAction = r13Evaluate(r13Callback('versionUndoAction'), {
    noticeTargetRef, noticeMountedRef: { current: true }, isScopeCurrent: () => true,
    onUndo: () => ++calls,
  })
  const action = makeAction('roof', 2)
  action.onClick()
  assert.equal(calls, 1)
  noticeTargetRef.current = { drawingId: 'roof', version: 3, blocked: false }
  assert.ok(action.disabledReason())
  action.onClick()
  noticeTargetRef.current = { drawingId: 'other', version: 2, blocked: false }
  action.onClick()
  assert.equal(calls, 1)
})

it('S1-68 retained Undo refuses an unmounted scene and busy drawing', () => {
  const noticeMountedRef = { current: false }
  const noticeTargetRef = { current: { drawingId: 'roof', version: 2, blocked: false } }
  const action = r13Evaluate(r13Callback('versionUndoAction'), {
    noticeTargetRef, noticeMountedRef, isScopeCurrent: () => true,
    onUndo: () => assert.fail('stale notice must not undo'),
  })('roof', 2)
  assert.ok(action.disabledReason())
  action.onClick()
  noticeMountedRef.current = true
  noticeTargetRef.current.blocked = true
  assert.ok(action.disabledReason())
  action.onClick()
})

it('S1-68 View uses its recorded version with the current preview handler', () => {
  const calls = []
  const noticeViewRef = { current: { preview: () => assert.fail('old preview'), show: () => {} } }
  const action = r13Evaluate(r13Callback('versionViewAction'), {
    noticeMountedRef: { current: true }, noticeTargetRef: { current: { drawingId: 'roof' } },
    noticeViewRef, isScopeCurrent: () => true,
  })('roof', 2)
  noticeViewRef.current = { preview: version => calls.push(version), show: () => calls.push('show') }
  action.onClick()
  assert.deepEqual(calls, [2, 'show'])
})

it('S1-68 View from another scene requests the recorded drawing and version', () => {
  const calls = []
  const isScopeCurrent = () => true
  const action = r13Evaluate(r13Callback('versionViewAction'), {
    noticeMountedRef: { current: false }, noticeTargetRef: { current: null },
    isScopeCurrent, requestNoticeVersionView: (...args) => calls.push(args),
  })('roof', 2)
  action.onClick()
  assert.deepEqual(calls, [['roof', 2, isScopeCurrent]])
})

it('S1-68 redo notices bind View to the resulting drawing version', async () => {
  const target = { label: 'View' }, toasts = []
  const projectModeRef = { current: true }
  let redoCalls = 0
  const redo = r13Evaluate(r13Callback('onRedo'), {
    projectModeRef,
    redoDrawingVersion: async () => { redoCalls++; return { head: 3 } }, drawingState: { drawing_id: 'roof' },
    track: () => {}, showToast: notice => toasts.push(notice),
    versionViewAction: (drawingId, version) => {
      assert.equal(drawingId, 'roof'); assert.equal(version, 3); return target
    },
  })
  assert.equal(await redo(), null)
  assert.equal(redoCalls, 0)
  assert.deepEqual(toasts, [])
  projectModeRef.current = false
  await redo()
  assert.equal(redoCalls, 1)
  assert.deepEqual(toasts, [{ text: 'Advanced to version 3', action: target }])
})

it('R13G2B-01 standalone ribbon and host keep their exact reference and bytes', () => {
  const adapter = r13One(n => n.type === 'VariableDeclarator' && n.id.name === 'ribbonClusters')
  const clusters = [{ tools: [{ id: 'solar-settings', onClick: () => {} }] }]
  assert.equal(r13Evaluate(adapter.init, { projectMode: false, ribbon: { clusters } }), clusters)
  // Re-pinned 2026-10-25 for the solar edge acceptance wiring (SolarWorkspaceTools onStageSolarEdgeAccept, PR #2295).
  assert.equal(r13Hash(r13Text(r13ProjectHosts().branch.alternate)), '712bcb89ad5dbb9c7647ec3cb819d0debadca184b6db17749df250616f9552db')
  for (const [name, hash] of Object.entries({
    'solarSettingsStandalone.main-66759316.json': 'b8c58800aa04c0d5dae638b51efb037a7bec36b229d6a13fde7430d48e684af3',
    'solarStandaloneRequests.main-0c5a044e.json': '78777b38051c0c6bcd5da6973a81c8367bbeccbfc5a7893146e42e45696bb461',
    'solarStringStandalone.main-f139ceba.json': '9a3c849d1a2dfe93e970cc4a97e641d4851ea5c6e65dfc52d7cb3ad61b0f75b8',
    'solarReadResultStandalone.main-a021056e.json': 'e3c8dafa5a78cd21c7ef21f07e3a17dab34fb8ae852b972a6992302ae5ca3ae9',
    'solarSizingConductorStandalone.main-f139ceba.json': '16aa78d0485629b7485619fc88862693ad5d80ff9b6c8742cd23fb3143e8b6de',
  })) assert.equal(r13Hash(readFileSync(new URL(`./solar/__fixtures__/${name}`, import.meta.url))), hash, name)
})

it('J10-PROJECT-MOUNT routes initial and successor publication through the canonical project host', () => {
  const { branch } = r13ProjectHosts()
  const findPublication = node => r13Find(n => n.type === 'JSXOpeningElement' && n.name.name === 'ProjectLayoutPublicationTools', node)
  assert.equal(findPublication(branch.alternate).length, 0)
  const [mount] = findPublication(branch.consequent)
  assert.ok(mount)
  const prop = name => mount.attributes.find(attribute => attribute.name.name === name).value.expression
  assert.equal(r13Text(prop('projectScope')), 'projectEditorBinding')
  assert.equal(r13Text(prop('drawingId')), 'projectEditorBinding.drawing_id')
  assert.equal(r13Text(prop('projectId')), 'projectEditorBinding.project_id')
  const scopeHelper = r13One(n => n.type === 'FunctionDeclaration' && n.id.name === 'projectEditorScope')
  const projectEditorScope = r13Evaluate(scopeHelper, {})
  const initial = { orgId: 'org', openProjectId: 'project', canonicalVersionId: null,
    workspace: { project: { org_id: 'org', project_id: 'project' }, drawing_versions: [] } }
  let current = initial, active = true, authoritative = true
  const read = r13Evaluate(prop('getProjectScope'), {
    projectEditorScope, projectModeRef: { current: true },
    workspaceController: { getSnapshot: () => current },
    sessionProof: { current: () => authoritative },
    session: { controller: { getSnapshot: () => ({ status: active ? 'active' : 'required' }) } },
  })
  assert.deepEqual(read(), { organization_id: 'org', project_id: 'project', drawing_id: null, input_version_id: null })
  const version = { org_id: 'org', project_id: 'project', drawing_id: 'drawing', version_id: 'version' }
  current = { ...initial, canonicalVersionId: 'version', workspace: { ...initial.workspace, drawing_versions: [version] } }
  assert.deepEqual(read(), { organization_id: 'org', project_id: 'project', drawing_id: 'drawing', input_version_id: 'version' })
  current = { ...current, orgId: 'foreign' }
  assert.equal(read(), null)
  current = initial
  authoritative = false
  assert.equal(read(), null)
  authoritative = true
  active = false
  assert.equal(read(), null)
  assert.match(r13Text(prop('onProjectDrawingPublished')), /seatSolarProjectPublication\(workspaceController, receipt, captured, isCurrent\)/)
})

it('R13G2B-05 workspace props use the existing canonical owners', () => {
  const mount = r13One(n => n.type === 'JSXOpeningElement' && n.name.name === 'ProjectSolarWorkspace')
  const props = Object.fromEntries(mount.attributes.map(a => [a.name.name, r13Text(a.value.expression)]))
  assert.deepEqual(props, {
    key: 'JSON.stringify([projectSolar.scope.authorityKey, projectSolar.scope.binding])',
    solarBinding: 'projectSolar.scope.binding', authorityKey: 'projectSolar.scope.authorityKey',
    projectClient: 'projectSolar.projectClient', projectCatalog: 'catalogState.projectCatalog', isCurrent: 'projectSolar.isCurrent',
    FlowRail: 'SolarFlowRail', StepEditor: 'SolarStepEditor', GraphForm: 'ProjectSolarGraphForm',
    newProjectIntentKey: 'mintCorrelationId', onProjectSubmit: 'projectSolarRuntime.onProjectSubmit',
    onOpenCurrentDrawingVersion: 'async (captured, isCurrent) => {\n                      const authorityKey = projectSolar.scope.authorityKey\n                      const result = await openCurrentSolarDrawingVersion(\n                        workspaceController, projectSolar.projectClient, captured, isCurrent)\n                      if (result.ok) setSolarHeadRecovery({ binding: result.binding, authorityKey })\n                      return result\n                    }',
    onEstimatePublished: '(receipt, captured, isCurrent) => seatProjectDrawingPublication(workspaceController, receipt,\n                      () => isCurrent() && workspaceController.getSnapshot().canonicalVersionId === captured.input_version_id)',
    submissionSignal: 'projectSolarRuntime.submissionSignal', openTool: 'projectSolarRuntime.openTool',
    onOpenTool: 'onOpenProjectSolarTool', onClose: 'onCloseProjectSolarTool', busy: 'projectSolarRuntime.busy',
    projectRunMemory: 'projectSolarRuntime.projectRunMemory', projectPending: 'projectSolarRuntime.projectPending',
    projectOutcome: 'projectSolarRuntime.projectOutcome',
  })
  for (const name of ['useProjectSolarScope', 'useAppProjectSolarRuntime', 'createProjectSolarClient', 'useCatalogController'])
    assert.equal(r13Find(n => n.type === 'CallExpression' && n.callee.name === name).length, 1, name)
  const supported = r13One(n => n.type === 'VariableDeclaration' && n.declarations.some(d => d.id.name === 'PROJECT_SOLAR_SUPPORTED_TOOLS'))
  assert.ok(r13Tree.program.body.includes(supported), 'supported tools are module-level')
  const declaration = supported.declarations.find(d => d.id.name === 'PROJECT_SOLAR_SUPPORTED_TOOLS')
  assert.deepEqual(declaration.init.arguments[0].elements.map(element => element.value), [
    'solar-solve-proposal', 'solar-commit-solve', 'solar-correct-string',
    'solar-settings', 'solar-size-strings', 'solar-string-add', 'solar-string-multi-add',
    'solar-string-conductors', 'solar-assign-equipment', 'solar-panels-from-drawing', 'solar-panel-groups',
    'solar-homeruns', 'solar-schedule', 'solar-feeders', 'solar-string-data',
    'solar-electrical-schedules', 'solar-cable-export', 'solar-takeoff', 'solar-assignment-report',
    'solar-solaredge-accept', 'solar-solaredge-tracking-read',
  ])
})

it('R13G2B-22 workspace stays in the existing Solar seat with one drawing owner', () => {
  const seat = r13One(n => n.type === 'JSXElement' && n.openingElement.name.name === 'SolarFlowSeat')
  const workspace = r13One(n => n.type === 'JSXElement' && n.openingElement.name.name === 'ProjectSolarWorkspace')
  assert.ok(workspace.start > seat.start && workspace.end < seat.end)
  const viewer = r13One(n => n.type === 'JSXElement' && n.openingElement.name.name === 'Viewer')
  const ribbon = r13One(n => n.type === 'JSXElement' && n.openingElement.name.name === 'DraftingRibbon')
  assert.ok(workspace.end < ribbon.start)
  assert.ok(workspace.end < viewer.start)
  assert.equal(r13Find(n => n.type === 'JSXOpeningElement' && n.name.name === 'CanvasPointPicker').length, 1)
  const overlay = r13One(n => n.type === 'CallExpression' && n.callee.name === 'useSolarGraphOverlay')
  assert.ok(r13Text(overlay).includes('!projectMode'))
  const engine = r13One(n => n.type === 'VariableDeclarator' && n.id.name === 'engineViewArmed')
  assert.equal(r13Text(engine.init), 'useEngineViewArmed(projectMode)')
  assertEngineDocumentGate()
})

it('R13G-01 App owns one runtime beside the existing scope owner', () => {
  function inspect(source) {
    const tree = parseJs(source, { sourceType: 'module', plugins: ['jsx'] })
    const one = (predicate) => r13One(predicate, tree)
    const calls = (name) => r13Find((node) => node.type === 'CallExpression' && node.callee.name === name, tree)
    const imported = one((node) => node.type === 'ImportDeclaration'
      && node.source.value === './solar/useAppProjectSolarRuntime.js')
    assert.deepEqual(imported.specifiers.map((node) => [node.type, node.imported?.name, node.local.name]),
      [['ImportSpecifier', 'useAppProjectSolarRuntime', 'useAppProjectSolarRuntime']])
    assert.equal(calls('useAppProjectSolarRuntime').length, 1)
    assert.equal(calls('useProjectSolarScope').length, 1)
    assert.equal(calls('useSurfaceContract').length, 1)
    const app = one((node) => node.type === 'FunctionDeclaration' && node.id?.name === 'App')
    const declaration = (name) => {
      const matches = app.body.body.filter((node) => node.type === 'VariableDeclaration'
        && node.declarations.some((decl) => decl.id.name === name))
      assert.equal(matches.length, 1, name + ' is declared at App body top level')
      return matches[0]
    }
    const runtime = declaration('projectSolarRuntime')
    const owner = declaration('projectSolar')
    const surface = declaration('surfaceSlots')
    const call = calls('useAppProjectSolarRuntime')[0]
    assert.equal(runtime.declarations.find((node) => node.id.name === 'projectSolarRuntime').init, call)
    assert.equal(owner.declarations.find((node) => node.id.name === 'projectSolar').init, calls('useProjectSolarScope')[0])
    assert.equal(surface.declarations.find((node) => node.id.name === 'surfaceSlots').init, calls('useSurfaceContract')[0])
    assert.ok(owner.end < runtime.start)
    assert.ok(surface.end < runtime.start)
    assert.equal(call.arguments.length, 1)
    const argument = call.arguments[0]
    assert.equal(argument.type, 'ObjectExpression')
    const keys = ['projectMode', 'projectSolar', 'projectCatalog', 'workspaceController', 'sessionController',
      'completedVersionRef', 'hostEnabled', 'externalBusy', 'writeBlockedReason']
    assert.deepEqual(argument.properties.map((node) => node.key.name), keys)
    const env = {
      projectMode: { mode: 'project' }, projectSolar: { scope: 'owner' },
      catalogState: { projectCatalog: { catalog: 'project' } }, workspaceController: { workspace: 'controller' },
      session: { controller: { session: 'controller' } }, completedVersionRef: { current: 'completion' },
      ENV_SOLAR_FLOW_RAIL: 'rail-on', ENV_CAD_EDIT: 'edit-on', ENV_SOLAR_SETTINGS_FORM: 'form-on',
      surfaceSlots: { chrome: { cockpit: 'cockpit-on' }, toolbar: { profile: 'solar' } },
      running: null, projectBusy: false, wsLoading: false, versionBusy: false,
      engineDirty: false, previewing: null, drawingMutationsBlocked: 0, canRunWrite: 'write-allowed',
      REASONS: { unsavedEngineEdits: { reason: 'engine' }, previewing: { reason: 'preview' },
        writeLocked: { reason: 'locked' }, writeUnentitled: { reason: 'entitlement' } },
    }
    const verify = (overrides, hostEnabled, externalBusy, writeBlockedReason) => {
      const input = { ...env, ...overrides }
      const actual = formBEvaluate(source, argument, input)
      const expected = { projectMode: input.projectMode, projectSolar: input.projectSolar,
        projectCatalog: input.catalogState.projectCatalog, workspaceController: input.workspaceController,
        sessionController: input.session.controller, completedVersionRef: input.completedVersionRef,
        hostEnabled, externalBusy, writeBlockedReason }
      assert.deepEqual(Object.keys(actual), keys)
      for (const key of keys) assert.equal(actual[key], expected[key], key)
    }
    // Enabled Solar host, disabled host flags, and another surface profile.
    verify({}, true, false, null)
    for (const flag of ['ENV_SOLAR_FLOW_RAIL', 'ENV_CAD_EDIT', 'ENV_SOLAR_SETTINGS_FORM']) {
      verify({ [flag]: false }, false, false, null)
    }
    verify({ surfaceSlots: { chrome: { cockpit: false }, toolbar: { profile: 'solar' } } }, false, false, null)
    verify({ surfaceSlots: { chrome: { cockpit: true }, toolbar: { profile: 'cad' } } }, false, false, null)
    for (const busy of ['running', 'projectBusy', 'wsLoading', 'versionBusy']) {
      const sentinel = busy + '-busy'
      verify({ [busy]: sentinel }, true, busy === 'running' ? true : sentinel, null)
    }
    verify({ engineDirty: 'dirty', previewing: 'preview', drawingMutationsBlocked: 'blocked', canRunWrite: false },
      true, false, env.REASONS.unsavedEngineEdits)
    verify({ previewing: 'preview', drawingMutationsBlocked: 'blocked', canRunWrite: false },
      true, false, env.REASONS.previewing)
    verify({ drawingMutationsBlocked: 'blocked', canRunWrite: false }, true, false, env.REASONS.writeLocked)
    verify({ canRunWrite: false }, true, false, env.REASONS.writeUnentitled)
    return { runtime, owner }
  }
  const { runtime, owner } = inspect(appSource)
  const statement = appSource.slice(runtime.start, runtime.end)
  const replace = (value) => appSource.slice(0, runtime.start) + value + appSource.slice(runtime.end)
  const mutations = [
    replace(statement + '\n' + statement.replace('const projectSolarRuntime =', 'const duplicateSolarRuntime =')),
    replace('if (projectMode) {\n' + statement + '\n}'),
    replace('function nestedRuntime() {\n' + statement + '\n}'),
    appSource.slice(0, owner.start) + statement + '\n' + appSource.slice(owner.start, runtime.start)
      + appSource.slice(runtime.end),
  ]
  for (const mutation of mutations) {
    assert.notEqual(mutation, appSource)
    assert.throws(() => inspect(mutation))
  }
})

function r13Workspace() {
  return r13One((node) => node.type === 'JSXElement' && node.openingElement.name.name === 'SolarWorkspaceTools')
}
function r13WorkspaceProp(name) {
  const attribute = r13Workspace().openingElement.attributes.find((node) => node.name?.name === name)
  assert.ok(attribute, name)
  return attribute.value.expression
}
function r13WorkspaceGuard(name) {
  const callback = r13WorkspaceProp(name)
  assert.equal(callback.type, 'ArrowFunctionExpression')
  assert.equal(callback.body.type, 'BlockStatement')
  assert.equal(callback.body.body.length, 2)
  if (name === 'getCheckoutCapability') {
    assert.equal(callback.params.length, 0)
    assert.equal(r13Text(callback.body.body[0]), 'if (refuseProjectSolar(SOLAR_SETTINGS_TOOL_NAME)) return undefined')
    assert.equal(r13Text(callback.body.body[1]), 'return checkoutCapabilityRef.current?.()')
  } else {
    assert.equal(callback.params.length, 1)
    assert.equal(callback.params[0].type, 'RestElement')
    assert.equal(callback.params[0].argument.name, 'args')
    assert.equal(r13Text(callback.body.body[0]), 'if (refuseProjectSolar(SOLAR_SETTINGS_TOOL_NAME)) return false')
    assert.equal(r13Text(callback.body.body[1]), 'return seatCompletedVersion(...args)')
  }
  return callback
}
function r13ProjectHosts() {
  const seat = r13One((node) => node.type === 'JSXElement' && node.openingElement.name.name === 'SolarFlowSeat')
  const expressions = seat.children.filter((node) => node.type === 'JSXExpressionContainer')
  assert.equal(expressions.length, 2)
  assert.equal(expressions[0].expression.type, 'LogicalExpression')
  assert.equal(r13Text(expressions[0].expression.left), 'solarOverlayStatus')
  const branch = expressions[1].expression
  assert.equal(branch.type, 'ConditionalExpression')
  assert.equal(r13Text(branch.test), 'projectMode')
  assert.equal(branch.alternate.type, 'JSXFragment')
  const hosts = branch.alternate.children.filter((node) => node.type === 'JSXExpressionContainer')
  assert.equal(hosts.length, 2)
  return { seat, branch, hosts }
}
function r13StandaloneGuard() {
  const env = { projectModeRef: { current: false }, drawingErrorRef: { current: null }, projectSolarAppReason }
  return { refuseProjectSolar: r13Evaluate(r13Callback('refuseProjectSolar'), env), SOLAR_SETTINGS_TOOL_NAME }
}
function r13Deferred() {
  let resolve
  const promise = new Promise((settle) => { resolve = settle })
  return { promise, resolve }
}
function r13Fixture({ project = true, context = null, rows = null } = {}) {
  const work = [], errors = [], cleanup = []
  const tool = { name: SOLAR_SETTINGS_TOOL_NAME, capabilities: [], catalog_digest: 'catalog-1', params: {} }
  const params = { voltage: 480 }
  const record = (name, result = undefined) => (...args) => { work.push({ name, args }); return result }
  const standalone = { tenantId: 'tenant-1', drawingId: 'drawing-1', drawingVersion: 7, projectId: null }
  const catalogRows = rows ?? [tool]
  const envelope = { ok: true, result: { new_version: { drawing_id: 'drawing-1', version: 8 } } }
  const env = {
    projectModeRef: { current: project }, drawingErrorRef: { current: null }, projectSolarAppReason,
    requiresReconciliation, runErr: null, result: null,
    SOLAR_SETTINGS_TOOL_NAME, catalogRunContextRef: { current: context },
    catalogRunContext: context ?? standalone, mock: false, session: { status: 'active' },
    running: false, previewing: false, writeLocked: false, canRunWrite: true, engineDirty: false,
    engineDirtyRef: { current: false }, agentMode: 'leaf', openProjectId: null, health: { aps_live: true },
    tools: { find: (...args) => { work.push({ name: 'lookup', args }); return catalogRows.find(...args) } },
    runIntentStateRef: { current: createRunIntentState('r13') }, runIntentSessionRef: { current: 'r13' },
    runIntentSeqRef: { current: 0 }, confirmEmitRef: { current: null }, tourDispatchRef: { current: false },
    lastRunRef: { current: { tool, params } }, currentJob: { job_id: 'job-1' },
    settingsRunRef: { current: null }, solarFlowRunRef: { current: null },
    solarFlowRetainedRef: { current: new Map() }, MAX_FLOW_STEPS: 20, RIBBON_RATIONALE: 'Ribbon',
    ENV_SOLAR_FLOW_RAIL: true, ENV_SOLAR_SETTINGS_FORM: true, shown: { id: 'shown' },
    isWriteTool: (row) => row.capabilities?.includes('drawing.write') === true,
    prepareRunParams: record('prepare', params), createCatalogToolSnapshot, stageRunIntent, dismissRunIntent,
    confirmRunIntent: (...args) => { work.push({ name: 'confirm', args }); return confirmRunIntent(...args) },
    commitCatalogDecision: record('commit', 'committed'),
    onRequestCatalogRun: record('request', { runIntent: { intentId: 'standalone-intent' } }),
    onRun: record('run', Promise.resolve(envelope)),
    setRunErr: (message) => errors.push(message),
    dismissRoute: (...args) => cleanup.push({ name: 'route', args }),
    clearSolarFlowStaged: (...args) => cleanup.push({ name: 'staging', args }),
    closeStartForChange: record('closeStart'), clearAgentMode: record('clearAgent'),
    setSelectedTool: record('selectedTool'), setOverlayStale: record('overlay'), markRefreshFailure: record('refreshFailure'),
    setSolarFormTool: record('form'), setSolarFlowEditor: record('editor'), setSolarFlowPending: record('pending'),
    setSettingsRunResult: record('settingsResult'), setSolarFlowRuns: record('flowRuns'),
    solarFlowRunOutcome: (value) => ({ ok: value?.ok === true }), solarFlowRecordRun: record('recordRun'),
    track: record('track'), showToast: record('toast'), onUndo: record('undo'),
    versionUndoAction: () => ({ label: 'Undo', undo: true, onClick: env.onUndo }),
    loadUsage: record('usage'), rehydrate: record('rehydrate'),
    runToolAsync: record('runToolAsync', envelope), runTool: record('runTool', envelope),
    getDrawingIntake: record('head', envelope), saveEditedDrawingVersion: record('saveEdited'),
    saveDrawingVersionPlan: record('savePlan'),
    checkout: { actions: { getCapability: record('capability', 'standalone-capability'), refresh: record('checkoutRefresh') } },
    lock: { lockedByOther: null, unknown: false },
    ownHolder: 'own-holder',
    humanizeError, ensureWriteCheckout, runFailureMessage, writeLockRefusalMessage,
    drawingVersionForRun: (_tool, runContext) => runContext.drawingVersion,
    getTools: record('getTools', Promise.resolve(catalogRows)),
    attachSharedJob: record('attach', Promise.resolve(envelope)),
    preparePendingRun: record('preparePending', Promise.resolve({ tool, pending: { tool: tool.name, params } })),
    pendingRun: { tool: tool.name, params },
    catalogActions: { dispatch: record('dispatch', 'dispatched') }, prompt: '/solar-missing',
  }
  env.runJob = (...args) => {
    work.push({ name: 'job', args })
    return Promise.resolve(args[0].execute({ onSubmit: record('submit'), onStatus: record('status') }))
  }
  env.completedVersionRef = { current: (...args) => {
    work.push({ name: 'completion', args })
    return env.getDrawingIntake(...args)
  } }
  env.onRetryViewerRefreshRaw = (...args) => { work.push({ name: 'recovery', args }); return env.getDrawingIntake(...args) }
  env.retryUnreadableHeadRaw = env.onRetryViewerRefreshRaw
  // Bind exactly the setter App publishes, rather than installing a test-only error path.
  const binding = r13One((node) => node.type === 'AssignmentExpression'
    && node.left.type === 'MemberExpression' && node.left.object.name === 'drawingErrorRef'
    && node.left.property.name === 'current')
  assert.equal(binding.right.name, 'setRunErr')
  r13Evaluate(binding, env)
  env.refuseProjectSolar = r13Evaluate(r13Callback('refuseProjectSolar'), env)
  return { env, work, errors, cleanup, tool, params, envelope, standalone,
    callback: (name) => r13Evaluate(r13Callback(name), env),
    calls: (name) => work.filter((entry) => entry.name === name),
  }
}
function r13Refused(h, allowed = [], previous = []) {
  assert.deepEqual(h.errors, ['Project Solar runs are unavailable in this view.'])
  assert.equal(h.errors[0], projectSolarAppReason('project_unavailable'))
  const additional = h.work.slice(previous.length)
  assert.deepEqual(additional.filter((entry) => !allowed.includes(entry.name)), [], 'no independent delegate or legacy sink')
  for (const sink of ['runToolAsync', 'capability', 'head', 'saveEdited', 'savePlan']) {
    assert.equal(additional.filter((entry) => entry.name === sink).length, 0, sink)
  }
}
function r13Intent(h, context = h.standalone) {
  h.env.catalogRunContextRef.current = h.standalone
  const staged = stageRunIntent(h.env.runIntentStateRef.current, {
    intentId: 'r13:1', toolName: h.tool.name, params: h.params, context,
    toolSnapshot: createCatalogToolSnapshot(h.tool),
  })
  h.env.runIntentStateRef.current = staged.state
  return staged.intent
}

describe('R13F project Solar execution and form ingresses', () => {
  it('R13F-18g retained workspace capability refuses project mode before access', () => {
    const callback = r13WorkspaceProp('getCheckoutCapability')
    const h = r13Fixture({ project: false })
    const first = { capability: 'first' }, second = { capability: 'second' }
    h.env.checkoutCapabilityRef = { current: () => { h.work.push({ name: 'capability' }); return first } }
    const retained = r13Evaluate(callback, h.env)
    h.env.projectModeRef.current = true
    assert.equal(retained(), undefined)
    r13Refused(h)
    h.env.projectModeRef.current = false
    assert.equal(retained(), first)
    h.env.checkoutCapabilityRef.current = () => { h.work.push({ name: 'capability' }); return second }
    assert.equal(retained(), second)
    assert.equal(h.calls('capability').length, 2)
    h.env.checkoutCapabilityRef.current = undefined
    assert.equal(retained(), undefined)
    assert.equal(h.calls('capability').length, 2)
    h.env.projectModeRef.current = true
    h.errors.length = 0
    const previous = h.work.slice()
    assert.equal(retained(), undefined)
    r13Refused(h, [], previous)
  })

  it('R13F-18h retained workspace completion refuses project mode before forwarding', () => {
    const callback = r13WorkspaceProp('onDrawingVersionChanged')
    const h = r13Fixture({ project: false })
    let result = { seated: true }
    h.env.seatCompletedVersion = (...args) => {
      h.work.push({ name: 'seating', args })
      h.env.getDrawingIntake(...args)
      return result
    }
    const retained = r13Evaluate(callback, h.env)
    const version = { version: 9 }, envelope = { result: {} }, options = { announce: false }
    h.env.projectModeRef.current = true
    assert.equal(retained(version, envelope, options), false)
    r13Refused(h)
    h.env.projectModeRef.current = false
    assert.equal(retained(version, envelope, options), result)
    const forwarded = h.calls('seating')[0].args
    assert.equal(forwarded.length, 3)
    assert.equal(forwarded[0], version)
    assert.equal(forwarded[1], envelope)
    assert.equal(forwarded[2], options)
    result = Promise.resolve({ seated: 'later' })
    assert.equal(retained(version, envelope), result, 'promise is returned without wrapping')
    assert.deepEqual(h.calls('seating')[1].args, [version, envelope])
    assert.equal(h.calls('head').length, 2)
    h.env.projectModeRef.current = true
    h.errors.length = 0
    const previous = h.work.slice()
    assert.equal(retained(version, envelope, options), false)
    r13Refused(h, [], previous)
  })

  it('R13F-19 standalone behavior survives the new project exclusion', async () => {
    const { hosts } = r13ProjectHosts()
    const capability = r13WorkspaceGuard('getCheckoutCapability')
    const completion = r13WorkspaceGuard('onDrawingVersionChanged')
    const replacements = [
      { node: capability, value: '() => checkoutCapabilityRef.current?.()' },
      { node: completion, value: 'seatCompletedVersion' },
    ].sort((a, b) => b.node.start - a.node.start)
    const predecessor = hosts.map((host) => {
      let value = appSource.slice(host.start, host.end)
      for (const replacement of replacements) {
        if (replacement.node.start < host.start || replacement.node.end > host.end) continue
        const start = replacement.node.start - host.start, end = replacement.node.end - host.start
        value = value.slice(0, start) + replacement.value + value.slice(end)
      }
      return value.replace(/\r\n/g, '\n')
    })
    // Re-pinned 2026-10-25 for the solar edge acceptance wiring (SolarWorkspaceTools onStageSolarEdgeAccept, PR #2295).
    assert.equal(r13Hash(JSON.stringify(predecessor)), 'e431cd546cdc7022a694cc342336a4dadb4a38aa15b7a79a94a9cf599cd12fb9')
    const callback = r13Callback('seatCompletedVersion')
    const arrow = r13Text(callback)
    const header = appSource.slice(callback.start, callback.body.start + 1).replace(/\r\n/g, '\n')
    assert.equal(header, 'async (newVersion, envelope, options) => {')
    const legacyAt = arrow.indexOf('\n    const scopeCurrent = isScopeCurrent')
    assert.ok(legacyAt > header.length)
    assert.equal(arrow.slice(header.length, legacyAt), [
      '',
      '    let canonical = false',
      '    try {',
      "      canonical = Object.prototype.hasOwnProperty.call(options ?? {}, 'projectSolarCompletion')",
      '    } catch {',
      '      canonical = false',
      '    }',
      '    if (canonical) {',
      '      if (!projectModeRef.current) return false',
      '      let metadata',
      '      try {',
      '        metadata = options.projectSolarCompletion',
      '      } catch {',
      '        return false',
      '      }',
      '      return projectSolarRuntime.complete(envelope, metadata)',
      '    }',
      '    if (projectModeRef.current) {',
      '      const solarIdentity = [() => envelope?.tool, () => envelope?.result?.tool].some((read) => {',
      '        try {',
      '          const value = read()',
      "          return typeof value === 'string' && Boolean(value.trim())",
      "            && value.trim().toLowerCase().startsWith('solar-')",
      '        } catch {',
      '          return false',
      '        }',
      '      })',
      '      if (solarIdentity) return false',
      '    }',
    ].join('\n'))
    // S1-68 changes only the retained action; keep the rest of the completion pinned.
    const legacyBody = arrow.slice(legacyAt).replaceAll('versionUndoAction(newVersion.drawing_id, version)',
      "{ label: 'Undo', undo: true, onClick: onUndo }")
    assert.equal(r13Hash(header + legacyBody), 'bf6d53e7bd0aeb8e28201f06753dc0fcb93ae9f6665294fe419651438a032d30')
    for (const confirmed of [true, false]) {
      for (const explicit of [true, false]) {
        for (const snapshotDigest of ['snapshot-digest', null]) {
          const h = r13Fixture({ project: false })
          const prepared = { prepared: true }, version = { dwg: 'version' }
          const onSubmit = () => {}, onStatus = () => {}
          const fallback = { ...h.standalone, toolSnapshot: { catalogDigest: 'fallback-context-digest' } }
          const supplied = { ...h.standalone, drawingId: 'explicit-drawing', drawingVersion: 12,
            orgId: 'explicit-org', toolSnapshot: { catalogDigest: snapshotDigest } }
          const context = explicit ? supplied : fallback
          h.env.catalogRunContext = fallback
          h.env.openProjectId = 'refresh-project'
          h.env.prepareRunParams = (...args) => { h.work.push({ name: 'prepare', args }); return prepared }
          h.env.drawingVersionForRun = (...args) => { h.work.push({ name: 'version', args }); return version }
          h.env.createCatalogToolSnapshot = (...args) => {
            h.work.push({ name: 'snapshot', args }); return { catalogDigest: 'tool-digest' }
          }
          h.env.runJob = async (job) => {
            h.work.push({ name: 'job', args: [job] })
            assert.equal(await job.execute({ onSubmit, onStatus }), h.envelope)
            h.work.push({ name: 'settled', args: [h.envelope] })
            return h.envelope
          }
          const merged = confirmed ? h.params : prepared
          const runContext = explicit ? context : null
          const key = { idempotency: true }
          assert.equal(await h.callback('onRun')(h.tool, h.params, {
            intentConfirmed: confirmed, runContext, idempotencyKey: key,
          }), h.envelope)
          assert.equal(h.calls('prepare').length, confirmed ? 0 : 1)
          if (!confirmed) {
            assert.equal(h.calls('prepare')[0].args[0], h.tool)
            assert.equal(h.calls('prepare')[0].args[1], h.params)
          }
          const job = h.calls('job')[0].args[0]
          assert.equal(job.toolName, h.tool.name)
          assert.equal(job.submission.params, merged)
          const [tool, params, drawing, options] = h.calls('runToolAsync')[0].args
          assert.equal(tool, h.tool)
          assert.equal(params, merged)
          assert.equal(drawing, context.drawingId)
          assert.equal(options.dwgVersion, version)
          assert.equal(options.orgId, context.orgId)
          assert.equal(options.projectId, undefined)
          assert.equal(options.idempotencyKey, key)
          assert.equal(options.catalogDigest, explicit && snapshotDigest ? snapshotDigest : 'tool-digest')
          assert.equal(h.calls('snapshot').length, explicit && snapshotDigest ? 0 : 1)
          if (h.calls('snapshot').length) assert.equal(h.calls('snapshot')[0].args[0], h.tool)
          assert.equal(options.checkoutCapability, 'standalone-capability')
          assert.equal(options.onSubmit, onSubmit)
          assert.equal(options.onStatus, onStatus)
          assert.equal(h.calls('version')[0].args[0], h.tool)
          assert.equal(h.calls('version')[0].args[1], context)
          assert.equal(h.calls('version')[0].args[2], h.env.health.aps_live)
          assert.equal(h.env.lastRunRef.current.tool, h.tool)
          assert.equal(h.env.lastRunRef.current.params, merged)
          for (const name of ['usage', 'checkoutRefresh', 'rehydrate']) assert.equal(h.calls(name).length, 1, name)
          const settled = h.work.findIndex((entry) => entry.name === 'settled')
          assert.deepEqual(h.work.slice(settled + 1).map((entry) => entry.name), ['usage', 'checkoutRefresh', 'rehydrate'])
          assert.deepEqual(h.errors, [])
        }
      }
    }
    assert.equal(r13Hash(r13Text(r13Callback('onRun'))), '00b192d0711bbe76f0c7163d31826059f91fcac8a9756ccbf06d79fbbffc3426')
  })

  it('R13F-20 App retains one refusal helper and admits the project workspace', () => {
    const { branch, hosts } = r13ProjectHosts()
    assert.equal(branch.consequent.type, 'ConditionalExpression')
    assert.equal(r13Text(branch.consequent.test), 'solarFlowSeated')
    const provider = r13One(n => n.type === 'JSXElement' && n.openingElement.name.type === 'JSXMemberExpression'
      && n.openingElement.name.object.name === 'ProjectStringFocus'
      && n.openingElement.name.property.name === 'Provider')
    assert.ok(r13Find(n => n === provider, branch.consequent.consequent).includes(provider))
    assert.equal(r13Text(provider.openingElement.attributes.find(a => a.name.name === 'value').value.expression), 'setProjectStringFocus')
    const workspace = r13One(n => n.type === 'JSXElement' && n.openingElement.name.name === 'ProjectSolarWorkspace', branch.consequent.consequent)
    assert.ok(provider.children.includes(workspace))
    assert.equal(r13Text(workspace.openingElement.attributes.find(a => a.name.name === 'projectCatalog').value.expression), 'catalogState.projectCatalog')
    const paragraph = branch.consequent.alternate
    assert.equal(paragraph.type, 'JSXElement')
    assert.equal(paragraph.openingElement.name.name, 'p')
    assert.deepEqual(paragraph.openingElement.attributes.map((node) => [node.name.name, node.value.value]),
      [['role', 'status'], ['aria-live', 'polite']])
    const contents = paragraph.children.filter((node) => node.type !== 'JSXText' || node.value.trim())
    assert.equal(contents.length, 1, 'project status contains only the existing reason')
    assert.equal(contents[0].type, 'JSXExpressionContainer')
    assert.equal(r13Text(contents[0].expression), "projectSolarAppReason('project_unavailable')")
    assert.equal(r13Find((node) => node.type === 'JSXOpeningElement', paragraph).length, 1)
    const legacy = ['SolarSettingsForm', 'SolarToolForm', 'SolarStepEditor', 'SolarFlowRail', 'SolarWorkspaceTools']
    const all = r13Find((node) => node.type === 'JSXElement' && legacy.includes(node.openingElement.name.name))
    assert.equal(all.length, 6)
    assert.deepEqual(all, r13Find((node) => node.type === 'JSXElement' && legacy.includes(node.openingElement.name.name), branch.alternate))
    assert.ok(r13Text(hosts[0]).startsWith("{ENV_CAD_EDIT && drafting && surfaceSlots.toolbar.profile === 'solar' && solarFormTool && ("))
    assert.ok(r13Text(hosts[1]).startsWith("{ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting && surfaceSlots.toolbar.profile === 'solar' && ("))
    r13WorkspaceGuard('getCheckoutCapability')
    r13WorkspaceGuard('onDrawingVersionChanged')
    const helper = r13Callback('refuseProjectSolar')
    assert.equal(r13Find((node) => node.type === 'VariableDeclarator' && node.id.name === 'refuseProjectSolar').length, 1)
    assert.equal(r13Text(helper), `(name, context = null) => {
    if (typeof name !== 'string'
      || !name.trim().toLowerCase().startsWith('solar-')
      || !(projectModeRef.current || context?.projectId != null)) return false
    drawingErrorRef.current?.(projectSolarAppReason('project_unavailable'))
    return true
  }`)
    for (const project of [true, false]) {
      for (const context of [null, { projectId: 'project' }]) {
        const h = r13Fixture({ project })
        assert.equal(h.env.refuseProjectSolar('solar-settings', context), project || context !== null)
        assert.equal(h.env.refuseProjectSolar('cad-read', context), false)
        assert.equal(h.env.refuseProjectSolar(null, context), false)
        assert.deepEqual(h.errors, project || context !== null ? [projectSolarAppReason('project_unavailable')] : [])
      }
    }
    const sites = { armDecision: 1, onRequestCatalogRun: 1, onRun: 2, onConfirmCatalogRun: 2,
      onRetry: 1, onRetryJob: 1, onOpenSolarFlowStep: 1, onOpenSolarForm: 1,
      onRunCombinerPlacement: 1, onSubmitSolarFlowStep: 1, onResumePendingRun: 2,
      onAttachAgentJob: 3, onDispatch: 1 }
    const refusal = (node) => node.type === 'CallExpression' && node.callee.name === 'refuseProjectSolar'
    for (const [name, count] of Object.entries(sites)) assert.equal(r13Find(refusal, r13Callback(name)).length, count, name)
    // Re-pinned 2026-10-25 for the solar edge acceptance wiring (SolarWorkspaceTools onStageSolarEdgeAccept, PR #2295).
    assert.equal(r13Find(refusal).length, 21)
    for (const [name, hash] of Object.entries({
      // SW save-lock labels holders for display; SCB3e suspension guards remain intact.
      engineSaveTarget: '555dbbd7a4b15d31c36ba4b69a19b1fbf9c88d0039066999f383d4bf6caaf523',
      onEngineSaved: 'cb635c9b798a35f39291384c8eb0fe5b63cc8e89e4fc1d3e406bb432b005ff3a',
      onRetryViewerRefresh: '08119f70ab2f65dd12b1c5f2d45a79529b11efb549e16fc70b27c59fdeeb31ec',
      retryUnreadableHead: '89cf46eab49e0a3bc2184456848017a3267afd2ad590682fb3308de3492698f9',
    })) {
      const declaration = r13One((node) => node.type === 'VariableDeclarator' && node.id.name === name)
      assert.equal(r13Hash(r13Text(declaration.init)), hash, name + ' remains unchanged')
    }
    assertCanonicalSaveCustody()
    const job = r13One((node) => node.type === 'CallExpression' && node.callee.name === 'useJobController')
    assert.equal(r13Hash(r13Text(job)), '3ceaf226d1b00ac4275f446a376165f7a9d690c2f9a6478c2727f96dcc97d89e')
    for (const name of ['useProjectSolarScope', 'useCatalogController', 'useProjectCheckoutController']) {
      assert.equal(r13Find((node) => node.type === 'CallExpression' && node.callee.name === name).length, 1, name)
    }
    const mounts = r13Find((node) => node.type === 'JSXOpeningElement').map((node) => r13Text(node.name))
    assert.equal(mounts.filter((name) => name === 'ProjectSolarCheckoutControls').length, 1)
    assert.ok(!mounts.some((name) => !['ProjectSolarCheckoutControls', 'ProjectSolarWorkspace'].includes(name) && /ProjectSolar|ProjectRun|ProjectCheckout/.test(name)))
    const imports = r13Find((node) => node.type === 'ImportDeclaration').map((node) => node.source.value)
    assert.ok(!imports.some((path) => /ProjectSolarReadPanel|useProjectRunController/.test(path)))
    const model = r13One(node => node.type === 'ImportDeclaration' && node.source.value === './solar/solarProjectDrawingModel.js')
    assert.deepEqual(model.specifiers.map(node => [node.imported.name, node.local.name]), [
      ['focusProjectSolarStrings', 'focusProjectSolarStrings'],
      ['projectSolarDrawingView', 'projectSolarDrawingView'],
    ])
    const publication = r13One((node) => node.type === 'JSXAttribute' && node.name.name === 'consumeCatalogPublication')
    assert.equal(r13Text(publication.value.expression), 'catalogController.consumeCatalogPublication')
    const services = r13One((node) => node.type === 'VariableDeclarator' && node.id.name === 'catalogServices')
    assert.ok(r13Text(services).includes('get projectSolarClient() { return projectSolarClientRef.current }'))
    const intents = r13One((node) => node.type === 'VariableDeclarator' && node.id.name === 'PROJECT_SOLAR_INTENTS')
    assert.equal(r13Text(intents.init), 'Object.freeze([])')
  })

  it('R13F-10a catalog requests refuse project Solar before commit', () => {
    for (const capabilities of [[], ['drawing.write']]) {
      for (const context of [null, { projectId: 'project-1' }]) {
        const h = r13Fixture({ context })
        h.callback('onRequestCatalogRun')({ ...h.tool, capabilities }, h.params)
        r13Refused(h)
      }
    }
    const retained = r13Fixture({ project: false, context: { projectId: 'project-1' } })
    retained.callback('onRequestCatalogRun')(retained.tool, retained.params)
    r13Refused(retained)
    const standalone = r13Fixture({ project: false })
    const request = standalone.callback('onRequestCatalogRun')
    assert.equal(request(standalone.tool, standalone.params, 'why', 'ribbon', { complete: true }), 'committed')
    assert.deepEqual(standalone.calls('commit')[0].args, [{ lane: 'run', tool: standalone.tool.name,
      params: standalone.params, confidence: 1, paramsComplete: true, rationale: 'why', alternatives: [], source: 'ribbon' }])
    assert.equal(standalone.calls('commit')[0].args[0].params, standalone.params)
    standalone.env.projectModeRef.current = true
    request(standalone.tool, standalone.params)
    assert.deepEqual(standalone.errors, [projectSolarAppReason('project_unavailable')])
    assert.equal(standalone.calls('commit').length, 1)
    const other = r13Fixture()
    other.callback('onRequestCatalogRun')({ name: 'cad-read' }, other.params)
    assert.equal(other.calls('commit').length, 1)
    assert.deepEqual(other.errors, [])
    const anchor = '{(runErr || routeErr) && ('
    assert.equal(appSource.split(anchor).length - 1, 1)
    const strip = r13One((node) => node.type === 'LogicalExpression' && node.operator === '&&'
      && node.right.type === 'JSXElement' && appSource.slice(node.start, node.end).startsWith('(runErr || routeErr)'))
    const sentence = r13One((node) => node.type === 'JSXElement' && node.openingElement.name.name === 'span'
      && node.openingElement.attributes.some((attr) => attr.name?.name === 'className' && attr.value?.value === 'strip-sentence'), strip.right)
    const text = sentence.children.find((node) => node.type === 'JSXExpressionContainer').expression
    assert.ok(r13Find((node) => node.type === 'Identifier' && node.name === 'runErr', text).length > 0)
    assert.ok(r13Evaluate(text, { routeErr: null, selectedTool: standalone.tool, runErr: standalone.errors[0] }).includes(standalone.errors[0]))
  })

  it('R13F-10b routed decisions refuse project Solar before preparation', () => {
    for (const rows of [[], null]) {
      const h = r13Fixture({ rows })
      const intent = r13Intent(h)
      assert.equal(h.callback('armDecision')({ lane: 'run', tool: h.tool.name, params: h.params }), undefined)
      assert.equal(h.env.runIntentStateRef.current.pending, null)
      assert.ok(intent)
      r13Refused(h)
    }
    const retained = r13Fixture({ project: false, context: { projectId: 'project-1' } })
    retained.callback('armDecision')({ lane: 'run', tool: 'solar-missing' })
    r13Refused(retained)
    const h = r13Fixture({ project: false, context: { tenantId: 'tenant-1', drawingId: 'drawing-1', drawingVersion: 7, projectId: null } })
    const arm = h.callback('armDecision')
    const decision = { lane: 'build', tool: 'solar-missing' }
    assert.equal(arm(decision), decision)
    const armed = arm({ lane: 'run', tool: h.tool.name, params: h.params })
    assert.equal(armed.tool, h.tool.name)
    assert.deepEqual(armed.params, h.params)
    assert.equal(h.calls('lookup').length, 1)
    assert.equal(h.calls('prepare').length, 1)
    assert.deepEqual(h.errors, [])
    const other = r13Fixture({ rows: [] })
    const missing = { lane: 'run', tool: 'cad-missing' }
    assert.equal(other.callback('armDecision')(missing), undefined)
    assert.equal(other.calls('lookup').length, 1)
    assert.deepEqual(other.errors, ['This tool is no longer in your catalog. Choose another tool to run.'])
  })

  it('WL52a U1 unknown slash publishes an unresolved route without preparing or requesting a run', async () => {
    const h = r13Fixture({ project: false })
    // Use the real in-memory catalog array; the fixture's `lookup` spy wraps
    // Array.find, while getTools/preparePending/run spies represent requests.
    h.env.tools = []
    r13Intent(h)
    const adaptersNode = r13One(node => node.type === 'VariableDeclarator' && node.id.name === 'catalogAdapters')
    const adapters = r13Evaluate(adaptersNode.init.arguments[0], {
      humanizeError: String, THRESHOLDS: {}, matchPrompt: () => {},
      catalogUiRef: { current: { armDecision: h.callback('armDecision') } },
      runIntentStateRef: h.env.runIntentStateRef, dismissRunIntent,
      agentBannerFor: () => {}, drawingCommandOnRef: { current: false },
    })()
    const unexpected = () => assert.fail('unknown slash must not request routing or catalog lookup')
    const controller = createCatalogController({
      services: { getTools: unexpected, getCapabilities: unexpected, routePrompt: unexpected },
      adapters, context: { mock: true },
    })
    const decision = await controller.actions.dispatch('/w1k-no-such-tool')
    assert.deepEqual(decision, slashDecision('/w1k-no-such-tool', []).decision)
    assert.equal(controller.getState().route, decision, 'defined adapter result publishes the unresolved route')
    assert.equal(controller.getState().routeError, null)
    assert.equal(decision.runIntent, undefined)
    assert.equal(h.env.runIntentStateRef.current.pending, null)
    assert.deepEqual(h.errors, [])
    assert.deepEqual(h.work, [], 'no lookup, preparation, confirmation or execution work in armDecision')
  })

  it('WL52a U3 known slash still arms and prepares the catalog tool once', () => {
    const h = r13Fixture({ project: false })
    h.env.catalogRunContextRef.current = h.standalone
    const decision = slashDecision(`/${h.tool.name}`, [h.tool]).decision
    const armed = h.callback('armDecision')(decision)
    assert.equal(armed.tool, h.tool.name)
    assert.equal(armed.slash, true)
    assert.deepEqual(armed.params, h.params)
    assert.equal(armed.runIntent, h.env.runIntentStateRef.current.pending)
    assert.equal(h.calls('lookup').length, 1)
    assert.deepEqual(h.calls('prepare').map(call => call.args), [[h.tool, decision.params, { complete: false }]])
    assert.equal(h.calls('getTools').length, 0)
    assert.equal(h.calls('run').length, 0)
    assert.deepEqual(h.errors, [])
  })

  it('R13F-11 slash dispatch refuses project Solar before routing', () => {
    for (const running of [true, false]) {
      for (const override of ['  /SoLaR-missing\targ  ', { type: 'click' }]) {
        const h = r13Fixture()
        Object.assign(h.env, { running, prompt: '  /SoLaR-missing arg ' })
        assert.equal(h.callback('onDispatch')(override, { sentinel: true }), undefined)
        r13Refused(h)
      }
    }
    for (const override of ['/solar-missing arg', { type: 'click' }, '/cad-read', 'ordinary prompt']) {
      const h = r13Fixture({ project: false })
      const options = { sentinel: true }
      assert.equal(h.callback('onDispatch')(override, options), 'dispatched')
      assert.equal(h.calls('dispatch')[0].args[0], override)
      assert.equal(h.calls('dispatch')[0].args[1], options)
      assert.deepEqual(h.errors, [])
    }
    const other = r13Fixture()
    assert.equal(other.callback('onDispatch')('/cad-read'), 'dispatched')
    assert.deepEqual(other.errors, [])
  })

  it('R13F-12 confirmation refuses project Solar at entry and after catalog loading', async () => {
    for (const retained of [false, true]) {
      const h = r13Fixture({ project: !retained })
      const intent = r13Intent(h, retained ? { ...h.standalone, projectId: 'project-1' } : h.standalone)
      await h.callback('onConfirmCatalogRun')(intent, h.tool, h.params)
      r13Refused(h)
      assert.equal(h.env.runIntentStateRef.current.pending, null)
      assert.deepEqual(h.cleanup, [{ name: 'route', args: [{ outcome: 'invalidated' }] }, { name: 'staging', args: [intent.intentId] }])
    }
    const h = r13Fixture({ project: false })
    const intent = r13Intent(h)
    const deferred = r13Deferred()
    h.env.getTools = (...args) => { h.work.push({ name: 'getTools', args }); return deferred.promise }
    h.env.createCatalogToolSnapshot = (...args) => { h.work.push({ name: 'snapshot', args }); return createCatalogToolSnapshot(...args) }
    const confirm = h.callback('onConfirmCatalogRun')
    const pending = confirm(intent, h.tool, h.params)
    assert.equal(h.calls('getTools').length, 1)
    h.env.projectModeRef.current = true
    deferred.resolve([h.tool])
    await pending
    r13Refused(h, ['getTools'])
    assert.equal(h.env.runIntentStateRef.current.pending, null)
    assert.deepEqual(h.cleanup, [{ name: 'route', args: [{ outcome: 'invalidated' }] }, { name: 'staging', args: [intent.intentId] }])
    const standalone = r13Fixture({ project: false })
    const standaloneIntent = r13Intent(standalone)
    await standalone.callback('onConfirmCatalogRun')(standaloneIntent, standalone.tool, standalone.params)
    assert.equal(standalone.calls('getTools').length, 1)
    assert.equal(standalone.calls('confirm').length, 1)
    assert.equal(standalone.calls('run').length, 1)
    assert.deepEqual(standalone.calls('run')[0].args[1], standalone.params)
    assert.deepEqual(standalone.errors, [])
  })

  it('R13F-13 execution refuses project Solar before legacy submission and refresh', async () => {
    for (const capabilities of [[], ['drawing.write']]) {
      for (const previewing of [false, true]) {
        for (const writeLocked of [false, true]) {
          const h = r13Fixture()
          Object.assign(h.env, { previewing, writeLocked })
          assert.equal(await h.callback('onRun')({ ...h.tool, capabilities }, h.params), null)
          r13Refused(h)
        }
      }
    }
    const retained = r13Fixture({ project: false })
    assert.equal(await retained.callback('onRun')(retained.tool, retained.params, { runContext: { projectId: 'project-1' } }), null)
    r13Refused(retained)
    const h = r13Fixture({ project: false })
    const deferred = r13Deferred()
    h.env.runJob = (...args) => {
      h.work.push({ name: 'job', args })
      args[0].execute({ onSubmit: () => {}, onStatus: () => {} })
      return deferred.promise
    }
    const run = h.callback('onRun')
    const pending = run(h.tool, h.params)
    const before = h.work.slice()
    assert.equal(h.calls('runToolAsync').length, 1)
    assert.equal(h.calls('capability').length, 1)
    h.env.projectModeRef.current = true
    deferred.resolve(h.envelope)
    assert.equal(await pending, null)
    assert.deepEqual(h.work, before, 'no additional work after settlement in project mode')
    r13Refused(h, [], before)
    const standalone = r13Fixture({ project: false })
    assert.equal(await standalone.callback('onRun')(standalone.tool, standalone.params, { intentConfirmed: true }), standalone.envelope)
    const submission = standalone.calls('runToolAsync')[0].args
    assert.equal(submission[0], standalone.tool)
    assert.equal(submission[1], standalone.params)
    assert.equal(submission[2], standalone.standalone.drawingId)
    assert.equal(submission[3].checkoutCapability, 'standalone-capability')
    assert.equal(standalone.calls('usage').length, 1)
    assert.equal(standalone.calls('checkoutRefresh').length, 1)
    assert.deepEqual(standalone.errors, [])
  })

  it('R13F-14a flow opening refuses project Solar before changing forms', () => {
    for (const name of [SOLAR_SETTINGS_TOOL_NAME, 'solar-homeruns']) {
      const h = r13Fixture()
      h.callback('onOpenSolarFlowStep')({ name })
      r13Refused(h)
      const standalone = r13Fixture({ project: false })
      const row = { name }
      const open = standalone.callback('onOpenSolarFlowStep')
      open(row)
      assert.deepEqual(standalone.work, name === SOLAR_SETTINGS_TOOL_NAME
        ? [{ name: 'editor', args: [null] }, { name: 'form', args: [row] }]
        : [{ name: 'form', args: [null] }, { name: 'editor', args: [row] }])
      const before = standalone.work.slice()
      standalone.env.projectModeRef.current = true
      open(row)
      assert.deepEqual(standalone.work, before)
      assert.deepEqual(standalone.errors, [projectSolarAppReason('project_unavailable')])
    }
  })

  it('R13F-14b flow submission refuses project Solar before retaining inputs', () => {
    const h = r13Fixture()
    const retained = new Map([['sentinel', { values: { kept: true } }]])
    h.env.solarFlowRetainedRef.current = new Proxy(retained, {
      get(target, key) { h.work.push({ name: 'retainedAccess', args: [key] }); const value = Reflect.get(target, key, target); return typeof value === 'function' ? value.bind(target) : value },
    })
    h.callback('onSubmitSolarFlowStep')(h.tool, h.params)
    r13Refused(h)
    assert.deepEqual([...retained.keys()], ['sentinel'])
    assert.equal(h.env.solarFlowRunRef.current, null)
    const standalone = r13Fixture({ project: false, context: { drawingId: 'standalone-drawing' } })
    standalone.callback('onSubmitSolarFlowStep')(standalone.tool, standalone.params)
    assert.equal(standalone.env.solarFlowRetainedRef.current.get(standalone.tool.name).values, standalone.params)
    assert.deepEqual(standalone.env.solarFlowRunRef.current, { intentId: 'standalone-intent', tool: standalone.tool.name, drawingId: 'standalone-drawing' })
    assert.deepEqual(standalone.calls('request')[0].args, [standalone.tool, standalone.params, 'Ribbon', 'ribbon', { complete: true }])
    assert.deepEqual(standalone.calls('pending')[0].args, [standalone.tool.name])
    assert.deepEqual(standalone.errors, [])
  })

  it('R13F-15a retained legacy ribbon opener refuses project Solar before setting the form', () => {
    const profile = r13One((node) => node.type === 'VariableDeclarator' && node.id.name === 'profileTabs')
    const binding = r13One((node) => node.type === 'ObjectProperty' && node.key.name === 'onOpenForm', profile.init.arguments[0])
    assert.equal(binding.value.type, 'Identifier')
    assert.equal(binding.value.name, 'onOpenSolarForm')
    assert.ok(profile.init.arguments[1].elements.some((node) => node.name === 'onOpenSolarForm'))
    const h = r13Fixture()
    r13Evaluate(binding.value, { onOpenSolarForm: h.callback('onOpenSolarForm') })(h.tool)
    r13Refused(h)
    const standalone = r13Fixture({ project: false })
    const open = r13Evaluate(binding.value, { onOpenSolarForm: standalone.callback('onOpenSolarForm') })
    open(standalone.tool)
    open(null)
    assert.deepEqual(standalone.calls('form').map((entry) => entry.args), [[standalone.tool], [null]])
    standalone.env.projectModeRef.current = true
    open(standalone.tool)
    assert.equal(standalone.calls('form').length, 2)
    assert.deepEqual(standalone.errors, [projectSolarAppReason('project_unavailable')])
  })

  it('R13F-16a last-run retry refuses project Solar before requesting', () => {
    const h = r13Fixture()
    h.callback('onRetry')()
    r13Refused(h)
    const standalone = r13Fixture({ project: false })
    const retry = standalone.callback('onRetry')
    retry()
    assert.deepEqual(standalone.calls('request')[0].args, [standalone.tool, standalone.params, null, 'catalog', { complete: true }])
    assert.equal(standalone.calls('request')[0].args[1], standalone.params)
    standalone.env.projectModeRef.current = true
    retry()
    assert.equal(standalone.calls('request').length, 1)
    assert.deepEqual(standalone.errors, [projectSolarAppReason('project_unavailable')])
  })

  it('R13F-16b failed-job retry refuses project Solar before catalog lookup', () => {
    for (const rows of [[], null]) {
      const h = r13Fixture({ rows })
      h.env.lastRunRef.current = null
      h.callback('onRetryJob')({ status: 'failed', tool: h.tool.name, job_id: 'other-job' })
      r13Refused(h)
    }
    const standalone = r13Fixture({ project: false })
    standalone.callback('onRetryJob')({ status: 'failed', tool: standalone.tool.name, job_id: 'job-1' })
    assert.deepEqual(standalone.calls('request')[0].args, [standalone.tool, standalone.params, null, 'catalog', { complete: true }])
    assert.deepEqual(standalone.errors, [])
    const absent = r13Fixture({ project: false, rows: [] })
    absent.env.lastRunRef.current = null
    absent.callback('onRetryJob')({ status: 'failed', tool: absent.tool.name })
    assert.deepEqual(absent.errors, [`${absent.tool.name} cannot be retried: it is no longer in the catalog.`])
    assert.equal(absent.calls('lookup').length, 1)
  })

  it('R13F-16c saved-run resume refuses project Solar before missing-row handling', async () => {
    for (const present of [true, false]) {
      const h = r13Fixture()
      h.env.preparePendingRun = (...args) => { h.work.push({ name: 'preparePending', args }); return Promise.resolve({ tool: present ? h.tool : null, pending: { tool: h.tool.name, params: h.params } }) }
      await h.callback('onResumePendingRun')()
      r13Refused(h)
      assert.equal(h.calls('preparePending').length, 0)
    }
    const h = r13Fixture({ project: false })
    const deferred = r13Deferred()
    h.env.preparePendingRun = (...args) => { h.work.push({ name: 'preparePending', args }); return deferred.promise }
    const pending = h.callback('onResumePendingRun')()
    h.env.projectModeRef.current = true
    deferred.resolve({ tool: null, pending: { tool: h.tool.name, params: h.params } })
    await pending
    r13Refused(h, ['preparePending'])
    const standalone = r13Fixture({ project: false })
    await standalone.callback('onResumePendingRun')()
    assert.deepEqual(standalone.calls('request')[0].args, [standalone.tool, standalone.params, null, 'catalog', { complete: true }])
    assert.deepEqual(standalone.errors, [])
    const failed = r13Fixture({ project: false })
    const kept = failed.env.lastRunRef.current
    failed.env.preparePendingRun = async () => { throw new Error('catalog unavailable') }
    await failed.callback('onResumePendingRun')()
    assert.equal(failed.env.lastRunRef.current, kept)
    assert.deepEqual(failed.errors, ['The saved run could not be prepared, so your inputs were kept.'])
    assert.deepEqual(failed.work, [])
    const blocked = r13Fixture()
    let prepares = 0
    blocked.env.preparePendingRun = async () => { prepares += 1; throw new Error('catalog unavailable') }
    await blocked.callback('onResumePendingRun')()
    assert.equal(prepares, 0)
    r13Refused(blocked)
    // A project-mode saved run whose state has not loaded is still refused
    // after preparation names its tool.
    const late = r13Fixture()
    late.env.pendingRun = null
    await late.callback('onResumePendingRun')()
    r13Refused(late, ['preparePending'])
    // A saved run for a tool that is not Solar is prepared and requested in project mode.
    const other = r13Fixture()
    const otherTool = { name: 'count-by-layer', capabilities: [], catalog_digest: 'catalog-2', params: {} }
    other.env.pendingRun = { tool: otherTool.name, params: other.params }
    other.env.preparePendingRun = (...args) => { other.work.push({ name: 'preparePending', args }); return Promise.resolve({ tool: otherTool, pending: { tool: otherTool.name, params: other.params } }) }
    await other.callback('onResumePendingRun')()
    assert.deepEqual(other.errors, [])
    assert.equal(other.calls('preparePending').length, 1)
    assert.deepEqual(other.calls('request')[0].args, [otherTool, other.params, null, 'catalog', { complete: true }])
  })

  it('R13F-17 combiner placement refuses project mode before catalog lookup', () => {
    const h = r13Fixture({ rows: [] })
    assert.equal(h.callback('onRunCombinerPlacement')(h.params), false)
    r13Refused(h)
    const row = { name: 'solar-combiners' }
    const standalone = r13Fixture({ project: false, rows: [row] })
    assert.equal(standalone.callback('onRunCombinerPlacement')(standalone.params), true)
    assert.deepEqual(standalone.calls('request')[0].args, [row, standalone.params, 'Ribbon', 'ribbon', { complete: true }])
    assert.deepEqual(standalone.errors, [])
    const absent = r13Fixture({ project: false, rows: [] })
    assert.equal(absent.callback('onRunCombinerPlacement')(absent.params), false)
    assert.deepEqual(absent.errors, ['Combiner placement is not in this catalog.'])
    assert.equal(absent.calls('request').length, 0)
  })

  it('R13F-18a agent attachment refuses project Solar and suppresses late checkpoints', async () => {
    const h = r13Fixture()
    assert.equal(await h.callback('onAttachAgentJob')('job-1', h.tool.name), null)
    r13Refused(h)
    const late = r13Fixture({ project: false })
    const deferred = r13Deferred()
    late.env.attachSharedJob = (...args) => { late.work.push({ name: 'attach', args }); return deferred.promise }
    const attach = late.callback('onAttachAgentJob')
    const pending = attach('job-1', late.tool.name)
    const before = late.work.slice()
    late.env.projectModeRef.current = true
    deferred.resolve(late.envelope)
    assert.equal(await pending, null)
    assert.deepEqual(late.work, before)
    r13Refused(late, ['track', 'selectedTool', 'attach'])
    const standalone = r13Fixture({ project: false })
    assert.equal(await standalone.callback('onAttachAgentJob')('job-1', standalone.tool.name), standalone.envelope)
    assert.deepEqual(standalone.calls('attach')[0].args, ['job-1', { toolName: standalone.tool.name, persist: true }])
    assert.equal(standalone.calls('toast').length, 1)
    assert.equal(standalone.calls('toast')[0].args[0].text, 'Checkpoint saved')
    assert.deepEqual(standalone.errors, [])
    // An agent link with no tool name, or a wrong one, is refused once the
    // envelope names a project Solar tool. The link is attached by then,
    // exactly as for a project switch during an attachment.
    const solarEnvelope = (fixture) => ({ ...fixture.envelope, tool: fixture.tool.name })
    for (const given of [null, undefined, '', 'count-by-layer']) {
      const unnamed = r13Fixture()
      unnamed.env.attachSharedJob = (...args) => { unnamed.work.push({ name: 'attach', args }); return Promise.resolve(solarEnvelope(unnamed)) }
      assert.equal(await unnamed.callback('onAttachAgentJob')('solar-job-1', given), null, String(given))
      r13Refused(unnamed, ['track', 'selectedTool', 'attach'])
      assert.deepEqual(unnamed.calls('attach')[0].args, ['solar-job-1', { toolName: given || 'job', persist: true }])
      assert.equal(unnamed.calls('toast').length, 0)
    }
    const switched = r13Fixture({ project: false })
    const later = r13Deferred()
    switched.env.attachSharedJob = (...args) => { switched.work.push({ name: 'attach', args }); return later.promise }
    const linking = switched.callback('onAttachAgentJob')('solar-job-1', null)
    switched.env.projectModeRef.current = true
    later.resolve(solarEnvelope(switched))
    assert.equal(await linking, null)
    r13Refused(switched, ['track', 'selectedTool', 'attach'])
    // A project job that is not Solar, and a standalone Solar job, still attach.
    for (const project of [true, false]) {
      const kept = r13Fixture({ project })
      const envelope = project ? { ...kept.envelope, tool: 'count-by-layer' } : solarEnvelope(kept)
      kept.env.attachSharedJob = (...args) => { kept.work.push({ name: 'attach', args }); return Promise.resolve(envelope) }
      assert.equal(await kept.callback('onAttachAgentJob')('job-2', null), envelope)
      assert.deepEqual(kept.errors, [])
      assert.equal(kept.calls('toast').length, 1)
    }
  })
})

describe('project checkout toolbar row', () => {
  it('keeps the project group styled, with a full-text status title and toolbar buttons', () => {
    const controls = r13One((node) => node.type === 'FunctionDeclaration' && node.id.name === 'ProjectSolarCheckoutControls')
    const root = controls.body.body.find((node) => node.type === 'ReturnStatement').argument
    assert.equal(r13Text(root.callee), 'React.createElement')
    assert.equal(root.arguments[0].value, 'div')
    const prop = (element, name) => element.arguments[1].properties.find((node) => (node.key.name ?? node.key.value) === name)?.value
    assert.equal(prop(root, 'role').value, 'group')
    assert.equal(prop(root, 'aria-label').value, 'Project checkout')
    assert.equal(prop(root, 'className').value, 'checkout-controls project-checkout')
    const [status, ...children] = root.arguments.slice(2)
    // The Take over button renders only for a live lease this tab cannot prove.
    const buttons = children.map((child) => {
      if (child.type !== 'LogicalExpression') return child
      assert.equal(child.operator, '&&')
      assert.equal(r13Text(child.left), 'checkout.canTakeOver')
      return child.right
    })
    assert.equal(status.arguments[0].value, 'p')
    assert.equal(prop(status, 'role').value, 'status')
    assert.equal(r13Text(prop(status, 'title')), r13Text(status.arguments[2]))
    assert.equal(r13Text(prop(status, 'title')), 'projectSolarAppReason(checkout.reason)')
    assert.deepEqual(buttons.map((button) => button.arguments[2].value), ['Take', 'Take over', 'Release', 'Retry'])
    for (const button of buttons) {
      assert.equal(button.arguments[0].value, 'button')
      assert.equal(prop(button, 'className').value, 'btn ghost')
    }
  })

  it('keeps the project-open CAD and Solar checkout row compact and ellipsizes its status', () => {
    const readCss = (path) => readFileSync(new URL(path, import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
    const css = readCss('./site/cockpit.css')
    const scope = '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"]) .viewer-toolbar .project-checkout'
    const rule = (selector) => {
      const blocks = css.split(selector + ' {')
      assert.equal(blocks.length, 2, selector + ' has one scoped rule')
      return blocks[1].split('}')[0]
    }
    const group = rule(scope)
    for (const declaration of ['display: inline-flex', 'align-items: center', 'gap: 4px', 'flex-wrap: nowrap', 'min-width: 0', 'flex: 0 1 auto']) {
      assert.ok(group.includes(declaration + ';'), declaration)
    }
    const status = rule(scope + ' p[role="status"]')
    for (const declaration of ['margin: 0', 'min-width: 0', 'white-space: nowrap', 'overflow: hidden', 'text-overflow: ellipsis', 'max-width: min(560px, 42vw)', 'font: 400 var(--leaf-size-caption)/20px var(--ck-font)']) {
      assert.ok(status.includes(declaration + ';'), declaration)
    }
    assert.match(readCss('./styles.css'), /\.checkout-controls\s*>\s*p\s*\{\s*margin:\s*0;\s*\}/)
  })
})

describe('R13F project Solar catalog attachment', () => {
  const tree = parseJs(appSource, { sourceType: 'module', plugins: ['jsx'] })
  const find = (predicate) => {
    const found = []
    csuWalk(tree, (node) => { if (predicate(node)) found.push(node) })
    return found
  }
  const calls = (name) => find((node) => node.type === 'CallExpression' && node.callee.type === 'Identifier' && node.callee.name === name)
  const source = (node) => appSource.slice(node.start, node.end)

  it('R13F-01 App owns one project scope before the catalog and admits checkout controls and workspace', () => {
    const owner = calls('useProjectSolarScope')
    assert.equal(owner.length, 1)
    assert.equal(calls('createCatalogRunContext').length, 1)
    assert.equal(find((node) => node.type === 'VariableDeclarator' && node.id.name === 'catalogRunContextRef').length, 1)
    const catalog = calls('useCatalogController')
    assert.equal(catalog.length, 1)
    assert.ok(calls('createCatalogRunContext')[0].start < owner[0].start && owner[0].start < catalog[0].start)
    assert.equal(source(owner[0].arguments[1]), '{ createClient: createProjectSolarScopeClient }')
    assert.equal(calls('createProjectSolarScopeClient').length, 0, 'only the scope hook invokes the factory')
    assert.equal(calls('createProjectSolarClient').length, 1)
    const controls = find((node) => node.type === 'FunctionDeclaration' && node.id.name === 'ProjectSolarCheckoutControls')
    assert.equal(controls.length, 1)
    const projectCheckout = calls('useProjectCheckoutController')
    assert.equal(projectCheckout.length, 1)
    assert.ok(projectCheckout[0].start > controls[0].body.start && projectCheckout[0].end < controls[0].body.end)
    const services = find((node) => node.type === 'VariableDeclarator' && node.id.name === 'catalogServices')[0]
    assert.match(source(services), /get projectSolarClient\(\) \{ return projectSolarClientRef\.current \}/)
    const intents = find((node) => node.type === 'VariableDeclarator' && node.id.name === 'PROJECT_SOLAR_INTENTS')[0]
    assert.equal(source(intents.init), 'Object.freeze([])')
    const imports = find((node) => node.type === 'ImportDeclaration').map((node) => node.source.value)
    assert.ok(!imports.some((path) => /ProjectSolarReadPanel|useProjectRunController/.test(path)))
    const model = r13One(node => node.type === 'ImportDeclaration' && node.source.value === './solar/solarProjectDrawingModel.js')
    assert.deepEqual(model.specifiers.map(node => [node.imported.name, node.local.name]), [
      ['focusProjectSolarStrings', 'focusProjectSolarStrings'],
      ['projectSolarDrawingView', 'projectSolarDrawingView'],
    ])
    const checkoutImports = find((node) => node.type === 'ImportDeclaration'
      && (/useProjectCheckoutController/.test(node.source.value)
        || node.specifiers.some((specifier) => specifier.local.name === 'useProjectCheckoutController')))
    assert.equal(checkoutImports.length, 1)
    assert.equal(checkoutImports[0].source.value, './controllers/useProjectCheckoutController.js')
    assert.equal(checkoutImports[0].specifiers.length, 1)
    assert.equal(checkoutImports[0].specifiers[0].type, 'ImportSpecifier')
    assert.equal(checkoutImports[0].specifiers[0].imported.name, 'useProjectCheckoutController')
    assert.equal(checkoutImports[0].specifiers[0].local.name, 'useProjectCheckoutController')
    const mounts = find((node) => node.type === 'JSXOpeningElement').map((node) => source(node.name))
    assert.equal(mounts.filter((name) => name === 'ProjectSolarCheckoutControls').length, 1)
    assert.ok(!mounts.some((name) => !['ProjectSolarCheckoutControls', 'ProjectSolarWorkspace'].includes(name) && /ProjectSolar|ProjectRun|ProjectCheckout/.test(name)))
    const helper = find((node) => node.type === 'VariableDeclarator' && node.id.name === 'refuseProjectSolar')
    assert.equal(helper.length, 1)
    assert.equal(helper[0].init.callee.name, 'useCallback')
    assert.equal(source(helper[0].init.arguments[1]), '[]')
    const expectedSites = {
      armDecision: 1,
      onRequestCatalogRun: 1, onRun: 2, onConfirmCatalogRun: 2,
      onRetry: 1, onRetryJob: 1, onOpenSolarFlowStep: 1, onOpenSolarForm: 1,
      onRunCombinerPlacement: 1, onSubmitSolarFlowStep: 1, onResumePendingRun: 2,
      onAttachAgentJob: 3, onDispatch: 1,
    }
    const refusalCalls = calls('refuseProjectSolar')
    for (const [name, count] of Object.entries(expectedSites)) {
      const callback = formBHookNode(appSource, name)
      assert.equal(refusalCalls.filter((node) => node.start > callback.start && node.end < callback.end).length, count, name)
    }
    const job = calls('useJobController')[0]
    assert.equal(refusalCalls.filter((node) => node.start > job.start && node.end < job.end).length, 0)
    for (const name of ['getCheckoutCapability', 'onDrawingVersionChanged']) {
      const callback = r13WorkspaceProp(name)
      assert.equal(refusalCalls.filter((node) => node.start > callback.start && node.end < callback.end).length, 1, name)
    }
    // Re-pinned 2026-10-25 for the solar edge acceptance wiring (SolarWorkspaceTools onStageSolarEdgeAccept, PR #2295).
    assert.equal(refusalCalls.length, 21, 'existing ingresses plus the two Solar workspace props')
  })

  it('R13F-06 catalog context branches on project mode and explicitly restores standalone scope', () => {
    const effects = calls('useEffect')
    const contextEffect = effects.find((node) => source(node.arguments[0]).includes('...(ENV_SOLAR_SETTINGS_FORM ? solarSettingsScope({'))
    const familiesEffect = effects.find((node) => source(node.arguments[0]).includes('setSolarFlowFamiliesDrawingId(scope.drawingId ?? null)'))
    assert.ok(contextEffect && familiesEffect)
    // The effect exists exactly once and runs: it is a top-level statement of
    // the block that declares the catalog hook, never duplicated, guarded by
    // an expression, or nested inside a branch.
    assert.equal(effects.filter((node) => source(node.arguments[0]).includes('...(ENV_SOLAR_SETTINGS_FORM ? solarSettingsScope({')).length, 1)
    const catalogBlocks = find((node) => node.type === 'BlockStatement'
      && node.body.some((stmt) => stmt.type === 'ExpressionStatement' && stmt.expression === contextEffect)
      && node.body.some((stmt) => stmt.type === 'VariableDeclaration' && stmt.declarations.some((decl) =>
        decl.init && decl.init.type === 'CallExpression' && decl.init.callee.type === 'Identifier'
        && decl.init.callee.name === 'useCatalogController')))
    assert.equal(catalogBlocks.length, 1, 'the context effect is a statement beside the catalog hook')
    for (const name of ['projectMode', 'projectSolar.ready', 'projectSolar.scope.binding', 'projectSolar.scope.authorityKey']) {
      assert.ok(source(contextEffect.arguments[1]).includes(name), 'context dependency ' + name)
    }
    assert.ok(source(familiesEffect.arguments[1]).includes('projectMode'))
    const invoke = (effect, inputs) => Function(...Object.keys(inputs), 'return (' + source(effect.arguments[0]) + ')()')(...Object.values(inputs))
    const intents = Object.freeze([])
    const binding = { drawing_id: 'canonical-artifact', input_version_id: 'canonical-version' }
    for (const enabled of [true, false]) {
      for (const profile of ['solar', 'cad']) {
        for (const ready of [true, false]) {
          const writes = []
          const families = []
          const inputs = { projectMode: true, projectSolar: { ready, scope: { binding, authorityKey: 'authority' } },
            catalogDiscovery: null,
            PROJECT_SOLAR_INTENTS: intents, ENV_SOLAR_SETTINGS_FORM: enabled, ENV_SOLAR_FLOW_RAIL: enabled,
            mock: false, surfaceSlots: { toolbar: { profile } }, catalogRunContext: null, solarSettingsScope,
            catalogController: { setContext: (context) => writes.push(context) },
            setSolarFlowFamiliesDrawingId: (id) => families.push(id) }
          invoke(contextEffect, inputs)
          invoke(familiesEffect, inputs)
          assert.deepEqual(writes, [{ solarBinding: ready ? binding : null, authorityKey: ready ? 'authority' : null, projectIntents: intents,
            catalogDiscovery: null, drawingId: null, drawing_id: null, drawingVersion: null, drawing_version: null }])
          assert.deepEqual(families, [null])
        }
        for (const mock of [true, false]) {
          const writes = []
          const families = []
          const context = { drawingId: 'standalone', drawingVersion: 7, projectId: null }
          const inputs = { projectMode: false, projectSolar: { ready: false, scope: {} }, PROJECT_SOLAR_INTENTS: intents,
            ENV_SOLAR_SETTINGS_FORM: enabled, ENV_SOLAR_FLOW_RAIL: true, mock,
            surfaceSlots: { toolbar: { profile } }, catalogRunContext: context, solarSettingsScope,
            catalogController: { setContext: (value) => writes.push(value) }, setSolarFlowFamiliesDrawingId: (id) => families.push(id) }
          invoke(contextEffect, inputs)
          invoke(familiesEffect, inputs)
          assert.equal(writes.length, 1)
          const expected = solarSettingsScope({ enabled, mock, profile, context })
          assert.deepEqual(writes[0], { solarBinding: undefined, authorityKey: undefined, catalogDiscovery: null, projectIntents: undefined, ...(enabled ? expected : {}) })
          assert.ok(Object.hasOwn(writes[0], 'solarBinding'))
          assert.deepEqual(families, [expected.drawingId ?? null])
        }
      }
    }
  })
})

describe('A1b-2 stored Solar graph wiring', () => {
  const tree = parseJs(appSource, { sourceType: 'module', plugins: ['jsx'] })
  const viewerSource = readFileSync(new URL('./components/Viewer.jsx', import.meta.url), 'utf8')
  const viewerTree = parseJs(viewerSource, { sourceType: 'module', plugins: ['jsx'] })
  const nodes = (root, predicate) => {
    const found = []
    csuWalk(root, node => { if (predicate(node)) found.push(node) })
    return found
  }
  const calls = nodes(tree, node => node.type === 'CallExpression'
    && node.callee.type === 'Identifier' && node.callee.name === 'useSolarGraphOverlay')
  const text = (node, source = appSource) => source.slice(node.start, node.end)
  const property = name => calls[0].arguments[0].properties.find(prop => csuKey(prop) === name)?.value
  const overlaySource = readFileSync(new URL('./solar/solarGraphOverlay.js', import.meta.url), 'utf8')
  const canvasNode = nodes(parseJs(overlaySource, { sourceType: 'module' }), node =>
    node.type === 'FunctionDeclaration' && node.id?.name === 'solarOverlayCanvasIntake')[0]
  const canvasIntake = Function(overlaySource.slice(canvasNode.start, canvasNode.end)
    + '; return solarOverlayCanvasIntake')()
  const evaluate = (node, scope) => Function(...Object.keys(scope), 'return (' + text(node) + ')')(...Object.values(scope))
  const defaults = () => ({
    studioGround: true, drafting: true, surfaceSlots: { toolbar: { profile: 'solar' } },
    shown: { source: 'shown' }, intake: { source: 'original' }, drawingIntake: { source: 'displayed' },
    consoleDrawingKey: 'console:D', isScopeCurrent: () => true,
    drawingLoad: { state: 'seated', drawingId: 'D' }, REQUESTED_DRAWING_ID: 'D',
    refreshFail: null, unreadableHead: null, activeIntake: { source: 'engine' },
    viewerOverride: null, SOLAR_STARTER_EMPTY_INTAKE: { source: 'starter' },
    solarOverlayCanvasIntake: canvasIntake,
    engineDocument: { documentId: 'D-v1.dxf', documentOrigin: 'head', committedVersion: 7 },
    engineDirty: false, drawing: { activeVersion: 7 },
  })
  const viewer = () => {
    const found = nodes(tree, node => node.type === 'JSXElement' && node.openingElement.name.name === 'Viewer')
    assert.equal(found.length, 1)
    return found[0]
  }
  const propExpression = (element, name) => element.openingElement.attributes
    .find(attr => attr.type === 'JSXAttribute' && attr.name.name === name)?.value?.expression

  it('A1B2-W01 adapter uses the ten live inputs unconditionally', () => {
    assert.equal(calls.length, 1)
    const call = calls[0]
    const declaration = nodes(tree, node => node.type === 'VariableDeclarator' && node.init === call)[0]
    assert.equal(declaration?.id.type, 'ObjectPattern')
    const block = nodes(tree, node => node.type === 'BlockStatement'
      && node.body.some(statement => statement.type === 'VariableDeclaration' && statement.declarations.includes(declaration)))[0]
    assert.ok(block, 'the hook is a direct declaration in the component body')
    assert.ok(block.body.some(statement => statement.type === 'ReturnStatement'), 'not a nested callback')
    const properties = call.arguments[0].properties
    assert.deepEqual(properties.map(csuKey), ['enabled', 'shown', 'drawingKey', 'sceneCurrent',
      'refreshPending', 'activeIntake', 'engineDocument', 'engineDirty', 'activeVersion', 'requestedDrawingId'])
    const scope = { ...defaults(), projectMode: false }, result = evaluate(call.arguments[0], scope)
    assert.equal(result.shown, scope.shown)
    assert.equal(result.activeIntake, scope.intake)
    assert.equal(result.engineDocument, scope.engineDocument)
    assert.equal(result.drawingKey, scope.consoleDrawingKey)
    assert.equal(result.activeVersion, 7)
    assert.equal(result.engineDirty, false)
    assert.equal(result.enabled, true)
    assert.equal(evaluate(call.arguments[0], { ...scope, projectMode: true }).enabled, false)
    const version = { sentinel: 'uncoerced version' }
    const normalized = evaluate(call.arguments[0], { ...scope, shown: undefined, activeIntake: undefined,
      engineDocument: undefined, REQUESTED_DRAWING_ID: undefined, drawing: { activeVersion: version } })
    assert.equal(normalized.shown, null)
    assert.equal(normalized.activeIntake, scope.intake)
    assert.equal(normalized.engineDocument, null)
    assert.equal(normalized.requestedDrawingId, null)
    assert.equal(normalized.activeVersion, version)
    const index = block.body.findIndex(statement => statement.type === 'VariableDeclaration' && statement.declarations.includes(declaration))
    assert.ok(text(block.body[index - 1]).includes('const drafting = surfaceSlots.chrome.cockpit'))
    assert.ok(text(block.body.slice(index + 1).find(statement => statement.type === 'VariableDeclaration'
      && statement.declarations.some(item => item.id.name === 'solarOverlayStatus'))).includes('solarOverlayStatusOf(solarOverlayReason)'))
  })

  it('A1B2-W02 current scene requires matching seated scope', () => {
    const scope = defaults()
    assert.equal(evaluate(property('sceneCurrent'), scope), true)
    for (const state of ['pending', 'absent', 'failed', 'idle'])
      assert.equal(evaluate(property('sceneCurrent'), { ...scope, drawingLoad: { state, drawingId: 'D' } }), false)
    assert.equal(evaluate(property('sceneCurrent'), { ...scope, drawingLoad: { state: 'seated', drawingId: 'old' } }), false)
    assert.equal(evaluate(property('sceneCurrent'), { ...scope, isScopeCurrent: () => false }), false)
  })

  it('A1B2-W03 refresh includes every unreadable head', () => {
    const scope = defaults()
    assert.equal(evaluate(property('refreshPending'), scope), false)
    for (const unreadableHead of [{ pending: false }, { pending: true }, {}])
      assert.equal(evaluate(property('refreshPending'), { ...scope, unreadableHead }), true)
    assert.equal(evaluate(property('refreshPending'), { ...scope, refreshFail: {} }), true)
  })

  it('A1B2-W04 Viewer binding preserves independent results', () => {
    const element = viewer(), solarOverlay = {}, overlay = { highlight_handles: [], markers: [], polylines: [] }
    const scope = { projectMode: false, solarOverlay, overlay, consoleDrawingKey: 'console:D' }
    assert.equal(evaluate(propExpression(element, 'solarOverlay'), scope), solarOverlay)
    assert.equal(evaluate(propExpression(element, 'drawingKey'), scope), scope.consoleDrawingKey)
    assert.equal(evaluate(propExpression(element, 'highlightHandles'), scope), overlay.highlight_handles)
    assert.equal(evaluate(propExpression(element, 'markers'), scope), overlay.markers)
    assert.equal(evaluate(propExpression(element, 'overlayPolylines'), scope), overlay.polylines)
    assert.equal(text(propExpression(element, 'intake').alternate), 'intake ?? SOLAR_STARTER_EMPTY_INTAKE')
    assert.equal(text(propExpression(element, 'ref').alternate), 'intake ? viewerRef : solarStarterViewerRef')
    assert.equal(text(propExpression(element, 'onIntakeOverride')), 'onViewerIntakeOverride')
    const projectDrawing = { intake: {}, drawingKey: 'project:canonical', overlay: {} }
    const projectStringFocusView = { overlay: {} }
    const project = { ...scope, projectMode: true, projectDrawing, projectStringFocusView }
    for (const [prop, field] of [['intake', 'intake'], ['drawingKey', 'drawingKey'], ['key', 'drawingKey']])
      assert.equal(evaluate(propExpression(element, prop), project), projectDrawing[field])
    assert.equal(evaluate(propExpression(element, 'solarOverlay'), project), projectStringFocusView.overlay)
    for (const prop of ['highlightHandles', 'markers', 'overlayPolylines', 'stringRoutes'])
      assert.equal(evaluate(propExpression(element, prop), project), undefined)
    assert.equal(evaluate(propExpression(element, 'pendingEdit'), project), null)
    assert.equal(evaluate(propExpression(element, 'key'), scope), 'standalone')
  })

  it('A1B2-W05 status executes the production helper and JSX in both seats', () => {
    const helper = nodes(tree, node => node.type === 'FunctionDeclaration' && node.id?.name === 'solarOverlayStatusOf')
    assert.equal(helper.length, 1)
    const reasonsSource = readFileSync(new URL('./solar/useSolarGraphOverlay.js', import.meta.url), 'utf8')
    const reasonsTree = parseJs(reasonsSource, { sourceType: 'module' })
    const reasonsNode = nodes(reasonsTree, node => node.type === 'VariableDeclarator'
      && node.id.name === 'SOLAR_OVERLAY_REASONS')[0]
    const reasons = Function('return (' + reasonsSource.slice(reasonsNode.init.start, reasonsNode.init.end) + ')')()
    const statusOf = Function('SOLAR_OVERLAY_REASONS', text(helper[0]) + '; return solarOverlayStatusOf')(reasons)
    const declaration = nodes(tree, node => node.type === 'VariableDeclarator' && node.id.name === 'solarOverlayStatus')[0]
    const statusNodes = nodes(tree, node => node.type === 'JSXElement'
      && node.openingElement.attributes.some(attr => attr.name?.name === 'data-testid'
        && attr.value?.value === 'solar-graph-overlay-status'))
    assert.equal(statusNodes.length, 1)
    const seat = nodes(tree, node => node.type === 'JSXElement' && node.openingElement.name.name === 'SolarFlowSeat')[0]
    assert.ok(seat.start < statusNodes[0].start && statusNodes[0].end < seat.end)
    const container = seat.children.find(child => child.type === 'JSXExpressionContainer'
      && child.expression.start <= statusNodes[0].start && child.expression.end >= statusNodes[0].end)
    assert.ok(container)
    const jsxCode = esbuild.transformSync('(' + text(container.expression) + ')',
      { loader: 'jsx', jsxFactory: 'h' }).code
    const h = (type, props, ...children) => ({ type, props: props || {}, children })
    const renderStatus = Function('h', 'solarOverlayStatus', 'return ' + jsxCode)
    const seatSource = readFileSync(new URL('./solar/SolarFlowSeat.jsx', import.meta.url), 'utf8')
    const seatTree = parseJs(seatSource, { sourceType: 'module', plugins: ['jsx'] })
    // Evaluate all production helpers and provide the component's React imports;
    // the seat now owns ribbon reveal state as well as its manual toggle.
    const seatFunctions = nodes(seatTree, node => node.type === 'FunctionDeclaration')
    const seatCode = esbuild.transformSync(seatFunctions.map(node => seatSource.slice(node.start, node.end)).join('\n'),
      { loader: 'jsx', jsxFactory: 'h' }).code
    const Seat = Function('h', ...Object.keys(React), seatCode + '; return SolarFlowSeat')(React.createElement, ...Object.values(React))
    for (const [reason, expected] of [
      ['invalid_graph', reasons.invalid_graph], ['invalid_scale', reasons.invalid_scale],
      ['overlay_limit', reasons.overlay_limit], ['drawing_mismatch', reasons.drawing_mismatch],
    ]) {
      const status = evaluate(declaration.init, { projectMode: false, solarOverlayStatusOf: statusOf, solarOverlayReason: reason })
      assert.equal(status, expected)
      const rendered = renderStatus(h, status)
      assert.equal(rendered.type, 'p')
      assert.deepEqual(rendered.props, { role: 'status', 'aria-live': 'polite', 'aria-atomic': 'true',
        className: 'solar-workspace-announce', 'data-testid': 'solar-graph-overlay-status' })
      assert.equal(rendered.children.join(''), status)
      const child = React.createElement('p', rendered.props, status)
      const plain = renderToStaticMarkup(child)
      assert.equal(renderToStaticMarkup(React.createElement(Seat, { seated: false }, child)), plain)
      const seated = renderToStaticMarkup(React.createElement(Seat, { seated: true }, child))
      assert.ok(seated.includes(plain))
      assert.match(seated, /aria-expanded="false"/)
      assert.match(seated, /data-expanded="false"/)
      assert.match(seated, /Solar flow tools/)
      assert.match(seated, /class="solar-flow-seat-content"/)
    }
    const projectStatus = (reason, unavailable, projectSolarRefusal = null) => evaluate(declaration.init, {
      projectMode: true, projectSolarRefusal, projectDrawing: { reason },
      projectStringFocusView: { unavailable }, solarOverlayStatusOf: statusOf,
    })
    for (const [reason, expected] of [['INVALID_SCALE', reasons.invalid_scale], ['OVERLAY_LIMIT', reasons.overlay_limit],
      ['GRAPH_PAIR_INVALID', reasons.invalid_graph], ['GRAPH_UNREADABLE', reasons.invalid_graph],
      ['INVALID_GRAPH', reasons.invalid_graph], ['GRAPHLESS', null], ['SCENE_PENDING', null]]) {
      assert.equal(projectStatus(reason, false), expected)
    }
    assert.equal(projectStatus(null, true), 'Selected string panel geometry is unavailable for this drawing.')
    assert.equal(projectStatus('SCENE_PENDING', true), null)
    assert.equal(projectStatus('INVALID_SCALE', true), reasons.invalid_scale)
    assert.equal(projectStatus(null, true, { reason: 'Project unavailable' }), 'Project unavailable')
    for (const reason of ['refresh_pending', null, undefined, 'unknown', 'constructor', 'toString']) {
      assert.equal(statusOf(reason), null)
      assert.equal(renderStatus(h, statusOf(reason)), null)
    }
    assert.ok(appSource.includes('{unreadableHead && unreadableHead.pending && ('))
    assert.ok(appSource.includes('{unreadableHead && !unreadableHead.pending && ('))
    assert.ok(appSource.includes('{refreshFail && ('))
  })

  it('A1B2-W06 lifetime captures scene and layer ownership', () => {
    const imports = nodes(viewerTree, node => node.type === 'ImportDeclaration'
      && node.source.value === '../solar/solarGraphOverlayLayer.js')
    assert.equal(imports.length, 1)
    const effects = nodes(viewerTree, node => node.type === 'CallExpression' && node.callee.name === 'useEffect')
    const solar = effects.find(effect => nodes(effect.arguments[0], node => node.type === 'CallExpression'
      && node.callee.name === 'buildSolarGraphOverlayLayer').length)
    assert.ok(solar)
    const visibleOverlay = nodes(viewerTree, node => node.type === 'VariableDeclarator'
      && node.id.name === 'visibleSolarOverlay')[0]?.init
    assert.equal(visibleOverlay?.callee?.name, 'useMemo')
    assert.equal(text(visibleOverlay.arguments[1], viewerSource),
      '[overlayLines, overlayIntake, overlayDrawingKey, overlayGraphRev, overlayGraphSha256, activeIntake, sceneDrawingKey]')
    assert.equal(text(solar.arguments[1], viewerSource), '[visibleSolarOverlay, buildTick]')
    const body = text(solar.arguments[0], viewerSource)
    assert.ok(body.includes('s.intake !== visibleSolarOverlay.intake'))
    assert.ok(body.includes('s.drawingKey !== visibleSolarOverlay.drawingKey'))
    assert.ok(body.includes('!s || !visibleSolarOverlay'))
    assert.ok(body.includes('s.solarOverlay = visibleSolarOverlay'))
    assert.ok(body.includes('if (!visibleSolarOverlay.polylines.length)'))
    assert.ok(body.includes('s.solarGroup.add(layer.group)'))
    assert.ok(body.includes('layer.dispose()'))
    assert.match(body, /if \(s\.solarLayer === layer\) \{\s*s\.solarLayer = null\s*s\.solarOverlay = null\s*\}/)
    assert.ok(!body.slice(body.indexOf('return () =>')).includes('stateRef.current'))
    const build = effects.find(effect => text(effect.arguments[0], viewerSource).includes('new THREE.WebGLRenderer'))
    const buildBody = text(build.arguments[0], viewerSource)
    assert.ok(buildBody.includes('const solarGroup = new THREE.Group(); root.add(solarGroup)'))
    assert.ok(buildBody.includes('const sceneState ='))
    assert.ok(buildBody.includes('solarGroup, solarLayer: null'))
    const disposeAt = buildBody.indexOf('sceneState.solarLayer?.dispose()')
    const clearAt = buildBody.indexOf('sceneState.solarLayer = null')
    const traverseAt = buildBody.indexOf('scene.traverse((o)')
    assert.ok(disposeAt >= 0, 'the scene owner disposes its Solar layer')
    assert.ok(clearAt >= 0, 'the scene owner clears its Solar layer')
    assert.ok(traverseAt >= 0, 'the generic disposal traversal exists')
    assert.ok(disposeAt < traverseAt)
    assert.ok(clearAt < traverseAt)
    assert.ok(buildBody.includes('if (stateRef.current === sceneState) stateRef.current = null'))
  })

  it('A1B2-W07 source ownership uses shown and committed seating', () => {
    assert.equal(text(property('shown')), 'shown ?? null')
    assert.equal(text(property('activeVersion')), 'drawing.activeVersion')
    assert.equal(text(property('activeIntake')),
      'solarOverlayCanvasIntake(viewerOverride, intake ?? SOLAR_STARTER_EMPTY_INTAKE)')
    assert.equal(text(property('activeIntake').arguments[1]), text(propExpression(viewer(), 'intake').alternate))
    const completed = nodes(tree, node => node.type === 'JSXAttribute' && node.name.name === 'onDrawingVersionChanged')
    assert.ok(completed.length > 0)
    const workspaces = nodes(tree, node => node.type === 'JSXElement'
      && node.openingElement.name.name === 'SolarWorkspaceTools')
    assert.equal(workspaces.length, 1)
    const attribute = workspaces[0].openingElement.attributes.find(
      node => node.type === 'JSXAttribute'
        && node.name.name === 'onDrawingVersionChanged')
    assert.ok(attribute)
    assert.equal(completed.length, 1)
    assert.equal(completed[0], attribute)

    const forwarding = attribute.value.expression
    assert.equal(forwarding.type, 'ArrowFunctionExpression')
    assert.equal(forwarding.params.length, 1)
    assert.equal(forwarding.params[0].type, 'RestElement')
    assert.equal(forwarding.params[0].argument.name, 'args')
    assert.equal(forwarding.body.type, 'BlockStatement')
    assert.equal(forwarding.body.body.length, 2)
    assert.equal(text(forwarding.body.body[0]),
      'if (refuseProjectSolar(SOLAR_SETTINGS_TOOL_NAME)) return false')
    assert.equal(text(forwarding.body.body[1]),
      'return seatCompletedVersion(...args)')
    const providers = nodes(tree, node => node.type === 'JSXElement'
      && node.openingElement.attributes.some(attr => attr.name?.name === 'onDocumentChange'))
    assert.ok(providers.some(provider => text(propExpression(provider, 'onDocumentChange')) === 'setEngineDocument'
      && text(propExpression(provider, 'onDirtyChange')) === 'onEngineDirtyChange'))
    assert.ok(appSource.includes('setActiveIntake(intake)'))
    assert.ok(appSource.includes('setActiveIntake(null)'))
  })

  it('A1B2-W08 no extra renderer or drawing fetch is introduced', () => {
    const builds = nodes(viewerTree, node => node.type === 'NewExpression'
      && node.callee.type === 'MemberExpression' && node.callee.property.name === 'WebGLRenderer')
    // One conditional, two spellings (transparent or opaque): both sit in the one scene-build effect.
    assert.equal(builds.length, 2)
    const effects = nodes(viewerTree, node => node.type === 'CallExpression' && node.callee.name === 'useEffect')
    const build = effects.find(effect => effect.start <= builds[0].start && effect.end >= builds[0].end)
    assert.ok(build && builds.every(made => build.start <= made.start && build.end >= made.end))
    assert.equal(text(build.arguments[1], viewerSource),
      '[activeIntake, paletteRevision === undefined ? colorForLayer : null, background, panelSculpture, sceneDrawingKey]')
    assert.ok(viewerSource.includes('solarOverlay = null'))
    const stageSource = readFileSync(new URL('./site/StageLayer.jsx', import.meta.url), 'utf8')
    const stageTree = parseJs(stageSource, { sourceType: 'module', plugins: ['jsx'] })
    const mounts = nodes(stageTree, node => node.type === 'JSXElement' && node.openingElement.name.name === 'Viewer')
    assert.ok(mounts.length > 0)
    assert.ok(mounts.every(mount => !propExpression(mount, 'solarOverlay')))
    const rendererCalls = nodes(tree, node => node.type === 'NewExpression' && node.callee.property?.name === 'WebGLRenderer')
    assert.equal(rendererCalls.length, 0)
    assert.equal(nodes(calls[0].arguments[0], node => node.type === 'CallExpression'
      && /fetch|load|read|project/i.test(node.callee.name || '')).length, 0)
  })

  it('A1B2-W09 the overlay is told what the Viewer shows, never a remembered engine intake', () => {
    const argument = property('activeIntake')
    assert.equal(nodes(argument, node => node.type === 'Identifier' && node.name === 'activeIntake').length, 0)
    const engine = { source: 'engine' }, base = { source: 'original' }, other = { source: 'another base' }
    const scope = { ...defaults(), intake: base }
    const at = viewerOverride => evaluate(argument, { ...scope, viewerOverride })
    assert.equal(at({ base, intake: engine }), engine)
    assert.equal(at({ base: other, intake: engine }), base)
    assert.equal(at({ base, intake: null }), base)
    assert.equal(at(null), base)
    assert.equal(at(undefined), base)
    assert.equal(evaluate(argument, { ...scope, intake: undefined, viewerOverride: null }),
      scope.SOLAR_STARTER_EMPTY_INTAKE)
    const state = nodes(tree, node => node.type === 'VariableDeclarator' && node.id.type === 'ArrayPattern'
      && node.id.elements[0]?.name === 'viewerOverride')
    assert.equal(state.length, 1)
    assert.equal(text(state[0]), '[viewerOverride, setViewerOverride] = useState(null)')
    const declared = nodes(tree, node => node.type === 'VariableDeclarator' && node.id.name === 'onViewerIntakeOverride')
    assert.equal(declared.length, 1)
    assert.equal(declared[0].init.callee.name, 'useCallback')
    assert.equal(text(declared[0].init.arguments[1]), '[]')
    const stored = []
    const report = evaluate(declared[0].init.arguments[0], { setViewerOverride: value => stored.push(value) })
    report(engine, base)
    report(null, base)
    report(undefined, base)
    assert.equal(stored.length, 3)
    assert.deepEqual(Object.keys(stored[0]), ['base', 'intake'])
    assert.equal(stored[0].base, base)
    assert.equal(stored[0].intake, engine)
    assert.equal(stored[1], null)
    assert.equal(stored[2], null)
    // Every write of the Viewer's override is reported beside it, with the base it sits over.
    const writes = nodes(viewerTree, node => node.type === 'CallExpression' && node.callee.name === 'setInternalIntake')
    assert.equal(writes.length, 2)
    const effects = nodes(viewerTree, node => node.type === 'CallExpression' && node.callee.name === 'useEffect')
    const reset = effects.filter(effect => text(effect.arguments[0], viewerSource).includes('setInternalIntake('))
    assert.equal(reset.length, 1)
    assert.equal(text(reset[0].arguments[0], viewerSource),
      '() => { setInternalIntake(null); onIntakeOverrideRef.current?.(null, intake) }')
    assert.equal(text(reset[0].arguments[1], viewerSource), '[intake]')
    const handleAt = viewerSource.indexOf('applyVersion: (newIntake) => {')
    assert.ok(handleAt >= 0)
    const handle = viewerSource.slice(handleAt, viewerSource.indexOf('\n    },', handleAt))
    const writeAt = handle.indexOf('setInternalIntake(newIntake)')
    const reportAt = handle.indexOf('onIntakeOverrideRef.current?.(newIntake || null, baseIntakeRef.current)')
    assert.ok(writeAt >= 0 && reportAt > writeAt)
    assert.ok(viewerSource.includes('  onIntakeOverrideRef.current = onIntakeOverride\n'))
    assert.ok(viewerSource.includes('  baseIntakeRef.current = intake\n'))
    assert.equal(viewerSource.split('onIntakeOverrideRef.current?.(').length - 1, 2)
  })
})


describe('S17 version-created toast Undo wiring', () => {
  const surfaces = [
    { name: 'App', source: appSource, completion: 'seatCompletedVersion', directCount: 3, undoHandler: 'undoCurrentVersion' },
    { name: 'ToolCast', source: readFileSync(new URL('./site/ToolCast.jsx', import.meta.url), 'utf8'), completion: 'onCompleteVersion', directCount: 3, undoHandler: 'undo' },
  ]
  function property(object, name) {
    return object?.type === 'ObjectExpression'
      ? object.properties.find((item) => csuKey(item) === name)?.value
      : undefined
  }
  function toastObjects(tree) {
    const found = []
    csuWalk(tree, (node) => {
      if (node.type !== 'CallExpression' || node.callee.type !== 'Identifier' || node.callee.name !== 'showToast') return
      csuWalk(node.arguments[0], (argument) => {
        if (property(argument, 'text')) found.push(argument)
      })
    })
    return found
  }
  function textPattern(object) {
    const text = property(object, 'text')
    if (text?.type === 'StringLiteral') return text.value
    if (text?.type === 'TemplateLiteral') return text.quasis.map((part) => part.value.cooked).join('#')
    return ''
  }
  function assertUndo(object) {
    const action = property(object, 'action')
    if (action?.type === 'CallExpression') {
      assert.equal(action.callee.name, 'versionUndoAction')
      assert.equal(action.arguments.length, 2)
      return
    }
    assert.equal(action?.type, 'ObjectExpression')
    assert.equal(action.properties.length, 3)
    assert.ok(action.properties.every((item) => item.type === 'ObjectProperty'))
    assert.equal(property(action, 'label')?.value, 'Undo')
    assert.equal(property(action, 'undo')?.type, 'BooleanLiteral')
    assert.equal(property(action, 'undo')?.value, true)
    assert.equal(property(action, 'onClick')?.type, 'Identifier')
    assert.equal(property(action, 'onClick')?.name, 'onUndo')
  }

  for (const surface of surfaces) {
    const tree = parseJs(surface.source, { sourceType: 'module', plugins: ['jsx'] })
    const declarations = new Map()
    csuWalk(tree, (node) => {
      if (node.type === 'VariableDeclarator' && node.id.type === 'Identifier') declarations.set(node.id.name, node)
    })
    const completion = declarations.get(surface.completion)
    const seat = surface.name === 'App' ? declarations.get('seatVersion') : null
    const versionToasts = toastObjects(tree).filter((object) => /^Version .+ created$/.test(textPattern(object)))
    const seatedToasts = seat ? toastObjects(seat.init.arguments[0]) : []

    it(`${surface.name}: every live version-created toast has Undo wired to onUndo`, () => {
      assert.equal(versionToasts.length, surface.directCount, 'all completion branches must announce the version')
      for (const object of versionToasts) assertUndo(object)
      assert.ok(versionToasts.every((object) => object.start > completion.start && object.end < completion.end))
      assert.ok(completion.init.arguments[1].elements.some((node) => node.name === (seat ? 'versionUndoAction' : 'onUndo')))
      if (seat) {
        assert.equal(seatedToasts.length, 1, 'the successful App seat also announces the new version')
        assert.equal(property(seatedToasts[0], 'text').name, 'note')
        assertUndo(seatedToasts[0])
        assert.ok(seat.init.arguments[1].elements.some((node) => node.name === 'versionUndoAction'))
      }
    })

    it(`${surface.name}: the retained toast calls the current version Undo handler`, () => {
      const onUndo = declarations.get('onUndo')
      assert.ok(onUndo.start < completion.start, 'onUndo must be initialized before the completion hook dependencies')
      if (seat) assert.ok(onUndo.start < seat.start)
      assert.equal(onUndo.init.arguments[1].elements.length, 0, 'the retained callback must stay stable')
      const callback = onUndo.init.arguments[0]
      const undoActionRef = { current: () => 'old render' }
      const retained = new Function('undoActionRef', `return (${surface.source.slice(callback.start, callback.end)})`)(undoActionRef)
      assert.equal(retained(), 'old render')
      undoActionRef.current = () => 'current render'
      assert.equal(retained(), 'current render')
      let wired = false
      csuWalk(tree, (node) => {
        if (node.type === 'AssignmentExpression'
            && surface.source.slice(node.left.start, node.left.end) === 'undoActionRef.current'
            && node.right.type === 'Identifier' && node.right.name === surface.undoHandler) wired = true
      })
      assert.ok(wired, 'the current drawing Undo handler must feed the retained action')
      const handler = declarations.get(surface.undoHandler)
      assert.ok(surface.source.slice(handler.start, handler.end).includes('await undoDrawingVersion('))
    })

    it(`${surface.name}: delete, reset, authored removal and other toasts never receive version Undo`, () => {
      const attach = declarations.get(surface.name === 'App' ? 'onAttachAgentJob' : 'attachJob')
      const checkpointToasts = toastObjects(tree).filter((object) => property(object, 'key')?.value === 'agent-checkpoint')
      assert.equal(checkpointToasts.length, 1, 'one agent checkpoint notice may offer version Undo')
      const checkpoint = checkpointToasts[0]
      assert.ok(checkpoint.start > attach.start && checkpoint.end < attach.end, 'only the agent attach handler may raise the checkpoint')
      assert.equal(textPattern(checkpoint), 'Checkpoint saved')
      assert.equal(property(property(checkpoint, 'action'), 'label')?.value, 'Undo')
      const versionObjects = new Set([...versionToasts, ...seatedToasts, ...checkpointToasts])
      for (const object of toastObjects(tree)) {
        if (versionObjects.has(object)) continue
        const action = property(object, 'action')
        assert.notEqual(property(action, 'undo')?.value, true, `no Undo on ${textPattern(object) || 'non-version notice'}`)
        assert.notEqual(property(action, 'label')?.value, 'Undo')
        if (/project.*(?:deleted|reset)|tool.*removed|removed.*tool/i.test(textPattern(object))) {
          assert.equal(action, undefined, 'terminal completion toasts have no action')
        }
      }
      if (surface.name === 'ToolCast') {
        const deleted = toastObjects(declarations.get('forgetDeletedProject').init.arguments[0])
        assert.equal(deleted.length, 1)
        assert.equal(property(deleted[0], 'action'), undefined)
      }
    })
  }

  it('project reset and delete remain terminal in the shared lifecycle panel', () => {
    const source = readFileSync(new URL('./projects/ProjectLifecyclePanel.jsx', import.meta.url), 'utf8')
    const tree = parseJs(source, { sourceType: 'module', plugins: ['jsx'] })
    const dangerZones = []
    csuWalk(tree, (node) => {
      if (node.type === 'JSXOpeningElement' && node.name.type === 'JSXIdentifier' && node.name.name === 'DangerZone') dangerZones.push(node)
    })
    assert.equal(dangerZones.length, 1)
    const attributes = dangerZones[0].attributes
    assert.ok(attributes.some((node) => node.name?.name === 'onReset'))
    assert.ok(attributes.some((node) => node.name?.name === 'onDelete'))
    assert.ok(attributes.every((node) => node.type === 'JSXAttribute' && !['resetUndo', 'deleteUndo'].includes(node.name.name)))
    assert.equal(toastObjects(tree).length, 0, 'reset has a receipt, without an Undo toast')
  })
})

import {
  assertPublicationBindings, changePublicationProp, relaxDeclaration, wrapPublicationPanel, wrapPublicationReturn,
} from './test-support/catalogPublicationWiring.mjs'

describe('C4-1b publication shell bindings', () => {
  const sources = {
    studio: appSource,
    toolcast: readFileSync(new URL('./site/ToolCast.jsx', import.meta.url), 'utf8'),
  }
  function owner() {
    const calls = { refresh: [], claim: [], upsert: [], author: [] }
    const value = {
      state: { tools: [], catalog: { families: [] }, openFamilies: {} },
      actions: {
        refreshCatalog: (...args) => { calls.refresh.push(args) },
        loadCatalog() {}, retryTools() {},
        upsertTool: (...args) => { calls.upsert.push(args) },
      },
      controller: { consumeCatalogPublication: (...args) => { calls.claim.push(args); return true } },
    }
    const author = (...args) => { calls.author.push(args) }
    return { value, calls, extra: { onPublishAuthor: author, publishAuthoredTool: author,
      conversationProjectContext: null } }
  }
  // Both bindings are pinned with no conversation yet and with one turn already sent: the panel
  // receives the history either way, and neither binding may depend on it.
  const HISTORIES = [[], [{ turnId: 'turn-1', text: 'Publish a tool' }]]
  function pin(shell, source = sources[shell], other = null) {
    for (const history of HISTORIES) {
      const o = owner()
      const wiring = assertPublicationBindings(source, shell, o.value,
        { ...o.extra, knownGuest: false, otherOwner: other, agentTurns: history, turns: history })
      const publication = { sessionId: 'session-1', changeSetId: 'change-1', catalogDigest: 'digest-1' }
      assert.equal(wiring.panel.sessionId, publication.sessionId)
      assert.equal(wiring.panel.userTurns, history)
      if (shell === 'studio') assert.equal(wiring.panel.projectContext, null)
      assert.equal(wiring.panel.consumeCatalogPublication(publication), true)
      wiring.panel.onCatalogChanged(publication)
      assert.deepEqual(o.calls.claim, [[publication]])
      assert.deepEqual(o.calls.refresh, [[publication]])
      assert.deepEqual(o.calls.upsert, [])
      assert.deepEqual(o.calls.author, [])
    }
  }
  function rejectsProp(shell, name, expression = null) {
    pin(shell)
    const other = owner().value
    const mutated = changePublicationProp(sources[shell], name, expression)
    assert.notEqual(mutated, sources[shell])
    assert.throws(() => pin(shell, mutated, other))
  }

  it('C41B-01 Studio executes both publication bindings from its sole owner', () => {
    pin('studio')
  })
  it('C41B-02 ToolCast executes both publication bindings from its sole owner', () => {
    pin('toolcast')
  })
  it('C41B-03 removing the Studio refresh prop breaks the pin', () => {
    rejectsProp('studio', 'onCatalogChanged')
  })
  it('C41B-04 removing the Studio claim prop breaks the pin', () => {
    rejectsProp('studio', 'consumeCatalogPublication')
  })
  it('C41B-05 removing the ToolCast refresh prop breaks the pin', () => {
    rejectsProp('toolcast', 'onCatalogChanged')
  })
  it('C41B-06 removing the ToolCast claim prop breaks the pin', () => {
    rejectsProp('toolcast', 'consumeCatalogPublication')
  })
  it('C41B-07 commenting the Studio refresh declaration breaks the pin', () => {
    pin('studio')
    const needle = '    refreshCatalog,'
    assert.equal(sources.studio.split(needle).length, 2)
    const mutated = sources.studio.replace(needle, '    /* refreshCatalog, */')
    assert.throws(() => pin('studio', mutated))
  })
  it('C41B-08 a foreign Studio claim breaks the pin', () => {
    rejectsProp('studio', 'consumeCatalogPublication', 'otherOwner.controller.consumeCatalogPublication')
  })
  it('C41B-09 a foreign ToolCast claim breaks the pin', () => {
    rejectsProp('toolcast', 'consumeCatalogPublication', 'otherOwner.controller.consumeCatalogPublication')
  })
  it('C41B-10 a no-op Studio refresh breaks the pin', () => {
    rejectsProp('studio', 'onCatalogChanged', '() => {}')
  })
  it('C41B-11 a no-op ToolCast refresh breaks the pin', () => {
    rejectsProp('toolcast', 'onCatalogChanged', '() => {}')
  })
  it('C41B-12 comments and strings cannot replace a live publication prop', () => {
    pin('studio')
    const removed = changePublicationProp(sources.studio, 'onCatalogChanged')
    const decoys = '\n// onCatalogChanged={refreshCatalog}\nconst c41bDecoy = "onCatalogChanged={refreshCatalog}";\n'
    assert.throws(() => pin('studio', removed + decoys))
  })
  it('C41B-20 a Studio binding that depends on shell state breaks the pin', () => {
    rejectsProp('studio', 'onCatalogChanged', 'agentTurns.length ? undefined : refreshCatalog')
    rejectsProp('studio', 'onCatalogChanged', 'writeLocked ? undefined : refreshCatalog')
    rejectsProp('studio', 'consumeCatalogPublication',
      'agentTurns.length ? undefined : catalogController.consumeCatalogPublication')
    rejectsProp('studio', 'consumeCatalogPublication',
      'engineDirty ? undefined : catalogController.consumeCatalogPublication')
  })
  it('C41B-21 a ToolCast binding that depends on shell state breaks the pin', () => {
    rejectsProp('toolcast', 'onCatalogChanged', 'turns.length ? undefined : catalog.actions.refreshCatalog')
    rejectsProp('toolcast', 'onCatalogChanged', 'busy ? undefined : catalog.actions.refreshCatalog')
    rejectsProp('toolcast', 'consumeCatalogPublication',
      'turns.length ? undefined : catalog.controller.consumeCatalogPublication')
    rejectsProp('toolcast', 'consumeCatalogPublication',
      'jobRunning ? undefined : catalog.controller.consumeCatalogPublication')
  })
  // The helper evaluates the two props in the component's own scope. A function between the
  // component and the panel would give them another one, so the pin refuses it.
  const FOREIGN = '{ actions: { refreshCatalog() {} }, controller: { consumeCatalogPublication: () => true } }'
  it('C41B-22 a wrapper that rebinds the owner around the panel breaks the pin', () => {
    for (const [shell, parameter, argument] of [
      ['toolcast', 'catalog', FOREIGN],
      ['studio', 'refreshCatalog', '() => {}'],
      ['studio', 'catalogController', '{ consumeCatalogPublication: () => true }'],
    ]) {
      pin(shell)
      const mutated = wrapPublicationPanel(sources[shell], `{((${parameter}) => (`, `))(${argument})}`)
      assert.notEqual(mutated, sources[shell])
      assert.throws(() => pin(shell, mutated), /between the shell component and its panel/)
    }
  })
  it('C41B-23 a panel handed to a call instead of mounted breaks the pin', () => {
    for (const shell of ['studio', 'toolcast']) {
      pin(shell)
      const mutated = wrapPublicationPanel(sources[shell], '{String(', ')}')
      assert.notEqual(mutated, sources[shell])
      assert.throws(() => pin(shell, mutated), /between the shell component and its panel/)
    }
  })
  // The helper reads each owner name from its one declaration and runs no statement after it, so
  // the pin refuses anything that could replace the name before the panel is returned.
  const DROPPED = '{ ...catalog, actions: { ...catalog.actions, refreshCatalog: undefined } }'
  it('C41B-24 an owner binding reassigned before the return breaks the pin', () => {
    for (const [shell, name, statement] of [
      ['studio', 'retryTools', 'refreshCatalog = undefined;'],
      ['studio', 'retryTools', 'if (engineDirty) refreshCatalog = undefined;'],
      ['toolcast', 'catalog', `catalog = ${DROPPED};`],
      ['toolcast', 'catalog', `if (busy) { catalog = ${DROPPED}; }`],
    ]) {
      pin(shell)
      const mutated = wrapPublicationReturn(relaxDeclaration(sources[shell], name), `${statement}\n`, '')
      assert.throws(() => pin(shell, mutated))
    }
  })
  it('C41B-25 an owner binding that is not const breaks the pin', () => {
    for (const [shell, name] of [['studio', 'retryTools'], ['studio', 'catalogController'], ['toolcast', 'catalog']]) {
      pin(shell)
      const mutated = relaxDeclaration(sources[shell], name)
      assert.notEqual(mutated, sources[shell])
      assert.throws(() => pin(shell, mutated), /is declared const/)
    }
  })
  it('C41B-26 a write through an owner binding breaks the pin', () => {
    for (const [shell, statement] of [
      ['studio', 'catalogController.consumeCatalogPublication = () => true;'],
      ['studio', 'catalogActions.refreshCatalog = undefined;'],
      ['studio', ';({ refreshCatalog } = { refreshCatalog: undefined });'],
      ['studio', ';[refreshCatalog = undefined] = [];'],
      ['studio', 'delete catalogController.consumeCatalogPublication;'],
      ['toolcast', 'catalog.actions.refreshCatalog = undefined;'],
      ['toolcast', 'catalog.controller = { consumeCatalogPublication: () => true };'],
      ['toolcast', 'delete catalog.actions.refreshCatalog;'],
      ['toolcast', 'for (catalog.actions.refreshCatalog of [undefined]) { /* written by the loop */ }'],
    ]) {
      pin(shell)
      const mutated = wrapPublicationReturn(sources[shell], `${statement}\n`, '')
      assert.notEqual(mutated, sources[shell])
      assert.throws(() => pin(shell, mutated), /writes to a name the publication props are read through/)
    }
  })
  it('C41B-27 a block that rebinds the owner around the return breaks the pin', () => {
    for (const [shell, name] of [['studio', 'refreshCatalog'], ['studio', 'catalogController'], ['toolcast', 'catalog']]) {
      pin(shell)
      const mutated = wrapPublicationReturn(sources[shell], `{ const ${name} = undefined;\n`, '\n}')
      assert.notEqual(mutated, sources[shell])
      assert.throws(() => pin(shell, mutated), /only block around the panel/)
    }
  })
  it('C41B-28 statements that leave the owner alone keep the pin', () => {
    for (const shell of ['studio', 'toolcast']) {
      for (const before of [
        'const c41bLocal = { refreshCatalog: 1 };\nc41bLocal.refreshCatalog = 2;\n',
        'let c41bCount = 0;\nc41bCount += 1;\n',
        '{ const catalog = undefined, refreshCatalog = undefined, catalogController = undefined;\n'
          + '  void [catalog, refreshCatalog, catalogController] }\n',
      ]) {
        const mutated = wrapPublicationReturn(sources[shell], before, '')
        assert.notEqual(mutated, sources[shell])
        pin(shell, mutated)
      }
    }
  })
})

describe('project board live pane wiring', () => {
  const tree = parseJs(appSource, { sourceType: 'module', plugins: ['jsx'] })
  function elements(name) {
    const found = []
    csuWalk(tree, (node) => {
      if (node.type === 'JSXElement' && node.openingElement.name.type === 'JSXIdentifier'
          && node.openingElement.name.name === name) found.push(node)
    })
    return found
  }
  function expression(element, name) {
    const attr = element.openingElement.attributes.find((item) => item.name?.name === name)
    assert.ok(attr, `${name} must be wired`)
    return attr.value?.expression
  }
  function binding(element, name, expected) {
    const value = expression(element, name)
    assert.equal(appSource.slice(value.start, value.end), expected)
  }
  const paneSource = readFileSync(
    new URL('./workspace/ProjectWorkspacePanels.jsx', import.meta.url), 'utf8',
  )
  const paneTree = parseJs(paneSource, { sourceType: 'module', plugins: ['jsx'] })
  const pureNames = ['BOARD_PANE_REASONS', 'boardPaneReason', 'deriveBoardPaneSeats']
  const pureDeclarations = paneTree.program.body
    .filter((node) => node.type === 'ExportNamedDeclaration' && node.declaration)
    .map((node) => node.declaration)
    .filter((node) => pureNames.includes(
      node.type === 'VariableDeclaration' ? node.declarations[0].id.name : node.id?.name,
    ))
  function productionDerivation() {
    assert.equal(pureDeclarations.length, 3)
    return new Function(
      pureDeclarations.map((node) => paneSource.slice(node.start, node.end)).join('\n')
        + '\nreturn deriveBoardPaneSeats',
    )()
  }
  function source(node) {
    return appSource.slice(node.start, node.end)
  }
  function declaration(name) {
    const found = []
    csuWalk(tree, (node) => {
      if (node.type !== 'VariableDeclarator') return
      if (node.id.type === 'Identifier' && node.id.name === name) found.push(node)
      if (node.id.type === 'ObjectPattern'
          && node.id.properties.some((prop) => prop.value?.name === name)) found.push(node)
    })
    assert.equal(found.length, 1, `one live binding for ${name}`)
    return found[0]
  }
  function evaluate(node, scope) {
    return new Function(...Object.keys(scope), `return (${source(node)})`)(
      ...Object.values(scope),
    )
  }
  function bindingValue(name, scope) {
    const node = declaration(name)
    const value = evaluate(node.init, scope)
    if (node.id.type === 'Identifier') return value
    const prop = node.id.properties.find((item) => item.value?.name === name)
    assert.equal(csuKey(prop), name)
    return value[name]
  }
  function objectBindings(node) {
    assert.equal(node.type, 'ObjectExpression')
    return Object.fromEntries(node.properties.map((prop) => {
      const key = csuKey(prop)
      assert.ok(key)
      return [key, source(prop.value)]
    }))
  }
  function appSeats(patch = {}) {
    const imported = tree.program.body.find((node) =>
      node.type === 'ImportDeclaration'
      && node.source.value === './workspace/ProjectWorkspacePanels.jsx')
    assert.ok(imported?.specifiers.some((item) =>
      item.imported?.name === 'deriveBoardPaneSeats'
      && item.local.name === 'deriveBoardPaneSeats'))

    const call = declaration('paneSeats').init
    assert.equal(call.type, 'CallExpression')
    assert.equal(call.callee.name, 'deriveBoardPaneSeats')
    assert.equal(call.arguments.length, 1)
    const identities = [
      'boardHostsProject', 'projectPane', 'canConverse', 'agentMode', 'authorOpen',
      'conversationSource', 'conversationDestination', 'annotationSource',
      'annotationDestination', 'authorSource', 'authorDestination', 'authorFallback',
    ]
    assert.deepEqual(objectBindings(call.arguments[0]), {
      mock: 'mock', signedIn: 'signedIn', sessionStatus: 'session.status',
      projectId: 'openProjectId', drawingId: 'drawingState?.drawing_id',
      sessionId: 'agentSessionId',
      lifecycleEnabled: 'ENV_LIFECYCLE_UI', settingsDestination: 'settingsDestination',
      ...Object.fromEntries(identities.map((name) => [name, name])),
    })
    const scope = {
      mock: false, signedIn: true, session: { status: 'active' },
      openProjectId: 'p1', drawingState: { drawing_id: 'd1' },
      agentSessionId: 'session-a', boardHostsProject: true,
      projectPane: 'conversation', canConverse: true, agentMode: 'primary',
      authorOpen: false, conversationSource: 'conversation-source',
      conversationDestination: 'conversation-board',
      annotationSource: 'annotation-source', annotationDestination: 'annotation-board',
      authorSource: 'author-source', authorDestination: 'author-board',
      authorFallback: 'author-fallback',
      ENV_LIFECYCLE_UI: true, settingsDestination: 'settings-board',
      ...patch,
      deriveBoardPaneSeats: productionDerivation(),
    }
    const result = evaluate(call, scope)
    scope.paneSeats = result
    for (const name of [
      'boardPaneContext', 'boardConversation', 'boardAnnotations', 'boardAuthor',
      'conversationEligible', 'authorEligible', 'annotationEnabled',
    ]) {
      assert.deepEqual(bindingValue(name, scope), result[name], `${name} uses the derivation`)
    }
    return result
  }
  function ownerExpression(name) {
    const panel = elements(name)[0]
    assert.ok(panel)
    const found = []
    csuWalk(tree, (node) => {
      if (node.type === 'JSXExpressionContainer'
          && node.start < panel.start && node.end > panel.end) found.push(node)
    })
    found.sort((a, b) => (a.end - a.start) - (b.end - b.start))
    assert.ok(found[0])
    return found[0].expression
  }
  function guard(name, expected) {
    const node = ownerExpression(name)
    assert.equal(node.type, 'LogicalExpression')
    assert.equal(node.operator, '&&')
    assert.equal(source(node.left), expected)
  }
  function slot(name) {
    assert.equal(elements('ProjectWorkspacePanels').length, 1)
    const slots = expression(elements('ProjectWorkspacePanels')[0], 'slots')
    const prop = slots.properties.find((item) => csuKey(item) === name)
    assert.ok(prop, `App supplies ${name}`)
    return appSource.slice(prop.value.start, prop.value.end)
  }
  it('A2-01 wires Conversation to one shared session and persistent seat', () => {
    assert.ok(slot('conversation').includes('setConversationDestination'))
    assert.ok(slot('conversation').includes('ConversationOpening'))
    assert.ok(slot('conversation').includes('EntitlementNotice required="converse"'))
    const panels = elements('ConversePanel')
    assert.equal(panels.length, 1)
    for (const [name, value] of Object.entries({ sessionId: 'agentSessionId', userTurns: 'agentTurns',
      onAttachJob: 'onAttachAgentJob', onJobLinked: 'refreshJobs', engineDirty: 'engineDirty',
      onCatalogChanged: 'refreshCatalog', consumeCatalogPublication: 'catalogController.consumeCatalogPublication',
      onBeforeWriteApproval: 'closeStartForChange' })) binding(panels[0], name, value)
    const seats = elements('PersistentSeat')
    assert.ok(seats.some((seat) => seat.children.includes(panels[0])))
    binding(seats.find((seat) => seat.children.includes(panels[0])),
      'destination', "transcriptDestination === 'dock' ? commandTranscriptHost : paneSeats.conversationTarget")
    guard('ConversePanel', 'paneSeats.conversationMounted')
    const derived = appSeats()
    assert.equal(derived.conversationTarget, 'conversation-board')
    assert.equal(derived.conversationMounted, true)
    assert.ok(appSource.includes('attach: attachAgentSession, onOpen: openAgentMode'))
    assert.ok(appSource.includes("const boardHostsProject = (!!studioGround && surfaceSlots.chrome.shell === 'cockpit') || (boardVisible && surfaceSlots.ground === 'board')"))
    assert.ok(appSource.includes('if (mock || session.status !== \'active\') clearAgentSession()'))
    assert.ok(!appSource.includes('!signedIn || session.status !== \'active\') clearAgentSession()'))
  })
  it('opens the fallback Studio rail once per new turn and respects Close', () => {
    const effects = []
    csuWalk(tree, node => {
      if (node.type === 'CallExpression' && node.callee.name === 'useEffect'
          && source(node.arguments[0]).includes('lastTranscriptTurn.current')) effects.push(node)
    })
    assert.equal(effects.length, 1)
    const calls = []
    const scope = {
      agentSessionId: 'session-a', latestAgentTurnId: null,
      transcriptDestination: 'rail', lastTranscriptTurn: { current: null },
      setBrowserPanel: panel => calls.push(panel),
    }
    const run = () => evaluate(effects[0].arguments[0], scope)()
    run()
    assert.deepEqual(calls, [])
    scope.latestAgentTurnId = 'turn-1'
    run()
    assert.deepEqual(calls, ['studio'])
    scope.setBrowserPanel('none') // user Close
    run()
    assert.deepEqual(calls, ['studio', 'none'])
    scope.latestAgentTurnId = 'turn-2'
    run()
    assert.deepEqual(calls, ['studio', 'none', 'studio'])
    scope.transcriptDestination = 'dock'
    scope.latestAgentTurnId = 'turn-3'
    run()
    scope.transcriptDestination = 'rail'
    run()
    assert.deepEqual(calls, ['studio', 'none', 'studio'])
    scope.agentSessionId = 'session-b'
    run()
    assert.deepEqual(calls, ['studio', 'none', 'studio', 'studio'])
  })
  it('A2-02 wires Annotations to the single App subscription and decision actions', () => {
    assert.ok(slot('annotations').includes('AnnotationPaneState annotations={annotations}'))
    assert.ok(slot('annotations').includes("setProjectPane('conversation')"))
    const panels = elements('AnnotationDecisionCard')
    assert.equal(panels.length, 1)
    for (const [name, value] of Object.entries({ annotation: 'annotations.annotation', busy: 'annotations.busy',
      error: 'annotations.error', confirmation: 'annotations.confirmation', onPreview: 'annotations.preview',
      onAccept: 'annotations.accept', onReject: 'annotations.reject', onRetry: 'annotations.retry', onUndo: 'annotations.undo' })) {
      binding(panels[0], name, value)
    }
    let owners = 0
    csuWalk(tree, (node) => { if (node.type === 'CallExpression' && node.callee.name === 'useAnnotations') owners += 1 })
    assert.equal(owners, 1)
    const owner = declaration('annotations').init
    assert.equal(owner.callee.name, 'useAnnotations')
    assert.equal(source(owner.arguments[0]), 'agentSessionId')
    assert.deepEqual(objectBindings(owner.arguments[1]), { enabled: 'annotationEnabled' })
    guard('AnnotationDecisionCard',
      'annotationEnabled && annotations.annotation && paneSeats.annotationTarget')
    const portal = ownerExpression('AnnotationDecisionCard').right
    assert.equal(portal.type, 'CallExpression')
    assert.equal(portal.callee.name, 'createPortal')
    assert.equal(source(portal.arguments[1]), 'paneSeats.annotationTarget')
    const live = appSeats({ projectPane: 'annotations' })
    assert.equal(live.annotationEnabled, true)
    assert.equal(live.annotationTarget, 'annotation-board')
    for (const patch of [
      { mock: true }, { signedIn: false }, { session: { status: 'signed_out' } },
    ]) {
      assert.equal(appSeats(patch).annotationEnabled, false)
    }
  })
  it('A2-03 wires Authoring to the existing stage and suppresses the rail fallback', () => {
    assert.ok(slot('authoring').includes('setAuthorDestination'))
    const panels = elements('AuthorPanel')
    assert.equal(panels.length, 1)
    for (const [name, value] of Object.entries({ onAuthor: 'onAuthor', onPublish: 'onPublishAuthor', planHandoff: 'authorPlanHandoff',
      onUseAuthored: 'onUseAuthored', seed: 'authorSeed', seedSignal: 'authorSignal', seedAutoSubmit: 'tourOn',
      targetToolName: 'authorTargetTool', onCancelRevision: 'onCancelAuthorRevision', stageActivity: 'authorStage',
      onResumeAuthor: 'authorStage.resume', notLinked: 'claudeNotLinked', buildEntitled: 'canBuild' })) {
      binding(panels[0], name, value)
    }
    const seats = elements('PersistentSeat')
    assert.ok(seats.some((seat) => seat.children.includes(panels[0])))
    binding(seats.find((seat) => seat.children.includes(panels[0])),
      'destination', 'paneSeats.authorTarget')
    const derived = appSeats({ projectPane: 'authoring' })
    assert.equal(derived.authorTarget, 'author-board')
    assert.equal(derived.authorMounted, true)
    assert.equal(elements('NavRail').length, 1)
    const override = expression(elements('NavRail')[0], 'authorContent')
    assert.ok(appSource.slice(override.start, override.end).includes('setAuthorSource'))
    const rail = readFileSync(new URL('./site/NavRail.jsx', import.meta.url), 'utf8')
    assert.ok(rail.includes('authorContent !== undefined ? authorContent : <AuthorPanel'))
    guard('AuthorPanel', 'paneSeats.authorMounted')
    for (const patch of [
      { mock: true }, { signedIn: false }, { session: { status: 'signed_out' } },
    ]) {
      assert.equal(appSeats({ projectPane: 'authoring', ...patch }).authorMounted, false)
    }
    let owners = 0
    csuWalk(tree, (node) => { if (node.type === 'CallExpression' && node.callee.name === 'useAuthorStageController') owners += 1 })
    assert.equal(owners, 1)
  })

  it('A2-26 derives the live board flag and returns seats to their sources', () => {
    const board = appSeats()
    assert.equal(board.boardConversation, true)
    assert.equal(board.conversationTarget, 'conversation-board')
    const sourceSeat = appSeats({ boardHostsProject: false })
    assert.equal(sourceSeat.boardConversation, false)
    assert.equal(sourceSeat.conversationTarget, 'conversation-source')
    assert.equal(sourceSeat.conversationMounted, true)
    const author = appSeats({
      boardHostsProject: false, projectPane: 'authoring',
      authorOpen: true, authorSource: null,
    })
    assert.equal(author.authorTarget, 'author-fallback')
    assert.equal(author.authorMounted, true)
  })

  it('A2-34 the rail author seat mounts for a signed-out or demo session', () => {
    for (const patch of [
      { authorOpen: true, signedIn: false },
      { authorOpen: true, mock: true },
      { authorOpen: true, session: { status: 'signed_out' } },
    ]) {
      const author = appSeats({ boardHostsProject: false, projectPane: null, ...patch })
      assert.equal(author.authorMounted, true)
      assert.equal(author.authorTarget, 'author-source')
    }
  })

  it('A2-35 a collapsed rail unmounts a signed-out author form and keeps a live one seated', () => {
    for (const patch of [
      { signedIn: false }, { mock: true }, { session: { status: 'signed_out' } },
    ]) {
      const author = appSeats({
        boardHostsProject: false, projectPane: null, authorOpen: true, authorSource: null, ...patch,
      })
      assert.equal(author.authorMounted, false)
    }
    const author = appSeats({
      boardHostsProject: false, projectPane: null, authorOpen: true, authorSource: null,
    })
    assert.equal(author.authorMounted, true)
    assert.equal(author.authorTarget, 'author-fallback')
  })

  function lifecycleAdapter(scope) {
    const init = declaration('onLifecycleProjectDeleted').init
    assert.equal(init.callee.name, 'useCallback')
    assert.equal(source(init.arguments[1]), '[workspaceController, onCloseProject, showToast]')
    const callback = source(init.arguments[0])
    for (const forbidden of ['rehydrate', 'onOpenProject', 'openProject(']) {
      assert.ok(!callback.includes(forbidden))
    }
    return evaluate(init.arguments[0], scope)
  }
  async function deletionFixture() {
    const calls = { close: [], pane: [], job: [], toast: [], open: [], list: [] }
    let resolveList, rejectList
    const list = new Promise((resolve, reject) => { resolveList = resolve; rejectList = reject })
    const controller = createWorkspaceController({
      storage: { getItem: () => 'org-a' },
      services: {
        openProject: async (id) => { calls.open.push(id); return { project: { project_id: id } } },
        listProjects: (org) => { calls.list.push(org); return list },
      },
    })
    await controller.openProject('A')
    controller.selectCanonicalVersion('version-a')
    calls.open.length = 0
    const scope = {
      workspaceController: controller,
      onCloseProject: () => { calls.close.push(true); controller.closeProject() },
      setProjectPane: (value) => calls.pane.push(value),
      setBoardJob: (value) => calls.job.push(value),
      showToast: (value) => calls.toast.push(value),
    }
    return { controller, calls, adapter: lifecycleAdapter(scope), resolveList, rejectList }
  }
  function assertClosed(fixture, text) {
    const { controller, calls } = fixture
    const snapshot = controller.getSnapshot()
    for (const key of ['openProjectId', 'workspace', 'canonicalVersionId']) assert.equal(snapshot[key], null)
    assert.equal(snapshot.workspaceLoading, false)
    assert.deepEqual(calls.close, [true])
    assert.deepEqual(calls.pane, [null])
    assert.deepEqual(calls.job, [null])
    assert.deepEqual(calls.toast, [{ text }])
    assert.deepEqual(calls.list, ['org-a'])
    assert.deepEqual(calls.open, [])
  }
  it('BI03-14 Deleting the current project closes it and preserves its receipt', async () => {
    const fixture = await deletionFixture()
    assert.ok(fixture.controller.getSnapshot().workspace)
    fixture.adapter('A', 'receipt-a')
    assertClosed(fixture, 'Project deleted. Receipt: receipt-a')
    fixture.resolveList([])
    await Promise.resolve()
    assertClosed(fixture, 'Project deleted. Receipt: receipt-a')
  })
  it('BI03-16 A late deletion cannot close the newly opened project', async () => {
    for (const current of ['B', null]) {
      const fixture = await deletionFixture()
      if (current) await fixture.controller.openProject(current)
      else fixture.controller.closeProject()
      fixture.calls.open.length = 0
      const before = fixture.controller.getSnapshot()
      fixture.adapter('A', 'receipt-a')
      assert.equal(fixture.controller.getSnapshot().openProjectId, current)
      assert.equal(fixture.controller.getSnapshot().workspace, before.workspace)
      for (const key of ['close', 'pane', 'job', 'open']) assert.deepEqual(fixture.calls[key], [])
      assert.deepEqual(fixture.calls.toast, [{ text: 'Project deleted. Receipt: receipt-a' }])
      assert.deepEqual(fixture.calls.list, ['org-a'])
      fixture.resolveList([])
      await Promise.resolve()
      assert.equal(fixture.controller.getSnapshot().openProjectId, current)
    }
  })
  it('BI03-22 Deletion without a receipt invents no receipt', async () => {
    const fixture = await deletionFixture()
    fixture.adapter('A', null)
    assertClosed(fixture, 'Project deleted.')
    fixture.resolveList([])
    await Promise.resolve()
  })
  it('BI03-23 Project-list refresh does not restore the deleted project', async () => {
    for (const fails of [false, true]) {
      const fixture = await deletionFixture()
      fixture.adapter('A', 'receipt-a')
      assertClosed(fixture, 'Project deleted. Receipt: receipt-a')
      if (fails) fixture.rejectList(new Error('List unavailable'))
      else fixture.resolveList([{ project_id: 'B', name: 'Other project' }])
      await Promise.resolve()
      await Promise.resolve()
      assertClosed(fixture, 'Project deleted. Receipt: receipt-a')
      assert.equal(fixture.controller.getSnapshot().projectsLoading, false)
      if (fails) assert.equal(fixture.controller.getSnapshot().projectsError, 'List unavailable')
      else assert.deepEqual(fixture.controller.getSnapshot().projects.map((p) => p.project_id), ['B'])
    }
  })
  it('BI03-18 App owns one keyed lifecycle seat behind the flag-first fence', () => {
    const panels = elements('ProjectLifecyclePanel')
    assert.equal(panels.length, 1)
    const panel = panels[0]
    assert.deepEqual(panel.openingElement.attributes.map((attr) => attr.name.name),
      ['projectId', 'projectName', 'onProjectDeleted'])
    for (const [name, value] of Object.entries({ projectId: 'openProjectId',
      projectName: 'currentProjectName', onProjectDeleted: 'onLifecycleProjectDeleted' })) binding(panel, name, value)
    const seat = elements('PersistentSeat').find((item) => item.children.includes(panel))
    assert.ok(seat)
    binding(seat, 'key', 'openProjectId')
    binding(seat, 'destination', 'paneSeats.settingsTarget')
    guard('ProjectLifecyclePanel', 'ENV_LIFECYCLE_UI && paneSeats.lifecycleEligible')
    assert.ok(source(ownerExpression('ProjectLifecyclePanel')).startsWith('ENV_LIFECYCLE_UI &&'))
    assert.ok(!source(elements('ProjectWorkspacePanels')[0]).includes('ProjectLifecyclePanel'))
    csuWalk(tree, (node) => {
      if (node.type === 'CallExpression' && node.callee.name === 'createPortal') {
        assert.ok(!(node.start < seat.start && node.end > seat.end), 'lifecycle is outside board portal')
      }
    })
    for (const name of ['useProjectLifecycle', 'getProjectLifecycle', 'getOrgIdentities', 'onLoadIdentities']) {
      assert.ok(!appSource.includes(name), `App does not own ${name}`)
    }
    const contextCalls = []
    csuWalk(tree, (node) => {
      if (node.type === 'CallExpression' && node.callee.type === 'Identifier'
        && node.callee.name === 'setProjectContext') contextCalls.push(node)
    })
    assert.equal(contextCalls.length, 1)
    assert.deepEqual(contextCalls[0].arguments.map(source),
      ['openProjectId || null', 'canonicalVersionId || null'])
  })
  it('BI03-19 App binds the Settings action slot and eligibility inputs', () => {
    const grounds = elements('SurfaceGrounds')[0]
    const actions = expression(grounds, 'actions')
    assert.equal(source(actions.test), "boardHostsProject")
    const open = actions.consequent.properties.find((prop) => csuKey(prop) === 'onOpenSettings').value
    assert.equal(source(open.test), 'paneSeats.lifecycleEligible')
    assert.equal(source(open.alternate), 'undefined')
    const calls = []
    evaluate(open.consequent, { setProjectPane: (value) => calls.push(value) })()
    assert.deepEqual(calls, ['settings'])
    // The branch is pinned, not the text: the reason selects the sentence and its absence selects the destination.
    const settingsSlot = expression(elements('ProjectWorkspacePanels')[0], 'slots').properties
      .find((prop) => csuKey(prop) === 'settings').value
    assert.equal(settingsSlot.type, 'ConditionalExpression')
    assert.equal(source(settingsSlot.test), 'paneSeats.settingsReason')
    assert.equal(source(settingsSlot.consequent), '<p>{paneSeats.settingsReason}</p>')
    assert.equal(source(settingsSlot.alternate), '<div ref={setSettingsDestination} />')
    assert.deepEqual(slotRefs('settings'), ['setSettingsDestination'])
    const seats = appSeats({ projectPane: 'settings', drawingState: null, agentSessionId: null,
      canConverse: false, agentMode: null })
    assert.equal(seats.lifecycleEligible, true)
    assert.equal(seats.settingsTarget, 'settings-board')
    assert.equal(seats.settingsReason, null)
  })
  it('BI03-20 App preserves existing owners and declares the new totals', () => {
    for (const name of ['ProjectWorkspacePanels', 'ConversePanel', 'AuthorPanel',
      'AnnotationDecisionCard', 'ProjectLifecyclePanel']) assert.equal(elements(name).length, 1, name)
    const seats = elements('PersistentSeat')
    assert.equal(seats.length, 6)
    assert.equal(seats.filter(seat => {
      const destination = expression(seat, 'destination')
      return destination.type === 'ConditionalExpression' && destination.test.name === 'studioShell'
        && destination.consequent.name === 'studioActivityHost' && destination.alternate.name === 'activityFallback'
    }).length, 2)
    const labSeats = seats.filter((seat) => {
      const destination = expression(seat, 'destination')
      return destination.type === 'Identifier' && destination.name === 'labDestination'
    })
    assert.equal(labSeats.length, 1)
    const labSeat = labSeats[0]
    assert.ok(!labSeat.openingElement.attributes.some((attr) => attr.name?.name === 'key'))
    const labPanels = elements('LabWidgetsPreview')
    assert.equal(labPanels.length, 1)
    const seatedLabPanels = []
    csuWalk(labSeat, (node) => {
      if (node.type === 'JSXElement' && node.openingElement.name.name === 'LabWidgetsPreview') {
        seatedLabPanels.push(node)
      }
    })
    assert.deepEqual(seatedLabPanels, labPanels)
    guard('LabWidgetsPreview', 'labEnabled')
    assert.equal(ownerExpression('LabWidgetsPreview').right, labSeat)
    assert.deepEqual(expression(elements('ProjectWorkspacePanels')[0], 'slots').properties.map(csuKey),
      ['material', 'catalog', 'conversation', 'annotations', 'authoring', 'settings'])
    const actions = expression(elements('SurfaceGrounds')[0], 'actions').consequent
    assert.deepEqual(actions.properties.map(csuKey), ['transferProjectId', 'transferStatus', 'onTransferVersion',
      'onOpenDrawing', 'onOpenPhotos', 'onOpenVersion', 'onOpenJob', 'onOpenTool', 'onOpenFamily', 'onOpenCapability', 'onOpenSettings'])
    const bindings = objectBindings(actions)
    for (const [key, expected] of Object.entries({
      onOpenDrawing: "() => setProjectPane('material')", onOpenVersion: "() => setProjectPane('versions')",
      onOpenPhotos: "!mock && signedIn && openProjectId ? () => setProjectPane('material') : null",
      onOpenJob: "(job) => { setBoardJob(job); setProjectPane('jobs') }",
      onOpenTool: "() => setProjectPane('tools')",
      onOpenFamily: "(family) => { setFamilyOpen(family.family_id, true); setNavExpanded(true); setProjectPane('catalog') }",
      onOpenCapability: '(capability) => setProjectPane(paneForCapability(capability))',
    })) assert.equal(bindings[key], expected)
  })

  function slotRefs(name) {
    assert.equal(elements('ProjectWorkspacePanels').length, 1)
    const slots = expression(elements('ProjectWorkspacePanels')[0], 'slots')
    const prop = slots.properties.find((item) => csuKey(item) === name)
    assert.ok(prop, `App supplies ${name}`)
    const refs = []
    csuWalk(prop.value, (node) => {
      if (node.type === 'JSXAttribute' && node.name?.name === 'ref') refs.push(source(node.value.expression))
    })
    return refs
  }
  it('A2-31 binds each board pane destination setter directly as the seat ref', () => {
    assert.deepEqual(slotRefs('conversation'), ['setConversationDestination'])
    assert.deepEqual(slotRefs('annotations'), ['setAnnotationDestination'])
    assert.deepEqual(slotRefs('authoring'), ['setAuthorDestination'])
    assert.deepEqual(slotRefs('settings'), ['setSettingsDestination'])
  })
  it('A2-32 opens the author and the rail only while Authoring is the eligible board pane', () => {
    const effects = []
    csuWalk(tree, (node) => {
      if (node.type === 'CallExpression' && node.callee.name === 'useEffect'
          && source(node.arguments[0]).includes('boardAuthor && authorEligible')) effects.push(node)
    })
    assert.equal(effects.length, 1)
    assert.equal(source(effects[0].arguments[1]), '[boardAuthor, authorEligible]')
    for (const [boardAuthor, authorEligible, opens] of [[true, true, true], [true, false, false], [false, true, false]]) {
      const calls = []
      evaluate(effects[0].arguments[0], {
        boardAuthor, authorEligible,
        setAuthorOpenState: (value) => calls.push(['author', value]),
        setNavExpanded: (value) => calls.push(['nav', value]),
      })()
      assert.deepEqual(calls, opens ? [['author', true], ['nav', true]] : [])
    }
  })

  it('A2-28 binds attachment activation to live entitlement', () => {
    const opening = declaration('conversationOpening').init
    assert.equal(opening.callee.name, 'useBoardConversation')
    assert.deepEqual(objectBindings(opening.arguments[0]), {
      active: 'boardConversation', eligible: 'conversationEligible',
      sessionId: 'agentSessionId', context: 'conversationContext',
      attach: 'attachAgentSession', onOpen: 'openAgentMode',
    })
    assert.equal(appSeats({ agentSessionId: null }).conversationEligible, true)
    const denied = appSeats({ agentSessionId: null, canConverse: false })
    assert.equal(denied.boardConversation, true)
    assert.equal(denied.conversationEligible, false)
    assert.equal(denied.conversationMounted, false)
  })
})
const identitySource = readFileSync(new URL('./drawing/drawingIdentity.js', import.meta.url), 'utf8')
const selectionStart = identitySource.indexOf('export function hasDrawingSelection(')
const selectionEnd = identitySource.indexOf('export function isScopeSwitch(', selectionStart)
const hasDrawingSelection = new Function('return ' + identitySource.slice(selectionStart, selectionEnd).replace('export ', ''))()
const CSU_UPLOAD_READS = ['mock', 'openProjectId', 'signedIn', 'standalonePolicyReady']
function csuWalk(node, visit, parent = null) {
  if (!node || typeof node.type !== 'string') return
  visit(node, parent)
  for (const key of Object.keys(node)) {
    if (key === 'loc' || key === 'start' || key === 'end' || key === 'extra') continue
    const value = node[key]
    if (Array.isArray(value)) value.forEach((child) => csuWalk(child, visit, node))
    else if (value && typeof value.type === 'string') csuWalk(value, visit, node)
  }
}
function csuKey(prop) {
  if (!prop || prop.type !== 'ObjectProperty' || prop.computed) return null
  return prop.key.type === 'Identifier' ? prop.key.name : prop.key.type === 'StringLiteral' ? prop.key.value : null
}
// Binds to the real profileTabs useMemo by AST, never by text search, so a lookalike memo or object elsewhere
// cannot satisfy it, and only identifier reads count (a string or a member property named mock does not).
function csuUploadProblems(source) {
  const memos = []
  csuWalk(parseJs(source, { sourceType: 'module', plugins: ['jsx'] }), (node) => {
    if (node.type === 'VariableDeclarator' && node.id.type === 'Identifier' && node.id.name === 'profileTabs'
      && node.init?.type === 'CallExpression' && node.init.callee.type === 'Identifier' && node.init.callee.name === 'useMemo') memos.push(node.init)
  })
  if (memos.length !== 1) return [`expected one profileTabs useMemo, found ${memos.length}`]
  const [callback, depsNode] = memos[0].arguments
  if (!depsNode || depsNode.type !== 'ArrayExpression') return ['the profileTabs memo has no dependency array']
  const deps = new Set(depsNode.elements.filter((el) => el?.type === 'Identifier').map((el) => el.name))
  const uploads = []
  csuWalk(callback, (node) => {
    if (node.type !== 'ObjectExpression') return
    const files = node.properties.find((prop) => csuKey(prop) === 'files')
    if (files?.value?.type !== 'ObjectExpression') return
    const upload = files.value.properties.find((prop) => csuKey(prop) === 'onUpload')
    if (upload) uploads.push(upload.value)
  })
  if (uploads.length !== 1) return [`expected one files.onUpload inside the profileTabs memo, found ${uploads.length}`]
  const reads = new Set()
  csuWalk(uploads[0], (node, parent) => {
    if (node.type !== 'Identifier') return
    if (parent && (parent.type === 'MemberExpression' || parent.type === 'OptionalMemberExpression') && parent.property === node && !parent.computed) return
    if (parent && parent.type === 'ObjectProperty' && parent.key === node && !parent.computed) return
    reads.add(node.name)
  })
  const problems = []
  for (const name of CSU_UPLOAD_READS) {
    if (!reads.has(name)) problems.push(`${name} is not read by the Upload drawing action`)
    if (!deps.has(name)) problems.push(`${name} must be a dependency of the ribbon memo`)
  }
  return problems
}

const formBToolCastSource = readFileSync(new URL('./site/ToolCast.jsx', import.meta.url), 'utf8')
const formBContext = { tenantId: 't1', drawingId: 'd1', drawingVersion: 3 }
const formBTool = {
  name: 'f', capabilities: [],
  params: { type: 'object', properties: { nullable_size: { type: ['number', 'null'], default: 3 } } },
}
function formBAst(source) {
  return parseJs(source, { sourceType: 'module', plugins: ['jsx'] })
}
function formBHookNode(source, name) {
  const found = []
  csuWalk(formBAst(source), (node) => {
    if (node.type === 'VariableDeclarator' && node.id.name === name
      && node.init?.callee?.name === 'useCallback') found.push(node.init.arguments[0])
  })
  assert.equal(found.length, 1, `one live ${name} callback`)
  return found[0]
}
function formBEvaluate(source, node, env) {
  return new Function(...Object.keys(env), `return (${source.slice(node.start, node.end)})`)(...Object.values(env))
}
function formBHook(source, name, env) {
  return formBEvaluate(source, formBHookNode(source, name), env)
}
function formBProp(source, component, prop, env) {
  const found = []
  csuWalk(formBAst(source), (node) => {
    if (node.type !== 'JSXOpeningElement' || node.name.name !== component) return
    const attr = node.attributes.find((item) => item.name?.name === prop)
    if (attr?.value?.expression?.type === 'ArrowFunctionExpression') found.push(attr.value.expression)
  })
  assert.equal(found.length, 1, `one ${component}.${prop}`)
  return formBEvaluate(source, found[0], env)
}
function formBHarness(shell) {
  const source = shell === 'App' ? appSource : formBToolCastSource
  const preparationCalls = []
  const requestCalls = []
  const decisions = []
  const stagedIntents = []
  const runIntentStateRef = { current: createRunIntentState('form-b') }
  const tools = [formBTool, { ...formBTool, name: 'solar-combiners' }]
  const env = {
    tools, mock: false, session: { status: 'active' }, canOperate: true,
    requiresReconciliation, runErr: null, result: null,
    running: false, previewing: false, busy: false, jobRunning: false,
    writeLocked: false, canRunWrite: true, engineDirty: false,
    catalogRunContext: formBContext, catalogRunContextRef: { current: formBContext },
    runIntentStateRef, runIntentSessionRef: { current: 'form-b' }, runIntentSeqRef: { current: 0 },
    confirmEmitRef: { current: null }, tourDispatchRef: { current: false },
    checkout: { lockedByOther: null }, drawing: { mutationsBlocked: false }, previewLocked: false,
    isWriteTool: (tool) => (tool.capabilities || []).includes('drawing.write'),
    selectedHandle: null, ENV_SOLAR_SETTINGS_FORM: true,
    catalogRunOverlays: () => ({}), admittedOverlays: (_schema, overlays) => overlays,
    prepareCatalogRunParams: (...args) => {
      preparationCalls.push(args)
      return prepareCatalogRunParams(...args)
    },
    createCatalogToolSnapshot, dismissRunIntent,
    stageRunIntent: (...args) => {
      const staged = stageRunIntent(...args)
      stagedIntents.push(staged.intent)
      return staged
    },
    mintCorrelationId: () => String(stagedIntents.length + 1),
    track: () => {}, setRunErr: (message) => assert.fail(message),
    setError: (message) => assert.fail(message),
    setSelectedCatalogTool: () => {}, setLeftView: () => {},
  }
  if (shell === 'App') {
    Object.assign(env, r13StandaloneGuard())
    env.prepareRunParams = formBHook(source, 'prepareRunParams', env)
  }
  const arm = formBHook(source, shell === 'App' ? 'armDecision' : 'armCatalogDecision', env)
  let lastArmed
  const commit = (decision) => {
    decisions.push(decision)
    lastArmed = arm(decision)
    return lastArmed
  }
  env.commitCatalogDecision = commit
  env.catalog = { actions: { commitDecision: commit } }
  const request = formBHook(source, shell === 'App' ? 'onRequestCatalogRun' : 'requestCatalogRun', env)
  const requestSpy = (...args) => {
    requestCalls.push(args)
    return request(...args)
  }
  env.onRequestCatalogRun = requestSpy
  env.requestCatalogRun = requestSpy
  return { source, env, tools, arm, request: requestSpy, preparationCalls, requestCalls,
    decisions, stagedIntents, get lastArmed() { return lastArmed } }
}
function formBAssertComplete(h, optionIndex) {
  assert.deepEqual(h.requestCalls.at(-1)[optionIndex], { complete: true })
  assert.equal(h.decisions.at(-1).paramsComplete, true)
  assert.deepEqual(h.preparationCalls.at(-1)[4], { complete: true })
  assert.deepEqual(h.lastArmed.params, {})
  assert.deepEqual(h.lastArmed.runIntent.params, {})
  assert.equal('paramsComplete' in h.lastArmed.runIntent, false)
  assert.equal('paramsComplete' in h.lastArmed.runIntent.params, false)
}

describe('complete submission provenance', () => {
  it('FORMB10 App form provenance reaches preparation', () => {
    for (const component of ['NavRail', 'SolarSettingsForm', 'SolarStepEditor', 'SolarToolForm']) {
      const h = formBHarness('App')
      Object.assign(h.env, {
        solarFormTool: formBTool, RIBBON_RATIONALE: 'Ribbon',
        settingsRunRef: { current: null }, setSettingsRunResult: () => {},
      })
      const prop = component === 'NavRail' ? 'onRequestRun' : 'onSubmit'
      const submit = formBProp(appSource, component, prop, h.env)
      if (component === 'SolarSettingsForm') submit({})
      else submit(formBTool, {})
      formBAssertComplete(h, 4)
    }
    for (const name of ['onSubmitSolarFlowStep', 'onRunCombinerPlacement']) {
      const h = formBHarness('App')
      Object.assign(h.env, {
        RIBBON_RATIONALE: 'Ribbon', MAX_FLOW_STEPS: 20,
        solarFlowRetainedRef: { current: new Map() }, solarFlowRunRef: { current: null },
        setSolarFlowPending: () => {},
      })
      const submit = formBHook(appSource, name, h.env)
      if (name === 'onRunCombinerPlacement') assert.equal(submit({}), true)
      else submit(formBTool, {})
      formBAssertComplete(h, 4)
    }
  })

  it('FORMB11 ToolCast form provenance reaches preparation', () => {
    const h = formBHarness('ToolCast')
    formBProp(h.source, 'CapabilityCatalog', 'onRequestRun', h.env)(formBTool, {})
    formBAssertComplete(h, 2)
  })

  it('FORMB12 partial entry points remain partial', async () => {
    const scheduledScrolls = []
    for (const shell of ['App', 'ToolCast']) {
      const h = formBHarness(shell)
      const assertPartial = (armed) => {
        assert.deepEqual(armed.params, { nullable_size: 3 })
        assert.deepEqual(h.preparationCalls.at(-1)[4], { complete: false })
      }
      // Controller commits for router, slash, and alternative selections share the live arm.
      for (const decision of [
        { lane: 'run', tool: formBTool.name, params: {}, source: 'prompt' },
        slashDecision('/f', h.tools).decision,
        alternativeDecision({ alternatives: [] }, 'f'),
      ]) {
        assert.equal(decision.paramsComplete, undefined)
        assertPartial(h.arm(decision))
      }
      // Nonempty submitted values alone cannot imply completeness either.
      assertPartial(h.arm({ lane: 'run', tool: 'f', params: {}, source: 'catalog' }))
      if (shell === 'App') {
        // Execute the actual ribbon and tour call expressions, whose params are partial.
        for (const origin of ['ribbon', 'tour']) {
          const calls = []
          csuWalk(formBAst(appSource), (node) => {
            if (node.type !== 'CallExpression' || node.callee.name !== 'onRequestCatalogRun') return
            if (node.arguments[3]?.value !== origin || node.arguments.length !== 4) return
            if (origin === 'ribbon' && node.arguments[1]?.type !== 'NullLiteral') return
            calls.push(node)
          })
          assert.equal(calls.length, 1, `one partial ${origin} entry`)
          formBEvaluate(appSource, calls[0], {
            ...h.env, tool: formBTool, toolObj: formBTool,
            r: { params: {} }, RIBBON_RATIONALE: 'Ribbon',
          })
          assertPartial(h.lastArmed)
          assert.equal(h.decisions.at(-1).paramsComplete, false)
        }
      } else {
        h.request(formBTool, null)
        assertPartial(h.lastArmed)
        assert.equal(h.decisions.at(-1).paramsComplete, false)
      }
      // Execute author-after-publish using a resolved catalog row, keeping admission gates live.
      Object.assign(h.env, {
        sessionReady: true, loadCatalogTools: async () => h.tools,
        resolvePublishedCatalogTool: (_published, rows) => rows.find((row) => row.name === 'f'),
        setLastAuthoredTool: () => {}, showToast: (message) => assert.fail(JSON.stringify(message)),
        // App's onUseAuthored schedules a scroll through setTimeout and document; node:test has no document,
        // so the stub records the call instead of leaking a timer past the row.
        setTimeout: (callback) => { scheduledScrolls.push(callback); return 0 },
      })
      h.env.catalog.actions.loadTools = async () => h.tools
      await formBHook(h.source, shell === 'App' ? 'onUseAuthored' : 'useAuthoredTool', h.env)(formBTool)
      assert.equal(h.decisions.at(-1).paramsComplete, undefined)
      assertPartial(h.lastArmed)
    }
  })

  it('FORMB13 retry and resume preserve omission', async () => {
    for (const path of ['app-retry', 'app-resume', 'toolcast-retry']) {
      const h = formBHarness(path === 'toolcast-retry' ? 'ToolCast' : 'App')
      const previous = h.arm({ lane: 'run', tool: 'f', params: {}, paramsComplete: true })
      const execute = () => assert.fail('recovery must stage a fresh intent for confirmation')
      Object.assign(h.env, {
        lastRunRef: { current: { tool: formBTool, params: previous.params } },
        lastConfirmedRunRef: { current: { tool: formBTool, params: previous.params } },
        pendingRun: { tool: 'f', params: previous.params },
        preparePendingRun: async (load) => ({
          tool: (await load()).find((tool) => tool.name === 'f'),
          pending: { params: previous.params },
        }),
        getTools: async () => h.tools,
        onRun: execute, runCatalogTool: execute, runTool: execute, runToolAsync: execute,
      })
      const name = path === 'app-retry' ? 'onRetry'
        : path === 'app-resume' ? 'onResumePendingRun' : 'retryCatalogRun'
      await formBHook(h.source, name, h.env)()
      formBAssertComplete(h, path === 'toolcast-retry' ? 2 : 4)
      const next = h.lastArmed.runIntent
      assert.notEqual(next.intentId, previous.runIntent.intentId)
      assert.equal(h.env.runIntentStateRef.current.pending, next)
      assert.deepEqual(h.env.runIntentStateRef.current.consumedIds, [])
      // The former confirm card cannot authorize the newly staged recovery request.
      assert.equal(confirmRunIntent(h.env.runIntentStateRef.current, previous.runIntent).code, 'changed_intent')
      const confirmed = confirmRunIntent(h.env.runIntentStateRef.current, next)
      assert.equal(confirmed.ok, true)
      assert.deepEqual(confirmed.execution.params, {})
    }
  })
})

describe('W20-07b combiner workspace wiring', () => {
  const appNoComments = decomment(appSource)
  it('PRD6 App passes a catalog digest lookup built from its catalog rows to the workspace', () => {
    const mountStart = appNoComments.indexOf('<SolarWorkspaceTools')
    assert.ok(mountStart >= 0)
    const mount = appNoComments.slice(mountStart, appNoComments.indexOf('/>', mountStart))
    assert.ok(mount.includes('catalogDigestOf={catalogDigestOf}'))
    const start = appNoComments.indexOf('const catalogDigestOf = useCallback(')
    const end = appNoComments.indexOf('const onRunCombinerPlacement', start)
    assert.ok(start >= 0 && end > start)
    const body = appNoComments.slice(start, end).trim()
    assert.ok(body.includes('tools.find((tool) => tool.name === name)'))
    assert.ok(body.includes('createCatalogToolSnapshot(row).catalogDigest'))
    assert.ok(body.endsWith('}, [tools])'))
  })

  it('W20-07b mounts the placement callback on the existing workspace container', () => {
    const start = appNoComments.indexOf('<SolarWorkspaceTools')
    assert.ok(start >= 0)
    const mount = appNoComments.slice(start, appNoComments.indexOf('/>', start))
    assert.ok(mount.includes('onRunPlacement={onRunCombinerPlacement}'))
    r13WorkspaceGuard('onDrawingVersionChanged')
  })

  it('W20-07b resolves the catalog row and stages through the confirm strip without the rail', () => {
    const start = appNoComments.indexOf('const onRunCombinerPlacement = useCallback')
    const end = appNoComments.indexOf('const onSubmitSolarFlowStep', start)
    assert.ok(start >= 0 && end > start)
    const body = appNoComments.slice(start, end)
    assert.ok(body.includes("tools.find((tool) => tool.name === 'solar-combiners')"))
    const absent = body.indexOf('if (!row)')
    const message = body.indexOf("setRunErr('Combiner placement is not in this catalog.')")
    const refusal = body.indexOf('return false', absent)
    const stage = body.indexOf("return Boolean(onRequestCatalogRun(row, params, RIBBON_RATIONALE, 'ribbon', { complete: true })?.runIntent?.intentId)")
    assert.ok(absent >= 0 && message > absent && refusal > message && stage > refusal)
    assert.ok(body.includes('[onRequestCatalogRun, tools, refuseProjectSolar]'))
    const combinerGuard = body.indexOf("if (refuseProjectSolar('solar-combiners')) return false")
    assert.notEqual(combinerGuard, -1)
    assert.ok(combinerGuard < body.indexOf('tools.find('))
    assert.equal(body.includes('onSubmitSolarFlowStep('), false)
  })

  it('W20-07b guards successful and failed head reads and seats quietly when requested', () => {
    const start = appNoComments.indexOf('const seatCompletedVersion = useCallback')
    const end = appNoComments.indexOf('completedVersionRef.current = seatCompletedVersion', start)
    assert.ok(start >= 0 && end > start)
    const body = appNoComments.slice(start, end)
    assert.ok(body.includes('async (newVersion, envelope, options)'))
    const read = body.indexOf("await getDrawingIntake(mock, newVersion.drawing_id, 'head')")
    assert.ok(body.includes('const scopeCurrent = isScopeCurrent'))
    assert.match(body, /const current = \(\) => scopeCurrent\(\)\s+&& \(typeof options\?\.isCurrent !== 'function' \|\| options\.isCurrent\(\)\)/)
    assert.ok(body.includes('[intake, isScopeCurrent, markRefreshFailure, mock, versionUndoAction, recordCommittedUnreadableHead, seatVersion, showToast, projectSolarRuntime.complete]'))
    const guard = 'if (!current()) return false'
    const entryGuard = body.indexOf(guard)
    assert.ok(entryGuard > body.indexOf('const current =') && entryGuard < body.indexOf('let version ='))
    const mockCatch = body.indexOf('catch')
    const mockGuard = body.indexOf(guard, mockCatch)
    assert.ok(mockCatch >= 0 && mockGuard > mockCatch && mockGuard < body.indexOf('showToast(', mockCatch))
    const unreadable = body.indexOf('if (envelope?.result?.new_version_readable === false)')
    const unreadableGuard = body.indexOf(guard, unreadable)
    assert.ok(unreadable >= 0 && unreadableGuard > unreadable && unreadableGuard < body.indexOf('recordCommittedUnreadableHead(', unreadable))
    const successGuard = body.indexOf(guard, read)
    const seat = body.indexOf('seatVersion(', read)
    const accepted = body.indexOf('return true', seat)
    const caught = body.indexOf('catch', seat)
    const failureGuard = body.indexOf(guard, caught)
    const toast = body.indexOf('showToast(', caught)
    const failed = body.indexOf('markRefreshFailure(', caught)
    const rejected = body.indexOf('return false', failed)
    assert.ok(read >= 0 && successGuard > read && seat > successGuard && accepted > seat && caught > accepted)
    assert.ok(failureGuard > caught && toast > failureGuard && failed > toast && rejected > failed)
    assert.ok(body.slice(seat, accepted).includes('options?.announce === false ? null :'))
    assert.ok(body.slice(caught, failed).includes('if (options?.announce !== false) showToast'))
    assert.equal(body.split('return true').length, 2)
  })
})

function maskSeatCss(cssText) {
  const masked = cssText.split('')
  for (let i = 0; i < cssText.length; i += 1) {
    if (cssText.startsWith('/*', i)) {
      const end = cssText.indexOf('*/', i + 2)
      const stop = end < 0 ? cssText.length : end + 2
      for (; i < stop; i += 1) masked[i] = ' '
      i -= 1
    } else if (cssText[i] === '"' || cssText[i] === "'") {
      const quote = cssText[i]
      masked[i] = ' '
      for (i += 1; i < cssText.length; i += 1) {
        masked[i] = ' '
        if (cssText[i] === '\\') {
          i += 1
          if (i < cssText.length) masked[i] = ' '
        } else if (cssText[i] === quote) break
      }
    }
  }
  return masked.join('')
}

function seatCssStructure(cssText) {
  const css = maskSeatCss(cssText)
  const headers = []
  const rules = []
  const occurrences = []
  const failures = []
  let headerStart = 0
  for (let i = 0; i < css.length; i += 1) {
    if (css.startsWith('.solar-flow-seat', i)) occurrences.push({ index: i, headers: headers.slice() })
    if (css[i] === '{') {
      const header = css.slice(headerStart, i).trim()
      rules.push({ header, headers: headers.slice(), open: i })
      headers.push(header)
      headerStart = i + 1
    } else if (css[i] === '}') {
      if (headers.length === 0) failures.push('CSS closing brace has no opening brace')
      else headers.pop()
      headerStart = i + 1
    } else if (css[i] === ';') headerStart = i + 1
  }
  if (headers.length) failures.push('CSS opening braces remain unclosed')
  return { rules, occurrences, failures }
}

function seatRulePlacementFailures(cssText) {
  const { rules, occurrences, failures } = seatCssStructure(cssText)
  if (occurrences.length < 5) failures.push('seat rules must be present')
  for (const { index, headers } of occurrences) {
    if (!headers.some((header) => header.startsWith('@media '))) failures.push('seat occurrence outside media at ' + index)
  }
  for (const selector of [
    '.studio-shell .app[data-start-open="true"] .solar-flow-seat',
    '.studio-shell .app[data-surface="solar"] .workspace-card[data-cockpit-picking="1"] :is(.solar-flow-seat, .solar-flow-seat *)',
    '.studio-shell .app[data-surface="solar"] .workspace-card[data-cockpit-picking="1"] .solar-flow-seat',
  ]) {
    const matches = rules.filter(({ header }) => header === maskSeatCss(selector))
    if (matches.length !== 1) failures.push('expected one rule for ' + selector)
    for (const { headers } of matches) {
      if (!headers.some((header) => header.startsWith('@media ') && header.includes('min-width: 1024px') && !header.includes('max-width'))) {
        failures.push('rule must be inside unrestricted desktop media: ' + selector)
      }
    }
  }
  return failures
}

function seatChildRuleFailures(cssText) {
  const selector = '.studio-shell .workspace-card .solar-flow-seat > *'
  const css = maskSeatCss(cssText)
  const { rules, failures } = seatCssStructure(cssText)
  const matches = rules.filter(({ header }) => header === maskSeatCss(selector))
  if (matches.length !== 1) return failures.concat('expected exactly one direct-child seat rule, found ' + matches.length)
  const { headers, open } = matches[0]
  if (headers.length !== 1 || headers[0] !== '@media (min-width: 1024px)') {
    failures.push('the direct-child seat rule must sit directly inside @media (min-width: 1024px): ' + JSON.stringify(headers))
  }
  const close = css.indexOf('}', open + 1)
  const body = close < 0 ? null : css.slice(open + 1, close).trim()
  if (body !== 'flex: 0 0 auto;') failures.push('the direct-child seat rule must declare exactly flex: 0 0 auto; found ' + JSON.stringify(body))
  // No other rule that names the seat may size a flex item: a later or more specific one would win the cascade.
  const sizing = new Set(['flex', 'flex-grow', 'flex-shrink', 'flex-basis'])
  for (const other of rules) {
    if (other === matches[0] || other.header.startsWith('@')) continue
    if (![other.header, ...other.headers].some((header) => header.includes('.solar-flow-seat'))) continue
    const end = css.indexOf('}', other.open + 1)
    const declared = (end < 0 ? '' : css.slice(other.open + 1, end)).split(';').map((part) => part.split(':')[0].trim().toLowerCase())
    if (declared.some((name) => sizing.has(name))) failures.push('another seat rule sets a flex sizing property: ' + other.header)
  }
  return failures
}

describe('report object origin wiring', () => {
  it('mounts the origin bridge inside the object provider and passes its key to jobs', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const provider = live.search(/React\.createElement\(\s*DrawingObjectsProvider,/)
    const bridge = provider + live.slice(provider).search(/React\.createElement\(\s*DrawingOriginBridge,/)
    const shell = provider + live.slice(provider).search(/React\.createElement\(\s*SurfaceFrame,/)
    assert.ok(provider >= 0 && bridge > provider && shell > bridge)
    assert.match(live.slice(bridge, shell), /onChange: setResultDrawingKey/)
    assert.match(live, /drawingKey: resultDrawingKey/)
    assert.match(live, /\[resultDrawingKey, setResultDrawingKey\] = useState\(null\)/)
  })
  it('passes named navigation to the result panel and suppresses mismatched handles only', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const panel = live.search(/React\.createElement\(\s*ResultPanel,/)
    assert.ok(panel >= 0)
    assert.match(live.slice(panel, panel + 250), /navigation: viewNavigation/)
    assert.match(live, /typeof result\?\.origin\?\.drawingKey === "string" && result\.origin\.drawingKey\.length > 0 && resultDrawingKey && result\.origin\.drawingKey !== resultDrawingKey/)
    const overlay = live.slice(live.indexOf('const overlay ='), live.indexOf('const applied ='))
    assert.match(overlay, /!overlayStale/)
    assert.match(overlay, /resultDrawingMismatch && result\.overlay/)
    assert.match(overlay, /\.\.\.result\.overlay,\s*highlight_handles: \[\]/)
  })
})
describe('report overlay drawing identity', () => {
  const start = appSource.indexOf('const resultDrawingMismatch =')
  const end = appSource.indexOf('const applied =', start)
  assert.ok(start >= 0 && end > start, 'App overlay derivation exists')
  const derive = new Function('result', 'resultDrawingKey', 'overlayStale',
    appSource.slice(start, end) + '\nreturn overlay')

  it('keeps highlights after the index loads when origin is absent or has no key', () => {
    const overlay = { highlight_handles: ['AB'], markers: [{ pt: [1, 2] }] }
    for (const origin of [undefined, { drawingKey: null }, { drawingKey: '' }]) {
      const result = origin === undefined ? { overlay } : { overlay, origin }
      assert.equal(derive(result, 'engine:loaded-v1.dxf', false), overlay)
    }
  })

  it('suppresses only highlights for a known different origin and still respects stale overlays', () => {
    const overlay = { highlight_handles: ['AB'], markers: [{ pt: [1, 2] }], polylines: [] }
    const result = { overlay, origin: { drawingKey: 'engine:first-v1.dxf' } }
    assert.deepEqual(derive(result, 'engine:second-v1.dxf', false), { ...overlay, highlight_handles: [] })
    assert.equal(derive(result, 'engine:first-v1.dxf', false), overlay)
    assert.equal(derive(result, null, false), overlay)
    assert.equal(derive(result, 'engine:first-v1.dxf', true), null)
  })
})
const viewerSource = readFileSync(new URL('./components/Viewer.jsx', import.meta.url), 'utf8')
const occluderSource = decomment(readFileSync(new URL('./site/drawingOccluders.js', import.meta.url), 'utf8'))

describe('Conductor form wiring', () => {
  it('SZ23 the live ribbon branch routes conductors and sizing to the step editor', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const start = live.indexOf('["conductors", "sizing", "strings"].includes(solarSettingsFormChoice(')
    assert.ok(start >= 0)
    const branch = live.slice(start, start + 1600)
    assert.match(branch, /React.createElement\(\s*SolarStepEditor/)
    assert.match(branch, /readIntake: SOLAR_SETTINGS_LOADERS.readIntake/)
    assert.match(branch, /drawingVersion: catalogRunContext\?\.drawingVersion/)
    assert.match(branch, /onSubmit: \(tool, params\) => onRequestCatalogRun\(tool, params, RIBBON_RATIONALE, "ribbon", \{ complete: true \}\)/)
  })

  it('CF15 the ribbon conductor choice mounts the step editor with live context and loaders', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const start = live.indexOf('["conductors", "sizing", "strings"].includes(solarSettingsFormChoice(')
    assert.ok(start >= 0)
    const host = live.slice(start, start + 1600)
    assert.match(host, /React.createElement\(\s*SolarStepEditor/)
    assert.match(host, /row: solarFormTool/)
    assert.match(host, /drawingId: catalogRunContext\?\.drawingId/)
    assert.match(host, /drawingVersion: catalogRunContext\?\.drawingVersion/)
    assert.match(host, /projectId: catalogRunContext\?\.projectId/)
    assert.match(host, /readIntake: SOLAR_SETTINGS_LOADERS.readIntake/)
    assert.match(host, /onSubmit: \(tool, params\) => onRequestCatalogRun\(tool, params, RIBBON_RATIONALE, "ribbon", \{ complete: true \}\)/)
    assert.match(host, /onClose: \(\) => setSolarFormTool\(null\)/)
  })

  it('CF8 the rail editor receives project scope and CF14 overlays receive the tool name', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const rail = live.slice(live.indexOf('row: solarFlowEditor'), live.indexOf('row: solarFlowEditor') + 700)
    assert.match(rail, /projectId: catalogRunContext\?\.projectId/)
    const start = live.indexOf('catalogRunOverlays({ enabled')
    assert.ok(start >= 0)
    assert.match(live.slice(start, start + 220), /toolName: tool\?\.name/)
  })

  it('H12 the ribbon string choice keeps the step editor and generic fallback', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const choice = '["conductors", "sizing", "strings"].includes(solarSettingsFormChoice('
    assert.equal(live.split(choice).length - 1, 1)
    const start = live.indexOf(choice)
    const mount = live.slice(start).search(/React\.createElement\(\s*SolarStepEditor\b/)
    assert.ok(mount > 0 && mount < 1600)
    const fallback = live.slice(start + mount).search(/React\.createElement\(\s*SolarToolForm,/)
    assert.ok(fallback > 0)
  })
})

describe('Solar settings form wiring', () => {
  it('SF2 wiring the typed form mounts at the Solar form host behind its fence', () => {
    const host = appSource.indexOf("{ENV_CAD_EDIT && drafting && surfaceSlots.toolbar.profile === 'solar' && solarFormTool && (")
    const fence = appSource.indexOf('ENV_SOLAR_SETTINGS_FORM && solarSettingsFormChoice(', host)
    const typed = appSource.indexOf('<SolarSettingsForm', fence)
    const generic = appSource.indexOf('<SolarToolForm', host)
    assert.ok(host >= 0 && fence > host && typed > fence && generic > typed)
  })

  it('SF2 wiring prepareRunParams takes its overlays from catalogRunOverlays', () => {
    const start = appSource.indexOf('const prepareRunParams = useCallback')
    const end = appSource.indexOf('}, [selectedHandle])', start)
    assert.ok(start >= 0 && end > start)
    assert.ok(appSource.slice(start, end).includes('catalogRunOverlays({'))
    assert.ok(!appSource.includes('? { target_handle: selectedHandle, ...(isWrite ? { handle: selectedHandle } : {}) }'))
  })

  it('SF2 wiring the catalog controller context follows solarSettingsScope', () => {
    assert.match(appSource, new RegExp('catalogController\\.setContext\\(\\{\\s*solarBinding: undefined,\\s*authorityKey: undefined,\\s*catalogDiscovery: null,\\s*projectIntents: undefined,\\s*\\.\\.\\.\\(ENV_SOLAR_SETTINGS_FORM \\? solarSettingsScope\\(\\{\\s*enabled: ENV_SOLAR_SETTINGS_FORM,\\s*mock,\\s*profile: surfaceSlots\\.toolbar\\.profile,\\s*context: catalogRunContext\\s*\\}\\) : \\{\\}\\),\\s*\\}\\)'))
    assert.match(appSource, new RegExp('if \\(projectMode\\) \\{\\s+catalogController\\.setContext\\(\\{\\s+solarBinding: projectSolar\\.ready \\? projectSolar\\.scope\\.binding : null,\\s+authorityKey: projectSolar\\.ready \\? projectSolar\\.scope\\.authorityKey : null,\\s+projectIntents: PROJECT_SOLAR_INTENTS,'))
    assert.ok(!appSource.includes('catalogController.setContext(solarSettingsScope('))
    assert.equal(appSource.split('...(ENV_SOLAR_SETTINGS_FORM ? solarSettingsScope({').length - 1, 1)
  })

  it('SF2 wiring a settings submit ties the run to its own intent and drawing', () => {
    const formStart = appSource.indexOf('<SolarSettingsForm')
    assert.notEqual(formStart, -1)
    const marker = 'onSubmit={(params) => {'
    const submitStart = appSource.indexOf(marker, formStart)
    assert.ok(submitStart > formStart)
    const bodyStart = submitStart + marker.length - 1
    let depth = 1
    let bodyEnd = bodyStart + 1
    for (; bodyEnd < appSource.length && depth > 0; bodyEnd++) {
      if (appSource[bodyEnd] === '{') depth++
      if (appSource[bodyEnd] === '}') depth--
    }
    assert.equal(depth, 0, 'submit body must close')
    const submit = new Function('onRequestCatalogRun', 'solarFormTool', 'RIBBON_RATIONALE',
      'catalogRunContext', 'settingsRunRef', 'setSettingsRunResult', 'params',
      appSource.slice(bodyStart + 1, bodyEnd - 1))
    const solarFormTool = { tool: 'settings sentinel' }
    const params = { params: 'sentinel' }
    const rationale = { rationale: 'sentinel' }
    for (const [armed, context, expected] of [
      [{ runIntent: { intentId: 'i-1' } }, { drawingId: 'd1', drawingVersion: 3 },
        { intentId: 'i-1', drawingId: 'd1', drawingVersion: 3 }],
      [undefined, { drawingId: 'd1', drawingVersion: 3 }, null],
      [{ runIntent: {} }, { drawingId: 'd1', drawingVersion: 3 }, null],
      [{ runIntent: { intentId: 'i-2' } }, { drawingId: 'd2', drawingVersion: 7 },
        { intentId: 'i-2', drawingId: 'd2', drawingVersion: 7 }],
    ]) {
      const settingsRunRef = { current: { stale: true } }
      const resultCalls = []
      const requestCalls = []
      submit((...args) => { requestCalls.push(args); return armed }, solarFormTool, rationale,
        context, settingsRunRef, (value) => resultCalls.push(value), params)
      assert.deepEqual(settingsRunRef.current, expected)
      assert.deepEqual(resultCalls, [null])
      assert.equal(requestCalls.length, 1)
      assert.equal(requestCalls[0].length, 5)
      assert.equal(requestCalls[0][0], solarFormTool)
      assert.equal(requestCalls[0][1], params)
      assert.equal(requestCalls[0][2], rationale)
      assert.equal(requestCalls[0][3], 'ribbon')
    }
  })

  it('SF2 wiring any change of the open Solar form clears the settings run association', () => {
    const commentStart = appSource.indexOf('// The settings run result belongs to one open form')
    assert.notEqual(commentStart, -1)
    const marker = 'useLayoutEffect(() => {'
    const effectStart = appSource.indexOf(marker, commentStart)
    assert.ok(effectStart > commentStart)
    const hookStart = appSource.indexOf('useLayoutEffect(', commentStart)
    const effectLineStart = appSource.lastIndexOf('\n', hookStart) + 1
    const effectLineEnd = appSource.indexOf('\n', hookStart)
    assert.match(appSource.slice(effectLineStart, effectLineEnd === -1 ? appSource.length : effectLineEnd),
      new RegExp('^[ \\t]*useLayoutEffect\\(\\(\\) => \\{\\r?$'))
    const bodyStart = effectStart + marker.length - 1
    let depth = 1
    let bodyEnd = bodyStart + 1
    for (; bodyEnd < appSource.length && depth > 0; bodyEnd++) {
      if (appSource[bodyEnd] === '{') depth++
      if (appSource[bodyEnd] === '}') depth--
    }
    assert.equal(depth, 0, 'effect body must close')
    assert.equal(appSource.slice(bodyEnd, bodyEnd + 2), ', ')
    const dependencyEnd = appSource.indexOf(')', bodyEnd)
    assert.ok(dependencyEnd > bodyEnd)
    assert.equal(appSource.slice(bodyEnd + 2, dependencyEnd), '[solarFormTool]')
    const clear = new Function('ENV_SOLAR_SETTINGS_FORM', 'settingsRunRef', 'setSettingsRunResult',
      appSource.slice(bodyStart + 1, bodyEnd - 1))
    for (const enabled of [true, false]) {
      const association = { intentId: 'i-1' }
      const settingsRunRef = { current: association }
      const resultCalls = []
      clear(enabled, settingsRunRef, (value) => resultCalls.push(value))
      assert.equal(settingsRunRef.current, enabled ? null : association)
      assert.deepEqual(settingsRunRef.current, enabled ? null : { intentId: 'i-1' })
      assert.deepEqual(resultCalls, enabled ? [null] : [])
    }
    const compiled = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    assert.match(compiled, new RegExp('useLayoutEffect\\([\\s\\S]{0,300}settingsRunRef\\.current = null'))
    const compiledEffectStart = compiled.match(new RegExp('useLayoutEffect\\([\\s\\S]{0,300}settingsRunRef\\.current = null')).index
    const compiledLineStart = compiled.lastIndexOf('\n', compiledEffectStart) + 1
    assert.match(compiled.slice(compiledLineStart, compiledEffectStart), new RegExp('^\\s*$'))
  })

  it('SF2 wiring a confirmed settings run records its result for the form', () => {
    const node = formBHookNode(appSource, 'onConfirmCatalogRun')
    const body = appSource.slice(node.start, node.end)
    assert.ok(body.includes('settingsRunRef.current?.intentId === confirmed.execution.intentId'))
    assert.ok(body.includes('setSettingsRunResult('))
  })
})

describe('solar-ui-rail wiring', () => {
  it('passes the solar rail only under the engine flag on a drafting surface', () => {
    assert.match(appSource, new RegExp('solarRail: ENV_CAD_EDIT && drafting \\? \\{\\s*families: catalog\\.families, openName: solarFormTool\\?\\.name \\?\\? null, onOpenForm: onOpenSolarForm,?\\s*\\} : null'))
    const memo = appSource.slice(appSource.indexOf('const profileTabs = useMemo'), appSource.indexOf('const previousRibbonProfile'))
    const deps = memo.slice(memo.lastIndexOf('}, ['))
    for (const dependency of ['catalog.families', 'solarFormTool', 'drafting', 'onOpenSolarForm']) assert.ok(deps.includes(dependency))
    assert.ok(memo.includes('solar: { status: solarRoutesStatus, shown: showSolarStrings'))
  })

  it('mounts SolarToolForm before the drafting ribbon under the engine flag', () => {
    assert.ok(appSource.includes("{ENV_CAD_EDIT && drafting && surfaceSlots.toolbar.profile === 'solar' && solarFormTool && ("))
    const card = appSource.indexOf('className="workspace-card enter"')
    const form = appSource.indexOf('<SolarToolForm')
    const ribbon = appSource.indexOf('{studioShell && surfaceSlots.toolbar.ribbon && studioRibbonHost && createPortal(')
    assert.ok(card >= 0 && form > card && ribbon > form)
    assert.match(appSource.slice(form, ribbon), /key=\{solarFormTool\.name\}/)
    assert.ok(appSource.includes("activeRibbonTab === 'solar' ? ['solar-panels']"))
    assert.ok(appSource.includes('id="cockpit-solar-panels-slot"'))
  })

  it('commits the form through the catalog run path', () => {
    const form = appSource.slice(appSource.indexOf('<SolarToolForm'), appSource.indexOf('{/* W4c-V1: the drafting ribbon'))
    assert.ok(form.includes("onSubmit={(tool, params) => onRequestCatalogRun(tool, params, RIBBON_RATIONALE, 'ribbon', { complete: true })}"))
    assert.ok(form.includes('onClose={() => setSolarFormTool(null)}'))
    assert.ok(appSource.includes('const [solarFormTool, setSolarFormTool] = useState(null)'))
  })
})

describe('Solar step rail wiring', () => {
  const condition = "{ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting && surfaceSlots.toolbar.profile === 'solar' && ("

  it('FR wiring the rail mounts once, behind its fence, after the Solar form host and before the ribbon', () => {
    const host = appSource.indexOf("{ENV_CAD_EDIT && drafting && surfaceSlots.toolbar.profile === 'solar' && solarFormTool && (")
    const generic = appSource.indexOf('<SolarToolForm', host)
    const mount = appSource.indexOf(condition)
    const rail = appSource.indexOf('<SolarFlowRail', mount)
    const ribbon = appSource.indexOf('{/* W4c-V1: the drafting ribbon')
    assert.ok(host >= 0 && generic > host && mount > generic && rail > mount && ribbon > rail)
    assert.equal(appSource.split('<SolarFlowRail').length, 2)
    assert.equal(appSource.split(condition).length, 2)
    assert.ok(appSource.slice(rail, ribbon).includes('families={catalog.families}'))
  })

  it('FR wiring the rail flag is the first operand so a flag-off build folds the mount away', () => {
    const mount = appSource.indexOf(condition)
    assert.ok(mount >= 0)
    const operands = appSource.slice(mount + 1, appSource.indexOf(' && (', mount)).split(' && ')
    assert.equal(operands[0], 'ENV_SOLAR_FLOW_RAIL')
    for (const operand of ['ENV_CAD_EDIT', 'ENV_SOLAR_SETTINGS_FORM', 'drafting', "surfaceSlots.toolbar.profile === 'solar'"]) {
      assert.ok(operands.includes(operand), `${operand} must gate the rail`)
    }
  })

  it('FR wiring a step submit arms through the catalog run path and never runs a tool', () => {
    const node = formBHookNode(appSource, 'onSubmitSolarFlowStep')
    const body = appSource.slice(node.start, node.end)
    assert.ok(body.includes("onRequestCatalogRun(row, params, RIBBON_RATIONALE, 'ribbon', { complete: true })"))
    assert.ok(!/\brunTool(Async)?\(/.test(body))
  })

  it('FR wiring a confirmed step run records its outcome from its own settle, under the rail flag', () => {
    const node = formBHookNode(appSource, 'onConfirmCatalogRun')
    const body = appSource.slice(node.start, node.end)
    const fence = body.indexOf('if (ENV_SOLAR_FLOW_RAIL) {', body.indexOf('const runPromise = onRun('))
    assert.ok(fence > body.indexOf('const runPromise = onRun('))
    assert.ok(body.indexOf('staged?.intentId === intentId', fence) > fence)
    assert.ok(body.indexOf('solarFlowRecordRun(previous, flowRun, envelope)', fence) > fence)
  })

  it('CORR1 wiring App passes the ribbon opener predicate and the families drawing id to the rail', () => {
    const opener = 'ENV_SOLAR_SETTINGS_FORM && !mock && catalogRunContext?.projectId === null ? canOpenSolarSettingsForm : undefined'
    assert.ok(appSource.includes(`solarTypedForm: ${opener},`))
    const rail = appSource.indexOf('<SolarFlowRail')
    assert.ok(rail >= 0)
    const props = appSource.slice(rail, appSource.indexOf('/>', rail))
    assert.ok(props.includes(`openSettingsForm={${opener}}`))
    assert.ok(props.includes('familiesDrawingId={solarFlowFamiliesDrawingId}'))
    const record = appSource.indexOf('setSolarFlowFamiliesDrawingId(scope.drawingId ?? null)')
    const scope = appSource.lastIndexOf('const scope = solarSettingsScope({ enabled: ENV_SOLAR_SETTINGS_FORM, mock, profile: surfaceSlots.toolbar.profile, context: catalogRunContext })', record)
    const handed = appSource.indexOf('...(ENV_SOLAR_SETTINGS_FORM ? solarSettingsScope({')
    assert.equal(appSource.indexOf('...(ENV_SOLAR_SETTINGS_FORM ? solarSettingsScope({', handed + 1), -1)
    assert.ok(handed >= 0 && scope > handed && record > scope)
    assert.match(appSource.slice(handed, record), new RegExp('if \\(projectMode\\) \\{\\s+setSolarFlowFamiliesDrawingId\\(null\\)\\s+return'))
    assert.ok(appSource.includes('solarBinding: projectSolar.ready ? projectSolar.scope.binding : null'))
    assert.ok(appSource.includes('authorityKey: projectSolar.ready ? projectSolar.scope.authorityKey : null'))
  })

  it('CORR1 wiring the dismiss path and the refused confirms clear solarFlowPending', () => {
    const start = appSource.indexOf('const clearSolarFlowStaged = useCallback(')
    const end = appSource.indexOf('}, [])', start)
    assert.ok(start >= 0 && end > start)
    const clear = new Function('solarFlowRunRef', 'setSolarFlowPending',
      `return ${appSource.slice(start + 'const clearSolarFlowStaged = useCallback('.length, end + 1)}`)
    for (const [staged, intentId, cleared] of [
      [{ intentId: 'i-1', tool: 'solar-homeruns' }, null, true],
      [{ intentId: 'i-1', tool: 'solar-homeruns' }, 'i-1', true],
      [{ intentId: 'i-1', tool: 'solar-homeruns' }, 'i-2', false],
      [{ intentId: 'i-1', tool: 'solar-homeruns', confirmed: true }, null, false],
      [null, null, false],
    ]) {
      const ref = { current: staged }
      const pending = []
      clear(ref, (value) => pending.push(value))(intentId)
      assert.deepEqual(pending, cleared ? [null] : [])
      assert.equal(ref.current, cleared ? null : staged)
    }
    const dismiss = appSource.slice(appSource.indexOf('const onDismissSolarFlowRoute = useCallback'),
      appSource.indexOf('}, [clearSolarFlowStaged, dismissRoute])'))
    assert.ok(dismiss.indexOf('clearSolarFlowStaged()') >= 0 && dismiss.indexOf('dismissRoute()') > dismiss.indexOf('clearSolarFlowStaged()'))
    assert.ok(appSource.includes('onDismiss={ENV_SOLAR_FLOW_RAIL ? onDismissSolarFlowRoute : dismissRoute}'))
    assert.ok(appSource.includes('onDismissRoute: () => (ENV_SOLAR_FLOW_RAIL ? onDismissSolarFlowRoute() : dismissRoute()),'))
    const confirmNode = formBHookNode(appSource, 'onConfirmCatalogRun')
    const body = appSource.slice(confirmNode.start, confirmNode.end)
    const fence = body.indexOf('if (ENV_SOLAR_FLOW_RAIL) {')
    const standaloneFailures = body.slice(body.indexOf('toolSnapshot = createCatalogToolSnapshot(currentTool)'))
    const clears = [...standaloneFailures.matchAll(/if \(ENV_SOLAR_FLOW_RAIL\) clearSolarFlowStaged\(intent\?\.intentId \?\? null\)\r?\n\s*return\r?\n/g)]
    assert.equal(clears.length, 2)
    assert.ok(clears.every((match) => match.index + body.indexOf('toolSnapshot = createCatalogToolSnapshot(currentTool)') < fence))
    const guards = r13Find((node) => node.type === 'IfStatement' && node.test.type === 'CallExpression'
      && node.test.callee.name === 'refuseProjectSolar', confirmNode)
    assert.equal(guards.length, 2)
    for (const guard of guards) {
      const branch = appSource.slice(guard.start, guard.end)
      assert.ok(branch.includes("dismissRoute({ outcome: 'invalidated' })"))
      assert.ok(branch.includes('clearSolarFlowStaged(intent?.intentId ?? null)'))
    }
    const effect = appSource.slice(appSource.indexOf('const onDismissSolarFlowRoute = useCallback'))
    assert.ok(effect.includes("route?.runIntent?.intentId !== staged.intentId) clearSolarFlowStaged(staged.intentId)"))
  })

  it('FL15 App closes the step editor and Solar settings form on a flow switch', () => {
    const rail = appSource.indexOf('<SolarFlowRail')
    const props = appSource.slice(rail, appSource.indexOf('/>', rail))
    assert.ok(props.includes('onFlowChange={onSolarFlowChange}'))
    assert.ok(props.includes('onOpenStep={onOpenSolarFlowStep}'))
    assert.equal(appSource.split('onFlowChange').length - 1, 1)
    const change = appSource.indexOf('const onSolarFlowChange = useCallback((next) => {')
    assert.notEqual(change, -1)
    const end = appSource.indexOf('}, [onCloseSolarFlowStep])', change)
    assert.notEqual(end, -1)
    const body = appSource.slice(change, end)
    assert.ok(body.includes('setSolarFlow(solarFlowId(next))'))
    assert.match(body, /onCloseSolarFlowStep\(\)/)
    assert.match(body, /setSolarFormTool\(null\)/)
  })

  it('W20 mounts one live workspace container beside the rail under the same Solar fence', () => {
    const fence = appSource.indexOf(condition)
    const rail = appSource.indexOf('<SolarFlowRail', fence)
    const tools = appSource.indexOf('<SolarWorkspaceTools', rail)
    const editor = appSource.indexOf('{solarFlowEditor && (', rail)
    assert.ok(fence >= 0 && rail > fence && tools > rail && editor > tools)
    assert.equal(appSource.split('<SolarWorkspaceTools').length, 2)
    const host = appSource.slice(fence, tools)
    assert.ok(host.includes('<div className="solar-flow-host">'))
    assert.match(host, new RegExp('workspacePanelsByFlow=\\{\\s*!mock && catalogRunContext\\?\\.drawingId\\s*\\? SolarWorkspaceTools\\.workspacePanelsByFlow\\s*: undefined\\s*\\}'))
    assert.ok(host.slice(host.indexOf('/>', host.indexOf('<SolarFlowRail'))).includes('{!mock && ('))
    const props = appSource.slice(tools, appSource.indexOf('/>', tools))
    for (const binding of [
      'drawingId={catalogRunContext?.drawingId ?? null}',
      'projectId={catalogRunContext?.projectId ?? null}',
      'drawingVersion={catalogRunContext?.drawingVersion ?? null}',
      'flow={solarFlow}', 'checkoutHeld={heldByUs}', 'busy={!!running}',
      'onPhysicalHeadChanged={() => loadCatalog()}',
    ]) assert.ok(props.includes(binding), binding)
    r13WorkspaceGuard('getCheckoutCapability')
    r13WorkspaceGuard('onDrawingVersionChanged')
    const { branch } = r13ProjectHosts()
    assert.ok(r13Find((node) => node === r13Workspace(), branch.alternate).length === 1)
  })

  it('GP5-17 live drawing rail receives the original guarded workspace registry', () => {
    const rail = appSource.indexOf('<SolarFlowRail')
    const props = appSource.slice(rail, appSource.indexOf('/>', rail))
    assert.match(props, new RegExp('workspacePanelsByFlow=\\{\\s*!mock && catalogRunContext\\?\\.drawingId\\s*\\? SolarWorkspaceTools\\.workspacePanelsByFlow\\s*: undefined\\s*\\}'))
    assert.equal(appSource.split('<SolarWorkspaceTools').length, 2)
  })

  it('W20 resets the selected flow when the rail mount predicate becomes false', () => {
    assert.ok(appSource.includes('const [solarFlow, setSolarFlow] = useState(DEFAULT_SOLAR_FLOW)'))
    assert.ok(appSource.includes("if (!(ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting && surfaceSlots.toolbar.profile === 'solar'))"))
    const start = appSource.indexOf("if (!(ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting")
    const reset = appSource.slice(start, appSource.indexOf('}, [drafting, surfaceSlots.toolbar.profile])', start))
    assert.ok(reset.includes('setSolarFlow(DEFAULT_SOLAR_FLOW)'))
  })

  it('SEAT wiring W1 wraps the form and flow hosts once before the ribbon', () => {
    const open = '<SolarFlowSeat seated={solarFlowSeated}>'
    const close = '</SolarFlowSeat>'
    assert.equal(appSource.split(open).length - 1, 1)
    assert.equal(appSource.split(close).length - 1, 1)
    const start = appSource.indexOf(open)
    const host = appSource.indexOf("{ENV_CAD_EDIT && drafting && surfaceSlots.toolbar.profile === 'solar' && solarFormTool && (")
    const editor = appSource.indexOf('{solarFlowEditor && (', host)
    const end = appSource.indexOf(close)
    assert.ok(start >= 0 && start < host && end > editor)
    assert.ok(end < appSource.indexOf('{/* W4c-V1: the drafting ribbon'))
    assert.ok(appSource.includes("import SolarFlowSeat from './solar/SolarFlowSeat.jsx'"))
  })

  it('SEAT wiring W2 uses the complete rail-first predicate and retains the single fence', () => {
    assert.ok(appSource.includes("const solarFlowSeated = ENV_SOLAR_FLOW_RAIL && ENV_CAD_EDIT && ENV_SOLAR_SETTINGS_FORM && drafting && surfaceSlots.toolbar.profile === 'solar'"))
    assert.equal(appSource.split(condition).length - 1, 1)
  })

  it('SEAT wiring W3 seats the panel beside the workbench and preserves Start and picking', () => {
    const css = readFileSync(new URL('./site/cockpit.css', import.meta.url), 'utf8').split('\r').join('')
    assert.equal(css.split('\n').find((line) => line.trim()), '.viewer-marquee {')
    const selector = '.studio-shell .app[data-surface="solar"] .solar-flow-seat {'
    const rules = []
    for (let start = css.indexOf(selector); start !== -1; start = css.indexOf(selector, start + selector.length)) {
      const end = css.indexOf('}', start)
      rules.push({ start, body: css.slice(start + selector.length, end) })
    }
    const fixedRules = rules.filter(({ body }) => body.includes('position: fixed'))
    assert.equal(fixedRules.length, 1)
    const { start, body: rule } = fixedRules[0]
    for (const value of ['position: fixed', 'right: 12px', 'top: calc(var(--ck-canvas-top-live) + 156px)', 'max-height: calc(100dvh - var(--ck-canvas-top-live) - 156px - 122px)']) assert.ok(rule.includes(value))
    const fixed = css.indexOf('top: calc(var(--ck-canvas-top-live) + 36px)')
    const workbench = css.lastIndexOf('.cad-edit-workbench {', fixed)
    assert.ok(workbench >= 0 && start > fixed && start < css.indexOf('/* ---- y 880-905: the command line'))
    assert.ok(css.includes('.studio-shell .app[data-start-open="true"] .solar-flow-seat { visibility: hidden; }'))
    assert.ok(css.includes('.studio-shell .app[data-surface="solar"] .workspace-card[data-cockpit-picking="1"] :is(.solar-flow-seat, .solar-flow-seat *) { pointer-events: none; }'))
    assert.ok(css.includes('.studio-shell .app[data-surface="solar"] .workspace-card[data-cockpit-picking="1"] .solar-flow-seat { opacity: 0.42; }'))
  })

  it('SEAT wiring W4 every seat rule sits inside a media block', () => {
    const source = readFileSync(new URL('./site/cockpit.css', import.meta.url), 'utf8')
    assert.deepEqual(seatRulePlacementFailures(source), [])
  })

  it('SEAT wiring W6 rejects misplaced Start rules while ignoring quoted braces', () => {
    const source = readFileSync(new URL('./site/cockpit.css', import.meta.url), 'utf8')
    const startRule = '.studio-shell .app[data-start-open="true"] .solar-flow-seat { visibility: hidden; }'
    assert.equal(source.split(startRule).length - 1, 1)
    const withoutStart = source.replace(startRule, '')
    const narrowHeader = '@media (max-width: 1023px) {'
    assert.ok(withoutStart.includes(narrowHeader))
    const narrow = withoutStart.replace(narrowHeader, narrowHeader + '\n' + startRule)
    const spoofed = withoutStart + '\n.probe::before { content: ";@media (min-width: 1024px) { .dummy {"; }\n'
      + startRule + '\n.probe::after { content: "}}"; }\n'
    const print = withoutStart + '\n@media print {\n' + startRule + '\n}\n'
    for (const [name, mutated] of [['narrow', narrow], ['quoted spoof', spoofed], ['print', print]]) {
      assert.ok(seatRulePlacementFailures(mutated).length > 0, name)
    }
    assert.deepEqual(seatRulePlacementFailures(source + '\n.probe::before { content: "{"; }\n'), [])
  })

  it('SEAT wiring W7 confines seat rules to desktop or bounded phone media', () => {
    const source = readFileSync(new URL('./solar/solarFlow.css', import.meta.url), 'utf8')
    const { occurrences, failures } = seatCssStructure(source)
    assert.deepEqual(failures, [])
    assert.ok(occurrences.length > 0, 'seat material rules must be present')
    for (const { index, headers } of occurrences) {
      assert.ok(headers.some((header) => header === '@media (min-width: 1024px)' || header === '@media (max-width: 599px)'), 'seat material outside desktop or phone media at ' + index)
    }
  })

  it('SEAT wiring W8 the seat scrolls instead of shrinking a direct child', () => {
    const source = readFileSync(new URL('./solar/solarFlow.css', import.meta.url), 'utf8')
    assert.deepEqual(seatChildRuleFailures(source), [])
    const rule = '.studio-shell .workspace-card .solar-flow-seat > * { flex: 0 0 auto; }'
    const outer = '@media (min-width: 1024px) {'
    assert.equal(source.split(rule).length - 1, 1)
    assert.equal(source.split(outer).length - 1, 1)
    const without = source.replace(rule, '')
    const swap = (body) => source.replace(rule, rule.replace('{ flex: 0 0 auto; }', body))
    for (const [name, mutated] of [
      ['rule removed', without],
      ['rule outside media', without + '\n' + rule + '\n'],
      ['outer media narrow only', source.replace(outer, '@media (max-width: 1023px) {')],
      ['outer media widened by a comma query', source.replace(outer, '@media (min-width: 1024px), (orientation: portrait) {')],
      ['rule nested in a narrow query', source.replace(rule, '@media (max-width: 1023px) { ' + rule + ' }')],
      ['second identical rule', source.replace(rule, rule + '\n' + rule)],
      ['declaration changed', swap('{ flex: 1 1 auto; }')],
      ['declaration removed', swap('{ }')],
      ['declaration undone by a later one', swap('{ flex: 0 0 auto; flex-shrink: 1; }')],
    ]) {
      assert.ok(seatChildRuleFailures(mutated).length > 0, name)
    }
    assert.deepEqual(seatChildRuleFailures(source + '\n.probe::before { content: "{"; }\n'), [])
    const seat = '.studio-shell .workspace-card .solar-flow-seat'
    const after = (text) => source.replace(rule, rule + '\n' + text)
    for (const [name, mutated] of [
      ['a later twin spelled without the space', after(seat + ' >* { flex: 1 1 auto; }')],
      ['a more specific child rule', after(seat + ' > .solar-workspace-announce { flex: 1 1 auto; }')],
      ['a first-child rule', after(seat + ' > *:first-child { flex-shrink: 1; }')],
      ['a descendant rule that also matches a direct child', after(seat + ' * { flex-grow: 1; }')],
      ['a nested rule under the seat', after(seat + ' { & > * { flex-basis: 0; } }')],
      ['a twin in a block that also applies below the boundary', source + '\n@media (min-width: 1024px), (max-width: 1023px) {\n' + seat + ' >* { flex: 0 0 auto; }\n}\n'],
    ]) {
      const found = seatChildRuleFailures(mutated)
      assert.equal(found.length, 1, name)
      assert.ok(found[0].startsWith('another seat rule sets a flex sizing property: '), name)
    }
    // The scan reads this stylesheet only, judges only rules that name the seat, and only the four sizing properties.
    assert.deepEqual(seatChildRuleFailures(after(seat + ' .probe { flex-wrap: wrap; flex-direction: row; flex-flow: row; }')), [])
    assert.deepEqual(seatChildRuleFailures(source + '\n.probe { flex: 1 1 auto; }\n'), [])
  })

  it('SEAT wiring W5 the overview yields in the narrow desktop band', () => {
    const css = readFileSync(new URL('./site/cockpit.css', import.meta.url), 'utf8').split('\r').join('')
    const mediaBlock = (query) => {
      const start = css.indexOf(query)
      assert.ok(start >= 0, query)
      const open = css.indexOf('{', start + query.length)
      assert.ok(open >= 0)
      let depth = 1
      let end = open + 1
      for (; end < css.length && depth > 0; end += 1) {
        if (css[end] === '{') depth += 1
        else if (css[end] === '}') depth -= 1
      }
      assert.equal(depth, 0)
      return css.slice(open + 1, end - 1)
    }
    const band = mediaBlock('@media (min-width: 1024px) and (max-width: 1439px)')
    assert.ok(band.includes('.studio-shell .app[data-surface="solar"]:has(.solar-flow-seat):has(.properties-dock) .cad-overview { display: none; }'))
    const narrow = mediaBlock('@media (max-width: 1023px)')
    assert.ok(narrow.includes('.studio-shell .app[data-surface="solar"] .solar-flow-seat { display: contents; }'))
  })
})

// The command dock grows upward while the engine status line shows, so the result block seated just above it
// must rise by the same amount. The amount is derived here from the three stylesheets that produce it.
const DOCK_APP = '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"])'
const DOCK_RISE_RULE = DOCK_APP + ':has(#cockpit-engine-status-slot:not(:empty))'
const DOCK_WIDE = '@media (min-width: 1024px)'
const DOCK_TABLET = '@media (min-width: 600px) and (max-width: 1023px) and (min-height: 500px)'
const DOCK_TABLET_FRAME = '@media (max-width: 1023px) and (min-height: 500px)'
const DOCK_FOLD = '@media (max-height: 760px)'
const DOCK_RESERVATION = 'var(--tb-r, 100px)'

// Comments blanked, quoted text kept: a selector is compared with its attribute values intact.
function maskDockComments(cssText) {
  const masked = cssText.split('')
  for (let i = 0; i < cssText.length; i += 1) {
    if (cssText.startsWith('/*', i)) {
      const end = cssText.indexOf('*/', i + 2)
      const stop = end < 0 ? cssText.length : end + 2
      for (; i < stop; i += 1) masked[i] = ' '
      i -= 1
    } else if (cssText[i] === '"' || cssText[i] === "'") {
      const quote = cssText[i]
      for (i += 1; i < cssText.length; i += 1) {
        if (cssText[i] === '\\') i += 1
        else if (cssText[i] === quote) break
      }
    }
  }
  return masked.join('')
}

function dockDeclarations(cssText) {
  const css = maskSeatCss(cssText)
  const quoted = maskDockComments(cssText)
  const { rules, failures } = seatCssStructure(cssText)
  const found = rules.filter(({ header }) => !header.startsWith('@')).map((rule) => {
    const close = css.indexOf('}', rule.open + 1)
    const start = Math.max(css.lastIndexOf('{', rule.open - 1), css.lastIndexOf('}', rule.open - 1), css.lastIndexOf(';', rule.open - 1)) + 1
    const declared = new Map()
    for (const part of (close < 0 ? '' : css.slice(rule.open + 1, close)).split(';')) {
      const colon = part.indexOf(':')
      if (colon > 0) declared.set(part.slice(0, colon).trim().toLowerCase(), part.slice(colon + 1).trim())
    }
    return { selector: dockSelector(quoted.slice(start, rule.open)), headers: rule.headers.map(dockHeader), declared }
  })
  return { rules: found, failures }
}

const dockHeader = (header) => header.replace(/\s+/g, ' ').trim()

// One spelling per selector: outside quoted text a run of whitespace is one space, and the spaces a selector
// does not need (around a combinator or a comma, just inside a bracket) are dropped. Quoted text is kept as written.
function dockSelector(text) {
  const parts = []
  let plain = ''
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i]
    if (ch !== '"' && ch !== "'") {
      plain += ch
      continue
    }
    const start = i
    for (i += 1; i < text.length; i += 1) {
      if (text[i] === '\\') i += 1
      else if (text[i] === ch) break
    }
    parts.push(plain, text.slice(start, i + 1))
    plain = ''
  }
  parts.push(plain)
  const tidy = (part) => part.replace(/\s+/g, ' ').replace(/ ?([>+~,]) ?/g, '$1').replace(/([(\[]) /g, '$1').replace(/ ([)\]])/g, '$1')
  return parts.map((part, index) => (index % 2 ? part : tidy(part))).join('').trim()
}

// The compound each selector in a list ends on: the element the rule styles.
function dockSubjects(selector) {
  const subjects = []
  let depth = 0
  let quote = ''
  let subject = ''
  for (let i = 0; i < selector.length; i += 1) {
    const ch = selector[i]
    if (quote) {
      subject += ch
      if (ch === '\\') {
        i += 1
        subject += selector[i] ?? ''
      } else if (ch === quote) quote = ''
    } else if (ch === '"' || ch === "'") {
      quote = ch
      subject += ch
    } else if (depth === 0 && ch === ',') {
      subjects.push(subject)
      subject = ''
    } else if (depth === 0 && (ch === ' ' || ch === '>' || ch === '+' || ch === '~')) subject = ''
    else {
      if (ch === '(' || ch === '[') depth += 1
      else if (ch === ')' || ch === ']') depth -= 1
      subject += ch
    }
  }
  subjects.push(subject)
  return subjects
}

const DOCK_SLOT_NAME = /#cockpit-engine-status-slot(?![\w-])/
const DOCK_LINE_NAME = /\.cockpit-engine-status(?![\w-])/
// A declaration that can make the box it lands on taller.
const dockAddsHeight = (name) => name.startsWith('padding') || name.startsWith('margin') || name.endsWith('height')
  || (name.startsWith('border') && !name.endsWith('-radius') && !name.endsWith('-color'))

function dockPx(value) {
  const match = /^(-?\d+(?:\.\d+)?)px$/.exec(String(value ?? '').trim())
  return match ? Number(match[1]) : NaN
}

// The top and bottom of a padding shorthand of one to four lengths.
function dockVerticalPadding(value) {
  const parts = String(value ?? '').trim().split(/\s+/).filter(Boolean).map((part) => (part === '0' ? 0 : dockPx(part)))
  if (parts.length < 1 || parts.length > 4 || parts.some((part) => !(part >= 0))) return NaN
  return parts[0] + (parts.length >= 3 ? parts[2] : parts[0])
}

// otherSheets: [name, text] for every other stylesheet the app loads; none of them may set the rise.
function dockClearanceFailures(cockpitCss, baseCss, structuralCss, otherSheets = []) {
  const cockpit = dockDeclarations(cockpitCss)
  const base = dockDeclarations(baseCss)
  const structural = dockDeclarations(structuralCss)
  const failures = [...cockpit.failures, ...base.failures, ...structural.failures]
  // A rule is found by its selector, attribute values included, inside exactly the named blocks. Spacing and
  // comments inside a selector or a block header are not part of either.
  const find = (sheet, selector, headers, what) => {
    const wanted = JSON.stringify(headers.map(dockHeader))
    const matches = sheet.rules.filter((rule) => rule.selector === dockSelector(selector) && JSON.stringify(rule.headers) === wanted)
    if (matches.length !== 1) failures.push('expected one ' + what + ', found ' + matches.length)
    return matches.length === 1 ? matches[0] : { declared: new Map() }
  }
  const one = (sheet, selector, headers, what) => find(sheet, selector, headers, what).declared
  // The dock's own spacing above the status slot: its flex gap and the sibling margin both apply.
  const gap = dockPx(one(base, '.bar-dock', [], 'top-level dock rule in styles.css').get('gap'))
  const sibling = dockPx(one(structural, '.bar-dock > * + *', [], 'dock sibling rule in structural.css').get('margin-top'))
  // An empty slot takes no room in either layout, so each rise is the populated slot's whole contribution.
  for (const [headers, what] of [[[DOCK_WIDE], 'wide'], [[DOCK_TABLET], 'tablet']]) {
    if (one(cockpit, '#cockpit-engine-status-slot:empty', headers, what + ' empty slot rule').get('display') !== 'none') {
      failures.push('the ' + what + ' empty status slot must take no room')
    }
  }
  // Wide frame: one line of text plus its padding above and below, and nothing else that adds height.
  const wideLineRule = find(cockpit, '.studio-shell .cockpit-engine-status', [DOCK_WIDE], 'wide status line rule')
  const wideLine = wideLineRule.declared
  const wideHeight = Number((/\/(\d+(?:\.\d+)?)px(?:\s|$)/.exec(wideLine.get('font') ?? '') ?? [])[1])
  const padding = dockVerticalPadding(wideLine.get('padding'))
  if (wideLine.get('white-space') !== 'nowrap') failures.push('the wide status line must stay one line')
  if (wideLine.get('margin') !== '0') failures.push('the wide status line must carry no margin')
  for (const name of wideLine.keys()) {
    if (name.startsWith('padding-') || name.startsWith('margin-') || name.startsWith('border') || name.endsWith('height')) failures.push('the wide status line must not declare ' + name)
  }
  // 600 to 1023: one fixed line, no padding, no margin.
  const tabletLineRule = find(cockpit, '.studio-shell .cockpit-engine-status', [DOCK_TABLET], 'tablet status line rule')
  const tabletLine = tabletLineRule.declared
  const tabletHeight = dockPx(tabletLine.get('line-height'))
  if (tabletLine.get('white-space') !== 'nowrap') failures.push('the tablet status line must stay one line')
  if (tabletLine.get('margin') !== '0') failures.push('the tablet status line must carry no margin')
  if ([...tabletLine.keys()].some((name) => name.startsWith('padding'))) failures.push('the tablet status line must carry no padding')
  for (const name of tabletLine.keys()) {
    if (name.startsWith('margin-') || name.startsWith('border') || name === 'font' || (name.endsWith('height') && name !== 'line-height')) failures.push('the tablet status line must not declare ' + name)
  }
  // Nothing else gives the slot or the status line height: any other rule in the three stylesheets that styles
  // either one, or is conditional on either one, is refused a declaration that makes a box taller.
  for (const [sheet, sheetName] of [[cockpit, 'cockpit.css'], [base, 'styles.css'], [structural, 'structural.css']]) {
    for (const rule of sheet.rules) {
      if (rule === wideLineRule || rule === tabletLineRule) continue
      if (!dockSubjects(rule.selector).some((subject) => DOCK_SLOT_NAME.test(subject) || DOCK_LINE_NAME.test(subject))) continue
      for (const name of rule.declared.keys()) {
        if (dockAddsHeight(name)) failures.push(sheetName + ': ' + rule.selector + ' must not declare ' + name)
      }
    }
  }
  const rises = cockpit.rules.filter((rule) => rule.declared.has('--ck-status-rise'))
  if (rises.length !== 2) failures.push('expected exactly two rules that set the rise, found ' + rises.length)
  for (const [sheetName, sheet] of [['styles.css', base], ['structural.css', structural], ...otherSheets.map(([sheetName, text]) => [sheetName, dockDeclarations(text)])]) {
    if (sheet.rules.some((rule) => rule.declared.has('--ck-status-rise'))) failures.push(sheetName + ' must not set the rise')
  }
  const wideRise = dockPx(one(cockpit, DOCK_RISE_RULE, [DOCK_WIDE], 'wide rise rule').get('--ck-status-rise'))
  const tabletRise = dockPx(one(cockpit, DOCK_RISE_RULE, [DOCK_TABLET], 'tablet rise rule').get('--ck-status-rise'))
  if (wideRise !== wideHeight + padding + gap + sibling) {
    failures.push('wide rise ' + wideRise + ' must equal line ' + wideHeight + ' + padding above and below ' + padding + ' + gap ' + gap + ' + sibling margin ' + sibling)
  }
  if (tabletRise !== tabletHeight + gap + sibling) {
    failures.push('tablet rise ' + tabletRise + ' must equal line ' + tabletHeight + ' + gap ' + gap + ' + sibling margin ' + sibling)
  }
  // The consumers: the wide block's bottom edge and the tablet block's height.
  const wideBlock = one(cockpit, DOCK_APP + ' .result-block', [DOCK_WIDE], 'wide result block rule')
  const wideBottom = /^calc\((\d+(?:\.\d+)?)px \+ var\(--ck-status-rise, 0px\)\)$/.exec(wideBlock.get('bottom') ?? '')
  if (!wideBottom) failures.push('the wide result block must rise with the dock')
  const dock = one(cockpit, DOCK_APP + ' .bar-dock', [DOCK_WIDE], 'wide dock rule')
  const bar = one(cockpit, DOCK_APP + ' .bar.bar-command-line', [DOCK_WIDE], 'wide command line rule')
  const clearance = Number(wideBottom?.[1]) - dockPx(dock.get('bottom')) - dockPx(bar.get('height'))
  if (!(clearance > 0)) failures.push('the wide result block must sit above the dock, clearance ' + clearance)
  const tabletBlock = one(cockpit, DOCK_APP + ' .result-block', [DOCK_TABLET_FRAME], 'tablet result block rule')
  if (tabletBlock.get('max-height') !== `max(0px, calc(100dvh - var(--ck-canvas-top-live) - ${DOCK_RESERVATION} - var(--ck-status-rise, 0px)))`) {
    failures.push('the tablet result block must shrink by the rise')
  }
  // D3: the short fold's absolute border-box height drives the input (less its two
  // border pixels) and every tablet reservation. At 761px the fallback is 32px.
  // Keep this in the same parser and scope checks as the status-rise contract.
  if (one(base, 'body', [DOCK_FOLD], 'folded height declaration').get('--tb-h') !== '42px') {
    failures.push('the folded command bar must keep its absolute 42px height at 760px and below')
  }
  if (one(base, '.bar-input', [DOCK_FOLD], 'folded input rule').get('height') !== 'calc(var(--tb-h) - 2px)') {
    failures.push('the folded input must read the absolute bar height less its border')
  }
  const foldedBar = one(cockpit, DOCK_APP + ' .bar.bar-command-line', [DOCK_TABLET], 'tablet command bar rule in cockpit.css')
  if (foldedBar.get('height') !== 'var(--tb-h, 32px)') {
    failures.push('the tablet bar itself must read the same absolute border-box height')
  }
  if (one(cockpit, DOCK_APP, [DOCK_TABLET], 'tablet reservation rule').get('--tb-r') !== 'calc(68px + var(--tb-h, 32px))') {
    failures.push('both tablet surfaces must reserve the dock spacing plus the effective bar height')
  }
  if (one(cockpit, DOCK_APP + ' .center-col', [DOCK_TABLET_FRAME], 'tablet centre column rule').get('inset') !== '88px 0 ' + DOCK_RESERVATION) {
    failures.push('the tablet centre column must read the reservation')
  }
  if (one(cockpit, DOCK_APP + ' > aside.nav', [DOCK_TABLET_FRAME], 'tablet right panel rule').get('bottom') !== DOCK_RESERVATION) {
    failures.push('the tablet right panel must read the reservation')
  }
  // The fourth 100px reservation is app padding in short landscape, outside
  // the tablet frame. Its viewport envelope and value must stay unchanged.
  if (one(cockpit, DOCK_APP, ['@media (max-width: 1023px) and (max-height: 499px)'], 'short landscape app padding').get('padding-bottom') !== '100px') {
    failures.push('short landscape app padding must stay 100px')
  }
  const foldedSheets = [['cockpit.css', cockpit], ['styles.css', base], ['structural.css', structural],
    ...otherSheets.map(([name, text]) => [name, dockDeclarations(text)])]
  for (const [property, owner, selector, headers] of [
    ['--tb-h', 'styles.css', 'body', [DOCK_FOLD]],
    ['--tb-r', 'cockpit.css', DOCK_APP, [DOCK_TABLET]],
  ]) {
    const declarations = foldedSheets.flatMap(([name, sheet]) => sheet.rules
      .filter((rule) => rule.declared.has(property)).map((rule) => ({ name, rule })))
    if (declarations.length !== 1 || declarations.some(({ name, rule }) => name !== owner
      || rule.selector !== dockSelector(selector) || JSON.stringify(rule.headers) !== JSON.stringify(headers.map(dockHeader)))) {
      failures.push(property + ' must be declared once in its owning viewport block')
    }
  }
  return failures
}

describe('DOCK clearance', () => {
  const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8').split('\r').join('')
  const cockpit = read('./site/cockpit.css')
  const base = read('./styles.css')
  const structural = read('./structural.css')
  // Every other stylesheet under src, so a rise set anywhere else is seen.
  const others = readdirSync(new URL('.', import.meta.url), { recursive: true })
    .map((name) => String(name).split('\\').join('/'))
    .filter((name) => name.endsWith('.css') && !['site/cockpit.css', 'styles.css', 'structural.css'].includes(name))
    .sort()
    .map((name) => [name, read('./' + name)])

  it('DOCK D1 the result block rises with the dock by the status line and its spacing', () => {
    assert.ok(others.length >= 20, 'the other stylesheets were not found: ' + others.length)
    assert.deepEqual(dockClearanceFailures(cockpit, base, structural, others), [])
  })

  it('DOCK D2 a drifted number, a dropped consumer or a misplaced rule fails', () => {
    const swap = (source, from, to) => {
      assert.equal(source.split(from).length - 1, 1, from)
      return source.replace(from, to)
    }
    const wideRise = DOCK_RISE_RULE + ' { --ck-status-rise: 38px; }'
    const tabletRise = DOCK_RISE_RULE + ' { --ck-status-rise: 35px; }'
    const rising = 'bottom: calc(66px + var(--ck-status-rise, 0px));'
    const dockGap = '  flex-direction: column;\n  gap: 8px;\n}\n.bar-dock .resolver {'
    const siblingRule = '.bar-dock > * + * { margin-top: 8px; }'
    const widePadding = 'min-width: 0; padding: 2px 8px; margin: 0;'
    const emptyRule = '#cockpit-engine-status-slot:empty { display: none; }'
    const wideEmpty = emptyRule + '\n  /* The status line (an 18px line'
    const tabletEmpty = emptyRule + '\n  .studio-shell .cockpit-engine-status'
    for (const [name, a, b, c, extra = []] of [
      ['wide padding heavier below', swap(cockpit, widePadding, widePadding.replace('2px 8px;', '2px 8px 10px;')), base, structural],
      ['wide line bordered', swap(cockpit, widePadding, widePadding + ' border-top: 1px solid;'), base, structural],
      ['wide rise names another surface', swap(cockpit, wideRise, wideRise.replace('"cad"', '"pad"')), base, structural],
      ['tablet rise names another surface', swap(cockpit, tabletRise, tabletRise.replace('"solar"', '"polar"')), base, structural],
      ['wide empty slot keeps its room', swap(cockpit, wideEmpty, wideEmpty.replace(emptyRule, '')), base, structural],
      ['wide empty slot shown', swap(cockpit, wideEmpty, wideEmpty.replace('display: none', 'display: block')), base, structural],
      ['tablet empty slot keeps its room', swap(cockpit, tabletEmpty, tabletEmpty.replace(emptyRule, '')), base, structural],
      ['wide rise drifted', swap(cockpit, wideRise, wideRise.replace('38px', '30px')), base, structural],
      ['wide rise rule removed', swap(cockpit, wideRise, ''), base, structural],
      ['wide rise made unconditional', swap(cockpit, wideRise, DOCK_APP + ' { --ck-status-rise: 38px; }'), base, structural],
      ['tablet rise drifted', swap(cockpit, tabletRise, tabletRise.replace('35px', '34px')), base, structural],
      ['tablet rise outside its block', swap(cockpit, tabletRise, '') + '\n' + tabletRise + '\n', base, structural],
      ['third rise rule', cockpit + '\n.probe { --ck-status-rise: 12px; }\n', base, structural],
      ['wide padding changed', swap(cockpit, widePadding, widePadding.replace('2px 8px;', '4px 8px;')), base, structural],
      ['wide line height changed', swap(cockpit, 'font: 400 var(--leaf-size-caption)/18px var(--ck-font); color: var(--leaf-ink-muted);', 'font: 400 var(--leaf-size-caption)/20px var(--ck-font); color: var(--leaf-ink-muted);'), base, structural],
      ['tablet line height changed', swap(cockpit, 'margin: 0; line-height: 19px; white-space: nowrap;', 'margin: 0; line-height: 20px; white-space: nowrap;'), base, structural],
      ['tablet line may wrap', swap(cockpit, 'line-height: 19px; white-space: nowrap;', 'line-height: 19px;'), base, structural],
      ['tablet line padded', swap(cockpit, 'margin: 0; line-height: 19px;', 'margin: 0; padding: 2px 0; line-height: 19px;'), base, structural],
      ['wide block no longer rises', swap(cockpit, rising, 'bottom: 66px;'), base, structural],
      ['wide block seated on the dock', swap(cockpit, rising, rising.replace('66px', '60px')), base, structural],
      ['tablet block no longer shrinks', swap(cockpit, ' - ' + DOCK_RESERVATION + ' - var(--ck-status-rise, 0px)))', ' - ' + DOCK_RESERVATION + '))'), base, structural],
      ['dock gap changed', cockpit, swap(base, dockGap, dockGap.replace('8px', '6px')), structural],
      ['dock sibling margin changed', cockpit, base, swap(structural, siblingRule, siblingRule.replace('8px', '0'))],
      // The populated slot and the status line get no height from any other rule, in any of the three sheets.
      ['wide slot padded', swap(cockpit, wideRise, '#cockpit-engine-status-slot { padding: 20px 0; }\n  ' + wideRise), base, structural],
      ['tablet slot padded', swap(cockpit, tabletRise, '#cockpit-engine-status-slot { padding: 20px 0; }\n  ' + tabletRise), base, structural],
      ['populated slot given a minimum height', swap(cockpit, wideRise, '#cockpit-engine-status-slot:not(:empty) { min-height: 40px; }\n  ' + wideRise), base, structural],
      ['slot bordered through the dock', swap(cockpit, tabletRise, '.bar-dock > #cockpit-engine-status-slot { border-top: 1px solid; }\n  ' + tabletRise), base, structural],
      ['slot margin in styles.css', cockpit, base + '\n#cockpit-engine-status-slot { margin-top: 4px; }\n', structural],
      ['slot padding in structural.css', cockpit, base, structural + '\n.bar-dock #cockpit-engine-status-slot { padding-bottom: 4px; }\n'],
      ['second status line rule adds padding', swap(cockpit, wideRise, '.bar-dock .cockpit-engine-status { padding-top: 6px; }\n  ' + wideRise), base, structural],
      ['status line margin in styles.css', cockpit, base + '\n.cockpit-engine-status { margin-bottom: 6px; }\n', structural],
      ['wide line margin longhand', swap(cockpit, widePadding, widePadding + ' margin-top: 6px;'), base, structural],
      ['tablet line margin longhand', swap(cockpit, 'margin: 0; line-height: 19px;', 'margin: 0; margin-bottom: 6px; line-height: 19px;'), base, structural],
      // The rise is set by the two cockpit rules and nowhere else.
      ['rise set in styles.css', cockpit, base + '\n.probe { --ck-status-rise: 12px; }\n', structural],
      ['rise set in structural.css', cockpit, base, structural + '\n.probe { --ck-status-rise: 12px; }\n'],
      ['rise set in another stylesheet', cockpit, base, structural, [['site/landing.css', '.probe { --ck-status-rise: 12px; }\n']]],
    ]) {
      assert.ok(dockClearanceFailures(a, b, c, extra).length > 0, name)
    }
    // A quoted declaration is text, never a rule.
    assert.deepEqual(dockClearanceFailures(cockpit + '\n.probe::before { content: "{ --ck-status-rise: 1px; }"; }\n', base, structural), [])
    // The same padding spelled with three or four lengths is the same height, so it still holds.
    for (const same of ['2px 8px 2px;', '2px 8px 2px 8px;']) {
      assert.deepEqual(dockClearanceFailures(swap(cockpit, widePadding, widePadding.replace('2px 8px;', same)), base, structural), [], same)
    }
    // Edits that change no layout still hold: a comment or extra spacing inside a selector, a combinator
    // written without spaces, a colour on the slot, and a second reader of the rise in another stylesheet.
    const tabletLine = '.studio-shell .cockpit-engine-status { margin: 0; line-height: 19px;'
    for (const [name, a, b, c, extra = []] of [
      ['comment inside a selector', swap(cockpit, tabletLine, tabletLine.replace('.studio-shell ', '.studio-shell /* status */ ')), base, structural],
      ['two spaces inside a selector', swap(cockpit, tabletLine, tabletLine.replace('.studio-shell ', '.studio-shell  ')), base, structural],
      ['rise selector spread over two lines', swap(cockpit, tabletRise, tabletRise.replace('"cad"], [', '"cad"],\n    [')), base, structural],
      ['sibling combinators without spaces', cockpit, base, swap(structural, siblingRule, siblingRule.replace('.bar-dock > * + *', '.bar-dock>*+*'))],
      ['a colour on the slot', swap(cockpit, wideRise, '#cockpit-engine-status-slot { color: inherit; }\n  ' + wideRise), base, structural],
      ['the rise read in another stylesheet', cockpit, base, structural, [['site/landing.css', '.probe { bottom: var(--ck-status-rise, 0px); }\n']]],
    ]) {
      assert.deepEqual(dockClearanceFailures(a, b, c, extra), [], name)
    }
  })
})

describe('DOCK folded tablet clearance', () => {
  const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8').split('\r').join('')
  const cockpit = read('./site/cockpit.css')
  const base = read('./styles.css')
  const structural = read('./structural.css')
  const swap = (source, from, to) => {
    assert.equal(source.split(from).length - 1, 1, from)
    return source.replace(from, to)
  }
  const reservation = DOCK_APP + ' { --tb-r: calc(68px + var(--tb-h, 32px)); }'
  const input = 'height: calc(var(--tb-h) - 2px);'
  const foldedBar = DOCK_APP + ' .bar.bar-command-line { height: var(--tb-h, 32px); }'
  const centre = 'inset: 88px 0 ' + DOCK_RESERVATION + ';'
  const panel = 'bottom: ' + DOCK_RESERVATION + ';'
  const result = ' - ' + DOCK_RESERVATION + ' - var(--ck-status-rise, 0px)))'

  it('DOCK D3 the tablet reservations share the absolute folded command-bar height', () => {
    assert.deepEqual(dockClearanceFailures(cockpit, base, structural), [])
    // The unchanged CSS must fail this row, including its original 40px input.
    const unchanged = swap(swap(swap(swap(swap(cockpit, foldedBar, ''), reservation, ''), centre, 'inset: 88px 0 100px;'),
      panel, 'bottom: 100px;'), result, ' - 100px - var(--ck-status-rise, 0px)))')
    const unfoldedContract = swap(swap(base, 'body { --tb-h: 42px; }', ''), input, 'height: 40px;')
    assert.ok(dockClearanceFailures(unchanged, unfoldedContract, structural).length > 0, 'unchanged base must fail D3')
  })

  it('DOCK D3 rejects folded drift, dropped or misplaced consumers, boundary drift and single-surface scope', () => {
    for (const [name, a, b, extra = []] of [
      ['folded absolute height drift', cockpit, swap(base, '--tb-h: 42px;', '--tb-h: 44px;')],
      ['folded input stops reading height', cockpit, swap(base, input, 'height: 40px;')],
      ['folded bar stops reading height', swap(cockpit, 'height: var(--tb-h, 32px);', 'height: 42px;'), base],
      ['folded bar dropped', swap(cockpit, foldedBar, ''), base],
      ['folded bar moved to global styles', swap(cockpit, foldedBar, ''), base + '\n' + DOCK_TABLET + ' {\n' + foldedBar + '}\n'],
      ['folded bar fallback drift', swap(cockpit, foldedBar, foldedBar.replace('32px', '31px')), base],
      ['reservation stops reading height', swap(cockpit, reservation, reservation.replace('var(--tb-h, 32px)', '32px')), base],
      ['centre reservation dropped', swap(cockpit, centre, 'inset: 88px 0 100px;'), base],
      ['panel reservation dropped', swap(cockpit, panel, 'bottom: 100px;'), base],
      ['result reservation dropped', swap(cockpit, result, ' - 100px - var(--ck-status-rise, 0px)))'), base],
      ['centre consumer outside tablet block', swap(cockpit, centre, '') + '\n' + DOCK_APP + ' .center-col { ' + centre + ' }\n', base],
      ['reservation outside tablet block', swap(cockpit, reservation, '') + '\n' + reservation + '\n', base],
      ['fold boundary one pixel early', cockpit, swap(base, DOCK_FOLD, '@media (max-height: 759px)')],
      ['fold boundary one pixel late', cockpit, swap(base, DOCK_FOLD, '@media (max-height: 761px)')],
      ['CAD only', swap(cockpit, reservation, reservation.replace(DOCK_APP, '.studio-shell .app[data-surface="cad"]')), base],
      ['Solar only', swap(cockpit, reservation, reservation.replace(DOCK_APP, '.studio-shell .app[data-surface="solar"]')), base],
      ['phone receives tablet reservation', swap(cockpit, reservation, '') + '\n' + DOCK_TABLET_FRAME + ' { ' + reservation + ' }\n', base],
      ['fourth reservation changed', swap(cockpit, '{ padding-bottom: 100px; }', '{ padding-bottom: ' + DOCK_RESERVATION + '; }'), base],
      ['height shadowed elsewhere', cockpit, base, [['site/landing.css', 'body { --tb-h: 40px; }']]],
    ]) {
      assert.ok(dockClearanceFailures(a, b, structural, extra).length > 0, name)
    }
  })
})

describe('J1 Browser composition', () => {
  const compiled = esbuild.transformSync(appSource, { loader: 'jsx' }).code
  const mount = (name) => {
    const match = compiled.match(new RegExp('React\\.createElement\\(\\s*' + name + ',\\s*'))
    assert.ok(match, name + ' must be mounted in executable App code')
    return compiled.slice(match.index, match.index + 1800)
  }

  it('J1 row4 signed-in first run mounts the existing workspace controller entry', () => {
    assert.match(compiled, /!mock && signedIn && !openProjectId &&.*React\.createElement\(\s*ProjectStartPanel,/s)
    const start = mount('ProjectStartPanel')
    for (const [prop, binding] of Object.entries({
      bootstrapState: 'workspaceController.bootstrapState', projects: 'projects',
      projectsLoaded: 'workspaceController.projectsLoaded', projectsLoading: 'projectsLoading',
      openProjectId: 'openProjectId', projectsError: 'projectsErr', orgBusy: 'orgBusy',
      projectBusy: 'projectBusy', orgDraftError: 'workspaceController.orgDraftError',
      projectDraftError: 'workspaceController.projectDraftError', orgConflict: 'workspaceController.orgConflict',
      onCreateOrg: 'createWorkspaceOrg', onCreateProject: 'createWorkspaceProject',
      onOpenProject: 'onOpenProject', onLoadProjects: 'workspaceController.loadProjects',
    })) {
      // Controller fields are destructured in App; esbuild prints same-name props as shorthand.
      const emitted = prop === binding ? prop : `${prop}: ${binding}`
      assert.ok(start.split('\n').some((line) => line.trim().replace(/,$/, '') === emitted), `${prop} must reach the existing controller`)
    }
    assert.match(start, /drawingMounted:\s*Boolean\(shown\)/)
    assert.equal((compiled.match(/= useWorkspaceController\(/g) || []).length, 1)
    assert.match(compiled, /openProject:\s*onOpenProject/)
    assert.match(compiled, /createProject:\s*createWorkspaceProject/)
    assert.match(compiled, /createOrg:\s*createWorkspaceOrg/)
  })

  it('J1 row5 the mounted material intake binds the open project before upload', () => {
    const live = mount('LiveProjectMaterialIntake')
    const mounted = r13One(node => node.type === 'JSXOpeningElement' && node.name.name === 'LiveProjectMaterialIntake')
    const prop = name => mounted.attributes.find(attr => attr.type === 'JSXAttribute' && attr.name.name === name)?.value?.expression
    const key = (orgId, openProjectId) => r13Evaluate(prop('key'), { orgId, openProjectId })
    assert.equal(key('org-j1', 'project-j1'), 'org-j1:project-j1')
    assert.notEqual(key('org-other', 'project-j1'), key('org-j1', 'project-j1'))
    assert.notEqual(key('org-j1', 'project-other'), key('org-j1', 'project-j1'))
    assert.match(live, /project:\s*workspace.project/)
    const owner = {}
    const sessionOwner = {}
    const captured = {}
    const row = {}
    const bindings = []
    const onStart = r13Evaluate(prop('onAttachmentStarted'), {
      workspaceController: owner, session: { controller: sessionOwner },
      captureProjectMaterialSelection: (...args) => { bindings.push(['capture', ...args]); return captured },
    })
    assert.equal(onStart(), captured)
    assert.deepEqual(bindings, [['capture', owner, sessionOwner]])
    const onComplete = r13Evaluate(prop('onAttached'), {
      workspaceController: owner,
      seatAttachedProjectDrawing: (...args) => { bindings.push(['seat', ...args]); return 'seated' },
    })
    assert.equal(onComplete(row, captured), 'seated')
    assert.deepEqual(bindings[1], ['seat', owner, row, captured])
    assert.match(live, /artifacts:\s*workspace\.drawing_artifacts \|\| \[\]/)

    // Execute only the mounted adapter, with the two IO controllers replaced.
    // This pins ordering and refusal without making an upload or a project write.
    const adapterNode = parseJs(appSource, { sourceType: 'module', plugins: ['jsx'] }).program.body
      .find((node) => node.type === 'FunctionDeclaration' && node.id?.name === 'LiveProjectMaterialIntake')
    assert.ok(adapterNode, 'the mounted material adapter must exist')
    for (const name of ['useDrawingUploadController', 'useMaterialIntake']) {
      assert.equal(r13Find(node => node.type === 'CallExpression' && node.callee.name === name, adapterNode).length, 1,
        name + ' has one owner in the mounted material adapter')
    }
    const adapter = esbuild.transformSync(appSource.slice(adapterNode.start, adapterNode.end), { loader: 'jsx' }).code
    const events = []
    const project = { project_id: 'project-j1', name: 'J1 roof' }
    const artifacts = [{ drawing_id: 'drawing-j1' }]
    const file = { name: 'roof.dxf' }
    const upload = { actions: { upload: (value) => events.push(['upload', value]) } }
    let allowed = true
    const intake = { begin: (target) => { events.push(['begin', target]); return allowed }, retry: () => {} }
    const captures = []
    const effects = []
    const attachmentRef = { current: null }
    const onAttachmentStarted = () => {
      const capture = { dispose: () => events.push(['dispose', capture]) }
      captures.push(capture)
      events.push(['capture', capture])
      return capture
    }
    const onAttached = (attachedRow, capture) => { events.push(['attached', attachedRow, capture]); return 'attached' }
    let intakeOptions
    const renderAdapter = new Function('React', 'ProjectMaterialIntake', 'PhotoMaterialIntake', 'useDrawingUploadController', 'useMaterialIntake', 'useRef', 'useEffect',
      adapter + '\nreturn LiveProjectMaterialIntake')(
      { createElement: (type, props) => ({ type, props }) }, 'ProjectMaterialIntake', 'PhotoMaterialIntake', () => upload,
      (options) => { assert.equal(options.upload, upload); intakeOptions = options; return intake },
      (initial) => { assert.equal(initial, null); return attachmentRef },
      (effect, dependencies) => { assert.deepEqual(dependencies, []); effects.push(effect()) },
    )
    const element = renderAdapter({ project, artifacts, onAttachmentStarted, onAttached })
    assert.equal(element.type, 'ProjectMaterialIntake')
    assert.equal(element.props.project, project)
    assert.equal(element.props.upload, upload)
    assert.equal(element.props.intake, intake)
    assert.equal(element.props.artifacts, artifacts)
    assert.equal(captures.length, 0, 'mounting the keyed pane must not begin an attachment subscription')
    element.props.onStartUpload(file)
    assert.deepEqual(events, [['begin', { projectId: 'project-j1', projectName: 'J1 roof', fileName: 'roof.dxf' }], ['capture', captures[0]], ['upload', file]])
    assert.equal(intakeOptions.onAttached(row), 'attached')
    assert.deepEqual(events.at(-1), ['attached', row, captures[0]])
    events.length = 0
    allowed = false
    element.props.onStartUpload(file)
    assert.equal(events.length, 1)
    assert.equal(events[0][0], 'begin')
    assert.equal(captures.length, 1, 'a refused intake must not start another subscription')
    events.length = 0
    allowed = true
    element.props.onStartUpload(file)
    assert.deepEqual(events, [['begin', { projectId: 'project-j1', projectName: 'J1 roof', fileName: 'roof.dxf' }],
      ['dispose', captures[0]], ['capture', captures[1]], ['upload', file]])
    assert.equal(effects.length, 1)
    effects[0]()
    assert.deepEqual(events.at(-1), ['dispose', captures[1]], 'org/project key changes clean up the current attachment')
  })

  it('J1 row6 demo material mounts its sample state without an IO controller', () => {
    const source = codeOnly(appSource)
    assert.ok(source.includes('material: mock || !signedIn || !openProjectId'))
    assert.ok(source.includes('? <ProjectMaterialIntake project={null} mock={mock} artifacts={[]} />'))
    assert.ok(source.includes(': workspace ? <LiveProjectMaterialIntake'))
    assert.equal((source.match(/<LiveProjectMaterialIntake/g) || []).length, 1)
    const appBody = source.slice(source.indexOf('export default function App()'))
    assert.doesNotMatch(appBody, /useDrawingUploadController\(/)
    assert.doesNotMatch(appBody, /useMaterialIntake\(/)
    mount('ProjectMaterialIntake')
    const standalone = mount('StandaloneMaterialUpload')
    assert.match(standalone, /token:\s*standaloneToken/)
    assert.match(standalone, /onReady:\s*onStandaloneReady/)
    assert.ok(source.includes("surfaceSlots.ground === 'board' && !mock && !openProjectId"))
    assert.ok(source.includes("pane={standaloneMounted && projectPane === 'material' ? null : projectPane}"))
    assert.ok(source.includes('PROFILE_REASONS.uploadDrawing'))
  })

  it('CSU wiring: the ribbon memo lists every value the Upload drawing action reads', () => {
    assert.deepEqual(csuUploadProblems(appSource), [])
  })

  it('CSU wiring: the memo binding refuses a decoy memo, a string action and a member read', () => {
    const action = "files: { onUpload: !mock && (openProjectId ? signedIn : standalonePolicyReady) ? go : null }"
    const all = '[mock, openProjectId, signedIn, standalonePolicyReady]'
    const memo = (name, body, deps) => `const ${name} = useMemo(() => ({ ${body} }), ${deps})\n`
    assert.deepEqual(csuUploadProblems(memo('profileTabs', action, all)), [])
    assert.deepEqual(csuUploadProblems(memo('decoy', action, all) + memo('profileTabs', action, '[mock, openProjectId, signedIn]')),
      ['standalonePolicyReady must be a dependency of the ribbon memo'])
    assert.equal(csuUploadProblems(memo('profileTabs', "files: { onUpload: 'mock openProjectId signedIn standalonePolicyReady' }", all)).length, 4)
    assert.deepEqual(csuUploadProblems(memo('profileTabs', action.replace('!mock', '!window.mock'), all)),
      ['mock is not read by the Upload drawing action'])
    assert.deepEqual(csuUploadProblems(memo('profileTabs', `${action}, again: { ${action} }`, all)),
      ['expected one files.onUpload inside the profileTabs memo, found 2'])
  })

  // Both placements of a project panel, in source order: [inline, board].
  // Props are read from the compiled object literal, so a comment cannot satisfy them.
  const placements = (name) => {
    const found = [...compiled.matchAll(new RegExp('React\\.createElement\\(\\s*' + name + ',\\s*\\{([^{}]*)\\}', 'g'))]
    assert.equal(found.length, 2, name + ' must be created exactly twice (inline and on the board)')
    return found.map((match) => ({
      index: match.index,
      guard: compiled.slice(Math.max(0, match.index - 200), match.index),
      props: match[1].split(',').map((entry) => entry.trim()).filter(Boolean),
    }))
  }
  const PURE = '(?:\\/\\*\\s*@__PURE__\\s*\\*\\/\\s*)?$'

  it('J1B row1: the Browser board hosts the campaign and summary panels', () => {
    assert.match(compiled, /const boardHostsProject = !!studioGround && surfaceSlots\.chrome\.shell === "cockpit" \|\| boardVisible && surfaceSlots\.ground === "board";/)
    const grounds = compiled.search(/React\.createElement\(\s*SurfaceGrounds,/)
    const panelSlot = compiled.indexOf('panel: boardHostsProject ?', grounds)
    const intakeAt = compiled.slice(panelSlot).search(/React\.createElement\(\s*LiveProjectMaterialIntake,/)
    const intake = panelSlot + intakeAt
    assert.ok(grounds >= 0 && panelSlot > grounds && intakeAt > 0, 'the board panel slot must exist')
    for (const name of ['CampaignPanel', 'WorkspaceSummary']) {
      const [inline, board] = placements(name)
      assert.ok(inline.index < grounds, name + ' inline placement must precede the grounds')
      assert.match(inline.guard, new RegExp('!boardHostsProject\\s*&&\\s*!mock\\s*&&\\s*openProjectId\\s*&&\\s*' + PURE),
        name + ' inline placement must be guarded by !boardHostsProject')
      assert.ok(board.index > intake, name + ' board placement must follow the pane content in the panel slot')
      assert.match(board.guard, new RegExp('!mock\\s*&&\\s*openProjectId\\s*&&\\s*' + PURE), name + ' board placement keeps its guards')
      assert.doesNotMatch(board.guard, /boardHostsProject/)
    }
  })

  it('J1B row2: the board placement keeps every prop', () => {
    const names = (props) => props.map((entry) => entry.split(':')[0].trim()).sort()
    for (const [name, expected] of Object.entries({
      CampaignPanel: ['projectId', 'projectName', 'signedIn', 'authorityProvider'],
      WorkspaceSummary: ['workspace', 'loading', 'error', 'onRetry', 'selectedVersionId', 'onSelectVersion', 'onClose'],
    })) {
      const [inline, board] = placements(name)
      assert.deepEqual(names(inline.props), [...expected].sort(), name + ' inline props')
      assert.deepEqual(names(board.props), names(inline.props), name + ' board placement must pass the same props')
      assert.deepEqual([...board.props].sort(), [...inline.props].sort(), name + ' board placement must bind the same values')
    }
  })
})

function codeOnly(src) {
  const chars = src.split('')
  let i = 0
  while (i < src.length) {
    const quote = src[i]
    if (quote === "'" || quote === '"' || quote === '`') {
      i++
      while (i < src.length) {
        if (src[i] === '\\') i += 2
        else if (src[i++] === quote) break
      }
    } else if (src[i] === '/' && src[i + 1] === '/') {
      i += 2
      while (i < src.length && src[i] !== '\n' && src[i] !== '\r') chars[i++] = ' '
    } else if (src[i] === '/' && src[i + 1] === '*') {
      i += 2
      while (i < src.length && !(src[i] === '*' && src[i + 1] === '/')) {
        if (src[i] !== '\n' && src[i] !== '\r') chars[i] = ' '
        i++
      }
      i += 2
    } else {
      i++
    }
  }
  return chars.join('')
}

describe('C-05 ship context wiring', () => {
  // J2 replaces the old hardcoded-null pins with the mounted controller projection.
  const start = appSource.indexOf('  const ship = useMemo(')
  const end = appSource.indexOf('  // Readiness follows', start)
  const projection = appSource.slice(start, end)
  const project = (iosShipController, iosContract = null, shipControllerLive = true) => new Function(
    'iosShipController', 'iosContract', 'canonicalVersionId', 'useMemo', 'shipLaunchReason', 'shipErrorSentence', 'document', 'shipControllerLive',
    projection + '\nreturn ship',
  )(iosShipController, iosContract, 'revision-j2', (fn) => fn(), () => 'Setup required.', (error) => error, {
    querySelector: () => null,
  }, shipControllerLive)

  it('J2 row1 mounts one controller and exposes its real launch only when ready', () => {
    const compiled = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    assert.equal((compiled.match(/= useIosShipController\(/g) || []).length, 1)
    assert.match(compiled, /projectId: openProjectId/)
    assert.match(compiled, /sessionActive: !mock && signedIn/)
    assert.match(compiled, /enabled: shipControllerLive/)
    assert.match(compiled, /const shipControllerLive = ENV_IOS_SURFACE && surfaceSlots.toolbar.profile === "ship" && !mock && signedIn/)
    assert.match(compiled, /tenantKey: tenant \|\| config.tenant/)
    const launch = () => 'launched'
    assert.equal(project({ phase: 'ready', launch }).onLaunch, launch)
    assert.match(compiled, /profileRibbonTabs\([\s\S]*?\bship\s*[,}]/)
    assert.match(compiled, /onLaunch: ship.onLaunch/)
  })

  it('J2 row16 the ship record carries explicit liveness even at idle', () => {
    assert.equal(project({ phase: 'idle' }, null, false).controllerLive, false)
    assert.equal(project({ phase: 'idle' }, null, true).controllerLive, true)
  })

  it('J2 row2 every non-ready controller phase has an absent launch handler', () => {
    for (const phase of ['idle', 'loading', 'launching', 'running', 'succeeded', 'failed', 'setup-required', 'unavailable']) {
      assert.equal(project({ phase, launch: () => {} }).onLaunch, null)
    }
  })

  it('J2 row8 readiness and launch use the same controller phase', () => {
    assert.match(appSource, /iosReady: iosShipController.phase === 'ready'/)
    assert.doesNotMatch(appSource, /iosReady:.*iosContract/)
    for (const phase of ['ready', 'loading', 'running', 'succeeded', 'failed', 'setup-required', 'unavailable', 'idle']) {
      assert.equal(typeof project({ phase, launch: () => {} }).onLaunch === 'function', phase === 'ready')
    }
  })

  it('C-05 row10 the ship receipt handler opens the real details disclosure', () => {
    assert.match(codeOnly(projection), /onReceipts: iosContract\?\.receipt_id \? \(\) => \{/)
    assert.ok(projection.includes("document.querySelector('.studio-profile-info details')"))
    assert.ok(projection.includes("details.open = true; details.querySelector('summary')?.focus()"))
    assert.equal(typeof project({ phase: 'ready' }, { receipt_id: 'receipt' }).onReceipts, 'function')
    assert.equal(project({ phase: 'ready' }).onReceipts, null)
  })

  it('C-05 row11 ignores a commented handler and preserves literal slashes', () => {
    assert.doesNotMatch(codeOnly('/* onLaunch: null */'), /onLaunch/)
    const literals = "const string = '//not-a-comment'; const template = `//not-a-comment`"
    assert.equal(codeOnly(literals), literals)
  })

  it('C-05 row8 preserves the contract and controller-selected revision', () => {
    const contract = { receipt_id: 'receipt' }
    const controller = { phase: 'ready', revision: 'source-revision-f15' }
    const ship = project(controller, contract)
    assert.equal(ship.contract, contract)
    assert.equal(ship.revision, 'source-revision-f15')
    assert.equal(project({ phase: 'idle', revision: null }).revision, null)
  })
})
describe('C-04C Solar shown-document readiness', () => {
  const start = appSource.indexOf('  const solarReady =')
  const end = appSource.indexOf('  const surfaceStates =', start)
  const derivation = appSource.slice(start, end)
  const ready = (activeIntake, engineDocument = null, profile = 'solar', solarStarter = 'idle') => {
    assert.ok(start >= 0 && end > start)
    const surfaceSlots = { toolbar: { profile } }
    return new Function('activeIntake', 'engineDocument', 'surfaceSlots', 'solarStarter',
      `${derivation}\nreturn solarReady`)(activeIntake, engineDocument, surfaceSlots, solarStarter)
  }

  it('C-04C row5 opener open without onShown remains not ready', () => {
    const document = { documentId: 'solar-starter.dxf', documentOrigin: 'starter' }
    for (const state of ['idle', 'opening', 'open', 'failed']) assert.equal(ready(null, document, 'solar', state), false)
    assert.doesNotMatch(derivation, /solarStarter|hasDrawing|session\.engineParsed/)
    assert.match(appSource, new RegExp(String.raw`productSurfaceStates\(\{[\s\S]*?\bsolarReady,\s*\}\), \[mock, signedOut, shown, health, iosShipController.phase, solarReady\]`))
    assertShownDocumentCustody()
  })

  it('C-04C row6 shown starter requires surface, shown intake, matching document and load provenance', () => {
    const intake = { documentId: 'solar-starter.dxf' }
    const document = { ...intake, documentOrigin: 'starter' }
    assert.equal(ready(intake, document), true)
    assert.equal(ready(intake, document, 'cad'), false)
    assert.equal(ready(intake, document), true)
    assert.equal(ready(null, document), false)
    assert.equal(ready(intake), false)
    assert.equal(ready(intake, { ...document, documentId: 'other.dxf' }), false)
    assert.equal(ready(intake, { ...document, documentOrigin: null }), false)
    assert.match(derivation, new RegExp(String.raw`surfaceSlots\.toolbar\.profile === 'solar'`))
    assert.doesNotMatch(derivation, /activeSurface/)
    assert.match(derivation, /!!activeIntake/)
    assert.ok(derivation.includes('engineDocument?.documentId === activeIntake.documentId'))
    assert.ok(derivation.includes("engineDocument.documentOrigin === 'starter'"))
    assert.ok(derivation.includes("engineDocument.documentOrigin === 'head'"))
    assert.doesNotMatch(derivation, /SOLAR_STARTER_DOCUMENT_ID|headDocumentId|shownHeadVersion/)
  })

  it('C-04C row7 hand imports including reserved starter and head names are not Ready', () => {
    for (const documentId of ['roof.dxf', 'other-v1.dxf', 'solar-starter.dxf', 'demo-v1.dxf']) {
      assert.equal(ready({ documentId }, { documentId, documentOrigin: 'import' }), false)
    }
  })

  it('C-04C row8 the displayed demo head makes Solar ready at any version', () => {
    for (const documentId of ['demo-v1.dxf', 'demo-v12.dxf']) {
      const document = { documentId, documentOrigin: 'head' }
      assert.equal(ready({ documentId }, document), true)
      assert.equal(ready({ documentId }, document, 'cad'), false)
    }
  })
})

describe('C-04B Solar ribbon wiring', () => {
  it('row9 gates solved routes on mock rooftop identity, preview, head and dirty engine', () => {
    assert.match(appSource, /solarStringsEligible = !!studioGround && surfaceSlots\.groundMaterial\.solarStrings && mock\s+&& !isEditFixture && DRAWING_SOURCE === 'rooftop_demo' && intakeIsRooftopSample/)
    assert.match(appSource, new RegExp(String.raw`solarRouteStatus\(\{\s+eligible: solarStringsEligible, previewing, head: drawingState\?\.head \?\? 1,\s+engineDirty,`))
    assert.match(appSource, new RegExp(String.raw`solarRouteDisplay\(\{\s+status: solarRoutesStatus, shown: showSolarStrings, routes: demoSolveRoutes`))
    assert.ok(appSource.includes('selectedHandle, onClearSelection: () => setSelectedHandle(null)'))
  })
  it('row16 binds routes to the displayed document and records solve failure or emptiness', () => {
    const assertRouteBinding = (source) => {
      const block = source.match(new RegExp(String.raw`solarRouteStatus\(\{([\s\S]*?)\}\)`))?.[1]
      assert.ok(block, 'the route status call exists')
      for (const line of block.split(/\r?\n/)) {
        assert.doesNotMatch(line, /^\s*\/\//, 'route status inputs must be executable')
      }
      assert.doesNotMatch(block, /\/\*|\*\//, 'route status inputs must not be block comments')
      assert.match(block, /^\s*documentId: activeIntake\?\.documentId \?\? null,\s*$/m)
      assert.match(block, /^\s*committedVersion: engineDocument\?\.committedVersion \?\? null,\s*$/m)
      assert.ok(block.includes('headDocumentId: `${REQUESTED_DRAWING_ID}-v1.dxf`'))
    }
    assertRouteBinding(appSource)
    const commented = appSource.replace('    documentId: activeIntake?.documentId ?? null,', '    // documentId: activeIntake?.documentId ?? null,')
    assert.notEqual(commented, appSource, 'the comment mutation must apply')
    assert.throws(() => assertRouteBinding(commented))
    assert.ok(appSource.includes('const [engineDocument, setEngineDocument] = useState(null)'))
    assert.match(stripped, /onDocumentChange:\s*setEngineDocument/)
    assert.equal(appSource.includes('allowedDocumentIds'), false)
    assert.ok(appSource.includes("const [demoSolveState, setDemoSolveState] = useState('pending')"))
    assert.match(appSource, new RegExp(String.raw`\.catch\(\(\) => \{\s+if \(live\) setDemoSolveState\('failed'\)`))
    assert.ok(appSource.includes("setDemoSolveState(routes.length ? 'loaded' : 'empty')"))
    assert.ok(appSource.includes('solve: demoSolveState, routes: demoSolveRoutes'))
    assert.ok(appSource.includes('solar: { status: solarRoutesStatus, shown: showSolarStrings'))
  })
  it('row12 profile entry changes only the selected ribbon tab', () => {
    assert.ok(appSource.includes('profileEntryTab(previousRibbonProfile.current, surfaceSlots.toolbar.profile, ribbonTab, surfaceSlots.toolbar.home)'))
    const start = appSource.indexOf('  const previousRibbonProfile = useRef(null)')
    const end = appSource.indexOf('  const ribbon = useMemo', start)
    const entryRule = appSource.slice(start, end)
    assert.match(entryRule, /previousRibbonProfile.current = surfaceSlots.toolbar.profile/)
    assert.match(entryRule, /setRibbonTab\(activeRibbonTab\)/)
    assert.doesNotMatch(entryRule, /reset|setView|undo|openBytes|openFile/)
    assert.ok(appSource.includes("activeRibbonTab === 'solar' ? ['solar-panels']"))
    assert.ok(appSource.includes('id="cockpit-solar-panels-slot"'))
  })
})

describe('Solar rooftop starter', () => {
  it('mounts SolarStarterOpener only for a live empty Solar workspace', () => {
    assert.match(appSource, /<SolarStarterOpener\s+enabled=\{!mock && drawingLoad.drawingId === REQUESTED_DRAWING_ID && drawingLoad.state === 'absent' && surfaceSlots\.toolbar\.profile === 'solar'\}\s+fetchDxf=\{fetchSampleDxf\}/)
  })
  it('row13 bootstraps only the Viewer with the empty starter intake', () => {
    assert.match(appSource, /\(projectMode \? projectDrawing.mode === 'ready' : \(intake \|\| solarStarter === 'open'\)\) &&/)
    assert.match(appSource, /<Viewer\s[\s\S]*?intake=\{projectMode \? projectDrawing.intake : intake \?\? SOLAR_STARTER_EMPTY_INTAKE\}/)
    assert.match(appSource, /ref=\{projectMode \? viewerRef : intake \? viewerRef : solarStarterViewerRef\}/)
  })
  it('row16 drawingLoad distinguishes pending, seated, absent and failed session loads', () => {
    assert.ok(appSource.includes("useState({ drawingId: REQUESTED_DRAWING_ID, state: 'pending' })"))
    assert.ok(appSource.includes('resetDrawing(); setLoadErr(null)'))
    assert.match(appSource, /if \(!hasDrawingSelection\([\s\S]*?setDrawingLoad\(\{ drawingId: null, state: 'idle' \}\)[\s\S]*?return \(\) => \{ alive = false \}/)
    assert.ok(appSource.includes("setDrawingLoad({ drawingId: loadDrawingId, state: 'pending' })"))
    assert.ok(appSource.includes("setDrawingLoad({ drawingId: loadDrawingId, state: d != null ? 'seated' : 'absent' })"))
    assert.ok(appSource.includes("setDrawingLoad({ drawingId: loadDrawingId, state: e?.status === 404 ? 'absent' : 'failed', failure: classifyDrawingLoadFailure(e) })"))
  })
  it('row16 permanent drawing load failures explain the failure and offer Retry only for non-permanent failures', () => {
    assert.ok(appSource.includes("import { classifyDrawingLoadFailure } from './drawing/loadFailure.js'"))
    const start = appSource.indexOf('{loadErr && !signedOut && (')
    const end = appSource.indexOf('{signedOut &&', start)
    assert.ok(start >= 0 && end > start, 'drawing load failure block exists')
    const failedLoad = appSource.slice(start, end)
    assert.ok(failedLoad.includes("<span className=\"pane-fail-reason\">{drawingLoad.failure === 'permanent' ? 'This drawing could not be found or opened.' : loadErr}</span>"))
    assert.match(failedLoad, new RegExp(String.raw`\{drawingLoad\.failure !== 'permanent' && \(\s*<button className="chip-act" onClick=\{\(\) => setIntakeRetryKey\(\(k\) => k \+ 1\)\}>Retry</button>\s*\)\}`))
    assert.equal(failedLoad.split('>Retry</button>').length - 1, 1, 'the failed-load Retry button appears only in the non-permanent conditional')
  })
  it('row19 pins drawing identity and drops superseded loader replies before cleanup', async () => {
    assert.ok(appSource.includes('requestedDrawingIdRef.current = REQUESTED_DRAWING_ID'))
    assert.match(appSource, /alive\s*&& loadDrawingId === requestedDrawingIdRef.current\s*&& isScopeCurrent\(\)/)
    assert.match(appSource, /\[mock, isEditFixture, intakeRetryKey, REQUESTED_DRAWING_ID, DRAWING_SOURCE,/)
    assert.equal(appSource.split("drawingLoad.drawingId === REQUESTED_DRAWING_ID && drawingLoad.state === 'absent'").length - 1, 2)
    assert.ok(appSource.includes("drawingSeated={drawingLoad.drawingId === REQUESTED_DRAWING_ID && drawingLoad.state === 'seated'}"))
    assert.ok(appSource.includes('consoleIntake={intake}'))
    const start = appSource.indexOf('    let alive = true', appSource.indexOf('// load session (intake'))
    const end = appSource.indexOf('  }, [mock, isEditFixture, intakeRetryKey', start)
    assert.ok(start > 0 && end > start)
    const body = appSource.slice(start, end)
    const proofStart = appSource.indexOf('  const sessionProof = useMemo(')
    const proofBody = appSource.slice(proofStart, appSource.indexOf('  useEffect(() => {', proofStart))
    for (const result of ['success', 'absent', 'failed']) {
      const loads = [], seats = [], requests = [], proofs = []
      const requestedDrawingIdRef = { current: 'A' }
      const noop = () => {}
      const scope = {}
      const snapshot = { status: 'checking', tokenRevision: 0, recoveries: 0, reason: null }
      const context = {
        REQUESTED_DRAWING_ID: 'A', DRAWING_SOURCE: 'A', requestedDrawingIdRef,
        isScopeCurrent: () => true, hasDrawingSelection,
        mock: false, knownGuest: false, isEditFixture: false, resetDrawing: noop,
        setDrawingLoad: (value) => loads.push(value), setLoadErr: noop,
        resetCatalogTransient: noop, clearToast: noop, setDrawer: noop,
        setTenant: noop, setTier: noop, setOrg: noop, clearAgentSession: noop,
        mockVersions: { reset: noop }, seatIntake: (value) => seats.push(value),
        sessionActions: { checking: noop, activate: value => { proofs.push(value); snapshot.status = 'active' } },
        useMemo: fn => fn(), sessionProofScope: scope, sessionProofScopeRef: { current: scope },
        session: { ...snapshot, controller: { getSnapshot: () => snapshot } },
        sessionAuthorization: 'Bearer token', authHeaders: () => ({ Authorization: 'Bearer token' }),
        setSignedIn: noop, isSignedIn: () => true,
        getSession: (_, source) => new Promise((resolve, reject) => requests.push({ source, resolve, reject })),
        getDrawingVersions: async () => ({ head: 1 }), adoptOrgId: noop,
        humanizeError: () => 'failed', is401: () => false,
      }
      context.sessionProof = new Function(...Object.keys(context), `${proofBody}; return sessionProof`)(...Object.values(context))
      const run = () => new Function(...Object.keys(context), body)(...Object.values(context))
      const cleanA = run()
      requestedDrawingIdRef.current = 'B'
      context.REQUESTED_DRAWING_ID = 'B'
      context.DRAWING_SOURCE = 'B'
      const cleanB = run()
      if (result === 'success') requests[0].resolve({ intake: { dwg: 'A' } })
      else requests[0].reject({ status: result === 'absent' ? 404 : 503 })
      await new Promise((done) => setImmediate(done))
      assert.deepEqual(loads, [{ drawingId: 'A', state: 'pending' }, { drawingId: 'B', state: 'pending' }])
      assert.deepEqual(seats, [])
      assert.deepEqual(proofs, [])
      assert.deepEqual(requests.map((request) => request.source), ['A', 'B'])
      requests[1].resolve({ intake: { dwg: 'B' }, tenant: 'tenant-b', tier: 'hosted_pro', org: 'org-b' })
      await new Promise((done) => setImmediate(done))
      assert.deepEqual(loads.at(-1), { drawingId: 'B', state: 'seated' })
      assert.deepEqual(seats, [{ dwg: 'B' }])
      assert.deepEqual(proofs, [{ tenant: 'tenant-b', tier: 'hosted_pro', org: 'org-b' }])
      cleanA(); cleanB()
    }
  })
})

describe('one-shell profile band', () => {
  it('mounts one band from the shell contract and retains unavailable quick actions', () => {
    assert.equal((appSource.match(/<CockpitTopBand\b/g) || []).length, 1)
    assert.match(appSource, /studioShell && surfaceSlots\.toolbar\.ribbon && \(\s*<CockpitTopBand/)
    assert.match(appSource, /const WORKSPACE_QUICK_BEFORE = Object\.freeze\(/)
    assert.match(appSource, /const WORKSPACE_QUICK_AFTER = Object\.freeze\(/)
    for (const id of ['quick-import-dxf', 'quick-save-version', 'quick-undo-edit', 'quick-redo-edit', 'quick-undo', 'quick-redo']) {
      assert.ok(appSource.includes(`id: '${id}'`), `missing quick action ${id}`)
    }
  })
})

describe('W4g S08-c: the Details drawer carries sanitized diagnostics', () => {
  it('imports the diagnostics composer and request failure collector', () => {
    assert.match(appSource, new RegExp("import \\{[^}]*\\bcomposeDiagnostics\\b[^}]*\\} from './diagnostics\\.js'"))
    assert.match(appSource, new RegExp("import \\{[^}]*\\brecentRequestFailures\\b[^}]*\\} from './api\\.js'"))
  })

  it('includes served identity and sanitized diagnostics in session details', () => {
    const start = appSource.indexOf('const sessionDetails = useMemo(')
    assert.notEqual(start, -1)
    const end = appSource.indexOf('}, [', start)
    assert.notEqual(end, -1)
    const body = appSource.slice(start, end)
    for (const literal of ['servedSourceSha:', 'taskRevisionOf(', 'diagnostics: composeDiagnostics({', 'collectRefusals(document)']) {
      assert.ok(body.includes(literal), `missing session diagnostics: ${literal}`)
    }
  })

  it('passes checkout failure metadata to the banner and exposes the build on Details hover', () => {
    const checkout = appSource.match(/<CheckoutControls\s[\s\S]*?\/>/)?.[0]
    assert.ok(checkout)
    assert.ok(checkout.includes('failure={checkout.failure}'))
    const details = appSource.match(new RegExp('<button[^>]*onClick=\\{openSessionDetails\\}[^>]*>Details</button>'))?.[0]
    assert.ok(details)
    assert.ok(details.includes('title={`Session details · build ${__BUILD_HASH__}`}'))
  })
})

describe('W4g S08-a: an explicit demo starts in mock', () => {
  it('gates registry and skills discovery on mock', () => {
    const start = appSource.indexOf('const [catalogSkills, setCatalogSkills]')
    const end = appSource.indexOf('}, [mock, knownGuest])', start)
    assert.ok(start >= 0 && end > start)
    const effect = appSource.slice(start, end + '}, [mock, knownGuest])'.length)
    const guard = effect.indexOf('if (mock || knownGuest)')
    assert.ok(guard >= 0 && guard < effect.indexOf('fetchSkills('))
    assert.ok(effect.endsWith('}, [mock, knownGuest])'))
    // The registry follows the catalog's tool list and is disabled on mock and for known guests.
    assert.equal(appSource.split('usePickerRegistry(').length - 1, 1)
    assert.ok(appSource.includes('const registryEntries = usePickerRegistry(!mock && !knownGuest, tools)'))
    assert.ok(!appSource.includes('fetchRegistry('))
  })
  it('gates PromptBox MCP discovery on mock', () => {
    const promptBox = appSource.match(/<PromptBox\s[\s\S]*?\/>/)?.[0]
    assert.ok(promptBox)
    assert.ok(promptBox.includes('mcpDiscoveryEnabled={!mock && !knownGuest}'))
    assert.ok(promptBox.includes('liveCallsAllowed={signedIn && !mock && !knownGuest && !signedOut}'))
    assert.ok(promptBox.includes('mock={mock}'))
  })
  it('decides explicit demo mode in the lazy initial state', () => {
    assert.match(appSource, new RegExp('useState\\(\\(\\) => config\\.mockDefault[\\s\\S]{0,200}explicitDemo\\(\\{'))
    assert.match(appSource, new RegExp("import \\{[^}]*\\bexplicitDemo\\b[^}]*\\} from './demoState\\.js'"))
  })
  it('renders the operator probe once and only when signed in outside mock and known guests', () => {
    assert.equal(appSource.split('<OperatorEntry />').length - 1, 1)
    assert.ok(appSource.split('\n').some((line) => line.includes('{!mock && !knownGuest && signedIn && <OperatorEntry />}')))
  })
  it('gates add-ons on sign-in and delegates click focus to the dialog-aware guard', () => {
    assert.ok(appSource.includes('{!mock && !knownGuest && !signedOut && signedIn && <AddonsPanel'))
    assert.ok(appSource.includes('if (shouldSkipPromptFocus(t)) return'))
    const stage = readFileSync(new URL('./site/ToolCast.jsx', import.meta.url), 'utf8')
    const promptBox = stage.match(/<PromptBox\s[\s\S]*?\/>/)?.[0]
    assert.ok(promptBox?.includes('liveCallsAllowed={isSignedIn() && !transportMock}'))
    assert.ok(promptBox?.includes('mock={PUBLIC_DEMO}'))
  })
  it('preserves the live session transitions and the 401 auto-demo hatch', () => {
    const identityStart = appSource.indexOf('    getSessionIdentity(false)')
    const drawingStart = appSource.indexOf('// load session (intake + sign-in proof)')
    assert.ok(identityStart > 0 && drawingStart > identityStart)
    const proof = appSource.slice(appSource.lastIndexOf('  useEffect(', identityStart), drawingStart)
    for (const literal of [
      'if (mock) return',
      'sessionActions.checking()',
      'sessionProof.activate(identity)',
      "sessionActions.requireAuth('/api/session/identity')",
      'if (is401(e)) {',
      'if (shouldAutoDemo({ authRequired: true, authConfigured, mock, signedIn: isSignedIn() })) setMock(true)',
    ]) assert.ok(proof.includes(literal), `missing session contract: ${literal}`)
    assert.doesNotMatch(proof, /REQUESTED_DRAWING_ID|DRAWING_SOURCE|getDrawingVersions/)
    const shared = appSource.slice(appSource.indexOf('  const sessionProof = useMemo('), appSource.lastIndexOf('  useEffect(', identityStart))
    for (const literal of ['sessionProofScopeRef.current === sessionProofScope',
      'getSnapshot().tokenRevision === session.tokenRevision',
      'getSnapshot().recoveries === session.recoveries',
      "getSnapshot().reason !== 'signed_out'", 'authHeaders().Authorization === sessionAuthorization',
      'sessionActions.activate({ tenant: t, tier: ti, org: o })']) {
      assert.ok(shared.includes(literal), `missing shared proof fence: ${literal}`)
    }
    assert.ok(proof.indexOf('if (is401(e)) {') < proof.indexOf('setLoadErr(humanizeError(e))'))
    const drawingEnd = appSource.indexOf('// Auth0 return leg:', drawingStart)
    const drawing = appSource.slice(drawingStart, drawingEnd)
    assert.ok(drawing.includes('sessionProof.current(true)'))
    assert.ok(drawing.includes('sessionProof.activate({ tenant: t, tier: ti, org: o })'))
    assert.ok(drawing.indexOf('sessionProof.activate(') < drawing.indexOf('await getDrawingVersions('))
    assert.ok(drawing.includes("sessionActions.requireAuth('/api/session')"))
    assert.doesNotMatch(drawing, /setTenant|setTier|setOrg/)
  })
})

describe('W4g bleed-2b: profile presentation preserves the engine document', () => {
  it('mounts the head opener after the engine document under its own studio and engine gates', () => {
    const ribbonEnd = appSource.indexOf('</DraftingRibbon>')
    const engine = appSource.indexOf('<EngineDocumentView')
    const opener = appSource.indexOf('<EngineHeadOpener')
    const guard = appSource.lastIndexOf('{ENV_CAD_EDIT && studioGround && (', opener)
    assert.equal(appSource.split('<EngineHeadOpener').length - 1, 1)
    assert.ok(ribbonEnd >= 0 && engine >= 0)
    assert.ok(opener > ribbonEnd && opener > engine)
    assert.ok(guard >= 0)
    assert.doesNotMatch(appSource.slice(guard, opener), /</)
    assert.match(appSource.slice(opener, appSource.indexOf('/>', opener)), /enabled=\{!projectMode && !!studioGround && !!drafting && !!intake\}/)
    assert.match(appSource.slice(opener, appSource.indexOf('/>', opener)), /standDown=\{projectMode\}/)
  })
  it('mounts the engine document after the drafting ribbon under the studio and engine gates', () => {
    const ribbonStart = appSource.indexOf('{studioShell && surfaceSlots.toolbar.ribbon && studioRibbonHost && createPortal(')
    const ribbonEnd = appSource.indexOf('</DraftingRibbon>', ribbonStart)
    const engine = appSource.indexOf('<EngineDocumentView')
    assert.ok(ribbonStart >= 0 && ribbonEnd > ribbonStart)
    assert.ok(engine > ribbonEnd)
    assertEngineDocumentGate()
    assert.equal(appSource.split('<EngineDocumentView').length - 1, 1)
  })
  it('closes Start before requesting a profile and commits the URL with the state', () => {
    const selectStart = appSource.indexOf('const onSelectSurface =')
    const selectEnd = appSource.indexOf('[returnToDrawing, request])', selectStart)
    assert.ok(selectStart >= 0 && selectEnd > selectStart)
    const select = appSource.slice(selectStart, selectEnd)
    assert.match(select, /returnToDrawing\(\)\s+request\(id\)/)
    assert.doesNotMatch(select, /setActiveSurface|replaceState/)
    const commitStart = appSource.indexOf('const onCommit =')
    const commitEnd = appSource.indexOf('}, [])', commitStart)
    assert.ok(commitStart >= 0 && commitEnd > commitStart)
    const commit = appSource.slice(commitStart, commitEnd)
    assert.match(commit, /setActiveSurface\(id\)/)
    assert.match(commit, /searchForProductSurface\(window\.location\.search, id\)/)
    assert.match(commit, /window\.history\.pushState/)
    assert.match(appSource, /committed: activeSurface, onCommit, isDrafting: groundShowsDrawing/)
  })
  it('settles presentation at drawing actions and exposes phases only in the studio', () => {
    assert.match(appSource, new RegExp('<EngineSessionProvider[^>]+onBeforeEdit=\\{closeStartForChange\\}\\s+onBeforeArm=\\{onBeforeArm\\}'))
    assert.match(appSource, new RegExp('const \\{ phase, request, settle, exitPending \\} = useStudioTransition\\('))
    const clickStart = appSource.indexOf('onClickCapture=')
    const clickEnd = appSource.indexOf('onChangeCapture=', clickStart)
    assert.ok(clickStart >= 0 && clickEnd > clickStart)
    const click = appSource.slice(clickStart, clickEnd)
    assert.match(click, new RegExp('if \\(exitPending\\(\\)\\) \\{\\s*event\\.preventDefault\\(\\);\\s*event\\.stopPropagation\\(\\);\\s*return\\s*\\}\\s*settle\\(\\)\\s+returnToDrawing\\(\\)'))
    assert.match(click, /settle\(\)\s+returnToDrawing\(\)/)
    const armStart = appSource.indexOf('const onBeforeArm = useCallback(')
    const armEnd = appSource.indexOf('}, [', armStart)
    assert.ok(armStart >= 0 && armEnd > armStart)
    assert.match(appSource.slice(armStart, armEnd), /if \(exitPending\(\)\) return false\s+settle\(\)\s+return true/)
    const start = appSource.indexOf('const closeStartForChange =')
    const end = appSource.indexOf('const onReturnToDrawing =', start)
    assert.match(appSource.slice(start, end), /settle\(\)/)
    assert.match(appSource, new RegExp("data-studio-transition=\\{studioGround && phase !== 'idle' \\? phase : undefined\\}"))
    assert.match(appSource, /const effectiveGround = studioGround \? \(surfaceSlots\.chrome\.shell === 'cockpit' \? surfaceGround\(activeSurface\) : boardVisible \? 'board' : surfaceGround\(activeSurface\)\) : null/)
    assert.match(appSource, /const leavingGround = useLeavingGround\(effectiveGround\)/)
    assert.match(appSource, new RegExp('leavingGround=\\{leavingGround\\}'))
    const viewer = appSource.slice(appSource.indexOf('? createPortal(<div className="studio-ground-viewer"'), appSource.indexOf(': viewerEl', appSource.indexOf('? createPortal(<div className="studio-ground-viewer"')))
    assert.match(viewer, /data-ground-phase=/)
    assert.match(viewer, /aria-hidden=/)
    assert.match(viewer, /inert=/)
  })
  it('leaving studio chrome takes no pointer', () => {
    const css = readFileSync(new URL('./site/landing.css', import.meta.url), 'utf8')
    const selector = '.studio-shell .app[data-studio-transition="out"] :is('
    const start = css.indexOf(selector)
    assert.ok(start >= 0)
    const open = css.indexOf('{', start)
    const close = css.indexOf('}', open)
    assert.ok(open > start && close > open)
    assert.match(css.slice(open + 1, close), /pointer-events:\s*none\s*;/)
  })
})

describe('W4g bleed-2a: one canvas across CAD and Solar CAD', () => {
  it('passes a palette revision to the studio viewer', () => {
    const viewer = appSource.slice(appSource.indexOf('const viewerEl = ('), appSource.indexOf('const legendEl ='))
    assert.match(viewer, /paletteRevision=\{studioGround \? \(surfaceSlots\.groundMaterial\.layerAccent === 'solar' \? 'solar' : 'base'\) : undefined\}/)
    assert.match(viewer, /colorForLayer=\{studioGround \? studioColorForLayer : surfaceColorForLayer\}/)
  })
  it('keeps the studio colour callback stable through its render-time ref', () => {
    assert.match(appSource, /surfaceColorForLayerRef\.current = surfaceColorForLayer/)
    assert.match(appSource, /const studioColorForLayer = useCallback\(\(layer\) => surfaceColorForLayerRef\.current\(layer\), \[\]\)/)
  })
  it('only rebuilds for callback identity when no revision is supplied', () => {
    assert.ok(!viewerSource.includes('[activeIntake, colorForLayer, background, panelSculpture]'))
    assert.ok(viewerSource.includes('paletteRevision === undefined'))
  })
  it('exports the in-place layer recolouring helper', () => {
    assert.match(viewerSource, /export function recolorLayerGroups\(/)
  })
  it('ignores zero-size resize notifications before resizing the renderer', () => {
    // The camera carry (W5 #123) resizes the renderer only when the mount size
    // changed; the zero-size return must still come first.
    assert.match(viewerSource, new RegExp('function onResize\\(\\)\\s*\\{\\s*const w = mount\\.clientWidth, h = mount\\.clientHeight\\s*if \\(!\\(w > 0\\) \\|\\| !\\(h > 0\\)\\) return\\s*if \\(w !== rendererWidth \\|\\| h !== rendererHeight\\) \\{\\s*rendererWidth = w; rendererHeight = h\\s*renderer\\.setSize\\('))
  })
})

const appNoComments = decomment(appSource)
const stripped = esbuild.transformSync(appSource, { loader: 'jsx' }).code
describe('studio unobstructed drawing viewport', () => {
  it('passes the measured safe rectangle only in the studio', () => {
    assert.match(appNoComments, new RegExp('safeRect=\\{studioGround \\? drawingViewport : null\\}'))
    assert.ok(appNoComments.includes("useDrawingViewport(studioGround && groundShowsDrawing(activeSurface) ? studioGround : null, surfaceSlots.chrome.shell === 'cockpit' ? ENVIRONMENT_OCCLUDERS : STUDIO_DRAWING_OCCLUDERS)"))
    assert.ok(appNoComments.includes('drawingViewportRef.current = drawingViewport'))
  })
  it('uses safe bounds for result visibility and Show result framing', () => {
    const start = appNoComments.indexOf('const maxInvalidFrames =')
    const show = appNoComments.indexOf('const showCreatedResult =', start)
    const end = appNoComments.indexOf('const seatVersion =', show)
    const visibility = appNoComments.slice(start, show)
    const framing = appNoComments.slice(show, end)
    assert.ok(visibility.includes('drawingViewportRef.current'))
    assert.ok(visibility.includes('canvasRect.left + safe.left'))
    assert.ok(visibility.includes('< 8'))
    assert.ok(framing.includes('drawingViewportRef.current'))
    assert.ok(framing.includes('viewer.frame('))
    assert.ok(framing.includes('viewer.setView('))
  })
  it('names the existing and navigation occluders and excludes growing command chrome and the view cube', () => {
    assert.match(appNoComments, /import \{ STUDIO_DRAWING_OCCLUDERS \} from '.\/site\/drawingOccluders.js'/)
    const start = occluderSource.indexOf('const STUDIO_DRAWING_OCCLUDERS = Object.freeze(')
    assert.ok(start >= 0)
    const end = occluderSource.indexOf('\n])', start)
    assert.ok(end >= 0)
    const list = occluderSource.slice(start, end)
    for (const selector of ['header.top', '#drafting-ribbon', '.viewer-toolbar', '[data-testid="cockpit-view"]',
      '.properties-dock', '.bar.bar-command-line', 'footer.foot-bar', '.rail-stack']) assert.ok(list.includes(selector), selector)
    assert.ok(list.includes('reserve: 50'))
    for (const entry of ["['[data-nav-find]', 'top']", "['[data-cad-overview]', 'right']", "['[data-nav-objects]:not([open])', 'top']", "['[data-nav-objects][open]', 'left']"]) {
      assert.ok(list.includes(entry), entry)
    }
    assert.ok(!list.includes("'.bar-dock'"))
    assert.ok(!list.includes("['[data-cad-overview]', 'nearest']"))
    assert.ok(!list.includes("['[data-nav-objects]', 'nearest']"))
    assert.ok(!list.includes('cockpit-prompt'))
    assert.ok(!list.includes('cockpit-cube'))
  })
})
describe('Studio navigation shared wiring', () => {
  it('shares a live navigation source ref and the full hook return object', () => {
    assert.match(stripped, /const navigationSourceRef = useRef\(null\)/)
    const hook = stripped.slice(stripped.indexOf('useViewNavigation({'))
    assert.ok(hook.slice(0, hook.indexOf('});')).includes('navigationSource: navigationSourceRef'))
    assert.ok(stripped.includes('const viewNavigation = useViewNavigation({'))
    assert.match(stripped, /const\s*\{\s*pushView: pushViewSnapshot,\s*fit: fitWithHistory,\s*back: viewBack,\s*up: viewUp,\s*announcement: viewAnnouncement,?\s*\}\s*= viewNavigation/)
  })

  it('passes the shared viewer and navigation bindings to the navigation tools and editor', () => {
    const tools = appNoComments.match(/<DrawingNavigationTools\s[^>]*\/>/)?.[0]
    assert.ok(tools)
    for (const prop of ['viewerRef={viewerRef}', 'navigationSourceRef={navigationSourceRef}', 'navigation={viewNavigation}']) {
      assert.ok(tools.includes(prop), prop)
    }
    const editor = appNoComments.match(/<CadEditSurface\s[\s\S]*?\/>/)?.[0]
    assert.ok(editor?.includes('viewerRef={viewerRef}'))
  })

  it('mounts the overview directly after the tools only on the drawing ground', () => {
    assert.ok(appNoComments.includes("import CadOverview from './site/CadOverview.jsx'"))
    assert.match(appNoComments, new RegExp('<DrawingNavigationTools\\s[^>]*/>\\s*\\{studioGround && groundShowsDrawing\\(activeSurface\\) && <CadOverview viewerRef=\\{viewerRef\\} />\\}'))
    assert.equal((appNoComments.match(/<CadOverview\b/g) || []).length, 1)
    const overview = decomment(readFileSync(new URL('./site/CadOverview.jsx', import.meta.url), 'utf8'))
    assert.ok(overview.includes('export default function CadOverview('))
    assert.ok(overview.includes('data-cad-overview'))
  })
})
describe('S3 viewer Back and Up history wiring', () => {
  it('owns one current bounded history, suspends it for AutoCAD, and the live hook survives comment stripping', () => {
    // SCB3e allocates a temporary history for AutoCAD and restores the browser history by reference.
    assert.equal((appNoComments.match(/createViewHistory\(\)/g) || []).length, 2)
    assert.ok(appNoComments.includes('if (!viewHistoryRef.current) viewHistoryRef.current = createViewHistory()'))
    const update = appNoComments.slice(appNoComments.indexOf('localCadUpdateRef.current = (update)'),
      appNoComments.indexOf('const bridge = createLocalCadBridge('))
    assert.match(update, /if \(!localCadSnapshotRef.current\) \x7b[\s\S]*?viewHistory: viewHistoryRef.current[\s\S]*?viewHistoryRef.current = createViewHistory\(\)/)
    assert.ok(appNoComments.includes('viewHistoryRef.current = snapshot.viewHistory'))
    assert.ok(appNoComments.includes('setViewHistorySize(snapshot.viewHistory.size())'))
    assert.ok(appNoComments.includes('const [viewHistorySize, setViewHistorySize] = useState(0)'))
    assert.ok(appNoComments.includes('history: viewHistoryRef.current, setHistorySize: setViewHistorySize'))
    assert.ok(stripped.includes('useViewNavigation({'))
  })
  it('pushes before Show result frames, inside the showCreatedResult slice', () => {
    const show = appNoComments.indexOf('const showCreatedResult =')
    const end = appNoComments.indexOf('const seatVersion =', show)
    assert.ok(show >= 0 && end > show)
    const framing = appNoComments.slice(show, end)
    const guard = framing.indexOf('if (!resultBounds) return')
    const push = framing.indexOf('pushViewSnapshot()')
    assert.ok(guard >= 0 && push > guard, 'the push follows the no-result guard')
    assert.ok(push < framing.indexOf('viewer.frame('), 'the push precedes the frame')
    assert.ok(push < framing.indexOf('viewer.setView('), 'the push precedes the setView fallback')
  })
  it('pushes before every other navigation jump: the ribbon Fit to bounds, the View cluster Fit and the cockpit Fit', () => {
    assert.match(appNoComments, /onClick=\{\(\) => \{ pushViewSnapshot\(\); viewerRef\.current\?\.fit\(\) \}\}>Fit to bounds</)
    assert.match(appNoComments, /const view = viewCluster\(\{[\s\S]*?onBeforeJump: pushViewSnapshot,[\s\S]*?\}\)/)
    assert.match(appNoComments, /<ViewCluster\s+viewerRef=\{viewerRef\}\s+onFit=\{fitWithHistory\}\s+canBack=\{viewHistorySize > 0\}\s+onBack=\{viewBack\}\s+onUp=\{viewUp\}/)
  })
  it('clears the history in resetDrawingSelection and in one effect keyed on the engine document id', () => {
    const start = appNoComments.indexOf('const resetDrawingSelection = useCallback(')
    const end = appNoComments.indexOf('const reportDrawingError', start)
    assert.ok(start >= 0 && end > start)
    assert.ok(appNoComments.slice(start, end).includes('clearViewHistory()'))
    // SCB3e suspends the browser drawing's navigation history while the bridge owns the canvas.
    const effects = appNoComments.match(/useEffect\(\(\) => \{\s*if \(localCadActive\) return\s*if \(localCadHistoryRestoredRef.current\) \{\s*localCadHistoryRestoredRef.current = false\s*return\s*\}\s*clearViewHistory\(\)\s*\}, \[activeIntake\?\.documentId, localCadActive, clearViewHistory\]\)/g) || []
    assert.equal(effects.length, 1)
  })
})
describe('Start is a view inside the current workspace profile', () => {
  it('wires all three Start controls to one memory-only handler', () => {
    assert.match(appSource, new RegExp('className="doc-tab-start"\\s+onClick=\\{onOpenStart\\}'))
    assert.match(appSource, new RegExp('className="doc-tab-close"[\\s\\S]*?onClick=\\{onOpenStart\\}'))
    assert.match(appSource, new RegExp('<StatusTabs[^>]+onStart=\\{onOpenStart\\}'))
    assert.doesNotMatch(appNoComments, /onSelectSurface\('browser'\)/)
    const start = appNoComments.indexOf('const onOpenStart =')
    const end = appNoComments.indexOf('const returnToDrawing =', start)
    const handler = appNoComments.slice(start, end)
    assert.match(handler, /if\s*\(startOpenRef\.current\)\s*return\s+startOpenerRef\.current\s*=/)
    assert.match(handler, /setStartOpen\(true\)/)
    assert.doesNotMatch(handler, /onSelectSurface|setActiveSurface|history\.|dispatchEvent|setOpenProject/)
    assert.match(appNoComments, /\[startOpen, setStartOpen\] = useState\(false\)/)
  })

  it('requests heading focus from the board only when Start opens', () => {
    assert.match(appNoComments, /\[startFocusRequest, setStartFocusRequest\] = useState\(0\)/)
    const start = appNoComments.indexOf('const onOpenStart =')
    const end = appNoComments.indexOf('const returnToDrawing =', start)
    assert.match(appNoComments.slice(start, end), /setStartFocusRequest\(\(request\) => request \+ 1\)/)
    assert.equal((appNoComments.match(/setStartFocusRequest\(/g) || []).length, 1)
    assert.match(appNoComments, /<SurfaceGrounds\s[\s\S]*?startFocusRequest=\{startFocusRequest\}/)
    assert.doesNotMatch(appNoComments, /boardHeadingRef\.current\?\.focus\(\)/)
  })

  it('returns to the drawing at engine, catalog and version sinks', () => {
    assert.match(appNoComments, new RegExp('<EngineSessionProvider[^>]+onBeforeEdit=\\{closeStartForChange\\}'))
    const runStart = appNoComments.indexOf('const onRun = useCallback')
    const runEnd = appNoComments.indexOf('const onConfirmCatalogRun =', runStart)
    assert.notEqual(runStart, -1)
    assert.notEqual(runEnd, -1)
    assert.match(appNoComments.slice(runStart, runEnd), /if\s*\(writeLocked && isWrite\)\s*\{\s*setRunErr\(writeLockRefusalMessage\(lock, ownHolder\)\)\s*return null\s*\}\s*closeStartForChange\(\)/)
    for (const [name, target] of [
      ['onPreviewVersionTracked', 'onPreviewVersion'],
      ['onBackToHeadTracked', 'onBackToHead'],
      ['onRestoredTracked', 'onRestoreCommitted'],
    ]) {
      const start = appNoComments.indexOf(`const ${name} = useCallback`)
      const end = appNoComments.indexOf('])', start)
      assert.notEqual(start, -1)
      assert.notEqual(end, -1)
      const callback = appNoComments.slice(start, end + 2)
      assert.match(callback, new RegExp('closeStartForChange\\(\\)[\\s\\S]*?return ' + target + '\\(\\.\\.\\.args\\)'))
      assert.match(callback, new RegExp('\\[' + target + ', closeStartForChange\\]'))
    }
    for (const [prop, callback] of [
      ['onPreview', 'onPreviewVersionTracked'],
      ['onBackToHead', 'onBackToHeadTracked'],
      ['onRestored', 'onRestoredTracked'],
    ]) {
      assert.match(appNoComments, new RegExp('<VersionHistory\\s[^>]*' + prop + '=\\{' + callback + '\\}'))
    }
  })

  it('closes Start for changes without a synchronous flush or focus move', () => {
    const start = appNoComments.indexOf('const closeStartForChange = useCallback')
    const end = appNoComments.indexOf('const onReturnToDrawing =', start)
    assert.notEqual(start, -1)
    assert.notEqual(end, -1)
    const close = appNoComments.slice(start, end)
    assert.match(close, /if\s*\(!startOpenRef\.current\)\s*return/)
    assert.match(close, /startOpenRef\.current\s*=\s*false/)
    assert.match(close, /setStartOpen\(false\)/)
    assert.doesNotMatch(close, /flushSync|focus/)
    for (const [component, prop] of [
      ['EngineSessionProvider', 'onBeforeEdit'],
      ['ConversePanel', 'onBeforeWriteApproval'],
      ['VersionHistory', 'onBeforeRestore'],
    ]) {
      const mountStart = appNoComments.indexOf('<' + component)
      assert.notEqual(mountStart, -1)
      const mountEnd = appNoComments.indexOf('/>', mountStart)
      assert.notEqual(mountEnd, -1)
      assert.ok(appNoComments.slice(mountStart, mountEnd).includes(prop + '={closeStartForChange}'))
    }
  })

  it('closes Start before either viewer recovery request', () => {
    assert.match(appNoComments, /retryRefresh:\s*onRetryViewerRefreshRaw/)
    assert.match(appNoComments, /retryUnreadableHead:\s*retryUnreadableHeadRaw/)
    for (const name of ['onRetryViewerRefresh', 'retryUnreadableHead']) {
      const start = appNoComments.indexOf('const ' + name + ' = useCallback')
      const end = appNoComments.indexOf('])', start)
      assert.notEqual(start, -1)
      assert.notEqual(end, -1)
      const callback = appNoComments.slice(start, end + 2)
      assert.match(callback, new RegExp('closeStartForChange\\(\\)\\s+return '
        + name + 'Raw\\(\\.\\.\\.args\\)'))
      assert.match(callback, new RegExp('\\[' + name + 'Raw, closeStartForChange\\]'))
    }
  })
  it('shows the Run and Build gloss beside the shared prompt for every visible board', () => {
    const dock = appNoComments.indexOf('<div className="bar-dock">')
    assert.notEqual(dock, -1)
    const gloss = appNoComments.slice(dock, appNoComments.indexOf('</p>', dock))
    assert.match(gloss, /boardVisible &&/)
    assert.match(gloss, /START_BOARD_COPY\.gloss/)
    assert.match(gloss, /mock &&/)
    assert.doesNotMatch(gloss, /openProjectId/)
    assert.match(appNoComments, new RegExp('const shell = \\{\\s*startOpen,'))
    assert.match(appNoComments, /onCloseStart: onReturnToDrawing/)
    assert.match(appNoComments, new RegExp('boardVisible=\\{boardVisible\\}'))
  })
})
const promptBoxSessionBinding = /React\.createElement\(\s*PromptBox,\s*\{[^}]*\bsessionId:\s*agentSessionId\b/
const conversePanelSessionBinding = /React\.createElement\(\s*ConversePanel,\s*\{[^}]*\bsessionId:\s*agentSessionId\b/

// ---------------------------------------------------------------------------
// Orphaned-setter scan (slice 4a). Every `setX(...)` a module CALLS must have a
// declaration somewhere in that module: a useState destructure, a controller
// destructure (`const { setOverlayStale } = drawing`, including renames like
// `reportError: setRunErr`), a plain binding, a parameter, or a browser global.
//
// esbuild's output keeps ordinary comments, so a `setX(` written inside one
// would otherwise read as a live call: strip comments before scanning, or the
// pin reports a phantom orphan and gets muted by the next person.
//
// A naive `line.indexOf('//')` has the opposite failure: a string literal
// containing a URL (`'https://example.com'`) puts a `//` on the line before
// any real comment does, so the cut lands inside the string and silently
// drops every token after it — including a genuine setter call later on that
// same line.
//
// The two failures cannot be fixed as two independent regex passes run in
// either order: masking string literals BEFORE stripping comments treats
// every English contraction inside a comment ("the controller's alone",
// "this render's decision") as an unterminated string that swallows
// thousands of real characters — including live useState declarations —
// until the next stray apostrophe; stripping comments first, with a
// naive scanner, is exactly the original `//`-in-a-URL bug. Only a single
// pass that tracks "am I inside a string right now" and "am I inside a
// comment right now" as ONE mutually-exclusive state can get both right:
// a `//` is a comment only when no string is open, and a quote opens a
// string only when no comment is open (so an apostrophe on a commented-out
// line, or a `//` inside a real string, both stay inert).
// ---------------------------------------------------------------------------
const SETTER = 'set[A-Z][\\w$]*'
const BROWSER_SETTERS = new Set(['setTimeout', 'setInterval'])

function decomment(code) {
  let out = ''
  let i = 0
  const n = code.length
  while (i < n) {
    const ch = code[i]
    const next = code[i + 1]
    if (ch === '/' && next === '*') {
      i += 2
      while (i < n && !(code[i] === '*' && code[i + 1] === '/')) i++
      i += 2
      out += ' '
      continue
    }
    if (ch === '/' && next === '/') {
      i += 2
      while (i < n && code[i] !== '\n') i++
      continue // the newline itself is copied on the next loop iteration
    }
    if (ch === "'" || ch === '"' || ch === '`') {
      const quote = ch
      out += ch
      i++
      while (i < n && code[i] !== quote) {
        if (code[i] === '\\' && i + 1 < n) {
          out += code[i] + code[i + 1]
          i += 2
          continue
        }
        out += code[i]
        i++
      }
      if (i < n) { out += code[i]; i++ } // the closing quote
      continue
    }
    out += ch
    i++
  }
  return out
}

function orphanSetters(jsxSource) {
  const code = decomment(esbuild.transformSync(jsxSource, { loader: 'jsx' }).code)
  const declared = new Set(BROWSER_SETTERS)
  let match
  // Lookahead, never consume, on the trailing delimiter: two setters adjacent
  // in one destructure share the comma between them, and a consuming match
  // would swallow it and hide the second one.
  for (const pattern of [
    new RegExp(`\\[[^\\]]*?(${SETTER})\\s*(?=[,\\]])`, 'g'),
    new RegExp(`(?:[{,:]\\s*)(${SETTER})\\s*(?=[,}=])`, 'g'),
    new RegExp(`(?:const|let|var|function)\\s+(${SETTER})`, 'g'),
    new RegExp(`[(,]\\s*(${SETTER})\\s*(?=[,)=])`, 'g'),
  ]) while ((match = pattern.exec(code))) declared.add(match[1])

  const called = new Set()
  const callPattern = new RegExp(`(?<![.\\w$])(${SETTER})\\s*\\(`, 'g')
  while ((match = callPattern.exec(code))) called.add(match[1])
  return [...called].filter((name) => !declared.has(name)).sort()
}

// Bindings App declares AND passes into JSX. Add a row whenever a new one is
// introduced; the cost is one line and the failure it catches is a white screen.
const DECLARED_AND_USED = [
  { name: 'slashCommandActions', usedAs: 'commandActions' },
  { name: 'registryEntries', usedAs: 'registryEntries' },
  { name: 'catalogSkills', usedAs: 'skills: catalogSkills' },
  { name: 'agentSessionId', usedAs: 'sessionId: agentSessionId' },
]

describe('App.jsx wiring', () => {
  it('names the drawing refresh wait when interrupting a finished job', () => {
    const start = stripped.indexOf('onStopRun = useCallback')
    const end = stripped.indexOf('const anyFamilyOpen', start)
    assert.ok(start >= 0 && end > start, 'interrupt handler must survive the transform')
    const handler = stripped.slice(start, end)
    assert.match(handler, new RegExp('showToast\\(result != null\\s*\\?\\s*\\{\\s*text:\\s*`Stopped waiting for the drawing to refresh after \\$\\{tool\\}\\.`'))
    assert.match(stripped, /interruptRun,\s*selectedTool\?\.label,\s*selectedTool\?\.name,\s*currentJob\?\.job_id,\s*result,\s*mock,\s*showToast/)
    assert.match(stripped, /onInterruptRun: onStopRun/)
  })

  it('acknowledges interrupting live and mock runs after detaching', () => {
    const start = stripped.indexOf('onStopRun = useCallback')
    const end = stripped.indexOf('const anyFamilyOpen', start)
    assert.ok(start >= 0 && end > start, 'interrupt handler must survive the transform')
    const handler = stripped.slice(start, end)
    assert.match(handler, /interruptRun\(\);[\s\S]*showToast\(/)
    assert.match(handler, /selectedTool\?\.label \|\| selectedTool\?\.name \|\| "the run"/)
    assert.match(handler, new RegExp('text:\\s*mock\\s*\\?\\s*`Stopped waiting for \\$\\{tool\\}\\.`\\s*:\\s*currentJob\\?\\.job_id\\s*\\?\\s*`Stopped following \\$\\{tool\\}\\. It keeps running; find it in Jobs\\.`\\s*:\\s*`Stopped waiting for \\$\\{tool\\} to be accepted\\. If the server accepts it, it will appear in Jobs\\.`'))
  })

  it('WL52a U4 interrupt toasts prefer the label, then the catalog name, then the fallback', () => {
    for (const [selectedTool, tool] of [
      [{ name: 'count-by-layer' }, 'count-by-layer'],
      [{ label: 'Count by layer', name: 'count-by-layer' }, 'Count by layer'],
      [null, 'the run'],
    ]) {
      for (const [result, mock, currentJob, text] of [
        [{ ok: true }, false, { job_id: 'job-1' }, `Stopped waiting for the drawing to refresh after ${tool}.`],
        [null, true, null, `Stopped waiting for ${tool}.`],
        [null, false, { job_id: 'job-1' }, `Stopped following ${tool}. It keeps running; find it in Jobs.`],
        [null, false, null, `Stopped waiting for ${tool} to be accepted. If the server accepts it, it will appear in Jobs.`],
      ]) {
        const calls = []
        const stop = r13Evaluate(r13Callback('onStopRun'), {
          selectedTool, result, mock, currentJob,
          interruptSnapshotRef: { current: { tool: selectedTool?.name, elapsedMs: 1000 } },
          track: () => {}, interruptRun: () => calls.push('interrupt'),
          showToast: toast => calls.push(toast),
        })
        stop()
        assert.deepEqual(calls, ['interrupt', { text }])
      }
    }
  })

  it('names the quick tools as version history actions', () => {
    assert.match(stripped, /id: "quick-undo",\s*label: "Undo version"/)
    assert.match(stripped, /id: "quick-redo",\s*label: "Redo version"/)
  })

  it('only swallows parseable unarmed points, so comma prose reaches the catalog', () => {
    assert.match(stripped, /if \(parsePointExpression\(text\) !== null\)/)
    assert.doesNotMatch(stripped, /isPointExpression\(text\)/)
  })
  describe('S03 one drawing truth', () => {
    // The engine paints the viewer while shown; the console intake remains
    // the exact fallback when the consumer closes or unmounts.
    it('binds selection, geometry, legend, dock totals and status to the active intake', () => {
      const drawing = r13One(node => node.type === 'VariableDeclarator' && node.id.name === 'drawingIntake').init
      const engineIntake = r13One(node => node.type === 'VariableDeclarator' && node.id.name === 'projectEngineIntake').init
      const canonical = {}, active = {}, shown = {}, edited = {}
      for (const projectMode of [false, true]) for (const activeIntake of [null, active]) {
        for (const projectEditorEngine of [null, { scopeKey: 'current', intake: edited }, { scopeKey: 'stale', intake: edited }]) {
          const projectEngineIntake = r13Evaluate(engineIntake, { projectEditorEngine, projectEditorKey: 'current' })
          assert.equal(projectEngineIntake, projectEditorEngine?.scopeKey === 'current' ? edited : null)
          assert.equal(r13Evaluate(drawing, { projectMode, projectEngineIntake, projectDrawing: { intake: canonical }, activeIntake, shown }),
            projectMode ? projectEngineIntake || canonical : activeIntake || shown)
        }
      }
      assert.match(stripped, /countEntitiesByLayer\(drawingIntake\)/)
      assert.match(stripped, /selectEntity\(drawingIntake, selectedHandle,/)
      assert.match(stripped, /drawingIntake\.polylines \|\| \[\]/)
      assert.match(stripped, /drawingExtents\(drawingIntake\.polylines\)/)
      assert.match(appNoComments, new RegExp('<Legend\\s+layers=\\{drawingIntake.layers\\}'))
      assert.match(appNoComments, new RegExp('<CockpitStatus[^>]*shown=\\{drawingIntake\\}'))
      assertShownDocumentCustody()
      assert.match(appNoComments, /undoDepth: history.undoDepth, redoDepth: history.redoDepth/)
    })
    it('drops a result from a different document before resolving its handle', () => {
      assert.match(appNoComments, new RegExp('if \\(!resultCandidate \\|\\| !activeIntake \\|\\| resultCandidate.documentId !== activeIntake.documentId\\) return null'))
      assert.match(appNoComments, new RegExp('if \\(!intake \\|\\| \\(resultCandidate && resultCandidate.documentId !== intake.documentId\\)\\) \\{\\s*setResultCandidate\\(null\\)\\s*setOffscreenResult\\(null\\)'))
      assert.match(appNoComments, new RegExp('if \\(intake && history\\?\\.createdResult\\?\\.documentId === intake.documentId\\)'))
    })
    it('passes the visibility result and viewer pose handler to the dock', () => {
      assert.match(appNoComments, new RegExp('offscreenResult=\\{projectMode \\? null : offscreenResult\\}\\s+onShowResult=\\{showCreatedResult\\}'))
      const prop = r13One(node => node.type === 'JSXAttribute' && node.name.name === 'offscreenResult').value.expression
      const original = {}
      assert.equal(r13Evaluate(prop, { projectMode: true, offscreenResult: original }), null)
      assert.equal(r13Evaluate(prop, { projectMode: false, offscreenResult: original }), original)
      assert.match(stripped, new RegExp('viewer\\.setView\\(\\{\\s*center:'))
      assert.match(stripped, /pose\.zoom \* 0\.4 \/ span/)
    })
  })

  describe('W4g selection mirror back', () => {
    it('mounts StatusModesBridge under the engine flag', () => {
      assert.match(appSource, /\{ENV_CAD_EDIT && drafting && <StatusModesBridge \/>\}/)
    })
    it('passes the console selection setter to EngineDocumentView', () => {
      assert.match(appSource, /<EngineDocumentView\b(?:(?!\/>)[\s\S])*?\bonSelectedHandleChange=\{setSelectedHandle\}/)
    })
  })

  for (const { name, usedAs } of DECLARED_AND_USED) {
    it(`declares ${name} in executable code, not inside a comment`, () => {
      // Matches a plain binding (`const x =`) and an array destructure
      // (`const [x, setX] =`), which is how useState results are bound.
      const declared = new RegExp(
        `(const|let|var)\\s+(\\[\\s*)?${name}\\s*[,\\]=]`).test(stripped)
        || new RegExp(
          `(const|let|var)\\s+\\{[^}]*\\b(?:\\w+\\s*:\\s*)?${name}\\s*[,}]`).test(stripped)
      assert.ok(declared,
        `${name} does not survive comment-stripping — its declaration is inside a ` +
        'comment block, so any render that reads it throws ReferenceError')
    })

    it(`actually uses ${name} (${usedAs}) after declaring it`, () => {
      assert.ok(stripped.includes(usedAs),
        `${usedAs} is not referenced in the compiled output — the wiring is dead`)
    })
  }

  // Slice 3: "run the tool I just authored" is ONE honest path on both shells.
  // App used to arm the run straight off the provisional publish response, so a
  // publish that had not settled in the runnable catalog armed anyway. These
  // pins are source-level for the same reason the ones above are: nothing here
  // is reachable without rendering App, and publishedCatalogTool.test.mjs
  // remains the single oracle for the resolver's own behaviour.
  describe('authored-tool run path', () => {
    const useAuthoredBody = () => {
      const start = stripped.indexOf('onUseAuthored = useCallback')
      assert.notEqual(start, -1, 'onUseAuthored is not declared in executable code')
      return stripped.slice(start, start + 1400)
    }

    it('refetches the runnable catalog before it resolves anything', () => {
      assert.match(useAuthoredBody(), /await\s+loadCatalogTools\(\)/)
    })

    it('resolves through publishedCatalogTool, the one oracle', () => {
      assert.ok(stripped.includes('resolvePublishedCatalogTool'),
        'App does not import/call the shared published-tool resolver')
      assert.match(useAuthoredBody(), /resolvePublishedCatalogTool\(/)
    })

    it('surfaces the resolver message instead of arming the run', () => {
      const body = useAuthoredBody()
      assert.match(body, /catch/)
      assert.match(body, /showToast\(/)
      // The bail is BEFORE the commit, or the honesty is decorative.
      assert.ok(body.indexOf('showToast(') < body.indexOf('commitCatalogDecision('),
        'the error toast must precede the commit, not follow it')
    })

    it('stamps the authored provenance ToolCast already stamps', () => {
      assert.match(useAuthoredBody(), /source:\s*"authored"/)
    })

    it('hands the refetched record to armDecision instead of the stale list', () => {
      assert.match(useAuthoredBody(), /refreshedTool:\s*runnableTool/)
      const armStart = stripped.indexOf('armDecision = useCallback')
      assert.notEqual(armStart, -1)
      const armBody = stripped.slice(armStart, armStart + 1200)
      assert.match(armBody, /decision\.refreshedTool\?\.name === decision\.tool/)
    })

    it('fails when the resolver call is removed', () => {
      const mutated = appSource.replace(
        /runnableTool = resolvePublishedCatalogTool\(tool, refreshedTools\)/,
        'runnableTool = tool',
      )
      assert.notEqual(mutated, appSource, 'the falsification mutation must apply')
      const mutatedStripped = esbuild.transformSync(mutated, { loader: 'jsx' }).code
      const start = mutatedStripped.indexOf('onUseAuthored = useCallback')
      assert.doesNotMatch(mutatedStripped.slice(start, start + 1400),
        /resolvePublishedCatalogTool\(/)
    })
  })

  it('passes sessionId into the PromptBox element itself', () => {
    // Limit the match to the PromptBox props object, not another component
    // receiving the same session binding.
    assert.match(stripped, promptBoxSessionBinding)
  })

  it('rejects PromptBox sessionId={null} even while ConversePanel keeps its binding', () => {
    const mutated = appSource.replace(
      /(<PromptBox[\s\S]*?\bsessionId=\{)agentSessionId(\})/,
      '$1null$2',
    )
    assert.notEqual(mutated, appSource, 'the falsification mutation must target PromptBox')
    const mutatedStripped = esbuild.transformSync(mutated, { loader: 'jsx' }).code
    assert.match(mutatedStripped, conversePanelSessionBinding)
    assert.doesNotMatch(mutatedStripped, promptBoxSessionBinding)
  })

  it('disables image paste in the catalog command bar instead of dropping an attachment', () => {
    assert.match(stripped, /imageAttachmentsEnabled:\s*false/)
    const promptBox = readFileSync(new URL('./components/PromptBox.jsx', import.meta.url), 'utf8')
    assert.match(promptBox, /if \(!imageAttachmentsEnabled\)/)
    assert.match(promptBox, /Image paste is available in the assistant reply box/)
  })

  it('seats live intake with the mapped store drawing and its durable version summary', () => {
    // Bind the load to its starting identity so a later identity cannot receive its result.
    assert.match(appSource, /\/\/ load session \(intake[^\n]*\n\s*useEffect[^\n]*\n\s*let alive = true\s*const loadDrawingId = REQUESTED_DRAWING_ID/)
    assert.match(
      stripped,
      /drawingSummary\s*=\s*await getDrawingVersions\(false,\s*loadDrawingId\)/,
    )
    assert.match(
      stripped,
      /drawingId:\s*loadDrawingId[\s\S]*drawingState:\s*drawingSummary/,
    )
    assert.match(stripped, /fallbackDrawingId:\s*REQUESTED_DRAWING_ID/)
  })

  // Standardization slice 4a wrote this after making the exact mistake it
  // catches. Lifting the nav rail into site/NavRail.jsx moved the author fold's
  // `const [authorOpen, setAuthorOpen] = useState(false)` out of App while
  // SEVEN build-lane call sites kept calling setAuthorOpen(true). `npm run
  // build` passed (an undefined identifier in a callback is a RUNTIME
  // ReferenceError, not a build error), every unit row passed, and the first
  // click that opened the author panel would have thrown.
  //
  // The rows above catch a declaration swallowed by a comment; this catches a
  // declaration DELETED while its callers stayed, which is the shape every
  // extract-a-component refactor can produce. Generic on purpose: it needs no
  // maintenance when a new piece of state arrives.
  //
  // Slice 4a split the console's shell across four files (App.jsx plus the
  // extracted site/ToolCast.jsx, site/SurfaceFrame.jsx and site/NavRail.jsx),
  // and the exact mistake this pin exists for — a useState hoisted out while
  // its call sites stayed behind — can land in any one of the four just as
  // easily as it landed in App. Loop the same scan over all four; each module
  // is scanned on its own, since a setter genuinely declared in one and
  // called from another (a prop, not a closure) is not an orphan and this pin
  // must not treat cross-module wiring as a defect.
  const ORPHAN_SETTER_SOURCES = [
    { label: 'App.jsx', path: './App.jsx' },
    { label: 'site/ToolCast.jsx', path: './site/ToolCast.jsx' },
    { label: 'site/SurfaceFrame.jsx', path: './site/SurfaceFrame.jsx' },
    { label: 'site/NavRail.jsx', path: './site/NavRail.jsx' },
  ]

  for (const { label, path } of ORPHAN_SETTER_SOURCES) {
    it(`${label} calls no useState setter it does not declare (orphaned setter after a hoist)`, () => {
      const source = readFileSync(new URL(path, import.meta.url), 'utf8')
      assert.deepEqual(orphanSetters(source), [],
        `${label} calls these setters but declares none of them: a component `
        + 'extraction took the useState with it and left the call sites behind')
    })
  }

  it('fails when a setter declaration is deleted from under its callers', () => {
    // Falsification: remove the state setter used by the author-panel wrapper.
    const mutated = appSource.replace(
      /const \[authorOpen, setAuthorOpenState\] = useState\(false\)/, '')
    assert.notEqual(mutated, appSource, 'the falsification mutation must apply')
    assert.deepEqual(orphanSetters(mutated), ['setAuthorOpenState'])
  })

  it('refuses a live legacy write when version bootstrap did not produce a pin', () => {
    assert.match(
      stripped,
      /!mock\s*&&\s*isWrite\s*&&\s*catalogRunContextRef\.current\.projectId\s*==\s*null\s*&&\s*catalogRunContextRef\.current\.drawingVersion\s*==\s*null[\s\S]*setRunErr\([\s\S]*return/,
    )
  })

  it('derives the submitted drawing version from the tool capability', () => {
    assert.match(
      stripped,
      /dwgVersion:\s*drawingVersionForRun\(tool,\s*executionContext,\s*health\?\.aps_live\)/,
    )
  })

  it('binds the status bar regions to the width whose CSS styles them', () => {
    // P1 studio-shell pass. The three FootRegion wrappers are a WIDE-layout
    // construct: cockpit.css styles `.foot-region` only inside
    // `@media (min-width: 1024px)`. Below that the old shell's own rules do
    // the work, and they are CHILD selectors — `footer.foot-bar > *`
    // (styles.css:776-777) — so a wrapper there would hide every segment
    // from the only rules that style it, and the narrow status bar would
    // lose its layout silently on a viewport no unit test renders at.
    //
    // The gate is therefore `wideViewport`, which is literally
    // matchMedia('(min-width: 1024px)') in this file: the same breakpoint,
    // read once. Pinned in the transform (comments stripped) so the term
    // cannot be dropped as "redundant" by a later reader.
    assert.match(
      stripped,
      /footRegions\s*=\s*studioShell\s*&&\s*wideViewport/,
    )
    // ...and that gate is the ONLY thing deciding it, on every FootRegion:
    // three mounts, each reading the same binding, so they cannot disagree
    // about whether the bar is regioned and leave a half-wrapped footer.
    // Built from a string, not a regex literal: the honesty gate masks
    // comments and STRINGS and then balances braces per file, and it cannot
    // see a regex literal, so an escaped `\{` with no partner in one reads to
    // it as an unclosed block and the whole file is reported as untrustworthy
    // ("braces do not balance after comment/string masking"). Same pattern,
    // same match; the braces now sit inside a masked string.
    const gated = stripped.match(new RegExp('React\\.createElement\\(\\s*FootRegion,\\s*\\{\\s*on:\\s*footRegions\\b', 'g')) || []
    assert.equal(gated.length, 3, `expected 3 FootRegion mounts on footRegions, saw ${gated.length}`)
    assert.equal((stripped.match(/React\.createElement\(\s*FootRegion\b/g) || []).length, 3)
  })

  it('keeps the wide drafting properties dock mounted before drawing data exists', () => {
    // Standardization slice 2 renamed the surface term only: the mount gate is
    // now `dockSections` (the contract's rails.dock, truthy exactly where
    // `drafting` was) instead of `drafting`. What this pin guards is unchanged:
    // the dock must mount on a wide drafting surface BEFORE any drawing data
    // exists, so the entitlement controls cannot vanish into an honest-empty
    // state. The negative below is the regression it was written for: gating
    // the mount on data (legendEl || readoutEl) is the white-screen shape.
    assert.match(
      stripped,
      // A string for the same reason as the FootRegion pin above.
      new RegExp('if \\(studioGround && dockSections && wideViewport\\) \\{\\s*return[^;]*React\\.createElement\\(\\s*PropertiesDock'),
    )
    assert.doesNotMatch(
      stripped,
      /studioGround && (?:dockSections|drafting) && wideViewport && \(legendEl \|\| readoutEl\)/,
    )
  })

  // W4g-3b (one head): a save that carries a plan (the store's diff of the
  // head document) goes to the plan route, where the SERVER picks the commit
  // leg; a hand import (no plan) keeps the F-3 sidecar route. The opener is
  // the one caller that marks its load as the head.
  describe('W4g-3b: a save with a plan takes the plan route', () => {
    it('routes by the plan, inside the same checkout the F-3 save takes', () => {
      const start = stripped.indexOf('engineSaveTarget = ')
      assert.notEqual(start, -1)
      const body = stripped.slice(start, start + 4400)
      assert.match(body, /save: async \(bytes, parent, digest, plan = null, onStatus = null\)/)
      // W1: a hand import gets the real parent, and an unknown job keeps its fence.
      assert.match(body, /if \(parent == null\)\s*parent = \(await getDrawingVersions\(false, REQUESTED_DRAWING_ID\)\)\.head/)
      assert.match(body, /keepLock = error\?\.outcomeUnknown === true/)
      assert.match(body, /if \(acquired && !keepLock\)/)
      // W2: an unknown save reuses its own checkout until a terminal outcome.
      assert.match(stripped, /pendingSavesRef = useRef\((?:\/\*[^*]*\*\/\s*)?new Map\(\)\)/)
      assert.match(body, /pendingSavesRef\.current\.get\(REQUESTED_DRAWING_ID\)/)
      assert.match(body, /pendingSavesRef\.current\.set\(REQUESTED_DRAWING_ID/)
      assert.match(body, /pendingSavesRef\.current\.delete\(REQUESTED_DRAWING_ID\)/)
      const planCall = body.indexOf('saveDrawingVersionPlan(')
      const sidecarCall = body.indexOf('saveEditedDrawingVersion(')
      assert.notEqual(planCall, -1)
      assert.notEqual(sidecarCall, -1)
      assert.doesNotMatch(body, /save(?:DrawingVersionPlan|EditedDrawingVersion)\([^)]*chain\.head/)
      assert.match(body, /saveDrawingVersionPlan\(\s*REQUESTED_DRAWING_ID,\s*bytes,\s*parent,\s*digest,\s*plan\.mutations,\s*cap,\s*\{\s*onStatus,\s*fileName\s*\}\s*\)/)
      assert.match(body, /saveEditedDrawingVersion\(\s*REQUESTED_DRAWING_ID,\s*bytes,\s*parent,\s*digest,\s*cap,\s*\{\s*fileName\s*\}\s*\)/)
      assert.ok(planCall < sidecarCall, 'the plan route is tried first, behind the plan check')
      assert.match(body.slice(0, planCall), /if \(plan && plan\.mutations\)/)
      // Both calls sit inside the acquire -> save -> release try block.
      assert.ok(body.indexOf('try {') < planCall && body.indexOf('} finally {') > sidecarCall)
    })

    it('the opener marks its load as the head, so the store keeps a diff base', () => {
      const opener = readFileSync(new URL('./cadedit/EngineHeadOpener.jsx', import.meta.url), 'utf8')
      assert.match(opener, /openBytes\(bytes, headDocumentId\(drawingId, version\), \{ committed: true, version \}\)/)
    })
  })

  // W4g-2 (one head), kimi on #1008 finding 1: the dirty refusal must hold at
  // EXECUTION time, not only when the run is armed. The confirm strip stays
  // open while the drafter keeps drawing (engine tools never touch the run
  // intent), so onRun, every path's last stop before runJob, reads the
  // CURRENT fact from a ref and refuses before anything is submitted.
  describe('W4g-2 one head: unsaved browser edits refuse a write tool at execution time', () => {
    const onRunStart = stripped.indexOf('onRun = useCallback')
    const onRunBody = stripped.slice(onRunStart, onRunStart + 2600)

    it('onRun refuses a write tool while the engine is dirty, before runJob', () => {
      assert.notEqual(onRunStart, -1)
      const refusal = onRunBody.indexOf('engineDirtyRef.current')
      const run = onRunBody.indexOf('runJob(')
      assert.notEqual(refusal, -1, 'onRun must read engineDirtyRef.current')
      assert.notEqual(run, -1)
      assert.ok(refusal < run, 'the dirty refusal must precede runJob')
      assert.match(onRunBody.slice(refusal, run), /Save or discard your drawing edits before running[\s\S]*return null/)
    })

    it('the ref and the ribbon state are written by the one dirty-change callback the provider gets', () => {
      // Read as text spans rather than one brace-carrying pattern: the
      // honesty gate's scanner masks comments and strings and then balances
      // braces per file, and an escaped `\{` inside a regex literal reads to
      // it as an unclosed block (it reported this very file rather than
      // silently trusting it).
      const start = stripped.indexOf('onEngineDirtyChange = useCallback')
      assert.notEqual(start, -1, 'App must declare onEngineDirtyChange')
      const body = stripped.slice(start, start + 220)
      assert.match(body, /engineDirtyRef\.current = !!dirty/)
      assert.match(body, /setEngineDirty\(!!dirty\)/)
      const provider = stripped.indexOf('React.createElement(EngineSessionProvider')
      const providerLoose = provider === -1 ? stripped.indexOf('EngineSessionProvider,') : provider
      assert.notEqual(providerLoose, -1, 'the provider must be mounted')
      assert.match(stripped.slice(providerLoose, providerLoose + 400), /onDirtyChange:\s*onEngineDirtyChange/)
    })

    it('armDecision and onRun share the one write predicate', () => {
      const armStart = stripped.indexOf('armDecision = useCallback')
      assert.notEqual(armStart, -1)
      assert.match(stripped.slice(armStart, armStart + 2000), /isWrite = isWriteTool\(catalogTool\)/)
      assert.match(onRunBody, /isWrite = isWriteTool\(tool\)/)
    })

    it('arms after the platform session resolves even when the auth-only tenant echo is absent', () => {
      const armStart = stripped.indexOf('armDecision = useCallback')
      assert.notEqual(armStart, -1)
      const armBody = stripped.slice(armStart, armStart + 5200)
      assert.ok(armBody.includes('if (!mock && session.status !== "active")'))
      assert.ok(armBody.includes('Sign in to run tools.'))
      assert.equal(armBody.includes('if (!mock && !tenant) return'), false)
      const dependencyStart = armBody.indexOf('[tools, mock, session.status')
      assert.notEqual(dependencyStart, -1)
    })

    it('the ribbon memo recomputes when the engine dirty state flips', () => {
      // The deps array that closes the ribbon useMemo names engineDirty
      // (kimi on #1008 finding 2: read inside, absent from the deps).
      assert.match(stripped, /lastAuthoredTool,\s*onUseAuthored,\s*setFamilyOpen,\s*engineDirty\s*\]\)/)
    })

    it('fails when the execution-time refusal is removed', () => {
      const mutated = appSource.replace(/if \(isWrite && engineDirtyRef\.current\) \{[\s\S]*?return null\r?\n\s*\}\r?\n/, '')
      assert.notEqual(mutated, appSource, 'the falsification mutation must apply')
      const mutatedStripped = esbuild.transformSync(mutated, { loader: 'jsx' }).code
      const start = mutatedStripped.indexOf('onRun = useCallback')
      assert.doesNotMatch(mutatedStripped.slice(start, start + 2600), /engineDirtyRef\.current/)
    })
  })

  // W4g-1c (engine reach on the public demo): the opener mounts for mock
  // too, with the static sample DXF as its head at version 1; live keeps the
  // DXF route and the server's head. The rail-OFF and non-drafting gates are
  // unchanged (studioGround, drafting, intake).
  it('the head opener reaches the public demo through the static sample DXF', () => {
    assert.match(
      stripped,
      /React\.createElement\(\s*EngineHeadOpener,\s*\{[^}]*enabled:\s*!projectMode && !!studioGround && !!drafting && !!intake/,
    )
    assert.match(stripped, /React\.createElement\(\s*EngineHeadOpener,\s*\{[^}]*standDown:\s*projectMode/)
    assert.match(stripped, /headKey:\s*drawingState\?\.head \?\? \(mock \? 1 : null\)/)
    assert.match(stripped, /fetchDxf:\s*mock \? fetchSampleDxf : fetchDrawingDxf/)
    assert.match(stripped, /sourceKey:\s*mock \? "sample" : "live"/)
    assert.doesNotMatch(stripped, /enabled:\s*!!studioGround && !!drafting && !mock/)
  })

  it('passes the browser engine dirty state to the assistant approval card', () => {
    const binding = new RegExp('(<ConversePanel\\b(?:(?!/>)[\\s\\S])*?)\\s+engineDirty=\\{engineDirty\\}')
    assert.match(appSource, binding)
    const mutated = appSource.replace(binding, '$1')
    assert.notEqual(mutated, appSource, 'the falsification mutation must remove the ConversePanel attribute')
    assert.doesNotMatch(mutated, binding)
  })

  it('limits studio point picking and cursor readout to the viewer canvas', () => {
    for (const component of ['CanvasPointPicker', 'CockpitStatus']) {
      const mount = appNoComments.match(new RegExp('<' + component + '\\s[\\s\\S]*?/>'))?.[0]
      assert.ok(mount, component + ' mount exists')
      assert.match(mount, /canvasSelector="\.viewer-canvas"/)
      assert.match(mount, new RegExp('ground=\\{studioGround\\}'))
    }
  })

  it('opts studio frame and grounds into customer copy with explicit mock state', () => {
    const grounds = appNoComments.match(/<SurfaceGrounds\s[\s\S]*?\/>/)?.[0]
    assert.ok(grounds, 'SurfaceGrounds mount exists')
    assert.match(grounds, new RegExp('occluders=\\{STUDIO_DRAWING_OCCLUDERS\\}'))
    assert.match(grounds, /onCreateProject=\{onCreateProjectFromDrawing\}/)
    for (const component of ['SurfaceFrame', 'SurfaceGrounds']) {
      const mount = new RegExp('<' + component + '\\s[\\s\\S]*?/>|<' + component + '\\s[\\s\\S]*?>')
      // J1 gives the ground nested JSX panel props; its first /> now closes
      // ProjectStartPanel, not SurfaceGrounds. Read through the portal argument.
      // Read through to the portal argument because the slots carry their own '/>,'.
      const source = component === 'SurfaceGrounds'
        ? appNoComments.match(/<SurfaceGrounds\s[\s\S]*?\/>,\s*studioGround,/)?.[0]
        : appNoComments.match(mount)?.[0]
      assert.ok(source, component + ' mount exists')
      assert.match(source, new RegExp('studioPresentation=\\{Boolean\\(studioGround\\)\\}'))
      assert.match(source, new RegExp('mock=\\{mock\\}'))
    }
  })
})

// sf-w3-conversion-graph-surface. Text pins over App.jsx (they pin the wiring, not the behaviour; the
// behaviour rows live in SolarToolForm.test.jsx CS/TF and ribbonClusters.test.js CS).
describe('Conversion surface wiring', () => {
  it('CW3 prepareRunParams admits selection overlays through the tool params schema', () => {
    const start = appSource.indexOf('const prepareRunParams = useCallback')
    const end = appSource.indexOf('}, [selectedHandle])', start)
    assert.ok(start >= 0 && end > start)
    const prepare = appSource.slice(start, end)
    assert.ok(prepare.includes('const overlays = admittedOverlays(tool?.params, catalogRunOverlays({'))
    assert.ok(prepare.indexOf('admittedOverlays(') < prepare.indexOf('catalogRunOverlays({'))
  })

  it('CW1 the generic Solar form reads the drawing intake for its graph revision', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const start = live.search(/React\.createElement\(\s*SolarToolForm,/)
    assert.ok(start >= 0)
    const form = live.slice(start, start + 700)
    assert.match(form, /readIntake: SOLAR_SETTINGS_LOADERS\?\.readIntake/)
    assert.match(form, /drawingId: catalogRunContext\?\.drawingId \?\? null/)
    assert.match(form, /drawingVersion: catalogRunContext\?\.drawingVersion \?\? null/)
  })

  it('CW2 the result card gets the Solar refusal sentence behind the engine flag and Details humanizes errors', () => {
    const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
    const panel = live.search(/React\.createElement\(\s*ResultPanel,/)
    assert.ok(panel >= 0)
    assert.match(live.slice(panel, panel + 400), /result: shownResult,/)
    assert.match(live, /const shownResult = useMemo\(\s*\(\) => ENV_CAD_EDIT \? solarRefusalEnvelope\(result, selectedTool\) : result,\s*\[result, selectedTool\]\s*\)/)
    const details = live.slice(live.indexOf('const openRunDetails = useCallback'), live.indexOf('const shownResult = useMemo'))
    assert.match(details, /const env = result;/)
    assert.match(details, /humanizeError\(env.error\)/)
  })
})
describe('RAIL overview yields to the expanded job monitor', () => {
  it('RAIL wiring R1 on Solar CAD the drawing overview hides while the expanded job monitor is open on desktop', () => {
    // Comments are removed first, so a commented-out rule is absent and a brace inside a comment cannot end a block.
    const css = readFileSync(new URL('./site/cockpit.css', import.meta.url), 'utf8').split('\r').join('')
      .replace(/\/\*[\s\S]*?\*\//g, '')
    const rule = '.studio-shell .app[data-surface="solar"]:has(aside.rail:not([data-spine])) .cad-overview { display: none; }'
    const panel = '.studio-shell .app:is([data-surface="cad"], [data-surface="solar"]) aside.rail:not([data-spine]) {'
    const blocks = []
    for (let at = css.indexOf('@media (min-width: 1024px) {'); at >= 0; at = css.indexOf('@media (min-width: 1024px) {', at + 1)) {
      const open = css.indexOf('{', at)
      let depth = 1
      let end = open + 1
      for (; end < css.length && depth > 0; end += 1) {
        if (css[end] === '{') depth += 1
        else if (css[end] === '}') depth -= 1
      }
      assert.equal(depth, 0)
      blocks.push(css.slice(open + 1, end - 1))
    }
    const owner = blocks.filter((block) => block.includes(panel))
    assert.equal(owner.length, 1, 'exactly one desktop block owns the expanded job monitor panel')
    assert.ok(owner[0].includes(rule), 'the overview rule sits in the same desktop block as the expanded job monitor')
    assert.equal(css.split(rule).length - 1, 1, 'the overview rule appears exactly once')
    // The overview sits above the expanded monitor (z 24 over z 5), which is why it must give way.
    const overviewCss = readFileSync(new URL('./site/cadOverview.css', import.meta.url), 'utf8')
    assert.match(overviewCss, /\.cad-overview \{[^}]*z-index: 24;/)
    assert.match(owner[0].split(panel)[1].split('}')[0], /z-index: calc\(var\(--leaf-layer-base\) \+ 5\);/)
    // CAD keeps its overview: it reserves the monitor a grid column and moves the overview clear of it, so no
    // cockpit.css rule may hide the overview on CAD while the monitor is open.
    assert.equal(/data-surface="cad"[^{}]*:has\(aside\.rail:not\(\[data-spine\]\)\)[^{}]*\.cad-overview/.test(css), false)
    const shell = readFileSync(new URL('./site/studioShell.css', import.meta.url), 'utf8').split('\r').join('')
    const cadMoves = shell.split('.studio-shell .app[data-studio-shell="cockpit"][data-surface="cad"] :is(.cad-overview, .cockpit-cube-wrap, .cockpit-cube-wcs) {')
    assert.equal(cadMoves.length, 2, 'studioShell.css moves the CAD overview clear of the reserved rail exactly once')
    assert.match(cadMoves[1].split('}')[0], /right: calc\(var\(--ck-rail-width\) \+ 18px\);/)
  })
})

describe('S24 the URL keeps tool, drawer, own selection and camera view', () => {
  const LB = String.fromCharCode(123), RB = String.fromCharCode(125)
  const live = esbuild.transformSync(appSource, { loader: 'jsx' }).code
  const toolCastSource = readFileSync(new URL('./site/ToolCast.jsx', import.meta.url), 'utf8')
  const toolCastLive = esbuild.transformSync(toolCastSource, { loader: 'jsx' }).code
  const urlStateSource = readFileSync(new URL('./lib/urlState.js', import.meta.url), 'utf8')

  it('owns exactly the four allow-listed keys and never round-trips the search through URLSearchParams', () => {
    assert.ok(urlStateSource.includes("export const VIEW_PARAM_KEYS = Object.freeze(['tool', 'drawer', 'sel', 'cam'])"))
    assert.doesNotMatch(urlStateSource.replace(/\/\/[^\n]*/g, ''), /new URLSearchParams/)
    assert.ok(urlStateSource.includes("window.addEventListener('popstate', onChange)"))
    assert.ok(urlStateSource.includes("if (mode === 'push') window.history.pushState(" + LB + RB + ", '', url)"))
    assert.ok(urlStateSource.includes("else window.history.replaceState(window.history.state, '', url)"))
  })

  it('seats the drawer, the opened tool, the own selection and the camera in App (live code, not a comment)', () => {
    assert.match(appSource, /import \x7b pushOnOpen, useAsyncScope, useCameraViewParam, useViewParamSeat \x7d from \x27\.\/lib\/urlState\.js\x27/)
    for (const call of ["useViewParamSeat('drawer', " + LB, "useViewParamSeat('tool', " + LB, "useViewParamSeat('sel', " + LB]) {
      assert.ok(appSource.includes(call), `App must call ${call}`)
    }
    for (const call of ['useViewParamSeat("drawer"', 'useViewParamSeat("tool"', 'useViewParamSeat("sel"', 'useCameraViewParam(viewerRef']) {
      assert.ok(live.includes(call), `App's compiled code must keep ${call}`)
    }
    assert.ok(appSource.includes("value: drawer?.urlKey === 'details' ? 'details' : studioDrawer === 'none' ? null : studioDrawer,"))
    assert.ok(appSource.includes('value: openTool?.name ?? null,'))
    assert.ok(appSource.includes('value: selectedHandle == null ? null : String(selectedHandle),'))
    const selectionSeat = appSource.slice(appSource.indexOf("useViewParamSeat('sel', " + LB), appSource.indexOf('useCameraViewParam(viewerRef'))
    assert.ok(selectionSeat.includes('!selectEntity(drawingIntake, handle)'), 'URL selections must resolve in the loaded drawing')
    assert.ok(appSource.includes('useCameraViewParam(viewerRef, ' + LB + ' ready: drawingIntake != null ' + RB + ')'))
    const start = appSource.indexOf('const openSessionDetails = useCallback(')
    const body = appSource.slice(start, appSource.indexOf(RB + ', [', start))
    assert.ok(body.includes("urlKey: 'details'"), 'the session Details drawer is the one the URL names')
    // The bounded in-memory default stays; a URL drawer arrives through the seat's restore.
    assert.ok(appSource.includes("const [studioDrawer, setStudioDrawer] = useState('none')"))
  })

  it('seats the same keys in ToolCast only while its scene is active', () => {
    assert.match(toolCastSource, /import \x7b CAM_FOCUS, pushOnOpen, useViewParamSeat \x7d from \x27\.\.\/lib\/urlState\.js\x27/)
    for (const key of ['drawer', 'tool', 'sel', 'cam']) {
      const at = toolCastSource.indexOf(`useViewParamSeat('${key}', ` + LB)
      assert.ok(at >= 0, `ToolCast must seat ${key}`)
      assert.ok(toolCastSource.slice(at, toolCastSource.indexOf('\n  ' + RB + ')', at)).includes('enabled: active,'), `${key} seat is gated on the active scene`)
      assert.ok(toolCastLive.includes(`useViewParamSeat("${key}"`), `ToolCast's compiled code must keep the ${key} seat`)
    }
    assert.ok(toolCastSource.includes('onClick=' + LB + 'openAccountDetails' + RB))
    assert.ok(toolCastSource.includes("urlKey: 'details',"))
    assert.ok(toolCastSource.includes('ready: !busy && !jobRunning && Array.isArray(tools) && tools.length > 0,'), 'pending tool restores wait for the current run')
  })

  it('restores the catalog tool without hiding a resumed authoring request or interrupting a current run', () => {
    const start = toolCastSource.indexOf("useViewParamSeat('tool', " + LB)
    const end = toolCastSource.indexOf("useViewParamSeat('sel', " + LB, start)
    assert.ok(start >= 0 && end > start)
    const seatSource = toolCastSource.slice(start, end)
    const tool = { name: 'count-panels-near-edge' }
    function seat({ pointer = null, busy = false, jobRunning = false } = {}) {
      const selected = [], panels = []
      let config
      const context = {
        useViewParamSeat: (_key, value) => { config = value },
        selectedCatalogTool: null, active: true, busy, jobRunning, tools: [tool],
        authorStage: { pointer }, pushOnOpen: () => 'push',
        setSelectedCatalogTool: (value) => selected.push(value),
        setLeftView: (value) => panels.push(value),
      }
      new Function(...Object.keys(context), seatSource)(...Object.values(context))
      return { config, selected, panels }
    }
    for (const pointer of [null, { target_tool_name: tool.name }, { target_tool_name: tool.name, terminal_staged: true }]) {
      const restored = seat({ pointer })
      assert.equal(restored.config.ready, true)
      assert.equal(restored.config.onRestore(tool.name), true)
      assert.deepEqual(restored.selected, [tool])
      assert.deepEqual(restored.panels, [pointer ? 'author' : 'catalog'])
      assert.equal(restored.config.onRestore('missing-tool'), false)
      assert.equal(restored.config.onRestore(null), true)
      assert.deepEqual(restored.selected, [tool, null])
    }
    for (const state of [{ busy: true }, { jobRunning: true }]) {
      const waiting = seat(state)
      assert.equal(waiting.config.ready, false)
      assert.deepEqual(waiting.selected, [])
      assert.deepEqual(waiting.panels, [])
    }
  })

  it('leaves the router and SiteRoot alone and the drawing param with DrawingIdentityProvider', () => {
    const router = readFileSync(new URL('./site/router.js', import.meta.url), 'utf8')
    const siteRoot = readFileSync(new URL('./site/SiteRoot.jsx', import.meta.url), 'utf8')
    assert.doesNotMatch(router, /urlState/)
    const scopeImport = "import { useAsyncScope } from '../lib/urlState.js'"
    assert.ok(siteRoot.includes(scopeImport))
    assert.doesNotMatch(siteRoot.replace(scopeImport, ''), /urlState/)
    assert.ok(router.includes('return ' + LB + ' path: window.location.pathname, hash: window.location.hash ' + RB))
    assert.doesNotMatch(urlStateSource, /[\x27\x22]drawing[\x27\x22]/)
  })
})

describe('S23 agent checkpoint toast', () => {
  const LB = '{', RB = '}'
  // The live handler, comments removed (the legacy commented-out copy above
  // it disappears with them), evaluated with spies for every free name.
  function sliceBetween(source, from, to) {
    const start = source.indexOf(from)
    const end = source.indexOf(to, start)
    assert.ok(start >= 0 && end > start, `${from} must survive comment removal`)
    return source.slice(start, end)
  }
  const appHandler = sliceBetween(appNoComments, 'const onAttachAgentJob = useCallback', 'const onAuthor = useCallback')
  function appAttach({ mock = false, envelope }) {
    const h = {
      attachSharedJob: async () => envelope,
      showToast: [], undo: 0, tracked: [], selected: [],
    }
    const context = {
      useCallback: (callback) => callback,
      ...r13StandaloneGuard(),
      mock,
      track: (...args) => h.tracked.push(args),
      setSelectedTool: (value) => h.selected.push(value),
      attachSharedJob: (...args) => { h.attachArgs = args; return h.attachSharedJob() },
      showToast: (notice) => h.showToast.push(notice),
      onUndo: async (...args) => { h.undo += 1; h.undoArgs = args },
    }
    h.attach = new Function(...Object.keys(context), appHandler + '\nreturn onAttachAgentJob')(...Object.values(context))
    return h
  }
  const committed = { ok: true, tool: 'drawing.write', result: { new_version: { drawing_id: 'd1', version: 4 } } }

  it('S23-A1 an agent job that committed a version raises one keyed Checkpoint saved notice', async () => {
    const h = appAttach({ envelope: committed })
    assert.equal(await h.attach('job-1', 'drawing.write'), committed)
    assert.deepEqual(h.attachArgs, ['job-1', { toolName: 'drawing.write', persist: true }])
    assert.equal(h.showToast.length, 1)
    const [notice] = h.showToast
    assert.equal(notice.key, 'agent-checkpoint')
    assert.equal(notice.text, 'Checkpoint saved')
    assert.equal(notice.action.label, 'Undo')
  })

  it('S23-A2 the notice Undo runs the ribbon onUndo and nothing else', async () => {
    const h = appAttach({ envelope: committed })
    await h.attach('job-1', 'drawing.write')
    assert.equal(h.undo, 0, 'raising the notice must not undo anything')
    h.showToast[0].action.onClick({ type: 'click' })
    await Promise.resolve()
    assert.equal(h.undo, 1)
    assert.deepEqual(h.undoArgs, [])
  })

  it('S23-A3 no checkpoint for a failed job, a job with no new version, a superseded attach or mock', async () => {
    for (const envelope of [
      { ok: false, result: { new_version: { version: 4 } } },
      { ok: true, result: {} },
      { ok: true },
      null,
    ]) {
      const h = appAttach({ envelope })
      assert.equal(await h.attach('job-1', 'drawing.write'), envelope)
      assert.equal(h.showToast.length, 0, `no checkpoint for ${JSON.stringify(envelope)}`)
    }
    const mocked = appAttach({ mock: true, envelope: committed })
    assert.equal(await mocked.attach('job-1', 'drawing.write'), null)
    assert.equal(mocked.showToast.length, 0)
  })

  it('S23-A4 the handler lists what it reads and onUndo is declared before it', () => {
    assert.match(appHandler, new RegExp('\\' + RB + ', \\[attachSharedJob, mock, onUndo, showToast, refuseProjectSolar\\]\\)'))
    const undoAt = appNoComments.indexOf('const onUndo = useCallback')
    assert.ok(undoAt >= 0 && undoAt < appNoComments.indexOf('const onAttachAgentJob = useCallback'))
    assert.ok(stripped.includes('key: "agent-checkpoint"'), 'the keyed notice survives the transform')
  })

  it('S23-A5 the history drawer receives the ribbon Undo and its blocks for Rewind', () => {
    assert.match(appNoComments, new RegExp('<VersionHistory\\s[^>]*onUndo=\\' + LB + 'onUndo\\' + RB))
    assert.match(appNoComments, new RegExp('<VersionHistory\\s[^>]*undoDisabled=\\' + LB + 'versionBusy \\|\\| running \\|\\| !canUndo\\' + RB))
  })

  it('S23-T1 /try raises the same keyed checkpoint and its Undo reaches the bar Undo', async () => {
    // Raw source: the slice evaluated below keeps its comments, which are
    // valid inside the Function body.
    const toolCast = readFileSync(new URL('./site/ToolCast.jsx', import.meta.url), 'utf8')
    const retainedUndo = sliceBetween(toolCast, 'const undoActionRef = useRef(null)', 'const onCompleteVersion = useCallback')
    const handler = sliceBetween(toolCast, 'const attachJob = useCallback', 'const openResultDetails = useCallback')
    const h = { toasts: [], undo: 0 }
    const context = {
      useCallback: (callback) => callback,
      useRef: (value) => ({ current: value }),
      sessionReady: true,
      onJobLinked: () => {},
      attachTrackedJob: async () => committed,
      showToast: (notice) => h.toasts.push(notice),
      setPhase: () => {}, setError: () => {},
      workspace: { rehydrate: async () => {} },
      checkout: { actions: { refresh: () => {} } },
    }
    const made = new Function(...Object.keys(context), retainedUndo + handler + '\nreturn ' + LB + ' attachJob, undoActionRef, onUndo ' + RB)(...Object.values(context))
    made.undoActionRef.current = async () => { h.undo += 1 }
    await made.attachJob('job-1', 'arrange-panels-as-cat')
    assert.equal(h.toasts.length, 1)
    assert.equal(h.toasts[0].key, 'agent-checkpoint')
    assert.equal(h.toasts[0].text, 'Checkpoint saved')
    assert.equal(h.toasts[0].action.label, 'Undo')
    assert.equal(h.toasts[0].action.undo, true)
    assert.equal(h.toasts[0].action.onClick, made.onUndo)
    h.toasts[0].action.onClick()
    assert.equal(h.undo, 1)
    const undoAt = toolCast.indexOf('const undo = useCallback')
    assert.ok(undoAt > 0 && toolCast.indexOf('undoActionRef.current = undo', undoAt) > undoAt, 'the ref follows the bar Undo')
    assert.doesNotMatch(toolCast, /\bundoRef\b/, 'the checkpoint and version toasts share one Undo ref')
    assert.ok(handler.includes('[attachTrackedJob, checkout.actions, onJobLinked, onUndo, sessionReady, showToast, workspace]'))
    const rewindAt = toolCast.indexOf('rewind=' + LB + LB)
    assert.ok(rewindAt > 0 && toolCast.slice(rewindAt, rewindAt + 400).includes('run: () => undo(),'), 'the tab Rewind runs the bar Undo')
  })
})

describe('S20 console chrome', () => {
  const LB = String.fromCharCode(123), RB = String.fromCharCode(125), BT = String.fromCharCode(96)
  it('S20 the drawing line never renders a bare loading literal; it waits on useLoadingPhase and says Loading drawing', () => {
    assert.equal(/[\x27\x22\x60]loading[\x27\x22\x60]/.test(appNoComments), false)
    assert.match(appNoComments, /import \x7b useLoadingPhase \x7d from \x27\.\/lib\/loadingTiming\.js\x27/)
    assert.ok(appNoComments.includes("const drawingLoading = !shown && drawingLoad.state === 'pending'"))
    assert.ok(appNoComments.includes('const drawingLoadPhase = useLoadingPhase(drawingLoading)'))
    assert.ok(appNoComments.includes("const drawingLoadShown = drawingLoading && (drawingLoadPhase === 'shown' || drawingLoadPhase === 'long')"))
    const start = appNoComments.indexOf('<span className="meta">')
    const end = appNoComments.indexOf('</span>', appNoComments.indexOf('Loading drawing', start))
    assert.ok(start >= 0 && end > start)
    const meta = appNoComments.slice(start, end)
    assert.ok(meta.includes(': signedIn && !signedOut && drafting && drawingLoadShown && ('))
    assert.match(meta, /<span className="dot hollow" aria-hidden="true" \/>Loading drawing/)
  })

  it('S20 the Approvals chip shows a dot, not a number, and keeps the counted aria-label', () => {
    const label = 'aria-label=' + LB + BT + 'Pending approvals $' + LB + 'pendingApprovalCount' + RB + BT + RB
    const start = appNoComments.indexOf(label)
    assert.ok(start >= 0, 'the counted aria-label is kept')
    const chip = appNoComments.slice(start, appNoComments.indexOf('</button>', start))
    assert.equal(/\x7bpendingApprovalCount\x7d/.test(chip.slice(label.length)), false, 'no visible count inside the chip')
    assert.equal(/className=\x22key\x22/.test(chip), false)
    assert.ok(chip.includes(LB + 'pendingApprovalCount > 0 && !pendingApprovalsUnavailable && <span className="dot approvals-dot" aria-hidden="true" />' + RB))
    assert.ok(chip.includes(LB + 'pendingApprovalsUnavailable && <span className="dot red approvals-dot" aria-hidden="true" />' + RB))
  })

  it('S20 the nav rail seeds from and writes to the remembered preference', () => {
    assert.match(appNoComments, /import \x7b readNavExpanded, writeNavExpanded \x7d from \x27\.\/lib\/navExpandedPreference\.js\x27/)
    assert.ok(appNoComments.includes('const [navExpanded, setNavExpandedState] = useState(() => readNavExpanded())'))
    const start = appNoComments.indexOf('const setNavExpanded = useCallback((open) => ' + LB)
    const end = appNoComments.indexOf(RB + ', [])', start)
    assert.ok(start >= 0 && end > start)
    const setter = appNoComments.slice(start, end)
    assert.ok(setter.includes('setNavExpandedState(open)'))
    assert.ok(setter.includes('writeNavExpanded(!!open)'))
    // The rewritten comment cites the fork that overrides the rollback contract.
    assert.ok(appSource.includes('REMEMBERED under fork F-studio-rollback-storage (S20)'))
    assert.equal(appSource.includes('IN-MEMORY on purpose'), false)
  })

  it('S20 the jobRail slot passes onRetryJob, which re-dispatches through the confirm path', () => {
    const start = appNoComments.indexOf('jobRail=' + LB + LB)
    const end = appNoComments.indexOf('toast=' + LB, start)
    assert.ok(start >= 0 && end > start)
    assert.match(appNoComments.slice(start, end), /\bonRetryJob,/)
    const defStart = appNoComments.indexOf('const onRetryJob = useCallback((job) => ' + LB)
    const defEnd = appNoComments.indexOf(RB + ', [', defStart)
    assert.ok(defStart >= 0 && defEnd > defStart)
    const def = appNoComments.slice(defStart, defEnd)
    assert.ok(def.includes("job.status !== 'failed'"))
    assert.ok(def.includes('onRequestCatalogRun(tool, sameRun ? last.params : ' + LB + RB + ", null, 'catalog', " + LB + ' complete: sameRun ' + RB + ')'))
  })
})

describe('S25 version Mod+Z wiring', () => {
  const LB = String.fromCharCode(123), RB = String.fromCharCode(125)
  const toolCastNoComments = decomment(readFileSync(new URL('./site/ToolCast.jsx', import.meta.url), 'utf8'))
  function between(source, from, to) {
    const start = source.indexOf(from)
    const end = source.indexOf(to, start)
    assert.ok(start >= 0 && end > start, `${from} must survive comment removal`)
    return source.slice(start, end)
  }

  it('S25 App hands the key ladder the ribbon version gates and the ribbon onUndo / onRedo', () => {
    const effect = between(appNoComments, 'const shell = ' + LB, 'ladderListener(shell, ladderHandlers, markInstant)')
    for (const line of [
      'hasVersions,', 'canUndo,', 'canRedo,', 'versionBusy: !!versionBusy,',
      'previewing: !!previewing,', 'mutationsBlocked: !!drawingMutationsBlocked,',
      'onUndo: () => ' + LB + ' void onUndo() ' + RB, 'onRedo: () => ' + LB + ' void onRedo() ' + RB,
    ]) assert.ok(effect.includes(line), `the ladder effect carries ${line}`)
  })

  it('S25 ToolCast steps versions on the registry decision through onUndo and the bar redo', () => {
    assert.ok(toolCastNoComments.includes("import " + LB + " versionShortcutDecision " + RB + " from '../lib/actionRegistry.js'"))
    const listener = between(toolCastNoComments, 'const onVersionKey = (event) => ' + LB, "window.removeEventListener('keydown', onVersionKey)")
    assert.ok(listener.includes('const kind = versionShortcutDecision(event)'))
    assert.ok(listener.includes('if (!kind) return'))
    assert.ok(listener.includes('event.preventDefault()'))
    assert.ok(listener.includes('if (drawing.versionBusy || previewLocked) return'))
    assert.ok(listener.includes("if (kind === 'undo') void onUndo()"))
    assert.ok(listener.includes('else void redo()'))
    assert.ok(listener.includes("window.addEventListener('keydown', onVersionKey)"))
    assert.ok(toolCastNoComments.indexOf('const redo = useCallback') < toolCastNoComments.indexOf('const onVersionKey'),
      'the listener reads the bar redo after it is declared')
  })
})

describe('KEYS-b the phone Studio drawer is an Escape owner', () => {
  const keysCode = codeOnly(appSource).split('\r').join('')
  const keysCount = (needle) => keysCode.split(needle).length - 1

  it('KEYS-B13 App registers the open phone drawer with the owner stack exactly once', () => {
    assert.equal(keysCount("import usePhoneDrawerEscape from './lib/usePhoneDrawerEscape.js'"), 1)
    const call = "usePhoneDrawerEscape({ studioShell, phoneViewport: drawerViewport, studioDrawer }, () => setStudioDrawer('none'))"
    assert.equal(keysCount(call), 1, 'one registration, closing exactly as the shell rung does')
    assert.equal(keysCount('usePhoneDrawerEscape('), 1, 'no second call site')
    const at = keysCode.indexOf(call)
    for (const declared of [
      'const [studioDrawer, setStudioDrawer] = useState(',
      'const [drawerViewport, setDrawerViewport] = useState(',
      'const studioShell = ',
    ]) {
      const where = keysCode.indexOf(declared)
      assert.ok(where >= 0 && where < at, declared + ' is declared before the registration reads it')
    }
    // The ladder keeps its own drawer rung for a key the stack hands back.
    assert.equal(keysCount("if (drawer && drawer !== 'none') setDrawer(null)\n        else setStudioDrawer('none')"), 1)
    assert.equal(keysCount("studioDrawer: studioShell ? studioDrawer : 'none',"), 1)
  })

  it('KEYS-B14 the pin reads code, not a comment', () => {
    const commented = "// usePhoneDrawerEscape({ studioShell, phoneViewport: drawerViewport, studioDrawer }, () => setStudioDrawer('none'))"
    assert.equal(codeOnly(commented).includes('usePhoneDrawerEscape('), false)
  })
})

// Unchanged operation pins retain the e9f3628b predecessor values. Canonical
// custody pins below bind current source together with explicit branch checks.
it('R13G2A-10 drawing activation preserves tool-agnostic operations', async () => {
  const hashes = {
    onUndo: 'ae7f7d8ea55310a93f4599ce6be8a70a53c52a14a46a02cbc106ad2ef64081f4',
    onRedo: 'da27b4a464e6fc6a0d9fb8ffd0355ac87bab162d47906a73e3a8824ba051e8d2',
    // SW save-lock labels holders for display; SCB3e suspension guards remain intact.
    engineSaveTarget: '555dbbd7a4b15d31c36ba4b69a19b1fbf9c88d0039066999f383d4bf6caaf523',
    onEngineSaved: 'cb635c9b798a35f39291384c8eb0fe5b63cc8e89e4fc1d3e406bb432b005ff3a',
    onRetryViewerRefresh: '08119f70ab2f65dd12b1c5f2d45a79529b11efb549e16fc70b27c59fdeeb31ec',
    retryUnreadableHead: '89cf46eab49e0a3bc2184456848017a3267afd2ad590682fb3308de3492698f9',
  }
  for (const [name, hash] of Object.entries(hashes)) {
    const node = r13One(node => node.type === 'VariableDeclarator' && node.id.name === name)
    assert.equal(r13Hash(r13Text(node.init)), hash, name)
  }
  assertCanonicalSaveCustody()
  const job = r13One(node => node.type === 'CallExpression' && node.callee.name === 'useJobController')
  assert.equal(r13Hash(r13Text(job)), '3ceaf226d1b00ac4275f446a376165f7a9d690c2f9a6478c2727f96dcc97d89e')
  const head = r13One(node => node.type === 'JSXElement' && node.openingElement.name.name === 'EngineHeadOpener')
  for (const [name, expression] of Object.entries({
    drawingId: 'REQUESTED_DRAWING_ID',
    enabled: '!projectMode && !!studioGround && !!drafting && !!intake',
    standDown: 'projectMode',
    headKey: 'drawingState?.head ?? (mock ? 1 : null)',
    fetchDxf: 'mock ? fetchSampleDxf : fetchDrawingDxf',
    sourceKey: "mock ? 'sample' : 'live'",
  })) {
    const attribute = r13One(node => node.type === 'JSXAttribute' && node.name.name === name, head.openingElement)
    assert.equal(r13Text(attribute.value.expression), expression, name)
  }
  let undo = 0
  const projectModeRef = { current: true }
  assert.equal(r13Evaluate(r13Callback('onUndo'), { projectModeRef, undoActionRef: { current: () => ++undo } })(), 1)
  for (const projectMode of [false, true]) {
    let redo = 0
    projectModeRef.current = projectMode
    const outcome = await r13Evaluate(r13Callback('onRedo'), {
      projectModeRef, redoDrawingVersion: async () => { redo++; return null },
    })()
    assert.equal(redo, projectMode ? 0 : 1, 'only standalone invokes legacy redo')
    assert.equal(outcome, projectMode ? null : undefined)
  }
  projectModeRef.current = true
  const calls = [], view = { intake: {} }, metadata = { canonical: true }, canonical = { outputVersionId: 'canonical' }
  const env = { projectModeRef, isScopeCurrent: () => true, mock: false,
    getDrawingIntake: async (...args) => { calls.push(['read', ...args]); return view },
    seatVersion: (...args) => calls.push(['seat', ...args]),
    projectSolarRuntime: { complete: (...args) => { calls.push(['canonical', ...args]); return 'published' } } }
  const complete = r13Evaluate(r13Callback('seatCompletedVersion'), env)
  const wrapper = r13One(node => node.type === 'ObjectProperty' && node.key.name === 'onCompleteVersion', job)
  const forwarded = r13Evaluate(wrapper.value, { completedVersionRef: { current: complete } })
  for (const envelope of [{ tool: 'cad-delete', result: {} }, { result: {} }]) {
    calls.length = 0
    assert.equal(await forwarded({ drawing_id: 'legacy', version: 8 }, envelope), true)
    assert.deepEqual(calls, [['read', false, 'legacy', 'head'], ['seat', view, 'legacy', 'Version 8 created']])
  }
  calls.length = 0
  assert.equal(await forwarded(null, canonical, { projectSolarCompletion: metadata }), 'published')
  assert.deepEqual(calls, [['canonical', canonical, metadata]])
  assert.equal(calls[0][1], canonical); assert.equal(calls[0][2], metadata)
})

it('R13G2A-11 standalone arms and captures retain their predecessor bytes', () => {
  const viewer = r13One(node => node.type === 'JSXElement' && node.openingElement.name.name === 'Viewer')
  const attribute = (node, name) => r13One(n => n.type === 'JSXAttribute' && n.name.name === name, node.openingElement).value.expression
  const standalone = (node, expected) => {
    assert.equal(node.type, 'ConditionalExpression')
    assert.equal(r13Text(node.test), 'projectMode')
    assert.equal(r13Text(node.alternate), expected)
  }
  for (const [name, predecessor] of Object.entries({
    ref: 'intake ? viewerRef : solarStarterViewerRef', intake: 'intake ?? SOLAR_STARTER_EMPTY_INTAKE',
    drawingKey: 'consoleDrawingKey', solarOverlay: 'solarOverlay', stringRoutes: 'solarStringRoutes',
    highlightHandles: 'overlay?.highlight_handles', markers: 'overlay?.markers', overlayPolylines: 'overlay?.polylines',
    pendingEdit: 'pendingEdit || writeGhost',
  })) standalone(attribute(viewer, name), predecessor)
  for (const [name, expected] of Object.entries({
    drawingIntake: 'activeIntake || shown', visibleLayers: 'standaloneVisibleLayers',
    setVisibleLayers: 'setStandaloneVisibleLayers', solarOverlayStatus: 'solarOverlayStatusOf(solarOverlayReason)',
  })) standalone(r13One(n => n.type === 'VariableDeclarator' && n.id.name === name).init, expected)
  const toggle = r13Callback('toggleLayer')
  const value = r13One(n => n.type === 'ConditionalExpression', toggle)
  standalone(value, '!v[layer]')
  const mount = r13One(n => n.type === 'ConditionalExpression' && n.test.name === 'projectMode'
    && r13Text(n.alternate) === "intake || solarStarter === 'open'")
  assert.equal(r13Text(mount.consequent), "projectDrawing.mode === 'ready'")
  const title = r13One(node => node.type === 'JSXElement' && node.openingElement.attributes.some(a => a.name?.name === 'className' && a.value?.value === 'viewer-title'))
  const titleBranch = r13One(n => n.type === 'ConditionalExpression' && n.test.name === 'projectMode', title)
  const interior = fragment => appSource.slice(fragment.openingFragment.end, fragment.closingFragment.start).replace(/\r\n/g, '\n').trim()
  // BSP5 intentionally replaces sample labels with the active document's facts.
  assert.equal(r13Find(node => node.type === 'LogicalExpression' && node.operator === '||'
    && node.left.type === 'Identifier' && node.left.name === 'activeDrawingName', titleBranch.alternate).length, 1)
  assert.match(interior(titleBranch.alternate), /\{' · '\}\{drawingMetadata\}/)
  const wrap = r13One(node => node.type === 'JSXElement' && node.openingElement.attributes.some(a => a.name?.name === 'className' && a.value?.value === 'viewer-wrap'))
  const status = r13One(n => n.type === 'ConditionalExpression' && n.test.name === 'projectMode' && n.consequent.type === 'JSXFragment', wrap)
  // SCB3e: the loading line must require a pending load so restoring an empty pre-bridge workspace never claims to be loading forever.
  assert.equal(r13Hash(interior(status.alternate)), '8aea0ee4efecd819546bca1fc8a77535e59993819bc56783a489297a102c006a')
  assert.equal(r13Text(attribute(viewer, 'onIntakeOverride')), 'onViewerIntakeOverride')
  assert.equal(r13Text(attribute(viewer, 'onSceneReady')), 'onDrawingSceneReady')
  const onSelect = r13Evaluate(attribute(viewer, 'onSelectEntity'), {
    projectMode: false, workspaceCardRef: { current: { dataset: {} } },
    canvasPickRef: { current: (...args) => { assert.deepEqual(args, ['AA', { additive: true }]); return true } },
    setSelectedHandle: () => assert.fail('engine consumed the pick'),
  })
  onSelect('AA', { additive: true })
  for (const [name, hash] of Object.entries({
    'solarSettingsStandalone.main-66759316.json': 'b8c58800aa04c0d5dae638b51efb037a7bec36b229d6a13fde7430d48e684af3',
    'solarStandaloneRequests.main-0c5a044e.json': '78777b38051c0c6bcd5da6973a81c8367bbeccbfc5a7893146e42e45696bb461',
    'solarStringStandalone.main-f139ceba.json': '9a3c849d1a2dfe93e970cc4a97e641d4851ea5c6e65dfc52d7cb3ad61b0f75b8',
    'solarReadResultStandalone.main-a021056e.json': 'e3c8dafa5a78cd21c7ef21f07e3a17dab34fb8ae852b972a6992302ae5ca3ae9',
    'solarSizingConductorStandalone.main-f139ceba.json': '16aa78d0485629b7485619fc88862693ad5d80ff9b6c8742cd23fb3143e8b6de',
  })) assert.equal(r13Hash(readFileSync(new URL(`./solar/__fixtures__/${name}`, import.meta.url))), hash, name)
})

it('BSP3 Tool rail closes the actual Studio panel on phone and desktop', () => {
  for (const drawerViewport of [true, false]) {
    const calls = []
    const env = { browserPanel: 'studio', drawerViewport, studioDrawer: 'nav', navExpanded: true,
      setBrowserPanel: value => calls.push(['panel', value]), setNavExpanded: value => calls.push(['nav', value]),
      openToolRail: () => calls.push(['open']) }
    r13Evaluate(r13Callback('toggleStudioToolRail'), env)()
    assert.deepEqual(calls, [['panel', 'none'], ['nav', false]])
    calls.length = 0
    r13Evaluate(r13Callback('toggleStudioToolRail'), { ...env, browserPanel: 'none' })()
    assert.deepEqual(calls, [['open']])
  }
})

it('BSP5 imported drawing labels and counts follow source objects', () => {
  const init = name => r13One(node => node.type === 'VariableDeclarator' && node.id.name === name).init
  const openerImport = r13One(node => node.type === 'ImportDeclaration'
    && node.source.value === './cadedit/EngineHeadOpener.jsx')
  assert.ok(openerImport.specifiers.some(node => node.type === 'ImportSpecifier'
    && node.imported.name === 'holdsHeadDocument' && node.local.name === 'holdsHeadDocument'))
  // Node cannot import the JSX module; mirror its pure id-shape and origin rules.
  const holdsHeadDocument = (session, drawingId, openedDocumentId) => {
    const id = session?.documentId
    if (typeof id !== 'string' || !/-v\d+\.dxf$/.test(id)) return false
    if (typeof drawingId !== 'string' || drawingId === '') return false
    const prefix = `${drawingId}-v`
    if (!id.startsWith(prefix) || !/^\d+\.dxf$/.test(id.slice(prefix.length))) return false
    return session.documentOrigin === 'head'
      || (session.documentOrigin === null && id === openedDocumentId)
  }
  const label = env => {
    const scope = {
      projectMode: false, projectDrawingName: 'project.dwg', activeIntake: null,
      shown: { polylines: Array(2345), layers: ['Panels'] }, projectName: 'sample',
      drawingName: null, engineDocument: null, REQUESTED_DRAWING_ID: 'demo', holdsHeadDocument, drawingHeaderSource,
      drawingPropertyName: (preferred, fallback) => preferred || fallback || '', ...env,
    }
    scope.mountedDrawingFile = r13Evaluate(init('mountedDrawingFile'), scope)
    scope.activeDocumentIsHead = r13Evaluate(init('activeDocumentIsHead'), scope)
    return r13Evaluate(init('activeDrawingName'), scope)
  }
  assert.equal(label({ activeIntake: { documentId: 'rooftop.dxf' } }), 'rooftop.dxf')
  assert.equal(label({}), 'sample.dwg')
  assert.equal(label({ drawingName: 'plant-room', shown: { dwg: 'plant-room.dxf', polylines: [], layers: [] } }), 'plant-room.dxf')
  assert.equal(label({ drawingName: 'roof-site', shown: { dwg: 'roof-site.dwg', polylines: [], layers: [] } }), 'roof-site.dwg')
  assert.equal(label({ shown: null }), '')
  assert.equal(label({ projectMode: true, activeIntake: { documentId: 'rooftop.dxf' } }), 'project.dwg')
  const head = (documentId, drawingId = 'demo', drawingName = 'rooftop_demo') => ({
    activeIntake: { documentId }, engineDocument: { documentId, documentOrigin: 'head' },
    REQUESTED_DRAWING_ID: drawingId, drawingName,
  })
  const uploadId = '5ecede53-1e27-49cf-9829-841b2939e635'
  const walkIntake = { dwg: 'walk.dxf', polylines: [], layers: [] }
  assert.equal(label({ ...head(`${uploadId}-v1.dxf`, uploadId, 'walk'), shown: walkIntake }), 'walk.dxf')
  assert.equal(label(head('demo-v1.dxf')), 'rooftop_demo.dwg')
  assert.equal(label(head('demo-v7.dxf')), 'rooftop_demo.dwg')
  assert.equal(label(head('demo-v1.dxf', 'demo', null)), 'demo-v1.dxf')
  assert.equal(label({ ...head('rooftop.dxf', 'demo', 'old_drawing'),
    engineDocument: { documentId: 'rooftop.dxf', documentOrigin: 'import' } }), 'rooftop.dxf')
  assert.equal(label({ ...head('demo-v1.dxf', 'demo', 'old_drawing'),
    engineDocument: { documentId: 'demo-v1.dxf', documentOrigin: 'import' } }), 'demo-v1.dxf')
  assert.equal(label(head('other-v1.dxf', 'demo', 'old_drawing')), 'other-v1.dxf')
  assert.equal(label({ ...head('a-v1.dxf', 'a', 'old_drawing'),
    engineDocument: { documentId: 'b-v1.dxf', documentOrigin: 'head' } }), 'a-v1.dxf')
  assert.equal(label({ activeIntake: null, drawingName: 'walk', shown: walkIntake }), 'walk.dxf')
  assert.equal(label({ ...head('demo-v1.dxf'), projectMode: true }), 'project.dwg')
  const countsByLayer = Object.fromEntries(['Roof', 'Zones', 'Obstructions', 'Panels', 'Strings', 'Inverters', 'StringLabels', 'InverterLabels'].map(layer => [layer, 1]))
  const summary = { entityCount: 80, countsByType: { LWPOLYLINE: 74, TEXT: 6 }, countsByLayer }
  // The header summary is the exported pure headerDrawingMetadata (unit-tested in
  // appProjectDrawingSummary.test.jsx); pin its call shape and mirror its rules here.
  const metadataExpression = init('drawingMetadata')
  assert.equal(metadataExpression.type, 'ConditionalExpression')
  assert.equal(r13Text(metadataExpression.test), 'signedIn && !signedOut && drafting')
  assert.equal(metadataExpression.alternate.type, 'StringLiteral')
  assert.equal(metadataExpression.alternate.value, '')
  const metadataCall = metadataExpression.consequent
  assert.equal(metadataCall.type, 'CallExpression')
  assert.equal(metadataCall.callee.name, 'headerDrawingMetadata')
  assert.deepEqual(Object.fromEntries(metadataCall.arguments[0].properties.map(prop => [prop.key.name, prop.value.name])),
    { projectMode: 'projectMode', sourceSummary: 'sourceDrawingSummary', projectIntake: 'drawingIntake', shown: 'shown' })
  const headerDrawingMetadata = ({ projectMode, sourceSummary, projectIntake, shown }) => sourceSummary
    ? `${sourceSummary.entityCount} entities · ${Object.keys(sourceSummary.countsByLayer).length} layers`
    : projectMode ? (Array.isArray(projectIntake?.polylines) && Array.isArray(projectIntake?.layers)
      ? `${projectIntake.polylines.length} polylines · ${projectIntake.layers.length} layers` : '')
      : shown ? `${shown.polylines.length} polylines · ${shown.layers.length} layers` : ''
  const metadata = env => r13Evaluate(metadataExpression, { headerDrawingMetadata, signedIn: true, signedOut: false, drafting: true, projectMode: false, drawingIntake: null, shown: null, ...env })
  assert.equal(metadata({ sourceDrawingSummary: summary }), '80 entities · 8 layers')
  assert.equal(metadata({ projectMode: true, sourceDrawingSummary: undefined, shown: { polylines: Array(2), layers: ['a', 'b'] } }), '')
  const drawingIntake = { sourceSummary: summary, polylines: Array(96), layers: Object.keys(countsByLayer) }
  const facts = r13Evaluate(init('paneDrawingFacts').arguments[0], {
    studioGround: true, drafting: true, drawingIntake, activeDrawingName: 'rooftop.dxf',
    projectMode: false, activeIntake: { documentId: 'rooftop.dxf' }, engineHistory: { canUndo: true },
    visibleLayers: { Panels: false }, shownLayers: { Panels: false }, drawingExtents: () => null, mock: true,
  })()
  assert.deepEqual({ name: facts.name, entities: facts.entities, polylines: facts.polylines,
    inserts: facts.inserts, faces: facts.faces, layers: facts.layers, layersShown: facts.layersShown, canUndo: facts.canUndo },
  { name: 'rooftop.dxf', entities: 80, polylines: 74, inserts: 0, faces: 0, layers: 8, layersShown: 7, canUndo: true })
})

it('R13G2A-12 drawing activation retains one Viewer and the existing owners', () => {
  for (const name of ['Viewer', 'EngineSessionProvider'])
    assert.equal(r13Find(n => n.type === 'JSXOpeningElement' && n.name.name === name).length, 1, name)
  for (const [name, count] of Object.entries({
    useAppProjectSolarRuntime: 1, useProjectSolarScope: 1, useSurfaceContract: 1,
    createProjectSolarClient: 1, createProjectSolarScopeClient: 0, useProjectCheckoutController: 1,
    useCatalogController: 1, projectSolarDrawingView: 1, useEngineSession: 0,
    createProjectSolarRunController: 0, useProjectRunController: 0,
  })) assert.equal(r13Find(n => n.type === 'CallExpression' && n.callee.name === name).length, count, name)
  for (const [name, count] of Object.entries({ readContext: 1, readJob: 0, subscribe: 4, observe: 3 }))
    assert.equal(r13Find(n => n.type === 'CallExpression' && (n.callee.property?.name === name || n.callee.name === name)).length, count, name)
  const app = r13One(n => n.type === 'FunctionDeclaration' && n.id?.name === 'App')
  const subscriptions = r13Find(n => n.type === 'CallExpression' && n.callee.property?.name === 'subscribe', app)
  assert.deepEqual(subscriptions.map(n => r13Text(n.callee)), ['controller.subscribe', 'workspaceController.subscribe'])
  const captureNode = r13One(n => n.type === 'FunctionDeclaration' && n.id?.name === 'captureProjectMaterialSelection')
  const captureSubscription = r13One(n => n.type === 'CallExpression' && n.callee.property?.name === 'subscribe', captureNode)
  assert.equal(r13Text(captureSubscription.callee), 'controller.subscribe')
  // The other calls guard uploads, opening the current Solar drawing version, and Solar head recovery.
  // Execute that production guard to pin its one-subscription lifetime and latched scope fence.
  let state = { orgId: 'org-wiring', openProjectId: 'project-wiring', canonicalVersionId: null, mock: false }
  const listeners = []
  let unsubscribed = 0
  const controller = {
    getSnapshot: () => state,
    subscribe: listener => { listeners.push(listener); return () => { unsubscribed += 1 } },
  }
  const captureSelection = r13Evaluate(captureNode, { readActiveScope: () => 'actor-wiring' })
  const capture = captureSelection(controller, { getSnapshot: () => ({ status: 'active', generation: 1 }) })
  assert.equal(listeners.length, 1)
  assert.equal(capture.isCurrent(), true)
  state = { ...state, orgId: 'org-other' }
  listeners[0]()
  state = { ...state, orgId: 'org-wiring' }
  listeners[0]()
  assert.equal(capture.isCurrent(), false, 'returning to the same keyed pane must not revive an old upload')
  capture.dispose()
  assert.equal(unsubscribed, 1)
  assert.deepEqual(r13Find(n => n.type === 'CallExpression' && n.callee.property?.name === 'observe').map(r13Text), ['ro.observe(h)', 'ro.observe(f)', 'ro.observe(commandDock)'])
  assert.equal(r13Find(n => n.type === 'NewExpression' && n.callee.name === 'ResizeObserver').length, 1)
  assert.equal(r13Find(n => n.type === 'NewExpression' && ['WebGLRenderer', 'Worker', 'MutationObserver'].includes(n.callee.name || n.callee.property?.name)).length, 0)
  const model = r13One(n => n.type === 'VariableDeclarator' && n.id.name === 'projectDrawing')
  assert.equal(model.init.callee.name, 'useMemo')
  const [buildDrawing, dependencies] = model.init.arguments
  const projectView = r13One(n => n.type === 'CallExpression' && n.callee.name === 'projectSolarDrawingView', buildDrawing)
  const context = r13One(n => n.type === 'ObjectProperty' && n.key.name === 'contextView', projectView)
  const source = r13One(n => n.type === 'VariableDeclarator' && n.id.name === context.value.name, app)
  assert.equal(r13Text(source.init), 'projectSolarRuntime.contextView')
  assert.ok(dependencies.elements.some(dependency => dependency?.name === source.id.name))
})
