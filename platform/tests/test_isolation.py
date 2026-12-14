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
