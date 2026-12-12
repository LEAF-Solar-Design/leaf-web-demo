"""Project drawing.write producer: a registered builtin's pure mutations, committed
as exactly one new immutable project drawing version.

Contract (fails closed before any durable write):
- Support comes from trusted registry metadata plus a server-owned builtin file
  listed in PRODUCERS. The tool record never chooses the code that runs.
- The builtin's pure run(intake, params) sees a deep copy of the exact stored
  input version's intake, and must remove an entity that exists, so a no-op
  never becomes a version.
- Its declared by-handle mutations are spliced into the version's ACTUAL source
  DXF bytes (splice_source); unrelated entities, tables and metadata keep their
  exact bytes. Input that cannot be changed faithfully fails closed first.
- The output is published only through
  project_drawing_editor.save_dxf, which owns project role access, checkout
  custody, the parent compare-and-set and idempotent replay. One confirmation
  (Idempotency-Key) maps to one request id, so a replay with changed params or a
  changed parent is refused by the editor's replay fence instead of publishing.

Authored producer (authored_entry / _commit_authored / splice_authored): a
tenant-authored drawing.write tool whose winning catalog tier is the tenant's own
repo and whose body resolves strictly inside that repo. Its code runs ONLY in the
out-of-process sandbox (never imported here); its declared mutations are strictly
validated, limited to a bounded removal / LWPOLYLINE-add / property-edit set, and
spliced into the source bytes under a re-parse fidelity control before save_dxf.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from copy import deepcopy
from pathlib import Path
from uuid import UUID, uuid5

import product_capability_availability as capability_catalog
import deps
import dxf_intake
import entitlements
import mutation_plan
import project_drawing_editor as drawing_editor
import runtime_posture
import solar_project_context as project
import tool_loader
import write_loop
from solar_design_graph import GraphValidationError

SCHEMA = "leaf.project-drawing-write.v1"
_SERVER = Path(__file__).resolve().parent
_BUILTINS = (_SERVER / "builtins").resolve()
# Builtins whose run(intake, params) only DECLARES removed/added entities.
# Listing a name here is the only way a write tool gains a project producer.
PRODUCERS = {"delete-marked-panel": "builtins/delete_marked_panel.py",
             "solar-string-tags": "builtins/solar_string_tags.py",
             "edit-drawing-entities": "builtins/edit_drawing_entities.py"}
_NAMESPACE = UUID("0c01d7a1-5f1e-4b6e-9a51-6f0c3b8e3c1d")
MAX_PARAMS_BYTES = 16 * 1024
MAX_IDEMPOTENCY_KEY = 128


class ProducerRefused(ValueError):
    """`reason` is a short snake_case call-site code for logs (never content,
    handles or layer names); None where the caller attached none."""

    def __init__(self, code, status=409, reason=None):
        super().__init__(code)
        self.code, self.status, self.reason = code, status, reason


def producer_entry(tool):
    """The server-owned builtin file for a trusted project write tool, else None."""
    if not isinstance(tool, dict):
        return None
    name = tool.get("name")
    entry = PRODUCERS.get(name)
    if (entry is None or tool.get("capabilities") != ["drawing.write"]
            or tool.get("kind") != "script" or tool.get("entry") != entry
            or not write_loop.is_write_tool(tool)
            or entitlements.tool_required_capability(tool) != "run_write"
            or tool.get("canonical_only") or "solar" in tool or "graph_input" in tool
            or name in capability_catalog.SOLAR_CAPABILITIES
            or capability_catalog.capability_adapter(name) is not None):
        return None
    return entry


def _strictly_inside(path, root):
    """True when the real, normalised path lies strictly inside the real root."""
    real = os.path.normpath(os.path.realpath(str(path)))
    base = os.path.normpath(os.path.realpath(str(root)))
    return real != base and real.startswith(base + os.sep)


def authored_entry(tool, tenant, source):
    """The resolved tenant-repo body of an eligible authored project write tool, else None.

    Fails closed (None, never raises): only a tenant_repo-tier drawing.write script
    whose declared .py entry resolves strictly inside the requesting tenant's own repo
    and is no platform builtin, Solar tool, adapter or instant/graph tool qualifies.
    """
    try:
        if not isinstance(tool, dict) or not isinstance(tenant, str) or not tenant:
            return None
        name = tool.get("name")
        if not isinstance(name, str) or not name or name in PRODUCERS:
            return None
        if source != deps.TOOL_SOURCE_TENANT_REPO:
            return None
        if not runtime_posture._authored_execution_enabled():
            return None
        if (tool.get("kind") != "script" or tool.get("capabilities") != ["drawing.write"]
                or not write_loop.is_write_tool(tool)
                or entitlements.tool_required_capability(tool) != "run_write"
                or tool.get("canonical_only") or "solar" in tool or "graph_input" in tool
                or tool.get("execution_class") == "instant"
                or name in capability_catalog.SOLAR_CAPABILITIES
                or capability_catalog.capability_adapter(name) is not None):
            return None
        entry = tool.get("entry")
        if (not isinstance(entry, str) or not entry.lower().endswith(".py")
                or tool_loader._is_unsafe_ref(entry)):
            return None
        if tool_loader.is_trusted_builtin_tool(tool, tenant):
            return None
        root = tool_loader._tenant_repo_root(tenant)
        # Tenant-specific repos only: <LEAF_TENANTS_DIR>/<tenant> or an effective pin
        # <root>/<tenant>/<commit>; the legacy shared single repo is refused.
        if root is None or tenant not in (Path(root).name, Path(root).parent.name):
            return None
        local = tool_loader.resolve_local_file(tool, tenant)
        if local is None or not _strictly_inside(local, root):
            return None
        # A server-owned body (server/, authored/, builtins/) is never an authored producer.
        if _strictly_inside(local, _SERVER):
            return None
        return Path(local)
    except Exception:
        return None


def authored_source(tool, tenant):
    """Recompute the winning catalog tier for exactly this tool row, else None."""
    try:
        if not isinstance(tool, dict):
            return None
        name = tool.get("name")
        for row, source in deps.effective_tools_with_provenance(str(tenant)):
            if row.get("name") == name:
                return source if row == tool else None
        return None
    except Exception:
        return None


def _builtin(entry):
    path = (_SERVER / entry).resolve()
    if path.parent != _BUILTINS or not path.is_file():
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    spec = importlib.util.spec_from_file_location("leaf_project_write_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "run", None)):
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    return module


def _handles(intake):
    return {str(row["handle"]) for key in drawing_editor._GEOMETRY
            for row in (intake.get(key) or []) if isinstance(row, dict) and row.get("handle") is not None}


_NOT_REPRESENTABLE = "PROJECT_WRITE_SOURCE_NOT_REPRESENTABLE"
# Group codes that hold a handle reference to another object.
_POINTER_CODES = frozenset(range(320, 370)) | frozenset(range(390, 400)) | {480, 481, 1005}
_VERTEX_CODES = frozenset((10, 20, 30, 40, 41, 42, 91))
_POLYLINE_KEYS = frozenset(("layer", "closed", "pts", "xdata", "handle"))
MAX_ADDED_POINTS = 1024


def _refuse_source(reason=None):
    raise ProducerRefused(_NOT_REPRESENTABLE, 409, reason)


def _tagged(reason, helper, *args):
    """Run a shared (builtin-path) helper from the authored path; a reason-less
    refusal it raises is tagged with this authored call site's reason."""
    try:
        return helper(*args)
    except ProducerRefused as exc:
        if exc.reason is None:
            exc.reason = reason
        raise


class _Pair:
    """One DXF group: integer code, decoded value, and the exact original two lines."""
    __slots__ = ("code", "value", "raw")

    def __init__(self, code, value, raw):
        self.code, self.value, self.raw = code, value, raw


def _pairs(raw):
    if raw.startswith(b"AutoCAD Binary DXF"):
        _refuse_source()
    lines = raw.splitlines(keepends=True)
    if len(lines) % 2:
        _refuse_source()
    pairs = []
    for index in range(0, len(lines), 2):
        code = lines[index].strip()
        if not code.isdigit() or len(code) > 4:
            _refuse_source()
        pairs.append(_Pair(int(code), lines[index + 1].rstrip(b"\r\n").decode("latin-1").strip(),
                           lines[index] + lines[index + 1]))
    return pairs, (b"\r\n" if lines and lines[0].endswith(b"\r\n") else b"\n")


def _section(pairs, name):
    for index in range(len(pairs) - 1):
        if (pairs[index].code, pairs[index].value) == (0, "SECTION") and (
                pairs[index + 1].code, pairs[index + 1].value) == (2, name):
            end = next((j for j in range(index + 2, len(pairs))
                        if (pairs[j].code, pairs[j].value) == (0, "ENDSEC")), None)
            if end is None:
                _refuse_source()
            return index + 2, end
    return None


def _records(pairs, bounds):
    start, end = bounds
    starts = [j for j in range(start, end) if pairs[j].code == 0]
    return list(zip(starts, starts[1:] + [end]))


def _group(code, value, eol):
    return f"{code}".encode("ascii") + eol + value.encode("ascii") + eol


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
            or value in (float("inf"), float("-inf")):
        _refuse_source()
    return repr(float(value))


def _fresh_handle(pairs):
    values = [int(p.value, 16) for p in pairs if p.code in (5, 105)
              and p.value and all(c in "0123456789ABCDEFabcdef" for c in p.value)]
    header = _section(pairs, "HEADER")
    seed = None
    if header is not None:
        for j in range(*header):
            if pairs[j].code == 9 and pairs[j].value == "$HANDSEED" and j + 1 < header[1]:
                seed = j + 1
                values.append(int(pairs[seed].value, 16))
    return max(values, default=0) + 1, seed


def _geometry(intake):
    return {key: intake.get(key) or [] for key in drawing_editor._GEOMETRY}


def splice_source(source, intake, mutations):
    """Apply by-handle removals and polyline additions to the exact source bytes.

    Every byte outside the removed record, the inserted records and $HANDSEED is
    preserved in order. Anything that cannot be changed faithfully fails closed
    before a write: ownership or reactor groups, a reference to the removed
    handle from anywhere else, a non-LWPOLYLINE target, a source whose geometry
    is not the version's intake, or any mutation other than removed/added.
    """
    if set(mutations) - {"added", "removed"}:
        raise ProducerRefused("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422)
    removed = [str(h).upper() for h in mutations.get("removed") or []]
    added = mutations.get("added") or []
    if len(removed) != 1 or len(added) > 1 or not all(
            isinstance(row, dict) and set(row) <= _POLYLINE_KEYS and isinstance(row.get("layer"), str)
            and row["layer"] and isinstance(row.get("pts"), list) and 2 <= len(row["pts"]) <= MAX_ADDED_POINTS
            for row in added):
        raise ProducerRefused("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422)
    try:
        before = dxf_intake.parse_dxf_bytes(source, source_name="source")
    except (dxf_intake.DxfParseError, ValueError, TypeError, RecursionError):
        _refuse_source()
    if _geometry(dxf_intake.for_snapshot(before, intake)) != _geometry(intake):
        _refuse_source()
    pairs, eol = _pairs(source)
    entities = _section(pairs, "ENTITIES")
    if entities is None:
        _refuse_source()
    target = [(a, b) for a, b in _records(pairs, entities)
              if any(p.code == 5 and p.value.upper() == removed[0] for p in pairs[a:b])]
    if len(target) != 1:
        _refuse_source()
    a, b = target[0]
    record = pairs[a:b]
    if record[0].value != "LWPOLYLINE" or any(p.code == 102 for p in record):
        _refuse_source()
    if any(p.code in _POINTER_CODES and p.value.upper() == removed[0]
           for j, p in enumerate(pairs) if not a <= j < b):
        _refuse_source()
    next_handle, seed = _fresh_handle(pairs)
    inserted, new_handles, table_insert = [], set(), None
    for row in added:
        handle = f"{next_handle:X}"
        next_handle += 1
        new_handles.add(handle)
        head, tail, seen_vertex, has_flag = [], [], False, False
        for pair in record:
            if pair.code in _VERTEX_CODES:
                seen_vertex = True
                continue
            if pair.code >= 1000:
                continue
            if pair.code == 5:
                out = _group(5, handle, eol)
            elif pair.code == 8:
                out = _group(8, row["layer"], eol)
            elif pair.code == 90:
                out = _group(90, str(len(row["pts"])), eol)
            elif pair.code == 70:
                has_flag = True
                out = _group(70, str((int(pair.value or 0) & ~1) | (1 if row.get("closed") else 0)), eol)
            else:
                out = pair.raw
            (tail if seen_vertex else head).append(out)
        if not has_flag:
            head.append(_group(70, "1" if row.get("closed") else "0", eol))
        vertices = []
        for point in row["pts"]:
            if not isinstance(point, list) or len(point) < 2:
                _refuse_source()
            vertices += [_group(10, _number(point[0]), eol), _group(20, _number(point[1]), eol)]
        inserted.append(b"".join(head + vertices + tail))
        layer_table = _layer_table(pairs, record, row["layer"], next_handle, eol)
        if layer_table is not None:
            table_insert, next_handle = layer_table
    out = [p.raw for p in pairs]
    if seed is not None:
        out[seed] = _group(5, f"{next_handle:X}", eol)
    out[a:b] = inserted
    if table_insert is not None:
        position, raw_record = table_insert
        if position >= a:
            _refuse_source()
        out.insert(position, raw_record)
    result = b"".join(out)
    try:
        after = dxf_intake.parse_dxf_bytes(result, source_name="source")
    except (dxf_intake.DxfParseError, ValueError, TypeError, RecursionError):
        _refuse_source()
    # Fidelity control: every unrelated parsed entity survives unchanged.
    for key, rows in _geometry(before).items():
        kept = [r for r in rows if str(r.get("handle", "")).upper() not in removed]
        survived = [r for r in _geometry(after)[key]
                    if str(r.get("handle", "")).upper() not in new_handles]
        if kept != survived:
            _refuse_source()
    # Only the removed entity's own layer may vanish (a table-less DXF names layers by use).
    vanished = set(before.get("layers") or []) - set(after.get("layers") or [])
    if vanished - {p.value for p in record if p.code == 8}:
        _refuse_source()
    return result


def _layer_table(pairs, record, layer, next_handle, eol):
    """Register a new layer by cloning the removed entity's own LAYER record."""
    tables = _section(pairs, "TABLES")
    if tables is None:
        return None
    rows = _records(pairs, tables)
    in_layer, layer_rows, endtab = False, [], None
    for a, b in rows:
        kind = pairs[a].value
        if kind == "TABLE":
            in_layer = any(p.code == 2 and p.value == "LAYER" for p in pairs[a:b])
        elif kind == "ENDTAB" and in_layer:
            endtab, in_layer = a, False
        elif in_layer:
            layer_rows.append((a, b))
    if endtab is None:
        return None
    names = {p.value.casefold(): (a, b) for a, b in layer_rows for p in pairs[a:b] if p.code == 2}
    if layer.casefold() in names:
        return None
    source_layer = next((p.value for p in record if p.code == 8), "0")
    template = names.get(source_layer.casefold())
    if template is None or any(p.code == 102 or p.code >= 1000 for p in pairs[slice(*template)]):
        _refuse_source()
    clone = []
    for pair in pairs[slice(*template)]:
        if pair.code == 2:
            clone.append(_group(2, layer, eol))
        elif pair.code == 5:
            clone.append(_group(5, f"{next_handle:X}", eol))
        else:
            clone.append(pair.raw)
    return (endtab, b"".join(clone)), next_handle + 1


# ---- authored producer: bounded, by-handle source splice -------------------------------
MAX_AUTHORED_REMOVED = 256
MAX_AUTHORED_ADDED = 64
MAX_AUTHORED_PROPERTY_OPS = 5000
_AUTHORED_KEYS = frozenset(("removed", "removed_kinds", "added", "transforms", "set_layer",
                            "set_color", "set_linetype", "set_lineweight"))
# Style op -> (DXF group, canonical value key, intake properties key).
_AUTHORED_RAW_KEYS = frozenset(("removed", "added", "transforms", "set_layer",
                                "set_color", "set_linetype", "set_lineweight"))
_STYLE_OPS = {"set_color": (62, "aci", "aci"), "set_linetype": (6, "name", "linetype"),
              "set_lineweight": (370, "weight", "lineweight")}
_REMOVABLE_KINDS = frozenset(("LWPOLYLINE", "LINE", "CIRCLE", "ARC"))
_STYLABLE_KINDS = _REMOVABLE_KINDS | {"INSERT"}
_DEFAULT_PROPERTIES = {"aci": 256, "rgb": None, "linetype": "ByLayer", "lineweight": -1}
_DROPPED_RESULT_KEYS = ("execution_provenance", "executed_code_digest", "rule_reference")


def _unsupported(reason=None):
    raise ProducerRefused("PROJECT_WRITE_MUTATION_UNSUPPORTED", 422, reason)


def _authored_plan(canonical):
    """Split a canonical mutation set into the bounded authored subset; else 422."""
    if not isinstance(canonical, dict) or set(canonical) - _AUTHORED_KEYS:
        _unsupported("plan_op_unsupported")
    lists = {key: canonical.get(key) or [] for key in
             ("removed", "added", "transforms", "set_layer", *_STYLE_OPS)}
    if not all(isinstance(value, list) for value in lists.values()):
        _unsupported("plan_list_invalid")
    removed, added, transforms, set_layer = (lists[key] for key in ("removed", "added", "transforms", "set_layer"))
    style = {op: lists[op] for op in _STYLE_OPS}
    if (len(removed) > MAX_AUTHORED_REMOVED or len(transforms) > MAX_AUTHORED_REMOVED
            or len(added) > MAX_AUTHORED_ADDED
            or len(set_layer) + sum(len(rows) for rows in style.values()) > MAX_AUTHORED_PROPERTY_OPS):
        _unsupported("plan_too_large")
    if not all(isinstance(handle, str) and handle for handle in removed):
        _unsupported("plan_removed_invalid")
    for row in added:
        if (not isinstance(row, dict) or set(row) != _POLYLINE_KEYS or row["xdata"] is not None
                or not isinstance(row["layer"], str) or not row["layer"]
                or not isinstance(row["closed"], bool) or not isinstance(row["pts"], list)
                or not 2 <= len(row["pts"]) <= MAX_ADDED_POINTS):
            _unsupported("plan_added_invalid")
    for row in set_layer:
        if (not isinstance(row, dict) or set(row) != {"handle", "layer"}
                or not isinstance(row["handle"], str) or not isinstance(row["layer"], str)):
            _unsupported("plan_set_layer_invalid")
    for row in transforms:
        if (not isinstance(row, dict) or set(row) != {"handle", "dx", "dy", "rotation_deg"}
                or not isinstance(row["handle"], str)):
            _unsupported("plan_transform_invalid")
    for op, (_code, key, _prop) in _STYLE_OPS.items():
        for row in style[op]:
            if not isinstance(row, dict) or set(row) != {"handle", key} or not isinstance(row["handle"], str):
                _unsupported("plan_style_invalid")
    removed_set = {handle.upper() for handle in removed}
    targets = {row["handle"].upper() for row in set_layer}
    targets |= {row["handle"].upper() for row in transforms}
    targets |= {row["handle"].upper() for rows in style.values() for row in rows}
    if removed_set & targets or len(removed_set) != len(removed):
        _unsupported("plan_target_conflict")
    kinds = canonical.get("removed_kinds") or {}
    if not isinstance(kinds, dict) or {str(h).upper() for h in kinds} - removed_set:
        _unsupported("plan_removed_kinds_invalid")
    return removed, added, transforms, set_layer, style


def _authored_parse(raw, reason):
    try:
        return dxf_intake.parse_dxf_bytes(raw, source_name="source")
    except Exception:
        _refuse_source(reason)


def _layer_catalog(pairs):
    """(ENDTAB index, {casefold name: record bounds}) of the LAYER table, or None."""
    tables = _section(pairs, "TABLES")
    if tables is None:
        return None
    in_layer, layer_rows, endtab = False, [], None
    for a, b in _records(pairs, tables):
        kind = pairs[a].value
        if kind == "TABLE":
            in_layer = any(p.code == 2 and p.value == "LAYER" for p in pairs[a:b])
        elif kind == "ENDTAB" and in_layer:
            endtab, in_layer = a, False
        elif in_layer:
            layer_rows.append((a, b))
    if endtab is None:
        return None
    return endtab, {p.value.casefold(): (a, b) for a, b in layer_rows
                    for p in pairs[a:b] if p.code == 2}


def _model_space_handle(pairs):
    """The *Model_Space BLOCK_RECORD handle from the TABLES section, else refuse (409).

    Never read from an entity: a 102 {ACAD_REACTORS} brace can put a reactor 330 first.
    """
    tables = _tagged("tables_section_unterminated", _section, pairs, "TABLES")
    if tables is None:
        _refuse_source("model_space_tables_missing")
    in_blocks, found = False, []
    for a, b in _records(pairs, tables):
        kind = pairs[a].value
        if kind == "TABLE":
            in_blocks = any(p.code == 2 and p.value == "BLOCK_RECORD" for p in pairs[a:b])
        elif kind == "ENDTAB":
            in_blocks = False
        elif in_blocks and kind == "BLOCK_RECORD":
            names = [p.value for p in pairs[a:b] if p.code == 2]
            if len(names) == 1 and names[0].casefold() == "*model_space":
                found.append([p.value for p in pairs[a:b] if p.code == 5])
    if len(found) != 1 or len(found[0]) != 1 or not found[0][0]:
        _refuse_source("model_space_ambiguous")
    return _ascii(found[0][0])


def _common_region(pairs, a, b):
    """The record's common-group region: index a+1 up to its first subclass marker."""
    end = next((j for j in range(a + 1, b)
                if pairs[j].code == 100 and pairs[j].value != "AcDbEntity"), None)
    if end is None:
        end = next((j for j in range(a + 1, b) if pairs[j].code == 10), b)
    return a + 1, end


def _ascii(value):
    if not isinstance(value, str) or not value.isascii() or "\r" in value or "\n" in value:
        _refuse_source("non_ascii_value")
    return value


def splice_authored(source, intake, canonical):
    """Apply a bounded authored mutation set to the exact source DXF bytes.

    Supported: removal of LWPOLYLINE/LINE/CIRCLE/ARC records, fresh LWPOLYLINE
    records, and in-place layer/colour/linetype/lineweight edits of the common
    group region. Every other byte is preserved in order. Never regenerates DXF.
    Anything that cannot be changed faithfully fails closed (409) and an op outside
    the supported set is refused (422); the re-parsed output must match the plan
    exactly (fidelity control) or nothing is returned.
    """
    removed, added, transforms, set_layer, style = _authored_plan(canonical)
    before = _authored_parse(source, "base_parse_failed")
    if _geometry(dxf_intake.for_snapshot(before, intake)) != _geometry(intake):
        _refuse_source("base_geometry_mismatch")
    property_handles = {row["handle"] for row in set_layer}
    property_handles |= {row["handle"] for row in transforms}
    property_handles |= {row["handle"] for rows in style.values() for row in rows}
    before_props = before.get("properties") or {}
    intake_props = intake.get("properties") or {}
    if any(before_props.get(h) != intake_props.get(h) for h in property_handles):
        _refuse_source("base_properties_mismatch")
    pairs, eol = _tagged("base_groups_invalid", _pairs, source)
    entities = _tagged("entities_section_unterminated", _section, pairs, "ENTITIES")
    if entities is None:
        _refuse_source("no_entities_section")
    records = _records(pairs, entities)
    removed_set = {h.upper() for h in removed}
    targeted = removed_set | {h.upper() for h in property_handles}
    owners = {}
    for a, b in records:
        handles = {p.value.upper() for p in pairs[a:b] if p.code == 5}
        if len(handles) > 1:
            _refuse_source("ambiguous_handle")
        for handle in handles & targeted:
            owners.setdefault(handle, []).append((a, b))
    if any(len(owners.get(handle, ())) != 1 for handle in targeted):
        _refuse_source("target_missing")

    def kind(handle):
        return pairs[owners[handle][0][0]].value

    # Removals: whole records dropped; nothing else may point at them (one pass).
    inside = bytearray(len(pairs))
    removed_layers = set()
    for handle in removed_set:
        a, b = owners[handle][0]
        if kind(handle) not in _REMOVABLE_KINDS:
            _unsupported("removed_kind_unsupported")
        if any(p.code == 102 for p in pairs[a:b]):
            _refuse_source("removed_has_102")
        removed_layers.update(p.value for p in pairs[a:b] if p.code == 8)
        inside[a:b] = b"\x01" * (b - a)
    if removed_set and any(not inside[j] and p.code in _POINTER_CODES and p.value.upper() in removed_set
                           for j, p in enumerate(pairs)):
        _refuse_source("removed_referenced")

    # Property edits: per record, code -> new value, and codes to delete.
    edits = {}
    for row in set_layer:
        handle = row["handle"].upper()
        if kind(handle) not in _REMOVABLE_KINDS:
            _unsupported("set_layer_kind_unsupported")
        edits.setdefault(handle, ({}, set()))[0][8] = _ascii(row["layer"])
    for op, (code, key, _prop) in _STYLE_OPS.items():
        for row in style[op]:
            handle = row["handle"].upper()
            if kind(handle) not in _STYLABLE_KINDS:
                _unsupported("style_kind_unsupported")
            value = row[key]
            if code in (62, 370) and (type(value) is not int):
                _unsupported("style_value_not_int")
            sets, deletes = edits.setdefault(handle, ({}, set()))
            sets[code] = _ascii(str(value))
            if op == "set_color":
                deletes.update((420, 430))
    # Transform only coordinate groups of supported model-space entities.
    # The canonical validator has bounded offsets, angles and target handles.
    transform_rows = {row["handle"].upper(): row for row in transforms}
    transformed_points = {}
    for handle, row in transform_rows.items():
        entity_kind = kind(handle)
        if entity_kind not in ("LWPOLYLINE", "LINE", "CIRCLE", "ARC"):
            _unsupported("transform_kind_unsupported")
        a, b = owners[handle][0]
        x_codes, y_codes = ((10, 11), (20, 21)) if entity_kind == "LINE" else ((10,), (20,))
        xs = [j for j in range(a, b) if pairs[j].code in x_codes]
        ys = [j for j in range(a, b) if pairs[j].code in y_codes]
        if len(xs) != len(ys) or len(xs) != (2 if entity_kind == "LINE" else 1 if entity_kind in ("CIRCLE", "ARC") else len(xs)) or not xs:
            _refuse_source("transform_coordinates_invalid")
        if entity_kind == "LINE" and ([pairs[j].code for j in xs] != [10, 11]
                                       or [pairs[j].code for j in ys] != [20, 21]):
            _refuse_source("transform_coordinates_invalid")
        if entity_kind in ("CIRCLE", "ARC"):
            try:
                tilted = any(pairs[j].code in (210, 220, 230)
                             and float(pairs[j].value) != {210: 0, 220: 0, 230: 1}[pairs[j].code]
                             for j in range(a, b))
            except ValueError:
                _refuse_source("transform_normal_unsupported")
            if tilted:
                _refuse_source("transform_normal_unsupported")
        try:
            points = [(float(pairs[x].value), float(pairs[y].value)) for x, y in zip(xs, ys)]
        except ValueError:
            _refuse_source("transform_coordinates_invalid")
        import math
        cx = sum(x for x, _ in points) / len(points)
        cy = sum(y for _, y in points) / len(points)
        angle = math.radians(row["rotation_deg"])
        cosine, sine = math.cos(angle), math.sin(angle)
        moved = [(write_loop._rounded_coordinate(cx + (x-cx)*cosine - (y-cy)*sine + row["dx"]),
                  write_loop._rounded_coordinate(cy + (x-cx)*sine + (y-cy)*cosine + row["dy"]))
                 for x, y in points]
        transformed_points[handle] = (xs, ys, moved)
    coordinate_edits = {handle: {j: value for indexes, values in
        ((xs, [p[0] for p in moved]), (ys, [p[1] for p in moved]))
        for j, value in zip(indexes, values)}
        for handle, (xs, ys, moved) in transformed_points.items()}
    for handle, row in transform_rows.items():
        if kind(handle) == "ARC" and row["rotation_deg"]:
            a, b = owners[handle][0]
            for code in (50, 51):
                indexes = [j for j in range(a, b) if pairs[j].code == code]
                if len(indexes) != 1:
                    _refuse_source("transform_arc_angles_invalid")
                coordinate_edits[handle][indexes[0]] = (float(pairs[indexes[0]].value) + row["rotation_deg"]) % 360
    replaced, previous_layers, relayered = {}, set(), {}
    for handle, (sets, deletes) in edits.items():
        a, b = owners[handle][0]
        start, end = _common_region(pairs, a, b)
        region = pairs[start:end]
        if sum(p.code == 8 for p in region) != 1:
            _refuse_source("region_layer_count")
        if any(sum(p.code == code for p in region) > 1 for code in (6, 62, 370)):
            _refuse_source("region_duplicate_style_group")
        layer_now = next(p.value for p in region if p.code == 8)
        if 8 in sets:
            previous_layers.add(layer_now)
            relayered[handle] = (sets[8], layer_now)
        out, layer_at, present = [], None, set()
        for j in range(a, b):
            pair = pairs[j]
            if start <= j < end and pair.code in deletes:
                continue
            if start <= j < end and pair.code in sets:
                out.append(_group(pair.code, sets[pair.code], eol))
                present.add(pair.code)
            elif j in coordinate_edits.get(handle, {}):
                out.append(_group(pair.code, _number(coordinate_edits[handle][j]), eol))
            else:
                out.append(pair.raw)
            if start <= j < end and pair.code == 8:
                layer_at = len(out)
        missing = [_group(code, sets[code], eol) for code in (6, 62, 370)
                   if code in sets and code not in present]
        out[layer_at:layer_at] = missing
        replaced[a] = (b, b"".join(out))
    for handle, (xs, ys, moved) in transformed_points.items():
        a, b = owners[handle][0]
        if a in replaced:
            continue
        coords = coordinate_edits[handle]
        replaced[a] = (b, b"".join(_group(pairs[j].code, _number(coords[j]), eol)
                                  if j in coords else pairs[j].raw for j in range(a, b)))

    # Fresh handles only when something new is allocated; property edits keep $HANDSEED.
    allocation = {"next": None, "seed": None}

    def fresh():
        if allocation["next"] is None:
            try:
                allocation["next"], allocation["seed"] = _fresh_handle(pairs)
            except (ValueError, TypeError):  # ProducerRefused is a ValueError too
                _refuse_source("handle_seed_invalid")
        handle = f"{allocation['next']:X}"
        allocation["next"] += 1
        return handle

    catalog = _tagged("tables_section_unterminated", _layer_catalog, pairs)
    insert_before, registered = {}, set()

    def register(layer, template_layer):
        """Insert a new LAYER record built from the template record's own groups.

        The template's 102 {...} application braces (an ACAD_XDICTIONARY 360 would
        point the new layer at the template's dictionary) and its xdata (codes
        >= 1000) are never copied. 2 = the new name, 5 = a fresh handle, 70 = 0
        (thawed, unlocked, no xref bits) and 62 = |62| (on), so the new layer is
        visible; every other group (330 owner, 100, 6, 370, 390, 347, 348, 290...)
        is copied verbatim.
        """
        if catalog is None:
            return  # a table-less DXF names layers by use
        endtab, names = catalog
        if layer.casefold() in names or layer.casefold() in registered:
            return
        template = names.get(str(template_layer).casefold())
        if template is None:
            _refuse_source("layer_template_missing")
        handle = fresh()
        clone, brace = [], 0
        for p in pairs[slice(*template)]:
            if p.code == 102:
                if p.value.startswith("{"):
                    brace += 1
                elif p.value == "}" and brace:
                    brace -= 1
                continue
            if brace or p.code >= 1000:
                continue
            if p.code == 2:
                clone.append(_group(2, layer, eol))
            elif p.code == 5:
                clone.append(_group(5, handle, eol))
            elif p.code == 70:
                clone.append(_group(70, "0", eol))
            elif p.code == 62:
                try:
                    clone.append(_group(62, str(abs(int(p.value))), eol))
                except ValueError:
                    clone.append(p.raw)
            else:
                clone.append(p.raw)
        insert_before.setdefault(endtab, []).append(b"".join(clone))
        registered.add(layer.casefold())

    for handle in sorted(relayered):
        new_layer, layer_now = relayered[handle]
        register(new_layer, layer_now)

    new_rows, new_records = [], []
    if added:
        owner_record = next(((a, b) for a, b in records
                             if any((p.code, p.value) == (100, "AcDbEntity") for p in pairs[a:b])
                             and any(p.code == 330 for p in pairs[a:b])
                             and not any((p.code, p.value) == (67, "1") for p in pairs[a:b])), None)
        owner = _model_space_handle(pairs)
        owner_layer = next((p.value for p in pairs[slice(*owner_record)] if p.code == 8), "0") if owner_record else "0"
        for row in added:
            layer = _ascii(row["layer"])
            points = row["pts"]
            if not all(isinstance(point, list) and len(point) == 3 for point in points):
                _refuse_source("added_points_invalid")
            z = points[0][2]
            if any(point[2] != z for point in points):
                _refuse_source("added_z_mixed")
            handle = fresh()
            groups = [_group(0, "LWPOLYLINE", eol), _group(5, handle, eol), _group(330, owner, eol),
                      _group(100, "AcDbEntity", eol), _group(8, layer, eol),
                      _group(100, "AcDbPolyline", eol), _group(90, str(len(points)), eol),
                      _group(70, "1" if row["closed"] else "0", eol)]
            if z != 0.0:
                groups.append(_group(38, _tagged("added_number_invalid", _number, z), eol))
            for point in points:
                groups += [_group(10, _tagged("added_number_invalid", _number, point[0]), eol),
                           _group(20, _tagged("added_number_invalid", _number, point[1]), eol)]
            new_records.append(b"".join(groups))
            new_rows.append({"layer": layer, "closed": row["closed"], "dxfType": "LWPOLYLINE",
                             "pts": [[float(v) for v in point] for point in points],
                             "xdata": None, "handle": handle})
            register(layer, owner_layer)
        insert_before.setdefault(entities[1], []).extend(new_records)
    if catalog is not None and insert_before.get(catalog[0]) and catalog[0] >= entities[0]:
        _refuse_source("tables_after_entities")

    seed = allocation["seed"] if allocation["next"] is not None else None
    chunks, j = [], 0
    while j < len(pairs):
        chunks.extend(insert_before.get(j, ()))
        if j in replaced:
            end, data = replaced[j]
            chunks.append(data)
            j = end
            continue
        if inside[j]:
            j += 1
            continue
        chunks.append(_group(5, f"{allocation['next']:X}", eol) if j == seed else pairs[j].raw)
        j += 1
    result = b"".join(chunks)

    after = _authored_parse(result, "result_parse_failed")
    new_handles = {row["handle"].upper() for row in new_rows}
    planned_layers = {row["handle"].upper(): row["layer"] for row in set_layer}

    def handle_of(row):
        return str(row.get("handle", "")).upper() if isinstance(row, dict) else ""

    before_geo, after_geo = _geometry(before), _geometry(after)
    for key in drawing_editor._GEOMETRY:
        old, new = before_geo[key], after_geo[key]
        if not isinstance(old, list) or not isinstance(new, list):
            if old != new:
                _refuse_source("post_geometry_shape_mismatch")
            continue
        expected = []
        for row in old:
            handle = handle_of(row)
            if handle in removed_set:
                continue
            if handle in planned_layers:
                row = {**row, "layer": planned_layers[handle]}
            if handle in transform_rows and isinstance(row, dict):
                moved = transformed_points[handle][2]
                if isinstance(row.get("pts"), list):
                    row = {**row, "pts": [[x, y, *(point[2:] if len(point) > 2 else [])]
                                           for point, (x, y) in zip(row["pts"], moved)]}
                elif "c" in row:
                    row = {**row, "c": [*moved[0], *row["c"][2:]]}
                    if key == "arcs" and transform_rows[handle]["rotation_deg"]:
                        rotation = transform_rows[handle]["rotation_deg"]
                        row["start_deg"] = (row["start_deg"] + rotation) % 360
                        row["end_deg"] = (row["end_deg"] + rotation) % 360
            expected.append(row)
        if expected != [row for row in new if handle_of(row) not in new_handles]:
            _refuse_source("post_geometry_mismatch")
        fresh_rows = [row for row in new if handle_of(row) in new_handles]
        if fresh_rows != (new_rows if key == "polylines" else []):
            _refuse_source("post_added_mismatch")
    old_props = {str(h).upper(): v for h, v in (before.get("properties") or {}).items()}
    new_props = {str(h).upper(): v for h, v in (after.get("properties") or {}).items()}
    if len(old_props) != len(before.get("properties") or {}) or len(new_props) != len(after.get("properties") or {}):
        _refuse_source("post_properties_handle_collision")
    planned_style = {}
    for op, (_code, key, prop) in _STYLE_OPS.items():
        for row in style[op]:
            fields = planned_style.setdefault(row["handle"].upper(), {})
            fields[prop] = row[key]
            if op == "set_color":
                fields["rgb"] = None
    for handle in set(old_props) | set(new_props) | set(planned_style):
        if handle in removed_set or handle in new_handles:
            if handle in new_props:
                _refuse_source("post_properties_unexpected")
        elif handle in planned_style:
            if new_props.get(handle) != {**(old_props.get(handle) or _DEFAULT_PROPERTIES),
                                         **planned_style[handle]}:
                _refuse_source("post_style_mismatch")
        elif new_props.get(handle) != old_props.get(handle):
            _refuse_source("post_properties_mismatch")
    old_layers, new_layers = set(before.get("layers") or []), set(after.get("layers") or [])
    if new_layers - old_layers - set(planned_layers.values()) - {row["layer"] for row in added}:
        _refuse_source("post_layers_mismatch")
    if old_layers - new_layers - removed_layers - previous_layers:
        _refuse_source("post_layers_vanished")
    skip = set(drawing_editor._GEOMETRY) | {"properties", "layers"}
    for key in (set(before) | set(after)) - skip:
        if key == "elevation_evidence":
            # Removed records leave; a fresh polyline with its own 38 elevation joins.
            old = [h for h in before.get(key) or [] if str(h).upper() not in removed_set]
            new = after.get(key) or []
            elevated = {row["handle"].upper() for row in new_rows if row["pts"][0][2] != 0.0}
            if ([h for h in new if str(h).upper() not in new_handles] != old
                    or {str(h).upper() for h in new if str(h).upper() in new_handles} - elevated):
                _refuse_source("post_elevation_mismatch")
        elif (key == "leaf_records" and isinstance(before.get(key), dict)
              and isinstance(after.get(key), dict)):
            # LEAF-tagged rows follow the plan: removed rows leave, relayered rows take
            # the planned layer; every other field, row, "version" and "objects" is exact.
            expected = deepcopy(before[key])
            rows = expected.get("entities")
            if isinstance(rows, list):
                kept = []
                for row in rows:
                    handle = handle_of(row)
                    if handle in removed_set:
                        continue
                    if handle in planned_layers:
                        row["layer"] = planned_layers[handle]
                    kept.append(row)
                expected["entities"] = kept
            if after[key] != expected:
                _refuse_source("post_leaf_records_mismatch")
        elif (key == "viewport_layers" and isinstance(before.get(key), dict)
              and isinstance(after.get(key), dict)
              and isinstance(before[key].get("layers"), dict)
              and isinstance(after[key].get("layers"), dict)):
            # G13: "layers" is the LAYER table as {record handle: casefolded name}, so
            # the layers this plan registers (fresh handles, visible) join it. Every
            # existing row, the views, globally_hidden and any error stay exact.
            old_map, new_map = before[key]["layers"], after[key]["layers"]
            grown = [name for handle, name in new_map.items() if handle not in old_map]
            known = {str(name).casefold() for name in old_map.values()}
            planned_new = {str(name).casefold()
                           for name in set(planned_layers.values()) | {row["layer"] for row in added}
                           } - known
            rest_before = {k: v for k, v in before[key].items() if k != "layers"}
            rest_after = {k: v for k, v in after[key].items() if k != "layers"}
            if (any(new_map.get(handle) != name for handle, name in old_map.items())
                    or len(grown) != len(planned_new) or set(grown) != planned_new
                    or rest_after != rest_before):
                _refuse_source("post_viewport_layers_mismatch")
        elif before.get(key) != after.get(key):
            # An intake schema key name (never content) is safe in the log detail.
            _refuse_source(f"post_other_key_mismatch:{key}")
    return result


def request_id_for(org_id, project_id, drawing_id, idempotency_key):
    """One confirmation key is one publication request in this drawing."""
    if (not isinstance(idempotency_key, str) or not idempotency_key
            or len(idempotency_key) > MAX_IDEMPOTENCY_KEY):
        raise ProducerRefused("PROJECT_WRITE_IDEMPOTENCY_REQUIRED", 400)
    return uuid5(_NAMESPACE, f"{org_id}:{project_id}:{drawing_id}:{idempotency_key}")


def _production_requires_microvm():
    """Production runs authored bodies only in the E2B micro-VM tier."""
    return runtime_posture._production_runtime() or write_loop._protected_live_posture()


def _run_authored(tool, local, intake, params, tenant_key):
    """Run an authored body ONLY out of process.

    Returns (result, overlay, provenance, tier, executed_sha256), where
    executed_sha256 hashes the exact source text handed to the sandbox (read once).
    Never imports, execs or dynamically runs the body here. Tier "off" is forced
    into the locked-down subprocess sandbox outside production; production demands
    the E2B micro-VM and refuses (503) with zero sandbox calls otherwise.
    """
    tier = tool_loader._sandbox_tier()
    if tier == "invalid":
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    if _production_requires_microvm() and (
            tier != "microvm"
            or os.environ.get("LEAF_TOOL_SANDBOX_PROVIDER", "").strip().lower() != "e2b"):
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    if tier not in ("microvm", "subprocess", "off"):
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    path = Path(local)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503) from None
    encoded = text.encode("utf-8")
    if len(encoded) > tool_loader._SANDBOX_LIMITS["source_bytes"]:
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    executed = hashlib.sha256(encoded).hexdigest()
    provenance = None
    if tier == "microvm":
        kind, payload = tool_loader._run_source_in_sandbox_e2b(
            text, path.name, deepcopy(intake), deepcopy(params), tenant_id=tenant_key)
        if kind == "ok" and isinstance(payload, tool_loader._MicrovmSuccess):
            payload, provenance = payload.ret, payload.provenance
    else:
        kind, payload = tool_loader._run_source_in_sandbox(
            text, path.name, deepcopy(intake), deepcopy(params))
    if kind == "infra_error":
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    if kind != "ok":
        raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422)
    coerced = tool_loader._coerce(payload)
    if isinstance(coerced, dict):
        if coerced.get("ok") is not True or not isinstance(coerced.get("result"), dict):
            raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422)
        result, overlay = coerced["result"], coerced.get("overlay")
    else:
        result, overlay = coerced
    if not isinstance(result, dict) or not isinstance(result.get("mutations"), dict):
        raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422)
    try:
        json.dumps(result, allow_nan=False)
        json.dumps(overlay, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422) from None
    result = {key: value for key, value in result.items() if key not in _DROPPED_RESULT_KEYS}
    return result, overlay, provenance, "microvm" if tier == "microvm" else "subprocess", executed


def _commit_authored(tenant, project_id, drawing_id, parent_id, tool, params, local, *,
                     catalog_digest, capability, request_id, parent, params_json, tenant_key):
    schema = tool.get("params") or {}
    tool_params = params
    if ("drawing_id" in params and isinstance(schema, dict) and schema.get("additionalProperties") is False
            and "drawing_id" not in (schema.get("properties") or {})
            and not schema.get("patternProperties")):
        tool_params = {key: value for key, value in params.items() if key != "drawing_id"}
    if tool_loader.validate_params(tool, tool_params):
        raise ProducerRefused("PROJECT_WRITE_PARAMS_INVALID", 400)
    result, overlay, provenance, tier, executed = _run_authored(
        tool, local, parent.intake, tool_params, tenant_key)
    verified = (provenance is not None and write_loop._valid_microvm_provenance(provenance)
                and isinstance(executed, str) and provenance.get("source_sha256") == executed)
    if _production_requires_microvm() and not verified:
        raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 503)
    # Raw key allowlist before the validator ever sees an unsupported op.
    if set(result["mutations"]) - _AUTHORED_RAW_KEYS:
        _unsupported("raw_op_unsupported")
    try:
        canonical = mutation_plan.validate_mutations(
            parent.intake, result["mutations"], allow_transforms=True, allow_xdata=True,
            reject_noop=True)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422) from None
    _authored_plan(canonical)  # unsupported ops refuse before the source is read
    source, source_sha256 = drawing_editor.read_dxf(tenant, project_id, drawing_id, parent_id)
    output = splice_authored(source, parent.intake, canonical)
    receipt = drawing_editor.save_dxf(tenant, project_id, drawing_id, parent_id, output,
                                      request_id=request_id, capability=capability)
    producer = {
        "schema": SCHEMA, "tool": tool["name"], "tool_version": tool.get("version"),
        "entry": tool["entry"], "catalog_digest": catalog_digest,
        "params_sha256": hashlib.sha256(params_json.encode("utf-8")).hexdigest(),
        "input_version_id": str(parent_id), "input_intake_sha256": parent.intake_sha256,
        "input_source_sha256": source_sha256, "request_id": str(request_id),
        "source_mutation": "authored-splice", "authored": True,
        "executed_source_sha256": executed, "sandbox_tier": tier,
        "mutations_sha256": hashlib.sha256(mutation_plan.canonical_json_bytes(canonical)).hexdigest(),
        "output_source_sha256": receipt["source_sha256"],
        "output_intake_sha256": receipt["intake_sha256"],
    }
    if verified:
        producer["execution_provenance"] = provenance
    return {"result": result, "overlay": overlay, "receipt": receipt, "producer": producer}


def commit(tenant, project_id, drawing_id, parent_id, tool, params, *,
           catalog_digest, idempotency_key, capability, tool_source=None):
    entry = producer_entry(tool)
    local = None
    if entry is None:
        tenant_key = str(tenant)
        if (tool_source == deps.TOOL_SOURCE_TENANT_REPO
                and authored_source(tool, tenant_key) == deps.TOOL_SOURCE_TENANT_REPO):
            local = authored_entry(tool, tenant_key, deps.TOOL_SOURCE_TENANT_REPO)
        if local is None:
            raise ProducerRefused("PROJECT_WRITE_PRODUCER_UNAVAILABLE", 409)
    if not isinstance(catalog_digest, str) or not catalog_digest:
        raise ProducerRefused("PROJECT_WRITE_CONFIRMATION_REQUIRED", 409)
    try:
        params_json = json.dumps(params, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise ProducerRefused("PROJECT_WRITE_PARAMS_INVALID", 400) from None
    if not isinstance(params, dict) or len(params_json) > MAX_PARAMS_BYTES:
        raise ProducerRefused("PROJECT_WRITE_PARAMS_INVALID", 400)
    if not all(isinstance(value, UUID) for value in (project_id, drawing_id, parent_id)):
        project.refuse("INVALID_BINDING")
    # Role and tenant gate before any execution; save_dxf repeats it in its transaction.
    org_id, _actor = project._access(tenant, project_id, write=True)
    request_id = request_id_for(org_id, project_id, drawing_id, idempotency_key)
    parent = project.resolve_context(tenant, project_id, parent_id, drawing_id=drawing_id, write=True)
    if entry is None:
        # No tenant code runs without a checkout capability; save_dxf still owns the
        # full lease, parent and replay checks.
        if not isinstance(capability, str) or not capability:
            project.refuse("CHECKOUT_REQUIRED")
        return _commit_authored(tenant, project_id, drawing_id, parent_id, tool, params, local,
                                catalog_digest=catalog_digest, capability=capability,
                                request_id=request_id, parent=parent, params_json=params_json,
                                tenant_key=str(tenant))
    annotation = tool["name"] == "solar-string-tags"
    direct_edit = tool["name"] == "edit-drawing-entities"
    try:
        result, overlay = _builtin(entry).run(deepcopy(parent.intake), deepcopy(params))
        if not annotation:
            mutations = result["mutations"]
            removed = [str(handle) for handle in mutations.get("removed") or []]
    except ProducerRefused:
        raise
    except GraphValidationError as exc:
        if annotation:
            raise ProducerRefused(exc.code, 422) from None
        raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422) from None
    except Exception:
        raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422) from None
    if not annotation and not direct_edit and (not removed or not set(removed) <= _handles(parent.intake)):
        raise ProducerRefused("PROJECT_WRITE_TARGET_NOT_FOUND", 422)
    # Mutate the version's ACTUAL source DXF; never regenerate it from the intake subset.
    source, source_sha256 = drawing_editor.read_dxf(tenant, project_id, drawing_id, parent_id)
    restored = {}
    if annotation:
        import project_string_tag_write as tags
        try:
            output, metadata = tags.splice_tags(source, parent.intake, result["string_tag_plan"])
            result["label_moves"] = metadata["label_moves"]
            result["moved_label_count"] = len(result["label_moves"])
            # Bind the normalized confirmation too: even optional params whose
            # values match defaults must conflict when changed under one key.
            metadata["params_sha256"] = hashlib.sha256(params_json.encode("utf-8")).hexdigest()
            restored["_restored_intake"] = tags.annotation_intake(output, parent.intake, metadata, drawing_id)
        except GraphValidationError as exc:
            raise ProducerRefused(exc.code, 422) from None
    elif direct_edit:
        try:
            canonical = mutation_plan.validate_mutations(parent.intake, mutations,
                allow_transforms=True, allow_xdata=False, reject_noop=True)
            output = splice_authored(source, parent.intake, canonical)
        except ProducerRefused:
            raise
        except (ValueError, TypeError, KeyError, RecursionError):
            raise ProducerRefused("PROJECT_WRITE_MUTATION_INVALID", 422) from None
    else:
        output = splice_source(source, parent.intake, mutations)
    receipt = drawing_editor.save_dxf(tenant, project_id, drawing_id, parent_id, output,
                                      request_id=request_id, capability=capability, **restored)
    producer = {
        "schema": SCHEMA, "tool": tool["name"], "tool_version": tool.get("version"),
        "entry": entry, "catalog_digest": catalog_digest,
        "params_sha256": hashlib.sha256(params_json.encode("utf-8")).hexdigest(),
        "input_version_id": str(parent_id), "input_intake_sha256": parent.intake_sha256,
        "input_source_sha256": source_sha256, "request_id": str(request_id),
        "source_mutation": "string-tag-splice" if annotation else "splice",
    }
    if annotation:
        producer.update(output_source_sha256=receipt["source_sha256"],
                        output_intake_sha256=receipt["intake_sha256"])
    return {"result": result, "overlay": overlay, "receipt": receipt, "producer": producer}
