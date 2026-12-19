"""Pure presentation-only diff and schema validator for UI-only tool.json saves.

Enforces the S5 hard invariants without touching Git, SQLite, or any model:
- Only allowlisted presentation keys inside ``tool.json["params"]`` may change
  relative to the parent ``tool.json``.
- Parameter names (add/remove/rename), types, ``required`` flags, ``enum``
  values, host inputs (``x-leaf-pick`` / ``x-leaf-point``), and all top-level
  metadata (``name``, ``version``, ``entry``, ``capabilities``, ``hosts``,
  ``returns``, ``timeout_ms``, ``idempotent``, ``provenance``, ``review``,
  unknown keys) are strictly immutable.
- Changed presentation values are checked in O(n) time with hard bounds on
  default array/string lengths (no O(n^2) scans, no ReDoS), lone UTF-16
  surrogates are rejected during JSON parsing, failure lists are bounded and
  sanitized, and target-specific checks match ``package_check.py``.
"""
from __future__ import annotations

import copy
import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from branch_tools.package_check import (
    LENGTH_UNITS,
    LINEWEIGHTS,
    LIST_MAX_OPTIONS,
    POINT_KEYWORD,
    SLIDER_MAX_SPAN,
    UI_KEYWORD,
    UI_MODES,
    WIDGET_TYPES,
    interaction_failures,
    pick_failures,
    widget_failures,
)

PARAM_PRESENTATION_KEYS = frozenset({
    "title",
    "description",
    "default",
    "minimum",
    "maximum",
    "x-leaf-widget",
    "x-leaf-unit",
    "x-leaf-step",
    "x-leaf-precision",
    "x-leaf-enum-names",
})

PARAMS_LEVEL_PRESENTATION_KEYS = frozenset({
    "x-leaf-order",
    "x-leaf-sections",
    "x-leaf-ui",
})

UI_SAVE_REQUEST_KEYS = frozenset({
    "tool_json",
    "expected_parent_commit",
    "expected_parent_version",
    "idempotency_key",
})

_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_REFUSED_TEXT_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs", "Cn", "Co"})
_SECTION_KEYS = frozenset({"title", "params"})
_UI_KEYS = frozenset({"action", "mode", "point_param", "pick_param"})
_HOST_INPUT_DISALLOWED_KEYS = frozenset({
    "default",
    "minimum",
    "maximum",
    "x-leaf-widget",
    "x-leaf-unit",
    "x-leaf-step",
    "x-leaf-precision",
    "x-leaf-enum-names",
})
_MAX_SAFE_INT = (1 << 53) - 1
_MIN_SAFE_INT = -_MAX_SAFE_INT
_MAX_JSON_DEPTH = 64
_MAX_JSON_NODES = 20_000
_MAX_FAILURES = 50
_MAX_PRECISION = 10
_MAX_TITLE_UNITS = 120
_MAX_DESCRIPTION_UNITS = 500
_MAX_UNIT_UNITS = 16
_MAX_ENUM_NAME_UNITS = 120
_MAX_SECTION_TITLE_UNITS = 120
_MAX_ACTION_UNITS = 60
_MAX_DEFAULT_ARRAY_ITEMS = LIST_MAX_OPTIONS
_MAX_DEFAULT_DICT_KEYS = LIST_MAX_OPTIONS
_MAX_DEFAULT_NODES = 1_000
_MAX_DEFAULT_STRING_UNITS = 4096

_UNCLASSIFIABLE = object()


class UiSaveValidationError(ValueError):
    """Raised when a UI-only save request or presentation diff violates policy."""

    def __init__(self, failures: list[dict[str, str]]) -> None:
        self.failures = failures[:_MAX_FAILURES]
        summary = "; ".join(f"{item['path']}: {item['message']}" for item in self.failures[:5])
        super().__init__(summary or "ui_save_invalid")


def _safe_label(text: Any, limit: int = 64) -> str:
    """Return a bounded, valid-UTF-8 printable token safe for JSON failure responses."""
    raw = str(text)
    cleaned: list[str] = []
    for ch in raw:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF or unicodedata.category(ch) in _REFUSED_TEXT_CATEGORIES:
            cleaned.append(f"\\u{code:04x}")
        else:
            cleaned.append(ch)
        if len(cleaned) >= limit:
            break
    return "".join(cleaned)[:limit]


def _fail(rule: str, path: str, message: str) -> dict[str, str]:
    return {"rule": rule, "path": _safe_label(path, 200), "message": _safe_label(message, 300)}


def _add_failure(failures: list[dict[str, str]], rule: str, path: str, message: str) -> bool:
    """Append a bounded failure; returns False once _MAX_FAILURES has been reached."""
    if len(failures) >= _MAX_FAILURES:
        return False
    failures.append(_fail(rule, path, message))
    return len(failures) < _MAX_FAILURES


def _default_budget_error(value: Any) -> str | None:
    """Verify composite default values stay within bounded node/key/string budgets."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    nodes = 0
    total_str_units = 0
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > _MAX_DEFAULT_NODES:
            return f"default exceeds maximum complexity of {_MAX_DEFAULT_NODES} JSON nodes"
        if depth > _MAX_JSON_DEPTH:
            return f"default nested deeper than {_MAX_JSON_DEPTH}"
        kind = type(node)
        if kind is str:
            units = _utf16_units(node)
            if units > _MAX_DEFAULT_STRING_UNITS:
                return f"default string exceeds maximum length of {_MAX_DEFAULT_STRING_UNITS} characters"
            total_str_units += units
            if total_str_units > _MAX_DEFAULT_STRING_UNITS * 4:
                return "default string content exceeds maximum size"
        elif kind is list:
            if len(node) > _MAX_DEFAULT_ARRAY_ITEMS:
                return f"default array exceeds maximum of {_MAX_DEFAULT_ARRAY_ITEMS} items"
            if nodes + len(node) > _MAX_DEFAULT_NODES:
                return f"default exceeds maximum complexity of {_MAX_DEFAULT_NODES} JSON nodes"
            stack.extend((item, depth + 1) for item in node)
        elif kind is dict:
            if len(node) > _MAX_DEFAULT_DICT_KEYS:
                return f"default object exceeds maximum of {_MAX_DEFAULT_DICT_KEYS} keys"
            if nodes + len(node) > _MAX_DEFAULT_NODES:
                return f"default exceeds maximum complexity of {_MAX_DEFAULT_NODES} JSON nodes"
            stack.extend((val, depth + 1) for val in node.values())
    return None


def _enum_identity_set(options: list[Any]) -> set[Any]:
    identities: set[Any] = set()
    for option in options:
        opt_id = _json_identity(option)
        if opt_id is not _UNCLASSIFIABLE:
            identities.add(opt_id)
    return identities


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _has_lone_surrogate(text: str) -> bool:
    try:
        text.encode("utf-8")
        return False
    except UnicodeEncodeError:
        return True


def _printable_text(value: Any, *, min_units: int, max_units: int, allow_blank: bool = False) -> bool:
    if not isinstance(value, str) or _has_lone_surrogate(value):
        return False
    units = _utf16_units(value)
    if units < min_units or units > max_units:
        return False
    if not allow_blank and value.strip() == "":
        return False
    return not any(unicodedata.category(ch) in _REFUSED_TEXT_CATEGORIES for ch in value)


def _is_safe_int(value: Any) -> bool:
    return type(value) is int and _MIN_SAFE_INT <= value <= _MAX_SAFE_INT


def _json_identity(value: Any, depth: int = 0) -> Any:
    """Exact JSON-typed hashable comparison key where True != 1 and 1 != 1.0."""
    if depth > _MAX_JSON_DEPTH:
        return _UNCLASSIFIABLE
    kind = type(value)
    if value is None or kind is bool or kind is int or kind is str:
        return (kind.__name__, value)
    if kind is float:
        return ("float", repr(value))
    if kind is list:
        items = [_json_identity(item, depth + 1) for item in value]
        if any(item is _UNCLASSIFIABLE for item in items):
            return _UNCLASSIFIABLE
        return ("list", tuple(items))
    if kind is dict:
        if any(type(key) is not str for key in value):
            return _UNCLASSIFIABLE
        items = [(key, _json_identity(item, depth + 1)) for key, item in value.items()]
        if any(item is _UNCLASSIFIABLE for _, item in items):
            return _UNCLASSIFIABLE
        return ("dict", tuple(sorted(items, key=lambda pair: pair[0])))
    return _UNCLASSIFIABLE


def json_equal(left: Any, right: Any, *, depth: int = 0) -> bool:
    """Exact JSON equality with O(1) type/length short-circuit (True != 1, 1 != 1.0)."""
    if depth > _MAX_JSON_DEPTH:
        return False
    kind = type(left)
    if kind is not type(right):
        return False
    if left is None or kind is bool or kind is int or kind is str:
        return left == right
    if kind is float:
        return repr(left) == repr(right)
    if kind is list:
        if len(left) != len(right):
            return False
        return all(json_equal(a, b, depth=depth + 1) for a, b in zip(left, right))
    if kind is dict:
        if len(left) != len(right):
            return False
        for key, val in left.items():
            if type(key) is not str or key not in right:
                return False
            if not json_equal(val, right[key], depth=depth + 1):
                return False
        return True
    return False


def strict_parse_json_object(
    raw: bytes,
    *,
    max_depth: int = _MAX_JSON_DEPTH,
    max_nodes: int = _MAX_JSON_NODES,
    root_path: str = "$",
) -> dict[str, Any]:
    """Parse UTF-8 JSON object bytes, failing closed on BOM, dup keys, NaN, surrogates, depth, or node budget."""
    if raw[:3] == b"\xef\xbb\xbf":
        raise UiSaveValidationError([_fail("parse", root_path, "UTF-8 BOM is not allowed")])
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UiSaveValidationError([_fail("parse", root_path, "body must be valid UTF-8")]) from exc

    seen_pairs = 0

    def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal seen_pairs
        seen_pairs += len(pairs)
        if seen_pairs > max_nodes:
            raise ValueError(f"JSON exceeds maximum of {max_nodes} nodes")
        result: dict[str, Any] = {}
        for key, value in pairs:
            if _has_lone_surrogate(key):
                raise ValueError("lone Unicode surrogate in JSON key")
            if key in result:
                raise ValueError(f"duplicate key '{_safe_label(key)}'")
            result[key] = value
        return result

    def _no_constants(_token: str) -> Any:
        raise ValueError("non-finite JSON number is not allowed")

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constants,
        )
    except (ValueError, RecursionError) as exc:
        raise UiSaveValidationError([_fail("parse", root_path, f"invalid JSON: {_safe_label(exc, 200)}")]) from exc

    if not isinstance(parsed, dict):
        raise UiSaveValidationError([_fail("parse", root_path, "expected a JSON object")])

    stack: list[tuple[Any, int]] = [(parsed, 0)]
    nodes = 0
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes:
            raise UiSaveValidationError([_fail("parse", root_path, f"JSON exceeds maximum of {max_nodes} nodes")])
        if depth > max_depth:
            raise UiSaveValidationError([_fail("parse", root_path, f"JSON nested deeper than {max_depth}")])
        if isinstance(node, str):
            if _has_lone_surrogate(node):
                raise UiSaveValidationError([_fail("parse", root_path, "lone Unicode surrogate is not allowed")])
        elif isinstance(node, dict):
            if nodes + len(node) > max_nodes:
                raise UiSaveValidationError([_fail("parse", root_path, f"JSON exceeds maximum of {max_nodes} nodes")])
            stack.extend((val, depth + 1) for val in node.values())
        elif isinstance(node, list):
            if nodes + len(node) > max_nodes:
                raise UiSaveValidationError([_fail("parse", root_path, f"JSON exceeds maximum of {max_nodes} nodes")])
            stack.extend((val, depth + 1) for val in node)
    return parsed


def parse_ui_save_request(raw: bytes) -> dict[str, Any]:
    """Validate the closed HTTP request envelope for POST /api/author/stages/{id}/ui-save."""
    body = strict_parse_json_object(raw, root_path="request")
    failures: list[dict[str, str]] = []
    for key in sorted(body):
        if key not in UI_SAVE_REQUEST_KEYS:
            if len(failures) >= _MAX_FAILURES:
                break
            safe_key = _safe_label(key)
            failures.append(_fail(
                "unknown_field", safe_key,
                f"unknown request field '{safe_key}'; client may supply only tool_json and parent concurrency fields",
            ))
    tool_json = body.get("tool_json")
    if not isinstance(tool_json, dict) and len(failures) < _MAX_FAILURES:
        failures.append(_fail("invalid_field", "tool_json", "tool_json must be a JSON object"))
    expected_commit = body.get("expected_parent_commit")
    if (not isinstance(expected_commit, str) or not _SHA40_RE.fullmatch(expected_commit)) and len(failures) < _MAX_FAILURES:
        failures.append(_fail(
            "invalid_field", "expected_parent_commit",
            "expected_parent_commit must be a 40-character lowercase hex commit SHA",
        ))
    expected_version = body.get("expected_parent_version")
    if expected_version is not None and len(failures) < _MAX_FAILURES:
        if not isinstance(expected_version, str) or not _SEMVER_RE.fullmatch(expected_version):
            failures.append(_fail(
                "invalid_field", "expected_parent_version",
                "expected_parent_version must be strict semver X.Y.Z",
            ))
    idem = body.get("idempotency_key")
    if idem is not None and len(failures) < _MAX_FAILURES:
        if not isinstance(idem, str) or not idem.strip() or len(idem) > 128:
            failures.append(_fail(
                "invalid_field", "idempotency_key",
                "idempotency_key must be a non-empty string of at most 128 characters",
            ))
    if failures:
        raise UiSaveValidationError(failures[:_MAX_FAILURES])
    return {
        "tool_json": tool_json,
        "expected_parent_commit": expected_commit,
        "expected_parent_version": expected_version,
        "idempotency_key": idem.strip() if isinstance(idem, str) else None,
    }


def bump_patch_version(version: str) -> str:
    """Return strict semver X.Y.(Z+1) from parent strict semver X.Y.Z."""
    match = _SEMVER_RE.fullmatch(version or "")
    if match is None:
        raise ValueError(f"parent version is not strict semver: {version!r}")
    major, minor, patch = (int(part) for part in match.groups())
    return f"{major}.{minor}.{patch + 1}"


def parse_semver(version: Any) -> tuple[int, int, int] | None:
    if not isinstance(version, str):
        return None
    match = _SEMVER_RE.fullmatch(version)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _inferred_widget(prop: Mapping[str, Any]) -> str:
    items = prop.get("items") if isinstance(prop.get("items"), Mapping) else None
    if prop.get("type") == "boolean":
        return "checkbox"
    if isinstance(prop.get("enum"), list):
        return "dropdown"
    if prop.get("type") == "array" and items is not None and isinstance(items.get("enum"), list):
        return "multiselect"
    if prop.get("type") in ("number", "integer"):
        return "number"
    return "text"


def _allowed_types(prop: Mapping[str, Any]) -> tuple[str, ...]:
    prop_type = prop.get("type")
    if isinstance(prop_type, str):
        return (prop_type,)
    if isinstance(prop_type, list) and all(isinstance(t, str) for t in prop_type):
        return tuple(prop_type)
    return ()


def _matches_json_type(value: Any, json_type: str) -> bool:
    if json_type == "null":
        return value is None
    if json_type == "boolean":
        return type(value) is bool
    if json_type == "integer":
        return _is_safe_int(value)
    if json_type == "number":
        # V15 keeps CAD tool.json whole-numbered (PackageValidator.cs + CanonicalJson.cs).
        return _is_safe_int(value)
    if json_type == "string":
        return type(value) is str
    if json_type == "array":
        return type(value) is list
    if json_type == "object":
        return type(value) is dict
    return False


def _validate_default(
    prop_name: str,
    prop: Mapping[str, Any],
    widget: str,
    failures: list[dict[str, str]],
    *,
    default_changed: bool,
    bounds_changed: bool,
    widget_changed: bool,
) -> None:
    if "default" not in prop or len(failures) >= _MAX_FAILURES:
        return
    if not (default_changed or bounds_changed or widget_changed):
        return
    path = f"params.properties.{_safe_label(prop_name)}.default"
    value = prop["default"]
    types = _allowed_types(prop)
    if default_changed and types:
        if isinstance(value, float):
            _add_failure(failures, "V15", path, "default must be a whole integer (V15 forbids non-integer numbers in tool.json)")
            return
        if not any(_matches_json_type(value, t) for t in types):
            _add_failure(
                failures, "invalid_default", path,
                f"default does not match parameter type {' | '.join(types)}",
            )
            return

    # Enforce hard size/node caps BEFORE enum hashing or per-item checks (M1 / N1).
    if default_changed:
        val_kind = type(value)
        if val_kind is str:
            if _utf16_units(value) > _MAX_DEFAULT_STRING_UNITS:
                _add_failure(
                    failures, "invalid_default", path,
                    f"default string exceeds maximum length of {_MAX_DEFAULT_STRING_UNITS} characters",
                )
                return
        elif val_kind is list:
            if len(value) > _MAX_DEFAULT_ARRAY_ITEMS:
                _add_failure(
                    failures, "invalid_default", path,
                    f"default array exceeds maximum of {_MAX_DEFAULT_ARRAY_ITEMS} items",
                )
                return
            budget_err = _default_budget_error(value)
            if budget_err is not None:
                _add_failure(failures, "invalid_default", path, budget_err)
                return
        elif val_kind is dict:
            if len(value) > _MAX_DEFAULT_DICT_KEYS:
                _add_failure(
                    failures, "invalid_default", path,
                    f"default object exceeds maximum of {_MAX_DEFAULT_DICT_KEYS} keys",
                )
                return
            budget_err = _default_budget_error(value)
            if budget_err is not None:
                _add_failure(failures, "invalid_default", path, budget_err)
                return

    if default_changed and "enum" in prop and isinstance(prop["enum"], list):
        value_id = _json_identity(value)
        if value_id is _UNCLASSIFIABLE or value_id not in _enum_identity_set(prop["enum"]):
            _add_failure(failures, "invalid_default", path, "default must be one of the parameter's enum values")
    if (default_changed or bounds_changed) and _is_safe_int(value):
        lo = prop.get("minimum")
        hi = prop.get("maximum")
        ex_lo = prop.get("exclusiveMinimum")
        ex_hi = prop.get("exclusiveMaximum")
        if _is_safe_int(lo) and value < lo:
            _add_failure(failures, "invalid_default", path, f"default {value} is less than minimum {lo}")
        if _is_safe_int(hi) and value > hi:
            _add_failure(failures, "invalid_default", path, f"default {value} is greater than maximum {hi}")
        if _is_safe_int(ex_lo) and value <= ex_lo:
            _add_failure(failures, "invalid_default", path, f"default {value} must be greater than exclusiveMinimum {ex_lo}")
        if _is_safe_int(ex_hi) and value >= ex_hi:
            _add_failure(failures, "invalid_default", path, f"default {value} must be less than exclusiveMaximum {ex_hi}")
    if default_changed and type(value) is str:
        # Never run unbounded regexes server-side (M1).
        min_len = prop.get("minLength")
        max_len = prop.get("maxLength")
        if type(min_len) is int and len(value) < min_len:
            _add_failure(failures, "invalid_default", path, f"default length is less than minLength {min_len}")
        if type(max_len) is int and len(value) > max_len:
            _add_failure(failures, "invalid_default", path, f"default length exceeds maxLength {max_len}")
    if default_changed and type(value) is list:
        max_items = prop.get("maxItems")
        if type(max_items) is int and len(value) > max_items:
            _add_failure(failures, "invalid_default", path, f"default exceeds maxItems {max_items} entries")
            return
        min_items = prop.get("minItems")
        if type(min_items) is int and len(value) < min_items:
            _add_failure(failures, "invalid_default", path, f"default has fewer than minItems {min_items} entries")
        item_ids: list[Any] | None = None
        if prop.get("uniqueItems") is True:
            seen_ids: set[Any] = set()
            item_ids = []
            for item in value:
                item_id = _json_identity(item)
                if item_id is _UNCLASSIFIABLE:
                    _add_failure(failures, "invalid_default", path, "default contains an unsupported array item")
                    return
                if item_id in seen_ids:
                    _add_failure(failures, "invalid_default", path, "default contains duplicate items while uniqueItems is true")
                    break
                seen_ids.add(item_id)
                item_ids.append(item_id)
        items_schema = prop.get("items")
        if isinstance(items_schema, Mapping):
            item_types = _allowed_types(items_schema)
            item_enum = items_schema.get("enum") if isinstance(items_schema.get("enum"), list) else None
            item_enum_ids = _enum_identity_set(item_enum) if item_enum is not None else None
            for idx, item in enumerate(value):
                item_path = f"{path}[{idx}]"
                if isinstance(item, float):
                    _add_failure(failures, "V15", item_path, "array default items must be whole integers (V15)")
                    break
                if item_types and not any(_matches_json_type(item, t) for t in item_types):
                    _add_failure(failures, "invalid_default", item_path, "default item does not match items.type")
                    break
                if item_enum_ids is not None:
                    item_id = item_ids[idx] if (item_ids is not None and idx < len(item_ids)) else _json_identity(item)
                    if item_id is _UNCLASSIFIABLE or item_id not in item_enum_ids:
                        _add_failure(failures, "invalid_default", item_path, "default item is not in items.enum")
                        break
    if default_changed or widget_changed:
        if widget == "color" and not (_is_safe_int(value) and 0 <= value <= 256):
            _add_failure(failures, "invalid_default", path, "color default must be an integer in 0..256")
        elif widget == "lineweight" and not (_is_safe_int(value) and value in LINEWEIGHTS):
            _add_failure(failures, "invalid_default", path, "lineweight default must be a supported AutoCAD lineweight")


def _key_changed(parent_map: Mapping[str, Any], merged_map: Mapping[str, Any], key: str) -> bool:
    if key not in merged_map:
        return False
    return key not in parent_map or not json_equal(parent_map[key], merged_map[key])


def _key_differs(parent_map: Mapping[str, Any], merged_map: Mapping[str, Any], key: str) -> bool:
    if (key in parent_map) != (key in merged_map):
        return True
    return key in merged_map and not json_equal(parent_map[key], merged_map[key])


def _validate_param_presentation(
    prop_name: str,
    parent_prop: Mapping[str, Any],
    merged_prop: Mapping[str, Any],
    failures: list[dict[str, str]],
) -> None:
    if len(failures) >= _MAX_FAILURES:
        return
    base = f"params.properties.{_safe_label(prop_name)}"
    is_host_input = "x-leaf-pick" in parent_prop or POINT_KEYWORD in parent_prop
    prop_types = _allowed_types(parent_prop)
    is_numeric = bool(prop_types) and all(t in ("number", "integer") for t in prop_types)

    if is_host_input:
        for key in sorted(_HOST_INPUT_DISALLOWED_KEYS):
            if len(failures) >= _MAX_FAILURES:
                return
            if _key_changed(parent_prop, merged_prop, key):
                _add_failure(
                    failures, "invalid_presentation", f"{base}.{key}",
                    f"{key} is not allowed on a host pick/point input",
                )

    if _key_changed(parent_prop, merged_prop, "title") and not _printable_text(
        merged_prop["title"], min_units=1, max_units=_MAX_TITLE_UNITS,
    ):
        _add_failure(
            failures, "invalid_presentation", f"{base}.title",
            f"title must be 1..{_MAX_TITLE_UNITS} printable characters",
        )
    if _key_changed(parent_prop, merged_prop, "description") and not _printable_text(
        merged_prop["description"], min_units=0, max_units=_MAX_DESCRIPTION_UNITS, allow_blank=True,
    ):
        _add_failure(
            failures, "invalid_presentation", f"{base}.description",
            f"description must be at most {_MAX_DESCRIPTION_UNITS} printable characters",
        )

    widget_changed = _key_differs(parent_prop, merged_prop, "x-leaf-widget")
    requested_widget = merged_prop.get("x-leaf-widget")
    widget = _inferred_widget(merged_prop)
    if "x-leaf-widget" in merged_prop:
        if isinstance(requested_widget, str) and requested_widget in WIDGET_TYPES:
            widget = requested_widget
        if _key_changed(parent_prop, merged_prop, "x-leaf-widget"):
            if not isinstance(requested_widget, str) or requested_widget not in WIDGET_TYPES:
                _add_failure(
                    failures, "invalid_widget", f"{base}.x-leaf-widget",
                    f"unknown x-leaf-widget '{_safe_label(requested_widget)}'",
                )
            else:
                allowed = WIDGET_TYPES[widget]
                if not (isinstance(parent_prop.get("type"), str) and parent_prop["type"] in allowed):
                    _add_failure(
                        failures, "invalid_widget", f"{base}.x-leaf-widget",
                        f"widget {widget!r} is incompatible with parameter type {parent_prop.get('type')!r}",
                    )

    min_changed = _key_changed(parent_prop, merged_prop, "minimum")
    max_changed = _key_changed(parent_prop, merged_prop, "maximum")
    bounds_changed = _key_differs(parent_prop, merged_prop, "minimum") or _key_differs(
        parent_prop, merged_prop, "maximum"
    )
    for bound_key, changed in (("minimum", min_changed), ("maximum", max_changed)):
        if bound_key not in merged_prop or not (changed or (widget_changed and widget == "slider")):
            continue
        if not is_numeric:
            _add_failure(
                failures, "invalid_bounds", f"{base}.{bound_key}",
                f"{bound_key} is only valid on number or integer parameters",
            )
            continue
        bound_val = merged_prop[bound_key]
        if isinstance(bound_val, float):
            _add_failure(failures, "V15", f"{base}.{bound_key}", f"{bound_key} must be a whole integer (V15)")
        elif not _is_safe_int(bound_val):
            _add_failure(failures, "invalid_bounds", f"{base}.{bound_key}", f"{bound_key} must be a safe integer")

    lo = merged_prop.get("minimum")
    hi = merged_prop.get("maximum")
    if bounds_changed or (widget_changed and widget == "slider"):
        if _is_safe_int(lo) and _is_safe_int(hi) and lo > hi:
            _add_failure(failures, "invalid_bounds", f"{base}.minimum", f"minimum ({lo}) must be <= maximum ({hi})")
        ex_lo = parent_prop.get("exclusiveMinimum")
        ex_hi = parent_prop.get("exclusiveMaximum")
        if _is_safe_int(lo) and _is_safe_int(ex_hi) and lo >= ex_hi:
            _add_failure(failures, "invalid_bounds", f"{base}.minimum", f"minimum ({lo}) must be < exclusiveMaximum ({ex_hi})")
        if _is_safe_int(ex_lo) and _is_safe_int(hi) and ex_lo >= hi:
            _add_failure(failures, "invalid_bounds", f"{base}.maximum", f"maximum ({hi}) must be > exclusiveMinimum ({ex_lo})")

    if _key_changed(parent_prop, merged_prop, "x-leaf-step"):
        step = merged_prop["x-leaf-step"]
        if not is_numeric:
            _add_failure(failures, "invalid_step", f"{base}.x-leaf-step", "x-leaf-step is only valid on numeric parameters")
        elif isinstance(step, float):
            _add_failure(failures, "V15", f"{base}.x-leaf-step", "x-leaf-step must be a positive whole integer (V15)")
        elif not (_is_safe_int(step) and step > 0):
            _add_failure(failures, "invalid_step", f"{base}.x-leaf-step", "x-leaf-step must be an integer > 0")

    if _key_changed(parent_prop, merged_prop, "x-leaf-precision"):
        prec = merged_prop["x-leaf-precision"]
        if not is_numeric:
            _add_failure(
                failures, "invalid_precision", f"{base}.x-leaf-precision",
                "x-leaf-precision is only valid on numeric parameters",
            )
        elif not (type(prec) is int and 0 <= prec <= _MAX_PRECISION):
            _add_failure(
                failures, "invalid_precision", f"{base}.x-leaf-precision",
                f"x-leaf-precision must be an integer in 0..{_MAX_PRECISION}",
            )

    unit_changed = _key_changed(parent_prop, merged_prop, "x-leaf-unit")
    if "x-leaf-unit" in merged_prop and (unit_changed or (widget_changed and widget == "length")):
        unit = merged_prop["x-leaf-unit"]
        if not is_numeric:
            _add_failure(failures, "invalid_unit", f"{base}.x-leaf-unit", "x-leaf-unit is only valid on numeric parameters")
        elif widget == "length":
            if not (isinstance(unit, str) and unit in LENGTH_UNITS):
                _add_failure(
                    failures, "invalid_unit", f"{base}.x-leaf-unit",
                    f"length x-leaf-unit must be one of: {', '.join(LENGTH_UNITS)}",
                )
        elif not _printable_text(unit, min_units=1, max_units=_MAX_UNIT_UNITS):
            _add_failure(
                failures, "invalid_unit", f"{base}.x-leaf-unit",
                f"x-leaf-unit must be 1..{_MAX_UNIT_UNITS} printable characters",
            )

    if _key_changed(parent_prop, merged_prop, "x-leaf-enum-names"):
        enum_names = merged_prop["x-leaf-enum-names"]
        enum_vals = parent_prop.get("enum")
        if not isinstance(enum_vals, list):
            _add_failure(
                failures, "invalid_enum_names", f"{base}.x-leaf-enum-names",
                "x-leaf-enum-names requires enum on the same parameter",
            )
        elif (
            not isinstance(enum_names, list)
            or len(enum_names) != len(enum_vals)
            or not all(_printable_text(n, min_units=1, max_units=_MAX_ENUM_NAME_UNITS) for n in enum_names)
        ):
            _add_failure(
                failures, "invalid_enum_names", f"{base}.x-leaf-enum-names",
                f"x-leaf-enum-names must list {len(enum_vals)} printable strings, one per enum value",
            )

    if widget == "slider" and (widget_changed or bounds_changed):
        if not (_is_safe_int(lo) and _is_safe_int(hi)):
            _add_failure(failures, "invalid_widget", f"{base}.x-leaf-widget", "slider requires both minimum and maximum")
        elif hi - lo <= 0 or hi - lo > SLIDER_MAX_SPAN:
            _add_failure(
                failures, "invalid_widget", f"{base}.x-leaf-widget",
                f"slider requires 1 <= maximum - minimum <= {SLIDER_MAX_SPAN}",
            )

    _validate_default(
        prop_name,
        merged_prop,
        widget,
        failures,
        default_changed=_key_changed(parent_prop, merged_prop, "default"),
        bounds_changed=bounds_changed,
        widget_changed=widget_changed,
    )


def _validate_params_level_presentation(
    parent_params: Mapping[str, Any],
    merged_params: Mapping[str, Any],
    parent_props: Mapping[str, Any],
    failures: list[dict[str, str]],
) -> None:
    if len(failures) >= _MAX_FAILURES:
        return
    prop_names = set(parent_props)
    point_inputs = {
        name for name, prop in parent_props.items()
        if isinstance(prop, Mapping) and POINT_KEYWORD in prop
    }
    pick_inputs = {
        name for name, prop in parent_props.items()
        if isinstance(prop, Mapping) and "x-leaf-pick" in prop
    }

    if _key_changed(parent_params, merged_params, "x-leaf-order") and len(failures) < _MAX_FAILURES:
        order = merged_params["x-leaf-order"]
        if not isinstance(order, list) or not all(isinstance(n, str) for n in order):
            _add_failure(failures, "invalid_order", "params.x-leaf-order", "x-leaf-order must be a list of parameter names")
        else:
            seen: set[str] = set()
            for name in order:
                if len(failures) >= _MAX_FAILURES:
                    break
                if name not in prop_names:
                    _add_failure(failures, "invalid_order", "params.x-leaf-order", f"unknown parameter '{_safe_label(name)}'")
                elif name in seen:
                    _add_failure(failures, "invalid_order", "params.x-leaf-order", f"duplicate parameter '{_safe_label(name)}'")
                seen.add(name)

    if _key_changed(parent_params, merged_params, "x-leaf-sections") and len(failures) < _MAX_FAILURES:
        sections = merged_params["x-leaf-sections"]
        if not isinstance(sections, list):
            _add_failure(failures, "invalid_sections", "params.x-leaf-sections", "x-leaf-sections must be a list of section objects")
        else:
            listed: set[str] = set()
            for idx, section in enumerate(sections):
                if len(failures) >= _MAX_FAILURES:
                    break
                path = f"params.x-leaf-sections[{idx}]"
                if not isinstance(section, Mapping):
                    _add_failure(failures, "invalid_sections", path, "each section must be an object")
                    continue
                for key in sorted(section):
                    if len(failures) >= _MAX_FAILURES:
                        break
                    if key not in _SECTION_KEYS:
                        safe_k = _safe_label(key)
                        _add_failure(failures, "unknown_key", f"{path}.{safe_k}", f"unknown section key '{safe_k}'")
                if not _printable_text(section.get("title"), min_units=1, max_units=_MAX_SECTION_TITLE_UNITS):
                    _add_failure(
                        failures, "invalid_sections", f"{path}.title",
                        f"section title must be 1..{_MAX_SECTION_TITLE_UNITS} printable characters",
                    )
                sec_params = section.get("params")
                if not isinstance(sec_params, list) or not all(isinstance(n, str) for n in sec_params):
                    _add_failure(failures, "invalid_sections", f"{path}.params", "section params must be a list of parameter names")
                    continue
                for name in sec_params:
                    if len(failures) >= _MAX_FAILURES:
                        break
                    if name not in prop_names:
                        _add_failure(failures, "invalid_sections", f"{path}.params", f"unknown parameter '{_safe_label(name)}'")
                    elif name in listed:
                        _add_failure(failures, "invalid_sections", f"{path}.params", f"parameter '{_safe_label(name)}' listed in multiple sections")
                    listed.add(name)

    if _key_changed(parent_params, merged_params, UI_KEYWORD) and len(failures) < _MAX_FAILURES:
        ui = merged_params[UI_KEYWORD]
        path = f"params.{UI_KEYWORD}"
        if not isinstance(ui, Mapping):
            _add_failure(failures, "invalid_ui", path, "x-leaf-ui must be an object")
        else:
            for key in sorted(ui):
                if len(failures) >= _MAX_FAILURES:
                    break
                if key not in _UI_KEYS:
                    safe_k = _safe_label(key)
                    _add_failure(failures, "unknown_key", f"{path}.{safe_k}", f"unknown x-leaf-ui key '{safe_k}'")
            if not _printable_text(ui.get("action"), min_units=1, max_units=_MAX_ACTION_UNITS):
                _add_failure(
                    failures, "invalid_ui", f"{path}.action",
                    f"action must be 1..{_MAX_ACTION_UNITS} printable characters",
                )
            mode = ui.get("mode")
            if mode not in UI_MODES:
                _add_failure(failures, "invalid_ui", f"{path}.mode", f"mode must be one of: {', '.join(UI_MODES)}")
            if "point_param" in ui and (not isinstance(ui["point_param"], str) or ui["point_param"] not in point_inputs):
                _add_failure(
                    failures, "invalid_ui", f"{path}.point_param",
                    f"point_param must name an existing {POINT_KEYWORD} parameter",
                )
            if "pick_param" in ui and (not isinstance(ui["pick_param"], str) or ui["pick_param"] not in pick_inputs):
                _add_failure(
                    failures, "invalid_ui", f"{path}.pick_param",
                    "pick_param must name an existing x-leaf-pick parameter",
                )
            # Match package_check.interaction_failures exactly (L4): toggle accepts point_param or pick_param.
            if mode == "toggle" and "point_param" not in ui and "pick_param" not in ui:
                _add_failure(
                    failures, "invalid_ui", f"{path}.mode",
                    "mode 'toggle' requires point_param or pick_param",
                )


def validate_presentation_diff(
    parent_manifest: Mapping[str, Any],
    candidate_manifest: Mapping[str, Any],
    *,
    target: str = "branch",
) -> dict[str, Any]:
    """Validate that candidate_manifest differs from parent_manifest ONLY in allowlisted UI keys.

    Returns a fresh manifest reconstructed from ``parent_manifest`` with ONLY the
    validated presentation edits applied (defense in depth), keeping parent key
    order intact. Raises ``UiSaveValidationError`` with explicit field errors on
    any disallowed mutation, unknown key, or invalid presentation value.
    """
    if not isinstance(parent_manifest, Mapping) or not isinstance(candidate_manifest, Mapping):
        raise UiSaveValidationError([_fail("invalid_manifest", "$", "manifest must be a JSON object")])

    failures: list[dict[str, str]] = []

    # 1. Top-level keys outside "params" are strictly immutable; unknown keys are refused.
    parent_top = set(parent_manifest)
    cand_top = set(candidate_manifest)
    for key in sorted(cand_top - parent_top):
        if len(failures) >= _MAX_FAILURES:
            raise UiSaveValidationError(failures)
        safe_k = _safe_label(key)
        _add_failure(failures, "immutable_field", safe_k, f"cannot add top-level key '{safe_k}' in UI-only save")
    for key in sorted(parent_top - cand_top):
        if len(failures) >= _MAX_FAILURES:
            raise UiSaveValidationError(failures)
        safe_k = _safe_label(key)
        _add_failure(failures, "immutable_field", safe_k, f"cannot remove top-level key '{safe_k}' in UI-only save")
    for key in sorted(parent_top & cand_top):
        if key == "params":
            continue
        if len(failures) >= _MAX_FAILURES:
            raise UiSaveValidationError(failures)
        if not json_equal(parent_manifest[key], candidate_manifest[key]):
            safe_k = _safe_label(key)
            _add_failure(failures, "immutable_field", safe_k, f"top-level field '{safe_k}' cannot change in UI-only save")

    if len(failures) >= _MAX_FAILURES:
        raise UiSaveValidationError(failures)

    parent_params = parent_manifest.get("params")
    cand_params = candidate_manifest.get("params")
    if not isinstance(parent_params, Mapping) or not isinstance(cand_params, Mapping):
        _add_failure(failures, "invalid_params", "params", "params must be a JSON object")
        raise UiSaveValidationError(failures)

    # 2. params-level keys outside {"properties"} | PARAMS_LEVEL_PRESENTATION_KEYS are immutable.
    parent_param_keys = set(parent_params)
    cand_param_keys = set(cand_params)
    for key in sorted((parent_param_keys | cand_param_keys) - PARAMS_LEVEL_PRESENTATION_KEYS - {"properties"}):
        if len(failures) >= _MAX_FAILURES:
            raise UiSaveValidationError(failures)
        safe_k = _safe_label(key)
        path = f"params.{safe_k}"
        if key not in parent_param_keys:
            _add_failure(failures, "unknown_key", path, f"unknown or non-presentation params key '{safe_k}'")
        elif key not in cand_param_keys:
            _add_failure(failures, "immutable_field", path, f"params.{safe_k} cannot be removed in UI-only save")
        elif not json_equal(parent_params[key], cand_params[key]):
            _add_failure(failures, "immutable_field", path, f"params.{safe_k} cannot change in UI-only save")

    # 3. params.properties must preserve the exact set of parameter names.
    parent_has_props = "properties" in parent_params
    cand_has_props = "properties" in cand_params
    parent_props = parent_params.get("properties") if parent_has_props else {}
    cand_props = cand_params.get("properties") if cand_has_props else {}
    if not isinstance(parent_props, Mapping) or not isinstance(cand_props, Mapping):
        _add_failure(failures, "invalid_params", "params.properties", "params.properties must be a JSON object")
        raise UiSaveValidationError(failures)
    if not parent_has_props and cand_has_props and cand_props:
        _add_failure(failures, "immutable_field", "params.properties", "cannot add parameters in UI-only save")

    parent_names = set(parent_props)
    cand_names = set(cand_props)
    for added in sorted(cand_names - parent_names):
        if len(failures) >= _MAX_FAILURES:
            raise UiSaveValidationError(failures)
        safe_name = _safe_label(added)
        _add_failure(
            failures, "immutable_schema", f"params.properties.{safe_name}",
            f"cannot add or rename parameter '{safe_name}' in UI-only save",
        )
    for removed in sorted(parent_names - cand_names):
        if len(failures) >= _MAX_FAILURES:
            raise UiSaveValidationError(failures)
        safe_name = _safe_label(removed)
        _add_failure(
            failures, "immutable_schema", f"params.properties.{safe_name}",
            f"cannot remove or rename parameter '{safe_name}' in UI-only save",
        )

    if len(failures) >= _MAX_FAILURES:
        raise UiSaveValidationError(failures)

    # 4. Assemble shallow merged view for validation (no deepcopy until all checks pass, N1).
    merged_manifest = dict(parent_manifest)
    merged_params = dict(parent_params)

    for key in sorted(PARAMS_LEVEL_PRESENTATION_KEYS):
        if key in cand_params:
            merged_params[key] = cand_params[key]
        else:
            merged_params.pop(key, None)

    if parent_has_props:
        merged_props: dict[str, Any] = {}
        for name in parent_props:
            if len(failures) >= _MAX_FAILURES:
                raise UiSaveValidationError(failures)
            p_prop = parent_props[name]
            if name not in cand_props:
                continue
            c_prop = cand_props[name]
            safe_name = _safe_label(name)
            if not isinstance(p_prop, Mapping) or not isinstance(c_prop, Mapping):
                _add_failure(
                    failures, "invalid_params", f"params.properties.{safe_name}",
                    f"parameter '{safe_name}' schema must be a JSON object",
                )
                continue
            p_keys = set(p_prop)
            c_keys = set(c_prop)
            for key in sorted((p_keys | c_keys) - PARAM_PRESENTATION_KEYS):
                if len(failures) >= _MAX_FAILURES:
                    raise UiSaveValidationError(failures)
                safe_k = _safe_label(key)
                path = f"params.properties.{safe_name}.{safe_k}"
                if key not in p_keys:
                    _add_failure(
                        failures, "unknown_key", path,
                        f"unknown or non-presentation key '{safe_k}' on parameter '{safe_name}'",
                    )
                elif key not in c_keys:
                    _add_failure(
                        failures, "immutable_schema", path,
                        f"schema field '{safe_k}' on parameter '{safe_name}' cannot be removed in UI-only save",
                    )
                elif not json_equal(p_prop[key], c_prop[key]):
                    _add_failure(
                        failures, "immutable_schema", path,
                        f"schema field '{safe_k}' on parameter '{safe_name}' cannot change in UI-only save",
                    )
            rebuilt_prop = dict(p_prop)
            for key in sorted(PARAM_PRESENTATION_KEYS):
                if key in c_prop:
                    rebuilt_prop[key] = c_prop[key]
                else:
                    rebuilt_prop.pop(key, None)
            _validate_param_presentation(name, p_prop, rebuilt_prop, failures)
            merged_props[name] = rebuilt_prop
        merged_params["properties"] = merged_props

    _validate_params_level_presentation(parent_params, merged_params, parent_props, failures)

    if not failures:
        # Target-specific catalog diagnostics mirror check_branch_package exactly (L4).
        if target == "branch":
            failures.extend(widget_failures(merged_params))
            failures.extend(pick_failures(merged_params, parent_manifest.get("hosts")))
        failures.extend(interaction_failures(merged_params))

    if failures:
        raise UiSaveValidationError(failures[:_MAX_FAILURES])

    merged_manifest["params"] = merged_params
    return copy.deepcopy(merged_manifest)
