"""Bounded validation and lossless JSON transport for the W1 solar graph.

The existing capability/job rails call these helpers before accepting a mutation.
No solver, drawing adapter, network client or execution rail lives here.
"""
from __future__ import annotations

import calendar
import copy
from functools import lru_cache
import hashlib
import json
import math
import re
import threading
from collections import OrderedDict
from pathlib import Path
from uuid import uuid4


SCHEMA_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "contract" / "solar-design-graph.v1.schema.json"
MAX_BYTES = 16 * 1024 * 1024
MAX_NODES = 500000
# Saved graphs include panels and their sparse frame matrices. Keep individual
# request budgets unchanged while allowing this bounded, validated representation.
MAX_GRAPH_NODES = 1000000
MAX_DEPTH = 32
COLLECTIONS = ("electrical_zones", "frames", "panels", "strings", "inverters", "routes", "schedules")
TRACKER_AXIS_EPSILON = 1e-9  # LeafTrackersToPanelGroupsCommand.cs:42 (solar_ground_dsteps.TRACKER_EPSILON); a shorter axis is degenerate
KINDS = {"project", "settings", "zone-el", "frame", "panel", "string", "inverter", "route", "schedule"}
# A feeder runs from an L1 device to the central inverter it feeds (RouteL2Feeders, LEAFLITEFEEDERS).
L1_EQUIPMENT_TYPES = ("combiner_box", "string_inverter")
# A trench end is open (a picked point or the LEAFTRENCHAUTO hub), a panel group (frame) or a device.
TRENCH_ENDPOINT_KINDS = ("frame", "inverter")

# RFC 3339 section 5.6 date-time, decided here on every host. jsonschema registers its own
# date-time checker only when the optional rfc3339_validator package imports, so the graph
# validator never relies on it. Whole string, ASCII digits only, t and z in either case.
_RFC3339_DATE_TIME = re.compile(
    r"(\d{4})-(0[1-9]|1[0-2])-(\d{2})[Tt](?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d"
    r"(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.ASCII)

# Schema validators are built once per process from the packaged schema; reused, never mutated.
_SCHEMA_VALIDATORS = None
_SCHEMA_VALIDATORS_LOCK = threading.Lock()
# Memo holds 32-byte content digests only (never graphs); bounded LRU; success-only.
_VALIDATED_GRAPH_MEMO_MAX = 256
_VALIDATED_GRAPH_MEMO: OrderedDict[bytes, None] = OrderedDict()
_VALIDATED_GRAPH_MEMO_LOCK = threading.Lock()


class GraphValidationError(ValueError):
    """A named, payload-free refusal safe for the existing error envelope."""

    def __init__(self, code: str, path: str = "<root>"):
        self.code = code
        self.path = path
        super().__init__(f"{code}: {path}")


def new_id(kind: str) -> str:
    if kind not in KINDS:
        raise GraphValidationError("UNKNOWN_ENTITY_KIND")
    return f"leaf:{kind}:{uuid4()}"


def _copy_json(value, _dict=dict, _list=list, _type=type):
    """Deep-copy a pure JSON tree already admitted by _bounded_json."""
    t = _type(value)
    if t is _dict:
        return {
            k: (_copy_json(v) if ((vt := _type(v)) is _dict or vt is _list) else v)
            for k, v in value.items()
        }
    if t is _list:
        return [
            (_copy_json(v) if ((vt := _type(v)) is _dict or vt is _list) else v)
            for v in value
        ]
    return value


def _bounded_json(value, *, max_nodes=None):
    if max_nodes is None:
        max_nodes = MAX_NODES
    max_bytes = MAX_BYTES
    max_depth = MAX_DEPTH
    isfinite = math.isfinite
    int_hi = 18446744073709551616
    int_lo = -18446744073709551616
    _type = type
    _len = len
    _dict = dict
    _list = list
    _str = str
    _int = int
    _float = float
    _bool = bool

    t = _type(value)
    if t is not _dict and t is not _list:
        if 1 > max_nodes or 0 > max_depth:
            raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
        if t is _str:
            if value.isascii():
                size = _len(value)
            else:
                try:
                    size = _len(value.encode("utf-8"))
                except UnicodeError:
                    raise GraphValidationError("INVALID_JSON_STRING") from None
            if size > max_bytes:
                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
        elif t is _int:
            if value >= int_hi or value <= int_lo:
                raise GraphValidationError("NUMBER_LIMIT_EXCEEDED")
            if 24 > max_bytes:
                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
        elif t is _float:
            if not isfinite(value):
                raise GraphValidationError("NONFINITE_NUMBER")
            if 24 > max_bytes:
                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
        elif value is None or t is _bool:
            if 5 > max_bytes:
                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
        else:
            raise GraphValidationError("INVALID_JSON_VALUE")
        return

    nodes = 0
    size = 0

    def walk(item, depth):
        nonlocal nodes, size
        nodes += 1
        if nodes > max_nodes or depth > max_depth:
            raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
        t = _type(item)
        if t is _dict:
            n = _len(item)
            if n > 100000:
                raise GraphValidationError("INVALID_JSON_OBJECT")
            if n:
                next_depth = depth + 1
                if next_depth > max_depth:
                    raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                # Check all keys first (preserving INVALID_JSON_OBJECT precedence
                # over value/limit errors) while accumulating key byte sizes in
                # the same single pass.
                for key in item:
                    if _type(key) is not _str:
                        raise GraphValidationError("INVALID_JSON_OBJECT")
                    if key.isascii():
                        size += _len(key)
                    else:
                        try:
                            size += _len(key.encode("utf-8"))
                        except UnicodeError:
                            raise GraphValidationError("INVALID_JSON_STRING") from None
                        if size > max_bytes:
                            raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                nodes += n
                if nodes > max_nodes or size > max_bytes:
                    raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                check_each_node = nodes + n > max_nodes
                for child in item.values():
                    ct = _type(child)
                    if ct is _str:
                        nodes += 1
                        if child.isascii():
                            size += _len(child)
                        else:
                            try:
                                size += _len(child.encode("utf-8"))
                            except UnicodeError:
                                raise GraphValidationError("INVALID_JSON_STRING") from None
                            if size > max_bytes:
                                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                    elif ct is _float:
                        nodes += 1
                        if not isfinite(child):
                            raise GraphValidationError("NONFINITE_NUMBER")
                        size += 24
                    elif ct is _int:
                        nodes += 1
                        if child >= int_hi or child <= int_lo:
                            raise GraphValidationError("NUMBER_LIMIT_EXCEEDED")
                        size += 24
                    elif child is None or ct is _bool:
                        nodes += 1
                        size += 5
                    elif ct is _list:
                        cn = _len(child)
                        if cn == 0:
                            nodes += 1
                            if check_each_node and nodes > max_nodes:
                                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                            continue
                        if cn <= 3 and next_depth < max_depth and nodes + 1 + cn <= max_nodes:
                            csize = 0
                            all_num = True
                            for x in child:
                                xt = _type(x)
                                if xt is _float:
                                    if not isfinite(x):
                                        raise GraphValidationError("NONFINITE_NUMBER")
                                    csize += 24
                                elif xt is _int:
                                    if x >= int_hi or x <= int_lo:
                                        raise GraphValidationError("NUMBER_LIMIT_EXCEEDED")
                                    csize += 24
                                else:
                                    all_num = False
                                    break
                            if all_num:
                                nodes += 1 + cn
                                size += csize
                                if size > max_bytes:
                                    raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                                check_each_node = nodes + n > max_nodes
                                continue
                        walk(child, next_depth)
                        check_each_node = nodes + n > max_nodes
                        continue
                    elif ct is _dict:
                        walk(child, next_depth)
                        check_each_node = nodes + n > max_nodes
                        continue
                    else:
                        nodes += 1
                        if nodes > max_nodes:
                            raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                        raise GraphValidationError("INVALID_JSON_VALUE")
                    if check_each_node and nodes > max_nodes:
                        raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                if size > max_bytes:
                    raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
        elif t is _list:
            n = _len(item)
            if n > 100000:
                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
            if n:
                next_depth = depth + 1
                if next_depth > max_depth:
                    raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                check_each_node = nodes + n > max_nodes
                for child in item:
                    ct = _type(child)
                    if ct is _float:
                        nodes += 1
                        if not isfinite(child):
                            raise GraphValidationError("NONFINITE_NUMBER")
                        size += 24
                    elif ct is _list:
                        cn = _len(child)
                        if cn == 0:
                            nodes += 1
                            if check_each_node and nodes > max_nodes:
                                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                            continue
                        if cn <= 3 and next_depth < max_depth and nodes + 1 + cn <= max_nodes:
                            csize = 0
                            all_num = True
                            for x in child:
                                xt = _type(x)
                                if xt is _float:
                                    if not isfinite(x):
                                        raise GraphValidationError("NONFINITE_NUMBER")
                                    csize += 24
                                elif xt is _int:
                                    if x >= int_hi or x <= int_lo:
                                        raise GraphValidationError("NUMBER_LIMIT_EXCEEDED")
                                    csize += 24
                                else:
                                    all_num = False
                                    break
                            if all_num:
                                nodes += 1 + cn
                                size += csize
                                if size > max_bytes:
                                    raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                                check_each_node = nodes + n > max_nodes
                                continue
                        walk(child, next_depth)
                        check_each_node = nodes + n > max_nodes
                        continue
                    elif ct is _str:
                        nodes += 1
                        if child.isascii():
                            size += _len(child)
                        else:
                            try:
                                size += _len(child.encode("utf-8"))
                            except UnicodeError:
                                raise GraphValidationError("INVALID_JSON_STRING") from None
                            if size > max_bytes:
                                raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                    elif ct is _int:
                        nodes += 1
                        if child >= int_hi or child <= int_lo:
                            raise GraphValidationError("NUMBER_LIMIT_EXCEEDED")
                        size += 24
                    elif ct is _dict:
                        walk(child, next_depth)
                        check_each_node = nodes + n > max_nodes
                        continue
                    elif child is None or ct is _bool:
                        nodes += 1
                        size += 5
                    else:
                        nodes += 1
                        if nodes > max_nodes:
                            raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                        raise GraphValidationError("INVALID_JSON_VALUE")
                    if check_each_node and nodes > max_nodes:
                        raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
                if size > max_bytes:
                    raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")

    walk(value, 0)


@lru_cache(maxsize=512)
def _is_rfc3339_date_time_cached(value: str) -> bool:
    return is_rfc3339_date_time(value)


def is_rfc3339_date_time(value) -> bool:
    """True only for an exact str that is one whole RFC 3339 date-time. Never raises.

    Year 0001..9999, a real calendar day, hour 00..23, minute and second 00..59 (no leap
    second), an optional fraction of one or more digits, then Z or an offset of at most 23:59.
    Linear in the length of the value; the caller bounds that length (the schema's maxLength)."""
    if type(value) is not str:
        return False
    match = _RFC3339_DATE_TIME.fullmatch(value)
    if match is None:
        return False
    year, month, day = map(int, match.groups())
    return year >= 1 and 1 <= day <= calendar.monthrange(year, month)[1]


def _date_time_format(instance) -> bool:
    # JSON Schema: a format constrains strings only; the type keyword refuses everything else.
    return not isinstance(instance, str) or is_rfc3339_date_time(instance)


def graph_format_checker():
    """A new jsonschema FormatChecker that knows exactly one format, date-time, on every host.

    It starts empty, so no optional package can add or remove a checker."""
    from jsonschema import FormatChecker

    checker = FormatChecker(formats=())
    checker.checks("date-time")(_date_time_format)
    return checker


def load_schema() -> dict:
    # Trusted, packaged local asset; never resolve a schema supplied by a caller.
    with SCHEMA_PATH.open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise GraphValidationError("SCHEMA_LIMIT_EXCEEDED")
    return json.loads(raw)


_SCHEMA_METADATA_KEYS = frozenset({"$schema", "$id", "$defs", "title", "description", "$comment"})
_SCHEMA_SUPPORTED_KEYS = _SCHEMA_METADATA_KEYS | frozenset({
    "$ref", "type", "const", "enum",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minLength", "maxLength", "pattern", "format",
    "items", "minItems", "maxItems", "uniqueItems",
    "properties", "required", "additionalProperties",
    "allOf", "anyOf", "oneOf", "not", "if", "then", "else",
})


def _json_equal(a, b) -> bool:
    ta, tb = type(a), type(b)
    if (ta is bool) != (tb is bool):
        return False
    if (ta is int or ta is float) and (tb is int or tb is float):
        return a == b
    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
        return a == b
    if ta is not tb:
        return False
    if ta is list:
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if ta is dict:
        return len(a) == len(b) and a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def _json_hashable_key(value):
    t = type(value)
    if t is str:
        return ("s", value)
    if t is bool:
        return ("b", value)
    if t is int or t is float:
        return ("n", value)
    if value is None:
        return ("0",)
    if t is list:
        return ("l", tuple(_json_hashable_key(item) for item in value))
    if t is dict:
        return ("d", tuple(sorted((k, _json_hashable_key(v)) for k, v in value.items())))
    if isinstance(value, bool):
        return ("b", bool(value))
    if isinstance(value, (int, float)):
        return ("n", value)
    return ("o", value)


def _unique_json_items(items: list) -> bool:
    n = len(items)
    if n <= 1:
        return True
    if type(items[0]) is str:
        seen = set()
        for item in items:
            if type(item) is not str:
                break
            if item in seen:
                return False
            seen.add(item)
        else:
            return True
    seen = set()
    for item in items:
        key = _json_hashable_key(item)
        if key in seen:
            return False
        seen.add(key)
    return True


def _is_json_integer(x) -> bool:
    t = type(x)
    if t is int:
        return True
    if t is float:
        return x.is_integer()
    if isinstance(x, bool):
        return False
    if isinstance(x, int):
        return True
    if isinstance(x, float):
        return x.is_integer()
    return False


def _is_json_number(x) -> bool:
    t = type(x)
    if t is int or t is float:
        return True
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _type_checker(expected):
    if isinstance(expected, str):
        if expected == "object":
            return lambda x: type(x) is dict or isinstance(x, dict)
        if expected == "array":
            return lambda x: type(x) is list or isinstance(x, list)
        if expected == "string":
            return lambda x: type(x) is str or isinstance(x, str)
        if expected == "integer":
            return _is_json_integer
        if expected == "number":
            return _is_json_number
        if expected == "boolean":
            return lambda x: type(x) is bool or isinstance(x, bool)
        if expected == "null":
            return lambda x: x is None
        return None
    if isinstance(expected, list):
        sub = [_type_checker(name) for name in expected]
        if any(fn is None for fn in sub):
            return None
        sub_tuple = tuple(sub)
        return lambda x, _s=sub_tuple: any(fn(x) for fn in _s)
    return None


class _CompiledSchemaValidator:
    """Fast Draft 2020-12 validator compiled directly from the loaded schema.

    Preserves the exact format_checker, is_valid, and iter_errors contract of
    Draft202012Validator, delegating error reporting (and any unrecognized
    keywords) to the real Draft202012Validator instance.
    """

    def __init__(self, schema: dict, *, format_checker=None):
        from jsonschema import Draft202012Validator

        self.schema = schema
        self.format_checker = format_checker
        self._fallback = Draft202012Validator(schema, format_checker=format_checker)
        self._check = self._compile_root(schema, format_checker)

    def _compile_root(self, root_schema: dict, format_checker):
        raw_defs = root_schema.get("$defs") if isinstance(root_schema, dict) else None
        defs = raw_defs if isinstance(raw_defs, dict) else {}
        compiled_defs: dict[str, object] = {}
        use_fast_dt = (
            format_checker is not None
            and format_checker.checkers.get("date-time") == (_date_time_format, ())
        )

        def compile_node(node):
            if node is True:
                return lambda x: True
            if node is False:
                return lambda x: False
            if not isinstance(node, dict):
                return None
            if not set(node).issubset(_SCHEMA_SUPPORTED_KEYS):
                return None

            checks = []

            if "$ref" in node:
                ref = node["$ref"]
                if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
                    return None
                target_name = ref[len("#/$defs/"):]
                if "/" in target_name or target_name not in defs:
                    return None
                checks.append(lambda x, _d=compiled_defs, _n=target_name: _d[_n](x))

            if "type" in node:
                tc = _type_checker(node["type"])
                if tc is None:
                    return None
                checks.append(tc)

            if "const" in node:
                target = node["const"]
                tt = type(target)
                if target is None:
                    checks.append(lambda x: x is None)
                elif tt is bool:
                    checks.append(lambda x, _t=target: (type(x) is bool or isinstance(x, bool)) and x is _t)
                elif tt is str:
                    checks.append(lambda x, _t=target: (type(x) is str or isinstance(x, str)) and x == _t)
                else:
                    checks.append(lambda x, _t=target: _json_equal(x, _t))

            if "enum" in node:
                values = node["enum"]
                if all(type(v) is str for v in values):
                    allowed = frozenset(values)
                    checks.append(lambda x, _a=allowed: (type(x) is str or isinstance(x, str)) and x in _a)
                else:
                    vals_tuple = tuple(values)
                    checks.append(lambda x, _v=vals_tuple: any(_json_equal(x, item) for item in _v))

            # String checks (only apply when instance is str).
            min_len = node.get("minLength")
            max_len = node.get("maxLength")
            pat = node.get("pattern")
            fmt = node.get("format") if format_checker is not None else None
            if min_len is not None or max_len is not None or pat is not None or fmt is not None:
                pat_search = re.compile(pat).search if pat is not None else None
                if fmt is not None and fmt == "date-time" and use_fast_dt:
                    fmt_fn = _is_rfc3339_date_time_cached
                elif fmt is not None:
                    fmt_fn = lambda s, _fc=format_checker, _f=fmt: _fc.conforms(s, _f)
                else:
                    fmt_fn = None

                def check_str(x, _min=min_len, _max=max_len, _pat=pat_search, _fmt=fmt_fn):
                    if type(x) is not str and not isinstance(x, str):
                        return True
                    if _min is not None and len(x) < _min:
                        return False
                    if _max is not None and len(x) > _max:
                        return False
                    if _pat is not None and _pat(x) is None:
                        return False
                    if _fmt is not None and not _fmt(x):
                        return False
                    return True

                checks.append(check_str)

            # Numeric checks (only apply when instance is number).
            lo = node.get("minimum")
            hi = node.get("maximum")
            elo = node.get("exclusiveMinimum")
            ehi = node.get("exclusiveMaximum")
            if lo is not None or hi is not None or elo is not None or ehi is not None:
                def check_num(x, _lo=lo, _hi=hi, _elo=elo, _ehi=ehi):
                    if not _is_json_number(x):
                        return True
                    if _lo is not None and x < _lo:
                        return False
                    if _hi is not None and x > _hi:
                        return False
                    if _elo is not None and x <= _elo:
                        return False
                    if _ehi is not None and x >= _ehi:
                        return False
                    return True

                checks.append(check_num)

            # Array checks (only apply when instance is list).
            min_items = node.get("minItems")
            max_items = node.get("maxItems")
            has_items = "items" in node
            unique = bool(node.get("uniqueItems"))
            if min_items is not None or max_items is not None or has_items or unique:
                item_fn = compile_node(node["items"]) if has_items else None
                if has_items and item_fn is None:
                    return None

                def check_arr(x, _min=min_items, _max=max_items, _item=item_fn, _uniq=unique):
                    if type(x) is not list and not isinstance(x, list):
                        return True
                    n = len(x)
                    if _min is not None and n < _min:
                        return False
                    if _max is not None and n > _max:
                        return False
                    if _item is not None:
                        for el in x:
                            if not _item(el):
                                return False
                    if _uniq and not _unique_json_items(x):
                        return False
                    return True

                checks.append(check_arr)

            # Object checks (only apply when instance is dict).
            req = tuple(node["required"]) if "required" in node else None
            raw_props = node.get("properties")
            add_props = node.get("additionalProperties", True)
            if req is not None or raw_props is not None or add_props is not True:
                prop_items = None
                prop_keys = frozenset(raw_props) if raw_props is not None else frozenset()
                if raw_props is not None:
                    compiled_props = []
                    for k, sub in raw_props.items():
                        fn = compile_node(sub)
                        if fn is None:
                            return None
                        compiled_props.append((k, fn))
                    prop_items = tuple(compiled_props)
                add_fn = None
                if add_props is False:
                    add_mode = 0
                elif add_props is True:
                    add_mode = 1
                else:
                    add_fn = compile_node(add_props)
                    if add_fn is None:
                        return None
                    add_mode = 2

                def check_obj(x, _req=req, _props=prop_items, _keys=prop_keys, _amode=add_mode, _afn=add_fn):
                    if type(x) is not dict and not isinstance(x, dict):
                        return True
                    if _req is not None:
                        for k in _req:
                            if k not in x:
                                return False
                    if _props is not None:
                        for k, fn in _props:
                            if k in x and not fn(x[k]):
                                return False
                    if _amode == 0:
                        for k in x:
                            if k not in _keys:
                                return False
                    elif _amode == 2:
                        for k, v in x.items():
                            if k not in _keys and not _afn(v):
                                return False
                    return True

                checks.append(check_obj)

            if "allOf" in node:
                subs = [compile_node(sub) for sub in node["allOf"]]
                if any(fn is None for fn in subs):
                    return None
                sub_t = tuple(subs)
                checks.append(lambda x, _s=sub_t: all(fn(x) for fn in _s))

            if "anyOf" in node:
                raw_branches = node["anyOf"]
                has_null = any(b == {"type": "null"} for b in raw_branches)
                non_null = [b for b in raw_branches if b != {"type": "null"}]
                subs = [compile_node(sub) for sub in non_null]
                if any(fn is None for fn in subs):
                    return None
                if has_null and len(subs) == 1:
                    only = subs[0]
                    checks.append(lambda x, _fn=only: x is None or _fn(x))
                elif has_null:
                    sub_t = tuple(subs)
                    checks.append(lambda x, _s=sub_t: x is None or any(fn(x) for fn in _s))
                else:
                    sub_t = tuple(subs)
                    checks.append(lambda x, _s=sub_t: any(fn(x) for fn in _s))

            if "oneOf" in node:
                subs = [compile_node(sub) for sub in node["oneOf"]]
                if any(fn is None for fn in subs):
                    return None
                sub_t = tuple(subs)

                def check_one_of(x, _s=sub_t):
                    matched = 0
                    for fn in _s:
                        if fn(x):
                            matched += 1
                            if matched > 1:
                                return False
                    return matched == 1

                checks.append(check_one_of)

            if "not" in node:
                sub = compile_node(node["not"])
                if sub is None:
                    return None
                checks.append(lambda x, _fn=sub: not _fn(x))

            if "if" in node and ("then" in node or "else" in node):
                if_fn = compile_node(node["if"])
                then_fn = compile_node(node["then"]) if "then" in node else None
                else_fn = compile_node(node["else"]) if "else" in node else None
                if if_fn is None or ("then" in node and then_fn is None) or ("else" in node and else_fn is None):
                    return None

                def check_if(x, _if=if_fn, _then=then_fn, _else=else_fn):
                    if _if(x):
                        return True if _then is None else _then(x)
                    return True if _else is None else _else(x)

                checks.append(check_if)

            if not checks:
                return lambda x: True
            if len(checks) == 1:
                return checks[0]
            if len(checks) == 2:
                c0, c1 = checks
                return lambda x, _c0=c0, _c1=c1: _c0(x) and _c1(x)
            checks_t = tuple(checks)
            return lambda x, _cs=checks_t: all(fn(x) for fn in _cs)

        for name, def_schema in defs.items():
            fn = compile_node(def_schema)
            if fn is None:
                return self._fallback.is_valid
            compiled_defs[name] = fn
        root_fn = compile_node(root_schema)
        if root_fn is None:
            return self._fallback.is_valid
        return root_fn

    def is_valid(self, instance) -> bool:
        return self._check(instance)

    def iter_errors(self, instance):
        if self._check(instance):
            return iter(())
        return self._fallback.iter_errors(instance)


def _schema_validators():
    """Return (units_validator, full_validator), built once per process (double-checked lock)."""
    global _SCHEMA_VALIDATORS
    validators = _SCHEMA_VALIDATORS
    if validators is None:
        with _SCHEMA_VALIDATORS_LOCK:
            validators = _SCHEMA_VALIDATORS
            if validators is None:
                from jsonschema import Draft202012Validator

                schema = load_schema()
                validators = (
                    Draft202012Validator(schema["$defs"]["units"]),
                    _CompiledSchemaValidator(schema, format_checker=graph_format_checker()),
                )
                _SCHEMA_VALIDATORS = validators
    return validators


def _graph_content_digest(graph: dict) -> bytes:
    # Match canonical_bytes (ensure_ascii=True, sorted keys, no whitespace); call only after _bounded_json.
    canonical = json.dumps(graph, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).digest()


def _reset_validation_caches() -> None:
    """Drop the validator cache and the success memo (test isolation only)."""
    global _SCHEMA_VALIDATORS
    with _SCHEMA_VALIDATORS_LOCK:
        _SCHEMA_VALIDATORS = None
    with _VALIDATED_GRAPH_MEMO_LOCK:
        _VALIDATED_GRAPH_MEMO.clear()
    _is_rfc3339_date_time_cached.cache_clear()


def entities(graph: dict) -> list[dict]:
    return [graph["project"], graph["settings"]] + [
        entity for collection in COLLECTIONS for entity in graph[collection]
    ]


def _ground_slots_codec():
    """The compact Ground slot codec, imported only for a graph that carries a block."""
    try:
        from . import solar_ground_graph_codec as codec
    except ImportError:
        import solar_ground_graph_codec as codec
    return codec


def _validate_graph_with_digest(graph: dict) -> tuple[dict, str]:
    """Validate `graph` with identical checks and memoization, without copying,
    returning `(graph, canonical_sha256_hex)`.

    Internal read-only callers that never mutate or return `graph` use this to
    avoid an unnecessary deep copy and avoid re-hashing canonical JSON;
    `validate_graph` wraps `_validate_graph_readonly` with `_copy_json`.
    """
    _bounded_json(graph, max_nodes=MAX_GRAPH_NODES)
    if type(graph) is not dict:
        raise GraphValidationError("INVALID_GRAPH")
    digest = _graph_content_digest(graph)
    with _VALIDATED_GRAPH_MEMO_LOCK:
        hit = digest in _VALIDATED_GRAPH_MEMO
        if hit:
            _VALIDATED_GRAPH_MEMO.move_to_end(digest)
    if hit:
        return graph, digest.hex()
    if type(graph.get("graph_schema_version")) is not int or graph["graph_schema_version"] != SCHEMA_VERSION:
        raise GraphValidationError("UNSUPPORTED_SCHEMA_VERSION")
    units_validator, full_validator = _schema_validators()
    project = graph.get("project")
    units = project.get("units") if type(project) is dict else None
    if not units_validator.is_valid(units):
        raise GraphValidationError("UNKNOWN_UNITS", "project.units")
    error = next(full_validator.iter_errors(graph), None)
    if error is not None:
        # Do not echo values or caller-controlled property names into logs.
        raise GraphValidationError("INVALID_GRAPH_SCHEMA")
    rev = graph["rev"]
    if (rev == 0 and graph["parent_rev"] is not None) or (rev > 0 and graph["parent_rev"] != rev - 1):
        raise GraphValidationError("INVALID_REVISION_CHAIN")
    all_entities = entities(graph)
    index = {entity["id"]: entity for entity in all_entities}
    if len(index) != len(all_entities):
        raise GraphValidationError("DUPLICATE_APPLICATION_ID")
    # Compact Ground frames (codec leaf.solar-ground-slots.v1): decided without expansion.
    slot_frame = {}
    compact_ids = set()
    if any("ground_slots" in frame for frame in graph["frames"]):
        _codec = _ground_slots_codec()
        tables = _codec.decode_graph_slots(graph)
        compact_ids = set(tables)
        for frame_id, table in tables.items():
            if table.panel["rev"] > rev or table.panel["provenance"]["source_rev"] > rev:
                raise GraphValidationError("FUTURE_ENTITY_REVISION")
            for panel_id in table.ids:
                if panel_id in index:
                    raise GraphValidationError("DUPLICATE_APPLICATION_ID")
                slot_frame[panel_id] = frame_id
        if len(graph["panels"]) + len(slot_frame) > _codec.MAX_GRAPH_SLOTS:
            raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
    for entity in all_entities:
        if entity["id"].split(":")[1] != entity["kind"]:
            raise GraphValidationError("ID_KIND_MISMATCH")
        if entity["rev"] > rev or entity["provenance"]["source_rev"] > rev:
            raise GraphValidationError("FUTURE_ENTITY_REVISION")
    for schedule in graph["schedules"]:
        if schedule["source_rev"] > rev:
            raise GraphValidationError("FUTURE_SCHEDULE_REVISION")
        if len(schedule["column_units"]) != len(schedule["headers"]) or any(
            len(row) != len(schedule["headers"]) for row in schedule["rows"]
        ):
            raise GraphValidationError("INVALID_SCHEDULE_COLUMNS")
    design = graph["project"]["installation_design"]
    tracker_handles = set()
    for frame in graph["frames"]:
        if frame["installation_design"] != design:
            raise GraphValidationError("INSTALLATION_DESIGN_MISMATCH")
        # Explicit PVcase captured matrices on Ground carry no tracker. Their ordinary
        # matrix, membership and assignment checks below still apply in full.
        tracker = frame.get("tracker")
        if tracker is None:
            continue
        if tracker["module_slots"] != frame["module_slots"]:
            raise GraphValidationError("TRACKER_SLOT_MISMATCH")
        (ax, ay), (bx, by) = tracker["axis_start"], tracker["axis_end"]
        if math.sqrt((bx - ax) ** 2 + (by - ay) ** 2) <= TRACKER_AXIS_EPSILON:
            raise GraphValidationError("DEGENERATE_TRACKER_AXIS")
        handle = tracker["source"]["handle"]
        if handle is not None:
            if re.fullmatch(r"[0-9A-F]{1,16}", handle) is None:
                raise GraphValidationError("INVALID_GRAPH_SCHEMA")
            if handle in tracker_handles:
                raise GraphValidationError("DUPLICATE_TRACKER_SOURCE")
            tracker_handles.add(handle)
    members = {}
    for string in graph["strings"]:
        if string["module_count"] != len(string["ordered_panel_refs"]):
            raise GraphValidationError("STRING_COUNT_MISMATCH")
        for seq, panel_id in enumerate(string["ordered_panel_refs"]):
            if panel_id in members:
                raise GraphValidationError("DUPLICATE_PANEL_MEMBERSHIP")
            if panel_id not in slot_frame:
                panel = index.get(panel_id)
                if panel is None or panel["kind"] != "panel":
                    raise GraphValidationError("MISSING_PANEL")
            members[panel_id] = (string["id"], seq)
    frame_panel_sets = {frame["id"]: set(frame["panel_refs"]) for frame in graph["frames"]}
    for panel in graph["panels"]:
        assignment = panel["assignment"]
        if (assignment["string_ref"], assignment["seq"]) != members.get(panel["id"], (None, None)):
            raise GraphValidationError("PANEL_ASSIGNMENT_MISMATCH")
        frame_ref = panel["frame_ref"]
        if frame_ref is not None:
            frame = index.get(frame_ref)
            if frame is None or frame["kind"] != "frame" or panel["id"] not in frame_panel_sets[frame_ref]:
                raise GraphValidationError("FRAME_MEMBERSHIP_MISMATCH")
    for frame in graph["frames"]:
        if frame["electrical_zone_ref"] is not None:
            zone = index.get(frame["electrical_zone_ref"])
            if zone is None or zone["kind"] != "zone-el":
                raise GraphValidationError("MISSING_ELECTRICAL_ZONE")
        if frame["id"] in compact_ids:
            continue
        if len(frame["matrix"]) != frame["module_rows"] or any(
            len(row) != frame["module_columns"] for row in frame["matrix"]
        ) or frame["module_slots"] != frame["module_rows"] * frame["module_columns"]:
            raise GraphValidationError("INVALID_MATRIX_DIMENSIONS")
        cell_panels = set()
        for row_number, row in enumerate(frame["matrix"]):
            for col_number, cell in enumerate(row):
                panel_id = cell["panel_ref"]
                if panel_id is None:
                    continue
                panel = index.get(panel_id)
                if panel is None or panel["kind"] != "panel" or panel_id in cell_panels:
                    raise GraphValidationError("INVALID_MATRIX_PANEL")
                location = panel["matrix_cell"]
                if panel["frame_ref"] != frame["id"] or location is None or (location["row"], location["col"]) != (row_number, col_number):
                    raise GraphValidationError("MATRIX_CELL_MISMATCH")
                if cell["seq"] != panel["assignment"]["seq"]:
                    raise GraphValidationError("MATRIX_SEQUENCE_MISMATCH")
                cell_panels.add(panel_id)
        if cell_panels != set(frame["panel_refs"]):
            raise GraphValidationError("FRAME_MEMBERSHIP_MISMATCH")
        assignment_panels = set()
        for assignment in frame["panel_assignments"]:
            panel_id = assignment["panel_ref"]
            if panel_id not in cell_panels or panel_id in assignment_panels:
                raise GraphValidationError("FRAME_ASSIGNMENT_MISMATCH")
            expected = index[panel_id]["assignment"]
            if any(assignment[key] != expected[key] for key in ("string_ref", "seq")):
                raise GraphValidationError("FRAME_ASSIGNMENT_MISMATCH")
            assignment_panels.add(panel_id)
        if assignment_panels != cell_panels:
            raise GraphValidationError("FRAME_ASSIGNMENT_MISMATCH")
        sequence_panels = set()
        for sequence in frame["sequences"]:
            string_id = sequence["string_ref"]
            string = index.get(string_id)
            if string is None or string["kind"] != "string":
                raise GraphValidationError("FRAME_SEQUENCE_MISMATCH")
            expected = [panel_id for panel_id in string["ordered_panel_refs"] if panel_id in cell_panels]
            if sequence["ordered_panel_refs"] != expected or sequence_panels.intersection(expected):
                raise GraphValidationError("FRAME_SEQUENCE_MISMATCH")
            sequence_panels.update(expected)
        if sequence_panels != {panel_id for panel_id in cell_panels if index[panel_id]["assignment"]["string_ref"] is not None}:
            raise GraphValidationError("FRAME_SEQUENCE_MISMATCH")
    for zone in graph["electrical_zones"]:
        if any(panel_id not in slot_frame and index.get(panel_id, {}).get("kind") != "panel" for panel_id in zone["panel_refs"]):
            raise GraphValidationError("MISSING_PANEL")
    assigned_strings = set()
    string_inputs = {}
    for inverter in graph["inverters"]:
        assignments = inverter["input_assignments"]
        slots = set()
        if len(assignments) > inverter["total_dc_inputs"]:
            raise GraphValidationError("INVERTER_CAPACITY_EXCEEDED")
        for assignment in assignments:
            string_id = assignment["string_ref"]
            slot = (assignment["mppt_letter"], assignment["input_number"])
            string = index.get(string_id)
            if string is None or string["kind"] != "string" or string["inverter_ref"] != inverter["id"]:
                raise GraphValidationError("INVERTER_ASSIGNMENT_MISMATCH")
            if slot in slots or string_id in assigned_strings:
                raise GraphValidationError("DUPLICATE_INVERTER_INPUT")
            if assignment["input_number"] >= inverter["total_dc_inputs"]:
                raise GraphValidationError("INVERTER_CAPACITY_EXCEEDED")
            slots.add(slot)
            assigned_strings.add(string_id)
            string_inputs[string_id] = (inverter["id"], assignment["input_number"])
        if len({slot[0] for slot in slots}) > inverter["mppt_count"]:
            raise GraphValidationError("INVERTER_CAPACITY_EXCEEDED")
    for string in graph["strings"]:
        if string["inverter_ref"] is not None and string["id"] not in assigned_strings:
            raise GraphValidationError("INVERTER_ASSIGNMENT_MISMATCH")
    l2_mode = graph["settings"]["use_l2_collectors"]
    equipment_numbers = set()
    for inverter in graph["inverters"]:
        if "equipment_type" not in inverter:
            if l2_mode:
                raise GraphValidationError("EQUIPMENT_TYPE_REQUIRED")
            continue
        if not l2_mode:
            raise GraphValidationError("L2_MODE_REQUIRED")
        level_number = (inverter["is_l2"], inverter["number"])
        if level_number in equipment_numbers:
            raise GraphValidationError("DUPLICATE_EQUIPMENT_NUMBER")
        equipment_numbers.add(level_number)
    fed_l1 = set()
    for inverter in graph["inverters"]:
        if not inverter["is_l2"]:
            continue
        feeds = inverter["l1_assignments"]
        if feeds and inverter["input_assignments"]:
            raise GraphValidationError("L2_MIXED_INPUTS")
        if len(feeds) > inverter["collector_capacity"]:
            raise GraphValidationError("L2_CAPACITY_EXCEEDED")
        for feed in feeds:
            l1 = index.get(feed["inverter_ref"])
            if (l1 is None or l1["kind"] != "inverter" or l1["is_l2"]
                    or "equipment_type" not in l1 or l1["l2_ref"] != inverter["id"]):
                raise GraphValidationError("L2_ASSIGNMENT_MISMATCH")
            if feed["inverter_ref"] in fed_l1:
                raise GraphValidationError("DUPLICATE_L2_INPUT")
            if feed["mppt_index"] >= inverter["mppt_count"]:
                raise GraphValidationError("L2_CAPACITY_EXCEEDED")
            fed_l1.add(feed["inverter_ref"])
    for inverter in graph["inverters"]:
        if inverter.get("l2_ref") is not None and inverter["id"] not in fed_l1:
            raise GraphValidationError("L2_ASSIGNMENT_MISMATCH")
    for frame in graph["frames"]:
        records = frame["panel_assignments"] + [cell for row in frame["matrix"] for cell in row if cell["panel_ref"] is not None]
        for record in records:
            panel = index[record["panel_ref"]]
            expected = string_inputs.get(panel["assignment"]["string_ref"], (None, None))
            if (record["inverter_id"], record["string_input_number"]) != expected:
                raise GraphValidationError("MATRIX_INPUT_MISMATCH")
    feeder_sources = set()
    for route in graph["routes"]:
        if route["route_kind"] == "feeder":
            # Kind only; whether the L1 still feeds this L2 is currency (require_current_export).
            source, target = index.get(route["from_ref"]), index.get(route["to_ref"])
            if (source is None or source["kind"] != "inverter"
                    or source.get("equipment_type") not in L1_EQUIPMENT_TYPES
                    or target is None or target["kind"] != "inverter"
                    or target.get("equipment_type") != "central_inverter"):
                raise GraphValidationError("ROUTE_ENDPOINT_MISMATCH")
            if route["from_ref"] in feeder_sources:
                raise GraphValidationError("DUPLICATE_FEEDER")
            feeder_sources.add(route["from_ref"])
        elif route["route_kind"] == "trench":
            for ref in (route["from_ref"], route["to_ref"]):
                if ref is not None and (ref not in index or index[ref]["kind"] not in TRENCH_ENDPOINT_KINDS):
                    raise GraphValidationError("ROUTE_ENDPOINT_MISMATCH")
    for conductors in (graph["routes"], graph["strings"]):
        for conductor in conductors:
            pathway = conductor.get("pathway_ref")
            if pathway is not None:
                trench = index.get(pathway)
                if trench is None or trench["kind"] != "route" or trench["route_kind"] != "trench":
                    raise GraphValidationError("ROUTE_PATHWAY_MISMATCH")
    # Success-only insert; bounded LRU evicts the oldest digest past the bound.
    with _VALIDATED_GRAPH_MEMO_LOCK:
        _VALIDATED_GRAPH_MEMO[digest] = None
        _VALIDATED_GRAPH_MEMO.move_to_end(digest)
        while len(_VALIDATED_GRAPH_MEMO) > _VALIDATED_GRAPH_MEMO_MAX:
            _VALIDATED_GRAPH_MEMO.popitem(last=False)
    return graph, digest.hex()


def _validate_parsed_json_graph_with_digest(graph: dict) -> tuple[dict, str]:
    """Validate a graph freshly returned by json.loads without copying.

    Because json.loads produces only exact built-in JSON types (dict with str
    keys, list, str, int, float, bool, None), canonical JSON with
    allow_nan=False is injective over parsed JSON values. A digest hit in
    _VALIDATED_GRAPH_MEMO therefore proves structural and value identity with a
    graph that already passed _bounded_json and full validation; any miss or
    serialization error falls back to _validate_graph_with_digest.
    """
    if type(graph) is dict:
        try:
            digest = _graph_content_digest(graph)
        except (ValueError, TypeError, RecursionError):
            digest = None
        if digest is not None:
            with _VALIDATED_GRAPH_MEMO_LOCK:
                hit = digest in _VALIDATED_GRAPH_MEMO
                if hit:
                    _VALIDATED_GRAPH_MEMO.move_to_end(digest)
            if hit:
                return graph, digest.hex()
    return _validate_graph_with_digest(graph)


def _validate_graph_readonly(graph: dict) -> dict:
    """Validate `graph` with identical checks and memoization, without copying."""
    return _validate_graph_with_digest(graph)[0]


def validate_graph(graph: dict) -> dict:
    """Return an isolated, unchanged graph, or refuse unsupported/malformed input.

    Unknown fields are accepted at every level and copied, never projected away.
    Unknown versions are not interpreted, even for a purported read-only call.

    A graph whose content digest already passed in this process skips re-validation
    and returns the same isolated deep copy. This is sound because _bounded_json
    (still run on every call) admits only exact dict/list/str/int/float/bool/None
    with finite floats and string keys, so canonical JSON is a faithful encoding of
    every input it admits; validation reads only content, and dict key order does
    not affect it; the schema is a fixed packaged asset loaded once per process.
    Refusals are never memoized, so every failing input re-runs every check.
    """
    _validate_graph_readonly(graph)
    return _copy_json(graph)


def serialize_graph(graph: dict) -> str:
    result = json.dumps(_validate_graph_readonly(graph), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(result.encode("utf-8")) > MAX_BYTES:
        raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")
    return result


def deserialize_graph(payload: str | bytes) -> dict:
    if type(payload) not in (str, bytes) or len(payload) > MAX_BYTES:
        raise GraphValidationError("GRAPH_LIMIT_EXCEEDED")

    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise GraphValidationError("DUPLICATE_JSON_KEY")
        return result

    try:
        graph = json.loads(payload, object_pairs_hook=pairs)
    except (ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, GraphValidationError):
            raise
        raise GraphValidationError("INVALID_JSON") from None
    return _validate_parsed_json_graph_with_digest(graph)[0]


def require_revision(graph: dict, expected_rev: int) -> dict:
    result = validate_graph(graph)
    if type(expected_rev) is not int or result["rev"] != expected_rev:
        raise GraphValidationError("STALE_GRAPH_REVISION")
    return result
