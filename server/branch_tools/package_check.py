"""Pure validation adapter for the pinned cad-tool-package Linux runner."""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import re
import unicodedata


_VENDOR = Path(__file__).parent / "vendor" / "cad_tool_package"
_MAX_FILES = 64
MAX_PACKAGE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class BranchCheckResult:
    ok: bool
    failures: list[dict[str, str]]
    package_digest: str | None
    manifest: dict | None
    allowlist_sha256: str | None


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "_branch_tools_cad_tool_package_runner", _VENDOR / "runner.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load cad-tool-package runner")
    module = importlib.util.module_from_spec(spec)
    # exec_module can write __pycache__. Compile the loader's source instead,
    # keeping this check read-only without changing process-wide import flags.
    source = spec.loader.get_source(spec.name)
    if source is None:
        raise ImportError("cad-tool-package runner source missing")
    exec(compile(source, str(_VENDOR / "runner.py"), "exec"), module.__dict__)
    return module


def _failure(message: str) -> dict[str, str]:
    if message.startswith("V8:"):
        return {"rule": "V8", "path": "capabilities", "message": "V8: invalid capabilities"}
    rule = re.match(r"^(V(?:[1-9]|1[0-7])):", message)
    path = re.search(r"(?:file |in |target )'([^']+)'", message)
    if path is None:
        path = re.search(r"'([^']+\.(?:csx|json))'", message)
    if path is None:
        path = re.search(r"\b(tool\.json|main\.csx)\b", message)
    return {
        "rule": rule.group(1) if rule else "internal",
        "path": path.group(1) if path else "",
        "message": message,
    }


# R2-11 pick inputs: twin of pickDiagnostics in harness branchPackageSchema.ts, which mirrors
# PickSpec in Branch2025 PackageValidator.cs (Branch2025 #746).
PICK_MIN_HOST_API = 2
MAX_PICK_INPUTS = 8
PICK_DXF_NAMES = (
    "LWPOLYLINE", "POLYLINE", "LINE", "ARC", "CIRCLE", "INSERT", "TEXT", "MTEXT", "HATCH", "POINT",
    "SPLINE", "ELLIPSE", "SOLID", "3DFACE", "3DSOLID", "REGION", "RAY", "XLINE", "DIMENSION", "LEADER",
    "MULTILEADER",
)
_PICK_KEYS = ("prompt", "dxf", "closed", "implied")
_REFUSED_PROMPT_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp", "Cs", "Cn", "Co"))


def _printable_prompt(value) -> bool:
    # PickSpec.PrintablePrompt counts UTF-16 code units.
    return (isinstance(value, str) and 1 <= len(value.encode("utf-16-le", "surrogatepass")) // 2 <= 120
            and value.strip() != ""
            and not any(unicodedata.category(c) in _REFUSED_PROMPT_CATEGORIES for c in value))


INTEGRATION_MIN_HOST_API = 3


def integration_failures(capabilities, hosts, target):
    if not isinstance(capabilities, list):
        return [{"rule": "V8", "path": "capabilities", "message": "invalid capabilities"}]
    scoped = [c for c in capabilities if isinstance(c, str) and c.startswith("integration.")]
    if not scoped:
        return []
    if (target != "branch" or len(scoped) > 6 or len(set(scoped)) != len(scoped)
            or any(len(c) > 61 or not re.fullmatch(r"integration\.call:[a-z0-9]+(?:-[a-z0-9]+)*", c)
                   for c in scoped)):
        return [{"rule": "V8", "path": "capabilities", "message": "invalid integration capabilities"}]
    api = hosts.get("min_host_api") if isinstance(hosts, dict) else None
    if type(api) is not int or api < INTEGRATION_MIN_HOST_API:
        return [{"rule": "V10", "path": "hosts", "message": "integrations require host API 3"}]
    return []


def pick_failures(params, hosts=None) -> list[dict[str, str]]:
    """Check each x-leaf-pick on params.properties against the contract shape (rule V7)."""
    if not isinstance(params, dict) or not isinstance(params.get("properties"), dict):
        return []
    failures = []
    picks = 0
    for name, prop in params["properties"].items():
        if not isinstance(prop, dict) or "x-leaf-pick" not in prop:
            continue
        picks += 1
        path = f"params.properties.{name}.x-leaf-pick"

        def fail(message):
            failures.append({"rule": "V7", "path": path, "message": f"V7: {path}: {message}"})

        pick = prop["x-leaf-pick"]
        if prop.get("type") != "string":
            fail('x-leaf-pick is only valid on a "type": "string" property')
        if not isinstance(pick, dict):
            fail("expected an object with prompt and dxf")
            continue
        for key in pick:
            if key not in _PICK_KEYS:
                fail(f"unknown key {key}; allowed: {', '.join(_PICK_KEYS)}")
        if not _printable_prompt(pick.get("prompt")):
            fail("prompt must be 1..120 printable characters")
        dxf = pick.get("dxf")
        if (not isinstance(dxf, list) or not 1 <= len(dxf) <= 16
                or not all(isinstance(n, str) and n in PICK_DXF_NAMES for n in dxf) or len(set(dxf)) != len(dxf)):
            fail(f"dxf must list 1..16 distinct names from: {', '.join(PICK_DXF_NAMES)}")
        for key in ("closed", "implied"):
            if key in pick and not isinstance(pick[key], bool):
                fail(f"{key} must be a boolean")
    if picks > MAX_PICK_INPUTS:
        failures.append({"rule": "V7", "path": "params.properties",
                         "message": f"V7: at most {MAX_PICK_INPUTS} x-leaf-pick inputs"})
    host_api = hosts.get("min_host_api") if isinstance(hosts, dict) else None
    if picks and not (type(host_api) is int and host_api >= PICK_MIN_HOST_API):
        failures.append({"rule": "V10", "path": "hosts",
                         "message": f"V10: x-leaf-pick inputs need hosts.min_host_api >= {PICK_MIN_HOST_API}"})
    return failures


# UI control catalog refusals (harness registry/ui-widget-catalog.json `refusals`): twin of
# widgetDiagnostics in harness branchPackageSchema.ts; rule ids and messages stay identical.
MAX_FORM_CONTROLS = 24
SLIDER_MAX_SPAN = 10000
RADIO_MAX_OPTIONS = 8
LIST_MAX_OPTIONS = 200
WIDGET_TYPES = {
    "text": ("string",), "multiline": ("string",), "number": ("number", "integer"),
    "slider": ("number", "integer"), "length": ("number",), "angle": ("number",), "checkbox": ("boolean",),
    "radio": ("string", "integer"), "dropdown": ("string", "integer"), "multiselect": ("array",),
    "color": ("integer",), "layer": ("string",), "linetype": ("string",), "lineweight": ("integer",),
    "path": ("string",),
}
LENGTH_UNITS = ("drawing", "mm", "cm", "m", "in", "ft")
LINEWEIGHTS = (-1, -2, -3, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40, 50, 53, 60, 70, 80, 90, 100, 106, 120, 140,
               158, 200, 211)
PATH_MODES = ("open", "save", "folder")
_WIDGET_NAMES = ", ".join(WIDGET_TYPES)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_whole(value) -> bool:
    return _is_number(value) and float(value).is_integer()


def _js(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _inferred_widget(prop: dict) -> str:
    items = prop.get("items") if isinstance(prop.get("items"), dict) else None
    if prop.get("type") == "boolean":
        return "checkbox"
    if isinstance(prop.get("enum"), list):
        return "dropdown"
    if prop.get("type") == "array" and items is not None and isinstance(items.get("enum"), list):
        return "multiselect"
    if prop.get("type") in ("number", "integer"):
        return "number"
    return "text"


def widget_failures(params) -> list[dict[str, str]]:
    """Check x-leaf-widget declarations and params-level x-leaf-sections / x-leaf-order (rule V7)."""
    if not isinstance(params, dict) or not isinstance(params.get("properties"), dict):
        return []
    failures: list[dict[str, str]] = []

    def add(path: str, message: str) -> None:
        failures.append({"rule": "V7", "path": path, "message": f"V7: {path}: {message}"})

    names = set(params["properties"])
    controls = 0
    for name, prop in params["properties"].items():
        if not isinstance(prop, dict) or "x-leaf-pick" in prop or "x-leaf-point" in prop:
            continue
        controls += 1
        base = f"params.properties.{name}"

        def fail(key: str, message: str, base=base) -> None:
            add(f"{base}.{key}", message)

        requested = prop.get("x-leaf-widget")
        has_requested = "x-leaf-widget" in prop
        widget = _inferred_widget(prop)
        if has_requested:
            if not isinstance(requested, str) or requested not in WIDGET_TYPES:
                fail("x-leaf-widget", f"unknown widget {_js(requested)}; use one of: {_WIDGET_NAMES}")
            else:
                widget = requested
        if "x-leaf-widget-fallback" in prop:
            fallback = prop["x-leaf-widget-fallback"]
            if not isinstance(fallback, str) or fallback not in WIDGET_TYPES:
                fail("x-leaf-widget-fallback",
                     f"unknown fallback widget {_js(fallback)}; use one of: {_WIDGET_NAMES}")
        allowed = WIDGET_TYPES.get(widget)
        if has_requested and allowed is not None and not (isinstance(prop.get("type"), str) and prop["type"] in allowed):
            fail("x-leaf-widget", f"widget {widget} needs \"type\" {' or '.join(chr(34) + t + chr(34) for t in allowed)}, "
                                  f"got {_js(prop.get('type'))}")
        items = prop.get("items") if isinstance(prop.get("items"), dict) else None
        if "x-leaf-enum-names" in prop:
            enum_names = prop["x-leaf-enum-names"]
            if not isinstance(prop.get("enum"), list):
                fail("x-leaf-enum-names", "x-leaf-enum-names needs an enum on the same property")
            elif (not isinstance(enum_names, list) or len(enum_names) != len(prop["enum"])
                  or not all(isinstance(n, str) for n in enum_names)):
                fail("x-leaf-enum-names",
                     f"x-leaf-enum-names must be a list of {len(prop['enum'])} strings, one per enum value")
        if widget == "slider":
            minimum, maximum = prop.get("minimum"), prop.get("maximum")
            if not _is_number(minimum) or not _is_number(maximum):
                fail("x-leaf-widget", "a slider needs both minimum and maximum")
            elif maximum - minimum <= 0 or maximum - minimum > SLIDER_MAX_SPAN:
                fail("x-leaf-widget",
                     f"a slider needs maximum - minimum in 1..{SLIDER_MAX_SPAN}; use a number widget for wider ranges")
        elif widget in ("radio", "dropdown"):
            limit = RADIO_MAX_OPTIONS if widget == "radio" else LIST_MAX_OPTIONS
            enum = prop.get("enum")
            if not isinstance(enum, list) or not enum:
                fail("enum", f"widget {widget} needs a non-empty enum")
            elif len(enum) > limit:
                fail("enum", f"widget {widget} allows at most {limit} options, got {len(enum)}"
                             f"{'; use dropdown' if widget == 'radio' else ''}")
        elif widget == "multiselect":
            options = items.get("enum") if items is not None else None
            if not isinstance(options, list) or not options or not all(isinstance(o, str) for o in options):
                fail("items", "multiselect needs items.enum, a non-empty list of strings")
            elif len(options) > LIST_MAX_OPTIONS:
                fail("items", f"multiselect allows at most {LIST_MAX_OPTIONS} options, got {len(options)}")
            if prop.get("uniqueItems") is not True:
                fail("uniqueItems", 'multiselect needs "uniqueItems": true')
        elif widget == "color":
            if "default" in prop and not (_is_whole(prop["default"]) and 0 <= prop["default"] <= 256):
                fail("default", "color default must be an integer in 0..256 (0 ByBlock, 256 ByLayer)")
        elif widget == "lineweight":
            if "default" in prop and not (_is_number(prop["default"]) and prop["default"] in LINEWEIGHTS):
                fail("default", f"lineweight default must be one of: {', '.join(str(w) for w in LINEWEIGHTS)}")
        elif widget == "length":
            if "x-leaf-unit" in prop and not (isinstance(prop["x-leaf-unit"], str) and prop["x-leaf-unit"] in LENGTH_UNITS):
                fail("x-leaf-unit", f"length x-leaf-unit must be one of: {', '.join(LENGTH_UNITS)}")
        elif widget == "path":
            spec = prop.get("x-leaf-path")
            if "x-leaf-path" in prop and not (isinstance(spec, dict) and isinstance(spec.get("mode"), str)
                                              and spec["mode"] in PATH_MODES):
                fail("x-leaf-path", f"x-leaf-path needs mode: one of {', '.join(PATH_MODES)}")
    if controls > MAX_FORM_CONTROLS:
        failures.append({"rule": "V7", "path": "params.properties",
                         "message": f"V7: at most {MAX_FORM_CONTROLS} form controls (pick and point inputs excluded), "
                                    f"got {controls}; remove or merge inputs"})

    def check_names(path: str, value) -> None:
        if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
            add(path, "expected a list of param names")
            return
        seen: set[str] = set()
        for n in value:
            if n not in names:
                add(path, f"names {_js(n)}, which is not a params property")
            elif n in seen:
                add(path, f"lists {_js(n)} twice")
            seen.add(n)

    if "x-leaf-order" in params:
        check_names("params.x-leaf-order", params["x-leaf-order"])
    if "x-leaf-sections" in params:
        sections = params["x-leaf-sections"]
        if not isinstance(sections, list):
            add("params.x-leaf-sections", 'expected a list of {"title": string, "params": [names]}')
        else:
            listed: set[str] = set()
            for i, section in enumerate(sections):
                path = f"params.x-leaf-sections[{i}]"
                if not isinstance(section, dict) or not isinstance(section.get("title"), str) or section["title"].strip() == "":
                    add(path, 'expected {"title": non-empty string, "params": [names]}')
                    continue
                check_names(f"{path}.params", section.get("params"))
                if isinstance(section.get("params"), list):
                    for n in section["params"]:
                        if not isinstance(n, str) or n not in names:
                            continue
                        if n in listed:
                            add(f"{path}.params", f"lists {_js(n)} twice (already in an earlier section)")
                        listed.add(n)
    return failures


# Interactive Studio test inputs: twin of interactionDiagnostics in harness branchPackageSchema.ts.
# x-leaf-point asks the host for a clicked world point; x-leaf-ui declares the palette action button.
POINT_KEYWORD = "x-leaf-point"
UI_KEYWORD = "x-leaf-ui"
MAX_POINT_INPUTS = 8
UI_MODES = ("once", "toggle")
_POINT_KEYS = ("prompt",)
_UI_KEYS = ("action", "mode", "point_param", "pick_param")


def _printable_label(value, limit: int) -> bool:
    return (isinstance(value, str) and 1 <= len(value.encode("utf-16-le", "surrogatepass")) // 2 <= limit
            and value.strip() != ""
            and not any(unicodedata.category(c) in _REFUSED_PROMPT_CATEGORIES for c in value))


def interaction_failures(params) -> list[dict[str, str]]:
    """Check x-leaf-point properties and the params-level x-leaf-ui block (rule V7)."""
    if not isinstance(params, dict):
        return []
    failures: list[dict[str, str]] = []
    properties = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    points: set[str] = set()
    picks: set[str] = set()

    def fail(path: str, message: str) -> None:
        failures.append({"rule": "V7", "path": path, "message": f"V7: {path}: {message}"})

    for name, prop in properties.items():
        if not isinstance(prop, dict):
            continue
        if "x-leaf-pick" in prop:
            picks.add(name)
        if POINT_KEYWORD not in prop:
            continue
        points.add(name)
        path = f"params.properties.{name}.{POINT_KEYWORD}"
        if prop.get("type") not in ("array", "object"):
            fail(path, f'{POINT_KEYWORD} is only valid on a "type": "array" or "type": "object" property')
        if "x-leaf-pick" in prop:
            fail(path, f"{POINT_KEYWORD} and x-leaf-pick cannot share a property")
        point = prop[POINT_KEYWORD]
        if not isinstance(point, dict):
            fail(path, "expected an object with prompt")
            continue
        for key in point:
            if key not in _POINT_KEYS:
                fail(path, f"unknown key {key}; allowed: {', '.join(_POINT_KEYS)}")
        if not _printable_prompt(point.get("prompt")):
            fail(path, "prompt must be 1..120 printable characters")
    if len(points) > MAX_POINT_INPUTS:
        failures.append({"rule": "V7", "path": "params.properties",
                         "message": f"V7: at most {MAX_POINT_INPUTS} {POINT_KEYWORD} inputs"})
    if UI_KEYWORD not in params:
        return failures
    path = f"params.{UI_KEYWORD}"
    ui = params[UI_KEYWORD]
    if not isinstance(ui, dict):
        fail(path, "expected an object with action and mode")
        return failures
    for key in ui:
        if key not in _UI_KEYS:
            fail(path, f"unknown key {key}; allowed: {', '.join(_UI_KEYS)}")
    if not _printable_label(ui.get("action"), 60):
        fail(path, "action must be 1..60 printable characters")
    if ui.get("mode") not in UI_MODES:
        fail(path, f"mode must be one of: {', '.join(UI_MODES)}")
    if "point_param" in ui and (not isinstance(ui["point_param"], str) or ui["point_param"] not in points):
        fail(path, f"point_param must name a params property that declares {POINT_KEYWORD}")
    if "pick_param" in ui and (not isinstance(ui["pick_param"], str) or ui["pick_param"] not in picks):
        fail(path, "pick_param must name a params property that declares x-leaf-pick")
    if ui.get("mode") == "toggle" and "point_param" not in ui and "pick_param" not in ui:
        fail(path, "a toggle action needs point_param or pick_param so each canvas click has an input")
    return failures


def _contains_pick(value) -> bool:
    if isinstance(value, dict):
        return "x-leaf-pick" in value or any(_contains_pick(item) for item in value.values())
    return isinstance(value, list) and any(_contains_pick(item) for item in value)


def check_branch_package(files: Mapping[str, bytes], name: str, *, target: str = "branch") -> BranchCheckResult:
    """Check in-memory package bytes without executing any package scripts.

    Metadata stays None until available; exceptions always produce an internal
    failure, including failures to load the vendored runner or allowlist.
    """
    failures = []
    digest = None
    manifest = None
    allowlist_sha256 = None
    try:
        if len(files) > _MAX_FILES:
            failures.append({"rule": "cap_files", "path": "",
                             "message": "package exceeds 64 files"})
        if sum(len(data) for data in files.values()) > MAX_PACKAGE_BYTES:
            failures.append({"rule": "cap_bytes", "path": "",
                             "message": "package exceeds 4 MiB"})
        if failures:
            return BranchCheckResult(False, failures, digest, manifest, allowlist_sha256)
        package = dict(files)
        if not isinstance(name, str) or any(
            not isinstance(path, str) or not isinstance(data, bytes)
            for path, data in package.items()
        ):
            raise TypeError("expected a string name and a mapping of paths to bytes")
        if target not in ("branch", "archicad", "revit"):
            raise ValueError("unsupported CAD package target")
        runner = _load_runner()
        schema = json.loads((_VENDOR / "tool.schema.json").read_text(encoding="utf-8"))
        caps = schema["properties"]["capabilities"]
        caps["items"] = {"anyOf": [caps["items"], {
            "type": "string", "maxLength": 61,
            "pattern": r"^integration\.call:[a-z0-9]+(?:-[a-z0-9]+)*$",
        }]}
        if target in ("archicad", "revit"):
            schema["properties"]["hosts"] = ({
                "type": "object", "additionalProperties": False,
                "required": ["archicad_min"],
                "properties": {"archicad_min": {"type": "integer", "minimum": 28, "maximum": 30}},
            } if target == "archicad" else {
                "type": "object", "additionalProperties": False,
                "required": ["revit_min"],
                "properties": {"revit_min": {"type": "integer", "minimum": 2025, "maximum": 2027}},
            })
        else:
            allowlist_sha256 = hashlib.sha256((_VENDOR / "api-allowlist.json").read_bytes()).hexdigest()
        messages = []
        try:
            manifest = runner.validate(package, name, messages, schema_override=schema)
        finally:
            failures.extend(_failure(message) for message in messages)
        digest = runner.package_digest(package)
        if isinstance(manifest, dict):
            failures.extend(integration_failures(manifest.get("capabilities"), manifest.get("hosts"), target))
            if target == "branch":
                failures.extend(pick_failures(manifest.get("params"), manifest.get("hosts")))
                failures.extend(widget_failures(manifest.get("params")))
            elif _contains_pick(manifest.get("params")):
                failures.append({"rule": "V7", "path": "params",
                                 "message": f"V7: x-leaf-pick is unavailable for {target.title()}"})
            failures.extend(interaction_failures(manifest.get("params")))
        if not isinstance(manifest, dict):
            manifest = None
            if not failures:
                failures.append(_failure("runner returned no manifest"))
    except Exception:
        failures.append(_failure("internal: package validation failed"))
    return BranchCheckResult(not failures, failures, digest, manifest, allowlist_sha256)
