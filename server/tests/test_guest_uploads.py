"""
Guest/account drawing uploads (§19): endpoint validation, guest minting,
rate caps, marker lifecycle, honest status, policy endpoint — all in-process
(TestClient), APS_LIVE=0, isolated stores per test.

THE test that matters most here is
test_upload_dxf_happy_path_serves_their_geometry: an uploaded drawing must
render THE USER'S coordinates and provably NOT the cached rooftop_demo intake
(the fabrication trap this whole lane exists to close).

Run:  cd server && python -m pytest tests/test_guest_uploads.py -q
"""
from __future__ import annotations

import io
import json
import random
import struct
import uuid
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app as app_module
import deps
import drawing_bundle_preflight
import entitlements
import dxf_extract_child
import guest_uploads
import platform_link
import write_loop
from envelopes import ErrorCode
from routers import uploads as uploads_router

# A distinctive DXF nothing in the repo shares coordinates with. Rooftop demo
# coordinates live around 14000-15500; these are nowhere near.
DXF_BYTES = (
    "0\nSECTION\n2\nENTITIES\n"
    "0\nLWPOLYLINE\n5\nABCD\n8\nPanels\n70\n1\n"
    "10\n111.25\n20\n222.5\n10\n333.75\n20\n444.0\n10\n555.5\n20\n666.25\n"
    "0\nENDSEC\n0\nEOF\n"
).encode("utf-8")
DISTINCTIVE_COORD = 111.25
ROOFTOP_COORD = 14323.816  # first polyline x of data/rooftop_demo.intake.json


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_GUEST_STORE_DIR", str(tmp_path / "guest"))
    monkeypatch.setenv("LEAF_UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.delenv("LEAF_AUTH_LIVE", raising=False)
    monkeypatch.delenv("LEAF_GUEST_RETENTION_HOURS", raising=False)
    guest_uploads._reset_rate_state()
    # Deterministic tests: run extraction inline instead of a thread.
    monkeypatch.setattr(
        guest_uploads, "start_extraction_thread",
        lambda tenant_id, drawing_id, ext: guest_uploads.run_extraction(
            tenant_id, drawing_id, ext))
    return TestClient(app_module.app)


def _upload(client, data=DXF_BYTES, name="mine.dxf", headers=None):
    return client.post("/api/drawings/upload",
                       files={"file": (name, io.BytesIO(data))},
                       headers=headers or {})


def _bundle_request(client, members, *, primary="A101.dxf", account=True):
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return client.post(
        "/api/drawings/upload",
        params={"bundle_root": primary},
        files={"file": ("drawings.zip", data.getvalue(), "application/zip")},
        headers={"X-Tenant-Id": "acme-solar"} if account else {},
    )


def _with_external_block(target):
    return DXF_BYTES.replace(
        b"0\nEOF",
        b"0\nSECTION\n2\nBLOCKS\n0\nBLOCK\n2\nXREF\n70\n4\n1\n"
        + target.encode("ascii") + b"\n0\nENDBLK\n0\nENDSEC\n0\nEOF",
    )


def test_bundle_preflight_follows_nested_references_without_writes(client, monkeypatch):
    def reject_storage(*args):
        pytest.fail("bundle preflight must not open upload storage")

    monkeypatch.setattr(write_loop, "upload_backend_for_tenant", reject_storage)
    response = _bundle_request(client, {
        "A101.dxf": _with_external_block(r"REFS\Roof.dxf"),
        "refs/roof.dxf": _with_external_block("../a101.DXF"),
    })
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["primary_member"] == "A101.dxf"
    assert report["drawings_inspected"] == ["A101.dxf", "refs/roof.dxf"]
    assert [(row["drawing"], row["member"], row["resolution"]) for row in report["dependencies"]] == [
        ("A101.dxf", "refs/roof.dxf", "present"),
        ("refs/roof.dxf", "A101.dxf", "present"),
    ]


@pytest.mark.parametrize("target, resolution", [
    ("missing.dxf", "missing"),
    ("../outside.dxf", "outside_bundle"),
    (r"C:\outside.dxf", "outside_bundle"),
])
def test_bundle_preflight_keeps_unresolved_references_visible(client, target, resolution):
    response = _bundle_request(client, {"A101.dxf": _with_external_block(target)})
    assert response.status_code == 200, response.text
    assert response.json()["dependencies"] == [{
        "drawing": "A101.dxf",
        "kind": "xref",
        "declared_path": target,
        "resolution": resolution,
        "member": None,
    }]


@pytest.mark.parametrize("members, message", [
    ({"../outside.dxf": DXF_BYTES}, "unsafe member name '../outside.dxf'"),
    ({"A101.dxf": DXF_BYTES, "a101.DXF": DXF_BYTES}, "ambiguous member names 'A101.dxf' and 'a101.DXF'"),
    ({"A101.dxf": DXF_BYTES.replace(b"0\nENDSEC\n0\nEOF\n", b"")}, "invalid ASCII DXF"),
    ({"A101.dxf": _with_external_block("roof.dxf"), "roof.dxf": b"not a drawing"}, "invalid drawing roof.dxf"),
])
def test_bundle_preflight_rejects_unsafe_or_incomplete_inventory(client, members, message):
    response = _bundle_request(client, members)
    assert response.status_code == 400, response.text
    assert message in response.json()["error"]["message"]


def test_bundle_preflight_flags_large_unreferenced_drawing(client, monkeypatch):
    size_limit = len(DXF_BYTES) * 2
    monkeypatch.setattr("drawing_bundle_preflight._MAX_DRAWING_BYTES", size_limit)
    response = _bundle_request(client, {
        "A101.dxf": DXF_BYTES,
        "unattached.dxf": DXF_BYTES + b" " * size_limit,
    })
    assert response.status_code == 400
    assert response.json()["error"]["message"] == (
        f"ZIP member 'unattached.dxf' exceeds the {size_limit} byte expanded size limit"
    )


def test_bundle_preflight_requires_account_and_explicit_primary(client):
    members = {"A101.dxf": DXF_BYTES}
    assert _bundle_request(client, members, account=False).status_code == 403
    assert _bundle_request(client, members, primary="").status_code == 400


@pytest.fixture()
def inflation_meter(monkeypatch):
    counter = {"bytes": 0}
    original_get_decompressor = zipfile._get_decompressor

    class MeteredDecompressor:
        def __init__(self):
            self._inner = zlib.decompressobj(-15)

        def decompress(self, *args, **kwargs):
            result = self._inner.decompress(*args, **kwargs)
            counter["bytes"] += len(result)
            return result

        def flush(self, *args, **kwargs):
            result = self._inner.flush(*args, **kwargs)
            counter["bytes"] += len(result)
            return result

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def get_decompressor(compress_type):
        if compress_type == zipfile.ZIP_DEFLATED:
            return MeteredDecompressor()
        return original_get_decompressor(compress_type)

    monkeypatch.setattr(zipfile, "_get_decompressor", get_decompressor)
    return counter


def test_member_declaring_one_byte_but_inflating_mib_is_refused_without_full_inflate(inflation_meter):
    data = io.BytesIO()
    with ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("A101.dxf", DXF_BYTES + b" " * (4 * 1024 * 1024))
    raw = bytearray(data.getvalue())
    struct.pack_into("<I", raw, raw.index(b"PK\x03\x04") + 22, 1)
    struct.pack_into("<I", raw, raw.index(b"PK\x01\x02") + 24, 1)

    with pytest.raises(
        drawing_bundle_preflight.BundlePreflightError,
        match=r"exceeds its declared expanded size|cannot read drawing A101\.dxf",
    ):
        drawing_bundle_preflight.inspect_drawing_bundle(bytes(raw), primary_member="A101.dxf")
    assert inflation_meter["bytes"] <= 1 + drawing_bundle_preflight._READ_CHUNK_BYTES


def test_honest_sizes_over_total_limit_are_refused(monkeypatch, inflation_meter):
    primary_bytes = _with_external_block("roof.dxf")
    roof_bytes = DXF_BYTES + b" " * 1000
    data = io.BytesIO()
    with ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("A101.dxf", primary_bytes)
        archive.writestr("roof.dxf", roof_bytes)
    monkeypatch.setattr(
        drawing_bundle_preflight, "_MAX_TOTAL_DRAWING_BYTES",
        len(primary_bytes) + len(roof_bytes) - 1,
    )

    with pytest.raises(
        drawing_bundle_preflight.BundlePreflightError,
        match="ZIP exceeds the preflight drawing size limits",
    ):
        drawing_bundle_preflight.inspect_drawing_bundle(data.getvalue(), primary_member="A101.dxf")
    assert inflation_meter["bytes"] <= (
        len(primary_bytes) + len(roof_bytes) + drawing_bundle_preflight._READ_CHUNK_BYTES
    )


def test_reader_never_inflates_past_limit_plus_one_chunk(inflation_meter):
    data = io.BytesIO()
    with ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("A101.dxf", b" " * (1024 * 1024))
    with ZipFile(io.BytesIO(data.getvalue())) as archive:
        with pytest.raises(
            drawing_bundle_preflight.BundlePreflightError,
            match="exceeds its declared expanded size",
        ):
            drawing_bundle_preflight._read_member_bounded(
                archive, "A101.dxf", archive.getinfo("A101.dxf"), limit=1000,
            )
    assert inflation_meter["bytes"] <= 1000 + drawing_bundle_preflight._READ_CHUNK_BYTES


def test_valid_bundle_still_passes():
    data = io.BytesIO()
    with ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("A101.dxf", _with_external_block("refs/roof.dxf"))
        archive.writestr("refs/roof.dxf", DXF_BYTES)

    report = drawing_bundle_preflight.inspect_drawing_bundle(data.getvalue(), primary_member="A101.dxf")
    assert report["schema"] == "leaf.drawing-bundle-preflight.v1"
    assert report["drawings_inspected"] == ["A101.dxf", "refs/roof.dxf"]
    assert report["dependencies"] == [{
        "drawing": "A101.dxf",
        "kind": "xref",
        "declared_path": "refs/roof.dxf",
        "resolution": "present",
        "member": "refs/roof.dxf",
    }]


def test_live_account_upload_uses_active_binding_not_stale_org_claim(monkeypatch):
    import auth
    import tenancy

    canonical = "f49766b5-1e5a-4e67-a10f-4e3a9b576266"
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(
        auth, "verify_platform_token", lambda authorization: {"sub": "auth0|bound"})
    monkeypatch.setattr(
        auth, "extract_tenant_claims", lambda payload: {
            "tenant_id": canonical,
            "org_id": "stale-claim-org",
            "tier": "demo",
        })
    monkeypatch.setattr(
        deps, "resolve_active_platform_tenant_authority",
        lambda subject: (canonical, "restricted"))
    monkeypatch.setattr(
        tenancy, "get_store", lambda: SimpleNamespace(
            resolve_workspace=lambda tenant_id: None))

    tenant, kind, minted = uploads_router._resolve_upload_identity(
        "forged-header-tenant", "Bearer verified", "stale-guest-session")
    assert str(tenant) == canonical
    assert tenant.org_id == canonical
    assert tenant.tier == "restricted"
    assert tenant.subject == "auth0|bound"
    assert kind == "account"
    assert minted is False


def test_live_account_upload_status_uses_active_binding_not_stale_claims(
        client, monkeypatch):
    import auth
    import tenancy

    canonical = "f49766b5-1e5a-4e67-a10f-4e3a9b576266"
    stale = "stale-claim-tenant"
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(
        auth, "verify_platform_token", lambda authorization: {"sub": "auth0|bound"})
    monkeypatch.setattr(
        auth, "extract_tenant_claims", lambda payload: {
            "tenant_id": canonical,
            "org_id": "stale-claim-org",
            "tier": "demo",
        })
    monkeypatch.setattr(
        deps, "resolve_active_platform_tenant_authority",
        lambda subject: (canonical, "hosted_pro"))
    monkeypatch.setattr(
        tenancy, "get_store", lambda: SimpleNamespace(
            resolve_workspace=lambda tenant_id: None))
    monkeypatch.setattr(
        entitlements, "entitlements_for", lambda tier, *_roles: {"upload": True})

    upload = _upload(client, headers={"Authorization": "Bearer verified"})
    assert upload.status_code == 202, upload.text
    receipt = upload.json()
    assert receipt["tenant_id"] == canonical

    canonical_backend = write_loop.upload_backend_for_tenant(canonical)
    stale_backend = write_loop.upload_backend_for_tenant(stale)
    assert guest_uploads.read_marker(
        canonical_backend, canonical, receipt["drawing_id"]) is not None
    assert guest_uploads.read_marker(
        stale_backend, stale, receipt["drawing_id"]) is None

    status = client.get(
        f"/api/drawings/{receipt['drawing_id']}/upload-status",
        headers={"Authorization": "Bearer verified"},
    )
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["status"] == "ready"
    assert body["tenant_id"] == canonical
    assert body["org_id"] == canonical
    assert body["tier"] == "hosted_pro"


def test_live_account_upload_rejects_a_stale_tenant_claim(
        client, monkeypatch):
    import auth

    canonical = "f49766b5-1e5a-4e67-a10f-4e3a9b576266"
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(
        auth, "verify_platform_token", lambda authorization: {"sub": "auth0|bound"})
    monkeypatch.setattr(
        auth, "extract_tenant_claims", lambda payload: {
            "tenant_id": "stale-claim-tenant",
            "org_id": "website-org-cuid",
            "tier": "demo",
        })
    monkeypatch.setattr(
        deps, "resolve_active_platform_tenant_authority",
        lambda subject: (canonical, "hosted_pro"))

    upload = _upload(client, headers={"Authorization": "Bearer verified"})

    assert upload.status_code == 409
    assert upload.json()["error"]["message"] == (
        "verified tenant claim conflicts with the active platform binding")


def test_live_account_intake_uses_active_binding_not_stale_claims(
        client, monkeypatch):
    """The intake route must read the same tenant key the upload wrote."""
    import auth
    import tenancy

    canonical = "f49766b5-1e5a-4e67-a10f-4e3a9b576266"
    stale = "stale-claim-tenant"
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(
        auth, "verify_platform_token", lambda authorization: {"sub": "auth0|bound"})
    monkeypatch.setattr(
        auth, "extract_tenant_claims", lambda payload: {
            "tenant_id": canonical,
            "org_id": "stale-claim-org",
            "tier": "demo",
        })
    monkeypatch.setattr(
        deps, "resolve_active_platform_tenant_authority",
        lambda subject: (canonical, "hosted_pro"))
    monkeypatch.setattr(
        tenancy, "get_store", lambda: SimpleNamespace(
            resolve_workspace=lambda tenant_id: None))
    monkeypatch.setattr(
        entitlements, "entitlements_for", lambda tier, *_roles: {"upload": True})

    upload = _upload(client, headers={"Authorization": "Bearer verified"})
    assert upload.status_code == 202, upload.text
    drawing_id = upload.json()["drawing_id"]

    response = client.get(
        f"/api/drawings/{drawing_id}/intake",
        headers={"Authorization": "Bearer verified"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    coords = [
        coordinate
        for polyline in body["intake"]["polylines"]
        for point in polyline["pts"]
        for coordinate in point
    ]
    assert DISTINCTIVE_COORD in coords
    assert ROOFTOP_COORD not in coords
    assert body["tenant_id"] == canonical
    assert body["org_id"] == canonical
    assert body["tier"] == "hosted_pro"

    import store
    stale_backend = write_loop.upload_backend_for_tenant(stale)
    assert not stale_backend.exists(store.manifest_key(stale, drawing_id))


def test_live_account_upload_status_fails_closed_without_active_binding(
        client, monkeypatch):
    import auth

    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(
        auth, "verify_platform_token", lambda authorization: {"sub": "auth0|unbound"})
    monkeypatch.setattr(
        auth, "extract_tenant_claims", lambda payload: {
            "tenant_id": "stale-claim-tenant",
            "org_id": "stale-claim-org",
            "tier": "demo",
        })

    def reject_unbound(subject):
        raise HTTPException(status_code=403, detail="active platform binding required")

    monkeypatch.setattr(
        deps, "resolve_active_platform_tenant_authority", reject_unbound)
    status = client.get(
        "/api/drawings/not-visible/upload-status",
        headers={"Authorization": "Bearer verified"},
    )
    assert status.status_code == 403
    body = status.json()
    assert body["error"]["error_code"] == ErrorCode.FORBIDDEN
    assert body["error"]["message"] == "active platform binding required"


def test_upload_status_preserves_verified_backedge_tenant(monkeypatch):
    monkeypatch.setattr(deps, "auth_live", lambda: True)

    def reject_account_resolution(subject):
        raise AssertionError("trusted back-edge must not use Auth0 binding authority")

    monkeypatch.setattr(
        deps, "resolve_active_platform_tenant_authority",
        reject_account_resolution,
    )
    tenant = deps.TenantContext("broker-owned-tenant", tier="restricted")
    assert uploads_router._resolve_upload_read_identity(tenant) is tenant


def test_active_binding_resolution_fails_closed_for_unbound_subject(monkeypatch):
    monkeypatch.setattr(
        platform_link, "platform_store", lambda: SimpleNamespace(
            resolve_active_identity_binding=lambda authority, subject: None))
    with pytest.raises(HTTPException) as exc:
        deps.resolve_active_platform_tenant_id("auth0|unbound")
    assert exc.value.status_code == 403


def test_active_binding_resolution_returns_server_owned_tenant(monkeypatch):
    binding = SimpleNamespace(platform_tenant_id="canonical-org")
    org = SimpleNamespace(tier="hosted_pro", status="active")
    monkeypatch.setattr(
        platform_link, "platform_store", lambda: SimpleNamespace(
            resolve_active_identity_binding=lambda authority, subject: binding,
            get_org=lambda org_id: org))
    assert deps.resolve_active_platform_tenant_id(
        "auth0|foreign-claim") == "canonical-org"
    assert deps.resolve_active_platform_tenant_authority(
        "auth0|foreign-claim") == ("canonical-org", "hosted_pro")


def test_upload_dxf_happy_path_serves_their_geometry(client):
    r = _upload(client)
    assert r.status_code == 202
    body = r.json()
    assert body["error"] is None
    assert body["tenant_kind"] == "guest"
    assert body["tenant_id"].startswith("guest-")
    assert body["drawing_id"].startswith("u-")
    assert body["retention_expires_at"]  # stamped for guests
    assert body["status"] == "extracting"

    tenant, did = body["tenant_id"], body["drawing_id"]
    s = client.get(f"/api/drawings/{did}/upload-status",
                   headers={"X-Tenant-Id": tenant})
    assert s.status_code == 200
    assert s.json()["status"] == "ready"

    i = client.get(f"/api/drawings/{did}/intake", headers={"X-Tenant-Id": tenant})
    assert i.status_code == 200
    intake = i.json()["intake"]
    coords = [c for p in intake["polylines"] for pt in p["pts"] for c in pt]
    assert DISTINCTIVE_COORD in coords, "their geometry must be served"
    assert ROOFTOP_COORD not in coords, "the cached demo intake must NEVER leak in"
    assert intake["layers"] == ["Panels"]
    assert intake["polylines"][0]["handle"] == "ABCD"
    assert intake["polylines"][0]["closed"] is True


def test_extraction_rejects_staged_bytes_that_do_not_match_upload_marker(
        client, monkeypatch):
    monkeypatch.setattr(
        guest_uploads, "start_extraction_thread",
        lambda tenant_id, drawing_id, ext: None)
    receipt = _upload(client).json()
    tenant, drawing = receipt["tenant_id"], receipt["drawing_id"]
    guest_uploads.staged_path(tenant, drawing, ".dxf").write_bytes(
        DXF_BYTES.replace(b"111.25", b"999.25"))

    guest_uploads.run_extraction(tenant, drawing, ".dxf")

    backend = write_loop.upload_backend_for_tenant(tenant)
    marker = guest_uploads.read_marker(backend, tenant, drawing)
    assert marker["status"] == "failed"
    assert "reserved source bytes" in marker["error"]["message"]
    import store
    with pytest.raises(KeyError):
        store.load_manifest(backend, tenant, drawing)


def test_upload_account_tenant_no_retention(client):
    r = _upload(client, headers={"X-Tenant-Id": "acme-solar"})
    assert r.status_code == 202
    body = r.json()
    assert body["tenant_kind"] == "account"
    assert str(uuid.UUID(body["drawing_id"])) == body["drawing_id"]
    assert body["tenant_id"] == "acme-solar"
    assert body["retention_expires_at"] is None
    assert body["guest_session"] is None
    status = client.get(
        f"/api/drawings/{body['drawing_id']}/upload-status",
        headers={"X-Tenant-Id": "acme-solar"},
    ).json()
    assert status["status"] == "ready"
    assert status["extracted_version"] == 1


def test_guest_and_account_upload_id_mints_keep_distinct_syntax():
    guest_id = guest_uploads.new_upload_drawing_id()
    assert guest_id.startswith("u-")
    assert len(guest_id) == 12
    int(guest_id[2:], 16)

    account_id = guest_uploads.new_account_upload_drawing_id()
    assert str(uuid.UUID(account_id)) == account_id


def test_upload_cap_defaults_and_override(monkeypatch):
    monkeypatch.delenv("LEAF_UPLOAD_MAX_BYTES", raising=False)
    assert guest_uploads.max_upload_bytes() == 64 * 1024 * 1024
    monkeypatch.setenv("LEAF_UPLOAD_MAX_BYTES", "invalid")
    assert guest_uploads.max_upload_bytes() == 64 * 1024 * 1024
    monkeypatch.setenv("LEAF_UPLOAD_MAX_BYTES", "1024")
    assert guest_uploads.max_upload_bytes() == 1024


def test_upload_cap_accepts_large_dwg_unchanged(client, monkeypatch):
    import hashlib

    monkeypatch.delenv("LEAF_UPLOAD_MAX_BYTES", raising=False)
    monkeypatch.setattr(guest_uploads, "start_extraction_thread", lambda *_: None)
    monkeypatch.setattr(uploads_router.dwg_convert, "available", lambda: True)
    data = b"AC1032" + b"x" * (26 * 1024 * 1024)
    response = client.post(
        "/api/drawings/upload",
        files={"file": ("large.dwg", io.BytesIO(data))},
        data={"engine": "local"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    staged = guest_uploads.staged_path(body["tenant_id"], body["drawing_id"], ".dwg")
    assert hashlib.sha256(staged.read_bytes()).digest() == hashlib.sha256(data).digest()
    backend = write_loop.upload_backend_for_tenant(body["tenant_id"])
    marker = guest_uploads.read_marker(backend, body["tenant_id"], body["drawing_id"])
    assert marker["content_sha256"] == hashlib.sha256(data).hexdigest()


def test_upload_oversize_413(client, monkeypatch):
    monkeypatch.setenv("LEAF_UPLOAD_MAX_BYTES", "64")
    r = _upload(client, data=b"0\nSECTION\n" + b"x" * 100 + b"\nENTITIES\n")
    assert r.status_code == 413
    assert r.json()["error"]["error_code"] == "BAD_PARAMS"


def test_upload_bad_extension_400(client):
    r = _upload(client, name="mine.pdf")
    assert r.status_code == 400
    assert "dwg" in r.json()["error"]["message"].lower()


def test_upload_empty_400(client):
    r = _upload(client, data=b"")
    assert r.status_code == 400


def test_upload_fake_dwg_magic_400(client):
    r = _upload(client, data=b"this is not a dwg at all", name="mine.dwg")
    assert r.status_code == 400
    assert "AC1" in r.json()["error"]["message"]


def _entity_bomb_dxf():
    rng = random.Random(7)
    vertices = "".join(
        f"0\nVERTEX\n10\n{rng.uniform(-1e6, 1e6):.12f}\n"
        f"20\n{rng.uniform(-1e6, 1e6):.12f}\n"
        for _ in range(150_001))
    return ("0\nSECTION\n2\nENTITIES\n" + vertices
            + "0\nENDSEC\n0\nEOF\n").encode("ascii")


def test_upload_dxf_compression_bomb_rejected_before_staging(client):
    data = b"0\nSECTION\n2\nENTITIES\n" + b"x" * 200_000
    r = _upload(client, data=data)
    assert r.status_code == 400
    assert "compression ratio" in r.json()["error"]["message"]
    assert not any(guest_uploads.uploads_dir().glob("*")), \
        "a compression bomb must never reach staging"


def test_upload_dxf_entity_bomb_rejected_before_staging(client):
    data = _entity_bomb_dxf()
    assert len(data) < 25 * 1024 * 1024
    assert len(data) / len(zlib.compress(data, 6)) < 40
    r = _upload(client, data=data)
    assert r.status_code == 400
    assert "entity count" in r.json()["error"]["message"]
    assert not any(guest_uploads.uploads_dir().glob("*")), \
        "an entity bomb must never reach staging"


def test_upload_dxf_embedded_zip_rejected_before_staging(client):
    r = _upload(client, data=DXF_BYTES + b"PK\x03\x04")
    assert r.status_code == 400
    assert "zip signature" in r.json()["error"]["message"]
    assert not any(guest_uploads.uploads_dir().glob("*")), \
        "an embedded zip must never reach staging"


def test_upload_dxf_zip_signature_after_first_8kb_accepted(client):
    comment = b"999\n" + b" ".join(str(i).encode("ascii") for i in range(2500))
    data = DXF_BYTES.replace(b"0\nENDSEC", comment + b" PK\x03\x04\n0\nENDSEC")
    assert data.index(b"PK\x03\x04") > 8192
    r = _upload(client, data=data)
    assert r.status_code == 202, r.text


def test_upload_dwg_repeated_bytes_accepted(client):
    r = _upload(client, data=b"AC1032" + b"x" * 200_000, name="mine.dwg")
    assert r.status_code == 202, r.text


def test_dxf_bomb_reason_accepts_sample_dxf():
    assert guest_uploads._dxf_bomb_reason(DXF_BYTES) is None


def test_dxf_bomb_reason_rejects_zip_signature():
    assert guest_uploads._dxf_bomb_reason(b"PK\x03\x04") == (
        "embedded zip signature in a DXF payload is rejected")


def test_dxf_bomb_reason_rejects_compression_ratio():
    assert guest_uploads._dxf_bomb_reason(b"x" * 4096) == (
        "pathological compression ratio in a DXF payload (possible decompression bomb)")


def test_dxf_bomb_reason_rejects_entity_count():
    assert guest_uploads._dxf_bomb_reason(_entity_bomb_dxf()) == (
        "implausible DXF entity count (possible entity-expansion bomb)")


def test_guest_rate_limit_per_ip(client, monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "2")
    assert _upload(client).status_code == 202
    assert _upload(client).status_code == 202
    r = _upload(client)
    assert r.status_code == 429
    assert r.json()["error"]["error_code"] == "quota_exceeded"
    # accounts are NOT rate-capped by the guest limiter
    assert _upload(client, headers={"X-Tenant-Id": "acme-solar"}).status_code == 202


def test_guest_rate_limit_global(client, monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_DAY", "1")
    assert _upload(client).status_code == 202
    r = _upload(client)
    assert r.status_code == 429


def test_upload_status_unknown_404(client):
    r = client.get("/api/drawings/u-doesnotexist/upload-status",
                   headers={"X-Tenant-Id": "guest-nobody"})
    assert r.status_code == 404


def test_upload_status_timeout_becomes_failed(client, monkeypatch):
    r = _upload(client)
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant)
    marker = guest_uploads.read_marker(backend, tenant, did)
    marker["status"] = "extracting"
    marker["uploaded_at"] = "2020-01-01T00:00:00+00:00"
    guest_uploads.write_marker(backend, tenant, did, marker)
    s = client.get(f"/api/drawings/{did}/upload-status",
                   headers={"X-Tenant-Id": tenant})
    assert s.json()["status"] == "failed"
    assert s.json()["error"]["error_code"] == "TIMEOUT"
    # persisted, not just computed: a second read agrees without recomputation
    marker2 = guest_uploads.read_marker(backend, tenant, did)
    assert marker2["status"] == "failed"


def test_dwg_at_aps_live_0_fails_honestly(client):
    r = _upload(client, data=b"AC1032rest-of-a-dwg-file", name="real.dwg")
    assert r.status_code == 202
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    s = client.get(f"/api/drawings/{did}/upload-status",
                   headers={"X-Tenant-Id": tenant})
    assert s.json()["status"] == "failed"
    assert s.json()["error"]["error_code"] == "APS_UNAVAILABLE"
    # and the intake read fails CLOSED — no demo bootstrap
    i = client.get(f"/api/drawings/{did}/intake", headers={"X-Tenant-Id": tenant})
    assert i.status_code == 404


def test_marker_records_content_identity(client):
    r = _upload(client)
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant)
    marker = guest_uploads.read_marker(backend, tenant, did)
    assert marker["bytes"] == len(DXF_BYTES)
    assert marker["filename"] == "mine.dxf"
    import hashlib
    assert marker["content_sha256"] == hashlib.sha256(DXF_BYTES).hexdigest()
    intake_ref = write_loop.intake_cache_key(tenant, did, 1)
    assert marker["intake_ref"] == intake_ref
    assert marker["intake_sha256"] == hashlib.sha256(
        backend.get(intake_ref)).hexdigest()


def test_policy_endpoint_reads_the_one_constant(client, monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_RETENTION_HOURS", "5.5")
    r = client.get("/api/site/guest-upload-policy")
    assert r.status_code == 200
    body = r.json()
    assert body["retention_hours"] == 5.5
    assert body["accepted"] == [".dwg", ".dxf"]
    assert body["enabled"] is True
    assert body["extract_live"] is False


def test_policy_reports_account_uploads_separately_from_guest(client, monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_ENABLED", "0")
    monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")
    response = client.get("/api/site/guest-upload-policy")
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is False
    assert body["guest_enabled"] is False
    assert body["account_enabled"] is True

    monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "0")
    body = client.get("/api/site/guest-upload-policy").json()
    assert body["account_enabled"] is False
    assert body["guest_enabled"] is False

    monkeypatch.setenv("LEAF_GUEST_UPLOADS_ENABLED", "1")
    body = client.get("/api/site/guest-upload-policy").json()
    assert body["guest_enabled"] is True
    assert body["enabled"] is True


def test_disabled_flag_503_and_policy_reports_it(client, monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_ENABLED", "0")
    assert _upload(client).status_code == 503
    assert client.get("/api/site/guest-upload-policy").json()["enabled"] is False


def test_purge_daemon_starts_even_when_uploads_disabled(monkeypatch):
    """Round-1 MAJOR: disabling NEW uploads never strands already-stamped
    retention promises — the daemon runs regardless of the enable flag."""
    class _Thread:
        def __init__(self, *args, **kwargs):
            self.started = False

        def start(self):
            self.started = True

        def is_alive(self):
            return self.started

    monkeypatch.setattr(guest_uploads.threading, "Thread", _Thread)
    monkeypatch.setattr(guest_uploads, "_PURGE_THREAD", None)
    monkeypatch.delenv("LEAF_GUEST_PURGE_DISABLED", raising=False)
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_ENABLED", "0")
    thread = guest_uploads.start_purge_daemon()
    assert thread is not None and thread.is_alive()


def test_purge_daemon_can_be_disabled_for_the_pytest_process(monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_PURGE_DISABLED", "1")
    assert guest_uploads.start_purge_daemon() is None


def test_invalid_upload_does_not_consume_guest_quota(client, monkeypatch):
    """Round-1 MAJOR: garbage requests must not drain the shared daily pool —
    quota is counted only after validation passes."""
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "1")
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_DAY", "1")
    assert _upload(client, name="junk.pdf").status_code == 400
    assert _upload(client, data=b"not a dwg", name="junk.dwg").status_code == 400
    # the one real slot is still available
    assert _upload(client).status_code == 202


def test_oversize_request_precheck_rejects_declared_length(client, monkeypatch):
    monkeypatch.setenv("LEAF_UPLOAD_MAX_BYTES", "64")
    big = b"0\nSECTION\n" + b"x" * 200_000
    r = _upload(client, data=big)
    assert r.status_code == 413
    assert "upload cap" in r.json()["error"]["message"]


def test_store_representation_dxf_intake_blob_plus_cache(client):
    """Rounds 1+2: a .dxf upload's v1 blob is the intake JSON (the demo
    drawing's own mock representation — raw DXF bytes under the store's
    immutable `.dwg` version key would be a mislabeled HostDwg on the first
    live write), and the parsed intake also sits at the cache sibling
    write_loop.read_intake prefers."""
    import store
    r = _upload(client)
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant)
    vkey = store.drawing_version_key(tenant, did, 1)
    blob = json.loads(backend.get(vkey).decode("utf-8"))
    assert blob["layers"] == ["Panels"], "dxf v1 blob must be the intake JSON"
    ckey = write_loop.intake_cache_key(tenant, did, 1)
    assert backend.exists(ckey), "parsed intake must sit at the cache sibling"
    assert json.loads(backend.get(ckey).decode("utf-8"))["layers"] == ["Panels"]


def test_dxf_layer_dedup_stays_linear_under_adversarial_input():
    """REGRESSION (review blocker, 2026-07-24): the layer dedup must not be
    quadratic in the number of UNIQUE layers.

    Routing live guest DXF to this parser put it on an unauthenticated path,
    and a guest picks the layer count: a LAYER entry costs ~36 bytes, so about
    728k unique layers fit inside LEAF_UPLOAD_MAX_BYTES. With `x not in
    <list>` dedup that measured 9.1s at 32k layers and extrapolated past an
    hour of pegged CPU at the cap. With set-backed membership the same cap-
    sized input parses in ~1.6s.

    The bound here is deliberately loose (100k layers, 20s) so it is a
    complexity guard, not a machine-speed benchmark: the old code needed well
    over a minute for this input, the new code needs a fraction of a second."""
    import time

    import dxf_intake
    n = 100_000
    out = ["0", "SECTION", "2", "TABLES"]
    for i in range(n):
        out += ["0", "LAYER", "2", f"layer_name_number_{i:07d}"]
    out += ["0", "ENDSEC", "0", "EOF"]
    raw = "\n".join(out).encode()

    t0 = time.perf_counter()
    parsed = dxf_intake.parse_dxf_bytes(raw, source_name="wide.dxf")
    elapsed = time.perf_counter() - t0

    assert len(parsed["layers"]) == n, "every unique layer must survive dedup"
    assert parsed["layers"][0] == "layer_name_number_0000000", "first-seen order preserved"
    assert parsed["layers"][-1] == f"layer_name_number_{n - 1:07d}"
    assert elapsed < 20.0, (
        f"parsing {n} unique layers took {elapsed:.1f}s — the TABLES layer dedup "
        "has gone quadratic again (see dxf_intake.seen_layers)")

    # The SECOND dedup site is _finish_entity, reached only through entities.
    # Guard it separately: a quadratic regression confined there would sail
    # past the TABLES case above (re-review, non-blocking coverage gap).
    m = 40_000
    ent = ["0", "SECTION", "2", "ENTITIES"]
    for i in range(m):
        ent += ["0", "LWPOLYLINE", "8", f"entity_layer_{i:07d}", "70", "1",
                "10", "0", "20", "0", "10", "1", "20", "1"]
    ent += ["0", "ENDSEC", "0", "EOF"]
    ent_raw = "\n".join(ent).encode()

    t0 = time.perf_counter()
    ent_parsed = dxf_intake.parse_dxf_bytes(ent_raw, source_name="entities.dxf")
    ent_elapsed = time.perf_counter() - t0

    assert len(ent_parsed["polylines"]) == m
    assert len(ent_parsed["layers"]) == m, "entity layers must dedup to all-unique"
    assert ent_parsed["layers"][0] == "entity_layer_0000000", "first-seen order preserved"
    assert ent_elapsed < 20.0, (
        f"parsing {m} entities on unique layers took {ent_elapsed:.1f}s — the "
        "_finish_entity layer dedup has gone quadratic again")


def test_dxf_layer_dedup_preserves_first_seen_order_with_repeats():
    """The set is a membership index only — `layers` must still be the
    first-seen ORDER of distinct names, which is part of the intake shape."""
    import dxf_intake
    body = (
        "0\nSECTION\n2\nENTITIES\n"
        "0\nLWPOLYLINE\n8\nBeta\n70\n1\n10\n0\n20\n0\n10\n1\n20\n1\n"
        "0\nLWPOLYLINE\n8\nAlpha\n70\n1\n10\n0\n20\n0\n10\n2\n20\n2\n"
        "0\nLWPOLYLINE\n8\nBeta\n70\n1\n10\n0\n20\n0\n10\n3\n20\n3\n"
        "0\nENDSEC\n0\nEOF\n"
    ).encode()
    assert dxf_intake.parse_dxf_bytes(body)["layers"] == ["Beta", "Alpha"]


def test_live_mode_dxf_parses_locally_and_never_calls_the_broker(client, monkeypatch):
    """REGRESSION (live staging, 2026-07-24): BY DEFAULT, at APS_LIVE=1 a .dxf
    must be parsed locally and must NOT be sent to the broker.

    Before the DXF-correct Activity existed, the DWG extract Activity declared
    HostDwg with a fixed `input.dwg` localName, so DXF bytes sent there arrived
    wearing a .dwg extension and AutoCAD rejected them ("Drawing file is not
    valid", ErrorStatus=434). Routing .dxf to the broker was a guaranteed PAID
    failure. The DXF-correct Activity lifts that, but the default routing stays
    local (free, instant) until the operator opts in via LEAF_GUEST_DXF_EXTRACT
    — this test locks the DEFAULT: the broker seam raises, so any default-path
    call to it surfaces as a failed status instead of the user's geometry."""
    import deps

    def _broker_must_not_be_called(tenant_id, drawing_id, attempt):
        raise AssertionError("a default-mode .dxf upload must never reach the APS broker")

    monkeypatch.delenv("LEAF_GUEST_DXF_EXTRACT", raising=False)
    monkeypatch.setattr(deps, "APS_LIVE", True)
    monkeypatch.setattr(guest_uploads, "_extract_via_broker",
                        _broker_must_not_be_called)
    r = _upload(client)
    assert r.status_code == 202
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]

    s = client.get(f"/api/drawings/{did}/upload-status",
                   headers={"X-Tenant-Id": tenant})
    assert s.status_code == 200
    assert s.json()["status"] == "ready", s.json().get("error")

    # and it is THEIR geometry, not a fabricated or cached intake
    i = client.get(f"/api/drawings/{did}/intake", headers={"X-Tenant-Id": tenant})
    assert i.status_code == 200
    intake = i.json()["intake"]
    assert intake["layers"] == ["Panels"]
    assert any(DISTINCTIVE_COORD in pt for pl in intake["polylines"]
               for pt in pl["pts"]), "must carry the uploaded DXF's own coordinates"


def test_live_upload_never_loads_broker_only_aps_credentials(client, monkeypatch):
    """The live app persists upload state on its shared drawings volume.

    APS extraction may cross the broker HTTP seam, but upload creation,
    extraction persistence, and status reads must not load the APS credential
    in the tenant-facing process.
    """
    monkeypatch.setattr(deps, "APS_LIVE", True)
    monkeypatch.setattr(
        deps,
        "get_da_client",
        lambda: pytest.fail("tenant app attempted to load broker-only APS credentials"),
    )
    monkeypatch.setattr(
        guest_uploads,
        "_extract_via_broker",
        lambda tenant_id, drawing_id, attempt: {
            "dwg": drawing_id,
            "layers": ["BrokerExtracted"],
            "polylines": [],
        },
    )

    receipt = _upload(
        client,
        data=b"AC1032" + b"\x00" * 64,
        name="real.dwg",
        headers={"X-Tenant-Id": "account-a"},
    )
    assert receipt.status_code == 202
    tenant = receipt.json()["tenant_id"]
    drawing = receipt.json()["drawing_id"]

    status = client.get(
        f"/api/drawings/{drawing}/upload-status",
        headers={"X-Tenant-Id": tenant},
    )
    assert status.status_code == 200
    assert status.json()["status"] == "ready"
    assert client.get(
        f"/api/drawings/{drawing}/intake",
        headers={"X-Tenant-Id": tenant},
    ).status_code == 200
    assert client.get(
        f"/api/drawings/{drawing}/versions",
        headers={"X-Tenant-Id": tenant},
    ).status_code == 200


@pytest.mark.parametrize(
    "configured", [None, "", "0", "true", "TRUE", "yes", "2", " 1 "]
)
def test_storage_cutover_gate_blocks_upload_before_any_receipt(
    client, monkeypatch, configured
):
    if configured is None:
        monkeypatch.delenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", configured)
    response = _upload(client, headers={"X-Tenant-Id": "account-a"})
    assert response.status_code == 503
    assert not any(guest_uploads.uploads_dir().glob("*"))


def test_upload_gate_is_independent_from_authored_mutation_gate(client, monkeypatch):
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")
    response = _upload(client, headers={"X-Tenant-Id": "account-a"})
    assert response.status_code == 202


def test_guest_disable_keeps_signed_account_lane_open(client, monkeypatch):
    import auth
    import tenancy

    canonical = "f49766b5-1e5a-4e67-a10f-4e3a9b576266"
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_ENABLED", "0")
    monkeypatch.setattr(
        auth,
        "verify_platform_token",
        lambda authorization: {"sub": "auth0|signed-account"},
    )
    monkeypatch.setattr(
        auth,
        "extract_tenant_claims",
        lambda payload: {
            "tenant_id": canonical,
            "org_id": "website-org-cuid",
            "tier": "demo",
        },
    )
    monkeypatch.setattr(
        deps,
        "resolve_active_platform_tenant_authority",
        lambda subject: (canonical, "hosted_pro"),
    )
    monkeypatch.setattr(
        tenancy,
        "get_store",
        lambda: SimpleNamespace(resolve_workspace=lambda tenant_id: None),
    )

    account = _upload(
        client,
        headers={
            "Authorization": "Bearer verified",
            "X-Tenant-Id": "forged-account",
        },
    )
    assert account.status_code == 202
    assert account.json()["tenant_id"] == canonical
    assert account.json()["tenant_kind"] == "account"
    staged_before_guest = sorted(guest_uploads.uploads_dir().glob("*"))

    signed_out_guest = _upload(client)
    guest_session = _upload(client, headers={"X-Guest-Session": "blocked"})
    assert signed_out_guest.status_code == 503
    assert guest_session.status_code == 503
    assert sorted(guest_uploads.uploads_dir().glob("*")) == staged_before_guest


def test_upload_surfaces_have_no_da_client_call_site():
    """Static guard for the app-side upload credential boundary."""
    for module in (uploads_router, guest_uploads):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "get_da_client" not in source


def test_dxf_extract_mode_aps_routes_dxf_through_the_broker(client, monkeypatch):
    """OPT-IN: with LEAF_GUEST_DXF_EXTRACT=aps at APS_LIVE=1, a .dxf goes to the
    broker (full-fidelity APS DXF Activity) instead of the local parser.

    Mock the broker seam so the test stays offline; the point is the ROUTING —
    the flag must send .dxf to _extract_via_broker, and the returned intake is
    served as-is (proving nothing silently re-parses locally)."""
    import deps
    aps_intake = {"dwg": "mine.dxf", "layers": ["ApsLayer"],
                  "polylines": [{"layer": "ApsLayer", "closed": True,
                                 "pts": [[7, 7, 0], [8, 8, 0]],
                                 "xdata": None, "handle": "FF"}]}
    calls = {"n": 0}

    def _fake_broker(tenant_id, drawing_id, attempt):
        calls["n"] += 1
        return aps_intake

    monkeypatch.setenv("LEAF_GUEST_DXF_EXTRACT", "aps")
    monkeypatch.setattr(deps, "APS_LIVE", True)
    monkeypatch.setattr(guest_uploads, "_extract_via_broker", _fake_broker)
    r = _upload(client)
    assert r.status_code == 202
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]

    s = client.get(f"/api/drawings/{did}/upload-status", headers={"X-Tenant-Id": tenant})
    assert s.status_code == 200
    assert s.json()["status"] == "ready", s.json().get("error")
    assert calls["n"] == 1, "aps mode must route .dxf through the broker exactly once"

    i = client.get(f"/api/drawings/{did}/intake", headers={"X-Tenant-Id": tenant})
    assert i.status_code == 200
    assert i.json()["intake"]["layers"] == ["ApsLayer"], "APS intake served verbatim"


def test_dxf_extract_mode_aps_ignored_when_aps_offline(client, monkeypatch):
    """The opt-in must NOT reach the broker at APS_LIVE=0 — there is no live
    APS to serve it, so DXF still parses locally (honest degrade, never a
    broker call that would fail)."""
    import deps

    def _broker_must_not_be_called(tenant_id, drawing_id, attempt):
        raise AssertionError("aps mode must not call the broker when APS is offline")

    monkeypatch.setenv("LEAF_GUEST_DXF_EXTRACT", "aps")
    monkeypatch.setattr(deps, "APS_LIVE", False)
    monkeypatch.setattr(guest_uploads, "_extract_via_broker", _broker_must_not_be_called)
    r = _upload(client)
    assert r.status_code == 202
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    s = client.get(f"/api/drawings/{did}/upload-status", headers={"X-Tenant-Id": tenant})
    assert s.json()["status"] == "ready", s.json().get("error")


def test_store_representation_dwg_raw_bytes_v1(client, monkeypatch):
    """A .dwg upload's v1 blob is the user's RAW DWG bytes — what a later
    live write signs and sends to APS as HostDwg. Extraction is mocked at
    the broker seam (the live path); the ingest branch under test is real."""
    import deps
    import store
    dwg_bytes = b"AC1032" + b"\x00" * 64
    fake_intake = {"dwg": "real.dwg", "layers": ["L1"],
                   "polylines": [{"layer": "L1", "closed": True,
                                  "pts": [[1, 2, 0], [3, 4, 0]],
                                  "xdata": None, "handle": "AA"}]}
    monkeypatch.setattr(deps, "APS_LIVE", True)
    monkeypatch.setattr(guest_uploads, "_extract_via_broker",
                        lambda tenant_id, drawing_id, attempt: fake_intake)
    r = _upload(client, data=dwg_bytes, name="real.dwg")
    assert r.status_code == 202
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant)
    assert backend.get(store.drawing_version_key(tenant, did, 1)) == dwg_bytes
    cached = json.loads(backend.get(
        write_loop.intake_cache_key(tenant, did, 1)).decode("utf-8"))
    assert cached == fake_intake
    # and the intake read serves the CACHE (their geometry), not the raw blob
    i = client.get(f"/api/drawings/{did}/intake", headers={"X-Tenant-Id": tenant})
    assert i.status_code == 200
    assert i.json()["intake"] == fake_intake


def test_chunked_oversized_body_hits_the_asgi_wall(client, monkeypatch):
    """Round-2 MAJOR: a LENGTH-LESS (chunked) oversized body must be stopped
    by the byte-counting ASGI middleware before multipart parsing can spool
    it to disk — no Content-Length header to pre-check."""
    monkeypatch.setenv("LEAF_UPLOAD_MAX_BYTES", "1024")
    boundary = "x-test-boundary"

    def chunks():
        yield (f"--{boundary}\r\ncontent-disposition: form-data; "
               f"name=\"file\"; filename=\"big.dxf\"\r\n\r\n").encode()
        for _ in range(2100):  # ~2.1 MB, far past cap + slack
            yield b"y" * 1024
        yield f"\r\n--{boundary}--\r\n".encode()

    r = client.post("/api/drawings/upload", content=chunks(),
                    headers={"content-type": f"multipart/form-data; boundary={boundary}"})
    # The abort raised by the counting receive() lands inside starlette's
    # multipart parser, whose broad except answers 400; a clean 413 comes
    # only from the declared-length path. EITHER status proves the wall —
    # the bounded spool is the security property, so also prove no drawing
    # was ever staged or marked.
    assert r.status_code in (400, 413)
    assert not any(guest_uploads.uploads_dir().glob("*")), \
        "nothing may reach staging past the byte wall"


def test_compose_stack_shares_the_uploads_staging_volume():
    """Round-2 BLOCKER guard: the app stages uploads and the broker extracts
    them — in the compose stack that only works through a SHARED volume with
    a matching LEAF_UPLOADS_DIR in BOTH services. String-level lockstep check
    so the wiring cannot silently drift out of the compose file."""
    compose = (Path(__file__).resolve().parent.parent.parent
               / "docker-compose.yml").read_text(encoding="utf-8")
    assert compose.count("LEAF_UPLOADS_DIR: /data/uploads") == 2, \
        "both app and broker must point at the shared staging dir"
    assert compose.count("- leaf-uploads:/data/uploads") == 2, \
        "both app and broker must mount the shared uploads volume"
    assert "\n  leaf-uploads:" in compose, "the named volume must be declared"


def test_session_route_serves_uploaded_drawing_not_demo(client):
    """Round-1 BLOCKER (session half): offline GET /api/session?dwg=<upload>
    must serve THEIR intake (or 404), never the cached rooftop demo."""
    r = _upload(client)
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    s = client.get(f"/api/session?dwg={did}", headers={"X-Tenant-Id": tenant})
    assert s.status_code == 200
    coords = [c for p in s.json()["intake"]["polylines"] for pt in p["pts"] for c in pt]
    assert DISTINCTIVE_COORD in coords
    assert ROOFTOP_COORD not in coords
    # unknown drawing under a guest tenant: honest 404, no bootstrap
    missing = client.get("/api/session?dwg=u-missing", headers={"X-Tenant-Id": tenant})
    assert missing.status_code == 404
    # regression: the default dwg still serves the cached demo intake
    default = client.get("/api/session", headers={"X-Tenant-Id": "acme-solar"})
    assert default.status_code == 200
    default_coords = [c for p in default.json()["intake"]["polylines"] for pt in p["pts"] for c in pt]
    assert ROOFTOP_COORD in default_coords


def test_guest_same_bytes_reupload_returns_same_receipt_and_quota_once(client, monkeypatch):
    """§19 idempotent guest uploads (FE round-3 MAJOR, receipt recovery): the
    guest drawing id is content-derived, so re-posting the SAME bytes returns
    the SAME drawing — and does NOT consume quota again. Proven with a 1/day
    IP cap: the identical re-upload still succeeds; different bytes then 429."""
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "1")
    guest_uploads._reset_rate_state()

    first = _upload(client)
    assert first.status_code == 202
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]

    again = _upload(client, headers={"X-Tenant-Id": tenant})
    assert again.status_code == 202, again.text
    assert again.json()["drawing_id"] == did          # same drawing, not a copy
    assert again.json()["tenant_id"] == tenant
    assert again.json()["status"] == "ready"          # echoes the CURRENT state

    other = DXF_BYTES.replace(b"111.25", b"999.99")
    blocked = _upload(client, data=other, headers={"X-Tenant-Id": tenant})
    assert blocked.status_code == 429                 # cap was 1: dedupe was free

    # Same bytes as a DIFFERENT (fresh) guest still mints its own drawing.
    fresh = _upload(client)
    assert fresh.status_code == 429                   # ...but the cap stops it here


def test_guest_failed_upload_retry_replaces_failure(client, monkeypatch):
    """A terminally FAILED attempt is not deduped: re-uploading the same
    bytes reuses the derived id and replaces the failure with a fresh
    extraction. The failure is produced the real way (extraction raises, so
    no manifest exists) — that is the shape the retry path keys on."""
    import dxf_intake
    real_parse = dxf_intake.parse_dxf_file
    calls = {"n": 0}

    def flaky_parse(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise guest_uploads._ExtractError("INTERNAL", "transient boom",
                                              retryable=True)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(dxf_extract_child, "parse_file", flaky_parse)

    first = _upload(client)
    assert first.status_code == 202
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "failed"

    retry = _upload(client, headers={"X-Tenant-Id": tenant})
    assert retry.status_code == 202
    assert retry.json()["drawing_id"] == did
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "ready"


def test_account_same_bytes_reupload_mints_new_drawing(client):
    """Account uploads keep random ids: two intentional uploads of one file
    stay two independent drawings (dedupe is a GUEST posture only)."""
    a = _upload(client, headers={"X-Tenant-Id": "acme-solar"})
    b = _upload(client, headers={"X-Tenant-Id": "acme-solar"})
    assert a.status_code == 202 and b.status_code == 202
    assert a.json()["drawing_id"] != b.json()["drawing_id"]


def test_guest_failed_retry_wipes_partial_ingest_residue(client, monkeypatch):
    """Round-5 MAJOR: a failed ingest can leave partial residue (a v1 blob
    without a manifest would wedge the derived id in ingest's immutable-
    version refusal forever). The retry must WIPE the drawing dir and start
    clean under the same derived id."""
    import store
    import dxf_intake
    real_parse = dxf_intake.parse_dxf_file
    calls = {"n": 0}

    def flaky_parse(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise guest_uploads._ExtractError("INTERNAL", "boom", retryable=True)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(dxf_extract_child, "parse_file", flaky_parse)
    first = _upload(client)
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "failed"

    # Plant the worst residue shape: a v1 version blob with NO manifest.
    backend.put(store.drawing_version_key(tenant, did, 1), b"partial-ingest-residue")

    retry = _upload(client, headers={"X-Tenant-Id": tenant})
    assert retry.status_code == 202
    assert retry.json()["drawing_id"] == did
    marker = guest_uploads.read_marker(backend, tenant, did)
    assert marker["status"] == "ready", marker.get("error")
    intake = client.get(f"/api/drawings/{did}/intake",
                        headers={"X-Tenant-Id": tenant})
    assert intake.status_code == 200


def test_stale_worker_cannot_overwrite_replaced_attempt(client, monkeypatch):
    """Round-5 MAJOR: a timed-out attempt's worker thread that is STILL
    RUNNING when the retry replaces the marker must fence itself out — the
    locked tail re-checks the attempt token, not mere marker existence."""
    import dxf_intake
    from concurrent.futures import ThreadPoolExecutor
    real_parse = dxf_intake.parse_dxf_file
    state = {"old_worker_ran": False}

    def parse_with_midflight_replacement(*args, **kwargs):
        intake = real_parse(*args, **kwargs)
        if not state["old_worker_ran"]:
            state["old_worker_ran"] = True
            tenant, did = state["tenant"], state["did"]
            backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
            # The attempt times out (status_view's persistence, simulated
            # here with the marker this worker owns)...
            marker = guest_uploads.read_marker(backend, tenant, did)
            guest_uploads._mark_failed(backend, tenant, did, marker,
                                       "TIMEOUT", "budget exceeded", retryable=True)
            # ...and the user's retry replaces the attempt and queues its
            # worker. The old worker must retire before the retry extracts.
            retry = _upload(client, headers={"X-Tenant-Id": tenant})
            assert retry.status_code == 202
            assert retry.json()["drawing_id"] == did
            state["new_attempt"] = guest_uploads.read_marker(
                backend, tenant, did)["attempt"]
        return intake

    # First upload: capture ids BEFORE extraction runs, so run the thread
    # manually instead of inline.
    monkeypatch.setattr(guest_uploads, "start_extraction_thread", lambda *a, **k: None)
    monkeypatch.setattr(dxf_extract_child, "parse_file", parse_with_midflight_replacement)
    first = _upload(client)
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    state["tenant"], state["did"] = tenant, did
    retry_workers = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        def start_retry(t, d, e):
            worker = pool.submit(guest_uploads.run_extraction, t, d, e)
            retry_workers.append(worker)
            return worker
        monkeypatch.setattr(guest_uploads, "start_extraction_thread", start_retry)
        guest_uploads.run_extraction(tenant, did, ".dxf")  # the OLD worker
        assert len(retry_workers) == 1
        retry_workers[0].result(timeout=10)

    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    final = guest_uploads.read_marker(backend, tenant, did)
    assert state["old_worker_ran"]
    assert final["attempt"] == state["new_attempt"], \
        "the old worker must not overwrite the replacement attempt"
    assert final["status"] == "ready"


def test_mark_failed_never_demotes_a_terminal_state(client):
    """Round-6 MAJOR: a committed ready must never be overwritten by a late
    failure — a twin worker's error or a stale status snapshot arrives with
    a matching attempt token, and the status guard alone must stop it."""
    first = _upload(client)
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    ready = guest_uploads.read_marker(backend, tenant, did)
    assert ready["status"] == "ready"

    stale_snapshot = dict(ready, status="extracting")  # same attempt token
    wrote = guest_uploads._mark_failed(backend, tenant, did, stale_snapshot,
                                       "TIMEOUT", "late twin failure",
                                       retryable=True)
    assert wrote is False
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "ready"


def test_failed_retry_wipe_failure_is_honest_and_recoverable(client, monkeypatch):
    """Round-6 MAJOR: if the residue wipe cannot be verified, the retry must
    fail honestly (500, retryable) — never fall through to a random id or a
    wedged ingest — and the surviving failed marker must route a LATER retry
    straight back into the replace path."""
    import dxf_intake
    # Round-7 MAJOR scenario: a per-IP cap of exactly 2 proves the failed
    # wipe consumes NO slot — slot 1 is the failed extraction, slot 2 must
    # still be available for the successful recovery retry.
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "2")
    guest_uploads._reset_rate_state()
    real_parse = dxf_intake.parse_dxf_file
    calls = {"n": 0}

    def flaky_parse(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise guest_uploads._ExtractError("INTERNAL", "boom", retryable=True)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(dxf_extract_child, "parse_file", flaky_parse)
    first = _upload(client)
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "failed"

    real_wipe = guest_uploads.wipe_failed_attempt_residue
    monkeypatch.setattr(guest_uploads, "wipe_failed_attempt_residue",
                        lambda *a: False)
    blocked = _upload(client, headers={"X-Tenant-Id": tenant})
    assert blocked.status_code == 500
    assert blocked.json()["error"]["retryable"] is True
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "failed"

    monkeypatch.setattr(guest_uploads, "wipe_failed_attempt_residue", real_wipe)
    monkeypatch.setattr(dxf_extract_child, "parse_file", real_parse)
    retry = _upload(client, headers={"X-Tenant-Id": tenant})
    assert retry.status_code == 202
    assert retry.json()["drawing_id"] == did
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "ready"


def test_timeout_view_lost_race_reports_one_coherent_snapshot(client, monkeypatch):
    """Round-7 MINOR: when the TIMEOUT persist loses to a replacement
    attempt, the status view must serve the NEW marker wholesale — never the
    new status spliced onto the stale snapshot's filename and times."""
    r = _upload(client)
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant)
    stale = guest_uploads.read_marker(backend, tenant, did)
    stale["status"] = "extracting"
    stale["uploaded_at"] = "2020-01-01T00:00:00+00:00"
    guest_uploads.write_marker(backend, tenant, did, stale)

    replacement = dict(stale, attempt="ffffffffffffffff", status="ready",
                       filename="replacement.dxf",
                       uploaded_at="2026-01-01T00:00:00+00:00")
    real_mark = guest_uploads._mark_failed

    def swap_then_mark(backend_, tenant_, did_, marker_, *args, **kwargs):
        guest_uploads.write_marker(backend_, tenant_, did_, replacement)
        return real_mark(backend_, tenant_, did_, marker_, *args, **kwargs)

    monkeypatch.setattr(guest_uploads, "_mark_failed", swap_then_mark)
    view = guest_uploads.status_view(backend, tenant, did)
    assert view["status"] == "ready"
    assert view["filename"] == "replacement.dxf"
    assert view["uploaded_at"] == "2026-01-01T00:00:00+00:00"


def test_quota_rejected_retry_cannot_destroy_readable_data(client, monkeypatch):
    """Round-8 MAJOR: a failed attempt can leave a COMMITTED manifest that
    intake still serves (ingest succeeded, the cache write did not). A
    quota-rejected retry must NOT delete that readable data — the visible
    wipe runs only after the quota charge, as part of a paid replacement."""
    real_cache_key = write_loop.intake_cache_key

    def broken_cache_key(*args, **kwargs):
        raise ValueError("cache write breaks AFTER ingest committed the manifest")

    monkeypatch.setattr(write_loop, "intake_cache_key", broken_cache_key)
    first = _upload(client)
    assert first.status_code == 202
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "failed"
    import store
    assert backend.exists(store.manifest_key(tenant, did)), \
        "precondition: the failed attempt left a committed manifest"
    monkeypatch.setattr(write_loop, "intake_cache_key", real_cache_key)
    assert client.get(f"/api/drawings/{did}/intake",
                      headers={"X-Tenant-Id": tenant}).status_code == 200, \
        "precondition: the manifest is API-visible despite the failed marker"

    # Exhaust the quota, then retry: 429 — and the data must SURVIVE.
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "1")
    blocked = _upload(client, headers={"X-Tenant-Id": tenant})
    assert blocked.status_code == 429
    assert backend.exists(store.manifest_key(tenant, did))
    assert client.get(f"/api/drawings/{did}/intake",
                      headers={"X-Tenant-Id": tenant}).status_code == 200

    # With quota available the paid replacement proceeds under the same id.
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "10")
    retry = _upload(client, headers={"X-Tenant-Id": tenant})
    assert retry.status_code == 202
    assert retry.json()["drawing_id"] == did
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "ready"


def test_visible_wipe_failure_refunds_the_quota_charge(client, monkeypatch):
    """Round-8 companion: when the PAID visible-manifest wipe fails, the
    charge is refunded — proven with a cap of exactly 2: slot 1 is the
    failed extraction, the failed-wipe 500 must not hold slot 2."""
    real_cache_key = write_loop.intake_cache_key
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "2")
    guest_uploads._reset_rate_state()
    monkeypatch.setattr(write_loop, "intake_cache_key",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    first = _upload(client)
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "failed"
    monkeypatch.setattr(write_loop, "intake_cache_key", real_cache_key)

    real_wipe = guest_uploads.wipe_failed_attempt_residue
    monkeypatch.setattr(guest_uploads, "wipe_failed_attempt_residue",
                        lambda *a: False)
    blocked = _upload(client, headers={"X-Tenant-Id": tenant})
    assert blocked.status_code == 500
    assert blocked.json()["error"]["retryable"] is True

    monkeypatch.setattr(guest_uploads, "wipe_failed_attempt_residue", real_wipe)
    retry = _upload(client, headers={"X-Tenant-Id": tenant})
    assert retry.status_code == 202, "the refunded slot must still be available"
    assert retry.json()["drawing_id"] == did
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "ready"


def test_raising_wipe_still_refunds_the_paid_charge(client, monkeypatch):
    """Round-9 MAJOR: the wipe's failure can be an OSError (e.g. iterdir on
    the residue root), not just a False return. The containment inside
    wipe_failed_attempt_residue must convert it to False so the paid-path
    refund still runs — cap-2 proof: the recovery retry gets the slot."""
    real_cache_key = write_loop.intake_cache_key
    monkeypatch.setenv("LEAF_GUEST_UPLOADS_PER_IP_PER_DAY", "2")
    guest_uploads._reset_rate_state()
    monkeypatch.setattr(write_loop, "intake_cache_key",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    first = _upload(client)
    tenant, did = first.json()["tenant_id"], first.json()["drawing_id"]
    backend = write_loop.backend_for_tenant(tenant, aps_live=False, da=None)
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "failed"
    monkeypatch.setattr(write_loop, "intake_cache_key", real_cache_key)

    class _BoomDir:
        def is_dir(self):
            return True

        def iterdir(self):
            raise OSError("residue enumeration failed")

    real_dir = guest_uploads.guest_drawing_dir
    monkeypatch.setattr(guest_uploads, "guest_drawing_dir",
                        lambda *a: _BoomDir())
    blocked = _upload(client, headers={"X-Tenant-Id": tenant})
    assert blocked.status_code == 500
    assert blocked.json()["error"]["retryable"] is True

    monkeypatch.setattr(guest_uploads, "guest_drawing_dir", real_dir)
    retry = _upload(client, headers={"X-Tenant-Id": tenant})
    assert retry.status_code == 202, "the refunded slot must still be available"
    assert retry.json()["drawing_id"] == did
    assert guest_uploads.read_marker(backend, tenant, did)["status"] == "ready"


def _fingerprint_dxf_bytes(records="", newline="\n"):
    text = "0\nSECTION\n2\nENTITIES\n" + records + "0\nENDSEC\n0\nEOF\n"
    return text.replace("\n", newline).encode("utf-8")


def test_drawing_fingerprint_counts_model_objects_and_header_layers():
    from drawing_fingerprint import SCHEMA, fingerprint_dxf

    raw = _fingerprint_dxf_bytes(
        "0\nLINE\n8\n A \n8\nignored-second-layer\n"
        "0\nLWPOLYLINE\n8\nA\n"
        "0\nHATCH\n8\nB\n"
        "0\nPOINT\n8\na\n"
        "0\nFUTURE_ENTITY\n8\nB\n"
        "0\nLINE\n8\npaper\n67\n1\n67\n0\n"
        "0\nPOLYLINE\n8\nA\n"
        "0\nVERTEX\n8\nchild\n0\nVERTEX\n8\nchild\n0\nSEQEND\n"
        "0\nINSERT\n8\nB\n0\nATTRIB\n8\nchild\n0\nSEQEND\n"
        "0\nLINE\n100\nAcDbEntity\n8\nA\n100\nAcDbLine\n8\nlate\n67\n1\n"
        "0\nLINE\n100\nAcDbEntity\n100\nAcDbLine\n8\nlate\n"
        "0\nLINE\n1001\nAPP\n8\nxdata\n67\n1\n"
        "0\nTEXT\n1\ntext\u2028with\vseparators\n999\ncomment\n"
        "0\nLINE\n8\n\tkept\t\n"
    )
    result = fingerprint_dxf(raw)
    assert result["schema"] == SCHEMA
    assert result["status"] == "ok"
    assert result["reason"] is None
    assert result["model_objects"] == 12
    assert result["layer_count"] == 5
    assert result["layers"] == [
        {"name": "A", "count": 4},
        {"name": "0", "count": 3},
        {"name": "B", "count": 3},
        {"name": "\tkept\t", "count": 1},
        {"name": "a", "count": 1},
    ]
    assert result["layers_omitted"] == 0


def test_drawing_fingerprint_newlines_and_bom_preserve_counts_but_hash_raw_bytes():
    import hashlib
    from drawing_fingerprint import fingerprint_dxf

    records = "0\nLINE\n8\nroof\n0\nTEXT\n1\na\u2028b\n"
    lf = _fingerprint_dxf_bytes(records)
    crlf = _fingerprint_dxf_bytes(records, "\r\n")
    results = [fingerprint_dxf(raw) for raw in (lf, crlf, b"\xef\xbb\xbf" + lf)]
    for raw, result in zip((lf, crlf, b"\xef\xbb\xbf" + lf), results):
        assert result["status"] == "ok"
        assert result["sha256"] == hashlib.sha256(raw).hexdigest()
        assert result["bytes"] == len(raw)
        assert result["model_objects"] == 2
        assert result["layers"] == results[0]["layers"]
        assert result["layers_digest"] == results[0]["layers_digest"]
    assert len({result["sha256"] for result in results}) == 3


@pytest.mark.parametrize("raw,reason", [
    (b"AutoCAD Binary DXF\xff", "binary_dxf"),
    (b"\xff", "encoding"),
    (b"0\nEOF\n", "malformed"),
    (b"0\nSECTION\n2\nENTITIES\n0\nLINE\n", "truncated"),
    (b"0\nSECTION\n2\nENTITIES\n0\nLINE\n8", "truncated"),
    (_fingerprint_dxf_bytes("not-a-code\nLINE\n"), "malformed"),
    (_fingerprint_dxf_bytes("0\nLINE\n8\n" + "x" * 256 + "\n"), "malformed"),
    (_fingerprint_dxf_bytes() + _fingerprint_dxf_bytes(), "malformed"),
    (_fingerprint_dxf_bytes("\n0\nLINE\n"), "malformed"),
])
def test_drawing_fingerprint_unavailable(raw, reason):
    import hashlib
    from drawing_fingerprint import SCHEMA, fingerprint_dxf

    assert fingerprint_dxf(raw) == {
        "schema": SCHEMA, "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw), "status": "unavailable", "reason": reason,
        "model_objects": None, "layer_count": None, "layers_digest": None,
        "layers": [], "layers_omitted": 0,
    }


def test_drawing_fingerprint_empty_entities_and_trailing_blanks():
    import hashlib
    from drawing_fingerprint import SCHEMA, fingerprint_dxf

    result = fingerprint_dxf(_fingerprint_dxf_bytes() + b"\n \n\r\n")
    assert result["status"] == "ok"
    assert result["model_objects"] == result["layer_count"] == 0
    assert result["layers"] == []
    assert result["layers_omitted"] == 0
    assert result["layers_digest"] == hashlib.sha256((SCHEMA + "\n").encode()).hexdigest()


def test_drawing_fingerprint_caps_rows_but_digests_every_layer():
    import hashlib
    from drawing_fingerprint import fingerprint_dxf

    names = [f"layer-{i:03d}" for i in range(100)]
    records = "".join(f"0\nLINE\n8\n{name}\n" * (i + 1)
                      for i, name in enumerate(names))
    result = fingerprint_dxf(_fingerprint_dxf_bytes(records))
    digest_input = "leaf.drawing-fingerprint.v1\n" + "".join(
        f"{i + 1}\t{name}\n" for i, name in enumerate(names))
    assert result["status"] == "ok"
    assert result["model_objects"] == 5050
    assert result["layer_count"] == 100
    assert result["layers_omitted"] == 36
    assert result["layers"] == [
        {"name": names[i], "count": i + 1} for i in range(99, 35, -1)]
    assert result["layers_digest"] == hashlib.sha256(digest_input.encode("utf-8")).hexdigest()


def test_drawing_fingerprint_non_ascii_digest_and_tie_order():
    import hashlib
    from drawing_fingerprint import fingerprint_dxf

    result = fingerprint_dxf(_fingerprint_dxf_bytes(
        "0\nLINE\n8\n\u96ea\n0\nLINE\n8\n\u00e9\n0\nLINE\n8\nZ\n"))
    expected = "leaf.drawing-fingerprint.v1\n1\tZ\n1\t\u00e9\n1\t\u96ea\n".encode("utf-8")
    assert result["layers_digest"] == hashlib.sha256(expected).hexdigest()
    assert result["layers"] == [
        {"name": "Z", "count": 1}, {"name": "\u00e9", "count": 1},
        {"name": "\u96ea", "count": 1},
    ]


def test_upload_status_reports_source_hash_and_fingerprint(client):
    import hashlib

    upload = _upload(client)
    assert upload.status_code == 202, upload.text
    receipt = upload.json()
    status = client.get(
        f"/api/drawings/{receipt['drawing_id']}/upload-status",
        headers={"X-Tenant-Id": receipt["tenant_id"]})
    assert status.status_code == 200, status.text
    result = status.json()
    assert result["status"] == "ready"
    assert result["content_sha256"] == hashlib.sha256(DXF_BYTES).hexdigest()
    assert result["fingerprint"]["status"] == "ok"
    assert result["fingerprint"]["sha256"] == result["content_sha256"]
    assert result["fingerprint"]["layers"] == [{"name": "Panels", "count": 1}]


def test_upload_fingerprint_exception_still_becomes_ready(client, monkeypatch):
    calls = []

    def broken_fingerprint(raw):
        calls.append(raw)
        raise RuntimeError("optional fingerprint failed")

    monkeypatch.setattr(guest_uploads, "fingerprint_dxf", broken_fingerprint)
    upload = _upload(client)
    assert upload.status_code == 202, upload.text
    receipt = upload.json()
    status = client.get(
        f"/api/drawings/{receipt['drawing_id']}/upload-status",
        headers={"X-Tenant-Id": receipt["tenant_id"]})
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "ready"
    assert status.json()["fingerprint"] is None
    backend = write_loop.upload_backend_for_tenant(receipt["tenant_id"])
    marker = guest_uploads.read_marker(backend, receipt["tenant_id"], receipt["drawing_id"])
    assert "fingerprint" not in marker
    assert calls == [DXF_BYTES]


@pytest.mark.parametrize("fingerprint", [None, [], "invalid", {"schema": "future"}])
def test_upload_status_filters_unrecognized_fingerprint(monkeypatch, fingerprint):
    monkeypatch.setattr(guest_uploads, "read_marker", lambda *args: {
        "status": "ready", "fingerprint": fingerprint,
    })
    result = guest_uploads.status_view(None, "tenant", "drawing")
    assert result["fingerprint"] is None
    assert result["content_sha256"] is None


def test_drawing_fingerprint_100000_lines_under_five_seconds():
    import time
    from drawing_fingerprint import fingerprint_dxf

    raw = _fingerprint_dxf_bytes("0\nLINE\n8\nroof\n10\n1\n20\n2\n" * 100_000)
    started = time.perf_counter()
    result = fingerprint_dxf(raw)
    elapsed = time.perf_counter() - started
    assert result["status"] == "ok"
    assert result["model_objects"] == 100_000
    assert result["layers"] == [{"name": "roof", "count": 100_000}]
    assert elapsed < 5, f"fingerprinting took {elapsed:.3f}s"


@pytest.fixture()
def account_quota_memory(monkeypatch):
    monkeypatch.setenv("LEAF_UPLOAD_STORE", "legacy")
    monkeypatch.delenv("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", raising=False)
    monkeypatch.delenv("LEAF_ACCOUNT_UPLOADS_PER_DAY", raising=False)
    guest_uploads.reset_account_quota_state()
    yield
    guest_uploads.reset_account_quota_state()


@pytest.fixture()
def account_quota_client(client, monkeypatch, account_quota_memory):
    # Same verified-token / active-binding setup as the live account tests above.
    import auth
    import tenancy

    binding = {"workspace": "f49766b5-1e5a-4e67-a10f-4e3a9b576266"}
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(auth, "verify_platform_token", lambda authorization: {"sub": "auth0|bound"})
    monkeypatch.setattr(auth, "extract_tenant_claims", lambda payload: {
        "tenant_id": binding["workspace"], "org_id": binding["workspace"], "tier": "hosted_pro",
    })
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority",
                        lambda subject: (binding["workspace"], "hosted_pro"))
    monkeypatch.setattr(tenancy, "get_store", lambda: SimpleNamespace(resolve_workspace=lambda tenant_id: None))
    monkeypatch.setattr(entitlements, "entitlements_for", lambda *args: {"upload": True})
    monkeypatch.setattr(guest_uploads, "start_extraction_thread", lambda *args: None)
    return client, binding


@pytest.mark.parametrize("name,reader,default", [
    ("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", guest_uploads.account_workspace_daily_cap, 20),
    ("LEAF_ACCOUNT_UPLOADS_PER_DAY", guest_uploads.account_global_daily_cap, 500),
])
@pytest.mark.parametrize("raw", [None, "bad", "1.5", "-1", "1000001", "0", "1", "1000000"])
def test_account_quota_settings(monkeypatch, name, reader, default, raw):
    if raw is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, raw)
    assert reader() == (int(raw) if raw in {"0", "1", "1000000"} else default)


def test_account_quota_utc_day_and_reset():
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 11, 25, 23, 30, tzinfo=timezone(timedelta(hours=-6)))
    assert guest_uploads.account_quota_day(now) == "2026-11-26"
    assert guest_uploads.account_quota_resets_at("2026-12-31") == "2027-01-01T00:00:00Z"


def test_account_workspace_daily_limit_and_verified_workspace(account_quota_client):
    client, binding = account_quota_client
    headers = {"Authorization": "Bearer verified", "X-Tenant-Id": "forged-workspace"}
    for _ in range(20):
        assert _upload(client, headers=headers).status_code == 202
    response = _upload(client, headers=headers)
    assert response.status_code == 429
    body = response.json()
    assert body["error"]["message"] == (
        "Your workspace has sent 20 drawings today. You can send more after the daily reset.")
    assert body["error"]["error_code"] == ErrorCode.QUOTA_EXCEEDED
    assert body["error"]["retryable"] is True
    assert body["quota"] == {"scope": "workspace", "limit": 20,
                             "resets_at": guest_uploads.account_quota_resets_at(guest_uploads.account_quota_day())}
    assert int(response.headers["Retry-After"]) > 0
    state = guest_uploads._ACCOUNT_QUOTA_STATE[guest_uploads.account_quota_day()]
    assert state[f"workspace:{binding['workspace']}"] == 20
    assert "workspace:forged-workspace" not in state
    binding["workspace"] = "f49766b5-1e5a-4e67-a10f-4e3a9b576267"
    assert _upload(client, headers=headers).status_code == 202


@pytest.mark.parametrize("cap,message", [
    (0, "Sending drawings is turned off for your workspace right now."),
    (1, "Your workspace has sent 1 drawing today. You can send more after the daily reset."),
])
def test_account_quota_exact_messages_and_telemetry(account_quota_client, monkeypatch, cap, message):
    import telemetry_sink

    client, _ = account_quota_client
    events = []
    monkeypatch.setattr(telemetry_sink, "emit", lambda event, **kwargs: events.append((event, kwargs)))
    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", str(cap))
    headers = {"Authorization": "Bearer verified"}
    if cap:
        assert _upload(client, headers=headers).status_code == 202
    response = _upload(client, headers=headers)
    assert response.status_code == 429
    assert response.json()["error"]["message"] == message
    assert events[-1][0] == "drawing.upload_rejected"
    assert events[-1][1]["labels"]["reason"] == "quota"


def test_account_global_quota_hides_limit_and_does_not_charge_workspace(account_quota_client, monkeypatch):
    import telemetry_sink

    client, binding = account_quota_client
    events = []
    monkeypatch.setattr(telemetry_sink, "emit", lambda event, **kwargs: events.append(kwargs))
    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_DAY", "1")
    headers = {"Authorization": "Bearer verified"}
    assert _upload(client, headers=headers).status_code == 202
    binding["workspace"] = "f49766b5-1e5a-4e67-a10f-4e3a9b576267"
    response = _upload(client, headers=headers)
    assert response.status_code == 429
    assert response.json()["quota"]["scope"] == "global"
    assert response.json()["quota"]["limit"] is None
    assert response.json()["error"]["message"] == (
        "Leaf Automation Studio has reached its daily drawing limit. Please try again after the daily reset.")
    assert events[-1]["labels"]["reason"] == "quota"
    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_DAY", "2")
    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", "1")
    assert _upload(client, headers=headers).status_code == 202


def test_account_quota_new_day_and_refund_original_day(account_quota_memory, monkeypatch):
    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", "1")
    monkeypatch.setattr(guest_uploads, "account_quota_day", lambda: "2026-11-25")
    yesterday = guest_uploads.check_and_count_account_upload("workspace")
    assert yesterday.accepted
    assert not guest_uploads.check_and_count_account_upload("workspace").accepted
    monkeypatch.setattr(guest_uploads, "account_quota_day", lambda: "2026-11-26")
    today = guest_uploads.check_and_count_account_upload("workspace")
    assert today.accepted
    guest_uploads.refund_account_upload(yesterday)
    guest_uploads.refund_account_upload(yesterday)
    assert not guest_uploads.check_and_count_account_upload("workspace").accepted
    assert guest_uploads._ACCOUNT_QUOTA_STATE["2026-11-25"] == {"workspace:workspace": 0, "global": 0}
    monkeypatch.setattr(guest_uploads, "account_quota_day", lambda: "2026-11-25")
    assert guest_uploads.check_and_count_account_upload("workspace").accepted
    assert not guest_uploads.check_and_count_account_upload("workspace").accepted


@pytest.mark.parametrize("refusal", ["size", "type", "entitlement", "engine", "disabled", "fence"])
def test_account_refusals_do_not_charge(account_quota_client, monkeypatch, refusal):
    client, _ = account_quota_client
    headers = {"Authorization": "Bearer verified"}
    data, name = DXF_BYTES, "mine.dxf"
    expected = 400
    if refusal == "size":
        monkeypatch.setattr(guest_uploads, "max_upload_bytes", lambda: 1)
        expected = 413
    elif refusal == "type":
        name = "mine.txt"
    elif refusal == "entitlement":
        monkeypatch.setattr(entitlements, "entitlements_for", lambda *args: {"upload": False})
        expected = 403
    elif refusal == "engine":
        monkeypatch.setattr(uploads_router.dwg_convert, "available", lambda: False)
        monkeypatch.setattr(guest_uploads, "dwg_extract_mode", lambda: "local")
        name, data, expected = "mine.dwg", b"AC1027" + b"\x00" * 128, 503
    elif refusal == "disabled":
        monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "0")
        expected = 503
    elif refusal == "fence":
        from contextlib import contextmanager

        @contextmanager
        def fenced():
            yield {"reason_code": "test-fence"}

        monkeypatch.setattr(write_loop, "upload_mutation_refusal_guard", fenced)
        monkeypatch.setattr(write_loop, "log_mutation_refused", lambda *args, **kwargs: None)
        monkeypatch.setattr(write_loop, "mutation_refusal_envelope", lambda *args, **kwargs: {"error": {}})
        expected = 503
    response = _upload(client, data=data, name=name, headers=headers)
    assert response.status_code == expected, response.text
    assert guest_uploads._ACCOUNT_QUOTA_STATE == {}


@pytest.mark.parametrize("failure", ["mint", "collision", "marker", "stage"])
def test_account_pre_staging_failure_refunds(account_quota_client, monkeypatch, failure):
    client, binding = account_quota_client
    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", "1")

    def fail(*args, **kwargs):
        raise RuntimeError("staging failed")

    if failure == "mint":
        monkeypatch.setattr(guest_uploads, "new_account_upload_drawing_id", fail)
    elif failure == "collision":
        monkeypatch.setattr(guest_uploads, "read_marker", lambda *args: {"status": "ready"})
    elif failure == "marker":
        monkeypatch.setattr(guest_uploads, "write_marker", fail)
    else:
        monkeypatch.setattr(Path, "write_bytes", fail)
    if failure == "collision":
        response = _upload(client, headers={"Authorization": "Bearer verified"})
        assert response.status_code == 500
        assert response.json()["error"]["message"] == "could not mint a drawing id"
    else:
        with pytest.raises(RuntimeError, match="staging failed"):
            _upload(client, headers={"Authorization": "Bearer verified"})
    assert guest_uploads.check_and_count_account_upload(binding["workspace"]).accepted


def test_account_extraction_failure_keeps_charge(account_quota_client, monkeypatch):
    client, binding = account_quota_client
    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", "1")

    def fail(*args):
        raise RuntimeError("extract failed after staging")

    monkeypatch.setattr(guest_uploads, "start_extraction_thread", fail)
    with pytest.raises(RuntimeError, match="extract failed"):
        _upload(client, headers={"Authorization": "Bearer verified"})
    assert not guest_uploads.check_and_count_account_upload(binding["workspace"]).accepted


def test_account_store_error_fails_closed(account_quota_client, monkeypatch):
    client, _ = account_quota_client

    def fail(*args):
        raise RuntimeError("secret database details")

    monkeypatch.setattr(guest_uploads, "check_and_count_account_upload", fail)
    monkeypatch.setattr(guest_uploads, "new_account_upload_drawing_id",
                        lambda: pytest.fail("must not mint an id"))
    monkeypatch.setattr(guest_uploads, "write_marker", lambda *args: pytest.fail("must not write a marker"))
    monkeypatch.setattr(guest_uploads, "staged_path", lambda *args: pytest.fail("must not stage bytes"))
    response = _upload(client, headers={"Authorization": "Bearer verified"})
    assert response.status_code == 503
    assert response.json()["error"]["error_code"] == ErrorCode.INTERNAL
    assert response.json()["error"]["retryable"] is True
    assert response.json()["error"]["message"] == (
        "Studio could not check your daily drawing limit. Nothing was uploaded. Please try again.")
    assert "secret" not in response.text


def test_auth_off_and_guest_uploads_never_charge_account(client, monkeypatch, account_quota_memory):
    monkeypatch.setattr(guest_uploads, "check_and_count_account_upload",
                        lambda *args: pytest.fail("account quota called"))
    assert _upload(client, headers={"X-Tenant-Id": "demo-account"}).status_code == 202
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_GUEST_SECRET", "test-secret")
    assert _upload(client).status_code == 202


def test_account_last_slot_is_atomic(account_quota_memory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    monkeypatch.setenv("LEAF_ACCOUNT_UPLOADS_PER_WORKSPACE_PER_DAY", "1")
    barrier = Barrier(8)

    def charge(_):
        barrier.wait()
        return guest_uploads.check_and_count_account_upload("workspace")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(charge, range(8)))
    assert sum(result.accepted for result in results) == 1
    assert sum(result.scope == "workspace" for result in results) == 7
