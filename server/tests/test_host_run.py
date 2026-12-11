"""leaf.host-run/v1 section 3: POST /api/author/stages/{id}/test-run (harness mocked)."""
import io
import json
import zipfile
from collections import OrderedDict
from dataclasses import replace

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import customization_service
import deps
from customization_authority import TenantBinding
from customization_models import ChangeSet, ChangeState
from customization_service import CustomizationService, CustomizationServiceError
from routers import author as author_router
from branch_tools import plan_export

NAME = "panel-gap-check"
TENANT = "tenant-a"
AUTHOR = "auth0|alice"
CHANGE = "12345678-1234-1234-1234-123456789abc"
URL = f"/api/author/stages/{CHANGE}/test-run"
PACKAGE = {
    "tool.json": json.dumps({"name": NAME, "version": "1.2.0"}),
    "main.csx": 'return new { ok = true };\n',
    "lib/helper.csx": "int Metres(int value) => value;\n",
}


def package_zip(files=PACKAGE, slug=NAME, target=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, text in files.items():
            archive.writestr(f"{slug}/{path}", text)
    return buffer.getvalue(), {"Content-Disposition": f'attachment; filename="{slug}.zip"',
                               "X-Leaf-Source-Commit": "a" * 40,
                               **({"X-Leaf-Package-Target": target} if target else {})}


class FakeService:
    """The real host_test_run over a stubbed stage_source (stage_source has its own suite)."""
    host_test_run = CustomizationService.host_test_run
    stage_manifest = CustomizationService.stage_manifest

    def __init__(self, package=None, error=None):
        self.package, self.error, self.calls = package or package_zip(), error, []

    def stage_source(self, *, tenant, change_set_id, admit_review_call, package=False):
        self.calls.append({"change_set_id": change_set_id, "package": package})
        if self.error is not None:
            raise self.error
        return self.package


class FakeResponse:
    def __init__(self, status=200, body=None, raw=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._raw = raw if raw is not None else json.dumps(body).encode()

    def iter_content(self, chunk_size):
        for start in range(0, len(self._raw), chunk_size):
            yield self._raw[start:start + chunk_size]

    def close(self):
        pass


def test_aps_plan_export_closed_grammar_and_ephemeral_cancel():
    first = {"created": [{"type": "Polyline", "handle": "A1", "closed": True,
                           "points": [[0, 0], [4, 0], [4, 3], [0, 0]]},
                          {"type": "Circle", "handle": "A2", "center": [1, 2], "radius": 2}]}
    second = {"erased": ["A1", "B2"], "created": [{"type": "DBText"}]}
    text, warnings = plan_export.emulated_deltas_to_plan([first, second])
    # Ephemeral A1 cancels out; erasing preexisting B2 is refused, never a REMOVE.
    assert text == "ADDCIRCLE|0|1,2,0|2"
    assert warnings == ["unsupported entity type: DBText",
                        "erased existing entity not expressible as creation-only plan: B2"]
    doc = plan_export.build_plan_document([text, "REMOVE|B2"], base_sha256="A" * 64)
    assert doc.plan_bytes.startswith(b"LEAF_MUTATION_PLAN|2\nBASE_SHA256|" + b"a" * 64)
    assert (doc.expected_added, doc.expected_removed) == (1, 1)
    for invalid in ([], ["LEAF_MUTATION_PLAN|2"], ["REMOVE|GG"],
                    ["ADDLINE|0|0,0,0|0,0,0"], ["ADD|0|0,0,1|0|0,0;1,1"],
                    ["REMOVE|A\nREMOVE|B"]):
        with pytest.raises(ValueError):
            plan_export.validate_plan_lines(invalid)


def test_aps_plan_export_v3_and_handle_delta():
    lines = ["ADDINSERT|0|Door|1,2,0|0|1,1,1",
             "ADDDIMALIGNED|0|Standard|0,0,0|1,0,0|0,1,0"]
    assert plan_export.validate_plan_lines(lines)[1:] == (3, 2, 0)
    before = {"polylines": [{"handle": "A"}], "circles": [{"handle": "B"}]}
    after = {"polylines": [{"handle": "a"}], "arcs": [{"handle": "C"}]}
    assert plan_export.count_intake_entity_delta(before, after) == (1, 1)


def test_aps_plan_geometry_rejects_wrong_shape_with_same_handle_counts():
    before = {"polylines": [{"handle": "A", "layer": "0", "closed": False,
                             "pts": [[0, 0, 0], [1, 0, 0]]}]}
    requested = ["ADDLINE|0|2,0,0|3,0,0"]
    correct = {"polylines": [*before["polylines"],
                             {"handle": "B", "layer": "0", "closed": False,
                              "pts": [[2, 0, 0], [3, 0, 0]]}]}
    wrong = {"polylines": [*before["polylines"],
                           {"handle": "B", "layer": "0", "closed": False,
                            "pts": [[2, 0, 0], [4, 0, 0]]}]}
    assert plan_export.count_intake_entity_delta(before, wrong) == (1, 0)
    assert plan_export.plan_geometry_matches(requested, before, correct)
    assert not plan_export.plan_geometry_matches(requested, before, wrong)


def test_aps_plan_geometry_rejects_changes_to_untouched_entities():
    line = {"handle": "A", "layer": "0", "closed": False, "pts": [[0, 0, 0], [1, 0, 0]], "xdata": None}
    circle = {"handle": "C", "layer": "0", "c": [0, 0, 0], "r": 1, "nrm": [0, 0, 1]}
    before = {"polylines": [line], "circles": [circle], "inserts": []}
    added = {"handle": "B", "layer": "0", "closed": False, "pts": [[2, 0, 0], [3, 0, 0]], "xdata": None}
    plan = ["ADDLINE|0|2,0,0|3,0,0"]
    # Intake rounding and attached xdata never count as a change.
    same = {"polylines": [{**line, "pts": [[0, 0, 0], [1.0004, 0, 0]], "xdata": [{"app": "X", "strings": []}]}, added],
            "circles": [circle], "inserts": []}
    assert plan_export.plan_geometry_matches(plan, before, same)
    for changed in ({**line, "pts": [[0, 0, 0], [5, 0, 0]]}, {**line, "layer": "OTHER"},
                    {**line, "closed": True}, {k: v for k, v in line.items() if k != "pts"}):
        output = {"polylines": [changed, added], "circles": [circle], "inserts": []}
        assert plan_export.count_intake_entity_delta(before, output) == (1, 0)
        assert not plan_export.plan_geometry_matches(plan, before, output)
    # An entity only relayered keeps its geometry; one only reshaped keeps its layer.
    relayer = ["RELAYER|C|NEW"]
    assert plan_export.plan_geometry_matches(relayer, before, {**before, "circles": [{**circle, "layer": "NEW"}]})
    assert not plan_export.plan_geometry_matches(
        relayer, before, {**before, "circles": [{**circle, "layer": "NEW", "r": 2}]})
    reshape = ["SETCIRCLE|C|0,0,0|2"]
    assert plan_export.plan_geometry_matches(reshape, before, {**before, "circles": [{**circle, "r": 2}]})
    assert not plan_export.plan_geometry_matches(
        reshape, before, {**before, "circles": [{**circle, "r": 2, "layer": "NEW"}]})


def test_aps_plan_geometry_uses_intake_units_and_exact_handle_identity():
    base = {"polylines": [{"handle": "A", "layer": "0", "closed": False, "pts": [[0, 0, 0], [1, 0, 0]]}],
            "inserts": [],
            "circles": [{"handle": "C", "layer": "0", "c": [0, 0, 0], "r": 1, "nrm": [0, 0, 1]},
                        {"handle": "D", "layer": "0", "c": [5, 5, 0], "r": 1, "nrm": [0, 0, 1]}]}
    plan = ["ADDINSERT|0|Door|1,2,0|90|1,1,1", "ADDARC|0|0,0,0|2|-90|90",
            "SETCIRCLE|C|3,3,0|2", "REMOVE|D"]
    insert = {"handle": "E", "layer": "0", "name": "Door", "x": 1, "y": 2, "z": 0,
              "rot": 1.5708, "scale": [1, 1, 1], "nrm": [0, 0, 1]}
    arc = {"handle": "F", "layer": "0", "c": [0, 0, 0], "r": 2, "start_deg": 270, "end_deg": 90, "nrm": [0, 0, 1]}
    moved = {"handle": "C", "layer": "0", "c": [3, 3, 0], "r": 2, "nrm": [0, 0, 1]}
    good = {"polylines": base["polylines"], "inserts": [insert], "circles": [moved], "arcs": [arc]}
    assert plan_export.intake_has_handle_evidence(base) and plan_export.intake_has_handle_evidence(good)
    assert plan_export.plan_geometry_matches(plan, base, good)
    # Insert rotation in degrees where intake reports radians.
    assert not plan_export.plan_geometry_matches(plan, base, {**good, "inserts": [{**insert, "rot": 90.0}]})
    # Right removal count, wrong handle removed.
    wrong_removed = {**good, "polylines": [], "circles": [moved, base["circles"][1]]}
    assert not plan_export.plan_geometry_matches(plan, base, wrong_removed)
    # Modified entity left in place.
    assert not plan_export.plan_geometry_matches(plan, base, {**good, "circles": [base["circles"][0]]})
    # A base intake missing a handle is not count evidence.
    assert not plan_export.intake_has_handle_evidence({"polylines": [{"layer": "0"}], "inserts": []})


def test_aps_plan_export_keeps_polyline_z_and_compares_every_unset_field():
    # Vertex Z is the polyline plane; it is never dropped to Z=0.
    raised = {"type": "Polyline", "closed": True, "points": [[0, 0, 5], [1, 0, 5], [1, 1, 5]]}
    text, warnings = plan_export.emulated_deltas_to_plan({"created": [raised]})
    assert (text, warnings) == ("ADD|0|0,0,1|5|0,0;1,0;1,1", [])
    for bad in ({**raised, "points": [[0, 0, 5], [1, 0, 6], [1, 1, 5]]},
                {**raised, "elevation": 0},
                {**raised, "points": [[0, 0, 5], [1, 0], [1, 1, 5]]}):
        assert plan_export.emulated_deltas_to_plan({"created": [bad]}) == ("", ["non-planar Polyline"])
    base = {"polylines": [], "inserts": []}
    pts = [[0, 0, 5], [1, 0, 5], [1, 1, 5]]
    made = {"handle": "B", "layer": "0", "closed": True, "pts": pts, "xdata": None}
    assert plan_export.plan_geometry_matches([text], base, {**base, "polylines": [made]})
    flat = {**made, "pts": [[x, y, 0] for x, y, _ in pts]}
    assert not plan_export.plan_geometry_matches([text], base, {**base, "polylines": [flat]})
    # A modify op exempts only the fields it writes; any other changed field fails.
    circle = {"handle": "C", "layer": "0", "c": [0, 0, 0], "r": 1, "nrm": [0, 0, 1]}
    arc = {"handle": "D", "layer": "0", "c": [0, 0, 0], "r": 1, "start_deg": 0, "end_deg": 90, "nrm": [0, 0, 1]}
    line = {"handle": "A", "layer": "0", "closed": False, "pts": [[0, 0, 0], [1, 0, 0], [1, 1, 0]], "xdata": None}
    before = {"polylines": [line], "circles": [circle], "arcs": [arc], "inserts": []}
    cases = [
        (["SETCIRCLE|C|0,0,0|2"], "circles", {**circle, "r": 2}, {"nrm": [0, 0, -1]}),
        (["SETARC|D|0,0,0|2|10|80"], "arcs", {**arc, "r": 2, "start_deg": 10, "end_deg": 80}, {"nrm": [0, 0, -1]}),
        (["TRANSFORM|A|0,0,1|0|0,0;2,0;2,2"], "polylines",
         {**line, "pts": [[0, 0, 0], [2, 0, 0], [2, 2, 0]]}, {"closed": True}),
    ]
    for plan, key, expected, extra in cases:
        assert plan_export.plan_geometry_matches(plan, before, {**before, key: [expected]})
        assert not plan_export.plan_geometry_matches(plan, before, {**before, key: [{**expected, **extra}]})
    # Added circles carry the implied world normal.
    added = {"handle": "E", "layer": "0", "c": [3, 3, 0], "r": 1, "nrm": [0, 0, 1]}
    grown = {**before, "circles": [circle, added]}
    assert plan_export.plan_geometry_matches(["ADDCIRCLE|0|3,3,0|1"], before, grown)
    tilted = {**before, "circles": [circle, {**added, "nrm": [1, 0, 0]}]}
    assert not plan_export.plan_geometry_matches(["ADDCIRCLE|0|3,3,0|1"], before, tilted)


def test_aps_verify_route_forwards_valid_plan_and_preserves_headers(env, monkeypatch):
    client, _, _, _ = env
    monkeypatch.setattr(CustomizationService, "configured",
                        lambda: FakeService(package_zip(target="branch")))
    monkeypatch.setattr(author_router, "_aps_verify_calls", OrderedDict())
    calls = []
    def fake_broker(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "result": {"workitem_id": "wi-1", "elapsed_ms": 12,
                "verified_entities_added": 1, "download_url": "https://example.invalid/dwg"}}, 200
    monkeypatch.setattr(author_router.broker_client, "aps_verify_via_broker", fake_broker)
    response = client.post(f"/api/author/stages/{CHANGE}/aps-verify",
                           json={"drawing_id": "sample", "plan_lines": ["ADDLINE|0|0,0,0|1,0,0"]})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.json()["workitem_id"] == "wi-1"
    assert calls[0]["plan_lines"] == ["ADDLINE|0|0,0,0|1,0,0"]
    assert calls[0]["tenant_id"] == TENANT


def test_aps_verify_route_rejects_bad_input_before_broker(env, monkeypatch):
    client, _, _, _ = env
    monkeypatch.setattr(CustomizationService, "configured",
                        lambda: FakeService(package_zip(target="branch")))
    monkeypatch.setattr(author_router.broker_client, "aps_verify_via_broker",
                        lambda **_: pytest.fail("broker reached"))
    url = f"/api/author/stages/{CHANGE}/aps-verify"
    for body in ({"drawing_id": "sample", "plan_lines": ["REMOVE|GG"]},
                 {"drawing_id": "sample", "source_version_id": True, "plan_lines": ["REMOVE|A"]},
                 {"drawing_id": "sample", "deltas": {"created": [{"type": "DBText"}]}}):
        response = client.post(url, json=body)
        assert response.status_code == 422, response.text
        assert response.headers["Cache-Control"] == "private, no-store"


def test_aps_verify_refuses_partial_delta_conversion_before_broker(env, monkeypatch):
    # A created line beside an updated (or erased) preexisting circle must never
    # submit the line alone and report ok:true; the whole request is refused.
    client, _, _, _ = env
    monkeypatch.setattr(CustomizationService, "configured",
                        lambda: FakeService(package_zip(target="branch")))
    monkeypatch.setattr(author_router, "_aps_verify_calls", OrderedDict())
    monkeypatch.setattr(author_router.broker_client, "aps_verify_via_broker",
                        lambda **_: pytest.fail("broker reached"))
    line = {"type": "Line", "points": [[0, 0], [1, 0]]}
    for deltas in ({"created": [line], "updated": [{"type": "Circle", "handle": "C1"}]},
                   [{"created": [line]}, {"erased": [{"handle": "C1", "type": "Circle"}]}],
                   {"created": [line, {"type": "DBText"}]}):
        response = client.post(f"/api/author/stages/{CHANGE}/aps-verify",
                               json={"drawing_id": "sample", "deltas": deltas,
                                     "plan_lines": ["ADDCIRCLE|0|0,0,0|1"]})
        assert response.status_code == 422, response.text
        body = response.json()
        assert body["error"] == "unsupported_delta" and body["ok"] is False
        assert body["elements"] and body["elements"] == body["unsupported_ops"]
        assert response.headers["Cache-Control"] == "private, no-store"


def test_aps_verify_rejects_non_list_delta_fields_as_caller_error(env, monkeypatch):
    client, _, _, _ = env
    monkeypatch.setattr(CustomizationService, "configured",
                        lambda: FakeService(package_zip(target="branch")))
    monkeypatch.setattr(author_router, "_aps_verify_calls", OrderedDict())
    monkeypatch.setattr(author_router.broker_client, "aps_verify_via_broker",
                        lambda **_: pytest.fail("broker reached"))
    for deltas in ({"created": None}, {"erased": {"A": 1}}, [{"updated": "x"}]):
        with pytest.raises(ValueError):
            plan_export.emulated_deltas_to_plan(deltas)
        response = client.post(f"/api/author/stages/{CHANGE}/aps-verify",
                               json={"drawing_id": "sample", "deltas": deltas})
        assert response.status_code == 422, response.text
        assert response.json()["reason_code"] == "invalid_aps_verify_request"
        assert response.headers["Cache-Control"] == "private, no-store"


def emulated(elements, **extra):
    return {"ok": True, "mode": "emulate", "tool": NAME, "version": "1.2.0", "decision": "compiled",
            "diagnostics": [], "ms": 123, "archicad_calls": 3, "returned": {"made": len(elements)},
            "elements": elements,
            "fidelity": [{"code": "emulated_host", "message": "Ran against the Studio Archicad emulator."}],
            "log": [], **extra}


WALL = {"guid": "w", "type": "Wall", "outline": [[0, -0.15], [4, -0.15], [4, 0.15], [0, 0.15]],
        "begin": [0, 0], "end": [4, 0], "thickness": 0.3, "height": 0.6, "level": 0}
SLAB = {"guid": "s", "type": "Slab", "outline": [[0, 0], [1, 0], [1, 1]], "thickness": 0.04, "level": 0.6}
POLY = {"guid": "p", "type": "Polyline", "points": [[0, 0], [2, 3]], "closed": False}


@pytest.fixture
def env(monkeypatch):
    tenant = deps.TenantContext(TENANT, subject=AUTHOR, tier="hosted_pro")
    monkeypatch.setattr(author_router, "_customization_gate", lambda *_: None)
    monkeypatch.setattr(author_router, "_review_calls", OrderedDict())
    monkeypatch.setattr(customization_service, "_harness_config",
                        lambda: ("http://harness.invalid", "secret"))
    service = FakeService()
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    posts = []

    def answer(body=None, **kwargs):
        def post(url, **call):
            posts.append({"url": url, **call})
            if isinstance(body, BaseException):
                raise body
            return FakeResponse(body=body, **kwargs)
        monkeypatch.setattr(requests, "post", post)

    app = FastAPI()
    app.include_router(author_router.router)
    app.dependency_overrides[deps.require_tenant] = lambda: tenant
    client = TestClient(app)
    return client, service, posts, answer


def test_envelope_shape_and_overlay_mapping(env):
    client, service, posts, answer = env
    answer(emulated([WALL, SLAB, POLY, {**POLY, "closed": True}, {"guid": "z", "type": "Zone"}]))
    response = client.post(URL, json={"args": {"gap": 0.5}})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    body = response.json()
    assert set(body) == {"ok", "tool", "version", "timing_ms", "result", "overlay", "error"}
    assert body["ok"] is True and body["error"] is None
    assert (body["tool"], body["version"], body["timing_ms"]) == (NAME, "1.2.0", 123)
    assert body["result"] == {
        "host": "archicad", "emulated": True, "returned": {"made": 5},
        "element_counts": {"Wall": 1, "Slab": 1, "Polyline": 2, "Zone": 1},
        "fidelity": [{"code": "emulated_host", "message": "Ran against the Studio Archicad emulator."}],
        "archicad_calls": 3,
    }
    wall, slab, poly, closed_poly = body["overlay"]["polylines"]
    assert wall == {"pts": [[0, -0.15], [4, -0.15], [4, 0.15], [0, 0.15], [0, -0.15]], "color": "#c9a227"}
    assert slab == {"pts": [[0, 0], [1, 0], [1, 1], [0, 0]], "color": "#3fb950"}
    assert poly == {"pts": [[0, 0], [2, 3]], "color": "#58a6ff"}
    assert closed_poly["pts"][-1] == closed_poly["pts"][0]
    # The harness got the staged package as text plus the caller's args, with the secret.
    assert service.calls == [{"change_set_id": CHANGE, "package": True}]
    (post,) = posts
    assert post["url"] == "http://harness.invalid/internal/host-run"
    assert post["headers"]["X-Harness-Secret"] == "secret"
    assert post["timeout"] == 75.0 and post["allow_redirects"] is False
    assert post["json"] == {"target": "archicad", "files": PACKAGE, "args": {"gap": 0.5}}


def test_units_per_m_scales_coordinates(env):
    client, _, _, answer = env
    answer(emulated([POLY]))
    body = client.post(URL, json={"args": {}, "units_per_m": 1000}).json()
    assert body["overlay"]["polylines"][0]["pts"] == [[0, 0], [2000, 3000]]
    body = client.post(URL, content=b"").json()  # empty body: args {} and units 1
    assert body["overlay"]["polylines"][0]["pts"] == [[0, 0], [2, 3]]


def test_overlay_truncation_is_reported(env):
    client, _, _, answer = env
    count = customization_service.HOST_RUN_MAX_OVERLAY_POLYLINES + 7
    answer(emulated([POLY] * count))
    body = client.post(URL, json={"args": {}}).json()
    assert len(body["overlay"]["polylines"]) == customization_service.HOST_RUN_MAX_OVERLAY_POLYLINES
    assert body["result"]["element_counts"] == {"Polyline": count}
    assert body["result"]["fidelity"][-1]["code"] == "overlay_truncated"
    assert str(count) in body["result"]["fidelity"][-1]["message"]


@pytest.mark.parametrize("change", [
    {"tool_target": "studio"},
    {"state": ChangeState.STAGING, "staged_commit": None, "catalog_digest": None},
], ids=["non-cad", "unstaged"])
def test_ineligible_stage_is_404_before_the_harness(env, monkeypatch, change):
    client, _, posts, answer = env
    answer(emulated([]))
    staged = ChangeSet(
        change_set_id=CHANGE, tenant_id=TENANT, idempotency_key="k", state=ChangeState.STAGED, version=1,
        base_commit="b" * 40, staged_commit="c" * 40, catalog_digest="d" * 64,
        desired_platform_release="r", workspace_contract_digest="e" * 64, author_subject=AUTHOR,
        approver_subject=None, created_at="t", updated_at="t", tool_target="archicad",
    )
    store = type("Store", (), {"get_change_set": lambda self, **_: replace(staged, **change)})()
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    service = CustomizationService(store)
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 404
    assert response.json()["reason_code"] == "stage_source_not_available"
    assert posts == []


@pytest.mark.parametrize(("send", "status", "reason"), [
    ({"content": b'{"args": {"x": "' + b"a" * 17_000 + b'"}}'}, 413, "host_run_request_too_large"),
    ({"json": {"args": []}}, 422, "invalid_host_run_request"),
    ({"json": {"args": {}, "units_per_m": 0}}, 422, "invalid_host_run_request"),
    ({"json": {"args": {}, "units_per_m": True}}, 422, "invalid_host_run_request"),
    ({"json": {"args": {}, "extra": 1}}, 422, "invalid_host_run_request"),
    ({"content": b'{"args": {"x": 1e999}}'}, 422, "invalid_host_run_request"),
    ({"content": b'{"args": {"x": NaN}}'}, 422, "invalid_host_run_request"),
    ({"content": b"not json"}, 422, "invalid_host_run_request"),
])
def test_oversize_or_invalid_args_refused_before_any_work(env, send, status, reason):
    client, service, posts, answer = env
    answer(emulated([]))
    response = client.post(URL, **send)
    assert response.status_code == status, response.text
    assert response.json()["reason_code"] == reason
    assert posts == []
    assert reason != "host_run_request_too_large" or service.calls == []


def test_malformed_change_set_id_and_rate_limit(env, monkeypatch):
    client, _, posts, answer = env
    answer(emulated([]))
    assert client.post("/api/author/stages/not-a-uuid/test-run", json={}).status_code == 422
    monkeypatch.setattr(author_router, "_admit_review_call", lambda _: False)
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 429 and response.json()["reason_code"] == "review_rate_limited"
    assert posts == []


@pytest.mark.parametrize(("harness", "status", "reason"), [
    ({"body": requests.ConnectionError("down")}, 503, "host_emulator_unavailable"),
    ({"body": {"error": "host_emulator_unavailable"}, "status": 503}, 503, "host_emulator_unavailable"),
    ({"body": {"error": "unknown_target"}, "status": 404}, 503, "host_emulator_unavailable"),
    ({"body": requests.ReadTimeout("slow")}, 504, "host_run_timeout"),
    ({"body": {"error": "host_run_timeout"}, "status": 504}, 504, "host_run_timeout"),
    ({"raw": b"<html>"}, 502, "host_run_failed"),
    ({"body": {**emulated([]), "mode": "run"}}, 502, "host_run_failed"),
    ({"body": emulated([{"type": "Wall", "outline": [[0, "x"], [1, 1]]}])}, 502, "host_run_failed"),
    ({"raw": b"x", "headers": {"Content-Length": str(8 * 1024 * 1024)}}, 502, "host_run_failed"),
])
def test_harness_failures_map_to_customization_errors(env, harness, status, reason):
    client, _, _, answer = env
    answer(**harness)
    response = client.post(URL, json={"args": {}})
    assert response.status_code == status, response.text
    body = response.json()
    assert body["reason_code"] == reason and body["error"]["error_code"] == "BAD_PARAMS"


def test_unconfigured_harness_is_503_without_a_call(env, monkeypatch):
    client, _, posts, answer = env
    answer(emulated([]))
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", ""))
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 503
    assert response.json()["reason_code"] == "host_emulator_unavailable"
    assert posts == []


def test_emulator_refusal_is_a_failed_tool_envelope(env):
    client, _, _, answer = env
    answer({"ok": False, "error": "emulator_cap_exceeded",
            "fidelity": [{"code": "unsupported_command", "message": "CreateZones"}]})
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False and body["overlay"] is None
    assert body["result"]["error_code"] == "emulator_cap_exceeded"
    assert body["result"]["fidelity"] == [{"code": "unsupported_command", "message": "CreateZones"}]
    assert body["error"]["error_code"] == "WORKITEM_FAILED"


def test_package_over_harness_limits_is_refused(env, monkeypatch):
    client, _, posts, answer = env
    answer(emulated([]))
    big = {**PACKAGE, "main.csx": "a" * (customization_service.HOST_RUN_MAX_PACKAGE_BYTES + 1)}
    monkeypatch.setattr(CustomizationService, "configured", lambda: FakeService(package_zip(big)))
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 422
    assert response.json()["reason_code"] == "host_run_package_unsupported"
    assert posts == []


BRANCH_RECT = {"handle": "2A", "type": "Polyline", "layer": "RECTANGLES", "closed": True,
               "points": [[100, 200], [110, 200], [110, 205], [100, 205]]}


def test_branch_package_runs_with_drawing_seed_and_maps_autocad_entities(env, monkeypatch):
    client, _, posts, answer = env
    service = FakeService(package_zip(target="branch"))
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    delta = {"created": [BRANCH_RECT], "updated": [], "erased": ["1F"]}
    plan = ["2", "LWPOLYLINE RECTANGLES 1 100,200 110,200 110,205 100,205"]
    answer({**emulated([
        BRANCH_RECT,
        {"handle": "2B", "type": "Line", "layer": "0", "color": "#FF0000", "points": [[0, 0], [1, 1]]},
        {"handle": "2C", "type": "DBText", "layer": "0", "position": [5, 6], "text": "A-1"},
        {"handle": "2D", "type": "Hatch", "layer": "0"},
    ], delta=delta, plan_lines=plan)})
    seed = {"layers": [{"name": "WALLS", "color": 1}],
            "polylines": [{"handle": "1F", "layer": "WALLS", "points": [[0, 0], [5, 0]], "closed": False}]}
    args = {"width": 10, "height": 5, "point": [100, 200]}
    response = client.post(URL, json={"args": args, "drawing_seed": seed})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True and body["error"] is None
    result = body["result"]
    assert result["host"] == "branch" and result["emulated"] is True
    assert result["element_counts"] == {"Polyline": 1, "Line": 1, "DBText": 1, "Hatch": 1}
    assert result["delta"] == delta and result["plan_lines"] == plan
    rect, line = body["overlay"]["polylines"]
    assert rect == {"pts": [[100, 200], [110, 200], [110, 205], [100, 205], [100, 200]], "color": "#58a6ff"}
    assert line == {"pts": [[0, 0], [1, 1]], "color": "#ff0000"}
    assert body["overlay"]["markers"] == [{"pt": [5, 6], "label": "A-1"}]
    (post,) = posts
    assert post["json"] == {"target": "branch", "files": PACKAGE, "args": args, "drawing_seed": seed}


def test_branch_failure_names_the_autocad_emulator(env, monkeypatch):
    client, _, _, answer = env
    monkeypatch.setattr(CustomizationService, "configured", lambda: FakeService(package_zip(target="branch")))
    answer({"ok": False, "mode": "emulate", "tool": NAME, "error": "unsupported_api",
            "fidelity": [{"code": "unsupported_api", "message": "Autodesk.AutoCAD.DatabaseServices.Hatch"}]})
    body = client.post(URL, json={"args": {}}).json()
    assert body["ok"] is False and body["result"]["host"] == "branch"
    assert body["result"]["error_code"] == "unsupported_api"
    assert "AutoCAD emulator" in body["error"]["message"]


@pytest.mark.parametrize("answer_body", [
    {"plan_lines": ["a\nb"]},
    {"plan_lines": "2"},
    {"delta": {"created": {}}},
    {"delta": {"moved": []}},
    {"elements": [{**BRANCH_RECT, "color": "red"}]},
    {"elements": [{"type": "DBText", "position": [1, "x"]}]},
], ids=["multiline-plan", "plan-not-list", "delta-not-list", "delta-unknown-key", "bad-color", "bad-position"])
def test_malformed_branch_output_fails_closed(env, monkeypatch, answer_body):
    client, _, _, answer = env
    monkeypatch.setattr(CustomizationService, "configured", lambda: FakeService(package_zip(target="branch")))
    answer({**emulated([]), **answer_body})
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 502 and response.json()["reason_code"] == "host_run_failed"


def test_studio_package_is_not_runnable(env, monkeypatch):
    client, _, posts, answer = env
    monkeypatch.setattr(CustomizationService, "configured", lambda: FakeService(package_zip(target="studio")))
    answer(emulated([]))
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 404 and response.json()["reason_code"] == "stage_source_not_available"
    assert posts == []


@pytest.mark.parametrize(("send", "status", "reason"), [
    ({"json": {"args": {}, "drawing_seed": []}}, 422, "invalid_host_run_request"),
    ({"json": {"args": {}, "drawing_seed": None}}, 422, "invalid_host_run_request"),
    ({"json": {"args": {}, "drawing_seed": {"blob": "s" * (449 * 1024)}}}, 413, "host_run_request_too_large"),
    ({"content": b'{"args": {}, "drawing_seed": {"b": "' + b"s" * (513 * 1024) + b'"}}'},
     413, "host_run_request_too_large"),
])
def test_drawing_seed_is_bounded_before_any_work(env, send, status, reason):
    client, service, posts, answer = env
    answer(emulated([]))
    response = client.post(URL, **send)
    assert response.status_code == status, response.text
    assert response.json()["reason_code"] == reason
    assert posts == [] and service.calls == []


def test_manifest_returns_the_staged_tool_json(env, monkeypatch):
    client, _, posts, _ = env
    tool = {"name": NAME, "version": "1.2.0", "params": {
        "type": "object", "properties": {"point": {"type": "array", "x-leaf-point": {"prompt": "Click"}}},
        "x-leaf-ui": {"action": "Place", "mode": "toggle", "point_param": "point"}}}
    service = FakeService(package_zip({**PACKAGE, "tool.json": json.dumps(tool)}, target="branch"))
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    response = client.get(f"/api/author/stages/{CHANGE}/manifest")
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {"change_set_id": CHANGE, "name": NAME, "target": "branch",
                               "source_commit": "a" * 40, "manifest": tool}
    assert service.calls == [{"change_set_id": CHANGE, "package": True}] and posts == []
    assert client.get("/api/author/stages/not-a-uuid/manifest").status_code == 422
    refused = FakeService(error=CustomizationServiceError("stage_source_not_available", 404))
    monkeypatch.setattr(CustomizationService, "configured", lambda: refused)
    response = client.get(f"/api/author/stages/{CHANGE}/manifest")
    assert response.status_code == 404 and response.json()["reason_code"] == "stage_source_not_available"


def test_stage_source_refusal_passes_through(env, monkeypatch):
    client, _, posts, answer = env
    answer(emulated([]))
    refused = FakeService(error=CustomizationServiceError("stage_source_not_available", 404))
    monkeypatch.setattr(CustomizationService, "configured", lambda: refused)
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 404
    assert response.json()["reason_code"] == "stage_source_not_available"
    assert posts == []


def test_revit_host_run_maps_bim_entities_and_calls(env):
    client, service, posts, answer = env
    service.package = package_zip(target="revit")
    elements = [
        {"uniqueId": "w", "type": "Wall", "points": [[0, 0], [2, 0], [2, 1], [0, 1]], "closed": True},
        {"uniqueId": "f", "type": "Floor", "points": [[0, 0], [1, 0], [1, 1]], "closed": True},
        {"uniqueId": "c", "type": "Conduit", "points": [[0, 0], [1, 1]], "closed": False},
        {"uniqueId": "l", "type": "ModelLine", "points": [[1, 1], [2, 2]], "closed": False},
    ]
    answer(emulated(elements, revit_calls=4, delta={"created": elements, "updated": [], "erased": []}, plan_lines=[]))
    response = client.post(URL, json={"args": {}, "drawing_seed": {"walls": []}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True and body["result"]["host"] == "revit"
    assert body["result"]["revit_calls"] == 4 and body["result"]["element_counts"] == {
        "Wall": 1, "Floor": 1, "Conduit": 1, "ModelLine": 1}
    assert [line["color"] for line in body["overlay"]["polylines"]] == [
        "#c9a227", "#3fb950", "#f0883e", "#58a6ff"]
    assert posts[0]["json"]["drawing_seed"] == {"walls": []}


def test_revit_failure_names_the_revit_emulator(env):
    client, service, _, answer = env
    service.package = package_zip(target="revit")
    answer({"ok": False, "mode": "emulate", "tool": NAME, "version": "1.2.0",
            "error": "unsupported_command", "fidelity": [], "diagnostics": []})
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False and body["result"]["host"] == "revit"
    assert "Revit emulator" in body["error"]["message"]


@pytest.mark.parametrize("calls", ["4", -1, True])
def test_malformed_revit_calls_fails_closed(env, calls):
    client, service, _, answer = env
    service.package = package_zip(target="revit")
    answer(emulated([], revit_calls=calls, delta={"created": [], "updated": [], "erased": []}, plan_lines=[]))
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 502 and response.json()["reason_code"] == "host_run_failed"
