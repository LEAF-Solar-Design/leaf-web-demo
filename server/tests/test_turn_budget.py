"""P4-S2 per-turn USD budget: the app clamps budget_usd to LEAF_TURN_BUDGET_MAX_USD
(money path; the clamp must never widen), forwards it to the harness only when
present, and rejects a malformed value with 422 at the request boundary."""
from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import deps  # noqa: E402
import turn_runner  # noqa: E402
from routers import sessions as sessions_router  # noqa: E402

ENV = "LEAF_TURN_BUDGET_MAX_USD"


def test_clamp_uses_default_max_when_env_absent(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert turn_runner.clamp_turn_budget(None) is None
    assert turn_runner.clamp_turn_budget(0.25) == 0.25
    assert turn_runner.clamp_turn_budget(5) == 1.0
    assert turn_runner.clamp_turn_budget(1e9) == 1.0


def test_clamp_honours_env_max_and_never_widens_on_bad_env(monkeypatch):
    monkeypatch.setenv(ENV, "0.5")
    assert turn_runner.clamp_turn_budget(2.0) == 0.5
    assert turn_runner.clamp_turn_budget(0.1) == 0.1
    for bad in ("abc", "-1", "0", "inf", "nan", " "):
        monkeypatch.setenv(ENV, bad)
        assert turn_runner.turn_budget_max_usd() == turn_runner.TURN_BUDGET_MAX_USD_DEFAULT
        assert turn_runner.clamp_turn_budget(50) == turn_runner.TURN_BUDGET_MAX_USD_DEFAULT


@pytest.mark.parametrize("bad", [0, -1, -0.01, True, "1", math.nan, math.inf, [1]])
def test_clamp_rejects_invalid(bad):
    with pytest.raises(ValueError):
        turn_runner.clamp_turn_budget(bad)


def test_forward_absent_leaves_payload_unchanged_and_present_is_clamped(monkeypatch):
    monkeypatch.setenv(ENV, "0.75")
    payload: Dict[str, Any] = {"tenant_id": "t", "text": "hi"}
    before = dict(payload)
    turn_runner.forward_turn_budget(payload, None)
    assert payload == before
    turn_runner.forward_turn_budget(payload, 3.0)
    assert payload == {**before, "budget_usd": 0.75}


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
    assert calls[-1]["budget_usd"] == 0.40
    r = client.post("/api/sessions/s1/messages", json={"text": "hi", "budget_usd": 0.1})
    assert r.status_code == 202, r.text
    assert calls[-1]["budget_usd"] == 0.1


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
