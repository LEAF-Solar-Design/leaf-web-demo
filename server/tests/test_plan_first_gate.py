"""
Plan-first on the LIVE path (chip: "In plan-first, execution starts only after
the approval lifecycle completes").

WHY THIS LIVES IN THE GATE. The first attempt put plan-first in
harness/src/ports/impl/agentSdkTurnRunner.ts, which serve.ts explicitly does
NOT mount — dead code. The live converse path is SpineTurnAdapter ->
ConverseLoop, and there EVERY tool call already passes the app gate
(/internal/agent/gate -> agent_gate.gate). So the gate is the one place that
(a) is on the live path, (b) already owns confirmation-id minting — which only
the app may do, since a locally minted id renders a chip that
POST /api/agent/approvals/{id} answers 404 — and (c) already knows the session,
so persisted plan-first remains authoritative even without a harness signal.

Plan consent is required before mutations, including direct dispatch and
retries carrying an individual action confirmation. Discovery remains usable.
The authority session and authenticated subject own the plan approval.

Run:  cd server && python -m pytest tests/test_plan_first_gate.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

_TMP = Path(tempfile.mkdtemp(prefix="planfirst-gate-"))
os.environ.setdefault("SESSIONS_DB", str(_TMP / "sessions.db"))
os.environ.setdefault("LEAF_AGENT_APPROVALS_DIR", str(_TMP / "approvals"))
os.environ.setdefault("LEAF_AGENT_GRANTS_FILE", str(_TMP / "grants.json"))
os.environ.setdefault("LEAF_AGENT_RATE_FILE", str(_TMP / "rate.json"))
os.environ.setdefault("LEAF_AUTH_LIVE", "0")

import agent_gate  # noqa: E402
import agent_policy  # noqa: E402
import session_policy  # noqa: E402
import session_store  # noqa: E402
from test_agent_gate import agent_env  # noqa: E402, F401


def _auto_action() -> str:
    """A real action whose policy is `auto`, read from the live policy file —
    fabricating one would test a straw man. It must also be one the demo tier
    can call with the empty args these rows send: the first sorted auto action
    used to be enough, until #1110 added finish_project (six required args),
    which the gate refuses as invalid_args before plan-first is consulted."""
    pol = agent_policy.load_policy()
    caps = _caps()
    for name, act in sorted(pol.actions.items()):
        if (act.policy == "auto" and act.enabled
                and agent_gate._has_capability(caps, act.required_capability)
                and agent_gate._validate_args(act, {}) is None):
            return name
    pytest.fail("no enabled auto-policy action the demo tier can call with "
                "empty args in the live policy catalog")


def _caps() -> dict:
    import entitlements
    return entitlements.entitlements_for("demo")


def _session(tenant: str = "tenant-pfg") -> dict:
    return session_store.get_or_create_session(tenant, f"dwg-pfg-{uuid.uuid4()}")


def _gate(tenant: str, session_id: str, action: str, args=None):
    return agent_gate.gate(tenant, session_id, f"turn-{uuid.uuid4()}",
                           action, args or {}, _caps(), tier="demo")


def test_auto_action_allows_without_the_policy():
    sess = _session()
    result = _gate("tenant-pfg", sess["session_id"], _auto_action())
    assert result["decision"] == "allow", result


def test_plan_first_preserves_discovery_without_a_plan():
    sess = _session()
    sid = sess["session_id"]
    session_policy.set_policy(sid, "tenant-pfg", "plan_first")
    result = _gate("tenant-pfg", sid, "read_platform_state", {"what": "capabilities"})
    assert result["decision"] == "allow", result


def test_plan_first_is_narrowing_only_and_never_flips_a_deny():
    sess = _session()
    sid = sess["session_id"]
    session_policy.set_policy(sid, "tenant-pfg", "plan_first")
    # An unknown action denies with or without the policy.
    denied = _gate("tenant-pfg", sid, f"no_such_action_{uuid.uuid4().hex[:6]}")
    assert denied["decision"] == "deny", denied


def test_the_policy_is_read_from_the_AUTHORITY_session_not_the_harness_one():
    """Review round 1, finding 1 — the defect my first test could not see.

    The harness calls the gate with ITS OWN private session id; the client
    stored the policy against the APP-owned authority session. Looking the
    policy up under the harness id finds nothing and silently allows
    everything. The two ids must be DIFFERENT in this test or it proves
    nothing (the original test used one id for both)."""
    authority = _session()
    authority_sid = authority["session_id"]
    harness_sid = f"harness-private-{uuid.uuid4()}"
    assert harness_sid != authority_sid
    session_policy.set_policy(authority_sid, "tenant-pfg", "plan_first")

    # The gate is called the way the live handler calls it: the harness session
    # positionally, the authority session as the policy source.
    result = agent_gate.gate(
        "tenant-pfg", harness_sid, f"turn-{uuid.uuid4()}",
        "finish_project", _finish("dashboard"), _caps(), tier="demo",
        policy_session_id=authority_sid)

    assert result["decision"] == "deny" and result["reason"] == "plan_required", (
        "the policy was looked up under the harness session — plan-first is "
        f"inert on the live path: {result}")


def test_an_unreadable_policy_blocks_mutation(monkeypatch):
    sess = _session()
    sid = sess["session_id"]
    session_policy.set_policy(sid, "tenant-pfg", "plan_first")

    def _boom(*a, **k):
        raise RuntimeError("policy store unavailable")
    monkeypatch.setattr(session_policy, "get_policy", _boom)

    result = _gate("tenant-pfg", sid, "finish_project", _finish("dashboard"))
    assert result["decision"] == "deny" and result["reason"] == "plan_required", (
        "a policy-store failure silently EXECUTED against an explicit user "
        "choice; a consent feature must degrade toward asking")


SUBJECT = "auth0|plan-first"


def _finish(kind):
    return {"title": f"Build a {kind}", "prompt": f"Create my {kind}",
            "delivery_profile": kind, "intended_user": "Project owner",
            "workflow": f"Open the {kind}", "artifact_refs": []}


def _plan(kind):
    return {"schema": "leaf.build-plan.v1", "target": "studio", "change_kind": "create",
            "tool_name": f"project-{kind}", "title": f"Build a {kind}",
            "summary": f"Create my {kind}", "behavior": [f"Show the {kind}"],
            "inputs": [], "output": kind, "capabilities": ["drawing.read"],
            "undo": "", "assumptions": [], "acceptance": [], "answers": {}}


@pytest.fixture
def plan_rollout(monkeypatch):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")


def _call(sid, action, args, *, subject=SUBJECT, tenant="tenant-pfg", plan_turn=True):
    return agent_gate.gate(tenant, "harness-private", f"turn-{uuid.uuid4()}",
                           action, args, {"build": True, "converse": True, "run_write": True},
                           subject=subject, policy_session_id=sid,
                           plan_turn=plan_turn,
                           authority_turn_id=f"app-turn-{uuid.uuid4()}")


@pytest.mark.parametrize("persisted", [False, True])
def test_integration_discovery_without_a_plan(plan_rollout, persisted):
    sid = _session()["session_id"]
    if persisted:
        session_policy.set_policy(sid, "tenant-pfg", "plan_first")
    result = _call(sid, "read_integration_data", {"operation": "datasets", "limit": 50},
                   plan_turn=not persisted)
    assert result["decision"] == "allow", result


@pytest.mark.parametrize("action,args", [
    ("finish_project", _finish("report")),
    ("run_drawing_edit_tool", {"tool": "add-panel"}),
    ("save_integration_element", {"recipe": {
        "schema_version": 1, "id": "sales-view", "title": "Sales", "kind": "dataset.table",
        "dataset_ref": {"id": "sales", "version": 1, "digest": "a" * 64},
        "query": {"fields": ["amount"], "limit": 5},
        "props": {"columns": ["amount"], "row_limit": 5},
    }}),
])
def test_rollout_without_plan_turn_preserves_auto_actions(plan_rollout, action, args):
    sid = _session()["session_id"]
    result = _call(sid, action, args, plan_turn=False)
    assert result["decision"] == "allow", result


def test_plan_turn_requires_latest_approved_card_without_persisted_policy(plan_rollout):
    sid = _session()["session_id"]
    assert _call(sid, "finish_project", _finish("report"))["reason"] == "plan_required"
    cid = _call(sid, "propose_build_plan", {"plan": _plan("report")})["confirmation_id"]
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    assert _call(sid, "finish_project", _finish("report"))["decision"] == "allow"


def test_persisted_plan_first_cannot_be_disabled_by_turn_signal(plan_rollout):
    sid = _session()["session_id"]
    session_policy.set_policy(sid, "tenant-pfg", "plan_first")
    result = _call(sid, "finish_project", _finish("report"), plan_turn=False)
    assert result["decision"] == "deny" and result["reason"] == "plan_required"


@pytest.mark.parametrize("signal", [None, False, True])
def test_gate_route_passes_plan_turn_with_false_default(monkeypatch, signal):
    from routers import agent as agent_router

    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "test-secret")
    monkeypatch.setattr(session_store, "active_turn_tier", lambda *_: "demo")
    monkeypatch.setattr(session_store, "active_turn_subject", lambda *_: SUBJECT)
    monkeypatch.setattr(session_store, "get_session", lambda *_: None)
    monkeypatch.setattr(agent_router.entity_scope, "gate_scope_refusal", lambda *_: None)
    captured = {}

    def capture(*args, **kwargs):
        captured.update(kwargs)
        return {"decision": "allow"}

    monkeypatch.setattr(agent_gate, "gate", capture)
    request = agent_router.GateRequest(
        tenant_id="tenant-pfg", session_id="harness-private", turn_id="harness-turn",
        authority_session_id="app-session", authority_turn_id="app-turn",
        action="finish_project", args=_finish("report"),
        **({} if signal is None else {"plan_turn": signal}))
    agent_router.internal_gate(request, x_dispatch_secret="test-secret")
    assert captured["plan_turn"] is (signal is True)
    assert captured["policy_session_id"] == "app-session"


@pytest.mark.parametrize("kind", ["dashboard", "report", "workflow"])
def test_campaign_dispatch_and_retry_require_presented_approved_plan(plan_rollout, kind):
    sid = _session()["session_id"]
    session_policy.set_policy(sid, "tenant-pfg", "plan_first")
    campaigns = {}

    def dispatch():
        result = _call(sid, "finish_project", _finish(kind))
        if result["decision"] == "allow":
            # Mirrors the campaign seam's stable session + finish idempotency.
            campaigns.setdefault((sid, kind), {"title": kind})
        return result

    assert dispatch()["reason"] == "plan_required"
    assert dispatch()["decision"] == "deny"  # retry before any card
    proposal = _call(sid, "propose_build_plan", {"plan": _plan(kind)})
    assert proposal["decision"] == "awaiting_approval"
    cid = proposal["confirmation_id"]
    assert dispatch()["reason"] == "plan_not_approved"
    assert dispatch()["decision"] == "deny"  # pending retry
    assert not campaigns
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    assert dispatch()["decision"] == "allow"
    assert dispatch()["decision"] == "allow"  # idempotent approved retry
    assert len(campaigns) == 1


@pytest.mark.parametrize("kind", ["dashboard", "report", "workflow"])
def test_declined_plan_blocks_direct_dispatch_and_retry(plan_rollout, kind):
    sid = _session()["session_id"]
    cid = _call(sid, "propose_build_plan", {"plan": _plan(kind)})["confirmation_id"]
    assert agent_gate.deny_approval(cid, by=SUBJECT)[0]
    for _ in range(2):
        result = _call(sid, "finish_project", _finish(kind))
        assert result["decision"] == "deny" and result["reason"] == "plan_not_approved"


def test_action_approval_cannot_replace_plan_or_cross_session_subject_tenant(plan_rollout):
    sid = _session()["session_id"]
    finish = _finish("dashboard")
    action = agent_policy.load_policy().actions["run_write_tool"]
    write_args = {"tool": "write-example"}
    action_chip = agent_gate.create_pending(tenant_id="tenant-pfg", session_id="harness-private",
                                            turn_id="old-turn", action=action, args=write_args,
                                            ttl_s=1800, subject=SUBJECT)
    assert agent_gate.grant_approval(action_chip["confirmation_id"], by=SUBJECT)[0]
    result = _call(sid, "run_write_tool", dict(write_args, confirmation_id=action_chip["confirmation_id"]))
    assert result["reason"] == "plan_required"
    cid = _call(sid, "propose_build_plan", {"plan": _plan("dashboard")})["confirmation_id"]
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    assert _call("different-app-session", "finish_project", finish)["decision"] == "deny"
    assert _call(sid, "finish_project", finish, tenant="foreign-tenant")["decision"] == "deny"
    assert _call(sid, "finish_project", finish, subject="foreign-subject")["decision"] == "deny"
    assert _call(sid, "finish_project", finish)["decision"] == "allow"


def test_non_plan_campaign_flow_is_unchanged(monkeypatch):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "off")
    sid = _session()["session_id"]
    assert _call(sid, "finish_project", _finish("report"), plan_turn=False)["decision"] == "allow"


def test_new_pending_or_declined_card_supersedes_prior_consent(plan_rollout, monkeypatch):
    sid = _session()["session_id"]
    first = _call(sid, "propose_build_plan", {"plan": _plan("report")})["confirmation_id"]
    assert agent_gate.grant_approval(first, by=SUBJECT)[0]
    assert _call(sid, "finish_project", _finish("report"))["decision"] == "allow"
    later = agent_gate._now() + timedelta(seconds=2)
    monkeypatch.setattr(agent_gate, "_now", lambda: later)
    second = _call(sid, "propose_build_plan", {"plan": _plan("report")})["confirmation_id"]
    assert _call(sid, "finish_project", _finish("report"))["reason"] == "plan_not_approved"
    assert agent_gate.deny_approval(second, by=SUBJECT)[0]
    assert _call(sid, "finish_project", _finish("report"))["reason"] == "plan_not_approved"


def test_expired_plan_cannot_authorize_campaign_but_consumed_author_plan_can(plan_rollout, monkeypatch):
    sid = _session()["session_id"]
    cid = _call(sid, "propose_build_plan", {"plan": _plan("workflow")})["confirmation_id"]
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    author = _call(sid, "author_tool", {"plan_confirmation_id": cid})
    assert author["decision"] == "allow"
    assert _call(sid, "finish_project", _finish("workflow"))["decision"] == "allow"
    expired = agent_gate._now() + timedelta(hours=1)
    monkeypatch.setattr(agent_gate, "_now", lambda: expired)
    assert _call(sid, "finish_project", _finish("workflow"))["reason"] == "plan_expired"


@pytest.mark.parametrize("rollout", ["off", "all"])
def test_legacy_drawing_chip_cannot_bypass_the_plan_gate(monkeypatch, rollout):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", rollout)
    sid = _session()["session_id"]
    session_policy.set_policy(sid, "tenant-pfg", "plan_first")
    pending = _call(sid, "run_drawing_edit_tool", {"tool": "add-panel"}, plan_turn=False)
    assert pending["decision"] == "awaiting_approval"
    assert agent_gate.grant_approval(pending["confirmation_id"], by=SUBJECT)[0]
    result = _call(sid, "run_drawing_edit_tool", {
        "tool": "add-panel", "confirmation_id": pending["confirmation_id"]}, plan_turn=False)
    assert result["decision"] == "deny" and result["reason"] == "plan_required"
