"""Bounded, value-free discovery of JSON record arrays."""
import datetime
import json
import math
import re

MAX_BYTES = 8 * 1024 * 1024


def parse_original(raw):
    from json_resource_limits import within_depth_budget
    if len(raw) > MAX_BYTES or not within_depth_budget(raw, 64):
        raise ValueError("original exceeds JSON limits")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate member")
            result[key] = value
        return result

    def invalid(_):
        raise ValueError("invalid number")

    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=invalid)
    json.dumps(value, allow_nan=False)
    return value


def _key(key):
    return len(key) <= 128 and not any(ord(c) < 32 or 127 <= ord(c) <= 159
                                      or 0xD800 <= ord(c) <= 0xDFFF for c in key)


def _pointer(path, key):
    return path + "/" + key.replace("~", "~0").replace("/", "~1")


def _type(value):
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) is float:
        return "number" if math.isfinite(value) else "object"
    if type(value) is str:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T[^\s]+)?", value):
            try:
                datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
                return "date-like"
            except ValueError:
                pass
        return "string"
    return "object"


def inspect_structure(document):
    """Return bounded arrays and an explicit signal for any omitted structure."""
    arrays = []
    pointer_bytes = 0
    truncated = False

    def visit(value, path, depth):
        nonlocal pointer_bytes, truncated
        if depth > 8 or len(arrays) >= 20:
            truncated = True
            return
        if type(value) is list:
            path_cost = len(json.dumps(path).encode("utf-8")) + 128
            if pointer_bytes + path_cost > 120 * 1024:
                truncated = True
                return
            pointer_bytes += path_cost
            fields = {}
            sampled = value[:200]
            if len(value) > 200:
                truncated = True

            def record(item, pointer, level, seen):
                nonlocal truncated
                if level > 8:
                    truncated = True
                    return
                if type(item) is dict:
                    for key, child in item.items():
                        if _key(key):
                            record(child, _pointer(pointer, key), level + 1, seen)
                        else:
                            truncated = True
                else:
                    if pointer not in fields and len(fields) >= 64:
                        truncated = True
                        return
                    field = fields.setdefault(pointer, {"types": set(), "null": False, "seen": 0})
                    if item is None:
                        field["null"] = True
                    else:
                        field["types"].add(_type(item))
                    if pointer not in seen:
                        field["seen"] += 1
                        seen.add(pointer)

            for row in sampled:
                record(row, "", depth, set())
            projected = []
            for pointer, field in fields.items():
                cost = len(json.dumps(pointer).encode("utf-8")) + 128
                if pointer_bytes + cost > 120 * 1024:
                    truncated = True
                    break
                pointer_bytes += cost
                types = field["types"]
                inferred = (next(iter(types)) if len(types) == 1 else
                            "number" if types == {"integer", "number"} else "object")
                projected.append({"pointer": pointer, "inferred_type": inferred,
                                  "nullable_seen": field["null"] or field["seen"] < len(sampled)})
            arrays.append({"pointer": path, "record_count": len(value), "fields": projected})
            for index, item in enumerate(sampled):
                visit(item, _pointer(path, str(index)), depth + 1)
                if len(arrays) >= 20:
                    if index + 1 < len(sampled):
                        truncated = True
                    break
        elif type(value) is dict:
            for index, (key, item) in enumerate(value.items()):
                if _key(key):
                    visit(item, _pointer(path, key), depth + 1)
                else:
                    truncated = True
                if len(arrays) >= 20:
                    if index + 1 < len(value):
                        truncated = True
                    break

    visit(document, "", 0)
    return {"arrays": arrays, "truncated": truncated}
