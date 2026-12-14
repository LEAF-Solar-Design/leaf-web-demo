import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import customization_service as service


def test_revit_revision_requires_current_published_tree(tmp_path, monkeypatch):
    name = "footprint-building"
    package = f"revit-tools/{name}"
    source = Path(__file__).resolve().parents[2] / "harness/revit-compile/fixtures" / name
    folder = tmp_path / package
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "test")
    git("config", "core.autocrlf", "false")
    (tmp_path / "registry.json").write_bytes(b"{}")
    git("add", "registry.json")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    folder.mkdir(parents=True)
    manifest = json.loads((source / "tool.json").read_bytes())
    manifest.update(review={"status": "unreviewed"}, provenance={
        "author": "agent", "created": "2026-01-01T00:00:00Z",
        "modified": "2026-01-01T00:00:00Z", "session": "revit-author:test"})
    files = {"tool.json": json.dumps(manifest).encode(), "main.csx": (source / "main.csx").read_bytes()}
    for path, data in files.items():
        (folder / path).write_bytes(data)
    git("add", package)
    git("commit", "-qm", "published")
    published = git("rev-parse", "HEAD")
    git("commit", "--amend", "-qm", "seed")
    manifest["version"] = "1.0.1"
    (folder / "tool.json").write_bytes(json.dumps(manifest).encode())
    git("commit", "-qam", "revision")
    staged = git("rev-parse", "HEAD")
    monkeypatch.setattr(service, "_bare_repo", lambda _: tmp_path / ".git")
    monkeypatch.setattr(service.customization_flags, "plugin_builder_enabled", lambda _: True)
    monkeypatch.setenv("LEAF_TENANT_TOOLS_DIR", str(tmp_path))
    common = dict(tenant_id="tenant", tool_target="revit", base_commit=base)
    row = SimpleNamespace(**common, staged_commit=published, change_set_id="published")
    store = Mock()
    store.list_published_branch_change_sets.return_value = [row]
    api = service.CustomizationService(store)
    _, checked = service.tenant_publish.reviewed_package(files, name, target="revit")
    current = dict(version="1.0.0", package_digest=checked.package_digest)
    catalog = dict(versions=[current], pinned_version=None)
    monkeypatch.setattr(service.tenant_catalog, "list_tool_versions", lambda *a, **kw: catalog)
    monkeypatch.setattr(service.tenant_publish, "read_publication", lambda *args:
                        SimpleNamespace(name=name, version="1.0.0", package_digest=checked.package_digest))
    change = SimpleNamespace(**common, staged_commit=staged, change_set_id="revision", change_kind="revise",
                             target_tool_name=name, desired_platform_release="test", workspace_contract_digest="a"*64,
                             idempotency_key="test", stage_prompt=None, prompt=None)
    receipt = dict(contract=service.CONTRACT, tenant_id="tenant", change_set_id="revision",
                   state="staged", base_commit=base, staged_commit=staged, platform_release="test",
                   workspace_contract_digest="a"*64, idempotency_key="test",
                   catalog_digest=hashlib.sha256(b"{}").hexdigest(), **api._branch_receipt_fields(change))
    assert api._verify_branch_stage_policy(change, receipt)[1]["main.csx"] == files["main.csx"]
    store.list_published_branch_change_sets.assert_called_with(tenant_id="tenant", tool_name=name, target="revit")
    for overrides in (dict(pinned_version="0.9.0"), dict(versions=[]),
                      dict(versions=[dict(current, package_digest="b"*64)])):
        with pytest.raises(service.CustomizationServiceError):
            monkeypatch.setattr(service.tenant_catalog, "list_tool_versions", lambda *a, **kw: {**catalog, **overrides})
            api._revit_revision_base("tenant", name, allow_missing=True)
