"""
Authoring oracle for the dynamic tool loader (replaces hand-written mirrors).

Three responsibilities (CONTRACT §3 / hot-script-tier SPEC §8.4 step 1 + §10.2):

  validate_params(tool, params)  -> [errors]   pre-run gate; non-empty => the
      tool BODY MUST NOT RUN (caller returns a BAD_PARAMS envelope).
  validate_envelope(env)         -> [errors]   post-run: the §3 core envelope
      (8 keys) must match engine/envelope_schema.json. The extended
      `degraded_mode` key (ADDENDUM §10) is projected out before validation so
      the frozen §3 schema (additionalProperties:false) still applies.
  static_scan(code_str)          -> [findings] ADVISORY (non-blocking v1): flags
      dangerous imports/calls; findings surface in provenance + author preview.

IMPORTANT: jsonschema is imported LAZILY (inside the functions), never at module
top — importing this module must stay cheap and must not drag in `platform`
(which the repo-root `platform/` package would shadow if the repo root is on
sys.path before `platform` is first imported).
"""
from __future__ import annotations

import ast
from functools import lru_cache
import json
import math
from pathlib import Path
from typing import Any, Dict, List

SERVER_DIR = Path(__file__).resolve().parent
ENGINE_SCHEMA_PATH = SERVER_DIR.parent / "engine" / "envelope_schema.json"

# The frozen §3 envelope keys (engine/envelope_schema.json). The extended body
# additionally carries `degraded_mode` (ADDENDUM §10); it is projected out here.
CORE_KEYS = ("ok", "tool", "version", "result", "overlay", "timing_ms", "cost", "error")

_PY_TYPES = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "object": dict,
    "array": list,
    "null": type(None),
}


# --------------------------------------------------------------------------- #
# 1) params pre-validation
# --------------------------------------------------------------------------- #
_SIMPLE_SCHEMA_KEYS = frozenset({
    "$schema", "title", "description", "default", "examples", "$comment",
    "type", "properties", "required", "additionalProperties",
    "items", "minItems", "maxItems", "minLength", "maxLength",
    "enum", "const", "minimum", "maximum",
})


_SIMPLE_SCALAR_TYPES = (str, int, float, bool, type(None))


def _fast_valid_schema(schema: Any, instance: Any) -> bool:
    """Return True iff `schema` uses only the simple Draft-7 subset AND `instance`
    satisfies it completely. Returns False on any unsupported keyword OR any
    validation failure so callers fall back to jsonschema for exact error messages."""
    if not isinstance(schema, dict):
        return False
    if not _SIMPLE_SCHEMA_KEYS.issuperset(schema):
        return False
    if "const" in schema:
        c = schema["const"]
        if not isinstance(c, _SIMPLE_SCALAR_TYPES) or not isinstance(instance, _SIMPLE_SCALAR_TYPES):
            return False
        if (type(instance) is bool) != (type(c) is bool) or instance != c:
            return False
    if "enum" in schema:
        enum_vals = schema["enum"]
        if not isinstance(enum_vals, list) or not isinstance(instance, _SIMPLE_SCALAR_TYPES):
            return False
        matched = False
        for ev in enum_vals:
            if not isinstance(ev, _SIMPLE_SCALAR_TYPES):
                return False
            if (type(instance) is bool) == (type(ev) is bool) and instance == ev:
                matched = True
                break
        if not matched:
            return False
    if "type" in schema:
        raw_types = schema["type"]
        names = raw_types if isinstance(raw_types, list) else [raw_types]
        if not names or not all(isinstance(n, str) and n in _PY_TYPES for n in names):
            return False
        if not _matches_any_type(instance, names):
            return False
    if isinstance(instance, str):
        if "minLength" in schema:
            bound = schema["minLength"]
            if not isinstance(bound, int) or isinstance(bound, bool) or len(instance) < bound:
                return False
        if "maxLength" in schema:
            bound = schema["maxLength"]
            if not isinstance(bound, int) or isinstance(bound, bool) or len(instance) > bound:
                return False
    elif isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if isinstance(instance, float) and not math.isfinite(instance):
            return False
        if "minimum" in schema:
            bound = schema["minimum"]
            if not isinstance(bound, (int, float)) or isinstance(bound, bool) or instance < bound:
                return False
        if "maximum" in schema:
            bound = schema["maximum"]
            if not isinstance(bound, (int, float)) or isinstance(bound, bool) or instance > bound:
                return False
    elif isinstance(instance, list):
        if "minItems" in schema:
            bound = schema["minItems"]
            if not isinstance(bound, int) or isinstance(bound, bool) or len(instance) < bound:
                return False
        if "maxItems" in schema:
            bound = schema["maxItems"]
            if not isinstance(bound, int) or isinstance(bound, bool) or len(instance) > bound:
                return False
        if "items" in schema:
            item_schema = schema["items"]
            if not isinstance(item_schema, dict):
                return False
            for el in instance:
                if not _fast_valid_schema(item_schema, el):
                    return False
    elif isinstance(instance, dict):
        req = schema.get("required")
        if req is not None:
            if not isinstance(req, list):
                return False
            for key in req:
                if not isinstance(key, str) or key not in instance:
                    return False
        props = schema.get("properties")
        if props is not None:
            if not isinstance(props, dict):
                return False
            for key, subschema in props.items():
                if key in instance and not _fast_valid_schema(subschema, instance[key]):
                    return False
        addl = schema.get("additionalProperties", True)
        if addl is False:
            known = props or {}
            for key in instance:
                if key not in known:
                    return False
        elif isinstance(addl, dict):
            known = props or {}
            for key, val in instance.items():
                if key not in known and not _fast_valid_schema(addl, val):
                    return False
        elif addl is not True:
            return False
    return True


@lru_cache(maxsize=256)
def _params_validator(schema_key: str) -> Any:
    import jsonschema  # lazy

    return jsonschema.Draft7Validator(json.loads(schema_key))


def validate_params(tool: Dict[str, Any], params: Dict[str, Any]) -> List[str]:
    """Validate params against the tool's own `params` JSON Schema (§2).

    Empty list == valid. A non-empty list means the caller MUST reject the run
    with a BAD_PARAMS envelope and NEVER execute the tool body.
    """
    schema = (tool or {}).get("params")
    if not isinstance(schema, dict) or not schema:
        return []
    params = params if params is not None else {}
    if _fast_valid_schema(schema, params):
        return []
    try:
        try:
            key = json.dumps(schema, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            import jsonschema  # lazy
            validator = jsonschema.Draft7Validator(schema)
        else:
            validator = _params_validator(key)
        return [
            f"{'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}"
            for e in sorted(validator.iter_errors(params), key=lambda e: list(e.path))
        ]
    except ImportError:
        return _structural_params(schema, params)


def _matches_any_type(val: Any, names: List[Any]) -> bool:
    """True when val satisfies at least one named JSON type. Never raises.

    A name this fallback does not know (or an entry that is not a string) is not checked, so it
    matches; an empty list names nothing to check. bool is a subclass of int and is refused for
    number and integer."""
    if not names:
        return True
    for name in names:
        py = _PY_TYPES.get(name) if isinstance(name, str) else None
        if py is None:
            return True
        if name in ("number", "integer") and isinstance(val, bool):
            continue
        if isinstance(val, py):
            return True
    return False


def _structural_params(schema: Dict[str, Any], params: Any) -> List[str]:
    errs: List[str] = []
    if schema.get("type") == "object" and not isinstance(params, dict):
        return ["<root>: expected object"]
    props = schema.get("properties", {}) or {}
    for req in schema.get("required", []) or []:
        if not isinstance(params, dict) or req not in params:
            errs.append(f"{req}: required property missing")
    if isinstance(params, dict):
        for key, val in params.items():
            spec = props.get(key)
            if isinstance(spec, dict) and "type" in spec:
                # JSON Schema allows one type name or a list of them (["number", "null"]).
                names = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
                if not _matches_any_type(val, names):
                    errs.append(f"{key}: expected {' or '.join(str(n) for n in names)}")
        if schema.get("additionalProperties") is False:
            for key in params:
                if key not in props:
                    errs.append(f"{key}: additional property not allowed")
    return errs


# --------------------------------------------------------------------------- #
# 2) envelope post-validation (against the FROZEN §3 schema)
# --------------------------------------------------------------------------- #
def core_envelope(env: Dict[str, Any]) -> Dict[str, Any]:
    """Project an extended envelope down to the frozen §3 8-key core."""
    return {k: env[k] for k in CORE_KEYS if k in env}


@lru_cache(maxsize=4)
def _cached_engine_schema(path_str: str, mtime_ns: int, size: int) -> Any:
    return json.loads(Path(path_str).read_text(encoding="utf-8"))


@lru_cache(maxsize=4)
def _cached_engine_validator(path_str: str, mtime_ns: int, size: int) -> Any:
    import jsonschema  # lazy

    return jsonschema.Draft7Validator(_cached_engine_schema(path_str, mtime_ns, size))


def _load_engine_schema() -> Any:
    try:
        st = ENGINE_SCHEMA_PATH.stat()
        return _cached_engine_schema(str(ENGINE_SCHEMA_PATH), st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001
        return None


_ORIG_LOAD_ENGINE_SCHEMA = _load_engine_schema


def validate_envelope(env: Dict[str, Any]) -> List[str]:
    """Validate the §3 CORE envelope against engine/envelope_schema.json.

    Applies to SUCCESS envelopes (ok:true, result is an object). Error envelopes
    (result null) are a different shape and are not validated here.
    """
    if not isinstance(env, dict):
        return ["envelope must be an object"]
    core = core_envelope(env)
    schema = _load_engine_schema()
    if schema is not None:
        if _fast_valid_schema(schema, core):
            return []
        validator = None
        if _load_engine_schema is _ORIG_LOAD_ENGINE_SCHEMA:
            try:
                st = ENGINE_SCHEMA_PATH.stat()
                validator = _cached_engine_validator(str(ENGINE_SCHEMA_PATH), st.st_mtime_ns, st.st_size)
            except ImportError:
                pass
            except Exception:  # noqa: BLE001
                pass
        if validator is None:
            try:
                import jsonschema  # lazy

                validator = jsonschema.Draft7Validator(schema)
            except ImportError:
                pass
        if validator is not None:
            return [
                f"{'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}"
                for e in validator.iter_errors(core)
            ]
    return _structural_envelope(core)


def _structural_envelope(env: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    for k in ("ok", "tool", "version", "result", "timing_ms", "error"):
        if k not in env:
            errs.append(f"missing required key '{k}'")
    if not isinstance(env.get("ok"), bool):
        errs.append("ok must be bool")
    if not isinstance(env.get("tool"), str):
        errs.append("tool must be str")
    if not isinstance(env.get("version"), str):
        errs.append("version must be str")
    if not isinstance(env.get("result"), dict):
        errs.append("result must be object")
    if not isinstance(env.get("timing_ms"), (int, float)):
        errs.append("timing_ms must be number")
    if env.get("overlay") is not None and not isinstance(env.get("overlay"), dict):
        errs.append("overlay must be object or null")
    if env.get("cost") is not None and not isinstance(env.get("cost"), dict):
        errs.append("cost must be object or null")
    if env.get("error") is not None and not isinstance(env.get("error"), str):
        errs.append("error must be str or null")
    extra = set(env) - set(CORE_KEYS)
    if extra:
        errs.append(f"unexpected keys: {sorted(extra)}")
    return errs


# --------------------------------------------------------------------------- #
# 3) advisory static scan (SPEC §10.2) — non-blocking in v1
# --------------------------------------------------------------------------- #
_FLAGGED_MODULES = {
    "os", "subprocess", "socket", "requests", "shutil", "ctypes",
    "importlib", "pickle", "urllib", "http", "sys",
}
_FLAGGED_CALLS = {"eval", "exec", "open", "__import__", "compile", "input"}


def static_scan(code_str: str) -> List[str]:
    """AST walk flagging dangerous imports/builtins. Advisory only (v1)."""
    findings: List[str] = []
    try:
        tree = ast.parse(code_str or "")
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _FLAGGED_MODULES:
                    findings.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in _FLAGGED_MODULES:
                findings.append(f"from {node.module} import ...")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _FLAGGED_CALLS:
                findings.append(f"call {node.func.id}()")
    # de-dupe, preserve order
    seen = set()
    out: List[str] = []
    for f in findings:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out
