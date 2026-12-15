"""
Minimal, honest ASCII-DXF -> intake parser (guest uploads, the DEFAULT DXF path).

Extracts ONLY what it can literally read from the user's own bytes â€”
LWPOLYLINE / POLYLINE entities and layer names â€” into the exact intake shape
`data/rooftop_demo.intake.json` established:

    {"dwg": <source name>, "layers": [...],
     "polylines": [{"layer", "closed", "pts": [[x, y, z], ...],
                    "xdata": null, "handle", "dxfType"}]}

Classic POLYLINE rows also retain group 70 as flags so Studio's emulator
can distinguish Polyline2d from 3D polylines and meshes.

HONESTY: nothing is invented. No entities -> an intake with zero polylines
(honest and renderable as such). A binary DXF raises â€” nothing reads it here.

This is the DEFAULT DXF extractor and the ONLY one the local (APS_LIVE=0) demo
has: it shows a REAL end-to-end guest flow on the user's own DXF without
fabricating geometry, cheaply and instantly. It is intentionally minimal
(LWPOLYLINE/POLYLINE + layers, with bounded blocks and INSERTs). For full
fidelity (3DFACE/geo/xdata and unsupported block children)
a live deployment can instead route DXF to the DXF-correct APS Activity by
setting LEAF_GUEST_DXF_EXTRACT=aps (see guest_uploads.run_extraction and
da.client.EXTRACT_DXF_ACTIVITY); that path costs a paid APS run. DWG always
extracts through APS.
"""
from __future__ import annotations

from decimal import Decimal, DecimalException
import bisect
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BINARY_SENTINEL = b"AutoCAD Binary DXF"
MAX_POINTS_PER_ENTITY = 10_000
MAX_SPLINE_DEGREE = 10  # AutoCAD's maximum SPLINE degree; larger is hostile input (O(degree^2) per sample)
MAX_SPLINE_KNOTS = MAX_POINTS_PER_ENTITY + MAX_SPLINE_DEGREE + 1
# Bounds on model-space 3DFACE rows kept in `faces3d`: a row cap and an estimated
# compact-JSON byte cap. Faces past either are counted in `faces3d_truncated`, not stored.
MAX_FACES3D = 60_000
FACES3D_MAX_BYTES = 6 * 1024 * 1024
# Whole-intake compact-JSON budget faces3d must fit under (margin below the 8 MiB tool limit).
# Faces are dropped from the end (file order kept) and counted in `faces3d_truncated`.
INTAKE_MAX_BYTES = int(7.5 * 1024 * 1024)
# Reserve for `,"faces3d":` plus `,"faces3d_truncated":<up to 20 digits>`.
_FACES3D_KEYS_RESERVE = 64
# Layer and handle strings on a face share the writer's 255-char name bound.
_FACE3D_STR_MAX_CHARS = 255
# Compact JSON bytes of one face row besides its strings and 12 float reprs:
# {"layer":"","pts":[[,,],[,,],[,,],[,,]],"handle":""} plus the list comma (53), rounded up.
_FACE3D_ROW_OVERHEAD = 64
MAX_LEAF_RECORD_ENTITIES = 100_000
MAX_LEAF_RECORD_BYTES = 4 * 1024 * 1024
_MAX_LEAF_STRING_CHARS = 4096
_LEAF_XDATA_STRINGS = frozenset({1000, 1001, 1002, 1005})
_LEAF_XDATA_CODES = _LEAF_XDATA_STRINGS | {1040, 1070, 1071}
_LEAF_CHUNK_CODES = frozenset({1, 90, 300, 1000})
_LEAF_LITERAL_CODES = _LEAF_XDATA_CODES | _LEAF_CHUNK_CODES | {0, 2, 5, 8, 330}
_INVALID_UTF8 = re.compile(r"[\udc80-\udcff]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Group 410 uses the same name bound as the DXF writer's MAX_LAYER_CHARS.
_LAYOUT_NAME_MAX_CHARS = 255
_MAX_NAMED_BLOCKS = 200
_MAX_ANONYMOUS_BLOCKS = 512
_ANONYMOUS_BLOCK = re.compile(r"\*[DU][0-9]+", re.IGNORECASE)
# Mirrors server/intake_dxf.py's _LINEWEIGHTS (the DXF group-370 enumeration
# the writer accepts): duplicated, not imported, because intake_dxf already
# imports from this module and a reverse import would be circular.
_LINEWEIGHTS = frozenset({-3, -2, -1, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35,
                          40, 50, 53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211})


class DxfParseError(ValueError):
    """The file is not something this minimal parser can honestly read."""


def _layout_block_name(name: str) -> bool:
    """Layout records are containers, unlike renderable anonymous definitions."""
    return re.fullmatch(r"\*(?:Model_Space|Paper_Space[0-9]*)", name, re.IGNORECASE) is not None


_PAPER_ENTITY_KINDS = {
    "LINE": "polylines", "LWPOLYLINE": "polylines", "POLYLINE": "polylines",
    "INSERT": "inserts", "TEXT": "texts", "MTEXT": "texts", "CIRCLE": "circles",
    "ARC": "arcs", "DIMENSION": "dimensions", "ARC_DIMENSION": "dimensions_display",
    "3DFACE": "faces3d",
    "SPLINE": "splines", "MULTILEADER": "mleaders",
}


def _paper_entity_locations(pairs, display_rows=None, owners=None):
    """Project reciprocal sheet ownership without promoting sheet geometry to model."""
    from authored_dynamic_visibility import _records
    from authored_viewport_panels import _paper_layouts_by_owner, _record_owner

    if owners is None:
        owners = _paper_layouts_by_owner(pairs)
    if not owners:
        return {}
    section = block_owner = ""
    locations = {}
    block_dimensions = {}
    seen_handles = set()
    for kind, record in _records(pairs):
        if kind in ("SECTION", "ENDSEC"):
            section = dict(record).get(2, "") if kind == "SECTION" else ""
            block_owner = ""
        elif section == "BLOCKS" and kind == "BLOCK":
            owner = _record_owner(record)
            block_name = dict(record).get(2, "").casefold()
            block_owner = owner if owner in owners and owners[owner][0] == block_name else ""
        elif kind == "ENDBLK":
            block_owner = ""
        elif kind in _PAPER_ENTITY_KINDS and (section == "ENTITIES" or block_owner):
            fields = dict(record)
            handle = fields.get(5, "")
            if not handle:
                continue
            handle_key = handle.casefold()
            if handle_key in seen_handles:
                locations.pop(handle_key, None)
                continue
            seen_handles.add(handle_key)
            owner = _record_owner(record)
            if owner not in owners or (block_owner and owner != block_owner):
                continue
            layout = owners[owner][1]
            explicit = fields.get(410, "")
            if ((explicit and explicit.casefold() != layout.casefold())
                    or len(layout) > _LAYOUT_NAME_MAX_CHARS or _CONTROL_RE.search(layout)):
                continue
            locations[handle_key] = {
                "kind": _PAPER_ENTITY_KINDS[kind], "handle": handle, "layout": layout,
            }
            if display_rows is not None and block_owner and kind in ("DIMENSION", "ARC_DIMENSION"):
                display = _parse_dimension_display(record, kind)
                if display is not None:
                    locations[handle_key]["kind"] = "dimensions_display"
                    display.update({"space": "paper", "layout": layout})
                    block_dimensions[handle_key] = display
    if display_rows is not None:
        display_rows.extend(row for key, row in block_dimensions.items() if key in locations)
    return locations


def _mleader_number(value, integer=False):
    try:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("non-finite value")
        return int(value) if integer else number
    except (ValueError, TypeError, OverflowError) as exc:
        raise DxfParseError("malformed MLEADER numeric value") from exc


def polyline_for_snapshot(row, stored):
    """Compare a fresh row using the fields available in a legacy intake."""
    if (isinstance(stored, dict) and "dxfType" not in stored and "flags" not in stored
            and isinstance(row, dict) and row.get("dxfType") in ("LWPOLYLINE", "POLYLINE")):
        return {k: v for k, v in row.items() if k not in ("dxfType", "flags")}
    return row


def for_snapshot(parsed, stored):
    """Project only for comparison. Keep the parsed rows and stored bytes intact."""
    rows, old = parsed.get("polylines"), stored.get("polylines")
    if not isinstance(rows, list) or not isinstance(old, list) or len(rows) != len(old):
        return parsed
    return {**parsed, "polylines": [polyline_for_snapshot(row, prior)
                                    for row, prior in zip(rows, old)]}


def parse_dxf_file(
    path: Path, *, source_name: str = "", include_model_entity_counts: bool = False,
) -> Dict[str, Any]:
    raw = Path(path).read_bytes()
    return parse_dxf_bytes(
        raw, source_name=source_name or Path(path).name,
        include_model_entity_counts=include_model_entity_counts,
    )


def parse_dxf_bytes(
    raw: bytes, *, source_name: str = "upload.dxf", include_measurement_evidence: bool = True,
    include_model_entity_counts: bool = False,
    include_paper_entity_locations: bool = False,
) -> Dict[str, Any]:
    if raw.startswith(BINARY_SENTINEL):
        raise DxfParseError(
            "binary DXF is not supported; re-save this drawing as ASCII DXF "
            "or upload the DWG instead")
    try:
        text = raw.decode("utf-8-sig", errors="replace")
    except Exception as exc:  # pragma: no cover - decode with replace cannot raise
        raise DxfParseError(f"undecodable DXF: {exc}") from exc

    literal_text = {}
    pairs = _group_pairs(text, literal_text=literal_text)
    layers: List[str] = []
    # Membership set beside the ordered list. `layers` stays a list because
    # first-seen ORDER is part of the intake shape; the set only answers
    # "seen already?" in O(1). A plain `x not in layers` scan was quadratic in
    # the number of unique layers, and a guest can pick that number: ~36 bytes
    # per LAYER entry means ~728k layers fit inside LEAF_UPLOAD_MAX_BYTES,
    # which measured out to over an hour of pegged CPU on ONE unauthenticated
    # upload. Cheap to write, and it was the live-traffic blocker for routing
    # DXF here (see guest_uploads.run_extraction).
    seen_layers: set[str] = set()
    # GAPS 51 (film take 4): layers the drawing itself hides (frozen, 70 bit
    # 1, or off, a negative 62 colour), in table order, so a viewer starts
    # with AutoCAD's own visibility instead of drawing frozen rails and tags.
    hidden_layers: List[str] = []
    hidden_seen: set[str] = set()
    polylines: List[Dict[str, Any]] = []
    texts: List[Dict[str, Any]] = []
    splines: List[Dict[str, Any]] = []
    beam_ellipses: List[Dict[str, Any]] = []
    circles: List[Dict[str, Any]] = []
    arcs: List[Dict[str, Any]] = []
    inserts: List[Dict[str, Any]] = []
    blocks: Dict[str, Any] = {}
    block_names: Dict[str, str] = {}
    block_record_names: Dict[str, str] = {}
    parse_errors: List[str] = []
    block_count = 0
    anonymous_block_count = 0
    blocks_truncated = 0
    has_blocks = False
    handle_seq = 0
    dropped_count = [0]
    # W4g-7b-04s: LINEAR/ALIGNED dimensions (the DM intake shape; the layer
    # comes from group 8, like every other entity here) and the loaded
    # dimstyle catalogue.
    dimensions: List[Dict[str, Any]] = []
    dimensions_display: List[Dict[str, Any]] = []
    display_paper_owners = None
    dimensions_unsupported = 0
    dimstyles: List[str] = []
    seen_dimstyles: set[str] = set()
    # W4g-7b-3s: colour/linetype/lineweight for every LINE / LWPOLYLINE /
    # CIRCLE / ARC / INSERT, the same EP shape da/intake_parse.py builds from
    # accoreconsole's entget so the plan route's DXF preflight
    # (server/routers/drawings.py) can compare a set_color/set_linetype/
    # set_lineweight target's actual DXF groups the same way either source.
    properties: Dict[str, Any] = {}
    display = _DisplayIntake()
    insert_properties: Dict[str, Any] = {}
    beam_polyline3d_handles = []
    objects = {}
    elevation_evidence = []
    model_records = {}
    model_entity_counts: Dict[str, int] = {}
    textstyles = {}
    text_style_catalogue = {}
    mleader_records = []
    faces3d: List[Dict[str, Any]] = []
    faces3d_row_bytes: List[int] = []  # per-face upper size estimate, parallel to faces3d
    face_seq = 0
    faces3d_bytes = 2  # the enclosing [] of the compact JSON list
    faces3d_truncated = 0
    faces3d_invalid = 0
    layer_colors: Dict[str, Any] = {}
    layer_linetypes: Dict[str, str] = {}
    layer_lineweights: Dict[str, int] = {}
    linetypes: Dict[str, List[float]] = {}
    ltscale: Optional[float] = None
    celtscale: Optional[float] = None
    lwdisplay: Optional[bool] = None
    tables: List[Dict[str, Any]] = []
    hatches: List[Dict[str, Any]] = []
    hatches_skipped = 0
    xrefs_unresolved: List[Dict[str, str]] = []
    extmin: Optional[List[float]] = None
    extmax: Optional[List[float]] = None
    extra_budget = [50_000]
    anonymous_extra_budget = [50_000]
    extra_truncated = [False]

    i = 0
    n = len(pairs)
    active_layer = None
    insunits = None
    declared_units = set()
    format_header_codes = {"$ACADVER": 1, "$DWGCODEPAGE": 3}
    format_declarations: dict[str, str] = {}
    conflicting_format_fields: set[str] = set()
    section: Optional[str] = None
    while i < n:
        code, value = pairs[i]
        if code == 0 and value == "SECTION" and i + 1 < n and pairs[i + 1][0] == 2:
            section = pairs[i + 1][1].upper()
            if section == "BLOCKS":
                has_blocks = True
            i += 2
            continue
        if code == 0 and value == "ENDSEC":
            section = None
            i += 1
            continue
        if section == "HEADER" and code == 9 and value == "$CLAYER":
            if i + 1 < n and pairs[i + 1][0] == 8 and pairs[i + 1][1]:
                active_layer = pairs[i + 1][1]
        if section == "HEADER" and code == 9 and i + 1 < n:
            field = value.upper()
            value_code, declaration = pairs[i + 1]
            if format_header_codes.get(field) == value_code and declaration:
                declaration = declaration.upper()
                if format_declarations.setdefault(field, declaration) != declaration:
                    conflicting_format_fields.add(field)
        if section == "HEADER" and (code, value) == (9, "$INSUNITS"):
            if i + 1 < n and pairs[i + 1][0] == 70:
                try:
                    insunits = int(pairs[i + 1][1])
                except ValueError:
                    insunits = None
                declared_units.add(insunits)
            else:
                declared_units.add(None)
        if section == "HEADER" and code == 9 and value == "$LTSCALE":
            if i + 1 < n and pairs[i + 1][0] == 40:
                try:
                    v = float(pairs[i + 1][1])
                    if math.isfinite(v) and v > 0:
                        ltscale = v
                except ValueError:
                    pass
        if section == "HEADER" and code == 9 and i + 1 < n:
            next_code, raw_value = pairs[i + 1]
            if value == "$CELTSCALE" and next_code == 40:
                candidate = _display_number(raw_value)
                if candidate is not None and candidate > 0:
                    celtscale = candidate
            elif value == "$LWDISPLAY" and next_code == 290 and raw_value in ("0", "1"):
                lwdisplay = raw_value == "1"
        if section == "HEADER" and code == 9 and value in ("$EXTMIN", "$EXTMAX"):
            j = i + 1
            ext_pt = {}
            while j < n and pairs[j][0] not in (0, 9):
                if pairs[j][0] in (10, 20, 30):
                    try:
                        v = float(pairs[j][1])
                        if math.isfinite(v):
                            ext_pt[pairs[j][0]] = v
                    except ValueError:
                        pass
                j += 1
            if 10 in ext_pt and 20 in ext_pt:
                pt3 = [round(ext_pt[10], 3), round(ext_pt[20], 3), round(ext_pt.get(30, 0.0), 3)]
                if value == "$EXTMIN":
                    extmin = pt3
                else:
                    extmax = pt3
            i = j
            continue
        if section == "OBJECTS" and code == 0:
            j = i + 1
            while j < n and pairs[j][0] != 0:
                j += 1
            record = pairs[i + 1:j]
            handle = next((v.upper() for c, v in record if c == 5), None)
            if handle:
                objects[handle] = (value.upper(), record)
            i = j
            continue
        if section == "TABLES" and code == 0 and value == "BLOCK_RECORD":
            groups, i = _entity_groups(pairs, i + 1)
            handle, name = groups.get(5, "").upper(), groups.get(2, "").casefold()
            if handle and name and block_record_names.setdefault(handle, name) != name:
                block_record_names[handle] = ""
            continue
        if section == "TABLES" and code == 0 and value == "STYLE":
            groups, i = _entity_groups(pairs, i + 1)
            name = groups.get(2, "")
            if groups.get(5):
                textstyles[groups[5].upper()] = name
            if name and name.casefold() != "standard":
                text_style_catalogue.setdefault(name.casefold(), {
                    "name": name,
                    **{field: groups[code] for code, field, _ in _TEXT_STYLE_FIELDS if code in groups},
                })
            continue
        if section == "TABLES" and code == 0 and value == "LTYPE":
            j = i + 1
            lt_name = None
            dashes: List[float] = []
            while j < n and pairs[j][0] != 0:
                code_j, value_j = pairs[j]
                if code_j == 2 and lt_name is None:
                    lt_name = value_j.strip()
                elif code_j == 49:
                    try:
                        dv = float(value_j.strip())
                        if math.isfinite(dv):
                            dashes.append(round(dv, 5))
                    except ValueError:
                        pass
                j += 1
            if lt_name and lt_name.casefold() not in ("continuous", "bylayer", "byblock"):
                if not dashes:
                    dashes = list(_STANDARD_LTYPE_FALLBACKS.get(lt_name.upper(), ()))
                if dashes:
                    linetypes[lt_name] = dashes
            i = j
            continue
        if section == "TABLES" and code == 0 and value == "LAYER":
            # the next code-2 before the next code-0 names the layer
            j = i + 1
            name, hidden = None, False
            layer_aci = None
            layer_rgb = None
            layer_ltype = None
            layer_lw = None
            while j < n and pairs[j][0] != 0:
                code_j, value_j = pairs[j]
                if code_j == 2 and name is None:
                    name = value_j
                    if value_j not in seen_layers:
                        seen_layers.add(value_j)
                        layers.append(value_j)
                elif code_j == 6 and layer_ltype is None:
                    lt_v = value_j.strip()
                    if lt_v and lt_v.casefold() not in ("continuous", "bylayer", "byblock"):
                        layer_ltype = lt_v
                elif code_j == 370:
                    try:
                        lw_v = int(value_j.strip())
                        if lw_v in _LINEWEIGHTS:
                            layer_lw = lw_v
                    except ValueError:
                        pass
                elif code_j == 70:
                    try:
                        hidden = hidden or bool(int(value_j.strip()) & 1)
                    except ValueError:
                        pass
                elif code_j == 62:
                    try:
                        raw_aci = int(value_j.strip())
                        hidden = hidden or raw_aci < 0
                        abs_aci = abs(raw_aci)
                        if 1 <= abs_aci <= 255:
                            layer_aci = abs_aci
                    except ValueError:
                        pass
                elif code_j == 420:
                    try:
                        packed = int(value_j.strip()) & 0xFFFFFF
                        layer_rgb = [(packed >> 16) & 0xFF, (packed >> 8) & 0xFF, packed & 0xFF]
                    except ValueError:
                        pass
                j += 1
            if hidden and name is not None and name not in hidden_seen:
                hidden_seen.add(name)
                hidden_layers.append(name)
            if name is not None and (layer_rgb is not None or (layer_aci is not None and layer_aci != 7)):
                color_entry: Dict[str, Any] = {"aci": layer_aci if layer_aci is not None else 7}
                if layer_rgb is not None:
                    color_entry["rgb"] = layer_rgb
                layer_colors[name] = color_entry
            if name is not None and layer_ltype is not None:
                layer_linetypes[name] = layer_ltype
            if name is not None and layer_lw is not None:
                layer_lineweights[name] = layer_lw
            i = j
            continue
        if section == "TABLES" and code == 0 and value == "DIMSTYLE":
            j = i + 1
            while j < n and pairs[j][0] != 0:
                j += 1
            for code, value in pairs[i + 1:j]:
                if code == 2 and value not in seen_dimstyles:
                    seen_dimstyles.add(value)
                    dimstyles.append(value)
            i = j
            continue
        if section == "BLOCKS" and code == 0 and value == "BLOCK":
            header, child_start = _entity_groups(pairs, i + 1)
            name = header.get(2, "")
            anonymous = _ANONYMOUS_BLOCK.fullmatch(name) is not None
            eligible = bool(name) and not _layout_block_name(name)
            if eligible:
                if anonymous:
                    anonymous_block_count += 1
                else:
                    block_count += 1
            within_budget = (anonymous_block_count <= _MAX_ANONYMOUS_BLOCKS if anonymous
                             else block_count <= _MAX_NAMED_BLOCKS)
            if eligible and not within_budget and name.casefold() not in block_names:
                blocks_truncated += 1
                # Scan omitted definitions once, without tessellation or evidence allocation.
                flags = _int(header.get(70, "0"))
                xref_path = header.get(1) or header.get(3) or ""
                if flags & (4 | 8) and xref_path:
                    xrefs_unresolved.append({"name": name, "path": xref_path})
                i = child_start
                while i < n and pairs[i] not in ((0, "ENDBLK"), (0, "ENDSEC"),
                                                (0, "BLOCK"), (0, "EOF")):
                    i += 1
                if i < n and pairs[i] == (0, "ENDBLK"):
                    _, i = _entity_groups(pairs, i + 1)
                continue
            name, block, i = _parse_block(
                pairs, i + 1, parse_errors, include_measurement_evidence,
                extra_budget=anonymous_extra_budget if anonymous else extra_budget,
                extra_truncated=extra_truncated, xrefs_unresolved=xrefs_unresolved, display=display,
            )
            if eligible:
                # Use the same case-insensitive identity as INSERT resolution.
                key = name.casefold()
                prior = block_names.get(key)
                if prior is not None and blocks[prior] != block:
                    raise DxfParseError(f"conflicting block definitions: {name[:120]!r}")
                if prior is None:
                    blocks[name] = block
                    block_names[key] = name
            continue
        if section == "ENTITIES" and code == 0:
            space_info = {}
            j = i + 1
            while j < n and pairs[j][0] != 0:
                if pairs[j] == (67, "1"):
                    space_info["space"] = "paper"
                elif pairs[j][0] == 410:
                    space_info["layout"] = pairs[j][1]
                j += 1
            record = pairs[i + 1:j]
            handle = next((v for c, v in record if c == 5), None)
            if include_measurement_evidence and handle and value in ("LINE", "LWPOLYLINE", "POLYLINE"):
                if _explicit_elevation(pairs, j, value, dict(record)):
                    elevation_evidence.append(handle)
            if handle:
                if value == "POLYLINE":
                    vertex_end = j
                    while vertex_end < n and pairs[vertex_end] == (0, "VERTEX"):
                        vertex_end += 1
                        while vertex_end < n and pairs[vertex_end][0] != 0:
                            if pairs[vertex_end][0] in (40, 41, 42):
                                record.append(pairs[vertex_end])
                            vertex_end += 1
                model_records[handle] = (value, record)
            layout = space_info.get("layout", "")
            if layout and layout.casefold() != "model":
                space_info["space"] = "paper"
            if not space_info.get("space"):
                space_info.clear()
                # Compound children belong to their INSERT or POLYLINE parent.
                if include_model_entity_counts and value not in ("ATTRIB", "VERTEX", "SEQEND"):
                    layer = next((v for c, v in record if c == 8), "0") or "0"
                    model_entity_counts[layer] = model_entity_counts.get(layer, 0) + 1
            elif not layout or len(layout) > _LAYOUT_NAME_MAX_CHARS or _CONTROL_RE.search(layout):
                # Keep paper classification without exporting an invalid name or inventing a tab.
                space_info.pop("layout", None)
        if section == "ENTITIES" and code == 0:
            display.add(record, value, space_info)
            if value == "LEADER":
                i = j
                continue
        if section == "ENTITIES" and code == 0 and value == "3DFACE" and not space_info:
            # Model-space 3DFACE (the APS faces3d shape plus a handle). Paper-space
            # faces keep only the paper-entity location path. Uses its own face_seq so
            # it never shifts other entities' synthetic L-handles. Bounded by
            # MAX_FACES3D rows and FACES3D_MAX_BYTES estimated JSON; once either
            # bound is hit every later face is counted as truncated.
            face_seq += 1
            if faces3d_truncated or len(faces3d) >= MAX_FACES3D:
                faces3d_truncated += 1
                i = j
                continue
            groups = dict(record)
            corners = []
            malformed = False
            for k in range(4):
                if (10 + k) not in groups and (20 + k) not in groups and (30 + k) not in groups:
                    break
                point = [_face_float(groups.get(10 + k, "0")), _face_float(groups.get(20 + k, "0")),
                         _face_float(groups.get(30 + k, "0"))]
                if None in point:
                    malformed = True
                    break
                corners.append(point)
            if malformed:
                corners = []  # an unparseable corner value makes the face invalid, never 0.0
            if len(corners) == 3:
                corners.append(list(corners[2]))
            layer = groups.get(8, "") or "0"
            # Real group-5 handles stay as given; synthetic ones are labeled non-hex.
            face_handle = groups.get(5, "") or f"T{face_seq:X}"
            if (len(corners) != 4 or not all(math.isfinite(c) for pt in corners for c in pt)
                    or len(layer) > _FACE3D_STR_MAX_CHARS or _CONTROL_RE.search(layer)
                    or len(face_handle) > _FACE3D_STR_MAX_CHARS or _CONTROL_RE.search(face_handle)):
                faces3d_invalid += 1
                i = j
                continue
            # Cheap upper estimate of this row's compact JSON size (no json.dumps per
            # face): exact float reprs, strings at worst-case escape width.
            row_bytes = _FACE3D_ROW_OVERHEAD + sum(len(repr(c)) for pt in corners for c in pt)
            for text in (layer, face_handle):
                row_bytes += (len(text) + text.count('"') + text.count("\\")) if text.isascii() else 12 * len(text)
            if faces3d_bytes + row_bytes > FACES3D_MAX_BYTES:
                faces3d_truncated += 1
                i = j
                continue
            faces3d_bytes += row_bytes
            faces3d_row_bytes.append(row_bytes)
            faces3d.append({"layer": layer, "pts": corners, "handle": face_handle})
            if layer not in seen_layers:
                seen_layers.add(layer)
                layers.append(layer)
            i = j
            continue
        if section == "ENTITIES" and code == 0 and value == "MULTILEADER":
            if not space_info:
                mleader_records.append(record)
            i = j
            continue
        if section == "ENTITIES" and code == 0 and value == "HATCH":
            if not space_info:
                if len(hatches) >= 5000:
                    hatches_skipped += 1
                else:
                    hatch_row = _parse_hatch(record)
                    if hatch_row is not None:
                        handle_seq += 1
                        if not hatch_row["handle"]:
                            hatch_row["handle"] = f"L{handle_seq:X}"
                        if hatch_row["layer"] not in seen_layers:
                            seen_layers.add(hatch_row["layer"])
                            layers.append(hatch_row["layer"])
                        hatches.append(hatch_row)
                    else:
                        hatches_skipped += 1
            i = j
            continue
        if section == "ENTITIES" and code == 0 and value == "ACAD_TABLE":
            if not space_info:
                groups = dict(record)
                tbl_block = groups.get(2, "")
                if tbl_block:
                    tbl_layer = groups.get(8, "0") or "0"
                    tbl_handle = groups.get(5, "")
                    handle_seq += 1
                    if not tbl_handle:
                        tbl_handle = f"L{handle_seq:X}"
                    if tbl_layer not in seen_layers:
                        seen_layers.add(tbl_layer)
                        layers.append(tbl_layer)
                    tbl_pt = [round(v, 3) for v in _group_point(groups)]
                    tables.append({
                        "handle": tbl_handle,
                        "layer": tbl_layer,
                        "block": tbl_block,
                        "pt": tbl_pt,
                        "rows": _int(groups.get(91, "0")),
                        "cols": _int(groups.get(92, "0")),
                    })
            i = j
            continue
        if section == "ENTITIES" and code == 0 and value == "INSERT":
            entity, i = _parse_insert(pairs, i + 1, dropped_count, include_measurement_evidence)
            if entity is not None:
                entity.update(space_info)
            props = entity.pop("_properties", None)
            has_attribs = entity.pop("_has_attribs", False)
            if has_attribs:
                attribs, i = _parse_insert_attribs(pairs, i, display=display, context=space_info)
                if attribs:
                    entity["attribs"] = attribs
            if entity["layer"] not in seen_layers:
                seen_layers.add(entity["layer"])
                layers.append(entity["layer"])
            inserts.append(entity)
            if props is not None and entity.get("handle"):
                insert_properties[entity["handle"]] = props
            continue
        if section == "ENTITIES" and code == 0 and value == "SOLID":
            if not space_info and len(hatches) < 5000:
                solid_row = _parse_model_solid_2d(record)
                if solid_row is not None:
                    handle_seq += 1
                    if not solid_row["handle"]:
                        solid_row["handle"] = f"L{handle_seq:X}"
                    if solid_row["layer"] not in seen_layers:
                        seen_layers.add(solid_row["layer"])
                        layers.append(solid_row["layer"])
                    hatches.append(solid_row)
            i = j
            continue
        if section == "ENTITIES" and code == 0 and value in ("SPLINE", "ELLIPSE"):
            if include_measurement_evidence:
                if value == "SPLINE":
                    entity = _spline_measurement_path(record)
                    splines.append(entity)
                else:
                    entity = _ellipse_measurement_path(record)
                    beam_ellipses.append(entity)
                entity.update(space_info)
                if entity["layer"] not in seen_layers:
                    seen_layers.add(entity["layer"])
                    layers.append(entity["layer"])
            if not space_info:
                tess = _tessellate_model_spline(record) if value == "SPLINE" else _tessellate_model_ellipse(record)
                if tess is not None:
                    handle_seq += 1
                    _finish_entity(tess, handle_seq, layers, seen_layers, polylines, properties)
            i = j
            continue
        if section == "ENTITIES" and code == 0 and value == "LWPOLYLINE":
            entity, i = _parse_lwpolyline(pairs, i + 1, dropped_count)
            if entity is not None:
                if include_measurement_evidence:
                    _retain_short_segment_vectors(entity, record, "LWPOLYLINE")
                entity.update(space_info)
            handle_seq += 1
            _finish_entity(entity, handle_seq, layers, seen_layers, polylines, properties)
            continue
        if section == "ENTITIES" and code == 0 and value == "POLYLINE":
            entity, i = _parse_polyline(pairs, i + 1, dropped_count, measure=include_measurement_evidence)
            if entity is not None:
                entity.update(space_info)
            handle_seq += 1
            _finish_entity(entity, handle_seq, layers, seen_layers, polylines, properties)
            if entity.pop("polyline3d", False) and entity["closed"] and len(entity["pts"]) >= 2:
                beam_polyline3d_handles.append(entity["handle"])
            continue
        if section == "ENTITIES" and code == 0 and value == "LINE":
            # A LINE is a 2-point open polyline to the viewer and to every tool: no new
            # intake field, the frozen Â§1 shape renders it as-is.
            entity, i = _parse_line(pairs, i + 1, dropped_count)
            if entity is not None:
                if include_measurement_evidence:
                    _retain_short_segment_vectors(entity, record, "LINE")
                entity.update(space_info)
            handle_seq += 1
            _finish_entity(entity, handle_seq, layers, seen_layers, polylines, properties)
            continue
        if section == "ENTITIES" and code == 0 and value in ("CIRCLE", "ARC"):
            # W4g-3: the kinds the browser engine draws besides lines and
            # polylines, as ADDITIVE Â§1 fields `circles` / `arcs` (a viewer
            # or tool that does not know them ignores them). Centre in WCS,
            # radius, the normal, and for an arc its start/end in degrees.
            entity, i = _parse_circle_or_arc(pairs, i + 1, value, dropped_count)
            if entity is not None:
                entity.update(space_info)
            handle_seq += 1
            if entity is not None:
                props = entity.pop("_properties", None)
                if not entity["handle"]:
                    entity["handle"] = f"L{handle_seq:X}"
                if entity["layer"] not in seen_layers:
                    seen_layers.add(entity["layer"])
                    layers.append(entity["layer"])
                (circles if value == "CIRCLE" else arcs).append(entity)
                if props is not None:
                    properties[entity["handle"]] = props
            continue
        if section == "ENTITIES" and code == 0 and value in ("DIMENSION", "ARC_DIMENSION"):
            display_dim = _parse_dimension_display(record, value)
            if display_dim is not None:
                display_dim.update({"space": "model", **space_info})
                # Owner-only paper entities must never be presented as model geometry.
                from authored_viewport_panels import _paper_layouts_by_owner, _record_owner
                if display_paper_owners is None:
                    display_paper_owners = _paper_layouts_by_owner(pairs)
                owner = _record_owner(record)
                if owner in display_paper_owners:
                    layout = display_paper_owners[owner][1]
                    display_dim["space"] = "paper"
                    explicit = dict(record).get(410, "")
                    if (len(layout) <= _LAYOUT_NAME_MAX_CHARS and not _CONTROL_RE.search(layout)
                            and (not explicit or explicit.casefold() == layout.casefold())):
                        display_dim["layout"] = layout
                    else:
                        display_dim.pop("layout", None)
                if not display_dim["handle"]:
                    display_dim["handle"] = f"L{handle_seq + 1:X}"
                dimensions_display.append(display_dim)
                if display_dim["layer"] not in seen_layers:
                    seen_layers.add(display_dim["layer"])
                    layers.append(display_dim["layer"])
                i = j
                handle_seq += 1
                continue
            entity, i = _parse_dimension(pairs, i + 1)
            if entity is not None:
                entity.update(space_info)
            handle_seq += 1
            if entity.get("unsupported"):
                dimensions_unsupported += 1
            else:
                entity.pop("unsupported", None)
                if not entity["handle"]:
                    entity["handle"] = f"L{handle_seq:X}"
                if entity["layer"] not in seen_layers:
                    seen_layers.add(entity["layer"])
                    layers.append(entity["layer"])
                dimensions.append(entity)
            continue
        if section == "ENTITIES" and code == 0 and value in ("TEXT", "MTEXT"):
            entity, i = _parse_text(pairs, i + 1, value)
            if entity is not None:
                entity.update(space_info)
            handle_seq += 1
            if entity["text"]:
                if not entity["handle"]:
                    entity["handle"] = f"L{handle_seq:X}"
                if entity["layer"] not in seen_layers:
                    seen_layers.add(entity["layer"])
                    layers.append(entity["layer"])
                texts.append(entity)
            continue
        i += 1

    if conflicting_format_fields:
        fields = ", ".join(sorted(conflicting_format_fields))
        raise DxfParseError(f"conflicting DXF header declarations: {fields}")

    resolved_inserts = []
    beam_insert_placements = {}
    for entity in inserts:
        block_name = block_names.get(entity["name"].casefold())
        if block_name is None:
            parse_errors.append(
                f"INSERT {entity['handle']}: unresolved block reference {entity['name']}")
        else:
            entity["name"] = block_name
            placement = entity.pop("measurement_placement", None)
            if placement is not None:
                beam_insert_placements.setdefault(entity["handle"], []).append(placement)
            resolved_inserts.append(entity)
            if entity.get("handle") in insert_properties:
                properties[entity["handle"]] = insert_properties[entity["handle"]]
    out: Dict[str, Any] = {"dwg": source_name, "layers": layers, "polylines": polylines}
    if include_model_entity_counts:
        out["model_entity_counts"] = model_entity_counts
    if beam_polyline3d_handles:
        out["beam_polyline3d_handles"] = beam_polyline3d_handles
    if beam_insert_placements:
        out["beam_insert_placements"] = beam_insert_placements
    if beam_ellipses:
        out["beam_ellipses"] = beam_ellipses
    if splines:
        out["splines"] = splines
    if elevation_evidence:
        out["elevation_evidence"] = elevation_evidence
    if len(declared_units) > 1:
        out["insunits_error"] = "Conflicting drawing insertion units."
    elif insunits is not None:
        out["insunits"] = insunits
    if active_layer is not None:
        out["active_layer"] = active_layer
    if hidden_layers:
        out["hidden_layers"] = hidden_layers
    if layer_colors:
        out["layer_colors"] = layer_colors
    if layer_linetypes:
        out["layer_linetypes"] = layer_linetypes
    if layer_lineweights:
        out["layer_lineweights"] = layer_lineweights
    if linetypes:
        out["linetypes"] = linetypes
    if ltscale is not None and abs(ltscale - 1.0) > 1e-6:
        out["ltscale"] = round(ltscale, 5)
    if celtscale is not None:
        out["celtscale"] = celtscale
    if lwdisplay is not None:
        out["lwdisplay"] = lwdisplay
    display.attach(out, blocks)
    if extmin is not None and extmax is not None and extmin[0] <= extmax[0] and extmin[1] <= extmax[1]:
        out["extents"] = {"min": extmin, "max": extmax}
    if xrefs_unresolved:
        out["xrefs_unresolved"] = xrefs_unresolved
    if tables:
        out["tables"] = tables
    if hatches:
        out["hatches"] = hatches
    if hatches_skipped:
        out["hatches_skipped"] = hatches_skipped
    if extra_truncated[0]:
        out["extra_truncated"] = True
    def dictionary_entries(record):
        key = None
        for code, value in record:
            if code == 3:
                key = value
            elif code in (350, 360) and key is not None:
                yield key, value.upper()
                key = None

    # AutoCAD stores the style name in the named-object dictionary. Group 3
    # on the style record is a description in these drawings.
    mleader_style_names = {}
    for kind, record in objects.values():
        if kind != "DICTIONARY" or next((v for c, v in record if c == 330), "0") != "0":
            continue
        for key, dictionary in dictionary_entries(record):
            if key.upper() != "ACAD_MLEADERSTYLE":
                continue
            dictionary_kind, style_dictionary = objects.get(dictionary, (None, []))
            if dictionary_kind == "DICTIONARY":
                for name, handle in dictionary_entries(style_dictionary):
                    if name:
                        mleader_style_names.setdefault(handle, name)

    mlstyles = {}
    for handle, (kind, record) in objects.items():
        if kind == "MLEADERSTYLE":
            groups = dict(record)
            style = {"name": mleader_style_names.get(handle, groups.get(3, "")),
                     "textstyle": textstyles.get(groups.get(342, "").upper(), ""),
                     **{field: round(_mleader_number(groups.get(code, "0")), 5)
                        for field, code in (("height", 45), ("arrow", 44),
                                            ("dogleg", 43), ("gap", 42))},
                     "segments": _mleader_number(groups.get(173, "0"), integer=True)}
            mlstyles[handle] = style
            out.setdefault("mlstyles", []).append(style)
    callout_blocks = {handle: block_names[key] for handle, key in block_record_names.items()
                      if key in block_names and blocks[block_names[key]]["complete"]}
    for record in mleader_records:
        entity = _parse_mleader(record, mlstyles, textstyles, callout_blocks)
        if entity is None:
            out["mleaders_unsupported"] = out.get("mleaders_unsupported", 0) + 1
            handle = next((value for code, value in record if code == 5), "")
            if handle:
                out.setdefault("mleaders_unsupported_handles", []).append(handle.upper())
        else:
            out.setdefault("mleaders", []).append(entity)
            if entity["layer"] not in seen_layers:
                seen_layers.add(entity["layer"])
                layers.append(entity["layer"])
    envelope_only = set()
    envelope_item_count = 0
    for kind, record in objects.values():
        if kind != "DICTIONARY" or next((v for c, v in record if c == 330), "0") != "0":
            continue
        for key, dictionary in dictionary_entries(record):
            if key == "LEAF_INTAKE_ENVELOPE":
                marker_kind, marker = objects.get(dictionary, (None, []))
                root_handle = next((v.upper() for c, v in record if c == 5), None)
                owner = next((v.upper() for c, v in marker if c == 330), None)
                if (marker_kind == "XRECORD" and root_handle is not None
                        and owner == root_handle and (100, "AcDbXrecord") in marker
                        and envelope_item_count < 8):
                    for code, item in marker:
                        if code != 1:
                            continue
                        if item in ("dimstyle-standard", "groups", "blocks"):
                            envelope_only.add(item)
                        envelope_item_count += 1
                        if envelope_item_count == 8:
                            break
            if key.upper() != "ACAD_GROUP":
                continue
            group_kind, group_dictionary = objects.get(dictionary, (None, []))
            if group_kind != "DICTIONARY":
                raise DxfParseError("ACAD_GROUP must reference a DICTIONARY")
            out["groups"] = []
            for name, handle in dictionary_entries(group_dictionary):
                group_kind, group = objects.get(handle, (None, []))
                if group_kind != "GROUP":
                    raise DxfParseError("ACAD_GROUP entry must reference a GROUP")
                out["groups"].append({
                    "handle": handle, "name": name, "owner": dictionary,
                    "flags": int(next((v for c, v in group if c == 70), "0")),
                    "selectable": int(next((v for c, v in group if c == 71), "1")),
                    "members": [v.upper() for c, v in group if c == 340]})
    if properties:
        out["properties"] = properties
    if dropped_count[0]:
        out["propertiesDropped"] = dropped_count[0]
    if texts:
        # ADDITIVE Â§1 field (frontend ignores unknown keys): drawing labels for tools
        # that classify views by the text inside a frame.
        out["texts"] = texts
    used_text_styles = {row["style"].casefold() for row in texts if "style" in row}
    used_text_styles.update(child["style"].casefold()
                            for block in blocks.values() for child in block["children"]
                            if child["kind"] == "TEXT" and "style" in child)
    captured_styles = {key: text_style_catalogue[key] for key in sorted(used_text_styles)
                       if key in text_style_catalogue}
    if captured_styles:
        out["text_styles"] = captured_styles
    if circles:
        out["circles"] = circles
    if arcs:
        out["arcs"] = arcs
    if faces3d:
        out["faces3d"] = faces3d
    if faces3d_truncated:
        out["faces3d_truncated"] = faces3d_truncated
    if faces3d_invalid:
        out["faces3d_invalid"] = faces3d_invalid
    if resolved_inserts:
        out["inserts"] = resolved_inserts
    if dimensions:
        out["dimensions"] = dimensions
    paper_locations = {}
    if include_paper_entity_locations or (has_blocks and (0, "LAYOUT") in pairs):
        paper_locations = _paper_entity_locations(pairs, display_rows=dimensions_display,
                                                   owners=display_paper_owners)
    if dimensions_display:
        out["dimensions_display"] = dimensions_display
    if "dimstyle-standard" in envelope_only:
        dimstyles = [name for name in dimstyles if name.casefold() != "standard"]
    if dimstyles:
        out["dimstyles"] = dimstyles
    if dimensions_unsupported:
        out["dimensions_unsupported"] = dimensions_unsupported
    if has_blocks:
        out["blocks"] = blocks
    for item in ("groups", "blocks"):
        if item in envelope_only:
            out.pop(item, None)
    if blocks_truncated:
        # Legacy signal counts encountered definitions; the additive field counts omissions.
        out["blocksCapped"] = block_count + anonymous_block_count
        out["blocks_truncated"] = blocks_truncated
    out["memberEvidenceCovered"] = True
    if model_records:
        entities = {e["handle"]: e for field in ("polylines", "circles", "arcs")
                    for e in out.get(field, [])}
        graph = {**objects, **{h.upper(): row for h, row in model_records.items()}}
        def dimension_dependency(record):
            pending = [v.upper() for c, v in record if c in (330, 340, 350, 360)]
            visited = set()
            while pending:
                target = pending.pop()
                if target in visited:
                    continue
                visited.add(target)
                if len(visited) > 256:
                    return True
                kind, data = graph.get(target, (None, []))
                if kind in ("DIMENSION", "ARC_DIMENSION"):
                    return True
                if kind in ("DIMASSOC", "DICTIONARY", "XRECORD"):
                    pending.extend(v.upper() for c, v in data if c in (330, 331, 340, 350, 360))
            return False
        associated = set()
        for kind, record in objects.values():
            if kind == "DIMASSOC" and dimension_dependency(record):
                associated.update(v.upper() for c, v in record if c in (331, 332, 340))
        for handle, (kind, record) in model_records.items():
            if kind not in ("LINE", "LWPOLYLINE", "POLYLINE", "CIRCLE", "ARC"):
                continue
            entity = entities.get(handle)
            if entity is None:
                continue
            groups = dict(record)
            # w4g-classic-polyline-ocs: a classic POLYLINE whose flag 70 sets
            # any POLYLINE_WCS_VERTEX_FLAGS bit (3D polyline, 3D polygon
            # mesh, polyface mesh) never reads 210 at all, whatever it says,
            # so this generic pass must not attach an informational `normal`
            # or flip its bulges for one; _parse_polyline already enforces
            # the same rule for the transform itself.
            is_3d_polyline = kind == "POLYLINE" and bool(_int(groups.get(70, "0")) & POLYLINE_WCS_VERTEX_FLAGS)
            normal = list(_group_point(groups, 210, (0, 0, 1)))
            if not is_3d_polyline and any(abs(a - b) > 1e-6 for a, b in zip(normal, (0, 0, 1))):
                entity["normal"] = normal
            bulges = []
            if kind == "LWPOLYLINE":
                for code, value in record:
                    if code == 10:
                        bulges.append(0.0)
                    elif code == 42 and bulges:
                        bulges[-1] = float(value)
                if normal[2] < 0:
                    # The arbitrary-axis algorithm reflects XY for a negative
                    # normal z, reversing bulge sweep (the same rule
                    # da/intake_parse.py's BM sign fix applies).
                    bulges = [-b for b in bulges]
            elif kind == "POLYLINE":
                # VERTEX coordinates are not copied into record; keep classic bulges unchanged.
                bulges = [float(v) for c, v in record if c == 42]
                if not is_3d_polyline and normal[2] < 0:
                    bulges = [-b for b in bulges]
            if any(bulges):
                entity["bulges"] = bulges
            if kind in ("LWPOLYLINE", "POLYLINE") and any(float(v) != 0 for c, v in record if c in (40, 41, 43)):
                entity["width"] = True
            if handle.upper() in associated or dimension_dependency(record):
                entity["dimensionRef"] = True
    if parse_errors:
        out["parseErrors"] = parse_errors
    from drawing_dependency_report import from_pairs
    out["dependency_report"] = from_pairs(pairs, literal_text=literal_text)
    if include_measurement_evidence:
        from dxf_spatial_clips import attach_clips
        from authored_dynamic_visibility import attach_visibility
        from authored_panel_regions import attach_footprints
        from authored_viewport_panels import attach_viewports
        attach_viewports(pairs, out)
        attach_clips(pairs, out)
        attach_footprints(pairs, out)
        attach_visibility(pairs, out)
    if include_paper_entity_locations:
        if paper_locations:
            out["paper_entity_locations"] = list(paper_locations.values())
    if b"LEAF" in raw:
        # Surrogate escapes distinguish invalid bytes from a literal U+FFFD.
        leaf_literals = {}
        leaf_pairs = _group_pairs(raw.decode("utf-8-sig", errors="surrogateescape"),
                                  leaf_literals=leaf_literals)
        out.update(_leaf_intake_fields(leaf_pairs, leaf_literals))
    if faces3d:
        _fit_faces3d_to_intake_budget(out, faces3d, faces3d_row_bytes, faces3d_truncated)
    return out


def _fit_faces3d_to_intake_budget(out, faces3d, row_bytes, truncated):
    """Keep the file-order prefix of faces3d whose estimated size fits the whole intake under
    INTAKE_MAX_BYTES. One json.dumps of the rest of the intake; per-face sizes are the upper
    estimates already computed during the ENTITIES pass. Dropped faces join faces3d_truncated."""
    rest = {key: value for key, value in out.items() if key not in ("faces3d", "faces3d_truncated")}
    base = len(json.dumps(rest, separators=(",", ":"), default=str))
    room = INTAKE_MAX_BYTES - base - _FACES3D_KEYS_RESERVE - 2  # 2: the faces3d [] brackets
    keep = 0
    for size in row_bytes:
        if size > room:
            break
        room -= size
        keep += 1
    if keep == len(faces3d):
        return
    truncated += len(faces3d) - keep
    if keep:
        out["faces3d"] = faces3d[:keep]
    else:
        out.pop("faces3d", None)
    out["faces3d_truncated"] = truncated


def _face_float(value: str) -> Optional[float]:
    """Strict 3DFACE corner parse: None (face invalid) instead of _float's 0.0 fallback."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _leaf_string(value):
    if _INVALID_UTF8.search(value):
        raise UnicodeError("invalid UTF-8 in LEAF record")
    return value[:_MAX_LEAF_STRING_CHARS]


def _leaf_record_end(pairs, start):
    end = start + 1
    while end < len(pairs) and pairs[end][0] != 0:
        end += 1
    return end


def _leaf_entity(pairs, literals, start, end):
    regapps = {}
    current = None
    for index in range(start + 1, end):
        code, value = pairs[index]
        if code == 1001:
            name = literals.get(index, value)
            current = regapps.setdefault(_leaf_string(name), []) if name.startswith("LEAF") else None
        elif current is not None and code in _LEAF_XDATA_CODES:
            literal = literals.get(index, value)
            if code not in _LEAF_XDATA_STRINGS:
                literal = literal.strip()
            current.append([code, _leaf_string(literal)])
    if not regapps:
        return None

    def first(code, begin, stop, default, strip=True):
        for index in range(begin, stop):
            if pairs[index][0] == code:
                value = literals.get(index, pairs[index][1])
                return _leaf_string(value.strip() if strip else value)
        return default

    kind = _leaf_string(literals.get(start, pairs[start][1]).strip())
    handle = first(5, start + 1, end, "")
    attribs = {}
    if kind == "INSERT":
        child = end
        while child < len(pairs) and pairs[child] == (0, "ATTRIB"):
            child_end = _leaf_record_end(pairs, child)
            owner = first(330, child + 1, child_end, "")
            if owner and owner.upper() != handle.upper():
                break
            tag = first(2, child + 1, child_end, "")
            if tag:
                attribs[tag] = first(1, child + 1, child_end, "", strip=False)
            child = child_end
    # Keep the exact layer spelling already resolved by _group_pairs.
    for index in range(start + 1, end):
        if pairs[index][0] == 8:
            _leaf_string(literals.get(index, pairs[index][1]))
            layer = _leaf_string(pairs[index][1])
            break
    else:
        layer = "0"
    return {"handle": handle, "type": kind, "layer": layer, "regapps": regapps,
            "attribs": attribs}


def _leaf_object_names(pairs):
    from authored_dynamic_visibility import _records

    objects = {}
    section = None
    for kind, record in _records(pairs):
        if kind == "SECTION":
            section = record[0][1].upper() if record and record[0][0] == 2 else None
        elif kind == "ENDSEC":
            section = None
        elif section == "OBJECTS":
            handle = next((value.upper() for code, value in record if code == 5), "")
            if handle:
                objects[handle] = (kind.upper(), record)

    names = {}
    for kind, record in objects.values():
        if kind not in ("DICTIONARY", "ACDBDICTIONARYWDFLT"):
            continue
        for (code, name), (ref_code, ref) in zip(record, record[1:]):
            if code != 3 or ref_code not in (350, 360):
                continue
            ref = ref.upper()
            if name == "LEAF-PROPERTIES":
                names.setdefault(ref, []).append(name)
            elif name == "LEAF-PANELGROUP":
                names.setdefault(ref, []).append(f"{name}:{ref}")
    return names


def _leaf_xrecord_chunks(pairs, literals, start, end):
    data = []
    for index in range(start + 1, end):
        code, value = pairs[index]
        if code in _LEAF_CHUNK_CODES:
            data.append((code, _leaf_string(literals.get(index, value))))
    # A group 90 before a run of that many text chunks is Branch's length
    # prefix. Other group 90 payloads are retained as ordered strings.
    chunks = []
    next_count = len(data)
    for index in range(len(data) - 1, -1, -1):
        code, value = data[index]
        run_length = next_count - index - 1
        if code != 90 or not run_length or value.strip().lstrip("0") != str(run_length):
            chunks.append(value)
        if code == 90:
            next_count = index
    return chunks[::-1]


def _leaf_intake_fields(pairs, literals):
    entities = []
    chunks_by_name = {}
    names = _leaf_object_names(pairs)
    seen_xrecords = set()
    count = dropped = 0
    # Match the default JSON encoding used for the persisted intake. Charge
    # each accepted item and its separator before retaining it.
    size = len(json.dumps({"version": 1, "entities": [], "objects": {}}))
    too_large = False
    section = None
    i = 0
    while i < len(pairs):
        code, kind = pairs[i]
        if code != 0:
            i += 1
            continue
        end = _leaf_record_end(pairs, i)
        try:
            if kind == "SECTION":
                section = pairs[i + 1][1].upper() if i + 1 < end and pairs[i + 1][0] == 2 else None
            elif kind == "ENDSEC":
                section = None
            elif section in ("ENTITIES", "BLOCKS"):
                entity = _leaf_entity(pairs, literals, i, end)
                if entity is not None:
                    count += 1
                    if not too_large:
                        size += len(json.dumps(entity)) + (2 if entities else 0)
                        too_large = count > MAX_LEAF_RECORD_ENTITIES or size > MAX_LEAF_RECORD_BYTES
                        if not too_large:
                            entities.append(entity)
            elif section == "OBJECTS" and kind == "XRECORD" and names:
                ref_index = next((j for j in range(i + 1, end) if pairs[j][0] == 5), None)
                ref = pairs[ref_index][1].upper() if ref_index is not None else ""
                if ref in names and ref not in seen_xrecords:
                    seen_xrecords.add(ref)
                    _leaf_string(literals.get(ref_index, ref))
                    chunks = _leaf_xrecord_chunks(pairs, literals, i, end)
                    for name in names[ref]:
                        name = _leaf_string(name)
                        if name not in chunks_by_name and not too_large:
                            size += len(json.dumps({name: chunks})) - 2 + (2 if chunks_by_name else 0)
                            too_large = size > MAX_LEAF_RECORD_BYTES
                            if not too_large:
                                chunks_by_name[name] = chunks
        except UnicodeError:
            dropped += 1
        i = end

    fields = {}
    if too_large:
        fields.update(leaf_records_error="too_large", count=count)
    elif entities or chunks_by_name:
        fields["leaf_records"] = {
            "version": 1,
            "entities": sorted(entities, key=lambda entity: entity["handle"]),
            "objects": dict(sorted(chunks_by_name.items())),
        }
    if dropped:
        fields["leaf_records_dropped"] = dropped
    return fields


def _mleader_block_content(context, top, matrix, callout_blocks):
    if context.get(290) != "0" or context.get(296) != "1" or 177 in top:
        raise ValueError("unsupported block callout content")
    name = callout_blocks[context[341].upper()]
    if callout_blocks[top[344].upper()] != name:
        raise ValueError("conflicting block callout references")
    connection = _mleader_number(top.get(176, "0"), integer=True)
    if connection not in (0, 1) or not any(context[14]) or len(matrix) not in (0, 16):
        raise ValueError("invalid block callout transform")
    integers = {"color": context[93], "color_override": top.get(93, context[93]),
                "override_flags": top.get(90, "0")}
    integers = {key: _mleader_number(value, integer=True) for key, value in integers.items()}
    if any(not -(2**31) <= value < 2**31 for value in integers.values()):
        raise ValueError("invalid block callout integer")
    return {
        "name": name, "connection": connection, **integers,
        "extrusion": context[14], "insert": context[15], "scale": context[16],
        "rotation": _mleader_number(context[46]),
        "scale_override": [_mleader_number(top.get(code, "1")) for code in (10, 20, 30)],
        "rotation_override": _mleader_number(top.get(43, "0")),
        "matrix": matrix,
    }


def _parse_mleader(record, styles, textstyles, callout_blocks):
    """Walk the nested contexts before resolving the top-level style handles."""
    state = 0
    closed = False
    roots, arrow_tips, matrix = [], [], []
    context, top = {}, {}
    is_block = False
    has_breaks = False
    has_subgrid_tip = False
    try:
        for i, (code, value) in enumerate(record):
            if (code, value) == (300, "CONTEXT_DATA{"):
                state = 1
            elif state == 1 and (code, value) == (302, "LEADER{"):
                state = 2
                leader, lines = {}, []
            elif state == 2 and (code, value) == (304, "LEADER_LINE{"):
                state = 3
                vertices = []
            elif state == 3 and (code, value) == (305, "}"):
                if not vertices:
                    return None
                lines.append(vertices)
                state = 2
            elif state == 2 and (code, value) == (303, "}"):
                if not lines:
                    return None
                roots.append({
                    "landing": leader[10], "dogleg_dir": leader[11],
                    "dogleg": (_mleader_number(leader[40]) if is_block
                               else round(_mleader_number(leader[40]), 5)),
                    "has_landing": leader.get(290, "1"),
                    "has_dogleg": leader.get(291, "1"),
                    "attachment_direction": leader.get(271, "0"),
                    "lines": lines,
                })
                state = 1
            elif state == 1 and (code, value) == (301, "}"):
                state, closed = 0, True
            elif state:
                if state == 1 and (code, value) == (296, "1"):
                    is_block = True
                if state == 1 and is_block and code == 47:
                    if len(matrix) == 16:
                        return None
                    matrix.append(_mleader_number(value))
                    continue
                if state == 1 and code == 10:
                    context[10] = record[i:i + 3]
                    continue
                point_code = ((state == 1 and (code == 12 or (is_block and code in (14, 15, 16)))) or
                              (state == 2 and code in (10, 11)) or
                              (state == 3 and code == 10))
                if point_code:
                    point = record[i:i + 3]
                    if [c for c, _ in point] != [code, code + 10, code + 20]:
                        return None
                    coordinates = [_mleader_number(v) for _, v in point]
                    value = coordinates if is_block else [round(v, 3) for v in coordinates]
                    if state == 3 and not is_block and not vertices:
                        arrow_tips.append(coordinates)
                        has_subgrid_tip |= coordinates != value
                if state == 1:
                    context[code] = value
                elif state == 2:
                    leader[code] = value
                    has_breaks |= code in (12, 13)
                elif code == 10:
                    vertices.append(value)
                elif code in (11, 12, 90):
                    has_breaks = True
            elif closed:
                top.setdefault(code, value)
        if not closed or state or not roots:
            return None
        content_type = _mleader_number(top.get(172, "0"), integer=True)
        if (is_block and content_type != 1
                or not is_block and (content_type != 2 or 304 not in context)):
            return None
        style = styles.get(top.get(340, "").upper())
        if style is None:
            return None
        groups = dict(record)
        handle = groups.get(5, "")
        if not re.fullmatch(r"[0-9A-Fa-f]+", handle):
            return None
        first = roots[0]
        result = {"handle": handle, "layer": groups.get(8, "0") or "0",
                  "style": style["name"],
                  "height": round(_mleader_number(context[41]), 5),
                  "arrow": round(_mleader_number(context[140]), 5),
                  "dogleg": first["dogleg"],
                  "pts": first["lines"][0] + [first["landing"]],
                  "landing": first["landing"], "dogleg_dir": first["dogleg_dir"]}
        if is_block:
            result["block_content"] = _mleader_block_content(context, top, matrix, callout_blocks)
        else:
            result.update(textstyle=textstyles.get(top.get(343, "").upper(), ""),
                          attachment=_mleader_number(context[171], integer=True),
                          textpt=context[12], text=context[304])
        if has_subgrid_tip:
            result["arrow_tips"] = arrow_tips
        if is_block or len(roots) > 1 or len(first["lines"]) > 1:
            point_count = len(roots) + sum(len(line) for root in roots for line in root["lines"])
            if has_breaks or point_count > MAX_POINTS_PER_ENTITY:
                return None
            base = context[10]
            if [code for code, _ in base] != [10, 20, 30]:
                return None
            if _mleader_number(top.get(271, "0"), integer=True) != 0:
                return None
            for root in roots:
                for field, allowed in (("has_landing", (0, 1)), ("has_dogleg", (0, 1)),
                                       ("attachment_direction", (0,))):
                    flag = _mleader_number(root[field], integer=True)
                    if flag not in allowed:
                        return None
                    root[field] = flag
            result["leader_geometry"] = {
                "base": [_mleader_number(value) if is_block else round(_mleader_number(value), 3)
                         for _, value in base],
                "roots": roots,
            }
        return result
    except DxfParseError:
        raise
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def _display_number(value, integer=False):
    try:
        result = int(value) if integer else float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _display_string(value):
    return isinstance(value, str) and len(value) <= 255 and not _CONTROL_RE.search(value)


def _legacy_leader(record, groups):
    """Literal WCS vertices only. No annotation, dimstyle or spline evaluation."""
    points = []
    point = None
    for code, value in record:
        if code == 10:
            if point is not None:
                if point[1] is None:
                    return None
                points.append(point)
            if len(points) >= MAX_POINTS_PER_ENTITY:
                return None
            point = [None, None, 0.0]
        if code in (10, 20, 30):
            number = _display_number(value)
            if point is None or number is None:
                return None
            point[(code - 10) // 10] = number
    if point is not None and point[1] is not None:
        points.append(point)
    else:
        return None
    count = _display_number(groups.get(76), integer=True)
    path_type = _display_number(groups.get(72, "0"), integer=True)
    arrow = _display_number(groups.get(71, "1"), integer=True)
    if (len(points) < 2 or (76 in groups and count != len(points))
            or path_type not in (0, 1) or arrow not in (0, 1)):
        return None
    row = {"pts": points, "arrow": bool(arrow), "display_only": True,
           "path_type": "spline_control_polygon" if path_type else "straight",
           "approximate": bool(path_type)}
    for code, key in ((3, "dimstyle"), (340, "annotation_handle")):
        if groups.get(code) and _display_string(groups[code]):
            row[key] = groups[code]
    return row


class _DisplayIntake:
    """Bounded sidecars. Never extend the writer's entity/property contracts.

    Block locators are zero based: source_child_index is the source ordinal;
    child_index, extra_child_index and nested_insert_index address stored lists.
    Raw layer 0 and ByBlock values are intentionally unresolved for instances.
    """

    kinds = frozenset({"LINE", "LWPOLYLINE", "POLYLINE", "POINT", "CIRCLE", "ARC",
                       "INSERT", "TEXT", "MTEXT", "ATTRIB", "ATTDEF", "HATCH",
                       "DIMENSION", "ARC_DIMENSION", "LEADER", "MULTILEADER", "SOLID", "3DFACE",
                       "SPLINE", "ELLIPSE", "ACAD_TABLE"})

    def __init__(self):
        self.properties = {}
        self.handles = {}
        self.leaders = []
        self.bytes = 0
        self.skipped = 0
        self.leaders_skipped = 0

    def add(self, record, kind, context):
        if kind not in self.kinds:
            return
        # Keep existing drawings small. Plain model geometry already has
        # writable appearance properties. Only code 48 needs an extra field.
        if ("block" not in context and kind in ("LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "INSERT")
                and not any(code == 48 for code, _ in record)):
            return
        if len(self.properties) + len(self.leaders) >= 50000 or self.bytes >= 4 * 1024 * 1024:
            self.skipped += 1
            return
        # Embedded MTEXT and application data may reuse ordinary entity codes.
        groups = {}
        primary = []
        brace_depth = 0
        for code, value in record:
            if code == 101 or code >= 1000 or (code == 100 and value == "AcDbXrecord"):
                break
            if code == 102:
                if value.startswith("{"):
                    brace_depth += 1
                elif value == "}":
                    brace_depth = max(0, brace_depth - 1)
                continue
            if not brace_depth:
                groups.setdefault(code, value)
                primary.append((code, value))
        handle = groups.get(5, "")
        layer = groups.get(8, "0") or "0"
        if not all(_display_string(v) for v in (handle, layer, context.get("block", ""))):
            self.skipped += 1
            return
        row = {"kind": kind, "layer": layer, **context}
        layout = groups.get(410, "")
        if groups.get(67) == "1" or (layout and layout.casefold() != "model"):
            row["space"] = "paper"
            if layout and _display_string(layout):
                row["layout"] = layout
        # Defaults are display semantics only; omitted writer properties stay omitted.
        row.update(aci=256, rgb=None, linetype="ByLayer", lineweight=-1)
        aci = _display_number(groups.get(62), integer=True)
        if aci is not None and 0 <= abs(aci) <= 256:
            row["aci"] = abs(aci)
        rgb = _display_number(groups.get(420), integer=True)
        if rgb is not None and 0 <= rgb <= 0xFFFFFF:
            row["rgb"] = [(rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255]
        if groups.get(6) and _display_string(groups[6]):
            row["linetype"] = groups[6]
        weight = _display_number(groups.get(370), integer=True)
        if weight in _LINEWEIGHTS:
            row["lineweight"] = weight
        scale = _display_number(groups.get(48))
        if scale is not None and scale > 0:
            row["ltscale"] = scale
        if kind in ("TEXT", "ATTRIB", "ATTDEF"):
            vertical_code = 73 if kind == "TEXT" else 74
            for code, key, allowed in ((72, "halign", range(6)), (vertical_code, "valign", range(4))):
                value = _display_number(groups.get(code), integer=True)
                if value in allowed:
                    row[key] = value
            for code, key in ((41, "width_factor"), (51, "oblique")):
                value = _display_number(groups.get(code))
                if value is not None and (code != 41 or value > 0):
                    row[key] = value
            # Keep both OCS anchors for aligned/fit text, independent of text.pt.
            for code, key in ((10, "insertion_point"), (11, "alignment_point")):
                if code in groups and code + 10 in groups:
                    point = [_display_number(groups.get(code + offset, "0")) for offset in (0, 10, 20)]
                    if None not in point:
                        row[key] = point
            normal = [_display_number(groups.get(code, default))
                      for code, default in ((210, "0"), (220, "0"), (230, "1"))]
            if None not in normal and any(normal):
                row["normal"] = normal
        leader = None
        if kind == "LEADER":
            leader = _legacy_leader(primary, groups) if len(self.leaders) < 5000 else None
            if leader is None:
                self.leaders_skipped += 1
            else:
                leader.update(handle=handle, layer=layer, **context)
                for key in ("space", "layout"):
                    if key in row:
                        leader[key] = row[key]
        size = len(json.dumps([handle, row, leader], ensure_ascii=True, separators=(",", ":")))
        if self.bytes + size > 4 * 1024 * 1024:
            self.skipped += 1
            return
        self.bytes += size
        if handle:
            # Ambiguous identities must not silently adopt the last entity's style.
            prior = self.handles.setdefault(handle.casefold(), handle)
            if prior in self.properties:
                self.properties[prior] = None
                self.skipped += 1
            else:
                self.properties[handle] = row
        if leader is not None:
            self.leaders.append(leader)

    def attach(self, out, blocks):
        def retained(row):
            return row is not None and ("block" not in row or row["block"] in blocks)
        properties = {handle: row for handle, row in self.properties.items() if retained(row)}
        leaders = [row for row in self.leaders if retained(row)]
        if properties:
            out["display_properties"] = properties
        if leaders:
            out["leaders"] = leaders
            seen_layers = set(out["layers"])
            for row in leaders:
                if row["layer"] not in seen_layers:
                    out["layers"].append(row["layer"])
                    seen_layers.add(row["layer"])
        if self.skipped:
            out["display_properties_skipped"] = self.skipped
        if self.leaders_skipped:
            out["leaders_skipped"] = self.leaders_skipped


def _entity_properties(aci, linetype, lineweight, truecolor,
                       dropped: Optional[List[int]] = None) -> Optional[Dict[str, Any]]:
    """The EP shape (da/intake_parse.py's `properties[handle]`) built from raw
    DXF group values 62/6/370/420: absent means ByLayer/BYLAYER, exactly as
    entget reports it and exactly what the mutation plan's setters compare
    against (server/routers/drawings.py's uploaded-DXF preflight). None (not
    a defaulted dict) when the entity carries none of the four groups, so an
    untouched entity round-trips with no `properties` entry at all: a dense
    default here would make every entity, not just a styled one, appear in
    `properties`, and break the byte-for-byte intake round trip that already
    pins an entity with no style groups to carry no `properties` key.

    w4g-7b-03s-d D1: the writer (server/intake_dxf.py) refuses an aci outside
    0..256, a lineweight outside its enumeration, or an oversized/control-
    character linetype name, so a value this reader stored unnormalized would
    make the version's OWN later `intake_to_dxf` (write_loop.read_dxf's synth
    leg) fail every time. A negative 62 is AutoCAD's "layer off" flag on that
    colour, so its magnitude is the ACI (a -7 reads as aci 7); a 62 or 370
    the writer would still refuse is DROPPED (the field reads as absent/
    default) and counted in `dropped`, never stored as something the writer
    cannot round-trip."""
    if aci is None and linetype is None and lineweight is None and truecolor is None:
        return None
    rgb = None
    if truecolor is not None:
        packed = _int(truecolor) & 0xFFFFFF
        rgb = [(packed >> 16) & 0xFF, (packed >> 8) & 0xFF, packed & 0xFF]
    aci_value = 256
    if aci is not None:
        magnitude = abs(_int(aci))
        if 0 <= magnitude <= 256:
            aci_value = magnitude
        elif dropped is not None:
            dropped[0] += 1
    linetype_value = "ByLayer"
    if linetype is not None:
        if (isinstance(linetype, str) and linetype and len(linetype) <= 255
                and not _CONTROL_RE.search(linetype)):
            linetype_value = linetype
        elif dropped is not None:
            dropped[0] += 1
    lineweight_value = -1
    if lineweight is not None:
        raw_weight = _int(lineweight)
        if raw_weight in _LINEWEIGHTS:
            lineweight_value = raw_weight
        elif dropped is not None:
            dropped[0] += 1
    return {
        "aci": aci_value,
        "rgb": rgb,
        "linetype": linetype_value,
        "lineweight": lineweight_value,
    }


def _entity_groups(pairs, i):
    start = i
    while i < len(pairs) and pairs[i][0] != 0:
        i += 1
    return dict(pairs[start:i]), i


def _group_point(groups, code=10, default=(0.0, 0.0, 0.0)):
    return [_float(groups.get(code + j * 10, str(v))) for j, v in enumerate(default)]



def _insert_array_count(raw):
    try:
        count = int(raw)
    except (ValueError, TypeError):
        return 0  # Preserve invalid input for the count tool's multiplicity refusal.
    return count or 1  # Native individual INSERT records use zero default counts.


def _parse_insert(pairs, i, dropped=None, include_measurement_evidence=False):
    groups, i = _entity_groups(pairs, i)
    normal = _group_point(groups, 210, (0.0, 0.0, 1.0))
    point = _ocs_to_wcs(_group_point(groups), normal)
    array = {}
    if any(code in groups for code in (70, 71, 44, 45)):
        array = {"columns": _insert_array_count(groups.get(70, "1")), "rows": _insert_array_count(groups.get(71, "1")),
                 "column_spacing": _float(groups.get(44, "0")),
                 "row_spacing": _float(groups.get(45, "0"))}
    rotation = math.radians(_float(groups.get(50, "0")))
    if include_measurement_evidence:
        try:
            valid = all(math.isfinite(float(groups[code]))
                        for code in (10, 20, 30, 41, 42, 43, 50, 210, 220, 230) if code in groups)
        except ValueError:
            valid = False
        if not valid:
            array["measurement_placement_invalid"] = True
        source = dict(x=point[0], y=point[1], z=point[2], rot=rotation, nrm=normal)
        if point != [round(v, 3) for v in point] or rotation != round(rotation, 6) or normal != [round(v, 6) for v in normal]:
            array["measurement_placement"] = source
    # Match the IN parser's existing x/y/z and nrm keys, including WCS position.
    return {"name": groups.get(2, ""), "layer": groups.get(8, "0") or "0",
            "x": round(point[0], 3), "y": round(point[1], 3), "z": round(point[2], 3),
            "rot": round(rotation, 6),
            "nrm": [round(v, 6) for v in normal],
            "scale": [_float(groups.get(code, "1")) for code in (41, 42, 43)],
            "handle": groups.get(5, ""),
            **({"invisible": True} if groups.get(60) == "1" else {}),
            **({"_has_attribs": True} if groups.get(66) == "1" else {}),
            **array,
            "_properties": _entity_properties(
                groups.get(62), groups.get(6), groups.get(370), groups.get(420), dropped)}, i


def _parse_hatch(record: List[Tuple[int, str]]) -> Optional[Dict[str, Any]]:
    """Extract polyline-boundary loops from a modelspace HATCH entity (S3)."""
    layer = "0"
    handle = ""
    loops: List[List[List[float]]] = []
    idx = 0
    n = len(record)
    while idx < n:
        code, value = record[idx]
        if code == 8:
            layer = value or "0"
            idx += 1
        elif code == 5:
            handle = value
            idx += 1
        elif code == 92:
            path_flags = _int(value)
            idx += 1
            if path_flags & 2:
                # Polyline boundary loop: read vertex count (93) and (10, 20) pairs.
                vcount = 0
                pts: List[List[float]] = []
                cur_x: Optional[float] = None
                while idx < n:
                    c2, v2 = record[idx]
                    if c2 in (92, 97, 75, 76, 98):
                        break
                    if c2 == 93:
                        vcount = _int(v2)
                    elif c2 == 10:
                        cur_x = _float(v2)
                    elif c2 == 20 and cur_x is not None:
                        y = _float(v2)
                        if math.isfinite(cur_x) and math.isfinite(y):
                            pts.append([round(cur_x, 3), round(y, 3)])
                        cur_x = None
                        if vcount > 0 and len(pts) >= vcount:
                            idx += 1
                            break
                    idx += 1
                if len(pts) >= 3:
                    loops.append(pts)
            else:
                # Skip non-polyline boundary loop until next loop (92) or post-loop codes.
                while idx < n and record[idx][0] not in (92, 75, 76, 98):
                    idx += 1
        else:
            idx += 1
    if not loops:
        return None
    return {"handle": handle, "layer": layer, "loops": loops}


def _parse_insert_attribs(pairs, i, max_attribs=64, *, display=None, context=None):
    """Consume ATTRIB entities following an INSERT (66=1) up to SEQEND."""
    attribs: List[Dict[str, Any]] = []
    n = len(pairs)
    while i < n:
        code, value = pairs[i]
        if code == 0 and value == "ATTRIB":
            start = i + 1
            entity, i = _parse_text(pairs, start, "ATTRIB")
            if len(attribs) < max_attribs and (entity.get("text") or entity.get("tag")):
                if display is not None:
                    display.add(pairs[start:i], "ATTRIB", context or {})
                attribs.append(entity)
            continue
        if code == 0 and value == "SEQEND":
            _, i = _entity_groups(pairs, i + 1)
            break
        break
    return attribs, i


class _DroppedBlockGeometry(ValueError):
    """An invalid geometric primitive the legacy DXF parser already discarded."""


def _block_polyline_edges(pairs, groups):
    thickness = float(groups.get(39, "0"))
    if not math.isfinite(thickness):
        raise ValueError("LWPOLYLINE thickness must be finite")
    bulges = []
    bulge_seen = False
    for code, value in pairs:
        if code == 10:
            bulges.append(0.0)
            bulge_seen = False
        elif code == 42:
            bulge = float(value)
            if not bulges or bulge_seen or not math.isfinite(bulge):
                raise ValueError("LWPOLYLINE needs one finite bulge per vertex at most")
            bulges[-1] = bulge
            bulge_seen = True
    return thickness, bulges


def _parse_block_child(pairs, i, kind):
    groups, end = _entity_groups(pairs, i)
    child = {"kind": kind, "layer": groups.get(8, "0") or "0"}
    properties = _entity_properties(groups.get(62), groups.get(6), groups.get(370), groups.get(420))
    if properties is not None:
        child["properties"] = properties
    if kind == "LWPOLYLINE":
        thickness, bulges = _block_polyline_edges(pairs[i:end], groups)
    if kind in ("POINT", "LINE", "LWPOLYLINE", "CIRCLE", "ARC"):
        # These children must not inherit the legacy top-level parsers'
        # substitution of zero for unreadable coordinates.
        for code, value in pairs[i:end]:
            if code in (10, 20, 30, 11, 21, 31, 38, 40, 50, 51, 210, 220, 230):
                try:
                    numeric = float(value)
                except ValueError as exc:
                    raise _DroppedBlockGeometry(str(exc)) from exc
                if not math.isfinite(numeric):
                    raise _DroppedBlockGeometry("malformed block geometry")
    if kind == "POINT":
        if not all(code in groups for code in (10, 20)):
            raise _DroppedBlockGeometry("POINT needs a complete position")
        child["pt"] = [round(v, 3) for v in _group_point(groups)]
    elif kind == "LINE":
        if not all(code in groups for code in (10, 20, 11, 21)):
            raise _DroppedBlockGeometry("LINE needs two points")
        entity, end = _parse_line(pairs, i)
        child["pts"] = [[round(v, 3) for v in p] for p in entity["pts"]]
    elif kind == "LWPOLYLINE":
        entity, end = _parse_lwpolyline(pairs, i, wcs=False)
        if (len(entity["pts"]) < 2 or
                sum(code == 10 for code, _ in pairs[i:end]) !=
                sum(code == 20 for code, _ in pairs[i:end])):
            raise _DroppedBlockGeometry("LWPOLYLINE needs at least two complete points")
        child.update(closed=entity["closed"],
                     nrm=[round(v, 6) for v in _group_point(groups, 210, (0, 0, 1))],
                     elev=round(_float(groups.get(38, "0")), 3),
                     pts=[[round(v, 3) for v in p[:2]] for p in entity["pts"]])
        if thickness:
            child["thickness"] = thickness
        if any(bulges):
            child["bulges"] = bulges
    elif kind in ("CIRCLE", "ARC"):
        entity, end = _parse_circle_or_arc(pairs, i, kind)
        if entity is None or round(entity["r"], 3) <= 0:
            raise _DroppedBlockGeometry(f"{kind} radius must be positive")
        # BKE centres are block-local OCS points; the normal is the child's
        # own 210/220/230 (default +z), matching the top-level CI/AR shape.
        child.update(c=[round(v, 3) for v in _group_point(groups)], r=round(entity["r"], 3),
                     nrm=[round(v, 6) for v in _group_point(groups, 210, (0, 0, 1))])
        if kind == "ARC":
            child.update(start_deg=round(entity["start_deg"], 6),
                         end_deg=round(entity["end_deg"], 6))
    elif kind == "TEXT":
        entity, end = _parse_text(pairs, i, kind)
        value = entity["text"].replace("|", " ")
        child.update(pt=[round(v, 3) for v in _group_point(groups)],
                     height=round(_float(groups.get(40, "0")), 3),
                     rot=round(_float(groups.get(50, "0")), 6),
                     text=" ".join(value.split())[:_TEXT_MAX_CHARS])
        if "style" in entity:
            child["style"] = entity["style"]
    else:
        child = {"kind": "OTHER", "type": kind, "layer": ""}
        if kind == "POLYLINE":
            entity, parsed_end = _parse_polyline(pairs, i)
            flags = _int(groups.get(70, "0"))
            if flags & 8 and not flags & ~(1 | 8 | 128):
                outline = _block_3d_outline(pairs, end, parsed_end, entity)
                if outline is not None:
                    child["outline"] = outline
            end = parsed_end
    if "nrm" in child and not any(child["nrm"]):
        raise ValueError("block child normal must not be the zero vector")
    return child, end


def _block_3d_outline(pairs, start, end, entity):
    # The top-level parser is permissive. A block outline must contain
    # ordinary 3D vertices with complete finite coordinates and a SEQEND.
    vertex_count = 0
    while start < end and pairs[start] == (0, "VERTEX"):
        vertex, start = _entity_groups(pairs, start + 1)
        if _int(vertex.get(70, "32")) != 32:
            return None
        if any(axis not in vertex or not math.isfinite(float(vertex[axis])) for axis in (10, 20, 30)):
            return None
        vertex_count += 1
    if start >= end or pairs[start] != (0, "SEQEND") or vertex_count < 2:
        return None
    return {"layer": entity["layer"], "closed": entity["closed"], "pts": entity["pts"]}


def _explicit_elevation(pairs, end, kind, groups):
    def finite(raw):
        try:
            return math.isfinite(float(raw))
        except (TypeError, ValueError, OverflowError):
            return False

    if kind == "LINE":
        return finite(groups.get(30)) and finite(groups.get(31))
    if kind == "LWPOLYLINE":
        return finite(groups.get(38))
    flags = _int(groups.get(70, 0))
    if flags & (16 | 64):
        return False
    if not flags & 8:
        return finite(groups.get(30))
    count = 0
    while end < len(pairs) and pairs[end] == (0, "VERTEX"):
        vertex, end = _entity_groups(pairs, end + 1)
        if not finite(vertex.get(30)):
            return False
        count += 1
    return count >= 2


def _ellipse_measurement_path(record):
    groups = dict(record)
    path = {"kind": "ELLIPSE", "layer": groups.get(8) or "0", "handle": groups.get(5)}
    try:
        # The major semi-axis is a WCS displacement, including for an oblique
        # plane. The center cancels from the arc-length integral.
        if 10 in groups and 20 in groups:
            path["c"] = [float(groups[10]), float(groups[20]), float(groups.get(30, 0))]
        path["major"] = [float(groups[11]), float(groups[21]), float(groups.get(31, 0))]
        path["ratio"] = float(groups[40])
        path["start_param"] = float(groups.get(41, 0))
        path["end_param"] = float(groups.get(42, math.tau))
        path["nrm"] = ([float(groups.get(k, 0)) for k in (210, 220, 230)]
                       if any(k in groups for k in (210, 220, 230)) else [0, 0, 1])
        if not all(math.isfinite(v) for v in (*path["major"], *path["nrm"], path["ratio"],
                                               path["start_param"], path["end_param"])):
            raise ValueError("Non-finite ellipse geometry")
    except (KeyError, ValueError, OverflowError):
        return {"kind": "ELLIPSE", "layer": path["layer"], "handle": path["handle"],
                "measurement_error": "Invalid ELLIPSE measurement."}
    return path


def _spline_within_bounds(degree: int, n_ctrl: int, n_knots: int) -> bool:
    return (1 <= degree <= MAX_SPLINE_DEGREE and n_ctrl <= MAX_POINTS_PER_ENTITY
            and n_knots <= MAX_SPLINE_KNOTS)


def _spline_measurement_path(record):
    groups = dict(record)
    path = {"kind": "SPLINE", "layer": groups.get(8) or "0", "handle": groups.get(5)}
    # Preserve bad evidence on its own path so unrelated layers and unused
    # block definitions do not prevent a valid beam takeoff.
    try:
        flags = int(groups.get(70, 0))
        path["closed"] = bool(flags & 3)
        if flags & 2:
            path["periodic"] = True
        # SPLINE control points are Cartesian. The optional planar normal is
        # metadata, unlike an INSERT extrusion that changes the placement basis.
        if any(code in groups for code in (210, 220, 230)):
            normal = [float(groups.get(code, 0)) for code in (210, 220, 230)]
            if not all(map(math.isfinite, normal)) or not any(normal):
                raise ValueError("Degenerate spline plane normal.")
        for code, field in ((71, "degree"), (72, "knot count"), (73, "control point count")):
            if len({int(v) for c,v in record if c == code}) > 1:
                raise ValueError("Conflicting spline " + field + " declarations.")
        degree = int(groups.get(71, 0))
        knots = [float(v) for c, v in record if c == 40]
        weights = [float(v) for c, v in record if c == 41]
        points = []
        for code, value in record:
            if code == 10:
                points.append([float(value)])
            elif code in (20, 30):
                if not points or len(points[-1]) != code // 10 - 1:
                    raise ValueError("Invalid spline control point coordinates.")
                points[-1].append(float(value))
        if (not points and not knots and not weights and 11 in groups
                and int(groups.get(73, 0)) == 0 and int(groups.get(72, 0)) == 0):
            path["spline_error"] = "Fit-point-only SPLINE length is unsupported without a control net."
            return path
        if (not _spline_within_bounds(degree, len(points), len(knots))
                or len(points) <= degree or int(groups.get(73, -1)) != len(points)
                or any(len(p) < 2 or not all(math.isfinite(x) for x in p) for p in points)):
            raise ValueError("Invalid spline degree or control points.")
        if (len(knots) != len(points) + degree + 1 or int(groups.get(72, -1)) != len(knots)
                or not all(math.isfinite(x) for x in knots)
                or any(b < a for a, b in zip(knots, knots[1:]))
                or knots[degree] >= knots[len(points)]
                or any(a == b for a, b in zip(knots, knots[degree+1:]))):
            raise ValueError("Invalid spline knot vector.")
        if weights and (len(weights) != len(points) or not all(map(math.isfinite, weights))):
            raise ValueError("Spline weights must be finite and match the control count.")
        if any(w <= 0 for w in weights):
            path["spline_error"] = "Spline length with nonpositive rational weights is unsupported."
            return path
        if path.get("periodic"):
            # A periodic control net repeats its first degree poles and weights.
            # Its knot sequence must repeat after one active parameter period.
            unique = len(points) - degree
            period = knots[len(points)] - knots[degree]
            if (unique < degree + 1 or points[-degree:] != points[:degree]
                    or (weights and weights[-degree:] != weights[:degree])
                    or any(knots[k-degree] == knots[k] < knots[k+1] and points[k-degree-1] != points[k-degree]
                           for k in range(degree+1, len(points)))
                    or not all(math.isclose(b - a, period, rel_tol=1e-12)
                               for a, b in zip(knots, knots[unique:]))):
                raise ValueError("Inconsistent periodic spline control points, weights or knots.")
        path.update(degree=degree, control_points=[p if len(p) == 3 else [*p, 0.] for p in points],
                    knots=knots, weights=weights or [1.] * len(points))
    except (ValueError, OverflowError) as exc:
        path["spline_error"] = "Invalid SPLINE: " + str(exc)
    return path


def _retain_short_segment_vectors(path, record, kind):
    """Preserve decimal DXF differences when absolute binary coordinates lose resolution."""
    points = path["pts"]
    if not any(max(map(abs, (*a, *b))) > 1e7 * math.dist(a, b)
               for a, b in zip(points, points[1:])):
        return
    groups = dict(record)
    if kind == "LINE":
        vertices = [tuple(groups.get(code + offset, "0") for code in (10, 20, 30))
                    for offset in (0, 1)]
    else:
        xs = [v for c, v in record if c == 10]
        ys = [v for c, v in record if c == 20]
        if len(xs) != len(ys):
            path["measurement_error"] = "Incomplete survey coordinates."
            return
        vertices = [(x, y, "0") for x, y in zip(xs, ys)]
    normal = _group_point(groups, 210, (0, 0, 1))
    deltas = []
    try:
        for a, b in zip(vertices, vertices[1:]):
            vector = [float(Decimal(y) - Decimal(x)) for x, y in zip(a, b)]
            if kind == "LWPOLYLINE" and any(abs(x-y) > 1e-6 for x,y in zip(normal, (0,0,1))):
                vector = _ocs_to_wcs(vector, normal)
            if not all(map(math.isfinite, vector)):
                raise ValueError("Non-finite survey vector.")
            deltas.append(vector)
    except (DecimalException, ValueError, OverflowError):
        path["measurement_error"] = "Invalid survey coordinates."
        return
    path["measurement_vectors"] = deltas


def _block_measurement_path(pairs, start, end, kind):
    if kind == "ELLIPSE":
        return _ellipse_measurement_path(pairs[start:end])
    if kind == "SPLINE":
        return _spline_measurement_path(pairs[start:end])
    if kind == "ARC":
        arc, _ = _parse_circle_or_arc(pairs, start, kind)
        if arc is None:
            raise ValueError("Invalid beam arc radius.")
        arc.pop("_properties", None)
        return {"kind": "ARC", **arc}
    parse = {"LINE": _parse_line, "LWPOLYLINE": _parse_lwpolyline, "POLYLINE": _parse_polyline}[kind]
    path, _ = parse(pairs, start, measure=True) if kind == "POLYLINE" else parse(pairs, start)
    if path and kind in ("LINE", "LWPOLYLINE"):
        _retain_short_segment_vectors(path, pairs[start:end], kind)
    path.pop("_properties", None)
    path.pop("xdata", None)
    # Block beam paths retain their existing measurement schema.
    path.pop("dxfType", None)
    path.pop("flags", None)
    groups, _ = _entity_groups(pairs, start)
    if path.get("measurement_error"):
        return path
    bulges = []
    for code, value in pairs[start:end]:
        if (kind == "LWPOLYLINE" and code == 10) or (kind == "POLYLINE" and (code, value) == (0, "VERTEX")):
            bulges.append(0.0)
        elif code == 42 and bulges:
            bulges[-1] = float(value)
    if any(bulges):
        path["bulges"] = bulges
        path["nrm"] = list(_group_point(groups, 210, (0, 0, 1)))
    return path


def _tessellate_ellipse(record, segments=24):
    """Tessellate a DXF ELLIPSE record into a 2D/3D polyline for block extra_children."""
    path = _ellipse_measurement_path(record)
    if "measurement_error" in path or "c" not in path:
        return None
    cx, cy, cz = path["c"]
    mx, my, mz = path["major"]
    ratio = path["ratio"]
    if not (math.isfinite(ratio) and ratio > 0):
        return None
    nx, ny, nz = path["nrm"]
    nlen = math.sqrt(nx * nx + ny * ny + nz * nz)
    if nlen <= 1e-12:
        nx, ny, nz = 0.0, 0.0, 1.0
    else:
        nx, ny, nz = nx / nlen, ny / nlen, nz / nlen
    # minor axis = ratio * (nrm x major)
    bx = ratio * (ny * mz - nz * my)
    by = ratio * (nz * mx - nx * mz)
    start_p = path["start_param"]
    end_p = path["end_param"]
    if end_p <= start_p:
        end_p += math.tau
    span = end_p - start_p
    full = abs(span - math.tau) < 1e-3
    steps = max(8, min(segments, int(math.ceil(segments * span / math.tau))))
    pts = []
    count = steps if full else steps + 1
    for k in range(count):
        t = start_p + span * (k / steps)
        ct, st = math.cos(t), math.sin(t)
        pts.append([round(cx + mx * ct + bx * st, 3), round(cy + my * ct + by * st, 3)])
    if len(pts) < 2:
        return None
    return {
        "kind": "LWPOLYLINE",
        "layer": path["layer"],
        "closed": full,
        "nrm": [0.0, 0.0, 1.0],
        "elev": round(cz, 3),
        "pts": pts,
    }


def _eval_bspline(control_pts, knots, weights, degree, u):
    """Evaluate a rational/non-rational B-spline at parameter u via Cox-de Boor."""
    n_ctrl = len(control_pts)
    # Find knot span
    if u >= knots[n_ctrl]:
        p = control_pts[-1]
        return [p[0], p[1]]
    if u <= knots[degree]:
        p = control_pts[0]
        return [p[0], p[1]]
    # Basis functions
    basis = [1.0 if (knots[i] <= u < knots[i + 1]) else 0.0 for i in range(n_ctrl + degree)]
    for d in range(1, degree + 1):
        nxt = [0.0] * (n_ctrl + degree - d)
        for i in range(len(nxt)):
            d1 = knots[i + d] - knots[i]
            d2 = knots[i + d + 1] - knots[i + 1]
            t1 = ((u - knots[i]) / d1) * basis[i] if d1 > 1e-12 else 0.0
            t2 = ((knots[i + d + 1] - u) / d2) * basis[i + 1] if d2 > 1e-12 else 0.0
            nxt[i] = t1 + t2
        basis = nxt
    wx = wy = wsum = 0.0
    for i in range(n_ctrl):
        bw = basis[i] * weights[i]
        wx += bw * control_pts[i][0]
        wy += bw * control_pts[i][1]
        wsum += bw
    if wsum <= 1e-12:
        p = control_pts[0]
        return [p[0], p[1]]
    return [wx / wsum, wy / wsum]


def _tessellate_spline(record, max_segments=24):
    """Tessellate a DXF SPLINE record into a compact polyline for block extra_children."""
    path = _spline_measurement_path(record)
    layer = path.get("layer") or "0"
    if "control_points" in path and "knots" in path:
        ctrl = path["control_points"]
        knots = path["knots"]
        weights = path.get("weights") or [1.0] * len(ctrl)
        degree = path["degree"]
        u0, u1 = knots[degree], knots[len(ctrl)]
        steps = max(8, min(max_segments, len(ctrl) * 2))
        pts = []
        for k in range(steps + 1):
            u = u0 + (u1 - u0) * (k / steps)
            p = _eval_bspline(ctrl, knots, weights, degree, u)
            pts.append([round(p[0], 3), round(p[1], 3)])
        if len(pts) >= 2:
            return {
                "kind": "LWPOLYLINE",
                "layer": layer,
                "closed": bool(path.get("closed")),
                "nrm": [0.0, 0.0, 1.0],
                "elev": 0.0,
                "pts": pts,
            }
    # Fallback: fit points (11/21) or raw control points (10/20)
    raw = []
    cur = None
    for code, value in record:
        if code in (10, 11):
            try:
                cur = [float(value)]
            except ValueError:
                cur = None
        elif code in (20, 21) and cur is not None and len(cur) == 1:
            try:
                y = float(value)
                if math.isfinite(cur[0]) and math.isfinite(y):
                    raw.append([round(cur[0], 3), round(y, 3)])
                    if len(raw) > MAX_POINTS_PER_ENTITY:
                        return None
            except ValueError:
                pass
            cur = None
    if len(raw) >= 2:
        if len(raw) > max_segments + 1:
            step = max(1, len(raw) // max_segments)
            raw = raw[::step] + ([raw[-1]] if raw[-1] != raw[::step][-1] else [])
        return {
            "kind": "LWPOLYLINE",
            "layer": layer,
            "closed": bool(path.get("closed")),
            "nrm": [0.0, 0.0, 1.0],
            "elev": 0.0,
            "pts": raw,
        }
    return None


def _parse_extra_block_child(pairs, start, end, kind):
    """Parse rich block child kinds (MTEXT, ATTDEF, SOLID, ELLIPSE, SPLINE, POLYLINE)
    for additive `extra_children` without touching the frozen `children` schema."""
    record = pairs[start:end]
    groups = dict(record)
    layer = groups.get(8, "0") or "0"
    if kind == "MTEXT":
        entity, _ = _parse_text(pairs, start, "MTEXT")
        if not entity.get("text"):
            return None
        row: Dict[str, Any] = {
            "kind": "MTEXT",
            "layer": entity["layer"],
            "pt": [round(v, 3) for v in entity["pt"]],
            "text": entity["text"],
        }
        if "height" in entity:
            row["height"] = entity["height"]
        if "rot" in entity:
            row["rot"] = entity["rot"]
        return row
    if kind == "ATTDEF":
        entity, _ = _parse_text(pairs, start, "ATTDEF")
        if not (entity.get("text") or entity.get("tag")):
            return None
        row = {
            "kind": "ATTDEF",
            "layer": entity["layer"],
            "pt": [round(v, 3) for v in entity["pt"]],
            "text": entity.get("text", ""),
        }
        if "tag" in entity:
            row["tag"] = entity["tag"]
        if "height" in entity:
            row["height"] = entity["height"]
        if "rot" in entity:
            row["rot"] = entity["rot"]
        if entity.get("invisible"):
            row["invisible"] = True
        return row
    if kind == "SOLID":
        pts = []
        for idx in range(4):
            if (10 + idx) in groups and (20 + idx) in groups:
                pt = _group_point(groups, 10 + idx)
                if all(math.isfinite(v) for v in pt):
                    pts.append([round(v, 3) for v in pt])
        if len(pts) < 3:
            return None
        # DXF SOLID orders corners 0, 1, 2, 3 as a bowtie; swap 2 and 3 for perimeter order.
        if len(pts) == 4:
            if pts[3] == pts[2]:
                pts = pts[:3]
            else:
                pts = [pts[0], pts[1], pts[3], pts[2]]
        return {"kind": "SOLID", "layer": layer, "pts": pts}
    if kind == "ELLIPSE":
        return _tessellate_ellipse(record)
    if kind == "SPLINE":
        return _tessellate_spline(record)
    if kind == "POLYLINE":
        entity, _ = _parse_polyline(pairs, start)
        if len(entity["pts"]) < 2:
            return None
        return {
            "kind": "LWPOLYLINE",
            "layer": entity["layer"],
            "closed": entity["closed"],
            "nrm": entity.get("normal", [0.0, 0.0, 1.0]),
            "elev": round(entity["pts"][0][2], 3) if len(entity["pts"][0]) >= 3 else 0.0,
            "pts": [[round(p[0], 3), round(p[1], 3)] for p in entity["pts"]],
        }
    return None


def _parse_block(pairs, i, parse_errors, include_measurement_evidence,
                 extra_budget=None, extra_truncated=None, xrefs_unresolved=None, display=None):
    groups, i = _entity_groups(pairs, i)
    name = groups.get(2, "")
    base = _group_point(groups)
    flags = _int(groups.get(70, "0"))
    if xrefs_unresolved is not None and (flags & (4 | 8)):
        xref_path = groups.get(1) or groups.get(3) or ""
        if name and xref_path:
            xrefs_unresolved.append({"name": name, "path": xref_path})
    block = {"base": [round(v, 3) for v in base],
             "count": 0, "complete": True, "children": []}
    if include_measurement_evidence and base != block["base"]:
        block["measurement_base"] = base
    while i < len(pairs):
        code, kind = pairs[i]
        if code == 0 and kind == "ENDBLK":
            _, i = _entity_groups(pairs, i + 1)
            if block["count"] > len(block["children"]):
                block.setdefault("nested_inserts", [])
                if include_measurement_evidence:
                    block.setdefault("beam_paths", [])
            return name, block, i
        if code == 0 and kind in ("ENDSEC", "BLOCK", "EOF"):
            break
        if code != 0:
            i += 1
            continue
        block["count"] += 1
        child_start = i + 1
        try:
            path = None
            nested_insert_index = None
            child, end = _parse_block_child(pairs, child_start, kind)
            # The inverse writer still treats nested INSERTs as unsupported.
            # Preserve their identities separately for read-only instance traversal.
            if include_measurement_evidence and kind in ("LINE", "LWPOLYLINE", "POLYLINE", "SPLINE", "ARC", "ELLIPSE"):
                paths = block.setdefault("beam_paths", [])
                if len(paths) < 10000:
                    path = _block_measurement_path(pairs, child_start, end, kind)
                    if path is not None and (not path.get("closed") or path.get("periodic") or path.get("bulges")
                                             or path.get("polyline3d") or path.get("measurement_error")):
                        paths.append(path)
                else:
                    block["beam_paths_incomplete"] = True
            if kind == "INSERT":
                insert, _ = _parse_insert(pairs, child_start, include_measurement_evidence=include_measurement_evidence)
                insert.pop("_properties", None)
                insert.pop("_has_attribs", None)
                refs = block.setdefault("nested_inserts", [])
                if len(refs) < 10000:
                    nested_insert_index = len(refs)
                    refs.append(insert)
                else:
                    block["nested_inserts_incomplete"] = True
            if include_measurement_evidence and block["count"] <= 60 and kind in ("HELIX", "SPLINE"):
                if kind == "HELIX":
                    record = pairs[child_start:end]
                    # The helix subclass reuses spline group codes for its own
                    # parameters. The saved spline subclass is the curve.
                    try:
                        first = record.index((100, "AcDbSpline"))
                        last = record.index((100, "AcDbHelix"), first + 1)
                    except ValueError:
                        first = last = 0
                    path = _spline_measurement_path(record[first:last])
                controls = path.get("control_points") if path else None
                if controls and len(controls) <= 10000:
                    block.setdefault("region_curve_controls", {})[str(block["count"] - 1)] = controls
        except (ValueError, OverflowError, TypeError) as exc:
            block["complete"] = False
            if isinstance(exc, _DroppedBlockGeometry) and block["count"] <= 60:
                block["dropped_legacy_geometry"] = block.get("dropped_legacy_geometry", 0) + 1
            if include_measurement_evidence and kind in ("LINE", "LWPOLYLINE", "POLYLINE", "SPLINE", "ARC", "ELLIPSE"):
                block["beam_paths_incomplete"] = True
            if kind == "INSERT":
                block["nested_inserts_incomplete"] = True
            parse_errors.append(f"BKE {name} ({kind}): {exc}")
            _, i = _entity_groups(pairs, child_start)
            continue
        display_context = {"block": name, "source_child_index": block["count"] - 1}
        if nested_insert_index is not None:
            display_context["nested_insert_index"] = nested_insert_index
        i = end
        if child["kind"] == "OTHER" or block["count"] > 60:
            block["complete"] = False
        if block["count"] <= 60:
            display_context["child_index"] = len(block["children"])
            block["children"].append(child)
        # Additive extra_children: preserves geometry past the 60-child writer cap and
        # visual kinds (MTEXT, ATTDEF, SOLID, ELLIPSE, SPLINE, POLYLINE) without
        # mutating the frozen `children` list read by server/intake_dxf.py.
        if extra_budget is not None:
            extra_row = None
            if kind in ("MTEXT", "ATTDEF", "SOLID", "ELLIPSE", "SPLINE", "POLYLINE"):
                extra_row = _parse_extra_block_child(pairs, child_start, end, kind)
            elif block["count"] > 60 and child["kind"] != "OTHER":
                extra_row = child
            if extra_row is not None:
                if extra_budget[0] > 0:
                    extra_budget[0] -= 1
                    display_context["extra_child_index"] = len(block.get("extra_children", []))
                    block.setdefault("extra_children", []).append(extra_row)
                else:
                    block["extra_truncated"] = True
                    if extra_truncated is not None:
                        extra_truncated[0] = True
        if display is not None and not _layout_block_name(name):
            record_end = child_start
            while record_end < end and pairs[record_end][0] != 0:
                record_end += 1
            display.add(pairs[child_start:record_end], kind, display_context)
    if include_measurement_evidence:
        block["beam_paths_incomplete"] = True
    block["nested_inserts_incomplete"] = True
    block["complete"] = False  # unterminated definition
    return name, block, i


def _ocs_to_wcs(point: List[float], normal: List[float]) -> List[float]:
    """AutoCAD's arbitrary-axis algorithm (the same one da/intake_parse.o2w
    applies to the extractor's OCS output), so a tilted circle's centre lands
    where AutoCAD puts it. A +z normal is the identity."""
    nx, ny, nz = normal
    unit = (nx * nx + ny * ny + nz * nz) ** 0.5 or 1.0
    nx, ny, nz = nx / unit, ny / unit, nz / unit
    if abs(nx) < 1 / 64.0 and abs(ny) < 1 / 64.0:
        ax = (nz, 0.0, -nx)  # (0,1,0) x n
    else:
        ax = (-ny, nx, 0.0)  # (0,0,1) x n
    length = (ax[0] ** 2 + ax[1] ** 2 + ax[2] ** 2) ** 0.5 or 1.0
    ax = (ax[0] / length, ax[1] / length, ax[2] / length)
    ay = (ny * ax[2] - nz * ax[1], nz * ax[0] - nx * ax[2], nx * ax[1] - ny * ax[0])
    x, y, z = point
    return [x * ax[0] + y * ay[0] + z * nx,
            x * ax[1] + y * ay[1] + z * ny,
            x * ax[2] + y * ay[2] + z * nz]


def _parse_circle_or_arc(pairs: List[Tuple[int, str]], i: int, kind: str, dropped=None):
    """CIRCLE / ARC: layer=8, handle=5, centre (10, 20, 30) in OCS, radius=40,
    normal (210, 220, 230, default +z), ARC start=50 / end=51 in DEGREES (the
    DXF file convention; entget's radians never reach a file). A radius that
    is not positive carries no geometry and is dropped, like a 1-point
    polyline."""
    layer = "0"
    handle = ""
    c = [0.0, 0.0, 0.0]
    normal = [0.0, 0.0, 1.0]
    radius = 0.0
    start = 0.0
    end = 360.0 if kind == "ARC" else 0.0
    aci = linetype = lineweight = truecolor = None
    n = len(pairs)
    while i < n and pairs[i][0] != 0:
        code, value = pairs[i]
        if code == 8:
            layer = value or "0"
        elif code == 5:
            handle = value
        elif code == 10:
            c[0] = _float(value)
        elif code == 20:
            c[1] = _float(value)
        elif code == 30:
            c[2] = _float(value)
        elif code == 40:
            radius = _float(value)
        elif code == 50:
            start = _float(value)
        elif code == 51:
            end = _float(value)
        elif code == 210:
            normal[0] = _float(value)
        elif code == 220:
            normal[1] = _float(value)
        elif code == 230:
            normal[2] = _float(value)
        elif code == 62:
            aci = value
        elif code == 6:
            linetype = value
        elif code == 370:
            lineweight = value
        elif code == 420:
            truecolor = value
        i += 1
    if not radius > 0.0:
        return None, i
    centre = _ocs_to_wcs(c, normal) if normal != [0.0, 0.0, 1.0] else c
    entity: Dict[str, Any] = {"layer": layer, "c": centre, "r": radius,
                              "nrm": normal, "handle": handle,
                              "_properties": _entity_properties(
                                  aci, linetype, lineweight, truecolor, dropped)}
    if kind == "ARC":
        entity["start_deg"] = start
        entity["end_deg"] = end
    return entity, i


_DISPLAY_DIMENSION_TYPES = {
    2: "ANGULAR_TWO_LINE", 3: "DIAMETER", 4: "RADIUS",
    5: "ANGULAR_THREE_POINT", 6: "ORDINATE", 8: "ARC_LENGTH",
}


def _parse_dimension_display(record, kind):
    """Read authored non-linear dimension metadata without computing a measurement."""
    groups = dict(record)
    try:
        subtype = int(groups.get(70, "-1")) & 15
    except ValueError:
        subtype = -1
    dimtype = "ARC_LENGTH" if kind == "ARC_DIMENSION" else _DISPLAY_DIMENSION_TYPES.get(subtype)
    if dimtype is None:
        return None
    entity = {"handle": groups.get(5, ""), "layer": groups.get(8) or "0",
              "type": dimtype, "style": groups.get(3) or "Standard"}
    if groups.get(2):
        entity["block"] = groups[2]
    if 42 in groups:
        try:
            measurement = float(groups[42])
        except ValueError:
            measurement = math.nan
        if math.isfinite(measurement):
            entity["measurement"] = measurement
        else:
            entity["measurement_invalid"] = True
    return entity


def _parse_dimension(pairs: List[Tuple[int, str]], i: int):
    """DIMENSION: handle=5, layer=8, flags=70 (bits 0-3: 0 rotated/linear, 1
    aligned; other subtypes are unsupported for writing), def1=(13,23,33),
    def2=(14,24,34), dimline=(10,20,30), rotation=50 (DXF degrees, LINEAR
    only), style=3 (default Standard), normal=(210,220,230, default +z),
    measurement=42 (group 42 when present, else the same projection rule
    da/lisp.py's DM inspect block and server/mutation_plan.py compute).

    F3 (opus round-one read of PR #1119): per the DXF spec, groups 13/14/10
    on a DIMENSION are WCS points; only 11/12/16 are OCS (this parser has no
    field for those). Unlike CIRCLE/ARC/INSERT, 13/14/10 are read here EXACTLY
    as given, with no arbitrary-axis (OCS->WCS) transform; 210/220/230 is kept
    only as the informational normal record."""
    handle = ""
    layer = "0"
    flags = -1
    p13 = [0.0, 0.0, 0.0]
    p14 = [0.0, 0.0, 0.0]
    p10 = [0.0, 0.0, 0.0]
    rotation = 0.0
    style = "Standard"
    normal = [0.0, 0.0, 1.0]
    measurement = None
    dim_block = ""
    n = len(pairs)
    while i < n and pairs[i][0] != 0:
        code, value = pairs[i]
        if code == 5:
            handle = value
        elif code == 2:
            dim_block = value
        elif code == 8:
            layer = value or "0"
        elif code == 70:
            try:
                flags = int(value)
            except ValueError:
                flags = -1
        elif code == 13:
            p13[0] = _float(value)
        elif code == 23:
            p13[1] = _float(value)
        elif code == 33:
            p13[2] = _float(value)
        elif code == 14:
            p14[0] = _float(value)
        elif code == 24:
            p14[1] = _float(value)
        elif code == 34:
            p14[2] = _float(value)
        elif code == 10:
            p10[0] = _float(value)
        elif code == 20:
            p10[1] = _float(value)
        elif code == 30:
            p10[2] = _float(value)
        elif code == 50:
            rotation = _float(value)
        elif code == 3:
            style = value or "Standard"
        elif code == 210:
            normal[0] = _float(value)
        elif code == 220:
            normal[1] = _float(value)
        elif code == 230:
            normal[2] = _float(value)
        elif code == 42:
            measurement = _float(value)
        i += 1
    subtype = flags & 15
    if subtype not in (0, 1):
        return {"unsupported": True, "handle": handle}, i
    kind = "LINEAR" if subtype == 0 else "ALIGNED"
    wp1, wp2, wdl = p13, p14, p10  # F3: WCS as given, never OCS-transformed
    if kind != "LINEAR":
        rotation = 0.0
    if measurement is None:
        dx, dy = wp2[0] - wp1[0], wp2[1] - wp1[1]
        if kind == "LINEAR":
            radians = math.radians(rotation)
            measurement = abs(dx * math.cos(radians) + dy * math.sin(radians))
        else:
            measurement = math.sqrt(dx * dx + dy * dy + (wp2[2] - wp1[2]) ** 2)
    entity: Dict[str, Any] = {
        "unsupported": False, "type": kind, "layer": layer,
        "p1": [round(v, 3) for v in wp1], "p2": [round(v, 3) for v in wp2],
        "dimline": [round(v, 3) for v in wdl], "rotation_deg": round(rotation, 6),
        "style": style, "nrm": [round(v, 6) for v in normal],
        "measurement": round(measurement, 3), "handle": handle,
    }
    if dim_block:
        entity["block"] = dim_block
    return entity, i


def _finish_entity(entity: Dict[str, Any], seq: int, layers: List[str],
                   seen_layers: set, polylines: List[Dict[str, Any]],
                   properties: Dict[str, Any]) -> None:
    props = entity.pop("_properties", None)
    if len(entity["pts"]) < 2:
        return  # a 0/1-point polyline carries no geometry worth claiming
    if not entity.get("handle"):
        entity["handle"] = f"L{seq:X}"  # synthetic-but-labeled: DXF handle absent
    if entity["layer"] not in seen_layers:
        seen_layers.add(entity["layer"])
        layers.append(entity["layer"])
    polylines.append(entity)
    if props is not None:
        properties[entity["handle"]] = props


def _group_pairs(text: str, *, literal_text=None, leaf_literals=None) -> List[Tuple[int, str]]:
    """DXF is (code line, value line) pairs. Tolerates \r\n and blank tail."""
    # DXF records end at CR, LF or CRLF. Other separators belong to the value.
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()  # A terminal newline ends the preceding line.
    pairs: List[Tuple[int, str]] = []
    inline_record = False
    in_tables = False
    expect_layer_name = False
    padded_layer_names: set[str] = set()
    padded_layer_refs: list[tuple[int, str]] = []
    indexed_lines = iter(enumerate(lines))
    for k, code_line in indexed_lines:
        if k + 1 == len(lines):
            break
        code_raw = code_line.strip()
        raw_value = lines[k + 1]
        if (leaf_literals is not None and code_raw == "1000" and raw_value.strip() == "0"
                and k + 2 < len(lines) and lines[k + 2].strip() == "ENDSEC"):
            # An omitted empty XData line leaves the unambiguous 0/ENDSEC
            # boundary in the value position. Leave it for the next pair.
            raw_value = ""
        else:
            next(indexed_lines)
        try:
            code = int(code_raw)
        except ValueError:
            # Not a group-code line where one belongs: the pairing is broken;
            # resync by scanning forward one line. (Cheap tolerance for files
            # with a stray blank line â€” real writers do not produce these, but
            # a hand-edited demo file might.)
            continue
        value = raw_value.strip()
        if leaf_literals is not None and code in _LEAF_LITERAL_CODES and raw_value != value:
            leaf_literals[len(pairs)] = raw_value
        if code == 0:
            if value in {"SECTION", "ENDSEC"}:
                in_tables = False
            expect_layer_name = in_tables and value == "LAYER"
            inline_record = value.upper() in {"MTEXT", "MULTILEADER", "TABLE", "ACAD_TABLE"}
        elif code == 2 and pairs and pairs[-1] == (0, "SECTION"):
            in_tables = value.upper() == "TABLES"
        elif code == 2 and expect_layer_name:
            expect_layer_name = False
            if value and raw_value != value:
                padded_layer_names.add(raw_value)
                value = raw_value
        elif raw_value != value:
            if code == 8 and value:
                padded_layer_refs.append((len(pairs), raw_value))
            elif literal_text is not None and inline_record and code in (1, 3, 304):
                # Dependency identity needs the exact text at chunk edges.
                literal_text[len(pairs)] = raw_value
        pairs.append((code, value))
    # Header and entity references bind to exact declared names. Undeclared
    # padded references retain the legacy trimmed spelling.
    for index, raw_value in padded_layer_refs:
        if raw_value in padded_layer_names:
            pairs[index] = (8, raw_value)
    if not pairs:
        raise DxfParseError("no DXF group-code pairs found")
    return pairs


def _parse_lwpolyline(pairs: List[Tuple[int, str]], i: int, dropped=None, wcs=True):
    """LWPOLYLINE: layer=8, handle=5, flags=70 (bit 1 = closed), elevation=38,
    vertices as repeated (10=x, 20=y). For a TOP-LEVEL entity (wcs=True, the
    default), 10/20/38 are OCS relative to the entity's extrusion normal
    (210/220/230, default +z), so each vertex is lifted into WCS through
    `_ocs_to_wcs`, the same arbitrary-axis transform CIRCLE/ARC already apply
    to their centre; the raw normal survives on the row as `normal` (omitted
    for a +z normal, so a +Z polyline's row stays byte-identical, and
    matching the key the member-evidence pass below already sets on this
    same row) for server/intake_dxf.py's exact inverse. `_parse_block_child`
    calls this with wcs=False: a block child's own 10/20/38 are BLOCK-LOCAL
    OCS by design (W4g-7c-2s) and must stay raw, so no transform and no
    normal validation happen there; the caller derives its own `nrm`
    evidence straight from the raw groups. A classic 2D POLYLINE
    (`_parse_polyline`) applies the same OCS-to-WCS lift on its own header
    normal; a classic 3D POLYLINE (flag 70 bit 8) never reads 210 at all,
    since its vertices are already WCS."""
    layer = "0"
    handle = ""
    closed = False
    elevation = 0.0
    xs: List[float] = []
    ys: List[float] = []
    normal = [0.0, 0.0, 1.0]
    aci = linetype = lineweight = truecolor = None
    n = len(pairs)
    while i < n and pairs[i][0] != 0:
        code, value = pairs[i]
        if code == 8:
            layer = value or "0"
        elif code == 5:
            handle = value
        elif code == 70:
            closed = bool(_int(value) & 1)
        elif code == 38:
            elevation = _float(value)
        elif code == 10:
            xs.append(_float(value))
        elif code == 20:
            ys.append(_float(value))
        elif code == 210:
            normal[0] = _float(value)
        elif code == 220:
            normal[1] = _float(value)
        elif code == 230:
            normal[2] = _float(value)
        elif code == 62:
            aci = value
        elif code == 6:
            linetype = value
        elif code == 370:
            lineweight = value
        elif code == 420:
            truecolor = value
        i += 1
    if wcs:
        if not all(math.isfinite(v) for v in normal):
            raise DxfParseError("LWPOLYLINE normal must be finite")
        if not any(normal):
            raise DxfParseError("LWPOLYLINE normal must not be the zero vector")
        # Same 1e-6 tolerance server/intake_dxf.py's writer uses to decide a
        # normal is +Z: an exact-equality check here let a near-+Z normal
        # (within the writer's own tolerance) still be transformed, while the
        # member-evidence pass below (also 1e-6) judged it default and stored
        # no `normal` key, so the writer never inverted the transform back.
        identity = all(abs(a - b) <= 1e-6 for a, b in zip(normal, (0.0, 0.0, 1.0)))
        pts = [([x, y, elevation] if identity else _ocs_to_wcs([x, y, elevation], normal))
               for x, y in zip(xs, ys)]
    else:
        identity = True
        pts = [[x, y, elevation] for x, y in zip(xs, ys)]
    entity = {"layer": layer, "closed": closed, "pts": pts, "dxfType": "LWPOLYLINE",
              "xdata": None, "handle": handle,
              "_properties": _entity_properties(aci, linetype, lineweight, truecolor, dropped)}
    if wcs and not identity:
        entity["normal"] = [round(v, 6) for v in normal]
    return entity, i


# flag 70 bits whose POLYLINE vertices are already WCS, never OCS: 8 = 3D
# polyline, 16 = 3D polygon mesh, 64 = polyface mesh. Any bit set means 210
# is read only to pick the branch, never transformed, validated, or emitted.
POLYLINE_WCS_VERTEX_FLAGS = 8 | 16 | 64


def _parse_polyline(pairs: List[Tuple[int, str]], i: int, dropped=None, *, measure=False):
    """Classic POLYLINE ... VERTEX* ... SEQEND: flags=70 on POLYLINE (bit 0
    closed, bit 8 = 3D polyline, bit 16 = 3D polygon mesh, bit 64 = polyface
    mesh). A 2D polyline (all of POLYLINE_WCS_VERTEX_FLAGS clear) is OCS
    relative to the header's own extrusion normal (210/220/230, default +z):
    lifted to WCS through the same `_ocs_to_wcs` `_parse_lwpolyline` applies,
    with `normal` kept on the row (omitted for a +z normal) for
    server/intake_dxf.py's exact inverse. A 3D polyline, 3D polygon mesh, or
    polyface mesh (any POLYLINE_WCS_VERTEX_FLAGS bit set) stores its vertices
    already in WCS: 210 is read only to decide the branch, never transformed,
    never validated, never emitted as `normal`, whatever it says (treating
    already-WCS vertices as OCS would corrupt every such polyline in every
    drawing)."""
    layer = "0"
    handle = ""
    closed = False
    wcs_vertices = False
    flags = 0
    unsupported_vertex = False
    normal = [0.0, 0.0, 1.0]
    raw_pts: List[List[float]] = []
    aci = linetype = lineweight = truecolor = None
    n = len(pairs)
    header_z = None
    while i < n and pairs[i][0] != 0:
        code, value = pairs[i]
        if code == 30:
            header_z = _float(value)
        elif code == 8:
            layer = value or "0"
        elif code == 5:
            handle = value
        elif code == 70:
            flags = _int(value)
            closed = bool(flags & 1)
            wcs_vertices = bool(flags & POLYLINE_WCS_VERTEX_FLAGS)
        elif code == 210:
            normal[0] = _float(value)
        elif code == 220:
            normal[1] = _float(value)
        elif code == 230:
            normal[2] = _float(value)
        elif code == 62:
            aci = value
        elif code == 6:
            linetype = value
        elif code == 370:
            lineweight = value
        elif code == 420:
            truecolor = value
        i += 1
    while i < n:
        code, value = pairs[i]
        if code == 0 and value == "VERTEX":
            x = y = z = 0.0
            i += 1
            while i < n and pairs[i][0] != 0:
                c, v = pairs[i]
                if c == 10:
                    x = _float(v)
                elif c == 20:
                    y = _float(v)
                elif c == 30:
                    z = _float(v)
                elif measure and c == 70 and _int(v) & ~32:
                    unsupported_vertex = True
                i += 1
            raw_pts.append([x, y, header_z if header_z is not None and not wcs_vertices else z])
            continue
        if code == 0 and value == "SEQEND":
            i += 1
            while i < n and pairs[i][0] != 0:
                i += 1
            break
        break  # any other entity start ends this POLYLINE (missing SEQEND)
    entity: Dict[str, Any] = {"layer": layer, "closed": closed, "pts": raw_pts,
            "dxfType": "POLYLINE", "flags": flags,
            "xdata": None, "handle": handle,
            "_properties": _entity_properties(aci, linetype, lineweight, truecolor, dropped)}
    if measure:
        if flags & 8:
            entity["polyline3d"] = True
        # Straight 2D/3D paths may close or request continuous linetype.
        # Mesh, polyface and fitted control vertices are not beam edges.
        if flags & ~(1 | 8 | 128) or unsupported_vertex:
            entity["measurement_error"] = "Unsupported POLYLINE or VERTEX flags for beam measurement."
    if not wcs_vertices:
        if not all(math.isfinite(v) for v in normal):
            raise DxfParseError(f"POLYLINE {handle} normal must be finite")
        if not any(normal):
            raise DxfParseError(f"POLYLINE {handle} normal must not be the zero vector")
        identity = all(abs(a - b) <= 1e-6 for a, b in zip(normal, (0.0, 0.0, 1.0)))
        if not identity:
            entity["pts"] = [_ocs_to_wcs(p, normal) for p in raw_pts]
            entity["normal"] = [round(v, 6) for v in normal]
    return entity, i


def _parse_line(pairs: List[Tuple[int, str]], i: int, dropped=None):
    """LINE: layer=8, handle=5, start (10, 20, 30), end (11, 21, 31). Emitted in the
    polyline shape (closed=False, two pts) so nothing downstream learns a new type."""
    layer = "0"
    handle = ""
    a = [0.0, 0.0, 0.0]
    b = [0.0, 0.0, 0.0]
    aci = linetype = lineweight = truecolor = None
    n = len(pairs)
    while i < n and pairs[i][0] != 0:
        code, value = pairs[i]
        if code == 8:
            layer = value or "0"
        elif code == 5:
            handle = value
        elif code == 10:
            a[0] = _float(value)
        elif code == 20:
            a[1] = _float(value)
        elif code == 30:
            a[2] = _float(value)
        elif code == 11:
            b[0] = _float(value)
        elif code == 21:
            b[1] = _float(value)
        elif code == 31:
            b[2] = _float(value)
        elif code == 62:
            aci = value
        elif code == 6:
            linetype = value
        elif code == 370:
            lineweight = value
        elif code == 420:
            truecolor = value
        i += 1
    return {"layer": layer, "closed": False, "pts": [a, b], "xdata": None, "handle": handle,
            "_properties": _entity_properties(aci, linetype, lineweight, truecolor, dropped)}, i


_MTEXT_FORMAT_CODES = ("\\p", "\\f", "\\F", "\\H", "\\W", "\\C", "\\c", "\\Q", "\\T", "\\A")
_MTEXT_TOGGLE_CODES = ("\\L", "\\l", "\\O", "\\o", "\\K", "\\k")
_TEXT_MAX_CHARS = 512
_TEXT_STYLE_FIELDS = (
    (70, "flags", "0"),
    (40, "height", "0.0"),
    (41, "width", "1.0"),
    (50, "oblique", "0.0"),
    (71, "generation_flags", "0"),
    (42, "last_height", "0.2"),
    (3, "font", "arial.ttf"),
    (4, "bigfont", ""),
)


def _decode_dxf_escapes(s: str) -> str:
    """Decode AutoCAD %%d/c/p/%%, \\U+XXXX, and ^I tab escapes."""
    if "\\U+" in s or "\\u+" in s:
        s = re.sub(
            r"\\[Uu]\+([0-9A-Fa-f]{4})",
            lambda m: chr(int(m.group(1), 16)),
            s,
        )
    if "^I" in s:
        s = s.replace("^I", " ")
    if "%%" in s:
        s = re.sub(
            r"%%([dDcCpP%])",
            lambda m: {"d": "\u00b0", "c": "\u00d8", "p": "\u00b1", "%": "%"}[m.group(1).lower()],
            s,
        )
    return s


def _parse_text(pairs: List[Tuple[int, str]], i: int, kind: str):
    """TEXT / MTEXT / ATTRIB / ATTDEF: layer=8, handle=5, insertion (10, 20, 30),
    value=1 (MTEXT may continue in 3-codes). Stops primary capture at code 101
    (`Embedded Object`) so R2018+ MTEXT embedded direction vectors and column widths
    do not overwrite the real insertion point or text height. Additive fields
    (`height`, `rot`, `width`, `attach`) are omitted at writer defaults (height 2.5,
    rot 0) so writer-emitted rows remain byte-identical."""
    layer = "0"
    handle = ""
    x = y = z = 0.0
    ax = ay = az = 0.0
    has_align_pt = False
    halign = 0
    valign = 0
    normal = [0.0, 0.0, 1.0]
    parts: List[str] = []
    style = ""
    height: Optional[float] = None
    rot: Optional[float] = None
    width: Optional[float] = None
    attach: Optional[int] = None
    tag = ""
    attr_flags = 0
    bg_flags = 0
    bg_offset: Optional[float] = None
    in_embedded = False
    in_xrecord = False
    n = len(pairs)
    while i < n and pairs[i][0] != 0:
        code, value = pairs[i]
        if code == 101:
            in_embedded = True
            i += 1
            continue
        if code == 100 and value == "AcDbXrecord":
            # LibreDWG appends an AcDbXrecord trailer with (70, 1) to ATTRIBs;
            # never let it overwrite AcDbAttribute's visibility flag (70).
            in_xrecord = True
            i += 1
            continue
        if in_embedded or in_xrecord:
            i += 1
            continue
        if code == 8:
            layer = value or "0"
        elif code == 5:
            handle = value
        elif code == 10:
            x = _float(value)
        elif code == 20:
            y = _float(value)
        elif code == 30:
            z = _float(value)
        elif code == 11:
            ax = _float(value)
            has_align_pt = True
        elif code == 21:
            ay = _float(value)
            has_align_pt = True
        elif code == 31:
            az = _float(value)
        elif code == 40:
            height = _float(value)
        elif code == 41:
            width = _float(value)
        elif code == 45:
            bg_offset = _float(value)
        elif code == 50:
            rot = _float(value)
        elif code == 70:
            attr_flags = _int(value)
        elif code == 71:
            attach = _int(value)
        elif code == 72:
            halign = _int(value)
        elif code == 73:
            valign = _int(value)
        elif code == 90:
            bg_flags = _int(value)
        elif code == 2:
            tag = value
        elif code == 210:
            normal[0] = _float(value)
        elif code == 220:
            normal[1] = _float(value)
        elif code == 230:
            normal[2] = _float(value)
        elif code == 7:
            style = value
        elif code == 3:
            parts.append(value)
        elif code == 1:
            parts.append(value)
        i += 1
    if not all(math.isfinite(v) for v in normal):
        raise DxfParseError(f"{kind} {handle} normal must be finite")
    if not any(normal):
        raise DxfParseError(f"{kind} {handle} normal must not be the zero vector")
    # For aligned TEXT / ATTRIB / ATTDEF (72 != 0 or 73 != 0), AutoCAD places the
    # alignment anchor in 11/21/31 while 10/20/30 may be (0, 0, 0).
    if kind in ("TEXT", "ATTRIB", "ATTDEF") and has_align_pt and (halign != 0 or valign != 0):
        px, py, pz = ax, ay, az
    else:
        px, py, pz = x, y, z
    # For MTEXT, if explicit rotation (50) is absent/0 and X-axis direction vector
    # (11/21) is present and non-zero, derive rotation in degrees.
    if kind == "MTEXT" and (rot is None or abs(rot) <= 1e-6) and has_align_pt:
        if abs(ax) > 1e-9 or abs(ay) > 1e-9:
            rot = math.degrees(math.atan2(ay, ax))
    identity = all(abs(a - b) <= 1e-6 for a, b in zip(normal, (0.0, 0.0, 1.0)))
    if identity:
        pt = [px, py] if pz == 0.0 else [px, py, pz]
    else:
        pt = _ocs_to_wcs([px, py, pz], normal)
    text = "".join(parts)
    mtext_lines: Optional[List[str]] = None
    if kind == "MTEXT":
        raw_stripped = _strip_mtext(text, preserve_newlines=True)
        if "\n" in raw_stripped:
            split_lines = [" ".join(ln.split()) for ln in raw_stripped.split("\n")]
            split_lines = [ln for ln in split_lines if ln]
            if len(split_lines) > 1:
                mtext_lines = split_lines
        text = " ".join(raw_stripped.split())[:_TEXT_MAX_CHARS]
    else:
        text = _decode_dxf_escapes(text)
        text = " ".join(text.split())[:_TEXT_MAX_CHARS]
    entity: Dict[str, Any] = {"kind": kind, "layer": layer, "pt": pt, "text": text, "handle": handle}
    if not identity:
        entity["normal"] = [round(v, 6) for v in normal]
    if style and style.casefold() != "standard":
        entity["style"] = style
    if height is not None and math.isfinite(height) and height > 0 and abs(height - 2.5) > 1e-6:
        entity["height"] = round(height, 3)
    if rot is not None and math.isfinite(rot) and abs(rot) > 1e-6:
        entity["rot"] = round(rot, 6)
    if kind == "MTEXT" and width is not None and math.isfinite(width) and width > 0:
        entity["width"] = round(width, 3)
    if kind == "MTEXT" and attach is not None and attach > 0:
        entity["attach"] = attach
    if kind == "MTEXT" and (bg_flags & 3):
        entity["bg_mask"] = True
        if bg_offset is not None and math.isfinite(bg_offset) and bg_offset > 0:
            entity["bg_offset"] = round(bg_offset, 3)
    if mtext_lines:
        entity["lines"] = mtext_lines
    if kind in ("ATTRIB", "ATTDEF"):
        if tag:
            entity["tag"] = tag
        if attr_flags & 1:
            entity["invisible"] = True
    return entity, i


_STANDARD_LTYPE_FALLBACKS: Dict[str, Tuple[float, ...]] = {
    "DASHED": (0.5, -0.25),
    "DASHED2": (0.25, -0.125),
    "DASHEDX2": (1.0, -0.5),
    "HIDDEN": (0.25, -0.125),
    "HIDDEN2": (0.125, -0.0625),
    "CENTER": (1.25, -0.25, 0.25, -0.25),
    "CENTER2": (0.75, -0.125, 0.125, -0.125),
    "PHANTOM": (1.25, -0.25, 0.25, -0.25, 0.25, -0.25),
    "PHANTOM2": (0.625, -0.125, 0.125, -0.125, 0.125, -0.125),
    "DOT": (0.0, -0.25),
    "DOT2": (0.0, -0.125),
    "DASHDOT": (0.5, -0.25, 0.0, -0.25),
}


def _strip_mtext(s: str, *, preserve_newlines: bool = False) -> str:
    """Drop MTEXT formatting: {\\fArial|b0;...} groups keep their text, \\P is a line break."""
    s = _decode_dxf_escapes(s)
    out: List[str] = []
    j = 0
    L = len(s)
    while j < L:
        c = s[j]
        if c == "\\" and j + 1 < L:
            code = s[j:j + 2]
            if code == "\\P":
                out.append("\n" if preserve_newlines else " ")
                j += 2
                continue
            if code == "\\~":
                out.append(" ")
                j += 2
                continue
            if code in _MTEXT_TOGGLE_CODES:
                j += 2
                continue
            if code in ("\\\\", "\\{", "\\}"):
                out.append(s[j + 1])
                j += 2
                continue
            if code == "\\S":
                # Consume stacks once. Missing terminators cannot eat a paragraph
                # or the next formatting command.
                j += 2
                separator = False
                while j < L:
                    c = s[j]
                    if c == ";":
                        j += 1
                        break
                    if c in "{}\r\n":
                        break
                    if c == "\\":
                        if j + 1 < L and s[j + 1] in "\\{};/#^":
                            out.append(s[j + 1])
                            j += 2
                            continue
                        break
                    if c in "/#^" and not separator:
                        out.append("/" if c in "/#" else "^")
                        separator = True
                        j += 1
                        if c == "^" and j < L and s[j] == " ":
                            j += 1
                        continue
                    out.append(c)
                    j += 1
                continue
            if code in _MTEXT_FORMAT_CODES:
                k = s.find(";", j)
                j = (k + 1) if k >= 0 else (j + 2)
                continue
            j += 2
            continue
        if c in "{}":
            j += 1
            continue
        out.append(c)
        j += 1
    return "".join(out)


def _parse_model_solid_2d(record: List[Tuple[int, str]]) -> Optional[Dict[str, Any]]:
    """Parse a 2D DXF SOLID entity (filled triangle or bow-tie quad) into a hatch loop."""
    groups = dict(record)
    layer = groups.get(8, "0") or "0"
    handle = groups.get(5, "")
    corners: List[List[float]] = []
    for k in range(4):
        if (10 + k) not in groups or (20 + k) not in groups:
            break
        x = _float(groups[10 + k])
        y = _float(groups[20 + k])
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        corners.append([round(x, 3), round(y, 3)])
    if len(corners) < 3:
        return None
    if len(corners) == 4:
        # DXF SOLID stores quad vertices in bow-tie order (0, 1, 2, 3 -> perimeter 0, 1, 3, 2).
        if corners[2] == corners[3]:
            loop = [corners[0], corners[1], corners[2]]
        else:
            loop = [corners[0], corners[1], corners[3], corners[2]]
    else:
        loop = corners
    return {"handle": handle, "layer": layer, "loops": [loop]}


def _tessellate_model_ellipse(record: List[Tuple[int, str]], segments: int = 32) -> Optional[Dict[str, Any]]:
    """Tessellate a DXF ELLIPSE into a viewer polyline."""
    groups = dict(record)
    if 10 not in groups or 20 not in groups or 11 not in groups or 21 not in groups:
        return None
    cx, cy, cz = _float(groups[10]), _float(groups[20]), _float(groups.get(30, "0"))
    mx, my, mz = _float(groups[11]), _float(groups[21]), _float(groups.get(31, "0"))
    ratio = _float(groups.get(40, "1"))
    t0 = _float(groups.get(41, "0"))
    t1 = _float(groups.get(42, str(2.0 * math.pi)))
    nx, ny, nz = _float(groups.get(210, "0")), _float(groups.get(220, "0")), _float(groups.get(230, "1"))
    if not all(math.isfinite(v) for v in (cx, cy, cz, mx, my, mz, ratio, t0, t1, nx, ny, nz)):
        return None
    if ratio <= 0 or (abs(mx) < 1e-12 and abs(my) < 1e-12 and abs(mz) < 1e-12):
        return None
    nlen = math.sqrt(nx * nx + ny * ny + nz * nz)
    if nlen < 1e-12:
        nx, ny, nz = 0.0, 0.0, 1.0
    else:
        nx, ny, nz = nx / nlen, ny / nlen, nz / nlen
    # minor = ratio * (normal x major)
    bx = ratio * (ny * mz - nz * my)
    by = ratio * (nz * mx - nx * mz)
    bz = ratio * (nx * my - ny * mx)
    span = t1 - t0
    if span <= 0:
        span += 2.0 * math.pi
    closed = abs(span - 2.0 * math.pi) < 1e-4
    steps = max(8, min(segments, int(math.ceil(abs(span) / (2.0 * math.pi) * segments))))
    pts: List[List[float]] = []
    count = steps if closed else steps + 1
    for k in range(count):
        ang = t0 + (span * k / steps)
        ca, sa = math.cos(ang), math.sin(ang)
        px = cx + ca * mx + sa * bx
        py = cy + ca * my + sa * by
        pz = cz + ca * mz + sa * bz
        pts.append([round(px, 3), round(py, 3)] if abs(pz) < 1e-6 else [round(px, 3), round(py, 3), round(pz, 3)])
    if len(pts) < 2:
        return None
    layer = groups.get(8, "0") or "0"
    handle = groups.get(5, "")
    ent: Dict[str, Any] = {"layer": layer, "closed": closed, "pts": pts, "handle": handle}
    if not closed:
        ent["strokeOnly"] = True
    return ent


def _de_boor(degree: int, knots: List[float], ctrl: List[Tuple[float, float, float]], u: float) -> Tuple[float, float, float]:
    n_ctrl = len(ctrl)
    # Find knot span k such that knots[k] <= u < knots[k+1]
    k = min(max(bisect.bisect_right(knots, u) - 1, degree), n_ctrl - 1)
    d = [ctrl[j + k - degree] for j in range(degree + 1)]
    for r in range(1, degree + 1):
        for j in range(degree, r - 1, -1):
            denom = knots[j + 1 + k - r] - knots[j + k - degree]
            alpha = (u - knots[j + k - degree]) / denom if abs(denom) > 1e-12 else 0.0
            p0, p1 = d[j - 1], d[j]
            d[j] = (
                (1.0 - alpha) * p0[0] + alpha * p1[0],
                (1.0 - alpha) * p0[1] + alpha * p1[1],
                (1.0 - alpha) * p0[2] + alpha * p1[2],
            )
    return d[degree]


def _tessellate_model_spline(record: List[Tuple[int, str]], samples: int = 32) -> Optional[Dict[str, Any]]:
    """Tessellate a DXF SPLINE into a viewer polyline using De Boor B-spline evaluation."""
    layer = "0"
    handle = ""
    flags = 0
    degree = 3
    knots: List[float] = []
    ctrl: List[Tuple[float, float, float]] = []
    fit: List[Tuple[float, float, float]] = []
    cx = cy = cz = None
    fx = fy = fz = None
    for code, value in record:
        if code == 8:
            layer = value or "0"
        elif code == 5:
            handle = value
        elif code == 70:
            flags = _int(value)
        elif code == 71:
            degree = _int(value)
        elif code == 40:
            kv = _float(value)
            if math.isfinite(kv):
                knots.append(kv)
        elif code == 10:
            if cx is not None and cy is not None:
                ctrl.append((cx, cy, cz or 0.0))
            cx, cy, cz = _float(value), None, 0.0
        elif code == 20:
            cy = _float(value)
        elif code == 30:
            cz = _float(value)
        elif code == 11:
            if fx is not None and fy is not None:
                fit.append((fx, fy, fz or 0.0))
            fx, fy, fz = _float(value), None, 0.0
        elif code == 21:
            fy = _float(value)
        elif code == 31:
            fz = _float(value)
    if cx is not None and cy is not None:
        ctrl.append((cx, cy, cz or 0.0))
    if fx is not None and fy is not None:
        fit.append((fx, fy, fz or 0.0))

    if (len(ctrl) > MAX_POINTS_PER_ENTITY or len(fit) > MAX_POINTS_PER_ENTITY
            or len(knots) > MAX_SPLINE_KNOTS):
        return None
    raw_pts: List[Tuple[float, float, float]] = []
    if (_spline_within_bounds(degree, len(ctrl), len(knots))
            and len(ctrl) >= degree + 1 and len(knots) == len(ctrl) + degree + 1
            and all(a <= b for a, b in zip(knots, knots[1:]))):
        u_min = knots[degree]
        u_max = knots[len(ctrl)]
        if u_max > u_min:
            steps = max(8, min(samples, len(ctrl) * 6))
            for k in range(steps + 1):
                u = u_min + (u_max - u_min) * (k / steps)
                raw_pts.append(_de_boor(degree, knots, ctrl, u))
    if not raw_pts:
        raw_pts = fit if len(fit) >= 2 else ctrl
    if len(raw_pts) < 2:
        return None
    pts = [
        [round(x, 3), round(y, 3)] if abs(z) < 1e-6 else [round(x, 3), round(y, 3), round(z, 3)]
        for x, y, z in raw_pts
        if math.isfinite(x) and math.isfinite(y) and math.isfinite(z)
    ]
    if len(pts) < 2:
        return None
    closed = bool(flags & 1)
    ent: Dict[str, Any] = {"layer": layer, "closed": closed, "pts": pts, "handle": handle}
    if not closed:
        ent["strokeOnly"] = True
    return ent


def _int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 0


def _float(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        return 0.0
