"""Derive a Solar graph from the Branch records captured by DXF intake v1."""
import copy
import hashlib
import json
import math
import re
from collections import defaultdict
from uuid import UUID

import solar_panel_group_kernel as kernel
from dxf_intake import (
    MAX_LEAF_RECORD_BYTES,
    MAX_LEAF_RECORD_ENTITIES,
    MAX_POINTS_PER_ENTITY,
    _MAX_LEAF_STRING_CHARS,
)
from intake_dxf import MAX_COORDINATE, MAX_POINTS
from solar_design_graph import COLLECTIONS, GraphValidationError
from solar_equipment import FIELDS as EQUIPMENT_FIELDS, _configuration
from solar_project import BRANCH_IMPORT_TOOL, INSTALLATION_DESIGNS, project_validity

TOOL = BRANCH_IMPORT_TOOL
UNAVAILABLE = "BRANCH_RECORDS_UNAVAILABLE"
TYPE_MISSING = "BRANCH_INVERTER_TYPE_MISSING"
PANEL_UNRESOLVED = "BRANCH_STRING_PANEL_UNRESOLVED"
NONEMPTY = "BRANCH_GRAPH_NOT_EMPTY"
L2_UNSUPPORTED = "BRANCH_L2_UNSUPPORTED"

_HANDLE = re.compile(r"[0-9A-Fa-f]{1,32}")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_INVERTER_NUMBER = re.compile(r"([A-Za-z]?)([0-9]{1,7})")
_MPPT = re.compile(r"[A-Za-z]{1,32}")
_CHUNK_MARKER = "LEAF_PANEL_HANDLES_CHUNKED:"
_GROUP_RECORD = "LEAF-PANELGROUP"
_CABLE_HEADER = (1000, 1000, 1005, 1005, 1005)
_TAG_CODES = (1070, 1070, 1070, 1070, 1000, 1070, 1070, 1070)
_ROUTES = {"Start Homerun": "start homerun", "End Homerun": "end homerun"}
_SETTINGS = {
    "PanelLayerContains": "panel_layer_contains",
    "PanelGroupLayer": "panel_group_layer",
    "StringLayer": "string_layer",
    "HomeRunLayer": "home_run_layer",
    "PanelsInSequence": "panels_in_sequence",
    "NumMppt": "num_mppt",
    "StringPerMppt": "strings_per_mppt",
    "OptimizerRatio": "optimizer_ratio",
    "UseL2Collectors": "use_l2_collectors",
    "PanelGroupNumber": "panel_group_number",
    "StringNumber": "string_number",
    "InverterNumber": "inverter_number",
    "MPPTLetter": "mppt_letter",
    "GlobalStringSizingConfirmed": "global_string_sizing_confirmed",
}
_VOC = {
    "VocColdPasses": "passes",
    "VocColdOverrideAccepted": "override_accepted",
    "VocColdSuggestedStringLength": "suggested_string_length",
    "VocColdPerModule": "per_module",
    "VocColdStringVoltage": "string_voltage",
    "VocColdMaxDcVoltage": "max_dc_voltage",
}
_PROJECT = {
    "ProjectName": "name", "ProjectZipCode": "zip_code",
    "ProjectLatitude": "latitude", "ProjectLongitude": "longitude",
    "InstallationDesign": "installation_design",
}
# Branch Data/inverter_database_2026.db, Inverters row for STP 62-US-41.
# DC volts, AC kW, DC kW, uniform MPPT layout (6 trackers, 12 total inputs), SolarEdge flag.
_NAMEPLATE = {"SMA Sunny Tripower CORE1 STP 62-US-41": (1000.0, 62.5, 93.75, (6, 2), False)}


def has_content(graph):
    return any(graph[key] for key in (*COLLECTIONS, "opaque_stores", "orphaned_xdata"))


def _mapping(value):
    if type(value) is not dict or len(value) > MAX_LEAF_RECORD_ENTITIES:
        raise GraphValidationError(UNAVAILABLE)
    return value


def _list(value, *, limit=MAX_LEAF_RECORD_ENTITIES):
    if type(value) is not list or len(value) > limit:
        raise GraphValidationError(UNAVAILABLE)
    return value


def _text(value, *, code=UNAVAILABLE):
    if (type(value) is not str or len(value) > _MAX_LEAF_STRING_CHARS
            or _SURROGATE.search(value)):
        raise GraphValidationError(code)
    return value


def _handle(value, *, code=UNAVAILABLE):
    if type(value) is not str or _HANDLE.fullmatch(value) is None:
        raise GraphValidationError(code)
    return value.upper().lstrip("0") or "0"


def _uint(value, *, code=UNAVAILABLE):
    if type(value) is str and re.fullmatch(r"[0-9]{1,7}", value.strip()):
        value = int(value)
    if type(value) is not int or not 0 <= value <= 1_000_000:
        raise GraphValidationError(code)
    return value


def _finite(value):
    return ((type(value) is int and value.bit_length() <= 64)
            or (type(value) is float and math.isfinite(value)))


def _json_object(value):
    try:
        return _mapping(json.loads(value))
    except (ValueError, RecursionError):
        raise GraphValidationError(UNAVAILABLE) from None


def _record_payload(chunks, byte_count):
    chunks = _list(chunks)
    for chunk in chunks:
        byte_count += len(_text(chunk).encode("utf-8"))
        if byte_count > MAX_LEAF_RECORD_BYTES:
            raise GraphValidationError(UNAVAILABLE)
    return "".join(chunks), byte_count


def _branch_records(intake):
    if type(intake) is not dict or intake.get("leaf_records_error") or intake.get("leaf_records_dropped"):
        raise GraphValidationError(UNAVAILABLE)
    records = _mapping(intake.get("leaf_records"))
    if type(records.get("version")) is not int or records["version"] != 1:
        raise GraphValidationError(UNAVAILABLE)
    objects = _mapping(records.get("objects"))
    properties, byte_count = _record_payload(objects.get("LEAF-PROPERTIES"), 0)
    groups = {}
    for key, chunks in objects.items():
        name, _, source_handle = _text(key).partition(":")
        if name == _GROUP_RECORD:
            handle = _handle(source_handle)
            if handle == "0" or handle in groups:
                raise GraphValidationError(UNAVAILABLE, _GROUP_RECORD)
            groups[handle], byte_count = _record_payload(chunks, byte_count)
    return _list(records.get("entities")), _json_object(properties), groups, byte_count


def _geometry(intake):
    index = {}
    point_count = 0
    for collection in ("polylines", "inserts"):
        for row in _list(intake.get(collection, [])):
            row = _mapping(row)
            if row.get("space") == "paper":
                continue
            points = row.get("pts")
            if collection == "polylines" and type(points) is list:
                point_count += len(points)
                if point_count > MAX_POINTS:
                    raise GraphValidationError(UNAVAILABLE)
            handle = row.get("handle")
            # The intake also gives handle-less entities synthetic L-prefixed names.
            if type(handle) is not str or _HANDLE.fullmatch(handle) is None:
                continue
            handle = _handle(handle)
            if handle in index:
                index[handle] = None
            else:
                index[handle] = (collection, row)
    return index


def _entity(graph, kind, handle, source_handle):
    source_hash = graph["source_hash"]
    raw = hashlib.sha256(f"{source_hash}:{kind}:{handle}".encode()).digest()[:16]
    return {
        "id": f"leaf:{kind}:{UUID(bytes=raw, version=4)}", "kind": kind, "rev": graph["rev"],
        "extra": {}, "validity": {"state": "valid", "reasons": []},
        "provenance": {
            "created_by": TOOL, "created_at": graph["project"]["provenance"]["created_at"],
            "last_writer": TOOL, "source_rev": graph["rev"] - 1, "tool_id": TOOL,
            "source_hash": source_hash, "source_handle": source_handle,
        },
    }


def _fields(app, codes, start=0, *, code=UNAVAILABLE):
    if len(app) < start + len(codes):
        raise GraphValidationError(code)
    values = []
    for index, expected in enumerate(codes, start):
        group_code, value = app[index]
        if group_code != expected:
            raise GraphValidationError(code)
        values.append(value)
    return values


def _index_records(rows, byte_count):
    records = {}
    for row in rows:
        row = _mapping(row)
        app = _mapping(row.get("regapps")).get("LEAF")
        if app is None:
            continue
        app = _list(app)
        for pair in app:
            if type(pair) is not list or len(pair) != 2 or type(pair[0]) is not int:
                raise GraphValidationError(UNAVAILABLE)
            byte_count += len(_text(pair[1]).encode("utf-8")) + 8
            if byte_count > MAX_LEAF_RECORD_BYTES:
                raise GraphValidationError(UNAVAILABLE)
        handle = _handle(row.get("handle"))
        if handle == "0" or handle in records:
            raise GraphValidationError(UNAVAILABLE)
        records[handle] = row, app
    return records


def _plan_index(properties):
    zones = {}
    for zone in _list(properties.get("ElectricalZones") or []):
        zone = _mapping(zone)
        name = _text(zone.get("Name"))
        if name in zones:
            raise GraphValidationError(TYPE_MISSING)
        zones[name] = zone
    plans = {}
    contracts = _mapping(properties.get("DesignContracts") or {})
    remaining = MAX_LEAF_RECORD_ENTITIES
    for name, contract in contracts.items():
        contract = _mapping(contract)
        rows = _list(contract.get("InverterPlans") or [], limit=remaining)
        remaining -= len(rows)
        for plan in rows:
            plan = _mapping(plan)
            key = (_text(plan.get("TypeKey"), code=TYPE_MISSING).upper(),
                   _uint(plan.get("InverterNumber"), code=TYPE_MISSING))
            if key in plans:
                raise GraphValidationError(TYPE_MISSING)
            plans[key] = (name, zones.get(name, {}), contract, plan)
    return zones, plans


def _inverter_identity(row, app):
    type_key, = _fields(app, (1000,), 1, code=TYPE_MISSING)
    type_key = type_key.upper()
    if re.fullmatch(r"[A-Z]", type_key) is None:
        raise GraphValidationError(TYPE_MISSING)
    attribs = _mapping(row.get("attribs"))
    numbers = [value for name, value in attribs.items()
               if type(name) is str and name.casefold() == "number"]
    if len(numbers) != 1:
        raise GraphValidationError(TYPE_MISSING)
    match = _INVERTER_NUMBER.fullmatch(_text(numbers[0], code=TYPE_MISSING).strip())
    if match is None or match[1] and match[1].upper() != type_key:
        raise GraphValidationError(TYPE_MISSING)
    number = _uint(match[2], code=TYPE_MISSING)
    if not number:
        raise GraphValidationError(TYPE_MISSING)
    return type_key, number


def _positive(value):
    return _finite(value) and value > 0


def _zone_module_power(zone, cache):
    response = zone.get("StringSizerResponse")
    if not isinstance(response, str) or not response:
        return None
    if len(response) > MAX_LEAF_RECORD_BYTES:
        raise GraphValidationError(UNAVAILABLE)
    # StringSizerResultForm saves ratio = modules * Pmp / (1000 * count * AC kW).
    if response not in cache:
        cache[response] = _json_object(response).get("pmp")
    pmp = cache[response]
    return pmp if _positive(pmp) else None


def _zone_ac_power(zone, type_key, cache):
    fields = (zone.get("ModulesFor" + type_key), zone.get("InverterCount" + type_key),
              zone.get("DcAcRatio" + type_key))
    if not all(_positive(value) for value in fields):
        return None
    pmp = _zone_module_power(zone, cache)
    if pmp is None:
        return None
    modules, count, ratio = fields
    power = modules * pmp / 1000 / count / ratio
    return round(power, 6) if _positive(power) else None


def _hardware(config, plan, settings, tags):
    mppt = config.get("NumMpptTrackers") or max(
        (tag["mppt_count"] for tag in tags), default=settings["num_mppt"])
    inputs = config.get("TotalDcInputs") or plan.get("StringsPerInverter") or max(
        (tag["mppt_count"] * tag["per_mppt"] for tag in tags),
        default=settings["num_mppt"] * settings["strings_per_mppt"])
    return _uint(mppt, code=TYPE_MISSING), _uint(inputs, code=TYPE_MISSING)


def _update_settings(graph, properties):
    settings, project = graph["settings"], graph["project"]
    for source, dest in _SETTINGS.items():
        if source in properties:
            value = properties[source]
            default = settings[dest]
            if type(default) is str:
                value = _text(value)
            elif type(default) is bool:
                if type(value) is not bool:
                    raise GraphValidationError(UNAVAILABLE)
            elif dest == "optimizer_ratio":
                if not _positive(value):
                    raise GraphValidationError(UNAVAILABLE)
            else:
                value = _uint(value)
            settings[dest] = value
    if settings["use_l2_collectors"]:
        raise GraphValidationError(L2_UNSUPPORTED)
    for source, dest in _VOC.items():
        if source in properties:
            value = properties[source]
            if dest in ("passes", "override_accepted"):
                if type(value) is not bool and not (dest == "passes" and value is None):
                    raise GraphValidationError(UNAVAILABLE)
            elif dest == "suggested_string_length":
                value = _uint(value) if value is not None else None
            elif value is not None and (not _finite(value) or value < 0):
                raise GraphValidationError(UNAVAILABLE)
            settings["voc_cold"][dest] = value
    # Branch saves "" for an unset project name or ZIP and 0, 0 for unset coordinates. Those
    # never replace what Solar settings already holds (the seed form's name and ZIP), so cloud
    # sizing, which needs the ZIP, stays available after the import.
    unset_coordinates = all(properties.get(field, 0) in (0, None)
                            for field in ("ProjectLatitude", "ProjectLongitude"))
    for source, dest in _PROJECT.items():
        if source in properties:
            value = properties[source]
            if dest in ("latitude", "longitude"):
                limit = 90 if dest == "latitude" else 180
                if value is not None and (not _finite(value) or abs(value) > limit):
                    raise GraphValidationError(UNAVAILABLE)
                if unset_coordinates:
                    continue
            else:
                value = _text(value)
                if dest in ("name", "zip_code") and not value.strip():
                    continue
            project[dest] = value
    if project["installation_design"] not in INSTALLATION_DESIGNS:
        raise GraphValidationError(UNAVAILABLE)
    project["validity"] = project_validity(project)
    for entity in (project, settings):
        entity["rev"] = graph["rev"]
        entity["provenance"].update(last_writer=TOOL, source_rev=graph["rev"] - 1, tool_id=TOOL)


def _sizing(app, index):
    if len(app) == index:
        return "", 0.0
    gauge, length = _fields(app, (1000, 1040), index)
    try:
        length = float(length)
    except ValueError:
        raise GraphValidationError(UNAVAILABLE) from None
    if not math.isfinite(length) or length < 0:
        raise GraphValidationError(UNAVAILABLE)
    return gauge, length


def _panel_handles(app):
    count, csv = _fields(app, (1000, 1000), 5, code=PANEL_UNRESOLVED)
    count = _uint(count, code=PANEL_UNRESOLVED)
    index = 7
    if csv.startswith(_CHUNK_MARKER):
        chunks = _uint(csv[len(_CHUNK_MARKER):], code=PANEL_UNRESOLVED)
        if not 0 < chunks <= min(MAX_LEAF_RECORD_ENTITIES, len(app) - index):
            raise GraphValidationError(PANEL_UNRESOLVED)
        values = []
        for offset in range(index, index + chunks):
            value, = _fields(app, (1000,), offset, code=PANEL_UNRESOLVED)
            values.append(value)
        csv = "".join(values)
        index += chunks
    if not 0 < count <= MAX_LEAF_RECORD_ENTITIES or csv.count(",") + 1 != count:
        raise GraphValidationError(PANEL_UNRESOLVED)
    handles = []
    for reference in csv.split(","):
        reference = reference.strip()
        if reference.upper().startswith("LEAFPANELREF:"):
            raise GraphValidationError("BRANCH_INBLOCK_PANEL_REF_UNSUPPORTED")
        handle = _handle(reference, code=PANEL_UNRESOLVED)
        if handle == "0":
            raise GraphValidationError(PANEL_UNRESOLVED)
        handles.append(handle)
    return handles, index


def _xy(point, scale, code):
    if (type(point) not in (tuple, list) or not 2 <= len(point) <= 3
            or not all(_finite(value) and abs(value) <= MAX_COORDINATE for value in point)):
        raise GraphValidationError(code)
    result = [point[0] * scale, point[1] * scale]
    if not all(math.isfinite(value) for value in result):
        raise GraphValidationError(code)
    return result


def _route_points(geometry, handle, scale):
    entry = geometry.get(handle)
    if entry is None or entry[0] != "polylines":
        raise GraphValidationError(UNAVAILABLE, handle)
    points = _list(entry[1].get("pts"), limit=MAX_POINTS_PER_ENTITY)
    if len(points) < 2:
        raise GraphValidationError(UNAVAILABLE, handle)
    return [_xy(point, scale, UNAVAILABLE) for point in points]


def _panel(graph, intake, geometry, handle, member, dimensions):
    entry = geometry.get(handle)
    if entry is None:
        raise GraphValidationError(PANEL_UNRESOLVED, handle)
    collection, outline = entry
    if collection == "inserts":
        try:
            outline = kernel.panel_outline_from_discovery(outline, intake.get("blocks"))
        except kernel.PanelGroupKernelError:
            raise GraphValidationError(PANEL_UNRESOLVED, handle) from None
    points = outline.get("pts")
    if type(points) is not list or not 4 <= len(points) <= 5:
        raise GraphValidationError(PANEL_UNRESOLVED, handle)
    points = [_xy(point, 1.0, PANEL_UNRESOLVED) for point in points]
    if (len(points) == 5 and kernel.v_close(points[0][0], points[-1][0])
            and kernel.v_close(points[0][1], points[-1][1])):
        points.pop()
    design = graph["project"]["installation_design"]
    selected = kernel.panel_from_polyline(outline, design)
    if len(points) != 4 or selected is None:
        raise GraphValidationError(PANEL_UNRESOLVED, handle)
    if dimensions is not None:
        dimensions[handle] = (selected["column_dim"], selected["row_dim"])
    string_id, seq = member
    panel = _entity(graph, "panel", handle, outline["handle"])
    # Validate the outline in drawing units before converting its centre to graph metres.
    scale = graph["project"]["units"]["meters_per_unit"]
    panel.update(frame_ref=None, matrix_cell=None,
                 centre=[sum(point[axis] for point in points) / 4 * scale for axis in (0, 1)],
                 angle=math.degrees(selected["angle"] if design == "Roof" else math.atan2(
                     points[1][1] - points[0][1], points[1][0] - points[0][0])),
                 assignment={"string_ref": string_id, "seq": seq})
    return panel


def _tag(records, handle):
    row, app = records.get(handle, ({}, []))
    if row.get("type") != "MTEXT":
        raise GraphValidationError(UNAVAILABLE, handle)
    mppt, per_mppt, ordinal, number, letter, _, terminal, _ = _fields(app, _TAG_CODES)
    number = _uint(number)
    if number and _MPPT.fullmatch(letter) is None:
        raise GraphValidationError(UNAVAILABLE, handle)
    return {"number": number, "ordinal": _uint(ordinal), "letter": letter.lower(),
            "terminal": _uint(terminal), "mppt_count": _uint(mppt), "per_mppt": _uint(per_mppt)}


def _replay_fields(inverter, geometry, scale, tags, layout, dc_power, is_solaredge, handle):
    z, rotation, insert_scale = geometry.get("z"), geometry.get("rot"), geometry.get("scale")
    if ((z is not None and (not _finite(z) or abs(z) > MAX_COORDINATE))
            or (rotation is not None and not _finite(rotation))
            or (type(insert_scale) is list and not all(_finite(value) for value in insert_scale))):
        raise GraphValidationError(TYPE_MISSING, handle)
    if z is None or rotation is None or type(insert_scale) is not list:
        return None

    # A known catalog layout or agreeing Branch tag fields identify the inputs
    # per tracker. Aggregate tracker and input counts alone do not specify it.
    if layout is None:
        layouts = {(tag["mppt_count"], tag["per_mppt"]) for tag in tags}
        if len(layouts) != 1:
            return None
        layout, = layouts
    mppt, per_mppt = layout
    if (not 1 <= mppt <= 26 or mppt != inverter["mppt_count"] or per_mppt <= 0
            or mppt * per_mppt != inverter["total_dc_inputs"]):
        return None
    fields = {
        "mppt_inputs": {chr(ord("a") + index): per_mppt for index in range(mppt)},
        "max_dc_power_kw": dc_power, "is_solaredge": is_solaredge,
        "position": [*inverter["position"], z * scale], "rotation": math.degrees(rotation),
        "scale": insert_scale.copy(), "block_name": geometry.get("name"), "layer": geometry.get("layer"),
    }
    config = {key: fields[key] if key in fields else inverter[key] for key in EQUIPMENT_FIELDS}
    try:
        _configuration(config)
    except GraphValidationError:
        return None
    return fields


def _inverter(graph, handle, row, geometry, key, plans, configs, tags, scale, pmp_cache):
    type_key, number = key
    zone_name, zone, contract, plan = plans.get(key, (None, {}, {}, {}))
    config = _mapping(configs.get(type_key) or {})
    zone_field = {"A": "InverterModelName", "B": "InverterModelNameB"}.get(type_key)
    model = _text(zone.get(zone_field) or config.get("ModelName"), code=TYPE_MISSING).strip()
    if not model:
        raise GraphValidationError(TYPE_MISSING, handle)
    if config.get("ModelName") != model:
        config = {}
    dc, ac, dc_power, layout, is_solaredge = _NAMEPLATE.get(model, (None, None, None, None, None))
    dc = config.get("MaxDcVoltage") or dc
    if not dc and type_key == "A":
        # This zone field is the voltage used by the Type A cold-Voc check.
        dc = zone.get("VocColdMaxDcVoltage")
    ac = config.get("MaxAcPowerKw") or ac or _zone_ac_power(zone, type_key, pmp_cache)
    if not _positive(dc) or not _positive(ac):
        raise GraphValidationError(TYPE_MISSING, handle)
    branch_is_solaredge = config.get("IsSolarEdge", contract.get("IsSolarEdge"))
    mppt, total = _hardware(config, plan, graph["settings"], tags)
    inverter = _entity(graph, "inverter", handle, row["handle"])
    inverter.update(number=number, type_key=type_key, is_l2=False,
                    position=_xy((geometry.get("x"), geometry.get("y")), scale, UNAVAILABLE),
                    model=model, mppt_count=mppt, total_dc_inputs=total, max_dc_voltage=dc,
                    max_ac_power_kw=ac, is_solaredge=branch_is_solaredge is True, input_assignments=[])
    if plan:
        full_length, full_count, short_length, short_count = (
            _uint(plan.get(field, 0), code=TYPE_MISSING)
            for field in ("FullStringLength", "FullStringCount", "ShortStringLength", "ShortStringCount")
        )
        inverter["extra"]["branch_plan"] = {
            "zone_name": zone_name, "string_count": full_count + short_count,
            "module_count": full_length * full_count + short_length * short_count,
        }
    replay = _replay_fields(inverter, geometry, scale, tags, layout, config.get("MaxDcPowerKw") or dc_power,
                            config.get("IsSolarEdge", contract.get("IsSolarEdge", is_solaredge)), handle)
    return inverter, replay


def _assign_terminals(inverter, strings):
    # Older Branch bulk placement writes terminal 1 on both strings of an MPPT.
    # Keep each explicitly claimed terminal for its first string and allocate
    # duplicates from the remaining positions, in Branch string-number order.
    strings.sort(key=lambda item: (item[1]["ordinal"], item[0]))
    reserved = {(tag["letter"], tag["terminal"] - 1) for _, tag in strings if tag["terminal"]}
    occupied = set()
    next_free = defaultdict(int)
    for string_id, tag in strings:
        letter, terminal = tag["letter"], tag["terminal"] - 1
        if terminal < 0 or (letter, terminal) in occupied:
            terminal = next_free[letter]
            while (letter, terminal) in reserved:
                terminal += 1
            next_free[letter] = terminal + 1
        if (terminal >= inverter["total_dc_inputs"]
                or tag["per_mppt"] and terminal >= tag["per_mppt"]):
            raise GraphValidationError(UNAVAILABLE)
        occupied.add((letter, terminal))
        inverter["input_assignments"].append({
            "string_ref": string_id, "mppt_letter": letter, "input_number": terminal,
            "branch_terminal_number": tag["terminal"],
        })
    if (len(strings) > inverter["total_dc_inputs"]
            or len({letter for letter, _ in occupied}) > inverter["mppt_count"]):
        raise GraphValidationError(UNAVAILABLE)


def _group_payload(payload):
    # The XRecord contains two consecutive JSON objects, the matrix and its group metadata.
    raw = payload.lstrip()
    try:
        matrix, end = json.JSONDecoder().raw_decode(raw)
    except (ValueError, RecursionError):
        raise GraphValidationError(UNAVAILABLE) from None
    return _mapping(matrix), _json_object(raw[end:])


def _group_number(group, key, handle):
    value = group.get(key, 0)
    if not _finite(value) or value < 0:
        raise GraphValidationError(UNAVAILABLE, handle)
    return value


def _add_frames(graph, groups, panels, dimensions, zones, pmp_cache):
    if graph["project"]["installation_design"] != "Ground":
        raise GraphValidationError(UNAVAILABLE, _GROUP_RECORD)
    scale = graph["project"]["units"]["meters_per_unit"]
    inputs = {slot["string_ref"]: (inverter["id"], slot["input_number"])
              for inverter in graph["inverters"] for slot in inverter["input_assignments"]}
    for index, handle in enumerate(sorted(groups)):
        source_matrix, group = _group_payload(groups[handle])
        if group.get("InstallationDesign") != "Ground" or group.get("TrackerHandle") is not None:
            raise GraphValidationError(UNAVAILABLE, handle)
        handles = [_handle(ref) for ref in _list(group.get("PanelHandlesList"))]
        member_handles = set(handles)
        if not handles or len(member_handles) != len(handles) or not member_handles <= panels.keys():
            raise GraphValidationError(UNAVAILABLE, handle)
        rows = [_list(_mapping(row).get("Panels"), limit=10_000)
                for row in _list(source_matrix.get("Rows"), limit=10_000)]
        if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
            raise GraphValidationError(UNAVAILABLE, handle)
        power = _group_number(group, "ModulePowerWatts", handle)
        if not power:
            zone_name = _text(group.get("ElectricalZoneName"))
            power = _zone_module_power(zones.get(zone_name, {}), pmp_cache)
        if power is None:
            raise GraphValidationError(UNAVAILABLE, handle)
        outline_width, outline_height = dimensions[handles[0]]
        # Saved Branch dimensions and the outline fallback describe drawing geometry.
        width = (_group_number(group, "ModuleWidthAlongRow", handle) or outline_width) * scale
        height = (_group_number(group, "ModuleHeightAcrossRow", handle) or outline_height) * scale
        if not _positive(width) or not _positive(height):
            raise GraphValidationError(UNAVAILABLE, handle)
        frame = _entity(graph, "frame", handle, handle)
        frame["provenance"]["branch"] = {
            "schema": "leaf.branch-panelgroup.v1", "source_handle": handle,
            # The seed binds source_hash to the original drawing intake.
            "source_intake_sha256": graph["source_hash"], "group_index": index,
        }
        matrix, assignments = [], {}
        for row_index, row in enumerate(rows):
            cells = []
            for col_index, source_cell in enumerate(row):
                source_cell = _mapping(source_cell)
                code, ref = source_cell.get("Code"), source_cell.get("Id")
                if type(code) is not int or code not in (0, 1):
                    raise GraphValidationError(UNAVAILABLE, handle)
                if code == 0:
                    if ref != "":
                        raise GraphValidationError(UNAVAILABLE, handle)
                    cells.append({"code": "empty", "panel_ref": None, "seq": None,
                                  "inverter_id": None, "string_input_number": None,
                                  "x": 0.0, "y": 0.0, "angle": 0.0})
                    continue
                ref = _handle(ref)
                if ref not in member_handles or panels[ref]["frame_ref"] is not None:
                    raise GraphValidationError(UNAVAILABLE, handle)
                panel = panels[ref]
                panel.update(frame_ref=frame["id"], matrix_cell={"row": row_index, "col": col_index})
                # Branch can save zeroed geometry and legacy sequence/input fields in occupied cells.
                # Use the panel outline and the imported string and inverter links for those values.
                link = panel["assignment"]
                inverter_id, input_number = inputs.get(link["string_ref"], (None, None))
                slot = {"panel_ref": panel["id"], "seq": link["seq"], "inverter_id": inverter_id,
                        "string_input_number": input_number}
                assignments[ref] = {**slot, "string_ref": link["string_ref"]}
                x, y = panel["centre"]
                cells.append({**slot, "code": "panel", "x": x, "y": y, "angle": panel["angle"]})
            matrix.append(cells)
        if assignments.keys() != member_handles:
            raise GraphValidationError(UNAVAILABLE, handle)
        ordered = [assignments[ref] for ref in handles]
        portions = defaultdict(list)
        for assignment in ordered:
            portions[assignment["string_ref"]].append((assignment["seq"], assignment["panel_ref"]))
        frame.update(
            name=f"Branch group {handle}", insertion_point=panels[handles[0]]["centre"].copy(),
            installation_design="Ground", captured_matrix="branch-panelgroup",
            panel_refs=[assignment["panel_ref"] for assignment in ordered],
            module_rows=len(rows), module_columns=len(rows[0]), module_slots=len(rows) * len(rows[0]),
            module_power_watts=power, module_width_along_row=width, module_height_across_row=height,
            electrical_zone_ref=None, matrix=matrix, panel_assignments=ordered,
            sequences=[{"string_ref": ref, "ordered_panel_refs": [panel for _, panel in sorted(portion)]}
                       for ref, portion in portions.items()],
        )
        graph["frames"].append(frame)
    if any(panel["frame_ref"] is None for panel in panels.values()):
        raise GraphValidationError(UNAVAILABLE, _GROUP_RECORD)


def derive_branch_design(graph, source_intake):
    """Return an isolated next graph for a checked, empty parent and its stored intake.

    Panels enter through the saved string membership lists. When panel groups
    are present, their saved matrices must account for all of those panels.
    """
    if has_content(graph):
        raise GraphValidationError(NONEMPTY)
    rows, properties, groups, byte_count = _branch_records(source_intake)
    if (properties.get("UseL2Collectors") is True or any(properties.get(field) for field in (
            "L1ToL2Assignments", "L1ToL2InputAssignments", "StringToL1CombinerAssignments"))):
        raise GraphValidationError(L2_UNSUPPORTED)
    result = copy.deepcopy(graph)
    result["parent_rev"], result["rev"] = graph["rev"], graph["rev"] + 1
    _update_settings(result, properties)
    scale = result["project"]["units"]["meters_per_unit"]
    geometry = _geometry(source_intake)
    records = _index_records(rows, byte_count)
    block_names = {"inverter", _text(properties.get("InverterBlock") or "Inverter").casefold()}
    inverter_rows, strings, routes = {}, [], []
    for handle in sorted(records):
        row, app = records[handle]
        kind = row.get("type")
        if kind == "INSERT":
            if any(code == 1000 and value.upper() in ("L2", "FIXED_L2") for code, value in app):
                raise GraphValidationError(L2_UNSUPPORTED)
            entry = geometry.get(handle)
            if (entry is not None and entry[0] == "inserts"
                    and _text(entry[1].get("name")).casefold() in block_names):
                inverter_rows[handle] = (row, entry[1], _inverter_identity(row, app))
        elif kind in ("LWPOLYLINE", "POLYLINE") and app and app[0][0] == 1000:
            marker = app[0][1]
            if marker == "String":
                strings.append((handle, row, app))
            elif marker in _ROUTES:
                routes.append((handle, row, app))
            elif marker == "Feeder":
                raise GraphValidationError(L2_UNSUPPORTED)
    if not strings:
        raise GraphValidationError(UNAVAILABLE)

    members, duplicate_handles, used_tags = {}, set(), set()
    strings_by_handle = {}
    string_tags = {}
    for handle, row, app in strings:
        panel_handles, sizing_index = _panel_handles(app)
        _, circuit, from_handle, to_handle, tag_handle = _fields(app, _CABLE_HEADER)
        gauge, length = _sizing(app, sizing_index)
        tag_handle = _handle(tag_handle)
        if tag_handle in used_tags:
            raise GraphValidationError(UNAVAILABLE, tag_handle)
        used_tags.add(tag_handle)
        tag = _tag(records, tag_handle)
        string = _entity(result, "string", handle, row["handle"])
        for seq, panel_handle in enumerate(panel_handles):
            if panel_handle in members:
                duplicate_handles.add(panel_handle)
            members[panel_handle] = (string["id"], seq)
        string["extra"]["branch"] = {
            "from_handle": _handle(from_handle), "to_handle": _handle(to_handle),
            "tag_handle": tag_handle, "string_number": tag["ordinal"],
        }
        string.update(circuit_tag=circuit, circuit_kind="String", module_count=len(panel_handles),
                      tag_text_ref=None, wire_gauge=gauge, length_ft=length,
                      route=_route_points(geometry, handle, scale), inverter_ref=None)
        strings_by_handle[handle] = string, panel_handles
        string_tags[handle] = tag
    if duplicate_handles:
        raise GraphValidationError("BRANCH_DUPLICATE_STRING_MEMBERSHIP", ",".join(sorted(duplicate_handles)))

    dimensions = {} if groups else None
    panels = {handle: _panel(result, source_intake, geometry, handle, members[handle], dimensions)
              for handle in sorted(members)}
    result["panels"] = list(panels.values())
    for string, panel_handles in strings_by_handle.values():
        refs = [panels[handle]["id"] for handle in panel_handles]
        string.update(ordered_panel_refs=refs, from_ref=refs[0], to_ref=refs[-1])
        result["strings"].append(string)

    by_number = defaultdict(list)
    for handle, (_, _, (_, number)) in inverter_rows.items():
        by_number[number].append(handle)
    route_targets, route_keys, resolved_routes = {}, set(), []
    for handle, row, app in routes:
        marker, circuit, source, target, label = _fields(app, _CABLE_HEADER)
        source, target = _handle(source), _handle(target)
        if target not in inverter_rows:
            raise GraphValidationError(TYPE_MISSING, target)
        if (source not in strings_by_handle
                or route_targets.setdefault(source, target) != target
                or string_tags[source]["number"] != inverter_rows[target][2][1]):
            raise GraphValidationError(UNAVAILABLE, handle)
        string = strings_by_handle[source][0]
        key = (source, marker)
        if (key in route_keys or circuit != string["circuit_tag"]
                or _handle(label) != string["extra"]["branch"]["tag_handle"]):
            raise GraphValidationError(UNAVAILABLE, handle)
        route_keys.add(key)
        resolved_routes.append((handle, row["handle"], app, marker, string["id"], target))

    assignments = defaultdict(list)
    for handle, tag in string_tags.items():
        if not tag["number"]:
            continue
        target = route_targets.get(handle)
        if target is None:
            candidates = by_number[tag["number"]]
            if len(candidates) != 1:
                raise GraphValidationError(TYPE_MISSING, handle)
            target = candidates[0]
        assignments[target].append((strings_by_handle[handle][0], tag))
    zones, plans = _plan_index(properties)
    configs = _mapping(properties.get("InverterTypes") or {})
    inverter_ids, pmp_cache = {}, {}
    replay_fields = {}
    for handle, (row, insert, key) in inverter_rows.items():
        assigned = assignments[handle]
        inverter, replay = _inverter(result, handle, row, insert, key, plans, configs,
                                     [tag for _, tag in assigned], scale, pmp_cache)
        _assign_terminals(inverter, [(string["id"], tag) for string, tag in assigned])
        for string, _ in assigned:
            string["inverter_ref"] = inverter["id"]
        inverter_ids[handle] = inverter["id"]
        result["inverters"].append(inverter)
        if replay is not None and all(
                slot["input_number"] < replay["mppt_inputs"].get(slot["mppt_letter"], 0)
                for slot in inverter["input_assignments"]):
            replay_fields[inverter["id"]] = replay
    # Equipment replay loads every inverter together. Keep the original records
    # and terminal fields when the complete configuration cannot be replayed.
    if replay_fields and len(replay_fields) == len(result["inverters"]):
        requests = []
        for inverter in result["inverters"]:
            inverter.update(replay_fields[inverter["id"]])
            for slot in inverter["input_assignments"]:
                del slot["branch_terminal_number"]
                requests.append({**slot, "inverter_ref": inverter["id"]})
        for handle, (string, _) in strings_by_handle.items():
            string["provenance"]["branch_terminal_number"] = string_tags[handle]["terminal"]
        result["extra"]["equipment"] = {"assignment_requests": requests}

    if groups:
        _add_frames(result, groups, panels, dimensions, zones, pmp_cache)

    for handle, source_handle, app, marker, string_id, target in resolved_routes:
        _fields(app, (1000, 1000), 5)
        gauge, length = _sizing(app, 7)
        route = _entity(result, "route", handle, source_handle)
        route.update(route_kind=_ROUTES[marker], points=_route_points(geometry, handle, scale),
                     from_ref=string_id, to_ref=inverter_ids[target], wire_gauge=gauge,
                     length_ft=length, point_units="m", length_units="ft")
        result["routes"].append(route)
    return result
