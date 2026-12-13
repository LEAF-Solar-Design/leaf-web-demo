"""Studio test runs distinguish an empty grid from an unexpected script failure."""

import pytest

from customization_service import _host_run_envelope


def envelope(delta, *, host="branch", code="grid_no_fit"):
    return _host_run_envelope(
        {"ok": False, "mode": "emulate", "error": code, "delta": delta},
        "roof-layout", 1.0, 5, host=host,
    )


def test_grid_no_fit_reports_only_confirmed_empty_delta():
    empty = {"created": [], "updated": [], "erased": []}
    result = envelope(empty)
    assert result["ok"] is False
    assert result["overlay"] is None
    assert result["result"]["delta"] == empty
    assert result["error"]["error_code"] == "BAD_PARAMS"
    assert "setback" in result["error"]["message"]
    assert result["error"]["actor"] == "user"


@pytest.mark.parametrize("delta", [
    None, {}, {"created": [], "updated": []},
    {"created": ["1"], "updated": [], "erased": []},
    {"created": [], "updated": ["1"], "erased": []},
    {"created": [], "updated": [], "erased": ["1"]},
])
def test_incomplete_or_nonempty_delta_does_not_claim_no_edits(delta):
    assert envelope(delta)["error"]["error_code"] == "WORKITEM_FAILED"


def test_other_host_and_unrelated_errors_stay_generic():
    empty = {"created": [], "updated": [], "erased": []}
    assert envelope(empty, host="revit")["error"]["error_code"] == "WORKITEM_FAILED"
    assert envelope(empty, code="script_error")["error"]["error_code"] == "WORKITEM_FAILED"
