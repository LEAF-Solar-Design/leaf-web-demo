import hashlib
import io
import json
import subprocess
import time
import zipfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request

import agent_gate
import agent_policy
import build_plan
import build_stage_authority
import customization_flags
import customization_service
import customization_stage_worker
import deps
import platform_link
import session_store
import turn_runner
from branch_tools.package_check import check_branch_package
from branch_tools import online_signer, tenant_catalog
from customization_authority import PublishRequest, TenantBinding
from customization_models import ChangeSetNotFoundError
from customization_service import CustomizationService, CustomizationServiceError
from customization_store import SQLiteCustomizationStore
from routers import author as author_router
from routers import tools as tools_router
from routers.author import AuthorRequest, _stage_targets


NAME = "panel-gap-check"
ROOT = f"archicad-tools/{NAME}"
TENANT = "11111111-1111-4111-8111-111111111111"  # a UUID, so tenant catalog publication accepts it
AUTHOR = "auth0|alice"
FULL_CAPS = {"build": True, "converse": True}
REFERENCE = Path(__file__).parent / "fixtures" / "branch_tools" / "reference-package" / NAME


@pytest.fixture
def agent_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    monkeypatch.delenv("LEAF_AGENT_POLICY_FILE", raising=False)
    monkeypatch.delenv("LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS", raising=False)
    for key, path in {
        "LEAF_AGENT_KILL_FILE": "agent.disabled",
        "LEAF_AGENT_APPROVALS_DIR": "approvals",
        "LEAF_AGENT_GRANTS_FILE": "grants.json",
        "LEAF_AGENT_RATE_FILE": "rate.json",
        "LEAF_AGENT_AUDIT": "audit.jsonl",
        "LEAF_AGENT_LEDGER": "ledger.jsonl",
        "LEAF_AGENT_TENANTS_FILE": "agent_tenants.json",
    }.items():
        monkeypatch.setenv(key, str(tmp_path / path))


@pytest.fixture
def active_author_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "legacy")
    monkeypatch.setattr(session_store, "DB_PATH", tmp_path / "sessions.db")
    monkeypatch.setattr(session_store, "_conn", None)
    session_store.ensure_started()
    session = session_store.get_or_create_session(TENANT, "drawing-a")["session_id"]
    turn = "turn-author"
    assert session_store.try_begin_turn(session, turn, 60, tier="hosted_pro", subject=AUTHOR)
    yield session, turn
    session_store._conn.close()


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


@pytest.mark.parametrize(("changes", "error_field"), [
    ({}, None),
    ({"tool_name": "abc"}, None),
    ({"tool_name": "a" * 64}, None),
    ({"tool_name": "a"}, "tool_name"),
    ({"tool_name": "ab"}, "tool_name"),
    ({"tool_name": "a" * 65}, "tool_name"),
    ({"tool_name": "ab--cd"}, "tool_name"),
    ({"change_kind": "revise", "target_tool_name": NAME}, "change_kind"),
    ({"target_tool_name": NAME}, "target_tool_name"),
    ({"inputs": [{"name": "panel", "type": "pick", "description": "Panel",
                  "default": None, "prompt": "Pick a panel", "dxf": ["INSERT"]}]}, "inputs"),
])
def test_archicad_plan_contract_matches_runtime(changes, error_field):
    schema_file = Path(__file__).resolve().parents[2] / "contract" / "build-plan.v1.schema.json"
    validator = Draft202012Validator(json.loads(schema_file.read_text(encoding="utf-8")))
    plan = {**archicad_plan(), **changes}
    assert validator.is_valid(plan) == (error_field is None)
    if error_field:
        with pytest.raises(build_plan.BuildPlanError, match=error_field):
            build_plan.validate_plan(plan)
    else:
        assert build_plan.validate_plan(plan) == plan


def test_shipped_author_gate_accepts_explicit_archicad_target(agent_env, monkeypatch):
    monkeypatch.setattr(customization_flags, "plan_mode_enabled", lambda _: False)
    result = agent_gate.gate(TENANT, "session-a", "turn-a", "author_tool",
                             {"target": "archicad", "description": "Check panel gaps."},
                             FULL_CAPS, subject=AUTHOR, plan_mode=False)
    assert result["decision"] == "awaiting_approval", result


def test_author_tool_target_enum_matches_fallback(agent_env, tmp_path):
    shipped = agent_policy.load_policy().actions["author_tool"]
    fallback = agent_policy.load_policy(tmp_path / "missing-policy.json").actions["author_tool"]
    shipped_targets = shipped.args_schema["properties"]["target"]["enum"]
    fallback_targets = fallback.args_schema["properties"]["target"]["enum"]
    assert "archicad" in shipped_targets
    assert shipped_targets == fallback_targets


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


def revit_plan():
    return {**archicad_plan(), "target": "revit"}


def revit_package():
    files = archicad_package()
    manifest = json.loads(files["tool.json"])
    manifest["hosts"] = {"revit_min": 2025}
    return {**files, "tool.json": json.dumps(manifest).encode(),
            "main.csx": b'return new { count = Ctx.Rv.GetSelection().Count };\n'}


def test_revit_plan_policy_and_target(agent_env, tmp_path, monkeypatch):
    plan = revit_plan()
    assert build_plan.validate_plan(plan) == plan
    assert "Target: Revit tool" in build_plan.render_description(plan)
    contract = json.loads((Path(__file__).parents[2] / "contract/build-plan.v1.schema.json").read_text())
    Draft202012Validator(contract).validate(plan)
    with pytest.raises(build_plan.BuildPlanError, match="change_kind"):
        build_plan.validate_plan({**plan, "change_kind": "revise", "target_tool_name": NAME})
    with pytest.raises(build_plan.BuildPlanError, match="tool_name"):
        build_plan.validate_plan({**plan, "tool_name": "ab"})
    assert "revit" in agent_policy.load_policy().actions["author_tool"].args_schema["properties"]["target"]["enum"]
    assert "revit" in agent_policy.load_policy(tmp_path / "missing-policy.json").actions["author_tool"].args_schema["properties"]["target"]["enum"]
    monkeypatch.setattr(customization_flags, "plan_mode_enabled", lambda _: False)
    assert agent_gate.gate(TENANT, "session-a", "turn-a", "author_tool",
                           {"target": "revit", "description": "Create a floor."}, FULL_CAPS,
                           subject=AUTHOR, plan_mode=False)["decision"] == "awaiting_approval"
    assert _stage_targets(AuthorRequest(target="revit"), True) == {"target": "revit"}
    with pytest.raises(CustomizationServiceError, match="revit_target_unavailable"):
        _stage_targets(AuthorRequest(target="revit", mode="one_off"), False)


def test_revit_package_host_range_and_pick_refusal():
    files = revit_package()
    for year in (2025, 2026, 2027):
        manifest = json.loads(files["tool.json"])
        manifest["hosts"] = {"revit_min": year}
        checked = check_branch_package({**files, "tool.json": json.dumps(manifest).encode()}, NAME, target="revit")
        assert checked.ok, checked.failures
    for hosts in ({"revit_min": 2024}, {"revit_min": 2028}, {"revit_min": 2025, "extra": 1},
                  {"archicad_min": 28}, {"min_release": 2025, "min_host_api": 2}):
        manifest["hosts"] = hosts
        checked = check_branch_package({**files, "tool.json": json.dumps(manifest).encode()}, NAME, target="revit")
        assert "V10" in {f["rule"] for f in checked.failures}
    manifest["hosts"] = {"revit_min": 2025}
    manifest["params"]["properties"] = {"nested": {"type": "array", "items": {"type": "string", "x-leaf-pick": {}}}}
    checked = check_branch_package({**files, "tool.json": json.dumps(manifest).encode()}, NAME, target="revit")
    assert "V7" in {f["rule"] for f in checked.failures}


def test_revit_budgeted_stage_fails_closed(stage_environment):
    service, _, admission = stage_environment
    with pytest.raises(CustomizationServiceError, match="budget_target_unsupported") as error:
        service.stage(**admission, target="revit", budget_usd=Decimal("1.00"))
    assert error.value.status_code == 422


def test_archicad_package_hosts_and_nested_picks():
    branch = reference_package()
    assert check_branch_package(branch, NAME).ok
    assert {failure["rule"] for failure in check_branch_package(branch, NAME, target="archicad").failures} == {"V10"}
    archicad = archicad_package()
    checked = check_branch_package(archicad, NAME, target="archicad")
    assert checked.ok, checked.failures
    assert checked.allowlist_sha256 is None
    assert not check_branch_package(archicad, NAME).ok
    for minimum in (28, 29, 30):
        candidate = json.loads(archicad["tool.json"])
        candidate["hosts"]["archicad_min"] = minimum
        assert check_branch_package({**archicad, "tool.json": json.dumps(candidate).encode()},
                                    NAME, target="archicad").ok
    for minimum in (27, 31):
        candidate = json.loads(archicad["tool.json"])
        candidate["hosts"]["archicad_min"] = minimum
        failures = check_branch_package({**archicad, "tool.json": json.dumps(candidate).encode()},
                                        NAME, target="archicad").failures
        assert "V10" in {failure["rule"] for failure in failures}

    manifest = json.loads(archicad["tool.json"])
    manifest["hosts"]["min_host_api"] = 2
    manifest["params"]["properties"]["nested"] = {
        "type": "array", "items": {"type": "string", "x-leaf-pick": {}},
    }
    checked = check_branch_package(
        {**archicad, "tool.json": json.dumps(manifest).encode()}, NAME, target="archicad",
    )
    assert {failure["rule"] for failure in checked.failures} == {"V7", "V10"}


def commit_package(tmp_path, target):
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
    root = f"{target}-tools/{NAME}"
    files = archicad_package() if target == "archicad" else revit_package() if target == "revit" else reference_package()
    if target in ("archicad", "revit"):
        files["main.csx"] = b"// Long script fixture\n" * 13_000 + files["main.csx"]
    for path, data in files.items():
        destination = repo / root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    git("add", root)
    git("commit", "-qm", "stage")
    staged = git("rev-parse", "HEAD")
    (repo / root / "main.csx").write_bytes(b"working copy")
    return repo, base, staged, hashlib.sha256(registry).hexdigest(), root, files


@pytest.fixture
def stage_environment(tmp_path, monkeypatch, agent_env, active_author_turn):
    store = SQLiteCustomizationStore(tmp_path / "customization.db")
    service = CustomizationService(store)
    tenant = deps.TenantContext(TENANT, subject=AUTHOR, tier="hosted_pro")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R6_MODE", "all")
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "off")
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    monkeypatch.setattr(customization_service.entitlements, "entitlements_for", lambda *_: {"build": True})
    monkeypatch.setattr(customization_service.author_quota, "enforce", lambda *_, **__: None)
    monkeypatch.setattr(service, "_authority", lambda: SimpleNamespace(authorize_stage=lambda **_: None))
    monkeypatch.setattr(service, "_release", lambda: SimpleNamespace(
        release_id="release-a", workspace_contract_sha256="d" * 64,
    ))
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("http://harness.invalid", "secret"))
    monkeypatch.setattr(customization_service, "finish_stage_authority_for_change", lambda _: None)
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority", lambda _: (TENANT, "hosted_pro"))
    monkeypatch.setattr(platform_link, "require_project_session_access", lambda session, *_, **__: session)
    monkeypatch.setattr(turn_runner, "turn_plan_choice", lambda *_: False)
    monkeypatch.setenv("LEAF_STAGE_GRANT_TTL_S", "600")
    session, turn = active_author_turn
    admission = {
        "tenant": tenant, "description": "Check panel gaps.", "mode": "build", "idempotency_key": "stage-a",
        "authority_session_id": session, "authority_turn_id": turn,
    }
    return service, tenant, admission


def close_author_turn(admission):
    session, turn = admission["authority_session_id"], admission["authority_turn_id"]
    session_store.append_event(session, turn, "turn_complete", {"stop_reason": "end_turn"})
    session_store.end_turn(session, turn)


def stage_receipt(change, staged, digest, root, files):
    return {
        "contract": customization_service.CONTRACT, "tenant_id": TENANT,
        "change_set_id": change.change_set_id, "state": "staged", "base_commit": change.base_commit,
        "staged_commit": staged, "catalog_digest": digest,
        "platform_release": change.desired_platform_release,
        "workspace_contract_digest": change.workspace_contract_digest, "idempotency_key": change.idempotency_key,
        "target": change.tool_target, "package_path": root, "package_files": sorted(f"{root}/{path}" for path in files),
    }


@pytest.mark.parametrize("target", ["branch", "archicad", "revit"])
def test_plan_off_unpublished_cad_iteration_keeps_tool_name(tmp_path, monkeypatch, stage_environment, target):
    service, _, admission = stage_environment
    repo, base, _, _, _, _ = commit_package(tmp_path, target)
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: (base, None))
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _: repo / ".git")

    queued = service.enqueue_stage(**admission, target=target, target_tool_name=NAME)
    change = service.store.get_change_set(tenant_id=TENANT, change_set_id=queued["change_set_id"])
    assert queued["change_kind"] == change.change_kind == "create"
    assert queued["tool_name"] == NAME
    assert queued["package_path"] == f"{customization_service._CAD_PACKAGE_ROOTS[target]}/{NAME}"
    assert change.target_tool_name is None
    assert customization_service._stage_request_details(change) == (admission["description"], NAME)


def test_plan_off_published_branch_iteration_stays_revision(monkeypatch, stage_environment):
    service, _, admission = stage_environment
    base = "a" * 40
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: (base, None))
    monkeypatch.setattr(service, "_plan_off_revise_target_exists", lambda *_, **__: True)
    revision = ("prior-change", "b" * 40)
    revision_base = []
    monkeypatch.setattr(service, "_branch_revision_base",
                        lambda *args: revision_base.append(args) or revision)

    queued = service.enqueue_stage(**admission, target="branch", target_tool_name=NAME)
    change = service.store.get_change_set(tenant_id=TENANT, change_set_id=queued["change_set_id"])
    assert queued["change_kind"] == change.change_kind == "revise"
    assert queued["target_tool_name"] == queued["tool_name"] == change.target_tool_name == NAME
    assert queued["package_path"] == f"branch-tools/{NAME}"
    assert revision_base == [(TENANT, base, NAME)]


@pytest.mark.parametrize("target", ["archicad", "revit"])
@pytest.mark.parametrize("plan_mode", [True, False], ids=["approved-plan", "plan-off-named-create"])
def test_archicad_worker_stages_commit_bound_package(tmp_path, monkeypatch, stage_environment, plan_mode, target):
    service, tenant, admission = stage_environment
    store = service.store
    repo, base, staged, digest, root, files = commit_package(tmp_path, target)
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: (base, None))
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _: repo / ".git")
    if plan_mode:
        monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
        monkeypatch.setattr(turn_runner, "turn_plan_choice", lambda *_: True)
        monkeypatch.setattr(build_stage_authority, "mint", lambda *_: "leased-turn")
        gate_args = (TENANT, admission["authority_session_id"], admission["authority_turn_id"])
        proposed = agent_gate.gate(*gate_args, "propose_build_plan", {"plan": {**archicad_plan(), "target": target}},
                                   FULL_CAPS, subject=AUTHOR, plan_mode=True)
        assert proposed["decision"] == "awaiting_approval", proposed
        confirmation = proposed["confirmation_id"]
        assert agent_gate.grant_approval(confirmation, by=AUTHOR)[0]
        consumed = agent_gate.gate(*gate_args, "author_tool", {"plan_confirmation_id": confirmation},
                                   FULL_CAPS, subject=AUTHOR, plan_mode=True)
        assert consumed["decision"] == "allow", consumed
        admission["plan_confirmation_id"] = confirmation
        with pytest.raises(CustomizationServiceError, match="plan_binding_mismatch"):
            service.enqueue_stage(**admission, target="branch")
    else:
        admission.update(target=target, target_tool_name=NAME)
    queued = service.enqueue_stage(**admission)
    assert queued["target"] == target
    change = store.get_change_set(tenant_id=TENANT, change_set_id=queued["change_set_id"])
    assert store.get_stage_grant(TENANT, change.change_set_id)["dispatches"] == 0
    source_args = {"change_set_id": change.change_set_id, "admit_review_call": lambda _: True}
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.stage_source(tenant=tenant, package=True, **source_args)
    receipt = stage_receipt(change, staged, digest, root, files)
    attempts = [
        {"n": 1, "decision": "compile_failed", "errors": 2, "diagnostics": [
            {"code": "ACSDK01", "file": "main.csx", "line": 2},
            {"code": "Unknown SDK diagnostic\n", "file": "source file", "line": 3},
        ]},
        {"n": 2, "decision": "accept", "errors": 0, "diagnostics": []},
    ]

    def post(url, *, json, headers, **_):
        assert url == "http://harness.invalid/author/stage"
        assert json["target"] == target
        assert json["toolName"] == NAME
        assert "targetToolName" not in json
        if not plan_mode:
            assert json["description"] == admission["description"]
            assert headers["X-Author-Services"] == "none"
            assert "X-Authority-Turn-Id" not in headers
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "receipt": receipt, "compile_attempts": attempts,
        })

    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(CustomizationServiceError, match="invalid_staged_receipt"):
        service._validate_receipt({**receipt, "target": "branch"}, change)
    if not plan_mode:
        other_root = f"{target}-tools/other-name"
        wrong_name = stage_receipt(change, staged, digest, other_root, files)
        with pytest.raises(CustomizationServiceError, match="plan_binding_mismatch"):
            service._validate_receipt(wrong_name, change)
        with pytest.raises(CustomizationServiceError, match="idempotency_replay"):
            service.enqueue_stage(**{**admission, "target_tool_name": "other-name"})
    close_author_turn(admission)
    assert customization_stage_worker.run_once("worker-a", service=service)
    assert store.get_stage_grant(TENANT, change.change_set_id)["dispatches"] == (0 if plan_mode else 1)
    status = service.stage_status(tenant=tenant, change_set_id=change.change_set_id)
    assert status["target"] == target
    assert status["result"]["branch_package"]["name"] == NAME
    assert status["compile"]["attempts"] == [
        {**attempts[0], "diagnostics": [
            attempts[0]["diagnostics"][0], {"code": "unparsed", "file": "unknown", "line": 3},
        ]},
        attempts[1],
    ]
    assert status["receipt"] == receipt

    source, _ = service.stage_source(tenant=tenant, **source_args)
    assert source == files["main.csx"]
    blob_reads = []
    read_blob = customization_service._git_blob

    def count_package_blobs(repo, object_name):
        if ":" not in object_name:
            blob_reads.append(object_name)
        return read_blob(repo, object_name)

    monkeypatch.setattr(customization_service, "_git_blob", count_package_blobs)
    data, headers = service.stage_source(tenant=tenant, package=True, **source_args)
    assert len(blob_reads) == len(files)
    assert headers["X-Leaf-Source-Commit"] == staged
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert {path: archive.read(path) for path in archive.namelist()} == {
            f"{NAME}/{path}": data for path, data in files.items()
        }
    monkeypatch.setattr(author_router, "_customization_gate", lambda *_: None)
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    from app import app as server_app

    web_origin = "https://studio.example.test"
    middleware = next(item for item in server_app.user_middleware if item.cls is CORSMiddleware)
    artifact_app = FastAPI()
    artifact_app.include_router(author_router.router)
    artifact_app.dependency_overrides[deps.require_tenant] = lambda: tenant
    client = TestClient(CORSMiddleware(artifact_app, **{**middleware.kwargs, "allow_origins": [web_origin]}),
                        base_url="https://api.example.test")
    url = f"/api/author/stages/{change.change_set_id}"
    source_response = client.get(f"{url}?view=source", headers={"Origin": web_origin})
    download = client.get(f"{url}?view=package", headers={"Origin": web_origin})
    for response in (source_response, download):
        assert response.headers["Access-Control-Allow-Origin"] == web_origin
        exposed = {header.strip().lower() for header in response.headers["Access-Control-Expose-Headers"].split(",")}
        assert {"x-leaf-source-commit", "x-leaf-source-path"} <= exposed
        assert response.headers["X-Leaf-Source-Commit"] == staged
    assert source_response.content == files["main.csx"]
    assert source_response.headers["X-Leaf-Source-Path"] == f"{root}/main.csx"
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert archive.read(f"{NAME}/main.csx") == files["main.csx"]
    assert download.status_code == 200
    assert download.headers["Content-Type"] == "application/zip"
    assert download.headers["Cache-Control"] == "private, no-store"
    assert download.headers["X-Leaf-Source-Commit"] == staged
    assert download.headers["X-Leaf-Package-Target"] == target
    with pytest.raises(ChangeSetNotFoundError):
        service.stage_source(tenant=deps.TenantContext("tenant-b", subject=AUTHOR), package=True, **source_args)
    monkeypatch.setattr(customization_flags, "inline_review_enabled", lambda _: False)
    with pytest.raises(CustomizationServiceError, match="stage_source_not_available"):
        service.stage_source(tenant=deps.TenantContext(TENANT, subject="auth0|other"), package=True, **source_args)

    with pytest.raises(CustomizationServiceError, match="tenant_catalog_unavailable") as error:
        service.request_publication(tenant=tenant, change_set_id=change.change_set_id)
    assert error.value.status_code == 503
    monkeypatch.setenv("LEAF_PLUGIN_BUILDER", "all")
    monkeypatch.setenv("LEAF_TENANT_TOOLS_DIR", str(tmp_path / "tenant-tools"))
    monkeypatch.setattr(service, "_publication_policy_state", lambda _: (True, False))
    requested = service.request_publication(tenant=tenant, change_set_id=change.change_set_id)
    assert requested["status"] == "awaiting_approval"
    assert requested["target"] == target
    assert requested["name"] == NAME

    # An independently approved Archicad or Revit publication must finish: signed package written
    # AND the change set durably PUBLISHED (never stranded in PUBLISHING).
    monkeypatch.delattr(service, "_authority")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_CONFIRMATION_SECRET", "fixture-confirmation-secret")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_INTERNAL_APPROVER_SUBJECT", "leaf:staff:reviewer")
    signer = online_signer.LocalKeySigner(ec.generate_private_key(ec.SECP256R1()))
    monkeypatch.setattr(online_signer, "configured_signer", lambda: signer)
    service.confirm(tenant_id=TENANT, change_set_id=change.change_set_id)
    published = service.request_publication(tenant=tenant, change_set_id=change.change_set_id)
    assert published["status"] == "published", published
    assert published["target"] == target
    assert published["name"] == NAME
    durable = store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    assert durable.state.value == "published"
    version_dir = tmp_path / "tenant-tools" / TENANT / NAME / published["version"]
    assert (version_dir / tenant_catalog.TARGET_FILE).read_text().strip() == target
    replay = service.request_publication(tenant=tenant, change_set_id=change.change_set_id)
    assert replay["status"] == "published"
    assert replay["target"] == target
    served = tenant_catalog.list_latest_versions(tmp_path / "tenant-tools", TENANT, target=target)
    assert [(item["name"], item["version"]) for item in served] == [(NAME, published["version"])]


def test_branch_source_accept_header_does_not_request_package(tmp_path, monkeypatch, stage_environment):
    service, tenant, admission = stage_environment
    repo, base, staged, digest, root, files = commit_package(tmp_path, "branch")
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: (base, None))
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _: repo / ".git")
    queued = service.enqueue_stage(**admission, target="branch")
    change = service.store.get_change_set(tenant_id=TENANT, change_set_id=queued["change_set_id"])
    service.record_staged_callback(tenant_id=TENANT, receipt=stage_receipt(change, staged, digest, root, files))
    monkeypatch.setattr(author_router, "_customization_gate", lambda *_: None)
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    source = author_router.stage_status_route(change.change_set_id, Request({
        "type": "http", "query_string": b"view=source", "headers": [(b"accept", b"application/zip")],
    }), tenant)
    plain_source = author_router.stage_status_route(change.change_set_id, Request({
        "type": "http", "query_string": b"view=source",
    }), tenant)
    assert source.status_code == 200
    assert source.headers["Content-Type"] == "application/octet-stream"
    assert source.headers["X-Leaf-Source-Commit"] == staged
    assert source.raw_headers == plain_source.raw_headers
    assert source.body == plain_source.body == files["main.csx"]
    package = author_router.stage_status_route(change.change_set_id, Request({
        "type": "http", "query_string": b"view=package",
    }), tenant)
    assert package.status_code == 200
    assert package.headers["Content-Type"] == "application/zip"
    reviewer = author_router.stage_status_route(change.change_set_id, Request({
        "type": "http", "query_string": b"view=package",
    }), deps.TenantContext(TENANT, subject="auth0|reviewer", tier="hosted_pro"))
    assert reviewer.status_code == 404


@pytest.mark.parametrize(("scenario", "reason"), [
    ("withdrawn", "stage_grant_withdrawn"),
    ("target-mismatch", "stage_grant_refused"),
    ("compile-failed", "customization_author_job_failed"),
])
def test_archicad_worker_refusals(monkeypatch, stage_environment, scenario, reason):
    service, tenant, admission = stage_environment
    store = service.store
    monkeypatch.setattr(service, "_stage_admission_base", lambda *_, **__: ("a" * 40, None))
    queued = service.enqueue_stage(**admission, target="archicad")
    change_id = queued["change_set_id"]
    assert store.get_stage_grant(TENANT, change_id)["dispatches"] == 0
    close_author_turn(admission)
    original_dispatch = service.dispatch_stage

    def dispatch(claimed):
        if scenario == "withdrawn":
            result = store.withdraw_stage(tenant_id=TENANT, change_set_id=change_id, author_subject=AUTHOR,
                                          now_ms=int(time.time() * 1000))
            assert result == {"withdrawn": False, "revoked": True}
        elif scenario == "target-mismatch":
            claimed = replace(claimed, tool_target="branch", request_fingerprint=(
                customization_service._stage_request_fingerprint(admission["description"], "branch")
            ))
        return original_dispatch(claimed)

    attempts = [{"n": 1, "decision": "compile_failed", "errors": 1,
                 "diagnostics": [{"code": "ACSDK01", "file": "main.csx", "line": 2}]}]
    posts = []

    def post(*args, **kwargs):
        posts.append(kwargs)
        response = SimpleNamespace(status_code=422, json=lambda: {"error": {
            "message": "Archicad compile refused", "compile": {"compile_attempts": attempts},
        }})
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(service, "dispatch_stage", dispatch)
    monkeypatch.setattr(requests, "post", post)
    assert customization_stage_worker.run_once("worker-a", service=service)
    status = service.stage_status(tenant=tenant, change_set_id=change_id)
    assert status["status"] == "failed", status
    assert status["error"]["reason_code"] == reason
    grant = store.get_stage_grant(TENANT, change_id)
    if scenario == "withdrawn":
        assert grant["revoked_reason"] == "withdrawn"
    if scenario == "compile-failed":
        assert len(posts) == grant["dispatches"] == 1
        assert status["compile"]["attempts"] == attempts
    else:
        assert not posts
        assert grant["dispatches"] == 0
    monkeypatch.setattr(author_router, "_customization_gate", lambda *_: None)
    monkeypatch.setattr(CustomizationService, "configured", lambda: service)
    package = author_router.stage_status_route(change_id, Request({
        "type": "http", "query_string": b"view=package",
    }), tenant)
    assert package.status_code == 404


def test_tenant_targets_pin_and_revocation_invariants(tmp_path, monkeypatch):
    tenant_id = "11111111-1111-4111-8111-111111111111"
    root = tmp_path / "tenant-tools"
    signer = online_signer.LocalKeySigner(ec.generate_private_key(ec.SECP256R1()))
    stamp = "2026-12-10T00:00:00Z"
    def add(name, version, target):
        package = f"{name}:{version}".encode()
        digest = hashlib.sha256(package).hexdigest()
        envelope = online_signer.sign_envelope_v2(
            signer, name=name, version=version, package_digest=digest,
            tiers=["studio_free"], audience_tenant=tenant_id, signed_at=stamp)
        tenant_catalog.write_version(root, tenant_id, name, version, package, envelope, digest,
                                     target=target)
        return digest

    old_digest = add(NAME, "1.0.0", "archicad")
    add(NAME, "1.1.0", "archicad")
    add("branch-demo", "1.0.0", "branch")
    legacy = root / tenant_id / "branch-demo" / "1.0.0" / "target.txt"
    legacy.unlink()
    assert {item["name"] for item in tenant_catalog.list_latest_versions(root, tenant_id)} == {"branch-demo"}
    assert tenant_catalog.list_latest_versions(root, tenant_id, target="archicad")[0]["version"] == "1.1.0"
    assert tenant_catalog.list_latest_versions(root, tenant_id, target="revit") == []

    tenant = deps.TenantContext(tenant_id, subject="auth0|owner", tier="hosted_pro")
    monkeypatch.setenv("LEAF_PLUGIN_BUILDER", "all")
    monkeypatch.setenv("LEAF_TENANT_TOOLS_DIR", str(root))
    monkeypatch.setattr(author_router, "_admit_review_call", lambda _: True)
    role = {"value": "viewer"}
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, role["value"], True))
    app = FastAPI()
    app.include_router(tools_router.router)
    app.include_router(author_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    client = TestClient(app)
    pin_url = f"/api/author/branch-tools/{NAME}/pin"
    assert client.put(pin_url, json={"version": "1.0.0"}).status_code == 403
    role["value"] = "owner"
    assert client.put(pin_url, json={"version": "1.0.0"}).json()["target"] == "archicad"
    catalog_url = "/api/tool-envelopes/tenant?target=archicad"
    assert client.get(catalog_url).json()["tools"][0]["version"] == "1.0.0"
    assert {item["name"] for item in client.get("/api/tool-envelopes/tenant").json()["tools"]} == {"branch-demo"}
    assert {item["name"] for item in client.get("/api/tool-envelopes/tenant?target=all").json()["tools"]} == {NAME, "branch-demo"}
    assert client.get("/api/tool-envelopes/tenant?target=bogus").json() == {"detail": "invalid_target"}
    add(NAME, "0.9.0", "branch")
    combined = client.get("/api/tool-envelopes/tenant?target=all").json()["tools"]
    assert {(item["name"], item["target"], item["version"]) for item in combined} == {
        (NAME, "archicad", "1.0.0"), (NAME, "branch", "0.9.0"),
        ("branch-demo", "branch", "1.0.0"),
    }
    assert [(item["name"], item["version"]) for item in client.get(
        "/api/tool-envelopes/tenant?target=branch").json()["tools"] if item["name"] == NAME] == [
            (NAME, "0.9.0")]
    versions_url = f"/api/tool-envelopes/tenant/{NAME}/versions?target=archicad"
    role["value"] = "viewer"
    versions = client.get(versions_url).json()
    assert versions["pinned_version"] == "1.0.0"
    assert [item["version"] for item in versions["versions"]] == ["1.1.0", "1.0.0"]

    revocations = online_signer.sign_revocations(signer, entries=[{
        "name": NAME, "version": "1.0.0", "package_digest": old_digest,
        "reason": "withdrawn", "revoked_at": stamp,
    }], issued_at=stamp)
    tenant_catalog.write_revocations(root, tenant_id, revocations)
    assert client.get(catalog_url).json()["tools"][0]["version"] == "1.1.0"
    assert client.get(versions_url).json()["pinned_version"] is None
    role["value"] = "owner"
    assert client.put(pin_url, json={"version": "1.0.0"}).status_code == 409
    assert client.delete(pin_url).json()["cleared"] is True
    assert client.delete(pin_url).json()["cleared"] is False
    envelope_url = f"/api/tool-envelopes/tenant/{NAME}/1.1.0/envelope"
    package_url = f"/api/tool-envelopes/tenant/{NAME}/1.1.0/package"
    assert client.get(envelope_url).status_code == 200
    assert client.get(package_url).status_code == 200
    # Tool removal is cut from this slice: no endpoint can hide a tool while a publication races it,
    # so a newly published version is always visible until it is revoked.
    assert client.post(f"/api/author/branch-tools/{NAME}/remove",
                       json={"reason": "kill", "revoke": True}).status_code in {404, 405}
    add(NAME, "1.2.0", "archicad")
    assert client.get(catalog_url).json()["tools"][0]["version"] == "1.2.0"
    assert client.get(f"/api/tool-envelopes/tenant/{NAME}/1.2.0/envelope").status_code == 200
    listed = client.get("/api/author/branch-tools?target=archicad").json()["tools"]
    assert {(item["version"], item["revoked"]) for item in listed} == {
        ("1.0.0", True), ("1.1.0", False), ("1.2.0", False)}
    assert all("removed" not in item for item in listed)
    assert {item["target"] for item in client.get("/api/author/branch-tools").json()["tools"]} == {
        "archicad", "branch"}
    assert client.get("/api/author/branch-tools?target=bogus").status_code == 400


def test_tenant_target_checkins_keep_legacy_branch_stamp(tmp_path):
    from datetime import datetime, timezone

    tenant_id = "11111111-1111-4111-8111-111111111111"
    root = tmp_path / "tenant-tools"
    now = datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc)
    assert tenant_catalog.record_plugin_check(root, tenant_id, now, target="archicad")
    assert tenant_catalog.plugin_check_at(root, tenant_id, target="archicad") == "2026-12-10T01:00:00Z"
    assert tenant_catalog.plugin_check_at(root, tenant_id, target="branch") is None
    assert tenant_catalog.record_plugin_check(root, tenant_id, now, target="branch")
    state = json.loads((root / tenant_id / ".plugin-check.json").read_text())
    assert set(state["by_target"]) == {"archicad", "branch"}

    other = "22222222-2222-4222-8222-222222222222"
    directory = root / other
    directory.mkdir()
    legacy = "2026-12-09T23:00:00Z"
    (directory / ".plugin-check.json").write_text(json.dumps({"last_plugin_check_at": legacy}))
    assert tenant_catalog.plugin_check_at(root, other, target="branch") == legacy
    assert tenant_catalog.plugin_check_at(root, other, target="archicad") is None
    assert tenant_catalog.record_plugin_check(root, other, now, target="archicad")
    assert tenant_catalog.plugin_check_at(root, other, target="branch") == legacy
    with pytest.raises(tenant_catalog.TenantCatalogError, match="invalid_target"):
        tenant_catalog.list_latest_versions(root, tenant_id, target="bogus")


def test_concurrent_target_checkins_never_lose_a_stamp(tmp_path, monkeypatch):
    import threading
    from datetime import datetime, timezone

    tenant_id = "33333333-3333-4333-8333-333333333333"
    root = tmp_path / "tenant-tools"
    now = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)
    original = tenant_catalog._read_plugin_check
    racer = {}

    def read_while_other_target_polls(*args):
        if not racer:
            racer["thread"] = threading.Thread(target=lambda: racer.update(result=(
                tenant_catalog.record_plugin_check(root, tenant_id, now, target="archicad"))))
            racer["thread"].start()
            racer["thread"].join(timeout=0.05)
        return original(*args)

    monkeypatch.setattr(tenant_catalog, "_read_plugin_check", read_while_other_target_polls)
    assert tenant_catalog.record_plugin_check(root, tenant_id, now, target="branch")
    racer["thread"].join(timeout=5)
    assert racer["result"] is True
    state = json.loads((root / tenant_id / ".plugin-check.json").read_text())
    assert state["by_target"] == {"branch": "2026-12-10T02:00:00Z", "archicad": "2026-12-10T02:00:00Z"}


def test_pin_inputs_accepted_by_api_round_trip(tmp_path, monkeypatch):
    tenant_id = "44444444-4444-4444-8444-444444444444"
    root = tmp_path / "t"  # short root: the 64-char version keeps Windows paths under MAX_PATH
    signer = online_signer.LocalKeySigner(ec.generate_private_key(ec.SECP256R1()))
    stamp = "2026-12-10T00:00:00Z"
    longest = "1" * 60 + ".0.0"
    assert len(longest) == tenant_catalog.PIN_LIMIT
    for version in ("1.0.0", longest):
        package = f"{NAME}:{version}".encode()
        digest = hashlib.sha256(package).hexdigest()
        envelope = online_signer.sign_envelope_v2(
            signer, name=NAME, version=version, package_digest=digest,
            tiers=["studio_free"], audience_tenant=tenant_id, signed_at=stamp)
        tenant_catalog.write_version(root, tenant_id, NAME, version, package, envelope, digest,
                                     target="archicad")
    tenant = deps.TenantContext(tenant_id, subject="auth0|owner", tier="hosted_pro")
    monkeypatch.setenv("LEAF_PLUGIN_BUILDER", "all")
    monkeypatch.setenv("LEAF_TENANT_TOOLS_DIR", str(root))
    monkeypatch.setattr(author_router, "_admit_review_call", lambda _: True)
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    app = FastAPI()
    app.include_router(tools_router.router)
    app.include_router(author_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    client = TestClient(app)

    pinned = client.put(f"/api/author/branch-tools/{NAME}/pin", json={"version": longest})
    assert pinned.status_code == 200, pinned.text
    assert tenant_catalog.read_pin(root, tenant_id, NAME, "archicad") == longest
    served = client.get("/api/tool-envelopes/tenant?target=archicad").json()["tools"]
    assert [(item["version"], item["pinned"]) for item in served] == [(longest, True)]
    with pytest.raises(tenant_catalog.TenantCatalogError, match="invalid_identity"):
        tenant_catalog.set_pin(root, tenant_id, NAME, "1" * 61 + ".0.0")


def _write_tenant_version(root, tenant_id, signer, name, version, target):
    package = f"{name}:{version}".encode()
    digest = hashlib.sha256(package).hexdigest()
    envelope = online_signer.sign_envelope_v2(
        signer, name=name, version=version, package_digest=digest,
        tiers=["studio_free"], audience_tenant=tenant_id, signed_at="2026-12-10T00:00:00Z")
    tenant_catalog.write_version(root, tenant_id, name, version, package, envelope, digest, target=target)
    return digest


def _branch_tools_client(monkeypatch, root, tenant_id):
    tenant = deps.TenantContext(tenant_id, subject="auth0|owner", tier="hosted_pro")
    monkeypatch.setenv("LEAF_PLUGIN_BUILDER", "all")
    monkeypatch.setenv("LEAF_TENANT_TOOLS_DIR", str(root))
    monkeypatch.setattr(author_router, "_admit_review_call", lambda _: True)
    monkeypatch.setattr(customization_service, "_binding",
                        lambda ctx: TenantBinding(str(ctx), ctx.subject, "owner", True))
    app = FastAPI()
    app.include_router(tools_router.router)
    app.include_router(author_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    return TestClient(app)


def test_workspace_pins_are_per_target_and_never_cross(tmp_path, monkeypatch):
    # Invariant: pinning one target's version never moves another target's pin (rollback holds).
    tenant_id = "55555555-5555-4555-8555-555555555555"
    root = tmp_path / "t"
    signer = online_signer.LocalKeySigner(ec.generate_private_key(ec.SECP256R1()))
    for version, target in (("1.0.0", "branch"), ("1.1.0", "branch"),
                            ("2.0.0", "archicad"), ("2.1.0", "archicad")):
        _write_tenant_version(root, tenant_id, signer, NAME, version, target)
    client = _branch_tools_client(monkeypatch, root, tenant_id)
    pin_url = f"/api/author/branch-tools/{NAME}/pin"

    def served(target):
        return [(item["version"], item["pinned"]) for item in client.get(
            f"/api/tool-envelopes/tenant?target={target}").json()["tools"]]

    assert client.put(pin_url, json={"version": "1.0.0"}).json()["target"] == "branch"
    assert client.put(pin_url, json={"version": "2.0.0"}).json()["target"] == "archicad"
    assert served("branch") == [("1.0.0", True)]
    assert served("archicad") == [("2.0.0", True)]
    for target, version in (("branch", "1.0.0"), ("archicad", "2.0.0")):
        listed = client.get(f"/api/tool-envelopes/tenant/{NAME}/versions?target={target}").json()
        assert listed["pinned_version"] == version
    assert client.delete(f"{pin_url}?target=bogus").status_code == 400
    assert client.delete(f"{pin_url}?target=archicad").json()["cleared"] is True
    assert served("archicad") == [("2.1.0", False)]
    assert served("branch") == [("1.0.0", True)]

    # The legacy single pin file is the Branch pin only; the per-target file wins and both clear together.
    assert client.delete(pin_url).json()["cleared"] is True
    legacy = root / tenant_id / NAME / tenant_catalog.PIN_FILE
    legacy.write_text("1.0.0\n")
    assert served("branch") == [("1.0.0", True)]
    assert served("archicad") == [("2.1.0", False)]
    assert client.put(pin_url, json={"version": "1.1.0"}).status_code == 200
    assert served("branch") == [("1.1.0", True)]
    assert client.delete(f"{pin_url}?target=branch").json()["cleared"] is True
    assert not legacy.exists()
    assert served("branch") == [("1.1.0", False)]
