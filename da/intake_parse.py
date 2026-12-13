"""da/intake_parse.py — families-text -> Intake JSON (§1) parser.

Copied verbatim (o2w / _cross / parse) from the proven extractor
  C:/Users/ehaug/OneDrive/Documents/GitHub/utility-estimation/extracts/dwg_intake.py
so the DA Activity's LISP output is parsed IDENTICALLY to the local extractor.
The Activity runs the same LISP block (see da/lisp.py) headless on APS and
emits the same "families text"; this module turns that text into Intake JSON.
"""
from __future__ import annotations

import hashlib
import math
import re
import sys


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def o2w(p, n):
    """OCS point -> WCS via the arbitrary-axis algorithm (pure python)."""
    nx, ny, nz = n
    if abs(nx) < 1 / 64.0 and abs(ny) < 1 / 64.0:
        ax = _cross((0.0, 1.0, 0.0), n)
    else:
        ax = _cross((0.0, 0.0, 1.0), n)
    al = (ax[0] ** 2 + ax[1] ** 2 + ax[2] ** 2) ** 0.5
    ax = (ax[0] / al, ax[1] / al, ax[2] / al)
    ay = _cross(n, ax)
    return (p[0] * ax[0] + p[1] * ay[0] + p[2] * n[0],
            p[0] * ax[1] + p[1] * ay[1] + p[2] * n[1],
            p[0] * ax[2] + p[1] * ay[2] + p[2] * n[2])


def source_binding(source_bytes):
    """Bind an intake to the actual drawing bytes, never its display name."""
    if type(source_bytes) is not bytes or not 0 < len(source_bytes) <= 256 * 1024 * 1024:
        raise ValueError("INVALID_INTAKE_SOURCE")
    digest = hashlib.sha256(source_bytes).hexdigest()
    return {"source": {"dwg_sha256": digest, "byte_length": len(source_bytes),
                       "intake_schema": "v2"}}


def _intake_source(source_bytes):
    if source_bytes is None:
        # Legacy text-only callers cannot prove the drawing bytes. Keep that
        # absence explicit instead of hashing the display name or text dump.
        return {"source": {"dwg_sha256": None, "byte_length": None,
                           "intake_schema": "v2", "binding": "unavailable"}}
    binding = source_binding(source_bytes)
    # Keep the DWG intake's compatibility fields alongside its source record.
    return {**binding, "source_sha256": binding["source"]["dwg_sha256"],
            "source_byte_length": binding["source"]["byte_length"]}


def parse(families_txt, dwg, *, source_bytes=None):
    """Parse a families text FILE PATH into Intake JSON (§1)."""
    out = {"dwg": dwg, "layers": [], "polylines": [], "inserts": [],
           "faces3d": [], "blockdefs": {}, "geodata": [], "images": [],
           "imageNames": []}
    cur_bd = None
    cur_pl = None

    def close_pl():
        nonlocal cur_pl
        if cur_pl is not None and len(cur_pl["pts"]) >= 2:
            out["polylines"].append(cur_pl)
        cur_pl = None

    with open(families_txt, errors="replace") as f:
        lines = f.readlines()
    out = _parse_lines(lines, out, close_pl, cur_bd, cur_pl)
    out.update(_intake_source(source_bytes))
    return out


def parse_text(families_text, dwg, *, source_bytes=None):
    """Parse families text CONTENT (str) into Intake JSON (§1).

    Used by the DA client after downloading the WorkItem's result file.
    """
    out = {"dwg": dwg, "layers": [], "polylines": [], "inserts": [],
           "faces3d": [], "blockdefs": {}, "geodata": [], "images": [],
           "imageNames": []}
    cur_bd = None
    cur_pl = None

    def close_pl():
        nonlocal cur_pl
        if cur_pl is not None and len(cur_pl["pts"]) >= 2:
            out["polylines"].append(cur_pl)
        cur_pl = None

    result = _parse_lines(families_text.splitlines(), out, close_pl, cur_bd, cur_pl)
    result.update(_intake_source(source_bytes))
    return result


_MTEXT_FORMAT_CODES = ("\\P", "\\p", "\\f", "\\F", "\\H", "\\W", "\\C", "\\c", "\\Q", "\\T", "\\A", "\\L", "\\l", "\\O", "\\o", "\\K", "\\k", "\\S")


def _strip_mtext(s):
    """Drop MTEXT inline formatting ({\\fArial|b0;...} groups keep their text; \\P is a break).
    Mirrors server/dxf_intake._strip_mtext so both extractors emit the same label text."""
    if "\\U+" in s or "\\u+" in s:
        s = re.sub(r"\\[Uu]\+([0-9A-Fa-f]{4})", lambda m: chr(int(m.group(1), 16)), s)
    if "^I" in s:
        s = s.replace("^I", " ")
    if "%%" in s:
        s = re.sub(
            r"%%([dDcCpP%])",
            lambda m: {"d": "\u00b0", "c": "\u00d8", "p": "\u00b1", "%": "%"}[m.group(1).lower()],
            s,
        )
    out = []
    j = 0
    L = len(s)
    while j < L:
        c = s[j]
        if c == "\\" and j + 1 < L:
            code = s[j:j + 2]
            if code in ("\\P", "\\~"):
                out.append(" ")
                j += 2
                continue
            if code in ("\\\\", "\\{", "\\}"):
                out.append(s[j + 1])
                j += 2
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


def _block_point(value, places=3, width=3):
    point = [round(float(v), places) for v in value.split(",")]
    if len(point) != width or not all(math.isfinite(v) for v in point):
        raise ValueError("malformed block point")
    return point


def _block_name(value):
    # Decode only the catalogue framing escapes, with percent LAST so an
    # original literal "%7C" (encoded as "%257C") stays a literal "%7C".
    return value.replace("%7C", "|").replace("%0D", "\r").replace("%0A", "\n").replace("%25", "%")


def _block_child(kind, body, layer):
    child = {"kind": kind, "layer": layer}
    if kind == "LINE":
        a, b = body
        child["pts"] = [_block_point(a), _block_point(b)]
    elif kind == "LWPOLYLINE":
        closed, normal, elevation, points = body
        child.update(closed=bool(int(closed) & 1), nrm=_block_point(normal, 6),
                     elev=round(float(elevation), 3),
                     pts=[_block_point(p, width=2) for p in points.split(";") if p])
        if len(child["pts"]) < 2:
            raise ValueError("LWPOLYLINE needs at least two points")
    elif kind in ("CIRCLE", "ARC"):
        expected = 5 if kind == "ARC" else 3
        if len(body) != expected:
            raise ValueError(f"{kind} body must have {expected} fields")
        child.update(c=_block_point(body[0]), r=round(float(body[1]), 3),
                     nrm=_block_point(body[-1], 6))
        if not math.isfinite(child["r"]) or child["r"] <= 0:
            raise ValueError(f"{kind} radius must be positive")
        if kind == "ARC":
            child.update(start_deg=round(float(body[2]), 6),
                         end_deg=round(float(body[3]), 6))
    elif kind == "TEXT":
        point, height, rotation, value = body
        child.update(pt=_block_point(point), height=round(float(height), 3),
                     rot=round(float(rotation), 6), text=" ".join(value.split())[:512])
    elif kind == "OTHER":
        child["type"], = body
    else:
        raise ValueError("unknown block child kind")
    if "nrm" in child and not any(child["nrm"]):
        raise ValueError("block child normal must not be the zero vector")
    return child


def _parse_lines(lines, out, close_pl, cur_bd, cur_pl):
    # cur_bd / cur_pl are closed over via the enclosing scope trick; re-bind locally
    state = {"bd": cur_bd, "pl": cur_pl}

    def close():
        if state["pl"] is not None and len(state["pl"]["pts"]) >= 2:
            out["polylines"].append(state["pl"])
        state["pl"] = None

    for line in lines:
        line = line.rstrip("\r\n")
        if not line or "|" not in line:
            continue
        tag, rest = line.split("|", 1)
        if tag not in ("PV", "PX", "PXS"):
            close()
        try:
            if tag == "INSUNITS":
                version, _, code = rest.partition("|")
                if version != "1" or "insunits_error" in out:
                    continue
                if not (code.isascii() and code.isdecimal() and len(code) <= 10) or int(code) > 2147483647:
                    out.pop("insunits", None)
                    out["insunits_error"] = "Malformed drawing insertion units."
                    continue
                units = int(code)
                if "insunits" in out and out["insunits"] != units:
                    out.pop("insunits")
                    out["insunits_error"] = "Conflicting drawing insertion units."
                else:
                    out["insunits"] = units
            elif tag == "LAYER":
                out["layers"].append(rest)
            elif tag == "PL":
                layn, cl, el, nrm, hnd = rest.split("|")
                state["pl"] = {"layer": layn, "closed": bool(int(cl) & 1),
                               "_el": float(el),
                               "_nrm": tuple(float(v) for v in nrm.split(",")),
                               "pts": [], "xdata": [], "handle": hnd}
            elif tag == "PV" and state["pl"] is not None:
                x, y = (float(v) for v in rest.split(","))
                w = o2w((x, y, state["pl"]["_el"]), state["pl"]["_nrm"])
                state["pl"]["pts"].append([round(v, 3) for v in w])
            elif tag == "PX" and state["pl"] is not None:
                state["pl"]["xdata"].append({"app": rest, "strings": []})
            elif tag == "PXS" and state["pl"] is not None and state["pl"]["xdata"]:
                state["pl"]["xdata"][-1]["strings"].append(rest)
            elif tag == "LN":
                # LINE as a 2-point open polyline: the frozen §1 shape, no new field.
                layn, p1, p2, hnd = rest.split("|")
                a = [round(float(v), 3) for v in p1.split(",")]
                b = [round(float(v), 3) for v in p2.split(",")]
                out["polylines"].append({"layer": layn, "closed": False, "pts": [a, b],
                                         "xdata": None, "handle": hnd})
            elif tag == "CI":
                # W4g-3: CIRCLE with its handle (ADDITIVE §1 field `circles`);
                # the centre comes in OCS with the normal, like PL vertices.
                layn, cp, r, nrm, hnd = rest.split("|")
                n = tuple(float(v) for v in nrm.split(","))
                w = o2w(tuple(float(v) for v in cp.split(",")), n)
                out.setdefault("circles", []).append({
                    "layer": layn, "c": [round(v, 3) for v in w], "r": round(float(r), 3),
                    "nrm": [round(v, 6) for v in n], "handle": hnd})
            elif tag == "AR":
                # W4g-3: ARC (ADDITIVE §1 field `arcs`); angles arrive in degrees.
                layn, cp, r, a1, a2, nrm, hnd = rest.split("|")
                n = tuple(float(v) for v in nrm.split(","))
                w = o2w(tuple(float(v) for v in cp.split(",")), n)
                out.setdefault("arcs", []).append({
                    "layer": layn, "c": [round(v, 3) for v in w], "r": round(float(r), 3),
                    "start_deg": round(float(a1), 6), "end_deg": round(float(a2), 6),
                    "nrm": [round(v, 6) for v in n], "handle": hnd})
            elif tag == "PW":
                handle, width = rest.split("|")
                if (width != "1" or not handle
                        or any(c not in "0123456789abcdefABCDEF" for c in handle)):
                    raise ValueError("malformed polyline width evidence")
                state.setdefault("polyline_widths", set()).add(handle.upper())
            elif tag == "PWC":
                if rest != "1":
                    raise ValueError("malformed polyline width coverage")
                out["polylineWidthCovered"] = True
            elif tag == "MEC":
                if rest != "1":
                    raise ValueError("malformed member evidence coverage")
                out["memberEvidenceCovered"] = True
            elif tag == "GRC":
                if rest != "1":
                    raise ValueError("malformed group coverage")
                out.setdefault("groups", [])
                out.setdefault("created", [])
            elif tag == "GR":
                handle, name, owner, flags, selectable, raw_members = rest.split("|")
                members = raw_members.split(";") if raw_members else []
                if (not name or any(not h or any(c not in "0123456789abcdefABCDEF" for c in h)
                                    for h in [handle, owner, *members])
                        or len(set(h.upper() for h in members)) != len(members)
                        or int(flags) not in (0, 1) or int(selectable) not in (0, 1)):
                    raise ValueError("malformed group record")
                out.setdefault("groups", []).append({
                    "handle": handle, "name": _block_name(name), "owner": owner,
                    "flags": int(flags), "selectable": int(selectable), "members": members})
            elif tag == "GM":
                member, group = rest.split("|")
                if any(not h or any(c not in "0123456789abcdefABCDEF" for c in h)
                       for h in (member, group)):
                    raise ValueError("malformed group membership")
                out.setdefault("group_memberships", []).append({"member": member, "group": group})
            elif tag == "CA":
                ordinal, handle = rest.split("|")
                if (not ordinal.isascii() or not ordinal.isdecimal()
                        or not handle or any(c not in "0123456789abcdefABCDEF" for c in handle)):
                    raise ValueError("malformed created handoff")
                out.setdefault("created", []).append({"ordinal": int(ordinal), "handle": handle})
            elif tag == "EP":
                hnd, aci, rgb, linetype, lineweight = rest.split("|")
                color = None if rgb == "~" else [int(v) for v in rgb.split(",")]
                if (not hnd or any(v not in "0123456789abcdefABCDEF" for v in hnd)
                        or not linetype or (color is not None and (
                            len(color) != 3 or any(v < 0 or v > 255 for v in color)))):
                    raise ValueError("malformed entity properties")
                # w4g-7b-03s-c R5: the LISP block percent-encodes the
                # linetype name (%25/%7C/%0D/%0A) exactly like a BK block's
                # name; decode it the same way, percent last.
                properties = {"aci": int(aci), "rgb": color,
                              "linetype": _block_name(linetype), "lineweight": int(lineweight)}
                out.setdefault("properties", {})[hnd] = properties
            elif tag == "MS":
                name, textstyle, height, arrow, dogleg, gap, segments = rest.split("|")
                if not all(math.isfinite(float(v)) for v in (height, arrow, dogleg, gap)):
                    raise ValueError("non-finite mleader style scalar")
                out.setdefault("mlstyles", []).append({
                    "name": _block_name(name), "textstyle": _block_name(textstyle),
                    "height": round(float(height), 5), "arrow": round(float(arrow), 5),
                    "dogleg": round(float(dogleg), 5), "gap": round(float(gap), 5),
                    "segments": int(segments)})
            elif tag == "ML":
                (hnd, layer, style, textstyle, height, arrow, dogleg, attachment,
                 vertices, landing, dogleg_dir, textpt, text) = rest.split("|")
                if not all(math.isfinite(float(v)) for v in (height, arrow, dogleg)):
                    raise ValueError("non-finite mleader scalar")
                if not hnd or any(v not in "0123456789abcdefABCDEF" for v in hnd):
                    raise ValueError("malformed mleader handle")
                if not vertices:
                    raise ValueError("mleader needs vertices")
                points = [_block_point(p) for p in vertices.split(";")]
                landing = _block_point(landing)
                # LEADER_LINE holds segment starts; the LEADER landing is
                # the final point in the contract's arrow-to-landing path.
                points.append(landing)
                mleader = {
                    "handle": hnd, "layer": _block_name(layer),
                    "style": _block_name(style), "textstyle": _block_name(textstyle),
                    "height": round(float(height), 5), "arrow": round(float(arrow), 5),
                    "dogleg": round(float(dogleg), 5), "attachment": int(attachment),
                    "pts": points, "landing": landing,
                    "dogleg_dir": _block_point(dogleg_dir), "textpt": _block_point(textpt),
                    "text": _block_name(text)}
                out.setdefault("mleaders", []).append(mleader)
            elif tag == "MLX":
                out["mleaders_unsupported"] = out.get("mleaders_unsupported", 0) + 1
                # The old MLX|1 marker carried only a count.
                if rest and rest != "1":
                    if any(v not in "0123456789abcdefABCDEF" for v in rest):
                        raise ValueError("malformed unsupported mleader handle")
                    out.setdefault("mleaders_unsupported_handles", []).append(rest.upper())
            elif tag == "DM":
                kind, layer, p1, p2, dimline, rotation, style, nrm, measurement, hnd = rest.split("|")
                points = [[round(float(v), 3) for v in p.split(",")]
                          for p in (p1, p2, dimline)]
                n = tuple(float(v) for v in nrm.split(","))
                if any(len(p) != 3 for p in points) or len(n) != 3:
                    raise ValueError("malformed dimension point or normal")
                o2w((0.0, 0.0, 0.0), n)
                if not hnd or any(v not in "0123456789abcdefABCDEF" for v in hnd):
                    raise ValueError("malformed dimension handle")
                normal = [round(v, 6) for v in n]
                if not any(normal):
                    raise ValueError("dimension normal rounds to the zero vector")
                dimension = {
                    "type": kind, "layer": _block_name(layer),
                    "p1": points[0], "p2": points[1], "dimline": points[2],
                    "rotation_deg": round(float(rotation), 6), "style": _block_name(style),
                    "nrm": normal, "measurement": round(float(measurement), 3), "handle": hnd}
                out.setdefault("dimensions", []).append(dimension)
            elif tag == "DS":
                out.setdefault("dimstyles", []).append(_block_name(rest))
            elif tag == "DMX":
                out["dimensions_unsupported"] = out.get("dimensions_unsupported", 0) + 1
            elif tag == "TX":
                # TEXT/MTEXT label (ADDITIVE §1 field `texts`; the value had "|" replaced
                # by a space in the LISP and is capped at 512 chars there).
                et, layn, ip, hnd, tx = rest.split("|", 4)
                x, y = (float(v) for v in ip.split(","))
                tx = " ".join(_strip_mtext(tx).split()) if et == "MTEXT" else " ".join(tx.split())
                if tx:
                    out.setdefault("texts", []).append({"kind": et, "layer": layn,
                                                        "pt": [round(x, 3), round(y, 3)],
                                                        "text": tx, "handle": hnd})
            elif tag == "IN":
                nm, layn, ip, rot, nrm, scl, hnd = rest.split("|")
                n = tuple(float(v) for v in nrm.split(","))
                p = tuple(float(v) for v in ip.split(","))
                w = o2w(p, n)
                out["inserts"].append({
                    "name": nm, "layer": layn,
                    "x": round(w[0], 3), "y": round(w[1], 3), "z": round(w[2], 3),
                    "rot": float(rot), "nrm": [round(v, 6) for v in n],
                    "scale": [float(v) for v in scl.split(",")], "handle": hnd})
            elif tag == "F3":
                parts = rest.split("|")
                layn = parts[0]
                cs = [[float(v) for v in p.split(",")] for p in parts[1:5]]
                out["faces3d"].append({"layer": layn, "pts": cs})
            elif tag == "BD":
                state["bd"] = rest
                out["blockdefs"][state["bd"]] = []
            elif tag == "BDE" and state["bd"]:
                et, pts = rest.split("|", 1)
                out["blockdefs"][state["bd"]].append({
                    "type": et,
                    "pts": [[float(v) for v in p.split(",")] for p in pts.split(";") if p]})
            elif tag == "BK":
                name, base, count, complete = rest.split("|")
                if not name or not base or not count or not complete:
                    raise ValueError("empty field in BK record")
                name = _block_name(name)
                count = int(count)
                if count < 0 or complete not in ("0", "1"):
                    raise ValueError("malformed block count or completeness")
                out.setdefault("blocks", {})[name] = {
                    "base": _block_point(base), "count": count,
                    "complete": complete == "1" and count <= 60, "children": []}
            elif tag == "BKE":
                fields = rest.split("|")
                name = _block_name(fields[0])
                block = out.setdefault("blocks", {}).setdefault(name, {
                    "base": [0.0, 0.0, 0.0], "count": 0,
                    "complete": False, "children": []})
                try:
                    kind, *body, layer = fields[1:]
                    if kind == "OTHER":
                        if not body or body[0] == "":
                            raise ValueError("empty field in BKE record")
                    elif not layer or any(field == "" for field in body):
                        raise ValueError("empty field in BKE record")
                    child = _block_child(kind, body, _block_name(layer))
                except Exception:
                    block["complete"] = False
                    raise
                if kind == "OTHER":
                    block["complete"] = False
                if len(block["children"]) < 60:
                    block["children"].append(child)
                else:
                    block["complete"] = False
            elif tag == "BKEPC":
                if rest != "1":
                    raise ValueError("malformed block property coverage")
            elif tag == "BKEP":
                name, ordinal, aci, linetype, weight, colour = rest.split("|")
                block = out["blocks"][_block_name(name)]
                ordinal = int(ordinal)
                if not 0 <= ordinal < len(block["children"]):
                    raise ValueError("BKEP ordinal must name an existing child")
                rgb = None if colour == "~" else [int(v) for v in colour.split(",")]
                if rgb is not None and (len(rgb) != 3 or any(not 0 <= v <= 255 for v in rgb)):
                    raise ValueError("BKEP true colour must be RGB")
                block["children"][ordinal]["properties"] = {
                    "aci": int(aci), "linetype": _block_name(linetype),
                    "lineweight": int(weight), "rgb": rgb}
            elif tag == "BM":
                fields = rest.split("|")
                handle, kind, normal, bulged, dimension = fields[:5]
                evidence = {}
                normal = _block_point(normal, 6)
                if any(abs(a - b) > 1e-6 for a, b in zip(normal, (0, 0, 1))):
                    evidence["normal"] = normal
                bulges = [float(v) for v in bulged.split(";")]
                if any(bulges):
                    evidence["bulges"] = bulges
                if dimension == "1":
                    evidence["dimensionRef"] = True
                if len(fields) == 6 and fields[5] == "1":
                    evidence["width"] = True
                state.setdefault("member_evidence", {})[handle] = evidence
            elif tag == "BKCAP":
                out["blocksCapped"] = int(rest)
            elif tag == "GEO":
                out["geodata"].append(rest)
            elif tag == "IMG":
                out["images"].append(rest)
            elif tag == "IMGNAME":
                out["imageNames"].append(rest)
        except Exception as e:
            out.setdefault("parseErrors", []).append(f"{tag}: {e}")
    if not any(line.strip() == "GRC|1" for line in lines):
        out.pop("groups", None)
        out.pop("created", None)
    if not any(line.strip() == "BKEPC|1" for line in lines):
        for block in out.get("blocks", {}).values():
            for child in block["children"]:
                child.pop("properties", None)
    close()
    if out.get("memberEvidenceCovered"):
        evidence = state.get("member_evidence", {})
        for field in ("polylines", "circles", "arcs"):
            for entity in out.get(field, []):
                member_evidence = evidence.get(entity["handle"], {})
                if (field == "polylines" and "bulges" in member_evidence
                        and entity.get("_nrm", (0, 0, 1))[2] < 0):
                    # The arbitrary-axis algorithm reflects XY for negative normal Z, reversing bulge sweep.
                    member_evidence = {**member_evidence,
                                       "bulges": [-b for b in member_evidence["bulges"]]}
                entity.update(member_evidence)
    if out.get("polylineWidthCovered"):
        widths = state.get("polyline_widths", set())
        for entity in out["polylines"]:
            if entity["handle"].upper() in widths:
                entity["width"] = True
    for block in out.get("blocks", {}).values():
        if block["count"] <= 60 and len(block["children"]) < block["count"]:
            block["complete"] = False
    # strip parser-internal fields
    for pl in out["polylines"]:
        pl.pop("_el", None)
        pl.pop("_nrm", None)
        if not pl["xdata"]:
            pl["xdata"] = None
    if not out["geodata"]:
        out["geodata"] = ["none"]
    if out.get("parseErrors"):
        print(f"WARN: intake_parse dropped {len(out['parseErrors'])} lines", file=sys.stderr)
    return out
