"""Missing provisioned starter bodies resolve only for the starter's identity."""
import json
import logging
from pathlib import Path

import pytest

import customization_service
import tenant_paths
import tenant_starter_fixture
import tool_loader


TENANT = "starter-test"
REAL_FIXTURE = Path(__file__).resolve().parents[2] / "harness" / "tenant-starter"


@pytest.fixture
def starter(monkeypatch, tmp_path):
    tenants = tmp_path / "tenants"
    tenant = tenants / TENANT
    tenant.mkdir(parents=True)
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    tool = json.loads((REAL_FIXTURE / "registry.json").read_text(encoding="utf-8"))["tools"][0]
    (tenant / "registry.json").write_text(json.dumps({"tools": [tool]}), encoding="utf-8")
    (fixture / "registry.json").write_text(json.dumps({"tools": [tool]}), encoding="utf-8")
    body = fixture / tool["entry"]
    body.parent.mkdir(parents=True)
    body.write_text((REAL_FIXTURE / tool["entry"]).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("LEAF_TENANTS_DIR", str(tenants))
    monkeypatch.setenv("LEAF_TENANT_FIXTURE", str(fixture))
    monkeypatch.delenv("LEAF_TENANT_REPO", raising=False)
    monkeypatch.setattr(customization_service, "effective_catalog_pin", lambda _tid: None)
    monkeypatch.setattr(tenant_paths, "enabled", lambda *_args: False)
    monkeypatch.setattr(tool_loader, "_STARTER_FALLBACK_LOGGED", set())
    monkeypatch.setattr(tenant_starter_fixture, "_STARTER_REGISTRY_ERRORS_LOGGED", set())
    tenant_starter_fixture._starter_registry_ids.cache_clear()
    monkeypatch.setattr(tool_loader, "_sandbox_tier", lambda: "off")
    return tool, tenant, fixture


def assert_missing(tool, tenant_id=TENANT):
    assert tool_loader.resolve_local_file(tool, tenant_id) is None
    env = tool_loader.run_tool_dynamic(tool, {}, {}, aps_live=False, tenant_id=tenant_id)
    assert env["error"]["reason_code"] == "TOOL_LOCAL_IMPL_MISSING"


def test_missing_starter_body_resolves_and_runs(starter, caplog):
    tool, tenant, fixture = starter
    assert not (tenant / tool["entry"]).exists()
    with caplog.at_level(logging.INFO, logger="tool_loader"):
        assert tool_loader.resolve_local_file(tool, TENANT) == (fixture / tool["entry"]).resolve()
        env = tool_loader.run_tool_dynamic(
            tool, {"model_entity_counts": {"PV": 3}}, {}, aps_live=False, tenant_id=TENANT)
        assert env["ok"] is True
        assert env["result"] == {"counts": {"PV": 3}, "total": 3}
        assert tool_loader.resolve_local_file(tool, "another-tenant") is not None
    messages = [r.message for r in caplog.records if "starter fallback tool=" in r.message]
    assert messages == ["tool_loader: starter fallback tool=count-by-layer entry=tools/count-by-layer/tool.py"] * 2


def test_tenant_body_wins(starter, caplog):
    tool, tenant, _fixture = starter
    body = tenant / tool["entry"]
    body.parent.mkdir(parents=True)
    body.write_text("def run(intake, params): return ({'tenant': True}, None)\n", encoding="utf-8")
    with caplog.at_level(logging.INFO, logger="tool_loader"):
        assert tool_loader.resolve_local_file(tool, TENANT) == body.resolve()
    assert not caplog.records


@pytest.mark.parametrize("field,value", [
    ("version", "2.0.0"), ("name", "different-tool"), ("engine_op", "list_layers"),
])
def test_different_identity_is_an_honest_miss(starter, field, value):
    tool, _tenant, _fixture = starter
    assert_missing({**tool, field: value})


def test_entry_absent_from_fixture_is_an_honest_miss(starter):
    tool, _tenant, _fixture = starter
    assert_missing({**tool, "entry": "tools/unprovisioned/tool.py"})


@pytest.mark.parametrize("entry", ["count-by-layer.py", "../x.py", "authored/starter.py"])
def test_ineligible_entry_even_if_fixture_declares_it(starter, entry):
    tool, _tenant, fixture = starter
    tool = {**tool, "entry": entry}
    (fixture / "registry.json").write_text(json.dumps({"tools": [tool]}), encoding="utf-8")
    body = fixture / entry
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text("def run(intake, params): return ({}, None)\n", encoding="utf-8")
    assert_missing(tool)


def test_no_tenant_id_disables_fallback(starter):
    tool, _tenant, _fixture = starter
    assert_missing(tool, None)


def test_no_tenant_root_disables_fallback(starter, monkeypatch):
    tool, _tenant, _fixture = starter
    monkeypatch.delenv("LEAF_TENANTS_DIR")
    assert_missing(tool)


def test_missing_fixture_directory(starter, monkeypatch, tmp_path):
    tool, _tenant, _fixture = starter
    monkeypatch.setenv("LEAF_TENANT_FIXTURE", str(tmp_path / "absent"))
    assert_missing(tool)


@pytest.mark.parametrize("contents", ["{broken", "[]", '{"tools": [null]}'])
def test_malformed_registry_fails_closed_and_logs_once(starter, contents, caplog):
    tool, _tenant, fixture = starter
    (fixture / "registry.json").write_text(contents, encoding="utf-8")
    assert_missing(tool)
    assert_missing(tool)
    assert sum("starter fallback disabled" in r.message for r in caplog.records) == 1


def test_unreadable_registry_fails_closed(starter, monkeypatch, caplog):
    tool, _tenant, fixture = starter
    read_text = Path.read_text

    def read(path, *args, **kwargs):
        if path == fixture / "registry.json":
            raise PermissionError("unreadable")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    assert_missing(tool)
    assert_missing(tool)
    assert sum("starter fallback disabled" in r.message for r in caplog.records) == 1


def test_registry_cache_reads_once_and_invalidates_on_revision(starter, monkeypatch):
    tool, _tenant, fixture = starter
    registry = fixture / "registry.json"
    read_text = Path.read_text
    reads = []

    def read(path, *args, **kwargs):
        if path == registry:
            reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    assert tool_loader.resolve_local_file(tool, TENANT) is not None
    assert tool_loader.resolve_local_file(tool, TENANT) is not None
    assert reads == [registry]
    registry.write_text('{"tools": []}', encoding="utf-8")
    assert_missing(tool)
    assert reads == [registry, registry]
    assert tenant_starter_fixture._starter_registry_ids.cache_info().maxsize == 32


def test_fixture_without_body_is_an_honest_miss(starter):
    tool, _tenant, fixture = starter
    (fixture / tool["entry"]).unlink()
    assert_missing(tool)


def test_real_starter_fixture(starter, monkeypatch):
    tool, _tenant, _fixture = starter
    monkeypatch.setenv("LEAF_TENANT_FIXTURE", str(REAL_FIXTURE))
    assert tool_loader.resolve_local_file(tool, TENANT) == (REAL_FIXTURE / tool["entry"]).resolve()


def test_default_dev_fixture(starter, monkeypatch):
    tool, _tenant, _fixture = starter
    monkeypatch.delenv("LEAF_TENANT_FIXTURE")
    assert tool_loader.resolve_local_file(tool, TENANT) == (REAL_FIXTURE / tool["entry"]).resolve()
