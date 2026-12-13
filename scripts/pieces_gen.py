#!/usr/bin/env python3
"""Validate the Leaf pieces verb registry and generate pieces.generated.ts from it.

    python scripts/pieces_gen.py            validate, then rewrite the generated file
    python scripts/pieces_gen.py --check    exit 1 if the registry is invalid or the generated file is stale
    python scripts/pieces_gen.py --stdout   validate, then print the generated file; writes nothing

Contract: stdlib only; deterministic (the same registry bytes always give the same output bytes);
fails closed (an unknown key, a bad name, a dangling $ref, a malformed host entry or a missing v1
verb is an error, never a warning). The registry is the single source of truth; the generated file
carries per-host prompt text, MCP tool definitions and the AutoCAD C# facade signatures.
Line endings are normalized (CRLF -> LF) before hashing and comparing, so a CRLF checkout of the
same content is neither stale nor a different registry.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
REGISTRY_DIR = REPO / "harness" / "src" / "vendor" / "mushy-author" / "registry"
REGISTRY = REGISTRY_DIR / "pieces-registry.json"
GENERATED = REGISTRY_DIR / "pieces.generated.ts"
MAX_REGISTRY_BYTES = 1 << 20  # bounded read: the registry is hand-written JSON, far below this

SCHEMA_ID = "leaf.pieces-registry.v1"
HOSTS = ("autocad", "archicad", "revit")
STATUSES = ("implemented", "planned", "host_specific")
PROMPTED_STATUSES = ("implemented", "host_specific")
UNITS = ("drawing", "mm", "cm", "m", "in", "ft", "deg", "drawing^2")
REQUIRED_RULES = ("plain_values", "one_batch", "structured_errors")
V1_VERBS = (
    "layer.ensure",
    "draw.lwpolyline",
    "draw.line",
    "draw.circle",
    "draw.arc",
    "draw.text",
    "draw.region",
    "place.insert",
    "select.by_layer",
    "select.by_kind",
    "select.picked",
    "entity.props",
    "entity.set",
    "entity.move",
    "entity.delete",
    "geom.grid",
    "geom.offset",
    "geom.area",
    "geom.center",
)

TOP_KEYS = ("schema", "registryVersion", "doc", "hosts", "rules", "errors", "types", "verbs")
HOST_INFO_KEYS = ("label", "units", "batch")
VERB_KEYS_REQUIRED = ("name", "summary", "args", "returns", "idempotent", "errors", "hosts")
VERB_KEYS_OPTIONAL = ("csharp",)
HOST_ENTRY_KEYS = ("status", "impl", "notes")
SCHEMA_KEYS = frozenset({
    "type", "properties", "required", "additionalProperties", "items", "minItems", "maxItems",
    "minimum", "maximum", "exclusiveMinimum", "minLength", "maxLength", "enum", "default",
    "description", "x-leaf-unit",
})
REF_SIBLING_KEYS = frozenset({"$ref", "default", "description"})
TYPE_EXTRA_KEYS = frozenset({"summary", "x-leaf-csharp"})
JSON_TYPES = ("object", "array", "string", "number", "integer", "boolean")

VERB_NAME = re.compile(r"^(?:(autocad|archicad|revit)\.)?[a-z][a-z0-9]*\.[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
SNAKE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
TYPE_NAME = re.compile(r"^[A-Z][A-Za-z0-9]*$")
CS_IDENT = re.compile(r"^[A-Z][A-Za-z0-9]*$")
CS_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
REF = re.compile(r"^#/types/([A-Z][A-Za-z0-9]*)$")
CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
MAX_LINE = 300

CS_KEYWORDS = frozenset(
    "abstract as base bool break byte case catch char checked class const continue decimal default "
    "delegate do double else enum event explicit extern false finally fixed float for foreach goto if "
    "implicit in int interface internal is lock long namespace new null object operator out override "
    "params private protected public readonly ref return sbyte sealed short sizeof stackalloc static "
    "string struct switch this throw true try typeof uint ulong unchecked unsafe ushort using virtual "
    "void volatile while".split()
)


class RegistryError(Exception):
    """The registry is invalid; the message names the JSON path and the rule it broke."""


def fail(path: str, msg: str) -> None:
    raise RegistryError(f"{path}: {msg}")


def is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def is_num(v: object) -> bool:
    return (isinstance(v, (int, float))) and not isinstance(v, bool)


def need_keys(node: object, path: str, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict:
    if not isinstance(node, dict):
        fail(path, "must be an object")
    missing = [k for k in required if k not in node]
    if missing:
        fail(path, f"missing keys {missing}")
    unknown = sorted(set(node) - set(required) - set(optional))
    if unknown:
        fail(path, f"unknown keys {unknown}")
    return node


def one_line(value: object, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        fail(path, "must be a string")
    if not allow_empty and not value.strip():
        fail(path, "must not be empty")
    if CONTROL.search(value):
        fail(path, "must be one line without control characters")
    if len(value) > MAX_LINE:
        fail(path, f"longer than {MAX_LINE} characters")
    return value


# ---------------------------------------------------------------------------------------------
# Loading and validation (fails closed on the first problem)
# ---------------------------------------------------------------------------------------------

def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise RegistryError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _no_constants(name: str) -> object:
    raise RegistryError(f"non-finite number {name} is not JSON")


def read_registry() -> tuple[bytes, dict]:
    if not REGISTRY.is_file():
        raise RegistryError(f"registry missing: {REGISTRY}")
    with REGISTRY.open("rb") as fh:
        raw = fh.read(MAX_REGISTRY_BYTES + 1)
    if len(raw) > MAX_REGISTRY_BYTES:
        raise RegistryError(f"registry larger than {MAX_REGISTRY_BYTES} bytes")
    raw = raw.replace(b"\r\n", b"\n")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RegistryError(f"registry is not UTF-8: {exc}") from None
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
    except json.JSONDecodeError as exc:
        raise RegistryError(f"registry is not JSON: {exc}") from None
    return raw, data


def check_default(value: object, schema: dict, types: dict, path: str) -> None:
    if "$ref" in schema:
        schema = types[REF.match(schema["$ref"]).group(1)]
    kind = schema.get("type")
    ok = {
        "string": isinstance(value, str),
        "number": is_num(value),
        "integer": is_int(value),
        "boolean": isinstance(value, bool),
    }.get(kind, False)
    if not ok:
        fail(path, f"default {value!r} is not a primitive of type {kind}")
    if "enum" in schema and value not in schema["enum"]:
        fail(path, f"default {value!r} is not in enum")
    if "minimum" in schema and value < schema["minimum"]:
        fail(path, f"default {value!r} below minimum")
    if "maximum" in schema and value > schema["maximum"]:
        fail(path, f"default {value!r} above maximum")
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        fail(path, f"default {value!r} not above exclusiveMinimum")


def check_schema(node: object, path: str, types: dict, *, extra: frozenset = frozenset()) -> None:
    """Validate one JSON-Schema node in the registry's restricted dialect."""
    if not isinstance(node, dict):
        fail(path, "schema must be an object")
    if "$ref" in node:
        unknown = sorted(set(node) - REF_SIBLING_KEYS)
        if unknown:
            fail(path, f"$ref allows only {sorted(REF_SIBLING_KEYS)}; unknown {unknown}")
        m = REF.match(node["$ref"]) if isinstance(node["$ref"], str) else None
        if not m or m.group(1) not in types:
            fail(path, f"dangling $ref {node['$ref']!r}")
        if "description" in node:
            one_line(node["description"], f"{path}.description")
        if "default" in node:
            check_default(node["default"], node, types, f"{path}.default")
        return
    unknown = sorted(set(node) - SCHEMA_KEYS - extra)
    if unknown:
        fail(path, f"unknown schema keys {unknown}")
    kind = node.get("type")
    if kind not in JSON_TYPES:
        fail(path, f"type must be one of {list(JSON_TYPES)}")
    for key in ("minItems", "maxItems", "minLength", "maxLength"):
        if key in node and not (is_int(node[key]) and node[key] >= 0):
            fail(f"{path}.{key}", "must be a non-negative integer")
    for key in ("minimum", "maximum", "exclusiveMinimum"):
        if key in node and not is_num(node[key]):
            fail(f"{path}.{key}", "must be a number")
    for lo, hi in (("minItems", "maxItems"), ("minLength", "maxLength"), ("minimum", "maximum")):
        if lo in node and hi in node and node[lo] > node[hi]:
            fail(path, f"{lo} > {hi}")
    if "x-leaf-unit" in node:
        if kind != "number":
            fail(f"{path}.x-leaf-unit", "only number schemas carry a unit")
        if node["x-leaf-unit"] not in UNITS:
            fail(f"{path}.x-leaf-unit", f"must be one of {list(UNITS)}")
    if "description" in node:
        one_line(node["description"], f"{path}.description")
    if "enum" in node:
        enum = node["enum"]
        if not isinstance(enum, list) or not enum or len(set(map(json.dumps, enum))) != len(enum):
            fail(f"{path}.enum", "must be a non-empty list of unique values")
        if not all((isinstance(v, str) and kind == "string") or (is_int(v) and kind == "integer") for v in enum):
            fail(f"{path}.enum", f"values must match type {kind}")
    if kind == "array":
        if "items" not in node:
            fail(path, "array schema needs items")
        check_schema(node["items"], f"{path}.items", types)
    elif "items" in node or "minItems" in node or "maxItems" in node:
        fail(path, "items/minItems/maxItems only apply to arrays")
    if kind == "object":
        props = node.get("properties", {})
        if not isinstance(props, dict):
            fail(f"{path}.properties", "must be an object")
        for name, sub in props.items():
            if not SNAKE.match(name):
                fail(f"{path}.properties.{name}", "property names are lower_snake")
            check_schema(sub, f"{path}.properties.{name}", types)
        required = node.get("required", [])
        if not isinstance(required, list) or len(set(required)) != len(required):
            fail(f"{path}.required", "must be a list of unique names")
        for name in required:
            if name not in props:
                fail(f"{path}.required", f"{name!r} is not a property")
            if "default" in props[name]:
                fail(f"{path}.properties.{name}", "a required property cannot carry a default")
        if "additionalProperties" in node and not isinstance(node["additionalProperties"], bool):
            fail(f"{path}.additionalProperties", "must be a boolean")
    elif "properties" in node or "required" in node or "additionalProperties" in node:
        fail(path, "properties/required/additionalProperties only apply to objects")
    if "default" in node:
        check_default(node["default"], node, types, f"{path}.default")


def check_record(node: object, path: str, types: dict) -> None:
    """args and returns: a closed JSON-Schema object."""
    check_schema(node, path, types)
    if "$ref" in node or node.get("type") != "object":
        fail(path, "must be a JSON-Schema object with type object")
    if not isinstance(node.get("properties"), dict) or not isinstance(node.get("required"), list):
        fail(path, "must declare properties and required explicitly")
    if node.get("additionalProperties") is not False:
        fail(path, "must set additionalProperties to false")


def refs_of(node: object) -> list[str]:
    if isinstance(node, dict):
        out = []
        if isinstance(node.get("$ref"), str):
            m = REF.match(node["$ref"])
            if m:
                out.append(m.group(1))
        for value in node.values():
            out.extend(refs_of(value))
        return out
    if isinstance(node, list):
        return [r for item in node for r in refs_of(item)]
    return []


def validate(data: object) -> dict:
    reg = need_keys(data, "$", TOP_KEYS)
    if reg["schema"] != SCHEMA_ID:
        fail("$.schema", f"must be {SCHEMA_ID!r}")
    if not is_int(reg["registryVersion"]) or reg["registryVersion"] < 1:
        fail("$.registryVersion", "must be a positive integer")
    if not isinstance(reg["doc"], str) or not reg["doc"].strip():
        fail("$.doc", "must be a non-empty string")

    hosts = need_keys(reg["hosts"], "$.hosts", HOSTS)
    for host in HOSTS:
        need_keys(hosts[host], f"$.hosts.{host}", HOST_INFO_KEYS)
        for key in HOST_INFO_KEYS:
            one_line(hosts[host][key], f"$.hosts.{host}.{key}")

    rules = reg["rules"]
    if not isinstance(rules, list) or not rules:
        fail("$.rules", "must be a non-empty list")
    rule_ids = []
    for i, rule in enumerate(rules):
        need_keys(rule, f"$.rules[{i}]", ("id", "text"))
        if not isinstance(rule["id"], str) or not SNAKE.match(rule["id"]):
            fail(f"$.rules[{i}].id", "must be lower_snake")
        one_line(rule["text"], f"$.rules[{i}].text")
        rule_ids.append(rule["id"])
    if len(set(rule_ids)) != len(rule_ids):
        fail("$.rules", "duplicate rule id")
    for rid in REQUIRED_RULES:
        if rid not in rule_ids:
            fail("$.rules", f"missing required rule {rid!r}")

    errors = reg["errors"]
    if not isinstance(errors, dict) or not errors:
        fail("$.errors", "must be a non-empty object")
    for code, text in errors.items():
        if not SNAKE.match(code):
            fail(f"$.errors.{code}", "codes are lower_snake")
        one_line(text, f"$.errors.{code}")

    types = reg["types"]
    if not isinstance(types, dict) or not types:
        fail("$.types", "must be a non-empty object")
    for name, schema in types.items():
        path = f"$.types.{name}"
        if not TYPE_NAME.match(name):
            fail(path, "type names are PascalCase")
        if not isinstance(schema, dict) or "$ref" in schema:
            fail(path, "must be a schema object, not a bare $ref")
        one_line(schema.get("summary"), f"{path}.summary")
        cs = schema.get("x-leaf-csharp")
        if not isinstance(cs, str) or not CS_TYPE.match(cs):
            fail(f"{path}.x-leaf-csharp", "must name a C# type")
        if schema.get("type") == "object" and cs != name:
            fail(f"{path}.x-leaf-csharp", "an object type is emitted as a record of the same name")
        check_schema(schema, path, types, extra=TYPE_EXTRA_KEYS)
        if "default" in schema:
            fail(path, "types carry no default; put it on the argument")
    # Types may reference each other but never cyclically (the MCP inliner would not terminate).
    state: dict[str, int] = {}

    def visit(name: str, trail: tuple[str, ...]) -> None:
        if state.get(name) == 2:
            return
        if state.get(name) == 1:
            fail("$.types", f"reference cycle {' -> '.join(trail + (name,))}")
        state[name] = 1
        for ref in refs_of(types[name]):
            visit(ref, trail + (name,))
        state[name] = 2

    for name in types:
        visit(name, ())

    verbs = reg["verbs"]
    if not isinstance(verbs, list) or not verbs:
        fail("$.verbs", "must be a non-empty list")
    seen: set[str] = set()
    mcp_seen: set[str] = set()
    cs_seen: set[tuple[str, ...]] = set()
    for i, verb in enumerate(verbs):
        path = f"$.verbs[{i}]"
        need_keys(verb, path, VERB_KEYS_REQUIRED, VERB_KEYS_OPTIONAL)
        name = verb["name"]
        m = VERB_NAME.match(name) if isinstance(name, str) else None
        if not m:
            fail(f"{path}.name", f"{name!r} must be domain.action (lower_snake action) or host.domain.action")
        path = f"$.verbs[{name}]"
        if name in seen:
            fail(path, "duplicate verb name")
        seen.add(name)
        mcp = mcp_name(name)
        if mcp in mcp_seen:
            fail(path, f"MCP name {mcp!r} collides with another verb")
        mcp_seen.add(mcp)
        if "csharp" in verb and (not isinstance(verb["csharp"], str) or not CS_IDENT.match(verb["csharp"])):
            fail(f"{path}.csharp", "must be a PascalCase C# method name")
        cs_key = cs_path(verb)
        if cs_key in cs_seen:
            fail(path, f"C# member {'.'.join(cs_key)} collides with another verb")
        cs_seen.add(cs_key)
        one_line(verb["summary"], f"{path}.summary")
        if not isinstance(verb["idempotent"], bool):
            fail(f"{path}.idempotent", "must be a boolean")
        check_record(verb["args"], f"{path}.args", types)
        check_record(verb["returns"], f"{path}.returns", types)
        if not verb["returns"]["properties"]:
            fail(f"{path}.returns", "must declare at least one property")
        codes = verb["errors"]
        if not isinstance(codes, list) or not codes or len(set(codes)) != len(codes):
            fail(f"{path}.errors", "must be a non-empty list of unique codes")
        for code in codes:
            if code not in errors:
                fail(f"{path}.errors", f"unknown error code {code!r}")
        entries = need_keys(verb["hosts"], f"{path}.hosts", HOSTS)
        namespace = m.group(1)
        for host in HOSTS:
            entry = entries[host]
            hpath = f"{path}.hosts.{host}"
            if entry is None:
                continue
            need_keys(entry, hpath, HOST_ENTRY_KEYS)
            if entry["status"] not in STATUSES:
                fail(f"{hpath}.status", f"must be one of {list(STATUSES)}")
            one_line(entry["impl"], f"{hpath}.impl")
            one_line(entry["notes"], f"{hpath}.notes", allow_empty=True)
            if entry["status"] != "planned" and (entry["status"] == "host_specific") != (namespace == host):
                fail(f"{hpath}.status", "available namespaced verbs must use host_specific, neutral verbs implemented")
        if namespace is not None:
            if any(entries[h] is not None for h in HOSTS if h != namespace):
                fail(f"{path}.hosts", "a host-namespaced verb is null on every other host")
            if entries[namespace] is None:
                fail(f"{path}.hosts.{namespace}", "a host-namespaced verb must be available on its host")
        elif all(entries[h] is None for h in HOSTS):
            fail(f"{path}.hosts", "a neutral verb needs at least one host entry")
    missing = [v for v in V1_VERBS if v not in seen]
    if missing:
        fail("$.verbs", f"missing v1 verbs {missing}")
    return reg


# ---------------------------------------------------------------------------------------------
# Rendering (pure functions of the validated registry)
# ---------------------------------------------------------------------------------------------

def mcp_name(verb_name: str) -> str:
    return verb_name.replace(".", "_")


def pascal(snake: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in snake.split("_"))


def camel(snake: str) -> str:
    p = pascal(snake)
    out = p[:1].lower() + p[1:]
    return f"@{out}" if out in CS_KEYWORDS else out


def cs_path(verb: dict) -> tuple[str, ...]:
    parts = verb["name"].split(".")
    method = verb.get("csharp") or pascal(parts[-1])
    return tuple(pascal(p) for p in parts[:-1]) + (method,)


def ref_name(schema: dict) -> str | None:
    ref = schema.get("$ref")
    return REF.match(ref).group(1) if isinstance(ref, str) else None


def label(schema: dict) -> str:
    name = ref_name(schema)
    if name:
        return name
    if schema["type"] == "array":
        return f"{label(schema['items'])}[]"
    return schema["type"]


def arg_list(record: dict) -> str:
    required = record["required"]
    parts = []
    for name, schema in record["properties"].items():
        if name in required:
            parts.append(f"{name}: {label(schema)}")
        elif "default" in schema:
            parts.append(f"{name}?: {label(schema)} = {json.dumps(schema['default'])}")
        else:
            parts.append(f"{name}?: {label(schema)}")
    return ", ".join(parts)


def returns_label(record: dict) -> str:
    required = record["required"]
    parts = [f"{n}{'' if n in required else '?'}: {label(s)}" for n, s in record["properties"].items()]
    return "{" + ", ".join(parts) + "}"


def prompt_for(reg: dict, host: str) -> list[str]:
    info = reg["hosts"][host]
    guidance = (
        "Verb arguments and return records describe the intended operation. "
        "Use the mapped leaf-std functions and their exact C# signatures below. "
        "Verb names are not callable C# methods."
        if host == "autocad"
        else "Ctx.Leaf wraps the host API. Call the C# methods shown after each verb name. "
        "Use new LeafPoint(x, y, z) and new LeafPolyline(points, closed). IDs are strings."
    )
    lines = [
        f"Leaf pieces (registry v{reg['registryVersion']}) for {info['label']}. {guidance}",
        f"Units: {info['units']}",
        f"Batch: {info['batch']}",
    ]
    if host == "autocad":
        lines.append("Types:")
        lines += [f"- {name} = {schema['summary']}" for name, schema in reg["types"].items()]
    elif host == "archicad":
        lines.append("Archicad uses pens and ignores color. 2D drawing ignores Z.")
    else:
        lines.append("Omit layer and color. Revit uses model lines for drawing.")
    verbs = [v for v in reg["verbs"] if v["hosts"][host] is not None and v["hosts"][host]["status"] in PROMPTED_STATUSES]
    if verbs:
        lines.append(f"Verbs on {info['label']} (use only these):")
        for v in verbs:
            entry = v["hosts"][host]
            if host != "autocad":
                lines.append(f"- {v['name']}: {entry['impl']}{entry['notes']}")
                continue
            line = (
                f"- {v['name']}({arg_list(v['args'])})"
                f" -> {returns_label(v['returns'])} : {v['summary']}"
            )
            line += f" [leaf-std: {entry['impl']}]"
            if entry["notes"]:
                line += f" {entry['notes']}"
            lines.append(line)
    else:
        lines.append(f"Verbs on {info['label']}: none implemented yet; do not call any verb.")
    lines.append("Rules:")
    lines += [f"- {rule['text']}" for rule in reg["rules"]]
    lines.append("Error codes: " + "; ".join(f"{code} ({text})" for code, text in reg["errors"].items()))
    return lines


def inline(schema: dict, types: dict) -> dict:
    """Resolve $ref into self-contained JSON Schema for MCP clients; drops registry-only keys."""
    name = ref_name(schema)
    if name:
        base = {k: v for k, v in types[name].items() if k not in TYPE_EXTRA_KEYS}
        merged = inline(base, types)
        merged.update({k: v for k, v in schema.items() if k != "$ref"})
        return merged
    out: dict = {}
    for key, value in schema.items():
        if key == "properties":
            out[key] = {n: inline(s, types) for n, s in value.items()}
        elif key == "items":
            out[key] = inline(value, types)
        else:
            out[key] = value
    return out


def mcp_tools(reg: dict) -> list[dict]:
    tools = []
    for verb in reg["verbs"]:
        support = ", ".join(f"{h} {e['status']}" for h, e in verb["hosts"].items() if e is not None)
        tools.append({
            "name": mcp_name(verb["name"]),
            "description": f"{verb['summary']} Hosts: {support}.",
            "inputSchema": inline(verb["args"], reg["types"]),
        })
    return tools


def cs_type(schema: dict, types: dict) -> str:
    name = ref_name(schema)
    if name:
        return types[name]["x-leaf-csharp"]
    kind = schema["type"]
    if kind == "array":
        return f"IReadOnlyList<{cs_type(schema['items'], types)}>"
    if kind == "object":
        return "IReadOnlyDictionary<string, object>"
    return {"string": "string", "number": "double", "integer": "int", "boolean": "bool"}[kind]


def cs_literal(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    return repr(value)


def cs_params(record: dict, types: dict, *, pascal_names: bool) -> str:
    """Required first (C# needs optional parameters last), each group in registry order."""
    required = record["required"]
    props = record["properties"]
    order = [n for n in props if n in required] + [n for n in props if n not in required]
    parts = []
    for name in order:
        schema = props[name]
        ident = pascal(name) if pascal_names else camel(name)
        typ = cs_type(schema, types)
        if name in required:
            parts.append(f"{typ} {ident}")
        elif "default" in schema:
            parts.append(f"{typ} {ident} = {cs_literal(schema['default'])}")
        else:
            parts.append(f"{typ}? {ident} = null")
    return ", ".join(parts)


def cs_signatures(reg: dict, host: str) -> list[str]:
    types = reg["types"]
    verbs = [v for v in reg["verbs"] if v["hosts"][host] is not None]
    lines = [
        f"// Leaf pieces C# facade for {reg['hosts'][host]['label']}, registry v{reg['registryVersion']}. Signatures only (documentation); bodies land with the host implementation.",
        "static class Leaf",
        "{",
    ]
    for name, schema in types.items():
        if schema["type"] == "object":
            lines.append(f"    public sealed record {name}({cs_params(schema, types, pascal_names=True)});")
    results: dict[str, str] = {}
    for verb in verbs:
        props = verb["returns"]["properties"]
        if len(props) > 1:
            record = "".join(cs_path(verb)) + "Result"
            results[verb["name"]] = record
            lines.append(f"    public sealed record {record}({cs_params(verb['returns'], types, pascal_names=True)});")
    classes: dict[str, list[dict]] = {}
    for verb in verbs:
        classes.setdefault(".".join(cs_path(verb)[:-1]), []).append(verb)
    for cls, members in classes.items():
        nest = cls.split(".")
        indent = "    "
        for part in nest:
            lines.append(f"{indent}public static class {part}")
            lines.append(f"{indent}{{")
            indent += "    "
        for verb in members:
            entry = verb["hosts"][host]
            props = verb["returns"]["properties"]
            ret = results.get(verb["name"]) or cs_type(next(iter(props.values())), types)
            lines.append(f"{indent}/// {verb['name']}: {verb['summary']} [{entry['status']}: {entry['impl']}]")
            lines.append(f"{indent}public static {ret} {cs_path(verb)[-1]}({cs_params(verb['args'], types, pascal_names=False)});")
        for _ in nest:
            indent = indent[:-4]
            lines.append(f"{indent}}}")
    lines.append("}")
    return lines


def ts_string_lines(lines: list[str], indent: str) -> str:
    body = "".join(f"{indent}  {json.dumps(line, ensure_ascii=True)},\n" for line in lines)
    return f"[\n{body}{indent}].join(\"\\n\")"


def render(raw: bytes, reg: dict) -> str:
    digest = hashlib.sha256(raw).hexdigest()
    prompts = "".join(f"  {host}: {ts_string_lines(prompt_for(reg, host), '  ')},\n" for host in HOSTS)
    tools = "[\n" + "".join(f"  {json.dumps(t, ensure_ascii=True)},\n" for t in mcp_tools(reg)) + "]"
    host_union = " | ".join(json.dumps(h) for h in HOSTS)
    return (
        "// GENERATED by scripts/pieces_gen.py from pieces-registry.json. Do not edit by hand: change the\n"
        "// registry, then run `python scripts/pieces_gen.py`; `python scripts/pieces_gen.py --check` fails when stale.\n"
        "\n"
        f"export const PIECES_REGISTRY_VERSION = {reg['registryVersion']};\n"
        "\n"
        "/** sha256 of pieces-registry.json with CRLF normalized to LF. */\n"
        f"export const PIECES_REGISTRY_SHA256 = {json.dumps(digest)};\n"
        "\n"
        f"export type PiecesHost = {host_union};\n"
        "\n"
        "export interface PiecesMcpTool {\n"
        "  readonly name: string;\n"
        "  readonly description: string;\n"
        "  readonly inputSchema: Readonly<Record<string, unknown>>;\n"
        "}\n"
        "\n"
        "/** Static per-host prompt sections, fixed at generation time; no runtime interpolation. */\n"
        "const PIECES_PROMPTS: Readonly<Record<PiecesHost, string>> = {\n"
        f"{prompts}"
        "};\n"
        "\n"
        "/** The pieces prompt section for one host. Fails closed on a host outside PiecesHost. */\n"
        "export function piecesPromptFor(host: PiecesHost): string {\n"
        "  if (!Object.prototype.hasOwnProperty.call(PIECES_PROMPTS, host)) {\n"
        "    throw new Error(\"unknown pieces host\");\n"
        "  }\n"
        "  return PIECES_PROMPTS[host];\n"
        "}\n"
        "\n"
        "/** Every verb as an MCP tool: dotted verb name with \".\" -> \"_\", $ref types inlined. */\n"
        f"export const PIECES_MCP_TOOLS: readonly PiecesMcpTool[] = {tools};\n"
        "\n"
        "/** Typed AutoCAD facade signatures (documentation for the host implementation slice). */\n"
        f"export const PIECES_CSHARP_SIGNATURES_AUTOCAD = {ts_string_lines(cs_signatures(reg, 'autocad'), '')};\n"
    )


# ---------------------------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------------------------

def write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".pieces-gen-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 if the registry is invalid or the output is stale")
    mode.add_argument("--stdout", action="store_true", help="print the generated file; write nothing")
    args = ap.parse_args(argv)
    try:
        raw, data = read_registry()
        reg = validate(data)
        text = render(raw, reg)
    except RegistryError as exc:
        print(f"pieces_gen: INVALID registry: {exc}", file=sys.stderr)
        return 1
    rel = GENERATED.relative_to(REPO).as_posix()
    if args.stdout:
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode("utf-8"))  # LF bytes, same as the file (no CRLF translation)
        return 0
    if args.check:
        current = GENERATED.read_bytes().replace(b"\r\n", b"\n") if GENERATED.is_file() else None
        if current != text.encode("utf-8"):
            print(f"pieces_gen: STALE {rel}; run `python scripts/pieces_gen.py`", file=sys.stderr)
            return 1
        print(f"pieces_gen: OK {rel} matches the registry ({len(reg['verbs'])} verbs, v{reg['registryVersion']})")
        return 0
    write_atomic(GENERATED, text)
    print(f"pieces_gen: wrote {rel} ({len(reg['verbs'])} verbs, v{reg['registryVersion']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
