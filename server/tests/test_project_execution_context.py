"""Synthetic authenticated selected-version custody. No provider or live drawing calls."""
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import UUID
import time

import pytest

import deps
import project_execution_context as context
import platform_link
import session_store
import solar_project_context
import turn_runner
from routers import sessions

ORG = "11111111-1111-4111-8111-111111111111"
PROJECT = "22222222-2222-4222-8222-222222222222"
DRAWING = "33333333-3333-4333-8333-333333333333"
VERSION = "44444444-4444-4444-8444-444444444444"
OTHER = "55555555-5555-4555-8555-555555555555"
PIN = {"project_id": PROJECT, "input_version_id": VERSION}
BOUND = {"schema": context.SCHEMA, "organization_id": ORG, "project_id": PROJECT,
         "drawing_id": DRAWING, "input_version_id": VERSION, "intake_sha256": "a" * 64}


@pytest.fixture()
def custody(monkeypatch):
    session = {"tenant_id": ORG, "org_id": ORG, "project_id": PROJECT,
               "drawing_id": "rooftop_demo", "active_turn_id": "turn-1",
               "turn_started_at": time.time(), "session_id": "session-1"}
    calls = []
    def resolve(tenant, project, version, **kwargs):
        calls.append((tenant, project, version, kwargs))
        return SimpleNamespace(binding=SimpleNamespace(
            organization_id=UUID(ORG), project_id=UUID(PROJECT), drawing_id=UUID(DRAWING),
            input_version_id=UUID(VERSION)), intake_sha256="a" * 64)
    monkeypatch.setattr(platform_link, "require_project_session_access", lambda *_a, **_kw: ORG)
    monkeypatch.setattr(solar_project_context, "resolve_context", resolve)
    monkeypatch.setattr(session_store, "get_session", lambda _s: deepcopy(session))
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {context.KEY: deepcopy(BOUND)})
    return session, calls


@pytest.mark.parametrize("value", [None, {}, {**PIN, "organization_id": ORG},
                                   {**PIN, "drawing_id": DRAWING}, {**PIN, "input_version_id": False}])
def test_request_pin_contains_only_two_uuid_choices(value):
    with pytest.raises(context.ContextError, match="project_context_invalid"):
        context.validate_request(value)


def test_freeze_derives_authority_and_accepts_selected_historical_version(custody):
    session, calls = custody
    assert context.freeze(ORG, session, PIN) == BOUND
    assert calls == [(ORG, UUID(PROJECT), UUID(VERSION), {"write": False})]
    # The session's legacy label does not override the selected canonical version.
    assert session["drawing_id"] == "rooftop_demo"
    assert context.freeze(ORG, session, None) is None


def test_wrong_project_and_tenant_refuse_before_read(custody):
    session, calls = custody
    for tenant, requested in ((OTHER, PIN), (ORG, {**PIN, "project_id": OTHER})):
        with pytest.raises(context.ContextError, match="session_mismatch"):
            context.freeze(tenant, session, requested)
    assert calls == []


def test_resolve_revalidates_current_access_and_exact_intake(custody, monkeypatch):
    session, _calls = custody
    assert context.resolve_turn_binding("session-1", "turn-1", ORG) == BOUND
    monkeypatch.setattr(platform_link, "require_project_session_access", lambda *_a, **_k: None)
    with pytest.raises(context.ContextError, match="forbidden"):
        context.resolve_turn_binding("session-1", "turn-1", ORG)


def test_changed_content_cannot_retarget_frozen_version(custody, monkeypatch):
    monkeypatch.setattr(solar_project_context, "resolve_context", lambda *_a, **_k: SimpleNamespace(
        binding=SimpleNamespace(organization_id=UUID(ORG), project_id=UUID(PROJECT),
                                drawing_id=UUID(DRAWING), input_version_id=UUID(VERSION)),
        intake_sha256="b" * 64))
    with pytest.raises(context.ContextError, match="context_changed"):
        context.resolve_turn_binding("session-1", "turn-1", ORG)


@pytest.mark.parametrize("change", [{"active_turn_id": "other"}, {"tenant_id": OTHER},
                                    {"turn_started_at": 0}])
def test_wrong_or_expired_turn_refuses(custody, change):
    session, _calls = custody
    session.update(change)
    with pytest.raises(context.ContextError, match="authority_required"):
        context.resolve_turn_binding("session-1", "turn-1", ORG)


def test_missing_pin_refuses_project_execution_but_preserves_legacy(custody, monkeypatch):
    session, _calls = custody
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {})
    with pytest.raises(context.ContextError, match="context_required"):
        context.resolve_turn_binding("session-1", "turn-1", ORG)
    session.update(org_id=None, project_id=None)
    assert context.resolve_turn_binding("session-1", "turn-1", ORG) is None


def test_store_failure_is_not_unbound_legacy(custody, monkeypatch):
    def failed(*_args):
        raise OSError("private store diagnostics")
    monkeypatch.setattr(session_store, "turn_started_data", failed)
    with pytest.raises(context.ContextError, match="authority_required") as exc:
        context.resolve_turn_binding("session-1", "turn-1", ORG)
    assert "private" not in str(exc.value)


def test_approval_uses_server_binding_and_returns_copies():
    raw = {context.KEY: {**BOUND, "project_id": OTHER}, "dwg": DRAWING}
    result = context.approval_payload(raw, BOUND)
    assert context.stored_binding(result) == BOUND
    result[context.KEY]["project_id"] = OTHER
    assert BOUND["project_id"] == PROJECT
    assert context.stored_binding(context.approval_payload(raw, None)) is None


@pytest.fixture()
def router(custody, monkeypatch):
    session, _calls = custody
    monkeypatch.setattr(sessions, "_require_owned_session", lambda *_a: deepcopy(session))
    monkeypatch.setattr(sessions, "is_demo_context", lambda _t: False)
    monkeypatch.setattr(sessions.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(sessions.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(sessions.entitlements, "entitlements_for", lambda *_a, **_k: {"converse": True})
    monkeypatch.setattr(sessions.request_journal, "enabled", lambda: False)
    calls = []
    def start(*_a, **kwargs):
        calls.append(deepcopy(kwargs))
        return "new-turn"
    monkeypatch.setattr(turn_runner, "start_turn", start)
    return session, calls


def test_message_freezes_request_pin_for_turn(router):
    _session, calls = router
    response = sessions.post_message("session-1", sessions.MessageRequest(text="read", project_context=PIN), object(), ORG)
    assert response.status_code == 202
    assert calls[0][context.KEY] == BOUND
    assert "project_context" not in calls[0]


def test_ordinary_platform_chat_needs_no_selected_drawing(router):
    _session, calls = router
    assert sessions.post_message("session-1", sessions.MessageRequest(text="Change the header"), object(), ORG).status_code == 202
    assert context.KEY not in calls[0]


def test_confirm_request_cannot_supply_a_new_selection(router):
    _session, calls = router
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "approval-1", "approved": True}, project_context=PIN), object(), ORG)
    assert response.status_code == 400
    assert calls == []


def test_confirm_recovers_original_server_selection(router, monkeypatch):
    _session, calls = router
    approval = {"tool": "read-layers", "capability": "drawing.read", "params": {},
                "approved": True, "kind": "run_capability",
                "payload": {"dwg": DRAWING, context.KEY: deepcopy(BOUND)}}
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: approval)
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "approval-1", "approved": False}), object(), ORG)
    assert response.status_code == 202
    assert calls[0][context.KEY] == BOUND
    assert calls[0]["confirm"]["approved"] is True
    assert calls[0]["confirm"]["proposal"]["dwg"] == DRAWING


def test_old_unbound_project_drawing_approval_requires_new_proposal(router, monkeypatch):
    _session, calls = router
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: {
        "tool": "read-layers", "capability": "drawing.read", "kind": "run_capability",
        "payload": {"dwg": "rooftop_demo"}, "approved": True})
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "old-approval", "approved": True}), object(), ORG)
    assert response.status_code == 409
    assert b"project_execution_context_required" in response.body
    assert calls == []


def test_plan_approval_confirm_rebuilds_project_binding(router, monkeypatch):
    """R2-F: the plan card's Approve turn rebuilds project context from the
    plan row's payload, so the harness resolves the same project session."""
    _session, calls = router
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: {
        "tool": None, "capability": None, "params": None, "kind": "propose_build_plan",
        "payload": {context.KEY: deepcopy(BOUND)}, "approved": True})
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "plan-1", "approved": True}), object(), ORG)
    assert response.status_code == 202
    assert calls[0][context.KEY] == BOUND
    assert calls[0]["confirm"]["confirmation_id"] == "plan-1"
    assert calls[0]["confirm"]["approved"] is True
    assert "dwg" not in calls[0]["confirm"]["proposal"]


def test_unbound_project_plan_approval_requires_new_proposal(router, monkeypatch):
    """A project-scoped plan approval without a stored binding fails closed,
    the same as a run approval, instead of running against the wrong session."""
    _session, calls = router
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: {
        "tool": None, "capability": None, "params": None, "kind": "propose_build_plan",
        "payload": None, "approved": True})
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "old-plan", "approved": True}), object(), ORG)
    assert response.status_code == 409
    assert b"project_execution_context_required" in response.body
    assert calls == []


def test_unbound_plan_approval_outside_a_project_still_confirms(router, monkeypatch):
    session, calls = router
    legacy = {**session, "project_id": None, "org_id": None}
    monkeypatch.setattr(sessions, "_require_owned_session", lambda *_a: deepcopy(legacy))
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: {
        "tool": None, "capability": None, "params": None, "kind": "propose_build_plan",
        "payload": None, "approved": True})
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "plan-legacy", "approved": True}), object(), ORG)
    assert response.status_code == 202
    assert context.KEY not in calls[0]


def test_approval_payload_without_any_binding_stays_none():
    import entity_scope
    assert context.approval_payload(entity_scope.approval_payload(None, None), None) is None


def test_plan_proposed_without_a_drawing_approves_unbound(router, monkeypatch):
    _session, calls = router
    approval = {"tool": None, "capability": None, "params": None, "kind": "propose_build_plan",
                "turn_id": "turn-propose", "payload": None, "approved": True}
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: approval)
    lookups = []

    def started(*args):
        lookups.append(args)
        return {"text": "make a tool"} if args == ("session-1", "turn-propose", ORG) else None

    monkeypatch.setattr(session_store, "turn_started_data", started)
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "plan-nodwg", "approved": True}), object(), ORG)
    assert response.status_code == 202
    assert lookups == [("session-1", "turn-propose", ORG)]
    assert context.KEY not in calls[0]
    assert calls[0]["confirm"]["approved"] is True
    assert calls[0]["confirm"]["confirmation_id"] == "plan-nodwg"


def test_plan_proposed_in_a_bound_turn_still_requires_its_binding(router, monkeypatch):
    _session, calls = router
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: {
        "tool": None, "capability": None, "params": None, "kind": "propose_build_plan",
        "turn_id": "turn-propose", "payload": None, "approved": True})
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {context.KEY: deepcopy(BOUND)})
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "plan-bound", "approved": True}), object(), ORG)
    assert response.status_code == 409
    assert b"project_execution_context_required" in response.body
    assert calls == []


@pytest.mark.parametrize("turn_id,data", [
    (None, {}), ("", {}), ("turn-propose", None), ("turn-propose", []),
    ("turn-propose", OSError("private diag")),
])
def test_unreadable_proposal_turn_fails_closed(router, monkeypatch, turn_id, data):
    _session, calls = router
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: {
        "tool": None, "capability": None, "params": None, "kind": "propose_build_plan",
        "turn_id": turn_id, "payload": None, "approved": True})

    def started(*_args):
        if isinstance(data, Exception):
            raise data
        return data

    monkeypatch.setattr(session_store, "turn_started_data", started)
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "plan-unreadable", "approved": True}), object(), ORG)
    assert response.status_code == 409
    assert b"project_execution_context_required" in response.body
    assert calls == []
    assert b"private" not in response.body


def test_unbound_run_approval_stays_refused_even_after_unbound_turn(router, monkeypatch):
    _session, calls = router
    monkeypatch.setattr(session_store, "consume_approval", lambda *_a, **_k: {
        "tool": "read-layers", "capability": "drawing.read", "kind": "run_capability",
        "turn_id": "turn-propose", "payload": {"dwg": "rooftop_demo"}, "approved": True})
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {})
    response = sessions.post_message("session-1", sessions.MessageRequest(
        confirm={"confirmationId": "run-unbound", "approved": True}), object(), ORG)
    assert response.status_code == 409
    assert b"project_execution_context_required" in response.body
    assert calls == []


def test_proposal_turn_was_unbound_accepts_empty_started_data(monkeypatch):
    lookups = []

    def started(*args):
        lookups.append(args)
        return {}

    monkeypatch.setattr(session_store, "turn_started_data", started)
    assert context.proposal_turn_was_unbound("session-1", "turn-propose", UUID(ORG)) is True
    assert lookups == [("session-1", "turn-propose", ORG)]


@pytest.mark.parametrize("turn_id,data", [
    (None, {}), ("", {}), (123, {}), (False, {}),
    ("turn-propose", None), ("turn-propose", []),
    ("turn-propose", {context.KEY: deepcopy(BOUND)}),
    ("turn-propose", {context.KEY: None}), ("turn-propose", {context.KEY: {}}),
    ("turn-propose", OSError("private diag")),
])
def test_proposal_turn_was_unbound_fails_closed(monkeypatch, turn_id, data):
    def started(*_args):
        if isinstance(data, Exception):
            raise data
        return data

    monkeypatch.setattr(session_store, "turn_started_data", started)
    assert context.proposal_turn_was_unbound("session-1", turn_id, ORG) is False


def test_turn_start_persists_binding_and_emits_only_constant_sidecar(custody, monkeypatch):
    session, _calls = custody
    events, posted, relays = [], [], []
    monkeypatch.setattr(turn_runner.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(turn_runner.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(turn_runner.request_journal, "enabled", lambda: False)
    monkeypatch.setattr(session_store, "try_begin_turn", lambda *_a, **_k: True)
    monkeypatch.setattr(session_store, "append_event", lambda *_a: events.append(deepcopy(_a)))
    monkeypatch.setattr(turn_runner, "_harness_url", lambda: "http://synthetic-harness")
    monkeypatch.setattr(turn_runner.instant_execution, "assignment_for_session", lambda *_a: None)
    monkeypatch.setattr(turn_runner.broker_client, "harness_headers", lambda: {})
    monkeypatch.setattr(turn_runner.context_packet, "build_packet", lambda *_a, **_k: {})
    monkeypatch.setattr(turn_runner, "_spawn_relay", lambda *_a, **_k: relays.append(deepcopy(_k)))
    def post(_url, **kwargs):
        posted.append(deepcopy(kwargs))
        return SimpleNamespace(status_code=200)
    monkeypatch.setattr(turn_runner.requests, "post", post)
    turn_runner.start_turn(ORG, "session-1", text="read", project_execution_context=BOUND)
    assert events[0][2] == "turn_started"
    assert events[0][3][context.KEY] == BOUND
    assert posted[0]["headers"]["x-leaf-project-execution"] == "canonical-read"
    payload = json.loads(posted[0]["data"])
    assert payload["drawing_id"] == DRAWING
    assert context.KEY not in payload
    assert "project_context" not in payload
    assert relays[0][context.KEY] == BOUND


@pytest.fixture()
def assistant_state(custody, monkeypatch):
    import solar_project_graph
    session, calls = custody
    monkeypatch.setattr(session_store, "active_turn_subject", lambda *_a: "auth0|author")
    monkeypatch.setattr(session_store, "active_turn_tier", lambda *_a: "hosted_pro")
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority", lambda _s: (ORG, "hosted_pro"))
    monkeypatch.setattr(solar_project_context, "resolve_context", lambda *_a, **_k: SimpleNamespace(
        binding=SimpleNamespace(organization_id=UUID(ORG), project_id=UUID(PROJECT),
            drawing_id=UUID(DRAWING), input_version_id=UUID(VERSION),
            head_version_id=UUID(VERSION), is_head=True, version=SimpleNamespace(seq=3)),
        intake_sha256="a" * 64, intake={"polylines": [{"layer": "Panels", "geometry": "private"}]}))
    monkeypatch.setattr(solar_project_graph, "_companion", lambda _i: {"rev": 17})
    return session


def test_private_assistant_state_reuses_active_turn_and_projects_no_geometry(assistant_state, monkeypatch):
    from routers import agent
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "synthetic")
    request = agent.ProjectDrawingStateRequest(tenant_id=ORG, session_id="session-1", turn_id="turn-1")
    assert agent.internal_project_drawing_state(request, None).status_code == 401
    response = agent.internal_project_drawing_state(request, "synthetic")
    assert response.status_code == 200
    value = json.loads(response.body)
    assert value["binding"] == BOUND
    assert value["revision"] == 3
    assert value["graph_revision"] == 17
    assert value["summary"] == {"entity_total": 1, "layers": [{"name": "Panels", "count": 1}]}
    assert "geometry" not in response.body.decode()
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("change", [{"tenant_id": OTHER}, {"active_turn_id": "other"},
    {"turn_started_at": 0}])
def test_private_assistant_state_refuses_bad_stored_authority(assistant_state, monkeypatch, change):
    from routers import agent
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "synthetic")
    assistant_state.update(change)
    response = agent.internal_project_drawing_state(agent.ProjectDrawingStateRequest(
        tenant_id=ORG, session_id="session-1", turn_id="turn-1"), "synthetic")
    assert response.status_code == 403
    assert "binding" not in json.loads(response.body)


def test_private_assistant_unbound_is_explicit_for_project_and_legacy(assistant_state, monkeypatch):
    from routers import agent
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "synthetic")
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {})
    request = agent.ProjectDrawingStateRequest(tenant_id=ORG, session_id="session-1", turn_id="turn-1")
    response = agent.internal_project_drawing_state(request, "synthetic")
    assert response.status_code == 200
    assert json.loads(response.body) == {"binding": None}
    assistant_state.update(project_id=None, org_id=None)
    assert json.loads(agent.internal_project_drawing_state(request, "synthetic").body) == {"binding": None}


def test_drawing_state_allows_unbound_active_project_turn(custody, monkeypatch):
    _session, calls = custody
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {})
    assert context.drawing_state("session-1", "turn-1", ORG) == {"binding": None}
    assert calls == []


def test_resolve_turn_binding_still_requires_project_binding_by_default(custody, monkeypatch):
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {})
    with pytest.raises(context.ContextError, match="^project_execution_context_required$"):
        context.resolve_turn_binding("session-1", "turn-1", ORG)


def test_drawing_state_refuses_unbound_inactive_project_turn(custody, monkeypatch):
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {})
    with pytest.raises(context.ContextError, match="^project_turn_authority_required$") as exc:
        context.drawing_state("session-1", "other-turn", ORG)
    assert exc.value.status_code == 403


@pytest.fixture()
def verified_drawing_state(monkeypatch):
    from leaf_platform import project_lifecycle
    import solar_project_graph

    storage = f"project:{ORG}:{PROJECT}"
    session = {"tenant_id": storage, "org_id": ORG, "project_id": PROJECT,
               "session_id": "session-1", "active_turn_id": "turn-1",
               "turn_started_at": time.time()}
    calls = {"authors": [], "roles": [], "subjects": [], "bindings": []}
    monkeypatch.setattr(session_store, "get_session", lambda _s: deepcopy(session))
    monkeypatch.setattr(session_store, "turn_started_data", lambda *args: (
        {context.KEY: deepcopy(BOUND)} if args == ("session-1", "turn-1", storage) else None))
    monkeypatch.setattr(session_store, "active_turn_subject", lambda *args: (
        "auth0|author" if args == ("session-1", "turn-1", storage, turn_runner.turn_max_s()) else None))
    monkeypatch.setattr(session_store, "active_turn_tier", lambda *args: (
        "hosted_pro" if args == ("session-1", "turn-1", storage) else None))

    def authority(subject):
        calls["subjects"].append(subject)
        return ORG, "hosted_basic"

    def identity_binding(authority, subject):
        calls["bindings"].append((authority, subject))
        return SimpleNamespace(platform_tenant_id=UUID(ORG), binding_id=UUID(OTHER))

    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority", authority)
    monkeypatch.setattr(platform_link, "_load_platform", lambda: (
        SimpleNamespace(resolve_active_identity_binding=identity_binding), None, None))
    monkeypatch.setattr(project_lifecycle, "require_project_role", lambda *args, **kwargs:
                        calls["roles"].append((args, kwargs)))

    def resolve(author, project, version, **kwargs):
        calls["authors"].append(author)
        assert (project, version) == (UUID(PROJECT), UUID(VERSION))
        assert kwargs["write"] is False
        return SimpleNamespace(binding=SimpleNamespace(
            organization_id=UUID(ORG), project_id=UUID(PROJECT), drawing_id=UUID(DRAWING),
            input_version_id=UUID(VERSION), head_version_id=UUID(VERSION), is_head=True,
            version=SimpleNamespace(seq=3)), intake_sha256="a" * 64,
            intake={"polylines": [{"layer": "Panels"}]})

    monkeypatch.setattr(solar_project_context, "resolve_context", resolve)
    monkeypatch.setattr(solar_project_graph, "_companion", lambda _i: None)
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "synthetic")
    return storage, calls


def _verified_drawing_response(storage):
    from routers import agent
    return agent.internal_project_drawing_state(agent.ProjectDrawingStateRequest(
        tenant_id=storage, session_id="session-1", turn_id="turn-1"), "synthetic")


def test_project_storage_drawing_state_uses_verified_turn_author(verified_drawing_state):
    storage, calls = verified_drawing_state
    response = _verified_drawing_response(storage)
    assert response.status_code == 200
    value = json.loads(response.body)
    assert value["binding"] == BOUND
    assert value["revision"] == 3
    assert value["summary"] == {"entity_total": 1, "layers": [{"name": "Panels", "count": 1}]}
    assert calls["subjects"] == ["auth0|author"]
    assert calls["bindings"] == [("auth0", "auth0|author")]
    assert calls["roles"] == [((UUID(ORG), UUID(PROJECT), UUID(OTHER)), {"write": False})]
    assert len(calls["authors"]) == 2
    first, second = calls["authors"]
    assert first is second
    assert isinstance(first, deps.TenantContext)
    assert str(first) == first.org_id == ORG
    assert first.subject == "auth0|author"
    assert first.authority_resolved is True
    assert first.tier == "hosted_pro"


def test_project_storage_drawing_state_requires_turn_subject(verified_drawing_state, monkeypatch):
    storage, calls = verified_drawing_state
    monkeypatch.setattr(session_store, "active_turn_subject", lambda *_a: None)
    response = _verified_drawing_response(storage)
    assert response.status_code == 403
    assert json.loads(response.body)["error"]["error_code"] == "project_turn_authority_required"
    assert calls["subjects"] == calls["roles"] == calls["authors"] == []


def test_project_storage_drawing_state_refuses_cross_org_author(verified_drawing_state, monkeypatch):
    storage, calls = verified_drawing_state
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority", lambda _s: (OTHER, "hosted_pro"))
    response = _verified_drawing_response(storage)
    assert response.status_code == 403
    assert json.loads(response.body)["error"]["error_code"] == "project_context_forbidden"
    assert calls["roles"] == calls["authors"] == []


def test_project_storage_unbound_drawing_state_skips_author(verified_drawing_state, monkeypatch):
    storage, calls = verified_drawing_state
    monkeypatch.setattr(session_store, "turn_started_data", lambda *_a: {})
    monkeypatch.setattr(session_store, "active_turn_subject", lambda *_a: pytest.fail("unbound author lookup"))
    response = _verified_drawing_response(storage)
    assert response.status_code == 200
    assert json.loads(response.body) == {"binding": None}
    assert calls["subjects"] == calls["roles"] == calls["authors"] == []


def test_project_storage_drawing_state_authority_failure_closes(verified_drawing_state, monkeypatch):
    storage, calls = verified_drawing_state

    def failed(_subject):
        raise OSError("private authority diagnostics")

    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority", failed)
    response = _verified_drawing_response(storage)
    assert response.status_code == 403
    assert "private" not in response.body.decode()
    assert calls["roles"] == calls["authors"] == []


def test_project_storage_drawing_state_refuses_revoked_role(verified_drawing_state, monkeypatch):
    from leaf_platform import project_lifecycle
    storage, calls = verified_drawing_state

    def revoked(*_a, **_kw):
        raise project_lifecycle.LifecycleForbidden("revoked")

    monkeypatch.setattr(project_lifecycle, "require_project_role", revoked)
    response = _verified_drawing_response(storage)
    assert response.status_code == 403
    assert json.loads(response.body)["error"]["error_code"] == "project_context_forbidden"
    assert calls["authors"] == []


def _start_project_turn(monkeypatch, *, binding):
    posted = []
    monkeypatch.delenv("LEAF_AUTHOR_HARNESS_URL", raising=False)
    monkeypatch.delenv("LEAF_CONVERSE_HARNESS_URL", raising=False)
    monkeypatch.setattr(turn_runner.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(turn_runner.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(turn_runner.request_journal, "enabled", lambda: False)
    monkeypatch.setattr(session_store, "try_begin_turn", lambda *_a, **_k: True)
    monkeypatch.setattr(session_store, "append_event", lambda *_a: None)
    monkeypatch.setattr(turn_runner, "_harness_url", lambda: "http://synthetic-harness")
    monkeypatch.setattr(turn_runner.instant_execution, "assignment_for_session", lambda *_a: None)
    monkeypatch.setattr(turn_runner.instant_execution, "project_assignment", lambda *_a: None)
    monkeypatch.setattr(turn_runner.broker_client, "harness_headers", lambda: {})
    monkeypatch.setattr(deps, "all_tools", lambda tid=None: [])
    monkeypatch.setattr(turn_runner, "_spawn_relay", lambda *_a, **_k: None)
    build = turn_runner.context_packet.build_packet
    calls = []

    def record(*args, **kwargs):
        calls.append((args, kwargs))
        return build(*args, **kwargs)

    monkeypatch.setattr(turn_runner.context_packet, "build_packet", record)

    def post(_url, **kwargs):
        posted.append(deepcopy(kwargs))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(turn_runner.requests, "post", post)
    turn_runner.start_turn(ORG, "session-1", text="what drawing is open?",
                           **({"project_execution_context": binding} if binding is not None else {}))
    return calls, json.loads(posted[0]["data"])


def test_project_bound_turn_context_names_bound_drawing_not_session_sample(
        custody, monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    import write_loop
    write_loop.ensure_demo_drawing(write_loop.default_backend(), ORG, "rooftop_demo")
    calls, payload = _start_project_turn(monkeypatch, binding=BOUND)
    args, kwargs = calls[0]
    assert args == (ORG, DRAWING)
    assert kwargs["project_bound"] is True
    packet = payload["context_packet"]
    assert packet["drawing"] == {"id": DRAWING, "head_version": None, "layers": [], "entity_total": 0}
    assert "rooftop_demo" not in json.dumps(packet)
    assert payload["drawing_id"] == DRAWING


def test_project_turn_without_drawing_never_names_the_session_sample(
        custody, monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    import write_loop
    write_loop.ensure_demo_drawing(write_loop.default_backend(), ORG, "rooftop_demo")
    calls, payload = _start_project_turn(monkeypatch, binding=None)
    _, kwargs = calls[0]
    assert kwargs["project_without_drawing"] is True
    assert kwargs["project_bound"] is False
    packet = payload["context_packet"]
    assert packet["drawing"] is None
    assert packet["project_drawing"] == "none"
    assert "rooftop_demo" not in json.dumps(packet)
    assert payload["drawing_id"] == "rooftop_demo"


def test_sample_session_turn_context_still_names_the_sample(custody, monkeypatch, tmp_path):
    session, _calls = custody
    session.update(project_id=None, org_id=None)
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    import write_loop
    write_loop.ensure_demo_drawing(write_loop.default_backend(), ORG, "rooftop_demo")
    calls, payload = _start_project_turn(monkeypatch, binding=None)
    args, kwargs = calls[0]
    assert args == (ORG, "rooftop_demo")
    assert kwargs["project_bound"] is False
    packet = payload["context_packet"]
    assert packet["drawing"]["id"] == "rooftop_demo"
    assert packet["drawing"]["layers"] and packet["drawing"]["entity_total"] > 0
