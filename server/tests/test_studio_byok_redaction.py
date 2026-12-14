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
        self.settings: Dict[str, Dict[str, Any]] = {}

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
            self.settings.pop(str(params[0]), None)  # ON DELETE CASCADE
            return _Result(None)
        if text.startswith("SELECT to_regclass('studio_byok_settings')"):
            return _Result({"ok": True})
        if text.startswith("SELECT to_regclass('studio_byok_keys') IS NOT NULL AS ok"):
            return _Result({"ok": True})
        if text.startswith("SELECT 1 AS one FROM studio_byok_keys"):
            return _Result({"one": 1} if str(params[0]) in self.rows else None)
        if text.startswith("SELECT model, effort FROM studio_byok_settings"):
            return _Result(self.settings.get(str(params[0])))
        if text.startswith("INSERT INTO studio_byok_settings"):
            org, model, effort = params
            self.settings[str(org)] = {"model": model, "effort": effort}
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
@pytest.mark.parametrize("flag,runtime", [("0", "staging"), (None, None), (None, "production")])
def test_disabled_openrouter_skips_connection(monkeypatch, flag, runtime):
    import broker_client

    for name, value in (("LEAF_STUDIO_OPENROUTER_BYOK", flag), ("LEAF_RUNTIME_ENV", runtime)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(platform_link, "_db_configured", lambda: True)
    monkeypatch.setattr(platform_link, "platform_db", lambda: pytest.fail("unexpected DB access"))
    assert broker_client.openrouter_gateway_headers(str(uuid.uuid4())) == {}


@pytest.mark.parametrize("key", [None, SENTINEL, RuntimeError(SENTINEL)])
def test_openrouter_gateway_key_lookup(monkeypatch, caplog, capsys, key):
    import broker_client
    from leaf_platform import studio_openrouter_byok

    org_id = uuid.uuid4()
    conn = FakeConn()

    class PlatformDb:
        @contextmanager
        def connection(self):
            yield conn

    def decrypt(connection, org):
        assert connection is conn and org == org_id
        if isinstance(key, Exception):
            raise key
        return key

    monkeypatch.setenv("LEAF_STUDIO_OPENROUTER_BYOK", "1")
    monkeypatch.setattr(platform_link, "_db_configured", lambda: True)
    monkeypatch.setattr(platform_link, "platform_db", PlatformDb)
    monkeypatch.setattr(studio_openrouter_byok, "decrypt_for_turn", decrypt)
    monkeypatch.setattr(broker_client, "_gateway_errors_seen", set())
    headers = broker_client.openrouter_gateway_headers(str(org_id))
    if isinstance(key, Exception):
        assert headers == {"X-Leaf-Gateway-Key": broker_client.UNAVAILABLE_GATEWAY_KEY}
        assert broker_client.openrouter_gateway_headers(str(org_id)) == headers
        assert [r.getMessage() for r in caplog.records if r.name == broker_client.__name__] == ["RuntimeError"]
    else:
        assert headers == ({"X-Leaf-Gateway-Key": key} if key else {})
    captured = capsys.readouterr()
    for secret in (SENTINEL, broker_client.UNAVAILABLE_GATEWAY_KEY):
        assert secret not in caplog.text + captured.err + captured.out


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


# --------------------------------------------------------------------------- #
# Model and effort settings (BYOK-only, allowlisted, never spend on Leaf credit)
# --------------------------------------------------------------------------- #
def test_settings_routes_allowlist_and_need_a_linked_key(vault):
    client, conn, _kms, _state, org_id = vault
    url = "/api/studio/byok/settings"

    refused = client.put(url, json={"model": "claude-opus-5-5"})
    assert refused.status_code == 409 and conn.settings == {}

    assert client.put("/api/studio/byok/key", json={"api_key": SENTINEL}).status_code == 200
    for bad in ({}, {"model": "claude-fable-5"}, {"model": "claude-opus-4-8"},
                {"effort": "ultra"}, {"effort": "HIGH"}, {"effort": 5},
                {"model": "claude-opus-5-5", "thinking_budget": 9999}, [1]):
        response = client.put(url, json=bad)
        assert response.status_code == 422, bad
        assert conn.settings == {}

    ok = client.put(url, json={"model": "claude-opus-5-5", "effort": "xhigh"})
    assert ok.status_code == 200, ok.text
    assert ok.headers["cache-control"] == "no-store"
    assert ok.json()["model"] == "claude-opus-5-5" and ok.json()["effort"] == "xhigh"
    assert set(ok.json()["efforts"]) == {"low", "medium", "high", "xhigh", "max"}
    # A partial change keeps the other field; null clears.
    assert client.put(url, json={"effort": "low"}).json()["model"] == "claude-opus-5-5"
    cleared = client.put(url, json={"model": None}).json()
    assert cleared["model"] is None and cleared["effort"] == "low"
    assert client.get(url).json()["effort"] == "low"

    # Deleting the key deletes the settings with it.
    client.delete("/api/studio/byok/key")
    assert conn.settings == {}
    assert client.get(url).json()["configured"] is False


def test_turn_path_applies_stored_model_and_effort_only_to_the_stored_key(monkeypatch):
    org_id = str(uuid.uuid4())
    conn, kms = FakeConn(), FakeKms()
    byok.save_key(conn, org_id, SENTINEL, kms=kms, http=FakeHttp(200), hmac_key=HMAC_KEY)
    calls: List[Dict[str, Any]] = []
    client = _turn_client(monkeypatch, org_id, conn, kms, calls)

    # No settings stored: chat defaults to medium, a plan-mode turn to high, model untouched.
    client.post("/api/sessions/s-byok/messages", json={"text": "hi"})
    assert calls[-1]["effort"] == "medium" and calls[-1]["model"] is None
    client.post("/api/sessions/s-byok/messages", json={"text": "build it", "plan_mode": True})
    assert calls[-1]["effort"] == "high"

    byok.save_settings(conn, org_id, {"model": "claude-opus-5-5", "effort": "max"})
    client.post("/api/sessions/s-byok/messages", json={"text": "hi"})
    assert calls[-1]["model"] == "claude-opus-5-5" and calls[-1]["effort"] == "max"

    # A client cannot name the BYOK-only model, on a message or when creating a session.
    refused = client.post("/api/sessions/s-byok/messages",
                          json={"text": "hi", "model": "claude-opus-5-5"})
    assert refused.status_code == 400 and "claude-opus-5-5" in refused.text
    assert "claude-opus-5-5" not in refused.text.split("choose one of:")[1]

    # No stored key: no effort, no stored model; Leaf-paid turns are unchanged.
    conn.rows.clear()
    plain = client.post("/api/sessions/s-byok/messages", json={"text": "hi"})
    assert plain.status_code == 202
    assert calls[-1]["effort"] is None and calls[-1]["model"] is None


def test_byok_model_and_effort_allowlists_stay_in_lockstep():
    assert turn_runner.is_client_selectable_model("claude-sonnet-5-5")
    assert turn_runner.is_allowed_model("claude-opus-5-5")
    assert not turn_runner.is_client_selectable_model("claude-opus-5-5")
    assert set(byok.BYOK_EFFORTS) == set(turn_runner.BYOK_EFFORTS)
    assert set(byok.BYOK_MODELS) - set(turn_runner.ALLOWED_MODELS) == set()


def test_grant_rejection_is_not_a_previous_instruction(monkeypatch):
    import copy

    events = []

    def event(turn, kind, **data):
        events.append({"turn_id": turn, "type": kind, "data": data})

    event("first", "turn_started", text="Keep this")
    event("first", "turn_complete")
    event("failed", "turn_started", text="Never submitted to the provider")
    event("failed", "error", error={"error_code": "GRANT_REQUIRED"}, stop_reason="error")
    event("retry", "turn_started", text="Keep this")
    event("retry", "text_delta", text="OK")
    event("retry", "turn_complete")
    event("partial", "turn_started", text="Partial response")
    event("partial", "text_delta", text="Started")
    event("partial", "error", error={"error_code": "GRANT_REQUIRED"})
    event("other", "turn_started", text="Other error")
    event("other", "error", error={"error_code": "OTHER"})
    event("current", "turn_started", text="Current")
    original = copy.deepcopy(events)
    monkeypatch.setattr(turn_runner.session_store, "recent_events", lambda *_: events)
    assert turn_runner._prior_messages("session", "current") == [
        {"role": "user", "text": "Keep this"},
        {"role": "user", "text": "Keep this"},
        {"role": "assistant", "text": "OK"},
        {"role": "user", "text": "Partial response"},
        {"role": "assistant", "text": "Started"},
        {"role": "user", "text": "Other error"},
    ]
    assert events == original


# --------------------------------------------------------------------------- #
# Studio Lite free AI grant: Leaf's platform OpenRouter key rides ONLY the
# harness calls of a turn holding an open grant hold (SECRET + money path)
# --------------------------------------------------------------------------- #
GRANT_KEY = "sk-or-v1-PLATFORM-SENTINEL-" + "g" * 32
OWN_KEY = "sk-or-v1-OWN-" + "o" * 32


class _HarnessResp:
    def __init__(self, status: int, body: Dict[str, Any]):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body

    def close(self):
        pass


def _grant_turn_env(monkeypatch, *, reserved, status=200, body=None):
    """start_turn with every collaborator faked; returns the wire record."""
    from contextlib import nullcontext
    from decimal import Decimal
    from types import SimpleNamespace

    import studio_paid_turns
    from leaf_platform import studio_free_grants

    record: Dict[str, Any] = {"events": [], "put": [], "post": [], "settles": [], "relay": {}}

    def record_event(*args, **kwargs):
        record["events"].append((args, kwargs))
        return len(record["events"])

    monkeypatch.setattr(turn_runner.context_packet, "build_packet", lambda *_a, **_kw: {})
    monkeypatch.setattr(turn_runner.broker_client, "harness_headers", lambda: {})
    monkeypatch.setattr(turn_runner.broker_client, "openrouter_gateway_headers",
                        lambda _org: {"X-Leaf-Gateway-Key": OWN_KEY})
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
    monkeypatch.setattr(turn_runner.studio_paid_turns, "reserve_turn",
                        lambda *_a, **_kw: reserved)
    monkeypatch.setattr(platform_link, "platform_db",
                        lambda: SimpleNamespace(connection=lambda: nullcontext(object())))

    def settle(_conn, hold_id, **kwargs):
        record["settles"].append(kwargs)
        return SimpleNamespace(replayed=False, charged_usd=Decimal("0"))

    monkeypatch.setattr(studio_free_grants, "settle_grant_turn", settle)
    studio_paid_turns._route_ok_until.clear()

    def fake_put(url, *, json=None, headers=None, **_kw):  # noqa: A002 - requests' name
        record["put"].append((url, json, dict(headers or {})))
        return _HarnessResp(200, {"choice": "gateway"})

    def fake_post(url, *, data=None, headers=None, **_kw):
        record["post"].append((url, data, dict(headers or {})))
        return _HarnessResp(status, body or {})

    monkeypatch.setattr(turn_runner.requests, "put", fake_put)
    monkeypatch.setattr(turn_runner.requests, "post", fake_post)
    monkeypatch.setattr(turn_runner, "_spawn_relay",
                        lambda *_a, **kwargs: record["relay"].update(kwargs))
    return record


def _grant(budget="0.4"):
    from decimal import Decimal

    import studio_paid_turns

    return studio_paid_turns.GrantTurn(uuid.uuid4(), uuid.uuid4(), Decimal(budget), GRANT_KEY,
                                       "deepseek/deepseek-v4.1-flash")


def test_free_grant_key_rides_only_the_held_turn_and_is_gone_after_settle(monkeypatch, caplog):
    grant = _grant()
    record = _grant_turn_env(monkeypatch, reserved=grant)
    with caplog.at_level(logging.DEBUG):
        turn_runner.start_turn("t1", "s-grant", text="draw a fence", entitlement_tier="hosted_pro")
    # The model route pins the server-owned model with the key, then the turn.
    url, route, put_headers = record["put"][-1]
    assert url == "http://harness.invalid/model-route/t1"
    assert route == {"choice": "gateway", "preset": "openrouter",
                     "model": "deepseek/deepseek-v4.1-flash"}
    assert put_headers["X-Leaf-Gateway-Key"] == GRANT_KEY
    post_url, data, post_headers = record["post"][-1]
    assert post_url.endswith("/turn")
    assert post_headers["X-Leaf-Gateway-Key"] == GRANT_KEY  # never the BYOK lookup
    raw = data.decode("utf-8") if isinstance(data, bytes) else data
    assert json.loads(raw)["budget_usd"] == 0.4  # R1: the hold is the harness ceiling
    assert "PLATFORM-SENTINEL" not in raw  # header only, never the body
    on_terminal = record["relay"]["on_terminal"]
    on_terminal("turn", {"total_cost_usd": 0.05, "cost_source": "provider"}, "end_turn", None)
    assert record["settles"] == [{"outcome": "metered", "cost_usd": 0.05}]
    assert grant.gateway_headers() == {}
    assert "PLATFORM-SENTINEL" not in json.dumps(record["events"], default=repr)
    assert "PLATFORM-SENTINEL" not in caplog.text
    assert "PLATFORM-SENTINEL" not in repr(grant)


def test_byok_turn_keeps_its_own_key_and_never_pins_the_grant_route(monkeypatch):
    record = _grant_turn_env(monkeypatch, reserved=None)
    turn_runner.start_turn("t1", "s-own", text="hi", entitlement_tier="hosted_pro")
    assert record["put"] == []
    assert record["post"][-1][2]["X-Leaf-Gateway-Key"] == OWN_KEY
    assert record["settles"] == []


@pytest.mark.parametrize("held,status,body,expect_status,outcome", [
    # The 503 fold: a pre-model provider refusal on a grant turn settles 0.
    (True, 503, {"errorCode": "provider_temporarily_unavailable"}, 503, "no_model"),
    # Spend reported, or any other 5xx: the generic 502 and the full hold.
    (True, 503, {"errorCode": "provider_temporarily_unavailable", "author_cost_usd": 0.3},
     502, "unknown"),
    (True, 500, {"message": "boom"}, 502, "unknown"),
    # A pre-model harness refusal settles 0.
    (True, 400, {"message": "bad body"}, 400, "no_model"),
    # Other callers keep the 502.
    (False, 503, {"errorCode": "provider_temporarily_unavailable"}, 502, None),
])
def test_harness_503_fold_settles_zero_only_for_grant_turns(monkeypatch, held, status, body,
                                                             expect_status, outcome):
    grant = _grant() if held else None
    record = _grant_turn_env(monkeypatch, reserved=grant, status=status, body=body)
    with pytest.raises(turn_runner.TurnRejected) as rejected:
        turn_runner.start_turn("t1", "s-fold", text="hi", entitlement_tier="hosted_pro")
    assert rejected.value.status_code == expect_status
    if expect_status == 503:
        assert rejected.value.retryable is True
    if outcome is None:
        assert record["settles"] == []
    else:
        assert [s["outcome"] for s in record["settles"]] == [outcome]
        assert record["settles"][0]["cost_usd"] == (None if outcome == "unknown" else 0)
        assert grant.gateway_headers() == {}


def test_terminal_provider_outage_with_zero_cost_settles_zero(monkeypatch):
    grant = _grant()
    record = _grant_turn_env(monkeypatch, reserved=grant)
    turn_runner.start_turn("t1", "s-term", text="hi", entitlement_tier="hosted_pro")
    on_terminal = record["relay"]["on_terminal"]
    assert getattr(on_terminal, "accepts_error_code", False) is True
    code = turn_runner._terminal_error_code(
        {"error": {"error_code": "provider_temporarily_unavailable"}, "stop_reason": "error"})
    on_terminal("turn", {"total_cost_usd": 0}, "error", code)
    assert record["settles"] == [{"outcome": "no_model", "cost_usd": 0}]
