"""Run real project file SQL in a disposable schema without creating identities."""
from uuid import UUID, uuid4

import pytest

from leaf_platform import project_lifecycle as lifecycle


def test_retained_plugin_history(pg_isolated_schema, monkeypatch):
    org, project, actor = uuid4(), uuid4(), uuid4()
    path = lifecycle.PLUGIN_SOURCE_PATH
    with pg_isolated_schema.connect() as conn:
        # Inherit the migrated columns and defaults. The temporary copy has no
        # tenant foreign keys, so it cannot touch any existing project data.
        conn.execute("CREATE TEMP TABLE project_files (LIKE project_files INCLUDING DEFAULTS)")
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

        fid = UUID(save(0)["file_id"])
        for rev in range(1, 13):
            save(rev, expected_file_id=fid)
        with pytest.raises(lifecycle.LifecycleConflict):
            save(12)
        assert read()["prior_revisions"] == list(range(12, 2, -1))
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
