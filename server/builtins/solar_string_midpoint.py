"""Add ONE midpoint-connection string between two picked panels: the Studio counterpart of LEAFSTRINGMID.

Plugin semantics, read from the licensed source (Branch2025 Commands.cs:4642-4865 and
LeafSolarDesign.Core/StringMidpointPlacer.cs): LEAFSTRINGMID asks for two endpoint panels,
refuses identical picks and picks on different layers (the layer is the panel group), takes
the first pick's extents diagonal, gathers the same-layer panels a crossing window padded six
diagonals around the picks touches, links centroids within 1.5 diagonals, walks the shortest
path, and commits in one transaction one polyline through the path's centroids on the string
layer, one "MID" text at the path's floor(N / 2) panel (height 0.4 diagonals), and XData
tag_position = that index under the `LEAF` RegApp on the polyline.

The path, label index, label text and label height come from the frozen port
server/solar_batch2_simple.string_midpoint_rows (receipt m1, w4-m1). This module maps the
design graph to that kernel's intake and commits the polyline as one new circuit:

* the panel group is the frame: both endpoints must carry the same frame_ref, and only that
  frame's panels are candidates, exactly as the plugin filters its window by the picked layer;
* the kernel runs in DRAWING units (graph centres are compute metres, divided by
  meters_per_unit), so the returned mid_string row is the plugin's row; the committed circuit
  keeps graph conventions (route = the path panels' centres in metres, length_ft);
* the extents are the axis-aligned box of the first pick's module (its frame's module width
  along the row and height across the row, turned by the panel's angle), as AutoCAD's
  GeometricExtents of a rotated block are;
* the tag is stored in the circuit's extra.midpoint (the v1 string entity has an open extra
  and no text entity kind, so tag_text_ref stays null); no schema change;
* declared divergences: the plugin draws over panels another string already holds and never
  bounds the length; a design graph holds a panel in at most one circuit, so this refuses
  PANEL_ALREADY_ASSIGNED, and the drawing's own committed sizing bounds the circuit as
  SINGLESTRING's counterpart does (STRING_LENGTH_NOT_SIZED, STRING_TOO_LONG).

Explicit membership uses up to 14 panels from the same group and minimizes drawing-plane
travel through all of them, retaining the proximity rule and fixed endpoints.
The caller's graph and params are never mutated.
"""
import copy
from datetime import datetime, timezone
from functools import lru_cache
import importlib.util
import math
from pathlib import Path

import solar_batch2_simple as kernel
from solar_design_graph import GraphValidationError, _bounded_json, new_id
from solar_sizing_client import checked_graph
from solar_solve_results import finish_mutation, invalidate_dependents, sync_assignments

TOOL = "solar-string-midpoint"
INVALID = "INVALID_STRING_MIDPOINT_REQUEST"
MAX_REF = 128
MAX_REV = 2147483647
REQUEST_KEYS = frozenset({"expected_rev", "start_panel_ref", "end_panel_ref"})
ASSIGNED_KEY = "assigned_panel_refs"
MAX_ASSIGNED_PANELS = 14
TAG_RULE = "leafstringmid-floor-half"
# The kernel's own refusal texts (solar_batch2_simple.string_midpoint_path) mapped to codes.
KERNEL_REFUSALS = {
    "no adjacency path between the endpoints": "MIDPOINT_NO_PATH",
    "the path is too short for a midpoint string": "MIDPOINT_PATH_TOO_SHORT",
}


def _load_single_add():
    path = Path(__file__).resolve().with_name("solar_string_add.py")
    spec = importlib.util.spec_from_file_location("_solar_string_midpoint_single", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


single = _load_single_add()


def _valid_request(request):
    if type(request) is not dict or set(request) - {ASSIGNED_KEY} != REQUEST_KEYS:
        return False
    start, end = request["start_panel_ref"], request["end_panel_ref"]
    rev = request["expected_rev"]
    if (type(rev) is not int or not 0 <= rev <= MAX_REV
            or not all(type(ref) is str and 1 <= len(ref) <= MAX_REF for ref in (start, end))):
        return False
    if ASSIGNED_KEY not in request:
        return True
    refs = request[ASSIGNED_KEY]
    return (type(refs) is list and kernel.MID_MIN_TRAVERSAL <= len(refs) <= MAX_ASSIGNED_PANELS
            and all(type(ref) is str and 1 <= len(ref) <= MAX_REF for ref in refs)
            and len(set(refs)) == len(refs) and start in refs and end in refs)


def extents(frame, panel):
    """(ex, ey) in metres: the axis-aligned box of the panel's module turned by its angle."""
    width, height = float(frame["module_width_along_row"]), float(frame["module_height_across_row"])
    turn = math.radians(panel["angle"])
    cos, sin = abs(math.cos(turn)), abs(math.sin(turn))
    return width * cos + height * sin, width * sin + height * cos


def _frame_views(graph, frame_ref, tables):
    """(index, panel) for every panel of one frame, in panel_views order, index being the panel's
    position in panel_views(graph, tables): stored panels first, then that frame's slots after
    every slot of the compact frames before it. Builds views for this frame's slots only."""
    found = [(index, panel) for index, panel in enumerate(graph["panels"])
             if panel["frame_ref"] == frame_ref]
    offset = len(graph["panels"])
    for frame in graph["frames"]:
        table = tables.get(frame["id"])
        if table is None:
            continue
        if frame["id"] == frame_ref:
            found.extend((offset + col, single.slot_view(frame["id"], table, col))
                         for col in range(len(table.ids)))
        offset += len(table.ids)
    return found


def _group_geometry(graph, panels, start_ref, refs):
    if any(ref not in panels for ref in refs):
        raise GraphValidationError("MISSING_PANEL")
    start = panels[start_ref]
    frame_ref = start["frame_ref"]
    frame = next((f for f in graph["frames"] if f["id"] == frame_ref), None) if frame_ref else None
    if frame is None:
        raise GraphValidationError("PANEL_GROUP_REQUIRED")
    if any(panel["frame_ref"] != frame_ref for panel in panels.values()):
        raise GraphValidationError("DIFFERENT_PANEL_GROUPS")
    return frame_ref, extents(frame, start)


def midpoint_intake(graph, start_ref, end_ref, tables):
    """(intake, surrogate -> panel id, diagonal in metres) for the kernel, in drawing units.

    Surrogates are the panel's position in graph["panels"] as eight hex digits, so the
    kernel's handle-order tie break is graph order.
    """
    refs = (start_ref, end_ref)
    panels = single.find_panels(graph, refs, tables)
    frame_ref, (ex, ey) = _group_geometry(graph, panels, start_ref, refs)
    scale = graph["project"]["units"]["meters_per_unit"]
    diagonal = math.hypot(ex, ey)
    names, rows = {}, []
    for index, panel in _frame_views(graph, frame_ref, tables):
        name = format(index, "08X")
        names[name] = panel["id"]
        rows.append({"handle": name, "x": panel["centre"][0] / scale, "y": panel["centre"][1] / scale})
    surrogate = {panel_id: name for name, panel_id in names.items()}
    intake = {"panels": rows, "half_extents": [ex / 2 / scale, ey / 2 / scale], "diagonal": diagonal / scale}
    return intake, surrogate[start_ref], surrogate[end_ref], names, diagonal


def _complete_midpoint(graph, refs, start, end, tables):
    panels = single.find_panels(graph, refs, tables)
    _, (ex, ey) = _group_geometry(graph, panels, start, refs)
    diagonal = math.hypot(ex, ey)
    scale = graph["project"]["units"]["meters_per_unit"]
    interior = sorted(set(refs) - {start, end})
    ordered_refs = [*interior, start, end]
    points = [tuple(axis / scale for axis in panels[ref]["centre"][:2]) for ref in ordered_refs]
    limit = diagonal / scale * kernel.MID_ADJACENCY_DIAGONALS
    if not math.isfinite(limit) or limit <= 0 or any(
        not all(math.isfinite(axis) for axis in point) for point in points
    ):
        raise GraphValidationError("STRING_MIDPOINT_GEOMETRY_OUT_OF_RANGE")
    distances = [[math.dist(a, b) for b in points] for a in points]
    end_index = len(points) - 1

    @lru_cache(maxsize=None)
    def shortest_tail(current, unseen):
        if not unseen:
            hop = distances[current][end_index]
            return (hop, (end_index,)) if hop <= limit else None
        best = None
        for next_index, hop in enumerate(distances[current][:len(interior)]):
            bit = 1 << next_index
            if not unseen & bit or hop > limit:
                continue
            tail = shortest_tail(next_index, unseen ^ bit)
            if tail is not None:
                # Panel-reference order breaks equal-length ties independently of input order.
                candidate = (hop + tail[0], (next_index, *tail[1]))
                if best is None or candidate < best:
                    best = candidate
        return best

    start_index = end_index - 1
    tail = shortest_tail(start_index, (1 << len(interior)) - 1)
    if tail is None:
        raise GraphValidationError("MIDPOINT_NO_COMPLETE_PATH")
    path = (start_index, *tail[1])
    vertices = [[kernel._mid_round(axis) for axis in points[index]] for index in path]
    label_index = len(path) // 2
    fields = {"panels": [ordered_refs[index] for index in path], "vertices": vertices,
              "label_index": label_index, "label_text": kernel.MID_LABEL,
              "label_position": list(vertices[label_index]),
              "label_height": kernel._mid_round(diagonal / scale * kernel.MID_LABEL_HEIGHT_DIAGONALS),
              "on_string_layer": True}
    return fields, diagonal


def _new_string(graph, path, tag_index, label_height_m, tables):
    """The circuit LEAFSTRINGMID commits, on the private copy only, after every refusal ran;
    `tables` are the slot tables of the graph it was copied from."""
    panels = single.find_panels(graph, path, tables)
    tags = {string["circuit_tag"] for string in graph["strings"]}
    number = graph["settings"]["string_number"]
    if type(number) is float and number.is_integer():
        number = int(number)
    if type(number) is not int:
        raise GraphValidationError("STRING_NUMBER_INVALID")
    while f"S{number}" in tags:
        number += 1
    if number >= single.MAX_STRING_NUMBER:
        raise GraphValidationError("STRING_NUMBER_EXHAUSTED")
    graph["settings"]["string_number"] = number + 1
    points = [copy.deepcopy(panels[ref]["centre"]) for ref in path]
    length_m = sum(math.dist(a + [0] * (3 - len(a)), b + [0] * (3 - len(b)))
                   for a, b in zip(points, points[1:]))
    return {
        "id": new_id("string"), "kind": "string", "rev": graph["rev"],
        "validity": {"state": "valid", "reasons": []},
        "provenance": {"created_by": TOOL, "created_at": datetime.now(timezone.utc).isoformat(),
                       "last_writer": TOOL, "source_rev": graph["rev"],
                       "source_hash": graph["source_hash"],
                       "catalog_versions": copy.deepcopy(graph["catalog_versions"])},
        "extra": {
            "polarity": {"source": "derived",
                         "rule": "ordered-selection-first-negative-last-positive",
                         "negative_panel_ref": path[0], "positive_panel_ref": path[-1],
                         "source_rev": graph["rev"]},
            "length_provenance": {"source": "derived", "rule": "panel-centre-path",
                                  "point_units": "m", "length_units": "ft",
                                  "includes_home_runs": False},
            "midpoint": {"source": "derived", "rule": TAG_RULE, "tag_index": tag_index,
                         "tag_panel_ref": path[tag_index], "label_text": kernel.MID_LABEL,
                         "label_height_m": label_height_m, "source_rev": graph["rev"]},
        },
        "circuit_tag": f"S{number}", "circuit_kind": "String",
        "ordered_panel_refs": list(path), "module_count": len(path),
        "from_ref": path[0], "to_ref": path[-1], "tag_text_ref": None, "wire_gauge": "",
        "length_ft": length_m / single.METRES_PER_FOOT, "route": points,
        "inverter_ref": None,
    }


def add_midpoint_string(graph, request):
    """Create one midpoint circuit with inferred or explicit panel membership."""
    _bounded_json(request)
    if not _valid_request(request):
        raise GraphValidationError(INVALID)
    start_ref, end_ref = request["start_panel_ref"], request["end_panel_ref"]
    if start_ref == end_ref:
        raise GraphValidationError("MIDPOINT_ENDPOINTS_IDENTICAL")
    before = checked_graph(graph, request["expected_rev"])
    longest = single.max_string_length(before)
    refs = request.get(ASSIGNED_KEY)
    try:
        tables = single.slot_tables(before)
        if refs is None:
            intake, start, end, names, diagonal_m = midpoint_intake(before, start_ref, end_ref, tables)
            (_, fields), = kernel.string_midpoint_rows(intake, start, end)
            path = [names[name] for name in fields["panels"]]
        else:
            if len(refs) > longest:
                raise GraphValidationError("STRING_TOO_LONG")
            fields, diagonal_m = _complete_midpoint(before, refs, start_ref, end_ref, tables)
            path = fields["panels"]
    except kernel.BatchTwoError as exc:
        raise GraphValidationError(KERNEL_REFUSALS.get(str(exc), "STRING_MIDPOINT_MAPPING_FAILED")) from None
    except GraphValidationError:
        raise
    except (OverflowError, ArithmeticError, ValueError):
        raise GraphValidationError("STRING_MIDPOINT_GEOMETRY_OUT_OF_RANGE") from None
    if len(path) > longest:
        raise GraphValidationError("STRING_TOO_LONG")
    wired = {ref for string in before["strings"] for ref in string["ordered_panel_refs"]}
    if not wired.isdisjoint(path):
        raise GraphValidationError("PANEL_ALREADY_ASSIGNED")
    result = copy.deepcopy(before)
    label_height_m = diagonal_m * kernel.MID_LABEL_HEIGHT_DIAGONALS
    string = _new_string(result, path, fields["label_index"], label_height_m, tables)
    result["strings"].append(string)
    sync_assignments(result)
    path_refs = set(path)
    original_frames = {frame["id"]: frame for frame in before["frames"]}
    result["frames"] = [
        copy.deepcopy(original_frames[frame["id"]])
        if path_refs.isdisjoint(frame["panel_refs"]) else frame
        for frame in result["frames"]
    ]
    invalidate_dependents(before, result, [string["id"], *path], solved_ids={string["id"]})
    after = finish_mutation(before, result, TOOL)
    mid_string = dict(fields, panels=list(path))
    return {"graph": after, "string_ref": string["id"], "circuit_tag": string["circuit_tag"],
            "ordered_panel_refs": list(path), "mid_string": mid_string}


OPERATIONS = {"add-midpoint-string": add_midpoint_string}


def run(graph, params):
    _bounded_json(params)
    if (type(params) is not dict or type(params.get("operation")) is not str
            or params["operation"] not in OPERATIONS):
        raise GraphValidationError(INVALID)
    request = {key: value for key, value in params.items() if key != "operation"}
    return OPERATIONS[params["operation"]](graph, request)["graph"]
