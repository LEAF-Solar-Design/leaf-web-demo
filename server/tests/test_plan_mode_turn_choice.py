"""Per-turn Plan choice narrows the tenant rollout on the live message path."""
import pytest

import context_packet
from test_sessions_router import (  # noqa: F401 - shared real route/harness fixtures
    agent_env, client, stub, wired, _h, _new_session, _wait_terminal,
)


@pytest.fixture(autouse=True)
def packet_inputs(monkeypatch):
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setenv("LEAF_STUDIO_INLINE_REVIEW", "off")
    monkeypatch.setattr(context_packet, "_visible_tools", lambda tenant: [])
    monkeypatch.setattr(context_packet, "_active_jobs", lambda tenant: [])
    monkeypatch.setattr(context_packet, "_grant_status", lambda *a, **k: {"kind": "missing"})


@pytest.mark.parametrize("rollout,choice,expected", [
    ("all", True, True),
    ("all", False, False),
    ("all", None, True),
    ("off", True, False),
])
def test_packet_plan_mode_is_rollout_and_turn_choice(monkeypatch, rollout, choice, expected):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", rollout)
    kwargs = {} if choice is None else {"plan_mode": choice}
    packet = context_packet.build_packet(
        "tenant-a", "drawing-a", entitlements_override={},
        project_without_drawing=True, **kwargs,
    )
    assert packet.get("inline_authoring", {}).get("plan_mode", False) is expected
    if rollout == "off":
        assert "inline_authoring" not in packet  # keep absent-client wire shape


@pytest.mark.parametrize("rollout,choice,expected", [
    ("all", True, True),
    ("all", False, False),
    ("all", None, True),
    ("off", True, False),
])
def test_messages_carry_plan_choice_into_harness_packet(client, wired, monkeypatch,
                                                       rollout, choice, expected):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", rollout)
    _, state = wired
    session = _new_session()
    body = {"text": "inspect the drawing"}
    if choice is not None:
        body["plan_mode"] = choice
    response = client.post(
        f"/api/sessions/{session['session_id']}/messages",
        json=body, headers=_h(session["tenant_id"]),
    )
    assert response.status_code == 202, response.text
    _wait_terminal(session["session_id"])
    forwarded = state.bodies[0]
    assert "plan_mode" not in forwarded  # choice rides only in the context packet
    inline = forwarded["context_packet"].get("inline_authoring", {})
    assert inline.get("plan_mode", False) is expected


@pytest.mark.parametrize("choice", ["true", "false", 1, 0, [], {}])
def test_messages_reject_non_boolean_plan_choice(client, wired, choice):
    _, state = wired
    session = _new_session()
    response = client.post(
        f"/api/sessions/{session['session_id']}/messages",
        json={"text": "inspect the drawing", "plan_mode": choice},
        headers=_h(session["tenant_id"]),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["error_code"] == "BAD_PARAMS"
    assert state.hits == 0


@pytest.mark.parametrize("choice", [True, False])
def test_queued_message_keeps_plan_choice(client, wired, monkeypatch, choice):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    _, state = wired
    session = _new_session()
    path = f"/api/sessions/{session['session_id']}/messages"
    headers = _h(session["tenant_id"])
    state.release.clear()
    try:
        first = client.post(path, json={"text": "first turn"}, headers=headers)
        assert first.status_code == 202, first.text
        queued = client.post(path, json={
            "text": "queued turn", "queue": True, "plan_mode": choice,
        }, headers=headers)
        assert queued.status_code == 202, queued.text
        assert queued.json()["status"] == "queued"
    finally:
        state.release.set()
    _wait_terminal(session["session_id"], n=2)
    assert len(state.bodies) == 2
    assert state.bodies[1]["context_packet"]["inline_authoring"]["plan_mode"] is choice


def test_plan_confirm_carries_kind_and_preserves_plan_mode(client, wired, monkeypatch):
    import session_store
    import turn_runner

    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    _, state = wired
    session = _new_session()
    sid = session["session_id"]
    tid = session["tenant_id"]
    session_store.create_approval(
        confirmation_id="plan-confirm-1", session_id=sid, tenant_id=tid,
        turn_id="propose-turn-1", tool=None, params=None, capability=None,
        rationale=None, kind="propose_build_plan", payload=None, ttl_s=1800,
    )
    assert session_store.decide_approval("plan-confirm-1", True, by=tid) == "recorded"

    response = client.post(
        f"/api/sessions/{sid}/messages",
        json={"confirm": {"confirmationId": "plan-confirm-1", "approved": True}, "plan_mode": False},
        headers=_h(tid),
    )
    assert response.status_code == 202, response.text
    turn_id = response.json()["turn_id"]
    _wait_terminal(sid)

    forwarded = state.bodies[0]
    assert forwarded["confirm"]["confirmation_id"] == "plan-confirm-1"
    assert forwarded["confirm"]["approved"] is True
    assert forwarded["confirm"]["kind"] == "propose_build_plan"
    assert forwarded["context_packet"]["inline_authoring"]["plan_mode"] is True
    assert turn_runner.turn_plan_choice(tid, sid, turn_id) is True


def test_plan_confirm_denial_carries_kind_and_feedback(client, wired, monkeypatch):
    import session_store

    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    _, state = wired
    session = _new_session()
    sid = session["session_id"]
    tid = session["tenant_id"]
    session_store.create_approval(
        confirmation_id="plan-deny-1", session_id=sid, tenant_id=tid,
        turn_id="propose-turn-2", tool=None, params=None, capability=None,
        rationale=None, kind="propose_build_plan", payload=None, ttl_s=1800,
    )
    assert session_store.decide_approval("plan-deny-1", False, by=tid) == "recorded"

    response = client.post(
        f"/api/sessions/{sid}/messages",
        json={"confirm": {"confirmationId": "plan-deny-1", "approved": False, "feedback": "Keep planning"}},
        headers=_h(tid),
    )
    assert response.status_code == 202, response.text
    _wait_terminal(sid)

    forwarded = state.bodies[0]
    assert forwarded["confirm"]["kind"] == "propose_build_plan"
    assert forwarded["confirm"]["approved"] is False
    assert forwarded["confirm"]["feedback"] == "Keep planning"
