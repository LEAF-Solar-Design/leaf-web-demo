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
