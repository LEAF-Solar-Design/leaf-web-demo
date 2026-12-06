import json
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_gate
import author_quota
import context_packet
import customization_service
import customization_stage_grants as grants
import deps
import session_policy
import turn_runner
from _drawing_provision import drawing_store as drawing_env  # noqa: F401 - shared fixture
from customization_flags import plan_mode_enabled as _plan_mode_enabled
from customization_store import SQLiteCustomizationStore
from routers import agent as agent_router, author
from test_agent_gate import FULL_CAPS, agent_env  # noqa: F401 - shared fixture
from test_agent_gate_build_plan import create_plan
from test_customization_async_stage import _admission_service
from test_customization_stage_grants import lane, queue  # noqa: F401 - shared fixture
from test_sessions_router import (  # noqa: F401 - shared router and harness fixtures
    _h, _new_session, _wait_terminal, client, stub, wired,
)


TENANT = "tenant-a"
SESSION = "app-session"
TURN = "app-turn"
SUBJECT = "auth0|author"
DESCRIPTION = "Build a report tool"


@pytest.fixture(autouse=True)
def plan_settings(agent_env, monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "legacy")
    monkeypatch.setenv("LEAF_SESSION_ANNEX_STORE", "legacy")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    monkeypatch.setattr(session_policy, "DB_PATH", tmp_path / "policies.db")
    monkeypatch.setattr(session_policy, "_conn", None)
    yield
    if session_policy._conn is not None:
        session_policy._conn.close()


def gate(action, args, choice):
    return agent_gate.gate(
        TENANT, "harness-session", "harness-turn", action, args, FULL_CAPS,
        subject=SUBJECT, policy_session_id=SESSION, authority_turn_id=TURN, plan_mode=choice,
    )


@pytest.mark.parametrize("rollout,choice,requires_plan", [
    ("all", False, False), ("all", None, True), ("all", True, True),
    ("off", False, False), ("off", None, False), ("off", True, False),
])
def test_author_gate_plan_requirement(monkeypatch, rollout, choice, requires_plan):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", rollout)
    args = {"description": DESCRIPTION}
    result = gate("author_tool", args, choice)
    if requires_plan:
        assert (result["decision"], result["reason"]) == ("deny", "plan_required")
    else:
        assert result["decision"] == "awaiting_approval", result
        confirmation_id = result["confirmation_id"]
        assert agent_gate.grant_approval(confirmation_id, by=SUBJECT)[0]
        result = gate("author_tool", dict(args, confirmation_id=confirmation_id), choice)
        assert result["decision"] == "allow", result


def test_plan_off_author_requires_a_single_use_approval_for_each_build():
    args = {"description": DESCRIPTION}
    first_id = None
    for _ in range(2):
        pending = gate("author_tool", args, False)
        assert pending["decision"] == "awaiting_approval"
        assert pending["policy"] == "always-confirm"
        cid = pending["confirmation_id"]
        assert cid and cid != first_id
        assert agent_gate.grant_approval(cid, by=SUBJECT)[0]

        approved_args = dict(args, confirmation_id=cid)
        resumed = gate("author_tool", approved_args, False)
        assert (resumed["decision"], resumed["reason"]) == ("allow", "allow_via_approval")
        replay = gate("author_tool", approved_args, False)
        assert (replay["decision"], replay["reason"]) == ("deny", "approval_consumed")
        first_id = cid

    assert not agent_gate.grants_file().exists()


def test_stored_plan_first_wins_over_off():
    session_policy.set_policy(SESSION, TENANT, "plan_first")
    result = gate("author_tool", {"description": DESCRIPTION}, False)
    assert (result["decision"], result["reason"]) == ("deny", "plan_required")


def test_plan_proposal_stays_available_with_toggle_off():
    result = gate("propose_build_plan", {"plan": create_plan()}, False)
    assert result["decision"] == "awaiting_approval", result


def test_plan_only_arguments_are_rejected_with_toggle_off():
    args = {"description": DESCRIPTION, "plan_confirmation_id": str(uuid4())}
    result = gate("author_tool", args, False)
    assert result["decision"] == "deny"
    assert result["reason"].startswith("invalid_args:")


@pytest.mark.parametrize("recorded_choice", [False, None])
def test_gate_route_reads_app_turn_choice(monkeypatch, recorded_choice):
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "test-secret")
    sessions = agent_router.session_store
    monkeypatch.setattr(sessions, "get_session", lambda _: {"tenant_id": TENANT})
    monkeypatch.setattr(agent_router.drawing_access, "standalone_drawing_readable", lambda *_: True)
    monkeypatch.setattr(sessions, "active_turn_tier", lambda *_: "hosted_pro")
    monkeypatch.setattr(sessions, "active_turn_subject", lambda *_: SUBJECT)
    reads = []

    def turn_started(*ids):
        reads.append(ids)
        return {} if recorded_choice is None else {"plan_mode": recorded_choice}

    monkeypatch.setattr(sessions, "turn_started_data", turn_started)
    req = agent_router.GateRequest.model_validate(dict(
        tenant_id=TENANT, session_id="harness-session", turn_id="harness-turn",
        authority_session_id=SESSION, authority_turn_id=TURN,
        action="author_tool", args={"description": DESCRIPTION},
        plan_mode=False,
    ))
    result = agent_router.internal_gate(req, x_dispatch_secret="test-secret")
    assert reads == [(SESSION, TURN, TENANT)]
    if recorded_choice is False:
        assert result["decision"] == "awaiting_approval", result
    else:
        assert (result["decision"], result["reason"]) == ("deny", "plan_required")


def test_author_confirmation_resume_keeps_plan_off(client, wired, monkeypatch):
    monkeypatch.delenv("LEAF_AUTH_LIVE", raising=False)
    monkeypatch.setattr(context_packet, "_visible_tools", lambda *_: [])
    monkeypatch.setattr(context_packet, "_active_jobs", lambda *_: [])
    monkeypatch.setattr(context_packet, "_grant_status", lambda *a, **k: {"kind": "missing"})
    _, state = wired
    session = _new_session()
    sid = session["session_id"]
    path = f"/api/sessions/{sid}/messages"
    headers = _h(TENANT)
    response = client.post(path, json={"text": DESCRIPTION, "plan_mode": False}, headers=headers)
    assert response.status_code == 202, response.text
    _wait_terminal(sid)

    proposal_turn = state.bodies[0]["turn_id"]
    sessions = agent_router.session_store
    cid = str(uuid4())
    sessions.create_approval(
        cid, sid, TENANT, proposal_turn, tool=None, params=None, capability=None,
        rationale=None, kind="author_tool", payload=None, ttl_s=300,
    )
    sessions.decide_approval(cid, True, by=TENANT)
    response = client.post(path, json={"confirm": {"confirmationId": cid, "approved": True}}, headers=headers)
    assert response.status_code == 202, response.text
    _wait_terminal(sid, n=2)
    resumed = state.bodies[1]
    assert resumed["context_packet"]["inline_authoring"]["plan_mode"] is False
    assert sessions.turn_started_data(sid, resumed["turn_id"], TENANT)["plan_mode"] is False


@pytest.mark.parametrize("choice,policy,expects_plan", [
    (False, "confirm_all", False), (None, "confirm_all", True),
    (True, "confirm_all", True), (False, "plan_first", True),
])
def test_author_route_uses_app_turn_choice(monkeypatch, choice, policy, expects_plan):
    session_policy.set_policy(SESSION, TENANT, policy)
    monkeypatch.setattr(
        agent_router.session_store, "turn_started_data",
        lambda *_: {} if choice is None else {"plan_mode": choice},
    )
    tenant = deps.TenantContext(TENANT, tier="hosted_pro", subject=SUBJECT)
    monkeypatch.setattr(deps, "stage_author_identity", lambda *_: tenant)
    monkeypatch.setattr(author, "_customization_gate", lambda *_: None)

    class StageService:
        def stage(self, **kwargs):
            return kwargs

    monkeypatch.setattr(author.CustomizationService, "configured", StageService)
    result = author.author(
        author.AuthorRequest(description=DESCRIPTION), tenant=tenant, idempotency_key="test",
        authority_session_id=SESSION, authority_turn_id=TURN,
    )
    assert result["description"] == DESCRIPTION
    assert ("plan_confirmation_id" in result) is expects_plan


@pytest.mark.parametrize("choice,policy,body,expected_status", [
    pytest.param(False, "confirm_all", {}, 202, id="recorded-off"),
    pytest.param(None, "confirm_all", {}, 409, id="no-choice"),
    pytest.param(True, "confirm_all", {}, 409, id="recorded-on"),
    pytest.param(False, "plan_first", {}, 409, id="plan-first"),
    pytest.param(None, "confirm_all", {"plan_mode": False}, 409, id="forged-off"),
])
def test_stage_reserve_uses_recorded_plan_choice(
    monkeypatch, tmp_path, choice, policy, body, expected_status,
):
    store = SQLiteCustomizationStore(tmp_path / "changes.db")
    service, tenant = _admission_service(store, monkeypatch)
    monkeypatch.setattr(author.CustomizationService, "configured", lambda: service)
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setenv("LEAF_STAGE_GRANT_TTL_S", "600")
    monkeypatch.setattr(
        deps, "resolve_active_platform_tenant_authority", lambda _: (TENANT, "hosted_pro"),
    )
    charges = []
    monkeypatch.setattr(
        author_quota, "enforce", lambda *_, idempotency_key: charges.append(idempotency_key),
    )
    sessions = agent_router.session_store
    session_id = _new_session()["session_id"]
    assert sessions.try_begin_turn(session_id, TURN, 60, tier="hosted_pro", subject=SUBJECT)
    sessions.append_event(
        session_id, TURN, "turn_started", {} if choice is None else {"plan_mode": choice},
    )
    session_policy.set_policy(session_id, TENANT, policy)
    if expected_status == 202:
        def unexpected_plan_lookup(*_):
            pytest.fail("stage reserve looked up a consumed plan for a Plan Off turn")

        monkeypatch.setattr(agent_gate, "consumed_build_plan", unexpected_plan_lookup)

    app = FastAPI()
    app.include_router(author.router)
    app.dependency_overrides[deps.require_tenant] = lambda: tenant
    headers = {
        "Idempotency-Key": "stage-request",
        "X-Authority-Session-Id": session_id,
        "X-Authority-Turn-Id": TURN,
    }
    payload = {"description": DESCRIPTION, "target": "branch", **body}
    with TestClient(app) as http:
        response = http.post("/api/author", json=payload, headers=headers)
        assert response.status_code == expected_status, response.text
        if expected_status == 409:
            assert response.json()["reason_code"] == "plan_required"
            assert not charges
            return
        job = response.json()
        assert job["status"] == "queued"
        change_id = job["change_set_id"]
        change = store.get_change_set(tenant_id=TENANT, change_set_id=change_id)
        assert change.plan_confirmation_id is None
        assert change.plan_digest is None
        assert change.tool_target == "branch"
        assert change.request_description == DESCRIPTION
        grant = store.get_stage_grant(TENANT, change_id)
        assert grant is not None
        assert grant["expires_ms"] - grant["issued_ms"] == 600_000
        replay = http.post("/api/author", json=payload, headers=headers)
        assert replay.status_code == 202, replay.text
        assert replay.json()["change_set_id"] == change_id
        assert charges == [change_id]
        sessions.append_event(session_id, TURN, "turn_complete", {"stop_reason": "end_turn"})
        claimed = store.claim_stage(owner="worker")
        assert claimed.change_set_id == change_id
        grants.admit(service, claimed, "worker")
        assert store.get_stage_grant(TENANT, change_id)["dispatches"] == 1


@pytest.mark.parametrize("choice,policy,record,requires_plan", [
    pytest.param(False, "confirm_all", "readable", False, id="recorded-off"),
    pytest.param(None, "confirm_all", "readable", True, id="no-choice"),
    pytest.param(True, "confirm_all", "readable", True, id="recorded-on"),
    pytest.param(False, "confirm_all", "unreadable", True, id="unreadable"),
    pytest.param(False, "confirm_all", "missing-id", True, id="missing-id"),
    pytest.param(False, "plan_first", "readable", True, id="plan-first"),
])
def test_stage_grant_and_retry_use_change_authority(
    lane, monkeypatch, choice, policy, record, requires_plan,
):
    monkeypatch.setenv("LEAF_STAGE_GRANT_TTL_S", "600")
    # The shared grant fixture disables Plan mode. Restore the real rollout rule.
    monkeypatch.setattr(customization_service.customization_flags, "plan_mode_enabled", _plan_mode_enabled)
    monkeypatch.setattr(customization_service, "_harness_misconfigured", lambda: False)
    monkeypatch.setattr(deps, "stage_author_identity", lambda *_: lane.tenant)
    sessions = agent_router.session_store
    retry_turn = "retry-turn"
    retry_session = sessions.get_or_create_session(TENANT, "retry-drawing")["session_id"]
    # The fresh turn carries the opposite choice so it cannot accidentally
    # authorize or veto a retry of the failed attempt.
    sessions.append_event(retry_session, retry_turn, "turn_started", {"plan_mode": not requires_plan})
    sessions.append_event(
        lane.session_id, lane.turn_id, "turn_started", {} if choice is None else {"plan_mode": choice},
    )
    session_policy.set_policy(lane.session_id, TENANT, policy)
    if record == "unreadable":
        read_started = sessions.turn_started_data

        def read(session_id, turn_id, tenant_id):
            if (session_id, turn_id, tenant_id) == (lane.session_id, lane.turn_id, TENANT):
                raise OSError("turn record unavailable")
            return read_started(session_id, turn_id, tenant_id)

        monkeypatch.setattr(sessions, "turn_started_data", read)
    elif record == "missing-id":
        lane.turn_id = None

    change = queue(lane)
    assert change.plan_digest is None
    assert grants.live_check(lane.service, change) == (None if requires_plan else "hosted_pro")
    assert grants.issue(lane.service, change) is (not requires_plan)
    assert (lane.store.get_stage_grant(TENANT, change.change_set_id) is None) is requires_plan

    claimed = lane.store.claim_stage(owner="worker")
    failed = lane.store.fail_stage_claim(
        tenant_id=TENANT, change_set_id=claimed.change_set_id, owner="worker",
        reason_code="author_job_failed", retryable=True,
    )
    retry = dict(
        tenant=lane.tenant, change_set_id=failed.change_set_id,
        expected_version=failed.version, expected_attempt=failed.stage_attempt,
        authority_session_id=retry_session, authority_turn_id=retry_turn,
    )
    if requires_plan:
        with pytest.raises(customization_service.CustomizationServiceError, match="plan_required"):
            lane.service.retry_author_stage(**retry)
        assert lane.store.get_change_set(tenant_id=TENANT, change_set_id=failed.change_set_id) == failed
        lane.charges.assert_not_called()
    else:
        result = lane.service.retry_author_stage(**retry)
        assert result["job"]["change_set_id"] == failed.change_set_id
        assert result["job"]["status"] == "queued"
        assert lane.service.retry_author_stage(**retry) == result
        lane.charges.assert_called_once()


NEW_TOOL = "count-short-fence-temp2-polylines"
EXISTING_TOOL = "count-by-layer"


def _plan_off_stage(monkeypatch, tmp_path, *, choice=False, registry=None, read_error=None):
    """Plan rollout on, recorded turn choice applied, real admission and reservation."""
    monkeypatch.delenv("LEAF_TENANT_MCP_BROKER_URL", raising=False)
    monkeypatch.delenv("LEAF_STAGE_GRANT_TTL_S", raising=False)
    store = SQLiteCustomizationStore(tmp_path / "plan-off-changes.db")
    store.initialize()
    service, tenant = _admission_service(store, monkeypatch)
    monkeypatch.setattr(turn_runner, "turn_plan_choice", lambda *_: choice)
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _tenant: object())
    tools = [{"name": EXISTING_TOOL, "version": "1.0.0"}] if registry is None else registry
    reads = []

    def blob(_bare, object_name):
        reads.append(object_name)
        if read_error is not None:
            raise read_error
        return json.dumps({"tools": tools}).encode()

    monkeypatch.setattr(customization_service, "_git_blob", blob)
    charges = []
    monkeypatch.setattr(
        author_quota, "enforce", lambda *_, idempotency_key: charges.append(idempotency_key),
    )
    return store, service, tenant, reads, charges


def _enqueue(service, tenant, **kwargs):
    return service.enqueue_stage(
        tenant=tenant, description=DESCRIPTION, mode="build", idempotency_key="plan-off-build",
        **kwargs,
    )


def _reserved(store, job):
    return store.get_change_set(tenant_id=TENANT, change_set_id=job["change_set_id"])


def _reservation_count(store):
    with store._connection() as conn:
        return conn.execute("SELECT count(*) FROM customization_change_sets").fetchone()[0]


def test_plan_off_build_naming_a_new_tool_stages_a_create(monkeypatch, tmp_path):
    store, service, tenant, reads, charges = _plan_off_stage(monkeypatch, tmp_path)
    job = _enqueue(service, tenant, target_tool_name=NEW_TOOL)
    assert job["status"] == "queued"
    change = _reserved(store, job)
    # Exactly what a Plan-on create reserves: create, no revise target.
    assert (change.change_kind, change.target_tool_name) == ("create", None)
    assert change.request_description == DESCRIPTION
    assert change.plan_json is None and change.plan_confirmation_id is None
    assert reads == [f"{change.base_commit}:registry.json"]
    assert charges == [change.change_set_id]

    # A replay keeps the kind it was first reserved with, even after the name is published.
    monkeypatch.setattr(
        customization_service, "_git_blob",
        lambda *_: json.dumps({"tools": [{"name": NEW_TOOL, "version": "1.0.0"}]}).encode(),
    )
    replay = _enqueue(service, tenant, target_tool_name=NEW_TOOL)
    assert replay["change_set_id"] == job["change_set_id"]
    assert (_reserved(store, replay).change_kind, _reserved(store, replay).target_tool_name) == ("create", None)
    assert charges == [change.change_set_id]


def test_plan_off_branch_build_naming_a_new_tool_stages_a_create(monkeypatch, tmp_path):
    store, service, tenant, reads, _charges = _plan_off_stage(monkeypatch, tmp_path)
    job = _enqueue(service, tenant, target="branch", target_tool_name=NEW_TOOL)
    change = _reserved(store, job)
    assert (change.change_kind, change.target_tool_name, change.tool_target) == ("create", None, "branch")
    # Branch existence reads the base tree and the published change sets, not registry.json.
    assert reads == []


def test_plan_off_build_naming_an_existing_tool_stays_a_revise(monkeypatch, tmp_path):
    store, service, tenant, reads, charges = _plan_off_stage(monkeypatch, tmp_path)
    job = _enqueue(service, tenant, target_tool_name=EXISTING_TOOL)
    change = _reserved(store, job)
    assert (change.change_kind, change.target_tool_name) == ("revise", EXISTING_TOOL)
    assert reads == [f"{change.base_commit}:registry.json"]
    assert charges == [change.change_set_id]


def test_plan_off_build_without_a_name_is_a_create_without_a_catalog_read(monkeypatch, tmp_path):
    store, service, tenant, reads, _charges = _plan_off_stage(monkeypatch, tmp_path)
    change = _reserved(store, _enqueue(service, tenant))
    assert (change.change_kind, change.target_tool_name) == ("create", None)
    assert reads == []


@pytest.mark.parametrize("failure", [
    customization_service.CustomizationServiceError(
        "tenant_repository_unavailable", 503, diagnostic_code="git_show_failed"),
    OSError("catalog unavailable"),
    "malformed",
])
def test_plan_off_catalog_read_error_is_retryable_and_never_guesses(monkeypatch, tmp_path, failure):
    if failure == "malformed":
        store, service, tenant, _reads, charges = _plan_off_stage(monkeypatch, tmp_path)
        monkeypatch.setattr(customization_service, "_git_blob", lambda *_: b"{not json")
    else:
        store, service, tenant, _reads, charges = _plan_off_stage(
            monkeypatch, tmp_path, read_error=failure,
        )
    with pytest.raises(customization_service.CustomizationServiceError) as caught:
        _enqueue(service, tenant, target_tool_name=NEW_TOOL)
    assert (caught.value.code, caught.value.status_code) == ("customization_stage_queue_unavailable", 503)
    assert _reservation_count(store) == 0
    assert not charges
    response = author._customization_error(caught.value)
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "60"
    assert json.loads(response.body)["error"]["retryable"] is True


def test_plan_off_branch_store_read_error_is_retryable(monkeypatch, tmp_path):
    store, service, tenant, _reads, charges = _plan_off_stage(monkeypatch, tmp_path)

    def unavailable(**_):
        raise OSError("store unavailable")

    monkeypatch.setattr(store, "list_published_branch_change_sets", unavailable)
    with pytest.raises(customization_service.CustomizationServiceError) as caught:
        _enqueue(service, tenant, target="branch", target_tool_name=NEW_TOOL)
    assert (caught.value.code, caught.value.status_code) == ("customization_stage_queue_unavailable", 503)
    assert _reservation_count(store) == 0
    assert not charges


@pytest.mark.parametrize("choice", [True, None])
def test_plan_on_build_keeps_the_plan_kind_without_the_plan_off_lookup(monkeypatch, tmp_path, choice):
    store, service, tenant, reads, _charges = _plan_off_stage(monkeypatch, tmp_path, choice=choice)
    plan = create_plan()
    confirmation_id = str(uuid4())
    monkeypatch.setattr(
        agent_gate, "consumed_build_plan",
        lambda *_: {"args": {"plan": plan}, "confirmation_id": confirmation_id},
    )

    def unexpected(*_args, **_kwargs):
        pytest.fail("a Plan-on build ran the Plan-off catalog lookup")

    monkeypatch.setattr(service, "_plan_off_revise_target_exists", unexpected)
    change = _reserved(store, _enqueue(service, tenant))
    assert (change.change_kind, change.target_tool_name) == ("create", None)
    assert json.loads(change.plan_json)["tool_name"] == plan["tool_name"]
    assert change.plan_confirmation_id == confirmation_id
    assert reads == []
    # A request name that disagrees with the plan is still a binding mismatch.
    with pytest.raises(customization_service.CustomizationServiceError) as caught:
        service.enqueue_stage(
            tenant=tenant, description=DESCRIPTION, mode="build",
            idempotency_key="plan-on-mismatch", target_tool_name=NEW_TOOL,
        )
    assert (caught.value.code, caught.value.status_code) == ("plan_binding_mismatch", 422)


def test_plan_rollout_off_keeps_a_named_build_a_revise(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "off")
    store, service, tenant, reads, _charges = _plan_off_stage(monkeypatch, tmp_path, registry=[])
    change = _reserved(store, _enqueue(service, tenant, target_tool_name=NEW_TOOL))
    assert (change.change_kind, change.target_tool_name) == ("revise", NEW_TOOL)
    assert reads == []
