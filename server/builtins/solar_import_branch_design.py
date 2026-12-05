"""Import the solved Branch design stored with the drawing version."""
from solar_branch_import import TOOL, derive_branch_design, has_content
from solar_design_graph import GraphValidationError, _bounded_json, validate_graph
from solar_sizing_client import checked_graph

INVALID_REQUEST = "INVALID_BRANCH_IMPORT_REQUEST"


def input_readiness(graph):
    # Literal reason code: the ribbon copy scanner (RC6) reads it from this source.
    # It is solar_branch_import.NONEMPTY in readiness case; run() still refuses with NONEMPTY.
    if has_content(graph):
        return {"input_ready": False, "input_reason": "branch_graph_not_empty"}
    return {"input_ready": True, "input_reason": None}


def run(graph, params, *, source_intake=None):
    _bounded_json(params)
    if (type(params) is not dict or set(params) - {"expected_rev", "cancel"}
            or type(params.get("cancel", False)) is not bool):
        raise GraphValidationError(INVALID_REQUEST)
    graph = checked_graph(graph, params.get("expected_rev"))
    if params.get("cancel", False):
        return graph
    return validate_graph(derive_branch_design(graph, source_intake))
