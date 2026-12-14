import json
import time
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

import workspace_integration_executor as ex
from routers import workspace_integrations_broker as broker


@pytest.fixture(scope="module")
def keys():
    key_a = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_b = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key_a, key_b


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    app.include_router(broker.router)
    with TestClient(app) as test_client:
        yield test_client


ORG = str(uuid.uuid4())
ISS = "https://staging-api.leafdesign.ai"
MARK = "fake-secret-80ff8cdf"
CALL = {"service_id": "int-erp", "tool_id": "lookup", "arguments": {"sku": "é"}}


class Failure(Exception):
    def __init__(self, code):
        self.code = code


@pytest.fixture
def env(monkeypatch, keys, client):
    monkeypatch.setenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", "1")
    row = dict(org_id=ORG, id=str(uuid.uuid4()), kind="rest_api", slug="erp", state="connected",
               config_json={}, updated_at=1, auth_type="bearer", require_approval_for_reads=False)
    definition = dict(tool_id="lookup", effect="read", description="lookup", input_schema={"type": "object"})
    state = SimpleNamespace(row=row, tools=[definition], opened=[], calls=[], output={"sku": 1},
                            failure=None, fetches=0, signing=keys[0])
    seen, lock = set(), Lock()

    def consume(conn, jti, expiry):
        with lock:
            if jti in seen:
                return False
            seen.add(jti)
            return True

    def open_secret(conn, org, iid, kms=None, *, expected):
        conn.transaction.assert_not_called()
        assert expected == row["updated_at"]
        if getattr(state, "stale", False):
            raise store.Missing()
        assert (org, iid) == (ORG, row["id"])
        secret = getattr(state, "secret", bytearray(MARK.encode()))
        state.opened.append(secret)
        return secret

    def execute(config, secret, tool, args):
        state.calls.append(tool)
        if state.failure:
            raise state.failure
        return state.output

    def protect(value, secret):
        tokens = ([secret.get(k) for k in ("access_token", "refresh_token", "client_secret")]
                  if isinstance(secret, dict) else [bytes(secret).decode()])
        if any(isinstance(t, str) and t and t in json.dumps(value) for t in tokens):
            raise Failure("upstream_credential_reflected")

    async def exchange(method, url, headers, body, limit, timeout):
        state.fetches += 1
        state.jwks_url = url
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(state.signing.public_key()))
        return getattr(state, "jwks_status", 200), {"keys": [dict(jwk, kid=getattr(state, "kid", "key"))]}

    store = SimpleNamespace(Missing=LookupError, list_integrations=lambda conn, org: [row],
                            get_integration=lambda *a: row, open_credential=open_secret, consume_jti=consume)
    provider = SimpleNamespace(build_tools=lambda config: state.tools, execute=execute)
    providers = SimpleNamespace(provider=lambda kind: provider, protect=protect, Failure=Failure)
    monkeypatch.setattr(ex, "_connection", lambda: nullcontext(MagicMock()))
    monkeypatch.setattr(ex, "_store", lambda: store)
    monkeypatch.setattr(ex, "_providers", lambda: providers)
    monkeypatch.setattr(ex, "exchange", exchange)
    monkeypatch.setattr(ex, "_cache", (None, 0, {}))
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    monkeypatch.delenv("LEAF_INTEGRATION_BROKER_ISSUER", raising=False)
    monkeypatch.delenv("LEAF_INTEGRATION_BROKER_JWKS_URL", raising=False)
    now = int(time.time())
    state.claims = dict(iss=ISS, aud="urn:leaf:tenant-mcp-downstream", iat=now, nbf=now,
                        exp=now + 60, jti=uuid.uuid4().hex,
                        principal_binding=[ORG, "abc", "plugin:abc", "plugin", "plugin", "plugin"],
                        service_id="int-erp", tool_id="lookup", effect="read", approval_id="",
                        argument_digest=ex.argument_digest(CALL["arguments"]))

    def post(body=CALL, endpoint="execute", key=None, kid="key", **changes):
        token = jwt.encode(dict(state.claims, **changes), key or keys[0], algorithm="RS256", headers={"kid": kid})
        return client.post("/internal/integrations/broker/" + endpoint, json=body,
                           headers={"Authorization": "Bearer " + token})
    state.post = post
    return state


@pytest.mark.parametrize("change", [
    {"exp": 1}, {"iat": 1}, {"iat": True}, {"aud": "other"}, {"iss": "wrong"},
    {"principal_binding": ["bad"]}, {"kid": "absent"}, {"jti": None}, {"nbf": 9999999999},
])
def test_invalid_authority_never_opens(env, change):
    assert env.post(**change).status_code == 401
    assert not env.opened


def test_signature_rotation_and_cache(env, keys):
    assert env.post(key=keys[1]).status_code == 401
    assert env.post().status_code == 200
    assert env.fetches == 1
    env.signing, env.kid = keys[1], "rotated"
    assert env.post(key=keys[1], kid="rotated", jti=uuid.uuid4().hex).status_code == 200
    assert env.fetches == 2


def test_jwks_redirect_and_http_refused(env, monkeypatch):
    env.jwks_status = 302
    assert env.post().status_code == 401
    monkeypatch.setenv("LEAF_INTEGRATION_BROKER_JWKS_URL", "http://example.invalid")
    assert env.post().status_code == 401
    assert env.fetches == 1 and not env.opened


@pytest.mark.parametrize("change", [
    {"service_id": "int-other"}, {"tool_id": "other"}, {"effect": "external_write"},
    {"argument_digest": "0" * 64}, {"approval_id": "a" * 16},
])
def test_binding_before_decryption(env, change):
    assert env.post(**change).status_code == 403
    assert not env.opened


@pytest.mark.parametrize("effect", ["external_write", "external_read"])
def test_approval_required_even_on_direct_execution(env, effect):
    env.tools[0]["effect"] = effect
    assert env.post(effect=effect).json()["code"] == "approval_required"
    assert not env.opened
    assert env.post(effect=effect, approval_id="a" * 16, jti="approved").status_code == 200


def test_tenant_isolation(env):
    env.claims["principal_binding"][0] = str(uuid.uuid4())
    assert env.post().status_code == 404
    assert not env.opened


def test_catalog_does_not_open_and_revocation_is_immediate(env):
    body = {"service_ids": ["int-erp"]}
    env.tools.append(dict(env.tools[0], tool_id="large", input_schema={"type": "object", "x": "a" * 2048}))
    response = env.post(body, "catalog", service_id="int-catalog", tool_id="catalog",
                        argument_digest=ex.argument_digest(body))
    assert [t["tool_id"] for t in response.json()["tools"]] == ["lookup"]
    assert not env.opened
    env.row["state"] = "error"
    assert env.post(jti="other").status_code == 404
    assert not env.opened


def test_concurrent_replay_and_cleanup(env):
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: env.post().status_code, range(2))) == [200, 403]
    assert env.calls == ["lookup"]
    assert env.opened == [bytearray(len(MARK))]


@pytest.mark.parametrize("output,failure,code", [
    ([{"nested": MARK}], None, "upstream_credential_reflected"),
    ({MARK: 1}, None, "upstream_credential_reflected"),
    (None, RuntimeError(MARK), "upstream_error"),
    (None, Failure("egress_refused"), "egress_refused"),
    (None, Failure(MARK), "upstream_error"),
    pytest.param("a" * ex.MAX_RESULT, None, "response_too_large", id="oversize"),
])
def test_failure_consumes_delegation_and_clears_secret(env, caplog, output, failure, code):
    env.output, env.failure = output, failure
    reply = env.post()
    assert MARK not in reply.text + caplog.text
    assert reply.json()["code"] == code
    assert env.post().json()["code"] == "replay"
    assert env.calls == ["lookup"] and env.opened == [bytearray(len(MARK))]


def test_oauth_rotation_scrubs_previous_and_new(env, monkeypatch):
    env.row["auth_type"] = "oauth2"
    env.secret = {"access_token": MARK}
    rotated = {"access_token": "new-value"}
    monkeypatch.setattr(ex, "_refresh_oauth_if_needed", lambda *a: rotated)
    env.output = {"nested": [MARK]}
    assert env.post().json()["code"] == "upstream_credential_reflected"
    assert env.secret == rotated == {}


def test_refresh_failure_prevents_send(env):
    env.row["auth_type"] = "oauth2"
    env.secret = {"access_token": MARK, "expires_at": 0}
    assert env.post().json()["code"] == "credential_unavailable"
    assert not env.calls and not env.secret


@pytest.mark.parametrize("fault", ["conflict", "wrong_resource", "reflected"])
def test_oauth_refresh_must_bind_resource_and_commit_before_send(env, monkeypatch, fault):
    resource = "https://mcp.example.org"
    env.row.update(auth_type="oauth2", config_json={"url": resource}, label="ERP")
    env.secret = dict(access_token=MARK, refresh_token="keep-refresh", resource=resource,
                      token_endpoint=resource + "/token", client_id="example", expires_at=1)
    env.output = {"data": "fresh-token"}
    providers = ex._providers()
    providers.bounded = lambda fn: fn
    token = dict(access_token="fresh-token", expires_in=600,
                 aud="https://wrong.example.org" if fault == "wrong_resource" else resource)
    monkeypatch.setattr(ex, "_exchange_refresh", lambda *a: token)
    rotations = []

    def rotate(conn, org, iid, secret, *, expected):
        rotations.append((org, iid, expected, secret["refresh_token"]))
        if fault == "conflict":
            raise RuntimeError(MARK)

    ex._store().rotate_credential = rotate
    reply = env.post()
    assert reply.status_code == 502 and MARK not in reply.text
    if fault == "wrong_resource":
        assert not rotations
    else:
        assert rotations == [(ORG, env.row["id"], 1, "keep-refresh")]
    assert env.calls == (["lookup"] if fault == "reflected" else [])
    assert not token and not env.secret


@pytest.mark.parametrize("runtime", ["staging", "production", None])
def test_broker_trust_defaults(env, monkeypatch, runtime):
    if runtime is None:
        monkeypatch.delenv("LEAF_RUNTIME_ENV", raising=False)
    else:
        monkeypatch.setenv("LEAF_RUNTIME_ENV", runtime)
    monkeypatch.delenv("LEAF_TENANT_MCP_BROKER_URL", raising=False)
    if runtime == "staging":
        assert ex.https_url("LEAF_TENANT_MCP_BROKER_URL", origin=True) == ISS
        assert env.post().status_code == 200
        assert env.jwks_url == ISS + "/mcp/.well-known/delegation-jwks.json"
    else:
        assert env.post().status_code == 401
        monkeypatch.setenv("LEAF_INTEGRATION_BROKER_ISSUER", ISS)
        assert env.post().status_code == 401
        assert env.fetches == 0
    issuer = "https://broker.example"
    monkeypatch.setenv("LEAF_INTEGRATION_BROKER_ISSUER", issuer)
    monkeypatch.setenv("LEAF_INTEGRATION_BROKER_JWKS_URL", issuer + "/keys")
    assert env.post(iss=issuer, jti=uuid.uuid4().hex).status_code == 200
    assert env.jwks_url == issuer + "/keys"


def test_executor_failure_log_omits_provider_detail(env, caplog):
    env.failure = RuntimeError(MARK)
    response = env.post()
    assert response.status_code == 502
    assert response.json() == {"ok": False, "code": "upstream_error"}
    assert "workspace_integration_failed stage=execute code=upstream_error" in caplog.messages
    assert MARK not in caplog.text
    assert CALL["service_id"] not in caplog.text
    assert env.post(iat=1).status_code == 401
    assert "workspace_integration_failed stage=delegation code=unauthorized" in caplog.messages


def test_changed_revision_never_reaches_provider(env):
    env.stale = True
    assert env.post().json() == {"ok": False, "code": "integration_not_connected"}
    assert not env.calls and not env.opened
