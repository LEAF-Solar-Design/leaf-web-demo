"""Authored project drawing.write producer: a tenant-repo tool commits one project version.

Two layers. The pure unit tests (splice_authored, authored_entry, the run-route
predicate and the out-of-process sandbox seam) need no database and run on any
host. The integration tests drive POST /api/run with X-Org-Id / X-Project-Id on
a private PostgreSQL project (the same fixtures as test_project_drawing_write.py)
and skip off a canonical or job-private PostgreSQL host.

Tenant catalog setup copies the environment of
test_authored_tenant_isolation.py::authored_view_lane (customization store
sqlite on a fresh path, R5/R6 rollout off) and the raw ``registry.json`` tenant
repo of test_wave4.py (``$LEAF_TENANTS_DIR/<tenant>/registry.json``).

Readback scope: the AutoCAD LEAFPLATFORM Pull (web/src/leafPlatform/drawingSync.js)
reads the legacy per-tenant drawing store (/api/drawings/{drawingStoreId}/versions
and /versions/{v}/plan), which canonical project publications do not write. These
tests therefore prove canonical readback only, through
GET /api/projects/{project}/drawings/{drawing}/versions/{version}/dxf.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import deps
import dxf_intake
import entitlements
import mutation_plan
import product_capability_availability as capability_catalog
import project_drawing_write as producer
import solar_project_admission
import tool_loader
from envelopes import install_error_handlers
from routers import jobs as route
from routers import project_drawings
from test_lab_corpus_executor import private_pg  # noqa: F401  job-private PG16 supply
from test_project_drawing_editor import checkout, db, lane, store, versions  # noqa: F401

import logging  # noqa: E402
import re  # noqa: E402
import write_loop  # noqa: E402  (appends da/ to sys.path for the legacy store)
import store as drawing_store  # noqa: E402  da/store.py; `store` above is leaf_platform.store
from routers import drawings as drawings_router  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _record(path, name):
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data["tools"] if isinstance(data, dict) else data
    return deepcopy(next(row for row in rows if row.get("name") == name))


DELETE = _record(ROOT / "server" / "write_tools.json", "delete-marked-panel")
AUTHORED = {"name": "lot-area-colors", "version": "1.0.0", "kind": "script",
            "entry": "tools/lot-area-colors/tool.py", "capabilities": ["drawing.write"],
            "params": {"type": "object", "properties": {"aci": {"type": "integer"}},
                       "additionalProperties": True},
            "description": "Colour lot outlines"}
SHIFT = {**AUTHORED, "name": "lot-shift", "entry": "tools/lot-shift/tool.py",
         "description": "Shift one lot outline"}
OUTSIDE = {**AUTHORED, "name": "lot-area-outside", "entry": "builtins/delete_marked_panel.py"}
FOREIGN = {**AUTHORED, "name": "lot-area-colors-foreign", "entry": "tools/lot-area-colors-foreign/tool.py"}
SOLAR_NAME = sorted(capability_catalog.SOLAR_CAPABILITIES)[0]

LOT_BODY = '''import os


def run(intake, params):
    handles = [row["handle"] for row in intake.get("polylines") or [] if row.get("layer") == "Panels"]
    aci = params.get("aci", 1)
    return ({"mutations": {"set_color": [{"handle": h, "aci": aci} for h in handles]},
             "counts": {"Panels": len(handles)}, "pid": os.getpid()}, None)
'''
SHIFT_BODY = '''def run(intake, params):
    handles = [row["handle"] for row in intake.get("polylines") or [] if row.get("layer") == "Panels"]
    return ({"mutations": {"transforms": [{"handle": h, "dx": 5, "dy": 0} for h in handles[:1]]}}, None)
'''


def _groups(*pairs):
    return "".join(f"{code}\n{value}\n" for code, value in pairs).encode()


HEADER = b"9\n$ACADVER\n1\nAC1015\n9\n$HANDSEED\n5\n200\n9\n$INSUNITS\n70\n1\n"
PANELS_LAYER = b"0\nLAYER\n5\n10\n2\nPanels\n70\n0\n62\n3\n6\nCONTINUOUS\n"
NOTES_LAYER = b"0\nLAYER\n5\n11\n2\nNotes\n70\n0\n62\n1\n6\nDASHED\n"
SPLINE = _groups((0, "SPLINE"), (5, "C100"), (330, "1F"), (100, "AcDbEntity"), (8, "Notes"),
                 (100, "AcDbSpline"), (70, 8), (71, 3), (72, 8), (73, 4),
                 *[(40, k) for k in (0, 0, 0, 0, 1, 1, 1, 1)],
                 (10, 0), (20, 0), (30, 0), (10, 1), (20, 2), (30, 0), (10, 2), (20, 2), (30, 0),
                 (10, 3), (20, 0), (30, 0))
TEXT = _groups((0, "TEXT"), (5, "B100"), (8, "Notes"), (10, 0), (20, 650), (40, 8), (1, "Keep me"))
DEFAULT = {"aci": 256, "rgb": None, "linetype": "ByLayer", "lineweight": -1}


def _poly(handle, x, *style, layer="Panels"):
    return _groups((0, "LWPOLYLINE"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, layer), *style,
                   (100, "AcDbPolyline"), (90, 4), (70, 1), (10, x), (20, 0), (10, x + 40), (20, 0),
                   (10, x + 40), (20, 78), (10, x), (20, 78))


BLOCKS = (b"0\nTABLE\n2\nBLOCK_RECORD\n5\n1\n70\n1\n"
          b"0\nBLOCK_RECORD\n5\n1F\n330\n1\n100\nAcDbSymbolTableRecord\n100\nAcDbBlockTableRecord\n"
          b"2\n*Model_Space\n0\nENDTAB\n")


def _dxf(*panels, header=HEADER, layers=b"", tail=b"", blocks=b""):
    """HEADER with $HANDSEED, a LAYER table, three panels, a SPLINE and a TEXT."""
    panels = panels or (_poly("A100", 0), _poly("A101", 60, (62, 3), (420, 255)), _poly("A102", 120))
    return (b"0\nSECTION\n2\nHEADER\n" + header + b"0\nENDSEC\n"
            b"0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nLAYER\n5\n2\n70\n2\n" + PANELS_LAYER + NOTES_LAYER
            + layers + b"0\nENDTAB\n" + blocks + b"0\nENDSEC\n0\nSECTION\n2\nENTITIES\n" + b"".join(panels)
            + SPLINE + TEXT + tail + b"0\nENDSEC\n0\nEOF\n")


def _rich(aci=None):
    style = ((62, aci),) if aci is not None else ()
    return _dxf(_poly("A100", 0, *style), _poly("A101", 60, *style), _poly("A102", 120, *style))


def _intake(raw):
    return dxf_intake.parse_dxf_bytes(raw, source_name="source")


def _plan(raw, mutations):
    intake = _intake(raw)
    return intake, mutation_plan.validate_mutations(
        intake, mutations, allow_transforms=True, allow_xdata=True, reject_noop=True)


def _catalog_env(monkeypatch, tmp_path):
    # Copied from test_authored_tenant_isolation.py::authored_view_lane: no durable
    # pin, rollout off, so the raw tenant repo registry is the tenant tier.
    monkeypatch.setenv("LEAF_CUSTOMIZATION_DB", str(tmp_path / "catalog.db"))
    monkeypatch.setenv("LEAF_CUSTOMIZATION_STORE", "sqlite")
    monkeypatch.setenv("LEAF_TENANT_GIT_DIR", str(tmp_path / "bare"))
    monkeypatch.setenv("LEAF_EFFECTIVE_TENANTS_DIR", str(tmp_path / "effective"))
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "off")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R6_MODE", "off")
    monkeypatch.setenv("LEAF_TENANTS_DIR", str(tmp_path / "tenants"))
    monkeypatch.delenv("LEAF_TENANT_REPO", raising=False)
    for key in ("LEAF_TOOL_SANDBOX_PROVIDER", "LEAF_SANDBOX", "LEAF_RUNTIME_ENV",
                "LEAF_AUTHORED_EXECUTION"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path / "tenants"


def _install(base, tenant, tools, bodies):
    repo = base / tenant
    repo.mkdir(parents=True)
    (repo / "registry.json").write_text(json.dumps({"tools": tools}), encoding="utf-8")
    for entry, body in bodies.items():
        path = repo / entry
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return repo


# ---- A. pure unit tests -------------------------------------------------------------------

def test_splice_set_color_changes_only_group_62():
    raw = _dxf()
    intake, canonical = _plan(raw, {"set_color": [{"handle": "A100", "aci": 5},
                                                  {"handle": "A101", "aci": 5}]})
    out = producer.splice_authored(raw, intake, canonical)
    # Every other record, the header ($HANDSEED unchanged) and the tables are byte-identical;
    # A100 gains group 62, A101's 62 is replaced in place and its true colour 420 is dropped.
    assert out == _dxf(_poly("A100", 0, (62, 5)), _poly("A101", 60, (62, 5)), _poly("A102", 120))
    for unrelated in (HEADER, PANELS_LAYER + NOTES_LAYER, SPLINE, TEXT, _poly("A102", 120)):
        assert unrelated in out
    after = _intake(out)["properties"]
    assert after["A100"] == {**DEFAULT, "aci": 5}
    assert after["A101"] == {**DEFAULT, "aci": 5}
    assert "A102" not in after


def test_splice_set_linetype_and_lineweight():
    raw = _dxf()
    intake, canonical = _plan(raw, {"set_linetype": [{"handle": "A101", "name": "continuous"}],
                                    "set_lineweight": [{"handle": "A102", "weight": 25}]})
    out = producer.splice_authored(raw, intake, canonical)
    assert out == _dxf(_poly("A100", 0), _poly("A101", 60, (6, "Continuous"), (62, 3), (420, 255)),
                       _poly("A102", 120, (370, 25)))
    after = _intake(out)["properties"]
    assert after["A101"] == {"aci": 3, "rgb": [0, 0, 255], "linetype": "Continuous", "lineweight": -1}
    assert after["A102"] == {**DEFAULT, "lineweight": 25}


def test_splice_set_layer_existing_and_new_layer_registered_once():
    raw = _dxf()
    intake, canonical = _plan(raw, {"set_layer": [{"handle": "A100", "layer": "Notes"},
                                                  {"handle": "A101", "layer": "Lots"},
                                                  {"handle": "A102", "layer": "Lots"}]})
    out = producer.splice_authored(raw, intake, canonical)
    lots = b"0\nLAYER\n5\nC101\n2\nLots\n70\n0\n62\n3\n6\nCONTINUOUS\n"
    assert out == _dxf(_poly("A100", 0, layer="Notes"), _poly("A101", 60, (62, 3), (420, 255), layer="Lots"),
                       _poly("A102", 120, layer="Lots"), layers=lots,
                       header=HEADER.replace(b"5\n200\n", b"5\nC102\n"))
    assert out.count(b"\n2\nLots\n") == 1
    parsed = _intake(out)
    assert {row["handle"]: row["layer"] for row in parsed["polylines"]} == {
        "A100": "Notes", "A101": "Lots", "A102": "Lots"}
    assert "Lots" in parsed["layers"]


def test_splice_removes_one_lwpolyline_record():
    raw = _dxf()
    intake, canonical = _plan(raw, {"removed": ["A101"]})
    out = producer.splice_authored(raw, intake, canonical)
    assert out == _dxf(_poly("A100", 0), _poly("A102", 120))
    parsed = _intake(out)
    assert [row["handle"] for row in parsed["polylines"]] == ["A100", "A102"]
    assert "A101" not in (parsed.get("properties") or {})


ADD_LOT = {"added": [{"handle": "lot-1", "layer": "Panels", "closed": True,
                      "pts": [[0, 200], [40, 200], [40, 240]]}]}
FRESH_LOT = _groups((0, "LWPOLYLINE"), (5, "C101"), (330, "1F"), (100, "AcDbEntity"), (8, "Panels"),
                    (100, "AcDbPolyline"), (90, 3), (70, 1), (10, "0.0"), (20, "200.0"),
                    (10, "40.0"), (20, "200.0"), (10, "40.0"), (20, "240.0"))


def test_splice_adds_one_fresh_lwpolyline():
    raw = _dxf(blocks=BLOCKS)
    intake, canonical = _plan(raw, ADD_LOT)
    out = producer.splice_authored(raw, intake, canonical)
    assert out == _dxf(tail=FRESH_LOT, header=HEADER.replace(b"5\n200\n", b"5\nC102\n"), blocks=BLOCKS)
    parsed = _intake(out)
    assert parsed["polylines"][-1] == {"layer": "Panels", "closed": True, "xdata": None, "handle": "C101",
                                       "pts": [[0.0, 200.0, 0.0], [40.0, 200.0, 0.0], [40.0, 240.0, 0.0]]}
    assert parsed["polylines"][:-1] == intake["polylines"]


def test_splice_added_owner_is_the_model_space_block_record_not_a_reactor():
    # The first entity carries a reactor brace whose 330 comes first; the new record's
    # owner must still be the *Model_Space BLOCK_RECORD handle.
    reactor = _groups((0, "LWPOLYLINE"), (5, "A100"), (102, "{ACAD_REACTORS"), (330, "99"), (102, "}"),
                      (330, "1F"), (100, "AcDbEntity"), (8, "Panels"), (100, "AcDbPolyline"), (90, 4),
                      (70, 1), (10, 0), (20, 0), (10, 40), (20, 0), (10, 40), (20, 78), (10, 0), (20, 78))
    panels = (reactor, _poly("A101", 60, (62, 3), (420, 255)), _poly("A102", 120))
    raw = _dxf(*panels, blocks=BLOCKS)
    intake, canonical = _plan(raw, ADD_LOT)
    out = producer.splice_authored(raw, intake, canonical)
    assert out == _dxf(*panels, tail=FRESH_LOT, header=HEADER.replace(b"5\n200\n", b"5\nC102\n"),
                       blocks=BLOCKS)
    assert _intake(out)["polylines"][-1]["handle"] == "C101"


def test_splice_add_without_model_space_block_record_is_not_representable():
    raw = _dxf()
    intake, canonical = _plan(raw, ADD_LOT)
    with pytest.raises(producer.ProducerRefused) as refused:
        producer.splice_authored(raw, intake, canonical)
    assert (refused.value.code, refused.value.status) == ("PROJECT_WRITE_SOURCE_NOT_REPRESENTABLE", 409)


@pytest.mark.parametrize("raw,canonical,expected", [
    (_dxf(), {"transforms": [{"handle": "A100", "dx": 1.0, "dy": 0.0, "rotation_deg": 0.0}]},
     ("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422)),
    (_dxf(), {"set_points": [{"handle": "A100", "closed": True,
                              "pts": [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 1.0, 0.0]]}]},
     ("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422)),
    (_dxf(), {"block_defs": [{"name": "B", "base": [0.0, 0.0, 0.0], "members": ["A100"], "insert": 0}]},
     ("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422)),
    (_dxf(), {"added": [{"handle": "n1", "kind": "LINE", "layer": "Panels",
                         "pts": [[0.0, 0.0, 0.0], [1.0, 1.0, 0.0]]}]},
     ("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422)),
    (_dxf(), {"removed": ["B100"], "removed_kinds": {"B100": "TEXT"}},
     ("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422)),
    (_dxf(_poly("A100", 0, (62, 1), (62, 2)), _poly("A101", 60, (62, 3), (420, 255)), _poly("A102", 120)),
     {"set_color": [{"handle": "A100", "aci": 5}]},
     ("PROJECT_WRITE_SOURCE_NOT_REPRESENTABLE", 409)),
], ids=["transforms", "set_points", "block_defs", "added_line", "removed_text", "two_62_groups"])
def test_splice_refuses_unsupported_and_unrepresentable(raw, canonical, expected):
    intake = _intake(raw)
    with pytest.raises(producer.ProducerRefused) as refused:
        producer.splice_authored(raw, intake, canonical)
    assert (refused.value.code, refused.value.status) == expected


# An AutoCAD-exported (LEAFPLATFORM Publish) drawing: LAYER records carry an
# ACAD_XDICTIONARY brace, owner/subclass markers, a plot-style 390, a material 347
# and AcAecLayerStandard xdata; one template layer is frozen, the other is off and
# locked; every LWPOLYLINE carries an ACAD_REACTORS brace before its owner 330.
OVER, UNDER = "STRING-RUN-OVER-88FT", "STRING-RUN-UNDER-88FT"


def _acad_layer(handle, name, flags, aci, linetype, weight, xdict, *tail):
    return _groups((0, "LAYER"), (5, handle), (102, "{ACAD_XDICTIONARY"), (360, xdict), (102, "}"),
                   (330, "2"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
                   (2, name), (70, flags), (62, aci), (6, linetype), (370, weight), (390, "F"), *tail)


ACAD_LAYERS = (
    _groups((0, "TABLE"), (2, "LAYER"), (5, "2"), (330, "0"), (100, "AcDbSymbolTable"), (70, 3))
    + _acad_layer("10", "0", 0, 7, "Continuous", -3, "1A0")
    + _acad_layer("20", "PV-STRINGS", 1, 3, "Continuous", -3, "1A1", (347, "30"),
                  (1001, "AcAecLayerStandard"), (1000, "LEAF"), (1000, "PV strings"))
    + _acad_layer("21", "PV-STRINGS-ALT", 4, -5, "DASHED", 25, "1A2",
                  (1001, "AcAecLayerStandard"), (1000, "LEAF"), (1000, "PV strings alt")))
# The clones: no brace, no 360, no xdata; 70 = 0 (thawed, unlocked); 62 = |62| (on).
OVER_LAYER = _groups((0, "LAYER"), (5, "301"), (330, "2"), (100, "AcDbSymbolTableRecord"),
                     (100, "AcDbLayerTableRecord"), (2, OVER), (70, 0), (62, 3), (6, "Continuous"),
                     (370, -3), (390, "F"), (347, "30"))
UNDER_LAYER = _groups((0, "LAYER"), (5, "302"), (330, "2"), (100, "AcDbSymbolTableRecord"),
                      (100, "AcDbLayerTableRecord"), (2, UNDER), (70, 0), (62, 5), (6, "DASHED"),
                      (370, 25), (390, "F"))


def _acad_poly(handle, x, layer, *style):
    return _groups((0, "LWPOLYLINE"), (5, handle), (102, "{ACAD_REACTORS"), (330, "2B" + handle[-1]),
                   (102, "}"), (330, "1F"), (100, "AcDbEntity"), (8, layer), *style,
                   (100, "AcDbPolyline"), (90, 2), (70, 0), (43, "0.0"),
                   (10, x), (20, 0), (10, x + 100), (20, 0))


def _acad(*entities, seed="300", new_layers=b""):
    entities = entities or (_acad_poly("2A0", 0, "PV-STRINGS"), _acad_poly("2A1", 200, "PV-STRINGS-ALT"),
                            _acad_poly("2A2", 400, "PV-STRINGS-ALT"), _acad_poly("2A3", 600, "PV-STRINGS"),
                            _acad_poly("2A4", 800, "0"))
    header = _groups((9, "$ACADVER"), (1, "AC1015"), (9, "$HANDSEED"), (5, seed), (9, "$INSUNITS"), (70, 1))
    return (b"0\nSECTION\n2\nHEADER\n" + header + b"0\nENDSEC\n0\nSECTION\n2\nTABLES\n" + ACAD_LAYERS
            + new_layers + b"0\nENDTAB\n" + BLOCKS + b"0\nENDSEC\n0\nSECTION\n2\nENTITIES\n"
            + b"".join(entities) + b"0\nENDSEC\n0\nEOF\n")


# The string-run-test3 shape: exact {handle, layer} and {handle, aci} rows.
STRING_RUN = {"set_layer": [{"handle": "2A0", "layer": OVER}, {"handle": "2A1", "layer": OVER},
                            {"handle": "2A2", "layer": UNDER}, {"handle": "2A3", "layer": UNDER}],
              "set_color": [{"handle": "2A0", "aci": 1}, {"handle": "2A1", "aci": 1},
                            {"handle": "2A2", "aci": 3}, {"handle": "2A3", "aci": 3}]}
# 2A0 registers OVER from the frozen PV-STRINGS; 2A2 registers UNDER from the off PV-STRINGS-ALT.
ACAD_SPLICED = _acad(_acad_poly("2A0", 0, OVER, (62, 1)), _acad_poly("2A1", 200, OVER, (62, 1)),
                     _acad_poly("2A2", 400, UNDER, (62, 3)), _acad_poly("2A3", 600, UNDER, (62, 3)),
                     _acad_poly("2A4", 800, "0"), seed="303", new_layers=OVER_LAYER + UNDER_LAYER)


def test_splice_registers_new_layers_from_autocad_layer_records_without_braces_or_xdata():
    raw = _acad()
    intake, canonical = _plan(raw, STRING_RUN)
    assert intake["hidden_layers"] == ["PV-STRINGS", "PV-STRINGS-ALT"]
    out = producer.splice_authored(raw, intake, canonical)
    # Byte-identical everywhere except the four relayered records, the two new LAYER
    # records before the LAYER ENDTAB and $HANDSEED.
    assert out == ACAD_SPLICED
    for unrelated in (ACAD_LAYERS, BLOCKS, _acad_poly("2A4", 800, "0")):
        assert unrelated in out
    pairs, _eol = producer._pairs(out)
    new_records = {}
    for a, b in producer._records(pairs, producer._section(pairs, "TABLES")):
        names = [p.value for p in pairs[a:b] if p.code == 2]
        if pairs[a].value == "LAYER" and names and names[0] in (OVER, UNDER):
            assert names[0] not in new_records
            new_records[names[0]] = pairs[a:b]
    assert set(new_records) == {OVER, UNDER}
    for record in new_records.values():
        assert not any(p.code == 102 or p.code >= 1000 for p in record)
        assert [p.value for p in record if p.code == 70] == ["0"]
        assert all(int(p.value) >= 0 for p in record if p.code == 62)
        assert sum(p.code == 5 for p in record) == 1
    assert out.count(b"\n2\n" + OVER.encode() + b"\n") == 1
    assert out.count(b"\n2\n" + UNDER.encode() + b"\n") == 1
    parsed = _intake(out)
    assert {row["handle"]: row["layer"] for row in parsed["polylines"]} == {
        "2A0": OVER, "2A1": OVER, "2A2": UNDER, "2A3": UNDER, "2A4": "0"}
    assert {OVER, UNDER} <= set(parsed["layers"])
    assert parsed["hidden_layers"] == ["PV-STRINGS", "PV-STRINGS-ALT"]
    assert {h: parsed["properties"][h]["aci"] for h in ("2A0", "2A1", "2A2", "2A3")} == {
        "2A0": 1, "2A1": 1, "2A2": 3, "2A3": 3}
    assert "2A4" not in parsed["properties"]


@pytest.fixture
def tenant_repo(tmp_path, monkeypatch):
    base = _catalog_env(monkeypatch, tmp_path)
    tenant, other = str(uuid4()), str(uuid4())
    repo = _install(base, tenant, [AUTHORED], {AUTHORED["entry"]: LOT_BODY})
    _install(base, other, [], {})
    return SimpleNamespace(base=base, tenant=tenant, other=other, repo=repo)


def test_authored_entry_eligible_for_its_own_tenant_repo_body(tenant_repo):
    local = producer.authored_entry(AUTHORED, tenant_repo.tenant, deps.TOOL_SOURCE_TENANT_REPO)
    assert local is not None
    assert Path(local).resolve() == (tenant_repo.repo / AUTHORED["entry"]).resolve()
    assert producer.authored_source(AUTHORED, tenant_repo.tenant) == deps.TOOL_SOURCE_TENANT_REPO
    assert producer.authored_source({**AUTHORED, "version": "9.9.9"}, tenant_repo.tenant) is None


@pytest.mark.parametrize("changes,source,tenant", [
    ({}, deps.TOOL_SOURCE_AUTHORED, "tenant"),
    ({}, None, "tenant"),
    ({"name": "delete-marked-panel"}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({"capabilities": ["drawing.write", "drawing.read"]}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({"kind": "appbundle"}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({"canonical_only": True}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({"solar": {}}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({"graph_input": {}}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({"name": SOLAR_NAME}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({"entry": "builtins/delete_marked_panel.py"}, deps.TOOL_SOURCE_TENANT_REPO, "tenant"),
    ({}, deps.TOOL_SOURCE_TENANT_REPO, "other"),
], ids=["source-authored", "source-none", "builtin-name", "read-and-write", "appbundle",
        "canonical-only", "solar-key", "graph-input", "solar-name", "entry-outside-repo",
        "other-tenant-repo"])
def test_authored_entry_refuses_ineligible_shapes(tenant_repo, changes, source, tenant):
    tool = {**AUTHORED, **changes}
    assert producer.authored_entry(tool, getattr(tenant_repo, tenant), source) is None


def test_project_write_predicate_without_tenant_is_builtin_only(tenant_repo):
    assert route._is_project_write_tool(AUTHORED) is False
    assert route._is_project_write_tool(DELETE) is True
    assert route._is_project_write_tool(AUTHORED, tenant_repo.tenant, deps.TOOL_SOURCE_TENANT_REPO) is True
    assert route._is_project_write_tool(AUTHORED, tenant_repo.tenant, deps.TOOL_SOURCE_AUTHORED) is False
    assert producer.producer_entry(AUTHORED) is None


def _sandbox_spy(monkeypatch):
    """Wrap the subprocess source sandbox; record (source, filename) of every call."""
    real, calls = tool_loader._run_source_in_sandbox, []

    def spy(source, filename, *args, **kwargs):
        calls.append((source, filename))
        return real(source, filename, *args, **kwargs)
    monkeypatch.setattr(tool_loader, "_run_source_in_sandbox", spy)
    return calls


@pytest.mark.parametrize("env", [
    {"LEAF_RUNTIME_ENV": "production"},
    {"LEAF_RUNTIME_ENV": "production", "LEAF_AUTHORED_EXECUTION": "1", "LEAF_SANDBOX": "e2b"},
    {"LEAF_RUNTIME_ENV": "production", "LEAF_AUTHORED_EXECUTION": "1", "LEAF_SANDBOX": "e2b-microvm"},
], ids=["production-flag-unset", "production-flag-on-subprocess", "production-microvm-not-e2b-provider"])
def test_production_refuses_authored_run_without_e2b_microvm(tenant_repo, monkeypatch, env):
    local = producer.authored_entry(AUTHORED, tenant_repo.tenant, deps.TOOL_SOURCE_TENANT_REPO)
    assert local is not None
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    calls = _sandbox_spy(monkeypatch)
    microvm = []
    monkeypatch.setattr(tool_loader, "_run_source_in_sandbox_e2b",
                        lambda *args, **kwargs: microvm.append(args) or ("infra_error", "spy"))
    with pytest.raises(producer.ProducerRefused) as refused:
        producer._run_authored(AUTHORED, local, _intake(_dxf()), {"aci": 4}, tenant_repo.tenant)
    assert (refused.value.code, refused.value.status) == ("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    assert calls == [] and microvm == []


@pytest.mark.parametrize("env", [
    {"LEAF_AUTHORED_EXECUTION": "0"},
    {"LEAF_RUNTIME_ENV": "production"},
], ids=["flag-off", "production-default-off"])
def test_authored_entry_none_when_authored_execution_disabled(tenant_repo, monkeypatch, env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert producer.authored_entry(AUTHORED, tenant_repo.tenant, deps.TOOL_SOURCE_TENANT_REPO) is None
    assert route._is_project_write_tool(AUTHORED, tenant_repo.tenant, deps.TOOL_SOURCE_TENANT_REPO) is False


def test_authored_entry_refuses_the_legacy_shared_single_repo(tenant_repo, monkeypatch):
    # Legacy single-repo mode: LEAF_TENANT_REPO alone serves every tenant, so it is not
    # tenant-specific and never hosts an authored project producer.
    monkeypatch.delenv("LEAF_TENANTS_DIR", raising=False)
    monkeypatch.setenv("LEAF_TENANT_REPO", str(tenant_repo.repo))
    assert tool_loader._tenant_repo_root(tenant_repo.other) is not None
    assert producer.authored_entry(AUTHORED, tenant_repo.other, deps.TOOL_SOURCE_TENANT_REPO) is None
    assert producer.authored_entry(AUTHORED, "shared", deps.TOOL_SOURCE_TENANT_REPO) is None


def test_authored_body_runs_only_out_of_process(tenant_repo, monkeypatch):
    def in_process(*_args, **_kwargs):
        raise AssertionError("authored code must never load in the server process")
    monkeypatch.setattr(tool_loader, "_load_module", in_process)
    monkeypatch.setattr(tool_loader, "run_tool_dynamic", in_process)
    calls = _sandbox_spy(monkeypatch)
    local = producer.authored_entry(AUTHORED, tenant_repo.tenant, deps.TOOL_SOURCE_TENANT_REPO)
    result, overlay, provenance, tier, executed = producer._run_authored(
        AUTHORED, local, _intake(_dxf()), {"aci": 4}, tenant_repo.tenant)
    assert calls == [(LOT_BODY, Path(local).name)]
    assert executed == hashlib.sha256(LOT_BODY.encode("utf-8")).hexdigest()
    assert (overlay, provenance, tier) == (None, None, "subprocess")
    assert isinstance(result["pid"], int) and result["pid"] != os.getpid()
    assert result["mutations"] == {"set_color": [{"handle": h, "aci": 4} for h in ("A100", "A101", "A102")]}
    body = os.path.realpath(str(local))
    assert not any(os.path.realpath(getattr(module, "__file__", None) or os.devnull) == body
                   for module in list(sys.modules.values()))


# ---- B. PostgreSQL integration through POST /api/run ---------------------------------------

@pytest.fixture
def authored(lane, monkeypatch, tmp_path):
    granted = entitlements.entitlements_for
    monkeypatch.setattr(entitlements, "entitlements_for", lambda *args, **kwargs: {
        **granted(*args, **kwargs), "run_read": True, "run_write": True})
    monkeypatch.setattr(deps, "backedge_run_identity", lambda tenant, *_: tenant)
    base = _catalog_env(monkeypatch, tmp_path)
    _install(base, str(lane.tenant), [AUTHORED, SHIFT, OUTSIDE],
             {AUTHORED["entry"]: LOT_BODY, SHIFT["entry"]: SHIFT_BODY})
    other = str(uuid4())
    _install(base, other, [FOREIGN], {FOREIGN["entry"]: LOT_BODY})
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(route.router)
    app.include_router(project_drawings.router)
    app.dependency_overrides[deps.require_tenant] = lambda: lane.tenant
    app.dependency_overrides[deps.require_active_tenant] = lambda: lane.tenant
    with TestClient(app) as http:
        def post(tool=AUTHORED, *, version=None, params=None, key=None, cap=None, digest=None,
                 client=None):
            if digest is None:
                digest = deps.catalog_tool_digest(deps.find_tool(tool["name"], str(lane.tenant)))
            body = {"tool": tool["name"], "params": params or {},
                    "dwg": str(version or lane.parent.version_id), "catalog_digest": digest}
            headers = {"X-Org-Id": str(lane.org), "X-Project-Id": str(lane.project),
                       "Idempotency-Key": key or str(uuid4())}
            if cap is not None:
                headers["X-Checkout-Capability"] = cap
            return (client or http).post("/api/run", json=body, headers=headers)
        yield SimpleNamespace(post=post, app=app, other=other, monkeypatch=monkeypatch)


def _parent(lane, raw, cap):
    saved = lane.http.post(lane.base + f"/versions/{lane.parent.version_id}/editor", content=raw,
                           headers={"Content-Type": "application/dxf", "Idempotency-Key": str(uuid4()),
                                    "X-Checkout-Capability": cap})
    assert saved.status_code == 200, saved.text
    return saved.json()["drawing_version"]


def test_eligible_authored_tool_commits_one_spliced_version(lane, authored):
    cap = checkout(lane)
    parent = _parent(lane, _rich(), cap)
    response = authored.post(version=parent["version_id"], params={"aci": 5}, cap=cap)
    assert response.status_code == 200, response.text
    body = response.json()
    child = body["version"]
    assert child["seq"] == parent["seq"] + 1 and len(versions(lane)) == 3
    assert body["producer"]["source_mutation"] == "authored-splice"
    assert body["producer"]["authored"] is True
    assert body["producer"]["sandbox_tier"] == "subprocess"
    assert body["result"]["counts"] == {"Panels": 3}
    out = lane.http.get(lane.base + f"/versions/{child['version_id']}/dxf").content
    # Header, tables, SPLINE and TEXT byte-identical; each panel changed only by group 62.
    assert out == _rich(5)
    assert out.replace(b"62\n5\n", b"") == _rich()


def test_other_tenants_authored_tool_does_not_publish(lane, authored):
    cap = checkout(lane)
    foreign = deps.find_tool(FOREIGN["name"], authored.other)
    assert foreign is not None and deps.find_tool(FOREIGN["name"], str(lane.tenant)) is None
    response = authored.post(FOREIGN, params={"aci": 5}, cap=cap,
                             digest=deps.catalog_tool_digest(foreign))
    assert 400 <= response.status_code < 500, response.text
    assert len(versions(lane)) == 1


def test_viewer_role_does_not_publish(lane, authored):
    cap = checkout(lane)
    subject = "auth0|project-viewer-" + uuid4().hex
    viewer = store.create_identity_binding(lane.org, "auth0", subject, role="read_only")
    with db.cursor() as cur:
        cur.execute("INSERT INTO project_member_bindings "
                    "(membership_id,org_id,project_id,binding_id,role,invited_by_binding_id) "
                    "VALUES (%s,%s,%s,%s,'read_only',%s)",
                    (uuid4(), lane.org, lane.project, viewer.binding_id, lane.actor))
    context = deps.TenantContext(str(lane.org), org_id=str(lane.org), subject=subject,
                                 authority_resolved=True)
    authored.app.dependency_overrides[deps.require_tenant] = lambda: context
    calls = _sandbox_spy(authored.monkeypatch)
    response = authored.post(params={"aci": 5}, cap=cap)
    assert response.status_code == 403, response.text
    assert len(versions(lane)) == 1
    assert calls == []


def test_missing_checkout_does_not_publish(lane, authored):
    calls = _sandbox_spy(authored.monkeypatch)
    response = authored.post(params={"aci": 5})
    assert response.status_code == 409, response.text
    assert "CHECKOUT_REQUIRED" in response.text
    assert len(versions(lane)) == 1
    assert calls == []


def test_stale_catalog_digest_does_not_publish(lane, authored):
    row = deps.find_tool(AUTHORED["name"], str(lane.tenant))
    response = authored.post(params={"aci": 5}, cap=checkout(lane),
                             digest=deps.catalog_tool_digest({**row, "version": "9.9.9"}))
    assert response.status_code == 409, response.text
    assert ("catalog tool changed or confirmation digest is missing; refresh tools and confirm again"
            in response.text)
    assert len(versions(lane)) == 1


def test_replay_returns_one_version_and_changed_params_conflict(lane, authored):
    cap, key = checkout(lane), str(uuid4())
    first = authored.post(params={"aci": 5}, key=key, cap=cap)
    assert first.status_code == 200, first.text
    replay = authored.post(params={"aci": 5}, key=key, cap=cap)
    assert replay.status_code == 200, replay.text
    assert replay.json()["version"] == first.json()["version"]
    assert len(versions(lane)) == 2
    changed = authored.post(params={"aci": 6}, key=key, cap=cap)
    assert changed.status_code == 409, changed.text
    assert len(versions(lane)) == 2


def test_transforms_are_unsupported_and_do_not_publish(lane, authored):
    response = authored.post(SHIFT, cap=checkout(lane))
    assert response.status_code == 422, response.text
    assert response.json()["reason_code"] == "PROJECT_WRITE_MUTATION_UNSUPPORTED"
    assert len(versions(lane)) == 1


def test_availability_and_ineligible_shape(lane, authored):
    rows = {tool["name"]: (tool, source)
            for tool, source in deps.effective_tools_with_provenance(str(lane.tenant))}

    def availability(name):
        tool, source = rows[name]
        return solar_project_admission.project_drawing_tool_availability(
            tool, lane.tenant, read_tool=route._is_project_read_tool(tool), exact_version=True,
            write_tool=route._is_project_write_tool(tool, lane.tenant, source))

    eligible = availability(AUTHORED["name"])
    assert rows[AUTHORED["name"]][1] == deps.TOOL_SOURCE_TENANT_REPO
    assert eligible["engine_ready"] is True and eligible["project_write"] is True
    ineligible = availability(OUTSIDE["name"])
    assert ineligible["engine_ready"] is False
    assert ineligible["refusal_reasons"] == ["project_adapter_unavailable"]
    with TestClient(authored.app, raise_server_exceptions=False) as client:
        response = authored.post(OUTSIDE, params={"aci": 5}, cap=checkout(lane), client=client)
    assert response.status_code != 200 or "producer" not in response.json(), response.text
    assert len(versions(lane)) == 1


def test_created_version_reads_back_byte_exact(lane, authored):
    cap = checkout(lane)
    parent = _parent(lane, _rich(), cap)
    response = authored.post(version=parent["version_id"], params={"aci": 7}, cap=cap)
    assert response.status_code == 200, response.text
    child = response.json()["version"]["version_id"]
    got = lane.http.get(f"/api/projects/{lane.project}/drawings/{lane.drawing}/versions/{child}/dxf")
    assert got.status_code == 200, got.text
    assert got.content == _rich(7)
    assert hashlib.sha256(got.content).hexdigest() == response.json()["producer"]["output_source_sha256"]


# ---- C. legacy drawing store: a mock-written authored run is pullable by AutoCAD -------------
# The LEAFPLATFORM Pull (web/src/leafPlatform/drawingSync.js pull()) reads
# GET /api/drawings/{id}/versions (web/src/api.js getDrawingVersions) for the head, then
# GET /api/drawings/{id}/versions/{v}/plan, and needs a 64-hex result_sha256 beside the plan.

PULL_DRAWING = "authored-pull"
COLOR_TWO = {"mutations": {"set_color": [{"handle": "A100", "aci": 5}, {"handle": "A101", "aci": 5}]}}


@pytest.fixture
def legacy_pull(tenant_repo, monkeypatch):
    """One tenant's legacy drawing store (in memory) with routers.drawings mounted on it."""
    monkeypatch.delenv("LEAF_DRAWING_STORE", raising=False)
    monkeypatch.delenv("APS_LIVE", raising=False)
    tenant = tenant_repo.tenant
    backend = drawing_store.InMemoryBackend()
    monkeypatch.setattr(write_loop, "backend_for_tenant", lambda *_args, **_kwargs: backend)

    def seed(raw, *, sidecar):
        """v1 = the parsed intake of `raw`; with `sidecar`, `raw` is v1's bound edited DXF."""
        payload = json.dumps(_intake(raw), separators=(",", ":")).encode("utf-8")
        backend.put(drawing_store.drawing_version_key(tenant, PULL_DRAWING, 1), payload)
        backend.put(drawing_store.manifest_key(tenant, PULL_DRAWING), json.dumps({
            "schema": 1, "tenant_id": tenant, "drawing_id": PULL_DRAWING,
            "head": 1, "latest": 1,
            "versions": [{"v": 1, "parent": None, "created": "now", "bytes": len(payload),
                          "sha256": hashlib.sha256(payload).hexdigest(),
                          "workitem_id": None, "tool": None, "note": None}],
            "checkout": None,
        }).encode())
        if sidecar:
            write_loop.publish_edited_source(backend, tenant, PULL_DRAWING, 1, raw, payload)

    def run(tool, result, *, dry_run=False):
        params = {"drawing_id": PULL_DRAWING, **({"dry_run": True} if dry_run else {})}
        return write_loop.run_write_mock(
            tool, params, tenant, backend=backend, t0=0.0,
            run_tool_dynamic_fn=lambda *_args, **_kwargs: {"ok": True, "result": deepcopy(result)})

    def manifest():
        return drawing_store.load_manifest(backend, tenant, PULL_DRAWING)

    def stored(version):
        """(plan exists, edited sidecar exists) at `version`."""
        return (backend.exists(drawing_store.version_plan_key(tenant, PULL_DRAWING, version)),
                backend.exists(write_loop.edited_source_key(tenant, PULL_DRAWING, version)))

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(drawings_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    with TestClient(app, raise_server_exceptions=False) as http:
        yield SimpleNamespace(tenant=tenant, backend=backend, seed=seed, run=run, http=http,
                              manifest=manifest, stored=stored)


def _assert_untouched(legacy):
    m = legacy.manifest()
    assert (m["head"], m["latest"], [e["v"] for e in m["versions"]]) == (1, 1, [1])
    assert legacy.stored(2) == (False, False)


def test_legacy_mock_authored_run_stores_a_pullable_plan_and_sidecar(legacy_pull):
    assert tool_loader._declares_local_python(AUTHORED)
    assert tool_loader.is_trusted_builtin_tool(AUTHORED, legacy_pull.tenant) is False
    base = _rich()
    legacy_pull.seed(base, sidecar=True)
    env, status = legacy_pull.run(AUTHORED, COLOR_TWO)
    assert status == 200, env
    assert env["result"]["new_version"] == {"drawing_id": PULL_DRAWING, "version": 2, "parent": 1}
    entry = next(e for e in legacy_pull.manifest()["versions"] if e["v"] == 2)
    assert re.fullmatch(r"[0-9a-f]{64}", entry["plan_sha256"])
    assert legacy_pull.stored(2) == (True, True)

    plan = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions/2/plan")
    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert body["plan_sha256"] == entry["plan_sha256"] and body["parent_version"] == 1
    lines = body["plan_text"].splitlines()
    # set_color is a contract v3 property op (mutation_plan.V3_SET_OPS), so emit_plan
    # yields grammar 3. pull() with the plugin's default planGrammarMax 2 stops with
    # plugin_grammar_too_old; a plugin advertising planGrammarMax >= 3 applies it.
    assert lines[0] == "LEAF_MUTATION_PLAN|3" and body["plan_grammar"] == 3
    assert lines[1] == "BASE_SHA256|" + hashlib.sha256(base).hexdigest()

    sidecar = legacy_pull.backend.get(write_loop.edited_source_key(legacy_pull.tenant, PULL_DRAWING, 2))
    assert re.fullmatch(r"[0-9a-f]{64}", body["result_sha256"])
    assert body["result_sha256"] == hashlib.sha256(sidecar).hexdigest()
    # Byte-faithful splice: only the two targeted records gain group 62 = 5.
    assert sidecar == _dxf(_poly("A100", 0, (62, 5)), _poly("A101", 60, (62, 5)), _poly("A102", 120))
    assert sidecar.replace(b"62\n5\n", b"") == base
    v, dxf, source = write_loop.read_dxf(legacy_pull.backend, legacy_pull.tenant, PULL_DRAWING, 2)
    assert (v, dxf, source) == (2, sidecar, "edited-sidecar")

    versions_view = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions")
    assert versions_view.status_code == 200, versions_view.text
    assert versions_view.json()["head"] == 2


def test_legacy_mock_authored_dry_run_stores_nothing(legacy_pull):
    legacy_pull.seed(_rich(), sidecar=True)
    env, status = legacy_pull.run(AUTHORED, COLOR_TWO, dry_run=True)
    assert status == 200, env
    assert env["result"]["dry_run"] is True and "new_version" not in env["result"]
    _assert_untouched(legacy_pull)


def test_legacy_mock_authored_refused_run_stores_nothing(legacy_pull):
    legacy_pull.seed(_rich(), sidecar=True)
    env, status = legacy_pull.run(AUTHORED, {"mutations": {"set_color": [{"handle": "FFFF", "aci": 5}]}})
    assert status != 200 and env["ok"] is False, env
    _assert_untouched(legacy_pull)


def test_legacy_mock_authored_on_synthesized_head_writes_without_a_plan(legacy_pull, caplog):
    legacy_pull.seed(_rich(), sidecar=False)
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, COLOR_TWO)
    assert status == 200, env
    assert env["result"]["new_version"] == {"drawing_id": PULL_DRAWING, "version": 2, "parent": 1}
    assert "authored_pull_bundle_skipped reason=no_base_digest" in caplog.text
    assert [r.levelno for r in caplog.records
            if "authored_pull_bundle_skipped" in r.getMessage()] == [logging.WARNING]
    entry = next(e for e in legacy_pull.manifest()["versions"] if e["v"] == 2)
    assert "plan_sha256" not in entry
    assert legacy_pull.stored(2) == (False, False)
    plan = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions/2/plan")
    assert plan.status_code == 404, plan.text
    assert plan.json()["error"]["error_code"] == "no_plan"


def test_legacy_mock_authored_sidecar_publish_failure_drops_the_plan_with_a_warning(
        legacy_pull, caplog, monkeypatch):
    # G12 audit: the one branch that dropped a built bundle without a log line.
    legacy_pull.seed(_acad(), sidecar=True)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(write_loop, "publish_edited_source", boom)
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, {"mutations": STRING_RUN})
    assert status == 200, env
    skipped = [r for r in caplog.records if "authored_pull_bundle_skipped" in r.getMessage()]
    assert [r.levelno for r in skipped] == [logging.WARNING]
    assert skipped[0].getMessage() == (
        "authored_pull_bundle_skipped reason=sidecar_publish_failed version=2 error=OSError")
    assert "disk full" not in caplog.text
    entry = next(e for e in legacy_pull.manifest()["versions"] if e["v"] == 2)
    assert "plan_sha256" not in entry
    plan = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions/2/plan")
    assert plan.status_code == 404, plan.text


def test_legacy_mock_authored_run_on_autocad_published_head_stores_a_pullable_plan(legacy_pull, caplog):
    # G9: the head is an AutoCAD LEAFPLATFORM Publish (an edited sidecar exported by
    # AutoCAD) and the tool moves strings onto two NEW layers plus recolours them.
    base = _acad()
    legacy_pull.seed(base, sidecar=True)
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, {"mutations": STRING_RUN})
    assert status == 200, env
    assert env["result"]["new_version"] == {"drawing_id": PULL_DRAWING, "version": 2, "parent": 1}
    assert "authored_pull_bundle_skipped" not in caplog.text
    assert [r.levelno for r in caplog.records
            if r.getMessage() == "authored_pull_bundle_attached"] == [logging.INFO]
    entry = next(e for e in legacy_pull.manifest()["versions"] if e["v"] == 2)
    assert re.fullmatch(r"[0-9a-f]{64}", entry["plan_sha256"])
    assert legacy_pull.stored(2) == (True, True)

    plan = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions/2/plan")
    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert body["plan_sha256"] == entry["plan_sha256"] and body["parent_version"] == 1
    assert body["plan_text"].splitlines()[1] == "BASE_SHA256|" + hashlib.sha256(base).hexdigest()
    sidecar = legacy_pull.backend.get(write_loop.edited_source_key(legacy_pull.tenant, PULL_DRAWING, 2))
    assert re.fullmatch(r"[0-9a-f]{64}", body["result_sha256"])
    assert body["result_sha256"] == hashlib.sha256(sidecar).hexdigest()
    assert sidecar == ACAD_SPLICED


def test_legacy_mock_authored_splice_refusal_logs_code_and_detail_at_warning(legacy_pull, caplog):
    # Two 62 groups in the target's common region cannot be edited faithfully: the
    # write still commits (no plan) and the WARNING names the refusal code and detail.
    legacy_pull.seed(_dxf(_poly("A100", 0, (62, 1), (62, 2)), _poly("A101", 60, (62, 3), (420, 255)),
                          _poly("A102", 120)), sidecar=True)
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, {"mutations": {"set_color": [{"handle": "A100", "aci": 5}]}})
    assert status == 200, env
    assert env["result"]["new_version"] == {"drawing_id": PULL_DRAWING, "version": 2, "parent": 1}
    skipped = [r for r in caplog.records if "authored_pull_bundle_skipped" in r.getMessage()]
    assert [(r.levelno, r.getMessage()) for r in skipped] == [(
        logging.WARNING,
        "authored_pull_bundle_skipped reason=splice_refused "
        "code=PROJECT_WRITE_SOURCE_NOT_REPRESENTABLE detail=region_duplicate_style_group")]
    assert "authored_pull_bundle_attached" not in caplog.text
    assert legacy_pull.stored(2) == (False, False)


def test_legacy_mock_builtin_write_stores_no_plan(legacy_pull):
    local = tool_loader.resolve_local_file(DELETE, legacy_pull.tenant)
    assert local is not None
    builtin_root = os.path.normpath(os.path.realpath(tool_loader.BUILTIN_DIR))
    assert os.path.normpath(os.path.realpath(local)).startswith(builtin_root + os.sep)
    legacy_pull.seed(_rich(), sidecar=True)
    env, status = legacy_pull.run(DELETE, COLOR_TWO)
    assert status == 200, env
    entry = next(e for e in legacy_pull.manifest()["versions"] if e["v"] == 2)
    assert "plan_sha256" not in entry
    assert legacy_pull.stored(2) == (False, False)
    plan = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions/2/plan")
    assert plan.status_code == 404 and plan.json()["error"]["error_code"] == "no_plan", plan.text


# ---- D. G11: a Branch drawing's LEAF-tagged entities stay in step with leaf_records ---------
# Branch puts 1001 LEAF* xdata on its panels/strings/runs, so dxf_intake builds a
# leaf_records row (handle, type, layer, regapps, attribs) for each one and reads the
# OBJECTS LEAF-PROPERTIES XRECORD chunks. A planned set_layer moves that row's layer and a
# planned removal drops it; nothing else in leaf_records may change.

BRANCH_APPIDS = _groups(
    (0, "TABLE"), (2, "APPID"), (5, "9"), (330, "0"), (100, "AcDbSymbolTable"), (70, 2),
    (0, "APPID"), (5, "12"), (330, "9"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
    (2, "LEAF-STRING"), (70, 0),
    (0, "APPID"), (5, "13"), (330, "9"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
    (2, "LEAF-PANEL"), (70, 0),
    (0, "ENDTAB"))
BRANCH_OBJECTS = _groups(
    (0, "SECTION"), (2, "OBJECTS"),
    (0, "DICTIONARY"), (5, "C"), (330, "0"), (100, "AcDbDictionary"), (281, 1),
    (3, "ACAD_GROUP"), (350, "D"), (3, "LEAF-PROPERTIES"), (350, "3B0"),
    (0, "DICTIONARY"), (5, "D"), (330, "C"), (100, "AcDbDictionary"), (281, 1),
    (0, "XRECORD"), (5, "3B0"), (330, "C"), (100, "AcDbXrecord"), (280, 1),
    (90, 2), (300, "alpha"), (300, "beta"),
    (0, "ENDSEC"))


def _leaf_poly(handle, x, layer, *style, regapp="LEAF-STRING", tag="S1"):
    """A Branch LWPOLYLINE: no reactor brace, LEAF xdata after the vertices."""
    return _groups((0, "LWPOLYLINE"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, layer), *style,
                   (100, "AcDbPolyline"), (90, 2), (70, 0), (10, x), (20, 0), (10, x + 100), (20, 0),
                   (1001, regapp), (1000, tag), (1070, 3))


PLAIN_POLY = _groups((0, "LWPOLYLINE"), (5, "3A4"), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
                     (100, "AcDbPolyline"), (90, 2), (70, 0), (10, 800), (20, 0), (10, 900), (20, 0))
UNTARGETED_LEAF = _leaf_poly("3A2", 400, "PV-STRINGS", regapp="LEAF-PANEL", tag="P7")
REMOVABLE_LEAF = _leaf_poly("3A3", 600, "0", tag="S3")


def _branch(*entities, seed="400", new_layers=b""):
    entities = entities or (_leaf_poly("3A0", 0, "PV-STRINGS"), _leaf_poly("3A1", 200, "PV-STRINGS-ALT"),
                            UNTARGETED_LEAF, REMOVABLE_LEAF, PLAIN_POLY)
    header = _groups((9, "$ACADVER"), (1, "AC1015"), (9, "$HANDSEED"), (5, seed), (9, "$INSUNITS"), (70, 1))
    return (b"0\nSECTION\n2\nHEADER\n" + header + b"0\nENDSEC\n0\nSECTION\n2\nTABLES\n" + ACAD_LAYERS
            + new_layers + b"0\nENDTAB\n" + BRANCH_APPIDS + BLOCKS + b"0\nENDSEC\n0\nSECTION\n2\nENTITIES\n"
            + b"".join(entities) + b"0\nENDSEC\n" + BRANCH_OBJECTS + b"0\nEOF\n")


BRANCH_RUN = {"set_layer": [{"handle": "3A0", "layer": OVER}, {"handle": "3A1", "layer": UNDER}],
              "set_color": [{"handle": "3A0", "aci": 1}, {"handle": "3A1", "aci": 3}]}


def test_splice_relayers_leaf_tagged_entities_and_keeps_leaf_records_in_step():
    raw = _branch()
    intake, canonical = _plan(raw, BRANCH_RUN)
    before = intake["leaf_records"]
    assert [row["handle"] for row in before["entities"]] == ["3A0", "3A1", "3A2", "3A3"]
    assert before["objects"] == {"LEAF-PROPERTIES": ["alpha", "beta"]}
    out = producer.splice_authored(raw, intake, canonical)
    parsed = _intake(out)
    expected = deepcopy(before)
    for row in expected["entities"]:
        row["layer"] = {"3A0": OVER, "3A1": UNDER}.get(row["handle"], row["layer"])
    assert parsed["leaf_records"] == expected
    # Only the two targeted records changed (layer + colour); the untargeted LEAF entity,
    # the plain entity, the APPID table, the source LAYER records and OBJECTS are byte-identical.
    assert _leaf_poly("3A0", 0, OVER, (62, 1)) in out
    assert _leaf_poly("3A1", 200, UNDER, (62, 3)) in out
    for unrelated in (UNTARGETED_LEAF, REMOVABLE_LEAF, PLAIN_POLY, BRANCH_APPIDS, BRANCH_OBJECTS,
                      ACAD_LAYERS, BLOCKS):
        assert unrelated in out
    assert {row["handle"]: row["layer"] for row in parsed["polylines"]} == {
        "3A0": OVER, "3A1": UNDER, "3A2": "PV-STRINGS", "3A3": "0", "3A4": "0"}
    assert {h: parsed["properties"][h]["aci"] for h in ("3A0", "3A1")} == {"3A0": 1, "3A1": 3}


def test_splice_removes_a_leaf_tagged_lwpolyline_and_its_leaf_records_row():
    raw = _branch()
    intake, canonical = _plan(raw, {"removed": ["3A3"]})
    before = intake["leaf_records"]
    out = producer.splice_authored(raw, intake, canonical)
    assert out == raw.replace(REMOVABLE_LEAF, b"")
    after = _intake(out)["leaf_records"]
    assert after == {**before, "entities": [row for row in before["entities"] if row["handle"] != "3A3"]}
    assert [row["handle"] for row in after["entities"]] == ["3A0", "3A1", "3A2"]


def test_splice_refuses_an_unplanned_leaf_records_change(monkeypatch):
    raw = _branch()
    intake, canonical = _plan(raw, BRANCH_RUN)
    real = dxf_intake.parse_dxf_bytes

    def after_parse_moves_an_untargeted_row(data, *args, **kwargs):
        parsed = real(data, *args, **kwargs)
        if data != raw:
            for row in parsed["leaf_records"]["entities"]:
                if row["handle"] == "3A2":
                    row["layer"] = "0"
        return parsed

    monkeypatch.setattr(dxf_intake, "parse_dxf_bytes", after_parse_moves_an_untargeted_row)
    with pytest.raises(producer.ProducerRefused) as refused:
        producer.splice_authored(raw, intake, canonical)
    assert (refused.value.code, refused.value.status) == ("PROJECT_WRITE_SOURCE_NOT_REPRESENTABLE", 409)
    assert refused.value.reason == "post_leaf_records_mismatch"


# ---- E. G13: a planned new layer joins viewport_layers' LAYER-table map ----------------
# Staging roof-a1 (AutoCAD-published, AC1032) has a paper-space E1.1 viewport, so the
# intake carries viewport_layers = {layers: {LAYER handle: name}, globally_hidden, views}.
# The splice registers OVER/UNDER as fresh LAYER records, so exactly those two rows join
# "layers"; views, globally_hidden and every existing row stay exact. The VIEWPORT
# record below is the real roof-a1 v2 viewport 5330 (read-only staging probe,
# 2026-12-09), renumbered 2C0 under this fixture's handle seed, with its 331
# frozen-layer refs pointed at this fixture's own layers.
ACAD_VIEWPORT = _groups(
    (0, "VIEWPORT"), (5, "2C0"), (102, "{ACAD_XDICTIONARY"), (360, "2C1"), (102, "}"), (330, "2C2"),
    (100, "AcDbEntity"), (67, 1), (8, "0"), (100, "AcDbViewport"),
    (10, "12.8676397108034"), (20, "12.72241863645288"), (30, "-0.00224964"),
    (40, "23.95964171338048"), (41, "20.82846060558933"), (68, 2), (69, 2),
    (12, "-1986.373590095262"), (22, "-1620.010238955911"), (13, "0.0"), (23, "0.0"),
    (14, "0.5"), (24, "0.5"), (15, "0.5"), (25, "0.5"), (16, "0.0"), (26, "0.0"), (36, "1.0"),
    (17, "0.0"), (27, "0.0"), (37, "0.0"), (42, "50.0"), (43, "0.0"), (44, "0.0"),
    (45, "7998.128915446696"), (50, "0.0"), (51, "0.0"), (72, 1000), (331, "10"), (331, "21"),
    (90, 49216), (1, ""), (281, 0), (71, 1), (74, 0), (110, "0.0"), (120, "0.0"), (130, "0.0"),
    (111, "1.0"), (121, "0.0"), (131, "0.0"), (112, "0.0"), (122, "1.0"), (132, "0.0"), (79, 0),
    (146, "0.0"), (170, 0), (61, 5), (141, "0.0"), (142, "0.0"), (63, 250), (421, 3355443))


def _acad_with_viewport():
    return _acad(_acad_poly("2A0", 0, "PV-STRINGS"), _acad_poly("2A1", 200, "PV-STRINGS-ALT"),
                 _acad_poly("2A2", 400, "PV-STRINGS-ALT"), _acad_poly("2A3", 600, "PV-STRINGS"),
                 _acad_poly("2A4", 800, "0"), ACAD_VIEWPORT)


def test_splice_adds_only_the_planned_layers_to_viewport_layers():
    raw = _acad_with_viewport()
    intake, canonical = _plan(raw, STRING_RUN)
    before = intake["viewport_layers"]
    assert before["layers"] == {"10": "0", "20": "pv-strings", "21": "pv-strings-alt"}
    assert before["views"]["2C0"]["layers"] == ["10", "21"]
    out = producer.splice_authored(raw, intake, canonical)
    after = _intake(out)["viewport_layers"]
    assert after["layers"] == {**before["layers"], "301": OVER.casefold(), "302": UNDER.casefold()}
    assert {k: v for k, v in after.items() if k != "layers"} == {
        k: v for k, v in before.items() if k != "layers"}
    assert ACAD_VIEWPORT in out


def test_splice_without_new_layers_keeps_viewport_layers_exact():
    raw = _acad_with_viewport()
    intake, canonical = _plan(raw, {"set_color": [{"handle": "2A0", "aci": 1}]})
    out = producer.splice_authored(raw, intake, canonical)
    assert _intake(out)["viewport_layers"] == intake["viewport_layers"]


@pytest.mark.parametrize("tamper", ["extra_layer", "renamed_layer", "view_layers"])
def test_splice_refuses_an_unplanned_viewport_layers_change(monkeypatch, tamper):
    raw = _acad_with_viewport()
    intake, canonical = _plan(raw, STRING_RUN)
    real = dxf_intake.parse_dxf_bytes

    def after_parse_tampers(data, *args, **kwargs):
        parsed = real(data, *args, **kwargs)
        if data != raw:
            vl = parsed["viewport_layers"]
            if tamper == "extra_layer":
                vl["layers"]["3FF"] = "unplanned"
            elif tamper == "renamed_layer":
                vl["layers"]["20"] = "renamed"
            else:
                vl["views"]["2C0"]["layers"].append("301")
        return parsed

    monkeypatch.setattr(dxf_intake, "parse_dxf_bytes", after_parse_tampers)
    with pytest.raises(producer.ProducerRefused) as refused:
        producer.splice_authored(raw, intake, canonical)
    assert (refused.value.code, refused.value.status) == ("PROJECT_WRITE_SOURCE_NOT_REPRESENTABLE", 409)
    assert refused.value.reason == "post_viewport_layers_mismatch"


def test_legacy_mock_authored_run_on_branch_leaf_head_stores_a_pullable_plan(legacy_pull, caplog):
    # G11: the staging roof-t shape, an AutoCAD-published Branch drawing whose strings carry
    # LEAF xdata, relayered onto two NEW layers plus recoloured.
    base = _branch()
    legacy_pull.seed(base, sidecar=True)
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, {"mutations": BRANCH_RUN})
    assert status == 200, env
    assert env["result"]["new_version"] == {"drawing_id": PULL_DRAWING, "version": 2, "parent": 1}
    assert "authored_pull_bundle_skipped" not in caplog.text
    entry = next(e for e in legacy_pull.manifest()["versions"] if e["v"] == 2)
    assert re.fullmatch(r"[0-9a-f]{64}", entry["plan_sha256"])
    assert legacy_pull.stored(2) == (True, True)

    plan = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions/2/plan")
    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert body["plan_sha256"] == entry["plan_sha256"] and body["parent_version"] == 1
    assert body["plan_text"].splitlines()[1] == "BASE_SHA256|" + hashlib.sha256(base).hexdigest()
    sidecar = legacy_pull.backend.get(write_loop.edited_source_key(legacy_pull.tenant, PULL_DRAWING, 2))
    assert re.fullmatch(r"[0-9a-f]{64}", body["result_sha256"])
    assert body["result_sha256"] == hashlib.sha256(sidecar).hexdigest()
    assert {row["handle"]: row["layer"] for row in _intake(sidecar)["leaf_records"]["entities"]} == {
        "3A0": OVER, "3A1": UNDER, "3A2": "PV-STRINGS", "3A3": "0"}


# ---- F. G14: an authored write that returns its edit outside result["mutations"] ------------
# Staging roof-t (store 045031e5) v9 -> v10 and v11 -> v12: the Studio-authored tool
# string-run-layer-move2 returned {over_count, under_count, edits: [{handle, layer}]} with no
# result["mutations"]. The mock write applied {} and published byte-identical copies
# ("Version 12 created", nothing moved); the pull bundle logged only
# `mutations_not_plannable error=ValueError`, and AutoCAD Pull answered no_plan.
# tests/fixtures/g14_string_run_layer_move2/tool.py is that published body, byte for byte
# (2346 bytes, sha256 cec97fb3...). Handles and lengths are the real roof-t strings
# 454E7 (1075 in, over 88 ft) and 454F0 (1035 in, under 88 ft).

G14_BODY = (Path(__file__).resolve().parent / "fixtures" / "g14_string_run_layer_move2"
            / "tool.py")


def _g14_body_run(intake, params=None):
    namespace = {}
    exec(compile(G14_BODY.read_text(encoding="utf-8"), str(G14_BODY), "exec"), namespace)  # noqa: S102
    result, overlay = namespace["run"](deepcopy(intake), params or {})
    assert overlay is None
    return result


def _g14_string(handle, length):
    return _groups((0, "LWPOLYLINE"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, "String"),
                   (100, "AcDbPolyline"), (90, 2), (70, 0), (43, "0.0"),
                   (10, 0), (20, 0), (10, length), (20, 0))


def _g14_roof_t():
    layers = (_acad_layer("22", "String", 0, 7, "Continuous", -3, "1A3")
              + _acad_layer("23", OVER, 0, 1, "Continuous", -3, "1A4")
              + _acad_layer("24", UNDER, 0, 3, "Continuous", -3, "1A5"))
    return _acad(_g14_string("454E7", 1075), _g14_string("454F0", 1035), seed="454F2",
                 new_layers=layers)


def test_g14_real_body_returns_edits_outside_mutations():
    result = _g14_body_run(_intake(_g14_roof_t()))
    assert "mutations" not in result
    assert result == {"over_count": 1, "under_count": 1,
                      "edits": [{"handle": "454E7", "layer": OVER}, {"handle": "454F0", "layer": UNDER}]}


@pytest.mark.parametrize("dry_run", [False, True])
def test_g14_authored_result_without_mutations_is_refused_and_publishes_nothing(
        legacy_pull, caplog, dry_run):
    base = _g14_roof_t()
    legacy_pull.seed(base, sidecar=True)
    result = _g14_body_run(_intake(base))
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, result, dry_run=dry_run)
    assert status == 422 and env["ok"] is False, env
    assert env["error"]["error_code"] == "BAD_PARAMS"
    assert env["error"]["reason_code"] == "WRITE_RESULT_MUTATIONS_MISSING"
    assert 'result["mutations"]' in env["error"]["message"]
    assert "edits, over_count, under_count" in env["error"]["message"]
    assert "454E7" not in env["error"]["message"]
    refused = [r for r in caplog.records if "authored_write_refused" in r.getMessage()]
    assert [(r.levelno, r.getMessage()) for r in refused] == [(
        logging.WARNING,
        "authored_write_refused reason=mutations_missing "
        "result_keys=['edits', 'over_count', 'under_count']")]
    _assert_untouched(legacy_pull)


def test_g14_builtin_result_without_mutations_keeps_todays_write(legacy_pull):
    # Only tenant-authored bodies are held to result["mutations"] here; builtins keep
    # their existing behaviour.
    legacy_pull.seed(_g14_roof_t(), sidecar=True)
    env, status = legacy_pull.run(DELETE, {"edits": []})
    assert status == 200, env
    assert env["result"]["new_version"]["version"] == 2


def test_g14_mutations_not_plannable_logs_the_validator_message(legacy_pull, caplog):
    # An explicitly empty edit still writes (unchanged), but the skip now says why.
    legacy_pull.seed(_g14_roof_t(), sidecar=True)
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, {"mutations": {}, "over_count": 0})
    assert status == 200, env
    skipped = [r for r in caplog.records if "authored_pull_bundle_skipped" in r.getMessage()]
    assert [(r.levelno, r.getMessage()) for r in skipped] == [(
        logging.WARNING,
        "authored_pull_bundle_skipped reason=mutations_not_plannable error=ValueError "
        "detail='mutations must contain at least one operation'")]
    assert legacy_pull.stored(2) == (False, False)


def test_g14_body_edit_under_mutations_set_layer_stores_a_grammar_2_plan(legacy_pull, caplog):
    # The same edit in the contract shape is pullable by the installed plugin (grammar 2,
    # set_layer only), which is the G13 option (b) route for the film.
    base = _g14_roof_t()
    legacy_pull.seed(base, sidecar=True)
    edits = _g14_body_run(_intake(base))["edits"]
    with caplog.at_level(logging.INFO, logger="write_loop"):
        env, status = legacy_pull.run(AUTHORED, {"mutations": {"set_layer": edits}})
    assert status == 200, env
    assert "authored_pull_bundle_skipped" not in caplog.text
    assert legacy_pull.stored(2) == (True, True)
    plan = legacy_pull.http.get(f"/api/drawings/{PULL_DRAWING}/versions/2/plan")
    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert body["plan_text"].splitlines()[0] == "LEAF_MUTATION_PLAN|2" and body["plan_grammar"] == 2
    sidecar = legacy_pull.backend.get(write_loop.edited_source_key(legacy_pull.tenant, PULL_DRAWING, 2))
    assert {p["handle"]: p["layer"] for p in _intake(sidecar)["polylines"]} == {
        "454E7": OVER, "454F0": UNDER}
