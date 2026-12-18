"""Cross-org isolation (acceptance criterion #2).

Org A owns P_A, org B owns P_B. Every read scoped to B returns exactly P_B and
never P_A; a direct GET /api/projects/{P_A} under org-B context returns HTTP 404
(NOT 403 — no existence leak).
"""
from uuid import UUID, uuid4

import pytest

from leaf_platform import db, project_lifecycle as lifecycle
import leaf_platform.store as store


def test_store_reads_are_org_isolated(make_org):
    org_a = make_org(name="Org A")
    org_b = make_org(name="Org B")
    p_a = store.create_project(org_a.org_id, "A project")
    p_b = store.create_project(org_b.org_id, "B project")

    # B sees only its own project
    b_projects = store.list_projects(org_b.org_id)
    assert [p.project_id for p in b_projects] == [p_b.project_id]

    # A sees only its own project
    a_projects = store.list_projects(org_a.org_id)
    assert [p.project_id for p in a_projects] == [p_a.project_id]

    # B cannot fetch A's project -> None (API turns this into 404)
    assert store.get_project(org_b.org_id, p_a.project_id) is None
    # sanity: A can fetch its own
    assert store.get_project(org_a.org_id, p_a.project_id) is not None


def test_api_cross_org_get_is_404_not_403(client, make_org):
    org_a = make_org(name="Org A")
    org_b = make_org(name="Org B")
    p_a = store.create_project(org_a.org_id, "A project")

    hdr_a = {"X-Org-Id": str(org_a.org_id)}
    hdr_b = {"X-Org-Id": str(org_b.org_id)}

    # owner can open it
    r_owner = client.get(f"/api/projects/{p_a.project_id}", headers=hdr_a)
    assert r_owner.status_code == 200

    # other org gets 404 (never 403) — no existence leak
    r_other = client.get(f"/api/projects/{p_a.project_id}", headers=hdr_b)
    assert r_other.status_code == 404
    assert r_other.status_code != 403

    # and B's list never contains A's project
    r_list = client.get("/api/projects", headers=hdr_b)
    assert r_list.status_code == 200
    ids = [p["project_id"] for p in r_list.json()["projects"]]
    assert str(p_a.project_id) not in ids


def test_retained_plugin_history(monkeypatch):
    org, project, actor = uuid4(), uuid4(), uuid4()
    path = lifecycle.PLUGIN_SOURCE_PATH
    with db.connection() as conn, conn.transaction(force_rollback=True):
        # Inherit the migrated columns and defaults. The temporary copy has no
        # tenant foreign keys, so it cannot touch any existing project data.
        conn.execute("CREATE TEMP TABLE project_files (LIKE project_files INCLUDING DEFAULTS) ON COMMIT DROP")
        conn.execute(
            "ALTER TABLE pg_temp.project_files ADD CONSTRAINT project_files_scope_path_unique "
            "UNIQUE (org_id, project_id, path)"
        )
        monkeypatch.setattr(lifecycle, "run_transaction", lambda fn, **kw: fn(conn))
        monkeypatch.setattr(lifecycle, "_project_row", lambda *a, **kw: None)
        monkeypatch.setattr(lifecycle, "_receipt_replay", lambda *a: None)
        monkeypatch.setattr(lifecycle, "_write_receipt", lambda *args: args[-1])

        def role(cur, tenant, workspace, binding, **kwargs):
            if binding != actor:
                raise lifecycle.LifecycleForbidden()
            return "editor"

        monkeypatch.setattr(lifecycle, "_require_project_role", role)

        def save(rev, name=path, expected_file_id=None):
            return lifecycle.put_project_file(
                org, project, actor, path=name, media_type="application/json",
                content=str(rev + 1), idempotency_key=str(uuid4()),
                expected_revision=rev, expected_file_id=expected_file_id,
            )["file"]

        def read(tenant=org, workspace=project, binding=actor, **kwargs):
            return lifecycle.get_project_file_by_path(
                tenant, workspace, binding, path=path, **kwargs
            )["file"]

        revision = lifecycle.get_plugin_source_revision
        assert revision(org, project, actor) is None
        fid = UUID(save(0)["file_id"])
        for rev in range(1, 13):
            save(rev, expected_file_id=fid)
        with pytest.raises(lifecycle.LifecycleConflict):
            save(12)
        assert read()["prior_revisions"] == list(range(12, 2, -1))
        assert revision(org, project, actor) == 13
        assert revision(uuid4(), project, actor) is None
        assert revision(org, uuid4(), actor) is None
        with pytest.raises(lifecycle.LifecycleForbidden):
            revision(org, project, uuid4())
        history = {"history_file": fid, "history_revision": 3}
        assert read(**history)["content"] == "3"
        assert read(history_file=fid, history_revision=2) is None
        assert read(tenant=uuid4(), **history) is None
        assert read(workspace=uuid4(), **history) is None
        with pytest.raises(lifecycle.LifecycleForbidden):
            read(binding=uuid4(), **history)
        save(0, "other.txt")
        save(1, "other.txt")
        assert conn.execute(
            "SELECT cardinality(plugin_history) AS n FROM project_files WHERE path='other.txt'"
        ).fetchone()["n"] == 0
        lifecycle.delete_project_file(
            org, project, actor, file_id=fid, idempotency_key=str(uuid4())
        )
        save(0)
        assert read()["prior_revisions"] == []
        assert read(**history) is None
        with pytest.raises(lifecycle.LifecycleConflict):
            save(1, expected_file_id=fid)
        # Real revisions build history; byte-identical saves bump the revision only.
        for rev in range(1, 4):
            save(rev)
        before = read()
        assert before["prior_revisions"] == [3, 2, 1]
        for offset in range(3):
            saved = lifecycle.put_project_file(
                org, project, actor, path=path, media_type="application/json",
                content=before["content"], idempotency_key=str(uuid4()),
                expected_revision=before["revision"] + offset,
            )["file"]
            assert saved["revision"] == before["revision"] + offset + 1
        assert read()["prior_revisions"] == before["prior_revisions"]


def test_project_create_receipt_is_org_scoped(client, make_org, monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")

    def headers(org_id):
        actor = store.create_identity_binding(org_id, "auth0", str(uuid4()))
        return {"X-Org-Id": str(org_id), "X-Actor-Binding-Id": str(actor.binding_id),
                "Idempotency-Key": "create-once"}

    org = make_org().org_id
    own = headers(org)
    other = headers(make_org().org_id)
    path = "/api/projects"
    body = {"name": "New project"}
    first = client.post(path, headers=own, json=body)
    assert first.status_code == 200
    result = first.json()
    assert result["created"] is True and result["replayed"] is False
    assert client.post(path, headers=own, json=body).json() == {**result, "replayed": True}
    assert client.post(path, headers=own, json={"name": "Changed"}).status_code == 409
    assert [str(p.project_id) for p in store.list_projects(org)] == [result["project"]["project_id"]]

    separate = client.post(path, headers=other, json=body).json()
    assert separate["replayed"] is False
    assert separate["project"]["org_id"] == other["X-Org-Id"]
    assert separate["project"]["project_id"] != result["project"]["project_id"]


def test_project_create_requires_actor_and_commits_only_with_receipt(client, make_org, monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    org = make_org().org_id
    headers = {"X-Org-Id": str(org), "Idempotency-Key": "atomic-create"}
    path = "/api/projects"
    assert client.post(path, headers=headers, json={"name": "Unbound"}).status_code == 400

    actor = store.create_identity_binding(org, "auth0", str(uuid4()))
    headers["X-Actor-Binding-Id"] = str(actor.binding_id)
    # Receipt sanitization runs after the project and membership inserts.
    rejected = client.post(path, headers=headers, json={"name": "Bea" + "rer placeholder"})
    assert rejected.status_code == 422
    assert store.list_projects(org) == []
    retry = client.post(path, headers=headers, json={"name": "Safe project"})
    assert retry.status_code == 200
    assert retry.json()["created"] is True


def test_project_create_without_key_keeps_name_lookup(client, make_org, monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    headers = {"X-Org-Id": str(make_org().org_id)}
    body = {"name": "Existing project"}
    first = client.post("/api/projects", headers=headers, json=body).json()
    assert set(first) == {"project", "created"}
    assert first["created"] is True
    again = client.post("/api/projects", headers=headers, json=body).json()
    assert again == {**first, "created": False}
