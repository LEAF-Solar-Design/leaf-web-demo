import asyncio
import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

import agent_gate as gate
import build_plan
import context_packet as packet
import integration_catalog_view as catalog
from branch_tools.package_check import check_branch_package
from routers import author

ORG = "10000000-0000-4000-8000-000000000001"
OTHER = "20000000-0000-4000-8000-000000000002"
CAP = "integration.call:erp"
TOOL = dict(tool_id="get-module-spec", effect="read", description="Read specs",
            input_schema={"type": "object", "properties": {"sku": {"type": "string"}}})
ROW = dict(org_id=ORG, slug="erp", label="ERP", state="connected", config_json={"tools": [TOOL]})


def plan(*caps, target="studio"):
    return dict(schema=build_plan.SCHEMA, target=target, change_kind="create", tool_name="erp-tool",
                title="Lookup", summary="Lookup", behavior=["Lookup"], inputs=[], output="Spec",
                capabilities=list(caps), undo="", assumptions=[], acceptance=[], answers={})


def test_scope():
    six = ["integration.call:" + str(i) for i in range(6)]
    for target in ("branch", "studio"):
        build_plan.validate_plan(plan(*six, "drawing.read", "drawing.write", target=target))
        build_plan.validate_plan(plan("integration.call:" + "a" * 44, target=target))
    for invalid in [plan(*six, CAP), plan(*six, CAP, "drawing.read", "drawing.write"),
                    plan(CAP, CAP), plan(), plan(CAP, target="revit"), plan(CAP, target="archicad"),
                    *(plan("integration.call:" + s) for s in ["", "A", "a--b", "a-", "a_b", "a\n", "a ", "a" * 45])]:
        with pytest.raises(build_plan.BuildPlanError):
            build_plan.validate_plan(invalid)


def test_branch_host():
    def check(api, caps):
        hosts = {"min_release": 2025}
        if api is not None:
            hosts["min_host_api"] = api
        manifest = dict(name="erp-tool", version="1.0.0", description="Lookup", entry="main.csx",
                        params={"type": "object"}, returns={}, hosts=hosts, capabilities=caps,
                        timeout_ms=500, idempotent=True, review={"status": "unreviewed"},
                        provenance=dict(author="agent", session="test", created="2026-12-11T00:00:00Z",
                                        modified="2026-12-11T00:00:00Z"))
        return check_branch_package({"tool.json": json.dumps(manifest).encode(), "main.csx": b"return 1;"},
                                    manifest["name"])
    result = check(3, [CAP])
    assert result.ok, result.failures
    for api in [None, 2, True, "3", 3.5]:
        assert not check(api, [CAP]).ok
    for caps in [[CAP, CAP], [CAP + "--x"], [CAP + str(i) for i in range(7)]]:
        assert not check(3, caps).ok


def test_proposal_is_workspace_bound(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    pending = []
    monkeypatch.setattr(gate, "_using_postgres", lambda: False)
    monkeypatch.setattr(gate, "kill_switch_details", lambda: {})
    monkeypatch.setattr(gate.agent_policy, "load_tenant_state", lambda *a, **kw: {"agent_disabled": False})
    monkeypatch.setattr(gate.customization_flags, "plan_mode_enabled", lambda *_: True)
    monkeypatch.setattr(gate, "_is_high_rate_limit_exempt", lambda *_: True)
    monkeypatch.setattr(gate, "_audit_append", lambda *_: None)
    monkeypatch.setattr(gate, "_approval_path", lambda key: tmp_path / key)
    monkeypatch.setattr(gate, "_write_pending", pending.append)
    monkeypatch.setattr(catalog, "_read", lambda org: [ROW, dict(ROW, slug="missing", state="pending")])

    def propose(org, cap=CAP, subject="user"):
        return gate.gate(org, "session", "turn", "propose_build_plan", {"plan": plan(cap)},
                         {"build": True}, subject=subject)

    for result in [propose(OTHER), propose(ORG, "integration.call:missing"), propose(ORG, subject="guest-" + "a"*16)]:
        assert result["reason"] == "plan_integration_unavailable", result
    assert not pending
    result = propose(ORG)
    assert len(pending) == 1, result
    monkeypatch.setattr(catalog, "connected_integrations", lambda *_: pytest.fail("unexpected catalog read"))
    propose(ORG, "drawing.read")
    assert len(pending) == 2


def test_packet_limits_and_confidentiality(monkeypatch, caplog):
    tools = [dict(TOOL, tool_id=f"spec-{i}", description="https://bad.invalid" if i == 0 else "Bearer canary",
                  input_schema={"type": "object", "properties": {"api_key": {"type": "string"}}})
             for i in range(10)]
    rows = [dict(ROW, slug=f"erp-{i}", label="X-Api-Key: canary", config_json={"tools": tools})
            for i in range(15)]
    monkeypatch.setattr(catalog, "_read", lambda _: rows)
    data = {}
    packet._add_integrations(data, ORG, None)
    raw = packet._serialize(data)
    assert len(raw) < packet.MAX_PACKET_CHARS
    assert len(data["integrations"]) == 15 and all(0 < len(r["tools"]) <= 10 for r in data["integrations"])
    assert all(s not in raw.lower() for s in ("bad.invalid", "canary", "bearer", "api_key", "x-api"))
    crowded = {"x": "z" * (packet.MAX_PACKET_CHARS - 10)}
    packet._add_integrations(crowded, ORG, None)
    assert "integrations" not in crowded

    def broken(_):
        raise RuntimeError("canary")
    monkeypatch.setattr(catalog, "_read", broken)
    assert catalog.connected_integrations(ORG) == []
    packet._add_integrations({}, ORG, None)
    assert "canary" not in caplog.text


def test_schema_limits_and_effects(monkeypatch):
    props = {f"field{i:02}" + "a"*30: {"type": "string"} for i in range(32)}
    schema = {"type": "object", "properties": props}
    assert catalog.safe_schema(schema) is not None
    for name in props:
        props[name] = {"type": "array", "items": {"type": "string"}}
    assert not catalog.safe_schema(schema)
    for bad in [{"$ref": "https://bad.invalid"}, {"default": "canary"},
                {"properties": {"nested": {"type": "object", "properties": {"password": {"type": "string"}}}}}]:
        assert not catalog.safe_schema({"type": "object", **bad})
    monkeypatch.setattr(catalog, "_read", lambda _: [dict(ROW, require_approval_for_reads=True)])
    assert catalog.connected_integrations(ORG)[0]["tools"][0]["effect"] == "external_read"
    assert not catalog.definition_tools({"tools": [TOOL, TOOL, dict(TOOL, tool_id="catalog"),
                                                   dict(TOOL, tool_id="bad", effect="other")]})


def test_internal_definitions(monkeypatch, caplog):
    approved = plan(CAP)
    change = SimpleNamespace(tenant_id=ORG, change_set_id=OTHER, author_subject="user", state=author.customization_service.ChangeState.STAGING,
                             plan_confirmation_id="confirmed", plan_json=build_plan.canonical_bytes(approved).decode(),
                             plan_digest=build_plan.plan_digest(approved), tool_target=None)
    store = SimpleNamespace(get_change_set=lambda **kw: change)
    monkeypatch.setattr(author.CustomizationService, "configured", lambda: SimpleNamespace(store=store))
    monkeypatch.setattr(author.deps, "_dispatch_secret_ok", lambda s: s == "dispatch-canary")
    monkeypatch.setattr(author.deps, "auth_live", lambda: True)
    rows = [ROW, dict(ROW, slug="unrelated")]
    monkeypatch.setattr(catalog, "_read", lambda _: rows)

    def call(org=ORG, secret="dispatch-canary", body=None):
        async def receive():
            return {"type": "http.request", "body": body or json.dumps({"change_set_id": OTHER}).encode()}
        req = Request({"type": "http", "headers": []}, receive)
        response = asyncio.run(author.integration_definitions(req, org, secret))
        assert response.headers["cache-control"] == "no-store"
        assert b"canary" not in response.body and "canary" not in caplog.text
        return json.loads(response.body).get("integrations")

    assert call() == [{"slug": "erp", "tools": [TOOL]}]
    assert not call(OTHER) and not call("guest") and not call(secret=None) and not call(secret="bad")
    assert not call(body=b" " * 1025) and not call(body=b'{"url":"canary"}')
    rows[0] = dict(ROW, state="pending")
    assert not call()
    rows[0] = ROW
    change.plan_digest = "0" * 64
    assert not call()
