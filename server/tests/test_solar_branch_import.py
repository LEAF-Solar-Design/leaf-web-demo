"""Branch writer records, graph relationships, and import bounds."""
from collections import defaultdict
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import tracemalloc
from uuid import UUID

import pytest

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))

import dxf_intake
import solar_local_graph
from product_capability_availability import w1_graph_readiness
from solar_branch_import import derive_branch_design
from solar_design_graph import GraphValidationError, validate_graph
from solar_equipment import FIELDS as EQUIPMENT_FIELDS, equipment_candidate, equipment_ready
from solar_graph_seed import new_empty_graph
from solar_sizing_client import (
    SizingRequest, apply_sizing_records, manual_sizing_evidence, manual_voltage,
    parse_response_bytes, prepare_graph_sizing, sizing_record,
)
from solar_solve_results import require_current_export

FIXTURE = SERVER / "tests" / "fixtures" / "branch_solved" / "branch_solved_min.dxf"
GROUPS_FIXTURE = FIXTURE.with_name("branch_solved_groups.dxf")
UNITS = {"drawing_units": "in", "wcs_to_ucs": [1, 0, 0, 0, 0, 1, 0, 0,
                                                    0, 0, 1, 0, 0, 0, 0, 1],
         "elevation_datum": "unknown", "crs": None}
MODEL = "SMA Sunny Tripower CORE1 STP 62-US-41"


def fixture_intake():
    return dxf_intake.parse_dxf_file(FIXTURE)


@pytest.fixture(scope="module")
def grouped_intake():
    return dxf_intake.parse_dxf_file(GROUPS_FIXTURE)


def empty_graph():
    return new_empty_graph(tenant_id="fixture-tenant", drawing_id="solar",
                           source_hash="a" * 64, units=UNITS, created_at="2026-12-04T00:00:00Z")


def properties(intake):
    return json.loads("".join(intake["leaf_records"]["objects"]["LEAF-PROPERTIES"]))


def write_properties(intake, values):
    raw = json.dumps(values)
    intake["leaf_records"]["objects"]["LEAF-PROPERTIES"] = [
        raw[i:i + 240] for i in range(0, len(raw), 240)
    ]


def xdata(intake, handle):
    return next(row["regapps"]["LEAF"] for row in intake["leaf_records"]["entities"]
                if row["handle"] == handle)


def by_handle(rows):
    return {row["provenance"]["source_handle"]: row for row in rows}


def test_s1_fixture_preserves_order_links_and_settings():
    before, intake = empty_graph(), fixture_intake()
    original_graph = copy.deepcopy(before)
    # If anyone reads the display label, the label and the circuit will disagree.
    intake["texts"][0]["text"] = "+99/99z"
    expected_intake = copy.deepcopy(intake)
    graph = derive_branch_design(before, intake)
    assert validate_graph(graph) == graph
    assert (before, intake) == (original_graph, expected_intake)
    assert (graph["parent_rev"], graph["rev"]) == (0, 1)
    assert graph["project"]["installation_design"] == "Ground"
    assert graph["project"]["units"] == before["project"]["units"]
    assert graph["frames"] == []
    assert all(panel["frame_ref"] is None and panel["matrix_cell"] is None for panel in graph["panels"])
    assert graph["settings"]["panels_in_sequence"] == 19
    assert graph["settings"]["panel_layer_contains"] == "Panels"
    assert graph["settings"]["voc_cold"]["max_dc_voltage"] == 1000
    panels, strings, inverters, routes = (by_handle(graph[field]) for field in
                                         ("panels", "strings", "inverters", "routes"))
    assert (len(panels), len(strings), len(inverters), len(routes)) == (6, 2, 1, 4)
    assert panels["394"]["centre"] == pytest.approx([3047.9 * .0254, 884.85 * .0254])
    assert panels["394"]["angle"] == 0
    lead = strings["72C"]
    ordered = [panels[h]["id"] for h in ("394", "393", "392")]
    assert lead["ordered_panel_refs"] == ordered
    assert (lead["from_ref"], lead["to_ref"], lead["tag_text_ref"]) == (ordered[0], ordered[-1], None)
    assert lead["circuit_tag"] == "+2/1a"
    assert lead["extra"]["branch"] == {
        "from_handle": "72D", "to_handle": "72E", "tag_handle": "72F", "string_number": 2}
    assert panels["393"]["assignment"] == {"string_ref": lead["id"], "seq": 1}
    for kind, rows in (("panel", panels), ("string", strings), ("inverter", inverters), ("route", routes)):
        for handle, entity in rows.items():
            digest = hashlib.sha256(f"{before['source_hash']}:{kind}:{handle}".encode()).digest()
            assert entity["id"] == f"leaf:{kind}:{UUID(bytes=digest[:16], version=4)}"
            assert entity["provenance"]["source_hash"] == before["source_hash"]
    inverter = inverters["760"]
    assert lead["inverter_ref"] == inverter["id"]
    assert inverter["model"] == MODEL
    assert (inverter["type_key"], inverter["number"], inverter["mppt_count"],
            inverter["total_dc_inputs"]) == ("A", 1, 6, 12)
    assert inverter["extra"]["branch_plan"] == {"zone_name": "Zone 1", "string_count": 12, "module_count": 225}
    assert inverter["input_assignments"] == [
        {"string_ref": strings["738"]["id"], "mppt_letter": "a", "input_number": 0},
        {"string_ref": lead["id"], "mppt_letter": "a", "input_number": 1},
    ]
    assert [strings[h]["provenance"]["branch_terminal_number"] for h in ("738", "72C")] == [1, 1]
    route = routes["77B"]
    assert route["route_kind"] == "start homerun"
    assert (route["from_ref"], route["to_ref"]) == (strings["738"]["id"], inverter["id"])
    assert route["points"][0] == pytest.approx([2639.3 * .0254, 644.85 * .0254])
    assert (route["wire_gauge"], route["point_units"], route["length_units"]) == ("12 AWG", "m", "ft")
    assert route["length_ft"] == pytest.approx(179.1265210473853)
    assert properties(intake)["InverterTypes"] == {}


def test_tag_fields_override_display_and_preserve_explicit_terminals():
    intake = fixture_intake()
    label = xdata(intake, "72F")
    label[4][1], label[6][1] = "B", "2"
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    inverter, = graph["inverters"]
    string = by_handle(graph["strings"])["72C"]
    assert inverter["input_assignments"][1] == {
        "string_ref": string["id"], "mppt_letter": "b", "input_number": 1,
    }
    assert string["provenance"]["branch_terminal_number"] == 2


def test_s1_fixture_replays_canonical_inverter_slots():
    intake = fixture_intake()
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    inverter, = graph["inverters"]
    insert = next(row for row in intake["inserts"] if row["handle"] == "760")
    assert inverter["position"] == pytest.approx([insert[axis] * .0254 for axis in ("x", "y", "z")])
    assert inverter["rotation"] == 0.0
    assert inverter["scale"] == insert["scale"]
    assert (inverter["block_name"], inverter["layer"]) == ("Inverter", "Inverter")
    assert inverter["mppt_inputs"] == dict.fromkeys("abcdef", 2)
    assert (inverter["max_dc_voltage"], inverter["max_ac_power_kw"],
            inverter["max_dc_power_kw"]) == (1000.0, 62.5, 93.75)
    assert_equipment_replays(graph)


def read_group(chunks):
    payload = "".join(chunks)
    matrix, end = json.JSONDecoder().raw_decode(payload)
    return matrix, json.loads(payload[end:])


def test_grouped_fixture_preserves_source_matrices_and_solved_census(grouped_intake):
    intake = grouped_intake
    objects = intake["leaf_records"]["objects"]
    # Source DXF group-1000 chunks for the seven matrices and LEAF-PROPERTIES.
    source_digest = "d69f3e9a96e5dd53c1ebda095b8851b4409e98ff4e63e22633cf691b3051c7de"
    assert hashlib.sha256(json.dumps(objects, sort_keys=True).encode()).hexdigest() == source_digest
    shapes = {}
    grouped_handles = []
    for key, chunks in objects.items():
        if not key.startswith("LEAF-PANELGROUP:"):
            continue
        matrix, group = read_group(chunks)
        rows = [row["Panels"] for row in matrix["Rows"]]
        handles = [cell["Id"].upper() for row in rows for cell in row if cell["Code"] == 1]
        assert sorted(handles) == sorted(group["PanelHandlesList"])
        shapes[key.split(":")[1]] = (len(rows), len(rows[0]), len(handles))
        grouped_handles.extend(handles)
    assert shapes == {
        "748": (1, 76, 76), "749": (2, 89, 95), "74A": (2, 76, 76),
        "74B": (3, 88, 95), "74C": (2, 89, 95), "74D": (2, 89, 91),
        "74E": (3, 89, 184),
    }
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    assert [len(graph[key]) for key in ("panels", "strings", "inverters", "routes")] == [712, 38, 4, 76]
    assert sorted(grouped_handles) == sorted(by_handle(graph["panels"]))
    route_kinds = [route["route_kind"] for route in graph["routes"]]
    assert route_kinds.count("start homerun") == route_kinds.count("end homerun") == 38
    assert len(graph["extra"]["equipment"]["assignment_requests"]) == 38


def test_grouped_frames_match_saved_orders_and_cells(grouped_intake):
    graph = validate_graph(derive_branch_design(empty_graph(), grouped_intake))
    scale = graph["project"]["units"]["meters_per_unit"]
    assert scale == .0254
    panels = by_handle(graph["panels"])
    outlines = {row["handle"]: row["pts"] for row in grouped_intake["polylines"]}
    zone, = properties(grouped_intake)["ElectricalZones"]
    pmp = json.loads(zone["StringSizerResponse"])["pmp"]
    frames = by_handle(graph["frames"])
    assert len(graph["frames"]) == 7
    assert list(frames) == ["748", "749", "74A", "74B", "74C", "74D", "74E"]
    memberships = []
    for index, (handle, frame) in enumerate(frames.items()):
        matrix, group = read_group(grouped_intake["leaf_records"]["objects"][f"LEAF-PANELGROUP:{handle}"])
        assert frame["provenance"]["branch"] == {
            "schema": "leaf.branch-panelgroup.v1", "source_handle": handle,
            "source_intake_sha256": graph["source_hash"], "group_index": index,
        }
        assert (frame["installation_design"], frame["captured_matrix"]) == ("Ground", "branch-panelgroup")
        assert frame["module_power_watts"] == pmp
        assert frame["panel_refs"] == [panels[ref]["id"] for ref in group["PanelHandlesList"]]
        first_handle = group["PanelHandlesList"][0]
        assert frame["insertion_point"] == panels[first_handle]["centre"]
        a, b, c, _ = outlines[first_handle][:4]
        width, height = sorted((math.dist(a[:2], b[:2]), math.dist(b[:2], c[:2])))
        assert (frame["module_width_along_row"], frame["module_height_across_row"]) == pytest.approx(
            (width * scale, height * scale))
        memberships.extend(frame["panel_refs"])
        for row, (cells, source_row) in enumerate(zip(frame["matrix"], matrix["Rows"], strict=True)):
            for col, (cell, source) in enumerate(zip(cells, source_row["Panels"], strict=True)):
                if source["Code"] == 0:
                    assert (cell["code"], cell["panel_ref"]) == ("empty", None)
                    continue
                panel_handle = source["Id"].upper()
                panel = panels[panel_handle]
                assert (cell["code"], cell["panel_ref"]) == ("panel", panel["id"])
                assert panel["frame_ref"] == frame["id"]
                assert panel["matrix_cell"] == {"row": row, "col": col}
                points = outlines[panel_handle][:4]
                assert panel["centre"] == pytest.approx(
                    [sum(point[axis] for point in points) / 4 * scale for axis in (0, 1)])
                assert [cell["x"], cell["y"], cell["angle"]] == [*panel["centre"], panel["angle"]]
    assert sorted(memberships) == sorted(panel["id"] for panel in panels.values())

    reordered = copy.deepcopy(grouped_intake)
    records = reordered["leaf_records"]
    records["objects"] = dict(reversed(records["objects"].items()))
    for rows in (records["entities"], reordered["polylines"], reordered["inserts"]):
        rows.reverse()
    assert json.dumps(derive_branch_design(empty_graph(), reordered)) == json.dumps(graph)


def test_grouped_strings_and_panel_centres_share_metre_space(grouped_intake):
    graph = derive_branch_design(empty_graph(), grouped_intake)
    centres = {panel["id"]: panel["centre"] for panel in graph["panels"]}
    for string in graph["strings"]:
        refs = string["ordered_panel_refs"]
        assert min(math.dist(centres[ref], point) for ref in (refs[0], refs[-1])
                   for point in string["route"]) < 5, string["provenance"]["source_handle"]


def test_grouped_frame_converts_saved_module_dimensions_to_metres(grouped_intake):
    intake = copy.deepcopy(grouped_intake)
    objects = intake["leaf_records"]["objects"]
    key = "LEAF-PANELGROUP:748"
    matrix, group = read_group(objects[key])
    group.update(ModuleWidthAlongRow=45.0, ModuleHeightAcrossRow=89.0)
    payload = json.dumps(matrix) + json.dumps(group)
    objects[key] = [payload[i:i + 240] for i in range(0, len(payload), 240)]
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    frame = by_handle(graph["frames"])["748"]
    assert (frame["module_width_along_row"], frame["module_height_across_row"]) == pytest.approx(
        (45.0 * .0254, 89.0 * .0254))


def cloud_size(graph, values):
    """Global cloud sizing with the Branch zone's saved StringSizer response as the reply."""
    zone, = values["ElectricalZones"]
    request = SizingRequest.model_validate({
        "module_name": zone["ModuleName"], "full_inverter_name": MODEL,
        "bifacial": False, "bifacial_coefficient": ".7",
        "racking_params": {"racking_type": "fixed_tilt", "surface_tilt": "5",
                           "surface_azimuth": "180", "albedo": ".25"},
        "max_voltage": "1000", "thermal_model_type": "close mount glass glass",
        "open_circuit_rise": False, "zip_code": graph["project"]["zip_code"],
    })
    settings_id = graph["settings"]["id"]
    length = graph["settings"]["panels_in_sequence"]
    prepared = prepare_graph_sizing(graph, {
        "expected_rev": graph["rev"], "mode": "global", "grant_ref": "fixture-grant",
        "requests": {settings_id: request.wire()}, "confirm": True, "accepted_string_length": length,
    })
    response = parse_response_bytes(zone["StringSizerResponse"].encode())
    record = sizing_record(request, response, "fixture-tenant", "branch-fixture-sizing",
                           accepted_string_length=length)
    return apply_sizing_records(prepared, {settings_id: record})["graph"]


def test_grouped_frames_admit_homeruns_and_current_export(grouped_intake):
    intake = copy.deepcopy(grouped_intake)
    values = properties(intake)
    values.update(ProjectName="Grouped Branch fixture", ProjectZipCode="44224")
    write_properties(intake, values)
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    graph = cloud_size(graph, values)
    assert w1_graph_readiness(graph)["solar-homeruns"] == {"input_ready": True, "input_reason": None}
    assert require_current_export(graph) == graph


def settings_run(graph, project_changes):
    return solar_local_graph._load_builtin("solar-settings").run(
        copy.deepcopy(graph), {"expected_rev": graph["rev"], "project_changes": project_changes})


def run_homeruns(graph):
    """Run Homeruns and check every string reaches its imported inverter over a measured route."""
    routed = solar_local_graph._load_builtin("solar-homeruns").run(
        copy.deepcopy(graph), {"expected_rev": graph["rev"]})
    homeruns = defaultdict(list)
    for route in routed["routes"]:
        if route["route_kind"] in ("start homerun", "end homerun"):
            homeruns[route["from_ref"]].append(route)
    for string in routed["strings"]:
        assert string["validity"]["state"] == "valid"
        assert homeruns[string["id"]], string["id"]
        for route in homeruns[string["id"]]:
            assert route["to_ref"] == string["inverter_ref"]
            assert route["validity"]["state"] == "valid"
            assert math.isfinite(route["length_ft"]) and route["length_ft"] > 0
            # Points are graph metres, so the length in feet is their run over 0.3048.
            run = sum(math.dist(a, b) for a, b in zip(route["points"], route["points"][1:]))
            assert route["length_ft"] == pytest.approx(run / .3048)
    return routed


# Studio walk 12-06 (Standard-Array-Demo.dwg, the grouped fixture's census): Solar settings,
# Import Branch design, Size strings, then Homeruns refused EQUIPMENT_ASSIGNMENT_REQUIRED.
def test_grouped_import_keeps_seed_project_details_and_reaches_homeruns(grouped_intake):
    seeded = settings_run(empty_graph(), {"name": "Standard Array Demo", "zip_code": "44224"})
    values = properties(grouped_intake)
    # Branch saves an unset project as empty text and 0, 0 coordinates.
    assert (values["ProjectName"], values["ProjectZipCode"]) == ("", "")
    assert (values["ProjectLatitude"], values["ProjectLongitude"]) == (0, 0)
    graph = validate_graph(derive_branch_design(seeded, grouped_intake))
    project = graph["project"]
    assert (project["name"], project["zip_code"]) == ("Standard Array Demo", "44224")
    assert (project["latitude"], project["longitude"]) == (None, None)
    assert project["validity"] == {"state": "valid", "reasons": []}
    graph = cloud_size(graph, values)
    assert w1_graph_readiness(copy.deepcopy(graph))["solar-homeruns"] == {
        "input_ready": True, "input_reason": None}
    run_homeruns(graph)


def test_grouped_import_then_project_details_keeps_imported_equipment(grouped_intake):
    values = properties(grouped_intake)
    imported = validate_graph(derive_branch_design(empty_graph(), grouped_intake))
    assert imported["project"]["validity"]["state"] != "valid"
    graph = settings_run(imported, {"name": "Standard Array Demo", "zip_code": "44224"})
    # The project change clears sizing and stales the imported routes; Branch's own strings and
    # inverters stay as imported, with the replayable assignment requests they were written with.
    assert graph["settings"]["global_string_sizing_confirmed"] is False
    assert "string_sizing" not in graph["settings"]["extra"]
    assert all(item["validity"] == {"state": "valid", "reasons": []}
               for item in graph["strings"] + graph["inverters"])
    assert all(route["validity"] == {"state": "stale", "reasons": ["project_changed"]}
               for route in graph["routes"])
    assert graph["extra"]["equipment"] == imported["extra"]["equipment"]
    assert [item["input_assignments"] for item in graph["inverters"]] == [
        item["input_assignments"] for item in imported["inverters"]]
    # Until strings are sized again, the imported equipment cannot be verified.
    assert not equipment_ready(graph)
    assert w1_graph_readiness(copy.deepcopy(graph))["solar-homeruns"]["input_ready"] is False
    graph = cloud_size(graph, values)
    assert equipment_ready(graph)
    assert w1_graph_readiness(copy.deepcopy(graph))["solar-homeruns"] == {
        "input_ready": True, "input_reason": None}
    run_homeruns(graph)


def test_grouped_import_manual_sizing_names_the_missing_string_voltage(grouped_intake):
    # Manual sizing records a string length but no cold voltage, so the imported equipment cannot
    # be verified until strings are sized with the project ZIP. That prerequisite is genuine.
    graph = validate_graph(derive_branch_design(empty_graph(), grouped_intake))
    settings = graph["settings"]
    settings.update(voc_cold=manual_voltage(), global_string_sizing_confirmed=True)
    settings["extra"]["string_sizing"] = manual_sizing_evidence(graph)
    assert not equipment_ready(graph)
    candidate = equipment_candidate(graph, {
        "expected_rev": graph["rev"],
        "equipment": [{key: item[key] for key in EQUIPMENT_FIELDS} for item in graph["inverters"]],
        "assignments": graph["extra"]["equipment"]["assignment_requests"],
    })
    assert {reason for string in candidate["strings"] for reason in string["validity"]["reasons"]} == {
        "EQUIPMENT_VOLTAGE_UNKNOWN"}
    assert w1_graph_readiness(copy.deepcopy(graph))["solar-homeruns"]["input_ready"] is False


@pytest.mark.parametrize("case", ["pvcase", "tracker", "unmarked-tracker", "ground_slots", "malformed", "extra"])
def test_branch_captured_matrix_schema_refuses_conflicting_or_malformed_source(grouped_intake, case):
    graph = derive_branch_design(empty_graph(), grouped_intake)
    frame = graph["frames"][0]
    assert validate_graph(graph) == graph
    if case == "pvcase":
        frame["provenance"]["pvcase"] = {
            "schema": "leaf.pvcase-g33.v1", "conversion_schema": "leaf.pvcase-g33-conversion.v1",
            "source_artifact_id": "a" * 64, "source_sha256": "b" * 64,
            "normalized_intake_sha256": "c" * 64, "group_index": 0,
            "source_row_lengths": [76], "source_sequences": [], "source_row_angle_rad": 0,
        }
    elif case in ("tracker", "unmarked-tracker"):
        frame["tracker"] = {
            "tracker_model": "single_axis_tracker", "axis_start": [0, 0], "axis_end": [1, 0],
            "axis_units": "drawing", "module_slots": frame["module_slots"], "row_index": 0,
            "length_m": 1, "rail_overhang_m": 0, "cross_axis_width_m": None, "max_tilt_deg": None,
            "source": {"entity_kind": "tracker", "handle": None, "layer": None,
                       "block_name": None, "source_command": None},
        }
        if case == "unmarked-tracker":
            del frame["captured_matrix"]
    elif case == "ground_slots":
        panel = graph["panels"][0]
        frame["ground_slots"] = {
            "codec": "leaf.solar-ground-slots.v1", "count": 1, "angle": 0,
            "panel_ids": "AAAAAAAAAAAAAAAAAAAAAA==", "centres": "AAAAAAAAAAAAAAAAAAAAAA==",
            "panel": {key: panel[key] for key in ("rev", "provenance", "validity", "extra")},
        }
    elif case == "malformed":
        frame["provenance"]["branch"]["source_intake_sha256"] = "short"
    else:
        frame["provenance"]["branch"]["unexpected"] = True
    with pytest.raises(GraphValidationError) as caught:
        validate_graph(graph)
    assert caught.value.code == "INVALID_GRAPH_SCHEMA"


@pytest.mark.parametrize("case", ["missing-group", "missing-metadata", "duplicate-cell"])
def test_grouped_import_refuses_missing_or_inconsistent_group_data(grouped_intake, case):
    intake = copy.deepcopy(grouped_intake)
    objects = intake["leaf_records"]["objects"]
    key = "LEAF-PANELGROUP:748"
    if case == "missing-group":
        del objects[key]
    else:
        matrix, group = read_group(objects[key])
        if case == "missing-metadata":
            del group["PanelHandlesList"]
        else:
            cells = matrix["Rows"][0]["Panels"]
            cells[1]["Id"] = cells[0]["Id"]
        payload = json.dumps(matrix) + json.dumps(group)
        objects[key] = [payload[i:i + 240] for i in range(0, len(payload), 240)]
    with pytest.raises(GraphValidationError) as caught:
        derive_branch_design(empty_graph(), intake)
    assert caught.value.code == "BRANCH_RECORDS_UNAVAILABLE"


def assert_equipment_replays(graph):
    inverters = graph["inverters"]
    requests = graph["extra"]["equipment"]["assignment_requests"]
    assert requests == [{**assignment, "inverter_ref": inverter["id"]}
                        for inverter in inverters
                        for assignment in inverter["input_assignments"]]

    # Provide sizing evidence so the canonical candidate can replay the slots.
    settings = graph["settings"]
    settings.update(voc_cold=manual_voltage(), global_string_sizing_confirmed=True)
    settings["extra"]["string_sizing"] = manual_sizing_evidence(graph)
    replay = equipment_candidate(graph, {
        "expected_rev": graph["rev"],
        "equipment": [{key: inverter[key] for key in EQUIPMENT_FIELDS} for inverter in inverters],
        "assignments": requests,
    })
    assert {row["id"]: row["input_assignments"] for row in replay["inverters"]} == {
        row["id"]: row["input_assignments"] for row in inverters
    }
    assert [row["inverter_ref"] for row in replay["strings"]] == [
        row["inverter_ref"] for row in graph["strings"]
    ]


def test_chunked_membership_joins_literal_chunks_before_reading_sizing():
    intake = fixture_intake()
    xdata(intake, "72C")[6:] = [
        [1000, "LEAF_PANEL_HANDLES_CHUNKED:3"], [1000, "394,39"], [1000, "3, "], [1000, "392"],
        [1000, "14 AWG"], [1040, "13.5"],
    ]
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    lead = by_handle(graph["strings"])["72C"]
    panels = by_handle(graph["panels"])
    assert lead["ordered_panel_refs"] == [panels[h]["id"] for h in ("394", "393", "392")]
    assert (lead["wire_gauge"], lead["length_ft"]) == ("14 AWG", 13.5)


def test_model_join_uses_type_key_and_number_before_legacy_config():
    intake = fixture_intake()
    values = properties(intake)
    alternate = {"ModelName": "Fallback", "NumMpptTrackers": 6, "TotalDcInputs": 12,
                 "MaxDcVoltage": 850, "MaxAcPowerKw": 45, "MaxDcPowerKw": 65, "IsSolarEdge": False}
    values["InverterTypes"] = {"A": alternate}
    # Zone order and another zone's valid A plan must not change the A1 join.
    values["ElectricalZones"].insert(0, {"Name": "Elsewhere", "InverterModelName": "Other model"})
    values["DesignContracts"]["Elsewhere"] = {"InverterPlans": [{"InverterNumber": 9, "TypeKey": "A"}]}
    write_properties(intake, values)
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    assert graph["inverters"][0]["model"] == MODEL
    del values["DesignContracts"]["Zone 1"]
    write_properties(intake, values)
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    inverter, = graph["inverters"]
    assert (inverter["model"], inverter["max_dc_voltage"], inverter["max_ac_power_kw"]) == ("Fallback", 850, 45)


def test_type_b_uses_zone_b_model():
    intake = fixture_intake()
    values = properties(intake)
    zone, = values["ElectricalZones"]
    zone["InverterModelNameB"] = zone["InverterModelName"]
    zone["InverterModelName"] = "Different type A model"
    values["DesignContracts"]["Zone 1"]["InverterPlans"][0]["TypeKey"] = "B"
    write_properties(intake, values)
    xdata(intake, "760")[1][1] = "B"
    row = next(row for row in intake["leaf_records"]["entities"] if row["handle"] == "760")
    row["attribs"]["Number"] = "B1"
    inverter, = validate_graph(derive_branch_design(empty_graph(), intake))["inverters"]
    assert (inverter["type_key"], inverter["model"], inverter["extra"]["branch_plan"]["zone_name"]) == (
        "B", MODEL, "Zone 1")


def test_zone_hardware_can_be_recovered_for_other_models():
    intake = fixture_intake()
    values = properties(intake)
    zone, = values["ElectricalZones"]
    zone["InverterModelName"] = "Different model"
    zone["VocColdMaxDcVoltage"] = 900
    zone["ModulesForA"] = 600
    zone["InverterCountA"] = 4
    zone["DcAcRatioA"] = 1.2
    zone["StringSizerResponse"] = '{"pmp":400}'
    values["InverterTypes"] = {"A": {"ModelName": "Different model", "MaxDcPowerKw": 75}}
    write_properties(intake, values)
    inverter, = validate_graph(derive_branch_design(empty_graph(), intake))["inverters"]
    assert (inverter["model"], inverter["max_dc_voltage"], inverter["max_ac_power_kw"]) == (
        "Different model", 900, 50)
    assert inverter["max_dc_power_kw"] == 75


def test_unknown_model_without_dc_power_keeps_main_import():
    intake = fixture_intake()
    values = properties(intake)
    model = "Model without DC power"
    values["ElectricalZones"][0]["InverterModelName"] = model
    values["InverterTypes"] = {"A": {"ModelName": model, "MaxAcPowerKw": 45}}
    write_properties(intake, values)

    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    assert [len(graph[key]) for key in ("panels", "strings", "inverters", "routes")] == [6, 2, 1, 4]
    inverter, = graph["inverters"]
    assert set(inverter) == {
        "id", "kind", "rev", "extra", "validity", "provenance", "number", "type_key", "is_l2",
        "position", "model", "mppt_count", "total_dc_inputs", "max_dc_voltage", "max_ac_power_kw",
        "is_solaredge", "input_assignments",
    }
    assert (inverter["model"], inverter["max_dc_voltage"], inverter["max_ac_power_kw"]) == (model, 1000, 45)
    assert (inverter["mppt_count"], inverter["total_dc_inputs"], inverter["is_solaredge"]) == (6, 12, False)
    insert = next(row for row in intake["inserts"] if row["handle"] == "760")
    assert inverter["position"] == pytest.approx([insert[axis] * .0254 for axis in ("x", "y")])
    strings = by_handle(graph["strings"])
    assert inverter["input_assignments"] == [
        {"string_ref": strings["738"]["id"], "mppt_letter": "a", "input_number": 0, "branch_terminal_number": 1},
        {"string_ref": strings["72C"]["id"], "mppt_letter": "a", "input_number": 1, "branch_terminal_number": 1},
    ]
    assert all(string["inverter_ref"] == inverter["id"] for string in strings.values())
    assert all(route["to_ref"] == inverter["id"] for route in graph["routes"])
    assert "assignment_requests" not in graph["extra"].get("equipment", {})


@pytest.mark.parametrize("tags", ["disagree", "without_layout"])
def test_unknown_model_without_uniform_layout_imports_without_replay(tags):
    intake = fixture_intake()
    values = properties(intake)
    model = "Model without layout"
    values["ElectricalZones"][0]["InverterModelName"] = model
    values["InverterTypes"] = {"A": {"ModelName": model, "MaxAcPowerKw": 45, "MaxDcPowerKw": 75,
                                     "NumMpptTrackers": 6, "TotalDcInputs": 12}}
    write_properties(intake, values)
    if tags == "disagree":
        xdata(intake, "72F")[1][1] = "3"
    else:
        xdata(intake, "72F")[1][1] = "0"
        xdata(intake, xdata(intake, "738")[4][1])[1][1] = "0"

    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    inverter, = graph["inverters"]
    assert len(inverter["input_assignments"]) == 2
    assert "mppt_inputs" not in inverter
    assert "assignment_requests" not in graph["extra"].get("equipment", {})


@pytest.mark.parametrize("incomplete", ["rotation", "scale"])
def test_incomplete_replay_transform_preserves_main_placement(incomplete):
    intake = fixture_intake()
    insert = next(row for row in intake["inserts"] if row["handle"] == "760")
    if incomplete == "rotation":
        del insert["rot"]
    else:
        insert["scale"][0] = 0
    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    inverter, = graph["inverters"]
    assert len(inverter["position"]) == 2
    assert "assignment_requests" not in graph["extra"].get("equipment", {})


def test_nonfinite_inverter_elevation_refuses():
    intake = fixture_intake()
    insert = next(row for row in intake["inserts"] if row["handle"] == "760")
    insert["z"] = float("inf")
    with pytest.raises(GraphValidationError) as exc:
        derive_branch_design(empty_graph(), intake)
    assert (exc.value.code, exc.value.path) == ("BRANCH_INVERTER_TYPE_MISSING", "760")


@pytest.mark.parametrize(("case", "code"), [
    ("missing", "BRANCH_RECORDS_UNAVAILABLE"),
    ("dropped", "BRANCH_RECORDS_UNAVAILABLE"),
    ("overflow", "BRANCH_RECORDS_UNAVAILABLE"),
    ("type", "BRANCH_INVERTER_TYPE_MISSING"),
    ("missing_inverter_xdata", "BRANCH_INVERTER_TYPE_MISSING"),
    ("unresolved", "BRANCH_STRING_PANEL_UNRESOLVED"),
    ("bad_chunk_count", "BRANCH_STRING_PANEL_UNRESOLVED"),
    ("duplicates", "BRANCH_DUPLICATE_STRING_MEMBERSHIP"),
    ("inblock", "BRANCH_INBLOCK_PANEL_REF_UNSUPPORTED"),
    ("l2_settings", "BRANCH_L2_UNSUPPORTED"),
    ("l2_insert", "BRANCH_L2_UNSUPPORTED"),
    ("l2_marker", "BRANCH_L2_UNSUPPORTED"),
    ("nonempty", "BRANCH_GRAPH_NOT_EMPTY"),
])
def test_typed_refusals(case, code):
    graph, intake = empty_graph(), fixture_intake()
    if case == "missing":
        del intake["leaf_records"]
    elif case == "dropped":
        intake["leaf_records_dropped"] = 1
    elif case == "overflow":
        intake["leaf_records_error"] = "too_large"
    elif case == "missing_inverter_xdata":
        xdata(intake, "760").clear()
    elif case in ("type", "l2_settings"):
        values = properties(intake)
        if case == "type":
            values["ElectricalZones"][0]["InverterModelName"] = ""
        else:
            values["UseL2Collectors"] = True
        write_properties(intake, values)
    elif case == "unresolved":
        xdata(intake, "72C")[6][1] = "BAD,393,392"
    elif case == "bad_chunk_count":
        xdata(intake, "72C")[6][1] = "LEAF_PANEL_HANDLES_CHUNKED:100000"
    elif case == "duplicates":
        xdata(intake, "738")[6][1] = "0393,394,323"
    elif case == "inblock":
        xdata(intake, "72C")[6][1] = "LEAFPANELREF:BA:0,393,392"
    elif case == "l2_insert":
        xdata(intake, "760")[0][1] = "L2"
    elif case == "l2_marker":
        xdata(intake, "760").append([1000, "FIXED_L2"])
    elif case == "nonempty":
        graph = derive_branch_design(graph, intake)
    with pytest.raises(GraphValidationError) as exc:
        derive_branch_design(graph, intake)
    assert exc.value.code == code
    if case == "duplicates":
        assert exc.value.path == "393,394"


def test_stable_output_across_input_order_and_hash_seeds():
    script = """
import json
import os
import sys
sys.path[:0] = sys.argv[1:]
from test_solar_branch_import import derive_branch_design, empty_graph, fixture_intake
intake = fixture_intake()
if os.environ["PYTHONHASHSEED"] == "42":
    intake["polylines"].reverse()
    intake["inserts"].reverse()
    intake["leaf_records"]["entities"].reverse()
print(json.dumps(derive_branch_design(empty_graph(), intake), separators=(",", ":")))
"""
    cmd = [sys.executable, "-B", "-c", script, str(SERVER), str(SERVER / "tests")]
    results = [subprocess.check_output(cmd, env={**os.environ, "PYTHONHASHSEED": seed})
               for seed in ("7", "42")]
    assert results[0] == results[1]


def solved_array():
    """Generate the S0 census distribution with independent synthetic geometry."""
    intake = {"polylines": [], "inserts": [], "leaf_records": {
        "version": 1, "entities": [], "objects": {}}}
    rows = intake["leaf_records"]["entities"]
    plans = []
    values = {
        "InstallationDesign": "Ground", "PanelLayerContains": "Panels", "InverterTypes": {},
        "NumMppt": 3, "StringPerMppt": 3, "PanelsInSequence": 19,
        "ElectricalZones": [{"Name": "Zone 1", "InverterModelName": MODEL}],
        "DesignContracts": {"Zone 1": {"TotalModules": 712, "InverterPlans": plans}},
    }

    def record(handle, values, kind="LWPOLYLINE", attribs=None):
        rows.append({"handle": handle, "type": kind, "regapps": {"LEAF": values},
                     "attribs": attribs or {}})

    next_panel = 0x1000
    ordinal = 0
    for number, (full, short) in enumerate(((9, 3), (9, 3), (10, 2), (0, 2)), 1):
        plans.append({"TypeKey": "A", "InverterNumber": number, "FullStringLength": 19,
                      "FullStringCount": full, "ShortStringLength": 18,
                      "ShortStringCount": short, "StringsPerInverter": 12})
        inverter = f"{0x9000 + number:X}"
        intake["inserts"].append({"handle": inverter, "name": "Inverter", "layer": "Inverter",
                                  "x": number, "y": -10, "z": 0, "rot": 0, "scale": [1, 1, 1]})
        record(inverter, [[1000, ""], [1000, "A"], [1070, "0"]], "INSERT", {"Number": f"A{number}"})
        for index, length in enumerate([19] * full + [18] * short):
            ordinal += 1
            handles = []
            cable = f"{0x2000 + ordinal * 8:X}"
            start, end, tag, route_start, route_end = (f"{int(cable, 16) + i:X}" for i in range(1, 6))
            letter = chr(ord("a") + index // 2)
            circuit = f"+{ordinal}/{number}{letter}"
            for offset in range(length):
                handle = f"{next_panel:X}"
                next_panel += 1
                handles.append(handle)
                x, y = 3 * offset, 3 * ordinal
                intake["polylines"].append({
                    "handle": handle, "layer": "Panels", "closed": True,
                    "pts": [[x, y], [x + 1, y], [x + 1, y + 2], [x, y + 2]],
                })
            intake["polylines"].append({"handle": cable, "pts": [[0, 3 * ordinal], [54, 3 * ordinal]]})
            record(cable, [[1000, "String"], [1000, circuit], [1005, start], [1005, end],
                           [1005, tag], [1000, str(length)], [1000, ",".join(handles)],
                           [1000, "NA"], [1040, "0"]])
            record(tag, [[1070, "6"], [1070, "2"], [1070, str(ordinal)], [1070, str(number)],
                         [1000, letter], [1070, "12"], [1070, "1"], [1070, "150"]], "MTEXT")
            for handle, marker in ((route_start, "Start Homerun"), (route_end, "End Homerun")):
                intake["polylines"].append({"handle": handle, "pts": [[0, 3 * ordinal], [number, -10]]})
                record(handle, [[1000, marker], [1000, circuit], [1005, cable], [1005, inverter],
                                [1005, tag], [1000, "NA"], [1000, "NA"], [1000, "12 AWG"], [1040, "42"]])
    write_properties(intake, values)
    return intake


def test_census_size_derivation_time_and_memory():
    before, intake = empty_graph(), solved_array()
    tracemalloc.start()
    start = time.perf_counter()
    try:
        graph = derive_branch_design(before, intake)
        elapsed = time.perf_counter() - start
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert elapsed < 2, elapsed
    assert peak < 2 * 1024 * 1024, peak
    assert validate_graph(graph) == graph
    assert [len(graph[key]) for key in ("panels", "strings", "inverters", "routes")] == [712, 38, 4, 76]
    assert [len(inverter["input_assignments"]) for inverter in graph["inverters"]] == [12, 12, 12, 2]
    plans = [inverter["extra"]["branch_plan"] for inverter in graph["inverters"]]
    assert sum(plan["string_count"] for plan in plans) == 38
    assert sum(plan["module_count"] for plan in plans) == 712


def test_census_assignments_replay_across_all_inverters():
    graph = derive_branch_design(empty_graph(), solved_array())
    assert len(graph["extra"]["equipment"]["assignment_requests"]) == 38
    assert_equipment_replays(graph)


def test_census_omits_replay_when_one_inverter_lacks_dc_power():
    intake = solved_array()
    values = properties(intake)
    model = "Model without DC power"
    values["ElectricalZones"][0]["InverterModelNameB"] = model
    values["InverterTypes"]["B"] = {"ModelName": model, "MaxDcVoltage": 1000, "MaxAcPowerKw": 45}
    values["DesignContracts"]["Zone 1"]["InverterPlans"][-1]["TypeKey"] = "B"
    write_properties(intake, values)
    xdata(intake, "9004")[1][1] = "B"
    row = next(row for row in intake["leaf_records"]["entities"] if row["handle"] == "9004")
    row["attribs"]["Number"] = "B4"

    graph = validate_graph(derive_branch_design(empty_graph(), intake))
    assert [len(graph[key]) for key in ("panels", "strings", "inverters", "routes")] == [712, 38, 4, 76]
    assert [inverter["model"] for inverter in graph["inverters"]] == [MODEL, MODEL, MODEL, model]
    assert [len(inverter["input_assignments"]) for inverter in graph["inverters"]] == [12, 12, 12, 2]
    assert all("mppt_inputs" not in inverter for inverter in graph["inverters"])
    assert "assignment_requests" not in graph["extra"].get("equipment", {})
