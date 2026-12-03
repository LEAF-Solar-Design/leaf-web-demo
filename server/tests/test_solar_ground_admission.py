"""W20 admission evidence: 17 tools on the real converted Ground chain."""
import copy
from hashlib import sha256
import importlib

import pytest

from test_solar_ground_equipment import (
    graph, service, pinned, converted, sized, strung, equip, slots, lsha,
    FixedDatetime, app_id,
)
from test_w1_solve_commit import transfer
from test_solar_tool_trackers_to_panel_groups import VIEW, small_doc, drawn
from test_solar_ground_graph_codec import ground_base

import solar_artifacts
import solar_design_graph
import solar_local_graph
import solar_local_read
import store
from leaf_cloud_client import canonical_bytes
from solar_design_graph import GraphValidationError


INV = "leaf:inverter:00000000-0000-4000-8000-0000000000e1"
# Corrected cold-Voc accepts 26 rather than 27; explicit string runs remain [3, 2].
# Compared with c07c7616: only settings.panels_in_sequence, voc_cold per_module /
# string_voltage, and their sizing-record copies (plus accepted_string_length) move.
# The settings tool drops the sizing record, leaving only the two voltage changes.
EQUIPPED_SHA = "ea97d6fbde0d84e06388b9ab4b1312e7b214065d681a296ca3664d72fea34512"
NEC_ROWS = [
    ("ampacity_correction", "C1_SHA"),
    ("ac_voltage_drop", "V1_SHA"),
    ("conduit_fill", "C1_SHA"),
    ("feeder_ocpd", "F1_SHA"),
]


@pytest.fixture
def admission_base(graph, service):
    return sized(converted(graph))


@pytest.fixture
def admission_equipped(admission_base, pinned):
    return equip(strung(copy.deepcopy(admission_base), pinned))


def _builtin(name, monkeypatch, *, midpoint=False):
    solar_design_graph._reset_validation_caches()
    loader = (solar_local_read if name in solar_local_read.local_graph_read_tools()
              else solar_local_graph)
    module = loader._load_builtin(name)
    if hasattr(module, "datetime"):
        monkeypatch.setattr(module, "datetime", FixedDatetime)
    counter = [901]

    def mint(kind):
        value = app_id(kind, counter[0])
        if not midpoint:
            counter[0] += 1
        return value

    if hasattr(module, "new_id"):
        monkeypatch.setattr(module, "new_id", mint)
    return module


def _run(name, g, params, monkeypatch, *, midpoint=False):
    module = _builtin(name, monkeypatch, midpoint=midpoint)
    received = copy.deepcopy(g)
    snapshot = copy.deepcopy(received)
    try:
        return module.run(received, params)
    finally:
        assert received == snapshot


def test_ground_admission_fixture_is_converted_and_equipped(admission_base, admission_equipped):
    equipped = admission_equipped
    assert lsha(equipped) == EQUIPPED_SHA
    assert "ground_conversion" in equipped["extra"]
    assert equipped["project"]["installation_design"] == "Ground"
    assert slots(admission_base) == [
        "leaf:panel:a4e25cdd-6775-403d-9e0c-275400699308",
        "leaf:panel:670bc2b0-4640-458e-b12e-7d2f664a6766",
        "leaf:panel:a53ced07-0ab7-4dca-8ec1-c8f1982e1fc8",
        "leaf:panel:a89fade1-f331-4578-9d71-332417337b99",
        "leaf:panel:ce43e26e-a661-420b-824d-de3ff7a0be01",
    ]
    assert [s["id"] for s in equipped["strings"]] == [
        "leaf:string:00000000-0000-4000-8000-000000000901",
        "leaf:string:00000000-0000-4000-8000-000000000902",
    ]


GRAPH_ROWS = [
    ("settings", "e3b43e321d4fdcd45a8eaced50e6cdc67bb81caa17f2e83726cd9dbb23d19026"),
    ("correct_string", "f395ee0fd3b585cb1176af4de7cd1cd7369f8929239720c3e538e7f4acaf066e"),
    ("string_add", "a3ce4b17dcd410e11c53f0c74f9a331ec66710e710f5d3f0733e5a4063f0e23e"),
    ("string_multi_add", "857553f63ba41a51ea9272931331f608ffabb11bb76e2df270b9aadf4d373c01"),
    ("string_flip", "4b9af36f6696fc0c33c16f24477dfe06b5969bb828ca46574f5b8a04689829fc"),
    ("string_swap", "7069e35a0b38d41aea315841e427bbd1d2d837f57c5798928e9e6cdc86f46252"),
    ("string_conductors", "cabe29372ad943b750e6c7c6dd2056cb9478bddb39025e7f10e099f526125813"),
]


@pytest.mark.parametrize("row,digest", GRAPH_ROWS, ids=[row for row, _ in GRAPH_ROWS])
def test_ground_admission_graph_tools(admission_base, admission_equipped, monkeypatch, row, digest):
    panels = slots(admission_base)
    strings = [s["id"] for s in admission_equipped["strings"]]
    requests = {
        "settings": {"expected_rev": 5, "changes": {"panels_in_sequence": 3}},
        "correct_string": transfer(admission_equipped),
        "string_add": {"operation": "add-string", "expected_rev": 2,
                       "ordered_panel_refs": panels[:3]},
        "string_multi_add": {"operation": "add-strings", "expected_rev": 2,
                             "string_length": 3, "ordered_panel_refs": panels},
        "string_flip": {"operation": "flip-string", "expected_rev": 5, "string_ref": strings[0]},
        "string_swap": {"operation": "swap-strings", "expected_rev": 5, "string_refs": strings},
        "string_conductors": {"operation": "set-conductors", "expected_rev": 5,
                              "assignments": [{"string_ref": ref, "wire_gauge": "8 AWG"}
                                              for ref in strings]},
    }
    g = admission_base if row in ("string_add", "string_multi_add") else admission_equipped
    expected_rev = 2 if g is admission_base else 5
    out = _run("solar-" + row.replace("_", "-"), g, requests[row], monkeypatch)
    assert (g["rev"], out["rev"]) == (expected_rev, expected_rev + 1)
    assert lsha(out) == digest
    counts = [s["module_count"] for s in out["strings"]]
    if row == "settings":
        assert out["settings"]["panels_in_sequence"] == 3
        assert out["settings"]["global_string_sizing_confirmed"] is False
    elif row == "correct_string":
        assert counts == [1, 4]
        stale = {"state": "stale", "reasons": ["upstream_corrected"]}
        assert [s["validity"] for s in out["strings"]] == [stale, stale]
        assert out["inverters"][0]["validity"] == stale
    elif row == "string_add":
        assert len(out["strings"]) == 1 and counts == [3]
        assert out["strings"][0]["circuit_tag"] == "S3"
        assert out["extra"]["solve_coverage"]["unassigned_panel_refs"] == panels[3:]
    elif row == "string_multi_add":
        assert counts == [3, 2]
        assert [s["circuit_tag"] for s in out["strings"]] == ["S3", "S4"]
        assert out["extra"]["solve_coverage"]["unassigned_panel_refs"] == []
    elif row == "string_flip":
        first = out["strings"][0]
        assert first["ordered_panel_refs"] == panels[:3][::-1]
        assert first["route"] == [[0.0, 5.0], [0.0, 3.0], [0.0, 1.0]]
        assert (first["from_ref"], first["to_ref"]) == (INV, panels[0])
    elif row == "string_swap":
        assert [s["circuit_tag"] for s in out["strings"]] == ["S4", "S3"]
        inverter = out["inverters"][0]
        assert [a["string_ref"] for a in inverter["input_assignments"]] == strings[::-1]
        assert [r["string_ref"] for r in out["extra"]["equipment"]["assignment_requests"]] == strings[::-1]
        assert inverter["validity"] == {"state": "valid", "reasons": []}
    elif row == "string_conductors":
        assert [s["wire_gauge"] for s in out["strings"]] == ["8 AWG", "8 AWG"]
        assert counts == [3, 2]
        assert out["extra"]["solve_coverage"]["unassigned_panel_refs"] == []


def test_ground_admission_string_delete(admission_base, pinned, monkeypatch):
    g = strung(copy.deepcopy(admission_base), pinned)
    out = _run("solar-string-delete", g, {"operation": "delete-strings", "expected_rev": 4,
                                        "string_refs": [g["strings"][1]["id"]]}, monkeypatch)
    assert (g["rev"], out["rev"]) == (4, 5)
    assert len(out["strings"]) == 1
    assert [s["module_count"] for s in out["strings"]] == [3]
    assert lsha(out) == "c9e45c92c7ce96782dc8bbd0cdf2da720cff5e3d688dae4ae13175e98a2aa6da"


def test_ground_admission_string_midpoint(graph, service, monkeypatch):
    g0 = ground_base(graph)
    g0["project"]["zip_code"] = "44224"
    solar_design_graph._reset_validation_caches()
    g = solar_local_graph._load_builtin("solar-trackers-to-panel-groups").run(
        g0, {"expected_rev": 0}, physical_state={
            "view": copy.deepcopy(VIEW), "document": small_doc([drawn(0., 0., 0., 12., 6)])})
    g = sized(g)
    assert lsha(g) == "7b40f480ee76de2480922a5ae0b1b9c01492b41b9d209113665b043f2269a594"
    ids = slots(g)
    assert (ids[0], ids[-1]) == (
        "leaf:panel:a4e25cdd-6775-403d-9e0c-275400699308",
        "leaf:panel:1b79263b-8340-4b1b-a29f-452c16c9542a")
    out = _run("solar-string-midpoint", g, {
        "operation": "add-midpoint-string", "expected_rev": 2,
        "start_panel_ref": ids[0], "end_panel_ref": ids[-1]}, monkeypatch, midpoint=True)
    assert (g["rev"], out["rev"]) == (2, 3)
    string = out["strings"][0]
    assert string["module_count"] == 4
    assert string["extra"]["midpoint"]["tag_index"] == 2
    assert string["extra"]["midpoint"]["label_height_m"] == 1.161958988686972
    assert string["length_ft"] == 32.808398950131235
    assert lsha(out) == "5b3a7f8d13eb1215d3ba06025fb09b38f1d5d159fc9089f715d330ebb87a7ce3"


def test_ground_admission_string_midpoint_refuses_short_row(admission_base, monkeypatch):
    ids = slots(admission_base)
    with pytest.raises(GraphValidationError) as exc:
        _run("solar-string-midpoint", admission_base, {
            "operation": "add-midpoint-string", "expected_rev": 2,
            "start_panel_ref": ids[0], "end_panel_ref": ids[2]}, monkeypatch)
    assert exc.value.code == "MIDPOINT_PATH_TOO_SHORT"


def test_ground_admission_string_delete_after_equipment_prunes_the_request(admission_equipped, monkeypatch):
    # This row is the evidence of the delete's behaviour after equipment.
    deleted_ref = admission_equipped["strings"][1]["id"]
    requests = admission_equipped["extra"]["equipment"]["assignment_requests"]
    assert sum(request["string_ref"] == deleted_ref for request in requests) == 1
    params = {"operation": "delete-strings", "expected_rev": 5,
              "string_refs": [deleted_ref]}
    remaining_requests = [request for request in requests if request["string_ref"] != deleted_ref]
    out = _run("solar-string-delete", admission_equipped, params, monkeypatch)
    assert (admission_equipped["rev"], out["rev"]) == (5, 6)
    assert [string["id"] for string in out["strings"]] == [admission_equipped["strings"][0]["id"]]
    assert out["extra"]["equipment"]["assignment_requests"] == remaining_requests
    for inverter in out["inverters"]:
        assert all(assignment["string_ref"] != deleted_ref
                   for assignment in inverter["input_assignments"])
        assert inverter["validity"] == {"state": "stale", "reasons": ["upstream_corrected"]}
    assert lsha(out) == "a9095b89a14f6c6551ca94367ae0c79bd4347537b56e6580427ae594b07be73e"


READ_ROWS = [
    ("solar-string-rebuild", None, None, None,
     "5d4756f4d560961cf395e8d0991ea550a235239019389763a86b04faa9dba33a"),
    ("solar-string-data", "StringData.json", 1105,
     {"selected_strings": 2, "groups": 2, "grouped_strings": 2, "lines": 38},
     "97462b9623215dc6ff6f8375598cb60d21cb474834aec5640220a33a534a46a7"),
    ("solar-cable-export", "CableExport.xlsx", 3366,
     {"sheets": ["Homeruns", "Inverter Schedule", "String Schedule"], "rows": [3, 7, 8],
      "strings": 2, "modules": 5},
     "425c685ea39d17250a3c0aa9bceeec88370bd3e63347230040e8c070a9b72728"),
    ("solar-electrical-schedules", "ElectricalSchedules.json", 961,
     {"tables": ["INVERTER SCHEDULE", "STRING SCHEDULE"], "strings": 2, "modules": 5,
      "label_mismatches": 0},
     "ecdeb8526accaa33079e0edd8178d2417ad7a5989340baa0d6748c60d5191e49"),
]


@pytest.mark.parametrize("name,filename,length,summary,digest", READ_ROWS,
                         ids=[row[0] for row in READ_ROWS])
def test_ground_admission_read_tools(admission_equipped, monkeypatch, name, filename, length,
                                     summary, digest):
    out = _run(name, admission_equipped, {}, monkeypatch)
    assert admission_equipped["rev"] == 5
    if filename is None:
        assert out == {"status": "rebuilt", "rebuilt_strings": 2,
                       "message": "Rebuilt panel associations for 2 string(s)"}
        assert lsha(out) == digest
    else:
        assert isinstance(out, solar_artifacts.ArtifactOutput)
        assert out.filename == filename
        assert {key: out.summary[key] for key in summary} == summary
        assert len(out.content) == length
        assert sha256(out.content).hexdigest() == digest


@pytest.mark.parametrize("suffix,pin", NEC_ROWS, ids=[row[0] for row in NEC_ROWS])
def test_ground_admission_nec_tools(admission_equipped, monkeypatch, suffix, pin):
    mod = importlib.import_module("test_solar_tool_nec_" + suffix)
    out = _run(mod.TOOL, admission_equipped, copy.deepcopy(mod.PARAMS), monkeypatch)
    assert admission_equipped["rev"] == 5
    assert lsha(out) == getattr(mod, pin)


# Artifact bytes stay identical; graph-bound artifact_id and download follow EQUIPPED_SHA.
ADAPTER_ROWS = [
    ("solar-string-rebuild", None,
     "5d4756f4d560961cf395e8d0991ea550a235239019389763a86b04faa9dba33a"),
    ("solar-string-data", None,
     "4cf9862997846d8ed5d56672c859fa335f738fbf77ac419a9659612c0b8238a1"),
    ("solar-cable-export", None,
     "11e157164df3da6d9a2c64b9cc0caa4f8293e246313868d2b079b88ce44d9c73"),
    ("solar-electrical-schedules", None,
     "7c161ca9e62e37902e34b0371288feadf02d63fd0a9b8ac92c347697e8781558"),
] + [(suffix, pin, None) for suffix, pin in NEC_ROWS]


@pytest.mark.parametrize("name,pin,digest", ADAPTER_ROWS, ids=[row[0] for row in ADAPTER_ROWS])
def test_ground_admission_read_adapter(admission_equipped, monkeypatch, name, pin, digest):
    params = {}
    if pin is not None:
        mod = importlib.import_module("test_solar_tool_nec_" + name)
        name, params, digest = mod.TOOL, copy.deepcopy(mod.PARAMS), getattr(mod, pin)
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    g = admission_equipped
    before = copy.deepcopy(g)
    backend = store.InMemoryBackend()
    intake = {"solar_design_graph": g, "solar_design_graph_sha256": lsha(g)}
    version_key = store.drawing_version_key("fixture-tenant", "solar", 1)
    manifest_key = store.manifest_key("fixture-tenant", "solar")
    backend.put(version_key, canonical_bytes(intake))
    manifest = store._new_manifest("fixture-tenant", "solar")
    manifest["versions"] = [{"v": 1, "note": "", "sha256": "a" * 64}]
    backend.put(manifest_key, canonical_bytes(manifest))
    solar_design_graph._reset_validation_caches()
    out = solar_local_read.run_local_graph_read(
        backend, "fixture-tenant", name, params, drawing_id="solar", source_version=1,
        job_id="admission-" + name)
    assert out["drawing_changed"] is False
    assert out["graph_sha256"] == EQUIPPED_SHA
    assert out["output_sha256"] == digest
    assert g == before and g["rev"] == 5
