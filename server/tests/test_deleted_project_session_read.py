"""Regression tests for T-04: deleted parent project returns 404 session_not_found, never 500."""
from __future__ import annotations

import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import deps
from demo_actor import DemoActorUnavailable
import envelopes
import platform_link
from routers import agent as agent_router
from routers import checkpoints as checkpoints_router
from routers import sessions as sessions_router


def _build_client(monkeypatch: pytest.MonkeyPatch, tenant_id: str) -> TestClient:
    app = FastAPI()
    envelopes.install_error_handlers(app)
    app.include_router(sessions_router.router)
    app.include_router(checkpoints_router.router)
    app.include_router(agent_router.router)
    tenant_ctx = deps.TenantContext(
        tenant_id, org_id=tenant_id, subject="auth0|user-t04", authority_resolved=True,
    )
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant_ctx
    app.dependency_overrides[deps.require_tenant] = lambda: tenant_ctx
    monkeypatch.setenv("STUDIO_SESSION_DELETE", "1")
    return TestClient(app, raise_server_exceptions=False)


def _project_session(sid: str, org_id: str, project_id: str) -> dict:
    return {
        "session_id": sid,
        "tenant_id": f"project:{org_id}:{project_id}",
        "org_id": org_id,
        "project_id": project_id,
        "drawing_id": "drawing-1",
        "model": "sonnet",
        "last_seq": 3,
        "active_turn_id": None,
        "deleted_at": None,
    }


def test_deleted_project_session_routes_return_404_session_not_found(monkeypatch):
    org_id, project_id = str(uuid.uuid4()), str(uuid.uuid4())
    sid = "sess-deleted-proj-1"
    row = _project_session(sid, org_id, project_id)
    client = _build_client(monkeypatch, org_id)

    monkeypatch.setattr(
        sessions_router.session_store,
        "get_session",
        lambda key, *, include_deleted=False: row if key == sid else None,
    )
    monkeypatch.setattr(
        agent_router.session_store,
        "get_approval",
        lambda cid: {"confirmation_id": cid, "tenant_id": org_id, "session_id": sid},
    )

    def deleted_project(tenant, pid, *, write, binding=None):
        raise LookupError("project session is unavailable")

    monkeypatch.setattr(platform_link, "require_project_access", deleted_project)

    # Zero-oracle parity: deleted-project transcript 404 matches unknown-session 404.
    unknown_resp = client.get("/api/sessions/sess-does-not-exist/transcript")
    assert unknown_resp.status_code == 404
    assert unknown_resp.json()["error"]["error_code"] == "session_not_found"

    transcript_resp = client.get(f"/api/sessions/{sid}/transcript")
    assert transcript_resp.status_code == 404
    assert transcript_resp.json()["error"]["error_code"] == "session_not_found"

    # All other session & checkpoint endpoints must also return 404 session_not_found.
    for method, path, kwargs in (
        ("POST", f"/api/sessions/{sid}/messages", {"json": {"text": "hello"}}),
        ("POST", f"/api/sessions/{sid}/turns/t1/cancel", {}),
        ("GET", f"/api/sessions/{sid}/stream", {}),
        ("GET", f"/api/sessions/{sid}/checkpoints", {}),
        ("POST", f"/api/sessions/{sid}/checkpoints", {"json": {"label": "cp"}}),
        ("POST", f"/api/sessions/{sid}/checkpoints/cp1/restore", {}),
        ("GET", f"/api/agent/approvals/pending?session_id={sid}", {}),
    ):
        resp = client.request(method, path, **kwargs)
        assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}: {resp.text}"
        assert resp.json()["error"]["error_code"] == "session_not_found"

    approval_resp = client.post(
        "/api/agent/approvals/conf-12345678",
        json={"approved": True},
    )
    assert approval_resp.status_code == 404


def test_project_session_forbidden_preserves_exact_status(monkeypatch):
    org_id, project_id = str(uuid.uuid4()), str(uuid.uuid4())
    sid = "sess-forbidden-1"
    row = _project_session(sid, org_id, project_id)
    client = _build_client(monkeypatch, org_id)

    monkeypatch.setattr(
        sessions_router.session_store,
        "get_session",
        lambda key, *, include_deleted=False: row if key == sid else None,
    )

    def forbidden(tenant, pid, *, write, binding=None):
        raise platform_link.ProjectSessionForbidden("role denied")

    monkeypatch.setattr(platform_link, "require_project_access", forbidden)

    for method, path, kwargs in (
        ("GET", f"/api/sessions/{sid}/transcript", {}),
        ("POST", f"/api/sessions/{sid}/messages", {"json": {"text": "hello"}}),
        ("POST", f"/api/sessions/{sid}/turns/t1/cancel", {}),
        ("GET", f"/api/sessions/{sid}/stream", {}),
        ("GET", f"/api/sessions/{sid}/checkpoints", {}),
        ("GET", f"/api/agent/approvals/pending?session_id={sid}", {}),
    ):
        resp = client.request(method, path, **kwargs)
        assert resp.status_code == 403, f"{method} {path} returned {resp.status_code}: {resp.text}"

    # Delete collapses ProjectSessionForbidden to 404 (no existence leak).
    delete_resp = client.delete(f"/api/sessions/{sid}")
    assert delete_resp.status_code == 404
    assert delete_resp.json()["error"]["error_code"] == "session_not_found"


def test_store_outage_and_demo_unavailable_fail_closed(monkeypatch):
    org_id, project_id = str(uuid.uuid4()), str(uuid.uuid4())
    sid = "sess-outage-1"
    row = _project_session(sid, org_id, project_id)
    client = _build_client(monkeypatch, org_id)

    monkeypatch.setattr(
        sessions_router.session_store,
        "get_session",
        lambda key, *, include_deleted=False: row if key == sid else None,
    )

    # Genuine DB outage must never be swallowed as 404.
    def db_down(tenant, pid, *, write, binding=None):
        raise RuntimeError("platform database unavailable")

    monkeypatch.setattr(platform_link, "require_project_access", db_down)
    with pytest.raises(RuntimeError, match="platform database unavailable"):
        platform_link.require_project_session_access(row, org_id, write=False)
    resp = client.get(f"/api/sessions/{sid}/transcript")
    assert resp.status_code == 500
    assert resp.json()["error"]["error_code"] == envelopes.ErrorCode.INTERNAL

    # DemoActorUnavailable must propagate and fail closed with 503 on list_sessions.
    def demo_down(tenant, pid, *, write, binding=None):
        raise DemoActorUnavailable("demo store unavailable")

    monkeypatch.setattr(platform_link, "require_project_access", demo_down)
    monkeypatch.setattr(platform_link, "resolve_caller_binding", lambda _t: object())
    monkeypatch.setattr(
        sessions_router.session_store,
        "list_sessions",
        lambda *a, **kw: ([row], None),
    )
    with pytest.raises(DemoActorUnavailable):
        platform_link.require_project_session_access(row, org_id, write=False)
    list_resp = client.get("/api/sessions")
    assert list_resp.status_code == 503
