"""Original imports use the browser contract, project boundary and shared gate."""
from copy import deepcopy
import hashlib
import json
from uuid import uuid4

import pytest

import integration_tool_service as service
import agent_gate
import agent_policy
import project_original_structure as structure
import project_reference_materials as originals
from leaf_platform import project_reference_materials as metadata
from test_integration_tool_service import rig, catalog, FIELD, REF  # noqa: F401


@pytest.fixture
def original(catalog, monkeypatch):
    state = catalog
    state.raw = b'[{"amount":17,"private":"PRIVATE_ORIGINAL_VALUE"}]'
    state.material = {"material_id": str(uuid4()), "org_id": state.auth.tenant_id,
                      "project_id": state.auth.project_id, "media_type": "application/json",
                      "byte_size": len(state.raw), "sha256": hashlib.sha256(state.raw).hexdigest()}
    state.lookups, state.byte_reads = [], []

    def lookup(org, project, actor, material_id):
        state.lookups.append((org, project, actor, material_id))
        return deepcopy(state.material)

    def read(org, project, material):
        state.byte_reads.append((org, project, material))
        return state.raw

    monkeypatch.setattr(metadata, "get_material", lookup)
    monkeypatch.setattr(originals, "read_content", read)
    state.inspect_args = {"material_id": state.material["material_id"]}
    field = {**deepcopy(FIELD), "type": {"kind": "count"}}
    state.import_args = {**state.inspect_args, "sha256": state.material["sha256"],
        "definition": {"schema_version": 1, "id": "sales", "version": 1, "title": "Original import",
                       "fields": [field], "key_fields": ["amount"], "reporting_time_zone": "UTC",
                       "retention_days": 30, "lineage": {"kind": "project_material",
                           "material_id": state.material["material_id"], "sha256": state.material["sha256"],
                           "byte_length": state.material["byte_size"]}},
        "mapping": {"schema_version": 1, "fields": [
            {"field_id": "amount", "pointer": "/amount", "conversion": "identity"}]}}
    state.response = {"reference": deepcopy(REF), "revision": 1, "rowCount": 1, "status": "complete"}
    state.execute_original = lambda operation, args: state.svc.execute(
        operation, args, state.auth.tenant_id, state.auth.session_id, state.auth.turn_id)
    return state


@pytest.mark.parametrize("document,pointer,fields", [
    ([{"name": "PRIVATE_NAME", "value": 9876543}], "", {"/name", "/value"}),
    ({"data": {"rows": [{"when": "2026-12-03", "enabled": True}]}}, "/data/rows", {"/when", "/enabled"}),
    ([{"alternate": {"deep": "PRIVATE_OTHER"}}, {"alternate": None}], "", {"/alternate/deep", "/alternate"}),
])
def test_inspect_shapes_and_no_values(original, document, pointer, fields):
    original.raw = json.dumps(document).encode()
    original.material.update(byte_size=len(original.raw), sha256=hashlib.sha256(original.raw).hexdigest())
    reply = original.execute_original("original_inspect", original.inspect_args)
    result = reply["result"]
    assert set(result) == {"material_id", "sha256", "byte_size", "arrays", "truncated"}
    assert result["truncated"] is False
    assert result["arrays"][0]["pointer"] == pointer
    assert {field["pointer"] for field in result["arrays"][0]["fields"]} == fields
    wire = json.dumps(reply)
    for private in ("PRIVATE_NAME", "9876543", "2026-12-03", "PRIVATE_OTHER"):
        assert private not in wire
    assert original.lookups == [(original.auth.tenant_id, original.auth.project_id,
                                 original.auth.binding_id, original.material["material_id"])]
    assert original.gates[0][0][3] == "read_integration_data"
    assert original.requests == []


def test_structure_caps_and_unsafe_keys():
    row = {f"field{i}": "PRIVATE" for i in range(100)}
    row.update({"x" * 129: "PRIVATE", "bad\nkey": "PRIVATE", "a/b~c": None})
    documents = {f"array{i}": [row] * 201 for i in range(25)}
    result = structure.inspect_structure(documents)
    arrays = result["arrays"]
    assert len(arrays) <= 20
    assert result["truncated"] is True
    assert all(array["record_count"] == 201 and len(array["fields"]) <= 64 for array in arrays)
    sampled = structure.inspect_structure([{"a": 1}] * 200 + [{"not_sampled": "PRIVATE"}])
    assert sampled["arrays"][0]["fields"] == [{"pointer": "/a", "inferred_type": "integer", "nullable_seen": False}]
    assert sampled["truncated"] is True
    unsafe = structure.inspect_structure([{key: "PRIVATE" for key in ("x" * 129, "bad\nkey")}])
    assert unsafe["arrays"][0]["fields"] == []
    assert unsafe["truncated"] is True
    escaped = structure.inspect_structure([{"a/b~c": None}])
    assert escaped["arrays"][0]["fields"][0]["pointer"] == "/a~1b~0c"
    assert escaped["truncated"] is False
    deep = [{"leaf": "PRIVATE"}]
    for _ in range(9):
        deep = {"nested": deep}
    assert structure.inspect_structure(deep) == {"arrays": [], "truncated": True}
    assert "PRIVATE" not in json.dumps(arrays)


def test_small_structure_is_complete():
    result = structure.inspect_structure({"first": [{"id": 1}], "nested": {"second": [{"name": "PRIVATE"}]}})
    assert result["truncated"] is False
    assert [array["pointer"] for array in result["arrays"]] == ["/first", "/nested/second"]
    assert [array["fields"] for array in result["arrays"]] == [
        [{"pointer": "/id", "inferred_type": "integer", "nullable_seen": False}],
        [{"pointer": "/name", "inferred_type": "string", "nullable_seen": False}],
    ]


def test_array_and_field_caps_are_visible():
    arrays = structure.inspect_structure({f"array{i}": [] for i in range(25)})
    assert len(arrays["arrays"]) == 20 and arrays["truncated"] is True
    exact = structure.inspect_structure({f"array{i}": [] for i in range(20)})
    assert len(exact["arrays"]) == 20 and exact["truncated"] is False
    fields = structure.inspect_structure([{f"field{i}": i for i in range(65)}])
    assert len(fields["arrays"][0]["fields"]) == 64 and fields["truncated"] is True


def test_structure_output_budget_is_visible():
    row = {"x" * 120 + str(i): "PRIVATE" for i in range(64)}
    result = structure.inspect_structure({f"array{i}": [row] for i in range(20)})
    assert result["truncated"] is True
    assert len(json.dumps(result).encode()) < 128 * 1024


@pytest.mark.parametrize("raw", [b'{"a":1,"a":2}', b'{"a":1,"\\u0061":2}', b'{"a":NaN}', b'[' * 65 + b'0' + b']' * 65])
def test_ambiguous_or_invalid_original_rejected(raw):
    with pytest.raises(ValueError):
        structure.parse_original(raw)


@pytest.mark.parametrize("operation", ["original_inspect", "original_import"])
@pytest.mark.parametrize("change,code", [
    ({"project_id": str(uuid4())}, "denied"),
    ({"org_id": str(uuid4())}, "denied"),
    ({"media_type": "text/plain"}, "invalid_input"),
    ({"byte_size": 8 * 1024 * 1024 + 1}, "invalid_input"),
])
def test_original_boundary_rejections(original, operation, change, code):
    original.material.update(change)
    args = original.inspect_args if operation == "original_inspect" else original.import_args
    reply = original.execute_original(operation, args)
    assert reply["error"]["code"] == code
    assert original.requests == original.byte_reads == []


def test_inspect_checks_bytes_independently(original):
    original.raw = b'[]'
    reply = original.execute_original("original_inspect", original.inspect_args)
    assert reply["error"]["code"] == "invalid_response"


def test_import_browser_body_and_authority(original):
    original.import_args["selection"] = {"records_pointer": "/data/rows"}
    reply = original.execute_original("original_import", original.import_args)
    assert reply["result"] == original.response
    request, = original.requests
    assert request.method == "POST"
    assert str(request.url) == original.auth.origin + "/api/v1/projects/" + original.auth.project_id + "/integrations/dataset-imports"
    assert json.loads(request.content) == {key: original.import_args[key] for key in ("definition", "mapping", "selection")}
    assert original.gates[0][0][3] == "import_project_original"
    assert original.byte_reads == []


def test_stale_sha_prevents_http(original):
    original.material["sha256"] = "f" * 64
    assert original.execute_original("original_import", original.import_args)["error"]["code"] == "conflict"
    assert original.requests == []


@pytest.mark.parametrize("operation,action", [("original_inspect", "read_integration_data"),
                                              ("original_import", "import_project_original")])
@pytest.mark.parametrize("decision", ["deny", "awaiting_approval"])
def test_gate_stops_all_original_io(original, operation, action, decision):
    original.decision = decision
    args = original.inspect_args if operation == "original_inspect" else original.import_args
    reply = original.execute_original(operation, args)
    assert reply["gate"]["decision"] == decision and "result" not in reply
    assert original.gates[0][0][3] == action
    assert original.requests == original.byte_reads == original.lookups == []


def test_import_gate_projects_only_metadata_and_confirmation(original):
    args = original.import_args
    projected = service.original_gate_args("original_import", args)
    confirmed = service.original_gate_args("original_import", {**args, "confirmation_id": "a" * 16})
    assert confirmed.pop("confirmation_id") == "a" * 16
    assert confirmed == projected
    assert projected == {"material_id": args["material_id"], "sha256": args["sha256"],
                         "dataset_id": "sales", "dataset_version": 1,
                         "field_count": 1, "record_pointer": ""}
    changed = deepcopy(args)
    changed["selection"] = {"records_pointer": "/other"}
    assert service.original_gate_args("original_import", changed) != projected


@pytest.mark.parametrize("operation,action", [("original_inspect", "read_integration_data"),
                                              ("original_import", "import_project_original")])
def test_gate_projection_obeys_real_policy_schema(original, operation, action):
    args = original.inspect_args if operation == "original_inspect" else original.import_args
    policy = agent_policy.load_policy()
    act = agent_policy.effective_action(policy, action, tier="pro")
    assert act is not None
    if operation == "original_import":
        assert act.policy == "always-confirm"
    assert agent_gate._validate_args(act, service.original_gate_args(operation, args), plan_mode=True) is None


@pytest.mark.parametrize("change", ["lineage", "mapping", "reserved", "selection", "field", "timezone"])
def test_browser_validation_rejects_invalid_import_before_gate(original, change):
    args = original.import_args
    if change == "lineage":
        args["definition"]["lineage"]["material_id"] = str(uuid4())
    elif change == "mapping":
        args["mapping"]["fields"][0]["field_id"] = "missing"
    elif change == "reserved":
        args["mapping"]["fields"][0]["pointer"] = "/__proto__/value"
    elif change == "selection":
        args["selection"] = {"records_pointer": "/bad~2pointer"}
    elif change == "field":
        args["definition"]["fields"][0]["nullable"] = True
    else:
        args["definition"]["reporting_time_zone"] = "Not/AZone"
    assert original.execute_original("original_import", args)["error"]["code"] == "invalid_input"
    assert original.gates == original.requests == []
