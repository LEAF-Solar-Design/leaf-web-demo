"""Catalog integrity when a create publishes onto a catalog that moved on.

A create staged on catalog B0 while another tool was published (B1) publishes by
replaying its one tool onto B1: main keeps both tools and lists both rows, and
the effective pin records the commit main holds with that commit's registry
digest. A real conflict (same name, or files under the same tool root) is still
refused as stale_base before anything is consumed.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

import customization_service
from customization_authority import PublishRequest, TenantBinding
from customization_models import ChangeState
from customization_service import CustomizationService, CustomizationServiceError
from customization_store import SQLiteCustomizationStore

TENANT = "acme"
RELEASE = "release-a"
CONTRACT_DIGEST = "d" * 64


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


def _blob(bare: Path, name: str) -> bytes:
    return subprocess.run(
        ["git", "--git-dir", str(bare), "show", name],
        check=True, capture_output=True, timeout=30,
    ).stdout


def _registry(work: Path, rows: list[dict]) -> None:
    (work / "registry.json").write_bytes(
        (json.dumps({"version": 1, "tools": rows}, indent=2) + "\n").encode("utf-8"))


def _row(name: str, directory: str) -> dict:
    return {"name": name, "version": "1.0.0", "entry": f"tools/{directory}/tool.py"}


def _tool_branch(work: Path, branch: str, name: str, directory: str) -> str:
    _git(work, "checkout", "-q", "-b", branch, "main")
    tool = work / "tools" / directory
    tool.mkdir(parents=True, exist_ok=True)
    (tool / "tool.py").write_bytes(f"def run():\n    return {name!r}\n".encode("utf-8"))
    (tool / "tool.json").write_bytes(json.dumps({"name": name}).encode("utf-8"))
    _registry(work, [_row(name, directory)])
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"add tool {name}")
    commit = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "main")
    return commit


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _registry(work, [])
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "empty catalog")
    commits = {"base": _git(work, "rev-parse", "HEAD")}
    commits["alpha"] = _tool_branch(work, "alpha", "alpha", "alpha")
    commits["beta"] = _tool_branch(work, "beta", "beta", "beta")
    commits["same_name"] = _tool_branch(work, "same-name", "alpha", "alpha-two")
    commits["same_path"] = _tool_branch(work, "same-path", "gamma", "alpha")
    gitdir = tmp_path / "git"
    gitdir.mkdir()
    bare = gitdir / f"{TENANT}.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(work, "push", "-q", str(bare), "main", "alpha", "beta", "same-name", "same-path")
    monkeypatch.setenv("LEAF_TENANT_GIT_DIR", str(gitdir))
    monkeypatch.setattr(customization_service, "enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(
        customization_service, "_binding",
        lambda _tenant: TenantBinding(TENANT, "approver-1", "owner", True),
    )
    service = CustomizationService(SQLiteCustomizationStore(tmp_path / "customization.db"))

    def verify_publish_confirmation(*, confirmation_id, **_kwargs):
        return (SimpleNamespace(approver_subject="approver-1", approval_kind=None, approver_role=None),
                f"sig-{confirmation_id}")

    monkeypatch.setattr(service, "_authority",
                        lambda: SimpleNamespace(verify_publish_confirmation=verify_publish_confirmation))
    harness_calls: list[str] = []

    def harness_publish(change, *, expected_main_sha=None):
        """The harness contract: fast-forward CAS, or replay the staged tool onto the named main."""
        expected = expected_main_sha or change.base_commit
        harness_calls.append(expected)
        main = _git(bare, "rev-parse", "refs/heads/main")
        if main != expected:
            raise CustomizationServiceError("publish_conflict", 409)
        if expected == change.base_commit:
            _git(bare, "update-ref", "refs/heads/main", change.staged_commit, expected)
            return change.staged_commit
        paths = [path for path in _git(bare, "diff", "--name-only", change.base_commit,
                                       change.staged_commit).splitlines()
                 if path != "registry.json"]
        staged_rows = json.loads(_blob(bare, f"{change.staged_commit}:registry.json"))["tools"]
        base_names = {row["name"] for row in json.loads(
            _blob(bare, f"{change.base_commit}:registry.json"))["tools"]}
        registry = json.loads(_blob(bare, f"{expected}:registry.json"))
        registry["tools"].extend(row for row in staged_rows if row["name"] not in base_names)
        _git(work, "checkout", "-q", "--detach", expected)
        _git(work, "checkout", change.staged_commit, "--", *paths)
        (work / "registry.json").write_bytes((json.dumps(registry, indent=2) + "\n").encode("utf-8"))
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", "replayed addition")
        replayed = _git(work, "rev-parse", "HEAD")
        _git(work, "checkout", "-q", "main")
        _git(work, "push", "-q", str(bare), f"{replayed}:refs/heads/main")
        return replayed

    monkeypatch.setattr(service, "_harness_publish", harness_publish)
    return SimpleNamespace(service=service, bare=bare, commits=commits, harness_calls=harness_calls)


def _staged(cat, key: str, staged: str):
    store = cat.service.store
    digest = hashlib.sha256(_blob(cat.bare, f"{staged}:registry.json")).hexdigest()
    row = store.create_change_set(
        tenant_id=TENANT, idempotency_key=key, base_commit=cat.commits["base"],
        desired_platform_release=RELEASE, workspace_contract_digest=CONTRACT_DIGEST,
        author_subject="author-1", change_set_id=str(uuid4()),
    )
    row = store.transition(
        tenant_id=TENANT, change_set_id=row.change_set_id, next_state=ChangeState.STAGING,
        expected_version=row.version, idempotency_key=f"staging:{key}",
        expected_state=ChangeState.CREATED,
    )
    return store.record_staged(
        tenant_id=TENANT, change_set_id=row.change_set_id, expected_version=row.version,
        idempotency_key=f"staged:{key}", staged_commit=staged, catalog_digest=digest,
        platform_release=RELEASE, workspace_contract_digest=CONTRACT_DIGEST,
    )


def _publish(cat, change, key: str):
    confirmation_id = f"confirm-{key}"
    cat.service.store.put_confirmation(
        confirmation_id=confirmation_id,
        payload={"tenant_id": TENANT, "change_set_id": change.change_set_id},
        signature=f"sig-{confirmation_id}",
    )
    request = PublishRequest(change.change_set_id, change.staged_commit, change.catalog_digest,
                             RELEASE, CONTRACT_DIGEST)
    return cat.service.publish(tenant=TENANT, request=request, confirmation_id=confirmation_id,
                               idempotency_key=f"publish-{key}"), request, confirmation_id


def test_create_publishes_onto_a_catalog_that_moved_on(catalog):
    first = _staged(catalog, "alpha", catalog.commits["alpha"])
    published, _request, _cid = _publish(catalog, first, "alpha")
    assert published["catalog_commit"] == catalog.commits["alpha"]

    second = _staged(catalog, "beta", catalog.commits["beta"])
    result, request, confirmation_id = _publish(catalog, second, "beta")

    main = _git(catalog.bare, "rev-parse", "refs/heads/main")
    assert catalog.harness_calls[-1] == catalog.commits["alpha"]
    assert result["catalog_commit"] == main != catalog.commits["beta"]
    assert _git(catalog.bare, "rev-parse", f"{main}^@") == catalog.commits["alpha"]
    tree = set(_git(catalog.bare, "ls-tree", "-r", "--name-only", main).splitlines())
    assert {"tools/alpha/tool.py", "tools/alpha/tool.json",
            "tools/beta/tool.py", "tools/beta/tool.json", "registry.json"} == tree
    registry_bytes = _blob(catalog.bare, f"{main}:registry.json")
    assert [row["name"] for row in json.loads(registry_bytes)["tools"]] == ["alpha", "beta"]
    assert result["catalog_digest"] == hashlib.sha256(registry_bytes).hexdigest()
    pin = catalog.service.store.get_effective_catalog(tenant_id=TENANT)
    assert (pin.change_set_id, pin.catalog_commit, pin.catalog_digest) == (
        second.change_set_id, main, result["catalog_digest"])
    stored = catalog.service.store.get_change_set(tenant_id=TENANT, change_set_id=second.change_set_id)
    assert stored.state is ChangeState.PUBLISHED
    assert stored.staged_commit == catalog.commits["beta"]
    # An exact replay of the same publish answers from the rebased pin, no second publish.
    calls = len(catalog.harness_calls)
    replay = catalog.service.publish(tenant=TENANT, request=request, confirmation_id=confirmation_id,
                                     idempotency_key="publish-beta")
    assert replay["catalog_commit"] == main and len(catalog.harness_calls) == calls


@pytest.mark.parametrize("conflict", ["same_name", "same_path"])
def test_conflicting_create_is_still_refused_as_stale_base(catalog, conflict):
    first = _staged(catalog, "alpha", catalog.commits["alpha"])
    _publish(catalog, first, "alpha")
    calls = len(catalog.harness_calls)

    second = _staged(catalog, conflict, catalog.commits[conflict])
    with pytest.raises(CustomizationServiceError) as refused:
        _publish(catalog, second, conflict)

    assert (refused.value.code, refused.value.status_code) == ("stale_base", 409)
    assert "Rebuild it on the latest catalog" in customization_service.CUSTOMIZATION_ERROR_MESSAGES["stale_base"]
    stored = catalog.service.store.get_change_set(tenant_id=TENANT, change_set_id=second.change_set_id)
    assert stored.state is ChangeState.STAGED
    assert catalog.service.store.get_confirmation(confirmation_id=f"confirm-{conflict}")["consumed"] is False
    assert len(catalog.harness_calls) == calls
    assert _git(catalog.bare, "rev-parse", "refs/heads/main") == catalog.commits["alpha"]
    pin = catalog.service.store.get_effective_catalog(tenant_id=TENANT)
    assert pin.change_set_id == first.change_set_id


def _republish(cat, change, key: str):
    """The client's recovery retry: the same request, confirmation and idempotency key."""
    request = PublishRequest(change.change_set_id, change.staged_commit, change.catalog_digest,
                             RELEASE, CONTRACT_DIGEST)
    return cat.service.publish(tenant=TENANT, request=request, confirmation_id=f"confirm-{key}",
                               idempotency_key=f"publish-{key}")


def _main_names(cat, commit: str) -> list[str]:
    return [row["name"] for row in json.loads(_blob(cat.bare, f"{commit}:registry.json"))["tools"]]


def test_rollback_to_a_rebased_create_keeps_the_tool_published_before_it(catalog):
    first = _staged(catalog, "alpha", catalog.commits["alpha"])
    _publish(catalog, first, "alpha")
    second = _staged(catalog, "beta", catalog.commits["beta"])
    published, _request, _cid = _publish(catalog, second, "beta")
    rebased = published["catalog_commit"]
    assert rebased != catalog.commits["beta"]

    result = catalog.service.rollback(tenant=TENANT, change_set_id=second.change_set_id,
                                      idempotency_key="rollback-beta")

    pin = catalog.service.store.get_effective_catalog(tenant_id=TENANT)
    # The replayed commit main held, never the pre-rebase staged commit that lacks alpha.
    assert (pin.change_set_id, pin.catalog_commit, pin.catalog_digest) == (
        second.change_set_id, rebased, published["catalog_digest"])
    assert result["catalog_commit"] == rebased
    assert _main_names(catalog, pin.catalog_commit) == ["alpha", "beta"]
    stored = catalog.service.store.get_change_set(tenant_id=TENANT, change_set_id=second.change_set_id)
    assert catalog.service._pin_is_change(pin, stored)


def test_create_is_not_replayed_onto_a_record_fields_pin(catalog):
    first = _staged(catalog, "alpha", catalog.commits["alpha"])
    _publish(catalog, first, "alpha")
    store = catalog.service.store
    # The effective pin's change carries record-field lineage (graph_input bindings).
    with store._transaction() as conn:
        conn.execute("UPDATE customization_change_sets SET base_catalog_change_set_id = ? "
                     "WHERE change_set_id = ?", (first.change_set_id, first.change_set_id))
    calls = len(catalog.harness_calls)

    second = _staged(catalog, "beta", catalog.commits["beta"])
    assert catalog.service._addition_rebase_target(second) is None
    with pytest.raises(CustomizationServiceError) as stale:
        catalog.service._refuse_stale_addition_base(second)
    assert (stale.value.code, stale.value.status_code) == ("stale_base", 409)
    with pytest.raises(CustomizationServiceError) as refused:
        _publish(catalog, second, "beta")

    assert refused.value.status_code == 409
    stored = store.get_change_set(tenant_id=TENANT, change_set_id=second.change_set_id)
    assert stored.state is ChangeState.STAGED
    assert store.get_confirmation(confirmation_id="confirm-beta")["consumed"] is False
    assert len(catalog.harness_calls) == calls
    assert _git(catalog.bare, "rev-parse", "refs/heads/main") == catalog.commits["alpha"]


def test_publish_recovery_stays_retryable_on_a_transient_git_failure(catalog, monkeypatch):
    first = _staged(catalog, "alpha", catalog.commits["alpha"])
    _publish(catalog, first, "alpha")
    second = _staged(catalog, "beta", catalog.commits["beta"])
    harness = catalog.service._harness_publish

    def outcome_unknown(change, *, expected_main_sha=None):
        raise CustomizationServiceError("publish_outcome_unknown", 503)

    catalog.service._harness_publish = outcome_unknown
    with pytest.raises(CustomizationServiceError) as unknown:
        _publish(catalog, second, "beta")
    assert unknown.value.status_code == 503
    store = catalog.service.store
    assert store.get_change_set(tenant_id=TENANT, change_set_id=second.change_set_id).state \
        is ChangeState.PUBLISHING
    catalog.service._harness_publish = harness
    calls = len(catalog.harness_calls)

    real_git = customization_service._git

    def flaky_git(bare, *args, **kwargs):
        if args and args[0] == "merge-base":
            raise CustomizationServiceError(
                "tenant_repository_unavailable", 503, cause=subprocess.TimeoutExpired("git", 15))
        return real_git(bare, *args, **kwargs)

    monkeypatch.setattr(customization_service, "_git", flaky_git)
    with pytest.raises(CustomizationServiceError) as transient:
        _republish(catalog, second, "beta")
    assert transient.value.status_code == 503
    stored = store.get_change_set(tenant_id=TENANT, change_set_id=second.change_set_id)
    assert stored.state is ChangeState.PUBLISHING  # never superseded
    assert len(catalog.harness_calls) == calls
    assert _git(catalog.bare, "rev-parse", "refs/heads/main") == catalog.commits["alpha"]

    monkeypatch.setattr(customization_service, "_git", real_git)
    recovered = _republish(catalog, second, "beta")
    main = _git(catalog.bare, "rev-parse", "refs/heads/main")
    assert recovered["catalog_commit"] == main
    assert _main_names(catalog, main) == ["alpha", "beta"]
    assert store.get_change_set(tenant_id=TENANT, change_set_id=second.change_set_id).state \
        is ChangeState.PUBLISHED


# Staged tool previews must distinguish a verified empty fit from a script failure.
def _grid_envelope(delta, *, host="branch", code="grid_no_fit"):
    return customization_service._host_run_envelope(
        {"ok": False, "mode": "emulate", "error": code, "delta": delta},
        "roof-layout", 1.0, 5, host=host,
    )


def test_grid_no_fit_reports_only_confirmed_empty_delta():
    empty = {"created": [], "updated": [], "erased": []}
    result = _grid_envelope(empty)
    assert result["ok"] is False
    assert result["overlay"] is None
    assert result["result"]["delta"] == empty
    assert result["error"]["error_code"] == "BAD_PARAMS"
    assert "setback" in result["error"]["message"]
    assert result["error"]["actor"] == "user"


@pytest.mark.parametrize("delta", [
    None, {}, {"created": [], "updated": []},
    {"created": ["1"], "updated": [], "erased": []},
    {"created": [], "updated": ["1"], "erased": []},
    {"created": [], "updated": [], "erased": ["1"]},
])
def test_incomplete_or_nonempty_delta_does_not_claim_no_edits(delta):
    assert _grid_envelope(delta)["error"]["error_code"] == "WORKITEM_FAILED"


def test_other_host_and_unrelated_errors_stay_generic():
    empty = {"created": [], "updated": [], "erased": []}
    assert _grid_envelope(empty, host="revit")["error"]["error_code"] == "WORKITEM_FAILED"
    assert _grid_envelope(empty, code="script_error")["error"]["error_code"] == "WORKITEM_FAILED"


def test_preview_package_identity_tracks_the_exact_staged_files(monkeypatch):
    import io
    import zipfile
    from branch_tools.vendor.cad_tool_package.runner import package_digest

    files = {"tool.json": b'{"name":"grid"}', "main.csx": b"return 1;",
             "lib/leaf-std.csx": "// café".encode("utf-8")}

    def source(*, package, **kwargs):
        assert package
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as output:
            for name, data in files.items():
                output.writestr("grid/" + name, data)
        return archive.getvalue(), {
            "Content-Disposition": 'attachment; filename="grid.zip"',
            "X-Leaf-Package-Target": "branch", "X-Leaf-Source-Commit": "a" * 40,
        }

    def host(url, secret, tenant, payload):
        assert {k: v.encode("utf-8") for k, v in payload["files"].items()} == files
        return {"ok": False, "mode": "emulate", "error": "script_error", "package_digest": "0" * 64}

    monkeypatch.setattr(customization_service, "_harness_misconfigured", lambda: False)
    monkeypatch.setattr(customization_service, "_harness_config", lambda: ("test", ""))
    monkeypatch.setattr(customization_service, "_host_run_post", host)
    service = SimpleNamespace(stage_source=source)
    args = dict(tenant=TENANT, change_set_id="stage", admit_review_call=lambda _: True)
    expected = package_digest(files)
    assert CustomizationService.stage_manifest(service, **args)["package_digest"] == expected
    run = CustomizationService.host_test_run(service, args={}, units_per_m=1, **args)
    assert run["package_digest"] == expected
    files["lib/leaf-std.csx"] += b"!"
    assert CustomizationService.stage_manifest(service, **args)["package_digest"] != expected


@pytest.mark.parametrize(("code", "hint"), [
    ("offset_outside_boundary", "smaller distance"),
    ("invalid_setback", "greater than zero"),
    ("invalid_boundary", "crossing edges"),
])
def test_boundary_guidance_requires_confirmed_empty_branch_run(code, hint):
    empty = {"created": [], "updated": [], "erased": []}
    result = _grid_envelope(empty, code=code)
    assert result["result"]["error_code"] == code
    assert result["error"]["error_code"] == "BAD_PARAMS"
    assert hint in result["error"]["message"]
    assert "No drawing objects changed." in result["error"]["message"]
    for delta in (None, {**empty, "updated": ["42"]}):
        assert _grid_envelope(delta, code=code)["error"]["error_code"] == "WORKITEM_FAILED"
    assert _grid_envelope(empty, host="revit", code=code)["error"]["error_code"] == "WORKITEM_FAILED"


def test_stage_reports_only_reviewed_package_activity(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from branch_tools import run_receipts

    change = SimpleNamespace(
        tenant_id="workspace", state=ChangeState.PUBLISHED, change_set_id="stage",
        staged_commit="commit", catalog_digest="catalog", target_tool_name="roof-grid",
        tool_target="branch", change_kind="create", stage_attempt=1, updated_at="now",
        stage_started_at=None, plan_json=None, compile_summary_json=None,
    )
    monkeypatch.setattr(customization_service, "_stage_request_details", lambda _: (None, None))
    studio = CustomizationService(SQLiteCustomizationStore(tmp_path / "customization.db"))
    monkeypatch.setattr(studio, "_change_deleted", lambda _: False)
    monkeypatch.setattr(studio, "_stage_model", lambda _: None)
    monkeypatch.setattr(studio, "_raw_receipt", lambda _: {"package_path": "branch/roof-grid"})
    monkeypatch.setattr(studio, "_staged_tool", lambda _: {"version": "1.0.0"})
    monkeypatch.setattr(studio, "_verified_record_fields", lambda *_: None)

    def publication(_):
        return {"name": "roof-grid", "version": "1.0.0", "package_digest": "a" * 64}

    monkeypatch.setattr(studio, "_published_branch_result", publication)
    for digest in ("b", "a"):
        run_receipts.append(studio.store, "workspace", "user", "roof-grid", "1.0.0", {
            "receipt_id": digest * 32, "package_digest": digest * 64,
            "kind": "arrived", "plugin_version": "1.1.4",
            "at": datetime.now(timezone.utc).isoformat(),
        })
        result = studio.stage_status_change(change)
        if digest == "b":
            assert "branch" not in result
        else:
            assert result["branch"]["last_event"] == "synced"

    def report(user, code, kind="arrived"):
        run_receipts.append(studio.store, "workspace", user, "roof-grid", "1.0.0", {
            "receipt_id": uuid4().hex, "package_digest": "a" * 64, "kind": kind,
            "plugin_version": "1.1.4", "at": datetime.now(timezone.utc).isoformat(),
            **({"outcome": "ok", "drawing": "private"} if kind == "ran" else {}),
        }, device_code=code)

    report("user", "0123456789ab")
    report("user", "123456789abc")
    report("user", "0123456789ab", "ran")
    report("other", "cccccccccccc")
    report("user", "invalid name")
    devices = studio.stage_status_change(change, viewer_subject="user")["branch"]["devices"]
    assert [(d["code"], d["event"]) for d in devices] == [
        ("0123456789ab", "ran"), ("123456789abc", "synced"),
    ]
    assert all(set(d) == {"code", "event", "at"} for d in devices)
    assert "devices" not in studio.stage_status_change(change)["branch"]
    assert "devices" not in studio.stage_status_change(change, viewer_subject="third")["branch"]

    def unavailable(_):
        raise OSError("unavailable")

    monkeypatch.setattr(studio, "_published_branch_result", unavailable)
    assert "branch" not in studio.stage_status_change(change)


def test_branch_host_run_emits_intake_patch_and_forwards_log():
    body = {
        "ok": True,
        "mode": "emulate",
        "tool": "panel-labeler",
        "version": "1.0.0",
        "ms": 12,
        "delta": {"created": ["A1", "A2", "A3", "A4", "A5", "A6"], "updated": ["10"], "erased": ["20"]},
        "plan_lines": [],
        "fidelity": [],
        "log": ["placed 1 label", "done"],
        "returned": {"count": 1},
        "elements": [
            {"handle": "A1", "type": "Polyline", "layer": "PANELS", "color": "#00ff00", "linetype": "DASHED",
             "points": [[0, 0], [10, 0], [10, 5], [0, 5]], "closed": True},
            {"handle": "A2", "type": "Circle", "layer": "NOTES", "center": [5, 5], "radius": 2.5},
            {"handle": "A3", "type": "Arc", "layer": "NOTES", "center": [1, 2], "radius": 3.0,
             "start_angle": 0.0, "end_angle": 1.57079632679},
            {"handle": "A4", "type": "MText", "layer": "NOTES", "position": [2, 3], "text": "P1\\P360W",
             "height": 1.5, "rotation": 0.78539816339, "width": 8.0, "color": "#ff0000"},
            {"handle": "A5", "type": "BlockReference", "layer": "EQ", "name": "INV-1",
             "position": [4, 4], "rotation": 1.57079632679, "scale": [2, 2, 1]},
            {"handle": "A6", "type": "Solid", "layer": "FILL", "points": [[0, 0], [1, 0], [1, 1], [0, 1]]},
        ],
    }
    env = customization_service._host_run_envelope(body, "panel-labeler", 1.0, 15, host="branch")
    assert env["ok"] is True
    assert env["result"]["log"] == ["placed 1 label", "done"]
    patch = env["result"]["intake_patch"]
    assert set(patch["layers"]) == {"EQ", "FILL", "NOTES", "PANELS"}
    assert len(patch["polylines"]) == 1 and patch["polylines"][0]["color"] == [0, 255, 0]
    assert patch["entity_props"]["A1"]["linetype"] == "DASHED"
    assert len(patch["circles"]) == 1 and patch["circles"][0]["r"] == 2.5
    assert len(patch["arcs"]) == 1 and abs(patch["arcs"][0]["end_deg"] - 90.0) < 1e-4
    assert len(patch["texts"]) == 1 and patch["texts"][0]["kind"] == "MTEXT"
    assert abs(patch["texts"][0]["rot"] - 45.0) < 1e-4 and patch["texts"][0]["width"] == 8.0
    assert len(patch["inserts"]) == 1 and patch["inserts"][0]["scale"] == [2.0, 2.0, 1.0]
    assert len(patch["hatches"]) == 1 and patch["hatches"][0]["solid"] is True
    # Backward-compatible overlay is still emitted unchanged
    assert len(env["overlay"]["polylines"]) >= 1
    assert len(env["overlay"]["markers"]) == 2


def test_branch_host_run_forwards_prompt_required():
    body = {
        "ok": False,
        "mode": "emulate",
        "tool": "label-panels",
        "version": "1.0.0",
        "error": "prompt_required",
        "prompt": {"kind": "point", "message": "Pick label origin:", "index": 0, "keywords": []},
        "log": ["info: scanning panels"],
        "fidelity": [],
        "diagnostics": [],
    }
    env = customization_service._host_run_envelope(body, "label-panels", 1.0, 9, host="branch")
    assert env["ok"] is False
    assert env["result"]["error_code"] == "prompt_required"
    assert env["result"]["prompt"]["kind"] == "point"
    assert env["result"]["prompt"]["message"] == "Pick label origin:"
    assert env["result"]["log"] == ["info: scanning panels"]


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
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _: tmp_path / ".git")
    monkeypatch.setattr(customization_service.customization_flags, "plugin_builder_enabled", lambda _: True)
    monkeypatch.setenv("LEAF_TENANT_TOOLS_DIR", str(tmp_path))
    common = dict(tenant_id="tenant", tool_target="revit", base_commit=base)
    row = SimpleNamespace(**common, staged_commit=published, change_set_id="published")
    store = Mock()
    store.list_published_branch_change_sets.return_value = [row]
    api = customization_service.CustomizationService(store)
    _, checked = customization_service.tenant_publish.reviewed_package(files, name, target="revit")
    current = dict(version="1.0.0", package_digest=checked.package_digest)
    catalog = dict(versions=[current], pinned_version=None)
    monkeypatch.setattr(customization_service.tenant_catalog, "list_tool_versions", lambda *a, **kw: catalog)
    monkeypatch.setattr(customization_service.tenant_publish, "read_publication", lambda *args:
                        SimpleNamespace(name=name, version="1.0.0", package_digest=checked.package_digest))
    change = SimpleNamespace(**common, staged_commit=staged, change_set_id="revision", change_kind="revise", state=ChangeState.STAGED,
                             target_tool_name=name, desired_platform_release="test", workspace_contract_digest="a"*64,
                             idempotency_key="test", stage_prompt=None, prompt=None)
    receipt = dict(contract=customization_service.CONTRACT, tenant_id="tenant", change_set_id="revision",
                   state="staged", base_commit=base, staged_commit=staged, platform_release="test",
                   workspace_contract_digest="a"*64, idempotency_key="test",
                   catalog_digest=hashlib.sha256(b"{}").hexdigest(), **api._branch_receipt_fields(change))
    assert api._verify_branch_stage_policy(change, receipt)[1]["main.csx"] == files["main.csx"]
    store.list_published_branch_change_sets.assert_called_with(tenant_id="tenant", tool_name=name, target="revit")
    # Publication advances the catalog to the revision itself. Its parent still
    # describes 1.0.0, while the author's test and download now read 1.0.1.
    revised = {**files, "tool.json": (folder / "tool.json").read_bytes()}
    _, released = customization_service.tenant_publish.reviewed_package(revised, name, target="revit")
    newest = dict(version="1.0.1", package_digest=released.package_digest)
    catalog["versions"] = [newest, current]
    store.list_published_branch_change_sets.return_value = [change, row]
    monkeypatch.setattr(customization_service.tenant_publish, "read_publication", lambda *args:
                        SimpleNamespace(name=name, **(newest if args[-1] == "1.0.1" else current)))
    with pytest.raises(customization_service.CustomizationServiceError, match="stale_base"):
        api._verify_branch_stage_policy(change, receipt)
    change.state = ChangeState.PUBLISHED
    assert api._verify_branch_stage_policy(change, receipt)[1] == revised
    alias = SimpleNamespace(**{**vars(change), "change_set_id": "another"})
    store.list_published_branch_change_sets.return_value = [alias, row]
    with pytest.raises(customization_service.CustomizationServiceError, match="stale_base"):
        api._verify_branch_stage_policy(change, receipt)
    store.list_published_branch_change_sets.return_value = [change, row]
    for overrides in (dict(pinned_version="0.9.0"), dict(versions=[]),
                      dict(versions=[dict(current, package_digest="b"*64)])):
        with pytest.raises(customization_service.CustomizationServiceError):
            monkeypatch.setattr(customization_service.tenant_catalog, "list_tool_versions", lambda *a, **kw: {**catalog, **overrides})
            api._revit_revision_base("tenant", name, allow_missing=True)


def test_host_run_diagnostic_preserves_only_valid_columns_and_severity():
    good = {"code": "CS0103", "file": "Commands.cs", "line": 17, "column": 9,
            "severity": "Error", "message": "Unknown name"}
    body = {
        "ok": False, "mode": "emulate", "tool": "label-panels", "version": "1.0.0",
        "error": "compile_failed", "log": [], "fidelity": [],
        "diagnostics": [good, dict(good, line=0, severity="Warning"),
                        dict(good, column=True, severity=["error"]),
                        dict(good, column=10_000_001, severity="private")] + [good] * 60,
    }
    env = customization_service._host_run_envelope(body, "label-panels", 1.0, 9, host="branch")
    rows = env["result"]["diagnostics"]
    assert len(rows) == customization_service.HOST_RUN_MAX_DIAGNOSTICS
    assert rows[0] == dict(good, severity="error")
    assert "column" not in rows[1] and rows[1]["severity"] == "warning"
    for row in rows[2:4]:
        assert "column" not in row and "severity" not in row


def test_staged_library_is_bound_to_authorized_package_and_commit(tmp_path, monkeypatch):
    import io
    import zipfile
    from branch_tools.vendor.cad_tool_package.runner import package_digest

    _git(tmp_path, "init", "-q")
    files = {"tool.json": b'{"name":"grid","capabilities":["drawing.read"]}', "main.csx": b"return 1;"}
    script = hashlib.sha256(files["main.csx"]).hexdigest()
    ref = "leaf.recipe.archicad.selection-count"
    pin = {"version": "1.0.5", "digest": "sha256:" + "a" * 64, "visibility": "public"}
    lock = {"entries": {ref: pin}}
    monkeypatch.setitem(customization_service._STAGED_LIBRARY, script, (ref, pin["version"], pin["digest"]))
    monkeypatch.setattr(customization_service, "_bare_repo", lambda tenant: tmp_path / ".git" if tenant == TENANT else None)
    digest = package_digest(files)
    message = ("stage archicad tool: grid\n\nStudio-Package-SHA256: " + digest
               + "\nStudio-Library-Lock: " + json.dumps(lock, separators=(",", ":")))

    def source(*, package, **kwargs):
        assert package
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as output:
            for name, data in files.items():
                output.writestr("grid/" + name, data)
        return archive.getvalue(), {
            "Content-Disposition": 'attachment; filename="grid.zip"',
            "X-Leaf-Package-Target": "archicad", "X-Leaf-Source-Commit": commit,
        }

    service = SimpleNamespace(stage_source=source)

    def read():
        return CustomizationService.stage_manifest(
            service, tenant=TENANT, change_set_id="stage", admit_review_call=lambda _: True,
        )

    for text in ["legacy", message + "\nStudio-Library-Lock: private", message.replace("public", "private"), message]:
        _git(tmp_path, "commit", "--allow-empty", "-m", text)
        commit = _git(tmp_path, "rev-parse", "HEAD")
        if text != message:
            assert "library_record" not in read()
    assert read()["library_record"] == {"package_sha256": digest, "lock": lock}
    files["tool.json"] += b" "
    assert "library_record" not in read()
    files["main.csx"] += b" "
    assert "library_record" not in read()
