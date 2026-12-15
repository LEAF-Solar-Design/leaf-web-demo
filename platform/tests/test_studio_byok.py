"""New Studio BYO Anthropic key vault (P4-S6b). SECRET PATH.

Invariants proved here: zero-spend validation (one GET /v1/models, no
/v1/messages), refusal before KMS or storage, KMS context and GCM AAD binding
to the org, metadata-only reads, rotation, physical delete, and that the
plaintext key never reaches a raw column. KMS and Anthropic are in-process
fakes; the PostgreSQL tests use the session database the conftest migrates and
skip without DATABASE_URL (through ``make_org``) like their neighbours.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import uuid

import pytest

from leaf_platform import db, studio_byok as byok

KEY_A = "sk-ant-api03-" + "A" * 40 + "wxyz"
KEY_B = "sk-ant-api03-" + "B" * 40 + "5678"
SENTINEL = "sk-ant-api03-SENTINEL-DO-NOT-LEAK-9f8e7d6c5b4a1234"
HMAC_KEY = b"h" * 32


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class FakeHttp:
    """Records every GET; answers a fixed status or raises."""

    def __init__(self, status=200, raises=None):
        self.status = status
        self.raises = raises
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.raises is not None:
            raise self.raises
        return FakeResponse(self.status)

    def post(self, *_a, **_kw):  # pragma: no cover - must never be called
        raise AssertionError("validation must never POST (token spend)")


class FakeKms:
    """Envelope KMS double. ``strict`` enforces the encryption context."""

    def __init__(self, strict=True):
        self.strict = strict
        self.blobs = {}
        self.calls = []

    def generate_data_key(self, **kwargs):
        self.calls.append(("generate_data_key", kwargs))
        plaintext = os.urandom(32)
        blob = b"kms-blob-" + os.urandom(16)
        self.blobs[blob] = (plaintext, dict(kwargs["EncryptionContext"]))
        return {"Plaintext": plaintext, "CiphertextBlob": blob,
                "KeyId": "arn:aws:kms:us-east-1:000000000000:key/test"}

    def decrypt(self, **kwargs):
        self.calls.append(("decrypt", kwargs))
        plaintext, context = self.blobs[bytes(kwargs["CiphertextBlob"])]
        if self.strict and kwargs.get("EncryptionContext") != context:
            raise RuntimeError("InvalidCiphertextException")
        return {"Plaintext": plaintext}


def _raw(org_id):
    with db.connection() as conn:
        return conn.execute(
            "SELECT ciphertext, nonce, encrypted_data_key, kms_key_id, fingerprint_hmac, "
            "last4, created_at, updated_at FROM studio_byok_keys WHERE org_id = %s",
            (org_id,),
        ).fetchone()


def _count(org_id):
    with db.connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM studio_byok_keys WHERE org_id = %s", (org_id,),
        ).fetchone()["n"]


def _save(org_id, key, kms, http=None):
    with db.connection() as conn:
        return byok.save_key(conn, org_id, key, kms=kms, http=http or FakeHttp(200),
                             hmac_key=HMAC_KEY)


def _decrypt(org_id, kms):
    with db.connection() as conn:
        # The plan gate belongs to P4-S5's studio_accounts; these prove the envelope.
        return byok.decrypt_for_turn(conn, org_id, kms=kms, require_active_plan=False)


@pytest.mark.parametrize("bad", [
    None, 12345, "sk-ant-short", "sk-ant-" + "x" * 600, "sk-ant-api03 with space xxxxxx",
    "sk-ant-api03-é" + "x" * 20, "sk-ant-api03-tab\t" + "x" * 20, "pk-live-" + "x" * 30,
])
def test_format_refusals_never_reach_anthropic(bad):
    http = FakeHttp(200)
    with pytest.raises(byok.ByokFormatError) as raised:
        byok.validate_anthropic_key(bad, http=http)
    assert http.calls == []
    assert str(raised.value) == "API key format is invalid"


def test_validation_is_one_zero_spend_models_call_and_fails_closed():
    http = FakeHttp(200)
    byok.validate_anthropic_key(KEY_A, http=http)
    assert http.calls == [(
        "https://api.anthropic.com/v1/models?limit=1",
        {"headers": {"x-api-key": KEY_A, "anthropic-version": "2023-06-01"},
         "timeout": (2, 5), "allow_redirects": False},
    )]
    for status in (401, 403):
        with pytest.raises(byok.ByokInvalidKeyError):
            byok.validate_anthropic_key(KEY_A, http=FakeHttp(status))
    for status in (301, 404, 429, 500, 529):
        with pytest.raises(byok.ByokValidationUnavailableError):
            byok.validate_anthropic_key(KEY_A, http=FakeHttp(status))
    with pytest.raises(byok.ByokValidationUnavailableError) as raised:
        byok.validate_anthropic_key(KEY_A, http=FakeHttp(raises=OSError("network down")))
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_save_get_rotate_delete_round_trip(make_org):
    org = make_org().org_id
    kms = FakeKms()
    http = FakeHttp(200)
    saved = _save(org, KEY_A, kms, http)

    assert len(http.calls) == 1 and "/v1/models" in http.calls[0][0]
    assert [name for name, _ in kms.calls] == ["generate_data_key"]
    generate = kms.calls[0][1]
    assert generate["KeySpec"] == "AES_256"
    assert generate["EncryptionContext"] == {"purpose": "leaf-studio-byok", "org_id": str(org)}
    expected_fp = hmac.new(HMAC_KEY, KEY_A.encode(), hashlib.sha256).hexdigest()
    assert saved["configured"] is True and saved["last4"] == "wxyz"
    assert saved["fingerprint_hmac"] == expected_fp and saved["updated_at"]

    first = _raw(org)
    assert len(bytes(first["nonce"])) == 12
    assert re.fullmatch(r"[0-9a-f]{64}", first["fingerprint_hmac"])
    assert first["last4"] == "wxyz" and bytes(first["encrypted_data_key"]).startswith(b"kms-blob-")
    assert KEY_A.encode() not in bytes(first["ciphertext"])

    kms.calls.clear()
    with db.connection() as conn:
        status = byok.get_key_status(conn, org)
    assert status == {"configured": True, "last4": "wxyz", "fingerprint_hmac": expected_fp,
                      "updated_at": status["updated_at"]}
    assert kms.calls == []

    _save(org, KEY_B, kms)
    second = _raw(org)
    assert bytes(second["nonce"]) != bytes(first["nonce"])
    assert bytes(second["ciphertext"]) != bytes(first["ciphertext"])
    assert second["last4"] == "5678" and second["updated_at"] >= first["updated_at"]
    assert _decrypt(org, kms) == KEY_B

    with db.connection() as conn:
        assert byok.delete_key(conn, org) == byok.EMPTY_STATUS
    assert _count(org) == 0
    with db.connection() as conn:
        assert byok.get_key_status(conn, org)["configured"] is False
    assert _decrypt(org, kms) is None


@pytest.mark.parametrize(("http", "error"), [
    (FakeHttp(401), byok.ByokInvalidKeyError),
    (FakeHttp(403), byok.ByokInvalidKeyError),
    (FakeHttp(500), byok.ByokValidationUnavailableError),
    (FakeHttp(raises=TimeoutError()), byok.ByokValidationUnavailableError),
])
def test_unvalidated_key_never_reaches_kms_or_storage(make_org, http, error):
    org = make_org().org_id
    kms = FakeKms()
    with pytest.raises(error):
        _save(org, KEY_A, kms, http)
    assert kms.calls == []
    assert _count(org) == 0


def test_decrypt_refuses_tamper_cross_org_aad_and_wrong_context(make_org):
    org_a, org_b = make_org().org_id, make_org().org_id
    strict, lenient = FakeKms(strict=True), FakeKms(strict=False)
    _save(org_a, KEY_A, strict)
    assert _decrypt(org_a, strict) == KEY_A
    decrypt_call = strict.calls[-1][1]
    assert decrypt_call["EncryptionContext"] == {"purpose": "leaf-studio-byok", "org_id": str(org_a)}

    # Tampered ciphertext: GCM authentication fails.
    with db.connection() as conn:
        conn.execute(
            "UPDATE studio_byok_keys SET ciphertext = "
            "set_byte(ciphertext, 0, get_byte(ciphertext, 0) # 1) WHERE org_id = %s", (org_a,))
    with pytest.raises(byok.ByokDecryptError):
        _decrypt(org_a, strict)

    # A row copied to another org: KMS refuses the context; with a KMS that
    # ignored context, the org-bound AAD still refuses it.
    _save(org_a, KEY_A, lenient)
    lenient.blobs.update(strict.blobs)
    strict.blobs.update(lenient.blobs)
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO studio_byok_keys (org_id, ciphertext, nonce, encrypted_data_key, "
            "kms_key_id, fingerprint_hmac, last4) SELECT %s, ciphertext, nonce, "
            "encrypted_data_key, kms_key_id, fingerprint_hmac, last4 FROM studio_byok_keys "
            "WHERE org_id = %s", (org_b, org_a))
    assert _decrypt(org_a, lenient) == KEY_A
    with pytest.raises(byok.ByokDecryptError):
        _decrypt(org_b, strict)
    with pytest.raises(byok.ByokDecryptError):
        _decrypt(org_b, lenient)


def test_sentinel_never_stored_in_raw_columns(make_org):
    org = make_org().org_id
    _save(org, SENTINEL, FakeKms())
    with db.connection() as conn:
        row = conn.execute(
            "SELECT ciphertext, nonce, encrypted_data_key, kms_key_id, fingerprint_hmac, last4, "
            "row_to_json(k)::text AS whole FROM studio_byok_keys k WHERE org_id = %s",
            (org,),
        ).fetchone()
    needle = SENTINEL.encode()
    for column in ("ciphertext", "nonce", "encrypted_data_key"):
        assert needle not in bytes(row[column])
    for column in ("kms_key_id", "fingerprint_hmac", "last4", "whole"):
        assert SENTINEL not in row[column]
        assert needle.hex() not in row[column]


def test_vault_routes_return_metadata_only_and_never_decrypt(make_org, client, monkeypatch):
    org = make_org().org_id
    kms, http = FakeKms(), FakeHttp(200)
    monkeypatch.setattr(byok, "_default_kms", lambda: kms)
    monkeypatch.setattr(byok, "_default_http", lambda: http)
    monkeypatch.setattr(byok, "fingerprint_hmac_key", lambda: HMAC_KEY)
    monkeypatch.setattr(byok, "decrypt_for_turn", lambda *_a, **_kw: pytest.fail("route decrypted"))
    headers = {"X-Org-Id": str(org)}

    monkeypatch.delenv("LEAF_ALLOW_INSECURE_CREDENTIAL", raising=False)
    monkeypatch.delenv("LEAF_TRUST_FORWARDED_PROTO", raising=False)
    plain = client.put("/api/studio/byok/key", json={"api_key": KEY_A}, headers=headers)
    assert plain.status_code == 400 and http.calls == []
    spoofed = client.put("/api/studio/byok/key", json={"api_key": KEY_A},
                         headers={**headers, "X-Forwarded-Proto": "https"})
    assert spoofed.status_code == 400

    monkeypatch.setenv("LEAF_ALLOW_INSECURE_CREDENTIAL", "1")
    put = client.put("/api/studio/byok/key", json={"api_key": KEY_A}, headers=headers)
    assert put.status_code == 200, put.text
    assert put.headers["cache-control"] == "no-store"
    assert set(put.json()) == {"configured", "last4", "fingerprint_hmac", "updated_at"}
    assert put.json()["last4"] == "wxyz"

    kms.calls.clear()
    got = client.get("/api/studio/byok/key", headers=headers)
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    assert got.json()["configured"] is True and kms.calls == []

    bad_shape = client.put("/api/studio/byok/key", json={"apiKey": KEY_A}, headers=headers)
    assert bad_shape.status_code == 422 and KEY_A not in bad_shape.text

    gone = client.delete("/api/studio/byok/key", headers=headers)
    assert gone.status_code == 200 and gone.headers["cache-control"] == "no-store"
    assert gone.json() == {"configured": False, "last4": None, "fingerprint_hmac": None,
                           "updated_at": None}
    assert _count(org) == 0


def test_settings_store_allowlist_check_and_cascade_with_the_key(make_org):
    org = make_org().org_id
    with db.connection() as conn:
        with pytest.raises(byok.ByokNoKeyError):
            byok.save_settings(conn, org, {"model": "claude-opus-5-5"})
    _save(org, KEY_A, FakeKms())
    with db.connection() as conn:
        for bad in ({"model": "claude-fable-5"}, {"effort": "ultra"}, {"x": "high"}, {}):
            with pytest.raises(byok.ByokSettingsFormatError):
                byok.save_settings(conn, org, bad)
        saved = byok.save_settings(conn, org, {"model": "claude-haiku-5-5", "effort": "max"})
        assert (saved["model"], saved["effort"]) == ("claude-haiku-5-5", "max")
        assert byok.turn_settings(conn, org) == {"model": "claude-haiku-5-5", "effort": "max"}
        # The migration CHECKs are the backstop behind the app allowlist.
        with pytest.raises(Exception):
            with conn.transaction():
                conn.execute("UPDATE studio_byok_settings SET effort = 'ultra' WHERE org_id = %s", (org,))
        byok.delete_key(conn, org)
        assert byok.turn_settings(conn, org) == {"model": None, "effort": None}
        assert conn.execute("SELECT COUNT(*) AS n FROM studio_byok_settings WHERE org_id = %s",
                            (org,)).fetchone()["n"] == 0


def test_hmac_key_loader_fails_closed(monkeypatch):
    class Secrets:
        def __init__(self, value):
            self.value = value

        def get_secret_value(self, SecretId):
            if isinstance(self.value, Exception):
                raise self.value
            return {"SecretString": self.value}

    monkeypatch.setenv(byok.HMAC_SECRET_ID_ENV, f"test/{uuid.uuid4().hex}")
    for value in (RuntimeError("denied"), "short", None):
        monkeypatch.setattr(byok, "_hmac_cache", None)
        monkeypatch.setattr(byok, "_secrets_client_factory", lambda value=value: Secrets(value))
        with pytest.raises(byok.ByokUnavailableError):
            byok.fingerprint_hmac_key()
    monkeypatch.setattr(byok, "_hmac_cache", None)
    monkeypatch.setattr(byok, "_secrets_client_factory", lambda: Secrets("k" * 40))
    assert byok.fingerprint_hmac_key() == b"k" * 40


class _OrbFakeKms:
    def __init__(self) -> None:
        self._blobs: dict[bytes, tuple[bytes, dict[str, str]]] = {}

    def generate_data_key(self, *, KeyId: str, KeySpec: str, EncryptionContext: dict[str, str]):
        assert KeySpec == "AES_256"
        dk = os.urandom(32)
        blob = os.urandom(24)
        self._blobs[blob] = (dk, dict(EncryptionContext))
        return {"Plaintext": dk, "CiphertextBlob": blob, "KeyId": KeyId}

    def decrypt(self, *, CiphertextBlob: bytes, KeyId: str, EncryptionContext: dict[str, str]):
        if CiphertextBlob not in self._blobs:
            raise RuntimeError("unknown blob")
        dk, ctx = self._blobs[CiphertextBlob]
        if ctx != EncryptionContext:
            raise RuntimeError("context mismatch")
        return {"Plaintext": dk}


class _OrbFakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _OrbFakeConn:
    def __init__(self) -> None:
        from psycopg import pq

        class _Info:
            transaction_status = pq.TransactionStatus.IDLE

        self.info = _Info()
        self.rows: dict[uuid.UUID, dict] = {}

    def transaction(self):
        from contextlib import nullcontext

        return nullcontext()

    def execute(self, sql: str, params: tuple):
        from datetime import datetime, timezone

        text = " ".join(sql.split())
        if text.startswith("INSERT INTO studio_openrouter_keys"):
            org_id, ct, nonce, edk, kms_id, fp, last4 = params
            now = datetime(2026, 12, 13, 22, 30, tzinfo=timezone.utc)
            self.rows[org_id] = {
                "ciphertext": ct,
                "nonce": nonce,
                "encrypted_data_key": edk,
                "kms_key_id": kms_id,
                "fingerprint_hmac": fp,
                "last4": last4,
                "updated_at": now,
            }
            return _OrbFakeResult({"last4": last4, "fingerprint_hmac": fp, "updated_at": now})
        if text.startswith("SELECT last4, fingerprint_hmac, updated_at FROM studio_openrouter_keys"):
            row = self.rows.get(params[0])
            return _OrbFakeResult(None if row is None else {k: row[k] for k in ("last4", "fingerprint_hmac", "updated_at")})
        if text.startswith("SELECT ciphertext, nonce, encrypted_data_key, kms_key_id FROM studio_openrouter_keys"):
            return _OrbFakeResult(self.rows.get(params[0]))
        if text.startswith("DELETE FROM studio_openrouter_keys"):
            self.rows.pop(params[0], None)
            return _OrbFakeResult(None)
        raise AssertionError(f"unexpected SQL: {text}")


class _OrbFakeResp:
    def __init__(self, status_code: int, body) -> None:
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _OrbFakeHttp:
    def __init__(self, response) -> None:
        self._response = response
        self.calls: list[dict] = []

    def post(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def test_openrouter_pkce_exchange_seal_decrypt_and_cross_org_isolation():
    from leaf_platform import studio_byok, studio_openrouter_byok as orb

    conn = _OrbFakeConn()
    kms = _OrbFakeKms()
    valid_verifier = "a" * 64
    valid_key = "sk-or-v1-" + "9" * 40
    http = _OrbFakeHttp(_OrbFakeResp(200, {"key": valid_key}))
    org_a, org_b = uuid.uuid4(), uuid.uuid4()

    status = orb.connect_pkce(conn, org_a, "auth_code_123", valid_verifier, kms=kms, hmac_key=b"k" * 32, http=http)
    assert status["configured"] is True and status["last4"] == "9999"
    assert valid_key not in str(status)
    assert http.calls[0]["url"] == orb.OPENROUTER_EXCHANGE_URL
    assert http.calls[0]["allow_redirects"] is False
    assert orb.decrypt_for_turn(conn, org_a, kms=kms) == valid_key
    assert orb.decrypt_for_turn(conn, org_b, kms=kms) is None

    conn.rows[org_b] = dict(conn.rows[org_a])
    with pytest.raises(studio_byok.ByokDecryptError):
        orb.decrypt_for_turn(conn, org_b, kms=kms)

    assert orb.delete_key(conn, org_a) == studio_byok.EMPTY_STATUS
    assert orb.get_key_status(conn, org_a) == studio_byok.EMPTY_STATUS


def test_openrouter_pkce_rejects_bad_inputs_and_upstream_errors_without_leaking():
    from leaf_platform import studio_openrouter_byok as orb

    valid_verifier = "a" * 64
    with pytest.raises(orb.OpenRouterExchangeFormatError):
        orb.exchange_pkce_code("code", "short")
    with pytest.raises(orb.OpenRouterExchangeRejectedError) as exc_info:
        orb.exchange_pkce_code(
            "secret_code_xyz",
            valid_verifier,
            http=_OrbFakeHttp(_OrbFakeResp(401, {"error": "secret_code_xyz invalid"})),
        )
    assert "secret_code_xyz" not in str(exc_info.value)
    with pytest.raises(orb.OpenRouterExchangeUnavailableError):
        orb.exchange_pkce_code(
            "code_123",
            valid_verifier,
            http=_OrbFakeHttp(_OrbFakeResp(200, {"key": "sk-ant-wrong-prefix-1234567890"})),
        )


def test_openrouter_pkce_http_routes_enforce_tls_no_store_and_metadata_only(monkeypatch):
    from contextlib import contextmanager
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from leaf_platform import studio_byok, studio_byok_api

    monkeypatch.setenv("LEAF_STUDIO_OPENROUTER_BYOK", "1")
    conn = _OrbFakeConn()
    kms = _OrbFakeKms()
    org_id = uuid.uuid4()
    valid_verifier = "a" * 64
    valid_key = "sk-or-v1-" + "9" * 40

    @contextmanager
    def _fake_connect():
        yield conn

    monkeypatch.setattr(studio_byok_api, "_connect", _fake_connect)
    monkeypatch.setattr(studio_byok, "_default_kms", lambda: kms)
    monkeypatch.setattr(studio_byok, "fingerprint_hmac_key", lambda: b"h" * 32)
    monkeypatch.setattr(studio_byok, "_default_http", lambda: _OrbFakeHttp(_OrbFakeResp(200, {"key": valid_key})))

    app = FastAPI()
    app.include_router(studio_byok_api.router, prefix="/api")
    app.dependency_overrides[studio_byok_api.get_org_id] = lambda: org_id
    app.dependency_overrides[studio_byok_api.get_owner_write_org_id] = lambda: org_id
    app.dependency_overrides[studio_byok_api.require_auth_when_live] = lambda: None

    monkeypatch.delenv("LEAF_ALLOW_INSECURE_CREDENTIAL", raising=False)
    res_http = TestClient(app, base_url="http://testserver").post(
        "/api/studio/byok/openrouter/exchange", json={"code": "abc", "code_verifier": valid_verifier}
    )
    assert res_http.status_code == 400 and res_http.headers["cache-control"] == "no-store"

    tls_client = TestClient(app, base_url="https://testserver")
    res_get0 = tls_client.get("/api/studio/byok/openrouter")
    assert res_get0.status_code == 200 and res_get0.json()["configured"] is False
    assert tls_client.post("/api/studio/byok/openrouter/exchange", json={"code": "only"}).status_code == 422

    res_ok = tls_client.post(
        "/api/studio/byok/openrouter/exchange", json={"code": "auth_code_ok", "code_verifier": valid_verifier}
    )
    assert res_ok.status_code == 200 and res_ok.json()["configured"] is True and res_ok.json()["last4"] == "9999"
    assert valid_key not in res_ok.text and res_ok.headers["cache-control"] == "no-store"

    res_del = tls_client.delete("/api/studio/byok/openrouter")
    assert res_del.status_code == 200 and res_del.json()["configured"] is False

    def forbidden(*args, **kwargs):
        pytest.fail("Disabled BYOK reached the database or PKCE exchange")

    monkeypatch.setattr(studio_byok_api, "_connect", forbidden)
    monkeypatch.setattr(studio_byok_api.studio_openrouter_byok, "exchange_pkce_code", forbidden)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    monkeypatch.setenv("LEAF_STUDIO_OPENROUTER_BYOK", "0")
    path = "/api/studio/byok/openrouter"
    with TestClient(app, base_url="http://testserver") as client:
        for explicit in (True, False):
            if not explicit:
                monkeypatch.delenv("LEAF_STUDIO_OPENROUTER_BYOK")
                monkeypatch.delenv("LEAF_RUNTIME_ENV")
            for response in (client.get(path), client.post(path + "/exchange"), client.delete(path)):
                assert response.status_code == 404
                assert response.headers["cache-control"] == "no-store"


# --- OpenRouter usage on the main screen (key_usage + GET .../openrouter/usage) ---

_USAGE_KEY_A = "sk-or-v1-" + "7" * 36 + "LEAK"
_USAGE_KEY_B = "sk-or-v1-" + "8" * 36 + "LEAK"


class _UsageFakeConn(_OrbFakeConn):
    def execute(self, sql: str, params: tuple):
        text = " ".join(sql.split())
        if text.startswith(
            "SELECT ciphertext, nonce, encrypted_data_key, kms_key_id, fingerprint_hmac, updated_at "
            "FROM studio_openrouter_keys"
        ):
            return _OrbFakeResult(self.rows.get(params[0]))
        return super().execute(sql, params)


class _UsageFakeHttp:
    """Answers GET /api/v1/key with a fixed response, or raises."""

    def __init__(self, response) -> None:
        self._response = response
        self.calls: list[dict] = []

    def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    def post(self, *_a, **_kw):  # pragma: no cover - usage must never POST
        raise AssertionError("usage must never POST")


def _usage_body(usage=1.234567, limit=None, remaining=None, free=False):
    return {"data": {"label": "sk-or-v1-abc...", "usage": usage, "limit": limit,
                     "limit_remaining": remaining, "is_free_tier": free}}


@pytest.fixture
def openrouter_usage_env(monkeypatch):
    from collections import OrderedDict

    from leaf_platform import studio_openrouter_byok as orb

    monkeypatch.setattr(orb, "_usage_cache", OrderedDict())
    conn, kms = _UsageFakeConn(), _OrbFakeKms()

    def connect(org_id, key):
        exchange = _OrbFakeHttp(_OrbFakeResp(200, {"key": key}))
        orb.connect_pkce(conn, org_id, "auth_code", "a" * 64, kms=kms, hmac_key=b"k" * 32, http=exchange)

    return orb, conn, kms, connect


def test_openrouter_usage_no_key_is_not_connected(openrouter_usage_env):
    orb, conn, kms, _connect = openrouter_usage_env
    http = _UsageFakeHttp(_OrbFakeResp(200, _usage_body()))
    assert orb.key_usage(conn, uuid.uuid4(), kms=kms, http=http) == {"connected": False}
    assert http.calls == []


@pytest.mark.parametrize(("body", "expected"), [
    (_usage_body(usage=1.234567, limit=None, remaining=None, free=False),
     {"usage_usd": 1.2346, "limit_usd": None, "limit_remaining_usd": None, "is_free_tier": False}),
    (_usage_body(usage=2, limit=None, remaining=0, free=True),
     {"usage_usd": 2.0, "limit_usd": None, "limit_remaining_usd": 0.0, "is_free_tier": True}),
    (_usage_body(usage=0.5, limit=10, remaining=9.49999, free=False),
     {"usage_usd": 0.5, "limit_usd": 10.0, "limit_remaining_usd": 9.5, "is_free_tier": False}),
])
def test_openrouter_usage_maps_every_field(openrouter_usage_env, body, expected):
    from datetime import datetime

    orb, conn, kms, connect = openrouter_usage_env
    org = uuid.uuid4()
    connect(org, _USAGE_KEY_A)
    http = _UsageFakeHttp(_OrbFakeResp(200, body))
    result = orb.key_usage(conn, org, kms=kms, http=http)
    fetched_at = result.pop("fetched_at")
    assert result == {"connected": True, "available": True, **expected}
    assert datetime.fromisoformat(fetched_at).utcoffset().total_seconds() == 0
    assert http.calls == [{
        "url": "https://openrouter.ai/api/v1/key",
        "headers": {"Authorization": f"Bearer {_USAGE_KEY_A}", "Accept": "application/json"},
        "timeout": 5,
        "allow_redirects": False,
    }]


@pytest.mark.parametrize("response", [
    TimeoutError(f"read timed out for {_USAGE_KEY_A}"),
    _OrbFakeResp(500, {"error": f"boom {_USAGE_KEY_A}"}),
    _OrbFakeResp(302, _usage_body()),
    _OrbFakeResp(200, ValueError(f"not json {_USAGE_KEY_A}")),
    _OrbFakeResp(200, ["not", "a", "dict"]),
    _OrbFakeResp(200, {"usage": 1.0}),
    _OrbFakeResp(200, _usage_body(usage=-1)),
    _OrbFakeResp(200, _usage_body(usage=True)),
    _OrbFakeResp(200, _usage_body(usage=float("nan"))),
    _OrbFakeResp(200, _usage_body(usage="1.0")),
    _OrbFakeResp(200, _usage_body(limit=10, remaining=None)),
    _OrbFakeResp(200, _usage_body(limit=float("inf"), remaining=1)),
    _OrbFakeResp(200, _usage_body(free="false")),
])
def test_openrouter_usage_upstream_failure_is_unavailable_and_never_leaks(openrouter_usage_env, caplog, response):
    import logging

    orb, conn, kms, connect = openrouter_usage_env
    org = uuid.uuid4()
    connect(org, _USAGE_KEY_A)
    caplog.set_level(logging.DEBUG)
    result = orb.key_usage(conn, org, kms=kms, http=_UsageFakeHttp(response))
    assert set(result) == {"connected", "available", "fetched_at"}
    assert result["connected"] is True and result["available"] is False
    for text in (caplog.text, str(result)):
        assert _USAGE_KEY_A not in text and "Bearer" not in text and "LEAK" not in text
        assert "boom" not in text and "not json" not in text and "timed out" not in text


def test_openrouter_usage_cache_hits_expires_and_bypasses_on_reconnect(openrouter_usage_env, monkeypatch):
    orb, conn, kms, connect = openrouter_usage_env
    now = [1000.0]
    monkeypatch.setattr(orb, "_clock", lambda: now[0])
    org = uuid.uuid4()
    connect(org, _USAGE_KEY_A)
    http = _UsageFakeHttp(_OrbFakeResp(200, _usage_body(usage=1)))

    first = orb.key_usage(conn, org, kms=kms, http=http)
    now[0] += 29.0
    assert orb.key_usage(conn, org, kms=kms, http=http) == first
    assert len(http.calls) == 1

    connect(org, _USAGE_KEY_B)
    orb.key_usage(conn, org, kms=kms, http=http)
    assert len(http.calls) == 2
    assert http.calls[-1]["headers"]["Authorization"] == f"Bearer {_USAGE_KEY_B}"

    now[0] += 31.0
    orb.key_usage(conn, org, kms=kms, http=http)
    assert len(http.calls) == 3

    # Bounded: the cache never holds more than USAGE_CACHE_MAX_ORGS orgs.
    monkeypatch.setattr(orb, "USAGE_CACHE_MAX_ORGS", 2)
    for _ in range(3):
        extra = uuid.uuid4()
        connect(extra, _USAGE_KEY_A)
        orb.key_usage(conn, extra, kms=kms, http=http)
    assert len(orb._usage_cache) == 2


def test_openrouter_usage_route_returns_numbers_only_and_404s_when_disabled(openrouter_usage_env, monkeypatch, caplog):
    import logging
    from contextlib import contextmanager
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from leaf_platform import studio_byok, studio_byok_api

    orb, conn, kms, connect = openrouter_usage_env
    org_id = uuid.uuid4()
    http = _UsageFakeHttp(_OrbFakeResp(200, _usage_body(usage=3, limit=5, remaining=2)))

    @contextmanager
    def _fake_connect():
        yield conn

    monkeypatch.setattr(studio_byok_api, "_connect", _fake_connect)
    monkeypatch.setattr(studio_byok, "_default_kms", lambda: kms)
    monkeypatch.setattr(studio_byok, "_default_http", lambda: http)
    app = FastAPI()
    app.include_router(studio_byok_api.router, prefix="/api")
    app.dependency_overrides[studio_byok_api.get_org_id] = lambda: org_id
    app.dependency_overrides[studio_byok_api.require_auth_when_live] = lambda: None
    client = TestClient(app, base_url="https://testserver")
    path = "/api/studio/byok/openrouter/usage"
    caplog.set_level(logging.DEBUG)

    monkeypatch.setenv("LEAF_STUDIO_OPENROUTER_BYOK", "1")
    assert client.get(path).json() == {"connected": False}
    connect(org_id, _USAGE_KEY_A)
    res = client.get(path)
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    body = res.json()
    assert body["available"] is True and body["usage_usd"] == 3.0
    assert body["limit_usd"] == 5.0 and body["limit_remaining_usd"] == 2.0
    assert _USAGE_KEY_A not in res.text and _USAGE_KEY_A not in caplog.text

    def forbidden(*_a, **_kw):
        pytest.fail("disabled BYOK reached the database or OpenRouter")

    monkeypatch.setattr(studio_byok_api, "_connect", forbidden)
    monkeypatch.setenv("LEAF_STUDIO_OPENROUTER_BYOK", "0")
    disabled = client.get(path)
    assert disabled.status_code == 404 and disabled.headers["cache-control"] == "no-store"
    assert len(http.calls) == 1


def test_openrouter_usage_kms_setup_failure_is_uncached_and_redacted(openrouter_usage_env, monkeypatch, caplog):
    from contextlib import nullcontext
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from leaf_platform import studio_byok, studio_byok_api

    _, conn, kms, connect = openrouter_usage_env
    org_id = uuid.uuid4()
    connect(org_id, _USAGE_KEY_A)
    http = _UsageFakeHttp(_OrbFakeResp(200, _usage_body(usage=3)))

    def fail_setup():
        raise RuntimeError(f"setup failed for {_USAGE_KEY_A}")

    monkeypatch.setenv("LEAF_STUDIO_OPENROUTER_BYOK", "1")
    monkeypatch.setattr(studio_byok_api, "_connect", lambda: nullcontext(conn))
    monkeypatch.setattr(studio_byok, "_default_kms", fail_setup)
    monkeypatch.setattr(studio_byok, "_default_http", lambda: http)
    app = FastAPI()
    app.include_router(studio_byok_api.router, prefix="/api")
    app.dependency_overrides[studio_byok_api.get_org_id] = lambda: org_id
    app.dependency_overrides[studio_byok_api.require_auth_when_live] = lambda: None
    client = TestClient(app, base_url="https://testserver")
    path = "/api/studio/byok/openrouter/usage"

    failed = client.get(path)
    assert failed.status_code == 200
    body = failed.json()
    assert body.pop("fetched_at")
    assert body == {"connected": True, "available": False}
    assert "RuntimeError" in caplog.text and "setup failed for" not in caplog.text
    assert _USAGE_KEY_A not in failed.text and _USAGE_KEY_A not in caplog.text
    assert http.calls == []

    monkeypatch.setattr(studio_byok, "_default_kms", lambda: kms)
    recovered = client.get(path)
    assert recovered.status_code == 200
    assert recovered.json()["available"] is True and recovered.json()["usage_usd"] == 3.0
    assert len(http.calls) == 1
