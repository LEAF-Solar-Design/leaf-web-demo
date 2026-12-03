"""Equipment intent follows string edits; only inverters own the equipment refresh."""
import copy

import pytest

from test_solar_ground_admission import admission_base, admission_equipped, _run, lsha
from test_solar_ground_equipment import (
    graph, service, pinned, converted, sized, strung, equip, slots,
    EQUIPPED_SHA, FixedDatetime, app_id,
)
from test_w1_equipment import case
from test_w1_solve_commit import transfer

import solar_equipment
from solar_design_graph import GraphValidationError


VALID = {"state": "valid", "reasons": []}
STALE = {"state": "stale", "reasons": ["upstream_corrected"]}
INVALID = {"state": "invalid", "reasons": ["upstream_corrected"]}

# All graph goldens below retain admission_equipped's corrected sizing evidence:
# settings.panels_in_sequence 27 -> 26; voc_cold.per_module
# 54.49452456029573 -> 56.22116500626802 V; voc_cold.string_voltage
# 1471.3521631279848 -> 1461.7502901629687 V. The stored sizing record has
# the same changes and now records accepted_string_length=26.
# Explicit module counts remain [3, 2] for swap/refresh, flip and conductors,
# [3] for delete/refresh, [] for delete-all, and [1, 4] for correction/refresh.
# Even delete-all retains settings and its sizing record, so its digest moves.


def requests(g):
    return g["extra"]["equipment"]["assignment_requests"]


def refresh(g, monkeypatch):
    return _run("solar-assign-equipment", g, {
        "expected_rev": g["rev"],
        "equipment": [{key: copy.deepcopy(item[key]) for key in solar_equipment.FIELDS}
                      for item in g["inverters"]],
        "assignments": copy.deepcopy(requests(g)),
    }, monkeypatch)


def delete(g, refs, monkeypatch):
    return _run("solar-string-delete", g, {
        "operation": "delete-strings", "expected_rev": g["rev"], "string_refs": refs,
    }, monkeypatch)


def swap(g, monkeypatch):
    return _run("solar-string-swap", g, {
        "operation": "swap-strings", "expected_rev": g["rev"],
        "string_refs": [s["id"] for s in g["strings"]],
    }, monkeypatch)


def assert_assignments(g, expected):
    assert requests(g) == expected
    assert g["inverters"][0]["input_assignments"] == [
        {key: request[key] for key in ("string_ref", "mppt_letter", "input_number")}
        for request in expected]


def test_delete_prunes_intent(admission_equipped, monkeypatch):
    g = admission_equipped
    out = delete(g, [g["strings"][1]["id"]], monkeypatch)
    assert out["rev"] == 6
    assert [s["id"] for s in out["strings"]] == [g["strings"][0]["id"]]
    assert [s["validity"] for s in out["strings"]] == [VALID]
    assert_assignments(out, requests(g)[:1])
    assert out["inverters"][0]["validity"] == STALE
    assert solar_equipment.equipment_ready(out) is True
    assert lsha(out) == "a9095b89a14f6c6551ca94367ae0c79bd4347537b56e6580427ae594b07be73e"


def test_equipment_refreshes_after_delete(admission_equipped, monkeypatch):
    g = admission_equipped
    deleted = delete(g, [g["strings"][1]["id"]], monkeypatch)
    out = refresh(deleted, monkeypatch)
    assert out["rev"] == 7
    assert out["inverters"][0]["validity"] == VALID
    assert solar_equipment.equipment_ready(out) is True
    assert lsha(out) == "01fb4e89638488a7a0e4aa297b2d3427486d3f7f6dd45fb8acaad1ab91d7afe9"


def test_delete_every_string_prunes_every_request(admission_equipped, monkeypatch):
    out = delete(admission_equipped, [s["id"] for s in admission_equipped["strings"]], monkeypatch)
    assert out["rev"] == 6 and out["strings"] == []
    assert_assignments(out, [])
    assert solar_equipment.equipment_ready(out) is False
    assert lsha(out) == "73579e727382a7f4c4a60edb89b9f71f2e8fa589740587eaa78904256be09c2b"


def test_swap_moves_intent_with_inputs(admission_equipped, monkeypatch):
    out = swap(admission_equipped, monkeypatch)
    expected = copy.deepcopy(requests(admission_equipped))
    expected[0]["string_ref"], expected[1]["string_ref"] = (
        expected[1]["string_ref"], expected[0]["string_ref"])
    assert out["rev"] == 6
    assert_assignments(out, expected)
    assert out["inverters"][0]["validity"] == VALID
    assert solar_equipment.equipment_ready(out) is True
    # Same fixture and swap as test_ground_admission_graph_tools[string_swap].
    assert lsha(out) == "7069e35a0b38d41aea315841e427bbd1d2d837f57c5798928e9e6cdc86f46252"


def test_equipment_preserves_swapped_inputs(admission_equipped, monkeypatch):
    swapped = swap(admission_equipped, monkeypatch)
    out = refresh(swapped, monkeypatch)
    assert out["rev"] == 7
    assert_assignments(out, requests(swapped))
    assert [a["string_ref"] for a in out["inverters"][0]["input_assignments"]] == [
        s["id"] for s in admission_equipped["strings"]][::-1]
    assert solar_equipment.equipment_ready(out) is True
    assert lsha(out) == "ef9bcf694f384f8e3de6a37ea51e83fd62edc3696f39dbb95f89ea58964f059a"


def test_correction_keeps_intent_and_stales_dependents(admission_equipped, monkeypatch):
    out = _run("solar-correct-string", admission_equipped, transfer(admission_equipped), monkeypatch)
    assert out["rev"] == 6
    assert [s["module_count"] for s in out["strings"]] == [1, 4]
    assert [s["validity"] for s in out["strings"]] == [STALE, STALE]
    assert out["inverters"][0]["validity"] == STALE
    assert requests(out) == requests(admission_equipped)
    assert solar_equipment.equipment_ready(out) is False
    assert lsha(out) == "f395ee0fd3b585cb1176af4de7cd1cd7369f8929239720c3e538e7f4acaf066e"


def test_equipment_refreshes_inverter_but_not_corrected_strings(admission_equipped, monkeypatch):
    corrected = _run("solar-correct-string", admission_equipped, transfer(admission_equipped), monkeypatch)
    out = refresh(corrected, monkeypatch)
    assert out["rev"] == 7
    assert [s["validity"] for s in out["strings"]] == [INVALID, INVALID]
    assert out["inverters"][0]["validity"] == VALID
    assert solar_equipment.equipment_ready(out) is False
    assert lsha(out) == "fc5beaa3d6391f87565acf7b481ab775fb47847a323bfb210108a311be3f3836"


@pytest.mark.parametrize("tool,digest", [
    ("solar-string-flip", "4b9af36f6696fc0c33c16f24477dfe06b5969bb828ca46574f5b8a04689829fc"),
    ("solar-string-conductors", "cabe29372ad943b750e6c7c6dd2056cb9478bddb39025e7f10e099f526125813"),
], ids=["flip", "conductors"])
def test_compatible_edits_keep_readiness(admission_equipped, monkeypatch, tool, digest):
    refs = [s["id"] for s in admission_equipped["strings"]]
    params = {"expected_rev": 5}
    if tool == "solar-string-flip":
        params.update(operation="flip-string", string_ref=refs[0])
    else:
        params.update(operation="set-conductors",
                      assignments=[{"string_ref": ref, "wire_gauge": "8 AWG"} for ref in refs])
    out = _run(tool, admission_equipped, params, monkeypatch)
    assert solar_equipment.equipment_ready(out) is True
    assert lsha(out) == digest


@pytest.mark.parametrize("index", [0, 1], ids=["first-string", "second-string"])
def test_rooftop_schedule_still_refuses_delete(case, monkeypatch, index):
    graph, params, _ = case
    g = solar_equipment.equipment_candidate(graph, params)
    before = copy.deepcopy(g)
    assert g["rev"] == 1
    with pytest.raises(GraphValidationError) as exc:
        delete(g, [g["strings"][index]["id"]], monkeypatch)
    assert exc.value.code == "STRING_REFERENCE_NOT_CLEARED"
    assert g == before and requests(g) == requests(before)


@pytest.mark.parametrize("previous,reasons,refreshed,expected", [
    (STALE, [], solar_equipment.INVERTER_REFRESHED_REASONS, VALID),
    (STALE, [], frozenset(), INVALID),
    ({"state": "invalid", "reasons": ["upstream_failure"]}, [],
     solar_equipment.INVERTER_REFRESHED_REASONS,
     {"state": "invalid", "reasons": ["upstream_failure"]}),
    ({"state": "stale", "reasons": []}, [], solar_equipment.INVERTER_REFRESHED_REASONS,
     {"state": "stale", "reasons": []}),
    ({"state": "stale", "reasons": ["upstream_corrected", "EQUIPMENT_POWER_EXCEEDED"]},
     ["EQUIPMENT_POWER_EXCEEDED"], solar_equipment.INVERTER_REFRESHED_REASONS,
     {"state": "invalid", "reasons": ["EQUIPMENT_POWER_EXCEEDED"]}),
    ({"state": "stale", "reasons": ["upstream_corrected", "upstream_failure"]}, [],
     solar_equipment.INVERTER_REFRESHED_REASONS,
     {"state": "invalid", "reasons": ["upstream_failure"]}),
], ids=["inverter-refreshed", "string-default", "failure-retained", "unexplained-stale",
        "power-still-exceeded", "mixed-upstream"])
def test_validity_refresh_ownership(previous, reasons, refreshed, expected):
    entity = {"validity": copy.deepcopy(previous)}
    if refreshed:
        solar_equipment._validity(entity, reasons, refreshed)
    else:
        solar_equipment._validity(entity, reasons)
    assert entity["validity"] == expected


def test_delete_keeps_surviving_request_exactly_in_order(admission_equipped, monkeypatch):
    # Swap first so the survivor uses input 1 rather than being implicitly renumbered.
    g = swap(admission_equipped, monkeypatch)
    expected = copy.deepcopy(requests(g)[1:])
    out = delete(g, [requests(g)[0]["string_ref"]], monkeypatch)
    assert requests(out) == expected
    assert [(r["mppt_letter"], r["input_number"]) for r in requests(out)] == [("A", 1)]


def test_delete_keeps_several_survivors_in_their_stored_order(admission_equipped, monkeypatch):
    g = copy.deepcopy(admission_equipped)
    r0 = requests(g)[0]
    r1 = requests(g)[1]
    x = copy.deepcopy(r0)
    x["string_ref"] = "survivor-x"
    y = copy.deepcopy(r0)
    y["string_ref"] = "survivor-y"
    g["extra"]["equipment"]["assignment_requests"] = copy.deepcopy([r0, x, r1, y])
    out = delete(g, [g["strings"][1]["id"]], monkeypatch)
    assert requests(out) == [r0, x, y]
    assert requests(out) != list(reversed([r0, x, y]))


def test_only_inverter_call_receives_refresh_reasons(admission_equipped, monkeypatch):
    g = delete(admission_equipped, [admission_equipped["strings"][1]["id"]], monkeypatch)
    original = solar_equipment._validity
    calls = []

    def recording(entity, reasons, refreshed=frozenset()):
        calls.append((entity["kind"], refreshed))
        return original(entity, reasons, refreshed)

    monkeypatch.setattr(solar_equipment, "_validity", recording)
    solar_equipment.equipment_candidate(g, {
        "expected_rev": g["rev"],
        "equipment": [{key: item[key] for key in solar_equipment.FIELDS} for item in g["inverters"]],
        "assignments": requests(g),
    })
    assert [value for kind, value in calls if kind == "inverter"] == [
        solar_equipment.INVERTER_REFRESHED_REASONS]
    assert [value for kind, value in calls if kind == "string"] == [frozenset()] * len(g["strings"])


def test_rooftop_refusal_keeps_stored_requests(case, monkeypatch):
    graph, params, _ = case
    g = solar_equipment.equipment_candidate(graph, params)
    before = copy.deepcopy(requests(g))
    with pytest.raises(GraphValidationError) as exc:
        delete(g, [g["strings"][0]["id"]], monkeypatch)
    assert exc.value.code == "STRING_REFERENCE_NOT_CLEARED"
    assert requests(g) == before
