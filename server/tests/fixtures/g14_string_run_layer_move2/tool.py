import math

OVER_LAYER = "STRING-RUN-OVER-88FT"
UNDER_LAYER = "STRING-RUN-UNDER-88FT"

# INSUNITS code -> inches per drawing unit
_INCHES_PER_UNIT = {
    1: 1.0,
    2: 12.0,
    4: 1.0 / 25.4,
    5: 1.0 / 2.54,
    6: 1.0 / 0.0254,
}


def _seg_len(p, q, bulge):
    chord = math.hypot(q[0] - p[0], q[1] - p[1])
    if not bulge or chord == 0.0:
        return chord
    theta = 4.0 * math.atan(abs(bulge))
    s = math.sin(theta / 2.0)
    if s == 0.0:
        return chord
    return chord * theta / (2.0 * s)


def _poly_length(pl):
    pts = pl.get("pts") or []
    n = len(pts)
    if n < 2:
        return 0.0
    bulges = pl.get("bulges")
    if not isinstance(bulges, list):
        bulges = None

    def bulge_at(i):
        if bulges is not None and i < len(bulges):
            try:
                return float(bulges[i] or 0.0)
            except (TypeError, ValueError):
                return 0.0
        pt = pts[i]
        if len(pt) > 3:
            try:
                return float(pt[3] or 0.0)
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    total = 0.0
    for i in range(n - 1):
        total += _seg_len(pts[i], pts[i + 1], bulge_at(i))
    if pl.get("closed"):
        total += _seg_len(pts[n - 1], pts[0], bulge_at(n - 1))
    return total


def run(intake, params):
    params = params or {}
    insunits = params.get("insunits", 1)
    if insunits is None:
        insunits = 1
    threshold = params.get("threshold_ft", 88)
    if threshold is None:
        threshold = 88
    threshold = float(threshold)
    inches_per_unit = _INCHES_PER_UNIT.get(int(insunits), 1.0)

    polys = [p for p in (intake.get("polylines") or []) if p.get("layer") == "String"]
    polys.sort(key=lambda p: str(p.get("handle", "")))

    edits = []
    over = 0
    under = 0
    for pl in polys:
        handle = pl.get("handle")
        if not handle:
            continue
        length_ft = _poly_length(pl) * inches_per_unit / 12.0
        if length_ft > threshold:
            layer = OVER_LAYER
            over += 1
        else:
            layer = UNDER_LAYER
            under += 1
        edits.append({"handle": str(handle), "layer": layer})

    result = {
        "over_count": over,
        "under_count": under,
        "edits": edits,
    }
    return (result, None)
