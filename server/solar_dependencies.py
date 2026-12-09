"""Pure dependency calculations shared by the existing solar execution rails."""
from __future__ import annotations

try:
    from .solar_design_graph import GraphValidationError, _validate_graph_readonly, entities, validate_graph
except ImportError:
    from solar_design_graph import GraphValidationError, _validate_graph_readonly, entities, validate_graph


def _membership_changes_validated(before: dict, after: dict) -> dict:
    if before["project"]["id"] != after["project"]["id"]:
        raise GraphValidationError("PROJECT_ID_MISMATCH")
    old = {item["id"]: item for item in before["strings"]}
    new = {item["id"]: item for item in after["strings"]}
    changes = {}
    for entity_id in sorted(old.keys() | new.keys()):
        previous = old.get(entity_id)
        current = new.get(entity_id)
        previous_members = list(previous["ordered_panel_refs"]) if previous else []
        current_members = list(current["ordered_panel_refs"]) if current else []
        if previous is None or current is None or previous_members != current_members:
            changes[entity_id] = {
                "before": previous_members,
                "after": current_members,
                "before_count": len(previous_members),
                "after_count": len(current_members),
            }
    return changes


def membership_changes(before: dict, after: dict) -> dict:
    """Report both sides of a transfer, including ordered membership and counts."""
    before = _validate_graph_readonly(before)
    after = _validate_graph_readonly(after)
    return _membership_changes_validated(before, after)


def _dependency_index_validated(graph: dict) -> dict[str, set[str]]:
    index = {entity["id"]: set() for entity in entities(graph)}

    def edge(source, target):
        if source is not None and source != target:
            index.setdefault(source, set()).add(target)

    project_id = graph["project"]["id"]
    settings_id = graph["settings"]["id"]
    for entity in entities(graph):
        edge(project_id, entity["id"])
        if entity["kind"] not in ("project", "settings"):
            edge(settings_id, entity["id"])
    if any("ground_slots" in frame for frame in graph["frames"]):
        try:
            from . import solar_ground_graph_codec as codec
        except ImportError:
            import solar_ground_graph_codec as codec
        tables = codec.decode_graph_slots(graph)
    else:
        tables = {}
    for frame in graph["frames"]:
        edge(frame["electrical_zone_ref"], frame["id"])
        for panel_id in frame["panel_refs"]:
            edge(frame["id"], panel_id)
        table = tables.get(frame["id"])
        if table is not None:
            for panel_id in table.ids:
                index.setdefault(panel_id, set())
                edge(project_id, panel_id)
                edge(settings_id, panel_id)
                edge(frame["id"], panel_id)
    for zone in graph["electrical_zones"]:
        for panel_id in zone["panel_refs"]:
            edge(zone["id"], panel_id)
    for string in graph["strings"]:
        for panel_id in string["ordered_panel_refs"]:
            edge(panel_id, string["id"])
        if string["inverter_ref"] is not None:
            edge(string["id"], string["inverter_ref"])
        # A conductor snapped onto a trench (LEAFCABLETOTRAY) depends on that trench.
        edge(string.get("pathway_ref"), string["id"])
    for inverter in graph["inverters"]:
        # An L1 feeds its L2 the way a string feeds its inverter: the L2, and every route and
        # schedule naming it, depend on the L1. Strings already reach their L1 through
        # inverter_ref above. A W1 inverter has no l2_ref and adds no edge.
        if inverter.get("l2_ref") is not None:
            edge(inverter["id"], inverter["l2_ref"])
    for route in graph["routes"]:
        edge(route["from_ref"], route["id"])
        edge(route["to_ref"], route["id"])
        edge(route.get("pathway_ref"), route["id"])
    for schedule in graph["schedules"]:
        for source in schedule["source_refs"]:
            edge(source, schedule["id"])
    return index


def dependency_index(graph: dict) -> dict[str, set[str]]:
    """Map each source id to derived consumers; no persistence or execution."""
    return _dependency_index_validated(_validate_graph_readonly(graph))


def affected_entities(before: dict, after: dict, changed_ids: list[str]) -> list[str]:
    """Transitive affected ids using both graphs, so removed edges still count."""
    if type(changed_ids) is not list or len(changed_ids) > 100000 or any(type(item) is not str for item in changed_ids):
        raise GraphValidationError("INVALID_CHANGED_IDS")
    before = _validate_graph_readonly(before)
    after = _validate_graph_readonly(after)
    old = _dependency_index_validated(before)
    new = _dependency_index_validated(after)
    changed_memberships = _membership_changes_validated(before, after)
    if any(item not in old and item not in new for item in changed_ids):
        raise GraphValidationError("UNKNOWN_CHANGED_ID")
    affected = set(changed_ids) | set(changed_memberships)
    pending = list(affected)
    while pending:
        current = pending.pop()
        for dependent in old.get(current, set()) | new.get(current, set()):
            if dependent not in affected:
                affected.add(dependent)
                pending.append(dependent)
    return sorted(affected)
