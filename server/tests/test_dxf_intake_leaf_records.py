from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import dxf_intake


_FIXTURE = Path(__file__).parent / "fixtures" / "branch_solved" / "branch_solved_min.dxf"


def _dxf(entities=b"", objects=b""):
    return (
        b"0\nSECTION\n2\nENTITIES\n" + entities + b"0\nENDSEC\n"
        b"0\nSECTION\n2\nOBJECTS\n" + objects + b"0\nENDSEC\n0\nEOF\n"
    )


def _row(handle, kind, layer, data, attribs=None):
    return {"handle": handle, "type": kind, "layer": layer, "regapps": {"LEAF": data},
            "attribs": attribs or {}}


def _string(handle, tag, start, end, label, panels):
    return _row(handle, "LWPOLYLINE", "String", [
        [1000, "String"], [1000, tag], [1005, start], [1005, end], [1005, label],
        [1000, "3"], [1000, panels], [1000, "NA"], [1040, "0.0"],
    ])


def _label(handle, number):
    return _row(handle, "MTEXT", "String", [
        [1070, "6"], [1070, "2"], [1070, number], [1070, "1"],
        [1000, "a"], [1070, "12"], [1070, "1"], [1070, "150"],
    ])


def _homerun(handle, end, tag, string, label, gauge, length):
    return _row(handle, "LWPOLYLINE", "LEAF-DC-HOMERUN", [
        [1000, f"{end} Homerun"], [1000, tag], [1005, string], [1005, "760"],
        [1005, label], [1000, "NA"], [1000, "NA"], [1000, gauge], [1040, length],
    ])


def test_branch_fixture_preserves_exact_leaf_records():
    result = dxf_intake.parse_dxf_file(_FIXTURE)["leaf_records"]
    assert result["version"] == 1
    assert result["entities"] == [
        _string("72C", "+2/1a", "72D", "72E", "72F", "394,393,392"),
        _label("72F", "2"),
        _string("738", "+1/1a", "739", "73A", "73B", "321,322,323"),
        _label("73B", "1"),
        _row("760", "INSERT", "Inverter", [[1000, ""], [1000, "A"], [1070, "0"]],
             {"Label": "INV-A", "Number": "A1"}),
        _homerun("77B", "Start", "+1/1a", "738", "73B", "12 AWG", "179.1265210473853"),
        _homerun("77C", "End", "+1/1a", "738", "73B", "14 AWG", "90.60562526388132"),
        _homerun("781", "Start", "+2/1a", "72C", "72F", "12 AWG", "191.8333333333334"),
        _homerun("782", "End", "+2/1a", "72C", "72F", "12 AWG", "211.8333333333334"),
    ]
    assert list(result["objects"]) == ["LEAF-PROPERTIES"]
    chunks = result["objects"]["LEAF-PROPERTIES"]
    assert len(chunks) == 65
    assert [i for i, chunk in enumerate(chunks) if chunk != chunk.strip()] == [6, 8, 11, 13]
    # Hash the ordered list so changed chunk boundaries also fail.
    encoded = json.dumps(chunks, ensure_ascii=False, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == (
        "6e3c6b976c24867a37dcf226d98f551787e37a24b0841022a9e892c546cce354"
    )
    assert json.loads("".join(chunks))["InverterTypes"] == {}


def test_xdata_regapp_boundaries_order_and_literal_values():
    raw = _dxf(
        b"0\nPOINT\n5\nF\n1001\nLEAF_PANEL_HANDLES_CHUNKED \n"
        b"1000\nA,B, \n1000\n C,D\n1002\n { \n1005\n A \n1002\n } \n"
        b"1001\nOTHER\n1000\nignored\n1001\nLEAF_SECOND\n1071\n   13\n"
        b"0\nPOINT\n5\nA\n1001\nLEAF\n1000\n"
    ).replace(b"\n", b"\r\n")
    entities = dxf_intake.parse_dxf_bytes(raw)["leaf_records"]["entities"]
    assert [row["handle"] for row in entities] == ["A", "F"]
    assert entities[0]["regapps"] == {"LEAF": [[1000, ""]]}
    assert entities[1]["regapps"] == {
        "LEAF_PANEL_HANDLES_CHUNKED ": [
            [1000, "A,B, "], [1000, " C,D"], [1002, " { "], [1005, " A "], [1002, " } "],
        ],
        "LEAF_SECOND": [[1071, "13"]],
    }


def test_pairs_after_empty_xdata_and_section_boundary_remain_aligned():
    raw = _dxf(
        b"0\nPOINT\n5\nA\n1001\nLEAF\n1000\n\n1005\n B \n1000\n",
        objects=(
            b"0\nDICTIONARY\n5\nD1\n3\nLEAF-PROPERTIES\n350\nC\n"
            b"0\nXRECORD\n5\nC\n300\n chunk \n"
        ),
    ).replace(b"\n", b"\r\n")
    assert dxf_intake.parse_dxf_bytes(raw)["leaf_records"] == {
        "version": 1, "entities": [_row("A", "POINT", "0", [
            [1000, ""], [1005, " B "], [1000, ""],
        ])], "objects": {"LEAF-PROPERTIES": [" chunk "]},
    }


def test_dictionary_xrecord_chunks_and_distinct_panel_groups():
    raw = _dxf(objects=(
        b"0\nDICTIONARY\n5\nD1\n3\nLEAF-PROPERTIES\n350\nA\n3\nLEAF-PANELGROUP\n360\nB\n"
        b"0\nDICTIONARY\n5\nD2\n3\nLEAF-PANELGROUP\n360\nC\n"
        b"0\nXRECORD\n5\nA\n90\n2\n1\n first \n300\n second \n"
        b"0\nXRECORD\n5\nB\n1\nthird\n90\n 123 \n"
        b"0\nXRECORD\n5\nC\n90\n1\n1000\n fourth\n90\n1\n1000\nfifth \n"
    ))
    assert dxf_intake.parse_dxf_bytes(raw)["leaf_records"] == {
        "version": 1, "entities": [], "objects": {
            "LEAF-PANELGROUP:B": ["third", " 123 "],
            "LEAF-PANELGROUP:C": [" fourth", "fifth "],
            "LEAF-PROPERTIES": [" first ", " second "],
        },
    }


@pytest.mark.parametrize(("limit", "maximum"), [
    ("MAX_LEAF_RECORD_ENTITIES", 1), ("MAX_LEAF_RECORD_BYTES", 160),
])
def test_overflow_omits_entire_leaf_payload(monkeypatch, limit, maximum):
    monkeypatch.setattr(dxf_intake, limit, maximum)
    raw = _dxf(
        b"0\nPOINT\n5\nA\n1001\nLEAF\n1000\nfirst\n"
        b"0\nPOINT\n5\nB\n1001\nLEAF\n1000\nsecond\n"
    )
    intake = dxf_intake.parse_dxf_bytes(raw)
    assert intake["leaf_records_error"] == "too_large"
    assert intake["count"] == 2
    assert "leaf_records" not in intake


def test_invalid_utf8_drops_records_and_strings_are_capped():
    raw = _dxf(
        b"0\nPOINT\n5\nA\n1001\nLEAF\n1000\n" + "\ufffd".encode() + b"x" * 5000 + b"\n"
        b"0\nPOINT\n5\nB\n1001\nLEAF\n1000\n" + b"x" * 5000 + b"\xff\n",
        objects=(
            b"0\nDICTIONARY\n5\nD1\n3\nLEAF-PROPERTIES\n350\nC\n"
            b"0\nXRECORD\n5\nC\n1000\ninvalid \xff\n"
        ),
    )
    result = dxf_intake.parse_dxf_bytes(raw)
    assert result["leaf_records_dropped"] == 2
    assert result["leaf_records"] == {
        "version": 1, "entities": [_row("A", "POINT", "0", [[1000, "\ufffd" + "x" * 4095]])],
        "objects": {},
    }


def test_object_only_intake_obeys_serialized_byte_limit(monkeypatch):
    raw = _dxf(objects=(
        b"0\nDICTIONARY\n5\nD1\n3\nLEAF-PROPERTIES\n360\nC\n"
        b"0\nXRECORD\n5\nC\n300\n" + "café".encode() + b"\n"
    ))
    expected = {"version": 1, "entities": [], "objects": {"LEAF-PROPERTIES": ["café"]}}
    size = len(json.dumps(expected).encode())
    monkeypatch.setattr(dxf_intake, "MAX_LEAF_RECORD_BYTES", size)
    assert dxf_intake.parse_dxf_bytes(raw)["leaf_records"] == expected

    monkeypatch.setattr(dxf_intake, "MAX_LEAF_RECORD_BYTES", size - 1)
    result = dxf_intake.parse_dxf_bytes(raw)
    assert result["leaf_records_error"] == "too_large"
    assert result["count"] == 0
    assert "leaf_records" not in result


def test_non_leaf_regapp_and_untagged_insert_add_no_fields():
    raw = _dxf(
        b"0\nINSERT\n5\nA\n2\nOther\n66\n1\n1001\nNOT_LEAF\n1000\nLEAF\n"
        b"0\nATTRIB\n5\nB\n330\nA\n2\nNumber\n1\nA1\n0\nSEQEND\n"
    )
    assert not any(key.startswith("leaf_records") for key in dxf_intake.parse_dxf_bytes(raw))
