/**
 * SpineTurnAdapter — mounts the §18 spine engine (ConverseLoop) behind the
 * FROZEN sessions wire (`POST /turn`, ports/converse.ts ConverseRunner). This is
 * the spine unification the 2026-07-21 merge resolution deferred: the app's turn
 * engine (server/turn_runner.py) keeps owning sessions/turn-locks/approvals
 * client-side, while EVERY tool execution inside the turn now goes through the
 * loop's gate-before-exec + submitRun-only discipline (invariant v2,
 * test/converseRuntimeSeparation.test.ts).
 *
 * Identity mapping: the loop keeps its OWN durable store (FileSessionStore keyed
 * by tenant+drawing, its own turn ids and seq) — none of that leaks onto the
 * wire. HarnessTurnEvent is `{type, data}` only; the app assigns its own seq as
 * it relays. The loop-side row owns transcript and confirmation mirrors. SDK
 * resume identities live in a separate durable tenant+app-session mapping so
 * conversations sharing a drawing cannot inherit one another's model history.
 *
 * Confirm resume: the app's approvals row is AUTHORITATIVE (single-redeem
 * consume happens app-side before /turn is ever called; the gate's args-bound
 * pending record is redeemed at the resume's gate consult). The loop's local
 * mirror row normally exists from the propose turn; if it is missing (store
 * wiped, first mount over pre-spine approvals) it is re-seeded from the wire's
 * `confirm.proposal` — {tool, params, dwg} exactly, the propose-time consult
 * shape. The drawing is server-stored proposal truth, never a client choice.
 * NOTE the reseed changes the failure MODE, not the outcome: the gate binds an
 * approval to the loop-session identity that proposed it, so after a store wipe
 * the redemption is DENIED (foreign session — that binding is the security
 * property). With the reseed, that denial arrives as a streamed, calmly-relayed
 * tool result the model can explain; without it, the loop would crash pre-stream
 * on ConfirmationInvalid and burn the approval opaquely. Either way: fail-safe,
 * never rogue-allow; the user re-proposes and gets a fresh chip.
 *
 * Context: the app builds an optional ContextPacket in server/context_packet.py
 * for each turn. The adapter scrubs it and adds authoritative wire fields,
 * falling back to packet-lite when absent. Under its turn lock, the loop
 * uses the scoped SDK mapping to decide whether the app's bounded `messages`
 * seed a fresh model conversation or remain available for missing-session recovery.
 *
 * Known debt (recorded in the mount plan): `opts.signal` stops YIELDS immediately
 * on client disconnect, but does not abort the in-flight SDK call — the loop
 * finishes the turn into its store, bounded by ConverseSdkRunner's turn timeout
 * (LEAF_SPINE_TURN_TIMEOUT_S, default 120 s) and maxTurns. AgentSdkTurnRunner
 * wired the signal all the way down; restoring that on the spine path needs an
 * abort seam through SpineConverseRunner.run and is deliberately not smuggled
 * into the mount chip.
 */

import { ConverseLoop } from "./converseLoop.js";
import { PLAN_CONFIRMATION_TTL_S } from "../ports/index.js";
import { wireGrantToAgentGrant } from "../ports/wireGrant.js";
import { grantSecrets, isRedactableSecret, stripSecrets } from "../redact.js";
import { isByokEffort, type ByokEffort } from "./byokEffort.js";
import type {
  IntentSynthesizer,
  AgentGrant,
  AppRunClient,
  ConfirmationRecord,
  ConverseEvent,
  ConverseRunOptions,
  ConverseRunner,
  ConverseTurnInput,
  GateClient,
  GrantLease,
  HarnessTurnEvent,
  OAuthGrantProvider,
  ProjectDrawingState,
  SessionStore,
  SpineConverseRunner,
  InstantExecutorClient,
} from "../ports/index.js";
import type { StandardServicesResolver } from "../vendor/mushy-author/index.js";

/** Events the app relays from the spine, including plan-mode display events. The loop's
 *  turn_started / confirmation_resolved / session_state are the turn engine's
 *  to emit on its own hop and are dropped here, not relayed twice. */
const WIRE_EVENT_TYPES = new Set<ConverseEvent["type"]>([
  "text_delta",
  "tool_call",
  "tool_result",
  "job_linked",
  "proposed_run",
  "confirmation_required",
  "standard_service_approval_required",
  "question_required",
  "questions_required",
  "plan_proposed",
  "turn_usage",
  "turn_complete",
  "error",
]);

export interface SpineTurnAdapterPorts {
  /** Per-tenant grant resolution; GrantRequiredError propagates pre-stream (401). */
  oauth: OAuthGrantProvider;
  appRun: AppRunClient;
  gate: GateClient;
  store: SessionStore;
  /** Per-turn LLM runner factory (real: ConverseSdkRunner with the tenant grant). */
  runnerFor: (grant: AgentGrant) => SpineConverseRunner;
  /**
   * Optional per-turn intent classifier factory (real: HaikuIntentSynthesizer
   * with the same tenant grant). Absent = no signal, and the turn behaves
   * exactly as it did before intent synthesis existed.
   */
  intentFor?: (grant: AgentGrant) => IntentSynthesizer;
  /**
   * Optional per-tenant provider override (tenantProviderStore.ts). null = the tenant is
   * unchanged and runnerFor/intentFor apply. A returned runner replaces runnerFor for this
   * turn only; the intent classifier is skipped (it is Claude-only), and the returned
   * secrets join the grant's in the inbound scrub. OpenAI chat can skip Claude credentials
   * when no services lease is required. A throw ends the turn before any stream (fails closed, never falls back).
   */
  tenantRunnerFor?: import("../ports/impl/tenantRunnerFor.js").TenantRunnerFor;
  instantExecutor?: InstantExecutorClient;
  /** When configured, turns using a tenant grant must reserve a mount for services. */
  standardServicesResolver?: StandardServicesResolver;
}

export interface SpineTurnAdapterOptions {
  /** Spine model id. Default: LEAF_SPINE_MODEL env, else the loop's default. */
  model?: string;
  /** Confirmation TTL seconds for loop mirror rows (wire contract section 7: 300). */
  confirmationTtlS?: number;
}

// Mirrors LAYERS_CAP in server/context_packet.py.
const PROJECT_DRAWING_LAYERS_CAP = 20;

/**
 * The packet's frozen `drawing` digest ({id, head_version, layers, entity_total})
 * for a project-bound turn, built from the revalidated project drawing state the
 * app returned for THIS turn. The app-level session keeps its sample drawing id,
 * so a digest keyed by anything else would ground the model on the sample.
 * Bounded: at most PROJECT_DRAWING_LAYERS_CAP rows plus one {more: N} marker;
 * malformed rows are dropped, never echoed.
 */
export function projectDrawingDigest(state: ProjectDrawingState): Record<string, unknown> {
  const summary = state.summary;
  const rawLayers = Array.isArray(summary.layers) ? summary.layers : [];
  const rows: Array<Record<string, unknown>> = [];
  for (const row of rawLayers) {
    if (row === null || typeof row !== "object") continue;
    const { name, count } = row as Record<string, unknown>;
    if (typeof name !== "string" || typeof count !== "number" || !Number.isSafeInteger(count)) continue;
    rows.push({ name: name.slice(0, 64), count });
  }
  const layers: Array<Record<string, unknown>> = rows.slice(0, PROJECT_DRAWING_LAYERS_CAP);
  if (rows.length > PROJECT_DRAWING_LAYERS_CAP) layers.push({ more: rows.length - PROJECT_DRAWING_LAYERS_CAP });
  const total = summary.entity_total;
  return {
    id: state.binding.drawing_id,
    head_version: state.revision,
    layers,
    entity_total: typeof total === "number" && Number.isSafeInteger(total) && total >= 0 ? total : 0,
  };
}

// Mirrors MAX_CONTEXT_PACKET_DEPTH in harness/src/server.ts: the packet object
// itself is depth 1; each child container is its parent's depth plus 1.
const CONTEXT_PACKET_MAX_DEPTH = 32;

function capContextPacketDepth(value: unknown): unknown {
  const root: Record<string, unknown> = {};
  const pending: Array<{ value: unknown; target: object; key: string; depth: number }> = [
    { value, target: root, key: "value", depth: 1 },
  ];
  while (pending.length) {
    const { value: child, target, key, depth } = pending.pop()!;
    const container = child !== null && typeof child === "object"
      && (Array.isArray(child) || Object.getPrototypeOf(child) === Object.prototype
        || Object.getPrototypeOf(child) === null);
    const truncated = container && depth > CONTEXT_PACKET_MAX_DEPTH;
    const result = truncated ? "[context_packet truncated at depth 32]"
      : container ? (Array.isArray(child) ? new Array(child.length) : {}) : child;
    Object.defineProperty(target, key, { value: result, enumerable: true, writable: true, configurable: true });
    if (container && !truncated) {
      for (const [childKey, entry] of Object.entries(child as object)) {
        pending.push({ value: entry, target: result as object, key: childKey, depth: depth + 1 });
      }
    }
  }
  return root.value;
}

type LocalRoute = import("../ports/impl/tenantRunnerFor.js").LocalTurnRoute;
type LocalRouteFacts = Pick<LocalRoute, "label" | "offline_policy">;

const LOCAL_DEVICE_MESSAGES: Record<string, (label: string) => string> = {
  local_model_unavailable: label => `Your local model did not answer. Is LocalLink running on ${label}, and is your model server (Ollama, LM Studio or llama.cpp) on?`,
  first_token_timeout: () => "Your local model took too long to start. Large models can take a few minutes to load; try again.",
  idle_timeout: () => "Your local model stopped responding.",
  total_timeout: () => "Your local model stopped responding.",
  local_turn_busy: () => "Your computer is already answering another turn. Wait for it to finish.",
  local_device_forbidden: () => "This computer is no longer linked to your account. Pick it again in Settings > AI.",
};

/** A local_device turn's error detail: route-aware text, the code, and the opt-in fallback flag
 *  (the UI offers the one-turn credit fallback; the harness never falls back on its own). */
function localDeviceError(code: string, route: LocalRouteFacts | undefined, fallbackMessage?: string): Record<string, unknown> {
  return {
    error_code: code,
    message: LOCAL_DEVICE_MESSAGES[code]?.(route?.label ?? "your computer") ?? fallbackMessage ?? "Your local model did not answer.",
    ...(route?.offline_policy === "credit_model" ? { fallback_offered: true } : {}),
  };
}

/** The server's one per-turn local/hosted billing decision, sent with the dispatch. */
export type TurnRouteKind = "local_device" | "hosted";

/** The dispatch's route_kind (in-process option first, then the body), or undefined when unmarked.
 *  Anything else fails closed before any route, grant or stream. */
export function turnRouteKind(input: ConverseTurnInput, opts?: { routeKind?: unknown }): TurnRouteKind | undefined {
  const raw = opts?.routeKind ?? (input as ConverseTurnInput & { route_kind?: unknown }).route_kind;
  if (raw === undefined) return undefined;
  if (raw !== "local_device" && raw !== "hosted") throw new Error("converse_turn_route_kind_invalid");
  return raw;
}

const MAX_CHARGE_MICROS = 999_999_999_999n;

/** Exact decimal ROUND_CEILING to microdollars (matches studio_credits.MAX_USD & ROUND_CEILING). */
function ceilMicroUsd(value: number): number | undefined {
  if (!Number.isFinite(value) || value < 0 || value > 999_999.999999) return undefined;
  if (value === 0) return 0;
  // Parse ECMA-262 shortest decimal representation (matches Python Decimal(str(value))).
  const [mantissa, expPart] = String(value).toLowerCase().split("e");
  const exp = expPart ? Number.parseInt(expPart, 10) : 0;
  const dot = mantissa.indexOf(".");
  const digits = (dot >= 0 ? mantissa.slice(0, dot) + mantissa.slice(dot + 1) : mantissa).replace(/^0+/, "");
  if (!digits) return 0;
  const fracLen = dot >= 0 ? mantissa.length - dot - 1 : 0;
  const shift = exp - fracLen + 6;
  let micros: bigint;
  if (shift >= 0) {
    micros = BigInt(digits + "0".repeat(shift));
  } else {
    const cut = digits.length + shift;
    const head = cut > 0 ? digits.slice(0, cut) : "0";
    const tail = cut > 0 ? digits.slice(cut) : digits;
    micros = BigInt(head) + (/[1-9]/.test(tail) ? 1n : 0n);
  }
  if (micros > MAX_CHARGE_MICROS) return undefined;
  return Number(micros) / 1e6;
}

const ROUTE_MISMATCH_ERROR = {
  error_code: "route_mismatch",
  message: "Your model choice changed while this message was being sent. Send it again.",
};

export class SpineTurnAdapter implements ConverseRunner {
  constructor(
    private readonly ports: SpineTurnAdapterPorts,
    private readonly opts: SpineTurnAdapterOptions = {},
  ) {}

  /**
   * `subject` is the turn user's verified subject (in-process only, never from the wire body). With
   * it, the user's own local_device route applies before any tenant route. A local turn holds the
   * user's one local turn slot until this generator ends, by completion, abort or error.
   * `routeKind` is the server's billing decision for this turn: a turn marked local_device runs only
   * on the relay and a turn marked hosted never runs on it (`route_mismatch`, nothing spent).
   */
  async *runTurn(
    input: ConverseTurnInput,
    opts?: ConverseRunOptions & { projectExecution?: "canonical-read"; subject?: string; routeKind?: TurnRouteKind },
  ): AsyncGenerator<HarnessTurnEvent> {
    const held: { local?: LocalRoute } = {};
    try {
      yield* this.runTurnRouted(input, opts, held);
    } finally {
      held.local?.release();
    }
  }

  private async *runTurnRouted(
    input: ConverseTurnInput,
    opts: (ConverseRunOptions & { projectExecution?: "canonical-read"; subject?: string; routeKind?: TurnRouteKind }) | undefined,
    held: { local?: LocalRoute },
  ): AsyncGenerator<HarnessTurnEvent> {
    const routeKind = turnRouteKind(input, opts);
    // Optional per-turn USD budget (P4-S2), shape-checked at the HTTP boundary. A
    // malformed value here fails closed before any grant or stream; absent = no budget.
    const budgetUsd = (input as ConverseTurnInput & { budget_usd?: unknown }).budget_usd;
    if (budgetUsd !== undefined
        && (typeof budgetUsd !== "number" || !Number.isFinite(budgetUsd) || budgetUsd <= 0)) {
      throw new Error("converse_turn_budget_invalid");
    }
    const appRun = this.ports.appRun.forTurn?.({ tenantId: input.tenant_id,
      sessionId: input.session_id, turnId: input.turn_id }) ?? this.ports.appRun;
    // The user's own local_device route wins over every tenant route and never falls back silently.
    let local: Awaited<ReturnType<NonNullable<NonNullable<SpineTurnAdapterPorts["tenantRunnerFor"]>["localTurn"]>>> = null;
    if (opts?.subject && this.ports.tenantRunnerFor?.localTurn) {
      try {
        local = await this.ports.tenantRunnerFor.localTurn(input.tenant_id, opts.subject, opts.signal);
      } catch (err) {
        const code = (err as { code?: unknown })?.code;
        if (code !== "local_turn_busy" && code !== "local_device_forbidden") throw err;
        yield { type: "error", data: {
          error: localDeviceError(code, (err as { localRoute?: LocalRouteFacts }).localRoute), stop_reason: "error" } };
        return;
      }
      held.local = local?.local;
    }
    // The billing decision and the route must agree: never a free turn on a hosted model, never a
    // hosted-billed turn on the relay. runTurn's finally releases a held local slot.
    if ((routeKind === "local_device" && !local) || (routeKind === "hosted" && local)) {
      yield { type: "error", data: { error: { ...ROUTE_MISMATCH_ERROR }, stop_reason: "error" } };
      return;
    }
    // Resolve chat before any Claude lease.
    const direct = local ? null : await this.ports.tenantRunnerFor?.directChat?.(input.tenant_id, !!input.credential_grant, budgetUsd,
      JSON.stringify([input.tenant_id, input.session_id, input.turn_id]));
    const isGateway = direct?.spend.identity.provider === "gateway";
    // A local_device or gateway turn never leases Claude (Studio Lite rule: never fall back
    // to Claude or burn Claude pool quota; a gateway route without a usable key already
    // refused in directChat with provider_auth_unavailable).
    const skipClaude = !!local || (!!direct && (isGateway || !this.ports.standardServicesResolver));
    // 1. Grant FIRST, before any yield. A per-session bring-your-own credential
    //    on the wire ("mount your LLM") is used for THIS turn instead of the
    //    tenant's linked grant — mapped to the internal AgentGrant, injected into
    //    the runner's scrubbed env, never logged, never persisted. Otherwise the
    //    tenant's linked grant is resolved; a missing required grant must surface as the
    //    non-stream 401 {grant_required:true}, never a half-open 200 stream.
    let lease: GrantLease | null = null;
    let grant: AgentGrant;
    try {
      if (!skipClaude && !input.credential_grant && this.ports.oauth.acquireGrant) {
        lease = await this.ports.oauth.acquireGrant(input.tenant_id);
      }
      grant = input.credential_grant
        ? wireGrantToAgentGrant(input.credential_grant)
        : skipClaude ? { kind: "api_key", apiKey: "" }
        : lease?.grant ?? await this.ports.oauth.getGrant(input.tenant_id);
    } catch (err) {
      if ((err as Error)?.name === "TenantProviderUnavailableError") {
        yield {
          type: "error",
          data: {
            error: local ? localDeviceError("local_model_unavailable", local.local) : {
              error_code: "local_model_unavailable",
              message: "The local model (Qwen4 on the Mac mini) is offline. Switch this workspace to Claude (API) to keep going.",
            },
            stop_reason: "error",
          },
        };
        return;
      }
      throw err;
    }
    if (this.ports.standardServicesResolver && !input.credential_grant && !lease && !skipClaude) {
      throw new Error("standard_services_subscription_mount_missing");
    }
    const tenantRunner = local ?? direct ?? (this.ports.tenantRunnerFor
      ? await this.ports.tenantRunnerFor(input.tenant_id, grant)
      : null);
    // BYOK effort (the org's own key): shape-checked at the HTTP boundary, re-checked here. It is
    // honoured only on the SDK runner with an api_key grant; a tenant provider runner ignores it.
    const rawEffort = (input as ConverseTurnInput & { effort?: unknown }).effort;
    if (rawEffort !== undefined && !isByokEffort(rawEffort)) throw new Error("converse_turn_effort_invalid");
    if (!direct && rawEffort !== undefined && grant.kind !== "api_key") throw new Error("converse_turn_effort_invalid");
    const byokEffort: ByokEffort | undefined =
      isByokEffort(rawEffort) && tenantRunner === null ? rawEffort : undefined;
    const byokModel = byokEffort !== undefined ? (input.model ?? this.opts.model) : undefined;
    // A budgeted turn needs the metered SDK runner; a tenant provider runner cannot
    // enforce budget_usd, so refuse before any loop or event (fails closed, S2b-5).
    // A turn the server marked local_device spends no money, so its budget ceiling is moot.
    if (budgetUsd !== undefined && !direct && tenantRunner !== null && !(local && routeKind === "local_device")) {
      throw new Error("converse_turn_budget_unsupported_provider");
    }

    // Scrub the credential out of the INBOUND CONTENT, exactly once, here.
    //
    // A user who pastes their own key into the prompt would otherwise have it
    // copied into the transcript, the app gate's pending record, confirmation
    // args_json, and the wire. Rounds 3-5 of the PR #117 review tried to scrub
    // each of those SINKS and that approach fails structurally:
    //   - the app gate keeps its own raw copy, so scrubbing the harness copy
    //     made the two args hashes disagree and approval replay died as
    //     args_mismatch;
    //   - walking event objects to redact keys dropped fields on collision and
    //     let `__proto__` mutate the rebuilt object's prototype.
    //
    // Scrubbing the SOURCE has neither failure mode. Every downstream copy is
    // derived from this one scrubbed input, so they all agree by construction
    // and no hash can mismatch. It touches only string values, never a key,
    // never a structure — so it cannot drop a field or pollute a prototype. And
    // because the model never receives the credential, it cannot echo it back
    // into a text_delta or propose a tool parameter containing it.
    //
    // Only long, whitespace-free values are eligible (isRedactableSecret), so a
    // short or common string can never shred ordinary prose. LITERAL removal only
    // (stripSecrets, not redactSecrets): the pattern pass would rewrite any 40-char
    // token-shaped run, e.g. a Git SHA the user legitimately pasted, before the
    // model saw it. (sol-critic PR #123 round 7, blocker 2.)
    if (input.context_packet !== undefined) {
      input = {
        ...input,
        context_packet: capContextPacketDepth(input.context_packet) as Record<string, unknown>,
      };
    }
    const secrets = [...grantSecrets(grant), ...(tenantRunner?.secrets ?? [])].filter(isRedactableSecret);
    if (secrets.length) {
      const scrubPacket = (value: unknown): unknown => {
        const root: Record<string, unknown> = {};
        const pending: Array<{ value: unknown; target: object; key: string }> = [
          { value, target: root, key: "value" },
        ];
        while (pending.length) {
          const { value: child, target, key } = pending.pop()!;
          const container = child !== null && typeof child === "object"
            && (Array.isArray(child) || Object.getPrototypeOf(child) === Object.prototype
              || Object.getPrototypeOf(child) === null);
          const result = container ? (Array.isArray(child) ? new Array(child.length) : {})
            : typeof child === "string" ? stripSecrets(child, secrets) : child;
          Object.defineProperty(target, key, { value: result, enumerable: true, writable: true, configurable: true });
          if (container) {
            for (const [childKey, entry] of Object.entries(child as object)) {
              pending.push({ value: entry, target: result as object, key: childKey });
            }
          }
        }
        return root.value;
      };
      input = {
        ...input,
        ...(input.text !== undefined ? { text: stripSecrets(input.text, secrets) } : {}),
        ...(input.answers ? { answers: scrubPacket(input.answers) as ConverseTurnInput["answers"] } : {}),
        ...(typeof input.confirm?.feedback === "string" ? {
          confirm: { ...input.confirm, feedback: stripSecrets(input.confirm.feedback, secrets) },
        } : {}),
        messages: input.messages.map((m) => ({ ...m, text: stripSecrets(m.text, secrets) })),
        ...(input.context_packet !== undefined
          ? { context_packet: scrubPacket(input.context_packet) as Record<string, unknown> }
          : {}),
      };
    }

    // The grant itself goes to the runner's env and NOWHERE else — never to this
    // store, the wire, or a log. Content is handled above, at the input, which is
    // why nothing downstream of here needs a scrubbing wrapper.
    const store = this.ports.store;

    const projectState = await appRun.getProjectDrawingState?.();
    const drawingId = projectState?.binding.drawing_id ?? input.drawing_id;

    // 2. The loop's own session row (idempotent per tenant+drawing).
    const session = await store.createOrGetSession(input.tenant_id, drawingId);

    // 3. Resilience seed for the confirm mirror (see header).
    let trustedPlanMirror = false;
    if (input.confirm) {
      trustedPlanMirror = await this.seedConfirmationMirror(store, session.session_id, input);
    }

    const loop = new ConverseLoop(
      {
        runner: tenantRunner?.runner ?? this.ports.runnerFor(grant),
        appRun,
        // The loop owns separate durable session/turn ids for SDK resume and
        // confirmation binding. Preserve the authenticated app wire ids as a
        // second, explicit authority tuple for the app-side entitlement lookup.
        gate: {
          check: (action, args, ctx) =>
            this.ports.gate.check(action, args, {
              ...ctx,
              authoritySessionId: input.session_id,
              authorityTurnId: input.turn_id,
            }),
        },
        store,
        instantExecutor: this.ports.instantExecutor,
        // A gateway turn without a Claude lease can author Branch tools only.
        ...(isGateway && !lease && !input.credential_grant ? { branchOnlyAuthoring: true } : {}),
        // Money path (S5d): a local turn has no reservation, so it never builds on a hosted model.
        ...(local || routeKind === "local_device" ? { localTurn: true } : {}),
        ...(this.ports.intentFor && !tenantRunner ? { intent: this.ports.intentFor(grant) } : {}),
      },
      {
        // Per-session model ("mount your LLM"): the wire value wins, then the
        // adapter default, else the loop's env default (LEAF_SPINE_MODEL) stays
        // the fallback. Only set when non-empty so the loop keeps its env default.
        ...((input.model ?? this.opts.model)
          ? { model: input.model ?? this.opts.model }
          : {}),
        ...(this.opts.confirmationTtlS
          ? { confirmationTtlS: this.opts.confirmationTtlS }
          : {}),
      },
    );

    // 4. App grounding (or packet-lite), with authoritative wire fields.
    const priorMessages =
      !session.sdk_session_id && input.messages.length
        ? { prior_messages: input.messages }
        : {};
    const basePacket: Record<string, unknown> = { ...input.context_packet };
    if (projectState) {
      // The app-store sections (upload marker, version tail, checkout) are keyed
      // by the session's sample drawing, never the bound project drawing, so
      // they must not reach the model beside it.
      delete basePacket.drawing_source;
      basePacket.versions = [];
      basePacket.checkout = { held_by: null, expires_at: null };
      basePacket.drawing = projectDrawingDigest(projectState);
    }
    const contextPacket: Record<string, unknown> = {
      ...basePacket,
      drawing_id: !projectState && basePacket.project_drawing === "none" ? null : drawingId,
      ...(projectState ? { project_execution_context: projectState.binding } : {}),
      ...priorMessages,
    };

    // 5. Bridge the loop's push sink onto this pull generator.
    const queue: HarnessTurnEvent[] = [];
    let wake: (() => void) | null = null;
    let finished = false;
    let routingUsage = { cost_tokens: 0 };
    let routingStopReason: import("../ports/index.js").ConverseStopReason = "error";
    let routingRetryAfterS: number | undefined;
    let routingErrorCode: string | undefined;
    const push = (): void => {
      wake?.();
      wake = null;
    };
    // ONE abort listener for the whole turn (per-wait listeners would pile up
    // one per event on the signal); it only wakes the wait — the loop below
    // observes `aborted` and returns.
    opts?.signal?.addEventListener("abort", push, { once: true });
    // The tenant route's identity is authoritative: the compatible endpoint may echo any model name,
    // so the harness's own record of what it called overwrites the runner's report. The default path
    // only fills keys the runner left unset.
    const routedTurn = !!direct || grant.kind === "api_key" && !!grant.baseUrl;
    const baseStamp: Record<string, unknown> = (() => {
      if (direct) return { ...direct.spend.identity, models: [direct.spend.identity.model] };
      if (grant.kind === "api_key" && grant.baseUrl) {
        return {
          provider: "anthropic_compatible",
          provider_label: grant.label || "local",
          ...(typeof grant.model === "string" ? { models: [grant.model] } : {}),
        };
      }
      if (!tenantRunner) {
        return {
          provider: "anthropic",
          provider_label: "API",
          ...(grant.kind === "api_key" && typeof grant.model === "string" ? { models: [grant.model] } : {}),
        };
      }
      return {};
    })();
    const onEvent = (ev: ConverseEvent): void => {
      if (!WIRE_EVENT_TYPES.has(ev.type)) return;
      if (ev.type === "error" && local) {
        // A failed relay surfaces from the runner as a generic model failure; the broker code it
        // recorded is the authoritative reason for a local turn.
        const prior = ev.data.error as Record<string, unknown> | undefined;
        const code = local.local.relayError()
          ?? (typeof prior?.error_code === "string" ? prior.error_code : "local_model_unavailable");
        ev = { ...ev, data: { ...ev.data, error: { ...prior,
          ...localDeviceError(code, local.local, typeof prior?.message === "string" ? prior.message : undefined) } } } as ConverseEvent;
      }
      if (ev.type === "turn_usage") {
        if (typeof ev.data.cost_tokens === "number") {
          routingUsage = { cost_tokens: Math.max(0, Math.trunc(ev.data.cost_tokens)) };
        }
        const stamp: Record<string, unknown> = {};
        for (const [key, value] of Object.entries(baseStamp)) {
          if (routedTurn || ev.data[key] === undefined) stamp[key] = value;
        }
        if (!routedTurn && !tenantRunner && lease && (lease.grant.kind === "oauth" || lease.grant.kind === "api_key")) {
          stamp.resolved_grant_source = "tenant_linked";
          stamp.resolved_grant_kind = lease.grant.kind;
        }
        if (local) {
          stamp.payer = "local_device";
          stamp.charge_usd = 0;
          if ((typeof ev.data.model !== "string" || !ev.data.model.trim()) && Array.isArray(ev.data.models)
              && typeof ev.data.models[0] === "string" && ev.data.models[0].trim()) {
            stamp.model = ev.data.models[0].trim();
          }
        } else if (direct && ev.data.usage_incomplete !== true
            && (ev.data.cost_source === "provider" || ev.data.cost_source === "estimated")
            && ev.data.author_spend_unknown !== true
            && typeof ev.data.total_cost_usd === "number"
            && Number.isFinite(ev.data.total_cost_usd) && ev.data.total_cost_usd >= 0
            && (ev.data.total_cost_usd > 0
              || ((ev.data.author_cost_usd === undefined || ev.data.author_cost_usd === 0)
                && (ev.data.reported_cost_usd === undefined || ev.data.reported_cost_usd === 0)))) {
          const ceiled = ceilMicroUsd(ev.data.total_cost_usd);
          if (ceiled !== undefined) stamp.charge_usd = ceiled;
        }
        // What this harness passed to the SDK is recorded here, never read back from model prose.
        if (byokEffort !== undefined) {
          stamp.effort = byokEffort;
          if (byokModel !== undefined) stamp.model = byokModel;
        }
        queue.push({ type: "turn_usage", data: { ...ev.data, ...stamp } });
        push();
        return;
      }
      if (ev.type === "turn_complete" && typeof ev.data.stop_reason === "string") {
        routingStopReason = ev.data.stop_reason as import("../ports/index.js").ConverseStopReason;
      } else if (ev.type === "error") {
        const detail = ev.data.error;
        if (detail && typeof detail === "object" && !Array.isArray(detail)) {
          const retryAfter = (detail as Record<string, unknown>).retry_after_s;
          const errorCode = (detail as Record<string, unknown>).error_code;
          if (typeof errorCode === "string" && errorCode.length >= 1 && errorCode.length <= 64) {
            routingErrorCode = errorCode;
          }
          if (typeof retryAfter === "number" && Number.isFinite(retryAfter) && retryAfter > 0) {
            routingRetryAfterS = retryAfter;
          }
        }
      }
      // The upstream transport types predate the two additive display events.
      queue.push({ type: ev.type as HarnessTurnEvent["type"], data: ev.data });
      push();
    };

    // Loop-level rejections here (turn lock, bad message, invalid confirm) are
    // pre-stream throws: the route's catch renders the non-stream error shape.
    const { done } = await loop.handleMessage({
      sessionId: session.session_id,
      tenantId: input.tenant_id,
      ...(input.text !== undefined ? { text: input.text } : {}),
      ...(input.images?.length ? { images: input.images } : {}),
      ...(input.answers !== undefined ? { answers: input.answers } : {}),
      ...(input.confirm
        ? {
            confirm: {
              confirmationId: input.confirm.confirmation_id,
              approved: input.confirm.approved,
              ...(typeof input.confirm.feedback === "string" ? { feedback: input.confirm.feedback } : {}),
            },
            ...(trustedPlanMirror ? { trustedPlanMirror: true } : {}),
          }
        : {}),
      contextPacket,
      priorMessages: input.messages,
      instantAssignment: opts?.instantAssignment,
      instantDrawingContext: opts?.instantDrawingContext,
      projectExecution: opts?.projectExecution,
      authoritySessionId: input.session_id,
      authorityTurnId: input.turn_id,
      ...(!direct && !local && budgetUsd !== undefined ? { budgetUsd } : {}),
      ...(byokEffort !== undefined ? { effort: byokEffort } : {}),
      ...(this.ports.standardServicesResolver && lease
        ? {
            standardServicesContext: {
              tenant_id: input.tenant_id,
              session_id: input.session_id,
              subscription_mount_id: lease.account_id,
              authority_session_id: input.session_id,
              authority_turn_id: input.turn_id,
            },
          }
        : {}),
      onEvent,
    }).catch(async error => {
      if (input.answers && lease && this.ports.oauth.settleGrant) {
        // A rejected card used no model tokens. Release the reservation even
        // though there is no running turn to settle in the completion path.
        await this.ports.oauth.settleGrant(input.tenant_id, lease.lease_id, {
          usage: { cost_tokens: 0 }, stop_reason: "end_turn",
        }).catch(() => {});
      }
      opts?.signal?.removeEventListener("abort", push);
      throw error;
    });
    void (async () => {
      try {
        await done;
        if (lease && this.ports.oauth.settleGrant) {
          await this.ports.oauth.settleGrant(input.tenant_id, lease.lease_id, {
            usage: direct || input.credential_grant ? { cost_tokens: 0 } : routingUsage,
            stop_reason: direct || input.credential_grant ? "end_turn" : routingStopReason,
            ...(!direct && !input.credential_grant && routingErrorCode !== undefined ? { error_code: routingErrorCode } : {}),
            ...(!direct && !input.credential_grant && routingRetryAfterS !== undefined
              ? { retry_after_s: routingRetryAfterS }
              : {}),
          });
        }
      } finally {
        finished = true;
        push();
      }
    })().catch(() => {
      // Routing telemetry must never turn a completed model turn into a broken stream.
    });

    while (true) {
      while (queue.length) {
        if (opts?.signal?.aborted) return;
        yield queue.shift()!;
      }
      if (finished) return;
      if (opts?.signal?.aborted) return;
      await new Promise<void>((resolve) => {
        wake = resolve;
      });
    }
  }

  /** Re-create a missing confirmation mirror row from the wire's app-authoritative
   *  proposal so a store-loss never strands a consumed approval. Plan confirmations
   *  preserve kind="propose_build_plan"; capability confirmations keep {tool, params, dwg}. */
  private async seedConfirmationMirror(
    store: SessionStore,
    loopSessionId: string,
    input: ConverseTurnInput,
  ): Promise<boolean> {
    const confirm = input.confirm!;
    const existing = await store.getConfirmation(confirm.confirmation_id);
    if (existing) return false;
    const isPlan = (confirm as { kind?: unknown }).kind === "propose_build_plan"
      || confirm.proposal?.tool === "propose_build_plan";
    const ttlS = isPlan
      ? Math.max(this.opts.confirmationTtlS ?? 300, PLAN_CONFIRMATION_TTL_S)
      : (this.opts.confirmationTtlS ?? 300);
    const now = Date.now();
    const rec: ConfirmationRecord = {
      confirmation_id: confirm.confirmation_id,
      session_id: loopSessionId,
      turn_id: input.turn_id,
      action: isPlan ? "propose_build_plan" : "run_capability",
      args_json: isPlan
        ? "{}"
        : JSON.stringify({
            tool: confirm.proposal.tool,
            params: confirm.proposal.params,
            ...(typeof confirm.proposal.dwg === "string"
              ? { dwg: confirm.proposal.dwg }
              : {}),
          }),
      kind: isPlan ? "propose_build_plan" : "run_capability",
      status: "pending",
      created_at: new Date(now).toISOString(),
      expires_at: new Date(now + ttlS * 1000).toISOString(),
      decided_at: null,
      decided_by: null,
    };
    await store.putConfirmation(rec);
    return isPlan;
  }
}
