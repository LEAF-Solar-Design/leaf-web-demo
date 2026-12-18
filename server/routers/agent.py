"""
Agent surface — UNION of two lanes (merge resolution, 2026-07-21):

  §18 spine policy plane (PR #5):
    POST /internal/agent/gate                   -> run the gate chain (harness back-edge)
    GET  /api/agent/audit?limit=                -> tenant's own audit records (projected)
    GET  /api/agent/killswitch                  -> {active} read-only (NO off-toggle)

  §2.1 sessions wire (PR #12):
    POST /api/agent/approvals/{confirmation_id} -> record-only approval decision
                                                   against session_store (S4)

Both lanes shipped an approvals route at the same path. The SESSIONS-WIRE one
wins: the live console (leaf_website) drives turns through the §2.1 turn
engine, whose relayed proposal events create rows in server/session_store.py —
so tenant decisions land in THAT store first. SPINE UNIFICATION (census #12
chip 1): with the §18 engine mounted behind POST /turn, the gate mints every
confirmation_id and holds its own args-bound pending record, so a recorded
tenant decision is now ALSO bridged into the gate store
(agent_gate.grant_approval / deny_approval below) — that record is what the
resume turn's gate consult redeems before dispatching. A confirmation_id with
no gate record (pre-spine turns) bridges as a silent not_found: record-only
behavior for those is unchanged.

BACK-EDGE TRUST (wire contract §0): `/internal/agent/gate` is the endpoint the
harness's canUseTool calls before EVERY conversational tool call. It is gated
by the `X-Dispatch-Secret` header against the `LEAF_APP_DISPATCH_SECRET` env,
compared CONSTANT-TIME (`hmac.compare_digest`) — same trust model as the
broker's X-Broker-Secret. Secret unset in env => the back-edge is disabled =>
401 always (fail closed; there is no unguarded mode for this surface). The
gate body carries the harness-resolved `tenant_id` verbatim.

APPROVALS (record-only, sessions wire spec §2.1.5): the endpoint ONLY records
an approve/reject decision against the durable `approvals` row created by the
turn engine (S3) when it emitted `confirmation_required`. It NEVER starts (or
resumes) a turn itself — the client always follows up with a separate
`POST /sessions/{id}/messages {confirm:{confirmationId, approved}}`.
Tenant + existence guard (no existence leak): unknown confirmation_id OR one
owned by another tenant both collapse to the SAME 404 bad_params response.
The SESSION row's `expired` flag is deliberately not checked here — an
expired-but-undecided sessions-wire approval is still recorded; its 410
confirmation_expired belongs to the SUBSEQUENT /messages{confirm} call. A
GATE-minted record is different: grant on an expired gate record answers 410
here and records NOTHING (the gate auto-denied it; recording a session-side
approve would put the two stores in contradiction).
"""
from __future__ import annotations

import hmac
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import agent_audit
import agent_gate
import deps
import drawing_access
import drawing_identity
import entitlements
import entity_scope
import platform_link
import session_store
import turn_runner
from envelopes import ErrorCode, error_response, with_envelope_fields
from text_match import text_matches

router = APIRouter()


SAMPLE_DRAWING_BRANCH_REFUSAL = (
    "sample_drawing_branch_refused: This is the built-in sample drawing, so a Branch tool "
    "planned here would be built for the sample's layers, not yours. Open your own drawing "
    "first (in AutoCAD, run Open in Studio, or open a drawing you sent to Studio), then ask again."
)


def _is_revit_session(session: Any) -> bool:
    return session_store.is_revit_session_row(session)


def sample_drawing_plan_refusal(action, args, session, *, project_bound: bool = False) -> Optional[str]:
    """Refuse to plan a Branch tool against the built-in sample drawing; fails closed on a sample alias, never on a missing session.

    A turn bound to the user's own project drawing (project_bound) or scoped to a
    Revit session is never the 2D sample drawing, even when the session still
    carries the sample's app-level drawing_id."""
    if project_bound or _is_revit_session(session):
        return None
    if (
        action == "propose_build_plan"
        and isinstance(args, dict)
        and isinstance(args.get("plan"), dict)
        and args["plan"].get("target") == "branch"
        and isinstance(session, dict)
        and drawing_identity.curated_identity(session.get("drawing_id")) is not None
    ):
        return SAMPLE_DRAWING_BRANCH_REFUSAL
    return None


def _turn_has_project_binding(data) -> bool:
    """An unavailable or invalid turn record cannot establish a project binding."""
    try:
        import project_execution_context
        return project_execution_context.stored_binding(data) is not None
    except Exception:
        return False


_STUDIO_DIRECT_DRAWING_ACTIONS = frozenset({
    "run_write_tool", "run_drawing_edit_tool", "run_read_tool",
})


def _frozen_binding_version_seq(
    binding: Dict[str, Any], live_tenant: Any,
) -> Optional[int]:
    """Resolve the frozen binding's integer drawing version seq (fail closed)."""
    if live_tenant is None:
        return None
    try:
        from uuid import UUID
        import solar_project_context
        resolved = solar_project_context.resolve_context(
            live_tenant,
            UUID(binding["project_id"]),
            UUID(binding["input_version_id"]),
            drawing_id=UUID(binding["drawing_id"]),
            write=False,
        )
        if resolved.intake_sha256 != binding["intake_sha256"]:
            return None
        seq = resolved.binding.version.seq
        return seq if type(seq) is int and seq >= 1 else None
    except Exception:
        return None


def _studio_direct_scoped(
    action: str,
    args: Dict[str, Any],
    session: Optional[Dict[str, Any]],
    started: Optional[Dict[str, Any]],
    tenant_id: str,
    live_tenant: Any = None,
) -> bool:
    """True only when authoritative server state binds this call to a writable project.

    Never reads policy or project scope from wire args: relies exclusively on
    the verified session row (already write-checked by require_project_session_access)
    and, for drawing-run actions, the turn's frozen project_execution_context.
    """
    if not isinstance(session, dict):
        return False
    if session.get("project_id") is None or session.get("org_id") is None:
        return False
    if str(session.get("tenant_id")) not in {str(tenant_id),
            f"project:{tenant_id}:{session.get('project_id')}"}:
        return False
    if action in _STUDIO_DIRECT_DRAWING_ACTIONS:
        if not isinstance(args, dict):
            return False
        try:
            import project_execution_context
            binding = project_execution_context.stored_binding(started)
        except Exception:
            return False
        if binding is None:
            return False
        if (binding.get("project_id") != str(session.get("project_id"))
                or binding.get("organization_id") != str(session.get("org_id"))):
            return False
        dwg = args.get("dwg")
        if not (isinstance(dwg, str) and bool(dwg) and dwg == binding.get("drawing_id")):
            return False
        if "input_version_id" in args and args.get("input_version_id") != binding.get("input_version_id"):
            return False
        if "intake_sha256" in args and args.get("intake_sha256") != binding.get("intake_sha256"):
            return False
        if ("project_execution_context" in args
                and args.get("project_execution_context") != binding):
            return False
        version_pins = [
            args.get(key) for key in ("drawing_version", "expected_drawing_head")
            if key in args
        ]
        if version_pins:
            if any(type(pin) is not int or pin < 1 for pin in version_pins):
                return False
            expected_seq = _frozen_binding_version_seq(binding, live_tenant)
            if expected_seq is None or any(pin != expected_seq for pin in version_pins):
                return False
        return True
    return True


def _turn_scope_refusal(started: Optional[dict]) -> Optional[str]:
    if started is None:
        return "entity_scope_unavailable: the turn's start record is unavailable; start a new turn"
    try:
        if entity_scope.stored_binding(started) is not None:
            return f"{entity_scope.SCOPED_MUTATION_REASON}: {entity_scope.SCOPED_MUTATION_MESSAGE}"
    except entity_scope.ScopeError:
        return "entity_scope_invalid: invalid stored entity_scope; request a new approval"
    return None


# --------------------------------------------------------------------------- #
# back-edge gate (X-Dispatch-Secret)
# --------------------------------------------------------------------------- #
def _dispatch_secret() -> Optional[str]:
    """Read at CALL TIME (test/subprocess env overrides apply); never logged."""
    val = os.environ.get("LEAF_APP_DISPATCH_SECRET", "").strip()
    return val or None


def _require_dispatch(presented: Optional[str]) -> Optional[JSONResponse]:
    """None when the harness presents the correct back-edge secret; else 401.
    Unset secret => back-edge DISABLED => 401 (never an open fallback: this
    endpoint hands out allow decisions, not reads)."""
    secret = _dispatch_secret()
    if secret is None or not text_matches(presented or "", secret):
        return error_response(ErrorCode.BAD_PARAMS,
                              "valid X-Dispatch-Secret required for /internal/agent/gate",
                              retryable=False, status_code=401)
    return None


class GateRequest(BaseModel):
    tenant_id: str
    session_id: str
    turn_id: str
    authority_session_id: Optional[str] = None
    authority_turn_id: Optional[str] = None
    plan_turn: bool = False
    action: str
    args: Dict[str, Any] = {}


@router.post("/internal/agent/gate")
def internal_gate(req: GateRequest,
                  x_dispatch_secret: Optional[str] = Header(default=None)) -> Any:
    denied = _require_dispatch(x_dispatch_secret)
    if denied is not None:
        return denied
    # Legacy tier resolution: without an authenticated active-turn snapshot, the tier
    # comes from the broker-TRUSTED source keyed on it (deps.backedge_tenant) —
    # resolving a bare string would default every caller to "demo" (full access)
    # and silently skip tier_overrides that TIGHTEN a rung. This gate is the ONLY
    # tier check for converse/deploy/agent_write_autopilot: the broker's own
    # re-check (broker.py:588-595) covers run_read/run_write/build alone.
    # The client-facing message route binds the verified JWT tier to the exact
    # active turn before the harness can call this gate. This preserves
    # authority across the app-to-harness-to-app hop without trusting model
    # output. Non-session callers retain the broker-trusted fallback.
    authority_session_id = req.authority_session_id or req.session_id
    authority_turn_id = req.authority_turn_id or req.turn_id
    turn_tier = session_store.active_turn_tier(
        authority_session_id, authority_turn_id, req.tenant_id)
    if turn_tier is not None:
        tier = entitlements.resolve_tier(
            deps.TenantContext(req.tenant_id, tier=turn_tier))
    else:
        tier = entitlements.resolve_tier(deps.backedge_tenant(req.tenant_id))
    # DELIBERATE §11.5 v1 boundary: this back-edge resolves from the DB turn
    # record, which snapshots (tier, subject) only — role names do not ride it
    # yet, so mid-turn gate checks here are tier-only. Staff admins are
    # unaffected (their whole authority rides tier="admin"). Extending the
    # turn record with roles is scheduled with the org-role preset phase; do
    # not "fix" this by trusting a wire-asserted role list.
    try:
        tier_caps = dict(entitlements.entitlements_for(tier))
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("converse", tier)
    # Bind a confirm-once grant to the person who answered the chip. Same
    # authority tuple the tier lookup above uses, so the gate never trusts a
    # subject asserted over the wire.
    turn_subject = session_store.active_turn_subject(
        authority_session_id, authority_turn_id, req.tenant_id,
        turn_runner.turn_max_s())
    # Only the server's active turn record can identify the Studio caller.
    # Preserve the original tier for action policy, MCP and all other gates.
    if turn_tier is not None and turn_subject and req.action in {
        "run_solve_tool", "request_publication", "register_tool",
    }:
        actor = deps.TenantContext(req.tenant_id, org_id=req.tenant_id, tier=tier,
                                   subject=turn_subject, authority_resolved=True)
        studio = entitlements.resolve_studio_tier(actor)
        if studio != tier:
            capability = "solve" if req.action == "run_solve_tool" else "deploy"
            try:
                tier_caps[capability] = entitlements.entitlements_for(studio).get(capability, False)
            except entitlements.EntitlementsError:
                return entitlements.policy_unavailable_response(capability, studio)
    live_tenant = None
    session = session_store.get_session(authority_session_id)
    if session is not None and (
        session.get("org_id") is not None or session.get("project_id") is not None
    ):
        try:
            live_tenant = deps.TenantContext(
                req.tenant_id, org_id=req.tenant_id, tier=tier,
                subject=turn_subject, authority_resolved=True,
            )
            if platform_link.require_project_session_access(
                session, live_tenant, write=True,
            ) is None:
                raise LookupError("project session is unavailable")
        except (LookupError, platform_link.ProjectSessionForbidden):
            return error_response(
                ErrorCode.BAD_PARAMS, "current project role does not permit this action",
                retryable=False, status_code=403,
            )
    elif session is not None and (
        str(session.get("tenant_id")) != req.tenant_id
        or (not session_store.is_standalone_revit_exemption(session)
            and not drawing_access.standalone_drawing_readable(
                session.get("tenant_id"), session.get("drawing_id"),
            ))
    ):
        return error_response(
            ErrorCode.SESSION_NOT_FOUND, f"unknown session_id {authority_session_id!r}",
            retryable=False, status_code=404,
        )
    scope_checked = (
        req.action in entity_scope.SCOPE_REFUSED_ACTIONS and session is not None
        and bool(authority_session_id and authority_turn_id)
    )
    # Share the same turn-start record across the scope, project and plan checks.
    started = None
    if (scope_checked or req.plan_turn
            or req.action in {"author_tool", "propose_build_plan"}
            or (session is not None and session.get("project_id") is not None
                and req.action in _STUDIO_DIRECT_DRAWING_ACTIONS)):
        started = turn_runner.read_turn_start(req.tenant_id, authority_session_id, authority_turn_id)
    scope_refusal = _turn_scope_refusal(started) if scope_checked else None
    if scope_refusal is None:
        scope_refusal = sample_drawing_plan_refusal(
            req.action, req.args, session,
            project_bound=req.action == "propose_build_plan" and _turn_has_project_binding(started),
        )
    studio_direct_scoped = _studio_direct_scoped(
        req.action, req.args, session, started, req.tenant_id,
        live_tenant=live_tenant,
    )
    result = agent_gate.gate(req.tenant_id, req.session_id, req.turn_id,
                             req.action, req.args, tier_caps, tier=tier,
                             subject=turn_subject,
                             plan_turn=req.plan_turn,
                             plan_mode=turn_runner.recorded_plan_choice(started),
                             scope_refusal=scope_refusal,
                             # The APP-owned session the client stored its
                             # approval policy against — req.session_id is the
                             # harness's private one (review round 1).
                             policy_session_id=authority_session_id,
                             authority_turn_id=authority_turn_id,
                             studio_direct_scoped=studio_direct_scoped,
                             # A trial guest has no approve control (F22).
                             approvals_available=not _trial_guest_turn(req.tenant_id, turn_subject))
    return with_envelope_fields(result)


def _trial_guest_turn(tenant_id: str, subject: Any) -> bool:
    """True when the active turn's stored subject is a guest in the Trial Service Org."""
    import trial_actor  # noqa: PLC0415

    return (trial_actor.is_guest_subject(subject)
            and trial_actor.trial_org_id() == str(tenant_id))


# --------------------------------------------------------------------------- #
# tenant-facing routes
# --------------------------------------------------------------------------- #
class ApprovalDecisionRequest(BaseModel):
    approved: bool


def _not_found(confirmation_id: str):
    return error_response(
        ErrorCode.BAD_PARAMS,
        f"unknown confirmation_id {confirmation_id!r}",
        retryable=False,
        status_code=404,
    )


def _pending_projection(approval: Dict[str, Any]) -> Dict[str, Any]:
    """Expose only the fields needed for an informed decision and resume."""
    return {
        "confirmation_id": approval["confirmation_id"],
        "session_id": approval["session_id"],
        "turn_id": approval["turn_id"],
        "tool": approval["tool"],
        "params": approval["params"],
        "capability": approval["capability"],
        "rationale": approval["rationale"],
        "kind": approval["kind"],
        # The confirmation payload IS the informed-decision content for every
        # non-run_capability chip (a platform self-edit's paths, a question's
        # kind). Omitting it made a reloaded chip read "Run requested tool"
        # with nothing to judge (sol-critic PR #417 round 1, blocking). The
        # harness already bounds what it puts here; this only stops dropping it.
        "payload": approval.get("payload"),
        "decided": approval["decided"],
        "approved": approval["approved"],
        "resume_required": bool(approval["decided"] and not approval["consumed"]),
        "created_at": approval["created_at"],
        "expires_at": approval["expires_at"],
    }


_PENDING_MAX = 100


def _live_pending_rows(rows: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """The first `limit` rows that are not past their GATE deadline.

    The session row carries its own (longer) deadline, which the store's
    pending query already applies; a gate-minted approval is live only until
    the EARLIER of the two, because the decision route answers 410 on the
    gate deadline. Listing it past that point offers an Approve/Deny that can
    only fail. A session-only approval (no gate record) keeps the session
    deadline alone. An unreadable or corrupt gate record keeps the row: the
    decision route answers that case itself (503 retryable / session-only),
    so hiding a possibly live approval here would be the wrong direction.
    One batched gate read for all candidates (never one per row), and the
    limit applies AFTER the filter so a newer expired row never displaces an
    older live one.
    """
    try:
        gate = agent_gate.read_pending_many([row["confirmation_id"] for row in rows])
    except Exception:  # noqa: BLE001 - an unreadable gate store keeps every row
        gate = {}
    live: List[Dict[str, Any]] = []
    for row in rows:
        record, status = gate.get(str(row["confirmation_id"]), (None, "absent"))
        if status == "ok" and record is not None and agent_gate._is_expired(record):
            continue
        live.append(row)
        if len(live) >= limit:
            break
    return live


def _decision_actor(tenant: Any) -> str:
    subject = getattr(tenant, "subject", None)
    return subject if isinstance(subject, str) and subject else str(tenant)


@router.get("/api/agent/approvals/pending")
def pending_approvals(session_id: str, limit: int = 100,
                      tenant=Depends(deps.require_active_tenant)) -> Any:
    """List live approvals for the current owned conversation session."""
    try:
        session = platform_link.require_project_session_access(
            session_store.get_session(session_id), tenant, write=False,
        )
    except platform_link.ProjectSessionForbidden:
        return error_response(
            ErrorCode.BAD_PARAMS, "current project role does not permit approval access",
            retryable=False, status_code=403,
        )
    except LookupError:
        session = None
    if session is None:
        return error_response(
            ErrorCode.SESSION_NOT_FOUND, f"unknown session_id {session_id!r}",
            retryable=False, status_code=404,
        )
    # Read the full bounded candidate window, then apply the caller's limit
    # after the gate-deadline filter.
    bounded = max(1, min(int(limit), _PENDING_MAX))
    rows = session_store.list_pending_approvals(
        str(tenant), session_id, _decision_actor(tenant), limit=_PENDING_MAX)
    approvals = [_pending_projection(row) for row in _live_pending_rows(rows, bounded)]
    return deps.tenant_echo(
        with_envelope_fields({"approvals": approvals, "count": len(approvals)}),
        tenant,
    )


def _emit_approval_decided(approval: Dict[str, Any], outcome: str) -> None:
    """Best-effort `agent.approval_decided` product event (P2): trust-gate
    conversion for write actions. NEVER raises."""
    try:
        import telemetry_sink
        import time as _time

        tid = str(approval.get("tenant_id") or "")
        if not tid:
            return
        labels: Dict[str, Any] = {
            "outcome": outcome,
            "turn_id": approval.get("turn_id"),
        }
        tool = approval.get("tool") or approval.get("tool_name")
        if tool:
            labels["tool"] = tool
        created = approval.get("created_at")
        if isinstance(created, (int, float)) and created > 0:
            labels["decision_latency_ms"] = int(max(0.0, _time.time() - created) * 1000)
        telemetry_sink.emit(
            "agent.approval_decided",
            tenant_id=tid,
            tenant_kind="guest" if tid.startswith("guest-") else "account",
            session_id=str(approval.get("session_id") or "none"),
            labels=labels,
        )
    except Exception:  # noqa: BLE001 - telemetry never touches the decision
        pass


@router.post("/api/agent/approvals/{confirmation_id}")
def decide_approval(confirmation_id: str, req: ApprovalDecisionRequest,
                     tenant=Depends(deps.require_active_tenant)):
    """Record-only: approve/reject a pending confirmation. Never starts a turn."""
    approval = session_store.get_approval(confirmation_id)
    if approval is None or approval["tenant_id"] != str(tenant):
        # Unknown and cross-tenant collapse to the IDENTICAL response -- no
        # existence leak to a caller who isn't the owning tenant.
        return _not_found(confirmation_id)

    try:
        session = platform_link.require_project_session_access(
            session_store.get_session(approval["session_id"]), tenant, write=True,
        )
    except platform_link.ProjectSessionForbidden:
        return error_response(
            ErrorCode.BAD_PARAMS, "current project role does not permit approval decisions",
            retryable=False, status_code=403,
        )
    except LookupError:
        session = None
    if session is None:
        return _not_found(confirmation_id)

    decision_actor = _decision_actor(tenant)

    # Spine unification (census #12 chip 1): land the decision in the §18 gate
    # store FIRST — the resume turn's gate consult redeems THAT args-bound
    # record before any dispatch. Gate-first ordering is load-bearing: the
    # session_store row below can only become decidable (and later consumable)
    # AFTER the gate record is decided, so the stuck divergence "session row
    # consumed / gate record still pending" (whose re-consult would re-propose
    # the SAME already-consumed confirmation_id — an undeliverable chip) is
    # unreachable. Every gate outcome is HANDLED, never ignored (review round 2
    # finding): the two stores must not record opposite decisions.
    gate_rec, gate_status = agent_gate.read_pending_strict(confirmation_id)
    if gate_status == "io_error":
        return error_response(
            ErrorCode.INTERNAL,
            "approval decision not recorded (gate store unreadable) — retry",
            retryable=True, status_code=503,
        )
    if (req.approved
            and (approval.get("kind") == "propose_build_plan"
                 or (gate_status == "ok" and gate_rec.get("action") == "propose_build_plan"))
            and session is not None and str(session.get("tenant_id")) == str(tenant)
            and session.get("org_id") is None and session.get("project_id") is None
            and not session_store.is_standalone_revit_exemption(session)
            and not drawing_access.standalone_drawing_readable(
                session["tenant_id"], session.get("drawing_id"),
            )):
        return _not_found(confirmation_id)
    if gate_status == "ok":
        if gate_rec.get("action") == "propose_build_plan":
            if (gate_rec["tenant_id"] != str(tenant)
                    or gate_rec["session_id"] != approval["session_id"]):
                return _not_found(confirmation_id)
            if req.approved and not getattr(tenant, "subject", None):
                return error_response(ErrorCode.BAD_PARAMS, "plan_approver_mismatch",
                                      retryable=False, status_code=403)
        try:
            if req.approved:
                ok, rec, reason = agent_gate.grant_approval(
                    confirmation_id, by=decision_actor)
            else:
                ok, rec, reason = agent_gate.deny_approval(
                    confirmation_id, by=decision_actor)
        except Exception as exc:  # noqa: BLE001
            return error_response(
                ErrorCode.INTERNAL,
                f"approval decision not recorded (gate store write failed: "
                f"{type(exc).__name__}) — retry",
                retryable=True, status_code=503,
            )
        if not ok:
            if reason == "expired":
                # grant_approval auto-denied the expired record; recording an
                # approve session-side would create the exact cross-store
                # contradiction gate-first ordering exists to prevent.
                _emit_approval_decided(approval, "expired")
                return error_response(
                    ErrorCode.CONFIRMATION_EXPIRED,
                    f"confirmation_id {confirmation_id!r} expired before the decision",
                    retryable=False, status_code=410,
                )
            if reason == "already_decided":
                if bool((rec or {}).get("granted")) != bool(req.approved):
                    # Contradicts the gate's recorded decision (e.g. an opposite
                    # click racing a partial earlier failure): refuse rather
                    # than let the session row diverge from the gate's truth.
                    return error_response(
                        ErrorCode.BAD_PARAMS,
                        f"confirmation_id {confirmation_id!r} already decided",
                        retryable=False, status_code=409,
                    )
                # Same-direction retry completing a partial earlier failure:
                # fall through and land the session half.
            elif reason == "not_found":
                # Existed at the strict read, gone at the write — a raced
                # rewrite/cleanup. Conservative: retryable, nothing recorded.
                return error_response(
                    ErrorCode.INTERNAL,
                    "approval decision not recorded (gate record raced away) — retry",
                    retryable=True, status_code=503,
                )
            else:
                return error_response(
                    ErrorCode.BAD_PARAMS, reason, retryable=False,
                    status_code=403 if reason == "plan_approver_mismatch" else 409,
                )
    # gate_status absent => a pre-spine sessions-wire-only confirmation_id —
    # record-only semantics, unchanged. corrupt => the gate chain will deny
    # that record at resume regardless (malformed reads as absent -> deny),
    # so the session-side record stays fail-safe.

    outcome = session_store.decide_approval(
        confirmation_id, req.approved, by=decision_actor)
    if outcome == "not_found":
        return _not_found(confirmation_id)
    if outcome == "already_decided":
        recorded = session_store.get_approval(confirmation_id)
        if (recorded is not None
                and recorded["decided_by"] == decision_actor
                and recorded["approved"] == bool(req.approved)):
            return deps.tenant_echo(
                with_envelope_fields({
                    "resolved": True,
                    "approved": bool(req.approved),
                    "already_resolved": True,
                }),
                tenant,
            )
        return error_response(
            ErrorCode.BAD_PARAMS,
            f"confirmation_id {confirmation_id!r} already decided",
            retryable=False,
            status_code=409,
        )

    # outcome == "recorded"
    session_store.append_event(
        approval["session_id"], approval["turn_id"], "confirmation_resolved",
        {"confirmation_id": confirmation_id, "approved": bool(req.approved),
         "by": decision_actor},
    )
    _emit_approval_decided(approval, "approved" if req.approved else "denied")
    return deps.tenant_echo(
        with_envelope_fields({"resolved": True, "approved": bool(req.approved)}),
        tenant,
    )


@router.get("/api/agent/audit")
def own_audit(limit: int = 100, tenant=Depends(deps.require_tenant)) -> Any:
    # Records are audit_extra-projected at WRITE time (agent_gate), so this
    # read never has raw args to leak — it only filters by tenant.
    limit = max(1, min(int(limit), 1000))
    records = agent_audit.for_tenant(str(tenant), limit=limit)
    return with_envelope_fields(
        deps.tenant_echo({"records": records, "count": len(records)}, tenant))


@router.get("/api/agent/killswitch")
def killswitch(tenant=Depends(deps.require_tenant)) -> Any:
    # Read-only BY DESIGN: the kill switch is file-presence
    # (LEAF_AGENT_KILL_FILE) and has NO API off-toggle at any privilege level.
    return with_envelope_fields({"active": agent_gate.kill_switch_active()})


class ProjectDrawingStateRequest(BaseModel):
    tenant_id: str
    session_id: str
    turn_id: str


class ProjectDrawingInspectRequest(BaseModel):
    tenant_id: str
    session_id: str
    turn_id: str
    op: str = "layers"
    q: str = ""
    layer: str = ""
    limit: int = 50


# This route must stay under a prefix the load balancer forwards.
@router.post("/internal/integrations/project-drawing-state")
def internal_project_drawing_state(req: ProjectDrawingStateRequest,
                                  x_dispatch_secret: Optional[str] = Header(default=None)):
    denied = _require_dispatch(x_dispatch_secret)
    if denied is not None:
        return denied
    import project_execution_context as context
    try:
        return JSONResponse(content=context.drawing_state(req.session_id, req.turn_id, req.tenant_id),
                            headers={"Cache-Control": "no-store"})
    except context.ContextError as exc:
        return JSONResponse(content={"error": {"error_code": exc.code,
                            "message": "Project drawing state unavailable."}}, status_code=exc.status_code,
                            headers={"Cache-Control": "no-store"})
    except Exception:
        return JSONResponse(content={"error": {"error_code": "project_context_unavailable"}},
                            status_code=503, headers={"Cache-Control": "no-store"})


@router.post("/internal/integrations/project-drawing-inspect")
def internal_project_drawing_inspect(req: ProjectDrawingInspectRequest,
                                     x_dispatch_secret: Optional[str] = Header(default=None)):
    denied = _require_dispatch(x_dispatch_secret)
    if denied is not None:
        return denied
    import project_execution_context as context
    try:
        return JSONResponse(
            content=context.inspect_drawing(
                req.session_id,
                req.turn_id,
                req.tenant_id,
                op=req.op,
                q=req.q,
                layer=req.layer,
                limit=req.limit,
            ),
            headers={"Cache-Control": "no-store"},
        )
    except context.ContextError as exc:
        return JSONResponse(content={"error": {"error_code": exc.code,
                            "message": "Project drawing inspect unavailable."}}, status_code=exc.status_code,
                            headers={"Cache-Control": "no-store"})
    except Exception:
        return JSONResponse(content={"error": {"error_code": "project_context_unavailable"}},
                            status_code=503, headers={"Cache-Control": "no-store"})


class CheckoutCustodyRequest(BaseModel):
    session_id: str
    input_version_id: str

    class Config:
        extra = "forbid"


class CheckoutCustodyRevokeRequest(BaseModel):
    session_id: str
    delegation_id: str

    class Config:
        extra = "forbid"


def _checkout_custody_response(operation):
    import project_checkout_custody as custody
    try:
        return JSONResponse(content=operation(), headers={"Cache-Control": "no-store"})
    except custody.CustodyError as exc:
        return JSONResponse(content={"error": {"error_code": exc.code,
            "message": "Checkout delegation unavailable."}}, status_code=exc.status_code,
            headers={"Cache-Control": "no-store"})


def issue_checkout_custody(confirmation_id: str, req: CheckoutCustodyRequest,
        tenant=Depends(deps.require_active_tenant),
        x_checkout_capability: Optional[str] = Header(default=None)):
    import project_checkout_custody as custody
    return _checkout_custody_response(lambda: custody.issue(tenant, confirmation_id,
        req.session_id, req.input_version_id, x_checkout_capability))


def revoke_checkout_custody(confirmation_id: str, req: CheckoutCustodyRevokeRequest,
                           tenant=Depends(deps.require_active_tenant)):
    import project_checkout_custody as custody
    return _checkout_custody_response(lambda: custody.revoke(tenant, confirmation_id,
        req.session_id, req.delegation_id))


class _CheckoutCustodyRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        async def guarded(request):
            try:
                response = await handler(request)
            except (HTTPException, RequestValidationError) as exc:
                response = JSONResponse(status_code=getattr(exc, "status_code", 422),
                    content={"error": {"error_code": "checkout_custody_denied",
                        "message": "Checkout delegation unavailable."}})
            response.headers["Cache-Control"] = "no-store"
            return response
        return guarded


router.add_api_route("/api/agent/approvals/{confirmation_id}/checkout-custody",
    issue_checkout_custody, methods=["POST"], route_class_override=_CheckoutCustodyRoute)
router.add_api_route("/api/agent/approvals/{confirmation_id}/checkout-custody",
    revoke_checkout_custody, methods=["DELETE"], route_class_override=_CheckoutCustodyRoute)
