"""Pure, bounded entity edits for the drawing write pipeline."""
from __future__ import annotations

from mutation_plan import _layer, _number, validate_mutations


def run(intake, params):
    if not isinstance(params, dict):
        raise ValueError("edit parameters must be an object")
    allowed = {"drawing_id", "added", "removed", "remove_layers", "moved", "set_layer",
               "set_color", "set_linetype", "set_lineweight"}
    if set(params) - allowed:
        raise ValueError("unknown edit parameter")
    for key in allowed - {"drawing_id"}:
        if key in params and not isinstance(params[key], list):
            raise ValueError(f"{key} must be a list")
    entities = [row for key in ("polylines", "lines", "circles", "arcs")
                for row in intake.get(key) or [] if isinstance(row, dict) and row.get("handle")]
    by_handle = {str(row["handle"]).upper(): row for row in entities}

    def selected(row, field):
        if not isinstance(row, dict):
            raise ValueError(f"{field} selector must be an object")
        handle = row.get("handle")
        layer = row.get("layer" if field == "moved" else "from_layer")
        if (handle is None) == (layer is None):
            raise ValueError(f"{field} needs exactly one handle or layer selector")
        if handle is not None and not isinstance(handle, str):
            raise ValueError("selector handle must be a string")
        if layer is not None and not isinstance(layer, str):
            raise ValueError("selector layer must be a string")
        matches = ([str(handle).upper()] if handle is not None and str(handle).upper() in by_handle
                   else [str(ent["handle"]).upper() for ent in entities if ent.get("layer") == layer]
                   if layer is not None else [])
        if not matches:
            raise ValueError(f"{field} selector matches no entities")
        return matches

    ops = {key: [] for key in ("added", "removed", "transforms", "set_layer",
                                "set_color", "set_linetype", "set_lineweight")}
    for index, row in enumerate(params.get("added") or []):
        if not isinstance(row, dict) or not isinstance(row.get("layer"), str):
            raise ValueError("added entity needs a layer")
        if set(row) - {"layer", "rect", "pts", "closed"} or ("rect" in row and ("pts" in row or "closed" in row)):
            raise ValueError("invalid added entity fields")
        layer = _layer(row["layer"])
        if "rect" in row:
            rect = row["rect"]
            if not isinstance(rect, dict) or set(rect) - {"x", "y", "width", "height", "z"}:
                raise ValueError("invalid rectangle")
            x = _number(rect.get("x"), "rect.x")
            y = _number(rect.get("y"), "rect.y")
            width = _number(rect.get("width"), "rect.width")
            height = _number(rect.get("height"), "rect.height")
            z = _number(rect.get("z", 0), "rect.z")
            if width <= 0 or height <= 0:
                raise ValueError("rectangle dimensions must be positive")
            pts = [[x, y, z], [x + width, y, z], [x + width, y + height, z], [x, y + height, z]]
            closed = True
        else:
            pts = row.get("pts")
            closed = row.get("closed", False)
        if not isinstance(pts, list):
            raise ValueError("added entity needs points")
        ops["added"].append({"handle": f"LEAFEDIT-{index}", "layer": layer,
                             "pts": pts, "closed": closed})
    for handle in params.get("removed") or []:
        if not isinstance(handle, str):
            raise ValueError("removed handle must be a string")
        key = str(handle).upper()
        if key not in by_handle:
            raise ValueError("removed handle matches no entity")
        ops["removed"].append(key)
    for layer in params.get("remove_layers") or []:
        if not isinstance(layer, str):
            raise ValueError("remove_layers entries must be strings")
        matches = [str(row["handle"]).upper() for row in entities if row.get("layer") == layer]
        if not matches:
            raise ValueError("remove_layers selector matches no entities")
        ops["removed"].extend(matches)
    for row in params.get("moved") or []:
        if not isinstance(row, dict) or set(row) - {"handle", "layer", "dx", "dy", "rotation_deg"}:
            raise ValueError("invalid moved operation")
        for handle in selected(row, "moved"):
            ops["transforms"].append({"handle": handle, "dx": row.get("dx"),
                                      "dy": row.get("dy"), "rotation_deg": row.get("rotation_deg", 0)})
    for row in params.get("set_layer") or []:
        if not isinstance(row, dict):
            raise ValueError("set_layer selector must be an object")
        if set(row) - {"handle", "from_layer", "layer"}:
            raise ValueError("invalid set_layer operation")
        layer = _layer(row.get("layer"))
        for handle in selected(row, "set_layer"):
            ops["set_layer"].append({"handle": handle, "layer": layer})
    for key in ("set_color", "set_linetype", "set_lineweight"):
        ops[key] = params.get(key) or []
    canonical = validate_mutations(intake, ops, allow_transforms=True,
                                   allow_xdata=False, reject_noop=True)
    handles = ops["removed"] + [row["handle"] for row in ops["transforms"] + ops["set_layer"]]
    return {"mutations": canonical, "counts": {key: len(value) for key, value in ops.items()}}, {
        "highlight_handles": sorted(set(handles))}
