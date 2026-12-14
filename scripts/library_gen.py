#!/usr/bin/env python3
"""Validate the Leaf library entries and generate the library index from them (audit F061, slice 1).

    python scripts/library_gen.py                      validate, then rewrite the generated files
    python scripts/library_gen.py --check              exit 1 if any record is invalid, any generated file
                                                       is stale, or a published id@version changed digest
    python scripts/library_gen.py --stdout index.json  validate, then print one generated file; writes nothing
    python scripts/library_gen.py --root <dir>         run against another tree (default: this checkout)
    --source-root <repo>=<path>                        (repeatable) a local clone of leaf-studio or Branch2025; the
                                                       digests of that repo's sources are checked with
                                                       `git -C <path> show <revision>:<file>`
    --strict-roots                                     fail, instead of warning, when a source's repo has no
                                                       --source-root (local verification passes roots and this flag)
    --allow-missing-roots                              accepted no-op alias of the default (warn on missing roots)

Inputs: harness/src/vendor/mushy-author/registry/pieces-registry.json plus harness/library/pieces-overlay.json
give one public leaf.pieces.<verb> entry per pieces verb; harness/library/entries/<id>@<version>.json holds
hand-written public entries. Outputs: harness/src/agent/library/index.generated.json, its typed
wrapper index.generated.ts (LIBRARY_INDEX_SHA256) and the append-only harness/library/published.json.
Integers outside +/-(2^53 - 1) are refused anywhere in an input: JavaScript would round them, the digest
would no longer match and the registry would silently drop the entry.

Contract: stdlib only; deterministic (the same input bytes always give the same output bytes); fails closed
with one line naming the file, the JSON path and the rule it broke. Inputs are bounded (1 MiB, nesting 64).
Line endings are normalized (CRLF -> LF) before hashing and comparing. An entry digest is the SHA-256 of
its canonical JSON without the digest, the lifecycle fields and the source revisions, so a rebase never
changes a digest, while any content change does and then needs a version bump.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_REL = "harness/src/vendor/mushy-author/registry/pieces-registry.json"
PIECES_TS_REL = "harness/src/vendor/mushy-author/registry/pieces.generated.ts"
OVERLAY_REL = "harness/library/pieces-overlay.json"
SCHEMA_REL = "harness/library/schema/library-entry.v1.schema.json"
ENTRIES_REL = "harness/library/entries"
PUBLISHED_REL = "harness/library/published.json"
INDEX_JSON_REL = "harness/src/agent/library/index.generated.json"
INDEX_TS_REL = "harness/src/agent/library/index.generated.ts"
OUTPUTS = {"index.json": INDEX_JSON_REL, "index.ts": INDEX_TS_REL, "published.json": PUBLISHED_REL}

MAX_BYTES = 1 << 20  # bounded read per input file
MAX_DEPTH = 64  # bounded JSON nesting per input file
MAX_ENTRY_FILES = 4096  # bounded directory scan
MAX_SAFE_INTEGER = 2 ** 53 - 1  # JavaScript Number.MAX_SAFE_INTEGER; larger integers round in the registry
GIT_TIMEOUT_S = 30  # bounded per `git show` of a cross-repo source
CROSS_REPOS = ("leaf-studio", "Branch2025")  # repos whose sources are read through --source-root

ENTRY_SCHEMA = "leaf.library-entry.v1"
INDEX_SCHEMA = "leaf.library-index.v1"
OVERLAY_SCHEMA = "leaf.library-pieces-overlay.v1"
PUBLISHED_SCHEMA = "leaf.library-published.v1"
LIFECYCLE_KEYS = ("status", "replaced_by", "verification", "known_failures")
PIECES_HOSTS = ("autocad", "archicad", "revit")
PIECES_STATUS = {"implemented": "implemented", "host_specific": "implemented", "planned": "planned"}
PIECES_UNITS = {"drawing": "drawing", "drawing^2": "drawing2", "mm": "mm", "cm": "cm", "m": "m",
                "in": "in", "ft": "ft", "deg": "deg"}
POSITION_TYPES = ("Point", "Polyline")  # pieces types carrying drawing coordinates
DRAWING_EFFECTS = ("none", "read", "add", "modify", "delete")
OVERLAY_VERB_KEYS = ("drawing", "avoid_when", "keywords", "examples", "aliases", "version")

VERB_NAME = re.compile(r"^(?:(?:autocad|archicad|revit)\.)?[a-z][a-z0-9]*\.[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
REF = re.compile(r"^#/types/([A-Z][A-Za-z0-9]*)$")
DEF_REF = re.compile(r"^#/\$defs/([A-Za-z0-9_]+)$")
RANGE = re.compile(r"^(=|\^|~|>=)([0-9]+)\.([0-9]+)\.([0-9]+)(?: <([0-9]+)\.([0-9]+)\.([0-9]+))?$")
VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
REVISION = re.compile(r"^[0-9a-f]{40}$")
CONTROL = re.compile(r"[\x00-\x1f\x7f  ]")


class LibraryError(Exception):
    """An input is invalid; the message names the file, the JSON path and the rule it broke."""


def fail(where: str, msg: str) -> None:
    raise LibraryError(f"{where}: {msg}")


# ---------------------------------------------------------------------------------------------
# Bounded, fail-closed reading
# ---------------------------------------------------------------------------------------------

def read_text(root: Path, rel: str) -> bytes:
    """LF-normalized bytes of a repo file; refuses anything over MAX_BYTES."""
    path = root / rel
    if not path.is_file():
        fail(rel, "file missing")
    with path.open("rb") as fh:
        raw = fh.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        fail(rel, f"larger than {MAX_BYTES} bytes")
    return raw.replace(b"\r\n", b"\n")


def check_depth(text: str, rel: str) -> None:
    """Refuse JSON nested deeper than MAX_DEPTH before the recursive parser sees it."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                fail(rel, f"JSON nested deeper than {MAX_DEPTH}")
        elif ch in "]}":
            depth -= 1


def load_json(root: Path, rel: str, *, strict_numbers: bool) -> object:
    raw = read_text(root, rel)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(rel, f"not UTF-8: {exc}")
    check_depth(text, rel)

    def pairs(items: list[tuple[str, object]]) -> dict:
        out: dict = {}
        for key, value in items:
            if key in out:
                fail(rel, f"duplicate JSON key {key!r}")
            out[key] = value
        return out

    def constant(name: str) -> object:
        fail(rel, f"non-finite number {name} is not JSON")

    def parse_float(literal: str) -> float:
        # Python and TypeScript must print identical canonical bytes, so records refuse exponents.
        if strict_numbers and ("e" in literal or "E" in literal):
            fail(rel, f"number {literal} uses an exponent; write it in plain decimal")
        return float(literal)

    def parse_int(literal: str) -> int:
        # Fails closed before Python builds an unbounded int; JavaScript cannot represent it exactly.
        if len(literal.lstrip("-")) > 16 or abs(int(literal)) > MAX_SAFE_INTEGER:
            fail(rel, f"integer {literal[:24]} is outside +/-(2^53 - 1); JavaScript would round it")
        return int(literal)

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant, parse_float=parse_float,
                          parse_int=parse_int)
    except json.JSONDecodeError as exc:
        fail(rel, f"not JSON: {exc}")
    except RecursionError:
        fail(rel, f"JSON nested deeper than {MAX_DEPTH}")
    return None  # unreachable


def file_ref(root: Path, rel: str) -> dict:
    data = read_text(root, rel)
    return {"path": rel, "sha256": "sha256:" + hashlib.sha256(data).hexdigest(), "bytes": len(data)}


# ---------------------------------------------------------------------------------------------
# JSON Schema subset (exactly the keywords library-entry.v1 uses), run against the schema file
# ---------------------------------------------------------------------------------------------

JSON_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}
KNOWN_KEYWORDS = frozenset({
    "$schema", "$id", "$defs", "$ref", "type", "const", "enum", "pattern", "minLength", "maxLength",
    "minimum", "maximum", "exclusiveMinimum", "minItems", "maxItems", "uniqueItems", "items", "contains",
    "required", "properties", "additionalProperties", "propertyNames", "allOf", "if", "then", "else", "not",
})


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def same_json(a: object, b: object) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):  # JSON true is never the number 1
        return a is b
    return canonical(a) == canonical(b)


class Schema:
    """Validates records with the keywords of library-entry.v1; an unknown keyword is an error."""

    def __init__(self, doc: object) -> None:
        if not isinstance(doc, dict) or doc.get("type") != "object":
            fail(SCHEMA_REL, "must be a JSON Schema object")
        self.doc = doc
        self.defs = doc.get("$defs", {})
        self.patterns: dict[str, re.Pattern] = {}
        self._audit(doc, "$")

    def _audit(self, node: object, path: str) -> None:
        if not isinstance(node, dict):
            fail(SCHEMA_REL, f"{path} must be a schema object")
        unknown = sorted(set(node) - KNOWN_KEYWORDS)
        if unknown:
            fail(SCHEMA_REL, f"{path} uses keywords this validator does not implement: {unknown}")
        if "$ref" in node:
            m = DEF_REF.match(node["$ref"])
            if not m or m.group(1) not in self.defs:
                fail(SCHEMA_REL, f"{path} dangling $ref {node['$ref']!r}")
        if "pattern" in node:
            try:
                self.patterns[node["pattern"]] = re.compile(node["pattern"])
            except re.error as exc:
                fail(SCHEMA_REL, f"{path}.pattern does not compile: {exc}")
        for key in ("items", "contains", "if", "then", "else", "not", "propertyNames"):
            if key in node:
                self._audit(node[key], f"{path}.{key}")
        for key in ("properties", "$defs"):
            for name, sub in node.get(key, {}).items():
                self._audit(sub, f"{path}.{key}.{name}")
        for i, sub in enumerate(node.get("allOf", [])):
            self._audit(sub, f"{path}.allOf[{i}]")

    def errors(self, inst: object) -> list[str]:
        out: list[str] = []
        self._check(inst, self.doc, "$", out)
        return out

    def _ok(self, inst: object, node: dict) -> bool:
        probe: list[str] = []
        self._check(inst, node, "$", probe)
        return not probe

    def _check(self, inst: object, node: dict, path: str, out: list[str]) -> None:
        if "$ref" in node:
            self._check(inst, self.defs[DEF_REF.match(node["$ref"]).group(1)], path, out)
        if "type" in node and not JSON_TYPES[node["type"]](inst):
            out.append(f"{path} must be {node['type']}")
            return
        if "const" in node and not same_json(inst, node["const"]):
            out.append(f"{path} must be {node['const']!r}")
        if "enum" in node and not any(same_json(inst, e) for e in node["enum"]):
            out.append(f"{path} must be one of {node['enum']}")
        if isinstance(inst, str):
            if "minLength" in node and len(inst) < node["minLength"]:
                out.append(f"{path} shorter than {node['minLength']}")
            if "maxLength" in node and len(inst) > node["maxLength"]:
                out.append(f"{path} longer than {node['maxLength']}")
            if "pattern" in node and not self.patterns[node["pattern"]].search(inst):
                out.append(f"{path} does not match {node['pattern']}")
        if JSON_TYPES["number"](inst):
            if "minimum" in node and inst < node["minimum"]:
                out.append(f"{path} below {node['minimum']}")
            if "maximum" in node and inst > node["maximum"]:
                out.append(f"{path} above {node['maximum']}")
            if "exclusiveMinimum" in node and inst <= node["exclusiveMinimum"]:
                out.append(f"{path} not above {node['exclusiveMinimum']}")
        if isinstance(inst, list):
            if "minItems" in node and len(inst) < node["minItems"]:
                out.append(f"{path} has fewer than {node['minItems']} items")
            if "maxItems" in node and len(inst) > node["maxItems"]:
                out.append(f"{path} has more than {node['maxItems']} items")
            if node.get("uniqueItems") and len({canonical(v) for v in inst}) != len(inst):
                out.append(f"{path} items are not unique")
            if "items" in node:
                for i, item in enumerate(inst):
                    self._check(item, node["items"], f"{path}[{i}]", out)
            if "contains" in node and not any(self._ok(item, node["contains"]) for item in inst):
                out.append(f"{path} contains no matching item")
        if isinstance(inst, dict):
            for key in node.get("required", []):
                if key not in inst:
                    out.append(f"{path} missing {key!r}")
            props = node.get("properties", {})
            for key, value in inst.items():
                if key in props:
                    self._check(value, props[key], f"{path}.{key}", out)
                elif node.get("additionalProperties") is False:
                    out.append(f"{path} unknown key {key!r}")
                if "propertyNames" in node:
                    self._check(key, node["propertyNames"], f"{path}.{key}(name)", out)
        for sub in node.get("allOf", []):
            self._check(inst, sub, path, out)
        if "if" in node:
            branch = node.get("then") if self._ok(inst, node["if"]) else node.get("else")
            if branch is not None:
                self._check(inst, branch, path, out)
        if "not" in node and self._ok(inst, node["not"]):
            out.append(f"{path} matches a forbidden schema")


def check_canonical(value: object, path: str, where: str) -> None:
    """Values whose canonical JSON would differ between Python and TypeScript are refused."""
    if isinstance(value, dict):
        for key, sub in value.items():
            if not key.isascii() or CONTROL.search(key):
                fail(where, f"{path}: key {key!r} must be ASCII without control characters")
            check_canonical(sub, f"{path}.{key}", where)
    elif isinstance(value, list):
        for i, sub in enumerate(value):
            check_canonical(sub, f"{path}[{i}]", where)
    elif isinstance(value, str):
        if CONTROL.search(value):
            fail(where, f"{path}: control characters are not allowed")
    elif isinstance(value, int) and not isinstance(value, bool):
        if abs(value) > MAX_SAFE_INTEGER:
            fail(where, f"{path}: integer {value} is outside +/-(2^53 - 1); JavaScript would round it")
    elif isinstance(value, float):
        if not math.isfinite(value) or value.is_integer() or "e" in repr(value):
            fail(where, f"{path}: number {value!r} must be a finite non-integral plain decimal (write integers without .0)")


def entry_digest(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "digest" and k not in LIFECYCLE_KEYS}
    body["sources"] = [{k: v for k, v in src.items() if k != "revision"} for src in entry["sources"]]
    return "sha256:" + hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


def version_key(version: str) -> tuple[int, int, int]:
    m = VERSION.match(version)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def satisfies(version: str, rng: str) -> bool:
    m = RANGE.match(rng)
    if not m:
        return False
    v = version_key(version)
    base = (int(m.group(2)), int(m.group(3)), int(m.group(4)))
    op = m.group(1)
    if op == "=":
        ok = v == base
    elif op == ">=":
        ok = v >= base
    elif op == "~":
        ok = base <= v < (base[0], base[1] + 1, 0)
    elif base[0] > 0:  # ^
        ok = base <= v < (base[0] + 1, 0, 0)
    elif base[1] > 0:
        ok = base <= v < (0, base[1] + 1, 0)
    else:
        ok = base <= v < (0, 0, base[2] + 1)
    if ok and m.group(5) is not None:
        ok = v < (int(m.group(5)), int(m.group(6)), int(m.group(7)))
    return ok


def visible_dependency(src: str, dst: str) -> bool:
    """Public depends on public; firm on public or the same firm; project on those or the same project."""
    if dst == "public" or dst == src:
        return True
    return src.startswith("project:") and dst.startswith("firm:")


# ---------------------------------------------------------------------------------------------
# Building the entries
# ---------------------------------------------------------------------------------------------

def port_type(schema: dict, types: dict, where: str) -> tuple[str, str]:
    """(port type name, base pieces type) for one argument or return schema."""
    if "$ref" in schema:
        m = REF.match(schema["$ref"]) if isinstance(schema["$ref"], str) else None
        if not m or m.group(1) not in types:
            fail(REGISTRY_REL, f"{where}: dangling $ref")
        return m.group(1), m.group(1)
    kind = schema.get("type")
    if kind == "array":
        inner, base = port_type(schema.get("items", {}), types, f"{where}.items")
        if inner.endswith("[]"):
            fail(REGISTRY_REL, f"{where}: nested arrays have no library port type")
        return inner + "[]", base
    if kind in ("string", "number", "integer", "boolean", "object"):
        return kind.capitalize(), kind
    fail(REGISTRY_REL, f"{where}: unsupported schema type {kind!r}")
    return "", ""  # unreachable


def ports(record: dict, types: dict, where: str) -> list[dict]:
    if not isinstance(record, dict) or not isinstance(record.get("properties"), dict):
        fail(REGISTRY_REL, f"{where}: must declare properties")
    required = record.get("required", [])
    out = []
    for name, schema in record["properties"].items():
        typ, base = port_type(schema, types, f"{where}.{name}")
        if base in POSITION_TYPES:
            unit, frame = "drawing", "world"
        else:
            raw_unit = schema.get("x-leaf-unit")
            if raw_unit is not None and raw_unit not in PIECES_UNITS:
                fail(REGISTRY_REL, f"{where}.{name}: unit {raw_unit!r} has no library unit")
            unit, frame = PIECES_UNITS.get(raw_unit, "none"), "none"
        port = {"name": name, "type": typ, "unit": unit, "frame": frame}
        if name not in required:
            port["optional"] = True
        out.append(port)
    return out


def pieces_entries(root: Path, registry: object, overlay: object) -> list[tuple[str, dict]]:
    if not isinstance(registry, dict) or not isinstance(registry.get("verbs"), list) \
            or not isinstance(registry.get("types"), dict):
        fail(REGISTRY_REL, "must carry verbs and types")
    if not isinstance(overlay, dict) or overlay.get("schema") != OVERLAY_SCHEMA \
            or not isinstance(overlay.get("verbs"), dict) or sorted(overlay) != ["doc", "schema", "verbs"]:
        fail(OVERLAY_REL, f"must be {{schema: {OVERLAY_SCHEMA!r}, doc, verbs}}")
    types = registry["types"]
    names = [v.get("name") if isinstance(v, dict) else None for v in registry["verbs"]]
    extra = sorted(set(overlay["verbs"]) - set(names))
    if extra:
        fail(OVERLAY_REL, f"verbs {extra} are not in the pieces registry")
    sources = [file_ref(root, REGISTRY_REL), file_ref(root, PIECES_TS_REL)]
    entries = []
    for verb in registry["verbs"]:
        name = verb.get("name")
        if not isinstance(name, str) or not VERB_NAME.match(name):
            fail(REGISTRY_REL, f"verb name {name!r} is malformed")
        where = f"$.verbs.{name}"
        ov = overlay["verbs"].get(name)
        if not isinstance(ov, dict):
            fail(OVERLAY_REL, f"{where}: every registry verb needs an overlay record")
        unknown = sorted(set(ov) - set(OVERLAY_VERB_KEYS))
        if unknown:
            fail(OVERLAY_REL, f"{where}: unknown keys {unknown}")
        drawing = ov.get("drawing")
        if drawing not in DRAWING_EFFECTS:
            fail(OVERLAY_REL, f"{where}.drawing must be one of {list(DRAWING_EFFECTS)}")
        aliases = ov.get("aliases", [])
        if not isinstance(aliases, list):
            fail(OVERLAY_REL, f"{where}.aliases must be a list")
        hosts = []
        for host in PIECES_HOSTS:
            info = verb.get("hosts", {}).get(host)
            if info is None:
                continue
            status = PIECES_STATUS.get(info.get("status") if isinstance(info, dict) else None)
            if status is None:
                fail(REGISTRY_REL, f"{where}.hosts.{host}: unknown status")
            hosts.append({"host": host, "status": status})
        writes = drawing in ("add", "modify", "delete")
        entry: dict = {
            "schema": ENTRY_SCHEMA,
            # Library ids allow no underscore; verb names never contain "-", so the mapping is one to one.
            "id": "leaf.pieces." + name.replace("_", "-"),
            "version": ov.get("version", "1.0.0"),
            "aliases": [name] + aliases,
        }
        if "keywords" in ov:
            entry["keywords"] = ov["keywords"]
        entry.update({
            "title": name,
            "purpose": verb.get("summary"),
            "avoid_when": ov.get("avoid_when"),
            "kind": "geometry" if name.startswith("geom.") else "host-adapter",
            "ports": {"inputs": ports(verb.get("args"), types, f"{where}.args"),
                      "outputs": ports(verb.get("returns"), types, f"{where}.returns")},
            "lowers_to": name,
            "hosts": hosts,
            "side_effects": {"drawing": drawing, "files": "none", "network": "none"},
            "permissions": ["drawing.write"] if writes else (["drawing.read"] if drawing == "read" else []),
            "undo": {"mode": "host-transaction" if writes else "not-needed", "verified_on": "none"},
            "cost": {"class": "instant" if drawing == "none" else "seconds"},
            "sources": [{"repo": "leaf-web-demo", "revision": None, "target": "studio", "files": sources}],
            "license": {"spdx": "LicenseRef-Leaf-Proprietary", "redistribution": "ship"},
            "digest": None,
        })
        if "examples" in ov:
            entry["examples"] = ov["examples"]
        entry.update({
            "owner": "team:leaf-pieces",
            "verification": {"state": "implemented-unverified"
                             if any(h["status"] == "implemented" for h in hosts) else "not-started"},
            "visibility": "public",
            "status": "active",
        })
        entry["digest"] = entry_digest(entry)
        entries.append((OVERLAY_REL, entry))
    return entries


def hand_written_entries(root: Path) -> list[tuple[str, dict]]:
    folder = root / ENTRIES_REL
    if not folder.is_dir():
        return []
    files = sorted(p.name for p in folder.iterdir() if p.suffix == ".json")
    if len(files) > MAX_ENTRY_FILES:
        fail(ENTRIES_REL, f"more than {MAX_ENTRY_FILES} entry files")
    out = []
    for fname in files:
        rel = f"{ENTRIES_REL}/{fname}"
        entry = load_json(root, rel, strict_numbers=True)
        if not isinstance(entry, dict) or "digest" not in entry or "sources" not in entry:
            fail(rel, "must be an entry record with digest and sources")
        if fname != f"{entry.get('id')}@{entry.get('version')}.json":
            fail(rel, "file name must be <id>@<version>.json")
        for i, src in enumerate(entry["sources"] if isinstance(entry["sources"], list) else []):
            if isinstance(src, dict) and src.get("repo") == "leaf-web-demo":
                for j, ref in enumerate(src.get("files", [])):
                    if isinstance(ref, dict) and isinstance(ref.get("path"), str) \
                            and ref.get("store", "git") == "git":
                        actual = file_ref(root, ref["path"])
                        if (ref.get("sha256"), ref.get("bytes")) != (actual["sha256"], actual["bytes"]):
                            fail(rel, f"$.sources[{i}].files[{j}]: {ref['path']} is now {actual['sha256']} "
                                      f"({actual['bytes']} bytes); bump the version and re-record it")
        out.append((rel, entry))
    return out


def parse_source_roots(values: list[str]) -> dict[str, Path]:
    """`<repo>=<path>` pairs -> {repo: clone path}; refuses unknown repos, duplicates and missing directories."""
    roots: dict[str, Path] = {}
    for value in values:
        repo, sep, raw = value.partition("=")
        if not sep or repo not in CROSS_REPOS or not raw:
            fail("--source-root", f"{value!r} must be <repo>=<path> with repo one of {list(CROSS_REPOS)}")
        if repo in roots:
            fail("--source-root", f"{repo} given twice")
        path = Path(raw).resolve()
        if not path.is_dir():
            fail("--source-root", f"{repo}: {raw} is not a directory")
        roots[repo] = path
    return roots


def git_show(clone: Path, revision: str, path: str, where: str) -> bytes:
    """LF-normalized bytes of <revision>:<path> in a local clone; bounded in time and size, fails closed."""
    # revision and path already passed the schema patterns (40 hex; no leading "-"), so neither is an option.
    try:
        out = subprocess.run(["git", "-C", str(clone), "show", f"{revision}:{path}"], capture_output=True,
                             timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail(where, f"git show {revision[:12]}:{path} failed ({exc})")
    if out.returncode != 0:
        fail(where, f"{path} is not readable at {revision} in {clone} (fetch that commit?)")
    if len(out.stdout) > MAX_BYTES:
        fail(where, f"{path} at {revision[:12]} is larger than {MAX_BYTES} bytes")
    return out.stdout.replace(b"\r\n", b"\n")


def check_cross_repo_sources(entries: list[tuple[str, dict]], roots: dict[str, Path],
                             strict: bool) -> list[str]:
    """Checks every leaf-studio and Branch2025 source digest at its pinned revision through --source-root.

    Returns one note per source whose repo has no root; fails closed on them only when strict."""
    missing: list[str] = []
    rootless: set[str] = set()
    for where, entry in entries:
        if where == OVERLAY_REL:
            continue
        label = f"{entry['id']}@{entry['version']}"
        for i, src in enumerate(entry["sources"]):
            repo = src["repo"]
            if repo == "leaf-web-demo":
                continue  # checked against this checkout in hand_written_entries
            if repo not in CROSS_REPOS:
                fail(f"{where} [{label}]", f"$.sources[{i}]: {repo} sources never enter the public index")
            clone = roots.get(repo)
            if clone is None:
                rootless.add(repo)
                missing.append(f"{where} [{label}] $.sources[{i}]: {len(src['files'])} {repo} file digest(s) "
                               f"at {src['revision'][:12]} not checked (no --source-root {repo}=<path>)")
                continue
            for j, ref in enumerate(src["files"]):
                if ref.get("store", "git") != "git":
                    continue
                data = git_show(clone, src["revision"], ref["path"], f"{where} [{label}] $.sources[{i}].files[{j}]")
                actual = "sha256:" + hashlib.sha256(data).hexdigest()
                if (ref["sha256"], ref["bytes"]) != (actual, len(data)):
                    fail(f"{where} [{label}]", f"$.sources[{i}].files[{j}]: {repo} {ref['path']} at "
                                               f"{src['revision'][:12]} is {actual} ({len(data)} bytes); "
                                               "re-record it and bump the version")
    if missing and strict:
        fail("--source-root", f"{len(missing)} cross-repo source(s) unchecked; pass --source-root for "
                              f"{sorted(rootless)} (--strict-roots). First: {missing[0]}")
    return missing


def validate_all(schema: Schema, entries: list[tuple[str, dict]]) -> None:
    by_key: dict[str, tuple[str, dict]] = {}
    for where, entry in entries:
        label = f"{entry.get('id')}@{entry.get('version')}"
        check_canonical(entry, "$", f"{where} [{label}]")
        problems = schema.errors(entry)
        if problems:
            fail(f"{where} [{label}]", "; ".join(problems[:5]))
        if entry["visibility"] != "public":
            fail(f"{where} [{label}]", "only public entries belong in the repo index; firm and project "
                                       "entries live in the tenant's own repo")
        if entry["digest"] != entry_digest(entry):
            fail(f"{where} [{label}]", f"digest is not the content digest {entry_digest(entry)}")
        if label in by_key:
            fail(f"{where} [{label}]", f"duplicate id@version (also in {by_key[label][0]})")
        by_key[label] = (where, entry)
    ids = {e["id"] for _, e in entries}
    alias_owner: dict[str, str] = {}
    for where, entry in entries:
        for alias in entry.get("aliases", []):
            if alias in ids and alias != entry["id"]:
                fail(f"{where} [{entry['id']}]", f"alias {alias!r} collides with an entry id")
            if alias_owner.setdefault(alias, entry["id"]) != entry["id"]:
                fail(f"{where} [{entry['id']}]", f"alias {alias!r} is also an alias of {alias_owner[alias]}")
    # Dependencies: every range parses and resolves to a visible entry; the resolved graph has no cycle.
    edges: dict[str, list[str]] = {}
    for label, (where, entry) in by_key.items():
        edges[label] = []
        for dep in entry.get("dependencies", []):
            hits = sorted((version_key(e["version"]), k) for k, (_, e) in by_key.items()
                          if e["id"] == dep["id"] and satisfies(e["version"], dep["range"])
                          and e["status"] != "revoked")
            if not hits:
                if dep.get("optional"):
                    continue
                fail(f"{where} [{label}]", f"dependency {dep['id']} {dep['range']} resolves to no entry")
            target = by_key[hits[-1][1]][1]
            if not visible_dependency(entry["visibility"], target["visibility"]):
                fail(f"{where} [{label}]", f"dependency {dep['id']} is {target['visibility']}, "
                                           f"not visible to a {entry['visibility']} entry")
            edges[label].append(hits[-1][1])
    state: dict[str, int] = {}  # 1 on the current path, 2 finished; iterative, so no recursion limit
    for start in sorted(edges):
        if state.get(start):
            continue
        state[start] = 1
        stack = [(start, iter(edges[start]))]
        while stack:
            node, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[node] = 2
                stack.pop()
            elif state.get(nxt) == 1:
                trail = [n for n, _ in stack] + [nxt]
                fail(by_key[start][0], f"dependency cycle {' -> '.join(trail)}")
            elif not state.get(nxt):
                state[nxt] = 1
                stack.append((nxt, iter(edges[nxt])))


# ---------------------------------------------------------------------------------------------
# Published digests, source revisions and rendering
# ---------------------------------------------------------------------------------------------

def label_key(label: str) -> tuple[str, tuple[int, int, int]]:
    ident, _, version = label.partition("@")
    return ident, version_key(version)


def read_published(root: Path) -> dict[str, str]:
    if not (root / PUBLISHED_REL).is_file():
        return {}
    doc = load_json(root, PUBLISHED_REL, strict_numbers=True)
    if not isinstance(doc, dict) or doc.get("schema") != PUBLISHED_SCHEMA or not isinstance(doc.get("entries"), dict):
        fail(PUBLISHED_REL, f"must be {{schema: {PUBLISHED_SCHEMA!r}, doc, entries}}")
    for label, digest in doc["entries"].items():
        if not isinstance(digest, str) or not re.match(r"^sha256:[0-9a-f]{64}$", digest) \
                or "@" not in label or not VERSION.match(label.partition("@")[2]):
            fail(PUBLISHED_REL, f"{label!r} must map id@version to sha256:<hex>")
    return dict(doc["entries"])


def check_published(published: dict[str, str], entries: list[tuple[str, dict]]) -> dict[str, str]:
    """Published digests are immutable; new id@versions are appended."""
    merged = dict(published)
    for where, entry in entries:
        label = f"{entry['id']}@{entry['version']}"
        old = published.get(label)
        if old is not None and old != entry["digest"]:
            hint = (f"set a higher \"version\" for {entry['title']} in {OVERLAY_REL}"
                    if where == OVERLAY_REL else f"publish it as a new version file in {ENTRIES_REL}")
            fail(PUBLISHED_REL, f"{label} was published as {old} but its content is now {entry['digest']}; "
                                f"published versions are immutable, so bump its version ({hint})")
        merged[label] = entry["digest"]
    return merged


def recorded_revisions(root: Path) -> dict[str, tuple[str, list[str]]]:
    """id@version -> (digest, source revisions) from the current index, so unchanged entries keep theirs."""
    if not (root / INDEX_JSON_REL).is_file():
        return {}
    try:
        doc = load_json(root, INDEX_JSON_REL, strict_numbers=True)
        return {f"{e['id']}@{e['version']}": (e["digest"], [s["revision"] for s in e["sources"]])
                for e in doc["entries"]}
    except (LibraryError, KeyError, TypeError):
        return {}  # an unreadable index is simply stale; it carries no revisions forward


def head_revision(root: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail("--source-revision", f"git rev-parse HEAD failed ({exc}); pass --source-revision")
    rev = out.stdout.strip()
    if out.returncode != 0 or not REVISION.match(rev):
        fail("--source-revision", "not a git checkout; pass --source-revision <40-hex commit>")
    return rev


def stamp_revisions(root: Path, entries: list[tuple[str, dict]], explicit: str | None) -> None:
    recorded = recorded_revisions(root)
    fresh: list[str] = []
    for where, entry in entries:
        if where != OVERLAY_REL:
            continue  # hand-written records carry their own revisions
        label = f"{entry['id']}@{entry['version']}"
        old = recorded.get(label)
        if old and old[0] == entry["digest"] and len(old[1]) == len(entry["sources"]) \
                and all(isinstance(r, str) and REVISION.match(r) for r in old[1]):
            revisions = old[1]
        else:
            if not fresh:
                fresh.append(explicit or head_revision(root))
            revisions = [fresh[0]] * len(entry["sources"])
        for src, rev in zip(entry["sources"], revisions):
            src["revision"] = rev


def render_index(entries: list[dict]) -> str:
    rows = ",\n".join("    " + json.dumps(e, ensure_ascii=True, separators=(",", ":")) for e in entries)
    return f'{{\n  "schema": "{INDEX_SCHEMA}",\n  "entries": [\n{rows}\n  ]\n}}\n'


def render_published(published: dict[str, str]) -> str:
    rows = ",\n".join(f"    {json.dumps(k)}: {json.dumps(published[k])}" for k in sorted(published, key=label_key))
    return (
        "{\n"
        f'  "schema": "{PUBLISHED_SCHEMA}",\n'
        '  "doc": "Append-only: id@version -> entry digest for every library entry ever generated. '
        'scripts/library_gen.py --check fails when a published version\'s content changes; bump the version instead.",\n'
        f'  "entries": {{\n{rows}\n  }}\n'
        "}\n"
    )


TS_TYPES = """\
export type LibraryHost = "autocad" | "archicad" | "revit" | "studio";
export type LibraryUnit =
  | "none" | "drawing" | "drawing2" | "mm" | "cm" | "m" | "in" | "ft" | "deg" | "mdeg" | "m2" | "m3" | "W" | "kW" | "count";

export interface LibraryFileRef {
  readonly path: string;
  readonly sha256: string;
  readonly bytes: number;
  readonly store?: "git" | "blob";
}

export interface LibraryPort {
  readonly name: string;
  readonly type: string;
  readonly unit: LibraryUnit;
  readonly frame: "none" | "world" | "site-lower-left" | "entity-local";
  readonly optional?: boolean;
  readonly schema?: Readonly<Record<string, unknown>>;
}

export interface LibraryQuantity {
  readonly value: number;
  readonly unit: LibraryUnit;
}

export interface LibraryEntry {
  readonly schema: "leaf.library-entry.v1";
  readonly id: string;
  readonly version: string;
  readonly aliases?: readonly string[];
  readonly keywords?: readonly string[];
  readonly title: string;
  readonly purpose: string;
  readonly avoid_when: readonly string[];
  readonly guidance?: readonly string[];
  readonly kind: "ui" | "geometry" | "host-adapter" | "calc" | "asset" | "data" | "recipe";
  readonly backlog_ids?: readonly string[];
  readonly ports: { readonly inputs: readonly LibraryPort[]; readonly outputs: readonly LibraryPort[] };
  readonly tolerances?: { readonly length?: LibraryQuantity; readonly area?: LibraryQuantity; readonly angle_deg?: number };
  readonly dependencies?: readonly { readonly id: string; readonly range: string; readonly optional?: boolean }[];
  readonly lowers_to?: string;
  readonly hosts: readonly {
    readonly host: LibraryHost;
    readonly min?: number;
    readonly max?: number;
    readonly sdk?: { readonly name: string; readonly range: string };
    readonly status: "implemented" | "preview-only" | "unrouted" | "planned";
  }[];
  readonly side_effects: {
    readonly drawing: "none" | "read" | "add" | "modify" | "delete";
    readonly files: "none" | "read-local" | "write-local";
    readonly network: "none";
  };
  readonly permissions: readonly ("drawing.read" | "drawing.write" | "file.read" | "file.write")[];
  readonly undo: {
    readonly mode: "not-needed" | "host-transaction" | "compensating" | "unsupported";
    readonly verified_on: "none" | "unit" | "emulator" | "native";
  };
  readonly cost: { readonly class: "instant" | "seconds" | "minutes"; readonly max_elements?: number; readonly contract_tokens?: number };
  readonly sources: readonly {
    readonly repo: "leaf-web-demo" | "leaf-studio" | "Branch2025" | "tenant";
    readonly revision: string;
    readonly target: LibraryHost;
    readonly files: readonly LibraryFileRef[];
  }[];
  readonly license: {
    readonly spdx: string;
    readonly attribution?: string;
    readonly redistribution: "ship" | "fetch-on-demand" | "reference-only";
  };
  readonly digest: string;
  readonly examples?: readonly { readonly args: Readonly<Record<string, unknown>>; readonly note?: string }[];
  readonly fixtures?: readonly { readonly level: "unit" | "emulator" | "native"; readonly input: LibraryFileRef; readonly oracle?: LibraryFileRef }[];
  readonly previews?: readonly LibraryFileRef[];
  readonly known_failures?: readonly { readonly code: string; readonly summary: string; readonly evidence?: string }[];
  readonly fast_path?: { readonly module: string; readonly export: string };
  readonly owner: string;
  readonly verification: {
    readonly state:
      | "verified-native" | "verified-emulator" | "verified-unit-or-browser"
      | "implemented-unverified" | "partial" | "not-started";
    readonly last_verified?: { readonly host: LibraryHost; readonly host_version: string; readonly date: string; readonly receipt: string };
  };
  readonly visibility: string;
  readonly status: "active" | "deprecated" | "revoked";
  readonly replaced_by?: string;
}

export interface LibraryIndex {
  readonly schema: "leaf.library-index.v1";
  readonly entries: readonly LibraryEntry[];
}
"""


def render_ts(index_text: str, count: int) -> str:
    digest = hashlib.sha256(index_text.encode("utf-8")).hexdigest()
    return (
        "// GENERATED by scripts/library_gen.py from the library entries. Do not edit by hand: change the\n"
        "// inputs, then run `python scripts/library_gen.py`; `python scripts/library_gen.py --check` fails when stale.\n"
        "\n"
        'import index from "./index.generated.json" with { type: "json" };\n'
        "\n"
        "/** sha256 (hex) of index.generated.json with CRLF normalized to LF. */\n"
        f"export const LIBRARY_INDEX_SHA256 = {json.dumps(digest)};\n"
        "\n"
        "/** Number of entries in the index (public entries only). */\n"
        f"export const LIBRARY_INDEX_COUNT = {count};\n"
        "\n"
        f"{TS_TYPES}"
        "\n"
        "/** The public library index, sorted by id then version. Validated by the generator, not at runtime. */\n"
        "export const LIBRARY_INDEX: LibraryIndex = index as unknown as LibraryIndex;\n"
    )


def generate(root: Path, explicit_revision: str | None, source_roots: dict[str, Path] | None = None,
             strict_roots: bool = False) -> tuple[dict[str, str], int, list[str]]:
    """(rel path -> expected LF text for every generated file, entry count, unchecked cross-repo sources);
    raises LibraryError on any invalid input."""
    schema = Schema(load_json(root, SCHEMA_REL, strict_numbers=False))
    registry = load_json(root, REGISTRY_REL, strict_numbers=False)
    overlay = load_json(root, OVERLAY_REL, strict_numbers=True)
    entries = pieces_entries(root, registry, overlay) + hand_written_entries(root)
    published = check_published(read_published(root), entries)
    stamp_revisions(root, entries, explicit_revision)
    validate_all(schema, entries)
    unchecked = check_cross_repo_sources(entries, source_roots or {}, strict_roots)
    ordered = sorted((e for _, e in entries), key=lambda e: (e["id"], version_key(e["version"])))
    index_text = render_index(ordered)
    return {
        INDEX_JSON_REL: index_text,
        INDEX_TS_REL: render_ts(index_text, len(ordered)),
        PUBLISHED_REL: render_published(published),
    }, len(ordered), unchecked


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".library-gen-", suffix=".tmp", dir=path.parent)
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
    mode.add_argument("--check", action="store_true", help="exit 1 if any input is invalid or any output is stale")
    mode.add_argument("--stdout", choices=sorted(OUTPUTS), help="print one generated file; write nothing")
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="repository root to read and write")
    ap.add_argument("--source-revision", help="40-hex commit recorded for new or changed entries (default: HEAD)")
    ap.add_argument("--source-root", action="append", default=[], metavar="REPO=PATH",
                    help=f"local clone used to check that repo's source digests ({', '.join(CROSS_REPOS)}); repeatable")
    ap.add_argument("--strict-roots", action="store_true",
                    help="fail, rather than warn, when a cross-repo source's repo has no --source-root")
    ap.add_argument("--allow-missing-roots", action="store_true",
                    help="no-op alias of the default: missing --source-root repos only warn")
    args = ap.parse_args(argv)
    root = args.root.resolve()
    if args.source_revision is not None and not REVISION.match(args.source_revision):
        print("library_gen: --source-revision must be a 40-hex commit", file=sys.stderr)
        return 1
    try:
        roots = parse_source_roots(args.source_root)
        outputs, count, unchecked = generate(root, args.source_revision, roots, args.strict_roots)
    except LibraryError as exc:
        print(f"library_gen: INVALID {exc}", file=sys.stderr)
        return 1
    for repo in CROSS_REPOS:
        notes = [n for n in unchecked if f"(no --source-root {repo}=<path>)" in n]
        if notes:
            print(f"library_gen: WARNING {len(notes)} {repo} source(s) unchecked (no --source-root {repo}=<path>); "
                  f"first: {notes[0]}", file=sys.stderr)
    if args.stdout:
        sys.stdout.flush()
        sys.stdout.buffer.write(outputs[OUTPUTS[args.stdout]].encode("utf-8"))
        return 0
    if args.check:
        stale = []
        for rel, text in outputs.items():
            path = root / rel
            current = path.read_bytes().replace(b"\r\n", b"\n") if path.is_file() else None
            if current != text.encode("utf-8"):
                stale.append(rel)
        if stale:
            print(f"library_gen: STALE {', '.join(stale)}; run `python scripts/library_gen.py`", file=sys.stderr)
            return 1
        print(f"library_gen: OK {count} entries match their inputs and published digests")
        return 0
    for rel, text in outputs.items():
        write_atomic(root / rel, text)
    print(f"library_gen: wrote {len(outputs)} files ({count} entries)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
