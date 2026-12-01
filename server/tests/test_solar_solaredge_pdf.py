"""S1 parity: page-one primitives of the SolarEdge fixture equal the plugin's PdfPig golden.

The golden dump is not committed; its per-section digests are
(docs/parity/evidence/solaredge/golden-digests.json, made by scripts/solaredge_golden_digest.py
with the canonicalization both sides share). The small synthetic PDFs below pin the feed rules
and the bounded refusals.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

import solar_solaredge_pdf as pdf
from solar_solaredge_pdf import SolarEdgePdfError


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "data" / "solaredge_1to1_demo.pdf"
DIGESTS = REPO_ROOT / "docs" / "parity" / "evidence" / "solaredge" / "golden-digests.json"


def _load_digest_module():
    spec = importlib.util.spec_from_file_location(
        "solaredge_golden_digest", REPO_ROOT / "scripts" / "solaredge_golden_digest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DIGEST = _load_digest_module()


@pytest.fixture(scope="module")
def golden():
    return json.loads(DIGESTS.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def fixture_sections(golden):
    if not FIXTURE.exists():
        pytest.skip(f"fixture PDF absent: {FIXTURE}")
    data = FIXTURE.read_bytes()
    assert hashlib.sha256(data).hexdigest() == golden["pdf_sha256"], "fixture PDF differs from the golden's"
    return pdf.primitives_to_golden(pdf.extract_primitives(data))


@pytest.mark.parametrize("section", ["lines", "curves", "letters", "paths"])
def test_section_equals_golden(fixture_sections, golden, section):
    want = golden["sections"][section]
    assert len(fixture_sections[section]) == want["count"]
    assert DIGEST.digest(fixture_sections[section]) == want["sha256"]


def test_page_size_equals_golden(fixture_sections, golden):
    assert DIGEST.canonical(fixture_sections["page_width"]) == golden["scalars"]["page_width"]
    assert DIGEST.canonical(fixture_sections["page_height"]) == golden["scalars"]["page_height"]


# ---------------------------------------------------------------- synthetic PDFs

def _pdf(content, page_extra=b"", resources=b"", mediabox=b"0 0 200 100", indirect_objects=()):
    """A minimal one-page PDF with a correct xref table."""
    chunks = content if isinstance(content, list) else [content]
    contents_ref = (b"[" + b" ".join(f"{i + 4} 0 R".encode() for i in range(len(chunks))) + b"]"
                    if isinstance(content, list) else b"4 0 R")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [" + mediabox + b"] /Contents " + contents_ref + b" "
        b"/Resources << " + resources + b" >> " + page_extra + b">>",
    ]
    objects.extend(b"<< /Length " + str(len(chunk)).encode() + b" >>\nstream\n" + chunk
                   + b"\nendstream" for chunk in chunks)
    objects.extend(indirect_objects)
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


HELVETICA = b"/Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"


@pytest.mark.parametrize("set_width", [b"/Heavy gs", b"0.75 w"], ids=["extgstate", "operator"])
def test_plot_pen_widths_use_physical_scale_and_restore_graphics_state(set_width):
    data = _pdf(
        b"1 0 0 RG 0.5 w 5 5 m 25 5 l S "
        b"q 0 2 -2 0 100 0 cm " + set_width + b" 5 10 m 25 10 l S Q "
        b"5 15 m 25 15 l S "
        b"q /Invisible gs 5 20 m 25 20 l S Q",
        resources=b"/ExtGState << /Heavy << /LW 0.75 >> /Invisible << /CA 0 >> >>",
    )
    result = pdf.audit_plot_pen_widths(data, [
        pdf.PlotPenBand("module", (1, 0, 0), 0.17, 0.18),
        pdf.PlotPenBand("tag", (0, 0, 1), 0.13, 0.18),
    ])
    assert result.missing_roles == ("tag",)
    assert [(s.role, s.page, s.bounds, s.outcome) for s in result.strokes] == [
        ("module", 1, (5, 5, 25, 5), "within_band"),
        ("module", 1, (80, 10, 80, 50), "above_maximum"),
        ("module", 1, (5, 15, 25, 15), "within_band"),
    ]
    assert [s.width_mm for s in result.strokes] == pytest.approx(
        [points * 25.4 / 72 for points in (0.5, 1.5, 0.5)]
    )


def test_plot_pen_widths_use_the_paint_transform_for_inherited_form_width():
    form_content = b"5 5 m 25 5 l S"
    form = (b"<< /Type /XObject /Subtype /Form /BBox [0 0 30 10] "
            b"/Matrix [3 0 0 3 0 0] /Length " + str(len(form_content)).encode()
            + b" >>\nstream\n" + form_content + b"\nendstream")
    data = _pdf(
        b"1 0 0 RG 2 0 0 2 0 0 cm 0.5 w /Detail Do 5 20 m 25 20 l S",
        resources=b"/XObject << /Detail 5 0 R >>",
        indirect_objects=[form],
    )
    result = pdf.audit_plot_pen_widths(data, [pdf.PlotPenBand("module", (1, 0, 0), 0.17, 0.18)])
    assert [s.bounds for s in result.strokes] == [(30, 30, 150, 30), (10, 40, 50, 40)]
    assert [s.width_mm for s in result.strokes] == pytest.approx([3 * 25.4 / 72, 25.4 / 72])


def test_plot_pen_widths_report_nonscalar_width_and_reject_ambiguous_roles():
    data = _pdf(b"1 0 0 RG 0 w 5 5 m 25 5 l S 0.5 w 2 0 0 1 0 0 cm 5 10 m 25 10 l S")
    band = pdf.PlotPenBand("module", (1, 0, 0), 0.17, 0.18)
    report = pdf.audit_plot_pen_widths(data, [band])
    assert [(s.width_mm, s.outcome) for s in report.strokes] == [
        (None, "device_hairline"),
        (None, "nonuniform_transform"),
    ]
    with pytest.raises(ValueError, match="distinct roles and RGB colors"):
        pdf.audit_plot_pen_widths(data, [band, pdf.PlotPenBand("tag", band.rgb, 0.13, 0.18)])


def test_page_schedule_uses_painted_glyph_order_and_preserves_repeats():
    data = _pdf(
        b"BT /F1 10 Tf "
        b"1 0 0 1 5 20 Tm (S02) Tj "
        b"1 0 0 1 40 80 Tm (S02) Tj "
        b"1 0 0 1 5 80 Tm [(S01) 0 (\\(A\\))] TJ "
        b"1 0 0 1 5 90 Tm 3 Tr (S02) Tj "
        b"1 0 0 1 5 95 Tm 7 Tr (S02) Tj ET",
        resources=HELVETICA,
    )
    expected = ("S01(A)", "S02", "S02")
    assert pdf.audit_page_schedule(data, [expected]) == [pdf.PageScheduleMatch(1, expected, expected)]
    wrong_order = ("S02", "S01(A)", "S02")
    result, = pdf.audit_page_schedule(data, [wrong_order])
    assert result.observed == expected
    assert not result.matches
    assert list(pdf.iter_page_placements(data, [wrong_order])) == [(
        pdf.PageTagPlacement("S02", 5, 20),
        pdf.PageTagPlacement("S02", 40, 80),
        pdf.PageTagPlacement("S01(A)", 5, 80),
    )]


@pytest.mark.parametrize(("media", "page_extra", "origin"), [
    (b"0 0 200 100", b"/CropBox [10 20 180 90]", (20, 25)),
    (b"0 0 200 100", b"/Rotate 90", (45, 170)),
    (b"0 0 200 100", b"/Rotate 180", (170, 55)),
    (b"0 0 200 100", b"/Rotate -90", (55, 30)),
    (b"0 0 200 100", b"/CropBox [10 20 180 90] /Rotate 90", (25, 150)),
    (b"10 15 200 100", b"/CropBox [0 0 180 90]", (20, 30)),
    (b"0 0 200 100", b"/CropBox [10 20 180 90] /Rotate 90 /UserUnit 2", (50, 300)),
    (b"0 0 200 100", b"/CropBox [10 20 180 90] /Rotate 180 /UserUnit 0.5", (75, 22.5)),
    (b"10 15 200 100", b"/CropBox [0 0 180 90] /UserUnit 3", (60, 90)),
])
def test_page_schedule_measures_origins_from_visible_edges(media, page_extra, origin):
    data = _pdf(b"BT /F1 10 Tf 30 45 Td (S01) Tj ET", resources=HELVETICA,
                mediabox=media, page_extra=page_extra)
    assert list(pdf.iter_page_placements(data, [("S01",)])) == [(
        pdf.PageTagPlacement("S01", *origin),
    )]


@pytest.mark.parametrize(("page_extra", "code"), [
    (b"/CropBox [210 0 300 80]", "PAGE_BOX_UNSUPPORTED"),
    (b"/Rotate 45", "PAGE_ROTATION_UNSUPPORTED"),
    (b"/UserUnit 0", "PAGE_UNIT_UNSUPPORTED"),
    (b"/UserUnit -1", "PAGE_UNIT_UNSUPPORTED"),
    (b"/UserUnit 75001", "PAGE_UNIT_UNSUPPORTED"),
    (b"/UserUnit true", "PAGE_UNIT_UNSUPPORTED"),
])
def test_page_schedule_rejects_invalid_visible_frame(page_extra, code):
    with pytest.raises(SolarEdgePdfError, match=code):
        pdf.audit_page_schedule(_pdf(b"", page_extra=page_extra), [()])


@pytest.mark.parametrize(("first_matrix", "second_matrix", "between", "observed"), [
    (b"1 0 0 1 5 80", b"1 0 0 1 11.67 80", b"", ("S01",)),
    (b"0 1 -1 0 5 50", b"0 1 -1 0 5 56.67", b"", ("S01",)),
    (b"-1 0 0 -1 50 80", b"-1 0 0 -1 43.33 80", b"", ("S01",)),
    (b"1 0 0 1 5 80", b"1 0 0 1 12 80", b"", ()),
    (b"1 0 0 1 5 80", b"1 0 0 1 11.67 81", b"", ()),
    (b"1 0 0 1 5 80", b"-1 0 0 -1 11.67 80", b"", ()),
    (b"1 0 0 1 5 80", b"1 0 0 1 11.67 80",
     b"q BT /F1 10 Tf 3 Tr (hidden) Tj ET Q ", ()),
])
def test_page_schedule_joins_only_contiguous_painted_runs(first_matrix, second_matrix, between, observed):
    data = _pdf(
        b"q BT /F1 10 Tf " + first_matrix + b" Tm (S) Tj ET Q " + between
        + b"q BT /F2 10 Tf " + second_matrix + b" Tm (01) Tj ET Q",
        resources=HELVETICA[:-2] + b"/F2 << /Type /Font /Subtype /Type1 /BaseFont /Courier >> >>",
    )
    result, = pdf.audit_page_schedule(data, [("S01",)])
    assert result.observed == observed


def test_page_schedule_does_not_join_distinct_approved_labels():
    data = _pdf(b"BT /F1 10 Tf 5 80 Td (S) Tj (01) Tj ET", resources=HELVETICA)
    result, = pdf.audit_page_schedule(data, [("S", "01", "S01")])
    assert result.observed == ("S", "01")


def test_page_schedule_does_not_join_parent_and_form_text():
    form_content = b"BT /F1 10 Tf 11.67 80 Td (01) Tj ET"
    form = (b"<< /Type /XObject /Subtype /Form /BBox [0 0 200 100] /Resources << "
            + HELVETICA + b" >> /Length " + str(len(form_content)).encode()
            + b" >>\nstream\n" + form_content + b"\nendstream")
    data = _pdf(
        b"BT /F1 10 Tf 5 80 Td (S) Tj ET /Detail Do",
        resources=HELVETICA + b" /XObject << /Detail 5 0 R >>",
        indirect_objects=[form],
    )
    result, = pdf.audit_page_schedule(data, [("S01",)])
    assert result.observed == ()


@pytest.mark.parametrize("clip_operator", [b"W n", b"W* S"])
def test_page_schedule_excludes_clipped_text_and_restores_clip(clip_operator):
    data = _pdf(
        b"q 0 0 30 100 re " + clip_operator
        + b" BT /F1 10 Tf 80 80 Td (S01) Tj ET "
        b"BT /F1 10 Tf 5 60 Td (S02) Tj ET "
        b"BT /F1 10 Tf 29 40 Td (S03) Tj ET Q "
        b"BT /F1 10 Tf 80 20 Td (S04) Tj ET",
        resources=HELVETICA,
    )
    result, = pdf.audit_page_schedule(data, [("S01", "S02", "S03", "S04")])
    assert result.observed == ("S02", "S03", "S04")
    assert len(pdf.extract_primitives(data).letters) == 12


def test_page_schedule_tracks_fill_stroke_and_partial_opacity():
    data = _pdf(
        b"q /NoFill gs BT /F1 10 Tf 5 80 Td (S01) Tj "
        b"0 -10 Td 2 Tr (S02) Tj ET "
        b"/NoStroke gs BT /F1 10 Tf 5 60 Td 2 Tr (S03) Tj ET Q "
        b"q /NoStroke gs BT /F1 10 Tf 5 50 Td 1 Tr (S04) Tj "
        b"0 -10 Td 6 Tr (S05) Tj ET Q "
        b"BT /F1 10 Tf 5 30 Td (S06) Tj ET",
        resources=HELVETICA + b" /ExtGState << /NoFill << /ca 0 >> /NoStroke << /CA 0 >> >>",
    )
    expected = ("S02", "S05", "S06")
    assert pdf.audit_page_schedule(data, [expected]) == [pdf.PageScheduleMatch(1, expected, expected)]
    assert len(pdf.extract_primitives(data).letters) == 18


def test_page_schedule_inherits_opacity_in_forms_and_restores_parent():
    form_content = (b"BT /F1 10 Tf 5 10 Td (S01) Tj ET "
                    b"/Fade gs BT /F1 10 Tf 5 5 Td (S02) Tj ET")
    form = (b"<< /Type /XObject /Subtype /Form /BBox [0 0 100 20] "
            b"/Matrix [1 0 0 1 20 60] /Resources << " + HELVETICA
            + b" /ExtGState << /Fade << /ca 0.5 >> >> >> /Length "
            + str(len(form_content)).encode() + b" >>\nstream\n" + form_content + b"\nendstream")
    data = _pdf(
        b"q /NoFill gs /Detail Do BT /F1 10 Tf 5 50 Td (S03) Tj ET Q "
        b"BT /F1 10 Tf 5 40 Td (S04) Tj ET",
        resources=HELVETICA + b" /XObject << /Detail 5 0 R >> /ExtGState << /NoFill 6 0 R >>",
        indirect_objects=[form, b"<< /ca 0 >>"],
    )
    expected = ("S02", "S04")
    assert pdf.audit_page_schedule(data, [expected]) == [pdf.PageScheduleMatch(1, expected, expected)]


def test_page_schedule_distinguishes_absent_and_empty_pages():
    data = _pdf(b"")
    present, missing = pdf.audit_page_schedule(data, [(), ()])
    assert present == pdf.PageScheduleMatch(1, (), ())
    assert present.matches
    assert missing == pdf.PageScheduleMatch(2, (), None)
    assert not missing.matches
    unexpected, = pdf.audit_page_schedule(data, [])
    assert unexpected == pdf.PageScheduleMatch(1, None, ())
    assert not unexpected.matches


@pytest.mark.parametrize(("properties", "named", "replacement"), [
    (b"<< /ActualText (B207) >>", b"", "B207"),
    (b"/CopyLabel", b" /Properties << /CopyLabel << /ActualText <FEFF00430033> >> >>", "C3"),
    (b"<< /ActualText <EFBBBF42C3A9> >>", b"", "Bé"),
    (b"<< /ActualText () >>", b"", ""),
])
def test_copy_text_audit_decodes_single_label(properties, named, replacement):
    label = b"BT /F1 10 Tf 5 6 Td [(A1) 0 (04)] TJ ET"
    data = _pdf(b"/Span " + properties + b" BDC " + label + b" EMC", resources=HELVETICA + named)
    assert pdf.audit_copy_text(data, ["A104"]) == [pdf.CopyTextMismatch(1, "A104", replacement, 5, 6)]
    assert pdf.audit_copy_text(data, ["X01"]) == []
    assert pdf.extract_primitives(data) == pdf.extract_primitives(_pdf(label, resources=HELVETICA))


def test_copy_text_audit_uses_outer_span_and_skips_unpainted_and_exact_labels():
    data = _pdf(
        b"/Span << /ActualText (outer) >> BDC /Span << /ActualText (inner) >> BDC "
        b"BT /F1 10 Tf 5 6 Td (A104) Tj ET EMC EMC "
        b"/Span << /ActualText (invisible) >> BDC BT /F1 10 Tf 3 Tr (A104) Tj ET EMC "
        b"/Span << /ActualText (A104) >> BDC BT /F1 10 Tf 0 Tr (A104) Tj ET EMC",
        resources=HELVETICA,
    )
    assert pdf.audit_copy_text(data, ["A104"]) == [pdf.CopyTextMismatch(1, "A104", "outer", 5, 6)]


def test_copy_text_audit_enforces_replacement_byte_budget(monkeypatch):
    data = _pdf(b"/Span << /ActualText (AB) >> BDC EMC "
                b"/Span << /ActualText (CD) >> BDC EMC")
    monkeypatch.setattr(pdf, "MAX_COPY_TEXT_BYTES", 3)
    assert pdf.extract_primitives(data).letters == []
    with pytest.raises(SolarEdgePdfError, match="PDF_RESOURCE_LIMIT: replacement text bytes"):
        pdf.audit_copy_text(data, ["A104"])


def test_copy_text_audit_excludes_transparent_replacement():
    data = _pdf(
        b"q /Fade gs /Span << /ActualText (hidden) >> BDC "
        b"BT /F1 10 Tf 5 80 Td (A104) Tj ET EMC Q "
        b"/Span << /ActualText (shown) >> BDC BT /F1 10 Tf 5 70 Td (A104) Tj ET EMC",
        resources=HELVETICA + b" /ExtGState << /Fade << /ca 0 /CA 0 >> >>",
    )
    assert pdf.audit_copy_text(data, ["A104"]) == [pdf.CopyTextMismatch(1, "A104", "shown", 5, 70)]


def _spot_resources(colorant):
    return (b"/ColorSpace << /Ink [/Separation /" + colorant + b" /DeviceRGB "
            b"<< /FunctionType 2 /Domain [0 1] /C0 [1 1 1] /C1 [0 0 1] /N 1 >>] >>")


def test_stroke_ink_audit_tracks_separation_and_device_colors():
    data = _pdf(
        b"/Ink CS /Ink cs 0.25 scn 1 1 2 2 re B "
        b"q 0 0 1 RG 4 4 2 2 re S Q "
        b"0.5 SCN 7 7 2 2 re S 10 10 2 2 re f",
        resources=_spot_resources(b"TagOutline"),
    )
    assert pdf.audit_stroke_inks(data) == [
        pdf.StrokeInk(1, (1, 1, 3, 3), "Separation", "TagOutline", (1.0,)),
        pdf.StrokeInk(1, (4, 4, 6, 6), "DeviceRGB", None, (0, 0, 1)),
        pdf.StrokeInk(1, (7, 7, 9, 9), "Separation", "TagOutline", (0.5,)),
    ]
    with pytest.raises(SolarEdgePdfError, match="COLORSPACE_UNSUPPORTED: Ink"):
        pdf.extract_primitives(data)


def test_stroke_ink_audit_resolves_form_resources_and_restores_parent():
    form_content = b"1 1 2 2 re S /Ink CS 0.75 SCN 4 4 2 2 re S"
    form = (b"<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] "
            b"/Matrix [1 0 0 1 20 30] /Resources << " + _spot_resources(b"OtherInk")
            + b" >> /Length " + str(len(form_content)).encode()
            + b" >>\nstream\n" + form_content + b"\nendstream")
    data = _pdf(
        b"/Ink CS 0.5 SCN /Detail Do 7 7 2 2 re S",
        resources=_spot_resources(b"TagOutline") + b" /XObject << /Detail 5 0 R >>",
        indirect_objects=[form],
    )
    assert pdf.audit_stroke_inks(data) == [
        pdf.StrokeInk(1, (21, 31, 23, 33), "Separation", "TagOutline", (0.5,)),
        pdf.StrokeInk(1, (24, 34, 26, 36), "Separation", "OtherInk", (0.75,)),
        pdf.StrokeInk(1, (7, 7, 9, 9), "Separation", "TagOutline", (0.5,)),
    ]


@pytest.mark.parametrize("operands", [b"", b"-0.1", b"1.1", b"0.3 0.5", b"/Named"])
def test_stroke_ink_audit_rejects_malformed_separation_tints(operands):
    data = _pdf(b"/Ink CS " + operands + b" SCN 1 1 2 2 re S",
                resources=_spot_resources(b"TagOutline"))
    with pytest.raises(SolarEdgePdfError, match="BAD_OPERAND"):
        pdf.audit_stroke_inks(data)


def test_indirect_content_array_matches_single_stream():
    chunks = [b"1 0 0 RG 10 10 m 20 20 l S\n", b"BT /F1 10 Tf 20 20 Td (1.1) Tj ET\n"]
    single = pdf.extract_primitives(_pdf(b"".join(chunks), resources=HELVETICA))
    multiple = pdf.extract_primitives(_pdf(chunks, resources=HELVETICA))
    assert pdf.primitives_to_golden(multiple) == pdf.primitives_to_golden(single)


@pytest.mark.parametrize("remaining", [-1, 0, 1])
def test_indirect_content_array_total_bound(monkeypatch, remaining):
    chunks = [b"1 0 0 RG 10 10 m 20 20 l S\n", b"BT /F1 10 Tf 20 20 Td (1.1) Tj ET\n"]
    monkeypatch.setattr(pdf, "MAX_CONTENT_BYTES", sum(map(len, chunks)) + remaining)
    if remaining < 0:
        with pytest.raises(SolarEdgePdfError, match="CONTENT_TOO_LARGE"):
            pdf.extract_primitives(_pdf(chunks, resources=HELVETICA))
    else:
        result = pdf.extract_primitives(_pdf(chunks, resources=HELVETICA))
        assert "".join(letter[0] for letter in result.letters) == "1.1"


def test_feed_a_is_raw_flipped_and_ignores_q_restore():
    prims = pdf.extract_primitives(_pdf(
        b"1 0 0 RG 10 10 m 20 30 l 40 50 60 70 80 90 c S "
        b"q 0 1 0 RG Q 5 5 m 6 6 l S 7 7 m 8 8 9 9 v S"))
    assert prims.page_height == 100.0
    assert prims.lines[0] == (10.0, 90.0, 20.0, 70.0, (1.0, 0.0, 0.0))
    assert prims.curves[0] == (20.0, 70.0, 40.0, 50.0, 60.0, 30.0, 80.0, 10.0, (1.0, 0.0, 0.0))
    # RG inside q..Q persists for feed A, as the converter never restores it.
    assert prims.lines[1][4] == (0.0, 1.0, 0.0)
    # v: the first control point is the current point.
    assert prims.curves[1] == (7.0, 93.0, 7.0, 93.0, 8.0, 92.0, 9.0, 91.0, (0.0, 1.0, 0.0))
    # Feed B does restore: the path painted after Q carries the stroke colour set before q.
    assert prims.paths[1][4] == (1.0, 0.0, 0.0)


def test_path_bbox_uses_bezier_extrema_not_control_points():
    prims = pdf.extract_primitives(_pdf(b"0 0 1 rg 10 10 m 10 40 40 44 40 20 c b"))
    filled, stroked, bbox, fill, stroke = prims.paths[0]
    assert filled and stroked
    ys = [pdf._bezier_value(10, 40, 44, 20, t / 100000) for t in range(100001)]
    assert bbox[:3] == (10.0, 10.0, 40.0)
    assert bbox[3] == pytest.approx(max(ys), abs=1e-6)
    assert bbox[3] < 44  # the control-point hull would reach 44
    assert fill == (0.0, 0.0, 1.0)
    assert stroke is None  # DeviceGray stroke: not an RGB colour


def test_bezier_with_zero_leading_coefficient_keeps_end_points():
    # PdfPig solves the derivative as a quadratic and divides by 2a; with a == 0 both roots are
    # inf/NaN, so a symmetric bulge is not widened. Ported as read from PdfPig 0.1.13; the
    # fixture has no such curve, so the golden does not cover this branch.
    assert pdf._bezier_extent(10, 40, 40, 10) == (10, 10)


def test_letters_origin_and_width():
    prims = pdf.extract_primitives(_pdf(b"BT /F1 10 Tf 5 6 Td (AB) Tj ET", resources=HELVETICA))
    (a, ax, ay, aw), (b, bx, by, _bw) = prims.letters
    assert (a, b) == ("A", "B")
    assert (ax, ay) == (5.0, 6.0) and by == 6.0
    assert aw == pytest.approx(6.67, abs=1e-9)
    assert bx == pytest.approx(5.0 + 6.67, abs=1e-9)


@pytest.mark.parametrize("data, code", [
    (b"not a pdf", "NOT_A_PDF"),
    (b"%PDF-1.4\n garbage", "MALFORMED_PDF"),
    (_pdf(b"10 m"), "MISSING_OPERANDS"),
    (_pdf(b"/x 10 m"), "BAD_OPERAND"),
    (_pdf(b"/CS0 CS"), "COLORSPACE_UNSUPPORTED"),
    (_pdf(b"BT /F9 10 Tf (A) Tj ET"), "UNDEFINED_FONT"),
    (_pdf(b"", page_extra=b"/Rotate 90 "), "PAGE_ROTATION_UNSUPPORTED"),
    (_pdf(b"", mediabox=b"10 10 200 100"), "PAGE_BOX_UNSUPPORTED"),
])
def test_refuses_malformed_or_unsupported(data, code):
    with pytest.raises(SolarEdgePdfError) as err:
        pdf.extract_primitives(data)
    assert err.value.code == code


def test_refuses_oversize_pdf(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_PDF_BYTES", 64)
    with pytest.raises(SolarEdgePdfError) as err:
        pdf.extract_primitives(_pdf(b"1 0 0 RG"))
    assert err.value.code == "PDF_TOO_LARGE"


def _object_stream(data, count, first):
    import zlib
    from pdfminer.psparser import LIT
    return pdf.PDFStream({"Type": LIT("ObjStm"), "N": count, "First": first,
                          "Filter": LIT("FlateDecode")}, zlib.compress(data))


def _object_document():
    doc = object.__new__(pdf._BoundedPDFDocument)
    doc.object_stream_bytes = doc.object_stream_objects = 0
    return doc


def test_object_stream_below_limit_and_exact_index():
    from pdfminer.psparser import KWD
    objects, count = _object_document()._get_objects(_object_stream(b"5 0 8 5 null\n42\n", 2, 8))
    assert count == 2
    assert objects == [5, 0, 8, 5, KWD(b"null"), 42]


def test_object_stream_refuses_count_before_decode(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_OBJECT_STREAM_OBJECTS", 1)
    stream = _object_stream(b"not decoded", 2, 0)
    with pytest.raises(SolarEdgePdfError, match="RESOURCE_LIMIT"):
        _object_document()._get_objects(stream)
    assert stream.data is None


def test_object_stream_expansion_is_bounded(monkeypatch):
    import tracemalloc
    stream = _object_stream(b"5 0 " + b" " * (4 * 1024 * 1024), 1, 4)
    monkeypatch.setattr(pdf, "MAX_OBJECT_STREAM_BYTES", 65536)
    tracemalloc.start()
    try:
        with pytest.raises(SolarEdgePdfError, match="RESOURCE_LIMIT"):
            _object_document()._get_objects(stream)
        assert tracemalloc.get_traced_memory()[1] < 512 * 1024
    finally:
        tracemalloc.stop()
    assert stream.data is None


@pytest.mark.parametrize("data,count,first", [
    (b"5 0 null null\n", 1, 4),
    (b"5 0 5 5 null\n42\n", 2, 8),
    (b"5 0 8 0 null\n42\n", 2, 8),
    (b"5 0 null\n", True, 4),
])
def test_object_stream_rejects_false_or_conflicting_indexes(data, count, first):
    with pytest.raises(SolarEdgePdfError, match="MALFORMED_PDF"):
        _object_document()._get_objects(_object_stream(data, count, first))


def test_object_stream_document_total_is_cumulative(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_OBJECT_STREAM_OBJECTS", 1)
    doc = _object_document()
    assert doc._get_objects(_object_stream(b"5 0 null\n", 1, 4))[1] == 1
    with pytest.raises(SolarEdgePdfError, match="RESOURCE_LIMIT"):
        doc._get_objects(_object_stream(b"8 0 null\n", 1, 4))


def test_cmap_replacement_is_checked_before_mapping(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_CMAP_REPLACEMENT", 2)
    manager = pdf._ResourceManager()
    cmap = pdf._BoundedUnicodeMap(manager)
    cmap.add_cid2unichr(1, "AB".encode("utf-16-be"))
    assert cmap.cid2unichr == {1: "AB"}
    with pytest.raises(SolarEdgePdfError, match="RESOURCE_LIMIT"):
        cmap.add_cid2unichr(2, "ABC".encode("utf-16-be"))
    assert cmap.cid2unichr == {1: "AB"}


def test_cmap_entries_are_cumulative_even_for_repeated_cid(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_CMAP_ENTRIES", 2)
    manager = pdf._ResourceManager()
    one, two = pdf._BoundedUnicodeMap(manager), pdf._BoundedUnicodeMap(manager)
    one.add_cid2unichr(1, b"\x00A")
    two.add_cid2unichr(1, b"\x00B")
    with pytest.raises(SolarEdgePdfError, match="RESOURCE_LIMIT"):
        two.add_cid2unichr(1, b"\x00C")
    assert two.cid2unichr == {1: "B"}


def test_cmap_inheritance_is_explicitly_unsupported():
    import io
    parser = pdf._BoundedCMapParser(pdf._BoundedUnicodeMap(pdf._ResourceManager()),
                                    io.BytesIO(b"begincmap /Identity-H usecmap endcmap"))
    with pytest.raises(SolarEdgePdfError, match="CMAP_INHERITANCE_UNSUPPORTED"):
        parser.run()


@pytest.mark.parametrize("text,refused", [(b"ABC", False), (b"ABCD", True)])
def test_extracted_character_budget_before_append(monkeypatch, text, refused):
    monkeypatch.setattr(pdf, "MAX_TEXT_CHARACTERS", 3)
    data = _pdf(b"BT /F1 10 Tf (" + text + b") Tj ET", resources=HELVETICA)
    if refused:
        with pytest.raises(SolarEdgePdfError, match="RESOURCE_LIMIT"):
            pdf.extract_primitives(data)
    else:
        assert "".join(item[0] for item in pdf.extract_primitives(data).letters) == "ABC"


@pytest.mark.parametrize("unit", [b"1", b"1.0", b"null"])
def test_page_unit_one_keeps_labels(unit):
    # pdfminer discards null dictionary values, as an absent optional PDF entry.
    value = pdf.extract_primitives(_pdf(b"BT /F1 4 Tf (1.1) Tj ET", resources=HELVETICA,
                                        page_extra=b"/UserUnit " + unit + b" "))
    assert "".join(item[0] for item in value.letters) == "1.1"


@pytest.mark.parametrize("unit", [b"2", b"0", b"-1", b"/NaN", b"9" * 310,
                                  b"true", b"[1]", b"4 0 R"])
def test_page_unit_outside_proven_subset_refuses(unit):
    with pytest.raises(SolarEdgePdfError, match="PAGE_UNIT_UNSUPPORTED"):
        pdf.extract_primitives(_pdf(b"", page_extra=b"/UserUnit " + unit + b" "))


def test_refuses_too_many_operators(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_OPERATORS", 3)
    with pytest.raises(SolarEdgePdfError) as err:
        pdf.extract_primitives(_pdf(b"1 0 0 RG 1 1 m 2 2 l S"))
    assert err.value.code == "TOO_MANY_OPERATORS"


def test_refuses_too_many_pages(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_PAGES", 0)
    with pytest.raises(SolarEdgePdfError) as err:
        pdf.extract_primitives(_pdf(b""))
    assert err.value.code == "TOO_MANY_PAGES"


def test_refuses_too_many_paths_and_letters(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_PATHS", 1)
    with pytest.raises(SolarEdgePdfError) as err:
        pdf.extract_primitives(_pdf(b"1 1 m 2 2 l S 3 3 m 4 4 l S"))
    assert err.value.code == "TOO_MANY_PATHS"
    monkeypatch.setattr(pdf, "MAX_LETTERS", 1)
    with pytest.raises(SolarEdgePdfError) as err:
        pdf.extract_primitives(_pdf(b"BT /F1 10 Tf (AB) Tj ET", resources=HELVETICA))
    assert err.value.code == "TOO_MANY_LETTERS"
