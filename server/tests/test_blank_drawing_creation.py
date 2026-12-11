"""Blank DXF invariants: no probe geometry and immediate editability."""
import pytest

import dxf_intake
import project_blank_drawing


def test_blank_dxf_has_no_entities_and_safe_layers():
    raw = project_blank_drawing.build_blank_dxf("Scratchpad", ("0", "Walls"), 4)
    intake = dxf_intake.parse_dxf_bytes(raw, source_name="blank")
    assert intake["polylines"] == []
    assert "0" in intake["layers"]
    assert "Walls" in intake["layers"]


@pytest.mark.parametrize("layers", [("0", "0"), ("0", "walls", "Walls"), ("|bad",)])
def test_duplicate_or_unsafe_layers_refuse(layers):
    with pytest.raises(ValueError):
        project_blank_drawing.build_blank_dxf(layers=layers)
