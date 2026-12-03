"""Canonical UUID SolarEdge producers, immutable reuse and historical tracking."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from threading import Event, Lock
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
import deps
import envelopes
import solar_artifacts
import solar_project_context as project
import solar_project_graph as graphs
import solar_project_read as reads
import solar_project_solaredge as se
from solar_solaredge_revision_compare import PAGE_ITEMS, compare, compare_frame_history
import solar_tools
import store
from leaf_cloud_client import canonical_bytes
from solar_design_graph import GraphValidationError, validate_graph
from routers import project_drawings as routes
import test_sip_r3b_tools as tools
import test_solar_solaredge_report as samples
import test_sip_r5_routes as catalog_cases
from test_sip_r5_routes import lane as catalog_lane  # noqa: F401


@pytest.fixture
def lane(monkeypatch):
    """Historical accepted-record fixture, using the real strict legacy importer.

    Current review behavior is exercised separately by review_lane. Recorded-order
    legacy records must remain readable without silently accepting new ambiguous
    review rows.
    """
    real_project_access = project._access
    s = tools.memory.__wrapped__(monkeypatch)
    s.set_parent(tools.embedded(samples.small_graph()))
    s.ctx = graphs.resolve_project_graph_context(s.context())
    s.tenant = deps.TenantContext(str(s.org), org_id=str(s.org), tier="hosted_pro", subject="drafter")
    s.parses = []
    monkeypatch.setenv("LEAF_SOLAR_PROJECT_RUN_ENABLED", "1")
    monkeypatch.setattr(se.stored, "stored_job_entitlement_verdict", lambda *args: (None, None))
    monkeypatch.setattr(se.write_loop, "drawing_mutations_refusal", lambda: None)
    monkeypatch.setattr(deps, "find_tool", lambda name, *args: solar_tools.trusted_record(name))
    def access(tenant, proj, *, write):
        if str(tenant) != str(s.org) or proj != s.project:
            project.refuse("CONTEXT_NOT_FOUND")
        return s.org, s.actor
    s.real_project_access = real_project_access
    monkeypatch.setattr(project, "_access", access)
    lock = Lock()
    def put(key, data):
        with lock:
            if key in s.blobs and s.blobs[key] != data:
                raise store.ImmutableConflict("owned fixture conflict")
            s.writes.append(key)
            s.blobs[key] = data
    monkeypatch.setattr(s, "put_if_absent_or_verify", put)
    def parse(data):
        s.parses.append(sha256(data).hexdigest())
        return deepcopy(samples.GRIDS)
    monkeypatch.setattr(se.reports, "parse_source", parse)
    s.current_run_import = se.reports.si.run_import
    def legacy_import(*args, **kwargs):
        return s.current_run_import(*args, **{**kwargs, "review": False})
    monkeypatch.setattr(se.reports.si, "run_import", legacy_import)
    return s


@pytest.fixture
def review_lane(lane, monkeypatch):
    """Use the actual current producer, including its explicit unresolved rows."""
    monkeypatch.setattr(se.reports.si, "run_import", lane.current_run_import)
    return lane


def upload(s, data=samples.PDF, **changes):
    args = dict(tenant=s.tenant, project_id=s.project, drawing_id=s.drawing,
                input_version_id=s.ctx.parent_version_id, data=data)
    args.update(changes)
    return se.import_source(**args)


def report(s, source=None, **changes):
    source = source or upload(s)
    # These fixtures preserve historical strict imports, not the current review default.
    request = {"source_artifact_id": source["source"]["artifact_id"],
               "alignment_tolerance": 1.0, "selection_order": "recorded",
               "matching_policy": se.reports.ATOMIC_POLICY}
    request.update(changes)
    return se.build_report(s.tenant, s.project, s.drawing, s.ctx.parent_version_id, request)


def params(s, result):
    return {"expected_rev": s.ctx.graph["rev"], "report_artifact_id": result["report"]["artifact_id"]}


def accept(s, result, **options):
    prepared = tools.prepare(s, se.ACCEPT_TOOL, {**params(s, result), **options}, s.ctx)
    output = tools.publish(s, prepared)
    return prepared, output, tools.output(s, output)


def refused(code, operation):
    with pytest.raises((GraphValidationError, project.ProjectContextError)) as exc:
        operation()
    assert getattr(exc.value, "code", getattr(exc.value, "reason_code", None)) == code


@pytest.mark.parametrize("code,candidates,action", [
    ("SOLAREDGE_GRID_UNMATCHED", [], "redraw_frame"),
    ("SOLAREDGE_GRID_AMBIGUOUS", [0, 1], "pick_candidate"),
])
def test_typed_grid_refusal_preserves_validated_identity(code, candidates, action):
    error = se.SolarEdgeGridRefusal(code, "leaf:frame:group-1", candidates, action)
    assert isinstance(error, GraphValidationError)
    assert (error.code, error.frame_ref, error.candidate_ids, error.action) == (
        code, "leaf:frame:group-1", candidates, action)
    candidates.append(7)
    assert 7 not in error.candidate_ids


@pytest.mark.parametrize("changes", [
    {"code": "REPORT_INVALID"}, {"frame_ref": "bad\nframe"}, {"frame_ref": "x" * 129},
    {"candidate_ids": [True]}, {"candidate_ids": []}, {"candidate_ids": [0, 0]},
    {"candidate_ids": list(range(21))}, {"action": "retry_private_action"},
])
def test_typed_grid_refusal_rejects_invalid_diagnostics(changes):
    args = dict(code="SOLAREDGE_GRID_AMBIGUOUS", frame_ref="leaf:frame:group-1",
                candidate_ids=[0, 1], action="pick_candidate")
    args.update(changes)
    refused(se.tracking.REPORT_INVALID, lambda: se.SolarEdgeGridRefusal(**args))


def read(s, context=None, **params):
    ctx = context or s.ctx
    return reads.run_project_read(s.tenant, s.project, s.drawing, ctx.parent_version_id,
        se.READ_TOOL, params, catalog_digest=tools.manifest(se.READ_TOOL))["result"]


def test_source_and_report_exact_producer_and_no_execution(lane):
    s = lane
    head, versions, calls = s.head, len(s.versions), len(s.calls)
    source = upload(s)
    assert source["schema"] == se.SOURCE_SCHEMA
    assert source["input_version_id"] == str(s.ctx.parent_version_id)
    assert source["graph_project_id"] == s.ctx.graph_project_id != str(s.project)
    assert source["source_intake_sha256"] == s.ctx.intake_sha256
    source_meta, data = se._read(s.ctx, source["source"]["artifact_id"], se.sources.SOURCE_TOOL,
        "application/pdf", se.sources.SOURCE_FILENAME)
    assert data == samples.PDF
    assert source_meta["tool_manifest_sha256"] == se.producer_digest(se.sources.SOURCE_TOOL)
    result = report(s, source)
    assert result["schema"] == se.RESULT_SCHEMA and result["counts"] == samples.MATCHED_COUNTS
    meta, stored = se._load_report(s.ctx, result["report"]["artifact_id"])
    assert stored["schema"] == se.REPORT_SCHEMA
    assert stored["source_version_id"] == str(s.ctx.parent_version_id)
    assert stored["project_id"] == str(s.project)
    assert stored["graph_project_id"] == s.ctx.graph_project_id
    assert meta["tool_manifest_sha256"] == se.producer_digest(se.reports.REPORT_TOOL)
    assert (s.head, len(s.versions), len(s.calls)) == (head, versions, calls)


def test_reuse_same_pdf_report_and_quota_without_reparse(lane):
    first = upload(lane)
    again = upload(lane)
    assert first == again
    built = report(lane, first)
    assert report(lane, again) == built
    assert len(lane.parses) == 1
    assert len([key for key in lane.blobs if "/imports/solaredge/slot-" in key]) == 1


@pytest.mark.parametrize("case", ["unmatched", "ambiguous", "competition", "many-candidates"])
def test_unresolved_review_build_reload_and_reuse_refuses_acceptance(review_lane, monkeypatch, case):
    s = review_lane
    matrices = [] if case == "unmatched" else deepcopy(samples.GRIDS[:1] if case == "competition" else samples.GRIDS)
    if case == "many-candidates":
        matrices = [deepcopy(samples.GRIDS[0]) for _ in range(19)]
    def parse(data):
        s.parses.append(sha256(data).hexdigest())
        return deepcopy(matrices)
    monkeypatch.setattr(se.reports, "parse_source", parse)
    before = (s.head, len(s.versions), len(s.calls), deepcopy(s.ctx.graph))
    result = report(s)
    meta, stored = se._load_report(s.ctx, result["report"]["artifact_id"])
    assert meta["tool_manifest_sha256"] == se.producer_digest(se.reports.REPORT_TOOL)
    assert result["counts"]["matched_frames"] == 0
    assert len(stored["matches"]) == len(s.ctx.graph["frames"])
    for row in stored["matches"]:
        assert row["status"] == ("unmatched" if case == "unmatched" else "ambiguous")
        assert row["pdf_grid"] is row["pdf_matrix"] is row["pdf_sub_grid"] is None
        assert row["candidate_count"] == len(row["candidates"]) == len(matrices)
    assert stored["strings"] == []
    assert len(stored["unassigned_panel_refs"]) == len(s.ctx.graph["panels"])
    assert report(s) == result
    assert len(s.parses) == 1
    refused(se.tracking.REPORT_INVALID, lambda: se._record(s.ctx, meta, stored))
    refused("SOLAREDGE_GRID_UNMATCHED" if case == "unmatched" else "SOLAREDGE_GRID_AMBIGUOUS",
            lambda: se.accept(s.ctx, params(s, result)))
    refused("SOLAREDGE_GRID_UNMATCHED" if case == "unmatched" else "SOLAREDGE_GRID_AMBIGUOUS",
            lambda: tools.prepare(s, se.ACCEPT_TOOL, params(s, result), s.ctx))
    assert (s.head, len(s.versions), len(s.calls), s.ctx.graph) == before


def test_legacy_many_candidates_remains_bounded_and_accepted(lane, monkeypatch):
    matrices = [deepcopy(samples.GRIDS[0]) for _ in range(19)]
    monkeypatch.setattr(se.reports, "parse_source", lambda data: deepcopy(matrices))
    result = report(lane)
    _, stored = se._load_report(lane.ctx, result["report"]["artifact_id"])
    for position, row in enumerate(stored["matches"]):
        assert row["candidate_count"] == len(matrices) - position
        assert len(row["candidates"]) == se.tracking.MAX_CANDIDATES
        assert row["pdf_grid"] in row["candidates"]
    _, _, accepted = accept(lane, result)
    assert read(lane, accepted)["output"]["accepted"] is True


@pytest.mark.parametrize("change", ["status", "chosen", "candidate", "count", "candidate-limit", "missing-frame", "assignment"])
def test_review_validation_refuses_malformed_unresolved_rows(review_lane, change):
    s = review_lane
    result = report(s)
    meta, stored = se._load_report(s.ctx, result["report"]["artifact_id"])
    broken = deepcopy(stored)
    row = broken["matches"][0]
    if change == "status":
        row["status"] = "matched"
    elif change == "chosen":
        row["pdf_grid"] = 0
    elif change == "candidate":
        row["candidates"][0] = True
    elif change == "count":
        row["candidate_count"] += 1
    elif change == "candidate-limit":
        row["candidates"] = list(range(se.reports.si.MAX_GRIDS + 1))
        row["candidate_count"] = len(row["candidates"])
    elif change == "missing-frame":
        broken["matches"].pop()
    else:
        assigned = deepcopy(samples.MATCHED_CORE["strings"][0])
        broken["strings"] = [assigned]
        broken["unassigned_panel_refs"] = [ref for ref in stored["unassigned_panel_refs"]
            if ref not in assigned["panel_refs"]]
        broken["counts"].update(strings=1, group_strings=1,
            assigned_panels=len(assigned["panel_refs"]),
            unassigned_panels=len(broken["unassigned_panel_refs"]))
    refused(se.tracking.REPORT_INVALID, lambda: se._record(s.ctx, meta, broken, review=True))


def test_current_unique_review_still_publishes_tracking_without_entity_changes(review_lane, monkeypatch):
    s = review_lane
    panels = [{"handle": "A1", "x": 0, "y": 0}, {"handle": "A2", "x": 10, "y": 0},
        {"handle": "B1", "x": 100, "y": 0}, {"handle": "B2", "x": 110, "y": 0},
        {"handle": "B3", "x": 120, "y": 0}]
    groups = [{"block": "C1", "panels": ["A1", "A2"]}, {"block": "C2", "panels": ["B1", "B2", "B3"]}]
    s.set_parent(tools.embedded(samples.design_graph(groups, panels, 1.0)))
    s.ctx = graphs.resolve_project_graph_context(s.context())
    matrices = [samples.plain_grid([1, 2]), samples.plain_grid([1, 2, 3], inv=2)]
    monkeypatch.setattr(se.reports, "parse_source", lambda data: deepcopy(matrices))
    before = deepcopy(s.ctx.graph)
    result = report(s, selection_order="unknown")
    assert result["counts"]["matched_frames"] == len(groups)
    assert result["counts"]["assigned_panels"] == len(panels)
    _, _, accepted = accept(s, result)
    for key in ("panels", "frames", "strings", "inverters", "routes", "schedules"):
        assert accepted.graph[key] == before[key]
    output = read(s, accepted)["output"]
    assert output["accepted"] is True
    assert output["counts"]["assigned_panels"] == len(panels)


def test_explicit_tail_candidate_selection_remains_storable_and_accepted(review_lane, monkeypatch):
    s = review_lane
    monkeypatch.setattr(se.reports, "parse_source",
        lambda data: [deepcopy(samples.GRIDS[0]) for _ in range(19)])
    refs = [frame["id"] for frame in s.ctx.graph["frames"]]
    choices = {refs[0]: 18, refs[1]: 17}
    result = report(s, selection_order="unknown", associations=choices)
    _, stored = se._load_report(s.ctx, result["report"]["artifact_id"])
    for row in stored["matches"]:
        assert row["candidate_count"] == 19
        assert len(row["candidates"]) == len(set(row["candidates"])) == se.tracking.MAX_CANDIDATES
        assert row["pdf_grid"] == choices[row["frame_ref"]]
        assert row["pdf_grid"] in row["candidates"]
    _, _, accepted = accept(s, result)
    assert read(s, accepted)["output"]["provenance"]["request"]["associations"] == choices


def test_explicit_association_review_reuse_reset_and_canonical_acceptance(review_lane):
    s = review_lane
    source = upload(s)
    before = (s.head, len(s.versions), deepcopy(s.ctx.graph))
    refs = [frame["id"] for frame in s.ctx.graph["frames"]]
    automatic = report(s, source, selection_order="unknown")
    partial = report(s, source, selection_order="unknown", associations={refs[0]: 1})
    assert partial["counts"]["matched_frames"] == 1
    refused("SOLAREDGE_GRID_AMBIGUOUS", lambda: se.accept(s.ctx, params(s, partial)))
    choices = {refs[1]: 0, refs[0]: 1}
    resolved = report(s, source, selection_order="unknown", associations=choices)
    meta, stored = se._load_report(s.ctx, resolved["report"]["artifact_id"])
    assert stored["request"]["associations"] == choices
    assert [row["pdf_grid"] for row in stored["matches"]] == [1, 0]
    assert [row["pdf_inverter_id"] for row in stored["strings"]] == [2, 1]
    assert resolved["counts"]["assigned_panels"] == len(s.ctx.graph["panels"])
    assert report(s, source, selection_order="unknown", associations=dict(reversed(list(choices.items())))) == resolved
    parses = len(s.parses)
    assert report(s, source, selection_order="unknown", associations={}) == automatic
    assert len(s.parses) == parses
    assert (s.head, len(s.versions), s.ctx.graph) == before
    # The stored request cannot authorize an association for a different chosen grid.
    broken = deepcopy(stored)
    broken["matches"][0]["pdf_grid"] = 0
    refused(se.tracking.REPORT_INVALID, lambda: se._record(s.ctx, meta, broken))
    _, _, accepted = accept(s, resolved)
    output = read(s, accepted)["output"]
    assert output["accepted"] is True
    assert output["provenance"]["request"]["associations"] == choices
    for key in ("panels", "frames", "strings", "inverters", "routes", "schedules"):
        assert accepted.graph[key] == before[2][key]
    assert read(s, accepted, section="frames")["output"]["items"] == [
        {key: row[key] for key in ("frame_ref", "pdf_matrix", "pdf_grid", "pdf_sub_grid")}
        for row in stored["matches"]]


def test_explicit_bridge_review_accepts_complete_choices_without_electrical_entities(review_lane, monkeypatch):
    s = review_lane
    monkeypatch.setattr(se.reports, "parse_source", lambda data: [samples.two_block_grid()])
    refs = [frame["id"] for frame in s.ctx.graph["frames"]]
    panel_ref = {panel["provenance"]["source_handle"]: panel["id"] for panel in s.ctx.graph["panels"]}
    before = (s.head, len(s.versions), deepcopy(s.ctx.graph))
    partial = report(s, selection_order="unknown", associations={refs[0]: 0})
    assert partial["counts"]["matched_frames"] == 1
    assert partial["counts"]["bridge_strings"] == 0
    assert partial["counts"]["unassigned_panels"] == 4
    refused("SOLAREDGE_GRID_AMBIGUOUS", lambda: se.accept(s.ctx, params(s, partial)))
    assert (s.head, len(s.versions), s.ctx.graph) == before
    choices = {refs[0]: 0, refs[1]: 1}
    complete = report(s, selection_order="unknown", associations=choices)
    _, stored = se._load_report(s.ctx, complete["report"]["artifact_id"])
    bridge = next(row for row in stored["strings"] if row["source"] == "bridge")
    assert bridge["panel_refs"] == [panel_ref[handle] for handle in ("A02", "B00", "B01")]
    assert (bridge["pdf_inverter_id"], bridge["pdf_string_input"], bridge["pdf_matrix"]) == (2, 4, 0)
    assert complete["counts"]["bridge_strings"] == 1
    assert complete["counts"]["unassigned_panels"] == 0
    _, _, accepted = accept(s, complete)
    output = read(s, accepted)["output"]
    assert output["provenance"]["request"]["associations"] == choices
    assert next(row for row in output["items"] if row["source"] == "bridge")["panel_refs"] == bridge["panel_refs"]
    for key in ("panels", "frames", "strings", "inverters", "routes", "schedules"):
        assert accepted.graph[key] == before[2][key]


@pytest.mark.parametrize("evidence_case", ["valid", "basis", "length"])
def test_labels_only_import_requires_verified_manual_geometry_with_unknown_power(review_lane, evidence_case):
    s = review_lane
    graph = deepcopy(s.ctx.graph)
    for frame in graph["frames"]:
        frame["module_power_watts"] = 0.0
        frame["extra"].update(grouping_basis="geometry-only", module_power_status="unknown",
                              sizing_evidence_mode="manual-global")
    graph["settings"]["voc_cold"] = graphs.cloud.manual_voltage()
    graph["settings"]["global_string_sizing_confirmed"] = True
    graph["settings"]["extra"]["string_sizing"] = graphs.cloud.manual_sizing_evidence(graph)
    if evidence_case == "basis":
        graph["settings"]["extra"]["string_sizing"]["basis_sha256"] = "0" * 64
    elif evidence_case == "length":
        graph["settings"]["panels_in_sequence"] += 1
    s.set_parent(tools.embedded(graph))
    s.ctx = graphs.resolve_project_graph_context(s.context())
    before = (s.head, len(s.versions), deepcopy(s.ctx.graph), deepcopy(s.blobs), len(s.writes))
    if evidence_case != "valid":
        refused("SIP_R3_PROOF_REJECTED", lambda: upload(s))
        assert (s.head, len(s.versions), s.ctx.graph, s.blobs, len(s.writes)) == before
        return
    source = upload(s)
    refs = [frame["id"] for frame in graph["frames"]]
    result = report(s, source, selection_order="unknown", associations={refs[0]: 0, refs[1]: 1})
    assert result["counts"]["assigned_panels"] == len(graph["panels"])
    _, _, accepted = accept(s, result)
    output = read(s, accepted)["output"]
    assert output["accepted"] is True and output["labels_only"] is True
    assert output["provenance"]["source"]["content_sha256"] == source["source"]["content_sha256"]
    for key in ("panels", "frames", "strings", "inverters", "routes", "schedules"):
        assert accepted.graph[key] == graph[key]
    assert all(frame["module_power_watts"] == 0.0 for frame in accepted.graph["frames"])
    assert accepted.graph["settings"]["voc_cold"] == graphs.cloud.manual_voltage()


@pytest.mark.parametrize("case", ["list", "bool", "negative", "float", "unknown", "out-of-range", "duplicate"])
def test_explicit_association_refusal_preserves_source_graph_and_artifacts(review_lane, case):
    s = review_lane
    source = upload(s)
    refs = [frame["id"] for frame in s.ctx.graph["frames"]]
    choices = {"list": [], "bool": {refs[0]: True}, "negative": {refs[0]: -1},
        "float": {refs[0]: 0.0}, "unknown": {"not-a-frame": 0},
        "out-of-range": {refs[0]: 9}, "duplicate": {refs[0]: 0, refs[1]: 0}}[case]
    before = (s.head, len(s.versions), len(s.calls), deepcopy(s.ctx.graph), deepcopy(s.blobs), len(s.writes))
    refused("REPORT_ASSOCIATIONS_INVALID", lambda: report(s, source, associations=choices))
    assert (s.head, len(s.versions), len(s.calls), s.ctx.graph, s.blobs, len(s.writes)) == before


def test_accept_publication_replay_and_historical_read(lane):
    s = lane
    result = report(s)
    source_graph = deepcopy(s.ctx.graph)
    prepared, output, accepted = accept(s, result)
    assert accepted.graph["rev"] == source_graph["rev"] + 1
    assert accepted.graph["parent_rev"] == source_graph["rev"]
    for key in ("panels", "frames", "strings", "inverters", "routes", "schedules"):
        assert accepted.graph[key] == source_graph[key]
    assert accepted.graph["extra"][se.tracking.STORE_KEY]["schema"] == se.STORE_SCHEMA
    assert tools.publish(s, prepared) == output
    assert len(s.versions) == 2
    readback = read(s, accepted)
    assert readback["output"]["schema"] == se.READ_SCHEMA
    assert readback["output"]["accepted"] is True
    assert readback["output"]["references"]["current"] is True
    assert readback["output"]["counts"]["assigned_panels"] == 6
    assert readback["output"]["provenance"]["report"]["source_version_id"] == str(s.ctx.parent_version_id)
    tools.commit(s, "solar-settings", {"expected_rev": accepted.graph["rev"],
        "project_changes": {"name": "Later"}}, accepted)
    historical = read(s, accepted)
    assert historical["is_head"] is False and historical["output"] == readback["output"]
    assert read(s)["output"]["accepted"] is False
    assert len(s.parses) == 1


def test_publish_revalidates_report_bytes_before_new_version(lane):
    result = report(lane)
    prepared = tools.prepare(lane, se.ACCEPT_TOOL, params(lane, result), lane.ctx)
    key = se.artifacts._key(result["report"], result["report"]["content_sha256"], blob=True)
    lane.blobs[key] += b" "
    # Publication exposes its fixed proof refusal, not the underlying storage detail.
    refused("SIP_R3_PROOF_REJECTED", lambda: tools.publish(lane, prepared))
    assert len(lane.versions) == 1


@pytest.mark.parametrize("field", ["project_id", "drawing_id", "input_version_id"])
def test_foreign_context_refuses_before_store_write(lane, field):
    before = list(lane.writes)
    refused("SIP_R1_CONTEXT_NOT_FOUND", lambda: upload(lane, **{field: uuid4()}))
    assert lane.writes == before


def test_stale_graph_report_cannot_be_accepted(lane):
    result = report(lane)
    _, _, changed = tools.commit(lane, "solar-settings", {"expected_rev": 0,
        "project_changes": {"name": "Changed"}}, lane.ctx)
    refused(se.tracking.REPORT_STALE, lambda: tools.prepare(lane, se.ACCEPT_TOOL,
        {"expected_rev": changed.graph["rev"], "report_artifact_id": result["report"]["artifact_id"]}, changed))


@pytest.mark.parametrize("change", ["producer", "kind", "bytes", "row", "foreign-history"])
def test_tampered_report_and_history_fail_closed(lane, change):
    s = lane
    result = report(s)
    ref = result["report"]
    meta_key = se.artifacts._key(ref, ref["artifact_id"])
    if change == "foreign-history":
        _, _, ctx = accept(s, result)
        intake = ctx.intake
        intake["solar_design_graph"]["extra"][se.tracking.STORE_KEY]["report"]["source_version_id"] = str(uuid4())
        intake["solar_design_graph_sha256"] = graphs.local.digest(intake["solar_design_graph"])
        s.parent = deepcopy(s.parent)
        s.parent.version_id = uuid4()
        s.set_parent(intake)
        corrupted = graphs.resolve_project_graph_context(s.context())
        refused("SOLAREDGE_IMPORT_RECORD_INVALID", lambda: se.read_tracking(s.tenant, corrupted, {}))
        return
    if change in ("producer", "kind"):
        meta = json.loads(s.blobs[meta_key])
        meta["tool_manifest_sha256" if change == "producer" else "filename"] = (
            "sha256:" + "0" * 64 if change == "producer" else "wrong.json")
        s.blobs[meta_key] = canonical_bytes(meta)
        # Altering an artifact's producer breaks its content-addressed metadata identity too.
        refused("ARTIFACT_CORRUPT" if change == "producer" else se.tracking.REPORT_KIND_MISMATCH,
            lambda: se.accept(s.ctx, params(s, result)))
    elif change == "bytes":
        key = se.artifacts._key(ref, ref["content_sha256"], blob=True)
        s.blobs[key] += b" "
        refused("ARTIFACT_CORRUPT", lambda: se.accept(s.ctx, params(s, result)))
    else:
        meta, stored = se._load_report(s.ctx, ref["artifact_id"])
        stored["strings"][0]["panel_refs"][0] = "foreign"
        refused(se.tracking.REPORT_INVALID, lambda: se._record(s.ctx, meta, stored))


def test_atomic_quota_is_per_selected_version(lane):
    s = lane
    digests = [sha256(str(i).encode()).hexdigest() for i in range(12)]
    def reserve(value):
        try:
            se._reserve(s.ctx, value)
            return True
        except GraphValidationError as exc:
            assert exc.code == "IMPORT_QUOTA_EXCEEDED"
            return False
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(reserve, digests)) == 8
    keys = [key for key in s.blobs if "/imports/solaredge/slot-" in key]
    assert len(keys) == 8
    first = json.loads(s.blobs[keys[0]])["content_sha256"]
    se._reserve(s.ctx, first)
    se._reserve(replace(s.ctx, parent_version_id=uuid4()), digests[-1])
    assert len([key for key in s.blobs if "/imports/solaredge/slot-" in key]) == 9


@pytest.fixture
def http(lane):
    app = FastAPI()
    envelopes.install_error_handlers(app)
    app.middleware("http")(routes.no_store_responses)
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: lane.tenant
    with TestClient(app) as client:
        prefix = (f"/api/projects/{lane.project}/drawings/{lane.drawing}/"
            f"versions/{lane.ctx.parent_version_id}/imports/solaredge-pdf")
        yield SimpleNamespace(client=client, prefix=prefix, s=lane)


def test_http_source_report_download_and_read(http):
    s = http.s
    source = http.client.post(http.prefix, content=samples.PDF, headers={"Content-Type": "application/pdf"})
    assert source.status_code == 200, source.text
    assert source.headers["cache-control"] == "no-store"
    result = http.client.post(http.prefix + "/report", json={
        "source_artifact_id": source.json()["source"]["artifact_id"],
        "alignment_tolerance": 1, "selection_order": "recorded",
        "matching_policy": se.reports.ATOMIC_POLICY})
    assert result.status_code == 200, result.text
    ref = result.json()["report"]
    download = http.client.get(ref["download"])
    assert download.status_code == 200, download.text
    assert sha256(download.content).hexdigest() == ref["content_sha256"]
    assert json.loads(download.content)["source_version_id"] == str(s.ctx.parent_version_id)
    _, _, accepted = accept(s, result.json())
    response = http.client.post((f"/api/projects/{s.project}/drawings/{s.drawing}/"
        f"versions/{accepted.parent_version_id}/solar-reads"), json={
            "tool": se.READ_TOOL, "catalog_digest": tools.manifest(se.READ_TOOL), "params": {"section": "frames"}})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["output"]["page"]["total"] == 2


def tracking_catalog(s, *, version=True):
    query = {"project_id": str(s.s.project), "drawing_id": str(s.s.drawing)}
    if version:
        query["input_version_id"] = str(s.s.parent.version_id)
    response = s.client.get("/api/capabilities", params=query, headers=catalog_cases.headers(s))
    return catalog_cases.states(response)


def test_tracking_catalog_uses_sync_read_without_worker_or_mutation(catalog_lane, monkeypatch):
    import entitlements
    import solar_project_admission as policy
    granted = entitlements.entitlements_for
    monkeypatch.setattr(entitlements, "entitlements_for",
        lambda *args, **kwargs: {**granted(*args, **kwargs), "run_read": True})
    probes = []
    monkeypatch.setattr(policy.dependency_health, "canonical_worker_covers",
        lambda name: probes.append(name) or False)
    s = catalog_lane
    before = deepcopy((s.s.blobs, s.s.versions, s.s.fingerprints, s.s.writes, s.records))
    states = tracking_catalog(s)
    state = states[se.READ_TOOL]
    assert state["engine_ready"] is True and state["input_ready"] is True
    assert "project_read" not in state and "project_write" not in state
    assert state["runnable"] is True and state["refusal_reasons"] == []
    assert state["admission_checked"] is False and state["admission"] is None
    assert se.READ_TOOL not in probes
    assert states[se.ACCEPT_TOOL]["engine_reason"] == "SIP_R4_WORKER_UNAVAILABLE"
    assert (s.s.blobs, s.s.versions, s.s.fingerprints, s.s.writes, s.records) == before


@pytest.mark.parametrize("case,reason", [
    ("no-read-entitlement", "entitlement_required"),
    ("no-version", "project_request_required"),
    ("changed-manifest", "project_adapter_unavailable"),
])
def test_tracking_catalog_preserves_read_boundaries(catalog_lane, monkeypatch, case, reason):
    import entitlements
    granted = entitlements.entitlements_for
    monkeypatch.setattr(entitlements, "entitlements_for", lambda *args, **kwargs:
        {**granted(*args, **kwargs), "run_read": case != "no-read-entitlement"})
    if case == "changed-manifest":
        catalog_lane.tools[se.READ_TOOL]["description"] = "Untrusted replacement"
    state = tracking_catalog(catalog_lane, version=case != "no-version")[se.READ_TOOL]
    assert state["runnable"] is False
    assert state["refusal_reasons"] == [reason]


def test_http_explicit_association_review_reset_and_invalid_choice(http, monkeypatch):
    s = http.s
    monkeypatch.setattr(se.reports.si, "run_import", s.current_run_import)
    source = http.client.post(http.prefix, content=samples.PDF, headers={"Content-Type": "application/pdf"})
    assert source.status_code == 200
    request = {"source_artifact_id": source.json()["source"]["artifact_id"],
        "alignment_tolerance": 1, "selection_order": "unknown"}
    automatic = http.client.post(http.prefix + "/report", json=request)
    assert automatic.status_code == 200
    refs = [frame["id"] for frame in s.ctx.graph["frames"]]
    choices = {refs[0]: 1, refs[1]: 0}
    before = (s.head, len(s.versions), deepcopy(s.ctx.graph))
    corrected = http.client.post(http.prefix + "/report", json={**request, "associations": choices})
    assert corrected.status_code == 200, corrected.text
    assert corrected.headers["cache-control"] == "no-store"
    download = http.client.get(corrected.json()["report"]["download"])
    assert download.status_code == 200
    assert download.json()["request"]["associations"] == choices
    assert sha256(download.content).hexdigest() == corrected.json()["report"]["content_sha256"]
    assert http.client.post(http.prefix + "/report", json={**request, "associations": {}}).json() == automatic.json()
    invalid = http.client.post(http.prefix + "/report", json={**request, "associations": {refs[0]: 999}})
    assert invalid.status_code == 409
    assert invalid.json()["error"]["reason_code"] == "REPORT_ASSOCIATIONS_INVALID"
    assert invalid.headers["cache-control"] == "no-store"
    assert (s.head, len(s.versions), s.ctx.graph) == before


@pytest.fixture
def report_membership(http, monkeypatch):
    s = http.s
    monkeypatch.setattr(se.reports.si, "run_import", s.current_run_import)
    monkeypatch.setattr(project, "_access", s.real_project_access)
    link = project.platform_link
    link._ensure_platform_package()
    from leaf_platform import project_lifecycle as lifecycle

    membership = SimpleNamespace(role="editor")
    binding = SimpleNamespace(platform_tenant_id=s.org, binding_id=s.actor)

    def get_membership(_cursor, org_id, project_id, actor_id):
        assert (org_id, project_id, actor_id) == (s.org, s.project, s.actor)
        return membership.role

    class Connection:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement):
            assert statement.startswith("SET LOCAL statement_timeout")

    monkeypatch.setattr(link, "resolve_caller_binding", lambda tenant: binding)
    monkeypatch.setattr(link.platform_store(), "get_org", lambda org: SimpleNamespace(status="active"))
    monkeypatch.setattr(link, "resolve_project_authority", lambda org, proj: None)
    monkeypatch.setattr(lifecycle, "run_transaction", lambda operation, **kw: operation(Connection()))
    monkeypatch.setattr(lifecycle, "_project_row", lambda *args, **kw: {"status": "active"})
    monkeypatch.setattr(lifecycle, "_actor_tenant_role", lambda *args, **kw: "editor")
    monkeypatch.setattr(lifecycle, "_project_membership_role", get_membership)
    return membership


@pytest.mark.parametrize("row_index,grid", [(0, 0), (0, 1), (1, 0)])
def test_http_reviewer_can_download_saved_reports_but_cannot_rebuild(
    http, report_membership, monkeypatch, row_index, grid,
):
    s = http.s
    drawing = (s.head, len(s.versions), deepcopy(s.ctx.graph))
    source = http.client.post(http.prefix, content=samples.PDF, headers={"Content-Type": "application/pdf"})
    assert source.status_code == 200, source.text
    request = {"source_artifact_id": source.json()["source"]["artifact_id"],
               "alignment_tolerance": 1, "selection_order": "unknown"}
    url = http.prefix + "/report"

    def build(associations):
        response = http.client.post(url, json={**request, "associations": associations})
        assert response.status_code == 200, response.text
        return response.json()["report"]

    def download(ref):
        response = http.client.get(ref["download"])
        assert response.status_code == 200, response.text
        assert sha256(response.content).hexdigest() == ref["content_sha256"]
        return response

    original = build({})
    original_download = download(original)
    frame = original_download.json()["matches"][row_index]["frame_ref"]
    reviewed = build({frame: grid})
    reviewed_download = download(reviewed)
    assert reviewed["artifact_id"] != original["artifact_id"]
    assert reviewed_download.json()["matches"][row_index]["pdf_grid"] == grid
    custody = (deepcopy(s.blobs), list(s.writes))
    replacement = {frame: 1 - grid}

    def assert_forbidden(associations):
        response = http.client.post(url, json={**request, "associations": associations})
        assert response.status_code == 403, response.text
        assert response.json()["error"]["reason_code"] == "SIP_R1_PROJECT_FORBIDDEN"
        assert response.headers["cache-control"] == "no-store"
        assert (s.blobs, s.writes) == custody

    report_membership.role = "reviewer"
    assert download(original).content == original_download.content
    assert download(reviewed).content == reviewed_download.content
    assert_forbidden(replacement)
    assert_forbidden({frame: grid})

    report_membership.role = "editor"
    prepare = se.artifacts.ProjectArtifactSink.prepare

    def prepare_then_downgrade(sink, value):
        prepared = prepare(sink, value)
        report_membership.role = "reviewer"
        return prepared

    with monkeypatch.context() as revoke:
        revoke.setattr(se.artifacts.ProjectArtifactSink, "prepare", prepare_then_downgrade)
        assert_forbidden(replacement)
        assert report_membership.role == "reviewer"

    report_membership.role = "editor"
    other = build(replacement)
    assert other["artifact_id"] not in {original["artifact_id"], reviewed["artifact_id"]}
    assert download(other).json()["matches"][row_index]["pdf_grid"] == 1 - grid
    updated_custody = (deepcopy(s.blobs), list(s.writes))
    assert build(replacement) == other
    assert (s.blobs, s.writes) == updated_custody
    assert download(original).content == original_download.content
    assert download(reviewed).content == reviewed_download.content
    assert (s.head, len(s.versions), s.ctx.graph) == drawing


def test_http_current_review_report_download_is_readable_without_acceptance(http, monkeypatch):
    s = http.s
    monkeypatch.setattr(se.reports.si, "run_import", s.current_run_import)
    before = (s.head, len(s.versions), deepcopy(s.ctx.graph))
    source = http.client.post(http.prefix, content=samples.PDF, headers={"Content-Type": "application/pdf"})
    assert source.status_code == 200, source.text
    request = {"source_artifact_id": source.json()["source"]["artifact_id"],
        "alignment_tolerance": 1, "selection_order": "recorded"}
    response = http.client.post(http.prefix + "/report", json=request)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    ref = response.json()["report"]
    download = http.client.get(ref["download"])
    assert download.status_code == 200, download.text
    assert sha256(download.content).hexdigest() == ref["content_sha256"]
    stored = json.loads(download.content)
    assert stored["source"]["content_sha256"] == source.json()["source"]["content_sha256"]
    assert stored["source_version_id"] == str(s.ctx.parent_version_id)
    assert all(row["status"] == "ambiguous" and row["pdf_grid"] is None for row in stored["matches"])
    assert stored["strings"] == []
    assert http.client.post(http.prefix + "/report", json=request).json() == response.json()
    refused_flag = http.client.post(http.prefix + "/report", json={**request, "review": True})
    assert refused_flag.status_code == 400
    assert refused_flag.json()["error"]["reason_code"] == "REPORT_REQUEST_INVALID"
    refused("SOLAREDGE_GRID_AMBIGUOUS", lambda: se.accept(s.ctx, params(s, response.json())))
    assert (s.head, len(s.versions), s.ctx.graph) == before


@pytest.mark.parametrize("path,content,media,reason", [
    ("", b"not-pdf", "application/pdf", "IMPORT_NOT_A_PDF"),
    ("", b"", "text/plain", "IMPORT_MEDIA_TYPE_REFUSED"),
    ("/report", b'{"alignment_tolerance":1,"alignment_tolerance":2}', "application/json", "REPORT_REQUEST_INVALID"),
    ("/report", b"{}", "application/json", "REPORT_REQUEST_INVALID"),
    ("/report", b"{}", "text/plain", "REPORT_MEDIA_TYPE_REFUSED"),
])
def test_http_refusals_are_no_store(http, path, content, media, reason):
    response = http.client.post(http.prefix + path, content=content, headers={"Content-Type": media})
    assert response.status_code in (400, 415), response.text
    assert response.json()["error"]["reason_code"] == reason
    assert response.headers["cache-control"] == "no-store"


def test_http_stream_size_limits(http, monkeypatch):
    monkeypatch.setattr(se.sources, "MAX_IMPORT_PDF_BYTES", 5)
    response = http.client.post(http.prefix, content=iter([b"%PDF-", b"extra"]),
        headers={"Content-Type": "application/pdf"})
    assert response.status_code == 413
    monkeypatch.setattr(se.reports, "MAX_REPORT_REQUEST_BYTES", 3)
    response = http.client.post(http.prefix + "/report", content=b"{  }",
        headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_authorization_and_drain_refuse_without_artifacts(lane, monkeypatch):
    before = list(lane.writes)
    monkeypatch.setattr(se.entitlements, "entitlements_for", lambda *args: {"upload": False})
    assert upload(lane).status_code == 403
    assert lane.writes == before
    monkeypatch.setattr(se.entitlements, "entitlements_for", lambda *args: {"upload": True})
    monkeypatch.setattr(se.write_loop, "drawing_mutations_refusal", lambda: "held")
    refused("IMPORT_WRITES_DRAINED", lambda: upload(lane))
    assert lane.writes == before


def test_real_pdf_parser_matching_and_historical_tracking(lane, monkeypatch):
    s = lane
    s.set_parent(tools.embedded(samples.intake_graph()))
    s.ctx = graphs.resolve_project_graph_context(s.context())
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("project_solaredge_real_parser", se.reports.__file__)
    actual = module_from_spec(spec)
    spec.loader.exec_module(actual)
    monkeypatch.setattr(se.reports, "parse_source", actual.parse_source)
    result = report(s, alignment_tolerance=12)
    assert result["counts"] == samples.C14_COUNTS
    _, _, accepted = accept(s, result)
    output = read(s, accepted)["output"]
    assert output["counts"]["assigned_panels"] == 3526
    assert output["counts"]["strings"] == 116
    assert output["references"]["current"] is True


@pytest.mark.parametrize("variant,expected", [("one-to-one", 6), ("paired", 4), ("bridge", 6)])
def test_explicit_optimizer_measurement_saved_and_read(lane, monkeypatch, variant, expected):
    s = lane
    matrices = [samples.two_block_grid()] if variant == "bridge" else deepcopy(samples.GRIDS)
    marker = 0
    for matrix in matrices:
        positions = [[r, c] for r, row in enumerate(matrix["Rows"])
                     for c, cell in enumerate(row["Panels"]) if cell["Code"] == 1]
        groups = [positions[:2], positions[2:]] if variant == "paired" else [[pos] for pos in positions]
        matrix["Optimizers"] = []
        for cells in groups:
            marker += 1
            matrix["Optimizers"].append({"id": f"pdf-optimizer-{marker}",
                "vendor_label": "42", "cells": cells})  # Printed labels need not be unique.
    monkeypatch.setattr(se.reports, "parse_source", lambda data: deepcopy(matrices))
    result = report(s)
    _, _, accepted = accept(s, result)
    record = accepted.graph["extra"][se.tracking.STORE_KEY]
    measurement = record["optimizer_measurement"]
    assert measurement["complete"] is True
    assert measurement["total_count"] == expected
    assert sum(measurement["string_counts"]) == expected
    assert len({row["id"] for row in measurement["optimizers"]}) == expected
    assert measurement["graph_rev"] == accepted.graph["rev"]
    handles = {p["id"]: p["provenance"]["source_handle"].upper() for p in accepted.graph["panels"]}
    assert {ref for row in measurement["optimizers"] for ref in row["panel_refs"]} == set(handles)
    for opt in measurement["optimizers"]:
        assert [handles[ref] for ref in opt["panel_refs"]] == opt["panel_handles"]
        assert set(opt["panel_refs"]) <= set(record["strings"][opt["string_index"]]["panel_refs"])
    assert read(s, accepted)["output"]["optimizer_measurement"] == measurement
    assert read(s, accepted, section="optimizers")["output"]["items"] == measurement["optimizers"]
    reader = se.local_read._load_builtin(se.READ_TOOL)
    monkeypatch.setattr(reader, "MEASUREMENT_INLINE_BYTES", 1)
    monkeypatch.setattr(reader, "PAGE_ITEMS", 1)

    def reopen_all(section):
        rows = []
        offset = 0
        while offset is not None:
            result = read(s, accepted, section=section, offset=offset)
            output = result["output"]
            assert result["output_bytes"] <= reads.MAX_OUTPUT_BYTES
            assert output["page"]["offset"] == offset
            assert output["page"]["returned"] == 1
            assert output["optimizer_measurement"] == {
                **measurement, "optimizers": None, "string_counts": None, "optimizer_rows": expected,
            }
            rows.extend(output["items"])
            offset = output["page"]["next_offset"]
            assert offset == len(rows) or offset is None
        return rows

    assert reopen_all("optimizers") == measurement["optimizers"]
    assert reopen_all("strings") == [
        {**row, "optimizer_count": count}
        for row, count in zip(record["strings"], measurement["string_counts"], strict=True)
    ]
    later_graph = deepcopy(accepted.graph)
    later_graph["rev"] += 1
    later_intake = accepted.intake
    later_intake["solar_design_graph"] = later_graph
    later_intake["solar_design_graph_sha256"] = graphs.local.digest(later_graph)
    later_bytes = canonical_bytes(later_intake)
    later = replace(accepted, intake_bytes=later_bytes, intake_sha256=sha256(later_bytes).hexdigest())
    stale = se.read_tracking(s.tenant, later, {})["optimizer_measurement"]
    assert stale["complete"] is False and stale["total_count"] is None and stale["string_counts"] is None
    assert stale["optimizer_rows"] == expected and stale["optimizers"] is None
    assert all("optimizer_count" not in row for row in se.read_tracking(s.tenant, later, {})["items"])


@pytest.mark.parametrize("negative", ["missing-panel", "duplicate-id", "unmapped", "cross-string"])
def test_incomplete_optimizer_measurement_never_supplies_counts(lane, monkeypatch, negative):
    matrices = deepcopy(samples.GRIDS)
    for index, matrix in enumerate(matrices):
        matrix["Optimizers"] = [{"id": f"pdf-optimizer-{index * 3 + c}", "vendor_label": None,
                                 "cells": [[0, c]]} for c in range(3)]
    if negative == "missing-panel":
        matrices[0]["Optimizers"].pop()
    elif negative == "duplicate-id":
        matrices[1]["Optimizers"][0]["id"] = matrices[0]["Optimizers"][0]["id"]
    elif negative == "unmapped":
        matrices[0]["Optimizers"][0]["cells"] = []
    else:
        matrices[0]["Sequences"] = [1, 2]
        matrices[0]["Optimizers"] = [{"id": "pdf-optimizer-99", "vendor_label": None,
                                      "cells": [[0, 0], [0, 1], [0, 2]]}]
    monkeypatch.setattr(se.reports, "parse_source", lambda data: deepcopy(matrices))
    _, _, accepted = accept(lane, report(lane))
    measured = accepted.graph["extra"][se.tracking.STORE_KEY]["optimizer_measurement"]
    assert measured["complete"] is False
    assert measured["total_count"] is None and measured["string_counts"] is None
    assert read(lane, accepted)["output"]["optimizer_measurement"]["total_count"] is None


def test_matched_only_pages_optimizer_observations_without_counts(review_lane, monkeypatch):
    lane = review_lane
    matrices = deepcopy(samples.GRIDS)
    for index, matrix in enumerate(matrices):
        matrix["Optimizers"] = [
            {"id": f"pdf-optimizer-{1 + index * 3 + col}", "vendor_label": None,
             "cells": [[0, col]]}
            for col in range(3)
        ]
    monkeypatch.setattr(se.reports, "parse_source", lambda data: deepcopy(matrices))
    ref = lane.ctx.graph["frames"][0]["id"]
    result = report(lane, selection_order="unknown", associations={ref: 1})
    _, _, accepted = accept(lane, result, accept_matched_only=True)
    record = accepted.graph["extra"][se.tracking.STORE_KEY]
    expected = record["optimizer_measurement"]["optimizers"]
    assert len(expected) > 1
    reader = se.local_read._load_builtin(se.READ_TOOL)
    monkeypatch.setattr(reader, "MEASUREMENT_INLINE_BYTES", 1)
    monkeypatch.setattr(reader, "PAGE_ITEMS", 1)

    rows = []
    offset = 0
    while offset is not None:
        output = read(lane, accepted, section="optimizers", offset=offset)["output"]
        assert output["page"]["offset"] == offset
        assert output["page"]["returned"] == 1
        assert output["acceptance"] == {"mode": "matched-only", "status": "partial",
                                        "unresolved_groups": 1}
        measurement = output["optimizer_measurement"]
        assert measurement["optimizer_rows"] == len(expected)
        assert not measurement["complete"]
        assert measurement["total_count"] is None and measurement["string_counts"] is None
        rows.extend(output["items"])
        offset = output["page"]["next_offset"]
        assert offset == len(rows) or offset is None
    assert rows == expected


def _graph_with_saved_string_partition(variant):
    graph = samples.small_graph()
    groups = [list(frame["panel_refs"]) for frame in graph["frames"]]
    if variant == "swap":
        groups[0][-1], groups[1][-1] = groups[1][-1], groups[0][-1]
    if variant == "split":
        groups.append([groups[0].pop()])
    graph["strings"] = [
        samples.entity("string", n, circuit_tag=f"DC-{n}", circuit_kind="String",
            ordered_panel_refs=refs, module_count=len(refs), from_ref=refs[0], to_ref=refs[-1],
            tag_text_ref=None, wire_gauge="10 AWG", length_ft=10, route=[[0, 0], [1, 0]],
            inverter_ref=None)
        for n, refs in enumerate(groups, 1)
    ]
    assignments = {
        ref: {"string_ref": string["id"], "seq": seq}
        for string in graph["strings"] for seq, ref in enumerate(string["ordered_panel_refs"])
    }
    for panel in graph["panels"]:
        panel["assignment"] = assignments[panel["id"]]
    for frame in graph["frames"]:
        frame_refs = set(frame["panel_refs"])
        frame["sequences"] = []
        for string in graph["strings"]:
            refs = [ref for ref in string["ordered_panel_refs"] if ref in frame_refs]
            if refs:
                frame["sequences"].append({"string_ref": string["id"], "ordered_panel_refs": refs})
        for row in frame["matrix"]:
            for cell in row:
                if cell["panel_ref"] is not None:
                    cell["seq"] = assignments[cell["panel_ref"]]["seq"]
        for assignment in frame["panel_assignments"]:
            assignment.update(assignments[assignment["panel_ref"]])
    return validate_graph(graph)


@pytest.mark.parametrize("variant,expected,reason", [
    ("match", [("match", [0]), ("match", [1])], None),
    ("swap", [("different", [0, 1]), ("different", [0, 1])], None),
    ("split", [("different", [0]), ("match", [1]), ("different", [0])], None),
    ("no-measurement", [("unavailable", []), ("unavailable", [])], "missing_optimizer_measurement"),
    ("incomplete", [("unavailable", []), ("unavailable", [])], "incomplete_optimizer_measurement"),
    ("stale", [("unavailable", []), ("unavailable", [])], "stale_optimizer_measurement"),
])
def test_reconcile_saved_optimizer_string_assignments(lane, monkeypatch, variant, expected, reason):
    graph = _graph_with_saved_string_partition(variant)
    lane.set_parent(tools.embedded(graph))
    lane.ctx = graphs.resolve_project_graph_context(lane.context())
    matrices = deepcopy(samples.GRIDS)
    if variant != "no-measurement":
        for index, matrix in enumerate(matrices):
            matrix["Optimizers"] = [
                {"id": f"pdf-optimizer-{1 + index * 3 + col}", "vendor_label": "42", "cells": [[0, col]]}
                for col in range(3)
            ]
        if variant == "incomplete":
            matrices[0]["Optimizers"].pop()
    monkeypatch.setattr(se.reports, "parse_source", lambda data: deepcopy(matrices))
    _, _, accepted = accept(lane, report(lane))
    before = (lane.head, deepcopy(lane.writes), len(lane.versions))
    section = "optimizer_assignment_changes"
    if variant == "stale":
        later_graph = deepcopy(accepted.graph)
        later_graph["rev"] += 1
        intake = accepted.intake
        intake["solar_design_graph"] = later_graph
        intake["solar_design_graph_sha256"] = graphs.local.digest(later_graph)
        data = canonical_bytes(intake)
        later = replace(accepted, intake_bytes=data, intake_sha256=sha256(data).hexdigest())
        output = se.read_tracking(lane.tenant, later, {"section": section})
    else:
        output = read(lane, accepted, section=section)["output"]
        suffix = read(lane, accepted, section=section, offset=1)["output"]
        assert suffix["items"] == output["items"][1:]
    assert output["labels_only"] and output["references"]["current"]
    assert output["provenance"]["report"]["source_version_id"] == str(lane.ctx.parent_version_id)
    if reason is None:
        assert output["optimizer_measurement"]["total_count"] == 6
        assert output["optimizer_measurement"]["string_counts"] == [3, 3]
    assert output["items"] == [
        {"saved_string_id": string["id"], "circuit_tag": string["circuit_tag"],
         "verdict": verdict, "report_string_indexes": indexes, "reason": reason}
        for string, (verdict, indexes) in zip(graph["strings"], expected, strict=True)
    ]
    assert (lane.head, lane.writes, len(lane.versions)) == before


# Synthetic intake-phase diagnostics share this registered producer suite.
PHASES = ("authorization", "inspection", "artifact_prepare", "authority_recheck",
          "slot_reservation", "artifact_finish", "artifact_commit")


def records(capfd):
    return [json.loads(line) for line in capfd.readouterr().err.splitlines()
            if '"event":"solar_pdf_intake_phase"' in line]


@pytest.mark.parametrize(
    "variant,expected",
    [("mixed", [1, 3]), ("single", [2, 3]), ("paged", [1, 3]),
     ("missing", None), ("repeated-id", None), ("orphan-marker", None),
     ("matched-only", None), ("stale", None)],
)
def test_reopen_optimizer_counts_with_unassigned_panel(lane, monkeypatch, variant, expected):
    matrices = deepcopy(samples.GRIDS)
    matrices[0]["Rows"][0]["Panels"][2]["Seq"] = 0
    matrices[0]["Sequences"] = [2]
    first_cells = [[0, 0], [0, 1]]
    first_groups = [[cell] for cell in first_cells] if variant == "single" else [first_cells]
    second_groups = [[[0, col]] for col in range(3)]
    for matrix_index, groups in enumerate((first_groups, second_groups)):
        matrices[matrix_index]["Optimizers"] = [
            {"id": f"pdf-optimizer-{matrix_index * 10 + index}", "vendor_label": "42", "cells": cells}
            for index, cells in enumerate(groups)
        ]
    if variant == "missing":
        matrices[1]["Optimizers"].pop()
    elif variant == "repeated-id":
        matrices[1]["Optimizers"][0]["id"] = matrices[0]["Optimizers"][0]["id"]
    elif variant == "orphan-marker":
        matrices[0]["Optimizers"].append(
            {"id": "pdf-optimizer-99", "vendor_label": None, "cells": [[0, 2]]})

    monkeypatch.setattr(se.reports, "parse_source", lambda data: deepcopy(matrices))
    _, _, accepted = accept(lane, report(lane), accept_matched_only=variant == "matched-only")
    saved = deepcopy(accepted.graph["extra"][se.tracking.STORE_KEY])
    assert len(saved["unassigned_panel_refs"]) == 1
    assert len(saved["strings"]) == 2 and not any(row["partial"] for row in saved["strings"])
    reader = se.local_read._load_builtin(se.READ_TOOL)
    if variant == "paged":
        monkeypatch.setattr(reader, "MEASUREMENT_INLINE_BYTES", 1)
        monkeypatch.setattr(reader, "PAGE_ITEMS", 1)
    if variant == "stale":
        _, _, accepted = tools.commit(lane, "solar-settings", {
            "expected_rev": accepted.graph["rev"],
            "changes": {"panel_layer_contains": "Later panel layer"},
        }, accepted)

    offset, rows = 0, []
    while offset is not None:
        result = read(lane, accepted, section="strings", offset=offset)
        assert result["output_bytes"] <= reads.MAX_OUTPUT_BYTES
        output = result["output"]
        summary = output["optimizer_measurement"]
        assert output["counts"]["unassigned_panels"] == 1
        assert summary["complete"] is False
        assert summary["total_count"] is None and summary["string_counts"] is None
        rows.extend(output["items"])
        offset = output["page"]["next_offset"]

    assert rows == (saved["strings"] if expected is None else [
        {**row, "optimizer_count": count}
        for row, count in zip(saved["strings"], expected, strict=True)
    ])
    assert accepted.graph["extra"][se.tracking.STORE_KEY] == saved


def test_source_phase_sequence_is_correlated_and_contains_no_request_data(lane, capfd):
    before = lane.head, len(lane.versions), len(lane.calls)
    result = upload(lane)
    events = records(capfd)
    assert [(e["phase"], e["state"]) for e in events] == [
        (phase, state) for phase in PHASES for state in ("started", "completed")]
    attempts = {e["attempt_id"] for e in events}
    assert len(attempts) == 1
    UUID(attempts.pop())
    for event in events:
        assert set(event) == {"event", "schema", "attempt_id", "project_id", "phase", "state", "elapsed_ms"}
        assert event["schema"] == "leaf.solar-pdf-intake-phase.v1"
        assert event["project_id"] == str(lane.project)
        assert type(event["elapsed_ms"]) is int and event["elapsed_ms"] >= 0
    text = json.dumps(events)
    for value in (str(lane.org), str(lane.drawing),
                  str(lane.ctx.parent_version_id), result["source"]["content_sha256"]):
        assert value not in text
    assert (lane.head, len(lane.versions), len(lane.calls)) == before
    assert result["schema"] == se.SOURCE_SCHEMA


def test_inspection_failure_keeps_refusal_and_does_not_log_exception_text(lane, monkeypatch, capfd):
    before = dict(lane.blobs)
    def fail(_data):
        raise se.reports.SolarEdgeReportError("IMPORT_PDF_MALFORMED")
    monkeypatch.setattr(se.reports, "inspect_import_source", fail)
    with pytest.raises(GraphValidationError) as exc:
        upload(lane)
    assert exc.value.code == "IMPORT_PDF_MALFORMED"
    events = records(capfd)
    assert [(e["phase"], e["state"]) for e in events] == [
        ("authorization", "started"), ("authorization", "completed"),
        ("inspection", "started"), ("inspection", "failed")]
    assert "IMPORT_PDF_MALFORMED" not in json.dumps(events)
    assert lane.blobs == before


def test_pending_inspection_is_observable_before_it_finishes(lane, monkeypatch, capfd):
    entered, release = Event(), Event()
    original = se.reports.inspect_import_source
    def pending(data):
        entered.set()
        assert release.wait(5), "synthetic supervisor deadline"
        return original(data)
    monkeypatch.setattr(se.reports, "inspect_import_source", pending)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(upload, lane)
        try:
            assert entered.wait(5)
            early = records(capfd)
            assert early[-1]["phase"] == "inspection" and early[-1]["state"] == "started"
            assert not future.done()
        finally:
            release.set()
        future.result(timeout=5)
    late = records(capfd)
    assert late[0]["phase"] == "inspection" and late[0]["state"] == "completed"
    assert early[-1]["attempt_id"] == late[0]["attempt_id"]


def test_intake_timeout_reaps_child_before_restoring_slot(lane, monkeypatch):
    import sys

    reports = se.reports
    before = dict(lane.blobs)
    spawn = reports.subprocess.Popen
    children = []

    def record_child(*args, **kwargs):
        child = spawn(*args, **kwargs)
        children.append(child)
        return child

    with monkeypatch.context() as patch:
        patch.setattr(reports, "SOURCE_INSPECTION_DEADLINE_S", 0.2)
        patch.setattr(reports, "_worker_argv",
                      lambda: [sys.executable, "-c", "import time; time.sleep(30)"])
        patch.setattr(reports.subprocess, "Popen", record_child)
        with pytest.raises(GraphValidationError) as exc:
            upload(lane)
    assert exc.value.code == "REPORT_PARSE_TIMEOUT"
    assert len(children) == 1 and children[0].returncode is not None
    assert lane.blobs == before
    assert upload(lane)["schema"] == se.SOURCE_SCHEMA


def test_intake_refuses_without_writes_when_parser_is_busy(lane):
    reports = se.reports
    before = dict(lane.blobs)
    for _ in range(reports.MAX_CONCURRENT_PARSES):
        assert reports._PARSE_SLOTS.acquire(blocking=False)
    try:
        with pytest.raises(GraphValidationError) as exc:
            upload(lane)
        assert exc.value.code == "REPORT_BUSY"
        assert lane.blobs == before
    finally:
        for _ in range(reports.MAX_CONCURRENT_PARSES):
            reports._PARSE_SLOTS.release()


def test_observer_failure_cannot_break_success_or_denial(lane, monkeypatch):
    class BrokenStream:
        def write(self, _value):
            raise OSError("synthetic private diagnostic canary")
        def flush(self):
            raise OSError("synthetic private diagnostic canary")
    monkeypatch.setattr(se, "_IMPORT_TRACE_STREAM", BrokenStream())
    assert upload(lane)["schema"] == se.SOURCE_SCHEMA
    denial = {"denied": True}
    monkeypatch.setattr(se, "_authorized", lambda *args: (None, denial))
    assert upload(lane) is denial


def test_separate_attempts_get_distinct_correlation_ids(lane, capfd):
    upload(lane)
    first = records(capfd)
    upload(lane)
    second = records(capfd)
    assert first[0]["attempt_id"] != second[0]["attempt_id"]


def test_missing_v1_report_replays_original_matrix_protocol(lane, monkeypatch):
    s = lane
    original_hash = se._request_sha
    with monkeypatch.context() as historic:
        historic.setattr(se, "_request_sha", lambda req, source, **kw: original_hash(req, source, legacy=True))
        result = report(s)
        _, _, ctx = accept(s, result)
    record = ctx.graph["extra"][se.tracking.STORE_KEY]
    meta, _ = se.artifacts.read_project_artifact(str(s.org), s.project, s.drawing,
                                                result["report"]["artifact_id"])
    scope = {key: meta[key] for key in ("organization_id", "project_id", "drawing_id")}
    monkeypatch.delitem(s.blobs, se.artifacts._key(scope, meta["content_sha256"], blob=True))
    modes = []

    def replay(content, *, legacy=False):
        modes.append(legacy)
        return deepcopy(samples.GRIDS)

    monkeypatch.setattr(se.reports, "parse_source", replay)
    restored = read(s, ctx, section="strings")["output"]
    assert restored["accepted"] and restored["report_download"]["available"] is False
    assert restored["provenance"]["report"]["content_sha256"] == record["report"]["content_sha256"]
    assert modes == [True]


def _post_tracking_comparison(http, version, **params):
    s = http.s
    return http.client.post(
        f"/api/projects/{s.project}/drawings/{s.drawing}/versions/{version}/solar-reads",
        json={"tool": se.READ_TOOL, "catalog_digest": tools.manifest(se.READ_TOOL), "params": params},
    )


def test_frame_history_resolves_three_pinned_versions_over_a_later_head(http):
    s = http.s
    _, _, baseline = accept(s, report(s))
    _, _, intermediate = tools.commit(s, "solar-settings", {
        "expected_rev": baseline.graph["rev"], "project_changes": {"name": "Intermediate"},
    }, baseline)
    _, _, current = tools.commit(s, "solar-settings", {
        "expected_rev": intermediate.graph["rev"], "project_changes": {"name": "Current"},
    }, intermediate)
    tools.commit(s, "solar-settings", {
        "expected_rev": current.graph["rev"], "project_changes": {"name": "Latest"},
    }, current)
    before, middle, after = (str(saved.parent_version_id) for saved in (baseline, intermediate, current))

    def history(first, second):
        return _post_tracking_comparison(http, after, section="saved_frame_history",
                                        compare_to_version_id=first, intermediate_version_id=second)

    response = history(before, middle)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["is_head"] is False and result["drawing_changed"] is False
    output = result["output"]
    assert output["version_ids"] == [before, middle, after]
    assert output["counts"] == dict(changed_panels=0, moved_once=0, moved_twice=0, returned_to_original_frame=0)
    assert output["items"] == []
    reversed_order = history(middle, before)
    assert reversed_order.status_code == 409 and "SOLAREDGE_TRACKING_HISTORY_VERSION_ORDER" in reversed_order.text
    repeated_version = history(before, before)
    assert repeated_version.status_code == 409 and "INVALID_SOLAREDGE_TRACKING_READ_REQUEST" in repeated_version.text
    assert history(before, str(uuid4())).status_code == 404


@pytest.mark.parametrize("last_frame,moves,returned", [("a", 2, True), ("c", 2, False), ("b", 1, False)])
def test_compare_frame_history_counts_both_saved_intervals(last_frame, moves, returned):
    record = {"strings": [{"panel_refs": ["assigned"]}], "unassigned_panel_refs": ["unassigned"]}
    before, middle, after = (
        {"panels": [{"id": panel, "frame_ref": frame} for panel in ("assigned", "unassigned", "other")]}
        for frame in ("a", "b", last_frame)
    )
    result = compare_frame_history(record, before, middle, after, 1)
    assert result["counts"] == dict(changed_panels=2, moved_once=2 * (moves == 1),
                                    moved_twice=2 * (moves == 2), returned_to_original_frame=2 * returned)
    assert result["items"] == [{
        "panel_ref": "unassigned", "move_count": moves, "returned_to_original_frame": returned,
        "states": [{"present": True, "frame_ref": frame} for frame in ("a", "b", last_frame)],
    }]
    assert result["page"] == {"offset": 1, "total": 2, "returned": 1, "next_offset": None}


def test_compare_frame_history_distinguishes_presence_from_frame_moves():
    def present(frame):
        return {"present": True, "frame_ref": frame}

    missing = {"present": False, "frame_ref": None}
    cases = [
        ("absent-in-middle", [present("a"), missing, present("a")], 0, False),
        ("missing-to-unframed", [missing, present(None), present(None)], 0, False),
        ("return", [present("a"), present("b"), present("a")], 2, True),
        ("stable", [present("a"), present("a"), present("a")], 0, False),
        ("stay-on-new-frame", [present("a"), present("b"), present("b")], 1, False),
        ("two-moves", [present("a"), present("b"), present("c")], 2, False),
        ("unframed-in-middle", [present("a"), present(None), present("b")], 0, False),
    ]
    record = {
        "strings": [{"panel_refs": [panel for panel, *_ in cases[:-1]]}],
        "unassigned_panel_refs": ["unframed-in-middle"],
    }
    snapshots = [
        {"panels": [{"id": panel, "frame_ref": states[index]["frame_ref"]}
                    for panel, states, *_ in cases if states[index]["present"]]}
        for index in range(3)
    ]

    result = compare_frame_history(record, *snapshots, 0)

    assert result["counts"] == dict(changed_panels=6, moved_once=1, moved_twice=2, returned_to_original_frame=1)
    assert result["items"] == [
        {"panel_ref": panel, "states": states, "move_count": moves, "returned_to_original_frame": returned}
        for panel, states, moves, returned in cases if panel != "stable"
    ]
    assert result["page"] == {"offset": 0, "total": 6, "returned": 6, "next_offset": None}


def test_compare_two_pinned_saved_versions_with_independent_report_downloads(http):
    s = http.s
    first_report = report(s)
    _, _, first = accept(s, first_report)
    s.ctx = first
    second_report = report(s)
    _, _, second = accept(s, second_report)
    tools.commit(s, "solar-settings", {"expected_rev": second.graph["rev"],
        "project_changes": {"name": "Later"}}, second)

    response = _post_tracking_comparison(http, second.parent_version_id, section="saved_assignment_changes",
                        compare_to_version_id=str(first.parent_version_id))

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["is_head"] is False and result["drawing_changed"] is False
    output = result["output"]
    assert output["counts"] == dict(retained=6, newly_assigned=0, removed=0, reassigned=0)
    assert output["items"] == [] and output["labels_only"] is True
    assert first_report["report"]["content_sha256"] != second_report["report"]["content_sha256"]
    for side, saved, built in (("before", first, first_report), ("after", second, second_report)):
        revision = output[side]
        assert revision["version_id"] == str(saved.parent_version_id)
        assert revision["report"] == built["report"]
        assert revision["report_download_available"] is True
        download = http.client.get(revision["report"]["download"])
        assert download.status_code == 200, download.text
        assert sha256(download.content).hexdigest() == revision["report"]["content_sha256"]


def test_comparison_can_replay_an_unavailable_baseline_report(http, monkeypatch):
    s = http.s
    first_report = report(s)
    _, _, first = accept(s, first_report)
    s.ctx = first
    second_report = report(s)
    _, _, second = accept(s, second_report)
    meta, _ = se.artifacts.read_project_artifact(str(s.org), s.project, s.drawing,
                                                first_report["report"]["artifact_id"])
    scope = {key: meta[key] for key in ("organization_id", "project_id", "drawing_id")}
    monkeypatch.delitem(s.blobs, se.artifacts._key(scope, meta["content_sha256"], blob=True))

    response = _post_tracking_comparison(http, second.parent_version_id,
        section="saved_assignment_changes", compare_to_version_id=str(first.parent_version_id))

    assert response.status_code == 200, response.text
    comparison = response.json()["result"]["output"]
    assert comparison["counts"] == dict(retained=6, newly_assigned=0, removed=0, reassigned=0)
    assert comparison["before"]["report"] == dict(first_report["report"], download=None)
    assert comparison["before"]["report_download_available"] is False
    assert comparison["after"]["report"] == second_report["report"]
    assert comparison["after"]["report_download_available"] is True


@pytest.mark.parametrize("params", [
    {"section": "saved_assignment_changes"},
    {"section": "saved_assignment_changes", "compare_to_version_id": "head"},
    {"section": "strings", "compare_to_version_id": str(uuid4())},
    {"section": "saved_assignment_changes", "compare_to_version_id": str(uuid4()), "offset": 400001},
])
def test_comparison_selector_must_be_explicit_and_bounded(http, params):
    response = _post_tracking_comparison(http, http.s.ctx.parent_version_id, **params)

    assert response.status_code == 409
    assert "INVALID_SOLAREDGE_TRACKING_READ_REQUEST" in response.text


def test_comparison_refuses_unsaved_tracking_and_unknown_version(http):
    s = http.s
    _, _, saved = accept(s, report(s))
    unsaved = _post_tracking_comparison(http, saved.parent_version_id, section="saved_assignment_changes",
                       compare_to_version_id=str(s.ctx.parent_version_id))
    unknown = _post_tracking_comparison(http, saved.parent_version_id, section="saved_assignment_changes",
                        compare_to_version_id=str(uuid4()))

    assert unsaved.status_code == 409
    assert "SOLAREDGE_TRACKING_COMPARISON_REQUIRES_SAVED_TRACKING" in unsaved.text
    assert unknown.status_code == 404


def _assignment_revision(assignments, frames):
    return (
        {"strings": [
            {"panel_refs": panels, "pdf_matrix": 0, "pdf_inverter_id": 1,
             "pdf_string_input": number}
            for number, panels in assignments
        ]},
        {"frames": [{"id": name, "panel_refs": panels} for name, panels in frames]},
    )


def test_saved_assignments_distinguish_added_removed_reassigned_and_retained():
    before = _assignment_revision([(1, ["removed", "changed", "retained"])],
                      [("roof-a", ["removed", "changed", "retained"])])
    after = _assignment_revision([(2, ["changed", "new"]), (1, ["retained"])],
                     [("roof-b", ["changed", "new"]), ("roof-a", ["retained"])])

    result = compare(*before, *after, 0)

    assert result["counts"] == dict(retained=1, newly_assigned=1, removed=1, reassigned=1)
    assert result["changed_frame_count"] == 2
    changed, added, removed = result["items"]
    assert changed == {
        "panel_ref": "changed", "change": "reassigned",
        "before": {"frame_ref": "roof-a", "pdf_matrix": 0, "pdf_inverter_id": 1, "pdf_string_input": 1},
        "after": {"frame_ref": "roof-b", "pdf_matrix": 0, "pdf_inverter_id": 1, "pdf_string_input": 2},
    }
    assert added["change"] == "newly_assigned" and added["before"] is None
    assert removed["change"] == "removed" and removed["after"] is None
    assert compare(*after, *before, 0)["items"][0]["before"] == changed["after"]


def test_saved_assignment_without_a_source_frame_is_rejected():
    incomplete = _assignment_revision([(1, ["missing-panel"])], [])
    empty = _assignment_revision([], [])

    with pytest.raises(se.GraphValidationError, match="SOLAREDGE_IMPORT_RECORD_INVALID"):
        compare(*incomplete, *empty, 0)


def test_report_row_and_panel_order_do_not_change_assignments():
    before = _assignment_revision([(2, ["panel-c"]), (1, ["panel-a", "panel-b"])],
                      [("roof-a", ["panel-a", "panel-b"]), ("roof-b", ["panel-c"])])
    after = _assignment_revision([(1, ["panel-b", "panel-a"]), (2, ["panel-c"])],
                     [("roof-b", ["panel-c"]), ("roof-a", ["panel-b", "panel-a"])])

    result = compare(*before, *after, 0)

    assert result["counts"] == dict(retained=3, newly_assigned=0, removed=0, reassigned=0)
    assert result["items"] == []
    assert result["changed_frame_count"] == 0


def test_large_comparison_paginates_stably_and_keeps_the_same_totals():
    panels = [f"panel-{i:04d}" for i in reversed(range(PAGE_ITEMS + 1))]
    before = _assignment_revision([], [])
    after = _assignment_revision([(1, panels)], [("roof-a", panels)])

    first = compare(*before, *after, 0)
    last = compare(*before, *after, first["page"]["next_offset"])
    exhausted = compare(*before, *after, len(panels) + 1)

    assert [row["panel_ref"] for row in first["items"] + last["items"]] == sorted(panels)
    assert first["counts"] == last["counts"] == exhausted["counts"]
    assert last["page"] == dict(offset=PAGE_ITEMS, returned=1, total=len(panels), next_offset=None)
    assert exhausted["items"] == [] and exhausted["page"]["next_offset"] is None
