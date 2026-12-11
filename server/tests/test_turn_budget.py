"""P4-S2 per-turn USD budget: the app clamps budget_usd to LEAF_TURN_BUDGET_MAX_USD
(money path; the clamp must never widen), forwards it to the harness only when
present, and rejects a malformed value with 422 at the request boundary."""
from __future__ import annotations

import json
import logging
import math
import sys
import threading
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import requests as requests_lib
from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import customization_service  # noqa: E402
import deps  # noqa: E402
import turn_runner  # noqa: E402
from customization_service import CustomizationService, CustomizationServiceError  # noqa: E402
from routers import author as author_router  # noqa: E402
from routers import sessions as sessions_router  # noqa: E402

ENV = "LEAF_TURN_BUDGET_MAX_USD"


def test_clamp_uses_default_max_when_env_absent(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert turn_runner.clamp_turn_budget(None) is None
    assert turn_runner.clamp_turn_budget(0.25) == Decimal("0.25")
    assert turn_runner.clamp_turn_budget(5) == Decimal("1.00")
    assert turn_runner.clamp_turn_budget(1e9) == Decimal("1.00")
    assert isinstance(turn_runner.clamp_turn_budget(0.25), Decimal)
    assert turn_runner.turn_budget_max_usd() == Decimal("1.00")


def test_clamp_honours_env_max_and_never_widens_on_bad_env(monkeypatch):
    monkeypatch.setenv(ENV, "0.5")
    assert turn_runner.clamp_turn_budget(2.0) == Decimal("0.5")
    assert turn_runner.clamp_turn_budget(0.1) == Decimal("0.1")
    for bad in ("abc", "-1", "0", "inf", "nan", " "):
        monkeypatch.setenv(ENV, bad)
        assert turn_runner.turn_budget_max_usd() == turn_runner.TURN_BUDGET_MAX_USD_DEFAULT
        assert turn_runner.clamp_turn_budget(50) == Decimal("1.00")


@pytest.mark.parametrize("bad", [0, -1, -0.01, True, "1", math.nan, math.inf, [1],
                                 Decimal("NaN"), Decimal("Infinity"), Decimal("0"), Decimal("-0.01")])
def test_clamp_rejects_invalid(bad):
    with pytest.raises(ValueError):
        turn_runner.clamp_turn_budget(bad)


def test_clamp_is_exact_on_decimals(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert turn_runner.clamp_turn_budget(Decimal("0.25")) == Decimal("0.25")
    assert turn_runner.clamp_turn_budget(Decimal("5.00")) == Decimal("1.00")
    assert turn_runner.clamp_turn_budget(Decimal("0.100000")) == Decimal("0.100000")
    # A float converts via its shortest decimal form, never its binary expansion.
    assert turn_runner.clamp_turn_budget(0.1) == Decimal("0.1")


def test_forward_absent_leaves_payload_unchanged_and_present_is_clamped(monkeypatch):
    monkeypatch.setenv(ENV, "0.75")
    payload: Dict[str, Any] = {"tenant_id": "t", "text": "hi"}
    before = dict(payload)
    turn_runner.forward_turn_budget(payload, None)
    assert payload == before
    turn_runner.forward_turn_budget(payload, 3.0)
    assert payload == {**before, "budget_usd": 0.75}


def test_forward_decimal_writes_a_json_number(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    payload: Dict[str, Any] = {}
    turn_runner.forward_turn_budget(payload, Decimal("0.25"))
    assert payload == {"budget_usd": 0.25}
    assert type(payload["budget_usd"]) is float
    assert json.loads(json.dumps(payload)) == {"budget_usd": 0.25}


def _client(monkeypatch, calls: List[Dict[str, Any]]) -> TestClient:
    tenant = deps.TenantContext("org-budget", org_id="org-budget", subject="auth0|u", tier="hosted_pro")
    monkeypatch.setattr(sessions_router, "is_demo_context", lambda _t: False)
    monkeypatch.setattr(
        sessions_router, "_require_owned_session",
        lambda sid, _t, _w=False: {"session_id": sid, "tenant_id": "org-budget", "drawing_id": "dwg-1",
                                   "project_id": None, "org_id": None},
    )
    monkeypatch.setattr(sessions_router.drawing_access, "standalone_drawing_readable", lambda *_a, **_k: True)
    monkeypatch.setattr(sessions_router.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(sessions_router.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(sessions_router.entitlements, "entitlements_for", lambda *_a, **_k: {"converse": True})
    monkeypatch.setattr(sessions_router.request_journal, "enabled", lambda: False)

    def fake_start_turn(tenant_id, session_id, **kwargs):
        calls.append(kwargs)
        return "turn-1"

    monkeypatch.setattr(sessions_router.turn_runner, "start_turn", fake_start_turn)
    app = FastAPI()
    app.include_router(sessions_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    return TestClient(app)


def test_route_clamps_budget_to_env_max(monkeypatch):
    monkeypatch.setenv(ENV, "0.40")
    calls: List[Dict[str, Any]] = []
    client = _client(monkeypatch, calls)
    r = client.post("/api/sessions/s1/messages", json={"text": "hi", "budget_usd": 5})
    assert r.status_code == 202, r.text
    assert calls[-1]["budget_usd"] == Decimal("0.40")
    assert isinstance(calls[-1]["budget_usd"], Decimal)
    r = client.post("/api/sessions/s1/messages", json={"text": "hi", "budget_usd": 0.1})
    assert r.status_code == 202, r.text
    assert calls[-1]["budget_usd"] == Decimal("0.1")


def test_route_without_budget_forwards_no_budget(monkeypatch):
    calls: List[Dict[str, Any]] = []
    client = _client(monkeypatch, calls)
    r = client.post("/api/sessions/s1/messages", json={"text": "hi"})
    assert r.status_code == 202, r.text
    assert "budget_usd" not in calls[-1]


@pytest.mark.parametrize("bad", [0, -1, "abc", "0.5", True, None, {"usd": 1}, [1]])
def test_route_invalid_budget_is_422(monkeypatch, bad):
    calls: List[Dict[str, Any]] = []
    client = _client(monkeypatch, calls)
    r = client.post("/api/sessions/s1/messages", json={"text": "hi", "budget_usd": bad})
    assert r.status_code == 422, r.text
    assert calls == []


def test_route_refuses_queued_budget_turn(monkeypatch):
    calls: List[Dict[str, Any]] = []
    client = _client(monkeypatch, calls)
    r = client.post("/api/sessions/s1/messages", json={"text": "hi", "budget_usd": 0.2, "queue": True})
    assert r.status_code == 400, r.text
    assert calls == []


# --------------------------------------------------------------------------- #
# S2b-2: the relay keeps stop_reason="cap_hit" when the harness ends a capped
# turn turn_usage -> error{cap_hit} -> turn_complete{cap_hit}.
# --------------------------------------------------------------------------- #
CAP_USAGE = {"type": "turn_usage", "data": {"cost_tokens": 12000, "total_cost_usd": 0.06}}
CAP_ERROR = {"type": "error", "data": {"error": {
    "error_code": "cap_hit", "message": "turn reached its budget_usd spend cap", "retryable": False}}}
CAP_COMPLETE = {"type": "turn_complete", "data": {"stop_reason": "cap_hit"}}


class _NdjsonResponse:
    status_code = 200

    def __init__(self, events: List[Dict[str, Any]]) -> None:
        self._lines = [json.dumps(ev) for ev in events]

    def iter_lines(self, decode_unicode: bool = False):
        yield from self._lines

    def close(self) -> None:
        pass


def _patch_turn_env(monkeypatch, post, *, tenant: str = "t1") -> SimpleNamespace:
    """Patch every start_turn seam; `post` answers requests.post. The durable
    turn_started rows are readable back through session_store.turn_started_data."""
    transcript: List[tuple] = []
    ledger: List[Dict[str, Any]] = []
    ended: List[tuple] = []
    started: Dict[tuple, Dict[str, Any]] = {}
    released = threading.Event()

    def fake_append(sid, tid, ev_type, data):
        transcript.append((ev_type, data))
        if ev_type == "turn_started":
            started[(sid, tid)] = json.loads(json.dumps(data))
        return len(transcript)

    def fake_end_turn(session_id, turn_id):
        ended.append((session_id, turn_id))

    def fake_kick_queued(_session_id):
        # The LAST step of terminal finalization: the relay is done with every
        # patched seam once this runs, so monkeypatch teardown cannot race it.
        released.set()

    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(turn_runner.requests, "post", post)
    monkeypatch.setattr(turn_runner, "_harness_url", lambda: "http://harness.invalid")
    monkeypatch.setattr(turn_runner, "_prior_messages", lambda *_a, **_kw: [])
    monkeypatch.setattr(turn_runner, "_auto_confirm_reads", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner, "_kick_queued", fake_kick_queued)
    monkeypatch.setattr(turn_runner.broker_client, "harness_headers", lambda: {})
    monkeypatch.setattr(turn_runner.context_packet, "build_packet", lambda *_a, **_kw: {})
    monkeypatch.setattr(turn_runner.instant_execution, "assignment_for_session", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner.session_policy, "get_policy", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(turn_runner.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(turn_runner.entitlements, "entitlements_for", lambda *_a, **_kw: {})
    monkeypatch.setattr(turn_runner.drawing_access, "standalone_drawing_readable", lambda *_a, **_kw: True)
    monkeypatch.setattr(turn_runner.telemetry_sink, "emit", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner.agent_ledger, "append", lambda record: ledger.append(dict(record)))
    monkeypatch.setattr(
        turn_runner.session_store, "get_session",
        lambda sid: {"session_id": sid, "tenant_id": tenant, "drawing_id": "dwg-1", "model": None},
    )
    monkeypatch.setattr(turn_runner.session_store, "try_begin_turn", lambda *_a, **_kw: True)
    monkeypatch.setattr(turn_runner.session_store, "append_event", fake_append)
    monkeypatch.setattr(
        turn_runner.session_store, "turn_started_data",
        lambda sid, tid, tenant_id: (dict(started[(sid, tid)])
                                     if tenant_id == tenant and (sid, tid) in started else None),
    )
    monkeypatch.setattr(turn_runner.session_store, "end_turn", fake_end_turn)
    return SimpleNamespace(transcript=transcript, ledger=ledger, ended=ended,
                           started=started, released=released)


def _drive_turn(monkeypatch, events: List[Dict[str, Any]], **start_kwargs):
    posted: List[Dict[str, Any]] = []

    def fake_post(url, *, data=None, **_kw):
        posted.append(json.loads(data))
        return _NdjsonResponse(events)

    env = _patch_turn_env(monkeypatch, fake_post)
    turn_id = turn_runner.start_turn("t1", "s1", text="hi", **start_kwargs)
    assert env.released.wait(5.0), "relay never finalized the turn"
    return turn_id, env, posted


def _drive_capped_turn(monkeypatch, events: List[Dict[str, Any]]):
    """start_turn against a mocked NDJSON harness stream; returns (transcript, ledger, ended)."""
    turn_id, env, posted = _drive_turn(monkeypatch, events, budget_usd=Decimal("0.25"))
    assert posted[-1]["budget_usd"] == 0.25
    return turn_id, env.transcript, env.ledger, env.ended


def test_drain_keeps_cap_hit_through_error_then_turn_complete(monkeypatch):
    turn_id, transcript, ledger, ended = _drive_capped_turn(
        monkeypatch, [CAP_USAGE, CAP_ERROR, CAP_COMPLETE])
    assert [ev for ev, _ in transcript] == ["turn_started", "turn_usage", "error", "turn_complete"]
    assert transcript[2][1]["error"]["error_code"] == "cap_hit"
    assert transcript[3][1] == {"stop_reason": "cap_hit"}
    assert len(ledger) == 1
    assert ledger[0]["stop_reason"] == "cap_hit"
    assert ledger[0]["usd_est"] == 0.06
    assert ledger[0]["cost_tokens"] == 12000
    assert ended == [("s1", turn_id)]


def test_drain_closes_as_cap_hit_on_eof_after_cap_hit_error(monkeypatch):
    turn_id, transcript, ledger, ended = _drive_capped_turn(monkeypatch, [CAP_USAGE, CAP_ERROR])
    assert [ev for ev, _ in transcript] == ["turn_started", "turn_usage", "error", "turn_complete"]
    assert transcript[3][1] == {"stop_reason": "cap_hit"}
    assert len(ledger) == 1
    assert ledger[0]["stop_reason"] == "cap_hit"
    assert ledger[0]["usd_est"] == 0.06
    assert ended == [("s1", turn_id)]


def test_drain_other_errors_still_terminalize_at_the_error(monkeypatch):
    other = {"type": "error", "data": {"error": {"error_code": "internal", "message": "x"}}}
    _turn_id, transcript, ledger, _ended = _drive_capped_turn(
        monkeypatch, [CAP_USAGE, other, CAP_COMPLETE])
    assert [ev for ev, _ in transcript] == ["turn_started", "turn_usage", "error"]
    assert ledger[0]["stop_reason"] == "error"


# --------------------------------------------------------------------------- #
# P4-S2c-2: durable turn budget, non-widening author cap, synchronous budgeted
# staging, author spend on success and failure, server-side per-turn grant.
# --------------------------------------------------------------------------- #
END_TURN = {"type": "turn_complete", "data": {"stop_reason": "end_turn"}}
SENTINEL = "sk-ant-test-sentinel-1234567890abcdef"
TENANT_ID = "org-budget"
AUTH = {"X-Authority-Session-Id": "s1", "X-Authority-Turn-Id": "t1"}


def test_start_turn_records_durable_budget_and_turn_budget_reads_it(monkeypatch):
    turn_id, env, posted = _drive_turn(monkeypatch, [END_TURN], budget_usd=Decimal("0.25"))
    assert env.transcript[0][0] == "turn_started"
    assert env.transcript[0][1]["budget_usd"] == "0.25"
    assert posted[-1]["budget_usd"] == 0.25
    assert turn_runner.turn_budget("t1", "s1", turn_id) == Decimal("0.25")
    assert turn_runner.turn_budget("other-tenant", "s1", turn_id) is None
    assert turn_runner.turn_budget("t1", None, turn_id) is None


def test_unbudgeted_turn_records_no_budget(monkeypatch):
    turn_id, env, posted = _drive_turn(monkeypatch, [END_TURN])
    assert "budget_usd" not in env.transcript[0][1]
    assert "budget_usd" not in posted[-1]
    assert turn_runner.turn_budget("t1", "s1", turn_id) is None


@pytest.mark.parametrize("raw,expected", [
    ("0.25", Decimal("0.25")), (0.5, Decimal("0.5")), (1, Decimal("1")),
    (Decimal("0.1"), Decimal("0.1")), (None, None), ("abc", None), ("0", None),
    ("-1", None), ("NaN", None), ("Infinity", None), (True, None), ([1], None),
])
def test_recorded_turn_budget_parses_only_finite_positive(raw, expected):
    assert turn_runner.recorded_turn_budget({"budget_usd": raw}) == expected
    assert turn_runner.recorded_turn_budget(None) is None


class _FakeService:
    def __init__(self, stage_impl=None, stage_error=None):
        self.calls: List[tuple] = []
        self._stage_impl = stage_impl
        self._stage_error = stage_error

    def stage(self, **kwargs):
        self.calls.append(("stage", kwargs))
        if self._stage_impl is not None:
            return self._stage_impl(**kwargs)
        if self._stage_error is not None:
            raise self._stage_error
        return {"receipt": {"state": "staged"}, "author_cost_usd": 0.07}

    def enqueue_stage(self, **kwargs):
        self.calls.append(("enqueue_stage", kwargs))
        return {"contract": "leaf.customization-stage-job.v1", "status": "queued", "change_set_id": "c1"}


def _author_client(monkeypatch, service, *, recorded: Any = None, patch_starts: bool = True) -> TestClient:
    tenant = deps.TenantContext(TENANT_ID, org_id=TENANT_ID, subject="auth0|u", tier="hosted_pro")
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(author_router, "customization_enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(author_router, "_customization_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(author_router, "_emit_author_event", lambda *_a, **_k: None)
    monkeypatch.setattr(deps, "stage_author_identity", lambda t, *_a, **_k: t)
    monkeypatch.setattr(author_router.agent_gate, "author_plan_mode", lambda *_a, **_k: False)
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    if patch_starts:
        starts = {("s1", "t1"): {"text": "hi", **({"budget_usd": recorded} if recorded is not None else {})}}
        monkeypatch.setattr(
            turn_runner.session_store, "turn_started_data",
            lambda sid, tid, tenant_id: (dict(starts[(sid, tid)])
                                         if tenant_id == TENANT_ID and (sid, tid) in starts else None),
        )
    app = FastAPI()
    app.include_router(author_router.router)
    app.dependency_overrides[deps.require_tenant] = lambda: tenant
    return TestClient(app)


def _post_author(client, route: str, *, headers=None, **fields):
    if route == "author":
        return client.post("/api/author", json={"description": "make a tool", **fields},
                           headers={"Idempotency-Key": "k1", **(headers or {})})
    return client.post("/api/author/stage",
                       json={"description": "make a tool", "mode": "build", "idempotency_key": "k1", **fields},
                       headers=headers or {})


ROUTES = ["author", "stage"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("bad", ["0.5", True, False, 0, -1, None, "abc", {"usd": 1}, [1]])
def test_author_routes_reject_malformed_budget(monkeypatch, route, bad):
    service = _FakeService()
    client = _author_client(monkeypatch, service)
    r = _post_author(client, route, headers=AUTH, budget_usd=bad)
    assert r.status_code == 422, r.text
    assert service.calls == []


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("requested,expected", [
    (0.10, Decimal("0.10")), (0.90, Decimal("0.25")), (None, Decimal("0.25")),
])
def test_author_budget_never_widens_the_recorded_turn_budget(monkeypatch, route, requested, expected):
    service = _FakeService()
    client = _author_client(monkeypatch, service, recorded="0.25")
    fields = {"budget_usd": requested} if requested is not None else {}
    r = _post_author(client, route, headers=AUTH, **fields)
    assert r.status_code == 200, r.text
    assert r.json()["author_cost_usd"] == 0.07
    assert [name for name, _ in service.calls] == ["stage"]
    budget = service.calls[0][1]["budget_usd"]
    assert isinstance(budget, Decimal) and budget == expected


@pytest.mark.parametrize("route", ROUTES)
def test_unbudgeted_author_keeps_the_async_queue(monkeypatch, route):
    service = _FakeService()
    client = _author_client(monkeypatch, service, recorded=None)
    r = _post_author(client, route, headers=AUTH)
    assert r.status_code == 202, r.text
    assert [name for name, _ in service.calls] == ["enqueue_stage"]
    assert "budget_usd" not in service.calls[0][1]
    assert "credential_grant" not in service.calls[0][1]


@pytest.mark.parametrize("route", ROUTES)
def test_author_budget_without_authority_is_clamped(monkeypatch, route):
    service = _FakeService()
    client = _author_client(monkeypatch, service)
    r = _post_author(client, route, budget_usd=5.0)
    assert r.status_code == 200, r.text
    assert [name for name, _ in service.calls] == ["stage"]
    assert service.calls[0][1]["budget_usd"] == Decimal("1.00")
    assert service.calls[0][1]["credential_grant"] is None


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("fields,recorded", [({"budget_usd": 0.2}, None), ({}, "0.25")])
def test_budgeted_branch_target_is_refused(monkeypatch, route, fields, recorded):
    service = _FakeService()
    client = _author_client(monkeypatch, service, recorded=recorded)
    r = _post_author(client, route, headers=AUTH, target="branch", **fields)
    assert r.status_code == 422, r.text
    assert r.json()["reason_code"] == "budget_target_unsupported"
    assert service.calls == []


def test_service_stage_refuses_budgeted_cad_targets_and_bad_budgets():
    service = CustomizationService.__new__(CustomizationService)
    for target in ("branch", "archicad"):
        with pytest.raises(CustomizationServiceError) as exc:
            service.stage(tenant=TENANT_ID, description="x", mode="build", idempotency_key="k",
                          target=target, budget_usd=Decimal("0.25"))
        assert (exc.value.code, exc.value.status_code) == ("budget_target_unsupported", 422)
    for bad in (0.25, Decimal("0"), Decimal("NaN"), "0.25"):
        with pytest.raises(CustomizationServiceError) as exc:
            service.stage(tenant=TENANT_ID, description="x", mode="build", idempotency_key="k",
                          budget_usd=bad)
        assert exc.value.code == "invalid_stage_request"


class _JsonResponse:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests_lib.HTTPError(f"HTTP {self.status_code}", response=self)


def _harness_stage_service(monkeypatch, harness_post=None) -> _FakeService:
    """A fake stage() that drives the REAL CustomizationService._harness_stage."""
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", "secret"))
    monkeypatch.setattr(customization_service.deps, "active_stage_author_subject", lambda *_a: "auth0|u")
    if harness_post is not None:
        monkeypatch.setattr(requests_lib, "post", harness_post)

    def stage_impl(**kw):
        change = SimpleNamespace(
            tenant_id=TENANT_ID, change_set_id="cs-1", author_subject="auth0|u",
            authority_session_id=kw.get("authority_session_id"),
            authority_turn_id=kw.get("authority_turn_id"),
            tool_target=None, request_description=kw["description"], change_kind="revise",
            plan_json=None, target_tool_name=None, base_commit="a" * 40,
            desired_platform_release="r1", workspace_contract_digest="d" * 64,
            idempotency_key=kw["idempotency_key"], stage_attempt=1, stage_lease_owner=None,
        )
        body = CustomizationService._harness_stage(
            None, TENANT_ID, kw["description"], change,
            budget_usd=kw.get("budget_usd"), credential_grant=kw.get("credential_grant"))
        return {"receipt": {"state": "staged"},
                "author_cost_usd": customization_service._author_cost_usd(body)}

    return _FakeService(stage_impl=stage_impl)


@pytest.mark.parametrize("route", ROUTES)
def test_harness_budget_exhaustion_surfaces_402_with_author_cost(monkeypatch, route):
    posts: List[Dict[str, Any]] = []

    def harness_post(url, **kw):
        posts.append(kw.get("json"))
        return _JsonResponse(402, {"error": {"message": "author_budget_exhausted"}, "author_cost_usd": 0.14})

    service = _harness_stage_service(monkeypatch, harness_post)
    client = _author_client(monkeypatch, service, recorded="0.25")
    r = _post_author(client, route, headers=AUTH)
    assert r.status_code == 402, r.text
    assert r.json()["author_cost_usd"] == 0.14
    assert r.json()["reason_code"] == "author_budget_exhausted"
    assert posts[-1]["budget_usd"] == 0.25


def test_harness_failure_keeps_reported_author_cost(monkeypatch):
    def harness_post(url, **kw):
        return _JsonResponse(500, {"error": {"message": "boom"}, "author_cost_usd": 0.09})

    client = _author_client(monkeypatch, _harness_stage_service(monkeypatch, harness_post), recorded="0.25")
    r = _post_author(client, "stage", headers=AUTH)
    assert r.status_code >= 500, r.text
    assert r.json()["author_cost_usd"] == 0.09


def test_service_error_author_cost_reaches_the_error_body(monkeypatch):
    error = CustomizationServiceError("author_budget_exhausted", 402)
    error.author_cost_usd = 0.12
    client = _author_client(monkeypatch, _FakeService(stage_error=error), recorded="0.25")
    r = _post_author(client, "author", headers=AUTH)
    assert r.status_code == 402, r.text
    assert r.json()["author_cost_usd"] == 0.12


def test_legacy_author_forwards_budget_and_never_falls_back_on_exhaustion(monkeypatch):
    posts: List[Dict[str, Any]] = []

    def harness_post(url, **kw):
        posts.append({"url": url, "json": kw.get("json")})
        return _JsonResponse(402, {"error": {"message": "author_budget_exhausted"}, "author_cost_usd": 0.14})

    client = _author_client(monkeypatch, _FakeService(), recorded="0.25")
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    monkeypatch.setattr(author_router, "customization_enabled", lambda *_a, **_k: False)
    monkeypatch.setattr(author_router.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(author_router.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(author_router.entitlements, "entitlements_for", lambda *_a, **_k: {"build": True})
    monkeypatch.setattr(author_router.author_quota, "enforce", lambda *_a, **_k: None)
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.invalid")
    import broker_client
    monkeypatch.setattr(broker_client, "harness_headers", lambda: {})
    monkeypatch.setattr(requests_lib, "post", harness_post)
    r = _post_author(client, "author", headers=AUTH)
    assert r.status_code == 402, r.text
    assert r.json()["author_cost_usd"] == 0.14
    assert r.json()["reason_code"] == "author_budget_exhausted"
    assert posts[-1]["url"].endswith("/author")
    assert posts[-1]["json"]["budget_usd"] == 0.25


class _GatedNdjsonResponse(_NdjsonResponse):
    def __init__(self, events: List[Dict[str, Any]], gate: threading.Event) -> None:
        super().__init__(events)
        self._gate = gate

    def iter_lines(self, decode_unicode: bool = False):
        self._gate.wait(5.0)
        yield from self._lines


def test_turn_credential_grant_is_forwarded_server_side_only_while_the_turn_is_active(
        monkeypatch, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    gate = threading.Event()
    stage_posts: List[Dict[str, Any]] = []

    def fake_post(url, **kw):
        if url.endswith("/turn"):
            return _GatedNdjsonResponse([END_TURN], gate)
        stage_posts.append(kw.get("json"))
        return _JsonResponse(200, {"receipt": "pending", "author_cost_usd": 0.05})

    client = _author_client(monkeypatch, _harness_stage_service(monkeypatch), patch_starts=False)
    env = _patch_turn_env(monkeypatch, fake_post, tenant=TENANT_ID)
    grant = {"kind": "api_key", "api_key": SENTINEL}
    turn_id = turn_runner.start_turn(TENANT_ID, "s1", text="hi", budget_usd=Decimal("0.25"),
                                     credential_grant=grant)
    try:
        assert turn_runner.active_turn_credential_grant(TENANT_ID, "s1", turn_id) == grant
        assert turn_runner.active_turn_credential_grant("other-tenant", "s1", turn_id) is None
        headers = {"X-Authority-Session-Id": "s1", "X-Authority-Turn-Id": turn_id}

        r = _post_author(client, "stage", headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["author_cost_usd"] == 0.05
        assert stage_posts[-1]["credential_grant"] == grant
        assert stage_posts[-1]["budget_usd"] == 0.25
        assert SENTINEL not in r.text

        # A client can never supply the grant: /stage forbids the field, and
        # /api/author ignores it and forwards only the server-side turn grant.
        client_grant = {"kind": "api_key", "api_key": "sk-ant-client-supplied-0000000000000"}
        r = _post_author(client, "stage", headers=headers, credential_grant=client_grant)
        assert r.status_code == 422, r.text
        r = _post_author(client, "author", headers=headers, credential_grant=client_grant)
        assert r.status_code == 200, r.text
        assert stage_posts[-1]["credential_grant"] == grant
        assert SENTINEL not in r.text
    finally:
        gate.set()
    assert env.released.wait(5.0), "relay never finalized the turn"
    assert turn_runner.active_turn_credential_grant(TENANT_ID, "s1", turn_id) is None

    r = _post_author(client, "stage", headers={"X-Authority-Session-Id": "s1", "X-Authority-Turn-Id": turn_id})
    assert r.status_code == 200, r.text
    assert "credential_grant" not in stage_posts[-1]
    assert stage_posts[-1]["budget_usd"] == 0.25

    assert SENTINEL not in json.dumps(env.transcript)
    assert SENTINEL not in json.dumps(list(env.started.values()))
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out + captured.err
    assert SENTINEL not in caplog.text


# --------------------------------------------------------------------------- #
# F13 (money path): a refused author call reports $0 or harness_not_called, so the
# harness turn meter never charges the whole remaining hold for it.
# --------------------------------------------------------------------------- #
import author_quota  # noqa: E402


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("error,status", [
    (author_quota.AuthorQuotaExceeded("hosted_pro", 2, 2, "2026-12-11"), 429),
    (author_quota.AuthorQuotaStoreError("store down"), 503),
])
def test_pre_harness_quota_refusals_mark_harness_not_called(monkeypatch, route, error, status):
    client = _author_client(monkeypatch, _FakeService(stage_error=error), recorded="0.25")
    r = _post_author(client, route, headers=AUTH)
    assert r.status_code == status, r.text
    assert r.json()["harness_not_called"] is True


def test_customization_gate_auth_off_marks_harness_not_called(monkeypatch):
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    denied = author_router._customization_gate(5, TENANT_ID)
    assert denied is not None and denied.status_code == 503
    body = json.loads(denied.body)
    assert body["reason_code"] == "customization_auth_required"
    assert body["harness_not_called"] is True


@pytest.mark.parametrize("route", ROUTES)
def test_unconfigured_harness_url_marks_harness_not_called(monkeypatch, route):
    posts: List[Any] = []
    service = _harness_stage_service(monkeypatch, lambda url, **kw: posts.append(url))
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("", ""))
    client = _author_client(monkeypatch, service, recorded="0.25")
    r = _post_author(client, route, headers=AUTH)
    assert r.status_code == 503, r.text
    assert r.json()["harness_not_called"] is True
    assert posts == []


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("status,body", [
    (400, {"error": {"message": "bad"}}),
    (401, {"grant_required": True, "error": {"message": "no grant"}}),
    (403, {"error": {"message": "disabled"}}),
    (409, {"error": {"message": "authority"}}),
    (429, {"errorCode": "llm_quota_exhausted"}),
    (422, {"error": {"message": "budget_usd is only supported for studio authoring"}}),
])
def test_pre_model_harness_refusal_reports_zero_author_cost(monkeypatch, route, status, body):
    service = _harness_stage_service(monkeypatch, lambda url, **kw: _JsonResponse(status, body))
    client = _author_client(monkeypatch, service, recorded="0.25")
    r = _post_author(client, route, headers=AUTH)
    assert r.status_code >= 400, r.text
    assert r.json()["author_cost_usd"] == 0.0


@pytest.mark.parametrize("route", ROUTES)
def test_unknown_harness_5xx_without_cost_still_omits_author_cost(monkeypatch, route):
    service = _harness_stage_service(
        monkeypatch, lambda url, **kw: _JsonResponse(500, {"error": {"message": "boom"}}))
    client = _author_client(monkeypatch, service, recorded="0.25")
    r = _post_author(client, route, headers=AUTH)
    assert r.status_code >= 500, r.text
    assert "author_cost_usd" not in r.json()


def test_harness_5xx_telemetry_cost_surfaces_as_author_cost(monkeypatch):
    service = _harness_stage_service(monkeypatch, lambda url, **kw: _JsonResponse(
        500, {"error": {"message": "boom"}, "telemetry": {"total_cost_usd": 0.11}}))
    client = _author_client(monkeypatch, service, recorded="0.25")
    r = _post_author(client, "stage", headers=AUTH)
    assert r.status_code >= 500, r.text
    assert r.json()["author_cost_usd"] == 0.11
