"""Pure presentation-only diff and schema validator for UI-only tool.json saves.

Enforces the S5 hard invariants without touching Git, SQLite, or any model:
- Only allowlisted presentation keys inside ``tool.json["params"]`` may change
  relative to the parent ``tool.json``.
- Parameter names (add/remove/rename), types, ``required`` flags, ``enum``
  values, host inputs (``x-leaf-pick`` / ``x-leaf-point``), and all top-level
  metadata (``name``, ``version``, ``entry``, ``capabilities``, ``hosts``,
  ``returns``, ``timeout_ms``, ``idempotent``, ``provenance``, ``review``,
  unknown keys) are strictly immutable.
- Every present/changed presentation value is checked for type, bounds,
  widget compatibility, V15 integer-only JSON, and Branch2025
  ``PackageValidator.cs`` closed key sets.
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
    MAX_FORM_CONTROLS,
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
_MAX_PRECISION = 10
_MAX_TITLE_UNITS = 120
_MAX_DESCRIPTION_UNITS = 500
_MAX_UNIT_UNITS = 16
_MAX_ENUM_NAME_UNITS = 120
_MAX_SECTION_TITLE_UNITS = 120
_MAX_ACTION_UNITS = 60

_UNCLASSIFIABLE = object()


class UiSaveValidationError(ValueError):
    """Raised when a UI-only save request or presentation diff violates policy."""

    def __init__(self, failures: list[dict[str, str]]) -> None:
        self.failures = failures
        summary = "; ".join(f"{item['path']}: {item['message']}" for item in failures[:5])
        super().__init__(summary or "ui_save_invalid")


def _fail(rule: str, path: str, message: str) -> dict[str, str]:
    return {"rule": rule, "path": path, "message": message}


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _printable_text(value: Any, *, min_units: int, max_units: int, allow_blank: bool = False) -> bool:
    if not isinstance(value, str):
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
    """Exact JSON-typed comparison key where True != 1 and 1 != 1.0."""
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


def json_equal(left: Any, right: Any) -> bool:
    left_id = _json_identity(left)
    right_id = _json_identity(right)
    if left_id is _UNCLASSIFIABLE or right_id is _UNCLASSIFIABLE:
        return False
    return left_id == right_id


def strict_parse_json_object(
    raw: bytes, *, max_depth: int = _MAX_JSON_DEPTH, root_path: str = "$",
) -> dict[str, Any]:
    """Parse UTF-8 JSON object bytes, failing closed on BOM, dup keys, NaN, or deep nesting."""
    if raw[:3] == b"\xef\xbb\xbf":
        raise UiSaveValidationError([_fail("parse", root_path, "UTF-8 BOM is not allowed")])
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UiSaveValidationError([_fail("parse", root_path, "body must be valid UTF-8")]) from exc

    def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key '{key}'")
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
        raise UiSaveValidationError([_fail("parse", root_path, f"invalid JSON: {exc}")]) from exc

    if not isinstance(parsed, dict):
        raise UiSaveValidationError([_fail("parse", root_path, "expected a JSON object")])

    stack: list[tuple[Any, int]] = [(parsed, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise UiSaveValidationError([_fail("parse", root_path, f"JSON nested deeper than {max_depth}")])
        if isinstance(node, dict):
            stack.extend((val, depth + 1) for val in node.values())
        elif isinstance(node, list):
            stack.extend((val, depth + 1) for val in node)
    return parsed


def parse_ui_save_request(raw: bytes) -> dict[str, Any]:
    """Validate the closed HTTP request envelope for POST /api/author/stages/{id}/ui-save."""
    body = strict_parse_json_object(raw, root_path="request")
    failures: list[dict[str, str]] = []
    for key in sorted(body):
        if key not in UI_SAVE_REQUEST_KEYS:
            failures.append(_fail(
                "unknown_field", key,
                f"unknown request field '{key}'; client may supply only tool_json and parent concurrency fields",
            ))
    tool_json = body.get("tool_json")
    if not isinstance(tool_json, dict):
        failures.append(_fail("invalid_field", "tool_json", "tool_json must be a JSON object"))
    expected_commit = body.get("expected_parent_commit")
    if not isinstance(expected_commit, str) or not _SHA40_RE.fullmatch(expected_commit):
        failures.append(_fail(
            "invalid_field", "expected_parent_commit",
            "expected_parent_commit must be a 40-character lowercase hex commit SHA",
        ))
    expected_version = body.get("expected_parent_version")
    if expected_version is not None:
        if not isinstance(expected_version, str) or not _SEMVER_RE.fullmatch(expected_version):
            failures.append(_fail(
                "invalid_field", "expected_parent_version",
                "expected_parent_version must be strict semver X.Y.Z",
            ))
    idem = body.get("idempotency_key")
    if idem is not None:
        if not isinstance(idem, str) or not idem.strip() or len(idem) > 128:
            failures.append(_fail(
                "invalid_field", "idempotency_key",
                "idempotency_key must be a non-empty string of at most 128 characters",
            ))
    if failures:
        raise UiSaveValidationError(failures)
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
    prop_name: str, prop: Mapping[str, Any], widget: str, failures: list[dict[str, str]],
) -> None:
    if "default" not in prop:
        return
    path = f"params.properties.{prop_name}.default"
    value = prop["default"]
    types = _allowed_types(prop)
    if types:
        if isinstance(value, float):
            failures.append(_fail("V15", path, "default must be a whole integer (V15 forbids non-integer numbers in tool.json)"))
            return
        if not any(_matches_json_type(value, t) for t in types):
            failures.append(_fail(
                "invalid_default", path,
                f"default does not match parameter type {' | '.join(types)}",
            ))
            return
    if "enum" in prop and isinstance(prop["enum"], list):
        if not any(json_equal(value, option) for option in prop["enum"]):
            failures.append(_fail("invalid_default", path, "default must be one of the parameter's enum values"))
    if _is_safe_int(value):
        lo = prop.get("minimum")
        hi = prop.get("maximum")
        ex_lo = prop.get("exclusiveMinimum")
        ex_hi = prop.get("exclusiveMaximum")
        if _is_safe_int(lo) and value < lo:
            failures.append(_fail("invalid_default", path, f"default {value} is less than minimum {lo}"))
        if _is_safe_int(hi) and value > hi:
            failures.append(_fail("invalid_default", path, f"default {value} is greater than maximum {hi}"))
        if _is_safe_int(ex_lo) and value <= ex_lo:
            failures.append(_fail("invalid_default", path, f"default {value} must be greater than exclusiveMinimum {ex_lo}"))
        if _is_safe_int(ex_hi) and value >= ex_hi:
            failures.append(_fail("invalid_default", path, f"default {value} must be less than exclusiveMaximum {ex_hi}"))
    if type(value) is str:
        min_len = prop.get("minLength")
        max_len = prop.get("maxLength")
        pattern = prop.get("pattern")
        if type(min_len) is int and len(value) < min_len:
            failures.append(_fail("invalid_default", path, f"default length is less than minLength {min_len}"))
        if type(max_len) is int and len(value) > max_len:
            failures.append(_fail("invalid_default", path, f"default length exceeds maxLength {max_len}"))
        if isinstance(pattern, str):
            try:
                if re.search(pattern, value) is None:
                    failures.append(_fail("invalid_default", path, "default does not match parameter pattern"))
            except re.error:
                pass
    if type(value) is list:
        min_items = prop.get("minItems")
        max_items = prop.get("maxItems")
        if type(min_items) is int and len(value) < min_items:
            failures.append(_fail("invalid_default", path, f"default has fewer than minItems {min_items} entries"))
        if type(max_items) is int and len(value) > max_items:
            failures.append(_fail("invalid_default", path, f"default exceeds maxItems {max_items} entries"))
        if prop.get("uniqueItems") is True:
            seen_ids = []
            for item in value:
                item_id = _json_identity(item)
                if item_id in seen_ids:
                    failures.append(_fail("invalid_default", path, "default contains duplicate items while uniqueItems is true"))
                    break
                seen_ids.append(item_id)
        items_schema = prop.get("items")
        if isinstance(items_schema, Mapping):
            item_types = _allowed_types(items_schema)
            item_enum = items_schema.get("enum") if isinstance(items_schema.get("enum"), list) else None
            for idx, item in enumerate(value):
                item_path = f"{path}[{idx}]"
                if isinstance(item, float):
                    failures.append(_fail("V15", item_path, "array default items must be whole integers (V15)"))
                    break
                if item_types and not any(_matches_json_type(item, t) for t in item_types):
                    failures.append(_fail("invalid_default", item_path, "default item does not match items.type"))
                    break
                if item_enum is not None and not any(json_equal(item, opt) for opt in item_enum):
                    failures.append(_fail("invalid_default", item_path, "default item is not in items.enum"))
                    break
    if widget == "color" and not (_is_safe_int(value) and 0 <= value <= 256):
        failures.append(_fail("invalid_default", path, "color default must be an integer in 0..256"))
    elif widget == "lineweight" and not (_is_safe_int(value) and value in LINEWEIGHTS):
        failures.append(_fail("invalid_default", path, "lineweight default must be a supported AutoCAD lineweight"))


def _validate_param_presentation(
    prop_name: str,
    parent_prop: Mapping[str, Any],
    merged_prop: Mapping[str, Any],
    failures: list[dict[str, str]],
) -> None:
    base = f"params.properties.{prop_name}"
    is_host_input = "x-leaf-pick" in parent_prop or POINT_KEYWORD in parent_prop
    prop_types = _allowed_types(parent_prop)
    is_numeric = bool(prop_types) and all(t in ("number", "integer") for t in prop_types)

    if is_host_input:
        for key in sorted(_HOST_INPUT_DISALLOWED_KEYS):
            if key in merged_prop and (key not in parent_prop or not json_equal(parent_prop[key], merged_prop[key])):
                failures.append(_fail(
                    "invalid_presentation", f"{base}.{key}",
                    f"{key} is not allowed on a host pick/point input",
                ))

    if "title" in merged_prop and not _printable_text(merged_prop["title"], min_units=1, max_units=_MAX_TITLE_UNITS):
        failures.append(_fail(
            "invalid_presentation", f"{base}.title",
            f"title must be 1..{_MAX_TITLE_UNITS} printable characters",
        ))
    if "description" in merged_prop and not _printable_text(
        merged_prop["description"], min_units=0, max_units=_MAX_DESCRIPTION_UNITS, allow_blank=True,
    ):
        failures.append(_fail(
            "invalid_presentation", f"{base}.description",
            f"description must be at most {_MAX_DESCRIPTION_UNITS} printable characters",
        ))

    requested_widget = merged_prop.get("x-leaf-widget")
    widget = _inferred_widget(merged_prop)
    if "x-leaf-widget" in merged_prop:
        if not isinstance(requested_widget, str) or requested_widget not in WIDGET_TYPES:
            failures.append(_fail(
                "invalid_widget", f"{base}.x-leaf-widget",
                f"unknown x-leaf-widget {requested_widget!r}",
            ))
        else:
            widget = requested_widget
            allowed = WIDGET_TYPES[widget]
            if not (isinstance(parent_prop.get("type"), str) and parent_prop["type"] in allowed):
                failures.append(_fail(
                    "invalid_widget", f"{base}.x-leaf-widget",
                    f"widget {widget!r} is incompatible with parameter type {parent_prop.get('type')!r}",
                ))

    for bound_key in ("minimum", "maximum"):
        if bound_key not in merged_prop:
            continue
        if not is_numeric:
            failures.append(_fail(
                "invalid_bounds", f"{base}.{bound_key}",
                f"{bound_key} is only valid on number or integer parameters",
            ))
            continue
        bound_val = merged_prop[bound_key]
        if isinstance(bound_val, float):
            failures.append(_fail("V15", f"{base}.{bound_key}", f"{bound_key} must be a whole integer (V15)"))
        elif not _is_safe_int(bound_val):
            failures.append(_fail("invalid_bounds", f"{base}.{bound_key}", f"{bound_key} must be a safe integer"))

    lo = merged_prop.get("minimum")
    hi = merged_prop.get("maximum")
    if _is_safe_int(lo) and _is_safe_int(hi) and lo > hi:
        failures.append(_fail("invalid_bounds", f"{base}.minimum", f"minimum ({lo}) must be <= maximum ({hi})"))
    ex_lo = parent_prop.get("exclusiveMinimum")
    ex_hi = parent_prop.get("exclusiveMaximum")
    if _is_safe_int(lo) and _is_safe_int(ex_hi) and lo >= ex_hi:
        failures.append(_fail("invalid_bounds", f"{base}.minimum", f"minimum ({lo}) must be < exclusiveMaximum ({ex_hi})"))
    if _is_safe_int(ex_lo) and _is_safe_int(hi) and ex_lo >= hi:
        failures.append(_fail("invalid_bounds", f"{base}.maximum", f"maximum ({hi}) must be > exclusiveMinimum ({ex_lo})"))

    if "x-leaf-step" in merged_prop:
        step = merged_prop["x-leaf-step"]
        if not is_numeric:
            failures.append(_fail("invalid_step", f"{base}.x-leaf-step", "x-leaf-step is only valid on numeric parameters"))
        elif isinstance(step, float):
            failures.append(_fail("V15", f"{base}.x-leaf-step", "x-leaf-step must be a positive whole integer (V15)"))
        elif not (_is_safe_int(step) and step > 0):
            failures.append(_fail("invalid_step", f"{base}.x-leaf-step", "x-leaf-step must be an integer > 0"))

    if "x-leaf-precision" in merged_prop:
        prec = merged_prop["x-leaf-precision"]
        if not is_numeric:
            failures.append(_fail(
                "invalid_precision", f"{base}.x-leaf-precision",
                "x-leaf-precision is only valid on numeric parameters",
            ))
        elif not (type(prec) is int and 0 <= prec <= _MAX_PRECISION):
            failures.append(_fail(
                "invalid_precision", f"{base}.x-leaf-precision",
                f"x-leaf-precision must be an integer in 0..{_MAX_PRECISION}",
            ))

    if "x-leaf-unit" in merged_prop:
        unit = merged_prop["x-leaf-unit"]
        if not is_numeric:
            failures.append(_fail("invalid_unit", f"{base}.x-leaf-unit", "x-leaf-unit is only valid on numeric parameters"))
        elif widget == "length":
            if not (isinstance(unit, str) and unit in LENGTH_UNITS):
                failures.append(_fail(
                    "invalid_unit", f"{base}.x-leaf-unit",
                    f"length x-leaf-unit must be one of: {', '.join(LENGTH_UNITS)}",
                ))
        elif not _printable_text(unit, min_units=1, max_units=_MAX_UNIT_UNITS):
            failures.append(_fail(
                "invalid_unit", f"{base}.x-leaf-unit",
                f"x-leaf-unit must be 1..{_MAX_UNIT_UNITS} printable characters",
            ))

    if "x-leaf-enum-names" in merged_prop:
        enum_names = merged_prop["x-leaf-enum-names"]
        enum_vals = parent_prop.get("enum")
        if not isinstance(enum_vals, list):
            failures.append(_fail(
                "invalid_enum_names", f"{base}.x-leaf-enum-names",
                "x-leaf-enum-names requires enum on the same parameter",
            ))
        elif (
            not isinstance(enum_names, list)
            or len(enum_names) != len(enum_vals)
            or not all(_printable_text(n, min_units=1, max_units=_MAX_ENUM_NAME_UNITS) for n in enum_names)
        ):
            failures.append(_fail(
                "invalid_enum_names", f"{base}.x-leaf-enum-names",
                f"x-leaf-enum-names must list {len(enum_vals)} printable strings, one per enum value",
            ))

    if widget == "slider":
        if not (_is_safe_int(lo) and _is_safe_int(hi)):
            failures.append(_fail("invalid_widget", f"{base}.x-leaf-widget", "slider requires both minimum and maximum"))
        elif hi - lo <= 0 or hi - lo > SLIDER_MAX_SPAN:
            failures.append(_fail(
                "invalid_widget", f"{base}.x-leaf-widget",
                f"slider requires 1 <= maximum - minimum <= {SLIDER_MAX_SPAN}",
            ))

    _validate_default(prop_name, merged_prop, widget, failures)


def _validate_params_level_presentation(
    merged_params: Mapping[str, Any],
    parent_props: Mapping[str, Any],
    failures: list[dict[str, str]],
) -> None:
    prop_names = set(parent_props)
    host_inputs = {
        name for name, prop in parent_props.items()
        if isinstance(prop, Mapping) and ("x-leaf-pick" in prop or POINT_KEYWORD in prop)
    }
    point_inputs = {
        name for name, prop in parent_props.items()
        if isinstance(prop, Mapping) and POINT_KEYWORD in prop
    }
    pick_inputs = {
        name for name, prop in parent_props.items()
        if isinstance(prop, Mapping) and "x-leaf-pick" in prop
    }

    if "x-leaf-order" in merged_params:
        order = merged_params["x-leaf-order"]
        if not isinstance(order, list) or not all(isinstance(n, str) for n in order):
            failures.append(_fail("invalid_order", "params.x-leaf-order", "x-leaf-order must be a list of parameter names"))
        else:
            seen: set[str] = set()
            for name in order:
                if name not in prop_names:
                    failures.append(_fail("invalid_order", "params.x-leaf-order", f"unknown parameter '{name}'"))
                elif name in seen:
                    failures.append(_fail("invalid_order", "params.x-leaf-order", f"duplicate parameter '{name}'"))
                seen.add(name)

    if "x-leaf-sections" in merged_params:
        sections = merged_params["x-leaf-sections"]
        if not isinstance(sections, list):
            failures.append(_fail("invalid_sections", "params.x-leaf-sections", "x-leaf-sections must be a list of section objects"))
        else:
            listed: set[str] = set()
            for idx, section in enumerate(sections):
                path = f"params.x-leaf-sections[{idx}]"
                if not isinstance(section, Mapping):
                    failures.append(_fail("invalid_sections", path, "each section must be an object"))
                    continue
                for key in sorted(section):
                    if key not in _SECTION_KEYS:
                        failures.append(_fail("unknown_key", f"{path}.{key}", f"unknown section key '{key}'"))
                if not _printable_text(section.get("title"), min_units=1, max_units=_MAX_SECTION_TITLE_UNITS):
                    failures.append(_fail(
                        "invalid_sections", f"{path}.title",
                        f"section title must be 1..{_MAX_SECTION_TITLE_UNITS} printable characters",
                    ))
                sec_params = section.get("params")
                if not isinstance(sec_params, list) or not all(isinstance(n, str) for n in sec_params):
                    failures.append(_fail("invalid_sections", f"{path}.params", "section params must be a list of parameter names"))
                    continue
                for name in sec_params:
                    if name not in prop_names:
                        failures.append(_fail("invalid_sections", f"{path}.params", f"unknown parameter '{name}'"))
                    elif name in host_inputs:
                        failures.append(_fail("invalid_sections", f"{path}.params", f"host input '{name}' cannot be placed in a section"))
                    elif name in listed:
                        failures.append(_fail("invalid_sections", f"{path}.params", f"parameter '{name}' listed in multiple sections"))
                    listed.add(name)

    if UI_KEYWORD in merged_params:
        ui = merged_params[UI_KEYWORD]
        path = f"params.{UI_KEYWORD}"
        if not isinstance(ui, Mapping):
            failures.append(_fail("invalid_ui", path, "x-leaf-ui must be an object"))
        else:
            for key in sorted(ui):
                if key not in _UI_KEYS:
                    failures.append(_fail("unknown_key", f"{path}.{key}", f"unknown x-leaf-ui key '{key}'"))
            if not _printable_text(ui.get("action"), min_units=1, max_units=_MAX_ACTION_UNITS):
                failures.append(_fail(
                    "invalid_ui", f"{path}.action",
                    f"action must be 1..{_MAX_ACTION_UNITS} printable characters",
                ))
            mode = ui.get("mode")
            if mode not in UI_MODES:
                failures.append(_fail("invalid_ui", f"{path}.mode", f"mode must be one of: {', '.join(UI_MODES)}"))
            if "point_param" in ui and (not isinstance(ui["point_param"], str) or ui["point_param"] not in point_inputs):
                failures.append(_fail(
                    "invalid_ui", f"{path}.point_param",
                    f"point_param must name an existing {POINT_KEYWORD} parameter",
                ))
            if "pick_param" in ui and (not isinstance(ui["pick_param"], str) or ui["pick_param"] not in pick_inputs):
                failures.append(_fail(
                    "invalid_ui", f"{path}.pick_param",
                    "pick_param must name an existing x-leaf-pick parameter",
                ))
            # Match Branch2025 PackageValidator.cs UiSpec.TryParse: toggle requires an x-leaf-point input.
            if mode == "toggle" and "point_param" not in ui and not point_inputs:
                failures.append(_fail(
                    "invalid_ui", f"{path}.mode",
                    f"mode 'toggle' requires an {POINT_KEYWORD} parameter",
                ))


def validate_presentation_diff(
    parent_manifest: Mapping[str, Any],
    candidate_manifest: Mapping[str, Any],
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
        failures.append(_fail("immutable_field", key, f"cannot add top-level key '{key}' in UI-only save"))
    for key in sorted(parent_top - cand_top):
        failures.append(_fail("immutable_field", key, f"cannot remove top-level key '{key}' in UI-only save"))
    for key in sorted(parent_top & cand_top):
        if key == "params":
            continue
        if not json_equal(parent_manifest[key], candidate_manifest[key]):
            failures.append(_fail("immutable_field", key, f"top-level field '{key}' cannot change in UI-only save"))

    parent_params = parent_manifest.get("params")
    cand_params = candidate_manifest.get("params")
    if not isinstance(parent_params, Mapping) or not isinstance(cand_params, Mapping):
        failures.append(_fail("invalid_params", "params", "params must be a JSON object"))
        raise UiSaveValidationError(failures)

    # 2. params-level keys outside {"properties"} | PARAMS_LEVEL_PRESENTATION_KEYS are immutable.
    parent_param_keys = set(parent_params)
    cand_param_keys = set(cand_params)
    for key in sorted((parent_param_keys | cand_param_keys) - PARAMS_LEVEL_PRESENTATION_KEYS - {"properties"}):
        path = f"params.{key}"
        if key not in parent_param_keys:
            failures.append(_fail("unknown_key", path, f"unknown or non-presentation params key '{key}'"))
        elif key not in cand_param_keys:
            failures.append(_fail("immutable_field", path, f"params.{key} cannot be removed in UI-only save"))
        elif not json_equal(parent_params[key], cand_params[key]):
            failures.append(_fail("immutable_field", path, f"params.{key} cannot change in UI-only save"))

    # 3. params.properties must preserve the exact set of parameter names.
    parent_has_props = "properties" in parent_params
    cand_has_props = "properties" in cand_params
    parent_props = parent_params.get("properties") if parent_has_props else {}
    cand_props = cand_params.get("properties") if cand_has_props else {}
    if not isinstance(parent_props, Mapping) or not isinstance(cand_props, Mapping):
        failures.append(_fail("invalid_params", "params.properties", "params.properties must be a JSON object"))
        raise UiSaveValidationError(failures)
    if not parent_has_props and cand_has_props and cand_props:
        failures.append(_fail("immutable_field", "params.properties", "cannot add parameters in UI-only save"))

    parent_names = set(parent_props)
    cand_names = set(cand_props)
    for added in sorted(cand_names - parent_names):
        failures.append(_fail(
            "immutable_schema", f"params.properties.{added}",
            f"cannot add or rename parameter '{added}' in UI-only save",
        ))
    for removed in sorted(parent_names - cand_names):
        failures.append(_fail(
            "immutable_schema", f"params.properties.{removed}",
            f"cannot remove or rename parameter '{removed}' in UI-only save",
        ))

    # 4. Reconstruct merged params from parent (defense in depth) while diffing every property.
    merged_manifest = copy.deepcopy(dict(parent_manifest))
    merged_params = copy.deepcopy(dict(parent_params))

    for key in sorted(PARAMS_LEVEL_PRESENTATION_KEYS):
        if key in cand_params:
            merged_params[key] = copy.deepcopy(cand_params[key])
        else:
            merged_params.pop(key, None)

    if parent_has_props:
        merged_props: dict[str, Any] = {}
        for name in parent_props:
            p_prop = parent_props[name]
            if name not in cand_props:
                continue
            c_prop = cand_props[name]
            if not isinstance(p_prop, Mapping) or not isinstance(c_prop, Mapping):
                failures.append(_fail(
                    "invalid_params", f"params.properties.{name}",
                    f"parameter '{name}' schema must be a JSON object",
                ))
                continue
            p_keys = set(p_prop)
            c_keys = set(c_prop)
            for key in sorted((p_keys | c_keys) - PARAM_PRESENTATION_KEYS):
                path = f"params.properties.{name}.{key}"
                if key not in p_keys:
                    failures.append(_fail(
                        "unknown_key", path,
                        f"unknown or non-presentation key '{key}' on parameter '{name}'",
                    ))
                elif key not in c_keys:
                    failures.append(_fail(
                        "immutable_schema", path,
                        f"schema field '{key}' on parameter '{name}' cannot be removed in UI-only save",
                    ))
                elif not json_equal(p_prop[key], c_prop[key]):
                    failures.append(_fail(
                        "immutable_schema", path,
                        f"schema field '{key}' on parameter '{name}' cannot change in UI-only save",
                    ))
            rebuilt_prop = copy.deepcopy(dict(p_prop))
            for key in sorted(PARAM_PRESENTATION_KEYS):
                if key in c_prop:
                    rebuilt_prop[key] = copy.deepcopy(c_prop[key])
                else:
                    rebuilt_prop.pop(key, None)
            _validate_param_presentation(name, p_prop, rebuilt_prop, failures)
            merged_props[name] = rebuilt_prop
        merged_params["properties"] = merged_props
    elif cand_has_props and not cand_props:
        # Preserve parent absence of empty properties block.
        pass

    _validate_params_level_presentation(merged_params, parent_props, failures)

    if not failures:
        # Run canonical catalog/widget/interaction/pick diagnostics across ALL targets.
        controls = sum(
            1 for prop in (merged_params.get("properties") or {}).values()
            if isinstance(prop, Mapping) and "x-leaf-pick" not in prop and POINT_KEYWORD not in prop
        )
        if controls > MAX_FORM_CONTROLS:
            failures.append(_fail(
                "V7", "params.properties",
                f"at most {MAX_FORM_CONTROLS} form controls allowed, got {controls}",
            ))
        failures.extend(widget_failures(merged_params))
        failures.extend(interaction_failures(merged_params))
        failures.extend(pick_failures(merged_params, parent_manifest.get("hosts")))

    if failures:
        raise UiSaveValidationError(failures[:50])

    merged_manifest["params"] = merged_params
    return merged_manifest
