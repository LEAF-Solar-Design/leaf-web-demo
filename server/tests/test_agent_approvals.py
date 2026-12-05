"""
Binary acceptance for S4: POST /api/agent/approvals/{confirmation_id}
(sessions wire spec, gap audit §2.1.5 / CONTRACT-ADDENDUM sessions addendum).

Covers:
  * record-only: 200 {resolved:true, approved} on a fresh confirmation, and
    it NEVER starts a turn (try_begin_turn is never invoked; active_turn_id
    is untouched).
  * a `confirmation_resolved` event is appended into the approval's OWN
    session log with {confirmation_id, approved, by}.
  * unknown confirmation_id -> 404 bad_params.
  * cross-tenant confirmation_id -> 404 bad_params, IDENTICAL shape to the
    unknown case (no existence leak).
  * a second decision on an already-decided confirmation_id -> 409
    bad_params, and the original decision is left unchanged.
  * an expired-but-undecided confirmation is still recorded (200, not 410 --
    the 410 belongs to the subsequent /messages{confirm} call, not this one).
  * approved=false (reject) round-trips too.

Hermetic: in-process TestClient wrapping only routers/agent.py. SESSIONS_DB is
redirected to a fresh tmp path BEFORE the first import of session_store (read
once at import time, identical posture to tests/test_session_store.py) so the
real server/sessions.db is never touched.

Run:  cd server && python -m pytest tests/test_agent_approvals.py -q
"""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

_TMP_DIR = Path(tempfile.mkdtemp(prefix="agent-approvals-test-"))
_TMP_DB = _TMP_DIR / "sessions.db"
os.environ.setdefault("SESSIONS_DB", str(_TMP_DB))
os.environ.setdefault("LEAF_AUTH_LIVE", "0")  # legacy X-Tenant-Id header stub

import sys  # noqa: E402
SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import pytest  # noqa: E402

import agent_gate  # noqa: E402  (reads its env paths per call — safe to import here)
import session_store  # noqa: E402  (import after env redirect, by design)
from agent_policy import AgentAction  # noqa: E402
from routers import agent as agent_router  # noqa: E402

REAL_DB_PATH = SERVER_DIR / "sessions.db"

# The live :8130 stack legitimately owns a real server/sessions.db on a dev
# machine — its EXISTENCE is not test pollution (same posture as
# test_session_store.py). The invariant is that this SUITE never touches it:
# snapshot (mtime, size) at import, assert unchanged.
def _real_db_snapshot():
    try:
        st = REAL_DB_PATH.stat()
        return (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return None
_REAL_DB_AT_IMPORT = _real_db_snapshot()


def test_sessions_db_isolated_to_tmp_path():
    # In a combined multi-file run, whichever test module imported session_store
    # FIRST won the os.environ.setdefault race and bound SESSIONS_DB to ITS tmp
    # dir — so assert the redirect is real (never the repo's own sessions.db),
    # not that it equals THIS file's tmp path.
    assert session_store.DB_PATH != REAL_DB_PATH
    assert "sessions.db" in session_store.DB_PATH.name
    session_store.ensure_started()
    assert _real_db_snapshot() == _REAL_DB_AT_IMPORT, (
        f"this suite MODIFIED the real DB at {REAL_DB_PATH} "
        f"(snapshot changed since import) — SESSIONS_DB redirect leaked"
    )


# --------------------------------------------------------------------------- #
# HTTP harness: minimal FastAPI app wrapping ONLY the agent (approvals) router
# --------------------------------------------------------------------------- #
@pytest.fixture()
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from envelopes import install_error_handlers

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(agent_router.router)
    return TestClient(app, raise_server_exceptions=False)


def _h(tenant: str) -> dict:
    return {"X-Tenant-Id": tenant}


_counter = [0]


def _seed_approval(tenant_id: str = "tenant-a", ttl_s: float = 300,
                    tool: str = "write_wire_run") -> dict:
    """Create a session + a pending approval row, return {session_id,
    turn_id, confirmation_id, tenant_id}."""
    _counter[0] += 1
    n = _counter[0]
    # "-appr-" namespaces this module's minted ids: full-suite runs share one
    # SESSIONS_DB (tests/conftest.py's setdefault wins for every module), and
    # approvals.confirmation_id is globally UNIQUE, so bare "confirm-{n}"
    # counters collide across modules (this one bit test_sessions_routes.py).
    sess = session_store.get_or_create_session(tenant_id, f"drawing-appr-{n}")
    turn_id = f"turn-appr-{n}"
    confirmation_id = f"confirm-appr-{n}"
    session_store.create_approval(
        confirmation_id, sess["session_id"], tenant_id, turn_id,
        tool=tool, params={"length_ft": 12}, capability="drawing.write",
        rationale="adds a home-run", kind="proposed_run",
        payload={"preview": "ok"}, ttl_s=ttl_s,
    )
    return {
        "session_id": sess["session_id"],
        "turn_id": turn_id,
        "confirmation_id": confirmation_id,
        "tenant_id": tenant_id,
    }


# --------------------------------------------------------------------------- #
# happy path: record-only, never starts a turn
# --------------------------------------------------------------------------- #
def test_decide_approved_records_and_returns_resolved_shape(client):
    seed = _seed_approval()
    r = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": True}, headers=_h(seed["tenant_id"]),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["resolved"] is True
    assert body["approved"] is True

    stored = session_store.get_approval(seed["confirmation_id"])
    assert stored["decided"] is True
    assert stored["approved"] is True
    assert stored["decided_by"] == seed["tenant_id"]


def test_decide_rejected_round_trips_false(client):
    seed = _seed_approval()
    r = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": False}, headers=_h(seed["tenant_id"]),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["resolved"] is True
    assert body["approved"] is False

    stored = session_store.get_approval(seed["confirmation_id"])
    assert stored["decided"] is True
    assert stored["approved"] is False


def test_decide_never_starts_a_turn(client, monkeypatch):
    seed = _seed_approval()

    def _boom(*a, **kw):
        raise AssertionError("decide_approval must NEVER call try_begin_turn")

    monkeypatch.setattr(session_store, "try_begin_turn", _boom)

    before = session_store.get_session(seed["session_id"])
    assert before["active_turn_id"] is None

    r = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": True}, headers=_h(seed["tenant_id"]),
    )
    assert r.status_code == 200, r.text

    after = session_store.get_session(seed["session_id"])
    assert after["active_turn_id"] is None  # unchanged -- no turn was started


def test_decide_appends_confirmation_resolved_event_to_session_log(client):
    seed = _seed_approval()
    before_last_seq = session_store.get_session(seed["session_id"])["last_seq"]

    r = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": True}, headers=_h(seed["tenant_id"]),
    )
    assert r.status_code == 200, r.text

    events = session_store.events_after(seed["session_id"], after_seq=before_last_seq)
    matching = [e for e in events if e["type"] == "confirmation_resolved"]
    assert len(matching) == 1, f"expected exactly one confirmation_resolved event, got {events}"
    ev = matching[0]
    assert ev["session_id"] == seed["session_id"]
    assert ev["turn_id"] == seed["turn_id"]
    assert ev["data"] == {
        "confirmation_id": seed["confirmation_id"],
        "approved": True,
        "by": seed["tenant_id"],
    }


# --------------------------------------------------------------------------- #
# no existence leak: unknown and cross-tenant collapse to the SAME 404
# --------------------------------------------------------------------------- #
def test_decide_unknown_confirmation_id_404_bad_params(client):
    r = client.post(
        "/api/agent/approvals/no-such-confirmation",
        json={"approved": True}, headers=_h("tenant-a"),
    )
    assert r.status_code == 404, r.text
    body = r.json()
    assert body["error"]["error_code"] == "BAD_PARAMS"


def test_decide_cross_tenant_404_bad_params_same_shape_as_unknown(client):
    seed = _seed_approval(tenant_id="tenant-owner")

    unknown_r = client.post(
        "/api/agent/approvals/no-such-confirmation-xyz",
        json={"approved": True}, headers=_h("tenant-owner"),
    )
    cross_r = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": True}, headers=_h("tenant-intruder"),
    )

    assert unknown_r.status_code == 404
    assert cross_r.status_code == 404
    assert unknown_r.json()["error"]["error_code"] == cross_r.json()["error"]["error_code"] == "BAD_PARAMS"

    # the cross-tenant attempt must NOT have decided the approval
    stored = session_store.get_approval(seed["confirmation_id"])
    assert stored["decided"] is False


def test_list_pending_approvals_returns_only_callers_live_rows(client):
    first = _seed_approval(tenant_id="tenant-pending-api", tool="drape-arrays")
    second = _seed_approval(tenant_id="tenant-pending-api", tool="second-tool")
    _seed_approval(tenant_id="tenant-pending-intruder", tool="private-tool")
    session_store.decide_approval(second["confirmation_id"], False, by="tenant-pending-api")

    r = client.get(
        f"/api/agent/approvals/pending?session_id={first['session_id']}&limit=10",
        headers=_h("tenant-pending-api"),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 1
    assert body["approvals"] == [{
        "confirmation_id": first["confirmation_id"],
        "session_id": first["session_id"],
        "turn_id": first["turn_id"],
        "tool": "drape-arrays",
        "params": {"length_ft": 12},
        "capability": "drawing.write",
        "rationale": "adds a home-run",
        "kind": "proposed_run",
        "payload": {"preview": "ok"},
        "decided": False,
        "approved": None,
        "resume_required": False,
        "created_at": session_store.get_approval(first["confirmation_id"])["created_at"],
        "expires_at": session_store.get_approval(first["confirmation_id"])["expires_at"],
    }]


def test_pending_approval_carries_the_payload_that_makes_it_judgeable(client):
    """A reloaded chip must show WHAT it approves. Dropping `payload` left a
    platform self-edit rendering as a generic "Run requested tool" line with
    no paths — an approval the operator could not judge (sol-critic #417)."""
    _counter[0] += 1
    n = _counter[0]
    tenant_id = "tenant-customize-api"
    sess = session_store.get_or_create_session(tenant_id, f"drawing-cust-{n}")
    payload = {
        "op": "propose",
        "title": "lightmode",
        "edit_count": 2,
        "edits": [
            {"path": "console/App.jsx", "action": "write", "bytes": 3},
            {"path": "web/src/auth.js", "action": "write", "bytes": 4},
        ],
    }
    session_store.create_approval(
        f"confirm-cust-{n}", sess["session_id"], tenant_id, f"turn-cust-{n}",
        tool=None, params=None, capability=None, rationale=None,
        kind="customize_platform", payload=payload, ttl_s=300,
    )

    r = client.get(
        f"/api/agent/approvals/pending?session_id={sess['session_id']}",
        headers=_h(tenant_id),
    )
    assert r.status_code == 200, r.text
    approval = r.json()["approvals"][0]
    assert approval["kind"] == "customize_platform"
    assert approval["payload"] == payload
    paths = [e["path"] for e in approval["payload"]["edits"]]
    assert "web/src/auth.js" in paths


def test_list_pending_approvals_recovers_same_actor_decided_unconsumed(client):
    seed = _seed_approval(tenant_id="tenant-resume-api", tool="drape-arrays")
    assert session_store.decide_approval(
        seed["confirmation_id"], True, by="tenant-resume-api") == "recorded"

    r = client.get(
        f"/api/agent/approvals/pending?session_id={seed['session_id']}",
        headers=_h("tenant-resume-api"),
    )
    assert r.status_code == 200, r.text
    approval = r.json()["approvals"][0]
    assert approval["confirmation_id"] == seed["confirmation_id"]
    assert approval["approved"] is True
    assert approval["resume_required"] is True


def test_list_pending_approvals_cross_tenant_session_is_same_as_unknown(client):
    seed = _seed_approval(tenant_id="tenant-session-owner")
    cross = client.get(
        f"/api/agent/approvals/pending?session_id={seed['session_id']}",
        headers=_h("tenant-session-intruder"),
    )
    unknown = client.get(
        "/api/agent/approvals/pending?session_id=no-such-session",
        headers=_h("tenant-session-intruder"),
    )
    assert cross.status_code == unknown.status_code == 404
    assert cross.json()["error"]["error_code"] == unknown.json()["error"]["error_code"] == "session_not_found"


def test_same_decision_retry_is_idempotent_but_opposite_retry_is_rejected(client):
    approved = _seed_approval(tenant_id="tenant-idempotent")
    first = client.post(
        f"/api/agent/approvals/{approved['confirmation_id']}",
        json={"approved": True}, headers=_h("tenant-idempotent"),
    )
    same = client.post(
        f"/api/agent/approvals/{approved['confirmation_id']}",
        json={"approved": True}, headers=_h("tenant-idempotent"),
    )
    opposite = client.post(
        f"/api/agent/approvals/{approved['confirmation_id']}",
        json={"approved": False}, headers=_h("tenant-idempotent"),
    )
    assert first.status_code == 200
    assert same.status_code == 200
    assert same.json()["already_resolved"] is True
    assert opposite.status_code == 409
    assert session_store.get_approval(approved["confirmation_id"])["approved"] is True


# --------------------------------------------------------------------------- #
# already-decided -> 409, original decision preserved
# --------------------------------------------------------------------------- #
def test_decide_already_decided_409_bad_params_preserves_original(client):
    seed = _seed_approval()
    first = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": True}, headers=_h(seed["tenant_id"]),
    )
    assert first.status_code == 200, first.text

    second = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": False}, headers=_h(seed["tenant_id"]),
    )
    assert second.status_code == 409, second.text
    assert second.json()["error"]["error_code"] == "BAD_PARAMS"

    # the original 'approved: True' decision must be unchanged
    stored = session_store.get_approval(seed["confirmation_id"])
    assert stored["approved"] is True

    # and only ONE confirmation_resolved event was ever appended
    events = session_store.events_after(seed["session_id"], after_seq=0)
    matching = [e for e in events if e["type"] == "confirmation_resolved"]
    assert len(matching) == 1


# --------------------------------------------------------------------------- #
# expired-but-undecided is still recorded (the 410 lives on /messages{confirm})
# --------------------------------------------------------------------------- #
def test_decide_expired_but_undecided_still_records_200_not_410(client):
    seed = _seed_approval(ttl_s=0.05)
    time.sleep(0.15)

    pre = session_store.get_approval(seed["confirmation_id"])
    assert pre["expired"] is True
    assert pre["decided"] is False

    r = client.post(
        f"/api/agent/approvals/{seed['confirmation_id']}",
        json={"approved": True}, headers=_h(seed["tenant_id"]),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["resolved"] is True
    assert body["approved"] is True

    stored = session_store.get_approval(seed["confirmation_id"])
    assert stored["decided"] is True
    assert stored["approved"] is True


# --------------------------------------------------------------------------- #
# spine unification (census #12 chip 1): a recorded decision bridges into the
# §18 gate store, whose args-bound record the resume turn's gate consult
# redeems before any dispatch.
# --------------------------------------------------------------------------- #
_WRITE_ACTION = AgentAction(
    name="run_write_tool", description="", rung=3,
    required_capability="converse", policy="always_confirm", dispatch={},
)


def _seed_both_stores(tmp_path, monkeypatch, tenant_id: str, gate_ttl_s: int = 300) -> str:
    """Seed the gate's pending record (it mints the id in the live flow) plus the
    matching session_store row; return the shared confirmation_id."""
    monkeypatch.setenv("LEAF_AGENT_APPROVALS_DIR", str(tmp_path / "gate-approvals"))
    monkeypatch.setenv("LEAF_AGENT_AUDIT", str(tmp_path / "gate-audit.jsonl"))
    sess = session_store.get_or_create_session(tenant_id, f"drawing-{tenant_id}")
    record = agent_gate.create_pending(
        tenant_id=tenant_id, session_id=sess["session_id"], turn_id="turn-bridge",
        action=_WRITE_ACTION, args={"tool": "add-panel", "params": {"col": 2}},
        ttl_s=gate_ttl_s,
    )
    cid = record["confirmation_id"]
    session_store.create_approval(
        cid, sess["session_id"], tenant_id, "turn-bridge",
        tool="add-panel", params={"col": 2}, capability="drawing.write",
        rationale="approval required by policy", kind="run_capability",
        payload=None, ttl_s=300,
    )
    return cid


def test_decide_approved_bridges_grant_into_gate_store(client, tmp_path, monkeypatch):
    cid = _seed_both_stores(tmp_path, monkeypatch, "tenant-bridge-a")
    r = client.post(f"/api/agent/approvals/{cid}",
                    headers=_h("tenant-bridge-a"), json={"approved": True})
    assert r.status_code == 200, r.text
    gate_rec = agent_gate.read_pending(cid)
    assert gate_rec is not None
    assert gate_rec["granted"] is True
    assert gate_rec["denied"] is False
    assert gate_rec["decided_by"] == "tenant-bridge-a"


def test_decide_rejected_bridges_deny_into_gate_store(client, tmp_path, monkeypatch):
    cid = _seed_both_stores(tmp_path, monkeypatch, "tenant-bridge-d")
    r = client.post(f"/api/agent/approvals/{cid}",
                    headers=_h("tenant-bridge-d"), json={"approved": False})
    assert r.status_code == 200, r.text
    gate_rec = agent_gate.read_pending(cid)
    assert gate_rec is not None
    assert gate_rec["granted"] is False
    assert gate_rec["denied"] is True


def test_decide_gate_write_failure_aborts_before_recording_then_retry_succeeds(
        client, tmp_path, monkeypatch):
    """Gate-first ordering (review round 1 finding): a gate-store write failure
    must abort the request BEFORE the session_store decision is recorded — the
    click stays retryable and the stuck divergence 'session row consumed / gate
    record pending' (which would re-propose an already-consumed id) can never
    form."""
    cid = _seed_both_stores(tmp_path, monkeypatch, "tenant-bridge-f")

    def _boom(*_a, **_k):
        raise OSError("gate store write failed")

    orig = agent_gate.grant_approval
    agent_gate.grant_approval = _boom
    try:
        r = client.post(f"/api/agent/approvals/{cid}",
                        headers=_h("tenant-bridge-f"), json={"approved": True})
    finally:
        agent_gate.grant_approval = orig

    assert r.status_code == 503, r.text
    assert session_store.get_approval(cid)["decided"] is False  # nothing recorded
    gate_rec = agent_gate.read_pending(cid)
    assert gate_rec["granted"] is False and gate_rec["denied"] is False

    # The retry lands both stores.
    r2 = client.post(f"/api/agent/approvals/{cid}",
                     headers=_h("tenant-bridge-f"), json={"approved": True})
    assert r2.status_code == 200, r2.text
    assert agent_gate.read_pending(cid)["granted"] is True
    assert session_store.get_approval(cid)["decided"] is True


def test_decide_gate_expired_answers_410_and_records_nothing(client, tmp_path, monkeypatch):
    """Approve on an EXPIRED gate record: the gate auto-denies it, so recording
    a session-side approve would put the two stores in contradiction — 410,
    nothing recorded (round-2 review finding: outcomes handled, not ignored)."""
    cid = _seed_both_stores(tmp_path, monkeypatch, "tenant-bridge-x", gate_ttl_s=-1)
    r = client.post(f"/api/agent/approvals/{cid}",
                    headers=_h("tenant-bridge-x"), json={"approved": True})
    assert r.status_code == 410, r.text
    assert session_store.get_approval(cid)["decided"] is False
    gate_rec = agent_gate.read_pending(cid)
    assert gate_rec["denied"] is True  # the auto-deny stands


def _pending_ids(client, tenant_id: str, session_id: str) -> list:
    r = client.get(f"/api/agent/approvals/pending?session_id={session_id}",
                   headers=_h(tenant_id))
    assert r.status_code == 200, r.text
    return [a["confirmation_id"] for a in r.json()["approvals"]]


def test_pending_omits_gate_expired_approval_before_and_after_its_410(client, tmp_path, monkeypatch):
    """The gate deadline (300 s) is shorter than the session row's (600 s): a
    gate-backed approval past its gate deadline answers 410 on decide, so the
    pending list must stop offering it, both before the click and after the
    410 (staging 2026-12-05: the row kept Approve/Deny on every 5 s poll)."""
    tenant = "tenant-bridge-xp"
    cid = _seed_both_stores(tmp_path, monkeypatch, tenant, gate_ttl_s=-1)
    session_id = session_store.get_approval(cid)["session_id"]
    assert session_store.get_approval(cid)["expired"] is False  # session row still live

    assert cid not in _pending_ids(client, tenant, session_id)

    r = client.post(f"/api/agent/approvals/{cid}", headers=_h(tenant), json={"approved": True})
    assert r.status_code == 410, r.text
    assert cid not in _pending_ids(client, tenant, session_id)


def test_pending_keeps_gate_backed_approval_while_its_gate_deadline_is_live(client, tmp_path, monkeypatch):
    tenant = "tenant-bridge-live"
    cid = _seed_both_stores(tmp_path, monkeypatch, tenant)
    session_id = session_store.get_approval(cid)["session_id"]
    assert _pending_ids(client, tenant, session_id) == [cid]


def test_pending_session_only_approval_lists_until_its_own_deadline(client, tmp_path, monkeypatch):
    """No gate record: the session deadline alone decides."""
    monkeypatch.setenv("LEAF_AGENT_APPROVALS_DIR", str(tmp_path / "gate-approvals-none"))
    monkeypatch.setenv("LEAF_AGENT_AUDIT", str(tmp_path / "gate-audit.jsonl"))
    seed = _seed_approval(tenant_id="tenant-session-only", ttl_s=0.3)
    assert agent_gate.read_pending(seed["confirmation_id"]) is None
    assert seed["confirmation_id"] in _pending_ids(client, seed["tenant_id"], seed["session_id"])
    time.sleep(0.45)
    assert seed["confirmation_id"] not in _pending_ids(client, seed["tenant_id"], seed["session_id"])


def test_pending_limit_applies_after_dropping_gate_expired_rows(client, tmp_path, monkeypatch):
    """limit=1 with a NEWER gate-expired row and an OLDER live one: the live
    one is listed (the limit must not be spent on a row the filter drops)."""
    tenant = "tenant-limit-after-filter"
    live = _seed_both_stores(tmp_path, monkeypatch, tenant)
    time.sleep(0.02)  # created_at orders newest first
    expired = _seed_both_stores(tmp_path, monkeypatch, tenant, gate_ttl_s=-1)
    session_id = session_store.get_approval(live)["session_id"]
    assert session_store.get_approval(expired)["session_id"] == session_id
    r = client.get(f"/api/agent/approvals/pending?session_id={session_id}&limit=1",
                   headers=_h(tenant))
    assert r.status_code == 200, r.text
    assert [a["confirmation_id"] for a in r.json()["approvals"]] == [live]
    assert r.json()["count"] == 1


class _CountingCursor:
    def __init__(self, queries: list):
        self.queries = queries

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.queries.append((sql, params))

    def fetchall(self):
        return []

    def fetchone(self):
        return None


class _CountingDb:
    def __init__(self):
        self.queries: list = []

    def cursor(self):
        return _CountingCursor(self.queries)


def test_pending_reads_every_candidate_gate_record_in_one_query(client, monkeypatch):
    """Postgres gate store: several listed rows cost ONE gate query, not one
    query and pool checkout per row on every 5 s poll."""
    import types
    db = _CountingDb()
    fake_store = types.SimpleNamespace(
        _load_platform=lambda: (db, None),
        _approval_record=lambda row: dict(row) if row else None,
    )
    monkeypatch.setattr(agent_gate, "_using_postgres", lambda: True)
    monkeypatch.setattr(agent_gate, "_pg_store", lambda: fake_store)
    tenant = "tenant-batch-gate-read"
    sess = session_store.get_or_create_session(tenant, "drawing-appr-batch-gate-read")
    cids = [f"confirm-appr-batch-{i}" for i in range(4)]
    for cid in cids:
        session_store.create_approval(
            cid, sess["session_id"], tenant, "turn-appr-batch",
            tool="add-panel", params={"col": 1}, capability="drawing.write",
            rationale="batch", kind="run_capability", payload=None, ttl_s=300,
        )
    assert sorted(_pending_ids(client, tenant, sess["session_id"])) == sorted(cids)
    assert len(db.queries) == 1, db.queries
    sql, params = db.queries[0]
    assert "ANY" in sql
    assert sorted(params[0]) == sorted(cids)


def test_approval_event_carries_the_earlier_of_gate_and_session_deadlines(tmp_path, monkeypatch):
    """A live proposed_run / confirmation_required event gets the effective
    decision deadline, so a reload after it lapsed renders Expired."""
    import turn_runner
    tenant = "tenant-event-deadline"
    cid = _seed_both_stores(tmp_path, monkeypatch, tenant, gate_ttl_s=60)
    gate_deadline = agent_gate._parse_iso(agent_gate.read_pending(cid)["expires_at"]).timestamp()
    session_deadline = session_store.get_approval(cid)["expires_at"]
    assert gate_deadline < session_deadline
    data = {"confirmation_id": cid, "tool": "add-panel"}
    out = turn_runner.approval_event_with_deadline(tenant, data)
    assert out["expires_at"] == gate_deadline
    assert out["tool"] == "add-panel"
    assert "expires_at" not in data  # the harness event is never mutated
    # Another tenant's id never lends its deadline.
    assert turn_runner.approval_event_with_deadline("tenant-event-other", data) == data
    # Malformed payloads pass through untouched.
    assert turn_runner.approval_event_with_deadline(tenant, {"tool": "x"}) == {"tool": "x"}
    assert turn_runner.approval_event_with_deadline(tenant, ["x"]) == ["x"]


def test_approval_event_without_gate_record_carries_the_session_deadline(tmp_path, monkeypatch):
    import turn_runner
    monkeypatch.setenv("LEAF_AGENT_APPROVALS_DIR", str(tmp_path / "gate-approvals-none"))
    monkeypatch.setenv("LEAF_AGENT_AUDIT", str(tmp_path / "gate-audit.jsonl"))
    seed = _seed_approval(tenant_id="tenant-event-session-only", ttl_s=120)
    out = turn_runner.approval_event_with_deadline(
        seed["tenant_id"], {"confirmation_id": seed["confirmation_id"]})
    assert out["expires_at"] == session_store.get_approval(seed["confirmation_id"])["expires_at"]


def test_decide_contradicting_gate_decision_409_leaves_session_untouched(client, tmp_path, monkeypatch):
    """The gate already recorded denied: an approve click must refuse (409)
    rather than let the session row diverge; the SAME-direction retry then
    completes the session half."""
    cid = _seed_both_stores(tmp_path, monkeypatch, "tenant-bridge-c")
    agent_gate.deny_approval(cid, by="tenant-bridge-c")

    r = client.post(f"/api/agent/approvals/{cid}",
                    headers=_h("tenant-bridge-c"), json={"approved": True})
    assert r.status_code == 409, r.text
    assert session_store.get_approval(cid)["decided"] is False

    r2 = client.post(f"/api/agent/approvals/{cid}",
                     headers=_h("tenant-bridge-c"), json={"approved": False})
    assert r2.status_code == 200, r2.text
    row = session_store.get_approval(cid)
    assert row["decided"] is True and row["approved"] is False


def test_decide_gate_io_error_answers_503_retryable(client, tmp_path, monkeypatch):
    """A transient gate-store read failure must be a retryable error, never a
    silent 'no gate record' that lets the session decision proceed."""
    cid = _seed_both_stores(tmp_path, monkeypatch, "tenant-bridge-io")
    monkeypatch.setattr(agent_gate, "read_pending_strict", lambda _cid: (None, "io_error"))
    r = client.post(f"/api/agent/approvals/{cid}",
                    headers=_h("tenant-bridge-io"), json={"approved": True})
    assert r.status_code == 503, r.text
    assert session_store.get_approval(cid)["decided"] is False


def test_decide_corrupt_gate_record_proceeds_session_only(client, tmp_path, monkeypatch):
    """A corrupt gate record reads as absent-equivalent: the session half still
    records (the gate chain denies that record at resume regardless)."""
    cid = _seed_both_stores(tmp_path, monkeypatch, "tenant-bridge-k")
    agent_gate._approval_path(cid).write_text("{not json", encoding="utf-8")
    r = client.post(f"/api/agent/approvals/{cid}",
                    headers=_h("tenant-bridge-k"), json={"approved": True})
    assert r.status_code == 200, r.text
    assert session_store.get_approval(cid)["decided"] is True
    assert agent_gate.read_pending(cid) is None


def test_concurrent_opposite_decisions_never_diverge_stores(client, tmp_path, monkeypatch):
    """Round-3 review: two OPPOSITE clicks racing must end with the gate file
    and the session row in agreement — grant/deny are atomic under
    agent_gate._state_lock, so exactly one decision wins and the loser observes
    already_decided (409 on contradiction, session untouched)."""
    import threading as _threading

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from envelopes import install_error_handlers

    app2 = FastAPI()
    install_error_handlers(app2)
    app2.include_router(agent_router.router)
    client2 = TestClient(app2, raise_server_exceptions=False)

    for i in range(12):
        tenant = f"tenant-race-{i}"
        cid = _seed_both_stores(tmp_path, monkeypatch, tenant)
        barrier = _threading.Barrier(2)
        status = {}

        def _hit(c, approved, key, _cid=cid, _tenant=tenant):
            barrier.wait()
            r = c.post(f"/api/agent/approvals/{_cid}",
                       headers=_h(_tenant), json={"approved": approved})
            status[key] = r.status_code

        t_a = _threading.Thread(target=_hit, args=(client, True, "approve"))
        t_d = _threading.Thread(target=_hit, args=(client2, False, "deny"))
        t_a.start(); t_d.start()
        t_a.join(10); t_d.join(10)

        gate_rec = agent_gate.read_pending(cid)
        row = session_store.get_approval(cid)
        assert gate_rec is not None
        assert gate_rec["granted"] or gate_rec["denied"], (status, gate_rec)
        assert row["decided"] is True, (status, row)
        assert bool(row["approved"]) == bool(gate_rec["granted"]), (status, gate_rec, row)


def test_decide_without_gate_record_still_records(client, tmp_path, monkeypatch):
    """A sessions-wire-only confirmation_id (pre-spine turn) has no gate record:
    the bridge is a silent not_found and record-only behavior is unchanged."""
    monkeypatch.setenv("LEAF_AGENT_APPROVALS_DIR", str(tmp_path / "gate-approvals-empty"))
    monkeypatch.setenv("LEAF_AGENT_AUDIT", str(tmp_path / "gate-audit.jsonl"))
    seeded = _seed_approval("tenant-nogate")
    r = client.post(f"/api/agent/approvals/{seeded['confirmation_id']}",
                    headers=_h("tenant-nogate"), json={"approved": True})
    assert r.status_code == 200, r.text
    assert r.json()["resolved"] is True
    assert agent_gate.read_pending(seeded["confirmation_id"]) is None


def test_zzz_real_sessions_db_still_absent():
    assert _real_db_snapshot() == _REAL_DB_AT_IMPORT, (
        f"this suite MODIFIED the real DB at {REAL_DB_PATH} "
        f"(snapshot changed since import) — SESSIONS_DB redirect leaked"
    )
