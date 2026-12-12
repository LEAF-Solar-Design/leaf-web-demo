"""Studio support account and role separation using the real session router."""

import hashlib
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

import deps
import studio_ticket_store as store
from routers import session


def test_account_and_roles(monkeypatch):
    app = FastAPI()
    app.include_router(session.router)
    client = TestClient(app)
    monkeypatch.setattr(deps, "workspace_view", lambda _: None)
    active = deps.TenantContext("org", subject="alice", authority_resolved=True)
    app.dependency_overrides[deps.require_active_tenant] = lambda: active
    monkeypatch.delenv("STUDIO_TICKET_WORKER_SHA256", raising=False)
    monkeypatch.delenv("STUDIO_GOAL_REVIEWER_SHA256", raising=False)
    identity = "/api/session/identity"
    url = "/api/studio/tickets"
    assert "tickets_enabled" not in client.get(identity).json()
    assert client.get(url).status_code == 403
    worker, reviewer = uuid4().hex, uuid4().hex
    monkeypatch.setenv(
        "STUDIO_TICKET_WORKER_SHA256", hashlib.sha256(worker.encode()).hexdigest()
    )
    monkeypatch.setenv(
        "STUDIO_GOAL_REVIEWER_SHA256", hashlib.sha256(reviewer.encode()).hexdigest()
    )
    assert client.get(identity).json()["tickets_enabled"]
    owners = []
    monkeypatch.setattr(store, "inbox", lambda owner: owners.append(owner) or [])
    assert client.get(url).json() == []
    active = deps.TenantContext("org", subject="ben", authority_resolved=True)
    assert client.get(url).json() == []
    active = deps.TenantContext("other", subject="ben", authority_resolved=True)
    assert client.get(url).json() == []
    assert len(set(owners)) == 3
    active = deps.TenantContext(
        "org", subject="alice", authority_resolved=True, verified_demo=True
    )
    assert client.get(url).status_code == 403
    assert "tickets_enabled" not in client.get(identity).json()
    monkeypatch.setattr(store, "queue", lambda: [])
    monkeypatch.setattr(store, "goals", lambda: [])
    for path, allowed, denied in (
        ("work", worker, reviewer),
        ("goals", reviewer, worker),
    ):
        endpoint = "/api/studio/ticket-" + path
        assert client.get(endpoint).status_code == 403
        assert (
            client.get(
                endpoint, headers={"Authorization": "Bearer " + denied}
            ).status_code
            == 403
        )
        response = client.get(endpoint, headers={"Authorization": "Bearer " + allowed})
        assert response.json() == []
        assert "no-store" in response.headers["Cache-Control"]
