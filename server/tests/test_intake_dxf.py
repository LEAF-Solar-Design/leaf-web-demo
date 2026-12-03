"""W4g-1: intake JSON -> DXF, the inverse of dxf_intake over the intake subset.

Pins: the round trip parse(emit(intake)) reproduces layers and polylines
exactly on the shipped demo intake (2,345 polylines) and on a mixed-z
polyline (classic POLYLINE path); handles are kept verbatim when real and
replaced uniquely when synthetic; every malformed shape is refused before a
byte is emitted; a control character in a layer or text is refused (a newline
would inject entities into the pair grammar).

Run:  cd server && python -m pytest tests/test_intake_dxf.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import dxf_intake  # noqa: E402
import intake_dxf  # noqa: E402

DEMO_INTAKE = SERVER_DIR.parent / "data" / "rooftop_demo.intake.json"


def _subset(intake):
    return {"layers": intake["layers"], "polylines": intake["polylines"]}


def _roundtrip(intake):
    data = intake_dxf.intake_to_dxf(intake)
    return dxf_intake.parse_dxf_bytes(data, source_name=intake.get("dwg", "x")), data


def _entity_bytes(data):
    return data.split(b"0\nSECTION\n2\nENTITIES\n", 1)[1].split(b"0\nENDSEC\n", 1)[0]


@pytest.mark.parametrize(("sheets", "model_layout"), [
    ([("Roof Plan", None)], None),
    ([("Electrical Sheet", "0")], "Model"),
    ([("North Roof", None), ("South Roof", "0")], "MODEL"),
])
def test_named_sheets_without_paper_flag_keep_model_only_count(sheets, model_layout):
    import tool_loader

    def insert(handle, x, layout, flag=None):
        fields = ["0", "INSERT", "5", handle, "8", "PV", "2", "Panel",
                  "10", str(x), "20", "1"]
        if flag is not None:
            fields.extend(["67", flag])
        if layout is not None:
            fields.extend(["410", layout])
        return fields

    fields = [
        "0", "SECTION", "2", "BLOCKS",
        "0", "BLOCK", "2", "Panel", "10", "0", "20", "0",
        "0", "LWPOLYLINE", "8", "0", "90", "4", "70", "1",
        "10", "0", "20", "0", "10", "0.25", "20", "0",
        "10", "0.25", "20", "0.25", "10", "0", "20", "0.25",
        "0", "ENDBLK", "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES", *insert("A", 1, model_layout),
    ]
    for index, (sheet, flag) in enumerate(sheets, start=1):
        fields.extend(insert(f"{10 + index:X}", index + 1, sheet, flag))
    fields.extend(["0", "ENDSEC", "0", "EOF"])
    intake = dxf_intake.parse_dxf_bytes(("\n".join(fields) + "\n").encode())

    registry = json.loads((SERVER_DIR.parent / "engine" / "registry.json").read_text())
    tool = next(tool for tool in registry["tools"] if tool["name"] == "count-modules")
    reopened, _ = _roundtrip(intake)
    for drawing in (intake, reopened):
        assert "space" not in drawing["inserts"][0]
        paper = [(entity.get("space"), entity.get("layout")) for entity in drawing["inserts"][1:]]
        assert paper == [("paper", sheet) for sheet, _ in sheets]
        params = {"region": [0, 0, 10, 10]}
        listing = tool_loader.run_tool_dynamic(tool, drawing, {}, aps_live=False)
        assert listing["error"] is None
        selected, = listing["result"]["sets"]
        params["set_id"] = selected["set_id"]
        count = tool_loader.run_tool_dynamic(tool, drawing, params, aps_live=False)
        assert count["error"] is None
        assert count["result"]["count"] == 1
        assert count["overlay"]["highlight_handles"] == ["A"]


@pytest.mark.parametrize(("entity_type", "geometry", "layout", "paper_flag", "kept_layout"), [
    ("LINE", ["10", "0", "20", "0", "11", "1", "21", "0"], "X" * 256, [], None),
    ("TEXT", ["10", "0", "20", "0", "40", "2", "1", "Note"], "Roof\x00Plan", [], None),
    ("LWPOLYLINE", ["90", "2", "10", "0", "20", "0", "10", "1", "20", "0"],
     "Roof\x7fPlan", ["67", "1"], None),
    ("LINE", ["10", "0", "20", "0", "11", "1", "21", "0"], "É" * 255, [], "É" * 255),
    ("TEXT", ["10", "0", "20", "0", "40", "2", "1", "Note"], "Roof Notes", [], "Roof Notes"),
    ("TEXT", ["10", "0", "20", "0", "40", "2", "1", "Note"], "", ["67", "1"], None),
], ids=["too-long", "nul", "del", "unicode-boundary", "ordinary", "empty"])
def test_paper_entity_keeps_only_a_writable_layout_name(entity_type, geometry, layout, paper_flag, kept_layout):
    fields = ["0", "SECTION", "2", "ENTITIES", "0", entity_type, "5", "A", "8", "Roof",
              *paper_flag, "410", layout, *geometry, "0", "ENDSEC", "0", "EOF"]
    intake = dxf_intake.parse_dxf_bytes(("\n".join(fields) + "\n").encode())
    reopened, _ = _roundtrip(intake)
    collection = "texts" if entity_type == "TEXT" else "polylines"
    for drawing in (intake, reopened):
        entity, = drawing[collection]
        assert entity["handle"] == "A"
        assert entity["space"] == "paper"
        if kept_layout is None:
            assert "layout" not in entity
        else:
            assert entity["layout"] == kept_layout


@pytest.mark.parametrize(("layout", "in_model"), [("Model", True), ("MODEL", True), ("Roof Notes", False)])
def test_multileader_uses_the_same_layout_classification(layout, in_model):
    intake = {"layers": ["0"], "polylines": [], "mleaders": [{
        "handle": "B", "layer": "0", "style": "Standard", "textstyle": "Standard",
        "pts": [[0, 0, 0], [5, 4, 0]], "landing": [5, 4, 0], "dogleg_dir": [1, 0, 0],
        "textpt": [5.45, 4.09, 0], "height": 0.18, "arrow": 0.18, "dogleg": 0.36,
        "attachment": 1, "text": "Valve",
    }], "mlstyles": [{"name": "Standard", "textstyle": "Standard", "segments": 1,
                     "height": 0.18, "arrow": 0.18, "dogleg": 0.36, "gap": 0.09}]}
    data = intake_dxf.intake_to_dxf(intake)
    model_field = b"67\n0\n410\nModel\n"
    assert _entity_bytes(data).count(model_field) == 1
    data = data.replace(model_field, f"67\n0\n410\n{layout}\n".encode(), 1)
    reopened = dxf_intake.parse_dxf_bytes(data)
    assert [leader["handle"] for leader in reopened.get("mleaders", [])] == (["B"] if in_model else [])


def test_block_multileader_rebinds_definition_and_keeps_exact_placement():
    landing = [5.001231, 4.009842, 0.0]
    line = [[0.123456, 0.654321, 0.0]]
    content = {"name": "Survey", "extrusion": [0.0, 0.0, 1.0],
               "insert": [5.451234, 4.091234, 0.0], "scale": [2.0, 2.0, 1.0],
               "rotation": 0.642315, "color": -1056964608, "connection": 1,
               "scale_override": [1.0, 1.0, 1.0], "rotation_override": 0.0,
               "color_override": -1056964608, "override_flags": 2147483647, "matrix": []}
    leader = {"handle": "B", "layer": "0", "style": "Standard",
              "pts": line + [landing], "landing": landing, "dogleg_dir": [1.0, 0.0, 0.0],
              "height": 0.18, "arrow": 0.18, "dogleg": 0.3600123,
              "block_content": content}
    leader["leader_geometry"] = {
        "base": [5.3612433, 4.009842, 0.0],
        "roots": [{**{key: leader[key] for key in ("landing", "dogleg_dir", "dogleg")},
                   "has_landing": 1, "has_dogleg": 1, "attachment_direction": 0, "lines": [line]}],
    }
    intake = {"layers": ["0"], "polylines": [], "mleaders": [leader],
              "mlstyles": [{"name": "Standard", "textstyle": "Standard", "segments": 1,
                            "height": 0.18, "arrow": 0.18, "dogleg": 0.36, "gap": 0.09}],
              "blocks": {"Survey": {"base": [0, 0, 0], "children": [], "complete": True}}}
    reopened, data = _roundtrip(intake)
    assert reopened["mleaders"] == [leader]
    assert not reopened.get("inserts")
    assert "Survey" in reopened["blocks"]
    entity = _entity_bytes(data)
    handle = entity.split(b"\n344\n", 1)[1].split(b"\n", 1)[0]
    assert b"\n296\n1\n341\n" + handle + b"\n" in entity
    unresolved = data.replace(b"\n344\n" + handle + b"\n", b"\n344\nFFFF\n", 1)
    rejected = dxf_intake.parse_dxf_bytes(unresolved)
    assert not rejected.get("mleaders")
    assert rejected["mleaders_unsupported_handles"] == ["B"]
    content["name"] = "Missing"
    with pytest.raises(intake_dxf.IntakeDxfError, match="unresolved or incomplete callout block"):
        intake_dxf.intake_to_dxf(intake)


def _bulged_square(bulges):
    return {"layers": ["A"], "polylines": [
        {"layer": "A", "closed": True, "handle": "10", "xdata": None,
         "pts": [[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0]],
         "bulges": bulges}]}


def test_bulged_polyline_round_trips_with_42_after_its_vertex():
    intake = _bulged_square([1, 0, 0, 0])
    back, data = _roundtrip(intake)
    lines = _entity_bytes(data).decode().splitlines()
    pairs = list(zip(lines[::2], lines[1::2]))
    assert [p for p in pairs if p[0] == "42"] == [("42", "1.0")]
    first = pairs.index(("10", "0.0"))
    assert pairs[first:first + 3] == [("10", "0.0"), ("20", "0.0"), ("42", "1.0")]
    assert back["polylines"][0]["bulges"] == [1.0, 0.0, 0.0, 0.0]
    assert _subset(back) == _subset(intake)


def test_sparse_bulge_after_third_vertex_keeps_its_index():
    data = (b"0\nSECTION\n2\nENTITIES\n0\nLWPOLYLINE\n5\n10\n8\nA\n"
            b"90\n4\n70\n1\n10\n0\n20\n0\n10\n10\n20\n0\n"
            b"10\n10\n20\n10\n42\n0.5\n10\n0\n20\n10\n"
            b"0\nENDSEC\n0\nEOF\n")
    back = dxf_intake.parse_dxf_bytes(data)
    assert back["polylines"][0]["bulges"] == [0.0, 0.0, 0.5, 0.0]


def test_sparse_bulge_after_last_vertex_of_closed_polyline_keeps_its_index():
    data = (b"0\nSECTION\n2\nENTITIES\n0\nLWPOLYLINE\n5\n10\n8\nA\n"
            b"90\n4\n70\n1\n10\n0\n20\n0\n10\n10\n20\n0\n"
            b"10\n10\n20\n10\n10\n0\n20\n10\n42\n-0.5\n"
            b"0\nENDSEC\n0\nEOF\n")
    back = dxf_intake.parse_dxf_bytes(data)
    assert back["polylines"][0]["closed"] is True
    assert back["polylines"][0]["bulges"] == [0.0, 0.0, 0.0, -0.5]


def test_zero_bulges_emit_no_groups_and_parse_as_absent():
    back, data = _roundtrip(_bulged_square([0, 0, 0, 0]))
    assert b"\n42\n" not in _entity_bytes(data)
    assert "bulges" not in back["polylines"][0]


def test_inspection_bulge_flag_emits_no_groups_and_parses_as_absent():
    back, data = _roundtrip(_bulged_square([1]))
    assert b"\n42\n" not in _entity_bytes(data)
    assert "bulges" not in back["polylines"][0]


@pytest.mark.parametrize("bulges", [None, (1, 0, 0, 0),
    ["1"], [float("nan")], [float("inf")],
    ["1", 0, 0, 0], [float("nan"), 0, 0, 0], [float("inf"), 0, 0, 0]])
def test_invalid_bulges_are_refused_with_the_field_named(bulges):
    with pytest.raises(intake_dxf.IntakeDxfError, match=r"polylines\[0\]\.bulges"):
        intake_dxf.intake_to_dxf(_bulged_square(bulges))


def test_mixed_z_polyline_cannot_carry_bulges():
    intake = _bulged_square([1, 0, 0, 0])
    intake["polylines"][0]["pts"][1][2] = 2
    back, data = _roundtrip(intake)
    assert b"\nPOLYLINE\n" in data
    assert b"\n42\n" not in _entity_bytes(data)
    assert "bulges" not in back["polylines"][0]


def _polyline_with_normal(normal, pts, bulges=None, closed=False):
    poly = {"layer": "A", "closed": closed, "handle": "2A", "xdata": None,
            "pts": pts, "normal": normal}
    if bulges is not None:
        poly["bulges"] = bulges
    return {"layers": ["A"], "polylines": [poly]}


# w4g-lwpolyline-wcs: re-pinned from the old (mistaken) OCS-round-trip
# fixture, which kept `pts` as OCS and merely carried the normal along
# (PR #1182). The intake contract is now WCS `pts` with an informational
# `normal`; server/intake_dxf.py applies the exact inverse (_wcs_to_ocs) to
# recover the OCS bytes, and a reflected normal (z < 0) undoes the bulge
# sign flip dxf_intake.py's parser applies on the way in.
def test_lwpolyline_normal_reflected_recovers_ocs_points_and_flips_bulge_back():
    intake = _polyline_with_normal([0.0, 0.0, -1.0],
                                    [[0.0, 0.0, -3.0], [-2.0, 0.0, -3.0]],
                                    bulges=[-1.0, 0.0])
    back, data = _roundtrip(intake)
    lines = data.decode().splitlines()
    pairs = list(zip(lines[::2], lines[1::2]))
    elevation = pairs.index(("38", "3.0"))
    assert pairs[elevation:elevation + 6] == [
        ("38", "3.0"), ("210", "0.0"), ("220", "0.0"), ("230", "-1.0"),
        ("10", "0.0"), ("20", "0.0")]
    assert ("42", "1.0") in pairs
    assert ("0", "LWPOLYLINE") in pairs
    assert ("0", "POLYLINE") not in pairs
    assert back["polylines"][0]["pts"] == intake["polylines"][0]["pts"]
    assert back["polylines"][0]["normal"] == [0.0, 0.0, -1.0]
    assert back["polylines"][0]["bulges"] == [-1.0, 0.0]


def test_lwpolyline_normal_tilted_recovers_ocs_points_within_tolerance():
    # The spec's own hand-derived numbers (normal (0, 0.6, 0.8)); the
    # arithmetic is floating point, so compare with a bounded tolerance,
    # never byte equality.
    pts = [[0.0, 1.8, 2.4], [-2.0, 1.8, 2.4], [-2.0, 0.2, 3.6]]
    intake = _polyline_with_normal([0.0, 0.6, 0.8], pts, bulges=[1.0, 0.0, 0.0])
    back, data = _roundtrip(intake)
    lines = data.decode().splitlines()
    pairs = list(zip(lines[::2], lines[1::2]))
    assert ("0", "LWPOLYLINE") in pairs
    assert ("0", "POLYLINE") not in pairs
    for got, want in zip(back["polylines"][0]["pts"], pts):
        assert got == pytest.approx(want, abs=1e-9)
    assert back["polylines"][0]["normal"] == pytest.approx([0.0, 0.6, 0.8], abs=1e-6)
    # A tilted (positive z) normal does not flip bulge sign.
    assert back["polylines"][0]["bulges"] == pytest.approx([1.0, 0.0, 0.0])


@pytest.mark.parametrize("mixed_z", [False, True])
@pytest.mark.parametrize("normal", [[0, 0, 1], [1e-6, 0, 1], [0, 0, 1.0000005]])
def test_default_polyline_normal_emits_identical_bytes_to_absent_normal(normal, mixed_z):
    pts = [[2, 3, 4], [12, 3, 4], [12, 13, 4], [2, 13, 4]]
    intake = _polyline_with_normal(normal, pts, closed=True)
    if mixed_z:
        intake["polylines"][0]["pts"][1][2] = 5
    with_normal = intake_dxf.intake_to_dxf(intake)
    del intake["polylines"][0]["normal"]
    assert intake_dxf.intake_to_dxf(intake) == with_normal
    assert b"\n210\n" not in with_normal
    assert b"\n220\n" not in with_normal
    assert b"\n230\n" not in with_normal


# w4g-classic-polyline-ocs: the writer still emits 210 on a mixed-z (3D)
# POLYLINE header informationally, but a 3D polyline (flag 70 bit 8) never
# reads 210 back on parse, so the round trip drops `normal` and keeps pts
# and closed exactly as given.
def test_mixed_z_polyline_normal_is_on_header_but_never_read_back():
    pts = [[2, 3, 4], [12, 3, 4], [12, 13, 4], [2, 13, 4]]
    pts[1][2] = 5
    intake = _polyline_with_normal([0, 1, 0], pts, closed=True)
    back, data = _roundtrip(intake)
    lines = data.decode().splitlines()
    pairs = list(zip(lines[::2], lines[1::2]))
    header = pairs[pairs.index(("0", "POLYLINE")):pairs.index(("0", "VERTEX"))]
    assert header[-3:] == [("210", "0.0"), ("220", "1.0"), ("230", "0.0")]
    assert [p for p in pairs if p[0] in ("210", "220", "230")] == header[-3:]
    assert "normal" not in back["polylines"][0]
    assert back["polylines"][0]["pts"] == pts
    assert back["polylines"][0]["closed"] is True


@pytest.mark.parametrize("normal", [
    [0, 1], ["a", 0, 1], [0, 0, float("nan")],
    [0, 0, float("inf")], [False, 0, 1], None, (0, 0, -1)])
def test_malformed_polyline_normal_is_refused_with_handle(normal):
    with pytest.raises(intake_dxf.IntakeDxfError, match=r"handle '2A': normal"):
        intake_dxf.intake_to_dxf(_polyline_with_normal(
            normal, [[0, 0, 0], [1, 0, 0]]))


# w4g-lwpolyline-wcs-c finding 3: the reader already refuses a zero normal
# before building any point; the writer divided by it instead. A zero
# normal is not within the writer's own 1e-6 tolerance of +Z, so it survives
# to the OCS projection and must be refused there, with the same message
# shape as a malformed normal.
def test_zero_polyline_normal_is_refused_with_handle():
    with pytest.raises(intake_dxf.IntakeDxfError, match=r"handle '2A': normal must not be the zero vector"):
        intake_dxf.intake_to_dxf(_polyline_with_normal(
            [0.0, 0.0, 0.0], [[0, 0, 0], [1, 0, 0]]))


def test_demo_intake_round_trips_exactly():
    intake = json.loads(DEMO_INTAKE.read_text(encoding="utf-8"))
    back, data = _roundtrip(intake)
    assert back["layers"] == intake["layers"]
    assert back["polylines"] == intake["polylines"]
    assert len(intake["polylines"]) > 2000  # the real thing, not a toy
    # Real handles travel verbatim as group 5.
    assert b"\n5\n9462\n" in data


def test_synthetic_handles_become_unique_hex_above_the_real_ones():
    intake = {"layers": ["A"], "polylines": [
        {"layer": "A", "closed": True, "pts": [[0, 0, 0], [1, 0, 0], [1, 1, 0]], "xdata": None, "handle": "L1"},
        {"layer": "A", "closed": False, "pts": [[0, 0, 0], [2, 2, 0]], "xdata": None, "handle": "1F"},
        {"layer": "A", "closed": False, "pts": [[0, 0, 0], [3, 3, 0]], "xdata": None, "handle": ""},
    ]}
    back, data = _roundtrip(intake)
    handles = [p["handle"] for p in back["polylines"]]
    assert handles[1] == "1F"
    assert handles[0] != handles[2]
    assert all(int(h, 16) > 0xFF for h in (handles[0], handles[2]))
    assert len(set(handles)) == 3
    # Geometry and layers unchanged by the handle swap.
    assert [p["pts"] for p in back["polylines"]] == [p["pts"] for p in intake["polylines"]]


def test_properties_round_trip_62_6_370_and_are_absent_for_an_untouched_entity():
    # W4g-7b-03s: colour/linetype/lineweight travel through 62/6/370 (rgb,
    # when present, also travels through 420 as of w4g-7b-03s-d D2; the
    # write contract itself only ever sets an ACI, never rgb) and only for a
    # handle `properties` actually names; an untouched entity carries none
    # of the four groups, so it round-trips with no `properties` entry.
    intake = {"layers": ["A"], "polylines": [
        {"layer": "A", "closed": False, "pts": [[0, 0, 0], [1, 0, 0]], "xdata": None, "handle": "10"},
        {"layer": "A", "closed": False, "pts": [[0, 0, 0], [2, 0, 0]], "xdata": None, "handle": "11"},
    ], "properties": {"10": {"aci": 1, "rgb": None, "linetype": "Continuous", "lineweight": 25}}}
    back, data = _roundtrip(intake)
    assert b"\n62\n1\n" in data and b"\n6\nContinuous\n" in data and b"\n370\n25\n" in data
    assert b"\n420\n" not in data
    assert back["properties"] == {"10": {"aci": 1, "rgb": None, "linetype": "Continuous", "lineweight": 25}}
    assert "11" not in back["properties"]


def test_true_colour_rgb_round_trips_through_420():
    # w4g-7b-03s-d D2: a record carrying a non-null rgb emits 420 (immediately
    # after 62), and the reader's own 420 -> rgb mapping reads it back.
    intake = {"layers": ["A"], "polylines": [
        {"layer": "A", "closed": False, "pts": [[0, 0, 0], [1, 0, 0]], "xdata": None, "handle": "10"},
    ], "properties": {"10": {"aci": 1, "rgb": [10, 20, 30], "linetype": "ByLayer", "lineweight": -1}}}
    back, data = _roundtrip(intake)
    assert b"\n420\n660510\n" in data
    assert data.index(b"\n420\n") > data.index(b"\n62\n1\n")
    assert back["properties"]["10"] == {"aci": 1, "rgb": [10, 20, 30], "linetype": "ByLayer", "lineweight": -1}


def test_negative_62_is_the_layer_off_flag_and_stores_its_magnitude():
    # w4g-7b-03s-d D1: a negative colour is AutoCAD's "layer off" flag; the
    # ACI the entity actually carries is the magnitude.
    text = "\n".join([
        "0", "SECTION", "2", "ENTITIES",
        "0", "LINE", "8", "0",
        "10", "0.0", "20", "0.0", "30", "0.0",
        "11", "1.0", "21", "0.0", "31", "0.0",
        "62", "-7", "5", "3B",
        "0", "ENDSEC", "0", "EOF", "",
    ])
    out = dxf_intake.parse_dxf_bytes(text.encode("utf-8"))
    assert out["properties"]["3B"]["aci"] == 7
    assert "propertiesDropped" not in out


def test_out_of_range_62_and_370_are_dropped_and_counted():
    # w4g-7b-03s-d D1: a value the writer would refuse (intake_dxf's 0..256
    # aci bound, its lineweight enumeration) is never stored; it is dropped
    # (reads as absent/default) and counted in propertiesDropped so an
    # uploaded DXF carrying either never becomes unopenable on its own next
    # intake_to_dxf leg.
    text = "\n".join([
        "0", "SECTION", "2", "ENTITIES",
        "0", "LINE", "8", "0",
        "10", "0.0", "20", "0.0", "30", "0.0",
        "11", "1.0", "21", "0.0", "31", "0.0",
        "62", "300", "370", "26", "5", "3B",
        "0", "ENDSEC", "0", "EOF", "",
    ])
    out = dxf_intake.parse_dxf_bytes(text.encode("utf-8"))
    assert out["properties"]["3B"]["aci"] == 256
    assert out["properties"]["3B"]["lineweight"] == -1
    assert out["propertiesDropped"] == 2


def test_every_reader_property_branch_round_trips_through_the_writer_without_raising():
    # w4g-7b-03s-d D1 pin: intake_to_dxf must accept every intake the reader
    # emits, including the normalized/dropped branches above, so a DXF that
    # exercised all of them stays openable on its own next write.
    long_linetype = "L" * 300
    text = "\n".join([
        "0", "SECTION", "2", "ENTITIES",
        "0", "LINE", "8", "0",  # negative aci -> layer-off magnitude
        "10", "0.0", "20", "0.0", "30", "0.0",
        "11", "1.0", "21", "0.0", "31", "0.0",
        "62", "-7", "5", "10",
        "0", "LINE", "8", "0",  # out-of-range aci and lineweight -> dropped
        "10", "0.0", "20", "0.0", "30", "0.0",
        "11", "2.0", "21", "0.0", "31", "0.0",
        "62", "300", "370", "26", "5", "11",
        "0", "LINE", "8", "0",  # oversized linetype -> dropped
        "10", "0.0", "20", "0.0", "30", "0.0",
        "11", "3.0", "21", "0.0", "31", "0.0",
        "6", long_linetype, "5", "12",
        "0", "LINE", "8", "0",  # valid linetype/lineweight + true colour
        "10", "0.0", "20", "0.0", "30", "0.0",
        "11", "4.0", "21", "0.0", "31", "0.0",
        "6", "DASHED", "370", "25", "62", "1", "420", "660510", "5", "13",
        "0", "ENDSEC", "0", "EOF", "",
    ])
    first = dxf_intake.parse_dxf_bytes(text.encode("utf-8"))
    assert first["propertiesDropped"] == 3
    data = intake_dxf.intake_to_dxf(first)
    second = dxf_intake.parse_dxf_bytes(data, source_name=first["dwg"])
    assert second["properties"] == first["properties"]
    assert second["polylines"] == first["polylines"]


def test_mixed_z_polyline_takes_the_3d_polyline_path_and_keeps_every_z():
    intake = {"layers": ["Z"], "polylines": [
        {"layer": "Z", "closed": False, "pts": [[0, 0, 1.5], [1, 0, 2.5], [1, 1, -3.25]], "xdata": None, "handle": "2A"},
    ]}
    back, data = _roundtrip(intake)
    assert b"\n0\nPOLYLINE\n" in data and b"\n0\nVERTEX\n" in data
    assert back["polylines"] == intake["polylines"]


def test_entity_layer_missing_from_the_layer_list_is_appended_in_first_seen_order():
    intake = {"layers": ["B"], "polylines": [
        {"layer": "C", "closed": False, "pts": [[0, 0, 0], [1, 1, 0]], "xdata": None, "handle": "10"},
        {"layer": "B", "closed": False, "pts": [[0, 0, 0], [1, 1, 0]], "xdata": None, "handle": "11"},
    ]}
    back, _ = _roundtrip(intake)
    assert back["layers"] == ["B", "C"]


def test_texts_round_trip_and_empty_texts_are_dropped_like_the_parser_does():
    intake = {"layers": ["T"], "polylines": [], "texts": [
        {"kind": "TEXT", "layer": "T", "pt": [1.0, 2.0], "text": "ROOF  PLAN", "handle": "30"},
        {"kind": "MTEXT", "layer": "T", "pt": [3.0, 4.0], "text": "north", "handle": "31"},
        {"kind": "TEXT", "layer": "T", "pt": [5.0, 6.0], "text": "   ", "handle": "32"},
    ]}
    back, _ = _roundtrip(intake)
    assert [t["text"] for t in back["texts"]] == ["ROOF PLAN", "north"]
    assert [t["handle"] for t in back["texts"]] == ["30", "31"]
    assert [t["pt"] for t in back["texts"]] == [[1.0, 2.0], [3.0, 4.0]]


@pytest.mark.parametrize("kind,expected", [
    ("TEXT", b"0\nTEXT\n5\n30\n100\nAcDbEntity\n8\nT\n"
     b"100\nAcDbText\n10\n1.0\n20\n2.0\n30\n0.0\n"
     b"40\n2.5\n1\nnorth\n100\nAcDbText\n"),
    ("MTEXT", b"0\nMTEXT\n5\n30\n100\nAcDbEntity\n8\nT\n"
     b"100\nAcDbMText\n10\n1.0\n20\n2.0\n30\n0.0\n"
     b"40\n2.5\n1\nnorth\n"),
])
def test_identity_text_entity_bytes_are_unchanged(kind, expected):
    intake = {"layers": ["T"], "texts": [
        {"kind": kind, "layer": "T", "pt": [1.0, 2.0],
         "text": "north", "handle": "30"}]}
    data = intake_dxf.intake_to_dxf(intake)
    entity = data.split(b"0\nSECTION\n2\nENTITIES\n", 1)[1].split(b"0\nENDSEC\n", 1)[0]
    pairs = dxf_intake._group_pairs(data.decode())
    model_owner = next(pairs[i + 1][1] for i, pair in enumerate(pairs)
                       if pair == (0, "BLOCK_RECORD")
                       and (2, "*Model_Space") in pairs[i:i + 7])
    assert entity == expected.replace(b"5\n30\n", b"5\n30\n330\n" + model_owner.encode() + b"\n", 1)
    assert b"\n210\n" not in data


@pytest.mark.parametrize("kind", ["TEXT", "MTEXT"])
def test_elevated_text_round_trips_exactly(kind):
    intake = {"layers": ["T"], "texts": [
        {"kind": kind, "layer": "T", "pt": [1.0, 2.0, 5.0],
         "text": "north", "handle": "30"}]}
    back, data = _roundtrip(intake)
    assert back["texts"] == intake["texts"]
    assert back["texts"][0]["pt"] == [1.0, 2.0, 5.0]
    assert b"\n10\n1.0\n20\n2.0\n30\n5.0\n" in data
    assert b"\n210\n" not in data


@pytest.mark.parametrize("kind", ["TEXT", "MTEXT"])
def test_tilted_text_recovers_frozen_ocs_groups_and_round_trips_exactly(kind):
    # For N = (0, 0.6, 0.8), OCS (x, y, e) maps to WCS
    # (-x, -0.8*y + 0.6*e, 0.6*y + 0.8*e): (2, 3, 4) -> (-2, 0, 5).
    intake = {"dwg": "x", "layers": ["T"], "polylines": [], "texts": [
        {"kind": kind, "layer": "T", "pt": [-2.0, 0.0, 5.0],
         "text": "north", "handle": "30", "normal": [0.0, 0.6, 0.8]}]}
    back, data = _roundtrip(intake)
    lines = data.decode().splitlines()
    pairs = list(zip(lines[::2], lines[1::2]))
    start = pairs.index(("0", kind))
    end = pairs.index(("0", "ENDSEC"), start)
    entity = pairs[start:end]
    for code, expected in [("10", 2.0), ("20", 3.0), ("30", 4.0),
                           ("210", 0.0), ("220", 0.6), ("230", 0.8)]:
        values = [float(value) for group, value in entity if group == code]
        assert values == pytest.approx([expected], rel=0, abs=1e-9)
    assert [code for code, _ in entity[-3:]] == ["210", "220", "230"]
    assert back["layers"] == intake["layers"]
    assert back["polylines"] == intake["polylines"]
    assert len(back["texts"]) == len(intake["texts"])
    original = intake["texts"][0]
    reparsed = back["texts"][0]
    assert reparsed.keys() == original.keys()
    for field, expected in original.items():
        if field in ("pt", "normal"):
            assert reparsed[field] == pytest.approx(expected, abs=1e-9)
        else:
            assert reparsed[field] == expected


@pytest.mark.parametrize("kind", ["TEXT", "MTEXT"])
@pytest.mark.parametrize("normal", [[0, 0, 1], [1e-9, 0, 1]])
def test_identity_text_normal_emits_identical_bytes_to_absent_normal(kind, normal):
    intake = {"layers": ["T"], "texts": [
        {"kind": kind, "layer": "T", "pt": [1.0, 2.0],
         "text": "north", "handle": "30"}]}
    plain = intake_dxf.intake_to_dxf(intake)
    intake["texts"][0]["normal"] = normal
    data = intake_dxf.intake_to_dxf(intake)
    assert data == plain
    assert b"\n210\n" not in data


@pytest.mark.parametrize("kind", ["TEXT", "MTEXT"])
@pytest.mark.parametrize("normal", [
    [0, 0, 0], [0, 0, "x"], None, (0, 0, 1), [0, 1],
    [False, 0, 1], [0, 0, float("nan")], [0, 0, float("inf")],
])
def test_invalid_text_normal_is_refused_with_row_and_handle(kind, normal):
    intake = {"layers": ["T"], "texts": [
        {"kind": kind, "layer": "T", "pt": [1.0, 2.0],
         "text": "north", "handle": "30", "normal": normal}]}
    with pytest.raises(intake_dxf.IntakeDxfError, match=r"texts\[0\] handle '30': normal"):
        intake_dxf.intake_to_dxf(intake)


@pytest.mark.parametrize("pt,needle", [
    ([1.0], "texts[0]: pt must be [x, y]"),
    ([1.0, 2.0, 3.0, 4.0], "texts[0]: pt must be [x, y] or [x, y, z]"),
    ([1.0, 2.0, "x"], "texts[0].pt: coordinate is not a number"),
    ([1.0, 2.0, float("nan")], "texts[0].pt: coordinate is not finite"),
])
def test_invalid_text_point_is_refused_with_row(pt, needle):
    intake = {"layers": ["T"], "texts": [
        {"kind": "TEXT", "layer": "T", "pt": pt, "text": "north", "handle": "30"}]}
    with pytest.raises(intake_dxf.IntakeDxfError) as exc:
        intake_dxf.intake_to_dxf(intake)
    assert needle in str(exc.value)


def test_dimension_round_trips_exactly_and_dimstyle_table_is_always_present():
    # W4g-7b-04s: one LINEAR and one ALIGNED dimension, plus the loaded
    # dimstyle catalogue; byte-identical output when neither is carried.
    intake = {
        "layers": ["0", "DIMS"], "polylines": [],
        "dimensions": [
            {"type": "LINEAR", "layer": "DIMS", "p1": [0.0, 0.0, 0.0], "p2": [3.0, 4.0, 0.0],
             "dimline": [1.5, 6.0, 0.0], "rotation_deg": 0.0, "style": "Standard",
             "nrm": [0.0, 0.0, 1.0], "measurement": 3.0, "handle": "A1"},
            {"type": "ALIGNED", "layer": "0", "p1": [0.0, 0.0, 0.0], "p2": [3.0, 4.0, 0.0],
             "dimline": [1.5, 6.0, 0.0], "rotation_deg": 0.0, "style": "Standard",
             "nrm": [0.0, 0.0, 1.0], "measurement": 5.0, "handle": "A2"},
        ],
        "dimstyles": ["Standard"],
    }
    back, data = _roundtrip(intake)
    assert back["dimensions"] == intake["dimensions"]
    assert back["dimstyles"] == intake["dimstyles"]
    assert b"\n0\nDIMENSION\n" in data and b"\n0\nDIMSTYLE\n" in data
    plain = intake_dxf.intake_to_dxf({"layers": ["0"], "polylines": []})
    assert plain.count(b"0\nTABLE\n2\nDIMSTYLE\n") == 1
    assert b"100\nAcDbDimStyleTableRecord\n2\nStandard\n" in plain
    empty = intake_dxf.intake_to_dxf(
        {"layers": ["0"], "polylines": [], "dimensions": [], "dimstyles": []})
    assert empty == plain


def test_dimension_with_a_tilted_normal_keeps_def_points_as_wcs_not_ocs():
    # F3 (opus round-one read of PR #1119): per the DXF spec, DIMENSION
    # groups 13/14/10 are WCS points; only 11/12/16 are OCS. Re-pinned from
    # the old (mistaken) OCS-round-trip fixture: a non-default normal must
    # NOT transform p1/p2/dimline, so def2 (3,4,0) reads back UNCHANGED as
    # (3,4,0), never rotated into some other OCS-projected point.
    normal = [0.0, 0.0, -1.0]
    intake = {
        "layers": ["0"], "polylines": [],
        "dimensions": [
            {"type": "ALIGNED", "p1": [0.0, 0.0, 0.0], "p2": [3.0, 4.0, 0.0],
             "dimline": [1.5, 6.0, 0.0], "rotation_deg": 0.0, "style": "Standard",
             "nrm": normal, "measurement": 5.0, "handle": "A3"},
        ],
        "dimstyles": ["Standard"],
    }
    back, _ = _roundtrip(intake)
    entity = back["dimensions"][0]
    assert entity["nrm"] == normal
    assert entity["p1"] == [0.0, 0.0, 0.0]
    assert entity["p2"] == [3.0, 4.0, 0.0]
    assert entity["dimline"] == [1.5, 6.0, 0.0]


def test_dimension_emits_group_11_as_the_canonical_dimline_point():
    # F4: the text middle point (group 11, OCS like 12/16) was omitted
    # entirely; the planar contract puts the text on the dimension line, so
    # it is always the canonical dimline point, written after group 10.
    intake = {
        "layers": ["0"], "polylines": [],
        "dimensions": [
            {"type": "LINEAR", "layer": "0", "p1": [0.0, 0.0, 0.0], "p2": [3.0, 4.0, 0.0],
             "dimline": [3.0, 6.0, 0.0], "rotation_deg": 0.0, "style": "Standard",
             "nrm": [0.0, 0.0, 1.0], "measurement": 3.0, "handle": "A1"},
        ],
        "dimstyles": ["Standard"],
    }
    data = intake_dxf.intake_to_dxf(intake)
    text = data.decode("ascii")
    ten_idx = text.index("\n10\n3.0\n20\n6.0\n30\n0.0\n")
    eleven_idx = text.index("\n11\n3.0\n21\n6.0\n31\n0.0\n")
    assert ten_idx < eleven_idx
    # The parser has no field for group 11: it is silently ignored on read.
    back = dxf_intake.parse_dxf_bytes(data)
    assert back["dimensions"] == intake["dimensions"]


def test_unsupported_dimension_subtype_is_counted_not_refused():
    # A real DIMENSION subtype this contract does not carry (2 = angular)
    # is skipped, counted, and never refuses the parse.
    raw = (
        "0\nSECTION\n2\nENTITIES\n"
        "0\nDIMENSION\n5\n1A\n8\n0\n70\n2\n"
        "10\n0.0\n20\n0.0\n30\n0.0\n"
        "13\n0.0\n23\n0.0\n33\n0.0\n"
        "14\n1.0\n24\n0.0\n34\n0.0\n"
        "0\nENDSEC\n0\nEOF\n"
    ).encode("ascii")
    parsed = dxf_intake.parse_dxf_bytes(raw)
    assert parsed.get("dimensions_unsupported") == 1
    assert "dimensions" not in parsed


@pytest.mark.parametrize("bad,needle", [
    ({"layers": ["0"], "polylines": [], "dimensions": [{"type": "ANGULAR", "p1": [0, 0, 0],
      "p2": [1, 0, 0], "dimline": [0, 1, 0], "style": "Standard", "measurement": 1}]}, "type"),
    ({"layers": ["0"], "polylines": [], "dimensions": [{"type": "LINEAR", "p1": [0, 0, 0],
      "p2": [1, 0, 0], "dimline": [0, 1, 0], "style": "", "measurement": 1}]}, "dimstyle name"),
    ({"layers": "A", "polylines": []}, "layers"),
    ({"layers": ["A", "A"], "polylines": []}, "duplicate layer"),
    ({"layers": ["A\nB"], "polylines": []}, "control character"),
    ({"layers": [], "polylines": [{"layer": "A", "closed": True, "pts": [[0, 0]], "handle": "1"}]}, "two points"),
    ({"layers": [], "polylines": [{"layer": "A", "closed": "yes", "pts": [[0, 0], [1, 1]], "handle": "1"}]}, "boolean"),
    ({"layers": [], "polylines": [{"layer": "A", "closed": True, "pts": [[0, float("nan")], [1, 1]], "handle": "1"}]}, "finite"),
    ({"layers": [], "polylines": [{"layer": "A", "closed": True, "pts": [[0, True], [1, 1]], "handle": "1"}]}, "not a number"),
    ({"layers": [], "polylines": [{"layer": "A", "closed": True, "pts": [[0, 0, 0, 0], [1, 1]], "handle": "1"}]}, "a point is"),
    ({"layers": [], "polylines": [
        {"layer": "A", "closed": True, "pts": [[0, 0], [1, 1]], "handle": "ab"},
        {"layer": "A", "closed": True, "pts": [[0, 0], [1, 1]], "handle": "AB"}]}, "duplicate handle"),
    ({"layers": [], "polylines": [{"layer": "A", "closed": True, "pts": [[0, 0], [1, 1]], "handle": 12}]}, "handle is not a string"),
    ({"layers": [], "polylines": [], "texts": [{"kind": "TEXT", "layer": "A", "pt": [0, 0], "text": "a\x00b", "handle": "1"}]}, "control character"),
    ({"layers": [], "polylines": [], "texts": [{"kind": "LABEL", "layer": "A", "pt": [0, 0], "text": "x", "handle": "1"}]}, "kind"),
    ("nope", "not an object"),
])
def test_malformed_intakes_are_refused_before_any_byte(bad, needle):
    with pytest.raises(intake_dxf.IntakeDxfError) as exc:
        intake_dxf.intake_to_dxf(bad)
    assert needle in str(exc.value)


def test_bounds_hold(monkeypatch):
    monkeypatch.setattr(intake_dxf, "MAX_ENTITIES", 2)
    three = {"layers": [], "polylines": [
        {"layer": "A", "closed": False, "pts": [[0, 0], [1, 1]], "handle": str(i)} for i in range(3)]}
    with pytest.raises(intake_dxf.IntakeDxfError):
        intake_dxf.intake_to_dxf(three)
    monkeypatch.setattr(intake_dxf, "MAX_ENTITIES", 200_000)
    monkeypatch.setattr(intake_dxf, "MAX_POINTS_PER_ENTITY", 2)
    with pytest.raises(intake_dxf.IntakeDxfError):
        intake_dxf.intake_to_dxf({"layers": [], "polylines": [
            {"layer": "A", "closed": False, "pts": [[0, 0], [1, 1], [2, 2]], "handle": "1"}]})


# GAPS 51 (film take 4): a frozen or off layer in the source DXF is recorded as
# hidden, in table order, and the writer emits it off so the round trip keeps it.
def test_frozen_and_off_layers_parse_as_hidden_and_round_trip():
    dxf = ("0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nLAYER\n70\n3\n"
           "0\nLAYER\n2\nRAILS\n70\n1\n62\n7\n"
           "0\nLAYER\n2\nMODULES\n70\n0\n62\n5\n"
           "0\nLAYER\n2\nTAGS\n70\n0\n62\n-3\n"
           "0\nENDTAB\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n").encode()
    intake = dxf_intake.parse_dxf_bytes(dxf, source_name="x")
    assert intake["layers"] == ["RAILS", "MODULES", "TAGS"]
    assert intake["hidden_layers"] == ["RAILS", "TAGS"]
    again, _ = _roundtrip(intake)
    assert again["hidden_layers"] == ["RAILS", "TAGS"]
    shown = dxf_intake.parse_dxf_bytes(intake_dxf.intake_to_dxf({"layers": ["A"], "polylines": []}), source_name="x")
    assert "hidden_layers" not in shown


@pytest.mark.parametrize(("first", "second", "base", "length"), [
    ("Rail", "Rail", 0, 5),
    ("Tracker", "TRACKER", 3, 1),
    ("Canopy", "canopy", 4, 6),
])
def test_dxf_refuses_ambiguous_block_names_in_either_order(first, second, base, length):
    def block(name, handle, x, end):
        return (f"0\nBLOCK\n2\n{name}\n10\n{x}\n20\n0\n"
                f"0\nLINE\n5\n{handle}\n8\n0\n10\n0\n20\n0\n"
                f"11\n{end}\n21\n1\n0\nENDBLK\n")

    def drawing(*definitions):
        return ("0\nSECTION\n2\nBLOCKS\n" + "".join(definitions) +
                f"0\nENDSEC\n0\nSECTION\n2\nENTITIES\n0\nINSERT\n5\nA1\n"
                f"8\n0\n2\n{first.upper()}\n10\n0\n20\n0\n0\nENDSEC\n0\nEOF\n").encode()

    original = block(first, "21", 0, 1)
    conflict = block(second, "22", base, length)
    for definitions in ((original, conflict), (conflict, original)):
        with pytest.raises(dxf_intake.DxfParseError, match="conflicting block definitions"):
            dxf_intake.parse_dxf_bytes(drawing(*definitions))

    distinct = block(second + "_ALT", "22", base, length)
    result = dxf_intake.parse_dxf_bytes(drawing(original, distinct))
    assert list(result["blocks"]) == [first, second + "_ALT"]
    assert result["inserts"][0]["name"] == first
    assert result["blocks"][second + "_ALT"]["base"] == [base, 0, 0]


def _dxf_with_format_headers(versions, codepages, encoding):
    header = "".join(f"9\n$ACADVER\n1\n{version}\n" for version in versions)
    header += "".join(f"9\n$DWGCODEPAGE\n3\n{page}\n" for page in codepages)
    return (
        f"0\nSECTION\n2\nHEADER\n{header}0\nENDSEC\n"
        "0\nSECTION\n2\nBLOCKS\n0\nBLOCK\n2\nRóof\n10\n0\n20\n0\n"
        "0\nLINE\n5\n21\n8\nPánel\n10\n0\n20\n0\n11\n1\n21\n1\n0\nENDBLK\n"
        "0\nENDSEC\n0\nSECTION\n2\nENTITIES\n0\nINSERT\n5\nA1\n"
        "8\nPánel\n2\nRóof\n10\n0\n20\n0\n0\nENDSEC\n0\nEOF\n"
    ).encode(encoding)


@pytest.mark.parametrize(("versions", "codepages", "fields"), [
    (("AC1015", "AC1024"), ("ANSI_1252",), "$ACADVER"),
    (("AC1015",), ("ANSI_1252", "ANSI_1251"), "$DWGCODEPAGE"),
    (("AC1015", "AC1024"), ("ANSI_1252", "ANSI_1250"), "$ACADVER, $DWGCODEPAGE"),
], ids=["version", "codepage", "both"])
@pytest.mark.parametrize("reverse", [False, True], ids=["original", "reversed"])
def test_conflicting_dxf_header_refuses_ambiguous_symbol_identity(versions, codepages, fields, reverse):
    if reverse:
        versions, codepages = versions[::-1], codepages[::-1]
    raw = _dxf_with_format_headers(versions, codepages, "cp1252")
    with pytest.raises(dxf_intake.DxfParseError) as exc:
        dxf_intake.parse_dxf_bytes(raw)
    assert str(exc.value) == f"conflicting DXF header declarations: {fields}"


@pytest.mark.parametrize("copies", [1, 2])
def test_matching_dxf_header_declarations_preserve_symbol_identity(copies):
    raw = _dxf_with_format_headers(("AC1024",) * copies, ("ANSI_1252",) * copies, "utf-8")
    result = dxf_intake.parse_dxf_bytes(raw)
    assert list(result["blocks"]) == ["Róof"]
    assert result["inserts"][0]["name"] == "Róof"
    assert result["inserts"][0]["layer"] == "Pánel"


@pytest.mark.parametrize("transform", [
    {"x": 1},
    {"x": -9, "rot": 1.570796, "scale": [-2, 1, 1]},
    {"x": 50, "y": -110, "z": 8, "scale": [2, 3, 5]},
])
def test_invisible_insert_round_trip_preserves_identity_and_transform(transform):
    hidden = dict({"handle": "1A", "name": "Rail", "layer": "Equipment",
                   "y": 0, "z": 0, "invisible": True}, **transform)
    shown = {**hidden, "handle": "1B", "invisible": False}
    intake = {"layers": ["Equipment"], "polylines": [],
              "blocks": {"Rail": {"base": [1, 2, 0], "children": []}},
              "inserts": [hidden, shown]}
    first, raw = _roundtrip(intake)
    assert raw.count(b"60\n1\n") == 1
    hidden, shown = first["inserts"]
    assert hidden["handle"] == "1A" and hidden["invisible"] is True
    assert shown["handle"] == "1B" and "invisible" not in shown
    assert all(hidden[key] == shown[key] for key in ("name", "x", "y", "z", "rot", "scale"))
    second, _ = _roundtrip(first)
    assert second["inserts"] == first["inserts"]


def test_invisible_nested_insert_keeps_definition_and_handle():
    pairs = [
        0, "SECTION", 2, "BLOCKS",
        0, "BLOCK", 2, "Frame",
        0, "INSERT", 5, "1A", 2, "Rail", 60, 1, 10, 2, 20, 3,
        0, "INSERT", 5, "1B", 2, "Rail", 60, 0, 10, 5, 20, 7,
        0, "ENDBLK", 0, "BLOCK", 2, "Rail", 0, "ENDBLK",
        0, "ENDSEC", 0, "EOF", "",
    ]
    intake = dxf_intake.parse_dxf_bytes("\n".join(map(str, pairs)).encode())
    hidden, shown = intake["blocks"]["Frame"]["nested_inserts"]
    assert (hidden["handle"], hidden["name"], hidden["invisible"]) == ("1A", "Rail", True)
    assert shown["handle"] == "1B" and "invisible" not in shown


@pytest.mark.parametrize("control", ["\n", "\r", "\0"], ids=["LF", "CR", "NUL"])
@pytest.mark.parametrize(("field", "label"), [
    ("name", "INSERT target block name"),
    ("layer", "layer name"),
])
def test_nested_insert_reports_invalid_dxf_name(field, label, control):
    pairs = [
        0, "SECTION", 2, "BLOCKS",
        0, "BLOCK", 2, "Frame",
        0, "INSERT", 5, "1A", 2, "Rail", 8, "Equipment", 10, 2, 20, 3,
        0, "ENDBLK", 0, "BLOCK", 2, "Rail", 0, "ENDBLK",
        0, "ENDSEC", 0, "EOF", "",
    ]
    intake = dxf_intake.parse_dxf_bytes("\n".join(map(str, pairs)).encode())
    baseline = intake_dxf.intake_to_dxf(intake)
    nested, = intake["blocks"]["Frame"]["nested_inserts"]
    valid = nested[field]
    nested[field] = valid + control

    with pytest.raises(intake_dxf.IntakeDxfError) as exc:
        intake_dxf.intake_to_dxf(intake)
    assert str(exc.value) == (
        f"blocks[Frame].nested_inserts[0]: {label} carries a control character"
    )

    nested[field] = valid
    reopened, repaired = _roundtrip(intake)
    assert repaired == baseline
    reference, = reopened["blocks"]["Frame"]["nested_inserts"]
    assert (reference["handle"], reference["name"], reference["layer"]) == (
        "1A", "Rail", "Equipment",
    )


@pytest.mark.parametrize(("flags", "suffix", "outline"), [
    (8, [0, "SEQEND"], {"layer": "Detail", "closed": False, "pts": [[1, 2, 3], [4, 5, 7]]}),
    (9, [0, "SEQEND"], {"layer": "Detail", "closed": True, "pts": [[1, 2, 3], [4, 5, 7]]}),
    (137, [0, "SEQEND"], {"layer": "Detail", "closed": True, "pts": [[1, 2, 3], [4, 5, 7]]}),
    (73, [0, "SEQEND"], None),
    (9, [], None),
])
def test_block_classic_3d_polyline_has_read_only_outline(flags, suffix, outline):
    pairs = [
        0, "SECTION", 2, "BLOCKS", 0, "BLOCK", 2, "Frame",
        0, "POLYLINE", 8, "Detail", 70, flags, 210, 0, 220, 1, 230, 0,
        0, "VERTEX", 70, 32, 10, 1, 20, 2, 30, 3,
        0, "VERTEX", 70, 32, 10, 4, 20, 5, 30, 7,
        *suffix, 0, "ENDBLK", 0, "ENDSEC", 0, "EOF", "",
    ]
    intake = dxf_intake.parse_dxf_bytes("\n".join(map(str, pairs)).encode())
    block = intake["blocks"]["Frame"]
    assert block["complete"] is False
    assert block["children"][0]["kind"] == "OTHER"
    assert block["children"][0].get("outline") == outline


@pytest.mark.parametrize("active", ["West", "ROOF", "Périmètre"])
def test_roundtrip_preserves_current_layer_with_exact_references(active):
    hidden = f"{active} Hidden"
    source = {
        "layers": ["Roof", active, hidden],
        "active_layer": active,
        "hidden_layers": [hidden],
        "blocks": {"Frame": {"base": [0, 0, 0], "children": [
            {"kind": "LINE", "layer": hidden, "pts": [[0, 0, 0], [1, 0, 0]]},
        ]}},
        "inserts": [{"name": "Frame", "layer": active, "handle": "A1",
                     "x": 0, "y": 0, "z": 0}],
    }
    reopened, _ = _roundtrip(source)
    assert reopened["active_layer"] == active
    assert reopened["hidden_layers"] == [hidden]
    assert [(row["handle"], row["layer"], row["name"]) for row in reopened["inserts"]] == [
        ("A1", active, "Frame"),
    ]
    assert [row["layer"] for row in reopened["blocks"]["Frame"]["children"]] == [hidden]
    assert set(reopened["layers"]) == {"Roof", active, hidden}
