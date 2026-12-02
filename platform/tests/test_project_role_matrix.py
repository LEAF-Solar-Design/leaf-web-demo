"""Project owner authority and last-owner invariants against PostgreSQL."""
import uuid
from types import SimpleNamespace

import pytest

from leaf_platform import access, store
from leaf_platform.db import cursor


def _headers(matrix, actor, *, key=None):
    return {
        "X-Org-Id": str(matrix.org_id),
        "X-Actor-Binding-Id": str(matrix.actors[actor].binding_id),
        "Idempotency-Key": key or str(uuid.uuid4()),
    }


def _invite(client, matrix, actor, target, role, *, key=None):
    return client.post(
        f"/api/projects/{matrix.project_id}/members",
        headers=_headers(matrix, actor, key=key),
        json={"binding_id": str(matrix.actors[target].binding_id), "role": role},
    )


def _revoke(client, matrix, actor, target, *, key=None):
    return client.delete(
        f"/api/projects/{matrix.project_id}/members/{matrix.members[target]}",
        headers=_headers(matrix, actor, key=key),
    )


def _members(matrix):
    with cursor() as cur:
        cur.execute(
            "SELECT membership_id, binding_id, role, status, revoked_at "
            "FROM project_member_bindings WHERE org_id = %s AND project_id = %s "
            "ORDER BY membership_id",
            (matrix.org_id, matrix.project_id),
        )
        return cur.fetchall()


def _files(matrix):
    with cursor() as cur:
        cur.execute(
            "SELECT file_id, path, content, revision FROM project_files "
            "WHERE org_id = %s AND project_id = %s ORDER BY file_id",
            (matrix.org_id, matrix.project_id),
        )
        return cur.fetchall()


@pytest.fixture
def matrix(client, make_org, monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    org = make_org(f"Role matrix {uuid.uuid4()}")
    actors = {
        name: store.create_identity_binding(
            org.org_id, "auth0", f"auth0|matrix-{name}-{uuid.uuid4()}",
            role="owner" if name == "tenant_owner" else "editor",
        )
        for name in ("owner", "tenant_owner", "editor", "reviewer", "reader", "outsider")
    }
    matrix = SimpleNamespace(org_id=org.org_id, actors=actors, members={})
    created = client.post(
        "/api/projects/blank", json={"name": f"Matrix project {uuid.uuid4()}"},
        headers=_headers(matrix, "owner"),
    )
    assert created.status_code == 201, created.text
    matrix.project_id = created.json()["project"]["project_id"]
    # Creation inherits the tenant role. Establish the project-owner/tenant-editor
    # case directly without changing the out-of-scope project creation policy.
    with cursor() as cur:
        cur.execute(
            "UPDATE project_member_bindings SET role = 'owner' "
            "WHERE org_id = %s AND project_id = %s AND binding_id = %s "
            "AND status = 'active' RETURNING membership_id",
            (matrix.org_id, matrix.project_id, actors["owner"].binding_id),
        )
        matrix.members["owner"] = str(cur.fetchone()["membership_id"])
    for name, role in (
        ("tenant_owner", "editor"), ("editor", "editor"),
        ("reviewer", "reviewer"), ("reader", "read_only"),
    ):
        invited = _invite(client, matrix, "owner", name, role)
        assert invited.status_code == 201, invited.text
        matrix.members[name] = invited.json()["member"]["membership_id"]
    return matrix


def test_editor_cannot_demote_or_revoke_privileged_members(client, matrix):
    before = _members(matrix)
    for target in ("owner", "tenant_owner"):
        response = _invite(client, matrix, "editor", target, "read_only")
        assert response.status_code == 403, response.text
        assert _members(matrix) == before
        response = _revoke(client, matrix, "editor", target)
        assert response.status_code == 403, response.text
        assert _members(matrix) == before
    for role in ("owner", "editor"):
        response = _invite(client, matrix, "editor", "outsider", role)
        assert response.status_code == 403, response.text
        assert _members(matrix) == before


@pytest.mark.parametrize("actor", ["reviewer", "reader", "outsider"])
def test_non_writers_cannot_invite(client, matrix, actor):
    before = _members(matrix)
    response = _invite(client, matrix, actor, "outsider", "reviewer")
    assert response.status_code == 403, response.text
    assert _members(matrix) == before


def test_editor_can_invite_and_change_low_privilege_members(client, matrix):
    key = str(uuid.uuid4())
    invited = _invite(client, matrix, "editor", "outsider", "reviewer", key=key)
    assert invited.status_code == 201, invited.text
    replay = _invite(client, matrix, "editor", "outsider", "reviewer", key=key)
    assert replay.status_code == 201, replay.text
    assert replay.json()["replayed"] is True
    for role in ("read_only", "reviewer"):
        changed = _invite(client, matrix, "editor", "outsider", role)
        assert changed.status_code == 201, changed.text
        assert changed.json()["member"]["role"] == role


def test_project_and_tenant_owners_can_manage_editors(client, matrix):
    for role in ("read_only", "editor"):
        changed = _invite(client, matrix, "owner", "editor", role)
        assert changed.status_code == 201, changed.text
        assert changed.json()["member"]["role"] == role
    granted = _invite(client, matrix, "tenant_owner", "outsider", "editor")
    assert granted.status_code == 201, granted.text
    matrix.members["outsider"] = granted.json()["member"]["membership_id"]
    revoked = _revoke(client, matrix, "tenant_owner", "outsider")
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["member"]["status"] == "revoked"


def test_tenant_owner_without_project_membership_keeps_existing_gates(client, matrix):
    revoked = _revoke(client, matrix, "owner", "tenant_owner")
    assert revoked.status_code == 200, revoked.text
    before = _members(matrix)
    invited = _invite(client, matrix, "tenant_owner", "outsider", "reviewer")
    assert invited.status_code == 403, invited.text
    reset = client.post(
        f"/api/projects/{matrix.project_id}/reset", headers=_headers(matrix, "tenant_owner"),
    )
    assert reset.status_code == 403, reset.text
    assert _members(matrix) == before


def test_project_must_keep_an_active_owner(client, matrix):
    before = _members(matrix)
    for response in (
        _invite(client, matrix, "owner", "owner", "editor"),
        _revoke(client, matrix, "owner", "owner"),
        _invite(client, matrix, "tenant_owner", "owner", "read_only"),
        _revoke(client, matrix, "tenant_owner", "owner"),
    ):
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "a project must keep at least one owner"
        assert _members(matrix) == before
    promoted = _invite(client, matrix, "owner", "editor", "owner")
    assert promoted.status_code == 201, promoted.text
    demoted = _invite(client, matrix, "owner", "owner", "editor")
    assert demoted.status_code == 201, demoted.text
    rows = _members(matrix)
    owners = [row for row in rows if row["role"] == "owner" and row["status"] == "active"]
    assert len(owners) == 1
    assert owners[0]["binding_id"] == matrix.actors["editor"].binding_id
    response = _revoke(client, matrix, "editor", "editor")
    assert response.status_code == 409, response.text
    assert _members(matrix) == rows


def test_owner_revocation_with_another_owner_and_duplicate_revocation(client, matrix):
    assert _invite(client, matrix, "owner", "editor", "owner").status_code == 201
    key = str(uuid.uuid4())
    revoked = _revoke(client, matrix, "editor", "owner", key=key)
    assert revoked.status_code == 200, revoked.text
    before = _members(matrix)
    replay = _revoke(client, matrix, "editor", "owner", key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["replayed"] is True
    duplicate = _revoke(client, matrix, "editor", "owner")
    assert duplicate.status_code == 200, duplicate.text
    assert _members(matrix) == before


@pytest.mark.parametrize("actor", ["owner", "tenant_owner"])
def test_reset_requires_owner_authority_and_preserves_files_on_refusal(client, matrix, actor):
    written = client.put(
        f"/api/projects/{matrix.project_id}/files",
        headers=_headers(matrix, "owner"),
        json={"path": "keep.txt", "media_type": "text/plain", "content": "keep me"},
    )
    assert written.status_code == 200, written.text
    before = _files(matrix)
    assert len(before) == 1
    for denied in ("editor", "reviewer", "reader", "outsider"):
        response = client.post(
            f"/api/projects/{matrix.project_id}/reset", headers=_headers(matrix, denied),
        )
        assert response.status_code == 403, response.text
        assert _files(matrix) == before
    key = str(uuid.uuid4())
    response = client.post(
        f"/api/projects/{matrix.project_id}/reset", headers=_headers(matrix, actor, key=key),
    )
    assert response.status_code == 200, response.text
    assert response.json()["deleted_file_count"] == 1
    assert _files(matrix) == []
    replay = client.post(
        f"/api/projects/{matrix.project_id}/reset", headers=_headers(matrix, actor, key=key),
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["replayed"] is True
    assert replay.json()["deleted_file_count"] == 1


def test_share_grants_require_project_or_workspace_owner(matrix):
    org_id, project_id = matrix.org_id, uuid.UUID(matrix.project_id)
    for actor in ("editor", "reviewer", "reader", "outsider"):
        with pytest.raises(PermissionError, match="project owner or workspace owner is required"):
            access.create_project_share_grant(org_id, project_id, matrix.actors[actor].binding_id)
    for actor in ("owner", "tenant_owner"):
        grant = access.create_project_share_grant(
            org_id, project_id, matrix.actors[actor].binding_id,
        )
        assert access.resolve_project_share_token(grant["token"]) is not None
        for denied in ("editor", "reviewer", "reader", "outsider"):
            with pytest.raises(PermissionError):
                access.revoke_project_share_grant(
                    org_id, project_id, uuid.UUID(grant["grant_id"]),
                    matrix.actors[denied].binding_id,
                )
            assert access.resolve_project_share_token(grant["token"]) is not None
        assert access.revoke_project_share_grant(
            org_id, project_id, uuid.UUID(grant["grant_id"]), matrix.actors[actor].binding_id,
        ) == "revoked"
