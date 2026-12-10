"""P4-S2 per-turn USD budget: the app clamps budget_usd to LEAF_TURN_BUDGET_MAX_USD
(money path; the clamp must never widen), forwards it to the harness only when
present, and rejects a malformed value with 422 at the request boundary."""
from __future__ import annotations

import json
import math
import sys
import threading
from decimal import Decimal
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


def _drive_capped_turn(monkeypatch, events: List[Dict[str, Any]]):
    """start_turn against a mocked NDJSON harness stream; returns (transcript, ledger, ended)."""
    transcript: List[tuple] = []
    ledger: List[Dict[str, Any]] = []
    ended: List[tuple] = []
    released = threading.Event()
    posted: List[Dict[str, Any]] = []

    def fake_post(url, *, data=None, **_kw):
        posted.append(json.loads(data))
        return _NdjsonResponse(events)

    def fake_end_turn(session_id, turn_id):
        ended.append((session_id, turn_id))

    def fake_kick_queued(_session_id):
        # The LAST step of terminal finalization: the relay is done with every
        # patched seam once this runs, so monkeypatch teardown cannot race it.
        released.set()

    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(turn_runner.requests, "post", fake_post)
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
        lambda sid: {"session_id": sid, "tenant_id": "t1", "drawing_id": "dwg-1", "model": None},
    )
    monkeypatch.setattr(turn_runner.session_store, "try_begin_turn", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        turn_runner.session_store, "append_event",
        lambda sid, tid, ev_type, data: transcript.append((ev_type, data)) or len(transcript),
    )
    monkeypatch.setattr(turn_runner.session_store, "end_turn", fake_end_turn)

    turn_id = turn_runner.start_turn("t1", "s1", text="hi", budget_usd=Decimal("0.25"))
    assert released.wait(5.0), "relay never finalized the turn"
    assert posted[-1]["budget_usd"] == 0.25
    return turn_id, transcript, ledger, ended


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
