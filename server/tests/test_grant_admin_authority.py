"""Owner-only authority for Claude grant administration."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import deps
import platform_link
from routers import tenant as tenant_router


class _Store:
    def __init__(self, role: str | None = "owner", binding_tenant: str = "org-canonical"):
        self.role = role
        self.binding_tenant = binding_tenant

    def resolve_active_identity_binding(self, authority: str, subject: str):
        assert authority == "auth0"
        assert subject == "auth0|owner"
        return SimpleNamespace(
            platform_tenant_id=self.binding_tenant,
            binding_id="binding-1",
        )

    def active_identity_role(self, org_id, binding_id):
        assert binding_id == "binding-1"
        return self.role if str(org_id) == self.binding_tenant else None


def _tenant() -> deps.TenantContext:
    return deps.TenantContext(
        "org-canonical",
        org_id="org-canonical",
        tier="enterprise",
        subject="auth0|owner",
    )


def _admin_tenant() -> deps.TenantContext:
    return deps.TenantContext(
        "org-canonical",
        org_id="org-canonical",
        tier="admin",
        subject="auth0|owner",
    )


@pytest.mark.parametrize("role", ["editor", "reviewer", "read_only"])
def test_live_platform_admin_with_non_owner_binding_is_authorized(monkeypatch, role):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_PLATFORM_ADMIN_SUBJECTS", "auth0|owner")
    monkeypatch.setattr(platform_link, "platform_store", lambda: _Store(role=role))
    tenant = _admin_tenant()
    assert tenant_router._require_grant_owner(tenant) is tenant


@pytest.mark.parametrize("allowlist", ["auth0|other", None])
def test_admin_tier_without_allowlist_entry_is_denied(monkeypatch, allowlist):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    if allowlist is None:
        monkeypatch.delenv("LEAF_PLATFORM_ADMIN_SUBJECTS", raising=False)
    else:
        monkeypatch.setenv("LEAF_PLATFORM_ADMIN_SUBJECTS", allowlist)
    monkeypatch.setattr(platform_link, "platform_store", lambda: _Store(role="editor"))
    with pytest.raises(HTTPException) as exc:
        tenant_router._require_grant_owner(_admin_tenant())
    assert exc.value.status_code == 403


def test_allowlisted_subject_without_admin_tier_is_denied(monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_PLATFORM_ADMIN_SUBJECTS", "auth0|owner")
    monkeypatch.setattr(platform_link, "platform_store", lambda: _Store(role="editor"))
    with pytest.raises(HTTPException) as exc:
        tenant_router._require_grant_owner(_tenant())
    assert exc.value.status_code == 403


def test_platform_admin_without_role_in_tenant_is_denied(monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_PLATFORM_ADMIN_SUBJECTS", "auth0|owner")
    monkeypatch.setattr(platform_link, "platform_store", lambda: _Store(role=None))
    with pytest.raises(HTTPException) as exc:
        tenant_router._require_grant_owner(_admin_tenant())
    assert exc.value.status_code == 403


def test_platform_admin_binding_move_fails_closed(monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_PLATFORM_ADMIN_SUBJECTS", "auth0|owner")
    monkeypatch.setattr(
        platform_link,
        "platform_store",
        lambda: _Store(role="editor", binding_tenant="org-moved"),
    )
    with pytest.raises(HTTPException) as exc:
        tenant_router._require_grant_owner(_admin_tenant())
    assert exc.value.status_code == 403


def test_auth_off_preserves_legacy_grant_admin(monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    assert tenant_router._require_grant_owner("acme") == "acme"


@pytest.mark.parametrize("role", ["editor", "reviewer", "read_only", None])
def test_live_non_owner_roles_are_denied(monkeypatch, role):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setattr(platform_link, "platform_store", lambda: _Store(role=role))
    with pytest.raises(HTTPException) as exc:
        tenant_router._require_grant_owner(_tenant())
    assert exc.value.status_code == 403


def test_live_owner_is_authorized_against_current_binding(monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setattr(platform_link, "platform_store", lambda: _Store(role="owner"))
    assert tenant_router._require_grant_owner(_tenant()) == _tenant()


def test_binding_move_between_resolution_and_admin_check_fails_closed(monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setattr(
        platform_link,
        "platform_store",
        lambda: _Store(role="owner", binding_tenant="org-moved"),
    )
    with pytest.raises(HTTPException) as exc:
        tenant_router._require_grant_owner(_tenant())
    assert exc.value.status_code == 403


def test_authority_store_failure_is_retryable_service_failure(monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")

    def _broken():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(platform_link, "platform_store", _broken)
    with pytest.raises(HTTPException) as exc:
        tenant_router._require_grant_owner(_tenant())
    assert exc.value.status_code == 503


def test_every_grant_route_uses_owner_dependency():
    grant_routes = {
        (method, route.path)
        for route in tenant_router.router.routes
        for method in route.methods
        if route.path.startswith("/api/tenant/claude-grant")
    }
    assert grant_routes == {
        ("GET", "/api/tenant/claude-grant/diagnostic"),
        ("POST", "/api/tenant/claude-grant"),
        ("PATCH", "/api/tenant/claude-grant"),
        ("GET", "/api/tenant/claude-grant"),
        ("DELETE", "/api/tenant/claude-grant"),
    }
    for route in tenant_router.router.routes:
        if not route.path.startswith("/api/tenant/claude-grant"):
            continue
        assert any(dep.call is tenant_router._require_grant_owner for dep in route.dependant.dependencies)


# --- workspace model switch proxy (/api/tenant/model-route) -------------------


class _HarnessResponse:
    def __init__(self, status_code: int, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


def _model_route_client(monkeypatch, harness_response, calls):
    import requests
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from envelopes import install_error_handlers

    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.test/")

    def _record(method):
        def _call(url, **kwargs):
            calls.append((method, url, kwargs.get("json")))
            return harness_response
        return _call

    monkeypatch.setattr(requests, "get", _record("GET"))
    monkeypatch.setattr(requests, "put", _record("PUT"))
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(tenant_router.router)
    return TestClient(app, raise_server_exceptions=False)


_ROUTE_BODY = {
    "choice": "claude",
    "endpoint": "http://10.0.0.5:8080",
    "options": [
        {"id": "claude", "label": "Claude (API)", "available": True, "secret": "x"},
        {"id": "local_mini", "label": "Local: Qwen4 on mini", "available": False,
         "health": "unknown", "host": "mini.internal"},
    ],
}


def test_model_route_get_forwards_and_filters_to_choice_and_options(monkeypatch):
    calls = []
    client = _model_route_client(monkeypatch, _HarnessResponse(200, _ROUTE_BODY), calls)
    r = client.get("/api/tenant/model-route", headers={"X-Tenant-Id": "acme"})
    assert r.status_code == 200
    assert calls == [("GET", "http://harness.test/model-route/acme", None)]
    body = r.json()
    assert set(body) - {"error", "degraded_mode"} == {"choice", "options"}
    assert body["choice"] == "claude"
    assert body["options"] == [
        {"id": "claude", "label": "Claude (API)", "available": True},
        {"id": "local_mini", "label": "Local: Qwen4 on mini", "available": False,
         "health": "unknown"},
    ]


    rows = [{"id": "qwen/qwen3-coder", "supports_tools": True, "author_supported": True, "secret": "x"},
            {"id": "vendor/chat", "supports_tools": True, "author_supported": False, "provider": "private"},
            {"id": "no-tools", "supports_tools": False}]
    client = _model_route_client(monkeypatch, _HarnessResponse(200, {"models": rows}), calls)
    result = client.get("/api/tenant/model-route/models", headers={"X-Tenant-Id": "acme"})
    assert result.json()["models"] == [
        {"id": "qwen/qwen3-coder", "supports_tools": True, "author_supported": True, "efforts": []},
        {"id": "vendor/chat", "supports_tools": True, "author_supported": False, "efforts": []},
    ]


@pytest.mark.parametrize("choice", ["local_mini", "openai"])
def test_model_route_put_forwards_choice_only(monkeypatch, choice):
    calls = []
    answer = dict(_ROUTE_BODY, choice=choice)
    client = _model_route_client(monkeypatch, _HarnessResponse(200, answer), calls)
    r = client.put("/api/tenant/model-route", json={"choice": choice},
                   headers={"X-Tenant-Id": "acme"})
    assert r.status_code == 200
    assert calls == [("PUT", "http://harness.test/model-route/acme", {"choice": choice})]
    assert r.json()["choice"] == choice


@pytest.mark.parametrize("payload", [{"choice": "gpt"}, {"choice": "claude", "extra": 1},
                                      {"choice": "gateway", "model": "x", "api_key": "synthetic"},
                                      {"choice": "gateway", "model": "x", "base_url": "https://example.invalid"},
                                      {"choice": "gateway", "model": "x", "preset": "invalid"}])
def test_model_route_put_rejects_unknown_choice(monkeypatch, payload):
    calls = []
    client = _model_route_client(monkeypatch, _HarnessResponse(200, _ROUTE_BODY), calls)
    r = client.put("/api/tenant/model-route", json=payload, headers={"X-Tenant-Id": "acme"})
    assert r.status_code == 422
    assert calls == []


def test_model_route_put_harness_conflict_is_409(monkeypatch):
    calls = []
    client = _model_route_client(
        monkeypatch,
        _HarnessResponse(409, {"error": {"code": "local_model_not_available"}}),
        calls,
    )
    r = client.put("/api/tenant/model-route", json={"choice": "local_mini"},
                   headers={"X-Tenant-Id": "acme"})
    assert r.status_code == 409
    body = r.json()
    assert body["error"]["error_code"] == "BAD_PARAMS"
    assert body["error"]["message"] == "the local model is not available on this deployment"


def test_model_route_routes_use_owner_dependency():
    routes = [r for r in tenant_router.router.routes if r.path in ("/api/tenant/model-route", "/api/tenant/model-route/models")]
    assert len(routes) == 3
    assert {m for r in routes for m in r.methods} == {"GET", "PUT"}
    for route in routes:
        assert any(dep.call is tenant_router._require_grant_owner for dep in route.dependant.dependencies)


@pytest.mark.parametrize("identity,allowed,status", [
    (_tenant, "", 403), (_tenant, "auth0|owner", 403),
    (_admin_tenant, "", 403), (_admin_tenant, "auth0|owner", 200),
])
def test_api_cost_all_requires_verified_admin(monkeypatch, identity, allowed, status):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import agent_ledger
    from routers import usage

    monkeypatch.setenv("LEAF_PLATFORM_ADMIN_SUBJECTS", allowed)
    monkeypatch.delenv("LEAF_STUDIO_COST_METER", raising=False)
    reads = []
    monkeypatch.setattr(agent_ledger, "cost_usage_rows",
                        lambda tenant, **kw: (reads.append(tenant) or [], False))
    app = FastAPI()
    app.include_router(usage.router)
    app.dependency_overrides[deps.require_active_tenant] = identity
    response = TestClient(app).get("/api/usage/cost/all")
    assert response.status_code == status
    assert reads == ([None] if status == 200 else [])
    assert "recent_turns" not in response.json()


def test_staging_free_grant_load_needs_staging_and_platform_admin_and_audits_in_txn(monkeypatch):
    """Money and authority path: 404 off staging, 403 for a non-admin, and the
    audit row is written through set_granted's own transaction."""
    from decimal import Decimal
    platform_link._load_platform()
    from leaf_platform import studio_credits

    org = "ec1d1d85-b9bf-4dc4-a870-50fd0517ccb9"
    req = tenant_router.FreeGrantLoadRequest(granted_usd="10.00", reason="operator 12-16: load test credit")
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_PLATFORM_ADMIN_SUBJECTS", "auth0|owner")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "production")
    with pytest.raises(HTTPException) as off:
        tenant_router.load_studio_free_grant(org, req, _admin_tenant())
    assert off.value.status_code == 404
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    with pytest.raises(HTTPException) as owner_only:
        tenant_router.load_studio_free_grant(org, req, _tenant())
    assert owner_only.value.status_code == 403
    # The rail-only allowlist admits an owner-bound subject without admin tier.
    monkeypatch.setenv("LEAF_STUDIO_GRANT_ADMIN_SUBJECTS", "auth0|owner")
    rail_tenant = _tenant()

    executed = []
    conn = SimpleNamespace(execute=lambda sql, params: executed.append((sql, params)))

    class _Db:
        def connection(self):
            class _Ctx:
                def __enter__(self_inner):
                    return conn

                def __exit__(self_inner, *exc):
                    return False
            return _Ctx()

    def fake_set_granted(c, principal, *, granted_usd, audit):
        assert c is conn and granted_usd == Decimal("10.000000")
        account = studio_credits.Account(principal, granted_usd, Decimal("1.000000"))
        audit(c, Decimal("1.000000"), account)
        return account

    monkeypatch.setattr(platform_link, "platform_db", lambda: _Db())
    monkeypatch.setattr(studio_credits, "set_granted", fake_set_granted)
    out = tenant_router.load_studio_free_grant(org, req, rail_tenant)
    assert out["granted_usd"] == "10.000000" and out["remaining_usd"] == "9.000000"
    assert len(executed) == 1 and "agent_gate_audit_events" in executed[0][0]
    event = executed[0][1][2].obj
    assert event["old_granted_usd"] == "1.000000" and event["new_granted_usd"] == "10.000000"
    assert event["actor_subject"] == "auth0|owner" and event["audit_id"] == out["audit_id"]
