"""Exact canonical source, read population, computations and deferred output bounds."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import deps
import solar_artifacts
import solar_local_read as local
import solar_project_context as project
import solar_project_graph as graph_adapter
import solar_project_read as read
import solar_tools
from leaf_cloud_client import canonical_bytes
from solar_design_graph import GraphValidationError
from routers import project_drawings as routes
import test_sip_r3b_tools as tools_cases
import test_sip_r3b_chain as chain_cases
import test_sip_r5_routes as catalog_cases
from test_sip_r5_routes import lane as catalog_lane  # noqa: F401
from test_w1_design_graph import graph  # noqa: F401

SAFE = frozenset((
    "solar-select-by-zone", "solar-design-presets-list", "solar-autofill-plan",
    "solar-string-rebuild", "solar-string-data", "solar-color-strings", "solar-guardrails-read",
    "solar-electrical-schedules", "solar-cable-export", "solar-nec-ampacity-correction",
    "solar-nec-ac-voltage-drop", "solar-nec-conduit-fill", "solar-nec-feeder-ocpd",
    "solar-solaredge-tracking-read", "solar-takeoff", "solar-assignment-report"))
NEC = {
    "solar-nec-ampacity-correction": dict(base_ampacity=100, temp_factor=.91, conduit_factor=.8),
    "solar-nec-ac-voltage-drop": dict(current_a=100, one_way_length_ft=100,
        r_ohm_per_1000ft=.1, x_ohm_per_1000ft=0, power_factor=1, phase=1, source_voltage=480),
    "solar-nec-conduit-fill": dict(conductor_gauge="12 AWG", current_carrying_count=3,
        conduit_type="EMT", conductor_insulation="THWN2"),
    "solar-nec-feeder-ocpd": dict(continuous_current_a=100, is_continuous=True, egc_material="Copper"),
}
CALC = "solar-nec-ampacity-correction"


def setup(monkeypatch, *, through=chain_cases.through_equipment):
    monkeypatch.setenv("LEAF_SOLAR_PROJECT_RUN_ENABLED", "1")
    s = tools_cases.memory.__wrapped__(monkeypatch)
    s.ctx = through(s)[-1][2]
    s.tenant = deps.TenantContext(str(s.org), org_id=str(s.org), tier="hosted_pro", subject="reader")
    monkeypatch.setattr(deps, "find_tool", lambda name, tenant: solar_tools.trusted_record(name))
    monkeypatch.setattr(read.stored, "stored_job_entitlement_verdict", lambda org, kind: (None, None))
    monkeypatch.setattr(read.artifacts.write_loop, "drawing_mutations_refusal", lambda: None)
    return s


@pytest.fixture
def lane(monkeypatch):
    return setup(monkeypatch)


def run(s, tool=CALC, params=None, *, version=None, current=False, **changes):
    kwargs = {"catalog_digest": tools_cases.manifest(tool), "current": current}
    kwargs.update(changes)
    return read.run_project_read(s.tenant, s.project, s.drawing, version or s.head,
        tool, deepcopy(NEC[CALC] if params is None else params), **kwargs)


def output(s, tool=CALC, params=None, **kwargs):
    return run(s, tool, params, **kwargs)["result"]["output"]


def refused(code, operation):
    with pytest.raises((GraphValidationError, project.ProjectContextError)) as exc:
        operation()
    assert getattr(exc.value, "reason_code", getattr(exc.value, "code", None)) == code


def blocked(*args, **kwargs):
    pytest.fail("unexpected mutation or execution")


def test_sip_r6_exact_read_population(lane, monkeypatch):
    assert read.SUPPORTED_READ_TOOLS == SAFE and len(SAFE) == 16
    for declaration in solar_tools.entries():
        if declaration["name"] not in SAFE:
            refused("SIP_R6_TOOL_UNSUPPORTED", lambda: run(lane, declaration["name"], {}))
    before = list(lane.reads)
    monkeypatch.setattr(local, "_read_output", blocked)
    for tool in SAFE:
        refused("SIP_R6_TOOL_MANIFEST_MISMATCH", lambda: run(
            lane, tool, {}, catalog_digest="sha256:" + "0" * 64))
        with monkeypatch.context() as patch:
            record = solar_tools.trusted_record(tool)
            record["description"] += " changed"
            patch.setattr(deps, "find_tool", lambda *args: record)
            refused("SIP_R6_TOOL_MANIFEST_MISMATCH", lambda: run(lane, tool, {}))
    assert lane.reads == before
    with monkeypatch.context() as patch:
        declaration = deepcopy(solar_tools.get(CALC))
        declaration["trusted_inputs"] = ["pvcase_source"]
        original = solar_tools.get
        patch.setattr(solar_tools, "get", lambda name: declaration if name == CALC else original(name))
        refused("SIP_R6_TOOL_UNSUPPORTED", lambda: run(lane))


def test_sip_r6_exact_version_and_historical_read(lane):
    first = next(value for value in lane.versions.values() if value.seq == 2)
    selected = project.resolve_context(lane.tenant, lane.project, first.version_id,
                                       drawing_id=lane.drawing, write=False)
    ctx = graph_adapter.resolve_project_graph_context(selected)
    result = run(lane, version=first.version_id)["result"]
    assert result["input_version_id"] == str(first.version_id)
    assert result["input_intake_sha256"] == selected.intake_sha256
    assert result["graph_sha256"] == ctx.graph_sha256
    assert ctx.graph["rev"] == 1 and result["is_head"] is False
    assert result["head_version_id"] == str(lane.head)
    assert result["project_id"] == str(lane.project)
    assert result["graph_project_id"] == ctx.graph_project_id != str(lane.project)
    assert result["output_sha256"] == sha256(canonical_bytes(result["output"])).hexdigest()
    assert result["output_bytes"] == len(canonical_bytes(result["output"]))
    current = run(lane, current=True)["result"]
    historical = run(lane, current=False)["result"]
    assert current["request_sha256"] == historical["request_sha256"]


def test_sip_r6_nec_outputs(lane):
    results = {name: output(lane, name, params) for name, params in NEC.items()}
    for name, params in NEC.items():
        assert results[name] == local._load_builtin(name).run(deepcopy(lane.ctx.graph), deepcopy(params))
    assert results[CALC]["result"] == 72.8 and results[CALC]["units"] == "A"
    assert results["solar-nec-ac-voltage-drop"]["result"] == 0.4166666666666667
    fill = results["solar-nec-conduit-fill"]
    assert fill["success"] is True and fill["trade_size"] == "1/2"
    assert fill["fill_pct"] == 13.125 and fill["max_fill_pct"] == 40.0
    ocpd = results["solar-nec-feeder-ocpd"]
    assert ocpd["min_ocpd_a"] == ocpd["ocpd_rating_a"] == 125.0
    assert ocpd["egc_gauge"] == "6 AWG"


def test_sip_r6_takeoff_graph_and_absent_physical(lane, monkeypatch):
    monkeypatch.setattr(local.solar_physical_head, "load_physical_head", blocked)
    monkeypatch.setattr(read.native, "_canonical_state", blocked)
    result = run(lane, "solar-takeoff", {})["result"]
    summary = result["output"]["summary"]
    assert summary["maturity"] == "preview" and summary["complete"] is False
    assert summary["head"] is None
    lines = {line["line_id"]: line for line in summary["lines"]}
    assert lines["strings.count"]["quantity"] == str(len(lane.ctx.graph["strings"]))
    assert lines["strings.modules"]["quantity"] == str(sum(s["module_count"] for s in lane.ctx.graph["strings"]))
    assert lines["ground.modules"]["quantity"] is None
    assert lines["ground.modules"]["reason"] == "PHYSICAL_STATE_ABSENT"
    assert lines["phase_b.labor"]["priceable"] is False
    assert result["drawing_changed"] is False


def test_sip_r6_takeoff_selected_native_and_corrupt_refusal(lane, monkeypatch):
    import project_drawing_editor as editor
    original = project.resolve_context
    first = next(value for value in lane.versions.values() if value.seq == 2)
    def selected(*args, **kwargs):
        verified = original(*args, **kwargs)
        if verified.binding.input_version_id != first.version_id:
            return verified
        intake = {**verified.intake, read.native.KEY: {}}
        raw = canonical_bytes(intake)
        return replace(verified, intake=intake, intake_bytes=raw, intake_sha256=sha256(raw).hexdigest())
    monkeypatch.setattr(project, "resolve_context", selected)
    monkeypatch.setattr(local.solar_physical_head, "load_physical_head", blocked)
    # Invalid embedded metadata is a decoder refusal, never absent physical state.
    with pytest.raises(editor.EditorError) as exc:
        read.native._canonical_state(selected(lane.tenant, lane.project, first.version_id,
                                             drawing_id=lane.drawing, write=False))
    assert exc.value.code == "PROJECT_LAYOUT_NATIVE_METADATA_INVALID"
    refused("SIP_R6_ARTIFACT_SOURCE_MISMATCH", lambda:
        run(lane, "solar-takeoff", {}, version=first.version_id))
    response = routes._output_dispatch(lambda:
        run(lane, "solar-takeoff", {}, version=first.version_id))
    assert response.status_code == 500
    assert b'"reason_code":"SIP_R6_ARTIFACT_SOURCE_MISMATCH"' in response.body
    assert b"The project artifact does not match its source version." in response.body
    seen = []
    def decode(verified):
        seen.append(verified.binding.input_version_id)
        return ({"kind": "canonical_version_intake", "version_id": str(verified.binding.input_version_id),
                 "index": verified.binding.version.seq - 1,
                 "state": {"artifact_id": verified.intake_sha256, "content_sha256": "a" * 64}},
                {"units": {"meters_per_unit": 1.0}, "state": {}}, {})
    monkeypatch.setattr(read.native, "_canonical_state", decode)
    result = run(lane, "solar-takeoff", {}, version=first.version_id)["result"]
    assert seen == [first.version_id]
    assert run(lane, "solar-takeoff", {})["result"]["output"]["summary"]["head"] is None
    assert seen == [first.version_id]
    summary = result["output"]["summary"]
    ref = summary["head"]["state"]
    assert ref == {"schema": "leaf.solar-canonical-native-state-ref.v1",
                   "version_id": str(first.version_id), "intake_sha256": result["input_intake_sha256"],
                   "state_sha256": "a" * 64}
    assert "download" not in ref and "artifact_id" not in ref
    ground = next(line for line in summary["lines"] if line["line_id"] == "ground.modules")
    assert ground["reason"] == "TRACKER_ROWS_ABSENT"
    assert ground["source"]["drawing_version"] == first.seq
    module = local._load_builtin("solar-takeoff")
    wrapper = {"head": summary["head"], "document": {"units": {"meters_per_unit": 1.0}, "state": {}}}
    module._physical(wrapper)
    for key, value in (("schema", "other"), ("version_id", "head"), ("intake_sha256", "bad"),
                       ("state_sha256", "bad"), ("download", {})):
        invalid = deepcopy(wrapper)
        invalid["head"]["state"][key] = value
        refused("TAKEOFF_PHYSICAL_INPUT_INVALID", lambda: module._physical(invalid))


def test_sip_r6_graph_reports_and_no_file(lane):
    for tool in ("solar-select-by-zone", "solar-design-presets-list", "solar-autofill-plan",
                 "solar-string-rebuild", "solar-color-strings", "solar-guardrails-read"):
        params = {"zone_name": "Roof"} if tool == "solar-select-by-zone" else {}
        try:
            expected = local._load_builtin(tool).run(deepcopy(lane.ctx.graph), deepcopy(params))
        except GraphValidationError as exc:
            refused(exc.code, lambda: run(lane, tool, params))
        else:
            assert output(lane, tool, params) == expected
    assert output(lane, "solar-string-data", {}) == {
        "status": "no-file", "reason": "no-groups", "selected_strings": 1, "groups": 0}


def test_sip_r6_takeoff_catalog_uses_read_authority(catalog_lane, monkeypatch):
    import entitlements
    s = catalog_lane
    query = {"project_id": str(s.s.project), "drawing_id": str(s.s.drawing),
             "input_version_id": str(s.s.parent.version_id)}
    def state():
        return catalog_cases.states(s.client.get("/api/capabilities", params=query,
                                    headers=catalog_cases.headers(s)))["solar-takeoff"]
    granted = entitlements.entitlements_for
    monkeypatch.setattr(entitlements, "entitlements_for",
                        lambda *args, **kwargs: {**granted(*args, **kwargs), "run_read": True})
    available = state()
    assert available["project_read"] is True and available["engine_ready"] is True
    assert available["runnable"] is True and available["admission_checked"] is False
    query.pop("input_version_id")
    assert state()["project_read"] is False
    query["input_version_id"] = str(s.s.parent.version_id)
    s.tools["solar-takeoff"]["description"] += " changed"
    assert state()["project_read"] is False and state()["engine_ready"] is False
    s.tools["solar-takeoff"] = solar_tools.trusted_record("solar-takeoff")
    monkeypatch.setattr(entitlements, "entitlements_for",
                        lambda *args, **kwargs: {**granted(*args, **kwargs), "run_read": False})
    assert state()["project_read"] is False and state()["engine_ready"] is False
    assert not s.records


def test_sip_r6_currentness_and_sizing_refusals(lane, monkeypatch):
    first = next(value for value in lane.versions.values() if value.seq == 2)
    refused("SIP_R6_STALE_CURRENT", lambda: run(lane, version=first.version_id, current=True))
    for tool in ("solar-electrical-schedules", "solar-cable-export"):
        refused("SOLAR_OUTPUT_NOT_CURRENT", lambda: run(lane, tool, {}))
        response = routes._output_dispatch(lambda: run(lane, tool, {}))
        assert response.status_code == 409
        assert b"The Solar read was refused for this version." in response.body
    refused("SCHEDULES_ZONE_SIZING_UNSUPPORTED", lambda:
        local._load_builtin("solar-cable-export")._sizer(lane.ctx.graph))
    original = local._load_builtin(CALC).run
    source = lane.head
    def moved(graph, params):
        lane.head = first.version_id
        return original(graph, params)
    monkeypatch.setattr(local._load_builtin(CALC), "run", moved)
    refused("SIP_R6_STALE_CURRENT", lambda: run(lane, version=source, current=True))
    assert routes._output_failure("SIP_R6_STALE_CURRENT").status_code == 409
    lane.head = source
    writes = list(lane.writes)
    def moved_file(graph, params):
        lane.head = first.version_id
        return solar_artifacts.ArtifactOutput({}, "application/json", "Moved.json", b"{}")
    monkeypatch.setattr(local._load_builtin(CALC), "run", moved_file)
    refused("SIP_R6_STALE_CURRENT", lambda: run(lane, version=source, current=True))
    assert lane.writes == writes


def test_sip_r6_no_publication_and_bounds(lane, monkeypatch):
    params = {**NEC[CALC], "drawing_id": str(lane.drawing)}
    before = deepcopy(params), deepcopy(lane.versions), list(lane.calls), list(lane.writes)
    assert read.run_project_read(lane.tenant, lane.project, lane.drawing, lane.head,
        CALC, params, catalog_digest=tools_cases.manifest(CALC))["result"]["drawing_changed"] is False
    assert (params, lane.versions, lane.calls, lane.writes) == before
    for args in ((str(lane.project), lane.drawing, lane.head, NEC[CALC], False),
                 (lane.project, lane.drawing, lane.head, [], False),
                 (lane.project, lane.drawing, lane.head, {"x": float("nan")}, False),
                 (lane.project, lane.drawing, lane.head, NEC[CALC], 1)):
        proj, drawing, version, parameters, current = args
        refused("SIP_R6_INVALID_REQUEST", lambda: read.run_project_read(
            lane.tenant, proj, drawing, version, CALC, parameters,
            catalog_digest=tools_cases.manifest(CALC), current=current))
    for module_name in ("solar_project_read.py", "solar_project_artifacts.py"):
        source = (Path(__file__).resolve().parents[1] / module_name).read_text(encoding="utf-8")
        for name in ("acquire_project_checkout", "submit_project_graph_job", "publish_project_graph_commit",
                     "publish_project_version", "load_manifest", "broker"):
            assert name not in source
    for count in (read.MAX_OUTPUT_BYTES, read.MAX_OUTPUT_BYTES - 100):
        with monkeypatch.context() as patch:
            patch.setattr(local._load_builtin(CALC), "run", lambda *args: {"x": "a" * count})
            refused("READ_OUTPUT_LIMIT_EXCEEDED", lambda: run(lane))
        assert lane.writes == before[-1]
    with monkeypatch.context() as patch:
        patch.setattr(local._load_builtin(CALC), "run", lambda *args:
            solar_artifacts.ArtifactOutput({"x": "a" * read.MAX_OUTPUT_BYTES},
                "application/json", "Bound.json", b"{}"))
        refused("READ_OUTPUT_LIMIT_EXCEEDED", lambda: run(lane))
    assert lane.writes == before[-1]
    with monkeypatch.context() as patch:
        prepared = []
        finish = read.artifacts.ProjectArtifactSink.finish
        def retained(sink, candidate):
            prepared.append(candidate.ref)
            return finish(sink, candidate)
        patch.setattr(read.artifacts.ProjectArtifactSink, "finish", retained)
        patch.setattr(local._load_builtin(CALC), "run", lambda *args:
            solar_artifacts.ArtifactOutput({"x": "a" * (read.MAX_OUTPUT_BYTES - 1400)},
                "application/json", "Bound.json", b"{}"))
        refused("READ_OUTPUT_LIMIT_EXCEEDED", lambda: run(lane))
        assert len(prepared) == 1
    assert lane.writes == before[-1]
    for value in (None, "0", "true", "1 ", " 1", "01", ""):
        if value is None:
            monkeypatch.delenv("LEAF_SOLAR_PROJECT_RUN_ENABLED", raising=False)
        else:
            monkeypatch.setenv("LEAF_SOLAR_PROJECT_RUN_ENABLED", value)
        refused("project_execution_disabled", lambda: run(lane))


@pytest.fixture
def estimate_lane(lane, monkeypatch):
    """Instrument the real editor boundary; selected successor is a verified read double."""
    import json
    import project_estimate_custody as custody
    s = lane
    s.source_id = s.head
    s.source = project.resolve_context(s.tenant, s.project, s.source_id, drawing_id=s.drawing)
    s.raw_dxf = b"unchanged canonical DXF source\r\n"
    s.publications = []
    s.successor_id = UUID(int=999999)
    s.card = {"schema": "leaf.solar-estimate-rate-card.v1", "label": "TEST RATES",
              "version": "test-v7", "currency": "USD", "rates": [
                  {"line_id": "strings.modules", "unit": "module", "rate": "1.25"}]}
    # Match the real E1 unit, rather than inventing quantities or a takeoff result.
    summary = run(s, "solar-takeoff", {})["result"]["output"]["summary"]
    s.card["rates"][0]["unit"] = next(row["unit"] for row in summary["lines"]
                                                 if row["line_id"] == "strings.modules")
    s.request_id = UUID(int=999998)
    s.capability = "boundary-capability"
    s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
    def capture(tenant, proj, drawing, parent, raw, **kwargs):
        s.publications.append((tenant, proj, drawing, parent, raw, deepcopy(kwargs)))
        return deepcopy(s.receipt)
    monkeypatch.setattr(custody.editor, "save_dxf", capture)
    monkeypatch.setattr(custody.editor, "read_dxf", lambda *args: (s.raw_dxf, sha256(s.raw_dxf).hexdigest()))
    s.resolve_original = project.resolve_context
    def selected(tenant, proj, version, **kwargs):
        if version == s.successor_id and proj == s.project and kwargs.get("drawing_id") == s.drawing:
            return s.successor
        return s.resolve_original(tenant, proj, version, **kwargs)
    monkeypatch.setattr(project, "resolve_context", selected)
    def save(card=None):
        return custody.save_estimate(s.tenant, s.project, s.drawing, s.source_id,
            s.card if card is None else card, catalog_digest=tools_cases.manifest("solar-takeoff"),
            request_id=s.request_id, capability=s.capability)
    s.save_estimate = save
    s.saved = save()
    s.snapshot_bytes = s.publications[-1][-1]["_restored_intake"]
    version = deepcopy(s.source.binding.version)
    version.version_id = s.successor_id
    version.seq += 1
    binding = replace(s.source.binding, input_version_id=s.successor_id,
                      head_version_id=s.successor_id, is_head=True, version=version)
    s.successor = replace(s.source, binding=binding, intake_bytes=s.snapshot_bytes,
        intake=json.loads(s.snapshot_bytes), intake_sha256=sha256(s.snapshot_bytes).hexdigest())
    return s


def test_estimate_canonical_save_and_exact_historical_retry(estimate_lane):
    import project_estimate_custody as custody
    s = estimate_lane
    original = deepcopy(s.source.intake)
    card = deepcopy(s.card)
    result = s.saved["result"]
    estimate = result["estimate"]
    assert result["publication"] == s.receipt and result["saved"] is True
    assert result["content_sha256"] == estimate["content_sha256"]
    assert estimate["rate_version"] == "test-v7"
    assert estimate["source_binding"] == {"organization_id": str(s.org),
        "project_id": str(s.project), "drawing_id": str(s.drawing),
        "input_version_id": str(s.source_id), "intake_sha256": s.source.intake_sha256,
        "graph_sha256": s.source.intake["solar_design_graph_sha256"]}
    takeoff = run(s, "solar-takeoff", {})["result"]["output"]["summary"]
    assert estimate == custody.material.price_takeoff(takeoff, card,
                                                     source_binding=estimate["source_binding"])
    companion = deepcopy(s.successor.intake)
    snapshot = companion.pop(custody.KEY)
    assert companion == original and s.card == card and s.source.intake == original
    assert snapshot == {"schema": custody.SNAPSHOT_SCHEMA,
        "estimate": custody.material.encode_estimate(estimate).decode(),
        "source_dxf_sha256": sha256(s.raw_dxf).hexdigest(), "source_version_id": str(s.source_id)}
    first = deepcopy(s.publications[0])
    assert first[1:5] == (s.project, s.drawing, s.source_id, s.raw_dxf)
    assert first[-1]["capability"] == s.capability and first[-1]["request_id"] == s.request_id
    s.head = s.successor_id
    assert s.save_estimate() == s.saved
    assert s.publications[-1] == first


@pytest.mark.parametrize("floor, low_rate, high_rate, measured_total, billed_total", [
    ("16.20", "12.50", "7.50", "25.00", "16.20"),
    ("36.50", "25.20", "18.00", "50.40", "36.50"),
    ("18.00", "16.00", "10.00", "32.00", "20.00"),
])
def test_estimate_saves_volume_tier_quantity_basis(
        estimate_lane, floor, low_rate, high_rate, measured_total, billed_total):
    from decimal import Decimal
    import project_estimate_custody as custody

    s = estimate_lane
    original = custody.material.encode_estimate(s.saved["result"]["estimate"])
    previous = s.successor
    card = deepcopy(s.card)
    rate = card["rates"][0]
    line_id = rate["line_id"]
    measured = Decimal(next(row["quantity"] for row in s.saved["result"]["estimate"]["lines"]
                            if row["line_id"] == line_id))
    billed = str(int(measured * 2))
    rate.update(
        increment=billed, increment_semantics="ceil_quantity_before_pricing",
        tier_mode="volume", tiers=[{"up_to": str(measured), "rate": low_rate},
                                   {"up_to": None, "rate": high_rate}],
        price_basis=str(measured), basis_unit=rate["unit"],
        minimum_amount=floor, minimum_semantics="per_line_floor_after_rounding",
    )
    for sequence, (basis, total) in enumerate(
            [("measured", measured_total), ("billed", billed_total), (None, billed_total)], 1):
        if basis is None:
            rate.pop("tier_quantity_basis")
        else:
            rate["tier_quantity_basis"] = basis
        s.request_id = UUID(int=2000000 + sequence)
        s.successor_id = UUID(int=2000010 + sequence)
        s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
        saved = s.save_estimate(card)["result"]["estimate"]
        row = next(row for row in saved["lines"] if row["line_id"] == line_id)
        assert (row["quantity"], row["billed_quantity"], row["amount"]) == (str(measured), billed, total)
        assert saved["rate_card"] == card and saved["priced_subtotal"] == total
        raw = s.publications[-1][-1]["_restored_intake"]
        binding = replace(previous.binding, input_version_id=s.successor_id,
                          version=replace(previous.binding.version, version_id=s.successor_id))
        s.successor = replace(previous, binding=binding, intake_bytes=raw, intake=json.loads(raw),
                              intake_sha256=sha256(raw).hexdigest())
        reopened = custody.read_estimate(s.tenant, s.project, s.drawing, s.successor_id)["result"]["estimate"]
        assert custody.material.encode_estimate(reopened) == custody.material.encode_estimate(saved)
    assert custody.material.encode_estimate(json.loads(previous.intake[custody.KEY]["estimate"])) == original


def test_estimate_reopen_empty_and_changed_source(estimate_lane, monkeypatch):
    import project_estimate_custody as custody
    s = estimate_lane
    def reopen():
        return custody.read_estimate(s.tenant, s.project, s.drawing, s.successor_id)
    reopened = reopen()["result"]
    assert reopened["estimate"] == s.saved["result"]["estimate"]
    identity = {"organization_id": str(s.org), "project_id": str(s.project),
                "drawing_id": str(s.drawing), "input_version_id": str(s.successor_id)}
    assert {key: reopened[key] for key in identity} == identity
    assert reopened["estimate"]["source_binding"]["input_version_id"] == str(s.source_id)
    empty = custody.read_estimate(s.tenant, s.project, s.drawing, s.source_id)["result"]
    assert empty == {"schema": custody.RESULT_SCHEMA, "saved": False,
                     **identity, "input_version_id": str(s.source_id)}
    monkeypatch.setattr(custody.editor, "read_dxf", lambda *args:
        (b"edited" if args[-1] == s.successor_id else s.raw_dxf, "unused"))
    refused("ESTIMATE_SOURCE_CHANGED", reopen)
    monkeypatch.setattr(custody.editor, "read_dxf", lambda *args: (s.raw_dxf, "unused"))
    intake = deepcopy(s.successor.intake)
    intake["solar_design_graph"]["project"]["name"] = "Changed estimate source"
    intake["solar_design_graph_sha256"] = sha256(canonical_bytes(intake["solar_design_graph"])).hexdigest()
    raw = canonical_bytes(intake)
    s.successor = replace(s.successor, intake=intake, intake_bytes=raw, intake_sha256=sha256(raw).hexdigest())
    refused("ESTIMATE_SOURCE_CHANGED", reopen)
    assert custody.read_estimate(s.tenant, s.project, s.drawing, s.source_id)["result"]["saved"] is False


@pytest.mark.parametrize("change", ["shape", "version", "project", "intake"])
def test_estimate_refuses_wrong_snapshot_source(estimate_lane, change):
    import project_estimate_custody as custody
    s = estimate_lane
    intake = deepcopy(s.successor.intake)
    snapshot = intake[custody.KEY]
    if change == "shape":
        snapshot["extra"] = True
        reason = "ESTIMATE_SNAPSHOT_INVALID"
    elif change == "version":
        snapshot["source_version_id"] = str(UUID(int=11111))
        reason = "ESTIMATE_SOURCE_MISMATCH"
    else:
        estimate = custody.material.decode_estimate(snapshot["estimate"])
        binding = deepcopy(estimate["source_binding"])
        takeoff = deepcopy(estimate["takeoff"])
        if change == "project":
            binding["project_id"] = str(UUID(int=11111))
            takeoff["source"]["project_id"] = binding["project_id"]
        else:
            binding["intake_sha256"] = "0" * 64
        changed = custody.material.price_takeoff(takeoff, estimate["rate_card"], source_binding=binding)
        snapshot["estimate"] = custody.material.encode_estimate(changed).decode()
        reason = "ESTIMATE_SOURCE_MISMATCH"
    raw = canonical_bytes(intake)
    s.successor = replace(s.successor, intake=intake, intake_bytes=raw, intake_sha256=sha256(raw).hexdigest())
    refused(reason, lambda: custody.read_estimate(s.tenant, s.project, s.drawing, s.successor_id))


def test_estimate_publication_refusals_propagate(estimate_lane, monkeypatch):
    import project_estimate_custody as custody
    s = estimate_lane
    before = deepcopy(s.source.intake), len(s.publications)
    for reason in ("STALE_VERSION", "CHECKOUT_DENIED", "CHECKOUT_REQUIRED"):
        def deny(*args, **kwargs):
            project.refuse(reason)
        monkeypatch.setattr(custody.editor, "save_dxf", deny)
        refused("SIP_R1_" + reason, s.save_estimate)
    def conflict(*args, **kwargs):
        raise project.ProjectContextError("SIP_R2_IDEMPOTENCY_CONFLICT")
    monkeypatch.setattr(custody.editor, "save_dxf", conflict)
    changed = {**s.card, "version": "changed-card"}
    refused("SIP_R2_IDEMPOTENCY_CONFLICT", lambda: s.save_estimate(changed))
    def no_write(tenant, proj, *, write):
        if write:
            project.refuse("PROJECT_FORBIDDEN")
        return s.org, s.actor
    monkeypatch.setattr(project, "_access", no_write)
    refused("SIP_R1_PROJECT_FORBIDDEN", s.save_estimate)
    monkeypatch.setattr(custody.entitlements, "entitlements_for", lambda *args: {"run_read": False})
    assert custody.read_estimate(s.tenant, s.project, s.drawing, s.successor_id).status_code == 403
    monkeypatch.setattr(project, "_access", lambda *args, **kwargs: (s.org, s.actor))
    assert s.save_estimate().status_code == 403
    assert (s.source.intake, len(s.publications)) == before


def test_estimate_parent_router_save_read_export_and_request_guards(estimate_lane, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import project_estimate_custody as custody
    s = estimate_lane
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: s.tenant
    client = TestClient(app)
    base = f"/api/projects/{s.project}/drawings/{s.drawing}/versions/"
    url = base + str(s.source_id) + "/estimates"
    saved_url = base + str(s.successor_id) + "/estimates"
    headers = {"Idempotency-Key": str(s.request_id), "X-Checkout-Capability": s.capability}
    body = {"rate_card": s.card, "catalog_digest": tools_cases.manifest("solar-takeoff")}
    saved = client.post(url, json=body, headers=headers)
    assert saved.status_code == 200 and saved.json()["result"] == s.saved["result"]
    reopened = client.get(saved_url)
    assert reopened.status_code == 200 and reopened.json()["result"]["estimate"] == s.saved["result"]["estimate"]
    identity = {"organization_id": str(s.org), "project_id": str(s.project),
                "drawing_id": str(s.drawing), "input_version_id": str(s.successor_id)}
    assert {key: reopened.json()["result"][key] for key in identity} == identity
    empty = client.get(url)
    assert empty.status_code == 200
    assert empty.json()["result"] == {"schema": custody.RESULT_SCHEMA, "saved": False,
                                     **identity, "input_version_id": str(s.source_id)}
    exported = client.get(saved_url + "/export")
    assert exported.status_code == 200
    assert exported.content == custody.material.encode_estimate(s.saved["result"]["estimate"])
    assert exported.headers["etag"] == '"' + s.saved["result"]["content_sha256"] + '"'
    assert exported.headers["content-disposition"] == 'attachment; filename="estimate.json"'
    assert exported.headers["content-type"] == "application/json"
    assert client.get(url + "/export").status_code == 404
    before = len(s.publications)
    for content, media, status in ((b'{"rate_card":{},"rate_card":{},"catalog_digest":"x"}', "application/json", 400),
            (b'{"rate_card":{},"catalog_digest":NaN}', "application/json", 400),
            (b" " * 262145, "application/json", 413), (b"{}", "text/plain", 415),
            (b'{"rate_card":{},"catalog_digest":"x","total":1}', "application/json", 400)):
        response = client.post(url, content=content, headers={**headers, "Content-Type": media})
        assert response.status_code == status, response.text
        assert response.headers["cache-control"] == "no-store"
    response = client.post(url, json=body, headers={**headers, "X-Project-Id": str(UUID(int=111))})
    assert response.status_code == 404 and response.headers["cache-control"] == "no-store"
    response = client.post(url, json=body)
    assert response.status_code == 400 and response.headers["cache-control"] == "no-store"
    assert len(s.publications) == before
    assert saved.headers["cache-control"] == reopened.headers["cache-control"] == exported.headers["cache-control"] == "no-store"
    monkeypatch.setattr(custody.editor, "read_dxf", lambda *args:
        (b"later drawing edit" if args[-1] == s.successor_id else s.raw_dxf, "unused"))
    stale = client.get(saved_url + "/export")
    assert stale.status_code == 409 and stale.headers["cache-control"] == "no-store"
    assert stale.json()["error"]["reason_code"] == "ESTIMATE_SOURCE_CHANGED"
    assert "priced_subtotal" not in stale.text
    assert s.successor.intake[custody.KEY]["estimate"].encode() == exported.content
    def no_tenant():
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="private authentication detail")
    app.dependency_overrides[deps.require_active_tenant] = no_tenant
    response = client.get(saved_url)
    assert response.status_code == 401 and response.headers["cache-control"] == "no-store"
    assert "private authentication detail" not in response.text


@pytest.mark.parametrize("overrides, minimum, total", [
    ({"as_of": "2026-01-01"}, None, "30.00"),
    ({}, None, "32.02"),
    ({"as_of": "2029-01-01"}, None, "36.49"),
    ({"base_date": "2024-02-29", "as_of": "2025-02-27"}, None, "30.00"),
    ({"base_date": "2024-02-29", "as_of": "2025-02-28"}, None, "32.02"),
    ({}, "33.00", "33.00"),
    ({"base_date": "2026-01-02", "as_of": "2026-01-01"}, None, None),
    ({"base_date": "2026-W01-4"}, None, None),
    ({"annual_basis_points": True}, None, None),
    ({"annual_basis_points": 10001}, None, None),
    ({"as_of": "2127-01-01"}, None, None),
    ({"rounding": "half_up"}, None, None),
], ids=["base-date", "one-anniversary-half-even", "three-anniversaries",
        "leap-anniversary-eve", "leap-anniversary", "fixed-floor", "reversed-dates",
        "noncanonical-date", "boolean-basis-points", "basis-points-limit", "anniversary-limit",
        "unsupported-rounding"])
def test_estimate_anniversary_escalation(estimate_lane, monkeypatch, overrides, minimum, total):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s = estimate_lane
    prior_id, prior = s.successor_id, s.successor
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: s.tenant
    client = TestClient(app)
    base = f"/api/projects/{s.project}/drawings/{s.drawing}/versions"
    prior_url = f"{base}/{prior_id}/estimates/export"
    original = client.get(prior_url)
    assert original.status_code == 200

    card = deepcopy(s.card)
    rate = card["rates"][0]
    rate.update(rate="0.25", increment="120", increment_semantics="ceil_quantity_before_pricing")
    if minimum is not None:
        rate.update(minimum_amount=minimum, minimum_semantics="per_line_floor_after_rounding")
    card["cost_escalation"] = {
        "base_date": "2026-01-01", "as_of": "2027-01-01", "annual_basis_points": 675,
        "compound": "anniversary", "rounding": "half_even_final_cent", **overrides,
    }
    s.request_id = UUID(int=2200001)
    s.successor_id = UUID(int=2200002)
    s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
    resolve = project.resolve_context

    def resolve_both(tenant, proj, version_id, **kwargs):
        if version_id == prior_id and proj == s.project and kwargs.get("drawing_id") == s.drawing:
            return prior
        return resolve(tenant, proj, version_id, **kwargs)

    monkeypatch.setattr(project, "resolve_context", resolve_both)
    response = client.post(f"{base}/{s.source_id}/estimates",
        json={"rate_card": card, "catalog_digest": tools_cases.manifest("solar-takeoff")},
        headers={"Idempotency-Key": str(s.request_id), "X-Checkout-Capability": s.capability})
    if total is None:
        assert response.status_code == 400
        assert response.json()["error"]["reason_code"] == "ESTIMATE_RATE_CARD_INVALID"
        assert len(s.publications) == 1
    else:
        assert response.status_code == 200, response.text
        assert len(s.publications) == 2
        saved = response.json()["result"]["estimate"]
        line = next(row for row in saved["lines"] if row["line_id"] == rate["line_id"])
        assert (line["billed_quantity"], line["rate"], line["amount"]) == ("120", "0.25", total)
        assert saved["priced_subtotal"] == total
        assert saved["rate_card"] == card
        raw = s.publications[-1][-1]["_restored_intake"]
        binding = replace(prior.binding, input_version_id=s.successor_id,
                          version=replace(prior.binding.version, version_id=s.successor_id))
        s.successor = replace(prior, binding=binding, intake_bytes=raw, intake=json.loads(raw),
                              intake_sha256=sha256(raw).hexdigest())
        new_url = f"{base}/{s.successor_id}/estimates"
        reopened, exported = (client.get(url) for url in (new_url, new_url + "/export"))
        assert reopened.status_code == exported.status_code == 200
        assert reopened.json()["result"]["estimate"] == exported.json() == saved
        assert exported.headers["etag"] == '"' + saved["content_sha256"] + '"'
    again = client.get(prior_url)
    assert again.status_code == 200
    assert (again.content, again.headers["etag"]) == (original.content, original.headers["etag"])


@pytest.mark.parametrize("bps, released, held", [
    (0, 0, 0), (750, 0, 225), (750, 100, 125), (750, 225, 0),
    (15, 0, 4), (25, 0, 8), (10000, 0, 3000),
    (750, 226, None), (True, 0, None), (750, True, None), (10001, 0, None),
])
def test_estimate_retainage(estimate_lane, bps, released, held):
    import project_estimate_custody as custody

    s = estimate_lane
    prior = s.successor
    original = custody.material.encode_estimate(s.saved["result"]["estimate"])
    card = deepcopy(s.card)
    rate = card["rates"][0]
    rate.update(rate="0.25", increment="120", increment_semantics="ceil_quantity_before_pricing")
    card["retainage"] = {
        "contract_basis": "priced_subtotal", "withhold_basis_points": bps, "released_cents": released,
    }
    s.request_id = UUID(int=2200004)
    s.successor_id = UUID(int=2200005)
    s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
    if held is None:
        refused("ESTIMATE_RATE_CARD_INVALID", lambda: s.save_estimate(card))
        assert len(s.publications) == 1
        return

    saved = s.save_estimate(card)["result"]["estimate"]
    assert len(s.publications) == 2
    line = next(row for row in saved["lines"] if row["line_id"] == rate["line_id"])
    assert line["amount"] == saved["priced_subtotal"] == "30.00"
    assert saved["payment"] == {"withheld_cents": held, "payable_cents": 3000 - held}
    assert saved["rate_card"] == card
    raw = s.publications[-1][-1]["_restored_intake"]
    binding = replace(prior.binding, input_version_id=s.successor_id,
                      version=replace(prior.binding.version, version_id=s.successor_id))
    s.successor = replace(prior, binding=binding, intake_bytes=raw, intake=json.loads(raw),
                          intake_sha256=sha256(raw).hexdigest())
    reopened = custody.read_estimate(s.tenant, s.project, s.drawing, s.successor_id)["result"]["estimate"]
    assert custody.material.encode_estimate(reopened) == custody.material.encode_estimate(saved)
    assert prior.intake[custody.KEY]["estimate"].encode() == original


@pytest.mark.parametrize("overrides,rate,expected", [
    ({}, "0.25", ("3.75", "2.40", "36.15", "3000")),
    ({"method": "sequential"}, "0.25", ("3.75", "2.70", "36.45", "3375")),
    ({"method": "sequential", "overhead_bps": 0, "profit_bps": 0}, "0.25",
     ("0.00", "0.00", "30.00", "3000")),
    ({"method": "sequential", "overhead_bps": 15, "profit_bps": 15}, "0.25",
     ("0.04", "0.05", "30.09", "3004")),
    ({"overhead_bps": 25, "profit_bps": 15}, "0.25", ("0.08", "0.04", "30.12", "3000")),
    ({}, "0", ("0.00", "0.00", "0.00", "0")),
    ({}, None, (None, None, None, None)),
    ({"order": ["profit", "overhead"]}, "0.25", None),
    ({"method": "other"}, "0.25", None),
    ({"profit_bps": True}, "0.25", None),
    ({"profit_bps": -1}, "0.25", None),
    ({"overhead_bps": 10001}, "0.25", None),
    ({"rounding": "half_up"}, "0.25", None),
    ({"extra": 1}, None, None),
], ids=["additive", "sequential", "zero-rates", "sequential-rounded-basis", "ties-to-even",
        "zero-priced-base", "unpriced-base", "reversed-order", "unknown-method", "boolean-bps",
        "negative-bps", "excess-bps", "unknown-rounding", "invalid-without-prices"])
def test_estimate_overhead_profit(estimate_lane, monkeypatch, overrides, rate, expected):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s = estimate_lane
    prior_id, prior = s.successor_id, s.successor
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: s.tenant
    client = TestClient(app)
    base = f"/api/projects/{s.project}/drawings/{s.drawing}/versions"
    prior_url = f"{base}/{prior_id}/estimates/export"
    original = client.get(prior_url)
    assert original.status_code == 200

    card = deepcopy(s.card)
    if rate is None:
        card["rates"] = []
    else:
        card["rates"][0].update(rate=rate, increment="120", increment_semantics="ceil_quantity_before_pricing")
    policy = {"method": "additive", "overhead_bps": 1250, "profit_bps": 800,
              "order": ["overhead", "profit"], "rounding": "half_even_each_charge", **overrides}
    card["overhead_profit"] = policy
    if rate is not None:
        card["retainage"] = {"contract_basis": "priced_subtotal", "withhold_basis_points": 1000, "released_cents": 0}
    s.request_id = UUID(int=2200006)
    s.successor_id = UUID(int=2200007)
    s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
    resolve = project.resolve_context

    def resolve_both(tenant, proj, version_id, **kwargs):
        if version_id == prior_id and proj == s.project and kwargs.get("drawing_id") == s.drawing:
            return prior
        return resolve(tenant, proj, version_id, **kwargs)

    monkeypatch.setattr(project, "resolve_context", resolve_both)
    response = client.post(f"{base}/{s.source_id}/estimates",
        json={"rate_card": card, "catalog_digest": tools_cases.manifest("solar-takeoff")},
        headers={"Idempotency-Key": str(s.request_id), "X-Checkout-Capability": s.capability})
    if expected is None:
        assert response.status_code == 400
        assert response.json()["error"]["reason_code"] == "ESTIMATE_RATE_CARD_INVALID"
        assert len(s.publications) == 1
    else:
        assert response.status_code == 200, response.text
        assert len(s.publications) == 2
        saved = response.json()["result"]["estimate"]
        old = original.json()
        overhead, profit, subtotal, profit_basis = expected
        ids = ("estimate.overhead", "estimate.profit")
        charges = [row for row in saved["lines"] if row["line_id"] in ids]
        assert saved["takeoff"] == old["takeoff"]
        assert saved["rate_card"] == card and saved["priced_subtotal"] == subtotal
        assert saved["unpriced_count"] == old["unpriced_count"] + (rate is None)
        if subtotal is None:
            assert charges == []
            assert "payment" not in saved
        else:
            assert [row["line_id"] for row in charges] == list(ids)
            assert [row["amount"] for row in charges] == [overhead, profit]
            assert [row["source"] for row in charges] == [
                {"method": policy["method"], "basis_cents": "0" if rate == "0" else "3000",
                 "basis_points": policy["overhead_bps"]},
                {"method": policy["method"], "basis_cents": profit_basis, "basis_points": policy["profit_bps"]},
            ]
            total_cents = int(subtotal.replace(".", ""))
            assert sum(int(row["amount"].replace(".", "")) for row in saved["lines"] if row["amount"] is not None) == total_cents
            withheld = round(total_cents / 10)
            assert saved["payment"] == {"withheld_cents": withheld, "payable_cents": total_cents - withheld}
        raw = s.publications[-1][-1]["_restored_intake"]
        binding = replace(prior.binding, input_version_id=s.successor_id,
                          version=replace(prior.binding.version, version_id=s.successor_id))
        s.successor = replace(prior, binding=binding, intake_bytes=raw, intake=json.loads(raw),
                              intake_sha256=sha256(raw).hexdigest())
        new_url = f"{base}/{s.successor_id}/estimates"
        reopened, exported = (client.get(url) for url in (new_url, new_url + "/export"))
        assert reopened.status_code == exported.status_code == 200
        assert reopened.json()["result"]["estimate"] == exported.json() == saved
        assert exported.headers["etag"] == '"' + saved["content_sha256"] + '"'

        for before, after, from_existing in ((prior_id, s.successor_id, False), (s.successor_id, prior_id, True)):
            response = client.get(f"{base}/{before}/estimates/compare", params={"compare_version_id": str(after)})
            assert response.status_code == 200, response.text
            diff = response.json()["result"]
            assert sum(int(row["subtotal_delta_cents"]) for row in diff["lines"]) == int(diff["subtotal_delta_cents"])
            diff_charges = [row for row in diff["lines"] if row["line_id"] in ids]
            existing, absent = ("before", "after") if from_existing else ("after", "before")
            assert [row[existing]["amount"] for row in diff_charges] == [row["amount"] for row in charges]
            assert all(row[absent]["amount"] is None for row in diff_charges)
    again = client.get(prior_url)
    assert again.status_code == 200
    assert (again.content, again.headers["etag"]) == (original.content, original.headers["etag"])


@pytest.mark.parametrize("terms,expected,overtime,with_financial_terms", [
    ({"worked_minutes": 450}, "180.00", 0, False),
    ({"worked_minutes": 480}, "192.00", 0, False),
    ({"worked_minutes": 510}, "210.00", 30, False),
    ({"worked_minutes": 510, "extra_premium_percent": 0}, "204.00", 30, False),
    ({"worked_minutes": 3, "ordinary_hour_cents": 10}, "0.00", 0, False),
    ({"worked_minutes": 9, "ordinary_hour_cents": 10}, "0.02", 0, False),
    ({"worked_minutes": 510}, "252.00", 30, True),
    ({"worked_minutes": True}, None, None, False),
    ({"threshold_minutes": -1}, None, None, False),
    ({"extra_premium_percent": 1001}, None, None, False),
    ({"ordinary_hour_cents": 12.5}, None, None, False),
    ({"extra_field": 1}, None, None, False),
], ids=["below", "at", "above", "no-premium", "even-down", "even-up", "labor-only-with-markups",
        "boolean-minutes", "negative-threshold", "excess-premium", "fractional-cents", "unknown-field"])
def test_shift_overtime_save_reopen_compare_and_export(
    estimate_lane, monkeypatch, terms, expected, overtime, with_financial_terms,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s = estimate_lane
    prior_id, prior = s.successor_id, s.successor
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: s.tenant
    client = TestClient(app)
    base = f"/api/projects/{s.project}/drawings/{s.drawing}/versions"
    prior_url = f"{base}/{prior_id}/estimates/export"
    original = client.get(prior_url)
    assert original.status_code == 200
    card = deepcopy(s.card)
    card["overtime"] = {"worked_minutes": 510, "ordinary_hour_cents": 2400,
                        "threshold_minutes": 480, "extra_premium_percent": 50, **terms}
    card["rates"][0].update(rate="0.25", increment="120", increment_semantics="ceil_quantity_before_pricing")
    if with_financial_terms:
        card.update(rates=[], cost_escalation={
            "base_date": "2026-07-01", "as_of": "2027-07-01", "annual_basis_points": 2000,
            "compound": "anniversary", "rounding": "half_even_final_cent",
        }, overhead_profit={
            "method": "additive", "overhead_bps": 1000, "profit_bps": 0,
            "order": ["overhead", "profit"], "rounding": "half_even_each_charge",
        }, retainage={"contract_basis": "priced_subtotal", "withhold_basis_points": 1000, "released_cents": 0})
    s.request_id = UUID(int=2200092)
    s.successor_id = UUID(int=2200093)
    s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
    resolve = project.resolve_context

    def resolve_both(tenant, proj, version_id, **kwargs):
        if version_id == prior_id and proj == s.project and kwargs.get("drawing_id") == s.drawing:
            return prior
        return resolve(tenant, proj, version_id, **kwargs)

    monkeypatch.setattr(project, "resolve_context", resolve_both)
    response = client.post(f"{base}/{s.source_id}/estimates",
        json={"rate_card": card, "catalog_digest": tools_cases.manifest("solar-takeoff")},
        headers={"Idempotency-Key": str(s.request_id), "X-Checkout-Capability": s.capability})
    if expected is None:
        assert response.status_code == 400, response.text
        assert response.json()["error"]["reason_code"] == "ESTIMATE_RATE_CARD_INVALID"
        assert len(s.publications) == 1
    else:
        assert response.status_code == 200, response.text
        assert len(s.publications) == 2
        saved = response.json()["result"]["estimate"]
        old = original.json()
        assert saved["takeoff"] == old["takeoff"]
        assert saved["rate_card"] == card
        assert saved["unpriced_count"] == old["unpriced_count"] + with_financial_terms
        labor_id = "estimate.shift_labor"
        labor = next(row for row in saved["lines"] if row["line_id"] == labor_id)
        assert (labor["unit"], labor["quantity"], labor["amount"]) == (
            "min", str(card["overtime"]["worked_minutes"]), expected)
        assert labor["source"] == {**card["overtime"], "overtime_minutes": overtime}
        original_labor = next(row for row in saved["lines"] if row["line_id"] == "phase_b.labor")
        assert original_labor["pricing_reason"] == "NONCOMPUTED_LINE"
        assert original_labor["quantity"] is None
        amount_cents = int(expected.replace(".", ""))
        if with_financial_terms:
            assert saved["priced_subtotal"] == "277.20"
            assert saved["payment"] == {"withheld_cents": 2772, "payable_cents": 24948}
        else:
            assert int(saved["priced_subtotal"].replace(".", "")) == amount_cents + 3000
        raw = s.publications[-1][-1]["_restored_intake"]
        binding = replace(prior.binding, input_version_id=s.successor_id,
                          version=replace(prior.binding.version, version_id=s.successor_id))
        s.successor = replace(prior, binding=binding, intake_bytes=raw, intake=json.loads(raw),
                              intake_sha256=sha256(raw).hexdigest())
        new_url = f"{base}/{s.successor_id}/estimates"
        reopened, exported = (client.get(url) for url in (new_url, new_url + "/export"))
        assert reopened.status_code == exported.status_code == 200
        assert reopened.json()["result"]["estimate"] == exported.json() == saved
        assert exported.headers["etag"] == '"' + saved["content_sha256"] + '"'
        compared = client.get(f"{base}/{prior_id}/estimates/compare",
                              params={"compare_version_id": str(s.successor_id)})
        assert compared.status_code == 200, compared.text
        difference = compared.json()["result"]
        delta = next(row for row in difference["lines"] if row["line_id"] == labor_id)
        assert delta["before"]["amount"] is None and delta["after"]["amount"] == expected
        assert int(delta["subtotal_delta_cents"]) == amount_cents
        assert sum(int(row["subtotal_delta_cents"]) for row in difference["lines"]) == int(
            difference["subtotal_delta_cents"])
    again = client.get(prior_url)
    assert (again.status_code, again.content, again.headers["etag"]) == (
        200, original.content, original.headers["etag"])


@pytest.mark.parametrize("date,expected,reason", [
    ("2026-01-01", "6.00", None),
    ("2026-02-01", "16.00", None),
    ("2026-03-01", None, "RATE_WINDOW_GAP"),
    ("2026-04-01", None, "RATE_WINDOW_OVERLAP"),
    ("2026-02-30", None, "ESTIMATE_RATE_CARD_INVALID"),
    (None, None, "MISSING_ASOF"),
], ids=["inclusive-start", "shared-boundary", "exclusive-end", "overlap", "invalid-day", "missing-date"])
def test_dated_estimate_save_reopen_compare_and_export(estimate_lane, monkeypatch, date, expected, reason):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s = estimate_lane
    prior_id, prior = s.successor_id, s.successor
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: s.tenant
    client = TestClient(app)
    base = f"/api/projects/{s.project}/drawings/{s.drawing}/versions"
    prior_url = f"{base}/{prior_id}/estimates/export"
    original = client.get(prior_url)
    assert original.status_code == 200

    card = deepcopy(s.card)
    flat = card["rates"][0]
    line_id = flat["line_id"]
    january, february, march, april, may, june = (
        f"2026-{month:02d}-01T00:00:00Z" for month in range(1, 7)
    )
    card["as_of"] = f"{date}T00:00:00Z" if date else None
    card["rates"] = [
        dict(flat, start=february, end=march, rate="4.00", increment="2",
             increment_semantics="ceil_quantity_before_pricing"),
        dict(flat, start=january, end=june, unit="incorrect_unit", rate="900.00"),
        dict(flat, start=april, end=may, rate="5.00"),
        dict(flat, start=january, end=february, rate="2.00"),
        dict(flat, start=april, end=june, rate="6.00"),
    ]
    s.request_id = UUID(int=2200010)
    s.successor_id = UUID(int=2200011)
    s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
    resolve = project.resolve_context

    def resolve_both(tenant, proj, version_id, **kwargs):
        if version_id == prior_id and proj == s.project and kwargs.get("drawing_id") == s.drawing:
            return prior
        return resolve(tenant, proj, version_id, **kwargs)

    monkeypatch.setattr(project, "resolve_context", resolve_both)
    response = client.post(f"{base}/{s.source_id}/estimates",
        json={"rate_card": card, "catalog_digest": tools_cases.manifest("solar-takeoff")},
        headers={"Idempotency-Key": str(s.request_id), "X-Checkout-Capability": s.capability})
    if reason and reason != "RATE_WINDOW_GAP":
        assert response.status_code == 400, response.text
        assert response.json()["error"]["reason_code"] == reason
        assert len(s.publications) == 1
    else:
        assert response.status_code == 200, response.text
        assert len(s.publications) == 2
        saved = response.json()["result"]["estimate"]
        line = next(row for row in saved["lines"] if row["line_id"] == line_id)
        assert (line["amount"], line["pricing_reason"]) == (expected, reason)
        assert saved["priced_subtotal"] == expected
        card["rates"].sort(key=lambda row: (row["start"], row["end"]))
        assert saved["rate_card"] == card
        raw = s.publications[-1][-1]["_restored_intake"]
        binding = replace(prior.binding, input_version_id=s.successor_id,
                          version=replace(prior.binding.version, version_id=s.successor_id))
        s.successor = replace(prior, binding=binding, intake_bytes=raw, intake=json.loads(raw),
                              intake_sha256=sha256(raw).hexdigest())
        new_url = f"{base}/{s.successor_id}/estimates"
        reopened, exported = (client.get(url) for url in (new_url, new_url + "/export"))
        assert reopened.status_code == exported.status_code == 200
        assert reopened.json()["result"]["estimate"] == exported.json() == saved
        assert exported.headers["etag"] == '"' + saved["content_sha256"] + '"'

        compared = client.get(f"{base}/{prior_id}/estimates/compare",
                              params={"compare_version_id": str(s.successor_id)})
        assert compared.status_code == 200, compared.text
        difference = compared.json()["result"]
        assert sum(int(row["subtotal_delta_cents"]) for row in difference["lines"]) == int(
            difference["subtotal_delta_cents"]
        )
    again = client.get(prior_url)
    assert again.status_code == 200
    assert (again.content, again.headers["etag"]) == (original.content, original.headers["etag"])


def test_estimate_anniversary_escalation_on_flat_rate(estimate_lane):
    from decimal import Decimal

    s = estimate_lane
    card = deepcopy(s.card)
    rate = card["rates"][0]
    rate["rate"] = "0.25"
    card["cost_escalation"] = {
        "base_date": "2026-07-01", "as_of": "2027-07-01", "annual_basis_points": 2000,
        "compound": "anniversary", "rounding": "half_even_final_cent",
    }
    s.request_id = UUID(int=2200003)
    saved = s.save_estimate(card)["result"]["estimate"]
    line = next(row for row in saved["lines"] if row["line_id"] == rate["line_id"])
    assert Decimal(line["amount"]) == Decimal(line["quantity"]) * Decimal("0.30")
    assert "billed_quantity" not in line and line["rate"] == "0.25"


@pytest.mark.parametrize("new_rate,expected_sign", [("2.75", 1), ("0.25", -1), (None, -1)],
                         ids=["increase", "decrease", "missing-rate"])
def test_compare_saved_estimates_attributes_exact_cents(estimate_lane, monkeypatch, new_rate, expected_sign):
    import json
    from decimal import Decimal
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s = estimate_lane
    old_id, old = s.successor_id, s.successor
    s.successor_id = UUID(int=1000001)
    s.request_id = UUID(int=1000002)
    s.receipt = {"drawing_version": {"version_id": str(s.successor_id)}}
    card = deepcopy(s.card)
    card["version"] = "changed-rates"
    if new_rate is None:
        card["rates"] = []
    else:
        card["rates"][0]["rate"] = new_rate
    s.save_estimate(card)
    raw = s.publications[-1][-1]["_restored_intake"]
    version = replace(old.binding.version, version_id=s.successor_id)
    s.successor = replace(old, intake=json.loads(raw), intake_bytes=raw,
                          intake_sha256=sha256(raw).hexdigest(),
                          binding=replace(old.binding, version=version, input_version_id=s.successor_id))
    resolve = project.resolve_context

    def resolve_both(tenant, proj, version_id, **kwargs):
        if version_id == old_id and proj == s.project and kwargs.get("drawing_id") == s.drawing:
            return old
        return resolve(tenant, proj, version_id, **kwargs)

    monkeypatch.setattr(project, "resolve_context", resolve_both)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: s.tenant
    client = TestClient(app)
    base = f"/api/projects/{s.project}/drawings/{s.drawing}/versions"
    old_url, new_url = (f"{base}/{value}/estimates" for value in (old_id, s.successor_id))
    before, after = (client.get(url + "/export") for url in (old_url, new_url))
    assert before.status_code == after.status_code == 200
    response = client.get(old_url + "/compare", params={"compare_version_id": str(s.successor_id)})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store", response.text
    result = response.json()["result"]
    line, = result["lines"]
    quantity = Decimal(line["quantity"])
    assert line["line_id"] == "strings.modules" and quantity > 0
    expected = int(quantity * (Decimal(new_rate or "0") - Decimal("1.25")) * 100)
    assert expected * expected_sign > 0
    assert line["subtotal_delta_cents"] == result["subtotal_delta_cents"] == str(expected)
    assert result["before"]["version_id"] == str(old_id)
    assert result["after"]["version_id"] == str(s.successor_id)
    assert line["after"]["pricing_reason"] == ("RATE_MISSING" if new_rate is None else None)
    assert (line["after"]["amount"] is None) == (new_rate is None)
    reverse = client.get(new_url + "/compare", params={"compare_version_id": str(old_id)})
    assert reverse.status_code == 200
    assert reverse.json()["result"]["subtotal_delta_cents"] == str(-expected)
    for url, prior in ((old_url, before), (new_url, after)):
        current = client.get(url + "/export")
        assert (current.content, current.headers["etag"]) == (prior.content, prior.headers["etag"])
    unsaved = client.get(old_url + "/compare", params={"compare_version_id": str(s.source_id)})
    assert unsaved.status_code == 404 and unsaved.json()["error"]["reason_code"] == "ESTIMATE_NOT_SAVED"
    assert len(s.publications) == 2


def test_estimate_manifest_flag_and_unavailable_read_are_not_empty(estimate_lane, monkeypatch):
    import project_estimate_custody as custody
    from routers import project_estimates as estimate_routes
    s = estimate_lane
    before = len(s.publications)
    refused("SIP_R6_TOOL_MANIFEST_MISMATCH", lambda: custody.save_estimate(
        s.tenant, s.project, s.drawing, s.source_id, s.card, catalog_digest="changed",
        request_id=s.request_id, capability=s.capability))
    monkeypatch.setenv("LEAF_SOLAR_PROJECT_RUN_ENABLED", "0")
    refused("project_execution_disabled", s.save_estimate)
    refused("project_execution_disabled", lambda:
        custody.read_estimate(s.tenant, s.project, s.drawing, s.source_id))
    monkeypatch.setenv("LEAF_SOLAR_PROJECT_RUN_ENABLED", "1")
    def unavailable(*args, **kwargs):
        raise custody.editor.EditorError("PROJECT_EDITOR_SOURCE_UNAVAILABLE", 503, True)
    monkeypatch.setattr(custody.editor, "read_dxf", unavailable)
    response = estimate_routes._dispatch(lambda:
        custody.read_estimate(s.tenant, s.project, s.drawing, s.successor_id))
    assert response.status_code == 503 and b'"saved":false' not in response.body
    assert response.headers["cache-control"] == "no-store"
    assert len(s.publications) == before


@pytest.mark.parametrize("collectors", [True, False])
def test_project_assignment_report_uses_real_kernel_without_mutation(lane, monkeypatch, collectors):
    from solar_design_graph import validate_graph
    from solar_solve_results import sync_assignments
    g = deepcopy(lane.ctx.graph)
    for string in g["strings"]:
        string["inverter_ref"] = string["to_ref"] = None
    for inverter in g["inverters"]:
        inverter["input_assignments"] = []
    if not collectors:
        g["inverters"] = []
    sync_assignments(g)
    g = validate_graph(g)
    lane.set_parent(tools_cases.embedded(g))
    before = deepcopy((lane.versions, lane.blobs, lane.writes, lane.head))
    # Setup publication calls retain the Memory store itself; keep their identity.
    calls_before = list(lane.calls)
    monkeypatch.setattr(project.graph_store(), "publish_version", blocked)
    monkeypatch.setattr(read.native, "_canonical_state", blocked)
    params = {"expected_rev": g["rev"], "accept_excess_capacity": True}
    tool = "solar-assignment-report"
    if collectors:
        result = run(lane, tool, params, version=lane.parent.version_id)["result"]
        assert result["drawing_changed"] is False
        assert result["input_version_id"] == str(lane.parent.version_id)
        assert result["output"] == local._load_builtin(tool).run(deepcopy(g), params)
        assert result["output"]["committed"] is False
        assert result["output"]["status"] == "complete"
        assert result["output"]["remaining_string_refs"] == []
        assert {item["string_ref"] for item in result["output"]["candidate_assignments"]} == {
            string["id"] for string in g["strings"]}
        refused("STALE_GRAPH_REVISION", lambda: run(lane, tool, dict(params, expected_rev=g["rev"] + 1),
                                                   version=lane.parent.version_id))
    else:
        assert local._load_builtin(tool).input_readiness(g) == {
            "input_ready": False, "input_reason": "string_collectors_required"}
        refused("NO_STRING_COLLECTORS", lambda: run(lane, tool, params, version=lane.parent.version_id))
    assert (lane.versions, lane.blobs, lane.writes, lane.head) == before
    assert lane.calls == calls_before


@pytest.mark.parametrize("topology", ["U", "L2", "CB"])
def test_project_assignment_report_reads_completed_saved_inputs(lane, monkeypatch, graph, topology):
    import test_solar_tool_solar_assign_strings as assignment_cases

    source = (assignment_cases.four_input_graph(graph) if topology == "U"
              else assignment_cases.variant(graph, topology))
    g = assignment_cases.call(source)["graph"]
    lane.set_parent(tools_cases.embedded(g))
    before = deepcopy((lane.versions, lane.blobs, lane.writes, lane.head))
    monkeypatch.setattr(project.graph_store(), "publish_version", blocked)
    monkeypatch.setattr(read.native, "_canonical_state", blocked)

    tool = "solar-assignment-report"
    params = {"expected_rev": g["rev"], "accept_excess_capacity": False}
    result = run(lane, tool, params, version=lane.parent.version_id)["result"]
    assert result["input_version_id"] == str(lane.parent.version_id)
    assert result["drawing_changed"] is False
    report = result["output"]
    assert report["status"] == "complete"
    assert report["commit_refusal_code"] == "NO_UNASSIGNED_STRINGS"
    assert report["candidate_assignments"] == report["remaining_string_refs"] == []
    assert report["counts"] == {"eligible": 0, "candidate_assigned": 0, "remaining": 0}
    assignments = report["saved_state"]["assignments"]
    assert report["saved_state"]["unassigned_string_refs"] == []
    assert {row["string_ref"]: row["inverter_ref"] for row in assignments} == {
        string["id"]: string["inverter_ref"] for string in g["strings"]}
    assert len({(row["inverter_ref"], row["mppt_letter"], row["input_number"])
                for row in assignments}) == len(g["strings"])
    assert local._load_builtin(tool).input_readiness(g) == {"input_ready": True, "input_reason": None}
    with pytest.raises(read.GraphValidationError, match="NO_UNASSIGNED_STRINGS"):
        assignment_cases.call(g)
    refused("STALE_GRAPH_REVISION", lambda: run(lane, tool, dict(params, expected_rev=g["rev"] + 1),
                                               version=lane.parent.version_id))
    assert (lane.versions, lane.blobs, lane.writes, lane.head) == before


def test_project_assignment_report_catalog_has_synchronous_read_authority(catalog_lane, monkeypatch, graph):
    import entitlements
    s = catalog_lane
    import test_solar_tool_solar_assign_strings as assignment_cases
    g = assignment_cases.variant(graph, "U")
    s.s.set_parent(tools_cases.embedded(g))
    s.tools["solar-assignment-report"] = solar_tools.trusted_record("solar-assignment-report")
    granted = entitlements.entitlements_for
    monkeypatch.setattr(entitlements, "entitlements_for",
                        lambda *args, **kwargs: {**granted(*args, **kwargs), "run_read": True})
    query = {"project_id": str(s.s.project), "drawing_id": str(s.s.drawing),
             "input_version_id": str(s.s.parent.version_id)}
    def unavailable(*args, **kwargs):
        pytest.fail("read catalog must not require native worker admission")
    monkeypatch.setattr(read.policy, "project_tool_admission", unavailable)
    response = s.client.get("/api/capabilities", params=query, headers=catalog_cases.headers(s))
    state = catalog_cases.states(response)["solar-assignment-report"]
    assert state["runnable"] is True and state["project_read"] is True
    assert state["admission_checked"] is False

    assert state["engine_ready"] is True
    baseline = catalog_cases.states(response)["solar-settings"]
    g["inverters"] = []
    from solar_solve_results import sync_assignments
    sync_assignments(g)
    s.s.set_parent(tools_cases.embedded(g))
    response = s.client.get("/api/capabilities", params=query, headers=catalog_cases.headers(s))
    states = catalog_cases.states(response)
    assert states["solar-assignment-report"]["input_reason"] == "string_collectors_required"
    assert states["solar-assignment-report"]["runnable"] is False
    assert states["solar-settings"] == baseline

    s.s.set_parent(tools_cases.embedded(assignment_cases.variant(graph, "A")))
    response = s.client.get("/api/capabilities", params=query, headers=catalog_cases.headers(s))
    state = catalog_cases.states(response)["solar-assignment-report"]
    assert state["runnable"] is True and state["project_read"] is True


def test_assignment_report_catalog_refuses_missing_version_metadata(lane, monkeypatch):
    from types import SimpleNamespace
    # Reproduce the retained context-only producer used by the demo tenancy matrix.
    version = lane.parent
    incomplete = SimpleNamespace(**{key: value for key, value in vars(version).items()
                                    if key != "created_at"})
    assert not hasattr(incomplete, "created_at")
    lane.versions[version.version_id] = incomplete
    monkeypatch.setattr(project.graph_store(), "publish_version", blocked)
    monkeypatch.setattr(read.native, "_canonical_state", blocked)
    state = read.assignment_report_catalog_availability(
        solar_tools.trusted_record("solar-assignment-report"), lane.tenant,
        project_id=lane.project, drawing_id=lane.drawing, input_version_id=version.version_id)
    assert state["runnable"] is False and state["input_ready"] is False
    assert state["input_reason"] == "invalid_drawing_context"
    assert state["refusal_reasons"] == ["invalid_drawing_context"]

def test_sip_r6_string_continuity_read(lane):
    params = {"format": "continuity-json", "max_panel_pitch_m": 0.001}
    response = run(lane, "solar-string-data", params)["result"]
    result = response["output"]
    assert result["summary"]["max_panel_pitch_m"] == params["max_panel_pitch_m"]
    assert result["summary"]["strings"] == 1
    assert result["artifact"]["filename"] == "StringContinuity.json"
    assert response["input_version_id"] == str(lane.head)
    assert response["drawing_changed"] is False
    assert response["graph_sha256"] == lane.ctx.graph_sha256


def clearance_lane(monkeypatch, variant):
    intake = tools_cases.panel_intake()
    for index, panel in enumerate(intake["polylines"]):
        points = panel["pts"]
        if variant == "rotated":
            panel["pts"] = [[-y, x + (23 if x > 100 * index else 0)] for x, y in points]
        elif variant == "resized" and index < 2:
            panel["pts"] = [[x + (-11.5 if x == 100 * index else 11.5), y] for x, y in points]
        elif variant == "curved" and index == 0:
            panel["bulges"] = [0.1, 0, 0, 0]
    monkeypatch.setattr(tools_cases, "panel_intake", lambda: intake)

    def through(s):
        ctx = tools_cases.chain(s)[-1][2]
        panels = sorted(ctx.graph["panels"], key=lambda panel: panel["provenance"]["source_handle"])
        refs = [panel["id"] for panel in panels]
        params = {"expected_rev": ctx.graph["rev"], "operation": "add-string", "ordered_panel_refs": refs}
        return [tools_cases.commit(s, "solar-string-add", params, ctx)]

    return setup(monkeypatch, through=through)


@pytest.mark.parametrize(("variant", "expected_drawing_gaps"), [
    ("separated", [23, 23]),
    ("rotated", []),
    ("resized", [11.5]),
])
def test_sip_r6_string_edge_clearance(monkeypatch, variant, expected_drawing_gaps):
    s = clearance_lane(monkeypatch, variant)
    scale = s.ctx.graph["project"]["units"]["meters_per_unit"]
    params = {"format": "edge-clearance-json", "max_panel_edge_gap_m": 5 * scale}
    response = run(s, "solar-string-data", params)["result"]
    result = response["output"]
    assert response["input_version_id"] == str(s.head)
    assert response["drawing_changed"] is False
    assert result["summary"]["gap_count"] == len(expected_drawing_gaps)
    ref = result["artifact"]
    assert ref["filename"] == "StringEdgeClearance.json"
    _, content = read.artifacts.read_project_artifact(s.tenant, s.project, s.drawing, ref["artifact_id"])
    report = json.loads(content)
    assert report["schema"] == "leaf.solar-string-edge-clearance.v1"
    string, = report["strings"]
    assert [gap["distance_m"] for gap in string["gaps"]] == pytest.approx(
        [gap * scale for gap in expected_drawing_gaps])
    assert sum(piece["panel_count"] for piece in string["ordered_runs"]) == 3
    center = output(s, "solar-string-data", {"format": "continuity-json", "max_panel_pitch_m": 5 * scale})
    assert center["summary"]["gap_count"] == 2


@pytest.mark.parametrize(("drawing_units", "scale"), [("m", 1.0), ("ft", 0.3048), ("in", 0.0254)])
def test_sip_r6_string_edge_clearance_native_centres(monkeypatch, drawing_units, scale):
    monkeypatch.setattr(tools_cases, "UNITS", {**tools_cases.UNITS, "drawing_units": drawing_units})
    s = clearance_lane(monkeypatch, "separated")
    assert s.ctx.graph["project"]["units"]["meters_per_unit"] == scale
    assert {panel["extra"]["centre_units"] for panel in s.ctx.graph["panels"]} == {"m"}

    result = output(s, "solar-string-data", {"format": "edge-clearance-json", "max_panel_edge_gap_m": 5 * scale})
    _, content = read.artifacts.read_project_artifact(
        s.tenant, s.project, s.drawing, result["artifact"]["artifact_id"])
    string, = json.loads(content)["strings"]
    assert [gap["distance_m"] / scale for gap in string["gaps"]] == pytest.approx([23, 23])


def test_sip_r6_string_edge_clearance_refuses_unverified_outline(monkeypatch):
    s = clearance_lane(monkeypatch, "curved")
    before = list(s.writes)
    refused("STRING_EDGE_OUTLINE_UNAVAILABLE", lambda: run(s, "solar-string-data",
        {"format": "edge-clearance-json", "max_panel_edge_gap_m": 0}))
    assert s.writes == before
