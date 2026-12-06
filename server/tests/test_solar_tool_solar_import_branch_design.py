"""The Branch import through the stored-source local commit and replay rail."""
import json
import sys
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SERVER), str(SERVER / "tests")]

import solar_local_graph as local
import solar_tools
import write_loop  # noqa: F401  # Adds the drawing store to the import path.
import store
from solar_design_graph import validate_graph
from test_solar_branch_import import MODEL, UNITS, empty_graph, fixture_intake
from test_w1_local_graph_seed import DRAWING, TENANT, held, refused, request as seed_request

TOOL = "solar-import-branch-design"
JOB = "branch-import"
PARAMS = {"drawing_id": DRAWING, "expected_rev": 1}


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")
    backend = store.FilesystemBackend(str(tmp_path / "drawings"))
    path = tmp_path / "drawing.json"
    path.write_text(json.dumps(fixture_intake()), encoding="utf-8")
    store.ingest_drawing(backend, TENANT, str(path), drawing_id=DRAWING)
    params = seed_request(backend)
    params["initialize"]["units"] = UNITS
    with held(backend) as fence:
        local.run_local_graph_commit(
            backend, TENANT, "solar-settings", params, drawing_id=DRAWING,
            source_version=1, holder="fixture-owner", fence=fence, job_id="branch-seed")
    return backend


def run_commit(backend, params=None, *, source_version=2, job_id=JOB):
    with held(backend) as fence:
        return local.run_local_graph_commit(
            backend, TENANT, TOOL, PARAMS if params is None else params, drawing_id=DRAWING,
            source_version=source_version, holder="fixture-owner", fence=fence, job_id=job_id)


def stored(backend, version):
    _, key = store.resolve_version(backend, TENANT, DRAWING, version)
    return json.loads(backend.get(key))


def test_registry_binds_the_tool_to_the_persisted_intake():
    row = solar_tools.get(TOOL)
    assert row["adapter"] == "local-graph-commit"
    assert row["requires_persisted_graph"] is True
    assert row["seedable"] is False
    assert row["trusted_inputs"] == ["source_intake"]
    params = row["record"]["params"]
    assert set(params["properties"]) == {"drawing_id", "expected_rev", "cancel"}
    assert params["required"] == ["expected_rev"]
    assert params["additionalProperties"] is False


def test_commit_and_terminal_proof_rederive_from_the_seeded_parent(seeded, monkeypatch):
    result = run_commit(seeded)
    assert result["new_version"] == {"drawing_id": DRAWING, "version": 3, "parent": 2}
    assert (result["before_rev"], result["after_rev"]) == (1, 2)
    parent = stored(seeded, 2)
    committed = stored(seeded, 3)
    graph = validate_graph(committed["solar_design_graph"])
    assert graph["source_hash"] == parent["solar_design_graph"]["source_hash"]
    inverter, = graph["inverters"]
    assert inverter["model"] == MODEL
    assert graph["extra"]["equipment"]["assignment_requests"] == [
        {**assignment, "inverter_ref": inverter["id"]} for assignment in inverter["input_assignments"]
    ]
    assert [string["provenance"]["branch_terminal_number"] for string in graph["strings"]] == [1, 1]
    assert len(graph["routes"]) == 4
    for key in parent.keys() - {"solar_design_graph", "solar_design_graph_sha256"}:
        assert committed[key] == parent[key]

    module = local._load_builtin(TOOL)
    run = module.run
    seen = []

    def trace(before, params, *, source_intake):
        seen.append((before["rev"], source_intake["leaf_records"]))
        return run(before, params, source_intake=source_intake)

    monkeypatch.setattr(module, "run", trace)
    proof = local.graph_commit_provenance(result, PARAMS, TENANT, JOB, TOOL, 2, backend=seeded)
    assert proof["graph_sha256"] == result["graph_sha256"]
    assert seen == [(1, parent["leaf_records"])]


@pytest.mark.parametrize(("params", "expected"), [
    ({"expected_rev": 0}, "STALE_GRAPH_REVISION"),
    ({"source_intake": {}}, "INVALID_BRANCH_IMPORT_REQUEST"),
    ({"cancel": "yes"}, "INVALID_BRANCH_IMPORT_REQUEST"),
    ({"cancel": True}, "GRAPH_COMMIT_CANCELLED"),
])
def test_commit_refusals_leave_seeded_version_as_head(seeded, params, expected):
    with refused(expected):
        run_commit(seeded, {**PARAMS, **params})
    assert store.load_manifest(seeded, TENANT, DRAWING)["head"] == 2


def test_import_refuses_an_already_filled_graph(seeded):
    run_commit(seeded)
    graph = stored(seeded, 3)["solar_design_graph"]
    builtin = local._load_builtin(TOOL)
    assert builtin.input_readiness(empty_graph()) == {"input_ready": True, "input_reason": None}
    assert builtin.input_readiness(graph) == {"input_ready": False, "input_reason": "branch_graph_not_empty"}
    with refused("BRANCH_GRAPH_NOT_EMPTY"):
        run_commit(seeded, {**PARAMS, "expected_rev": 2}, source_version=3, job_id="second-import")
    assert store.load_manifest(seeded, TENANT, DRAWING)["head"] == 3
