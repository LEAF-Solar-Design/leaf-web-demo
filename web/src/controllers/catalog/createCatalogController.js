import {
  alternativeDecision,
  entitlementAllows,
  isPhotoInspectionRequest,
  previewLane,
  runnableCatalogTools,
  slashDecision,
  solveRunDecision,
} from './catalogRouting.js'
import { track } from '../../telemetry.js'
import { isSecretRefused } from '../../lib/secretGuardTransport.js'
import { OFFLINE_SEND_REFUSAL, isBrowserOffline } from '../../lib/streamResume.js'
import {
  composerDraftAccountScope,
  composerDraftKey,
  composerDraftRoute,
  composerDraftStorage,
  createComposerDraft,
} from '../../lib/composerDraft.js'
import { notificationBus } from '../../lib/notifications.js'
import { solarView } from '../../solar/solarView.js'
import { canInitializeSolarSettings } from '../../solar/solarSettingsWire.js'
import { createSolarDrawingBinding, solarDrawingBindingKey, sameSolarDrawingBinding } from '../../solar/solarDrawingBinding.js'
import { PROJECT_SOLAR_APP_REASONS } from '../../solar/solarProjectAppModel.js'

const DEFAULT_THRESHOLDS = { CHIP_ONLY: 0.8, RACE_MIN: 0.55 }
const AVAILABILITY_KEYS = ['entitled', 'engine_ready', 'input_ready', 'implemented']

const initialState = Object.freeze({
  tools: [],
  toolsError: null,
  toolsRetryKey: 0,
  catalog: { families: [], source: null },
  catalogError: null,
  openFamilies: {},
  openTool: null,
  prompt: '',
  route: null,
  routing: false,
  routeError: null,
  agentMode: null,
  agentBanner: null,
  // The credential refusal (slice 8a fix round 2): `{id, reason, masked,
  // overridable}` or null. It carries a MASK, never the value. Every bar that
  // renders this controller reads it from here, so the notice cannot drift
  // from the decision that produced it.
  secretRefusal: null,
})

const defaultHumanize = (error) => String(error?.message || error || 'Something went wrong')
const defaultUnauthorized = (error) =>
  error?.status === 401 || / -> 401$/.test(String(error?.message || ''))

// Only wh-words mark a question without "?". Auxiliaries (is, do, can, ...) also
// open imperatives ("Do the panel count"), so they count only via a trailing "?".
const QUESTION_LEAD = /^(how|what|which|why|where|when|who)\b/i

/**
 * Pure: true when the prompt reads as a question (ends in "?" or opens with a
 * wh-question word). A question is never chip-only: it also starts the assistant,
 * so the user gets an answer in text instead of a result in a hidden panel.
 * Non-string input is not a question.
 */
export function isQuestionPrompt(text) {
  if (typeof text !== 'string') return false
  const trimmed = text.trim()
  if (!trimmed) return false
  return trimmed.endsWith('?') || QUESTION_LEAD.test(trimmed)
}

const onlyProjectRequestRequired = (reason) =>
  typeof reason === 'string' && reason.split('; ').every((code) => code === 'project_request_required')

/**
 * Framework-neutral catalog and routing controller.
 *
 * API transport, deterministic preview routing, agent routing, error copy, and
 * run-intent preparation are injected. The controller never runs a tool and
 * never imports a component.
 */
export function createCatalogController({ services, adapters: baseAdapters = {}, context = {} }) {
  if (!services?.getTools || !services?.getCapabilities || !services?.routePrompt) {
    throw new Error('Catalog controller requires getTools, getCapabilities, and routePrompt services')
  }

  let state = { ...initialState }
  let current = {
    mock: false,
    entitlements: null,
    running: false,
    agentDisabled: true,
    guestReadsPaused: false,
    ...context,
  }
  // delegates to the caller's adapters at call time; adds the current Plan choice to agent turns
  const withLivePlanChoice = () => new Proxy(baseAdapters, {
    get(target, key) {
      if (key !== 'startAgentTurn' || typeof baseAdapters.startAgentTurn !== 'function') {
        return Reflect.get(target, key)
      }
      return (text, hint, options) => baseAdapters.startAgentTurn(text, hint,
        { ...options, plan_mode: current.planMode === true })
    },
  })
  const adapters = withLivePlanChoice()
  let started = false
  let draft = null
  let draftGeneration = 0
  const restoredDrafts = new Set()
  let lastRefusedText = null
  let refusedCount = 0
  // NO OVERRIDE STATE LIVES HERE, and that absence is the round-3 fix. Round 2
  // kept an armed-override latch on this line; both hosts short-circuit
  // ABOVE dispatch (App on `running`, ToolCast on its precondition set), so a
  // "Send anyway" click whose follow-on dispatch never arrived left the latch
  // armed and the NEXT unrelated Enter skipped the guard. The override is now a
  // parameter carried into the one call the click authorised, so a click that
  // cannot dispatch authorises exactly nothing.
  let toolsRequest = 0
  let dispatchGeneration = 0
  let catalogRequest = 0
  let catalogAbort = null
  let acceptedPreview = null
  let unsubscribeProject = null
  const projectCatalogSnapshot = (catalog) => {
    const secretField = new RegExp('authorization|capability|bearer|password|passwd|secret|api[_-]?key|credential|cookie|' +
      'private[_-]?key|(?:access|refresh|id|session)[_-]?token|^token$', 'i')
    const secretValue = new RegExp('lco1\\.[0-9a-f]{64}|\\bbearer\\s+\\S+|eyJ[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+', 'i')
    // A key whose letters and digits end in "token" names a credential (X-Amz-Security-Token,
    // authToken, apiToken). max_tokens and tokenizer do not end that way and stay accepted.
    const keyNoise = new RegExp('[^a-z0-9]', 'g')
    const tokenKey = (key) => key.toLowerCase().replace(keyNoise, '').endsWith('token')
    const seen = new Set()
    const refuse = () => { throw new TypeError('Project tools are unavailable.') }
    const copy = (value, depth = 0) => {
      if (value === null || typeof value === 'boolean') return value
      if (typeof value === 'string') { if (secretValue.test(value)) refuse(); return value }
      if (typeof value === 'number') { if (!Number.isFinite(value)) refuse(); return value }
      const array = Array.isArray(value)
      if (!value || typeof value !== 'object' || depth >= 128 || seen.has(value) ||
          Object.getPrototypeOf(value) !== (array ? Array.prototype : Object.prototype)) refuse()
      seen.add(value)
      const result = array ? [] : {}
      const keys = Reflect.ownKeys(value)
      if (array) {
        const length = value.length
        if (keys.length !== length + 1) refuse()
        for (let index = 0; index < length; index += 1) {
          if (!Object.hasOwn(value, index)) refuse()
          result.push(copy(value[index], depth + 1))
        }
      } else {
        for (const key of keys) {
          if (typeof key !== 'string' || secretField.test(key) || tokenKey(key) || secretValue.test(key) ||
              !Object.getOwnPropertyDescriptor(value, key).enumerable) refuse()
          Object.defineProperty(result, key, { value: copy(value[key], depth + 1), enumerable: true })
        }
      }
      seen.delete(value)
      return Object.freeze(result)
    }
    try {
      const result = copy(catalog)
      if (!result || !Array.isArray(result.families)) refuse()
      return result
    } catch { return refuse() }
  }
  const resetProjectCatalog = () => projectScope() || Object.hasOwn(state, 'projectCatalog')
    ? { projectCatalog: null } : {}
  const projectScope = () => Object.hasOwn(current, 'solarBinding') && current.solarBinding !== undefined
  const sortedJson = (value) => {
    if (Array.isArray(value)) return value.map(sortedJson)
    if (value && typeof value === 'object') {
      return Object.fromEntries(Object.keys(value).sort().map((key) => [key, sortedJson(value[key])]))
    }
    return value
  }
  const projectFingerprint = () => {
    if (!projectScope()) return null
    try {
      if (current.catalogDiscovery) return JSON.stringify(['discovery', sortedJson(current.catalogDiscovery)])
      return JSON.stringify([solarDrawingBindingKey(current.solarBinding), current.authorityKey,
        services.projectSolarClient?.getSnapshot().leaseRevision,
        sortedJson(current.projectIntents || [])])
    } catch { return 'invalid-project-scope' }
  }
  let contextFingerprint = projectFingerprint()
  let snapshot = null
  const listeners = new Set()
  const learnedSolar = new Map()
  const catalogPublications = new Set()

  const consumeCatalogPublication = (argument) => {
    try {
      if (!argument || typeof argument !== 'object') return false
      const { sessionId, changeSetId } = argument
      if (typeof sessionId !== 'string' || sessionId.length < 1 || sessionId.length > 256) return false
      if (typeof changeSetId !== 'string' || changeSetId.length < 1 || changeSetId.length > 128 ||
          changeSetId.trim() !== changeSetId) return false
      const key = JSON.stringify([sessionId, changeSetId])
      if (catalogPublications.has(key)) return false
      catalogPublications.add(key)
      while (catalogPublications.size > 512) catalogPublications.delete(catalogPublications.values().next().value)
      return true
    } catch {
      return false
    }
  }

  const humanizeError = adapters.humanizeError || defaultHumanize
  const isUnauthorized = adapters.isUnauthorized || defaultUnauthorized
  const thresholds = { ...DEFAULT_THRESHOLDS, ...(adapters.thresholds || {}) }

  const publish = (patch) => {
    state = { ...state, ...patch }
    snapshot = null
    for (const listener of listeners) listener()
  }

  const invalidateProject = () => {
    dispatchGeneration += 1
    catalogRequest += 1
    catalogAbort?.abort()
    acceptedPreview = null
    state = { ...state, ...resetProjectCatalog() }
    snapshot = null
    adapters.dismissDecision?.()
    publish({ catalog: { families: [], source: null }, route: null, routeError: null, routing: false, ...resetProjectCatalog() })
  }
  const subscribeProject = () => {
    if (unsubscribeProject || !services.projectSolarClient) return
    const projectClient = services.projectSolarClient
    let previous = projectClient.getSnapshot()
    unsubscribeProject = projectClient.subscribe(() => {
      const next = projectClient.getSnapshot()
      const prior = previous
      // Advance before publishing: an invalidation subscriber can re-enter the client.
      previous = next
      if (projectScope() && (next.leaseRevision !== prior.leaseRevision ||
          next.binding !== prior.binding || next.authorityKey !== prior.authorityKey)) {
        const recover = started && projectClient === services.projectSolarClient &&
          next.leaseRevision !== prior.leaseRevision &&
          sameSolarDrawingBinding(next.binding, prior.binding) && next.authorityKey === prior.authorityKey &&
          sameSolarDrawingBinding(next.binding, current.solarBinding) && next.authorityKey === current.authorityKey
        const request = catalogRequest
        const fingerprint = projectFingerprint()
        invalidateProject()
        // Old receipts remain stale. Only a fresh request can authorize the new lease.
        // A subscriber may already have loaded, changed scope, or destroyed us.
        if (recover && started && catalogRequest === request + 1 &&
            projectClient === services.projectSolarClient && fingerprint === projectFingerprint()) void loadCatalog()
      }
    })
  }
  subscribeProject()

  const ensureDraft = () => {
    const storage = adapters.draftStorage === undefined ? composerDraftStorage() : adapters.draftStorage
    const accountScope = current.accountScope === undefined
      ? composerDraftAccountScope(storage) : current.accountScope
    const route = current.draftRoute === undefined ? composerDraftRoute() : current.draftRoute
    const key = composerDraftKey(accountScope, route)
    if (draft && draft.key === key) return draft
    const changed = !!draft
    draft?.dispose()
    draft = createComposerDraft({ storage, accountScope, route })
    draftGeneration += 1
    if (changed) {
      dispatchGeneration += 1
      publish({ prompt: '', route: null, routeError: null, secretRefusal: null, routing: false })
      adapters.onDraftScopeChanged?.()
    }
    return draft
  }

  const restoreDraft = () => {
    const active = ensureDraft()
    if (!active.key || restoredDrafts.has(active.key)) return
    restoredDrafts.add(active.key)
    if (state.prompt) return
    const text = active.restore()
    if (!text) return
    publish({ prompt: text })
    adapters.onDraftRestored?.(text)
    notificationBus.push({ text: 'Draft restored' })
  }

  const getSnapshot = () => {
    if ((projectScope() && acceptedPreview && acceptedPreview !== projectFingerprint()) ||
        (state.projectCatalog && !state.projectCatalog.isCurrent())) invalidateProject()
    if (!snapshot) {
      const capabilities = (state.catalog.families || []).flatMap((family) => family.capabilities || [])
      const runnableCapabilities = runnableCatalogTools(capabilities, current.entitlements)
        .filter((tool) => !solarRefusal(tool.name))
      snapshot = {
        ...state,
        canRunWrite: entitlementAllows(current.entitlements, 'run_write'),
        runnableTools: runnableCatalogTools(state.tools, current.entitlements)
          .filter((tool) => !solarRefusal(tool.name)),
        hintLane: adapters.previewRoute
          ? previewLane(state.prompt, state.tools, adapters.previewRoute)
          : null,
        capabilityCount: (state.catalog.families || [])
          .reduce((count, family) => count + (family.capabilities || []).length, 0),
        runnableCapabilityCount: runnableCapabilities.length,
        unavailableCapabilityCount: capabilities.length - runnableCapabilities.length,
      }
    }
    return snapshot
  }

  const solarRefusal = (name, params) => {
    const entry = (state.catalog.families || [])
      .flatMap((family) => family.capabilities || []).find((tool) => tool.name === name)
    if (projectScope()) {
      const availability = entry?.availability
      // A generic drawing read joins the server's project read executor, pinned to the exact
      // canonical version. The server derives project_read from that executor's own admission
      // rule; it needs a current project catalog receipt but no Solar intent.
      const projectDrawing = availability?.project_read === true || availability?.project_write === true
      if (entry && projectDrawing && solarView(entry).state === 'absent') {
        if (!state.projectCatalog?.isCurrent()) return 'project_request_required'
        if (!AVAILABILITY_KEYS.every((key) => availability[key] === true)) {
          return availability.refusal_reasons?.[0] || 'capability_not_ready'
        }
        return null
      }
      // A non-Solar tool the server typed unavailable (no project executor, e.g. drawing.write)
      // keeps that typed reason instead of a generic request refusal.
      if (entry && availability?.project_read === false && !projectDrawing && solarView(entry).state === 'absent' &&
          typeof availability.refusal_reasons?.[0] === 'string') {
        return availability.refusal_reasons[0]
      }
      if (!entry || !acceptedPreview || acceptedPreview !== projectFingerprint() ||
          !state.projectCatalog?.isCurrent()) return 'project_request_required'
      if (availability?.admission_checked !== true || !availability.admission ||
          !Number.isInteger(availability.admission.status_code) || availability.admission.status_code < 200 ||
          availability.admission.status_code >= 300 || availability.admission.error) {
        return availability?.admission?.error?.reason_code || 'project_request_required'
      }
      const intent = (current.projectIntents || []).find((item) => item.tool === name)
      if (!intent) return 'project_request_required'
      try {
        const candidate = services.projectSolarClient.prepareRun({ ...intent, params: params === undefined ? intent.params : params })
        if (JSON.stringify(sortedJson(candidate)) !== JSON.stringify(sortedJson(intent))) return 'project_request_required'
      } catch { return 'project_request_required' }
      if (!AVAILABILITY_KEYS.every((key) => availability[key] === true)) return 'capability_not_ready'
    }
    let required
    if (entry) {
      const result = solarView(entry)
      if (result.state === 'absent') return null
      if (result.state === 'invalid') return 'capability_availability_unavailable'
      required = result.view.entitlement
    } else {
      if (!learnedSolar.has(name)) return null
      required = learnedSolar.get(name)
    }
    const availability = entry?.availability
    if (!availability) return 'capability_availability_unavailable'
    if (!entitlementAllows(current.entitlements, required)) return 'entitlement_required'
    if (AVAILABILITY_KEYS.every((key) => availability[key] === true)) return null
    if (!projectScope() && current.solarSettingsFormEnabled === true && canInitializeSolarSettings(name, availability, params)) return null
    const reasons = availability.refusal_reasons
    return Array.isArray(reasons) && reasons.length
      ? reasons.join('; ') : 'capability_not_ready'
  }

  // P2 wave C-2 (shape from review #428 round 1): route.outcome fires ONLY
  // for prompt-lane routes (the NL box and slash fast-path; catalog/tour/
  // authored arms carry a source and are excluded), only at the transitions
  // that actually clear or replace the shown route, and only when the
  // replacement really happened (an adapter that refuses to arm returns
  // undefined and the route stays shown).
  const isPromptRoute = (route) => !route?.source
  const noteRouteResolved = (outcome, route) => {
    if (!route || !isPromptRoute(route)) return
    track('route.outcome', { outcome, ...(route.tool ? { tool: route.tool } : {}) })
  }

  const isUnmatchedDecision = (decision) => decision?.lane === 'run' && !decision.slash &&
    (decision.tool == null || (typeof decision.tool === 'string' && !decision.tool.trim()) ||
      ((projectScope() || current.projectConversationScope) &&
        Array.isArray(current.surfaceFamilyIds) && current.surfaceFamilyIds.length === 0))

  const commitDecision = (decision, { routeOutcome = 'invalidated', requestText = null } = {}) => {
    const unmatched = isUnmatchedDecision(decision)
    const reason = decision?.lane === 'run' && !unmatched && solarRefusal(decision.tool, projectScope() ? decision.params ?? {} : decision.params)
    if (reason) {
      adapters.dismissDecision?.()
      publish({ route: null, routeError: reason })
      return undefined
    }
    const refused = requestText !== null && decision?.lane === 'run' && decision.stubKind !== 'outage' &&
      (typeof decision.tool !== 'string' || !decision.tool.trim())
    const count = refused ? (requestText === lastRefusedText ? refusedCount + 1 : 1) : 0
    const nextDecision = count >= 2 ? { ...decision, repeat: count } : decision
    const committed = !unmatched && adapters.commitDecision ? adapters.commitDecision(nextDecision) : nextDecision
    if (committed !== undefined) {
      lastRefusedText = refused ? requestText : null
      refusedCount = count
      if (state.route && state.route !== committed) noteRouteResolved(routeOutcome, state.route)
      publish({ route: committed })
    }
    return committed
  }

  const openAuthorFlow = (text) => adapters.openAuthor?.(text)

  const loadTools = async () => {
    if (current.guestReadsPaused) return undefined
    const request = ++toolsRequest
    publish({ toolsError: null })
    try {
      const tools = await services.getTools(current.mock)
      if (request === toolsRequest) publish({ tools })
      return tools
    } catch (error) {
      if (request === toolsRequest) publish({ toolsError: humanizeError(error) })
      return undefined
    }
  }

  const loadCatalog = async () => {
    if (current.guestReadsPaused) return undefined
    const request = ++catalogRequest
    const project = projectScope()
    const discovery = project && current.catalogDiscovery
    const fingerprint = projectFingerprint()
    const mock = current.mock
    const projectClient = services.projectSolarClient
    const projectIntents = current.projectIntents || []
    const requestIsCurrent = () => request === catalogRequest && project === projectScope() &&
      mock === current.mock && fingerprint === projectFingerprint() &&
      projectClient === services.projectSolarClient
    let capturedBinding = null
    let capturedAuthorityKey = null
    let isCurrent = null
    contextFingerprint = fingerprint
    if (project) {
      catalogAbort?.abort()
      catalogAbort = new AbortController()
      acceptedPreview = null
      state = { ...state, ...resetProjectCatalog() }
      snapshot = null
      adapters.dismissDecision?.()
      publish({ catalog: { families: [], source: null }, route: null, routeError: null, ...resetProjectCatalog() })
      // A subscriber may have started a newer load inside that publication; this
      // one must not clear the newer load's error. Standalone keeps the base order.
      if (request !== catalogRequest) return undefined
    }
    publish({ catalogError: null })
    try {
      if (project && !discovery) {
        if (!requestIsCurrent()) return undefined
        const clientScope = projectClient?.getSnapshot?.()
        if (!sameSolarDrawingBinding(current.solarBinding, clientScope?.binding) ||
            typeof current.authorityKey !== 'string' || current.authorityKey !== clientScope?.authorityKey ||
            typeof projectClient?.captureCatalogScope !== 'function') {
          throw new Error('Project tools are unavailable.')
        }
        capturedBinding = createSolarDrawingBinding(clientScope.binding)
        capturedAuthorityKey = clientScope.authorityKey
        const capturedScopeIsCurrent = projectClient.captureCatalogScope()
        if (typeof capturedScopeIsCurrent !== 'function') throw new Error('Project tools are unavailable.')
        let valid = true
        isCurrent = () => {
          const live = projectClient.getSnapshot()
          valid = valid && requestIsCurrent() && capturedScopeIsCurrent() &&
            sameSolarDrawingBinding(current.solarBinding, capturedBinding) &&
            current.authorityKey === capturedAuthorityKey &&
            sameSolarDrawingBinding(live.binding, capturedBinding) &&
            live.authorityKey === capturedAuthorityKey
          return valid
        }
        if (!isCurrent()) return undefined
      }
      if (discovery) isCurrent = requestIsCurrent
      const catalog = discovery ? await services.getCapabilities(mock, {
        catalogDiscovery: discovery,
      }, { signal: catalogAbort.signal }) : project ? await services.getCapabilities(mock, {
        solarBinding: capturedBinding,
        authorityKey: capturedAuthorityKey,
        projectIntents,
      }, { projectClient, signal: catalogAbort.signal }) : await services.getCapabilities(current.mock, {
        drawing_id: current.drawingId ?? current.drawing_id,
        project_id: current.projectId ?? current.project_id,
        drawing_version: current.drawingVersion ?? current.drawing_version ?? 'head',
      })
      if (request !== catalogRequest) return project ? undefined : catalog
      if (project && !isCurrent()) return undefined
      const projectCatalogData = project ? projectCatalogSnapshot(catalog) : null
      if (project && !isCurrent()) return undefined
      const openFamilies = { ...state.openFamilies }
      const learned = new Map()
      for (const family of (project ? projectCatalogData : catalog).families || []) {
        if (!(family.family_id in openFamilies)) openFamilies[family.family_id] = false
        for (const row of family.capabilities || []) {
          const result = solarView(row)
          if (result.state === 'valid') {
            if (project) learned.set(row.name, result.view.entitlement)
            else learnedSolar.set(row.name, result.view.entitlement)
          }
        }
      }
      if (project) {
        if (!isCurrent()) return undefined
        for (const [name, entitlement] of learned) learnedSolar.set(name, entitlement)
        if (discovery) {
          // Discovery is display-only: never issue a project admission receipt.
          publish({ catalog: projectCatalogData, openFamilies, projectCatalog: null })
          return projectCatalogData
        }
        acceptedPreview = fingerprint
        publish({
          catalog: projectCatalogData,
          openFamilies,
          projectCatalog: Object.freeze({
            binding: capturedBinding,
            authorityKey: capturedAuthorityKey,
            client: projectClient,
            families: projectCatalogData.families,
            isCurrent,
          }),
        })
        if (!isCurrent()) return undefined
        return projectCatalogData
      } else {
        publish({ catalog, openFamilies })
      }
      return catalog
    } catch (error) {
      // The error is formatted before the staleness check, so formatting cannot change what that check saw.
      const message = humanizeError(error)
      if (request !== catalogRequest || (project && fingerprint !== projectFingerprint())) return undefined
      if (project && !(isCurrent ? isCurrent() : requestIsCurrent())) return undefined
      if (project) acceptedPreview = null
      publish({
        catalog: { families: [], source: null },
        catalogError: project ? PROJECT_SOLAR_APP_REASONS.project_tools_unavailable : message,
        ...resetProjectCatalog(),
      })
      if (project && !(isCurrent ? isCurrent() : requestIsCurrent())) return undefined
      const unauthorized = !current.mock && isUnauthorized(error)
      if (project && !(isCurrent ? isCurrent() : requestIsCurrent())) return undefined
      if (unauthorized) adapters.onAuthRequired?.()
      return undefined
    }
  }

  // outcome vocabulary: accepted (the run that started IS the routed tool),
  // alternative_picked, dismissed (explicit Esc/X), invalidated (typed over,
  // replaced, or the armed confirmation died). An explicit `outcome` from the
  // caller wins over the ranTool inference.
  const dismissRoute = ({ ranTool = null, outcome = null } = {}) => {
    lastRefusedText = null
    refusedCount = 0
    if (state.route) {
      noteRouteResolved(
        outcome
          || (ranTool == null ? 'dismissed' : ranTool === state.route.tool ? 'accepted' : 'invalidated'),
        state.route,
      )
    }
    adapters.dismissDecision?.()
    publish({ route: null })
  }

  const setPrompt = (value) => {
    ensureDraft().update(value)
    if (value.trim() !== lastRefusedText) {
      lastRefusedText = null
      refusedCount = 0
    }
    // Typing over a shown route resolves it: the user moved on. An edit also
    // retires the credential refusal, which was about the text that WAS there;
    // a notice outliving its text reads as a stuck error.
    if (state.route) noteRouteResolved('invalidated', state.route)
    adapters.dismissDecision?.()
    publish({
      prompt: value,
      route: state.route ? null : state.route,
      routeError: state.routeError ? null : state.routeError,
      secretRefusal: state.secretRefusal ? null : state.secretRefusal,
    })
  }

  const dispatch = async (override, { allowSecretOnce = false, images = [] } = {}) => {
    // --- credential refusal: THE RENDER CHANNEL, not the guard (round 3) ---
    // The GUARD now sits on the wire (lib/secretGuardTransport.js, called by
    // api.nlPrompt and converse.postMessage). This function no longer decides
    // anything about credentials; it CATCHES the transport's typed refusal and
    // publishes it as `secretRefusal` so the bars that read this controller
    // have something to render. That split is deliberate: a funnel can be
    // short-circuited by its host (both were), a transport cannot be.
    //
    // EVERY bar path still arrives here: the app bar's Enter/Run/slash pick
    // (PromptBox -> App.onDispatch), the /try bar's Enter and Run button
    // (ToolCast.dispatchRequest), App's failed-strip Retry chip and its R-key
    // twin (both call onDispatch with a non-string, so the text comes from
    // `state.prompt` — whatever sits in the bar at click time, which is how a
    // credential pasted DURING an in-flight route used to reach the wire), and
    // the tour's canned prompts. Guarding the composers one at a time is what
    // failed twice: the census was short by one both times. This is the choke
    // point, so a new bar cannot be added around it.
    //
    const activeDraft = ensureDraft()
    const originalText = typeof override === 'string' ? override : state.prompt
    const text = originalText.trim()
    if (!text || state.routing || current.running) return undefined
    const generation = ++dispatchGeneration
    const scope = projectFingerprint()
    const requestIsCurrent = () => generation === dispatchGeneration && scope === projectFingerprint()
    if (text !== lastRefusedText) {
      lastRefusedText = null
      refusedCount = 0
    }
    if (state.secretRefusal) publish({ secretRefusal: null })
    // W4f slice B: a typed CAD command word (LINE, C, MOVE ...) on a drafting
    // surface is the cockpit's business, not the router's. The adapter
    // returns true only when the whole text is exactly one known word and
    // the surface can take it; then the bar clears and nothing routes.
    if (adapters.drawingCommand?.(text)) {
      activeDraft.clear()
      track('prompt.submitted', { input_kind: 'command', text_len: text.length })
      if (state.route) noteRouteResolved('invalidated', state.route)
      adapters.dismissDecision?.()
      publish({ prompt: '', route: null, routeError: null })
      return undefined
    }
    // NET-03: while offline, refuse clearly and keep both the composer input
    // and saved draft; never queue or auto-replay sends.
    if (!current.mock && isBrowserOffline()) {
      activeDraft.flush()
      publish({ route: null, routeError: OFFLINE_SEND_REFUSAL, agentBanner: null })
      return undefined
    }
    activeDraft.clear()
    // P2 funnel top: THE active dispatch path (the legacy App.jsx inline
    // handler is disabled). text_len only, never text. slash vs typed only:
    // a string override is NOT a reliable canned signal (ToolCast passes
    // typed text as a string); tour attribution rides the tracker's
    // tour_step context (telemetry.setTourStep), stamped on every organic
    // event while the tour is active.
    track('prompt.submitted', {
      input_kind: text.startsWith('/') ? 'slash' : 'typed',
      text_len: text.length,
    })
    // A route still shown at re-dispatch (override strings skip setPrompt)
    // resolves as invalidated before the state below silently nulls it.
    if (state.route) noteRouteResolved('invalidated', state.route)
    adapters.dismissDecision?.()

    const slash = slashDecision(text, state.tools)
    if (slash.handled) {
      publish({ route: null, routeError: null })
      return slash.decision ? commitDecision(slash.decision, { requestText: text }) : undefined
    }

    publish({ routing: true, route: null, routeError: null })
    try {
      // A solve bound to a solver is a confirmable run of that tool (routedLane 'solve').
      const routed = await services.routePrompt(current.mock, text, state.tools, { allowSecretOnce })
      if (!requestIsCurrent()) return undefined
      const decision = solveRunDecision(routed)
      const unmatched = isUnmatchedDecision(decision)
      const confidence = Number(decision.confidence) || 0
      const planMode = current.planMode === true && !current.agentDisabled
      const reason = decision.lane === 'run' && !unmatched && solarRefusal(decision.tool, decision.params)
      if (reason && !planMode) {
        // project_request_required alone in project scope goes to the assistant (it can
        // still answer); any other project-scope refusal commits the refusal as before.
        if (current.agentDisabled || (projectScope() && !onlyProjectRequestRequired(reason)) ||
            typeof adapters.startAgentTurn !== 'function' ||
            reason.split('; ').some((code) => code === 'entitlement_required' || code === 'entitlement_policy_unavailable')) {
          return commitDecision(decision, { requestText: text })
        }
        publish({ agentBanner: null })
        if (!requestIsCurrent()) return undefined
        try {
          await adapters.startAgentTurn(text, {
            lane: decision.lane, tool: decision.tool || null, confidence,
            rationale: `${decision.tool} is not ready here: ${reason}`,
          }, { allowSecretOnce })
        } catch (error) {
          if (!requestIsCurrent()) return undefined
          if (isSecretRefused(error)) throw error
          const result = commitDecision(decision, { requestText: text })
          if (!requestIsCurrent()) return undefined
          publish({ agentBanner: adapters.agentBannerFor?.(error) || null })
          return result
        }
        if (!requestIsCurrent()) return undefined
        publish({ agentMode: 'primary', prompt: '' })
        return decision
      }
      // An unmatched photo-inspection request uses existing agent tools. A
      // build-lane classifier result must not turn it into new repository source.
      const photoInspection = !current.agentDisabled && isPhotoInspectionRequest(originalText)
      if (!planMode && decision.lane === 'build' && adapters.openProjectSource && !photoInspection) {
        const handled = await adapters.openProjectSource(originalText, { allowSecretOnce,
          ...(Array.isArray(images) && images.length ? { images } : {}) })
        if (!requestIsCurrent()) return undefined
        if (handled) return decision
      }
      const chipOnly = current.agentDisabled ||
        (!planMode && decision.lane === 'run' && !unmatched && !!decision.tool && confidence >= thresholds.CHIP_ONLY &&
          !(isQuestionPrompt(originalText) && typeof adapters.startAgentTurn === 'function'))

      if (chipOnly) {
        commitDecision(decision, { requestText: text })
        if (requestIsCurrent() && decision.lane === 'build') openAuthorFlow(text)
      } else {
        const hint = {
          lane: decision.lane,
          tool: decision.tool || null,
          confidence,
          rationale: reason ? `${decision.tool} is not ready here: ${reason}` : decision.rationale || null,
        }
        publish({ agentBanner: null })
        if (!requestIsCurrent()) return undefined
        if (!planMode && decision.lane === 'run' && !unmatched && !!decision.tool &&
            (confidence >= thresholds.RACE_MIN || decision.routedLane === 'solve')) {
          commitDecision(decision, { requestText: text })
          try {
            if (!requestIsCurrent()) return undefined
            await adapters.startAgentTurn(text, hint, { allowSecretOnce })
            if (!requestIsCurrent()) return undefined
            publish({ agentMode: 'race', prompt: '' })
          } catch (error) {
            if (!requestIsCurrent()) return undefined
            // A credential refusal is not an agent outage. It must reach the
            // outer catch, which renders it as the refusal notice; an agent
            // banner here would say "the assistant is unavailable" about a
            // client-side decision that never left the browser.
            if (isSecretRefused(error)) throw error
            publish({ agentBanner: adapters.agentBannerFor?.(error) || null })
          }
        } else {
          try {
            if (!requestIsCurrent()) return undefined
            await adapters.startAgentTurn(text, hint, { allowSecretOnce })
            if (!requestIsCurrent()) return undefined
            publish({ agentMode: 'primary', prompt: '' })
          } catch (error) {
            if (!requestIsCurrent()) return undefined
            if (isSecretRefused(error)) throw error
            if (!planMode && !photoInspection) {
              commitDecision(decision, { requestText: text })
              if (!requestIsCurrent()) return undefined
              if (decision.lane === 'build') openAuthorFlow(text)
            }
            if (!requestIsCurrent()) return undefined
            publish({ agentBanner: adapters.agentBannerFor?.(error) || null })
          }
        }
      }
      return decision
    } catch (error) {
      if (!requestIsCurrent()) return undefined
      // The transport refused before anything left the browser. It is not a
      // routing failure, so it renders as the refusal notice and NOT as a red
      // route error; `route` is nulled so a stale decision strip cannot sit
      // under a notice saying nothing was sent.
      if (isSecretRefused(error)) {
        publish({ secretRefusal: error.refusal, route: null, routeError: null })
        return undefined
      }
      publish({ routeError: humanizeError(error) })
      return undefined
    } finally {
      if (requestIsCurrent()) publish({ routing: false })
    }
  }

  const actions = Object.freeze({
    refreshCatalog() {
      // Each load is contained on its own: a loader that throws or rejects
      // (an error formatter or a subscriber that throws) can neither reject
      // this promise nor let it settle while the other load is pending.
      const settled = (load) => {
        try {
          return Promise.resolve(load()).then(() => undefined, () => undefined)
        } catch {
          return Promise.resolve()
        }
      }
      return Promise.all([settled(loadTools), settled(loadCatalog)]).then(() => undefined)
    },
    loadTools,
    retryTools() {
      publish({ toolsRetryKey: state.toolsRetryKey + 1 })
      return loadTools()
    },
    loadCatalog,
    upsertTool(tool) {
      if (!tool?.name) return
      publish({ tools: [...state.tools.filter((candidate) => candidate.name !== tool.name), tool] })
    },
    toggleFamily(familyId) {
      publish({ openFamilies: { ...state.openFamilies, [familyId]: !state.openFamilies[familyId] } })
    },
    setFamilyOpen(familyId, open) {
      publish({ openFamilies: { ...state.openFamilies, [familyId]: !!open } })
    },
    openTool(tool) { publish({ openTool: tool || null }) },
    closeTool() { publish({ openTool: null }) },
    resetTransient() {
      dispatchGeneration += 1
      lastRefusedText = null
      refusedCount = 0
      adapters.dismissDecision?.()
      publish({
        openTool: null,
        prompt: '',
        route: null,
        routing: false,
        routeError: null,
        agentMode: null,
        agentBanner: null,
        secretRefusal: null,
      })
    },
    openAgentMode() { publish({ agentMode: 'primary' }) },
    clearAgentMode() { publish({ agentMode: null }) },
    clearAgentBanner() { publish({ agentBanner: null }) },
    setPrompt,
    dismissRoute,
    commitDecision,
    dispatch,
    completeSlash(name) { setPrompt(name ? `/${name}` : '/') },
    dispatchSlash(name) { return dispatch(name ? `/${name}` : '/') },
    pickAlternative(name) {
      lastRefusedText = null
      refusedCount = 0
      return commitDecision(alternativeDecision(state.route, name), { routeOutcome: 'alternative_picked' })
    },
    clearRouteError() { publish({ routeError: null }) },
    // There is deliberately NO allowSecretOnce() action. An override is a
    // parameter on the call the user authorised — `dispatch(text, {
    // allowSecretOnce: true })` — so there is no armed state for a
    // short-circuited host to strand. Round 2 had one here and it latched.
    clearSecretRefusal() {
      if (state.secretRefusal) publish({ secretRefusal: null })
    },
  })

  return Object.freeze({
    consumeCatalogPublication,
    start() {
      if (started) return
      subscribeProject()
      started = true
      ensureDraft()
      const generation = draftGeneration
      // The console resets transient catalog state during its boot effect.
      // Restore after that effect, once per scope even under StrictMode.
      queueMicrotask(() => {
        if (started && generation === draftGeneration) restoreDraft()
      })
      void loadTools()
      void loadCatalog()
    },
    destroy() {
      dispatchGeneration += 1
      started = false
      draft?.dispose()
      draft = null
      draftGeneration += 1
      toolsRequest += 1
      catalogRequest += 1
      catalogAbort?.abort()
      acceptedPreview = null
      // Standalone keeps the base's destroy: its state object is never replaced.
      if (projectScope() || Object.hasOwn(state, 'projectCatalog')) {
        state = { ...state, ...resetProjectCatalog() }
        snapshot = null
      }
      unsubscribeProject?.()
      unsubscribeProject = null
      listeners.clear()
    },
    setContext(next) {
      const previousProject = projectScope()
      const previousFingerprint = contextFingerprint
      const modeChanged = Object.prototype.hasOwnProperty.call(next, 'mock') && next.mock !== current.mock
      const pausedChanged = Object.prototype.hasOwnProperty.call(next, 'guestReadsPaused') &&
        !!next.guestReadsPaused !== !!current.guestReadsPaused
      const drawingChanged = ['drawingId', 'drawing_id', 'projectId', 'project_id', 'projectConversationScope',
        'drawingVersion', 'drawing_version'].some((key) =>
        Object.prototype.hasOwnProperty.call(next, key) && next[key] !== current[key])
      const derivedChanged = Object.prototype.hasOwnProperty.call(next, 'entitlements') &&
        next.entitlements !== current.entitlements
      current = { ...current, ...next }
      if (started && pausedChanged && current.guestReadsPaused) {
        toolsRequest += 1
        catalogRequest += 1
      }
      const projectChanged = (previousProject || projectScope()) &&
        (previousProject !== projectScope() || modeChanged || previousFingerprint !== projectFingerprint())
      contextFingerprint = projectFingerprint()
      if (modeChanged || drawingChanged || pausedChanged) {
        dispatchGeneration += 1
        publish({ routing: false, route: null, routeError: null, agentMode: null, agentBanner: null })
      }
      if (started) restoreDraft()
      if (drawingChanged) {
        catalogRequest += 1
        adapters.dismissDecision?.()
        publish({ catalog: { families: [], source: null }, route: null, routeError: null, ...resetProjectCatalog() })
      }
      if (projectChanged) invalidateProject()
      if (derivedChanged) {
        snapshot = null
        for (const listener of listeners) listener()
      }
      if (started && (modeChanged || (pausedChanged && !current.guestReadsPaused))) {
        void loadTools()
        void loadCatalog()
      } else if (started && (drawingChanged || derivedChanged || projectChanged)) {
        void loadCatalog()
      }
    },
    getState: getSnapshot,
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    actions,
  })
}

export default createCatalogController
