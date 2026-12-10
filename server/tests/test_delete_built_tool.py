"""Delete a built, unpublished tool: authz, tenant isolation, published refusal,
project-plugin reference refusal, audit tombstone and idempotency."""
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import customization_service
import deps
from customization_authority import TenantBinding
from customization_models import ChangeState
from customization_postgres_store import PostgresCustomizationStore
from customization_service import CustomizationService
from customization_store import SQLiteCustomizationStore
from routers import author as author_router

TENANT = "tenant-a"
OTHER = "tenant-b"
AUTHOR = "auth0|alice"


class _Tenant(SimpleNamespace):
    def __str__(self) -> str:
        return self.tenant_id


def _change(store, tenant=TENANT, key="k1"):
    row = store.create_change_set(
        tenant_id=tenant, idempotency_key=key, base_commit="a" * 40,
        desired_platform_release="r1", workspace_contract_digest="b" * 64,
        author_subject=AUTHOR,
    )
    return row


def _staged(store, path, tenant=TENANT, key="k1"):
    row = _change(store, tenant, key)
    row = store.transition(tenant_id=tenant, change_set_id=row.change_set_id,
                           next_state=ChangeState.STAGING, expected_version=row.version,
                           idempotency_key=f"{key}-staging")
    row = store.transition(tenant_id=tenant, change_set_id=row.change_set_id,
                           next_state=ChangeState.STAGED, expected_version=row.version,
                           idempotency_key=f"{key}-staged")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE customization_change_sets SET staged_commit = ?, catalog_digest = ? "
                     "WHERE change_set_id = ?", ("c" * 40, "d" * 64, row.change_set_id))
    return store.get_change_set(tenant_id=tenant, change_set_id=row.change_set_id)


def _advance(store, row, *states):
    for state in states:
        row = store.transition(tenant_id=row.tenant_id, change_set_id=row.change_set_id,
                               next_state=state, expected_version=row.version,
                               idempotency_key=f"{row.change_set_id}-{state.value}",
                               approver_subject="auth0|bob" if state is ChangeState.APPROVED else None)
    return row


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "customization.db"
    store = SQLiteCustomizationStore(path)
    service = CustomizationService(store)
    # The staged read model reads the tenant tool repo; these tests only need its shape.
    monkeypatch.setattr(service, "_raw_receipt", lambda change: {"change_set_id": change.change_set_id})
    monkeypatch.setattr(service, "_staged_tool", lambda change: {"name": "integration-smoke", "version": "1.0.0"})
    monkeypatch.setattr(service, "_decorate_stage_tool", lambda change, tool: tool)
    monkeypatch.setattr(service, "_stage_model", lambda change: None)
    role = {"value": "owner"}
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, role["value"], True))
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    author_router._review_calls.clear()
    tenant = {"value": _Tenant(tenant_id=TENANT, subject=AUTHOR)}
    app = FastAPI()
    app.include_router(author_router.router)
    app.dependency_overrides[deps.require_tenant] = lambda: tenant["value"]
    return SimpleNamespace(store=store, service=service, path=path, role=role,
                           tenant=tenant, client=TestClient(app))


def _delete(env, change_set_id):
    return env.client.post(f"/api/author/stages/{change_set_id}/delete")


def test_owner_deletes_staged_tool_with_audit_and_idempotent_repeat(env):
    row = _staged(env.store, env.path)
    before = env.service.stage_status(tenant=env.tenant["value"], change_set_id=row.change_set_id)
    assert before["status"] == "staged" and before["deletable"] is True

    first = _delete(env, row.change_set_id)
    assert first.status_code == 200
    assert first.json() == {"contract": "leaf.customization-stage-delete.v1",
                            "change_set_id": row.change_set_id, "deleted": True,
                            "already_deleted": False}
    after = env.store.get_change_set(tenant_id=TENANT, change_set_id=row.change_set_id)
    assert after.state is ChangeState.REJECTED
    events = [e for e in env.store.audit_events(tenant_id=TENANT, change_set_id=row.change_set_id)
              if e.reason_code == "tool_deleted"]
    assert len(events) == 1 and events[0].prior_state is ChangeState.STAGED

    second = _delete(env, row.change_set_id)
    assert second.status_code == 200 and second.json()["already_deleted"] is True
    assert len([e for e in env.store.audit_events(tenant_id=TENANT, change_set_id=row.change_set_id)
                if e.reason_code == "tool_deleted"]) == 1

    status = env.service.stage_status(tenant=env.tenant["value"], change_set_id=row.change_set_id)
    assert status["status"] == "deleted" and "receipt" not in status and "deletable" not in status


@pytest.mark.parametrize("role", ["reviewer", "viewer"])
def test_non_owner_editor_roles_are_refused(env, role):
    row = _staged(env.store, env.path)
    env.role["value"] = role
    response = _delete(env, row.change_set_id)
    assert response.status_code == 403 and response.json()["reason_code"] == "tenant_role_denied"
    assert env.store.get_change_set(tenant_id=TENANT, change_set_id=row.change_set_id).state is ChangeState.STAGED
    assert "deletable" not in env.service.stage_status(tenant=env.tenant["value"], change_set_id=row.change_set_id)


def test_editor_may_delete(env):
    row = _staged(env.store, env.path)
    env.role["value"] = "editor"
    assert _delete(env, row.change_set_id).status_code == 200


def test_other_tenant_cannot_see_or_delete(env):
    row = _staged(env.store, env.path)
    env.tenant["value"] = _Tenant(tenant_id=OTHER, subject="auth0|mallory")
    response = _delete(env, row.change_set_id)
    assert response.status_code == 404 and response.json()["reason_code"] == "change_set_not_found"
    assert env.store.get_change_set(tenant_id=TENANT, change_set_id=row.change_set_id).state is ChangeState.STAGED


@pytest.mark.parametrize("states,reason", [
    ((ChangeState.AWAITING_APPROVAL,), "tool_publication_pending"),
    ((ChangeState.AWAITING_APPROVAL, ChangeState.APPROVED, ChangeState.PUBLISHING,
      ChangeState.PUBLISHED), "tool_published"),
])
def test_published_or_publishing_tools_are_refused(env, states, reason):
    row = _advance(env.store, _staged(env.store, env.path), *states)
    response = _delete(env, row.change_set_id)
    assert response.status_code == 409 and response.json()["reason_code"] == reason
    assert env.store.get_change_set(tenant_id=TENANT, change_set_id=row.change_set_id).state is states[-1]


def test_queued_build_is_refused_with_withdraw_hint(env):
    row = _change(env.store)
    response = _delete(env, row.change_set_id)
    assert response.status_code == 409 and response.json()["reason_code"] == "tool_build_in_progress"


def test_pending_publication_request_refuses_until_denied(env):
    row = _staged(env.store, env.path)
    env.store.get_or_create_publication_request(tenant_id=TENANT, change_set_id=row.change_set_id)
    response = _delete(env, row.change_set_id)
    assert response.status_code == 409 and response.json()["reason_code"] == "tool_publication_pending"
    env.store.deny_publication_request(tenant_id=TENANT, change_set_id=row.change_set_id,
                                       reason_code="review_denied")
    assert _delete(env, row.change_set_id).status_code == 200


def test_project_plugin_reference_refuses(env, monkeypatch):
    row = _staged(env.store, env.path)
    monkeypatch.setattr(SQLiteCustomizationStore, "_project_plugin_references",
                        lambda self, conn, tenant_id, change_set_id: 1)
    response = _delete(env, row.change_set_id)
    assert response.status_code == 409 and response.json()["reason_code"] == "tool_in_use"
    assert env.store.get_change_set(tenant_id=TENANT, change_set_id=row.change_set_id).state is ChangeState.STAGED


def test_postgres_reference_query_is_tenant_scoped():
    seen = {}

    class _Conn:
        def execute(self, sql, params):
            seen["sql"], seen["params"] = sql, params
            return SimpleNamespace(fetchone=lambda: {"n": 2})

    count = PostgresCustomizationStore._project_plugin_references(
        object.__new__(PostgresCustomizationStore), _Conn(), TENANT, "cs-1")
    assert count == 2
    assert "org_id::text = ?" in seen["sql"] and "deleted_at IS NULL" in seen["sql"]
    assert seen["params"] == (TENANT, "cs-1")


def test_invalid_change_set_id_is_rejected(env):
    assert _delete(env, "not-a-uuid").status_code == 422
