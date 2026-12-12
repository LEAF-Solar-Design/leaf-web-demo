"""Member authority, one-shot approval and bounded plugin transport."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
from threading import Lock
import time
from types import SimpleNamespace
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest

import deps
import mcp_authority
from routers import mcp_gateway, workspace_integrations_plugin as plugin
import workspace_integration_executor as ex

ORG = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
URL = "/api/integrations/tool-call"
INTERNAL = "/internal/integrations/tool-call"
READ = dict(slug="erp", tool_id="lookup")
WRITE = dict(slug="erp", tool_id="create", arguments={"sku": "é"})
HEADERS = {"X-Tenant-Id": ORG, "X-Subject-Id": "auth0|alice", "X-Dispatch-Secret": "dispatch"}
AID = "approval_123456789"
TOKEN = "synthetic-private-token"


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    app.include_router(plugin.router)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def env(monkeypatch, client):
    monkeypatch.delenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    row = dict(slug="erp", org_id=ORG, label="ERP", state="connected", id="one")
    state = SimpleNamespace(subject="auth0|alice", org=ORG, tier="hosted_starter", live=True,
                            flags={}, role="read_only", rows=[row], approvals={}, approved=False,
                            executed=[], issued=[], channels=[], output={"data": 3}, fault=None)
    lock = Lock()

    def tenant():
        if not state.subject:
            raise HTTPException(401, TOKEN)
        return deps.TenantContext(state.org, subject=state.subject, tier=state.tier,
                                  org_id=state.org, authority_resolved=True, **state.flags)

    def issue(claims, **kwargs):
        state.issued.append(claims)
        return TOKEN, int(time.time()) + 120

    async def exchange(method, url, headers, body, limit, timeout):
        assert headers["Authorization"] == "Bearer " + TOKEN
        if state.fault == "timeout":
            raise httpx.ReadTimeout(TOKEN)
        if url.endswith("/approvals/" + AID):
            if method == "GET":
                return 200, state.approvals
            with lock:
                if state.approved:
                    return 403, {"status": "error", "code": "approval_decided"}
                assert json.loads(body)["argument_digest"] == state.approvals["argument_digest"]
                state.approved = True
            return 200, {"status": "approved"}
        state.channels.append(headers["X-Leaf-Gateway-Channel"])
        rpc = json.loads(body)
        name, call = rpc["params"]["name"], rpc["params"]["arguments"]
        if state.fault:
            result = {"status": state.fault, "code": "unknown_tool" if state.fault == "error" else TOKEN}
        elif name == "services_request":
            claims = state.issued[-1]
            binding = [claims[k] for k in ("tenant_id", "subject_id", "session_id", "authority_turn_id",
                                           "subscription_mount_id", "runner_profile_id")]
            value = dict(call, identity=binding, effect=state.effect)
            digest = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            result = dict(status="approval_required", approval_id=AID, argument_digest=digest,
                          expires_at=int(time.time()) + 300)
            state.approvals = dict(result, **call)
            del state.approvals["status"]
        else:
            if name == "services_confirm":
                assert state.approved and call == {"approval_id": AID}
            else:
                assert name == "services_read" and call["tool_id"] == "lookup"
            state.executed.append(name)
            result = {"status": "completed", "result": state.output}
        return 200, {"jsonrpc": "2.0", "id": rpc["id"], "result": {"structuredContent": result}}

    state.effect = "external_write"
    store = SimpleNamespace(list_integrations=lambda *a: state.rows, get_integration=lambda *a: row)
    slots = set()

    def reserve(conn, key, expiry):
        if key in slots:
            return False
        slots.add(key)
        return True

    monkeypatch.setitem(client.app.dependency_overrides, deps.require_tenant, tenant)
    monkeypatch.setattr(mcp_gateway, "_emit_attachment_exchanged", lambda *a: None)
    monkeypatch.setattr(deps, "auth_live", lambda: state.live)
    monkeypatch.setattr(deps, "_dispatch_secret_ok", lambda value: value == "dispatch")
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority", lambda sub: (state.org, state.tier))
    monkeypatch.setattr(plugin, "_role", lambda *a: state.role)
    monkeypatch.setattr(ex, "_store", lambda: store)
    state.results = ex.results_store()
    monkeypatch.setattr(ex, "results_store", lambda: SimpleNamespace(approval_job=lambda *a: None))
    monkeypatch.setattr(ex, "_connection", lambda: nullcontext(None))
    monkeypatch.setattr(ex, "consume_jti", reserve)
    monkeypatch.setattr(ex, "_tools", lambda r: [dict(tool_id="lookup", effect="read"),
                                                dict(tool_id="create", effect=state.effect)])
    monkeypatch.setattr(mcp_authority, "signer", lambda: SimpleNamespace(issue=issue))
    monkeypatch.setattr(mcp_authority, "attachment_audience", lambda: "broker")
    monkeypatch.setattr(mcp_authority, "approval_audience", lambda: "human")
    monkeypatch.setenv("LEAF_TENANT_MCP_BROKER_URL", "https://staging-api.leafdesign.ai")
    monkeypatch.setattr(ex, "exchange", exchange)
    state.post = lambda body=READ: client.post(URL, json=body)
    state.internal = lambda headers: client.post(INTERNAL, json=dict(READ, job_id="job-1"), headers=headers)
    state.approve = lambda body: client.post(URL + "/approve", json=body)
    state.client = client
    return state


@pytest.mark.parametrize("changes", [
    {"subject": None}, {"tier": "guest"}, {"live": False}, {"flags": {"backedge": True}},
    {"flags": {"verified_demo": True}}, {"role": None}, {"subject": "leaf-investor-demo|abc"},
])
def test_only_live_members(env, changes):
    vars(env).update(changes)
    reply = env.post()
    assert reply.status_code in (401, 403) and TOKEN not in reply.text
    assert not env.issued


def test_read_scoped_to_connected_tenant(env, caplog):
    env.rows.append(dict(env.rows[0], org_id=OTHER, slug="private"))
    env.rows.append(dict(env.rows[0], slug="desktop-control"))
    reply = env.post()
    assert reply.status_code == 200 and reply.json()["data"] == env.output
    assert ex.DIGEST.fullmatch(reply.json()["receipt_id"])
    claims = env.issued[0]
    assert claims["allowed_services"] == [*mcp_authority.PUBLIC_SERVICES, "int-erp"]
    assert claims["runner_profile_id"] == "plugin"
    assert env.post(dict(READ, slug="private")).status_code == 404
    assert env.executed == ["services_read"]
    for sensitive in [TOKEN, *env.channels]:
        assert sensitive not in caplog.text + reply.text


def request_approval(env):
    reply = env.post(WRITE)
    assert reply.status_code == 202 and not env.executed
    data = reply.json()
    assert data["effect"] == env.effect and data["arguments"] == WRITE["arguments"]
    return {k: data[k] for k in ("approval_id", "argument_digest")}


@pytest.mark.parametrize("effect", ["external_read", "external_write"])
def test_approval_once_with_fresh_channel(env, effect):
    env.effect = effect
    body = request_approval(env)
    reply = env.approve(body)
    assert reply.status_code == 200 and ex.DIGEST.fullmatch(reply.json()["receipt_id"])
    second = env.approve(body)
    assert second.status_code == 409 and second.json()["detail"] == "approval_consumed"
    assert env.executed == ["services_confirm"] and len(set(env.channels)) == 2


def test_concurrent_approval(env):
    body = request_approval(env)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: env.approve(body).status_code, range(2))) == [200, 409]
    assert env.executed == ["services_confirm"]


def test_approval_binds_actor_and_arguments_even_if_review_returns_data(env):
    body = request_approval(env)
    env.subject = "auth0:alice"
    assert env.approve(body).status_code == 403
    env.subject = "auth0|alice"
    assert env.approve(dict(body, argument_digest="0" * 64)).status_code == 403
    assert env.approve(dict(body, approval_id="../other")).status_code == 422
    env.approvals["arguments"] = {"sku": "changed"}
    assert env.approve(body).status_code == 403
    assert not env.approved and not env.executed


def test_removed_or_disconnected_cannot_run(env):
    body = request_approval(env)
    env.rows[0]["state"] = "error"
    assert env.post().status_code == env.approve(body).status_code == 404
    env.rows.clear()
    assert env.post().status_code == 404
    assert not env.approved and not env.executed


@pytest.mark.parametrize("tier", ["restricted", "unknown", "hosted_free"])
def test_tier_checked_again_at_approval(env, tier):
    body = request_approval(env)
    env.tier = tier
    assert env.post(WRITE).status_code == env.approve(body).status_code == 403
    assert not env.approved and not env.executed


def test_harness_cannot_select_plugin():
    with pytest.raises(HTTPException):
        mcp_gateway._runner_profile("plugin")
    assert "external_write" not in mcp_authority.tier_authority("hosted_starter")[1]


def test_dispatch_identity_and_per_job_limit(env):
    assert env.internal({}).status_code == 401
    assert env.internal({**HEADERS, "X-Tenant-Id": OTHER}).status_code == 403
    headers = HEADERS
    for _ in range(10):
        assert env.internal(headers).status_code == 200
    assert env.internal(headers).status_code == 429
    assert len(env.executed) == 10


@pytest.mark.parametrize("content", [
    b'{"slug":"erp","slug":"erp","tool_id":"lookup"}',
    b'{"slug":"erp","tool_id":"lookup","arguments":{"x":NaN}}',
    pytest.param(b"x" * 65537, id="oversize"), iter([b"x" * 32768, b"x" * 32769]),
])
def test_bad_or_oversized_body_never_dispatched(env, content):
    assert env.client.post(URL, content=content).status_code == 422
    assert not env.issued


@pytest.mark.parametrize("fault,status", [("timeout", 504), ("uncertain", 502), ("error", 404), ("bad", 502)])
def test_transport_failure_closed(env, fault, status):
    env.fault = fault
    reply = env.post()
    assert reply.status_code == status and TOKEN not in reply.text
    assert not env.executed


@pytest.mark.parametrize("output", [TOKEN, pytest.param("x" * 262145, id="oversize")])
def test_refused_broker_output(env, output):
    env.output = output
    assert env.post().status_code == 502

@pytest.mark.parametrize("expired", [False, True])
def test_approved_write_consumed_only_by_paused_owner(env, monkeypatch, expired):
    import sqlite3
    import integration_jobs
    import integration_runtime
    import jobs

    # Exercise the actual conditional delete against an in-memory SQL fake.
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.create_function("now", 0, time.time)
    db.create_function("to_timestamp", 1, lambda stamp: stamp)
    db.execute("CREATE TABLE workspace_integration_results (approval_id TEXT PRIMARY KEY, "
               "org_id, subject_id, job_id, result_json, receipt_id, expires_at DEFAULT (now()+600))")
    db.row_factory = lambda cur, row: {
        col[0]: json.loads(value) if col[0] == "result_json" else value
        for col, value in zip(cur.description, row)}
    conn = SimpleNamespace(execute=lambda sql, args=(): db.execute(
        sql.replace("%s", "?").replace("::jsonb", ""), args))
    monkeypatch.setattr(ex, "_connection", lambda: nullcontext(conn))
    monkeypatch.setattr(ex, "results_store", lambda: env.results)
    job = "job-1"
    reply = env.client.post(INTERNAL, headers=HEADERS, json=dict(WRITE, job_id=job))
    assert reply.status_code == 202
    pending = reply.json()
    assert pending.pop("status") == "approval_required" and pending["job_id"] == job
    body = {k: pending[k] for k in ("approval_id", "argument_digest")}
    assert env.approve(dict(body, job_id="wrong")).status_code == 403
    approved = env.approve(body)
    assert approved.status_code == 200
    assert env.approve(body).status_code == 409
    for org, subject, target in [(OTHER, env.subject, job), (ORG, "bob", job), (ORG, env.subject, "wrong")]:
        assert env.results.take_result(conn, org, ex.plugin_subject(subject), target, AID) is None

    tool = dict(capabilities=["integration.call:erp"])
    exe = dict(tool=tool)
    integration_jobs.initialize(exe, ORG, job, dict(subject_id=env.subject, tier=env.tier))
    source = 'def run(i, p): return call_integration("erp", "create", p)'
    ctx = exe["integration"]["context"]
    calls = []
    monkeypatch.setattr(integration_jobs.gateway, "call_tool",
                        lambda *a: calls.append(a) or dict(pending, status="approval_required"))

    def run(context, state):
        return integration_runtime.run(tool, source, "plugin.py", {}, WRITE["arguments"], ORG,
                                       context, state, False, integration_runtime.local_pass)

    kind, pause = run(ctx, None)
    assert kind == "pause"
    exe["integration"].update(pending=pause["pending_approval"], state=pause["integration_state"],
                              expires=pending["expires_at"])
    record = dict(job_id=job, status="approval_required", tenant_id=ORG)
    monkeypatch.setattr(integration_jobs, "execution", lambda _: json.loads(json.dumps(exe)))
    resumed = []
    monkeypatch.setattr(integration_jobs, "transition",
                        lambda j, t, updated, approval: resumed.append(updated["integration"]) or True)
    monkeypatch.setattr(jobs, "ensure_started", lambda: None)
    dispatched = []
    monkeypatch.setattr(jobs, "_redispatch_record", dispatched.append)
    if expired:
        db.execute("UPDATE workspace_integration_results SET expires_at=0")
    assert not integration_jobs.resume(record, OTHER, env.subject)
    assert not integration_jobs.resume(record, ORG, "bob")
    assert not integration_jobs.resume(dict(record, job_id="wrong"), ORG, env.subject)
    assert integration_jobs.resume(record, ORG, env.subject) is (not expired)
    assert not integration_jobs.resume(record, ORG, env.subject)
    assert dispatched == ([] if expired else [job])
    if not expired:
        assert resumed[0]["context"]["approved_receipt_ids"] == [approved.json()["receipt_id"]]
        assert run(resumed[0]["context"], resumed[0]["state"]) == ("ok", env.output)
    assert len(calls) == 1 and env.executed == ["services_confirm"]
    assert db.execute("SELECT count(*) AS n FROM workspace_integration_results").fetchone()["n"] == 0
    db.close()


@pytest.mark.parametrize("caps", [[], ["integration.call:other"], ["integration.call:erp"]])
def test_undeclared_or_design_write_never_calls_client(monkeypatch, tmp_path, caps):
    monkeypatch.delenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    import integration_runtime
    import tool_loader

    source = 'def run(i, p): return call_integration("erp", "create")'
    path = tmp_path / "plugin.py"
    path.write_text(source)
    design = caps == ["integration.call:erp"]
    calls = []
    monkeypatch.setattr(integration_runtime.gateway, "call_tool", lambda *a: calls.append(a))
    monkeypatch.setattr(integration_runtime.gateway, "read_allowed", lambda *a: False)
    monkeypatch.setattr(tool_loader, "resolve_local_file", lambda *a, **kw: path)
    monkeypatch.setattr(tool_loader, "_sandbox_tier", lambda: "subprocess" if design else "off")
    monkeypatch.setattr(tool_loader, "_run_source_in_sandbox", integration_runtime.local_pass)
    tool = dict(name="erp", version="1.0.0", entry="plugin.py", capabilities=caps)
    ctx = dict(subject_id="alice", tier="hosted_starter", job_id="job", approved_receipt_ids=[])
    result = tool_loader.run_tool_dynamic(tool, {}, {}, False, tenant_id=ORG,
                                          integration_context=ctx, test_source=source if design else None)
    assert not calls and not result["ok"]
    if design:
        assert result["error"]["reason_code"] == "approval_required_in_test"
    else:
        assert "CapabilityError" in str(result["error"])
