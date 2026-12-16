"""Every mounted operator handler must refuse callers before execution."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import deps  # noqa: E402
import jobs  # noqa: E402
import operator_deps  # noqa: E402
import operator_principals  # noqa: E402
import platform_link  # noqa: E402
import tenancy  # noqa: E402
from route_flatten import iter_leaf_routes  # noqa: E402
from routers import local_llm_relay as relay  # noqa: E402
from test_auth import _ENV, bearer, mint  # noqa: E402

TENANT = "bccb0d64-04c9-4108-bcc1-f27b8bb3924d"
REQUIRED_ROUTERS = {
    "operator_credential", "operator_external", "operator_identity_bindings",
    "operator_overlay", "operator_release", "operator_runbooks",
    "operator_sessions",
}


def _uses_operator(route):
    stack = [getattr(route, "dependant", None)]
    while stack:
        dependency = stack.pop()
        if getattr(dependency, "call", None) is operator_deps.require_operator:
            return True
        stack.extend(getattr(dependency, "dependencies", ()) or ())
    return False


def _runtime_routes():
    # Load a separate composition root: do not reload or change the cached
    # `app` module used by other tests. Both independent mount flags are needed.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LEAF_OPERATOR_ENABLED", "1")
        patch.setenv("LEAF_OPERATOR_IDENTITY_BINDING_ENABLED", "1")
        patch.setenv("LEAF_RUNTIME_ENV", "test")
        patch.setenv("LEAF_PLATFORM_POSTGRES_REQUIRED", "0")
        patch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "off")
        patch.setenv("LEAF_CUSTOMIZATION_R6_MODE", "off")
        patch.setenv("LEAF_GUEST_PURGE_DISABLED", "1")
        patch.setenv("LEAF_CUSTOMIZATION_STAGE_WORKER_DISABLED", "1")
        # Route discovery must not validate a developer's real database.
        patch.setattr(platform_link, "validate_postgres_startup", lambda: None)
        patch.setattr(jobs, "validate_store_startup", lambda: None)
        spec = importlib.util.spec_from_file_location(
            "_operator_authz_runtime", SERVER_DIR / "app.py")
        module = importlib.util.module_from_spec(spec)
        patch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        return list(iter_leaf_routes(module.app.routes))


RUNTIME_ROUTES = _runtime_routes()
OPERATOR_ROUTES = [
    (path, route) for path, route in RUNTIME_ROUTES
    if getattr(getattr(route, "endpoint", None), "__module__", "").startswith(
        "routers.operator") and _uses_operator(route)
]
ROUTE_CASES = [
    pytest.param(method, path, route, id=f"{method} {path}")
    for path, route in OPERATOR_ROUTES
    for method in sorted(route.methods)
]


def _request_path(path):
    values = {
        "tenant_id": TENANT, "session_id": "authz-session", "verb": "pause",
        "handle": "authz-handle", "target": "staging", "source_sha": "a" * 40,
    }
    return re.sub(r"\{([^}:]+)(?::[^}]+)?\}",
                  lambda match: values.get(match[1], "authz-placeholder"), path)


def _body(method, path, route):
    if method not in {"POST", "PUT", "PATCH"}:
        return None
    module = route.endpoint.__module__.rsplit(".", 1)[-1]
    bodies = {
        "operator_credential": {"credential_handle": "authz-handle"},
        "operator_external": {
            "destination": "staging", "token_handle": "authz-handle",
            "adapter": "authz-adapter",
        },
        "operator_overlay": {"tenant_id": TENANT, "overlay": {}},
        "operator_release": {"source_sha": "a" * 40, "target": "staging"},
        "operator_runbooks": {"tenant_id": TENANT},
    }
    body = dict(bodies.get(module, {}))
    if path.endswith("/execute"):
        body["authority_id"] = "authz-authority"
    if module == "operator_sessions" and path.endswith("/messages"):
        body = {"text": "authz message"}
    if module == "operator_worker":
        body = ({"commands": ["true"]} if path.endswith("/dispatch") else
                {"worker_id": "authz-worker", "run_id": "authz-run"})
    if module == "operator_identity_bindings":
        # This body is parsed by a dependency BEFORE require_operator.
        body = {"environment": "staging", "bindings": [
            {"tenant_id": TENANT, "subject": "auth0|synthetic-a",
             "role": "read_only"},
            {"tenant_id": "c86bebca-4337-4efe-b4ba-01f4a99d9aac",
             "subject": "auth0|synthetic-b", "role": "read_only"},
        ]}
    return body


@pytest.fixture()
def live_auth(monkeypatch):
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "test")
    monkeypatch.setenv("LEAF_PLATFORM_POSTGRES_REQUIRED", "0")
    monkeypatch.delenv("LEAF_ENTITLEMENTS_FILE", raising=False)
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority",
                        lambda subject: (TENANT, "hosted_pro"))
    monkeypatch.setattr(deps, "admin_subjects", lambda: frozenset())
    monkeypatch.setattr(tenancy, "get_store", lambda: SimpleNamespace(
        resolve_workspace=lambda tenant_id: None))


def test_operator_route_inventory_covers_required_routers():
    assert OPERATOR_ROUTES, "operator route discovery must not be empty"
    modules = {route.endpoint.__module__.rsplit(".", 1)[-1]
               for _, route in OPERATOR_ROUTES}
    assert REQUIRED_ROUTERS <= modules


def test_every_operator_path_requires_operator():
    paths = [(path, route) for path, route in RUNTIME_ROUTES
             if path.startswith("/api/operator/")]
    assert paths, "operator path inventory must not be empty"
    assert not [path for path, route in paths if not _uses_operator(route)]


@pytest.mark.parametrize("method,path,route", ROUTE_CASES)
@pytest.mark.parametrize("mode,status,detail", [
    ("anonymous", 401, "missing bearer token (Authorization header)"),
    ("non-operator", 404, "operator_not_found"),
    ("store-down", 503, "operator_store_unavailable"),
    ("inactive", 404, "operator_not_found"),
])
def test_operator_admission_precedes_handler(
    live_auth, monkeypatch, method, path, route, mode, status, detail,
):
    body = _body(method, path, route)
    lookups = []

    def resolve(subject):
        lookups.append(subject)
        if mode == "anonymous":
            pytest.fail("anonymous caller reached the operator principal store")
        if mode == "store-down":
            raise RuntimeError("private store failure")
        if mode == "inactive":
            return operator_principals.OperatorPrincipal(
                subject=subject, role="operator", role_revision=1,
                status="suspended", profiles=("default",), environment="staging")
        return None

    def forbidden(*args, **kwargs):
        pytest.fail(f"{method} {path}: refused caller reached the handler")

    monkeypatch.setattr(operator_principals, "resolve_principal", resolve)
    monkeypatch.setattr(route, "endpoint", forbidden)
    monkeypatch.setattr(route.dependant, "call", forbidden)
    # Serve the discovered runtime leaf directly. This keeps the exact captured
    # dependency graph and handler sentinel, without unrelated app startup or
    # _IncludedRouter cloning that could retain a different handler callable.
    assert route.path == path, "a new mount prefix needs a matching request harness"
    app = FastAPI()
    app.router.routes.append(route)
    headers = {"Idempotency-Key": "authz-negative-request"}
    if mode != "anonymous":
        headers["Authorization"] = bearer(mint(tenant_id=TENANT))
    with TestClient(app) as client:
        response = client.request(method, _request_path(path), json=body,
                                  headers=headers)
    assert response.status_code == status, response.text
    assert response.json() == {"detail": detail}
    assert lookups == ([] if mode == "anonymous" else ["auth0|tester"])


# The relay only forwards identities from verified live account bindings.
CLAIM = "/api/local-llm/relay/claim"
UPLOAD = "/api/local-llm/relay/requests/abc/response"
AUTH = {"Authorization": "Bearer synthetic"}
LEASE = {"X-Relay-Lease": "x" * 43}
DEVICE = "00000000-0000-4000-8000-0000000000d1"


async def _signed_device(request, context, device_id=None, *, stream_body=False):
    return {"device_id": DEVICE}


@pytest.fixture
def bridge(monkeypatch):
    app = FastAPI()
    app.include_router(relay.router)
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    # The real device check is exercised by the link_relay cases below.
    monkeypatch.setattr(relay.link_devices, "require_link_device", _signed_device)
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "internal-test")
    monkeypatch.setenv("LEAF_CONVERSE_HARNESS_URL", "https://harness.invalid/")
    app.dependency_overrides[deps.require_active_tenant] = lambda: deps.TenantContext(
        "tenant", subject="auth0|a+b", authority_resolved=True)
    calls = []

    async def handle(self, request):
        calls.append(request)
        await request.aread()
        return httpx.Response(204)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    with TestClient(app) as client:
        yield client, calls


@pytest.mark.parametrize("path", [CLAIM, UPLOAD])
def test_bearer_required(bridge, path):
    client, calls = bridge
    assert client.post(path, headers=LEASE).status_code == 401
    assert not calls


@pytest.mark.parametrize("override", [
    {"verified_demo": True}, {"backedge": True}, {"authority_resolved": False},
    {"subject": " "}, {"subject": None}, {"subject": relay.investor_demo.SUBJECT},
])
def test_only_verified_owner(bridge, override):
    client, calls = bridge
    fields = dict(subject="a", authority_resolved=True)
    fields.update(override)
    client.app.dependency_overrides[deps.require_active_tenant] = lambda: deps.TenantContext(
        "tenant", **fields)
    assert client.post(CLAIM, headers=AUTH).status_code == 403
    assert client.post(UPLOAD, headers={**AUTH, **LEASE}).status_code == 403
    assert not calls


def test_disconnect_cancels_inflight_harness_claim(monkeypatch):
    async def exercise():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def forward(path, owner):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def receive():
            await started.wait()
            return {"type": "http.disconnect"}

        monkeypatch.setattr(relay, "_forward", forward)
        request = Request({"type": "http"}, receive)
        await relay.claim(request, {"tenantId": "tenant", "subject": "a"})
        assert cancelled.is_set()

    asyncio.run(exercise())


def test_auth_off_and_missing_lease_never_forward(bridge, monkeypatch):
    client, calls = bridge
    assert client.post(UPLOAD, headers=AUTH).status_code == 400
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    assert client.post(CLAIM, headers=AUTH).status_code == 403
    assert not calls


def test_only_server_stamped_pair_and_headers_reach_harness(bridge):
    client, calls = bridge
    spoof = {"tenantId": "other", "subject": "b"}
    owner = {"tenantId": "tenant", "subject": "auth0|a+b", "deviceId": DEVICE}
    assert client.post(CLAIM, headers=AUTH, params=spoof, json=spoof).status_code == 204
    data = b'{"tenantId":"other","subject":"b"}\nsecond\n'
    assert client.post(UPLOAD, headers={**AUTH, **LEASE}, params=spoof, content=data).status_code == 204
    poll, reply = calls
    assert json.loads(poll.content) == {**owner, "waitMs": 25000}
    assert not poll.url.query
    assert poll.extensions["timeout"]["read"] == 30
    assert reply.extensions["timeout"]["connect"] == 5
    assert reply.extensions["timeout"]["write"] == 30
    assert dict(reply.url.params) == owner
    assert reply.headers["x-relay-lease"] == LEASE["X-Relay-Lease"]
    assert reply.content == data
    for call in calls:
        assert call.url.host == "harness.invalid"
        assert call.headers["x-harness-secret"] == "internal-test"
        assert "authorization" not in call.headers


def test_stream_limit(bridge, monkeypatch):
    client, _ = bridge
    monkeypatch.setattr(relay, "MAX_UPLOAD", 4)
    assert client.post(UPLOAD, headers={**AUTH, **LEASE}, content=b"12345").status_code == 413


# LocalLink device registry: every device is owned by one (tenant, subject).
import base64  # noqa: E402
import secrets  # noqa: E402
import time  # noqa: E402

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

import device_auth  # noqa: E402
import link_device_store  # noqa: E402
from routers import link_devices  # noqa: E402

LINK = "/api/link/devices"
LINK_TENANT2 = "c86bebca-4337-4efe-b4ba-01f4a99d9aac"
_LINK_BINDINGS: dict[str, str] = {}
_LINK_HEARTBEAT = {"link_version": "1.0.0", "link_api": "1",
                   "modules": [{"id": "local-ai", "version": "1.0.0", "state": "ready"}]}


@pytest.fixture(scope="module")
def link_client(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        for name, value in _ENV.items():
            patch.setenv(name, value)
        patch.setenv("LEAF_RUNTIME_ENV", "test")
        patch.setenv("LEAF_PLATFORM_POSTGRES_REQUIRED", "0")
        patch.setenv("LEAF_DEVICE_STORE", "sqlite")
        patch.setenv("LEAF_LINK_DEVICE_DB", str(tmp_path_factory.mktemp("link") / "link.db"))
        patch.delenv("LEAF_ENTITLEMENTS_FILE", raising=False)
        # The current server-owned binding decides the tenant, per subject.
        patch.setattr(deps, "resolve_active_platform_tenant_authority",
                      lambda subject: (_LINK_BINDINGS.get(subject, TENANT), "hosted_pro"))
        patch.setattr(deps, "admin_subjects", lambda: frozenset())
        patch.setattr(tenancy, "get_store", lambda: SimpleNamespace(
            resolve_workspace=lambda tenant_id: None))
        app = FastAPI()
        app.include_router(link_devices.router)
        with TestClient(app) as client:
            yield client


def _link_b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _link_key(seed=None):
    key = Ed25519PrivateKey.from_private_bytes(seed) if seed else Ed25519PrivateKey.generate()
    return key, _link_b64(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def _link_auth(subject, tenant=TENANT):
    _LINK_BINDINGS[subject] = tenant
    return {"Authorization": bearer(mint(tenant_id=tenant, extra_claims={"sub": subject}))}


def _link_register(client, subject, key=None):
    key, public = key or _link_key()
    response = client.post(LINK, headers=_link_auth(subject), json={
        "public_key": public, "label": "Workstation", "platform": "windows-x64",
        "link_version": "1.0.0", "link_api": "1"})
    assert response.status_code == 201, response.text
    return response.json()["device_id"], key


def _link_heartbeat(client, subject, key, device_id, *, tenant=TENANT, nonce=None):
    path = f"{LINK}/{device_id}/heartbeat"
    raw = json.dumps(_LINK_HEARTBEAT).encode("utf-8")
    timestamp = str(int(time.time()))
    nonce = nonce or _link_b64(secrets.token_bytes(16))
    signature = key.sign(device_auth.canonical("POST", path, timestamp, nonce, raw))
    return client.post(path, content=raw, headers={
        **_link_auth(subject, tenant), "Content-Type": "application/json",
        "X-Leaf-Device": device_id, "X-Leaf-Timestamp": timestamp,
        "X-Leaf-Nonce": nonce, "X-Leaf-Signature": _link_b64(signature)})


def _link_not_found(response):
    assert response.status_code == 404, response.text
    assert response.json() == {"code": "device_not_found"}


def test_link_register_and_list_require_bearer(link_client):
    _, public = _link_key()
    response = link_client.post(LINK, json={
        "public_key": public, "label": "x", "platform": "windows-x64",
        "link_version": "1.0.0", "link_api": "1"})
    assert response.status_code == 401
    assert response.json() == {"code": "unauthorized"}
    assert link_client.get(LINK).status_code == 401


def test_link_device_invisible_to_other_subject_same_tenant(link_client):
    owner, other = "auth0|link-owner-a", "auth0|link-other-b"
    device_id, key = _link_register(link_client, owner)
    listed = link_client.get(LINK, headers=_link_auth(other))
    assert listed.status_code == 200 and listed.json() == {"devices": []}
    # Even the device's own key cannot act for a different JWT subject.
    _link_not_found(_link_heartbeat(link_client, other, key, device_id))
    _link_not_found(link_client.post(f"{LINK}/{device_id}/detect", headers=_link_auth(other)))
    _link_not_found(link_client.delete(f"{LINK}/{device_id}", headers=_link_auth(other)))
    # Unknown ids look exactly like foreign ones.
    _link_not_found(link_client.post(f"{LINK}/00000000-0000-4000-8000-00000000abcd/detect",
                                     headers=_link_auth(other)))
    devices = link_client.get(LINK, headers=_link_auth(owner)).json()["devices"]
    assert [(d["device_id"], d["revoked"]) for d in devices] == [(device_id, False)]
    beat = _link_heartbeat(link_client, owner, key, device_id)
    assert beat.status_code == 200 and beat.json() == {"detect_requested": False}


def test_link_device_invisible_after_subject_moves_tenant(link_client):
    subject = "auth0|link-mover"
    device_id, key = _link_register(link_client, subject)
    # Same subject, now bound to another tenant: the T1 device is not theirs there.
    listed = link_client.get(LINK, headers=_link_auth(subject, LINK_TENANT2))
    assert listed.status_code == 200 and listed.json() == {"devices": []}
    _link_not_found(_link_heartbeat(link_client, subject, key, device_id, tenant=LINK_TENANT2))
    _link_not_found(link_client.post(f"{LINK}/{device_id}/detect",
                                     headers=_link_auth(subject, LINK_TENANT2)))
    _link_not_found(link_client.delete(f"{LINK}/{device_id}",
                                       headers=_link_auth(subject, LINK_TENANT2)))


def test_link_heartbeat_signed_by_other_key_is_invalid(link_client):
    subject = "auth0|link-wrong-key"
    device_id, _ = _link_register(link_client, subject)
    stranger, _ = _link_key()
    response = _link_heartbeat(link_client, subject, stranger, device_id)
    assert response.status_code == 401
    assert response.json() == {"code": "signature_invalid"}


def test_link_heartbeat_nonce_replay_rejected(link_client):
    subject = "auth0|link-replay"
    device_id, key = _link_register(link_client, subject)
    nonce = _link_b64(secrets.token_bytes(16))
    assert _link_heartbeat(link_client, subject, key, device_id, nonce=nonce).status_code == 200
    replay = _link_heartbeat(link_client, subject, key, device_id, nonce=nonce)
    assert replay.status_code == 401
    assert replay.json() == {"code": "signature_replay"}


def test_link_revoked_device_heartbeat_rejected(link_client):
    subject = "auth0|link-revoked"
    device_id, key = _link_register(link_client, subject)
    assert link_client.delete(f"{LINK}/{device_id}", headers=_link_auth(subject)).status_code == 204
    response = _link_heartbeat(link_client, subject, key, device_id)
    assert response.status_code == 401
    assert response.json() == {"code": "device_revoked"}
    _link_not_found(link_client.post(f"{LINK}/{device_id}/detect", headers=_link_auth(subject)))


def test_link_golden_vector_verifies_through_store_key_path(link_client):
    text = (SERVER_DIR.parent / "contract" / "DEVICE-BRIDGE.md").read_text(encoding="utf-8")
    vector = json.loads(re.search(r"```signing-example\n(.*?)\n```", text, re.S)[1])
    key, public = _link_key(bytes([1]) * 32)
    assert public == vector["public_key"]
    device_id, _ = _link_register(link_client, "auth0|link-golden", (key, public))
    row = link_device_store.get_device(device_id)
    signed = device_auth.canonical(vector["method"], vector["path"], vector["timestamp"],
                                   vector["nonce"], vector["body"].encode("utf-8"))
    assert signed == vector["signed_string"].encode("utf-8")
    link_device_store.load_public_key(row["public_key"]).verify(
        device_auth._decode(vector["signature"], 64), signed)


# The relay is bound to one owned, signed LocalLink device. The harness is mocked.
RELAY_UPLOAD = "/api/local-llm/relay/requests/req-1/response"


@pytest.fixture
def link_relay(link_client, monkeypatch):
    forwarded = []

    async def forward(path, owner, **kwargs):
        forwarded.append(owner)
        return relay.Response(status_code=204)

    monkeypatch.setattr(relay, "_forward", forward)
    app = FastAPI()
    app.include_router(relay.router)
    with TestClient(app) as client:
        yield client, forwarded


def _link_relay_signed(subject, key, device_id, path):
    # Claim and the streamed response both sign the empty-body hash.
    timestamp, nonce = str(int(time.time())), _link_b64(secrets.token_bytes(16))
    signature = key.sign(device_auth.canonical("POST", path, timestamp, nonce, b""))
    return {**_link_auth(subject), "X-Leaf-Device": device_id, "X-Leaf-Timestamp": timestamp,
            "X-Leaf-Nonce": nonce, "X-Leaf-Signature": _link_b64(signature)}


def test_link_relay_claim_without_device_signature_is_invalid(link_client, link_relay):
    client, forwarded = link_relay
    response = client.post(CLAIM, headers=_link_auth("auth0|link-relay-unsigned"))
    assert response.status_code == 401
    assert response.json() == {"code": "signature_invalid"}
    assert not forwarded


def test_link_relay_claim_by_other_subjects_device_not_found(link_client, link_relay):
    client, forwarded = link_relay
    owner, other = "auth0|link-relay-owner", "auth0|link-relay-other"
    device_id, key = _link_register(link_client, owner)
    _link_not_found(client.post(CLAIM, headers=_link_relay_signed(other, key, device_id, CLAIM)))
    assert not forwarded
    assert client.post(CLAIM, headers=_link_relay_signed(owner, key, device_id, CLAIM)).status_code == 204
    assert forwarded == [{"tenantId": TENANT, "subject": owner, "deviceId": device_id}]


def test_link_relay_respond_for_unowned_device_not_found(link_client, link_relay):
    client, forwarded = link_relay
    owner, other = "auth0|link-relay-up-owner", "auth0|link-relay-up-other"
    device_id, key = _link_register(link_client, owner)
    _link_not_found(client.post(RELAY_UPLOAD, content=b"data: x\n",
                                headers={**_link_relay_signed(other, key, device_id, RELAY_UPLOAD), **LEASE}))
    assert not forwarded
    # The owner's streamed upload is accepted without signing its body.
    reply = client.post(RELAY_UPLOAD, content=b"data: x\n",
                        headers={**_link_relay_signed(owner, key, device_id, RELAY_UPLOAD), **LEASE})
    assert reply.status_code == 204
    assert forwarded == [{"tenantId": TENANT, "subject": owner, "deviceId": device_id}]


# The model-route proxy forwards only the verified subject and owned devices.
import broker_client  # noqa: E402
import requests  # noqa: E402

from routers import tenant as tenant_router  # noqa: E402

MODEL_ROUTE = "/api/tenant/model-route"
LOCAL_MODEL = "llama3.1:8b"


@pytest.fixture
def link_route(link_client, monkeypatch):
    calls = []

    def harness(method):
        def call(url, headers=None, timeout=None, **kwargs):
            calls.append({"method": method, "url": url, "headers": dict(headers or {}),
                          "json": kwargs.get("json")})
            choice = (kwargs.get("json") or {}).get("choice", "claude")
            return SimpleNamespace(status_code=200, headers={},
                                   json=lambda: {"choice": choice, "options": []})
        return call

    monkeypatch.setattr(requests, "get", harness("GET"))
    monkeypatch.setattr(requests, "put", harness("PUT"))
    monkeypatch.setattr(broker_client, "openrouter_gateway_headers", lambda org_id: {})
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "https://harness.invalid")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "internal-test")
    monkeypatch.setattr(platform_link, "platform_store", lambda: SimpleNamespace(
        resolve_active_identity_binding=lambda authority, subject: SimpleNamespace(
            platform_tenant_id=_LINK_BINDINGS.get(subject, TENANT), binding_id="binding-1"),
        active_identity_role=lambda org_id, binding_id: "owner"))
    app = FastAPI()
    app.include_router(tenant_router.router)
    with TestClient(app) as client:
        yield client, calls


def _link_route_body(device_id, **extra):
    return {"choice": "local_device", "device_id": device_id, "model": LOCAL_MODEL, **extra}


def _link_route_subject_headers(call):
    return [(k, v) for k, v in call["headers"].items() if k.lower() == "x-leaf-subject"]


def test_link_route_put_other_subjects_device_not_found(link_client, link_route):
    client, calls = link_route
    owner, other = "auth0|link-route-owner", "auth0|link-route-other"
    device_id, _ = _link_register(link_client, owner)
    _link_not_found(client.put(MODEL_ROUTE, headers=_link_auth(other), json=_link_route_body(device_id)))
    _link_not_found(client.put(MODEL_ROUTE, headers=_link_auth(other),
                               json=_link_route_body("00000000-0000-4000-8000-00000000abcd")))
    assert not calls
    saved = client.put(MODEL_ROUTE, headers=_link_auth(owner),
                       json=_link_route_body(device_id, label="Workstation"))
    assert saved.status_code == 200, saved.text
    assert [c["json"] for c in calls] == [{"choice": "local_device", "device_id": device_id,
                                           "model": LOCAL_MODEL, "label": "Workstation",
                                           "offline_policy": "ask"}]
    assert _link_route_subject_headers(calls[0]) == [("X-Leaf-Subject", owner)]
    # A revoked device is not the owner's to route to either.
    assert link_client.delete(f"{LINK}/{device_id}", headers=_link_auth(owner)).status_code == 204
    _link_not_found(client.put(MODEL_ROUTE, headers=_link_auth(owner), json=_link_route_body(device_id)))
    assert len(calls) == 1


def test_link_route_client_subject_header_ignored(link_client, link_route):
    client, calls = link_route
    owner = "auth0|link-route-spoofed"
    device_id, _ = _link_register(link_client, owner)
    spoof = {"X-Leaf-Subject": "auth0|link-route-attacker"}
    for body in (_link_route_body(device_id), {"choice": "claude"}):
        response = client.put(MODEL_ROUTE, headers={**_link_auth(owner), **spoof}, json=body)
        assert response.status_code == 200, response.text
    assert [_link_route_subject_headers(c) for c in calls] == [[("X-Leaf-Subject", owner)]] * 2


@pytest.mark.parametrize("body", [
    {"choice": "local_device", "device_id": DEVICE, "model": LOCAL_MODEL,
     "base_url": "http://127.0.0.1:11434"},
    {"choice": "local_device", "device_id": DEVICE},
    {"choice": "local_device", "device_id": "not-a-uuid", "model": LOCAL_MODEL},
    {"choice": "local_device", "device_id": DEVICE, "model": "bad model"},
    {"choice": "local_device", "device_id": DEVICE, "model": LOCAL_MODEL, "label": ""},
    {"choice": "claude", "device_id": DEVICE},
    {"choice": "claude", "offline_policy": "ask"},
])
def test_link_route_invalid_local_device_body_rejected(link_route, body):
    client, calls = link_route
    response = client.put(MODEL_ROUTE, headers=_link_auth("auth0|link-route-invalid"), json=body)
    assert response.status_code == 422, response.text
    assert not calls


def test_link_route_get_forwards_verified_subject(link_route):
    client, calls = link_route
    subject = "auth0|link-route-reader"
    response = client.get(MODEL_ROUTE, headers={**_link_auth(subject),
                                                "X-Leaf-Subject": "auth0|link-route-attacker"})
    assert response.status_code == 200, response.text
    assert [c["method"] for c in calls] == ["GET"]
    assert _link_route_subject_headers(calls[0]) == [("X-Leaf-Subject", subject)]


def test_link_route_without_verified_user_refuses_local_device(link_route):
    client, calls = link_route
    client.app.dependency_overrides[tenant_router._require_grant_owner] = lambda: deps.TenantContext(
        TENANT, subject="auth0|link-route-demo", authority_resolved=True, verified_demo=True)
    spoof = {"X-Leaf-Subject": "auth0|link-route-attacker"}
    response = client.put(MODEL_ROUTE, headers=spoof, json=_link_route_body(DEVICE))
    assert response.status_code == 403
    assert response.json() == {"code": "local_device_requires_user"}
    assert not calls
    assert client.get(MODEL_ROUTE, headers=spoof).status_code == 200
    assert [_link_route_subject_headers(c) for c in calls] == [[]]
