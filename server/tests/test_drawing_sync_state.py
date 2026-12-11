"""Tenant isolation and durable cursor transitions for the CAD sync sidecar."""
import hashlib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import write_loop
import store
from routers import drawings


DRAWING = "sync-drawing"
TENANT = "tenant-a"
HEADERS = {"X-Tenant-Id": TENANT}
URL = f"/api/drawings/{DRAWING}"


@pytest.fixture
def drawing_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    backend = store.FilesystemBackend(str(tmp_path / "drawings"))
    monkeypatch.setattr(drawings, "_backend", lambda _tenant: backend)
    store.ingest_drawing(backend, TENANT, str(write_loop.CACHED_INTAKE_PATH), drawing_id=DRAWING)

    app = FastAPI()
    app.include_router(drawings.router)
    with TestClient(app) as client:
        yield client, backend


def _append_plan(backend):
    plan = b"LEAF_MUTATION_PLAN|1\n"
    return write_loop._put_bytes_version(
        backend, TENANT, DRAWING, b"{}", parent_version=1,
        meta={"tool": "studio-edit", "plan_sha256": hashlib.sha256(plan).hexdigest()},
        mutation_plan_bytes=plan,
    )


def test_queue_and_ack_are_idempotent_and_stale_ack_cannot_move_cursor_back(drawing_sync):
    client, backend = drawing_sync
    idle = client.get(f"{URL}/sync-status", headers=HEADERS).json()
    assert idle["state"] == "idle"
    assert idle["head"] == 1
    assert not idle["head_has_plan"]
    response = client.post(f"{URL}/sync-request", headers=HEADERS)
    assert response.status_code == 409
    assert response.json()["error"]["error_code"] == "no_plan"

    head = _append_plan(backend)
    queued = client.post(f"{URL}/sync-request", headers=HEADERS).json()
    assert queued["state"] == "waiting_for_cad_pull"
    assert queued["pending_pull"] and queued["head_has_plan"]
    assert queued["pull_requested_version"] == head
    assert queued["pull_requested_at"]
    assert client.post(f"{URL}/sync-request", headers=HEADERS).json() == queued

    ahead = client.post(f"{URL}/sync-ack", headers=HEADERS,
                        json={"cursor_version": head + 1, "direction": "pull"})
    assert ahead.status_code == 400
    partial = client.post(f"{URL}/sync-ack", headers=HEADERS,
                          json={"cursor_version": head - 1, "direction": "pull"}).json()
    assert partial["pending_pull"]
    synced = client.post(f"{URL}/sync-ack", headers=HEADERS,
                         json={"cursor_version": head, "direction": "pull"}).json()
    assert synced["state"] == "synced"
    assert synced["last_pulled_version"] == head
    assert synced["synced_at"] == synced["last_pulled_at"]
    assert synced["pull_requested_version"] is None
    assert synced["pull_requested_at"] is None
    assert not synced["pending_pull"]
    stale = client.post(f"{URL}/sync-ack", headers=HEADERS,
                        json={"cursor_version": head - 1, "direction": "pull"})
    assert stale.json() == synced
    assert client.post(f"{URL}/sync-request", headers=HEADERS).json() == synced


def test_autocad_publish_does_not_ack_a_queued_pull(drawing_sync):
    client, backend = drawing_sync
    head = _append_plan(backend)
    assert client.post(f"{URL}/sync-request", headers=HEADERS).json()["pending_pull"]
    raw = (Path(__file__).parent / "fixtures" / "branch_solved" / "branch_solved_min.dxf").read_bytes()
    saved = client.post(
        f"{URL}/versions/edited", headers=HEADERS,
        files={"file": ("published.dxf", raw, "application/dxf")},
        data={"origin": "autocad", "parent_version": head,
              "source_digest": hashlib.sha256(raw).hexdigest()},
    )
    assert saved.status_code == 201, saved.text
    status = client.get(f"{URL}/sync-status", headers=HEADERS).json()
    assert status["state"] == "waiting_for_cad_pull"
    assert status["head"] == status["last_published_version"] == saved.json()["head"]
    assert status["head_source"] == "autocad_publish"
    assert status["head_created_at"]
    assert status["synced_at"] == status["last_published_at"]
    assert status["pull_requested_version"] == head
    assert status["pending_pull"]
    published_ack = client.post(f"{URL}/sync-ack", headers=HEADERS,
                                json={"cursor_version": status["head"], "direction": "publish"}).json()
    assert published_ack["pending_pull"]
    assert published_ack["state"] == "waiting_for_cad_pull"


def test_undo_after_pull_ack_marks_cad_cursor_divergent(drawing_sync):
    client, backend = drawing_sync
    second = _append_plan(backend)
    plan = b"LEAF_MUTATION_PLAN|1\n"
    third = write_loop._put_bytes_version(
        backend, TENANT, DRAWING, b"{}", parent_version=second,
        meta={"tool": "studio-edit", "plan_sha256": hashlib.sha256(plan).hexdigest()},
        mutation_plan_bytes=plan,
    )
    acked = client.post(f"{URL}/sync-ack", headers=HEADERS,
                        json={"cursor_version": third, "direction": "pull"}).json()
    assert acked["state"] == "synced"

    assert store.undo(backend, TENANT, DRAWING) == second
    status = client.get(f"{URL}/sync-status", headers=HEADERS).json()
    assert status["head"] == second
    assert status["last_pulled_version"] == third
    assert status["state"] == "diverged"
    assert "Redo" in status["detail"]
    request = client.post(f"{URL}/sync-request", headers=HEADERS)
    assert request.status_code == 409
    assert request.json()["error"]["error_code"] == "cad_cursor_ahead"
    assert client.get(f"{URL}/sync-status", headers=HEADERS).json()["pull_requested_version"] is None


def test_sync_state_is_tenant_scoped_even_when_drawing_ids_match(drawing_sync):
    client, backend = drawing_sync
    head = _append_plan(backend)
    queued = client.post(f"{URL}/sync-request", headers=HEADERS).json()
    other = {"X-Tenant-Id": "tenant-b"}
    ack = {"cursor_version": head, "direction": "pull"}
    assert client.get(f"{URL}/sync-status", headers=other).status_code == 404
    assert client.post(f"{URL}/sync-request", headers=other).status_code == 404
    assert client.post(f"{URL}/sync-ack", headers=other, json=ack).status_code == 404

    store.ingest_drawing(backend, "tenant-b", str(write_loop.CACHED_INTAKE_PATH), drawing_id=DRAWING)
    assert client.get(f"{URL}/sync-status", headers=other).json()["state"] == "idle"
    assert client.post(f"{URL}/sync-ack", headers=other,
                       json={"cursor_version": 1, "direction": "publish"}).status_code == 200
    assert client.get(f"{URL}/sync-status", headers=HEADERS).json() == queued


def test_sync_routes_reject_malformed_drawing_id(drawing_sync):
    client, _ = drawing_sync
    bad_url = "/api/drawings/Bad.Drawing"
    assert client.get(f"{bad_url}/sync-status", headers=HEADERS).status_code == 400
    assert client.post(f"{bad_url}/sync-request", headers=HEADERS).status_code == 400
    assert client.post(f"{bad_url}/sync-ack", headers=HEADERS,
                       json={"cursor_version": 1, "direction": "pull"}).status_code == 400
