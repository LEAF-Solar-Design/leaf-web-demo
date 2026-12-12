"""Security invariants for Studio's integration trampoline."""
import json
import time
import sqlite3

import pytest

import deps
from routers import jobs as router

import integration_call_client as gateway
import integration_jobs
import integration_runtime
import jobs
import tool_loader as loader
from integration_helpers import CapabilityError, canonical


ORG = "870b43ca-5446-45c4-903c-7396280f9841"
CTX = dict(subject_id="auth0|owner", tier="hosted_starter", job_id="job-1",
           approved_receipt_ids=[])
TOOL = dict(name="read-erp", version="1.0.0", entry="plugin.py",
            capabilities=["drawing.read", "integration.call:erp"])
SOURCE = 'def run(intake, params):\n    return {"value": call_integration("erp", "get")}'


@pytest.fixture
def calls(monkeypatch):
    calls = []

    def call(org, context, request):
        calls.append(request)
        return dict(status="completed", data={"safe": 7}, receipt_id=f"{len(calls):064x}")

    monkeypatch.setattr(gateway, "call_tool", call)
    monkeypatch.setattr(gateway, "read_allowed", lambda org, slug, tool: tool == "get")
    return calls


def invoke(source=SOURCE, *, design=False, execute=integration_runtime.local_pass,
           context=CTX, state=None, tool=TOOL):
    return integration_runtime.run(tool, source, "plugin.py", {}, {}, ORG, context,
                                   state, design, execute)


@pytest.mark.parametrize("caps", [[], ["integration.call:other"], ["integration.call:erp--a"],
                                  ["integration.call:erp"] * 2])
def test_no_authority(monkeypatch, calls, tmp_path, caps):
    path = tmp_path / "plugin.py"
    path.write_text(SOURCE)
    monkeypatch.setattr(loader, "resolve_local_file", lambda *a, **kw: path)
    monkeypatch.setattr(loader, "_sandbox_tier", lambda: "off")
    env = loader.run_tool_dynamic(dict(TOOL, capabilities=caps), {}, {}, False,
                                  tenant_id=ORG, integration_context=CTX)
    assert not env["ok"] and "CapabilityError" in str(env["error"])
    assert not calls


@pytest.mark.parametrize("bad", [('other', 'get', {}), ('erp', 'catalog', {}),
                                  ('erp', 'get', {"x": "x" * 65529}),
                                  ('erp', 'get', {"x": float("inf")})], ids=["slug","reserved","size","finite"])
def test_entire_batch_checked_before_dispatch(calls, bad):
    def forged(*a, **kw):
        return "integration", {"integration_requests": [
            dict(slug="erp", tool_id="get", arguments={}),
            dict(zip(("slug", "tool_id", "arguments"), bad))]}
    with pytest.raises((CapabilityError, ValueError)):
        invoke(execute=forged)
    assert not calls


def test_call_budget_and_cache_copy(calls):
    source = '''def run(intake, params):
    items = call_integrations([("erp", "get", {"n": i}) for i in range(9)])
    items[0]["safe"] = 1
    return call_integration("erp", "get", {"n": 0})'''
    assert invoke(source) == ("ok", {"safe": 7})
    assert len(calls) == 9
    with pytest.raises(CapabilityError):
        invoke(source.replace("range(9)", "range(10)"))
    assert len(calls) == 19


def test_oversized_result_refused(monkeypatch):
    monkeypatch.setattr(gateway, "call_tool", lambda *a: dict(
        status="completed", receipt_id="a" * 64, data="x" * 262143))
    with pytest.raises(CapabilityError):
        invoke()


def test_isolation(monkeypatch, calls):
    marker = "dispatch-secret-marker"
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", marker)
    import builtins
    import io
    import os
    from types import SimpleNamespace

    payloads = []

    def capture(*args, **kwargs):
        # Run the actual runner with private streams and a captured audit hook.
        # Never install process-wide hooks or replace pytest's descriptors.
        payloads.append(json.loads(kwargs["input"]))
        assert marker not in str(kwargs["env"])
        hooks, output = [], io.BytesIO()
        modules = {
            "sys": SimpleNamespace(stdin=SimpleNamespace(buffer=io.BytesIO(kwargs["input"])),
                                   stdout=SimpleNamespace(buffer=output), addaudithook=hooks.append),
            "os": SimpleNamespace(path=os.path),
        }

        def isolated_import(name, *args):
            if name in modules:
                return modules[name]
            return builtins.__import__(name, *args)

        exec(loader._SANDBOX_RUNNER, {"__builtins__": dict(vars(builtins), __import__=isolated_import)})
        for event in ("socket.__new__", "socket.connect"):
            with pytest.raises(PermissionError):
                hooks[0](event, ())
        return SimpleNamespace(stdout=output.getvalue())

    monkeypatch.setattr(loader.subprocess, "run", capture)
    assert invoke(execute=loader._run_source_in_sandbox) == ("ok", {"value": {"safe": 7}})
    assert len(payloads) == 2
    assert marker not in str(payloads) and CTX["subject_id"] not in str(payloads)
    assert list(payloads[1]["integration_cache"].values()) == [{"safe": 7}]
    assert "receipt_id" not in str(payloads)


def test_design_batch_never_requests_approval(calls):
    source = '''def run(intake, params):
    return call_integrations([("erp", "get", {}), ("erp", "post", {})])'''
    assert invoke(source, design=True) == ("denied", "approval_required_in_test")
    assert not calls
    assert invoke(design=True)[1]["value"] == {"safe": 7}


def pending(request):
    return dict(status="approval_required", approval_id="approval-id-123456",
                argument_digest="d" * 64, expires_at=int(time.time()) + 120,
                integration=dict(slug="erp", label="ERP"), effect="external_write",
                tool_id=request["tool_id"], arguments=request["arguments"])


@pytest.fixture
def isolated_jobs(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(jobs._SCHEMA)
    monkeypatch.setattr(jobs, "_conn", conn)
    monkeypatch.setattr(jobs, "job_store_mode", lambda: "legacy")
    queue = []
    monkeypatch.setattr(jobs, "_redispatch_record", queue.append)
    monkeypatch.setattr(jobs, "ensure_started", lambda: None)
    yield queue
    jobs.reset_connection()


def test_approval_bound_once(monkeypatch, isolated_jobs):
    from concurrent.futures import ThreadPoolExecutor
    queue = isolated_jobs
    requests, approved = [], {}
    source = SOURCE.replace('"get"', '"post"')

    def call(org, ctx, request):
        requests.append(request)
        return pending(request)

    monkeypatch.setattr(gateway, "call_tool", call)
    monkeypatch.setattr(gateway, "lookup_approved_result", lambda *a, **k: approved.copy())
    job, subject = CTX["job_id"], CTX["subject_id"]
    exe = {"tool": TOOL}
    integration_jobs.initialize(exe, ORG, job, CTX)
    now = time.time()
    jobs._exec("INSERT INTO jobs (job_id,tenant_id,tool,params_json,dwg,status,progress,"
               "created_at,updated_at,execution_json) VALUES (?,?,?,'{}','demo','submitted',"
               "'queued',?,?,?)", (job, ORG, TOOL["name"], now, now, canonical(exe)))
    assert jobs.claim_lease(job, "worker") == 1
    ctx, generation = integration_jobs.dispatch(job, ORG, TOOL)
    kind, env = invoke(source, context=ctx["integration_context"])
    assert kind == "pause" and integration_jobs.pause(job, ORG, "worker", env)
    rec = dict(jobs._query("SELECT job_id,status,tenant_id,lease_owner FROM jobs")[0])
    assert rec["status"] == "approval_required" and rec["lease_owner"] is None
    assert not integration_jobs.resume(rec, ORG, subject)
    approved.update(status="completed", data={"created": 1}, receipt_id="f" * 64,
                    org_id=ORG, subject_id=subject, job_id=job, effect="external_write",
                    slug="erp", tool_id="post", approval_id="approval-id-123456",
                    argument_digest="d" * 64)
    assert not integration_jobs.resume(rec, ORG, "auth0|other")
    assert not integration_jobs.resume(rec, "other", subject)
    for key in ("argument_digest", "job_id", "subject_id", "receipt_id", "approval_id"):
        original, approved[key] = approved[key], "forged"
        assert not integration_jobs.resume(rec, ORG, subject)
        approved[key] = original
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: integration_jobs.resume(rec, ORG, subject),
                               range(2))) == [False, True]
    assert queue == [job]
    ctx, next_generation = integration_jobs.dispatch(job, ORG, TOOL)
    assert generation != next_generation
    with pytest.raises(gateway.IntegrationError):
        invoke(source + "\n", context=ctx["integration_context"], state=ctx["integration_state"])
    assert invoke(source, context=ctx["integration_context"], state=ctx["integration_state"]) == (
        "ok", {"value": {"created": 1}})
    assert not integration_jobs.resume(rec, ORG, subject)
    assert len(requests) == 1


@pytest.mark.parametrize("live", [False, True])
def test_write_stops_before_mutation(monkeypatch, live):
    import guest_uploads
    import store
    import write_loop
    from unittest.mock import Mock

    monkeypatch.setattr(write_loop, "ensure_demo_drawing", lambda *a: None)
    monkeypatch.setattr(write_loop, "read_intake", lambda *a: (1, {}))
    monkeypatch.setattr(store, "load_manifest", lambda *a: {})
    monkeypatch.setattr(store, "authorize_checkout", lambda *a: None)
    monkeypatch.setattr(store, "resolve_version", lambda *a: (1, "v1"))
    monkeypatch.setattr(guest_uploads, "read_marker", lambda *a: {"source_ext": ".dwg"})
    monkeypatch.setattr(write_loop, "drawing_mutations_refusal", lambda: None)
    monkeypatch.setattr(write_loop, "_live_execution_source_bytes", lambda b: (b, False))
    monkeypatch.setattr(loader, "published_tool_source_sha256", lambda *a: "a" * 64)
    monkeypatch.setattr(gateway, "call_tool", lambda org, ctx, r: pending(r))
    backend, da = Mock(), Mock()
    backend.get.return_value = b"dwg"
    tool = dict(TOOL, capabilities=["drawing.write", "integration.call:erp"])

    def planner(*args, integration_context, **kwargs):
        return invoke(context=integration_context, tool=tool)[1]

    write = write_loop.run_write_live if live else write_loop.run_write_mock
    body, code = write(tool, {}, ORG, backend=backend, t0=time.perf_counter(),
                       run_tool_dynamic_fn=planner, integration_context=CTX,
                       **({"da": da} if live else {}))
    assert code == 202 and body["status"] == "approval_required"
    backend.put.assert_not_called()
    da.run_tool.assert_not_called()


def test_test_source_denied_before_gateway(monkeypatch, calls):
    monkeypatch.setattr(loader, "_sandbox_tier", lambda: "subprocess")
    monkeypatch.setattr(loader, "_run_source_in_sandbox", integration_runtime.local_pass)
    env = loader.run_tool_dynamic(TOOL, {}, {}, False, tenant_id=ORG, integration_context=CTX,
                                  test_source=SOURCE.replace('"get"', '"post"'))
    assert env["error"]["reason_code"] == "approval_required_in_test"
    assert not calls
    env = loader.run_tool_dynamic(TOOL, {}, {}, False, tenant_id=ORG, integration_context=CTX,
                                  test_source=SOURCE)
    assert env["ok"] and len(calls) == 1


def test_transport_error_is_fixed(monkeypatch, caplog):
    async def fail(*args):
        raise ValueError("synthetic-dispatch-secret")

    monkeypatch.setattr(gateway, "_post", fail)
    with pytest.raises(gateway.IntegrationError) as failure:
        gateway.call_tool(ORG, CTX, dict(slug="erp", tool_id="get", arguments={}))
    assert failure.value.__context__ is None
    assert "synthetic-dispatch-secret" not in caplog.text + str(failure.value)



@pytest.mark.parametrize("valid", [False, True])
def test_microvm_must_prove_egress_before_dispatch(monkeypatch, calls, valid):
    from hashlib import sha256
    from types import SimpleNamespace
    import e2b_cost_meter
    receipts = []
    monkeypatch.setattr(loader, "_microvm_cmd", lambda: ["fake"])
    monkeypatch.setattr(e2b_cost_meter, "record_e2b_cost", lambda org, r: receipts.append(r))

    def transport(cmd, **kw):
        data = json.loads(kw["input"])
        job, audit = data["job"], data["audit"]
        assert "integration_context" not in job and "receipt_id" not in canonical(job)
        assert audit["job_hash"] == sha256(loader.canonical_json_bytes(job)).hexdigest()
        if job["integration_cache"]:
            result = dict(ok=True, ret={"form": "dict", "obj": {"safe": 7}})
        else:
            result = dict(integration_request=dict(slug="erp", tool_id="get", arguments={}))
        targets = set(loader._MICROVM_DENIED_TARGETS) | {"https://" + data["broker_host"] + "/"}
        blocked = {target: {"blocked": True} for target in targets}
        metadata = loader._MICROVM_METADATA_TARGET
        attempts = ("no_auth_get", "aws_token_put", "aws_invalid_token_get", "gcp_flavor_get",
                    "e2b_invalid_access_token_get", "invalid_bearer_get")
        receipt = dict(
            passed=True, configuredDenyAll=True, configuredBrokerOnly=True,
            configuredNoPublicTraffic=True, configuredTemplate=True, everyDeniedProbeBlocked=True,
            deniedProbes=blocked, brokerReached=None, boundary="tool",
            network=dict(allowOut=[], allowPublicTraffic=False, denyOut=["0.0.0.0/0"]),
            platformMetadataSafe=True, tenantNetworkNamespaceIsolated=valid,
            platformMetadata=dict(target=metadata, credential_material_present=False,
                                  attempts={key: {"blocked": True} for key in attempts}),
            tenantNetworkNamespace=dict(command_ok=True, blocked={
                **blocked, metadata: {"blocked": True}}),
            startedAt=1, stoppedAt=2, resourceUse={},
            resultHash=sha256(loader.canonical_json_bytes(result)).hexdigest())
        for key, value in audit.items():
            first, *tail = key.split("_")
            receipt[first + "".join(word.title() for word in tail)] = value
        return SimpleNamespace(stdout=json.dumps(dict(result=result, receipt=receipt)).encode())

    monkeypatch.setattr(loader.subprocess, "run", transport)
    monkeypatch.setattr(loader, "_sandbox_tier", lambda: "microvm")
    env = loader.run_tool_dynamic(TOOL, {}, {}, False, tenant_id=ORG, integration_context=CTX,
                                  test_source=SOURCE)
    if valid:
        assert env["ok"] and env["execution_provenance"]["passed"]
        assert len(calls) == 1 and len(receipts) == 2
    else:
        assert not env["ok"] and not calls and not receipts



def test_public_pause_is_owner_only(monkeypatch):
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    record = dict(status="approval_required", tenant_id=ORG, job_id=CTX["job_id"])
    pending_call = pending(dict(tool_id="post", arguments={"sku": "private"}))
    monkeypatch.setattr(integration_jobs, "execution", lambda _: {
        "integration": dict(context=CTX, tenant_id=ORG, pending=pending_call)})
    monkeypatch.setattr(jobs, "get_job", lambda _: record)

    def actor(subject):
        return deps.TenantContext(ORG, org_id=ORG, subject=subject, tier=CTX["tier"],
                                  authority_resolved=True)

    assert router._pending_body(record, actor(CTX["subject_id"]), {})["pending_approval"]
    assert not router._pending_body(record, actor("other"), {})
    assert router._resume(record["job_id"], actor("other")).status_code == 403


def test_no_progress_and_exact_bounds(calls):
    request = dict(slug="erp", tool_id="get", arguments={"x": "x" * 65528})
    assert len(canonical(request["arguments"])) == 65536

    def replay(*args, **kwargs):
        return "integration", {"integration_request": request}

    with pytest.raises(gateway.IntegrationError):
        invoke(execute=replay)
    assert calls == [request]


def test_http_rejects_echo_and_redirect(monkeypatch):
    secret = "synthetic-secret"
    monkeypatch.setenv("LEAF_PLATFORM_BASE_URL", "https://platform.example")
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", secret)
    body = dict(status="completed", data=secret, receipt_id="f" * 64)
    request = dict(slug="erp", tool_id="get", arguments={})

    class Response:
        headers = {}
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_raw(self):
            yield canonical(body).encode()

        def stream(self, method, url, **kwargs):
            assert json.loads(kwargs["content"]) == dict(request, job_id=CTX["job_id"])
            assert kwargs["headers"]["X-Tenant-Id"] == ORG
            assert kwargs["headers"]["X-Subject-Id"] == CTX["subject_id"]
            return self

    def client(**kwargs):
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        return Response()

    monkeypatch.setattr(gateway.httpx, "AsyncClient", client)
    with pytest.raises(gateway.IntegrationError):
        gateway.call_tool(ORG, CTX, request)
    body["data"] = 1
    Response.status_code = 307
    with pytest.raises(gateway.IntegrationError):
        gateway.call_tool(ORG, CTX, request)
    Response.status_code = 200
    assert gateway.call_tool(ORG, CTX, request) == body
