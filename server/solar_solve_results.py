"""Revision-bound solar results for the existing drawing mutation owner.

The broker retains bindings and candidates in its job records. These helpers
never start jobs, call the solver, or create a second version store. Graph
candidates travel in the existing intake/version transaction; undo uses that
transaction's immutable prior version, including all validity flags.
"""
from __future__ import annotations

import copy
import hashlib
import math

from leaf_cloud_client import (
    PieceStringerRequest, StringerRequest, canonical_bytes, piece_proposal_provenance,
    proposal_provenance,
)
from solar_dependencies import affected_entities
from solar_design_graph import (
    COLLECTIONS, MAX_GRAPH_NODES, MAX_NODES, SCHEMA_VERSION,
    GraphValidationError, _bounded_json, _copy_json, _validate_graph_readonly,
    _validate_graph_with_digest, entities, new_id, validate_graph,
)
from solar_grid_restitch import _int, _panels, failed_group_indices, ordered_strings, restitch
from solar_sizing_client import advance, checked_graph, units_resolved


DERIVED_KINDS = {"string", "inverter", "route", "schedule"}
SETTINGS_FIELDS = {
    "panel_layer_contains", "panel_group_layer", "string_layer", "home_run_layer",
    "panels_in_sequence", "num_mppt", "strings_per_mppt", "optimizer_ratio",
    "use_l2_collectors", "panel_group_number", "string_number", "inverter_number",
    "mppt_letter",
}
HOMERUN_KINDS = ("start homerun", "end homerun")


def require_native_panel_metres(graph):
    """Reject pre-conversion native panels on drawings whose units differ from metres."""
    if graph["project"]["units"]["meters_per_unit"] != 1 and any(
        (panel.get("provenance") or {}).get("created_by") == "solar-panels-from-drawing"
        and (panel.get("extra") or {}).get("centre_units") != "m" for panel in graph["panels"]
    ):
        raise GraphValidationError("NATIVE_PANEL_UNITS_STALE")


def _is_design_graph(value):
    return (type(value) is dict
            and type(value.get("graph_schema_version")) is int
            and value["graph_schema_version"] == SCHEMA_VERSION
            and all(key in value for key in ("project", "settings", *COLLECTIONS)))


def digest(value):
    try:
        _bounded_json(value)
    except GraphValidationError as exc:
        if exc.code != "GRAPH_LIMIT_EXCEEDED" or not _is_design_graph(value):
            raise
        # Only a valid full graph may use the validator's larger node budget.
        # Its byte, depth and collection guards still apply.
        _validate_graph_readonly(value)
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _bounded_companion_json(value):
    try:
        _bounded_json(value)
    except GraphValidationError as exc:
        if (exc.code != "GRAPH_LIMIT_EXCEEDED" or type(value) is not dict
                or not _is_design_graph(value.get("solar_design_graph"))):
            raise
        _validate_graph_readonly(value["solar_design_graph"])
        envelope = dict(value)
        envelope["solar_design_graph"] = None
        # The CAD/envelope remains generic JSON, with its unchanged 500k cap.
        _bounded_json(envelope)
        # Check combined bytes/depth too; separate valid budgets cannot double
        # the allowed intake bytes or add an unchecked graph nesting level.
        _bounded_json(value, max_nodes=MAX_NODES + MAX_GRAPH_NODES)


def _slot_tables(graph):
    """{frame id: SlotTable} for every compact Ground frame (codec leaf.solar-ground-slots.v1), in
    frame order. A graph with no ground_slots block returns {} without importing the codec.
    Decoding fails closed with the codec's own refusal; no slot is expanded."""
    if not any("ground_slots" in frame for frame in graph["frames"]):
        return {}
    try:
        from . import solar_ground_graph_codec as codec
    except ImportError:
        import solar_ground_graph_codec as codec
    return codec.decode_graph_slots(graph)


def _slot_ids(graph, tables):
    return tuple(panel_id for frame in graph["frames"] if frame["id"] in tables
                 for panel_id in tables[frame["id"]].ids)


def upstream_basis(graph):
    """Detect upstream edits even when another builtin has not marked validity. The digest of a
    compact graph equals the digest of its expansion: a compact frame contributes its slot ids as
    panel_refs and every slot panel's id, frame, cell, centre and angle, in expansion order."""
    return _upstream_basis(graph, _slot_tables(graph))


def _upstream_basis(graph, tables):
    """upstream_basis over slot tables the caller already decoded (one decode per call chain).
    A graph with no block takes the unchanged digest path, byte for byte."""
    value = {
        "source_hash": graph["source_hash"], "catalog_versions": graph["catalog_versions"],
        "project": graph["project"], "zones": graph["electrical_zones"],
        "settings": {key: value for key, value in graph["settings"].items()
                     if key not in {"rev", "provenance", "string_number"}},
        "frames": [{key: frame[key] for key in (
            "id", "panel_refs", "module_rows", "module_columns", "electrical_zone_ref",
            "module_power_watts", "module_width_along_row", "module_height_across_row",
        ) + (("tracker",) if "tracker" in frame else ())} for frame in graph["frames"]],
        "panels": [{key: panel[key] for key in (
            "id", "frame_ref", "matrix_cell", "centre", "angle",
        )} for panel in graph["panels"]],
    }
    if not tables:
        return digest(value)
    for view in value["frames"]:
        table = tables.get(view["id"])
        if table is None:
            continue
        view["panel_refs"] = list(table.ids)
        xy, angle, frame_ref = table.centres, table.angle, view["id"]
        value["panels"].extend(
            {"id": panel_id, "frame_ref": frame_ref, "matrix_cell": {"row": 0, "col": col},
             "centre": [xy[2 * col], xy[2 * col + 1]], "angle": angle}
            for col, panel_id in enumerate(table.ids))
    # Bounded by the codec's MAX_GRAPH_SLOTS on a graph decode_graph_slots already admitted. The
    # validator's node limit is not applied to this derived view: a full site (69,678 slots) has
    # no admissible expansion, and its basis must still exist.
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _frame_panel_ids(frame):
    if "ground_slots" in frame:
        from solar_ground_graph_codec import decode_slots
        return decode_slots(frame["ground_slots"]).ids
    return frame["panel_refs"]


def _frame_geometry(graph, frame):
    """Selected frame's cell identities and saved (x, y, angle), without site expansion."""
    if "ground_slots" in frame:
        from solar_ground_graph_codec import decode_slots
        table = decode_slots(frame["ground_slots"])
        return [list(table.ids)], {
            ref: (table.centres[2 * col], table.centres[2 * col + 1], table.angle)
            for col, ref in enumerate(table.ids)}
    return [[cell["panel_ref"] for cell in row] for row in frame["matrix"]], {
        panel["id"]: (*panel["centre"][:2], panel["angle"]) for panel in graph["panels"]}


def _frame_request(graph, frame_ref, request, *, request_model=StringerRequest):
    """Bind original (not truncated) cells to application-owned panel ids."""
    try:
        parsed = request_model.model_validate(request)
        frame = next(f for f in graph["frames"] if f["id"] == frame_ref)
        matrix, geometry = _frame_geometry(graph, frame)
        if (len(parsed.grid.Rows) != frame["module_rows"]
                or len(parsed.grid.Rows[0].Panels) != frame["module_columns"]):
            raise ValueError()
        for r, row in enumerate(parsed.grid.Rows):
            for c, wire in enumerate(row.Panels):
                ref = matrix[r][c]
                if (wire.Code == 1) != (ref is not None):
                    raise ValueError()
                if ref is not None:
                    if wire.Id != ref or any(
                        not math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)
                        for a, b in zip((wire.X, wire.Y, wire.Angle), geometry[ref])
                    ):
                        raise ValueError()
        return frame, parsed
    except (ValueError, TypeError, KeyError, IndexError, StopIteration):
        raise GraphValidationError("SOLVE_GRID_MISMATCH") from None


def _bind_request_validated(graph, graph_sha256, request, *, frame_ref,
                            tenant_id, job_id, phase="initial",
                            request_model=StringerRequest):
    require_native_panel_metres(graph)
    _bounded_json(request)
    if (phase not in ("initial", "background")
            or any(type(v) is not str or not 1 <= len(v) <= 256
                   for v in (tenant_id, job_id))):
        raise GraphValidationError("INVALID_SOLVE_BINDING")
    frame, parsed = _frame_request(graph, frame_ref, request, request_model=request_model)
    if phase == "background" and not frame["extra"].get("solve", {}).get("initial_complete"):
        raise GraphValidationError("INITIAL_SOLVE_REQUIRED")
    return {"source_rev": graph["rev"], "source_hash": graph["source_hash"],
            "graph_sha256": graph_sha256, "frame_ref": frame["id"],
            "request": parsed.model_dump(), "tenant_id": tenant_id,
            "job_id": job_id, "phase": phase}


def bind_request(graph, request, *, expected_rev, frame_ref, tenant_id, job_id,
                 phase="initial", request_model=StringerRequest):
    """Capture before submission, then persist with the authenticated job.

    tenant_id and job_id come from the broker, never from caller parameters.
    A background search is submitted against the committed initial graph.
    """
    graph, graph_sha256 = _validate_graph_with_digest(graph)
    if type(expected_rev) is not int or graph["rev"] != expected_rev:
        raise GraphValidationError("STALE_GRAPH_REVISION")
    if not units_resolved(graph):
        raise GraphValidationError("UNRESOLVED_UNITS")
    return _bind_request_validated(
        graph, graph_sha256, request, frame_ref=frame_ref,
        tenant_id=tenant_id, job_id=job_id, phase=phase,
        request_model=request_model,
    )


def _check_binding(graph, binding, *, graph_sha256=None):
    _bounded_json(binding)
    if type(binding) is not dict or set(binding) != {
        "source_rev", "source_hash", "graph_sha256", "frame_ref", "request",
        "tenant_id", "job_id", "phase",
    }:
        raise GraphValidationError("INVALID_SOLVE_BINDING")
    actual_sha = graph_sha256 if graph_sha256 is not None else digest(graph)
    if (type(binding["source_rev"]) is not int
            or binding["source_rev"] != graph["rev"]
            or binding["source_hash"] != graph["source_hash"]
            or binding["graph_sha256"] != actual_sha):
        raise GraphValidationError("STALE_SOLVE_RESULT")
    if graph_sha256 is not None:
        if not units_resolved(graph):
            raise GraphValidationError("UNRESOLVED_UNITS")
        expected = _bind_request_validated(
            graph, graph_sha256, binding["request"],
            frame_ref=binding["frame_ref"], tenant_id=binding["tenant_id"],
            job_id=binding["job_id"], phase=binding["phase"],
        )
    else:
        expected = bind_request(
            graph, binding["request"], expected_rev=graph["rev"],
            frame_ref=binding["frame_ref"], tenant_id=binding["tenant_id"],
            job_id=binding["job_id"], phase=binding["phase"],
        )
    if binding != expected:
        raise GraphValidationError("INVALID_SOLVE_BINDING")


def _complete_search_checked(graph, binding, proposal):
    _bounded_json(proposal)
    try:
        path = proposal["proposal"]["data"]["best_result"]["info"]["visited_path"]
        if (type(path) is list and all(type(cell) is list and len(cell) == 2
                                      and all(type(n) is int for n in cell) for cell in path)):
            if len({tuple(cell) for cell in path}) != len(path):
                raise GraphValidationError("DUPLICATE_SOLVE_PANELS")
            frame, _ = _frame_request(graph, binding["frame_ref"], binding["request"])
            if len(path) < len(_frame_panel_ids(frame)):
                raise GraphValidationError("UNASSIGNED_SOLVE_PANELS")
        proof = proposal_provenance(
            proposal, {"grant_ref": "receipt-validation", "request": binding["request"]},
            binding["tenant_id"], binding["job_id"],
        )
    except GraphValidationError:
        raise
    except (ValueError, KeyError, TypeError):
        raise GraphValidationError("INVALID_SOLVE_PROPOSAL") from None
    return {"binding": _copy_json(binding), "proposal": _copy_json(proposal),
            "proof": proof, "status": "completed", "accepted": False,
            "initial_complete": binding["phase"] == "initial",
            "background_complete": binding["phase"] == "background"}


def complete_search(graph, binding, proposal):
    """Validate completion without accepting or modifying the graph."""
    graph, graph_sha256 = _validate_graph_with_digest(graph)
    _check_binding(graph, binding, graph_sha256=graph_sha256)
    return _complete_search_checked(graph, binding, proposal)


_COMPLETE_SEARCH_IMPL = complete_search


def slot_panel_ids(graph):
    """Every compact Ground slot panel id (codec leaf.solar-ground-slots.v1), frames in graph
    order then slot order. A graph with no ground_slots block returns () without importing the
    codec. Decoding fails closed with the codec's own refusal; no slot is expanded."""
    return _slot_ids(graph, _slot_tables(graph))


def _coverage(graph, slot_ids):
    counts = {}
    for string in graph["strings"]:
        for ref in string["ordered_panel_refs"]:
            counts[ref] = counts.get(ref, 0) + 1
    unassigned = [p["id"] for p in graph["panels"] if p["id"] not in counts]
    unassigned.extend(ref for ref in slot_ids if ref not in counts)
    return {"duplicate_panel_refs": sorted(ref for ref, count in counts.items() if count > 1),
            "unassigned_panel_refs": sorted(unassigned)}


def coverage(graph):
    """Duplicate and unassigned panel ids; slot panels of compact frames count as panels, so the
    report equals the report of the graph's expansion."""
    return _coverage(graph, slot_panel_ids(graph))


def sync_assignments(graph):
    """Update all redundant membership views while retaining unknown fields. A slot panel of a
    compact frame is a known panel whose views are derived (codec), so nothing is stored for it."""
    slot_ids = slot_panel_ids(graph)
    report = _coverage(graph, slot_ids)
    if report["duplicate_panel_refs"]:
        raise GraphValidationError("DUPLICATE_PANEL_MEMBERSHIP")
    slots = frozenset(slot_ids)
    panels = {p["id"]: p for p in graph["panels"]}
    for panel in panels.values():
        panel["assignment"].update(string_ref=None, seq=None)
    for string in graph["strings"]:
        refs = string["ordered_panel_refs"]
        string["module_count"] = len(refs)
        for seq, ref in enumerate(refs):
            if ref in panels:
                panels[ref]["assignment"].update(string_ref=string["id"], seq=seq)
            elif ref not in slots:
                raise GraphValidationError("MISSING_PANEL")
    inputs = {a["string_ref"]: (i["id"], a["input_number"])
              for i in graph["inverters"] for a in i["input_assignments"]}
    for frame in graph["frames"]:
        members = set(frame["panel_refs"])
        old_sequences = {s["string_ref"]: s for s in frame["sequences"]}
        frame["sequences"] = []
        for string in graph["strings"]:
            refs = [ref for ref in string["ordered_panel_refs"] if ref in members]
            if refs:
                sequence = old_sequences.get(string["id"], {})
                sequence.update(string_ref=string["id"], ordered_panel_refs=refs)
                frame["sequences"].append(sequence)
        for record in frame["panel_assignments"] + [
            cell for row in frame["matrix"] for cell in row if cell["panel_ref"] is not None
        ]:
            assignment = panels[record["panel_ref"]]["assignment"]
            record["seq"] = assignment["seq"]
            if "string_ref" in record:
                record["string_ref"] = assignment["string_ref"]
            record["inverter_id"], record["string_input_number"] = inputs.get(
                assignment["string_ref"], (None, None))
    return report


def invalidate_dependents(before, after, changed_ids, *, solved_ids=()):
    affected = affected_entities(before, after, changed_ids)
    for entity in entities(after):
        if (entity["id"] in affected and entity["id"] not in solved_ids
                and entity["kind"] in DERIVED_KINDS):
            entity["validity"] = {"state": "stale", "reasons": ["upstream_corrected"]}
    return affected


def finish_mutation(before, after, tool):
    old = {e["id"]: e for e in entities(before)}
    changed = [e for e in entities(after) if old.get(e["id"]) != e]
    after["extra"]["solve_coverage"] = coverage(after)
    return advance(after, changed, tool)


def accept_candidate(graph, candidate, *, expected_rev, plugin_parity=False):
    """Build one graph version; publication remains the write owner's job."""
    before, graph_sha256 = _validate_graph_with_digest(graph)
    if type(expected_rev) is not int or before["rev"] != expected_rev:
        raise GraphValidationError("STALE_GRAPH_REVISION")
    if not units_resolved(before):
        raise GraphValidationError("UNRESOLVED_UNITS")
    require_native_panel_metres(before)
    _bounded_json(candidate)
    if type(candidate) is not dict or "binding" not in candidate or "proposal" not in candidate:
        raise GraphValidationError("INVALID_SOLVE_CANDIDATE")
    if complete_search is _COMPLETE_SEARCH_IMPL:
        _check_binding(before, candidate["binding"], graph_sha256=graph_sha256)
        verified = _complete_search_checked(before, candidate["binding"], candidate["proposal"])
    else:
        verified = complete_search(before, candidate["binding"], candidate["proposal"])
    if candidate != verified:
        raise GraphValidationError("INVALID_SOLVE_CANDIDATE")
    result = _copy_json(before)
    binding = verified["binding"]
    frame, _ = _frame_request(result, binding["frame_ref"], binding["request"])
    members = set(_frame_panel_ids(frame))
    previous = _previous_frame_strings(result, members)
    # Keep validating the client's path in original matrix coordinates.
    # String order comes from the raw service final_grid's global Seq values.
    path = verified["proposal"]["visited_path"]
    if any(not (0 <= r < frame["module_rows"] and 0 <= c < frame["module_columns"])
           for r, c in path):
        raise GraphValidationError("INVALID_PATH_INDICES")
    lengths = verified["proposal"]["proposal"]["data"]["best_result"]["info"]["sequence_length"]
    if (any(type(length) is not int or length <= 0 for length in lengths)
            or sum(lengths) != len(path)):
        raise GraphValidationError("TRUNCATED_SEQUENCE_LENGTH")
    final_grid = verified["proposal"]["proposal"]["data"]["final_grid"]
    ordered_cells = [(cell["Seq"], cell["Id"])
                     for row in final_grid["Rows"] for cell in row["Panels"]
                     if cell["Code"] == 1]
    if (any(type(seq) is not int or type(ref) is not str or ref not in members
            for seq, ref in ordered_cells)
            or sorted(seq for seq, _ in ordered_cells) != list(range(1, len(members) + 1))
            or len({ref for _, ref in ordered_cells}) != len(ordered_cells)
            or {ref for _, ref in ordered_cells} != members
            or sum(lengths) != len(members)):
        raise GraphValidationError("INVALID_FINAL_GRID_ORDER")
    refs = [ref for _, ref in sorted(ordered_cells)]
    ordered_lists, offset = [], 0
    for length in lengths:
        ordered_lists.append(refs[offset:offset + length])
        offset += length
    _replace_frame_strings(before, result, frame, members, previous, ordered_lists,
                           verified["proof"]["response_sha256"], plugin_parity=plugin_parity)
    frame["extra"]["solve"] = {
        "initial_complete": True, "background_complete": verified["background_complete"],
        "accepted_phase": binding["phase"], "source_rev": before["rev"],
        "job_id": binding["job_id"], **verified["proof"],
        "upstream_sha256": upstream_basis(result),
    }
    return finish_mutation(before, result, "solar-commit-solve")


def _previous_frame_strings(result, members):
    previous = [s for s in result["strings"] if members.intersection(s["ordered_panel_refs"])]
    if any(not set(s["ordered_panel_refs"]) <= members for s in previous):
        raise GraphValidationError("CROSS_FRAME_STRING_REQUIRES_CORRECTION")
    return previous


def _replace_frame_strings(before, result, frame, members, previous, ordered_lists, response_sha256,
                           *, plugin_parity=False):
    """Replace the frame's strings with ordered panel lists; shared by both commit paths."""
    previous_ids = {s["id"] for s in previous}
    if "ground_slots" in frame:
        _, geometry = _frame_geometry(result, frame)
        centres = {ref: [x, y] for ref, (x, y, _) in geometry.items()}
    else:
        centres = {panel["id"]: panel["centre"] for panel in result["panels"]}
    if type(plugin_parity) is not bool:
        raise GraphValidationError("INVALID_PLUGIN_PARITY_MODE")
    # Faithful Branch replay keeps the recorded order, including native gap hops.
    # Normal Studio publication retains its physical step guard.
    if frame["installation_design"] == "Roof" and not plugin_parity:
        limit = 3 * max(frame["module_width_along_row"], frame["module_height_across_row"])
        for string_ordinal, ordered in enumerate(ordered_lists, 1):
            for edge_ordinal, (left, right) in enumerate(zip(ordered, ordered[1:]), 1):
                distance = math.dist(centres[left][:2], centres[right][:2])
                if distance > limit and not math.isclose(distance, limit, rel_tol=1e-9, abs_tol=1e-9):
                    failure = GraphValidationError("DISCONTIGUOUS_SOLVE_STRING", "solve.continuity")
                    failure.continuity_attribution = {
                        "string_ordinal": string_ordinal, "edge_ordinal": edge_ordinal,
                        "distance_m": distance, "limit_m": limit,
                    }
                    raise failure
    strings = []
    tags = {s["circuit_tag"] for s in result["strings"] if s["id"] not in previous_ids}
    number = result["settings"]["string_number"]
    for i, ordered in enumerate(ordered_lists):
        length = len(ordered)
        string = copy.deepcopy(previous[i]) if i < len(previous) else {
            "id": new_id("string"), "kind": "string", "rev": result["rev"],
            "provenance": copy.deepcopy(frame["provenance"]), "extra": {},
            "tag_text_ref": None, "wire_gauge": "",
        }
        if i >= len(previous):
            while f"S{number}" in tags:
                number += 1
            string["circuit_tag"] = f"S{number}"
            number += 1
        if string["circuit_tag"] in tags:
            raise GraphValidationError("DUPLICATE_CIRCUIT_TAG")
        tags.add(string["circuit_tag"])
        points = [copy.deepcopy(centres[ref]) for ref in ordered]
        # Graph geometry is in compute metres, irrespective of drawing units.
        length_m = sum(math.dist(a + [0] * (3 - len(a)), b + [0] * (3 - len(b)))
                       for a, b in zip(points, points[1:]))
        string.update(circuit_kind="String", ordered_panel_refs=ordered,
                      module_count=length, from_ref=ordered[0], to_ref=ordered[-1],
                      route=points, length_ft=length_m / 0.3048, inverter_ref=None,
                      validity={"state": "valid", "reasons": []})
        string["extra"]["polarity"] = {
            "source": "derived", "rule": "ordered-final-grid-first-negative-last-positive",
            "negative_panel_ref": ordered[0], "positive_panel_ref": ordered[-1],
            "source_rev": before["rev"], "response_sha256": response_sha256,
        }
        string["extra"]["length_provenance"] = {
            "source": "derived", "rule": "panel-centre-path", "point_units": "m",
            "length_units": "ft", "includes_home_runs": False,
        }
        string["provenance"].update(source_hash=before["source_hash"],
                                    catalog_versions=copy.deepcopy(before["catalog_versions"]))
        strings.append(string)
    result["settings"]["string_number"] = number
    result["strings"] = [s for s in result["strings"] if s["id"] not in previous_ids] + strings
    for inverter in result["inverters"]:
        inverter["input_assignments"] = [a for a in inverter["input_assignments"]
                                         if a["string_ref"] not in previous_ids]
    sync_assignments(result)
    invalidate_dependents(before, result, list(members | previous_ids),
                          solved_ids={s["id"] for s in strings})


MAX_SPLIT_PIECES = 64


def piece_job_id(job_id, index):
    """Broker job id for one piece's stringer call under the frame's job."""
    return f"{job_id}:piece-{index}"


def _frame_pieces(graph, frame_ref, pieces):
    """Prove every piece cell is the frame's panel at frame row RowIndices[r],
    column piece column plus the piece's one column offset, with Studio geometry,
    and that the pieces cover each frame panel exactly once. Fails closed."""
    try:
        frame = next(f for f in graph["frames"] if f["id"] == frame_ref)
        matrix, geometry = _frame_geometry(graph, frame)
        where = {ref: (r, c) for r, row in enumerate(matrix)
                 for c, ref in enumerate(row) if ref is not None}
        if type(pieces) is not list or not 1 <= len(pieces) <= MAX_SPLIT_PIECES:
            raise ValueError()
        seen, parsed = set(), []
        for piece in pieces:
            if type(piece) is not dict or set(piece) != {"request", "row_indices"}:
                raise ValueError()
            request = PieceStringerRequest.model_validate(piece["request"])
            rows = piece["row_indices"]
            if (type(rows) is not list or len(rows) != len(request.grid.Rows)
                    or len(set(rows)) != len(rows)
                    or any(type(i) is not int or not 0 <= i < frame["module_rows"] for i in rows)):
                raise ValueError()
            offset = None
            for r, row in enumerate(request.grid.Rows):
                for c, wire in enumerate(row.Panels):
                    if wire.Code != 1:
                        if wire.Code != 0 or wire.Id:
                            raise ValueError()
                        continue
                    ref = wire.Id
                    if ref in seen or ref not in where:
                        raise ValueError()
                    frame_row, frame_col = where[ref]
                    if offset is None:
                        offset = frame_col - c
                    if (frame_row, frame_col) != (rows[r], c + offset):
                        raise ValueError()
                    if any(not math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)
                           for a, b in zip((wire.X, wire.Y, wire.Angle), geometry[ref])):
                        raise ValueError()
                    seen.add(ref)
            parsed.append(request)
        expected = set(where) if "ground_slots" in frame else set(frame["panel_refs"])
        if seen != expected:
            raise ValueError()
        return frame, parsed
    except (ValueError, TypeError, KeyError, IndexError, StopIteration):
        raise GraphValidationError("SOLVE_GRID_MISMATCH") from None


def _bind_split_request_validated(graph, graph_sha256, pieces, *, frame_ref,
                                  tenant_id, job_id, split_state, phase="initial"):
    require_native_panel_metres(graph)
    _bounded_json(pieces)
    _bounded_json(split_state)
    if (phase not in ("initial", "background")
            or any(type(v) is not str or not 1 <= len(v) <= 200
                   for v in (tenant_id, job_id))
            or type(split_state) is not dict or set(split_state) != {"jogs", "depth"}
            or type(split_state["jogs"]) is not int or split_state["jogs"] not in (1, 2)
            or type(split_state["depth"]) is not int or split_state["depth"] not in (0, 1, 10)):
        raise GraphValidationError("INVALID_SOLVE_BINDING")
    frame, parsed = _frame_pieces(graph, frame_ref, pieces)
    if phase == "background" and not frame["extra"].get("solve", {}).get("initial_complete"):
        raise GraphValidationError("INITIAL_SOLVE_REQUIRED")
    return {"source_rev": graph["rev"], "source_hash": graph["source_hash"],
            "graph_sha256": graph_sha256, "frame_ref": frame["id"],
            "pieces": [{"request": request.model_dump(), "row_indices": list(piece["row_indices"])}
                       for request, piece in zip(parsed, pieces)],
            "split_state": dict(split_state), "tenant_id": tenant_id,
            "job_id": job_id, "phase": phase}


def bind_split_request(graph, pieces, *, expected_rev, frame_ref, tenant_id, job_id,
                       split_state, phase="initial"):
    """bind_request for a frame the plugin splits: one bound request per piece."""
    graph, graph_sha256 = _validate_graph_with_digest(graph)
    if type(expected_rev) is not int or graph["rev"] != expected_rev:
        raise GraphValidationError("STALE_GRAPH_REVISION")
    if not units_resolved(graph):
        raise GraphValidationError("UNRESOLVED_UNITS")
    return _bind_split_request_validated(
        graph, graph_sha256, pieces, frame_ref=frame_ref,
        tenant_id=tenant_id, job_id=job_id, split_state=split_state,
        phase=phase,
    )


def _check_split_binding(graph, binding, *, graph_sha256=None):
    _bounded_json(binding)
    if type(binding) is not dict or set(binding) != {
        "source_rev", "source_hash", "graph_sha256", "frame_ref", "pieces",
        "split_state", "tenant_id", "job_id", "phase",
    }:
        raise GraphValidationError("INVALID_SOLVE_BINDING")
    actual_sha = graph_sha256 if graph_sha256 is not None else digest(graph)
    if (type(binding["source_rev"]) is not int
            or binding["source_rev"] != graph["rev"]
            or binding["source_hash"] != graph["source_hash"]
            or binding["graph_sha256"] != actual_sha):
        raise GraphValidationError("STALE_SOLVE_RESULT")
    if graph_sha256 is not None:
        if not units_resolved(graph):
            raise GraphValidationError("UNRESOLVED_UNITS")
        expected = _bind_split_request_validated(
            graph, graph_sha256, binding["pieces"],
            frame_ref=binding["frame_ref"], tenant_id=binding["tenant_id"],
            job_id=binding["job_id"], split_state=binding["split_state"],
            phase=binding["phase"],
        )
    else:
        expected = bind_split_request(
            graph, binding["pieces"], expected_rev=graph["rev"],
            frame_ref=binding["frame_ref"], tenant_id=binding["tenant_id"],
            job_id=binding["job_id"], split_state=binding["split_state"],
            phase=binding["phase"],
        )
    if binding != expected:
        raise GraphValidationError("INVALID_SOLVE_BINDING")


def _complete_split_search_checked(binding, proposals):
    _bounded_json(proposals)
    if type(proposals) is not list or len(proposals) != len(binding["pieces"]):
        raise GraphValidationError("INVALID_SOLVE_PROPOSAL")
    proofs = []
    try:
        for index, (piece, proposal) in enumerate(zip(binding["pieces"], proposals)):
            proofs.append(piece_proposal_provenance(
                proposal, {"grant_ref": "receipt-validation", "request": piece["request"]},
                binding["tenant_id"], piece_job_id(binding["job_id"], index)))
    except (ValueError, KeyError, TypeError):
        raise GraphValidationError("INVALID_SOLVE_PROPOSAL") from None
    return {"binding": _copy_json(binding), "proposals": _copy_json(proposals),
            "proofs": proofs, "status": "completed", "accepted": False,
            "initial_complete": binding["phase"] == "initial",
            "background_complete": binding["phase"] == "background"}


def complete_split_search(graph, binding, proposals):
    """complete_search for a split frame: every piece proven by the client, none accepted."""
    graph, graph_sha256 = _validate_graph_with_digest(graph)
    _check_split_binding(graph, binding, graph_sha256=graph_sha256)
    return _complete_split_search_checked(binding, proposals)


_COMPLETE_SPLIT_SEARCH_IMPL = complete_split_search


def _sequence_counts(responses):
    cells = [cell for response in responses
             for cell in _panels(response["data"]["final_grid"])]
    sequences = [_int(cell.get("Seq")) for cell in cells if cell.get("Id")]
    positive = [sequence for sequence in sequences if sequence > 0]
    return {"identified_cells": len(sequences), "positive_sequences": len(positive),
            "nonpositive_sequences": len(sequences) - len(positive),
            "repeated_positive_sequences": len(positive) - len(set(positive))}


def _split_edge_attribution(binding, responses, ordered_lists, witness):
    """Locate just the refused edge in verified children, with no carried cut lengths."""
    try:
        string_index = witness["string_ordinal"] - 1
        edge_index = witness["edge_ordinal"] - 1
        if not 0 <= string_index < len(ordered_lists):
            raise ValueError("invalid string ordinal")
        ordered = ordered_lists[string_index]
        if not 0 <= edge_index < len(ordered) - 1:
            raise ValueError("invalid edge ordinal")
        edge = tuple(ref.upper() for ref in ordered[edge_index:edge_index + 2])
        origins = {}
        explicit = False
        if len(binding["pieces"]) != len(responses):
            raise ValueError("missing child data")
        for index, (piece, response) in enumerate(zip(binding["pieces"], responses)):
            for cell in _panels(piece["request"]["grid"]):
                if cell["Code"] == 1 and cell["Id"].upper() in edge:
                    origins[cell["Id"].upper()] = index
            cells = sorted((_int(cell.get("Seq")), cell["Id"].upper())
                           for cell in _panels(response["data"]["final_grid"])
                           if cell.get("Id") and _int(cell.get("Seq")) > 0)
            refs = [ref for _, ref in cells]
            offset = 0
            # A partial child without reported lengths has no explicit cut. In
            # particular, never apply ordered_strings' last-length/default fallback.
            for length in response["data"]["best_result"]["info"].get("sequence_length", []):
                if type(length) is not int or length <= 0 or offset + length > len(refs):
                    raise ValueError("invalid child cut")
                cut = refs[offset:offset + length]
                explicit = explicit or any(pair == edge for pair in zip(cut, cut[1:]))
                offset += length
        return {**witness, "origin_piece_indices": [origins.get(ref) for ref in edge],
                "edge_in_explicit_child_cut": explicit}
    except Exception:
        # Diagnostics must never replace the production continuity refusal.
        return {**witness, "attribution_incomplete": True}


def accept_split_candidate(graph, candidate, *, expected_rev, plugin_parity=False):
    """The plugin's split commit: restitch the pieces, cut strings in final-grid Seq
    order (StringPlacement), then the same graph mutation as accept_candidate."""
    before, graph_sha256 = _validate_graph_with_digest(graph)
    if type(expected_rev) is not int or before["rev"] != expected_rev:
        raise GraphValidationError("STALE_GRAPH_REVISION")
    if not units_resolved(before):
        raise GraphValidationError("UNRESOLVED_UNITS")
    require_native_panel_metres(before)
    _bounded_json(candidate)
    if type(candidate) is not dict or "binding" not in candidate or "proposals" not in candidate:
        raise GraphValidationError("INVALID_SOLVE_CANDIDATE")
    if complete_split_search is _COMPLETE_SPLIT_SEARCH_IMPL:
        _check_split_binding(before, candidate["binding"], graph_sha256=graph_sha256)
        verified = _complete_split_search_checked(candidate["binding"], candidate["proposals"])
    else:
        verified = complete_split_search(before, candidate["binding"], candidate["proposals"])
    if candidate != verified:
        raise GraphValidationError("INVALID_SOLVE_CANDIDATE")
    result = _copy_json(before)
    binding = verified["binding"]
    frame, _ = _frame_pieces(result, binding["frame_ref"], binding["pieces"])
    members = set(_frame_panel_ids(frame))
    previous = _previous_frame_strings(result, members)
    responses = [proposal["proposal"] for proposal in verified["proposals"]]
    if failed_group_indices(responses, [list(range(len(responses)))]):
        raise GraphValidationError("SPLIT_PIECE_FAILED")
    try:
        merged = restitch(responses, [piece["row_indices"] for piece in binding["pieces"]])
        cut = ordered_strings(merged)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        raise GraphValidationError("INVALID_FINAL_GRID_ORDER", "split.restitch") from None
    # StringPlacement commits upper-cased handles; map them back to panel ids.
    by_upper = {ref.upper(): ref for ref in members}
    if len(by_upper) != len(members):
        raise GraphValidationError("AMBIGUOUS_PANEL_IDENTITY")
    ordered_lists = [[by_upper.get(identity) for identity in string] for string in cut]
    flat = [ref for string in ordered_lists for ref in string]
    if (not ordered_lists or any(not string for string in ordered_lists)
            or None in flat or len(set(flat)) != len(flat) or set(flat) != members):
        failure = GraphValidationError("INVALID_FINAL_GRID_ORDER", "split.coverage")
        known = [ref for ref in flat if ref is not None]
        failure.coverage_attribution = {
            "empty_extraction": not ordered_lists or any(not string for string in ordered_lists),
            "unknown_identity": None in flat,
            "repeated_identity": len(set(known)) != len(known),
            "missing_members": bool(members - set(known)),
            "expected_members": len(members), "extracted_members": len(flat),
            "unknown_members": len(flat) - len(known),
            "repeated_members": len(known) - len(set(known)),
            "missing_member_count": len(members - set(known)),
            "before_restitch": _sequence_counts(responses),
            "after_restitch": _sequence_counts([merged]),
        }
        raise failure
    proofs = verified["proofs"]
    response_sha256 = digest([proof["response_sha256"] for proof in proofs])
    try:
        _replace_frame_strings(before, result, frame, members, previous, ordered_lists, response_sha256,
                               plugin_parity=plugin_parity)
    except GraphValidationError as exc:
        if exc.code == "DISCONTIGUOUS_SOLVE_STRING" and exc.path == "solve.continuity":
            try:
                exc.continuity_attribution = _split_edge_attribution(
                    binding, responses, ordered_lists, exc.continuity_attribution)
            except Exception:
                pass  # Keep the original refusal and its basic witness.
        raise
    frame["extra"]["solve"] = {
        "initial_complete": True, "background_complete": verified["background_complete"],
        "accepted_phase": binding["phase"], "source_rev": before["rev"],
        "job_id": binding["job_id"], "execution_mode": proofs[0]["execution_mode"],
        "solver": copy.deepcopy(proofs[0]["solver"]),
        "request_sha256": digest([proof["request_sha256"] for proof in proofs]),
        "response_sha256": response_sha256,
        "split": {
            "jogs": binding["split_state"]["jogs"], "depth": binding["split_state"]["depth"],
            "pieces": [{"row_indices": list(piece["row_indices"]),
                        "request_sha256": proof["request_sha256"],
                        "response_sha256": proof["response_sha256"],
                        "partial_beam": proof["partial_beam"]}
                       for piece, proof in zip(binding["pieces"], proofs)],
        },
        "upstream_sha256": upstream_basis(result),
    }
    return finish_mutation(before, result, "solar-commit-solve")


def _refresh_corrected_geometry(graph, strings, changed_ids, source_rev):
    # Only routes produced from panel centres can be reconstructed from membership.
    # Measured/manual routes remain stale for their own producer to repair.
    panels = {panel["id"]: panel for panel in graph["panels"]}
    for ref in changed_ids:
        string = strings[ref]
        provenance = string["extra"].get("length_provenance")
        if (not isinstance(provenance, dict) or provenance.get("source") != "derived"
                or provenance.get("rule") != "panel-centre-path"):
            continue
        refs = string["ordered_panel_refs"]
        if any(ref not in panels for ref in refs):
            continue  # Compact slot routes retain their existing producer boundary.
        points = [copy.deepcopy(panels[ref]["centre"]) for ref in refs]
        length_m = sum(math.dist(a + [0] * (3 - len(a)), b + [0] * (3 - len(b)))
                       for a, b in zip(points, points[1:]))
        string.update(route=points, length_ft=length_m / 0.3048)
        provenance.update(source_rev=source_rev, writer="solar-correct-string")
        if not refs:
            string["extra"].pop("polarity", None)
            continue
        old = string["extra"].get("polarity")
        polarity = copy.deepcopy(old) if isinstance(old, dict) else {}
        # A manual ordering change is no longer described by the solver response hash.
        polarity.pop("response_sha256", None)
        polarity.update(source="derived", rule="ordered-membership-first-negative-last-positive",
                        negative_panel_ref=refs[0], positive_panel_ref=refs[-1],
                        source_rev=source_rev)
        string["extra"]["polarity"] = polarity


def correct_graph(graph, params):
    _bounded_json(params)
    if type(params) is not dict or set(params) - {
        "expected_rev", "memberships", "settings_changes", "cancel",
    } or type(params.get("cancel", False)) is not bool:
        raise GraphValidationError("INVALID_CORRECTION")
    before = checked_graph(graph, params.get("expected_rev"))
    if params.get("cancel", False):
        return before
    memberships, settings = params.get("memberships", []), params.get("settings_changes", {})
    if (type(memberships) is not list or len(memberships) > 1000
            or type(settings) is not dict or set(settings) - SETTINGS_FIELDS
            or not (memberships or settings)):
        raise GraphValidationError("INVALID_CORRECTION")
    result, changed = copy.deepcopy(before), []
    strings = {s["id"]: s for s in result["strings"]}
    for edit in memberships:
        if (type(edit) is not dict or set(edit) != {"string_ref", "ordered_panel_refs"}
                or type(edit["string_ref"]) is not str or edit["string_ref"] not in strings
                or edit["string_ref"] in changed
                or type(edit["ordered_panel_refs"]) is not list
                or len(edit["ordered_panel_refs"]) > 100000
                or any(type(ref) is not str for ref in edit["ordered_panel_refs"])):
            raise GraphValidationError("INVALID_CORRECTION")
        string = strings[edit["string_ref"]]
        refs = copy.deepcopy(edit["ordered_panel_refs"])
        string.update(ordered_panel_refs=refs, module_count=len(refs),
                      from_ref=refs[0] if refs else None, to_ref=refs[-1] if refs else None)
        changed.append(string["id"])
    if settings:
        result["settings"].update(copy.deepcopy(settings))
        result["settings"]["global_string_sizing_confirmed"] = False
        result["settings"]["extra"].pop("string_sizing", None)
        changed.append(result["settings"]["id"])
    sync_assignments(result)
    _refresh_corrected_geometry(result, strings,
        [edit["string_ref"] for edit in memberships], before["rev"])
    invalidate_dependents(before, result, changed)
    return finish_mutation(before, result, "solar-correct-string")


def homeruns_follow_topology(graph):
    """True when every homerun from a string ends at that string's current inverter (its L1 in
    L1/L2 mode). Catches a topology edit whose writer did not mark validity, the way
    upstream_basis catches an unmarked solve input. One pass over strings and routes."""
    strings = {string["id"]: string for string in graph["strings"]}
    return all(route["to_ref"] == strings[route["from_ref"]]["inverter_ref"]
               for route in graph["routes"]
               if route["route_kind"] in HOMERUN_KINDS and route["from_ref"] in strings)


def feeders_follow_topology(graph):
    """True when every feeder ends at the central inverter its L1 currently names in l2_ref.
    Catches an L1 reassignment whose writer did not mark validity. One pass over inverters and
    routes; validate_graph has already proved every feeder starts at an L1 device."""
    inverters = {inverter["id"]: inverter for inverter in graph["inverters"]}
    return all(inverters[route["from_ref"]]["l2_ref"] == route["to_ref"]
               for route in graph["routes"] if route["route_kind"] == "feeder")


def _slot_templates_valid(graph):
    """True when every compact frame's shared slot panel template is valid. The template is the
    validity of each of that frame's slot panels, which entities() does not list."""
    return all(frame["ground_slots"]["panel"]["validity"].get("state") == "valid"
               for frame in graph["frames"] if "ground_slots" in frame)


def _solve_stamps_current(graph, tables):
    """True when every frame's recorded solve digest equals the graph's upstream basis. Fails
    closed on a solve record that is not an object. The basis is computed only when a frame
    carries a digest, so an unsolved full site pays no basis pass."""
    stamps = []
    for frame in graph["frames"]:
        if "solve" not in frame["extra"]:
            continue
        solve = frame["extra"]["solve"]
        if type(solve) is not dict:
            return False
        if "upstream_sha256" in solve:
            stamps.append(solve["upstream_sha256"])
    if not stamps:
        return True
    basis = _upstream_basis(graph, tables)
    return all(stamp == basis for stamp in stamps)


def require_current_export(graph):
    """Export adapters must call this before labelling output current. A compact graph and its
    expansion get the same answer; slots are decoded once and never expanded."""
    graph = validate_graph(graph)
    require_native_panel_metres(graph)
    tables = _slot_tables(graph)
    if (any(e["validity"]["state"] != "valid" for e in entities(graph))
            or not _slot_templates_valid(graph)
            or not _solve_stamps_current(graph, tables)
            or any(_coverage(graph, _slot_ids(graph, tables)).values())
            or not homeruns_follow_topology(graph)
            or not feeders_follow_topology(graph)):
        raise GraphValidationError("SOLAR_OUTPUT_NOT_CURRENT")
    return graph


def version_companion(intake, before, after):
    """Embed graph and digest in the existing intake, without dropping CAD data."""
    _bounded_companion_json(intake)
    before_sha = None
    if before is None:
        after_validated, after_sha = _validate_graph_with_digest(after)
        after = _copy_json(after_validated)
        if type(intake) is not dict:
            raise GraphValidationError("STALE_GRAPH_COMPANION")
        has_graph = "solar_design_graph" in intake
        has_digest = "solar_design_graph_sha256" in intake
        if has_graph and has_digest:
            raise GraphValidationError("GRAPH_ALREADY_EMBEDDED")
        if has_graph or has_digest:
            raise GraphValidationError("INVALID_SEED_PARENT")
        if after["rev"] != 1 or after["parent_rev"] != 0:
            raise GraphValidationError("INVALID_SEED_GRAPH")
    else:
        before, before_sha = _validate_graph_with_digest(before)
        after_validated, after_sha = _validate_graph_with_digest(after)
        after = _copy_json(after_validated)
    if before is not None and (type(intake) is not dict or intake.get("solar_design_graph") != before
            or intake.get("solar_design_graph_sha256") != before_sha
            or after["rev"] != before["rev"] + 1
            or after["project"]["id"] != before["project"]["id"]):
        raise GraphValidationError("STALE_GRAPH_COMPANION")
    result = {
        k: _copy_json(v)
        for k, v in intake.items()
        if k not in ("solar_design_graph", "solar_design_graph_sha256")
    }
    result["solar_design_graph"] = after
    result["solar_design_graph_sha256"] = after_sha
    _bounded_companion_json(result)
    return result


def publish_version(backend, tenant_id, drawing_id, *, parent_version, before, after,
                    holder, fence, job_id, request_sha256):
    """Broker-only adapter to the existing fenced, compare-and-set write lane.

    Intake-backed versions carry the graph atomically in the version payload.
    With before=None, seed mode publishes the graphless parent's first graph.
    Raw DWG publication must use the licensed writer's companion transaction;
    this adapter refuses to replace DWG bytes with JSON. No caller-selected
    backend, identity or fencing value belongs in tool parameters.

    The checkout pre-check is outside the store lock. The commit re-checks
    ownership under its own lock and compare-and-sets the head, so another
    session's lease cannot authorize this write. A legacy lease can expire
    between these checks without a new owner, preserving single-writer safety;
    the postgres authority refuses that expired lease too.

    The job binding is checked twice outside the store's lock: at entry so a
    replay needs no checkout, and again after the head read. This is not atomic
    with the store's commit: a second request under the same job with an undo or
    redo moving the head back between the second scan and the locked commit is
    not excluded. The jobs path mints one identifier per request, so its caller
    never presents two requests under one job id.

    Broker-only names the intended caller; this function performs no access
    check of its own. A store read or write failure is re-raised as a path-free
    OSError.
    """
    try:
        return _publish_version(
            backend, tenant_id, drawing_id, parent_version=parent_version,
            before=before, after=after, holder=holder, fence=fence,
            job_id=job_id, request_sha256=request_sha256,
        )
    except OSError as exc:
        message = "solar graph store access failed"
        if exc.errno is not None:
            raise OSError(exc.errno, message) from None
        raise OSError(message) from None


def _publish_version(backend, tenant_id, drawing_id, *, parent_version, before, after,
                     holder, fence, job_id, request_sha256):
    import json
    import write_loop
    import store
    from tenant_id_validator import validate_tenant_id

    validate_tenant_id(tenant_id)
    validate_tenant_id(drawing_id, kind="drawing id")
    if type(parent_version) is not int or parent_version < 1:
        raise GraphValidationError("INVALID_PARENT_VERSION")
    if (type(job_id) is not str or not 1 <= len(job_id) <= 128
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-"
                   for c in job_id)
            or type(request_sha256) is not str or len(request_sha256) != 64
            or any(c not in "0123456789abcdef" for c in request_sha256)):
        raise GraphValidationError("INVALID_JOB_BINDING")
    if (type(holder) is not str or not holder or holder == store.ANONYMOUS_HOLDER
            or type(fence) is not int or fence < 1):
        raise GraphValidationError("CHECKOUT_REQUIRED")
    manifest = store.load_manifest(
        backend, store.sanitize_id(tenant_id), store.sanitize_id(drawing_id))
    workitem_id = "solar-graph:" + job_id
    note = ("solar-graph-seed:" if before is None else "solar-graph-commit:") + request_sha256
    def _replay(manifest):
        for entry in manifest["versions"]:
            if entry.get("workitem_id") != workitem_id:
                continue
            if entry.get("note") != note:
                raise GraphValidationError("JOB_BINDING_REUSED")
            if entry.get("parent") != parent_version:
                raise GraphValidationError("JOB_BINDING_REUSED")
            # A successful intake-backed commit has an immutable JSON parent.
            # Read its bytes directly so replay cannot mint an intake cache proof.
            try:
                _, parent_key = store.resolve_version(backend, tenant_id, drawing_id, parent_version)
                parent_bytes = backend.get(parent_key)
                payload = version_companion(json.loads(parent_bytes), before, after)
                if before is None and hashlib.sha256(parent_bytes).hexdigest() != after["source_hash"]:
                    raise GraphValidationError("SOURCE_HASH_MISMATCH")
                if entry.get("sha256") != hashlib.sha256(canonical_bytes(payload)).hexdigest():
                    raise GraphValidationError("JOB_BINDING_REUSED")
            except GraphValidationError:
                raise
            except (KeyError, ValueError, UnicodeError, TypeError, RecursionError):
                raise GraphValidationError("JOB_BINDING_REUSED") from None
            return {"version": entry["v"], "parent_version": entry["parent"],
                    "graph_sha256": digest(after), "intake_sha256": entry["sha256"],
                    "job_id": job_id, "request_sha256": request_sha256, "replayed": True,
                    **({"seeded": True} if before is None else {})}
        return None

    replay = _replay(manifest)
    if replay is not None:
        return replay
    checkout = manifest.get("checkout")
    if not store.checkout_active(checkout):
        raise GraphValidationError("CHECKOUT_REQUIRED")
    if checkout.get("holder") != holder or checkout.get("fence") != fence:
        raise GraphValidationError("CHECKOUT_DENIED")
    version, intake = write_loop.read_intake(backend, tenant_id, drawing_id, "head")
    # One extra manifest read per fresh publish checks bindings after the head read.
    replay = _replay(store.load_manifest(
        backend, store.sanitize_id(tenant_id), store.sanitize_id(drawing_id)))
    if replay is not None:
        return replay
    if version != parent_version:
        raise GraphValidationError("STALE_GRAPH_REVISION")
    payload = version_companion(intake, before, after)
    _, key = store.resolve_version(backend, tenant_id, drawing_id, version)
    try:
        parent_bytes = backend.get(key)
        if json.loads(parent_bytes) != intake:
            raise ValueError()
    except (ValueError, UnicodeError):
        raise GraphValidationError("LICENSED_GRAPH_COMMIT_REQUIRED") from None
    if before is None and hashlib.sha256(parent_bytes).hexdigest() != after["source_hash"]:
        raise GraphValidationError("SOURCE_HASH_MISMATCH")
    data = canonical_bytes(payload)
    with write_loop.drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            raise GraphValidationError("DRAWING_MUTATION_REFUSED")
        try:
            new_version = write_loop._put_bytes_version(
                backend, tenant_id, drawing_id, data, parent_version=parent_version,
                meta={"tool": "solar-graph", "workitem_id": workitem_id, "note": note},
                holder=holder, fence=fence, require_parent_is_head=True,
            )
        except store.CheckoutDenied:
            raise GraphValidationError("CHECKOUT_DENIED") from None
        except ValueError as exc:
            if str(exc).startswith("stale parent"):
                raise GraphValidationError("STALE_GRAPH_REVISION") from None
            raise
    return {"version": new_version, "parent_version": parent_version,
            "graph_sha256": digest(after), "intake_sha256": hashlib.sha256(data).hexdigest(),
            "job_id": job_id, "request_sha256": request_sha256, "replayed": False,
            **({"seeded": True} if before is None else {})}
