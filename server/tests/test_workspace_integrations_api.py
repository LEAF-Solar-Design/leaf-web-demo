from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_gate as gate
import build_plan
import context_packet as packet
import deps
import integration_catalog_view as catalog
from branch_tools.package_check import integration_failures
from routers import workspace_integrations as api

KEY = "api-secret-sentinel"
BODY = dict(kind="rest_api", label="Company ERP", base_url="https://erp.example/hidden",
            auth=dict(type="api_key", header_name="X-API-Key", secret=KEY),
            endpoints=[dict(tool_id="spec", description="Spec", method="GET", path="/private")])


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    org, iid = str(uuid4()), str(uuid4())
    app = FastAPI()
    app.include_router(api.router)
    app.add_middleware(api.CallbackPrivacy)
    fake = SimpleNamespace(org=org, iid=iid, role="owner", tier="hosted_starter",
                           live=True, bound=org, subject="auth0|test", rows={}, pending={})
    app.dependency_overrides[deps.require_active_tenant] = lambda: deps.TenantContext(
        org, org_id=org, tier=fake.tier, subject=fake.subject, authority_resolved=True)
    monkeypatch.setattr(deps, "auth_live", lambda: fake.live)
    monkeypatch.setattr(api.platform_link, "platform_store", lambda: SimpleNamespace(
        resolve_active_identity_binding=lambda *a: SimpleNamespace(platform_tenant_id=fake.bound, binding_id=1),
        active_identity_role=lambda *a: fake.role, get_org=lambda *a: SimpleNamespace(status="active", tier=fake.tier)))
    monkeypatch.setattr(api, "_connection", lambda: nullcontext(None))
    monkeypatch.setattr(api.providers.egress, "_getaddrinfo",
                        lambda *a, **kw: [(0, 0, 0, "", ("8.8.8.8", 443))])
    monkeypatch.delenv("LEAF_TRUST_FORWARDED_PROTO", raising=False)
    monkeypatch.setenv("LEAF_APP_PUBLIC_BASE_URL", "https://app.example")
    store = api._store()

    def create(conn, tenant, **fields):
        if fake.iid == "full":
            raise store.CapacityError()
        if fake.iid == "duplicate":
            raise store.Conflict()
        pending = fields.pop("pending")
        row = dict(fields, id=fields["integration_id"], org_id=tenant,
                   state="pending" if pending else "connected", error_code=None,
                   credential_last4=KEY[-4:], credential_ciphertext=KEY, last_used_at=None,
                   require_approval_for_reads=False, created_at=1, updated_at=1)
        fake.rows[(tenant, row["id"])] = row
        if pending:
            fake.pending[pending[0]] = tenant, row["id"], 1, pending[1]
        return row

    def get(conn, tenant, iid):
        if (tenant, iid) not in fake.rows:
            raise store.Missing()
        return fake.rows[tenant, iid]

    def update(conn, tenant, iid, expected, **fields):
        row = get(conn, tenant, iid)
        assert row["updated_at"] == expected
        row.update(fields)
        return row

    def pop(conn, state):
        if state not in fake.pending:
            raise store.Missing()
        return fake.pending.pop(state)

    monkeypatch.setattr(store, "create_integration", create)
    monkeypatch.setattr(store, "get_integration", get)
    monkeypatch.setattr(store, "update_integration", update)
    monkeypatch.setattr(store, "list_integrations", lambda c, t: [r for (o, _), r in fake.rows.items() if o == t])
    monkeypatch.setattr(store, "delete_integration", lambda c, t, i: fake.rows.pop((t, i)))
    monkeypatch.setattr(store, "pop_pending", pop)
    with TestClient(app, base_url="https://app.example") as client:
        fake.client = client
        yield fake


ROOT = "/api/integrations"


@pytest.mark.parametrize("field,value", [("subject", None), ("live", False), ("role", None),
                                         ("tier", "guest"), ("bound", "other"),
                                         ("subject", "leaf-investor-demo|test")])
def test_no_member_no_access(env, field, value):
    setattr(env, field, value)
    for response in (env.client.get(ROOT), env.client.post(ROOT, json=BODY)):
        assert response.status_code in (401, 403)
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("role,tier", [("editor", "admin"), ("reviewer", "hosted_starter"),
                                       ("owner", "restricted")])
def test_member_read_only(env, role, tier, monkeypatch):
    env.role, env.tier = role, tier
    monkeypatch.setattr(deps, "admin_subjects", lambda: {env.subject})
    assert env.client.get(ROOT).status_code == 200
    assert env.client.post(ROOT, json=BODY).status_code == 403
    assert env.client.delete(ROOT + "/" + env.iid).status_code == 403


def test_secret_never_returned_or_logged(env, caplog):
    created = env.client.post(ROOT, json=BODY)
    assert created.status_code == 201, created.text
    path = ROOT + "/" + created.json()["id"]
    rotated = env.client.patch(path, json={"secret": "rotated-" + KEY})
    assert rotated.status_code == 200
    for response in (created, rotated, env.client.get(ROOT)):
        assert response.headers["cache-control"] == "no-store"
        assert not any(s in response.text for s in (KEY, "X-API-Key", "/hidden", "/private", "ciphertext"))
    key = next(iter(env.rows))
    env.rows["other", key[1]] = env.rows.pop(key)
    assert env.client.delete(path).status_code == 404
    assert KEY not in caplog.text


@pytest.mark.parametrize("name,status", [("full", 429), ("duplicate", 409)])
def test_conflict(env, name, status):
    env.iid = name
    assert env.client.post(ROOT, json=BODY).status_code == status


def test_untrusted_tls_and_malformed_bodies(env, caplog):
    url = "http://app.example"+ROOT
    headers = {"X-Forwarded-Proto": "https"}
    assert env.client.post(url, headers=headers, json=BODY).status_code == 400
    assert env.client.patch(url+"/"+env.iid, headers=headers, json={"secret": KEY}).status_code == 400
    for raw in (b"x"*65537, iter([b"x"*32000, b"x"*34000]), b'{"a":1,"a":2}', b'{"x":NaN}', KEY.encode()):
        response = env.client.post(ROOT, content=raw)
        assert response.status_code == 422 and KEY not in response.text
    for bad in (dict(BODY, label=KEY), dict(BODY, org_id="other"), dict(BODY, base_url="https://127.0.0.1"),
                dict(BODY, endpoints=[dict(BODY["endpoints"][0], effect="read")])):
        response = env.client.post(ROOT, json=bad)
        assert response.status_code == 422 and KEY not in response.text
    assert KEY not in caplog.text and not env.rows


def test_oauth_binding_replay_and_failed_revocation(env, monkeypatch, caplog):
    def prepare(tenant, record, redirect, **kw):
        return "https://auth.example/start", "a"*43, dict(
            tenant_id=tenant, server_id=record["id"], resource=record["url"], redirect_uri=redirect,
            client_id="client", client_secret=KEY, token_endpoint="https://auth.example/token",
            revocation_endpoint="https://auth.example/revoke", code_verifier=KEY)
    monkeypatch.setattr(api.tenant_mcp, "_prepare_connect", prepare)
    calls = []
    def exchange(*args, **kwargs):
        calls.append(1)
        return {"access_token": KEY}
    monkeypatch.setattr(api.tenant_mcp, "_exchange_code", exchange)
    body = dict(kind="mcp_remote", label="ERP", url="https://erp.example/mcp", auth={"type": "oauth2"})
    callback = ROOT+"/oauth/callback?state="+"a"*43+"&code=example"
    for mismatch in (True, False):
        response = env.client.post(ROOT, json=body)
        assert response.status_code == 201 and KEY not in response.text
        if mismatch:
            next(iter(env.pending.values()))[-1]["tenant_id"] = "other"
        assert env.client.get(callback).status_code == (422 if mismatch else 204)
        assert env.client.get(callback).status_code == 404
    assert calls == [1]
    path = ROOT+"/"+response.json()["integration"]["id"]
    monkeypatch.setattr(api, "_secret", lambda row: row["secret"])
    def failed(*a, **kw):
        raise ValueError(KEY)
    monkeypatch.setattr(api.providers, "request", failed)
    assert env.client.delete(path).status_code == 204
    assert env.client.delete(path).status_code == 404
    assert KEY not in caplog.text


def test_registry_reuses_local_pending_before_registration(monkeypatch):
    registry = api.tenant_mcp
    saved = {}
    monkeypatch.setattr(registry.tenant_mcp_store, "pending_authorize_url", lambda *a: saved.get("url"))
    monkeypatch.setattr(registry.tenant_mcp_store, "create_pending", lambda state, data: saved.update(data))
    calls = []
    def prepare(*args):
        calls.append(1)
        return "start", "state", {"url": "start"}
    monkeypatch.setattr(registry, "_prepare_connect", prepare)
    for _ in range(2):
        assert registry._start_connect("org", {"id": "i"}, "callback") == "start"
    assert calls == [1]


def test_workspace_pkce_never_persists_to_registry(env, monkeypatch):
    import base64
    import hashlib
    import json
    from urllib.parse import parse_qs, urlsplit

    def send(method, url, **kwargs):
        if method == "post":
            data = {"client_id": "public", "client_secret": KEY}
        elif "protected-resource" in url:
            data = {"authorization_servers": ["https://auth.example"]}
        else:
            data = dict(issuer="https://auth.example", registration_endpoint="https://auth.example/dcr",
                        authorization_endpoint="https://auth.example/start", token_endpoint="https://auth.example/token")
        response = api.requests.Response()
        response.status_code = 200
        response._content = json.dumps(data).encode()
        response._content_consumed = True
        return response
    monkeypatch.setattr(api, "_oauth_transport", lambda: send)
    monkeypatch.setattr(api.tenant_mcp.tenant_mcp_store, "create_pending", lambda *a: pytest.fail("local persistence"))
    url, (state, payload) = api._prepare(SimpleNamespace(subject=env.subject), env.iid, "https://erp.example/mcp")
    params = parse_qs(urlsplit(url).query)
    verifier = payload["code_verifier"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert params["state"] == [state] and params["code_challenge"] == [challenge]
    assert KEY not in url and verifier not in url


def test_callback_access_log_scope_stripped():
    async def downstream(scope, receive, send):
        assert scope["query_string"] == b""
    api.asyncio.run(api.CallbackPrivacy(downstream)(
        dict(type="http", path=ROOT+"/oauth/callback", query_string=b"code=private"), None, None))


def test_integration_grant_limits_and_host_api():
    cap = "integration.call:erp"
    plan = dict(schema=build_plan.SCHEMA, target="studio", change_kind="create", tool_name="erp-tool",
                title="Lookup", summary="Lookup", behavior=["Lookup"], inputs=[], output="Spec",
                capabilities=[cap], undo="", assumptions=[], acceptance=[], answers={})
    build_plan.validate_plan(plan)

    hosts = {"min_host_api": 3}
    assert not integration_failures([cap], hosts, "branch")
    for invalid in ({}, {"min_host_api": 2}):
        assert integration_failures([cap], invalid, "branch")[0]["rule"] == "V10"
    for caps in ([cap + "--x"], ["integration.call:" + "a" * 45], [cap + str(i) for i in range(7)]):
        with pytest.raises(build_plan.BuildPlanError):
            build_plan.validate_plan(dict(plan, capabilities=caps))
        assert integration_failures(caps, hosts, "branch")[0]["rule"] == "V8"


def test_plan_refuses_unconnected_integration(monkeypatch, tmp_path):
    monkeypatch.delenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    org = str(uuid4())
    plan = dict(schema=build_plan.SCHEMA, target="studio", change_kind="create", tool_name="erp-tool",
                title="Lookup", summary="Lookup", behavior=["Lookup"], inputs=[], output="Spec",
                capabilities=["integration.call:erp"], undo="", assumptions=[], acceptance=[], answers={})
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    pending = []
    monkeypatch.setattr(gate, "_validate_args", lambda *a, **kw: None)  # Skip generic JSON Schema validation.
    monkeypatch.setattr(gate, "_using_postgres", lambda: False)
    monkeypatch.setattr(gate, "kill_switch_details", lambda: {})
    monkeypatch.setattr(gate.agent_policy, "load_tenant_state", lambda *a, **kw: {"agent_disabled": False})
    monkeypatch.setattr(gate.customization_flags, "plan_mode_enabled", lambda *_: True)
    monkeypatch.setattr(gate, "_is_high_rate_limit_exempt", lambda *_: True)
    monkeypatch.setattr(gate, "_audit_append", lambda *_: None)
    monkeypatch.setattr(gate, "_approval_path", lambda key: tmp_path / key)
    monkeypatch.setattr(gate, "_write_pending", pending.append)
    row = dict(org_id=org, slug="erp", state="pending",
               config_json={"tools": [dict(tool_id="spec", effect="read", description="Spec")]})
    monkeypatch.setattr(catalog, "_read", lambda _: [row])
    result = gate.gate(org, "session", "turn", "propose_build_plan", {"plan": plan},
                       {"build": True}, subject="user")
    assert result["reason"] == "plan_integration_unavailable"
    assert not pending


def test_planning_context_bounds_and_redacts_integrations(monkeypatch):
    monkeypatch.delenv("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", raising=False)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    org = str(uuid4())
    tools = [dict(tool_id=f"spec-{i}", effect="read", description=desc,
                  input_schema={"type": "object", "properties": {"api_key": {"type": "string"}}})
             for i, desc in enumerate([BODY["base_url"], "Bearer " + KEY, "sk-testsecret"])]
    row = dict(org_id=org, slug="erp", label="X-API-Key: " + KEY, state="connected", config_json={"tools": tools})
    monkeypatch.setattr(catalog, "_read", lambda _: [row])
    data = {}
    packet._add_integrations(data, org, None)
    assert len(data["integrations"][0]["tools"]) == len(tools)
    raw = packet._serialize(data).lower()
    assert all(value not in raw for value in ("https://", "x-api-key", "api_key", "bearer", KEY, "sk-testsecret"))
    crowded = {"x": "z" * (packet.MAX_PACKET_CHARS - 10)}
    packet._add_integrations(crowded, org, None)
    assert "integrations" not in crowded
    assert len(packet._serialize(crowded)) < packet.MAX_PACKET_CHARS


@pytest.mark.parametrize("flag,runtime,enabled", [
    (None, " Staging ", True), (None, "production", False), (None, None, False),
    ("0", "staging", False), ("", "staging", False), ("1", "production", True),
])
def test_workspace_integrations_switch(monkeypatch, flag, runtime, enabled):
    from routers import mcp_gateway, workspace_integrations_broker, workspace_integrations_plugin

    for name, value in (("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", flag), ("LEAF_RUNTIME_ENV", runtime)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert api.workspace_integrations_enabled() is enabled
    if enabled:
        org = str(uuid4())
        monkeypatch.setattr(mcp_gateway.integrations, "connected_rows",
                            lambda *a, **kw: [dict(org_id=org, state="connected", slug="erp")])
        assert "int-erp" in mcp_gateway._chat_services(org)
        return
    app = FastAPI()
    routers = (api.router, workspace_integrations_plugin.router, workspace_integrations_broker.router)
    for router in routers:
        app.include_router(router)
    with TestClient(app) as client:
        for router in routers:
            for route in router.routes:
                for method in route.methods:
                    response = client.request(method, route.path.format(iid=uuid4()))
                    assert response.status_code == 404, (method, route.path)
                    assert response.json() == {"detail": "Not Found"}

    monkeypatch.setattr(mcp_gateway.integrations, "connected_rows",
                        lambda *a, **kw: pytest.fail("disabled chat queried integration metadata"))
    assert mcp_gateway._chat_services(str(uuid4())) == mcp_gateway.mcp_authority.PUBLIC_SERVICES


def test_member_input_fields_preserve_types_without_schema_values(env):
    schema = dict(type="object", required=["count"], properties={
        "count": dict(type="integer", default=17, examples=[15], description="private"),
        "metric": dict(type="boolean")})
    request = dict(BODY, endpoints=[dict(BODY["endpoints"][0], input_schema=schema)])
    assert env.client.post(ROOT, json=request).is_success
    env.role = "reviewer"
    tool = env.client.get(ROOT).json()["integrations"][0]["tools"][0]
    assert tool["fields"] == [dict(name="count", type="integer", required=True),
                              dict(name="metric", type="boolean", required=False)]
    assert "input_schema" not in tool
    for field in ("password", "api_key", "accessToken", "clientSecret"):
        assert api._input_fields(dict(type="object", properties={field: dict(type="string")})) == []
    assert api._input_fields(dict(type="object", properties={"items": dict(type="array")})) == []
