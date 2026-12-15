from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from leaf_platform import deps, store, studio_stripe_api as billing


@pytest.fixture
def account(monkeypatch):
    app = FastAPI()
    app.include_router(billing.router)
    tenant = uuid4()
    binding = SimpleNamespace(platform_tenant_id=tenant, binding_id=uuid4())
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(deps, "_check_demo", lambda *a, **kw: None)

    def verify(token):
        if token != "Bearer test":
            raise HTTPException(401)
        return binding

    monkeypatch.setattr(deps, "_verified_identity", verify)
    monkeypatch.setattr(billing.db, "connection", nullcontext)

    def summary(conn, org_id):
        assert org_id == tenant
        return {"plan": "none", "month_spent_usd": "1.23"}

    monkeypatch.setattr(billing.studio_stripe, "account_summary", summary)
    return TestClient(app), binding


@pytest.mark.parametrize("role,expected", [
    ("owner", "owner"), ("editor", "read_only"), ("viewer", "read_only"),
    (None, "read_only"), ("outage", "unknown"),
])
def test_account_access(account, monkeypatch, role, expected):
    client, binding = account
    calls = []

    def active(org, actor):
        calls.append((org, actor))
        if role == "outage":
            raise RuntimeError("unavailable")
        return role

    monkeypatch.setattr(store, "active_identity_role", active)
    response = client.get("/studio/billing/account", headers={
        "Authorization": "Bearer test", "X-Org-Id": str(uuid4()), "X-Actor-Binding-Id": str(uuid4())})
    assert response.status_code == 200
    assert response.json() == {"billing_access": expected, "plan": "none", "month_spent_usd": "1.23"}
    assert response.headers["cache-control"] == "private, no-store"
    assert set(calls) == {(binding.platform_tenant_id, binding.binding_id)}


def test_account_requires_verified_identity(account):
    client, _ = account
    assert client.get("/studio/billing/account", headers={"X-Org-Id": str(uuid4())}).status_code == 401


def test_access_change_does_not_change_read_scope(account, monkeypatch):
    client, _ = account
    monkeypatch.setattr(deps, "get_owner_write_org_id", lambda **kwargs: uuid4())
    response = client.get("/studio/billing/account", headers={"Authorization": "Bearer test"})
    assert response.json()["billing_access"] == "unknown"


def test_auth_off_preserves_existing_shape(account, monkeypatch):
    client, binding = account
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    response = client.get("/studio/billing/account", headers={"X-Org-Id": str(binding.platform_tenant_id)})
    assert response.json() == {"plan": "none", "month_spent_usd": "1.23"}
