/**
 * REAL GateClient - POST {appBaseUrl}/internal/agent/gate, the harness -> app
 * back-edge policy consult that precedes EVERY spine tool execution (wire
 * contract sections 0 + 2). Carries X-Dispatch-Secret (+ X-Tenant-Id, same
 * trust model as the broker's X-Broker-Secret) and the JSON body
 * {tenant_id, session_id, turn_id, action, args}.
 *
 * FAIL CLOSED: any transport failure - connection refused, timeout (10s),
 * non-2xx, malformed body - returns decision "deny". An unreachable gate must
 * never become an implicit allow.
 *
 * Secret discipline: the dispatch secret is env-injected at construction, sent
 * only as a header, never logged, never echoed into results.
 */

import type {
  GateCheckContext,
  GateCheckResult,
  GateClient,
  GateDecision,
} from "../index.js";

export interface HttpGateClientOptions {
  /** App base URL, e.g. http://127.0.0.1:8130 (same base as the AppRunClient). */
  appBaseUrl: string;
  /** LEAF_APP_DISPATCH_SECRET - the back-edge shared secret. */
  dispatchSecret: string;
  /** Consult timeout in ms (default 10s per wire contract). */
  timeoutMs?: number;
  /** Injectable for tests; defaults to global fetch (Node >= 18). */
  fetchImpl?: typeof fetch;
}

const GATE_PATH = "/internal/agent/gate";

/** Host turn metadata, separate from model-supplied tool arguments. */
export interface PlanGateCheckContext extends GateCheckContext {
  plan_turn?: boolean;
}

function diagnosticProperty(value: unknown, key: string): unknown {
  try {
    return typeof value === "object" && value !== null
      ? (value as Record<string, unknown>)[key]
      : undefined;
  } catch {
    return undefined;
  }
}

function logTransportFailure(error: unknown, startedAt: number, deadlineMs: number): void {
  try {
    const name = diagnosticProperty(error, "name");
    const exceptionClass = typeof name === "string"
      && ["Error", "TypeError", "AbortError", "TimeoutError"].includes(name)
      ? name : "unknown";
    const codes = [
      "ECONNREFUSED", "ECONNRESET", "ETIMEDOUT", "ENOTFOUND", "EAI_AGAIN",
      "ENETUNREACH", "EHOSTUNREACH", "EPIPE", "UND_ERR_CONNECT_TIMEOUT",
      "UND_ERR_HEADERS_TIMEOUT", "UND_ERR_BODY_TIMEOUT", "UND_ERR_SOCKET",
      "CERT_HAS_EXPIRED", "DEPTH_ZERO_SELF_SIGNED_CERT", "SELF_SIGNED_CERT_IN_CHAIN",
      "UNABLE_TO_VERIFY_LEAF_SIGNATURE", "ERR_TLS_CERT_ALTNAME_INVALID",
    ];
    const directCode = diagnosticProperty(error, "code");
    const causeCode = diagnosticProperty(diagnosticProperty(error, "cause"), "code");
    const networkCode = [directCode, causeCode].find(
      (code): code is string => typeof code === "string" && codes.includes(code),
    ) ?? "unknown";
    console.error(JSON.stringify({
      event: "gate_transport_failure",
      exceptionClass,
      networkCode,
      elapsedMs: Math.max(0, Math.round(performance.now() - startedAt)),
      deadlineMs,
    }));
  } catch {
    // Diagnostics must never interfere with the fail-closed gate result.
  }
}

function isDecision(v: unknown): v is GateDecision {
  return v === "allow" || v === "deny" || v === "awaiting_approval";
}

export class HttpGateClient implements GateClient {
  private readonly baseUrl: string;
  private readonly secret: string;
  private readonly timeoutMs: number;
  private readonly fetchImpl: typeof fetch;

  constructor(opts: HttpGateClientOptions) {
    this.baseUrl = opts.appBaseUrl.replace(/\/+$/, "");
    this.secret = opts.dispatchSecret;
    this.timeoutMs = opts.timeoutMs ?? 10_000;
    this.fetchImpl = opts.fetchImpl ?? fetch;
  }

  async check(
    action: string,
    args: Record<string, unknown>,
    ctx: PlanGateCheckContext,
  ): Promise<GateCheckResult> {
    let res: Response;
    let transportStarted = false;
    let startedAt = 0;
    try {
      const url = `${this.baseUrl}${GATE_PATH}`;
      const init: RequestInit = {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-tenant-id": ctx.tenantId,
          "x-dispatch-secret": this.secret,
        },
        body: JSON.stringify({
          tenant_id: ctx.tenantId,
          session_id: ctx.sessionId,
          turn_id: ctx.turnId,
          ...(ctx.plan_turn === true ? { plan_turn: true } : {}),
          ...(ctx.authoritySessionId
            ? { authority_session_id: ctx.authoritySessionId }
            : {}),
          ...(ctx.authorityTurnId
            ? { authority_turn_id: ctx.authorityTurnId }
            : {}),
          action,
          args,
        }),
        signal: AbortSignal.timeout(this.timeoutMs),
      };
      startedAt = performance.now();
      transportStarted = true;
      res = await this.fetchImpl(url, init);
    } catch (error) {
      if (transportStarted) logTransportFailure(error, startedAt, this.timeoutMs);
      // Connection failure / timeout: FAIL CLOSED (wire contract lane spec).
      return { decision: "deny", reason: "gate_unreachable" };
    }
    const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
    if (!res.ok || !isDecision(body.decision)) {
      return {
        decision: "deny",
        reason: res.ok ? "gate_malformed_response" : `gate_error_http_${res.status}`,
      };
    }
    return {
      decision: body.decision,
      ...(typeof body.confirmation_id === "string" ? { confirmation_id: body.confirmation_id } : {}),
      ...(typeof body.reason === "string" ? { reason: body.reason } : {}),
      ...(typeof body.policy === "string" ? { policy: body.policy } : {}),
      // The app serializes rung as a NUMBER (agent_policy.json rung: 3); accept
      // either representation so the real verdict never silently loses it.
      ...(typeof body.rung === "string"
        ? { rung: body.rung }
        : typeof body.rung === "number" && Number.isFinite(body.rung)
          ? { rung: String(body.rung) }
          : {}),
    };
  }
}
