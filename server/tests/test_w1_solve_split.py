"""Studio solves the plugin's split rooftop groups: pieces, one call each, restitch, cut, commit."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))
sys.path.insert(0, str(SERVER / "tests"))

import leaf_cloud_client as cloud
import solar_solve_request as solve_request
import solar_solve_results as solve
from leaf_cloud_grants import CloudError, CloudGrant
from solar_design_graph import (
    GraphValidationError, deserialize_graph, serialize_graph, validate_graph,
)
from test_w1_design_graph import entity, graph  # noqa: F401
from test_solar_ground_graph_codec import b18, ground_graph  # noqa: F401


def test_project_solve_preparation_is_derived_and_read_only(graph):
    from solar_project_solve_preparation import prepare_solve
    intake = {"solar_design_graph": graph, "solar_design_graph_sha256": solve.digest(graph)}
    before = copy.deepcopy(intake)
    frame = graph["frames"][0]
    result = prepare_solve(intake, frame["id"], is_head=True)
    assert result["available"] is True
    assert result["frame_ref"] == frame["id"]
    assert result["graph_revision"] == graph["rev"]
    assert result["request"] == solve_request.build_stringer_request(
        graph, frame["id"], max_string_length=graph["settings"]["panels_in_sequence"],
        dwgname=graph["project"]["name"], full_frame=True)
    assert result["frames"][0]["panel_count"] == len(frame["panel_refs"])
    assert result["frames"][0]["committed_panel_count"] == len(frame["panel_refs"])
    assert result["frames"][0]["remaining_panel_count"] == 0
    assert "grant_ref" not in result
    assert intake == before


@pytest.mark.parametrize(("retained", "committed", "remaining"), [(1, 2, 1), (0, 0, 3)])
def test_project_solve_preparation_reports_saved_coverage(graph, retained, committed, remaining):
    from solar_project_solve_preparation import prepare_solve

    graph["strings"] = graph["strings"][:retained]
    graph["inverters"][0]["input_assignments"] = graph["inverters"][0]["input_assignments"][:retained]
    graph["routes"] = []
    graph["schedules"] = []
    solve.sync_assignments(graph)
    intake = {"solar_design_graph": graph, "solar_design_graph_sha256": solve.digest(graph)}
    before = copy.deepcopy(intake)
    result = prepare_solve(intake, None, is_head=True)
    assert result["available"] is True
    assert result["frames"][0]["committed_panel_count"] == committed
    assert result["frames"][0]["remaining_panel_count"] == remaining
    assert intake == before


def test_project_solve_preparation_refuses_stale_corrupt_and_missing_frame(graph):
    from solar_project_solve_preparation import prepare_solve
    intake = {"solar_design_graph": graph, "solar_design_graph_sha256": solve.digest(graph)}
    assert prepare_solve(intake, None, is_head=False)["reason"] == "STALE_VERSION"
    assert prepare_solve({}, None, is_head=True)["reason"] == "GRAPH_REQUIRED"
    bad = dict(intake, solar_design_graph_sha256="0" * 64)
    assert prepare_solve(bad, None, is_head=True)["reason"] == "GRAPH_DIGEST_MISMATCH"
    assert prepare_solve(intake, "missing", is_head=True)["reason"] == "MISSING_FRAME"
    choices = prepare_solve(intake, None, is_head=True)
    assert choices["available"] and "request" not in choices


@pytest.mark.parametrize("selected", [0, 1])
def test_project_solve_preparation_compact_ground_matches_expansion(graph, b18, monkeypatch, selected):
    import solar_ground_graph_codec as codec
    from solar_project_solve_preparation import prepare_solve

    compact = validate_graph(ground_graph(graph, b18, 2))
    expanded = validate_graph(codec.expand_graph(compact))
    intake = {"solar_design_graph": compact, "solar_design_graph_sha256": solve.digest(compact)}
    before = copy.deepcopy(intake)
    frame = compact["frames"][selected]
    reference = prepare_solve(
        {"solar_design_graph": expanded, "solar_design_graph_sha256": solve.digest(expanded)},
        frame["id"], is_head=True)
    assert reference["available"] is True

    # The shared accessor decodes just this group, not the other site's slots.
    decoded = []
    decode = codec.decode_slots

    def record_decode(block):
        decoded.append(block)
        return decode(block)

    with monkeypatch.context() as patch:
        patch.setattr(codec, "decode_slots", record_decode)
        matrix, geometry = solve._frame_geometry(compact, frame)
    assert len(decoded) == 1 and decoded[0] is frame["ground_slots"]
    assert len(matrix) == 1 and len(matrix[0]) == len(geometry) == 294

    def never_expand(*args, **kwargs):
        pytest.fail("Solve preparation must not expand the site")

    monkeypatch.setattr(codec, "expand_graph", never_expand)
    choices = prepare_solve(intake, None, is_head=True)
    assert choices["available"] is True and "request" not in choices
    assert choices["frames"] == reference["frames"]
    assert [choice["panel_count"] for choice in choices["frames"]] == [294, 294]
    assert [choice["committed_panel_count"] for choice in choices["frames"]] == [0, 0]
    assert [choice["remaining_panel_count"] for choice in choices["frames"]] == [294, 294]
    result = prepare_solve(intake, frame["id"], is_head=True)
    assert result["available"] is True
    assert result["request"] == reference["request"]
    assert result["graph_sha256"] == intake["solar_design_graph_sha256"]
    assert result["graph_revision"] == compact["rev"]
    wires = result["request"]["grid"]["Rows"][0]["Panels"]
    assert [wire["Id"] for wire in wires] == matrix[0]
    assert [(wire["X"], wire["Y"], wire["Angle"]) for wire in wires] == [
        geometry[ref] for ref in matrix[0]]
    binding_args = dict(expected_rev=compact["rev"], frame_ref=frame["id"],
                        tenant_id="fixture-tenant", job_id="preparation-job",
                        request_model=solve_request.FrameStringerRequest)
    binding = solve.bind_request(compact, result["request"], **binding_args)
    assert binding["graph_sha256"] == intake["solar_design_graph_sha256"]
    for field in ("X", "Y", "Angle"):
        tampered = copy.deepcopy(result["request"])
        tampered["grid"]["Rows"][0]["Panels"][0][field] += 1.0
        with pytest.raises(GraphValidationError, match="SOLVE_GRID_MISMATCH"):
            solve.bind_request(compact, tampered, **binding_args)
    assert prepare_solve(intake, None, is_head=False)["reason"] == "STALE_VERSION"
    bad = dict(intake, solar_design_graph_sha256="0" * 64)
    assert prepare_solve(bad, frame["id"], is_head=True)["reason"] == "GRAPH_DIGEST_MISMATCH"
    assert prepare_solve(intake, "missing", is_head=True)["reason"] == "MISSING_FRAME"
    assert intake == before


FIXTURES = SERVER / "tests/fixtures"
RECORD = json.loads((FIXTURES / "w1_rooftop_split_groups.json").read_text(encoding="utf-8"))
GROUPS = RECORD["groups"]
MAX_STRING_LENGTH = RECORD["max_string_length"]
DWG = "rooftop-demo"
TENANT = "fixture-tenant"
JOB = "split-job"
_BUILT = {}


def builtin(name):
    spec = importlib.util.spec_from_file_location(name, SERVER / "builtins" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


commit = builtin("solar_commit_solve")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail("offline network forbidden")
    monkeypatch.setattr(cloud.requests.sessions.Session, "request", refuse)


def group_graph(base, group):
    """A graph whose one frame is the recorded group, cell for cell."""
    result = copy.deepcopy(base)
    frame = result["frames"][0]
    panels, handles, matrix = [], {}, []
    for r, row in enumerate(group["group_grid"]):
        cells = []
        for c, handle in enumerate(row):
            ref = None
            x, y = 1.1 * c, -2.1 * r
            if handle is not None:
                panel = entity("panel", len(panels) + 1, frame_ref=frame["id"],
                               matrix_cell={"row": r, "col": c}, centre=[x, y], angle=0.0,
                               assignment={"string_ref": None, "seq": None})
                panels.append(panel)
                ref = panel["id"]
                handles[ref] = handle
            cells.append({"code": "panel" if ref else "empty", "panel_ref": ref, "seq": None,
                          "inverter_id": None, "string_input_number": None,
                          "x": x, "y": y, "angle": 0.0})
        matrix.append(cells)
    width = len(matrix[0])
    frame.update(panel_refs=[p["id"] for p in panels], module_rows=len(matrix),
                 module_columns=width, module_slots=len(matrix) * width, matrix=matrix,
                 sequences=[], panel_assignments=[
                     {"panel_ref": p["id"], "string_ref": None, "seq": None,
                      "inverter_id": None, "string_input_number": None} for p in panels])
    result.update(panels=panels, strings=[], inverters=[], routes=[], schedules=[])
    result["electrical_zones"][0]["panel_refs"] = frame["panel_refs"][:]
    return validate_graph(result), handles


def built(base, group):
    """Graph, handle map and split piece requests, computed once per group."""
    key = group["group_block"]
    if key not in _BUILT:
        solved, handles = group_graph(base, group)
        pieces = solve_request.build_split_requests(
            solved, solved["frames"][0]["id"], max_string_length=MAX_STRING_LENGTH,
            dwgname=DWG)
        _BUILT[key] = (solved, handles, pieces)
    return copy.deepcopy(_BUILT[key])


def bind(solved, pieces, split_state=None):
    return solve.bind_split_request(
        solved, pieces, expected_rev=solved["rev"], frame_ref=solved["frames"][0]["id"],
        tenant_id=TENANT, job_id=JOB, split_state=split_state or {"jogs": 1, "depth": 10})


@pytest.mark.parametrize("count,depth,jogs,should_split", [
    (24, 10, 1, False), (294, 10, 1, True), (294, 1, 2, True),
])
def test_compact_ground_split_matches_canonical_expansion(
        graph, b18, monkeypatch, count, depth, jogs, should_split):
    import solar_ground_graph_codec as codec

    compact = ground_graph(graph, b18, 2)
    frame = compact["frames"][0]
    table = codec.decode_slots(frame["ground_slots"])
    centres = [list(table.centres[2 * col:2 * col + 2]) for col in range(count)]
    centres[0] = [-0.0, -0.0]
    angle = -0.0 if count == 24 else table.angle
    frame["ground_slots"] = codec.encode_slots(table.ids[:count], centres, angle, table.panel)
    frame.update(module_columns=count, module_slots=count)
    frame["tracker"]["module_slots"] = count
    compact = validate_graph(compact)
    expanded = validate_graph(codec.expand_graph(compact))
    before = copy.deepcopy(compact)
    ref = frame["id"]
    args = dict(max_string_length=21)
    expected_grid = solve_request.frame_split_grid(expanded, ref, **args)
    expected_route = solve_request.needs_split_solve(expanded, ref, **args)
    expected_pieces = solve_request.build_split_requests(
        expanded, ref, **args, dwgname=DWG, depth=depth, jogs=jogs)
    assert expected_route is should_split

    def no_site_materialization(*args, **kwargs):
        pytest.fail("Split routing and piece validation must read only the selected frame")

    decoded = []
    decode = codec.decode_slots

    def selected_decode(block):
        decoded.append(block)
        assert block is compact["frames"][0]["ground_slots"]
        return decode(block)

    with monkeypatch.context() as patch:
        patch.setattr(codec, "expand_graph", no_site_materialization)
        patch.setattr(codec, "decode_graph_slots", no_site_materialization)
        patch.setattr(codec, "decode_slots", selected_decode)
        assert solve_request.frame_split_grid(compact, ref, **args) == expected_grid
        assert solve_request.needs_split_solve(compact, ref, **args) is expected_route
        pieces = solve_request.build_split_requests(
            compact, ref, **args, dwgname=DWG, depth=depth, jogs=jogs)
        assert cloud.canonical_bytes(pieces) == cloud.canonical_bytes(expected_pieces)
        solve._frame_pieces(compact, ref, pieces)
    assert decoded
    assert b"-0.0" not in cloud.canonical_bytes(pieces)

    state = {"jogs": jogs, "depth": depth}
    binding = bind(compact, pieces, state)
    assert binding["pieces"] == bind(expanded, expected_pieces, state)["pieces"]
    # Check binding independently of generation: saved identities, coordinates,
    # row/column placement and complete coverage must all survive serialization.
    for field in ("X", "Y", "Angle", "Id", "row_indices", "column", "coverage", "duplicate"):
        bad = copy.deepcopy(pieces)
        cells = bad[0]["request"]["grid"]["Rows"][0]["Panels"]
        wire = next(cell for cell in cells if cell["Code"] == 1)
        if field in ("X", "Y", "Angle"):
            wire[field] += 1.0
        elif field == "Id":
            wire["Id"] = expanded["frames"][1]["panel_refs"][0]
        elif field == "row_indices":
            bad[0]["row_indices"] = [1]
        elif field == "column":
            a, b = [i for i, cell in enumerate(cells) if cell["Code"] == 1][:2]
            cells[a], cells[b] = cells[b], cells[a]
        elif field == "coverage":
            wire.update(Code=0, Id="")
        else:
            bad.append(copy.deepcopy(bad[0]))
        with pytest.raises(GraphValidationError, match="SOLVE_GRID_MISMATCH"):
            solve._frame_pieces(compact, ref, bad)
        with pytest.raises(GraphValidationError, match="SOLVE_GRID_MISMATCH"):
            bind(compact, bad, state)
    assert compact == before


def test_rooftop_split_routing_does_not_gather_panel_geometry(graph, monkeypatch):
    ref = graph["frames"][0]["id"]
    expected = solve_request.needs_split_solve(graph, ref, max_string_length=14)

    def no_geometry(*args, **kwargs):
        pytest.fail("Rooftop split routing only needs the frame's cell identities")

    monkeypatch.setattr(solve_request, "_frame_geometry", no_geometry)
    assert solve_request.needs_split_solve(graph, ref, max_string_length=14) is expected


def layout(piece, handles):
    grid = piece["request"]["grid"]
    return {"cells": [[handles[wire["Id"]] if wire["Code"] == 1 else None
                       for wire in row["Panels"]] for row in grid["Rows"]],
            "sequences": grid["Sequences"], "row_indices": piece["row_indices"]}


def replay_recorded_piece_without_echo_check(result, params, tenant_id, job_id):
    """TEST ONLY stand-in for leaf_cloud_client.piece_proposal_provenance.

    The recorded answers were made for the plugin's own requests (drawing
    handles, no geometry, reduced fields), so the strict response model and the
    final_grid echo of Studio's request cannot hold for them. Everything else
    about the envelope (job, tenant, request hash) is still checked here.
    """
    request = cloud.validate_piece_params(params).request
    request_hash = hashlib.sha256(cloud.canonical_bytes(request.wire_payload())).hexdigest()
    if (result["job_id"] != job_id or result["tenant_id"] != tenant_id
            or result["request_sha256"] != request_hash):
        raise ValueError("replayed envelope does not bind")
    info = result["proposal"]["data"]["best_result"]["info"]
    return {"execution_mode": "leaf_cloud_service", "solver": result["solver"],
            "request_sha256": request_hash, "response_sha256": result["response_sha256"],
            "partial_beam": "sequence_length" not in info}


def recorded_envelopes(binding, group, handles):
    """The recorded piece answers, replayed by piece order, with handles as panel ids."""
    to_ref = {handle.upper(): ref for ref, handle in handles.items()}
    envelopes = []
    for index, (piece, response) in enumerate(zip(binding["pieces"], group["responses"])):
        answer = copy.deepcopy(response)
        for row in answer["data"]["final_grid"]["Rows"]:
            for cell in row["Panels"]:
                if cell["Code"] == 1:
                    cell["Id"] = to_ref[cell["Id"].upper()]
        request = cloud.PieceStringerRequest.model_validate(piece["request"])
        envelopes.append({
            "schema_version": "leaf.solar-proposal.v1",
            "job_id": solve.piece_job_id(JOB, index), "tenant_id": TENANT,
            "drawing_changed": False,
            "request_sha256": hashlib.sha256(
                cloud.canonical_bytes(request.wire_payload())).hexdigest(),
            "response_sha256": hashlib.sha256(cloud.canonical_bytes(answer)).hexdigest(),
            "solver": {"endpoint": cloud.SOLVER_URL, "adapter_version": "1.0.0"},
            "proposal": answer, "visited_path": [],
        })
    return envelopes


@pytest.mark.parametrize("group", GROUPS, ids=lambda g: f"{g['group_block']}-{g['panel_count']}")
def test_split_requests_reproduce_recorded_pieces(graph, group):
    solved, handles, pieces = built(graph, group)
    frame_ref = solved["frames"][0]["id"]
    assert solve_request.needs_split_solve(solved, frame_ref, max_string_length=MAX_STRING_LENGTH)
    assert [layout(piece, handles) for piece in pieces] == group["pieces"]
    panels = {p["id"]: p for p in solved["panels"]}
    for piece in pieces:
        grid = piece["request"]["grid"]
        assert grid["Modify"] == [] and grid["Dwgname"] == DWG
        for row in grid["Rows"]:
            for wire in row["Panels"]:
                if wire["Code"] == 1:
                    panel = panels[wire["Id"]]
                    assert [wire["X"], wire["Y"], wire["Angle"]] == panel["centre"] + [panel["angle"]]
                else:
                    assert wire["Id"] == ""
    binding = bind(solved, pieces)
    assert [p["row_indices"] for p in binding["pieces"]] == [p["row_indices"] for p in group["pieces"]]


@pytest.mark.parametrize("group", GROUPS, ids=lambda g: f"{g['group_block']}-{g['panel_count']}")
def test_replayed_pieces_commit_the_plugin_strings(graph, group, monkeypatch):
    monkeypatch.setattr(solve, "piece_proposal_provenance", replay_recorded_piece_without_echo_check)
    solved, handles, pieces = built(graph, group)
    before = copy.deepcopy(solved)
    binding = bind(solved, pieces)
    candidate = solve.complete_split_search(solved, binding, recorded_envelopes(binding, group, handles))
    assert candidate["accepted"] is False
    if group["group_block"] == "A5FA":
        # Preserve the historical order evidence, while refusing its known long jumps.
        merged = solve.restitch([p["proposal"] for p in candidate["proposals"]],
                                [piece["row_indices"] for piece in pieces])
        strings = [[{key.upper(): value for key, value in handles.items()}[ref].upper() for ref in refs]
                   for refs in solve.ordered_strings(merged)]
        assert len(strings) == len(group["plugin_strings"])
        assert sorted(strings) == sorted(group["plugin_strings"])
        assert sum(map(len, strings)) == group["panel_count"]
        with pytest.raises(GraphValidationError, match="DISCONTIGUOUS_SOLVE_STRING"):
            commit.commit_solve(solved, {"expected_rev": solved["rev"]}, candidate=candidate)
        assert solved == before
        return
    result = commit.commit_solve(solved, {"expected_rev": solved["rev"]}, candidate=candidate)
    assert solved == before and result["rev"] == solved["rev"] + 1
    reopened = deserialize_graph(serialize_graph(result))
    strings = [[handles[ref].upper() for ref in s["ordered_panel_refs"]] for s in reopened["strings"]]
    assert len(strings) == len(group["plugin_strings"])
    assert sorted(strings) == sorted(group["plugin_strings"])
    assert sum(map(len, strings)) == group["panel_count"]
    assert reopened["extra"]["solve_coverage"] == {
        "duplicate_panel_refs": [], "unassigned_panel_refs": []}
    by_id = {p["id"]: p for p in reopened["panels"]}
    for string in reopened["strings"]:
        refs = string["ordered_panel_refs"]
        assert string["module_count"] == len(refs)
        assert string["extra"]["polarity"]["negative_panel_ref"] == refs[0]
        assert string["extra"]["polarity"]["positive_panel_ref"] == refs[-1]
        for seq, ref in enumerate(refs):
            assert by_id[ref]["assignment"] == {"string_ref": string["id"], "seq": seq}
    record = reopened["frames"][0]["extra"]["solve"]
    assert record["initial_complete"] is True and record["job_id"] == JOB
    assert [p["partial_beam"] for p in record["split"]["pieces"]] == [
        "sequence_length" not in r["data"]["best_result"]["info"] for r in group["responses"]]
    assert [p["row_indices"] for p in record["split"]["pieces"]] == [
        p["row_indices"] for p in group["pieces"]]


def test_partial_beam_group_is_recorded():
    assert sum("sequence_length" not in r["data"]["best_result"]["info"]
               for g in GROUPS for r in g["responses"]) == 1


def real_piece():
    request = json.loads((FIXTURES / "w1_stringer_request_4x6.json").read_text())
    response = json.loads((FIXTURES / "w1_stringer_response_real.json").read_text())
    return {"grant_ref": "fixture-grant", "request": request}, response


def as_partial_beam(response):
    """Reduce a full answer to the fallback shape the service sends (measured live 2026-09-22):
    best_result carries only info, and data drops its second-pass fields for a message."""
    partial = copy.deepcopy(response)
    data = partial["data"]
    for field in ("gumbel_summary", "first_pass_best_distance", "improvement", "second_pass_triggered"):
        data.pop(field, None)
    data["best_result"] = {"info": {"distance_total": 0.0}}
    data["message"] = "Used engine finalizer result (partial beam)"
    return partial


def test_client_accepts_the_partial_beam_only_for_pieces(monkeypatch):
    params, response = real_piece()
    partial = as_partial_beam(response)
    answers = {"raw": cloud.canonical_bytes(partial)}
    monkeypatch.setattr(cloud, "resolve_grant", lambda *args: CloudGrant(TENANT, ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *args: answers["raw"])
    with pytest.raises(CloudError):
        cloud.proposal(params, TENANT, "job")
    result = cloud.piece_proposal(params, TENANT, "job")
    assert result["visited_path"] == []
    proof = cloud.piece_proposal_provenance(result, params, TENANT, "job")
    assert proof["partial_beam"] is True
    with pytest.raises(ValueError):
        cloud.piece_proposal_provenance(result, params, TENANT, "other-job")
    answers["raw"] = cloud.canonical_bytes(response)
    full = cloud.piece_proposal(params, TENANT, "job")
    assert full["visited_path"] == cloud.proposal(params, TENANT, "job")["visited_path"]
    assert cloud.piece_proposal_provenance(full, params, TENANT, "job")["partial_beam"] is False


def test_client_keeps_echo_and_refuses_plugin_failed_pieces(monkeypatch):
    params, response = real_piece()
    partial = as_partial_beam(response)
    answers = {}
    monkeypatch.setattr(cloud, "resolve_grant", lambda *args: CloudGrant(TENANT, ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *args: answers["raw"])
    moved = copy.deepcopy(partial)
    moved["data"]["final_grid"]["Rows"][0]["Panels"][0]["X"] = 99.0
    answers["raw"] = cloud.canonical_bytes(moved)
    with pytest.raises(CloudError) as refused:
        cloud.piece_proposal(params, TENANT, "job")
    assert refused.value.classification == "cloud_response_invalid"
    for change in ({"total_valid_solutions": 0}, {"message": "No valid solutions found"}):
        failed = copy.deepcopy(partial)
        failed["data"].update(change)
        answers["raw"] = cloud.canonical_bytes(failed)
        with pytest.raises(CloudError) as refused:
            cloud.piece_proposal(params, TENANT, "job")
        assert refused.value.classification == "cloud_piece_failed"


LIVE = json.loads((FIXTURES / "w1_piece_live_responses.json").read_text(encoding="utf-8"))
PARTIAL_BEAM_MESSAGE = "Used engine finalizer result (partial beam)"


def live_piece(kind, monkeypatch, response=None):
    """One live-run piece call (request and answer) served from the fixture, no network."""
    raw = cloud.canonical_bytes(LIVE[kind]["response"] if response is None else response)
    monkeypatch.setattr(cloud, "resolve_grant", lambda *args: CloudGrant(TENANT, ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *args: raw)
    return {"grant_ref": "fixture-grant", "request": LIVE[kind]["request"]}


def test_live_fixture_is_the_measured_pair():
    assert LIVE["source"].startswith("live stringer, 2026-09-22")
    assert list(LIVE["partial"]["response"]["data"]["best_result"]) == ["info"]
    assert LIVE["partial"]["response"]["data"]["best_result"]["info"] == {"distance_total": 0}
    assert LIVE["partial"]["response"]["data"]["message"] == PARTIAL_BEAM_MESSAGE
    assert len(LIVE["partial"]["request"]["grid"]["Rows"]) == 9
    assert set(cloud.BestResult.model_fields) <= set(LIVE["full"]["response"]["data"]["best_result"])
    assert "message" not in LIVE["full"]["response"]["data"]


def test_live_partial_beam_piece_is_accepted_with_no_path(monkeypatch):
    params = live_piece("partial", monkeypatch)
    result = cloud.piece_proposal(params, TENANT, "job")
    assert result["visited_path"] == []
    assert result["proposal"]["data"]["best_result"] == {"info": {"distance_total": 0.0}}
    assert result["proposal"]["data"]["message"] == PARTIAL_BEAM_MESSAGE
    assert result["response_sha256"] == hashlib.sha256(
        cloud.canonical_bytes(LIVE["partial"]["response"])).hexdigest()
    proof = cloud.piece_proposal_provenance(result, params, TENANT, "job")
    assert proof["partial_beam"] is True
    with pytest.raises(ValueError):
        cloud.piece_proposal_provenance(result, params, TENANT, "other-job")


def test_live_full_piece_keeps_every_whole_frame_check(monkeypatch):
    params = live_piece("full", monkeypatch)
    result = cloud.piece_proposal(params, TENANT, "job")
    panels = sum(p["Code"] == 1 for row in LIVE["full"]["request"]["grid"]["Rows"] for p in row["Panels"])
    assert len(result["visited_path"]) == panels == 111
    assert len({tuple(cell) for cell in result["visited_path"]}) == panels
    assert result["proposal"]["data"]["message"] is None
    proof = cloud.piece_proposal_provenance(result, params, TENANT, "job")
    assert proof["partial_beam"] is False
    assert result["visited_path"] == cloud.proposal(params, TENANT, "job")["visited_path"]


def test_live_partial_beam_is_refused_for_a_whole_frame(monkeypatch):
    params = live_piece("partial", monkeypatch)
    with pytest.raises(CloudError) as refused:
        cloud.proposal(params, TENANT, "job")
    assert refused.value.classification == "cloud_response_invalid"
    piece = cloud.piece_proposal(params, TENANT, "job")
    with pytest.raises(ValueError):
        cloud.proposal_provenance(piece, params, TENANT, "job")


@pytest.mark.parametrize("best_result", [
    {}, {"distance_total": 0}, {"info": {}}, {"info": {"distance_total": 0, "steps_taken": 1}},
], ids=["empty", "no-info", "empty-info", "hybrid-info"])
def test_best_result_with_neither_shape_is_refused(monkeypatch, best_result):
    body = copy.deepcopy(LIVE["partial"]["response"])
    body["data"]["best_result"] = best_result
    params = live_piece("partial", monkeypatch, body)
    with pytest.raises(CloudError) as refused:
        cloud.piece_proposal(params, TENANT, "job")
    assert refused.value.classification == "cloud_response_invalid"


@pytest.mark.parametrize("field", sorted(cloud.BestResult.model_fields))
def test_full_answer_missing_a_required_field_is_refused(monkeypatch, field):
    body = copy.deepcopy(LIVE["full"]["response"])
    del body["data"]["best_result"][field]
    params = live_piece("full", monkeypatch, body)
    with pytest.raises(CloudError) as refused:
        cloud.piece_proposal(params, TENANT, "job")
    assert refused.value.classification == "cloud_response_invalid"


def test_piece_request_keeps_raw_rows_but_the_wire_grid_is_capped(graph):
    _, _, pieces = built(graph, GROUPS[0])
    request = pieces[0]["request"]
    assert len(request["grid"]["Rows"]) == 31
    cloud.PieceStringerRequest.model_validate(request)
    with pytest.raises(ValueError):
        cloud.StringerRequest.model_validate(request)
    column = {"grid": {"Dwgname": DWG, "Sequences": [11, 10, 1, 2], "Modify": [], "Rows": [
        {"Panels": [{"Code": 1, "Id": f"p{r}", "Seq": 0, "InverterId": -1,
                     "StringInputNumber": 0, "X": 0.0, "Y": float(r), "Angle": 0.0}]}
        for r in range(31)]}}
    with pytest.raises(ValueError):
        cloud.PieceStringerRequest.model_validate(column)


def test_binding_refuses_misplaced_duplicate_or_missing_piece_cells(graph):
    solved, _, pieces = built(graph, GROUPS[3])
    bind(solved, pieces)
    moved = copy.deepcopy(pieces)
    wires = [w for row in moved[0]["request"]["grid"]["Rows"] for w in row["Panels"] if w["Code"] == 1]
    wires[0]["Id"], wires[1]["Id"] = wires[1]["Id"], wires[0]["Id"]
    shifted = copy.deepcopy(pieces)
    shifted[0]["row_indices"] = shifted[0]["row_indices"][1:] + shifted[0]["row_indices"][:1]
    for defect in (moved, shifted, pieces[:-1], pieces + pieces[:1], []):
        with pytest.raises(GraphValidationError, match="SOLVE_GRID_MISMATCH"):
            bind(solved, defect)
    with pytest.raises(GraphValidationError, match="INVALID_SOLVE_BINDING"):
        bind(solved, pieces, {"jogs": 3, "depth": 10})


def test_retry_loop_escalates_jogs_then_depth_then_gives_up(graph, monkeypatch):
    solved, _, _ = built(graph, GROUPS[3])
    seen, calls = [], []
    real = solve_request.split_group

    def spy(grid, *, depth=10, jogs=1):
        seen.append((jogs, depth))
        return real(grid, depth=depth, jogs=jogs)

    def fail(index, piece):
        calls.append(index)
        return None

    monkeypatch.setattr(solve_request, "split_group", spy)
    with pytest.raises(GraphValidationError, match="SPLIT_SOLVE_EXHAUSTED"):
        solve_request.solve_split_frame(solved, solved["frames"][0]["id"],
                                        max_string_length=MAX_STRING_LENGTH, dwgname=DWG,
                                        solve_piece=fail)
    assert seen == [(1, 10), (2, 10), (2, 1), (2, 0)]
    assert calls.count(0) == 4


def test_retry_loop_returns_the_first_round_where_every_piece_succeeds(graph):
    solved, _, pieces = built(graph, GROUPS[3])
    rounds = []
    good = {"data": {"final_grid": {}, "best_result": {}}}

    def flaky(index, piece):
        if index == 0:
            rounds.append(piece)
        if len(rounds) == 1 and index == 1:
            return {"proposal": {"data": dict(good["data"], total_valid_solutions=0)}}
        return {"proposal": good}

    out = solve_request.solve_split_frame(solved, solved["frames"][0]["id"],
                                          max_string_length=MAX_STRING_LENGTH, dwgname=DWG,
                                          solve_piece=flaky)
    assert len(rounds) == 2
    assert out["split_state"] == {"jogs": 2, "depth": 10}
    assert len(out["proposals"]) == len(out["pieces"])
    binding = bind(solved, out["pieces"], out["split_state"])
    assert binding["split_state"] == {"jogs": 2, "depth": 10}


def test_commit_refuses_a_piece_the_plugin_would_retry(graph, monkeypatch):
    monkeypatch.setattr(solve, "piece_proposal_provenance", replay_recorded_piece_without_echo_check)
    group = GROUPS[3]
    solved, handles, pieces = built(graph, group)
    binding = bind(solved, pieces)
    envelopes = recorded_envelopes(binding, group, handles)
    envelopes[1]["proposal"]["data"]["total_valid_solutions"] = 0
    candidate = solve.complete_split_search(solved, binding, envelopes)
    with pytest.raises(GraphValidationError, match="SPLIT_PIECE_FAILED"):
        commit.commit_solve(solved, {"expected_rev": solved["rev"]}, candidate=candidate)


def test_split_candidate_is_refused_after_the_graph_moves(graph, monkeypatch):
    monkeypatch.setattr(solve, "piece_proposal_provenance", replay_recorded_piece_without_echo_check)
    group = GROUPS[3]
    solved, handles, pieces = built(graph, group)
    binding = bind(solved, pieces)
    candidate = solve.complete_split_search(solved, binding, recorded_envelopes(binding, group, handles))
    moved = copy.deepcopy(solved)
    moved["source_hash"] = "b" * 64
    with pytest.raises(GraphValidationError):
        commit.commit_solve(moved, {"expected_rev": moved["rev"]}, candidate=candidate)


def test_unsplit_frame_keeps_the_single_request_path(graph):
    assert not solve_request.needs_split_solve(
        graph, graph["frames"][0]["id"], max_string_length=MAX_STRING_LENGTH)


def synthetic_response(request):
    """A contract-valid answer calculated from this piece, without fixture routes."""
    grid = copy.deepcopy(request.wire_payload()["grid"])
    cells = [(r, c) for r, row in enumerate(grid["Rows"])
             for c in (range(len(row["Panels"])) if r % 2 == 0
                       else reversed(range(len(row["Panels"])))) if row["Panels"][c]["Code"] == 1]
    for seq, (r, c) in enumerate(cells, 1):
        grid["Rows"][r]["Panels"][c]["Seq"] = seq
    lengths, counts = request.grid.Sequences
    sizes = [length for length, count in zip(lengths, counts) for _ in range(count)]
    info = dict(steps_taken=len(cells), sequence_length=sizes, num_panels=float(len(cells)),
        visited_path=[[r + 1, c + 1] for r, c in reversed(cells)], steps_taken_in_string=0,
        horizontal_movements=0, vertical_movements=0, invalid_vertical_movements=0,
        distance_total=0.0, vertical_sequential=0, diagonal_movements=0,
        allow_one_gap_hops=False, max_gap_hop=0, gap_hop_movements=0, vertical_temp=0,
        remaining_string_length=0, sequence_length_index=0, str_length_state_index=0,
        terminated=True, last_agent_x=1, last_agent_y=1)
    return {"status": "completed", "job_id": "synthetic-result", "data": {
        "status": "completed", "best_result": dict(last_action=0, terminated=True, info=info,
            beam_idx=0, grid_id="synthetic-result", model_id="synthetic", gumbel_scale=0.0,
            string_start_split_count=0, model="synthetic"), "final_grid": grid,
        "model_used": "synthetic", "gumbel_scale_used": 0.0, "distance_total": 0.0,
        "total_valid_solutions": 1, "gumbel_summary": {}, "first_pass_best_distance": 0.0,
        "improvement": None, "second_pass_triggered": False}}


@pytest.mark.parametrize("panel_count,limits", [
    (24, (17,)), (294, (17,)), (294, (17, 16)),
], ids=["unsplit", "split", "replace"])
def test_compact_ground_commit_matches_expanded_graph(
        graph, b18, monkeypatch, panel_count, limits):
    import solar_ground_graph_codec as codec

    compact = ground_graph(graph, b18, 2)
    frame = compact["frames"][0]
    table = codec.decode_slots(frame["ground_slots"])
    centres = [list(table.centres[i:i + 2]) for i in range(0, 2 * panel_count, 2)]
    frame["ground_slots"] = codec.encode_slots(
        table.ids[:panel_count], centres, table.angle, table.panel)
    frame.update(module_columns=panel_count, module_slots=panel_count)
    frame["tracker"]["module_slots"] = panel_count
    compact = validate_graph(compact)
    expanded = validate_graph(codec.expand_graph(compact))
    frame_ref = frame["id"]
    other_frame = copy.deepcopy(compact["frames"][1])
    monkeypatch.setattr(cloud, "resolve_grant", lambda *args: CloudGrant(TENANT, ""))
    def wire_response(request, *args):
        return cloud.canonical_bytes(synthetic_response(request))

    monkeypatch.setattr(cloud, "post_stringer", wire_response)

    def commit(saved_graph, maximum):
        binding_args = dict(expected_rev=saved_graph["rev"], frame_ref=frame_ref,
                            tenant_id=TENANT, job_id=JOB)
        if solve_request.needs_split_solve(saved_graph, frame_ref, max_string_length=maximum):
            pieces = solve_request.build_split_requests(
                saved_graph, frame_ref, max_string_length=maximum, dwgname=DWG)
            binding = solve.bind_split_request(
                saved_graph, pieces, split_state={"depth": 10, "jogs": 1}, **binding_args)
            proposals = [
                cloud.piece_proposal({"grant_ref": "receipt-validation", "request": piece["request"]},
                                     TENANT, solve.piece_job_id(JOB, index))
                for index, piece in enumerate(pieces)
            ]
            candidate = solve.complete_split_search(saved_graph, binding, proposals)
            return solve.accept_split_candidate(saved_graph, candidate, expected_rev=saved_graph["rev"])

        request = solve_request.build_stringer_request(
            saved_graph, frame_ref, max_string_length=maximum, dwgname=DWG)
        binding = solve.bind_request(saved_graph, request, **binding_args)
        proposal = cloud.proposal({"grant_ref": "receipt-validation", "request": request}, TENANT, JOB)
        candidate = solve.complete_search(saved_graph, binding, proposal)
        return solve.accept_candidate(saved_graph, candidate, expected_rev=saved_graph["rev"])

    def published_geometry(saved_graph):
        return [(s["ordered_panel_refs"], s["route"], s["length_ft"]) for s in saved_graph["strings"]]

    for maximum in limits:
        previous = copy.deepcopy(compact)
        committed = commit(compact, maximum)
        expanded = commit(expanded, maximum)
        assert compact == previous
        assert committed["parent_rev"] == compact["rev"]
        assert committed["frames"][0]["ground_slots"] == frame["ground_slots"]
        assert committed["frames"][1] == other_frame
        assert published_geometry(committed) == published_geometry(expanded)
        memberships = [ref for string in committed["strings"] for ref in string["ordered_panel_refs"]]
        assert sorted(memberships) == sorted(table.ids[:panel_count])
        assert all(s["module_count"] <= maximum for s in committed["strings"])
        if previous["strings"]:
            assert published_geometry(committed) != published_geometry(previous)
            assert committed["strings"][0]["id"] == previous["strings"][0]["id"]
        compact = committed


@pytest.fixture
def sequenced_piece():
    params, _ = real_piece()
    source = params["request"]["grid"]
    cells = copy.deepcopy(source["Rows"][0]["Panels"][:3])
    blank = dict(cells[0], Code=0, Id="", Seq=0, X=0.0, Y=0.0, Angle=0.0)
    source.update(Sequences=[[3, 0], [1, 0]], Rows=[
        {"Panels": cells[:2]}, {"Panels": [cells[2], blank]},
    ])
    request = cloud.validate_piece_params(params).request
    return params, synthetic_response(request)


@pytest.mark.parametrize("partial", [False, True], ids=["full", "partial"])
@pytest.mark.parametrize("sequence", [0, -1], ids=["zero", "negative"])
def test_piece_refuses_required_nonpositive_sequence(sequenced_piece, monkeypatch, partial, sequence):
    params, response = sequenced_piece
    if partial:
        response = as_partial_beam(response)
    response["data"]["final_grid"]["Rows"][0]["Panels"][0]["Seq"] = sequence
    before = copy.deepcopy(response)
    monkeypatch.setattr(cloud, "resolve_grant", lambda *args: CloudGrant(TENANT, ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *args: cloud.canonical_bytes(response))
    with pytest.raises(CloudError) as refused:
        cloud.piece_proposal(params, TENANT, "job")
    assert refused.value.classification == "cloud_response_invalid"
    assert response == before


@pytest.mark.parametrize("partial", [False, True], ids=["full", "partial"])
def test_piece_keeps_positive_members_and_zero_blank(sequenced_piece, monkeypatch, partial):
    params, response = sequenced_piece
    if partial:
        response = as_partial_beam(response)
    before = copy.deepcopy(response)
    monkeypatch.setattr(cloud, "resolve_grant", lambda *args: CloudGrant(TENANT, ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *args: cloud.canonical_bytes(response))
    result = cloud.piece_proposal(params, TENANT, "job")
    proof = cloud.piece_proposal_provenance(result, params, TENANT, "job")
    assert proof["partial_beam"] is partial
    assert len(result["visited_path"]) == (0 if partial else 3)
    grid = result["proposal"]["data"]["final_grid"]
    assert grid["Rows"][1]["Panels"][1]["Code"] == 0
    assert grid["Rows"][1]["Panels"][1]["Seq"] == 0
    assert response == before


class PieceStore:
    """Unit protocol double. The PostgreSQL suite proves durable concurrency."""
    def __init__(self):
        self.rows = {}

    def _lock(self, conn, args):
        scope = next(scope for scope in self.rows
                     if isinstance(scope, self.PieceExchangeScope)
                     and scope.job_id == args["job_id"] and scope.piece_index == args["piece_index"])
        return None, copy.deepcopy(self.rows[scope].exchange)

    def _write(self, conn, sql, args):
        assert sql == self.BEGIN_SEND_SQL
        assert args["send_protocol"] is None and args["send_principal_sha256"] is None
        scope = next(scope for scope in self.rows
                     if isinstance(scope, self.PieceExchangeScope)
                     and scope.job_id == args["job_id"] and scope.piece_index == args["piece_index"])
        return self.begin_send(scope, self.JobAttempt(args["worker"], args["attempt"]))

    def __getattr__(self, name):
        from leaf_platform import project_solve_store as real
        from test_w1c_solve_proposal import Store
        if name not in {"get_exchange", "prepare_exchange", "resume_exchange", "begin_send",
                "capture_response", "complete_exchange", "refuse_exchange", "record_outcome_unknown"}:
            return getattr(real, name)

        def operation(scope, *args, **kwargs):
            row = self.rows.setdefault(scope, Store())
            if name == "capture_response":
                kwargs.pop("conn", None)
            result = getattr(row, name)(scope, *args, **kwargs)
            if name == "prepare_exchange" and isinstance(scope, real.PieceExchangeScope):
                row.exchange.update(piece_index=scope.piece_index, source_hash=scope.source_hash)
                result = copy.deepcopy(row.exchange)
            return result
        return operation

    def read_completed_piece_exchange(self, scope, *, conn):
        if scope not in self.rows:
            raise self.ExchangeNotFound()
        return self.rows[scope].read_completed_exchange(conn=conn)

    def read_completed_exchange(self, org, project, drawing, job, *, conn):
        scope = self.ExchangeScope(org, project, drawing, job)
        return self.rows[scope].read_completed_exchange(conn=conn)

    def complete_split_manifest(self, scope, lease, **values):
        row = self.rows[scope]
        if row.exchange["state"] == "completed":
            assert all(row.exchange[key] == value for key, value in values.items())
        else:
            row.begin_send(scope, lease)
            row.capture_response(scope, lease, **{key: value for key, value in values.items()
                if key.startswith("response_") or key.startswith("solver_")})
            row.complete_exchange(scope, lease, **{key: value for key, value in values.items()
                if key.startswith("candidate_") or key.startswith("proof_")})
        return copy.deepcopy(row.exchange)


@pytest.mark.parametrize("revision_delta,drop_sizing,refusal", [
    (0, False, None), (-1, False, "STALE_GRAPH_REVISION"), (0, True, "SIZED_PANEL_GROUPS_REQUIRED"),
], ids=["ready", "stale", "unsized"])
def test_plan_small_saved_compact_ground(revision_delta, drop_sizing, refusal):
    from solar_project_solve import plan_request
    from solar_project_solve_preparation import prepare_solve

    fixture = SERVER.parent / "web/src/solar/__fixtures__/stringComposerGround.json"
    graph = json.loads(fixture.read_bytes())
    if drop_sizing:
        del graph["settings"]["extra"]["string_sizing"]
    context = SimpleNamespace(graph=graph, organization_id=uuid4())
    intake = {"solar_design_graph": graph, "solar_design_graph_sha256": solve.digest(graph)}
    for frame in graph["frames"]:
        prepared = prepare_solve(intake, frame["id"], is_head=True)
        params = {"grant_ref": "fixture", "request": prepared["request"]}
        scope = {"expected_rev": graph["rev"] + revision_delta, "frame_ref": frame["id"],
                 "phase": "initial"}
        if refusal:
            with pytest.raises(GraphValidationError, match=refusal):
                plan_request(context, params, scope)
        else:
            plan = plan_request(context, params, scope)
            assert "split_binding" not in plan
            assert plan["binding"]["request"] == cloud.validate_params(params).request.model_dump()
            assert plan["binding"]["graph_sha256"] == intake["solar_design_graph_sha256"]


@pytest.fixture
def canonical_split(graph, monkeypatch, request):
    import deps
    import platform_link
    import solar_project_graph
    import solar_project_jobs
    import solar_project_solve as canonical
    import solar_sizing_client
    import solar_tools
    from leaf_platform import canonical_jobs

    # A generated rectangle crosses the kernel's split threshold; no drawing
    # counts, original handles or recorded solver paths enter this case.
    value, _ = group_graph(graph, {"group_grid": [
        [f"cell-{r}-{c}" for c in range(16)] for r in range(16)]})
    value["settings"]["panels_in_sequence"] = 14
    if getattr(request, "param", False):
        value = ground_graph(graph, request.getfixturevalue("b18"), 2)
        value["settings"].update(panels_in_sequence=14, global_string_sizing_confirmed=True)
    value["settings"]["voc_cold"] = solar_sizing_client.manual_voltage()
    value["settings"]["extra"]["string_sizing"] = solar_sizing_client.manual_sizing_evidence(value)
    context = SimpleNamespace(graph=value, organization_id=uuid4(), project_id=uuid4(),
        drawing_id=uuid4(), parent_version_id=uuid4(), intake_sha256="c" * 64)
    params = {"grant_ref": "synthetic-grant", "request": solve_request.build_stringer_request(
        value, value["frames"][0]["id"], max_string_length=14, dwgname="synthetic-frame", full_frame=True)}
    binding = {"frame_ref": value["frames"][0]["id"], "expected_rev": value["rev"], "phase": "initial"}
    plan = canonical.plan_request(context, params, binding)
    manifest = deps.catalog_tool_digest(solar_tools.trusted_record(canonical.TOOL_NAME))
    row = {"job_id": str(uuid4()), "org_id": str(context.organization_id),
        "project_id": str(context.project_id), "input_version_id": str(context.parent_version_id),
        "request_tenant_id": str(context.organization_id), "kind": "run", "tool_name": canonical.TOOL_NAME,
        "params": plan["normalized_params"], "status": "running", "attempt": 1, "max_attempts": 3,
        "lease_owner": "synthetic-worker", "provenance": None,
        "execution_context": {"schema": canonical_jobs.PROJECT_GRAPH_JOB_SCHEMA,
            "authority_mode": "postgres_canonical", "execution_path": "local",
            "drawing_id": str(context.drawing_id), "actor_binding_id": str(uuid4()),
            "checkout_fence": "1", "tool_manifest_sha256": manifest,
            "parent_intake_sha256": context.intake_sha256, "initialized": False,
            "solve_binding": plan["solve_binding"]}}
    a = SimpleNamespace(context=context, row=row, store=PieceStore(), binding=binding,
                        guard=SimpleNamespace(lost=False), calls=[], canonical=canonical)
    monkeypatch.setattr(canonical, "_store", lambda: a.store)
    monkeypatch.setattr(canonical, "SOLVE_CLASSIFICATION", "synthetic")
    monkeypatch.setattr(canonical, "SOLVE_ASYNC_PROTOCOL_ENABLED", False)
    monkeypatch.setattr(platform_link, "platform_db", lambda: SimpleNamespace(
        run_transaction=lambda operation: operation(None)))
    monkeypatch.setattr(solar_project_jobs, "_job_context", lambda *args: context)
    monkeypatch.setattr(solar_project_graph, "_stored_job", lambda *args: copy.deepcopy(row))
    monkeypatch.setattr(cloud, "resolve_grant", lambda ref, tenant: CloudGrant(tenant, "synthetic-token"))

    def send(request, grant, key, *, remaining_seconds):
        assert 0 < remaining_seconds <= canonical.SOLVE_POLL_BUDGET_SECONDS
        assert key == canonical._piece_idempotency_key(row["job_id"], len(a.calls))
        assert grant.tenant_id == str(context.organization_id)
        a.calls.append(request)
        return "completed", cloud.canonical_bytes(synthetic_response(request))
    a.send = send
    monkeypatch.setattr(cloud, "submit_stringer_async", send)
    monkeypatch.setattr(cloud, "post_stringer", lambda *args, **kwargs:
        pytest.fail("canonical split must submit asynchronously"))
    return a


@pytest.mark.parametrize("canonical_split", [False, True], indirect=True, ids=["roof", "compact-ground"])
def test_canonical_split_durable_coverage_native_cut_polarity_and_repeat(canonical_split):
    a = canonical_split
    before = copy.deepcopy(a.context.graph)
    result = a.canonical.prepare_job(a.row, a.guard)
    assert len(a.calls) >= 2
    assert all(1 <= item["panel_count"] <= 14 for item in result["candidate_summary"])
    evidence = a.canonical.project_solve_job_provenance(UUID(a.row["job_id"]), result, conn=None)
    candidate = evidence["candidate"]["candidate"]
    accepted = solve.accept_split_candidate(before, candidate, expected_rev=before["rev"])
    flat = [ref for string in accepted["strings"] for ref in string["ordered_panel_refs"]]
    from solar_ground_graph_codec import expand_graph
    reference = expand_graph(before)
    selected = reference["frames"][0]["id"]
    selected_panels = {panel["id"]: panel for panel in reference["panels"]
                       if panel["frame_ref"] == selected}
    assert len(flat) == len(set(flat)) == len(selected_panels)
    assert set(flat) == set(selected_panels)
    assert sum(item["panel_count"] for item in result["candidate_summary"]) == len(flat)
    # Native cuts follow final-grid Seq, despite deliberately reversed visited_path.
    expected = [cell["Id"] for proposal in candidate["proposals"]
                for cell in sorted((cell for row in proposal["proposal"]["data"]["final_grid"]["Rows"]
                                    for cell in row["Panels"] if cell["Code"] == 1),
                                   key=lambda cell: cell["Seq"])]
    assert flat == expected
    by_id = selected_panels
    for string in accepted["strings"]:
        refs = string["ordered_panel_refs"]
        assert 1 <= len(refs) <= 14
        assert string["extra"]["polarity"]["negative_panel_ref"] == refs[0]
        assert string["extra"]["polarity"]["positive_panel_ref"] == refs[-1]
        assert string["route"] == [by_id[ref]["centre"] for ref in refs]
    calls = len(a.calls)
    assert a.canonical.prepare_job(a.row, a.guard) == result
    assert len(a.calls) == calls
    assert a.context.graph == before
    assert all(row.exchange["state"] == "completed" for row in a.store.rows.values())


def test_canonical_split_reconciles_captured_piece_before_retry(canonical_split, monkeypatch):
    a = canonical_split
    complete = a.store.complete_exchange
    crashed = []

    def crash(scope, lease, **values):
        if not crashed:
            crashed.append(scope)
            raise RuntimeError("after durable response capture")
        return complete(scope, lease, **values)
    monkeypatch.setattr(a.store, "complete_exchange", crash)
    with pytest.raises(RuntimeError, match="durable response"):
        a.canonical.prepare_job(a.row, a.guard)
    assert len(a.calls) == 1
    assert a.store.rows[crashed[0]].exchange["state"] == "responded"
    a.row.update(attempt=2, lease_owner="reclaimer")
    assert a.canonical.prepare_job(a.row, a.guard)["schema"] == a.canonical.RESULT_SCHEMA
    assert len(a.calls) == len(a.store.rows) - 1


@pytest.mark.parametrize("never_completes", [False, True], ids=["275-second-piece", "budget-exhausted"])
def test_canonical_split_async_poll_budget_and_null_metadata(canonical_split, monkeypatch, never_completes):
    a = canonical_split
    observed, grids, budgets = [0.0], {}, []
    migrations = SERVER.parent / "platform/migrations"
    before = {path.name: path.read_bytes() for path in migrations.glob("*.sql")}
    monkeypatch.setattr(a.canonical.time, "monotonic", lambda: observed[0])
    monkeypatch.setattr(a.canonical.time, "sleep", lambda delay: observed.__setitem__(0, observed[0] + delay))
    monkeypatch.setattr(a.canonical, "SOLVE_POLL_BUDGET_SECONDS", 600)
    monkeypatch.setattr(a.canonical, "SOLVE_POLL_INTERVAL_SECONDS", 5)

    def submit(request, grant, key, *, remaining_seconds):
        assert key == a.canonical._piece_idempotency_key(a.row["job_id"], len(a.calls))
        assert remaining_seconds == 600
        a.calls.append(request)
        grid_id = uuid4()
        grids[grid_id] = (observed[0], request)
        return "accepted", grid_id

    def poll(grid_id, grant, *, remaining_seconds):
        started, request = grids[grid_id]
        budgets.append(remaining_seconds)
        if never_completes or observed[0] - started < 275:
            return "pending", None
        return "completed", cloud.canonical_bytes(synthetic_response(request))

    monkeypatch.setattr(cloud, "submit_stringer_async", submit)
    monkeypatch.setattr(cloud, "get_stringer_result", poll)
    if never_completes:
        with pytest.raises(CloudError, match="^solve_outcome_unknown$") as failed:
            a.canonical.prepare_job(a.row, a.guard)
        assert failed.value.solve_progress["completed_pieces"] == 0
        assert observed[0] == 600
        assert all(row.exchange["candidate_bytes"] is None for row in a.store.rows.values())
    else:
        assert a.canonical.prepare_job(a.row, a.guard)["schema"] == a.canonical.RESULT_SCHEMA
        assert len(grids) >= 2
        assert observed[0] == 275 * len(grids)
    assert min(budgets) > 0 and max(budgets) == 600
    for scope, row in a.store.rows.items():
        if isinstance(scope, a.store.PieceExchangeScope):
            assert all(row.exchange[field] is None for field in (
                "send_protocol", "grid_id", "sent_at", "send_principal_sha256"))
    assert {path.name: path.read_bytes() for path in migrations.glob("*.sql")} == before
    assert b"CHECK (send_protocol IS NULL AND grid_id IS NULL" in before[
        "0104_project_solve_piece_exchanges.sql"]


def test_canonical_split_restart_resubmits_same_piece_key(canonical_split, monkeypatch):
    a = canonical_split
    keys, responses = [], {}

    def submit(request, grant, key, **options):
        keys.append(key)
        # Emulate upstream idempotency: one grid/solve per unique key.
        if key not in responses:
            responses[key] = (uuid4(), cloud.canonical_bytes(synthetic_response(request)))
        return "accepted", responses[key][0]

    def poll(grid_id, grant, **options):
        if a.row["attempt"] == 1:
            a.guard.lost = True
            return "pending", None
        return "completed", next(raw for identity, raw in responses.values() if identity == grid_id)

    monkeypatch.setattr(cloud, "submit_stringer_async", submit)
    monkeypatch.setattr(cloud, "get_stringer_result", poll)
    assert a.canonical.prepare_job(a.row, a.guard) is None
    assert all(row.exchange["state"] == "prepared" for row in a.store.rows.values())
    a.row.update(attempt=2, lease_owner="reclaimer")
    a.guard.lost = False
    assert a.canonical.prepare_job(a.row, a.guard)["schema"] == a.canonical.RESULT_SCHEMA
    assert keys[0] == keys[1] == a.canonical._piece_idempotency_key(a.row["job_id"], 0)
    assert len(set(keys)) == len(a.store.rows) - 1
    assert keys[2] == a.canonical._piece_idempotency_key(a.row["job_id"], 1)


def test_piece_submit_keys_are_solver_safe_stable_and_preserve_receipts(canonical_split, monkeypatch):
    a = canonical_split
    assert str(UUID(a.row["job_id"])) == a.row["job_id"]
    plan = a.canonical.plan_request(a.context, a.row["params"], a.binding)
    # Exercise both indexes with the same valid piece payload.
    plan["split_binding"]["pieces"] = [plan["split_binding"]["pieces"][0]] * 8
    scope, lease = a.canonical._authority(a.row)
    keys = []

    def submit(request, grant, key, **options):
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
        keys.append(key)
        if len(keys) % 2:
            return "retryable", 0.0
        return "completed", cloud.canonical_bytes(synthetic_response(request))

    monkeypatch.setattr(cloud, "submit_stringer_async", submit)
    monkeypatch.setattr(a.canonical.time, "sleep", lambda delay: None)
    for index in (0, 7):
        exchange = a.canonical._prepare_piece(
            a.row, a.context, plan, index, scope, lease, a.guard)
        receipt = json.loads(exchange["candidate_bytes"])
        assert receipt["job_id"] == solve.piece_job_id(a.row["job_id"], index)
    assert keys[0] == keys[1] == a.canonical._piece_idempotency_key(a.row["job_id"], 0)
    assert keys[2] == keys[3] == a.canonical._piece_idempotency_key(a.row["job_id"], 7)
    assert keys[0] != keys[2]


@pytest.mark.parametrize("key", [str(uuid4()) + ":piece-0", "", "a" * 129, "key\n"])
def test_piece_async_client_refuses_invalid_key_before_http(monkeypatch, key):
    params, _ = real_piece()
    request = cloud.PieceStringerRequest.model_validate(params["request"])
    post = Mock()
    monkeypatch.setattr(cloud.requests, "post", post)
    with pytest.raises(CloudError) as refused:
        cloud.submit_stringer_async(request, CloudGrant(TENANT, "token"), key)
    assert refused.value.classification == "cloud_request_invalid"
    assert refused.value.status == 400
    post.assert_not_called()


def test_piece_async_client_sends_wire_payload_and_idempotency_key(monkeypatch):
    from solar_project_solve import _piece_idempotency_key

    params, _ = real_piece()
    request = cloud.PieceStringerRequest.model_validate(params["request"])
    grid_id, key = uuid4(), _piece_idempotency_key(str(uuid4()), 0)

    class Reply:
        status_code = 202

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_content(self, size):
            yield cloud.canonical_bytes({"status": "accepted", "grid_id": str(grid_id)})

    def post(url, **options):
        assert url == cloud.SOLVER_URL
        assert json.loads(options["data"]) == request.wire_payload()
        assert options["headers"]["Idempotency-Key"] == key
        assert options["headers"]["Prefer"] == "respond-async"
        return Reply()

    monkeypatch.setattr(cloud.requests, "post", post)
    assert cloud.submit_stringer_async(request, CloudGrant(TENANT, "token"), key) == ("accepted", grid_id)


def test_canonical_split_unknown_piece_is_partial_and_retryable(canonical_split, monkeypatch):
    import solar_project_jobs
    a = canonical_split

    keys = []

    def uncertain(request, grant, key, **options):
        keys.append(key)
        if a.calls:
            a.calls.append(request)
            raise CloudError("solve_outcome_unknown", 502)
        return a.send(request, grant, key, **options)
    monkeypatch.setattr(cloud, "submit_stringer_async", uncertain)
    with pytest.raises(CloudError) as first:
        a.canonical.prepare_job(a.row, a.guard)
    error = solar_project_jobs._preparation_error(first.value)
    assert error["reason_code"] == "solve_outcome_unknown"
    assert error["solve_progress"]["status"] == "partial"
    assert error["solve_progress"]["completed_pieces"] == 1
    a.row.update(attempt=2, lease_owner="reclaimer")
    with pytest.raises(CloudError) as second:
        a.canonical.prepare_job(a.row, a.guard)
    assert second.value.classification == "solve_outcome_unknown"
    assert len(a.calls) == 3
    assert keys[1] == keys[2] == a.canonical._piece_idempotency_key(a.row["job_id"], 1)
    assert keys[0] != keys[1]
    parent = next(row.exchange for scope, row in a.store.rows.items()
                  if type(scope) is a.store.ExchangeScope)
    assert parent["state"] == "prepared" and parent["candidate_bytes"] is None


@pytest.mark.parametrize("key", ["proposals", "proofs", "split_state", "pieces", "row_indices"])
@pytest.mark.parametrize("location", ["params", "context"])
def test_canonical_split_refuses_nested_caller_artifacts(canonical_split, key, location):
    a = canonical_split
    params, context = copy.deepcopy(a.row["params"]), copy.deepcopy(a.binding)
    (params if location == "params" else context)["nested"] = [{key: []}]
    with pytest.raises(GraphValidationError, match="SOLVE_SPLIT_UNSUPPORTED"):
        a.canonical.plan_request(a.context, params, context)
    assert not a.calls and not a.store.rows


def test_canonical_split_piece_custody_is_tenant_and_revision_scoped(canonical_split):
    a = canonical_split
    a.canonical.prepare_job(a.row, a.guard)
    scope = next(scope for scope in a.store.rows if isinstance(scope, a.store.PieceExchangeScope))
    for field, value in (("org_id", uuid4()), ("project_id", uuid4()), ("drawing_id", uuid4()),
            ("job_id", uuid4()), ("graph_revision", scope.graph_revision + 1),
            ("graph_sha256", "d" * 64), ("source_hash", "e" * 64)):
        with pytest.raises(a.store.ExchangeNotFound):
            a.store.read_completed_piece_exchange(replace(scope, **{field: value}), conn=None)


def test_canonical_split_admits_frame_larger_than_upstream_wire_limit(canonical_split):
    import solar_sizing_client
    a = canonical_split
    value, _ = group_graph(a.context.graph, {"group_grid": [
        [f"wide-cell-{r}-{c}" for c in range(8)] for r in range(33)]})
    value["settings"]["extra"]["string_sizing"] = solar_sizing_client.manual_sizing_evidence(value)
    a.context.graph = value
    a.row["params"]["request"] = solve_request.build_stringer_request(value,
        value["frames"][0]["id"], max_string_length=14, dwgname="synthetic-tall-frame", full_frame=True)
    with pytest.raises(ValueError):
        cloud.StringerRequest.model_validate(a.row["params"]["request"])
    plan = a.canonical.plan_request(a.context, a.row["params"], a.binding)
    a.row["params"] = plan["normalized_params"]
    a.row["execution_context"]["solve_binding"] = plan["solve_binding"]
    result = a.canonical.prepare_job(a.row, a.guard)
    assert len(a.calls) >= 2
    assert sum(item["panel_count"] for item in result["candidate_summary"]) == len(value["panels"])
    for request in a.calls:
        cloud.StringerRequest.model_validate(request.wire_payload())


def test_canonical_split_piece_inputs_use_graph_sizing_not_caller_sequences(canonical_split):
    a = canonical_split
    params = copy.deepcopy(a.row["params"])
    count = len(a.context.graph["panels"])
    params["request"]["grid"]["Sequences"] = [[count, count - 1], [1, 0]]
    plan = a.canonical.plan_request(a.context, params, a.binding)
    for piece in plan["split_binding"]["pieces"]:
        lengths, counts = piece["request"]["grid"]["Sequences"]
        assert all(1 <= length <= 14 for length, count in zip(lengths, counts) if count)
    assert plan["split_binding"]["pieces"] == a.canonical.plan_request(
        a.context, a.row["params"], a.binding)["split_binding"]["pieces"]


def test_canonical_split_parent_settlement_replay_does_not_resubmit(canonical_split, monkeypatch):
    a = canonical_split
    finish = a.store.complete_split_manifest

    def uncertain(*args, **kwargs):
        finish(*args, **kwargs)
        raise RuntimeError("commit acknowledgement lost")
    monkeypatch.setattr(a.store, "complete_split_manifest", uncertain)
    assert a.canonical.prepare_job(a.row, a.guard) is None
    calls = len(a.calls)
    a.row.update(attempt=2, lease_owner="reclaimer")
    monkeypatch.setattr(a.store, "complete_split_manifest", finish)
    assert a.canonical.prepare_job(a.row, a.guard)["schema"] == a.canonical.RESULT_SCHEMA
    assert len(a.calls) == calls


@pytest.mark.parametrize("change", ["response", "proof", "revision"])
def test_canonical_split_offline_proof_checks_every_piece(canonical_split, change):
    a = canonical_split
    a.canonical.prepare_job(a.row, a.guard)
    child = next(row.exchange for scope, row in a.store.rows.items()
                 if isinstance(scope, a.store.PieceExchangeScope))
    if change == "revision":
        child["graph_revision"] += 1
    else:
        child[change + "_bytes"] += b" "
    with pytest.raises((ValueError, a.store.SolveExchangeError)):
        a.canonical.project_solve_job_provenance(UUID(a.row["job_id"]), conn=None)


def roof_seam_candidate(graph, monkeypatch, *, long_step, edge_kind="seam"):
    """One partial cell then a full three-cell piece; the first string crosses the seam."""
    value, _ = group_graph(graph, {"group_grid": [["a", "b", "c", "d"]]})
    frame = value["frames"][0]
    frame.update(module_width_along_row=2.0, module_height_across_row=1.0)
    positions = [0.0, 40.0, 41.0, 100.0] if long_step else [39.0, 40.0, 41.0, 100.0]
    if edge_kind == "explicit":
        positions = [39.0, 40.0, 80.0, 81.0]
    elif edge_kind == "tolerance":
        positions = [0.0, 6.0 + 3e-9, 7.0, 100.0]
    for panel, x in zip(value["panels"], positions, strict=True):
        panel["centre"] = [x, 0.0]
        frame["matrix"][0][panel["matrix_cell"]["col"]].update(x=x, y=0.0)
    request = solve_request.build_stringer_request(value, frame["id"],
        max_string_length=3, dwgname=DWG, full_frame=True)
    pieces, envelopes = [], []
    monkeypatch.setattr(cloud, "resolve_grant", lambda *args: CloudGrant(TENANT, ""))
    for index, cells in enumerate((request["grid"]["Rows"][0]["Panels"][:1],
                                  request["grid"]["Rows"][0]["Panels"][1:])):
        grid = copy.deepcopy(request["grid"])
        grid.update(Rows=[{"Panels": cells}], Sequences=[[len(cells), 0], [1, 0]])
        params = {"grant_ref": "fixture-grant", "request": {"grid": grid}}
        parsed = cloud.validate_piece_params(params).request
        response = synthetic_response(parsed)
        if index == 0:
            response = as_partial_beam(response)
        monkeypatch.setattr(cloud, "post_stringer", lambda *args, response=response: cloud.canonical_bytes(response))
        envelopes.append(cloud.piece_proposal(params, TENANT, solve.piece_job_id(JOB, index)))
        pieces.append({"request": params["request"], "row_indices": [0]})
    binding = bind(value, pieces)
    return value, solve.complete_split_search(value, binding, envelopes)


@pytest.mark.parametrize("long_step", [False, True])
def test_roof_continuity_split_seam_and_partial_cut_reset(graph, monkeypatch, long_step):
    value, proposal = roof_seam_candidate(graph, monkeypatch, long_step=long_step)
    before = copy.deepcopy((value, proposal))
    if long_step:
        with pytest.raises(GraphValidationError, match="DISCONTIGUOUS_SOLVE_STRING"):
            solve.accept_split_candidate(value, proposal, expected_rev=0)
    else:
        result = solve.accept_split_candidate(value, proposal, expected_rev=0)
        refs = value["frames"][0]["panel_refs"]
        assert [string["ordered_panel_refs"] for string in result["strings"]] == [refs[:3], refs[3:]]
        assert result["extra"]["solve_coverage"] == {
            "duplicate_panel_refs": [], "unassigned_panel_refs": []}
    assert (value, proposal) == before


def test_plugin_parity_split_preserves_recorded_cut_across_long_seam(graph, monkeypatch):
    value, proposal = roof_seam_candidate(graph, monkeypatch, long_step=True)
    before = copy.deepcopy((value, proposal))
    result = solve.accept_split_candidate(value, proposal, expected_rev=0, plugin_parity=True)
    refs = value["frames"][0]["panel_refs"]
    assert [string["ordered_panel_refs"] for string in result["strings"]] == [refs[:3], refs[3:]]
    assert not any(solve.coverage(result).values())
    with pytest.raises(GraphValidationError, match="DISCONTIGUOUS_SOLVE_STRING"):
        solve.accept_split_candidate(value, proposal, expected_rev=0)
    assert (value, proposal) == before


@pytest.mark.parametrize("edge_kind,ordinal,origins,explicit,distance", [
    ("seam", 1, [0, 1], False, 40.0),
    ("explicit", 2, [1, 1], True, 40.0),
])
def test_split_continuity_first_edge_witness(graph, monkeypatch, edge_kind, ordinal,
                                             origins, explicit, distance):
    value, proposal = roof_seam_candidate(graph, monkeypatch, long_step=True, edge_kind=edge_kind)
    before = copy.deepcopy((value, proposal))
    with pytest.raises(GraphValidationError, match="DISCONTIGUOUS_SOLVE_STRING") as refused:
        solve.accept_split_candidate(value, proposal, expected_rev=value["rev"])
    assert refused.value.path == "solve.continuity"
    assert refused.value.continuity_attribution == {
        "string_ordinal": 1, "edge_ordinal": ordinal, "distance_m": distance, "limit_m": 6.0,
        "origin_piece_indices": origins, "edge_in_explicit_child_cut": explicit}
    result = solve.accept_split_candidate(value, proposal, expected_rev=value["rev"], plugin_parity=True)
    assert [s["ordered_panel_refs"] for s in result["strings"]] == [
        value["frames"][0]["panel_refs"][:3], value["frames"][0]["panel_refs"][3:]]
    assert (value, proposal) == before


@pytest.mark.parametrize("fault", ["missing_origin", "malformed_child", "bad_ordinal", "helper_error"])
def test_split_continuity_attribution_failure_preserves_refusal(graph, monkeypatch, fault):
    value, proposal = roof_seam_candidate(graph, monkeypatch, long_step=True)
    before = copy.deepcopy((value, proposal))
    attribute = solve._split_edge_attribution

    def incomplete_attribution(binding, responses, ordered_lists, witness):
        # Fault only the diagnostic inputs, after normal proof and scope checks.
        binding, responses, ordered_lists = copy.deepcopy((binding, responses, ordered_lists))
        if fault == "missing_origin":
            missing = ordered_lists[0][0].upper()
            for piece in binding["pieces"]:
                for row in piece["request"]["grid"]["Rows"]:
                    row["Panels"] = [cell for cell in row["Panels"]
                                     if cell.get("Id", "").upper() != missing]
        elif fault == "malformed_child":
            responses[0]["data"] = None
        elif fault == "bad_ordinal":
            ordered_lists.clear()
        else:
            raise RuntimeError("attribution unavailable")
        return attribute(binding, responses, ordered_lists, witness)

    monkeypatch.setattr(solve, "_split_edge_attribution", incomplete_attribution)
    with pytest.raises(GraphValidationError, match="DISCONTIGUOUS_SOLVE_STRING") as refused:
        solve.accept_split_candidate(value, proposal, expected_rev=value["rev"])
    assert refused.value.code == "DISCONTIGUOUS_SOLVE_STRING"
    assert refused.value.path == "solve.continuity"
    witness = refused.value.continuity_attribution
    basic = {"string_ordinal": 1, "edge_ordinal": 1, "distance_m": 40.0, "limit_m": 6.0}
    assert {key: witness[key] for key in basic} == basic
    if fault == "missing_origin":
        assert witness["origin_piece_indices"] == [None, 1]
        assert witness["edge_in_explicit_child_cut"] is False
    elif fault == "helper_error":
        assert witness == basic
    else:
        assert witness == {**basic, "attribution_incomplete": True}
    assert (value, proposal) == before


def test_split_continuity_preserves_existing_tolerance(graph, monkeypatch):
    value, proposal = roof_seam_candidate(graph, monkeypatch, long_step=False, edge_kind="tolerance")
    before = copy.deepcopy((value, proposal))
    result = solve.accept_split_candidate(value, proposal, expected_rev=value["rev"])
    assert not any(solve.coverage(result).values())
    assert (value, proposal) == before
