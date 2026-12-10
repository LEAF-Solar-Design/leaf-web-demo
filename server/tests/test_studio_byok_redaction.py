"""Sentinel redaction for the New Studio BYO key vault (P4-S6b). SECRET PATH.

One sentinel key is driven through every surface that could leak it: the vault
routes (success and every error class), log records, stdout and stderr, the
stored row, the turn path into ``turn_runner.start_turn`` and the durable
transcript events ``turn_runner`` writes, including when the key is pasted into
the prompt and when the harness call fails. Database, KMS and Anthropic are
in-process fakes, so this file needs no DATABASE_URL; the raw PostgreSQL
column proof lives in platform/tests/test_studio_byok.py.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import pq

SERVER_DIR = Path(__file__).resolve().parent.parent
# The server tree must win over platform/ for its top-level module names
# (deps, entitlements), whatever pythonpath order the runner was given.
if sys.path[:1] != [str(SERVER_DIR)]:
    sys.path.insert(0, str(SERVER_DIR))

import deps  # noqa: E402
import platform_link  # noqa: E402
import turn_runner  # noqa: E402
from routers import sessions as sessions_router  # noqa: E402

platform_link._ensure_platform_package()
from leaf_platform import deps as platform_deps  # noqa: E402
from leaf_platform import studio_byok as byok  # noqa: E402
from leaf_platform import studio_byok_api  # noqa: E402

SENTINEL = "sk-ant-api03-SENTINEL-DO-NOT-LEAK-9f8e7d6c5b4a1234"
HMAC_KEY = b"s" * 32


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class FakeConn:
    """Just enough of a psycopg connection for studio_byok's five statements."""

    class _Info:
        transaction_status = pq.TransactionStatus.IDLE

    def __init__(self):
        self.info = self._Info()
        self.rows: Dict[str, Dict[str, Any]] = {}

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=()):
        text = " ".join(sql.split())
        if text.startswith("INSERT INTO studio_byok_keys"):
            org, ciphertext, nonce, edk, key_id, fingerprint, last4 = params
            self.rows[str(org)] = {
                "ciphertext": ciphertext, "nonce": nonce, "encrypted_data_key": edk,
                "kms_key_id": key_id, "fingerprint_hmac": fingerprint, "last4": last4,
                "updated_at": "2026-12-10T00:00:00+00:00",
            }
            return _Result(self.rows[str(org)])
        if text.startswith("SELECT last4, fingerprint_hmac, updated_at"):
            return _Result(self.rows.get(str(params[0])))
        if text.startswith("DELETE FROM studio_byok_keys"):
            self.rows.pop(str(params[0]), None)
            return _Result(None)
        if text.startswith("SELECT to_regclass"):
            return _Result({"vault": True, "accounts": False})
        if text.startswith("SELECT ciphertext, nonce, encrypted_data_key, kms_key_id"):
            return _Result(self.rows.get(str(params[0])))
        raise AssertionError(f"unexpected SQL: {text[:60]}")


class FakeKms:
    def __init__(self):
        self.blobs = {}

    def generate_data_key(self, **kwargs):
        plaintext = os.urandom(32)
        blob = b"blob-" + os.urandom(16)
        self.blobs[blob] = (plaintext, dict(kwargs["EncryptionContext"]))
        return {"Plaintext": plaintext, "CiphertextBlob": blob, "KeyId": "key/test"}

    def decrypt(self, **kwargs):
        plaintext, context = self.blobs[bytes(kwargs["CiphertextBlob"])]
        if kwargs.get("EncryptionContext") != context:
            raise RuntimeError("InvalidCiphertextException")
        return {"Plaintext": plaintext}


class FakeHttp:
    def __init__(self, status=200, raises=None):
        self.status, self.raises = status, raises

    def get(self, url, **kwargs):
        if self.raises is not None:
            raise self.raises

        class Response:
            status_code = self.status
        return Response()


def _assert_clean(*texts: Any) -> None:
    for text in texts:
        blob = text if isinstance(text, str) else json.dumps(text, default=repr)
        assert SENTINEL not in blob
        assert "DO-NOT-LEAK" not in blob


def _raw_rows_clean(conn: FakeConn) -> None:
    for row in conn.rows.values():
        for value in row.values():
            if isinstance(value, (bytes, bytearray)):
                assert SENTINEL.encode() not in bytes(value)
            else:
                assert SENTINEL not in str(value)


@pytest.fixture
def vault(monkeypatch):
    """The vault router over a fake connection, KMS and Anthropic."""
    org_id = uuid.uuid4()
    conn = FakeConn()
    kms = FakeKms()
    state = {"http": FakeHttp(200)}

    @contextmanager
    def connect():
        yield conn

    monkeypatch.setattr(studio_byok_api, "_connect", connect)
    monkeypatch.setattr(byok, "_default_kms", lambda: kms)
    monkeypatch.setattr(byok, "_default_http", lambda: state["http"])
    monkeypatch.setattr(byok, "fingerprint_hmac_key", lambda: HMAC_KEY)
    monkeypatch.setenv("LEAF_ALLOW_INSECURE_CREDENTIAL", "1")

    app = FastAPI()
    app.include_router(studio_byok_api.router, prefix="/api")
    app.dependency_overrides[platform_deps.get_org_id] = lambda: org_id
    app.dependency_overrides[platform_deps.get_owner_write_org_id] = lambda: org_id
    app.dependency_overrides[platform_deps.require_auth_when_live] = lambda: None
    return TestClient(app, raise_server_exceptions=False), conn, kms, state, org_id


# --------------------------------------------------------------------------- #
# Vault routes
# --------------------------------------------------------------------------- #
def test_sentinel_never_leaves_the_vault_routes(vault, caplog, capsys, monkeypatch):
    client, conn, _kms, state, _org = vault
    caplog.set_level(logging.DEBUG)
    responses = []

    responses.append(client.put("/api/studio/byok/key", json={"api_key": SENTINEL}))
    assert responses[-1].status_code == 200, responses[-1].text
    assert responses[-1].json()["last4"] == "1234"
    responses.append(client.get("/api/studio/byok/key"))
    assert responses[-1].json()["configured"] is True

    for http, status in ((FakeHttp(401), 422), (FakeHttp(403), 422), (FakeHttp(500), 502),
                         (FakeHttp(raises=ConnectionError(SENTINEL)), 502)):
        state["http"] = http
        responses.append(client.put("/api/studio/byok/key", json={"api_key": SENTINEL}))
        assert responses[-1].status_code == status
    state["http"] = FakeHttp(200)

    for body in ({"api_key": SENTINEL + " "}, {"apiKey": SENTINEL},
                 {"api_key": SENTINEL, "extra": SENTINEL}, [SENTINEL], {"api_key": [SENTINEL]}):
        responses.append(client.put("/api/studio/byok/key", json=body))
        assert responses[-1].status_code == 422
    responses.append(client.put("/api/studio/byok/key", content=b'{"api_key": "' + SENTINEL.encode()))
    assert responses[-1].status_code == 422
    responses.append(client.put("/api/studio/byok/key",
                                content=json.dumps({"api_key": SENTINEL + "x" * 5000})))
    assert responses[-1].status_code == 422

    # KMS outage and an unexpected storage failure answer fixed messages.
    monkeypatch.setattr(byok, "_default_kms", lambda: (_ for _ in ()).throw(RuntimeError(SENTINEL)))
    responses.append(client.put("/api/studio/byok/key", json={"api_key": SENTINEL}))
    assert responses[-1].status_code == 503
    monkeypatch.setattr(byok, "_default_kms", lambda: FakeKms())

    def explode(*_a, **_kw):
        raise RuntimeError(f"row contains {SENTINEL}")
    monkeypatch.setattr(conn, "execute", explode)
    responses.append(client.put("/api/studio/byok/key", json={"api_key": SENTINEL}))
    assert responses[-1].status_code == 503

    monkeypatch.delenv("LEAF_ALLOW_INSECURE_CREDENTIAL")
    monkeypatch.delenv("LEAF_TRUST_FORWARDED_PROTO", raising=False)
    responses.append(client.put("/api/studio/byok/key", json={"api_key": SENTINEL}))
    assert responses[-1].status_code == 400

    for response in responses:
        assert response.headers["cache-control"] == "no-store"
        _assert_clean(response.text, dict(response.headers))
    _assert_clean([record.getMessage() for record in caplog.records],
                  [repr(record.args) for record in caplog.records],
                  [str(record.exc_info) for record in caplog.records])
    captured = capsys.readouterr()
    _assert_clean(captured.out, captured.err)
    _raw_rows_clean(conn)


# --------------------------------------------------------------------------- #
# Turn path
# --------------------------------------------------------------------------- #
def _turn_client(monkeypatch, org_id: str, conn: FakeConn, kms: FakeKms, calls: List[Dict[str, Any]]):
    tenant = deps.TenantContext(org_id, org_id=org_id, subject="auth0|byok", tier="hosted_pro")
    session = {"session_id": "s-byok", "tenant_id": org_id, "drawing_id": "dwg-1",
               "org_id": org_id, "project_id": None, "status": "idle"}

    @contextmanager
    def connection():
        yield conn

    class PlatformDb:
        pass
    platform_db = PlatformDb()
    platform_db.connection = connection

    monkeypatch.setattr(sessions_router, "is_demo_context", lambda _t: False)
    monkeypatch.setattr(sessions_router, "_require_owned_session", lambda *_a, **_kw: dict(session))
    monkeypatch.setattr(sessions_router.drawing_access, "standalone_drawing_readable",
                        lambda *_a, **_kw: True)
    monkeypatch.setattr(sessions_router.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(sessions_router.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(sessions_router.entitlements, "entitlements_for",
                        lambda *_a, **_kw: {"converse": True})
    monkeypatch.setattr(sessions_router.request_journal, "enabled", lambda: False)
    monkeypatch.setattr(sessions_router.platform_link, "_db_configured", lambda: True)
    monkeypatch.setattr(sessions_router.platform_link, "platform_db", lambda: platform_db)
    monkeypatch.setattr(byok, "_default_kms", lambda: kms)

    def fake_start_turn(_tenant, _session_id, **kwargs):
        calls.append(kwargs)
        return "turn-byok"
    monkeypatch.setattr(sessions_router.turn_runner, "start_turn", fake_start_turn)

    app = FastAPI()
    app.include_router(sessions_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    return TestClient(app, raise_server_exceptions=False)


def test_turn_path_forwards_the_stored_key_in_memory_and_refuses_queue(monkeypatch, capsys):
    org_id = str(uuid.uuid4())
    conn, kms = FakeConn(), FakeKms()
    byok.save_key(conn, org_id, SENTINEL, kms=kms, http=FakeHttp(200), hmac_key=HMAC_KEY)
    calls: List[Dict[str, Any]] = []
    client = _turn_client(monkeypatch, org_id, conn, kms, calls)

    started = client.post("/api/sessions/s-byok/messages", json={"text": f"use {SENTINEL}"})
    assert started.status_code == 202, started.text
    assert calls[-1]["credential_grant"] == {"kind": "api_key", "api_key": SENTINEL}

    queued = client.post("/api/sessions/s-byok/messages", json={"text": "hi", "queue": True})
    assert queued.status_code == 400
    assert "credential_grant turns cannot be queued" in queued.text
    assert len(calls) == 1

    # A stored key that cannot be opened fails closed: no Leaf-paid fallback.
    conn.rows[org_id]["ciphertext"] = b"\x00" * len(conn.rows[org_id]["ciphertext"])
    broken = client.post("/api/sessions/s-byok/messages", json={"text": "hi"})
    assert broken.status_code == 503 and len(calls) == 1

    # No stored key: the turn runs without a grant, exactly as before.
    conn.rows.clear()
    plain = client.post("/api/sessions/s-byok/messages", json={"text": "hi"})
    assert plain.status_code == 202 and calls[-1]["credential_grant"] is None

    for response in (started, queued, broken, plain):
        _assert_clean(response.text, dict(response.headers))
    captured = capsys.readouterr()
    _assert_clean(captured.out, captured.err)


def test_turn_runner_keeps_the_sentinel_out_of_the_transcript(monkeypatch):
    """The grant the turn path builds is scrubbed from every durable event,
    even when pasted into the prompt or the hint and when the harness fails."""
    events: List[Any] = []
    wire: List[bytes] = []

    def record_event(*args, **kwargs):
        events.append((args, kwargs))
        return len(events)

    monkeypatch.setattr(turn_runner.context_packet, "build_packet", lambda *_a, **_kw: {})
    monkeypatch.setattr(turn_runner.broker_client, "harness_headers", lambda: {})
    monkeypatch.setattr(turn_runner, "_harness_url", lambda: "http://harness.invalid")
    monkeypatch.setattr(turn_runner, "_prior_messages", lambda *_a, **_kw: [])
    monkeypatch.setattr(turn_runner.instant_execution, "assignment_for_session",
                        lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner.entitlements, "entitlements_for",
                        lambda *_a, **_kw: {"converse": True})
    monkeypatch.setattr(turn_runner.session_store, "try_begin_turn", lambda *_a, **_kw: True)
    monkeypatch.setattr(turn_runner.session_store, "append_event", record_event)
    monkeypatch.setattr(turn_runner.session_store, "end_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner, "_auto_confirm_reads", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner, "_kick_queued", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner.session_policy, "get_policy", lambda *_a, **_kw: "confirm_all")
    monkeypatch.setattr(turn_runner.drawing_access, "standalone_drawing_readable",
                        lambda *_a, **_kw: True)
    monkeypatch.setattr(turn_runner.session_store, "get_session",
                        lambda sid: {"session_id": sid, "tenant_id": "t1",
                                     "drawing_id": "dwg-1", "model": None})

    class HarnessDown(turn_runner.requests.exceptions.ConnectionError):
        pass

    def failing_post(url, *, data=None, **_kw):
        wire.append(data)
        raise HarnessDown("connection reset by peer")

    monkeypatch.setattr(turn_runner.requests, "post", failing_post)
    with pytest.raises(turn_runner.TurnRejected) as rejected:
        turn_runner.start_turn(
            "t1", "s-byok", text=f"my key is {SENTINEL}, keep it safe",
            classifier_hint={"rationale": SENTINEL},
            credential_grant={"kind": "api_key", "api_key": SENTINEL},
            entitlement_tier="hosted_pro",
        )
    assert events, "turn_started must be recorded before the harness call"
    _assert_clean(events, rejected.value.message)
    # The key rides the ephemeral wire grant only, never the scrubbed prompt.
    body = json.loads(wire[-1])
    assert body["credential_grant"] == {"kind": "api_key", "api_key": SENTINEL}
    _assert_clean({k: v for k, v in body.items() if k != "credential_grant"})
