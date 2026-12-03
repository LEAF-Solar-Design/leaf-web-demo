"""Solar table activation through the durable jobs and real broker rail."""
import copy
import json
import sys
from pathlib import Path

import jsonschema
import pytest

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))
sys.path.insert(0, str(SERVER / "tests"))

import broker_client
import catalog
import deps
import jobs
import product_capability_availability as availability
import solar_local_graph as local
import store
import write_loop
from solar_graph_context import resolve_graph_context
from solar_sizing_client import digest
from test_w1_design_graph import graph  # noqa: F401
from test_w1_equipment import case  # noqa: F401
from test_w1_graph_versions import drawing, commit, request_for, TENANT as BUNDLE_TENANT, DRAWING  # noqa: F401
from test_w1_local_graph_adapter import seed, held
from test_w1_local_graph_jobs import isolated_jobs, no_network  # noqa: F401
from test_w1_solve_commit import transfer, seed_graphless
from test_w1_local_graph_seed import request as seed_params

TENANT = "fixture-tenant"
UNWIRED = (
    "solar-commit-solve",
    "solar-assign-equipment", "solar-homeruns", "solar-schedule",
)


@pytest.fixture
def api(isolated_jobs, no_network, graph, tmp_path, monkeypatch):
    backend, _ = seed(tmp_path, monkeypatch, graph)
    yield from _api(backend, tmp_path, monkeypatch)


@pytest.fixture
def seed_api(isolated_jobs, no_network, tmp_path, monkeypatch):
    backend, _ = seed_graphless(tmp_path, monkeypatch)
    yield from _api(backend, tmp_path, monkeypatch)


def _api(backend, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import jobs as route

    monkeypatch.setenv("BROKER_LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv("BROKER_TENANTS", str(tmp_path / "tenants.json"))
    monkeypatch.setenv("LEAF_BROKER_STORE", "legacy")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    import broker

    monkeypatch.setattr(broker, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(broker, "_tenants", {TENANT: {"tier": "demo", "disabled": False}})
    monkeypatch.setattr(broker, "_cap_preflight", lambda *a: None)
    monkeypatch.setattr(broker, "_emit_aps_metric", lambda *a: None)
    monkeypatch.setattr(broker, "_get_da", lambda: pytest.fail("APS must not execute"))
    tools = {tool["name"]: tool for tool in
             json.loads((SERVER / "write_tools.json").read_text())["tools"]}

    class InlineExecutor:
        def submit(self, fn, *args, **kwargs):
            fn(*args, **kwargs)

    monkeypatch.setattr(jobs, "_executors", {
        jobs.lane_for(tool, False): InlineExecutor() for tool in tools.values()})
    monkeypatch.setattr(route.deps, "find_tool", lambda name, *a: tools.get(name))
    monkeypatch.setattr(route.deps, "effective_tools_with_provenance", lambda *a: [])
    monkeypatch.setattr(route.deps, "backedge_run_identity", lambda tenant, *a: tenant)
    monkeypatch.setattr(route.deps, "auth_live", lambda: False)
    monkeypatch.setattr(jobs.platform_link, "resolve_submission_context", lambda *a: None)
    monkeypatch.setattr(write_loop, "backend_for_tenant", lambda *a, **k: backend)
    monkeypatch.setattr(route.catalog, "live_aps_runtime_authorized", lambda *a, **k: True)
    monkeypatch.setattr(deps, "load_tenant_repo_tools", lambda tenant: [])
    monkeypatch.setattr(deps, "_AUTHORED", [])
    monkeypatch.delenv("LEAF_ENTITLEMENTS_FILE", raising=False)
    monkeypatch.delenv("LEAF_EXACT_WRITE_PINS_REQUIRED", raising=False)

    def transport(url, *, json, headers, timeout):
        assert url.endswith("/broker/run")
        assert json["aps_live"] is False
        response = broker._broker_run(broker.BrokerRunRequest(**json))

        class Reply:
            status_code = response.status_code

            def json(self):
                return __import__("json").loads(response.body)

        return Reply()

    monkeypatch.setattr(broker_client.requests, "post", transport)
    app = FastAPI()
    app.include_router(route.router)
    tenant = route.deps.TenantContext(
        TENANT, tier="demo", subject="fixture-subject", authority_resolved=True)
    app.dependency_overrides[route.deps.require_tenant] = lambda: tenant
    with held(backend) as fence:
        monkeypatch.setattr(route, "_checkout_identity", lambda *a: ("fixture-owner", fence))
        with TestClient(app) as client:
            yield client, backend, tools, route, broker, tenant


def body(api, name="solar-settings", params=None):
    return {"tool": name, "dwg": "solar", "params": copy.deepcopy(params) if params is not None else {
        "expected_rev": 0, "changes": {"panels_in_sequence": 3}},
        "catalog_digest": deps.catalog_tool_digest(api[2][name])}


@pytest.fixture
def committed(api):
    response = api[0].post("/api/run?wait=1", json=body(api))
    assert response.status_code == 200, response.text
    env = response.json()
    assert env["ok"] is True
    return env, jobs.get_job(env["result"]["job_id"])


def test_settings_commit_pins_parent(api, committed):
    _, rec = committed
    assert rec["status"] == "complete"
    assert rec["dwg_version"] == 1
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 2
    before = resolve_graph_context(api[1], TENANT, "solar", 1)
    after = resolve_graph_context(api[1], TENANT, "solar", 2)
    assert after["representation"] == "intake"
    assert after["graph"]["settings"]["panels_in_sequence"] == 3
    assert before["graph"]["settings"]["panels_in_sequence"] != 3


def test_receipt_and_durable_proof(api, committed):
    env, rec = committed
    receipt = env["result"]
    assert receipt["schema_version"] == local.RESULT_SCHEMA
    assert receipt["adapter"] == "local-graph-commit"
    assert receipt["job_id"] == rec["job_id"]
    assert receipt["new_version"] == {"drawing_id": "solar", "version": 2, "parent": 1}
    assert receipt["replayed"] is False
    proof = {
        "execution_mode": "local_graph_commit", "adapter": "local-graph-commit",
        "request_sha256": receipt["request_sha256"], "graph_sha256": receipt["graph_sha256"],
        "intake_sha256": receipt["intake_sha256"], "source_version": 1, "new_version": 2,
    }
    assert all(rec["provenance"][key] == value for key, value in proof.items())
    assert rec["provenance"]["execution_path"] == "local"
    assert rec["provenance"] == env["execution_provenance"]


def test_broker_ledger(api, committed):
    broker = api[4]
    entry = json.loads(broker.LEDGER_PATH.read_text().splitlines()[-1])
    assert entry["tool"] == "solar-settings"
    assert entry["aps_live"] is False
    assert entry["aps_endpoint"] == broker.APS_ENDPOINT
    assert isinstance(entry["aps_endpoint"], str) and entry["aps_endpoint"]
    jsonschema.validate(entry, json.loads((SERVER / "broker_ledger.schema.json").read_text()))


def test_stale_parent_fails_without_commit(api, committed):
    request = body(api)
    request["params"]["changes"]["panels_in_sequence"] = 4
    request["dwg_version"] = 1
    response = api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "not_current_head"
    assert response.json()["availability"]["input_ready"] is False
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 2
    rows = jobs._query("SELECT job_id FROM jobs")
    assert len(rows) == 1
    assert rows[0]["job_id"] == committed[1]["job_id"]
    # The adapter and broker suites still prove STALE_GRAPH_REVISION for races
    # that reach the adapter after admission.


def test_correction_commit(api, graph):
    response = api[0].post("/api/run?wait=1", json=body(api, "solar-correct-string", transfer(graph)))
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert response.json()["result"]["tool"] == "solar-correct-string"
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 2


def test_checkout_required(api, monkeypatch):
    monkeypatch.setattr(api[3], "_checkout_identity", lambda *a: (store.ANONYMOUS_HOLDER, None))
    response = api[0].post("/api/run?wait=1", json=body(api))
    assert response.status_code == 403, response.text
    assert response.json()["reason_code"] == "CHECKOUT_REQUIRED"
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 1


def test_mutation_gate_prevents_commit(api, monkeypatch):
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    response = api[0].post("/api/run?wait=1", json=body(api))
    assert response.json()["ok"] is False
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 1
    assert all(jobs.get_job(row["job_id"])["status"] != "complete"
               for row in jobs._query("SELECT job_id FROM jobs"))


@pytest.mark.parametrize("name", UNWIRED)
def test_other_persisted_capabilities_refuse_before_submission(api, name):
    response = api[0].post("/api/run?wait=1", json=body(api, name))
    assert response.status_code == 409, response.text
    state = response.json()["availability"]
    unwired = availability.capability_adapter(name) is None
    assert ("broker_adapter_unavailable" in state["refusal_reasons"]) is unwired
    if not unwired:
        assert state["engine_ready"] is True
        assert state["input_ready"] is False
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 1


def test_panel_groups_refuses_until_sizing_is_confirmed(api):
    response = api[0].post("/api/run?wait=1", json=body(api, "solar-panel-groups"))
    assert response.status_code == 409, response.text
    reasons = response.json()["availability"]["refusal_reasons"]
    assert "sizing_confirmation_required" in reasons
    assert "broker_adapter_unavailable" not in reasons
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 1


def test_size_strings_commits_through_the_rail(api, graph, monkeypatch):
    import solar_sizing_client as sizing_client
    from leaf_cloud_client import canonical_bytes
    from leaf_cloud_grants import CloudGrant

    recorded = json.loads((SERVER / "tests" / "fixtures" / "w1_string_length_recorded_response.json")
                          .read_text(encoding="utf-8"))
    # This fixed synthetic response predates the Bvoco V/degC unit correction:
    # 27 * 56.221165 V exceeds 1500 V. Keep the successful rail path at 26.
    refused = sizing_client.validate_response(recorded["response"])
    assert refused["panels_in_sequence"] == 27
    assert refused["voc_cold"]["passes"] is False
    assert refused["voc_cold"]["suggested_string_length"] == 26
    recorded["response"]["simulation_results"]["standard"]["string_length"] = 26.0
    setup = api[0].post("/api/run?wait=1", json=body(api, "solar-settings", {
        "expected_rev": graph["rev"],
        "project_changes": {"zip_code": recorded["request"]["zip_code"]}}))
    assert setup.status_code == 200, setup.text
    assert setup.json()["ok"] is True
    calls = []

    def post(request, grant):
        calls.append(request.wire())
        return canonical_bytes(recorded["response"])

    monkeypatch.setattr(sizing_client, "resolve_grant",
                        lambda reference, tenant: CloudGrant(tenant, "fixture-token-must-not-persist"))
    monkeypatch.setattr(sizing_client, "post_string_length", post)
    params = {"expected_rev": graph["rev"] + 1, "mode": "global",
              "requests": {graph["settings"]["id"]: recorded["request"]},
              "grant_ref": "fixture-grant", "confirm": True}
    response = api[0].post("/api/run?wait=1", json=body(api, "solar-size-strings", params))
    assert response.status_code == 200, response.text
    env = response.json()
    assert env["ok"] is True
    assert jobs.get_job(env["result"]["job_id"])["status"] == "complete"
    assert env["execution_provenance"]["execution_mode"] == "local_graph_commit"
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 3
    stored = resolve_graph_context(api[1], TENANT, "solar", 3)["graph"]
    assert stored["settings"]["panels_in_sequence"] == 26
    assert stored["settings"]["voc_cold"]["passes"] is True
    assert stored["settings"]["voc_cold"]["per_module"] == pytest.approx(56.22116500626802)
    assert stored["settings"]["voc_cold"]["string_voltage"] == pytest.approx(1461.7502901629687)
    assert len(calls) == 1


def test_catalog_engine_readiness(api, graph):
    families = catalog.build_catalog(deps.all_tools(TENANT))
    availability.annotate_w1_availability(
        families, api[5], "solar", project_id=graph["project"]["id"])
    states = {row["name"]: row["availability"] for family in families
              for row in family["capabilities"] if row["name"] in availability.W1_CAPABILITIES}
    assert states["solar-settings"]["engine_ready"] is True
    assert states["solar-correct-string"]["engine_ready"] is True
    assert sum(state["engine_ready"] is True for state in states.values()) == sum(availability.capability_adapter(name) is not None for name in states)


def test_intake_catalog_uses_adapter_format(api, graph):
    families = catalog.build_catalog(deps.all_tools(TENANT))
    availability.annotate_w1_availability(
        families, api[5], "solar", project_id=graph["project"]["id"])
    states = {row["name"]: row["availability"] for family in families
              for row in family["capabilities"] if row["name"] in availability.W1_CAPABILITIES}
    settings = states["solar-settings"]
    assert settings["engine_ready"] is True
    assert settings["input_ready"] is True
    assert settings["runnable"] is True
    sizing = states["solar-size-strings"]
    assert sizing["engine_ready"] is True
    assert sizing["input_ready"] is True
    assert sizing["input_reason"] is None
    assert sizing["refusal_reasons"] == []
    assert sizing["runnable"] is True


@pytest.mark.parametrize("name", ["solar-settings", "solar-correct-string"])
def test_bundle_refuses_before_submission(api, drawing, case, monkeypatch, name):
    backend, _ = drawing
    graph, _, _ = case
    commit(drawing, request_for(backend, graph))
    monkeypatch.setattr(write_loop, "backend_for_tenant", lambda *a, **k: backend)
    tenant = deps.TenantContext(
        BUNDLE_TENANT, tier="demo", subject="fixture-subject", authority_resolved=True)
    api[0].app.dependency_overrides[deps.require_tenant] = lambda: tenant
    request = body(api, name)
    request["dwg"] = DRAWING
    head = store.load_manifest(backend, BUNDLE_TENANT, DRAWING)["head"]
    response = api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "licensed_graph_commit_required"
    assert response.json()["availability"]["engine_ready"] is True
    assert response.json()["availability"]["input_ready"] is False
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(backend, BUNDLE_TENANT, DRAWING)["head"] == head


def test_plain_intake_refuses_before_submission(api):
    holder, fence = api[3]._checkout_identity()
    write_loop._put_bytes_version(
        api[1], TENANT, "solar", json.dumps({"layers": [], "polylines": []}).encode(),
        1, {}, holder=holder, fence=fence, require_parent_is_head=True)
    response = api[0].post("/api/run?wait=1", json=body(api))
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "graph_seed_required"
    assert not jobs._query("SELECT job_id FROM jobs")


def test_correction_requires_strings(api, graph):
    params = transfer(graph)
    empty = copy.deepcopy(graph)
    empty.update(strings=[], routes=[], schedules=[])
    for panel in empty["panels"]:
        panel["assignment"] = {"string_ref": None, "seq": None}
    for frame in empty["frames"]:
        frame["sequences"] = []
        for record in frame["panel_assignments"]:
            record.update(string_ref=None, seq=None, inverter_id=None, string_input_number=None)
        for row in frame["matrix"]:
            for cell in row:
                cell.update(seq=None, inverter_id=None, string_input_number=None)
    for inverter in empty["inverters"]:
        inverter["input_assignments"] = []
    intake = {"layers": [], "polylines": [], "solar_design_graph": empty,
              "solar_design_graph_sha256": digest(empty)}
    holder, fence = api[3]._checkout_identity()
    write_loop._put_bytes_version(
        api[1], TENANT, "solar", json.dumps(intake).encode(),
        1, {}, holder=holder, fence=fence, require_parent_is_head=True)
    response = api[0].post("/api/run?wait=1", json=body(api, "solar-correct-string", params))
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "strings_required"
    assert not jobs._query("SELECT job_id FROM jobs")


@pytest.mark.parametrize("name", ["solar-settings", "solar-correct-string"])
def test_unresolved_units_refuse_before_submission(api, graph, name):
    params = transfer(graph) if name == "solar-correct-string" else None
    graph["project"]["units"]["meters_per_unit"] = 1
    intake = {"layers": [], "polylines": [], "solar_design_graph": graph,
              "solar_design_graph_sha256": digest(graph)}
    holder, fence = api[3]._checkout_identity()
    write_loop._put_bytes_version(
        api[1], TENANT, "solar", json.dumps(intake).encode(),
        1, {}, holder=holder, fence=fence, require_parent_is_head=True)
    request = body(api, name, params)
    request["dwg_version"] = 2
    response = api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "unresolved_units"
    assert response.json()["availability"]["engine_ready"] is True
    assert response.json()["availability"]["input_ready"] is False
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 2


def test_settings_commit_survives_malformed_equipment(api, case):
    graph, _, _ = case
    graph["extra"]["equipment"] = None
    previous_rev = graph["rev"]
    intake = {"layers": [], "polylines": [], "solar_design_graph": graph,
              "solar_design_graph_sha256": digest(graph)}
    holder, fence = api[3]._checkout_identity()
    write_loop._put_bytes_version(
        api[1], TENANT, "solar", json.dumps(intake).encode(),
        1, {}, holder=holder, fence=fence, require_parent_is_head=True)
    request = body(api, params={
        "expected_rev": previous_rev, "changes": {"panels_in_sequence": 3}})
    request["dwg_version"] = 2
    response = api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 3
    stored = resolve_graph_context(api[1], TENANT, "solar", "head")["graph"]
    assert stored["settings"]["panels_in_sequence"] == 3
    assert stored["rev"] == previous_rev + 1


def test_intake_catalog_survives_malformed_equipment(api, case):
    graph, _, _ = case
    graph["extra"]["equipment"] = None
    intake = {"layers": [], "polylines": [], "solar_design_graph": graph,
              "solar_design_graph_sha256": digest(graph)}
    holder, fence = api[3]._checkout_identity()
    write_loop._put_bytes_version(
        api[1], TENANT, "solar", json.dumps(intake).encode(),
        1, {}, holder=holder, fence=fence, require_parent_is_head=True)
    families = catalog.build_catalog(deps.all_tools(TENANT))
    availability.annotate_w1_availability(
        families, api[5], "solar", project_id=graph["project"]["id"])
    states = {row["name"]: row["availability"] for family in families
              for row in family["capabilities"] if row["name"] in availability.W1_CAPABILITIES}
    assert states["solar-settings"]["input_ready"] is True
    assert states["solar-settings"]["runnable"] is True
    assert states["solar-homeruns"]["input_ready"] is False
    assert states["solar-homeruns"]["input_reason"] == "persisted_graph_unavailable"


def test_digit_string_version_reads_like_its_integer(api, graph):
    # The capabilities route hands the gate the request's version as text; the resolver takes "head" or an int.
    project = graph["project"]["id"]
    by_int = availability.w1_input_readiness(api[5], "solar", project_id=project, version=1)
    by_text = availability.w1_input_readiness(api[5], "solar", project_id=project, version="1")
    assert by_text == by_int
    assert by_text["solar-settings"]["input_ready"] is True
    assert by_text["solar-size-strings"] == {"input_ready": True, "input_reason": None}


def seed_body(api):
    params = seed_params(api[1])
    params.pop("drawing_id")
    return body(api, params=params)


@pytest.fixture
def seeded(seed_api):
    response = seed_api[0].post("/api/run?wait=1", json=seed_body(seed_api))
    assert response.status_code == 200, response.text
    env = response.json()
    assert env["ok"] is True
    return env, jobs.get_job(env["result"]["job_id"])


def test_seed_unstable_number_is_refused_at_submission(seed_api):
    request = seed_body(seed_api)
    request["params"]["initialize"]["units"]["wcs_to_ucs"][1] = -0.0
    response = seed_api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 409, response.text
    env = response.json()
    assert env["ok"] is False
    assert env["error"]["error_code"] == "BAD_PARAMS"
    assert env["error"]["message"] == "local graph commit requires stable numeric parameters"
    assert "reason_code" not in env
    assert "availability" not in env
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(seed_api[1], TENANT, "solar")["head"] == 1

    response = seed_api[0].post("/api/run?wait=1", json=seed_body(seed_api))
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert len(jobs._query("SELECT job_id FROM jobs")) == 1


@pytest.mark.parametrize("name,params,reason", [
    ("solar-settings", {"expected_rev": 0, "changes": {"num_mppt": 2},
                        "initialize": None}, "graph_already_embedded"),
    ("solar-correct-string", {"expected_rev": 0, "memberships": [],
                              "initialize": None}, "invalid_seed_request"),
])
def test_initialize_null_on_an_embedded_head_is_a_seed_request(api, name, params, reason):
    response = api[0].post("/api/run?wait=1", json=body(api, name=name, params=params))
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == reason
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 1


def test_initialize_null_on_a_graphless_head_is_a_seed_request(seed_api):
    response = seed_api[0].post("/api/run?wait=1", json=body(seed_api, params={
        "expected_rev": 0, "changes": {"panels_in_sequence": 3}, "initialize": None}))
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "invalid_seed_request"
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(seed_api[1], TENANT, "solar")["head"] == 1


def seed_catalog(api):
    families = catalog.build_catalog(deps.all_tools(TENANT))
    availability.annotate_w1_availability(families, api[5], "solar")
    return {row["name"]: row["availability"] for family in families
            for row in family["capabilities"] if row["name"] in availability.W1_CAPABILITIES}


def test_seed_run_receipt_proof_graph_and_ledger(seed_api, seeded):
    env, rec = seeded
    result = env["result"]
    assert result["schema_version"] == local.SEED_RESULT_SCHEMA
    assert result["initialized"] is True
    assert result["before_rev"] is None
    assert result["after_rev"] == 1
    assert result["new_version"] == {"drawing_id": "solar", "version": 2, "parent": 1}
    assert rec["status"] == "complete"
    assert rec["dwg_version"] == 1
    for key, value in {"seeded": True, "execution_mode": "local_graph_commit",
                       "source_version": 1, "new_version": 2}.items():
        assert rec["provenance"][key] == value
    assert rec["provenance"] == env["execution_provenance"]
    assert store.load_manifest(seed_api[1], TENANT, "solar")["head"] == 2
    graph = resolve_graph_context(seed_api[1], TENANT, "solar", "head")["graph"]
    assert graph["rev"] == 1
    assert graph["settings"]["panels_in_sequence"] == 3
    assert graph["panels"] == []
    assert graph["strings"] == []
    entries = [json.loads(line) for line in seed_api[4].LEDGER_PATH.read_text().splitlines()]
    assert len(entries) == 1
    assert entries[0]["tool"] == "solar-settings"


def test_seed_then_ordinary_settings(seed_api, seeded):
    response = seed_api[0].post("/api/run?wait=1", json=body(seed_api, params={
        "expected_rev": 1, "changes": {"num_mppt": 2}}))
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["schema_version"] == local.RESULT_SCHEMA
    assert result["new_version"] == {"drawing_id": "solar", "version": 3, "parent": 2}
    assert result["before_rev"] == 1
    assert result["after_rev"] == 2


def test_seed_then_catalog(seed_api, seeded):
    states = seed_catalog(seed_api)
    assert states["solar-settings"]["input_ready"] is True
    assert states["solar-settings"]["runnable"] is True
    assert states["solar-correct-string"]["input_ready"] is False
    assert states["solar-correct-string"]["input_reason"] == "strings_required"


@pytest.mark.parametrize("version,reason", [
    (None, "graph_already_embedded"), (1, "not_current_head"),
])
def test_new_seed_submission_after_seed_refuses(seed_api, seeded, version, reason):
    request = seed_body(seed_api)
    if version is not None:
        request["dwg_version"] = version
    before = jobs._query("SELECT job_id FROM jobs")
    response = seed_api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == reason
    assert jobs._query("SELECT job_id FROM jobs") == before
    assert store.load_manifest(seed_api[1], TENANT, "solar")["head"] == 2


def test_graphless_ordinary_run_requires_seed(seed_api):
    response = seed_api[0].post("/api/run?wait=1", json=body(seed_api))
    assert response.status_code == 409, response.text
    env = response.json()
    assert env["reason_code"] == "graph_seed_required"
    assert env["availability"]["engine_ready"] is True
    assert env["availability"]["input_ready"] is False
    assert not jobs._query("SELECT job_id FROM jobs")


@pytest.mark.parametrize("defect,reason", [
    ("hash", "source_hash_mismatch"), ("units", "invalid_seed_request"),
    ("correction", "invalid_seed_request"),
])
def test_seed_refusals_before_submission(seed_api, defect, reason):
    request = seed_body(seed_api)
    if defect == "hash":
        request["params"]["initialize"]["source_intake_sha256"] = "0" * 64
    elif defect == "units":
        request["params"]["initialize"]["units"]["drawing_units"] = "parsec"
    else:
        request = body(seed_api, "solar-correct-string", request["params"])
    response = seed_api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == reason
    assert not jobs._query("SELECT job_id FROM jobs")
    manifest = store.load_manifest(seed_api[1], TENANT, "solar")
    assert manifest["head"] == 1
    assert len(manifest["versions"]) == 1


def test_seed_on_embedded_graph_refuses_before_submission(api):
    response = api[0].post("/api/run?wait=1", json=seed_body(api))
    assert response.status_code == 409, response.text
    assert response.json()["reason_code"] == "graph_already_embedded"
    assert not jobs._query("SELECT job_id FROM jobs")
    assert store.load_manifest(api[1], TENANT, "solar")["head"] == 1


def test_graphless_catalog_advertises_seed(seed_api):
    state = seed_catalog(seed_api)["solar-settings"]
    assert state["engine_ready"] is True
    assert state["input_ready"] is False
    assert state["input_reason"] == "graph_seed_required"
    assert state["runnable"] is False


def test_seed_builtin_stale_revision_is_admitted_then_fails(seed_api):
    request = seed_body(seed_api)
    request["params"]["expected_rev"] = 1
    response = seed_api[0].post("/api/run?wait=1", json=request)
    assert response.status_code == 400, response.text
    env = response.json()
    assert env["ok"] is False
    assert env["error"]["error_code"] == "BAD_PARAMS"
    assert env["error"]["message"] == "STALE_GRAPH_REVISION"
    assert env["reason_code"] == "STALE_GRAPH_REVISION"
    rows = jobs._query("SELECT job_id FROM jobs")
    assert len(rows) == 1
    assert jobs.get_job(rows[0]["job_id"])["status"] == "failed"
    manifest = store.load_manifest(seed_api[1], TENANT, "solar")
    assert manifest["head"] == 1
    assert len(manifest["versions"]) == 1
