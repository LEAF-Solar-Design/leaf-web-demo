"""The relay only forwards identities from verified live account bindings."""
import asyncio
import json
from pathlib import Path
import sys

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deps
from routers import local_llm_relay as relay


CLAIM = "/api/local-llm/relay/claim"
UPLOAD = "/api/local-llm/relay/requests/abc/response"
AUTH = {"Authorization": "Bearer synthetic"}
LEASE = {"X-Relay-Lease": "x" * 43}


@pytest.fixture
def bridge(monkeypatch):
    app = FastAPI()
    app.include_router(relay.router)
    monkeypatch.setattr(deps, "auth_live", lambda: True)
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
    owner = {"tenantId": "tenant", "subject": "auth0|a+b"}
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
