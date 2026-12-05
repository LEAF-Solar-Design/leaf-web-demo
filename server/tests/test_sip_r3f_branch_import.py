"""Canonical Branch import through admission, publication, and replay proof."""
from copy import deepcopy
from uuid import UUID, uuid4

import deps
import product_capability_availability as availability
import solar_local_graph as local
import solar_project_admission as policy
import solar_project_graph as adapter
import solar_tools
import write_loop
import store
from test_sip_r3a_graph import memory, prepare, proof, publish, refused  # noqa: F401
from test_sip_r4_jobs import at
from test_sip_r5_policy import request, setup
from test_solar_branch_import import MODEL, UNITS, fixture_intake

TOOL = "solar-import-branch-design"


def seed(state, intake):
    state.set_parent(intake)
    result = publish(state, prepare(state, {
        "expected_rev": 0, "changes": {"panels_in_sequence": 3},
        "initialize": {
            "schema_version": 1, "source_intake_sha256": state.context().intake_sha256,
            "units": deepcopy(UNITS),
        },
    }))
    return adapter.resolve_project_graph_context(state.context(UUID(result["output_version_id"])))


def prepare_import(state, context):
    return adapter.prepare_project_graph_commit(context, TOOL,
        {"drawing_id": str(state.drawing), "expected_rev": context.graph["rev"]},
        checkout=state.lease, job_id=uuid4(), attempt=1,
        tool_manifest_sha256=deps.catalog_tool_digest(solar_tools.trusted_record(TOOL)))


def test_project_import_publishes_and_replays_the_bound_intake(memory, monkeypatch):
    def unexpected_sizing(*args, **kwargs):
        raise AssertionError("Branch import should run before project sizing")

    monkeypatch.setattr(adapter, "require_project_sizing", unexpected_sizing)
    intake = fixture_intake()
    context = seed(memory, intake)
    raw_ref = memory.parent.oss_object
    raw_dwg = b"AC1032 fixture drawing"
    memory.blobs[raw_ref] = raw_dwg
    prepared = prepare_import(memory, context)
    assert prepared.request["parent_intake_sha256"] == context.intake_sha256
    assert prepared.request["checkout_fence"] == str(memory.lease.fence)
    assert len(memory.versions) == 2

    result = publish(memory, prepared)
    publication = memory.calls[-1][3]
    assert publication["expected_parent_version_id"] == context.parent_version_id
    assert publication["expected_fence"] == memory.lease.fence
    output = memory.context(UUID(result["output_version_id"]))
    assert output.binding.is_head and output.binding.version.seq == 3
    assert output.binding.version.oss_object == memory.versions[context.parent_version_id].oss_object == raw_ref
    assert memory.blobs[raw_ref] == raw_dwg
    assert output.intake_ref != memory.versions[context.parent_version_id].intake_ref
    assert output.intake_bytes == prepared.output_intake_bytes
    graph = output.intake["solar_design_graph"]
    assert (result["before_rev"], result["after_rev"]) == (1, 2)
    assert graph["inverters"][0]["model"] == MODEL
    assert [len(graph[key]) for key in ("panels", "strings", "inverters", "routes")] == [6, 2, 1, 4]
    assert output.intake["leaf_records"] == context.intake["leaf_records"]

    builtin = local._load_builtin(TOOL)
    run = builtin.run
    source_reads = []

    def trace(before, params, *, source_intake):
        source_reads.append(source_intake)
        return run(before, params, source_intake=source_intake)

    monkeypatch.setattr(builtin, "run", trace)
    assert proof(memory, result, prepared)["graph_sha256"] == result["graph_sha256"]
    assert source_reads == [intake]
    before_replay = (len(memory.versions), list(memory.writes), list(memory.reads))
    assert publish(memory, prepared) == result
    assert (len(memory.versions), memory.writes, memory.reads) == before_replay
    assert len(source_reads) == 1


def test_project_import_refuses_to_replace_a_nonempty_graph(memory):
    context = seed(memory, fixture_intake())
    result = publish(memory, prepare_import(memory, context))
    imported = adapter.resolve_project_graph_context(memory.context(UUID(result["output_version_id"])))
    refused("BRANCH_GRAPH_NOT_EMPTY", lambda: prepare_import(memory, imported))
    assert memory.head == imported.parent_version_id and len(memory.versions) == 3


def test_raw_dwg_with_branch_records_requires_project_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")
    backend = store.FilesystemBackend(str(tmp_path / "drawings"))
    monkeypatch.setattr(write_loop, "backend_for_tenant", lambda *args, **kwargs: backend)
    raw = b"AC1032 fixture drawing"
    path = tmp_path / "source.dwg"
    path.write_bytes(raw)
    tenant = "fixture-tenant"
    for drawing, intake, reason in (
        ("with-branch", fixture_intake(), "canonical_project_required"),
        ("without-branch", {}, "persisted_graph_unavailable"),
    ):
        store.ingest_drawing(backend, tenant, str(path), drawing_id=drawing)
        write_loop.publish_intake_cache(backend, tenant, drawing, 1, raw, intake)
        result = availability.w1_input_readiness(tenant, drawing)
        assert result[TOOL] == {"input_ready": False, "input_reason": reason}
        assert result["solar-settings"]["input_reason"] == reason
        assert result["solar-size-strings"]["input_reason"] == "persisted_graph_unavailable"


def test_project_catalog_marks_exact_import_ready_only_after_seed(monkeypatch):
    admission = setup(monkeypatch)
    state = admission.s
    monkeypatch.setattr(policy.dependency_health, "canonical_worker_covers", lambda tool: True)

    def catalog(context, rev):
        at(admission, monkeypatch, context, TOOL)
        verdict = request(admission, {"expected_rev": rev}, tool_name=TOOL,
                          input_version_id=context.parent_version_id)
        return policy.project_catalog_availability(solar_tools.trusted_record(TOOL),
                                                    enabled=True, admission=verdict)

    intake = fixture_intake()
    state.set_parent(intake)
    raw = adapter.resolve_project_graph_context(state.context())
    blocked = catalog(raw, 0)
    assert blocked["input_ready"] is False and blocked["runnable"] is False
    assert blocked["admission"]["error"]["reason_code"] == "GRAPH_NOT_EMBEDDED"

    seeded = seed(state, intake)
    ready = catalog(seeded, 1)
    assert ready["input_ready"] is True and ready["runnable"] is True
    assert ready["input_reason"] is None and ready["refusal_reasons"] == []
    assert ready["admission_checked"] is True and ready["admission"]["status_code"] == 200
    assert not admission.accepted and state.head == seeded.parent_version_id

    result = publish(state, prepare_import(state, seeded))
    imported = adapter.resolve_project_graph_context(state.context(UUID(result["output_version_id"])))
    blocked = catalog(imported, 2)
    assert blocked["runnable"] is False
    assert blocked["admission"]["error"]["reason_code"] == "BRANCH_GRAPH_NOT_EMPTY"
