"""Exercise the approval record, the author back edge and the durable build reservation."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import agent_gate
import agent_pg_store
import agent_policy
import author_quota
import build_plan
import customization_service
import deps
from customization_models import ChangeState
from customization_store import SQLiteCustomizationStore
from routers import agent as agent_router, author
from test_agent_gate import agent_env
from test_agent_gate_postgres import _AtomicCounter, _AtomicDatabase, _database_row
from test_build_plan import field, maximal, minimal
from test_customization_async_stage import _admission_service
from _drawing_provision import drawing_store as drawing_env, provision_drawing


SUBJECT = "auth0|author"
TENANT = "tenant-a"
SESSION = "app-session"
TURN = "app-build-turn"


@pytest.fixture(autouse=True)
def plan_mode(agent_env, monkeypatch):
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "legacy")
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")


def call(action, args, *, tenant=TENANT, session=SESSION, turn=TURN, subject=SUBJECT, **authority):
    return agent_gate.gate(tenant, session, turn, action, args,
                           {"build": True, "converse": True, "deploy": True},
                           subject=subject, **authority)


def create_plan():
    return dict(minimal(), target="studio", tool_name="spiral-panels")


def propose(plan=None, **context):
    result = call("propose_build_plan", {"plan": plan or create_plan()}, **context)
    assert result["decision"] == "awaiting_approval"
    return result["confirmation_id"]


def approve(plan=None, **context):
    cid = propose(plan, **context)
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    return cid


def redeem(cid, *, retry=None, **context):
    args = {"description": "unapproved model description", "plan_confirmation_id": cid}
    if retry is not None:
        args["retry_of_change_set_id"] = retry
    return call("author_tool", args, **context)


@pytest.mark.parametrize("ttl", [None, False, "1800", 59, 3601])
def test_invalid_action_ttl_is_a_load_error(ttl):
    record = dict(agent_policy._HARDCODED_DEFAULTS["actions"]["propose_build_plan"], approval_ttl_s=ttl)
    with pytest.raises(agent_policy.PolicyError, match="approval_ttl_s"):
        agent_policy._parse_action("propose_build_plan", record)


def test_proposal_records_subject_but_never_dispatches():
    cid = propose()
    record = agent_gate.read_pending(cid)
    assert record["args"] == {"plan": create_plan()}
    assert record["proposer_subject"] == SUBJECT
    assert record["granted"] is False
    ok, _, reason = agent_gate.grant_approval(cid, by="someone-else")
    assert not ok and reason == "plan_approver_mismatch"
    assert not agent_gate.read_pending(cid)["granted"]
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    assert "consumed_at" not in agent_gate.read_pending(cid)
    assert not agent_gate.grants_file().exists()
    action = agent_policy.load_policy().actions["propose_build_plan"]
    assert action.dispatch == {"kind": "none", "routes": []}
    assert (action.policy, action.required_capability, action.rung) == ("always-confirm", "build", 5)


def test_proposal_refuses_invalid_plan_without_jsonschema(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "jsonschema", None)
    result = call("propose_build_plan", {"plan": dict(create_plan(), target="desktop")})
    assert result["decision"] == "deny" and result["reason"] == "plan_invalid_field:target"
    assert not agent_gate.list_pending()


def test_revision_cannot_request_approval_for_a_different_name():
    plan = dict(create_plan(), change_kind="revise", target_tool_name="existing-tool")
    result = call("propose_build_plan", {"plan": plan})
    assert result["decision"] == "deny" and result["reason"] == "plan_invalid_field:tool_name"
    assert not agent_gate.list_pending()


@pytest.mark.parametrize("cid", ["", "existing"])
def test_proposal_never_accepts_confirmation_id(cid):
    result = call("propose_build_plan", {"plan": create_plan(), "confirmation_id": cid})
    assert result["reason"] == "plan_confirmation_id_not_allowed"
    assert not agent_gate.list_pending()


@pytest.mark.parametrize("minutes,expected", [(20, "allow"), (31, "plan_expired")])
def test_plan_lifetime_starts_at_proposal(monkeypatch, minutes, expected):
    start = agent_gate._now().replace(microsecond=0)
    monkeypatch.setattr(agent_gate, "_now", lambda: start)
    cid = propose()
    assert agent_gate.session_card_ttl_s(TENANT, cid, 600) == 1800
    assert agent_gate.session_card_ttl_s(TENANT, "legacy-card", 600) == 600
    monkeypatch.setattr(agent_gate, "_now", lambda: start + timedelta(minutes=20))
    assert agent_gate.session_card_ttl_s(TENANT, cid, 600) == 600
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    monkeypatch.setattr(agent_gate, "_now", lambda: start + timedelta(minutes=minutes))
    result = redeem(cid)
    if expected == "allow":
        assert result["decision"] == "allow"
    else:
        assert result["decision"] == "deny" and result["reason"] == expected


@pytest.mark.parametrize("context,reason", [
    ({"session": "other-session"}, "plan_session_mismatch"),
    ({"tenant": "other-tenant"}, "plan_not_approved"),
    ({"subject": "other-user"}, "plan_subject_mismatch"),
    ({"subject": None}, "plan_subject_mismatch"),
])
def test_foreign_redemption_does_not_spend_the_plan(context, reason):
    cid = approve()
    result = redeem(cid, **context)
    assert result["decision"] == "deny" and result["reason"] == reason
    assert "consumed_at" not in agent_gate.read_pending(cid)


def test_author_requires_an_approved_plan_even_with_an_ordinary_confirmation():
    cid = propose()
    missing = call("author_tool", {"description": "model", "confirmation_id": cid})
    assert missing["reason"] == "plan_required"
    assert redeem("absent")["reason"] == "plan_not_approved"
    assert redeem(cid)["reason"] == "plan_not_approved"
    assert agent_gate.deny_approval(cid, by=SUBJECT)[0]
    assert redeem(cid)["reason"] == "plan_not_approved"


def test_plan_approval_allows_one_build_and_the_next_requires_a_new_plan():
    first_id = approve(turn="first-proposal")
    first = redeem(first_id, turn="first-build")
    assert (first["decision"], first["reason"]) == ("allow", "allow_via_approval")

    second = call("author_tool", {"description": "model"}, turn="second-build")
    assert (second["decision"], second["reason"]) == ("deny", "plan_required")
    replay = redeem(first_id, turn="second-build")
    assert (replay["decision"], replay["reason"]) == ("deny", "plan_consumed")

    second_id = propose(turn="second-proposal")
    assert second_id != first_id
    assert redeem(second_id, turn="second-build")["reason"] == "plan_not_approved"
    assert agent_gate.grant_approval(second_id, by=SUBJECT)[0]
    second = redeem(second_id, turn="second-build")
    assert (second["decision"], second["reason"]) == ("allow", "allow_via_approval")
    assert not agent_gate.grants_file().exists()


def test_concurrent_redemptions_authorize_once_without_a_grant_or_second_card():
    cid = approve(turn="proposal-turn")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: redeem(cid), range(2)))
    assert sorted(r["decision"] for r in results) == ["allow", "deny"]
    assert {r["reason"] for r in results} == {"allow_via_approval", "plan_consumed"}
    assert agent_gate.read_pending(cid)["consumed_turn_id"] == TURN
    assert not agent_gate.grants_file().exists()
    assert not agent_gate.list_pending()
    assert len(list(agent_gate.approvals_dir().glob("*.json"))) == 1


@pytest.fixture
def drawing_plan_gate(monkeypatch):
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "test-secret")
    sessions = agent_router.session_store
    monkeypatch.setattr(sessions, "turn_started_data", lambda *_: {})
    monkeypatch.setattr(sessions, "active_turn_tier", lambda *_: "hosted_pro")
    monkeypatch.setattr(sessions, "active_turn_subject", lambda *_: SUBJECT)

    def gate(plan, session, *, action="propose_build_plan", args=None):
        monkeypatch.setattr(sessions, "get_session", lambda _: session)
        request = agent_router.GateRequest(
            tenant_id=TENANT, session_id="loop-session", turn_id="loop-proposal-turn",
            authority_session_id=(session.get("session_id", SESSION) if session else SESSION),
            authority_turn_id="app-proposal-turn",
            action=action, args={"plan": plan} if args is None else args,
        )
        return agent_router.internal_gate(request, x_dispatch_secret="test-secret")

    return gate


@pytest.mark.parametrize("drawing_id", ["rooftop_demo", "rooftop-demo", "demo"])
def test_branch_plan_on_the_sample_drawing_is_refused(drawing_plan_gate, drawing_id):
    result = drawing_plan_gate(
        dict(create_plan(), target="branch"), {"tenant_id": TENANT, "drawing_id": drawing_id},
    )
    assert result["decision"] == "deny"
    assert result["reason"] == agent_router.SAMPLE_DRAWING_BRANCH_REFUSAL
    assert agent_gate.list_pending() == []


def test_studio_plan_on_the_sample_drawing_is_allowed(drawing_plan_gate):
    result = drawing_plan_gate(create_plan(), {"tenant_id": TENANT, "drawing_id": "demo"})
    assert result["decision"] == "awaiting_approval"


def test_branch_plan_on_a_user_drawing_is_allowed(drawing_plan_gate):
    provision_drawing(TENANT, "d-3f2a9c")
    result = drawing_plan_gate(
        dict(create_plan(), target="branch"), {"tenant_id": TENANT, "drawing_id": "d-3f2a9c"},
    )
    assert result["decision"] == "awaiting_approval"


def test_branch_plan_without_a_session_keeps_the_legacy_gate(drawing_plan_gate):
    result = drawing_plan_gate(dict(create_plan(), target="branch"), None)
    assert result["decision"] == "awaiting_approval"


def test_branch_plan_with_a_session_missing_its_drawing_is_refused(drawing_plan_gate):
    result = drawing_plan_gate(dict(create_plan(), target="branch"), {"tenant_id": TENANT})
    assert result.status_code == 404
    assert json.loads(result.body)["error"]["error_code"] == "session_not_found"
    assert not agent_gate.list_pending()


@pytest.mark.parametrize("owner", ["tenant-b", None])
@pytest.mark.parametrize("action", ["propose_build_plan", "author_tool"])
def test_internal_gate_refuses_legacy_unreadable_drawing(drawing_plan_gate, owner, action):
    sessions = agent_router.session_store
    drawing = str(uuid4())
    if owner is not None:
        provision_drawing(owner, drawing)
    session = sessions.get_or_create_session(TENANT, drawing)
    cid = approve(session=session["session_id"])
    before = sessions.recent_events(session["session_id"], 100)
    result = drawing_plan_gate(
        create_plan(), session, action=action,
        args={"plan": create_plan()} if action == "propose_build_plan" else {
            "plan_confirmation_id": cid, "mode": "build",
        },
    )
    assert result.status_code == 404
    assert json.loads(result.body)["error"]["error_code"] == "session_not_found"
    assert sessions.recent_events(session["session_id"], 100) == before
    assert "consumed_at" not in agent_gate.read_pending(cid)
    assert len(agent_gate.list_pending()) == 0
    assert not agent_gate.grants_file().exists()


def _plan_card(drawing):
    sessions = agent_router.session_store
    session = sessions.get_or_create_session(TENANT, drawing)
    cid = propose(session=session["session_id"])
    sessions.create_approval(
        cid, session["session_id"], TENANT, TURN, tool=None, params=None,
        capability=None, rationale=None, kind="propose_build_plan", payload=None, ttl_s=1800,
    )
    return session, cid


@pytest.mark.parametrize("drawing_id", [None, "rooftop_demo", "rooftop-demo", "demo"])
def test_readable_drawing_plan_decision_and_build_gate(drawing_plan_gate, drawing_id):
    drawing = drawing_id or str(uuid4())
    if drawing_id is None:
        provision_drawing(TENANT, drawing)
    session, cid = _plan_card(drawing)
    result = agent_router.decide_approval(
        cid, agent_router.ApprovalDecisionRequest(approved=True),
        tenant=deps.TenantContext(TENANT, subject=SUBJECT),
    )
    assert result["approved"] is True
    result = drawing_plan_gate(create_plan(), session, action="author_tool", args={
        "plan_confirmation_id": cid, "mode": "build",
    })
    assert result["decision"] == "allow"


@pytest.mark.parametrize("owner", ["tenant-b", None])
@pytest.mark.parametrize("gate_record", [True, False])
def test_unreadable_plan_decision_changes_neither_store(owner, gate_record, monkeypatch):
    drawing = str(uuid4())
    if owner is not None:
        provision_drawing(owner, drawing)
    session, cid = _plan_card(drawing)
    sessions = agent_router.session_store
    before = sessions.recent_events(session["session_id"], 100)
    pending_before = agent_gate.read_pending(cid)
    with monkeypatch.context() as gate_read:
        if not gate_record:
            gate_read.setattr(agent_gate, "read_pending_strict", lambda _: (None, "absent"))
        result = agent_router.decide_approval(
            cid, agent_router.ApprovalDecisionRequest(approved=True),
            tenant=deps.TenantContext(TENANT, subject=SUBJECT),
        )
    assert result.status_code == 404
    assert json.loads(result.body)["error"]["error_code"] == "BAD_PARAMS"
    assert not sessions.get_approval(cid)["decided"]
    assert agent_gate.read_pending(cid) == pending_before
    assert sessions.recent_events(session["session_id"], 100) == before
    assert not agent_gate.grants_file().exists()


@pytest.mark.parametrize("session_tenant", [None, "tenant-b"])
@pytest.mark.parametrize("approved", [True, False])
def test_unavailable_plan_session_keeps_existing_not_found(monkeypatch, session_tenant, approved):
    session, cid = _plan_card(str(uuid4()))
    sessions = agent_router.session_store
    before = sessions.recent_events(session["session_id"], 100)
    pending_before = agent_gate.read_pending(cid)
    unavailable = None if session_tenant is None else dict(session, tenant_id=session_tenant)
    monkeypatch.setattr(sessions, "get_session", lambda _: unavailable)
    monkeypatch.setattr(agent_router.drawing_access, "standalone_drawing_readable",
                        lambda *_: pytest.fail("drawing lookup on unavailable session"))
    result = agent_router.decide_approval(
        cid, agent_router.ApprovalDecisionRequest(approved=approved),
        tenant=deps.TenantContext(TENANT, subject=SUBJECT),
    )
    assert result.status_code == 404
    assert json.loads(result.body)["error"]["error_code"] == "BAD_PARAMS"
    assert not sessions.get_approval(cid)["decided"]
    assert agent_gate.read_pending(cid) == pending_before
    assert sessions.recent_events(session["session_id"], 100) == before
    assert not agent_gate.grants_file().exists()


def test_project_plan_decision_keeps_project_authorization(monkeypatch):
    session, cid = _plan_card(str(uuid4()))
    project_session = dict(session, org_id=TENANT, project_id=str(uuid4()))
    accesses = []

    def project_access(row, tenant, *, write):
        accesses.append((row["session_id"], str(tenant), write))
        return project_session

    monkeypatch.setattr(agent_router.platform_link, "require_project_session_access", project_access)
    monkeypatch.setattr(agent_router.drawing_access, "standalone_drawing_readable",
                        lambda *_: pytest.fail("standalone lookup on project plan"))
    result = agent_router.decide_approval(
        cid, agent_router.ApprovalDecisionRequest(approved=True),
        tenant=deps.TenantContext(TENANT, subject=SUBJECT),
    )
    assert result["approved"] is True
    assert accesses == [(session["session_id"], TENANT, True)]


def test_sample_drawing_plan_refusal_never_raises():
    branch_args = {"plan": {"target": "branch"}}
    sample = {"drawing_id": "rooftop_demo"}
    for action, args, session in [
        ("propose_build_plan", None, sample),
        ("propose_build_plan", {}, sample),
        ("propose_build_plan", {"plan": "x"}, sample),
        ("propose_build_plan", {"plan": {}}, sample),
        ("propose_build_plan", branch_args, None),
        ("propose_build_plan", branch_args, "x"),
        ("propose_build_plan", branch_args, {"drawing_id": 7}),
        ("author_tool", branch_args, sample),
    ]:
        assert agent_router.sample_drawing_plan_refusal(action, args, session) is None
    assert agent_router.sample_drawing_plan_refusal(
        "propose_build_plan", branch_args, sample,
    ) == agent_router.SAMPLE_DRAWING_BRANCH_REFUSAL


def test_sample_drawing_plan_refusal_skips_a_project_bound_turn():
    branch_args = {"plan": {"target": "branch"}}
    sample = {"drawing_id": "rooftop_demo"}
    assert agent_router.sample_drawing_plan_refusal(
        "propose_build_plan", branch_args, sample, project_bound=True,
    ) is None
    assert agent_router.sample_drawing_plan_refusal(
        "propose_build_plan", branch_args, sample, project_bound=False,
    ) == agent_router.SAMPLE_DRAWING_BRANCH_REFUSAL


PROJECT_BINDING = {
    "schema": "leaf.project-execution-context.v1",
    "organization_id": "11111111-1111-4111-8111-111111111111",
    "project_id": "22222222-2222-4222-8222-222222222222",
    "drawing_id": "33333333-3333-4333-8333-333333333333",
    "input_version_id": "44444444-4444-4444-8444-444444444444",
    "intake_sha256": "a" * 64,
}
PROJECT_SESSION = {
    "tenant_id": TENANT, "org_id": TENANT,
    "project_id": PROJECT_BINDING["project_id"], "drawing_id": "rooftop_demo",
}


@pytest.fixture
def project_plan_gate(drawing_plan_gate, monkeypatch):
    monkeypatch.setattr(agent_router.drawing_access, "standalone_drawing_readable",
                        lambda *_: pytest.fail("standalone lookup on project gate"))
    monkeypatch.setattr(agent_router.platform_link, "require_project_session_access",
                        lambda *_a, **_kw: TENANT)
    sessions = agent_router.session_store

    def gate(turn_started_data):
        monkeypatch.setattr(sessions, "turn_started_data", turn_started_data)
        return drawing_plan_gate(dict(create_plan(), target="branch"), dict(PROJECT_SESSION))

    return gate


def test_branch_plan_in_a_project_bound_turn_is_allowed(project_plan_gate):
    seen = []

    def started(*ids):
        seen.append(ids)
        return {"project_execution_context": dict(PROJECT_BINDING)}

    result = project_plan_gate(started)
    assert result["decision"] == "awaiting_approval"
    assert seen == [(SESSION, "app-proposal-turn", TENANT)]


def _binding_read_fails(*_a):
    raise ValueError("ambiguous turn_started events")


@pytest.mark.parametrize("started", [
    _binding_read_fails,
    lambda *_a: None,
    lambda *_a: {},
    lambda *_a: {"project_execution_context": {"schema": "bogus"}},
])
def test_branch_plan_without_a_valid_project_binding_is_still_refused(project_plan_gate, started):
    result = project_plan_gate(started)
    assert result["decision"] == "deny"
    assert result["reason"] == agent_router.SAMPLE_DRAWING_BRANCH_REFUSAL
    assert agent_gate.list_pending() == []


def test_plan_registers_the_app_authority_tuple(monkeypatch):
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "test-secret")
    sessions = agent_router.session_store
    monkeypatch.setattr(sessions, "get_session", lambda _: {"tenant_id": TENANT, "drawing_id": "demo"})
    monkeypatch.setattr(sessions, "turn_started_data", lambda *_: {})
    monkeypatch.setattr(sessions, "active_turn_tier", lambda *_: "hosted_pro")
    monkeypatch.setattr(sessions, "active_turn_subject", lambda *_: SUBJECT)

    def gate(action, args, app_turn, harness_turn):
        request = agent_router.GateRequest(
            tenant_id=TENANT, session_id="loop-session", turn_id=harness_turn,
            authority_session_id=SESSION, authority_turn_id=app_turn, action=action, args=args,
        )
        return agent_router.internal_gate(request, x_dispatch_secret="test-secret")

    proposal = gate("propose_build_plan", {"plan": create_plan()}, "app-proposal-turn", "loop-proposal-turn")
    cid = proposal["confirmation_id"]
    assert agent_gate.read_pending(cid)["turn_id"] == "app-proposal-turn"
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    result = gate("author_tool", {"description": "model", "plan_confirmation_id": cid}, TURN, "loop-build-turn")
    assert result["decision"] == "allow"
    assert agent_gate.consumed_build_plan(TENANT, SESSION, TURN, SUBJECT)["confirmation_id"] == cid
    assert agent_gate.consumed_build_plan(TENANT, SESSION, "loop-build-turn", SUBJECT) is None



def test_plan_bound_build_takes_the_harness_binding_without_a_description(monkeypatch):
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "test-secret")
    sessions = agent_router.session_store
    monkeypatch.setattr(sessions, "get_session", lambda _: {"tenant_id": TENANT, "drawing_id": "demo"})
    monkeypatch.setattr(sessions, "turn_started_data", lambda *_: {})
    monkeypatch.setattr(sessions, "active_turn_tier", lambda *_: "hosted_pro")
    monkeypatch.setattr(sessions, "active_turn_subject", lambda *_: SUBJECT)

    def gate(action, args, app_turn, harness_turn):
        request = agent_router.GateRequest(
            tenant_id=TENANT, session_id="loop-session", turn_id=harness_turn,
            authority_session_id=SESSION, authority_turn_id=app_turn, action=action, args=args,
        )
        return agent_router.internal_gate(request, x_dispatch_secret="test-secret")

    proposal = gate("propose_build_plan", {"plan": create_plan()}, "app-proposal-turn", "loop-proposal-turn")
    cid = proposal["confirmation_id"]
    assert agent_gate.read_pending(cid)["turn_id"] == "app-proposal-turn"
    assert agent_gate.grant_approval(cid, by=SUBJECT)[0]
    result = gate("author_tool", {"plan_confirmation_id": cid, "mode": "build"}, TURN, "loop-build-turn")
    assert result["decision"] == "allow"
    assert agent_gate.consumed_build_plan(TENANT, SESSION, TURN, SUBJECT)["confirmation_id"] == cid
    assert agent_gate.consumed_build_plan(TENANT, SESSION, "loop-build-turn", SUBJECT) is None

def test_foreign_approver_cannot_mark_the_session_card_approved(monkeypatch):
    sessions = agent_router.session_store
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "legacy")
    session = sessions.get_or_create_session(TENANT, str(uuid4()))
    provision_drawing(TENANT, session["drawing_id"])
    session_id = session["session_id"]
    cid = propose(session=session_id)
    sessions.create_approval(cid, session_id, TENANT, TURN, tool=None, params=None,
                             capability=None, rationale=None, kind="propose_build_plan",
                             payload=None, ttl_s=1800)
    response = agent_router.decide_approval(
        cid, agent_router.ApprovalDecisionRequest(approved=True),
        tenant=deps.TenantContext(TENANT, subject="someone-else"),
    )
    assert response.status_code == 403
    assert b"plan_approver_mismatch" in response.body
    assert not sessions.get_approval(cid)["decided"]
    assert not agent_gate.read_pending(cid)["granted"]


def test_postgres_audit_failure_rolls_back_plan_consumption_and_rate_charge(monkeypatch):
    plan = dict(create_plan(), inputs=[field(type="number", default=-0.0)])
    normalized = dict(plan, inputs=[field(type="number", default=0.0)])
    row = dict(_database_row(granted=True), tenant_id=TENANT, session_id=SESSION,
               action="propose_build_plan", args={"plan": normalized}, proposed_plan=plan,
               args_hash=agent_gate.canonical_args_hash({"plan": plan}),
               proposer_subject=SUBJECT, decided_by=SUBJECT)
    db = _AtomicDatabase(row)
    monkeypatch.setenv("LEAF_AGENT_STORE", "postgres")
    monkeypatch.setattr(agent_pg_store, "_load_platform", lambda: (db, None))
    monkeypatch.setattr(agent_pg_store, "_counter_store", _AtomicCounter(db))
    monkeypatch.setattr(agent_pg_store, "kill_switch_details", lambda: {"active": False})
    monkeypatch.setattr(agent_pg_store, "tenant_state",
                        lambda _: {"agent_disabled": False, "overlay": {}, "revision": 1})

    def audit_fails(conn, event):
        assert event["kind"] == "allowed"
        assert db.row["consumed_at"] is not None and db.counter == 1
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(agent_pg_store, "_append_audit_in_transaction", audit_fails)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        redeem(row["confirmation_id"])
    assert db.rolled_back and db.counter == 0 and db.row["consumed_at"] is None
    assert not db.grants


def test_authoring_supersedes_plan_first_only_for_the_plan_flow(monkeypatch):
    monkeypatch.setattr(agent_gate, "_plan_first_session", lambda *_: True)
    assert call("read_platform_state", {"what": "capabilities"})["decision"] == "allow"
    assert call("request_publication", {"change_set_id": str(uuid4())})["decision"] == "allow"
    assert redeem(approve())["decision"] == "allow"


def test_disabled_tenant_keeps_legacy_gate(monkeypatch):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "internal")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_INTERNAL_TENANTS", "other-tenant")
    assert call("propose_build_plan", {"plan": create_plan()})["reason"] == "unknown_action"
    assert call("author_tool", {"description": "model"})["decision"] == "awaiting_approval"


@pytest.fixture
def author_api(tmp_path, monkeypatch):
    store = SQLiteCustomizationStore(tmp_path / "changes.db")
    service, tenant = _admission_service(store, monkeypatch)
    drawing = str(uuid4())
    provision_drawing(TENANT, drawing)
    sessions = agent_router.session_store
    session = dict(sessions.get_or_create_session(TENANT, drawing), session_id=SESSION)
    real_get = sessions.get_session
    monkeypatch.setattr(sessions, "get_session", lambda sid: session if sid == SESSION else real_get(sid))
    monkeypatch.setattr(author.CustomizationService, "configured", lambda: service)
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(deps, "active_stage_author_subject",
                        lambda tid, sid, turn: SUBJECT if (tid, sid, turn) == (TENANT, SESSION, TURN) else None)
    charges = []
    monkeypatch.setattr(author_quota, "enforce", lambda *_, idempotency_key: charges.append(idempotency_key))
    app = FastAPI()
    app.include_router(author.router)
    app.dependency_overrides[deps.require_tenant] = lambda: tenant
    with TestClient(app) as client:
        def post(*, key="request", **body):
            return client.post("/api/author", json={"description": "model input", **body}, headers={
                "Idempotency-Key": key, "X-Authority-Session-Id": SESSION, "X-Authority-Turn-Id": TURN,
            })
        yield post, store, charges


def test_route_refuses_an_unspent_plan(author_api):
    post, _, charges = author_api
    cid = approve()
    response = post(plan_confirmation_id=cid)
    assert response.status_code == 409 and response.json()["reason_code"] == "plan_required"
    assert not charges


def test_two_plans_consumed_in_one_turn_require_the_exact_id(author_api):
    post, store, charges = author_api
    plans = [create_plan(), dict(create_plan(), tool_name="other-tool")]
    ids = [approve(plan) for plan in plans]
    for cid in ids:
        assert redeem(cid)["decision"] == "allow"
    for body in ({}, {"plan_confirmation_id": "absent"}):
        response = post(**body)
        assert response.status_code == 409 and response.json()["reason_code"] == "plan_required"
    assert not charges
    for cid, plan in zip(ids, plans):
        response = post(key=cid, plan_confirmation_id=cid)
        assert response.status_code == 202, response.text
        row = store.get_change_set(tenant_id=TENANT, change_set_id=response.json()["change_set_id"])
        assert row.plan_confirmation_id == cid and json.loads(row.plan_json) == plan
        assert charges[-1] == row.change_set_id
    assert len(charges) == 2


@pytest.mark.parametrize("tenant,session,turn,subject", [
    ("other-tenant", SESSION, TURN, SUBJECT), (TENANT, "other-session", TURN, SUBJECT),
    (TENANT, SESSION, "other-turn", SUBJECT), (TENANT, SESSION, TURN, "other-subject"),
])
def test_exact_plan_id_still_requires_the_redeeming_authority(tenant, session, turn, subject):
    cid = approve()
    assert redeem(cid)["decision"] == "allow"
    assert agent_gate.consumed_build_plan(tenant, session, turn, subject, cid) is None


@pytest.mark.parametrize("body", [
    {"target_tool_name": "leaf-morph", "target": "branch"},
    {"target_tool_name": "leaf-morph"}, {"target": "branch"},
])
def test_model_cannot_retarget_the_approved_build(author_api, body):
    post, _, charges = author_api
    assert redeem(approve())["decision"] == "allow"
    response = post(**body)
    assert response.status_code == 422 and response.json()["reason_code"] == "plan_binding_mismatch"
    assert not charges


def test_route_reserves_rendered_plan_once_even_over_body_description_limit(author_api):
    post, store, charges = author_api
    plan = dict(maximal(), tool_name="leaf-morph", target_tool_name="leaf-morph")
    cid = approve(plan)
    assert redeem(cid)["decision"] == "allow"
    assert not charges
    response = post()
    assert response.status_code == 202, response.text
    change_id = response.json()["change_set_id"]
    row = store.get_change_set(tenant_id=TENANT, change_set_id=change_id)
    assert row.request_description == build_plan.render_description(plan)
    assert len(row.request_description) > author.MAX_AUTHOR_DESCRIPTION
    assert json.loads(row.plan_json) == plan
    assert row.plan_digest == build_plan.plan_digest(plan)
    assert row.plan_confirmation_id == cid
    assert (row.change_kind, row.target_tool_name) == ("revise", "leaf-morph")
    assert post().json()["change_set_id"] == change_id
    assert post(key="another-request").status_code == 409
    assert charges == [change_id]


def test_branch_stage_request_uses_approved_name_target_and_description(author_api, monkeypatch):
    import requests
    post, store, charges = author_api
    plan = dict(create_plan(), target="branch")
    assert redeem(approve(plan))["decision"] == "allow"
    response = post(target="studio")
    assert response.status_code == 422 and response.json()["reason_code"] == "plan_binding_mismatch"
    job = post().json()
    change = store.get_change_set(tenant_id=TENANT, change_set_id=job["change_set_id"])
    assert change.tool_target == "branch" and change.change_kind == "create"
    bodies = []

    def stage(url, *, json, **kwargs):
        assert url.endswith("/author/stage")
        bodies.append(json)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})

    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness", "secret"))
    monkeypatch.setattr(requests, "post", stage)
    author.CustomizationService.configured()._harness_stage(TENANT, change.request_description, change)
    assert len(bodies) == 1 and charges == [change.change_set_id]
    assert bodies[0]["description"] == build_plan.render_description(plan)
    assert (bodies[0]["toolName"], bodies[0]["target"]) == ("spiral-panels", "branch")
    assert "targetToolName" not in bodies[0]


@pytest.mark.parametrize("prior", ["missing", "not_failed", "other_tenant", "other_plan", "matching"])
def test_retry_requires_failed_same_tenant_same_digest(author_api, prior):
    post, store, charges = author_api
    original_id = str(uuid4())
    if prior != "missing":
        plan = create_plan()
        if prior == "other_plan":
            plan["tool_name"] = "different-tool"
        digest = build_plan.plan_digest(plan)
        tenant = "other-tenant" if prior == "other_tenant" else TENANT
        row, _ = store.reserve_stage(
            change_set_id=original_id, tenant_id=tenant, idempotency_key="prior",
            author_subject=SUBJECT, base_commit="a" * 40, desired_platform_release="rel",
            workspace_contract_digest="b" * 64, request_description=build_plan.render_description(plan),
            request_fingerprint="c" * 64, plan_confirmation_id="old",
            plan_digest=digest,
            plan_json=build_plan.canonical_bytes(plan).decode(),
        )
        if prior != "not_failed":
            store.transition(tenant_id=tenant, change_set_id=original_id, next_state=ChangeState.FAILED,
                             expected_version=row.version, idempotency_key="fail", expected_state=ChangeState.CREATED)
    assert redeem(approve(), retry=original_id)["decision"] == "allow"
    response = post()
    if prior == "matching":
        assert response.status_code == 202, response.text
        assert charges == [response.json()["change_set_id"]]
    else:
        assert response.status_code == 409 and response.json()["reason_code"] == "retry_target_invalid"
        assert not charges


def test_branch_plan_with_a_pick_input_reaches_the_author_description():
    from test_build_plan import pick
    plan = dict(create_plan(), target="branch", inputs=[pick()])
    cid = propose(plan)
    assert agent_gate.read_pending(cid)["args"] == {"plan": plan}
    assert 'handle (pick in drawing, prompt "Pick a closed polyline", dxf LWPOLYLINE, closed true)' in (
        build_plan.render_description(plan))


def test_studio_plan_with_a_pick_input_is_refused():
    from test_build_plan import pick
    result = call("propose_build_plan", {"plan": dict(create_plan(), inputs=[pick()])})
    assert result["decision"] == "deny" and result["reason"] == "plan_invalid_field:inputs"
    assert not agent_gate.list_pending()
