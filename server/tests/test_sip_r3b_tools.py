"""Canonical Solar tools: deterministic preparation, publication, replay and proof."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import deps
import solar_local_graph as local
import solar_project_context as project
import solar_project_graph as adapter
import solar_sizing_client as sizing
import solar_tools
from solar_design_graph import GraphValidationError
import test_sip_r3a_graph as r3a
from test_sip_r3a_graph import Memory, INTAKE, UNITS, publish, proof, refused
from test_w1_design_graph import graph  # noqa: F401
from test_w1_equipment import case, equipment, licensed  # noqa: F401
from test_project_drawing_editor import lane, private_pg  # noqa: F401
from test_project_solar_materialization import fresh  # noqa: F401

# Canonical Solar includes tracking acceptance and Branch import; creation tools remain unchanged.
TOOLS = {"solar-settings", "solar-import-branch-design", "solar-design-presets", "solar-trackers-to-panel-groups", "solar-panels-from-drawing", "solar-size-strings",
         "solar-combiners", "solar-feeders", "solar-homeruns", "solar-schedule",
         "solar-string-add", "solar-assign-equipment", "solar-string-multi-add", "solar-string-conductors", "solar-panel-groups", "solar-correct-string", "solar-solve-proposal", "solar-commit-solve", "solar-solaredge-accept", "solar-add-all-inverters"}
HASHES = (
    "c9b8f4d3b108024f0ca3d889282fc23df485aca605c4b675a2ca2ffc9e826004",
    "76637c9607c2e780a91070d2e928c234092a0ef09b185aeaffe2381f1d5ae489",
    "53ab57c100a67be2f30688763a6dda13af3a08d6ebbb1c48e33a16028df2d853",
    "34b08719dbbe25e80459a6d705945d8ae4220c35772c78c8feeecafc248dcab1")
COMBINERS_SHA = "2bf76c5170333bfae0c78f48c958947b67c14223662b0db51806795257abaa3f"
FEEDERS_SHA = "3b65cdf69075dc2eb1beda469c785e930165ae7e8162511fcfff079be49aaa7b"


def panel_intake():
    source = deepcopy(INTAKE)
    source["polylines"] = [
        {"layer": "Panels", "closed": True, "handle": format(26 + i, "X"),
         "pts": [[100*i, 0], [100*i+77, 0], [100*i+77, 38.5], [100*i, 38.5]]}
        for i in range(3)]
    return source


def manifest(tool):
    return deps.catalog_tool_digest(solar_tools.trusted_record(tool))


def test_current_native_canonical_preset_producer_roundtrip_real_pg(fresh):
    import solar_native_layout_dxf as native
    import solar_ground_graph_codec as codec
    from test_solar_ground_conversion import canonical_preset
    from test_solar_tool_design_presets_l2_mode import settings_of
    from uuid import uuid4
    lane, project_id = fresh
    original = canonical_preset()
    body = {'boundary': [[0, 0], [15, 0], [15, 18], [0, 18]],
            'preset': json.loads(json.dumps(original, sort_keys=True)), 'drawing_units': 'm'}
    key = str(uuid4())
    response = lane.http.post(f'/api/projects/{project_id}/solar-layout', json=body,
                              headers={'Idempotency-Key': key})
    assert response.status_code == 200, response.text
    first = response.json()
    drawing, parent = UUID(first['drawing_id']), first['drawing_version']['version_id']
    base = f'/api/projects/{project_id}/drawings/{drawing}'
    raw = lane.http.get(base+f'/versions/{parent}/dxf').content
    decoded = native.decode_native_layout(raw)
    model = decoded.parameters['generation_models'][0]
    assert [s['count'] for s in model['tracker_pack']['segments']] == [6, 1, 1, 6]
    assert model['rows']*model['columns'] == 72 and model['module_power_wp'] == 715
    assert decoded.document['state']['frames'][0]['vertices'][2] == pytest.approx([14.654, 16.336])
    reordered = {**body, 'preset': original}
    assert lane.http.post(f'/api/projects/{project_id}/solar-layout', json=reordered,
                         headers={'Idempotency-Key': key}).json() == first
    cap = lane.http.post(base+'/checkout').json()['checkout_capability']
    source = lane.http.get(base+f'/versions/{parent}/solar-layout').json()['physical_source']
    second_preset = canonical_preset(rows=4, power=650)
    continued = lane.http.post(base+f'/versions/{parent}/solar-layout/operations', json={
        'physical_source': source, 'operation': 'frame-generate', 'parameters': {
            'boundary': [[100, 0], [110, 0], [110, 18], [100, 18]],
            'preset': dict(reversed(list(second_preset.items()))), 'drawing_units': 'm'}},
        headers={'Idempotency-Key': str(uuid4()), 'X-Checkout-Capability': cap})
    assert continued.status_code == 200, continued.text
    parent = UUID(continued.json()['drawing_version']['version_id'])
    second = native.decode_native_layout(lane.http.get(base+f'/versions/{parent}/dxf').content)
    assert second.parameters['generation_models'][0] == model
    assert second.document['state']['frames'][0] == decoded.document['state']['frames'][0]
    assert len(second.document['state']['frames']) == 2
    admission = project.verify_at_admission(lane.tenant, project_id, drawing, parent, checkout_capability=cap)
    ctx = adapter.resolve_project_graph_context(project.resolve_context(lane.tenant, project_id, parent, drawing_id=drawing))
    def reopen(result):
        return adapter.resolve_project_graph_context(project.resolve_context(lane.tenant, project_id,
            UUID(result['output_version_id']), drawing_id=drawing))
    seeded = adapter.run_project_graph_seed(lane.tenant, ctx, {'expected_rev': 0,
        'changes': {'panels_in_sequence': 12}, 'initialize': {'schema_version': 1,
        'source_intake_sha256': ctx.intake_sha256, 'units': {**deepcopy(UNITS), 'drawing_units': 'm'}}},
        checkout=admission.checkout, job_id=uuid4(), attempt=1, tool_manifest_sha256=manifest('solar-settings'))
    ctx = reopen(seeded)
    profiled = adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-design-presets',
        {'expected_rev': ctx.graph['rev'], 'subcommand': 'Create', 'name': 'Ground',
         'current_settings': settings_of(False, design='Ground')}, checkout=admission.checkout,
        job_id=uuid4(), attempt=1, tool_manifest_sha256=manifest('solar-design-presets'))
    ctx = reopen(profiled)
    job = uuid4()
    params = {'expected_rev': ctx.graph['rev']}
    result = adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-trackers-to-panel-groups', params,
        checkout=admission.checkout, job_id=job, attempt=1,
        tool_manifest_sha256=manifest('solar-trackers-to-panel-groups'))
    grouped = reopen(result)
    expanded = codec.expand_graph(grouped.graph)
    assert len(expanded['panels']) == 120
    assert sum(f['module_slots']*f['module_power_watts'] for f in grouped.graph['frames']) == 82680
    assert adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-trackers-to-panel-groups', params,
        checkout=admission.checkout, job_id=job, attempt=1,
        tool_manifest_sha256=manifest('solar-trackers-to-panel-groups')) == result
    restored = lane.http.post(base+f"/versions/{result['output_version_id']}/editor/restore",
        json={'version_id': first['drawing_version']['version_id']},
        headers={'Idempotency-Key': str(uuid4()), 'X-Checkout-Capability': cap})
    assert restored.status_code == 200, restored.text
    assert lane.http.get(base+f"/versions/{restored.json()['drawing_version']['version_id']}/dxf").content == raw


def test_canonical_generated_modules_group_through_real_pg_profile_and_reprepare(fresh):
    import project_solar_materialization as physical
    import solar_ground_graph_codec as codec
    from test_solar_ground_conversion import canonical_preset, preset_discrepancy
    from test_solar_tool_design_presets_l2_mode import settings_of
    from uuid import uuid4
    lane, project_id = fresh
    print('J10_PRESET_DISCREPANCY ' + json.dumps(preset_discrepancy(), separators=(',', ':')))
    initial = lane.http.post(f'/api/projects/{project_id}/solar-layout', json={
        'boundary': [[0, 0], [15, 0], [15, 18], [0, 18]], 'preset': canonical_preset(), 'drawing_units': 'm'},
        headers={'Idempotency-Key': str(uuid4())})
    assert initial.status_code == 200, initial.text
    first = initial.json()
    drawing = UUID(first['drawing_id'])
    base = f'/api/projects/{project_id}/drawings/{drawing}'
    cap = lane.http.post(base + '/checkout').json()['checkout_capability']
    parent = first['drawing_version']['version_id']
    source = lane.http.get(base + f'/versions/{parent}/solar-layout').json()['physical_source']
    generated = lane.http.post(base + f'/versions/{parent}/solar-layout/operations', json={
        'physical_source': source, 'operation': 'frame-generate', 'parameters': {
            'boundary': [[100, 0], [110, 0], [110, 18], [100, 18]],
            'preset': canonical_preset(rows=4, power=650), 'drawing_units': 'm'}},
        headers={'Idempotency-Key': str(uuid4()), 'X-Checkout-Capability': cap})
    assert generated.status_code == 200, generated.text
    parent = UUID(generated.json()['drawing_version']['version_id'])
    verified = project.resolve_context(lane.tenant, project_id, parent, drawing_id=drawing)
    admission = project.verify_at_admission(lane.tenant, project_id, drawing, parent, checkout_capability=cap)
    ctx = adapter.resolve_project_graph_context(verified)
    units = {**deepcopy(UNITS), 'drawing_units': 'm'}
    seeded = adapter.run_project_graph_seed(lane.tenant, ctx, {'expected_rev': 0, 'changes': {'panels_in_sequence': 12},
        'initialize': {'schema_version': 1, 'source_intake_sha256': ctx.intake_sha256, 'units': units}},
        checkout=admission.checkout, job_id=uuid4(), attempt=1, tool_manifest_sha256=manifest('solar-settings'))
    def reopen(result):
        return adapter.resolve_project_graph_context(project.resolve_context(lane.tenant, project_id,
            UUID(result['output_version_id']), drawing_id=drawing))
    ctx = reopen(seeded)
    profiled = adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-design-presets',
        {'expected_rev': ctx.graph['rev'], 'subcommand': 'Create', 'name': 'Ground',
         'current_settings': settings_of(False, design='Ground')}, checkout=admission.checkout,
        job_id=uuid4(), attempt=1, tool_manifest_sha256=manifest('solar-design-presets'))
    ctx = reopen(profiled)
    assert ctx.graph['project']['installation_design'] == 'Ground'
    job = uuid4()
    params = {'expected_rev': ctx.graph['rev']}
    prepared = adapter.prepare_project_graph_commit(ctx, 'solar-trackers-to-panel-groups', params,
        checkout=admission.checkout, job_id=job, attempt=1,
        tool_manifest_sha256=manifest('solar-trackers-to-panel-groups'))
    result = adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-trackers-to-panel-groups', params,
        checkout=admission.checkout, job_id=job, attempt=1,
        tool_manifest_sha256=manifest('solar-trackers-to-panel-groups'))
    grouped = reopen(result)
    expanded = codec.expand_graph(grouped.graph)
    assert len(grouped.graph['frames']) == 10 and len(expanded['panels']) == 120
    assert sum(frame['module_power_watts'] * frame['module_slots'] for frame in grouped.graph['frames']) == 72*715 + 48*650
    assert {panel['extra']['source_frame_handle'] for panel in expanded['panels']} == {'1', '2'}
    assert len({panel['id'] for panel in expanded['panels']}) == 120
    assert adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-trackers-to-panel-groups', params,
        checkout=admission.checkout, job_id=job, attempt=1,
        tool_manifest_sha256=manifest('solar-trackers-to-panel-groups')) == result
    # Fresh exact stored-parent reconstruction must reproduce every prepared byte.
    db = project.platform_link.platform_db()
    def reprepare(conn):
        stored, _ = adapter._stored_context(prepared.request, ctx.parent_version_id, conn)
        assert adapter._reprepare(stored, prepared.request, conn) == prepared
    db.run_transaction(reprepare)
    source = lane.http.get(base + f"/versions/{result['output_version_id']}/solar-layout")
    assert source.status_code == 200, source.text
    assert source.json()['physical_source_kind'] == 'canonical_version_intake'
    # Existing actor, checkout, exact parent and in-use controls stay authoritative.
    with pytest.raises(project.ProjectContextError, match='SIP_R3_PROOF_REJECTED'):
        db.run_transaction(lambda conn: adapter.publish_project_graph_commit(prepared,
            actor_binding_id=uuid4(), conn=conn))
    with pytest.raises(project.ProjectContextError, match='SIP_R1_STALE_VERSION'):
        adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-trackers-to-panel-groups', params,
            checkout=admission.checkout, job_id=uuid4(), attempt=1,
            tool_manifest_sha256=manifest('solar-trackers-to-panel-groups'))
    with pytest.raises(project.ProjectContextError, match='SIP_R1_CHECKOUT_STALE'):
        adapter.run_project_graph_commit(lane.tenant, ctx, 'solar-trackers-to-panel-groups', params,
            checkout=replace(admission.checkout, fence=admission.checkout.fence+1), job_id=uuid4(), attempt=1,
            tool_manifest_sha256=manifest('solar-trackers-to-panel-groups'))
    with pytest.raises(GraphValidationError, match='GROUND_LAYOUT_INVALID'):
        adapter.prepare_project_graph_commit(replace(ctx, intake_sha256='0'*64),
            'solar-trackers-to-panel-groups', params, checkout=admission.checkout, job_id=uuid4(), attempt=1,
            tool_manifest_sha256=manifest('solar-trackers-to-panel-groups'))
    with pytest.raises(project.ProjectContextError, match='SIP_R1_CONTEXT_NOT_FOUND'):
        adapter.prepare_project_graph_commit(replace(ctx, project_id=lane.project),
            'solar-trackers-to-panel-groups', params, checkout=replace(admission.checkout, project_id=lane.project),
            job_id=uuid4(), attempt=1, tool_manifest_sha256=manifest('solar-trackers-to-panel-groups'))
    used = deepcopy(grouped.graph)
    used['strings'] = [{'id': 'leaf:string:' + str(uuid4()), 'kind': 'string', 'rev': used['rev'],
        'provenance': deepcopy(used['project']['provenance']), 'extra': {},
        'validity': {'state': 'valid', 'reasons': []}, 'circuit_tag': 'S1', 'circuit_kind': 'String',
        'ordered_panel_refs': list(codec.decode_slots(used['frames'][0]['ground_slots']).ids),
        'module_count': 12, 'from_ref': None, 'to_ref': None, 'tag_text_ref': None, 'wire_gauge': '10',
        'length_ft': 0, 'route': [], 'inverter_ref': None}]
    used = adapter.validate_graph(used)
    with pytest.raises(GraphValidationError, match='GROUND_CONVERSION_IN_USE'):
        local._load_builtin('solar-trackers-to-panel-groups').run(used, {'expected_rev': used['rev']},
            physical_state=physical.canonical_ground_input(grouped))
    # A later physical generation must still use the same project and normal recovery.
    continued = lane.http.post(base + f"/versions/{result['output_version_id']}/solar-layout/operations", json={
        'physical_source': source.json()['physical_source'], 'operation': 'frame-generate', 'parameters': {
            'boundary': [[200, 0], [210, 0], [210, 18], [200, 18]],
            'preset': canonical_preset(rows=4, power=650), 'drawing_units': 'm'}},
        headers={'Idempotency-Key': str(uuid4()), 'X-Checkout-Capability': cap})
    assert continued.status_code == 200, continued.text
    restored = lane.http.post(base + f"/versions/{continued.json()['drawing_version']['version_id']}/editor/restore",
        json={'version_id': result['output_version_id']},
        headers={'Idempotency-Key': str(uuid4()), 'X-Checkout-Capability': cap})
    assert restored.status_code == 200, restored.text
    restored_context = project.resolve_context(lane.tenant, project_id,
        UUID(restored.json()['drawing_version']['version_id']), drawing_id=drawing)
    assert codec.expand_graph(restored_context.intake['solar_design_graph']) == expanded


@pytest.fixture
def memory(monkeypatch):
    ids = iter(UUID(int=i) for i in range(1, 10000))
    monkeypatch.setattr(r3a, "uuid4", lambda: next(ids))
    s = Memory()
    monkeypatch.setattr(project.write_loop, "upload_backend_for_tenant", lambda tenant: s)
    monkeypatch.setattr(project.graph_store(), "resolve_version_binding", s.resolve)
    monkeypatch.setattr(project.graph_store(), "publish_version", s.publish)
    monkeypatch.setattr(project, "_access", lambda tenant, proj, write: (s.org, s.actor))
    return s


def prepare(s, tool, params, context=None, *, seed=False, **changes):
    args = dict(checkout=s.lease, job_id=s.job, attempt=1,
                tool_manifest_sha256=manifest(tool))
    args.update(changes)
    ctx = context if context is not None else s.context()
    if seed:
        return adapter.prepare_project_graph_seed(ctx, params, **args)
    return adapter.prepare_project_graph_commit(ctx, tool, params, **args)


def output(s, result):
    return adapter.resolve_project_graph_context(s.context(UUID(result["output_version_id"])))


def commit(s, tool, params, context=None, *, seed=False):
    p = prepare(s, tool, params, context, seed=seed)
    r = publish(s, p)
    return p, r, output(s, r)


def chain(s, steps=4):
    s.set_parent(panel_intake())
    ctx = adapter.resolve_project_graph_context(s.context())
    rows = []
    stages = [
        ("solar-settings", {"expected_rev": 0, "changes": {"panels_in_sequence": 3},
         "initialize": {"schema_version": 1, "source_intake_sha256": ctx.intake_sha256,
                        "units": deepcopy(UNITS)}}),
        ("solar-settings", {"expected_rev": 1,
         "changes": {"num_mppt": 2, "panel_layer_contains": "Panel"}}),
        ("solar-panels-from-drawing", {"expected_rev": 2}),
        ("solar-size-strings", {"expected_rev": 3, "mode": "manual-global", "confirm": True})]
    for i, (tool, params) in enumerate(stages[:steps]):
        row = commit(s, tool, params, ctx, seed=i == 0)
        rows.append(row)
        ctx = row[2]
    return rows


def embedded(graph, **source):
    return {**deepcopy(INTAKE), **deepcopy(source), "solar_design_graph": deepcopy(graph),
            "solar_design_graph_sha256": local.digest(graph)}


def combiner_parent(s):
    import test_solar_tool_combiners as tc
    g, intake, groups = tc.i4()
    s.set_parent(embedded(g, combiner_intake=intake, panel_groups=groups))
    return adapter.resolve_project_graph_context(s.context()), tc.request(0)


def assigned_parent(s, case):
    g, params, intake = case
    assigned = equipment.assign_equipment(g, params, drawing_intake=intake,
                                          licensed_equipment=licensed)["graph"]
    s.set_parent(embedded(assigned, **intake))
    return adapter.resolve_project_graph_context(s.context())


def direct(ctx, tool, params):
    trusted = {}
    if "source_intake" in solar_tools.get(tool)["trusted_inputs"]:
        trusted["source_intake"] = {k: v for k, v in ctx.intake.items()
            if k not in ("solar_design_graph", "solar_design_graph_sha256")}
    return local._load_builtin(tool).run(deepcopy(ctx.graph), deepcopy(params), **trusted)


def forbidden(*args, **kwargs):
    pytest.fail("unexpected content IO, builtin or outbound execution")


def canonical_custody(s, monkeypatch, value):
    """Publish a fresh canonical job/exchange via R14-B's real API at the SQL double."""
    from test_sip_r14_worker import World
    from test_sip_r14_evidence import SMALL
    from uuid import uuid4
    # Preserve existing historical versions while giving the new source its own import identity.
    s.parent = deepcopy(s.parent)
    s.parent.version_id = uuid4()
    w = World(monkeypatch, memory=s, parent_graph=value)
    monkeypatch.setattr(s, "cursor", w.cursor)
    refused("SIP_R3_SERVICE_EVIDENCE_REQUIRED",
            lambda: adapter.require_project_sizing(w.context, conn=w))
    old = value["settings"]["extra"]["string_sizing"]["records"]
    record = next(iter(old.values()))
    if record["adapter_version"] == sizing.ADAPTER_VERSION:
        request, response = deepcopy(record["request"]), deepcopy(record["response"])
    else:
        request = next(iter(w.params["requests"].values()))
        response = deepcopy(SMALL)
        response.update(voc=50, bvoc=0)
        response["simulation_results"]["standard"]["string_length"] = value["settings"]["panels_in_sequence"]
    w.params["requests"] = {value["settings"]["id"]: request}
    w.raw = local.canonical_bytes(response)
    w.run()
    result = w.completed()
    ctx = output(s, result)
    # Legacy callers import another version through set_parent; never overwrite the proved parent.
    s.parent = deepcopy(s.parent)
    s.parent.version_id = uuid4()
    s.set_parent(ctx.intake)
    return adapter.resolve_project_graph_context(s.context())


def test_sip_r3b_membership(memory):
    assert adapter.SUPPORTED_TOOLS == TOOLS
    for tool in ("solar-pvcase-convert", "solar-pvcase-solve", "solar-pvcase-export"):
        refused("SIP_R3_TOOL_UNSUPPORTED", lambda: prepare(memory, tool, {}))


def test_sip_r3b_manifest(memory):
    for tool in TOOLS - {"solar-settings"}:
        refused("SIP_R3_TOOL_MANIFEST_MISMATCH", lambda: prepare(
            memory, tool, {}, tool_manifest_sha256="sha256:" + "0"*64))


def test_sip_r3b_seed_settings(memory):
    assert (memory.org, memory.drawing, memory.job) == (UUID(int=1), UUID(int=3), UUID(int=5))
    assert local.digest(panel_intake()) == "a64a44cee31ab4be712a12a39815e20126f197b9655b9c12c60ffe491e44e91e"
    for i, (_, result, ctx) in enumerate(chain(memory, 2)):
        assert ctx.graph["rev"] == result["after_rev"] == i + 1
        assert ctx.graph_sha256 == HASHES[i]


def test_sip_r3b_panels(memory):
    _, result, ctx = chain(memory, 3)[-1]
    assert ctx.graph["rev"] == result["after_rev"] == 3
    assert ctx.graph_sha256 == HASHES[2]
    assert len(ctx.graph["panels"]) == 3
    assert {k: v for k, v in ctx.intake.items()
            if k not in ("solar_design_graph", "solar_design_graph_sha256")} == panel_intake()


def test_sip_r3b_source_digest(memory, monkeypatch):
    ctx = chain(memory, 2)[-1][2]
    monkeypatch.setattr(local, "_load_builtin", forbidden)
    for code, half in (("GRAPH_DIGEST_MISMATCH", False), ("INVALID_SEED_PARENT", True)):
        intake = ctx.intake
        if half:
            del intake["solar_design_graph_sha256"]
        else:
            intake["solar_design_graph_sha256"] = "0"*64
        memory.set_parent(intake)
        refused(code, lambda: prepare(memory, "solar-panels-from-drawing", {"expected_rev": 2}))


def test_sip_r3b_source_isolation(memory, monkeypatch):
    ctx = chain(memory, 2)[-1][2]
    builtin = local._load_builtin("solar-panels-from-drawing")
    run, seen = builtin.run, []
    def spy(g, params, **trusted):
        seen.append(deepcopy(trusted))
        return run(g, params, **trusted)
    monkeypatch.setattr(builtin, "run", spy)
    monkeypatch.setattr(memory, "context", forbidden)
    monkeypatch.setattr(memory, "get", forbidden)
    for module, names in ((local, ("_source_intake", "_resolve_trusted")),
                          (local.store, ("resolve_version_entry", "load_manifest")),
                          (local.write_loop, ("read_intake", "intake_view"))):
        for name in names:
            monkeypatch.setattr(module, name, forbidden)
    prepare(memory, "solar-panels-from-drawing", {"expected_rev": 2}, ctx)
    assert seen == [{"source_intake": panel_intake()}]


def test_sip_r3b_source_override(memory):
    ctx = chain(memory, 2)[-1][2]
    refused("INVALID_PANEL_IMPORT_REQUEST", lambda: prepare(memory, "solar-panels-from-drawing",
        {"expected_rev": 2, "source_intake": panel_intake()}, ctx))


def test_sip_r3b_manual_sizing(memory):
    p, result, ctx = chain(memory)[-1]
    assert ctx.graph["rev"] == result["after_rev"] == 4
    assert ctx.graph_sha256 == HASHES[3]
    assert len(ctx.graph["panels"]) == 3 and ctx.graph["strings"] == []
    assert ctx.graph["settings"]["voc_cold"] == sizing.manual_voltage()
    assert ctx.graph["settings"]["extra"]["string_sizing"]["records"] == {}
    assert proof(memory, result, p)["graph_sha256"] == HASHES[3]


def test_sip_r3b_sizing_refusals(memory):
    ctx = chain(memory, 3)[-1][2]
    for mode in ("global", "zones", "other", None):
        params = {"expected_rev": 3, "confirm": True}
        if mode is not None:
            params["mode"] = mode
        refused("SIP_R3_SERVICE_EVIDENCE_REQUIRED", lambda: prepare(
            memory, "solar-size-strings", params, ctx))
    for code, params in (
        ("INVALID_SIZING_REQUEST", {"expected_rev": 3, "mode": "manual-global"}),
        ("GRAPH_COMMIT_CANCELLED", {"expected_rev": 3, "mode": "manual-global", "cancel": True}),
        ("STALE_GRAPH_REVISION", {"expected_rev": 2, "mode": "manual-global", "confirm": True})):
        refused(code, lambda: prepare(memory, "solar-size-strings", params, ctx))


def test_sip_r3b_no_outbound(memory, monkeypatch):
    ctx = chain(memory, 3)[-1][2]
    params = {"expected_rev": 3, "mode": "manual-global", "confirm": True}
    for name in ("size", "post_string_length", "resolve_grant"):
        monkeypatch.setattr(sizing, name, forbidden)
    monkeypatch.setattr(sizing.requests.sessions.Session, "request", forbidden)
    p = prepare(memory, "solar-size-strings", params, ctx)
    assert prepare(memory, "solar-size-strings", params, ctx) == p
    result = publish(memory, p)
    assert proof(memory, result, p)["graph_sha256"] == HASHES[3]
    with monkeypatch.context() as patch:
        patch.setattr(local, "_load_builtin", forbidden)
        refused("SIP_R3_SERVICE_EVIDENCE_REQUIRED", lambda: prepare(
            memory, "solar-size-strings", {**params, "mode": "global"}, ctx))


def test_sip_r3b_sizing_identity(memory, monkeypatch):
    ctx = chain(memory, 3)[-1][2]
    builtin = local._load_builtin("solar-size-strings")
    run_bound, seen = builtin.run_bound, []
    def spy(g, params, **identity):
        seen.append(dict(identity))
        return run_bound(g, params, **identity)
    monkeypatch.setattr(builtin, "run_bound", spy)
    monkeypatch.setattr(builtin, "run", forbidden)
    prepare(memory, "solar-size-strings",
            {"expected_rev": 3, "mode": "manual-global", "confirm": True}, ctx)
    assert seen == [{"tenant_id": str(memory.org), "job_id": str(memory.job)}]
    assert all(type(v) is str for identity in seen for v in identity.values())


def test_sip_r3b_combiners(memory):
    import test_solar_tool_combiners as tc
    ctx, params = combiner_parent(memory)
    expected = direct(ctx, "solar-combiners", params)
    _, r, out = commit(memory, "solar-combiners", params, ctx)
    assert out.graph == expected
    assert r["after_rev"] == 1 and out.graph_sha256 == COMBINERS_SHA == tc.C5_TOOL_SHA
    assert len(out.graph["inverters"]) == 22 and len(out.graph["routes"]) == 360


def test_sip_r3b_feeders(memory):
    ctx, params = combiner_parent(memory)
    ctx = commit(memory, "solar-combiners", params, ctx)[2]
    params = {"expected_rev": 1}
    expected = direct(ctx, "solar-feeders", params)
    _, r, out = commit(memory, "solar-feeders", params, ctx)
    assert out.graph == expected and out.graph_sha256 == FEEDERS_SHA
    assert r["after_rev"] == 2


@pytest.mark.parametrize("constrained", [False, True])
def test_sip_r3b_homeruns(memory, case, monkeypatch, constrained):
    ctx = assigned_parent(memory, case)
    ctx = canonical_custody(memory, monkeypatch, ctx.graph)
    params = {"expected_rev": ctx.graph["rev"]}
    if constrained:
        from test_solar_tool_solar_homeruns import route_constraints

        params["routing_constraints"] = route_constraints()
    expected = direct(ctx, "solar-homeruns", params)
    p = prepare(memory, "solar-homeruns", params, ctx)
    assert prepare(memory, "solar-homeruns", params, ctx) == p
    r = publish(memory, p)
    assert output(memory, r).graph == expected
    assert r["after_rev"] == ctx.graph["rev"] + 1


@pytest.mark.parametrize("space", ["model", "paper"])
def test_sip_r3b_homeruns_reads_keepouts_from_pinned_parent(memory, case, monkeypatch, space):
    ctx = assigned_parent(memory, case)
    ctx = canonical_custody(memory, monkeypatch, ctx.graph)
    params = {"expected_rev": ctx.graph["rev"]}
    baseline = direct(ctx, "solar-homeruns", params)
    leads = [route for route in baseline["routes"] if route["route_kind"].endswith("homerun")]
    assert leads
    scale = ctx.graph["project"]["units"]["meters_per_unit"]
    xs, ys = zip(*(point[:2] for route in leads for point in route["points"]))
    left, right = min(xs) / scale - 1, max(xs) / scale + 1
    bottom, top = min(ys) / scale - 1, max(ys) / scale + 1
    memory.set_parent({**ctx.intake, "polylines": [{
        "handle": "A8", "layer": "PV_KEEP_OUT", "closed": True, "space": space,
        "pts": [[left, bottom], [right, bottom], [right, top], [left, top]],
    }]})
    pinned = adapter.resolve_project_graph_context(memory.context())
    if space == "paper":
        prepared = prepare(memory, "solar-homeruns", params, pinned)
        assert json.loads(prepared.output_intake_bytes)["solar_design_graph"] == baseline
        return

    head, writes = memory.head, list(memory.writes)
    with pytest.raises(GraphValidationError) as exc:
        prepare(memory, "solar-homeruns", params, pinned)
    assert exc.value.code == "JOINT_ROUTING_INFEASIBLE"
    assert set(exc.value.path.split(", ")) == {
        f"{route['from_ref']}/{route['route_kind']}" for route in leads
    }
    assert memory.head == head and memory.writes == writes


def test_sip_r3b_correction_membership(memory, case, monkeypatch):
    from solar_solve_results import correct_graph
    ctx = assigned_parent(memory, case)
    ctx = canonical_custody(memory, monkeypatch, ctx.graph)
    string = ctx.graph["strings"][0]
    params = {"expected_rev": ctx.graph["rev"], "memberships": [{
        "string_ref": string["id"],
        "ordered_panel_refs": list(reversed(string["ordered_panel_refs"]))}]}
    before = deepcopy((ctx.graph, params))
    expected = correct_graph(ctx.graph, params)
    p = prepare(memory, "solar-correct-string", params, ctx)
    again = prepare(memory, "solar-correct-string", params, ctx)
    assert again == p
    assert (again.request_bytes, again.output_intake_bytes, again.receipt_bytes) == (
        p.request_bytes, p.output_intake_bytes, p.receipt_bytes)
    r = publish(memory, p)
    out = output(memory, r)
    assert out.graph == expected
    assert out.graph["rev"] == r["after_rev"] == ctx.graph["rev"] + 1
    assert out.graph["parent_rev"] == ctx.graph["rev"]
    assert (ctx.graph, params) == before


def test_sip_r3b_correction_settings(memory):
    from solar_solve_results import correct_graph
    ctx = chain(memory)[-1][2]
    assert ctx.graph["settings"]["global_string_sizing_confirmed"] is True
    assert "string_sizing" in ctx.graph["settings"]["extra"]
    params = {"expected_rev": ctx.graph["rev"], "settings_changes": {"num_mppt": 3}}
    expected = correct_graph(ctx.graph, params)
    _, r, out = commit(memory, "solar-correct-string", params, ctx)
    assert out.graph == expected and r["after_rev"] == ctx.graph["rev"] + 1
    assert out.graph["settings"]["global_string_sizing_confirmed"] is False
    assert "string_sizing" not in out.graph["settings"]["extra"]


def test_sip_r3b_correction_refusals(memory):
    ctx = chain(memory)[-1][2]
    before = deepcopy((memory.versions, memory.blobs, memory.writes))
    for code, params in (
        ("GRAPH_COMMIT_CANCELLED", {"expected_rev": ctx.graph["rev"], "cancel": True}),
        ("STALE_GRAPH_REVISION", {"expected_rev": ctx.graph["rev"] - 1,
                                  "settings_changes": {"num_mppt": 3}}),
        ("INVALID_CORRECTION", {"expected_rev": ctx.graph["rev"], "surprise": 1}),
        ("INVALID_CORRECTION", {"expected_rev": ctx.graph["rev"],
                                 "memberships": [], "settings_changes": {}})):
        refused(code, lambda: prepare(memory, "solar-correct-string", params, ctx))
    assert (memory.versions, memory.blobs, memory.writes) == before


def test_sip_r3b_correction_sizing_custody(memory, case, monkeypatch):
    # This imported legacy evidence has no canonical exchange. Correction may not repair it.
    ctx = assigned_parent(memory, case)
    builtin = local._load_builtin("solar-correct-string")
    seen = []
    def spy(*args, **kwargs):
        seen.append(True)
        pytest.fail("correction ran before sizing custody was proved")
    monkeypatch.setattr(builtin, "run", spy)
    before = deepcopy((memory.versions, memory.blobs, memory.writes))
    params = {"expected_rev": ctx.graph["rev"], "settings_changes": {"num_mppt": 3}}
    refused("SIP_R3_SERVICE_EVIDENCE_REQUIRED", lambda: adapter.require_project_sizing(ctx))
    refused("SIP_R3_SERVICE_EVIDENCE_REQUIRED", lambda: prepare(
        memory, "solar-correct-string", params, ctx))
    assert seen == []
    assert (memory.versions, memory.blobs, memory.writes) == before


def test_sip_r3b_correction_request_tampering(memory):
    ctx = chain(memory)[-1][2]
    p = prepare(memory, "solar-correct-string", {
        "expected_rev": ctx.graph["rev"], "settings_changes": {"num_mppt": 3}}, ctx)
    request = p.request
    request["parameters"]["settings_changes"]["num_mppt"] = 4
    changed = replace(p, request_bytes=local.canonical_bytes(request))
    before = deepcopy((memory.versions, memory.blobs, memory.writes))
    refused("SIP_R3_PROOF_REJECTED", lambda: publish(memory, changed))
    assert (memory.versions, memory.blobs, memory.writes) == before


def test_sip_r3b_schedule(memory, case, monkeypatch):
    ctx = assigned_parent(memory, case)
    ctx = canonical_custody(memory, monkeypatch, ctx.graph)
    missing = ctx.intake
    missing["solar_design_graph"]["routes"] = []
    missing["solar_design_graph_sha256"] = local.digest(missing["solar_design_graph"])
    memory.set_parent(missing)
    refused("COMPLETE_ROUTING_REQUIRED", lambda: prepare(memory, "solar-schedule",
        {"expected_rev": ctx.graph["rev"], "insertion_point": [0, 0, 0]}))
    memory.set_parent(ctx.intake)
    ctx = commit(memory, "solar-homeruns", {"expected_rev": ctx.graph["rev"]})[2]
    params = {"expected_rev": ctx.graph["rev"], "insertion_point": [0, 0, 0]}
    expected = direct(ctx, "solar-schedule", params)
    _, r, out = commit(memory, "solar-schedule", params, ctx)
    assert out.graph == expected and r["after_rev"] == ctx.graph["rev"] + 1


def test_sip_r3b_replay(memory, monkeypatch):
    rows = chain(memory)[2:]
    ctx = rows[-1][2]
    rows.append(commit(memory, "solar-correct-string", {
        "expected_rev": ctx.graph["rev"], "settings_changes": {"num_mppt": 3}}, ctx))
    ctx, params = combiner_parent(memory)
    row = commit(memory, "solar-combiners", params, ctx)
    rows.append(row)
    rows.append(commit(memory, "solar-feeders", {"expected_rev": 1}, row[2]))
    before = len(memory.versions), len(memory.reads), len(memory.writes)
    monkeypatch.setattr(memory, "get", forbidden)
    monkeypatch.setattr(memory, "put_if_absent_or_verify", forbidden)
    monkeypatch.setattr(local, "_load_builtin", forbidden)
    for p, r, _ in rows:
        assert publish(memory, p) == r
    assert (len(memory.versions), len(memory.reads), len(memory.writes)) == before


def test_sip_r3b_request_binding(memory):
    ctx = chain(memory, 2)[-1][2]
    params = {"expected_rev": 2, "drawing_id": str(memory.drawing)}
    p = prepare(memory, "solar-panels-from-drawing", params, ctx)
    assert p.request["tool"] == "solar-panels-from-drawing"
    assert p.request["parameters"] == {"expected_rev": 2}
    assert p.request["job_id"] == str(memory.job)
    assert p.request["attempt"] == 1
    assert p.request["checkout_fence"] == str(memory.lease.fence)
    assert p.request["parent_version_id"] == str(ctx.parent_version_id)
    assert prepare(memory, "solar-panels-from-drawing",
        {**params, "cancel": False}, ctx).request_sha256 != p.request_sha256
    assert prepare(memory, "solar-panels-from-drawing", params, ctx,
        job_id=UUID(int=999)).request_sha256 != p.request_sha256
    assert prepare(memory, "solar-panels-from-drawing", params, ctx,
        attempt=2).request_sha256 != p.request_sha256
    assert prepare(memory, "solar-panels-from-drawing", params, ctx,
        checkout=replace(memory.lease, fence=8)).request_sha256 != p.request_sha256
    assert prepare(memory, "solar-panels-from-drawing", params,
        replace(ctx, parent_version_id=UUID(int=998))).request_sha256 != p.request_sha256
    changes = {"tool": "solar-feeders", "parameters": {"expected_rev": 1},
               "job_id": str(UUID(int=999)), "attempt": 2, "checkout_fence": "8",
               "parent_version_id": str(UUID(int=998))}
    for field, value in changes.items():
        request = p.request
        request[field] = value
        assert sha256(local.canonical_bytes(request)).hexdigest() != p.request_sha256


def test_sip_r3b_proof_tampering(memory):
    rows = [chain(memory)[-1]]
    ctx = rows[-1][2]
    rows.append(commit(memory, "solar-correct-string", {
        "expected_rev": ctx.graph["rev"], "settings_changes": {"num_mppt": 3}}, ctx))
    ctx, params = combiner_parent(memory)
    rows.append(commit(memory, "solar-combiners", params, ctx))
    for p, r, _ in rows:
        assert proof(memory, r, p)["request_id"] == r["request_id"]
        for field, value in (("after_rev", r["after_rev"] + 1),
                             ("job_id", str(UUID(int=999))), ("graph_sha256", "0"*64)):
            changed = {**r, field: value}
            refused("SIP_R3_PROOF_REJECTED", lambda: proof(memory, changed, p))
        version = memory.versions[UUID(r["output_version_id"])]
        original = deepcopy(version.__dict__)
        original_raw = memory.blobs[version.intake_ref]
        for graph_change in (False, True):
            intake = json.loads(original_raw)
            if graph_change:
                intake["solar_design_graph"]["settings"]["num_mppt"] = 9
                intake["solar_design_graph_sha256"] = local.digest(intake["solar_design_graph"])
            else:
                intake["custom"]["keep"].append(99)
            raw = local.canonical_bytes(intake)
            digest = sha256(raw).hexdigest()
            version.intake_ref = project.graph_store().publication_intake_key(
                memory.org, memory.project, memory.drawing, digest)
            version.provenance["intake"] = {"ref": version.intake_ref, "sha256": digest}
            memory.blobs[version.intake_ref] = raw
            memory.fingerprints[version.version_id] = project.graph_store()._publication_fingerprint(version.provenance)
            refused("SIP_R3_PROOF_REJECTED", lambda: proof(memory, r, p))
            forged = {**r, "graph_sha256": intake["solar_design_graph_sha256"],
                      "output_intake_sha256": digest}
            refused("SIP_R3_PROOF_REJECTED", lambda: proof(memory, forged, p))
            version.__dict__.update(deepcopy(original))
        memory.fingerprints[version.version_id] = project.graph_store()._publication_fingerprint(version.provenance)


def test_sip_r3b_no_activation():
    assert sha256(Path(local.__file__).read_bytes()).hexdigest() == (
        "5a766402bd7c0e2c946d7bb872b18d5f2847e1a07ac24c4003555c4d412944b3")
    root = Path(local.__file__).parent
    for path in root.glob("*.py"):
        if any(part in path.stem for part in ("router", "routes", "job", "worker")):
            if path.name in {"canonical_worker.py", "solar_project_jobs.py"}:
                continue
            assert "solar_project_graph" not in path.read_text(encoding="utf-8")
    for tool in TOOLS:
        assert "canonical_only" not in solar_tools.trusted_record(tool)
