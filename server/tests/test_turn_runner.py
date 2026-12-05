"""
Binary acceptance for server/turn_runner.py (S3 lane — Turn-engine API v1).

Spins a stdlib http.server stub that speaks real HTTP/1.1 chunked
`application/x-ndjson` (so the streaming relay is exercised against an actual
socket, not a mock), and asserts:

  (a) a normal streamed turn lands every relayed event with monotonic seq,
      and the CAS is released (active_turn_id back to None) on turn_complete.
  (b) a `confirmation_required` event (paired with the preceding
      `proposed_run` by confirmation_id) creates an `approvals` row whose TTL
      matches SESSIONS_APPROVAL_TTL_S.
  (c) an immediate 401 (grant_required), 429 (llm_quota_exhausted /
      llm_rate_limited), and connection-refused all raise TurnRejected with
      the right (status_code, error_code) and release the CAS.
  (d) try_begin_turn loss -> TurnBusy, with NO HTTP call made.
  (e) an unknown session_id -> TurnRejected(404, session_not_found).
  (f) a stub that streams data but never sends turn_complete -> the
      TURN_MAX_S watchdog appends turn_complete{stop_reason:'timeout'} and
      releases the CAS — and reports that SAME terminal event whether the
      watchdog or the drain thread got there first.

      The two race for one condition, and the race is not winnable by
      widening a budget: the drain thread is started first, its socket read
      timeout is also TURN_MAX_S, and urllib3 restarts that timeout on every
      chunk, so any fixed margin is only a scheduling allowance. They are
      therefore made to AGREE on a shared deadline rather than raced —
      `_drain_terminal`, asserted directly by
      `test_drain_failure_past_the_deadline_reports_timeout_not_error` and
      its before-the-deadline control, with no threads or wall clock in the
      loop. The behavioral cases below then assert the observable outcome:
      a stalled stream and a harness silent from the first byte both
      terminalize as turn_complete{stop_reason:'timeout'}, exactly once.

      An earlier revision of this file claimed the ordering was "proven by
      construction" from chunk arrival times. It was not: the separation was
      only ever `last_chunk_time - turn_start`, which the HARNESS controls,
      not this module. On a loaded host the stub's own server thread starves,
      chunks stop arriving, the margin collapses to zero and the terminal
      event became a scheduling coin flip.
  (g) the arbitration MECHANISM, not just its two decision functions:
      `resolve()` is evaluated INSIDE the one-shot lock, and `_eof_terminal`
      is actually WIRED into `_drain`'s `finally:` leg. Both properties are
      invisible to (f) — the helpers are pure functions and keep passing when
      the call moves out of the critical section or disappears entirely. These
      drive `_spawn_relay` directly with a fake response and a captured-thread
      `threading` stand-in, so the drain and the watchdog interleave in a
      FIXED order across a real barrier rather than by wall clock.

Run:  cd server && python -m pytest tests/test_turn_runner.py -q
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

# route the sessions SQLite DB to a throwaway dir BEFORE session_store is
# imported anywhere (module reads SESSIONS_DB once, at import time — same
# posture as JOBS_DB; see tests/test_session_store.py).
os.environ.setdefault("SESSIONS_DB", str(Path(tempfile.mkdtemp(prefix="turnrunner-sessions-")) / "sessions.db"))

import session_store  # noqa: E402
import turn_runner  # noqa: E402
import deps  # noqa: E402
from envelopes import ErrorCode  # noqa: E402
from _drawing_provision import drawing_store as drawing_env, provision_drawing  # noqa: E402


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-haiku-4-5"])
def test_admits_haiku_spine_models(model):
    assert turn_runner.is_allowed_model(model)


# =========================================================================== #
# stub harness — real HTTP/1.1 chunked application/x-ndjson streaming
# =========================================================================== #
class _TurnStub(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # class-level script config, reset per-fixture
    IMMEDIATE_STATUS: Optional[int] = None     # non-stream short-circuit (401/429/etc.)
    IMMEDIATE_BODY: Dict[str, Any] = {}
    SCRIPT: List[Dict[str, Any]] = []          # list of {"type","data"} NDJSON events
    CHUNK_DELAY_S: float = 0.0                 # sleep between chunks (proves incremental streaming)
    SEND_TERMINATOR: bool = True               # False -> never send the final 0-chunk (hang)
    LAST_BODY: Optional[Dict[str, Any]] = None
    LAST_RAW: Optional[bytes] = None

    def _write_chunk(self, raw: bytes) -> None:
        self.wfile.write(f"{len(raw):x}\r\n".encode("ascii") + raw + b"\r\n")
        self.wfile.flush()

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length", 0) or 0)
        body = self.rfile.read(length)
        # The RAW bytes, kept so a test can assert how the app ENCODED them
        # and not merely what they decode to. The ASCII-escaping defect was
        # invisible to anything that only looked at the parsed object.
        type(self).LAST_RAW = body
        try:
            type(self).LAST_BODY = json.loads(body or b"{}")
        except Exception:
            type(self).LAST_BODY = None

        cls = type(self)
        if cls.IMMEDIATE_STATUS is not None:
            raw = json.dumps(cls.IMMEDIATE_BODY).encode("utf-8")
            self.send_response(cls.IMMEDIATE_STATUS)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for ev in cls.SCRIPT:
            line = (json.dumps(ev) + "\n").encode("utf-8")
            self._write_chunk(line)
            if cls.CHUNK_DELAY_S:
                time.sleep(cls.CHUNK_DELAY_S)
        if cls.SEND_TERMINATOR:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        # else: deliberately hang — never send the terminating 0-chunk.

    def log_message(self, *a):  # silence
        return


@pytest.fixture
def turn_stub():
    _TurnStub.IMMEDIATE_STATUS = None
    _TurnStub.IMMEDIATE_BODY = {}
    _TurnStub.SCRIPT = []
    _TurnStub.CHUNK_DELAY_S = 0.0
    _TurnStub.SEND_TERMINATOR = True
    _TurnStub.LAST_BODY = None
    _TurnStub.LAST_RAW = None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TurnStub)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", _TurnStub
    finally:
        srv.shutdown()


def _free_closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _new_session(tenant_id: str = "tenant-a", drawing_id: Optional[str] = None) -> Dict[str, Any]:
    drawing_id = drawing_id or f"dwg-{threading.get_ident()}-{time.time_ns()}"
    provision_drawing(tenant_id, drawing_id)
    return session_store.get_or_create_session(tenant_id, drawing_id)


def _wait_until(predicate, timeout_s: float = 3.0, poll_s: float = 0.02):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(poll_s)
    return predicate()


@pytest.mark.parametrize("owner", ["tenant-b", None])
def test_legacy_unreadable_drawing_rejected_before_any_turn_effect(monkeypatch, owner):
    drawing = f"unreadable-{owner or 'missing'}"
    if owner is not None:
        provision_drawing(owner, drawing)
    sess = session_store.get_or_create_session("tenant-a", drawing)
    sid = sess["session_id"]
    before = session_store.recent_events(sid, 100)
    monkeypatch.setattr(turn_runner.requests, "post",
                        lambda *_a, **_k: pytest.fail("harness called"))
    monkeypatch.setattr(turn_runner.context_packet, "build_packet",
                        lambda *_a, **_k: pytest.fail("drawing context built"))
    monkeypatch.setattr(session_store, "try_begin_turn",
                        lambda *_a, **_k: pytest.fail("turn claimed"))
    monkeypatch.setattr(turn_runner.request_journal, "begin_request_and_turn",
                        lambda *_a, **_k: pytest.fail("journal turn claimed"))
    with pytest.raises(turn_runner.TurnRejected) as caught:
        turn_runner.start_turn("tenant-a", sid, text="make a tool")
    assert caught.value.status_code == 404
    assert caught.value.error_code == ErrorCode.SESSION_NOT_FOUND
    assert caught.value.pre_harness is True
    assert caught.value.turn_id is None
    assert session_store.get_session(sid) == sess
    assert session_store.recent_events(sid, 100) == before


@pytest.mark.parametrize("drawing", ["owned-turn-drawing", "rooftop_demo", "rooftop-demo", "demo"])
def test_readable_drawing_checked_once_and_forwarded(monkeypatch, turn_stub, drawing):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]
    if drawing == "owned-turn-drawing":
        provision_drawing("tenant-readable", drawing)
    sess = session_store.get_or_create_session("tenant-readable", drawing)
    real_check = turn_runner.drawing_access.standalone_drawing_readable
    checks = []

    def readable(*args):
        checks.append(args)
        return real_check(*args)

    monkeypatch.setattr(turn_runner.drawing_access, "standalone_drawing_readable", readable)
    turn = turn_runner.start_turn("tenant-readable", sess["session_id"], text="make a tool")
    assert _wait_until(lambda: session_store.get_session(sess["session_id"])["active_turn_id"] is None)
    assert checks == [("tenant-readable", drawing)]
    assert stub.LAST_BODY["drawing_id"] == drawing
    assert session_store.recent_events(sess["session_id"], 100)[-1]["turn_id"] == turn


@pytest.fixture
def authority_clock(monkeypatch):
    clock = [1000.0]
    timers = []
    monkeypatch.setenv("TURN_MAX_S", "300")

    class Timer:
        def __init__(self, interval, function):
            self.interval, self.function = interval, function
            self.cancelled = False
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(turn_runner.threading, "Timer", Timer)
    monkeypatch.setattr(turn_runner.time, "time", lambda: clock[0])
    monkeypatch.setattr(turn_runner.request_journal, "enabled", lambda: False)
    monkeypatch.setattr(turn_runner.requests, "post", lambda *_a, **_k: pytest.fail("converse called"))
    monkeypatch.setattr(turn_runner.context_packet, "build_packet", lambda *_a, **_k: pytest.fail("context built"))
    yield clock, timers
    for turn_id in list(turn_runner._stage_authority_timers):
        turn_runner._stage_authority_timers.pop(turn_id).cancel()
        turn_runner._drop_canceller(turn_id)


@pytest.mark.parametrize("finish", ["success", "cancel", "orphan", "expiry"])
def test_dedicated_authority_has_no_model_and_bounded_terminal(authority_clock, finish):
    clock, timers = authority_clock
    tenant = deps.TenantContext("tenant-authority", tier="hosted_pro", subject="author")
    session = _new_session(str(tenant), drawing_id=f"authority-{finish}")
    sid = session["session_id"]
    turn = turn_runner.start_turn(
        tenant, sid, text="make a tool",
        classifier_hint={"source": "author_panel", "purpose": "stage_authority"},
    )
    assert session_store.active_turn_subject(sid, turn, str(tenant), 300) == "author"
    assert not turn_runner.finish_stage_authority("another-tenant", sid, turn, "author")
    assert not turn_runner.finish_stage_authority(str(tenant), sid, turn, "another-author")
    if finish == "success":
        assert turn_runner.finish_stage_authority(str(tenant), sid, turn, "author")
    elif finish in {"cancel", "orphan"}:
        if finish == "orphan":
            turn_runner._drop_canceller(turn)
        assert turn_runner.request_cancel(tenant, sid, turn) == "cancelled"
    else:
        clock[0] += 301
        assert session_store.active_turn_subject(sid, turn, str(tenant), 300) is None
        timers[0].function()
    assert session_store.get_session(sid)["active_turn_id"] is None
    assert not turn_runner.finish_stage_authority(str(tenant), sid, turn, "author")
    assert session_store.try_begin_turn(sid, "replacement", 300, subject="author")
    session_store.append_event(sid, "replacement", "turn_started", {"text": "ordinary"})
    assert not turn_runner.finish_stage_authority(str(tenant), sid, turn, "author")
    assert not turn_runner.finish_stage_authority(str(tenant), sid, "replacement", "author")
    assert session_store.get_session(sid)["active_turn_id"] == "replacement"
    session_store.end_turn(sid, "replacement")


def test_authority_journal_replay_preserves_deadline_and_finishes_bookkeeping(
    authority_clock, monkeypatch,
):
    clock, timers = authority_clock
    tenant = deps.TenantContext("tenant-authority-journal", tier="hosted_pro", subject="author")
    sid = _new_session(str(tenant), drawing_id="journal-authority")["session_id"]
    claims, terminal = [], []
    monkeypatch.setattr(turn_runner.request_journal, "enabled", lambda: True)

    def begin(request_id, turn_id, **kwargs):
        claims.append(request_id)
        return session_store.try_begin_turn(sid, turn_id, 300, subject=kwargs["subject"])

    monkeypatch.setattr(turn_runner.request_journal, "begin_request_and_turn", begin)
    monkeypatch.setattr(turn_runner.request_journal, "finish_turn", lambda *a, **k: terminal.append((a, k)))
    monkeypatch.setattr(turn_runner.request_journal, "claim_next_queued_and_turn", lambda **_k: None)
    hint = {"source": "author_panel", "purpose": "stage_authority"}
    turn = turn_runner.start_turn(tenant, sid, text="tool", classifier_hint=hint, request_id="request")
    clock[0] += 120
    assert turn_runner.start_turn(
        tenant, sid, text="tool", classifier_hint=hint, request_id="request",
        turn_id=turn, journal_claimed=True,
    ) == turn
    assert claims == ["request"]
    assert timers[0].cancelled
    assert timers[1].interval == pytest.approx(180)
    assert session_store.turn_started_data(sid, turn, str(tenant))["stage_authority"] is True
    assert turn_runner.finish_stage_authority(str(tenant), sid, turn, "author")
    assert len(terminal) == 1
    assert terminal[0][1]["state"] == "completed"


# =========================================================================== #
# (a) happy path — monotonic seq, CAS released on turn_complete
# =========================================================================== #
def test_start_turn_posts_context_packet_once_per_turn(monkeypatch, turn_stub, tmp_path):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_CONVERSE_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(deps, "all_tools", lambda tid=None: [])
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]
    sess = _new_session("tenant-packet")
    build = turn_runner.context_packet.build_packet
    calls = []

    def record(*args, **kwargs):
        packet = build(*args, **kwargs)
        calls.append((args, kwargs, packet))
        return packet

    monkeypatch.setattr(turn_runner.context_packet, "build_packet", record)
    hint = {"lane": "run", "tool": "count-by-layer"}
    for i in range(2):
        turn_runner.start_turn("tenant-packet", sess["session_id"],
                               text=f"turn {i}", classifier_hint=hint)
        assert _wait_until(lambda: session_store.get_session(sess["session_id"])["active_turn_id"] is None)
        assert len(calls) == i + 1
        args, kwargs, packet = calls[-1]
        assert args == ("tenant-packet", sess["drawing_id"])
        assert kwargs["grant_timeout_s"] == turn_runner.CONTEXT_PACKET_GRANT_TIMEOUT_S == 2.0
        assert kwargs["classifier_hint"] == hint
        assert stub.LAST_BODY["context_packet"] == packet
        assert packet["drawing"]["id"] == sess["drawing_id"]
        assert packet["classifier_hint"] == hint
        assert "classifier_hint" not in stub.LAST_BODY


def test_start_turn_context_packet_carries_verified_viewer_subject(monkeypatch, turn_stub, tmp_path):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_CONVERSE_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(deps, "all_tools", lambda tid=None: [])
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]
    sess = _new_session("tenant-packet")
    build = turn_runner.context_packet.build_packet
    calls = []

    def record(*args, **kwargs):
        calls.append(kwargs)
        return build(*args, **kwargs)

    monkeypatch.setattr(turn_runner.context_packet, "build_packet", record)
    turn_runner.start_turn("tenant-packet", sess["session_id"], text="hello", subject="auth0|packet-viewer")
    assert _wait_until(lambda: session_store.get_session(sess["session_id"])["active_turn_id"] is None)
    assert len(calls) == 1
    assert calls[0]["viewer_subject"] == "auth0|packet-viewer"


@pytest.mark.parametrize("queued", [False, True])
def test_start_turn_context_packet_uses_entitlement_snapshot(monkeypatch, turn_stub, tmp_path, queued):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_CONVERSE_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(deps, "all_tools", lambda tid=None: [])
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]
    tenant = deps.TenantContext("tenant-packet-snapshot", tier="restricted",
                                roles=("packet-reader",), elevated=True)
    sess = _new_session(str(tenant))
    expected = turn_runner.entitlements.entitlements_for("restricted", tenant.roles, True)
    kwargs = {"entitlement_tier": "restricted", "entitlement_roles": tenant.roles,
              "entitlement_elevated": True} if queued else {}
    tier_calls, role_calls = [], []
    capability_calls = []
    entitlements_for = turn_runner.entitlements.entitlements_for
    resolve_tier = turn_runner.entitlements.resolve_tier
    resolve_roles = turn_runner.entitlements.resolve_roles

    def tier(value):
        tier_calls.append(value)
        assert value is tenant, "must not re-resolve a flattened tenant id"
        return resolve_tier(value)

    def roles(value):
        role_calls.append(value)
        assert value is tenant, "must not re-resolve a flattened tenant id"
        return resolve_roles(value)

    def capabilities(tier, roles=(), elevated=False):
        capability_calls.append((tier, roles, elevated))
        return entitlements_for(tier, roles, elevated)

    monkeypatch.setattr(turn_runner.entitlements, "resolve_tier", tier)
    monkeypatch.setattr(turn_runner.entitlements, "resolve_roles", roles)
    monkeypatch.setattr(turn_runner.entitlements, "entitlements_for", capabilities)
    turn_runner.start_turn(str(tenant) if queued else tenant, sess["session_id"],
                           text="hello", **kwargs)
    assert _wait_until(lambda: session_store.get_session(sess["session_id"])["active_turn_id"] is None)
    assert stub.LAST_BODY["context_packet"]["entitlements"] == expected
    assert expected["run_write"] is False
    assert capability_calls[0] == ("restricted", tenant.roles, True)
    assert len(tier_calls) == len(role_calls) == (0 if queued else 1)


@pytest.mark.parametrize("error", [RuntimeError, ValueError])
def test_start_turn_omits_context_packet_when_build_fails(monkeypatch, turn_stub, capsys, error):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_CONVERSE_HARNESS_URL", url)
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise error("sensitive detail must not be logged")

    monkeypatch.setattr(turn_runner.context_packet, "build_packet", fail)
    sess = _new_session("tenant-packet-failure")
    turn_runner.start_turn("tenant-packet-failure", sess["session_id"], text="hello")
    assert _wait_until(lambda: session_store.get_session(sess["session_id"])["active_turn_id"] is None)
    assert len(calls) == 1
    assert "context_packet" not in stub.LAST_BODY
    assert stub.LAST_BODY["text"] == "hello"
    # Only this row's own line is asserted: another thread may log an unrelated [leaf-agent] line
    # while stderr is captured (native CI build a392ddbd, 2026-09-30).
    err = capsys.readouterr().err
    assert "sensitive detail must not be logged" not in err
    assert [line for line in err.splitlines() if line.startswith("[leaf-agent] context packet")] == [
        f"[leaf-agent] context packet omitted: {error.__name__}",
    ]


def test_start_turn_context_packet_never_carries_byo_secret(monkeypatch, turn_stub, tmp_path):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_CONVERSE_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(deps, "all_tools", lambda tid=None: [])
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]
    secret = "sk-ant-api03-FAKE-packet-secret-never-forward"

    class GrantStatus:
        def json(self):
            return {"linked": True, "kind": "api_key", "api_key": secret}

        def iter_content(self, chunk_size=8192):
            yield json.dumps(self.json()).encode("utf-8")

        def close(self):
            pass

    monkeypatch.setattr(turn_runner.requests, "get", lambda *a, **k: GrantStatus())
    sess = _new_session("tenant-packet-secret")
    turn_runner.start_turn(
        "tenant-packet-secret", sess["session_id"], text=f"inspect {secret}",
        classifier_hint={"rationale": f"inspect {secret}", "nested": [{"value": secret}]},
        credential_grant={"kind": "api_key", "api_key": secret},
    )
    assert _wait_until(lambda: session_store.get_session(sess["session_id"])["active_turn_id"] is None)
    packet = stub.LAST_BODY["context_packet"]
    assert secret not in json.dumps(packet)
    assert packet["grant"] == {"kind": "api_key", "degraded": False}
    assert packet["classifier_hint"]["nested"][0]["value"] != secret
    assert "classifier_hint" not in stub.LAST_BODY


def test_streamed_turn_lands_events_with_monotonic_seq_and_releases_cas(monkeypatch, turn_stub):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")

    stub.SCRIPT = [
        {"type": "text_delta", "data": {"text": "Hello"}},
        {"type": "text_delta", "data": {"text": " world"}},
        {"type": "tool_call", "data": {"tool": "panel_count", "args_summary": "{}"}},
        {"type": "tool_result", "data": {"tool": "panel_count", "ok": True, "summary": "42 panels"}},
        {"type": "turn_usage", "data": {"cost_tokens": 123}},
        {"type": "turn_complete", "data": {"stop_reason": "end_turn"}},
    ]
    stub.CHUNK_DELAY_S = 0.02

    sess = _new_session("tenant-mono")
    session_id = sess["session_id"]

    turn_id = turn_runner.start_turn("tenant-mono", session_id, text="how many panels?")
    assert turn_id

    ok = _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None)
    assert ok, "CAS was never released after turn_complete"

    events = session_store.recent_events(session_id, 100)
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs) and seqs == list(range(1, len(seqs) + 1)), seqs

    types = [e["type"] for e in events]
    assert types[0] == "turn_started"
    assert types[-1] == "turn_complete"
    assert "text_delta" in types and "tool_call" in types and "tool_result" in types

    assert events[0]["data"] == {"text": "how many panels?"}
    assert all(e["turn_id"] == turn_id for e in events)

    # the exact ConverseTurnInput the harness received
    body = stub.LAST_BODY
    assert body["tenant_id"] == "tenant-mono"
    assert body["session_id"] == session_id
    assert body["turn_id"] == turn_id
    assert body["drawing_id"] == sess["drawing_id"]
    assert body["text"] == "how many panels?"
    assert body["messages"] == []
    assert "confirm" not in body


# =========================================================================== #
# (b) confirmation_required -> approvals row with the right TTL, sourced
#     from the preceding proposed_run
# =========================================================================== #
def test_confirmation_required_creates_approval_row_with_ttl(monkeypatch, turn_stub):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    monkeypatch.setenv("SESSIONS_APPROVAL_TTL_S", "7")

    stub.SCRIPT = [
        {"type": "proposed_run", "data": {"confirmation_id": "cid-1", "tool": "drawing.write",
                                          "params": {"x": 1}, "capability": "drawing.write",
                                          "rationale": "move a panel"}},
        {"type": "confirmation_required", "data": {"confirmation_id": "cid-1", "kind": "run",
                                                    "payload": {"note": "confirm?"}}},
        {"type": "turn_complete", "data": {"stop_reason": "awaiting_approval"}},
    ]

    sess = _new_session("tenant-approve")
    session_id = sess["session_id"]
    turn_id = turn_runner.start_turn("tenant-approve", session_id, text="move panel A2")

    ok = _wait_until(lambda: session_store.get_approval("cid-1") is not None)
    assert ok, "approval row was never created"

    approval = session_store.get_approval("cid-1")
    assert approval["session_id"] == session_id
    assert approval["tenant_id"] == "tenant-approve"
    assert approval["turn_id"] == turn_id
    assert approval["tool"] == "drawing.write"
    assert approval["params"] == {"x": 1}
    assert approval["capability"] == "drawing.write"
    assert approval["rationale"] == "move a panel"
    # Since the spine unification (census #12 chip 1) the row is created at
    # proposed_run — race-free with the chip becoming client-visible — so its
    # metadata comes from the PROPOSAL; confirmation_required's kind/payload
    # stay on the transcript event (which is what UIs render), and its
    # duplicate create is a swallowed no-op. No production code reads the
    # row's kind/payload (consume uses tool/params/capability).
    assert approval["kind"] == "run_capability"
    assert approval["payload"] is None
    assert approval["decided"] is False

    ttl = approval["expires_at"] - approval["created_at"]
    assert abs(ttl - 7.0) < 0.5, ttl

    _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None)


def test_plan_proposed_creates_plan_approval_row(monkeypatch, turn_stub):
    """Plan mode emits plan_proposed alone; without a row the plan card's
    Approve 404s (staging walk 2026-11-21)."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")

    stub.SCRIPT = [
        {"type": "plan_proposed", "data": {"confirmation_id": "cid-plan-1",
                                           "plan": {"title": "spiral"},
                                           "plan_digest": "d", "revision": 1}},
        {"type": "turn_complete", "data": {"stop_reason": "awaiting_approval"}},
    ]

    sess = _new_session("tenant-plan")
    session_id = sess["session_id"]
    turn_id = turn_runner.start_turn("tenant-plan", session_id, text="make a tool")

    ok = _wait_until(lambda: session_store.get_approval("cid-plan-1") is not None)
    assert ok, "plan approval row was never created"

    approval = session_store.get_approval("cid-plan-1")
    assert approval["session_id"] == session_id
    assert approval["tenant_id"] == "tenant-plan"
    assert approval["turn_id"] == turn_id
    # No tool: the confirm path treats a tool row as a drawing run and
    # refuses it without a stored dwg.
    assert approval["tool"] is None
    assert approval["kind"] == "propose_build_plan"
    assert approval["decided"] is False
    # A non-project turn carries no binding, so the payload stays None.
    assert approval["payload"] is None

    _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None)

    # The persisted plan event carries the effective decision deadline, so a
    # reload after it lapsed renders Expired instead of a ts + 30 min guess.
    plans = [e for e in session_store.recent_events(session_id, 100) if e["type"] == "plan_proposed"]
    assert len(plans) == 1, [e["type"] for e in session_store.recent_events(session_id, 100)]
    assert plans[0]["data"]["expires_at"] == approval["expires_at"], plans[0]["data"]
    assert plans[0]["data"]["confirmation_id"] == "cid-plan-1"


def test_plan_proposed_in_project_turn_binds_project_context(monkeypatch, turn_stub):
    """R2-F (staging 2026-11-29): the plan row was created with payload=None, so
    the approve turn ran without project context, the harness resolved a
    different session and refused the confirmation as unknown. The plan row
    must carry the same project binding as a run_capability row."""
    import project_execution_context as project_context

    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    org = "11111111-1111-4111-8111-111111111111"
    project = "22222222-2222-4222-8222-222222222222"
    bound = {"schema": project_context.SCHEMA, "organization_id": org, "project_id": project,
             "drawing_id": "33333333-3333-4333-8333-333333333333",
             "input_version_id": "44444444-4444-4444-8444-444444444444",
             "intake_sha256": "a" * 64}

    sess = _new_session("tenant-plan-project")
    session_id = sess["session_id"]
    real_get = session_store.get_session

    def project_session(sid):
        row = real_get(sid)
        if row is not None and sid == session_id:
            row = {**row, "project_id": project, "org_id": org}
        return row

    monkeypatch.setattr(session_store, "get_session", project_session)
    monkeypatch.setattr(turn_runner.drawing_access, "standalone_drawing_readable",
                        lambda *_: pytest.fail("standalone lookup on project turn"))
    monkeypatch.setattr(turn_runner.instant_execution, "project_assignment", lambda *_a: None)

    stub.SCRIPT = [
        {"type": "plan_proposed", "data": {"confirmation_id": "cid-plan-project",
                                           "plan": {"title": "spiral"},
                                           "plan_digest": "d", "revision": 1}},
        {"type": "turn_complete", "data": {"stop_reason": "awaiting_approval"}},
    ]
    turn_runner.start_turn("tenant-plan-project", session_id, text="make a tool",
                           project_execution_context=bound)

    ok = _wait_until(lambda: session_store.get_approval("cid-plan-project") is not None)
    assert ok, "plan approval row was never created"
    approval = session_store.get_approval("cid-plan-project")
    assert approval["kind"] == "propose_build_plan"
    assert approval["tool"] is None
    assert approval["payload"] == {project_context.KEY: bound}
    assert project_context.stored_binding(approval["payload"]) == bound

    _wait_until(lambda: real_get(session_id)["active_turn_id"] is None)


def test_spine_proposed_run_creates_approval_row_at_awaiting_approval_end(monkeypatch, turn_stub):
    """Spine unification (census #12 chip 1): the mounted §18 engine proposes a
    write with proposed_run ONLY — no confirmation_required follows — so the
    relay must still create the tenant-facing approvals row (at the
    awaiting_approval turn end) or the chip is undeliverable."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    monkeypatch.setenv("SESSIONS_APPROVAL_TTL_S", "7")

    stub.SCRIPT = [
        {"type": "proposed_run", "data": {"confirmation_id": "cid-spine-1", "tool": "add-panel",
                                          "params": {"col": 2}, "dwg": "d-1",
                                          "capability": "drawing.write",
                                          "rationale": "approval required by policy"}},
        {"type": "turn_complete", "data": {"stop_reason": "awaiting_approval"}},
    ]

    sess = _new_session("tenant-spine")
    session_id = sess["session_id"]
    turn_id = turn_runner.start_turn("tenant-spine", session_id, text="add a panel at col 2")

    ok = _wait_until(lambda: session_store.get_approval("cid-spine-1") is not None)
    assert ok, "spine proposed_run never produced an approvals row"

    approval = session_store.get_approval("cid-spine-1")
    assert approval["session_id"] == session_id
    assert approval["tenant_id"] == "tenant-spine"
    assert approval["turn_id"] == turn_id
    assert approval["tool"] == "add-panel"
    assert approval["params"] == {"col": 2}
    assert approval["capability"] == "drawing.write"
    assert approval["rationale"] == "approval required by policy"
    assert approval["kind"] == "run_capability"
    assert approval["payload"] == {"dwg": "d-1"}
    assert approval["decided"] is False

    _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None)


def test_proposed_run_row_exists_before_publication(monkeypatch, turn_stub):
    """Round-2 review invariant: `append_event(proposed_run)` IS publication
    (the SSE relay serves straight from the store), so the approvals row must
    already exist at that moment — structurally, not eventually."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")

    stub.SCRIPT = [
        {"type": "proposed_run", "data": {"confirmation_id": "cid-order-1", "tool": "add-panel",
                                          "params": {}, "capability": "drawing.write",
                                          "rationale": "policy"}},
        {"type": "turn_complete", "data": {"stop_reason": "awaiting_approval"}},
    ]

    row_existed_at_publication = []
    real_append = session_store.append_event

    def spy_append(session_id, turn_id, ev_type, data):
        if ev_type == "proposed_run":
            row_existed_at_publication.append(
                session_store.get_approval(data.get("confirmation_id")) is not None)
        return real_append(session_id, turn_id, ev_type, data)

    monkeypatch.setattr(session_store, "append_event", spy_append)

    sess = _new_session("tenant-order")
    turn_runner.start_turn("tenant-order", sess["session_id"], text="add a panel")
    ok = _wait_until(lambda: session_store.get_session(sess["session_id"])["active_turn_id"] is None)
    assert ok
    assert row_existed_at_publication == [True]


def test_approval_store_failure_terminalizes_turn_instead_of_dead_chip(monkeypatch, turn_stub):
    """A non-duplicate approvals-store failure must NOT publish the chip and
    swallow the error (an undecidable chip): the relay's outer handler
    terminalizes the turn with an in-band error instead."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")

    stub.SCRIPT = [
        {"type": "proposed_run", "data": {"confirmation_id": "cid-dead-1", "tool": "add-panel",
                                          "params": {}, "capability": "drawing.write",
                                          "rationale": "policy"}},
        {"type": "turn_complete", "data": {"stop_reason": "awaiting_approval"}},
    ]

    def boom(**_kwargs):
        raise OSError("approvals store down")

    monkeypatch.setattr(session_store, "create_approval", boom)

    sess = _new_session("tenant-deadchip")
    session_id = sess["session_id"]
    turn_id = turn_runner.start_turn("tenant-deadchip", session_id, text="add a panel")

    ok = _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None)
    assert ok, "CAS never released after the store failure"

    events = session_store.recent_events(session_id, 100)
    types = [e["type"] for e in events if e["turn_id"] == turn_id]
    assert "proposed_run" not in types, "dead chip was published"
    assert "error" in types
    assert session_store.get_approval("cid-dead-1") is None


# =========================================================================== #
# (c) immediate rejections release the CAS
# =========================================================================== #
def test_immediate_401_maps_to_grant_required_and_releases_cas(monkeypatch, turn_stub):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 401
    stub.IMMEDIATE_BODY = {"grant_required": True, "message": "no linked grant"}

    sess = _new_session("tenant-401")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-401", session_id, text="hi")
    exc = ei.value
    assert exc.status_code == 401
    assert exc.error_code == ErrorCode.GRANT_REQUIRED
    assert exc.extra == {"grant_required": True}

    assert session_store.get_session(session_id)["active_turn_id"] is None
    # a second attempt must be able to acquire the CAS immediately
    ok = session_store.try_begin_turn(session_id, "probe-turn", 30)
    assert ok is True


@pytest.mark.parametrize("body_code,expected", [
    ("llm_quota_exhausted", ErrorCode.LLM_QUOTA_EXHAUSTED),
    ("llm_rate_limited", ErrorCode.LLM_RATE_LIMITED),
])
def test_immediate_429_maps_quota_vs_rate_limited(monkeypatch, turn_stub, body_code, expected):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 429
    stub.IMMEDIATE_BODY = {"errorCode": body_code, "message": "slow down"}

    sess = _new_session(f"tenant-429-{body_code}")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn(f"tenant-429-{body_code}", session_id, text="hi")
    exc = ei.value
    assert exc.status_code == 429
    assert exc.error_code == expected
    assert session_store.get_session(session_id)["active_turn_id"] is None


def test_immediate_429_relays_retry_after_s(monkeypatch, turn_stub):
    """The harness's GrantPoolUnavailableError 429 carries `retry_after_s` —
    the cooldown horizon that tells "this mount just cooled" apart from "the
    pool has been walled for an hour" (2026-08-24 run 32742554925 was read
    fleet-wide as an upstream quota wall for hours because this number never
    reached callers). It must ride through `exc.extra`, the same mechanism
    401's `grant_required` already uses."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 429
    stub.IMMEDIATE_BODY = {
        "errorCode": "llm_quota_exhausted",
        "message": "pool exhausted, mount aps-worker-7 token abc123 cooling",
        "retry_after_s": 42,
    }

    sess = _new_session("tenant-429-retry-after")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-429-retry-after", session_id, text="hi")
    exc = ei.value
    assert exc.status_code == 429
    # `extra` carries ONLY the validated number — never the message text,
    # mount id, or token that rode alongside it in the harness body.
    assert exc.extra == {"retry_after_s": 42.0}


def test_immediate_429_omits_retry_after_s_when_harness_does_not_send_it(monkeypatch, turn_stub):
    """Absent, not null/garbage, when the harness body carries no field at all
    (e.g. a plain llm_rate_limited without a cooldown horizon)."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 429
    stub.IMMEDIATE_BODY = {"errorCode": "llm_rate_limited", "message": "slow down"}

    sess = _new_session("tenant-429-no-retry-after")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-429-no-retry-after", session_id, text="hi")
    exc = ei.value
    assert exc.extra == {}
    assert "retry_after_s" not in exc.extra


@pytest.mark.parametrize("bad_value", [
    "42",             # numeric string is not a number
    True,             # bool is an int subclass; must not masquerade as 1
    -5,               # negative is not a valid cooldown
    float("nan"),
    float("inf"),
    None,
    ["not", "a", "number"],
    {"nested": "object"},
])
def test_immediate_429_drops_non_numeric_retry_after_s(monkeypatch, turn_stub, bad_value):
    """Fail closed: anything not a clean finite non-negative number is
    OMITTED, never passed through as-is (this repo is public; only the
    validated number may cross the boundary)."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 429
    stub.IMMEDIATE_BODY = {"errorCode": "llm_quota_exhausted", "message": "slow down",
                            "retry_after_s": bad_value}

    sess = _new_session(f"tenant-429-bad-{id(bad_value)}")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn(f"tenant-429-bad-{id(bad_value)}", session_id, text="hi")
    exc = ei.value
    assert exc.extra == {}


def test_connection_refused_maps_to_broker_unreachable_and_releases_cas(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", f"http://127.0.0.1:{_free_closed_port()}")
    monkeypatch.setenv("TURN_MAX_S", "30")

    sess = _new_session("tenant-refused")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-refused", session_id, text="hi")
    exc = ei.value
    assert exc.status_code == 502
    assert exc.error_code == ErrorCode.BROKER_UNREACHABLE
    assert session_store.get_session(session_id)["active_turn_id"] is None


def test_harness_not_configured_maps_to_broker_unreachable(monkeypatch):
    monkeypatch.delenv("LEAF_AUTHOR_HARNESS_URL", raising=False)
    monkeypatch.setenv("TURN_MAX_S", "30")

    sess = _new_session("tenant-noharness")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-noharness", session_id, text="hi")
    assert ei.value.status_code == 502
    assert ei.value.error_code == ErrorCode.BROKER_UNREACHABLE
    # turn_started was still durably recorded before the pre-flight check
    events = session_store.recent_events(session_id, 10)
    assert [e["type"] for e in events] == ["turn_started"]


# =========================================================================== #
# (d) CAS loss -> TurnBusy, no HTTP call
# =========================================================================== #
def test_turn_busy_raised_without_any_http_call(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://127.0.0.1:1")  # would refuse if ever hit
    monkeypatch.setenv("TURN_MAX_S", "30")

    sess = _new_session("tenant-busy")
    session_id = sess["session_id"]
    assert session_store.try_begin_turn(session_id, "existing-turn", 9999) is True

    with pytest.raises(turn_runner.TurnBusy):
        turn_runner.start_turn("tenant-busy", session_id, text="hi")

    # the existing turn's ownership is untouched
    assert session_store.get_session(session_id)["active_turn_id"] == "existing-turn"


def test_turn_cas_snapshots_the_verified_tenant_tier(monkeypatch):
    sess = _new_session("tenant-tier-snapshot")
    captured = {}

    def reject_after_capture(session_id, turn_id, stale_after_s, tier=None,
                             subject=None):
        captured.update(
            session_id=session_id, turn_id=turn_id,
            stale_after_s=stale_after_s, tier=tier, subject=subject,
        )
        return False

    monkeypatch.setattr(session_store, "try_begin_turn", reject_after_capture)
    tenant = deps.TenantContext("tenant-tier-snapshot", tier="hosted_pro",
                                subject="auth0|tier-snapshot")
    with pytest.raises(turn_runner.TurnBusy):
        turn_runner.start_turn(tenant, sess["session_id"], text="hi")

    assert captured["session_id"] == sess["session_id"]
    assert captured["tier"] == "hosted_pro"
    # The verified subject is snapshotted with the tier, so a back-edge call
    # made during this turn can be attributed without the harness asserting it.
    assert captured["subject"] == "auth0|tier-snapshot"


# =========================================================================== #
# (e) unknown session_id
# =========================================================================== #
def test_unknown_session_id_maps_to_session_not_found(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://127.0.0.1:1")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-x", "no-such-session-id", text="hi")
    assert ei.value.status_code == 404
    assert ei.value.error_code == ErrorCode.SESSION_NOT_FOUND


def test_foreign_tenant_session_id_also_maps_to_session_not_found(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://127.0.0.1:1")
    sess = _new_session("tenant-owner")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-intruder", sess["session_id"], text="hi")
    assert ei.value.status_code == 404
    assert ei.value.error_code == ErrorCode.SESSION_NOT_FOUND


# =========================================================================== #
# (f) watchdog fires when the stream never completes
# =========================================================================== #
def test_watchdog_appends_timeout_turn_complete_when_stream_never_ends(monkeypatch, turn_stub):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "1")  # watchdog deadline = turn-start + 1s

    # 4 chunks ~0.12s apart, then the stub hangs (never sends the terminating
    # 0-chunk).
    #
    # NOTE: the chunk spacing is scenery, NOT the guarantee. It used to be
    # load-bearing — the read timeout's deadline is last_chunk + TURN_MAX_S,
    # so the spacing bought ~0.36s of margin — and that is exactly why this
    # test flaked: a loaded host starves the stub's own server thread, chunks
    # stop arriving, and the margin collapses to zero. The terminal event no
    # longer depends on that margin, or on which thread wins: both paths
    # resolve against one shared deadline (_drain_terminal).
    stub.SCRIPT = [
        {"type": "text_delta", "data": {"text": "thinking"}},
        {"type": "text_delta", "data": {"text": "..."}},
        {"type": "tool_call", "data": {"tool": "slow_tool", "args_summary": "{}"}},
        {"type": "text_delta", "data": {"text": "still going"}},
    ]
    stub.CHUNK_DELAY_S = 0.12
    stub.SEND_TERMINATOR = False

    sess = _new_session("tenant-watchdog")
    session_id = sess["session_id"]
    turn_id = turn_runner.start_turn("tenant-watchdog", session_id, text="do something slow")

    # This budget is LIVENESS only, and deliberately generous. It is NOT what
    # decides the outcome — racing the two deadlines by wall clock is what
    # made this test flaky in the first place. The assertion below is on the
    # terminal event's SIGNATURE, and once either path's `_end_once` has won,
    # waiting longer cannot turn an `error` into a `turn_complete`.
    ok = _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None,
                     timeout_s=8.0)
    assert ok, "CAS was not released by the watchdog within its deadline"

    events = session_store.recent_events(session_id, 100)
    assert all(e["turn_id"] == turn_id for e in events)
    terminal = [e for e in events if e["type"] in ("turn_complete", "error")]
    assert len(terminal) == 1, terminal
    # THE control: an `error` here means the request-level read timeout
    # terminalized this turn instead of the watchdog — the exact regression
    # this test exists to catch, and the exact way it used to fail on a
    # loaded host.
    assert terminal[0]["type"] == "turn_complete", (
        "the read timeout beat the watchdog and terminalized the turn: "
        f"{terminal[0]}"
    )
    assert terminal[0]["data"] == {"stop_reason": "timeout"}

    # exactly one terminal event ever landed — no double-fire race with the
    # drain thread's own "stream ended" cleanup.
    types = [e["type"] for e in events]
    assert types.count("turn_complete") == 1
    assert types.count("error") == 0


def test_drain_failure_past_the_deadline_reports_timeout_not_error():
    """The arbitration invariant — asserted with no threads and no wall clock
    in the loop at all.

    The drain thread and the watchdog race for the same condition, and the
    race cannot be won by widening either budget: any fixed margin is only a
    scheduling allowance, and the drain thread is started first. So the two
    paths are made to AGREE instead. Past the turn's own deadline a stream
    failure IS turn expiry, and the drain must report exactly what the
    watchdog would.
    """
    already_past = time.monotonic() - 1.0
    ev_type, data = turn_runner._drain_terminal(
        already_past, RuntimeError("connection reset by peer"))
    assert ev_type == "turn_complete"
    assert data == {"stop_reason": "timeout"}


def test_drain_failure_before_the_deadline_still_reports_error():
    """The control: arbitration must NOT blanket-relabel stream failures as
    timeouts. A genuine transport fault well inside the turn's budget is still
    an `error`, with its cause preserved."""
    not_yet = time.monotonic() + 30.0
    ev_type, data = turn_runner._drain_terminal(
        not_yet, RuntimeError("connection reset by peer"))
    assert ev_type == "error"
    assert data["error"]["error_code"] == ErrorCode.INTERNAL
    assert "connection reset by peer" in data["error"]["message"]


def test_clean_eof_past_the_deadline_also_reports_timeout():
    """A stream that simply ENDS past the deadline must read like the
    watchdog's terminal event too.

    Otherwise the same expired turn yields NO terminal event when the drain
    thread notices the EOF first, and turn_complete{stop_reason:'timeout'}
    when the watchdog fires first — the CAS released either way, but the
    client left showing a turn still in flight in the first case.
    """
    already_past = time.monotonic() - 1.0
    ev_type, data = turn_runner._eof_terminal(already_past)
    assert ev_type == "turn_complete"
    assert data == {"stop_reason": "timeout"}


def test_clean_eof_before_the_deadline_appends_no_terminal_event():
    """The control for the EOF path: an unexpectedly SHORT stream is not an
    expired turn. Historical behavior is preserved — release the CAS, append
    nothing — so this arbitration cannot manufacture a timeout for a stream
    that ended early."""
    not_yet = time.monotonic() + 30.0
    ev_type, data = turn_runner._eof_terminal(not_yet)
    assert ev_type is None
    assert data is None


def test_watchdog_wins_even_when_the_harness_is_silent_from_the_first_byte(
        monkeypatch, turn_stub):
    """The canonical hang: the harness answers 200 + headers and then sends
    nothing at all, ever.

    This is the case with NO separation to borrow — not one chunk arrives to
    push the read timeout's deadline out — so both deadlines land on the same
    instant and the winner is pure scheduling. Measured against the pre-fix
    code on an IDLE host, the drain thread won 11 of 12 runs here and the turn
    terminalized as `error` instead of the documented timeout. The outcome is
    now the same either way.
    """
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "1")

    stub.SCRIPT = []              # not one byte of body
    stub.SEND_TERMINATOR = False  # and never the terminating 0-chunk

    sess = _new_session("tenant-watchdog-silent")
    session_id = sess["session_id"]
    turn_id = turn_runner.start_turn(
        "tenant-watchdog-silent", session_id, text="hello?")

    ok = _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None,
                     timeout_s=8.0)
    assert ok, "CAS was never released for a harness that went silent"

    events = session_store.recent_events(session_id, 100)
    assert all(e["turn_id"] == turn_id for e in events)
    terminal = [e for e in events if e["type"] in ("turn_complete", "error")]
    assert len(terminal) == 1, terminal
    assert terminal[0]["type"] == "turn_complete", (
        "the read timeout beat the watchdog and terminalized the turn: "
        f"{terminal[0]}"
    )
    assert terminal[0]["data"] == {"stop_reason": "timeout"}


# =========================================================================== #
# (g) the arbitration MECHANISM — the one-shot lock, and the EOF wiring
#
# The four helper tests above assert `_drain_terminal` / `_eof_terminal` as
# pure functions. Two things they structurally cannot see:
#
#   1. WHERE the decision is taken. `_end_once` evaluates `resolve()` inside
#      `terminal_lock`; move that call above the `with` and both helpers still
#      pass, while the terminal event goes back to depending on the scheduler.
#   2. WHETHER the EOF helper is called at all. Revert `_drain`'s `finally:`
#      leg to a bare `_end_once()` and, again, both helpers still pass.
#
# Both tests below therefore drive `_spawn_relay` directly with a fake
# response and a captured-thread `threading` stand-in, so the drain and the
# watchdog can be interleaved in a FIXED order across a real barrier. No sleep
# and no wall clock decides either outcome. (sol-critic PR #222, the two
# optional test-coverage gaps.)
# =========================================================================== #
class _ObservableLock:
    """A mutex that reports whether a SECOND thread ever had to wait for it.

    That is the entire observable difference between resolving the terminal
    event inside the critical section and resolving it outside: inside, the
    other thread blocks here; outside, it walks straight in."""

    def __init__(self, real: threading.Lock, contended: threading.Event) -> None:
        self._real = real
        self._contended = contended

    def __enter__(self):
        if not self._real.acquire(blocking=False):
            self._contended.set()
            self._real.acquire()
        return self

    def __exit__(self, *exc):
        self._real.release()
        return False


class _CapturedThread:
    """`start()` is a no-op — the test starts the target itself."""

    daemon = True

    def start(self) -> None:
        return None


class _RelayHarness:
    """The slice of the `threading` module `_spawn_relay` actually uses, with
    the one-shot lock instrumented and both relay threads captured rather than
    started.

    `_spawn_relay` starts the drain and the watchdog itself, so from outside
    there is no way to interleave them and the ordering these tests need could
    only be bought with a sleep. Capturing the targets makes the order exact."""

    def __init__(self) -> None:
        self.lock_contended = threading.Event()
        self.targets: Dict[str, Any] = {}
        self.Event = threading.Event  # noqa: N803  mirrors the real module

    def Lock(self):  # noqa: N802  mirrors threading.Lock
        return _ObservableLock(threading.Lock(), self.lock_contended)

    def Thread(self, *, target, daemon=None, name=None):  # noqa: N802
        self.targets[name] = target
        return _CapturedThread()

    def launch(self, name_prefix: str) -> threading.Thread:
        matches = [n for n in self.targets if n.startswith(name_prefix)]
        assert len(matches) == 1, f"{name_prefix!r} matched {matches}"
        t = threading.Thread(target=self.targets[matches[0]],
                             name=f"test-{matches[0]}", daemon=True)
        t.start()
        return t


class _FrozenClock:
    """A stand-in for the `time` module that never advances.

    `monotonic` is the ONLY attribute `turn_runner` reads from `time` — see
    `_drain_terminal`, `_eof_terminal`, `_spawn_relay`'s deadline, and the
    watchdog's `finished.wait(...)` — so replacing the whole module is total
    rather than a partial patch that leaves a second clock running."""

    _NOW = 1_000_000.0

    def monotonic(self) -> float:
        return self._NOW


class _FakeStream:
    """The two attributes `_drain` touches on a `requests.Response`."""

    def __init__(self, lines: Optional[List[str]] = None,
                 raise_at_end: Optional[BaseException] = None) -> None:
        self._lines = list(lines or [])
        self._raise = raise_at_end
        self.closed = 0

    def iter_lines(self, decode_unicode: bool = False):
        for line in self._lines:
            yield line
        if self._raise is not None:
            raise self._raise

    def close(self) -> None:
        self.closed += 1


def test_terminal_event_is_resolved_inside_the_one_shot_lock(monkeypatch):
    """`resolve()` must be evaluated INSIDE `terminal_lock`, never before it.

    Deciding first and claiming second reopens the window this whole
    arbitration exists to close: between the decision and the claim the
    deciding thread can be descheduled, the other thread can take the flag,
    and which terminal event the caller observes is a coin flip again.

    The distinguishing observation, with no sleep in it: park the drain thread
    inside its resolver, then start the watchdog. If the resolver runs inside
    the lock, the watchdog BLOCKS on it and the drain's own event is the one
    that lands. If it runs outside, the watchdog walks straight through, takes
    the flag, and its `turn_complete{timeout}` lands instead.
    """
    harness = _RelayHarness()
    monkeypatch.setattr(turn_runner, "threading", harness)

    inside_resolver = threading.Event()
    contention_seen: List[bool] = []
    _DRAIN_MARK = "resolved-by-the-drain-thread"

    def _parked_resolver(deadline, exc):
        # Stands in for `_drain_terminal`. Parks here holding exactly whatever
        # the caller holds, until the watchdog has PROVABLY queued on the
        # one-shot lock (or until it is clear it never will).
        inside_resolver.set()
        contention_seen.append(harness.lock_contended.wait(timeout=5.0))
        return "error", {"error": {"error_code": ErrorCode.INTERNAL,
                                   "message": _DRAIN_MARK}}

    monkeypatch.setattr(turn_runner, "_drain_terminal", _parked_resolver)

    sess = _new_session("tenant-arb-lock")
    session_id = sess["session_id"]
    turn_id = "turn-arb-lock"
    assert session_store.try_begin_turn(session_id, turn_id, 60.0)

    # max_s=0 puts the SHARED deadline in the past, so the watchdog's
    # `finished.wait()` returns at once and the only thing that can hold it
    # back is the one-shot lock itself.
    resp = _FakeStream(raise_at_end=RuntimeError("connection reset by peer"))
    turn_runner._spawn_relay("tenant-arb-lock", session_id, turn_id, resp, 0.0)

    drain = harness.launch("turn-drain")
    assert inside_resolver.wait(timeout=5.0), "the drain never reached its resolver"
    watchdog = harness.launch("turn-watchdog")

    drain.join(timeout=15.0)
    watchdog.join(timeout=15.0)
    assert not drain.is_alive() and not watchdog.is_alive()

    assert contention_seen == [True], (
        "the watchdog never had to wait for the one-shot lock while the drain "
        "thread sat inside its resolver, so `resolve()` is being evaluated "
        "OUTSIDE `with terminal_lock:` — which puts a descheduling window "
        "between the decision and the claim and makes the terminal event "
        "scheduler-dependent again"
    )

    terminal = [e for e in session_store.recent_events(session_id, 100)
                if e["type"] in ("turn_complete", "error")]
    assert len(terminal) == 1, terminal
    assert terminal[0]["data"].get("error", {}).get("message") == _DRAIN_MARK, (
        "the watchdog terminalized the turn while the drain thread was still "
        f"inside its resolver: {terminal[0]}"
    )
    assert session_store.get_session(session_id)["active_turn_id"] is None


def test_clean_eof_past_the_deadline_is_wired_into_the_drain_finally(monkeypatch):
    """`_drain`'s `finally:` leg must ASK `_eof_terminal`, not merely release
    the CAS.

    `_eof_terminal` is a pure function, so it passes whether or not anything
    calls it: revert that leg to a bare `_end_once()` and every direct
    assertion on it still holds. Only this test fails — the expired turn is
    terminalized with NO event at all, CAS released, client left showing a
    turn still in flight.

    The watchdog is captured and deliberately NEVER started. It appends the
    very same `turn_complete{stop_reason:'timeout'}`, so letting it run would
    mask a reverted `finally:` leg completely.
    """
    harness = _RelayHarness()
    monkeypatch.setattr(turn_runner, "threading", harness)

    sess = _new_session("tenant-eof-wiring")
    session_id = sess["session_id"]
    turn_id = "turn-eof-wired"
    assert session_store.try_begin_turn(session_id, turn_id, 60.0)

    # one ordinary relayed line, then a clean end of stream — the harness never
    # sends a terminal event — and max_s=0 puts the shared deadline in the past.
    resp = _FakeStream(lines=[json.dumps({"type": "text_delta", "data": {"text": "hi"}})])
    turn_runner._spawn_relay("tenant-eof-wiring", session_id, turn_id, resp, 0.0)

    assert any(n.startswith("turn-watchdog") for n in harness.targets), \
        "the watchdog must exist and stay unstarted for this test to mean anything"
    drain = harness.launch("turn-drain")
    drain.join(timeout=15.0)
    assert not drain.is_alive()

    events = session_store.recent_events(session_id, 100)
    terminal = [e for e in events if e["type"] in ("turn_complete", "error")]
    assert len(terminal) == 1, (
        "the drain's EOF cleanup appended no terminal event for a turn already "
        "past its deadline, so `_eof_terminal` is not wired into the `finally:` "
        f"leg of `_drain`. events={[e['type'] for e in events]}"
    )
    assert terminal[0]["type"] == "turn_complete"
    assert terminal[0]["data"] == {"stop_reason": "timeout"}
    assert session_store.get_session(session_id)["active_turn_id"] is None
    assert resp.closed >= 1


def test_clean_eof_before_the_deadline_is_wired_to_the_turns_own_deadline(monkeypatch):
    """The control for that wiring: the `finally:` leg must pass the turn's OWN
    deadline, not append a timeout unconditionally.

    Without this, `finally: _end_once('turn_complete', {'stop_reason':
    'timeout'})` would satisfy the test above while manufacturing a timeout for
    every stream that merely ended early.

    This is the ONE case here with a deadline in the future, so it is the one
    case real elapsed time could decide: `_eof_terminal` compares
    `time.monotonic() >= deadline`, so a stall longer than the budget between
    `_spawn_relay` and the drain's `finally:` leg would return a timeout and
    fail this test with no code regression at all. The other two pin the
    deadline in the PAST (`max_s=0`), which no delay can undo. Freezing the
    clock removes the asymmetry: `deadline` is `_FROZEN_NOW + 30.0` and every
    reading is `_FROZEN_NOW`, so "inside the budget" holds no matter how long
    the host stalls. `monotonic` is the only `time` attribute this module
    uses (`_drain_terminal`, `_eof_terminal`, `_spawn_relay`, watchdog), so the
    stand-in is total. (sol-critic PR #224 round 1, blocker 1.)"""
    harness = _RelayHarness()
    monkeypatch.setattr(turn_runner, "threading", harness)
    monkeypatch.setattr(turn_runner, "time", _FrozenClock())

    sess = _new_session("tenant-eof-early")
    session_id = sess["session_id"]
    turn_id = "turn-eof-early"
    assert session_store.try_begin_turn(session_id, turn_id, 60.0)

    resp = _FakeStream(lines=[json.dumps({"type": "text_delta", "data": {"text": "hi"}})])
    turn_runner._spawn_relay("tenant-eof-early", session_id, turn_id, resp, 30.0)

    drain = harness.launch("turn-drain")   # watchdog again never started
    drain.join(timeout=15.0)
    assert not drain.is_alive()

    events = session_store.recent_events(session_id, 100)
    terminal = [e for e in events if e["type"] in ("turn_complete", "error")]
    assert terminal == [], (
        "a stream that ended WELL INSIDE the turn's budget was terminalized as "
        f"an expired turn: {terminal}"
    )
    assert [e["type"] for e in events] == ["text_delta"]
    assert session_store.get_session(session_id)["active_turn_id"] is None


# =========================================================================== #
# prior-context messages[] — bounded fold of the event log
# =========================================================================== #
def test_second_turn_carries_prior_turn_as_messages(monkeypatch, turn_stub):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")

    stub.SCRIPT = [
        {"type": "text_delta", "data": {"text": "42 panels."}},
        {"type": "turn_complete", "data": {"stop_reason": "end_turn"}},
    ]

    sess = _new_session("tenant-history")
    session_id = sess["session_id"]

    turn_runner.start_turn("tenant-history", session_id, text="how many panels?")
    ok = _wait_until(lambda: session_store.get_session(session_id)["active_turn_id"] is None)
    assert ok

    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]
    turn_runner.start_turn("tenant-history", session_id, text="thanks")
    _wait_until(lambda: stub.LAST_BODY is not None and stub.LAST_BODY.get("text") == "thanks")

    body = stub.LAST_BODY
    assert body["messages"] == [
        {"role": "user", "text": "how many panels?"},
        {"role": "assistant", "text": "42 panels."},
    ]


# =========================================================================== #
# Rejection classification (routers/sessions.py's APPROVAL GIVE-BACK). The
# router un-spends a consumed approval IFF TurnRejected.approval_unredeemed is
# set (pre_harness implies it; 400/401/413/429/431 set it directly), so a leg
# wrongly marked can un-spend an approval the harness is already acting on.
# Getting this boundary right IS the safety property.
# (sol-critic round 2, blocker 1; widened round 9-11.)
# =========================================================================== #
def _reject_from_post_error(monkeypatch, exc, url="http://127.0.0.1:9/"):
    """Drive start_turn to its POST and make requests.post raise `exc`."""
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    sess = _new_session("tenant-preharness")

    def _boom(*a, **kw):
        raise exc

    monkeypatch.setattr(turn_runner.requests, "post", _boom)
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-preharness", sess["session_id"], text="hi")
    return ei.value


def test_connect_timeout_is_pre_harness(monkeypatch):
    """ConnectTimeout: the TCP connection was never established, so no byte
    reached the harness — the one POST-phase leg safe to roll back."""
    exc = _reject_from_post_error(
        monkeypatch, turn_runner.requests.exceptions.ConnectTimeout("no connect"))
    assert exc.error_code == ErrorCode.BROKER_UNREACHABLE
    assert exc.pre_harness is True


def test_read_timeout_is_not_pre_harness(monkeypatch):
    """ReadTimeout: the POST was sent; the harness may be running the tool
    call right now."""
    exc = _reject_from_post_error(
        monkeypatch, turn_runner.requests.exceptions.ReadTimeout("slow"))
    assert exc.pre_harness is False


def test_accept_then_disconnect_is_not_pre_harness(monkeypatch):
    """The interleaving that made a blanket ConnectionError unsafe: requests
    folds urllib3's ProtocolError (server accepted the POST, then dropped the
    connection before responding) into ConnectionError. Indistinguishable from
    'connection refused' here, so it MUST stay ambiguous."""
    exc = _reject_from_post_error(
        monkeypatch,
        turn_runner.requests.exceptions.ConnectionError(
            "('Connection aborted.', RemoteDisconnected(...))"),
    )
    assert exc.pre_harness is False, (
        "a connection dropped AFTER the harness accepted the request was "
        "classified as pre-contact — the router would un-spend an approval "
        "whose tool call may already be running"
    )


def test_missing_harness_url_is_pre_harness(monkeypatch):
    """No URL configured: no POST is attempted at all."""
    monkeypatch.delenv("LEAF_CONVERSE_HARNESS_URL", raising=False)
    monkeypatch.delenv("LEAF_AUTHOR_HARNESS_URL", raising=False)
    sess = _new_session("tenant-nourl")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-nourl", sess["session_id"], text="hi")
    assert ei.value.pre_harness is True


def test_turn_rejected_defaults_to_not_pre_harness():
    """The fail-safe default: any construction site that does not opt in is
    treated as 'the harness may have acted'."""
    exc = turn_runner.TurnRejected(502, ErrorCode.BROKER_UNREACHABLE, "x")
    assert exc.pre_harness is False


# =========================================================================== #
# (h) cancellation — POST /turns/{id}/cancel's engine half
#
# The user pressing Esc must end the turn PROMPTLY and release the CAS, so the
# session is immediately usable again. The two paths that matter are the live
# relay (a canceller is registered in this process) and the orphan (no relay
# here — a restarted process would otherwise leave the session wedged until
# the stale-turn window expired).
# =========================================================================== #
def test_cancel_terminalizes_a_live_turn_as_interrupted(monkeypatch, turn_stub):
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    # Deliberately far from the deadline: if this turn ends, the CANCEL ended
    # it — the watchdog cannot be the explanation.
    monkeypatch.setenv("TURN_MAX_S", "60")

    stub.SCRIPT = [
        {"type": "text_delta", "data": {"text": "thinking"}},
        {"type": "text_delta", "data": {"text": " hard"}},
    ]
    stub.CHUNK_DELAY_S = 0.02
    stub.SEND_TERMINATOR = False  # stream stays open until we cancel it

    sess = _new_session("tenant-cancel")
    session_id = sess["session_id"]
    turn_id = turn_runner.start_turn("tenant-cancel", session_id, text="think for a while")

    # Wait until the relay is actually streaming, so we cancel a LIVE turn
    # rather than racing the spawn.
    assert _wait_until(
        lambda: any(e["type"] == "text_delta"
                    for e in session_store.recent_events(session_id, 100)),
        timeout_s=5.0,
    ), "relay never started streaming"

    assert turn_runner.request_cancel("tenant-cancel", session_id, turn_id) == "cancelled"

    ok = _wait_until(
        lambda: session_store.get_session(session_id)["active_turn_id"] is None,
        timeout_s=5.0)
    assert ok, "cancel did not release the CAS"

    events = session_store.recent_events(session_id, 100)
    terminal = events[-1]
    assert terminal["type"] == "turn_complete", [e["type"] for e in events]
    assert terminal["data"].get("stop_reason") == "interrupted", terminal["data"]
    # Exactly one terminal event: _end_once is one-shot across every thread.
    assert sum(1 for e in events if e["type"] == "turn_complete") == 1


def test_cancel_of_an_orphaned_turn_still_releases_the_cas(monkeypatch):
    """No relay in this process (its thread/process died) — the durable row is
    terminalized directly, otherwise the session stays wedged."""
    sess = _new_session("tenant-orphan")
    session_id = sess["session_id"]
    turn_id = "orphan-turn-id"

    assert session_store.try_begin_turn(session_id, turn_id, 300.0)
    assert session_store.get_session(session_id)["active_turn_id"] == turn_id
    # Nothing registered a canceller for it.
    with turn_runner._cancellers_lock:
        assert turn_id not in turn_runner._cancellers

    assert turn_runner.request_cancel("tenant-orphan", session_id, turn_id) == "cancelled"

    assert session_store.get_session(session_id)["active_turn_id"] is None
    events = session_store.recent_events(session_id, 100)
    assert events[-1]["type"] == "turn_complete"
    assert events[-1]["data"].get("stop_reason") == "interrupted"


def test_cancel_refuses_a_turn_that_is_not_the_active_one(monkeypatch):
    """A client holding a STALE turn_id must not be able to terminalize the
    turn that replaced it."""
    sess = _new_session("tenant-stale")
    session_id = sess["session_id"]
    live_turn = "the-live-turn"
    assert session_store.try_begin_turn(session_id, live_turn, 300.0)

    before = len(session_store.recent_events(session_id, 100))
    assert turn_runner.request_cancel("tenant-stale", session_id, "some-older-turn") == "not_active"

    # The live turn is untouched and nothing was appended.
    assert session_store.get_session(session_id)["active_turn_id"] == live_turn
    assert len(session_store.recent_events(session_id, 100)) == before


def test_cancel_with_no_active_turn_is_not_active(monkeypatch):
    sess = _new_session("tenant-idle")
    session_id = sess["session_id"]
    assert session_store.get_session(session_id)["active_turn_id"] is None
    assert turn_runner.request_cancel("tenant-idle", session_id, "anything") == "not_active"


def test_cancel_is_idempotent(monkeypatch):
    """A double-tap on Esc must not append a second terminal event."""
    sess = _new_session("tenant-twice")
    session_id = sess["session_id"]
    turn_id = "twice-turn"
    assert session_store.try_begin_turn(session_id, turn_id, 300.0)

    assert turn_runner.request_cancel("tenant-twice", session_id, turn_id) == "cancelled"
    # The CAS is released, so the second call sees no active turn.
    assert turn_runner.request_cancel("tenant-twice", session_id, turn_id) == "not_active"
    events = session_store.recent_events(session_id, 100)
    assert sum(1 for e in events if e["type"] == "turn_complete") == 1


def test_cancel_unknown_session_maps_to_session_not_found(monkeypatch):
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.request_cancel("tenant-a", "no-such-session", "t1")
    assert ei.value.status_code == 404
    assert ei.value.error_code == ErrorCode.SESSION_NOT_FOUND


def test_cancel_foreign_tenant_session_also_maps_to_session_not_found(monkeypatch):
    """404-not-403: a real session owned by someone else is indistinguishable
    from one that does not exist."""
    sess = _new_session("tenant-owner")
    session_id = sess["session_id"]
    assert session_store.try_begin_turn(session_id, "t-owned", 300.0)

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.request_cancel("tenant-intruder", session_id, "t-owned")
    assert ei.value.status_code == 404
    assert ei.value.error_code == ErrorCode.SESSION_NOT_FOUND
    # and the owner's turn is untouched
    assert session_store.get_session(session_id)["active_turn_id"] == "t-owned"


def test_relayed_publish_holds_the_one_shot_lock(monkeypatch):
    """Publishing a relayed event and CLAIMING the terminal must be mutually
    exclusive, or an event lands after the terminal one.

    `_drain` checks `terminal_flag` at the top of its loop but publishes much
    later, so anything terminalizing in that gap — an arbitrary-moment cancel
    here, the watchdog when its deadline falls there — used to produce
    `[turn_started, turn_complete, text_delta]`. The client stops rendering at
    `turn_complete`, so the straggler was invisible in the UI and permanent in
    the durable transcript.

    The observable difference, with no sleep and no thread racing: while the
    drain is inside `append_event` for a relayed line, a concurrent cancel must
    BLOCK on the one-shot lock. `_ObservableLock` records exactly that. Publish
    outside the lock and the cancel walks straight through, `lock_contended`
    is never set, and this test fails — which is what makes it a guard rather
    than a description.

    The watchdog is captured and never started, so the cancel is the only other
    thread that can touch the lock.
    """
    harness = _RelayHarness()
    monkeypatch.setattr(turn_runner, "threading", harness)

    sess = _new_session("tenant-publish-lock")
    session_id = sess["session_id"]
    turn_id = "turn-publish-lock"
    assert session_store.try_begin_turn(session_id, turn_id, 60.0)

    resp = _FakeStream(lines=[
        json.dumps({"type": "text_delta", "data": {"text": "straggler"}}),
    ])
    turn_runner._spawn_relay("tenant-publish-lock", session_id, turn_id, resp, 60.0)

    real_append = session_store.append_event
    fired = threading.Event()
    cancel_thread: Dict[str, Any] = {}

    def _append_and_race(sid, tid, ev_type, data):
        # Only for the relayed line — not for `turn_started` or the terminal
        # event the cancel itself appends.
        if ev_type == "text_delta" and not fired.is_set():
            fired.set()
            t = threading.Thread(
                target=lambda: turn_runner.request_cancel(
                    "tenant-publish-lock", session_id, turn_id),
                name="test-canceller", daemon=True)
            cancel_thread["t"] = t
            t.start()
            # Wait for that thread to actually reach the lock. With the publish
            # inside the critical section it blocks and this resolves; without
            # it, the cancel sails past and this times out.
            harness.lock_contended.wait(timeout=10.0)
        return real_append(sid, tid, ev_type, data)

    monkeypatch.setattr(session_store, "append_event", _append_and_race)

    drain = harness.launch("turn-drain")
    drain.join(timeout=20.0)
    assert not drain.is_alive()
    if cancel_thread.get("t"):
        cancel_thread["t"].join(timeout=20.0)
        assert not cancel_thread["t"].is_alive()

    assert fired.is_set(), "the relayed line was never published"
    assert harness.lock_contended.is_set(), (
        "a concurrent cancel did NOT block while the drain was publishing a "
        "relayed event — publishing and claiming the terminal are not mutually "
        "exclusive, so an event can land after the terminal one"
    )

    monkeypatch.setattr(session_store, "append_event", real_append)
    events = session_store.recent_events(session_id, 100)
    types = [e["type"] for e in events]
    # At most one terminal event, and nothing after it. (A clean EOF before the
    # turn's deadline legitimately terminalizes with NO event at all — see
    # test_clean_eof_before_the_deadline_appends_no_terminal_event — so the
    # count is 0-or-1 here; the ORDERING is the invariant under test.)
    terminal_idx = [i for i, t in enumerate(types) if t in ("turn_complete", "error")]
    assert len(terminal_idx) <= 1, f"more than one terminal event: {types}"
    if terminal_idx:
        assert terminal_idx[0] == len(types) - 1, (
            f"an event was appended AFTER the terminal event. events={types}")
    assert session_store.get_session(session_id)["active_turn_id"] is None


def test_concurrent_orphan_cancels_append_exactly_one_terminal_event(monkeypatch):
    """Two cancels arriving at once must not both terminalize the same turn.

    The orphan path's active-turn check happens outside any lock, so both
    callers could read `active_turn_id == turn_id` and both append. The check
    is re-read under `_orphan_cancel_lock`, so exactly one wins and the other
    reports `not_active`.
    """
    sess = _new_session("tenant-double-cancel")
    session_id = sess["session_id"]
    turn_id = "turn-double-cancel"
    assert session_store.try_begin_turn(session_id, turn_id, 300.0)
    with turn_runner._cancellers_lock:
        assert turn_id not in turn_runner._cancellers  # orphan path

    start = threading.Barrier(2)
    outcomes: List[str] = []
    outcomes_lock = threading.Lock()

    def _cancel_once():
        start.wait(timeout=10)
        result = turn_runner.request_cancel("tenant-double-cancel", session_id, turn_id)
        with outcomes_lock:
            outcomes.append(result)

    threads = [threading.Thread(target=_cancel_once, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive()

    assert sorted(outcomes) == ["cancelled", "not_active"], outcomes
    events = session_store.recent_events(session_id, 100)
    assert sum(1 for e in events if e["type"] == "turn_complete") == 1, \
        [e["type"] for e in events]
    assert session_store.get_session(session_id)["active_turn_id"] is None


# --------------------------------------------------------------------------- #
# A harness 413 is the caller's payload problem, not an outage.
# --------------------------------------------------------------------------- #
def test_immediate_413_maps_to_bad_params_not_broker_unreachable(monkeypatch, turn_stub):
    """Round 7 finding: the harness's own body ceiling answered 413, and the
    >= 400 catch-all reported it as `502 BROKER_UNREACHABLE` — sending the
    caller to look for an outage instead of shrinking the payload."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 413
    stub.IMMEDIATE_BODY = {"error": {"message": "request body exceeds the harness cap"}}

    sess = _new_session("tenant-413")
    session_id = sess["session_id"]

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-413", session_id, text="hi")
    exc = ei.value
    assert exc.status_code == 413
    assert exc.error_code == ErrorCode.BAD_PARAMS
    assert exc.error_code != ErrorCode.BROKER_UNREACHABLE
    assert "harness cap" in exc.message
    # the turn lock is released like every other immediate rejection
    assert session_store.get_session(session_id)["active_turn_id"] is None


# --------------------------------------------------------------------------- #
# Prior context is bounded in BYTES, not only in message count.
# --------------------------------------------------------------------------- #
def _ctx_bytes(messages):
    return sum(len(m["text"].encode("utf-8")) for m in messages)


def test_prior_context_is_byte_bounded_not_just_count_bounded():
    """MAX_PRIOR_MESSAGES caps the COUNT; without a byte budget, 20 messages of
    unbounded text is unbounded context, and the harness /turn ceiling has
    nothing to be sized against."""
    huge = [{"role": "user", "text": "x" * 200_000} for _ in range(20)]
    fitted = turn_runner._fit_prior_context(huge)

    assert _ctx_bytes(fitted) <= turn_runner.MAX_PRIOR_CONTEXT_BYTES
    assert len(fitted) < len(huge)  # whole messages were dropped to fit
    # 20 x 200KB would be 4 MB on the wire before this bound existed
    assert _ctx_bytes(huge) > 10 * turn_runner.MAX_PRIOR_CONTEXT_BYTES


def test_prior_context_keeps_the_newest_messages_verbatim():
    """The budget is spent from the newest end, and what survives is not clipped
    — a mid-sentence cut through every message would be worse than dropping the
    oldest ones outright."""
    messages = [{"role": "user", "text": f"msg-{i}: " + "y" * 50_000} for i in range(20)]
    fitted = turn_runner._fit_prior_context(messages)

    assert fitted[-1] == messages[-1]              # newest survives byte-for-byte
    assert fitted[0]["text"].startswith("msg-")    # no partial leading message
    assert all(m in messages for m in fitted)      # every kept message is verbatim


def test_a_single_oversized_message_is_clipped_with_a_marker():
    """One message alone can exceed the per-message cap; that one is truncated
    (tail kept) rather than dropped, so the newest turn never vanishes."""
    one = [{"role": "user", "text": "lead " + "z" * 300_000 + " THE ACTUAL ASK"}]
    fitted = turn_runner._fit_prior_context(one)

    assert len(fitted) == 1
    text = fitted[0]["text"]
    assert len(text.encode("utf-8")) <= turn_runner.MAX_PRIOR_MESSAGE_BYTES
    assert text.startswith(turn_runner._TRUNCATION_MARKER)
    assert text.endswith("THE ACTUAL ASK")   # the tail is what was kept


def test_clipping_never_emits_a_broken_codepoint():
    """The byte cut can land mid-character; the result must still be text."""
    clipped = turn_runner._clip("\u4e2d" * 100_000)
    assert len(clipped.encode("utf-8")) <= turn_runner.MAX_PRIOR_MESSAGE_BYTES
    clipped.encode("utf-8").decode("utf-8")   # raises if a partial codepoint survived


def test_ordinary_history_is_untouched():
    """The bound must not perturb the normal case at all."""
    normal = [{"role": "user", "text": "count entities per layer"},
              {"role": "assistant", "text": "There are 412 entities across 9 layers."}]
    assert turn_runner._fit_prior_context(normal) == normal


def test_prior_messages_applies_the_byte_bound_on_the_real_path():
    """The bound has to be wired into `_prior_messages`, not merely available:
    testing `_fit_prior_context` alone passed happily with the call site
    removed."""
    sess = _new_session("tenant-prior-bytes")
    session_id = sess["session_id"]
    for i in range(12):
        tid = f"prior-turn-{i}"
        session_store.append_event(session_id, tid, "turn_started", {"text": "u" * 120_000})
        session_store.append_event(session_id, tid, "text_delta", {"text": "a" * 120_000})
        session_store.append_event(session_id, tid, "turn_complete", {"stop_reason": "end_turn"})

    messages = turn_runner._prior_messages(session_id, exclude_turn_id="not-a-real-turn")

    assert messages, "the fold itself must still work"
    assert _ctx_bytes(messages) <= turn_runner.MAX_PRIOR_CONTEXT_BYTES
    assert len(messages) <= turn_runner.MAX_PRIOR_MESSAGES
    # 24 x 120KB of raw history folded down to the budget
    assert _ctx_bytes(messages) < 24 * 120_000


def test_prior_messages_exposes_only_the_safe_standard_service_receipt():
    sess = _new_session("tenant-standard-service-receipt")
    session_id = sess["session_id"]
    turn_id = "prior-service-turn"
    receipt_id = "b" * 64
    session_store.append_event(session_id, turn_id, "turn_started", {"text": "create it"})
    session_store.append_event(session_id, turn_id, "turn_complete", {"stop_reason": "end_turn"})
    session_store.append_event(
        session_id,
        turn_id,
        "standard_service_approval_receipt",
        {
            "status": "completed",
            "receipt_id": receipt_id,
            "artifact_ids": ["-aaaaaaaaaaaaaaa", "_bbbbbbbbbbbbbbb"],
            "result": "private broker result must not be observed",
            "bearer_token": "private credential must not be observed",
        },
    )

    messages = turn_runner._prior_messages(session_id, exclude_turn_id="current-turn")

    assistant = messages[-1]["text"]
    assert messages[-1]["role"] == "assistant"
    assert receipt_id in assistant
    assert "-aaaaaaaaaaaaaaa" in assistant
    assert "_bbbbbbbbbbbbbbb" in assistant
    assert "private broker result" not in assistant
    assert "private credential" not in assistant


def test_prior_messages_folds_receipts_without_terminal_and_deduplicates_bounded(
    monkeypatch,
):
    events = []
    for index in range(turn_runner.MAX_STANDARD_SERVICE_RECEIPTS + 2):
        receipt_id = f"{index:064x}"
        event = {
            "turn_id": f"aged-turn-{index}",
            "type": "standard_service_approval_receipt",
            "data": {"status": "completed", "receipt_id": receipt_id},
        }
        events.extend([event, dict(event)])
    monkeypatch.setattr(session_store, "recent_events", lambda *_args: events)

    messages = turn_runner._prior_messages("session-aged", "current-turn")

    receipt_text = messages[-1]["text"]
    assert receipt_text.count("Standard service approval completed") == (
        turn_runner.MAX_STANDARD_SERVICE_RECEIPTS
    )
    assert f"{0:064x}" not in receipt_text
    assert f"{1:064x}" not in receipt_text
    newest = f"{turn_runner.MAX_STANDARD_SERVICE_RECEIPTS + 1:064x}"
    assert receipt_text.count(newest) == 1


def test_prior_messages_folds_only_safe_uncertain_approval_status(monkeypatch):
    approval_id = "approval_12345678"
    events = [
        {
            "turn_id": "aged-turn",
            "type": "standard_service_approval_status",
            "data": {
                "status": "uncertain",
                "approval_id": approval_id,
                "result": "private result",
                "bearer_token": "private token",
            },
        },
        {
            "turn_id": "aged-turn-invalid",
            "type": "standard_service_approval_status",
            "data": {"status": "uncertain", "approval_id": "unsafe/value"},
        },
    ]
    monkeypatch.setattr(session_store, "recent_events", lambda *_args: events)

    messages = turn_runner._prior_messages("session-aged", "current-turn")

    status_text = messages[-1]["text"]
    assert approval_id in status_text
    assert "will not be retried" in status_text
    assert "unsafe/value" not in status_text
    assert "private result" not in status_text
    assert "private token" not in status_text


# --------------------------------------------------------------------------- #
# The forwarded body must not balloon on non-ASCII text.
# --------------------------------------------------------------------------- #
def test_forwarded_body_is_utf8_not_ascii_escaped(monkeypatch, turn_stub):
    r"""Round 8 finding: `requests.post(json=...)` uses ensure_ascii=True, so
    every non-ASCII character is escaped to \uXXXX. One emoji becomes 12 bytes
    and one CJK character 6, which means a body the app legitimately accepted at
    1.5 MB could reach the harness at ~4.5 MB and blow a ceiling sized against
    the byte count the app checked."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]

    sess = _new_session("tenant-utf8")
    text = "\u4e2d\u6587" * 2000          # 4000 CJK characters
    turn_runner.start_turn("tenant-utf8", sess["session_id"], text=text)
    _wait_until(lambda: stub.LAST_RAW is not None)

    raw = stub.LAST_RAW
    assert raw is not None
    # The value survives intact...
    assert stub.LAST_BODY["text"] == text
    # ...and it was sent as UTF-8, not as escapes. 4000 CJK characters are
    # 12,000 UTF-8 bytes but 24,000 bytes of \uXXXX.
    assert b"\\u4e2d" not in raw
    assert text.encode("utf-8") in raw
    # The forwarded size tracks the text size instead of doubling it.
    assert len(raw) < 2 * len(text.encode("utf-8"))


def test_an_oversized_turn_gives_the_approval_back(monkeypatch, turn_stub):
    """Round 8 finding: the route consumes the approval before start_turn. A
    harness 413 happens before ConverseLoop, so nothing redeemed it — but
    without `pre_harness` the router keeps it spent and the proposal is burned
    permanently, with no way to retry."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 413
    stub.IMMEDIATE_BODY = {"error": {"message": "request body exceeds the harness cap"}}

    sess = _new_session("tenant-413-confirm")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-413-confirm", sess["session_id"],
                               confirm={"confirmationId": "c-1", "approved": True})
    exc = ei.value
    assert exc.status_code == 413
    # THE assertion: this is what lets routers/sessions.py hand the approval
    # back. NOT pre_harness — this request did reach the harness; it was refused
    # in the body reader, before validation or runner entry.
    assert exc.approval_unredeemed is True
    assert exc.pre_harness is False


def test_several_huge_messages_are_each_clipped(monkeypatch):
    """The policy is clip-then-drop, and the comment used to claim at most one
    message is ever truncated. Four 200 KiB messages are four clipped
    survivors, so the claim was wrong and this pins what actually happens."""
    messages = [{"role": "user", "text": f"m{i} " + "z" * 200_000} for i in range(10)]
    fitted = turn_runner._fit_prior_context(messages)

    assert _ctx_bytes(fitted) <= turn_runner.MAX_PRIOR_CONTEXT_BYTES
    assert len(fitted) > 1, "several survive, they are not collapsed to one"
    for msg in fitted:
        assert len(msg["text"].encode("utf-8")) <= turn_runner.MAX_PRIOR_MESSAGE_BYTES
        assert msg["text"].startswith(turn_runner._TRUNCATION_MARKER)
    # ...and an ordinary-sized message is still returned byte-for-byte.
    small = [{"role": "user", "text": "ordinary"}]
    assert turn_runner._fit_prior_context(small) == small


# --------------------------------------------------------------------------- #
# The forwarded body is bounded by MEASUREMENT, not by arithmetic.
# --------------------------------------------------------------------------- #
def test_json_escaping_cannot_push_the_forward_over_the_ceiling(monkeypatch, turn_stub):
    """Round 9 finding: the prior-context budget counted DECODED utf-8 bytes,
    but JSON escapes a quote to two bytes and a control character to six. Four
    64 KiB messages of quotes are 262,144 bytes of context that serialise to
    524,288 — so a legal turn could still exceed the harness ceiling."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.SCRIPT = [{"type": "turn_complete", "data": {"stop_reason": "end_turn"}}]

    sess = _new_session("tenant-escaping")
    session_id = sess["session_id"]
    # Prior context made entirely of quotes: maximal JSON expansion. Sized at
    # 32,768 per message so eight of them fill MAX_PRIOR_CONTEXT_BYTES exactly
    # (8 x 32,768 = 262,144) rather than stopping short of it.
    for i in range(4):
        tid = f"quote-turn-{i}"
        session_store.append_event(session_id, tid, "turn_started", {"text": '"' * 32_768})
        session_store.append_event(session_id, tid, "text_delta", {"text": '"' * 32_768})
        session_store.append_event(session_id, tid, "turn_complete", {"stop_reason": "end_turn"})

    # Sized so the sum genuinely exceeds the ceiling: 262,144 decoded bytes of
    # quotes serialise to 524,288, and 1,480,000 + 524,288 > 2,000,000. With a
    # smaller message the test passes whether or not the trim exists, which is
    # exactly how the first version of it reported a defect as fixed.
    text = "x" * 1_500_000
    fitted = turn_runner._prior_messages(session_id, exclude_turn_id="none")
    assert _ctx_bytes(fitted) == turn_runner.MAX_PRIOR_CONTEXT_BYTES, (
        "the fixture must fill the context budget, or this passes whether or "
        "not the trim exists — which is how its first version reported a "
        "defect as fixed")

    turn_runner.start_turn("tenant-escaping", session_id, text=text)
    _wait_until(lambda: stub.LAST_RAW is not None)

    # THE assertion: what actually went on the wire fits the harness ceiling.
    assert len(stub.LAST_RAW) <= turn_runner.MAX_FORWARD_BYTES
    # ...it was over before trimming, so the trim is what did it.
    assert len(text.encode()) + _ctx_bytes(fitted) * 2 > turn_runner.MAX_FORWARD_BYTES
    # ...and the user's own message survived intact; only context was trimmed.
    assert stub.LAST_BODY["text"] == text
    assert len(stub.LAST_BODY["messages"]) < len(fitted)


def test_encode_turn_body_trims_oldest_first():
    payload = {
        "tenant_id": "t", "session_id": "s", "turn_id": "u", "drawing_id": "d",
        "text": "the ask",
        "messages": [{"role": "user", "text": f"m{i} " + '"' * 300_000} for i in range(6)],
    }
    raw = turn_runner._encode_turn_body(payload)

    assert len(raw) <= turn_runner.MAX_FORWARD_BYTES
    kept = payload["messages"]
    assert len(kept) < 6, "context must actually be trimmed"
    # The survivors are the NEWEST ones, contiguous with the end.
    assert kept[-1]["text"].startswith("m5 ")
    assert json.loads(raw)["text"] == "the ask"


def test_an_unshrinkable_payload_is_refused_before_it_is_posted(monkeypatch, turn_stub):
    """With no prior context left to drop, posting a body the harness will
    refuse buys nothing. Answer here, and mark the approval unredeemed: nothing
    left the process, so no confirmation can have been touched."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    monkeypatch.setattr(turn_runner, "MAX_FORWARD_BYTES", 5_000)

    sess = _new_session("tenant-unshrinkable")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-unshrinkable", sess["session_id"], text="y" * 50_000)
    exc = ei.value
    assert exc.status_code == 413
    assert exc.error_code == ErrorCode.BAD_PARAMS
    assert exc.approval_unredeemed is True
    assert stub.LAST_RAW is None, "nothing may be posted"
    assert session_store.get_session(sess["session_id"])["active_turn_id"] is None


# --------------------------------------------------------------------------- #
# 401 and 429 are refused before anything can redeem a confirmation.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status,body,expected_code", [
    (401, {"grant_required": True, "error": {"message": "no grant"}}, ErrorCode.GRANT_REQUIRED),
    (429, {"errorCode": "llm_rate_limited", "message": "slow down"}, ErrorCode.LLM_RATE_LIMITED),
    (413, {"error": {"message": "too big"}}, ErrorCode.BAD_PARAMS),
])
def test_pre_redemption_refusals_give_the_approval_back(monkeypatch, turn_stub,
                                                        status, body, expected_code):
    """SpineTurnAdapter.runTurn resolves the grant FIRST, before the session
    mirror and before ConverseLoop, and the harness auth 401 lands even earlier
    than that. So none of these can have redeemed a confirmation — but the app
    consumes the approval before start_turn, so without this the proposal is
    burned permanently and the client is told to retry something already spent."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = status
    stub.IMMEDIATE_BODY = body

    sess = _new_session(f"tenant-unredeemed-{status}")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn(f"tenant-unredeemed-{status}", sess["session_id"],
                               confirm={"confirmationId": "c-1", "approved": True})
    exc = ei.value
    assert exc.status_code == status
    assert exc.error_code == expected_code
    assert exc.approval_unredeemed is True


def test_an_ambiguous_rejection_still_keeps_the_approval_spent():
    """The fail-safe default. Anything not reasoned about is treated as "the
    harness may have acted", so an approval whose tool call might be running is
    never handed back."""
    exc = turn_runner.TurnRejected(502, ErrorCode.BROKER_UNREACHABLE, "stream died")
    assert exc.approval_unredeemed is False
    assert exc.pre_harness is False
    # ...and pre_harness implies it, never the reverse.
    assert turn_runner.TurnRejected(502, ErrorCode.BROKER_UNREACHABLE, "x",
                                    pre_harness=True).approval_unredeemed is True


def test_an_oversized_instant_assignment_header_never_reaches_the_wire(monkeypatch, turn_stub):
    """Round 10 finding: the assignment header was base64-encoded with no size
    check, while assignment validation keeps extra fields and bounds nothing.
    Past node's header limit the PARSER answers 431 before the handler runs, so
    the app never even sees a status it classifies — and a confirm turn stayed
    consumed. Bounding it here keeps it off the wire."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")

    sess = _new_session("tenant-big-header")
    huge = {"executor_id": "e", "session": "s", "padding": "p" * 40_000}
    monkeypatch.setattr(turn_runner.instant_execution, "assignment_for_session",
                        lambda *_a: huge)

    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-big-header", sess["session_id"],
                               confirm={"confirmationId": "c-1", "approved": True})
    exc = ei.value
    assert exc.status_code == 413
    assert exc.approval_unredeemed is True
    assert stub.LAST_RAW is None, "an unsendable request must not be posted"
    assert session_store.get_session(sess["session_id"])["active_turn_id"] is None


@pytest.mark.parametrize("status", [400, 431])
def test_pre_runner_request_rejections_give_the_approval_back(monkeypatch, turn_stub, status):
    """400 is the harness's own request validation and 431 is node's parser
    refusing oversized headers before the handler runs. Both precede runner
    entry, so a confirm refused this way must stay retryable."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = status
    stub.IMMEDIATE_BODY = {"error": {"message": "rejected"}}

    sess = _new_session(f"tenant-prerunner-{status}")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn(f"tenant-prerunner-{status}", sess["session_id"],
                               confirm={"confirmationId": "c-1", "approved": True})
    exc = ei.value
    assert exc.status_code == 400
    assert exc.error_code == ErrorCode.BAD_PARAMS
    assert exc.approval_unredeemed is True


@pytest.mark.parametrize("status,reason,expected_status,expected_code", [
    (409, "missing", 409, ErrorCode.BAD_PARAMS),
    (409, "already_decided", 409, ErrorCode.BAD_PARAMS),
    (410, "expired", 410, ErrorCode.CONFIRMATION_EXPIRED),
])
def test_harness_confirmation_refusal_is_not_broker_unreachable(
        monkeypatch, turn_stub, status, reason, expected_status, expected_code):
    """R2-F: harness server.ts answers a ConfirmationInvalidError with 409
    (410 when expired). ConverseLoop refused the confirm before acting, so it
    is a caller-visible approval conflict that gives the approval back, never
    the catch-all 502 BROKER_UNREACHABLE."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = status
    stub.IMMEDIATE_BODY = {"error": {"message": "unknown confirmation: c-1",
                                     "code": "confirmation_invalid", "reason": reason}}

    sess = _new_session(f"tenant-confirm-{status}-{reason}")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn(f"tenant-confirm-{status}-{reason}", sess["session_id"],
                               confirm={"confirmationId": "c-1", "approved": True})
    exc = ei.value
    assert exc.status_code == expected_status
    assert exc.error_code == expected_code
    assert exc.error_code != ErrorCode.BROKER_UNREACHABLE
    assert "unknown confirmation" in exc.message
    assert exc.approval_unredeemed is True
    assert session_store.get_session(sess["session_id"])["active_turn_id"] is None


def test_a_harness_500_stays_ambiguous(monkeypatch, turn_stub):
    """The line this must not cross. A 500 can be raised AFTER ConverseLoop
    resolved a confirmation and began acting on it, so the approval stays
    spent."""
    url, stub = turn_stub
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("TURN_MAX_S", "30")
    stub.IMMEDIATE_STATUS = 500
    stub.IMMEDIATE_BODY = {"error": {"message": "boom"}}

    sess = _new_session("tenant-500")
    with pytest.raises(turn_runner.TurnRejected) as ei:
        turn_runner.start_turn("tenant-500", sess["session_id"],
                               confirm={"confirmationId": "c-1", "approved": True})
    exc = ei.value
    assert exc.status_code == 502
    assert exc.error_code == ErrorCode.BROKER_UNREACHABLE
    assert exc.approval_unredeemed is False, (
        "a 500 may follow a redeemed confirmation; un-spending it is the "
        "double execution consume-once prevents"
    )
