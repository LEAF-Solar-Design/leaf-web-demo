"""Synchronous, bounded reads of exact verified canonical Solar graphs."""
from copy import deepcopy
from hashlib import sha256
from uuid import UUID

from fastapi import HTTPException
from fastapi.responses import JSONResponse
import deps
import entitlements
import solar_local_read as local
import solar_project_admission as policy
import solar_project_artifacts as artifacts
import solar_project_context as project
import solar_project_graph as graph_adapter
import solar_tools
import project_drawing_editor as drawing_editor
import project_solar_materialization as native
from envelopes import with_envelope_fields
from leaf_cloud_client import canonical_bytes
from leaf_platform import entitlements as stored
from solar_design_graph import GraphValidationError, _bounded_json
from tool_validate import validate_params

MAX_REQUEST_BYTES = 262144
MAX_OUTPUT_BYTES = local.MAX_OUTPUT_BYTES
RESULT_SCHEMA = "leaf.solar-project-read.v1"
REQUEST_SCHEMA = "leaf.solar-project-read-request.v1"
SUPPORTED_READ_TOOLS = frozenset((
    "solar-select-by-zone", "solar-design-presets-list", "solar-autofill-plan",
    "solar-string-rebuild", "solar-string-data", "solar-color-strings", "solar-guardrails-read",
    "solar-electrical-schedules", "solar-cable-export", "solar-nec-ampacity-correction",
    "solar-nec-ac-voltage-drop", "solar-nec-conduit-fill", "solar-nec-feeder-ocpd",
    "solar-solaredge-tracking-read", "solar-takeoff", "solar-assignment-report",
))


def _fail(code):
    raise GraphValidationError(code)


def _parameters(project_id, drawing_id, version_id, tool_name, params, catalog_digest, current):
    if (any(not isinstance(value, UUID) for value in (project_id, drawing_id, version_id))
            or type(tool_name) is not str or not tool_name
            or type(catalog_digest) is not str or not catalog_digest
            or type(params) is not dict or type(current) is not bool):
        _fail("SIP_R6_INVALID_REQUEST")
    try:
        request = {"tool": tool_name, "params": params, "catalog_digest": catalog_digest}
        if current:
            request["current"] = True
        _bounded_json(request)
        raw = canonical_bytes(request)
    except (ValueError, TypeError, RecursionError, GraphValidationError):
        _fail("SIP_R6_INVALID_REQUEST")
    if len(raw) > MAX_REQUEST_BYTES:
        _fail("SIP_R6_REQUEST_TOO_LARGE")
    if "drawing_id" in params and (type(params["drawing_id"]) is not str
                                    or params["drawing_id"] != str(drawing_id)):
        _fail("SIP_R6_INVALID_REQUEST")
    copied = deepcopy(params)
    copied.pop("drawing_id", None)
    return copied


def _trusted(tenant, name, catalog_digest):
    if name not in SUPPORTED_READ_TOOLS:
        _fail("SIP_R6_TOOL_UNSUPPORTED")
    effective = deps.find_tool(name, str(tenant))
    trusted = solar_tools.trusted_record(name)
    try:
        matches = (type(effective) is dict and type(trusted) is dict
                   and deps.catalog_tool_digest(effective) == deps.catalog_tool_digest(trusted)
                   and catalog_digest == deps.catalog_tool_digest(trusted))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        matches = False
    if not matches:
        _fail("SIP_R6_TOOL_MANIFEST_MISMATCH")
    declaration = solar_tools.get(name)
    module = local._load_builtin(name)
    if (type(declaration) is not dict or declaration["adapter"] != "local-graph-read" or declaration["trusted_inputs"]
            or entitlements.tool_required_capability(trusted) != "run_read"
            or (local._reads_physical_head(module) and name != "solar-takeoff")
            or (local._reads_version_history(module) and name != "solar-solaredge-tracking-read")):
        _fail("SIP_R6_TOOL_UNSUPPORTED")
    return trusted


def assignment_report_catalog_availability(tool, tenant, *, project_id, drawing_id, input_version_id):
    """Use read authority and the existing hook on the exact verified project graph."""
    name = "solar-assignment-report"
    trusted = False
    try:
        _trusted(tenant, name, deps.catalog_tool_digest(tool))
        trusted = True
    except (GraphValidationError, ValueError, TypeError, UnicodeError, RecursionError):
        pass
    state = policy.project_drawing_tool_availability(
        tool, tenant, read_tool=trusted, exact_version=bool(input_version_id))
    if not state["runnable"]:
        return state
    try:
        verified = project.resolve_context(tenant, UUID(str(project_id)), UUID(str(input_version_id)),
                                           drawing_id=UUID(str(drawing_id)), write=False)
        context = graph_adapter.resolve_project_graph_context(verified)
        graph = context.graph
        if graph is None:
            _fail("GRAPH_NOT_EMBEDDED")
        readiness = local._load_builtin(name).input_readiness(graph)
        reason = None if readiness["input_ready"] else readiness["input_reason"]
    except (HTTPException, project.ProjectContextError, GraphValidationError, ValueError, TypeError, AttributeError):
        reason = "invalid_drawing_context"
    if reason:
        state.update(input_ready=False, input_reason=reason, refusal_reasons=[reason], runnable=False)
    return state


def _cable_comparison(tenant, verified):
    from solar_cable_revision_lengths import compare_saved_circuit_lengths

    binding = verified.binding
    provenance = binding.version.provenance
    parent_id = provenance.get("parent_version_id") if isinstance(provenance, dict) else None
    if parent_id is None:
        return {"status": "no_previous_version"}
    try:
        if not isinstance(parent_id, str):
            raise ValueError("Invalid saved parent ID")
        parent = project.resolve_context(tenant, binding.project_id, UUID(parent_id),
                                         drawing_id=binding.drawing_id, write=False)
        comparison = compare_saved_circuit_lengths(parent, verified)
        _bounded_json(comparison)
    except (HTTPException, project.ProjectContextError, ValueError):
        return {"status": "unavailable"}
    return {"status": "ready", **comparison}


def run_project_read(tenant, project_id, drawing_id, input_version_id, tool_name, params, *,
                     catalog_digest, current=False, repair_damaged_metadata=False):
    if not policy.project_runs_enabled():
        _fail("project_execution_disabled")
    if type(repair_damaged_metadata) is not bool or (repair_damaged_metadata and current):
        _fail("SIP_R6_INVALID_REQUEST")
    copied = _parameters(project_id, drawing_id, input_version_id, tool_name, params,
                         catalog_digest, current)
    trusted = _trusted(tenant, tool_name, catalog_digest)
    tier = entitlements.resolve_tier(tenant)
    roles, elevated = entitlements.resolve_roles(tenant)
    try:
        allowed = entitlements.entitlements_for(tier, roles, elevated).get("run_read", False)
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("run_read", tier)
    if not allowed:
        return entitlements.entitlement_denied_response("run_read", tier)
    verified = project.resolve_context(tenant, project_id, input_version_id,
                                       drawing_id=drawing_id, write=False)
    context = graph_adapter.resolve_project_graph_context(verified)
    intake = context.intake
    graph = intake.get("solar_design_graph")
    graph_sha256 = intake.get("solar_design_graph_sha256")
    if graph is None:
        _fail("GRAPH_NOT_EMBEDDED")
    graph_project_id = graph["project"]["id"]
    denial, _org = stored.stored_job_entitlement_verdict(context.organization_id, "extract")
    if denial is not None:
        return denial
    if repair_damaged_metadata and verified.binding.is_head:
        _fail("SIP_R6_INVALID_REQUEST")
    normalized = deepcopy(trusted.get("default_params", {}))
    normalized.update(copied)
    if validate_params(trusted, normalized):
        _fail(solar_tools.get(tool_name)["invalid_request_code"])
    request = {"schema": REQUEST_SCHEMA,
        "organization_id": str(context.organization_id), "project_id": str(project_id),
        "drawing_id": str(drawing_id), "input_version_id": str(input_version_id),
        "input_intake_sha256": context.intake_sha256, "graph_sha256": graph_sha256,
        "tool": tool_name, "tool_manifest_sha256": catalog_digest, "parameters": normalized}
    request_sha = sha256(canonical_bytes(request)).hexdigest()
    graph_adapter.require_project_sizing(context)
    sink = artifacts.ProjectArtifactSink(None, artifacts.project_artifact_binding(
        context, tool_name, catalog_digest, request_sha))
    if tool_name == "solar-solaredge-tracking-read":
        from solar_project_solaredge import read_tracking
        output = read_tracking(tenant, context, normalized)
        _bounded_json(output)
        data = canonical_bytes(output)
        if len(data) > MAX_OUTPUT_BYTES:
            _fail("READ_OUTPUT_LIMIT_EXCEEDED")
    elif tool_name == "solar-string-data" and normalized.get("format") == "edge-clearance-json":
        source = None if native.KEY in verified.intake else graph_adapter._canonical_source_intake(context)
        output, data = local._read_output(tool_name, graph, normalized, sink,
            source_intake=source)
    elif tool_name == "solar-takeoff":
        physical = None
        if native.KEY in verified.intake:
            try:
                head, document, _ = native._canonical_state(verified)
            except drawing_editor.EditorError:
                _fail("SIP_R6_ARTIFACT_SOURCE_MISMATCH")
            head = deepcopy(head)
            head["state"] = {"schema": "leaf.solar-canonical-native-state-ref.v1",
                "version_id": str(input_version_id), "intake_sha256": verified.intake_sha256,
                "state_sha256": head["state"]["content_sha256"]}
            physical = {"head": head, "document": document}
        output, data = local._read_output(tool_name, graph, normalized, sink,
            physical_head=physical, source_binding={"drawing_id": str(drawing_id),
                "drawing_version": verified.binding.version.seq,
                "graph_sha256": graph_sha256, "project_id": str(project_id)})
    else:
        output, data = local._read_output(tool_name, graph, normalized, sink)
    result = {"schema": RESULT_SCHEMA, "adapter": "project-local-graph-read",
        **{key: value for key, value in request.items() if key not in ("schema", "parameters")},
        "graph_project_id": graph_project_id,
        "head_version_id": str(verified.binding.head_version_id), "is_head": verified.binding.is_head,
        "current_required": current, "request_sha256": request_sha, "output": output,
        "output_sha256": sha256(data).hexdigest(), "output_bytes": len(data), "drawing_changed": False}
    body = with_envelope_fields({"result": result})
    # Use the actual HTTP serializer too: canonical output size alone is insufficient.
    if len(JSONResponse(content=body).body) > MAX_OUTPUT_BYTES:
        _fail("READ_OUTPUT_LIMIT_EXCEEDED")
    if tool_name == "solar-cable-export":
        result["circuit_comparison"] = _cable_comparison(tenant, verified)
    final = project.resolve_context(tenant, project_id, input_version_id,
                                    drawing_id=drawing_id, write=False)
    final_graph = graph_adapter.resolve_project_graph_context(final)
    if ((final_graph.organization_id, final_graph.project_id, final_graph.drawing_id,
         final_graph.parent_version_id) != (context.organization_id, context.project_id,
                                           context.drawing_id, input_version_id)
            or final.intake_sha256 != context.intake_sha256
            or final_graph.graph_sha256 != graph_sha256):
        _fail("SIP_R6_ARTIFACT_SOURCE_MISMATCH")
    if current and not final.binding.is_head:
        _fail("SIP_R6_STALE_CURRENT")
    if repair_damaged_metadata and final.binding.is_head:
        _fail("SIP_R6_INVALID_REQUEST")
    result.update(head_version_id=str(final.binding.head_version_id), is_head=final.binding.is_head)
    if ("circuit_comparison" in result
            and final.binding.version.provenance != verified.binding.version.provenance):
        result["circuit_comparison"] = {"status": "unavailable"}
    body = with_envelope_fields({"result": result})
    if "circuit_comparison" in result and len(JSONResponse(content=body).body) > MAX_OUTPUT_BYTES:
        # The optional comparison must not block the workbook if it exceeds the response budget.
        result["circuit_comparison"] = {"status": "response_limit"}
        body = with_envelope_fields({"result": result})
        if len(JSONResponse(content=body).body) > MAX_OUTPUT_BYTES:
            del result["circuit_comparison"]
            body = with_envelope_fields({"result": result})
    if len(JSONResponse(content=body).body) > MAX_OUTPUT_BYTES:
        _fail("READ_OUTPUT_LIMIT_EXCEEDED")
    sink.commit(repair_damaged_metadata=repair_damaged_metadata)
    return body
