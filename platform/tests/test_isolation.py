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


@pytest.mark.usefixtures("make_org")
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


@pytest.fixture
def template_workspace(make_org, monkeypatch):
    import write_loop

    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    blobs = {}

    class Backend:
        def __init__(self, org):
            self.org = org

        def put_if_absent_or_verify(self, key, data):
            assert key.startswith(f"tenants/{self.org}/projects/")
            assert key not in blobs
            blobs[key] = data

    monkeypatch.setattr(write_loop, "upload_backend_for_tenant", Backend)

    def headers():
        org = make_org().org_id
        actor = store.create_identity_binding(org, "auth0", str(uuid4()))
        return {"X-Org-Id": str(org), "X-Actor-Binding-Id": str(actor.binding_id),
                "Idempotency-Key": "copy-once"}

    return headers, blobs


def test_template_receipt_and_drawing_are_org_scoped(client, template_workspace):
    headers, blobs = template_workspace
    own, other = headers(), headers()
    path = "/api/projects/from-template"
    body = {"template_id": "example-place-blocks"}
    assert client.post(path, headers=own, json={"template_id": "../unknown"}).status_code == 404
    first = client.post(path, headers=own, json=body)
    assert first.status_code == 200
    result = first.json()
    project = result["project"]
    assert project["name"] == "Example: Place blocks"
    assert client.post(path, headers=own, json=body).json() == {**result, "replayed": True}
    assert client.post(path, headers=own, json={"template_id": "example-draft-supply"}).status_code == 409
    assert client.post("/api/projects", headers=own, json={"name": project["name"]}).status_code == 409
    assert len(blobs) == 2
    assert len(store.list_projects(UUID(own["X-Org-Id"]))) == 1
    tools_listing = client.get(f"/api/projects/{project['project_id']}/built-tools", headers=own).json()
    seeded_tool, = tools_listing["built_tools"]
    assert seeded_tool["tool_id"] == tools_listing["active_tool_id"]
    assert seeded_tool["version"] == "v1"
    assert seeded_tool["manifest"]["target"] == "branch"
    assert seeded_tool["manifest"]["from_template"] is True
    assert ":" not in seeded_tool["source_ref"]
    assert UUID(seeded_tool["source_ref"])

    separate = client.post(path, headers=other, json=body).json()["project"]
    assert separate["project_id"] != project["project_id"]
    assert separate["name"] == project["name"]
    assert separate["org_id"] == other["X-Org-Id"]
    with db.connection() as conn:
        for copy in (project, separate):
            rows = conn.execute(
                "SELECT seq, oss_object, intake_ref FROM drawing_versions WHERE org_id=%s AND project_id=%s",
                (UUID(copy["org_id"]), UUID(copy["project_id"])),
            ).fetchall()
            version, = rows
            assert version["seq"] == 1
            assert f"/projects/{copy['project_id']}/" in version["oss_object"]
            assert b"$INSUNITS\r\n70\r\n4\r\n" in blobs[version["oss_object"]]
            assert b"S-GRID" in blobs[version["intake_ref"]]
    for suffix in (2, 3):
        response = client.post(path, headers={**own, "Idempotency-Key": f"copy-{suffix}"}, json=body)
        assert response.json()["project"]["name"] == f"Example: Place blocks ({suffix})"


@pytest.fixture
def template_with_build(monkeypatch):
    import hashlib
    import json

    from leaf_platform import example_templates

    bundle = example_templates.get("example-draft-supply")
    text = "fixture source"
    summary = "Fixture checks passed"
    bundle["build"] = {
        "name": "Supply", "manifest": {"target": "autocad"},
        "files": [{"path": "source.txt", "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest()}],
        "test_evidence": {"status": "passed", "summary": summary,
                          "sha256": hashlib.sha256(summary.encode()).hexdigest()},
    }
    validated = example_templates._Bundle.model_validate_json(json.dumps(bundle))
    monkeypatch.setitem(example_templates._BUNDLES, bundle["template_id"], validated)
    return bundle


def test_template_build_is_active_and_copied_once(client, template_workspace, template_with_build):
    headers, blobs = template_workspace
    own = headers()
    body = {"template_id": template_with_build["template_id"]}
    path = "/api/projects/from-template"
    result = client.post(path, headers=own, json=body).json()
    assert client.post(path, headers=own, json=body).json() == {**result, "replayed": True}
    project_id = result["project"]["project_id"]
    tools = f"/api/projects/{project_id}/built-tools"
    assert client.get(tools, headers=headers()).status_code == 404
    listing = client.get(tools, headers=own).json()
    tool, = listing["built_tools"]
    assert tool["tool_id"] == listing["active_tool_id"]
    assert tool["version"] == "v1"
    assert tool["manifest"] == {"target": "autocad", "from_template": True,
                                "test_evidence": template_with_build["build"]["test_evidence"]}
    saved = lifecycle.get_project_file_by_path(
        UUID(own["X-Org-Id"]), UUID(project_id), UUID(own["X-Actor-Binding-Id"]), path="source.txt",
    )["file"]
    assert saved["revision"] == 1 and saved["content"] == "fixture source"
    assert any(b"$INSUNITS\r\n70\r\n6\r\n" in data for data in blobs.values())


def test_template_copy_rolls_back_before_receipt(client, template_workspace, template_with_build, monkeypatch):
    headers, _ = template_workspace
    own = headers()
    path = "/api/projects/from-template"
    body = {"template_id": template_with_build["template_id"]}
    write = lifecycle._write_receipt

    def fail_create(cur, org, project, actor, action, *args):
        if action == "project_created":
            raise ValueError("failed after copying drawing and build")
        return write(cur, org, project, actor, action, *args)

    with monkeypatch.context() as failure:
        failure.setattr(lifecycle, "_write_receipt", fail_create)
        response = client.post(path, headers=own, json=body)
        assert response.status_code == 422
        assert response.json()["detail"] == "failed after copying drawing and build"
    assert store.list_projects(UUID(own["X-Org-Id"])) == []
    assert client.post(path, headers=own, json=body).json()["created"] is True


def test_server_templates_ship_finished_autocad_builds():
    import hashlib
    import json

    from leaf_platform import example_templates

    for template_id in ("example-place-blocks", "example-draft-supply"):
        bundle = example_templates.get(template_id)
        assert bundle is not None, template_id
        build = bundle["build"]
        assert build is not None, f"{template_id} must ship a finished v1 build"
        manifest = build["manifest"]
        assert manifest["target"] == "branch"
        assert manifest["tool_name"] == build["name"]
        assert manifest["entry"] == "main.csx"
        assert manifest["status"] == "compile_checked"
        assert isinstance(manifest.get("prompt_summary"), str) and manifest["prompt_summary"].strip()
        files = {f["path"]: f for f in build["files"]}
        assert {"tool.json", "main.csx"} <= set(files)
        for f in build["files"]:
            assert hashlib.sha256(f["text"].encode("utf-8")).hexdigest() == f["sha256"]
        tool_json = json.loads(files["tool.json"]["text"])
        assert tool_json["name"] == build["name"]
        assert tool_json["entry"] == "main.csx"
        assert isinstance(tool_json.get("params"), dict)
        assert "drawing.write" in tool_json.get("capabilities", [])
        assert build["test_evidence"]["status"] == "passed"
        assert len(build["test_evidence"]["sha256"]) == 64


def test_template_stage_manifest_and_test_run_are_org_scoped(client, template_workspace, monkeypatch):
    import pathlib
    import re
    import sys

    from fastapi import FastAPI, Header
    from fastapi.testclient import TestClient

    server_dir = str(pathlib.Path(__file__).resolve().parents[2] / "server")
    if server_dir not in sys.path:
        sys.path.append(server_dir)

    import customization_service
    import deps as server_deps
    from routers import author as author_router

    headers, _ = template_workspace
    own, other = headers(), headers()
    created = client.post(
        "/api/projects/from-template", headers=own, json={"template_id": "example-place-blocks"},
    )
    assert created.status_code == 200
    project_id = created.json()["project"]["project_id"]
    seeded_tool, = client.get(f"/api/projects/{project_id}/built-tools", headers=own).json()["built_tools"]
    cs_id = seeded_tool["source_ref"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cs_id) and ":" not in cs_id
    assert UUID(cs_id)

    with db.cursor() as cur:
        cur.execute(
            "SELECT binding_id, external_subject FROM identity_bindings WHERE binding_id = ANY(%s)",
            ([UUID(own["X-Actor-Binding-Id"]), UUID(other["X-Actor-Binding-Id"])],),
        )
        subjects = {str(r["binding_id"]): r["external_subject"] for r in cur.fetchall()}
    own_hdr = {"X-Test-Org": own["X-Org-Id"], "X-Test-Sub": subjects[own["X-Actor-Binding-Id"]]}
    other_hdr = {"X-Test-Org": other["X-Org-Id"], "X-Test-Sub": subjects[other["X-Actor-Binding-Id"]]}

    monkeypatch.setenv("DATABASE_URL", db.get_database_url())
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_STORE", "postgres")
    monkeypatch.setattr(customization_service, "_harness_misconfigured", lambda: False)
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.test", "secret"))
    captured = []

    def fake_host_run(url, secret, tenant_id, payload):
        captured.append((tenant_id, payload))
        return {
            "ok": True, "mode": "emulate", "tool": "place-blocks", "version": "1.0.0",
            "elements": [], "delta": {"created": [], "updated": [], "erased": []},
            "returned": {"preview": True, "total_rows": 3},
        }

    monkeypatch.setattr(customization_service, "_host_run_post", fake_host_run)

    author_app = FastAPI()
    author_app.include_router(author_router.router)

    def _test_tenant(x_test_org: str = Header(...), x_test_sub: str = Header(...)):
        return server_deps.TenantContext(
            x_test_org, org_id=x_test_org, tier="hosted_starter",
            subject=x_test_sub, authority_resolved=True,
        )

    author_app.dependency_overrides[server_deps.require_tenant] = _test_tenant
    customization_service.reset_configured_services()
    try:
        author_client = TestClient(author_app)
        manifest_resp = author_client.get(f"/api/author/stages/{cs_id}/manifest", headers=own_hdr)
        assert manifest_resp.status_code == 200, manifest_resp.text
        manifest_body = manifest_resp.json()
        assert manifest_body["change_set_id"] == cs_id
        assert manifest_body["name"] == "place-blocks"
        assert manifest_body["target"] == "branch"
        assert manifest_body["manifest"]["name"] == "place-blocks"
        assert manifest_body["manifest"]["entry"] == "main.csx"
        assert isinstance(manifest_body["manifest"]["params"], dict)
        assert len(manifest_body["package_digest"]) == 64

        assert author_client.get(f"/api/author/stages/{cs_id}/manifest", headers=other_hdr).status_code == 404
        assert author_client.post(
            f"/api/author/stages/{cs_id}/test-run", headers=other_hdr,
            json={"args": {"apply": False}, "units_per_m": 1},
        ).status_code == 404
        assert captured == []

        run_resp = author_client.post(
            f"/api/author/stages/{cs_id}/test-run", headers=own_hdr,
            json={"args": {"apply": False}, "units_per_m": 1},
        )
        assert run_resp.status_code == 200, run_resp.text
        run_body = run_resp.json()
        assert run_body["ok"] is True and run_body["tool"] == "place-blocks"
        assert len(captured) == 1
        assert captured[0][0] == own["X-Org-Id"]
        assert captured[0][1]["target"] == "branch"
        assert {"tool.json", "main.csx"} <= set(captured[0][1]["files"])
        assert "EnsureBlockDefinition" in captured[0][1]["files"]["main.csx"]

        status_resp = author_client.get(f"/api/author/stages/{cs_id}", headers=own_hdr)
        assert status_resp.status_code == 200 and status_resp.json()["status"] == "staged"
        assert status_resp.json()["target"] == "branch"
        assert author_client.get(f"/api/author/stages/{cs_id}", headers=other_hdr).status_code == 404

        src_resp = author_client.get(f"/api/author/stages/{cs_id}", params={"view": "source"}, headers=own_hdr)
        assert src_resp.status_code == 200
        assert src_resp.headers["X-Leaf-Source-Path"] == "branch-tools/place-blocks/main.csx"
        assert "EnsureBlockDefinition" in src_resp.text
        assert author_client.get(
            f"/api/author/stages/{cs_id}", params={"view": "source"}, headers=other_hdr,
        ).status_code == 404
    finally:
        customization_service.reset_configured_services()


def test_account_export_closed_before_auth(client, monkeypatch):
    monkeypatch.delenv("STUDIO_DATA_EXPORT", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    path = "/api/studio/account/export"
    assert client.post(path).status_code == 404
    assert client.get(f"{path}/{uuid4()}").status_code == 404


def test_account_export_isolation_and_replay(client, make_org, monkeypatch):
    import io
    import json
    import zipfile

    from leaf_platform import org_export

    monkeypatch.setenv("STUDIO_DATA_EXPORT", "true")
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    path = "/api/studio/account/export"

    def member(org, name):
        binding = store.create_identity_binding(org, "auth0", str(uuid4()))
        project = lifecycle.create_blank_project(
            org, binding.binding_id, name=name, idempotency_key=str(uuid4()),
        )["project"]
        store.create_drawing_artifact(org, UUID(project["project_id"]), name)
        return {"X-Org-Id": str(org), "X-Actor-Binding-Id": str(binding.binding_id),
                "Idempotency-Key": "export-once"}

    org = make_org().org_id
    own = member(org, "Own project")
    peer = member(org, "Unshared project")
    other = member(make_org().org_id, "Other tenant")
    assert client.post(path, headers={**own, "X-Org-Id": other["X-Org-Id"]}).status_code == 404

    class Capture(org_export.RecordingDelivery):
        def store_private_zip(self, export_id, archive):
            self.archive = archive
            return super().store_private_zip(export_id, archive)

    recorder = Capture()
    monkeypatch.setattr(org_export, "delivery", recorder)
    with monkeypatch.context() as pending:
        pending.setattr(org_export, "run_account_export", lambda export_id: None)
        first = client.post(path, headers=own)
        assert first.status_code == 202
        assert client.post(path, headers=own).json() == first.json()
        assert client.post(path, headers={**own, "Idempotency-Key": "second"}).status_code == 409

    export_id = first.json()["export_id"]
    status = f"{path}/{export_id}"
    assert client.get(status, headers=other).status_code == 404
    assert client.get(status, headers=peer).status_code == 404
    assert client.get(status, headers=own).json()["state"] == "queued"
    assert client.post(path, headers=own).json() == first.json()
    assert client.get(status, headers=own).json()["state"] == "completed"
    assert recorder.stored == recorder.emailed == UUID(export_id)
    with zipfile.ZipFile(io.BytesIO(recorder.archive)) as archive:
        projects = json.loads(archive.read("projects.json"))
        assert [(p["org_id"], p["name"]) for p in projects] == [(str(org), "Own project")]
        assert [d["name"] for d in json.loads(archive.read("drawings.json"))] == ["Own project"]
        for name in archive.namelist():
            data = archive.read(name)
            assert b"Other tenant" not in data
            assert b"Unshared project" not in data
    assert client.post(path, headers=own).json() == first.json()

def test_view_records_closed_before_auth(client, monkeypatch):
    monkeypatch.delenv("STUDIO_VIEW_RECORDS", raising=False)
    for path in ("/api/view-records", "/api/view-records/redeem"):
        assert client.post(path, json={}).status_code == 404
    monkeypatch.setenv("STUDIO_VIEW_RECORDS", "1")
    assert client.post("/api/view-records", headers={"X-Org-Id": str(uuid4())},
                       json={}).status_code == 401


def test_view_records_private_one_use_review(client, make_org, monkeypatch):
    from datetime import timedelta
    from hashlib import sha256
    from types import SimpleNamespace

    from leaf_platform import deps

    org = make_org().org_id
    other = make_org(name="Other org").org_id
    user = uuid4()
    project = store.create_project(org, "Review")
    scheme = "Bea" + "rer"
    identities = {
        f"{scheme} owner": SimpleNamespace(platform_tenant_id=org, platform_user_id=user),
        f"{scheme} other": SimpleNamespace(platform_tenant_id=other, platform_user_id=user),
        f"{scheme} peer": SimpleNamespace(platform_tenant_id=org, platform_user_id=uuid4()),
    }
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(deps, "_verified_identity", identities.__getitem__)
    monkeypatch.setenv("STUDIO_VIEW_RECORDS", "1")
    monkeypatch.setenv("LEAF_APP_PUBLIC_BASE_URL", "https://full.example/")
    path = "/api/view-records"
    body = {
        "project_id": str(project.project_id), "drawing_id": str(uuid4()),
        "version_id": str(uuid4()), "view": {"mode": "3d", "camera": {"x": 1.5}},
    }

    def post(payload, who="owner", suffix=""):
        return client.post(path + suffix, json=payload, headers={
            "Authorization": f"{scheme} {who}", "X-Org-Id": str(org),
        })

    assert post(body, "other").status_code == 404
    assert post({**body, "open_mode": "edit"}).status_code == 422
    assert post({**body, "view": {"mode": "2d", "camera": {"x": 1e20}}}).status_code == 422
    created = post(body)
    assert created.status_code == 200
    token = created.json()["token"]
    assert created.json()["url"] == f"https://full.example/open?view={token}"
    with db.cursor() as cur:
        cur.execute("SELECT * FROM view_records WHERE token_hash = %s",
                    (sha256(token.encode()).hexdigest(),))
        row = cur.fetchone()
        assert row and token not in str(row)
        assert row["redeemed_at"] is None
        assert row["expires_at"] - row["created_at"] == timedelta(minutes=10)

    for who in ("other", "peer"):
        assert post({"token": token}, who, "/redeem").status_code == 404
    redeemed = post({"token": token}, suffix="/redeem")
    assert redeemed.status_code == 200
    assert redeemed.json() == {**body, "open_mode": "review"}
    assert post({"token": token}, suffix="/redeem").status_code == 410
    assert post({"token": token}, "other", "/redeem").status_code == 404

    expired = post(body).json()["token"]
    with db.cursor() as cur:
        cur.execute("UPDATE view_records SET expires_at = now() - interval '1 minute' "
                    "WHERE token_hash = %s", (sha256(expired.encode()).hexdigest(),))
    assert post({"token": expired}, suffix="/redeem").status_code == 410
