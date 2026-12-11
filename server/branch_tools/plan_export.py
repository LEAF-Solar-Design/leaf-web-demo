"""Closed AutoCAD mutation plan grammar and emulator delta conversion."""
from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MAX_PLAN_LINES = 5_000
MAX_PLAN_LINE_CHARS = 2_000
MAX_PLAN_BYTES = 1_048_576
MAX_COORDINATE = 1_000_000_000.0
V2_OPS = frozenset({"ADD", "ADDOPEN", "ADDLINE", "ADDCIRCLE", "ADDARC", "REMOVE", "TRANSFORM", "RELAYER", "SETPOINTS", "SETCIRCLE", "SETARC"})
V3_OPS = frozenset({"ADDINSERT", "ADDDIMLINEAR", "ADDDIMALIGNED"})
ADD_OPS = frozenset({"ADD", "ADDOPEN", "ADDLINE", "ADDCIRCLE", "ADDARC", "ADDINSERT", "ADDDIMLINEAR", "ADDDIMALIGNED"})
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")
_HANDLE = re.compile(r"[0-9A-Fa-f]{1,16}\Z")
_LAYER = re.compile(r"[A-Za-z0-9_.\-$ ]+\Z")
_BASE = re.compile(r"[0-9A-Fa-f]{64}\Z")


@dataclass(frozen=True)
class PlanDocument:
    contract: int
    lines: tuple[str, ...]
    plan_bytes: bytes
    plan_sha256: str
    expected_added: int
    expected_removed: int


def _number(value: str) -> float:
    if len(value) > 32 or not _NUMBER.fullmatch(value):
        raise ValueError("invalid number")
    number = float(value)
    if not math.isfinite(number) or abs(number) > MAX_COORDINATE:
        raise ValueError("number outside supported range")
    return number


def _point(value: str, dimensions: int) -> tuple[float, ...]:
    parts = value.split(",")
    if len(parts) != dimensions:
        raise ValueError("invalid point")
    return tuple(_number(part) for part in parts)


def _points(value: str, minimum: int) -> None:
    parts = value.split(";")
    if len(parts) < minimum:
        raise ValueError("too few points")
    for part in parts:
        _point(part, 2)


def _name(value: str, limit: int) -> None:
    if not 0 < len(value) <= limit or not _LAYER.fullmatch(value):
        raise ValueError("invalid layer or style")


def _handle(value: str) -> None:
    if not _HANDLE.fullmatch(value):
        raise ValueError("invalid handle")


def validate_plan_lines(plan_lines: Sequence[str]) -> tuple[list[str], int, int, int]:
    if not isinstance(plan_lines, Sequence) or isinstance(plan_lines, (str, bytes)) or not 0 < len(plan_lines) <= MAX_PLAN_LINES:
        raise ValueError("invalid plan line count")
    contract = 2
    added = removed = 0
    lines = []
    for line in plan_lines:
        if not isinstance(line, str) or len(line) > MAX_PLAN_LINE_CHARS or any(c in line for c in "\r\n\x00"):
            raise ValueError("invalid plan line")
        fields = line.split("|")
        op = fields[0]
        if op not in V2_OPS | V3_OPS:
            raise ValueError("unknown plan operation")
        if op in V3_OPS:
            contract = 3
        if op in ADD_OPS:
            added += 1
        if op == "REMOVE":
            removed += 1
        expected = {"ADD": 5, "ADDOPEN": 5, "ADDLINE": 4, "ADDCIRCLE": 4, "ADDARC": 6,
                    "REMOVE": 2, "TRANSFORM": 5, "RELAYER": 3, "SETPOINTS": 6,
                    "SETCIRCLE": 4, "SETARC": 6, "ADDINSERT": 6,
                    "ADDDIMLINEAR": 7, "ADDDIMALIGNED": 6}[op]
        if len(fields) != expected:
            raise ValueError("wrong plan field count")
        if op in ADD_OPS:
            _name(fields[1], 255 if op in V3_OPS else 64)
        else:
            _handle(fields[1])
        if op in {"ADD", "ADDOPEN", "TRANSFORM"}:
            if not any(abs(n) > 0 for n in _point(fields[2], 3)):
                raise ValueError("zero normal vector")
            _number(fields[3]); _points(fields[4], 2 if op == "ADDOPEN" else 3)
        elif op == "ADDLINE":
            a, b = _point(fields[2], 3), _point(fields[3], 3)
            if math.dist(a, b) <= 1e-9:
                raise ValueError("equal line endpoints")
        elif op in {"ADDCIRCLE", "SETCIRCLE", "ADDARC", "SETARC"}:
            _point(fields[2], 3)
            if _number(fields[3]) <= 0:
                raise ValueError("non-positive radius")
            if op in {"ADDARC", "SETARC"} and abs(_number(fields[4]) - _number(fields[5])) <= 1e-9:
                raise ValueError("equal arc angles")
        elif op == "RELAYER":
            _name(fields[2], 64)
        elif op == "SETPOINTS":
            if fields[2] not in {"0", "1"} or not any(abs(n) > 0 for n in _point(fields[3], 3)):
                raise ValueError("invalid points flag or normal")
            _number(fields[4]); _points(fields[5], 3 if fields[2] == "1" else 2)
        elif op == "ADDINSERT":
            name = fields[2]
            if not name or len(name) > 255 or name.startswith("*") or any(ord(c) < 32 or ord(c) > 126 for c in name):
                raise ValueError("invalid block name")
            _point(fields[3], 3); _number(fields[4])
            if any(abs(n) <= 0 for n in _point(fields[5], 3)):
                raise ValueError("zero block scale")
        elif op in {"ADDDIMLINEAR", "ADDDIMALIGNED"}:
            _name(fields[2], 255)
            for value in fields[3:6]:
                _point(value, 3)
            if op == "ADDDIMLINEAR":
                _number(fields[6])
        lines.append(line)
    return lines, contract, added, removed


def build_plan_document(plan_lines: Sequence[str], *, base_sha256: str) -> PlanDocument:
    if not isinstance(base_sha256, str) or not _BASE.fullmatch(base_sha256):
        raise ValueError("invalid base sha256")
    lines, contract, added, removed = validate_plan_lines(plan_lines)
    payload = (f"LEAF_MUTATION_PLAN|{contract}\nBASE_SHA256|{base_sha256.lower()}\n" + "\n".join(lines) + "\n").encode("utf-8")
    if len(payload) > MAX_PLAN_BYTES:
        raise ValueError("plan too large")
    return PlanDocument(contract, tuple(lines), payload, hashlib.sha256(payload).hexdigest(), added, removed)


def count_intake_entity_delta(base_intake: Mapping[str, Any] | None, output_intake: Mapping[str, Any]) -> tuple[int | None, int | None]:
    def handles(intake):
        return {str(item["handle"]).upper() for key in ("polylines", "circles", "arcs", "inserts", "dimensions", "mleaders", "texts") for item in (intake.get(key) or []) if isinstance(item, Mapping) and item.get("handle")}
    if base_intake is None:
        created = output_intake.get("created")
        return (len(created), None) if isinstance(created, list) else (None, None)
    before, after = handles(base_intake), handles(output_intake)
    return len(after - before), len(before - after)


_ENTITY_KEYS = ("polylines", "circles", "arcs", "inserts", "dimensions", "mleaders", "texts")
# Intake extraction rounds points and radii to 3 decimals, after an OCS->WCS rotation for
# polylines; 1e-3 absorbs that rounding and still rejects any visibly different shape.
_POINT_TOL = 1e-3
_DEG_TOL = 1e-4          # arc and dimension angles arrive in degrees at 6 decimals
_INSERT_ROT_TOL = 1e-5   # insert rotation arrives in radians at 5 decimals
_SCALE_TOL = 1e-4        # insert scale arrives at 4 decimals


def intake_has_handle_evidence(intake: Any) -> bool:
    """True when every entity record carries a hex handle, so handle sets are complete evidence."""
    if not isinstance(intake, Mapping) or intake.get("parseErrors"):
        return False
    if not isinstance(intake.get("polylines"), list) or not isinstance(intake.get("inserts"), list):
        return False
    for key in _ENTITY_KEYS:
        items = intake.get(key)
        if items is None:
            continue
        if not isinstance(items, list):
            return False
        for item in items:
            if not isinstance(item, Mapping) or not isinstance(item.get("handle"), str) or not _HANDLE.fullmatch(item["handle"]):
                return False
    return True


def _intake_entities(intake: Mapping[str, Any]) -> dict[str, tuple[str, Mapping[str, Any]]]:
    return {item["handle"].upper(): (key, item) for key in _ENTITY_KEYS for item in (intake.get(key) or [])
            if isinstance(item, Mapping) and isinstance(item.get("handle"), str) and item["handle"]}


def _near(actual: Any, expected: float, tol: float = _POINT_TOL) -> bool:
    try:
        value = float(actual)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(value) and abs(value - expected) <= tol


def _angle_near(actual: Any, expected: float, tol: float, period: float = 360.0) -> bool:
    """AutoCAD normalizes stored angles, so compare modulo one full turn."""
    try:
        value = float(actual)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(value):
        return False
    delta = (value - expected) % period
    return min(delta, period - delta) <= tol


def _point_near(actual: Any, expected: Sequence[float], tol: float = _POINT_TOL) -> bool:
    return (isinstance(actual, (list, tuple)) and len(actual) == len(expected)
            and all(_near(a, e, tol) for a, e in zip(actual, expected)))


def _floats(value: str) -> list[float]:
    return [float(v) for v in value.split(",")]


def _ocs_to_wcs(point: Sequence[float], normal: Sequence[float]) -> list[float]:
    """Arbitrary-axis OCS->WCS, the same transform the intake parser applies (normal is normalized first)."""
    length = math.sqrt(sum(n * n for n in normal))
    nx, ny, nz = (n / length for n in normal)

    def cross(a, b):
        return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])

    ax = cross((0.0, 1.0, 0.0) if abs(nx) < 1 / 64.0 and abs(ny) < 1 / 64.0 else (0.0, 0.0, 1.0), (nx, ny, nz))
    al = math.sqrt(sum(v * v for v in ax))
    ax = tuple(v / al for v in ax)
    ay = cross((nx, ny, nz), ax)
    x, y, z = point
    return [x * ax[i] + y * ay[i] + z * (nx, ny, nz)[i] for i in range(3)]


def _plan_polyline(normal: str, elevation: str, points: str) -> list[list[float]]:
    n, elev = _floats(normal), float(elevation)
    return [_ocs_to_wcs((x, y, elev), n) for x, y in (map(float, pair.split(",")) for pair in points.split(";"))]


def _pts_match(item: Mapping[str, Any], expected: list[list[float]]) -> bool:
    pts = item.get("pts")
    return isinstance(pts, list) and len(pts) == len(expected) and all(_point_near(a, e) for a, e in zip(pts, expected))


def _added_matches(op: str, fields: list[str], key: str, item: Mapping[str, Any]) -> bool:
    if str(item.get("layer", "")).upper() != fields[1].upper():
        return False
    # Circles, arcs, inserts and dimensions are entmade with an implied 0,0,1 normal;
    # an output record carrying any other normal is not the planned entity.
    if "nrm" in item and not _point_near(item.get("nrm"), _WORLD_Z):
        return False
    if op == "ADDLINE":
        return key == "polylines" and item.get("closed") is False and _pts_match(item, [_floats(fields[2]), _floats(fields[3])])
    if op in {"ADD", "ADDOPEN"}:
        return (key == "polylines" and item.get("closed") is (op == "ADD")
                and _pts_match(item, _plan_polyline(fields[2], fields[3], fields[4])))
    if op in {"ADDCIRCLE", "ADDARC"}:
        if key != ("circles" if op == "ADDCIRCLE" else "arcs"):
            return False
        if not (_point_near(item.get("c"), _floats(fields[2])) and _near(item.get("r"), float(fields[3]))):
            return False
        return op == "ADDCIRCLE" or (_angle_near(item.get("start_deg"), float(fields[4]), _DEG_TOL)
                                     and _angle_near(item.get("end_deg"), float(fields[5]), _DEG_TOL))
    if op == "ADDINSERT":
        return (key == "inserts" and item.get("name") == fields[2]
                and _point_near([item.get("x"), item.get("y"), item.get("z")], _floats(fields[3]))
                and _angle_near(item.get("rot"), math.radians(float(fields[4])), _INSERT_ROT_TOL, 2 * math.pi)
                and _point_near(item.get("scale"), _floats(fields[5]), _SCALE_TOL))
    if op in {"ADDDIMLINEAR", "ADDDIMALIGNED"}:
        return (key == "dimensions" and str(item.get("style", "")).upper() == fields[2].upper()
                and item.get("type") == ("LINEAR" if op == "ADDDIMLINEAR" else "ALIGNED")
                and all(_point_near(item.get(name), _floats(value)) for name, value in zip(("p1", "p2", "dimline"), fields[3:6]))
                and (op != "ADDDIMLINEAR" or _angle_near(item.get("rotation_deg"), float(fields[6]), _DEG_TOL)))
    return False


def _modified_matches(op: str, fields: list[str], key: str, item: Mapping[str, Any]) -> bool:
    if op == "RELAYER":
        return str(item.get("layer", "")).upper() == fields[2].upper()
    if op in {"TRANSFORM", "SETPOINTS"}:
        if key != "polylines":
            return False
        if op == "SETPOINTS" and item.get("closed") is not (fields[2] == "1"):
            return False
        normal, elevation, points = fields[3:6] if op == "SETPOINTS" else fields[2:5]
        return _pts_match(item, _plan_polyline(normal, elevation, points))
    if op in {"SETCIRCLE", "SETARC"}:
        if key != ("circles" if op == "SETCIRCLE" else "arcs"):
            return False
        # SETCIRCLE/SETARC substitute the OCS centre and keep the entity's own normal.
        nrm = item.get("nrm", [0.0, 0.0, 1.0])
        try:
            if not isinstance(nrm, (list, tuple)) or len(nrm) != 3:
                return False
            center = _ocs_to_wcs(_floats(fields[2]), [float(v) for v in nrm])
        except (TypeError, ValueError, ZeroDivisionError):
            return False
        if not (_point_near(item.get("c"), center) and _near(item.get("r"), float(fields[3]))):
            return False
        return op == "SETCIRCLE" or (_angle_near(item.get("start_deg"), float(fields[4]), _DEG_TOL)
                                     and _angle_near(item.get("end_deg"), float(fields[5]), _DEG_TOL))
    return False


def plan_geometry_matches(plan_lines: Sequence[str], base_intake: Mapping[str, Any],
                          output_intake: Mapping[str, Any]) -> bool:
    """Prove the AutoCAD output carries the plan's effect, not only its entity counts.

    Fails closed. Every ADD* op must consume one distinct new entity of the right kind,
    layer and geometry, and no unplanned new entity may remain. The removed handle set
    must equal the plan's REMOVE handles exactly. Every surviving handle a TRANSFORM,
    RELAYER, SETPOINTS, SETCIRCLE or SETARC op touched must show that op's final state,
    and every other surviving entity must match its base intake record.
    """
    before, after = _intake_entities(base_intake), _intake_entities(output_intake)
    parsed = [line.split("|") for line in plan_lines]
    removed = {fields[1].upper() for fields in parsed if fields[0] == "REMOVE"}
    if set(before) - set(after) != removed:
        return False
    remaining = [after[h] for h in after if h not in before]
    for fields in parsed:
        if fields[0] not in ADD_OPS:
            continue
        index = next((i for i, (key, item) in enumerate(remaining) if _added_matches(fields[0], fields, key, item)), None)
        if index is None:
            return False
        remaining.pop(index)
    if remaining:
        return False
    final_geometry: dict[str, list[str]] = {}
    final_layer: dict[str, list[str]] = {}
    for fields in parsed:
        if fields[0] == "RELAYER":
            final_layer[fields[1].upper()] = fields
        elif fields[0] in {"TRANSFORM", "SETPOINTS", "SETCIRCLE", "SETARC"}:
            final_geometry[fields[1].upper()] = fields
    for expectations in (final_geometry, final_layer):
        for handle, fields in expectations.items():
            if handle in removed:
                continue
            if handle not in after or not _modified_matches(fields[0], fields, *after[handle]):
                return False
    # Generic structural compare for every surviving entity: each field the plan does not
    # set must equal its pre-change value. A touched entity exempts only the fields its
    # final op writes (already proven above); everything else, e.g. a circle's normal
    # under SETCIRCLE, must be unchanged.
    for handle in before.keys() & after.keys():
        (base_key, base_item), (out_key, out_item) = before[handle], after[handle]
        if base_key != out_key:
            return False
        ignore: set[str] = set()
        if handle in final_geometry:
            ignore |= _OP_SET_FIELDS[final_geometry[handle][0]]
        if handle in final_layer:
            ignore.add("layer")
        if not _same_record(base_item, out_item, frozenset(ignore)):
            return False
    return True


# The intake fields each modify op writes. Polyline elevation and normal are folded into
# WCS "pts" by the intake parser, so "pts" carries all three of them.
_OP_SET_FIELDS: dict[str, frozenset[str]] = {
    "TRANSFORM": frozenset({"pts"}),
    "SETPOINTS": frozenset({"pts", "closed"}),
    "SETCIRCLE": frozenset({"c", "r"}),
    "SETARC": frozenset({"c", "r", "start_deg", "end_deg"}),
}
_WORLD_Z = (0.0, 0.0, 1.0)


# Fields that never describe an entity's drawn state: the identity key and attached app data.
_UNCOMPARED_KEYS = frozenset({"handle", "xdata"})


def _same_value(base: Any, out: Any) -> bool:
    """Structural equality with intake rounding tolerance on numbers; fails closed on type drift."""
    if isinstance(base, bool) or isinstance(out, bool):
        return type(base) is type(out) and base == out
    if isinstance(base, (int, float)) and isinstance(out, (int, float)):
        return math.isfinite(base) and math.isfinite(out) and abs(base - out) <= _POINT_TOL
    if isinstance(base, (list, tuple)) and isinstance(out, (list, tuple)):
        return len(base) == len(out) and all(_same_value(a, b) for a, b in zip(base, out))
    if isinstance(base, Mapping) and isinstance(out, Mapping):
        return set(base) == set(out) and all(_same_value(base[k], out[k]) for k in base)
    return type(base) is type(out) and base == out


def _same_record(base: Mapping[str, Any], out: Mapping[str, Any], ignore: frozenset[str]) -> bool:
    keys = (set(base) | set(out)) - _UNCOMPARED_KEYS - ignore
    return all(k in base and k in out and _same_value(base[k], out[k]) for k in keys)


def _polyline_elevation(explicit: Any, pts: Sequence[Any], num) -> str | None:
    """The single plane Z of a world-normal polyline, formatted; None when it has none.

    Vertex Z is never dropped: 3D vertices must all share one Z, every vertex must then
    carry it, and an explicit ``elevation`` must agree with it. A bare 2D outline uses
    ``elevation`` (default 0). Raises ValueError on a non-numeric Z or elevation.
    """
    zs = [p[2] for p in pts if isinstance(p, (list, tuple)) and len(p) == 3]
    if not zs:
        return num(0.0 if explicit is None else explicit)
    if len(zs) != len(pts):
        return None
    plane = num(zs[0])
    if any(num(z) != plane for z in zs[1:]):
        return None
    if explicit is not None and num(explicit) != plane:
        return None
    return plane


def emulated_deltas_to_plan(deltas: Mapping[str, Any] | Sequence[Mapping[str, Any]], *, base_sha256: str | None = None) -> tuple[str, list[str]]:
    if isinstance(deltas, Mapping):
        deltas = [deltas]
    if not isinstance(deltas, Sequence) or isinstance(deltas, (str, bytes)) or any(not isinstance(d, Mapping) for d in deltas):
        raise ValueError("invalid emulator deltas")
    for delta in deltas:
        for field in ("created", "updated", "erased"):
            if field in delta and not isinstance(delta[field], list):
                raise ValueError(f"invalid emulator delta field: {field}")
    lines: list[str | None] = []
    created: dict[str, int] = {}
    warnings: list[str] = []
    def warn(message):
        if message not in warnings and len(warnings) < 200:
            warnings.append(message)
    def num(value):
        if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > MAX_COORDINATE:
            raise ValueError("invalid coordinate")
        result = f"{value:.9f}".rstrip("0").rstrip(".")
        return "0" if result in {"", "-0"} else result
    def point(value, dims=3):
        if not isinstance(value, (list, tuple)) or len(value) < 2 or len(value) > 3:
            raise ValueError("invalid point")
        coordinates = list(value[:2]) if dims == 2 else list(value) + ([0] if len(value) == 2 else [])
        return ",".join(num(n) for n in coordinates)
    for delta in deltas:
        for entity in delta.get("created", []):
            if not isinstance(entity, Mapping):
                warn("created entity missing geometry"); continue
            kind = str(entity.get("type") or entity.get("kind") or "").upper()
            layer = entity.get("layer", "0")
            try:
                _name(layer, 255 if kind in {"BLOCKREFERENCE", "INSERT", "ALIGNEDDIMENSION", "DIMENSION"} else 64)
                if kind in {"POLYLINE", "LWPOLYLINE"}:
                    if entity.get("has_bulges") is True or any(float(b) != 0 for b in entity.get("bulges", [])):
                        warn("bulged Polyline"); continue
                    pts = entity.get("points") or entity.get("vertices")
                    if not isinstance(pts, list): raise ValueError("missing points")
                    closed = bool(entity.get("closed", False))
                    if closed and len(pts) >= 4 and pts[0][:2] == pts[-1][:2]: pts = pts[:-1]
                    op = "ADD" if closed else "ADDOPEN"
                    elevation = _polyline_elevation(entity.get("elevation"), pts, num)
                    if elevation is None:
                        warn("non-planar Polyline"); continue
                    line = f"{op}|{layer}|0,0,1|{elevation}|" + ";".join(point(p, 2) for p in pts)
                elif kind == "LINE":
                    pts = entity.get("points") or [entity.get("start"), entity.get("end")]
                    line = f"ADDLINE|{layer}|{point(pts[0])}|{point(pts[1])}"
                elif kind == "CIRCLE":
                    line = f"ADDCIRCLE|{layer}|{point(entity.get('center') or entity.get('c'))}|{num(entity.get('radius', entity.get('r')))}"
                elif kind == "ARC":
                    a = entity.get("start_deg")
                    b = entity.get("end_deg")
                    a = a if a is not None else entity.get("start_angle") * 180 / math.pi
                    b = b if b is not None else entity.get("end_angle") * 180 / math.pi
                    line = f"ADDARC|{layer}|{point(entity.get('center') or entity.get('c'))}|{num(entity.get('radius', entity.get('r')))}|{num(a)}|{num(b)}"
                elif kind in {"BLOCKREFERENCE", "INSERT"}:
                    line = f"ADDINSERT|{layer}|{entity['name']}|{point(entity.get('position') or entity.get('pt'))}|{num(entity.get('rotation', 0.0))}|{point(entity.get('scale', [1, 1, 1]))}"
                elif kind in {"ALIGNEDDIMENSION", "DIMENSION"}:
                    if not all(entity.get(k) is not None for k in ("style", "def1", "def2", "dimline")):
                        warn("AlignedDimension missing required definition points or style"); continue
                    stem = f"{layer}|{entity['style']}|{point(entity['def1'])}|{point(entity['def2'])}|{point(entity['dimline'])}"
                    line = f"ADDDIMLINEAR|{stem}|{num(entity.get('rotation', 0.0))}" if entity.get("dimtype") == "LINEAR" else f"ADDDIMALIGNED|{stem}"
                else:
                    warn(f"unsupported entity type: {entity.get('type') or entity.get('kind')}"); continue
                validate_plan_lines([line])
                handle = entity.get("handle")
                if isinstance(handle, str) and _HANDLE.fullmatch(handle): created[handle.upper()] = len(lines)
                lines.append(line)
            except (ValueError, TypeError, KeyError, IndexError):
                warn(f"invalid created entity: {kind or 'unknown'}")
        # Creation-only slice: an update, or an erase of an entity this sequence did
        # not create, is never expressible; it is reported so the caller refuses.
        for item in delta.get("updated", []):
            label = " ".join(str(item.get(k)) for k in ("type", "handle") if isinstance(item, Mapping) and item.get(k) is not None)
            warn("updated entity not expressible as creation-only plan" + (f": {label[:80]}" if label else ""))
        for item in delta.get("erased", []):
            handle = item.get("handle") if isinstance(item, Mapping) else item
            if not isinstance(handle, str) or not _HANDLE.fullmatch(handle):
                warn("invalid erased handle"); continue
            handle = handle.upper()
            if handle in created:
                lines[created.pop(handle)] = None; continue
            warn(f"erased existing entity not expressible as creation-only plan: {handle}")
    emitted = [line for line in lines if line is not None]
    if not emitted: return "", warnings
    if base_sha256 is not None: return build_plan_document(emitted, base_sha256=base_sha256).plan_bytes.decode("utf-8"), warnings
    return "\n".join(emitted), warnings
