"""Provision real tenant drawing artifacts for standalone session fixtures."""
from collections import OrderedDict

import pytest

import deps
import drawing_access
import write_loop
import store


@pytest.fixture(autouse=True)
def drawing_store(tmp_path, monkeypatch):
    monkeypatch.setattr(drawing_access, "_readability_cache", OrderedDict())
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "drawings"))
    monkeypatch.setenv("LEAF_GUEST_STORE_DIR", str(tmp_path / "guest-drawings"))
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    monkeypatch.setenv("LEAF_UPLOAD_STORE", "legacy")
    monkeypatch.setenv("LEAF_BLOB_STORE", "filesystem")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setattr(deps, "APS_LIVE", False)


def provision_drawing(tenant_id: str, drawing_id: str) -> None:
    """Idempotently ingest a JSON intake through the upload drawing store."""
    tenant_id = str(tenant_id)
    backend = write_loop.upload_backend_for_tenant(tenant_id)
    try:
        store.load_manifest(backend, tenant_id, drawing_id)
    except KeyError:
        store.ingest_drawing(
            backend, tenant_id, str(write_loop.CACHED_INTAKE_PATH),
            drawing_id=drawing_id,
        )
