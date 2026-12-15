"""HTTP canaries for access to another tenant's drawing."""
from __future__ import annotations

import hashlib
import json
from unittest.mock import Mock
from uuid import uuid4
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import write_loop  # noqa: E402
import dxf_intake  # noqa: E402
import project_drawing_editor as editor  # noqa: E402
import studio_trial  # noqa: E402
from routers import project_drawings  # noqa: E402
import store  # noqa: E402

MARKER = b"LEAF-CANARY-A-V2-0123456789abcdef"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "drawings"))
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    monkeypatch.setenv("LEAF_UPLOAD_STORE", "legacy")
    monkeypatch.setenv("LEAF_BLOB_STORE", "filesystem")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.delenv("APS_LIVE", raising=False)  # APS_LIVE off -> FilesystemBackend, no da/creds
    monkeypatch.delenv("LEAF_AUTH_LIVE", raising=False)  # legacy X-Tenant-Id header stub

    from routers import drawings as drawings_router  # noqa: PLC0415 (import after env is set)
    from envelopes import install_error_handlers  # noqa: PLC0415

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(drawings_router.router)
    return TestClient(app, raise_server_exceptions=False)


def _h(tenant: str) -> dict:
    return {"X-Tenant-Id": tenant}


def _owner_hashes(tmp_path):
    root = tmp_path / "drawings" / "tenants" / "tenant-a"
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


def _seed(tmp_path):
    backend = store.FilesystemBackend(str(tmp_path / "drawings"))
    store.ingest_drawing(backend, "tenant-a", str(write_loop.CACHED_INTAKE_PATH), drawing_id="canary-a")
    # _put_bytes_version stages bytes for store.put_drawing, which appends an
    # immutable version and advances head via store.save_manifest.
    version = write_loop._put_bytes_version(
        backend, "tenant-a", "canary-a",
        write_loop.DEMO_DWG_PATH.read_bytes() + b"\n" + MARKER,
        parent_version=1, meta={"tool": "cross-tenant-canary"})
    assert version == 2
    assert store.load_manifest(backend, "tenant-a", "canary-a")["head"] == 2
    hashes = _owner_hashes(tmp_path)
    assert hashes
    return hashes


def test_owner_sees_both_versions(client, tmp_path):
    _seed(tmp_path)
    response = client.get("/api/drawings/canary-a/versions", headers=_h("tenant-a"))
    assert response.status_code == 200
    body = response.json()
    assert [row["v"] for row in body["versions"]] == [1, 2]
    assert body["head"] == 2


def test_other_tenant_read_bootstraps_its_own_copy_known_behaviour(client, tmp_path):
    """P-183: an unlisted ID in another tenant no longer creates a demo copy."""
    _seed(tmp_path)
    before = _store_hashes(tmp_path)
    response = client.get("/api/drawings/canary-a/summary", headers=_h("tenant-b"))
    assert response.status_code == 404
    assert response.json()["error"]["error_code"] == "BAD_PARAMS"
    assert MARKER not in response.content and b"tenant-a" not in response.content
    assert not (tmp_path / "drawings" / "tenants" / "tenant-b" / "drawings" / "canary-a").exists()
    assert _store_hashes(tmp_path) == before


def _store_hashes(tmp_path):
    return {p.relative_to(tmp_path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in tmp_path.rglob("*") if p.is_file()}


def test_other_tenant_versions_never_lists_owner_version(client, tmp_path):
    _seed(tmp_path)
    before = _store_hashes(tmp_path)
    response = client.get("/api/drawings/canary-a/versions", headers=_h("tenant-b"))
    assert response.status_code == 404
    assert MARKER not in response.content, response.status_code
    assert b"tenant-a" not in response.content, response.status_code
    assert _store_hashes(tmp_path) == before


def test_other_tenant_summary_graph_mapping_intake_never_carry_marker(client, tmp_path):
    _seed(tmp_path)
    owner = client.get("/api/drawings/canary-a/intake", params={"version": 1},
                       headers=_h("tenant-a"))
    assert owner.status_code == 200
    owner_intake = owner.json()["intake"]
    entity_total = sum(len(owner_intake.get(key) or [])
                       for key in ("polylines", "inserts", "faces3d"))
    assert entity_total > 0
    before = _store_hashes(tmp_path)
    responses = {route: client.get(f"/api/drawings/canary-a/{route}",
                            params={"project_id": "canary-project"}, headers=_h("tenant-b"))
                 for route in ("summary", "graph", "mapping", "intake")}
    for response in responses.values():
        assert response.status_code == 404, response.text
        assert MARKER not in response.content, response.status_code
        assert b"tenant-a" not in response.content, response.status_code
    for route in ("graph", "mapping"):
        assert responses[route].status_code == 404
        assert responses[route].json()["error"]["message"] == f"drawing {route} unavailable"
    assert _store_hashes(tmp_path) == before


def test_other_tenant_dxf_never_carries_marker(client, tmp_path):
    _seed(tmp_path)
    before = _store_hashes(tmp_path)
    response = client.get("/api/drawings/canary-a/dxf", headers=_h("tenant-b"))
    assert response.status_code == 404
    assert MARKER not in response.content, response.status_code
    assert b"tenant-a" not in response.content, response.status_code
    assert _store_hashes(tmp_path) == before


def test_other_tenant_checkout_unknown_id_is_404_and_creates_nothing(client, tmp_path):
    owner_before = _seed(tmp_path)
    before = _store_hashes(tmp_path)
    response = client.post("/api/drawings/canary-a/checkout", headers=_h("tenant-b"))
    assert response.status_code == 404, response.text
    assert response.json()["error"]["error_code"] == "BAD_PARAMS"
    assert not response.json().get("checkout_capability")
    assert not (tmp_path / "drawings" / "tenants" / "tenant-b").exists()
    assert _store_hashes(tmp_path) == before
    assert _owner_hashes(tmp_path) == owner_before
    backend = store.FilesystemBackend(str(tmp_path / "drawings"))
    assert store.load_manifest(backend, "tenant-a", "canary-a")["head"] == 2


def _other_tenant_writes(client):
    return [client.post(f"/api/drawings/canary-a/{route}", headers=_h("tenant-b"))
            for route in ("undo", "redo", "checkout", "versions/1/restore")]


def test_other_tenant_writes_never_touch_owner_files(client, tmp_path):
    before = _seed(tmp_path)
    responses = _other_tenant_writes(client)
    statuses = [response.status_code for response in responses]
    assert statuses == [400, 400, 404, 400]
    assert _owner_hashes(tmp_path) == before, statuses
    response = client.get("/api/drawings/canary-a/versions", headers=_h("tenant-a"))
    assert response.json()["head"] == 2, statuses


def test_other_tenant_writes_create_files_only_under_own_prefix(client, tmp_path):
    owner_before = _seed(tmp_path)
    root = tmp_path / "drawings"
    before = {path.relative_to(root) for path in root.rglob("*") if path.is_file()}
    responses = _other_tenant_writes(client)
    after = {path.relative_to(root) for path in root.rglob("*") if path.is_file()}
    statuses = [response.status_code for response in responses]
    assert _owner_hashes(tmp_path) == owner_before, statuses
    assert after == before, statuses


def test_other_tenant_restore_of_owner_version_is_not_visible_to_owner(client, tmp_path):
    """No HTTP route serves raw head bytes; check via resolve_version and backend.get."""
    before = _seed(tmp_path)
    response = client.post("/api/drawings/canary-a/versions/1/restore", headers=_h("tenant-b"))
    assert _owner_hashes(tmp_path) == before, response.status_code
    owner = client.get("/api/drawings/canary-a/versions", headers=_h("tenant-a"))
    assert owner.json()["head"] == 2, response.status_code
    # get_dxf transforms the head into DXF; drawings.py has no raw-head-byte
    # GET route. Resolve the unchanged head through the store instead.
    backend = store.FilesystemBackend(str(tmp_path / "drawings"))
    version, key = store.resolve_version(backend, "tenant-a", "canary-a", "head")
    assert version == 2
    assert MARKER in backend.get(key)


def test_traversal_tenant_headers_never_200_and_create_nothing(client, tmp_path):
    _seed(tmp_path)
    for tenant in ("../tenant-a", "tenant-a/", "TENANT-A", "tenant-a%2f"):
        response = client.get("/api/drawings/canary-a/summary", headers=_h(tenant))
        assert response.status_code in {400, 404}
    tenants_root = tmp_path / "drawings" / "tenants"
    assert {path.name for path in tenants_root.iterdir() if path.is_dir()} == {"tenant-a"}


def test_artifact_seeded_for_owner_is_not_readable_by_other_tenant(client, tmp_path):
    import solar_artifacts

    _seed(tmp_path)
    backend = store.FilesystemBackend(str(tmp_path / "drawings"))
    # Import routes require a Solar graph, absent from the demo bootstrap.
    # ArtifactSink writes the metadata and blob read by drawings.get_artifact
    # through solar_artifacts.read_artifact, under the owner's drawing prefix.
    sink = solar_artifacts.ArtifactSink(
        backend, "tenant-a", "canary-a",
        {"project_id": "canary-project", "resolved_version": 2,
         "graph_sha256": hashlib.sha256(b"canary-graph-binding").hexdigest()},
        "cross-tenant-canary", hashlib.sha256(MARKER).hexdigest(), verify=False)
    prepared = sink.prepare(solar_artifacts.ArtifactOutput(
        {}, "text/csv", "canary.csv", b"marker\n" + MARKER + b"\n"))
    artifact_id = sink.finish(prepared)["artifact_id"]
    owner = client.get(f"/api/drawings/canary-a/artifacts/{artifact_id}", headers=_h("tenant-a"))
    assert owner.status_code == 200
    assert MARKER in owner.content
    response = client.get(f"/api/drawings/canary-a/artifacts/{artifact_id}", headers=_h("tenant-b"))
    assert response.status_code != 200
    assert MARKER not in response.content, response.status_code


# The sample export must use only the bound version and leave its source untouched.
@pytest.fixture
def sample(monkeypatch):
    graph = editor.project.graph_store()
    org, project, drawing, actor = (uuid4() for _ in range(4))
    blobs = {}
    backend = Mock(exists=blobs.__contains__, get=blobs.__getitem__,
                   put_if_absent_or_verify=blobs.__setitem__)
    monkeypatch.setattr(editor.project.write_loop, "upload_backend_for_tenant", lambda _: backend)
    monkeypatch.setattr(studio_trial, "_SAMPLE_BLOBS", None)
    cursor = Mock()
    studio_trial.publish_sample_drawing(
        cursor, sample_drawing_id="rooftop_demo", org_id=org, project_id=project,
        actor_binding_id=actor, drawing_id=drawing, request_id=uuid4(),
        created_by="project_sample", extra_proof={"source_kind": "project_sample"})
    # Use the publisher's version insert, including both content-addressed references.
    row = cursor.execute.call_args.args[1]
    version = graph.DrawingVersion(*row[:4], seq=1, oss_object=row[4], intake_ref=row[5],
                                   created_by=row[6], provenance=row[7].obj, idempotency_key=row[8])
    binding = graph.VersionBinding(org, project, drawing, version.version_id, uuid4(), False, version)
    resolve = Mock(return_value=binding)
    monkeypatch.setattr(graph, "resolve_version_binding", resolve)
    monkeypatch.setattr(editor.project, "_access", lambda *a, **kw: (org, actor))
    monkeypatch.setattr(project_drawings, "resolve_demo_actor", lambda _: None)
    return binding, blobs, resolve


def download_sample_dxf(binding):
    return project_drawings.project_editor_source_route(
        binding.project_id, binding.drawing_id, binding.input_version_id,
        tenant=str(binding.organization_id), x_org_id=None, x_project_id=None)


def test_export_verified_sample_dwg_as_dxf(sample):
    binding, blobs, resolve = sample
    original = blobs.copy()
    response = download_sample_dxf(binding)
    resolve.assert_called_once_with(binding.organization_id, binding.project_id,
                                    binding.input_version_id, drawing_id=binding.drawing_id)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/dxf"
    assert response.headers["x-leaf-source-sha256"] == hashlib.sha256(response.body).hexdigest()
    parsed = dxf_intake.parse_dxf_bytes(response.body, source_name="drawing.dxf")
    expected = json.loads(blobs[binding.version.intake_ref])
    assert parsed["polylines"] == [
        {**row, "dxfType": "LWPOLYLINE"} for row in expected["polylines"]
    ]
    assert len(parsed["polylines"]) == 2345

    # Inspect the saved top view, independent of the intake parser. AutoCAD
    # opens this drawing with palettes docked on both sides of the canvas.
    lines = response.body.decode().splitlines()
    pairs = list(zip(lines[::2], lines[1::2]))
    start = pairs.index(("2", "*Active")) + 1
    view = dict(pairs[start:pairs.index(("0", "ENDTAB"), start)])
    cx, cy, height = (float(view[code]) for code in ("12", "22", "40"))
    xs, ys, zs = zip(*(pt for poly in expected["polylines"] for pt in poly["pts"]))
    for field, bound in (("$EXTMIN", min), ("$EXTMAX", max)):
        i = pairs.index(("9", field)) + 1
        assert [float(v) for _, v in pairs[i:i+3]] == [bound(xs), bound(ys), bound(zs)]
    for coords, center in ((xs, cx), (ys, cy)):
        assert min(coords) > center - height / 2
        assert max(coords) < center + height / 2
    assert height < 1.25 * max(max(xs) - min(xs), max(ys) - min(ys))
    assert blobs == original

    # The source path used for editing and restoring still refuses binary DWG.
    with pytest.raises(editor.EditorError, match="PROJECT_EDITOR_DXF_INVALID"):
        editor.read_dxf(str(binding.organization_id), binding.project_id, binding.drawing_id,
                        binding.input_version_id)


def test_authored_write_migrates_legacy_polyline_intake():
    from project_blank_drawing import build_blank_dxf
    from project_drawing_write import splice_authored

    raw = build_blank_dxf()
    row = {"layer": "0", "closed": False, "pts": [[0, 0, 0], [1, 2, 0]],
           "handle": None, "xdata": None}
    source = splice_authored(raw, dxf_intake.parse_dxf_bytes(raw), {"added": [row]})
    legacy = dxf_intake.parse_dxf_bytes(source)
    original = legacy["polylines"][0].copy()
    del legacy["polylines"][0]["dxfType"]
    result = splice_authored(source, legacy, {"added": [row]})
    kept, added = dxf_intake.parse_dxf_bytes(result)["polylines"]
    assert kept == original
    assert added["handle"] != kept["handle"]
    assert added == {**row, "handle": added["handle"], "dxfType": "LWPOLYLINE"}


def test_no_sample_conversion_for_unmarked_source(sample):
    binding, _, _ = sample
    binding.version.provenance.pop("source_kind")
    response = download_sample_dxf(binding)
    assert response.status_code == 422
    assert json.loads(response.body)["error"]["reason_code"] == "PROJECT_EDITOR_DXF_INVALID"


def test_sample_export_still_verifies_original_source(sample):
    binding, blobs, _ = sample
    blobs[binding.version.oss_object] += b"tampered"
    response = download_sample_dxf(binding)
    assert response.status_code == 409
    assert json.loads(response.body)["error"]["reason_code"] == "PROJECT_EDITOR_SOURCE_INVALID"


def test_r2018_embedded_mtext_blocks_attribs_tables_colors_extents():
    fixture = Path(__file__).parent / "fixtures" / "mtext_embedded_r2018.dxf"
    intake = dxf_intake.parse_dxf_bytes(fixture.read_bytes(), source_name="mtext_embedded_r2018.dxf")

    by_handle = {row["handle"]: row for row in intake["texts"]}
    inv1 = by_handle["135C4"]
    assert inv1["pt"] == pytest.approx([13377.541, 10540.273], abs=1e-3)
    assert inv1["height"] == pytest.approx(6.5, abs=1e-3)
    assert inv1["rot"] == pytest.approx(90.0, abs=1e-3)
    assert inv1["width"] == pytest.approx(120.0, abs=1e-3)
    assert inv1["attach"] == 1
    assert "INV 1" in inv1["text"] and "\u00b0" in inv1["text"] and "^I" not in inv1["text"]

    aligned = by_handle["20001"]
    assert aligned["pt"] == pytest.approx([500.0, 600.0], abs=1e-3)
    assert aligned["height"] == pytest.approx(8.0, abs=1e-3)
    assert aligned["rot"] == pytest.approx(45.0, abs=1e-3)
    assert aligned["text"] == "ALIGNED\u00b15\u00d8"

    blk = intake["blocks"]["BIG_BLOCK"]
    assert len(blk["children"]) <= 60
    assert {"MTEXT", "SOLID", "LWPOLYLINE"} <= {c["kind"] for c in blk.get("extra_children", [])}
    mtext_child = next(c for c in blk["extra_children"] if c["kind"] == "MTEXT")
    assert mtext_child["pt"] == pytest.approx([5.0, 5.0], abs=1e-3)
    assert mtext_child["text"] == "BLK LABEL\u00b0"

    assert intake["inserts"][0]["attribs"][0]["tag"] == "INV_ID"
    assert intake["inserts"][0]["attribs"][0]["text"] == "INV-A1"
    assert intake["tables"][0]["block"] == "*T51"
    assert intake["layer_colors"]["E-SOLAR-TEXT"] == {"aci": 3, "rgb": [0, 0, 255]}
    assert "0" not in intake["layer_colors"]
    assert intake["extents"] == {"min": [0.0, 0.0, 0.0], "max": [20000.0, 15000.0, 0.0]}
    assert intake["insunits"] == 1
    assert intake["xrefs_unresolved"] == [{"name": "XREF_TITLE", "path": ".\\xrefs\\TITBLK_24X36.dwg"}]


def test_intake_to_dxf_round_trip_with_extra_children_and_text_height():
    from intake_dxf import intake_to_dxf

    minimal = {
        "dwg": "min.dxf",
        "layers": ["0"],
        "polylines": [],
        "texts": [
            {"kind": "TEXT", "layer": "0", "pt": [10.0, 20.0], "text": "PLAIN", "handle": "A1"},
            {"kind": "MTEXT", "layer": "0", "pt": [30.0, 40.0], "text": "SCALED", "height": 6.5, "rot": 90.0, "handle": "A2"},
        ],
        "blocks": {
            "B1": {
                "base": [0.0, 0.0, 0.0],
                "count": 2,
                "complete": False,
                "children": [
                    {"kind": "LINE", "layer": "0", "pts": [[0.0, 0.0, 0.0], [10.0, 0.0, 0.0]]},
                    {"kind": "OTHER", "type": "SOLID", "layer": ""},
                ],
                "extra_children": [
                    {"kind": "SOLID", "layer": "0", "pts": [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 1.0, 0.0]]},
                ],
            }
        },
    }
    dxf_out = intake_to_dxf(minimal)
    raw = dxf_out.encode("utf-8") if isinstance(dxf_out, str) else dxf_out
    by_text = {t["text"]: t for t in dxf_intake.parse_dxf_bytes(raw, source_name="min.dxf")["texts"]}
    assert "height" not in by_text["PLAIN"] and "rot" not in by_text["PLAIN"]
    assert by_text["SCALED"]["height"] == pytest.approx(6.5, abs=1e-3)
    assert by_text["SCALED"]["rot"] == pytest.approx(90.0, abs=1e-3)


def test_ce_es1_real_dxf_fidelity():
    import math
    import os

    dxf_env = os.environ.get("LEAF_CE_ES1_DXF")
    if not dxf_env or not Path(dxf_env).is_file():
        return
    dxf_path = Path(dxf_env)
    intake = dxf_intake.parse_dxf_bytes(dxf_path.read_bytes(), source_name=dxf_path.name)
    texts = intake.get("texts", [])
    assert len(texts) >= 2084
    assert len([t for t in texts if math.hypot(t["pt"][0], t["pt"][1]) <= 1.01]) == 0
    inv1 = next(t for t in texts if t["handle"].upper() == "135C4")
    assert inv1["pt"][0] == pytest.approx(13377.541, abs=1e-2)
    assert inv1["pt"][1] == pytest.approx(10540.273, abs=1e-2)
    assert inv1["height"] == pytest.approx(6.5, abs=1e-2)
    z2 = intake["blocks"]["Z2"]
    assert len([c for c in z2["children"] if c["kind"] != "OTHER"]) + len(z2.get("extra_children", [])) >= 7000
    assert len(intake.get("hatches", [])) + intake.get("hatches_skipped", 0) == 2006
    assert len(json.dumps(intake, separators=(",", ":")).encode("utf-8")) < 8_388_608


def test_drawing_profile_and_inspect_bounds():
    import os
    import drawing_profile

    synthetic = {
        "insunits": 1,
        "extents": {"min": [0.0, 0.0, 0.0], "max": [1000.0, 500.0, 0.0]},
        "polylines": [{"layer": "ROOF", "pts": [[0, 0], [100, 0]], "closed": False, "handle": "P1"}],
        "texts": [
            {"kind": "MTEXT", "layer": "E-TEXT", "pt": [10, 20], "text": f"INV {k}", "height": 6.5, "handle": f"T{k}"}
            for k in range(1, 10)
        ],
        "blocks": {
            "LG_340w_10deg": {
                "base": [0, 0, 0],
                "count": 1,
                "children": [
                    {"kind": "LWPOLYLINE", "layer": "0", "pts": [[0, 0], [77.17, 0], [77.17, 39.37], [0, 39.37]], "closed": True}
                ],
            }
        },
        "inserts": [
            {
                "name": "LG_340w_10deg",
                "layer": "PV",
                "x": 100,
                "y": 100,
                "handle": "I1",
                "attribs": [{"tag": "MOD_ID", "text": "M-1", "layer": "PV", "pt": [100, 100]}],
            }
        ],
        "tables": [{"handle": "TB1", "layer": "0", "block": "*T51", "pt": [0, 0, 0], "rows": 4, "cols": 3}],
    }
    profile = drawing_profile.build_profile(synthetic)
    assert len(json.dumps(profile, separators=(",", ":")).encode("utf-8")) <= 1500
    assert profile["units"] == "Inches"
    assert profile["blocks"][0]["sz"] == [77.17, 39.37]
    assert profile["blocks"][0]["tags"] == ["MOD_ID"]

    facts = drawing_profile.format_drawing_facts(profile)
    assert "Drawing facts:" in facts and "Inches" in facts and "LG_340w_10deg" in facts

    res = drawing_profile.inspect_intake(synthetic, op="texts", q="INV")
    assert res["total_matches"] == 9
    assert len(json.dumps(res, separators=(",", ":")).encode("utf-8")) < 8000
    assert "INV 1" in {item["text"] for item in res["items"]}

    ce_path = os.environ.get("LEAF_CE_ES1_INTAKE")
    if ce_path and Path(ce_path).is_file():
        ce_intake = json.loads(Path(ce_path).read_text(encoding="utf-8"))
        ce_prof = drawing_profile.build_profile(ce_intake)
        assert len(json.dumps(ce_prof, separators=(",", ":")).encode("utf-8")) <= 1500
        assert ce_prof["units"] == "Inches"
        inv_res = drawing_profile.inspect_intake(ce_intake, op="texts", q="INV")
        assert inv_res["total_matches"] >= 9
        assert len(json.dumps(inv_res, separators=(",", ":")).encode("utf-8")) < 8000


def test_dxf_intake_linetypes_bg_mask_multiline_and_libredwg_attrib():
    import dxf_intake

    dxf = "\n".join([
        "0", "SECTION", "2", "HEADER",
        "9", "$LTSCALE", "40", "2.5",
        "0", "ENDSEC",
        "0", "SECTION", "2", "TABLES",
        "0", "TABLE", "2", "LTYPE",
        "0", "LTYPE", "2", "CENTER", "73", "4", "40", "2.0",
        "49", "1.25", "49", "-0.25", "49", "0.25", "49", "-0.25",
        "0", "LTYPE", "2", "DASHED", "73", "0", "40", "0.0",
        "0", "ENDTAB",
        "0", "TABLE", "2", "LAYER",
        "0", "LAYER", "2", "B-SET BACK", "62", "30", "6", "DASHED", "370", "30",
        "0", "LAYER", "2", "B-OBSTRUCT", "62", "32", "6", "CENTER",
        "0", "ENDTAB",
        "0", "ENDSEC",
        "0", "SECTION", "2", "BLOCKS",
        "0", "BLOCK", "2", "REV", "10", "0", "20", "0", "30", "0",
        "0", "ENDBLK",
        "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES",
        "0", "MTEXT", "5", "M1", "8", "0",
        "10", "100.0", "20", "200.0", "30", "0.0",
        "40", "6.5", "41", "33.0", "71", "3",
        "90", "3", "45", "1.5",
        "1", r"INV 7\PS1-P17",
        "0", "INSERT", "5", "I1", "8", "0", "2", "REV", "66", "1",
        "10", "50.0", "20", "60.0", "30", "0.0",
        "0", "ATTRIB", "5", "A1", "8", "0",
        "10", "50.0", "20", "60.0", "30", "0.0",
        "40", "18.0", "1", "3", "100", "AcDbAttribute", "2", "REV", "70", "0",
        "100", "AcDbXrecord", "280", "0", "70", "1",
        "0", "SEQEND", "5", "S1", "8", "0",
        "0", "ENDSEC",
        "0", "EOF",
    ]).encode("utf-8")

    parsed = dxf_intake.parse_dxf_bytes(dxf)
    assert parsed["ltscale"] == 2.5
    assert parsed["linetypes"]["CENTER"] == [1.25, -0.25, 0.25, -0.25]
    assert parsed["linetypes"]["DASHED"] == [0.5, -0.25]
    assert parsed["layer_linetypes"] == {"B-SET BACK": "DASHED", "B-OBSTRUCT": "CENTER"}
    assert parsed["layer_lineweights"] == {"B-SET BACK": 30}

    mt = parsed["texts"][0]
    assert mt["text"] == "INV 7 S1-P17"
    assert mt["lines"] == ["INV 7", "S1-P17"]
    assert mt["bg_mask"] is True
    assert mt["bg_offset"] == 1.5

    attr = parsed["inserts"][0]["attribs"][0]
    assert attr["tag"] == "REV" and attr["text"] == "3"
    assert not attr.get("invisible")


def test_aps_dxfout_activity_spec_and_guest_vs_auth_routing(monkeypatch, tmp_path):
    import sys as _sys
    from pathlib import Path as _Path
    da_dir = str(_Path(__file__).resolve().parents[2] / "da")
    if da_dir not in _sys.path:
        _sys.path.insert(0, da_dir)
    import client as da_client
    import broker
    import deps
    import dwg_convert
    import guest_uploads

    spec = da_client.dxfout_activity_spec()
    assert spec["id"] == da_client.DXFOUT_ACTIVITY
    assert spec["parameters"]["HostDwg"]["localName"] == "input.dwg"
    assert spec["parameters"]["Result"]["localName"] == "output.dxf"
    assert "DXFOUT" in spec["settings"]["script"]["value"]
    assert "2018" in spec["settings"]["script"]["value"]

    monkeypatch.setattr(deps, "APS_LIVE", True)
    monkeypatch.setattr(dwg_convert, "available", lambda: True)
    monkeypatch.delenv("LEAF_GUEST_DWG_EXTRACT", raising=False)
    monkeypatch.delenv("LEAF_AUTH_DWG_EXTRACT", raising=False)

    # Permanent invariant: unauthenticated guest uploads NEVER route to paid APS.
    assert guest_uploads._resolved_dwg_engine({}, tenant_id="guest-abcdef123456") == "local"
    # Authenticated Studio uploads default to AutoCAD-native aps_dxfout.
    assert guest_uploads._resolved_dwg_engine({}, tenant_id="org-auth-1234") == "aps_dxfout"

    monkeypatch.setenv("LEAF_AUTH_DWG_EXTRACT", "local")
    assert guest_uploads._resolved_dwg_engine({}, tenant_id="org-auth-1234") == "local"

    # Broker format="dxf" parses DXFOUT bytes through shared dxf_intake and stamps provenance.
    sample_dxf = b"0\nSECTION\n2\nENTITIES\n0\nLINE\n5\nL1\n8\n0\n10\n0\n20\n0\n11\n10\n21\n0\n0\nENDSEC\n0\nEOF\n"
    class _FakeDA:
        def dwg_to_dxf(self, path, *, tenant_id=None):
            return sample_dxf
    req = broker.BrokerExtractRequest(tenant_id="org-auth-1234", dwg="d1", upload=True, format="dxf")
    intake = broker._run_da_extract(_FakeDA(), tmp_path / "roof.dwg", req)
    assert intake["convert_engine"] == "aps_dxfout"
    assert intake["degraded"] is False
    assert len(intake["polylines"]) == 1


_APS_DXF_SAMPLE = b"0\nSECTION\n2\nENTITIES\n0\nLINE\n5\nL1\n8\n0\n10\n0\n20\n0\n11\n10\n21\n0\n0\nENDSEC\n0\nEOF\n"


def _import_da_client():
    da_dir = str(Path(__file__).resolve().parents[2] / "da")
    if da_dir not in sys.path:
        sys.path.insert(0, da_dir)
    import client as da_client
    return da_client


class _BytesDA:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def dwg_to_dxf(self, path, *, tenant_id=None):
        return self.payload


def test_da_extract_aps_dxfout_parses_in_caged_child_from_a_file(monkeypatch, tmp_path):
    # Invariant: the APS-credentialed broker never parses DXFOUT bytes in-process.
    import broker
    import dxf_extract_child

    monkeypatch.delenv("LEAF_DWG_CONVERT_REQUIRE_CAGE", raising=False)
    monkeypatch.delenv("LEAF_EXTRACT_INTAKE_MAX_BYTES", raising=False)

    def _in_process_parse(*_a, **_k):
        raise AssertionError("broker parsed DXFOUT bytes in-process")

    monkeypatch.setattr(dxf_intake, "parse_dxf_bytes", _in_process_parse)
    real_parse_file = dxf_extract_child.parse_file
    seen = []

    def _spy(path, **kwargs):
        seen.append((path, Path(path).read_bytes(), kwargs))
        return real_parse_file(path, **kwargs)

    monkeypatch.setattr(dxf_extract_child, "parse_file", _spy)
    req = broker.BrokerExtractRequest(tenant_id="org-auth-1234", dwg="d1", upload=True, format="dxf")
    intake = broker._run_da_extract(_BytesDA(_APS_DXF_SAMPLE), tmp_path / "roof.dwg", req)

    assert intake["convert_engine"] == "aps_dxfout"
    assert intake["degraded"] is False
    assert len(intake["polylines"]) == 1
    assert len(seen) == 1
    path, content, kwargs = seen[0]
    assert isinstance(path, Path) and content == _APS_DXF_SAMPLE
    assert kwargs == {"source_name": "roof.dwg", "include_model_entity_counts": True}
    assert not Path(path).exists()  # scratch directory removed after the parse


def test_da_extract_aps_dxfout_intake_is_bounded(monkeypatch, tmp_path):
    import broker
    import dxf_extract_child

    monkeypatch.delenv("LEAF_DWG_CONVERT_REQUIRE_CAGE", raising=False)
    monkeypatch.setenv("LEAF_EXTRACT_INTAKE_MAX_BYTES", "16")
    req = broker.BrokerExtractRequest(tenant_id="org-auth-1234", dwg="d1", upload=True, format="dxf")
    with pytest.raises(dxf_extract_child.ParseLimitError) as info:
        broker._run_da_extract(_BytesDA(_APS_DXF_SAMPLE), tmp_path / "roof.dwg", req)
    assert info.value.error_code == "BAD_PARAMS"


def _fake_dwg_to_dxf_network(monkeypatch, da_client, *, download, delete_fails=False):
    deleted = []
    monkeypatch.setattr(da_client, "activity_qualified", lambda name: f"owner.{name}+prod")
    monkeypatch.setattr(da_client, "upload_object", lambda local, key, *a, **k: key)
    monkeypatch.setattr(da_client, "signed_download_url", lambda key, *a, **k: "https://in.invalid/x")
    monkeypatch.setattr(da_client, "signed_upload_url", lambda key, *a, **k: ("up-key", "https://out.invalid/x"))
    monkeypatch.setattr(da_client, "submit_workitem", lambda *a, **k: {"id": "wi-1", "status": "success"})
    monkeypatch.setattr(da_client, "finalize_upload", lambda key, up_key: {})
    monkeypatch.setattr(da_client, "download_object", download)

    def _delete(key):
        deleted.append(key)
        if delete_fails:
            raise RuntimeError("delete failed")

    monkeypatch.setattr(da_client, "delete_object", _delete)
    return deleted


def test_dwg_to_dxf_deletes_aps_scratch_objects_on_success_and_failure(monkeypatch, tmp_path):
    da_client = _import_da_client()
    monkeypatch.delenv("LEAF_DXF_OUT_MAX_BYTES", raising=False)
    caps = []

    def _ok(key, max_bytes=None):
        caps.append((key, max_bytes))
        return b"DXF"

    deleted = _fake_dwg_to_dxf_network(monkeypatch, da_client, download=_ok)
    assert da_client.dwg_to_dxf(str(tmp_path / "roof.dwg")) == b"DXF"
    assert len(deleted) == 2
    in_key, out_key = deleted
    assert in_key.startswith("in/") and in_key.endswith("_roof.dwg")
    assert out_key.startswith("out/") and out_key.endswith("_roof.dwg.dxf")
    assert caps == [(out_key, da_client._DXF_OUT_MAX_BYTES)]

    def _boom(key, max_bytes=None):
        raise ValueError(f"object exceeds {max_bytes} bytes")

    deleted = _fake_dwg_to_dxf_network(monkeypatch, da_client, download=_boom)
    with pytest.raises(ValueError, match="object exceeds"):
        da_client.dwg_to_dxf(str(tmp_path / "roof.dwg"))
    assert len(deleted) == 2

    # A failing delete never masks the original error, nor the returned bytes.
    deleted = _fake_dwg_to_dxf_network(monkeypatch, da_client, download=_boom, delete_fails=True)
    with pytest.raises(ValueError, match="object exceeds"):
        da_client.dwg_to_dxf(str(tmp_path / "roof.dwg"))
    assert len(deleted) == 2
    deleted = _fake_dwg_to_dxf_network(monkeypatch, da_client, download=_ok, delete_fails=True)
    assert da_client.dwg_to_dxf(str(tmp_path / "roof.dwg")) == b"DXF"
    assert len(deleted) == 2


def test_download_object_max_bytes_fails_closed_without_overbuffering(monkeypatch):
    da_client = _import_da_client()
    chunk = da_client._DOWNLOAD_CHUNK_BYTES
    cap = 10
    pulled = []

    class _Signed:
        def raise_for_status(self):
            return None

        def json(self):
            return {"url": "https://s3.invalid/obj"}

    class _Stream:
        headers = {}
        closed = False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            assert chunk_size == chunk
            for _ in range(1000):
                pulled.append(8)
                yield b"x" * 8

        def close(self):
            _Stream.closed = True

        @property
        def content(self):
            raise AssertionError("bounded download buffered the whole body")

    def _get(url, **kwargs):
        if url.endswith("/signeds3download"):
            return _Signed()
        assert kwargs.get("stream") is True
        return _Stream()

    monkeypatch.setattr(da_client, "_auth_headers", lambda: {})
    monkeypatch.setattr(da_client, "bucket_key", lambda: "bucket")
    monkeypatch.setattr(da_client.requests, "get", _get)
    with pytest.raises(ValueError, match=f"object exceeds {cap} bytes"):
        da_client.download_object("out/k.dxf", max_bytes=cap)
    assert sum(pulled) <= cap + chunk
    assert len(pulled) == 2  # stopped at the first chunk past the cap
    assert _Stream.closed is True

    # A declared Content-Length over the cap is refused before any body read.
    pulled.clear()
    _Stream.closed = False
    _Stream.headers = {"Content-Length": str(cap + 1)}
    with pytest.raises(ValueError, match="object exceeds"):
        da_client.download_object("out/k.dxf", max_bytes=cap)
    assert pulled == []
    assert _Stream.closed is True


def test_dxf_intake_tessellates_ellipse_spline_and_2d_solid():
    import dxf_intake

    dxf = "\n".join([
        "0", "SECTION", "2", "ENTITIES",
        # Full ELLIPSE centered at (10, 20) with major (5, 0) and ratio 0.5
        "0", "ELLIPSE", "5", "E1", "8", "CURVES",
        "10", "10.0", "20", "20.0", "30", "0.0",
        "11", "5.0", "21", "0.0", "31", "0.0",
        "40", "0.5", "41", "0.0", "42", "6.283185307179586",
        # Quadratic B-spline (degree 2, 3 control points, 6 clamped knots)
        "0", "SPLINE", "5", "SP1", "8", "CURVES",
        "70", "0", "71", "2",
        "40", "0.0", "40", "0.0", "40", "0.0", "40", "1.0", "40", "1.0", "40", "1.0",
        "10", "0.0", "20", "0.0", "30", "0.0",
        "10", "5.0", "20", "10.0", "30", "0.0",
        "10", "10.0", "20", "0.0", "30", "0.0",
        # 2D SOLID quad in DXF bow-tie order (0,0)-(10,0)-(0,5)-(10,5) -> perimeter (0,0)-(10,0)-(10,5)-(0,5)
        "0", "SOLID", "5", "SO1", "8", "FILLS",
        "10", "0.0", "20", "0.0",
        "11", "10.0", "21", "0.0",
        "12", "0.0", "22", "5.0",
        "13", "10.0", "23", "5.0",
        "0", "ENDSEC",
        "0", "EOF",
    ]).encode("utf-8")

    parsed = dxf_intake.parse_dxf_bytes(dxf)
    by_handle = {p["handle"]: p for p in parsed["polylines"]}
    assert "E1" in by_handle and by_handle["E1"]["closed"] is True
    assert len(by_handle["E1"]["pts"]) >= 16
    assert "SP1" in by_handle and by_handle["SP1"]["closed"] is False
    assert by_handle["SP1"]["pts"][0] == [0.0, 0.0]
    assert by_handle["SP1"]["pts"][-1] == [10.0, 0.0]
    # Midpoint of quadratic Bezier (0,0)-(5,10)-(10,0) is (5, 5)
    mid_ys = [pt[1] for pt in by_handle["SP1"]["pts"]]
    assert max(mid_ys) > 4.5

    assert len(parsed["hatches"]) == 1
    assert parsed["hatches"][0]["handle"] == "SO1"
    assert parsed["hatches"][0]["loops"] == [[[0.0, 0.0], [10.0, 0.0], [10.0, 5.0], [0.0, 5.0]]]


def test_dxf_spline_degree_bomb_is_skipped_fast():
    from unittest.mock import patch

    def clamped_spline(degree):
        count = degree + 1
        return (
            "0\nSECTION\n2\nENTITIES\n0\nSPLINE\n70\n8\n"
            f"71\n{degree}\n72\n{2 * count}\n73\n{count}\n"
            + "40\n0\n" * count + "40\n1\n" * count
            + "".join(f"10\n{i}\n20\n{i % 2}\n" for i in range(count))
            + "0\nENDSEC\n0\nEOF\n"
        ).encode("ascii")

    raw = clamped_spline(500)
    # Reject quadratic work regardless of host speed.
    with patch.object(dxf_intake, "_de_boor", side_effect=AssertionError("Unbounded spline evaluation")):
        for options in ({}, {"include_measurement_evidence": True}):
            parsed = dxf_intake.parse_dxf_bytes(raw, source_name="bomb.dxf", **options)
            assert isinstance(parsed, dict)
            assert not parsed["polylines"] or len(parsed["polylines"][0]["pts"]) == 501
            if options:
                assert "spline_error" in parsed["splines"][0]

    cubic = dxf_intake.parse_dxf_bytes(clamped_spline(3), source_name="cubic.dxf")
    assert len(cubic["polylines"][0]["pts"]) > 4


def test_inspect_blocks_lists_unused_definitions():
    import drawing_profile

    intake = {
        "blocks": {"USED": {"count": 1}, "UNUSED": {"count": 3}},
        "inserts": [{"name": "USED"}],
    }
    result = drawing_profile.inspect_intake(intake, op="blocks")
    blocks = {item["name"]: item for item in result["items"]}
    assert blocks["USED"]["insert_count"] == 1
    assert blocks["UNUSED"]["child_count"] == 3
    assert blocks["UNUSED"]["insert_count"] == 0


def test_profile_preserves_authored_model_extents_with_paper_text():
    import drawing_profile

    intake = {
        "extents": {"min": [0, 0], "max": [100, 100]},
        "inserts": [{"name": "FRAME", "pt": [0, 0]}],
        "texts": [{"space": "paper", "text": "Sheet 1", "pt": [200, 200]}],
    }
    profile = drawing_profile.build_profile(intake)
    assert profile["extents"] == {"min": [0, 0], "max": [100, 100]}
