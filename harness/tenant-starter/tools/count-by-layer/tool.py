"""Self-contained Count by Layer implementation for provisioned tenant repos."""

import unicodedata


def run(intake, params):
    params = params or {}
    layer = params.get("layer")
    census = intake.get("model_entity_counts")
    if census is not None:
        counts = census.copy()
    else:
        counts = {}
        for key in ("polylines", "inserts", "faces3d"):
            for ent in intake.get(key) or []:
                if ent.get("space") == "paper":
                    continue
                entity_layer = ent.get("layer", "0")
                counts[entity_layer] = counts.get(entity_layer, 0) + 1
    if layer:
        layers = intake.get("layers") or []
        if layer not in counts and not any(
                layer == (row.get("name") if isinstance(row, dict) else row)
                for row in layers):
            name = "".join(c for c in layer if not unicodedata.category(c).startswith("C"))[:200]
            return {
                "ok": False,
                "tool": "count-by-layer",
                "version": "1.0.0",
                "result": None,
                "overlay": None,
                "timing_ms": 0,
                "cost": None,
                "error": {
                    "error_code": "BAD_PARAMS",
                    "message": f'Layer "{name}" is not in this drawing.',
                    "retryable": False,
                    "retry_class": "after_action",
                    "actor": "user",
                    "next_action": "Choose a layer from the drawing's layer list.",
                    "reason_code": "LAYER_NOT_FOUND",
                },
                "degraded_mode": False,
            }
        counts = {layer: counts.get(layer, 0)}
    return ({"counts": counts, "total": sum(counts.values())}, None)
