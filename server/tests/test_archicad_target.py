import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from starlette.requests import Request

import agent_gate
import build_plan
import build_stage_authority
import customization_service
import deps
import turn_runner
from branch_tools.package_check import check_branch_package
from customization_authority import PublishRequest, TenantBinding
from customization_models import ChangeSetNotFoundError
from customization_service import CustomizationService, CustomizationServiceError
from customization_store import SQLiteCustomizationStore
from routers import author as author_router
from routers.author import AuthorRequest, _stage_targets


NAME = "panel-gap-check"
ROOT = f"archicad-tools/{NAME}"
TENANT = "tenant-a"
AUTHOR = "auth0|author"
REFERENCE = Path(__file__).parent / "fixtures" / "branch_tools" / "reference-package" / NAME


def archicad_plan():
    return {
        "schema": build_plan.SCHEMA, "target": "archicad", "change_kind": "create",
        "tool_name": NAME, "title": "Check panel gaps", "summary": "Flag close panels.",
        "behavior": ["Read the panel gaps."], "inputs": [], "output": "Panel gaps",
        "capabilities": ["drawing.read"], "undo": "", "assumptions": [], "acceptance": [], "answers": {},
    }


def test_archicad_create_plan_and_author_fields():
    plan = archicad_plan()
    assert build_plan.validate_plan(plan) == plan
    assert "Target: Archicad tool" in build_plan.render_description(plan)
    with pytest.raises(build_plan.BuildPlanError, match="change_kind"):
        build_plan.validate_plan({**plan, "change_kind": "revise", "target_tool_name": NAME})
    pick = {
        "name": "panel", "type": "pick", "description": "Panel",
        "default": None, "prompt": "Pick a panel", "dxf": ["INSERT"],
    }
    with pytest.raises(build_plan.BuildPlanError, match="inputs"):
        build_plan.validate_plan({**plan, "inputs": [pick]})
    assert _stage_targets(AuthorRequest(target="archicad"), True) == {"target": "archicad"}
    assert _stage_targets(AuthorRequest(target="archicad"), False) == {"target": "archicad"}
    with pytest.raises(CustomizationServiceError, match="archicad_target_unavailable"):
        _stage_targets(AuthorRequest(target="archicad", mode="one_off"), False)


def reference_package():
    return {
        path.relative_to(REFERENCE).as_posix(): path.read_bytes()
        for path in REFERENCE.rglob("*") if path.is_file()
    }


def archicad_package():
    files = reference_package()
    manifest = json.loads(files["tool.json"])
    manifest["hosts"] = {"archicad_min": 28}
    return {
        "tool.json": json.dumps(manifest).encode(),
        "main.csx": b'#load "lib/helper.csx"\nreturn new { count = Ctx.Ac.GetSelection().Count };\n',
        "lib/helper.csx": b"int Metres(int value) => value;\n",
    }


def test_archicad_package_hosts_and_nested_picks():
    branch = reference_package()
    assert check_branch_package(branch, NAME).ok
    assert {failure["rule"] for failure in check_branch_package(branch, NAME, target="archicad").failures} == {"V10"}
    archicad = archicad_package()
    checked = check_branch_package(archicad, NAME, target="archicad")
    assert checked.ok, checked.failures
    assert checked.allowlist_sha256 is None
    assert not check_branch_package(archicad, NAME).ok

    manifest = json.loads(archicad["tool.json"])
    manifest["hosts"]["min_host_api"] = 2
    manifest["params"]["properties"]["nested"] = {
        "type": "array", "items": {"type": "string", "x-leaf-pick": {}},
    }
    checked = check_branch_package(
        {**archicad, "tool.json": json.dumps(manifest).encode()}, NAME, target="archicad",
    )
    assert {failure["rule"] for failure in checked.failures} == {"V7", "V10"}


def test_approved_archicad_plan_stages_commit_bound_package(tmp_path, monkeypatch):
    repo = tmp_path / "tenant"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            text=True,
        ).strip()

    git("init", "-q")
    registry = b'{"tools":[]}'
    (repo / "registry.json").write_bytes(registry)
    git("add", "registry.json")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    files = archicad_package()
    for path, data in files.items():
        destination = repo / ROOT / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    git("add", ROOT)
    git("commit", "-qm", "stage")
    staged = git("rev-parse", "HEAD")
    (repo / ROOT / "main.csx").write_bytes(b"working copy")

    store = SQLiteCustomizationStore(tmp_path / "customization.db")
    service = CustomizationService(store)
    tenant = deps.TenantContext(TENANT, subject=AUTHOR, tier="hosted_pro")
    monkeypatch.setattr(customization_service, "enabled", lambda *_: True)
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    monkeypatch.setattr(customization_service.entitlements, "entitlements_for", lambda *_: {"build": True})
    monkeypatch.setattr(customization_service.author_quota, "enforce", lambda *_, **__: None)
    monkeypatch.setattr(service, "_authority", lambda: SimpleNamespace(authorize_stage=lambda **_: None))
    monkeypatch.setattr(service, "_release", lambda: SimpleNamespace(
        release_id="release-a", workspace_contract_sha256="d" * 64,
    ))
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: (base, None))
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _: repo / ".git")
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", "secret"))
    monkeypatch.setattr(customization_service, "finish_stage_authority_for_change", lambda _: None)
    monkeypatch.setattr(build_stage_authority, "mint", lambda *_: "leased-turn")
    monkeypatch.setattr(deps, "active_stage_author_subject", lambda *_: AUTHOR)
    monkeypatch.setattr(turn_runner, "turn_plan_choice", lambda *_: True)
    monkeypatch.setattr(agent_gate, "author_plan_mode", lambda *_: True)
    monkeypatch.setattr(agent_gate, "consumed_build_plan", lambda *_: {
        "args": {"plan": archicad_plan()}, "confirmation_id": "plan-a",
    })

    admission = {
        "tenant": tenant, "description": "", "mode": "build", "idempotency_key": "stage-a",
        "authority_session_id": "session-a", "authority_turn_id": "turn-a", "plan_confirmation_id": "plan-a",
    }
    with pytest.raises(CustomizationServiceError, match="plan_binding_mismatch"):
        service.enqueue_stage(**admission, target="branch")
    queued = service.enqueue_stage(**admission)
    assert queued["target"] == "archicad"
    change = store.get_change_set(tenant_id=TENANT, change_set_id=queued["change_set_id"])
    source_args = {"change_set_id": change.change_set_id, "admit_review_call": lambda _: True}
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.stage_source(tenant=tenant, package=True, **source_args)
    receipt = {
        "contract": customization_service.CONTRACT, "tenant_id": TENANT,
        "change_set_id": change.change_set_id, "state": "staged", "base_commit": base,
        "staged_commit": staged, "catalog_digest": hashlib.sha256(registry).hexdigest(),
        "platform_release": change.desired_platform_release,
        "workspace_contract_digest": change.workspace_contract_digest, "idempotency_key": change.idempotency_key,
        "target": "archicad", "package_path": ROOT, "package_files": sorted(f"{ROOT}/{path}" for path in files),
    }
    attempts = [{"n": 1, "decision": "accept", "errors": 0, "diagnostics": []}]

    def post(url, *, json, **_):
        assert url == "http://harness.invalid/author/stage"
        assert json["target"] == "archicad"
        assert json["toolName"] == NAME
        assert "targetToolName" not in json
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "receipt": receipt, "compile_attempts": attempts,
        })

    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(CustomizationServiceError, match="invalid_staged_receipt"):
        service._validate_receipt({**receipt, "target": "branch"}, change)
    body = service.dispatch_stage(change)
    assert service._reconcile_staging(change, body)["receipt"] == receipt
    status = service.stage_status(tenant=tenant, change_set_id=change.change_set_id)
    assert status["target"] == "archicad"
    assert status["result"]["branch_package"]["name"] == NAME
    assert status["compile"]["attempts"] == attempts

    source, _ = service.stage_source(tenant=tenant, **source_args)
    assert source == files["main.csx"]
    data, headers = service.stage_source(tenant=tenant, package=True, **source_args)
    assert headers["X-Leaf-Source-Commit"] == staged
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert {path: archive.read(path) for path in archive.namelist()} == {
            f"{NAME}/{path}": data for path, data in files.items()
        }
    monkeypatch.setattr(author_router, "_customization_gate", lambda *_: None)
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    download = author_router.stage_status_route(change.change_set_id, Request({
        "type": "http", "query_string": b"view=source", "headers": [(b"accept", b"application/zip")],
    }), tenant)
    assert download.status_code == 200
    assert download.headers["Content-Type"] == "application/zip"
    assert download.headers["Cache-Control"] == "private, no-store"
    assert download.headers["X-Leaf-Source-Commit"] == staged
    with pytest.raises(ChangeSetNotFoundError):
        service.stage_source(tenant=deps.TenantContext("tenant-b", subject=AUTHOR), package=True, **source_args)

    publish = PublishRequest(change.change_set_id, staged, receipt["catalog_digest"],
                             change.desired_platform_release, change.workspace_contract_digest)
    for entry in (
        lambda: service.request_publication(tenant=tenant, change_set_id=change.change_set_id),
        lambda: service.publish(tenant=tenant, request=publish, confirmation_id="approval", idempotency_key="publish-a"),
        lambda: service.authorize_publish_callback(tenant_id=TENANT, receipt=receipt, expected_main_sha=base),
    ):
        with pytest.raises(CustomizationServiceError, match="archicad_publication_unavailable") as error:
            entry()
        assert error.value.status_code == 409
    assert store.get_publication_request(tenant_id=TENANT, change_set_id=change.change_set_id) is None
