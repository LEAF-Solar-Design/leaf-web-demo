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


def plan_added_geometry_matches(plan_lines: Sequence[str], base_intake: Mapping[str, Any],
                                output_intake: Mapping[str, Any]) -> bool:
    """Match every additive plan operation to a newly handled intake entity.

    Intake coordinates are rounded to three decimals by AutoCAD extraction.
    Matching uses that same precision and consumes each new entity only once.
    """
    keys = ("polylines", "circles", "arcs", "inserts", "dimensions", "mleaders", "texts")
    before = {str(item["handle"]).upper() for key in keys
              for item in (base_intake.get(key) or [])
              if isinstance(item, Mapping) and item.get("handle")}
    remaining = [(key, item) for key in keys for item in (output_intake.get(key) or [])
                 if isinstance(item, Mapping) and item.get("handle")
                 and str(item["handle"]).upper() not in before]

    def near(actual, expected, places=3):
        try:
            return math.isfinite(float(actual)) and abs(float(actual) - float(expected)) <= 0.5 * 10 ** -places + 1e-9
        except (TypeError, ValueError, OverflowError):
            return False

    def point(actual, expected):
        return (isinstance(actual, (list, tuple)) and len(actual) == len(expected)
                and all(near(a, e) for a, e in zip(actual, expected)))

    for line in plan_lines:
        fields = line.split("|")
        op = fields[0]
        if op not in ADD_OPS:
            continue
        layer = fields[1]
        matches = []
        for index, (key, item) in enumerate(remaining):
            if item.get("layer") != layer:
                continue
            if op in {"ADD", "ADDOPEN", "ADDLINE"} and key == "polylines":
                if op == "ADDLINE":
                    expected = [[float(v) for v in endpoint.split(",")] for endpoint in fields[2:4]]
                    closed = False
                else:
                    elevation = float(fields[3])
                    expected = [[float(x), float(y), elevation]
                                for x, y in (pair.split(",") for pair in fields[4].split(";"))]
                    closed = op == "ADD"
                match = item.get("closed") is closed and isinstance(item.get("pts"), list) and len(item["pts"]) == len(expected) and all(
                    point(actual, wanted) for actual, wanted in zip(item["pts"], expected))
            elif op in {"ADDCIRCLE", "ADDARC"} and key == ("circles" if op == "ADDCIRCLE" else "arcs"):
                match = point(item.get("c"), [float(v) for v in fields[2].split(",")]) and near(item.get("r"), fields[3])
                if match and op == "ADDARC":
                    match = near(item.get("start_deg"), fields[4], 6) and near(item.get("end_deg"), fields[5], 6)
            elif op == "ADDINSERT" and key == "inserts":
                match = (item.get("name") == fields[2]
                         and point([item.get("x"), item.get("y"), item.get("z")], [float(v) for v in fields[3].split(",")])
                         and near(item.get("rot"), fields[4], 6)
                         and point(item.get("scale"), [float(v) for v in fields[5].split(",")]))
            elif op in {"ADDDIMLINEAR", "ADDDIMALIGNED"} and key == "dimensions":
                match = (item.get("style") == fields[2]
                         and all(point(item.get(name), [float(v) for v in value.split(",")])
                                 for name, value in zip(("p1", "p2", "dimline"), fields[3:6]))
                         and (op != "ADDDIMLINEAR" or near(item.get("rotation_deg"), fields[6], 6)))
            else:
                match = False
            if match:
                matches.append(index)
        if not matches:
            return False
        remaining.pop(matches[0])
    return True


def emulated_deltas_to_plan(deltas: Mapping[str, Any] | Sequence[Mapping[str, Any]], *, base_sha256: str | None = None) -> tuple[str, list[str]]:
    if isinstance(deltas, Mapping):
        deltas = [deltas]
    if not isinstance(deltas, Sequence) or isinstance(deltas, (str, bytes)) or any(not isinstance(d, Mapping) for d in deltas):
        raise ValueError("invalid emulator deltas")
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
                    line = f"{op}|{layer}|0,0,1|{num(entity.get('elevation', 0.0))}|" + ";".join(point(p, 2) for p in pts)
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
        for item in delta.get("updated", []):
            warn("updated entity not expressible as additive plan")
        for item in delta.get("erased", []):
            handle = item.get("handle") if isinstance(item, Mapping) else item
            if not isinstance(handle, str) or not _HANDLE.fullmatch(handle):
                warn("invalid erased handle"); continue
            handle = handle.upper()
            if handle in created:
                lines[created.pop(handle)] = None; continue
            kind = str(item.get("type", "")).upper() if isinstance(item, Mapping) else ""
            if kind and kind not in {"POLYLINE", "LWPOLYLINE", "LINE", "CIRCLE", "ARC"}:
                warn(f"unsupported entity type: {item['type']}"); continue
            lines.append(f"REMOVE|{handle}")
    emitted = [line for line in lines if line is not None]
    if not emitted: return "", warnings
    if base_sha256 is not None: return build_plan_document(emitted, base_sha256=base_sha256).plan_bytes.decode("utf-8"), warnings
    return "\n".join(emitted), warnings
