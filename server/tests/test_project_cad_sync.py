"""G15: a project-editor Save commits to the drawing store too, under both locks.

Orchestration only: every collaborator (project access, import root, store
manifest, store checkout, plan route, project save) is a fake that records the
order of calls, so these pin the contract without Postgres or a drawing store."""
import json
from uuid import uuid4

import pytest
from fastapi.responses import JSONResponse

import project_store_sync as sync
from routers import drawings as store_routes
from routers import project_drawings as route

ORG = uuid4()
PROJECT, DRAWING, PARENT, REQUEST = uuid4(), uuid4(), uuid4(), uuid4()
WORK = sync.save_workitem(REQUEST, DRAWING, "d" * 64)


class Tenant:
    """Stands in for deps.TenantContext: str() is the org id, and it carries a subject."""
    subject = "auth0|someone"

    def __str__(self):
        return str(ORG)


TENANT = Tenant()
IMPORT = {"schema": "leaf.drawing-import.v1",
          "source": {"kind": "account_upload", "drawing_id": "roof-a2", "version": 1,
                     "tenant_id": str(ORG)}}


class World:
    def __init__(self, monkeypatch, *, root=IMPORT, manifest=None, dry=None, write=None,
                 lock=None, save_error=None, project_done=False, plan_stored=True):
        self.calls = []
        self.manifest = manifest or {"versions": [{"v": 1, "workitem_id": None}]}
        monkeypatch.setattr(route.service, "_access", lambda *a, **k: (ORG, uuid4()))
        monkeypatch.setattr(route.service, "graph_store", lambda: type(
            "G", (), {"import_root_provenance": staticmethod(lambda *a, **k: root),
                      "publication_exists": staticmethod(lambda *a, **k: project_done)}))
        import store
        monkeypatch.setattr(store, "load_manifest", lambda *a, **k: self.manifest)
        monkeypatch.setattr(store, "resolve_version", lambda *a, **k: (4, "key"))
        monkeypatch.setattr(store_routes, "_backend", lambda tenant: "backend")

        def acquire(drawing_id, req, tenant_id, x_checkout_capability):
            # The capability check needs the authenticated tenant object, not an id string.
            assert tenant_id is TENANT
            self.calls.append(("store_lock", drawing_id, req.holder))
            return lock if lock is not None else {"checkout_capability": "cap-1"}

        def release(drawing_id, tenant_id, x_checkout_capability):
            self.calls.append(("store_release", x_checkout_capability))

        def impl(drawing_id, upload, parent_version, digest, plan, tenant, cap, *, project_link, commit):
            assert tenant is TENANT
            self.calls.append(("store_commit" if commit else "store_validate", parent_version,
                               project_link["workitem_id"], cap))
            if not commit:
                return dry
            if write is not None:
                return write
            self.manifest["versions"].append({"v": 5, "workitem_id": project_link["workitem_id"],
                                              "plan_sha256": ("b" * 64) if plan_stored else None})
            return JSONResponse(status_code=201, content={
                "new_version": {"drawing_id": drawing_id, "version": 5, "parent": 4},
                "plan_sha256": "b" * 64, "commit": "dxf-sidecar"})

        def save(*a, **k):
            self.calls.append(("project_save", k["request_id"]))
            if save_error is not None:
                raise save_error
            return {"drawing_version": {"version_id": str(uuid4())}}

        monkeypatch.setattr(store_routes, "acquire_checkout_route", acquire)
        monkeypatch.setattr(store_routes, "release_checkout_route", release)
        monkeypatch.setattr(store_routes, "save_plan_version_impl", impl)
        monkeypatch.setattr(route.drawing_editor, "save_dxf", save)

    def run(self):
        return route._cad_sync(TENANT, PROJECT, DRAWING, PARENT, b"0\nEOF\n", "d" * 64,
                               json.dumps({"mutations": {}}), REQUEST, "project-cap")

    def kinds(self):
        return [call[0] for call in self.calls]


def test_validates_then_saves_project_then_commits_store_and_releases(monkeypatch):
    world = World(monkeypatch)
    result = world.run()
    assert world.kinds() == ["store_lock", "store_validate", "project_save", "store_commit", "store_release"]
    assert world.calls[1][1] == 4 and world.calls[1][2] == WORK
    assert result["store"] == {"status": "synced", "drawing_id": "roof-a2", "version": 5,
                               "plan_sha256": "b" * 64, "commit": "dxf-sidecar"}


def test_a_201_without_a_stored_plan_is_reported_as_not_pullable(monkeypatch):
    world = World(monkeypatch, plan_stored=False)
    response = world.run()
    body = json.loads(response.body)
    assert body["drawing_version"] and body["store"]["reason_code"] == "STORE_PLAN_MISSING"
    assert world.kinds()[-1] == "store_release"


def test_retry_after_project_commit_reports_the_saved_version_when_the_store_moved(monkeypatch):
    dry = JSONResponse(status_code=409, content={"ok": False})
    world = World(monkeypatch, dry=dry, project_done=True)
    response = world.run()
    body = json.loads(response.body)
    assert response.status_code == 409 and body["drawing_version"]
    assert body["store"]["status"] == "failed" and body["store"]["reason_code"] == "STORE_DIVERGED"
    assert world.kinds() == ["store_lock", "store_validate", "project_save", "store_release"]


def test_store_divergence_refuses_before_anything_is_written(monkeypatch):
    dry = JSONResponse(status_code=422, content={"ok": False, "error": {"message": "an unchanged entity differs"}})
    world = World(monkeypatch, dry=dry)
    response = world.run()
    assert world.kinds() == ["store_lock", "store_validate", "store_release"]
    body = json.loads(response.body)
    assert response.status_code == 409 and body["error"]["reason_code"] == "STORE_DIVERGED"


def test_project_refusal_writes_no_store_version_and_releases(monkeypatch):
    world = World(monkeypatch, save_error=route.drawing_editor.EditorError("PROJECT_EDITOR_SOURCE_INVALID", 409))
    with pytest.raises(route.drawing_editor.EditorError):
        world.run()
    assert world.kinds() == ["store_lock", "store_validate", "project_save", "store_release"]


def test_store_write_failure_reports_project_saved_and_retryable(monkeypatch):
    world = World(monkeypatch, write=JSONResponse(status_code=503, content={"ok": False}))
    response = world.run()
    body = json.loads(response.body)
    assert response.status_code == 503
    assert body["drawing_version"] and body["store"]["status"] == "failed" and body["store"]["retryable"] is True
    assert world.kinds()[-1] == "store_release"


def test_replay_skips_the_store_half(monkeypatch):
    manifest = {"versions": [{"v": 1}, {"v": 5, "workitem_id": WORK, "plan_sha256": "b" * 64}]}
    world = World(monkeypatch, manifest=manifest)
    result = world.run()
    assert world.kinds() == ["project_save"]
    assert result["store"] == {"status": "synced", "drawing_id": "roof-a2", "version": 5,
                               "plan_sha256": "b" * 64, "replayed": True}


def test_reused_key_with_other_bytes_is_not_a_replay(monkeypatch):
    manifest = {"versions": [{"v": 5, "workitem_id": sync.save_workitem(REQUEST, DRAWING, "e" * 64)},
                             {"v": 6, "workitem_id": sync.save_workitem(REQUEST, uuid4(), "d" * 64)}]}
    world = World(monkeypatch, manifest=manifest)
    world.run()
    assert world.kinds()[:2] == ["store_lock", "store_validate"]


def test_store_commit_raising_after_project_commit_reports_partial_save(monkeypatch):
    world = World(monkeypatch)
    from routers import drawings as store_routes_module
    original = store_routes_module.save_plan_version_impl

    def flaky(*args, commit, **kwargs):
        if commit:
            world.calls.append(("store_commit_raised",))
            raise RuntimeError("store read failed")
        return original(*args, commit=commit, **kwargs)

    monkeypatch.setattr(store_routes_module, "save_plan_version_impl", flaky)
    response = world.run()
    body = json.loads(response.body)
    assert response.status_code == 502
    assert body["drawing_version"] and body["store"]["status"] == "failed" and body["store"]["retryable"] is True
    assert world.kinds() == ["store_lock", "store_validate", "project_save", "store_commit_raised", "store_release"]


def test_a_caller_acting_for_another_org_saves_project_only(monkeypatch):
    world = World(monkeypatch)
    monkeypatch.setattr(Tenant, "__str__", lambda self: str(uuid4()))
    assert world.run()["store"] == {"status": "unbound"}
    assert world.kinds() == ["project_save"]


def test_unbound_drawing_saves_project_only(monkeypatch):
    world = World(monkeypatch, root=None)
    result = world.run()
    assert world.kinds() == ["project_save"] and result["store"] == {"status": "unbound"}


def test_import_of_another_tenant_is_treated_as_unbound(monkeypatch):
    other = {**IMPORT, "source": {**IMPORT["source"], "tenant_id": str(uuid4())}}
    world = World(monkeypatch, root=other)
    assert world.run()["store"] == {"status": "unbound"}
    assert world.kinds() == ["project_save"]


def test_store_lock_held_elsewhere_is_store_locked(monkeypatch):
    world = World(monkeypatch, lock=JSONResponse(status_code=409, content={"acquired": False}))
    response = world.run()
    assert json.loads(response.body)["error"]["reason_code"] == "STORE_LOCKED"
    assert world.kinds() == ["store_lock"]
