"""Panel groups for intake graphs and the existing licensed drawing path.

The local run commits caller-named membership with kernel matrix placement and
graph-derived geometry and assignments. The drawing path keeps its broker-supplied
matrix transaction. Electrical grouping validates sizing; explicitly requested
geometry-only groups leave electrical sizing unknown on an unassigned graph.
"""
import copy
import hashlib
import math
from statistics import median
from uuid import UUID

from mutation_plan import emit_plan, plan_sha256, validate_mutations
from solar_design_graph import MAX_NODES, GraphValidationError, _bounded_json, entities
import solar_panel_group_kernel as kernel
from solar_sizing_client import advance, checked_graph, require_sizing
from solar_sizing_power import frame_module_power
from solar_solve_results import require_native_panel_metres


_CELL_KEYS = ("code", "panel_ref", "seq", "inverter_id", "string_input_number", "x", "y", "angle")
# One dict plus its keys and values per cell: 29,411 cells at MAX_NODES 500000.
_MAX_MATRIX_CELLS = MAX_NODES // (1 + 2 * len(_CELL_KEYS))


def create_groups(graph, params, *, drawing_intake, licensed_matrix=None):
    _bounded_json(params)
    if (type(params) is not dict
            or set(params) - {"expected_rev", "groups", "cancel"}
            or type(params.get("cancel", False)) is not bool):
        raise GraphValidationError("INVALID_GROUP_REQUEST")
    result = checked_graph(graph, params.get("expected_rev"))
    if params.get("cancel", False):
        return {"graph": result, "mutations": {}, "plan": None, "cancelled": True}
    require_native_panel_metres(result)
    require_sizing(result)
    groups = params.get("groups")
    if type(groups) is not list or not 1 <= len(groups) <= 128:
        raise GraphValidationError("INVALID_GROUP_REQUEST")
    panels = {p["id"]: p for p in result["panels"]}
    seen = set()
    seen_handles = set()
    names = {f["name"].casefold() for f in result["frames"]}
    mutations = {"added_groups": []}
    for group in groups:
        if type(group) is not dict or set(group) != {"name", "panel_refs"}:
            raise GraphValidationError("INVALID_GROUP_REQUEST")
        name, refs = group["name"], group["panel_refs"]
        if (type(name) is not str or not name.strip() or len(name) > 255
                or "[" in name or name.casefold() in names
                or type(refs) is not list or not 2 <= len(refs) <= 4096
                or any(type(ref) is not str for ref in refs)):
            raise GraphValidationError("INVALID_GROUP_REQUEST")
        names.add(name.casefold())
        if len(set(refs)) != len(refs) or seen.intersection(refs):
            raise GraphValidationError("INVALID_GROUP_COVERAGE")
        seen.update(refs)
        handles = []
        for ref in refs:
            panel = panels.get(ref)
            if panel is None:
                raise GraphValidationError("MISSING_PANEL")
            if panel["frame_ref"] is not None:
                raise GraphValidationError("PANEL_ALREADY_GROUPED")
            handle = panel["provenance"].get("source_handle")
            if type(handle) is not str or handle.upper() in seen_handles:
                raise GraphValidationError("AMBIGUOUS_PANEL_HANDLE")
            seen_handles.add(handle.upper())
            handles.append(handle)
        mutations["added_groups"].append({"name": name, "members": handles})
    _bounded_json(drawing_intake)
    canonical = validate_mutations(drawing_intake, mutations)
    plan = emit_plan(canonical, base_sha256=result["source_hash"], base_intake=drawing_intake)
    if licensed_matrix is None:
        raise GraphValidationError("LICENSED_MATRIX_REQUIRED")
    reply = licensed_matrix(plan=plan, graph=copy.deepcopy(result),
                            groups=copy.deepcopy(groups), timeout=50)
    _bounded_json(reply)
    if (type(reply) is not dict or set(reply) != {"plan_sha256", "frames"}
            or reply["plan_sha256"] != plan_sha256(plan)
            or type(reply["frames"]) is not list or len(reply["frames"]) != len(groups)):
        raise GraphValidationError("INVALID_LICENSED_MATRIX")
    frames = copy.deepcopy(reply["frames"])
    changed = []
    try:
        for frame, group in zip(frames, groups):
            if (frame["name"] != group["name"] or frame["panel_refs"] != group["panel_refs"]
                    or not frame["matrix"] or not frame["matrix"][0]):
                raise GraphValidationError("INVALID_LICENSED_MATRIX")
            zone_ref = frame["electrical_zone_ref"]
            if zone_ref is not None:
                zone = next((z for z in result["electrical_zones"] if z["id"] == zone_ref), None)
                if zone is None or not set(group["panel_refs"]) <= set(zone["panel_refs"]):
                    raise GraphValidationError("INVALID_ZONE_COVERAGE")
            if result["settings"]["extra"]["string_sizing"]["mode"] == "zones" and zone_ref is None:
                raise GraphValidationError("INVALID_ZONE_COVERAGE")
            cell_refs = set()
            for row_number, row in enumerate(frame["matrix"]):
                for column, cell in enumerate(row):
                    ref = cell["panel_ref"]
                    if ref is None:
                        continue
                    if ref not in group["panel_refs"] or ref in cell_refs:
                        raise GraphValidationError("INVALID_GROUP_COVERAGE")
                    cell_refs.add(ref)
                    panel = panels[ref]
                    if any(not math.isclose(cell[key], value, abs_tol=1e-9, rel_tol=1e-9)
                           for key, value in (("x", panel["centre"][0]), ("y", panel["centre"][1]),
                                              ("angle", panel["angle"]))):
                        raise GraphValidationError("GROUP_GEOMETRY_MISMATCH")
                    panel["frame_ref"] = frame["id"]
                    panel["matrix_cell"] = {"row": row_number, "col": column}
                    changed.append(panel)
            if cell_refs != set(group["panel_refs"]):
                raise GraphValidationError("INVALID_GROUP_COVERAGE")
            result["frames"].append(frame)
            changed.append(frame)
        result = advance(result, changed, "solar-panel-groups")
    except (KeyError, TypeError, IndexError, OverflowError, AttributeError):
        raise GraphValidationError("INVALID_LICENSED_MATRIX") from None
    return {"graph": result, "mutations": canonical, "plan": plan.decode("utf-8"),
            "plan_sha256": plan_sha256(plan), "cancelled": False}


def _measurement_bands(panels, axis):
    """Limit the full spread of a band to the kernel's outline precision."""
    band = []
    for panel in sorted(panels, key=lambda entry: entry[axis]):
        if band and panel[axis] - band[0][axis] > kernel.INTAKE_LENGTH_TOL:
            yield band
            band = []
        band.append(panel)
    if band:
        yield band


def _discover_groups(graph, settings, source_intake):
    """Derive memberships from the pinned drawing, never from request handles."""
    keys = {"BranchMaxOffset", "AlignmentTolerance", "InstallationDesign"}
    if (type(settings) is not dict or set(settings) != keys
            or settings["InstallationDesign"] != graph["project"]["installation_design"]
            or any(type(settings[key]) not in (int, float)
                   or not math.isfinite(settings[key]) or not 0 < settings[key] <= 1e6
                   for key in ("BranchMaxOffset", "AlignmentTolerance"))):
        raise GraphValidationError("INVALID_GROUP_REQUEST")
    if source_intake is None:
        raise GraphValidationError("SOURCE_INTAKE_REQUIRED")
    recognised = kernel.panels_from_intake(source_intake,
        layer_contains=graph["settings"]["panel_layer_contains"],
        installation_design=settings["InstallationDesign"])
    source = {panel["handle"].upper(): panel for panel in recognised}
    scale = graph["project"]["units"]["meters_per_unit"]
    available, by_handle, graph_handles = [], {}, set()
    for panel in graph["panels"]:
        handle = panel["provenance"].get("source_handle")
        key = handle.upper() if type(handle) is str else None
        if key not in source or key in graph_handles:
            raise GraphValidationError("AMBIGUOUS_PANEL_HANDLE")
        graph_handles.add(key)
        geometry = source[key]
        if (any(not math.isclose(a * scale, b, rel_tol=1e-9, abs_tol=1e-9 * scale)
                for a, b in zip(geometry["centre"], panel["centre"], strict=True))
                or kernel.angle_key(geometry["angle"]) != kernel.angle_key(math.radians(panel["angle"]))):
            raise GraphValidationError("GROUP_GEOMETRY_MISMATCH")
        if panel["frame_ref"] is not None:
            continue
        available.append(geometry)
        by_handle[key] = panel
    if graph_handles != set(source):
        raise GraphValidationError("INVALID_GROUP_COVERAGE")
    available.sort(key=lambda panel: kernel.handle_sort_key(panel["handle"]))
    discovered = []
    # Defer matrix allocation to run(), where the cumulative graph budget applies.
    # Measurement bands and island spacing use only drawing-unit inputs.
    for widths in _measurement_bands(available, "column_dim"):
        for size in _measurement_bands(widths, "row_dim"):
            # A panel of a different size cannot bridge two otherwise separate islands.
            size.sort(key=lambda panel: kernel.handle_sort_key(panel["handle"]))
            for island in kernel.island_partition(size, settings["BranchMaxOffset"]):
                angles = {}
                for index in island:
                    panel = size[index]
                    angles.setdefault(kernel.angle_key(panel["angle"]), []).append(panel["handle"])
                discovered.extend(angles.values())
    discovered.sort(key=lambda members: kernel.handle_sort_key(members[0]))
    names = {frame["name"].casefold() for frame in graph["frames"]}
    groups = []
    for members in discovered:
        measurements = [source[handle.upper()] for handle in members]
        name = "Roof group " + members[0].upper()
        while name.casefold() in names:
            name += " new"
        names.add(name.casefold())
        groups.append({"name": name,
            "panel_refs": [by_handle[handle.upper()]["id"] for handle in members],
            "alignment_tolerance": settings["AlignmentTolerance"],
            "module_width_along_row": median(panel["column_dim"] for panel in measurements),
            "module_height_across_row": median(panel["row_dim"] for panel in measurements)})
    return groups


def run(graph, params, *, _creation=None, source_intake=None):
    """Commit deterministic frames on an intake-embedded graph.

    `_creation` is the canonical project path's private channel (never a request field): when
    given, each frame id comes from `_creation["new_id"]("frame", group_index, occupied)` in
    request group order, checked against every stored entity and every earlier allocation, and
    each frame's `created_at` is `_creation["created_at"]`. Without it the standalone ids and
    timestamps are unchanged.
    """
    try:
        group_keys = {"name", "panel_refs", "alignment_tolerance",
                      "module_width_along_row", "module_height_across_row"}
        if (type(params) is not dict
                or set(params) - {"expected_rev", "groups", "discover", "cancel", "geometry_only"}
                or "discover" in params and "groups" in params
                or type(params.get("geometry_only", False)) is not bool
                or type(params.get("cancel", False)) is not bool):
            raise GraphValidationError("INVALID_GROUP_REQUEST")
        groups = params.get("groups")
        if "discover" not in params and not params.get("cancel", False) and (
                type(groups) is not list or not 1 <= len(groups) <= 128
                or any(type(group) is not dict or set(group) != group_keys for group in groups)):
            raise GraphValidationError("INVALID_GROUP_REQUEST")
        result = checked_graph(graph, params.get("expected_rev"))
        if params.get("cancel", False):
            return result
        require_native_panel_metres(result)
        explicit_geometry = params.get("geometry_only", False)
        if explicit_geometry and result["project"]["installation_design"] != "Roof":
            raise GraphValidationError("GEOMETRY_GROUPS_REQUIRE_ROOF_DESIGN")
        if explicit_geometry and any(result[key] for key in (
                "strings", "inverters", "routes", "schedules", "electrical_zones")):
            raise GraphValidationError("GEOMETRY_GROUPS_REQUIRE_UNASSIGNED_DESIGN")
        sizing = None if explicit_geometry else require_sizing(result)
        geometry_only = explicit_geometry or "discover" in params and sizing["mode"] == "manual-global"
        if "discover" in params:
            groups = _discover_groups(result, params["discover"], source_intake)
            if not 1 <= len(groups) <= 128:
                raise GraphValidationError("INVALID_GROUP_REQUEST")

        panels = {panel["id"]: panel for panel in result["panels"]}
        names = {frame["name"].casefold() for frame in result["frames"]}
        seen, seen_handles = set(), set()
        prepared, panel_to_group = [], {}
        for index, group in enumerate(groups):
            name, refs = group["name"], group["panel_refs"]
            if (type(name) is not str or not name.strip() or len(name) > 255
                    or "[" in name or name.casefold() in names
                    or type(refs) is not list or not (1 if "discover" in params else 2) <= len(refs) <= 4096
                    or any(type(ref) is not str for ref in refs)
                    or any(type(group[key]) not in (int, float)
                           or not 0 < group[key] <= 1e6 or not math.isfinite(group[key])
                           for key in ("alignment_tolerance", "module_width_along_row",
                                       "module_height_across_row"))):
                raise GraphValidationError("INVALID_GROUP_REQUEST")
            names.add(name.casefold())
            if len(set(refs)) != len(refs) or seen.intersection(refs):
                raise GraphValidationError("INVALID_GROUP_COVERAGE")
            seen.update(refs)
            members = []
            for ref in refs:
                panel = panels.get(ref)
                if panel is None:
                    raise GraphValidationError("MISSING_PANEL")
                if panel["frame_ref"] is not None:
                    raise GraphValidationError("PANEL_ALREADY_GROUPED")
                handle = panel["provenance"].get("source_handle")
                if type(handle) is not str or handle.upper() in seen_handles:
                    raise GraphValidationError("AMBIGUOUS_PANEL_HANDLE")
                seen_handles.add(handle.upper())
                try:
                    order = kernel.handle_sort_key(handle)
                except kernel.PanelGroupKernelError:
                    raise GraphValidationError("INVALID_PANEL_HANDLE") from None
                members.append((order, panel))
                panel_to_group[ref] = index
            members = [panel for _, panel in sorted(members, key=lambda member: member[0])]
            angle_keys = {kernel.angle_key(math.radians(panel["angle"])) for panel in members}
            if len(angle_keys) != 1:
                raise GraphValidationError("MIXED_GROUP_ANGLE")
            row_angle = kernel.group_row_angle(math.radians(members[0]["angle"]))
            prepared.append((group, members, next(iter(angle_keys)), row_angle))

        # Traverse strings once, distributing each sequence through its panel index.
        sequences = [[] for _ in groups]
        for string in result["strings"]:
            portions = {}
            for ref in string["ordered_panel_refs"]:
                index = panel_to_group.get(ref)
                if index is not None:
                    portions.setdefault(index, []).append(ref)
            for index, refs in portions.items():
                sequences[index].append({"string_ref": string["id"], "ordered_panel_refs": refs})
        string_inputs = {
            assignment["string_ref"]: (inverter["id"], assignment["input_number"])
            for inverter in result["inverters"] for assignment in inverter["input_assignments"]
        }
        zones = [(zone["id"], set(zone["panel_refs"])) for zone in result["electrical_zones"]]
        changed = []
        cells_used = 0
        occupied = None if _creation is None else {entity["id"] for entity in entities(result)}
        for index, (group, members, angle_key, row_angle) in enumerate(prepared):
            refs = group["panel_refs"]
            by_handle = {panel["provenance"]["source_handle"]: panel for panel in members}
            # Discovery measures outlines in drawing units. Explicit native groups also
            # supply drawing dimensions and tolerance, while other groups use graph metres.
            scale = (result["project"]["units"]["meters_per_unit"]
                     if "discover" in params or all(
                         panel["provenance"]["created_by"] == "solar-panels-from-drawing"
                         for panel in members) else 1)
            try:
                placed = kernel.group_matrix(
                    [{"handle": panel["provenance"]["source_handle"], "centre": panel["centre"]}
                     for panel in members], row_angle, group["alignment_tolerance"] * scale,
                    max_cells=_MAX_MATRIX_CELLS - cells_used)
            except kernel.PanelGroupMatrixLimitError:
                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED") from None
            cells_used += len(placed) * len(placed[0]) if placed else 0
            placed_refs = {by_handle[handle]["id"] for row in placed for handle in row
                           if handle is not None}
            if placed_refs != set(refs):
                raise GraphValidationError("GROUP_MATRIX_COLLISION")
            zone_ref = next((zone for zone, coverage in zones if set(refs) <= coverage), None)
            if sizing is not None and sizing["mode"] == "zones" and zone_ref is None:
                raise GraphValidationError("INVALID_ZONE_COVERAGE")

            if _creation is None:
                identity = str(result["rev"]) + ":" + ",".join(sorted(refs))
                raw = hashlib.sha256((result["source_hash"] + ":frame:" + identity).encode("utf-8")).digest()[:16]
                frame_id = f"leaf:frame:{UUID(bytes=raw, version=4)}"
                created_at = members[0]["provenance"]["created_at"]
            else:
                frame_id = _creation["new_id"]("frame", index, occupied)
                if frame_id in occupied:
                    raise GraphValidationError("DUPLICATE_APPLICATION_ID")
                occupied.add(frame_id)
                created_at = _creation["created_at"]
            matrix = []
            for row_number, row in enumerate(placed):
                cells = []
                for column, handle in enumerate(row):
                    panel = by_handle[handle] if handle is not None else None
                    inverter_id, input_number = string_inputs.get(
                        panel["assignment"]["string_ref"], (None, None)) if panel else (None, None)
                    cells.append(dict(zip(_CELL_KEYS, (
                        "panel" if panel else "empty", panel["id"] if panel else None,
                        panel["assignment"]["seq"] if panel else None,
                        inverter_id, input_number,
                        panel["centre"][0] if panel else 0.0,
                        panel["centre"][1] if panel else 0.0,
                        panel["angle"] if panel else 0.0,
                    ), strict=True)))
                    if panel:
                        panel["frame_ref"] = frame_id
                        panel["matrix_cell"] = {"row": row_number, "col": column}
                        changed.append(panel)
                matrix.append(cells)
            assignments = []
            for ref in refs:
                assignment = panels[ref]["assignment"]
                inverter_id, input_number = string_inputs.get(assignment["string_ref"], (None, None))
                assignments.append({"panel_ref": ref, "string_ref": assignment["string_ref"],
                                    "seq": assignment["seq"], "inverter_id": inverter_id,
                                    "string_input_number": input_number})
            frame = {
                "id": frame_id, "kind": "frame", "rev": result["rev"],
                "extra": ({"grouping_basis": "geometry-only", "module_power_status": "unknown",
                           "sizing_evidence_mode": "not-requested" if explicit_geometry else "manual-global"}
                          if geometry_only else {}),
                "validity": {"state": "valid", "reasons": []},
                "name": group["name"], "panel_refs": refs[:],
                "insertion_point": members[0]["centre"][:], "installation_design": "Roof",
                "module_rows": len(matrix), "module_columns": len(matrix[0]),
                "module_slots": len(matrix) * len(matrix[0]),
                "module_power_watts": (0.0 if geometry_only
                                       else frame_module_power(result, refs, zone_ref)),
                "module_width_along_row": group["module_width_along_row"] * scale,
                "module_height_across_row": group["module_height_across_row"] * scale,
                "electrical_zone_ref": zone_ref, "matrix": matrix,
                "sequences": sequences[index], "panel_assignments": assignments,
                "provenance": {
                    "created_by": "solar-panel-groups", "last_writer": "solar-panel-groups",
                    "created_at": created_at,
                    "source_rev": result["rev"], "source_hash": result["source_hash"],
                    "kernel": "solar_panel_group_kernel", "angle_key": angle_key, "row_angle": row_angle,
                },
            }
            result["frames"].append(frame)
            changed.append(frame)
        return advance(result, changed, "solar-panel-groups")
    except GraphValidationError:
        raise
    except (KeyError, TypeError, IndexError, AttributeError, ArithmeticError, RecursionError, ValueError):
        raise GraphValidationError("GROUP_KERNEL_REFUSED") from None
