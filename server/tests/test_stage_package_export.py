"""Author package export (P3-S4): branch and studio zips, published state, reviewers refused."""
import hashlib
import io
import json
import subprocess
import zipfile
from dataclasses import replace

import pytest
import requests

import customization_service
import deps
from customization_models import ChangeState
from customization_service import CustomizationServiceError
from test_archicad_target import (  # noqa: F401  (fixtures)
    AUTHOR, NAME, TENANT, active_author_turn, agent_env, commit_package, stage_environment, stage_receipt,
)

SLUG = "gap-report"
REVIEWER = deps.TenantContext(TENANT, subject="auth0|reviewer", tier="hosted_pro")


def zip_entries(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {path: archive.read(path) for path in archive.namelist()}


def staged_branch(tmp_path, monkeypatch, stage_environment):
    service, tenant, admission = stage_environment
    repo, base, staged, digest, root, files = commit_package(tmp_path, "branch")
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: (base, None))
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _: repo / ".git")
    queued = service.enqueue_stage(**admission, target="branch")
    change = service.store.get_change_set(tenant_id=TENANT, change_set_id=queued["change_set_id"])
    service.record_staged_callback(tenant_id=TENANT, receipt=stage_receipt(change, staged, digest, root, files))
    return service, tenant, change, staged, files


def pin_change(monkeypatch, service, change):
    real = service.store.get_change_set

    def get_change_set(*, tenant_id, change_set_id):
        if tenant_id == change.tenant_id and change_set_id == change.change_set_id:
            return change
        return real(tenant_id=tenant_id, change_set_id=change_set_id)

    monkeypatch.setattr(service.store, "get_change_set", get_change_set)


def test_author_downloads_branch_package(tmp_path, monkeypatch, stage_environment):
    service, tenant, change, staged, files = staged_branch(tmp_path, monkeypatch, stage_environment)
    args = {"change_set_id": change.change_set_id, "admit_review_call": lambda _: True}
    data, headers = service.stage_source(tenant=tenant, package=True, **args)
    assert zip_entries(data) == {f"{NAME}/{path}": blob for path, blob in files.items()}
    assert headers["Content-Disposition"] == f'attachment; filename="{NAME}.zip"'
    assert headers["X-Leaf-Source-Commit"] == staged
    assert headers["X-Leaf-Package-Target"] == "branch"
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.stage_source(tenant=REVIEWER, package=True, **args)
    # The Archicad host emulator never runs a Branch package.
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.host_test_run(tenant=tenant, change_set_id=change.change_set_id, args={}, units_per_m=1.0,
                              admit_review_call=lambda _: True)


def test_published_branch_package_is_author_only(tmp_path, monkeypatch, stage_environment):
    service, tenant, change, staged, files = staged_branch(tmp_path, monkeypatch, stage_environment)
    published = service.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    published = replace(published, state=ChangeState.PUBLISHED)
    assert published.staged_commit == staged and published.catalog_digest
    pin_change(monkeypatch, service, published)
    args = {"change_set_id": change.change_set_id, "admit_review_call": lambda _: True}
    data, headers = service.stage_source(tenant=tenant, package=True, **args)
    assert zip_entries(data) == {f"{NAME}/{path}": blob for path, blob in files.items()}
    assert headers["X-Leaf-Source-Commit"] == staged
    # Only the package view widens: source stays STAGED-only.
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.stage_source(tenant=tenant, **args)
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.stage_source(tenant=REVIEWER, package=True, **args)


def commit_studio_tool(tmp_path):
    repo = tmp_path / "studio-tenant"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            text=True,
        ).strip()

    git("init", "-q")
    base_registry = b'{"tools":[]}'
    (repo / "registry.json").write_bytes(base_registry)
    git("add", "registry.json")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    tool = {"name": SLUG, "kind": "script", "entry": f"tools/{SLUG}/tool.py", "title": "Gap report"}
    source = b"def run(ctx):\n    return {'gaps': 0}\n"
    (repo / "registry.json").write_text(json.dumps({"tools": [tool]}), encoding="utf-8")
    (repo / "tools" / SLUG).mkdir(parents=True)
    (repo / "tools" / SLUG / "tool.py").write_bytes(source)
    git("add", "registry.json", "tools")
    git("commit", "-qm", "stage")
    return repo, base, git("rev-parse", "HEAD"), hashlib.sha256(base_registry).hexdigest(), tool, source


class RawBody:
    def __init__(self, data):
        self._body = io.BytesIO(data)

    def read(self, size, decode_content=False):
        return self._body.read(size)


class HarnessSource:
    def __init__(self, source, staged):
        self.status_code = 200
        self.raw = RawBody(source)
        self.headers = {
            "Content-Length": str(len(source)), "X-Leaf-Source-Commit": staged,
            "X-Leaf-Source-Blob": hashlib.sha1(f"blob {len(source)}\0".encode("ascii") + source).hexdigest(),
            "X-Leaf-Source-Sha256": hashlib.sha256(source).hexdigest(),
            "X-Leaf-Tool-Slug": SLUG, "Content-Type": "application/octet-stream",
        }

    def close(self):
        pass


@pytest.mark.parametrize("state", [ChangeState.STAGED, ChangeState.PUBLISHED])
def test_author_downloads_studio_package(tmp_path, monkeypatch, stage_environment, state):
    service, tenant, admission = stage_environment
    repo, base, staged, digest, tool, source = commit_studio_tool(tmp_path)
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: (base, None))
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _: repo / ".git")
    queued = service.enqueue_stage(**admission, target="branch")
    queued_change = service.store.get_change_set(tenant_id=TENANT, change_set_id=queued["change_set_id"])
    change = replace(queued_change, tool_target="studio", state=state, base_commit=base,
                     staged_commit=staged, catalog_digest=digest, change_kind="create")
    assert change.author_subject == AUTHOR
    pin_change(monkeypatch, service, change)
    posts = []

    def post(url, *, json, **_):
        posts.append(json)
        assert url == "http://harness.invalid/internal/author/staged-source"
        assert json["stagedCommit"] == staged and json["slug"] == SLUG
        return HarnessSource(source, staged)

    monkeypatch.setattr(requests, "post", post)
    args = {"change_set_id": change.change_set_id, "admit_review_call": lambda _: True}
    data, headers = service.stage_source(tenant=tenant, package=True, **args)
    entries = zip_entries(data)
    assert set(entries) == {f"{SLUG}/tool.json", f"{SLUG}/tool.py"}
    assert entries[f"{SLUG}/tool.py"] == source
    assert json.loads(entries[f"{SLUG}/tool.json"]) == tool
    assert headers["Content-Disposition"] == f'attachment; filename="{SLUG}.zip"'
    assert headers["X-Leaf-Source-Commit"] == staged
    assert headers["X-Leaf-Package-Target"] == "studio"
    assert len(posts) == 1
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.stage_source(tenant=REVIEWER, package=True, **args)
    assert len(posts) == 1
