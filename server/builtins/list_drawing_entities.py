"""Read-only bounded entity inventory for handle-directed edits."""
from __future__ import annotations

from drawing_profile import model_rows


def run(intake, params):
    params = params or {}
    if not isinstance(params, dict) or set(params) - {"layer", "limit"}:
        raise ValueError("invalid inventory parameters")
    limit = params.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    layer = params.get("layer")
    if layer is not None and not isinstance(layer, str):
        raise ValueError("layer must be a string")
    rows = []
    kinds = {"polylines": "LWPOLYLINE", "lines": "LINE", "circles": "CIRCLE", "arcs": "ARC"}
    for key, entity in model_rows(intake):
        if key in kinds:
            kind = kinds[key]
            if not isinstance(entity, dict) or not entity.get("handle") or (layer is not None and entity.get("layer") != layer):
                continue
            pts = entity.get("pts") or []
            if pts:
                xs, ys = [float(p[0]) for p in pts], [float(p[1]) for p in pts]
                bbox = [min(xs), min(ys), max(xs), max(ys)]
            elif entity.get("c") and entity.get("r"):
                x, y = entity["c"][:2]
                r = entity["r"]
                bbox = [x-r, y-r, x+r, y+r]
            else:
                bbox = None
            rows.append({"handle": str(entity["handle"]), "kind": kind,
                         "layer": entity.get("layer", "0"), "bbox": bbox,
                         **({"closed": bool(entity.get("closed")), "pts_count": len(pts)} if pts else {})})
    return {"entities": rows[:limit], "total": len(rows), "truncated": len(rows) > limit}, None
