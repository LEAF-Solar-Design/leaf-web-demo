"""Built-in: string-panels. The file IS the tool (CONTRACT section 2).

Serpentine DC string routing over the intake's closed "Panels"-layer polylines:

  1. compute each panel's centroid (WORLD coordinates — the same space as the
     intake polylines). Drawing units come from, in order: the caller's
     ``meters_per_unit``; the Solar design graph embedded in this version's
     intake (``project.units.meters_per_unit``); inches. Off inches, a COPY of
     the geometry is scaled to inches for every distance rule below and the
     returned points are scaled back),
  2. cluster panels into BANKS (roof sections): union-find over centroid pairs
     on the same supporting plane within ``cluster_radius_factor`` x the median
     same-plane nearest-neighbor distance,
  3. per bank, estimate the row orientation from the panels' longest polyline
     edges (rotated banks band along their own rows, not the world axes),
     rotate into the bank frame, band centroids into rows by frame-y
     (tolerance = half the median rotated bbox height), and order panels
     serpentine (row 0 left->right, row 1 right->left, ...),
  4. end a continuous run before a step longer than 1.5 median module long
     edges, then balance each run into the fewest strings of at most
     ``max_modules_per_string``, where that limit comes from the NEC 690.7
     cold-temperature Voc check:

         worst_voc_per_module = voc * (1 + temp_coeff_pct_per_c/100
                                          * (design_min_temp_c - 25))
         max_modules_per_string = floor(max_system_voltage / worst_voc_per_module)

For the default plan, ``gap_count`` and ``gaps`` identify geometric breaks
within a bank, using the resulting string IDs and the two bordering panels.
Panel centres use drawing units. Handles are included when present in the intake.
An explicit-bound refusal can include the nearest pair across disconnected
components when the bank's total panel count would otherwise fit the bounds.

ALL electrical inputs are explicit params with defaults. The defaults model the
"Q.Peak DUO XL-G11.7 / 425" module and are MARKETING-DEMO defaults authored from
public Q.Peak 425-class datasheet values (Voc ~48.5 V, temp coefficient of Voc
~ -0.27 %/degC, -25 degC design minimum, 1000 V max system voltage — the
commercial-rooftop limit, operator-selected 2026-07-20); not engineering
advice, not a stamped design.

Deterministic: identical intake + params -> byte-identical (result, overlay).
No randomness, no timestamps, no environment reads in the solve body.
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Dict, List, NamedTuple, Tuple

# MARKETING-DEMO defaults (Q.Peak DUO XL-G11.7 / 425 class, public datasheet
# ballpark) — pending operator blessing. Every value is overridable per-run.
DEFAULTS: Dict[str, Any] = {
    "module_model": "Q.Peak DUO XL-G11.7 / 425",
    "voc": 48.5,                     # volts, STC open-circuit voltage
    "temp_coeff_pct_per_c": -0.27,   # %/degC, Voc temperature coefficient
    "design_min_temp_c": -25.0,      # degC, design minimum ambient
    "max_system_voltage": 1000.0,    # volts (NEC 690.7 commercial-rooftop ceiling)
    "panel_layer": "Panels",         # intake layer carrying the panel outlines
    "cluster_radius_factor": 3.0,    # bank clustering: panels within this
                                     # multiple of the median nearest-neighbor
                                     # distance belong to the same roof section
}

INCHES_PER_FOOT = 12.0
MAX_STEP_MODULE_LENGTHS = 1.5
MAX_REPORTED_GAPS = 1000
METERS_PER_INCH = 0.0254
MAX_METERS_PER_UNIT = 1000.0
SCALE_INVALID = "meters_per_unit must be a finite number greater than 0 and at most 1000"
GRAPH_SCALE_INVALID = ("the drawing's Solar design does not declare a usable meters_per_unit; "
                       "pass meters_per_unit")
SCALE_OVERFLOW = "drawing coordinates are not finite at this meters_per_unit"


def _scale(value, refusal):
    """Inches per drawing unit for one meters_per_unit value; fails closed, never coerces."""
    if type(value) not in (int, float) or not 0 < value <= MAX_METERS_PER_UNIT:
        raise ValueError(refusal)
    return value / METERS_PER_INCH


def _inches_per_unit(intake, params):
    """Inches per drawing unit: the caller's meters_per_unit, else the embedded design's, else 1.0.

    An absent or null parameter is "not given". A boolean, a string, zero, a negative, NaN, an
    infinity or a value over the maximum is refused, from either source. With neither source the
    result is exactly 1.0, so an inch drawing keeps its arithmetic."""
    given = (params or {}).get("meters_per_unit")
    if given is not None:
        return _scale(given, SCALE_INVALID)
    graph = intake.get("solar_design_graph") if type(intake) is dict else None
    if graph is None:
        return 1.0
    try:
        declared = graph["project"]["units"]["meters_per_unit"]
    except (KeyError, TypeError, IndexError):
        raise ValueError(GRAPH_SCALE_INVALID) from None
    return _scale(declared, GRAPH_SCALE_INVALID)


def _in_inches(panel, k):
    """A copy of one panel polyline with every coordinate in inches; the caller's intake is untouched."""
    pts = [[c * k for c in pt] for pt in panel["pts"]]
    if not all(math.isfinite(c) for pt in pts for c in pt):
        raise ValueError(SCALE_OVERFLOW)
    return dict(panel, pts=pts)


class InputValidationError(ValueError):
    def __init__(self, message: str, next_action: str):
        super().__init__(message)
        self.next_action = next_action


def nec_max_modules(voc: float, temp_coeff_pct_per_c: float,
                    design_min_temp_c: float, max_system_voltage: float
                    ) -> Tuple[int, float]:
    """NEC 690.7 cold-temp string sizing.

    Returns (max_modules_per_string, worst_voc_per_module). The worst-case
    per-module Voc is the STC Voc corrected to the design minimum temperature.
    """
    worst_voc = float(voc) * (
        1.0 + float(temp_coeff_pct_per_c) / 100.0 * (float(design_min_temp_c) - 25.0)
    )
    if worst_voc <= 0:
        raise InputValidationError(
            f"NEC 690.7 check degenerate: worst-case Voc {worst_voc:.3f} V is zero or below "
            "(check voc / temp_coeff_pct_per_c / design_min_temp_c)",
            "Correct the module voltage or temperature inputs using the module data sheet.")
    max_modules = int(math.floor(float(max_system_voltage) / worst_voc))
    if max_modules < 1:
        raise InputValidationError(
            f"NEC 690.7 check yields 0 modules per string (worst-case Voc "
            f"{worst_voc:.2f} V exceeds max system voltage {max_system_voltage} V)",
            "Select a module whose cold open-circuit voltage fits the system limit.")
    return max_modules, worst_voc


def _centroid(panel: Dict[str, Any]) -> Tuple[float, float]:
    pts = panel.get("pts") or []
    xs = [pt[0] for pt in pts]
    ys = [pt[1] for pt in pts]
    return (sum(xs) / len(xs), sum(ys) / len(ys))


def _longest_edge_angle(panel: Dict[str, Any]) -> float:
    """Direction of the panel's longest polyline edge, folded into [0, pi) —
    rows run along the module edges, whatever the bank's rotation."""
    pts = panel.get("pts") or []
    best_len, best_ang = 0.0, 0.0
    n = len(pts)
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        if length > best_len:
            best_len, best_ang = length, math.atan2(b[1] - a[1], b[0] - a[0])
    return best_ang % math.pi


_GRID_CELL = 200.0  # inches; nearest-neighbor search window (>> module pitch)
_FACE_HEIGHT_TOLERANCE = 1 / 16  # inch; allows intake rounding and local extrapolation
_FACE_SLOPE_TOLERANCE = 0.001  # rise per run


class _PanelPlane(NamedTuple):
    z: float  # elevation at the panel centroid
    slope_x: float
    slope_y: float


def _panel_plane(panel: Dict[str, Any]) -> _PanelPlane | None:
    """Find the support plane from the largest projected triangle in the outline fan."""
    points = panel["pts"]
    if all(len(point) == 2 for point in points):
        return _PanelPlane(0.0, 0.0, 0.0)
    if any(len(point) < 3 or not math.isfinite(point[2]) for point in points):
        return None
    x, y, z = points[0][:3]
    # Horizontal outlines need no projected area calculation, which can underflow
    # for very small but supported drawing-unit scales.
    if all(point[2] == z for point in points):
        return _PanelPlane(z, 0.0, 0.0)
    offsets = [(p[0] - x, p[1] - y, p[2] - z) for p in points[1:]]
    area, slope_x, slope_y = 0.0, 0.0, 0.0
    for (ax, ay, az), (bx, by, bz) in zip(offsets, offsets[1:]):
        determinant = ax * by - ay * bx
        if abs(determinant) > area:
            area = abs(determinant)
            slope_x = (az * by - ay * bz) / determinant
            slope_y = (ax * bz - az * bx) / determinant
    if not area or not math.isfinite(area):
        return None
    if not all(abs(dz - slope_x * dx - slope_y * dy) <= _FACE_HEIGHT_TOLERANCE
               for dx, dy, dz in offsets):
        return None
    return _PanelPlane(z + sum(dz / len(points) for _, _, dz in offsets), slope_x, slope_y)


def _same_panel_plane(a: _PanelPlane | None, b: _PanelPlane | None,
                      dx: float, dy: float) -> bool:
    if a is None or b is None:
        return False
    dz = b.z - a.z
    return (abs(a.slope_x - b.slope_x) <= _FACE_SLOPE_TOLERANCE
            and abs(a.slope_y - b.slope_y) <= _FACE_SLOPE_TOLERANCE
            and abs(dz - a.slope_x * dx - a.slope_y * dy) <= _FACE_HEIGHT_TOLERANCE
            and abs(dz - b.slope_x * dx - b.slope_y * dy) <= _FACE_HEIGHT_TOLERANCE)


def _cluster_banks(cents: List[Tuple[float, float]], radius_factor: float,
                   planes: List[_PanelPlane | None] | None = None
                   ) -> List[List[int]]:
    """Union-find over centroid pairs within radius_factor x the median
    nearest-neighbor distance. Returns banks as index lists, deterministically
    ordered by (min y, min x) of their members."""
    grid: Dict[Tuple[int, int], List[int]] = {}
    for i, c in enumerate(cents):
        grid.setdefault((int(c[0] // _GRID_CELL), int(c[1] // _GRID_CELL)), []).append(i)

    def neighbors(i: int, radius: float) -> List[int]:
        cx, cy = cents[i]
        out: List[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((int(cx // _GRID_CELL) + dx,
                                   int(cy // _GRID_CELL) + dy), []):
                    if j == i:
                        continue
                    step_x, step_y = cents[j][0] - cx, cents[j][1] - cy
                    if (math.hypot(step_x, step_y) <= radius
                            and (planes is None or _same_panel_plane(planes[i], planes[j], step_x, step_y))):
                        out.append(j)
        return out

    nn = [
        min((math.hypot(cents[j][0] - cents[i][0], cents[j][1] - cents[i][1])
             for j in neighbors(i, _GRID_CELL)), default=float("inf"))
        for i in range(len(cents))
    ]
    finite = [d for d in nn if math.isfinite(d)]
    if not finite:  # every panel isolated — each is its own bank
        return [[i] for i in range(len(cents))]
    radius = statistics.median(finite) * radius_factor

    parent = list(range(len(cents)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(cents)):
        for j in neighbors(i, radius):
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[ri] = rj

    groups: Dict[int, List[int]] = {}
    for i in range(len(cents)):
        groups.setdefault(find(i), []).append(i)
    banks = list(groups.values())
    banks.sort(key=lambda idxs: (min(cents[i][1] for i in idxs),
                                 min(cents[i][0] for i in idxs)))
    return banks


def _bank_serpentine(panels: List[Dict[str, Any]], idxs: List[int],
                     cents: List[Tuple[float, float]]) -> List[int]:
    """Serpentine panel order within one bank, in the bank's own frame:
    rotate by the dominant longest-edge angle (1-degree histogram peak, mean of
    members within +-2 degrees), band rows by frame-y (tol = half the median
    rotated bbox height), even rows left->right, odd rows right->left."""
    angles = [_longest_edge_angle(panels[i]) for i in idxs]
    bins: Dict[int, int] = {}
    for a in angles:
        bins[int(a * 180.0 / math.pi)] = bins.get(int(a * 180.0 / math.pi), 0) + 1
    peak = min((d for d, n in bins.items() if n == max(bins.values())))
    sel = [a for a in angles if abs(a * 180.0 / math.pi - peak) <= 2.0]
    theta = statistics.mean(sel) if sel else 0.0
    ca, sa = math.cos(-theta), math.sin(-theta)

    def rot(pt: Tuple[float, float]) -> Tuple[float, float]:
        return (pt[0] * ca - pt[1] * sa, pt[0] * sa + pt[1] * ca)

    frame = []  # (frame_x, frame_y, rotated bbox height, panel index)
    for i in idxs:
        fx, fy = rot(cents[i])
        rys = [rot((pt[0], pt[1]))[1] for pt in panels[i]["pts"]]
        frame.append((fx, fy, max(rys) - min(rys), i))

    tol = statistics.median(f[2] for f in frame) * 0.5
    rows: List[List[Tuple[float, float, float, int]]] = []
    for f in sorted(frame, key=lambda f: (f[1], f[0])):
        if rows and (f[1] - rows[-1][0][1]) <= tol:
            rows[-1].append(f)
        else:
            rows.append([f])

    ordered: List[int] = []
    for r, row in enumerate(rows):
        row = sorted(row, key=lambda f: (f[0], f[1]))
        ordered.extend(f[3] for f in (row if r % 2 == 0 else row[::-1]))
    return ordered


def _balanced_chunks(ordered, max_modules):
    """Use the fewest strings, with sizes differing by at most one module."""
    string_count = (len(ordered) + max_modules - 1) // max_modules
    size, larger_strings = divmod(len(ordered), string_count)
    offset = 0
    for index in range(string_count):
        length = size + (index < larger_strings)
        yield ordered[offset:offset + length]
        offset += length


def _continuous_chunks(ordered, cents, max_modules, max_step):
    """Balance each continuous bank walk without connecting across a gap."""
    run = []
    for index in ordered:
        if run and math.dist(cents[run[-1]], cents[index]) > max_step:
            yield from _balanced_chunks(run, max_modules)
            run = []
        run.append(index)
    if run:
        yield from _balanced_chunks(run, max_modules)


def run(intake: Dict[str, Any], params: Dict[str, Any]):
    scale = _inches_per_unit(intake, params)
    p = dict(DEFAULTS)
    p.update({k: v for k, v in (params or {}).items() if v is not None})

    layer = str(p["panel_layer"])
    panels = [
        pl for pl in (intake or {}).get("polylines", [])
        if pl.get("layer") == layer and pl.get("closed") and pl.get("pts")
    ]
    if not panels:
        raise InputValidationError(f"no closed polylines found on layer {layer!r}",
                                   "Set panel_layer to the layer containing closed panel outlines.")
    if scale != 1.0:
        panels = [_in_inches(pl, scale) for pl in panels]

    try:
        max_modules, worst_voc_per_module = nec_max_modules(
            p["voc"], p["temp_coeff_pct_per_c"], p["design_min_temp_c"],
            p["max_system_voltage"])
    except InputValidationError as exc:
        raise InputValidationError(f"Layer {layer!r}: {exc}", exc.next_action) from exc

    cents = [_centroid(pl) for pl in panels]
    planes = [_panel_plane(pl) for pl in panels]
    banks = _cluster_banks(cents, float(p["cluster_radius_factor"]), planes)

    def describe_panel(index):
        centre = [coordinate / scale for coordinate in cents[index]]
        if not all(math.isfinite(coordinate) for coordinate in centre):
            raise ValueError(SCALE_OVERFLOW)
        panel = {"centre": centre}
        handle = panels[index].get("handle")
        if isinstance(handle, str) and handle:
            panel["handle"] = handle
        return panel

    constrained = any(key in (params or {}) for key in
                      ("min_modules_per_string", "max_modules_per_string"))
    minimum = 1
    effective_maximum = max_modules
    if constrained:
        minimum = params.get("min_modules_per_string", 1)
        requested_maximum = params.get("max_modules_per_string", max_modules)
        if (type(minimum) is not int or minimum < 1
                or type(requested_maximum) is not int or requested_maximum < 1
                or ("max_modules_per_string" in params and requested_maximum < minimum)):
            raise InputValidationError(
                f"Layer {layer!r}: string module bounds must be positive integers, and the minimum must not exceed the maximum.",
                "Set min_modules_per_string and max_modules_per_string to an ordered positive range.")
        effective_maximum = min(max_modules, requested_maximum)

    plans = []
    gaps = []
    gap_count = 0
    planning = None
    remaining_budget = None
    if constrained:
        from solar_string_partition import DEFAULT_STATE_BUDGET, plan_partition
        remaining_budget = DEFAULT_STATE_BUDGET
        planning = {"status": "complete", "reason": "validated_partition",
                    "minimum_modules": minimum, "maximum_modules": effective_maximum,
                    "searched_states": 0, "witness": None}
        if minimum > effective_maximum:
            planning.update(status="infeasible", reason="electrical_capacity",
                            witness={"requested_minimum": minimum,
                                     "electrical_maximum": max_modules})

    for idxs in banks:
        ordered = _bank_serpentine(panels, idxs, cents)
        module_length = statistics.median(
            max(math.dist(a[:2], b[:2]) for a, b in zip(
                panels[i]["pts"], panels[i]["pts"][1:] + panels[i]["pts"][:1]))
            for i in idxs)
        max_step = MAX_STEP_MODULE_LENGTHS * module_length
        if constrained:
            if planning["status"] != "complete":
                break
            outcome = plan_partition(ordered, cents, minimum, effective_maximum,
                                     max_step, state_budget=remaining_budget)
            remaining_budget -= outcome["searched_states"]
            planning["searched_states"] += outcome["searched_states"]
            planning.update({key: outcome[key] for key in ("status", "reason", "witness")})
            if outcome["status"] != "complete":
                witness = planning["witness"]
                if "nearest_disconnected_pair" in witness:
                    witness["nearest_disconnected_pair"] = [
                        describe_panel(index) for index in witness["nearest_disconnected_pair"]]
                plans = []
                break
            plans.extend(outcome["paths"])
        else:
            previous_panel = None
            for chunk in _continuous_chunks(ordered, cents, max_modules, max_step):
                if (previous_panel is not None
                        and math.dist(cents[previous_panel], cents[chunk[0]]) > max_step):
                    gap_count += 1
                    if len(gaps) < MAX_REPORTED_GAPS:
                        gaps.append((len(plans) - 1, previous_panel, chunk[0]))
                plans.append(chunk)
                previous_panel = chunk[-1]

    strings: List[Dict[str, Any]] = []
    lengths_ft: List[float] = []
    for indices in plans:
        chunk = [cents[i] for i in indices]
        pts = [[round(c[0], 3), round(c[1], 3)] for c in chunk]
        if scale != 1.0:
            # Back to drawing units; never rounded again, so the inch grid is what is kept.
            pts = [[x / scale, y / scale] for x, y in pts]
        length_units = sum(
            math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(chunk, chunk[1:]))
        # Unit conversion can perturb exact half-tenths by a few ulps.
        length_ft = round(round(length_units / INCHES_PER_FOOT, 9), 1)
        if scale != 1.0 and not (math.isfinite(length_ft)
                             and all(math.isfinite(c) for pt in pts for c in pt)):
            raise ValueError(SCALE_OVERFLOW)
        lengths_ft.append(length_ft)
        strings.append({
            "id": f"S{len(strings) + 1:03d}",
            "modules": len(chunk),
            "pts": pts,      # WORLD coordinates (same space as intake polylines)
            "length_ft": length_ft,
        })

    biggest = max((s["modules"] for s in strings), default=0)
    worst_string_voc = round(biggest * worst_voc_per_module, 2)

    # Worst run delta: max deviation from the mean wire length, over FULL
    # strings (modules == max_modules) — partial remainder strings are shorter
    # by construction and would only measure the chunking, not the routing.
    # Falls back to all strings when fewer than two are full; the basis is
    # always named in the stats so the number can't be misread.
    full_lengths = [s["length_ft"] for s in strings if s["modules"] == max_modules]
    basis_lengths, basis = ((full_lengths, "full-strings") if len(full_lengths) >= 2
                            else (lengths_ft, "all-strings"))
    mean_ft = sum(basis_lengths) / len(basis_lengths) if basis_lengths else 0.0
    worst_run_delta_pct = (
        round(max(abs(l - mean_ft) for l in basis_lengths) / mean_ft * 100.0, 2)
        if mean_ft > 0 else 0.0)

    result = {
        "module": {
            "model": p["module_model"],
            "voc": float(p["voc"]),
            "temp_coeff_pct_per_c": float(p["temp_coeff_pct_per_c"]),
            "design_min_temp_c": float(p["design_min_temp_c"]),
            "max_system_voltage": float(p["max_system_voltage"]),
        },
        "electrical": {
            "code_check": "NEC 690.7",
            "max_modules_per_string": max_modules,
            "worst_string_voc": worst_string_voc,
            "pass": worst_string_voc <= float(p["max_system_voltage"]),
        },
        "strings": strings,
        "stats": {
            "panel_count": len(panels),
            "bank_count": len(banks),
            "string_count": len(strings),
            "full_string_count": len(full_lengths),
            "modules_stringed": sum(s["modules"] for s in strings),
            "worst_run_delta_pct": worst_run_delta_pct,
            "worst_run_delta_basis": basis,
            "total_wire_ft": round(sum(lengths_ft), 1),
        },
    }
    if gap_count:
        result["gap_count"] = gap_count
        result["gaps"] = [{
            "before_string_id": strings[offset]["id"],
            "after_string_id": strings[offset + 1]["id"],
            "before_panel": describe_panel(before),
            "after_panel": describe_panel(after),
        } for offset, before, after in gaps]
    if constrained:
        result["planning"] = planning
        if planning["status"] != "complete":
            result["electrical"].update(worst_string_voc=None, **{"pass": None})
    overlay = {
        "kind": "polylines",
        "layer": "StringRuns",
        "items": [{"id": s["id"], "pts": s["pts"]} for s in strings],
    }
    return result, overlay
