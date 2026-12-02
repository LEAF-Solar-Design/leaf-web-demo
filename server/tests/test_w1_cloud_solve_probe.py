"""W1 cloud proposal through the existing jobs and broker rails.

Offline probes replay a real response to a synthetic request. For live verification set W1_REQUIRE_LIVE=1
and W1_LIVE_CONFIG_FILE to a private JSON file with environment="staging",
server_url (HTTPS origin), tenant_id, grant_ref, catalog_digest, and request
(a sanitized request matching the pinned grid model). The same named grant
must be provisioned privately on the broker. LEAF_CLOUD_GRANTS_FILE supplies
the test client's staging Auth0 token; no credential belongs in this config.
Missing live input is a failure when requested, never a skip.
"""
from __future__ import annotations

import copy
import base64
import hashlib
import json
import os
import re
import sys
import time
from uuid import uuid4
from pathlib import Path
from urllib.parse import urlsplit

import jsonschema
import pytest

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))

import leaf_cloud_client as cloud
import leaf_cloud_grants as grants


class AsyncReply:
    def __init__(self, status, body, headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, size):
        yield self.body


def test_async_submit_headers_and_acceptance(params, monkeypatch):
    grid_id, key = uuid4(), str(uuid4())
    grant = grants.CloudGrant("w1-tenant", "private")
    def post(url, **kwargs):
        assert url == cloud.SOLVER_URL
        assert kwargs["headers"] == {"Authorization": "Bearer private",
            "Content-Type": "application/json", "Idempotency-Key": key, "Prefer": "respond-async"}
        assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
        assert sum(kwargs["timeout"]) <= 2
        assert json.loads(kwargs["data"]) == params["request"]
        return AsyncReply(202, cloud.canonical_bytes({"status": "accepted", "grid_id": str(grid_id)}))
    monkeypatch.setattr(cloud.requests, "post", post)
    assert cloud.submit_stringer_async(cloud.validate_params(params).request, grant, key,
        remaining_seconds=2) == ("accepted", grid_id)


def test_async_submit_legacy_completed_body(params, recorded, monkeypatch):
    raw = cloud.canonical_bytes(recorded["response"])
    monkeypatch.setattr(cloud.requests, "post", lambda *args, **kwargs: AsyncReply(200, raw))
    assert cloud.submit_stringer_async(cloud.validate_params(params).request,
        grants.CloudGrant("w1-tenant", ""), str(uuid4())) == ("completed", raw)


@pytest.mark.parametrize("status,classification", [
    (409, "cloud_request_invalid"), (401, "cloud_auth_missing"),
    (403, "cloud_tenant_unauthorized"), (302, "cloud_upstream_failure"),
])
def test_async_submit_refusals(params, monkeypatch, status, classification):
    monkeypatch.setattr(cloud.requests, "post", lambda *args, **kwargs: AsyncReply(status, b""))
    with pytest.raises(grants.CloudError, match="^" + classification + "$"):
        cloud.submit_stringer_async(cloud.validate_params(params).request,
            grants.CloudGrant("w1-tenant", ""), str(uuid4()))


@pytest.mark.parametrize("retry_after,expected", [("12", 12), ("99999", 60), ("bad", 5), ("-2", 5)])
def test_async_busy_retry_after_bounded(params, monkeypatch, retry_after, expected):
    monkeypatch.setattr(cloud.requests, "post", lambda *args, **kwargs:
        AsyncReply(503, b"", {"Retry-After": retry_after}))
    assert cloud.submit_stringer_async(cloud.validate_params(params).request,
        grants.CloudGrant("w1-tenant", ""), str(uuid4())) == ("busy", expected)


@pytest.mark.parametrize("failure", [cloud.requests.ReadTimeout(), cloud.requests.ConnectionError()])
def test_async_postwrite_errors_are_retryable(params, monkeypatch, failure):
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(cloud.requests, "post", fail)
    assert cloud.submit_stringer_async(cloud.validate_params(params).request,
        grants.CloudGrant("w1-tenant", ""), str(uuid4())) == ("retryable", 5)


def test_async_busy_http_date_respects_remaining_budget(params, monkeypatch):
    monkeypatch.setattr(cloud.time, "time", lambda: 0)
    monkeypatch.setattr(cloud.requests, "post", lambda *args, **kwargs:
        AsyncReply(503, b"", {"Retry-After": "Thu, 01 Jan 1970 00:00:30 GMT"}))
    assert cloud.submit_stringer_async(cloud.validate_params(params).request,
        grants.CloudGrant("tenant", ""), str(uuid4()), remaining_seconds=2) == ("busy", 2)


def test_async_exhausted_budget_does_not_send(params, monkeypatch):
    monkeypatch.setattr(cloud.requests, "post", lambda *args, **kwargs:
        pytest.fail("exhausted attempt must not submit"))
    assert cloud.submit_stringer_async(cloud.validate_params(params).request,
        grants.CloudGrant("tenant", ""), str(uuid4()), remaining_seconds=0) == ("retryable", 0)


@pytest.mark.parametrize("remaining,elapsed", [(600, 51), (2, 3)])
def test_async_slow_stream_retries_at_call_or_attempt_deadline(monkeypatch, remaining, elapsed):
    observed = [0.0]
    monkeypatch.setattr(cloud.time, "monotonic", lambda: observed[0])
    class SlowReply(AsyncReply):
        def iter_content(self, size):
            observed[0] = elapsed
            yield b'{"status":"running"}'
    monkeypatch.setattr(cloud.requests, "get", lambda *args, **kwargs: SlowReply(202, b""))
    assert cloud.get_stringer_result(uuid4(), grants.CloudGrant("tenant", ""),
        remaining_seconds=remaining) == ("retryable", 0)


def test_async_read_timeout_during_result_stream_is_retryable(monkeypatch):
    class InterruptedReply(AsyncReply):
        def iter_content(self, size):
            yield b'{"status":'
            raise cloud.requests.ReadTimeout("stream interrupted")
    monkeypatch.setattr(cloud.requests, "get", lambda *args, **kwargs: InterruptedReply(200, b""))
    assert cloud.get_stringer_result(uuid4(), grants.CloudGrant("tenant", "")) == ("retryable", 5)


@pytest.mark.parametrize("status,body,expected", [
    (202, {"status": "running"}, "pending"), (200, {"status": "expired"}, "expired"),
    (404, {}, "missing"), (500, {}, "retryable"), (429, {}, "retryable"),
])
def test_async_result_get_mapping(monkeypatch, status, body, expected):
    grid_id = uuid4()
    def get(url, **kwargs):
        assert url == cloud.SOLVER_URL + "jobs/" + str(grid_id) + "/result"
        assert kwargs["headers"] == {"Authorization": "Bearer private"}
        assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
        assert sum(kwargs["timeout"]) <= 3
        return AsyncReply(status, cloud.canonical_bytes(body))
    monkeypatch.setattr(cloud.requests, "get", get)
    result = cloud.get_stringer_result(grid_id, grants.CloudGrant("tenant", "private"), remaining_seconds=3)
    assert result[0] == expected


def test_async_result_completed_identity_and_mismatch(recorded, monkeypatch):
    body = recorded["response"]
    raw = cloud.canonical_bytes(body)
    monkeypatch.setattr(cloud.requests, "get", lambda *args, **kwargs: AsyncReply(200, raw))
    assert cloud.get_stringer_result(body["job_id"], grants.CloudGrant("tenant", "")) == ("completed", raw)
    with pytest.raises(grants.CloudError, match="^cloud_response_invalid$"):
        cloud.get_stringer_result(uuid4(), grants.CloudGrant("tenant", ""))


@pytest.mark.parametrize("body", [{"status": "accepted", "grid_id": "bad"},
                                  {"status": "accepted"}, {"status": "running"}])
def test_async_submit_rejects_malformed_handle(params, monkeypatch, body):
    monkeypatch.setattr(cloud.requests, "post", lambda *args, **kwargs:
        AsyncReply(202, cloud.canonical_bytes(body)))
    with pytest.raises(grants.CloudError, match="^cloud_response_invalid$"):
        cloud.submit_stringer_async(cloud.validate_params(params).request,
            grants.CloudGrant("tenant", ""), str(uuid4()))


def test_async_result_response_cap_and_connection_error(monkeypatch):
    monkeypatch.setattr(cloud.requests, "get", lambda *args, **kwargs:
        AsyncReply(200, b"x" * (cloud.MAX_RESPONSE_BYTES + 1)))
    with pytest.raises(grants.CloudError, match="^cloud_response_invalid$"):
        cloud.get_stringer_result(uuid4(), grants.CloudGrant("tenant", ""))
    def fail(*args, **kwargs):
        raise cloud.requests.ConnectionError("private detail")
    monkeypatch.setattr(cloud.requests, "get", fail)
    assert cloud.get_stringer_result(uuid4(), grants.CloudGrant("tenant", ""))[0] == "retryable"


def test_async_principal_hash_reads_token_claims_only():
    token = "e30." + base64.urlsafe_b64encode(b'{"iss":"issuer","sub":"solver"}').decode().rstrip("=") + ".sig"
    expected = hashlib.sha256(b"issuer|solver").hexdigest()
    assert cloud.grant_principal_sha256(grants.CloudGrant("tenant", token)) == expected
    assert cloud.grant_principal_sha256(grants.CloudGrant("another-tenant", token)) == expected
    for invalid in ("not-a-jwt", "e30.e30.sig", "e30.@@@.sig"):
        with pytest.raises(grants.CloudError, match="^cloud_auth_missing$"):
            cloud.grant_principal_sha256(grants.CloudGrant("tenant", invalid))


@pytest.fixture
def recorded():
    fixtures = SERVER / "tests/fixtures"
    record = json.loads((fixtures / "w1_stringer_recorded_response.json").read_text())
    return {"request": json.loads((fixtures / record["request_fixture"]).read_text()),
            "response": json.loads((fixtures / record["response_fixture"]).read_text())}


@pytest.fixture
def params(recorded):
    return {"grant_ref": "w1-staging", "request": copy.deepcopy(recorded["request"])}


@pytest.fixture
def rails(monkeypatch, tmp_path):
    monkeypatch.setenv("BROKER_LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv("BROKER_TENANTS", str(tmp_path / "tenants.json"))
    monkeypatch.setenv("LEAF_BROKER_STORE", "legacy")
    monkeypatch.setenv("LEAF_JOB_STORE", "sqlite")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    import broker
    import jobs

    monkeypatch.setattr(broker, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(broker, "_tenants", {"w1-tenant": {"tier": "demo", "disabled": False}})
    monkeypatch.setattr(broker, "_cap_preflight", lambda *a: None)
    monkeypatch.setattr(broker, "_emit_aps_metric", lambda *a: None)
    monkeypatch.setattr(broker, "_get_da", lambda: pytest.fail("APS must not execute"))
    monkeypatch.setattr(broker, "run_tool_dynamic", lambda *a, **k: pytest.fail("no local solver"))
    monkeypatch.setattr(jobs, "job_store_mode", lambda: "sqlite")
    monkeypatch.setattr(cloud.requests.sessions.Session, "request",
                        lambda *a, **k: pytest.fail("offline network forbidden"))
    tool = next(t for t in json.loads((SERVER / "catalog_tools.json").read_text())["tools"]
                if t["name"] == cloud.TOOL_NAME)
    return broker, jobs, tool


def broker_call(rails, params):
    broker, _, tool = rails
    response = broker._broker_run(broker.BrokerRunRequest(
        tenant_id="w1-tenant", tool=tool, params=params, job_id="w1-job",
        ledger_event_key="w1-job:broker-run", aps_live=False))
    return response.status_code, json.loads(response.body)


def test_recorded_proposal_and_ledger(rails, params, recorded, monkeypatch):
    raw = cloud.canonical_bytes(recorded["response"])
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: grants.CloudGrant("w1-tenant", ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda request, grant: raw)
    status, env = broker_call(rails, params)
    assert status == 200 and env["ok"] is True
    result = env["result"]
    assert result["drawing_changed"] is False
    assert result["job_id"] == "w1-job"
    assert result["proposal"] == recorded["response"]
    assert result["visited_path"] == [[r - 1, c - 1] for r, c in
                                      recorded["response"]["data"]["best_result"]["info"]["visited_path"]]
    assert result["request_sha256"] == hashlib.sha256(cloud.canonical_bytes(params["request"])).hexdigest()
    assert result["response_sha256"] == hashlib.sha256(raw).hexdigest()
    entries = rails[0].LEDGER_PATH.read_text().splitlines()
    assert len(entries) == 1
    entry = json.loads(entries[0])
    assert entry["status"] == "ok" and entry["aps_live"] is False
    assert entry["aps_endpoint"] == rails[0].APS_ENDPOINT
    assert "grant_ref" not in entry and "params" not in entry


def test_cloud_proposal_ledger_line_is_schema_valid(rails, params, recorded, monkeypatch):
    raw = cloud.canonical_bytes(recorded["response"])
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: grants.CloudGrant("w1-tenant", ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda request, grant: raw)
    status, env = broker_call(rails, params)
    assert status == 200 and env["ok"] is True
    entries = rails[0].LEDGER_PATH.read_text().splitlines()
    assert len(entries) == 1
    entry = json.loads(entries[0])
    schema = json.loads((SERVER / "broker_ledger.schema.json").read_text())
    jsonschema.validate(entry, schema)
    assert type(entry["aps_endpoint"]) is str
    assert entry["aps_endpoint"]


@pytest.mark.parametrize("classification,status", [
    ("cloud_auth_missing", 401), ("cloud_tenant_unauthorized", 403),
    ("cloud_upstream_failure", 502), ("cloud_response_invalid", 502),
])
def test_classified_broker_errors(rails, params, monkeypatch, classification, status):
    def fail(*args):
        raise grants.CloudError(classification, status)
    monkeypatch.setattr(cloud, "resolve_grant", fail)
    actual, env = broker_call(rails, params)
    assert actual == status
    assert env["ok"] is False and env["degraded_mode"] is False
    assert env["error"]["classification"] == classification
    assert not rails[1]._allows_local_fallback(dict(rails[2], allow_local_fallback=True))


@pytest.mark.parametrize("mutation", ["secret", "unknown", "duplicate", "nonfinite", "empty"])
def test_invalid_inputs_fail_closed(params, mutation):
    if mutation == "secret":
        params["access_token"] = "not-a-credential"
    elif mutation == "unknown":
        params["request"]["grid"]["unexpected"] = 1
    elif mutation == "duplicate":
        params["request"]["grid"]["Rows"][0]["Panels"][1]["Id"] = "p0_0"
    elif mutation == "nonfinite":
        params["request"]["grid"]["Rows"][0]["Panels"][0]["X"] = float("nan")
    else:
        params["request"]["grid"]["Rows"] = []
    with pytest.raises(grants.CloudError, match="cloud_request_invalid"):
        cloud.validate_params(params)


def test_grant_missing_expired_and_wrong_tenant(monkeypatch, tmp_path):
    monkeypatch.delenv("LEAF_CLOUD_GRANTS_FILE", raising=False)
    with pytest.raises(grants.CloudError, match="cloud_auth_missing"):
        grants.resolve_grant("w1-staging", "w1-tenant")
    path = tmp_path / "private-grants.json"
    monkeypatch.setenv("LEAF_CLOUD_GRANTS_FILE", str(path))
    # This marker cannot authenticate; no real token is stored in the test.
    grant = {"tenant_id": "other", "access_token": "synthetic-invalid",
             "audience": "https://api.leafdesign.ai", "expires_at": time.time() - 1}
    path.write_text(json.dumps({"w1-staging": grant}))
    with pytest.raises(grants.CloudError, match="cloud_auth_missing"):
        grants.resolve_grant("w1-staging", "w1-tenant")
    grant["expires_at"] = time.time() + 300
    path.write_text(json.dumps({"w1-staging": grant}))
    with pytest.raises(grants.CloudError, match="cloud_tenant_unauthorized"):
        grants.resolve_grant("w1-staging", "w1-tenant")


@pytest.mark.parametrize("raw", [b"{}", b"null", b'{"strings":[]}',
    b'{"strings":[{"panel_ids":[99]}]}', b'{"strings":[{"panel_ids":[1,1,2]}]}'])
def test_invalid_response_rejected(params, monkeypatch, raw):
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: grants.CloudGrant("w1-tenant", ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *a: raw)
    with pytest.raises(grants.CloudError, match="cloud_response_invalid"):
        cloud.proposal(params, "w1-tenant", "job")


@pytest.mark.parametrize("status,classification", [
    (401, "cloud_auth_missing"), (403, "cloud_tenant_unauthorized"),
    (500, "cloud_upstream_failure"), (302, "cloud_upstream_failure"),
])
def test_transport_statuses_and_timeout(params, monkeypatch, status, classification):
    class Reply:
        status_code = status
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def post(url, **kwargs):
        assert url == cloud.SOLVER_URL
        assert kwargs["timeout"] == (5, 45)
        assert kwargs["allow_redirects"] is False
        assert json.loads(kwargs["data"]) == params["request"]
        assert "Authorization" in kwargs["headers"]
        return Reply()

    monkeypatch.setattr(cloud.requests, "post", post)
    with pytest.raises(grants.CloudError, match=classification):
        cloud.post_stringer(cloud.validate_params(params).request, grants.CloudGrant("w1-tenant", ""))


def test_transport_exception_is_sanitized(params, monkeypatch):
    def fail(*args, **kwargs):
        raise cloud.requests.Timeout("private transport detail")
    monkeypatch.setattr(cloud.requests, "post", fail)
    with pytest.raises(grants.CloudError, match="^cloud_upstream_failure$"):
        cloud.post_stringer(cloud.validate_params(params).request, grants.CloudGrant("w1-tenant", ""))


def test_broker_rechecks_entitlement_and_catalog(rails, params, monkeypatch):
    broker, _, tool = rails
    monkeypatch.setattr(broker, "_tenant_tier", lambda *a: "guest")
    status, env = broker_call(rails, params)
    assert status == 403 and env["error"]["error_code"] == "ENTITLEMENT_REQUIRED"
    tool["capabilities"] = []
    status, env = broker_call(rails, params)
    assert status == 400


def test_api_run_durable_job_to_broker(rails, params, recorded, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import jobs as route
    import broker_client

    broker, jobs, tool = rails
    class InlineExecutor:
        def submit(self, fn, *args, **kwargs):
            fn(*args, **kwargs)

    monkeypatch.setattr(jobs, "ensure_started", lambda: jobs._db())
    monkeypatch.setattr(jobs, "_write_terminal_receipt", lambda *a: None)
    monkeypatch.setattr(jobs, "_executors", {jobs.lane_for(tool, False): InlineExecutor()})
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: grants.CloudGrant("w1-tenant", ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *a: cloud.canonical_bytes(recorded["response"]))
    monkeypatch.setattr(route.deps, "find_tool", lambda *a: tool)
    monkeypatch.setattr(route.deps, "effective_tools_with_provenance", lambda *a: [])
    monkeypatch.setattr(route.deps, "backedge_run_identity", lambda tenant, *a: tenant)
    monkeypatch.setattr(route.deps, "auth_live", lambda: True)
    monkeypatch.setattr(route, "_checkout_identity", lambda *a: (None, None))
    monkeypatch.setattr(jobs.platform_link, "resolve_submission_context", lambda *a: None)
    monkeypatch.setattr(jobs.platform_link, "on_submit", lambda *a, **k: None)
    monkeypatch.setattr(jobs.platform_link, "on_running", lambda *a, **k: None)

    def transport(url, *, json, headers, timeout):
        assert url.endswith("/broker/run") and timeout > 0
        response = broker._broker_run(broker.BrokerRunRequest(**json))
        class Reply:
            def json(self):
                return __import__("json").loads(response.body)
        return Reply()

    monkeypatch.setattr(broker_client.requests, "post", transport)
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.deps.require_tenant] = lambda: route.deps.TenantContext(
        "w1-tenant", tier="demo", subject="w1-synthetic-subject", authority_resolved=True)
    response = TestClient(app).post("/api/run?wait=1", json={
        "tool": tool["name"], "params": params,
        "catalog_digest": route.deps.catalog_tool_digest(tool)})
    assert response.status_code == 200, response.text
    env = response.json()
    rec = jobs.get_job(env["result"]["job_id"])
    assert rec["status"] == "complete"
    assert rec["params"] == params
    assert env["execution_provenance"]["execution_path"] == "cloud"
    assert env["execution_provenance"]["execution_mode"] == "leaf_cloud_service"
    assert env["execution_provenance"]["solver"] == env["result"]["solver"]
    assert env["execution_provenance"]["response_sha256"] == env["result"]["response_sha256"]
    assert rec["provenance"] == env["execution_provenance"]
    assert env["result"]["drawing_changed"] is False
    app.dependency_overrides[route.deps.require_tenant] = lambda: "w1-tenant"
    denied = TestClient(app).post("/api/run", json={
        "tool": tool["name"], "params": params,
        "catalog_digest": route.deps.catalog_tool_digest(tool)})
    assert denied.status_code == 401
    assert denied.json()["error"]["message"] == "cloud_auth_missing"


@pytest.mark.parametrize("mutation", [
    "local", "aps", "fallback", "missing_context", "tenant", "job", "request",
    "solver", "response_hash", "empty_proposal", "provenance", "other_tool",
])
def test_terminal_cloud_proof_fails_closed(rails, params, recorded, monkeypatch, mutation):
    _, jobs, tool = rails
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: grants.CloudGrant("w1-tenant", ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *a: cloud.canonical_bytes(recorded["response"]))
    result = cloud.proposal(params, "w1-tenant", "w1-job")
    provenance = {"attempt": 1, "execution_path": "cloud"}
    provenance.update(cloud.proposal_provenance(result, params, "w1-tenant", "w1-job"))
    execution = {"tool": tool, "aps_live": False, "cloud_service": {"tenant_id": "w1-tenant"}}
    env = {"ok": True, "result": result, "execution_provenance": provenance}
    jobs._validate_terminal_context("complete", env, provenance, 1, execution,
                                    job_id="w1-job", durable_params=params)
    if mutation == "local":
        provenance["execution_path"] = "local"
    elif mutation == "aps":
        execution["aps_live"] = True
    elif mutation == "fallback":
        provenance["fallback"] = True
    elif mutation == "missing_context":
        execution.pop("cloud_service")
    elif mutation == "tenant":
        result["tenant_id"] = "other"
    elif mutation == "job":
        result["job_id"] = "other"
    elif mutation == "request":
        result["request_sha256"] = "0" * 64
    elif mutation == "solver":
        result["solver"] = {"endpoint": "untrusted", "adapter_version": "1.0.0"}
    elif mutation == "response_hash":
        result["response_sha256"] = "missing"
    elif mutation == "empty_proposal":
        result["proposal"] = {"strings": []}
    elif mutation == "provenance":
        provenance["response_sha256"] = "0" * 64
    else:
        execution["tool"] = {"name": "count-by-layer"}
    with pytest.raises(ValueError):
        jobs._validate_terminal_context("complete", env, provenance, 1, execution,
                                        job_id="w1-job", durable_params=params)


def test_pinned_fixture_shapes(params, recorded):
    request = cloud.validate_params(params).request
    assert request.wire_payload() == recorded["request"]
    response = cloud.StringerResponse.model_validate(recorded["response"])
    assert response.data.best_result.info.sequence_length == [12, 12]
    assert len(response.original_visited_path(request)) == 24


def test_reshape_truncate_and_restore_indices(params, recorded, monkeypatch):
    grid = params["request"]["grid"]
    grid["Sequences"] = [12, 12, 2, 0]
    empty = dict(grid["Rows"][0]["Panels"][0], Code=0, Id="", Seq=0)
    for row in grid["Rows"]:
        row["Panels"].insert(2, copy.deepcopy(empty))
        row["Panels"].insert(0, copy.deepcopy(empty))
        row["Panels"].append(copy.deepcopy(empty))
    blank = {"Panels": [copy.deepcopy(empty) for _ in range(9)]}
    grid["Rows"].insert(1, copy.deepcopy(blank))
    grid["Rows"].insert(0, copy.deepcopy(blank))
    grid["Rows"].append(copy.deepcopy(blank))
    request = cloud.validate_params(params).request
    assert request.kept_row_indices == [1, 3, 4, 5]
    assert request.kept_column_indices == [1, 2, 4, 5, 6, 7]
    assert request.wire_payload() == recorded["request"]
    sent = []
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: grants.CloudGrant("w1-tenant", ""))
    def post(request, grant):
        sent.append(request.wire_payload())
        return cloud.canonical_bytes(recorded["response"])
    monkeypatch.setattr(cloud, "post_stringer", post)
    result = cloud.proposal(params, "w1-tenant", "w1-job")
    assert sent == [recorded["request"]]
    assert result["visited_path"][0] == [5, 1]
    assert result["visited_path"][-1] == [1, 1]
    assert result["request_sha256"] == hashlib.sha256(
        cloud.canonical_bytes(recorded["request"])).hexdigest()
    cloud.proposal_provenance(result, params, "w1-tenant", "w1-job")
    result["visited_path"][0] = [0, 0]
    with pytest.raises(ValueError, match="terminal proof rejected"):
        cloud.proposal_provenance(result, params, "w1-tenant", "w1-job")


@pytest.mark.parametrize("mutation", [
    "rows", "columns", "ragged", "code", "bool_code", "empty_id",
    "blank_grid", "sequences", "counts", "modify",
])
def test_grid_bounds_and_coherence(params, mutation):
    grid = params["request"]["grid"]
    if mutation == "rows":
        grid["Rows"] *= 8
    elif mutation == "columns":
        grid["Rows"][0]["Panels"] *= 6
    elif mutation == "ragged":
        grid["Rows"][0]["Panels"].pop()
    elif mutation == "code":
        grid["Rows"][0]["Panels"][0]["Code"] = 2
    elif mutation == "bool_code":
        grid["Rows"][0]["Panels"][0]["Code"] = True
    elif mutation == "empty_id":
        grid["Rows"][0]["Panels"][0]["Id"] = ""
    elif mutation == "blank_grid":
        for row in grid["Rows"]:
            for panel in row["Panels"]:
                panel["Code"] = 0
    elif mutation == "sequences":
        grid["Sequences"] = [[12], [2]]
    elif mutation == "counts":
        grid["Sequences"][1][0] = 1
    else:
        grid["Modify"] = [1]
    with pytest.raises(grants.CloudError, match="cloud_request_invalid"):
        cloud.validate_params(params)


@pytest.mark.parametrize("mutation", [
    "duplicate", "out_of_bounds", "zero_based", "fraction", "missing",
    "unfinished", "inner_status", "counts", "lengths", "grid", "unknown",
])
def test_real_response_rejects_malformed_proposals(params, recorded, monkeypatch, mutation):
    response = recorded["response"]
    info = response["data"]["best_result"]["info"]
    if mutation == "duplicate":
        info["visited_path"][1] = info["visited_path"][0]
    elif mutation == "out_of_bounds":
        info["visited_path"][0] = [5, 1]
    elif mutation == "zero_based":
        info["visited_path"][0] = [0, 0]
    elif mutation == "fraction":
        info["visited_path"][0] = [1.5, 1]
    elif mutation == "missing":
        info["visited_path"].pop()
    elif mutation == "unfinished":
        response["data"]["best_result"]["terminated"] = False
    elif mutation == "inner_status":
        response["data"]["status"] = "running"
    elif mutation == "counts":
        info["num_panels"] = 23
    elif mutation == "lengths":
        info["sequence_length"] = [24]
    elif mutation == "grid":
        response["data"]["final_grid"]["Rows"][0]["Panels"][0]["Id"] = "other"
    else:
        info["unexpected"] = 1
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: grants.CloudGrant("w1-tenant", ""))
    monkeypatch.setattr(cloud, "post_stringer", lambda *a: cloud.canonical_bytes(response))
    with pytest.raises(grants.CloudError, match="cloud_response_invalid"):
        cloud.proposal(params, "w1-tenant", "job")


def test_staging_live():
    if os.environ.get("W1_REQUIRE_LIVE") != "1":
        pytest.skip("live staging probe is opt-in")
    config_path = os.environ.get("W1_LIVE_CONFIG_FILE")
    if not config_path:
        pytest.fail("required staging evidence unavailable: W1_LIVE_CONFIG_FILE missing", pytrace=False)
    # Keep exceptions, HTTP bodies and private credentials out of pytest output.
    failure = True
    try:
        config = json.loads(Path(config_path).read_bytes())
        origin = urlsplit(config["server_url"])
        if (config.get("environment") != "staging" or origin.scheme != "https"
                or not origin.hostname or origin.username or origin.password
                or origin.query or origin.fragment or origin.path not in ("", "/")):
            raise ValueError()
        import requests
        import broker
        broker.ALLOWED_HOSTS.add(origin.hostname)
        try:
            grant = grants.resolve_grant(config["grant_ref"], config["tenant_id"])
            params = {"grant_ref": config["grant_ref"], "request": config["request"]}
            parsed = cloud.validate_params(params)
            base = config["server_url"].rstrip("/")
            headers = {"Authorization": "Bearer " + grant.access_token}
            response = requests.post(base + "/api/run", json={
                "tool": cloud.TOOL_NAME, "params": params,
                "catalog_digest": config["catalog_digest"]}, headers=headers,
                timeout=(5, 30), allow_redirects=False)
            if response.status_code != 202:
                raise ValueError()
            job_id = response.json()["job_id"]
            if not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", job_id):
                raise ValueError()
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                response = requests.get(base + "/api/jobs/" + job_id, headers=headers,
                                        timeout=(5, 10), allow_redirects=False)
                if response.status_code != 200:
                    raise ValueError()
                rec = response.json()
                if rec.get("status") == "complete":
                    result = rec["result"]["result"]
                    proposal = cloud.StringerResponse.model_validate(result["proposal"])
                    path = proposal.original_visited_path(parsed.request)
                    failure = not (
                        result["job_id"] == job_id and result["tenant_id"] == config["tenant_id"]
                        and result["drawing_changed"] is False
                        and result["solver"]["endpoint"] == cloud.SOLVER_URL
                        and result["request_sha256"] == hashlib.sha256(
                            cloud.canonical_bytes(parsed.request.wire_payload())).hexdigest()
                        and re.fullmatch(r"[0-9a-f]{64}", result["response_sha256"])
                        and result["visited_path"] == path)
                    break
                if rec.get("status") not in ("submitted", "running"):
                    raise ValueError()
                time.sleep(0.5)
        finally:
            if origin.hostname not in {"api.leafdesign.ai", "developer.api.autodesk.com", "localhost", "127.0.0.1"}:
                broker.ALLOWED_HOSTS.discard(origin.hostname)
    except Exception:
        failure = True
    if failure:
        pytest.fail("required staging job evidence unavailable or invalid", pytrace=False)


# X02: named cloud causes and reconcile-first uncertainty.
"""Offline cause mapping for X02 solver rejection and uncertain outcomes."""
from types import SimpleNamespace
from uuid import UUID

import pytest
import requests

import leaf_cloud_client as cloud
import solar_project_jobs as x02_jobs
import solar_project_solve as x02_solve
from leaf_cloud_grants import CloudError, CloudGrant


_X02_KEY = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def x02_request():
    return cloud.StringerRequest.model_validate({"grid": {
        "Dwgname": "synthetic", "Sequences": [[1, 0], [1, 0]], "Modify": [],
        "Rows": [{"Panels": [{"Code": 1, "Id": "panel-1", "Seq": 0,
            "InverterId": -1, "StringInputNumber": 0,
            "X": 0.0, "Y": 0.0, "Angle": 0.0}]}]}})


class _X02UnreadBody:
    def __init__(self, status):
        self.status_code = status
        self.headers = {"Retry-After": "7"}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, *args):
        raise AssertionError("upstream body must not be iterated")

    @property
    def text(self):
        raise AssertionError("upstream body must not be reflected")

    @property
    def content(self):
        raise AssertionError("upstream body must not be read")


@pytest.mark.parametrize("async_submit", [False, True])
def test_x02_http400_is_named_rejection_without_body(monkeypatch, x02_request, async_submit):
    monkeypatch.setattr(cloud.requests, "post", lambda *a, **kw: _X02UnreadBody(400))
    grant = CloudGrant("synthetic-tenant", "synthetic-token")
    with pytest.raises(CloudError) as caught:
        if async_submit:
            cloud.submit_stringer_async(x02_request, grant, _X02_KEY)
        else:
            cloud.post_stringer(x02_request, grant, preserve_uncertainty=True)
    assert caught.value.classification == "CLOUD_REQUEST_REJECTED"
    assert caught.value.status == 400
    assert str(caught.value) == "CLOUD_REQUEST_REJECTED"


def test_x02_rejection_job_error_is_actionable_and_bounded():
    # A resumed refusal carries 502; the boundary derives the known upstream 400.
    error = x02_jobs._preparation_error(CloudError("CLOUD_REQUEST_REJECTED", 502))
    assert error == {
        "error_code": "GRAPH_JOB_FAILED", "reason_code": "CLOUD_REQUEST_REJECTED",
        "upstream_status": 400, "retryable": False,
        "message": "The solar solve request was rejected by the solver.",
        "next_action": "Review the solve inputs before submitting again."}
    assert len(error["message"] + error["next_action"]) < 200


def test_x02_unknown_outcome_requires_reconciliation():
    error = x02_jobs._preparation_error(CloudError("solve_outcome_unknown", 502))
    assert error == {
        "error_code": "GRAPH_JOB_FAILED", "reason_code": "solve_outcome_unknown",
        "retryable": False, "message": "The solar solve outcome is unknown.",
        "next_action": "Reconcile its existing job before retrying."}
    assert len(error["message"] + error["next_action"]) < 200


def test_x02_unrelated_classification_keeps_generic_handling():
    assert x02_jobs._preparation_error(CloudError("unrelated_future_classification", 400)) == {
        "error_code": "GRAPH_JOB_FAILED", "reason_code": "CLOUD_UPSTREAM_FAILURE",
        "message": "canonical Solar graph preparation failed", "retryable": False}


def test_x02_async_timeout_preserves_same_key_contract(monkeypatch, x02_request):
    sends = []

    def timeout(*args, **kwargs):
        sends.append(kwargs)
        raise requests.ReadTimeout("synthetic timeout")

    monkeypatch.setattr(cloud.requests, "post", timeout)
    grant = CloudGrant("synthetic-tenant", "synthetic-token")
    for _ in range(2):
        assert cloud.submit_stringer_async(x02_request, grant, _X02_KEY,
                                          remaining_seconds=20) == ("retryable", 5.0)
    assert [send["headers"]["Idempotency-Key"] for send in sends] == [_X02_KEY, _X02_KEY]
    assert all(send["headers"]["Prefer"] == "respond-async" for send in sends)
    assert sends[0]["data"] == sends[1]["data"]


def test_x02_sync_connection_uncertainty_is_preserved(monkeypatch, x02_request):
    def disconnected(*args, **kwargs):
        raise requests.ConnectionError("synthetic connection reset after write")

    monkeypatch.setattr(cloud.requests, "post", disconnected)
    with pytest.raises(CloudError) as caught:
        cloud.post_stringer(x02_request, CloudGrant("synthetic-tenant", "synthetic-token"),
                            preserve_uncertainty=True)
    assert (caught.value.classification, caught.value.status) == ("solve_outcome_unknown", 502)


@pytest.mark.parametrize("status,classification,error_status", [
    (401, "cloud_auth_missing", 401), (403, "cloud_tenant_unauthorized", 403),
    (409, "cloud_request_invalid", 400)])
def test_x02_async_existing_refusals_are_preserved(monkeypatch, x02_request, status,
                                               classification, error_status):
    monkeypatch.setattr(cloud.requests, "post", lambda *a, **kw: _X02UnreadBody(status))
    with pytest.raises(CloudError) as caught:
        cloud.submit_stringer_async(x02_request, CloudGrant("tenant", "token"), _X02_KEY)
    assert (caught.value.classification, caught.value.status) == (classification, error_status)


def test_x02_async_busy_is_preserved(monkeypatch, x02_request):
    monkeypatch.setattr(cloud.requests, "post", lambda *a, **kw: _X02UnreadBody(503))
    assert cloud.submit_stringer_async(x02_request, CloudGrant("tenant", "token"), _X02_KEY) == ("busy", 7.0)


def test_x02_worker_records_async_rejection_as_definitive(monkeypatch, x02_request):
    x02_solve.platform_link._ensure_platform_package()
    from leaf_platform import project_solve_store

    exchange = {"state": "prepared", "grid_id": None, "send_protocol": None}
    refusals = []

    def begin_send(*args, **options):
        exchange.update(options, state="sending")
        return True

    def refuse(*args, reason_code):
        assert reason_code in project_solve_store._REFUSALS
        refusals.append(reason_code)
        exchange.update(state="refused", refusal_code=reason_code)

    store = SimpleNamespace(
        get_exchange=lambda *a: exchange,
        resume_exchange=lambda *a, **kw: SimpleNamespace(action="send_ready", exchange=exchange),
        begin_send=begin_send, refuse_exchange=refuse)
    db = SimpleNamespace(run_transaction=lambda fn: fn(None))
    monkeypatch.setattr(x02_solve, "_store", lambda: store)
    monkeypatch.setattr(x02_solve.platform_link, "platform_db", lambda: db)
    monkeypatch.setattr(x02_jobs, "_job_context", lambda *a: SimpleNamespace(organization_id="tenant"))
    monkeypatch.setattr(x02_solve, "_plan", lambda *a: {"binding": {"request": x02_request.model_dump()}})
    monkeypatch.setattr(x02_solve, "_authority", lambda *a: (SimpleNamespace(job_id=UUID(_X02_KEY)), object()))
    monkeypatch.setattr(x02_solve, "_reservation", lambda *a: {"grant_ref": "synthetic"})
    exchange["grant_ref"] = "synthetic"
    monkeypatch.setattr(x02_solve, "SOLVE_CLASSIFICATION", "synthetic")
    monkeypatch.setattr(x02_solve, "SOLVE_ASYNC_PROTOCOL_ENABLED", True)
    monkeypatch.setattr(cloud, "resolve_grant", lambda *a: CloudGrant("tenant", "token"))
    monkeypatch.setattr(cloud, "grant_principal_sha256", lambda *a: "a" * 64)
    monkeypatch.setattr(cloud.requests, "post", lambda *a, **kw: _X02UnreadBody(400))
    with pytest.raises(CloudError) as caught:
        x02_solve.prepare_job({"execution_context": {}}, SimpleNamespace(lost=False))
    assert caught.value.classification == "CLOUD_REQUEST_REJECTED"
    assert refusals == ["CLOUD_REQUEST_REJECTED"]
    assert exchange["state"] == "refused"


class _SyncRetryReply(AsyncReply):
    def __init__(self, status=503, body=b"", headers=None):
        super().__init__(status, body, headers)
        self.closed = False

    def __exit__(self, *args):
        self.closed = True
        return False


class _SyncRetryTransport:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def post(self, url, **kwargs):
        assert url == cloud.SOLVER_URL
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def test_sync_retry_alb_503_then_success(monkeypatch, x02_request):
    busy = _SyncRetryReply(headers={"Server": "awselb/2.0"})
    transport = _SyncRetryTransport([busy, _SyncRetryReply(200, b"solver body")])
    sleeps = []

    def sleep(seconds):
        assert busy.closed
        sleeps.append(seconds)

    monkeypatch.setattr(cloud.time, "sleep", sleep)
    assert cloud.post_stringer(x02_request, CloudGrant("tenant", "token"),
                               _transport=transport) == b"solver body"
    assert len(transport.calls) == 2
    assert sleeps == [1.0]
    assert transport.calls[0]["data"] == transport.calls[1]["data"]
    assert isinstance(transport.calls[0]["data"], bytes)
    assert transport.calls[0]["timeout"] == (5, 45)
    assert all(call["headers"] == {"Authorization": "Bearer token",
        "Content-Type": "application/json"} for call in transport.calls)
    assert all(call["allow_redirects"] is False and call["stream"] is True
               for call in transport.calls)


@pytest.mark.parametrize("preserve_uncertainty", [False, True])
def test_sync_retry_alb_503_exhaustion(monkeypatch, x02_request, preserve_uncertainty):
    replies = [_SyncRetryReply(headers={"Server": "awselb/2.0"}) for _ in range(3)]
    transport = _SyncRetryTransport(replies)
    sleeps = []
    monkeypatch.setattr(cloud.time, "sleep", sleeps.append)
    with pytest.raises(CloudError) as caught:
        cloud.post_stringer(x02_request, CloudGrant("tenant", "token"),
                            preserve_uncertainty=preserve_uncertainty, _transport=transport)
    assert (caught.value.classification, caught.value.status) == ("cloud_upstream_failure", 502)
    assert len(transport.calls) == 3
    assert sleeps == [1.0, 2.0]
    assert all(reply.closed for reply in replies)


@pytest.mark.parametrize("status,headers,classification,error_status", [
    (400, {}, "CLOUD_REQUEST_REJECTED", 400),
    (502, {"Server": "awselb/2.0"}, "cloud_upstream_failure", 502),
    (504, {"Server": "awselb/2.0"}, "cloud_upstream_failure", 502),
    (503, {}, "cloud_upstream_failure", 502),
    (503, {"Server": "solver"}, "cloud_upstream_failure", 502),
])
def test_sync_retry_does_not_retry_other_statuses(monkeypatch, x02_request, status,
                                                headers, classification, error_status):
    transport = _SyncRetryTransport([_SyncRetryReply(status, headers=headers)])
    sleeps = []
    monkeypatch.setattr(cloud.time, "sleep", sleeps.append)
    with pytest.raises(CloudError) as caught:
        cloud.post_stringer(x02_request, CloudGrant("tenant", "token"), _transport=transport)
    assert (caught.value.classification, caught.value.status) == (classification, error_status)
    assert len(transport.calls) == 1
    assert sleeps == []


def test_sync_retry_connect_timeout_then_success(monkeypatch, x02_request):
    transport = _SyncRetryTransport([requests.ConnectTimeout(), _SyncRetryReply(200, b"ok")])
    sleeps = []
    monkeypatch.setattr(cloud.time, "sleep", sleeps.append)
    assert cloud.post_stringer(x02_request, CloudGrant("tenant", "token"),
                               _transport=transport) == b"ok"
    assert len(transport.calls) == 2
    assert sleeps == [1.0]


def test_sync_retry_connection_refused_exhaustion(monkeypatch, x02_request):
    transport = _SyncRetryTransport([
        requests.ConnectionError(ConnectionRefusedError()) for _ in range(3)])
    sleeps = []
    monkeypatch.setattr(cloud.time, "sleep", sleeps.append)
    with pytest.raises(CloudError) as caught:
        cloud.post_stringer(x02_request, CloudGrant("tenant", "token"),
                            preserve_uncertainty=True, _transport=transport)
    assert (caught.value.classification, caught.value.status) == ("cloud_upstream_failure", 502)
    assert len(transport.calls) == 3
    assert sleeps == [1.0, 2.0]


@pytest.mark.parametrize("failure", [
    requests.ReadTimeout(), requests.Timeout(),
    requests.ConnectionError(ConnectionResetError()),
])
@pytest.mark.parametrize("preserve_uncertainty,classification", [
    (True, "solve_outcome_unknown"), (False, "cloud_upstream_failure"),
])
def test_sync_retry_does_not_retry_uncertain_transport(monkeypatch, x02_request, failure,
                                                      preserve_uncertainty, classification):
    transport = _SyncRetryTransport([failure])
    sleeps = []
    monkeypatch.setattr(cloud.time, "sleep", sleeps.append)
    with pytest.raises(CloudError) as caught:
        cloud.post_stringer(x02_request, CloudGrant("tenant", "token"),
                            preserve_uncertainty=preserve_uncertainty, _transport=transport)
    assert (caught.value.classification, caught.value.status) == (classification, 502)
    assert len(transport.calls) == 1
    assert sleeps == []


def test_sync_retry_stops_after_postwrite_failure(monkeypatch, x02_request):
    transport = _SyncRetryTransport([requests.ConnectTimeout(), requests.ReadTimeout()])
    sleeps = []
    monkeypatch.setattr(cloud.time, "sleep", sleeps.append)
    with pytest.raises(CloudError) as caught:
        cloud.post_stringer(x02_request, CloudGrant("tenant", "token"),
                            preserve_uncertainty=True, _transport=transport)
    assert (caught.value.classification, caught.value.status) == ("solve_outcome_unknown", 502)
    assert len(transport.calls) == 2
    assert sleeps == [1.0]


def test_sync_retry_requires_time_for_next_attempt(monkeypatch, x02_request):
    transport = _SyncRetryTransport([_SyncRetryReply(headers={"Server": "awselb/2.0"})])
    ticks = iter([0.0, 0.0, 47.0])
    sleeps = []
    monkeypatch.setattr(cloud.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(cloud.time, "sleep", sleeps.append)
    with pytest.raises(CloudError) as caught:
        cloud.post_stringer(x02_request, CloudGrant("tenant", "token"), _transport=transport)
    assert (caught.value.classification, caught.value.status) == ("cloud_upstream_failure", 502)
    assert len(transport.calls) == 1
    assert sleeps == []
