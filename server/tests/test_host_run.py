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


def package_zip(files=PACKAGE, slug=NAME):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, text in files.items():
            archive.writestr(f"{slug}/{path}", text)
    return buffer.getvalue(), {"Content-Disposition": f'attachment; filename="{slug}.zip"',
                               "X-Leaf-Source-Commit": "a" * 40}


class FakeService:
    """The real host_test_run over a stubbed stage_source (stage_source has its own suite)."""
    host_test_run = CustomizationService.host_test_run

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
    {"tool_target": "branch"},
    {"state": ChangeState.STAGING, "staged_commit": None, "catalog_digest": None},
], ids=["non-archicad", "unstaged"])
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


def test_stage_source_refusal_passes_through(env, monkeypatch):
    client, _, posts, answer = env
    answer(emulated([]))
    refused = FakeService(error=CustomizationServiceError("stage_source_not_available", 404))
    monkeypatch.setattr(CustomizationService, "configured", lambda: refused)
    response = client.post(URL, json={"args": {}})
    assert response.status_code == 404
    assert response.json()["reason_code"] == "stage_source_not_available"
    assert posts == []
