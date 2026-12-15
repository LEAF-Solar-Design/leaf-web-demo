"""Bounded drawing profile and read-only inspect queries for assistant & author context (S4).

Keeps model-facing drawing context compact (`build_profile <= 1,500` bytes,
`inspect_intake < 8,000` bytes) while exposing real units, extents, counts across
every entity kind, top layers, block bounding sizes and attribute tags, and text
contents.
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Mapping, Optional, Tuple

_INSUNITS_NAMES: Dict[int, str] = {
    0: "Unitless",
    1: "Inches",
    2: "Feet",
    3: "Miles",
    4: "Millimeters",
    5: "Centimeters",
    6: "Meters",
    7: "Kilometers",
    8: "Microinches",
    9: "Mils",
    10: "Yards",
    11: "Angstroms",
    12: "Nanometers",
    13: "Microns",
    14: "Decimeters",
    15: "Decameters",
    16: "Hectometers",
    17: "Gigameters",
}

_ENTITY_KINDS: Tuple[str, ...] = (
    "polylines",
    "inserts",
    "texts",
    "circles",
    "arcs",
    "faces3d",
    "dimensions",
    "mleaders",
    "tables",
    "hatches",
    "lines",
    "dimensions_display",
    "leaders",
)

VALID_INSPECT_OPS = frozenset({"layers", "blocks", "texts", "entities", "tables"})


def _paper_row(row: Mapping[str, Any]) -> bool:
    layout = str(row.get("layout") or "").strip().casefold()
    return (str(row.get("space") or "").casefold() == "paper"
            or row.get("modelSpace") is False
            or bool(row.get("paper_space") or row.get("paperspace"))
            or layout not in ("", "model"))


def _entity_rows(intake: Mapping[str, Any]):
    """Yield independent rows with paper ownership, without changing raw intake.

    Splines and beam_ellipses are measurement evidence for tessellated polylines,
    not additional display entities. model_entity_counts is an intake census,
    not a list of additional entities.
    """
    locations = {}
    for row in intake.get("paper_entity_locations") or ():
        if isinstance(row, Mapping) and row.get("handle"):
            locations[str(row["handle"]).casefold()] = row
    seen = set()
    for kind in _ENTITY_KINDS:
        for row in intake.get(kind) or ():
            if not isinstance(row, Mapping):
                continue
            if kind == "leaders" and row.get("block"):
                continue
            handle = str(row.get("handle") or "").casefold()
            ownership = locations.get(handle)
            if ownership is not None:
                seen.add(handle)
                row = {**row, "space": "paper", "layout": ownership.get("layout")}
            yield kind, row
    # Ownership metadata also records paper entities omitted by the extractor.
    for handle, row in locations.items():
        if handle not in seen:
            yield str(row.get("kind") or "unknown"), {**row, "space": "paper"}


def model_rows(intake: Mapping[str, Any]):
    """The shared row rule for model summaries and read-only inventories."""
    for kind, row in _entity_rows(intake):
        if not _paper_row(row):
            yield kind, row


def model_layer_counts(intake: Mapping[str, Any]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for _, row in model_rows(intake):
        layer = str(row.get("layer") or "0")
        counts[layer] = counts.get(layer, 0) + 1
    return counts


def _model_view(intake: Mapping[str, Any]) -> Dict[str, Any]:
    view = dict(intake)
    for kind in _ENTITY_KINDS:
        view[kind] = []
    for kind, row in model_rows(intake):
        view[kind].append(row)
    return view


def _paper_counts(intake: Mapping[str, Any]) -> List[Dict[str, Any]]:
    counts: Dict[str, int] = {}
    for _, row in _entity_rows(intake):
        if _paper_row(row):
            layout = str(row.get("layout") or "")
            if layout.casefold() == "model":
                layout = ""
            counts[layout] = counts.get(layout, 0) + 1
    return [{"layout": name[:80] or None, "count": count}
            for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def _json_len(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _finite_xy(pt: Any) -> Optional[Tuple[float, float]]:
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        try:
            x, y = float(pt[0]), float(pt[1])
        except (TypeError, ValueError):
            return None
        if math.isfinite(x) and math.isfinite(y):
            return x, y
    return None


def _compute_extents(intake: Mapping[str, Any]) -> Optional[Dict[str, List[float]]]:
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    # Prefer authored model bounds because insertion points omit block geometry.
    raw_ext = intake.get("extents")
    if isinstance(raw_ext, Mapping):
        lo, hi = _finite_xy(raw_ext.get("min")), _finite_xy(raw_ext.get("max"))
        if lo and hi and lo[0] <= hi[0] and lo[1] <= hi[1]:
            return {"min": [round(v, 2) for v in lo], "max": [round(v, 2) for v in hi]}
    for kind, row in model_rows(intake):
        points = list(row.get("pts") or ())
        points.append(row.get("pt") or [row.get("x"), row.get("y")])
        if kind == "hatches":
            for loop in row.get("loops") or ():
                points.extend(loop)
        elif kind == "faces3d":
            points.extend(row.get(key) for key in ("p1", "p2", "p3", "p4"))
        elif kind in ("dimensions", "dimensions_display"):
            points.extend(row.get(key) for key in ("p1", "p2", "dimline"))
        if kind in ("circles", "arcs"):
            center, radius = _finite_xy(row.get("c")), row.get("r")
            if center and isinstance(radius, (int, float)) and math.isfinite(radius) and radius >= 0:
                points.extend(([center[0] - radius, center[1] - radius],
                               [center[0] + radius, center[1] + radius]))
        for pt in points:
            xy = _finite_xy(pt)
            if xy:
                min_x, min_y = min(min_x, xy[0]), min(min_y, xy[1])
                max_x, max_y = max(max_x, xy[0]), max(max_y, xy[1])
    if math.isfinite(min_x) and math.isfinite(max_x):
        return {"min": [round(min_x, 2), round(min_y, 2)], "max": [round(max_x, 2), round(max_y, 2)]}
    return None


def _block_bbox_size(block_def: Mapping[str, Any]) -> Optional[List[float]]:
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")

    def grow(x: float, y: float) -> None:
        nonlocal min_x, min_y, max_x, max_y
        if math.isfinite(x) and math.isfinite(y):
            min_x = min(min_x, x)
            min_y = min(min_y, y)
            max_x = max(max_x, x)
            max_y = max(max_y, y)

    for key in ("children", "extra_children"):
        for child in block_def.get(key) or ():
            if not isinstance(child, Mapping):
                continue
            kind = child.get("kind")
            if kind in ("LINE", "LWPOLYLINE", "SOLID"):
                for pt in child.get("pts") or ():
                    xy = _finite_xy(pt)
                    if xy:
                        grow(*xy)
            elif kind in ("CIRCLE", "ARC"):
                xy = _finite_xy(child.get("c"))
                r = child.get("r")
                if xy and isinstance(r, (int, float)) and math.isfinite(r) and r > 0:
                    grow(xy[0] - r, xy[1] - r)
                    grow(xy[0] + r, xy[1] + r)
            elif kind in ("POINT", "TEXT", "MTEXT", "ATTDEF"):
                xy = _finite_xy(child.get("pt"))
                if xy:
                    grow(*xy)
    if math.isfinite(min_x) and math.isfinite(max_x):
        return [round(max_x - min_x, 2), round(max_y - min_y, 2)]
    return None


def build_profile(intake: Mapping[str, Any], *, max_bytes: int = 1500) -> Dict[str, Any]:
    """Build a compact structured drawing profile guaranteed <= max_bytes UTF-8 JSON."""
    if not isinstance(intake, Mapping):
        return {"counts": {}, "layers": [], "blocks": [], "text_samples": []}

    paper = _paper_counts(intake)
    intake = _model_view(intake)
    insunits = intake.get("insunits")
    units = _INSUNITS_NAMES.get(insunits, f"code:{insunits}") if isinstance(insunits, int) else "Unknown"

    counts: Dict[str, int] = {}
    layer_counts: Dict[str, int] = {}
    for kind in _ENTITY_KINDS:
        rows = intake.get(kind) or ()
        if rows:
            counts[kind] = len(rows)
            for row in rows:
                if isinstance(row, Mapping):
                    lyr = str(row.get("layer", "0") or "0")[:80]
                    layer_counts[lyr] = layer_counts.get(lyr, 0) + 1

    ranked_layers = sorted(layer_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    layers = [{"n": name, "c": count} for name, count in ranked_layers[:25]]

    # Block counts, bounding sizes, and attribute tags
    raw_blocks = intake.get("blocks") if isinstance(intake.get("blocks"), Mapping) else {}
    insert_counts: Dict[str, int] = {}
    block_attrib_tags: Dict[str, set[str]] = {}
    for ins in intake.get("inserts") or ():
        if not isinstance(ins, Mapping):
            continue
        bname = str(ins.get("name", "") or "")[:80]
        if not bname:
            continue
        insert_counts[bname] = insert_counts.get(bname, 0) + 1
        for attr in ins.get("attribs") or ():
            if isinstance(attr, Mapping) and not _paper_row(attr) and attr.get("tag"):
                block_attrib_tags.setdefault(bname, set()).add(str(attr["tag"])[:40])

    ranked_blocks = sorted(insert_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    blocks: List[Dict[str, Any]] = []
    for bname, bcount in ranked_blocks[:15]:
        entry: Dict[str, Any] = {"n": bname, "c": bcount}
        bdef = raw_blocks.get(bname)
        if isinstance(bdef, Mapping):
            size = _block_bbox_size(bdef)
            if size is not None:
                entry["sz"] = size
        tags = sorted(block_attrib_tags.get(bname, ()))[:6]
        if tags:
            entry["tags"] = tags
        blocks.append(entry)

    # Representative unique text samples (up to 15, preferring concise callouts)
    seen_texts: set[str] = set()
    text_samples: List[str] = []
    for tx in intake.get("texts") or ():
        if not isinstance(tx, Mapping):
            continue
        val = str(tx.get("text", "") or "").strip()
        if not val:
            continue
        clipped = val[:48]
        key = clipped.casefold()
        if key not in seen_texts:
            seen_texts.add(key)
            text_samples.append(clipped)
            if len(text_samples) >= 15:
                break

    profile: Dict[str, Any] = {
        "units": units,
        "counts": counts,
        "layers": layers,
        "blocks": blocks,
        "text_samples": text_samples,
    }
    if paper:
        profile["paper_layouts"] = paper[:20]
        profile["paper_layouts_omitted"] = max(0, len(paper) - 20)
    extents = _compute_extents(intake)
    if extents is not None:
        profile["extents"] = extents
    if isinstance(insunits, int):
        profile["insunits"] = insunits

    # Enforce strict byte budget by progressively trimming lists.
    while _json_len(profile) > max_bytes:
        if len(profile["text_samples"]) > 3:
            profile["text_samples"].pop()
        elif len(profile["layers"]) > 8:
            profile["layers"].pop()
        elif len(profile["blocks"]) > 5:
            profile["blocks"].pop()
        elif profile["text_samples"]:
            profile["text_samples"].pop()
        elif len(profile["layers"]) > 3:
            profile["layers"].pop()
        elif profile["blocks"]:
            profile["blocks"].pop()
        elif profile.get("paper_layouts"):
            profile["paper_layouts"].pop()
            profile["paper_layouts_omitted"] += 1
        elif profile["layers"]:
            profile["layers"].pop()
        else:
            break
    return profile


def format_drawing_facts(profile: Mapping[str, Any], *, max_chars: int = 1500) -> str:
    """Format a compact plain-text 'Drawing facts' section for AuthorLoop wire description."""
    lines = ["Drawing facts:"]
    units = profile.get("units", "Unknown")
    insunits = profile.get("insunits")
    lines.append(f"- Units: {units}" + (f" ($INSUNITS={insunits})" if insunits is not None else ""))
    ext = profile.get("extents")
    if isinstance(ext, Mapping) and ext.get("min") and ext.get("max"):
        lines.append(f"- Extents: min={ext['min']} max={ext['max']}")
    counts = profile.get("counts") or {}
    if counts:
        lines.append("- Entities: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    layers = profile.get("layers") or []
    if layers:
        lines.append("- Top layers: " + ", ".join(f"{r['n']} ({r['c']})" for r in layers[:12]))
    blocks = profile.get("blocks") or []
    if blocks:
        parts = []
        for b in blocks[:8]:
            sz = f" {b['sz'][0]}x{b['sz'][1]}" if b.get("sz") else ""
            tags = f" tags={','.join(b['tags'])}" if b.get("tags") else ""
            parts.append(f"{b['n']} ({b['c']}{sz}{tags})")
        lines.append("- Top blocks: " + "; ".join(parts))
    samples = profile.get("text_samples") or []
    if samples:
        lines.append("- Sample texts: " + " | ".join(samples[:10]))
    text = "\n".join(lines)
    return text[:max_chars]


def _catalogue(intake: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = intake.get(key)
    return value if isinstance(value, Mapping) else {}


def _display_row(intake: Mapping[str, Any], handle: str) -> Mapping[str, Any]:
    row = _catalogue(intake, "display_properties").get(handle)
    if handle and isinstance(row, Mapping) and not row.get("block") and not _paper_row(row):
        return row
    return {}


def _add_text_style(item: Dict[str, Any], row: Mapping[str, Any], intake: Mapping[str, Any]) -> None:
    display = _display_row(intake, row.get("handle", ""))
    style = row.get("style") or display.get("style")
    definition = _catalogue(intake, "text_styles").get(str(style or "Standard").casefold())
    if style or definition:
        item["style"] = str(style or "Standard")[:255]
    if isinstance(definition, Mapping):
        details = {}
        for key in ("name", "flags", "height", "width", "oblique", "generation_flags",
                    "last_height", "font", "bigfont"):
            value = definition.get(key)
            if isinstance(value, str):
                # STYLE font records can contain absolute Windows or POSIX paths.
                if key in ("font", "bigfont"):
                    value = value.replace("\\", "/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
                if value:
                    details[key] = value[:128]
        if details:
            item["text_style"] = details


def _add_appearance(item: Dict[str, Any], intake: Mapping[str, Any],
                    layer_types: Mapping[str, Any], patterns: Mapping[str, Any]) -> None:
    layer = item["layer"] if "kind" in item else item["name"]
    linetype = layer_types.get(layer.casefold())
    if "kind" in item:
        handle = item["handle"]
        display = _display_row(intake, handle)
        writable = _catalogue(intake, "properties").get(handle)
        props = {}
        for source in (display, writable):
            if not handle or not isinstance(source, Mapping) or _paper_row(source) or source.get("block"):
                continue
            for key in ("aci", "lineweight", "ltscale"):
                value = source.get(key)
                if isinstance(value, (int, float)) and math.isfinite(value):
                    props[key] = value
            rgb = source.get("rgb")
            if isinstance(rgb, list) and len(rgb) == 3 and all(isinstance(c, int) and 0 <= c <= 255 for c in rgb):
                props["rgb"] = rgb
            if isinstance(source.get("linetype"), str) and source["linetype"]:
                props["linetype"] = source["linetype"][:255]
        if props:
            item["properties"] = props
        # Retain the authored ByLayer value in properties alongside the resolved pattern.
        if props.get("linetype", "ByLayer").casefold() != "bylayer":
            linetype = props["linetype"]
    else:
        weight = _catalogue(intake, "layer_lineweights").get(layer)
        if isinstance(weight, int):
            item["lineweight"] = weight
    if isinstance(linetype, str) and linetype:
        item["linetype"] = linetype[:255]
        pattern = patterns.get(linetype.casefold())
        if isinstance(pattern, list) and pattern:
            dashes = pattern[:32]
            if all(isinstance(d, (int, float)) and math.isfinite(d) for d in dashes):
                item["dash_pattern"] = dashes
                if len(pattern) > len(dashes):
                    item["dash_pattern_truncated"] = True


def inspect_intake(
    intake: Mapping[str, Any],
    *,
    op: str,
    q: str = "",
    layer: str = "",
    limit: int = 50,
    max_bytes: int = 7800,
) -> Dict[str, Any]:
    """Run a bounded read-only query against an intake JSON dict (reply < 8 KB)."""
    if op not in VALID_INSPECT_OPS:
        raise ValueError(f"unsupported inspect op: {op!r}")
    intake = _model_view(intake)
    limit = max(1, min(int(limit), 200))
    q_cf = q.strip().casefold()
    layer_cf = layer.strip().casefold()

    all_items: List[Dict[str, Any]] = []
    if op in ("layers", "entities"):
        layer_types = {k.casefold(): v for k, v in _catalogue(intake, "layer_linetypes").items()}
        patterns = {k.casefold(): v for k, v in _catalogue(intake, "linetypes").items()}
    if op in ("blocks", "texts"):
        paper_handles = {str(r["handle"]).casefold() for r in intake.get("paper_entity_locations") or ()
                         if isinstance(r, Mapping) and r.get("handle")}

    if op == "layers":
        layer_counts: Dict[str, Dict[str, int]] = {}
        for kind in _ENTITY_KINDS:
            for row in intake.get(kind) or ():
                if not isinstance(row, Mapping):
                    continue
                lyr = str(row.get("layer", "0") or "0")
                bucket = layer_counts.setdefault(lyr, {})
                bucket[kind] = bucket.get(kind, 0) + 1
        colors = intake.get("layer_colors") if isinstance(intake.get("layer_colors"), Mapping) else {}
        hidden = set(intake.get("hidden_layers") or ())
        for lyr, kinds in sorted(layer_counts.items(), key=lambda kv: (-sum(kv[1].values()), kv[0])):
            if q_cf and q_cf not in lyr.casefold():
                continue
            if layer_cf and lyr.casefold() != layer_cf:
                continue
            item: Dict[str, Any] = {"name": lyr, "count": sum(kinds.values()), "kinds": kinds}
            if lyr in colors:
                item["color"] = colors[lyr]
            if lyr in hidden:
                item["hidden"] = True
            all_items.append(item)

    elif op == "blocks":
        raw_blocks = intake.get("blocks") if isinstance(intake.get("blocks"), Mapping) else {}
        unresolved = {str(r["name"]).casefold() for r in intake.get("xrefs_unresolved") or ()
                      if isinstance(r, Mapping) and r.get("name") and not _paper_row(r)}
        counts: Dict[str, int] = {}
        tags_map: Dict[str, set[str]] = {}
        for ins in intake.get("inserts") or ():
            if not isinstance(ins, Mapping):
                continue
            if layer_cf and str(ins.get("layer", "0")).casefold() != layer_cf:
                continue
            bname = str(ins.get("name", "") or "")
            if not bname:
                continue
            counts[bname] = counts.get(bname, 0) + 1
            for attr in ins.get("attribs") or ():
                if (isinstance(attr, Mapping) and not _paper_row(attr) and attr.get("tag")
                        and str(attr.get("handle", "")).casefold() not in paper_handles):
                    tags_map.setdefault(bname, set()).add(str(attr["tag"]))
        names = set(counts) | (set(raw_blocks) if not layer_cf else set())
        for bname in sorted(names, key=lambda n: (-counts.get(n, 0), n)):
            if q_cf and q_cf not in bname.casefold():
                continue
            item = {"name": bname, "insert_count": counts.get(bname, 0)}
            if item["insert_count"] and bname.casefold() in unresolved:
                item["xref_unresolved"] = True
            bdef = raw_blocks.get(bname)
            if isinstance(bdef, Mapping):
                size = _block_bbox_size(bdef)
                if size is not None:
                    item["size"] = size
                item["child_count"] = bdef.get("count", len(bdef.get("children") or ()))
            tags = sorted(tags_map.get(bname, ()))[:10]
            if tags:
                item["attrib_tags"] = tags
            all_items.append(item)

    elif op == "texts":
        for tx in intake.get("texts") or ():
            if not isinstance(tx, Mapping):
                continue
            val = str(tx.get("text", "") or "").strip()
            lyr = str(tx.get("layer", "0") or "0")
            if layer_cf and lyr.casefold() != layer_cf:
                continue
            if q_cf and q_cf not in val.casefold():
                continue
            item = {"text": val[:160], "layer": lyr, "pt": tx.get("pt"), "handle": tx.get("handle", "")}
            if "height" in tx:
                item["height"] = tx["height"]
            if len(all_items) < limit:
                _add_text_style(item, tx, intake)
            all_items.append(item)
        for ins in intake.get("inserts") or ():
            if not isinstance(ins, Mapping):
                continue
            for attr in ins.get("attribs") or ():
                if (not isinstance(attr, Mapping) or _paper_row(attr)
                        or str(attr.get("handle", "")).casefold() in paper_handles):
                    continue
                val = str(attr.get("text", "") or "").strip()
                lyr = str(attr.get("layer", ins.get("layer", "0")) or "0")
                if layer_cf and lyr.casefold() != layer_cf:
                    continue
                if q_cf and q_cf not in val.casefold() and q_cf not in str(attr.get("tag", "")).casefold():
                    continue
                item = {
                    "text": val[:160],
                    "tag": attr.get("tag", ""),
                    "layer": lyr,
                    "pt": attr.get("pt"),
                    "handle": attr.get("handle", ins.get("handle", "")),
                    "source": "attrib",
                }
                if len(all_items) < limit:
                    _add_text_style(item, attr, intake)
                all_items.append(item)

    elif op == "entities":
        for kind in _ENTITY_KINDS:
            for row in intake.get(kind) or ():
                if not isinstance(row, Mapping):
                    continue
                lyr = str(row.get("layer", "0") or "0")
                if layer_cf and lyr.casefold() != layer_cf:
                    continue
                name = str(row.get("name", row.get("text", "")) or "")
                if q_cf and q_cf not in name.casefold() and q_cf not in lyr.casefold() and q_cf not in kind:
                    continue
                item: Dict[str, Any] = {"kind": kind, "layer": lyr, "handle": row.get("handle", "")}
                if kind == "inserts":
                    item["name"] = row.get("name", "")
                    item["pt"] = [row.get("x"), row.get("y")]
                elif kind == "polylines":
                    pts = row.get("pts") or ()
                    item["pts_count"] = len(pts)
                    item["closed"] = bool(row.get("closed"))
                elif kind in ("circles", "arcs"):
                    item["c"] = row.get("c")
                    item["r"] = row.get("r")
                elif kind in ("dimensions", "dimensions_display"):
                    item["type"] = row.get("type")
                    item["measurement"] = row.get("measurement")
                    if kind == "dimensions_display":
                        item["display_only"] = True
                all_items.append(item)

    elif op == "tables":
        for tbl in intake.get("tables") or ():
            if not isinstance(tbl, Mapping):
                continue
            lyr = str(tbl.get("layer", "0") or "0")
            if layer_cf and lyr.casefold() != layer_cf:
                continue
            blk = str(tbl.get("block", "") or "")
            if q_cf and q_cf not in blk.casefold() and q_cf not in lyr.casefold():
                continue
            all_items.append({
                "handle": tbl.get("handle", ""),
                "layer": lyr,
                "block": blk,
                "pt": tbl.get("pt"),
                "rows": tbl.get("rows", 0),
                "cols": tbl.get("cols", 0),
            })

    total_matches = len(all_items)
    selected: List[Dict[str, Any]] = []
    overhead = 120
    used = overhead
    for item in all_items[:limit]:
        if op in ("layers", "entities"):
            _add_appearance(item, intake, layer_types, patterns)
        size = _json_len(item) + 1
        if used + size > max_bytes:
            break
        selected.append(item)
        used += size

    return {
        "op": op,
        "total_matches": total_matches,
        "returned": len(selected),
        "truncated": len(selected) < total_matches,
        "items": selected,
    }
