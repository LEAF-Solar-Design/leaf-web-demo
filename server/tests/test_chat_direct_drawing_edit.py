"""Core direct-edit invariants: bounded selectors and source fidelity."""
import pytest

import dxf_intake
import project_blank_drawing
import project_drawing_write


edit = project_drawing_write._builtin("builtins/edit_drawing_entities.py")
inventory = project_drawing_write._builtin("builtins/list_drawing_entities.py")


def test_blank_add_is_spliced_and_reparsed():
    source = project_blank_drawing.build_blank_dxf()
    intake = dxf_intake.parse_dxf_bytes(source, source_name="blank")
    result, _ = edit.run(intake, {"added": [{"layer": "Walls",
        "rect": {"x": 0, "y": 0, "width": 20, "height": 10}}]})
    output = project_drawing_write.splice_authored(source, intake, result["mutations"])
    parsed = dxf_intake.parse_dxf_bytes(output, source_name="edited")
    assert len(parsed["polylines"]) == 1
    assert parsed["polylines"][0]["layer"] == "Walls"
    assert parsed["polylines"][0]["closed"] is True


def test_empty_selector_and_noop_refuse():
    intake = dxf_intake.parse_dxf_bytes(project_blank_drawing.build_blank_dxf(), source_name="blank")
    with pytest.raises(ValueError):
        edit.run(intake, {"remove_layers": ["Other"]})
    with pytest.raises(ValueError):
        edit.run(intake, {})
    assert inventory.run(intake, {"limit": 1})[0] == {"entities": [], "total": 0, "truncated": False}
