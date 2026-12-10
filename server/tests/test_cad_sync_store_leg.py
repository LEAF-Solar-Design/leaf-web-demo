"""G15: a project cad-sync store version is pullable by AutoCAD.

The plan-apply leg stores the store head with the plan applied, and publishes the
DXF of that applied intake as the version's edited-source sidecar, so
GET /api/drawings/{id}/versions/{v}/plan answers a non-null result_sha256 equal to
the sidecar's sha256 (AutoCAD Pull stops with `no_result_digest` without it).

Hermetic: legacy filesystem store under tmp_path, APS_LIVE off, auth off, the
curated `demo` drawing bootstrapped on first touch (as test_drawings_bootstrap.py).
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import types
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

TENANT = "t-g15-sidecar"
NEW_HANDLE = "FFFF01"


@pytest.fixture()
def harness(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "drawings"))
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    monkeypatch.setenv("LEAF_UPLOAD_STORE", "legacy")
    monkeypatch.setenv("LEAF_BLOB_STORE", "filesystem")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.delenv("APS_LIVE", raising=False)
    monkeypatch.delenv("LEAF_AUTH_LIVE", raising=False)

    from routers import drawings as drawings_router
    from envelopes import install_error_handlers

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(drawings_router.router)
    return TestClient(app, raise_server_exceptions=False), drawings_router


def _added_polyline():
    return {"added": [{"handle": NEW_HANDLE, "kind": "LWPOLYLINE", "layer": "0", "closed": False,
                       "pts": [[100.0, 100.0], [400.0, 100.0], [400.0, 300.0]]}]}


def test_project_sync_version_has_a_result_digest_equal_to_its_sidecar(harness):
    import intake_dxf
    import write_loop

    client, routes = harness
    headers = {"X-Tenant-Id": TENANT}
    versions = client.get("/api/drawings/demo/versions", headers=headers)
    assert versions.status_code == 200, versions.text
    head = versions.json()["head"]

    lock = client.post("/api/drawings/demo/checkout", headers=headers, json={"holder": "g15-test"})
    assert lock.status_code == 200, lock.text
    capability = lock.json()["checkout_capability"]

    backend = routes._backend(TENANT)
    _v, base_intake = write_loop.read_intake(backend, TENANT, "demo", int(head))
    raw = intake_dxf.intake_to_dxf(base_intake)

    def upload():
        return types.SimpleNamespace(file=io.BytesIO(raw), filename="drawing.dxf")

    # The bootstrapped head is a cached intake with no source to digest. A plain
    # browser save (no plan operation, sidecar leg) gives the head a DXF sidecar,
    # as an AutoCAD Publish does on staging.
    seeded = routes.save_plan_version_impl(
        "demo", upload(), int(head), hashlib.sha256(raw).hexdigest(),
        json.dumps({"mutations": {}}), TENANT, capability)
    assert seeded.status_code == 201, seeded.body
    head = json.loads(seeded.body)["new_version"]["version"]

    result = routes.save_plan_version_impl(
        "demo", upload(), int(head), hashlib.sha256(raw).hexdigest(),
        json.dumps({"mutations": _added_polyline()}), TENANT, capability,
        project_link={"workitem_id": "project-save:test"})
    assert result.status_code == 201, result.body
    body = json.loads(result.body)
    assert body["commit"] == "dwg-plan"
    version = body["new_version"]["version"]

    plan = client.get(f"/api/drawings/demo/versions/{version}/plan", headers=headers)
    assert plan.status_code == 200, plan.text
    digest = plan.json()["result_sha256"]
    assert isinstance(digest, str) and len(digest) == 64

    sidecar = backend.get(write_loop.edited_source_key(TENANT, "demo", version))
    assert digest == hashlib.sha256(sidecar).hexdigest()
    # The sidecar is the applied result: it carries the added polyline.
    assert any(str(p.get("handle", "")).upper() == NEW_HANDLE
               for p in write_loop.read_intake(backend, TENANT, "demo", version)[1].get("polylines", []))
