"""Tenant MCP credentials are app-owned, short-lived, and turn-bound."""
from __future__ import annotations

import hashlib
import json
import re
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

import build_stage_authority
import customization_service
import deps
import mcp_authority
import platform_link
import session_policy
import session_store
from customization_authority import TenantBinding
from customization_models import ChangeState
from customization_store import SQLiteCustomizationStore
from routers import mcp_gateway


TENANT = "tenant-a"
SUBJECT = "auth0|alice"
# What every mint/review boundary now emits for SUBJECT: the vendored
# tenant-services ID contract [A-Za-z0-9][A-Za-z0-9._:-]{0,255} rejects
# the pipe, so mcp_authority.harness_safe_subject maps it to ":".
SAFE_SUBJECT = "auth0:alice"
OTHER_SUBJECT = "auth0|mallory"
TURN = "turn-a"
MODEL_SESSION = "model-session-a"
MOUNT = "subscription-a"
RESOLVED_KEY = "arn:aws:kms:us-east-1:807034087062:key/key-a"


class FakeKms:
    def __init__(self) -> None:
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = self.private.public_key()
        self.public_der = public.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self.public = public
        self.get_calls: list[str] = []
        self.sign_calls: list[str] = []

    def get_public_key(self, *, KeyId):
        self.get_calls.append(KeyId)
        return {"KeyId": RESOLVED_KEY, "PublicKey": self.public_der}

    def sign(self, *, KeyId, Message, MessageType, SigningAlgorithm):
        assert MessageType == "RAW"
        assert SigningAlgorithm == "RSASSA_PKCS1_V1_5_SHA_256"
        self.sign_calls.append(KeyId)
        return {
            "Signature": self.private.sign(
                Message, padding.PKCS1v15(), hashes.SHA256()
            )
        }


@pytest.fixture()
def authority(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "dispatch-secret")
    monkeypatch.setenv(
        "LEAF_TENANT_MCP_ATTACHMENT_ISSUER", "https://platform.example/"
    )
    monkeypatch.setenv(
        "LEAF_TENANT_MCP_ATTACHMENT_AUDIENCE", "urn:leaf:tenant-mcp-broker"
    )
    monkeypatch.setattr(session_store, "DB_PATH", tmp_path / "sessions.db")
    monkeypatch.setattr(session_store, "_conn", None)
    session_store.ensure_started()
    session = session_store.get_or_create_session(TENANT, "drawing-a")
    assert session_store.try_begin_turn(
        session["session_id"], TURN, 60, tier="hosted_pro", subject=SUBJECT
    )
    monkeypatch.setattr(
        deps,
        "resolve_active_platform_tenant_authority",
        lambda subject: (
            (TENANT, "hosted_pro")
            if subject == SUBJECT
            else (TENANT, "restricted")
        ),
    )
    kms = FakeKms()
    signer = mcp_authority.KmsRs256Signer(kms, "alias/attachment", clock=lambda: 1000)
    monkeypatch.setattr(mcp_authority, "signer", lambda: signer)
    monkeypatch.setattr(
        mcp_authority, "verify_subscription_mount", lambda tenant, mount: None
    )

    app = FastAPI()
    app.include_router(mcp_gateway.router)
    app.add_middleware(mcp_gateway.McpAuthorityBodyLimitMiddleware)
    client = TestClient(app, raise_server_exceptions=False)
    return client, session["session_id"], kms


def attachment_body(authority_session_id: str) -> dict[str, str]:
    return {
        "session_id": MODEL_SESSION,
        "authority_session_id": authority_session_id,
        "authority_turn_id": TURN,
        "subscription_mount_id": MOUNT,
        "runner_profile_id": "spine",
    }


def decode(token: str, public_key, audience: str) -> dict:
    return jwt.decode(
        token,
        public_key,
        algorithms=["RS256"],
        audience=audience,
        issuer="https://platform.example/",
        options={"verify_exp": False, "verify_iat": False, "verify_nbf": False},
    )


class StreamingGrantResponse:
    def __init__(
        self,
        body: bytes,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.closed = False
        self._body = body
        self._offset = 0
        self._read_error = read_error
        self.read_sizes: list[int] = []
        self.returned_bytes = 0
        self.raw = self

    def read(self, size: int, *, decode_content: bool) -> bytes:
        assert decode_content is True
        self.read_sizes.append(size)
        if self._read_error is not None:
            raise self._read_error
        chunk = self._body[self._offset:self._offset + size]
        self._offset += len(chunk)
        self.returned_bytes += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


def grant_body(accounts: list[dict] | None = None) -> bytes:
    return json.dumps({
        "linked": True,
        "accounts": accounts if accounts is not None else [
            {"id": MOUNT, "eligible": True},
            {"id": "ineligible", "eligible": False},
        ],
    }).encode("utf-8")


@pytest.mark.parametrize("first", [0xf8, 0xfc])
def test_signer_emits_broker_compatible_replay_ids(monkeypatch, first):
    monkeypatch.setenv("LEAF_TENANT_MCP_ATTACHMENT_ISSUER", "https://platform.example")
    signer = mcp_authority.KmsRs256Signer(FakeKms(), "alias/attachment", clock=lambda: 50)
    # These bytes would start an unprefixed base64url ID with '-' or '_'.
    monkeypatch.setattr(mcp_authority.secrets, "token_bytes", lambda n: bytes([first]) * n)
    token, _ = signer.issue({}, audience="audience-a", ttl_seconds=120)
    claims = jwt.decode(token, options={"verify_signature": False})
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", claims["jti"])


def test_kms_signer_resolves_alias_and_publishes_matching_jwk(monkeypatch):
    monkeypatch.setenv(
        "LEAF_TENANT_MCP_ATTACHMENT_ISSUER", "https://platform.example"
    )
    kms = FakeKms()
    signer = mcp_authority.KmsRs256Signer(kms, "alias/attachment", clock=lambda: 50)

    token, expires_at = signer.issue(
        {"subject_id": SAFE_SUBJECT, "iss": "https://attacker.example/", "jti": "fixed"},
        audience="audience-a",
        ttl_seconds=120,
    )

    assert expires_at == 170
    assert kms.get_calls == ["alias/attachment"]
    assert kms.sign_calls == [RESOLVED_KEY]
    assert jwt.get_unverified_header(token)["kid"] == RESOLVED_KEY
    claims = decode(token, kms.public, "audience-a")
    assert claims["iss"] == "https://platform.example/"
    assert claims["jti"] != "fixed"
    assert signer.public_jwk()["kid"] == RESOLVED_KEY


def test_kms_provider_failure_is_sanitized(monkeypatch):
    monkeypatch.setenv(
        "LEAF_TENANT_MCP_ATTACHMENT_ISSUER", "https://platform.example"
    )
    kms = FakeKms()
    signer = mcp_authority.KmsRs256Signer(kms, "alias/attachment", clock=lambda: 50)
    kms.sign = lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("provider detail"))

    with pytest.raises(mcp_authority.McpAuthorityError, match="KMS signing failed") as exc:
        signer.issue({}, audience="audience-a", ttl_seconds=120)

    assert "provider detail" not in str(exc.value)


def test_subscription_mount_uses_separate_grant_admin_authority(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "harness-admin-secret")
    seen = {}

    responses: list[StreamingGrantResponse] = []

    def get(url, *, headers, timeout, allow_redirects, stream):
        seen.update(
            url=url,
            headers=headers,
            timeout=timeout,
            allow_redirects=allow_redirects,
            stream=stream,
        )
        response = StreamingGrantResponse(grant_body())
        responses.append(response)
        return response

    monkeypatch.setattr("requests.get", get)

    mcp_authority.verify_subscription_mount(TENANT, MOUNT)

    assert seen == {
        "url": f"http://harness.internal:8120/grants/{TENANT}",
        "headers": {"X-Harness-Secret": "harness-admin-secret"},
        "timeout": 5,
        "allow_redirects": False,
        "stream": True,
    }
    assert responses[0].closed is True
    with pytest.raises(mcp_authority.McpMountDenied):
        mcp_authority.verify_subscription_mount(TENANT, "ineligible")
    assert responses[1].closed is True


def test_subscription_mount_rejects_oversized_declared_body_without_reading(
    monkeypatch,
):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "harness-admin-secret")
    response = StreamingGrantResponse(
        grant_body(),
        headers={
            "Content-Length": str(
                mcp_authority.MOUNT_AUTHORITY_MAX_RESPONSE_BYTES + 1
            )
        },
    )
    monkeypatch.setattr("requests.get", lambda *_args, **_kwargs: response)

    with pytest.raises(mcp_authority.McpAuthorityError, match="too large"):
        mcp_authority.verify_subscription_mount(TENANT, MOUNT)

    assert response.returned_bytes == 0
    assert response.closed is True


@pytest.mark.parametrize(
    "headers",
    [
        {"Transfer-Encoding": "chunked"},
        {},
    ],
    ids=["chunked", "no-content-length"],
)
def test_subscription_mount_caps_actual_streamed_body(monkeypatch, headers):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "harness-admin-secret")
    limit = mcp_authority.MOUNT_AUTHORITY_MAX_RESPONSE_BYTES
    response = StreamingGrantResponse(b"x" * (limit + 100), headers=headers)
    monkeypatch.setattr("requests.get", lambda *_args, **_kwargs: response)

    with pytest.raises(mcp_authority.McpAuthorityError, match="too large"):
        mcp_authority.verify_subscription_mount(TENANT, MOUNT)

    assert response.returned_bytes == limit + 1
    assert max(response.read_sizes) <= 8192
    assert response.closed is True


@pytest.mark.parametrize(
    "body",
    [
        b'{"linked":true,"accounts":',
        b'{"linked":true,"linked":true,"accounts":[]}',
        json.dumps({
            "linked": True,
            "accounts": [{"id": MOUNT, "eligible": "yes"}],
        }).encode("utf-8"),
        grant_body([
            {"id": f"account-{index}", "eligible": True}
            for index in range(101)
        ]),
    ],
    ids=["malformed-json", "duplicate-key", "malformed-account", "too-many-accounts"],
)
def test_subscription_mount_rejects_malformed_or_unbounded_data(monkeypatch, body):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "harness-admin-secret")
    response = StreamingGrantResponse(body)
    monkeypatch.setattr("requests.get", lambda *_args, **_kwargs: response)

    with pytest.raises(mcp_authority.McpAuthorityError):
        mcp_authority.verify_subscription_mount(TENANT, MOUNT)

    assert response.closed is True


def test_subscription_mount_closes_on_read_transport_failure(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "harness-admin-secret")
    response = StreamingGrantResponse(b"", read_error=OSError("private transport"))
    monkeypatch.setattr("requests.get", lambda *_args, **_kwargs: response)

    with pytest.raises(mcp_authority.McpAuthorityError, match="unavailable") as exc:
        mcp_authority.verify_subscription_mount(TENANT, MOUNT)

    assert "private transport" not in str(exc.value)
    assert response.closed is True


def test_subscription_mount_sanitizes_request_transport_failure(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "harness-admin-secret")

    def fail(*_args, **_kwargs):
        raise OSError("private request transport")

    monkeypatch.setattr("requests.get", fail)
    with pytest.raises(mcp_authority.McpAuthorityError, match="unavailable") as exc:
        mcp_authority.verify_subscription_mount(TENANT, MOUNT)
    assert "private request transport" not in str(exc.value)


def test_subscription_mount_fails_closed_without_independent_verifier(monkeypatch):
    monkeypatch.delenv("LEAF_AUTHOR_HARNESS_URL", raising=False)
    monkeypatch.delenv("LEAF_HARNESS_SECRET", raising=False)

    with pytest.raises(mcp_authority.McpAuthorityError):
        mcp_authority.verify_subscription_mount(TENANT, MOUNT)


def test_subscription_mount_never_forwards_secret_across_redirect(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "harness-admin-secret")

    response = StreamingGrantResponse(b"", status_code=302)

    def get(_url, *, headers, timeout, allow_redirects, stream):
        assert headers == {"X-Harness-Secret": "harness-admin-secret"}
        assert timeout == 5
        assert allow_redirects is False
        assert stream is True
        return response

    monkeypatch.setattr("requests.get", get)
    with pytest.raises(mcp_authority.McpAuthorityError):
        mcp_authority.verify_subscription_mount(TENANT, MOUNT)


def test_human_approval_host_uses_fixed_private_route_and_closes(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "dispatch-secret")
    response = StreamingGrantResponse(b'{"status":"pending"}')
    seen = {}

    def post(url, *, headers, json, timeout, allow_redirects, stream):
        seen.update(
            url=url,
            headers=headers,
            json=json,
            timeout=timeout,
            allow_redirects=allow_redirects,
            stream=stream,
        )
        return response

    monkeypatch.setattr("requests.post", post)
    assert mcp_gateway._harness_approval_call("review", {"approval_id": "x"}) == {
        "status": "pending"
    }
    assert seen == {
        "url": "http://harness.internal:8120/internal/standard-services/approvals/review",
        "headers": {
            "X-Dispatch-Secret": "dispatch-secret",
            "Content-Type": "application/json",
        },
        "json": {"approval_id": "x"},
        "timeout": 5,
        "allow_redirects": False,
        "stream": True,
    }
    assert response.closed is True


@pytest.mark.parametrize(
    "base",
    [
        "https://user:password@harness.example",
        "https://harness.example/attacker-path",
        "https://harness.example?redirect=1",
        "file:///tmp/harness",
    ],
)
def test_human_approval_host_rejects_non_origin_configuration_before_network(
    monkeypatch, base
):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", base)
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "dispatch-secret")
    post = lambda *_args, **_kwargs: pytest.fail("network must not be reached")
    monkeypatch.setattr("requests.post", post)

    with pytest.raises(mcp_authority.McpAuthorityError, match="unavailable"):
        mcp_gateway._harness_approval_call("review", {})


@pytest.mark.parametrize(
    "response",
    [
        StreamingGrantResponse(
            b'{}', headers={"Content-Length": str(64 * 1024 + 1)}
        ),
        StreamingGrantResponse(b"x" * (64 * 1024 + 100)),
        StreamingGrantResponse(b'{"status":"one","status":"two"}'),
        StreamingGrantResponse(b'{"status":'),
        StreamingGrantResponse(b"", read_error=OSError("private transport")),
    ],
    ids=["declared", "actual", "duplicate-key", "malformed", "transport"],
)
def test_human_approval_host_rejects_unbounded_or_invalid_response(
    monkeypatch, response
):
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal:8120")
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "dispatch-secret")
    monkeypatch.setattr("requests.post", lambda *_args, **_kwargs: response)

    with pytest.raises(mcp_authority.McpAuthorityError) as exc:
        mcp_gateway._harness_approval_call("review", {})

    assert "private transport" not in str(exc.value)
    assert response.closed is True
    if response._body.startswith(b"x"):
        assert response.returned_bytes == 64 * 1024 + 1
    assert response.closed is True


def test_internal_exchange_binds_app_owned_authority_and_random_channel(authority):
    client, authority_session_id, kms = authority
    response = client.post(
        "/internal/mcp/gateway/attachment",
        json=attachment_body(authority_session_id),
        headers={"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    claims = decode(body["bearer_token"], kms.public, "urn:leaf:tenant-mcp-broker")
    assert body["identity"] == {
        "tenant_id": TENANT,
        "subject_id": SAFE_SUBJECT,
        "session_id": MODEL_SESSION,
        "authority_turn_id": TURN,
        "subscription_mount_id": MOUNT,
        "runner_profile_id": "spine",
    }
    assert claims["tenant_id"] == TENANT
    assert claims["subject_id"] == SAFE_SUBJECT
    assert claims["session_id"] == MODEL_SESSION
    assert claims["authority_turn_id"] == TURN
    assert claims["subscription_mount_id"] == MOUNT
    assert claims["runner_profile_id"] == "spine"
    assert claims["plan"] == "pro"
    assert claims["scope"] == "tenant:services"
    assert set(claims["allowed_effects"]) == {
        "read", "external_read", "write", "external_write"
    }
    assert set(claims["allowed_services"]) == set(mcp_authority.PUBLIC_SERVICES)
    assert claims["channel_hash"] == hashlib.sha256(
        body["channel_secret"].encode("utf-8")
    ).hexdigest()
    assert len(body["channel_secret"]) >= 32
    assert claims["exp"] - claims["iat"] == 120
    assert response.headers["cache-control"] == "no-store"


def test_internal_exchange_binds_exact_author_profile(authority):
    client, authority_session_id, kms = authority
    response = client.post(
        "/internal/mcp/gateway/attachment",
        json={
            **attachment_body(authority_session_id),
            "runner_profile_id": "author",
        },
        headers={"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
    )

    assert response.status_code == 200, response.text
    claims = decode(
        response.json()["bearer_token"], kms.public,
        "urn:leaf:tenant-mcp-broker",
    )
    assert claims["runner_profile_id"] == "author"
    assert response.json()["identity"]["runner_profile_id"] == "author"


def test_internal_exchange_requires_runner_profile(authority):
    client, authority_session_id, kms = authority
    body = attachment_body(authority_session_id)
    body.pop("runner_profile_id")

    response = client.post(
        "/internal/mcp/gateway/attachment",
        json=body,
        headers={"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
    )

    assert response.status_code == 422
    assert kms.sign_calls == []


@pytest.mark.parametrize(
    "headers,body_change,status",
    [
        ({"X-Tenant-Id": TENANT}, {}, 401),
        (
            {"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "wrong"},
            {},
            401,
        ),
        (
            {"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
            {"authority_turn_id": "stale-turn"},
            409,
        ),
        (
            {"X-Tenant-Id": "tenant-b", "X-Dispatch-Secret": "dispatch-secret"},
            {},
            409,
        ),
        (
            {"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
            {"runner_profile_id": "shell-editor"},
            422,
        ),
    ],
)
def test_internal_exchange_fails_closed_before_signing(
    authority, headers, body_change, status
):
    client, authority_session_id, kms = authority
    body = {**attachment_body(authority_session_id), **body_change}
    response = client.post(
        "/internal/mcp/gateway/attachment", json=body, headers=headers
    )

    assert response.status_code == status, response.text
    assert kms.sign_calls == []


@pytest.mark.parametrize(
    "error,status",
    [
        (mcp_authority.McpMountDenied("not owned"), 403),
        (mcp_authority.McpAuthorityError("verifier down"), 503),
    ],
)
def test_internal_exchange_requires_independent_mount_authority(
    authority, monkeypatch, error, status
):
    client, authority_session_id, kms = authority
    monkeypatch.setattr(
        mcp_authority,
        "verify_subscription_mount",
        lambda *_args: (_ for _ in ()).throw(error),
    )

    response = client.post(
        "/internal/mcp/gateway/attachment",
        json=attachment_body(authority_session_id),
        headers={"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
    )

    assert response.status_code == status
    assert error.args[0] not in response.text
    assert kms.sign_calls == []


def test_human_token_is_bound_to_exact_approval_and_digest(authority):
    client, authority_session_id, kms = authority
    context = deps.TenantContext(
        TENANT,
        tier="hosted_pro",
        subject=SUBJECT,
        authority_resolved=True,
    )
    client.app.dependency_overrides[deps.require_tenant] = lambda: context
    body = {
        **attachment_body(authority_session_id),
        "approval_id": "approval_12345678",
        "argument_digest": "a" * 64,
    }

    response = client.post(
        "/api/mcp/gateway/approvals/token",
        json=body,
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == 200, response.text
    claims = decode(
        response.json()["bearer_token"], kms.public, "urn:leaf:tenant-mcp-approval"
    )
    assert claims["sub"] == SAFE_SUBJECT
    assert claims["tenant_id"] == TENANT
    assert claims["subject_id"] == SAFE_SUBJECT
    assert claims["session_id"] == MODEL_SESSION
    assert claims["authority_turn_id"] == TURN
    assert claims["subscription_mount_id"] == MOUNT
    assert claims["runner_profile_id"] == "spine"
    assert claims["approval_id"] == "approval_12345678"
    assert claims["argument_digest"] == "a" * 64
    assert response.headers["cache-control"] == "no-store"


def test_mcp_expiry_wire_is_canonical_bounded_rfc3339():
    assert mcp_authority.expires_at_iso(0) == "1970-01-01T00:00:00.000Z"


def test_authenticated_human_executes_only_reviewed_binding_and_gets_safe_receipt(
    authority, monkeypatch
):
    client, authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    calls: list[tuple[str, dict]] = []

    def approval_call(path, payload):
        calls.append((path, payload))
        if path == "review":
            return {
                "status": "pending",
                "identity": {
                    "tenant_id": TENANT,
                    "subject_id": SAFE_SUBJECT,
                    "session_id": authority_session_id,
                    "authority_turn_id": TURN,
                    "subscription_mount_id": MOUNT,
                    "runner_profile_id": "spine",
                },
            }
        assert path == "execute"
        return {
            "status": "completed",
            "receipt_id": "b" * 64,
            "artifact_ids": ["-aaaaaaaaaaaaaaa", "_bbbbbbbbbbbbbbb"],
            "result": "must-not-be-reflected",
        }

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    response = client.post(
        "/api/mcp/gateway/approvals/execute",
        json={
            "approval_id": "approval_12345678",
            "argument_digest": "a" * 64,
        },
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "completed",
        "receipt_id": "b" * 64,
        "artifact_ids": ["-aaaaaaaaaaaaaaa", "_bbbbbbbbbbbbbbb"],
    }
    assert len(calls) == 2
    assert calls[0] == (
        "review",
        {
            "approval_id": "approval_12345678",
            "argument_digest": "a" * 64,
            "tenant_id": TENANT,
            "subject_id": SAFE_SUBJECT,
        },
    )
    execute_payload = calls[1][1]
    human_claims = decode(
        execute_payload["human_bearer"],
        kms.public,
        "urn:leaf:tenant-mcp-approval",
    )
    attachment_claims = decode(
        execute_payload["attachment"]["bearer_token"],
        kms.public,
        "urn:leaf:tenant-mcp-broker",
    )
    for claims in (human_claims, attachment_claims):
        assert claims["tenant_id"] == TENANT
        assert claims["subject_id"] == SAFE_SUBJECT
        assert claims["session_id"] == authority_session_id
        assert claims["authority_turn_id"] == TURN
        assert claims["subscription_mount_id"] == MOUNT
        assert claims["runner_profile_id"] == "spine"
    assert human_claims["approval_id"] == "approval_12345678"
    assert human_claims["argument_digest"] == "a" * 64
    assert execute_payload["identity"] == {
        "tenant_id": TENANT,
        "subject_id": SAFE_SUBJECT,
        "session_id": authority_session_id,
        "authority_turn_id": TURN,
        "subscription_mount_id": MOUNT,
        "runner_profile_id": "spine",
    }
    response_text = response.text
    assert execute_payload["human_bearer"] not in response_text
    assert execute_payload["attachment"]["bearer_token"] not in response_text
    assert execute_payload["attachment"]["channel_secret"] not in response_text
    assert "must-not-be-reflected" not in response_text
    receipt_events = [
        event for event in session_store.recent_events(authority_session_id, 20)
        if event["type"] == "standard_service_approval_receipt"
    ]
    assert receipt_events[-1]["data"] == {
        "status": "completed",
        "receipt_id": "b" * 64,
        "artifact_ids": ["-aaaaaaaaaaaaaaa", "_bbbbbbbbbbbbbbb"],
    }


@pytest.mark.parametrize(
    ("artifact_ids", "expected_status"),
    [
        (
            [f"artifact_{index:08d}" for index in range(64)],
            200,
        ),
        (
            [f"artifact_{index:08d}" for index in range(65)],
            409,
        ),
        ([".artifact00000000"], 409),
        (["artifact-short"], 409),
    ],
)
def test_human_approval_enforces_provider_artifact_contract_end_to_end(
    authority, monkeypatch, artifact_ids, expected_status
):
    client, authority_session_id, _kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )

    def approval_call(path, _payload):
        if path == "review":
            return {
                "status": "pending",
                "identity": {
                    "tenant_id": TENANT,
                    "subject_id": SAFE_SUBJECT,
                    "session_id": authority_session_id,
                    "authority_turn_id": TURN,
                    "subscription_mount_id": MOUNT,
                    "runner_profile_id": "spine",
                },
            }
        return {
            "status": "completed",
            "receipt_id": "d" * 64,
            "artifact_ids": artifact_ids,
        }

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)

    response = client.post(
        "/api/mcp/gateway/approvals/execute",
        json={"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == expected_status, response.text
    if expected_status == 200:
        assert response.json()["artifact_ids"] == artifact_ids


def test_vanished_session_fails_before_human_approval_execution(
    authority, monkeypatch
):
    client, authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    calls: list[str] = []

    def approval_call(path, _payload):
        calls.append(path)
        assert path == "review"
        return {
            "status": "pending",
            "identity": {
                "tenant_id": TENANT,
                "subject_id": SAFE_SUBJECT,
                "session_id": authority_session_id,
                "authority_turn_id": TURN,
                "subscription_mount_id": MOUNT,
                "runner_profile_id": "spine",
            },
        }

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    monkeypatch.setattr(session_store, "get_session", lambda _session_id: None)

    response = client.post(
        "/api/mcp/gateway/approvals/execute",
        json={"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == 409
    assert calls == ["review"]
    assert kms.sign_calls == []


def test_completed_human_approval_retry_returns_journaled_receipt_without_mint_or_execute(
    authority, monkeypatch
):
    client, authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    calls: list[str] = []

    def approval_call(path, _payload):
        calls.append(path)
        assert path == "review"
        return {
            "status": "completed",
            "identity": {
                "tenant_id": TENANT,
                "subject_id": SAFE_SUBJECT,
                "session_id": authority_session_id,
                "authority_turn_id": TURN,
                "subscription_mount_id": MOUNT,
                "runner_profile_id": "spine",
            },
            "receipt_id": "c" * 64,
            "artifact_ids": ["-aaaaaaaaaaaaaaa", "_bbbbbbbbbbbbbbb"],
        }

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    first = client.post(
        "/api/mcp/gateway/approvals/execute",
        json={"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        headers={"Authorization": "Bearer test-human"},
    )
    second = client.post(
        "/api/mcp/gateway/approvals/execute",
        json={"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        headers={"Authorization": "Bearer test-human"},
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == second.json() == {
        "status": "completed",
        "receipt_id": "c" * 64,
        "artifact_ids": ["-aaaaaaaaaaaaaaa", "_bbbbbbbbbbbbbbb"],
    }
    assert calls == ["review", "review"]
    assert kms.sign_calls == []
    receipt_events = [
        event for event in session_store.recent_events(authority_session_id, 20)
        if event["type"] == "standard_service_approval_receipt"
    ]
    assert len(receipt_events) == 1


def test_uncertain_human_approval_retry_reaches_the_host_once_and_stays_uncertain(
    authority, monkeypatch
):
    client, authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    state = "pending"
    calls: list[str] = []
    execute_payloads: list[dict] = []

    def approval_call(path, payload):
        nonlocal state
        calls.append(path)
        if path == "execute":
            execute_payloads.append(payload)
            if state == "pending":
                state = "uncertain"
                return {"status": "uncertain", "result": "must-not-be-reflected"}
            return {"status": "uncertain"}
        return {
            "status": state,
            "identity": {
                "tenant_id": TENANT,
                "subject_id": SAFE_SUBJECT,
                "session_id": authority_session_id,
                "authority_turn_id": TURN,
                "subscription_mount_id": MOUNT,
                "runner_profile_id": "spine",
            },
        }

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    request = {
        "json": {"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        "headers": {"Authorization": "Bearer test-human"},
    }
    first = client.post("/api/mcp/gateway/approvals/execute", **request)
    first_mints = len(kms.sign_calls)
    second = client.post("/api/mcp/gateway/approvals/execute", **request)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == {"status": "uncertain"}
    assert second.json() == {"status": "uncertain"}
    assert "must-not-be-reflected" not in first.text
    assert "must-not-be-reflected" not in second.text
    assert calls == ["review", "execute", "review", "execute"]
    # The retry mints fresh credentials, exactly as many as the first request.
    assert first_mints >= 1
    assert len(kms.sign_calls) == 2 * first_mints
    assert len(execute_payloads) == 2
    retry = execute_payloads[1]
    assert retry["approval_id"] == "approval_12345678"
    assert retry["argument_digest"] == "a" * 64
    assert retry["identity"] == execute_payloads[0]["identity"] == {
        "tenant_id": TENANT,
        "subject_id": SAFE_SUBJECT,
        "session_id": authority_session_id,
        "authority_turn_id": TURN,
        "subscription_mount_id": MOUNT,
        "runner_profile_id": "spine",
    }
    status_events = [
        event for event in session_store.recent_events(authority_session_id, 20)
        if event["type"] == "standard_service_approval_status"
    ]
    assert status_events[-1]["data"] == {
        "status": "uncertain",
        "approval_id": "approval_12345678",
    }


def test_uncertain_human_approval_retry_returns_the_reconciled_receipt_once(
    authority, monkeypatch
):
    client, authority_session_id, _kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    state = "pending"
    calls: list[str] = []
    identity = {
        "tenant_id": TENANT,
        "subject_id": SAFE_SUBJECT,
        "session_id": authority_session_id,
        "authority_turn_id": TURN,
        "subscription_mount_id": MOUNT,
        "runner_profile_id": "spine",
    }
    reconciled = {
        "receipt_id": "e" * 64,
        "artifact_ids": ["-aaaaaaaaaaaaaaa"],
    }

    def approval_call(path, _payload):
        nonlocal state
        calls.append(path)
        if path == "execute":
            if state == "pending":
                state = "uncertain"
                return {"status": "uncertain"}
            state = "completed"
            return {"status": "completed", **reconciled}
        if state == "completed":
            return {"status": "completed", "identity": identity, **reconciled}
        return {"status": state, "identity": identity}

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    request = {
        "json": {"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        "headers": {"Authorization": "Bearer test-human"},
    }
    first = client.post("/api/mcp/gateway/approvals/execute", **request)
    second = client.post("/api/mcp/gateway/approvals/execute", **request)
    third = client.post("/api/mcp/gateway/approvals/execute", **request)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert third.status_code == 200, third.text
    assert first.json() == {"status": "uncertain"}
    assert second.json() == third.json() == {"status": "completed", **reconciled}
    assert calls == ["review", "execute", "review", "execute", "review"]
    receipt_events = [
        event for event in session_store.recent_events(authority_session_id, 20)
        if event["type"] == "standard_service_approval_receipt"
    ]
    assert len(receipt_events) == 1


def test_uncertain_human_approval_retry_rechecks_the_mount(authority, monkeypatch):
    client, authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    state = "pending"
    calls: list[str] = []
    denied_reasons: list[str] = []

    def approval_call(path, _payload):
        nonlocal state
        calls.append(path)
        if path == "execute":
            state = "uncertain"
            return {"status": "uncertain"}
        return {
            "status": state,
            "identity": {
                "tenant_id": TENANT,
                "subject_id": SAFE_SUBJECT,
                "session_id": authority_session_id,
                "authority_turn_id": TURN,
                "subscription_mount_id": MOUNT,
                "runner_profile_id": "spine",
            },
        }

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    request = {
        "json": {"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        "headers": {"Authorization": "Bearer test-human"},
    }
    first = client.post("/api/mcp/gateway/approvals/execute", **request)
    assert first.status_code == 200, first.text
    assert first.json() == {"status": "uncertain"}
    first_mints = len(kms.sign_calls)

    monkeypatch.setattr(
        mcp_authority,
        "verify_subscription_mount",
        lambda *_args: (_ for _ in ()).throw(mcp_authority.McpMountDenied("not owned")),
    )
    monkeypatch.setattr(mcp_gateway, "_emit_authority_denied", denied_reasons.append)
    second = client.post("/api/mcp/gateway/approvals/execute", **request)

    assert second.status_code == 403, second.text
    assert denied_reasons == ["mount_denied"]
    assert "not owned" not in second.text
    assert calls == ["review", "execute", "review"]
    assert len(kms.sign_calls) == first_mints


@pytest.mark.parametrize(
    "review_identity",
    [
        {
            "tenant_id": TENANT,
            "subject_id": OTHER_SUBJECT,
            "session_id": "session-other",
            "authority_turn_id": TURN,
            "subscription_mount_id": MOUNT,
            "runner_profile_id": "spine",
        },
        None,
    ],
    ids=["cross-subject", "missing-binding"],
)
def test_human_execution_fails_before_broker_call_for_unowned_binding(
    authority, monkeypatch, review_identity
):
    client, _authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    calls: list[str] = []

    def approval_call(path, _payload):
        calls.append(path)
        assert path == "review"
        if review_identity is None:
            return {"status": "pending"}
        return {"status": "pending", "identity": review_identity}

    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    response = client.post(
        "/api/mcp/gateway/approvals/execute",
        json={"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == 409
    assert calls == ["review"]
    assert kms.sign_calls == []


def test_human_execution_rechecks_mount_before_mint_or_execute(authority, monkeypatch):
    client, authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True
    )
    calls: list[str] = []
    monkeypatch.setattr(
        mcp_gateway,
        "_harness_approval_call",
        lambda path, _payload: calls.append(path) or {
            "status": "pending",
            "identity": {
                "tenant_id": TENANT,
                "subject_id": SAFE_SUBJECT,
                "session_id": authority_session_id,
                "authority_turn_id": TURN,
                "subscription_mount_id": MOUNT,
                "runner_profile_id": "spine",
            },
        },
    )
    monkeypatch.setattr(
        mcp_authority,
        "verify_subscription_mount",
        lambda *_args: (_ for _ in ()).throw(mcp_authority.McpMountDenied()),
    )

    response = client.post(
        "/api/mcp/gateway/approvals/execute",
        json={"approval_id": "approval_12345678", "argument_digest": "a" * 64},
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == 403
    assert calls == ["review"]
    assert kms.sign_calls == []


@pytest.mark.parametrize(
    "context,change,status",
    [
        (deps.TenantContext(TENANT, subject=SUBJECT), {}, 401),
        (
            deps.TenantContext(
                TENANT, subject=SUBJECT, backedge=True, authority_resolved=True
            ),
            {},
            401,
        ),
        (
            deps.TenantContext(
                TENANT, subject=OTHER_SUBJECT, authority_resolved=True
            ),
            {},
            409,
        ),
        (
            deps.TenantContext(TENANT, subject=SUBJECT, authority_resolved=True),
            {"argument_digest": "A" * 64},
            422,
        ),
        (
            deps.TenantContext(TENANT, subject=SUBJECT, authority_resolved=True),
            {"approval_id": "short"},
            422,
        ),
    ],
)
def test_human_exchange_rejects_unbound_or_inexact_authority(
    authority, context, change, status
):
    client, authority_session_id, kms = authority
    client.app.dependency_overrides[deps.require_tenant] = lambda: context
    body = {
        **attachment_body(authority_session_id),
        "approval_id": "approval_12345678",
        "argument_digest": "a" * 64,
        **change,
    }

    response = client.post(
        "/api/mcp/gateway/approvals/token",
        json=body,
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == status, response.text
    assert kms.sign_calls == []


def test_human_exchange_rechecks_mount_ownership(authority, monkeypatch):
    client, authority_session_id, kms = authority
    context = deps.TenantContext(
        TENANT, subject=SUBJECT, authority_resolved=True
    )
    client.app.dependency_overrides[deps.require_tenant] = lambda: context
    monkeypatch.setattr(
        mcp_authority,
        "verify_subscription_mount",
        lambda *_args: (_ for _ in ()).throw(mcp_authority.McpMountDenied()),
    )
    body = {
        **attachment_body(authority_session_id),
        "approval_id": "approval_12345678",
        "argument_digest": "a" * 64,
    }

    response = client.post(
        "/api/mcp/gateway/approvals/token",
        json=body,
        headers={"Authorization": "Bearer test-human"},
    )

    assert response.status_code == 403
    assert kms.sign_calls == []


def test_jwks_route_publishes_only_public_key_material(authority):
    client, _authority_session_id, _kms = authority
    response = client.get("/api/mcp/gateway/.well-known/jwks.json")

    assert response.status_code == 200
    body = response.json()
    assert len(body["keys"]) == 1
    assert body["keys"][0]["kid"] == RESOLVED_KEY
    assert set(body["keys"][0]) == {"kty", "use", "alg", "kid", "n", "e"}
    assert "private" not in json.dumps(body).lower()


def test_token_body_limit_runs_before_fastapi_parsing(authority):
    client, authority_session_id, kms = authority
    oversized = json.dumps({
        **attachment_body(authority_session_id),
        "padding": "x" * (mcp_gateway._TOKEN_BODY_MAX_BYTES + 1),
    })

    unauthenticated = client.post(
        "/internal/mcp/gateway/attachment",
        content=oversized,
        headers={"Content-Type": "application/json", "X-Tenant-Id": TENANT},
    )
    authenticated = client.post(
        "/internal/mcp/gateway/attachment",
        content=oversized,
        headers={
            "Content-Type": "application/json",
            "X-Tenant-Id": TENANT,
            "X-Dispatch-Secret": "dispatch-secret",
        },
    )
    missing_human = client.post(
        "/api/mcp/gateway/approvals/token",
        content=oversized,
        headers={"Content-Type": "application/json"},
    )

    assert unauthenticated.status_code == 401
    assert authenticated.status_code == 413
    assert missing_human.status_code == 401
    assert kms.sign_calls == []


def test_minted_subject_id_satisfies_the_vendored_id_contract(authority):
    """auth0 subjects carry a pipe; the vendored tenant-services ID contract
    is [A-Za-z0-9][A-Za-z0-9._:-]{0,255} (harness parseAttachment). The raw
    subject leaking into the minted identity killed every authority-carrying
    stage on staging (standard_services_resolver_setup_failed:
    standard_services_exchange_invalid:subject_id, observed 2026-08-26)."""
    import re as _re

    client, authority_session_id, kms = authority
    response = client.post(
        "/internal/mcp/gateway/attachment",
        json=attachment_body(authority_session_id),
        headers={"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    claims = decode(body["bearer_token"], kms.public, "urn:leaf:tenant-mcp-broker")
    contract = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
    assert contract.fullmatch(body["identity"]["subject_id"])
    assert contract.fullmatch(claims["subject_id"])
    assert "|" not in body["identity"]["subject_id"]


def worker_build(authority_session_id, tmp_path, monkeypatch, *, branch=False, mismatch=False,
                 panel=False, end_before_claim=False, key="revise-a"):
    """One worker-leased direct revision or confirmed Branch create, admitted by the still-open TURN.

    Returns (service, claimed change, session scope); mutating the scope moves
    the session out of its project."""
    scope = {"org_id": TENANT, "project_id": "proj-1"}
    stored_session = session_store.get_session

    def project_session(session_id):
        row = stored_session(session_id)
        return None if row is None else {**row, **scope}

    monkeypatch.setenv("LEAF_SESSION_ANNEX_STORE", "legacy")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setattr(session_policy, "DB_PATH", tmp_path / "policies.db")
    monkeypatch.setattr(session_policy, "_conn", None)
    monkeypatch.setattr(session_store, "get_session", project_session)
    monkeypatch.setattr(
        platform_link, "require_project_session_access", lambda session, *_, **__: session
    )
    monkeypatch.setattr(
        customization_service, "_binding",
        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True),
    )
    monkeypatch.setattr(
        customization_service.entitlements, "entitlements_for",
        lambda *_, **__: {"build": True},
    )
    service = customization_service.CustomizationService(
        SQLiteCustomizationStore(tmp_path / "customization.db")
    )
    monkeypatch.setattr(
        service, "_authority", lambda: SimpleNamespace(authorize_stage=lambda **_: None)
    )
    monkeypatch.setattr(
        customization_service.CustomizationService, "configured", lambda: service
    )

    session_policy.set_policy(authority_session_id, TENANT, "confirm_all" if branch and not panel else "studio_direct")
    description = "Change that tool so the label text height is 3 instead of 1.5"
    started = {"text": description}
    if panel:
        started = {"stage_authority": True}
    elif branch:
        description = "Build a rectangle tool"
        session_store.create_approval(
            "confirm-a", authority_session_id, TENANT, "proposal", None, None, None,
            None, "author_tool", {"target": "branch", "description":
                                 "Build another tool" if mismatch else description}, 300,
        )
        session_store.decide_approval("confirm-a", True, by=SUBJECT)
        session_store.consume_approval("confirm-a", authority_session_id, TENANT, decided_by=SUBJECT)
        started = {"confirm": {"confirmation_id": "confirm-a", "approved": True}}
    session_store.append_event(authority_session_id, TURN, "turn_started", started)
    return service, claim_build(service, authority_session_id, description, branch, key,
                                panel=panel, end_before_claim=end_before_claim), scope


def claim_build(service, authority_session_id, description, branch, key, *, panel=False,
                end_before_claim=False):
    change, _created = service.store.reserve_stage(
        tenant_id=TENANT, idempotency_key=key, base_commit="a" * 40,
        desired_platform_release="release-a", workspace_contract_digest="d" * 64,
        author_subject=SUBJECT, change_kind="create" if branch else "revise",
        tool_target="branch" if branch else None,
        target_tool_name=None if branch else "module-count-per-array", request_description=description,
        request_fingerprint=customization_service._stage_request_fingerprint(
            description, "branch" if branch else None
        ),
        authority_session_id=authority_session_id, authority_turn_id=TURN,
    )
    queued = service.store.transition(
        tenant_id=TENANT, change_set_id=change.change_set_id,
        next_state=ChangeState.STAGING, expected_version=change.version,
        idempotency_key=f"stage:{key}", expected_state=ChangeState.CREATED,
    )
    # An unclaimed (synchronous) stage keeps its live-turn path.
    assert build_stage_authority.eligible(queued) is False
    if panel and branch:
        import customization_stage_grants
        assert customization_stage_grants.issue(service, queued)
        end_origin_turn(authority_session_id, "timeout")
    elif end_before_claim:
        end_origin_turn(authority_session_id)
    claimed = service.store.claim_stage(owner="worker-1", lease_seconds=600)
    assert claimed.change_set_id == change.change_set_id
    assert claimed.plan_confirmation_id is None
    return claimed


def end_origin_turn(authority_session_id, stop_reason="end_turn"):
    session_store.append_event(
        authority_session_id, TURN, "turn_complete", {"stop_reason": stop_reason}
    )
    session_store.end_turn(authority_session_id, TURN)


def exchange_author_attachment(client, authority_session_id, authority_turn_id):
    return client.post(
        "/internal/mcp/gateway/attachment",
        json={
            "session_id": authority_session_id,
            "authority_session_id": authority_session_id,
            "authority_turn_id": authority_turn_id,
            "subscription_mount_id": MOUNT,
            "runner_profile_id": "author",
        },
        headers={"X-Tenant-Id": TENANT, "X-Dispatch-Secret": "dispatch-secret"},
    )


@pytest.mark.parametrize("branch,early", [(False, False), (True, False), (True, True)])
def test_internal_exchange_accepts_worker_build_authority_after_turn_end(
    authority, tmp_path, monkeypatch, branch, early
):
    client, authority_session_id, kms = authority
    service, claimed, _scope = worker_build(
        authority_session_id, tmp_path, monkeypatch, branch=branch, end_before_claim=early
    )
    if not branch:
        end_origin_turn(authority_session_id)
    bsa_id = f"bsa.{claimed.change_set_id}.{claimed.stage_attempt}"
    posts = []

    def post(url, *, headers, json, timeout):
        posts.append((url, headers, json))
        return SimpleNamespace(
            status_code=200, raise_for_status=lambda: None, json=lambda: {}
        )

    monkeypatch.setattr(
        customization_service, "_harness_config",
        lambda: ("http://harness.invalid", "secret"),
    )
    monkeypatch.setattr("requests.post", post)
    service.dispatch_stage(claimed)
    [(url, headers, sent)] = posts
    assert url == "http://harness.invalid/author/stage"
    assert headers["X-Authority-Session-Id"] == authority_session_id
    assert headers["X-Authority-Turn-Id"] == bsa_id
    assert "X-Author-Services" not in headers
    if branch:
        assert sent["target"] == "branch"
        if not early:
            end_origin_turn(authority_session_id)
    else:
        assert sent["targetToolName"] == "module-count-per-array"

    borrowed = exchange_author_attachment(client, authority_session_id, TURN)
    assert borrowed.status_code == 409
    assert borrowed.json()["detail"] == "the named tenant session and turn are not active"
    assert kms.sign_calls == []
    response = exchange_author_attachment(client, authority_session_id, bsa_id)
    assert response.status_code == 200, response.text
    claims = decode(
        response.json()["bearer_token"], kms.public, "urn:leaf:tenant-mcp-broker"
    )
    assert claims["tenant_id"] == TENANT
    assert claims["session_id"] == authority_session_id
    assert claims["authority_turn_id"] == bsa_id
    assert claims["runner_profile_id"] == "author"
    assert claims["subject_id"] == SAFE_SUBJECT


@pytest.mark.parametrize("branch", [False, True])
def test_panel_worker_keeps_live_or_grant_authority(authority, tmp_path, monkeypatch, branch):
    _, sid, _ = authority
    monkeypatch.setenv("LEAF_STAGE_GRANT_TTL_S", "600")
    service, claimed, _ = worker_build(sid, tmp_path, monkeypatch, branch=branch, panel=True)
    sent = []

    def post(url, *, headers, json, timeout):
        sent.append(headers)
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {})

    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", "secret"))
    monkeypatch.setattr("requests.post", post)
    service.dispatch_stage(claimed)
    [headers] = sent
    if branch:
        assert headers["X-Author-Services"] == "none"
        assert "X-Authority-Turn-Id" not in headers
        assert service.store.get_stage_grant(TENANT, claimed.change_set_id)["dispatches"] == 1
    else:
        assert headers["X-Authority-Turn-Id"] == TURN


def test_confirmation_binds_only_first_change_set(authority, tmp_path, monkeypatch):
    _, sid, _ = authority
    service, first, _ = worker_build(sid, tmp_path, monkeypatch, branch=True)
    second = claim_build(service, sid, first.request_description, True, "second")
    with pytest.raises(build_stage_authority.BuildAuthorityDenied):
        build_stage_authority.resolve(TENANT, sid, build_stage_authority.authority_id_for(second))
    for _ in range(2):
        assert build_stage_authority.mint(service, first) == build_stage_authority.authority_id_for(first)
    assert build_stage_authority.mint(service, second) is None


@pytest.mark.parametrize("scenario", ["description", "decided_by", "consumed", "session_id",
                                      "tenant_id", "target_tool_name", "db"])
def test_branch_build_authority_mismatch_never_borrows_active_turn(authority, tmp_path, monkeypatch, scenario):
    _, sid, _ = authority
    service, claimed, _ = worker_build(sid, tmp_path, monkeypatch, branch=True, mismatch=scenario == "description")
    row = session_store.get_approval("confirm-a")
    if scenario == "db":
        import sqlite3

        def unavailable(cid):
            raise sqlite3.OperationalError("busy")

        monkeypatch.setattr(session_store, "get_approval", unavailable)
    elif scenario != "description":
        if scenario == "target_tool_name":
            row["payload"][scenario] = "different-tool"
        else:
            row[scenario] = False if scenario == "consumed" else "other"
        monkeypatch.setattr(session_store, "get_approval", lambda cid: row)
    assert deps.active_stage_author_subject(TENANT, sid, TURN) == SUBJECT
    monkeypatch.setattr("requests.post", lambda *a, **kw: pytest.fail("harness called"))
    with pytest.raises(customization_service.CustomizationServiceError) as refused:
        service.dispatch_stage(claimed)
    assert refused.value.status_code == (503 if scenario == "db" else 409)
    assert refused.value.code == ("stage_grant_unavailable" if scenario == "db" else "stage_authority_invalid")
    assert refused.value.harness_not_called is True
    assert "not started" in customization_service.CUSTOMIZATION_ERROR_MESSAGES[refused.value.code]


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ("policy-tightened", "not_a_plan_build"),
        ("standalone-session", "not_a_plan_build"),
        ("turn-cancelled", "origin_turn_not_clean"),
        ("tampered-request", "request_fingerprint_mismatch"),
        ("half-populated-plan", "not_a_plan_build"),
        ("no-worker-lease", "lease_not_held"),
    ],
)
def test_internal_exchange_rejects_studio_direct_build_authority_fail_closed(
    authority, tmp_path, monkeypatch, scenario, code
):
    client, authority_session_id, kms = authority
    service, claimed, scope = worker_build(
        authority_session_id, tmp_path, monkeypatch
    )
    bsa_id = build_stage_authority.authority_id_for(claimed)
    # The same id resolves until the one boundary under test is broken.
    assert build_stage_authority.resolve(
        TENANT, authority_session_id, bsa_id
    ) == (SUBJECT, "hosted_pro")

    columns = {
        "tampered-request": ("request_fingerprint", "0" * 64),
        "half-populated-plan": ("plan_confirmation_id", "conf-1"),
        "no-worker-lease": ("stage_lease_owner", None),
    }
    if scenario == "policy-tightened":
        session_policy.set_policy(authority_session_id, TENANT, "confirm_all")
    elif scenario == "standalone-session":
        scope.update(org_id=None, project_id=None)
    elif scenario in columns:
        column, value = columns[scenario]
        with service.store._transaction() as conn:
            conn.execute(
                f"UPDATE customization_change_sets SET {column} = ?"
                " WHERE change_set_id = ?",
                (value, claimed.change_set_id),
            )
    end_origin_turn(
        authority_session_id,
        "cancelled" if scenario == "turn-cancelled" else "end_turn",
    )

    if scenario in ("policy-tightened", "no-worker-lease"):
        assert build_stage_authority.eligible(service.store.get_change_set(
            tenant_id=TENANT, change_set_id=claimed.change_set_id
        )) is False
    with pytest.raises(build_stage_authority.BuildAuthorityDenied) as refused:
        build_stage_authority.resolve(TENANT, authority_session_id, bsa_id)
    assert refused.value.code == code
    assert build_stage_authority.mint(service, claimed) is None

    response = exchange_author_attachment(client, authority_session_id, bsa_id)
    assert response.status_code == 409, response.text
    assert kms.sign_calls == []



def test_sync_stage_owns_its_row_so_no_second_author_job_runs_or_rides_free(tmp_path, monkeypatch):
    """2026-12-11 studio-staging: one chat request started two author jobs for one
    change set (the live-turn stage, then the stage worker ~1 s later on the same
    unleased STAGING row); the duplicate's lease-held failure failed the build.
    A synchronous reservation enters STAGING already leased in one write (the
    worker can never claim it in between), a second caller is refused at $0 and
    starts nothing (never a free attach to work someone else is charged for),
    and an abandoned sync lease fails instead of re-authoring off-budget."""
    import customization_stage_worker
    from customization_store import SYNC_STAGE_ABANDONED, SYNC_STAGE_OWNER_PREFIX

    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    posts = []
    monkeypatch.setattr("requests.post", lambda *a, **k: posts.append(a) or None)
    service = customization_service.CustomizationService(
        SQLiteCustomizationStore(tmp_path / "customization.db"))

    def reserve(key):
        change, _created = service.store.reserve_stage(
            tenant_id=TENANT, idempotency_key=key, base_commit="a" * 40,
            desired_platform_release="release-a", workspace_contract_digest="d" * 64,
            author_subject=SUBJECT, change_kind="create", target_tool_name=None,
            tool_target="branch", request_description="a rectangle tool", request_fingerprint="f" * 64,
            authority_session_id="sess-a", authority_turn_id=TURN,
        )
        return change

    change = reserve("sync-a")
    assert customization_stage_worker.run_once("worker-1", service=service) is False
    first = service._claim_sync_stage(
        change, f"{SYNC_STAGE_OWNER_PREFIX}first", reserve="stage:sync-a")
    assert first.state is ChangeState.STAGING and first.stage_attempt == 1
    assert first.stage_lease_owner == f"{SYNC_STAGE_OWNER_PREFIX}first"
    # A sync lease is never worker build authority: the live turn backs it.
    assert build_stage_authority.eligible(first) is False
    with monkeypatch.context() as sync:
        sync.setattr(deps, "active_stage_author_subject", lambda *_: SUBJECT)
        sync.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", "secret"))
        sync.setattr("requests.post", lambda url, **kw: posts.append(kw["headers"]) or SimpleNamespace(
            status_code=200, raise_for_status=lambda: None, json=lambda: {},
        ))
        service.dispatch_stage(first)
        assert posts.pop()["X-Authority-Turn-Id"] == TURN
    assert customization_stage_worker.run_once("worker-1", service=service) is False
    assert service._claim_sync_stage(first, f"{SYNC_STAGE_OWNER_PREFIX}second") is None

    # A replay that finds the worker already authoring the row is refused as busy
    # before the harness and quota: $0 because it caused no work, and the worker
    # job is never handed to it as a free result.
    queued = reserve("queued-b")
    service.store.transition(
        tenant_id=TENANT, change_set_id=queued.change_set_id,
        next_state=ChangeState.STAGING, expected_version=queued.version,
        idempotency_key="stage:queued-b", expected_state=ChangeState.CREATED,
    )
    worker = service.store.claim_stage(owner="worker-2", lease_seconds=600)
    assert worker.change_set_id == queued.change_set_id
    assert service._claim_sync_stage(worker, f"{SYNC_STAGE_OWNER_PREFIX}late") is None
    refusal = service._stage_in_progress(worker)
    assert (refusal.code, refusal.harness_not_called, refusal.author_cost_usd) == (
        "customization_stage_in_progress", True, 0.0)
    service.store.fail_stage_claim(tenant_id=TENANT, change_set_id=queued.change_set_id,
                                   owner="worker-2", reason_code="test_done", retryable=False)

    with service.store._transaction() as conn:
        conn.execute("UPDATE customization_change_sets SET stage_lease_expires_at = 1"
                     " WHERE change_set_id = ?", (change.change_set_id,))
    # A replay of the same request after the sync lease expired never takes the
    # row over (the dead caller's model work may have run): refused at $0.
    assert service._claim_sync_stage(change, f"{SYNC_STAGE_OWNER_PREFIX}replay") is None
    previous = service._stage_in_progress(change)
    assert (previous.code, previous.harness_not_called, previous.author_cost_usd) == (
        "customization_stage_previous_attempt", True, 0.0)
    # A worker that fails (or restarts) while ending an abandoned sync row rolls
    # the whole claim back; the row stays sync-owned, and even with the reaper
    # skipped no claim ever selects it, so nothing is dispatched off-budget.
    store_type = type(service.store)
    reaper = store_type._fail_abandoned_sync_stages

    def broken(self, conn, now_ms):
        raise RuntimeError("database blip")

    monkeypatch.setattr(store_type, "_fail_abandoned_sync_stages", broken)
    with pytest.raises(RuntimeError):
        customization_stage_worker.run_once("worker-1", service=service)
    monkeypatch.setattr(store_type, "_fail_abandoned_sync_stages", lambda self, conn, now_ms: None)
    assert service.store.claim_stage(owner="worker-3", lease_seconds=30) is None
    assert customization_stage_worker.run_once("worker-3", service=service) is False
    kept = service.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    assert kept.state is ChangeState.STAGING
    assert kept.stage_lease_owner == f"{SYNC_STAGE_OWNER_PREFIX}first"
    monkeypatch.setattr(store_type, "_fail_abandoned_sync_stages", reaper)
    assert customization_stage_worker.run_once("worker-1", service=service) is False
    failed = service.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    assert failed.state is ChangeState.FAILED
    assert failed.stage_error_code == SYNC_STAGE_ABANDONED
    assert posts == []

    # A misconfigured harness refuses before this call takes the row: no lease
    # is left behind, so a retry after the fix is not told "already running".
    from decimal import Decimal

    monkeypatch.delenv("LEAF_AUTHOR_HARNESS_URL", raising=False)
    monkeypatch.setattr(customization_service.customization_flags, "plan_mode_enabled", lambda *_: False)
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    monkeypatch.setattr(customization_service.entitlements, "resolve_tier", lambda *_: "hosted_pro")
    monkeypatch.setattr(customization_service.entitlements, "resolve_roles", lambda *_: ((), False))
    monkeypatch.setattr(customization_service.entitlements, "entitlements_for",
                        lambda *_, **__: {"build": True})
    monkeypatch.setattr(service, "_authority", lambda: SimpleNamespace(authorize_stage=lambda **_: None))
    monkeypatch.setattr(service, "_release", lambda: SimpleNamespace(
        release_id="release-a", workspace_contract_sha256="d" * 64))
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_a, **_k: ("a" * 40, None))
    with pytest.raises(customization_service.CustomizationServiceError) as unconfigured:
        service.stage(tenant=deps.TenantContext(TENANT, subject=SUBJECT), description="a box tool",
                      mode="build", idempotency_key="cfg-c", budget_usd=Decimal("0.25"))
    assert unconfigured.value.code == "customization_harness_unavailable"
    with service.store._transaction() as conn:
        leased = conn.execute("SELECT COUNT(*) AS n FROM customization_change_sets "
                              "WHERE stage_lease_owner IS NOT NULL").fetchone()["n"]
    assert leased == 0 and posts == []


@pytest.mark.parametrize("profile", ["spine", "author"])
def test_chat_claims_only_connected_tenant_integrations(authority, monkeypatch, profile):
    monkeypatch.delenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    _, session, kms = authority
    request = mcp_gateway.AttachmentExchangeRequest(**dict(attachment_body(session), runner_profile_id=profile))

    def claims():
        issued = mcp_gateway._mint_attachment(
            tenant_id=TENANT, subject_id=SUBJECT, tier="hosted_starter", request=request, direction="internal",
        )
        return decode(issued["bearer_token"], kms.public, "urn:leaf:tenant-mcp-broker")

    row = dict(org_id=TENANT, state="connected", slug="erp", label="private")
    monkeypatch.setattr(mcp_gateway.integrations, "connected_rows", lambda org, **kwargs: [
        row, row, dict(row, slug="bad--slug"), dict(row, slug="vm-ssh"),
        dict(row, slug="other", org_id="tenant-b"), dict(row, state="error", slug="offline"),
    ])
    result = claims()
    assert result["allowed_services"] == [*mcp_authority.PUBLIC_SERVICES, "int-erp"]
    assert "external_write" not in result["allowed_effects"]

    def unavailable(org, **kwargs):
        raise RuntimeError("private")

    monkeypatch.setattr(mcp_gateway.integrations, "connected_rows", unavailable)
    assert claims()["allowed_services"] == list(mcp_authority.PUBLIC_SERVICES)


def test_chat_review_binds_actor_effect_and_exact_broker_arguments(authority, monkeypatch):
    monkeypatch.delenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    from routers import workspace_integrations_plugin as plugin

    client, session, kms = authority
    ex = mcp_gateway.integrations
    client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True,
    )
    identity = dict(tenant_id=TENANT, subject_id=SAFE_SUBJECT, session_id=session,
                    authority_turn_id=TURN, subscription_mount_id=MOUNT, runner_profile_id="spine")
    call = dict(service_id="int-erp", tool_id="3d-bom", arguments={"quantity": 12})
    digest = ex.argument_digest(dict(call, identity=list(identity.values()), effect="external_write"))
    ref = dict(approval_id="approval_12345678", argument_digest=digest)
    binding = dict(service_id="int-erp", tool_id="3d-bom", expires_at=int(time.time()) + 90)
    frozen = dict(call, **ref, expires_at=binding["expires_at"], private="never reflected")
    reviewed = dict(identity=identity, status="pending", integration=binding)
    executions = []
    policy = dict(effect="external_write")

    def host(path, payload):
        if path == "review":
            assert payload == dict(ref, tenant_id=TENANT, subject_id=SAFE_SUBJECT)
            return reviewed
        executions.append(path)
        reviewed.update(status="completed", receipt_id="b" * 64)
        return reviewed

    async def broker(method, path, token):
        assert (method, path) == ("GET", "/approvals/" + ref["approval_id"])
        assert decode(token, kms.public, "urn:leaf:tenant-mcp-approval")["argument_digest"] == ref["argument_digest"]
        return frozen

    monkeypatch.setattr(plugin, "_broker_http", broker)
    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", host)
    monkeypatch.setattr(ex, "resolve_integration", lambda org, slug, **kwargs: {"label": "ERP"})
    monkeypatch.setattr(ex, "resolve_tool", lambda row, tool: policy)
    monkeypatch.setattr(ex, "connected_rows", lambda org, **kwargs: [dict(org_id=org, slug="erp", state="connected")])

    def project():
        return mcp_gateway.chat_approval_event(ref, TENANT, SUBJECT, session, TURN)

    assert project() == dict(ref, **policy, expires_at=binding["expires_at"], tool_id="3d-bom",
                             integration={"slug": "erp", "label": "ERP"}, arguments={"quantity": 12})
    for key in identity:
        original = identity[key]
        identity[key] = "another"
        assert project() is None
        identity[key] = original
    frozen["arguments"] = {"quantity": 13}
    assert project() is None
    frozen["arguments"] = {"nested": [{"Authorization": "private"}]}
    # Even a valid digest cannot authorize displaying sensitive fields.
    ref["argument_digest"] = frozen["argument_digest"] = ex.argument_digest(dict(
        call, arguments=frozen["arguments"], identity=list(identity.values()), effect="external_write",
    ))
    assert project() is None
    frozen["arguments"] = call["arguments"]
    ref["argument_digest"] = frozen["argument_digest"] = digest
    policy["effect"] = "external_read"
    route = "/api/mcp/gateway/approvals/execute"
    assert client.post(route, json=ref, headers={"Authorization": "Bearer test-human"}).status_code == 409
    assert not executions
    policy["effect"] = "external_write"
    for _ in range(2):
        assert client.post(route, json=ref, headers={"Authorization": "Bearer test-human"}).json() == {"status": "completed", "receipt_id": "b" * 64}
    assert executions == ["execute"]


def test_live_turn_author_returns_at_once_then_collects_and_releases_on_failure(tmp_path, monkeypatch):
    """2026-12-16 staging: the harness back-edge held POST /api/author open for a
    ~140 s author job, the edge proxy cut it at ~125 s (524) and the model's
    retries were refused as customization_stage_previous_attempt while it ran.
    The live-turn path answers at once, the same request collects the exact
    receipt and spend once, a running job is never started twice, a failed job
    releases its row for the next attempt, and an abandoned sync lease is freed
    by the next attempt instead of waiting for the worker's reaper."""
    import threading
    from decimal import Decimal
    from customization_store import SYNC_STAGE_ABANDONED

    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.delenv("LEAF_TENANT_MCP_BROKER_URL", raising=False)
    service = customization_service.CustomizationService(
        SQLiteCustomizationStore(tmp_path / "customization.db"))
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", "secret"))
    monkeypatch.setattr(customization_service.customization_flags, "plan_mode_enabled", lambda *_: False)
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    monkeypatch.setattr(customization_service.entitlements, "resolve_tier", lambda *_: "hosted_pro")
    monkeypatch.setattr(customization_service.entitlements, "resolve_roles", lambda *_: ((), False))
    monkeypatch.setattr(customization_service.entitlements, "entitlements_for",
                        lambda *_, **__: {"build": True})
    monkeypatch.setattr(customization_service.author_quota, "enforce", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_authority", lambda: SimpleNamespace(authorize_stage=lambda **_: None))
    monkeypatch.setattr(service, "_release", lambda: SimpleNamespace(
        release_id="release-a", workspace_contract_sha256="d" * 64))
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_a, **_k: ("a" * 40, None))
    gate, calls = threading.Event(), []

    def harness_stage(tenant_id, description, change, **kwargs):
        calls.append(change.change_set_id)
        assert gate.wait(5)
        if description == "a failing tool":
            failed = customization_service.CustomizationServiceError("customization_author_job_failed", 502)
            failed.author_cost_usd = 0.07
            raise failed
        return {"author_cost_usd": 0.12}

    monkeypatch.setattr(service, "_harness_stage", harness_stage)
    monkeypatch.setattr(service, "_reconcile_staging", lambda change, body, author_cost_usd=None: {
        "receipt": {"change_set_id": change.change_set_id}, "author_cost_usd": author_cost_usd})
    tenant = deps.TenantContext(TENANT, subject=SUBJECT)

    def call(key, description="a box tool", **extra):
        return service.stage(tenant=tenant, description=description, mode="build", idempotency_key=key,
                             authority_session_id="sess-a", authority_turn_id=TURN,
                             budget_usd=Decimal("0.25"), live_turn_async=True, **extra)

    def settle(key):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            entry = customization_service._LIVE_TURN_STAGES._entries.get(
                (TENANT, key, "sess-a", TURN))
            if entry is None or entry["done"]:
                return
            time.sleep(0.01)
        raise AssertionError("live-turn job did not finish")

    started = time.monotonic()
    first = call("live-a")
    assert time.monotonic() - started < 2
    assert (first["contract"], first["status"], first.get("live_turn_async")) == (
        "leaf.customization-stage-job.v1", "running", True)
    assert first["poll_url"] == f"/api/author/stages/{first['change_set_id']}"
    # The model's retry of the same request waits on the running job; it never starts another.
    again = call("live-a", poll_change_set_id=first["change_set_id"])
    assert again["status"] == "running" and again.get("live_turn_async") is True
    # A poll miss on another replica while still STAGING also carries live_turn_async=True.
    held_entry = customization_service._LIVE_TURN_STAGES._entries.pop((TENANT, "live-a", "sess-a", TURN))
    try:
        replica_poll = call("live-a", poll_change_set_id=first["change_set_id"])
        assert replica_poll["status"] == "running" and replica_poll.get("live_turn_async") is True
    finally:
        customization_service._LIVE_TURN_STAGES._entries[(TENANT, "live-a", "sess-a", TURN)] = held_entry
    gate.set()
    settle("live-a")
    done = call("live-a", poll_change_set_id=first["change_set_id"])
    assert done["author_cost_usd"] == 0.12 and calls == [first["change_set_id"]]

    failing = call("live-b", description="a failing tool")
    settle("live-b")
    with pytest.raises(customization_service.CustomizationServiceError) as failure:
        call("live-b", description="a failing tool", poll_change_set_id=failing["change_set_id"])
    assert (failure.value.code, failure.value.author_cost_usd) == ("customization_author_job_failed", 0.07)
    row = service.store.get_change_set(tenant_id=TENANT, change_set_id=failing["change_set_id"])
    assert row.state is ChangeState.FAILED and row.stage_lease_owner is None
    retried = call("live-b", description="a failing tool")
    assert retried["status"] == "running" and retried["change_set_id"] != failing["change_set_id"]
    settle("live-b")

    # Another replica's poll reads the durable row only: no work, no invented spend.
    customization_service._LIVE_TURN_STAGES.forget((TENANT, "live-b", "sess-a", TURN))
    with pytest.raises(customization_service.CustomizationServiceError) as missed:
        call("live-b", description="a failing tool", poll_change_set_id=retried["change_set_id"])
    assert missed.value.code == "customization_author_job_failed"
    assert getattr(missed.value, "author_cost_usd", None) is None
    assert len(calls) == 3

    # An abandoned sync lease (dead caller) is freed by the next attempt, not refused for minutes.
    gate.clear()
    stuck = call("live-c")
    customization_service._LIVE_TURN_STAGES.forget((TENANT, "live-c", "sess-a", TURN))
    with service.store._transaction() as conn:
        conn.execute("UPDATE customization_change_sets SET stage_lease_expires_at = 1"
                     " WHERE change_set_id = ?", (stuck["change_set_id"],))
    with pytest.raises(customization_service.CustomizationServiceError) as released:
        call("live-c")
    assert (released.value.code, released.value.retry_now, released.value.author_cost_usd) == (
        "customization_stage_previous_attempt", True, 0.0)
    abandoned = service.store.get_change_set(tenant_id=TENANT, change_set_id=stuck["change_set_id"])
    assert abandoned.state is ChangeState.FAILED and abandoned.stage_error_code == SYNC_STAGE_ABANDONED
    gate.set()
    assert call("live-c")["change_set_id"] != stuck["change_set_id"]
    settle("live-c")


def test_post_author_free_grant_server_budget_uses_live_turn_async_and_unbudgeted_omits_flag(tmp_path, monkeypatch):
    """Studio Lite free-credit turns send budget_usd=None with X-Author-Async: 1.
    _free_grant_author_gate supplies the server-side budget, so POST /api/author
    must return 202 with live_turn_async=True and settle on poll. An unbudgeted
    enqueue_stage 202 must omit live_turn_async so the client does not poll it."""
    import threading
    from decimal import Decimal
    from fastapi.responses import JSONResponse
    from routers import author as author_router

    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.delenv("LEAF_TENANT_MCP_BROKER_URL", raising=False)
    service = customization_service.CustomizationService(
        SQLiteCustomizationStore(tmp_path / "customization.db"))
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", "secret"))
    monkeypatch.setattr(customization_service.customization_flags, "plan_mode_enabled", lambda *_: False)
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    monkeypatch.setattr(customization_service.entitlements, "resolve_tier", lambda *_: "hosted_pro")
    monkeypatch.setattr(customization_service.entitlements, "resolve_roles", lambda *_: ((), False))
    monkeypatch.setattr(customization_service.entitlements, "entitlements_for",
                        lambda *_, **__: {"build": True})
    monkeypatch.setattr(customization_service.author_quota, "enforce", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_authority", lambda: SimpleNamespace(authorize_stage=lambda **_: None))
    monkeypatch.setattr(service, "_release", lambda: SimpleNamespace(
        release_id="release-a", workspace_contract_sha256="d" * 64))
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_a, **_k: ("a" * 40, None))
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(deps, "stage_author_identity", lambda t, _s, _u: t)
    monkeypatch.setattr(author_router.turn_runner, "turn_plan_choice", lambda *_a, **_k: None)
    monkeypatch.setattr(author_router.turn_runner, "turn_budget", lambda *_a, **_k: None)
    monkeypatch.setattr(author_router.turn_runner, "active_turn_route_kind", lambda *_a, **_k: None)
    monkeypatch.setattr(author_router.turn_runner, "active_turn_credential_grant", lambda *_a, **_k: None)
    monkeypatch.setattr(author_router.agent_gate, "author_plan_mode", lambda *_a, **_k: False)
    monkeypatch.setattr(author_router.CustomizationService, "configured", classmethod(lambda cls: service))

    gate = threading.Event()
    monkeypatch.setattr(service, "_harness_stage", lambda *_a, **_k: (gate.wait(5), {"author_cost_usd": 0.08})[1])
    monkeypatch.setattr(service, "_reconcile_staging", lambda change, body, author_cost_usd=None: {
        "receipt": {"change_set_id": change.change_set_id}, "author_cost_usd": author_cost_usd})

    tenant = deps.TenantContext(TENANT, subject=SUBJECT)
    req = author_router.AuthorRequest(description="build a box tool", mode="build")
    assert req.budget_usd is None

    # 1. Server-budgeted free-credit turn (budget_usd=None on request, gate returns Decimal hold).
    monkeypatch.setattr(author_router, "_free_grant_author_gate", lambda *_a, **_k: Decimal("0.50"))
    first = author_router.author(
        req, tenant=tenant, idempotency_key="free-grant-key",
        authority_session_id="sess-free", authority_turn_id=TURN,
        author_async="1", author_poll_change_set=None,
    )
    assert isinstance(first, JSONResponse) and first.status_code == 202
    first_body = json.loads(first.body)
    assert first_body["contract"] == "leaf.customization-stage-job.v1"
    assert first_body["status"] == "running"
    assert first_body["live_turn_async"] is True

    polling = author_router.author(
        req, tenant=tenant, idempotency_key="free-grant-key",
        authority_session_id="sess-free", authority_turn_id=TURN,
        author_async="1", author_poll_change_set=first_body["change_set_id"],
    )
    assert isinstance(polling, JSONResponse) and polling.status_code == 202
    assert json.loads(polling.body)["live_turn_async"] is True

    gate.set()
    scoped_key = author_router._subject_scoped_key("free-grant-key", tenant)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        entry = customization_service._LIVE_TURN_STAGES._entries.get((TENANT, scoped_key, "sess-free", TURN))
        if entry is None or entry["done"]:
            break
        time.sleep(0.01)

    settled = author_router.author(
        req, tenant=tenant, idempotency_key="free-grant-key",
        authority_session_id="sess-free", authority_turn_id=TURN,
        author_async="1", author_poll_change_set=first_body["change_set_id"],
    )
    assert isinstance(settled, dict)
    assert settled == {"receipt": {"change_set_id": first_body["change_set_id"]}, "author_cost_usd": 0.08}

    # 2. Normal unbudgeted turn (no grant hold) with X-Author-Async: 1 uses enqueue_stage and omits live_turn_async.
    monkeypatch.setattr(author_router, "_free_grant_author_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(author_router, "_unbudgeted_usage_author_refusal", lambda *_a, **_k: None)
    unbudgeted = author_router.author(
        req, tenant=tenant, idempotency_key="unbudgeted-key",
        authority_session_id="sess-free", authority_turn_id=TURN,
        author_async="1", author_poll_change_set=None,
    )
    assert isinstance(unbudgeted, JSONResponse) and unbudgeted.status_code == 202
    unbudgeted_body = json.loads(unbudgeted.body)
    assert unbudgeted_body["contract"] == "leaf.customization-stage-job.v1"
    assert "live_turn_async" not in unbudgeted_body
