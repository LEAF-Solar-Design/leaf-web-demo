"""STRINGREBUILD with ALL (BranchCmd.cs:18464-18557) over the W1 design graph, as a read.

The plugin re-reads each string polyline's vertices and re-associates every
vertex with the nearest panel centre, then prints "Rebuilt panel associations
for N string(s)". A Studio string carries no separate polyline: its route is
derived from its panel centres (rule panel-centre-path), so its ordered panel
refs ARE its association and the kernel leaves them standing. The tool reports
the count and flags gaps between saved consecutive panels with known footprints.
It never publishes a drawing version.

Position surrogates (upper-case hex 1..N, per string for panels) let the pure
kernel run without mistaking graph ids for CAD handles. Fails closed: the
request must be empty and the kernel's answer must be exactly the association
it was given. Linear in the total panel count.
"""
import math

import solar_rooftop_chain as chain
from solar_design_graph import GraphValidationError, _bounded_json
from solar_local_graph import _load_builtin

TOOL = "solar-string-rebuild"
MAX_REPORTED_GAPS = 1000
# Leave room for ordinary module spacing and row turns.
ADJACENT_PITCH_FACTOR = 1.5


def _projected_span(panel, frame, direction):
    # Ground conversion stores tracker row angles in radians, including expanded slots.
    panel_angle = panel["angle"] if "tracker" in frame else math.radians(panel["angle"])
    angle = direction - panel_angle
    return (frame["module_width_along_row"] * abs(math.cos(angle))
            + frame["module_height_across_row"] * abs(math.sin(angle)))


def _saved_gaps(graph):
    strings = graph["strings"]
    refs = {ref for string in strings if len(string["ordered_panel_refs"]) > 1
            for ref in string["ordered_panel_refs"]}
    if not refs:
        return 0, []
    single = _load_builtin("solar-string-add")
    panels = single.find_panels(graph, refs, single.slot_tables(graph))
    frames = {frame["id"]: frame for frame in graph["frames"]}
    footprints = {ref: (panel, frames[panel["frame_ref"]]) for ref, panel in panels.items()
                  if panel["frame_ref"] in frames}
    count, gaps = 0, []
    for string in strings:
        ordered = string["ordered_panel_refs"]
        for left_id, right_id in zip(ordered, ordered[1:]):
            if left_id not in footprints or right_id not in footprints:
                continue
            left, left_frame = footprints[left_id]
            right, right_frame = footprints[right_id]
            dx = right["centre"][0] - left["centre"][0]
            dy = right["centre"][1] - left["centre"][1]
            direction = math.atan2(dy, dx)
            adjacent_pitch = (_projected_span(left, left_frame, direction)
                              + _projected_span(right, right_frame, direction)) / 2
            if math.hypot(dx, dy) <= ADJACENT_PITCH_FACTOR * adjacent_pitch:
                continue
            count += 1
            if len(gaps) < MAX_REPORTED_GAPS:
                gaps.append({"string_ref": string["id"], "before_panel_ref": left_id,
                             "after_panel_ref": right_id})
    return count, gaps


def run(graph, params):
    _bounded_json(params)
    if type(params) is not dict or params:
        raise GraphValidationError("INVALID_STRING_REBUILD_REQUEST")
    sent = [{"handle": format(i + 1, "X"),
             "panels": [format(j + 1, "X") for j in range(len(s["ordered_panel_refs"]))],
             "label": {}} for i, s in enumerate(graph["strings"])]
    try:
        rebuilt, count = chain.string_rebuild(sent)
    except chain.RooftopBoundsError:
        raise GraphValidationError("STRING_EDIT_BOUNDS_EXCEEDED") from None
    except chain.RooftopInputError:
        raise GraphValidationError("STRING_EDIT_MAPPING_FAILED") from None
    if type(count) is not int or count != len(sent) or rebuilt != sent:
        raise GraphValidationError("STRING_EDIT_MAPPING_FAILED")
    output = {"status": "rebuilt", "rebuilt_strings": count,
              "message": f"Rebuilt panel associations for {count} string(s)"}
    gap_count, gaps = _saved_gaps(graph)
    if gaps:
        output.update(gap_count=gap_count, gaps=gaps)
        output["message"] += f". Found {gap_count} gap(s) between consecutive panels."
        if gap_count > len(gaps):
            output["message"] += f" Showing the first {len(gaps)}."
    return output
